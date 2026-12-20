"""Re-grade an eval run with Claude as the judge, through the Claude Code CLI (`claude -p`).

Runs on the host, not in a container: the CLI uses your own Claude sign-in (run `claude`, then /login,
once). Each call has no tools, no MCP servers and no project settings: Claude sees only the question,
the facts and the answer. Same prompt as eval_enterprise_rag.py plus one line on constraint facts
("must not ..."), and the same verdict format, so the results
compare one to one with the qwen4 judge.

    python local/scripts/judge_claude.py --label qwen4 [--model sonnet] [--workers 4] [--limit N]

Reads   local/data/enterprise-rag-500/eval/<label>.jsonl and ../questions.jsonl
Writes  eval/<label>-judge-<model>.jsonl  (one line per question: facts, fact_share, correct;
        resumable: questions already in the file are skipped)
Prints  accuracy by type with the Claude judge next to the original judge, and how many verdicts flip.
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "..", "data", "enterprise-rag-500")

SYSTEM = "You are a strict, careful grader. Reply with JSON only."
PROMPT = """You grade an answer against a list of facts.
For each fact, decide whether the answer states it (same meaning; wording may differ).
A fact phrased as a constraint ("the answer must not ...", "must keep ...") is true when the answer respects it.
Reply with JSON only: {{"facts": [true or false, one per fact, in order]}}

QUESTION:
{question}

FACTS:
{facts}

ANSWER:
{answer}"""
SCHEMA = json.dumps({"type": "object", "properties": {"facts": {"type": "array", "items": {"type": "boolean"}}},
                     "required": ["facts"]})


def claude_bin() -> str:
    exe = shutil.which("claude") or os.path.expanduser("~/.local/bin/claude.exe")
    if not os.path.exists(exe):
        raise SystemExit("Claude Code CLI not found: install it and run `claude` then /login once")
    return exe


def grade(exe: str, model: str, cwd: str, q: dict, answer: str) -> tuple[list[bool], float]:
    n = len(q["answer_facts"])
    if not answer.strip():
        return [False] * n, 0.0
    facts = "\n".join(f"{i + 1}. {f}" for i, f in enumerate(q["answer_facts"]))
    prompt = PROMPT.format(question=q["question"], facts=facts, answer=answer)
    cmd = [exe, "-p", "--model", model, "--output-format", "json", "--tools", "", "--strict-mcp-config",
           "--setting-sources", "", "--no-session-persistence", "--system-prompt", SYSTEM, "--json-schema", SCHEMA]
    for attempt in range(3):
        out = subprocess.run(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8", cwd=cwd, timeout=600)
        try:
            res = json.loads(out.stdout)
        except json.JSONDecodeError:
            continue
        if res.get("is_error"):
            if "logged in" in str(res.get("result", "")):
                raise SystemExit("Claude Code CLI is not signed in: run `claude`, then /login")
            continue
        verdict = (res.get("structured_output") or {}).get("facts")
        if verdict is None:
            m = re.search(r"\{.*\}", res.get("result") or "", re.S)
            verdict = json.loads(m.group(0)).get("facts", []) if m else None
        if verdict is not None:
            verdict = [bool(v) for v in verdict][:n]
            return verdict + [False] * (n - len(verdict)), float(res.get("total_cost_usd") or 0)
    raise RuntimeError(f"no verdict for {q['question_id']}: {out.stdout[:300]} {out.stderr[:300]}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--label", required=True, help="eval run to re-grade (eval/<label>.jsonl)")
    ap.add_argument("--model", default="sonnet", help="Claude model alias for the judge (default sonnet)")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--data", default="enterprise-rag-500",
                    help="dataset folder under local/data (default enterprise-rag-500; enterprise-rag-gold = no distractors)")
    args = ap.parse_args()

    data = os.path.join(HERE, "..", "data", args.data)
    ev = os.path.join(data, "eval")
    qs = {q["question_id"]: q for q in map(json.loads, open(os.path.join(data, "questions.jsonl"), encoding="utf-8"))}
    runs = [json.loads(l) for l in open(os.path.join(ev, f"{args.label}.jsonl"), encoding="utf-8")]
    out_path = os.path.join(ev, f"{args.label}-judge-{args.model}.jsonl")
    done = {}
    if os.path.exists(out_path):
        done = {r["question_id"]: r for r in map(json.loads, open(out_path, encoding="utf-8"))}
    todo = [r for r in runs if r["question_id"] not in done][: args.limit or None]
    print(f"{len(runs)} answers, {len(done)} already graded, {len(todo)} to grade with {args.model}", flush=True)

    exe, lock, cost = claude_bin(), threading.Lock(), [0.0]
    cwd = tempfile.mkdtemp(prefix="judge-")  # empty folder: no CLAUDE.md or project files in reach

    def work(r: dict) -> None:
        q = qs[r["question_id"]]
        verdict, usd = grade(exe, args.model, cwd, q, r.get("answer") or "")
        rec = {"question_id": r["question_id"], "question_type": q["question_type"], "facts": verdict,
               "fact_share": sum(verdict) / len(verdict) if verdict else 0.0,
               "correct": bool(verdict) and all(verdict), "orig_facts": r.get("facts"), "orig_correct": r.get("correct")}
        with lock:
            done[r["question_id"]] = rec
            cost[0] += usd
            with open(out_path, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            print(f"[{len(done)}/{len(runs)}] {r['question_id']} {q['question_type']:24} "
                  f"claude {'ok  ' if rec['correct'] else 'MISS'} orig {'ok  ' if r.get('correct') else 'MISS'}", flush=True)

    with ThreadPoolExecutor(args.workers) as pool:
        for f in [pool.submit(work, r) for r in todo]:
            f.result()

    recs = list(done.values())
    by = collections.defaultdict(list)
    for r in recs:
        by[r["question_type"]].append(r)
    print(f"\n{'type':28} {'n':>4} {'claude':>7} {'orig':>6} {'ok->miss':>9} {'miss->ok':>9}")
    for name, rs in sorted(by.items()) + [("ALL", recs)]:
        n = len(rs)
        c = sum(r["correct"] for r in rs)
        o = sum(bool(r["orig_correct"]) for r in rs)
        om = sum(bool(r["orig_correct"]) and not r["correct"] for r in rs)
        mo = sum(not r["orig_correct"] and r["correct"] for r in rs)
        print(f"{name:28} {n:>4} {c / n:>7.0%} {o / n:>6.0%} {om:>9} {mo:>9}")
    print(f"\nnotional cost this run: ${cost[0]:.2f} (covered by the Claude plan when signed in with it)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
