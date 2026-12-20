"""Split the EnterpriseRAG questions into train and test halves, stratified by question type.

Hillclimbing (v2): changes are proposed from the train traces only and kept only when train and test
both improve. The split is fixed by the seed so every round uses the same halves.

    python local/scripts/make_split.py [--seed 2026]   ->  local/data/enterprise-rag-500/splits.json
"""
import argparse
import collections
import json
import os
import random

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "enterprise-rag-500")

ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
ap.add_argument("--seed", type=int, default=2026)
args = ap.parse_args()

by_type = collections.defaultdict(list)
for q in map(json.loads, open(os.path.join(DATA, "questions.jsonl"), encoding="utf-8")):
    by_type[q["question_type"]].append(q["question_id"])
rng = random.Random(args.seed)
split = {"seed": args.seed, "train": [], "test": []}
for t in sorted(by_type):
    ids = sorted(by_type[t])
    rng.shuffle(ids)
    half = (len(ids) + 1) // 2
    split["train"] += sorted(ids[:half])
    split["test"] += sorted(ids[half:])
    print(f"{t:28} train {half:>3}  test {len(ids) - half:>3}")
with open(os.path.join(DATA, "splits.json"), "w", encoding="utf-8", newline="\n") as fh:
    json.dump(split, fh, indent=1)
print(f"train {len(split['train'])}  test {len(split['test'])}")
