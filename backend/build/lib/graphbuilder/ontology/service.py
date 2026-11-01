from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..db import OntologyVersion, audit
from .model import Ontology


def get_active(s: Session, ws: str) -> tuple[int, Ontology]:
    row = s.scalars(
        select(OntologyVersion).where(OntologyVersion.workspace_id == ws)
        .order_by(OntologyVersion.version.desc()).limit(1)
    ).first()
    if row is None:
        return 0, Ontology()
    return row.version, Ontology.model_validate(row.body)


def save_version(s: Session, ws: str, onto: Ontology, actor: str, note: str = "") -> int:
    cur = s.scalar(select(func.max(OntologyVersion.version)).where(OntologyVersion.workspace_id == ws)) or 0
    v = cur + 1
    s.add(OntologyVersion(workspace_id=ws, version=v, body=onto.model_dump(), note=note, created_by=actor))
    audit(s, ws, actor, "ontology.version", "ontology", str(v), note=note,
          classes=len(onto.classes), relations=len(onto.relations))
    return v


def list_versions(s: Session, ws: str) -> list[dict]:
    rows = s.scalars(
        select(OntologyVersion).where(OntologyVersion.workspace_id == ws).order_by(OntologyVersion.version.desc())
    ).all()
    return [{"version": r.version, "note": r.note, "created_by": r.created_by,
             "created_at": r.created_at, "classes": len(r.body.get("classes", [])),
             "relations": len(r.body.get("relations", []))} for r in rows]


def get_version(s: Session, ws: str, version: int) -> Ontology | None:
    row = s.scalars(select(OntologyVersion).where(
        OntologyVersion.workspace_id == ws, OntologyVersion.version == version)).first()
    return Ontology.model_validate(row.body) if row else None


def diff(a: Ontology, b: Ontology) -> dict:
    ac, bc = {c.name: c for c in a.classes}, {c.name: c for c in b.classes}
    ar, br = {r.name: r for r in a.relations}, {r.name: r for r in b.relations}
    return {
        "classes_added": sorted(set(bc) - set(ac)),
        "classes_removed": sorted(set(ac) - set(bc)),
        "classes_changed": sorted(n for n in set(ac) & set(bc) if ac[n] != bc[n]),
        "relations_added": sorted(set(br) - set(ar)),
        "relations_removed": sorted(set(ar) - set(br)),
        "relations_changed": sorted(n for n in set(ar) & set(br) if ar[n] != br[n]),
    }
