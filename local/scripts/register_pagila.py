"""Registers the Pagila sample database (scripts/load-pagila.sh or .ps1) as a COA data source and scans it.

Runs inside the compose network with the coa-api image (see README, "Sample data: Pagila"):
  * logs in as COA_ADMIN_EMAIL (Cognito in Floci);
  * creates the namespace "pagila" if it does not exist;
  * stores the read-only login in Floci's Secrets Manager as coa-local/pagila-reader, tagged
    for that namespace (COA only uses a secret tagged for the namespace that registers it);
  * creates the JDBC source "Pagila" (PostgreSQL at sample-db:5432, schema public), which
    queues a scan, and follows the scan until it ends. --rescan re-scans an existing source.

Never prints passwords or tokens.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

import boto3

API = os.environ.get("COA_API_URL", "http://coa-api:8080/prod").rstrip("/")
PLAN = json.load(open(os.environ.get("COA_PLAN", "/runtime/plan.json"), encoding="utf-8"))
NAMESPACE = "pagila"
SOURCE = "Pagila"
SECRET = "coa-local/pagila-reader"
SCANNING = {"REGISTERED", "SCANNING", "ENRICHING"}


def call(method: str, path: str, token: str, body: dict | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(API + path, data=json.dumps(body).encode() if body is not None else None, method=method)
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw, status = resp.read().decode(), resp.status
    except urllib.error.HTTPError as err:
        raw, status = err.read().decode(), err.code
    return status, (json.loads(raw) if raw else {})


def must(status: int, body: dict, what: str, ok: tuple[int, ...] = (200, 201, 202)) -> dict:
    if status not in ok:
        sys.exit(f"{what} failed: HTTP {status} {json.dumps(body)[:500]}")
    return body


def namespace_tag_key() -> str:
    # Same derivation as coa_common.constants.namespace_tag_key, with the stack's prefix.
    os.environ.setdefault("RESOURCE_TAG_PREFIX", PLAN["functions"]["coa-dev-sources-api"]["env"].get("RESOURCE_TAG_PREFIX", "coa"))
    from coa_common.constants import namespace_tag_key as key  # noqa: PLC0415

    return key()


def ensure_secret(namespace_id: str) -> str:
    sm = boto3.client("secretsmanager")
    value = json.dumps({"username": "coa_reader", "password": os.environ["PAGILA_READER_PASSWORD"]})
    try:
        arn = sm.describe_secret(SecretId=SECRET)["ARN"]
        sm.put_secret_value(SecretId=SECRET, SecretString=value)
    except sm.exceptions.ResourceNotFoundException:
        arn = sm.create_secret(Name=SECRET, SecretString=value, Description="Pagila read-only login (local)")["ARN"]
    key = namespace_tag_key()
    tags = {t["Key"]: t["Value"] for t in sm.describe_secret(SecretId=arn).get("Tags", [])}
    bound = set((tags.get(key) or "").split())
    if namespace_id not in bound:
        sm.tag_resource(SecretId=arn, Tags=[{"Key": key, "Value": " ".join(sorted(bound | {namespace_id}))}])
    print(f"secret {SECRET} tagged {key} for namespace {namespace_id}")
    return arn


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--rescan", action="store_true", help="re-scan the source if it already exists")
    parser.add_argument("--timeout", type=int, default=3600, help="seconds to wait for the scan")
    args = parser.parse_args()

    auth = boto3.client("cognito-idp").initiate_auth(
        ClientId=PLAN["cognito"]["webClientId"],
        AuthFlow="USER_PASSWORD_AUTH",
        AuthParameters={"USERNAME": os.environ["COA_ADMIN_EMAIL"], "PASSWORD": os.environ["COA_ADMIN_PASSWORD"]},
    )["AuthenticationResult"]
    token = auth["IdToken"]

    _, body = call("GET", "/namespaces", token)
    ns = next((n for n in body.get("namespaces") or body.get("items") or [] if n.get("name") == NAMESPACE and n.get("status") == "ACTIVE"), None)
    if ns is None:
        body = must(*call("POST", "/namespaces", token, {
            "name": NAMESPACE, "displayName": "Pagila (DVD rental)",
            "description": "Pagila sample database, PostgreSQL license", "owner": os.environ["COA_ADMIN_EMAIL"],
        }), "create namespace")
        ns = body.get("namespace") or body
        print(f"namespace {NAMESPACE} created")
    ns_id = ns["namespaceId"]
    print(f"namespace {NAMESPACE}: {ns_id}")

    secret_arn = ensure_secret(ns_id)

    _, body = call("GET", f"/namespaces/{ns_id}/sources", token)
    src = next((s for s in body.get("items") or body.get("sources") or [] if s.get("name") == SOURCE), None)
    if src is None:
        body = must(*call("POST", f"/namespaces/{ns_id}/sources", token, {
            "sourceType": "DATABASE",
            "databaseSource": {
                "name": SOURCE,
                "jdbcConfiguration": {
                    "engine": "POSTGRESQL", "host": "sample-db", "port": 5432,
                    "databaseName": "pagila", "schemaFilter": "public", "credentialSecretArn": secret_arn,
                },
                "metadataEnrichmentEnabled": True,
            },
        }), "create source")
        src = body.get("source") or body
        print(f"source {SOURCE} created; scan queued")
    elif args.rescan:
        must(*call("POST", f"/namespaces/{ns_id}/sources/{src['sourceId']}/rescan", token, {}), "rescan")
        print(f"source {SOURCE}: re-scan queued")
    src_id = src["sourceId"]

    deadline, last = time.time() + args.timeout, None
    while time.time() < deadline:
        _, body = call("GET", f"/namespaces/{ns_id}/sources/{src_id}", token)
        current = body.get("source") or body
        status = current.get("status")
        if status != last:
            print(f"{time.strftime('%H:%M:%S')} source status: {status}", flush=True)
            last = status
        if status not in SCANNING:
            break
        time.sleep(5)
    _, job = call("GET", f"/namespaces/{ns_id}/sources/{src_id}/scan", token)
    print("last scan job:", json.dumps(job, default=str)[:800])
    _, tables = call("GET", f"/namespaces/{ns_id}/sources/{src_id}/tables", token)
    items = tables.get("tables") or tables.get("items") or []
    print(f"tables discovered: {len(items)}")
    print(f"namespaceId={ns_id} sourceId={src_id}")
    return 0 if last in ("PENDING_REVIEW", "RESCAN_REVIEW", "COMPLETED", "APPROVED") else 1


if __name__ == "__main__":
    sys.exit(main())
