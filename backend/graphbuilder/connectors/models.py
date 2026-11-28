"""Tables of the connectors module."""

from __future__ import annotations

import datetime as dt
from typing import Any

from sqlalchemy import JSON, DateTime, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base, new_id, now


class Connector(Base):
    """One configured source. `config` never holds secrets: it holds the NAMES of environment variables."""

    __tablename__ = "conn_connectors"
    __table_args__ = (Index("ix_conn_ws", "workspace_id", "kind"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(String(64), index=True)
    kind: Mapped[str] = mapped_column(String(20))               # web|rss|github|jira|notion|webdav|s3|push
    name: Mapped[str] = mapped_column(String(200))
    config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    schedule_minutes: Mapped[int] = mapped_column(Integer, default=0)   # 0 = manual runs only
    enabled: Mapped[bool] = mapped_column(default=True)
    last_run_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_status: Mapped[str] = mapped_column(String(10), default="")    # "" (never ran) | ok | partial | failed
    last_error: Mapped[str] = mapped_column(Text, default="")
    last_stats: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_by: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)


class ConnItem(Base):
    """What a connector saw last time, so the next run only ingests new / changed items."""

    __tablename__ = "conn_items"
    __table_args__ = (UniqueConstraint("connector_id", "external_id", name="uq_conn_item"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    connector_id: Mapped[str] = mapped_column(String(32), index=True)
    external_id: Mapped[str] = mapped_column(String(400))
    content_sha: Mapped[str] = mapped_column(String(64), default="")
    version: Mapped[str] = mapped_column(String(200), default="")   # the source's own change marker (etag, sha ...)
    document_id: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True)
    title: Mapped[str] = mapped_column(Text, default="")
    url: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)  # at the source
    status: Mapped[str] = mapped_column(String(10), default="active")   # active | gone
    synced_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)
