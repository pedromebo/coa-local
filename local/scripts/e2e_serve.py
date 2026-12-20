"""End-to-end check of phase 4: Serve (context-manager) and the COA MCP server on the local stack.

Runs inside the compose network like the other e2e scripts (see README):
  docker run ... --entrypoint python coa-local-coa-api /scripts/e2e_serve.py

Needs the Pagila namespace with a deployed ontology (phase 3). Changes nothing.

Checks: Serve's /ping; the AgentCore front on coa-api (no token, unknown runtime); the
Neptune SPARQL dialect (default prefixes, query hints); questions in natural language
whose answers are compared with Postgres, through coa-api, the AgentCore hostname with
TLS (streaming) and the web origin; the data-layer REST routes (schema, query, translate,
sparql); the MCP runtime with a real MCP client (tools, query, translate_sparql); and the
signed-in /serve/mcp route of coa-mcp refusing a non-localhost Host.

The questions are answered by an LLM, so only simple counts are asked; a check passes
when the expected number is among the values of the returned rows.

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
AGENTCORE = "https://bedrock-agentcore.us-east-1.amazonaws.com"
WEB = "http://web:8080/agentcore"
NEPTUNE = "https://neptune:8182"
PLAN = json.load(open(os.environ.get("COA_PLAN", "/runtime/plan.json"), encoding="utf-8"))
SERVE_ARN = PLAN["agentRuntimes"]["coa_dev_context_manager"]["arn"]
MCP_RUNTIME = PLAN["agentRuntimes"]["coa_dev_mcp_server"]
CA = ssl.create_default_context(cafile="/certs/ca.pem")
results: list[tuple[str, bool]] = []


def http(method: str, url: str, body: object | None = None, headers: dict | None = None,
         form: dict | None = None, timeout: int = 600) -> tuple[int, str, dict]:
    data = urllib.parse.urlencode(form).encode() if form else json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/x-www-form-urlencoded" if form else "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=CA if url.startswith("https://") else None) as resp:
            return resp.status, resp.read().decode(), dict(resp.headers)
    except urllib.error.HTTPError as err:
        return err.code, err.read().decode(), dict(err.headers)
    except OSError as err:
        return 0, str(err), {}


def check(name: str, ok: bool, detail: object = "") -> bool:
    results.append((name, ok))
    print(f"{'OK  ' if ok else 'FAIL'} {name}  {'' if ok else str(detail)[:400]}", flush=True)
    return ok


def id_token(client_id: str) -> str:
    return boto3.client("cognito-idp").initiate_auth(
        ClientId=client_id, AuthFlow="USER_PASSWORD_AUTH",
        AuthParameters={"USERNAME": os.environ["COA_ADMIN_EMAIL"], "PASSWORD": os.environ["COA_ADMIN_PASSWORD"]},
    )["AuthenticationResult"]["IdToken"]


def pg(sql: str) -> int:
    conn = pg8000.native.Connection(user="coa_reader", password=os.environ["PAGILA_READER_PASSWORD"],
                                    host="sample-db", database="pagila", ssl_context=CA)
    try:
        return int(conn.run(sql)[0][0])
    finally:
        conn.close()


def sse_events(raw: str) -> list[dict]:
    return [json.loads(line[5:]) for line in raw.splitlines() if line.startswith("data:")]


def final_result(raw: str) -> dict:
    """The result of a Serve answer: the `done` event of a stream, else the first event."""
    events = sse_events(raw) or [json.loads(raw)]
    for ev in events:
        if ev.get("type") == "done":
            return ev["payload"]["result"]
    return events[0].get("result", events[0])


def has_value(result: dict, expected: int) -> bool:
    for row in result.get("resultRows") or []:
        for v in (row.values() if isinstance(row, dict) else row):
            try:
                if float(v) == expected:
                    return True
            except (TypeError, ValueError):
                pass
    return False


def invocations(base: str, arn: str) -> str:
    return f"{base}/runtimes/{urllib.parse.quote(arn, safe='')}/invocations?qualifier=DEFAULT"


async def mcp_checks(ns: str, token: str, rentals: int) -> None:
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    url = invocations(COA_API, MCP_RUNTIME["arn"])
    async with streamablehttp_client(url, headers={"Authorization": f"Bearer {token}"}) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            names = {t.name for t in (await s.list_tools()).tools}
            check("MCP runtime: tools listed (query, translate_sparql, describe_schema)",
                  {"query", "translate_sparql", "describe_schema"} <= names, sorted(names))
            res = await s.call_tool("query", {"namespaceId": ns, "query": "How many rentals were made in total?"})
            body = " ".join(c.text for c in res.content if getattr(c, "text", None))
            ok = not res.isError and has_value(json.loads(body).get("result", {}), rentals)
            check(f"MCP query: total rentals = {rentals}", ok, body[:300])
            res = await s.call_tool("translate_sparql", {"namespaceId": ns, "query": "List the titles of 5 films"})
            body = " ".join(c.text for c in res.content if getattr(c, "text", None))
            check("MCP translate_sparql: SPARQL over the induced ontology",
                  not res.isError and "SELECT" in json.loads(body).get("sparqlQuery", ""), body[:300])


def main() -> int:
    web_token = id_token(PLAN["cognito"]["webClientId"])
    auth = {"Authorization": f"Bearer {web_token}", "Accept": "text/event-stream, application/json"}
    status, body, _ = http("GET", f"{API}/namespaces", headers=auth)
    ns = next((n["namespaceId"] for n in json.loads(body).get("namespaces", []) if n["name"] == "pagila"), "")
    if not check("Pagila namespace exists", bool(ns), body[:200]):
        return summary()
    films, rentals, pg13 = pg("SELECT count(*) FROM film"), pg("SELECT count(*) FROM rental"), \
        pg("SELECT count(*) FROM film WHERE rating = 'PG-13'")

    # -- Serve and the AgentCore front ---------------------------------------------------
    status, body, _ = http("GET", "http://serve:8080/ping")
    check("serve /ping", status == 200 and "Healthy" in body, body)
    status, body, _ = http("POST", invocations(COA_API, SERVE_ARN), {"query": "x", "namespace": ns})
    check("AgentCore front: no token -> 401", status == 401, f"{status} {body[:200]}")
    status, body, _ = http("POST", invocations(COA_API, SERVE_ARN.replace("context_manager", "nope")),
                           {"query": "x", "namespace": ns}, auth)
    check("AgentCore front: unknown runtime -> 404", status == 404, f"{status} {body[:200]}")

    # -- Neptune dialect (router/neptune.py) -----------------------------------------------
    q = "SELECT (COUNT(DISTINCT ?c) AS ?n) WHERE { GRAPH ?g { ?c a owl:Class } }"
    status, body, _ = http("POST", f"{NEPTUNE}/sparql", form={"query": q}, headers={"Accept": "application/sparql-results+json"})
    n = int(json.loads(body)["results"]["bindings"][0]["n"]["value"]) if status == 200 else 0
    check("Neptune front: owl: without PREFIX (Neptune default prefixes)", n >= 77, f"{status} {body[:200]}")
    q = ("PREFIX hint: <http://aws.amazon.com/neptune/vocab/v01/QueryHints#> SELECT (COUNT(*) AS ?n) WHERE { "
         "hint:Query hint:queryTimeout 2000 . GRAPH ?g { ?c a <http://www.w3.org/2002/07/owl#Class> } }")
    status, body, _ = http("POST", f"{NEPTUNE}/sparql", form={"query": q}, headers={"Accept": "application/sparql-results+json"})
    n = int(json.loads(body)["results"]["bindings"][0]["n"]["value"]) if status == 200 else 0
    check("Neptune front: query hints dropped", n >= 77, f"{status} {body[:200]}")

    # -- Questions ---------------------------------------------------------------------------
    status, body, _ = http("POST", invocations(COA_API, SERVE_ARN), {"query": "How many films are there?", "namespace": ns}, auth)
    res = final_result(body) if status == 200 else {}
    check(f"Serve via coa-api: films = {films} (tier 2, SQL on Postgres)", has_value(res, films), f"{status} {body[:300]}")
    status, body, hdrs = http("POST", invocations(AGENTCORE, SERVE_ARN),
                              {"query": "How many films are rated PG-13?", "namespace": ns, "stream": True}, auth)
    events = sse_events(body) if status == 200 else []
    steps = [e["payload"].get("stepName") for e in events if e.get("type") == "step"]
    check("Serve via the AgentCore hostname (TLS): SSE stream of steps",
          "text/event-stream" in hdrs.get("Content-Type", "") and "t2.sql.execute" in steps, f"{status} {steps}")
    check(f"  ... answer: PG-13 films = {pg13}", has_value(final_result(body), pg13) if events else False, body[-300:])
    status, body, _ = http("POST", invocations(WEB, SERVE_ARN), {"query": "How many films are there?", "namespace": ns}, auth)
    check("Serve via the web origin (/agentcore/)", status == 200 and has_value(final_result(body), films), f"{status} {body[:300]}")

    # -- Data-layer REST API (Lambda -> AgentCore hostname -> Serve) -----------------------
    status, body, _ = http("GET", f"{API}/namespaces/{ns}/schema", headers=auth)
    check("REST GET /schema: induced classes", status == 200 and len(json.loads(body).get("classes", [])) >= 77, f"{status} {body[:200]}")
    status, body, _ = http("POST", f"{API}/namespaces/{ns}/query", {"query": "How many rentals were made in total?"}, auth)
    check(f"REST POST /query: rentals = {rentals}", status == 200 and has_value(final_result(body), rentals), f"{status} {body[:300]}")
    status, body, _ = http("POST", f"{API}/namespaces/{ns}/translate", {"query": "List 5 film titles"}, auth)
    out = json.loads(body) if status == 200 else {}
    check("REST POST /translate: SPARQL from the ontology context", "SELECT" in out.get("sparqlQuery", ""), f"{status} {body[:300]}")
    sparql = (f"PREFIX ind: <http://coa.amazon.com/namespace/{ns}/ontology/induced#> "
              "SELECT (COUNT(?f) AS ?n) WHERE { ?f a ind:Film }")
    status, body, _ = http("POST", f"{API}/namespaces/{ns}/sparql", {"sparql": sparql}, auth)
    out = json.loads(body) if status == 200 else {}
    check(f"REST POST /sparql: Ontop over Postgres, films = {films}",
          (out.get("rows") or [[None]])[0][0] == films, f"{status} {body[:300]}")

    # -- MCP ---------------------------------------------------------------------------------
    try:
        asyncio.run(mcp_checks(ns, id_token(MCP_RUNTIME["allowedAudience"][0]), rentals))
    except Exception as exc:  # noqa: BLE001 - reported as a failed check
        check("MCP runtime session", False, repr(exc))
    status, body, _ = http("POST", "http://coa-mcp:8080/serve/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"})
    check("coa-mcp /serve/mcp refuses a non-localhost Host", status == 403, f"{status} {body[:200]}")
    return summary()


def summary() -> int:
    failed = [n for n, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
