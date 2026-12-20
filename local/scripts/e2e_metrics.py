"""End-to-end check of phase 6: governed metrics and business rules (SHACL) on the local stack.

Runs inside the compose network like the other e2e scripts (see README):
  docker run ... --entrypoint python coa-local-coa-api /scripts/e2e_metrics.py

Needs the Pagila namespace of phase 3 with the metrics of scripts/register_metrics.py and
the rules of scripts/register_rules.py published. Creates one temporary metric and deletes
it again; changes nothing else.

Checks: the metric API Lambda (list, get, validate, a create/get/delete round trip, the OSI
export); Serve's tier 1 answering metric questions, each value compared with Postgres, and
the residual-qualifier gate handing a question with unhandled words to tier 2; the MCP
metric tools (list_metrics, get_metric, validate_metric); the rules API (list, draft with
the LLM, the published SHACL artifact in S3); and Serve checking an answer against the
published shapes (shacl_validate step with violations for films whose rental rate is
above 4).

Serve caches the metric list for 5 minutes (SERVE_TIER1_LOOKUP_TTL_S) and the shapes for
about 2: right after register_metrics.py or register_rules.py, wait before running this.

Reads COA_ADMIN_* and PAGILA_READER_PASSWORD from the environment; never prints them.
"""

from __future__ import annotations

import asyncio
import json
import os
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

import boto3
import pg8000.native

API = os.environ.get("COA_API_URL", "http://coa-api:8080/prod").rstrip("/")
COA_API = "http://coa-api:8080"
PLAN = json.load(open(os.environ.get("COA_PLAN", "/runtime/plan.json"), encoding="utf-8"))
SERVE_ARN = PLAN["agentRuntimes"]["coa_dev_context_manager"]["arn"]
MCP_RUNTIME = PLAN["agentRuntimes"]["coa_dev_mcp_server"]
ARTIFACTS = "coa-dev-ontology-artifacts-000000000000"
CA = ssl.create_default_context(cafile="/certs/ca.pem")
METRICS = {"total_revenue", "revenue_by_store", "average_payment", "rental_count", "open_rentals", "active_customers"}
RULES = {"Payment amount is not negative", "Film rental rate at most 4"}
# question -> (metric tier 1 must pick, Postgres SQL whose first column is the expected value)
QUESTIONS = [
    ("What is the total revenue?", "total_revenue", "SELECT SUM(amount) FROM payment"),
    ("How much have customers paid in total?", "total_revenue", "SELECT SUM(amount) FROM payment"),
    ("What is the average payment amount?", "average_payment", "SELECT AVG(amount) FROM payment"),
    ("How many rentals have not been returned yet?", "open_rentals",
     "SELECT COUNT(*) FROM rental WHERE return_date IS NULL"),
    ("How many active customers do we have?", "active_customers", "SELECT COUNT(*) FROM customer WHERE activebool"),
]
results: list[tuple[str, bool]] = []


def http(method: str, url: str, body: object | None = None, headers: dict | None = None,
         timeout: int = 600) -> tuple[int, str]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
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


def id_token(client_id: str) -> str:
    return boto3.client("cognito-idp").initiate_auth(
        ClientId=client_id, AuthFlow="USER_PASSWORD_AUTH",
        AuthParameters={"USERNAME": os.environ["COA_ADMIN_EMAIL"], "PASSWORD": os.environ["COA_ADMIN_PASSWORD"]},
    )["AuthenticationResult"]["IdToken"]


def pg(sql: str) -> list[list]:
    conn = pg8000.native.Connection(user="coa_reader", password=os.environ["PAGILA_READER_PASSWORD"],
                                    host="sample-db", database="pagila", ssl_context=CA)
    try:
        return conn.run(sql)
    finally:
        conn.close()


def serve(question: str, ns: str, auth: dict) -> dict:
    """Serve's answer through coa-api's AgentCore front (tier 1 answers in well under a second)."""
    url = f"{COA_API}/runtimes/{urllib.parse.quote(SERVE_ARN, safe='')}/invocations?qualifier=DEFAULT"
    status, raw = http("POST", url, {"query": question, "namespace": ns}, auth)
    if status != 200:
        return {"error": f"{status} {raw[:300]}"}
    events = [json.loads(line[5:]) for line in raw.splitlines() if line.startswith("data:")] or [json.loads(raw)]
    for ev in events:
        if ev.get("type") == "done":
            return ev["payload"].get("result", ev["payload"])
    return events[0].get("result", events[0])


def step(result: dict, name: str) -> dict:
    return next((s for s in result.get("trace", []) if s.get("step") == name), {})


def values(result: dict) -> list[float]:
    out = []
    for row in result.get("resultRows") or []:
        for v in (row.values() if isinstance(row, dict) else row):
            try:
                out.append(float(v))
            except (TypeError, ValueError):
                pass
    return out


async def mcp_checks(ns: str, token: str, source: str) -> None:
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    def text(res) -> str:
        return " ".join(c.text for c in res.content if getattr(c, "text", None))

    url = f"{COA_API}/runtimes/{urllib.parse.quote(MCP_RUNTIME['arn'], safe='')}/invocations?qualifier=DEFAULT"
    async with streamablehttp_client(url, headers={"Authorization": f"Bearer {token}"}) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            names = {t.name for t in (await s.list_tools()).tools}
            check("MCP runtime: list_metrics, get_metric and validate_metric listed",
                  {"list_metrics", "get_metric", "validate_metric"} <= names, sorted(names))
            res = await s.call_tool("list_metrics", {"namespaceId": ns})
            got = {m.get("name") for m in jbody(text(res)).get("metrics", [])} if not res.isError else set()
            check("MCP list_metrics: the six Pagila metrics", METRICS <= got, text(res)[:300])
            res = await s.call_tool("get_metric", {"namespaceId": ns, "name": "total_revenue"})
            check("MCP get_metric: total_revenue with its SQL", not res.isError and "SUM(amount)" in text(res),
                  text(res)[:300])
            res = await s.call_tool("validate_metric", {
                "namespaceId": ns, "name": "film_count", "description": "Number of films.", "dataSourceId": source,
                "sourceTable": "public.film",
                "expression": {"dialects": [{"dialect": "POSTGRESQL", "expression": "SELECT COUNT(*) FROM public.film"}]}})
            body = jbody(text(res))
            check("MCP validate_metric: a valid definition, nothing saved",
                  not res.isError and not any(f.get("severity") == "ERROR" for f in body.get("warnings", [])),
                  text(res)[:300])


def main() -> int:
    token = id_token(PLAN["cognito"]["webClientId"])
    auth = {"Authorization": f"Bearer {token}", "Accept": "text/event-stream, application/json"}
    status, raw = http("GET", f"{API}/namespaces", headers=auth)
    ns = next((n["namespaceId"] for n in jbody(raw).get("namespaces", []) if n["name"] == "pagila"), "")
    if not check("namespace pagila exists", bool(ns), raw[:200]):
        return summary()
    status, raw = http("GET", f"{API}/namespaces/{ns}/sources", headers=auth)
    source = next((s["sourceId"] for s in jbody(raw).get("items", []) if s.get("name") == "Pagila"), "")
    base = f"{API}/namespaces/{ns}"

    # -- Metric API (Lambda coa-dev-metric-api) ---------------------------------------------------
    status, raw = http("GET", f"{base}/metrics", headers=auth)
    listed = {m["name"]: m for m in jbody(raw).get("metrics", [])}
    check("GET /metrics: the six metrics of register_metrics.py", METRICS <= set(listed), f"{status} {sorted(listed)}")
    status, raw = http("GET", f"{base}/metrics/open_rentals", headers=auth)
    body = jbody(raw)
    check("GET /metrics/open_rentals: SQL and synonyms",
          status == 200 and "return_date IS NULL" in raw and "unreturned rentals" in raw, f"{status} {raw[:300]}")
    bad = {"name": "bad_metric", "description": "References a table that does not exist.", "dataSourceId": source,
           "sourceTable": "public.no_such_table",
           "expression": {"dialects": [{"dialect": "POSTGRESQL", "expression": "SELECT COUNT(*) FROM public.no_such_table"}]}}
    status, raw = http("POST", f"{base}/metrics/validate", bad, auth)
    findings = jbody(raw).get("warnings", [])
    check("POST /metrics/validate: unknown table reported", status != 200 or bool(findings), f"{status} {raw[:300]}")

    temp = {"name": "e2e_film_count", "description": "Number of films (temporary, e2e_metrics.py).",
            "dataSourceId": source, "sourceTable": "public.film", "returnType": "integer",
            "expression": {"dialects": [{"dialect": "POSTGRESQL", "expression": "SELECT COUNT(*) FROM public.film"}]}}
    http("DELETE", f"{base}/metrics/e2e_film_count", headers=auth)  # a previous run that stopped half-way
    status, raw = http("POST", f"{base}/metrics", temp, auth)
    created = status in (200, 201)
    status2, raw2 = http("GET", f"{base}/metrics/e2e_film_count", headers=auth)
    status3, _ = http("DELETE", f"{base}/metrics/e2e_film_count", headers=auth)
    status4, _ = http("GET", f"{base}/metrics/e2e_film_count", headers=auth)
    check("metric round trip: create, get, delete, then 404",
          created and status2 == 200 and status3 in (200, 204) and status4 == 404,
          f"create {status} {raw[:200]} / get {status2} / delete {status3} / get {status4}")

    status, raw = http("GET", f"{base}/export-osi", headers=auth)
    content = jbody(raw).get("content", "")
    check("GET /export-osi: the metrics as an OSI (YAML) model",
          status == 200 and all(f"name: {m}" in content for m in METRICS), f"{status} {raw[:300]}")

    # -- Serve tier 1 --------------------------------------------------------------------------------
    for question, metric, sql in QUESTIONS:
        expected = float(pg(sql)[0][0])
        res = serve(question, ns, auth)
        match = step(res, "t1.metric_match")
        got = values(res)
        ok = (res.get("tier") == 1 and match.get("status") == "success"
              and (match.get("detail") or {}).get("metricName") == metric
              and any(abs(v - expected) < 0.01 for v in got))
        check(f"tier 1: {question!r} -> {metric} = {round(expected, 2)}", ok,
              res.get("error") or f"tier {res.get('tier')} {match} rows {res.get('resultRows')}")

    expected = {int(s): float(v) for s, v in pg(
        "SELECT s.store_id, SUM(p.amount) FROM payment p JOIN staff s ON s.staff_id = p.staff_id GROUP BY s.store_id")}
    res = serve("What is the revenue per store?", ns, auth)
    rows = {int(r.get("store_id")): float(r.get("revenue")) for r in res.get("resultRows") or [] if isinstance(r, dict)}
    check(f"tier 1: revenue per store -> revenue_by_store = {expected}",
          res.get("tier") == 1 and rows.keys() == expected.keys()
          and all(abs(rows[k] - expected[k]) < 0.01 for k in expected), f"tier {res.get('tier')} rows {rows}")

    res = serve("How much money have customers paid us altogether?", ns, auth)
    match = step(res, "t1.metric_match")
    detail = match.get("detail") or {}
    check("tier 1 gate: unhandled words ('money altogether') -> residual_qualifier_bypass, tier 2",
          match.get("status") == "residual_qualifier_bypass" and detail.get("metricName") == "total_revenue"
          and res.get("tier") != 1, f"tier {res.get('tier')} {match}")

    # -- MCP metric tools ----------------------------------------------------------------------------
    try:
        asyncio.run(mcp_checks(ns, id_token(MCP_RUNTIME["allowedAudience"][0]), source))
    except Exception as exc:  # noqa: BLE001 - reported as a failed check
        check("MCP runtime session", False, repr(exc))

    # -- Rules (ontology engine) -------------------------------------------------------------------
    status, raw = http("GET", f"{base}/rules", headers=auth)
    active = {r["name"] for r in jbody(raw).get("rules", []) if r.get("status") == "active"}
    check("GET /rules: the two rules of register_rules.py are active", RULES <= active, f"{status} {sorted(active)}")
    try:
        ttl = boto3.client("s3").get_object(Bucket=ARTIFACTS, Key=f"ontologies/{ns}/latest/constraints_shacl.ttl")[
            "Body"].read().decode()
    except Exception as exc:  # noqa: BLE001
        ttl = repr(exc)
    check("published SHACL in S3: Film rental rate <= 4 and payment amount >= 0",
          "maxInclusive" in ttl and "minInclusive" in ttl and "Film" in ttl, ttl[:300])
    onto = f"http://coa.amazon.com/namespace/{ns}/ontology/induced#"
    status, raw = http("POST", f"{base}/rules/draft",
                       {"description": "A customer's email address must contain an @ sign.", "classUri": onto + "Customer"},
                       auth)
    body = jbody(raw)
    check("POST /rules/draft (LLM): an enforceable SHACL shape for Customer, nothing stored",
          status == 200 and body.get("enforceable") is True and "sh:targetClass" in (body.get("turtle") or ""),
          f"{status} {raw[:300]}")

    # -- Serve checks answers against the shapes ----------------------------------------------------
    over = pg("SELECT COUNT(*) FROM film WHERE rental_rate > 4")[0][0]
    res = serve("List the titles and rental rates of the 5 films with the highest rental rate", ns, auth)
    shacl = step(res, "shacl_validate")
    detail = shacl.get("detail") or {}
    check(f"Serve shacl_validate: films with rental rate 4.99 ({over} in Pagila) flagged",
          shacl.get("status") == "success" and detail.get("violationCount", 0) > 0
          and detail.get("shapesWithViolations", 0) >= 1, f"tier {res.get('tier')} {shacl}")
    return summary()


def summary() -> int:
    failed = [n for n, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
