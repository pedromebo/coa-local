"""Download a small, fixed subset of EnterpriseRAG-Bench (MIT) for the local COA stack.

Dataset: https://huggingface.co/datasets/SJChen02/EnterpriseRAG-Bench (Onyx), pinned to one
revision. The documents table is 1.4 GB of parquet; this reads it over HTTP range requests:
first the doc_id column, then only the row groups that hold the documents chosen.

Subset (deterministic, seed 7): QUESTIONS questions spread over question types and
source types, their expected documents, and as many distractors taken from the same row
groups. Each document is written as Markdown (a format COA's preprocessing passes
through) under docs/<source_type>/<doc_id>.md, with questions.jsonl and manifest.json.

--all takes every question instead (500, gold sets of any size) and --distractors N adds
N documents drawn at random from the row groups that hold gold documents: the "500"
benchmark set, written to /out like the subset (use another folder, e.g.
local/data/enterprise-rag-500).

Run in a throwaway container (see README); writes to /out only:
  docker run --rm -v "${PWD}\\local\\data\\enterprise-rag:/out" -v "${PWD}\\local\\scripts:/s:ro" \\
    python:3.12-slim sh -c "pip install -q pyarrow fsspec aiohttp && python /s/fetch_enterprise_rag.py"
"""

from __future__ import annotations

import argparse
import collections
import hashlib
import json
import os
import random
import re
import sys

import fsspec
import pyarrow.parquet as pq

REPO = "SJChen02/EnterpriseRAG-Bench"
REVISION = "667ae03b9278afc2d4be7ff6ea543cc562114e0d"
BASE = f"https://huggingface.co/datasets/{REPO}/resolve/{REVISION}/data"
OUT = os.environ.get("OUT", "/out")
SEED = 7
# question type -> how many; multi-document types keep their gold sets small
PLAN = {"basic": 16, "semantic": 8, "intra_document_reasoning": 4, "project_related": 4,
        "constrained": 2, "info_not_found": 3}
MAX_GOLD_PER_QUESTION = 3


def pick_questions(rows: list[dict]) -> list[dict]:
    rng = random.Random(SEED)
    chosen: list[dict] = []
    for qtype, n in PLAN.items():
        pool = [r for r in rows if r["question_type"] == qtype and len(r["expected_doc_ids"]) <= MAX_GOLD_PER_QUESTION]
        by_source: dict[tuple, list[dict]] = collections.defaultdict(list)
        for r in sorted(pool, key=lambda r: r["question_id"]):
            by_source[tuple(r["source_types"])].append(r)
        for lst in by_source.values():
            rng.shuffle(lst)
        # round-robin over source types so every source shows up
        keys = sorted(by_source)
        rng.shuffle(keys)
        while len([c for c in chosen if c["question_type"] == qtype]) < n and any(by_source.values()):
            for k in keys:
                if by_source[k] and len([c for c in chosen if c["question_type"] == qtype]) < n:
                    chosen.append(by_source[k].pop())
    return chosen


def safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", name)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--all", action="store_true", help="every question of the benchmark (500)")
    ap.add_argument("--distractors", type=int, default=0,
                    help="with --all: documents added at random besides the gold ones (default 0)")
    args = ap.parse_args()
    with fsspec.open(f"{BASE}/questions/test.parquet", block_size=1 << 20).open() as fh:
        questions = pq.read_table(fh).to_pylist()
    chosen = sorted(questions, key=lambda q: q["question_id"]) if args.all else pick_questions(questions)
    gold = {d for q in chosen for d in q["expected_doc_ids"]}
    print(f"{len(chosen)} questions, {len(gold)} expected documents", flush=True)

    fs = fsspec.filesystem("https", block_size=4 << 20)
    with fs.open(f"{BASE}/documents/test.parquet", "rb", cache_type="readahead") as fh:
        pf = pq.ParquetFile(fh)
        groups: dict[int, list[int]] = collections.defaultdict(list)
        all_ids: dict[int, list[str]] = {}
        for g in range(pf.num_row_groups):
            ids = pf.read_row_group(g, columns=["doc_id"]).column(0).to_pylist()
            all_ids[g] = ids
            for i, d in enumerate(ids):
                if d in gold:
                    groups[g].append(i)
        found = sum(len(v) for v in groups.values())
        print(f"{pf.num_row_groups} row groups scanned; {found}/{len(gold)} expected documents found "
              f"in {len(groups)} row groups", flush=True)
        rng = random.Random(SEED)
        extra: dict[int, list[int]] = collections.defaultdict(list)
        if args.all:
            # N distractors spread at random over the row groups already read for gold docs
            pool = [(g, i) for g in sorted(groups) for i in range(len(all_ids[g])) if i not in set(groups[g])]
            for g, i in rng.sample(pool, min(args.distractors, len(pool))):
                extra[g].append(i)
        else:
            per_group = max(1, round(len(gold) / max(1, len(groups))))
            for g in sorted(groups):
                others = [i for i in range(len(all_ids[g])) if i not in set(groups[g])]
                extra[g] = rng.sample(others, min(per_group, len(others)))
        docs: list[dict] = []
        for g in sorted(groups):
            rows = groups[g] + sorted(extra[g])
            table = pf.read_row_group(g, columns=["doc_id", "source_type", "title", "content"]).to_pylist()
            for i in rows:
                r = table[i]
                docs.append({**r, "gold": r["doc_id"] in gold})

    os.makedirs(os.path.join(OUT, "docs"), exist_ok=True)
    files = []
    seen: collections.Counter = collections.Counter()
    for d in sorted(docs, key=lambda d: (d["doc_id"], d["content"] or "")):
        # the corpus repeats a few doc_ids with different content: keep each, in its own file
        seen[d["doc_id"]] += 1
        suffix = "" if seen[d["doc_id"]] == 1 else f"__{seen[d['doc_id']]}"
        rel = os.path.join("docs", safe(d["source_type"] or "other"), f"{safe(d['doc_id'])}{suffix}.md")
        path = os.path.join(OUT, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        body = f"# {d['title'] or d['doc_id']}\n\n{d['content'] or ''}\n"
        data = body.encode("utf-8")
        with open(path, "wb") as f:
            f.write(data)
        files.append({"path": rel.replace(os.sep, "/"), "doc_id": d["doc_id"], "source_type": d["source_type"],
                      "gold": d["gold"], "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()})
    with open(os.path.join(OUT, "questions.jsonl"), "w", encoding="utf-8", newline="\n") as f:
        for q in chosen:
            f.write(json.dumps(q, ensure_ascii=False) + "\n")
    manifest = {
        "dataset": REPO, "revision": REVISION, "license": "MIT", "seed": SEED,
        "plan": "all" if args.all else PLAN, "distractors": sum(1 for d in docs if not d["gold"]),
        "questions": len(chosen), "documents": len(files), "expected_documents": len(gold),
        "expected_found": len({f["doc_id"] for f in files if f["gold"]}), "files": files,
    }
    with open(os.path.join(OUT, "manifest.json"), "w", encoding="utf-8", newline="\n") as f:
        json.dump(manifest, f, indent=1)
    by_source = collections.Counter(f["source_type"] for f in files)
    print(f"wrote {len(files)} documents ({sum(f['bytes'] for f in files) / 1e6:.1f} MB): {dict(by_source)}")
    return 0 if manifest["expected_found"] == len(gold) else 1


if __name__ == "__main__":
    sys.exit(main())
