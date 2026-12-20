"""End-to-end tests: real boto3 bedrock-runtime client -> gateway -> stub Ollama / Anthropic.

They check what matters for the COA code: botocore accepts the gateway's responses
(JSON shapes, event-stream framing, error types) and the /p/<profile> prefix routing.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from pathlib import Path

import boto3
import pytest
import uvicorn
from botocore.config import Config
from botocore.exceptions import ClientError
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

CALLS: list[dict] = []


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _serve(app, port: int) -> None:
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.1).close()
            return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError(f"server on {port} did not start")


# ---- stub Ollama -----------------------------------------------------------------
ollama = FastAPI()


@ollama.post("/api/chat")
async def _chat(request: Request):
    body = await request.json()
    CALLS.append({"backend": "ollama", **body})
    if body["model"] == "missing":
        return JSONResponse({"error": "model 'missing' not found"}, status_code=404)
    wants_tool = bool(body.get("tools"))
    message = (
        {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "run_sql", "arguments": {"q": "SELECT 1"}}}]}
        if wants_tool
        else {"role": "assistant", "content": "hola desde ollama"}
    )
    if not body.get("stream"):
        return {"message": message, "done": True, "done_reason": "stop", "prompt_eval_count": 7, "eval_count": 3}

    def chunks():
        if wants_tool:
            yield json.dumps({"message": message, "done": False}) + "\n"
        else:
            for piece in ("hola ", "desde ", "ollama"):
                yield json.dumps({"message": {"role": "assistant", "content": piece}, "done": False}) + "\n"
        yield json.dumps({"message": {"role": "assistant", "content": ""}, "done": True, "done_reason": "stop",
                          "prompt_eval_count": 7, "eval_count": 3}) + "\n"

    return StreamingResponse(chunks(), media_type="application/x-ndjson")


@ollama.post("/api/embed")
async def _embed(request: Request):
    body = await request.json()
    CALLS.append({"backend": "ollama-embed", **body})
    return {"embeddings": [[1.0] * 1024 for _ in body["input"]]}


# ---- stub Anthropic --------------------------------------------------------------
anthropic = FastAPI()


@anthropic.post("/v1/messages")
async def _messages(request: Request):
    body = await request.json()
    CALLS.append({"backend": "anthropic", "headers": dict(request.headers), **body})
    if body.get("max_tokens") == 1:
        return JSONResponse({"type": "error", "error": {"type": "rate_limit_error", "message": "slow down"}}, status_code=429)
    if not body.get("stream"):
        content = [{"type": "text", "text": "hola desde claude"}]
        stop = "end_turn"
        if body.get("tools"):
            content.append({"type": "tool_use", "id": "toolu_1", "name": "run_sql", "input": {"q": "SELECT 1"}})
            stop = "tool_use"
        return {"content": content, "stop_reason": stop, "usage": {"input_tokens": 10, "output_tokens": 5}}

    def sse():
        events = [
            ("message_start", {"message": {"usage": {"input_tokens": 10, "output_tokens": 0}}}),
            ("content_block_start", {"index": 0, "content_block": {"type": "text", "text": ""}}),
            ("content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": "hola "}}),
            ("content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": "claude"}}),
            ("content_block_stop", {"index": 0}),
            ("content_block_start", {"index": 1, "content_block": {"type": "tool_use", "id": "toolu_2", "name": "run_sql"}}),
            ("content_block_delta", {"index": 1, "delta": {"type": "input_json_delta", "partial_json": "{\"q\": "}}),
            ("content_block_delta", {"index": 1, "delta": {"type": "input_json_delta", "partial_json": "\"SELECT 1\"}"}}),
            ("content_block_stop", {"index": 1}),
            ("message_delta", {"delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 9}}),
            ("message_stop", {}),
        ]
        for name, data in events:
            yield f"event: {name}\ndata: {json.dumps(data)}\n\n"

    return StreamingResponse(sse(), media_type="text/event-stream")


# ---- fixtures --------------------------------------------------------------------
@pytest.fixture(scope="session")
def gateway_url():
    o_port, a_port, g_port = _free_port(), _free_port(), _free_port()
    _serve(ollama, o_port)
    _serve(anthropic, a_port)
    os.environ["OLLAMA_URL"] = f"http://127.0.0.1:{o_port}"
    os.environ["ANTHROPIC_BASE_URL"] = f"http://127.0.0.1:{a_port}"
    os.environ["ANTHROPIC_API_KEY"] = "test-key"
    os.environ["GATEWAY_ROUTES"] = str(Path(__file__).parent.parent / "routes.yaml")
    from app import anthropic_backend, ollama_backend
    from app.main import app  # imported after env is set: backends read it at import

    # another test module may have imported the backends first: point them at the stubs
    ollama_backend.OLLAMA_URL = os.environ["OLLAMA_URL"]
    anthropic_backend.API_URL = f"{os.environ['ANTHROPIC_BASE_URL']}/v1/messages"
    os.environ.pop("LLM_BASE_URL", None)  # these tests expect Ollama behind the bulk profile

    _serve(app, g_port)
    return f"http://127.0.0.1:{g_port}"


def client(url: str):
    return boto3.client(
        "bedrock-runtime", endpoint_url=url, region_name="us-east-1",
        aws_access_key_id="test", aws_secret_access_key="test",
        config=Config(retries={"max_attempts": 1}),
    )


HAIKU = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
MSG = [{"role": "user", "content": [{"text": "hola"}]}]


# ---- tests -----------------------------------------------------------------------
def test_converse_routes_claude_ids_to_anthropic(gateway_url):
    CALLS.clear()
    resp = client(gateway_url).converse(modelId=HAIKU, messages=MSG, system=[{"text": "be brief"}, {"cachePoint": {"type": "default"}}],
                                        inferenceConfig={"maxTokens": 100, "temperature": 0.2, "topP": 0.9})
    assert resp["output"]["message"]["content"] == [{"text": "hola desde claude"}]
    assert resp["usage"] == {"inputTokens": 10, "outputTokens": 5, "totalTokens": 15}
    sent = CALLS[-1]
    assert sent["backend"] == "anthropic" and sent["model"] == "claude-haiku-5-5"
    assert sent["system"] == [{"type": "text", "text": "be brief", "cache_control": {"type": "ephemeral"}}]
    assert sent["temperature"] == 0.2 and "top_p" not in sent
    assert sent["headers"]["x-api-key"] == "test-key"


def test_bulk_profile_prefix_goes_to_ollama(gateway_url):
    CALLS.clear()
    resp = client(f"{gateway_url}/p/bulk").converse(modelId=HAIKU, messages=MSG)
    assert resp["output"]["message"]["content"] == [{"text": "hola desde ollama"}]
    assert CALLS[-1]["backend"] == "ollama" and CALLS[-1]["model"] == "qwen3:30b-a3b-instruct-2507-q4_K_M"


def test_tool_use_roundtrip_with_ollama(gateway_url):
    CALLS.clear()
    tools = {"tools": [{"toolSpec": {"name": "run_sql", "description": "SQL", "inputSchema": {"json": {"type": "object"}}}}],
             "toolChoice": {"any": {}}}
    resp = client(f"{gateway_url}/p/bulk").converse(modelId=HAIKU, messages=MSG, toolConfig=tools)
    assert resp["stopReason"] == "tool_use"
    tu = resp["output"]["message"]["content"][0]["toolUse"]
    assert tu["name"] == "run_sql" and tu["input"] == {"q": "SELECT 1"}
    # second turn: send the tool result back
    history = MSG + [resp["output"]["message"], {"role": "user", "content": [
        {"toolResult": {"toolUseId": tu["toolUseId"], "content": [{"json": {"rows": 1}}]}}]}]
    client(f"{gateway_url}/p/bulk").converse(modelId=HAIKU, messages=history, toolConfig=tools)
    sent = CALLS[-1]["messages"]
    assert sent[0]["role"] == "system" and "run_sql" not in sent[0]["content"]  # toolChoice any -> generic hint
    assert sent[-1] == {"role": "tool", "content": '{"rows": 1}', "tool_name": "run_sql"}


def test_converse_stream_anthropic(gateway_url):
    resp = client(gateway_url).converse_stream(modelId="us.anthropic.claude-sonnet-5", messages=MSG)
    events = list(resp["stream"])
    text = "".join(e["contentBlockDelta"]["delta"].get("text", "") for e in events if "contentBlockDelta" in e)
    tool_json = "".join(e["contentBlockDelta"]["delta"].get("toolUse", {}).get("input", "") for e in events if "contentBlockDelta" in e)
    assert text == "hola claude"
    assert json.loads(tool_json) == {"q": "SELECT 1"}
    assert events[0] == {"messageStart": {"role": "assistant"}}
    assert {"messageStop": {"stopReason": "tool_use"}} in events
    assert events[-1]["metadata"]["usage"]["totalTokens"] == 19


def test_converse_stream_ollama(gateway_url):
    resp = client(f"{gateway_url}/p/bulk").converse_stream(modelId=HAIKU, messages=MSG)
    events = list(resp["stream"])
    text = "".join(e["contentBlockDelta"]["delta"].get("text", "") for e in events if "contentBlockDelta" in e)
    assert text == "hola desde ollama"
    assert events[-1]["metadata"]["usage"]["totalTokens"] == 10


def test_cohere_embeddings_batch(gateway_url):
    body = {"texts": ["a", "b"], "input_type": "search_document", "output_dimension": 1024, "embedding_types": ["float"]}
    resp = client(gateway_url).invoke_model(modelId="us.cohere.embed-v4:0", body=json.dumps(body))
    data = json.loads(resp["body"].read())
    assert len(data["embeddings"]["float"]) == 2 and len(data["embeddings"]["float"][0]) == 1024


def test_titan_embedding_truncates_and_normalises(gateway_url):
    body = {"inputText": "hola", "dimensions": 256, "normalize": True}
    resp = client(gateway_url).invoke_model(modelId="amazon.titan-embed-text-v2:0", body=json.dumps(body))
    vec = json.loads(resp["body"].read())["embedding"]
    assert len(vec) == 256 and abs(sum(x * x for x in vec) - 1.0) < 1e-6


def test_apply_guardrail_never_intervenes(gateway_url):
    resp = client(gateway_url).apply_guardrail(guardrailIdentifier="g1", guardrailVersion="1", source="INPUT",
                                               content=[{"text": {"text": "hola"}}])
    assert resp["action"] == "NONE"


def test_upstream_errors_map_to_bedrock_types(gateway_url):
    with pytest.raises(ClientError) as exc:
        client(gateway_url).converse(modelId=HAIKU, messages=MSG, inferenceConfig={"maxTokens": 1})
    assert exc.value.response["Error"]["Code"] == "ThrottlingException"


def test_unknown_operation_is_validation_error(gateway_url):
    with pytest.raises(ClientError) as exc:
        client(gateway_url).invoke_model(modelId=HAIKU, body=json.dumps({"prompt": "x"}))
    assert exc.value.response["Error"]["Code"] == "ValidationException"
