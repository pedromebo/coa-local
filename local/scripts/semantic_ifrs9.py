"""The tuned semantic layer of the ifrs9 namespace: governed metrics with their business vocabulary.

register_ifrs9_extras.py --layer tuned registers these metrics instead of the five base ones.

How it is tuned without contaminating the evaluation
----------------------------------------------------
* golden.jsonl (golden_ifrs9.py) is the held-out test. No synonym, instruction or metric here is
  written from its questions, its answers or its failures.
* dev.jsonl (dev_ifrs9.py) is the tuning set: changes are made to fix failures seen there, and
  scored with eval_ifrs9.py --set dev.
* Every addition is general vocabulary or a definition a credit risk team would write anyway: the
  names IFRS 9 practitioners use for a figure, combined with the usual question framing. A phrase is
  never copied from a question; the vocabulary is expanded systematically (term x framing), so the
  dev questions are only a sample of what it covers.
* The golden set is run once per settled version to measure it, never to choose between versions.

Tier 1 matching (coa_serve/tier1/metric_resolver.py): a metric is picked when the question contains
its name or a synonym as a literal phrase, and every word left over is question scaffolding
(stopwords/en.py: "what", "total", "of", "in"...). A phrase nested inside a longer matched phrase of
another metric does not count as a second match. So synonyms are whole phrases, and the metric for a
narrower figure (stage 2 ECL) carries the longer phrases.

CHANGES lists each change with the dev failure that motivated it.
"""

from __future__ import annotations

from itertools import product

T = "public.exposure_snapshot"
LATEST = "reporting_date = (SELECT MAX(reporting_date) FROM public.exposure_snapshot)"
NUM = {1: ("1", "one"), 2: ("2", "two"), 3: ("3", "three")}

# Ways a portfolio-level figure is scoped in a question; "of" and "the" are scaffolding, the nouns are not.
SCOPES = ["", "of the portfolio", "of the book", "of the loan book", "of the bank", "portfolio", "book", "bank"]


def scoped(terms: list[str]) -> list[str]:
    """Each term alone, followed by a scope ("... of the portfolio") or preceded by one ("portfolio ...")."""
    out = []
    for term, scope in product(terms, SCOPES):
        if not scope:
            out.append(term)
        elif scope.startswith("of "):
            out.append(f"{term} {scope}")
        else:
            out.append(f"{scope} {term}")
    return list(dict.fromkeys(out))


def stage_phrases(nouns: list[str], stage: int) -> list[str]:
    """'stage 2 ECL', 'ECL in stage 2', 'ECL of stage two'... for each noun."""
    out = []
    for noun, n in product(nouns, NUM[stage]):
        out += [f"stage {n} {noun}", f"{noun} in stage {n}", f"{noun} of stage {n}", f"{noun} for stage {n}",
                f"{noun} at stage {n}"]
    return list(dict.fromkeys(out))


# The names of the probability-weighted ECL: accounting (IFRS 9 / IAS 39 legacy), risk and plain wording.
ECL_TERMS = [
    # No bare "ECL": it sits in many questions about one facility, where a match with words left over
    # would hand the question to SQL with the portfolio definition attached.
    "expected credit loss", "expected credit losses", "current ECL", "total ECL", "overall ECL", "portfolio ECL",
    "loss allowance", "loss allowances", "impairment allowance", "allowance for credit losses",
    "allowance for expected credit losses", "credit loss allowance", "IFRS 9 provision", "IFRS 9 provisions",
    "IFRS 9 allowance", "credit loss provision", "credit loss provisions", "provision for credit losses",
    "provisions for credit losses", "loan loss provision", "loan loss provisions", "loan loss reserve",
    "impairment provision", "impairment provisions", "total impairment", "impairment stock",
    "provisioned for expected credit losses", "provisioned for credit losses", "provision stock",
]
COVERAGE_TERMS = [
    "ECL coverage ratio", "ECL coverage", "coverage ratio", "ECL to EAD ratio", "ECL to EAD", "ECL/EAD",
    "ECL over EAD", "ECL as a share of EAD", "ECL as a percentage of EAD", "provision coverage",
    "provision coverage ratio", "impairment coverage", "impairment coverage ratio", "loss allowance coverage",
    "allowance coverage ratio", "coverage of ECL over exposure at default",
]
NPL_TERMS = [
    "NPL ratio", "NPE ratio", "non-performing loan ratio", "non-performing exposure ratio", "non-performing ratio",
    "credit-impaired ratio", "credit impaired ratio", "default ratio", "stage 3 ratio", "stage three ratio",
]
# "what share/fraction/... of the book is non-performing": these carry their own scope, so they are not scoped again.
NPL_SHARES = []
for share, scope, state in product(["share", "fraction", "proportion", "percentage"],
                                   ["the book", "the loan book", "the portfolio", "loans", "the loans"],
                                   ["non-performing", "credit-impaired", "credit impaired", "in default", "in stage 3"]):
    NPL_SHARES += [f"{share} of {scope} is {state}", f"{share} of {scope} that is {state}", f"{share} of {scope} are {state}"]
NPL_SHARES += [f"{share} of {state} loans" for share, state in product(["share", "fraction", "proportion", "percentage"],
                                                                     ["non-performing", "credit-impaired", "defaulted"])]

BY_STAGE_TERMS = []
for noun in ["ECL", "expected credit loss", "expected credit losses", "loss allowance", "provisions", "impairment"]:
    BY_STAGE_TERMS += [f"{noun} by stage", f"{noun} per stage", f"{noun} split across stages", f"{noun} split by stage",
                       f"{noun} across stages", f"{noun} breakdown by stage", f"breakdown of the {noun} by stage",
                       f"break down the {noun} by stage", f"split the {noun} by stage", f"{noun} by IFRS 9 stage",
                       f"stage breakdown of the {noun}", f"{noun} stage breakdown"]

COUNT_NOUNS = ["facilities", "loans", "exposures", "accounts", "contracts", "credit facilities"]


def count_phrases(stage: int) -> list[str]:
    out = []
    for noun, n in product(COUNT_NOUNS, NUM[stage]):
        out += [f"{noun} are in stage {n}", f"{noun} in stage {n}", f"stage {n} {noun}", f"{noun} are there in stage {n}",
                f"stage {n} {noun} are there", f"count of stage {n} {noun}", f"{noun} sit in stage {n}"]
    return list(dict.fromkeys(out))


STAGE_NAMES = {1: "performing (12-month ECL)", 2: "significant increase in credit risk (lifetime ECL)",
               3: "credit-impaired (lifetime ECL, in default)"}
INSTRUCTIONS = (
    "Reads public.exposure_snapshot at the latest reporting date (the most recent quarter end). ecl_amount is the "
    "probability-weighted ECL in EUR per facility; ead is exposure at default in EUR; stage is 1, 2 or 3. Ratios are "
    "fractions (0.0308 = 3.08%). Management overlays (public.management_overlay) are not included. For another "
    "reporting date, filter exposure_snapshot.reporting_date to that date instead of the latest one."
)


def metrics() -> list[tuple]:
    """The tuned metric list, in register_metrics.register's tuple format (with aiContext extras)."""
    out = [
        ("expected_credit_loss", "Probability-weighted IFRS 9 expected credit loss (loss allowance) of all facilities "
         "at the latest reporting date (facility level, before management overlays).",
         f"SELECT SUM(ecl_amount) AS expected_credit_loss FROM {T} WHERE {LATEST}", T, "ExposureSnapshot", "EUR",
         "decimal", scoped(ECL_TERMS), {"instructions": INSTRUCTIONS}),
        ("ecl_by_stage", "Expected credit loss per IFRS 9 stage at the latest reporting date.",
         f"SELECT stage, SUM(ecl_amount) AS ecl FROM {T} WHERE {LATEST} GROUP BY stage ORDER BY stage", T,
         "ExposureSnapshot", "EUR", "decimal", BY_STAGE_TERMS, {"instructions": INSTRUCTIONS}),
        ("ecl_coverage_ratio", "Expected credit loss divided by exposure at default at the latest reporting date.",
         f"SELECT SUM(ecl_amount) / SUM(ead) AS ecl_coverage_ratio FROM {T} WHERE {LATEST}", T, "ExposureSnapshot",
         None, "decimal", scoped(COVERAGE_TERMS), {"instructions": INSTRUCTIONS}),
        ("stage_2_facilities", "Number of facilities in stage 2 (significant increase in credit risk) at the latest "
         "reporting date.",
         f"SELECT COUNT(*) AS stage_2_facilities FROM {T} WHERE {LATEST} AND stage = 2", T, "ExposureSnapshot", None,
         "integer", count_phrases(2), {"instructions": INSTRUCTIONS}),
        ("npl_ratio", "Gross carrying amount of credit-impaired (stage 3) facilities over the total, at the latest "
         "reporting date.",
         f"SELECT SUM(outstanding_balance) FILTER (WHERE stage = 3) / SUM(outstanding_balance) AS npl_ratio FROM {T} "
         f"WHERE {LATEST}", T, "ExposureSnapshot", None, "decimal", scoped(NPL_TERMS) + list(dict.fromkeys(NPL_SHARES)),
         {"instructions": INSTRUCTIONS}),
    ]
    for stage in (1, 3):
        out.append((f"stage_{stage}_facilities", f"Number of facilities in stage {stage} ({STAGE_NAMES[stage]}) at the "
                    "latest reporting date.",
                    f"SELECT COUNT(*) AS stage_{stage}_facilities FROM {T} WHERE {LATEST} AND stage = {stage}", T,
                    "ExposureSnapshot", None, "integer", count_phrases(stage), {"instructions": INSTRUCTIONS}))
    for stage in (1, 2, 3):
        out.append((f"stage_{stage}_ecl", f"Expected credit loss of the stage {stage} facilities ({STAGE_NAMES[stage]}) "
                    "at the latest reporting date.",
                    f"SELECT SUM(ecl_amount) AS stage_{stage}_ecl FROM {T} WHERE {LATEST} AND stage = {stage}", T,
                    "ExposureSnapshot", "EUR", "decimal",
                    stage_phrases(["ECL", "expected credit loss", "loss allowance", "provisions", "impairment"], stage),
                    {"instructions": INSTRUCTIONS}))
    out.append(("total_ead", "Exposure at default of all facilities at the latest reporting date: outstanding balance "
                "plus 75% of the undrawn amount of revolving facilities.",
                f"SELECT SUM(ead) AS total_ead FROM {T} WHERE {LATEST}", T, "ExposureSnapshot", "EUR", "decimal",
                scoped(["EAD", "total EAD", "exposure at default", "total exposure at default", "credit exposure",
                        "total credit exposure"]), {"instructions": INSTRUCTIONS}))
    history = []
    for noun in ["ECL", "expected credit loss", "expected credit losses", "loss allowance", "provisions"]:
        history += [f"{noun} by reporting date", f"{noun} by quarter", f"{noun} per quarter", f"quarterly {noun}",
                    f"{noun} over time", f"{noun} history", f"history of the {noun}", f"{noun} trend",
                    f"evolution of the {noun}", f"{noun} time series", f"{noun} by quarter end",
                    f"{noun} at each quarter end", f"{noun} at each reporting date"]
    out.append(("ecl_by_reporting_date", "Expected credit loss of all facilities at every reporting date (quarter end), "
                "oldest first: the history behind the current ECL.",
                f"SELECT reporting_date, SUM(ecl_amount) AS ecl FROM {T} GROUP BY reporting_date ORDER BY reporting_date",
                T, "ExposureSnapshot", "EUR", "decimal", list(dict.fromkeys(history)),
                {"instructions": "One row per quarter end. The change between two dates is the difference of their rows; "
                                 "ecl_scenario_result holds unweighted per-scenario ECL and is not the total."}))
    npl_history = [f"{n} {h}" for n, h in product(["NPL ratio", "non-performing loan ratio", "NPE ratio"],
                                                  ["by quarter", "by reporting date", "over time", "history", "trend",
                                                   "per quarter", "at each quarter end"])]
    npl_history += [f"quarterly {n}" for n in ["NPL ratio", "non-performing loan ratio", "NPE ratio"]]
    out.append(("npl_ratio_by_reporting_date", "NPL ratio (stage 3 balance over total balance) at every reporting date.",
                f"SELECT reporting_date, SUM(outstanding_balance) FILTER (WHERE stage = 3) / SUM(outstanding_balance) "
                f"AS npl_ratio FROM {T} GROUP BY reporting_date ORDER BY reporting_date",
                T, "ExposureSnapshot", None, "decimal", npl_history,
                {"instructions": "One row per quarter end; ratios are fractions."}))
    scen = []
    for noun in ["macroeconomic scenarios", "macro scenarios", "economic scenarios", "IFRS 9 scenarios",
                 "forward-looking scenarios", "ECL scenarios"]:  # not bare "scenarios": too common in document questions
        scen += [noun, f"current {noun}", f"{noun} weights", f"weights of the {noun}", f"{noun} assumptions",
                 f"assumptions of the {noun}", f"probabilities of the {noun}", f"{noun} probabilities"]
    scen += ["scenario weights", "scenario weighting", "scenario assumptions", "scenario probabilities"]
    out.append(("macro_scenarios", "The forward-looking macroeconomic scenarios (baseline, upside, downside) of the latest "
                "reporting date: probability weight, PD multiplier, GDP growth, unemployment rate and house price change.",
                "SELECT scenario, weight, pd_multiplier, gdp_growth_pct, unemployment_rate_pct, house_price_change_pct "
                "FROM public.macro_scenario WHERE reporting_date = (SELECT MAX(reporting_date) FROM public.macro_scenario) "
                "ORDER BY scenario", "public.macro_scenario", "MacroScenario", None, "decimal", list(dict.fromkeys(scen)),
                {"instructions": "Scenario names are upper case (BASELINE, UPSIDE, DOWNSIDE). weight is a fraction (0.35 = 35%); "
                                 "gdp_growth_pct, unemployment_rate_pct and house_price_change_pct are percentages. Other "
                                 "reporting dates are in public.macro_scenario by reporting_date."}))
    return out


# What changed and why: (version, change, dev failure that motivated it).
CHANGES = [
    ("v1", "Business names of the ECL (loss allowance, IFRS 9 provision, impairment...) x scope (of the portfolio, book...)",
     "dev-M02, dev-M03, dev-M04: the figure was right or near, but via SQL"),
    ("v1", "Coverage, NPL and count metrics: synonyms for the usual names (ECL to EAD, NPE ratio, share of the book ...)",
     "dev-M05, dev-M06, dev-M07 .. dev-M10"),
    ("v1", "New metrics stage_1/2/3_ecl, stage_1/3_facilities and total_ead: a stage filter is a metric of its own",
     "dev-M12: 'stage 2 ECL' left 'stage 2' over and went to SQL"),
    ("v1", "Instructions on every metric: table, latest date, units, ratios as fractions, overlays excluded, other dates",
     "the SQL writer gets them with the metric definition when a question adds a scope (dev-M13, dev-M14)"),
    ("v2", "New metrics ecl_by_reporting_date and npl_ratio_by_reporting_date: the quarterly history as governed data",
     "dev-R01: the change in ECL between two dates was computed from the unweighted scenario table"),
    ("v2", "New metric macro_scenarios: the current scenarios with weight, PD multiplier and macro assumptions",
     "dev-X03: the downside GDP growth was looked up in the documents and declared missing"),
]
