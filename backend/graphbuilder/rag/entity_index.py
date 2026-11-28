"""Graph-entity search in Azure AI Search (GB_ENTITY_SEARCH=azure_search).

At millions of entities the in-app ranking stops scaling; this pushes the entity index (names, aliases, class,
search text, product/version scopes, optional embedding) to ONE small Azure AI Search index shared by all
workspaces. Queries are hybrid: BM25 full-text + vector, fused by the service with RRF, filtered by workspace and
product/version. The graph itself stays in Cosmos DB / Neptune.
"""

from __future__ import annotations

from typing import Any

import httpx
from sqlalchemy import select

from .. import http_retry
from ..config import get_settings
from .sources import API_VERSION, _odata_str, _Token

_token = _Token()


def _http(client: httpx.Client | None = None):
    st = get_settings()
    if not st.entity_search_endpoint:
        raise RuntimeError("set GB_ENTITY_SEARCH_ENDPOINT (https://<service>.search.windows.net)")
    headers = {"api-key": st.azure_search_key} if st.azure_search_key else _token.header()
    return (client or http_retry.shared_client(60)), st.entity_search_endpoint.rstrip("/"), headers, st.entity_search_index


def index_definition(name: str, dims: int = 0) -> dict[str, Any]:
    fields: list[dict[str, Any]] = [
        {"name": "id", "type": "Edm.String", "key": True, "filterable": True},
        {"name": "ws", "type": "Edm.String", "filterable": True},
        {"name": "class_name", "type": "Edm.String", "filterable": True, "facetable": True},
        {"name": "name", "type": "Edm.String", "searchable": True},
        {"name": "aliases", "type": "Collection(Edm.String)", "searchable": True},
        {"name": "search_text", "type": "Edm.String", "searchable": True},
        {"name": "scopes", "type": "Collection(Edm.String)", "filterable": True},   # "Product|Version", "Product|"
    ]
    body: dict[str, Any] = {"name": name, "fields": fields}
    if dims:
        fields.append({"name": "vector", "type": "Collection(Edm.Single)", "searchable": True, "retrievable": False,
                       "dimensions": dims, "vectorSearchProfile": "gb-hnsw"})
        body["vectorSearch"] = {"algorithms": [{"name": "gb-hnsw-alg", "kind": "hnsw"}],
                                "profiles": [{"name": "gb-hnsw", "algorithm": "gb-hnsw-alg"}]}
    return body


def ensure_index(dims: int = 0, client: httpx.Client | None = None) -> None:
    http, base, headers, name = _http(client)
    r = http.put(f"{base}/indexes/{name}", params={"api-version": API_VERSION}, headers=headers,
                 json=index_definition(name, dims))
    if r.status_code >= 400:
        raise RuntimeError(f"creating index {name} failed: {r.status_code} {r.text[:300]}")


def scopes_for(s, ws: str, ids: list[str]) -> dict[str, list[str]]:
    from ..db import ElementMention, ExternalChunk

    out: dict[str, set[str]] = {}
    for i in range(0, len(ids), 1000):
        rows = s.execute(select(ElementMention.element_id, ExternalChunk.product, ExternalChunk.version).join(
            ExternalChunk, ExternalChunk.chunk_id == ElementMention.chunk_id).where(
            ElementMention.workspace_id == ws, ExternalChunk.workspace_id == ws, ExternalChunk.status == "active",
            ElementMention.element_id.in_(ids[i:i + 1000]))).all()
        for eid, p, v in rows:
            out.setdefault(eid, set()).update({f"{p}|{v}", f"{p}|", f"|{v}"})
    return {k: sorted(v) for k, v in out.items()}


def push_entities(s, ws: str, *, client: httpx.Client | None = None, batch: int = 1000) -> int:
    """Upload (merge-or-upload) every entity of a workspace with its product/version scopes."""
    from ..db import EntityIndex

    http, base, headers, name = _http(client)
    n, last = 0, ""
    while True:
        rows = s.scalars(select(EntityIndex).where(EntityIndex.workspace_id == ws, EntityIndex.id > last)
                         .order_by(EntityIndex.id).limit(batch)).all()
        if not rows:
            return n
        sc = scopes_for(s, ws, [r.id for r in rows])
        docs = []
        for r in rows:
            d = {"@search.action": "mergeOrUpload", "id": r.id, "ws": ws, "class_name": r.class_name, "name": r.name,
                 "aliases": list(r.aliases or []), "search_text": (r.search_text or "")[:30000],
                 "scopes": sc.get(r.id, [])}
            if r.embedding:
                d["vector"] = r.embedding
            docs.append(d)
        resp = http_retry.post(http, f"{base}/indexes/{name}/docs/index", attempts=5, what="entity index upload",
                               params={"api-version": API_VERSION}, headers=headers, json={"value": docs})
        if resp.status_code >= 400:
            raise RuntimeError(f"upload to {name} failed: {resp.status_code} {resp.text[:300]}")
        n += len(docs)
        last = rows[-1].id


def azure_entity_search(ws: str, query: str, *, k: int = 10, classes: list[str] | None = None, llm=None,
                        product: str | None = None, version: str | None = None,
                        client: httpx.Client | None = None) -> list[tuple[str, float]]:
    http, base, headers, name = _http(client)
    filters = [f"ws eq {_odata_str(ws)}"]
    if classes:
        filters.append("(" + " or ".join(f"class_name eq {_odata_str(c)}" for c in classes) + ")")
    if product or version:
        scope = (product or "") + "|" + (version or "")
        filters.append(f"scopes/any(x: x eq {_odata_str(scope)})")
    body: dict[str, Any] = {"search": query, "top": k, "filter": " and ".join(filters), "select": "id",
                            "searchFields": "name,aliases,search_text"}
    if llm is not None:
        try:
            emb = llm.embed([query])
            if emb:
                body["vectorQueries"] = [{"kind": "vector", "vector": emb[0], "k": max(k * 5, 50), "fields": "vector"}]
        except Exception:
            pass
    r = http.post(f"{base}/indexes/{name}/docs/search", params={"api-version": API_VERSION}, headers=headers,
                  json=body)
    if r.status_code >= 400:
        raise RuntimeError(f"entity search failed: {r.status_code} {r.text[:300]}")
    return [(d["id"], float(d.get("@search.score", 0))) for d in r.json().get("value", [])]
