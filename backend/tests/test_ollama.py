import json

import httpx
import pytest

from graphbuilder.llm import LLMError, OllamaLLM, parse_routes
from graphbuilder.llm.ollama import inline_refs
from graphbuilder.ontology.seeds import load_seed
from graphbuilder.pipeline.extract import ExtractionResult, extract_chunk


def make(handler, **kw):
    return OllamaLLM("llama3.1:8b", "http://ollama:11434", transport=httpx.MockTransport(handler), max_retries=0, **kw)


def test_structured_extraction_uses_schema_numctx_and_routing():
    seen = {}

    def handler(req: httpx.Request):
        body = json.loads(req.content)
        seen.update(body)
        assert req.url.path == "/api/chat"
        out = {"entities": [{"ref": "e1", "class_name": "Regulator", "name": "RBI", "evidence": "RBI", "confidence": 0.9}],
               "relations": []}
        return httpx.Response(200, json={"message": {"content": json.dumps(out)}, "prompt_eval_count": 900,
                                         "eval_count": 40, "done_reason": "stop"})

    llm = make(handler, routes=parse_routes("extract=qwen2.5:7b, chat=llama3.1:8b"), num_ctx=16384)
    res = extract_chunk(llm, load_seed("bfsi"), "The RBI regulates banks.")
    assert isinstance(res, ExtractionResult) and res.entities[0].name == "RBI"
    assert seen["model"] == "qwen2.5:7b"                      # routed per task
    assert seen["options"]["num_ctx"] == 16384 and seen["stream"] is False
    assert seen["format"]["type"] == "object" and "$defs" not in json.dumps(seen["format"])  # refs inlined
    assert llm.model_for("chat") == "llama3.1:8b" and llm.model_for("schema") == "llama3.1:8b"


def test_invalid_json_is_retried_with_feedback():
    calls = []

    def handler(req):
        calls.append(json.loads(req.content))
        content = "not json" if len(calls) == 1 else json.dumps({"entities": [], "relations": []})
        return httpx.Response(200, json={"message": {"content": content}})

    res = make(handler).structured("sys", "user", ExtractionResult, retries=1)
    assert res.entities == [] and len(calls) == 2
    assert "previous answer was invalid" in calls[1]["messages"][1]["content"]


def test_missing_model_and_unreachable_give_actionable_errors():
    llm = make(lambda r: httpx.Response(404, json={"error": "model 'mistral:7b' not found"}))
    with pytest.raises(LLMError, match="ollama pull"):
        llm.text("s", "u")

    def boom(req):
        raise httpx.ConnectError("refused")

    with pytest.raises(LLMError, match="ollama serve"):
        make(boom).text("s", "u")


def test_embeddings_and_list_models():
    def handler(req):
        if req.url.path == "/api/embed":
            n = len(json.loads(req.content)["input"])
            return httpx.Response(200, json={"embeddings": [[0.1, 0.2]] * n})
        return httpx.Response(200, json={"models": [
            {"name": "qwen2.5:7b", "size": 4.7e9, "details": {"family": "qwen2", "parameter_size": "7.6B"}},
            {"name": "mistral:latest", "size": 4.1e9, "details": {"family": "llama", "parameter_size": "7.2B"}}]})

    llm = make(handler, embedding_model="nomic-embed-text")
    assert llm.embed(["a", "b"]) == [[0.1, 0.2], [0.1, 0.2]]
    assert [m["name"] for m in llm.list_models()] == ["qwen2.5:7b", "mistral:latest"]
    assert make(handler).embed(["a"]) is None


def test_inline_refs():
    schema = ExtractionResult.model_json_schema()
    flat = inline_refs(schema)
    assert "$ref" not in json.dumps(flat)
    assert flat["properties"]["entities"]["items"]["properties"]["class_name"]["type"] == "string"
