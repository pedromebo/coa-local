"""Smoke test: Bedrock calls shaped like COA's, through the gateway to the real backends.

Run inside the compose network: AWS_ENDPOINT_URL_BEDROCK_RUNTIME=http://bedrock-gateway:8080
"""
import json
import math
import os
import time

import boto3
from botocore.config import Config

BASE = os.environ.get("AWS_ENDPOINT_URL_BEDROCK_RUNTIME", "http://bedrock-gateway:8080")
CFG = Config(read_timeout=900, retries={"max_attempts": 1})
HAIKU = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
SONNET = "us.anthropic.claude-sonnet-5"


def client(profile: str | None = None):
    url = f"{BASE}/p/{profile}" if profile else BASE
    return boto3.client("bedrock-runtime", endpoint_url=url, config=CFG)


def timed(name, fn):
    t = time.monotonic()
    try:
        detail = fn()
        print(f"OK   {name} ({time.monotonic() - t:.1f}s) {detail or ''}")
    except Exception as e:
        print(f"FAIL {name}: {type(e).__name__}: {str(e)[:300]}")


def embeddings():
    body = {"texts": ["customer order", "pedido de cliente", "aircraft engine failure"],
            "input_type": "search_document", "output_dimension": 1024, "embedding_types": ["float"]}
    vecs = json.loads(client().invoke_model(modelId="us.cohere.embed-v4:0", body=json.dumps(body))["body"].read())["embeddings"]["float"]
    cos = lambda a, b: sum(x * y for x, y in zip(a, b)) / math.sqrt(sum(x * x for x in a) * sum(y * y for y in b))
    assert len(vecs) == 3 and len(vecs[0]) == 1024
    assert cos(vecs[0], vecs[1]) > cos(vecs[0], vecs[2]), "multilingual similarity looks wrong"
    return f"dim={len(vecs[0])} sim(en,es)={cos(vecs[0], vecs[1]):.2f} sim(en,other)={cos(vecs[0], vecs[2]):.2f}"


def enrichment_json():
    # The shape of a table-enrichment call: system prompt + JSON answer, bulk profile.
    resp = client("bulk").converse(
        modelId=HAIKU,
        system=[{"text": "You describe database tables for a data catalog. Answer with JSON only."}],
        messages=[{"role": "user", "content": [{"text": 'Table "orders" columns: order_id int, customer_id int, '
                                                        'total_eur numeric, created_at timestamp. Return {"description": str, '
                                                        '"synonyms": [str]}'}]}],
        inferenceConfig={"maxTokens": 400, "temperature": 0},
    )
    text = resp["output"]["message"]["content"][-1]["text"].strip().strip("`").removeprefix("json").strip()
    data = json.loads(text)
    assert data["description"] and isinstance(data["synonyms"], list)
    return f"synonyms={data['synonyms'][:3]} tokens={resp['usage']['totalTokens']}"


def sql_tool_use():
    # The shape of NL->SQL with a tool: default profile (Claude if a key is set, else Ollama).
    tools = {"tools": [{"toolSpec": {"name": "submit_sql", "description": "Submit the final SQL query",
                                     "inputSchema": {"json": {"type": "object", "properties": {"sql": {"type": "string"}},
                                                              "required": ["sql"]}}}}],
             "toolChoice": {"tool": {"name": "submit_sql"}}}
    resp = client().converse(
        modelId=SONNET,
        messages=[{"role": "user", "content": [{"text": "Tables: orders(order_id, customer_id, total_eur, created_at). "
                                                        "Question: total revenue in 2025. Submit the SQL."}]}],
        toolConfig=tools, inferenceConfig={"maxTokens": 800},
    )
    tu = next(c["toolUse"] for c in resp["output"]["message"]["content"] if "toolUse" in c)
    assert "sum" in tu["input"]["sql"].lower(), tu
    return f"stop={resp['stopReason']} sql={tu['input']['sql'][:80]!r}"


def streaming():
    resp = client().converse_stream(modelId=SONNET, messages=[{"role": "user", "content": [{"text": "Say hello in Spanish, 3 words."}]}],
                                    inferenceConfig={"maxTokens": 100})
    parts, usage = [], None
    for ev in resp["stream"]:
        if "contentBlockDelta" in ev:
            parts.append(ev["contentBlockDelta"]["delta"].get("text", ""))
        if "metadata" in ev:
            usage = ev["metadata"]["usage"]
    assert "".join(parts).strip()
    return f"text={''.join(parts).strip()[:60]!r} usage={usage}"


print("routing:", json.loads(__import__("urllib.request").request.urlopen(f"{BASE}/health").read())["backends"])
timed("embeddings cohere-v4 -> bge-m3", embeddings)
timed("enrichment JSON (profile bulk)", enrichment_json)
timed("NL->SQL tool use (profile default)", sql_tool_use)
timed("converse-stream (profile default)", streaming)
