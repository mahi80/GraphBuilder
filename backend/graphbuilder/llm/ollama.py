"""Native Ollama provider (local llama / mistral / qwen, e.g. running in WSL).

Uses Ollama's native API rather than its OpenAI-compatible endpoint because it lets us:
  * enforce JSON output with a JSON schema via `format` (grammar-constrained decoding),
  * set `num_ctx` — Ollama's default context is small and long prompts are silently truncated,
  * keep the model loaded between chunks (`keep_alive`),
  * embed with any pulled embedding model via /api/embed.
"""

from __future__ import annotations

import copy
from typing import Any

import httpx

from .base import LLM, LLMError, LLMResult
from .providers import _retry


def inline_refs(schema: dict[str, Any]) -> dict[str, Any]:
    """Resolve local `$ref`s into a self-contained schema (small models + grammar converters prefer it)."""
    defs = schema.get("$defs", {}) or schema.get("definitions", {})

    def walk(node: Any, depth: int = 0) -> Any:
        if depth > 20:
            return node
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith(("#/$defs/", "#/definitions/")):
                target = copy.deepcopy(defs.get(ref.split("/")[-1], {}))
                extra = {k: v for k, v in node.items() if k != "$ref"}
                return walk({**target, **extra}, depth + 1)
            return {k: walk(v, depth + 1) for k, v in node.items() if k not in ("$defs", "definitions")}
        if isinstance(node, list):
            return [walk(x, depth + 1) for x in node]
        return node

    return walk(schema)


class OllamaLLM(LLM):
    def __init__(
        self, model: str, base_url: str = "http://localhost:11434", *, embedding_model: str = "",
        num_ctx: int = 8192, keep_alive: str = "30m", timeout: float = 600, max_retries: int = 2,
        usage_sink=None, routes: dict[str, str] | None = None, transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(usage_sink, routes)
        self.model = model
        self.embedding_model = embedding_model
        self.num_ctx = num_ctx
        self.keep_alive = keep_alive
        self._retries = max_retries
        self._http = httpx.Client(base_url=base_url.rstrip("/"), timeout=timeout, transport=transport)

    def _post(self, path: str, body: dict) -> dict:
        def call():
            try:
                r = self._http.post(path, json=body)
            except httpx.ConnectError as e:
                raise LLMError(
                    f"cannot reach Ollama at {self._http.base_url} ({e}). Is `ollama serve` running? From Docker, "
                    "start it with OLLAMA_HOST=0.0.0.0 and use http://host.docker.internal:11434"
                ) from e
            if r.status_code == 404 and "not found" in r.text.lower():
                raise LLMError(f"Ollama model '{body.get('model')}' not found — run: ollama pull {body.get('model')}")
            if r.status_code in (429, 500, 502, 503):
                raise httpx.TransportError(f"retryable {r.status_code}: {r.text[:200]}")
            if r.status_code >= 400:
                raise LLMError(f"Ollama HTTP {r.status_code}: {r.text[:500]}")
            return r.json()

        return _retry(call, self._retries, (httpx.TransportError,))

    def _generate(self, system, user, *, json_schema, schema_name, temperature, max_tokens, model) -> LLMResult:
        body: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "stream": False,
            "keep_alive": self.keep_alive,
            "options": {"temperature": temperature, "num_ctx": self.num_ctx, "num_predict": max_tokens},
        }
        if json_schema is not None:
            body["format"] = inline_refs(json_schema)
            body["messages"][0]["content"] = system + "\nRespond with a single JSON object only."
        data = self._post("/api/chat", body)
        text = (data.get("message") or {}).get("content", "")
        if data.get("done_reason") == "length":
            # output was cut off — usually a too-small num_predict or num_ctx; let schema validation retry
            text = text or "{}"
        return LLMResult(text, data.get("prompt_eval_count", 0) or 0, data.get("eval_count", 0) or 0)

    def embed(self, texts: list[str]) -> list[list[float]] | None:
        if not self.embedding_model:
            return None
        data = self._post("/api/embed", {"model": self.embedding_model, "input": [t[:8000] for t in texts],
                                         "keep_alive": self.keep_alive})
        return data.get("embeddings")

    def list_models(self) -> list[dict[str, Any]]:
        r = self._http.get("/api/tags")
        r.raise_for_status()
        return [{"name": m["name"], "size_gb": round(m.get("size", 0) / 1e9, 2),
                 "family": (m.get("details") or {}).get("family", ""),
                 "parameters": (m.get("details") or {}).get("parameter_size", "")}
                for m in r.json().get("models", [])]
