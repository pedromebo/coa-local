"""Calls the local COA API as COA_ADMIN_EMAIL and prints the JSON answer.

    coa_call.py METHOD PATH [JSON body]
    coa_call.py GET /namespaces
    coa_call.py POST /namespaces/<id>/sources/<id>/approve '{}'

Runs inside the compose network with the coa-api image (README, "Running scripts against the stack").
Never prints the token.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import urllib.error
import urllib.request

import boto3

API = os.environ.get("COA_API_URL", "http://coa-api:8080/prod").rstrip("/")
PLAN = json.load(open(os.environ.get("COA_PLAN", "/runtime/plan.json"), encoding="utf-8"))


def token() -> str:
    auth = boto3.client("cognito-idp").initiate_auth(
        ClientId=PLAN["cognito"]["webClientId"],
        AuthFlow="USER_PASSWORD_AUTH",
        AuthParameters={"USERNAME": os.environ["COA_ADMIN_EMAIL"], "PASSWORD": os.environ["COA_ADMIN_PASSWORD"]},
    )["AuthenticationResult"]
    return auth["IdToken"]


def call(method: str, path: str, tok: str, body: object | None = None, timeout: int = 120) -> tuple[int, object]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", f"Bearer {tok}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw, status = resp.read().decode(), resp.status
    except urllib.error.HTTPError as err:
        raw, status = err.read().decode(), err.code
    try:
        return status, json.loads(raw) if raw else {}
    except ValueError:
        return status, raw


def main() -> int:
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    method, path = sys.argv[1].upper(), sys.argv[2]
    raw = sys.argv[3] if len(sys.argv) > 3 else base64.b64decode(os.environ.get("COA_BODY_B64", "")).decode()
    body = json.loads(raw) if raw else None
    status, out = call(method, path, token(), body)
    print(f"HTTP {status}")
    print(json.dumps(out, indent=2, ensure_ascii=False) if not isinstance(out, str) else out)
    return 0 if status < 400 else 1


if __name__ == "__main__":
    sys.exit(main())
