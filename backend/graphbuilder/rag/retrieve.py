"""Retrieval only: a question -> the chunks that best match it, from the right product/version index and the graph.

1 scope   product + version from the request, or detected in the question (catalog products, aliases, versions);
          no version -> latest; a version that is not indexed -> nearest older one. Up to `max_targets` indexes
          (version comparisons, cross-product questions).
2 search  hybrid search on each target index: BM25 + the index's OWN vectors (+ semantic ranker), filtered by scope.
3 graph   graph context with the hit chunk ids -> verified facts and the chunks that support them (strict scope).
4 fuse    weighted RRF of each index's order and the graph's order (GB_FUSION_INDEX_WEIGHT / _GRAPH_WEIGHT).
5 group   by parent topic; siblings fetched and put in chunk order; the hit chunks +- `window` neighbours, or the
          whole topic when it is short. At most `max_per_book` results from one book in the top k.

Nothing is generated: the response is a ranked list (chunk ids, parent id, breadcrumb, url, text, facts, reasons).
Azure AI Search and JSONL sources are supported (JSONL: BM25 over the file, for pilots and tests).
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import AliasChoices, BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import http_retry
from ..db import ExternalChunk, Workspace
from ..retrieval import bm25, rrf, tokens
from .sources import FieldMap, SourceDef, SourcesFile, _breadcrumb, _odata_str, _str, _Token, _values, meta_map

log = logging.getLogger(__name__)
_token = _Token()


class RetrieveError(ValueError):
    pass


# ── models ──────────────────────────────────────────────────────────────────
class Target(BaseModel):
    index: str
    product: str = ""
    version: str = ""
    workspace: str = ""


class Scope(BaseModel):
    targets: list[Target] = Field(default_factory=list)
    detected: dict[str, list[str]] = Field(default_factory=dict)   # what was found in the question
    notes: list[str] = Field(default_factory=list)
    ambiguous: bool = False
    candidates: list[str] = Field(default_factory=list)            # products to choose from when ambiguous


FIELD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(/[A-Za-z_][A-Za-z0-9_]*)?$")


def odata_filters(filters: dict[str, Any]) -> list[str]:
    """{field: value | [values]} -> safe OData clauses (values escaped, field names checked).
    A list matches any of its values; on a collection field use "field/any" as the key."""
    out: list[str] = []
    for field, val in filters.items():
        if not FIELD_RE.match(field):
            raise RetrieveError(f"invalid filter field '{field}'")
        vals = val if isinstance(val, list) else [val]
        if not vals:
            continue
        if any(not isinstance(v, (str, int, float, bool)) for v in vals):
            raise RetrieveError(f"filter '{field}': values must be strings, numbers or booleans")
        if field.endswith("/any"):
            base = field[:-4]
            strs = "|".join(str(v) for v in vals)
            out.append(f"{base}/any(x: search.in(x, {_odata_str(strs)}, '|'))")
        elif all(isinstance(v, str) for v in vals) and len(vals) > 1:
            out.append(f"search.in({field}, {_odata_str('|'.join(vals))}, '|')")
        else:
            out.append(" or ".join(f"{field} eq {_odata_str(v) if isinstance(v, str) else str(v).lower()}"
                                   for v in vals))
    return out


def check_odata(expr: str) -> str:
    """A raw OData filter from a trusted caller: must be balanced so it cannot escape the AND with the scope."""
    depth, quote = 0, False
    for ch in expr:
        if ch == "'":
            quote = not quote
        elif not quote and ch == "(":
            depth += 1
        elif not quote and ch == ")":
            depth -= 1
            if depth < 0:
                break
    if depth != 0 or quote:
        raise RetrieveError("filter: unbalanced parentheses or quotes")
    return expr


class RetrieveRequest(BaseModel):
    model_config = {"populate_by_name": True}

    question: str = Field(min_length=1, validation_alias=AliasChoices("question", "query"))
    product: str | None = None
    version: str | None = None
    indexes: list[str] = Field(default_factory=list, description="explicit index names (skip scope detection)")
    filters: dict[str, Any] = Field(default_factory=dict, description='extra filters, e.g. {"lang": "en", '
                                    '"access": ["public", "customer"], "application/any": ["Part"]}')
    filter: str = Field("", description="extra raw OData filter (ANDed with scope; must be balanced)")
    k: int = Field(8, ge=1, le=50, validation_alias=AliasChoices("k", "top_k"),
                   description="results (parent topics) to return")
    k_index: int = Field(50, ge=1, le=100, description="hits per index from hybrid search")
    window: int = Field(1, ge=0, le=5, description="neighbour chunks kept around each hit")
    whole_topic_max: int = Field(4, ge=0, le=50, description="return the whole topic when it has <= N chunks")
    max_per_book: int = Field(2, ge=0, le=50, description="0 = no cap")
    max_targets: int = Field(3, ge=1, le=10)
    use_graph: bool = True
    include_text: bool = True
    rerank: Literal["auto", "off", "semantic", "cohere"] | None = Field(
        None, description="final judge over index + graph chunks; default GB_RETRIEVE_RERANK (auto: cohere if set)")
    rerank_candidates: int | None = Field(None, ge=1, le=200, description="default GB_RETRIEVE_RERANK_CANDIDATES")

    @field_validator("filter")
    @classmethod
    def _balanced(cls, v: str) -> str:
        if v:
            try:
                check_odata(v)
            except RetrieveError as e:
                raise ValueError(str(e)) from e
        return v


class Result(BaseModel):
    rank: int
    score: float                       # reranker score when reranked, else the fused (RRF) score
    reasons: list[str]
    fused_score: float = 0.0
    rerank_score: float | None = None
    index: str
    product: str = ""
    version: str = ""
    workspace: str = ""
    parent_id: str = ""
    chunk_ids: list[str]
    hit_chunk_ids: list[str]
    breadcrumb: str = ""
    title: str = ""
    url: str = ""
    text: str = ""
    facts: list[str] = Field(default_factory=list)


class Coverage(BaseModel):
    """Does the documentation answer this question? Lets the chatbot say "not covered" instead of guessing."""

    answerable: Literal["yes", "partial", "no"] = "yes"
    reason: str = ""
    top_score: float | None = None          # best judge score (Cohere 0..1 or semantic 0..4); None without a judge
    threshold: float | None = None
    missing_terms: list[str] = Field(default_factory=list)   # specific terms from the question found in no result


class RetrieveResponse(BaseModel):
    scope: Scope
    results: list[Result]
    stats: dict[str, Any]
    coverage: Coverage = Field(default_factory=Coverage)


_ACRONYM_SKIP = {"HOW", "WHAT", "WHY", "THE", "AND", "FOR", "API", "UI", "PDF", "URL", "ID", "OK"}


def key_terms(question: str, product: str | None = None) -> list[str]:
    """Specific things a question names that an answer must mention: standards (ISO 13485, 21 CFR Part 11),
    quoted phrases, acronyms (FDA) and codes with digits (E1234). The product name is the scope, not a term."""
    from .metadata import _STD, _standard

    out: dict[str, str] = {}
    for m in _STD.findall(question):
        s = _standard(m)
        out[s.lower()] = s
    q = _STD.sub(" ", question)
    for m in re.findall(r"[\"“]([^\"”]{3,60})[\"”]", q):
        out[m.lower()] = m
    for m in re.findall(r"\b(?:[A-Z]{2,}[A-Z0-9-]*|[A-Za-z]+-?\d+[A-Za-z0-9-]*)\b", q):
        if m.upper() in _ACRONYM_SKIP or (product and m.lower() == product.lower()) or m.isdigit():
            continue
        out.setdefault(m.lower(), m)
    return list(out.values())


def assess_coverage(question: str, results: list[Result], judge: str, product: str | None = None,
                    with_text: bool = True) -> Coverage:
    from ..config import get_settings

    st = get_settings()
    if not results:
        return Coverage(answerable="no", reason="no matching chunks in the documentation")
    hay = " ".join(f"{r.title} {r.breadcrumb} {r.text} {' '.join(r.facts)}" for r in results).lower()
    missing = [t for t in (key_terms(question, product) if with_text else [])
               if re.search(rf"(?<![a-z0-9]){re.escape(t.lower())}(?![a-z0-9])", hay) is None]
    scores = [r.rerank_score for r in results if r.rerank_score is not None]
    top = max(scores) if scores else None
    thr = {"cohere": st.retrieve_min_score_cohere, "semantic": st.retrieve_min_score_semantic}.get(judge)
    if top is not None and thr is not None and top < thr:
        return Coverage(answerable="no", top_score=top, threshold=thr, missing_terms=missing,
                        reason=f"best match scores {top:.2f}, below {thr:.2f}: the documentation likely doesn't cover this")
    if missing:
        return Coverage(answerable="partial", top_score=top, threshold=thr, missing_terms=missing,
                        reason="not found in any returned chunk: " + ", ".join(missing))
    return Coverage(answerable="yes", top_score=top, threshold=thr)


# ── scope ───────────────────────────────────────────────────────────────────
def natural_key(v: str) -> list[tuple[int, Any]]:
    """'2406' < '2412', 'v14.1' < 'v14.10', 'c2' < 'c10' (numbers compare as numbers)."""
    return [(0, int(x)) if x.isdigit() else (1, x) for x in re.findall(r"\d+|[a-z]+", str(v).lower())]


def _mentions(text: str, name: str) -> bool:
    return bool(name) and re.search(rf"(?<![a-z0-9]){re.escape(name.lower())}(?![a-z0-9])", text) is not None


def resolve_scope(cfg: SourcesFile, question: str, product: str | None = None, version: str | None = None,
                  indexes: list[str] | None = None, max_targets: int = 3) -> Scope:
    enabled = [x for x in cfg.indexes if x.enabled]
    if indexes:
        try:
            srcs = [cfg.get(n) for n in indexes]
        except KeyError as e:
            raise RetrieveError(str(e)) from e
        return Scope(targets=[Target(index=x.name, product=x.product, version=x.version, workspace=x.ws)
                              for x in srcs[:max_targets]])
    products = sorted({x.product for x in enabled if x.product})
    lookup = {p.lower(): p for p in products}
    for p, al in cfg.aliases.items():
        for a in al:
            lookup.setdefault(a.lower(), p)
    q = question.lower()
    scope = Scope()
    if product:
        p = lookup.get(product.lower())
        if p is None:
            raise RetrieveError(f"unknown product '{product}' (catalog: {', '.join(products) or 'none'})")
        chosen = [p]
    else:
        chosen = list(dict.fromkeys(p for name, p in sorted(lookup.items(), key=lambda kv: -len(kv[0]))
                                    if _mentions(q, name)))
        if chosen:
            scope.detected["product"] = chosen
    if not chosen:
        if len(products) == 1:
            chosen = products
        elif not products:                        # catalog without products: every enabled index
            return Scope(targets=[Target(index=x.name, workspace=x.ws) for x in enabled[:max_targets]])
        else:
            return Scope(ambiguous=True, candidates=products,
                         notes=["no product in the question: pass `product` (or name it in the question)"])
    for p in chosen:
        idx = [x for x in enabled if x.product == p]
        versions = sorted({x.version for x in idx}, key=natural_key)
        if version:
            vs = [version] if version in versions else []
            if not vs:
                older = [v for v in versions if natural_key(v) <= natural_key(version)]
                if older:
                    vs = [older[-1]]
                    scope.notes.append(f"{p} {version} is not indexed: using {older[-1]}")
                else:
                    scope.notes.append(f"{p} {version} is not indexed and there is no older version")
        else:
            found = [v for v in versions if v and _mentions(q, v)]
            if found:
                scope.detected.setdefault("version", []).extend(found)
            vs = found or versions[-1:]
            if not found and versions and versions[-1]:
                scope.notes.append(f"no {p} version given: using the latest ({versions[-1]})")
        for v in vs:
            scope.targets += [Target(index=x.name, product=p, version=v, workspace=x.ws)
                              for x in idx if x.version == v]
    if len(scope.targets) > max_targets:
        scope.notes.append(f"{len(scope.targets)} indexes matched: searching the first {max_targets}")
        scope.targets = scope.targets[:max_targets]
    return scope


# ── index access (Azure AI Search, JSONL) ───────────────────────────────────
def _fields(cfg: SourcesFile, src: SourceDef) -> FieldMap:
    return src.fields or cfg.fields


def _select(cfg: SourcesFile, src: SourceDef) -> list[str]:
    f = _fields(cfg, src)
    mm = meta_map(cfg, src)
    return list(dict.fromkeys(f.select() + (list(mm.skip_if) if mm else [])))


def _skipped(doc: dict[str, Any], cfg: SourcesFile, src: SourceDef) -> bool:
    mm = meta_map(cfg, src)
    return bool(mm) and any(set(_values(doc.get(fld))) & set(bad) for fld, bad in mm.skip_if.items())


def _scope_filters(cfg: SourcesFile, src: SourceDef, t: Target) -> list[str]:
    f = _fields(cfg, src)
    out = [x for x in (src.filter, cfg.query_filter) if x]
    for fld, val in ((f.product, t.product), (f.version, t.version)):
        if fld and val:
            out.append(f"{fld} eq {_odata_str(val)}")
    return out


def _and(filters: list[str]) -> str:
    return " and ".join(f"({x})" for x in filters if x)


class Index:
    """One target index: hybrid search, siblings of a parent, documents by id."""

    def __init__(self, cfg: SourcesFile, src: SourceDef, target: Target, client: httpx.Client | None = None,
                 session: Session | None = None, extra: list[str] | None = None, match=None):
        if src.opensearch_index:
            raise RetrieveError(f"{src.name}: retrieve supports Azure AI Search and JSONL sources")
        self.cfg, self.src, self.t, self.f = cfg, src, target, _fields(cfg, src)
        self.client, self.s = client, session
        self.base = _scope_filters(cfg, src, target) + list(extra or [])
        self.match = match                    # JSONL only: python check for the request's `filters`

    # Azure plumbing
    def _post(self, body: dict[str, Any]) -> list[dict[str, Any]]:
        endpoint = (self.src.endpoint or self.cfg.endpoint).rstrip("/")
        key = os.environ.get(self.cfg.api_key_env, "") if self.cfg.api_key_env else ""
        headers = {"api-key": key} if key else _token.header()
        http = self.client or http_retry.shared_client(60)
        r = http_retry.post(http, f"{endpoint}/indexes/{self.src.index}/docs/search", attempts=2,
                            what=f"{self.src.index} search", params={"api-version": self.cfg.api_version},
                            json=body, headers=headers)
        r.raise_for_status()
        return [d for d in r.json().get("value", []) if not _skipped(d, self.cfg, self.src)]

    def _jsonl(self) -> list[dict[str, Any]]:
        p = Path(self.src.jsonl)
        docs = _load_jsonl(str(p), p.stat().st_mtime)
        f, t = self.f, self.t
        return [d for d in docs if not _skipped(d, self.cfg, self.src) and (self.match is None or self.match(d))
                and (not f.product or not t.product or _str(d.get(f.product)) == t.product)
                and (not f.version or not t.version or _str(d.get(f.version)) == t.version)]

    def search(self, question: str, k: int, qvec: list[float] | None) -> list[tuple[dict[str, Any], float]]:
        if self.src.jsonl:
            docs = {str(i): d for i, d in enumerate(self._jsonl())}
            toks = {i: tokens(f"{_str(d.get(self.f.title))} {_str(d.get(self.f.text))}") for i, d in docs.items()}
            sc = bm25(tokens(question), toks)
            top = sorted((x for x in sc.items() if x[1] > 0), key=lambda x: -x[1])[:k]
            return [(docs[i], s) for i, s in top]
        body: dict[str, Any] = {"search": question, "top": k, "select": ",".join(_select(self.cfg, self.src))}
        if self.base:
            body["filter"] = _and(self.base)
        if self.src.vector_field and (self.src.vectorizer or qvec):
            vq: dict[str, Any] = {"k": k, "fields": self.src.vector_field}
            vq.update({"kind": "text", "text": question} if self.src.vectorizer else {"kind": "vector", "vector": qvec})
            body["vectorQueries"] = [vq]
            body["vectorFilterMode"] = "preFilter"
        if self.src.semantic_config:
            body.update({"queryType": "semantic", "semanticConfiguration": self.src.semantic_config})
        return [(d, float(d.get("@search.rerankerScore") or d.get("@search.score") or 0)) for d in self._post(body)]

    def by_ids(self, ids: list[str]) -> list[dict[str, Any]]:
        ids = [i for i in dict.fromkeys(ids) if i]
        if not ids:
            return []
        if self.src.jsonl:
            want = set(ids)
            return [d for d in self._jsonl() if _str(d.get(self.f.id)) in want]
        out: list[dict[str, Any]] = []
        for i in range(0, len(ids), 100):
            part = ids[i:i + 100]
            flt = f"search.in({self.f.id}, {_odata_str('|'.join(part))}, '|')"
            out += self._post({"search": "*", "filter": _and([*self.base, flt]), "top": len(part),
                               "select": ",".join(_select(self.cfg, self.src))})
        return out

    def semantic(self, question: str, ids: list[str]) -> list[dict[str, Any]]:
        """Azure semantic ranker over given chunks only: the same 0-4 relevance scale for every chunk."""
        flt = f"search.in({self.f.id}, {_odata_str('|'.join(ids))}, '|')"
        return self._post({"search": "*", "semanticQuery": question, "queryType": "semantic",
                           "semanticConfiguration": self.src.semantic_config, "filter": _and([*self.base, flt]),
                           "top": len(ids), "select": ",".join(_select(self.cfg, self.src))})

    def siblings(self, parent: str) -> list[dict[str, Any]]:
        """All chunks of one parent topic, in chunk order."""
        if not parent or not self.f.parent:
            return []
        if self.src.jsonl:
            docs = [d for d in self._jsonl() if _str(d.get(self.f.parent)) == parent]
        else:
            try:
                docs = self._post({"search": "*", "top": 200, "select": ",".join(_select(self.cfg, self.src)),
                                   "filter": _and([*self.base, f"{self.f.parent} eq {_odata_str(parent)}"])})
            except httpx.HTTPStatusError as e:      # parent field not filterable: use the imported parent map
                if e.response.status_code != 400 or self.s is None:
                    raise
                ids = list(self.s.scalars(select(ExternalChunk.external_id).where(
                    ExternalChunk.source == self.src.name, ExternalChunk.parent_id == parent,
                    ExternalChunk.status == "active")))
                docs = self.by_ids(ids)
        return sorted(docs, key=lambda d: natural_key(_str(d.get(self.f.id))))


@lru_cache(maxsize=16)
def _load_jsonl(path: str, mtime: float) -> list[dict[str, Any]]:
    with open(path, encoding="utf-8") as fh:
        return [json.loads(ln) for ln in fh if ln.strip()]


# ── retrieve ────────────────────────────────────────────────────────────────
def _qvec(llm, question: str, srcs: list[SourceDef], stats: dict[str, Any]) -> list[float] | None:
    if llm is None or not any(x.vector_field and not x.vectorizer and not x.jsonl for x in srcs):
        return None
    try:
        got = llm.embed([question])       # must be the model the indexes were embedded with
        return got[0] if got else None
    except Exception as e:                 # embedding outage: keyword + semantic ranking still work
        stats["notes"].append(f"query embedding failed ({type(e).__name__}): keyword search only")
        return None


def retrieve(cfg: SourcesFile, req: RetrieveRequest, *, session: Session | None = None, store=None, llm=None,
             client: httpx.Client | None = None) -> RetrieveResponse:
    from ..config import get_settings

    st = get_settings()
    t0 = time.monotonic()
    stats: dict[str, Any] = {"notes": [], "ms": {}}
    scope = resolve_scope(cfg, req.question, req.product, req.version, req.indexes, req.max_targets)
    stats["ms"]["scope"] = round((time.monotonic() - t0) * 1000)
    if not scope.targets:
        return RetrieveResponse(scope=scope, results=[], stats=stats,
                                coverage=Coverage(answerable="no", reason="no index matches this product / version"))

    targets = [(t, cfg.get(t.index)) for t in scope.targets]
    extra = odata_filters(req.filters) + ([f"({req.filter})"] if req.filter else [])
    match = _matcher(req.filters) if req.filters else None
    if req.filter and any(src.jsonl for _, src in targets):
        stats["notes"].append("raw OData `filter` is ignored for JSONL sources (use `filters`)")
    idx = {t.index: Index(cfg, src, t, client, session, extra, match) for t, src in targets}
    qvec = _qvec(llm, req.question, [src for _, src in targets], stats)

    # 2 hybrid search per index
    t1 = time.monotonic()
    docs: dict[tuple[str, str], dict[str, Any]] = {}
    lists: list[list[tuple[str, str]]] = []
    weights: list[float] = []
    for t, _src in targets:
        f = idx[t.index].f
        hits = idx[t.index].search(req.question, req.k_index, qvec)
        ranked = []
        for d, _ in hits:
            key = (t.index, _str(d.get(f.id)))
            if key[1]:
                docs.setdefault(key, d)
                ranked.append(key)
        lists.append(ranked)
        weights.append(st.fusion_index_weight)
    stats["index_hits"] = sum(len(x) for x in lists)
    stats["ms"]["search"] = round((time.monotonic() - t1) * 1000)

    # 3 graph: facts + chunks that support them
    t2 = time.monotonic()
    facts_of: dict[tuple[str, str], list[str]] = {}
    graph_keys: set[tuple[str, str]] = set()
    stats["facts"] = 0
    if req.use_graph and session is not None and store is not None:
        from .context import ContextRequest, graph_context

        by_ws: dict[str, list[Target]] = {}
        for t, _ in targets:
            by_ws.setdefault(t.workspace, []).append(t)
        for ws, ts in by_ws.items():
            if session.get(Workspace, ws) is None:
                stats["notes"].append(f"workspace {ws} not built yet: index results only")
                continue
            names = {t.index for t in ts}
            for t in ts:
                given = [f"{i}:{c}" for lst in lists for (i, c) in lst[:20] if i == t.index]
                try:
                    ctx = graph_context(session, store, llm, ws, ContextRequest(
                        question=req.question, chunk_ids=given, product=t.product or None, version=t.version or None,
                        strict_scope=True, index_search=False, max_chunks=min(50, req.k * 3), max_facts=40))
                except Exception as e:     # graph outage must not break retrieval
                    stats["notes"].append(f"graph context failed for {ws} ({type(e).__name__})")
                    continue
                stats["facts"] += len(ctx.facts)
                votes: dict[tuple[str, str], int] = {}
                for fact in ctx.facts:
                    for c in fact.chunks:
                        facts_of.setdefault((c.index, c.chunk_id), []).append(fact.text)
                        votes[(c.index, c.chunk_id)] = votes.get((c.index, c.chunk_id), 0) + 1
                # graph order: chunks backing the most facts first, INCLUDING index hits (agreement counts twice
                # in the fusion), then the related chunks graph context found beyond the hits
                ranked = [k for k in sorted(votes, key=lambda k: -votes[k]) if k[0] in names]
                ranked += [k for k in ((c.index, c.chunk_id) for c in ctx.chunks)
                           if k[0] in names and k not in votes]
                graph_keys.update(ranked)
                lists.append(ranked)
                weights.append(st.fusion_graph_weight)
    stats["ms"]["graph"] = round((time.monotonic() - t2) * 1000)

    # 4 fuse
    fused = rrf([[f"{i}\x1f{c}" for i, c in lst] for lst in lists], weights=weights)
    order = sorted(fused.items(), key=lambda kv: -kv[1])
    index_keys = {k for lst in lists[:len(targets)] for k in lst}

    # parents for chunks that came only from the graph (no search document yet)
    missing: dict[str, list[str]] = {}
    for key, _ in order:
        i, c = key.split("\x1f", 1)
        if (i, c) not in docs:
            missing.setdefault(i, []).append(c)
    for i, ids in missing.items():
        for d in idx[i].by_ids(ids[:200]):
            docs.setdefault((i, _str(d.get(idx[i].f.id))), d)

    # 4b final judge: one reranker scores index and graph chunks against the question on one scale
    mode = req.rerank or st.retrieve_rerank
    if mode == "auto":
        from . import rerank as rr

        mode = "cohere" if rr.enabled() else "off"
    rscore: dict[str, float] = {}
    stats["rerank"] = mode
    if mode != "off" and order:
        t4 = time.monotonic()
        limit = req.rerank_candidates or st.retrieve_rerank_candidates
        cand = [k for k, _ in order if tuple(k.split("\x1f", 1)) in docs][:limit]
        try:
            rscore = _rerank(mode, req.question, cand, docs, idx, stats)
        except Exception as e:             # reranker down: keep the fused order
            stats["notes"].append(f"rerank ({mode}) failed ({type(e).__name__}): fused order kept")
            rscore = {}
        if rscore:
            first = sorted((k for k in cand if k in rscore), key=lambda k: -rscore[k])
            done = set(first)
            order = [(k, rscore[k]) for k in first] + [(k, s) for k, s in order if k not in done]
        stats["reranked"] = len(rscore)
        stats["ms"]["rerank"] = round((time.monotonic() - t4) * 1000)

    # 5 group by parent, cap per book
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for key, score in order:
        i, c = key.split("\x1f", 1)
        d = docs.get((i, c))
        if d is None:
            continue
        f = idx[i].f
        parent = _str(d.get(f.parent)) if f.parent else ""
        g = groups.setdefault((i, parent or f"\x00{c}"), {"index": i, "parent": parent, "score": score, "hits": [],
                                                           "reasons": set(), "doc": d})
        g["hits"].append(c)
        if (i, c) in index_keys:
            g["reasons"].add("index")
            g.setdefault("index_hits", []).append(c)
        if (i, c) in graph_keys:
            g["reasons"].add("graph")
    ranked_groups = list(groups.values())
    chosen, overflow, per_book = [], [], {}
    for g in ranked_groups:
        book = _breadcrumb(g["doc"], idx[g["index"]].f).split(" > ")[0]
        if req.max_per_book and book and per_book.get(book, 0) >= req.max_per_book:
            overflow.append(g)
            continue
        per_book[book] = per_book.get(book, 0) + 1
        chosen.append(g)
        if len(chosen) >= req.k:
            break
    chosen += overflow[: req.k - len(chosen)]

    # expand each parent to its sibling window
    t3 = time.monotonic()

    def expand(g: dict[str, Any]) -> list[dict[str, Any]]:
        if not req.include_text and req.window == 0:
            return []
        try:
            return idx[g["index"]].siblings(g["parent"]) if g["parent"] else []
        except Exception as e:
            stats["notes"].append(f"sibling fetch failed for {g['index']} ({type(e).__name__})")
            return []

    with ThreadPoolExecutor(max_workers=8) as pool:
        sibs = list(pool.map(expand, chosen))
    stats["ms"]["expand"] = round((time.monotonic() - t3) * 1000)

    results: list[Result] = []
    tmap = {t.index: t for t, _ in targets}
    for n, (g, sib) in enumerate(zip(chosen, sibs, strict=True), start=1):
        f = idx[g["index"]].f
        hits = g.get("index_hits") or g["hits"]       # window around what search found; graph-only otherwise
        if sib:
            ids = [_str(d.get(f.id)) for d in sib]
            pos = [ids.index(h) for h in hits if h in ids]
            if len(sib) <= req.whole_topic_max or not pos:
                keep = list(range(len(sib)))
            else:
                keep = sorted({j for p in pos for j in range(p - req.window, p + req.window + 1) if 0 <= j < len(sib)})
            parts = [sib[j] for j in keep]
        else:
            parts = sorted([docs[(g["index"], h)] for h in hits if (g["index"], h) in docs],
                           key=lambda d: natural_key(_str(d.get(f.id))))
        head = parts[0] if parts else g["doc"]
        t = tmap[g["index"]]
        chunk_ids = [_str(d.get(f.id)) for d in parts]
        facts = list(dict.fromkeys(x for h in g["hits"] for x in facts_of.get((g["index"], h), [])))
        head_key = f"{g['index']}\x1f{g['hits'][0]}"
        results.append(Result(
            rank=n, score=round(g["score"], 5), reasons=sorted(g["reasons"]), index=g["index"], product=t.product,
            fused_score=round(fused.get(head_key, 0.0), 5),
            rerank_score=round(rscore[head_key], 5) if head_key in rscore else None,
            version=t.version, workspace=t.workspace, parent_id=g["parent"], chunk_ids=chunk_ids,
            hit_chunk_ids=[h for h in hits if h in chunk_ids] or hits, breadcrumb=_breadcrumb(head, f),
            title=_str(head.get(f.title)) if f.title else "", url=_str(head.get(f.url)) if f.url else "",
            text="\n\n".join(_str(d.get(f.text)) for d in parts) if req.include_text else "", facts=facts[:10]))
    stats["results"] = len(results)
    stats["compare"] = _compare(order, index_keys, graph_keys, rscore, chosen)
    stats["ms"]["total"] = round((time.monotonic() - t0) * 1000)
    cov = assess_coverage(req.question, results, stats.get("rerank", "off") if rscore else "off", req.product,
                          with_text=req.include_text)
    return RetrieveResponse(scope=scope, results=results, stats=stats, coverage=cov)


def _rerank(mode: str, question: str, cand: list[str], docs: dict, idx: dict[str, Index],
            stats: dict[str, Any]) -> dict[str, float]:
    out: dict[str, float] = {}
    if mode == "cohere":
        from . import rerank as rr

        if not rr.enabled():
            stats["notes"].append("rerank=cohere needs GB_RERANK_URL and GB_RERANK_MODEL: fused order kept")
            return {}
        texts = []
        for k in cand:
            i, c = k.split("\x1f", 1)
            d, f = docs[(i, c)], idx[i].f
            crumb = _breadcrumb(d, f)
            texts.append(f"{crumb}\n{_str(d.get(f.text))}" if crumb else _str(d.get(f.text)))
        for j, score in rr.rerank(question, texts):
            if 0 <= j < len(cand):
                out[cand[j]] = score
        return out
    by_index: dict[str, list[str]] = {}
    for k in cand:
        i, c = k.split("\x1f", 1)
        by_index.setdefault(i, []).append(c)
    for i, ids in by_index.items():
        ix = idx[i]
        if ix.src.jsonl or not ix.src.semantic_config:
            stats["notes"].append(f"{i}: no semantic_config, semantic rerank skipped for its chunks")
            continue
        for p in range(0, len(ids), 50):
            for d in ix.semantic(question, ids[p:p + 50]):
                cid = _str(d.get(ix.f.id))
                if d.get("@search.rerankerScore") is not None:
                    out[f"{i}\x1f{cid}"] = float(d["@search.rerankerScore"])
    return out


def _compare(order, index_keys, graph_keys, rscore, chosen) -> dict[str, dict[str, Any]]:
    """Where the candidates came from and how they did: index only, graph only, both."""
    def label(k: tuple[str, str]) -> str:
        return "both" if k in index_keys and k in graph_keys else "index_only" if k in index_keys else "graph_only"

    out = {x: {"candidates": 0, "in_results": 0, "avg_rerank": None} for x in ("index_only", "graph_only", "both")}
    sums: dict[str, list[float]] = {x: [] for x in out}
    for key, _ in order:
        k = tuple(key.split("\x1f", 1))
        lab = label(k)
        out[lab]["candidates"] += 1
        if key in rscore:
            sums[lab].append(rscore[key])
    for g in chosen:
        for h in g["hits"]:
            out[label((g["index"], h))]["in_results"] += 1
    for lab, vals in sums.items():
        if vals:
            out[lab]["avg_rerank"] = round(sum(vals) / len(vals), 4)
    return out


def _matcher(filters: dict[str, Any]):
    def ok(d: dict[str, Any]) -> bool:
        for field, val in filters.items():
            vals = {str(v) for v in (val if isinstance(val, list) else [val])}
            have = set(_values(d.get(field[:-4] if field.endswith("/any") else field)))
            if not have & vals:
                return False
        return True
    return ok
