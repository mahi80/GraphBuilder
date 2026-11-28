"""Connectors: guarded HTTP (SSRF, size caps, redirects), config validation, incremental sync, scheduling, the
connectors API with its permissions, and the push (observations) API."""

import datetime as dt
import socket
import time

import httpx
import pytest

from graphbuilder import http_retry, jobs
from graphbuilder.connectors import base, service
from graphbuilder.connectors.base import ConfigError, ConnectorError, Item, check_url, fetch, validate_config
from graphbuilder.connectors.models import Connector, ConnItem
from graphbuilder.db import AuditEvent, Job, session_scope


@pytest.fixture(autouse=True)
def conn_env(monkeypatch):
    monkeypatch.setenv("GB_CONNECTORS_ALLOW_PRIVATE", "true")       # mock hosts do not resolve
    monkeypatch.setattr(time, "sleep", lambda s: None)              # retry backoff, crawl delay
    for name in ("GB_CONNECTORS_MAX_BYTES", "GB_CONNECTORS_MAX_ITEMS", "GB_CONNECTORS_ENV_PREFIX"):
        monkeypatch.delenv(name, raising=False)


def mock(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def make(client, kind: str, config: dict, ws: str = "w1", **kw) -> str:
    if client.get(f"/api/workspaces/{ws}/stats").status_code == 404:
        assert client.post("/api/workspaces", json={"id": ws, "name": ws}).status_code == 201
    r = client.post(f"/api/workspaces/{ws}/connectors",
                    json={"kind": kind, "name": kw.pop("name", f"my {kind}"), "config": {"extract": False, **config}, **kw})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def sync(cid: str, handler) -> dict:
    with session_scope() as s:
        return service.run_connector(s, cid, "tester", client=mock(handler))


def items(cid: str) -> dict[str, ConnItem]:
    with session_scope() as s:
        return {r.external_id: r for r in s.query(ConnItem).filter(ConnItem.connector_id == cid).all()}


def counts(stats: dict) -> tuple[int, int, int, int, int]:
    assert stats["error"] == "", stats["error"]
    return stats["new"], stats["changed"], stats["unchanged"], stats["gone"], stats["failed"]


class FakeKind(base.Connector):
    """A connector whose items the test controls."""

    kind = "fake"
    label = "Fake"
    fields = [base.Field("note", "Note"), base.Field("token_env", "Token", secret_env=True)]

    def __init__(self):
        self.items: list[Item] = []
        self.error: Exception | None = None
        self.since = "unset"

    def list_items(self, config, since, client=None):
        self.since = since
        yield from self.items
        if self.error:
            raise self.error


@pytest.fixture
def fake(monkeypatch):
    k = FakeKind()
    monkeypatch.setitem(base.KINDS, "fake", k)
    return k


def bearer(role: str) -> dict[str, str]:
    from graphbuilder.auth import Principal, issue_session

    return {"Authorization": f"Bearer {issue_session(Principal(sub=role + '1', roles=[role]))}"}


# ── SSRF guard ───────────────────────────────────────────────────────────────────────────────────────────────
def test_ssrf_guard_refuses_private_addresses(monkeypatch):
    monkeypatch.delenv("GB_CONNECTORS_ALLOW_PRIVATE")
    resolved = {"public.test": ["93.184.216.34"], "intranet.test": ["10.1.2.3"], "mixed.test": ["93.184.216.34", "::1"]}

    def getaddrinfo(host, port, **kw):
        if host not in resolved:
            raise socket.gaierror("nope")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in resolved[host]]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    check_url("https://public.test/x")
    check_url("http://8.8.8.8/")
    for bad in ("http://127.0.0.1/", "http://localhost:8000/", "http://app.localhost/", "http://10.0.0.5/",
                "http://192.168.1.1/", "http://169.254.169.254/latest/meta-data", "http://[::1]/",
                "http://[::ffff:127.0.0.1]/", "http://[fe80::1]/", "http://100.64.0.1/", "http://0.0.0.0/",
                "http://intranet.test/", "http://mixed.test/", "http://224.0.0.1/"):
        with pytest.raises(ConnectorError, match="private or local"):
            check_url(bad)
    with pytest.raises(ConnectorError, match="could not be found"):
        check_url("https://no-such-host.test/")
    for bad, msg in (("ftp://public.test/a", "only http"), ("file:///etc/passwd", "only http"),
                     ("https:///nohost", "not a complete address"), ("https://user:pw@public.test/", "user name or password")):
        with pytest.raises(ConfigError, match=msg):
            check_url(bad)
    monkeypatch.setenv("GB_CONNECTORS_ALLOW_PRIVATE", "true")
    check_url("http://127.0.0.1:9000/minio")                      # trusted networks can opt in
    with pytest.raises(ConfigError):
        check_url("gopher://127.0.0.1/")                          # ... but never to other schemes


def test_fetch_checks_every_redirect_hop_and_keeps_credentials_on_the_first_host(monkeypatch):
    monkeypatch.delenv("GB_CONNECTORS_ALLOW_PRIVATE")
    monkeypatch.setattr(base, "_resolve", lambda host, port: ["93.184.216.34"])
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((str(req.url), req.headers.get("authorization")))
        if req.url.path == "/to-metadata":
            return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data/"})
        if req.url.path == "/elsewhere":
            return httpx.Response(301, headers={"location": "https://cdn.test/file"})
        if req.url.path == "/loop":
            return httpx.Response(302, headers={"location": "/loop"})
        if req.url.path == "/moved":
            return httpx.Response(307, headers={"location": "/final"})
        return httpx.Response(200, text="ok")

    c = mock(handler)
    with pytest.raises(ConnectorError, match="private or local"):
        fetch(c, "GET", "https://a.test/to-metadata")
    assert all("169.254" not in u for u, _ in seen)               # the private hop was never requested
    r = fetch(c, "GET", "https://a.test/elsewhere", headers={"Authorization": "Bearer secret"})
    assert r.url == "https://cdn.test/file" and seen[-2][1] == "Bearer secret" and seen[-1][1] is None
    assert fetch(c, "GET", "https://a.test/moved", headers={"Authorization": "Bearer s"}).url == "https://a.test/final"
    assert seen[-1][1] == "Bearer s"                              # same host: credentials kept
    with pytest.raises(ConnectorError, match="too many redirects"):
        fetch(c, "GET", "https://a.test/loop")
    with pytest.raises(ConnectorError, match="redirected a POST"):
        fetch(c, "POST", "https://a.test/moved", json_body={"a": 1})


def test_fetch_caps_size_retries_and_explains_errors(monkeypatch):
    monkeypatch.setenv("GB_CONNECTORS_MAX_BYTES", "1000")
    calls = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        p = req.url.path
        if p == "/big-declared":
            return httpx.Response(200, headers={"content-length": "5000"}, content=b"x" * 5000)
        if p == "/big-stream":
            return httpx.Response(200, content=(b"y" * 600 for _ in range(4)))
        if p == "/flaky":
            calls["n"] += 1
            return httpx.Response(429, headers={"retry-after": "1"}) if calls["n"] < 3 else httpx.Response(200, text="fine")
        if p == "/down":
            raise httpx.ConnectError("refused")
        if p == "/latin":
            return httpx.Response(200, content="café".encode("latin-1"), headers={"content-type": "text/plain; charset=latin-1"})
        if p == "/weird":
            return httpx.Response(200, content=b"abc", headers={"content-type": "text/plain; charset=klingon"})
        return httpx.Response(int(p.strip("/")))

    c = mock(handler)
    for path in ("/big-declared", "/big-stream"):
        with pytest.raises(ConnectorError, match="larger than"):
            fetch(c, "GET", "https://a.test" + path)
    assert fetch(c, "GET", "https://a.test/flaky").text == "fine" and calls["n"] == 3
    with pytest.raises(ConnectorError, match="could not reach a.test"):
        fetch(c, "GET", "https://a.test/down")
    assert fetch(c, "GET", "https://a.test/latin").text == "café"
    weird = fetch(c, "GET", "https://a.test/weird")
    assert weird.text == "abc"
    with pytest.raises(ConnectorError, match="did not answer with JSON"):
        weird.json()
    expected = {401: "rejected the credentials", 403: "refused access", 404: "was not found", 429: "rate limiting",
                503: "server error", 418: "answered HTTP 418"}
    for status, text in expected.items():
        with pytest.raises(ConnectorError, match=text) as e:
            fetch(c, "GET", f"https://a.test/{status}")
        assert e.value.status == status and e.value.hint
    assert fetch(c, "GET", "https://a.test/404", allow=(404,)).status == 404
    monkeypatch.setattr(http_retry, "shared_client", lambda timeout=60: c)
    assert fetch(None, "GET", "https://a.test/200").status == 200      # falls back to the shared client


def test_small_helpers():
    assert base.glob_match("README.md", ["**/*.md"]) and base.glob_match("docs/a/b.md", ["**/*.md"])
    assert base.glob_match("docs/a/b.txt", ["docs/**"]) and not base.glob_match("src/a.py", ["**/*.md", "docs/**"])
    assert base.glob_match("a.md", ["*.md"]) and not base.glob_match("d/a.md", ["*.md"])
    assert base.glob_match("a1.md", ["a?.md"]) and base.glob_match("anything", None)
    assert base.parse_time("2025-03-01T10:00:00Z") == dt.datetime(2025, 3, 1, 10, tzinfo=dt.UTC)
    assert base.parse_time("Sat, 01 Mar 2025 12:00:00 +0200") == dt.datetime(2025, 3, 1, 10, tzinfo=dt.UTC)
    assert base.parse_time("2025-03-01") == dt.datetime(2025, 3, 1, tzinfo=dt.UTC)
    assert base.parse_time("soon") is None and base.parse_time("") is None
    assert base.slug("Hello, World! (v2)") == "Hello-World-v2" and base.slug("???") == "item"
    for bad in (b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><x>&a;</x>', "<a/>".encode("utf-16"), b"<a><b></a>"):
        with pytest.raises(ConnectorError):
            base.safe_xml(bad)
    assert base.html_to_text("<p>Hello <b>there</b></p><script>x()</script><p>Bye</p>") == "Hello there\nBye"
    assert Item("a", data="héllo").content() == "héllo".encode() and Item("a").content() == b""
    assert base._int_env("GB_NOPE", 7) == 7


def test_int_env_ignores_rubbish(monkeypatch):
    monkeypatch.setenv("GB_CONNECTORS_MAX_ITEMS", "lots")
    assert base.max_items() == 2000
    monkeypatch.setenv("GB_CONNECTORS_MAX_ITEMS", "3")
    assert base.item_limit({"limit": 500}) == 3 and base.item_limit({}) == 3


def test_config_validation_and_secrets(monkeypatch, fake):
    ok = validate_config("github", {"repo": "o/r", "paths": "docs/**, *.md\nREADME.md", "include_issues": "yes",
                                    "limit": "20", "token_env": "GB_CONN_GH"})
    assert ok["paths"] == ["docs/**", "*.md", "README.md"] and ok["include_issues"] is True and ok["limit"] == 20
    assert ok["issue_state"] == "all" and ok["extract"] is True and ok["api_url"] == "https://api.github.com"
    assert validate_config("github", {"repo": "o/r"})["paths"] == ["**/*.md"]
    bad = [
        ("nope", {}, "unknown connector kind"),
        ("github", {}, "'Repository' is required"),
        ("github", {"repo": "just-a-name"}, "owner/name"),
        ("github", {"repo": "o/r", "colour": "blue"}, "unknown setting"),
        ("github", {"repo": "o/r", "token_env": "ghp_abcdef123456"}, "NAME of an environment variable"),
        ("github", {"repo": "o/r", "token_env": "GB_SECRET_KEY"}, "starting with GB_CONN_"),
        ("github", {"repo": "o/r", "token_env": "not a name"}, "NAME of an environment variable"),
        ("github", {"repo": "o/r", "limit": "many"}, "whole number"),
        ("github", {"repo": "o/r", "limit": -1}, "cannot be negative"),
        ("github", {"repo": "o/r", "limit": True}, "must be a number"),
        ("github", {"repo": "o/r", "include_issues": "maybe"}, "true or false"),
        ("github", {"repo": "o/r", "paths": [1, 2]}, "list of text"),
        ("github", {"repo": "o/r", "issue_state": "weird"}, "must be one of"),
        ("github", {"repo": ["o/r"]}, "must be text"),
        ("github", {"repo": "o/r", "api_url": "ftp://x"}, "only http"),
        ("web", {}, "at least one page address"),
        ("web", {"urls": ["https://a.test"], "depth": 9}, "at most 5"),
        ("web", {"urls": ["javascript:alert(1)"]}, "only http"),
        ("rss", {"urls": ["file:///etc/passwd"]}, "only http"),
        ("notion", {"token_env": "GB_CONN_N"}, "at least one database id"),
        ("notion", {"token_env": "GB_CONN_N", "page_ids": ["short"]}, "not a Notion id"),
        ("s3", {"bucket": "Bad_Bucket", "access_key_env": "GB_CONN_A", "secret_key_env": "GB_CONN_S"}, "valid bucket"),
        ("jira", {"base_url": "https://j.test", "jql": "x"}, "'API token variable' is required"),
        ("webdav", {"url": "https://u:p@dav.test/"}, "user name or password"),
    ]
    for kind, cfg, msg in bad:
        with pytest.raises(ConfigError, match=msg):
            validate_config(kind, cfg)
    n = validate_config("notion", {"token_env": "GB_CONN_N", "page_ids":
                                   ["https://www.notion.so/My-Page-0123456789abcdef0123456789ABCDEF?pvs=4"]})
    assert n["page_ids"] == ["0123456789abcdef0123456789abcdef"]
    # secrets are read at run time from the named variable
    cfg = {"token_env": "GB_CONN_T"}
    assert base.secret({}, "token_env") == ""
    with pytest.raises(ConnectorError, match="no environment variable is configured"):
        base.secret({}, "token_env", required=True)
    with pytest.raises(ConnectorError, match="GB_CONN_T is not set"):
        base.secret(cfg, "token_env")
    monkeypatch.setenv("GB_CONN_T", "s3cret")
    assert base.secret(cfg, "token_env") == "s3cret"
    monkeypatch.setenv("GB_DATABASE_URL", "sqlite://")
    with pytest.raises(ConnectorError, match="not allowed"):
        base.secret({"token_env": "GB_DATABASE_URL"}, "token_env")     # even if it reached the database somehow
    with pytest.raises(NotImplementedError):
        base.Connector().list_items({}, None)


# ── incremental sync ─────────────────────────────────────────────────────────────────────────────────────────
def test_sync_new_changed_unchanged_gone(client, fake):
    cid = make(client, "fake", {})
    loads = []

    def lazy(text):
        def load():
            loads.append(text)
            return text
        return load

    fake.items = [Item("a", "Alpha", "https://x.test/a", filename="a.md", data="Alpha is the first letter."),
                  Item("b", "Beta", filename="b.txt", load=lazy("Beta is the second letter."), version="v1"),
                  Item("a", "dup of a", data="ignored: same id listed twice"), Item("  ", data="no id")]
    st = sync(cid, None)
    assert counts(st) == (2, 0, 0, 0, 0) and st["listed"] == 2 and fake.since is None
    docs = client.get("/api/workspaces/w1/documents").json()
    assert {d["filename"] for d in docs} == {"my fake/a.md", "my fake/b.txt"} and {d["status"] for d in docs} == {"ingested"}
    first = items(cid)
    assert first["a"].title == "Alpha" and first["a"].url == "https://x.test/a" and first["b"].version == "v1"

    st = sync(cid, None)                                           # nothing changed
    assert counts(st) == (0, 0, 2, 0, 0) and loads == ["Beta is the second letter."]   # b was not downloaded again
    assert fake.since is not None and len(client.get("/api/workspaces/w1/documents").json()) == 2

    fake.items = [Item("a", "Alpha", filename="a.md", data="Alpha is the first GREEK letter."),      # content changed
                  Item("b", "Beta", filename="b.txt", load=lazy("Beta, revised."), version="v2")]    # version changed
    st = sync(cid, None)
    assert counts(st) == (0, 2, 0, 0, 0)
    after = items(cid)
    assert after["a"].document_id != first["a"].document_id and after["b"].version == "v2"
    assert len(client.get("/api/workspaces/w1/documents").json()) == 4       # old versions are kept (see docs)

    fake.items = [fake.items[0]]                                   # b vanished at the source
    st = sync(cid, None)
    assert counts(st) == (0, 0, 1, 1, 0)
    assert items(cid)["b"].status == "gone" and items(cid)["a"].status == "active"
    with session_scope() as s:
        ev = s.query(AuditEvent).filter(AuditEvent.action == "connector.run").order_by(AuditEvent.id.desc()).first()
        assert ev.actor == "tester" and ev.details["gone"] == 1 and ev.details["gone_documents"] == [after["b"].document_id]
        c = s.get(Connector, cid)
        assert c.last_status == "ok" and c.last_stats["gone"] == 1 and c.last_error == ""

    fake.items.append(Item("b", "Beta", filename="b.txt", load=lazy("Beta, revised."), version="v2"))   # it came back
    assert counts(sync(cid, None)) == (0, 0, 2, 0, 0) and items(cid)["b"].status == "active"


def test_sync_failures_keep_items_and_report_plainly(client, fake, monkeypatch):
    cid = make(client, "fake", {})

    def broken():
        raise ConnectorError("the file is locked")

    fake.items = [Item("ok", filename="ok.md", data="Fine text."), Item("pic", filename="blob.zzz", data=b"\x00\x01"),
                  Item("locked", filename="l.md", load=broken), Item("blank", filename="e.md", data="   ")]
    st = sync(cid, None)
    assert counts(st) == (1, 0, 0, 0, 3)
    assert any("unsupported file type" in e for e in st["errors"]) and any("locked: the file is locked" in e for e in st["errors"])
    with session_scope() as s:
        assert s.get(Connector, cid).last_status == "partial"

    # a listing that breaks half-way: what was seen is kept, nothing is marked gone
    fake.items, fake.error = [], ConnectorError("GitHub's rate limit is used up", "Wait for the reset.", 403)
    st = sync(cid, None)
    assert st["error"] == "GitHub's rate limit is used up" and st["gone"] == 0 and items(cid)["ok"].status == "active"
    with session_scope() as s:
        c = s.get(Connector, cid)
        assert c.last_status == "failed" and "Wait for the reset" in c.last_error
    fake.error = httpx.ReadTimeout("slow")
    assert "network problem: ReadTimeout" in sync(cid, None)["error"]
    fake.error = KeyError("items")
    assert "something unexpected (KeyError" in sync(cid, None)["error"]
    assert fake.since is None                                      # after a failed run there is no "since"

    # the item limit cuts the listing short: again nothing is marked gone
    fake.error = None
    fake.items = [Item(f"n{i}", filename=f"n{i}.md", data=f"Note number {i}.") for i in range(5)]
    with session_scope() as s:
        c = s.get(Connector, cid)
        c.config = {**c.config, "limit": 3}
    st = sync(cid, None)
    assert st["listed"] == 3 and st["truncated"] and st["gone"] == 0 and st["new"] == 3
    with session_scope() as s:
        assert s.get(Connector, cid).last_status == "partial"

    long_id = "https://x.test/" + "p" * 600
    assert len(service.item_key(long_id)) == 400 and service.item_key(long_id) == service.item_key(long_id + " ")
    with session_scope() as s, pytest.raises(KeyError):
        service.run_connector(s, "missing", "t")


def test_same_content_from_two_connectors_is_stored_once(client, fake):
    a, b = make(client, "fake", {}, name="one"), make(client, "fake", {}, name="two")
    fake.items = [Item("x", filename="x.md", data="Shared paragraph of text.")]
    assert sync(a, None)["duplicates"] == 0
    st = sync(b, None)
    assert st["new"] == 1 and st["duplicates"] == 1 and items(a)["x"].document_id == items(b)["x"].document_id
    assert len(client.get("/api/workspaces/w1/documents").json()) == 1


def test_extract_setting_queues_extraction(client, fake):
    cid = make(client, "fake", {"extract": True})
    fake.items = [Item("x", filename="x.md", data="Some text to extract facts from.")]
    sync(cid, None)
    with session_scope() as s:
        assert [j.kind for j in s.query(Job).all()] == ["extract_document"]


# ── API ──────────────────────────────────────────────────────────────────────────────────────────────────────
def test_kinds_describe_their_forms(client):
    kinds = {k["kind"]: k for k in client.get("/api/connectors/kinds").json()}
    assert set(kinds) == {"web", "rss", "github", "jira", "notion", "webdav", "s3"}
    gh = {f["name"]: f for f in kinds["github"]["fields"]}
    assert gh["repo"] == {"name": "repo", "label": "Repository", "type": "string", "required": True,
                          "secret_env": False, "help": "owner/name, for example octocat/hello-world.", "default": None}
    assert gh["token_env"]["secret_env"] and gh["issue_state"]["choices"] == ["open", "closed", "all"]
    assert gh["paths"]["default"] == ["**/*.md"] and {"limit", "extract"} <= set(gh)
    for k in kinds.values():
        assert k["label"] and k["description"] and all(f["label"] and f["type"] for f in k["fields"])
        assert all(f["name"].endswith("_env") for f in k["fields"] if f["secret_env"])


def test_connector_crud(client, fake):
    client.post("/api/workspaces", json={"id": "w1", "name": "w1"})
    base_url = "/api/workspaces/w1/connectors"
    assert client.get(base_url).json() == []
    assert client.get("/api/workspaces/nope/connectors").status_code == 404
    bad = client.post(base_url, json={"kind": "github", "name": "x", "config": {"repo": "o/r", "token_env": "ghp_realtoken"}})
    assert bad.status_code == 422 and "never the secret itself" in bad.json()["detail"]
    assert client.post(base_url, json={"kind": "push", "name": "x"}).status_code == 422
    assert client.post(base_url, json={"kind": "telepathy", "name": "x"}).status_code == 422
    assert client.post(base_url, json={"kind": "fake", "name": "", "config": {}}).status_code == 422
    assert client.post(base_url, json={"kind": "fake", "name": "x", "schedule_minutes": -5}).status_code == 422
    c = client.post(base_url, json={"kind": "fake", "name": " Docs ", "config": {"note": "hi"}, "schedule_minutes": 30}).json()
    assert c["name"] == "Docs" and c["config"] == {"note": "hi", "limit": 500, "extract": True}
    assert c["schedule_minutes"] == 30 and c["enabled"] and c["last_status"] == "" and c["created_by"] == "dev-user"
    cid = c["id"]
    got = client.get(f"{base_url}/{cid}").json()
    assert got["items"] == 0 and got["running_job_id"] is None and got["last_run_at"] is None
    assert client.get(f"{base_url}/nope").status_code == 404
    client.post("/api/workspaces", json={"id": "w2", "name": "w2"})
    assert client.get(f"/api/workspaces/w2/connectors/{cid}").status_code == 404     # other workspace
    up = client.put(f"{base_url}/{cid}", json={"name": "Docs 2", "config": {"note": "new"}, "schedule_minutes": 0,
                                               "enabled": False})
    assert up.status_code == 200 and up.json()["name"] == "Docs 2" and up.json()["config"]["note"] == "new"
    assert not up.json()["enabled"] and up.json()["schedule_minutes"] == 0
    assert client.put(f"{base_url}/{cid}", json={"config": {"zzz": 1}}).status_code == 422
    assert client.post(f"{base_url}/{cid}/run").status_code == 409                    # disabled
    assert client.put(f"{base_url}/{cid}", json={"enabled": True}).json()["enabled"]
    fake.items = [Item("a", "A", filename="a.md", data="Text of A.")]
    sync(cid, None)
    lst = client.get(base_url).json()
    assert len(lst) == 1 and lst[0]["items"] == 1 and lst[0]["last_status"] == "ok" and lst[0]["last_stats"]["new"] == 1
    rows = client.get(f"{base_url}/{cid}/items").json()
    assert rows["total"] == 1 and rows["items"][0]["external_id"] == "a" and rows["items"][0]["status"] == "active"
    assert rows["items"][0]["document_id"] and rows["items"][0]["content_sha"]
    assert client.get(f"{base_url}/{cid}/items?status=gone").json() == {"total": 0, "items": []}
    assert client.get(f"{base_url}/{cid}/items?status=bogus").status_code == 422
    d = client.delete(f"{base_url}/{cid}")
    assert d.status_code == 200 and d.json() == {"deleted": cid, "items": 1}
    assert client.get(f"{base_url}/{cid}").status_code == 404
    assert len(client.get("/api/workspaces/w1/documents").json()) == 1               # documents stay
    with session_scope() as s:
        actions = [e.action for e in s.query(AuditEvent).filter(AuditEvent.target_id == cid).order_by(AuditEvent.id)]
    assert actions == ["connector.create", "connector.update", "connector.update", "connector.run", "connector.delete"]


def test_run_endpoint_queues_once_and_the_job_syncs(client, fake, monkeypatch):
    cid = make(client, "fake", {})
    url = f"/api/workspaces/w1/connectors/{cid}"
    fake.items = [Item("a", filename="a.md", data="Queued sync text.")]
    r1 = client.post(f"{url}/run")
    assert r1.status_code == 202 and r1.json()["reused"] is False and r1.json()["status"] == "queued"
    r2 = client.post(f"{url}/run").json()
    assert r2 == {"job_id": r1.json()["job_id"], "reused": True, "status": "queued"}   # no second job
    assert client.get(url).json()["running_job_id"] == r1.json()["job_id"]
    assert client.delete(url).status_code == 409                                       # not while a sync is pending
    assert jobs.drain() == 1
    job = client.get(f"/api/workspaces/w1/jobs/{r1.json()['job_id']}").json()
    assert job["status"] == "done" and job["result"]["new"] == 1
    assert client.get(url).json()["last_status"] == "ok" and client.get(url).json()["running_job_id"] is None

    fake.error = ConnectorError("the source is down", "Try later.")
    jid = client.post(f"{url}/run").json()["job_id"]
    assert jid != r1.json()["job_id"] and jobs.drain() == 1                            # failed, not retried
    job = client.get(f"/api/workspaces/w1/jobs/{jid}").json()
    assert job["status"] == "failed" and "the source is down — Try later." in job["error"]
    assert client.get(url).json()["last_status"] == "failed"


def test_test_endpoint_lists_without_ingesting(client, fake):
    cid = make(client, "fake", {})
    url = f"/api/workspaces/w1/connectors/{cid}/test"

    def broken():
        raise ConnectorError("not readable")

    fake.items = [Item(f"i{i}", f"Item {i}", f"https://x.test/{i}", filename=f"{i}.md", data="x" * (i + 1)) for i in range(6)]
    res = client.post(url).json()
    assert res["ok"] and [i["external_id"] for i in res["items"]] == ["i0", "i1", "i2"] and res["items"][2]["bytes"] == 3
    assert client.get("/api/workspaces/w1/documents").json() == [] and items(cid) == {}
    fake.items = []
    res = client.post(url).json()
    assert res["ok"] and res["items"] == [] and "nothing matched" in res["hint"]
    fake.items = [Item("a", load=broken)]
    res = client.post(url).json()
    assert not res["ok"] and res["error"] == "not readable" and res["items"][0]["error"] == "not readable"
    fake.items = [Item("a", load=broken), Item("b", data="fine")]
    assert client.post(url).json()["ok"]
    fake.items, fake.error = [], base.explain(401, "https://api.github.com/x", "GitHub")
    res = client.post(url).json()
    assert res == {"ok": False, "items": [], "error": "GitHub rejected the credentials (HTTP 401)",
                   "hint": "Check that the token / password environment variable is set and has not expired."}


def test_permissions(client, monkeypatch, fake):
    cid = make(client, "fake", {})
    from graphbuilder.config import get_settings

    monkeypatch.setattr(get_settings(), "auth_mode", "local")
    base_url, one = "/api/workspaces/w1/connectors", f"/api/workspaces/w1/connectors/{cid}"
    body = {"kind": "fake", "name": "n", "config": {}}
    obs = {"source": "s", "external_id": "1", "text": "An observation."}
    assert client.get(base_url).status_code == 401
    for role, expect in (("viewer", 403), ("reviewer", 403), ("editor", 200), ("admin", 200)):
        h = bearer(role)
        assert client.get(base_url, headers=h).status_code == expect
        assert client.get(one, headers=h).status_code == expect
        assert client.get(f"{one}/items", headers=h).status_code == expect
        assert client.get("/api/connectors/kinds", headers=h).status_code == expect
        assert client.post(f"{one}/test", headers=h).status_code == expect
        assert client.post(f"{one}/run", headers=h).status_code == (202 if expect == 200 else 403)
        assert client.post("/api/workspaces/w1/observations", json=obs, headers=h).status_code == expect
    for role in ("viewer", "editor"):                              # changing connectors is for admins
        h = bearer(role)
        assert client.post(base_url, json=body, headers=h).status_code == 403
        assert client.put(one, json={"name": "x"}, headers=h).status_code == 403
        assert client.delete(one, headers=h).status_code == 403
        assert client.post("/api/connectors/tick", headers=h).status_code == 403
    h = bearer("admin")
    assert client.post(base_url, json=body, headers=h).status_code == 201
    assert client.put(one, json={"name": "x"}, headers=h).status_code == 200
    assert client.post("/api/connectors/tick", headers=h).status_code == 200


# ── scheduling ───────────────────────────────────────────────────────────────────────────────────────────────
def test_enqueue_due(client, fake):
    due = make(client, "fake", {}, name="due", schedule_minutes=5)
    make(client, "fake", {}, name="manual", schedule_minutes=0)
    off = make(client, "fake", {}, name="off", schedule_minutes=5, enabled=False)
    with session_scope() as s:
        assert service.enqueue_due(s) == 1
    with session_scope() as s:
        assert service.enqueue_due(s) == 0                          # already queued: no doubling
        job = s.query(Job).one()
        assert job.kind == "connector_sync" and job.created_by == "system:connectors"
        assert job.params == {"connector_id": due, "name": "due", "scheduled": True}
    assert jobs.drain() == 1
    with session_scope() as s:
        assert service.enqueue_due(s) == 0                          # just ran
        c = s.get(Connector, due)
        assert c.last_status == "ok"
        c.last_run_at = c.last_run_at - dt.timedelta(minutes=6)
    assert client.post("/api/connectors/tick").json() == {"enqueued": 1}   # due again
    with session_scope() as s:
        s.query(Job).filter(Job.status == "queued").update({"status": "running"})
    with session_scope() as s:
        assert service.enqueue_due(s) == 0                          # still running
        s.get(Connector, off).enabled = True
    with session_scope() as s:
        assert service.enqueue_due(s) == 1                          # the newly enabled one


# ── push API ─────────────────────────────────────────────────────────────────────────────────────────────────
def test_push_observations_upsert_and_idempotency(client):
    client.post("/api/workspaces", json={"id": "w1", "name": "w1"})
    url = "/api/workspaces/w1/observations?extract=false"
    obs = {"source": "line-monitor", "external_id": "press-7/2025-03-01", "title": "Press 7 vibration",
           "text": "Vibration on press 7 exceeded the limit for 4 minutes.", "url": "https://mon.test/e/1",
           "observed_at": "2025-03-01T10:00:00Z", "metadata": {"line": "L2", "severity": 3, "tags": ["vibration"]}}
    r = client.post(url, json=obs)
    assert r.status_code == 200, r.text
    first = r.json()
    assert (first["created"], first["updated"], first["unchanged"], first["failed"]) == (1, 0, 0, 0)
    res = first["results"][0]
    assert res["status"] == "created" and res["source"] == "line-monitor" and res["external_id"] == obs["external_id"]
    docs = client.get("/api/workspaces/w1/documents").json()
    assert len(docs) == 1 and docs[0]["id"] == res["document_id"] and docs[0]["filename"] == "line-monitor/Press-7-vibration.md"

    again = client.post(url, json={**obs, "observed_at": "2025-03-01T10:05:00Z"}).json()   # re-sent: nothing happens
    assert again["unchanged"] == 1 and again["results"][0]["document_id"] == res["document_id"]
    assert len(client.get("/api/workspaces/w1/documents").json()) == 1

    changed = client.post(url, json={**obs, "text": "Vibration on press 7 is back to normal."}).json()
    assert changed["updated"] == 1 and changed["results"][0]["document_id"] != res["document_id"]
    assert len(client.get("/api/workspaces/w1/documents").json()) == 2

    batch = client.post(url, json={"items": [
        {**obs, "text": "Vibration on press 7 is back to normal."},                          # unchanged
        {"source": "robot-3", "text": "Gripper torque dropped during cycle 5121."},        # no id: derived from content
        {"source": "robot-3", "external_id": "empty", "text": "   "},                       # nothing to store
    ]}).json()
    assert (batch["created"], batch["updated"], batch["unchanged"], batch["failed"]) == (1, 0, 1, 1)
    assert batch["results"][2]["status"] == "failed" and "no text" in batch["results"][2]["error"]
    assert len(batch["results"][1]["external_id"]) == 32
    resend = client.post(url, json={"source": "robot-3", "text": "Gripper torque dropped during cycle 5121."}).json()
    assert resend["unchanged"] == 1

    # every pushing system shows up as a source of kind "push"
    conns = {c["name"]: c for c in client.get("/api/workspaces/w1/connectors").json()}
    assert set(conns) == {"line-monitor", "robot-3"} and conns["line-monitor"]["kind"] == "push"
    assert conns["line-monitor"]["items"] == 1 and conns["robot-3"]["last_status"] == "ok"
    pid = conns["line-monitor"]["id"]
    it = client.get(f"/api/workspaces/w1/connectors/{pid}/items").json()["items"][0]
    assert it["title"] == "Press 7 vibration" and it["url"] == "https://mon.test/e/1" and it["updated_at"].startswith("2025-03-01T10:00")
    assert client.post(f"/api/workspaces/w1/connectors/{pid}/run").status_code == 422
    assert client.post(f"/api/workspaces/w1/connectors/{pid}/test").status_code == 422
    assert client.put(f"/api/workspaces/w1/connectors/{pid}", json={"name": "renamed"}).status_code == 422
    assert client.put(f"/api/workspaces/w1/connectors/{pid}", json={"enabled": False}).status_code == 200
    with session_scope() as s:
        assert service.enqueue_due(s) == 0
        assert "push API" in service.run_connector(s, pid, "t")["error"]
        assert s.query(AuditEvent).filter(AuditEvent.action == "observation.push").count() == 3


def test_push_validation_and_extraction(client):
    client.post("/api/workspaces", json={"id": "w1", "name": "w1"})
    url = "/api/workspaces/w1/observations"
    assert client.post("/api/workspaces/nope/observations", json={"source": "s", "text": "t"}).status_code == 404
    r = client.post(url, json={"source": "s"})
    assert r.status_code == 422 and r.json()["detail"].startswith("observation 1: text:")
    r = client.post(url, json={"items": [{"source": "s", "text": "fine"}, {"source": "", "text": "x"}]})
    assert r.status_code == 422 and r.json()["detail"].startswith("observation 2: source:")
    assert client.post(url, json={"items": []}).status_code == 422
    assert client.post(url, json={"items": "many"}).status_code == 422
    assert client.post(url, json={"source": "s", "text": "t", "observed_at": "yesterday"}).status_code == 422
    too_many = {"items": [{"source": "s", "external_id": str(i), "text": f"t{i}"} for i in range(501)]}
    r = client.post(url, json=too_many)
    assert r.status_code == 413 and "at most 500" in r.json()["detail"]
    assert client.get("/api/workspaces/w1/documents").json() == []                  # all or nothing on bad input
    ok = client.post(url, json={"source": "s", "external_id": "1", "text": "Pump P-101 tripped on high temperature."})
    assert ok.status_code == 200 and ok.json()["created"] == 1                     # extraction is queued by default
    with session_scope() as s:
        assert [j.kind for j in s.query(Job).all()] == ["extract_document"]
