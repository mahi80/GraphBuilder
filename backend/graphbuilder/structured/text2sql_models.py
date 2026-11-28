"""Text-to-SQL: tables of the semantic layer (terms, measures), run history, and the plan / request schemas."""

from __future__ import annotations

import datetime as dt
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import JSON, Boolean, DateTime, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base, new_id, now

# ── tables ───────────────────────────────────────────────────────────────────


class T2STerm(Base):
    """A business term: an entity (ontology class -> table) or an attribute (property -> table.column)."""

    __tablename__ = "t2s_terms"
    __table_args__ = (UniqueConstraint("project_id", "key", name="uq_t2s_term_key"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(String(64), index=True)
    project_id: Mapped[str] = mapped_column(String(32), index=True)
    key: Mapped[str] = mapped_column(String(300))            # what plans reference: "customers" / "customers.segment"
    kind: Mapped[str] = mapped_column(String(20))            # entity | attribute
    name: Mapped[str] = mapped_column(String(200))
    synonyms: Mapped[list[Any]] = mapped_column(JSON, default=list)
    description: Mapped[str] = mapped_column(Text, default="")
    class_name: Mapped[str] = mapped_column(String(200), default="")
    property: Mapped[str] = mapped_column(String(200), default="")
    table: Mapped[str] = mapped_column(String(300))          # physical table name, as in the mapping
    column: Mapped[str] = mapped_column(String(200), default="")
    datatype: Mapped[str] = mapped_column(String(20), default="string")
    source: Mapped[str] = mapped_column(String(20), default="manual")   # bootstrap | manual
    embedding: Mapped[list[Any] | None] = mapped_column(JSON, nullable=True)
    created_by: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)


class T2SMeasure(Base):
    """A reviewed SQL aggregate. Only certified measures are used without a warning."""

    __tablename__ = "t2s_measures"
    __table_args__ = (UniqueConstraint("project_id", "key", name="uq_t2s_measure_key"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(String(64), index=True)
    project_id: Mapped[str] = mapped_column(String(32), index=True)
    key: Mapped[str] = mapped_column(String(200))            # slug of the name; what plans reference
    name: Mapped[str] = mapped_column(String(200))
    synonyms: Mapped[list[Any]] = mapped_column(JSON, default=list)
    description: Mapped[str] = mapped_column(Text, default="")
    expression: Mapped[str] = mapped_column(Text)            # e.g. SUM(loans.principal)
    table: Mapped[str] = mapped_column(String(300), default="")   # table the measure is counted on
    grain: Mapped[str] = mapped_column(String(300), default="")   # e.g. "one row per loan"
    filters: Mapped[list[Any]] = mapped_column(JSON, default=list)  # SQL predicates, e.g. loans.status = 'active'
    status: Mapped[str] = mapped_column(String(20), default="draft")   # draft | certified
    certified_by: Mapped[str] = mapped_column(String(200), default="")
    certified_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    source: Mapped[str] = mapped_column(String(20), default="manual")  # bootstrap | manual | llm
    embedding: Mapped[list[Any] | None] = mapped_column(JSON, nullable=True)
    created_by: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)


class T2SRun(Base):
    """One question (or posted plan): what was planned, the SQL, the outcome and the user's feedback."""

    __tablename__ = "t2s_runs"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(String(64), index=True)
    project_id: Mapped[str] = mapped_column(String(32), index=True)
    actor: Mapped[str] = mapped_column(String(200), default="")
    origin: Mapped[str] = mapped_column(String(20), default="ask")     # ask | plan | eval
    question: Mapped[str] = mapped_column(Text, default="")
    plan: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    sql: Mapped[str] = mapped_column(Text, default="")
    answerable: Mapped[str] = mapped_column(String(10), default="no")
    reason: Mapped[str] = mapped_column(Text, default="")
    executed: Mapped[bool] = mapped_column(Boolean, default=False)
    row_count: Mapped[int] = mapped_column(Integer, default=0)
    truncated: Mapped[bool] = mapped_column(Boolean, default=False)
    ms: Mapped[int] = mapped_column(Integer, default=0)
    warnings: Mapped[list[Any]] = mapped_column(JSON, default=list)
    error: Mapped[str] = mapped_column(Text, default="")
    feedback: Mapped[str] = mapped_column(String(10), default="")      # "" | up | down
    feedback_by: Mapped[str] = mapped_column(String(200), default="")
    feedback_note: Mapped[str] = mapped_column(Text, default="")
    embedding: Mapped[list[Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)


# ── plan (what the LLM writes, or a caller posts) ───────────────────────────

FilterOp = Literal["=", "!=", ">", ">=", "<", "<=", "in", "not in", "like", "between", "is null", "is not null"]
AggFunc = Literal["count", "count_distinct", "sum", "avg", "min", "max"]
Grain = Literal["day", "week", "month", "quarter", "year"]


class PlanFilter(BaseModel):
    term: str = Field(description="Attribute term key (WHERE) or measure key (HAVING)")
    op: FilterOp = "="
    value: Any = Field(default=None, description="Literal; a list for in / not in / between; omit for is null")


class PlanAggregate(BaseModel):
    func: AggFunc
    term: str = Field(description="Attribute term key to aggregate")


class PlanTimeRange(BaseModel):
    term: str = Field(description="Key of a date attribute term")
    start: str | None = Field(default=None, description="ISO date/datetime, inclusive")
    end: str | None = Field(default=None, description="ISO date/datetime, exclusive")
    grain: Grain | None = Field(default=None, description="Also group the result by this time bucket")


class PlanOrder(BaseModel):
    ref: str = Field(description="A term key, measure key, aggregate alias or 'time_bucket' present in the result")
    direction: Literal["asc", "desc"] = "asc"


class Plan(BaseModel):
    """A query plan that references the semantic layer only (never table or column names directly)."""

    answerable: Literal["yes", "partial", "no"] = "yes"
    reason: str = Field(default="", description="Why partial / not answerable")
    missing: list[str] = Field(default_factory=list, description="Concepts the question needs that are not covered")
    clarification: str | None = Field(default=None, description="A question for the user when the request is ambiguous")
    entities: list[str] = Field(default_factory=list, description="Entity term keys the question is about")
    columns: list[str] = Field(default_factory=list, description="Attribute term keys to return")
    measures: list[str] = Field(default_factory=list, description="Measure keys")
    aggregates: list[PlanAggregate] = Field(default_factory=list, description="Simple aggregates over attribute terms")
    filters: list[PlanFilter] = Field(default_factory=list)
    group_by: list[str] = Field(default_factory=list, description="Attribute term keys")
    time_range: PlanTimeRange | None = None
    order_by: list[PlanOrder] = Field(default_factory=list)
    limit: int | None = Field(default=None, ge=1)
    distinct: bool = False
    join_hints: list[str] = Field(default_factory=list, description="Join path ids, to choose between alternatives")


# ── LLM proposals for the semantic layer (always stored as drafts) ──────────

class SynonymProposal(BaseModel):
    key: str
    synonyms: list[str] = Field(default_factory=list)


class MeasureProposal(BaseModel):
    name: str
    description: str = ""
    expression: str = Field(description="SQL aggregate over table.column references, e.g. SUM(loans.principal)")
    filters: list[str] = Field(default_factory=list)
    grain: str = ""


class SemanticProposals(BaseModel):
    synonyms: list[SynonymProposal] = Field(default_factory=list)
    measures: list[MeasureProposal] = Field(default_factory=list)


# ── API bodies ───────────────────────────────────────────────────────────────

class BootstrapIn(BaseModel):
    project_id: str
    llm: bool = False


class TermIn(BaseModel):
    project_id: str
    kind: Literal["entity", "attribute"] = "attribute"
    name: str = Field(min_length=1, max_length=200)
    synonyms: list[str] = Field(default_factory=list)
    description: str = ""
    table: str
    column: str = ""


class TermPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    synonyms: list[str] | None = None
    description: str | None = None


class MeasureIn(BaseModel):
    project_id: str
    name: str = Field(min_length=1, max_length=200)
    synonyms: list[str] = Field(default_factory=list)
    description: str = ""
    expression: str = Field(min_length=1, max_length=4000)
    table: str = ""
    grain: str = ""
    filters: list[str] = Field(default_factory=list)


class MeasurePatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    synonyms: list[str] | None = None
    description: str | None = None
    expression: str | None = Field(default=None, min_length=1, max_length=4000)
    table: str | None = None
    grain: str | None = None
    filters: list[str] | None = None


class CertifyIn(BaseModel):
    certified: bool = True


class AskIn(BaseModel):
    project_id: str
    question: str = Field(min_length=1, max_length=2000)
    max_rows: int = Field(default=200, ge=1)
    dry_run: bool = False


class PlanIn(BaseModel):
    project_id: str
    plan: Plan
    question: str = Field(default="", max_length=2000)
    max_rows: int = Field(default=200, ge=1)
    dry_run: bool = False


class FeedbackIn(BaseModel):
    rating: Literal["up", "down", ""]
    note: str = Field(default="", max_length=2000)


class EvalItemIn(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    expected_sql: str | None = None
    expected_rows: list[list[Any]] | None = None


class EvalIn(BaseModel):
    project_id: str
    items: list[EvalItemIn] = Field(min_length=1, max_length=500)
    max_rows: int = Field(default=1000, ge=1)
