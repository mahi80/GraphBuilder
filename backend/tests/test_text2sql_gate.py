"""Text-to-SQL: the safety gate, read-only execution and small pure helpers (no API)."""

import sqlite3

import pytest

from graphbuilder.structured import text2sql as t2s

TABLES = ["customers", "core.loans"]


@pytest.mark.parametrize(("sql", "why"), [
    ("delete from customers", "only a single SELECT"),
    ("update customers set segment = 'x'", "only a single SELECT"),
    ("insert into customers values (1)", "only a single SELECT"),
    ("drop table customers", "only a single SELECT"),
    ("create table x as select * from customers", "only a single SELECT"),
    ("select 1 from customers; drop table customers", "exactly one statement"),
    ("select * from customers; select * from customers", "exactly one statement"),
    ("", "empty statement"),
    ("select * from secrets", "table secrets is not part of the mapping"),
    ("select * from other.customers", "other.customers is not part of the mapping"),
    ("select * from loans", "table loans is not part of the mapping"),          # mapped only as core.loans
    ("select * from customers where customer_id in (select id from pg_catalog.pg_user)", "not part of the mapping"),
    ("select pg_sleep(10) from customers", "pg_sleep() is not allowed"),
    ("select load_file('/etc/passwd') from customers", "load_file() is not allowed"),
    ("select dblink('host=x', 'select 1') from customers", "dblink() is not allowed"),
    ("select pg_read_file('/etc/passwd') from customers", "pg_read_file() is not allowed"),
    ("select my_udf(segment) from customers", "my_udf() is not on the allowed list"),
    ("select utl_http.request('http://x') from customers", "schema-qualified function"),
    ("select * from generate_series(1, 1000000)", "table functions are not allowed"),
    ("select * from read_csv('/etc/passwd')", "not allowed"),
    ("select segment into backup from customers", "INTO is not allowed"),
    ("select * from customers for update", "LOCK is not allowed"),
    ("select 1 from customers union select 2 from customers", "only a single SELECT"),
    ("copy customers to '/tmp/x'", "only a single SELECT"),
    ("vacuum", "only a single SELECT"),
    ("select * from customers where", "could not be parsed"),
])
def test_gate_refuses(sql, why):
    with pytest.raises(t2s.UnsafeSQL, match=why.replace("(", r"\(").replace(")", r"\)")):
        t2s.safety_gate(sql, "postgres", TABLES, 100)


def test_gate_allows_select_and_caps_limit(monkeypatch):
    assert t2s.safety_gate("select * from customers -- hi", "postgres", TABLES, 100) == "SELECT * FROM customers LIMIT 100"
    assert t2s.safety_gate("select * from customers limit 5", "postgres", TABLES, 100).endswith("LIMIT 5")
    assert t2s.safety_gate("select * from customers limit 5000", "postgres", TABLES, 100).endswith("LIMIT 100")
    assert t2s.safety_gate("select * from Core.Loans limit all", "postgres", TABLES, 7).endswith("LIMIT 7")
    assert "TOP 100" in t2s.safety_gate("select top 500 * from customers", "tsql", TABLES, 100)
    assert "FETCH FIRST 9 ROWS ONLY" in t2s.safety_gate("select * from customers fetch first 50 rows only", "oracle",
                                                        TABLES, 9)
    # CTEs and sub-queries are fine as long as every real table is mapped
    ok = t2s.safety_gate("with c as (select segment from customers) select count(*) from c", "postgres", TABLES, 10)
    assert ok.startswith("WITH c AS")
    with pytest.raises(t2s.UnsafeSQL, match="not part of the mapping"):
        t2s.safety_gate("with c as (select * from secrets) select * from c", "postgres", TABLES, 10)
    with pytest.raises(t2s.UnsafeSQL, match="not on the allowed list"):
        t2s.safety_gate("select fancy(1) from customers", "", TABLES, 10)
    monkeypatch.setenv("GB_T2S_ALLOWED_FUNCTIONS", "fancy, other")
    assert "fancy(1)" in t2s.safety_gate("select fancy(1) from customers", "", TABLES, 10).lower()


@pytest.fixture
def db(tmp_path):
    p = tmp_path / "t.db"
    c = sqlite3.connect(p)
    c.executescript("create table t(a integer, b text, c numeric, d blob, e real);"
                    "insert into t values (1,'x',1.5,x'0102',1e999), (2,'y%:z',2,null,2.5), (3,null,3,null,null);")
    c.commit()
    c.close()
    return f"sqlite:///{p}"


def test_run_sql_is_read_only_truncates_and_times_out(db):
    res = t2s.run_sql(db, "sqlite", "SELECT a, b, d, e FROM t ORDER BY a", 2)
    assert res.columns == ["a", "b", "d", "e"] and res.truncated and len(res.rows) == 2
    assert res.rows[0] == [1, "x", "<2 bytes>", None]            # bytes and non-finite floats are made JSON-safe
    # '%' and ':' inside literals are not treated as parameters
    assert t2s.run_sql(db, "sqlite", "SELECT a FROM t WHERE b LIKE 'y%:z'", 5).rows == [[2]]
    # even if a write slipped past the gate, the session is read-only
    with pytest.raises(t2s.SqlExecError, match="readonly|read-only|read only"):
        t2s.run_sql(db, "sqlite", "INSERT INTO t(a) VALUES (9)", 5)
    assert t2s.run_sql(db, "sqlite", "SELECT count(*) FROM t", 5).rows == [[3]]
    with pytest.raises(t2s.SqlExecError, match="no such table"):
        t2s.run_sql(db, "sqlite", "SELECT * FROM nope", 5)
    endless = "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT count(*) FROM c"
    with pytest.raises(t2s.SqlExecError, match="interrupt"):
        t2s.run_sql(db, "sqlite", endless, 5, seconds=1)


def test_session_guards_and_dialects():
    assert t2s.session_guards("postgres", 30) == ["SET TRANSACTION READ ONLY", "SET LOCAL statement_timeout = 30000"]
    assert "MAX_EXECUTION_TIME = 5000" in t2s.session_guards("mysql", 5)[1]
    assert t2s.session_guards("snowflake", 9) == ["ALTER SESSION SET STATEMENT_TIMEOUT_IN_SECONDS = 9"]
    assert t2s.session_guards("databricks", 9) and t2s.session_guards("duckdb", 9)
    assert t2s.session_guards("sqlite", 9) == ["PRAGMA query_only = ON"] and t2s.session_guards("tsql", 9) == []
    assert t2s.dialect_of("postgresql+psycopg://u@h/db") == "postgres"
    assert t2s.dialect_of("mssql+pyodbc://h/db") == "tsql" and t2s.dialect_of("snowflake://a/b") == "snowflake"
    assert t2s.dialect_of("weird://x") == "" and t2s.dialect_of("core") == ""


def test_helpers(monkeypatch):
    import datetime as dt
    from decimal import Decimal

    assert t2s.tokens("How many Loans per customerSegment?") == {"loan", "customer", "segment"}
    assert t2s.tokens("companies and addresses") == {"company", "addresse"}
    assert t2s.slug("Total Principal (active)") == "total_principal_active"
    assert t2s._json_value(Decimal("3")) == 3 and t2s._json_value(Decimal("1.50")) == 1.5
    assert t2s._json_value(dt.date(2024, 1, 2)) == "2024-01-02" and t2s._json_value({1}) == "{1}"
    assert t2s._cos([1, 0], [1, 0]) == 1 and t2s._cos([0, 0], [1, 0]) == 0
    assert t2s.same_rows([[1, "a"], [2.0, "b"]], [["b", 2], ["a", Decimal("1.0")]])
    assert not t2s.same_rows([[1, "a"]], [[1, "a"], [1, "a"]]) and t2s.same_rows([[None, True]], [[1, None]])
    assert t2s.coerce("5", "integer") == 5 and t2s.coerce(2.5, "float") == 2.5 and t2s.coerce("yes", "boolean") is True
    assert t2s.coerce(False, "boolean") is False and t2s.coerce(7, "string") == "7"
    for bad, typ in ((True, "integer"), ("x", "float"), ("nan", "float"), ("maybe", "boolean"), ("soon", "date"),
                     (5, "date"), (True, "string"), (None, "string"), ([1], "integer")):
        with pytest.raises(ValueError):
            t2s.coerce(bad, typ)
    monkeypatch.setenv("GB_T2S_MAX_ROWS", "nonsense")
    assert t2s.hard_max_rows() == 5000
    monkeypatch.setenv("GB_T2S_MAX_ROWS", "0")
    assert t2s.hard_max_rows() == 1

    class Broken:
        def embed(self, texts):
            raise RuntimeError("down")

    assert t2s._embed(Broken(), ["a"]) is None and t2s._embed(None, ["a"]) is None
