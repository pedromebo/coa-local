"""Ask Serve the EnterpriseRAG-Bench questions and score retrieval and answers.

Runs inside the compose network, with the question set's folder on /data read-write:
  docker run ... -v "${PWD}\\local\\data\\enterprise-rag-500:/data" --entrypoint python \\
      coa-local-coa-api -u /scripts/eval_enterprise_rag.py --namespace enterprise-rag-500 --label qwen4

Reads /data/questions.jsonl (fetch_enterprise_rag.py) and writes, under /data/eval/:
  <label>.jsonl         one line per question as soon as it is scored (re-running resumes:
                        questions already in the file are skipped; --fresh starts over)
  <label>-traces.jsonl  with --traces: per question, Serve's trace (every step with its time and
                        detail, as streamed and as in the final result), the query used, the
                        supporting content, LLM tokens (options.includeLlmUsage), the kbSearch
                        chunks and the judge's verdict per fact
  <label>-plan.json     how many questions this run asks (read by progress_ui.py)
  <label>-summary.json  per question type: retrieval recall, gold citation, fact coverage and
                        correctness with a 95% Wilson interval, tiers and latency

Per question:
  retrieval  kbSearch top-k chunks (default 8) contain a gold document (any) / all of them
  answer     tier 3 through the AgentCore hostname (SSE, as the web asks), the cited documents
  facts      an LLM judge (the bedrock-gateway, --judge-profile, default bulk = the local model
             without reasoning) marks each of the benchmark's answer_facts as stated or not;
             a question is correct when every fact is. info_not_found questions have one
             fact: the answer says the corpus does not answer it.
The judge is a model too: its verdicts are stored with the answer so they can be checked,
and --rejudge scores the stored answers again without asking Serve.

Reads COA_ADMIN_* from the environment; never prints them.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time

import boto3
from botocore.config import Config

sys.path.insert(0, os.path.dirname(__file__))
from e2e_documents import (  # noqa: E402
    AGENTCORE, API, COA_API, PLAN, SERVE_ARN, doc_ids_in, events, http, id_token, invocations, payload,
)

DATA = os.environ.get("ENTERPRISE_RAG_DIR", "/data")
GATEWAY = os.environ.get("BEDROCK_GATEWAY", "http://bedrock-gateway:8080")
JUDGE_MODEL = "us.anthropic.claude-sonnet-5"  # routed by the gateway: Claude with a key, else the local model
JUDGE_PROMPT = """You grade an answer against a list of facts.
For each fact, decide whether the answer states it (same meaning; wording may differ).
Reply with JSON only: {"facts": [true or false, one per fact, in order]}

QUESTION:
{question}

FACTS:
{facts}

ANSWER:
{answer}"""


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if not n:
        return 0.0, 0.0
    p = k / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    m = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (c - m) / d, (c + m) / d


def judge(client, profile: str, q: dict, answer: str) -> list[bool]:
    if not answer.strip():
        return [False] * len(q["answer_facts"])
    facts = "\n".join(f"{i + 1}. {f}" for i, f in enumerate(q["answer_facts"]))
    prompt = JUDGE_PROMPT.replace("{question}", q["question"]).replace("{facts}", facts).replace("{answer}", answer)
    out = client.converse(modelId=JUDGE_MODEL, messages=[{"role": "user", "content": [{"text": prompt}]}],
                          inferenceConfig={"maxTokens": 400, "temperature": 0.0})
    text = " ".join(b["text"] for b in out["output"]["message"]["content"] if "text" in b)
    m = re.search(r"\{.*\}", text, re.S)
    verdict = json.loads(m.group(0)).get("facts", []) if m else []
    verdict = [bool(v) for v in verdict][: len(q["answer_facts"])]
    return verdict + [False] * (len(q["answer_facts"]) - len(verdict))


def score(q: dict, rec: dict, client, profile: str) -> dict:
    verdict = judge(client, profile, q, rec["answer"])
    rec["facts"] = verdict
    rec["fact_share"] = sum(verdict) / len(verdict) if verdict else 0.0
    rec["correct"] = bool(verdict) and all(verdict)
    return rec


def write_trace(path: str, q: dict, rec: dict, raw: str, res: dict, kb_chunks: list) -> None:
    """One line of <label>-traces.jsonl: what Serve did for this question, step by step."""
    def clip(v, n: int = 600):
        return v[:n] + "…" if isinstance(v, str) and len(v) > n else v
    try:
        evs = events(raw)
    except ValueError:
        evs = []
    streamed = [{"at": e.get("timestamp"), **e.get("payload", {})} for e in evs if e.get("type") == "step"]
    tokens = sum(1 for e in evs if e.get("type") == "token")
    support = [{k: clip(v, 400) if k in ("text", "content") else v for k, v in c.items()} if isinstance(c, dict) else c
               for c in res.get("supportingContent") or []]
    line = {
        "question_id": q["question_id"], "question_type": q["question_type"], "question": q["question"],
        "answer_facts": q.get("answer_facts"), "verdict": rec.get("facts"), "correct": rec.get("correct"),
        "expected": rec["expected"], "retrieved": rec["retrieved"], "cited_gold": rec.get("cited_gold"),
        "seconds": rec["seconds"], "tier": rec.get("tier"), "error": rec.get("error"), "answer": rec.get("answer"),
        "trace": res.get("trace"), "streamed_steps": streamed, "token_events": tokens,
        "query_used": res.get("queryUsed"), "execution_mode": res.get("executionMode"),
        "confidence": res.get("confidence"), "llm_usage": res.get("llmUsage"), "metadata": res.get("metadata"),
        "supporting_content": support,
        "graph_context": clip(json.dumps(res.get("graphContext"), ensure_ascii=False), 4000)
        if res.get("graphContext") else None,
        "kb_chunks": [{"doc_ids": sorted(doc_ids_in(c)), "score": c.get("score"),
                       "text": clip(c.get("text") or c.get("content") or "", 300)} for c in kb_chunks
                      if isinstance(c, dict)],
    }
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")


def summarise(records: list[dict], label: str, top_k: int) -> dict:
    def block(rs: list[dict]) -> dict:
        n = len(rs)
        k = sum(r["correct"] for r in rs)
        lo, hi = wilson(k, n)
        gold = [r for r in rs if r["expected"]]
        tiers: dict[str, int] = {}
        for r in rs:
            tiers[str(r.get("tier"))] = tiers.get(str(r.get("tier")), 0) + 1
        secs = sorted(r["seconds"] for r in rs)
        return {
            "n": n, "correct": k, "accuracy": k / n if n else 0.0, "ci95": [lo, hi],
            "fact_coverage": sum(r["fact_share"] for r in rs) / n if n else 0.0,
            f"recall_any@{top_k}": sum(r["retrieved_any"] for r in gold) / len(gold) if gold else None,
            f"recall_all@{top_k}": sum(r["retrieved_all"] for r in gold) / len(gold) if gold else None,
            "gold_cited": sum(bool(r["cited_gold"]) for r in gold) / len(gold) if gold else None,
            "errors": sum(bool(r.get("error")) for r in rs), "tiers": tiers,
            "median_seconds": secs[len(secs) // 2] if secs else None,
        }

    types = sorted({r["question_type"] for r in records})
    return {"label": label, "questions": len(records), "all": block(records),
            "types": {t: block([r for r in records if r["question_type"] == t]) for t in types}}


def report(records: list[dict], label: str, top_k: int) -> None:
    s = summarise(records, label, top_k)
    with open(os.path.join(DATA, "eval", f"{label}-summary.json"), "w", encoding="utf-8", newline="\n") as fh:
        json.dump(s, fh, indent=1)
    print(f"\n{'type':28} {'n':>4} {'correct':>8} {'95% CI':>13} {'facts':>6} {'recall':>7} {'cited':>6}")
    for name, b in [*s["types"].items(), ("ALL", s["all"])]:
        rec = b[f"recall_any@{top_k}"]
        cit = b["gold_cited"]
        print(f"{name:28} {b['n']:>4} {b['correct']:>4} {b['accuracy']:>4.0%} {b['ci95'][0]:>5.0%}-{b['ci95'][1]:<5.0%}"
              f" {b['fact_coverage']:>6.0%} {'' if rec is None else f'{rec:.0%}':>7} {'' if cit is None else f'{cit:.0%}':>6}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--namespace", default="enterprise-rag", help="namespace holding the documents")
    ap.add_argument("--label", default="run", help="name of this run: the output file names")
    ap.add_argument("--types", nargs="*", help="only these question types")
    ap.add_argument("--limit", type=int, default=0, help="ask only the first N questions (0 = all)")
    ap.add_argument("--top-k", type=int, default=8)
    ap.add_argument("--judge-profile", default="bulk", help="gateway profile of the judge (default bulk)")
    ap.add_argument("--fresh", action="store_true", help="discard an earlier run with this label")
    ap.add_argument("--rejudge", action="store_true", help="judge the stored answers again, without asking Serve")
    ap.add_argument("--loaded-only", metavar="SOURCE",
                    help="only questions whose gold documents are all in COMPLETED batches of this source "
                         "(register_documents.py --source); info_not_found questions are left out, they "
                         "need the whole corpus")
    ap.add_argument("--traces", action="store_true",
                    help="also write <label>-traces.jsonl with Serve's full trace and LLM tokens per question")
    ap.add_argument("--only-misses", metavar="LABEL",
                    help="only the questions answered wrong in the run LABEL (e.g. to trace the failures)")
    ap.add_argument("--split", choices=["train", "test"],
                    help="only the questions of this half of splits.json (hillclimbing: tune on train, "
                         "confirm on test; see make_split.py)")
    args = ap.parse_args()

    questions = [json.loads(line) for line in open(os.path.join(DATA, "questions.jsonl"), encoding="utf-8")]
    if args.split:
        keep = set(json.load(open(os.path.join(DATA, "splits.json"), encoding="utf-8"))[args.split])
        questions = [q for q in questions if q["question_id"] in keep]
    if args.types:
        questions = [q for q in questions if q["question_type"] in args.types]
    if args.only_misses:
        prev = os.path.join(DATA, "eval", f"{args.only_misses}.jsonl")
        misses = {r["question_id"] for r in map(json.loads, open(prev, encoding="utf-8")) if not r.get("correct")}
        questions = [q for q in questions if q["question_id"] in misses]
    questions = questions[: args.limit or None]
    os.makedirs(os.path.join(DATA, "eval"), exist_ok=True)
    path = os.path.join(DATA, "eval", f"{args.label}.jsonl")
    if args.fresh and os.path.exists(path):
        os.remove(path)
    done = {}
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            r = json.loads(line)
            done[r["question_id"]] = r
    judge_client = boto3.client(
        "bedrock-runtime", endpoint_url=f"{GATEWAY}/p/{args.judge_profile}", region_name="us-east-1",
        config=Config(read_timeout=900, retries={"max_attempts": 2}))
    by_id = {q["question_id"]: q for q in questions}

    if args.rejudge:
        records = []
        for qid, r in done.items():
            if qid in by_id:
                records.append(score(by_id[qid], r, judge_client, args.judge_profile))
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            for r in records:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")
        report(records, args.label, args.top_k)
        return 0

    token_at, auth = 0.0, {}

    def headers() -> dict:
        nonlocal token_at, auth
        if time.time() - token_at > 1800:  # Cognito id tokens last an hour
            auth = {"Authorization": f"Bearer {id_token(PLAN['cognito']['webClientId'])}",
                    "Accept": "text/event-stream, application/json"}
            token_at = time.time()
        return auth

    status, body, _ = http("GET", f"{API}/namespaces", headers=headers())
    ns = next((n["namespaceId"] for n in json.loads(body).get("namespaces", []) if n["name"] == args.namespace), "")
    if not ns:
        sys.exit(f"namespace {args.namespace!r} not found (HTTP {status})")
    if args.loaded_only:
        st, body, _ = http("GET", f"{API}/namespaces/{ns}/sources", headers=headers())
        srcs = json.loads(body).get("items") or json.loads(body).get("sources") or []
        completed = {s["name"] for s in srcs if s.get("status") == "COMPLETED"}
        files = json.load(open(os.path.join(DATA, "manifest.json"), encoding="utf-8"))["files"]
        batch = 100  # register_documents.BATCH
        loaded = {f["doc_id"] for i, f in enumerate(files)
                  if (args.loaded_only if i < batch else f"{args.loaded_only}-{i // batch + 1:03d}") in completed}
        questions = [q for q in questions if q["expected_doc_ids"] and set(q["expected_doc_ids"]) <= loaded]
        print(f"--loaded-only: {len(completed)} completed batches, {len(loaded)} documents, "
              f"{len(questions)} questions with every gold document loaded", flush=True)
    todo = [q for q in questions if q["question_id"] not in done]
    with open(os.path.join(DATA, "eval", f"{args.label}-plan.json"), "w", encoding="utf-8", newline="\n") as fh:
        json.dump({"questions": len(questions), "traces": args.traces, "only_misses": args.only_misses}, fh)
    print(f"{len(questions)} questions, {len(done)} already in {os.path.basename(path)}, {len(todo)} to ask", flush=True)
    serve_rest = invocations(COA_API, SERVE_ARN)
    serve_sse = invocations(AGENTCORE, SERVE_ARN)

    tpath = os.path.join(DATA, "eval", f"{args.label}-traces.jsonl")
    if args.fresh and os.path.exists(tpath):
        os.remove(tpath)
    query_options = {"includeLlmUsage": True} if args.traces else None

    with open(path, "a", encoding="utf-8", newline="\n") as out:
        for i, q in enumerate(todo, 1):
            gold = set(q["expected_doc_ids"])
            rec = {"question_id": q["question_id"], "question_type": q["question_type"], "expected": sorted(gold)}
            st, raw, _ = http("POST", serve_rest, {"action": "kbSearch", "query": q["question"], "namespace": ns,
                                                    "options": {"topK": args.top_k}}, headers())
            kb_chunks = payload(raw).get("chunks", []) if st == 200 else []
            got = doc_ids_in(kb_chunks) if st == 200 else set()
            rec["retrieved"] = sorted(got)
            rec["retrieved_any"] = bool(got & gold)
            rec["retrieved_all"] = bool(gold) and gold <= got
            t0 = time.time()
            body = {"query": q["question"], "namespace": ns, "stream": True}
            if query_options:
                body["options"] = query_options
            st, raw, _ = http("POST", serve_sse, body, headers())
            rec["seconds"] = round(time.time() - t0, 1)
            res = payload(raw) if st == 200 else {}
            rec["error"] = None if st == 200 else f"HTTP {st}: {raw[:300]}"
            rec["tier"] = res.get("tier")
            rec["answer"] = res.get("synthesizedAnswer") or ""
            rec["cited_gold"] = sorted(doc_ids_in(res) & gold)
            try:
                score(q, rec, judge_client, args.judge_profile)
            except Exception as exc:  # noqa: BLE001 - kept with the record; --rejudge retries it
                rec.update(facts=[], fact_share=0.0, correct=False, judge_error=repr(exc)[:300])
            if rec["error"] or rec.get("judge_error") or (rec["tier"] is None and not rec["answer"]):
                # the LLM failed (usage limit, outage): stop without saving, so a re-run asks it again
                print(f"STOP {q['question_id']}: {rec['error'] or rec.get('judge_error') or 'empty answer, no tier'}",
                      flush=True)
                return 3
            if args.traces:
                usage = res.get("llmUsage")
                rec["llm_usage"] = usage and {k: usage.get(k) for k in ("inputTokens", "outputTokens", "complete")}
                write_trace(tpath, q, rec, raw, res, kb_chunks)
            out.write(json.dumps(rec, ensure_ascii=False) + "\n")
            out.flush()
            done[q["question_id"]] = rec
            print(f"[{i}/{len(todo)}] {'ok  ' if rec['correct'] else 'MISS'} {q['question_id']} {q['question_type']:24} "
                  f"facts {rec['fact_share']:.0%} retrieved {rec['retrieved_any']!s:5} cited {bool(rec['cited_gold'])!s:5} "
                  f"tier {rec['tier']} {rec['seconds']}s", flush=True)

    report([done[q["question_id"]] for q in questions if q["question_id"] in done], args.label, args.top_k)
    return 0


if __name__ == "__main__":
    sys.exit(main())
