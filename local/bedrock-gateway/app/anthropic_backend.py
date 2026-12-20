"""Claude through the Anthropic Messages API, translated from and to Bedrock Converse."""

from __future__ import annotations

import base64
import json
import os
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx

from .errors import from_upstream, validation

API_URL = os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com").rstrip("/") + "/v1/messages"
API_VERSION = "2023-06-01"
DEFAULT_MAX_TOKENS = int(os.environ.get("GATEWAY_DEFAULT_MAX_TOKENS", "8192"))

_STOP = {
    "end_turn": "end_turn",
    "tool_use": "tool_use",
    "max_tokens": "max_tokens",
    "stop_sequence": "stop_sequence",
    "refusal": "content_filtered",
    "pause_turn": "end_turn",
    "model_context_window_exceeded": "max_tokens",
}

_TEXT_DOCS = {"txt": "text/plain", "md": "text/plain", "csv": "text/plain", "html": "text/plain"}


def _b64(value: Any) -> str:
    # botocore serialises blobs as base64 strings in JSON bodies.
    return value if isinstance(value, str) else base64.b64encode(value).decode()


def _block(block: dict[str, Any]) -> dict[str, Any] | None:
    if "text" in block:
        return {"type": "text", "text": block["text"]}
    if "guardContent" in block:
        return {"type": "text", "text": block["guardContent"].get("text", {}).get("text", "")}
    if "image" in block:
        img = block["image"]
        fmt = img.get("format", "png").replace("jpg", "jpeg")
        return {
            "type": "image",
            "source": {"type": "base64", "media_type": f"image/{fmt}", "data": _b64(img["source"]["bytes"])},
        }
    if "document" in block:
        doc = block["document"]
        fmt = doc.get("format", "txt")
        data = doc["source"]["bytes"]
        if fmt == "pdf":
            source = {"type": "base64", "media_type": "application/pdf", "data": _b64(data)}
        elif fmt in _TEXT_DOCS:
            raw = base64.b64decode(data) if isinstance(data, str) else data
            source = {"type": "text", "media_type": "text/plain", "data": raw.decode("utf-8", "replace")}
        else:
            raise validation(f"document format {fmt!r} is not supported by the local gateway")
        out = {"type": "document", "source": source}
        if doc.get("name"):
            out["title"] = doc["name"]
        return out
    if "toolUse" in block:
        tu = block["toolUse"]
        return {"type": "tool_use", "id": tu["toolUseId"], "name": tu["name"], "input": tu.get("input") or {}}
    if "toolResult" in block:
        tr = block["toolResult"]
        content = []
        for c in tr.get("content", []):
            if "text" in c:
                content.append({"type": "text", "text": c["text"]})
            elif "json" in c:
                content.append({"type": "text", "text": json.dumps(c["json"])})
            elif "image" in c:
                content.append(_block(c))
            elif "document" in c:
                content.append(_block(c))
        out = {"type": "tool_result", "tool_use_id": tr["toolUseId"], "content": content}
        if tr.get("status") == "error":
            out["is_error"] = True
        return out
    if "reasoningContent" in block:
        rc = block["reasoningContent"]
        if "reasoningText" in rc:
            rt = rc["reasoningText"]
            return {"type": "thinking", "thinking": rt.get("text", ""), "signature": rt.get("signature", "")}
        if "redactedContent" in rc:
            return {"type": "redacted_thinking", "data": _b64(rc["redactedContent"])}
    return None


def _blocks(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for b in blocks:
        if "cachePoint" in b:
            if out:
                out[-1]["cache_control"] = {"type": "ephemeral"}
            continue
        converted = _block(b)
        if converted is not None:
            out.append(converted)
    return out


def build_request(req: dict[str, Any], model: str, options: dict[str, Any]) -> dict[str, Any]:
    cfg = req.get("inferenceConfig") or {}
    body: dict[str, Any] = {
        "model": model,
        "max_tokens": cfg.get("maxTokens") or options.get("max_tokens") or DEFAULT_MAX_TOKENS,
        "messages": [{"role": m["role"], "content": _blocks(m.get("content", []))} for m in req.get("messages", [])],
    }
    system = _blocks(req.get("system") or [])
    if system:
        body["system"] = system
    # Current Claude models accept temperature or top_p, not both.
    if cfg.get("temperature") is not None:
        body["temperature"] = cfg["temperature"]
    elif cfg.get("topP") is not None:
        body["top_p"] = cfg["topP"]
    if cfg.get("stopSequences"):
        body["stop_sequences"] = cfg["stopSequences"]

    tool_cfg = req.get("toolConfig")
    if tool_cfg:
        tools: list[dict[str, Any]] = []
        for t in tool_cfg.get("tools", []):
            if "cachePoint" in t:
                if tools:
                    tools[-1]["cache_control"] = {"type": "ephemeral"}
                continue
            spec = t["toolSpec"]
            tools.append(
                {
                    "name": spec["name"],
                    "description": spec.get("description", ""),
                    "input_schema": spec.get("inputSchema", {}).get("json", {"type": "object"}),
                }
            )
        body["tools"] = tools
        choice = tool_cfg.get("toolChoice") or {}
        if "any" in choice:
            body["tool_choice"] = {"type": "any"}
        elif "tool" in choice:
            body["tool_choice"] = {"type": "tool", "name": choice["tool"]["name"]}
        elif "auto" in choice:
            body["tool_choice"] = {"type": "auto"}

    extra = req.get("additionalModelRequestFields") or {}
    if "thinking" in extra:
        body["thinking"] = extra["thinking"]
        body.pop("temperature", None)
        body.pop("top_p", None)
    if "top_k" in extra:
        body["top_k"] = extra["top_k"]
    return body


def _headers(stream: bool) -> dict[str, str]:
    h = {
        "x-api-key": os.environ["ANTHROPIC_API_KEY"].strip(),
        "anthropic-version": API_VERSION,
        "content-type": "application/json",
    }
    if stream:
        h["accept"] = "text/event-stream"
    return h


def _content_out(block: dict[str, Any]) -> dict[str, Any] | None:
    t = block.get("type")
    if t == "text":
        return {"text": block["text"]}
    if t == "tool_use":
        return {"toolUse": {"toolUseId": block["id"], "name": block["name"], "input": block.get("input") or {}}}
    if t == "thinking":
        return {"reasoningContent": {"reasoningText": {"text": block["thinking"], "signature": block.get("signature", "")}}}
    if t == "redacted_thinking":
        return {"reasoningContent": {"redactedContent": block["data"]}}
    return None


def _usage(u: dict[str, Any]) -> dict[str, int]:
    inp = u.get("input_tokens", 0)
    out = u.get("output_tokens", 0)
    usage = {"inputTokens": inp, "outputTokens": out, "totalTokens": inp + out}
    if u.get("cache_read_input_tokens"):
        usage["cacheReadInputTokens"] = u["cache_read_input_tokens"]
    if u.get("cache_creation_input_tokens"):
        usage["cacheWriteInputTokens"] = u["cache_creation_input_tokens"]
    return usage


async def _raise_for(resp: httpx.Response) -> None:
    if resp.status_code < 400:
        return
    text = (await resp.aread()).decode("utf-8", "replace")
    try:
        message = json.loads(text)["error"]["message"]
    except (ValueError, KeyError, TypeError):
        message = text[:500]
    raise from_upstream(resp.status_code, f"anthropic: {message}")


class AnthropicBackend:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client

    async def converse(self, req: dict[str, Any], model: str, options: dict[str, Any]) -> dict[str, Any]:
        started = time.monotonic()
        body = build_request(req, model, options)
        resp = await self.client.post(API_URL, headers=_headers(False), json=body)
        await _raise_for(resp)
        data = resp.json()
        content = [c for c in (_content_out(b) for b in data.get("content", [])) if c is not None]
        return {
            "output": {"message": {"role": "assistant", "content": content}},
            "stopReason": _STOP.get(data.get("stop_reason") or "end_turn", "end_turn"),
            "usage": _usage(data.get("usage", {})),
            "metrics": {"latencyMs": int((time.monotonic() - started) * 1000)},
        }

    async def converse_stream(
        self, req: dict[str, Any], model: str, options: dict[str, Any]
    ) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        started = time.monotonic()
        body = build_request(req, model, options) | {"stream": True}
        usage: dict[str, Any] = {}
        stop = "end_turn"
        async with self.client.stream("POST", API_URL, headers=_headers(True), json=body) as resp:
            await _raise_for(resp)
            yield "messageStart", {"role": "assistant"}
            event_name = ""
            async for line in resp.aiter_lines():
                if line.startswith("event:"):
                    event_name = line[6:].strip()
                    continue
                if not line.startswith("data:"):
                    continue
                data = json.loads(line[5:])
                if event_name == "message_start":
                    usage.update(data["message"].get("usage", {}))
                elif event_name == "content_block_start":
                    cb = data["content_block"]
                    if cb["type"] == "tool_use":
                        yield "contentBlockStart", {
                            "start": {"toolUse": {"toolUseId": cb["id"], "name": cb["name"]}},
                            "contentBlockIndex": data["index"],
                        }
                elif event_name == "content_block_delta":
                    d = data["delta"]
                    idx = data["index"]
                    if d["type"] == "text_delta":
                        delta: dict[str, Any] = {"text": d["text"]}
                    elif d["type"] == "input_json_delta":
                        delta = {"toolUse": {"input": d["partial_json"]}}
                    elif d["type"] == "thinking_delta":
                        delta = {"reasoningContent": {"text": d["thinking"]}}
                    elif d["type"] == "signature_delta":
                        delta = {"reasoningContent": {"signature": d["signature"]}}
                    else:
                        continue
                    yield "contentBlockDelta", {"delta": delta, "contentBlockIndex": idx}
                elif event_name == "content_block_stop":
                    yield "contentBlockStop", {"contentBlockIndex": data["index"]}
                elif event_name == "message_delta":
                    stop = _STOP.get(data["delta"].get("stop_reason") or "end_turn", "end_turn")
                    usage.update(data.get("usage", {}))
                elif event_name == "error":
                    err = data.get("error", {})
                    status = 529 if err.get("type") == "overloaded_error" else 500
                    raise from_upstream(status, f"anthropic: {err.get('message', 'stream error')}")
        yield "messageStop", {"stopReason": stop}
        yield "metadata", {"usage": _usage(usage), "metrics": {"latencyMs": int((time.monotonic() - started) * 1000)}}

    async def invoke_messages(self, payload: dict[str, Any], model: str) -> dict[str, Any]:
        """InvokeModel with a native Anthropic body (anthropic_version bedrock-2023-05-31)."""
        body = {k: v for k, v in payload.items() if k != "anthropic_version"} | {"model": model}
        resp = await self.client.post(API_URL, headers=_headers(False), json=body)
        await _raise_for(resp)
        return resp.json()

