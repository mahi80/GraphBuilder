"""DITA ingestion: maps, nested topics, keyref, conref, steps, tables, glossary, folders, zip, XXE safety."""

import io
import zipfile
from pathlib import Path

from graphbuilder import jobs
from graphbuilder.config import get_settings
from graphbuilder.pipeline.dita import is_dita_file, parse_map, parse_topic_file, plan_folder

D = Path(__file__).parent / "fixtures" / "dita"


def test_map_resolves_structure_keys_and_conrefs():
    doc, seen = parse_map(D / "tc_admin.ditamap")
    assert doc.title == "Teamcenter Administration" and doc.topics == 5 and doc.unresolved == []
    heads = [p.text.splitlines()[0] for p in doc.pages]
    assert heads[1] == "[Teamcenter Administration > Workflows > Creating a workflow template]  (task)"
    assert heads[3].startswith("[Teamcenter Administration > Glossary > Bill of materials (BOM)]")
    text = "\n".join(p.text for p in doc.pages)
    assert "passes through in Teamcenter." in text                      # keyref -> keyword text
    assert "requires a Teamcenter administrator license" in text        # conref into shared.dita
    assert "Step 2: Choose File > New Root Template." in text           # numbered task steps
    assert "EPM-set-status | Action handler | Applies a release status" in text   # table rows
    assert "TODO: screenshot" not in text and "external.html" not in text         # draft comments / external skipped
    assert doc.glossary[1] == ("Item revision", "A version of an item that records changes to its datasets and properties.")
    assert doc.metadata == {"prodname": ["Teamcenter"], "version": ["2412"], "audience": ["administrator"]}


def test_plan_folder_groups_topics_under_maps():
    maps, standalone = plan_folder(D)
    assert [m.name for m in maps] == ["tc_admin.ditamap"]          # glossary.ditamap is a sub-map, not a document
    assert [t.name for t in standalone] == ["standalone.dita"]


def test_single_topic_and_detection():
    doc = parse_topic_file(D / "standalone.dita")
    assert doc.title == "Linking Polarion requirements" and "(concept)" in doc.pages[0].text
    assert is_dita_file("x.dita") and not is_dita_file("x.xml", b"<root/>")
    assert is_dita_file("x.xml", b'<?xml version="1.0"?><!DOCTYPE task PUBLIC "x" "task.dtd"><task id="t"/>')


def test_xxe_is_blocked(tmp_path):
    evil = tmp_path / "evil.dita"
    evil.write_text('<?xml version="1.0"?><!DOCTYPE topic [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
                    '<topic id="t"><title>t</title><body><p>&x;</p></body></topic>')
    try:
        doc = parse_topic_file(evil)
        assert "root:" not in "".join(p.text for p in doc.pages)
    except ValueError as e:
        assert "cannot parse" in str(e)


def _zip_fixture() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for f in D.rglob("*"):
            if f.is_file():
                z.write(f, f"tc-docs/{f.relative_to(D)}")
    return buf.getvalue()


def test_zip_upload_ingests_map_as_one_document(client, tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "inbox_dir", str(tmp_path))
    client.post("/api/workspaces", json={"id": "plm", "name": "PLM", "seed": "bfsi"})
    r = client.post("/api/workspaces/plm/documents", files={"file": ("tc-docs.zip", _zip_fixture(), "application/zip")},
                    data={"extract": "false"}).json()
    assert r["zip"] and r["files"] == 10
    jobs.drain()
    res = client.get(f"/api/workspaces/plm/jobs/{r['job_id']}").json()["result"]
    assert res["maps"] == 1 and res["topics"] == 6 and res["glossary_terms"] == 2 and res["failed"] == 0
    docs = {d["filename"] for d in client.get("/api/workspaces/plm/documents").json()}
    assert "tc-docs/tc_admin.ditamap — Teamcenter Administration" in docs
    assert "tc-docs/standalone.dita — Linking Polarion requirements" in docs and "tc-docs/notes.txt" in docs
    assert len(docs) == 3                                           # topics referenced by the map aren't duplicated


def test_zip_slip_rejected(client, tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "inbox_dir", str(tmp_path))
    client.post("/api/workspaces", json={"id": "zs", "name": "ZS"})
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("../../evil.txt", "x")
    r = client.post("/api/workspaces/zs/documents", files={"file": ("e.zip", buf.getvalue(), "application/zip")})
    assert r.status_code == 422
