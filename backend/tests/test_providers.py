import json

import httpx
import pytest

from graphbuilder.llm import AnthropicLLM, FakeLLM, LLMError, RouterLLM, parse_routes
from graphbuilder.llm.providers import split_route
from graphbuilder.pipeline.extract import ExtractionResult


def test_anthropic_forces_tool_and_parses_input():
    seen = {}

    def handler(req: httpx.Request):
        seen["headers"], seen["body"] = req.headers, json.loads(req.content)
        return httpx.Response(200, json={
            "content": [{"type": "tool_use", "name": "ExtractionResult", "input": {"entities": [], "relations": []}}],
            "usage": {"input_tokens": 1200, "output_tokens": 30}})

    llm = AnthropicLLM("claude-fable-5-1", "sk-test", transport=httpx.MockTransport(handler), max_retries=0)
    out = llm.structured("sys", "user", ExtractionResult)
    assert out.entities == []
    assert seen["headers"]["x-api-key"] == "sk-test" and seen["headers"]["anthropic-version"] == "2023-06-01"
    b = seen["body"]
    assert b["model"] == "claude-fable-5-1" and b["system"] == "sys"
    assert b["tool_choice"] == {"type": "tool", "name": "ExtractionResult"}
    assert b["tools"][0]["input_schema"]["type"] == "object"


def test_anthropic_text_and_errors():
    llm = AnthropicLLM("m", "k", transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"content": [{"type": "text", "text": "hello"}], "usage": {}})), max_retries=0)
    assert llm.text("s", "u") == "hello"
    bad = AnthropicLLM("m", "k", transport=httpx.MockTransport(lambda r: httpx.Response(401, text="invalid x-api-key")),
                       max_retries=0)
    with pytest.raises(LLMError, match="401"):
        bad.text("s", "u")
    with pytest.raises(LLMError, match="GB_ANTHROPIC_API_KEY"):
        AnthropicLLM("m", "")


def test_split_route():
    assert split_route("anthropic:claude-fable-5-1") == ("anthropic", "claude-fable-5-1")
    assert split_route("ollama:qwen2.5:14b") == ("ollama", "qwen2.5:14b")
    assert split_route("qwen2.5:14b") == (None, "qwen2.5:14b")


def test_router_sends_each_task_to_its_provider():
    local = FakeLLM({"ExtractionResult": lambda s, u: {"entities": [], "relations": []}, "text": lambda s, u: "local"})
    local.model = "qwen2.5:14b"
    frontier = FakeLLM({"SchemaProposal": lambda s, u: {"classes": [], "relations": []}})
    frontier.model = "claude-fable-5-1"
    r = RouterLLM("ollama", {"ollama": local, "anthropic": frontier},
                  parse_routes("schema=anthropic:claude-fable-5-1,extract=qwen2.5:14b"))
    from graphbuilder.pipeline.extract import SchemaProposal

    r.structured("s", "u", SchemaProposal, purpose="schema")
    r.structured("s", "u", ExtractionResult, purpose="extract")
    assert r.text("s", "u", purpose="chat") == "local"
    assert [k for k, _ in frontier.calls] == ["SchemaProposal"]
    assert [k for k, _ in local.calls] == ["ExtractionResult", "text"]
    assert r.model_for("schema") == "anthropic:claude-fable-5-1" and r.model_for("chat") == "ollama:qwen2.5:14b"


def _foundry_handler(seen):
    def handler(req: httpx.Request):
        seen.append(req)
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"entities": [], "relations": []}'}}],
                                         "usage": {"prompt_tokens": 10, "completion_tokens": 5}})
    return handler


def test_foundry_api_key_v1_endpoint_and_deployment_name():
    from graphbuilder.llm import FoundryLLM

    seen = []
    llm = FoundryLLM("gpt-ontology-prod", "https://contoso.openai.azure.com/openai", "azure-key",
                     transport=httpx.MockTransport(_foundry_handler(seen)), max_retries=0)
    llm.structured("s", "u", ExtractionResult)
    req = seen[0]
    assert str(req.url) == "https://contoso.openai.azure.com/openai/v1/chat/completions"   # /v1 appended, no api-version
    assert req.headers["api-key"] == "azure-key" and "authorization" not in req.headers
    body = json.loads(req.content)
    assert body["model"] == "gpt-ontology-prod" and body["response_format"]["type"] == "json_schema"


def test_foundry_keyless_entra_id_token_refresh():
    import time

    from graphbuilder.llm import FoundryLLM

    class Tok:
        def __init__(self, t, exp):
            self.token, self.expires_on = t, exp

    class Cred:
        def __init__(self):
            self.calls = []

        def get_token(self, scope):
            self.calls.append(scope)
            return Tok(f"tok{len(self.calls)}", time.time() + (60 if len(self.calls) == 1 else 3600))

    seen, cred = [], Cred()
    llm = FoundryLLM("dep", "https://contoso.services.ai.azure.com/openai/v1", "", credential=cred,
                     transport=httpx.MockTransport(_foundry_handler(seen)), max_retries=0)
    llm.text("s", "u")
    llm.text("s", "u")   # first token expires within 5 min -> refreshed
    llm.text("s", "u")   # second token valid for an hour -> reused
    assert [r.headers["authorization"] for r in seen] == ["Bearer tok1", "Bearer tok2", "Bearer tok2"]
    assert cred.calls == ["https://cognitiveservices.azure.com/.default"] * 2
    assert "api-key" not in seen[0].headers


def test_foundry_requires_endpoint():
    from graphbuilder.llm import FoundryLLM

    with pytest.raises(LLMError, match="GB_FOUNDRY_BASE_URL"):
        FoundryLLM("dep", "")
