"""Entity resolution in three stages, and merges that can be undone.

Stage 1 (name rules)  : same normalised name / alias, word order, numerals, suffixes  -> score 1.0
Stage 2 (embeddings)  : cosine similarity inside small blocks (class + shared token / prefix / acronym)
Stage 3 (model)       : the doubtful pairs of stage 2 are judged by the LLM with evidence snippets

A merge keeps one node (the survivor), moves every edge, mention and candidate of the other node onto it and
stores a snapshot, so the merge can be taken back later.
"""

from __future__ import annotations

import importlib
import logging
import math
import os
import re
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import String, cast, func, select
from sqlalchemy.orm import Session

from ..db import Candidate, Chunk, ElementMention, EntityIndex, Job, audit, now
from ..graph.base import GraphEdge, GraphNode, GraphStore, Source, edge_id
from ..llm.base import LLM
from ..ontology.model import Ontology
from ..ontology.service import get_active
from ..pipeline.extract import class_root
from ..pipeline.normalize import normalize_name
from .models import STAGE_NUMBER, ResolutionMerge, ResolutionPair, ResolutionVerdict

log = logging.getLogger(__name__)

MAX_UNWIND = 25          # most later merges that an out-of-order undo will take back and re-apply
BIG_GROUP = 50           # stage 1: names shared by more entities than this are chained, not fully paired
WINDOW = 10              # stage 2: neighbours compared inside an oversized block (sorted by name)
EDGE_LIMIT = 100_000     # an entity with more edges than this is not merged automatically


class MergeError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# ── settings ─────────────────────────────────────────────────────────────────

def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


@dataclass
class ResolutionSettings:
    auto: float = 0.97                 # GB_RESOLUTION_AUTO: embedding similarity that merges without a person
    review: float = 0.85               # GB_RESOLUTION_REVIEW: lowest similarity that is worth a look
    model_automerge: bool = False      # GB_RESOLUTION_MODEL_AUTOMERGE: merge when the model is sure
    model_confidence: float = 0.8      # GB_RESOLUTION_MODEL_CONFIDENCE: how sure the model must be
    model_max_pairs: int = 200         # GB_RESOLUTION_MODEL_MAX_PAIRS: model calls per scan
    scan_limit: int = 20_000           # GB_RESOLUTION_SCAN_LIMIT: entities per scan
    max_block: int = 200               # GB_RESOLUTION_MAX_BLOCK: block size compared pair by pair


def get_resolution_settings() -> ResolutionSettings:
    return ResolutionSettings(
        auto=_env_float("GB_RESOLUTION_AUTO", 0.97),
        review=_env_float("GB_RESOLUTION_REVIEW", 0.85),
        model_automerge=os.environ.get("GB_RESOLUTION_MODEL_AUTOMERGE", "false").strip().lower() in ("1", "true", "yes"),
        model_confidence=_env_float("GB_RESOLUTION_MODEL_CONFIDENCE", 0.8),
        model_max_pairs=_env_int("GB_RESOLUTION_MODEL_MAX_PAIRS", 200),
        scan_limit=_env_int("GB_RESOLUTION_SCAN_LIMIT", 20_000),
        max_block=max(2, _env_int("GB_RESOLUTION_MAX_BLOCK", 200)),
    )


# ── stage 1: name keys ───────────────────────────────────────────────────────

CORPORATE_SUFFIXES = {"bv", "nv", "spa", "srl", "oy", "ab", "as", "kk", "pte", "pty", "sdn", "bhd", "lp", "se",
                      "group", "holdings", "holding"}
UNIT_SUFFIXES = {"dept", "department", "division", "div", "unit", "team"}
STOPWORDS = {"of", "the", "and", "for", "in", "on", "to", "a", "an"}
ALIAS_PROPERTIES = {"alias", "aliases", "aka", "alsoknownas", "synonym", "synonyms", "abbreviation", "acronym",
                    "shortname"}
_ROMAN = re.compile(r"^(x{0,3})(ix|iv|v?i{0,3})$")
_ROMAN_VALUES = {"i": 1, "v": 5, "x": 10}


def _roman(tok: str) -> int | None:
    """Value of a small roman numeral (1 to 39), or None."""
    if not tok or not _ROMAN.match(tok):
        return None
    total, prev = 0, 0
    for ch in reversed(tok):
        v = _ROMAN_VALUES[ch]
        total += -v if v < prev else v
        prev = max(prev, v)
    return total or None


def canonical_tokens(name: str) -> list[str]:
    """Normalised words of a name: digits without leading zeros, roman numerals as digits (not the first word),
    trailing corporate / unit suffixes dropped."""
    toks = normalize_name(name).split()
    out: list[str] = []
    for i, t in enumerate(toks):
        if t.isdigit():
            t = t.lstrip("0") or "0"
        elif i > 0 and (r := _roman(t)) is not None:
            t = str(r)
        out.append(t)
    while len(out) > 1 and out[-1] in CORPORATE_SUFFIXES | UNIT_SUFFIXES:
        out.pop()
    return out


def name_keys(name: str) -> dict[tuple[str, str], str]:
    """{(kind, key): explanation} for the cheap name variants of stage 1."""
    toks = canonical_tokens(name)
    canon = " ".join(toks)
    if len(canon) < 2:
        return {}
    keys = {("canon", canon): "same name after normalising case, punctuation, numerals and suffixes"}
    if len(toks) >= 2:
        keys[("order", " ".join(sorted(toks)))] = "same words in a different order"
    joined = "".join(toks)
    if len(joined) >= 4:
        keys[("joined", joined)] = "same name apart from spaces and punctuation"
    return keys


_KIND_RANK = {"canon": 0, "alias": 1, "order": 2, "joined": 3}


def _digits(name: str) -> frozenset[str]:
    """Words that carry a number ("11", "v2", "a320"): names that differ here are rarely the same thing."""
    return frozenset(t for t in canonical_tokens(name) if any(ch.isdigit() for ch in t))


# ── entities ─────────────────────────────────────────────────────────────────

@dataclass
class Entity:
    id: str
    class_name: str
    name: str
    aliases: list[str] = field(default_factory=list)
    properties: dict[str, Any] = field(default_factory=dict)
    embedding: list[float] | None = None
    search_text: str = ""


def _alias_values(node: GraphNode) -> list[str]:
    out = list(node.aliases)
    for k, v in node.properties.items():
        if re.sub(r"[^a-z]", "", k.lower()) not in ALIAS_PROPERTIES:
            continue
        vals = v if isinstance(v, list) else re.split(r"[;|]", v) if isinstance(v, str) else []
        out += [x.strip() for x in vals if isinstance(x, str) and x.strip()]
    return out


def classes_under(onto: Ontology, class_name: str) -> list[str]:
    return sorted({class_name} | {c.name for c in onto.classes if onto.is_a(c.name, class_name)})


def related(onto: Ontology, a: str, b: str) -> bool:
    """Same class, or one is an ancestor of the other."""
    return a == b or onto.is_a(a, b) or onto.is_a(b, a)


def load_entities(s: Session, store: GraphStore, onto: Ontology, ws: str, *, class_name: str | None,
                  limit: int) -> tuple[list[Entity], dict[str, EntityIndex]]:
    """Indexed entities of one workspace that are also in the graph (properties and aliases come from the graph)."""
    q = select(EntityIndex).where(EntityIndex.workspace_id == ws)
    if class_name:
        q = q.where(EntityIndex.class_name.in_(classes_under(onto, class_name)))
    rows = {r.id: r for r in s.scalars(q.order_by(EntityIndex.id).limit(limit))}
    ids = list(rows)
    out: list[Entity] = []
    for i in range(0, len(ids), 200):
        for n in store.get_nodes(ws, ids[i:i + 200]):
            r = rows[n.id]
            aliases = list(dict.fromkeys([*(r.aliases or []), *_alias_values(n)]))
            out.append(Entity(id=n.id, class_name=n.class_name, name=n.name, aliases=[a for a in aliases if a != n.name],
                              properties=dict(n.properties), embedding=r.embedding or None,
                              search_text=r.search_text or _search_text(n)))
    return out, rows


def _search_text(node: GraphNode) -> str:
    """Same recipe as the entity index (pipeline/review.py), so embeddings stay comparable."""
    return " ".join([node.name, *node.aliases, node.class_name, *[f"{k} {v}" for k, v in node.properties.items()]])


def mention_counts(s: Session, ws: str, ids: list[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    ids = list(dict.fromkeys(ids))
    for i in range(0, len(ids), 500):
        for eid, n in s.execute(select(ElementMention.element_id, func.count()).where(
                ElementMention.workspace_id == ws, ElementMention.element_id.in_(ids[i:i + 500])
        ).group_by(ElementMention.element_id)):
            out[eid] = n
    return out


def evidence_snippets(s: Session, ws: str, entity_id: str, name: str, k: int = 3) -> list[str]:
    """Up to `k` short text windows from the chunks an entity was extracted from."""
    texts = s.scalars(select(Chunk.text).join(ElementMention, ElementMention.chunk_id == Chunk.id).where(
        ElementMention.workspace_id == ws, ElementMention.element_id == entity_id).order_by(Chunk.id).limit(k)).all()
    out = []
    for t in texts:
        at = t.lower().find(name.lower()) if name else -1
        lo = max(at - 120, 0) if at >= 0 else 0
        hi = at + len(name) + 120 if at >= 0 else 240
        out.append(("…" if lo else "") + " ".join(t[lo:hi].split()) + ("…" if hi < len(t) else ""))
    return out


# ── pairs ────────────────────────────────────────────────────────────────────

@dataclass
class Found:
    a: Entity
    b: Entity
    stage: str
    score: float
    reason: str
    auto: bool = False


def pair_key(x: str, y: str) -> tuple[str, str]:
    return (x, y) if x <= y else (y, x)


def get_pair(s: Session, ws: str, x: str, y: str) -> ResolutionPair | None:
    a, b = pair_key(x, y)
    return s.scalars(select(ResolutionPair).where(ResolutionPair.workspace_id == ws, ResolutionPair.a_id == a,
                                                  ResolutionPair.b_id == b)).first()


def _record(s: Session, ws: str, f: Found, existing: dict[tuple[str, str], ResolutionPair]) -> ResolutionPair | None:
    """Store a found pair. Returns None when the pair was already decided (merged or different)."""
    a, b = (f.a, f.b) if f.a.id <= f.b.id else (f.b, f.a)
    row = existing.get((a.id, b.id))
    if row is None:
        row = ResolutionPair(workspace_id=ws, a_id=a.id, b_id=b.id, a_name=a.name, b_name=b.name, a_class=a.class_name,
                             b_class=b.class_name, stage=f.stage, score=round(f.score, 4), reason=f.reason,
                             status="proposed", model_verdict="")
        s.add(row)
        existing[(a.id, b.id)] = row
        return row
    if row.status in ("different", "merged"):
        return None
    if row.status == "rejected":                         # closed as superseded earlier, found again: reopen
        row.status, row.decided_by, row.decided_at, row.model_verdict, row.model_confidence = "proposed", "", None, "", None
        row.stage, row.score, row.reason = f.stage, round(f.score, 4), f.reason
    elif row.model_verdict == "" and STAGE_NUMBER[f.stage] and (
            STAGE_NUMBER[f.stage] < STAGE_NUMBER.get(row.stage, 9) or row.stage == "manual"):
        row.stage, row.score, row.reason = f.stage, round(f.score, 4), f.reason   # a stronger (earlier) stage wins
    row.a_name, row.b_name, row.a_class, row.b_class = a.name, b.name, a.class_name, b.class_name
    return row


def stage1(onto: Ontology, ents: list[Entity]) -> list[Found]:
    buckets: dict[tuple[str, str], list[tuple[int, str]]] = {}
    for i, e in enumerate(ents):
        for key in name_keys(e.name):
            buckets.setdefault(key, []).append((i, "name"))
        for al in e.aliases:
            for key in name_keys(al):
                if key[0] == "canon":                    # aliases match exactly (after normalising), not loosely
                    buckets.setdefault(key, []).append((i, "alias"))
    best: dict[tuple[int, int], tuple[int, str]] = {}
    for (kind, _), members in buckets.items():
        if len(members) < 2:
            continue
        if len(members) > BIG_GROUP:
            pairs = [(members[0], m) for m in members[1:]]
        else:
            pairs = [(members[x], members[y]) for x in range(len(members)) for y in range(x + 1, len(members))]
        for (i, via_i), (j, via_j) in pairs:
            if i == j or (via_i == "alias" and via_j == "alias"):
                continue                                 # two entities sharing only an alias prove nothing
            a, b = ents[i], ents[j]
            if not related(onto, a.class_name, b.class_name):
                continue
            if "alias" in (via_i, via_j):
                rank, why = _KIND_RANK["alias"], "the name of one is an alias of the other"
            elif kind == "canon":
                same = normalize_name(a.name) == normalize_name(b.name)
                rank, why = _KIND_RANK["canon"], ("same normalised name" if same else
                                                  "same name after normalising numerals and suffixes")
            else:
                rank, why = _KIND_RANK[kind], name_keys(a.name)[(kind, _)]
            k = (min(i, j), max(i, j))
            if k not in best or rank < best[k][0]:
                best[k] = (rank, why)
    return [Found(ents[i], ents[j], "name", 1.0, why, auto=True) for (i, j), (_, why) in sorted(best.items())]


def _unit(v: list[float]) -> list[float] | None:
    n = math.sqrt(sum(x * x for x in v))
    return [x / n for x in v] if n else None


def block_keys(onto: Ontology, e: Entity) -> set[tuple[str, str, str]]:
    """Blocks an entity is compared in: by class root, then shared word, 4-letter prefix or acronym."""
    root = class_root(onto, e.class_name)
    toks = canonical_tokens(e.name)
    joined = "".join(toks)
    keys = {(root, "t", t) for t in toks if len(t) >= 2 and t not in STOPWORDS}
    if joined:
        keys.add((root, "p", joined[:4]))
    words = [t for t in toks if t not in STOPWORDS]
    if len(words) >= 3:
        keys.add((root, "a", "".join(t[0] for t in words)))
    elif len(toks) == 1 and 2 <= len(joined) <= 6:
        keys.add((root, "a", joined))
    return keys


def stage2(onto: Ontology, ents: list[Entity], rows: dict[str, EntityIndex], llm: LLM | None, cfg: ResolutionSettings,
           skip: set[tuple[str, str]], stats: dict[str, Any]) -> list[Found]:
    """Embedding similarity inside blocks. `skip` holds pairs already found by stage 1."""
    notes: list[str] = stats.setdefault("notes", [])
    if llm is None:
        notes.append("stage 2 skipped: no LLM configured")
        return []
    missing = [e for e in ents if not e.embedding]
    try:
        for i in range(0, len(missing), 64):
            part = missing[i:i + 64]
            got = llm.embed([e.search_text for e in part])
            if not got:
                notes.append("stage 2 skipped: no embedding model configured (set GB_EMBEDDING_MODEL)")
                return []
            for e, v in zip(part, got, strict=False):
                e.embedding = list(v)
                if e.id in rows:
                    rows[e.id].embedding = list(v)       # kept in the entity index, so the next scan reuses it
    except Exception as ex:
        notes.append(f"stage 2 skipped: embeddings failed ({str(ex)[:200]})")
        return []
    stats["embedded"] = len(missing)
    vecs = {e.id: _unit(e.embedding) for e in ents if e.embedding}
    blocks: dict[tuple[str, str, str], list[int]] = {}
    for i, e in enumerate(ents):
        for k in block_keys(onto, e):
            blocks.setdefault(k, []).append(i)
    seen: set[tuple[int, int]] = set()
    out: list[Found] = []

    def compare(i: int, j: int) -> None:
        k = (i, j) if i < j else (j, i)
        if i == j or k in seen:
            return
        seen.add(k)
        a, b = ents[i], ents[j]
        va, vb = vecs.get(a.id), vecs.get(b.id)
        if va is None or vb is None or len(va) != len(vb) or pair_key(a.id, b.id) in skip:
            return
        if not related(onto, a.class_name, b.class_name):
            return
        score = sum(x * y for x, y in zip(va, vb, strict=True))
        if score < cfg.review:
            return
        auto, why = score >= cfg.auto, f"embedding similarity {score:.3f}"
        if auto and _digits(a.name) != _digits(b.name):
            auto, why = False, why + "; the numbers in the names differ, so a person or the model decides"
        out.append(Found(a, b, "embedding", score, why, auto=auto))

    oversized = 0
    for members in blocks.values():
        if len(members) < 2:
            continue
        if len(members) <= cfg.max_block:
            for x in range(len(members)):
                for y in range(x + 1, len(members)):
                    compare(members[x], members[y])
        else:                                            # too common a word: compare neighbours in name order only
            oversized += 1
            ordered = sorted(members, key=lambda m: normalize_name(ents[m].name))
            for x in range(len(ordered)):
                for y in range(x + 1, min(x + 1 + WINDOW, len(ordered))):
                    compare(ordered[x], ordered[y])
    stats["comparisons"] = len(seen)
    stats["blocks"] = len(blocks)
    if oversized:
        stats["oversized_blocks"] = oversized
    return sorted(out, key=lambda f: -f.score)


MODEL_SYSTEM = (
    "You decide whether two records in a knowledge graph describe the SAME real-world thing. Use the names, classes, "
    "properties and the evidence snippets. Different versions, parts, sections, sizes or years are DIFFERENT things. "
    "A parent and its subsidiary, or a product and its vendor, are DIFFERENT things. Answer with JSON: "
    "same (true/false), confidence (0 to 1), reason (one short sentence)."
)


def _describe(s: Session, ws: str, label: str, e: Entity) -> str:
    props = "; ".join(f"{k}: {str(v)[:120]}" for k, v in list(e.properties.items())[:12]) or "(none)"
    lines = [f"ENTITY {label}", f"name: {e.name}", f"class: {e.class_name}",
             f"aliases: {', '.join(e.aliases[:8]) or '(none)'}", f"properties: {props}", "evidence:"]
    snippets = evidence_snippets(s, ws, e.id, e.name)
    lines += [f"- {x}" for x in snippets] or ["- (no evidence text stored)"]
    return "\n".join(lines)


def stage3(s: Session, ws: str, llm: LLM | None, cfg: ResolutionSettings,
           doubtful: list[tuple[ResolutionPair, Found]], stats: dict[str, Any]) -> list[tuple[ResolutionPair, Found]]:
    """Ask the model about doubtful pairs. Returns the pairs the model is sure are the same."""
    notes: list[str] = stats.setdefault("notes", [])
    approved: list[tuple[ResolutionPair, Found]] = []
    if not doubtful:
        return approved
    if llm is None:
        notes.append("stage 3 skipped: no LLM configured")
        return approved
    if len(doubtful) > cfg.model_max_pairs:
        notes.append(f"stage 3 judged the {cfg.model_max_pairs} most similar of {len(doubtful)} doubtful pairs; "
                     "run the scan again for the rest")
    for row, f in doubtful[:cfg.model_max_pairs]:
        user = f"{_describe(s, ws, 'A', f.a)}\n\n{_describe(s, ws, 'B', f.b)}\n\nAre A and B the same thing?"
        try:
            v = llm.structured(MODEL_SYSTEM, user, ResolutionVerdict, purpose="resolution", workspace_id=ws)
        except Exception as ex:
            notes.append(f"stage 3 skipped: the model call failed ({str(ex)[:200]})")
            break
        stats["model_calls"] = stats.get("model_calls", 0) + 1
        row.model_confidence = round(v.confidence, 4)
        sure = v.confidence >= cfg.model_confidence
        if sure and v.same:
            row.stage, row.model_verdict = "model", "same"
            row.reason = f"model: {v.reason or 'same entity'} ({f.reason})"
            approved.append((row, f))
        elif sure:
            row.stage, row.model_verdict, row.status = "model", "different", "different"
            row.reason = f"model: {v.reason or 'different entities'} ({f.reason})"
            row.decided_by, row.decided_at = "system:model", now()
            stats["different"] = stats.get("different", 0) + 1
        else:
            row.model_verdict = "unsure"
            row.reason = f"{f.reason}; model unsure: {v.reason}".strip()
    return approved


def scan(s: Session, store: GraphStore, ws: str, actor: str, *, stages: list[int] | None = None,
         class_name: str | None = None, limit: int | None = None, auto_merge: bool = True,
         llm: LLM | None = None) -> dict[str, Any]:
    """Find duplicate entities in one workspace, merge the certain ones and queue the rest for review."""
    cfg = get_resolution_settings()
    want = set(stages or [1, 2, 3])
    _, onto = get_active(s, ws)
    ents, rows = load_entities(s, store, onto, ws, class_name=class_name, limit=min(limit or cfg.scan_limit, cfg.scan_limit))
    stats: dict[str, Any] = {"entities": len(ents), "stages": sorted(want), "found": {"name": 0, "embedding": 0},
                             "proposed": 0, "auto_merged": 0, "model_same": 0, "different": 0, "already_decided": 0,
                             "notes": []}
    if len(rows) >= cfg.scan_limit:
        stats["notes"].append(f"only the first {cfg.scan_limit} entities were scanned (GB_RESOLUTION_SCAN_LIMIT); "
                              "scan class by class for full coverage")
    existing = {(p.a_id, p.b_id): p for p in s.scalars(select(ResolutionPair).where(ResolutionPair.workspace_id == ws))}
    to_merge: list[tuple[ResolutionPair, Found]] = []
    skip: set[tuple[str, str]] = set()

    def keep(found: list[Found]) -> list[tuple[ResolutionPair, Found]]:
        out = []
        for f in found:
            row = _record(s, ws, f, existing)
            if row is None:
                stats["already_decided"] += 1
            else:
                out.append((row, f))
        return out

    if 1 in want:
        found = stage1(onto, ents)
        stats["found"]["name"] = len(found)
        skip = {pair_key(f.a.id, f.b.id) for f in found}
        to_merge += keep(found)
    if 2 in want:
        found = stage2(onto, ents, rows, llm, cfg, skip, stats)
        stats["found"]["embedding"] = len(found)
        kept = keep(found)
        to_merge += [(row, f) for row, f in kept if f.auto and row.model_verdict != "unsure"]
        doubtful = [(row, f) for row, f in kept if not f.auto and row.model_verdict == "" and row.status == "proposed"]
        if 3 in want:
            same = stage3(s, ws, llm, cfg, doubtful, stats)
            stats["model_same"] = len(same)
            if cfg.model_automerge:
                to_merge += same
    elif 3 in want:
        stats["notes"].append("stage 3 needs stage 2: the model only judges pairs the embeddings found doubtful")
    s.flush()
    s.commit()                                           # proposals are safe before any graph write starts

    if auto_merge:
        moved: dict[str, str] = {}                       # merged id -> survivor, for chains inside this scan

        def current(i: str) -> str:
            while i in moved:
                i = moved[i]
            return i

        for row, f in to_merge:
            a, b = current(f.a.id), current(f.b.id)
            if a == b or row.status != "proposed":
                continue
            try:
                m = merge_entities(s, store, ws, a, b, actor, stage=f.stage if row.stage != "model" else "model",
                                   score=f.score, reason=row.reason, onto=onto)
                s.commit()                               # graph and database move together, one merge at a time
            except MergeError as ex:
                s.rollback()
                stats["notes"].append(f"could not merge '{f.a.name}' and '{f.b.name}': {ex}")
                continue
            moved[m.merged_id] = m.survivor_id
            stats["auto_merged"] += 1
    stats["proposed"] = s.scalar(select(func.count()).select_from(ResolutionPair).where(
        ResolutionPair.workspace_id == ws, ResolutionPair.status == "proposed")) or 0
    audit(s, ws, actor, "resolution.scan", "workspace", ws, entities=stats["entities"], found=stats["found"],
          auto_merged=stats["auto_merged"], proposed=stats["proposed"])
    return stats


def run_scan_job(job: Job) -> dict[str, Any]:
    from ..db import session_scope
    from ..graph import get_graph_store
    from ..llm import get_llm

    p = job.params or {}
    with session_scope() as s:
        return scan(s, get_graph_store(), job.workspace_id, job.created_by or "system", stages=p.get("stages"),
                    class_name=p.get("class_name"), limit=p.get("limit"), auto_merge=p.get("auto_merge", True),
                    llm=get_llm())


# ── merge: graph side ────────────────────────────────────────────────────────

def _skey(x: Source) -> tuple[str, str]:
    return (x.candidate_id, x.evidence)


def _all_edges(store: GraphStore, ws: str, id_: str) -> list[GraphEdge]:
    """Every edge of a node, or a refusal when the node is too connected to be sure all of them were read."""
    sub = store.neighborhood(ws, [id_], depth=1, limit=EDGE_LIMIT)
    if len(sub.nodes) >= EDGE_LIMIT or len(sub.edges) >= EDGE_LIMIT:
        raise MergeError(f"entity {id_} has too many relations to merge or undo safely ({EDGE_LIMIT} or more)", 409)
    return sorted((e for e in sub.edges if id_ in (e.source, e.target)), key=lambda e: e.id)


def _capture(store: GraphStore, ws: str, ids: list[str]) -> dict[str, Any]:
    """Nodes and all their edges, as they are now (used to put the graph back if a merge fails half way)."""
    ids = list(dict.fromkeys(ids))
    nodes = {n.id: n for n in store.get_nodes(ws, ids)}
    edges: dict[str, GraphEdge] = {}
    for i in nodes:
        edges.update({e.id: e for e in _all_edges(store, ws, i)})
    return {"ids": ids, "nodes": nodes, "edges": edges}


def _restore(store: GraphStore, ws: str, cap: dict[str, Any]) -> bool:
    """Best effort: bring the captured nodes and edges back. Returns False when the graph could not be repaired."""
    try:
        now_ = _capture(store, ws, cap["ids"])
        if now_["nodes"] == cap["nodes"] and now_["edges"] == cap["edges"]:
            return True                                  # nothing was written before the failure
        for i in now_["nodes"]:
            store.delete_node(ws, i)
        for n in cap["nodes"].values():
            store.upsert_node(ws, n)
        for e in cap["edges"].values():
            try:
                store.upsert_edge(ws, e)
            except KeyError:
                continue
        return True
    except Exception:
        log.exception("resolution: could not restore the graph around %s in workspace %s; run 'rebuild graph'",
                      cap["ids"], ws)
        return False


def _graph_merge(store: GraphStore, ws: str, surv: GraphNode, gone: GraphNode) -> dict[str, Any]:
    """Fold `gone` into `surv` in the graph and return the snapshot needed to undo it."""
    gone_edges = _all_edges(store, ws, gone.id)
    surv_edges = {e.id: e for e in _all_edges(store, ws, surv.id)}
    added = {k: v for k, v in gone.properties.items() if k not in surv.properties}
    conflicts = {k: {"survivor": surv.properties[k], "merged": v} for k, v in gone.properties.items()
                 if k in surv.properties and surv.properties[k] != v}
    store.upsert_node(ws, GraphNode(id=surv.id, class_name=surv.class_name, name=gone.name, properties=added,
                                    aliases=list(gone.aliases), sources=list(gone.sources)))
    after = store.get_node(ws, surv.id)
    if after is None:  # pragma: no cover - the store just accepted the write
        raise MergeError("the survivor disappeared while merging", 409)
    had = {_skey(x) for x in surv.sources}
    records: list[dict[str, Any]] = []
    for old in gone_edges:
        if {old.source, old.target} == {surv.id, gone.id}:      # a relation between the two would point at itself
            records.append({"old": old.model_dump(), "kind": "dropped", "new_id": None, "before": None, "after": None})
            continue
        src = surv.id if old.source == gone.id else old.source
        tgt = surv.id if old.target == gone.id else old.target
        nid = edge_id(ws, src, old.relation, tgt)
        before = surv_edges.get(nid)
        new = store.upsert_edge(ws, GraphEdge(id=nid, source=src, target=tgt, relation=old.relation,
                                              view=before.view if before else old.view, confidence=old.confidence,
                                              sources=list(old.sources)))
        records.append({"old": old.model_dump(), "kind": "changed" if before else "created", "new_id": nid,
                        "before": before.model_dump() if before else None, "after": new.model_dump()})
    store.delete_node(ws, gone.id)
    return {
        "version": 1, "survivor_id": surv.id, "merged_id": gone.id,
        "survivor_before": surv.model_dump(), "survivor_after": after.model_dump(), "merged_node": gone.model_dump(),
        "edges": records, "properties_added": added, "conflicts": conflicts,
        "aliases_added": [a for a in after.aliases if a not in surv.aliases],
        "sources_added": [x.model_dump() for x in after.sources if _skey(x) not in had],
    }


def _graph_undo(store: GraphStore, ws: str, snap: dict[str, Any]) -> list[str]:
    """Take one merge back in the graph. Later, unrelated additions to the survivor are kept."""
    notes: list[str] = []
    before, after = GraphNode(**snap["survivor_before"]), GraphNode(**snap["survivor_after"])
    cur = store.get_node(ws, before.id)
    if cur is None:
        raise MergeError(f"'{before.name}' is no longer in the graph, so the merge cannot be undone", 409)
    cur_edges = {e.id: e for e in _all_edges(store, ws, before.id)}
    for rec in snap["edges"]:
        if rec["kind"] == "dropped" or rec["new_id"] not in cur_edges:
            continue
        now_e, old = cur_edges[rec["new_id"]], GraphEdge(**rec["old"])
        was = GraphEdge(**rec["before"]) if rec["before"] else None
        if now_e == GraphEdge(**rec["after"]):
            if was is None:
                store.delete_edge(ws, now_e.id)
            else:
                store.replace_edge(ws, was)
            continue
        # the edge gained provenance after the merge: take away only what this merge brought
        keep_keys = {_skey(x) for x in was.sources} if was else set()
        brought = {_skey(x) for x in old.sources} - keep_keys
        left = [x for x in now_e.sources if _skey(x) not in brought]
        if was is None and not left:
            store.delete_edge(ws, now_e.id)
        else:
            store.replace_edge(ws, now_e.model_copy(update={"sources": left}))
            notes.append(f"relation {now_e.relation} ({now_e.id}) changed after the merge; its later evidence was kept")
    if cur == after:
        target = before
    else:                                                # the survivor changed since: remove only this merge's part
        gone_alias = set(snap["aliases_added"])
        brought = {_skey(Source(**x)) for x in snap["sources_added"]}
        sources = [x for x in cur.sources if _skey(x) not in brought]
        have = {_skey(x) for x in sources}
        sources = [x for x in before.sources if _skey(x) not in have] + sources
        target = cur.model_copy(update={
            "aliases": [a for a in cur.aliases if a not in gone_alias],
            "properties": {k: v for k, v in cur.properties.items()
                           if not (k in snap["properties_added"] and snap["properties_added"][k] == v)},
            "sources": sources,
        })
        notes.append(f"'{cur.name}' changed after the merge; its later additions were kept")
    if target != cur:
        store.replace_node(ws, target)
    gone = GraphNode(**snap["merged_node"])
    if store.get_node(ws, gone.id) is not None:
        notes.append(f"'{gone.name}' was created again after the merge; the restored data was added to it")
    store.upsert_node(ws, gone)
    for rec in snap["edges"]:
        try:
            store.upsert_edge(ws, GraphEdge(**rec["old"]))
        except KeyError:
            notes.append(f"relation {rec['old']['relation']} ({rec['old']['id']}) was not restored: "
                         "its other entity no longer exists")
    return notes


# ── merge: database side ─────────────────────────────────────────────────────

def _index_dump(r: EntityIndex) -> dict[str, Any]:
    return {"id": r.id, "workspace_id": r.workspace_id, "class_name": r.class_name, "name": r.name, "norm": r.norm,
            "aliases": list(r.aliases or []), "search_text": r.search_text, "embedding": r.embedding}


def _repoint_mentions(s: Session, ws: str, old: str, new: str) -> list[dict[str, Any]]:
    out = []
    rows = s.scalars(select(ElementMention).where(ElementMention.workspace_id == ws,
                                                  ElementMention.element_id == old)).all()
    for r in rows:
        target = s.get(ElementMention, (new, r.chunk_id))
        out.append({"old": old, "new": new, "chunk_id": r.chunk_id, "verified": bool(r.verified),
                    "collided": target is not None, "target_verified": bool(target.verified) if target else None})
        if target is not None:
            target.verified = bool(target.verified or r.verified)
        else:
            s.add(ElementMention(element_id=new, chunk_id=r.chunk_id, workspace_id=ws, verified=r.verified))
        s.delete(r)
    return out


def _db_merge(s: Session, ws: str, snap: dict[str, Any]) -> dict[str, Any]:
    surv_id, gone_id = snap["survivor_id"], snap["merged_id"]
    after = GraphNode(**snap["survivor_after"])
    out: dict[str, Any] = {"index_merged": None, "index_survivor_before": None, "index_survivor_after": None,
                           "mentions": [], "candidates": [], "pairs": []}
    # entity index
    gone_row = s.get(EntityIndex, gone_id)
    if gone_row is not None:
        out["index_merged"] = _index_dump(gone_row)
        s.delete(gone_row)
    surv_row = s.get(EntityIndex, surv_id)
    if surv_row is not None:
        out["index_survivor_before"] = {"aliases": list(surv_row.aliases or []), "search_text": surv_row.search_text}
        surv_row.aliases, surv_row.search_text = list(after.aliases), _search_text(after)
        out["index_survivor_after"] = {"aliases": list(after.aliases), "search_text": surv_row.search_text}
    # mentions: of the entity, and of every relation that got a new id
    moved = {gone_id: surv_id} | {r["old"]["id"]: r["new_id"] for r in snap["edges"] if r["new_id"]}
    for old, new in moved.items():
        out["mentions"] += _repoint_mentions(s, ws, old, new)
    # candidates: entity facts, approved relations (by edge id) and pending relations that name the merged entity
    for c in s.scalars(select(Candidate).where(Candidate.workspace_id == ws, Candidate.kind == "entity",
                                               Candidate.entity_id == gone_id)):
        out["candidates"].append({"id": c.id, "entity_id": c.entity_id})
        c.entity_id = surv_id
    rels: dict[str, Candidate] = {}
    edge_ids = [k for k in moved if k != gone_id]
    for i in range(0, len(edge_ids), 500):
        for c in s.scalars(select(Candidate).where(Candidate.workspace_id == ws, Candidate.kind == "relation",
                                                   Candidate.entity_id.in_(edge_ids[i:i + 500]))):
            rels[c.id] = c
    for c in s.scalars(select(Candidate).where(Candidate.workspace_id == ws, Candidate.kind == "relation",
                                               Candidate.status == "pending",
                                               cast(Candidate.payload, String).like(f"%{gone_id}%"))):
        rels[c.id] = c
    for c in rels.values():
        p = c.payload or {}
        src, tgt = (p.get("source") or {}).get("entity_id"), (p.get("target") or {}).get("entity_id")
        if gone_id not in (src, tgt) or {src, tgt} == {surv_id, gone_id}:
            continue
        nsrc, ntgt = (surv_id if src == gone_id else src), (surv_id if tgt == gone_id else tgt)
        out["candidates"].append({"id": c.id, "entity_id": c.entity_id, "source_id": src, "target_id": tgt})
        c.payload = {**p, "source": {**p["source"], "entity_id": nsrc}, "target": {**p["target"], "entity_id": ntgt}}
        c.entity_id = edge_id(ws, nsrc, p.get("relation", ""), ntgt)
    # open proposals about the merged entity now concern the survivor
    for pr in s.scalars(select(ResolutionPair).where(
            ResolutionPair.workspace_id == ws, ResolutionPair.status == "proposed",
            (ResolutionPair.a_id == gone_id) | (ResolutionPair.b_id == gone_id))).all():
        other = pr.b_id if pr.a_id == gone_id else pr.a_id
        if other == surv_id:
            continue
        rec = {"id": pr.id, "a_id": pr.a_id, "b_id": pr.b_id, "a_name": pr.a_name, "b_name": pr.b_name,
               "a_class": pr.a_class, "b_class": pr.b_class, "reason": pr.reason}
        out["pairs"].append(rec)
        if get_pair(s, ws, surv_id, other) is not None:
            pr.status, pr.decided_by, pr.decided_at = "rejected", "system:merge", now()
            pr.reason = f"superseded: '{snap['merged_node']['name']}' was merged into '{after.name}'. {pr.reason}"
            continue
        other_name, other_class = (pr.b_name, pr.b_class) if pr.a_id == gone_id else (pr.a_name, pr.a_class)
        a, b = pair_key(surv_id, other)
        pr.a_id, pr.b_id = a, b
        pr.a_name, pr.b_name = (after.name, other_name) if a == surv_id else (other_name, after.name)
        pr.a_class, pr.b_class = (after.class_name, other_class) if a == surv_id else (other_class, after.class_name)
    s.flush()
    return out


def _db_undo(s: Session, ws: str, snap: dict[str, Any], store: GraphStore) -> None:
    surv_id, gone_id = snap["survivor_id"], snap["merged_id"]
    db = snap.get("db") or {}
    surv_row = s.get(EntityIndex, surv_id)
    if surv_row is not None and db.get("index_survivor_before"):
        was, then = db["index_survivor_before"], db["index_survivor_after"]
        if list(surv_row.aliases or []) == then["aliases"] and surv_row.search_text == then["search_text"]:
            surv_row.aliases, surv_row.search_text = was["aliases"], was["search_text"]
        else:
            node = store.get_node(ws, surv_id)
            if node is not None:
                surv_row.aliases, surv_row.search_text = list(node.aliases), _search_text(node)
    if db.get("index_merged") and s.get(EntityIndex, gone_id) is None:
        s.add(EntityIndex(**db["index_merged"]))
    for rec in reversed(db.get("mentions") or []):
        target = s.get(ElementMention, (rec["new"], rec["chunk_id"]))
        if target is not None:
            if rec["collided"]:
                target.verified = bool(rec["target_verified"])
            else:
                s.delete(target)
        if s.get(ElementMention, (rec["old"], rec["chunk_id"])) is None:
            s.add(ElementMention(element_id=rec["old"], chunk_id=rec["chunk_id"], workspace_id=ws,
                                 verified=rec["verified"]))
    for rec in db.get("candidates") or []:
        c = s.get(Candidate, rec["id"])
        if c is None:
            continue
        c.entity_id = rec["entity_id"]
        if "source_id" in rec:
            p = c.payload or {}
            c.payload = {**p, "source": {**p["source"], "entity_id": rec["source_id"]},
                         "target": {**p["target"], "entity_id": rec["target_id"]}}
    for rec in db.get("pairs") or []:
        pr = s.get(ResolutionPair, rec["id"])
        if pr is None or pr.status not in ("proposed", "rejected") or get_pair(s, ws, rec["a_id"], rec["b_id"]) not in (None, pr):
            continue
        if pr.status == "rejected" and pr.decided_by != "system:merge":
            continue
        for k in ("a_id", "b_id", "a_name", "b_name", "a_class", "b_class", "reason"):
            setattr(pr, k, rec[k])
        pr.status, pr.decided_by, pr.decided_at = "proposed", "", None
    s.flush()


# ── merge / undo ─────────────────────────────────────────────────────────────

def _ledger(s: Session, ws: str, actor: str, action: str, survivor_id: str, before: Any, after: Any, note: str) -> None:
    """Decision ledger of the temporal module, when that module is installed."""
    try:
        temporal = importlib.import_module("graphbuilder.temporal.service")
    except ImportError:
        return
    fn = getattr(temporal, "ledger_append", None)
    if fn is None:
        return
    try:
        with s.begin_nested():
            fn(s, ws, actor, action, "entity", survivor_id, before=before, after=after, note=note)
    except Exception:
        log.warning("resolution: ledger entry for %s %s failed", action, survivor_id, exc_info=True)


def _brief(node: dict[str, Any]) -> dict[str, Any]:
    return {"id": node["id"], "name": node["name"], "class_name": node["class_name"], "aliases": node["aliases"]}


def choose_survivor(s: Session, ws: str, a: GraphNode, b: GraphNode) -> GraphNode:
    """More mentions wins, then the longer name, then the smaller id (so the choice is repeatable)."""
    n = mention_counts(s, ws, [a.id, b.id])
    return sorted([a, b], key=lambda x: (-n.get(x.id, 0), -len(x.name), x.id))[0]


def _next_seq(s: Session, ws: str) -> int:
    return (s.scalar(select(func.max(ResolutionMerge.seq)).where(ResolutionMerge.workspace_id == ws)) or 0) + 1


def merge_entities(s: Session, store: GraphStore, ws: str, a_id: str, b_id: str, actor: str, *,
                   survivor_id: str | None = None, stage: str = "manual", score: float = 1.0, reason: str = "",
                   onto: Ontology | None = None) -> ResolutionMerge:
    """Merge two entities of one workspace. Graph first, then the database inside one savepoint: when the graph
    write fails the graph is put back and the database is not touched."""
    if a_id == b_id:
        raise MergeError("an entity cannot be merged with itself", 400)
    if survivor_id is not None and survivor_id not in (a_id, b_id):
        raise MergeError("survivor_id must be one of the two entities", 400)
    nodes = {n.id: n for n in store.get_nodes(ws, [a_id, b_id])}
    for i in (a_id, b_id):
        if i not in nodes:
            raise MergeError(f"entity {i} is not in the graph of this workspace", 404)
    if onto is None:
        _, onto = get_active(s, ws)
    a, b = nodes[a_id], nodes[b_id]
    if not related(onto, a.class_name, b.class_name):
        raise MergeError(f"'{a.name}' is a {a.class_name} and '{b.name}' is a {b.class_name}: only entities of the same "
                         "class, or of a class and its subclass, can be merged", 409)
    surv = nodes[survivor_id] if survivor_id else choose_survivor(s, ws, a, b)
    gone = b if surv.id == a.id else a
    cap = _capture(store, ws, [surv.id, gone.id])
    try:
        snap = _graph_merge(store, ws, surv, gone)
    except MergeError:
        raise
    except Exception as ex:
        ok = _restore(store, ws, cap)
        raise MergeError("the graph store failed during the merge; " + (
            "nothing was changed" if ok else "the graph may be inconsistent, run 'rebuild graph'") + f" ({ex})", 502) from ex
    try:
        with s.begin_nested():
            snap["db"] = _db_merge(s, ws, snap)
            pair = get_pair(s, ws, a_id, b_id)
            if pair is None:
                x, y = (a, b) if a.id <= b.id else (b, a)
                pair = ResolutionPair(workspace_id=ws, a_id=x.id, b_id=y.id, a_name=x.name, b_name=y.name,
                                      a_class=x.class_name, b_class=y.class_name, stage=stage, score=round(score, 4),
                                      reason=reason or "merged by hand", model_verdict="")
                s.add(pair)
                s.flush()
            merge = ResolutionMerge(workspace_id=ws, seq=_next_seq(s, ws), survivor_id=surv.id, merged_id=gone.id,
                                    survivor_name=surv.name, merged_name=gone.name, pair_id=pair.id, stage=stage,
                                    snapshot=snap, actor=actor)
            s.add(merge)
            s.flush()
            pair.status, pair.decided_by, pair.decided_at, pair.merge_id = "merged", actor, now(), merge.id
            audit(s, ws, actor, "resolution.merge", "entity", surv.id, merged_id=gone.id, merge_id=merge.id,
                  stage=stage, score=round(score, 4), conflicts=sorted(snap["conflicts"]))
    except Exception as ex:
        _restore(store, ws, cap)
        raise MergeError(f"the merge could not be saved, nothing was changed ({ex})", 500) from ex
    _ledger(s, ws, actor, "merge", surv.id, {"survivor": _brief(snap["survivor_before"]), "merged": _brief(snap["merged_node"])},
            {"survivor": _brief(snap["survivor_after"]), "merge_id": merge.id},
            f"merged '{gone.name}' into '{surv.name}' ({stage}; merge {merge.id})")
    return merge


def _footprint(m: ResolutionMerge) -> set[str]:
    ids = {m.survivor_id, m.merged_id}
    for rec in (m.snapshot or {}).get("edges") or []:
        ids |= {rec["old"]["source"], rec["old"]["target"]}
    return ids


def undo_merge(s: Session, store: GraphStore, ws: str, merge: ResolutionMerge, actor: str) -> dict[str, Any]:
    """Take a merge back. Later merges that touch the same entities are taken back first and applied again
    afterwards, so merges can be undone in any order; only a survivor that was itself merged away blocks."""
    if merge.status != "active":
        raise MergeError("this merge was already undone", 409)
    later = s.scalars(select(ResolutionMerge).where(
        ResolutionMerge.workspace_id == ws, ResolutionMerge.status == "active", ResolutionMerge.seq > merge.seq
    ).order_by(ResolutionMerge.seq)).all()
    for y in later:
        if y.merged_id == merge.survivor_id:
            raise MergeError(f"'{merge.survivor_name}' was itself merged into '{y.survivor_name}' later; "
                             f"undo that merge first (merge {y.id})", 409)
    touched, deps = _footprint(merge), []
    for y in later:
        if {y.survivor_id, y.merged_id} & touched:
            deps.append(y)
            touched |= _footprint(y)
    if len(deps) > MAX_UNWIND:
        raise MergeError(f"{len(deps)} later merges build on this one; undo the most recent of them first "
                         f"(merge {deps[-1].id})", 409)
    region = [i for m in [merge, *deps] for i in (m.survivor_id, m.merged_id)]
    cap = _capture(store, ws, region)
    notes: list[str] = []
    try:
        with s.begin_nested():
            for y in reversed(deps):
                _graph_undo(store, ws, y.snapshot)
                _db_undo(s, ws, y.snapshot, store)
            notes = _graph_undo(store, ws, merge.snapshot)
            _db_undo(s, ws, merge.snapshot, store)
            for y in deps:                               # apply the later merges again on the restored graph
                surv, gone = store.get_node(ws, y.survivor_id), store.get_node(ws, y.merged_id)
                if surv is None or gone is None:
                    raise MergeError(f"merge {y.id} could not be applied again", 409)
                snap = _graph_merge(store, ws, surv, gone)
                snap["db"] = _db_merge(s, ws, snap)
                y.snapshot = snap
            merge.status, merge.undone_by, merge.undone_at = "undone", actor, now()
            pair = s.get(ResolutionPair, merge.pair_id) if merge.pair_id else None
            if pair is not None:                         # a person took it back: never propose this pair again
                pair.status, pair.decided_by, pair.decided_at, pair.merge_id = "different", actor, now(), None
                pair.reason = f"merge undone by {actor}. {pair.reason}"[:2000]
            audit(s, ws, actor, "resolution.undo", "entity", merge.survivor_id, merged_id=merge.merged_id,
                  merge_id=merge.id, reapplied=[y.id for y in deps])
    except Exception as ex:
        ok = _restore(store, ws, cap)
        if isinstance(ex, MergeError):
            raise
        raise MergeError("the undo failed; " + ("nothing was changed" if ok else
                                                "the graph may be inconsistent, run 'rebuild graph'") + f" ({ex})", 502) from ex
    snap = merge.snapshot
    _ledger(s, ws, actor, "unmerge", merge.survivor_id, {"survivor": _brief(snap["survivor_after"]), "merge_id": merge.id},
            {"survivor": _brief(snap["survivor_before"]), "merged": _brief(snap["merged_node"])},
            f"split '{merge.merged_name}' from '{merge.survivor_name}' again (merge {merge.id})")
    return {"merge_id": merge.id, "status": "undone", "survivor_id": merge.survivor_id, "restored_id": merge.merged_id,
            "reapplied": [y.id for y in deps], "notes": notes}


# ── views ────────────────────────────────────────────────────────────────────

def pair_views(s: Session, ws: str, pairs: list[ResolutionPair], *, evidence: bool = True) -> list[dict[str, Any]]:
    ids = [i for p in pairs for i in (p.a_id, p.b_id)]
    counts = mention_counts(s, ws, ids)
    alive: set[str] = set()
    for i in range(0, len(ids), 500):
        alive |= set(s.scalars(select(EntityIndex.id).where(EntityIndex.workspace_id == ws,
                                                            EntityIndex.id.in_(ids[i:i + 500]))))

    def side(i: str, name: str, cls: str) -> dict[str, Any]:
        return {"id": i, "name": name, "class_name": cls, "mentions": counts.get(i, 0), "exists": i in alive,
                "evidence": evidence_snippets(s, ws, i, name) if evidence else []}

    return [{
        "id": p.id, "a": side(p.a_id, p.a_name, p.a_class), "b": side(p.b_id, p.b_name, p.b_class),
        "stage": p.stage, "stage_number": STAGE_NUMBER.get(p.stage, 0), "score": p.score, "status": p.status,
        "reason": p.reason, "model_verdict": p.model_verdict, "model_confidence": p.model_confidence,
        "model_approved": p.model_verdict == "same", "merge_id": p.merge_id, "decided_by": p.decided_by,
        "decided_at": p.decided_at.isoformat() if p.decided_at else None, "created_at": p.created_at.isoformat(),
    } for p in pairs]


def merge_view(m: ResolutionMerge, *, detail: bool = False) -> dict[str, Any]:
    snap = m.snapshot or {}
    out = {
        "id": m.id, "seq": m.seq, "survivor_id": m.survivor_id, "survivor_name": m.survivor_name,
        "merged_id": m.merged_id, "merged_name": m.merged_name, "pair_id": m.pair_id, "stage": m.stage,
        "status": m.status, "actor": m.actor, "at": m.at.isoformat(), "undone_by": m.undone_by,
        "undone_at": m.undone_at.isoformat() if m.undone_at else None,
        "edges_moved": sum(1 for r in snap.get("edges") or [] if r["kind"] != "dropped"),
        "edges_dropped": sum(1 for r in snap.get("edges") or [] if r["kind"] == "dropped"),
        "aliases_added": snap.get("aliases_added") or [], "conflicts": snap.get("conflicts") or {},
        "mentions_moved": len((snap.get("db") or {}).get("mentions") or []),
    }
    if detail:
        out["snapshot"] = snap
    return out


def summary(s: Session, ws: str) -> dict[str, Any]:
    cfg = get_resolution_settings()
    by_status = {k: 0 for k in ("proposed", "merged", "rejected", "different")}
    for st, n in s.execute(select(ResolutionPair.status, func.count()).where(ResolutionPair.workspace_id == ws)
                           .group_by(ResolutionPair.status)):
        by_status[st] = n
    by_stage = {k: 0 for k in ("name", "embedding", "model", "manual")}
    for st, n in s.execute(select(ResolutionPair.stage, func.count()).where(
            ResolutionPair.workspace_id == ws, ResolutionPair.status == "proposed").group_by(ResolutionPair.stage)):
        by_stage[st] = n
    merges = {"active": 0, "undone": 0}
    for st, n in s.execute(select(ResolutionMerge.status, func.count()).where(ResolutionMerge.workspace_id == ws)
                           .group_by(ResolutionMerge.status)):
        merges[st] = n
    job = s.scalars(select(Job).where(Job.workspace_id == ws, Job.kind == "resolution_scan")
                    .order_by(Job.created_at.desc()).limit(1)).first()
    return {
        "pairs": by_status, "proposed_by_stage": by_stage, "merges": merges,
        "model_approved_waiting": s.scalar(select(func.count()).select_from(ResolutionPair).where(
            ResolutionPair.workspace_id == ws, ResolutionPair.status == "proposed",
            ResolutionPair.model_verdict == "same")) or 0,
        "last_scan": None if job is None else {"job_id": job.id, "status": job.status, "at": job.created_at.isoformat(),
                                               "result": job.result or {}},
        "settings": {"auto": cfg.auto, "review": cfg.review, "model_automerge": cfg.model_automerge,
                     "model_confidence": cfg.model_confidence},
    }
