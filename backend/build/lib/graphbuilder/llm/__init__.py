from __future__ import annotations

from ..config import get_settings
from .base import LLM, LLMError
from .providers import BedrockLLM, FakeLLM, OpenAICompatLLM

_llm: LLM | None = None


def _usage_sink(purpose, model, tin, tout, latency_ms, ok, ws):
    from ..db import LlmCall, session_scope

    with session_scope() as s:
        s.add(LlmCall(workspace_id=ws, purpose=purpose, model=model, input_tokens=tin,
                      output_tokens=tout, latency_ms=latency_ms, ok=ok))


def get_llm() -> LLM:
    global _llm
    if _llm is None:
        s = get_settings()
        if s.llm_provider == "bedrock":
            _llm = BedrockLLM(s.llm_model, s.aws_region, s.embedding_model, s.llm_max_retries, _usage_sink)
        elif s.llm_provider == "openai":
            _llm = OpenAICompatLLM(
                s.llm_model, s.openai_base_url, s.openai_api_key, s.azure_api_version, s.embedding_model,
                s.llm_timeout_s, s.llm_max_retries, _usage_sink,
            )
        else:
            _llm = FakeLLM(usage_sink=_usage_sink)
    return _llm


def set_llm(llm: LLM | None) -> None:
    """Override the LLM (tests)."""
    global _llm
    _llm = llm


__all__ = ["LLM", "LLMError", "get_llm", "set_llm", "FakeLLM", "BedrockLLM", "OpenAICompatLLM"]
