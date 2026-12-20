"""Governed metrics and business rules (SHACL) for the ifrs9 namespace (phase 7).

Runs inside the compose network with the coa-api image, after register_ifrs9.py:
  docker run ... --entrypoint python coa-local-coa-api /scripts/register_ifrs9_extras.py

Reuses register_metrics.register and register_rules.register (phase 6). Every metric reads
the latest reporting date (MAX(reporting_date)), so "the ECL" means the current quarter.
Synonyms follow the tier-1 rules of register_metrics.py: each spans the whole phrase people
use and none is shared by two metrics ("ECL" alone would hit both the ECL and the coverage).

The rules are the data-quality limits of the bank's credit risk policy (section 7): LGD and
PD between 0 and 1, stage at most 3. The generator plants three exposures with an LGD above
100% (ticket DQ-311 in the Q3 2026 minutes), so Serve's shacl_validate flags them.
Never prints passwords or tokens.
"""

from __future__ import annotations

import argparse
import sys

import register_metrics
import semantic_ifrs9
import register_rules

NAMESPACE, SOURCE = "ifrs9", "IFRS9 credit risk"
LATEST = "reporting_date = (SELECT MAX(reporting_date) FROM public.exposure_snapshot)"
T = "public.exposure_snapshot"

# name, description, SQL, source table, ontology class, unit, return type, synonyms
METRICS = [
    ("expected_credit_loss", "Probability-weighted IFRS 9 expected credit loss of all facilities at the latest reporting date "
     "(facility level, before management overlays).",
     f"SELECT SUM(ecl_amount) AS expected_credit_loss FROM {T} WHERE {LATEST}", T, "ExposureSnapshot", "EUR", "decimal",
     ["expected credit loss", "total ECL", "loss allowance", "impairment allowance"]),
    ("ecl_by_stage", "Expected credit loss per IFRS 9 stage at the latest reporting date.",
     f"SELECT stage, SUM(ecl_amount) AS ecl FROM {T} WHERE {LATEST} GROUP BY stage ORDER BY stage", T, "ExposureSnapshot",
     "EUR", "decimal", ["ECL by stage", "ECL per stage", "expected credit loss by stage", "expected credit loss per stage"]),
    ("ecl_coverage_ratio", "Expected credit loss divided by exposure at default at the latest reporting date.",
     f"SELECT SUM(ecl_amount) / SUM(ead) AS ecl_coverage_ratio FROM {T} WHERE {LATEST}", T, "ExposureSnapshot", None,
     "decimal", ["ECL coverage ratio", "coverage ratio", "ECL coverage"]),
    ("stage_2_facilities", "Number of facilities in stage 2 (significant increase in credit risk) at the latest reporting date.",
     f"SELECT COUNT(*) AS stage_2_facilities FROM {T} WHERE {LATEST} AND stage = 2", T, "ExposureSnapshot", None, "integer",
     ["facilities are in stage 2", "facilities in stage 2", "stage 2 facilities", "stage 2 loans"]),
    ("npl_ratio", "Gross carrying amount of credit-impaired (stage 3) facilities over the total, at the latest reporting date.",
     f"SELECT SUM(outstanding_balance) FILTER (WHERE stage = 3) / SUM(outstanding_balance) AS npl_ratio FROM {T} WHERE {LATEST}",
     T, "ExposureSnapshot", None, "decimal", ["NPL ratio", "non-performing loan ratio", "credit-impaired ratio"]),
]

# name, description, class, property, constraint type, params
RULES = [
    ("LGD at most 100%", "Loss given default is a fraction of EAD and must not exceed 1 (credit risk policy, section 7).",
     "ExposureSnapshot", "exposureSnapshot_lgd", "range_max", {"max_inclusive": 1}),
    ("12-month PD at most 1", "A probability of default must not exceed 1 (credit risk policy, section 7).",
     "ExposureSnapshot", "exposureSnapshot_pd12m", "range_max", {"max_inclusive": 1}),
    ("12-month PD not negative", "A probability of default must not be negative (credit risk policy, section 7).",
     "ExposureSnapshot", "exposureSnapshot_pd12m", "range_min", {"min_inclusive": 0}),
    ("Stage at most 3", "The IFRS 9 stage is 1, 2 or 3.",
     "ExposureSnapshot", "exposureSnapshot_stage", "range_max", {"max_inclusive": 3}),
]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--layer", choices=["base", "tuned"], default="tuned",
                        help="base: the five metrics above; tuned: semantic_ifrs9.py (vocabulary tuned on the dev set)")
    args = parser.parse_args()
    failed = register_metrics.register(NAMESPACE, SOURCE, METRICS if args.layer == "base" else semantic_ifrs9.metrics())
    failed |= register_rules.register(NAMESPACE, RULES)
    return failed


if __name__ == "__main__":
    sys.exit(main())
