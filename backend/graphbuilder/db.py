"""Relational store (SQLite for dev, PostgreSQL for prod).

Holds everything that is *not* the graph: workspaces, ontology versions, documents/chunks,
extraction candidates awaiting review, jobs, the entity search index, LLM usage and the audit log.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import (
    JSON,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from .config import get_settings


def now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def new_id() -> str:
    return uuid.uuid4().hex


class Base(DeclarativeBase):
    type_annotation_map = {dict[str, Any]: JSON, list[Any]: JSON}


class Workspace(Base):
    __tablename__ = "workspaces"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)
    created_by: Mapped[str] = mapped_column(String(200), default="")


class OntologyVersion(Base):
    __tablename__ = "ontology_versions"
    __table_args__ = (UniqueConstraint("workspace_id", "version"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    body: Mapped[dict[str, Any]] = mapped_column(JSON)
    note: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)


class Document(Base):
    __tablename__ = "documents"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id"), index=True)
    filename: Mapped[str] = mapped_column(String(500))
    content_type: Mapped[str] = mapped_column(String(100), default="text/plain")
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(20), default="queued")  # queued|processing|done|failed
    error: Mapped[str] = mapped_column(Text, default="")
    n_chunks: Mapped[int] = mapped_column(Integer, default=0)
    created_by: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)


class Chunk(Base):
    __tablename__ = "chunks"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    document_id: Mapped[str] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"), index=True)
    workspace_id: Mapped[str] = mapped_column(String(64), index=True)
    seq: Mapped[int] = mapped_column(Integer)
    page: Mapped[int | None] = mapped_column(Integer, nullable=True)
    start: Mapped[int] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text)


class Candidate(Base):
    """A proposed fact (entity or relation) extracted by the LLM, awaiting governance."""

    __tablename__ = "candidates"
    __table_args__ = (Index("ix_cand_ws_status", "workspace_id", "status"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(String(64), index=True)
    kind: Mapped[str] = mapped_column(String(10))  # entity|relation
    status: Mapped[str] = mapped_column(String(12), default="pending")  # pending|approved|rejected
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    errors: Mapped[list[Any]] = mapped_column(JSON, default=list)
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    evidence: Mapped[str] = mapped_column(Text, default="")
    evidence_verified: Mapped[bool] = mapped_column(default=False)
    evidence_start: Mapped[int | None] = mapped_column(Integer, nullable=True)
    document_id: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True)
    chunk_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    entity_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)  # resolved graph id
    resolved_existing: Mapped[bool] = mapped_column(default=False)
    reviewer: Mapped[str] = mapped_column(String(200), default="")
    review_note: Mapped[str] = mapped_column(Text, default="")
    reviewed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ontology_version: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)


class EntityIndex(Base):
    """Search index over committed graph entities (names, aliases, optional embedding).

    In production on PostgreSQL swap `embedding` to pgvector; the graph itself stays in Neptune.
    """

    __tablename__ = "entity_index"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(64), index=True)
    class_name: Mapped[str] = mapped_column(String(100), index=True)
    name: Mapped[str] = mapped_column(String(500))
    norm: Mapped[str] = mapped_column(String(500), index=True)
    aliases: Mapped[list[Any]] = mapped_column(JSON, default=list)
    search_text: Mapped[str] = mapped_column(Text, default="")
    embedding: Mapped[list[Any] | None] = mapped_column(JSON, nullable=True)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (Index("ix_jobs_status", "status", "created_at"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(String(64), index=True)
    kind: Mapped[str] = mapped_column(String(30))  # extract_document|propose_schema
    params: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(12), default="queued")  # queued|running|done|failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    worker: Mapped[str] = mapped_column(String(100), default="")
    result: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    error: Mapped[str] = mapped_column(Text, default="")
    progress: Mapped[float] = mapped_column(Float, default=0.0)
    created_by: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class LlmCall(Base):
    __tablename__ = "llm_calls"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(String(64), index=True, default="")
    purpose: Mapped[str] = mapped_column(String(50))
    model: Mapped[str] = mapped_column(String(200))
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    ok: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)


class AuditEvent(Base):
    """Append-only audit trail: who did what, to which object, when."""

    __tablename__ = "audit_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    workspace_id: Mapped[str] = mapped_column(String(64), index=True)
    actor: Mapped[str] = mapped_column(String(200))
    action: Mapped[str] = mapped_column(String(60), index=True)
    target_type: Mapped[str] = mapped_column(String(30), default="")
    target_id: Mapped[str] = mapped_column(String(64), default="")
    details: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)


class ExternalChunk(Base):
    """A chunk that lives in an existing RAG index (Azure AI Search, JSONL export ...), linked to our Chunk.

    Identical text across indexes/versions is stored and extracted ONCE (content_sha); every source copy keeps
    its own row, so facts can be filtered by product/version and cited with the chatbot's own chunk id and URL.
    """

    __tablename__ = "external_chunks"
    __table_args__ = (UniqueConstraint("workspace_id", "source", "external_id", name="uq_extchunk"),
                      Index("ix_extchunk_scope", "workspace_id", "product", "version"),
                      Index("ix_extchunk_sha", "workspace_id", "content_sha"))
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    workspace_id: Mapped[str] = mapped_column(String(64))
    source: Mapped[str] = mapped_column(String(200))             # index name
    external_id: Mapped[str] = mapped_column(String(300))        # the chatbot's chunk id
    parent_id: Mapped[str] = mapped_column(String(300), default="")
    url: Mapped[str] = mapped_column(Text, default="")
    title: Mapped[str] = mapped_column(Text, default="")
    breadcrumb: Mapped[str] = mapped_column(Text, default="")
    product: Mapped[str] = mapped_column(String(100), default="")
    version: Mapped[str] = mapped_column(String(50), default="")
    content_sha: Mapped[str] = mapped_column(String(64))
    chunk_id: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True)   # our Chunk.id
    status: Mapped[str] = mapped_column(String(10), default="active")                    # active | gone
    sync_run: Mapped[str] = mapped_column(String(32), default="")
    synced_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)


class RagConfig(Base):
    """The index catalog (rag-sources) as edited in the admin console: every save is a new version."""

    __tablename__ = "rag_config"
    version: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    body: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    note: Mapped[str] = mapped_column(String(300), default="")
    created_by: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)


class AdminCheck(Base):
    """Latest result of a check run from the admin console (connection test, preflight, profile, eval)."""

    __tablename__ = "admin_checks"
    kind: Mapped[str] = mapped_column(String(30), primary_key=True)      # connection | preflight | profile | eval
    target: Mapped[str] = mapped_column(String(200), primary_key=True)   # index name, or "*"
    status: Mapped[str] = mapped_column(String(10), default="ok")        # ok | warn | fail
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    actor: Mapped[str] = mapped_column(String(200), default="")
    at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class SamlReplay(Base):
    """SAML assertion IDs already used (replay protection across API replicas)."""

    __tablename__ = "saml_replay"
    assertion_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    used_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)


class ChunkRun(Base):
    """A chunk that has been through extraction (lets big imports resume and skip finished work)."""

    __tablename__ = "chunk_runs"
    chunk_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(64), index=True)
    ontology_version: Mapped[int] = mapped_column(Integer, default=0)
    extracted_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)


class ElementMention(Base):
    """Every chunk an entity/relation was extracted from (the candidate table keeps only the first one)."""

    __tablename__ = "element_mentions"
    element_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    chunk_id: Mapped[str] = mapped_column(String(32), primary_key=True, index=True)
    workspace_id: Mapped[str] = mapped_column(String(64), index=True)
    verified: Mapped[bool] = mapped_column(default=False)


class MappingProject(Base):
    """A structured source (database / OpenMetadata) mapped to the ontology; exported as R2RML."""

    __tablename__ = "mapping_projects"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(String(64), index=True)
    name: Mapped[str] = mapped_column(String(200))
    origin: Mapped[str] = mapped_column(String(20))            # database | openmetadata
    location: Mapped[str] = mapped_column(Text, default="")     # redacted URL / OpenMetadata scope (display only)
    connection: Mapped[str] = mapped_column(Text, default="")   # named source, or a URL without a password
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    mapping: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    last_run: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_by: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)


class Alert(Base):
    """A problem the build monitor detected (deduplicated by fingerprint, auto-resolved when it clears)."""

    __tablename__ = "alerts"
    __table_args__ = (Index("ix_alert_ws_status", "workspace_id", "status"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(String(64), index=True)
    fingerprint: Mapped[str] = mapped_column(String(200), index=True)
    kind: Mapped[str] = mapped_column(String(40))
    severity: Mapped[str] = mapped_column(String(10))  # info|warning|critical
    title: Mapped[str] = mapped_column(String(300))
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    diagnosis: Mapped[str] = mapped_column(Text, default="")
    suggestion: Mapped[str] = mapped_column(Text, default="")
    auto_action: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(14), default="open")  # open|acknowledged|resolved
    count: Mapped[int] = mapped_column(Integer, default=1)
    first_seen: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)
    last_seen: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)
    resolved_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class WorkspaceFlag(Base):
    """Small per-workspace switches set by people or the monitor (e.g. auto_approve_paused)."""

    __tablename__ = "workspace_flags"
    workspace_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


def get_flag(s: Session, ws: str, key: str) -> dict[str, Any] | None:
    row = s.get(WorkspaceFlag, (ws, key))
    return row.value if row else None


def set_flag(s: Session, ws: str, key: str, value: dict[str, Any] | None) -> None:
    row = s.get(WorkspaceFlag, (ws, key))
    if value is None:
        if row:
            s.delete(row)
        return
    if row:
        row.value = value
    else:
        s.add(WorkspaceFlag(workspace_id=ws, key=key, value=value))


# ── engine / session ─────────────────────────────────────────────────────────

_engine = None
_SessionLocal: sessionmaker[Session] | None = None


def init_engine(url: str | None = None):
    global _engine, _SessionLocal
    url = url or get_settings().database_url
    kwargs: dict[str, Any] = {"pool_pre_ping": True}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
        if ":memory:" in url or url in ("sqlite://", "sqlite:///"):
            from sqlalchemy.pool import StaticPool

            kwargs["poolclass"] = StaticPool
    _engine = create_engine(url, **kwargs)
    if url.startswith("sqlite"):

        @event.listens_for(_engine, "connect")
        def _pragma(conn, _):  # pragma: no cover - trivial
            cur = conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA journal_mode=WAL")
            cur.close()

    _SessionLocal = sessionmaker(bind=_engine, expire_on_commit=False)
    from . import extensions

    extensions.load()                    # feature modules register their tables before create_all
    Base.metadata.create_all(_engine)
    ensure_indexes(_engine)
    return _engine


def ensure_indexes(engine) -> None:
    """Indexes added after the first release (create_all does not add indexes to existing tables)."""
    from sqlalchemy import text

    stmts = ["CREATE INDEX IF NOT EXISTS ix_cand_chunk ON candidates (chunk_id)"]
    if engine.dialect.name == "postgresql":   # full-text search for the entity index (BM25-like ranking)
        stmts.append("CREATE INDEX IF NOT EXISTS ix_entity_fts ON entity_index "
                     "USING gin (to_tsvector('simple', search_text))")
    with engine.begin() as conn:
        for q in stmts:
            try:
                conn.execute(text(q))
            except Exception:  # pragma: no cover - permissions etc. never block startup
                pass


def get_engine():
    if _engine is None:
        init_engine()
    return _engine


@contextmanager
def session_scope() -> Iterator[Session]:
    if _SessionLocal is None:
        init_engine()
    assert _SessionLocal is not None
    s = _SessionLocal()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def get_session() -> Iterator[Session]:
    """FastAPI dependency."""
    with session_scope() as s:
        yield s


def audit(
    s: Session, workspace_id: str, actor: str, action: str,
    target_type: str = "", target_id: str = "", **details: Any,
) -> None:
    s.add(AuditEvent(
        workspace_id=workspace_id, actor=actor, action=action,
        target_type=target_type, target_id=target_id, details=details,
    ))
