"""Notion: the pages of databases and/or individual pages, with their blocks rendered as Markdown."""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Iterable, Iterator
from typing import Any

import httpx

from .base import ConfigError, Connector, ConnectorError, Field, Item, fetch, item_limit, parse_time, register, secret, slug

API = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"
MAX_DEPTH = 6
_ID = re.compile(r"(?<![0-9a-fA-F])(?:[0-9a-fA-F]{32}|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})(?![0-9a-fA-F])")


def clean_id(value: str) -> str:
    """Accept a bare id, a dashed id or a pasted page address."""
    m = _ID.findall(value.split("?")[0])
    if not m:
        raise ConfigError(f"'{value[:60]}' is not a Notion id (32 letters and digits, from the page address)")
    return m[-1].replace("-", "").lower()


def rich(parts: list[dict[str, Any]] | None) -> str:
    out = ""
    for p in parts or []:
        t = p.get("plain_text") or (p.get("text") or {}).get("content") or ""
        a = p.get("annotations") or {}
        if a.get("code"):
            t = f"`{t}`"
        if a.get("bold"):
            t = f"**{t}**"
        if a.get("italic"):
            t = f"*{t}*"
        if p.get("href"):
            t = f"[{t}]({p['href']})"
        out += t
    return out


def prop_text(p: dict[str, Any]) -> str:
    """A database property as text (common types; others are skipped)."""
    t = p.get("type", "")
    v = p.get(t)
    if v is None or v == [] or v == "":
        return ""
    if t in ("title", "rich_text"):
        return rich(v)
    if t in ("select", "status"):
        return v.get("name", "")
    if t == "multi_select":
        return ", ".join(x.get("name", "") for x in v)
    if t == "date":
        return v.get("start", "") + (f" to {v['end']}" if v.get("end") else "")
    if t == "people":
        return ", ".join(x.get("name") or "" for x in v)
    if t == "checkbox":
        return "yes" if v else "no"
    if t in ("number", "url", "email", "phone_number", "created_time", "last_edited_time"):
        return str(v)
    return ""


def page_title(page: dict[str, Any]) -> str:
    for p in (page.get("properties") or {}).values():
        if p.get("type") == "title":
            return rich(p.get("title")).strip()
    return ""


class _Api:
    def __init__(self, config: dict[str, Any], client: httpx.Client | None):
        self.client = client
        self.headers = {"Authorization": f"Bearer {secret(config, 'token_env', required=True)}",
                        "Notion-Version": NOTION_VERSION, "Accept": "application/json"}

    def call(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        r = fetch(self.client, method, f"{API}{path}", headers=self.headers, json_body=body, allow=(404,), what="Notion")
        if r.status == 404:
            raise ConnectorError(
                "Notion could not find that page or database (HTTP 404)",
                "Open it in Notion, choose ··· → Connections, and add your integration: pages are invisible to an "
                "integration until they are shared with it.", 404)
        return r.json()

    def database_pages(self, db: str) -> Iterator[dict[str, Any]]:
        cursor = None
        while True:
            body: dict[str, Any] = {"page_size": 100}
            if cursor:
                body["start_cursor"] = cursor
            data = self.call("POST", f"/databases/{db}/query", body)
            yield from data.get("results") or []
            cursor = data.get("next_cursor")
            if not data.get("has_more") or not cursor:
                return

    def children(self, block: str) -> Iterator[dict[str, Any]]:
        cursor = ""
        while True:
            data = self.call("GET", f"/blocks/{block}/children?page_size=100" + (f"&start_cursor={cursor}" if cursor else ""))
            yield from data.get("results") or []
            cursor = data.get("next_cursor") or ""
            if not data.get("has_more") or not cursor:
                return

    def markdown(self, block_id: str, depth: int = 0) -> list[str]:
        lines: list[str] = []
        indent = "  " * depth
        for b in self.children(block_id):
            t = b.get("type", "")
            d = b.get(t) or {}
            text = rich(d.get("rich_text"))
            kids = bool(b.get("has_children")) and depth < MAX_DEPTH
            if t.startswith("heading_"):
                lines += [f"{'#' * (int(t[-1]) + 1)} {text}", ""]
            elif t in ("bulleted_list_item", "toggle"):
                lines.append(f"{indent}- {text}")
            elif t == "numbered_list_item":
                lines.append(f"{indent}1. {text}")
            elif t == "to_do":
                lines.append(f"{indent}- [{'x' if d.get('checked') else ' '}] {text}")
            elif t in ("quote", "callout"):
                lines += [f"> {text}", ""]
            elif t == "code":
                lines += [f"```{d.get('language', '')}", rich(d.get("rich_text")), "```", ""]
            elif t == "divider":
                lines += ["---", ""]
            elif t == "table_row":
                lines.append("| " + " | ".join(rich(c) for c in d.get("cells") or []) + " |")
            elif t in ("child_page", "child_database"):
                lines += [f"[{t.replace('_', ' ')}: {d.get('title', '')}]", ""]
                kids = False                               # a page of its own: list it separately to ingest it
            elif t in ("bookmark", "embed", "link_preview", "video", "image", "file", "pdf"):
                url = d.get("url") or (d.get("external") or {}).get("url") or ""
                caption = rich(d.get("caption"))
                if url or caption:
                    lines += [f"[{caption or t}]({url})" if (d.get("url") or (d.get("external") or {}).get("url"))
                              else caption, ""]
            elif t == "equation":
                lines += [f"$$ {d.get('expression', '')} $$", ""]
            elif text:
                lines += [f"{indent}{text}", ""]
            if kids:
                lines += self.markdown(b["id"], depth + 1)
        return lines


@register
class NotionConnector(Connector):
    kind = "notion"
    label = "Notion"
    description = "Pages of Notion databases, or individual pages, converted to Markdown."
    fields = [
        Field("database_ids", "Database ids", "list", help="Ids or addresses of databases; every row (page) is ingested."),
        Field("page_ids", "Page ids", "list", help="Ids or addresses of individual pages."),
        Field("token_env", "Integration token variable", secret_env=True, required=True,
              help="Variable holding the internal integration secret. Share each page / database with the integration."),
    ]

    def check(self, config: dict[str, Any]) -> None:
        if not config.get("database_ids") and not config.get("page_ids"):
            raise ConfigError("enter at least one database id or page id")
        for key in ("database_ids", "page_ids"):
            if config.get(key):
                config[key] = [clean_id(v) for v in config[key]]

    def list_items(self, config: dict[str, Any], since: dt.datetime | None,
                   client: httpx.Client | None = None) -> Iterable[Item]:
        api, limit, n, seen = _Api(config, client), item_limit(config), 0, set()

        def pages() -> Iterator[dict[str, Any]]:
            for db in config.get("database_ids") or []:
                yield from api.database_pages(clean_id(db))
            for pid in config.get("page_ids") or []:
                yield api.call("GET", f"/pages/{clean_id(pid)}")

        for page in pages():
            pid = str(page.get("id", "")).replace("-", "")
            if not pid or pid in seen or page.get("archived") or page.get("in_trash"):
                continue
            if n >= limit:
                return
            seen.add(pid)
            n += 1
            title = page_title(page) or "Untitled"
            yield Item(external_id=pid, title=title, url=page.get("url", ""),
                       updated_at=parse_time(page.get("last_edited_time")),
                       version=str(page.get("last_edited_time") or ""), filename=slug(title, "page") + ".md",
                       load=lambda p=page, t=title: self._doc(api, p, t))

    @staticmethod
    def _doc(api: _Api, page: dict[str, Any], title: str) -> str:
        out = [f"# {title}", ""]
        for name, p in (page.get("properties") or {}).items():
            if p.get("type") != "title" and (val := prop_text(p)):
                out.append(f"{name}: {val}")
        out.append("")
        out += api.markdown(page["id"])
        return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip() + "\n"
