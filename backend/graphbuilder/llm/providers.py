"""LLM providers: Amazon Bedrock (Converse API + forced tool use), OpenAI-compatible (OpenAI, Azure OpenAI,
vLLM/Ollama serving Qwen/Llama), and a scripted fake for tests."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

import httpx

from .base import LLM, LLMError, LLMResult


def _retry(fn: Callable[[], Any], attempts: int, retry_on: tuple[type[BaseException], ...]) -> Any:
    delay = 1.0
    for i in range(attempts + 1):
        try:
            return fn()
        except retry_on:
            if i == attempts:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 20)
    raise AssertionError("unreachable")


class BedrockLLM(LLM):
    def __init__(self, model: str, region: str, embedding_model: str = "", max_retries: int = 2,
                 usage_sink=None, routes: dict[str, str] | None = None) -> None:
        super().__init__(usage_sink, routes)
        import boto3
        from botocore.config import Config

        self.model = model
        self.embedding_model = embedding_model
        self._client = boto3.client(
            "bedrock-runtime", region_name=region,
            config=Config(retries={"max_attempts": max_retries + 1, "mode": "adaptive"}, read_timeout=180),
        )

    def _generate(self, system, user, *, json_schema, schema_name, temperature, max_tokens, model) -> LLMResult:
        req: dict[str, Any] = {
            "modelId": model,
            "system": [{"text": system}],
            "messages": [{"role": "user", "content": [{"text": user}]}],
            "inferenceConfig": {"temperature": temperature, "maxTokens": max_tokens},
        }
        if json_schema is not None:
            # Force a tool call whose input schema is our Pydantic schema -> reliable structured output.
            req["toolConfig"] = {
                "tools": [{"toolSpec": {
                    "name": schema_name or "emit", "description": "Return the result.",
                    "inputSchema": {"json": json_schema},
                }}],
                "toolChoice": {"tool": {"name": schema_name or "emit"}},
            }
        resp = self._client.converse(**req)
        usage = resp.get("usage", {})
        content = resp["output"]["message"]["content"]
        text = ""
        for block in content:
            if "toolUse" in block:
                text = json.dumps(block["toolUse"]["input"])
                break
            if "text" in block:
                text += block["text"]
        return LLMResult(text, usage.get("inputTokens", 0), usage.get("outputTokens", 0))

    def embed(self, texts: list[str]) -> list[list[float]] | None:
        if not self.embedding_model:
            return None
        out = []
        for t in texts:
            resp = self._client.invoke_model(
                modelId=self.embedding_model, body=json.dumps({"inputText": t[:8000]}),
                contentType="application/json", accept="application/json",
            )
            out.append(json.loads(resp["body"].read())["embedding"])
        return out


class OpenAICompatLLM(LLM):
    def __init__(self, model: str, base_url: str, api_key: str, azure_api_version: str = "",
                 embedding_model: str = "", timeout: float = 120, max_retries: int = 2, usage_sink=None,
                 routes: dict[str, str] | None = None) -> None:
        super().__init__(usage_sink, routes)
        self.model = model
        self.embedding_model = embedding_model
        self._azure = bool(azure_api_version)
        self._params = {"api-version": azure_api_version} if self._azure else {}
        headers = {"api-key": api_key} if self._azure else {"Authorization": f"Bearer {api_key}"}
        self._http = httpx.Client(base_url=base_url.rstrip("/"), headers=headers, timeout=timeout)
        self._retries = max_retries

    def _post(self, path: str, body: dict) -> dict:
        def call():
            r = self._http.post(path, params=self._params, json=body)
            if r.status_code in (429, 500, 502, 503, 504):
                raise httpx.TransportError(f"retryable {r.status_code}: {r.text[:200]}")
            if r.status_code >= 400:
                raise LLMError(f"LLM HTTP {r.status_code}: {r.text[:500]}")
            return r.json()

        return _retry(call, self._retries, (httpx.TransportError,))

    def _generate(self, system, user, *, json_schema, schema_name, temperature, max_tokens, model) -> LLMResult:
        body: dict[str, Any] = {
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if not self._azure:
            body["model"] = model
        if json_schema is not None:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": schema_name or "result", "schema": json_schema, "strict": False},
            }
        data = self._post("/chat/completions", body)
        usage = data.get("usage") or {}
        text = data["choices"][0]["message"].get("content") or ""
        return LLMResult(text, usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0))

    def embed(self, texts: list[str]) -> list[list[float]] | None:
        if not self.embedding_model:
            return None
        body: dict[str, Any] = {"input": [t[:8000] for t in texts]}
        if not self._azure:
            body["model"] = self.embedding_model
        data = self._post("/embeddings", body)
        return [d["embedding"] for d in sorted(data["data"], key=lambda d: d["index"])]


class FakeLLM(LLM):
    """Scripted LLM for tests and offline demos.

    `handlers` maps a schema name (e.g. "ExtractionResult") or "text" to a callable(system, user) -> str|dict.
    """

    model = "fake"

    def __init__(self, handlers: dict[str, Callable[[str, str], Any]] | None = None, usage_sink=None,
                 embedder: Callable[[list[str]], list[list[float]]] | None = None) -> None:
        super().__init__(usage_sink)
        self.handlers = handlers or {}
        self.calls: list[tuple[str, str]] = []
        self._embedder = embedder

    def _generate(self, system, user, *, json_schema, schema_name, temperature, max_tokens, model) -> LLMResult:
        key = schema_name if json_schema is not None else "text"
        self.calls.append((key, user))
        h = self.handlers.get(key)
        if h is None:
            if key == "text":
                return LLMResult("(no LLM configured — set GB_LLM_PROVIDER)")
            raise LLMError(f"FakeLLM has no handler for {key}; configure GB_LLM_PROVIDER")
        out = h(system, user)
        return LLMResult(out if isinstance(out, str) else json.dumps(out), len(user) // 4, 50)

    def embed(self, texts):
        return self._embedder(texts) if self._embedder else None
