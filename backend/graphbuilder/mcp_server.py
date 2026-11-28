"""MCP server: read-only tools over the GraphBuilder API for agents (Claude Desktop, Cursor, VS Code, Copilot ...).

Every tool calls the deployed REST API, so sign-in, roles, product scoping and the audit trail stay exactly as for
the retrieval pipeline. Nothing here can write: no review, no sync, no admin routes.

    pip install "graphbuilder[mcp]"    # or: uv sync --extra mcp
    GB_MCP_API_URL=https://<graphbuilder web url>  GB_MCP_TOKEN=<Entra token, role viewer>  graphbuilder-mcp

Claude Desktop / Cursor config:
    {"mcpServers": {"plm-docs": {"command": "graphbuilder-mcp",
                                 "env": {"GB_MCP_API_URL": "https://...", "GB_MCP_TOKEN": "..."}}}}
"""

from __future__ import annotations

import os
from typing import Any

import httpx

from . import http_retry

INSTRUCTIONS = (
    "Product documentation search with a knowledge graph. Use retrieve_chunks to get the documentation passages "
    "that answer a question (pass product and version when the user names them). Check `coverage.answerable`: "
    "when it is 'no', say the documentation doesn't cover the question instead of guessing; when 'partial', name "
    "the missing terms. Cite each answer with the result's title and url. Use the graph tools to explore how "
    "commands, applications, topics and standards relate."
)


class GBClient:
    """Thin client for the GraphBuilder REST API (bearer token, retries on throttling)."""

    def __init__(self, base_url: str | None = None, token: str | None = None, client: httpx.Client | None = None):
        self.base = (base_url or os.environ.get("GB_MCP_API_URL", "http://localhost:8000")).rstrip("/")
        tok = token if token is not None else os.environ.get("GB_MCP_TOKEN", "")
        self.headers = {"Authorization": f"Bearer {tok}"} if tok else {}
        self.http = client or httpx.Client(timeout=60)

    def _check(self, r: httpx.Response) -> Any:
        if r.status_code in (401, 403):
            raise PermissionError("GraphBuilder refused the request: set GB_MCP_TOKEN to a token with the viewer role")
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail", r.text)
            except ValueError:
                detail = r.text
            raise RuntimeError(f"GraphBuilder returned {r.status_code}: {str(detail)[:300]}")
        return r.json()

    def get(self, path: str, **params: Any) -> Any:
        clean = {k: v for k, v in params.items() if v not in (None, "")}
        return self._check(http_retry.request(lambda: self.http.get(self.base + "/api" + path, params=clean,
                                                                    headers=self.headers), attempts=3, what=path))

    def post(self, path: str, body: dict[str, Any]) -> Any:
        return self._check(http_retry.post(self.http, self.base + "/api" + path, attempts=3, what=path, json=body,
                                           headers=self.headers))


# ── tools (plain functions; registered on the MCP server below) ─────────────
def retrieve_chunks(gb: GBClient, question: str, product: str = "", version: str = "", top_k: int = 8,
                    filters: dict[str, str] | None = None, max_chars: int = 2500) -> dict[str, Any]:
    """Best documentation passages for a question (search index + knowledge graph, judged), with coverage."""
    body: dict[str, Any] = {"query": question, "top_k": max(1, min(top_k, 20)), "filters": filters or {}}
    if product:
        body["product"] = product
    if version:
        body["version"] = version
    r = gb.post("/rag/retrieve", body)
    return {
        "coverage": r.get("coverage", {}),
        "searched": [f"{t['product']} {t['version']}" for t in r.get("scope", {}).get("targets", [])],
        "results": [{"rank": x["rank"], "title": x.get("title", ""), "breadcrumb": x.get("breadcrumb", ""),
                     "url": x.get("url", ""), "product": x.get("product", ""), "version": x.get("version", ""),
                     "why": x.get("reasons", []), "facts": x.get("facts", [])[:5],
                     "text": (x.get("text") or "")[:max_chars]} for x in r.get("results", [])],
    }


def check_coverage(gb: GBClient, question: str, product: str = "", version: str = "") -> dict[str, Any]:
    """Does the documentation answer this question? 'yes', 'partial' (missing terms) or 'no'."""
    r = retrieve_chunks(gb, question, product, version, top_k=5, max_chars=0)
    return {**r["coverage"], "searched": r["searched"], "top_titles": [x["title"] for x in r["results"][:3]]}


def list_products(gb: GBClient) -> list[dict[str, Any]]:
    """Products and versions that can be searched, with their product line (workspace) and chunk counts."""
    return [{"product": x.get("product"), "version": x.get("version"), "workspace": x.get("workspace"),
             "chunks": x.get("chunks")} for x in gb.get("/rag/sources") if x.get("enabled", True)]


def search_entities(gb: GBClient, workspace: str, query: str, limit: int = 10) -> list[dict[str, Any]]:
    """Find graph entities (commands, applications, topics, standards ...) by name in one product line."""
    return gb.get(f"/workspaces/{workspace}/graph/search", q=query, k=max(1, min(limit, 50)))


def get_entity(gb: GBClient, workspace: str, entity_id: str) -> dict[str, Any]:
    """One entity with its properties."""
    return gb.get(f"/workspaces/{workspace}/graph/nodes/{entity_id}")


def entity_neighborhood(gb: GBClient, workspace: str, entity_ids: list[str], depth: int = 1,
                        limit: int = 100) -> dict[str, Any]:
    """Entities and relations around the given entities (1-3 hops)."""
    return gb.get(f"/workspaces/{workspace}/graph/neighborhood", ids=",".join(entity_ids),
                  depth=max(0, min(depth, 3)), limit=max(1, min(limit, 500)))


def graph_query(gb: GBClient, workspace: str, start_class: str, start_names: list[str], hops: list[dict[str, str]],
                limit: int = 50) -> dict[str, Any]:
    """A validated, read-only traversal: start at entities of a class, follow relations (no raw Gremlin).
    Example: start_class "Application", start_names ["Desktop Client"], hops [{"relation": "availableIn",
    "direction": "in", "target_class": "Command"}] -> commands available in that application."""
    return gb.post(f"/workspaces/{workspace}/query/plan", {"start_class": start_class, "start_names": start_names,
                                                           "hops": hops, "limit": max(1, min(limit, 200))})


TOOLS = [retrieve_chunks, check_coverage, list_products, search_entities, get_entity, entity_neighborhood,
         graph_query]


def create_server(gb: GBClient | None = None):
    from functools import wraps

    from mcp.server.mcpserver import MCPServer
    from mcp.types import ToolAnnotations

    gb = gb or GBClient()
    server = MCPServer("plm-docs-graph", instructions=INSTRUCTIONS)
    read_only = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
    for fn in TOOLS:
        def bind(f):
            @wraps(f)
            def tool(*args, **kwargs):
                return f(gb, *args, **kwargs)
            import inspect

            sig = inspect.signature(f)
            tool.__signature__ = sig.replace(parameters=list(sig.parameters.values())[1:])
            tool.__annotations__ = {k: v for k, v in f.__annotations__.items() if k != "gb"}
            return tool
        server.tool(annotations=read_only)(bind(fn))
    return server


def main() -> None:  # pragma: no cover - process entry point
    import sys

    transport = sys.argv[1] if len(sys.argv) > 1 else "stdio"
    create_server().run(transport=transport)


if __name__ == "__main__":  # pragma: no cover
    main()
