"""Registers the EnterpriseRAG-Bench subset (scripts/fetch_enterprise_rag.py) as a COA document source.

Runs inside the compose network with the coa-api image (see README, "Documents: EnterpriseRAG-Bench"):
  * logs in as COA_ADMIN_EMAIL (Cognito in Floci);
  * creates the namespace "enterprise-rag" if it does not exist;
  * asks the API for pre-signed upload URLs (POST /sources/upload-urls, 100 files per
    call, as the web does) and uploads every Markdown file of the subset;
  * creates the document source "EnterpriseRAG-Bench" with that uploadId, which queues
    ingestion (preprocessing, then the knowledge-graph build), and follows it to the end.
    --rescan re-ingests an existing source.
  * --namespace/--source register another set (e.g. the 500-question one) apart from the
    84-document subset. An upload session holds at most 100 files, so a larger set becomes
    sources <source>, <source>-002, ... ingested one after another (--parallel N: N at a
    time); re-running skips those already COMPLETED and follows the ones in progress.

The upload URLs name Floci under its host name (<bucket>.localhost:4566). Inside the
network the file goes to floci:4566 with that Host header, which is what Floci routes on.

Never prints passwords or tokens.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import boto3

API = os.environ.get("COA_API_URL", "http://coa-api:8080/prod").rstrip("/")
PLAN = json.load(open(os.environ.get("COA_PLAN", "/runtime/plan.json"), encoding="utf-8"))
DATA = os.environ.get("ERAG_DIR", "/data")
FLOCI = os.environ.get("FLOCI_HOST", "floci:4566")


# Anything but COMPLETED, SCAN_STOPPED or a *FAILED* status is still running
# (SCANNING, SCANNING_ENTITY_EXTRACTION, SCANNING_KG_BUILD, ...).
def running(status: str | None) -> bool:
    return bool(status) and status not in ("COMPLETED", "SCAN_STOPPED") and "FAILED" not in status


BATCH = 100


def call(method: str, path: str, token: str, body: dict | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(API + path, data=json.dumps(body).encode() if body is not None else None, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            raw = resp.read().decode()
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as err:
        raw = err.read().decode()
        try:
            return err.code, json.loads(raw)
        except ValueError:
            return err.code, {"raw": raw[:500]}


def must(status: int, body: dict, what: str, ok: tuple[int, ...] = (200, 201, 202)) -> dict:
    if status not in ok:
        sys.exit(f"{what} failed: HTTP {status} {json.dumps(body)[:500]}")
    return body


def put(url: str, data: bytes, content_type: str) -> None:
    """PUT to a pre-signed URL; a localhost:4566 URL goes to Floci with its own Host header."""
    parts = urllib.parse.urlsplit(url)
    host = parts.netloc
    target = url
    if parts.hostname and (parts.hostname == "localhost" or parts.hostname.endswith(".localhost")):
        target = urllib.parse.urlunsplit((parts.scheme, FLOCI, parts.path, parts.query, ""))
    req = urllib.request.Request(target, data=data, method="PUT")
    req.add_header("Host", host)
    req.add_header("Content-Type", content_type)
    with urllib.request.urlopen(req, timeout=60) as resp:
        if resp.status not in (200, 204):
            raise RuntimeError(f"upload failed: HTTP {resp.status}")


def login() -> str:
    return boto3.client("cognito-idp").initiate_auth(
        ClientId=PLAN["cognito"]["webClientId"],
        AuthFlow="USER_PASSWORD_AUTH",
        AuthParameters={"USERNAME": os.environ["COA_ADMIN_EMAIL"], "PASSWORD": os.environ["COA_ADMIN_PASSWORD"]},
    )["AuthenticationResult"]["IdToken"]


def flat_name(path: str) -> str:
    # docs/<source_type>/<doc_id>.md -> <source_type>__<doc_id>.md (upload names cannot hold '/')
    parts = path.split("/")
    return "__".join(parts[1:]) if len(parts) > 2 else parts[-1]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--timeout", type=int, default=4 * 3600, help="seconds to wait for ingestion")
    parser.add_argument("--rescan", action="store_true", help="re-ingest the source if it already exists")
    parser.add_argument("--limit", type=int, default=0, help="upload only the first N documents (0 = all)")
    parser.add_argument("--namespace", default="enterprise-rag", help="namespace name (default enterprise-rag)")
    parser.add_argument("--source", default="EnterpriseRAG-Bench", help="document source name")
    parser.add_argument("--parallel", type=int, default=1, help="sources ingesting at once (default 1)")
    args = parser.parse_args()
    NAMESPACE, SOURCE = args.namespace, args.source

    manifest = json.load(open(os.path.join(DATA, "manifest.json"), encoding="utf-8"))
    files = manifest["files"][: args.limit or None]

    token = login()

    _, body = call("GET", "/namespaces", token)
    ns = next((n for n in body.get("namespaces") or [] if n.get("name") == NAMESPACE and n.get("status") == "ACTIVE"), None)
    if ns is None:
        body = must(*call("POST", "/namespaces", token, {
            "name": NAMESPACE, "displayName": f"EnterpriseRAG-Bench ({NAMESPACE})",
            "description": "Synthetic enterprise documents from EnterpriseRAG-Bench (Onyx), MIT license",
            "owner": os.environ["COA_ADMIN_EMAIL"],
        }), "create namespace")
        ns = body.get("namespace") or body
        print(f"namespace {NAMESPACE} created")
    ns_id = ns["namespaceId"]
    print(f"namespace {NAMESPACE}: {ns_id}")

    # One upload session holds at most BATCH files (the API mints a new uploadId per call), so
    # a larger set becomes several sources <source>, <source>-002, -003, ... in the same
    # namespace, ingested one after another; Serve searches the whole namespace. The first part
    # keeps the bare name so a --limit run's sources are reused by the full run.
    parts = [files[i:i + BATCH] for i in range(0, len(files), BATCH)]
    names = [SOURCE if k == 0 else f"{SOURCE}-{k + 1:03d}" for k in range(len(parts))]
    deadline = time.time() + args.timeout
    failed = []
    # --parallel N keeps N sources ingesting at once: the knowledge-graph build of one
    # (OpenSearch/Neptune writes, embeddings) overlaps the LLM extraction of another, so a
    # single local model that serves one request at a time stays busy.
    queue = list(zip(names, parts))
    lock = threading.Lock()

    def worker() -> None:
        while True:
            with lock:
                if not queue or time.time() > deadline:
                    return
                name, part = queue.pop(0)
            state = ingest(login(), ns_id, name, part, args.rescan, deadline)  # fresh token per source
            if state != "COMPLETED":
                with lock:
                    failed.append((name, state))

    threads = [threading.Thread(target=worker) for _ in range(max(1, args.parallel))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if time.time() > deadline:
        print("timeout: ingestion goes on in COA; run again to follow it and register the rest")
    print(f"namespaceId={ns_id} sources={len(names)} failed={failed}")
    return 0 if not failed and time.time() <= deadline else 1


def ingest(token: str, ns_id: str, name: str, part: list[dict], rescan: bool, deadline: float) -> str | None:
    _, body = call("GET", f"/namespaces/{ns_id}/sources", token)
    src = next((s for s in body.get("items") or body.get("sources") or [] if s.get("name") == name), None)
    if src is not None and src.get("status") == "COMPLETED" and not rescan:
        print(f"source {name}: COMPLETED, skipped", flush=True)
        return "COMPLETED"
    if src is None:
        out = must(*call("POST", f"/namespaces/{ns_id}/sources/upload-urls", token, {
            "files": [{"filename": flat_name(f["path"]), "contentType": "text/markdown"} for f in part]}), "upload urls")
        urls = {u["filename"]: u["uploadUrl"] for u in out["uploadUrls"]}
        for f in part:
            with open(os.path.join(DATA, f["path"]), "rb") as fh:
                put(urls[flat_name(f["path"])], fh.read(), "text/markdown")
        body = must(*call("POST", f"/namespaces/{ns_id}/sources", token, {
            "sourceType": "DOCUMENTS", "documentSource": {"name": name, "uploadId": out["uploadId"]},
        }), "create source")
        src = body.get("source") or body
        print(f"source {name}: {len(part)} documents uploaded, ingestion queued", flush=True)
    elif rescan:
        must(*call("POST", f"/namespaces/{ns_id}/sources/{src['sourceId']}/rescan", token, {}), "rescan")
        print(f"source {name}: re-ingestion queued", flush=True)
    src_id, last, current = src["sourceId"], None, {}
    while time.time() < deadline:
        try:
            code, body = call("GET", f"/namespaces/{ns_id}/sources/{src_id}", token)
        except OSError as err:  # API restarting, timeout...: keep following the source
            print(f"{time.strftime('%H:%M:%S')} source {name}: poll error {err}", flush=True)
            time.sleep(30)
            continue
        if code in (401, 403):  # a source can outlast the token's hour (the authorizer answers 403)
            token = login()
            time.sleep(2)
            continue
        current = body.get("source") or body
        status = current.get("status")
        if code != 200 or not status:  # never take an error/empty answer as "finished"
            print(f"{time.strftime('%H:%M:%S')} source {name}: HTTP {code} without status, retrying", flush=True)
            time.sleep(30)
            continue
        if status != last:
            print(f"{time.strftime('%H:%M:%S')} source {name}: {status}", flush=True)
            last = status
        if not running(status):
            break
        time.sleep(10)
    if last != "COMPLETED":
        detail = {k: current.get(k) for k in ("status", "statusMessage", "errorMessage", "documentCount")
                  if current.get(k) is not None}
        print(f"source {name}:", json.dumps(detail, default=str)[:1000], flush=True)
    return last


if __name__ == "__main__":
    sys.exit(main())
