"""Every connector kind against httpx.MockTransport: pagination, credentials from environment variables, error
statuses in plain language, and incremental behaviour (second run = nothing new, changed, vanished)."""

import base64
import datetime as dt
import gzip
import json

import httpx

from graphbuilder import http_retry, jobs
from graphbuilder.connectors import jira as jira_mod
from graphbuilder.connectors import notion as notion_mod
from graphbuilder.connectors import rss as rss_mod
from graphbuilder.connectors.s3 import sigv4_headers

from .test_connectors import conn_env, counts, items, make, sync  # noqa: F401  (conn_env is an autouse fixture)


def html(title: str, body: str) -> httpx.Response:
    return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"},
                          text=f"<html><head><title>{title}</title></head><body>{body}</body></html>")


def xml(text: str, status: int = 200) -> httpx.Response:
    return httpx.Response(status, headers={"content-type": "application/xml"}, text=text)


# ── web ──────────────────────────────────────────────────────────────────────────────────────────────────────
class Site:
    def __init__(self):
        self.requests: list[str] = []
        self.robots = "User-agent: *\nDisallow: /private\nCrawl-delay: 1\n"
        self.pages = {
            "/": html("Home", '<p>Welcome to the plant wiki.</p><a href="/a">A</a> <a href="/a#top">A again</a>'
                              '<a href="/private/x">secret</a><a href="https://other.test/z">elsewhere</a>'
                              '<a href="/notes.txt">notes</a><a href="/missing">old</a><a href="/boom">bad</a>'
                              '<a href="mailto:x@y.z">mail</a><a rel="nofollow" href="/nofollow">nf</a>'
                              '<a href="/old">moved</a>'),
            "/a": html("Page A", '<p>Pump P-101 feeds reactor R-2.</p><a href="/b">deeper</a>'),
            "/b": html("Page B", "<p>Too deep.</p>"),
            "/new": html("New home", "<p>This page moved here.</p>"),
            "/notes.txt": httpx.Response(200, headers={"content-type": "text/plain", "last-modified":
                                                       "Sat, 01 Mar 2025 10:00:00 GMT"}, text="Plain notes about valves."),
        }

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req.url.path)
        assert req.headers["user-agent"] == "GraphBuilderBot/1.0"
        if req.url.host != "site.test":
            return httpx.Response(200, text="should never be fetched")
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text=self.robots) if self.robots is not None else httpx.Response(404)
        if req.url.path == "/old":
            return httpx.Response(302, headers={"location": "/new"})
        if req.url.path == "/boom":
            return httpx.Response(500)
        return self.pages.get(req.url.path) or httpx.Response(404)


def test_web_crawl_respects_robots_depth_and_host(client):
    site = Site()
    cid = make(client, "web", {"urls": ["https://site.test/"], "depth": 1})
    st = sync(cid, site)
    got = items(cid)
    assert set(got) == {"https://site.test/", "https://site.test/a", "https://site.test/notes.txt", "https://site.test/new"}
    assert counts(st) == (4, 0, 0, 0, 1) and "server error" in st["errors"][0]          # /boom
    assert "/private/x" not in site.requests and "/b" not in site.requests and "/nofollow" not in site.requests
    assert site.requests.count("/robots.txt") == 1 and site.requests.count("/a") == 1 and site.requests.count("/boom") == 4
    assert got["https://site.test/a"].title == "Page A" and got["https://site.test/notes.txt"].updated_at is not None
    docs = {d["filename"] for d in client.get("/api/workspaces/w1/documents").json()}
    assert docs == {"my web/Home.md", "my web/Page-A.md", "my web/notes.txt", "my web/New-home.md"}

    assert counts(sync(cid, site))[:4] == (0, 0, 4, 0)                                   # second run: nothing new
    site.pages["/a"] = html("Page A", "<p>Pump P-101 now feeds reactor R-3.</p>")
    site.pages["/"] = html("Home", '<p>Welcome to the plant wiki.</p><a href="/a">A</a>')
    st = sync(cid, site)                                           # /a changed; notes, /new no longer linked; / changed
    assert counts(st) == (0, 2, 0, 2, 0)
    assert items(cid)["https://site.test/notes.txt"].status == "gone"
    del site.pages["/a"]                                           # 404 -> gone
    assert counts(sync(cid, site)) == (0, 0, 1, 1, 0)


def test_web_robots_edge_cases_and_binary_pages(client):
    site = Site()
    site.robots = "User-agent: GraphBuilderBot\nDisallow: /\n"
    cid = make(client, "web", {"urls": ["https://site.test/", "https://site.test/a"]})
    assert sync(cid, site)["listed"] == 0 and site.requests == ["/robots.txt"]
    site.robots = None                                             # no robots.txt: everything allowed
    assert sync(cid, site)["new"] == 2

    def forbidden(req: httpx.Request) -> httpx.Response:
        return httpx.Response(403) if req.url.path == "/robots.txt" else html("x", "y")

    assert sync(cid, forbidden)["listed"] == 0                     # robots.txt itself forbidden: stay out

    def broken(req: httpx.Request) -> httpx.Response:
        return httpx.Response(503) if req.url.path == "/robots.txt" else html("x", "y")

    assert sync(cid, broken)["listed"] == 0

    def files(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.path == "/report":
            return httpx.Response(200, headers={"content-type": "text/csv"}, text="pump,flow\nP-101,12\n")
        if req.url.path == "/raw":
            return httpx.Response(200, content=b"<HTML><body><p>No content type at all.</p></body></html>")
        return httpx.Response(200, headers={"content-type": "application/octet-stream"}, content=b"plain bytes of text")

    cid2 = make(client, "web", {"urls": ["https://site.test/report", "https://site.test/raw", "https://site.test/dl/data.txt",
                                         "https://site.test/"]}, name="files")
    assert sync(cid2, files)["new"] == 4
    names = {i.title for i in items(cid2).values()}
    assert {"report.csv", "data.txt", "page", "https://site.test/raw"} == names


def test_web_sitemap_index_gzip_and_refusals(client):
    def site(req: httpx.Request) -> httpx.Response:
        p = req.url.path
        if p == "/robots.txt":
            return httpx.Response(404)
        if p == "/sitemap.xml":
            return xml('<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><sitemap><loc>'
                       "https://site.test/sm1.xml.gz</loc></sitemap><sitemap><loc>https://site.test/sitemap.xml</loc>"
                       "</sitemap><sitemap></sitemap></sitemapindex>")
        if p == "/sm1.xml.gz":
            body = ('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                    "<url><loc>https://site.test/p1</loc><lastmod>2025-02-03</lastmod></url>"
                    "<url><loc>https://site.test/p2</loc></url></urlset>")
            return httpx.Response(200, content=gzip.compress(body.encode()))
        if p == "/evil.xml":
            return xml('<?xml version="1.0"?><!DOCTYPE urlset [<!ENTITY x "y">]><urlset><url><loc>&x;</loc></url></urlset>')
        return html(f"Page {p}", f"<p>Body of {p}.</p>")

    cid = make(client, "web", {"sitemap_url": "https://site.test/sitemap.xml"})
    st = sync(cid, site)
    got = items(cid)
    assert st["new"] == 2 and set(got) == {"https://site.test/p1", "https://site.test/p2"}
    assert got["https://site.test/p1"].updated_at.date() == dt.date(2025, 2, 3)
    bad = make(client, "web", {"sitemap_url": "https://site.test/evil.xml"}, name="evil")
    st = sync(bad, site)
    assert "DOCTYPE or ENTITY" in st["error"] and st["listed"] == 0


def test_web_item_limit(client):
    def site(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        n = int(req.url.path.strip("/") or 0)
        return html(f"P{n}", f'<p>Page number {n}.</p><a href="/{n + 1}">next</a>')

    cid = make(client, "web", {"urls": ["https://site.test/0"], "depth": 5, "limit": 3})
    st = sync(cid, site)
    assert st["listed"] == 3 and st["new"] == 3


# ── rss ──────────────────────────────────────────────────────────────────────────────────────────────────────
RSS = """<?xml version="1.0"?><rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/"
 xmlns:atom="http://www.w3.org/2005/Atom" xmlns:dc="http://purl.org/dc/elements/1.1/"><channel><title>Plant news</title>
<atom:link rel="next" href="/feed?page=2"/>
<item><title>Line 2 restarted</title><link>https://news.test/line-2</link><guid>n-1</guid>
<pubDate>Sat, 01 Mar 2025 10:00:00 GMT</pubDate><dc:creator>Asha</dc:creator><description>short</description>
<content:encoded><![CDATA[<p>Line 2 restarted after <b>maintenance</b>.</p>]]></content:encoded></item>
<item><title>No guid</title><link>/relative</link><description>Only a description here.</description></item>
</channel></rss>"""
ATOM = """<feed xmlns="http://www.w3.org/2005/Atom"><title>More</title>
<entry><id>tag:news.test,2025:3</id><title>Atom entry</title><link rel="alternate" href="https://news.test/atom-3"/>
<updated>2025-03-02T08:00:00Z</updated><author><name>Ravi</name></author>
<content type="xhtml"><div xmlns="http://www.w3.org/1999/xhtml"><p>Compressor C-4 was replaced.</p></div></content></entry>
<entry><id>n-1</id><title>Duplicate of n-1</title><summary>ignored</summary></entry>
<entry><summary>Anonymous entry without id, title or link.</summary></entry></feed>"""


def test_rss_and_atom_with_pagination(client):
    state = {"rss": RSS, "pages": []}

    def feed(req: httpx.Request) -> httpx.Response:
        state["pages"].append(str(req.url))
        return xml(ATOM if req.url.params.get("page") == "2" else state["rss"])

    cid = make(client, "rss", {"urls": ["https://news.test/feed"]})
    st = sync(cid, feed)
    got = items(cid)
    assert st["new"] == 4 and state["pages"] == ["https://news.test/feed", "https://news.test/feed?page=2"]
    assert {"n-1", "https://news.test/relative", "tag:news.test,2025:3"} <= set(got)
    assert got["n-1"].url == "https://news.test/line-2" and got["n-1"].updated_at is not None
    its, nxt = rss_mod.parse_feed(RSS.encode(), "https://news.test/feed")
    assert nxt == "https://news.test/feed?page=2" and "Line 2 restarted after maintenance ." in its[0].content().decode()
    assert "Author: Asha" in its[0].content().decode() and "Published: 2025-03-01" in its[0].content().decode()
    atom, _ = rss_mod.parse_feed(ATOM.encode(), "https://news.test/feed")
    assert "Compressor C-4 was replaced." in atom[0].content().decode() and "Author: Ravi" in atom[0].content().decode()

    assert counts(sync(cid, feed)) == (0, 0, 4, 0, 0)
    state["rss"] = RSS.replace("after <b>maintenance</b>", "after a long <b>maintenance</b>").replace(
        "<item><title>No guid</title><link>/relative</link><description>Only a description here.</description></item>", "")
    assert counts(sync(cid, feed)) == (0, 1, 2, 1, 0)             # one entry edited, one dropped from the feed


def test_rss_refusals_and_errors(client):
    cid = make(client, "rss", {"urls": ["https://news.test/feed"]})
    bomb = '<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">]><rss><channel><item><title>&lol;</title></item></channel></rss>'
    assert "DOCTYPE or ENTITY" in sync(cid, lambda r: xml(bomb))["error"]
    assert "not an RSS or Atom feed" in sync(cid, lambda r: xml("<html><body>a web page</body></html>"))["error"]
    assert "not valid XML" in sync(cid, lambda r: xml("this is not xml"))["error"]
    st = sync(cid, lambda r: httpx.Response(401))
    assert st["error"] == "the feed https://news.test/feed rejected the credentials (HTTP 401)" and st["hint"]
    assert "was not found (HTTP 404)" in sync(cid, lambda r: httpx.Response(404))["error"]
    n = {"calls": 0}

    def limited(req: httpx.Request) -> httpx.Response:
        n["calls"] += 1
        return httpx.Response(429, headers={"retry-after": "2"})

    assert "rate limiting us (HTTP 429)" in sync(cid, limited)["error"] and n["calls"] == 4   # retried, then reported
    rdf = ('<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns="http://purl.org/rss/1.0/">'
           "<channel><title>t</title></channel><item><title>RSS 1.0 item</title><link>https://news.test/r</link>"
           "<description>Old style feed.</description></item></rdf:RDF>")
    assert sync(cid, lambda r: xml(rdf))["new"] == 1


# ── github ───────────────────────────────────────────────────────────────────────────────────────────────────
class GitHub:
    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.tree = [{"path": "README.md", "type": "blob", "sha": "s1"}, {"path": "docs", "type": "tree", "sha": "t1"},
                     {"path": "docs/guide.md", "type": "blob", "sha": "s2"}, {"path": "src/app.py", "type": "blob", "sha": "s3"}]
        self.files = {"README.md": "# Readme\n\nThe gateway routes requests.", "docs/guide.md": "# Guide\n\nUse vLLM."}
        self.status = 200
        self.headers: dict[str, str] = {}

    def paths(self) -> list[str]:
        return [r.url.path for r in self.requests]

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        assert req.headers["authorization"] == "Bearer gh-token" and req.headers["x-github-api-version"] == "2022-11-28"
        if self.status != 200:
            return httpx.Response(self.status, headers=self.headers, json={"message": "API rate limit exceeded"})
        p, q = req.url.path, req.url.params
        if p == "/repos/o/r":
            return httpx.Response(200, json={"default_branch": "main"})
        if p == "/repos/o/r/git/trees/main":
            assert q["recursive"] == "1"
            return httpx.Response(200, json={"sha": "root", "tree": self.tree, "truncated": False})
        if p.startswith("/repos/o/r/contents/"):
            assert req.headers["accept"] == "application/vnd.github.raw+json" and q["ref"] == "main"
            name = p.removeprefix("/repos/o/r/contents/")
            return httpx.Response(200, text=self.files[name]) if name in self.files else httpx.Response(404)
        if p == "/repos/o/r/issues":
            if q.get("page") == "2":
                return httpx.Response(200, json=[{"number": 3, "title": "Second page issue", "state": "closed",
                                                  "updated_at": "2025-01-02T00:00:00Z", "body": None, "comments": 0}])
            return httpx.Response(200, headers={"link": '<https://api.github.com/repos/o/r/issues?page=2>; rel="next", '
                                                        '<https://api.github.com/repos/o/r/issues?page=2>; rel="last"'},
                                  json=[{"number": 1, "title": "Router drops requests", "state": "open", "comments": 2,
                                         "html_url": "https://github.com/o/r/issues/1", "updated_at": "2025-01-05T00:00:00Z",
                                         "user": {"login": "mona"}, "labels": [{"name": "bug"}], "body": "It times out."},
                                        {"number": 2, "title": "A pull request", "pull_request": {}, "comments": 0}])
        if p == "/repos/o/r/issues/1/comments":
            return httpx.Response(200, json=[{"user": {"login": "li"}, "created_at": "2025-01-03", "body": "Seen on GPU nodes."},
                                             {"user": None, "created_at": "2025-01-04", "body": "Fixed in 1.2."}])
        return httpx.Response(404)


def test_github_files_issues_and_incremental(client, monkeypatch):
    monkeypatch.setenv("GB_CONN_GH", "gh-token")
    gh = GitHub()
    cid = make(client, "github", {"repo": "o/r", "token_env": "GB_CONN_GH", "include_issues": True})
    st = sync(cid, gh)
    got = items(cid)
    assert counts(st) == (4, 0, 0, 0, 0) and set(got) == {"file:README.md", "file:docs/guide.md", "issue:1", "issue:3"}
    assert got["file:docs/guide.md"].url == "https://github.com/o/r/blob/main/docs/guide.md" and got["file:README.md"].version == "s1"
    assert got["issue:1"].title == "#1 Router drops requests" and got["issue:1"].url.endswith("/issues/1")
    docs = {d["filename"] for d in client.get("/api/workspaces/w1/documents").json()}
    assert docs == {"my github/README.md", "my github/docs/guide.md", "my github/issue-1.md", "my github/issue-3.md"}
    assert "/repos/o/r/contents/src/app.py" not in gh.paths()        # not matched by **/*.md

    gh.requests.clear()
    assert counts(sync(cid, gh)) == (0, 0, 4, 0, 0)                 # second run: nothing new ...
    assert not any("/contents/" in p or "/comments" in p for p in gh.paths())   # ... and nothing downloaded again

    gh.tree[2]["sha"], gh.files["docs/guide.md"] = "s2b", "# Guide\n\nUse vLLM 0.6 with the router."
    gh.tree.pop(0)                                                  # README deleted in the repository
    assert counts(sync(cid, gh)) == (0, 1, 2, 1, 0)
    assert items(cid)["file:README.md"].status == "gone" and items(cid)["file:docs/guide.md"].version == "s2b"


def test_github_issue_document_and_branch_setting(client, monkeypatch):
    monkeypatch.setenv("GB_CONN_GH", "gh-token")
    gh = GitHub()
    cid = make(client, "github", {"repo": "o/r", "branch": "main", "paths": ["docs/**"], "token_env": "GB_CONN_GH",
                                  "include_issues": True, "limit": 2})
    from graphbuilder.connectors.base import KINDS
    from graphbuilder.connectors.models import Connector
    from graphbuilder.db import session_scope

    with session_scope() as s:
        cfg = s.get(Connector, cid).config
    from .test_connectors import mock

    listed = list(KINDS["github"].list_items(cfg, None, mock(gh)))
    assert [i.external_id for i in listed] == ["file:docs/guide.md", "issue:1"] and "/repos/o/r" not in gh.paths()
    doc = listed[1].content().decode()
    assert "# #1 Router drops requests" in doc and "Labels: bug" in doc and "It times out." in doc
    assert "## Comment by li on 2025-01-03" in doc and "Fixed in 1.2." in doc
    only_files = list(KINDS["github"].list_items({**cfg, "limit": 1}, None, mock(gh)))
    assert len(only_files) == 1


def test_github_errors_in_plain_language(client, monkeypatch):
    cid = make(client, "github", {"repo": "o/r", "token_env": "GB_CONN_GH"})
    st = sync(cid, lambda r: httpx.Response(500))
    assert st["error"] == "environment variable GB_CONN_GH is not set on this server" and "Set it" in st["hint"]
    monkeypatch.setenv("GB_CONN_GH", "gh-token")
    gh = GitHub()
    gh.status = 401
    assert "GitHub (o/r) rejected the credentials (HTTP 401)" in sync(cid, gh)["error"]
    gh.status = 404
    assert "was not found (HTTP 404)" in sync(cid, gh)["error"]
    gh.status, gh.headers = 403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1767225600"}
    st = sync(cid, gh)
    assert st["error"] == "GitHub's rate limit is used up (resets 00:00 UTC)" and st["hint"] == "Wait for the reset."
    gh.status, gh.headers = 429, {"retry-after": "1"}
    assert "rate limit is used up" in sync(cid, gh)["error"] and len(gh.requests) >= 4     # retried with backoff first

    def no_access(req: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"message": "Resource not accessible by personal access token"})

    assert "refused access to o/r (HTTP 403)" in sync(cid, no_access)["error"]

    def no_branch(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"default_branch": "dev"}) if req.url.path == "/repos/o/r" else httpx.Response(404)

    assert "branch 'dev' or repository o/r was not found" in sync(cid, no_branch)["error"]

    def empty_repo(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={}) if req.url.path == "/repos/o/r" else httpx.Response(409)

    st = sync(cid, empty_repo)
    assert st["error"] == "" and st["listed"] == 0

    flaky = {"n": 0}

    def recovers(req: httpx.Request) -> httpx.Response:
        flaky["n"] += 1
        return httpx.Response(429, headers={"retry-after": "1"}) if flaky["n"] == 1 else GitHub()(req)

    assert sync(cid, recovers)["new"] == 2                          # one 429, then the retry succeeds


def test_github_anonymous_enterprise_truncated_tree_and_bad_links(client):
    def ghe(req: httpx.Request) -> httpx.Response:
        assert "authorization" not in req.headers and req.url.host == "git.corp.test"
        p = req.url.path
        if p == "/api/v3/repos/o/r/git/trees/rel%2F1" or p == "/api/v3/repos/o/r/git/trees/rel/1":
            return httpx.Response(200, json={"sha": "root", "tree": [], "truncated": True})
        if p == "/api/v3/repos/o/r/git/trees/root":
            return httpx.Response(200, json={"tree": [{"path": "docs", "type": "tree", "sha": "d1"},
                                                      {"path": "a.md", "type": "blob", "sha": "x1"}]})
        if p == "/api/v3/repos/o/r/git/trees/d1":
            return httpx.Response(200, json={"tree": [{"path": "deep.md", "type": "blob", "sha": "x2"},
                                                      {"path": "pic.png", "type": "blob", "sha": "x3"}]})
        if "/contents/" in p:
            return httpx.Response(200, text=f"Content of {p}")
        if p.endswith("/issues"):
            return httpx.Response(200, headers={"link": '<https://evil.test/steal>; rel="next"'}, json=[])
        return httpx.Response(404)

    cid = make(client, "github", {"repo": "o/r", "branch": "rel/1", "api_url": "https://git.corp.test/api/v3"})
    st = sync(cid, ghe)
    got = items(cid)
    assert st["new"] == 2 and set(got) == {"file:a.md", "file:docs/deep.md"}
    assert got["file:docs/deep.md"].url == "https://git.corp.test/o/r/blob/rel/1/docs/deep.md"
    cid2 = make(client, "github", {"repo": "o/r", "branch": "rel/1", "api_url": "https://git.corp.test/api/v3",
                                   "include_issues": True}, name="issues")
    assert "pagination link to another host" in sync(cid2, ghe)["error"]
    st = sync(cid, lambda r: httpx.Response(403, headers={"x-ratelimit-remaining": "0"}))
    assert "configure a token" in st["hint"]


# ── jira ─────────────────────────────────────────────────────────────────────────────────────────────────────
ADF = {"type": "doc", "content": [
    {"type": "heading", "attrs": {"level": 2}, "content": [{"type": "text", "text": "Steps"}]},
    {"type": "paragraph", "content": [{"type": "text", "text": "Valve V-12 sticks"}, {"type": "hardBreak"},
                                      {"type": "mention", "attrs": {"text": "@Asha"}},
                                      {"type": "inlineCard", "attrs": {"url": "https://wiki.test/v12"}},
                                      {"type": "date", "attrs": {"timestamp": "1740787200000"}}]},
    {"type": "bulletList", "content": [{"type": "listItem", "content": [
        {"type": "paragraph", "content": [{"type": "text", "text": "open it"}]}]}]},
    {"type": "codeBlock", "content": [{"type": "text", "text": "reset()"}]},
    {"type": "table", "content": [{"type": "tableRow", "content": [
        {"type": "tableCell", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "cell"}]}]}]}]},
]}


def test_jira_adf_to_text():
    text = jira_mod.adf_text(ADF)
    assert "## Steps" in text and "Valve V-12 sticks\n@Ashahttps://wiki.test/v122025-03-01" in text
    assert "- open it" in text and "```\nreset()\n```" in text and "cell |" in text
    assert jira_mod.adf_text(None) == "" and jira_mod.adf_text("plain") == "plain" and jira_mod.adf_text(7) == "7"
    assert jira_mod._fix_tz("2025-03-01T10:00:00.000+0530") == "2025-03-01T10:00:00.000+05:30"
    assert jira_mod._fix_tz(None) is None and jira_mod._fix_tz("2025-03-01") == "2025-03-01"


def test_jira_cloud_search_pagination_auth_and_comments(client, monkeypatch):
    monkeypatch.setenv("GB_CONN_JIRA_EMAIL", "bot@corp.test")
    monkeypatch.setenv("GB_CONN_JIRA_TOKEN", "jira-token")
    state = {"updated": "2025-03-01T10:00:00.000+0000", "second": True, "calls": []}

    def jira(req: httpx.Request) -> httpx.Response:
        state["calls"].append(req.url.path)
        assert req.headers["authorization"] == "Basic " + base64.b64encode(b"bot@corp.test:jira-token").decode()
        p, q = req.url.path, req.url.params
        if p == "/rest/api/3/search/jql":
            assert q["jql"] == "project = OPS" and "comment" in q["fields"]
            if q.get("nextPageToken") == "tok2":
                issues = [{"key": "OPS-2", "fields": {"summary": "Second", "updated": "2025-02-01T00:00:00.000+0000",
                                                      "description": None}}] if state["second"] else []
                return httpx.Response(200, json={"issues": issues, "isLast": True})
            return httpx.Response(200, json={"nextPageToken": "tok2", "issues": [{"key": "OPS-1", "fields": {
                "summary": "Valve sticks", "description": ADF, "updated": state["updated"], "status": {"name": "Open"},
                "issuetype": {"name": "Bug"}, "labels": ["valve"], "assignee": {"displayName": "Asha"},
                "comment": {"total": 3, "comments": [{"author": {"displayName": "Ravi"}, "created": "2025-03-01",
                                                      "body": {"type": "doc", "content": [{"type": "text", "text": "Seen it."}]}}]},
            }}]})
        if p == "/rest/api/3/issue/OPS-1/comment":
            start = int(q["startAt"])
            more = [{"author": {"displayName": "Li"}, "created": "2025-03-02", "body": "Replaced the seal."}] if start == 1 else []
            return httpx.Response(200, json={"comments": more})
        return httpx.Response(404)

    cid = make(client, "jira", {"base_url": "https://corp.atlassian.test/", "jql": "project = OPS",
                                "email_env": "GB_CONN_JIRA_EMAIL", "token_env": "GB_CONN_JIRA_TOKEN"})
    st = sync(cid, jira)
    got = items(cid)
    assert counts(st) == (2, 0, 0, 0, 0) and got["OPS-1"].url == "https://corp.atlassian.test/browse/OPS-1"
    assert got["OPS-1"].title == "OPS-1 Valve sticks" and got["OPS-1"].updated_at is not None
    from graphbuilder.db import Chunk, session_scope

    with session_scope() as s:
        text = "\n".join(c.text for c in s.query(Chunk).filter(Chunk.document_id == got["OPS-1"].document_id))
    assert "Status: Open" in text and "Assignee: Asha" in text and "Valve V-12 sticks" in text
    assert "Comment by Ravi" in text and "Replaced the seal." in text           # the extra comments were fetched

    state["calls"].clear()
    assert counts(sync(cid, jira)) == (0, 0, 2, 0, 0) and "/rest/api/3/issue/OPS-1/comment" not in state["calls"]
    state["updated"], state["second"] = "2025-03-05T10:00:00.000+0000", False
    ADF["content"][1]["content"][0]["text"] = "Valve V-12 was replaced"
    assert counts(sync(cid, jira)) == (0, 1, 0, 1, 0)             # OPS-1 edited, OPS-2 no longer matches the JQL
    ADF["content"][1]["content"][0]["text"] = "Valve V-12 sticks"


def test_jira_server_mode_and_errors(client, monkeypatch):
    monkeypatch.setenv("GB_CONN_JIRA_TOKEN", "pat")
    starts = []

    def server(req: httpx.Request) -> httpx.Response:
        assert req.headers["authorization"] == "Bearer pat" and req.url.path == "/rest/api/2/search"
        start = int(req.url.params["startAt"])
        starts.append(start)
        issues = [{"id": f"{start + i}", "key": f"DC-{start + i}", "fields": {
            "summary": f"Issue {start + i}", "description": f"Plain text description {start + i}.",
            "updated": "2025-01-01T00:00:00.000+0100"}} for i in range(2)] if start < 4 else []
        return httpx.Response(200, json={"startAt": start, "total": 4, "issues": issues})

    cfg = {"base_url": "https://jira.corp.test", "jql": "order by key", "token_env": "GB_CONN_JIRA_TOKEN", "api": "server",
           "include_comments": False}
    cid = make(client, "jira", cfg)
    assert sync(cid, server)["new"] == 4 and starts == [0, 2]
    cid2 = make(client, "jira", {**cfg, "limit": 1}, name="limited")
    assert sync(cid2, server)["listed"] == 1

    cloud = make(client, "jira", {**cfg, "api": "cloud"}, name="cloud")
    st = sync(cloud, lambda r: httpx.Response(400, json={"errorMessages": ["Field 'projekt' does not exist."]}))
    assert st["error"] == "Jira did not accept the JQL query: Field 'projekt' does not exist."
    assert "Jira rejected the credentials (HTTP 401)" in sync(cloud, lambda r: httpx.Response(401))["error"]
    assert "Jira was not found (HTTP 404)" in sync(cloud, lambda r: httpx.Response(404))["error"]
    assert "did not answer with JSON" in sync(cloud, lambda r: httpx.Response(200, text="<html>login</html>"))["error"]
    assert sync(cloud, lambda r: httpx.Response(200, json=[]))["listed"] == 0
    assert "rate limiting" in sync(cloud, lambda r: httpx.Response(429))["error"]


# ── notion ───────────────────────────────────────────────────────────────────────────────────────────────────
DB_ID, PAGE1, PAGE2, PAGE3 = "d" * 32, "1" * 32, "2" * 32, "3" * 32


def rt(text: str, **ann) -> list[dict]:
    href = ann.pop("href", None)
    return [{"plain_text": text, "annotations": ann, "href": href}]


def notion_page(pid: str, title: str, edited: str, **extra) -> dict:
    return {"id": pid, "url": f"https://notion.test/{pid}", "last_edited_time": edited,
            "properties": {"Name": {"type": "title", "title": rt(title)},
                           "Status": {"type": "status", "status": {"name": "Live"}},
                           "Tags": {"type": "multi_select", "multi_select": [{"name": "pump"}, {"name": "ops"}]},
                           "Due": {"type": "date", "date": {"start": "2025-03-01", "end": "2025-03-05"}},
                           "Owner": {"type": "people", "people": [{"name": "Asha"}]},
                           "Done": {"type": "checkbox", "checkbox": True}, "Cost": {"type": "number", "number": 12.5},
                           "Notes": {"type": "rich_text", "rich_text": rt("see manual")},
                           "Empty": {"type": "url", "url": None}, "Formula": {"type": "formula", "formula": {"x": 1}}},
            **extra}


class Notion:
    def __init__(self):
        self.calls: list[str] = []
        self.edited = "2025-03-01T10:00:00.000Z"
        self.body = "Pump P-101 must be primed before start."
        self.status = 200
        self.pages2 = True

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.calls.append(f"{req.method} {req.url.path}")
        assert req.headers["authorization"] == "Bearer notion-secret" and req.headers["notion-version"] == "2022-06-28"
        assert req.url.host == "api.notion.com"
        if self.status != 200:
            return httpx.Response(self.status, json={"message": "nope"})
        p = req.url.path
        if p == f"/v1/databases/{DB_ID}/query":
            body = json.loads(req.content)
            if body.get("start_cursor") == "c2":
                rows = [notion_page(PAGE2, "Second", "2025-02-01T00:00:00.000Z")] if self.pages2 else []
                return httpx.Response(200, json={"results": [*rows, notion_page("9" * 32, "Trashed", "x", archived=True)],
                                                 "has_more": False})
            return httpx.Response(200, json={"results": [notion_page(PAGE1, "Pump manual", self.edited)],
                                             "has_more": True, "next_cursor": "c2"})
        if p == f"/v1/pages/{PAGE1}":
            return httpx.Response(200, json=notion_page(PAGE1, "Pump manual", self.edited))
        if p == f"/v1/pages/{PAGE3}":
            return httpx.Response(200, json={"id": PAGE3, "url": "", "last_edited_time": "2025-01-01T00:00:00.000Z",
                                             "properties": {}})
        if p == f"/v1/blocks/{PAGE1}/children":
            if req.url.params.get("start_cursor") == "b2":
                return httpx.Response(200, json={"has_more": False, "results": [
                    {"id": "blk-todo", "type": "to_do", "to_do": {"rich_text": rt("check oil"), "checked": True}},
                    {"id": "blk-code", "type": "code", "code": {"rich_text": rt("start()"), "language": "python"}},
                    {"id": "blk-div", "type": "divider", "divider": {}},
                    {"id": "blk-quote", "type": "quote", "quote": {"rich_text": rt("Safety first")}},
                    {"id": "blk-child", "type": "child_page", "child_page": {"title": "Sub page"}, "has_children": True},
                    {"id": "blk-bm", "type": "bookmark", "bookmark": {"url": "https://wiki.test/p101", "caption": rt("wiki")}},
                    {"id": "blk-img", "type": "image", "image": {"external": {"url": "https://img.test/p.png"}, "caption": []}},
                    {"id": "blk-file", "type": "file", "file": {"caption": rt("datasheet")}},
                    {"id": "blk-eq", "type": "equation", "equation": {"expression": "Q = vA"}},
                    {"id": "blk-num", "type": "numbered_list_item", "numbered_list_item": {"rich_text": rt("first")}},
                    {"id": "blk-unknown", "type": "synced_block", "synced_block": {}},
                ]})
            return httpx.Response(200, json={"has_more": True, "next_cursor": "b2", "results": [
                {"id": "blk-h", "type": "heading_1", "heading_1": {"rich_text": rt("Start-up")}},
                {"id": "blk-p", "type": "paragraph", "paragraph": {"rich_text": rt(self.body, bold=True)}},
                {"id": "blk-list", "type": "bulleted_list_item", "has_children": True,
                 "bulleted_list_item": {"rich_text": rt("open valve", italic=True, code=True, href="https://wiki.test/v")}},
            ]})
        if p == "/v1/blocks/blk-list/children":
            return httpx.Response(200, json={"has_more": False, "results": [
                {"id": "blk-row", "type": "table_row", "table_row": {"cells": [rt("a"), rt("b")]}},
                {"id": "blk-nested", "type": "paragraph", "paragraph": {"rich_text": rt("nested text")}}]})
        if "/children" in p:
            return httpx.Response(200, json={"has_more": False, "results": [
                {"id": "x", "type": "paragraph", "paragraph": {"rich_text": rt(f"Body of {p.split('/')[3][:4]}")}}]})
        return httpx.Response(404)


def test_notion_databases_pages_blocks_and_incremental(client, monkeypatch):
    monkeypatch.setenv("GB_CONN_NOTION", "notion-secret")
    n = Notion()
    cid = make(client, "notion", {"database_ids": [DB_ID], "page_ids": [f"https://www.notion.so/Page-{PAGE3}", PAGE1],
                                  "token_env": "GB_CONN_NOTION"})
    st = sync(cid, n)
    got = items(cid)
    assert counts(st) == (3, 0, 0, 0, 0) and set(got) == {PAGE1, PAGE2, PAGE3}
    assert got[PAGE1].title == "Pump manual" and got[PAGE3].title == "Untitled" and got[PAGE1].url.endswith(PAGE1)
    assert n.calls.count(f"GET /v1/blocks/{PAGE1}/children") == 2 and "GET /v1/blocks/blk-child/children" not in n.calls
    md = notion_mod.NotionConnector._doc(notion_mod._Api({"token_env": "GB_CONN_NOTION"}, httpx.Client(
        transport=httpx.MockTransport(n))), notion_page(PAGE1, "Pump manual", n.edited), "Pump manual")
    for part in ("# Pump manual", "Status: Live", "Tags: pump, ops", "Due: 2025-03-01 to 2025-03-05", "Owner: Asha",
                 "Done: yes", "Cost: 12.5", "Notes: see manual", "## Start-up", "**Pump P-101 must be primed before start.**",
                 "- [*`open valve`*](https://wiki.test/v)", "| a | b |", "  nested text", "- [x] check oil",
                 "```python\nstart()\n```", "---", "> Safety first", "[child page: Sub page]", "[wiki](https://wiki.test/p101)",
                 "[image](https://img.test/p.png)", "datasheet", "$$ Q = vA $$", "1. first"):
        assert part in md, part
    assert "Empty:" not in md and "Formula:" not in md

    n.calls.clear()
    assert counts(sync(cid, n)) == (0, 0, 3, 0, 0) and not any("/blocks/" in c for c in n.calls)   # no block downloads
    n.edited, n.body, n.pages2 = "2025-03-02T09:00:00.000Z", "Pump P-101 must be primed and vented before start.", False
    assert counts(sync(cid, n)) == (0, 1, 1, 1, 0) and items(cid)[PAGE2].status == "gone"


def test_notion_errors(client, monkeypatch):
    cid = make(client, "notion", {"page_ids": [PAGE1], "token_env": "GB_CONN_NOTION"})
    assert "GB_CONN_NOTION is not set" in sync(cid, Notion())["error"]
    monkeypatch.setenv("GB_CONN_NOTION", "notion-secret")
    n = Notion()
    n.status = 404
    st = sync(cid, n)
    assert "could not find that page or database" in st["error"] and "Connections" in st["hint"]
    n.status = 401
    assert "Notion rejected the credentials (HTTP 401)" in sync(cid, n)["error"]
    n.status = 429
    assert "Notion is rate limiting us" in sync(cid, n)["error"] and len(n.calls) >= 4


# ── webdav ───────────────────────────────────────────────────────────────────────────────────────────────────
def dav_entry(href: str, *, folder: bool = False, etag: str = "", modified: str = "", size: int = 10, name: str = "") -> str:
    kind = "<d:resourcetype><d:collection/></d:resourcetype>" if folder else "<d:resourcetype/>"
    props = kind + (f"<d:getetag>{etag}</d:getetag>" if etag else "") + (
        f"<d:getlastmodified>{modified}</d:getlastmodified>" if modified else "") + (
        f"<d:getcontentlength>{size}</d:getcontentlength>" if not folder else "") + (
        f"<d:displayname>{name}</d:displayname>" if name else "")
    return f"<d:response><d:href>{href}</d:href><d:propstat><d:prop>{props}</d:prop></d:propstat></d:response>"


class Dav:
    def __init__(self):
        self.calls: list[str] = []
        self.etag = '"e1"'
        self.files = {"/dav/docs/a.txt": "Notes about conveyor belts.", "/dav/docs/sub/My%20File.md": "# Spec\n\nBelt speed 2 m/s.",
                      "/dav/docs/sub/skip.log": "log line"}
        self.has_sub_file = True

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.calls.append(f"{req.method} {req.url.raw_path.decode()}")
        assert req.headers["authorization"] == "Basic " + base64.b64encode(b"dav-user:dav-pass").decode()
        path = req.url.raw_path.decode()
        if req.method == "PROPFIND":
            assert req.headers["depth"] == "1" and b"propfind" in req.content
            if path == "/dav/docs/":
                body = (dav_entry("/dav/docs/", folder=True) + dav_entry("/dav/docs/a.txt", etag=self.etag, name="Belt notes")
                        + dav_entry("/dav/docs/sub/", folder=True) + dav_entry("/dav/other/escape.txt", etag="x")
                        + dav_entry("https://evil.test/dav/docs/x.txt", etag="x") + "<d:junk/>")
            elif path == "/dav/docs/sub/":
                body = dav_entry("/dav/docs/sub/", folder=True) + dav_entry("/dav/docs/sub/skip.log", etag="l1") + (
                    dav_entry("/dav/docs/sub/My%20File.md", modified="Sat, 01 Mar 2025 10:00:00 GMT", size=24)
                    if self.has_sub_file else "") + dav_entry("/dav/docs/sub/deeper/", folder=True)
            else:
                body = ""
            return xml(f'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:">{body}</d:multistatus>', 207)
        return httpx.Response(200, text=self.files[path]) if path in self.files else httpx.Response(404)


def test_webdav_listing_recursion_and_incremental(client, monkeypatch):
    monkeypatch.setenv("GB_CONN_DAV_USER", "dav-user")
    monkeypatch.setenv("GB_CONN_DAV_PASS", "dav-pass")
    dav = Dav()
    cid = make(client, "webdav", {"url": "https://cloud.test/dav/docs", "include": ["**/*.txt", "**/*.md"],
                                  "user_env": "GB_CONN_DAV_USER", "password_env": "GB_CONN_DAV_PASS", "max_depth": 1})
    st = sync(cid, dav)
    got = items(cid)
    assert counts(st) == (2, 0, 0, 0, 0) and set(got) == {"a.txt", "sub/My File.md"}       # nothing outside the folder
    assert got["a.txt"].title == "Belt notes" and got["a.txt"].version == '"e1"'
    assert got["sub/My File.md"].version == "Sat, 01 Mar 2025 10:00:00 GMT/24" and got["sub/My File.md"].updated_at is not None
    assert "PROPFIND /dav/docs/sub/deeper/" not in dav.calls                                # max_depth
    docs = {d["filename"] for d in client.get("/api/workspaces/w1/documents").json()}
    assert docs == {"my webdav/a.txt", "my webdav/sub/My File.md"}

    dav.calls.clear()
    assert counts(sync(cid, dav)) == (0, 0, 2, 0, 0) and not any(c.startswith("GET") for c in dav.calls)
    dav.etag, dav.files["/dav/docs/a.txt"], dav.has_sub_file = '"e2"', "Notes about conveyor belts and rollers.", False
    assert counts(sync(cid, dav)) == (0, 1, 0, 1, 0)
    dav.etag = '"e3"'                                              # the marker moved but the bytes did not
    assert counts(sync(cid, dav)) == (0, 0, 1, 0, 0) and items(cid)["a.txt"].version == '"e3"'
    del dav.files["/dav/docs/a.txt"]
    dav.etag = '"e4"'
    st = sync(cid, dav)                                            # listed but the download fails: kept, reported
    assert st["failed"] == 1 and "was not found" in st["errors"][0] and items(cid)["a.txt"].status == "active"


def test_webdav_errors(client, monkeypatch):
    cid = make(client, "webdav", {"url": "https://cloud.test/dav/docs/"})
    st = sync(cid, lambda r: httpx.Response(401, headers={"www-authenticate": "Basic"}))
    assert st["error"] == "the WebDAV folder /dav/docs/ rejected the credentials (HTTP 401)"
    assert "was not found (HTTP 404)" in sync(cid, lambda r: httpx.Response(404))["error"]
    assert "answered HTTP 405" in sync(cid, lambda r: httpx.Response(405))["error"]
    assert "not valid XML" in sync(cid, lambda r: httpx.Response(207, text="<html>"))["error"]
    seen = []

    def anonymous(req: httpx.Request) -> httpx.Response:
        seen.append(req.headers.get("authorization"))
        return xml('<d:multistatus xmlns:d="DAV:"></d:multistatus>', 207)

    assert sync(cid, anonymous)["listed"] == 0 and seen == [None]

    def limited(req: httpx.Request) -> httpx.Response:
        if req.method == "PROPFIND":
            return xml('<d:multistatus xmlns:d="DAV:">' + "".join(
                dav_entry(f"/dav/docs/f{i}.txt", etag=str(i)) for i in range(5)) + "</d:multistatus>", 207)
        return httpx.Response(200, text=f"File {req.url.path}")

    cid2 = make(client, "webdav", {"url": "https://cloud.test/dav/docs/", "limit": 2}, name="small")
    st = sync(cid2, limited)
    assert st["listed"] == 2 and st["truncated"]


# ── s3 ───────────────────────────────────────────────────────────────────────────────────────────────────────
def s3_list(keys: list[tuple[str, str, int]], token: str = "") -> httpx.Response:
    body = "".join(f"<Contents><Key>{k}</Key><LastModified>2025-03-01T10:00:00.000Z</LastModified>"
                   f"<ETag>&quot;{e}&quot;</ETag><Size>{n}</Size></Contents>" for k, e, n in keys)
    more = f"<IsTruncated>true</IsTruncated><NextContinuationToken>{token}</NextContinuationToken>" if token else \
        "<IsTruncated>false</IsTruncated>"
    return xml(f'<?xml version="1.0"?><ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
               f"<Name>plant</Name>{more}{body}</ListBucketResult>")


class Bucket:
    def __init__(self, host: str = "minio.test:9000", root: str = "/plant"):
        self.host, self.root = host, root
        self.calls: list[str] = []
        self.etag = "aa"
        self.objects = {"manuals/pump guide (v1).txt": "Prime the pump before start.", "manuals/deep/valves.md": "# Valves\n\nV-12."}
        self.second = True

    def __call__(self, req: httpx.Request) -> httpx.Response:
        raw = req.url.raw_path.decode()
        self.calls.append(f"{req.method} {raw}")
        # verify the SigV4 signature exactly as a server would: recompute it from the request that arrived
        now = dt.datetime.strptime(req.headers["x-amz-date"], "%Y%m%dT%H%M%SZ").replace(tzinfo=dt.UTC)
        expect = sigv4_headers(req.method, f"{req.url.scheme}://{req.headers['host']}{raw}", access_key="AKIDEXAMPLE",
                               secret_key="s3-secret", region="eu-west-1", now=now)
        assert req.headers["authorization"] == expect["Authorization"] and "Credential=AKIDEXAMPLE/" in expect["Authorization"]
        assert req.headers["host"] == self.host and req.headers["x-amz-content-sha256"] == expect["x-amz-content-sha256"]
        q = req.url.params
        if req.url.path == self.root + "/" and q.get("list-type") == "2":
            assert q["prefix"] == "manuals/" and q["max-keys"] == "1000"
            if q.get("continuation-token") == "next/1+2=":
                return s3_list([("manuals/deep/valves.md", "bb", 14)] if self.second else [])
            return s3_list([("manuals/", "dir", 0), ("manuals/pump guide (v1).txt", self.etag, 28),
                            ("manuals/empty.txt", "e", 0), ("manuals/photo.jpg", "p", 99)], token="next/1+2=")
        key = req.url.path.removeprefix(self.root + "/")
        return httpx.Response(200, text=self.objects[key]) if key in self.objects else httpx.Response(404)


def test_s3_listing_signature_pagination_and_incremental(client, monkeypatch):
    monkeypatch.setenv("GB_CONN_S3_KEY", "AKIDEXAMPLE")
    monkeypatch.setenv("GB_CONN_S3_SECRET", "s3-secret")
    b = Bucket()
    cid = make(client, "s3", {"bucket": "plant", "prefix": "manuals/", "include": ["**/*.txt", "**/*.md"],
                              "region": "eu-west-1", "endpoint_url": "http://minio.test:9000",
                              "access_key_env": "GB_CONN_S3_KEY", "secret_key_env": "GB_CONN_S3_SECRET"})
    st = sync(cid, b)
    got = items(cid)
    assert counts(st) == (2, 0, 0, 0, 0) and set(got) == {"manuals/pump guide (v1).txt", "manuals/deep/valves.md"}
    assert got["manuals/deep/valves.md"].url == "s3://plant/manuals/deep/valves.md" and got["manuals/deep/valves.md"].version == "bb"
    assert "GET /plant/manuals/pump%20guide%20%28v1%29.txt" in b.calls
    assert any("continuation-token=next%2F1%2B2%3D" in c for c in b.calls)

    b.calls.clear()
    assert counts(sync(cid, b)) == (0, 0, 2, 0, 0) and len(b.calls) == 2      # two listings, no downloads
    b.etag, b.objects["manuals/pump guide (v1).txt"], b.second = "cc", "Prime and vent the pump before start.", False
    assert counts(sync(cid, b)) == (0, 1, 0, 1, 0) and items(cid)["manuals/deep/valves.md"].status == "gone"


def test_s3_aws_addressing_session_token_and_errors(client, monkeypatch):
    monkeypatch.setenv("GB_CONN_S3_KEY", "AKIDEXAMPLE")
    monkeypatch.setenv("GB_CONN_S3_SECRET", "s3-secret")
    monkeypatch.setenv("GB_CONN_S3_SESSION", "sess-token")
    seen = []

    def aws(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return s3_list([])

    cid = make(client, "s3", {"bucket": "plant", "access_key_env": "GB_CONN_S3_KEY", "secret_key_env": "GB_CONN_S3_SECRET",
                              "session_token_env": "GB_CONN_S3_SESSION"})
    assert sync(cid, aws)["listed"] == 0
    req = seen[0]
    assert req.url.host == "plant.s3.us-east-1.amazonaws.com" and req.url.scheme == "https" and "prefix" not in req.url.params
    assert req.headers["x-amz-security-token"] == "sess-token" and "x-amz-security-token" in req.headers["authorization"]
    st = sync(cid, lambda r: xml("<Error><Code>SignatureDoesNotMatch</Code></Error>", 403))
    assert st["error"] == "the bucket plant refused access (HTTP 403)" and "permissions" in st["hint"]
    assert "the bucket plant was not found (HTTP 404)" in sync(cid, lambda r: httpx.Response(404))["error"]
    assert "rejected the credentials" in sync(cid, lambda r: httpx.Response(401))["error"]
    assert "DOCTYPE" in sync(cid, lambda r: xml('<!DOCTYPE a [<!ENTITY b "c">]><ListBucketResult/>'))["error"]
    monkeypatch.delenv("GB_CONN_S3_SECRET")
    assert "GB_CONN_S3_SECRET is not set" in sync(cid, aws)["error"]

    def many(req: httpx.Request) -> httpx.Response:
        if "list-type" in req.url.params:
            return s3_list([(f"k{i}.txt", str(i), 5) for i in range(4)])
        return httpx.Response(200, text=f"object {req.url.path}")

    monkeypatch.setenv("GB_CONN_S3_SECRET", "s3-secret")
    small = make(client, "s3", {"bucket": "plant", "access_key_env": "GB_CONN_S3_KEY", "secret_key_env": "GB_CONN_S3_SECRET",
                                "limit": 2}, name="small")
    assert sync(small, many)["listed"] == 2


def test_sigv4_matches_the_published_aws_examples():
    """The two GET examples from the AWS documentation ("Signature Calculations for the Authorization Header")."""
    k = {"access_key": "AKIAIOSFODNN7EXAMPLE", "secret_key": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
         "region": "us-east-1", "now": dt.datetime(2013, 5, 24, tzinfo=dt.UTC)}
    get = sigv4_headers("GET", "https://examplebucket.s3.amazonaws.com/test.txt", headers={"Range": "bytes=0-9"}, **k)
    assert get["Authorization"].endswith("SignedHeaders=host;range;x-amz-content-sha256;x-amz-date, "
                                         "Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41")
    lst = sigv4_headers("GET", "https://examplebucket.s3.amazonaws.com/?max-keys=2&prefix=J", **k)
    assert lst["Authorization"].endswith("Signature=34b48302e7b5fa45bde8084f4b7868a86f0a534bc59db6670ed5711ef69dc6f7")
    assert lst["x-amz-date"] == "20130524T000000Z" and "host" not in lst
    assert sigv4_headers("GET", "http://minio.test:9000/b/", **k)["Authorization"] != lst["Authorization"]


# ── end to end through the job queue ─────────────────────────────────────────────────────────────────────────
def test_run_through_the_queue_uses_the_shared_client(client, monkeypatch):
    feed = httpx.Client(transport=httpx.MockTransport(lambda r: xml(RSS.replace('<atom:link rel="next" href="/feed?page=2"/>', ""))))
    monkeypatch.setattr(http_retry, "shared_client", lambda timeout=60: feed)
    cid = make(client, "rss", {"urls": ["https://news.test/feed"]}, schedule_minutes=15)
    res = client.post(f"/api/workspaces/w1/connectors/{cid}/test").json()
    assert res["ok"] and [i["title"] for i in res["items"]] == ["Line 2 restarted", "No guid"] and res["items"][0]["bytes"] > 50
    assert client.post("/api/connectors/tick").json() == {"enqueued": 1}
    assert client.post(f"/api/workspaces/w1/connectors/{cid}/run").json()["reused"] is True
    assert jobs.drain() == 1
    c = client.get(f"/api/workspaces/w1/connectors/{cid}").json()
    assert c["last_status"] == "ok" and c["items"] == 2 and c["last_stats"]["new"] == 2 and c["last_run_at"]
