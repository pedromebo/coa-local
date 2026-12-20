"""Smoke test of the cloud profile's gateway with a real Claude seat: boto3 -> gateway -> claude -p.

Checks what COA needs from Bedrock: Converse text, a tool call round trip (as Serve's SQL agent
does), an image (document preprocessing), ConverseStream, and Cohere embeddings (bge-m3 on the CPU).

    python smoke_cloud_gateway.py http://localhost:8090
"""

from __future__ import annotations

import base64
import struct
import sys
import time
import zlib

import boto3
from botocore.config import Config

URL = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8090"


def client(profile: str = "default"):
    endpoint = URL if profile == "default" else f"{URL}/p/{profile}"
    return boto3.client("bedrock-runtime", endpoint_url=endpoint, region_name="us-east-1",
                        aws_access_key_id="test", aws_secret_access_key="test",
                        config=Config(read_timeout=600, retries={"max_attempts": 2}))


def red_png() -> bytes:
    raw = b"".join(b"\x00" + b"\xd0\x10\x10" * 16 for _ in range(16))
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 16, 16, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def timed(name, fn):
    t = time.monotonic()
    try:
        detail = fn()
        print(f"OK    {name:<22} {time.monotonic() - t:5.1f}s  {detail}")
        return True
    except Exception as e:  # noqa: BLE001 - report and go on
        print(f"FAIL  {name:<22} {time.monotonic() - t:5.1f}s  {type(e).__name__}: {str(e)[:200]}")
        return False


SONNET = "us.anthropic.claude-sonnet-5-v1:0"
HAIKU = "us.anthropic.claude-haiku-5-v1:0"


def text():
    r = client().converse(modelId=SONNET, system=[{"text": "Answer with one word."}],
                          messages=[{"role": "user", "content": [{"text": "Capital of France?"}]}])
    out = r["output"]["message"]["content"][0]["text"]
    assert "paris" in out.lower(), out
    return f"{out!r} tokens={r['usage']['totalTokens']}"


def tools():
    tool = {"toolSpec": {"name": "run_sql", "description": "Run a read-only SQL query on the Pagila database",
                         "inputSchema": {"json": {"type": "object", "properties": {"sql": {"type": "string"}}, "required": ["sql"]}}}}
    msgs = [{"role": "user", "content": [{"text": "How many films are rated PG-13? Use the tool."}]}]
    r = client().converse(modelId=SONNET, messages=msgs, toolConfig={"tools": [tool]})
    assert r["stopReason"] == "tool_use", r["stopReason"]
    call = next(c["toolUse"] for c in r["output"]["message"]["content"] if "toolUse" in c)
    msgs += [r["output"]["message"],
             {"role": "user", "content": [{"toolResult": {"toolUseId": call["toolUseId"], "content": [{"json": {"count": 223}}]}}]}]
    r2 = client().converse(modelId=SONNET, messages=msgs, toolConfig={"tools": [tool]})
    answer = " ".join(c.get("text", "") for c in r2["output"]["message"]["content"])
    assert "223" in answer, answer
    return f"sql={call['input'].get('sql', '')[:60]!r} -> {answer[:60]!r}"


def vision():
    r = client("vision").converse(modelId=HAIKU, messages=[{"role": "user", "content": [
        {"text": "What is the main colour of this image? One word."},
        {"image": {"format": "png", "source": {"bytes": red_png()}}}]}])
    out = r["output"]["message"]["content"][0]["text"]
    assert "red" in out.lower(), out
    return repr(out)


def stream():
    r = client().converse_stream(modelId=HAIKU, messages=[{"role": "user", "content": [{"text": "Say hello in Spanish, one word."}]}])
    text = "".join(e["contentBlockDelta"]["delta"].get("text", "") for e in r["stream"] if "contentBlockDelta" in e)
    assert "hola" in text.lower(), text
    return repr(text)


def embed():
    import json
    r = client().invoke_model(modelId="cohere.embed-v4:0", body=json.dumps({"texts": ["film rental", "alquiler de películas"], "input_type": "search_document"}))
    vecs = json.loads(r["body"].read())["embeddings"]["float"]
    assert len(vecs) == 2 and len(vecs[0]) == 1024
    return f"2 x {len(vecs[0])}"


results = [timed(n, f) for n, f in [("converse text", text), ("tool round trip", tools), ("vision (image)", vision),
                                    ("converse stream", stream), ("cohere embeddings", embed)]]
print(f"{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
