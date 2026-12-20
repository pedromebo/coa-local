"""End-to-end check of phase 7: the synthetic IFRS 9 dataset (tables + documents) on the local stack.

Runs inside the compose network like the other e2e scripts, with data/ifrs9 on /data:
  docker run ... -v "${PWD}\\local\\data\\ifrs9:/data:ro" --entrypoint python coa-local-coa-api /scripts/e2e_ifrs9.py

Needs scripts/register_ifrs9.py (namespace, JDBC source, documents, deployed ontology) and
scripts/register_ifrs9_extras.py (metrics and rules) to have run. Changes nothing.

Reads data/ifrs9/questions.jsonl, written by generate_ifrs9.py, and answers every question
through Serve (coa-api's AgentCore front):

  metric      tier 1 must answer with a governed metric, value equal to Postgres
  structured  the number Postgres gives must appear in the answer (tier 2, SQL by the LLM)
  document    a document named in the question must be cited, and the answer must hold the
              key terms (tier 3)
  mixed       both: the Postgres figure where there is SQL, and the document terms
  rule        Serve's shacl_validate step must report violations (the LGD > 100% rows)

LLM answers are scored, not compared word for word: the report prints each answer, and the
checks pass on a share of the questions (see THRESHOLDS). Also checks the ontology classes
and their grounding on FIBO (skos:exactMatch, rdfs:subClassOf).

Reads COA_ADMIN_* and PAGILA_READER_PASSWORD from the environment; never prints them.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

import boto3
import pg8000.native

API = os.environ.get("COA_API_URL", "http://coa-api:8080/prod").rstrip("/")
COA_API = "http://coa-api:8080"
DATA = os.environ.get("IFRS9_DIR", "/data")
PLAN = json.load(open(os.environ.get("COA_PLAN", "/runtime/plan.json"), encoding="utf-8"))
SERVE_ARN = PLAN["agentRuntimes"]["coa_dev_context_manager"]["arn"]
ARTIFACTS = "coa-dev-ontology-artifacts-000000000000"
CA = ssl.create_default_context(cafile="/certs/ca.pem")
EXPECTED_CLASSES = {"Counterparty", "CreditFacility", "Collateral", "ExposureSnapshot", "StageTransfer"}
FIBO = "https://spec.edmcouncil.org/fibo/ontology/"
# classes the induction must ground on FIBO (skos:exactMatch + rdfs:subClassOf), see load_fibo.py
FIBO_EXACT = {"Counterparty": "FND/Agreements/Contracts/Counterparty", "CreditFacility": "FBC/DebtAndEquities/Debt/CreditFacility",
              "Collateral": "FBC/DebtAndEquities/Debt/Collateral", "RatingHistory": "FBC/DebtAndEquities/CreditRatings/CreditRating"}
# share of the questions of each kind that must pass (LLM tiers are not deterministic)
THRESHOLDS = {"metric": 1.0, "structured": 0.5, "document": 0.6, "mixed": 0.5, "rule": 1.0}
results: list[tuple[str, bool]] = []


def http(method: str, url: str, body: object | None = None, headers: dict | None = None,
         timeout: int = 900) -> tuple[int, str]:
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None, method=method)
    req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as err:
        return err.code, err.read().decode()
    except OSError as err:
        return 0, str(err)


def jbody(raw: str) -> dict:
    try:
        out = json.loads(raw)
        return out if isinstance(out, dict) else {"items": out}
    except ValueError:
        return {"raw": raw[:500]}


def check(name: str, ok: bool, detail: object = "") -> bool:
    results.append((name, ok))
    print(f"{'OK  ' if ok else 'FAIL'} {name}  {'' if ok else str(detail)[:400]}", flush=True)
    return ok


def pg(sql: str) -> list[list]:
    conn = pg8000.native.Connection(user="coa_reader", password=os.environ["PAGILA_READER_PASSWORD"],
                                    host="sample-db", database="ifrs9", ssl_context=CA)
    try:
        return conn.run(sql)
    finally:
        conn.close()


def serve(question: str, ns: str, auth: dict) -> dict:
    url = f"{COA_API}/runtimes/{urllib.parse.quote(SERVE_ARN, safe='')}/invocations?qualifier=DEFAULT"
    status, raw = http("POST", url, {"query": question, "namespace": ns}, auth)
    if status != 200:
        return {"error": f"{status} {raw[:300]}"}
    events = [json.loads(line[5:]) for line in raw.splitlines() if line.startswith("data:")] or [jbody(raw)]
    for ev in events:
        if ev.get("type") == "done":
            return ev["payload"].get("result", ev["payload"])
    return events[0].get("result", events[0])


def step(result: dict, name: str) -> dict:
    return next((s for s in result.get("trace", []) if s.get("step") == name), {})


def numbers(obj: object) -> list[float]:
    """Every number in the answer text and the result rows (1,234.56 and 1234.56 alike)."""
    text = json.dumps(obj)
    return [float(n.replace(",", "")) for n in re.findall(r"-?\d[\d,]*\.?\d*", text) if n.replace(",", "").strip("-.")]


def has_number(result: dict, expected: float) -> bool:
    tol = max(abs(expected) * 0.005, 0.01)
    found = numbers({"a": result.get("synthesizedAnswer"), "r": result.get("resultRows")})
    # a ratio may be printed as a percentage
    return any(abs(v - expected) <= tol or abs(v - expected * 100) <= tol * 100 for v in found)


def cited_docs(result: dict) -> set[str]:
    """Document file names (flattened as uploaded: committee__rc-2026-q3-minutes.md) cited in a reply."""
    return {m.replace("__", "/") for m in re.findall(r"[a-z]+__[a-z0-9\-]+\.md", json.dumps(result))}


def has_terms(result: dict, terms: list[str]) -> bool:
    answer = (result.get("synthesizedAnswer") or "").lower()
    return all(t.lower() in answer for t in terms)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--kinds", nargs="*", choices=sorted(THRESHOLDS), help="ask only these kinds of question")
    args = parser.parse_args()
    token = boto3.client("cognito-idp").initiate_auth(
        ClientId=PLAN["cognito"]["webClientId"], AuthFlow="USER_PASSWORD_AUTH",
        AuthParameters={"USERNAME": os.environ["COA_ADMIN_EMAIL"], "PASSWORD": os.environ["COA_ADMIN_PASSWORD"]},
    )["AuthenticationResult"]["IdToken"]
    auth = {"Authorization": f"Bearer {token}", "Accept": "text/event-stream, application/json"}
    manifest = json.load(open(os.path.join(DATA, "manifest.json"), encoding="utf-8"))
    questions = [json.loads(line) for line in open(os.path.join(DATA, "questions.jsonl"), encoding="utf-8")]
    questions = [q for q in questions if not args.kinds or q["kind"] in args.kinds]

    _, raw = http("GET", f"{API}/namespaces", headers=auth)
    ns = next((n["namespaceId"] for n in jbody(raw).get("namespaces", []) if n["name"] == "ifrs9" and n.get("status") == "ACTIVE"), "")
    if not check("namespace ifrs9 exists", bool(ns), raw[:200]):
        return summary()
    base = f"{API}/namespaces/{ns}"

    # -- Data and sources ---------------------------------------------------------------------------
    counts = {t: pg(f"SELECT COUNT(*) FROM {t}")[0][0] for t in manifest["counts"]}
    check("Postgres ifrs9: row counts equal the generator's manifest", counts == manifest["counts"], counts)
    _, raw = http("GET", f"{base}/sources", headers=auth)
    sources = {s.get("name"): s for s in jbody(raw).get("items", [])}
    db, docs = sources.get("IFRS9 credit risk", {}), sources.get("IFRS9 documents", {})
    check("JDBC source approved", db.get("status") in ("APPROVED", "COMPLETED"), db.get("status"))
    check("document source ingested", docs.get("status") == "COMPLETED", docs.get("status"))
    _, raw = http("GET", f"{base}/sources/{db.get('sourceId')}/tables", headers=auth)
    tables = jbody(raw).get("tables") or jbody(raw).get("items") or []
    check(f"scan found the {len(manifest['counts'])} tables", len(tables) >= len(manifest["counts"]), len(tables))

    # -- Ontology -----------------------------------------------------------------------------------
    try:
        ttl = boto3.client("s3").get_object(Bucket=ARTIFACTS, Key=f"ontologies/{ns}/latest/ontology.ttl")["Body"].read().decode()
    except Exception as err:  # noqa: BLE001
        ttl = f"error {err}"
    # the artifact is N-Triples
    classes = set(re.findall(r"induced#(\w+)> <http://www.w3.org/1999/02/22-rdf-syntax-ns#type> <http://www.w3.org/2002/07/owl#Class>", ttl))
    check(f"deployed ontology has the core classes {sorted(EXPECTED_CLASSES)}", EXPECTED_CLASSES <= classes, sorted(classes))
    exact = dict(re.findall(r"induced#(\w+)> <http://www.w3.org/2004/02/skos/core#exactMatch> <(https://spec\.edmcouncil\.org/[^>]+)>", ttl))
    sub = set(re.findall(r"induced#(\w+)> <http://www.w3.org/2000/01/rdf-schema#subClassOf> <https://spec\.edmcouncil\.org/", ttl))
    check(f"induction grounded on FIBO: {FIBO_EXACT}", all(exact.get(c) == FIBO + iri for c, iri in FIBO_EXACT.items())
          and set(FIBO_EXACT) <= sub, exact)

    # -- Questions ----------------------------------------------------------------------------------
    passed: dict[str, list[bool]] = {}
    for q in questions:
        res = serve(q["question"], ns, auth)
        expected = float(pg(q["sql"])[0][0]) if q.get("sql") else None
        if q["kind"] == "metric":
            # Tier 1, or the agentic (tier 3) plan the router picks when documents are relevant
            # too ("coverage" is in the minutes): it reads the governed metric itself
            # (trace step prefetch_metric) next to the documents.
            governed = res.get("tier") == 1 or "governed metric" in json.dumps(step(res, "prefetch_metric"))
            ok = governed and expected is not None and has_number(res, expected)
        elif q["kind"] == "structured":
            ok = has_number(res, expected)
        elif q["kind"] == "document":
            ok = bool(cited_docs(res) & set(q["docs"])) and has_terms(res, q["terms"])
        elif q["kind"] == "mixed":
            ok = has_terms(res, q["terms"]) and (expected is None or has_number(res, expected))
        else:  # rule
            detail = step(res, "shacl_validate").get("detail") or {}
            ok = detail.get("violationCount", 0) > 0
        passed.setdefault(q["kind"], []).append(ok)
        answer = (res.get("synthesizedAnswer") or res.get("error") or "").replace("\n", " ")
        print(f"     {'ok  ' if ok else 'MISS'} {q['id']} tier {res.get('tier')}: {q['question']}\n"
              f"          expected {expected if expected is not None else q.get('terms') or q.get('violations')}"
              f" | cited {sorted(cited_docs(res))}\n          answer: {answer[:400]}", flush=True)
    for kind, oks in passed.items():
        share = sum(oks) / len(oks)
        check(f"{kind} questions: {sum(oks)}/{len(oks)} (need {THRESHOLDS[kind]:.0%})", share >= THRESHOLDS[kind], f"{share:.0%}")
    return summary()


def summary() -> int:
    failed = [n for n, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
