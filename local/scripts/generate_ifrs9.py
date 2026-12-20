"""Generates a synthetic IFRS 9 credit-risk dataset: tables plus documents that refer to them.

Everything is invented and reproducible (fixed seed): a fictional lender, "Aldervale Bank",
with retail, SME and corporate borrowers, followed over four quarter ends (2025-12-31 to
2026-09-30). Run it with any Python 3.10+, no packages needed:

  docker run --rm -v "${PWD}\\local:/w" -w /w python:3.12-slim python scripts/generate_ifrs9.py

and it writes data/ifrs9/ (git-ignored):

  ifrs9.sql           PostgreSQL schema and data (scripts/load-ifrs9.sh loads it)
  docs/**.md          documents: credit risk policy, ECL methodology, quarterly risk committee
                      minutes, credit agreements, watchlist and macro scenario reports
  questions.jsonl     questions with their expected answer (number, SQL or key terms) and the
                      document(s) that hold it
  manifest.json       file list with hashes, seed and the FIBO alignment of each table

The tables follow the bank's own rules, which the policy document states:

  stage 3  default: 90 or more days past due, or internal grade 10 (unlikely to pay)
  stage 2  significant increase in credit risk: 30+ days past due (backstop), a downgrade of
           3 or more grades since origination, forbearance, or the watchlist; a facility
           leaving stage 3 stays in stage 2 for one quarter (probation)
  stage 1  otherwise
  ECL      sum over the three macro scenarios of weight x PD x LGD x EAD, with the 12-month
           PD in stage 1, the lifetime PD in stage 2 and PD = 1 in stage 3

Two things are deliberately wrong and documented, so rules and answers can be tested:
three exposures on 2026-09-30 carry an LGD above 100% (a collateral valuation feed error the
risk committee minutes describe), and management overlays sit outside the facility-level ECL.

Tables carry COMMENT ON with the FIBO class they align with (IRIs checked against the
published FIBO RDF); FIBO has no class for default or covenants, so none is claimed for them.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import random
import shutil
from collections import defaultdict

SEED = 9
OUT = os.environ.get("IFRS9_OUT", "data/ifrs9")
BANK = "Aldervale Bank"
DATES = [dt.date(2025, 12, 31), dt.date(2026, 3, 31), dt.date(2026, 6, 30), dt.date(2026, 9, 30)]
QUARTER = {d: f"{d.year}-Q{(d.month - 1) // 3 + 1}" for d in DATES}
COMMITTEE = {d: f"RC-{QUARTER[d]}" for d in DATES}

FIBO = {
    "counterparty": "https://spec.edmcouncil.org/fibo/ontology/FND/Agreements/Contracts/Counterparty",
    "credit_facility": "https://spec.edmcouncil.org/fibo/ontology/FBC/DebtAndEquities/Debt/CreditFacility",
    "collateral": "https://spec.edmcouncil.org/fibo/ontology/FBC/DebtAndEquities/Debt/Collateral",
    "rating_history": "https://spec.edmcouncil.org/fibo/ontology/FBC/DebtAndEquities/CreditRatings/CreditRating",
}

# Internal master scale: grade -> 12-month PD (grade 10 = default).
PD_SCALE = {1: 0.0005, 2: 0.001, 3: 0.002, 4: 0.004, 5: 0.008, 6: 0.016, 7: 0.035, 8: 0.08, 9: 0.18, 10: 1.0}
LGD_BY_COLLATERAL = {"RESIDENTIAL_PROPERTY": 0.12, "COMMERCIAL_PROPERTY": 0.30, "GUARANTEE": 0.35}
LGD_UNSECURED = {"RETAIL": 0.60, "SME": 0.50, "CORPORATE": 0.45}
LGD_DEFAULT_ADDON = 0.10
CCF_REVOLVING = 0.75
SCENARIOS = {  # date -> (weights, PD multipliers, GDP growth %, unemployment %, house prices %)
    DATES[0]: {"BASELINE": (0.60, 1.0, 1.4, 6.1, 2.5), "UPSIDE": (0.20, 0.8, 2.3, 5.6, 4.8), "DOWNSIDE": (0.20, 1.5, -0.9, 7.4, -3.5)},
    DATES[1]: {"BASELINE": (0.55, 1.0, 1.2, 6.2, 1.9), "UPSIDE": (0.20, 0.8, 2.1, 5.7, 4.1), "DOWNSIDE": (0.25, 1.5, -1.2, 7.7, -4.6)},
    DATES[2]: {"BASELINE": (0.50, 1.0, 0.9, 6.4, 0.8), "UPSIDE": (0.20, 0.8, 1.9, 5.9, 3.2), "DOWNSIDE": (0.30, 1.6, -1.6, 8.1, -6.2)},
    DATES[3]: {"BASELINE": (0.50, 1.0, 0.7, 6.6, -0.4), "UPSIDE": (0.15, 0.8, 1.6, 6.0, 2.1), "DOWNSIDE": (0.35, 1.7, -2.1, 8.6, -8.3)},
}
OVERLAYS = [  # (id, date, segment, amount, rationale)
    ("OV-2026-02", DATES[2], "SME commercial real estate", 250000.00,
     "Commercial property prices fell faster than the downside scenario assumes; collateral values in the "
     "LGD model lag the market by about two quarters."),
    ("OV-2026-03", DATES[3], "SME commercial real estate", 400000.00,
     "The commercial property price decline continued (-8.3% house prices in the downside scenario, worse for "
     "offices); the overlay was raised until the Q4 2026 collateral revaluation reaches the LGD model."),
]
DQ_TICKET = "DQ-311"

rng = random.Random(SEED)

FIRST = ["Halden", "Brightmoor", "Corvane", "Eastgate", "Fenwick", "Glenrow", "Harbridge", "Ivel", "Kestrel",
         "Larchfield", "Marlow", "Northam", "Oakhurst", "Pellam", "Quarry", "Redmere", "Saltash", "Thornbury",
         "Upland", "Vexley", "Westerby", "Yarrow", "Ashcombe", "Birchley", "Calder", "Dunmore", "Elstow",
         "Farrowdale", "Greywell", "Hollins"]
SECOND = {
    "SME": ["Joinery", "Bakeries", "Dental Care", "Logistics", "Print Works", "Engineering", "Garden Centres",
            "Veterinary", "Hotels", "Builders", "Coffee Roasters", "Textiles", "Opticians", "Pharmacy"],
    "CORPORATE": ["Holdings", "Industries", "Shipping", "Foods", "Energy", "Retail Group", "Property Partners",
                  "Manufacturing", "Healthcare Group", "Telecom"],
}
SECTORS = {
    "Joinery": "C16 Wood products", "Bakeries": "C10 Food products", "Dental Care": "Q86 Health",
    "Logistics": "H49 Land transport", "Print Works": "C18 Printing", "Engineering": "C28 Machinery",
    "Garden Centres": "G47 Retail trade", "Veterinary": "M75 Veterinary", "Hotels": "I55 Accommodation",
    "Builders": "F41 Construction of buildings", "Coffee Roasters": "C10 Food products", "Textiles": "C13 Textiles",
    "Opticians": "G47 Retail trade", "Pharmacy": "G47 Retail trade", "Holdings": "K64 Financial holdings",
    "Industries": "C25 Metal products", "Shipping": "H50 Water transport", "Foods": "C10 Food products",
    "Energy": "D35 Electricity and gas", "Retail Group": "G47 Retail trade",
    "Property Partners": "L68 Real estate", "Manufacturing": "C28 Machinery", "Healthcare Group": "Q86 Health",
    "Telecom": "J61 Telecommunications",
}
COUNTRIES = ["ES", "ES", "ES", "PT", "FR", "IE"]


def money(x: float) -> float:
    return round(x + 1e-9, 2)


def years(a: dt.date, b: dt.date) -> float:
    return (b - a).days / 365.25


def add_years(d: dt.date, n: int) -> dt.date:
    try:
        return d.replace(year=d.year + n)
    except ValueError:
        return d.replace(year=d.year + n, day=28)


def rand_date(a: dt.date, b: dt.date) -> dt.date:
    return a + dt.timedelta(days=rng.randrange((b - a).days))


# -- Counterparties and facilities ------------------------------------------------------------------
counterparties, facilities, collateral = [], [], []
used_names: set[str] = set()


def company_name(segment: str) -> tuple[str, str]:
    while True:
        second = rng.choice(SECOND[segment])
        suffix = "Ltd" if segment == "SME" else rng.choice(["plc", "Group plc", "S.A."])
        name = f"{rng.choice(FIRST)} {second} {suffix}"
        if name not in used_names:
            used_names.add(name)
            return name, SECTORS[second]


plan = [("RETAIL", 180), ("SME", 80), ("CORPORATE", 40)]
cp_no, fac_no, col_no = 0, 1000, 0
for segment, count in plan:
    for _ in range(count):
        cp_no += 1
        cp_id = f"CP-{cp_no:04d}"
        if segment == "RETAIL":
            name, sector = f"Retail customer {cp_id}", None
        else:
            name, sector = company_name(segment)
        counterparties.append({"counterparty_id": cp_id, "legal_name": name, "counterparty_type": segment,
                               "country_code": rng.choice(COUNTRIES), "sector": sector,
                               "customer_since": rand_date(dt.date(2008, 1, 1), dt.date(2019, 12, 31))})
        n_fac = 1 if rng.random() < 0.7 else 2
        for k in range(n_fac):
            fac_no += 1
            fid = f"F-{fac_no}"
            if segment == "RETAIL":
                product = "MORTGAGE" if (k == 0 and rng.random() < 0.6) else "CONSUMER_LOAN"
            elif segment == "SME":
                product = rng.choice(["SME_TERM_LOAN", "SME_TERM_LOAN", "REVOLVING_CREDIT"])
            else:
                product = rng.choice(["CORPORATE_TERM_LOAN", "CORPORATE_TERM_LOAN", "REVOLVING_CREDIT"])
            orig = rand_date(dt.date(2018, 1, 1), dt.date(2025, 9, 30))
            term, amount = {
                "MORTGAGE": (rng.choice([20, 25, 30]), rng.uniform(80e3, 600e3)),
                "CONSUMER_LOAN": (rng.choice([3, 5, 7]), rng.uniform(5e3, 40e3)),
                "SME_TERM_LOAN": (rng.choice([5, 7, 10]), rng.uniform(50e3, 2e6)),
                "CORPORATE_TERM_LOAN": (rng.choice([7, 10]), rng.uniform(2e6, 50e6)),
                "REVOLVING_CREDIT": (rng.choice([3, 5]) if segment == "SME" else 5,
                                     rng.uniform(100e3, 1e6) if segment == "SME" else rng.uniform(5e6, 50e6)),
            }[product]
            maturity = add_years(orig, term)
            if maturity <= dt.date(2027, 3, 31):  # keep every facility alive through 2026-09-30
                maturity = add_years(orig, term + 5)
            grade = {"MORTGAGE": (2, 5), "CONSUMER_LOAN": (3, 6), "SME_TERM_LOAN": (3, 7),
                     "CORPORATE_TERM_LOAN": (2, 6), "REVOLVING_CREDIT": (3, 7) if segment == "SME" else (2, 6)}[product]
            rate = {"MORTGAGE": 2.1, "CONSUMER_LOAN": 6.5, "SME_TERM_LOAN": 4.4, "CORPORATE_TERM_LOAN": 3.2,
                    "REVOLVING_CREDIT": 4.0}[product] + rng.uniform(-0.6, 1.8)
            fac = {"facility_id": fid, "counterparty_id": cp_id, "product_type": product, "currency": "EUR",
                   "origination_date": orig, "maturity_date": maturity, "committed_amount": money(amount),
                   "interest_rate_pct": round(rate, 2), "rate_type": rng.choice(["FIXED", "FLOATING"]),
                   "origination_grade": rng.randint(*grade), "segment": segment}
            facilities.append(fac)
            ctype = None
            if product == "MORTGAGE":
                ctype = "RESIDENTIAL_PROPERTY"
            elif product == "SME_TERM_LOAN" and rng.random() < 0.5:
                ctype = "COMMERCIAL_PROPERTY"
            elif segment == "CORPORATE" and rng.random() < 0.4:
                ctype = rng.choice(["COMMERCIAL_PROPERTY", "GUARANTEE"])
            fac["collateral_type"] = ctype
            if ctype:
                col_no += 1
                collateral.append({"collateral_id": f"COL-{col_no:04d}", "facility_id": fid, "collateral_type": ctype,
                                   "valuation_amount": money(amount * rng.uniform(1.1, 2.0)),
                                   "valuation_date": rand_date(orig, min(DATES[0], add_years(orig, 3)))})

cp_by_id = {c["counterparty_id"]: c for c in counterparties}

# -- Quarterly evolution ----------------------------------------------------------------------------
ratings, snapshots, transfers, scenario_results = [], [], [], []
state = {f["facility_id"]: {"grade": f["origination_grade"], "stage": 1, "forborne": False, "forborne_since": None,
                            "probation": False} for f in facilities}
for f in facilities:
    ratings.append({"counterparty_id": f["counterparty_id"], "facility_id": f["facility_id"],
                    "rating_date": f["origination_date"], "rating_grade": f["origination_grade"],
                    "reason": "ORIGINATION"})

FORCED = {}  # a few hand-picked storylines so the minutes have something to discuss
# origination grade 5 or better, so a forced downgrade of 3-4 grades stays below grade 10
corporate_ids = [f["facility_id"] for f in facilities if f["segment"] != "RETAIL" and f["origination_grade"] <= 5]
picks = rng.sample(corporate_ids, 8)
FORCED[(picks[0], DATES[3])] = {"grade_delta": 3}               # downgrade -> stage 2
FORCED[(picks[1], DATES[3])] = {"dpd": 41}                      # 30 dpd backstop -> stage 2
FORCED[(picks[2], DATES[3])] = {"forbear": True}                # forbearance -> stage 2
FORCED[(picks[3], DATES[2])] = {"dpd": 97}                      # default in Q2 ...
FORCED[(picks[3], DATES[3])] = {"dpd": 0, "cure": True}         # ... cured in Q3 (probation, stage 2)
FORCED[(picks[4], DATES[3])] = {"dpd": 112}                     # default in Q3 -> stage 3
FORCED[(picks[5], DATES[1])] = {"grade_delta": 4}               # downgrade in Q1 ...
FORCED[(picks[5], DATES[3])] = {"grade_delta": -4}              # ... upgraded back in Q3 -> stage 1
FORCED[(picks[6], DATES[2])] = {"watch": True}                  # watchlist in Q2

dq_facilities: list[str] = []
for d in DATES:
    for f in facilities:
        fid, s = f["facility_id"], state[f["facility_id"]]
        forced = FORCED.get((fid, d), {})
        pinned = fid in picks  # storyline facilities move only when FORCED says so
        prev_stage = s["stage"]
        # rating migration
        if "grade_delta" in forced:
            s["grade"] = max(1, min(9, s["grade"] + forced["grade_delta"]))
            delta_reason = "DOWNGRADE" if forced["grade_delta"] > 0 else "UPGRADE"
        elif pinned:
            delta_reason = None
        elif s["grade"] == 10:
            delta_reason = None
            if forced.get("cure") or rng.random() < 0.12:
                s["grade"], delta_reason = 8, "UPGRADE"
        else:
            r = rng.random()
            move = 0 if r < 0.80 else 1 if r < 0.88 else -1 if r < 0.955 else 2 if r < 0.985 else 3 if r < 0.996 else 99
            if move == 99:
                s["grade"], delta_reason = 10, "DEFAULT"
            elif move:
                new = max(1, min(9, s["grade"] + move))
                delta_reason = None if new == s["grade"] else ("DOWNGRADE" if new > s["grade"] else "UPGRADE")
                s["grade"] = new
            else:
                delta_reason = None
        # days past due
        if "dpd" in forced:
            dpd = forced["dpd"]
        elif pinned:
            dpd = 0
        elif s["grade"] == 10:
            dpd = rng.randint(90, 210)
        else:
            stress = 4 if s["grade"] >= 7 else 1
            r = rng.random()
            dpd = 0 if r > 0.06 * stress else rng.randint(1, 29) if r > 0.015 * stress else \
                rng.randint(30, 59) if r > 0.005 * stress else rng.randint(60, 89) if r > 0.002 * stress else rng.randint(90, 150)
        if dpd >= 90 and s["grade"] != 10:
            s["grade"], delta_reason = 10, "DEFAULT"
        if forced.get("cure") and s["grade"] == 10:
            s["grade"], delta_reason = 8, "UPGRADE"
        if delta_reason:
            ratings.append({"counterparty_id": f["counterparty_id"], "facility_id": fid, "rating_date": d,
                            "rating_grade": s["grade"], "reason": delta_reason})
        # forbearance and watchlist
        if forced.get("forbear") or (not pinned and not s["forborne"] and s["grade"] >= 6 and s["grade"] < 10 and rng.random() < 0.03):
            s["forborne"], s["forborne_since"] = True, d
        elif not pinned and s["forborne"] and s["forborne_since"] and years(s["forborne_since"], d) >= 0.74 and dpd == 0 and rng.random() < 0.5:
            s["forborne"] = False
        watch = bool(forced.get("watch")) or (not pinned and 7 <= s["grade"] <= 9 and rng.random() < 0.4)
        # staging (policy CRP-2025, section 4)
        default = dpd >= 90 or s["grade"] == 10
        downgrade = s["grade"] - f["origination_grade"]
        if default:
            stage, trigger = 3, ("DPD_90" if dpd >= 90 else "UNLIKELY_TO_PAY")
        elif prev_stage == 3:
            stage, trigger = 2, "CURE_PROBATION"
        elif dpd >= 30:
            stage, trigger = 2, "DPD_30"
        elif downgrade >= 3:
            stage, trigger = 2, "RATING_DOWNGRADE"
        elif s["forborne"]:
            stage, trigger = 2, "FORBEARANCE"
        elif watch:
            stage, trigger = 2, "WATCHLIST"
        else:
            stage, trigger = 1, "SICR_REVERSAL"
        if stage != prev_stage:
            transfers.append({"facility_id": fid, "reporting_date": d, "from_stage": prev_stage, "to_stage": stage,
                              "trigger": trigger, "committee_reference": COMMITTEE[d], "days_past_due": dpd,
                              "rating_grade": s["grade"], "origination_grade": f["origination_grade"]})
        s["stage"] = stage
        # exposure
        product = f["product_type"]
        if product == "REVOLVING_CREDIT":
            util = min(1.0, rng.uniform(0.3, 0.8) + (0.15 if stage > 1 else 0))
            outstanding = f["committed_amount"] * util
            undrawn = f["committed_amount"] - outstanding
        else:
            life = years(f["origination_date"], f["maturity_date"])
            left = max(0.0, years(d, f["maturity_date"]))
            outstanding = f["committed_amount"] * (left / life) if d >= f["origination_date"] else f["committed_amount"]
            undrawn = 0.0
        outstanding, undrawn = money(outstanding), money(undrawn)
        ead = money(outstanding + CCF_REVOLVING * undrawn)
        lgd = LGD_BY_COLLATERAL.get(f["collateral_type"], LGD_UNSECURED[f["segment"]])
        if stage == 3:
            lgd = min(1.0, lgd + LGD_DEFAULT_ADDON)
        pd12 = PD_SCALE[s["grade"]]
        horizon = min(max(years(d, f["maturity_date"]), 1.0), 10.0)
        pd_life = 1.0 if s["grade"] == 10 else 1 - (1 - pd12) ** horizon
        snapshots.append({"facility_id": fid, "reporting_date": d, "outstanding_balance": outstanding,
                          "undrawn_amount": undrawn, "ead": ead, "days_past_due": dpd, "rating_grade": s["grade"],
                          "pd_12m": round(pd12, 6), "pd_lifetime": round(pd_life, 6), "lgd": round(lgd, 4),
                          "stage": stage, "is_forborne": s["forborne"], "is_watchlist": watch, "is_default": default,
                          "ecl_amount": 0.0})

# Collateral valuation feed error (documented in RC-2026-Q3): three stage 1/2 exposures secured on
# commercial property get an LGD above 100% on 2026-09-30.
cre = [x for x in snapshots if x["reporting_date"] == DATES[3] and x["stage"] < 3
       and next(f for f in facilities if f["facility_id"] == x["facility_id"])["collateral_type"] == "COMMERCIAL_PROPERTY"]
for x, bad in zip(rng.sample(cre, 3), (1.05, 1.08, 1.12)):
    x["lgd"] = bad
    dq_facilities.append(x["facility_id"])
dq_facilities.sort()

# ECL per scenario and probability-weighted
for x in snapshots:
    d = x["reporting_date"]
    total = 0.0
    for name, (w, mult, *_rest) in SCENARIOS[d].items():
        pd = 1.0 if x["stage"] == 3 else min(1.0, (x["pd_12m"] if x["stage"] == 1 else x["pd_lifetime"]) * mult)
        ecl = money(pd * x["lgd"] * x["ead"])
        scenario_results.append({"facility_id": x["facility_id"], "reporting_date": d, "scenario": name,
                                 "pd_applied": round(pd, 6), "ecl_amount": ecl})
        total += w * ecl
    x["ecl_amount"] = money(total)

fac_by_id = {f["facility_id"]: f for f in facilities}
snap = {(x["facility_id"], x["reporting_date"]): x for x in snapshots}


# -- SQL ---------------------------------------------------------------------------------------------
def lit(v) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, dt.date):
        return f"DATE '{v.isoformat()}'"
    return "'" + str(v).replace("'", "''") + "'"


def inserts(table: str, cols: list[str], rows: list[dict]) -> str:
    out = []
    for i in range(0, len(rows), 500):
        values = ",\n".join("(" + ", ".join(lit(r[c]) for c in cols) + ")" for r in rows[i:i + 500])
        out.append(f"INSERT INTO {table} ({', '.join(cols)}) VALUES\n{values};")
    return "\n".join(out)


SCHEMA = f"""
-- Synthetic IFRS 9 dataset of {BANK} (generated by scripts/generate_ifrs9.py, seed {SEED}). Fictional data.
CREATE TABLE counterparty (
  counterparty_id   varchar(10) PRIMARY KEY,
  legal_name        varchar(120) NOT NULL,
  counterparty_type varchar(12) NOT NULL CHECK (counterparty_type IN ('RETAIL','SME','CORPORATE')),
  country_code      char(2) NOT NULL,
  sector            varchar(60),
  customer_since    date NOT NULL
);
CREATE TABLE credit_facility (
  facility_id        varchar(10) PRIMARY KEY,
  counterparty_id    varchar(10) NOT NULL REFERENCES counterparty,
  product_type       varchar(24) NOT NULL,
  currency           char(3) NOT NULL,
  origination_date   date NOT NULL,
  maturity_date      date NOT NULL,
  committed_amount   numeric(16,2) NOT NULL,
  interest_rate_pct  numeric(6,2) NOT NULL,
  rate_type          varchar(10) NOT NULL,
  origination_grade  smallint NOT NULL
);
CREATE TABLE collateral (
  collateral_id     varchar(10) PRIMARY KEY,
  facility_id       varchar(10) NOT NULL REFERENCES credit_facility,
  collateral_type   varchar(24) NOT NULL,
  valuation_amount  numeric(16,2) NOT NULL,
  valuation_date    date NOT NULL
);
CREATE TABLE rating_history (
  rating_id        serial PRIMARY KEY,
  counterparty_id  varchar(10) NOT NULL REFERENCES counterparty,
  facility_id      varchar(10) NOT NULL REFERENCES credit_facility,
  rating_date      date NOT NULL,
  rating_grade     smallint NOT NULL,
  reason           varchar(16) NOT NULL
);
CREATE TABLE macro_scenario (
  reporting_date              date NOT NULL,
  scenario                    varchar(10) NOT NULL,
  weight                      numeric(4,2) NOT NULL,
  pd_multiplier               numeric(4,2) NOT NULL,
  gdp_growth_pct              numeric(5,2) NOT NULL,
  unemployment_rate_pct       numeric(5,2) NOT NULL,
  house_price_change_pct      numeric(5,2) NOT NULL,
  PRIMARY KEY (reporting_date, scenario)
);
CREATE TABLE exposure_snapshot (
  facility_id          varchar(10) NOT NULL REFERENCES credit_facility,
  reporting_date       date NOT NULL,
  outstanding_balance  numeric(16,2) NOT NULL,
  undrawn_amount       numeric(16,2) NOT NULL,
  ead                  numeric(16,2) NOT NULL,
  days_past_due        integer NOT NULL,
  rating_grade         smallint NOT NULL,
  pd_12m               numeric(8,6) NOT NULL,
  pd_lifetime          numeric(8,6) NOT NULL,
  lgd                  numeric(6,4) NOT NULL,
  stage                smallint NOT NULL,
  is_forborne          boolean NOT NULL,
  is_watchlist         boolean NOT NULL,
  is_default           boolean NOT NULL,
  ecl_amount           numeric(16,2) NOT NULL,
  PRIMARY KEY (facility_id, reporting_date)
);
CREATE TABLE ecl_scenario_result (
  facility_id     varchar(10) NOT NULL,
  reporting_date  date NOT NULL,
  scenario        varchar(10) NOT NULL,
  pd_applied      numeric(8,6) NOT NULL,
  ecl_amount      numeric(16,2) NOT NULL,
  PRIMARY KEY (facility_id, reporting_date, scenario),
  FOREIGN KEY (facility_id, reporting_date) REFERENCES exposure_snapshot,
  FOREIGN KEY (reporting_date, scenario) REFERENCES macro_scenario
);
CREATE TABLE stage_transfer (
  transfer_id          serial PRIMARY KEY,
  facility_id          varchar(10) NOT NULL REFERENCES credit_facility,
  reporting_date       date NOT NULL,
  from_stage           smallint NOT NULL,
  to_stage             smallint NOT NULL,
  trigger              varchar(20) NOT NULL,
  committee_reference  varchar(12) NOT NULL
);
CREATE TABLE management_overlay (
  overlay_id           varchar(12) PRIMARY KEY,
  reporting_date       date NOT NULL,
  segment              varchar(60) NOT NULL,
  amount               numeric(16,2) NOT NULL,
  rationale            text NOT NULL,
  committee_reference  varchar(12) NOT NULL
);
COMMENT ON TABLE counterparty IS 'Borrowers of {BANK}: retail customers, SMEs and corporates. FIBO: {FIBO["counterparty"]} (in the borrower role, FIBO Debt/Borrower).';
COMMENT ON TABLE credit_facility IS 'Loans and revolving credit lines granted by {BANK} (the lender). FIBO: {FIBO["credit_facility"]}; term loans are FIBO LOAN/LoansGeneral/Loans/Loan.';
COMMENT ON TABLE collateral IS 'Collateral securing a credit facility: residential or commercial property, or a guarantee. FIBO: {FIBO["collateral"]}.';
COMMENT ON TABLE rating_history IS 'Internal credit rating of the borrower per facility over time; grade 1 (best) to 10 (default). FIBO: {FIBO["rating_history"]}.';
COMMENT ON TABLE macro_scenario IS 'IFRS 9 forward-looking macroeconomic scenarios per reporting date, with their probability weight and the PD multiplier applied.';
COMMENT ON TABLE exposure_snapshot IS 'Quarter-end IFRS 9 position of each facility: balance, EAD, days past due, PD, LGD, impairment stage (1, 2, 3) and probability-weighted expected credit loss (ECL).';
COMMENT ON TABLE ecl_scenario_result IS 'Expected credit loss of each facility under each macroeconomic scenario before weighting.';
COMMENT ON TABLE stage_transfer IS 'Movements of a facility between IFRS 9 stages, with the trigger and the risk committee that reviewed them.';
COMMENT ON TABLE management_overlay IS 'Post-model adjustments to ECL approved by the risk committee, outside the facility-level ECL.';
COMMENT ON COLUMN exposure_snapshot.stage IS 'IFRS 9 impairment stage: 1 performing, 2 significant increase in credit risk, 3 credit-impaired (default).';
COMMENT ON COLUMN exposure_snapshot.ead IS 'Exposure at default: outstanding balance plus 75% of the undrawn amount of revolving facilities.';
COMMENT ON COLUMN exposure_snapshot.lgd IS 'Loss given default as a fraction of EAD.';
COMMENT ON COLUMN exposure_snapshot.ecl_amount IS 'Probability-weighted expected credit loss in EUR.';
COMMENT ON COLUMN exposure_snapshot.pd_12m IS '12-month probability of default from the internal master scale.';
COMMENT ON COLUMN exposure_snapshot.pd_lifetime IS 'Lifetime probability of default over the remaining term (capped at 10 years).';
COMMENT ON COLUMN stage_transfer.trigger IS 'DPD_90, UNLIKELY_TO_PAY, DPD_30, RATING_DOWNGRADE, FORBEARANCE, WATCHLIST, CURE_PROBATION or SICR_REVERSAL.';
"""

macro_rows = [{"reporting_date": d, "scenario": n, "weight": v[0], "pd_multiplier": v[1], "gdp_growth_pct": v[2],
               "unemployment_rate_pct": v[3], "house_price_change_pct": v[4]} for d in DATES for n, v in SCENARIOS[d].items()]
overlay_rows = [{"overlay_id": o[0], "reporting_date": o[1], "segment": o[2], "amount": o[3], "rationale": o[4],
                 "committee_reference": COMMITTEE[o[1]]} for o in OVERLAYS]
sql = "\n".join([
    SCHEMA,
    inserts("counterparty", ["counterparty_id", "legal_name", "counterparty_type", "country_code", "sector", "customer_since"], counterparties),
    inserts("credit_facility", ["facility_id", "counterparty_id", "product_type", "currency", "origination_date", "maturity_date",
                                "committed_amount", "interest_rate_pct", "rate_type", "origination_grade"], facilities),
    inserts("collateral", ["collateral_id", "facility_id", "collateral_type", "valuation_amount", "valuation_date"], collateral),
    inserts("rating_history", ["counterparty_id", "facility_id", "rating_date", "rating_grade", "reason"], ratings),
    inserts("macro_scenario", list(macro_rows[0]), macro_rows),
    inserts("exposure_snapshot", ["facility_id", "reporting_date", "outstanding_balance", "undrawn_amount", "ead", "days_past_due",
                                  "rating_grade", "pd_12m", "pd_lifetime", "lgd", "stage", "is_forborne", "is_watchlist",
                                  "is_default", "ecl_amount"], snapshots),
    inserts("ecl_scenario_result", ["facility_id", "reporting_date", "scenario", "pd_applied", "ecl_amount"], scenario_results),
    inserts("stage_transfer", ["facility_id", "reporting_date", "from_stage", "to_stage", "trigger", "committee_reference"], transfers),
    inserts("management_overlay", list(overlay_rows[0]), overlay_rows),
    "ANALYZE;",
])


# -- Figures used by the documents -------------------------------------------------------------------
def at(d: dt.date) -> list[dict]:
    return [x for x in snapshots if x["reporting_date"] == d]


def by_stage(d: dt.date) -> dict[int, dict]:
    out = {s: {"n": 0, "gross": 0.0, "ead": 0.0, "ecl": 0.0} for s in (1, 2, 3)}
    for x in at(d):
        o = out[x["stage"]]
        o["n"] += 1
        o["gross"] += x["outstanding_balance"]
        o["ead"] += x["ead"]
        o["ecl"] += x["ecl_amount"]
    return out


def eur(x: float) -> str:
    return f"EUR {x:,.2f}"


def eur_m(x: float) -> str:
    return f"EUR {x / 1e6:,.2f} million"


def pct(x: float, nd: int = 2) -> str:
    return f"{x * 100:.{nd}f}%"


TRIGGER_TEXT = {
    "DPD_30": "payments became {dpd} days past due, which breaches the 30 days past due backstop",
    "DPD_90": "payments reached {dpd} days past due, so the facility is in default under the 90 days past due rule",
    "UNLIKELY_TO_PAY": "the borrower was rated grade 10 (unlikely to pay) after a review of its financial position",
    "RATING_DOWNGRADE": "the internal rating fell from grade {og} at origination to grade {g}, a downgrade of {notches} grades",
    "FORBEARANCE": "the bank granted forbearance (a restructuring of the repayment schedule because of financial difficulty)",
    "WATCHLIST": "the borrower was placed on the watchlist after an early-warning review",
    "CURE_PROBATION": "the borrower cured the default (no amounts past due) and enters the one-quarter probation period in stage 2",
    "SICR_REVERSAL": "the stage 2 triggers no longer apply (rating at grade {g}, {dpd} days past due), so the facility returns to stage 1",
}


def narrate(t: dict) -> str:
    return TRIGGER_TEXT[t["trigger"]].format(dpd=t["days_past_due"], og=t["origination_grade"], g=t["rating_grade"],
                                             notches=t["rating_grade"] - t["origination_grade"])


def notable(d: dt.date, limit: int = 9) -> list[dict]:
    """Stage transfers the committee discusses: the forced storylines first, then the largest by EAD."""
    ts = [t for t in transfers if t["reporting_date"] == d and fac_by_id[t["facility_id"]]["segment"] != "RETAIL"]
    forced = [t for t in ts if (t["facility_id"], d) in FORCED or t["facility_id"] in picks]
    rest = sorted((t for t in ts if t not in forced), key=lambda t: -snap[(t["facility_id"], d)]["ead"])
    return (forced + rest)[:limit]


docs: dict[str, str] = {}

docs["policies/credit-risk-policy-crp-2025.md"] = f"""# {BANK} — Credit Risk Policy (CRP-2025, version 3)

Approved by the Board Risk Committee on 2025-11-20. Owner: Chief Risk Officer. Applies to all lending
of {BANK}: retail mortgages and consumer loans, SME term loans and revolving credit, and corporate
term loans and revolving credit.

## 1. Purpose

This policy sets how {BANK} measures impairment under IFRS 9 *Financial Instruments*: how a
credit facility is allocated to stage 1, 2 or 3 and how the expected credit loss (ECL) is calculated.
It follows the EBA Guidelines on credit risk management practices and accounting for expected
credit losses (EBA/GL/2017/06).

## 2. Internal rating scale

Every borrower carries an internal grade from 1 (lowest risk) to 9, and grade 10 for borrowers in
default. The grade assigned when the facility is granted is the *origination grade* and is kept for
the life of the facility. Grades are reviewed at least once a year and whenever an early-warning
indicator is triggered.

## 3. Definition of default

A facility is in default (credit-impaired) when either:

- any material amount is **90 days or more past due**; or
- the borrower is assessed as **unlikely to pay** its obligations in full without realisation of
  collateral, which the bank records by assigning internal grade 10.

## 4. Stage allocation

The stage of every facility is assessed at each quarter end:

| Stage | Condition |
|---|---|
| Stage 3 | The facility is in default (section 3). |
| Stage 2 | A significant increase in credit risk (SICR) since initial recognition, when any of the triggers in 4.1 applies. |
| Stage 1 | All other facilities (performing). |

### 4.1 Significant increase in credit risk (SICR)

A facility moves to stage 2 when any of the following applies:

1. **30 days past due backstop**: any amount 30 days or more past due (the rebuttable presumption
   of IFRS 9 paragraph 5.5.11, which {BANK} does not rebut);
2. **Rating downgrade**: the current internal grade is **3 or more grades worse** than the
   origination grade;
3. **Forbearance**: the bank has granted a concession to a borrower in financial difficulty;
4. **Watchlist**: the borrower is on the credit watchlist maintained by Credit Risk Monitoring.

### 4.2 Cure and probation

A facility that leaves default does not return directly to stage 1: it stays in **stage 2 for a
probation period of one quarter**, and moves to stage 1 only when no stage 2 trigger applies at the
following quarter end. A facility in stage 2 returns to stage 1 as soon as none of the triggers in 4.1
applies (SICR reversal), except during probation.

## 5. Measurement of expected credit losses

- Stage 1: **12-month ECL**, using the 12-month probability of default (PD).
- Stage 2: **lifetime ECL**, using the lifetime PD over the remaining contractual term, capped at
  ten years.
- Stage 3: lifetime ECL with PD = 100%; the loss given default (LGD) is increased by 10 percentage
  points for defaulted exposures.

ECL is the probability-weighted average of the losses under three forward-looking macroeconomic
scenarios — baseline, upside and downside — with weights approved each quarter by the Risk
Committee:

    ECL = sum over scenarios (weight x PD x LGD x EAD)

Exposure at default (EAD) is the outstanding balance plus a credit conversion factor of **75%**
applied to the undrawn part of revolving facilities. Term loans have no undrawn amount.

## 6. Management overlays

Where the models do not capture a known risk, the Risk Committee may approve a post-model
adjustment (management overlay) for a portfolio segment. Overlays are recorded separately from the
facility-level ECL, reviewed every quarter and released when the model captures the risk.

## 7. Data quality

Model inputs must pass the data-quality controls of the Risk Data Office. In particular, **PD and LGD
must lie between 0 and 1**, and the stage must be 1, 2 or 3. Breaches are raised as data-quality
tickets and reported to the next Risk Committee.

## 8. Governance

The Risk Committee meets after each quarter end (reference RC-YYYY-Qn), reviews stage transfers of SME
and corporate facilities, approves scenario weights and overlays, and minutes its decisions.
"""

docs["methodology/ecl-methodology-note.md"] = f"""# {BANK} — IFRS 9 ECL Methodology Note (MN-2025-07)

Prepared by Credit Risk Modelling. Complements the Credit Risk Policy CRP-2025.

## PD master scale

| Grade | 12-month PD |
|---|---|
""" + "\n".join(f"| {g} | {pct(p, 2) if p < 1 else '100% (default)'} |" for g, p in PD_SCALE.items()) + f"""

Lifetime PD = 1 - (1 - PD12)^T, where T is the remaining term in years, at least 1 and at most 10.

## LGD

| Exposure | LGD |
|---|---|
| Secured on residential property | {pct(LGD_BY_COLLATERAL['RESIDENTIAL_PROPERTY'], 0)} |
| Secured on commercial property | {pct(LGD_BY_COLLATERAL['COMMERCIAL_PROPERTY'], 0)} |
| Guaranteed | {pct(LGD_BY_COLLATERAL['GUARANTEE'], 0)} |
| Unsecured retail | {pct(LGD_UNSECURED['RETAIL'], 0)} |
| Unsecured SME | {pct(LGD_UNSECURED['SME'], 0)} |
| Unsecured corporate | {pct(LGD_UNSECURED['CORPORATE'], 0)} |

Defaulted exposures (stage 3) add {LGD_DEFAULT_ADDON * 100:.0f} percentage points, capped at 100%.

## EAD

Outstanding balance plus a {CCF_REVOLVING * 100:.0f}% credit conversion factor on the undrawn amount of revolving credit.

## Forward-looking information

Each scenario scales the PD with a multiplier (baseline 1.0, upside 0.8, downside 1.5 to 1.7 depending
on the quarter). The scenario weights and multipliers of each quarter are in the macroeconomic scenario
report and in the Risk Committee minutes.
"""

for d in DATES:
    st = by_stage(d)
    tot_ecl = sum(v["ecl"] for v in st.values())
    tot_ead = sum(v["ead"] for v in st.values())
    tot_gross = sum(v["gross"] for v in st.values())
    sc = SCENARIOS[d]
    ov = [o for o in OVERLAYS if o[1] == d]
    moves = [t for t in transfers if t["reporting_date"] == d]
    counts = defaultdict(int)
    for t in moves:
        counts[(t["from_stage"], t["to_stage"])] += 1
    lines = [f"# {BANK} — Risk Committee minutes {COMMITTEE[d]}",
             "",
             f"Meeting held on {(d + dt.timedelta(days=14)).isoformat()} to review the IFRS 9 position at {d.isoformat()}.",
             "Present: Chief Risk Officer (chair), Chief Financial Officer, Head of Credit Risk Modelling, "
             "Head of Credit Risk Monitoring, Risk Data Office.",
             "",
             "## 1. Portfolio and expected credit losses",
             "",
             f"The committee noted total facility-level ECL of {eur(tot_ecl)} on an exposure at default of "
             f"{eur(tot_ead)} (coverage {pct(tot_ecl / tot_ead, 3)}).",
             "",
             "| Stage | Facilities | Gross carrying amount | ECL |",
             "|---|---|---|---|"]
    for s in (1, 2, 3):
        lines.append(f"| Stage {s} | {st[s]['n']} | {eur(st[s]['gross'])} | {eur(st[s]['ecl'])} |")
    lines += ["",
              f"Credit-impaired (stage 3) loans represent {pct(st[3]['gross'] / tot_gross)} of the gross carrying amount.",
              "",
              "## 2. Macroeconomic scenarios",
              "",
              "The committee approved the following scenario weights: "
              + ", ".join(f"{n.lower()} {v[0] * 100:.0f}% (PD multiplier {v[1]})" for n, v in sc.items()) + ".",
              ""]
    if d == DATES[3]:
        lines.append("The downside weight was raised from 30% to 35% because of the continued fall in property "
                     "prices and rising unemployment (8.6% in the downside scenario).")
        lines.append("")
    lines += ["## 3. Stage transfers", "",
              "Transfers this quarter: " + ", ".join(f"stage {a} to stage {b}: {n}" for (a, b), n in sorted(counts.items())) + ".",
              "",
              "The committee reviewed the following SME and corporate facilities:", ""]
    for t in notable(d):
        f = fac_by_id[t["facility_id"]]
        cp = cp_by_id[f["counterparty_id"]]
        x = snap[(t["facility_id"], d)]
        lines.append(f"- **{t['facility_id']}** ({cp['legal_name']}, {f['product_type'].replace('_', ' ').lower()}, "
                     f"EAD {eur(x['ead'])}): moved from stage {t['from_stage']} to stage {t['to_stage']} because "
                     f"{narrate(t)}. ECL is now {eur(x['ecl_amount'])}.")
    lines += ["", "## 4. Management overlays", ""]
    if ov:
        for o in ov:
            prev = [p for p in OVERLAYS if p[1] < d]
            lines.append(f"The committee approved overlay **{o[0]}** of {eur(o[3])} for the {o[2]} segment"
                         + (f" (previous quarter: {eur(prev[-1][3])})" if prev else "") + f". Rationale: {o[4]}")
    else:
        lines.append("No management overlay was proposed this quarter.")
    lines += ["", "## 5. Data quality", ""]
    if d == DATES[3]:
        lines.append(f"The Risk Data Office reported ticket **{DQ_TICKET}**: a defect in the collateral valuation feed "
                     f"loaded stale commercial property values, so facilities {', '.join(dq_facilities)} carry an LGD "
                     f"above 100% at {d.isoformat()}, which breaches the policy limit (LGD between 0 and 1). The ECL of "
                     "these facilities is overstated; the committee accepted the figures for this quarter and asked for "
                     "the feed to be corrected before the Q4 2026 close.")
    else:
        lines.append("No data-quality issue was reported.")
    lines += ["", "## 6. Decisions", "",
              f"1. The IFRS 9 stage allocation and ECL at {d.isoformat()} are approved.",
              "2. The scenario weights above are approved.",
              f"3. Next meeting: after the {QUARTER[DATES[DATES.index(d) + 1]] if d != DATES[-1] else '2026-Q4'} close."]
    docs[f"committee/{COMMITTEE[d].lower()}-minutes.md"] = "\n".join(lines) + "\n"

# Credit agreements: every facility the Q3 2026 minutes discuss plus a few others.
featured = [t["facility_id"] for t in notable(DATES[3])] + dq_facilities[:1] + [picks[3], picks[6]]
featured = list(dict.fromkeys(featured))[:12]
for fid in featured:
    f = fac_by_id[fid]
    cp = cp_by_id[f["counterparty_id"]]
    col = next((c for c in collateral if c["facility_id"] == fid), None)
    seg = f["segment"]
    if seg == "CORPORATE":
        cov = [("Net leverage (net debt / EBITDA)", f"not more than {rng.choice([3.0, 3.25, 3.5])}x"),
               ("Interest cover (EBITDA / net interest)", f"not less than {rng.choice([3.0, 3.5, 4.0])}x")]
    else:
        cov = [("Debt service cover ratio", f"not less than {rng.choice([1.2, 1.25, 1.3])}x"),
               ("Loan to value" if col else "Gearing (debt / equity)",
                f"not more than {rng.choice([60, 65, 70])}%" if col else f"not more than {rng.choice([1.5, 2.0])}x")]
    forb = [t for t in transfers if t["facility_id"] == fid and t["trigger"] == "FORBEARANCE"]
    body = [f"# Credit agreement {fid}",
            "",
            f"Between **{BANK}** (the Lender) and **{cp['legal_name']}** (the Borrower, counterparty {cp['counterparty_id']}).",
            "",
            "## Facility",
            "",
            f"- Facility reference: {fid}",
            f"- Type: {f['product_type'].replace('_', ' ').lower()}",
            f"- Committed amount: {eur(f['committed_amount'])}",
            f"- Interest: {f['interest_rate_pct']}% per annum, {f['rate_type'].lower()} rate",
            f"- Signed on {f['origination_date'].isoformat()}; final maturity {f['maturity_date'].isoformat()}",
            "- Repayment: " + ("drawings repayable at maturity, available for working capital" if f["product_type"] == "REVOLVING_CREDIT"
                               else "equal quarterly instalments until maturity"),
            f"- Internal grade at signing: {f['origination_grade']}",
            "",
            "## Security",
            "",
            (f"First-ranking {col['collateral_type'].replace('_', ' ').lower()} security valued at "
             f"{eur(col['valuation_amount'])} on {col['valuation_date'].isoformat()} ({col['collateral_id']})." if col
             else "Unsecured."),
            "",
            "## Financial covenants",
            "",
            "Tested quarterly on the Borrower's accounts:",
            ""] + [f"- {name}: {limit}" for name, limit in cov] + [
            "",
            "## Events of default",
            "",
            "- Any amount unpaid for 90 days or more after its due date;",
            "- Breach of a financial covenant not remedied within 30 days;",
            "- Insolvency or cross-default above EUR 250,000.",
            ""]
    if forb:
        t = forb[0]
        body += ["## Amendment No. 1 — forbearance", "",
                 f"Signed on {(t['reporting_date'] - dt.timedelta(days=40)).isoformat()} at the Borrower's request after a fall "
                 "in revenue. The Lender granted a six-month capital repayment holiday and extended the final maturity by "
                 "one year; interest continues to be paid. This is a forbearance measure under the Credit Risk Policy "
                 "(section 4.1), so the facility is classified in stage 2.", ""]
    docs[f"facilities/credit-agreement-{fid.lower()}.md"] = "\n".join(body)

wl = [x for x in at(DATES[3]) if x["is_watchlist"]]
docs["reports/watchlist-2026-q3.md"] = "\n".join(
    [f"# {BANK} — Credit watchlist at {DATES[3].isoformat()}", "",
     "Prepared by Credit Risk Monitoring. Borrowers on the watchlist are allocated to stage 2 (Credit Risk Policy "
     "section 4.1) unless they are in default.", "",
     f"{len(wl)} facilities are on the watchlist. SME and corporate facilities:", "",
     "| Facility | Borrower | Grade | Days past due | Stage |", "|---|---|---|---|---|"]
    + [f"| {x['facility_id']} | {cp_by_id[fac_by_id[x['facility_id']]['counterparty_id']]['legal_name']} | {x['rating_grade']} | "
       f"{x['days_past_due']} | {x['stage']} |" for x in wl if fac_by_id[x["facility_id"]]["segment"] != "RETAIL"]
    + ["", "Early-warning indicators considered: rating grade 7 or worse, falling revenue, covenant headroom below 10%, "
       "and adverse sector news."]) + "\n"

sc3 = SCENARIOS[DATES[3]]
docs["reports/macroeconomic-scenarios-2026-q3.md"] = f"""# {BANK} — Macroeconomic scenarios for {QUARTER[DATES[3]]}

Prepared by the Economics team for the IFRS 9 close at {DATES[3].isoformat()}.

| Scenario | Weight | GDP growth | Unemployment | House prices | PD multiplier |
|---|---|---|---|---|---|
""" + "\n".join(f"| {n.title()} | {v[0] * 100:.0f}% | {v[2]}% | {v[3]}% | {v[4]}% | {v[1]} |" for n, v in sc3.items()) + """

**Baseline.** Growth slows to 0.7% as tighter financing conditions weigh on investment; unemployment
edges up to 6.6% and house prices are flat.

**Upside.** A faster fall in interest rates supports consumption; growth of 1.6%.

**Downside.** A recession with GDP falling 2.1%, unemployment at 8.6% and house prices down 8.3%, with
commercial property hit hardest. Its weight rises from 30% to 35% this quarter.
"""

# -- Questions ---------------------------------------------------------------------------------------
LAST = DATES[3].isoformat()
q3_moves = notable(DATES[3])
down = next(t for t in q3_moves if t["trigger"] == "RATING_DOWNGRADE")
dpd30 = next(t for t in q3_moves if t["trigger"] == "DPD_30")
forb_t = next(t for t in q3_moves if t["trigger"] == "FORBEARANCE")
agreement = next(fid for fid in featured if fac_by_id[fid]["segment"] == "CORPORATE")
agreement_doc = f"facilities/credit-agreement-{agreement.lower()}.md"
cov_terms = [ln.split(": ", 1)[1].replace("not more than ", "").replace("not less than ", "")
             for ln in docs[agreement_doc].splitlines() if ln.startswith("- ") and ("Net leverage" in ln or "cover" in ln)]
rc3 = f"committee/{COMMITTEE[DATES[3]].lower()}-minutes.md"
questions = [
    # tier 1 (governed metrics, scripts/register_ifrs9_metrics.py)
    {"id": "m1", "kind": "metric", "question": "What is the total expected credit loss?",
     "sql": f"SELECT SUM(ecl_amount) FROM exposure_snapshot WHERE reporting_date = DATE '{LAST}'"},
    {"id": "m2", "kind": "metric", "question": "What is the ECL coverage ratio?",
     "sql": f"SELECT SUM(ecl_amount) / SUM(ead) FROM exposure_snapshot WHERE reporting_date = DATE '{LAST}'"},
    {"id": "m3", "kind": "metric", "question": "How many facilities are in stage 2?",
     "sql": f"SELECT COUNT(*) FROM exposure_snapshot WHERE reporting_date = DATE '{LAST}' AND stage = 2"},
    {"id": "m4", "kind": "metric", "question": "What is the NPL ratio?",
     "sql": f"SELECT SUM(outstanding_balance) FILTER (WHERE stage = 3) / SUM(outstanding_balance) FROM exposure_snapshot "
            f"WHERE reporting_date = DATE '{LAST}'"},
    # tier 2 (SQL written by the model)
    {"id": "s1", "kind": "structured", "question": "How many facilities were in stage 3 on 2026-06-30?",
     "sql": "SELECT COUNT(*) FROM exposure_snapshot WHERE reporting_date = DATE '2026-06-30' AND stage = 3"},
    {"id": "s2", "kind": "structured", "question": "What was the total ECL of SME counterparties on 2026-09-30?",
     "sql": "SELECT SUM(e.ecl_amount) FROM exposure_snapshot e JOIN credit_facility f USING (facility_id) "
            "JOIN counterparty c USING (counterparty_id) WHERE e.reporting_date = DATE '2026-09-30' AND c.counterparty_type = 'SME'"},
    {"id": "s3", "kind": "structured", "question": "How many stage transfers from stage 1 to stage 2 happened on 2026-09-30?",
     "sql": "SELECT COUNT(*) FROM stage_transfer WHERE reporting_date = DATE '2026-09-30' AND from_stage = 1 AND to_stage = 2"},
    {"id": "s4", "kind": "structured", "question": "What weight did the downside scenario have on 2026-09-30?",
     "sql": "SELECT weight FROM macro_scenario WHERE reporting_date = DATE '2026-09-30' AND scenario = 'DOWNSIDE'"},
    # tier 3 (documents)
    {"id": "d1", "kind": "document", "question": "How many days past due trigger a significant increase in credit risk at Aldervale Bank?",
     "terms": ["30"], "docs": ["policies/credit-risk-policy-crp-2025.md"]},
    {"id": "d2", "kind": "document", "question": "How many grades of rating downgrade since origination move a facility to stage 2?",
     "terms": ["3"], "docs": ["policies/credit-risk-policy-crp-2025.md"]},
    {"id": "d3", "kind": "document", "question": "How long is the probation period after a facility cures from default?",
     "terms": ["one quarter"], "docs": ["policies/credit-risk-policy-crp-2025.md"]},
    {"id": "d4", "kind": "document", "question": f"Why was facility {down['facility_id']} moved to stage 2 in the third quarter of 2026?",
     "terms": ["downgrade", str(down["rating_grade"])], "docs": [rc3]},
    {"id": "d5", "kind": "document", "question": f"What financial covenants apply to facility {agreement}?",
     "terms": cov_terms, "docs": [agreement_doc]},
    {"id": "d6", "kind": "document", "question": "Why do some facilities have an LGD above 100% at 2026-09-30?",
     "terms": ["valuation", DQ_TICKET], "docs": [rc3]},
    {"id": "d7", "kind": "document", "question": "What management overlay did the risk committee approve in the third quarter of 2026, and why?",
     "terms": ["400,000", "commercial"], "docs": [rc3]},
    {"id": "d8", "kind": "document", "question": "What is the internal credit rating scale's 12-month PD for grade 7?",
     "terms": ["3.50%"], "docs": ["methodology/ecl-methodology-note.md"]},
    # mixed (a table figure and its explanation in a document)
    {"id": "x1", "kind": "mixed", "question": f"What is the stage and ECL of facility {dpd30['facility_id']} on 2026-09-30, and why did it change stage?",
     "sql": f"SELECT ecl_amount FROM exposure_snapshot WHERE facility_id = '{dpd30['facility_id']}' AND reporting_date = DATE '{LAST}'",
     "terms": ["30", "past due"], "docs": [rc3]},
    {"id": "x2", "kind": "mixed", "question": f"Which forbearance measure was granted on facility {forb_t['facility_id']} and what stage is it in now?",
     "terms": ["repayment holiday", "stage 2"], "docs": [f"facilities/credit-agreement-{forb_t['facility_id'].lower()}.md"]},
    # rules (SHACL, scripts/register_ifrs9_metrics.py)
    {"id": "r1", "kind": "rule", "question": "List the facility id and LGD of the 5 exposures with the highest LGD on 2026-09-30",
     "violations": dq_facilities},
]

# -- Write -------------------------------------------------------------------------------------------
# start from an empty docs/ so documents of an earlier run (other storylines) never linger
shutil.rmtree(os.path.join(OUT, "docs"), ignore_errors=True)
os.makedirs(os.path.join(OUT, "docs"), exist_ok=True)
files = []
for path, text in sorted(docs.items()):
    full = os.path.join(OUT, "docs", path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    data = text.encode("utf-8")
    with open(full, "wb") as fh:
        fh.write(data)
    files.append({"path": f"docs/{path}", "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()})
with open(os.path.join(OUT, "ifrs9.sql"), "w", encoding="utf-8", newline="\n") as fh:
    fh.write(sql)
with open(os.path.join(OUT, "questions.jsonl"), "w", encoding="utf-8", newline="\n") as fh:
    for q in questions:
        fh.write(json.dumps(q, ensure_ascii=False) + "\n")
st = by_stage(DATES[3])
manifest = {
    "dataset": "synthetic IFRS 9 credit risk (Aldervale Bank, fictional)", "generator": "scripts/generate_ifrs9.py",
    "seed": SEED, "reporting_dates": [d.isoformat() for d in DATES],
    "counts": {"counterparty": len(counterparties), "credit_facility": len(facilities), "collateral": len(collateral),
               "rating_history": len(ratings), "exposure_snapshot": len(snapshots), "ecl_scenario_result": len(scenario_results),
               "stage_transfer": len(transfers), "macro_scenario": len(macro_rows), "management_overlay": len(overlay_rows)},
    "stages_at_last_date": {str(s): st[s]["n"] for s in st}, "ecl_at_last_date": money(sum(v["ecl"] for v in st.values())),
    "lgd_above_one": dq_facilities, "fibo": FIBO, "documents": len(files), "questions": len(questions), "files": files,
}
with open(os.path.join(OUT, "manifest.json"), "w", encoding="utf-8", newline="\n") as fh:
    json.dump(manifest, fh, indent=1)
print(json.dumps({k: manifest[k] for k in ("counts", "stages_at_last_date", "ecl_at_last_date", "lgd_above_one", "documents",
                                           "questions")}, indent=1))
