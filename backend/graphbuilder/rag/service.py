"""Batch orchestration across many indexes: one workspace (= one Cosmos graph) per index or per product."""

from __future__ import annotations

from typing import Any

from ..config import get_settings
from ..db import Workspace, audit, session_scope
from ..ontology import service as onto_svc
from .importer import sync_source
from .sources import SourceDef, SourcesFile, load_sources


def sources() -> SourcesFile:
    """The active index catalog: the latest version saved in the admin console, else the YAML file."""
    from sqlalchemy import select

    from ..db import RagConfig

    with session_scope() as s:
        row = s.scalars(select(RagConfig).order_by(RagConfig.version.desc()).limit(1)).first()
        body = dict(row.body) if row else None
    if body is not None:
        return SourcesFile(**body)
    return load_sources(get_settings().rag_sources_file)


def ensure_workspace(cfg: SourcesFile, src: SourceDef, actor: str) -> tuple[str, bool]:
    """Create the workspace for an index if needed and give it the shared ontology."""
    ws = src.ws
    with session_scope() as s:
        if s.get(Workspace, ws):
            return ws, False
        s.add(Workspace(id=ws, name=f"{src.product} {src.version}".strip() or src.name, created_by=actor))
        s.flush()
        audit(s, ws, actor, "workspace.create", "workspace", ws, source=src.name)
        onto, note = None, ""
        if cfg.ontology_from:
            _, onto = onto_svc.get_active(s, cfg.ontology_from)
            onto, note = (onto if onto.classes else None), f"copied from {cfg.ontology_from}"
        if onto is None and cfg.library:
            from ..ontology.library import import_pack

            onto, _, _ = import_pack(cfg.library)
            note = f"library: {cfg.library}"
        if onto is None and cfg.seed:
            from ..ontology.seeds import load_seed

            onto, note = load_seed(cfg.seed), f"seed: {cfg.seed}"
        if onto is not None:
            onto_svc.save_version(s, ws, onto, actor, note)
    return ws, True


def sync_one(cfg: SourcesFile, name: str, actor: str, *, extract: bool = False, limit: int | None = None,
             auto_approve_threshold: float | None = None, progress=None) -> dict[str, Any]:
    src = cfg.get(name)
    ws, created = ensure_workspace(cfg, src, actor)
    res = sync_source(ws, cfg, src, actor, limit=limit, extract=extract,
                      auto_approve_threshold=auto_approve_threshold, progress=progress)
    return {"workspace": ws, "created_workspace": created, **res}


def sync_all(cfg: SourcesFile, actor: str, **kw) -> list[dict[str, Any]]:
    out = []
    for src in cfg.indexes:
        if not src.enabled:
            continue
        try:
            out.append(sync_one(cfg, src.name, actor, **kw))
        except Exception as e:        # one broken index must not stop the other 49
            out.append({"source": src.name, "workspace": src.ws, "error": str(e)[:500]})
    return out


class SyncFailed(ValueError):              # ValueError: the job fails without re-running every index
    """Some indexes failed; the job is marked failed (schedulers see it) and `results` keeps every outcome."""

    def __init__(self, results: list[dict[str, Any]]):
        bad = [r for r in results if r.get("error")]
        super().__init__(f"{len(bad)} of {len(results)} index(es) failed: " +
                         "; ".join(f"{r['source']}: {r['error'][:120]}" for r in bad[:5]))
        self.results = results
