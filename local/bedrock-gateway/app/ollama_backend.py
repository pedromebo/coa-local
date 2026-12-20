"""Local models through Ollama's /api/chat and /api/embed, translated from and to Bedrock."""

from __future__ import annotations

import base64
import json
import logging
import math
import os
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx

from .errors import BedrockError, from_upstream, validation

log = logging.getLogger("bedrock-gateway")
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://ollama:11434").rstrip("/")
_TEXT_DOCS = {"txt", "md", "csv", "html"}


def _decode(value: Any) -> bytes:
    return base64.b64decode(value) if isinstance(value, str) else value


def _b64(value: Any) -> str:
    return value if isinstance(value, str) else base64.b64encode(value).decode()


def _doc_text(doc: dict[str, Any]) -> str:
    fmt = doc.get("format", "txt")
    if fmt not in _TEXT_DOCS:
        raise validation(f"document format {fmt!r} is not supported by local models; send text or images")
    text = _decode(doc["source"]["bytes"]).decode("utf-8", "replace")
    return f"<document name={doc.get('name', 'document')!r}>\n{text}\n</document>"


def _text_of(blocks: list[dict[str, Any]]) -> str:
    parts = []
    for b in blocks:
        if "text" in b:
            parts.append(b["text"])
        elif "json" in b:
            parts.append(json.dumps(b["json"]))
        elif "guardContent" in b:
            parts.append(b["guardContent"].get("text", {}).get("text", ""))
        elif "document" in b:
            parts.append(_doc_text(b["document"]))
    return "\n".join(p for p in parts if p)


def build_messages(req: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    system = _text_of(req.get("system") or [])
    choice = (req.get("toolConfig") or {}).get("toolChoice") or {}
    # Ollama has no tool_choice; ask for it in the system prompt instead.
    if "any" in choice:
        system += "\n\nYou must answer by calling one of the available tools."
    elif "tool" in choice:
        system += f"\n\nYou must answer by calling the tool `{choice['tool']['name']}`."
    if system.strip():
        out.append({"role": "system", "content": system.strip()})

    tool_names: dict[str, str] = {}
    for msg in req.get("messages", []):
        blocks = msg.get("content", [])
        if msg["role"] == "assistant":
            entry: dict[str, Any] = {"role": "assistant", "content": _text_of(blocks)}
            calls = []
            for b in blocks:
                if "toolUse" in b:
                    tu = b["toolUse"]
                    tool_names[tu["toolUseId"]] = tu["name"]
                    calls.append({"function": {"name": tu["name"], "arguments": tu.get("input") or {}}})
            if calls:
                entry["tool_calls"] = calls
            out.append(entry)
            continue
        # user turn: tool results become "tool" messages, the rest one user message
        images = []
        rest = []
        for b in blocks:
            if "toolResult" in b:
                tr = b["toolResult"]
                content = _text_of(tr.get("content", []))
                if tr.get("status") == "error":
                    content = f"ERROR: {content}"
                out.append({"role": "tool", "content": content, "tool_name": tool_names.get(tr["toolUseId"], "")})
            elif "image" in b:
                images.append(_b64(b["image"]["source"]["bytes"]))
            elif "cachePoint" not in b:
                rest.append(b)
        text = _text_of(rest)
        if text or images:
            entry = {"role": "user", "content": text}
            if images:
                entry["images"] = images
            out.append(entry)
    return out


def build_request(req: dict[str, Any], model: str, options: dict[str, Any], stream: bool) -> dict[str, Any]:
    cfg = req.get("inferenceConfig") or {}
    opts: dict[str, Any] = {k: v for k, v in options.items() if k not in ("think", "keep_alive")}
    if cfg.get("maxTokens"):
        opts["num_predict"] = cfg["maxTokens"]
    if cfg.get("temperature") is not None:
        opts["temperature"] = cfg["temperature"]
    if cfg.get("topP") is not None:
        opts["top_p"] = cfg["topP"]
    if cfg.get("stopSequences"):
        opts["stop"] = cfg["stopSequences"]
    body: dict[str, Any] = {"model": model, "messages": build_messages(req), "stream": stream, "options": opts}
    if "think" in options:
        body["think"] = options["think"]
    if "keep_alive" in options:
        body["keep_alive"] = options["keep_alive"]
    tools = []
    for t in (req.get("toolConfig") or {}).get("tools", []):
        if "toolSpec" in t:
            spec = t["toolSpec"]
            tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": spec["name"],
                        "description": spec.get("description", ""),
                        "parameters": spec.get("inputSchema", {}).get("json", {"type": "object"}),
                    },
                }
            )
    if tools:
        body["tools"] = tools
    return body


def _tool_use(call: dict[str, Any]) -> dict[str, Any]:
    fn = call.get("function", {})
    args = fn.get("arguments") or {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            args = {"_raw": args}
    return {"toolUseId": f"tooluse_{uuid.uuid4().hex[:22]}", "name": fn.get("name", ""), "input": args}


def _stop(done_reason: str | None, has_tools: bool) -> str:
    if has_tools:
        return "tool_use"
    return "max_tokens" if done_reason == "length" else "end_turn"


def _usage(data: dict[str, Any]) -> dict[str, int]:
    inp = data.get("prompt_eval_count", 0) or 0
    out = data.get("eval_count", 0) or 0
    return {"inputTokens": inp, "outputTokens": out, "totalTokens": inp + out}


async def _raise_for(resp: httpx.Response, model: str) -> None:
    if resp.status_code < 400:
        return
    text = (await resp.aread()).decode("utf-8", "replace")
    try:
        message = json.loads(text).get("error", text)
    except ValueError:
        message = text[:500]
    log.warning("ollama %s for %s: %s", resp.status_code, model, str(message)[:500])
    if resp.status_code == 404:
        raise validation(f"ollama: model {model!r} is not pulled ({message}); run the ollama-init service")
    raise from_upstream(resp.status_code, f"ollama: {message}")


class OllamaBackend:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client

    async def converse(self, req: dict[str, Any], model: str, options: dict[str, Any]) -> dict[str, Any]:
        started = time.monotonic()
        resp = await self.client.post(f"{OLLAMA_URL}/api/chat", json=build_request(req, model, options, False))
        await _raise_for(resp, model)
        data = resp.json()
        msg = data.get("message", {})
        content: list[dict[str, Any]] = []
        if msg.get("thinking"):
            content.append({"reasoningContent": {"reasoningText": {"text": msg["thinking"]}}})
        if msg.get("content"):
            content.append({"text": msg["content"]})
        calls = msg.get("tool_calls") or []
        content.extend({"toolUse": _tool_use(c)} for c in calls)
        if not content:
            content.append({"text": ""})
        return {
            "output": {"message": {"role": "assistant", "content": content}},
            "stopReason": _stop(data.get("done_reason"), bool(calls)),
            "usage": _usage(data),
            "metrics": {"latencyMs": int((time.monotonic() - started) * 1000)},
        }

    async def converse_stream(
        self, req: dict[str, Any], model: str, options: dict[str, Any]
    ) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        started = time.monotonic()
        body = build_request(req, model, options, True)
        text_open = False
        next_index = 0
        calls_seen = False
        final: dict[str, Any] = {}
        async with self.client.stream("POST", f"{OLLAMA_URL}/api/chat", json=body) as resp:
            await _raise_for(resp, model)
            yield "messageStart", {"role": "assistant"}
            async for line in resp.aiter_lines():
                if not line.strip():
                    continue
                data = json.loads(line)
                if "error" in data:
                    raise from_upstream(500, f"ollama: {data['error']}")
                msg = data.get("message", {})
                if msg.get("content"):
                    if not text_open:
                        text_open = True
                        text_index = next_index
                        next_index += 1
                    yield "contentBlockDelta", {"delta": {"text": msg["content"]}, "contentBlockIndex": text_index}
                for call in msg.get("tool_calls") or []:
                    calls_seen = True
                    if text_open:
                        yield "contentBlockStop", {"contentBlockIndex": text_index}
                        text_open = False
                    tu = _tool_use(call)
                    idx = next_index
                    next_index += 1
                    yield "contentBlockStart", {
                        "start": {"toolUse": {"toolUseId": tu["toolUseId"], "name": tu["name"]}},
                        "contentBlockIndex": idx,
                    }
                    yield "contentBlockDelta", {
                        "delta": {"toolUse": {"input": json.dumps(tu["input"])}},
                        "contentBlockIndex": idx,
                    }
                    yield "contentBlockStop", {"contentBlockIndex": idx}
                if data.get("done"):
                    final = data
        if text_open:
            yield "contentBlockStop", {"contentBlockIndex": text_index}
        yield "messageStop", {"stopReason": _stop(final.get("done_reason"), calls_seen)}
        yield "metadata", {"usage": _usage(final), "metrics": {"latencyMs": int((time.monotonic() - started) * 1000)}}

    async def embed(
        self, texts: list[str], model: str, dimensions: int | None, options: dict[str, Any] | None = None
    ) -> list[list[float]]:
        body: dict[str, Any] = {"model": model, "input": texts}
        opts = {k: v for k, v in (options or {}).items() if k not in ("dimensions", "keep_alive")}
        if opts:
            body["options"] = opts
        if (options or {}).get("keep_alive") is not None:
            body["keep_alive"] = options["keep_alive"]
        resp = await self.client.post(f"{OLLAMA_URL}/api/embed", json=body)
        await _raise_for(resp, model)
        vectors = resp.json().get("embeddings") or []
        if len(vectors) != len(texts):
            raise BedrockError("ModelErrorException", f"ollama returned {len(vectors)} vectors for {len(texts)}", 424)
        if dimensions:
            vectors = [_fit(v, dimensions, model) for v in vectors]
        return vectors


def _fit(vec: list[float], dims: int, model: str) -> list[float]:
    """Match the requested dimension: truncate and renormalise, or refuse if too short."""
    if len(vec) == dims:
        return vec
    if len(vec) < dims:
        raise validation(f"{model} produces {len(vec)}-dim vectors; {dims} were requested")
    cut = vec[:dims]
    norm = math.sqrt(sum(x * x for x in cut)) or 1.0
    return [x / norm for x in cut]
