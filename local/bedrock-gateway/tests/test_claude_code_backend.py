"""claude-code backend: Converse <-> `claude -p` with a fake claude binary."""

from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path

import pytest

from app import claude_code_backend as cc
from app.errors import BedrockError

FAKE = Path(__file__).parent / "fake_claude.py"


@pytest.fixture()
def calls(tmp_path, monkeypatch):
    FAKE.chmod(FAKE.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "test-token")
    monkeypatch.setattr(cc, "CLAUDE_BIN", str(FAKE))
    monkeypatch.setattr(cc, "HOME", str(tmp_path / "home"))
    return lambda: [json.loads(line) for line in log.read_text().splitlines()]


def _converse(req, model="sonnet"):
    return asyncio.run(cc.ClaudeCodeBackend().converse(req, model, {}))


def test_available_needs_binary_and_token(calls, monkeypatch):
    assert cc.available()
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert not cc.available()


def test_text_call_is_isolated(calls):
    resp = _converse({"system": [{"text": "Eres un experto en SQL."}],
                      "messages": [{"role": "user", "content": [{"text": "How many films are there?"}]}]})
    assert resp["output"]["message"]["content"] == [{"text": "hola desde claude code"}]
    assert resp["stopReason"] == "end_turn"
    assert resp["usage"] == {"inputTokens": 110, "outputTokens": 5, "totalTokens": 115}
    [call] = calls()
    args = call["args"]
    assert args[args.index("--model") + 1] == "sonnet"
    assert args[args.index("--system-prompt") + 1] == "Eres un experto en SQL."
    assert args[args.index("--tools") + 1] == "" and "--strict-mcp-config" in args and "--no-session-persistence" in args
    assert "--json-schema" not in args
    assert call["message"]["message"]["content"] == [{"type": "text", "text": "How many films are there?"}]
    assert call["home"].endswith("home") and os.path.basename(call["cwd"]).startswith("cc-")


def test_tools_are_emulated_with_a_schema(calls):
    req = {
        "messages": [
            {"role": "user", "content": [{"text": "count the films"}]},
            {"role": "assistant", "content": [{"toolUse": {"toolUseId": "t1", "name": "run_sql", "input": {"q": "SELECT 2"}}}]},
            {"role": "user", "content": [{"toolResult": {"toolUseId": "t1", "content": [{"json": {"rows": 1000}}]}}]},
        ],
        "toolConfig": {"tools": [{"toolSpec": {"name": "run_sql", "description": "Run SQL",
                                               "inputSchema": {"json": {"type": "object"}}}}],
                       "toolChoice": {"any": {}}},
    }
    resp = _converse(req)
    content = resp["output"]["message"]["content"]
    assert content[0] == {"text": "voy a consultar"}
    assert content[1]["toolUse"]["name"] == "run_sql" and content[1]["toolUse"]["input"] == {"q": "SELECT 1"}
    assert resp["stopReason"] == "tool_use"
    [call] = calls()
    system = call["args"][call["args"].index("--system-prompt") + 1]
    assert "run_sql" in system and "must call at least one tool" in system
    transcript = " ".join(c.get("text", "") for c in call["message"]["message"]["content"])
    assert '<tool_call name="run_sql" id="t1">{"q": "SELECT 2"}</tool_call>' in transcript
    assert '<tool_result id="t1">{"rows": 1000}</tool_result>' in transcript


def test_images_stay_content_blocks(calls):
    _converse({"messages": [{"role": "user", "content": [
        {"text": "read this page"}, {"image": {"format": "jpg", "source": {"bytes": "AAAA"}}}]}]})
    [call] = calls()
    img = call["message"]["message"]["content"][1]
    assert img == {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "AAAA"}}


def test_usage_limit_is_throttling(calls):
    with pytest.raises(BedrockError) as err:
        _converse({"messages": [{"role": "user", "content": [{"text": "LIMIT"}]}]})
    assert err.value.error_type == "ThrottlingException" and err.value.status == 429


def test_stream_replays_the_answer(calls):
    async def collect():
        req = {"messages": [{"role": "user", "content": [{"text": "hola"}]}]}
        return [e async for e in cc.ClaudeCodeBackend().converse_stream(req, "haiku", {})]

    events = asyncio.run(collect())
    names = [n for n, _ in events]
    assert names == ["messageStart", "contentBlockDelta", "contentBlockStop", "messageStop", "metadata"]
    assert events[1][1]["delta"] == {"text": "hola desde claude code"}
