"""Registers the synthetic IFRS 9 dataset (scripts/generate_ifrs9.py, load-ifrs9.sh) in COA.

Runs inside the compose network with the coa-api image, like register_pagila.py, with
data/ifrs9 mounted on /data:

  * namespace "ifrs9" (created if missing);
  * the read-only login as secret coa-local/ifrs9-reader, tagged for that namespace;
  * JDBC source "IFRS9 credit risk" on database ifrs9; follows the scan, then approves it;
  * FIBO modules loaded in the namespace (load_fibo.py), so the induction grounds on them;
  * document source "IFRS9 documents" with the 18 Markdown documents (policy, methodology,
    committee minutes, credit agreements, reports); follows ingestion to the end;
  * ontology induction from the JDBC source, then accepts the proposal with deploy.

Order matters: FIBO goes in before the first induction (see load_fibo.py).

Every step is skipped when its result already exists, so the script can be re-run. --only
limits it to some steps (source, docs, ontology). Never prints passwords or tokens.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

import boto3

sys.path.insert(0, os.path.dirname(__file__))
from register_documents import flat_name, put, running  # noqa: E402
from register_pagila import PLAN, call, must, namespace_tag_key  # noqa: E402
import load_fibo  # noqa: E402

DATA = os.environ.get("IFRS9_DIR", "/data")
NAMESPACE = "ifrs9"
DB_SOURCE = "IFRS9 credit risk"
DOC_SOURCE = "IFRS9 documents"
SECRET = "coa-local/ifrs9-reader"


def log(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


def ensure_secret(ns_id: str) -> str:
    sm = boto3.client("secretsmanager")
    value = json.dumps({"username": "coa_reader", "password": os.environ["PAGILA_READER_PASSWORD"]})
    try:
        arn = sm.describe_secret(SecretId=SECRET)["ARN"]
        sm.put_secret_value(SecretId=SECRET, SecretString=value)
    except sm.exceptions.ResourceNotFoundException:
        arn = sm.create_secret(Name=SECRET, SecretString=value, Description="IFRS 9 read-only login (local)")["ARN"]
    key = namespace_tag_key()
    tags = {t["Key"]: t["Value"] for t in sm.describe_secret(SecretId=arn).get("Tags", [])}
    bound = set((tags.get(key) or "").split())
    if ns_id not in bound:
        sm.tag_resource(SecretId=arn, Tags=[{"Key": key, "Value": " ".join(sorted(bound | {ns_id}))}])
    return arn


def find_source(token: str, ns_id: str, name: str) -> dict | None:
    _, body = call("GET", f"/namespaces/{ns_id}/sources", token)
    return next((s for s in body.get("items") or body.get("sources") or [] if s.get("name") == name), None)


def follow(token: str, ns_id: str, src_id: str, done, timeout: int, every: int = 10) -> dict:
    deadline, last, current = time.time() + timeout, None, {}
    while time.time() < deadline:
        _, body = call("GET", f"/namespaces/{ns_id}/sources/{src_id}", token)
        current = body.get("source") or body
        if current.get("status") != last:
            last = current.get("status")
            log(f"source status: {last}")
        if done(last):
            break
        time.sleep(every)
    return current


def step_source(token: str, ns_id: str, timeout: int) -> str:
    secret_arn = ensure_secret(ns_id)
    src = find_source(token, ns_id, DB_SOURCE)
    if src is None:
        body = must(*call("POST", f"/namespaces/{ns_id}/sources", token, {
            "sourceType": "DATABASE",
            "databaseSource": {
                "name": DB_SOURCE,
                "jdbcConfiguration": {"engine": "POSTGRESQL", "host": "sample-db", "port": 5432, "databaseName": "ifrs9",
                                      "schemaFilter": "public", "credentialSecretArn": secret_arn},
                "metadataEnrichmentEnabled": True,
            },
        }), "create source")
        src = body.get("source") or body
        log(f"source {DB_SOURCE} created; scan queued")
    src_id = src["sourceId"]
    cur = follow(token, ns_id, src_id, lambda s: s not in {"REGISTERED", "SCANNING", "ENRICHING"}, timeout, 5)
    status = cur.get("status")
    if status in ("PENDING_REVIEW", "RESCAN_REVIEW"):
        must(*call("POST", f"/namespaces/{ns_id}/sources/{src_id}/approve", token, {}), "approve source")
        log("source approved")
        # Approval publishes the tables asynchronously: an induction started at once fails
        # with "No tables found in datasources".
        time.sleep(30)
    elif status not in ("APPROVED", "COMPLETED"):
        sys.exit(f"scan ended in {status}: {json.dumps(cur, default=str)[:800]}")
    _, tables = call("GET", f"/namespaces/{ns_id}/sources/{src_id}/tables", token)
    log(f"tables discovered: {len(tables.get('tables') or tables.get('items') or [])}")
    return src_id


def step_docs(token: str, ns_id: str, timeout: int) -> str:
    manifest = json.load(open(os.path.join(DATA, "manifest.json"), encoding="utf-8"))
    src = find_source(token, ns_id, DOC_SOURCE)
    if src is None:
        files = manifest["files"]
        out = must(*call("POST", f"/namespaces/{ns_id}/sources/upload-urls", token, {
            "files": [{"filename": flat_name(f["path"]), "contentType": "text/markdown"} for f in files]}), "upload urls")
        urls = {u["filename"]: u["uploadUrl"] for u in out["uploadUrls"]}
        for f in files:
            with open(os.path.join(DATA, f["path"]), "rb") as fh:
                put(urls[flat_name(f["path"])], fh.read(), "text/markdown")
        log(f"uploaded {len(files)} documents")
        body = must(*call("POST", f"/namespaces/{ns_id}/sources", token, {
            "sourceType": "DOCUMENTS", "documentSource": {"name": DOC_SOURCE, "uploadId": out["uploadId"]}}), "create source")
        src = body.get("source") or body
        log(f"source {DOC_SOURCE} created; ingestion queued")
    cur = follow(token, ns_id, src["sourceId"], lambda s: not running(s), timeout)
    if cur.get("status") != "COMPLETED":
        sys.exit(f"ingestion ended in {cur.get('status')}: {json.dumps(cur, default=str)[:800]}")
    return src["sourceId"]


def proposals(token: str, ns_id: str) -> list[dict]:
    _, body = call("GET", f"/namespaces/{ns_id}/proposals", token)
    return body.get("proposals") or body.get("items") or (body if isinstance(body, list) else [])


def step_ontology(token: str, ns_id: str, src_id: str, timeout: int) -> None:
    _, versions = call("GET", f"/namespaces/{ns_id}/versions", token)
    if (versions.get("versions") or versions.get("items")) and not proposals(token, ns_id):
        log("ontology already deployed")
        return
    _, jobs = call("GET", f"/namespaces/{ns_id}/induce/jobs", token)
    if not any(j.get("status") in ("running", "pending", "completed", "ingested") for j in jobs.get("jobs", [])):
        must(*call("POST", f"/namespaces/{ns_id}/induce", token, {
            "datasource_ids": [src_id],
            # Grounding searches ONLY the ontologies named here (an empty pool grounds
            # nothing): the curated key for Contracts, the registry ids of the uploads.
            "groundingOntologyIds": ["fibo-contracts"] + [m[0] for m in load_fibo.MODULES],
            "ontology_uri_prefix": f"http://coa.amazon.com/namespace/{ns_id}/ontology/induced#"}), "induce")
        log("induction started")
    deadline, last = time.time() + timeout, None
    while time.time() < deadline:
        _, jobs = call("GET", f"/namespaces/{ns_id}/induce/jobs", token)
        status = [j.get("status") for j in jobs.get("jobs", [])]
        if status != last:
            log(f"induction jobs: {status}")
            last = status
        if any(s in ("completed", "ingested") for s in status):
            break
        if status and all(s == "failed" for s in status):
            sys.exit(f"induction failed: {json.dumps(jobs)[:800]}")
        time.sleep(15)
    pending = [p for p in proposals(token, ns_id) if str(p.get("status", "")).lower() in ("pending", "pending_review", "open", "")]
    if not pending:
        log("no pending proposal")
        return
    pid = pending[0].get("proposal_id") or pending[0].get("proposalId") or pending[0].get("id")
    body = must(*call("POST", f"/namespaces/{ns_id}/proposals/{pid}/accept", token, {"deploy": True}), "accept proposal")
    log(f"proposal {pid} accepted and deployed: {json.dumps(body, default=str)[:300]}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", nargs="*", choices=["source", "fibo", "docs", "ontology"], help="run only these steps")
    parser.add_argument("--timeout", type=int, default=4 * 3600, help="seconds to wait for each step")
    args = parser.parse_args()
    steps = set(args.only or ["source", "fibo", "docs", "ontology"])

    token = boto3.client("cognito-idp").initiate_auth(
        ClientId=PLAN["cognito"]["webClientId"], AuthFlow="USER_PASSWORD_AUTH",
        AuthParameters={"USERNAME": os.environ["COA_ADMIN_EMAIL"], "PASSWORD": os.environ["COA_ADMIN_PASSWORD"]},
    )["AuthenticationResult"]["IdToken"]

    _, body = call("GET", "/namespaces", token)
    ns = next((n for n in body.get("namespaces") or body.get("items") or []
               if n.get("name") == NAMESPACE and n.get("status") == "ACTIVE"), None)
    if ns is None:
        body = must(*call("POST", "/namespaces", token, {
            "name": NAMESPACE, "displayName": "IFRS 9 credit risk (synthetic)",
            "description": "Aldervale Bank, a fictional lender: loans, stages, ECL and the documents that explain them",
            "owner": os.environ["COA_ADMIN_EMAIL"]}), "create namespace")
        ns = body.get("namespace") or body
        log(f"namespace {NAMESPACE} created")
    ns_id = ns["namespaceId"]
    log(f"namespace {NAMESPACE}: {ns_id}")

    src_id = step_source(token, ns_id, args.timeout) if "source" in steps or "ontology" in steps else None
    if "fibo" in steps and load_fibo.load(token, ns_id):
        sys.exit("loading FIBO failed")
    if "ontology" in steps:
        step_ontology(token, ns_id, src_id, args.timeout)
    if "docs" in steps:
        step_docs(token, ns_id, args.timeout)
    print(f"namespaceId={ns_id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
