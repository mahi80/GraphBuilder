"""Open Knowledge Format (OKF v0.2) bundle export.

A bundle is a tree of Markdown files with YAML frontmatter that agents and people can read without GraphBuilder:

    index.md                         root index (okf_version: "0.2")
    log.md                           review history from the audit trail, newest first
    ontology/classes/<Class>.md      one page per class    (type: Ontology Class)
    ontology/relations/<rel>.md      one page per relation (type: Ontology Relation)
    entities/<Class>/<slug>.md       one page per entity   (type: <Class>)

OKF links are untyped, so each entity also carries a `relations:` frontmatter list (relation name, direction,
target path, confidence) — the edge type survives the round trip. Provenance goes into `sources:` (the chatbot's
chunk URL and breadcrumb for imported RAG chunks) plus a footnote per evidence quote. `applies_to` records the
product/version scopes an element was found in; pass product/version to export only that slice.
"""

from __future__ import annotations

import datetime as dt
import io
import re
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import __version__
from ..db import AuditEvent, Candidate, Chunk, Document, ElementMention, ExternalChunk
from ..graph.base import GraphEdge, GraphNode, GraphStore
from .model import Ontology

OKF_VERSION = "0.2"
PRODUCER = f"graphbuilder/{__version__}"
_IN = 500  # IN-clause batch size


def _iso(t: dt.datetime | None) -> str | None:
    if t is None:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.UTC)
    return t.astimezone(dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def slugify(text: str, max_len: int = 60) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return (s[:max_len].rstrip("-")) or "item"


def _fm(meta: dict[str, Any], body: str) -> str:
    meta = {k: v for k, v in meta.items() if v not in (None, "", [], {})}
    head = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True, width=10_000).strip()
    return f"---\n{head}\n---\n\n{body.strip()}\n"


def _cell(v: Any) -> str:
    return str(v).replace("|", "\\|").replace("\n", " ")


def _fid(text: str) -> str:
    """Source id usable as a Markdown footnote label."""
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", text).strip("-")[:120] or "src"


def _batched(ids: list[str]):
    for i in range(0, len(ids), _IN):
        yield ids[i:i + _IN]


class _Prov:
    """Chunk-level provenance lookups (imported RAG chunks and uploaded documents), batched."""

    def __init__(self, s: Session, ws: str, element_ids: list[str], candidate_ids: list[str], chunk_ids: set[str],
                 product: str | None, version: str | None):
        self.mentions: dict[str, set[str]] = defaultdict(set)
        for batch in _batched(element_ids):
            for m in s.scalars(select(ElementMention).where(ElementMention.workspace_id == ws,
                                                            ElementMention.element_id.in_(batch))):
                self.mentions[m.element_id].add(m.chunk_id)
                chunk_ids.add(m.chunk_id)
        self.ext: dict[str, list[ExternalChunk]] = defaultdict(list)
        self.local: dict[str, tuple[Chunk, Document]] = {}
        ids = sorted(c for c in chunk_ids if c)
        for batch in _batched(ids):
            for e in s.scalars(select(ExternalChunk).where(ExternalChunk.workspace_id == ws,
                                                           ExternalChunk.chunk_id.in_(batch),
                                                           ExternalChunk.status == "active")):
                self.ext[e.chunk_id or ""].append(e)
            for c, d in s.execute(select(Chunk, Document).join(Document, Document.id == Chunk.document_id)
                                  .where(Chunk.workspace_id == ws, Chunk.id.in_(batch))):
                self.local[c.id] = (c, d)
        self.cands: dict[str, Candidate] = {}
        for batch in _batched(sorted(set(candidate_ids))):
            for c in s.scalars(select(Candidate).where(Candidate.id.in_(batch))):
                self.cands[c.id] = c
        self.product, self.version = product, version

    def in_scope(self, e: ExternalChunk) -> bool:
        return (not self.product or e.product == self.product) and (not self.version or e.version == self.version)

    def scopes(self, element_id: str, extra: set[str]) -> list[dict[str, str]]:
        seen = set()
        for cid in self.mentions.get(element_id, set()) | extra:
            for e in self.ext.get(cid, []):
                if e.product or e.version:
                    seen.add((e.product, e.version))
        return [{"product": p, "version": v} for p, v in sorted(seen)]

    def scoped(self, element_id: str, extra: set[str]) -> bool:
        if not (self.product or self.version):
            return True
        return any(self.in_scope(e) for cid in self.mentions.get(element_id, set()) | extra
                   for e in self.ext.get(cid, []))

    def chunk_sources(self, cid: str) -> list[dict[str, Any]]:
        out = []
        for e in self.ext.get(cid, []):
            if not self.in_scope(e):
                continue
            out.append({"id": _fid(f"{e.source}-{e.external_id}"),
                        "resource": e.url or f"urn:graphbuilder:chunk:{e.source}:{e.external_id}",
                        "title": e.breadcrumb or e.title or e.external_id,
                        "last_modified": _iso(e.synced_at)})
        if not out and cid in self.local and not (self.product or self.version):
            c, d = self.local[cid]
            page = f" p.{c.page}" if c.page else ""
            out.append({"id": f"doc-{d.id[:8]}-{c.seq}", "resource": f"urn:graphbuilder:document:{d.id}#chunk={c.seq}",
                        "title": f"{d.filename}{page}", "last_modified": _iso(d.created_at)})
        return out


def _provenance(prov: _Prov, element_id: str, sources: list[Any]) -> tuple[list[dict], list[tuple[str, str]], list[dict]]:
    """-> (OKF sources[], [(evidence, footnote id)], verified[])."""
    srcs: dict[str, dict] = {}
    notes: list[tuple[str, str]] = []
    verified: dict[str, dict] = {}
    chunk_ids = [x.chunk_id for x in sources if x.chunk_id]
    chunk_ids += sorted(prov.mentions.get(element_id, set()) - set(chunk_ids))
    for cid in chunk_ids:
        for src in prov.chunk_sources(cid):
            srcs.setdefault(src["id"], src)
    for x in sources:
        ids = [c["id"] for c in prov.chunk_sources(x.chunk_id)] if x.chunk_id else []
        if x.evidence and ids:
            notes.append((x.evidence, ids[0]))
        cand = prov.cands.get(x.candidate_id)
        who = (cand.reviewer if cand and cand.reviewer else x.approved_by) or ""
        if who:
            if who in ("auto", "auto-approve", "system") or who.startswith("system:"):
                actor = "process:auto-approve"            # OKF §7: automated actors use process:<id>
            elif who.startswith(("human:", "process:")) or "/" in who:
                actor = who
            else:
                actor = f"human:{who.removeprefix('user:')}"
            verified.setdefault(actor, {"by": actor, "at": _iso(cand.reviewed_at) if cand else None})
    return list(srcs.values()), notes, [{k: v for k, v in x.items() if v} for x in verified.values()]


def own_chunks(el: GraphNode | GraphEdge) -> set[str]:
    return {x.chunk_id for x in el.sources if x.chunk_id}


def select_elements(s: Session, store: GraphStore, ws: str, *, product: str | None = None,
                    version: str | None = None, limit: int = 50_000) -> tuple[list[GraphNode], list[GraphEdge], _Prov]:
    """Graph elements in the export (all, or only those found in chunks of the given product/version)."""
    sub = store.export(ws, limit)
    nodes: list[GraphNode] = list(sub.nodes)
    edges: list[GraphEdge] = list(sub.edges)
    chunk_ids = {x.chunk_id for el in [*nodes, *edges] for x in el.sources if x.chunk_id}
    cand_ids = [x.candidate_id for el in [*nodes, *edges] for x in el.sources if x.candidate_id]
    prov = _Prov(s, ws, [n.id for n in nodes] + [e.id for e in edges], cand_ids, chunk_ids, product, version)
    nodes = [n for n in nodes if prov.scoped(n.id, own_chunks(n))]
    keep = {n.id for n in nodes}
    edges = [e for e in edges if e.source in keep and e.target in keep and prov.scoped(e.id, own_chunks(e))]
    return nodes, edges, prov


def scopes(s: Session, ws: str) -> list[dict[str, Any]]:
    """Product/version pairs present in imported chunks, with chunk counts (cheap GROUP BY, no text)."""
    rows = s.execute(select(ExternalChunk.product, ExternalChunk.version, func.count())
                     .where(ExternalChunk.workspace_id == ws, ExternalChunk.status == "active")
                     .group_by(ExternalChunk.product, ExternalChunk.version)).all()
    return [{"product": p, "version": v, "chunks": n} for p, v, n in sorted(rows) if p or v]


def summary(s: Session, store: GraphStore, onto: Ontology, ws: str, *, product: str | None = None,
            version: str | None = None, limit: int = 50_000) -> dict[str, Any]:
    """What an export would contain, without rendering it."""
    nodes, edges, _ = select_elements(s, store, ws, product=product, version=version, limit=limit)
    by_class: dict[str, int] = defaultdict(int)
    for n in nodes:
        by_class[n.class_name] += 1
    # entity + class + relation pages, per-class + entities index, 3 ontology indexes, root index, log
    pages = len(nodes) + len(onto.classes) + len(onto.relations) + len(by_class) + 1 + 3 + 2
    return {"product": product or "", "version": version or "", "entities": len(nodes), "relations": len(edges),
            "classes": len(onto.classes), "relation_types": len(onto.relations), "pages": pages,
            "by_class": dict(sorted(by_class.items(), key=lambda kv: -kv[1])), "truncated": len(nodes) >= limit,
            "scopes": scopes(s, ws)}


def build_bundle(s: Session, store: GraphStore, onto: Ontology, ws: str, *, product: str | None = None,
                 version: str | None = None, limit: int = 50_000, ontology_version: int | None = None,
                 log_limit: int = 500) -> dict[str, str]:
    """Return {bundle-relative path: file content} for the workspace (optionally one product/version)."""
    now = _iso(dt.datetime.now(dt.UTC))
    gen = {"by": PRODUCER, "at": now}
    nodes, edges, prov = select_elements(s, store, ws, product=product, version=version, limit=limit)

    # stable, unique paths
    path: dict[str, str] = {}
    used: set[str] = set()
    for n in sorted(nodes, key=lambda n: (n.class_name, n.name.lower(), n.id)):
        base = f"entities/{n.class_name}/{slugify(n.name)}"
        p = f"{base}.md"
        if p in used:
            p = f"{base}-{slugify(n.id)[-8:]}.md"
        used.add(p)
        path[n.id] = p
    by_id = {n.id: n for n in nodes}
    out_e: dict[str, list[GraphEdge]] = defaultdict(list)
    in_e: dict[str, list[GraphEdge]] = defaultdict(list)
    for e in edges:
        out_e[e.source].append(e)
        in_e[e.target].append(e)

    files: dict[str, str] = {}
    scope_tags = [t for t in (f"product:{product}" if product else "", f"version:{version}" if version else "") if t]

    # ── entities ────────────────────────────────────────────────────────────
    by_class: dict[str, list[GraphNode]] = defaultdict(list)
    for n in nodes:
        by_class[n.class_name].append(n)
        srcs, notes, verified = _provenance(prov, n.id, n.sources)
        rels = []
        lines = []
        for e in sorted(out_e[n.id], key=lambda e: (e.relation, by_id[e.target].name)):
            t = by_id[e.target]
            rels.append({"relation": e.relation, "direction": "out", "target": "/" + path[t.id],
                         "confidence": round(e.confidence, 3)})
            lines.append(f"* **{e.relation}** → [{t.name}](/{path[t.id]}) _({t.class_name})_")
        for e in sorted(in_e[n.id], key=lambda e: (e.relation, by_id[e.source].name)):
            f = by_id[e.source]
            rels.append({"relation": e.relation, "direction": "in", "target": "/" + path[f.id],
                         "confidence": round(e.confidence, 3)})
            lines.append(f"* [{f.name}](/{path[f.id]}) _({f.class_name})_ **{e.relation}** → this")
        cdef = onto.cls(n.class_name)
        desc = str(n.properties.get("description") or "") or (
            f"{cdef.label or n.class_name if cdef else n.class_name} in workspace {ws}.")
        scopes = prov.scopes(n.id, own_chunks(n))
        meta = {
            "type": n.class_name,
            "title": n.name,
            "description": desc[:300],
            "tags": [n.class_name, *scope_tags],
            "class": f"/ontology/classes/{n.class_name}.md",
            "graph_id": n.id,
            "aliases": n.aliases,
            "applies_to": scopes,
            "relations": rels,
            "sources": srcs,
            "generated": gen,
            "verified": verified,
            "status": "stable",
        }
        body = [f"# {n.name}", "", f"Class: [{n.class_name}](/ontology/classes/{n.class_name}.md)"]
        if n.aliases:
            body.append(f"Also known as: {', '.join(n.aliases)}")
        if scopes:
            body.append("Applies to: " + ", ".join(f"{x['product']} {x['version']}".strip() for x in scopes))
        if n.properties:
            body += ["", "## Properties", "", "| Property | Value |", "| --- | --- |"]
            body += [f"| {_cell(k)} | {_cell(v)} |" for k, v in sorted(n.properties.items())]
        if lines:
            body += ["", "## Relations", "", *lines]
        if notes:
            body += ["", "## Evidence", ""]
            body += [f"* \"{_cell(ev)[:400]}\"[^{fid}]" for ev, fid in notes]
            body += [""] + [f"[^{x['id']}]: [{_cell(x['title'])}]({x['resource']})" for x in srcs
                            if any(fid == x["id"] for _, fid in notes)]
        files[path[n.id]] = _fm(meta, "\n".join(body))

    for cname, items in by_class.items():
        lst = [f"* [{n.name}](/{path[n.id]}) - {len(out_e[n.id]) + len(in_e[n.id])} relations"
               for n in sorted(items, key=lambda n: n.name.lower())]
        files[f"entities/{cname}/index.md"] = f"# {cname}\n\n" + "\n".join(lst) + "\n"
    files["entities/index.md"] = "# Entities by class\n\n" + "\n".join(
        f"* [{c}]({c}/index.md) - {len(by_class[c])} entities" for c in sorted(by_class)) + "\n"

    # ── ontology ────────────────────────────────────────────────────────────
    rel_count: dict[str, int] = defaultdict(int)
    for e in edges:
        rel_count[e.relation] += 1
    children: dict[str, list[str]] = defaultdict(list)
    for c in onto.classes:
        if c.parent:
            children[c.parent].append(c.name)
    for c in onto.classes:
        body = [f"# {c.label or c.name}", ""]
        if c.description:
            body += [c.description, ""]
        if c.parent:
            body.append(f"Subclass of [{c.parent}](/ontology/classes/{c.parent}.md)")
        if children[c.name]:
            body.append("Subclasses: " + ", ".join(f"[{x}](/ontology/classes/{x}.md)" for x in sorted(children[c.name])))
        props = onto.all_properties(c.name)
        if props:
            body += ["", "# Schema", "", "| Property | Type | Required | Description |", "| --- | --- | --- | --- |"]
            body += [f"| {p.name} | {p.datatype} | {'yes' if p.required else ''} | {_cell(p.description)} |"
                     for p in props.values()]
        outs = [r for r in onto.relations if onto.is_a(c.name, r.domain)]
        ins = [r for r in onto.relations if onto.is_a(c.name, r.range)]
        if outs or ins:
            body += ["", "## Relations", ""]
            body += [f"* **[{r.name}](/ontology/relations/{r.name}.md)** → [{r.range}](/ontology/classes/{r.range}.md)"
                     for r in outs]
            body += [f"* [{r.domain}](/ontology/classes/{r.domain}.md) **[{r.name}](/ontology/relations/{r.name}.md)**"
                     " → this" for r in ins]
        if c.name in by_class:
            body += ["", f"[{len(by_class[c.name])} entities](/entities/{c.name}/index.md)"]
        meta = {"type": "Ontology Class", "title": c.label or c.name,
                "description": c.description or f"Ontology class {c.name}.",
                "resource": c.iri or f"{onto.namespace}{c.name}", "tags": ["ontology", "class"],
                "parent": f"/ontology/classes/{c.parent}.md" if c.parent else None,
                "entity_count": len(by_class.get(c.name, [])), "generated": gen,
                "ontology_version": ontology_version, "status": "stable"}
        files[f"ontology/classes/{c.name}.md"] = _fm(meta, "\n".join(body))
    for r in onto.relations:
        body = [f"# {r.label or r.name}", "", r.description or "",
                f"[{r.domain}](/ontology/classes/{r.domain}.md) → **{r.name}** → [{r.range}](/ontology/classes/{r.range}.md)"]
        if r.inverse_of:
            body.append(f"Inverse of [{r.inverse_of}](/ontology/relations/{r.inverse_of}.md)")
        meta = {"type": "Ontology Relation", "title": r.label or r.name,
                "description": r.description or f"{r.domain} {r.name} {r.range}.",
                "resource": r.iri or f"{onto.namespace}{r.name}", "tags": ["ontology", "relation", r.view],
                "domain": f"/ontology/classes/{r.domain}.md", "range": f"/ontology/classes/{r.range}.md",
                "inverse_of": f"/ontology/relations/{r.inverse_of}.md" if r.inverse_of else None,
                "edge_count": rel_count.get(r.name, 0), "generated": gen, "status": "stable"}
        files[f"ontology/relations/{r.name}.md"] = _fm(meta, "\n".join(x for x in body if x is not None))
    files["ontology/classes/index.md"] = "# Classes\n\n" + "\n".join(
        f"* [{c.label or c.name}]({c.name}.md) - {_cell(c.description or 'Ontology class')[:160]}"
        for c in sorted(onto.classes, key=lambda c: c.name)) + "\n"
    files["ontology/relations/index.md"] = "# Relations\n\n" + "\n".join(
        f"* [{r.name}]({r.name}.md) - {r.domain} → {r.range}" for r in sorted(onto.relations, key=lambda r: r.name)) + "\n"
    files["ontology/index.md"] = ("# Ontology\n\n* [Classes](classes/index.md) - "
                                  f"{len(onto.classes)} classes with schema\n* [Relations](relations/index.md) - "
                                  f"{len(onto.relations)} relation types\n")

    # ── root index + log ────────────────────────────────────────────────────
    scope = " ".join(x for x in (product, version) if x)
    root = {"okf_version": OKF_VERSION}
    files["index.md"] = (f"---\n{yaml.safe_dump(root).strip()}\n---\n\n# {onto.name}"
                         f"{' — ' + scope if scope else ''}\n\n"
                         f"* [Ontology](ontology/index.md) - classes and relation types ({onto.name})\n"
                         f"* [Entities](entities/index.md) - {len(nodes)} reviewed entities, {len(edges)} relations\n"
                         "* [Log](log.md) - review history\n")
    events = s.scalars(select(AuditEvent).where(AuditEvent.workspace_id == ws)
                       .order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc()).limit(log_limit)).all()
    days: dict[str, list[str]] = defaultdict(list)
    for ev in events:
        day = (_iso(ev.created_at) or now or "")[:10]
        tgt = f" {ev.target_type} `{ev.target_id}`" if ev.target_id else ""
        days[day].append(f"* **{ev.action}** by {ev.actor}{tgt}")
    log = ["# Workspace Update Log", "", f"## {(now or '')[:10]}",
           f"* **Export**: OKF bundle generated by {PRODUCER}{' for ' + scope if scope else ''}."]
    for day in sorted(days, reverse=True):
        if day == (now or "")[:10]:
            log += days[day]
            continue
        log += ["", f"## {day}", *days[day]]
    files["log.md"] = "\n".join(log) + "\n"
    return files


def to_zip(files: dict[str, str], root: str = "okf") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for p, text in sorted(files.items()):
            z.writestr(f"{root}/{p}", text)
    return buf.getvalue()


def write_dir(files: dict[str, str], out: str | Path) -> int:
    out = Path(out)
    for p, text in files.items():
        f = out / p
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
    return len(files)


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Split an OKF file into (frontmatter, body); used by tests and validate()."""
    if not text.startswith("---\n"):
        return {}, text
    head, _, body = text[4:].partition("\n---\n")
    return yaml.safe_load(head) or {}, body


def validate(files: dict[str, str]) -> list[str]:
    """OKF v0.2 conformance (§11) plus link resolution. Returns a list of problems (empty = conformant)."""
    problems = []
    link = re.compile(r"\]\((/[^)#\s]+\.md)\)")
    for p, text in files.items():
        name = p.rsplit("/", 1)[-1]
        if name not in ("index.md", "log.md"):
            meta, _ = parse_frontmatter(text)
            if not str(meta.get("type") or "").strip():
                problems.append(f"{p}: missing type")
        for target in link.findall(text):
            if target.lstrip("/") not in files:
                problems.append(f"{p}: broken link {target}")
    return problems
