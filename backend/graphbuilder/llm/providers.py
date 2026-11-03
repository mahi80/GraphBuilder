"""LLM providers: Amazon Bedrock (Converse API + forced tool use), OpenAI-compatible (OpenAI, Azure OpenAI,
vLLM/Ollama serving Qwen/Llama), and a scripted fake for tests."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

import httpx

from .base import LLM, LLMError, LLMResult


class _Retryable(httpx.TransportError):
    """A throttled / unavailable response; `wait` is the server's Retry-After (Azure OpenAI asks for 10-60 s)."""

    def __init__(self, r: httpx.Response):
        from ..http_retry import retry_after

        super().__init__(f"retryable {r.status_code}: {r.text[:200]}")
        self.wait = retry_after(r)


def _retry(fn: Callable[[], Any], attempts: int, retry_on: tuple[type[BaseException], ...]) -> Any:
    delay = 1.0
    attempts = max(attempts, 4)            # throttling on shared model deployments needs more than two tries
    for i in range(attempts + 1):
        try:
            return fn()
        except retry_on as e:
            if i == attempts:
                raise
            time.sleep(min(max(getattr(e, "wait", None) or 0, delay), 60))
            delay = min(delay * 2, 30)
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
                 routes: dict[str, str] | None = None, extra_body: dict[str, Any] | None = None) -> None:
        super().__init__(usage_sink, routes)
        self.model = model
        self.embedding_model = embedding_model
        self._extra = dict(extra_body or {})   # e.g. vLLM: {"reasoning_effort": "low"} for gpt-oss
        self._azure = bool(azure_api_version)
        self._params = {"api-version": azure_api_version} if self._azure else {}
        headers = {"api-key": api_key} if self._azure else {"Authorization": f"Bearer {api_key}"}
        self._http = httpx.Client(base_url=base_url.rstrip("/"), headers=headers, timeout=timeout)
        self._retries = max_retries

    def _auth_headers(self) -> dict[str, str]:
        """Per-request auth headers (overridden for Entra ID tokens)."""
        return {}

    def _post(self, path: str, body: dict) -> dict:
        def call():
            r = self._http.post(path, params=self._params, json=body, headers=self._auth_headers())
            if r.status_code in (408, 429, 500, 502, 503, 504):
                raise _Retryable(r)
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
        body.update(self._extra)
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


class FoundryLLM(OpenAICompatLLM):
    """Azure AI Foundry / Azure OpenAI via the v1 API.

    base_url: https://<resource>.openai.azure.com/openai/v1  (or https://<resource>.services.ai.azure.com/openai/v1,
              or a Foundry project URL ending in /openai/v1). `model` is your *deployment name*.
    Auth: an API key (api-key header) or, when no key is set, keyless Microsoft Entra ID
          (managed identity / az login / workload identity via DefaultAzureCredential)."""

    def __init__(self, model: str, base_url: str, api_key: str = "", *, scope: str = "https://cognitiveservices.azure.com/.default",
                 embedding_model: str = "", timeout: float = 120, max_retries: int = 2, usage_sink=None,
                 routes: dict[str, str] | None = None, credential=None, transport: httpx.BaseTransport | None = None) -> None:
        if not base_url:
            raise LLMError("GB_FOUNDRY_BASE_URL is required, e.g. https://<resource>.openai.azure.com/openai/v1")
        base = base_url.rstrip("/")
        if not base.endswith("/v1"):
            base = base + ("/v1" if base.endswith("/openai") else "/openai/v1")
        super().__init__(model, base, "", "", embedding_model, timeout, max_retries, usage_sink, routes)
        self._http.headers.pop("Authorization", None)
        if transport is not None:
            self._http = httpx.Client(base_url=base, timeout=timeout, transport=transport)
        self._key = api_key
        if api_key:
            self._http.headers["api-key"] = api_key
        self._scope = scope
        self._credential = credential
        self._token: tuple[str, float] | None = None

    def _auth_headers(self) -> dict[str, str]:
        if self._key:
            return {}
        if self._credential is None:
            try:
                from azure.identity import DefaultAzureCredential
            except ImportError as e:  # pragma: no cover
                raise LLMError("install azure-identity for keyless Entra ID auth, or set GB_FOUNDRY_API_KEY") from e
            self._credential = DefaultAzureCredential()
        if not self._token or self._token[1] - time.time() < 300:   # refresh 5 minutes before expiry
            tok = self._credential.get_token(self._scope)
            self._token = (tok.token, float(tok.expires_on))
        return {"Authorization": f"Bearer {self._token[0]}"}


class AnthropicLLM(LLM):
    """Claude via the Anthropic Messages API (e.g. claude-fable-5-1, claude-opus-5-5, claude-sonnet-5-5).

    Structured output is enforced by forcing a tool call whose input_schema is the Pydantic schema."""

    def __init__(self, model: str, api_key: str, base_url: str = "https://api.anthropic.com", timeout: float = 300,
                 max_retries: int = 2, usage_sink=None, routes: dict[str, str] | None = None,
                 transport: httpx.BaseTransport | None = None) -> None:
        super().__init__(usage_sink, routes)
        if not api_key:
            raise LLMError("GB_ANTHROPIC_API_KEY is required for the anthropic provider")
        self.model = model
        self._retries = max_retries
        self._http = httpx.Client(base_url=base_url.rstrip("/"), timeout=timeout, transport=transport,
                                  headers={"x-api-key": api_key, "anthropic-version": "2023-06-01"})

    def _generate(self, system, user, *, json_schema, schema_name, temperature, max_tokens, model) -> LLMResult:
        body: dict[str, Any] = {
            "model": model, "max_tokens": max_tokens, "system": system, "temperature": temperature,
            "messages": [{"role": "user", "content": user}],
        }
        if json_schema is not None:
            name = (schema_name or "emit")[:64]
            body["tools"] = [{"name": name, "description": "Return the result.", "input_schema": json_schema}]
            body["tool_choice"] = {"type": "tool", "name": name}

        def call():
            r = self._http.post("/v1/messages", json=body)
            if r.status_code in (408, 429, 500, 502, 503, 529):
                raise _Retryable(r)
            if r.status_code >= 400:
                raise LLMError(f"Anthropic HTTP {r.status_code}: {r.text[:500]}")
            return r.json()

        data = _retry(call, self._retries, (httpx.TransportError,))
        usage = data.get("usage") or {}
        text = ""
        for block in data.get("content", []):
            if block.get("type") == "tool_use":
                text = json.dumps(block.get("input", {}))
                break
            if block.get("type") == "text":
                text += block.get("text", "")
        return LLMResult(text, usage.get("input_tokens", 0), usage.get("output_tokens", 0))


PROVIDER_PREFIXES = ("ollama", "anthropic", "openai", "gemini", "bedrock", "foundry")


def split_route(value: str) -> tuple[str | None, str]:
    """'anthropic:claude-fable-5-1' -> ('anthropic', 'claude-fable-5-1'); 'qwen2.5:14b' -> (None, 'qwen2.5:14b')."""
    head, sep, rest = value.partition(":")
    if sep and head in PROVIDER_PREFIXES and rest:
        return head, rest
    return None, value


class RouterLLM(LLM):
    """Routes each task to a (provider, model) pair, e.g. induction on Claude Fable, bulk extraction on local qwen.

    routes: {"extract": "ollama:qwen2.5:14b", "schema": "anthropic:claude-fable-5-1", "chat": "mistral:latest"}
    Values without a provider prefix use the default provider."""

    def __init__(self, default_name: str, providers: dict[str, LLM], routes: dict[str, str], usage_sink=None) -> None:
        super().__init__(usage_sink, routes)
        self.default_name = default_name
        self.providers = providers
        self.model = f"{default_name}:{providers[default_name].model}"

    def model_for(self, purpose: str) -> str:
        v = self.routes.get(purpose)
        if not v:
            return self.model
        prov, model = split_route(v)
        return f"{prov or self.default_name}:{model}"

    def _generate(self, system, user, *, json_schema, schema_name, temperature, max_tokens, model) -> LLMResult:
        prov, name = split_route(model)
        p = self.providers.get(prov or self.default_name)
        if p is None:
            raise LLMError(f"no provider configured for route '{model}'")
        return p._generate(system, user, json_schema=json_schema, schema_name=schema_name,
                           temperature=temperature, max_tokens=max_tokens, model=name)

    def embed(self, texts):
        return self.providers[self.default_name].embed(texts)

    def list_models(self):
        for p in self.providers.values():
            if hasattr(p, "list_models"):
                return p.list_models()
        raise LLMError("no provider lists models")
