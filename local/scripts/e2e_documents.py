"""End-to-end check of phase 5: documents (EnterpriseRAG-Bench) on the local stack.

Runs inside the compose network like the other e2e scripts (see README):
  docker run ... -v .../local/data/enterprise-rag:/data:ro --entrypoint python \
      coa-local-coa-api /scripts/e2e_documents.py [--questions N]

Needs the enterprise-rag namespace with its EnterpriseRAG-Bench source COMPLETED
(scripts/register_documents.py) and, for graph_traversal, the Pagila namespace of
phase 3. Changes nothing.

Checks: the source and its documents; the Neptune openCypher front (router/opencypher.py)
with the graph the KG build wrote to Neo4j (sources, chunks, entities, id(), errors); the
chunk index in OpenSearch through Serve's kbSearch, scored as recall: a question passes
when one of its gold documents is among the top-k chunks; tier-3 answers in natural
language through the AgentCore hostname (SSE): an answer is grounded when it is not empty,
does not say it found nothing and cites the gold document, and at least 75% must be (a
local model misses some; the REST /query route keeps API Gateway's 29 s deadline, too
short for tier 3 with a local model); an info_not_found question, whose answer
must not invent; MCP rag_retrieval and graph_traversal through the MCP runtime; and the
REST /kb/search and /graph/traverse routes.

Answers come from an LLM, so they are not compared word for word with the gold answers:
the report prints both, with the share of the gold answer's key terms found in the answer.

Reads COA_ADMIN_* from the environment; never prints them.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

import boto3

API = os.environ.get("COA_API_URL", "http://coa-api:8080/prod").rstrip("/")
COA_API = "http://coa-api:8080"
AGENTCORE = "https://bedrock-agentcore.us-east-1.amazonaws.com"
NEPTUNE = "https://neptune:8182"
DATA = os.environ.get("ENTERPRISE_RAG_DIR", "/data")
NAMESPACE, SOURCE = "enterprise-rag", "EnterpriseRAG-Bench"
PLAN = json.load(open(os.environ.get("COA_PLAN", "/runtime/plan.json"), encoding="utf-8"))
SERVE_ARN = PLAN["agentRuntimes"]["coa_dev_context_manager"]["arn"]
MCP_RUNTIME = PLAN["agentRuntimes"]["coa_dev_mcp_server"]
CA = ssl.create_default_context(cafile="/certs/ca.pem")
TOP_K = 8
NO_ANSWER = re.compile(r"no answer was found|not (?:found|available|contain|mention)|no (?:information|relevant)|"
                       r"(?:does|do) not (?:contain|mention|include)|unable to (?:find|answer)|cannot (?:find|answer)", re.I)
STOP = set("the a an and or of to in on for with by from at as is are was were be been it its this that these those "
           "what which who whom how when where why does did do into than then there their they them also not no".split())
results: list[tuple[str, bool]] = []


def http(method: str, url: str, body: object | None = None, headers: dict | None = None,
         timeout: int = 900) -> tuple[int, str, dict]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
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


def events(raw: str) -> list[dict]:
    out = [json.loads(line[5:]) for line in raw.splitlines() if line.startswith("data:")]
    return out or ([json.loads(raw)] if raw.strip().startswith("{") else [])


def payload(raw: str) -> dict:
    """The body of a Serve reply: the `done` event of a stream, else the first event."""
    evs = events(raw)
    for ev in evs:
        if ev.get("type") == "done":
            return ev["payload"].get("result", ev["payload"])
    return (evs[0].get("result", evs[0])) if evs else {}


def opencypher(query: str, **params: object) -> tuple[int, dict]:
    body = {"query": query, "parameters": json.dumps(params)} if params else {"query": query}
    status, raw, _ = http("POST", f"{NEPTUNE}/opencypher", body)
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, {"raw": raw}


def doc_ids_in(obj: object) -> set[str]:
    """Every EnterpriseRAG document id (dsid_<hex>) anywhere in a reply."""
    return set(re.findall(r"dsid_[0-9a-f]{32}", json.dumps(obj)))


def key_terms(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9][a-z0-9_.\-]{2,}", text.lower()) if w not in STOP}


def overlap(answer: str, gold: str) -> float:
    gold_terms = key_terms(gold)
    return len(gold_terms & key_terms(answer)) / len(gold_terms) if gold_terms else 0.0


def invocations(base: str, arn: str) -> str:
    return f"{base}/runtimes/{urllib.parse.quote(arn, safe='')}/invocations?qualifier=DEFAULT"


async def mcp_checks(ns: str, pagila: str, token: str, question: dict) -> None:
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    def text(res) -> str:
        return " ".join(c.text for c in res.content if getattr(c, "text", None))

    url = invocations(COA_API, MCP_RUNTIME["arn"])
    async with streamablehttp_client(url, headers={"Authorization": f"Bearer {token}"}) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            names = {t.name for t in (await s.list_tools()).tools}
            check("MCP runtime: rag_retrieval and graph_traversal listed",
                  {"rag_retrieval", "graph_traversal"} <= names, sorted(names))
            res = await s.call_tool("rag_retrieval", {"namespaceId": ns, "query": question["question"], "topK": TOP_K})
            body = text(res)
            got = doc_ids_in(json.loads(body).get("chunks", [])) if not res.isError else set()
            check(f"MCP rag_retrieval: gold document of {question['question_id']} retrieved",
                  bool(got & set(question["expected_doc_ids"])), body[:300])
            if pagila:
                iri = f"http://coa.amazon.com/namespace/{pagila}/ontology/induced#Film"
                res = await s.call_tool("graph_traversal", {"namespaceId": pagila, "startUri": iri, "maxDepth": 1})
                body = text(res)
                labels = {e.get("label") for e in json.loads(body).get("entities", [])} if not res.isError else set()
                check("MCP graph_traversal: Pagila Film class -> its properties (Neptune SPARQL)",
                      {"title", "film_id"} <= labels, body[:300])
            else:
                check("MCP graph_traversal: Pagila namespace exists", False, "no pagila namespace")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--questions", type=int, default=8, help="tier-3 questions answered by Serve (default 8)")
    args = parser.parse_args()

    questions = [json.loads(line) for line in open(f"{DATA}/questions.jsonl", encoding="utf-8")]
    manifest = json.load(open(f"{DATA}/manifest.json", encoding="utf-8"))
    n_docs = int(manifest["documents"])

    token = id_token(PLAN["cognito"]["webClientId"])
    auth = {"Authorization": f"Bearer {token}", "Accept": "text/event-stream, application/json"}
    status, body, _ = http("GET", f"{API}/namespaces", headers=auth)
    spaces = json.loads(body).get("namespaces", []) if status == 200 else []
    ns = next((n["namespaceId"] for n in spaces if n["name"] == NAMESPACE), "")
    pagila = next((n["namespaceId"] for n in spaces if n["name"] == "pagila"), "")
    if not check(f"namespace {NAMESPACE} exists", bool(ns), body[:200]):
        return summary()

    # -- Source --------------------------------------------------------------------------------
    status, body, _ = http("GET", f"{API}/namespaces/{ns}/sources", headers=auth)
    src = next((s for s in json.loads(body).get("items", []) if s.get("name") == SOURCE), {}) if status == 200 else {}
    if not check(f"source {SOURCE} COMPLETED", src.get("status") == "COMPLETED", f"{status} {src or body[:200]}"):
        return summary()

    # -- Neptune openCypher front (graph in Neo4j) ------------------------------------------------
    tenant = ns.replace("-", "")[:25]
    label = lambda kind: f"`__{kind}__{tenant}__`"  # noqa: E731 - graphrag-toolkit's tenant-scoped labels
    status, out = opencypher(f"MATCH (s:{label('Source')}) WHERE s.doc_source_id = $sid "
                             "RETURN count(DISTINCT s.filename) AS n", sid=src.get("sourceId", ""))
    n = (out.get("results") or [{}])[0].get("n", 0)
    check(f"openCypher: the {n_docs} documents of the source in the graph", n >= n_docs, f"{status} {out}")
    status, out = opencypher(f"MATCH (c:{label('Chunk')})-[:`__EXTRACTED_FROM__`]->(s:{label('Source')}) "
                             "RETURN count(c) AS chunks")
    chunks = (out.get("results") or [{}])[0].get("chunks", 0)
    check("openCypher: chunks linked to their sources", chunks >= n, f"{status} {out}")
    status, out = opencypher(f"MATCH (e:{label('Entity')}) RETURN id(e) AS id, e.value AS value LIMIT 1")
    row = (out.get("results") or [{}])[0]
    check("openCypher: id(e) is Neptune's ~id (a string)", isinstance(row.get("id"), str) and row["id"], f"{status} {out}")
    if row.get("id"):
        status, out = opencypher(f"MATCH (e:{label('Entity')}) WHERE id(e) IN $ids RETURN e", ids=[row["id"]])
        node = (out.get("results") or [{}])[0].get("e", {})
        check("openCypher: node in Neptune shape (~id, ~labels, ~properties)",
              node.get("~id") == row["id"] and node.get("~entityType") == "node" and "~properties" in node, f"{status} {out}")
    status, out = opencypher("MATCH (n RETURN n")
    check("openCypher: malformed query -> 400 MalformedQueryException",
          status == 400 and out.get("code") == "MalformedQueryException", f"{status} {out}")

    # -- kbSearch (OpenSearch chunk index) ---------------------------------------------------------
    serve = invocations(COA_API, SERVE_ARN)
    scored = [q for q in questions if q["expected_doc_ids"]]
    hits = 0
    for q in scored:
        status, body, _ = http("POST", serve, {"action": "kbSearch", "query": q["question"], "namespace": ns,
                                               "options": {"topK": TOP_K}}, auth)
        got = doc_ids_in(payload(body).get("chunks", [])) if status == 200 else set()
        hits += bool(got & set(q["expected_doc_ids"]))
    recall = hits / len(scored) if scored else 0.0
    print(f"     kbSearch recall@{TOP_K}: {hits}/{len(scored)} = {recall:.0%}")
    check(f"kbSearch recall@{TOP_K} >= 60% over {len(scored)} questions", recall >= 0.6, f"{recall:.0%}")

    status, body, _ = http("POST", f"{API}/namespaces/{ns}/kb/search", {"query": scored[0]["question"], "topK": TOP_K},
                           auth)
    got = doc_ids_in(json.loads(body).get("chunks", [])) if status == 200 else set()
    check("REST POST /kb/search: chunks with source attribution", status == 200 and bool(got), f"{status} {body[:300]}")

    # -- Tier 3: questions in natural language ------------------------------------------------------
    rng = random.Random(5)
    sample = rng.sample([q for q in scored if q["question_type"] == "basic"], k=min(args.questions, len(scored)))
    stream = invocations(AGENTCORE, SERVE_ARN)
    grounded = 0
    for q in sample:
        status, body, _ = http("POST", stream, {"query": q["question"], "namespace": ns, "stream": True}, auth)
        res = payload(body) if status == 200 else {}
        answer = res.get("synthesizedAnswer") or ""
        cited = doc_ids_in(res) & set(q["expected_doc_ids"])
        print(f"\n     Q {q['question_id']}: {q['question']}\n     GOLD: {q['gold_answer'][:300]}\n"
              f"     ANSWER (tier {res.get('tier')}, key terms {overlap(answer, q['gold_answer']):.0%}): {answer[:500]}\n")
        ok = bool(answer) and not NO_ANSWER.search(answer[:200]) and bool(cited)
        grounded += ok
        print(f"     {'grounded' if ok else 'MISS'}: {q['question_id']} (HTTP {status}, gold cited: {bool(cited)})")
    check(f"tier 3 via the AgentCore hostname (SSE): >= 75% of {len(sample)} questions answered from "
          f"their gold document", grounded >= 0.75 * len(sample), f"{grounded}/{len(sample)}")

    missing = next((q for q in questions if q["question_type"] == "info_not_found"), None)
    if missing:
        status, body, _ = http("POST", stream, {"query": missing["question"], "namespace": ns, "stream": True}, auth)
        answer = (payload(body) if status == 200 else {}).get("synthesizedAnswer") or ""
        print(f"\n     Q {missing['question_id']} (info_not_found): {missing['question']}\n     ANSWER: {answer[:400]}\n")
        check("tier 3: question without an answer in the corpus -> says so", status == 200 and bool(NO_ANSWER.search(answer)),
              answer[:300] or body[:300])

    # -- MCP and graph traversal ---------------------------------------------------------------------
    try:
        asyncio.run(mcp_checks(ns, pagila, id_token(MCP_RUNTIME["allowedAudience"][0]), scored[0]))
    except Exception as exc:  # noqa: BLE001 - reported as a failed check
        check("MCP runtime session", False, repr(exc))
    if pagila:
        iri = f"http://coa.amazon.com/namespace/{pagila}/ontology/induced#Film"
        status, body, _ = http("POST", f"{API}/namespaces/{pagila}/graph/traverse",
                               {"startUri": iri, "maxDepth": 1}, auth)
        n_rel = len(json.loads(body).get("relationships", [])) if status == 200 else 0
        check("REST POST /graph/traverse: relationships of the Film class", n_rel > 0, f"{status} {body[:300]}")
    return summary()


def summary() -> int:
    failed = [n for n, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
