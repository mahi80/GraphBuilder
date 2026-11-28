"""Tables and API shapes of the entity-resolution module."""

from __future__ import annotations

import datetime as dt
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import JSON, DateTime, Float, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base, new_id, now

PAIR_STATUSES = ("proposed", "merged", "rejected", "different")
STAGES = ("name", "embedding", "model", "manual")       # stage 1, 2, 3 and merges asked for by a person
STAGE_NUMBER = {"name": 1, "embedding": 2, "model": 3, "manual": 0}


class ResolutionPair(Base):
    """Two entities that may be the same thing. `a_id` < `b_id`, one row per pair and workspace.

    status: proposed (waiting for a person) | merged | different (never proposed again) |
            rejected (closed automatically because one side was merged elsewhere; a later scan may reopen it)."""

    __tablename__ = "resolution_pairs"
    __table_args__ = (UniqueConstraint("workspace_id", "a_id", "b_id", name="uq_resolution_pair"),
                      Index("ix_resolution_pair_status", "workspace_id", "status"))
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(String(64), index=True)
    a_id: Mapped[str] = mapped_column(String(64), index=True)
    b_id: Mapped[str] = mapped_column(String(64), index=True)
    a_name: Mapped[str] = mapped_column(String(500), default="")
    b_name: Mapped[str] = mapped_column(String(500), default="")
    a_class: Mapped[str] = mapped_column(String(100), default="")
    b_class: Mapped[str] = mapped_column(String(100), default="")
    stage: Mapped[str] = mapped_column(String(12), default="name")
    score: Mapped[float] = mapped_column(Float, default=0.0)
    status: Mapped[str] = mapped_column(String(12), default="proposed")
    reason: Mapped[str] = mapped_column(Text, default="")
    model_verdict: Mapped[str] = mapped_column(String(12), default="")     # "" | same | different | unsure
    model_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    merge_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    decided_by: Mapped[str] = mapped_column(String(200), default="")
    decided_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)


class ResolutionMerge(Base):
    """One merge and everything needed to take it back (`snapshot`)."""

    __tablename__ = "resolution_merges"
    __table_args__ = (Index("ix_resolution_merge_ws", "workspace_id", "status", "seq"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(String(64), index=True)
    seq: Mapped[int] = mapped_column(Integer, default=0)                   # order of merges inside the workspace
    survivor_id: Mapped[str] = mapped_column(String(64), index=True)
    merged_id: Mapped[str] = mapped_column(String(64), index=True)
    survivor_name: Mapped[str] = mapped_column(String(500), default="")
    merged_name: Mapped[str] = mapped_column(String(500), default="")
    pair_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    stage: Mapped[str] = mapped_column(String(12), default="manual")
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(10), default="active")      # active | undone
    actor: Mapped[str] = mapped_column(String(200), default="")
    at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)
    undone_by: Mapped[str] = mapped_column(String(200), default="")
    undone_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


# ── model output (stage 3) ───────────────────────────────────────────────────

class ResolutionVerdict(BaseModel):
    same: bool
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    reason: str = ""


# ── API bodies ───────────────────────────────────────────────────────────────

class ScanRequest(BaseModel):
    stages: list[int] = Field(default_factory=lambda: [1, 2, 3])
    class_name: str | None = None            # only entities of this class and its subclasses
    limit: int | None = Field(default=None, ge=2, le=1_000_000)   # most entities to look at
    auto_merge: bool = True                  # false = only propose, merge nothing


class MergePairRequest(BaseModel):
    survivor_id: str | None = None


class ManualMergeRequest(BaseModel):
    a_id: str
    b_id: str
    survivor_id: str | None = None


class RejectRequest(BaseModel):
    reason: str = ""
