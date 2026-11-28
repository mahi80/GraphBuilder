"""Web pages: a list of addresses and/or a sitemap, with an optional same-host crawl that respects robots.txt."""

from __future__ import annotations

import datetime as dt
import gzip
import io
import re
import time
import urllib.robotparser
from collections import deque
from collections.abc import Iterable
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urldefrag, urljoin, urlsplit

import httpx

from .base import (
    ConfigError,
    Connector,
    ConnectorError,
    Field,
    Item,
    child_text,
    fetch,
    html_to_text,
    item_limit,
    local,
    max_bytes,
    parse_time,
    register,
    safe_xml,
    slug,
    syntax_check,
    user_agent,
)

MAX_SITEMAPS = 20
MAX_CRAWL_DELAY_S = 5.0
_EXT = {"application/pdf": ".pdf", "text/plain": ".txt", "text/markdown": ".md", "application/json": ".json",
        "text/csv": ".csv"}


class _Links(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[str] = []
        self.title = ""
        self.nofollow = False
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: v or "" for k, v in attrs}
        if tag == "a" and a.get("href") and "nofollow" not in a.get("rel", "").lower():
            self.links.append(a["href"])
        elif tag == "title":
            self._in_title = True
        elif tag == "meta" and a.get("name", "").lower() == "robots" and "nofollow" in a.get("content", "").lower():
            self.nofollow = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data


def _norm(url: str) -> str:
    return urldefrag(url.strip())[0]


class _Robots:
    """robots.txt per host, fetched once per run."""

    def __init__(self, client: httpx.Client | None):
        self.client = client
        self.cache: dict[str, urllib.robotparser.RobotFileParser | None] = {}   # None = everything disallowed
        self.last_fetch: dict[str, float] = {}

    def _load(self, root: str) -> urllib.robotparser.RobotFileParser | None:
        rp = urllib.robotparser.RobotFileParser()
        try:
            r = fetch(self.client, "GET", root + "/robots.txt", allow=tuple(range(400, 500)), cap=512 * 1024)
        except ConnectorError as e:
            if e.status and e.status >= 500:
                return None                      # the site is in trouble: stay away (same as major crawlers)
            raise
        if r.status in (401, 403):
            return None
        rp.parse(r.text.splitlines() if r.status == 200 else [])
        return rp

    def allowed(self, url: str) -> bool:
        p = urlsplit(url)
        root = f"{p.scheme}://{p.netloc}"
        if root not in self.cache:
            self.cache[root] = self._load(root)
        rp = self.cache[root]
        return rp is not None and rp.can_fetch(user_agent(), url)

    def wait(self, url: str) -> None:
        """Honour Crawl-delay (capped) between requests to the same host."""
        p = urlsplit(url)
        root = f"{p.scheme}://{p.netloc}"
        rp = self.cache.get(root)
        delay = rp.crawl_delay(user_agent()) if rp else None
        if delay:
            gap = min(float(delay), MAX_CRAWL_DELAY_S) - (time.monotonic() - self.last_fetch.get(root, 0.0))
            if gap > 0:
                time.sleep(gap)
        self.last_fetch[root] = time.monotonic()


def sitemap_urls(client: httpx.Client | None, url: str, limit: int) -> list[tuple[str, dt.datetime | None]]:
    """Page addresses from a sitemap (follows sitemap indexes one level deep, reads .gz sitemaps)."""
    out: list[tuple[str, dt.datetime | None]] = []
    todo, seen = deque([url]), set()
    while todo and len(out) < limit and len(seen) < MAX_SITEMAPS:
        sm = todo.popleft()
        if sm in seen:
            continue
        seen.add(sm)
        r = fetch(client, "GET", sm, what=f"the sitemap {sm}")
        data = r.content
        if data[:2] == b"\x1f\x8b":
            with gzip.GzipFile(fileobj=io.BytesIO(data)) as gz:
                data = gz.read(max_bytes() + 1)
            if len(data) > max_bytes():
                raise ConnectorError(f"the sitemap {sm} is too large when unpacked")
        root = safe_xml(data, "sitemap")
        for el in root:
            loc = child_text(el, "loc")
            if not loc:
                continue
            if local(el.tag) == "sitemap":
                todo.append(loc)
            elif local(el.tag) == "url" and len(out) < limit:
                out.append((_norm(loc), parse_time(child_text(el, "lastmod"))))
    return out


def _filename(url: str, ctype: str, title: str) -> str:
    path = urlsplit(url).path
    base = path.rstrip("/").rsplit("/", 1)[-1]
    if ctype in _EXT:
        ext = _EXT[ctype]
        return base if base.lower().endswith(ext) else slug(base or title, "page") + ext
    return base or slug(title, "page")


@register
class WebConnector(Connector):
    kind = "web"
    label = "Web pages"
    description = "Fetch a list of pages and/or a sitemap; optionally follow links on the same site."
    fields = [
        Field("urls", "Page addresses", "list", help="One address per line. At least one address or a sitemap."),
        Field("sitemap_url", "Sitemap address", "url", help="A sitemap.xml (or sitemap index); every page in it is fetched."),
        Field("depth", "Link depth", "number", default=0,
              help="0 = only the listed pages; 1 = also pages they link to on the same site; and so on (max 5)."),
    ]

    def check(self, config: dict[str, Any]) -> None:
        if not config.get("urls") and not config.get("sitemap_url"):
            raise ConfigError("enter at least one page address or a sitemap address")
        if int(config.get("depth") or 0) > 5:
            raise ConfigError("link depth can be at most 5")
        for u in config.get("urls") or []:
            syntax_check(u)

    def list_items(self, config: dict[str, Any], since: dt.datetime | None,
                   client: httpx.Client | None = None) -> Iterable[Item]:
        limit, depth_max = item_limit(config), int(config.get("depth") or 0)
        robots = _Robots(client)
        queue: deque[tuple[str, int, dt.datetime | None]] = deque()
        for u in config.get("urls") or []:
            queue.append((_norm(u), 0, None))
        if config.get("sitemap_url"):
            for u, mod in sitemap_urls(client, config["sitemap_url"], limit):
                queue.append((u, 0, mod))
        hosts = {urlsplit(u).hostname for u, _, _ in queue}
        seen: set[str] = set()
        done: set[str] = set()
        n = fetched = 0
        while queue and n < limit and fetched < limit * 3:
            url, depth, modified = queue.popleft()
            if url in seen:
                continue
            seen.add(url)
            if not robots.allowed(url):
                continue
            robots.wait(url)
            fetched += 1
            try:
                r = fetch(client, "GET", url, allow=(404, 410), headers={"Accept": "text/html,*/*;q=0.8"})
            except ConnectorError as e:
                n += 1
                yield Item(external_id=url, url=url, title=url, load=_raiser(e))
                continue
            if r.status in (404, 410):
                continue                                    # no longer there: the run marks it gone
            final = _norm(r.url)
            if final != url:
                if final in done or (depth > 0 and urlsplit(final).hostname not in hosts):
                    continue
                seen.add(final)
                hosts.add(urlsplit(final).hostname)
            done.add(final)
            ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
            if not modified:
                modified = parse_time(r.headers.get("last-modified"))
            if ctype in ("text/html", "application/xhtml+xml") or (not ctype and b"<html" in r.content[:2000].lower()):
                parser = _Links()
                try:
                    parser.feed(r.text)
                except Exception:      # malformed markup: keep whatever was parsed so far
                    pass
                title = re.sub(r"\s+", " ", parser.title).strip() or final
                if depth < depth_max and not parser.nofollow:
                    for href in parser.links:
                        link = _norm(urljoin(final, href))
                        p = urlsplit(link)
                        if p.scheme in ("http", "https") and p.hostname in hosts and link not in seen:
                            queue.append((link, depth + 1, None))
                text = html_to_text(r.content)
                n += 1
                yield Item(external_id=final, title=title, url=final, updated_at=modified,
                           filename=slug(title, "page") + ".md", data=f"# {title}\n\nSource: {final}\n\n{text}\n")
            else:
                n += 1
                name = _filename(final, ctype, "")
                yield Item(external_id=final, title=name, url=final, updated_at=modified, filename=name,
                           data=r.content)


def _raiser(e: Exception):
    def load() -> bytes:
        raise e

    return load
