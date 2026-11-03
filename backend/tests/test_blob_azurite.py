"""Blob exports against Azurite (the Azure Storage emulator): OKF bundle upload through the API, index profile
upload from the CLI, and clear errors when storage is unreachable or not configured.

Runs when Azurite is available: AZURITE_CONNECTION_STRING (CI service container) or an `azurite-blob` binary on PATH
or in AZURITE_BIN (npm i azurite). Skipped otherwise."""

import io
import zipfile

import pytest

from graphbuilder.config import get_settings


def test_upload_download_roundtrip(blob_env):
    from graphbuilder import blobstore

    out = blobstore.upload("a/b.txt", b"hello", "text/plain")
    assert out["bytes"] == 5 and out["container"] == "test-exports" and out["url"].endswith("/a/b.txt")
    assert blobstore.download("a/b.txt") == b"hello"
    assert blobstore.upload("a/b.txt", b"again")["bytes"] == 5            # overwrite is allowed


def test_okf_bundle_export_to_blob(blob_env, client):
    from graphbuilder import blobstore

    client.post("/api/workspaces", json={"id": "bx", "name": "Blob"})
    r = client.post("/api/workspaces/bx/export/okf/blob")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["blob"].startswith("okf/bx/bx-okf-") and body["blob"].endswith(".zip") and body["files"] >= 1
    z = zipfile.ZipFile(io.BytesIO(blobstore.download(body["blob"])))
    assert any(n.endswith(".md") for n in z.namelist())


def test_profile_upload_from_cli(blob_env, tmp_path, monkeypatch, capsys):
    import json

    from graphbuilder import blobstore, cli
    from graphbuilder.rag import service
    from graphbuilder.rag.sources import SourcesFile

    f = tmp_path / "x.jsonl"
    f.write_text("\n".join(json.dumps({"chunk_id": f"c{i}", "content": "ISO 26262 text", "title": "T"})
                           for i in range(5)))
    cfg = SourcesFile(fields={"id": "chunk_id", "text": "content", "title": "title"}, indexes=[
        {"jsonl": str(f), "name": "x-1", "product": "X", "version": "1", "workspace": "x"}])
    monkeypatch.setattr(service, "sources", lambda: cfg)
    monkeypatch.setattr(cli, "sources", lambda: cfg, raising=False)
    with pytest.raises(SystemExit) as ex:
        cli.main(["rag", "profile", "--all", "--blob", "--sample", "10"])
    assert ex.value.code == 0
    err = capsys.readouterr().err
    assert "uploaded" in err and "profiles/profile-all-" in err
    name = err.split("/test-exports/", 1)[1].split()[0]
    assert b"x-1" in blobstore.download(name)


def test_unreachable_storage_gives_clear_error(monkeypatch, client, unreachable_blob_conn):
    from graphbuilder import blobstore

    monkeypatch.setenv("GB_BLOB_CONNECTION_STRING", unreachable_blob_conn)
    monkeypatch.setenv("GB_BLOB_RETRIES", "1")
    get_settings.cache_clear()
    try:
        with pytest.raises(blobstore.BlobError, match="unavailable after retries"):
            blobstore.upload("x.txt", b"x")
        client.post("/api/workspaces", json={"id": "by", "name": "B"})
        r = client.post("/api/workspaces/by/export/okf/blob")
        assert r.status_code == 503 and "unavailable" in r.json()["detail"]
    finally:
        get_settings.cache_clear()


def test_not_configured(client, monkeypatch):
    monkeypatch.delenv("GB_BLOB_CONNECTION_STRING", raising=False)
    monkeypatch.delenv("GB_BLOB_ACCOUNT_URL", raising=False)
    get_settings.cache_clear()
    client.post("/api/workspaces", json={"id": "bz", "name": "B"})
    r = client.post("/api/workspaces/bz/export/okf/blob")
    assert r.status_code == 503 and "not configured" in r.json()["detail"]
