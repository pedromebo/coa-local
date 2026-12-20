"""Build the IFRS 9 golden set: 100 questions on Aldervale Bank with their expected answers.

Runs inside the compose network (it reads Postgres ifrs9 as coa_reader), with data/ifrs9 on /data
read-write:
  docker run ... -v "${PWD}\\local\\data\\ifrs9:/data" --entrypoint python coa-local-coa-api /scripts/golden_ifrs9.py

Writes data/ifrs9/golden.jsonl. Each question carries checks; the expected value of every check is
computed here, from Postgres or from the documents, and frozen in the file, so that eval_ifrs9.py
compares answers with fixed values. A check is one of:

  num    a number that must appear in the answer or its rows (0.5% tolerance; a ratio may be a %)
  text   strings that must all appear (case-insensitive)
  any    at least one of these strings must appear

Kinds (count):
  metric 10      a governed metric answers (tier 1, or prefetch_metric in an agentic plan)
  structured 18  one SQL query on the tables
  document 18    one fact from one document
  mixed 14       one figure from a table and one fact from a document
  multihop 20    two or more lookups chained: the answer of one is the key of the next
                 (document -> table, table -> document, document -> document -> table)
  reasoning 15   a computation, a comparison or a counterfactual on top of the facts
  rule 5         SHACL (Serve's shacl_validate) must flag the LGD > 100% rows

Checks ask only for what the question asks: an intermediate key of a multihop chain (the facility
id behind "the watchlist facility that is 54 days past due") is not required in the answer.

`docs` names the documents that hold the document part; eval_ifrs9.py reports whether they are
cited, but a question passes on its checks alone. Reads PAGILA_READER_PASSWORD from the environment.
"""

from __future__ import annotations

import json
import os
import ssl

import pg8000.native

DATA = os.environ.get("IFRS9_DIR", "/data")
CA = ssl.create_default_context(cafile="/certs/ca.pem")
LAST, Q2, Q1, Q4 = "2026-09-30", "2026-06-30", "2026-03-31", "2025-12-31"
POLICY = "policies/credit-risk-policy-crp-2025.md"
METHOD = "methodology/ecl-methodology-note.md"
SCEN = "reports/macroeconomic-scenarios-2026-q3.md"
WATCH = "reports/watchlist-2026-q3.md"
RC = {q: f"committee/rc-{q}-minutes.md" for q in ("2025-q4", "2026-q1", "2026-q2", "2026-q3")}


def agreement(fid: str) -> str:
    return f"facilities/credit-agreement-{fid.lower()}.md"


conn = pg8000.native.Connection(user="coa_reader", password=os.environ["PAGILA_READER_PASSWORD"],
                                host="sample-db", database="ifrs9", ssl_context=CA)


def one(sql: str) -> object:
    rows = conn.run(sql)
    assert rows and rows[0], sql
    return rows[0][0]


def col(sql: str) -> list:
    return [r[0] for r in conn.run(sql)]


def num(sql_or_value: object, label: str = "") -> dict:
    value = float(one(sql_or_value)) if isinstance(sql_or_value, str) else float(sql_or_value)
    out = {"type": "num", "value": round(value, 6), "label": label}
    if isinstance(sql_or_value, str):
        out["sql"] = sql_or_value
    return out


def text(*values: str, sql: str | None = None) -> dict:
    vals = [str(v) for v in (col(sql) if sql else values)]
    assert vals, sql
    return {"type": "text", "value": vals, **({"sql": sql} if sql else {})}


def any_of(*values: str) -> dict:
    return {"type": "any", "value": list(values)}


def snap(fid: str, column: str, date: str = LAST) -> str:
    return f"SELECT {column} FROM exposure_snapshot WHERE facility_id = '{fid}' AND reporting_date = DATE '{date}'"


def stage_text(fid: str, date: str = LAST) -> dict:
    """A stage as words: a bare 1, 2 or 3 would match almost any answer."""
    return text(f"stage {one(snap(fid, 'stage', date))}")


def borrower(fid: str, column: str) -> str:
    return one(f"SELECT c.{column} FROM credit_facility f JOIN counterparty c USING (counterparty_id) WHERE f.facility_id = '{fid}'")


def sector(fid: str) -> dict:
    """Sectors are stored as 'G47 Retail trade': the NACE code or the name will do."""
    value = borrower(fid, "sector")
    code, _, name = value.partition(" ")
    return any_of(value, name, code)


def product(fid: str) -> dict:
    value = one(f"SELECT product_type FROM credit_facility WHERE facility_id = '{fid}'")
    return any_of(value, value.replace("_", " "))


COUNTRIES = {"ES": "Spain", "PT": "Portugal", "FR": "France", "IE": "Ireland"}


def country(fid: str) -> dict:
    code = borrower(fid, "country_code")
    return any_of(COUNTRIES[code], code)


def dpd_check(fid: str, date: str = LAST) -> dict:
    """Days past due; zero is said in words more often than as a number."""
    days = int(one(snap(fid, "days_past_due", date)))
    if days:
        return num(days, "days past due")
    return any_of("0 days", "zero days", "no days", "not past due", "no amount", "no arrears", "current", "0 dpd", "none")


ECL = f"SELECT SUM(ecl_amount) FROM exposure_snapshot WHERE reporting_date = DATE '{LAST}'"
EAD = f"SELECT SUM(ead) FROM exposure_snapshot WHERE reporting_date = DATE '{LAST}'"
COVERAGE = f"SELECT SUM(ecl_amount) / SUM(ead) FROM exposure_snapshot WHERE reporting_date = DATE '{LAST}'"
NPL = (f"SELECT SUM(outstanding_balance) FILTER (WHERE stage = 3) / SUM(outstanding_balance) "
       f"FROM exposure_snapshot WHERE reporting_date = DATE '{LAST}'")


def ecl_stage(stage: int, date: str = LAST) -> str:
    return f"SELECT SUM(ecl_amount) FROM exposure_snapshot WHERE reporting_date = DATE '{date}' AND stage = {stage}"


def facility_join(where: str, select: str = "SUM(e.ecl_amount)") -> str:
    return (f"SELECT {select} FROM exposure_snapshot e JOIN credit_facility f USING (facility_id) "
            f"JOIN counterparty c USING (counterparty_id) WHERE e.reporting_date = DATE '{LAST}' AND {where}")


Q: list[dict] = []


def q(kind: str, question: str, checks: list[dict], docs: list[str] | None = None, why: str = "") -> None:
    prefix = {"metric": "m", "structured": "s", "document": "d", "mixed": "x", "multihop": "h",
              "reasoning": "r", "rule": "v"}[kind]
    n = sum(1 for x in Q if x["kind"] == kind) + 1
    Q.append({"id": f"{prefix}{n:02d}", "kind": kind, "question": question, "checks": checks,
              "docs": docs or [], "why": why})


# -- metric (10): the governed metrics of register_ifrs9_extras.py, worded in several ways ---------------------
q("metric", "What is the total expected credit loss?", [num(ECL)])
q("metric", "What is the total loss allowance of the portfolio?", [num(ECL)])
q("metric", "How large is the impairment allowance?", [num(ECL)])
q("metric", "What is the ECL coverage ratio?", [num(COVERAGE)])
q("metric", "What is our ECL coverage?", [num(COVERAGE)])
q("metric", "How many facilities are in stage 2?", [num(f"SELECT COUNT(*) FROM exposure_snapshot WHERE reporting_date = DATE '{LAST}' AND stage = 2")])
q("metric", "What is the NPL ratio?", [num(NPL)])
q("metric", "What share of the loan book is non-performing (NPL ratio)?", [num(NPL)])
q("metric", "Break down the expected credit loss by stage.", [num(ecl_stage(1), "stage 1"), num(ecl_stage(2), "stage 2"), num(ecl_stage(3), "stage 3")])
q("metric", "What is the ECL by stage for stage 3?", [num(ecl_stage(3))])

# -- structured (18): one SQL query -------------------------------------------------------------------------------
q("structured", "How many facilities were in stage 3 on 2026-06-30?", [num(f"SELECT COUNT(*) FROM exposure_snapshot WHERE reporting_date = DATE '{Q2}' AND stage = 3")])
q("structured", "What was the total ECL of SME counterparties on 2026-09-30?", [num(facility_join("c.counterparty_type = 'SME'"))])
q("structured", "How many stage transfers from stage 1 to stage 2 happened on 2026-09-30?", [num(f"SELECT COUNT(*) FROM stage_transfer WHERE reporting_date = DATE '{LAST}' AND from_stage = 1 AND to_stage = 2")])
q("structured", "What weight did the downside scenario have on 2026-09-30?", [num(f"SELECT weight FROM macro_scenario WHERE reporting_date = DATE '{LAST}' AND scenario = 'DOWNSIDE'")])
q("structured", "How many counterparties are corporates?", [num("SELECT COUNT(*) FROM counterparty WHERE counterparty_type = 'CORPORATE'")])
q("structured", "What is the total committed amount of all revolving credit facilities?", [num("SELECT SUM(committed_amount) FROM credit_facility WHERE product_type = 'REVOLVING_CREDIT'")])
q("structured", "What was the average LGD of stage 2 exposures on 2026-09-30?", [num(f"SELECT AVG(lgd) FROM exposure_snapshot WHERE reporting_date = DATE '{LAST}' AND stage = 2")])
q("structured", "Which facility had the highest exposure at default on 2026-09-30?", [text(sql=f"SELECT facility_id FROM exposure_snapshot WHERE reporting_date = DATE '{LAST}' ORDER BY ead DESC LIMIT 1")])
q("structured", "How many collateral items are commercial property?", [num("SELECT COUNT(*) FROM collateral WHERE collateral_type = 'COMMERCIAL_PROPERTY'")])
q("structured", "What was the total ECL of borrowers based in Portugal on 2026-09-30?", [num(facility_join("c.country_code = 'PT'"))])
q("structured", "How many facilities were on the watchlist on 2026-03-31?", [num(f"SELECT COUNT(*) FROM exposure_snapshot WHERE reporting_date = DATE '{Q1}' AND is_watchlist")])
q("structured", "How many facilities were forborne on 2026-09-30?", [num(f"SELECT COUNT(*) FROM exposure_snapshot WHERE reporting_date = DATE '{LAST}' AND is_forborne")])
q("structured", "What was the total exposure at default on 2025-12-31?", [num(f"SELECT SUM(ead) FROM exposure_snapshot WHERE reporting_date = DATE '{Q4}'")])
q("structured", "How many stage transfers were triggered by a rating downgrade over all reporting dates?", [num("SELECT COUNT(*) FROM stage_transfer WHERE trigger = 'RATING_DOWNGRADE'")])
q("structured", "What is the total ECL of the portfolio under the downside scenario alone on 2026-09-30, before weighting?", [num(f"SELECT SUM(ecl_amount) FROM ecl_scenario_result WHERE reporting_date = DATE '{LAST}' AND scenario = 'DOWNSIDE'")])
q("structured", "How many facilities were 30 or more days past due on 2026-09-30?", [num(f"SELECT COUNT(*) FROM exposure_snapshot WHERE reporting_date = DATE '{LAST}' AND days_past_due >= 30")])
q("structured", "What is the total amount of all management overlays recorded?", [num("SELECT SUM(amount) FROM management_overlay")])
q("structured", "How many rating changes in the rating history are downgrades?", [num("SELECT COUNT(*) FROM rating_history WHERE reason = 'DOWNGRADE'")])

# -- document (18): one fact from one document --------------------------------------------------------------------
q("document", "How many days past due trigger a significant increase in credit risk at Aldervale Bank?", [text("30")], [POLICY])
q("document", "How many grades of rating downgrade since origination move a facility to stage 2?", [text("3")], [POLICY])
q("document", "How long is the probation period after a facility cures from default?", [text("one quarter")], [POLICY])
q("document", "Why was facility F-1356 moved to stage 2 in the third quarter of 2026?", [text("downgrade", "6")], [RC["2026-q3"]])
q("document", "What financial covenants apply to facility F-1356?", [text("3.5x", "3.0x")], [agreement("F-1356")])
q("document", "Why do some facilities have an LGD above 100% at 2026-09-30?", [text("DQ-311"), any_of("valuation", "collateral")], [RC["2026-q3"]])
q("document", "What management overlay did the risk committee approve in the third quarter of 2026, and why?", [any_of("400,000", "400 000", "400k", "0.4 million"), text("commercial")], [RC["2026-q3"]])
q("document", "What is the internal credit rating scale's 12-month PD for grade 7?", [text("3.5")], [METHOD])
q("document", "What LGD does the methodology assign to exposures secured on commercial property?", [text("30%")], [METHOD])
q("document", "What credit conversion factor is applied to the undrawn amount of revolving facilities?", [text("75%")], [POLICY, METHOD])
q("document", "What unemployment rate does the downside scenario assume for 2026-Q3?", [text("8.6")], [SCEN])
q("document", "What forbearance measure did Aldervale Bank grant on facility F-1259?", [any_of("six-month", "six month", "6-month", "6 month"), text("holiday")], [agreement("F-1259")])
q("document", "Which EBA guidelines does the credit risk policy follow?", [text("2017/06")], [POLICY])
q("document", "Which scenario weights did the risk committee approve for 2026-Q1?", [text("55%", "25%")], [RC["2026-q1"]])
q("document", "What loan-to-value covenant applies to facility F-1265?", [text("60%")], [agreement("F-1265")])
q("document", "When does facility F-1376 finally mature?", [text("2034")], [agreement("F-1376")])
q("document", "Which facility on the 2026-Q3 watchlist is 54 days past due?", [text("F-1305")], [WATCH])
q("document", "By how much is the LGD increased for defaulted (stage 3) exposures?", [text("10")], [POLICY, METHOD])

# -- mixed (14): a table figure and a document fact ---------------------------------------------------------------
q("mixed", "What is the stage and ECL of facility F-1257 on 2026-09-30, and why did it change stage?", [num(snap("F-1257", "ecl_amount")), text("41")], [RC["2026-q3"]])
q("mixed", "Which forbearance measure was granted on facility F-1259 and what stage is it in now?", [text("holiday", "stage 2")], [agreement("F-1259")])
q("mixed", "What is the LGD of facility F-1265 on 2026-09-30, and what did the risk committee say causes it?", [num(snap("F-1265", "lgd")), text("DQ-311")], [RC["2026-q3"]])
q("mixed", "What internal rating grade does facility F-1356 have on 2026-09-30, and which covenants does its agreement set?", [num(snap("F-1356", "rating_grade")), text("3.5x", "3.0x")], [agreement("F-1356")])
q("mixed", "What stage is facility F-1346 in on 2026-09-30 and why is it there according to the risk committee?", [text("stage 2"), any_of("probation", "cure", "cured")], [RC["2026-q3"], POLICY])
q("mixed", "What is the ECL of facility F-1253 on 2026-09-30, and after how many days unpaid does its credit agreement treat a payment as an event of default?", [num(snap("F-1253", "ecl_amount")), text("90")], [agreement("F-1253")])
q("mixed", "What is the committed amount of facility F-1376 and which interest cover covenant applies to it?", [num("SELECT committed_amount FROM credit_facility WHERE facility_id = 'F-1376'"), text("4.0x")], [agreement("F-1376")])
q("mixed", "In which sector is the borrower of facility F-1285, and what loan-to-value limit does its credit agreement set?", [sector("F-1285"), text("60%")], [agreement("F-1285")])
q("mixed", "How many facilities are flagged as watchlist on 2026-09-30 in the data, and how many does the Q3 watchlist report list?",
  [num(f"SELECT COUNT(*) FROM exposure_snapshot WHERE reporting_date = DATE '{LAST}' AND is_watchlist"), text("18")], [WATCH])
q("mixed", "What PD multiplier did the downside scenario have on 2026-09-30, and why was its weight raised that quarter?",
  [num(f"SELECT pd_multiplier FROM macro_scenario WHERE reporting_date = DATE '{LAST}' AND scenario = 'DOWNSIDE'"), any_of("property", "unemployment")], [RC["2026-q3"], SCEN])
q("mixed", "What stage was facility F-1329 in on 2026-06-30, and why did it move there?", [stage_text("F-1329", Q2), text("watchlist")], [RC["2026-q2"]])
q("mixed", "What is the ECL of facility F-1387 on 2026-09-30, and what net leverage covenant does it have?", [num(snap("F-1387", "ecl_amount")), text("3.5x")], [agreement("F-1387")])
q("mixed", "How many days past due was facility F-1346 on 2026-06-30, and at how many days does the policy define default?", [num(snap("F-1346", "days_past_due", Q2)), text("90")], [POLICY, RC["2026-q2"]])
q("mixed", "What type of collateral secures facility F-1285 in the data, and what value does its credit agreement give for it?",
  [any_of("commercial property", "commercial_property"), any_of("2,641,646.15", "2641646.15", "2.64 million")], [agreement("F-1285")])

# -- multihop (20): the answer of one lookup is the key of the next -----------------------------------------------
dq = ["F-1265", "F-1284", "F-1314"]
top_dq = one(f"SELECT facility_id FROM exposure_snapshot WHERE reporting_date = DATE '{LAST}' AND facility_id IN ('F-1265','F-1284','F-1314') ORDER BY lgd DESC LIMIT 1")
q("multihop", "Among the facilities named in data-quality ticket DQ-311, which has the highest LGD on 2026-09-30, and in which sector is its borrower?",
  [text(top_dq), sector(top_dq)],
  [RC["2026-q3"]], "minutes -> 3 facilities -> exposure_snapshot (max LGD) -> counterparty")
q("multihop", "The facility that moved to stage 2 because of forbearance in Q3 2026: what is its committed amount according to its credit agreement?",
  [text("F-1259"), any_of("189,379.92", "189379.92")], [RC["2026-q3"], agreement("F-1259")], "minutes -> F-1259 -> agreement")
q("multihop", "What is the 12-month PD on the master scale for the rating grade that facility F-1356 reached in Q3 2026?",
  [text("1.6")], [RC["2026-q3"], METHOD], "minutes (grade 6) -> master scale")
returned = ["F-1285", "F-1329", "F-1376", "F-1387"]
q("multihop", "Which facilities reviewed by the risk committee in Q3 2026 returned to stage 1, and what is their total ECL on 2026-09-30?",
  [text(*returned), num(f"SELECT SUM(ecl_amount) FROM exposure_snapshot WHERE reporting_date = DATE '{LAST}' AND facility_id IN ({','.join(repr(f) for f in returned)})")],
  [RC["2026-q3"]], "minutes -> 4 facilities -> exposure_snapshot sum")
q("multihop", "The facility that cured from default in Q3 2026: at which reporting date did it enter stage 3, and how many days past due was it then?",
  [text("F-1346"), any_of("2026-06-30", "Q2 2026", "second quarter", "2026-Q2"), num(snap("F-1346", "days_past_due", Q2))],
  [RC["2026-q3"], RC["2026-q2"]], "Q3 minutes -> F-1346 -> stage_transfer / Q2 minutes")
q("multihop", "How many stage transfers does the data record for the facility of Harbridge Shipping plc?",
  [num("SELECT COUNT(*) FROM stage_transfer t JOIN credit_facility f USING (facility_id) JOIN counterparty c USING (counterparty_id) WHERE c.legal_name = 'Harbridge Shipping plc'")],
  [], "counterparty -> credit_facility -> stage_transfer")
q("multihop", "For which segment did the risk committee approve overlay OV-2026-03, and how many SME facilities are secured by commercial property?",
  [text("commercial real estate"), num("SELECT COUNT(DISTINCT f.facility_id) FROM credit_facility f JOIN counterparty c USING (counterparty_id) JOIN collateral k USING (facility_id) WHERE c.counterparty_type = 'SME' AND k.collateral_type = 'COMMERCIAL_PROPERTY'")],
  [RC["2026-q3"]], "minutes -> segment -> counterparty x collateral")
q("multihop", "The Northam Holdings plc facility that moved to stage 2 in Q2 2026 because of a downgrade: what stage is it in on 2026-09-30, and what is its ECL?",
  [text("F-1364"), num(snap("F-1364", "ecl_amount"))], [RC["2026-q2"]], "Q2 minutes -> F-1364 -> exposure_snapshot")
q("multihop", "For the watchlist facility that is 54 days past due at 2026-09-30, what product is it and what is its committed amount?",
  [product("F-1305"), num("SELECT committed_amount FROM credit_facility WHERE facility_id = 'F-1305'")], [WATCH], "watchlist -> F-1305 -> credit_facility")
birchley = col(f"SELECT e.facility_id FROM exposure_snapshot e JOIN credit_facility f USING (facility_id) JOIN counterparty c USING (counterparty_id) WHERE e.reporting_date = DATE '{LAST}' AND e.is_watchlist AND c.legal_name = 'Birchley Pharmacy Ltd'")
assert sorted(birchley) == ["F-1336", "F-1337"], birchley
q("multihop", "Which borrower has two facilities on the 2026-Q3 watchlist, and what is the combined EAD of those facilities on 2026-09-30?",
  [text("Birchley Pharmacy"), num(f"SELECT SUM(ead) FROM exposure_snapshot WHERE reporting_date = DATE '{LAST}' AND facility_id IN ('F-1336','F-1337')")],
  [WATCH], "watchlist -> borrower with 2 rows -> exposure_snapshot sum")
q("multihop", "The SME facility that defaulted in Q3 2026 under the 90 days past due rule: what LGD does the methodology prescribe for it, and what LGD does the data show?",
  [text("F-1253"), num(snap("F-1253", "lgd"))], [RC["2026-q3"], agreement("F-1253"), METHOD],
  "minutes -> F-1253 -> agreement (unsecured) -> methodology (50% + 10 pp) -> exposure_snapshot")
q("multihop", "Who is the borrower of the facility with the largest ECL on 2026-09-30, and in which quarter did the risk committee review its move to stage 2?",
  [text("Pellam"), any_of("2026-Q1", "Q1 2026", "first quarter", "RC-2026-Q1", "2026-03-31")], [RC["2026-q1"]],
  "exposure_snapshot (max ECL) -> counterparty -> minutes")
down = ["F-1349", "F-1285", "F-1391", "F-1364", "F-1400", "F-1394", "F-1356"]
still = col(f"SELECT facility_id FROM exposure_snapshot WHERE reporting_date = DATE '{LAST}' AND stage = 2 AND facility_id IN ({','.join(repr(f) for f in down)}) ORDER BY 1")
q("multihop", "Across all risk committee minutes, which facilities were moved to stage 2 because of a rating downgrade, and which of them are still in stage 2 on 2026-09-30?",
  [text(*still)], list(RC.values()), "4 minutes -> 7 facilities -> exposure_snapshot filter")
q("multihop", "What is the legal name of counterparty CP-0265, and which financial covenants does the credit agreement of its facility set?",
  [text(sql="SELECT legal_name FROM counterparty WHERE counterparty_id = 'CP-0265'"), text("3.5x", "3.0x")], [agreement("F-1356")],
  "counterparty -> credit_facility -> agreement")
q("multihop", "How many days past due was the facility of Farrowdale Garden Centres Ltd on 2026-09-30, and what stage was it in then?",
  [num(snap("F-1257", "days_past_due"), "dpd"), stage_text("F-1257")], [RC["2026-q3"]],
  "borrower name -> counterparty -> F-1257 -> exposure_snapshot")
q("multihop", "Using the downside PD multiplier of the 2026-Q3 scenario report, what downside ECL does facility F-1356 carry on 2026-09-30?",
  [text("1.7"), num(f"SELECT ecl_amount FROM ecl_scenario_result WHERE facility_id = 'F-1356' AND reporting_date = DATE '{LAST}' AND scenario = 'DOWNSIDE'")],
  [SCEN], "scenario report -> ecl_scenario_result")
big = one("SELECT facility_id FROM credit_facility WHERE facility_id IN ('F-1253','F-1257','F-1259','F-1265','F-1285','F-1329','F-1346','F-1356','F-1376','F-1387') ORDER BY committed_amount DESC LIMIT 1")
q("multihop", "Of the facilities that have a credit agreement in the document set, which has the largest committed amount, and in which country is its borrower?",
  [text(big), country(big)],
  [agreement(big)], "10 agreements -> committed amounts -> counterparty country")
q("multihop", "The facility with the largest EAD that moved to stage 2 under the 30 days past due backstop in Q4 2025: what rating grade does it have on 2026-09-30, and what was its origination grade?",
  [text("F-1376"), num(snap("F-1376", "rating_grade"), "grade"), text("6")], [RC["2025-q4"]], "Q4 minutes -> F-1376 -> exposure_snapshot + credit_facility")
q("multihop", "By how much did the overlay for SME commercial real estate increase from Q2 to Q3 2026, and what share of the facility-level ECL on 2026-09-30 is the Q3 overlay?",
  [any_of("150,000", "150000", "150 000", "150k", "0.15 million"), num(400000 / float(one(ECL)), "overlay / ECL")], [RC["2026-q2"], RC["2026-q3"]],
  "Q2 + Q3 minutes -> difference; overlay / exposure_snapshot sum")
q("multihop", "Which risk committee minutes first mention facility F-1376, what trigger moved it then, and how many days past due is it on 2026-09-30?",
  [any_of("RC-2025-Q4", "2025-Q4", "Q4 2025", "fourth quarter of 2025", "2025-12-31"), any_of("40 days", "backstop", "30 days"), dpd_check("F-1376")],
  [RC["2025-q4"]], "minutes (all) -> first mention -> exposure_snapshot")

# -- reasoning (15): computation, comparison, counterfactual ------------------------------------------------------
ecl_last, ecl_q2 = float(one(ECL)), float(one(f"SELECT SUM(ecl_amount) FROM exposure_snapshot WHERE reporting_date = DATE '{Q2}'"))
q("reasoning", "What is the total ECL on 2026-09-30 including the approved management overlay?", [num(ecl_last + 400000)], [RC["2026-q3"]],
  "facility ECL + OV-2026-03")
q("reasoning", "By how much did total ECL change between 2026-06-30 and 2026-09-30, and which stage drove most of the increase?",
  [num(ecl_last - ecl_q2), text("stage 3")], [], "difference of sums; stage 3 +7.6 M while stage 2 fell")
f1356 = conn.run(snap("F-1356", "days_past_due, is_watchlist, is_forborne"))[0]
assert f1356 == [0, False, False], f1356
q("reasoning", "If facility F-1356 had only been downgraded to grade 5 in Q3 2026, which stage would it be in under the credit risk policy?",
  [text("stage 1")], [POLICY, RC["2026-q3"]], "3 -> 5 is 2 grades (< 3); no dpd, watchlist or forbearance -> stage 1")
q("reasoning", "Using the policy formula and the methodology tables, what is the baseline 12-month ECL of an unsecured SME stage 1 facility with EAD EUR 1,000,000 and grade 5?",
  [num(4000)], [POLICY, METHOD], "0.8% x 50% x 1,000,000")
q("reasoning", "What is the probability-weighted PD multiplier across the three scenarios on 2026-09-30?",
  [num(f"SELECT SUM(weight * pd_multiplier) FROM macro_scenario WHERE reporting_date = DATE '{LAST}'")], [SCEN], "0.5x1.0 + 0.15x0.8 + 0.35x1.7")
q("reasoning", "Facility F-1287 is 22 days past due on 2026-09-30. Is its stage 2 allocation consistent with the policy, and why?",
  [text("watchlist")], [WATCH, POLICY], "22 < 30 dpd, but on the watchlist -> SICR trigger 4")
cov = col("SELECT ROUND(100 * SUM(ecl_amount) / SUM(ead), 2) FROM exposure_snapshot GROUP BY reporting_date ORDER BY reporting_date")
q("reasoning", "How did the ECL coverage ratio evolve over the four reporting dates, and in which quarter was it highest?",
  [text("3.08"), any_of("2026-09-30", "Q3 2026", "third quarter", "2026-Q3")], [], f"coverage by date {cov}")
q("reasoning", "What was the average ECL per stage 2 facility on 2026-09-30, and how does it compare with 2026-06-30?",
  [num(f"SELECT AVG(ecl_amount) FROM exposure_snapshot WHERE reporting_date = DATE '{LAST}' AND stage = 2", "Q3"),
   num(f"SELECT AVG(ecl_amount) FROM exposure_snapshot WHERE reporting_date = DATE '{Q2}' AND stage = 2", "Q2")], [])
q("reasoning", "Under Aldervale Bank's policy, which stage applies to a facility that is 35 days past due and whose rating has not changed since origination?",
  [text("stage 2")], [POLICY], "30 dpd backstop")
q("reasoning", "Facility F-1346 cured from default in Q3 2026. What is the earliest reporting date at which it can return to stage 1?",
  [any_of("2026-12-31", "Q4 2026", "fourth quarter", "2026-Q4", "end of 2026", "December 2026")], [POLICY, RC["2026-q3"]], "one-quarter probation")
over = f"SELECT SUM(ecl_amount * (1 - 1 / lgd)) FROM exposure_snapshot WHERE reporting_date = DATE '{LAST}' AND lgd > 1"
q("reasoning", "If the LGD of the facilities in ticket DQ-311 were capped at 100%, by how much would the ECL on 2026-09-30 fall?",
  [num(over)], [RC["2026-q3"]], "ECL is linear in LGD: ECL x (1 - 1/LGD) for each facility")
weighted = (f"SELECT SUM(r.ecl_amount * m.weight) FROM ecl_scenario_result r JOIN macro_scenario m USING (reporting_date, scenario) "
            f"WHERE r.facility_id = 'F-1356' AND r.reporting_date = DATE '{LAST}'")
assert abs(float(one(weighted)) - float(one(snap("F-1356", "ecl_amount")))) < 1, "weighted ECL of F-1356"
q("reasoning", "Recompute the ECL of facility F-1356 on 2026-09-30 from its three scenario ECLs and the scenario weights. Does it match the reported ECL?",
  [num(weighted), any_of("yes", "match", "matches", "consistent", "equal")], [], "sum(weight x scenario ECL)")
best = one(f"SELECT f.product_type FROM exposure_snapshot e JOIN credit_facility f USING (facility_id) WHERE e.reporting_date = DATE '{LAST}' GROUP BY 1 ORDER BY SUM(e.ecl_amount) / SUM(e.ead) DESC LIMIT 1")
q("reasoning", "Which product type has the highest ECL coverage ratio on 2026-09-30?",
  [any_of(best, best.replace("_", " "), best.replace("_", " ").lower())], [], "coverage by product")
n12 = float(one("SELECT COUNT(*) FROM stage_transfer WHERE from_stage = 1 AND to_stage = 2 AND reporting_date > DATE '2025-12-31'"))
n_all = float(one("SELECT COUNT(*) FROM stage_transfer WHERE from_stage = 1 AND to_stage = 2"))
q("reasoning", "How many stage 1 to stage 2 transfers happened during 2026 (Q1 to Q3), and what share of all stage 1 to stage 2 transfers in the data is that?",
  [num(n12, "count"), num(n12 / n_all, "share")], [])
npl_q4 = float(one(NPL.replace(LAST, Q4)))
q("reasoning", "How many percentage points did the NPL ratio rise between 2025-12-31 and 2026-09-30?",
  [num(100 * (float(one(NPL)) - npl_q4))], [RC["2025-q4"], RC["2026-q3"]], "NPL Q3 - NPL Q4 2025, in pp")

# -- rule (5): SHACL must flag the LGD > 100% rows ----------------------------------------------------------------
q("rule", "List the facility id and LGD of the 5 exposures with the highest LGD on 2026-09-30", [text(*dq)])
q("rule", "Which exposures on 2026-09-30 have an LGD above 1?", [text(*dq)])
q("rule", "Show the PD and LGD of facility F-1265 on 2026-09-30", [num(snap("F-1265", "lgd"))])
q("rule", "List all exposure snapshots with LGD greater than 100%", [text(*dq)])
q("rule", "What are the LGD values of facilities F-1265, F-1284 and F-1314 on 2026-09-30?", [num(snap(f, "lgd"), f) for f in dq])

conn.close()
counts = {k: sum(1 for x in Q if x["kind"] == k) for k in dict.fromkeys(x["kind"] for x in Q)}
assert len(Q) == 100, counts
with open(os.path.join(DATA, "golden.jsonl"), "w", encoding="utf-8", newline="\n") as fh:
    for item in Q:
        fh.write(json.dumps(item, ensure_ascii=False) + "\n")
print(f"wrote {len(Q)} questions to golden.jsonl: {counts}")
