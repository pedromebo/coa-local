"""A local OpenAI-compatible server (developed against Qwen4-35B-A3B), translated from and to Bedrock.

Converse turns become OpenAI `messages` with their roles (system, user, assistant). The
server has no native tools: their specs go into the system message and calls are asked
for in the Hermes/Qwen `<tool_call>{"name": ..., "arguments": {...}}</tool_call>` form,
then parsed back into Bedrock `toolUse` blocks; results return as `<tool_response>` text.

Qwen4 is a reasoning model. The route option `think` sends `enable_thinking` (false skips
the reasoning, for bulk extraction); a leading `<think>...</think>` block is split off into
a Bedrock `reasoningContent` block, so callers that parse JSON see only the answer.

The server runs requests one after another on one GPU: a semaphore keeps the gateway to
LLM_MAX_CONCURRENCY in flight (default 1) instead of queueing timeouts upstream.

Config (environment): LLM_BASE_URL (default http://127.0.0.1:8080/v1; in a container a
127.0.0.1/localhost URL becomes host.docker.internal), LLM_MODEL (default qwen4-35b-a3b,
overrides the route's model name), LLM_API_KEY (default "local"), LLM_TIMEOUT seconds
(default 120; compose sets 600 for ~45k-token Serve prompts), LLM_MAX_CONCURRENCY (default 1).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx

from .errors import BedrockError, from_upstream, validation
from .ollama_backend import _text_of

log = logging.getLogger("bedrock-gateway")

DEFAULT_BASE_URL = "http://127.0.0.1:8080/v1"
DEFAULT_MODEL = "qwen4-35b-a3b"
_DEFAULT_MAX_TOKENS = int(os.environ.get("GATEWAY_DEFAULT_MAX_TOKENS", "8192"))

_THINK = re.compile(r"^\s*<think>(.*?)</think>\s*", re.S)
_TOOL_OPEN = re.compile(r"<tool_calls?>")
_TOOL_CLOSE_ANY = re.compile(r"</tool_calls?>")
_XML_FN = re.compile(r"<function=([^>\s]+)>")
_XML_PARAM = re.compile(r"<parameter=([^>\s]+)>(.*?)</parameter>", re.S)
_SPECIAL_FN = re.compile(r"(?:<[|\uff5c][^>]*[|\uff5c]>\s*)+([A-Za-z_][\w.-]*)\s*(?:<[|\uff5c][^>]*[|\uff5c]>)+")


_LOOPBACK = re.compile(r"^(https?://)(127\.0\.0\.1|localhost)([:/]|$)")


def base_url() -> str:
    url = (os.environ.get("LLM_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
    # Inside a container 127.0.0.1 is the container itself: the server runs on the host.
    # LLM_KEEP_LOOPBACK=1 keeps it (a server in the same container, as in the tests).
    if os.path.exists("/.dockerenv") and os.environ.get("LLM_KEEP_LOOPBACK") != "1":
        url = _LOOPBACK.sub(r"\1host.docker.internal\3", url)
    return url


def model_name(route_model: str = "") -> str:
    return os.environ.get("LLM_MODEL") or route_model or DEFAULT_MODEL


def _headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {os.environ.get('LLM_API_KEY') or 'local'}"}


def _timeout() -> float:
    return float(os.environ.get("LLM_TIMEOUT") or 120)


# ---- request: Converse -> OpenAI messages ----------------------------------------------------

def _tool_section(req: dict[str, Any]) -> str:
    """Tool specs in Qwen's own chat-template wording, which the model was trained on."""
    cfg = req.get("toolConfig") or {}
    specs = [t["toolSpec"] for t in cfg.get("tools", []) if "toolSpec" in t]
    if not specs:
        return ""
    sigs = "\n".join(
        json.dumps({"type": "function", "function": {
            "name": s["name"], "description": s.get("description", ""),
            "parameters": (s.get("inputSchema") or {}).get("json", {"type": "object"})}})
        for s in specs
    )
    text = (
        "# Tools\n\nYou may call one or more functions to assist with the user query.\n\n"
        "You are provided with function signatures within <tools></tools> XML tags:\n"
        f"<tools>\n{sigs}\n</tools>\n\n"
        "For each function call, return a json object with function name and arguments within "
        "<tool_call></tool_call> XML tags:\n<tool_call>\n"
        '{"name": <function-name>, "arguments": <args-json-object>}\n</tool_call>\n\n'
        "Function results come back inside <tool_response></tool_response> tags: use them to answer, "
        "and do not repeat a call whose result you already have."
    )
    choice = cfg.get("toolChoice") or {}
    if "any" in choice:
        text += "\n\nYou must answer by calling one of these functions."
    elif "tool" in choice:
        text += f"\n\nYou must answer by calling the function `{choice['tool']['name']}`."
    return text


def build_messages(req: dict[str, Any]) -> list[dict[str, Any]]:
    """Converse -> OpenAI messages with real roles. Tools have no native support in the
    server: their specs go into the system message, calls and results stay inline
    text in Qwen's template form (<tool_call>, <tool_response>)."""
    out: list[dict[str, Any]] = []
    system = "\n\n".join(p for p in (_text_of(req.get("system") or []).strip(), _tool_section(req)) if p)
    if system:
        out.append({"role": "system", "content": system})

    names: dict[str, str] = {}
    for msg in req.get("messages", []):
        blocks = msg.get("content", [])
        if any("image" in b for b in blocks):
            raise validation("images are not supported by the OpenAI-compatible local model; route vision to Ollama")
        if msg["role"] == "assistant":
            text = _text_of(blocks)
            for b in blocks:
                if "toolUse" in b:
                    tu = b["toolUse"]
                    names[tu["toolUseId"]] = tu["name"]
                    call = json.dumps({"name": tu["name"], "arguments": tu.get("input") or {}})
                    text += f"\n<tool_call>\n{call}\n</tool_call>"
            out.append({"role": "assistant", "content": text.strip()})
            continue
        parts = []
        for b in blocks:
            if "toolResult" in b:
                tr = b["toolResult"]
                body = _text_of(tr.get("content", []))
                if tr.get("status") == "error":
                    body = f"ERROR: {body}"
                parts.append(f"<tool_response>\n{body}\n</tool_response>")
        text = _text_of([b for b in blocks if "toolResult" not in b and "cachePoint" not in b])
        if text:
            parts.append(text)
        if parts:
            out.append({"role": "user", "content": "\n".join(parts)})
    return out


def build_body(req: dict[str, Any], model: str, options: dict[str, Any], stream: bool) -> dict[str, Any]:
    cfg = req.get("inferenceConfig") or {}
    body: dict[str, Any] = {
        "model": model,
        "messages": build_messages(req),
        "stream": stream,
    }
    # Route option `think`: reasoning on (Serve) or off (bulk extraction, 3-5x faster).
    if "think" in options:
        # chat_template_kwargs is the form current servers honour (vLLM's too); the
        # top-level field is kept for older builds that read only that one.
        body["enable_thinking"] = bool(options["think"])
        body["chat_template_kwargs"] = {"enable_thinking": bool(options["think"])}
    # Always a cap: the server does not stop when the client gives up, so an uncapped call
    # can keep the single GPU busy long after the gateway's timeout.
    body["max_tokens"] = cfg.get("maxTokens") or options.get("max_tokens") or _DEFAULT_MAX_TOKENS
    temperature = cfg.get("temperature", options.get("temperature"))
    if temperature is not None:
        body["temperature"] = temperature
    return body


# ---- response: text -> Bedrock blocks ---------------------------------------------------

def split_think(text: str) -> tuple[str, str]:
    """Return (reasoning, answer). An unclosed <think> (cut by max_tokens) is all reasoning."""
    m = _THINK.match(text)
    if m:
        return m.group(1).strip(), text[m.end():]
    stripped = text.lstrip()
    if stripped.startswith("<think>"):
        return stripped[len("<think>"):].strip(), ""
    return "", text


def _args(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {"_raw": value}
    return value if isinstance(value, dict) else {}


def _param(raw: str) -> Any:
    raw = raw.strip("\n")
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def _calls_in(body: str) -> list[tuple[str, dict[str, Any]]]:
    """The calls in one <tool_call> / <tool_calls> body, in any of the forms Qwen4 writes."""
    body = body.strip()
    # 1. {"name": ..., "arguments": {...}} (the template's form), or a JSON array of them
    if body[:1] in ("{", "["):
        try:
            data, _ = json.JSONDecoder().raw_decode(body)
        except ValueError:
            data = None
        items = data if isinstance(data, list) else [data]
        found = [(d["name"], _args(d.get("arguments", d.get("input", {}))))
                 for d in items if isinstance(d, dict) and d.get("name")]
        if found:
            return found
    # 2. <function=name><parameter=p>value</parameter>...</function> (Qwen3-Coder form)
    fn = _XML_FN.search(body)
    if fn:
        return [(fn.group(1).strip(), {k.strip(): _param(v) for k, v in _XML_PARAM.findall(body)})]
    # 3. <|special|>name<|special|>{json args}
    sp = _SPECIAL_FN.match(body)
    if sp:
        rest = body[sp.end():].lstrip()
        try:
            args, _ = json.JSONDecoder().raw_decode(rest)
        except ValueError:
            args = {}
        return [(sp.group(1).strip(), _args(args))]
    return []


def parse_tool_calls(answer: str) -> tuple[str, list[dict[str, Any]]]:
    """Split <tool_call> blocks out of the answer. A block ends at </tool_call>, at the next
    <tool_call> or at the end: the model sometimes stops right after the call."""
    calls, spans = [], []
    opens = list(_TOOL_OPEN.finditer(answer))
    for i, m in enumerate(opens):
        limit = opens[i + 1].start() if i + 1 < len(opens) else len(answer)
        close = _TOOL_CLOSE_ANY.search(answer, m.end(), limit)
        end_body, end_span = (close.start(), close.end()) if close else (limit, limit)
        found = _calls_in(answer[m.end():end_body])
        if not found:
            continue
        spans.append((m.start(), end_span))
        calls.extend({"toolUseId": f"tooluse_{uuid.uuid4().hex[:22]}", "name": n, "input": a} for n, a in found)
    text = answer
    for a, b in reversed(spans):
        text = text[:a] + text[b:]
    return (text.strip() if calls else answer), calls


def to_blocks(text: str, tools_offered: bool) -> tuple[list[dict[str, Any]], bool]:
    reasoning, answer = split_think(text)
    blocks: list[dict[str, Any]] = []
    if reasoning:
        blocks.append({"reasoningContent": {"reasoningText": {"text": reasoning}}})
    calls: list[dict[str, Any]] = []
    if tools_offered:
        answer, calls = parse_tool_calls(answer)
    if answer.strip():
        blocks.append({"text": answer.strip()})
    blocks.extend({"toolUse": c} for c in calls)
    if not blocks:
        blocks.append({"text": ""})
    return blocks, bool(calls)


def _usage(data: dict[str, Any]) -> dict[str, int]:
    u = data.get("usage") or {}
    inp = u.get("prompt_tokens", 0) or 0
    out = u.get("completion_tokens", 0) or 0
    return {"inputTokens": inp, "outputTokens": out, "totalTokens": u.get("total_tokens") or inp + out}


def _stop(finish: str | None, has_tools: bool) -> str:
    if has_tools:
        return "tool_use"
    return "max_tokens" if finish == "length" else "end_turn"


async def _raise_for(resp: httpx.Response, model: str) -> None:
    if resp.status_code < 400:
        return
    text = (await resp.aread()).decode("utf-8", "replace")
    try:
        err = json.loads(text).get("error", text)
        message = err.get("message", err) if isinstance(err, dict) else err
    except ValueError:
        message = text[:500]
    log.warning("openai-compatible %s for %s: %s", resp.status_code, model, str(message)[:500])
    raise from_upstream(resp.status_code, f"local LLM: {message}")


class OpenAIBackend:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client
        self.gate = asyncio.Semaphore(int(os.environ.get("LLM_MAX_CONCURRENCY") or 1))

    async def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        try:
            async with self.gate:
                resp = await self.client.post(
                    f"{base_url()}/chat/completions", json=body, headers=_headers(), timeout=_timeout()
                )
        except httpx.TimeoutException as err:
            raise BedrockError("ModelTimeoutException", f"local LLM did not answer in {_timeout():.0f}s", 408) from err
        except httpx.TransportError as err:
            raise from_upstream(503, f"local LLM at {base_url()} is unreachable: {err}") from err
        await _raise_for(resp, body["model"])
        return resp.json()

    async def converse(self, req: dict[str, Any], model: str, options: dict[str, Any]) -> dict[str, Any]:
        started = time.monotonic()
        model = model_name(model)
        data = await self._post(build_body(req, model, options, False))
        choice = (data.get("choices") or [{}])[0]
        text = (choice.get("message") or {}).get("content") or ""
        blocks, called = to_blocks(text, bool((req.get("toolConfig") or {}).get("tools")))
        return {
            "output": {"message": {"role": "assistant", "content": blocks}},
            "stopReason": _stop(choice.get("finish_reason"), called),
            "usage": _usage(data),
            "metrics": {"latencyMs": int((time.monotonic() - started) * 1000)},
        }

    async def converse_stream(
        self, req: dict[str, Any], model: str, options: dict[str, Any]
    ) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        started = time.monotonic()
        model = model_name(model)
        if (req.get("toolConfig") or {}).get("tools"):
            # Tool calls are only known once the whole answer is in: answer, then replay as events.
            result = await self.converse(req, model, options)
            for event in _replay(result):
                yield event
            return
        body = build_body(req, model, options, True)
        yield "messageStart", {"role": "assistant"}
        splitter = _ThinkSplitter()
        finish = None
        usage: dict[str, Any] = {}
        index = {"reasoning": None, "text": None}
        next_index = 0
        try:
            async with self.gate:
                async with self.client.stream(
                    "POST", f"{base_url()}/chat/completions", json=body, headers=_headers(), timeout=_timeout()
                ) as resp:
                    await _raise_for(resp, model)
                    async for line in resp.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        payload = line[5:].strip()
                        if payload == "[DONE]":
                            break
                        data = json.loads(payload)
                        if data.get("usage"):
                            usage = data
                        choice = (data.get("choices") or [{}])[0]
                        finish = choice.get("finish_reason") or finish
                        delta = (choice.get("delta") or {}).get("content") or ""
                        for kind, piece in splitter.feed(delta):
                            if index[kind] is None:
                                if kind == "text" and index["reasoning"] is not None:
                                    yield "contentBlockStop", {"contentBlockIndex": index["reasoning"]}
                                index[kind] = next_index
                                next_index += 1
                            key = {"reasoningContent": {"text": piece}} if kind == "reasoning" else {"text": piece}
                            yield "contentBlockDelta", {"delta": key, "contentBlockIndex": index[kind]}
        except httpx.TimeoutException as err:
            raise BedrockError("ModelTimeoutException", f"local LLM did not answer in {_timeout():.0f}s", 408) from err
        except httpx.TransportError as err:
            raise from_upstream(503, f"local LLM at {base_url()} is unreachable: {err}") from err
        last = index["text"] if index["text"] is not None else index["reasoning"]
        if last is not None:
            yield "contentBlockStop", {"contentBlockIndex": last}
        yield "messageStop", {"stopReason": _stop(finish, False)}
        yield "metadata", {"usage": _usage(usage), "metrics": {"latencyMs": int((time.monotonic() - started) * 1000)}}


class _ThinkSplitter:
    """Streams deltas as ("reasoning" | "text", piece), routing a leading <think> block aside."""

    def __init__(self) -> None:
        self.state = "start"  # start -> think -> text
        self.buf = ""

    def feed(self, piece: str) -> list[tuple[str, str]]:
        if self.state == "text":
            return [("text", piece)] if piece else []
        self.buf += piece
        out: list[tuple[str, str]] = []
        if self.state == "start":
            head = self.buf.lstrip()
            if not head or "<think>".startswith(head):
                return out  # not decided yet
            if not head.startswith("<think>"):
                self.state = "text"
                text, self.buf = self.buf, ""
                return [("text", text)]
            self.state = "think"
            self.buf = head[len("<think>"):]
        end = self.buf.find("</think>")
        if end >= 0:
            if self.buf[:end]:
                out.append(("reasoning", self.buf[:end]))
            rest = self.buf[end + len("</think>"):].lstrip()
            self.state, self.buf = "text", ""
            if rest:
                out.append(("text", rest))
            return out
        keep = len("</think>") - 1  # hold back a tag that may be split across deltas
        if len(self.buf) > keep:
            out.append(("reasoning", self.buf[:-keep]))
            self.buf = self.buf[-keep:]
        return out


def _replay(result: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = [("messageStart", {"role": "assistant"})]
    for i, block in enumerate(result["output"]["message"]["content"]):
        if "toolUse" in block:
            tu = block["toolUse"]
            events.append(("contentBlockStart", {"start": {"toolUse": {"toolUseId": tu["toolUseId"], "name": tu["name"]}},
                                                 "contentBlockIndex": i}))
            events.append(("contentBlockDelta", {"delta": {"toolUse": {"input": json.dumps(tu["input"])}},
                                                 "contentBlockIndex": i}))
        elif "reasoningContent" in block:
            text = block["reasoningContent"]["reasoningText"]["text"]
            events.append(("contentBlockDelta", {"delta": {"reasoningContent": {"text": text}}, "contentBlockIndex": i}))
        else:
            events.append(("contentBlockDelta", {"delta": {"text": block["text"]}, "contentBlockIndex": i}))
        events.append(("contentBlockStop", {"contentBlockIndex": i}))
    events.append(("messageStop", {"stopReason": result["stopReason"]}))
    events.append(("metadata", {"usage": result["usage"], "metrics": result["metrics"]}))
    return events


async def probe(client: httpx.AsyncClient, timeout: float = 3.0) -> tuple[bool, str]:
    """Quick check: GET /models answers and lists the configured model."""
    try:
        resp = await client.get(f"{base_url()}/models", headers=_headers(), timeout=timeout)
        resp.raise_for_status()
        ids = [m.get("id") for m in resp.json().get("data", [])]
    except (httpx.HTTPError, ValueError) as err:
        return False, f"{base_url()}/models: {err.__class__.__name__}: {err}"
    want = model_name()
    if ids and want not in ids:
        return False, f"{base_url()} serves {ids}, not {want!r} (set LLM_MODEL)"
    return True, f"{base_url()} serves {want}"
