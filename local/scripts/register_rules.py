"""Creates and publishes the phase-6 business rules (SHACL) on the Pagila namespace.

Runs inside the compose network with the coa-api image, like register_metrics.py:
  docker run ... --entrypoint python coa-local-coa-api /scripts/register_rules.py [--draft "text" --draft-class Customer]

Each rule is a single-property constraint on a class of the induced ontology. Rules that
already exist (same name) are left as they are, so running it again is safe. Then it
publishes the namespace's active rules (POST /rules/publish): the engine compiles them to
SHACL and writes ontologies/<ns>/latest/constraints_shacl.ttl, which Serve reads to check
every answer (shacl_validate step of the trace; shapes are cached for about two minutes).

--draft (with --draft-class) asks the LLM (POST /rules/draft: Claude Opus through the
Bedrock gateway, qwen3 when priv/.env has no ANTHROPIC_API_KEY) to turn a sentence into a
rule and prints the draft; it stores nothing. A local model can drop part of a compound sentence or invent the property IRI (example.org/...
instead of induced#customer_email), so check the spec before creating a drafted rule.

Never prints passwords or tokens.
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid

from register_metrics import NAMESPACE, call, token

# name, description, class, property, constraint type, params
RULES = [
    ("Payment amount is not negative", "A payment amount must be zero or greater.",
     "Payment", "payment_amount", "range_min", {"min_inclusive": 0}),
    ("Film rental rate at most 4", "The rental rate of a film must be at most 4.",
     "Film", "film_rentalRate", "range_max", {"max_inclusive": 4}),
]


def register(namespace: str, rules: list[tuple], draft: str | None = None, draft_class: str | None = None) -> int:
    """Creates the missing rules of `rules` on `namespace` and publishes; used by
    register_ifrs9_extras.py too. The property name is the part after the first '_'."""
    tok = token()
    status, body = call("GET", "/namespaces", tok)
    ns = next((n["namespaceId"] for n in body.get("namespaces", []) if n["name"] == namespace and n.get("status") == "ACTIVE"), None)
    if not ns:
        sys.exit(f"namespace {namespace!r} not found ({status}); register its source first")
    onto = f"http://coa.amazon.com/namespace/{ns}/ontology/induced#"

    if draft:
        request = {"description": draft, **({"classUri": onto + draft_class} if draft_class else {})}
        status, body = call("POST", f"/namespaces/{ns}/rules/draft", tok, request)
        print(f"draft ({status}):\n{json.dumps(body, indent=1)[:3000]}")

    status, body = call("GET", f"/namespaces/{ns}/rules", tok)
    existing = {r["name"] for r in body.get("rules", [])}
    failed = 0
    for name, description, cls, prop, ctype, params in rules:
        if name in existing:
            print(f"{name}: exists")
            continue
        spec = {"property_path": onto + prop, "property_name": prop.split("_", 1)[-1], "constraint_type": ctype,
                "enabled": True, "params": params, "source": "user_added", "description": description}
        status, body = call("POST", f"/namespaces/{ns}/rules", tok, {
            "name": name, "kind": "value", "classUri": onto + cls, "property": onto + prop,
            "description": description, "spec": spec})
        if status not in (200, 201):
            print(f"{name}: create failed: {status} {json.dumps(body)[:400]}")
            failed += 1
            continue
        print(f"{name}: created")

    status, body = call("POST", f"/namespaces/{ns}/rules/publish", tok, {"clientToken": str(uuid.uuid4())})
    print(f"publish ({status}): constraints={body.get('constraintsPublished')} rules={body.get('rulesPublished')}"
          f"{'  warnings: ' + json.dumps(body.get('warnings'))[:300] if body.get('warnings') else ''}")
    print(f"namespaceId={ns}")
    return 1 if failed or status != 200 else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--draft", help="a sentence for the LLM to turn into a rule (printed, not stored)")
    parser.add_argument("--draft-class", help="the ontology class the drafted rule targets (e.g. Customer); "
                        "without it the draft comes back not enforceable (needs_target_class)")
    args = parser.parse_args()
    return register(NAMESPACE, RULES, args.draft, args.draft_class)


if __name__ == "__main__":
    sys.exit(main())
