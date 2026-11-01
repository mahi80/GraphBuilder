"""OKF v0.2 bundle export: structure, conformance, typed relations, provenance and product/version scope."""

import io
import zipfile

from graphbuilder.ontology.okf import parse_frontmatter, validate

from .test_rag import _build


def _bundle(client, **params):
    r = client.get("/api/workspaces/bank/export/okf", params=params)
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    z = zipfile.ZipFile(io.BytesIO(r.content))
    root = z.namelist()[0].split("/")[0]
    return {n[len(root) + 1:]: z.read(n).decode() for n in z.namelist()}


def test_okf_bundle_is_conformant_with_typed_relations_and_sources(client, tmp_path):
    _build(client, tmp_path)
    files = _bundle(client)
    assert validate(files) == []                                     # every page typed, every /link resolves
    meta, _ = parse_frontmatter(files["index.md"])
    assert meta == {"okf_version": "0.2"}
    assert "log.md" in files and "**Export**" in files["log.md"]

    pages = {p: parse_frontmatter(t) for p, t in files.items() if p.startswith("entities/") and
             not p.endswith("index.md")}
    hdfc = next((m, b) for m, b in pages.values() if m["title"].startswith("HDFC"))
    m, body = hdfc
    assert m["class"] == f"/ontology/classes/{m['type']}.md"
    cls = parse_frontmatter(files[m["class"].lstrip("/")])[0]
    assert cls["type"] == "Ontology Class" and cls["entity_count"] >= 1
    reg = next(r for r in m["relations"] if r["relation"] == "regulatedBy")
    assert reg["direction"] == "out" and reg["target"].lstrip("/") in files       # edge type kept in frontmatter
    assert any(s["resource"].startswith("https://docs/") for s in m["sources"])   # chatbot chunk URLs
    assert any(s["title"].startswith("Bank docs") for s in m["sources"])          # breadcrumb as title
    assert {"product": "Bank", "version": "2406"} in m["applies_to"]
    assert m["verified"] and m["verified"][0]["by"].startswith("human:")
    assert "## Evidence" in body and "[^" in body


def test_okf_scope_filters_to_one_version(client, tmp_path):
    _build(client, tmp_path)
    full = _bundle(client)
    v12 = _bundle(client, product="Bank", version="2412")
    assert validate(v12) == []
    def titles(fs):
        return {parse_frontmatter(t)[0].get("title") for p, t in fs.items()
                if p.startswith("entities/") and not p.endswith("index.md")}
    assert titles(v12) < titles(full)                     # 2406-only facts (Master Direction) dropped
    for p, t in v12.items():
        if p.startswith("entities/") and not p.endswith("index.md"):
            assert all("/2412/" in s["resource"] for s in parse_frontmatter(t)[0].get("sources", []))


def test_okf_summary_lists_scopes_and_matches_bundle(client, tmp_path):
    _build(client, tmp_path)
    full = client.get("/api/workspaces/bank/export/okf/summary").json()
    assert {(x["product"], x["version"]) for x in full["scopes"]} == {("Bank", "2406"), ("Bank", "2412")}
    files = _bundle(client)
    assert full["pages"] == len(files)                                     # summary predicts the bundle exactly
    assert full["entities"] == sum(1 for p in files if p.startswith("entities/") and p.count("/") == 2
                                   and not p.endswith("index.md"))
    v12 = client.get("/api/workspaces/bank/export/okf/summary", params={"product": "Bank", "version": "2412"}).json()
    assert 0 < v12["entities"] < full["entities"] and v12["version"] == "2412"
    none = client.get("/api/workspaces/bank/export/okf/summary", params={"version": "9999"}).json()
    assert none["entities"] == 0
