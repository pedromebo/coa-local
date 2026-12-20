"""Build the IFRS 9 dev set: 40 questions to tune the semantic layer on, apart from the golden set.

The golden set (golden_ifrs9.py) is the held-out test: nothing in the semantic layer (metric
synonyms, instructions, examples, new metrics, ontology text) may be written from its questions or
its failures. Changes are made to fix failures seen here, and must be general domain knowledge
(what a risk analyst would put in a glossary or a metric definition), never a phrase copied from a
question. Only after a change is settled on this set is the golden set run once to measure it.

The dev questions cover the same kinds as the golden set with other entities, other dates and other
wording, and the checks use the same format, so eval_ifrs9.py --set dev scores them. Runs like
golden_ifrs9.py (inside the compose network, data/ifrs9 on /data) and writes data/ifrs9/dev.jsonl.
Reads PAGILA_READER_PASSWORD from the environment and never prints it.
"""

from __future__ import annotations

import json
import os
import ssl

import pg8000.native

DATA = os.environ.get("IFRS9_DIR", "/data")
CA = ssl.create_default_context(cafile="/certs/ca.pem")
LAST, Q2 = "2026-09-30", "2026-06-30"
POLICY = "policies/credit-risk-policy-crp-2025.md"
SCEN = "reports/macroeconomic-scenarios-2026-q3.md"
RC3 = "committee/rc-2026-q3-minutes.md"

conn = pg8000.native.Connection(user="coa_reader", password=os.environ["PAGILA_READER_PASSWORD"],
                                host="sample-db", database="ifrs9", ssl_context=CA)


def one(sql: str) -> object:
    rows = conn.run(sql)
    assert rows and rows[0], sql
    return rows[0][0]


def num(sql_or_value: object, label: str = "") -> dict:
    value = float(one(sql_or_value)) if isinstance(sql_or_value, str) else float(sql_or_value)
    out = {"type": "num", "value": round(value, 6), "label": label}
    if isinstance(sql_or_value, str):
        out["sql"] = sql_or_value
    return out


def text(*values: str) -> dict:
    return {"type": "text", "value": [str(v) for v in values]}


def any_of(*values: str) -> dict:
    return {"type": "any", "value": list(values)}


def at(date: str = LAST) -> str:
    return f"reporting_date = DATE '{date}'"


ECL = f"SELECT SUM(ecl_amount) FROM exposure_snapshot WHERE {at()}"
COVERAGE = f"SELECT SUM(ecl_amount) / SUM(ead) FROM exposure_snapshot WHERE {at()}"
NPL = f"SELECT SUM(outstanding_balance) FILTER (WHERE stage = 3) / SUM(outstanding_balance) FROM exposure_snapshot WHERE {at()}"
N2 = f"SELECT COUNT(*) FROM exposure_snapshot WHERE {at()} AND stage = 2"


def ecl_stage(stage: int, date: str = LAST) -> str:
    return f"SELECT SUM(ecl_amount) FROM exposure_snapshot WHERE {at(date)} AND stage = {stage}"


Q: list[dict] = []


def q(kind: str, question: str, checks: list[dict], docs: list[str] | None = None, why: str = "") -> None:
    prefix = {"metric": "M", "structured": "S", "document": "D", "mixed": "X", "multihop": "H",
              "reasoning": "R", "rule": "V"}[kind]
    n = sum(1 for x in Q if x["kind"] == kind) + 1
    Q.append({"id": f"dev-{prefix}{n:02d}", "kind": kind, "question": question, "checks": checks,
              "docs": docs or [], "why": why})


# -- metric (14): plain business wording a governed metric should catch -------------------------------------------
q("metric", "What is the current ECL?", [num(ECL)])
q("metric", "Tell me the IFRS 9 provision.", [num(ECL)])
q("metric", "What's the total impairment?", [num(ECL)])
q("metric", "How much have we provisioned for expected credit losses?", [num(ECL)])
q("metric", "What is the ECL to EAD ratio?", [num(COVERAGE)])
q("metric", "What is the provision coverage of the book?", [num(COVERAGE)])
q("metric", "How many loans are in stage two?", [num(N2)])
q("metric", "Count of stage 2 exposures", [num(N2)])
q("metric", "What is the non-performing exposure ratio?", [num(NPL)])
q("metric", "What fraction of the book is credit-impaired?", [num(NPL)])
q("metric", "Show the ECL split across stages.", [num(ecl_stage(s), f"stage {s}") for s in (1, 2, 3)])
q("metric", "What is the stage 2 ECL?", [num(ecl_stage(2))], why="a filter on a governed metric")
q("metric", "What was the expected credit loss on 2026-06-30?",
  [num(ECL.replace(LAST, Q2))], why="a past reporting date on a governed metric")
q("metric", "What was the NPL ratio at 2026-06-30?", [num(NPL.replace(LAST, Q2))], why="a past reporting date")

# -- structured (6) -------------------------------------------------------------------------------------------------
q("structured", "How many facilities are on the watchlist on 2026-09-30?",
  [num(f"SELECT COUNT(*) FROM exposure_snapshot WHERE {at()} AND is_watchlist")])
q("structured", "What is the total EAD of SME counterparties on 2026-09-30?",
  [num(f"SELECT SUM(e.ead) FROM exposure_snapshot e JOIN credit_facility f USING (facility_id) "
       f"JOIN counterparty c USING (counterparty_id) WHERE e.{at()} AND c.counterparty_type = 'SME'")])
top_country = one(f"SELECT c.country_code FROM exposure_snapshot e JOIN credit_facility f USING (facility_id) "
                  f"JOIN counterparty c USING (counterparty_id) WHERE e.{at()} GROUP BY 1 ORDER BY SUM(e.outstanding_balance) DESC LIMIT 1")
COUNTRIES = {"ES": "Spain", "PT": "Portugal", "FR": "France", "IE": "Ireland"}
q("structured", "Which country has the largest total outstanding balance on 2026-09-30?",
  [any_of(COUNTRIES[top_country], top_country)])
q("structured", "How many forborne facilities were there on 2026-06-30?",
  [num(f"SELECT COUNT(*) FROM exposure_snapshot WHERE {at(Q2)} AND is_forborne")])
q("structured", "What is the average LGD of stage 3 exposures on 2026-09-30?",
  [num(f"SELECT AVG(lgd) FROM exposure_snapshot WHERE {at()} AND stage = 3")])
q("structured", "What is the committed amount of facility F-1387?",
  [num("SELECT committed_amount FROM credit_facility WHERE facility_id = 'F-1387'")])

# -- document (4) ---------------------------------------------------------------------------------------------------
q("document", "What is the maximum net leverage allowed in the credit agreement of facility F-1387?",
  [any_of("3.5x", "3.5 times", "3.5")], ["facilities/credit-agreement-f-1387.md"])
q("document", "What credit conversion factor does Aldervale Bank apply to the undrawn part of revolving facilities?",
  [num(0.75)], [POLICY])
q("document", "Which internal grade does the bank assign to a borrower assessed as unlikely to pay?",
  [any_of("grade 10", "10")], [POLICY])
q("document", "How many grades of downgrade since origination trigger a significant increase in credit risk?",
  [any_of("3 or more", "three or more", "3 grades", "three grades", "3 notches", "three notches")], [POLICY])

# -- mixed (4) ------------------------------------------------------------------------------------------------------
q("mixed", "What is the ECL of facility F-1387 on 2026-09-30, and is the loan secured?",
  [num(f"SELECT ecl_amount FROM exposure_snapshot WHERE facility_id = 'F-1387' AND {at()}"), any_of("unsecured", "not secured", "no collateral")],
  ["facilities/credit-agreement-f-1387.md"])
q("mixed", "What stage is facility F-1253 in on 2026-09-30, and when does it mature according to its credit agreement?",
  [text(f"stage {one(f'SELECT stage FROM exposure_snapshot WHERE facility_id = ' + chr(39) + 'F-1253' + chr(39) + ' AND ' + at())}"),
   any_of("2030-11-06", "6 November 2030", "November 6, 2030")], ["facilities/credit-agreement-f-1253.md"])
q("mixed", "What weight does the downside scenario carry on 2026-09-30, and what GDP growth does it assume?",
  [num(f"SELECT weight FROM macro_scenario WHERE {at()} AND scenario = 'DOWNSIDE'", "weight"),
   num(f"SELECT gdp_growth_pct FROM macro_scenario WHERE {at()} AND scenario = 'DOWNSIDE'", "gdp")], [SCEN])
q("mixed", "How much did management overlays add on 2026-09-30, and which segment received the largest one?",
  [num(f"SELECT SUM(amount) FROM management_overlay WHERE {at()}"),
   any_of(one(f"SELECT segment FROM management_overlay WHERE {at()} ORDER BY amount DESC LIMIT 1"), "commercial real estate")], [RC3])

# -- multihop (5) ---------------------------------------------------------------------------------------------------
cp = one("SELECT c.legal_name FROM credit_facility f JOIN counterparty c USING (counterparty_id) WHERE f.facility_id = 'F-1387'")
sec = one("SELECT c.sector FROM credit_facility f JOIN counterparty c USING (counterparty_id) WHERE f.facility_id = 'F-1387'")
q("multihop", "Who is the borrower of facility F-1387, and which sector is it in?",
  [any_of(cp, cp.split(" S.A.")[0]), any_of(sec, sec.partition(" ")[2], sec.partition(" ")[0])])
q("multihop", "What is the total ECL on 2026-09-30 across all facilities of the borrower of F-1387?",
  [num(f"SELECT SUM(e.ecl_amount) FROM exposure_snapshot e JOIN credit_facility f USING (facility_id) "
       f"WHERE e.{at()} AND f.counterparty_id = (SELECT counterparty_id FROM credit_facility WHERE facility_id = 'F-1387')")])
top = one(f"SELECT facility_id FROM exposure_snapshot WHERE {at()} ORDER BY ecl_amount DESC LIMIT 1")
top_cc = one(f"SELECT c.country_code FROM credit_facility f JOIN counterparty c USING (counterparty_id) WHERE f.facility_id = '{top}'")
q("multihop", "In which country is the borrower of the facility with the largest ECL on 2026-09-30?",
  [any_of(COUNTRIES[top_cc], top_cc)])
s2 = one(f"SELECT facility_id FROM exposure_snapshot WHERE {at()} AND stage = 2 ORDER BY ead DESC LIMIT 1")
coll = conn.run(f"SELECT collateral_type FROM collateral WHERE facility_id = '{s2}'")
q("multihop", "What collateral secures the stage 2 facility with the highest EAD on 2026-09-30?",
  [any_of(coll[0][0], coll[0][0].replace("_", " ")) if coll else any_of("unsecured", "no collateral", "none")])
tr = conn.run("SELECT facility_id, trigger, committee_reference FROM stage_transfer ORDER BY reporting_date DESC, transfer_id DESC LIMIT 1")[0]
q("multihop", f"What triggered the most recent stage transfer of facility {tr[0]}, and which committee reference records it?",
  [any_of(tr[1], tr[1].replace("_", " ")), text(tr[2])])

# -- reasoning (5) --------------------------------------------------------------------------------------------------
q("reasoning", "By how much did the total ECL change between 2026-06-30 and 2026-09-30?",
  [num(float(one(ECL)) - float(one(ECL.replace(LAST, Q2))))])
q("reasoning", "What share of the total ECL on 2026-09-30 comes from stage 3 facilities?",
  [num(float(one(ecl_stage(3))) / float(one(ECL)))])
q("reasoning", "Under the bank's policy, which stage applies to a facility that is 95 days past due?",
  [text("stage 3")], [POLICY])
q("reasoning", "A facility originated at grade 4 is now rated grade 6, with no arrears, not forborne and not on the watchlist. Which stage applies under the policy?",
  [text("stage 1")], [POLICY], "two grades is below the three-grade SICR trigger")
q("reasoning", "Ignoring scenarios, what is the 12-month ECL of a stage 1 exposure with EAD of EUR 1,000,000, a PD of 2% and an LGD of 40%?",
  [num(8000)], [POLICY], "PD x LGD x EAD")

# -- rule (2) -------------------------------------------------------------------------------------------------------
dq = [r[0] for r in conn.run(f"SELECT facility_id FROM exposure_snapshot WHERE {at()} AND lgd > 1 ORDER BY facility_id")]
q("rule", "Show the 10 riskiest exposures by LGD at the latest quarter end.", [text(*dq)])
q("rule", "Give me facility, stage and LGD for every exposure on 2026-09-30 with an LGD of at least 0.9.", [text(*dq)])

conn.close()
counts = {k: sum(1 for x in Q if x["kind"] == k) for k in dict.fromkeys(x["kind"] for x in Q)}
assert len(Q) == 40, counts
with open(os.path.join(DATA, "dev.jsonl"), "w", encoding="utf-8", newline="\n") as fh:
    for item in Q:
        fh.write(json.dumps(item, ensure_ascii=False) + "\n")
print(f"wrote {len(Q)} questions to dev.jsonl: {counts}")
