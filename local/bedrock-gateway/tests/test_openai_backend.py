"""OpenAI-compatible backend against a stub: message roles, enable_thinking,
<think> splitting, tool calls in Qwen's template form, SSE."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import threading
import time

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

# app.* is imported inside the tests: importing it at collection would freeze
# ollama_backend.OLLAMA_URL before test_gateway's fixture sets it.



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

SEEN: list[dict] = []
stub = FastAPI()


@stub.get("/v1/models")
async def _models():
    return {"object": "list", "data": [{"id": "qwen4-35b-a3b", "object": "model"}]}


@stub.post("/v1/chat/completions")
async def _chat(request: Request):
    body = await request.json()
    SEEN.append({"auth": request.headers.get("authorization"), **body})
    system = body["messages"][0]["content"] if body["messages"][0]["role"] == "system" else ""
    last = body["messages"][-1]["content"]
    if "# Tools" in system and "<tool_response>" not in last:
        answer = '<think>need data</think>\n<tool_call>{"name": "run_sql", "arguments": {"q": "SELECT 1"}}</tool_call>'
    else:
        answer = "<think>easy</think>\n\n{\"ok\": true}"
    if not body.get("stream"):
        return {"choices": [{"message": {"role": "assistant", "content": answer}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18}}

    def sse():
        for piece in ("<thi", "nk>ea", "sy</th", "ink>\n\n{\"ok\"", ": true}"):
            yield f"data: {json.dumps({'choices': [{'delta': {'content': piece}, 'finish_reason': None}]})}\n\n"
        yield f"data: {json.dumps({'choices': [{'delta': {}, 'finish_reason': 'stop'}]})}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(sse(), media_type="text/event-stream")


@pytest.fixture(scope="module")
def llm(monkeypatch_module):
    port = _free_port()
    _serve(stub, port)
    monkeypatch_module.setenv("LLM_BASE_URL", f"http://127.0.0.1:{port}/v1")
    monkeypatch_module.setenv("LLM_KEEP_LOOPBACK", "1")  # the stub runs in this process, even in Docker
    monkeypatch_module.delenv("LLM_MODEL", raising=False)
    return port


@pytest.fixture(scope="module")
def monkeypatch_module():
    mp = pytest.MonkeyPatch()
    yield mp
    mp.undo()


def run(coro_fn):
    from app.openai_backend import OpenAIBackend

    async def go():
        async with httpx.AsyncClient() as c:
            return await coro_fn(OpenAIBackend(c), c)
    return asyncio.run(go())


TOOLS = {"tools": [{"toolSpec": {"name": "run_sql", "description": "SQL", "inputSchema": {"json": {"type": "object"}}}}]}


def test_probe_lists_model(llm):
    from app.openai_backend import probe
    ok, msg = run(lambda b, c: probe(c))
    assert ok, msg


def test_converse_sends_roles_and_strips_think(llm):
    SEEN.clear()
    req = {"system": [{"text": "answer in JSON"}],
           "messages": [{"role": "user", "content": [{"text": "first"}]},
                        {"role": "assistant", "content": [{"text": "ok"}]},
                        {"role": "user", "content": [{"text": "second"}]}],
           "inferenceConfig": {"maxTokens": 50, "temperature": 0.0}}
    out = run(lambda b, c: b.converse(req, "qwen4-35b-a3b", {"think": False}))
    sent = SEEN[-1]
    assert sent["messages"] == [{"role": "system", "content": "answer in JSON"},
                                {"role": "user", "content": "first"},
                                {"role": "assistant", "content": "ok"},
                                {"role": "user", "content": "second"}]
    assert sent["enable_thinking"] is False and sent["chat_template_kwargs"] == {"enable_thinking": False}
    assert sent["max_tokens"] == 50 and sent["temperature"] == 0.0 and sent["auth"] == "Bearer local"
    content = out["output"]["message"]["content"]
    assert content[0] == {"reasoningContent": {"reasoningText": {"text": "easy"}}}
    assert json.loads(content[1]["text"]) == {"ok": True}
    assert out["stopReason"] == "end_turn" and out["usage"]["totalTokens"] == 18


def test_think_omitted_without_route_option(llm):
    SEEN.clear()
    run(lambda b, c: b.converse({"messages": [{"role": "user", "content": [{"text": "x"}]}]}, "qwen4-35b-a3b", {}))
    assert "enable_thinking" not in SEEN[-1] and "chat_template_kwargs" not in SEEN[-1]
    assert len(SEEN[-1]["messages"]) == 1
    assert SEEN[-1]["max_tokens"] == 8192  # always capped


def test_tool_call_roundtrip(llm):
    req = {"messages": [{"role": "user", "content": [{"text": "how many?"}]}], "toolConfig": TOOLS}
    out = run(lambda b, c: b.converse(req, "qwen4-35b-a3b", {}))
    assert out["stopReason"] == "tool_use"
    tu = out["output"]["message"]["content"][-1]["toolUse"]
    assert tu["name"] == "run_sql" and tu["input"] == {"q": "SELECT 1"}
    req["messages"] += [out["output"]["message"], {"role": "user", "content": [
        {"toolResult": {"toolUseId": tu["toolUseId"], "content": [{"json": {"rows": 1}}]}}]}]
    from app.openai_backend import build_messages
    msgs = build_messages(req)
    assert msgs[0]["role"] == "system" and "run_sql" in msgs[0]["content"]
    assert msgs[2]["role"] == "assistant" and '<tool_call>\n{"name": "run_sql"' in msgs[2]["content"]
    assert msgs[3]["role"] == "user" and msgs[3]["content"].startswith("<tool_response>")
    again = run(lambda b, c: b.converse(req, "qwen4-35b-a3b", {}))
    assert again["stopReason"] == "end_turn"


def test_stream_separates_think_across_deltas(llm):
    req = {"messages": [{"role": "user", "content": [{"text": "hi"}]}]}

    async def collect(b, c):
        return [e async for e in b.converse_stream(req, "qwen4-35b-a3b", {})]

    events = run(collect)
    deltas = [body["delta"] for name, body in events if name == "contentBlockDelta"]
    reasoning = "".join(d.get("reasoningContent", {}).get("text", "") for d in deltas)
    text = "".join(d.get("text", "") for d in deltas)
    assert reasoning == "easy" and json.loads(text) == {"ok": True}
    assert events[0] == ("messageStart", {"role": "assistant"})
    assert ("messageStop", {"stopReason": "end_turn"}) in events


def test_split_think_edge_cases():
    from app.openai_backend import _ThinkSplitter, split_think
    assert split_think("plain") == ("", "plain")
    assert split_think("<think>cut off") == ("cut off", "")
    s = _ThinkSplitter()
    out = s.feed("no") + s.feed(" think")
    assert out == [("text", "no"), ("text", " think")]


def test_router_prefers_local_llm_over_ollama():
    from app.routing import Router
    path = os.path.join(os.path.dirname(__file__), "..", "routes.yaml")
    on = Router.from_file(path, {"openai", "ollama"})
    off = Router.from_file(path, {"ollama"})
    bulk = on.resolve("bulk", "claude-haiku")[1]
    assert bulk.backend == "openai" and bulk.options == {"think": False}
    assert on.resolve("default", "claude-sonnet-5")[1].options == {"think": True}
    assert on.resolve("default", "claude-sonnet-5")[1].backend == "openai"
    assert on.resolve("vision", "x")[1].backend == "ollama"
    assert off.resolve("bulk", "claude-haiku")[1].backend == "ollama"


def test_images_refused():
    from app.errors import BedrockError
    from app.openai_backend import build_messages
    req = {"messages": [{"role": "user", "content": [{"image": {"format": "png", "source": {"bytes": "aGk="}}}]}]}
    with pytest.raises(BedrockError):
        build_messages(req)


def test_tool_call_without_closing_tag():
    from app.openai_backend import parse_tool_calls
    text, calls = parse_tool_calls('<tool_call>\n{"name": "run_sql", "arguments": {"sql": "SELECT 1"}}')
    assert text == "" and calls[0]["name"] == "run_sql" and calls[0]["input"] == {"sql": "SELECT 1"}
    text, calls = parse_tool_calls('Checking.\n<tool_call>{"name": "a", "arguments": {}}</tool_call>\n'
                                   '<tool_call>{"name": "b", "arguments": "{\\"x\\": 1}"}</tool_call>')
    assert text == "Checking." and [c["name"] for c in calls] == ["a", "b"] and calls[1]["input"] == {"x": 1}
    assert parse_tool_calls("<tool_call>{}") == ("<tool_call>{}", [])


def test_tool_call_other_forms():
    from app.openai_backend import parse_tool_calls
    xml = ("I'll query.<tool_call>\n<function=run_sql>\n<parameter=sql>\nSELECT 1;\n</parameter>\n"
           "<parameter=limit>\n5\n</parameter>\n</function>\n</tool_call>")
    text, calls = parse_tool_calls(xml)
    assert text == "I'll query." and calls[0]["name"] == "run_sql"
    assert calls[0]["input"] == {"sql": "SELECT 1;", "limit": 5}
    special = 'Ok.<tool_call><\uff5cbegin\u2581of\u2581sentence\uff5c>run_sql<\uff5cend\u2581of\u2581sentence\uff5c>{"sql": "SELECT 2"}'
    text, calls = parse_tool_calls(special)
    assert text == "Ok." and calls[0]["name"] == "run_sql" and calls[0]["input"] == {"sql": "SELECT 2"}
    plural = 'Sure.\n<tool_calls>\n[{"name": "a", "arguments": {"x": 1}}, {"name": "b", "arguments": {}}]\n</tool_calls>'
    text, calls = parse_tool_calls(plural)
    assert text == "Sure." and [(c["name"], c["input"]) for c in calls] == [("a", {"x": 1}), ("b", {})]
