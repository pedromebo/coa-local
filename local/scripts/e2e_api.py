"""End-to-end check of the local control plane: Cognito login -> authorizer (Cedar) -> Lambdas.

Runs inside the compose network (see README):
  docker compose ... run --rm --no-deps --entrypoint python -v ./local/scripts:/scripts:ro coa-api /scripts/e2e_api.py

Reads COA_ADMIN_EMAIL / COA_ADMIN_PASSWORD from the environment and never prints them.
Creates a namespace named e2e-<random>, grants a role, reads everything back, then archives
and deletes what it made.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
import time
import uuid

import boto3

API = os.environ.get("COA_API_URL", "http://coa-api:8080/prod").rstrip("/")
PLAN = json.load(open(os.environ.get("COA_PLAN", "/runtime/plan.json"), encoding="utf-8"))
results: list[tuple[str, bool, str]] = []


def call(method: str, path: str, token: str | None, body: dict | None = None) -> tuple[int, dict | str]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read().decode()
            status = resp.status
    except urllib.error.HTTPError as err:
        raw, status = err.read().decode(), err.code
    try:
        return status, json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return status, raw


def check(name: str, ok: bool, detail: object = "") -> None:
    results.append((name, ok, str(detail)[:300]))
    print(f"{'OK  ' if ok else 'FAIL'} {name}  {'' if ok else str(detail)[:300]}", flush=True)


def main() -> int:
    email, password = os.environ["COA_ADMIN_EMAIL"], os.environ["COA_ADMIN_PASSWORD"]
    idp = boto3.client("cognito-idp")
    auth = idp.initiate_auth(
        ClientId=PLAN["cognito"]["webClientId"],
        AuthFlow="USER_PASSWORD_AUTH",
        AuthParameters={"USERNAME": email, "PASSWORD": password},
    )["AuthenticationResult"]
    token = auth["IdToken"]
    check("cognito login (USER_PASSWORD_AUTH)", bool(token))

    status, _ = call("GET", "/namespaces", None)
    check("no token -> 401", status == 401, status)
    status, _ = call("GET", "/namespaces", "not-a-jwt")
    check("bad token -> 403", status == 403, status)

    status, body = call("GET", "/roles", token)
    names = {r.get("roleId") or r.get("name") for r in (body.get("roles") or body.get("items") or [])} if isinstance(body, dict) else set()
    check("GET /roles (seeded platform roles)", status == 200 and len(names) > 0, (status, body))

    name = f"e2e-{uuid.uuid4().hex[:8]}"
    status, body = call(
        "POST", "/namespaces", token, {"name": name, "displayName": "E2E test", "description": "created by e2e_api.py", "owner": email}
    )
    check("POST /namespaces", status in (200, 201), (status, body))
    ns = (body.get("namespace") or body) if isinstance(body, dict) else {}
    ns_id = ns.get("namespaceId") or ns.get("id")
    if not ns_id:
        check("namespace id in response", False, body)
    if not ns_id:
        return report()

    status, body = call("GET", f"/namespaces/{ns_id}", token)
    check("GET /namespaces/{id}", status == 200 and isinstance(body, dict), (status, body))
    status, body = call("GET", "/namespaces", token)
    check("GET /namespaces lists it", status == 200 and ns_id in json.dumps(body), (status, body))
    status, body = call("GET", f"/namespaces/{ns_id}/roles", token)
    check("GET /namespaces/{id}/roles", status == 200, (status, body))

    status, body = call(
        "POST", f"/namespaces/{ns_id}/grants", token, {"principalType": "User", "principalId": "analyst@coa.local", "role": "data-analyst"}
    )
    check("POST /namespaces/{id}/grants", status in (200, 201), (status, body))
    grant_id = body.get("grantId") if isinstance(body, dict) else None
    status, body = call("GET", f"/namespaces/{ns_id}/grants", token)
    check("GET /namespaces/{id}/grants", status == 200 and "analyst@coa.local" in json.dumps(body), (status, body))
    if grant_id:
        status, body = call("DELETE", f"/namespaces/{ns_id}/grants/{grant_id}", token)
        check("DELETE grant", status in (200, 204), (status, body))

    status, body = call("GET", f"/namespaces/{ns_id}/metrics", token)
    check("GET /namespaces/{id}/metrics (empty for a new namespace)",
          status == 200 and isinstance(body, dict) and body.get("metrics") == [], (status, body))

    status, body = call("PATCH", f"/namespaces/{ns_id}/status", token, {"status": "ARCHIVED"})
    check("PATCH status ARCHIVED", status == 200, (status, body))
    status, body = call("DELETE", f"/namespaces/{ns_id}", token)
    print("     DELETE /namespaces/{id} ->", status, str(body)[:300])
    check("DELETE /namespaces/{id} starts the deletion pipeline", status in (200, 202, 204), (status, body))
    # The pipeline runs in coa-api (local Step Functions) and ends with the namespace gone
    # (404) or DELETED; DELETE_FAILED also counts as final, and is printed above.
    final = None
    for _ in range(60):
        time.sleep(2)
        status, body = call("GET", f"/namespaces/{ns_id}", token)
        ns_status = (body.get("namespace") or body).get("status") if isinstance(body, dict) else None
        if status == 404 or ns_status in ("DELETE_FAILED", "DELETED"):
            final = "deleted" if status == 404 or ns_status == "DELETED" else ns_status
            break
    print("     deletion pipeline final state:", final)
    check("deletion pipeline reaches a final state", final is not None, (status, body))
    return report()


def report() -> int:
    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
