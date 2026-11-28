"""LLM layer: base retry/validation loop, provider adapters (Bedrock, OpenAI-compatible, Foundry, Anthropic),
router edge cases, provider factory and get_llm routing."""

import io
import json

import httpx
import pytest
from pydantic import BaseModel

import graphbuilder.llm as llm_pkg
from graphbuilder.config import get_settings
from graphbuilder.db import LlmCall, session_scope
from graphbuilder.llm import (
    AnthropicLLM,
    BedrockLLM,
    FakeLLM,
    FoundryLLM,
    LLMError,
    OllamaLLM,
    OpenAICompatLLM,
    RouterLLM,
    build_provider,
    get_llm,
    set_llm,
)
from graphbuilder.llm import providers as prov
from graphbuilder.llm.base import LLMResult, _strip_fences


class Pair(BaseModel):
    a: int
    b: str


@pytest.fixture
def no_sleep(monkeypatch):
    waits = []
    monkeypatch.setattr(prov.time, "sleep", lambda s: waits.append(s))
    return waits


@pytest.fixture
def reset_llm():
    set_llm(None)
    yield
    set_llm(None)


# ── base.LLM ────────────────────────────────────────────────────────────────

def test_strip_fences_variants():
    assert _strip_fences('```json\n{"a": 1}\n```') == '{"a": 1}'
    assert _strip_fences('Sure! here: {"a": 1}') == '{"a": 1}'
    assert _strip_fences("noise [1, 2]") == "[1, 2]"
    assert _strip_fences("plain") == "plain"


def test_structured_repairs_invalid_output_and_records_usage():
    sink, answers = [], iter(["not json at all", '```json\n{"a": 1, "b": "x"}\n```'])
    llm = FakeLLM({"Pair": lambda s, u: next(answers)}, usage_sink=lambda *a: sink.append(a))
    out = llm.structured("sys", "question", Pair, purpose="extract", workspace_id="w1")
    assert out == Pair(a=1, b="x")
    assert "Your previous answer was invalid" in llm.calls[1][1]          # error fed back on retry
    assert [(r[0], r[5], r[6]) for r in sink] == [("extract", False, "w1"), ("extract", True, "w1")]
    assert sink[1][1] == "fake" and sink[1][3] == 50


def test_structured_gives_up_after_retries():
    llm = FakeLLM({"Pair": lambda s, u: {"a": "not-an-int"}})
    with pytest.raises(LLMError, match="failed schema validation"):
        llm.structured("s", "u", Pair, retries=2)
    assert len(llm.calls) == 3


def test_generate_errors_are_recorded_and_reraised():
    sink = []
    llm = FakeLLM({}, usage_sink=lambda *a: sink.append(a))
    with pytest.raises(LLMError, match="no handler for Pair"):
        llm.structured("s", "u", Pair, purpose="p")

    def boom(s, u):
        raise RuntimeError("down")

    llm.handlers["text"] = boom
    with pytest.raises(RuntimeError):
        llm.text("s", "u", purpose="t")
    assert [(r[0], r[5]) for r in sink] == [("p", False), ("t", False)]


def test_fake_defaults_and_base_embed():
    llm = FakeLLM()
    assert "no LLM configured" in llm.text("s", "u")
    assert llm.embed(["x"]) is None
    assert FakeLLM(embedder=lambda t: [[1.0]] * len(t)).embed(["a", "b"]) == [[1.0], [1.0]]
    llm.routes = {"chat": "small"}
    assert llm.model_for("chat") == "small" and llm.model_for("extract") == "fake"

    class Minimal(prov.LLM):
        def _generate(self, *a, **k):
            return LLMResult("x")

    assert Minimal().embed(["x"]) is None


# ── retry helper ────────────────────────────────────────────────────────────

def test_retry_honours_retry_after_and_gives_up(no_sleep):
    calls = []
    resp = httpx.Response(429, headers={"retry-after": "7"}, text="slow down")

    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise prov._Retryable(resp)
        return "ok"

    assert prov._retry(flaky, 0, (httpx.TransportError,)) == "ok"
    assert no_sleep == [7, 7]                                            # server's Retry-After beats our 1s/2s
    e = prov._Retryable(httpx.Response(503, text="x" * 500))
    assert e.wait is None and "retryable 503" in str(e) and len(str(e)) < 240

    def always():
        raise httpx.ConnectError("nope")

    no_sleep.clear()
    with pytest.raises(httpx.ConnectError):
        prov._retry(always, 1, (httpx.TransportError,))
    assert no_sleep == [1.0, 2.0, 4.0, 8.0]                               # min 4 retries, exponential backoff


# ── OpenAI-compatible ───────────────────────────────────────────────────────

def _mock(llm, handler):
    llm._http = httpx.Client(base_url=llm._http.base_url, headers=llm._http.headers,
                             transport=httpx.MockTransport(handler))
    return llm


def test_openai_compat_chat_embed_and_errors(no_sleep):
    seen, status = [], iter([503, 200, 200, 400])

    def handler(req):
        seen.append(req)
        code = next(status)
        if code != 200:
            return httpx.Response(code, text="bad request" if code == 400 else "busy")
        if req.url.path.endswith("/embeddings"):
            return httpx.Response(200, json={"data": [{"index": 1, "embedding": [2.0]}, {"index": 0, "embedding": [1.0]}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"a": 3, "b": "y"}'}}],
                                         "usage": {"prompt_tokens": 11, "completion_tokens": 4}})

    llm = _mock(OpenAICompatLLM("gpt-x", "https://api.example/v1/", "sk", embedding_model="emb", max_retries=0,
                                extra_body={"reasoning_effort": "low"}), handler)
    assert llm.structured("s", "u", Pair) == Pair(a=3, b="y")
    body = json.loads(seen[1].content)
    assert seen[1].headers["authorization"] == "Bearer sk" and body["model"] == "gpt-x"
    assert body["reasoning_effort"] == "low" and body["response_format"]["json_schema"]["name"] == "Pair"
    assert no_sleep == [1.0]                                               # one retry on 503
    assert llm.embed(["a" * 9000, "b"]) == [[1.0], [2.0]]                  # sorted by index
    eb = json.loads(seen[2].content)
    assert eb["model"] == "emb" and len(eb["input"][0]) == 8000
    with pytest.raises(LLMError, match="LLM HTTP 400: bad request"):
        llm.text("s", "u")
    assert OpenAICompatLLM("m", "https://x", "k").embed(["a"]) is None
    assert OpenAICompatLLM("m", "https://x", "k")._auth_headers() == {}


def test_openai_compat_azure_mode():
    seen = []

    def handler(req):
        seen.append(req)
        if req.url.path.endswith("/embeddings"):
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.5]}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": None}}]})

    llm = _mock(OpenAICompatLLM("dep", "https://res.openai.azure.com/openai/deployments/dep", "azkey",
                                azure_api_version="2024-06-01", embedding_model="e"), handler)
    assert llm.text("s", "u") == ""                                        # null content -> empty string
    assert seen[0].url.params["api-version"] == "2024-06-01" and seen[0].headers["api-key"] == "azkey"
    assert "model" not in json.loads(seen[0].content)
    assert llm.embed(["x"]) == [[0.5]] and "model" not in json.loads(seen[1].content)


def test_foundry_default_credential_and_url_normalisation(monkeypatch):
    import azure.identity

    class Tok:
        token, expires_on = "entra", 9_999_999_999

    class Cred:
        def get_token(self, scope):
            return Tok()

    monkeypatch.setattr(azure.identity, "DefaultAzureCredential", Cred)
    seen = []
    llm = FoundryLLM("dep", "https://r.services.ai.azure.com", transport=httpx.MockTransport(
        lambda r: seen.append(r) or httpx.Response(200, json={"choices": [{"message": {"content": "hi"}}]})))
    assert llm.text("s", "u") == "hi"
    assert str(seen[0].url) == "https://r.services.ai.azure.com/openai/v1/chat/completions"
    assert seen[0].headers["authorization"] == "Bearer entra"
    assert str(FoundryLLM("d", "https://r.openai.azure.com/openai", "k")._http.base_url).rstrip("/").endswith("/openai/v1")


# ── Anthropic ───────────────────────────────────────────────────────────────

def test_anthropic_retries_overloaded_then_parses_text(no_sleep):
    codes = iter([529, 200])

    def handler(req):
        if next(codes) == 529:
            return httpx.Response(529, headers={"retry-after-ms": "1500"}, text="overloaded")
        return httpx.Response(200, json={"content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}],
                                         "usage": {"input_tokens": 3, "output_tokens": 2}})

    llm = AnthropicLLM("m", "k", transport=httpx.MockTransport(handler), max_retries=0)
    assert llm.text("s", "u") == "ab" and no_sleep == [1.5]


# ── Bedrock ─────────────────────────────────────────────────────────────────

class FakeBedrock:
    def __init__(self, content):
        self.content, self.requests = content, []

    def converse(self, **req):
        self.requests.append(req)
        return {"output": {"message": {"content": self.content}}, "usage": {"inputTokens": 9, "outputTokens": 3}}

    def invoke_model(self, **kw):
        self.requests.append(kw)
        return {"body": io.BytesIO(json.dumps({"embedding": [len(json.loads(kw["body"])["inputText"])]}).encode())}


def test_bedrock_tool_use_text_and_embeddings():
    sink = []
    llm = BedrockLLM("anthropic.claude", "us-east-1", embedding_model="titan", max_retries=1,
                     usage_sink=lambda *a: sink.append(a))
    llm._client = FakeBedrock([{"toolUse": {"input": {"a": 5, "b": "z"}}}])
    assert llm.structured("sys", "u", Pair) == Pair(a=5, b="z")
    req = llm._client.requests[0]
    assert req["modelId"] == "anthropic.claude" and req["system"] == [{"text": "sys"}]
    assert req["toolConfig"]["toolChoice"] == {"tool": {"name": "Pair"}}
    assert sink[0][2:4] == (9, 3)
    llm._client = FakeBedrock([{"text": "hel"}, {"text": "lo"}])
    assert llm.text("s", "u") == "hello" and "toolConfig" not in llm._client.requests[0]
    assert llm.embed(["abc", "x" * 9000]) == [[3], [8000]]
    assert BedrockLLM("m", "us-east-1").embed(["a"]) is None


# ── Router ──────────────────────────────────────────────────────────────────

def test_router_edge_cases():
    a = FakeLLM({"text": lambda s, u: "A"}, embedder=lambda t: [[0.1]])
    a.model = "base"
    r = RouterLLM("ollama", {"ollama": a}, {"chat": "anthropic:claude"})
    with pytest.raises(LLMError, match="no provider configured"):
        r.text("s", "u", purpose="chat")
    assert r.text("s", "u", purpose="other") == "A" and r.embed(["x"]) == [[0.1]]
    with pytest.raises(LLMError, match="no provider lists models"):
        r.list_models()

    class Lister(FakeLLM):
        def list_models(self):
            return [{"name": "qwen"}]

    assert RouterLLM("ollama", {"ollama": Lister()}, {}).list_models() == [{"name": "qwen"}]


# ── factory / get_llm ───────────────────────────────────────────────────────

def _settings(**kw):
    return get_settings().model_copy(update=kw)


def test_build_provider_each_backend():
    s = _settings(openai_api_key="k", anthropic_api_key="ak", vllm_base_url="http://vllm:8000/v1",
                  vllm_extra_body={"reasoning_effort": "low"}, foundry_base_url="https://r.openai.azure.com",
                  foundry_api_key="fk", gemini_api_key="g", llm_timeout_s=10)
    o = build_provider("openai", s, "")
    assert isinstance(o, OpenAICompatLLM) and o.model == "gpt-4o"
    v = build_provider("vllm", s, "", {"extract": "small"})
    assert v.model == "openai/gpt-oss-120b" and v._extra == {"reasoning_effort": "low"} and v.routes == {"extract": "small"}
    assert v._http.timeout.read == 300                                     # self-hosted: at least 300 s
    assert build_provider("gemini", s, "gemini-x").model == "gemini-x"
    assert isinstance(build_provider("foundry", s, "dep"), FoundryLLM)
    assert build_provider("anthropic", s, "").model == "claude-sonnet-5-5"
    assert isinstance(build_provider("ollama", s, ""), OllamaLLM)
    assert isinstance(build_provider("bedrock", s, ""), BedrockLLM)
    assert isinstance(build_provider("fake", s, ""), FakeLLM)
    with pytest.raises(LLMError, match="GB_VLLM_BASE_URL"):
        build_provider("vllm", _settings(vllm_base_url=""), "")
    with pytest.raises(LLMError, match="Gemini model id"):
        build_provider("gemini", s, "")
    with pytest.raises(LLMError, match="deployment name"):
        build_provider("foundry", s, "")


def test_get_llm_single_and_mixed_providers(monkeypatch, reset_llm):
    st = get_settings()
    monkeypatch.setattr(st, "llm_provider", "fake")
    monkeypatch.setattr(st, "llm_model_routes", "extract=small-model")
    one = get_llm()
    assert isinstance(one, FakeLLM) and get_llm() is one                 # cached
    set_llm(None)
    monkeypatch.setattr(st, "llm_provider", "ollama")
    monkeypatch.setattr(st, "anthropic_api_key", "ak")
    monkeypatch.setattr(st, "llm_model_routes", "schema=anthropic:claude-fable-5-1,chat=anthropic:claude-x,extract=qwen")
    r = get_llm()
    assert isinstance(r, RouterLLM) and set(r.providers) == {"ollama", "anthropic"}
    assert r.providers["anthropic"].model == "claude-fable-5-1"           # first route naming that provider
    assert r.model_for("extract") == "ollama:qwen" and r.model_for("schema") == "anthropic:claude-fable-5-1"


def test_usage_sink_writes_llm_calls(client):
    llm_pkg._usage_sink("extract", "m1", 10, 5, 120, True, "ws-u")
    with session_scope() as s:
        row = s.query(LlmCall).filter_by(workspace_id="ws-u").one()
        assert (row.purpose, row.model, row.input_tokens, row.output_tokens, row.ok) == ("extract", "m1", 10, 5, True)
