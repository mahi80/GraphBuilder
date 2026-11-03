import os

os.environ.update({
    "GB_ENV": "test",
    "GB_DATABASE_URL": "sqlite://",
    "GB_GRAPH_BACKEND": "memory",
    "GB_LLM_PROVIDER": "fake",
    "GB_INLINE_WORKER": "false",
    "GB_AUTH_MODE": "none",
})

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from graphbuilder import db  # noqa: E402
from graphbuilder.graph import get_graph_store  # noqa: E402
from graphbuilder.llm import FakeLLM, set_llm  # noqa: E402

DOC1 = """HDFC Bank Ltd is a private sector bank headquartered in Mumbai. HDFC Bank is regulated by the Reserve Bank of India (RBI).

HDFC Bank offers the Regalia Credit Card, a premium card product. Contact care@hdfcbank.example or PAN ABCPE1234F for queries.

The RBI issued the Master Direction on Credit Cards on 2022-04-21. This direction applies to HDFC Bank."""

DOC2 = """HDFC Bank Limited reported strong growth. Aditya Puri served as director of HDFC Bank Limited."""


def fake_extract(system: str, user: str) -> dict:
    text = user.split('TEXT:\n"""', 1)[1]
    ents, rels = [], []
    if "Reserve Bank of India" in text:
        ents += [
            {"ref": "e1", "class_name": "FinancialInstitution", "name": "HDFC Bank Ltd", "aliases": ["HDFC Bank"],
             "properties": {"headquarters": "Mumbai"}, "evidence": "HDFC Bank Ltd is a private sector bank",
             "confidence": 0.95},
            {"ref": "e2", "class_name": "Regulator", "name": "Reserve Bank of India", "aliases": ["RBI"],
             "properties": {}, "evidence": "Reserve Bank of India (RBI)", "confidence": 0.97},
        ]
        rels.append({"source_ref": "e1", "relation": "regulatedBy", "target_ref": "e2",
                     "evidence": "HDFC Bank is regulated by the Reserve Bank of India", "confidence": 0.93})
    if "Regalia" in text:
        ents += [
            {"ref": "e3", "class_name": "FinancialProduct", "name": "Regalia Credit Card",
             "properties": {"productType": "credit card"}, "evidence": "Regalia Credit Card, a premium card",
             "confidence": 0.9},
            {"ref": "e1", "class_name": "FinancialInstitution", "name": "HDFC Bank", "properties": {},
             "evidence": "HDFC Bank offers the Regalia", "confidence": 0.9},
        ]
        rels.append({"source_ref": "e1", "relation": "offers", "target_ref": "e3",
                     "evidence": "HDFC Bank offers the Regalia Credit Card", "confidence": 0.92})
    if "Master Direction" in text:
        ents += [
            {"ref": "e4", "class_name": "Regulation", "name": "Master Direction on Credit Cards",
             "properties": {"issueDate": "2022-04-21"}, "evidence": "Master Direction on Credit Cards on 2022-04-21",
             "confidence": 0.9},
            {"ref": "e5", "class_name": "Regulator", "name": "RBI", "properties": {},
             "evidence": "The RBI issued", "confidence": 0.9},
            {"ref": "e6", "class_name": "Organization", "name": "HDFC Bank", "properties": {},
             "evidence": "applies to HDFC Bank", "confidence": 0.85},
        ]
        rels += [
            {"source_ref": "e4", "relation": "issuedBy", "target_ref": "e5",
             "evidence": "The RBI issued the Master Direction", "confidence": 0.9},
            {"source_ref": "e4", "relation": "appliesTo", "target_ref": "e6",
             "evidence": "This direction applies to HDFC Bank", "confidence": 0.88},
            # hallucinated: evidence not in text, and invalid domain/range
            {"source_ref": "e5", "relation": "offers", "target_ref": "e4",
             "evidence": "RBI sells regulations", "confidence": 0.7},
        ]
    if "Aditya Puri" in text:
        ents += [
            {"ref": "p1", "class_name": "Person", "name": "Aditya Puri", "properties": {"role": "director"},
             "evidence": "Aditya Puri served as director", "confidence": 0.9},
            {"ref": "o1", "class_name": "FinancialInstitution", "name": "HDFC Bank Limited", "properties": {},
             "evidence": "HDFC Bank Limited reported strong growth", "confidence": 0.9},
            {"ref": "x1", "class_name": "Organization", "name": "Growth Partners", "properties": {},
             "evidence": "made up quote that is not present", "confidence": 0.8},
        ]
        rels.append({"source_ref": "p1", "relation": "directorOf", "target_ref": "o1",
                     "evidence": "Aditya Puri served as director of HDFC Bank Limited", "confidence": 0.9})
    return {"entities": ents, "relations": rels}


def fake_text(system: str, user: str) -> str:
    facts = [line.split("]")[0].strip("[") for line in user.splitlines() if line.startswith("[F")]
    return "Answer based on " + ", ".join(f"[{f}]" for f in facts[:3])


def fake_plan(system: str, user: str) -> dict:
    return {"start_class": "Organization", "start_names": ["HDFC Bank"],
            "hops": [{"relation": "regulatedBy", "direction": "out"}], "limit": 10}


def fake_schema(system: str, user: str) -> dict:
    return {
        "classes": [
            {"name": "CreditCard", "parent": "FinancialProduct", "description": "Card product",
             "properties": [{"name": "annualFee", "datatype": "float"}]},
            {"name": "Broken", "parent": "DoesNotExist"},
        ],
        "relations": [
            {"name": "rewardsPartner", "domain": "CreditCard", "range": "Organization", "view": "entity"},
            {"name": "badRel", "domain": "Nope", "range": "Organization"},
        ],
        "rationale": "cards are central",
    }


@pytest.fixture
def fake_llm():
    llm = FakeLLM({"ExtractionResult": fake_extract, "text": fake_text, "QueryPlanDraft": fake_plan,
                   "SchemaProposal": fake_schema})
    set_llm(llm)
    yield llm
    set_llm(None)


@pytest.fixture
def client(fake_llm):
    db.init_engine("sqlite://")
    store = get_graph_store()
    from graphbuilder.main import app

    with TestClient(app) as c:
        db.init_engine("sqlite://")  # fresh DB per test (lifespan re-inits with settings URL)
        yield c
    for ws in list(getattr(store, "_nodes", {})):
        store.clear(ws)


# ── Azurite (Azure Storage emulator) for blob tests ─────────────────────────
import shutil  # noqa: E402
import socket  # noqa: E402
import subprocess  # noqa: E402
import time  # noqa: E402

from graphbuilder.config import get_settings  # noqa: E402

# Azurite's published development account (public, documented emulator key; not a secret)
DEV_KEY = "Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw=="


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def unreachable_blob_conn() -> str:
    """A storage connection string pointing at a port nobody listens on."""
    return (f"DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;AccountKey={DEV_KEY};"
            f"BlobEndpoint=http://127.0.0.1:{free_port()}/devstoreaccount1;")


@pytest.fixture(scope="module")
def azurite():
    conn = os.environ.get("AZURITE_CONNECTION_STRING")
    if conn:
        yield conn
        return
    exe = os.environ.get("AZURITE_BIN") or shutil.which("azurite-blob")
    if not exe:
        pytest.skip("Azurite not available (set AZURITE_CONNECTION_STRING or install azurite)")
    port = free_port()
    proc = subprocess.Popen([exe, "--blobHost", "127.0.0.1", "--blobPort", str(port), "--inMemoryPersistence",
                             "--skipApiVersionCheck", "--silent"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.1)
    yield (f"DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;AccountKey={DEV_KEY};"
           f"BlobEndpoint=http://127.0.0.1:{port}/devstoreaccount1;")
    proc.terminate()
    try:
        proc.wait(5)
    except subprocess.TimeoutExpired:
        proc.kill()


@pytest.fixture
def blob_env(azurite, monkeypatch):
    monkeypatch.setenv("GB_BLOB_CONNECTION_STRING", azurite)
    monkeypatch.setenv("GB_BLOB_CONTAINER", "test-exports")
    get_settings.cache_clear()
    yield azurite
    get_settings.cache_clear()


