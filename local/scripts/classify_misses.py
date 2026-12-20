"""Classify each miss of a --traces run (qwen4-fallos) by what its Serve trace shows.  usage: python classify_misses.py <eval dir>"""
import collections
import json
import re
import statistics as st
import sys

D = sys.argv[1]
T = [json.loads(l) for l in open(f"{D}/qwen4-fallos-traces.jsonl", encoding="utf-8")]
FIRST = {json.loads(l)["question_id"]: json.loads(l) for l in open(f"{D}/qwen4.jsonl", encoding="utf-8")}
DS = re.compile(r"dsid_[0-9a-f]{12,}")


def found(text, gold):
    pre = set(DS.findall(text))
    return {g for g in gold if any(g.startswith(p) or p.startswith(g) for p in pre)}


rows = []
for t in T:
    gold = set(t["expected"])
    steps = t["trace"] or []
    by = collections.defaultdict(list)
    for s in steps:
        by[s["step"]].append(s)
    dump = lambda names: " ".join(json.dumps(s.get("detail"), ensure_ascii=False) for n in names for s in by.get(n, []))
    seen = found(dump(by.keys()) + json.dumps(t["kb_chunks"]), gold)
    read = found(dump(["read_document", "prefetch_read_documents"]), gold)
    agentic = "agentic_session_start" in by
    synth_err = any(s.get("status") == "error" for s in by.get("llm_synthesize", []))
    capped = any(s.get("status") == "capped" for s in by.get("synthesis_screen_capped", []))
    decomp = (by.get("decompose") or [{}])[0].get("detail")
    nsub = len(by.get("subquestion_start", []))
    cited = set(t["cited_gold"] or [])
    if t["correct"]:
        cat = "now correct"
    elif synth_err:
        cat = "synthesis overflows context"
    elif not gold:
        cat = "no expected document"
    elif not seen:
        cat = "document not retrieved"
    elif len(gold) > 1 and len(seen) < len(gold):
        cat = "only some documents retrieved"
    else:
        cat = "document retrieved, answer misses facts"
    u = t.get("llm_usage") or {}
    rows.append({"id": t["question_id"], "type": t["question_type"], "cat": cat, "agentic": agentic, "capped": capped,
                 "nsub": nsub, "decomp": decomp, "gold": len(gold), "seen": len(seen), "read": len(read),
                 "cited": len(cited), "facts": sum(t["verdict"] or []) / max(1, len(t["verdict"] or [])),
                 "facts_first": FIRST[t["question_id"]]["fact_share"], "secs": t["seconds"],
                 "tin": u.get("inputTokens"), "tout": u.get("outputTokens"), "tier": t["tier"]})

json.dump(rows, open(f"{D}/qwen4-fallos-clasificacion.json", "w", encoding="utf-8"), ensure_ascii=False, indent=0)
n = len(rows)
print("n", n)
c = collections.Counter(r["cat"] for r in rows)
for k, v in c.most_common():
    print(f"{v:4} {k}")
print("\nby type x cat")
bt = collections.defaultdict(collections.Counter)
for r in rows:
    bt[r["type"]][r["cat"]] += 1
for t, cc in sorted(bt.items(), key=lambda x: -sum(x[1].values())):
    print(f"{t:26} {sum(cc.values()):3} ", dict(cc))
print("\nagentic", sum(r["agentic"] for r in rows), "capped", sum(r["capped"] for r in rows),
      "decomposed>1", sum(r["nsub"] > 1 for r in rows))
print("decompose details", collections.Counter((r["decomp"] or "")[:40] for r in rows).most_common(6))
tin = [r["tin"] for r in rows if r["tin"]]
tout = [r["tout"] for r in rows if r["tout"]]
if tin:
    print("tokens in mean/median", round(st.mean(tin)), st.median(tin), "out", round(st.mean(tout)), st.median(tout),
          "total mean", round(st.mean(a + b for a, b in zip(tin, tout))))
print("secs median", st.median(r["secs"] for r in rows))
print("agentic vs simple correct-now:", collections.Counter((r["agentic"], r["cat"] == "now correct") for r in rows))
print("facts first vs now", round(st.mean(r["facts_first"] for r in rows), 2), round(st.mean(r["facts"] for r in rows), 2))
