"""Claude through Claude Code in headless mode (`claude -p`), translated from and to Bedrock Converse.

For a Claude Team/Enterprise seat without an API key: Claude Code signs in with the seat's
long-lived token (`claude setup-token` -> CLAUDE_CODE_OAUTH_TOKEN in priv/.env). Each call is
one `claude -p` process, isolated like local/scripts/judge_claude.py: no built-in tools, no MCP
servers, no settings files, no session saved, started in an empty directory. The caller's
system prompt replaces Claude Code's.

Converse is multi-turn; `claude -p` takes one user message. The conversation is written into
that message as a transcript (tool calls and results as tagged JSON), images and PDFs stay
as content blocks. Tools are emulated: their specs go in the system prompt and the reply is
forced into {"text", "tool_calls"} with --json-schema; each call comes back as a toolUse
block. Streaming replays the finished answer as events (Claude Code returns it whole).

Usage limits are the seat's: a rate- or usage-limit answer becomes ThrottlingException,
which botocore retries.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import shutil
import tempfile
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

from .errors import BedrockError, from_upstream, validation

log = logging.getLogger("bedrock-gateway")

CLAUDE_BIN = os.environ.get("CLAUDE_CODE_BIN", "claude")
MAX_PARALLEL = int(os.environ.get("CLAUDE_CODE_MAX_PARALLEL", "4"))
TIMEOUT_S = float(os.environ.get("CLAUDE_CODE_TIMEOUT", "600"))
# Claude Code needs a writable home for its config; the gateway user has none.
HOME = os.environ.get("CLAUDE_CODE_HOME", os.path.join(tempfile.gettempdir(), "claude-code-home"))

_TEXT_DOCS = {"txt", "md", "csv", "html"}
_LIMIT_WORDS = ("rate limit", "usage limit", "rate_limit", "overloaded", "limit reached", "hit your limit",
                "resets", "quota", "too many requests", "429", "529")


def available() -> bool:
    has_auth = bool(os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "").strip() or os.environ.get("ANTHROPIC_API_KEY", "").strip())
    return has_auth and shutil.which(CLAUDE_BIN) is not None


def _b64(value: Any) -> str:
    return value if isinstance(value, str) else base64.b64encode(value).decode()


def _text(s: str) -> dict[str, Any]:
    return {"type": "text", "text": s}


def _media(block: dict[str, Any]) -> list[dict[str, Any]]:
    """An image or document block as Anthropic content blocks (text documents become text)."""
    if "image" in block:
        img = block["image"]
        fmt = img.get("format", "png").replace("jpg", "jpeg")
        return [{"type": "image", "source": {"type": "base64", "media_type": f"image/{fmt}", "data": _b64(img["source"]["bytes"])}}]
    doc = block["document"]
    fmt = doc.get("format", "txt")
    data = doc["source"]["bytes"]
    name = doc.get("name", "document")
    if fmt == "pdf":
        return [{"type": "document", "title": name, "source": {"type": "base64", "media_type": "application/pdf", "data": _b64(data)}}]
    if fmt in _TEXT_DOCS:
        raw = base64.b64decode(data) if isinstance(data, str) else data
        return [_text(f'<document name="{name}">\n{raw.decode("utf-8", "replace")}\n</document>')]
    raise validation(f"document format {fmt!r} is not supported by the claude-code backend")


def _plain(blocks: list[dict[str, Any]]) -> str:
    return "\n".join(b["text"] for b in blocks if "text" in b)


def _render_message(msg: dict[str, Any], tagged: bool) -> list[dict[str, Any]]:
    """One Converse message as content blocks; tagged=True wraps it as a transcript turn."""
    out: list[dict[str, Any]] = []
    role = msg.get("role", "user")
    for b in msg.get("content", []):
        if "text" in b:
            out.append(_text(b["text"]))
        elif "guardContent" in b:
            out.append(_text(b["guardContent"].get("text", {}).get("text", "")))
        elif "image" in b or "document" in b:
            out.extend(_media(b))
        elif "toolUse" in b:
            tu = b["toolUse"]
            out.append(_text(f'<tool_call name="{tu["name"]}" id="{tu["toolUseId"]}">{json.dumps(tu.get("input") or {})}</tool_call>'))
        elif "toolResult" in b:
            tr = b["toolResult"]
            parts: list[str] = []
            for c in tr.get("content", []):
                if "text" in c:
                    parts.append(c["text"])
                elif "json" in c:
                    parts.append(json.dumps(c["json"]))
            status = ' status="error"' if tr.get("status") == "error" else ""
            out.append(_text(f'<tool_result id="{tr["toolUseId"]}"{status}>{chr(10).join(parts)}</tool_result>'))
        # reasoningContent and cachePoint carry nothing the next turn needs
    if tagged:
        return [_text(f"<{role}>"), *out, _text(f"</{role}>")]
    return out


def _tools(req: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    """Tool specs and the instruction that goes with them (empty when the request has none)."""
    cfg = req.get("toolConfig") or {}
    specs = []
    for t in cfg.get("tools", []):
        if "toolSpec" in t:
            s = t["toolSpec"]
            specs.append({"name": s["name"], "description": s.get("description", ""),
                          "input_schema": s.get("inputSchema", {}).get("json", {"type": "object"})})
    if not specs:
        return [], ""
    choice = cfg.get("toolChoice") or {}
    rule = "Call tools only when you need them; with no call, answer in `text` and leave `tool_calls` empty."
    if "any" in choice:
        rule = "You must call at least one tool."
    elif "tool" in choice:
        rule = f"You must call the tool {choice['tool']['name']!r}."
    instruction = (
        "\n\n# Tools\nYou can call these tools. Reply with `text` (what you say to the user, may be empty) and "
        "`tool_calls` (each with `name` and an `input` that follows the tool's input_schema). Tool results "
        f"come back in the next turn. {rule}\n" + json.dumps(specs, ensure_ascii=False, indent=1)
    )
    return specs, instruction


def build_prompt(req: dict[str, Any]) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
    """(system prompt, user content blocks, tool specs) for one `claude -p` call."""
    specs, tool_text = _tools(req)
    system = _plain(req.get("system") or []) + tool_text
    messages = req.get("messages") or []
    if not messages:
        raise validation("messages must not be empty")
    if len(messages) == 1 and messages[0].get("role") == "user":
        content = _render_message(messages[0], tagged=False)
    else:
        content = [_text("This is the conversation so far. Write the assistant's next turn.\n")]
        for m in messages:
            content.extend(_render_message(m, tagged=True))
    if not any(c.get("text", "").strip() or c["type"] != "text" for c in content):
        raise validation("the request has no content the claude-code backend can send")
    return system, content, specs


def _schema(specs: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "text": {"type": "string"},
            "tool_calls": {"type": "array", "items": {
                "type": "object",
                "properties": {"name": {"type": "string", "enum": [s["name"] for s in specs]}, "input": {"type": "object"}},
                "required": ["name", "input"],
            }},
        },
        "required": ["text", "tool_calls"],
    }


def _command(model: str, system: str, specs: list[dict[str, Any]]) -> list[str]:
    cmd = [
        CLAUDE_BIN, "-p", "--model", model,
        "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
        "--tools", "", "--strict-mcp-config", "--setting-sources", "", "--no-session-persistence",
        "--system-prompt", system or "You are a helpful assistant.",
    ]
    if specs:
        cmd += ["--json-schema", json.dumps(_schema(specs))]
    return cmd


def _env() -> dict[str, str]:
    os.makedirs(HOME, exist_ok=True)
    env = dict(os.environ)
    env.update({"HOME": HOME, "DISABLE_AUTOUPDATER": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"})
    return env


def parse_result(stdout: str) -> dict[str, Any]:
    """The `result` event of a stream-json run."""
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "result":
            return event
    raise BedrockError("ModelErrorException", "claude-code: no result in the output", 424)


def _error_for(message: str) -> BedrockError:
    log.warning("claude-code error: %s", message[-300:])
    low = message.lower()
    if any(w in low for w in _LIMIT_WORDS):
        return from_upstream(429, f"claude-code: {message}")
    if "not logged in" in low or "invalid api key" in low or "oauth" in low or "authentication" in low:
        return from_upstream(403, f"claude-code: {message}")
    return from_upstream(502, f"claude-code: {message}")


def to_converse(result: dict[str, Any], specs: list[dict[str, Any]], latency_ms: int) -> dict[str, Any]:
    if result.get("is_error") or result.get("subtype") not in (None, "success"):
        raise _error_for(str(result.get("result") or result.get("subtype") or "error"))
    content: list[dict[str, Any]] = []
    stop = "end_turn"
    if specs:
        out = result.get("structured_output")
        if out is None:
            try:
                out = json.loads(result.get("result") or "")
            except ValueError:
                out = {"text": result.get("result") or "", "tool_calls": []}
        if out.get("text"):
            content.append({"text": out["text"]})
        names = {s["name"] for s in specs}
        for call in out.get("tool_calls") or []:
            if call.get("name") in names:
                content.append({"toolUse": {"toolUseId": f"tooluse_{uuid.uuid4().hex[:22]}",
                                            "name": call["name"], "input": call.get("input") or {}}})
                stop = "tool_use"
        if not content:
            content.append({"text": ""})
    else:
        content.append({"text": result.get("result") or ""})
    u = result.get("usage") or {}
    inp = u.get("input_tokens", 0) + u.get("cache_creation_input_tokens", 0) + u.get("cache_read_input_tokens", 0)
    outp = u.get("output_tokens", 0)
    return {
        "output": {"message": {"role": "assistant", "content": content}},
        "stopReason": stop,
        "usage": {"inputTokens": inp, "outputTokens": outp, "totalTokens": inp + outp},
        "metrics": {"latencyMs": latency_ms},
    }


class ClaudeCodeBackend:
    def __init__(self) -> None:
        self._slots = asyncio.Semaphore(MAX_PARALLEL)

    async def _run(self, model: str, system: str, content: list[dict[str, Any]], specs: list[dict[str, Any]]) -> dict[str, Any]:
        message = json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n"
        async with self._slots:
            with tempfile.TemporaryDirectory(prefix="cc-") as cwd:
                proc = await asyncio.create_subprocess_exec(
                    *_command(model, system, specs), cwd=cwd, env=_env(),
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
                try:
                    stdout, stderr = await asyncio.wait_for(proc.communicate(message.encode()), TIMEOUT_S)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
                    raise from_upstream(504, f"claude-code: no answer in {TIMEOUT_S:.0f} s") from None
        out = stdout.decode("utf-8", "replace")
        try:
            return parse_result(out)
        except BedrockError:
            detail = (stderr.decode("utf-8", "replace").strip() or out.strip())[-500:]
            raise _error_for(f"exit {proc.returncode}: {detail}") from None

    async def converse(self, req: dict[str, Any], model: str, options: dict[str, Any]) -> dict[str, Any]:
        started = time.monotonic()
        system, content, specs = build_prompt(req)
        result = await self._run(model, system, content, specs)
        return to_converse(result, specs, int((time.monotonic() - started) * 1000))

    async def converse_stream(
        self, req: dict[str, Any], model: str, options: dict[str, Any]
    ) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        resp = await self.converse(req, model, options)
        yield "messageStart", {"role": "assistant"}
        for i, block in enumerate(resp["output"]["message"]["content"]):
            if "toolUse" in block:
                tu = block["toolUse"]
                yield "contentBlockStart", {"start": {"toolUse": {"toolUseId": tu["toolUseId"], "name": tu["name"]}}, "contentBlockIndex": i}
                yield "contentBlockDelta", {"delta": {"toolUse": {"input": json.dumps(tu["input"])}}, "contentBlockIndex": i}
            else:
                yield "contentBlockDelta", {"delta": {"text": block["text"]}, "contentBlockIndex": i}
            yield "contentBlockStop", {"contentBlockIndex": i}
        yield "messageStop", {"stopReason": resp["stopReason"]}
        yield "metadata", {"usage": resp["usage"], "metrics": resp["metrics"]}
