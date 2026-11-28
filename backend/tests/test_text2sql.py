"""Ontology-guided text-to-SQL: semantic layer, plan -> verify -> compile -> gate -> execute, history, evaluation."""

import sqlite3

import pytest
import sqlglot
from sqlalchemy import select

from graphbuilder import db as gdb
from graphbuilder.auth import Principal, get_principal
from graphbuilder.llm import FakeLLM, set_llm
from graphbuilder.structured import text2sql as t2s
from graphbuilder.structured.text2sql_models import Plan, T2SMeasure, T2STerm

WS = "/api/workspaces/tq/text2sql"


@pytest.fixture
def bank(tmp_path):
    p = tmp_path / "bank.db"
    c = sqlite3.connect(p)
    c.executescript("""
    create table customers(customer_id integer primary key, full_name text not null, email text, segment text,
                           vip boolean);
    create table accounts(account_id integer primary key, iban varchar(34),
                          customer_id integer references customers(customer_id), balance numeric(12,2), opened_on date);
    create table loans(loan_id integer primary key, account_id integer references accounts(account_id),
                       principal real, rate real, status text);
    create table payments(payment_id integer primary key, loan_id integer references loans(loan_id),
                          amount real, paid_on date);
    create table transfers(transfer_id integer primary key, from_account_id integer references accounts(account_id),
                           to_account_id integer references accounts(account_id), amount real);
    create table branches(branch_id integer primary key, city text);
    insert into customers values (1,'Asha Rao','a@x.com','retail',1), (2,'Ben Li','b@x.com','sme',0),
                                 (3,'Cy Wu','c@x.com','retail',0);
    insert into accounts values (10,'DE1',1,1200.5,'2024-01-02'), (11,'DE2',2,99,'2025-03-04'),
                                (12,'DE3',3,500,'2024-06-30'), (13,'DE4',1,10,'2023-12-31');
    insert into loans values (100,10,50000,0.07,'active'), (101,11,900,0.1,'closed'), (102,12,2000,0.05,'active'),
                             (103,10,1000,0.06,'defaulted');
    insert into payments values (1,100,500,'2024-02-01'), (2,100,500,'2024-03-01'), (3,102,100,'2024-07-15');
    insert into transfers values (1,10,11,50), (2,11,12,70);
    insert into branches values (1,'Pune');
    """)
    c.commit()
    c.close()
    return p


@pytest.fixture
def proj(client, bank):
    """Workspace + mapping project over the bank database (email excluded as PII) + bootstrapped semantic layer."""
    client.post("/api/workspaces", json={"id": "tq", "name": "tq", "seed": "bfsi"})
    r = client.post("/api/workspaces/tq/structured/introspect", json={"name": "core", "url": f"sqlite:///{bank}"})
    assert r.status_code == 201, r.text
    body = r.json()
    for t in body["mapping"]["tables"]:
        for c in t["columns"]:
            if c["column"] == "email":
                c["include"] = False
    assert client.put(f"/api/workspaces/tq/structured/{body['id']}/mapping",
                      json={"mapping": body["mapping"]}).status_code == 200
    r = client.post(f"{WS}/bootstrap", json={"project_id": body["id"]})
    assert r.status_code == 200, r.text
    return body["id"]


def measure(client, pid, name, expression, certify=True, **kw):
    r = client.post(f"{WS}/measures", json={"project_id": pid, "name": name, "expression": expression, **kw})
    assert r.status_code == 201, r.text
    if certify:
        assert client.post(f"{WS}/measures/{r.json()['id']}/certify").json()["status"] == "certified"
    return r.json()


def run(client, pid, plan, **kw):
    r = client.post(f"{WS}/plan", json={"project_id": pid, "plan": plan, **kw})
    assert r.status_code == 200, r.text
    return r.json()


def as_role(client, role, sub="vic"):
    client.app.dependency_overrides[get_principal] = lambda: Principal(sub, [role])


@pytest.fixture(autouse=True)
def _reset_overrides():
    yield
    from graphbuilder.main import app

    app.dependency_overrides.pop(get_principal, None)


# ── semantic layer ───────────────────────────────────────────────────────────

def test_bootstrap_terms_joins_and_crud(client, proj):
    sem = client.get(f"{WS}/semantic", params={"project_id": proj}).json()
    assert sem["dialect"] == "sqlite"
    terms = {t["key"]: t for t in sem["terms"]}
    assert terms["customers"]["kind"] == "entity" and terms["customers"]["class_name"] == "Customer"
    assert "customers" in terms["customers"]["synonyms"]
    seg = terms["customers.segment"]
    assert (seg["table"], seg["column"], seg["datatype"], seg["source"]) == ("customers", "segment", "string", "bootstrap")
    assert terms["accounts.opened_on"]["datatype"] == "date" and terms["loans.principal"]["datatype"] == "float"
    assert "customers.email" not in terms                      # excluded (PII) columns never become terms
    assert "accounts.customer_id" not in terms and "customers.customer_id" in terms   # FK columns live in join paths
    joins = {j["id"]: j for j in sem["joins"]}
    assert joins["accounts.customer_id->customers"]["relation"] == "hasCustomer"
    assert {"transfers.from_account_id->accounts", "transfers.to_account_id->accounts"} <= set(joins)
    ms = {m["key"]: m for m in sem["measures"]}
    assert ms["customer_count"]["status"] == "draft" and ms["customer_count"]["expression"].startswith("COUNT(DISTINCT")
    # idempotent: edits survive a second bootstrap
    tid = seg["id"]
    r = client.put(f"{WS}/terms/{tid}", json={"name": "Customer segment", "synonyms": ["tier", "Tier", "customer segment"],
                                              "description": "retail / sme"})
    assert r.json()["synonyms"] == ["tier"]
    again = client.post(f"{WS}/bootstrap", json={"project_id": proj}).json()
    assert again["terms_created"] == 0 and again["measures_drafted"] == 0 and again["stale_terms"] == []
    assert client.get(f"{WS}/semantic", params={"project_id": proj}).json()["terms"][0]["key"] == "accounts"
    # manual terms: validated against the mapping
    bad = [{"table": "nope", "column": "x"}, {"table": "customers", "column": "email"},
           {"table": "customers", "column": "segment"}, {"table": "customers", "kind": "entity"}]
    for b in bad:
        assert client.post(f"{WS}/terms", json={"project_id": proj, "name": "X", **b}).status_code == 422
    assert client.delete(f"{WS}/terms/{tid}").status_code == 204
    r = client.post(f"{WS}/terms", json={"project_id": proj, "name": "Tier", "table": "customers", "column": "SEGMENT",
                                         "synonyms": ["band"]})
    assert r.status_code == 201 and r.json()["key"] == "customers.segment" and r.json()["property"] == "segment"
    assert client.delete(f"{WS}/terms/{terms['customers']['id']}").status_code == 204
    r = client.post(f"{WS}/terms", json={"project_id": proj, "name": "Client", "table": "customers", "kind": "entity"})
    assert r.status_code == 201 and r.json()["key"] == "customers"
    assert client.put(f"{WS}/terms/nope", json={}).status_code == 404
    assert client.get(f"{WS}/semantic", params={"project_id": "nope"}).status_code == 404


def test_measure_validation_and_lifecycle(client, proj):
    bad = {
        "loans.principal": "must aggregate",
        "SUM(principal)": "table.column",
        "SUM(loans.nope)": "not mapped",
        "SUM(ghost.x)": "not in the mapping",
        "SUM(customers.email)": "not mapped",
        "SUM((select max(principal) from loans))": "sub-queries",
        "SUM(loans.principal) OVER ()": "window",
        "SUM(loans.principal) FROM loans": "single SQL expression",
        "SUM(loans.principal), 1": "single SQL expression",
        "SUM(loans.principal); drop table loans": "single SQL expression",
        "SUM(pg_sleep(loans.principal))": "not allowed",
        "SUM(": "not valid SQL",
        "COUNT(*)": "name the table",
    }
    for expr, why in bad.items():
        r = client.post(f"{WS}/measures", json={"project_id": proj, "name": "m", "expression": expr})
        assert r.status_code == 422 and why in r.json()["detail"], (expr, r.text)
    for flt, why in {"SUM(loans.rate) > 1": "aggregates", "status = 'x'": "table.column"}.items():
        r = client.post(f"{WS}/measures", json={"project_id": proj, "name": "m", "expression": "SUM(loans.principal)",
                                                "filters": [flt]})
        assert r.status_code == 422 and why in r.json()["detail"]
    for name, why in (("!!!", "letters"), ("Customer count", "already exists"), ("customers", "key of a term")):
        r = client.post(f"{WS}/measures", json={"project_id": proj, "name": name, "expression": "SUM(loans.principal)"})
        assert r.status_code == 422 and why in r.json()["detail"]
    assert client.post(f"{WS}/measures", json={"project_id": proj, "name": "m", "expression": "COUNT(*)",
                                               "table": "ghost"}).status_code == 422

    m = measure(client, proj, "Active principal", "SUM(loans.principal)", certify=False,
                filters=["loans.status = 'active'"], synonyms=["exposure"], grain="one row per loan")
    assert (m["key"], m["status"], m["table"], m["certified_by"]) == ("active_principal", "draft", "loans", "")
    out = run(client, proj, {"measures": ["active_principal"]})
    assert out["answerable"] == "partial" and out["uses_draft_measures"] and out["rows"] == [[52000.0]]
    assert "not been certified" in out["warnings"][0] and "CASE WHEN" in out["sql"]
    c = client.post(f"{WS}/measures/{m['id']}/certify").json()
    assert c["status"] == "certified" and c["certified_by"] == "dev-user" and c["certified_at"]
    out = run(client, proj, {"measures": ["active_principal"]})
    assert out["answerable"] == "yes" and not out["uses_draft_measures"] and out["warnings"] == []
    # renaming keeps the certificate; changing the definition returns it to draft
    r = client.put(f"{WS}/measures/{m['id']}", json={"name": "Active exposure", "description": "d", "grain": "g"})
    assert r.json()["status"] == "certified" and r.json()["key"] == "active_principal"
    assert client.put(f"{WS}/measures/{m['id']}", json={"expression": "SUM(loans.nope)"}).status_code == 422
    r = client.put(f"{WS}/measures/{m['id']}", json={"filters": [], "synonyms": ["book"]})
    assert r.json()["status"] == "draft" and r.json()["certified_at"] is None and r.json()["synonyms"] == ["book"]
    assert run(client, proj, {"measures": ["active_principal"]})["rows"] == [[53900.0]]
    client.post(f"{WS}/measures/{m['id']}/certify")
    assert client.post(f"{WS}/measures/{m['id']}/certify", json={"certified": False}).json()["status"] == "draft"
    assert client.delete(f"{WS}/measures/{m['id']}").status_code == 204
    assert client.post(f"{WS}/measures/{m['id']}/certify").status_code == 404
    out = run(client, proj, {"measures": ["active_principal"]})
    assert out["answerable"] == "no" and out["missing"] == ["active_principal"]


def test_certify_and_edit_permissions(client, proj):
    m = measure(client, proj, "Total principal", "SUM(loans.principal)", certify=False)
    as_role(client, "viewer")
    assert client.post(f"{WS}/measures/{m['id']}/certify").status_code == 403
    assert client.post(f"{WS}/bootstrap", json={"project_id": proj}).status_code == 403
    assert client.post(f"{WS}/measures", json={"project_id": proj, "name": "x", "expression": "SUM(loans.rate)"}
                       ).status_code == 403
    assert client.post(f"{WS}/eval", json={"project_id": proj, "items": [{"question": "q"}]}).status_code == 403
    assert run(client, proj, {"measures": ["total_principal"]})["answerable"] == "partial"     # viewers may ask
    as_role(client, "reviewer", "rita")
    assert client.put(f"{WS}/measures/{m['id']}", json={"name": "x"}).status_code == 403
    assert client.delete(f"{WS}/terms/x").status_code == 403
    done = client.post(f"{WS}/measures/{m['id']}/certify").json()
    assert done["status"] == "certified" and done["certified_by"] == "rita"
    as_role(client, "editor")
    assert client.post(f"{WS}/eval", json={"project_id": proj, "items": [{"question": "q"}]}).status_code == 403
    # a certified measure whose column left the mapping cannot be (re)certified and is refused at query time
    with gdb.session_scope() as s:
        row = s.scalar(select(T2SMeasure).where(T2SMeasure.key == "total_principal"))
        row.expression = "SUM(loans.gone)"
    assert client.post(f"{WS}/measures/{m['id']}/certify").status_code == 422
    out = run(client, proj, {"measures": ["total_principal"]})
    assert out["answerable"] == "no" and "no longer fits the mapping" in out["reason"]


# ── compile correctness ──────────────────────────────────────────────────────

def test_compile_joins_groupby_filters_time_range(client, proj, bank):
    measure(client, proj, "Total principal", "SUM(loans.principal)")
    plan = {"measures": ["total_principal"], "group_by": ["customers.segment"],
            "filters": [{"term": "loans.status", "op": "in", "value": ["active", "defaulted"]},
                        {"term": "loans.rate", "op": ">=", "value": "0.05"}],
            "time_range": {"term": "accounts.opened_on", "start": "2024-01-01", "end": "2025-01-01"},
            "order_by": [{"ref": "total_principal", "direction": "desc"}]}
    out = run(client, proj, plan, question="principal by segment")
    assert out["answerable"] == "yes" and out["executed"] and out["columns"] == ["segment", "total_principal"]
    assert out["rows"] == [["retail", 53000.0]]
    assert out["sql"] == (
        'SELECT "customers"."segment" AS "segment", SUM("loans"."principal") AS "total_principal" FROM "loans" AS "loans" '
        'INNER JOIN "accounts" AS "accounts" ON "loans"."account_id" = "accounts"."account_id" '
        'INNER JOIN "customers" AS "customers" ON "accounts"."customer_id" = "customers"."customer_id" '
        'WHERE "loans"."status" IN (\'active\', \'defaulted\') AND "loans"."rate" >= 0.05 '
        'AND "accounts"."opened_on" >= \'2024-01-01\' AND "accounts"."opened_on" < \'2025-01-01\' '
        'GROUP BY "customers"."segment" ORDER BY "total_principal" DESC LIMIT 201')
    # the same answer straight from the database
    con = sqlite3.connect(bank)
    assert con.execute("""select c.segment, sum(l.principal) from loans l join accounts a using(account_id)
        join customers c using(customer_id) where l.status in ('active','defaulted') and l.rate >= 0.05
        and a.opened_on >= '2024-01-01' and a.opened_on < '2025-01-01' group by 1""").fetchall() == [("retail", 53000.0)]
    assert [s["step"] for s in out["steps"]] == ["values", "verify", "compile", "execute"]
    assert out["plan"]["group_by"] == ["customers.segment"] and out["run_id"]

    # time bucket + having + ad-hoc aggregates
    out = run(client, proj, {"aggregates": [{"func": "sum", "term": "payments.amount"},
                                            {"func": "count", "term": "payments.payment_id"}],
                             "time_range": {"term": "payments.paid_on", "grain": "month"},
                             "order_by": [{"ref": "time_bucket"}]})
    assert out["columns"] == ["time_bucket", "sum_amount", "count_payment_id"]
    assert out["rows"] == [["2024-02-01", 500.0, 1], ["2024-03-01", 500.0, 1], ["2024-07-01", 100.0, 1]]
    measure(client, proj, "Loan rows", "COUNT(*)", table="loans")
    out = run(client, proj, {"measures": ["loan_rows"], "group_by": ["accounts.iban"],
                             "filters": [{"term": "loan_rows", "op": ">", "value": 1}]})
    assert out["rows"] == [["DE1", 2]] and "HAVING COUNT(*) > 1" in out["sql"]
    out = run(client, proj, {"measures": ["loan_rows"], "filters": [{"term": "loan_rows", "op": "between", "value": [1, 9]}]})
    assert out["rows"] == [[4]]

    # measure filters are folded into the aggregate, so differently filtered measures can share one query
    measure(client, proj, "Active borrowers", "COUNT(DISTINCT customers.customer_id)", filters=["loans.status = 'active'"])
    measure(client, proj, "Active loan rows", "COUNT(*)", table="loans",
            filters=["loans.status = 'active' OR loans.rate > 1", "loans.principal > 0"])
    out = run(client, proj, {"measures": ["active_borrowers", "active_loan_rows", "loan_rows"],
                             "filters": [{"term": "accounts.opened_on", "op": ">=", "value": "2024-01-01"}]})
    assert out["rows"] == [[2, 2, 4]] and "\"accounts\".\"opened_on\" >= '2024-01-01'" in out["sql"]
    assert ("COUNT(CASE WHEN (\"loans\".\"status\" = 'active' OR \"loans\".\"rate\" > 1) AND \"loans\".\"principal\" > 0 "
            "THEN 1 END)") in out["sql"]

    # row listings: columns, distinct, null / like / between / boolean / not-in filters, name collisions
    out = run(client, proj, {"columns": ["customers.segment"], "distinct": True, "order_by": [{"ref": "segment"}]})
    assert out["rows"] == [["retail"], ["sme"]] and "SELECT DISTINCT" in out["sql"]
    out = run(client, proj, {"columns": ["customers.full_name", "transfers.amount", "payments.amount"],
                             "filters": [{"term": "customers.vip", "op": "=", "value": True},
                                         {"term": "customers.full_name", "op": "like", "value": "A%"},
                                         {"term": "accounts.balance", "op": "between", "value": [1000, 2000]},
                                         {"term": "customers.segment", "op": "not in", "value": ["sme"]},
                                         {"term": "customers.segment", "op": "is not null"},
                                         {"term": "customers.segment", "op": "!=", "value": "sme"}],
                             "join_hints": ["transfers.from_account_id->accounts"]})
    assert out["columns"] == ["full_name", "transfers_amount", "payments_amount"]
    assert sorted(out["rows"]) == [["Asha Rao", 50.0, 500.0], ["Asha Rao", 50.0, 500.0]]
    out = run(client, proj, {"columns": ["customers.full_name"],        # literals are always escaped
                             "filters": [{"term": "customers.full_name", "op": "like", "value": "x' OR '1'='1"}]})
    assert out["rows"] == [] and "LIKE 'x'' OR ''1''=''1'" in out["sql"]
    out = run(client, proj, {"entities": ["branches"]})                    # a bare entity lists its attributes
    assert out["columns"] == ["branch_id", "city"] and out["rows"] == [[1, "Pune"]]
    out = run(client, proj, {"columns": ["accounts.iban"], "filters": [{"term": "accounts.balance", "op": "is null"}]})
    assert out["rows"] == [] and out["answerable"] == "yes"
    out = run(client, proj, {"aggregates": [{"func": "count_distinct", "term": "customers.segment"},
                                            {"func": "max", "term": "accounts.balance"},
                                            {"func": "max", "term": "loans.principal"},
                                            {"func": "min", "term": "transfers.amount"},
                                            {"func": "max", "term": "transfers.amount"},
                                            {"func": "max", "term": "payments.amount"}],
                             "entities": ["customers"], "join_hints": ["transfers.to_account_id->accounts"]})
    assert out["columns"][-2:] == ["max_amount", "max_payments_amount"] and out["rows"][0][:3] == [1, 500, 2000.0]


def test_dialect_transpile_smoke(client, proj):
    measure(client, proj, "Active principal", "SUM(loans.principal)", filters=["loans.status = 'active'"])
    plan = Plan(measures=["active_principal"], group_by=["customers.segment"],
                filters=[{"term": "customers.vip", "op": "=", "value": True}],
                time_range={"term": "accounts.opened_on", "start": "2024-01-01", "end": "2025-01-01T00:00:00",
                            "grain": "quarter"},
                order_by=[{"ref": "active_principal", "direction": "desc"}], limit=10)
    with gdb.session_scope() as s:
        layer = t2s.load_layer(s, s.get(gdb.MappingProject, proj))
        layer.dialect = "postgres"                       # compile as if the source were not SQLite
        v = t2s.verify(layer, plan)
        assert v.errors == [] and v.clarification is None
        assert "were not checked" not in " ".join(v.warnings)
        sqls = {d: t2s.compile_plan(layer, v, 100, dialect=d)
                for d in ("postgres", "snowflake", "databricks", "tsql", "bigquery", "oracle", "mysql", "")}
    for d, sql in sqls.items():
        tree = sqlglot.parse_one(sql, read=d or None)    # valid in its own dialect
        assert len(list(tree.find_all(sqlglot.exp.Join))) == 2, d
        assert t2s.safety_gate(sql, d, ["customers", "accounts", "loans"], 100)
    pg = sqls["postgres"]
    assert "DATE_TRUNC('QUARTER', \"accounts\".\"opened_on\") AS \"time_bucket\"" in pg
    assert "CAST('2024-01-01' AS DATE)" in pg and "CAST('2025-01-01T00:00:00' AS TIMESTAMP)" in pg
    assert "SUM(CASE WHEN \"loans\".\"status\" = 'active' THEN \"loans\".\"principal\" END)" in pg and pg.endswith("LIMIT 10")
    assert "DATE_TRUNC('QUARTER', \"accounts\".\"opened_on\")" in sqls["snowflake"]
    assert "`customers`.`segment`" in sqls["databricks"] and "DATE_TRUNC('QUARTER'" in sqls["databricks"]
    assert sqls["tsql"].startswith("SELECT TOP 10 ") and "[customers].[segment]" in sqls["tsql"]
    assert "FETCH FIRST 10 ROWS ONLY" in sqls["oracle"]
    # sqlglot can also carry the compiled text across dialects
    assert sqlglot.transpile(pg, read="postgres", write="snowflake")[0].startswith("SELECT")
    # SQLite has no week / quarter buckets: refused in verification, not at run time
    out = run(client, proj, {"measures": ["active_principal"],
                             "time_range": {"term": "accounts.opened_on", "grain": "quarter"}})
    assert out["answerable"] == "no" and "not supported on SQLite" in out["reason"] and out["sql"] == ""


def test_schema_qualified_tables_get_safe_aliases():
    from graphbuilder.db import MappingProject
    from graphbuilder.ontology.model import Ontology
    from graphbuilder.structured.mapping import generate_mapping
    from graphbuilder.structured.sources import ForeignKey, SchemaSnapshot, SourceColumn, SourceTable

    def tab(name, fks=()):
        return SourceTable(name=name, primary_key=["id"], foreign_keys=list(fks), columns=[
            SourceColumn(name="id", data_type="BIGINT", primary_key=True), SourceColumn(name="city"),
            SourceColumn(name="ref", data_type="BIGINT")])

    snap = SchemaSnapshot(source="openmetadata", location="om", tables=[
        tab("core.orders", [ForeignKey(columns=["ref"], ref_table="core.sites", ref_columns=["id"])]),
        tab("core.sites"), tab("crm.sites")])
    m = generate_mapping(snap, Ontology())
    p = MappingProject(id="p1", workspace_id="w", name="n", origin="openmetadata", connection="",
                       snapshot=snap.model_dump(), mapping=m.model_dump())
    gdb.init_engine("sqlite://")
    with gdb.session_scope() as s:
        s.add(p)
        s.flush()
        layer = t2s.load_layer(s, p)
        assert layer.dialect == "" and [t.key for t in layer.tables.values()] == ["orders", "core.sites", "crm.sites"]
        assert [e.id for e in layer.edges] == ["orders.ref->core.sites"]
        t2s.bootstrap(s, "w", p, "me")
        layer = t2s.load_layer(s, p)
        v = t2s.verify(layer, Plan(columns=["core.sites.city"], aggregates=[{"func": "count", "term": "orders.id"}]))
        assert v.errors == [], v.errors
        assert t2s.compile_plan(layer, v, 5) == (
            'SELECT "core_sites"."city" AS "city", COUNT("orders"."id") AS "count_id" FROM "core"."sites" AS "core_sites" '
            'INNER JOIN "core"."orders" AS "orders" ON "orders"."ref" = "core_sites"."id" '
            'GROUP BY "core_sites"."city" LIMIT 6')
        res = t2s.answer(s, "w", p, "me", plan=Plan(columns=["core.sites.city"]), dry_run=True)
        assert res["answerable"] == "yes" and not res["executed"] and "no database connection" in res["warnings"][0]
        assert "were not checked" not in str(res["warnings"])
        res = t2s.answer(s, "w", p, "me", dry_run=True, plan=Plan(
            columns=["core.sites.city"], filters=[{"term": "core.sites.city", "op": "=", "value": "Pune"}]))
        assert any("were not checked" in w for w in res["warnings"])
        with pytest.raises(t2s.T2SError, match="no database connection"):
            t2s.answer(s, "w", p, "me", plan=Plan(columns=["core.sites.city"]))
        with pytest.raises(t2s.T2SError, match="no database connection"):
            t2s.evaluate(s, "w", p, [{"question": "q"}], "me")


# ── verification ─────────────────────────────────────────────────────────────

def test_value_correction_and_suggestions(client, proj):
    base = {"columns": ["loans.loan_id"], "order_by": [{"ref": "loans.loan_id"}]}
    out = run(client, proj, base | {"filters": [{"term": "loans.status", "op": "=", "value": " ACTIVE"}]})
    assert out["answerable"] == "yes" and out["rows"] == [[100], [102]]
    assert out["corrections"] == [{"term": "loans.status", "given": " ACTIVE", "used": "active", "applied": True}]
    assert "matched to the stored value 'active'" in out["warnings"][0] and "'active'" in out["sql"]
    assert out["plan"]["filters"][0]["value"] == "active"
    out = run(client, proj, base | {"filters": [{"term": "loans.status", "op": "in", "value": ["closed", "actve"]}]})
    assert out["answerable"] == "no" and not out["executed"] and out["sql"] == ""
    assert out["clarification"] == "'actve' is not a value of loan status. Did you mean 'active'?"
    assert out["corrections"][0]["suggestions"] == ["active"] and out["corrections"][0]["applied"] is False
    out = run(client, proj, base | {"filters": [{"term": "loans.status", "op": "=", "value": "zzz"}]})
    assert "Known values: 'active', 'closed', 'defaulted'" in out["clarification"]
    # high-cardinality columns are not checked (the value may simply be absent)
    import os
    os.environ["GB_T2S_DISTINCT_LIMIT"] = "2"
    try:
        out = run(client, proj, base | {"filters": [{"term": "loans.status", "op": "=", "value": "zzz"}]})
        assert out["answerable"] == "yes" and out["rows"] == [] and "3+ distinct" in out["steps"][0]["detail"]
    finally:
        del os.environ["GB_T2S_DISTINCT_LIMIT"]


def test_verification_refuses_instead_of_guessing(client, proj):
    measure(client, proj, "Total principal", "SUM(loans.principal)")
    measure(client, proj, "Total balance", "SUM(accounts.balance)")

    def no(plan, *needles):
        out = run(client, proj, plan)
        assert out["answerable"] == "no" and not out["executed"] and out["rows"] == [], out
        for n in needles:
            assert n in (out["reason"] + " " + (out["clarification"] or "")), (n, out["reason"])
        return out

    out = no({"columns": ["customers.shoe_size"], "measures": ["churn_rate"], "entities": ["planets"]},
             "'customers.shoe_size' is not in the semantic layer", "measure 'churn_rate'", "entity 'planets'")
    assert out["missing"] == ["planets", "churn_rate", "customers.shoe_size"]
    no({"columns": ["customers"]}, "is an entity, not an attribute")
    no({"columns": ["total_principal"]}, "is a measure")
    no({"entities": ["customers.segment"]}, "entity 'customers.segment'")
    no({}, "selects nothing")
    no({"entities": ["customers", "loans"]}, "selects nothing")
    no({"columns": ["loans.status"], "group_by": ["loans.status"]}, "group_by needs")
    no({"columns": ["loans.status"], "order_by": [{"ref": "loans.rate"}]}, "order by 'loans.rate' is not part")
    no({"aggregates": [{"func": "sum", "term": "loans.status"}]}, "not numeric")
    for flt, why in (({"term": "loans.rate", "op": "=", "value": "high"}, "is not a number"),
                     ({"term": "loans.rate", "op": "in", "value": 5}, "non-empty list"),
                     ({"term": "loans.rate", "op": "between", "value": [1]}, "[low, high]"),
                     ({"term": "loans.rate", "op": "is null", "value": 1}, "takes no value"),
                     ({"term": "loans.rate", "op": "like", "value": "1%"}, "'like' needs a text"),
                     ({"term": "accounts.opened_on", "op": ">", "value": "last week"}, "ISO date"),
                     ({"term": "customers.vip", "op": "=", "value": "maybe"}, "not true/false"),
                     ({"term": "total_balance", "op": ">", "value": 5}, "add the measure"),
                     ({"term": "total_principal", "op": "like", "value": "5"}, "cannot be used on a measure"),
                     ({"term": "total_principal", "op": ">", "value": "lots"}, "is not a number")):
        no({"measures": ["total_principal"], "filters": [flt]}, why)
    for tr, why in (({"term": "loans.status"}, "not a date attribute"),
                    ({"term": "accounts.opened_on", "start": "2025-01-01", "end": "2024-01-01"}, "start must be before"),
                    ({"term": "accounts.opened_on", "start": "January"}, "must be ISO dates"),
                    ({"term": "accounts.nope"}, "not in the semantic layer")):
        no({"measures": ["total_principal"], "time_range": tr}, why)
    no({"columns": ["loans.status"], "time_range": {"term": "accounts.opened_on", "grain": "month"}}, "time grain needs")
    # no relation between the tables -> not answerable, with what is missing
    out = no({"columns": ["branches.city", "customers.full_name"]}, "no join path between branches and customers")
    assert out["missing"] == ["relation between branches and customers"]
    # a sum must not be multiplied by a one-to-many join (the classic silent error)
    no({"measures": ["total_principal"], "group_by": ["payments.paid_on"]}, "'total_principal' would be double-counted",
       "joining payments repeats each loans row")
    no({"aggregates": [{"func": "sum", "term": "accounts.balance"}], "group_by": ["loans.status"]}, "double-counted")
    ok = run(client, proj, {"measures": ["total_principal"], "group_by": ["customers.segment"]})   # many-to-one is fine
    assert sorted(ok["rows"]) == [["retail", 53000.0], ["sme", 900.0]]
    ok = run(client, proj, {"measures": ["customer_count"], "filters": [{"term": "loans.status", "op": "=", "value": "active"}]})
    assert ok["rows"] == [[2]] and ok["answerable"] == "partial"              # COUNT(DISTINCT) is immune; draft measure
    # two foreign keys to the same table: ask, unless the plan says which
    out = no({"columns": ["transfers.amount", "accounts.iban"]}, "can be related to the rest of the question in 2 ways")
    assert out["join_options"] == [["transfers.from_account_id->accounts"], ["transfers.to_account_id->accounts"]]
    ok = run(client, proj, {"columns": ["transfers.amount", "accounts.iban"], "order_by": [{"ref": "amount"}],
                            "join_hints": ["transfers.to_account_id->accounts"]})
    assert ok["rows"] == [[50.0, "DE2"], [70.0, "DE3"]]
    # a term whose column was later excluded from the mapping is refused
    with gdb.session_scope() as s:
        s.scalar(select(T2STerm).where(T2STerm.key == "customers.segment")).column = "email"
        s.scalar(select(T2STerm).where(T2STerm.key == "branches")).table = "gone"
    no({"columns": ["customers.segment"]}, "no longer mapped")
    no({"entities": ["branches"]}, "no longer in the mapping")
    assert client.post(f"{WS}/bootstrap", json={"project_id": proj}).json()["stale_terms"] == ["branches", "customers.segment"]


def test_row_cap_truncation_dry_run_and_connection(client, proj, monkeypatch):
    plan = {"columns": ["loans.loan_id"], "order_by": [{"ref": "loans.loan_id"}]}
    out = run(client, proj, plan, max_rows=2)
    assert out["truncated"] and out["row_count"] == 2 and out["rows"] == [[100], [101]] and out["sql"].endswith("LIMIT 3")
    assert "only the first 2 rows" in out["warnings"][0]
    out = run(client, proj, plan | {"limit": 2}, max_rows=3)
    assert not out["truncated"] and out["row_count"] == 2 and out["sql"].endswith("LIMIT 2")
    out = run(client, proj, plan | {"limit": 50}, max_rows=3)             # a plan cannot raise the cap
    assert out["truncated"] and out["row_count"] == 3
    monkeypatch.setenv("GB_T2S_MAX_ROWS", "1")
    out = run(client, proj, plan, max_rows=200)
    assert out["row_count"] == 1 and out["truncated"] and "reduced to the configured limit of 1" in out["warnings"][0]
    monkeypatch.delenv("GB_T2S_MAX_ROWS")
    out = run(client, proj, plan, dry_run=True)
    assert out["answerable"] == "yes" and not out["executed"] and out["rows"] == [] and out["sql"].startswith("SELECT")
    assert client.post(f"{WS}/plan", json={"project_id": proj, "plan": plan, "max_rows": 0}).status_code == 422
    assert client.post(f"{WS}/plan", json={"project_id": "nope", "plan": plan}).status_code == 404
    with gdb.session_scope() as s:
        s.get(gdb.MappingProject, proj).connection = "missing-source"
    r = client.post(f"{WS}/plan", json={"project_id": proj, "plan": plan})
    assert r.status_code == 400 and "unknown source" in r.json()["detail"]
    assert client.post(f"{WS}/ask", json={"project_id": proj, "question": "q"}).status_code == 400
    assert client.post(f"{WS}/eval", json={"project_id": proj, "items": [{"question": "q"}]}).status_code == 400


def test_empty_layer_declines(client, bank):
    client.post("/api/workspaces", json={"id": "tq", "name": "tq", "seed": "bfsi"})
    pid = client.post("/api/workspaces/tq/structured/introspect",
                      json={"name": "core", "url": f"sqlite:///{bank}"}).json()["id"]
    out = client.post(f"{WS}/ask", json={"project_id": pid, "question": "how many loans?"}).json()
    assert out["answerable"] == "no" and "run the bootstrap" in out["reason"] and out["steps"] == []


# ── asking with a language model ─────────────────────────────────────────────

def test_ask_plans_with_llm_audits_and_learns_from_feedback(client, proj, fake_llm):
    measure(client, proj, "Total principal", "SUM(loans.principal)")
    prompts = []

    def planner(system, user):
        prompts.append(user)
        q = user.rsplit("QUESTION: ", 1)[1]
        if "weather" in q:
            return {"answerable": "no", "reason": "nothing about weather is modelled", "missing": ["weather"]}
        if "recent" in q:
            return {"clarification": "Recent by opening date or by payment date?"}
        if "margin" in q:
            return {"measures": ["net_margin"], "group_by": ["customers.segment"]}
        if "partly" in q:
            return {"answerable": "partial", "reason": "only principal is modelled, not interest",
                    "missing": ["interest"], "measures": ["total_principal"]}
        return {"measures": ["total_principal"], "group_by": ["customers.segment"],
                "order_by": [{"ref": "customers.segment"}]}

    fake_llm.handlers["Plan"] = planner
    r = client.post(f"{WS}/ask", json={"project_id": proj, "question": "Total principal by customer segment?"},
                    headers={"x-dev-user": "asha"})
    out = r.json()
    assert r.status_code == 200 and out["answerable"] == "yes" and out["rows"] == [["retail", 53000.0], ["sme", 900.0]]
    assert [s["step"] for s in out["steps"]] == ["retrieve", "plan", "verify", "compile", "execute"]
    assert "lexical" in out["steps"][0]["detail"] and out["clarification"] is None
    p0 = prompts[0]
    assert "- total_principal [certified]: Total principal" in p0 and "- customers.segment [string]" in p0
    assert "accounts.customer_id->customers (hasCustomer)" in p0 and "EXAMPLES" not in p0 and "email" not in p0

    out2 = client.post(f"{WS}/ask", json={"project_id": proj, "question": "What was the weather in Pune?"}).json()
    assert (out2["answerable"], out2["missing"], out2["sql"], out2["rows"]) == ("no", ["weather"], "", [])
    assert out2["reason"] == "nothing about weather is modelled"
    out3 = client.post(f"{WS}/ask", json={"project_id": proj, "question": "recent loans"}).json()
    assert out3["answerable"] == "no" and out3["clarification"].startswith("Recent by opening date")
    out4 = client.post(f"{WS}/ask", json={"project_id": proj, "question": "net margin by segment"}).json()
    assert out4["answerable"] == "no" and out4["missing"] == ["net_margin"] and not out4["executed"]   # invented key
    out5 = client.post(f"{WS}/ask", json={"project_id": proj, "question": "partly: principal and interest"}).json()
    assert out5["answerable"] == "partial" and out5["missing"] == ["interest"] and out5["rows"] == [[53900.0]]
    dry = client.post(f"{WS}/ask", json={"project_id": proj, "question": "principal per segment", "dry_run": True}).json()
    assert dry["answerable"] == "yes" and dry["sql"] and not dry["executed"]

    # audit: who, question, SQL, rows, ms — only for statements that reached the database
    with gdb.session_scope() as s:
        ev = list(s.scalars(select(gdb.AuditEvent).where(gdb.AuditEvent.action == "text2sql.execute")
                            .order_by(gdb.AuditEvent.created_at)))
    assert len(ev) == 2 and ev[0].actor == "asha" and ev[0].details["question"].startswith("Total principal")
    assert ev[0].details["sql"] == out["sql"] and ev[0].details["row_count"] == 2 and ev[0].details["ms"] >= 0

    # history + feedback; a confirmed-good run becomes a few-shot example for similar questions
    runs = client.get(f"{WS}/runs", params={"project_id": proj}).json()
    assert len(runs) == 6 and {r["answerable"] for r in runs} == {"yes", "no", "partial"}
    full = client.get(f"{WS}/runs/{out['run_id']}").json()
    assert full["plan"]["measures"] == ["total_principal"] and full["actor"] == "asha" and full["feedback"] == ""
    fb = client.post(f"{WS}/runs/{out['run_id']}/feedback", json={"rating": "up", "note": "matches the report"}).json()
    assert fb["feedback"] == "up" and fb["example"] is True and fb["feedback_by"] == "dev-user"
    assert client.post(f"{WS}/runs/{out2['run_id']}/feedback", json={"rating": "up"}).json()["example"] is False
    assert client.post(f"{WS}/runs/{out5['run_id']}/feedback", json={"rating": "down"}).json()["feedback"] == "down"
    assert [r["id"] for r in client.get(f"{WS}/runs", params={"feedback": "up", "limit": 1}).json()] == [out2["run_id"]]
    assert client.post(f"{WS}/runs/nope/feedback", json={"rating": "up"}).status_code == 404
    assert client.post(f"{WS}/runs/{out['run_id']}/feedback", json={"rating": "meh"}).status_code == 422
    assert client.get(f"{WS}/runs/nope").status_code == 404
    client.post(f"{WS}/ask", json={"project_id": proj, "question": "principal by customer segment"})
    assert "EXAMPLES (confirmed by users):\nQ: Total principal by customer segment?\nPLAN: {" in prompts[-1]
    assert '"measures":["total_principal"]' in prompts[-1]
    client.post(f"{WS}/ask", json={"project_id": proj, "question": "weather in Pune"})
    assert "EXAMPLES" not in prompts[-1]                                   # unrelated question: no example
    client.post(f"{WS}/runs/{out['run_id']}/feedback", json={"rating": ""})
    client.post(f"{WS}/ask", json={"project_id": proj, "question": "principal by customer segment"})
    assert "EXAMPLES" not in prompts[-1]


def test_ask_without_llm_declines(client, proj, fake_llm):
    out = client.post(f"{WS}/ask", json={"project_id": proj, "question": "How many loans?"}).json()
    assert out["answerable"] == "no" and "/text2sql/plan" in out["reason"] and out["steps"][-1]["ok"] is False


def test_repair_round_then_decline(client, proj, bank, fake_llm):
    con = sqlite3.connect(bank)
    con.execute("alter table loans rename column rate to interest_rate")       # the mapping is now out of date
    con.execute("alter table customers rename column segment to seg")
    con.commit()
    con.close()
    seen = []

    def planner(system, user):
        seen.append(user)
        if "YOUR PREVIOUS PLAN" in user and "stubborn" not in user:
            return {"columns": ["loans.loan_id"], "filters": [{"term": "loans.loan_id", "op": "<", "value": 102}]}
        return {"columns": ["loans.loan_id", "loans.rate"]}

    fake_llm.handlers["Plan"] = planner
    out = client.post(f"{WS}/ask", json={"project_id": proj, "question": "loan rates"}).json()
    assert out["answerable"] == "yes" and out["rows"] == [[100], [101]] and out["error"] == ""
    assert [(s["step"], s["ok"]) for s in out["steps"] if s["step"] in ("plan", "repair", "execute")] == [
        ("plan", True), ("execute", False), ("repair", True), ("execute", True)]
    assert "no such column" in seen[1] and '"columns":["loans.loan_id","loans.rate"]' in seen[1]
    assert "corrected once" in out["warnings"][0]
    out = client.post(f"{WS}/ask", json={"project_id": proj, "question": "stubborn loan rates"}).json()
    assert out["answerable"] == "no" and "rejected the query twice" in out["reason"] and "no such column" in out["error"]
    assert out["rows"] == [] and len(seen) == 4
    # a posted plan gets no repair round
    r = run(client, proj, {"columns": ["loans.rate"]})
    assert r["answerable"] == "no" and "rejected the query: " in r["reason"]
    r = run(client, proj, {"columns": ["customers.full_name"],
                           "filters": [{"term": "customers.segment", "op": "=", "value": "retail"}]})
    assert r["answerable"] == "no" and (r["steps"][0]["step"], r["steps"][0]["ok"]) == ("values", False)
    with gdb.session_scope() as s:
        ev = list(s.scalars(select(gdb.AuditEvent).where(gdb.AuditEvent.action == "text2sql.execute")))
    assert [e.details["ok"] for e in ev] == [True, False, False, False]


def test_retrieval_with_embeddings_and_candidate_cap(client, proj, monkeypatch):
    def embedder(texts):
        return [[1.0, 0.0] if "principal" in t.lower() else [0.0, 1.0] for t in texts]

    prompts = []
    llm = FakeLLM({"Plan": lambda system, user: (prompts.append(user), {"aggregates": [
        {"func": "sum", "term": "loans.principal"}]})[1]}, embedder=embedder)
    set_llm(llm)
    monkeypatch.setenv("GB_T2S_CANDIDATES", "3")
    out = client.post(f"{WS}/ask", json={"project_id": proj, "question": "sum of the principal"}).json()
    assert out["rows"] == [[53900.0]] and "lexical+embeddings" in out["steps"][0]["detail"]
    attrs = prompts[0].split("ATTRIBUTES:\n")[1].split("\n\n")[0].splitlines()
    assert attrs[0].startswith("- loans.principal") and len(attrs) <= 3
    assert "- loans: loan" in prompts[0].split("ENTITIES:\n")[1].split("\n\n")[0]      # entity of a chosen attribute
    with gdb.session_scope() as s:
        assert s.scalar(select(T2STerm).where(T2STerm.key == "loans.principal")).embedding == [1.0, 0.0]
    client.post(f"{WS}/runs/{out['run_id']}/feedback", json={"rating": "up"})
    client.post(f"{WS}/ask", json={"project_id": proj, "question": "principal overall"})
    assert "EXAMPLES" in prompts[-1]


def test_llm_bootstrap_proposes_drafts_only(client, proj, fake_llm):
    fake_llm.handlers["SemanticProposals"] = lambda system, user: {
        "synonyms": [{"key": "customers.segment", "synonyms": ["tier", "band"]}, {"key": "nope", "synonyms": ["x"]}],
        "measures": [{"name": "Average rate", "expression": "AVG(loans.rate)", "description": "mean interest rate"},
                     {"name": "Leak", "expression": "SUM(customers.email)"},
                     {"name": "Open exposure", "expression": "SUM(loans.principal)", "filters": ["loans.status = 'active'"]}]}
    res = client.post(f"{WS}/bootstrap", json={"project_id": proj, "llm": True}).json()["llm"]
    assert (res["synonyms_added"], res["measures_drafted"], res["error"]) == (2, 2, "")
    assert res["rejected"][0]["name"] == "Leak" and "not mapped" in res["rejected"][0]["reason"]
    sem = client.get(f"{WS}/semantic", params={"project_id": proj}).json()
    ms = {m["key"]: m for m in sem["measures"]}
    assert ms["average_rate"]["status"] == "draft" and ms["average_rate"]["source"] == "llm"       # never certified
    assert all(m["status"] == "draft" for m in sem["measures"])
    assert {"tier", "band"} <= set(next(t for t in sem["terms"] if t["key"] == "customers.segment")["synonyms"])
    assert "TERMS" in fake_llm.calls[-1][1] and "email" not in fake_llm.calls[-1][1]
    del fake_llm.handlers["SemanticProposals"]
    res = client.post(f"{WS}/bootstrap", json={"project_id": proj, "llm": True}).json()
    assert "no handler" in res["llm"]["error"] and res["terms_created"] == 0


# ── evaluation ───────────────────────────────────────────────────────────────

def test_eval_scores_by_execution(client, proj, fake_llm):
    measure(client, proj, "Total principal", "SUM(loans.principal)")

    def planner(system, user):
        q = user.rsplit("QUESTION: ", 1)[1]
        if "segment" in q:
            return {"measures": ["total_principal"], "group_by": ["customers.segment"]}
        if "active" in q:                                  # forgets the filter: answered, but wrong
            return {"measures": ["total_principal"]}
        if "ibans" in q:
            return {"columns": ["accounts.iban", "accounts.balance"]}
        if "guess" in q:
            return {"columns": ["branches.city"]}
        return {"answerable": "no", "reason": "not modelled", "missing": ["x"]}

    fake_llm.handlers["Plan"] = planner
    items = [
        {"question": "principal by segment",
         "expected_sql": "select sum(l.principal) s, c.segment from loans l join accounts a on a.account_id = l.account_id "
                         "join customers c on c.customer_id = a.customer_id group by c.segment order by 1"},
        {"question": "ibans with balances", "expected_rows": [[10, "DE4"], ["DE1", 1200.5], [99.0, "DE2"], ["DE3", 500]]},
        {"question": "principal of active loans", "expected_sql": "select sum(principal) from loans where status = 'active'"},
        {"question": "average shoe size", "expected_sql": "select count(*) from customers"},
        {"question": "what is the weather"},
        {"question": "guess something"},
        {"question": "bad reference", "expected_sql": "delete from loans"},
        {"question": "bad reference 2", "expected_sql": "select * from sqlite_master"},
    ]
    r = client.post(f"{WS}/eval", json={"project_id": proj, "items": items})
    assert r.status_code == 200, r.text
    res = r.json()
    assert [i["status"] for i in res["items"]] == ["correct", "correct", "wrong", "declined", "declined_correctly",
                                                   "wrong", "invalid", "invalid"]
    assert (res["total"], res["scored"], res["invalid"], res["answered"]) == (8, 6, 2, 4)
    assert (res["correct"], res["silent_errors"], res["declined"], res["declined_correctly"]) == (2, 2, 1, 1)
    assert (res["accuracy"], res["coverage"], res["silent_error_rate"], res["precision"]) == (0.5, 0.6667, 0.3333, 0.5)
    assert "rows differ" in res["items"][2]["detail"] and "should have been declined" in res["items"][5]["detail"]
    assert "only a single SELECT" in res["items"][6]["detail"] and "not part of the mapping" in res["items"][7]["detail"]
    assert res["items"][0]["sql"].startswith("SELECT") and res["items"][0]["run_id"]
    # evaluation runs are kept in the history but never become examples
    runs = client.get(f"{WS}/runs", params={"project_id": proj}).json()
    assert {x["origin"] for x in runs} == {"eval"}
    rid = res["items"][0]["run_id"]
    assert client.post(f"{WS}/runs/{rid}/feedback", json={"rating": "up"}).json()["example"] is False
    assert client.post(f"{WS}/eval", json={"project_id": proj, "items": []}).status_code == 422
    with gdb.session_scope() as s:
        assert s.scalar(select(gdb.AuditEvent).where(gdb.AuditEvent.action == "text2sql.eval")).details["silent_errors"] == 2
