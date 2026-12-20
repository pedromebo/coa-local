"""Registers a small set of governed metrics on the Pagila namespace (phase 6).

Runs inside the compose network with the coa-api image (see README, "Metrics and rules"):
  docker run ... --entrypoint python coa-local-coa-api /scripts/register_metrics.py

Logs in as COA_ADMIN_EMAIL, finds the namespace "pagila" and its source "Pagila", validates
each metric (POST /metrics/validate: SQL shape, tables, columns, ontology links) and
creates it, or replaces it (PUT) when it already exists, so running it again is safe.

Serve's tier 1 picks a metric when the question contains its name or one of its
synonyms (aiContext.synonyms); the synonyms below are the phrasings it should catch.
Every word left over after the match must be question scaffolding ("how much", "total",
"in"...: coa_serve/tier1/stopwords/en.py) or tier 1 hands the question to tier 2
("residual_qualifier_bypass"). So a synonym spans the whole phrase people use ("rentals
have not been returned yet"), and no phrase may match two metrics (that bypasses too).
Never prints passwords or tokens.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

import boto3

API = os.environ.get("COA_API_URL", "http://coa-api:8080/prod").rstrip("/")
PLAN = json.load(open(os.environ.get("COA_PLAN", "/runtime/plan.json"), encoding="utf-8"))
NAMESPACE, SOURCE = "pagila", "Pagila"

# name, description, SQL, source table, ontology class, unit, return type, synonyms
METRICS = [
    ("total_revenue", "Total amount of all customer payments.",
     "SELECT SUM(amount) AS total_revenue FROM public.payment", "public.payment", "Payment", "USD", "decimal",
     ["revenue", "total payments", "total sales", "money paid", "customers paid"]),
    ("revenue_by_store", "Total payment amount per store, attributed through the staff member who took the payment.",
     "SELECT s.store_id, SUM(p.amount) AS revenue FROM public.payment p JOIN public.staff s ON s.staff_id = p.staff_id "
     "GROUP BY s.store_id ORDER BY s.store_id", "public.payment", "Payment", "USD", "decimal",
     ["revenue per store", "sales by store", "store revenue", "payments per store"]),
    ("average_payment", "Average amount of a customer payment.",
     "SELECT AVG(amount) AS average_payment FROM public.payment", "public.payment", "Payment", "USD", "decimal",
     ["average payment amount", "mean payment", "typical payment"]),
    ("rental_count", "Number of rentals ever made.",
     "SELECT COUNT(*) AS rental_count FROM public.rental", "public.rental", "Rental", None, "integer",
     ["number of rentals", "total rentals", "rentals made"]),
    ("open_rentals", "Rentals whose film has not been returned yet (no return date).",
     "SELECT COUNT(*) AS open_rentals FROM public.rental WHERE return_date IS NULL", "public.rental", "Rental", None,
     "integer", ["unreturned rentals", "outstanding rentals", "rentals not returned",
                     "rentals have not been returned", "rentals have not been returned yet"]),
    ("active_customers", "Customers marked active.",
     "SELECT COUNT(*) AS active_customers FROM public.customer WHERE activebool", "public.customer", "Customer", None,
     "integer", ["active customer count", "number of active customers"]),
]


def token() -> str:
    return boto3.client("cognito-idp").initiate_auth(
        ClientId=PLAN["cognito"]["webClientId"], AuthFlow="USER_PASSWORD_AUTH",
        AuthParameters={"USERNAME": os.environ["COA_ADMIN_EMAIL"], "PASSWORD": os.environ["COA_ADMIN_PASSWORD"]},
    )["AuthenticationResult"]["IdToken"]


def call(method: str, path: str, tok: str, body: object | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(f"{API}{path}", json.dumps(body).encode() if body is not None else None, method=method,
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok}"})
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            raw = resp.read().decode()
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as err:
        raw = err.read().decode()
        try:
            return err.code, json.loads(raw)
        except ValueError:
            return err.code, {"raw": raw[:500]}


def register(namespace: str, source: str, metrics: list[tuple]) -> int:
    """Validates and creates (or replaces) each metric of `metrics` on `namespace`; used by
    register_ifrs9_extras.py too."""
    tok = token()
    status, body = call("GET", "/namespaces", tok)
    ns = next((n["namespaceId"] for n in body.get("namespaces", []) if n["name"] == namespace and n.get("status") == "ACTIVE"), None)
    if not ns:
        sys.exit(f"namespace {namespace!r} not found ({status}); register its source first")
    status, body = call("GET", f"/namespaces/{ns}/sources", tok)
    src = next((s["sourceId"] for s in body.get("items", []) if s.get("name") == source), None)
    if not src:
        sys.exit(f"source {source!r} not found in {namespace} ({status})")
    status, body = call("GET", f"/namespaces/{ns}/metrics", tok)
    existing = {m["name"] for m in body.get("metrics", [])}
    prefix = f"http://coa.amazon.com/namespace/{ns}/ontology/induced#"

    failed = 0
    for name, description, sql, table, concept, unit, rtype, synonyms, *rest in metrics:
        extra = rest[0] if rest else {}  # optional aiContext extras: instructions, examples
        definition = {
            "description": description,
            "expression": {"dialects": [{"dialect": "POSTGRESQL", "expression": sql}]},
            "dataSourceId": src, "sourceTable": table, "returnType": rtype,
            "ontologyConcepts": [prefix + concept],
            "aiContext": {"synonyms": synonyms, **extra},
            **({"unit": unit} if unit else {}),
        }
        status, body = call("POST", f"/namespaces/{ns}/metrics/validate", tok, {"name": name, **definition})
        findings = body.get("warnings", [])
        if status != 200 or any(f.get("severity") == "ERROR" for f in findings):
            print(f"{name}: validation failed: {status} {json.dumps(body)[:400]}")
            failed += 1
            continue
        if name in existing:
            status, body = call("PUT", f"/namespaces/{ns}/metrics/{name}", tok, definition)
            verb = "updated"
        else:
            status, body = call("POST", f"/namespaces/{ns}/metrics", tok, {"name": name, **definition})
            verb = "created"
        if status not in (200, 201):
            print(f"{name}: {verb[:-1]} failed: {status} {json.dumps(body)[:400]}")
            failed += 1
            continue
        notes = "; ".join(f"{f.get('severity')}: {f.get('message')}" for f in findings + body.get("warnings", []))
        print(f"{name}: {verb}{'  (' + notes + ')' if notes else ''}")
    print(f"namespaceId={ns} sourceId={src}")
    return 1 if failed else 0


def main() -> int:
    return register(NAMESPACE, SOURCE, METRICS)


if __name__ == "__main__":
    sys.exit(main())
