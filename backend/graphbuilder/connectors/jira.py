"""Jira: issues found by a JQL search; summary + description + comments become one document per issue."""

from __future__ import annotations

import base64
import datetime as dt
from collections.abc import Iterable, Iterator
from typing import Any
from urllib.parse import urlencode

import httpx

from .base import Connector, ConnectorError, Field, Item, Resp, fetch, item_limit, parse_time, register, secret

FIELDS = "summary,description,comment,updated,created,status,issuetype,priority,labels,assignee,reporter"
PAGE = 100


def adf_text(node: Any) -> str:
    """Atlassian Document Format (Jira Cloud rich text) -> plain text. Plain strings (Server / v2) pass through."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "".join(adf_text(n) for n in node)
    if not isinstance(node, dict):
        return str(node)
    kind, attrs = node.get("type", ""), node.get("attrs") or {}
    inner = adf_text(node.get("content") or [])
    if kind == "text":
        return node.get("text", "")
    if kind == "hardBreak":
        return "\n"
    if kind in ("mention", "emoji", "status"):
        return str(attrs.get("text") or attrs.get("shortName") or "")
    if kind in ("inlineCard", "blockCard"):
        return str(attrs.get("url") or "")
    if kind == "date":
        ts = str(attrs.get("timestamp") or "")
        return dt.datetime.fromtimestamp(int(ts) / 1000, dt.UTC).date().isoformat() if ts.isdigit() else ts
    if kind == "heading":
        return f"{'#' * int(attrs.get('level') or 1)} {inner}\n\n"
    if kind == "listItem":
        return f"- {inner.strip()}\n"
    if kind == "codeBlock":
        return f"```\n{inner}\n```\n\n"
    if kind in ("tableCell", "tableHeader"):
        return inner.strip() + " | "
    if kind in ("paragraph", "blockquote", "bulletList", "orderedList", "tableRow", "panel", "rule"):
        return inner + ("\n\n" if kind in ("paragraph", "blockquote", "panel") else "\n")
    return inner


def _name(v: Any) -> str:
    return (v.get("displayName") or v.get("name") or v.get("value") or "") if isinstance(v, dict) else str(v or "")


@register
class JiraConnector(Connector):
    kind = "jira"
    label = "Jira"
    description = "Issues matching a JQL query (summary, description and comments as one document each)."
    fields = [
        Field("base_url", "Jira address", "url", required=True, help="For example https://yourcompany.atlassian.net"),
        Field("jql", "JQL query", "text", required=True,
              help="For example: project = OPS AND updated >= -90d ORDER BY updated DESC"),
        Field("email_env", "Account e-mail variable", secret_env=True,
              help="Jira Cloud: variable holding the account's e-mail address. Leave empty to send the token as a "
                   "Bearer token (Jira Data Center personal access tokens)."),
        Field("token_env", "API token variable", secret_env=True, required=True,
              help="Variable holding the API token (Cloud) or personal access token (Data Center)."),
        Field("api", "Search API", "choice", default="cloud", choices=["cloud", "server"],
              help="cloud = /rest/api/3/search/jql (page tokens). server = /rest/api/2/search (Jira Server / Data Center)."),
        Field("include_comments", "Include comments", "boolean", default=True),
    ]

    def _headers(self, config: dict[str, Any]) -> dict[str, str]:
        token, email = secret(config, "token_env", required=True), secret(config, "email_env")
        if email:
            return {"Authorization": "Basic " + base64.b64encode(f"{email}:{token}".encode()).decode(),
                    "Accept": "application/json"}
        return {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    def _search(self, config: dict[str, Any], headers: dict[str, str], client: httpx.Client | None) -> Iterator[dict]:
        base = config["base_url"].rstrip("/")
        if (config.get("api") or "cloud") == "cloud":
            token = ""
            while True:
                q = {"jql": config["jql"], "maxResults": PAGE, "fields": FIELDS}
                if token:
                    q["nextPageToken"] = token
                body = fetch(client, "GET", f"{base}/rest/api/3/search/jql?{urlencode(q)}", headers=headers,
                             allow=(400,), what="Jira")
                data = self._ok(body)
                yield from data.get("issues") or []
                token = data.get("nextPageToken") or ""
                if not token or data.get("isLast"):
                    return
        start = 0
        while True:
            q = {"jql": config["jql"], "maxResults": PAGE, "fields": FIELDS, "startAt": start}
            data = self._ok(fetch(client, "GET", f"{base}/rest/api/2/search?{urlencode(q)}", headers=headers,
                                  allow=(400,), what="Jira"))
            issues = data.get("issues") or []
            yield from issues
            start += len(issues)
            if not issues or start >= int(data.get("total") or 0):
                return

    @staticmethod
    def _ok(r: Resp) -> dict[str, Any]:
        data = r.json()
        if r.status == 400:
            msgs = "; ".join(data.get("errorMessages") or []) if isinstance(data, dict) else ""
            raise ConnectorError(f"Jira did not accept the JQL query: {msgs or 'HTTP 400'}",
                                 "Try the query in Jira's issue search first.", 400)
        return data if isinstance(data, dict) else {}

    def list_items(self, config: dict[str, Any], since: dt.datetime | None,
                   client: httpx.Client | None = None) -> Iterable[Item]:
        headers, limit, n = self._headers(config), item_limit(config), 0
        base = config["base_url"].rstrip("/")
        for issue in self._search(config, headers, client):
            if n >= limit:
                return
            n += 1
            key, f = issue.get("key") or str(issue.get("id")), issue.get("fields") or {}
            yield Item(external_id=key, title=f"{key} {f.get('summary') or ''}".strip(), url=f"{base}/browse/{key}",
                       updated_at=parse_time(_fix_tz(f.get("updated"))), version=str(f.get("updated") or ""),
                       filename=f"{key}.md",
                       load=lambda i=issue: self._doc(config, headers, client, i))

    def _doc(self, config: dict[str, Any], headers: dict[str, str], client: httpx.Client | None,
             issue: dict[str, Any]) -> str:
        key, f = issue.get("key") or str(issue.get("id")), issue.get("fields") or {}
        out = [f"# {key} {f.get('summary') or ''}".rstrip(), ""]
        for label, val in (("Type", _name(f.get("issuetype"))), ("Status", _name(f.get("status"))),
                           ("Priority", _name(f.get("priority"))), ("Reporter", _name(f.get("reporter"))),
                           ("Assignee", _name(f.get("assignee"))), ("Labels", ", ".join(f.get("labels") or [])),
                           ("Created", str(f.get("created") or ""))):
            if val:
                out.append(f"{label}: {val}")
        out += ["", adf_text(f.get("description")).strip()]
        if config.get("include_comments", True):
            block = f.get("comment") or {}
            comments = list(block.get("comments") or [])
            total = int(block.get("total") or len(comments))
            version = "3" if (config.get("api") or "cloud") == "cloud" else "2"
            base = config["base_url"].rstrip("/")
            while len(comments) < total:                    # the search result only carries the first comments
                r = fetch(client, "GET", f"{base}/rest/api/{version}/issue/{key}/comment?startAt={len(comments)}"
                                         f"&maxResults={PAGE}", headers=headers, what="Jira")
                more = r.json().get("comments") or []
                if not more:
                    break
                comments += more
            for c in comments:
                out += ["", f"## Comment by {_name(c.get('author'))} on {c.get('created', '')}", "",
                        adf_text(c.get("body")).strip()]
        return "\n".join(out).strip() + "\n"


def _fix_tz(value: Any) -> str | None:
    """Jira writes offsets as +0000; ISO parsing wants +00:00."""
    if not isinstance(value, str):
        return None
    if len(value) > 5 and value[-5] in "+-" and value[-4:].isdigit():
        return value[:-2] + ":" + value[-2:]
    return value
