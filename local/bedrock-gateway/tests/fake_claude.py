#!/usr/bin/env python3
"""Stand-in for `claude -p` in the tests: records its call and answers in stream-json."""
import json
import os
import sys

args = sys.argv[1:]
message = json.loads(sys.stdin.readline())
with open(os.environ["FAKE_CLAUDE_LOG"], "a", encoding="utf-8") as f:
    f.write(json.dumps({"args": args, "message": message, "cwd": os.getcwd(), "home": os.environ.get("HOME")}) + "\n")
text = " ".join(c.get("text", "") for c in message["message"]["content"])
result = {"type": "result", "subtype": "success", "is_error": False, "result": "hola desde claude code",
          "usage": {"input_tokens": 3, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 7, "output_tokens": 5}}
if "LIMIT" in text:
    result.update(is_error=True, result="Claude AI usage limit reached|1765900000")
elif "--json-schema" in args:
    schema = json.loads(args[args.index("--json-schema") + 1])
    name = schema["properties"]["tool_calls"]["items"]["properties"]["name"]["enum"][0]
    result["structured_output"] = {"text": "voy a consultar", "tool_calls": [{"name": name, "input": {"q": "SELECT 1"}}]}
    result["result"] = json.dumps(result["structured_output"])
print(json.dumps({"type": "system", "subtype": "init"}))
print(json.dumps(result))
