"""Preflight: check an index against rag-sources.yaml before importing anything.

Reads the index definition (when the credentials allow it) and a handful of documents, then reports what would
break or surprise during a sync: missing or non-retrievable fields, a key that can't be used for paging, metadata
values that look like lists, skip rules that never match, vector field problems, ontology clashes, and a preview
of the graph facts the metadata mapping would create. Nothing is written.
"""

from __future__ import annotations

import os
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field

from .. import http_retry
from ..ontology.model import Ontology
from .sources import (
    MetadataMap,
    SourceDef,
    SourcesFile,
    _os_auth,
    _str,
    _Token,
    _values,
    meta_map,
    select_fields,
    to_record,
)

Status = Literal["ok", "warn", "fail"]
_RANK = {"ok": 0, "warn": 1, "fail": 2}
_SEPS = (";", "|", ",")


class Check(BaseModel):
    name: str
    status: Status
    detail: str


class PreflightResult(BaseModel):
    source: str
    kind: str
    workspace: str
    product: str = ""
    version: str = ""
    total: int | None = None
    status: Status = "ok"
    checks: list[Check] = Field(default_factory=list)
    preview: dict[str, Any] = Field(default_factory=dict)

    def add(self, name: str, status: Status, detail: str) -> None:
        self.checks.append(Check(name=name, status=status, detail=detail))
        if _RANK[status] > _RANK[self.status]:
            self.status = status


def _azure_headers(cfg: SourcesFile) -> dict[str, str]:
    key = os.environ.get(cfg.api_key_env, "") if cfg.api_key_env else ""
    return {"api-key": key} if key else _Token().header()


def _err(r: httpx.Response) -> str:
    try:
        return str(r.json().get("error", {}).get("message") or r.text)[:300]
    except ValueError:
        return r.text[:300]


def _azure(cfg: SourcesFile, src: SourceDef, res: PreflightResult, sample: int, http: httpx.Client) -> list[dict]:
    endpoint = (src.endpoint or cfg.endpoint).rstrip("/")
    if not endpoint:
        res.add("access", "fail", "no Azure AI Search endpoint configured (endpoint: in rag-sources.yaml)")
        return []
    headers = _azure_headers(cfg)
    params = {"api-version": cfg.api_version}
    f = src.fields or cfg.fields
    wanted = select_fields(cfg, src)
    order_by = src.order_by if src.order_by is not None else cfg.order_by

    # 1. index definition (needs admin key or 'Search Service Contributor'; query keys can't read it)
    fields: dict[str, dict] = {}
    r = http.get(f"{endpoint}/indexes/{src.index}", params=params, headers=headers)
    if r.status_code == 404:
        res.add("access", "fail", f"index '{src.index}' not found at {endpoint}")
        return []
    if r.status_code == 200:
        fields = {x["name"]: x for x in r.json().get("fields", [])}
    else:
        res.add("definition", "warn", f"can't read the index definition ({r.status_code}); checked with queries "
                "instead. Grant 'Search Service Contributor' or use an admin key to get the full check")

    if fields:
        missing = [x for x in wanted if x not in fields]
        hidden = [x for x in wanted if x in fields and fields[x].get("retrievable") is False]
        if missing:
            res.add("fields", "fail", f"not in the index: {', '.join(missing)} (fix the names in fields: / metadata:)")
        if hidden:
            res.add("fields", "fail", f"not retrievable, so the import can't read them: {', '.join(hidden)}")
        if not missing and not hidden:
            res.add("fields", "ok", f"{len(wanted)} mapped fields present and retrievable")
        key = next((n for n, x in fields.items() if x.get("key")), None)
        if key and f.id != key:
            res.add("key", "warn", f"fields.id is '{f.id}' but the index key is '{key}': chunk ids must be unique per index")
        elif key:
            res.add("key", "ok", f"'{key}' is the index key")
        if order_by:
            o = fields.get(order_by)
            if o is None:
                res.add("paging", "fail", f"order_by field '{order_by}' is not in the index")
            elif not (o.get("sortable") and o.get("filterable")):
                res.add("paging", "fail", f"'{order_by}' is not sortable and filterable, so key-range paging fails. "
                        "Make it sortable+filterable (needs an index rebuild) or remove order_by "
                        "(then imports stop at 100,000 chunks)")
            else:
                res.add("paging", "ok", f"pages by '{order_by}' (no 100,000-chunk limit)")
        if src.vector_field:
            v = fields.get(src.vector_field)
            if v is None:
                res.add("vectors", "fail", f"vector_field '{src.vector_field}' is not in the index")
            elif not v.get("dimensions") and "Single" not in str(v.get("type", "")):
                res.add("vectors", "warn", f"'{src.vector_field}' doesn't look like a vector field ({v.get('type')})")
            else:
                dims = v.get("dimensions")
                note = "service embeds the query (vectorizer: true)" if src.vectorizer else \
                    "query vectors must come from the same embedding model as the index"
                res.add("vectors", "ok", f"'{src.vector_field}'{f' ({dims} dims)' if dims else ''}; {note}")

    # 2. sample query (also proves read access and returns the total)
    body: dict[str, Any] = {"search": "*", "top": sample, "count": True, "select": ",".join(wanted)}
    if src.filter:
        body["filter"] = src.filter
    r = http.post(f"{endpoint}/indexes/{src.index}/docs/search", params=params, json=body, headers=headers)
    if r.status_code in (401, 403):
        res.add("access", "fail", f"access denied ({r.status_code}): needs an api key or 'Search Index Data Reader'")
        return []
    if r.status_code >= 400:
        res.add("access", "fail", f"sample query failed ({r.status_code}): {_err(r)}")
        return []
    data = r.json()
    res.total = data.get("@odata.count")
    res.add("access", "ok", f"read {len(data.get('value', []))} sample documents"
            + (f" of {res.total:,}" if isinstance(res.total, int) else ""))

    if order_by and not fields:          # no definition: probe key-range paging with a real query
        probe = {"search": "*", "top": 1, "select": order_by, "orderby": f"{order_by} asc",
                 "filter": f"{order_by} gt ''"}
        p = http.post(f"{endpoint}/indexes/{src.index}/docs/search", params=params, json=probe, headers=headers)
        if p.status_code >= 400:
            res.add("paging", "fail", f"paging by '{order_by}' failed: {_err(p)}")
        else:
            res.add("paging", "ok", f"pages by '{order_by}' (no 100,000-chunk limit)")
    if not order_by and isinstance(res.total, int) and res.total > 100_000:
        res.add("paging", "fail", f"{res.total:,} chunks but no order_by: Azure stops $skip paging at 100,000. "
                "Set order_by to a sortable, filterable field (e.g. the key)")
    return data.get("value", [])


def _opensearch(cfg: SourcesFile, src: SourceDef, res: PreflightResult, sample: int, http: httpx.Client) -> list[dict]:
    conn = cfg.opensearch
    endpoint = (src.endpoint or conn.endpoint).rstrip("/")
    if not endpoint:
        res.add("access", "fail", "no OpenSearch endpoint configured (opensearch.endpoint)")
        return []
    wanted = [x for x in select_fields(cfg, src) if x != "_id"]
    order_by = src.order_by if src.order_by is not None else cfg.order_by
    r = http.get(f"{endpoint}/{src.opensearch_index}/_mapping")
    props: dict[str, Any] = {}
    if r.status_code == 200:
        for v in r.json().values():
            props.update(v.get("mappings", {}).get("properties", {}))
        missing = [x for x in wanted if x not in props]
        res.add("fields", "fail" if missing else "ok",
                f"not in the mapping: {', '.join(missing)}" if missing else f"{len(wanted)} mapped fields present")
        if order_by:
            t = props.get(order_by, {}).get("type")
            ok = t in ("keyword", "long", "integer", "date", "double", "float")
            res.add("paging", "ok" if ok else "fail", f"pages by '{order_by}' ({t})" if ok else
                    f"'{order_by}' is {t or 'missing'}; search_after needs a keyword/numeric/date field")
        if src.vector_field:
            t = props.get(src.vector_field, {}).get("type")
            res.add("vectors", "ok" if t == "knn_vector" else "fail", f"'{src.vector_field}' is {t or 'missing'}")
    elif r.status_code in (401, 403):
        res.add("access", "fail", f"access denied ({r.status_code}): check the IAM role / data access policy")
        return []
    else:
        res.add("definition", "warn", f"can't read the mapping ({r.status_code}); checked with a query instead")
    r = http.post(f"{endpoint}/{src.opensearch_index}/_search",
                  json={"size": sample, "_source": wanted, "track_total_hits": True,
                        "query": {"query_string": {"query": src.filter}} if src.filter else {"match_all": {}}})
    if r.status_code >= 400:
        res.add("access", "fail", f"sample query failed ({r.status_code}): {r.text[:300]}")
        return []
    hits = r.json().get("hits", {})
    tot = hits.get("total")
    res.total = tot.get("value") if isinstance(tot, dict) else tot
    docs = []
    for h in hits.get("hits", []):
        d = dict(h.get("_source") or {})
        d.setdefault("_id", h.get("_id"))
        docs.append(d)
    res.add("access", "ok", f"read {len(docs)} sample documents" + (f" of {res.total:,}" if res.total else ""))
    if not order_by and isinstance(res.total, int) and res.total > 10_000:
        res.add("paging", "fail", f"{res.total:,} chunks but no order_by: from/size stops at 10,000")
    return docs


def _jsonl(src: SourceDef, res: PreflightResult, sample: int) -> list[dict]:
    import json

    p = Path(src.jsonl)
    if not p.exists():
        res.add("access", "fail", f"file not found: {src.jsonl}")
        return []
    docs, n = [], 0
    with open(p, encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                n += 1
                if len(docs) < sample:
                    docs.append(json.loads(line))
    res.total = n
    res.add("access", "ok", f"read {len(docs)} sample lines of {n:,}")
    return docs


def _metadata(mm: MetadataMap, docs: list[dict], res: PreflightResult) -> None:
    if not docs:
        return
    keys = set().union(*(d.keys() for d in docs))
    missing = [x for x in mm.fields() if x not in keys]
    if missing and not any(c.name == "fields" for c in res.checks):
        res.add("fields", "warn", f"not seen in the sample documents: {', '.join(missing)}")
    notes = []
    for e in mm.entities:
        raw = [d.get(e.field) for d in docs if d.get(e.field) not in (None, "", [])]
        if not raw:
            notes.append(f"{e.field}: empty in all {len(docs)} samples")
            continue
        if not e.split:
            for sep in _SEPS:
                hits = sum(1 for v in raw for x in (v if isinstance(v, list) else [v]) if sep in str(x))
                if hits:
                    notes.append(f"{e.field}: {hits} value(s) contain '{sep}' (e.g. \"{_first_with(raw, sep)}\"); "
                                 f"if that separates several values, add split: \"{sep}\"")
                    break
    if notes:
        res.add("metadata", "warn", "; ".join(notes))
    else:
        res.add("metadata", "ok", f"{len(mm.entities)} entity fields look like single values or collections")
    if mm.topic:
        no_topic = sum(1 for d in docs if not d.get(mm.topic.id))
        kinds = Counter(str(d.get(mm.topic.type, "")).strip().lower() for d in docs if d.get(mm.topic.type))
        unknown = [k for k in kinds if k not in mm.topic.classes]
        detail = f"topic types in sample: {dict(kinds) or 'none'}"
        if unknown:
            detail += f"; unmapped types become {mm.topic.default}: {', '.join(unknown)}"
        res.add("topics", "warn" if no_topic or unknown else "ok",
                (f"{no_topic} sample document(s) have no {mm.topic.id}; " if no_topic else "") + detail)
    for field, bad in mm.skip_if.items():
        seen = Counter(v for d in docs for v in _values(d.get(field)))
        matched = sum(seen[b] for b in bad)
        res.add("skip_if", "ok", f"{field} values in sample: {dict(seen) or 'none'}; {matched} would be skipped "
                f"(rule: {', '.join(bad)})")


def _first_with(raw: list, sep: str) -> str:
    for v in raw:
        for x in (v if isinstance(v, list) else [v]):
            if sep in str(x):
                return str(x)[:60]
    return ""


def _preview(cfg: SourcesFile, src: SourceDef, mm: MetadataMap, docs: list[dict]) -> dict[str, Any]:
    f = src.fields or cfg.fields
    ents: dict[str, set[str]] = defaultdict(set)
    rels: list[str] = []
    for d in docs:
        rec = to_record(d, f, src, mm)
        if rec is None:
            continue
        refs: dict[str, list[tuple[str, str]]] = {}
        for e in mm.entities:
            refs[e.field] = [(e.class_, v) for v in rec.meta.get(e.field, [])]
            ents[e.class_].update(rec.meta.get(e.field, []))
        if mm.topic:
            tid = (rec.meta.get(mm.topic.id) or [rec.parent_id])[0]
            if tid:
                kind = (rec.meta.get(mm.topic.type) or [""])[0].strip().lower()
                cls = mm.topic.classes.get(kind, mm.topic.default)
                name = (rec.meta.get(mm.topic.name) or [rec.title or tid])[0]
                refs["topic"] = [(cls, name)]
                ents[cls].add(name)
        for r in mm.relations:
            for _, a in refs.get(r.from_, []):
                for _, b in refs.get(r.to, []):
                    s = f"{a} —{r.relation}→ {b}"
                    if a != b and s not in rels:
                        rels.append(s)
    return {"entities": {k: sorted(v)[:6] for k, v in sorted(ents.items())},
            "entity_counts": {k: len(v) for k, v in sorted(ents.items())}, "relations": rels[:10],
            "relation_count": len(rels)}


def preflight(cfg: SourcesFile, src: SourceDef, *, sample: int = 5, client: httpx.Client | None = None,
              ontology: Ontology | None = None) -> PreflightResult:
    kind = "azure" if src.index else "opensearch" if src.opensearch_index else "jsonl"
    res = PreflightResult(source=src.name, kind=kind, workspace=src.ws, product=src.product, version=src.version)
    try:
        if kind == "azure":
            docs = _azure(cfg, src, res, sample, client or http_retry.shared_client(60))
        elif kind == "opensearch":
            docs = _opensearch(cfg, src, res, sample, client or httpx.Client(timeout=60, auth=_os_auth(cfg.opensearch)))
        else:
            docs = _jsonl(src, res, sample)
    except httpx.HTTPError as e:
        res.add("access", "fail", f"can't reach the index: {e}")
        return res
    f = src.fields or cfg.fields
    if docs:
        bad = sum(1 for d in docs if not _str(d.get(f.id)) or not _str(d.get(f.text)).strip())
        if bad:
            res.add("records", "fail" if bad == len(docs) else "warn",
                    f"{bad}/{len(docs)} sample documents have no '{f.id}' or empty '{f.text}' and would be skipped")
        else:
            res.add("records", "ok", f"id '{f.id}' and text '{f.text}' present in all samples")
    mm = meta_map(cfg, src)
    if mm:
        _metadata(mm, docs, res)
        res.preview = _preview(cfg, src, mm, docs)
        if ontology is not None:
            from .metadata import MetadataError, required_ontology

            try:
                _, changes = required_ontology(mm, ontology)
                res.add("ontology", "ok", f"adds {len(changes)} item(s) to the ontology" if changes else
                        "ontology already has every class and relation the mapping needs")
            except MetadataError as e:
                res.add("ontology", "fail", str(e))
    return res


def format_result(r: PreflightResult) -> str:
    mark = {"ok": "✓", "warn": "!", "fail": "✗"}
    head = f"{mark[r.status]} {r.source} ({r.kind} → graph '{r.workspace}', {r.product} {r.version})"
    if isinstance(r.total, int):
        head += f"  {r.total:,} chunks"
    lines = [head] + [f"    {mark[c.status]} {c.name:<10} {c.detail}" for c in r.checks]
    pv = r.preview
    if pv.get("entity_counts"):
        ents = " | ".join(f"{k}: {', '.join(v[:3])}{'…' if pv['entity_counts'][k] > 3 else ''}"
                          for k, v in pv["entities"].items())
        lines.append(f"    preview    {ents}")
        for rel in pv.get("relations", [])[:4]:
            lines.append(f"               {rel}")
    return "\n".join(lines)
