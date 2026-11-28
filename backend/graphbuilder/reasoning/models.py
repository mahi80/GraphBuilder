"""Tables and settings of the reasoning module."""

from __future__ import annotations

import datetime as dt
import os
from dataclasses import dataclass
from typing import Any

from sqlalchemy import JSON, DateTime, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base, new_id, now

MAX_SUPPORT = 10          # supporting edges kept per derived fact
MAX_EXAMPLES = 5          # example snippets kept per unknown term
MAX_PAIRS_PER_GROUP = 20  # conflicts reported for one (source, functional relation) group


@dataclass(frozen=True)
class ReasoningSettings:
    enabled: bool          # GB_REASONING=on|off (default off)
    max_derived: int       # GB_REASONING_MAX_DERIVED: hard cap on derived facts per run
    max_rounds: int        # GB_REASONING_MAX_ROUNDS: hard cap on forward-chaining rounds
    max_nodes: int         # GB_REASONING_MAX_NODES: nodes read from the graph store per run / scan


def _int(name: str, default: int, low: int = 1) -> int:
    try:
        return max(low, int(os.environ.get(name, "") or default))
    except ValueError:
        return default


def get_reasoning_settings() -> ReasoningSettings:
    """Read at call time (not cached), so a changed environment applies to the next run."""
    return ReasoningSettings(
        enabled=os.environ.get("GB_REASONING", "off").strip().lower() in {"on", "true", "1", "yes"},
        max_derived=_int("GB_REASONING_MAX_DERIVED", 50_000),
        max_rounds=_int("GB_REASONING_MAX_ROUNDS", 50),
        max_nodes=_int("GB_REASONING_MAX_NODES", 200_000),
    )


class ReasoningDerived(Base):
    """One derived fact (an edge written by the reasoner) and why it holds."""

    __tablename__ = "reasoning_derived"
    __table_args__ = (UniqueConstraint("workspace_id", "edge_id"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(String(64), index=True)
    edge_id: Mapped[str] = mapped_column(String(64), index=True)
    source: Mapped[str] = mapped_column(String(64))
    relation: Mapped[str] = mapped_column(String(200))
    target: Mapped[str] = mapped_column(String(64))
    source_name: Mapped[str] = mapped_column(String(500), default="")
    target_name: Mapped[str] = mapped_column(String(500), default="")
    rule: Mapped[str] = mapped_column(String(500), index=True)
    support: Mapped[list[Any]] = mapped_column(JSON, default=list)     # supporting facts (edge id + names), capped
    run_id: Mapped[str] = mapped_column(String(32), default="")
    status: Mapped[str] = mapped_column(String(12), default="active")  # active|retracted
    retract_reason: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class ReasoningConflict(Base):
    """A contradiction found by a scan, the facts involved and (once a reviewer decides) the decision."""

    __tablename__ = "reasoning_conflicts"
    __table_args__ = (UniqueConstraint("workspace_id", "fingerprint"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(String(64), index=True)
    kind: Mapped[str] = mapped_column(String(24), index=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(12), default="open")    # open|resolved|ignored|cleared
    summary: Mapped[str] = mapped_column(Text, default="")
    facts: Mapped[list[Any]] = mapped_column(JSON, default=list)
    choices: Mapped[list[Any]] = mapped_column(JSON, default=list)
    resolution: Mapped[str] = mapped_column(String(24), default="")
    action: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    note: Mapped[str] = mapped_column(Text, default="")
    resolved_by: Mapped[str] = mapped_column(String(200), default="")
    resolved_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    scan_id: Mapped[str] = mapped_column(String(32), default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)
    last_seen_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)


class ReasoningUnknownTerm(Base):
    """A class or relation name the extraction saw that the ontology does not have, with how often."""

    __tablename__ = "reasoning_unknown_terms"
    __table_args__ = (UniqueConstraint("workspace_id", "kind", "term"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(String(64), index=True)
    term: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(10))                      # class|relation
    count: Mapped[int] = mapped_column(Integer, default=0)
    examples: Mapped[list[Any]] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(12), default="seen")    # seen|promoted|ignored
    promoted_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)
