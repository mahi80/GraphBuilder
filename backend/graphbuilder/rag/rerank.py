"""Optional cross-encoder rerank of the fused chunk list.

Talks the common `/rerank` API ({model, query, documents, top_n} -> results[{index, relevance_score}]) served by
vLLM (e.g. BAAI/bge-reranker-v2-m3 on your GPUs), Cohere, and rerank models deployed in Microsoft Foundry.
"""

from __future__ import annotations

import httpx

from ..config import get_settings


def enabled() -> bool:
    st = get_settings()
    return bool(st.rerank_url and st.rerank_model)


def rerank(query: str, documents: list[str], *, top_n: int | None = None,
           client: httpx.Client | None = None) -> list[tuple[int, float]]:
    """Return (document index, relevance) best first. Raises on HTTP errors (callers fall back to fused order)."""
    st = get_settings()
    if not documents:
        return []
    url = st.rerank_url.rstrip("/")
    if not url.endswith("/rerank"):
        url += "/rerank"
    headers = {"Authorization": f"Bearer {st.rerank_api_key}"} if st.rerank_api_key else {}
    http = client or httpx.Client(timeout=60)
    r = http.post(url, headers=headers, json={"model": st.rerank_model, "query": query,
                                              "documents": [d[:4000] for d in documents],
                                              "top_n": top_n or len(documents)})
    r.raise_for_status()
    res = r.json().get("results", [])
    out = [(int(x["index"]), float(x.get("relevance_score", x.get("score", 0.0)))) for x in res]
    return sorted(out, key=lambda t: -t[1])
