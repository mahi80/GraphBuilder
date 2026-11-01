"""Structured data -> ontology + R2RML: introspection, mapping, R2RML (cross-checked with Morph-KGC), loading."""

import sqlite3

import httpx
import pytest
from rdflib import Graph, URIRef
from rdflib.namespace import RDF

from graphbuilder import cli, jobs
from graphbuilder.config import get_settings
from graphbuilder.graph import get_graph_store
from graphbuilder.ontology.seeds import load_seed
from graphbuilder.structured import from_database, from_openmetadata, generate_mapping, materialize, redact_url, to_r2rml
from graphbuilder.structured.mapping import apply_to_ontology
from graphbuilder.structured.service import StructuredError, resolve_connection, storable_connection

RDFS_LABEL = URIRef("http://www.w3.org/2000/01/rdf-schema#label")


@pytest.fixture
def bank_db(tmp_path):
    p = tmp_path / "bank.db"
    c = sqlite3.connect(p)
    c.executescript("""
    create table customers(customer_id integer primary key, full_name text not null, email text, segment text);
    create table accounts(account_id integer primary key, iban varchar(34) unique,
                          customer_id integer references customers(customer_id), balance numeric(12,2), opened_on date);
    create table loans(loan_id integer primary key, account_id integer references accounts(account_id),
                       principal real, rate real, status text);
    insert into customers values (1,'Asha Rao','a@x.com','retail'), (2,'Ben Li','b@x.com','sme');
    insert into accounts values (10,'DE00 1',1,1200.5,'2024-01-02'), (11,'DE00 2',2,99,'2025-03-04');
    insert into loans values (100,10,50000,0.07,'active'), (101,11,900,0.1,'closed');
    """)
    c.commit()
    c.close()
    return f"sqlite:///{p}"


def test_introspect_and_generate_mapping(bank_db):
    snap = from_database(bank_db)
    m = generate_mapping(snap, load_seed("bfsi"))
    t = {x.table: x for x in m.tables}
    assert t["customers"].class_name == "Customer" and t["customers"].label_column == "full_name"
    assert t["accounts"].subject_columns == ["account_id"]
    rel = t["accounts"].relations[0]
    assert (rel.columns, rel.ref_table, rel.relation) == (["customer_id"], "customers", "hasCustomer")
    cols = {c.column: c for c in t["accounts"].columns}
    assert "customer_id" not in cols                          # FK column becomes a relation, not a property
    assert not cols["account_id"].include                     # integer surrogate key only lives in the IRI
    assert cols["balance"].datatype == "float" and cols["opened_on"].datatype == "date"


def test_r2rml_matches_independent_processor(bank_db, tmp_path):
    """Our in-process loader and Morph-KGC (a W3C R2RML engine) must produce the same triples."""
    morph_kgc = pytest.importorskip("morph_kgc")
    onto = load_seed("bfsi")
    m = generate_mapping(from_database(bank_db), onto)
    merged, added = apply_to_ontology(m, onto)
    assert added == {"classes": 3, "properties": 9, "relations": 2}
    mp = tmp_path / "mapping.ttl"
    mp.write_text(to_r2rml(m, merged).serialize(format="turtle"))
    cfg = tmp_path / "cfg.ini"
    cfg.write_text(f"[CONFIGURATION]\noutput_format=N-TRIPLES\n[DB]\nmappings={mp}\ndb_url={bank_db}\n")
    theirs = set(morph_kgc.materialize(str(cfg)))
    g = Graph()
    res = materialize(m, merged, bank_db, None, "ws", ntriples=g)
    assert res["errors"] == [] and res["nodes"] == 6 and res["edges"] == 4
    # we add a display label for rows of tables without a name column; everything else must match exactly
    no_label = {m.base_iri + "accounts/", m.base_iri + "loans/"}
    ours = {t for t in g if not (t[1] == RDFS_LABEL and any(str(t[0]).startswith(p) for p in no_label))}
    assert ours == theirs
    loan = URIRef(m.base_iri + "loans/100")
    assert (loan, RDF.type, URIRef("https://graphbuilder.local/bfsi#Loan")) in theirs


def _om_transport():
    tables = [
        {"name": "clients", "fullyQualifiedName": "pg.bank.core.clients", "description": "Retail clients",
         "tags": [{"tagFQN": "BankGlossary.Person", "source": "Glossary"}],
         "columns": [
             {"name": "client_id", "dataType": "BIGINT", "constraint": "PRIMARY_KEY"},
             {"name": "name", "dataType": "VARCHAR"},
             {"name": "pan", "dataType": "VARCHAR", "tags": [{"tagFQN": "PII.Sensitive", "source": "Classification"}]},
         ]},
        {"name": "cards", "fullyQualifiedName": "pg.bank.core.cards",
         "columns": [{"name": "card_no", "dataType": "VARCHAR"}, {"name": "holder", "dataType": "BIGINT"},
                     {"name": "tier", "dataType": "VARCHAR"}],
         "tableConstraints": [
             {"constraintType": "PRIMARY_KEY", "columns": ["card_no"]},
             {"constraintType": "FOREIGN_KEY", "columns": ["holder"],
              "referredColumns": ["pg.bank.core.clients.client_id"]}]},
    ]
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen.update(req.url.params)
        assert req.headers["Authorization"] == "Bearer tok"
        if req.url.params.get("after") == "c1":
            return httpx.Response(200, json={"data": tables[1:], "paging": {}})
        return httpx.Response(200, json={"data": tables[:1], "paging": {"after": "c1"}})

    return httpx.MockTransport(handler), seen


def test_openmetadata_glossary_classification_and_fk():
    transport, seen = _om_transport()
    http = httpx.Client(base_url="http://om", transport=transport, headers={"Authorization": "Bearer tok"})
    snap = from_openmetadata("http://om", "tok", database_schema="pg.bank.core", client=http)
    assert seen["databaseSchema"] == "pg.bank.core" and "tableConstraints" in seen["fields"]
    assert [t.name for t in snap.tables] == ["clients", "cards"]          # paged with the `after` cursor
    cards = snap.tables[1]
    assert cards.primary_key == ["card_no"]
    assert (cards.foreign_keys[0].ref_table, cards.foreign_keys[0].ref_columns) == ("clients", ["client_id"])
    m = generate_mapping(snap, load_seed("bfsi"))
    clients = m.tables[0]
    assert (clients.class_name, clients.matched_by) == ("Person", "glossary")   # glossary term wins over the name
    pan = next(c for c in clients.columns if c.column == "pan")
    assert not pan.include and "PII.Sensitive" in pan.reason                    # classified PII stays out
    assert m.tables[1].relations[0].relation == "holder"           # no _id suffix: the column name is the role


def test_passwords_never_stored(monkeypatch):
    monkeypatch.setitem(get_settings().sources, "core", "postgresql://u:secret@db/bank")
    assert "secret" not in redact_url("postgresql://u:secret@db/bank")
    assert storable_connection("core") == "core"
    assert storable_connection("postgresql://u:secret@db/bank") == ""
    assert storable_connection("sqlite:///x.db") == "sqlite:///x.db"
    assert resolve_connection("core") == "postgresql://u:secret@db/bank"
    with pytest.raises(StructuredError, match="password"):
        resolve_connection("postgresql://u:secret@db/bank")
    with pytest.raises(StructuredError, match="unknown source"):
        resolve_connection("nope")


def test_api_end_to_end(client, bank_db):
    client.post("/api/workspaces", json={"id": "sd", "name": "sd", "seed": "bfsi"})
    r = client.post("/api/workspaces/sd/structured/introspect", json={"name": "core", "url": bank_db})
    assert r.status_code == 201, r.text
    proj = r.json()
    pid, mapping = proj["id"], proj["mapping"]
    assert proj["connection"] == bank_db and proj["tables"] == 3

    # edits are validated against the introspected schema (no arbitrary SQL identifiers)
    bad = {"mapping": {**mapping, "tables": [{**mapping["tables"][0], "label_column": "x; drop table loans"}]}}
    assert client.put(f"/api/workspaces/sd/structured/{pid}/mapping", json=bad).status_code == 422
    # rename a property and exclude a column
    t = next(x for x in mapping["tables"] if x["table"] == "customers")
    for c in t["columns"]:
        if c["column"] == "email":
            c["include"] = False
        if c["column"] == "segment":
            c["property"] = "customerSegment"
    assert client.put(f"/api/workspaces/sd/structured/{pid}/mapping", json={"mapping": mapping}).status_code == 200

    ttl = client.get(f"/api/workspaces/sd/structured/{pid}/r2rml.ttl")
    assert ttl.status_code == 200 and "rr:TriplesMap" in ttl.text and "customerSegment" in ttl.text
    assert "email" not in Graph().parse(data=ttl.text.split("\n", 3)[-1], format="turtle").serialize()
    assert "attachment" in ttl.headers["content-disposition"]
    assert "Customer" in client.get(f"/api/workspaces/sd/structured/{pid}/ontology.ttl").text

    # loading before the ontology has the classes fails loudly
    jid = client.post(f"/api/workspaces/sd/structured/{pid}/materialize").json()["job_id"]
    jobs.drain()
    assert client.get(f"/api/workspaces/sd/jobs/{jid}").json()["status"] == "failed"

    ap = client.post(f"/api/workspaces/sd/structured/{pid}/apply-ontology").json()
    assert ap["version"] and ap["added"]["classes"] == 3
    assert client.post(f"/api/workspaces/sd/structured/{pid}/apply-ontology").json()["version"] is None

    jid = client.post(f"/api/workspaces/sd/structured/{pid}/materialize").json()["job_id"]
    jobs.drain()
    res = client.get(f"/api/workspaces/sd/jobs/{jid}").json()["result"]
    assert (res["nodes"], res["edges"], res["errors"]) == (6, 4, [])
    nodes = get_graph_store().export("sd").nodes
    asha = next(n for n in nodes if n.name == "Asha Rao")
    assert asha.class_name == "Customer" and asha.properties["customerSegment"] == "retail"
    assert "email" not in asha.properties and asha.sources[0].approved_by == "mapping"
    hits = client.get("/api/workspaces/sd/graph/search", params={"q": "Asha"}).json()
    assert any(h["name"] == "Asha Rao" for h in (hits if isinstance(hits, list) else hits.get("items", [])))
    # re-running is idempotent (deterministic ids)
    client.post(f"/api/workspaces/sd/structured/{pid}/materialize")
    jobs.drain()
    assert len(get_graph_store().export("sd").nodes) == len(nodes)

    nt = client.get(f"/api/workspaces/sd/structured/{pid}/data.nt", params={"limit_per_table": 1})
    assert nt.status_code == 200 and "<https://graphbuilder.local/data/customers/1>" in nt.text
    assert client.get("/api/workspaces/sd/structured").json()[0]["last_run"]["nodes"] == 6


def test_cli_structured(client, bank_db, tmp_path, capsys):
    cli.main(["structured", "introspect", "--ws", "cl", "--name", "core", "--url", bank_db])
    out = capsys.readouterr().out
    pid = next(ln.split()[2] for ln in out.splitlines() if ln.startswith("mapping project"))
    cli.main(["structured", "export", pid, "--ws", "cl", "-o", str(tmp_path / "out")])
    assert "rr:TriplesMap" in (tmp_path / "out" / "mapping.ttl").read_text()
    cli.main(["structured", "apply", pid, "--ws", "cl"])
    cli.main(["structured", "load", pid, "--ws", "cl"])
    assert "loaded 6 nodes, 4 edges" in capsys.readouterr().out
    cli.main(["structured", "load", pid, "--ws", "cl", "--nt", str(tmp_path / "d.nt")])
    assert len(Graph().parse(tmp_path / "d.nt")) > 20


def test_label_prefers_a_name_column_over_description():
    from graphbuilder.ontology.model import Ontology
    from graphbuilder.structured.mapping import generate_mapping
    from graphbuilder.structured.sources import SchemaSnapshot, SourceColumn, SourceTable

    t = SourceTable(name="preferences", primary_key=["pref_name"], columns=[
        SourceColumn(name="pref_name", primary_key=True), SourceColumn(name="default_value"),
        SourceColumn(name="description")])
    m = generate_mapping(SchemaSnapshot(source="database", location="x", tables=[t]), Ontology())
    assert m.tables[0].label_column == "pref_name"
