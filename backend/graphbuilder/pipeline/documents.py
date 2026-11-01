"""Document ingestion shared by the API, the CLI and background jobs."""

from __future__ import annotations

import hashlib
import mimetypes
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import Chunk, Document, audit
from .dita import is_dita_file, parse_map, parse_topic_file, plan_folder
from .ingest import UnsupportedDocument, chunk_pages, parse_document, redact_pii

SUPPORTED_EXT = {".pdf", ".txt", ".md", ".markdown", ".html", ".htm", ".csv", ".json",
                 ".dita", ".ditamap", ".bookmap", ".xml"}
MAX_ZIP_FILES = 20000
MAX_ZIP_BYTES = 2 * 1024**3


class IngestError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def ingest_bytes(
    s: Session, ws: str, filename: str, data: bytes, actor: str, *, content_type: str = "",
    extract: bool = True, auto_approve_threshold: float | None = None,
) -> dict[str, Any]:
    """Parse, redact, chunk and store a document; optionally queue extraction.

    Documents stored without extraction get status "ingested" (bulk flows extract them later)."""

    st = get_settings()
    if len(data) > st.max_upload_mb * 1024 * 1024:
        raise IngestError(f"file exceeds {st.max_upload_mb} MB", 413)
    sha = hashlib.sha256(data).hexdigest()
    dup = s.scalars(select(Document).where(Document.workspace_id == ws, Document.sha256 == sha)).first()
    if dup:
        return {"document_id": dup.id, "duplicate": True, "job_id": None, "filename": filename}
    try:
        if is_dita_file(filename, data[:2000]):
            pages = _dita_single(filename, data)
        else:
            pages = parse_document(filename, data)
    except UnsupportedDocument as e:
        raise IngestError(str(e), 415) from e
    except Exception as e:  # corrupt PDFs etc.
        raise IngestError(f"could not read {filename}: {e}", 422) from e
    return ingest_pages(s, ws, filename, pages, sha, actor, content_type=content_type, extract=extract,
                        auto_approve_threshold=auto_approve_threshold)


def ingest_pages(
    s: Session, ws: str, filename: str, pages: list, sha: str, actor: str, *, content_type: str = "",
    extract: bool = True, auto_approve_threshold: float | None = None, meta: dict | None = None,
) -> dict[str, Any]:
    """Redact, chunk and store already-parsed pages (used for files and for whole DITA maps)."""
    from ..jobs import enqueue

    st = get_settings()
    dup = s.scalars(select(Document).where(Document.workspace_id == ws, Document.sha256 == sha)).first()
    if dup:
        return {"document_id": dup.id, "duplicate": True, "job_id": None, "filename": filename}
    redactions: dict[str, int] = {}
    if st.redact_pii:
        for pg in pages:
            pg.text, counts = redact_pii(pg.text)
            for k, v in counts.items():
                redactions[k] = redactions.get(k, 0) + v
    specs = chunk_pages(pages, st.chunk_size, st.chunk_overlap)
    if not specs:
        raise IngestError(f"{filename} contains no text", 422)
    doc = Document(
        workspace_id=ws, filename=filename[:500],
        content_type=content_type or mimetypes.guess_type(filename)[0] or "", sha256=sha,
        n_chunks=len(specs), created_by=actor, status="queued" if extract else "ingested",
    )
    s.add(doc)
    s.flush()
    for c in specs:
        s.add(Chunk(document_id=doc.id, workspace_id=ws, seq=c.seq, page=c.page, start=c.start, text=c.text))
    audit(s, ws, actor, "document.upload", "document", doc.id, filename=filename, chunks=len(specs),
          redactions=redactions, **({"meta": meta} if meta else {}))
    job_id = None
    if extract:
        params: dict[str, Any] = {"document_id": doc.id}
        if auto_approve_threshold is not None:
            params["auto_approve_threshold"] = auto_approve_threshold
        job_id = enqueue(s, ws, "extract_document", params, actor).id
    return {"document_id": doc.id, "duplicate": False, "job_id": job_id, "chunks": len(specs),
            "redactions": redactions, "filename": filename}


def _dita_single(filename: str, data: bytes) -> list:
    """A single uploaded topic/map (references to other files can't be resolved — upload a .zip for that)."""
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / Path(filename).name
        p.write_bytes(data)
        doc = parse_topic_file(p)
    if not doc.pages:
        raise IngestError(f"{filename}: no DITA topic content found", 422)
    return doc.pages


def ingest_tree(
    s_factory, ws: str, folder: Path, actor: str, *, recursive: bool = True, extract: bool = True,
    auto_approve_threshold: float | None = None, progress=None,
) -> dict[str, Any]:
    """Ingest a folder: each top-level ditamap/bookmap becomes ONE document (all its topics, conrefs and keyrefs
    resolved, breadcrumbs kept); standalone topics and PDFs/HTML/etc. are ingested file by file."""
    maps, standalone = plan_folder(folder, recursive)
    dita_files = {p.resolve() for p in folder.glob("**/*" if recursive else "*")
                  if p.suffix.lower() in (".dita", ".ditamap", ".bookmap")}
    others = [f for f in iter_files(folder, recursive) if f.resolve() not in dita_files
              and not (f.suffix.lower() == ".xml" and is_dita_file(f.name, f.read_bytes()[:2000]))]
    out: dict[str, Any] = {"files": len(maps) + len(standalone) + len(others), "maps": len(maps), "topics": 0,
                           "ingested": 0, "duplicates": 0, "failed": 0, "chunks": 0, "glossary_terms": 0,
                           "unresolved_refs": 0, "errors": []}
    items: list[tuple[str, Path]] = [("map", m) for m in maps] + [("topic", t) for t in standalone] + \
        [("file", f) for f in others]

    def record(r: dict[str, Any]) -> None:
        if r["duplicate"]:
            out["duplicates"] += 1
        else:
            out["ingested"] += 1
            out["chunks"] += r.get("chunks", 0)

    for i, (kind, f) in enumerate(items):
        rel = str(f.relative_to(folder))
        try:
            if kind == "file":
                with s_factory() as s:
                    record(ingest_bytes(s, ws, rel, f.read_bytes(), actor, extract=extract,
                                        auto_approve_threshold=auto_approve_threshold))
            else:
                doc = parse_map(f)[0] if kind == "map" else parse_topic_file(f)
                out["topics"] += doc.topics
                out["glossary_terms"] += len(doc.glossary)
                out["unresolved_refs"] += len(doc.unresolved)
                if not doc.pages:
                    raise IngestError(f"{rel}: no topic content", 422)
                sha = hashlib.sha256("\n".join(p.text for p in doc.pages).encode()).hexdigest()
                with s_factory() as s:
                    record(ingest_pages(
                        s, ws, f"{rel} — {doc.title}"[:500], doc.pages, sha, actor, content_type="application/dita+xml",
                        extract=extract, auto_approve_threshold=auto_approve_threshold,
                        meta={"dita": kind, "topics": doc.topics, "glossary": len(doc.glossary),
                              "metadata": {k: v[:5] for k, v in doc.metadata.items()},
                              "unresolved": doc.unresolved[:10]}))
        except (IngestError, ValueError, OSError) as e:
            out["failed"] += 1
            if len(out["errors"]) < 50:
                out["errors"].append(f"{rel}: {e}")
        if progress:
            progress(i + 1, len(items))
    return out


def safe_extract_zip(data: bytes, dest: Path) -> int:
    """Extract a zip with zip-slip, file-count and size protection. Returns number of files."""
    import io
    import zipfile

    with zipfile.ZipFile(io.BytesIO(data)) as z:
        infos = [i for i in z.infolist() if not i.is_dir()]
        if len(infos) > MAX_ZIP_FILES:
            raise IngestError(f"zip has {len(infos)} files (max {MAX_ZIP_FILES})", 413)
        if sum(i.file_size for i in infos) > MAX_ZIP_BYTES:
            raise IngestError("zip expands to more than 2 GB", 413)
        root = dest.resolve()
        for i in infos:
            target = (root / i.filename).resolve()
            if root not in target.parents:
                raise IngestError(f"unsafe path in zip: {i.filename}", 422)
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(i) as src, open(target, "wb") as dst:
                dst.write(src.read())
        return len(infos)


def iter_files(root: Path, recursive: bool = True) -> list[Path]:
    pattern = "**/*" if recursive else "*"
    return sorted(
        p for p in root.glob(pattern)
        if p.is_file() and p.suffix.lower() in SUPPORTED_EXT
        and not any(part.startswith((".", "~$")) for part in p.relative_to(root).parts)  # hidden / Office lock files
    )
