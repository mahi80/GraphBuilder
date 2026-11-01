"""Open ontology library: catalog, owl:imports closure, resolvers, caching, API & CLI."""

import json
from pathlib import Path

import httpx
import pytest

from graphbuilder import cli
from graphbuilder.ontology import library
from graphbuilder.ontology.importer import import_files

FIX = Path(__file__).parent / "fixtures" / "lib"
RESOLVERS = [{"prefix": "https://spec.example.org/onto/", "template": "https://raw.example.org/repo/{path}.ttl"}]
FILES = {"https://raw.example.org/repo/LOAN/Loans.ttl": "Loans.ttl",
         "https://raw.example.org/repo/FND/Parties.ttl": "Parties.ttl"}


def fake_client(calls):
    def handler(req: httpx.Request):
        calls.append(str(req.url))
        f = FILES.get(str(req.url))
        return httpx.Response(200, content=(FIX / f).read_bytes()) if f else httpx.Response(404)
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_catalog_is_valid():
    packs = library.list_packs()
    ids = {p["id"] for p in packs}
    assert {"fibo-loans", "fibo-banking", "iof-core", "iof-biopharma", "sosa-ssn", "gs1-webvoc", "schema-org"} <= ids
    for p in library.catalog()["packs"]:
        assert p["entry"] and p["license"] and p["homepage"].startswith("https://github.com/")
    assert library.resolve_url("https://spec.edmcouncil.org/fibo/ontology/LOAN/LoansGeneral/Loans/",
                               library.catalog()["resolvers"]) == \
        "https://raw.githubusercontent.com/edmcouncil/fibo/master/LOAN/LoansGeneral/Loans.rdf"


def test_closure_follows_imports_resolves_and_caches(tmp_path):
    calls = []
    f = library.Fetcher(str(tmp_path), client=fake_client(calls))
    res = library.fetch_closure(["https://spec.example.org/onto/LOAN/Loans/"], fetcher=f, resolvers=RESOLVERS)
    assert res.files == ["https://raw.example.org/repo/LOAN/Loans.ttl", "https://raw.example.org/repo/FND/Parties.ttl"]
    assert res.unresolved == ["https://commons.example.org/Missing/"]
    from graphbuilder.ontology.importer import from_rdf

    onto, rep = from_rdf(res.graph)
    assert onto.rel("hasBorrower").range == "Party"          # range resolved via the imported module
    assert onto.is_a("Borrower", "Party")
    # second run is served from the disk cache (only the unresolvable IRI is requested again)
    calls.clear()
    library.fetch_closure(["https://spec.example.org/onto/LOAN/Loans/"], fetcher=f, resolvers=RESOLVERS)
    assert calls == ["https://commons.example.org/Missing/"]


def test_schema_org_style_properties():
    onto, rep = import_files([("schema.ttl", (FIX / "schema_mini.ttl").read_bytes())])
    names = {c.name for c in onto.classes}
    assert "Text" not in names and "URL" not in names                  # datatypes are not classes
    assert onto.all_properties("Organization")["legalName"].datatype == "string"
    assert "url" in onto.all_properties("Person")                      # inherited from Thing
    assert onto.rel("founder").domain == "Organization" and onto.rel("founder").range == "Person"


@pytest.fixture
def offline_pack(monkeypatch, tmp_path):
    cat = {"resolvers": RESOLVERS, "packs": [{
        "id": "test-loans", "name": "Test Loans", "domain": "Finance", "publisher": "Test", "license": "MIT",
        "homepage": "https://github.com/x/y", "description": "test",
        "entry": ["https://spec.example.org/onto/LOAN/Loans/"], "follow_imports": True, "max_files": 10}]}
    monkeypatch.setattr(library, "catalog", lambda: cat)
    real = library.Fetcher
    monkeypatch.setattr(library, "Fetcher", lambda *a, **k: real(str(tmp_path), client=fake_client([])))


def test_library_api_preview_and_merge(client, offline_pack):
    client.post("/api/workspaces", json={"id": "lib", "name": "Lib", "seed": "bfsi"})
    assert [p["id"] for p in client.get("/api/ontology/library").json()] == ["test-loans"]
    dry = client.post("/api/workspaces/lib/ontology/library/test-loans", json={"dry_run": True}).json()
    assert dry["dry_run"] and dry["report"]["files"] == 2 and dry["report"]["unresolved_imports"] == 1
    r = client.post("/api/workspaces/lib/ontology/library/test-loans", json={"mode": "merge"}).json()
    assert r["version"] == 2
    onto = client.get("/api/workspaces/lib/ontology").json()["ontology"]
    names = {c["name"] for c in onto["classes"]}
    assert {"Loan", "ConsumerLoan", "Borrower", "Regulator"} <= names     # pack merged into the BFSI seed
    assert client.post("/api/workspaces/lib/ontology/library/nope", json={}).status_code == 404


def test_library_cli(client, offline_pack, capsys):
    cli.main(["library", "list"])
    assert "test-loans" in capsys.readouterr().out
    cli.main(["library", "import", "test-loans", "--ws", "libcli"])
    out = capsys.readouterr().out
    assert "2 files" in out and "saved ontology v1" in out
    json.dumps(out)
