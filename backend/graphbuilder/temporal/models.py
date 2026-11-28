"""Tables of the temporal module.

`temporal_fact_versions` keeps every version of every approved fact on two timelines:
  valid time   (valid_from .. valid_to)    when the fact held in the world; valid_to NULL = still holds
  system time  (recorded_at .. retired_at) when the system believed it; retired_at NULL = current belief
Versions are never overwritten or deleted: a correction closes the old row and links a new one.

`temporal_ledger` is the append-only, hash-chained record of decisions (one chain per workspace).
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from sqlalchemy import JSON, DateTime, Index, Integer, String, Text, event
from sqlalchemy.orm import Mapped, Session, mapped_column, object_session

from ..db import Base, new_id, now


class FactVersion(Base):
    __tablename__ = "temporal_fact_versions"
    __table_args__ = (
        Index("ix_tfv_ws_element", "workspace_id", "element_id"),
        Index("ix_tfv_ws_recorded", "workspace_id", "recorded_at"),
        Index("ix_tfv_ws_retired", "workspace_id", "retired_at"),
        Index("ix_tfv_ws_valid_from", "workspace_id", "valid_from"),
        Index("ix_tfv_ws_valid_to", "workspace_id", "valid_to"),
        Index("ix_tfv_ws_source", "workspace_id", "source_id"),
        Index("ix_tfv_ws_target", "workspace_id", "target_id"),
        Index("ix_tfv_ws_class", "workspace_id", "class_name"),
    )
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(String(64))
    element_id: Mapped[str] = mapped_column(String(64))            # graph node id (n_...) or edge id (e_...)
    kind: Mapped[str] = mapped_column(String(10))                  # entity | relation
    class_name: Mapped[str] = mapped_column(String(100), default="")   # entity class, or the relation name
    name: Mapped[str] = mapped_column(String(500), default="")     # entity name, or "source relation target"
    source_id: Mapped[str | None] = mapped_column(String(64), nullable=True)   # relations only
    target_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    valid_from: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))
    valid_to: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    recorded_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)
    retired_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    supersedes_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    superseded_by_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reason: Mapped[str] = mapped_column(String(12), default="asserted")   # asserted|corrected|retracted|derived
    manual: Mapped[bool] = mapped_column(default=False)            # payload carries a correction made by a person
    actor: Mapped[str] = mapped_column(String(200), default="")
    candidate_id: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True)
    product: Mapped[str] = mapped_column(String(100), default="")
    version: Mapped[str] = mapped_column(String(50), default="")
    note: Mapped[str] = mapped_column(Text, default="")


class LedgerEntry(Base):
    __tablename__ = "temporal_ledger"
    __table_args__ = (
        Index("ix_tledger_ws_subject", "workspace_id", "subject_id"),
        Index("ix_tledger_ws_at", "workspace_id", "at"),
    )
    # key = (workspace, seq): two writers can never take the same place in a chain, and rows insert in batches
    workspace_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)   # 1, 2, 3 ... per workspace
    at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)
    actor: Mapped[str] = mapped_column(String(200), default="")
    action: Mapped[str] = mapped_column(String(20))
    subject_type: Mapped[str] = mapped_column(String(30), default="")
    subject_id: Mapped[str] = mapped_column(String(200), default="")
    before: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    after: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    note: Mapped[str] = mapped_column(Text, default="")
    prev_hash: Mapped[str] = mapped_column(String(64), default="")
    hash: Mapped[str] = mapped_column(String(64))


class LedgerImmutableError(RuntimeError):
    """Raised when code tries to change or delete a ledger row."""


@event.listens_for(LedgerEntry, "before_update")
def _no_update(_mapper, _conn, target) -> None:
    sess = object_session(target)
    if sess is None or sess.is_modified(target, include_collections=False):
        raise LedgerImmutableError("the decision ledger is append-only: rows cannot be changed")


@event.listens_for(LedgerEntry, "before_delete")
def _no_delete(_mapper, _conn, _target) -> None:
    raise LedgerImmutableError("the decision ledger is append-only: rows cannot be deleted")


@event.listens_for(Session, "do_orm_execute")
def _no_bulk_change(state) -> None:
    """Bulk `update(LedgerEntry)` / `delete(LedgerEntry)` statements skip the mapper events above; stop them too."""
    if (state.is_update or state.is_delete) and state.bind_mapper is not None \
            and state.bind_mapper.class_ is LedgerEntry:
        raise LedgerImmutableError("the decision ledger is append-only: rows cannot be changed or deleted")
