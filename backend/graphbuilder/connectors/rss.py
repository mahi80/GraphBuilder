"""RSS 2.0 / RSS 1.0 / Atom feeds: every entry becomes one document."""

from __future__ import annotations

import datetime as dt
import hashlib
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from typing import Any
from urllib.parse import urljoin

import httpx

from .base import (
    Connector,
    ConnectorError,
    Field,
    Item,
    child_text,
    fetch,
    html_to_text,
    item_limit,
    local,
    parse_time,
    register,
    safe_xml,
    slug,
    syntax_check,
)

MAX_PAGES = 20


def _atom_link(el: ET.Element, rel: str) -> str:
    for c in el:
        if local(c.tag) == "link" and c.get("href") and (c.get("rel") or "alternate") == rel:
            return c.get("href") or ""
    return ""


def _body(el: ET.Element) -> str:
    """Longest of the content-carrying children (content:encoded, content, description, summary)."""
    best = ""
    for c in el:
        if local(c.tag) in ("encoded", "content", "description", "summary"):
            raw = "".join(c.itertext()) if len(c) else (c.text or "")       # Atom xhtml content has child elements
            if len(raw) > len(best):
                best = raw
    return html_to_text(best) if best else ""


def parse_feed(data: bytes, base_url: str) -> tuple[list[Item], str]:
    """Entries of one feed page and the address of the next page (RFC 5005 `rel="next"`), if any."""
    root = safe_xml(data, "feed")
    kind = local(root.tag)
    if kind == "feed":                               # Atom
        entries, next_url = [e for e in root if local(e.tag) == "entry"], _atom_link(root, "next")
    elif kind in ("rss", "RDF"):
        channel = next((c for c in root if local(c.tag) == "channel"), root)
        entries = [e for e in root.iter() if local(e.tag) == "item"]
        next_url = _atom_link(channel, "next")
    else:
        raise ConnectorError(f"the address returned <{kind}>, not an RSS or Atom feed",
                             "Use the feed address (often ending in /feed, /rss or .xml), not the web page.")
    items: list[Item] = []
    for e in entries:
        title = child_text(e, "title")
        link = _atom_link(e, "alternate") or child_text(e, "link")
        link = urljoin(base_url, link) if link else ""
        text = _body(e)
        ext_id = child_text(e, "guid", "id") or link or hashlib.sha256(f"{title}\n{text}".encode()).hexdigest()
        when = parse_time(child_text(e, "updated", "pubDate", "published", "date"))
        author = child_text(e, "creator", "author")
        if not author:
            for c in e:
                if local(c.tag) == "author":
                    author = child_text(c, "name")
        head = [f"# {title or link or ext_id}", ""]
        if link:
            head.append(f"Source: {link}")
        if when:
            head.append(f"Published: {when.date().isoformat()}")
        if author:
            head.append(f"Author: {author}")
        items.append(Item(external_id=ext_id, title=title or link or ext_id, url=link, updated_at=when,
                          filename=slug(title or ext_id, "entry") + ".md", data="\n".join(head) + f"\n\n{text}\n"))
    return items, (urljoin(base_url, next_url) if next_url else "")


@register
class RssConnector(Connector):
    kind = "rss"
    label = "RSS / Atom feed"
    description = "Read the entries of one or more feeds (title, text, link)."
    fields = [Field("urls", "Feed addresses", "list", required=True, help="One feed address per line.")]

    def check(self, config: dict[str, Any]) -> None:
        for u in config.get("urls") or []:
            syntax_check(u)

    def list_items(self, config: dict[str, Any], since: dt.datetime | None,
                   client: httpx.Client | None = None) -> Iterable[Item]:
        limit, n, seen = item_limit(config), 0, set()
        for feed in config["urls"]:
            url, pages = feed, 0
            while url and pages < MAX_PAGES and n < limit:
                pages += 1
                r = fetch(client, "GET", url, what=f"the feed {feed}",
                          headers={"Accept": "application/atom+xml, application/rss+xml, application/xml;q=0.9, */*;q=0.5"})
                items, url = parse_feed(r.content, r.url)
                for it in items:
                    if it.external_id in seen or n >= limit:
                        continue
                    seen.add(it.external_id)
                    n += 1
                    yield it
