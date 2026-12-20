"""Smoke test for the local OpenAI-compatible model server.

    python local/scripts/check_local_llm.py            # host: http://127.0.0.1:8080/v1
    python local/scripts/check_local_llm.py --gateway  # also through the bedrock-gateway

Checks GET /v1/models lists the model, then chats: non-streaming, without reasoning\n(enable_thinking=false, with a system message) and streaming,
and that a leading <think> block can be split off so the answer parses as JSON.
Standard library only. LLM_BASE_URL, LLM_MODEL, LLM_API_KEY, LLM_TIMEOUT as in the gateway.
Exit code 0 when every check passes.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

BASE = (os.environ.get("LLM_BASE_URL") or "http://127.0.0.1:8080/v1").rstrip("/")
MODEL = os.environ.get("LLM_MODEL") or "qwen4-35b-a3b"
KEY = os.environ.get("LLM_API_KEY") or "local"
TIMEOUT = float(os.environ.get("LLM_TIMEOUT") or 120)
THINK = re.compile(r"^\s*<think>.*?</think>\s*", re.S)
PROMPT = 'Reply with only this JSON object and nothing else: {"ok": true, "sum": 2+3 evaluated}'


def call(method: str, url: str, body: dict | None = None, timeout: float = TIMEOUT):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {KEY}", "Content-Type": "application/json"})
    return urllib.request.urlopen(req, timeout=timeout)


def answer_json(text: str) -> dict:
    text = THINK.sub("", text).strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    return json.loads(text)


def check(name: str, fn) -> bool:
    started = time.monotonic()
    try:
        detail = fn()
    except (urllib.error.URLError, OSError, ValueError, KeyError, AssertionError) as err:
        print(f"FAIL {name}: {err.__class__.__name__}: {err}")
        return False
    print(f"ok   {name} ({time.monotonic() - started:.1f}s) {detail}")
    return True


def models() -> str:
    with call("GET", f"{BASE}/models", timeout=5) as r:
        ids = [m["id"] for m in json.load(r)["data"]]
    assert MODEL in ids, f"{MODEL!r} not in {ids}; set LLM_MODEL"
    return f"{BASE} serves {ids}"


def chat() -> str:
    body = {"model": MODEL, "messages": [{"role": "user", "content": PROMPT}], "max_tokens": 1024,
            "temperature": 0.0, "stream": False}
    with call("POST", f"{BASE}/chat/completions", body) as r:
        data = json.load(r)
    parsed = answer_json(data["choices"][0]["message"]["content"])
    assert parsed.get("sum") == 5, parsed
    return f"answer {parsed} usage {data.get('usage', '-')}"


def no_think() -> str:
    body = {"model": MODEL, "messages": [{"role": "system", "content": "You answer with JSON only."},
                                         {"role": "user", "content": PROMPT}],
            "max_tokens": 64, "temperature": 0.0, "stream": False, "enable_thinking": False,
            "chat_template_kwargs": {"enable_thinking": False}}
    with call("POST", f"{BASE}/chat/completions", body) as r:
        data = json.load(r)
    text = data["choices"][0]["message"]["content"]
    parsed = answer_json(text)
    assert parsed.get("sum") == 5, parsed
    return f"answer {parsed} in {data.get('usage', {}).get('completion_tokens', '?')} tokens"


def stream() -> str:
    body = {"model": MODEL, "messages": [{"role": "user", "content": PROMPT}], "max_tokens": 1024,
            "temperature": 0.0, "stream": True}
    text, chunks, done = "", 0, False
    with call("POST", f"{BASE}/chat/completions", body) as r:
        for raw in r:
            line = raw.decode().strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                done = True
                break
            chunks += 1
            text += (json.loads(payload)["choices"][0].get("delta") or {}).get("content") or ""
    assert done, "stream ended without data: [DONE]"
    return f"{chunks} chunks, answer {answer_json(text)}"


def gateway() -> str:
    url = os.environ.get("GATEWAY_URL", "http://127.0.0.1:8090")
    with urllib.request.urlopen(f"{url}/health", timeout=5) as r:
        health = json.load(r)
    assert "openai" in health["backends"], f"gateway not using the local LLM: {health.get('local_llm')}"
    body = {"messages": [{"role": "user", "content": [{"text": PROMPT}]}],
            "inferenceConfig": {"maxTokens": 1024, "temperature": 0.0}}
    req = urllib.request.Request(f"{url}/model/us.anthropic.claude-sonnet-5/converse", data=json.dumps(body).encode(),
                                 method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        out = json.load(r)
    texts = [b["text"] for b in out["output"]["message"]["content"] if "text" in b]
    return f"{health['local_llm']}; Converse answer {answer_json(texts[-1])}"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--gateway", action="store_true", help="also check the bedrock-gateway uses it")
    args = ap.parse_args()
    results = [check("GET /v1/models", models)]
    if results[0]:  # no point waiting on chat timeouts when the server is down
        results += [check("chat (stream=false)", chat), check("chat (enable_thinking=false, system)", no_think),
                    check("chat (stream=true)", stream)]
        if args.gateway:
            results.append(check("bedrock-gateway -> local LLM", gateway))
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
