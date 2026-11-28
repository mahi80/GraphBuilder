"""GitHub: files of a repository (git trees + contents endpoints) and, optionally, its issues."""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Iterable, Iterator
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from .base import (
    ConfigError,
    Connector,
    ConnectorError,
    Field,
    Item,
    Resp,
    fetch,
    glob_match,
    item_limit,
    parse_time,
    register,
    secret,
)

API_VERSION = "2022-11-28"
_REPO = re.compile(r"^[\w.-]+/[\w.-]+$")
_NEXT = re.compile(r'<([^>]+)>\s*;\s*rel="next"')


class _Api:
    def __init__(self, config: dict[str, Any], client: httpx.Client | None):
        self.client = client
        self.base = (config.get("api_url") or "https://api.github.com").rstrip("/")
        self.repo = config["repo"]
        token = secret(config, "token_env")
        self.headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": API_VERSION}
        if token:
            self.headers["Authorization"] = f"Bearer {token}"
        self.has_token = bool(token)

    def get(self, url: str, accept: str = "", allow: tuple[int, ...] = ()) -> Resp:
        if not url.startswith("http"):
            url = f"{self.base}/repos/{self.repo}{url}"
        elif urlsplit(url).netloc != urlsplit(self.base).netloc:
            raise ConnectorError("GitHub sent a pagination link to another host; refusing to follow it")
        headers = {**self.headers, **({"Accept": accept} if accept else {})}
        r = fetch(self.client, "GET", url, headers=headers, allow=(403, 429, *allow), what=f"GitHub ({self.repo})")
        if r.status in (403, 429):
            if r.headers.get("x-ratelimit-remaining") == "0" or r.status == 429 or "rate limit" in r.text.lower():
                reset = r.headers.get("x-ratelimit-reset", "")
                when = (dt.datetime.fromtimestamp(int(reset), dt.UTC).strftime(" (resets %H:%M UTC)")
                        if reset.isdigit() else "")
                raise ConnectorError(
                    f"GitHub's rate limit is used up{when}",
                    "Wait for the reset" + ("." if self.has_token else ", or configure a token: signed-in calls get "
                                            "5000 requests an hour instead of 60."), r.status)
            raise ConnectorError(f"GitHub refused access to {self.repo} (HTTP 403)",
                                 "Check that the token may read this repository (scope 'repo' or 'Contents: read').",
                                 403)
        return r

    def pages(self, path: str) -> Iterator[Any]:
        url: str = path
        while url:
            r = self.get(url)
            yield from r.json()
            m = _NEXT.search(r.headers.get("link", ""))
            url = m.group(1) if m else ""


@register
class GitHubConnector(Connector):
    kind = "github"
    label = "GitHub repository"
    description = "Files of a repository that match path patterns (default: all Markdown), and optionally its issues."
    fields = [
        Field("repo", "Repository", required=True, help="owner/name, for example octocat/hello-world."),
        Field("branch", "Branch", help="Leave empty for the repository's default branch."),
        Field("paths", "Path patterns", "list", default=["**/*.md"],
              help="Globs, one per line: **/*.md, docs/**, README.md. * stays in one folder, ** crosses folders."),
        Field("include_issues", "Include issues", "boolean", default=False,
              help="Each issue (title, text, comments) becomes one document. Pull requests are skipped."),
        Field("issue_state", "Issue state", "choice", default="all", choices=["open", "closed", "all"]),
        Field("token_env", "Token variable", secret_env=True,
              help="Environment variable holding a GitHub token. Needed for private repositories; raises rate limits."),
        Field("api_url", "API address", "url", default="https://api.github.com",
              help="Only change for GitHub Enterprise Server: https://HOST/api/v3."),
    ]

    def check(self, config: dict[str, Any]) -> None:
        if not _REPO.match(config.get("repo", "")):
            raise ConfigError("'Repository' must look like owner/name")

    def list_items(self, config: dict[str, Any], since: dt.datetime | None,
                   client: httpx.Client | None = None) -> Iterable[Item]:
        api, limit, n = _Api(config, client), item_limit(config), 0
        web = "https://github.com" if api.base == "https://api.github.com" else re.sub(r"/api/v3$", "", api.base)
        branch = config.get("branch") or api.get("").json().get("default_branch") or "main"
        for path, sha in self._files(api, branch, config.get("paths") or ["**/*.md"]):
            if n >= limit:
                return
            n += 1
            yield Item(external_id=f"file:{path}", title=path, filename=path, version=sha,
                       url=f"{web}/{api.repo}/blob/{quote(branch)}/{quote(path)}",
                       load=lambda p=path: api.get(f"/contents/{quote(p)}?ref={quote(branch, safe='')}",
                                                   accept="application/vnd.github.raw+json").content)
        if config.get("include_issues"):
            state = config.get("issue_state") or "all"
            for issue in api.pages(f"/issues?state={state}&per_page=100&sort=updated&direction=desc"):
                if "pull_request" in issue:
                    continue
                if n >= limit:
                    return
                n += 1
                num = issue["number"]
                yield Item(external_id=f"issue:{num}", title=f"#{num} {issue.get('title', '')}",
                           url=issue.get("html_url", ""), updated_at=parse_time(issue.get("updated_at")),
                           version=str(issue.get("updated_at") or ""), filename=f"issue-{num}.md",
                           load=lambda i=issue: self._issue_doc(api, i))

    @staticmethod
    def _files(api: _Api, branch: str, patterns: list[str]) -> Iterator[tuple[str, str]]:
        r = api.get(f"/git/trees/{quote(branch, safe='')}?recursive=1", allow=(404, 409))
        if r.status == 409:
            return                                           # empty repository
        if r.status == 404:
            raise ConnectorError(f"branch '{branch}' or repository {api.repo} was not found (HTTP 404)",
                                 "Check the names; private repositories need a token.", 404)
        tree = r.json()
        if not tree.get("truncated"):
            for e in tree.get("tree", []):
                if e.get("type") == "blob" and glob_match(e["path"], patterns):
                    yield e["path"], e.get("sha", "")
            return
        # very large repository: the recursive listing was cut off, so walk folder by folder
        todo = [("", tree["sha"])]
        while todo:
            prefix, sha = todo.pop()
            for e in api.get(f"/git/trees/{sha}").json().get("tree", []):
                path = prefix + e["path"]
                if e.get("type") == "tree":
                    todo.append((path + "/", e["sha"]))
                elif e.get("type") == "blob" and glob_match(path, patterns):
                    yield path, e.get("sha", "")

    @staticmethod
    def _issue_doc(api: _Api, issue: dict[str, Any]) -> str:
        labels = ", ".join(lb.get("name", "") for lb in issue.get("labels") or [] if isinstance(lb, dict))
        out = [f"# #{issue['number']} {issue.get('title', '')}", "",
               f"Repository: {api.repo}", f"State: {issue.get('state', '')}",
               f"Author: {(issue.get('user') or {}).get('login', '')}", f"Created: {issue.get('created_at', '')}"]
        if labels:
            out.append(f"Labels: {labels}")
        out += ["", issue.get("body") or ""]
        if issue.get("comments"):
            for c in api.pages(f"/issues/{issue['number']}/comments?per_page=100"):
                out += ["", f"## Comment by {(c.get('user') or {}).get('login', '')} on {c.get('created_at', '')}", "",
                        c.get("body") or ""]
        return "\n".join(out) + "\n"
