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
from .ingest import UnsupportedDocument, chunk_pages, parse_document, redact_pii

SUPPORTED_EXT = {".pdf", ".txt", ".md", ".markdown", ".html", ".htm", ".csv", ".json"}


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
    from ..jobs import enqueue  # local import: jobs imports the pipeline

    st = get_settings()
    if len(data) > st.max_upload_mb * 1024 * 1024:
        raise IngestError(f"file exceeds {st.max_upload_mb} MB", 413)
    sha = hashlib.sha256(data).hexdigest()
    dup = s.scalars(select(Document).where(Document.workspace_id == ws, Document.sha256 == sha)).first()
    if dup:
        return {"document_id": dup.id, "duplicate": True, "job_id": None, "filename": filename}
    try:
        pages = parse_document(filename, data)
    except UnsupportedDocument as e:
        raise IngestError(str(e), 415) from e
    except Exception as e:  # corrupt PDFs etc.
        raise IngestError(f"could not read {filename}: {e}", 422) from e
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
          redactions=redactions)
    job_id = None
    if extract:
        params: dict[str, Any] = {"document_id": doc.id}
        if auto_approve_threshold is not None:
            params["auto_approve_threshold"] = auto_approve_threshold
        job_id = enqueue(s, ws, "extract_document", params, actor).id
    return {"document_id": doc.id, "duplicate": False, "job_id": job_id, "chunks": len(specs),
            "redactions": redactions, "filename": filename}


def iter_files(root: Path, recursive: bool = True) -> list[Path]:
    pattern = "**/*" if recursive else "*"
    return sorted(
        p for p in root.glob(pattern)
        if p.is_file() and p.suffix.lower() in SUPPORTED_EXT
        and not any(part.startswith((".", "~$")) for part in p.relative_to(root).parts)  # hidden / Office lock files
    )
