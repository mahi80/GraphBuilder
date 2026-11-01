from __future__ import annotations

from ..config import get_settings
from .base import LLM, LLMError
from .ollama import OllamaLLM
from .providers import AnthropicLLM, BedrockLLM, FakeLLM, FoundryLLM, OpenAICompatLLM, RouterLLM, split_route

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
    "anthropic": "claude-sonnet-5-5",
    "gemini": "",   # set GB_LLM_MODEL to a current Gemini model id
    "foundry": "",  # set GB_LLM_MODEL to your Foundry deployment name
    "vllm": "openai/gpt-oss-120b",   # whatever `vllm serve <model>` was started with
}


def build_provider(name: str, s, model: str, routes: dict[str, str] | None = None) -> LLM:
    model = model or DEFAULT_MODELS.get(name, "")
    if name == "bedrock":
        return BedrockLLM(model, s.aws_region, s.embedding_model, s.llm_max_retries, _usage_sink, routes)
    if name == "openai":
        return OpenAICompatLLM(model, s.openai_base_url, s.openai_api_key, s.azure_api_version, s.embedding_model,
                               s.llm_timeout_s, s.llm_max_retries, _usage_sink, routes)
    if name == "vllm":
        # self-hosted open model (vLLM / SGLang / TGI / NVIDIA NIM: any OpenAI-compatible server), e.g. on AKS GPUs
        if not s.vllm_base_url:
            raise LLMError("set GB_VLLM_BASE_URL, e.g. http://vllm.graphbuilder.svc:8000/v1")
        return OpenAICompatLLM(model, s.vllm_base_url, s.vllm_api_key or "none", "", s.vllm_embedding_model,
                               max(s.llm_timeout_s, 300), s.llm_max_retries, _usage_sink, routes,
                               extra_body=s.vllm_extra_body)
    if name == "gemini":
        if not model:
            raise LLMError("set GB_LLM_MODEL (or a gemini: route) to a Gemini model id")
        return OpenAICompatLLM(model, s.gemini_base_url, s.gemini_api_key, "", "", s.llm_timeout_s,
                               s.llm_max_retries, _usage_sink, routes)
    if name == "foundry":
        if not model:
            raise LLMError("set GB_LLM_MODEL (or a foundry: route) to your Azure AI Foundry deployment name")
        return FoundryLLM(model, s.foundry_base_url, s.foundry_api_key, scope=s.foundry_scope,
                          embedding_model=s.embedding_model, timeout=s.llm_timeout_s, max_retries=s.llm_max_retries,
                          usage_sink=_usage_sink, routes=routes)
    if name == "anthropic":
        return AnthropicLLM(model, s.anthropic_api_key, s.anthropic_base_url, max(s.llm_timeout_s, 300),
                            s.llm_max_retries, _usage_sink, routes)
    if name == "ollama":
        return OllamaLLM(model, s.ollama_base_url, embedding_model=s.embedding_model, num_ctx=s.ollama_num_ctx,
                         keep_alive=s.ollama_keep_alive, timeout=max(s.llm_timeout_s, 300),
                         max_retries=s.llm_max_retries, usage_sink=_usage_sink, routes=routes)
    return FakeLLM(usage_sink=_usage_sink)


def get_llm() -> LLM:
    global _llm
    if _llm is None:
        s = get_settings()
        routes = parse_routes(s.llm_model_routes)
        default = s.llm_provider
        others = {p for p, _ in (split_route(v) for v in routes.values()) if p and p != default}
        if not others:
            _llm = build_provider(default, s, s.llm_model, routes)
        else:
            # mixed providers: e.g. ollama for bulk extraction + anthropic for ontology induction
            providers = {default: build_provider(default, s, s.llm_model)}
            for p in others:
                first = next(m for prov, m in (split_route(v) for v in routes.values()) if prov == p)
                providers[p] = build_provider(p, s, first)
            _llm = RouterLLM(default, providers, routes, _usage_sink)
    return _llm


def set_llm(llm: LLM | None) -> None:
    """Override the LLM (tests)."""
    global _llm
    _llm = llm


__all__ = ["LLM", "LLMError", "get_llm", "set_llm", "parse_routes", "build_provider", "FakeLLM", "BedrockLLM",
           "OpenAICompatLLM", "OllamaLLM", "AnthropicLLM", "FoundryLLM", "RouterLLM"]
