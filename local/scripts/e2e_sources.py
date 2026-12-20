"""End-to-end check of phase 2: database sources on the local stack.

Runs inside the compose network like e2e_api.py (see README):
  docker run ... --entrypoint python coa-local-coa-api /scripts/e2e_sources.py

Needs scripts/load-pagila.sh (data) and, for the enrichment checks, register_pagila.py
(the enriched "Pagila" source). It uses a fixed namespace "e2e-sources" (created once and
kept: deleting a namespace needs the metrics and ontology services of later phases), adds
a small JDBC source without AI enrichment (film, actor, film_actor), follows the whole scan
pipeline (SQS -> trigger -> Step Functions -> discovery -> local federation -> ECS task ->
PENDING_REVIEW), reviews and approves it, and deletes it again.

Reads COA_ADMIN_* and PAGILA_READER_PASSWORD from the environment; never prints them.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid

import boto3

API = os.environ.get("COA_API_URL", "http://coa-api:8080/prod").rstrip("/")
PLAN = json.load(open(os.environ.get("COA_PLAN", "/runtime/plan.json"), encoding="utf-8"))
SECRET = "coa-local/pagila-reader"
results: list[tuple[str, bool]] = []
TOKEN = ""


def call(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(API + path, data=json.dumps(body).encode() if body is not None else None, method=method)
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", f"Bearer {TOKEN}")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw, status = resp.read().decode(), resp.status
    except urllib.error.HTTPError as err:
        raw, status = err.read().decode(), err.code
    try:
        return status, (json.loads(raw) if raw else {})
    except json.JSONDecodeError:
        return status, {"raw": raw}


def check(name: str, ok: bool, detail: object = "") -> bool:
    results.append((name, ok))
    print(f"{'OK  ' if ok else 'FAIL'} {name}  {'' if ok else str(detail)[:400]}", flush=True)
    return ok


def items(body: dict, *keys: str) -> list[dict]:
    for key in (*keys, "items"):
        if isinstance(body.get(key), list):
            return body[key]
    return []


def wait_status(base: str, until: set[str], timeout: int = 600) -> str:
    deadline, status = time.time() + timeout, ""
    while time.time() < deadline:
        _, body = call("GET", base)
        status = (body.get("source") or body).get("status", "")
        if status in until:
            return status
        time.sleep(3)
    return status


def bind_secret(sm, arn: str, namespace_id: str) -> None:
    os.environ.setdefault("RESOURCE_TAG_PREFIX", PLAN["functions"]["coa-dev-sources-api"]["env"].get("RESOURCE_TAG_PREFIX", "coa"))
    from coa_common.constants import namespace_tag_key  # noqa: PLC0415

    key = namespace_tag_key()
    tags = {t["Key"]: t["Value"] for t in sm.describe_secret(SecretId=arn).get("Tags", [])}
    bound = set((tags.get(key) or "").split())
    if namespace_id not in bound:
        sm.tag_resource(SecretId=arn, Tags=[{"Key": key, "Value": " ".join(sorted(bound | {namespace_id}))}])


def main() -> int:
    global TOKEN
    TOKEN = boto3.client("cognito-idp").initiate_auth(
        ClientId=PLAN["cognito"]["webClientId"],
        AuthFlow="USER_PASSWORD_AUTH",
        AuthParameters={"USERNAME": os.environ["COA_ADMIN_EMAIL"], "PASSWORD": os.environ["COA_ADMIN_PASSWORD"]},
    )["AuthenticationResult"]["IdToken"]

    # -- fixture: namespace e2e-sources and the Pagila secret bound to it --
    _, body = call("GET", "/namespaces")
    ns = next((n for n in items(body, "namespaces") if n.get("name") == "e2e-sources" and n.get("status") == "ACTIVE"), None)
    if ns is None:
        status, body = call("POST", "/namespaces", {
            "name": "e2e-sources", "displayName": "E2E sources", "description": "kept by e2e_sources.py",
            "owner": os.environ["COA_ADMIN_EMAIL"],
        })
        ns = body.get("namespace") or body
    ns_id = ns["namespaceId"]
    sm = boto3.client("secretsmanager")
    value = json.dumps({"username": "coa_reader", "password": os.environ["PAGILA_READER_PASSWORD"]})
    try:
        secret_arn = sm.describe_secret(SecretId=SECRET)["ARN"]
    except sm.exceptions.ResourceNotFoundException:
        secret_arn = sm.create_secret(Name=SECRET, SecretString=value)["ARN"]
    bind_secret(sm, secret_arn, ns_id)
    base = f"/namespaces/{ns_id}/sources"

    def jdbc(secret: str, name: str) -> dict:
        return {"sourceType": "DATABASE", "databaseSource": {
            "name": name,
            "jdbcConfiguration": {
                "engine": "POSTGRESQL", "host": "sample-db", "port": 5432, "databaseName": "pagila",
                "schemaFilter": "public", "tableFilter": "film,actor,film_actor", "credentialSecretArn": secret,
            },
            "metadataEnrichmentEnabled": False,
        }}

    # -- the credential secret must be tagged for the namespace --
    stray = sm.create_secret(Name=f"coa-local/e2e-untagged-{uuid.uuid4().hex[:8]}", SecretString=value)["ARN"]
    try:
        status, body = call("POST", base, jdbc(stray, "e2e untagged"))
        check("untagged credential secret is refused", status in (400, 403), (status, body))
    finally:
        sm.delete_secret(SecretId=stray, ForceDeleteWithoutRecovery=True)

    # -- create + scan --
    name = f"e2e-{uuid.uuid4().hex[:6]}"
    status, body = call("POST", base, jdbc(secret_arn, name))
    src = body.get("source") or body
    src_id = src.get("sourceId")
    if not check("POST source (JDBC PostgreSQL) -> 202", status in (200, 201, 202) and bool(src_id), (status, body)):
        return summary()
    src_path = f"{base}/{src_id}"
    final = wait_status(src_path, {"PENDING_REVIEW", "SCAN_FAILED", "COMPLETED"}, 600)
    check("scan pipeline ends in PENDING_REVIEW", final == "PENDING_REVIEW", final)

    _, job = call("GET", f"{src_path}/scan")
    last = (items(job, "scanJobs") or [{}])[0]
    check("scan job COMPLETED with 3 tables", last.get("status") == "COMPLETED" and str(last.get("tablesDiscovered")) == "3", last)

    _, body = call("GET", f"{src_path}/tables")
    tables = {t.get("name"): t for t in items(body, "tables")}
    check("tables listed: actor, film, film_actor", set(tables) == {"actor", "film", "film_actor"}, list(tables))

    status, detail = call("GET", f"{src_path}/tables/public.film_actor")
    fks = {(fk.get("column"), fk.get("targetTable")) for fk in detail.get("foreignKeys") or []}
    check("film_actor: columns and catalog FKs to film and actor (no AI)",
          len(detail.get("columns") or []) >= 3 and {("film_id", "film"), ("actor_id", "actor")} <= fks, (status, fks))

    row = boto3.resource("dynamodb").Table(PLAN["functions"]["coa-dev-sources-api"]["env"]["SOURCES_TABLE"]).get_item(
        Key={"PK": f"NS#{ns_id}", "SK": f"SRC#{src_id}"}).get("Item") or {}
    check("source marked queryable (local federation step)", row.get("queryable") is True, row.get("queryable"))

    # -- review: one table by hand, then approve the source (bulk review worker via SQS) --
    status, body = call("PUT", f"{src_path}/tables/public.actor/review", {"decision": "APPROVED"})
    check("PUT table review APPROVED", status == 200, (status, body))
    status, body = call("POST", f"{src_path}/approve", {})
    check("POST source approve accepted", status in (200, 202), (status, body))
    final = wait_status(src_path, {"APPROVED", "APPROVAL_FAILED"}, 180)
    check("source APPROVED (bulk review worker)", final == "APPROVED", final)

    # -- delete (delete worker via SQS) --
    status, body = call("DELETE", src_path)
    check("DELETE source -> 202", status in (200, 202), (status, body))
    deadline, gone = time.time() + 120, False
    while time.time() < deadline and not gone:
        time.sleep(3)
        gone = call("GET", src_path)[0] == 404
    check("source gone after the delete worker ran", gone)

    # -- the enriched Pagila source (register_pagila.py), read only --
    _, body = call("GET", "/namespaces")
    pag = next((n for n in items(body, "namespaces") if n.get("name") == "pagila" and n.get("status") == "ACTIVE"), None)
    if pag is None:
        print("SKIP enrichment checks: run scripts/register_pagila.py first")
    else:
        pbase = f"/namespaces/{pag['namespaceId']}/sources"
        _, body = call("GET", pbase)
        psrc = next((s for s in items(body, "sources") if s.get("name") == "Pagila"), None)
        if check("Pagila source registered", psrc is not None):
            _, film = call("GET", f"{pbase}/{psrc['sourceId']}/tables/public.film")
            meta = film.get("businessMetadata") or {}
            check("film: AI description and synonyms (local model via gateway)",
                  meta.get("enrichmentSource") == "AI_GENERATED" and len(meta.get("description") or "") > 20 and bool(meta.get("synonyms")),
                  meta)
    return summary()


def summary() -> int:
    passed = sum(ok for _, ok in results)
    print(f"\n{passed}/{len(results)} checks passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
