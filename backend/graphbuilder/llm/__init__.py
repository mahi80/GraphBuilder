from __future__ import annotations

from ..config import get_settings
from .base import LLM, LLMError
from .ollama import OllamaLLM
from .providers import BedrockLLM, FakeLLM, OpenAICompatLLM

_llm: LLM | None = None


def _usage_sink(purpose, model, tin, tout, latency_ms, ok, ws):
    from ..db import LlmCall, session_scope

    with session_scope() as s:
        s.add(LlmCall(workspace_id=ws, purpose=purpose, model=model, input_tokens=tin,
                      output_tokens=tout, latency_ms=latency_ms, ok=ok))


def parse_routes(spec: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in (spec or "").split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip() and v.strip():
                out[k.strip()] = v.strip()
    return out


DEFAULT_MODELS = {
    "bedrock": "anthropic.claude-3-5-sonnet-20240620-v1:0",
    "openai": "gpt-4o",
    "ollama": "llama3.1:8b",
}


def get_llm() -> LLM:
    global _llm
    if _llm is None:
        s = get_settings().model_copy()
        s.llm_model = s.llm_model or DEFAULT_MODELS.get(s.llm_provider, "")
        routes = parse_routes(s.llm_model_routes)
        if s.llm_provider == "bedrock":
            _llm = BedrockLLM(s.llm_model, s.aws_region, s.embedding_model, s.llm_max_retries, _usage_sink, routes)
        elif s.llm_provider == "openai":
            _llm = OpenAICompatLLM(
                s.llm_model, s.openai_base_url, s.openai_api_key, s.azure_api_version, s.embedding_model,
                s.llm_timeout_s, s.llm_max_retries, _usage_sink, routes,
            )
        elif s.llm_provider == "ollama":
            _llm = OllamaLLM(
                s.llm_model, s.ollama_base_url, embedding_model=s.embedding_model, num_ctx=s.ollama_num_ctx,
                keep_alive=s.ollama_keep_alive, timeout=max(s.llm_timeout_s, 300), max_retries=s.llm_max_retries,
                usage_sink=_usage_sink, routes=routes,
            )
        else:
            _llm = FakeLLM(usage_sink=_usage_sink)
    return _llm


def set_llm(llm: LLM | None) -> None:
    """Override the LLM (tests)."""
    global _llm
    _llm = llm


__all__ = ["LLM", "LLMError", "get_llm", "set_llm", "parse_routes", "FakeLLM", "BedrockLLM", "OpenAICompatLLM", "OllamaLLM"]
