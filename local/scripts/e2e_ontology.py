"""End-to-end check of phase 3: ontology engine, Neptune (Fuseki) and VKG on the local stack.

Runs inside the compose network like the other e2e scripts (see README):
  docker run ... --entrypoint python coa-local-coa-api /scripts/e2e_ontology.py

Needs the Pagila namespace with an accepted, deployed ontology (README, "Pagila
ontology"). It changes nothing that stays: the probes it writes (a scratch graph, an
EventBridge event nobody listens to) are removed or have no effect.

Checks: engine health and deep readiness; the Neptune front (status, query, update, MOVE
GRAPH as a deploy does it); the API proxy; the induction job, version and deployment of
Pagila; the files published to S3; the deployed graph in Fuseki; PutEvents on the local
bus; the VKG instance (health, SPARQL -> SQL translation by path and by Host header, an
unknown namespace); and the translated SQL run on Pagila as coa_reader.

Reads COA_ADMIN_* and PAGILA_READER_PASSWORD from the environment; never prints them.
"""

from __future__ import annotations

import json
import os
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid

import boto3

API = os.environ.get("COA_API_URL", "http://coa-api:8080/prod").rstrip("/")
ENGINE = "http://ontology-engine.coa-dev-services.local:8001"
NEPTUNE = "https://neptune:8182"
VKG = "http://vkg:8080"
PLAN = json.load(open(os.environ.get("COA_PLAN", "/runtime/plan.json"), encoding="utf-8"))
BUCKET = PLAN["taskDefinitions"]["coa-dev-vkg-service"]["containers"]["coa-dev-ontop"]["environment"]["ONTOLOGY_BUCKET"]
CA = ssl.create_default_context(cafile="/certs/ca.pem") if os.path.exists("/certs/ca.pem") else None
results: list[tuple[str, bool]] = []
TOKEN = ""


def http(method: str, url: str, body: object | None = None, headers: dict | None = None,
         form: dict | None = None, timeout: int = 120) -> tuple[int, object]:
    data = urllib.parse.urlencode(form).encode() if form else json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/x-www-form-urlencoded" if form else "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    ctx = CA if url.startswith("https://") else None
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            raw, status = resp.read().decode(), resp.status
    except urllib.error.HTTPError as err:
        raw, status = err.read().decode(), err.code
    except OSError as err:
        return 0, str(err)
    try:
        return status, json.loads(raw) if raw else {}
    except ValueError:
        return status, raw


def api(method: str, path: str, body: object | None = None) -> tuple[int, object]:
    return http(method, API + path, body, {"Authorization": f"Bearer {TOKEN}"})


def sparql(query: str) -> list[dict]:
    status, out = http("POST", f"{NEPTUNE}/sparql", form={"query": query},
                       headers={"Accept": "application/sparql-results+json"})
    if status != 200 or not isinstance(out, dict):
        raise RuntimeError(f"SPARQL query failed: HTTP {status} {str(out)[:200]}")
    return out["results"]["bindings"]


def check(name: str, ok: bool, detail: object = "") -> bool:
    results.append((name, ok))
    print(f"{'OK  ' if ok else 'FAIL'} {name}  {'' if ok else str(detail)[:400]}", flush=True)
    return ok


def main() -> int:
    global TOKEN
    TOKEN = boto3.client("cognito-idp").initiate_auth(
        ClientId=PLAN["cognito"]["webClientId"],
        AuthFlow="USER_PASSWORD_AUTH",
        AuthParameters={"USERNAME": os.environ["COA_ADMIN_EMAIL"], "PASSWORD": os.environ["COA_ADMIN_PASSWORD"]},
    )["AuthenticationResult"]["IdToken"]

    # -- engine -----------------------------------------------------------------------
    status, out = http("GET", f"{ENGINE}/health")
    check("engine /health", status == 200, out)
    status, out = http("GET", f"{ENGINE}/readiness", timeout=180)
    check("engine /readiness: graph, vectors, embeddings, LLM ok",
          status == 200 and isinstance(out, dict) and out.get("status") == "ok", out)

    # -- Neptune front (tls-proxy -> Fuseki TDB2) ----------------------------------------
    status, out = http("GET", f"{NEPTUNE}/status")
    check("neptune /status over verified TLS", status == 200 and isinstance(out, dict) and out.get("status") == "healthy", out)
    src, dst = f"urn:e2e:{uuid.uuid4()}:s", f"urn:e2e:{uuid.uuid4()}:t"
    steps = [
        f"INSERT DATA {{ GRAPH <{src}> {{ <urn:e2e:a> <urn:e2e:b> <urn:e2e:c> }} }}",
        f"MOVE GRAPH <{src}> TO GRAPH <{dst}>",
    ]
    codes = [http("POST", f"{NEPTUNE}/sparql", form={"update": u})[0] for u in steps]
    status, ask = http("POST", f"{NEPTUNE}/sparql", form={"query": f"ASK {{ GRAPH <{dst}> {{ ?s ?p ?o }} }}"},
                       headers={"Accept": "application/sparql-results+json"})
    http("POST", f"{NEPTUNE}/sparql", form={"update": f"DROP SILENT GRAPH <{dst}>"})
    check("neptune update + MOVE GRAPH (deploy swap)", codes == [200, 200] and isinstance(ask, dict) and ask.get("boolean") is True,
          f"{codes} {ask}")

    # -- Pagila through the API -----------------------------------------------------------
    status, body = api("GET", "/namespaces")
    items = body.get("namespaces") or body.get("items") or [] if isinstance(body, dict) else []
    ns = next((n for n in items if n.get("name") == "pagila" and n.get("status") == "ACTIVE"), None)
    if not check("namespace pagila exists", ns is not None, body):
        return summary()
    ns_id = ns.get("namespaceId") or ns.get("id")

    status, body = api("GET", f"/namespaces/{ns_id}/induce/jobs")
    jobs = body.get("jobs", []) if isinstance(body, dict) else []
    check("API proxy -> engine: induction jobs", status == 200, body)
    # "completed" until its proposal is accepted, then "ingested"
    check("a finished induction (completed or ingested)", any(j.get("status") in ("completed", "ingested") for j in jobs),
          [j.get("status") for j in jobs])

    status, body = api("GET", f"/namespaces/{ns_id}/ontology/versions")
    active = body.get("activeVersion") if isinstance(body, dict) else None
    deployment = (body.get("latestDeployment") or {}) if isinstance(body, dict) else {}
    check("an active ontology version", status == 200 and active is not None, body)
    check("latest deployment DEPLOYED", deployment.get("status") == "DEPLOYED", deployment)
    version = next((v for v in body.get("versions", []) if v.get("version") == active), {}) if isinstance(body, dict) else {}
    classes = ((version.get("diffSummary") or {}).get("classes") or {}).get("added", 0)
    check("the version holds Pagila's tables as classes", classes >= 20, version.get("diffSummary"))

    # -- published files ------------------------------------------------------------------
    s3 = boto3.client("s3")
    keys = {o["Key"].rsplit("/", 1)[-1] for o in s3.list_objects_v2(
        Bucket=BUCKET, Prefix=f"ontologies/{ns_id}/latest/").get("Contents", [])}
    check("S3 latest/ has ontology.ttl and mappings.r2rml", {"ontology.ttl", "mappings.r2rml"} <= keys, sorted(keys))

    # -- deployed graph in Fuseki ---------------------------------------------------------
    prefix = f"http://coa.amazon.com/namespace/{ns_id}/ontology/induced#"
    rows = sparql("PREFIX owl: <http://www.w3.org/2002/07/owl#> SELECT (COUNT(DISTINCT ?c) AS ?n) "
                  f"WHERE {{ ?c a owl:Class FILTER(STRSTARTS(STR(?c), \"{prefix}\")) }}")
    n_classes = int(rows[0]["n"]["value"]) if rows else 0
    check("deployed classes in the graph store", n_classes >= 20, n_classes)

    # -- EventBridge PutEvents on the local bus ---------------------------------------------
    events = boto3.client("events", endpoint_url="http://coa-api:8080")
    out = events.put_events(Entries=[{"Source": "coa.e2e", "DetailType": "e2e.probe", "Detail": "{}"}])
    check("PutEvents accepted by the local bus", out.get("FailedEntryCount") == 0 and out["Entries"][0].get("EventId"), out)

    # -- VKG ------------------------------------------------------------------------------
    status, body = http("GET", f"{VKG}/_local/instances")
    inst = next((i for i in body.get("instances", []) if i["namespace"] == ns_id), None) if isinstance(body, dict) else None
    check("VKG instance for pagila is running", bool(inst and inst.get("running")), body)
    status, health = http("GET", f"{VKG}/ns/{ns_id}/health")
    check("VKG instance healthy (Ontop loaded)", status == 200 and isinstance(health, dict) and health.get("ontologyLoaded"), health)

    query = f"SELECT ?a WHERE {{ ?a a <{prefix}Actor> }} LIMIT 5"
    status, tr = http("POST", f"{VKG}/ns/{ns_id}/sparql/translate", {"sparql": query, "targetDialect": "postgresql"})
    sql = tr.get("sql") if isinstance(tr, dict) else None
    check("SPARQL -> SQL translation (path routing)", status == 200 and bool(sql) and "actor" in sql.lower(), tr)
    routing = (tr.get("datasourceRouting") or {}) if isinstance(tr, dict) else {}
    check("translation routes the table to the Pagila source", any(r.get("datasourceId") for r in routing.values()), routing)
    status, _ = http("POST", f"{VKG}/sparql/translate", {"sparql": query},
                     headers={"Host": f"vkg-{ns_id}.coa-dev-services.local:8080"})
    check("translation by Host header vkg-<ns> (what Serve calls)", status == 200, status)
    status, out = http("POST", f"{VKG}/sparql/translate", {"sparql": query},
                       headers={"Host": "vkg-does-not-exist.coa-dev-services.local:8080"})
    check("unknown namespace answers 503", status == 503, out)

    # -- the SQL on Pagila -------------------------------------------------------------------
    if sql:
        import pg8000.native  # noqa: PLC0415

        conn = pg8000.native.Connection(user="coa_reader", password=os.environ["PAGILA_READER_PASSWORD"],
                                        host="sample-db", database="pagila", ssl_context=CA)
        try:
            conn.run("SET search_path = public")
            rows = conn.run(sql)
        finally:
            conn.close()
        check("translated SQL runs on Pagila", len(rows) == 5, rows)
    return summary()


def summary() -> int:
    failed = [n for n, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
