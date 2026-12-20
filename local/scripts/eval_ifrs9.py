"""Ask Serve the 100 questions of the IFRS 9 golden set and score the answers.

Runs inside the compose network, with data/ifrs9 on /data read-write:
  docker run ... -v "${PWD}\\local\\data\\ifrs9:/data" --entrypoint python coa-local-coa-api /scripts/eval_ifrs9.py --label qwen3

Reads data/ifrs9/golden.jsonl (written by golden_ifrs9.py) and writes, under data/ifrs9/eval/:
  <label>.jsonl         one line per question as soon as it is answered: answer, tier, seconds,
                        cited documents and the result of every check (re-running resumes: the
                        questions already in the file are skipped; --fresh starts over)
  <label>-summary.json  accuracy per kind with a 95% Wilson interval, partial credit, citations,
                        tiers and latency

A question is correct when all its checks pass (see golden_ifrs9.py for the check types); its
partial credit is the share of checks that pass. Metric questions must also be answered by a
governed metric (tier 1, or prefetch_metric in an agentic plan) and rule questions must have
Serve's shacl_validate step report violations. Citing the expected documents is reported apart
and does not decide correctness. Reads COA_ADMIN_* from the environment; never prints them.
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

sys.path.insert(0, os.path.dirname(__file__))
from e2e_ifrs9 import API, PLAN, cited_docs, http, jbody, serve, step  # noqa: E402

DATA = os.environ.get("IFRS9_DIR", "/data")
KINDS = ["metric", "structured", "document", "mixed", "multihop", "reasoning", "rule"]
SCALE = {"thousand": 1e3, "k": 1e3, "million": 1e6, "mn": 1e6, "m": 1e6, "billion": 1e9, "bn": 1e9}
NUMBER = re.compile(r"(-?\d[\d,]*(?:\.\d+)?)\s*(thousand|million|billion|mn|bn|k\b|m\b)?", re.I)


def answer_text(res: dict) -> str:
    return res.get("synthesizedAnswer") or res.get("answer") or ""


def numbers(res: dict) -> list[float]:
    """Every number in the answer and its rows; '28.38 million' counts as 28,380,000 too."""
    blob = answer_text(res) + " " + json.dumps(res.get("resultRows") or [])
    out = []
    for raw, unit in NUMBER.findall(blob):
        try:
            value = float(raw.replace(",", ""))
        except ValueError:
            continue
        out.append(value)
        if unit:
            out.append(value * SCALE[unit.lower()])
    return out


def has_number(res: dict, expected: float) -> bool:
    found = numbers(res)
    # 0.5% relative tolerance, and a rounded figure ('EUR 28.38 million') within 0.1%
    tol = max(abs(expected) * 0.005, 0.01 if abs(expected) >= 1 else 0.0005)
    return any(abs(v - expected) <= tol or abs(v - expected * 100) <= tol * 100 for v in found)


def table_cells(text: str) -> str:
    """Markdown tables as 'header value' pairs: Serve answers '| stage |' over '| 2 |' for 'stage 2'."""
    out: list[str] = []
    header = None
    for line in text.splitlines():
        if not line.strip().startswith("|"):
            header = None
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if header is None:
            header = cells
        elif not all(set(c) <= set("-: ") for c in cells):
            out += [f"{h} {c}" for h, c in zip(header, cells)]
    return " ; ".join(out)


def has_string(res: dict, value: str) -> bool:
    """Case-insensitive, and not inside a word: 'PT' does not match 'accepted'."""
    text = answer_text(res).replace("\\_", "_")
    blob = (text + " " + table_cells(text) + " " + json.dumps(res.get("resultRows") or [])).replace("\u00a0", " ")
    blob = blob.replace("**", "")
    return re.search(rf"(?<![A-Za-z]){re.escape(value)}(?![A-Za-z])", blob, re.I) is not None


def run_check(res: dict, check: dict) -> bool:
    if check["type"] == "num":
        return has_number(res, check["value"])
    if check["type"] == "text":
        return all(has_string(res, v) for v in check["value"])
    return any(has_string(res, v) for v in check["value"])


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if not n:
        return 0.0, 0.0
    p = k / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return max(0.0, centre - half), min(1.0, centre + half)


def score(q: dict, res: dict) -> dict:
    checks = [run_check(res, c) for c in q["checks"]]
    extra = None
    if q["kind"] == "metric":
        extra = res.get("tier") == 1 or "governed metric" in json.dumps(step(res, "prefetch_metric"))
    elif q["kind"] == "rule":
        extra = (step(res, "shacl_validate").get("detail") or {}).get("violationCount", 0) > 0
    oks = checks + ([extra] if extra is not None else [])
    cited = sorted(cited_docs(res))
    return {"ok": bool(oks) and all(oks), "partial": sum(oks) / len(oks), "checks": checks, "gate": extra,
            "cited": cited, "docs_hit": bool(set(cited) & set(q["docs"])) if q["docs"] else None}


def summarise(records: list[dict], label: str) -> dict:
    out: dict = {"label": label, "questions": len(records), "kinds": {}}
    for kind in KINDS + ["all"]:
        rows = [r for r in records if kind == "all" or r["kind"] == kind]
        if not rows:
            continue
        k, n = sum(r["ok"] for r in rows), len(rows)
        lo, hi = wilson(k, n)
        cites = [r["docs_hit"] for r in rows if r["docs_hit"] is not None]
        tiers: dict[str, int] = {}
        for r in rows:
            tiers[str(r["tier"])] = tiers.get(str(r["tier"]), 0) + 1
        secs = sorted(r["seconds"] for r in rows)
        out["kinds"][kind] = {
            "n": n, "correct": k, "accuracy": round(k / n, 3), "ci95": [round(lo, 3), round(hi, 3)],
            "partial": round(sum(r["partial"] for r in rows) / n, 3),
            "cited_expected_doc": round(sum(cites) / len(cites), 3) if cites else None,
            "errors": sum(1 for r in rows if r.get("error")), "tiers": tiers,
            "median_seconds": secs[len(secs) // 2], "total_minutes": round(sum(secs) / 60, 1),
        }
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--label", default="qwen3", help="name of this run (model): the output file names")
    parser.add_argument("--kinds", nargs="*", choices=KINDS)
    parser.add_argument("--ids", nargs="*", help="ask only these question ids")
    parser.add_argument("--fresh", action="store_true", help="discard the answers of an earlier run with this label")
    parser.add_argument("--rescore", action="store_true",
                        help="score the stored answers again with the current golden.jsonl, without asking Serve")
    parser.add_argument("--set", default="golden", choices=["golden", "dev"],
                        help="golden: the held-out test set; dev: dev.jsonl, the set the semantic layer is tuned on "
                             "(its runs are labelled dev-<label>)")
    args = parser.parse_args()
    if args.set == "dev":
        args.label = f"dev-{args.label}"

    questions = [json.loads(line) for line in open(os.path.join(DATA, f"{args.set}.jsonl"), encoding="utf-8")]
    questions = [q for q in questions if (not args.kinds or q["kind"] in args.kinds) and (not args.ids or q["id"] in args.ids)]
    os.makedirs(os.path.join(DATA, "eval"), exist_ok=True)
    path = os.path.join(DATA, "eval", f"{args.label}.jsonl")
    if args.fresh and os.path.exists(path):
        os.remove(path)
    done = {json.loads(line)["id"]: json.loads(line) for line in open(path, encoding="utf-8")} if os.path.exists(path) else {}
    if args.rescore:
        return rescore(questions, done, path, args.label)

    def login() -> dict:
        token = boto3.client("cognito-idp").initiate_auth(
            ClientId=PLAN["cognito"]["webClientId"], AuthFlow="USER_PASSWORD_AUTH",
            AuthParameters={"USERNAME": os.environ["COA_ADMIN_EMAIL"], "PASSWORD": os.environ["COA_ADMIN_PASSWORD"]},
        )["AuthenticationResult"]["IdToken"]
        return {"Authorization": f"Bearer {token}", "Accept": "text/event-stream, application/json"}

    auth, logged = login(), time.time()
    _, raw = http("GET", f"{API}/namespaces", headers=auth)
    ns = next((n["namespaceId"] for n in jbody(raw).get("namespaces", []) if n["name"] == "ifrs9" and n.get("status") == "ACTIVE"), "")
    if not ns:
        print("no ACTIVE namespace ifrs9: run scripts/register_ifrs9.py first")
        return 1
    todo = [q for q in questions if q["id"] not in done]
    print(f"{len(questions)} questions, {len(questions) - len(todo)} already answered in {os.path.basename(path)}, {len(todo)} to ask", flush=True)

    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        for i, q in enumerate(todo, 1):
            if time.time() - logged > 45 * 60:  # Cognito id tokens last an hour
                auth, logged = login(), time.time()
            start = time.time()
            res = serve(q["question"], ns, auth)
            if res.get("error"):  # one retry: a timeout or a restart of coa-api
                res = serve(q["question"], ns, auth)
            seconds = round(time.time() - start, 1)
            rec = {"id": q["id"], "kind": q["kind"], "question": q["question"], "tier": res.get("tier"),
                   "seconds": seconds, "error": res.get("error"), **score(q, res),
                   "answer": answer_text(res), "rows": (res.get("resultRows") or [])[:50],
                   "expected": [c["value"] for c in q["checks"]]}
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fh.flush()
            done[q["id"]] = rec
            print(f"[{i}/{len(todo)}] {'ok  ' if rec['ok'] else 'MISS'} {q['id']} tier {rec['tier']} {seconds:>5}s "
                  f"checks {rec['checks']}{'' if rec['gate'] is None else ' gate ' + str(rec['gate'])}: {q['question'][:90]}", flush=True)

    report([done[q["id"]] for q in questions if q["id"] in done], args.label)
    return 0


def rescore(questions: list[dict], done: dict, path: str, label: str) -> int:
    """Score the stored answers again, after a fix to golden.jsonl or to the scoring.

    The gate (governed metric, SHACL) is kept as recorded. An answer of an earlier run that had no
    text and no stored rows keeps its recorded checks: its numbers were only in the rows.
    """
    changed = []
    for q in questions:
        rec = done.get(q["id"])
        if not rec or (not rec.get("answer") and "rows" not in rec):
            continue
        new = score(q, {"synthesizedAnswer": rec.get("answer"), "resultRows": rec.get("rows") or []})
        if rec.get("gate") is not None:
            oks = new["checks"] + [rec["gate"]]
            new.update(gate=rec["gate"], ok=all(oks), partial=sum(oks) / len(oks))
        new.update(cited=rec.get("cited", []), docs_hit=rec.get("docs_hit"))
        if new["ok"] != rec["ok"]:
            changed.append(f"{q['id']} {'MISS -> ok' if new['ok'] else 'ok -> MISS'}")
        rec.update(new, expected=[c["value"] for c in q["checks"]])
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        for q in questions:
            if q["id"] in done:
                fh.write(json.dumps(done[q["id"]], ensure_ascii=False) + "\n")
    print("rescored:", ", ".join(changed) or "no change")
    report([done[q["id"]] for q in questions if q["id"] in done], label)
    return 0


def report(records: list[dict], label: str) -> None:
    summary = summarise(records, label)
    with open(os.path.join(DATA, "eval", f"{label}-summary.json"), "w", encoding="utf-8", newline="\n") as fh:
        json.dump(summary, fh, indent=1)
    print(f"\n{'kind':<11} {'n':>3} {'ok':>3} {'acc':>6}  {'95% CI':<13} {'partial':>7} {'cited':>6} {'median s':>8}")
    for kind, s in summary["kinds"].items():
        cited = "-" if s["cited_expected_doc"] is None else f"{s['cited_expected_doc']:.0%}"
        print(f"{kind:<11} {s['n']:>3} {s['correct']:>3} {s['accuracy']:>6.0%}  {s['ci95'][0]:.0%}-{s['ci95'][1]:.0%}{'':<5} "
              f"{s['partial']:>7.0%} {cited:>6} {s['median_seconds']:>8}")


if __name__ == "__main__":
    sys.exit(main())
