"""Optional cross-encoder rerank of the fused chunk list.

Talks the Cohere `/rerank` API ({model, query, documents, top_n} -> results[{index, relevance_score}]) served by
Cohere Rerank deployed in Azure AI Foundry (serverless API: Target URL + key), the Cohere API, and vLLM
(e.g. BAAI/bge-reranker-v2-m3 on your GPUs). The key is sent as `Authorization: Bearer` (GB_RERANK_API_KEY).
"""

from __future__ import annotations

import httpx

from .. import http_retry
from ..config import get_settings


def enabled() -> bool:
    st = get_settings()
    return bool(st.rerank_url and st.rerank_model)


def rerank_endpoint(base: str) -> str:
    """Target URL of a Cohere Rerank deployment on Azure AI Foundry (bare host) -> host/v2/rerank;
    .../v1 or .../v2 -> .../rerank; a URL already ending in /rerank is used as is."""
    from urllib.parse import urlparse

    url = base.rstrip("/")
    if url.endswith("/rerank"):
        return url
    if urlparse(url).path in ("", "/"):
        return url + "/v2/rerank"           # Cohere Rerank v3.5 serves the v2 schema
    return url + "/rerank"


def rerank(query: str, documents: list[str], *, top_n: int | None = None,
           client: httpx.Client | None = None) -> list[tuple[int, float]]:
    """Return (document index, relevance) best first. Raises on HTTP errors (callers fall back to fused order)."""
    st = get_settings()
    if not documents:
        return []
    url = rerank_endpoint(st.rerank_url)
    headers = {"Authorization": f"Bearer {st.rerank_api_key}"} if st.rerank_api_key else {}
    http = client or http_retry.shared_client(60)
    r = http_retry.post(http, url, attempts=2, what="rerank", headers=headers,
                        json={"model": st.rerank_model, "query": query, "documents": [d[:4000] for d in documents],
                              "top_n": top_n or len(documents)})
    r.raise_for_status()
    res = r.json().get("results", [])
    out = [(int(x["index"]), float(x.get("relevance_score", x.get("score", 0.0)))) for x in res]
    return sorted(out, key=lambda t: -t[1])
