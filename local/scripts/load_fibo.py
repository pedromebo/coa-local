"""Loads FIBO modules into the ifrs9 namespace so ontology induction can ground on them.

Runs inside the compose network with the coa-api image, like register_ifrs9.py:
  docker run ... --entrypoint python coa-local-coa-api /scripts/load_fibo.py

COA grounds induced classes on the ontologies loaded in a namespace: a table whose concept
matches a loaded class becomes rdfs:subClassOf it, with skos:exactMatch/closeMatch and a
matchConfidence (ontology-engine, inducer/strategies/table_to_ontology.py). Two ways in:

  * the curated catalog (GET /ontology/foundational): of FIBO it has Agreements, Contracts,
    Clients & Accounts and Financial Products; Contracts holds Counterparty, so it is loaded
    with POST /ontology/foundational/fibo-contracts/load;
  * any other module is uploaded: POST /ontologies/upload-url, PUT the file, then
    POST /ontologies/{id}/ingest-from-s3 (parse, graph, embeddings), followed through
    GET /ontologies/{id}/ingest-status/{job}. Here: Debt (CreditFacility, Collateral,
    Borrower, Lender), CreditRatings, Guaranty and Loans, downloaded from the FIBO site
    (master/latest, MIT license) into /fibo (data/fibo, git-ignored) with their SHA-256.

Load them BEFORE the first induction of the namespace: the engine skips an induction whose
tables are the same as an accepted proposal's (structural fingerprint), so loading FIBO
afterwards never grounds anything. register_ifrs9.py calls load() in that order.

Each FIBO module imports others; only these files are loaded, so a parent class of another
module shows up as an IRI without its definition. Never prints passwords or tokens.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(__file__))
from register_documents import put  # noqa: E402
from register_metrics import call, token  # noqa: E402

NAMESPACE = "ifrs9"
OUT = os.environ.get("FIBO_DIR", "/fibo")
FIBO = "https://spec.edmcouncil.org/fibo/ontology"
# The registry id goes in URL paths (/ontologies/{id}/...), where an encoded '/' is decoded
# and no route matches ("Missing Authentication Token"), so uploads get a urn: id; the
# classes keep their FIBO IRIs, which come from the file.
MODULES = [  # (registry id, file under master/latest, title)
    ("urn:fibo:FBC:DebtAndEquities:Debt", "FBC/DebtAndEquities/Debt.ttl", "FIBO Debt"),
    ("urn:fibo:FBC:DebtAndEquities:CreditRatings", "FBC/DebtAndEquities/CreditRatings.ttl", "FIBO Credit Ratings"),
    ("urn:fibo:FBC:DebtAndEquities:Guaranty", "FBC/DebtAndEquities/Guaranty.ttl", "FIBO Guaranty"),
    ("urn:fibo:LOAN:LoansGeneral:Loans", "LOAN/LoansGeneral/Loans.ttl", "FIBO Loans"),
]


def log(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


def wait(tok: str, ns: str, ontology_id: str, job_id: str, timeout: int = 1800) -> str:
    path = f"/namespaces/{ns}/ontologies/{urllib.parse.quote(ontology_id, safe='')}/ingest-status/{job_id}"
    deadline, last = time.time() + timeout, None
    while time.time() < deadline:
        _, body = call("GET", path, tok)
        status = (body.get("result") or body).get("status") or body.get("state")
        if status != last:
            log(f"  {ontology_id}: {status}")
            last = status
        if str(status).upper() in ("COMPLETED", "FAILED"):
            return str(status).upper()
        time.sleep(5)
    return "TIMEOUT"


def load(tok: str, ns: str) -> int:
    """Loads the modules into namespace id `ns`; returns the number of failures."""
    _, body = call("GET", f"/namespaces/{ns}/ontologies", tok)
    loaded = {o["ontologyId"]: o for o in body.get("ontologies", [])}
    failed = 0

    contracts = f"{FIBO}/FND/Agreements/Contracts/"
    if loaded.get(contracts, {}).get("embeddingCount"):
        log("fibo-contracts already loaded")
    else:
        status, body = call("POST", f"/namespaces/{ns}/ontology/foundational/fibo-contracts/load", tok, {})
        log(f"fibo-contracts load: HTTP {status}")
        for _ in range(120):  # followed through the list: its id is an IRI with '/'
            time.sleep(5)
            _, body = call("GET", f"/namespaces/{ns}/ontologies", tok)
            if any(o["ontologyId"] == contracts and o.get("embeddingCount") for o in body.get("ontologies", [])):
                break
        else:
            failed += 1

    os.makedirs(OUT, exist_ok=True)
    manifest = {}
    for oid, path, title in MODULES:
        local = os.path.join(OUT, path.replace("/", "_"))
        if not os.path.exists(local):
            with urllib.request.urlopen(f"{FIBO}/master/latest/{path}", timeout=120) as resp:
                data = resp.read()
            with open(local, "wb") as fh:
                fh.write(data)
        data = open(local, "rb").read()
        manifest[path] = {"id": oid, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        if loaded.get(oid, {}).get("embeddingCount"):
            log(f"{title} already loaded")
            continue
        status, out = call("POST", f"/namespaces/{ns}/ontologies/upload-url", tok, {
            "filename": os.path.basename(local), "contentType": "text/turtle", "ontologyId": oid, "title": title})
        out = out.get("result") or out
        if status != 200:
            log(f"{title}: upload-url failed {status} {json.dumps(out)[:300]}")
            failed += 1
            continue
        put(out["uploadUrl"], data, "text/turtle")
        status, body = call("POST", f"/namespaces/{ns}/ontologies/{urllib.parse.quote(oid, safe='')}/ingest-from-s3", tok, {
            "s3Key": out["s3Key"], "format": "turtle", "title": title, "ontologyType": "foundational"})
        job = (body.get("result") or body).get("jobId")
        log(f"{title}: ingest HTTP {status}")
        failed += job is None or wait(tok, ns, oid, job) != "COMPLETED"
    with open(os.path.join(OUT, "manifest.json"), "w", encoding="utf-8", newline="\n") as fh:
        json.dump({"source": f"{FIBO}/master/latest", "license": "MIT", "modules": manifest}, fh, indent=1)

    _, body = call("GET", f"/namespaces/{ns}/ontologies", tok)
    for o in body.get("ontologies", []):
        log(f"{o.get('title')}: {o.get('classCount')} classes, {o.get('embeddingCount')} embeddings, {o.get('parseStatus')}")
    return failed


def main() -> int:
    tok = token()
    _, body = call("GET", "/namespaces", tok)
    ns = next((n["namespaceId"] for n in body.get("namespaces", [])
               if n["name"] == NAMESPACE and n.get("status") == "ACTIVE"), None)
    if not ns:
        sys.exit("namespace ifrs9 not found; run register_ifrs9.py first")
    return 1 if load(tok, ns) else 0


if __name__ == "__main__":
    sys.exit(main())
