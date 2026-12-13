"""Independent evaluator for the campaign agent.

It does NOT import the agent. It re-reads the dataset, recomputes every metric
from raw records with its own code, and audits each plan in three stages:

  Evidence  - brief and case scopes retrieved (agent trace), every cited source
              exists, belongs to the case/campaign and was visible by as_of.
  Reasoning - decision metrics recomputed from the right records (spend,
              outcomes, rates, statuses); analyzed A/B tests exist, are complete
              by the cutoff and their arm figures match; proposed tests carry
              arms/varied/held_fixed/decision_rule and correct cost arithmetic.
  Decision  - allocations reconcile to budget, use eligible case scopes and
              campaign ads, respect scope caps, ad limits, shared caps, minimum
              outcome rules and the secondary limit with settled evidence.

Usage:
    python code/evaluation/main.py                       # scored run -> evaluation.md
    python code/evaluation/main.py --requests dataset/sample_marketing_requests.csv \
        --output sample_run.csv --reference dataset/sample_output.csv --report sample_eval.md
"""
import argparse
import csv
import json
import math
import os
import re
import sqlite3
from collections import Counter, defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
DATA = os.environ.get("CAMPAIGN_DATASET_DIR", os.path.join(ROOT, "dataset"))
HEADER = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
          "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]


def q(db, sql):
    con = sqlite3.connect(os.path.join(DATA, db))
    con.row_factory = sqlite3.Row
    out = [dict(r) for r in con.execute(sql)]
    con.close()
    return out


class Data:
    def __init__(self):
        self.ads = {r["ad_id"]: r for r in q("ads.sqlite", "select * from ads")}
        self.scopes = {r["scope_id"]: r for r in q("case_scopes.sqlite", "select * from case_scopes")}
        self.deliv = {r["delivery_id"]: r for r in q("delivery_report.sqlite", "select * from delivery_report")}
        self.outc = {r["report_id"]: r for r in q("outcome_reports.sqlite", "select * from outcome_reports")}
        self.sec = {r["report_id"]: r for r in q("secondary_reports.sqlite", "select * from secondary_reports")}
        self.lim = {r["limit_id"]: r for r in q("ad_limits.sqlite", "select * from ad_limits")}
        self.seg = {r["segment_report_id"]: r for r in q("video_segment_metrics.sqlite", "select * from video_segment_metrics")}
        self.ab = defaultdict(list)
        for r in q("ab_tests.sqlite", "select * from ab_tests"):
            self.ab[r["comparison_id"]].append(r)
        self.d_by_scope = defaultdict(list)
        for d in self.deliv.values():
            self.d_by_scope[d["scope_id"]].append(d)
        self.o_by_d = defaultdict(list)
        for o in self.outc.values():
            self.o_by_d[o["delivery_id"]].append(o)
        self.s_by_d = defaultdict(list)
        for o in self.sec.values():
            self.s_by_d[o["delivery_id"]].append(o)

    # visibility date of any source id
    def visible_on(self, sid):
        for tbl, key in ((self.outc, "reported_on"), (self.sec, "reported_on"), (self.lim, "reported_on"),
                         (self.seg, "reported_on"), (self.deliv, "delivery_date")):
            if sid in tbl:
                return tbl[sid][key]
        if sid in self.ab:
            return max(r["reported_on"] for r in self.ab[sid])
        return None

    def exists(self, sid, req):
        if sid in (req["case_id"], req["campaign_id"]):
            return True
        return any(sid in t for t in (self.outc, self.sec, self.lim, self.seg, self.deliv, self.ab, self.scopes, self.ads))


def latest(rows, as_of):
    rows = [r for r in rows if r["reported_on"] <= as_of]
    return sorted(rows, key=lambda r: (r["reported_on"], r["report_id"]))[-1] if rows else None


def recompute(D, req, ad, sid):
    """Independent pooled metrics for one ad in one scope."""
    as_of = req["as_of"]
    spend, outs, num, den = 0.0, 0, 0, 0
    ost, sst = "confirmed", "confirmed"
    for d in D.d_by_scope.get(sid, []):
        if d["ad_id"] != ad or d["delivery_date"] > as_of:
            continue
        spend += d["spend_usd"]
        o = latest([x for x in D.o_by_d[d["delivery_id"]] if x["event"] == req["success_event"]], as_of)
        if o is None:
            ost = "unavailable" if ost == "confirmed" else ost
        elif o["count"] is None:
            ost = "pending"
        else:
            outs += o["count"]
        s = latest([x for x in D.s_by_d[d["delivery_id"]] if x["metric"] == req["secondary_metric"]], as_of)
        if s is None:
            sst = "unavailable" if sst == "confirmed" else sst
        elif s["numerator"] is None:
            sst = "pending"
        else:
            num += s["numerator"]
            den += s["denominator"]
    rate = round(100.0 * num / den, 2) if sst == "confirmed" and den else None
    return {"spend": round(spend, 2), "outcomes": outs, "ost": ost, "sst": sst, "rate": rate}


def ok_limit(v, op, lim):
    return {"<=": v <= lim + 1e-9, ">=": v >= lim - 1e-9, "<": v < lim, ">": v > lim}[op]


INACTIVE = re.compile(r"not approved|superseded|next[- ]cycle|next release|next allocation window|next booking proposal", re.I)


def active_limit(D, sid, ad, as_of):
    rows = [l for l in D.lim.values() if l["scope_id"] == sid and l["ad_id"] == ad
            and l["reported_on"] <= as_of and l["effective_on"] <= as_of and not INACTIVE.search(l["reason"])]
    return sorted(rows, key=lambda l: (l["effective_on"], l["reported_on"], l["limit_id"]))[-1] if rows else None


def is_arr_of_obj(v):
    return isinstance(v, list) and all(isinstance(x, dict) for x in v)


def evaluate_case(D, req, row, trace):
    ev, rs, dc = [], [], []        # findings per stage: (severity, text)
    steps = []
    budget = float(req["budget_usd"])
    as_of = req["as_of"]
    op, lim = req["secondary_operator"], float(req["secondary_limit_pct"])
    cols = {}
    for c in HEADER[1:]:
        if c.endswith("_json"):
            try:
                cols[c] = json.loads(row[c])
            except Exception as e:  # noqa: BLE001
                return "FAIL", [f"{c} is not valid JSON: {e}"], ["parse"]
            if not is_arr_of_obj(cols[c]):
                dc.append(("FAIL", f"{c} is not an array of objects"))
    case_scopes = {s["scope_id"]: s for s in D.scopes.values() if s["case_id"] == req["case_id"]}

    # ---------------- Evidence ----------------
    tools = Counter(s["tool"] for s in (trace or {}).get("steps", []))
    steps.append(f"trace tools: {dict(tools)}" if trace else "no agent trace found")
    llm_steps = [x["result"] for x in (trace or {}).get("steps", []) if x["tool"] == "llm_refine"]
    if llm_steps:
        r0 = llm_steps[0]
        steps.append(f"LLM text step: {r0.get('status')}" + (" (cached response)" if r0.get("cached") else "")
                     + (f"; {r0['issue']}" if r0.get("issue") else "") + (f"; error {r0['error']}" if r0.get("error") else ""))
    elif trace:
        steps.append("LLM text step: not needed for this question")
    if not trace:
        ev.append(("WARN", "agent trace missing"))
    else:
        if not tools.get("get_brief"):
            ev.append(("FAIL", "brief not retrieved"))
        if not tools.get("get_case_scopes"):
            ev.append(("FAIL", "case scopes not retrieved"))
        scopes_seen = {x["scope_id"] for s in trace["steps"] if s["tool"] == "get_case_scopes" for x in s["result"]}
        if scopes_seen != set(case_scopes):
            ev.append(("FAIL", "retrieved scopes differ from the case's scopes"))
    refs = cols.get("evidence_refs_json", [])
    bad_ref, late_ref = [], []
    for r in refs:
        sid = r.get("source_id")
        if not D.exists(sid, req):
            bad_ref.append(sid)
            continue
        vo = D.visible_on(sid)
        if vo and vo > as_of:
            late_ref.append(sid)
        if sid in D.scopes and sid not in case_scopes:
            bad_ref.append(sid)
    if bad_ref:
        ev.append(("FAIL", f"unknown/foreign sources cited: {bad_ref[:5]}"))
    if late_ref:
        ev.append(("FAIL", f"sources reported after cutoff cited: {late_ref[:5]}"))
    if not refs:
        ev.append(("FAIL", "no evidence cited"))
    steps.append(f"{len(refs)} citations checked against dataset and cutoff {as_of}")

    # ---------------- Reasoning ----------------
    mism = 0
    for m in cols.get("decision_metrics_json", []):
        ad, sid = m.get("ad_variant_id"), (m.get("scope") or {}).get("scope_id")
        if sid not in case_scopes:
            rs.append(("FAIL", f"metric for scope outside case: {sid}"))
            continue
        x = recompute(D, req, ad, sid)
        p, s = m.get("primary", {}), m.get("secondary", {})
        if p.get("status") != x["ost"] and not (x["ost"] == "confirmed" and p.get("status") == "unavailable"):
            mism += 1
        if x["ost"] == "confirmed" and req["objective"] == "cost_per_outcome" and x["outcomes"]:
            if p.get("value") is None or abs(p["value"] - round(x["spend"] / x["outcomes"], 2)) > 0.011:
                mism += 1
        if req["objective"] == "max_confirmed_outcomes" and x["ost"] == "confirmed" and p.get("value") != x["outcomes"]:
            mism += 1
        if s.get("status") != x["sst"]:
            mism += 1
        if x["rate"] is not None and (s.get("value") is None or abs(s["value"] - x["rate"]) > 0.011):
            mism += 1
        if x["rate"] is not None and s.get("meets_limit") != ok_limit(x["rate"], op, lim):
            mism += 1
        if x["sst"] != "confirmed" and s.get("meets_limit") is not None:
            mism += 1
    if mism:
        rs.append(("FAIL", f"{mism} decision-metric values disagree with recomputation"))
    steps.append(f"recomputed {len(cols.get('decision_metrics_json', []))} metric rows, {mism} mismatches")

    for c in cols.get("comparisons_json", []):
        for k in ("arms", "varied", "held_fixed"):
            if not isinstance(c.get(k), list) or not c.get(k):
                rs.append(("FAIL", f"comparison missing {k}"))
        if c.get("status") == "analyzed":
            cid = c.get("comparison_id")
            if cid not in D.ab:
                rs.append(("FAIL", f"analyzed comparison {cid} not in dataset"))
                continue
            if max(r["reported_on"] for r in D.ab[cid]) > as_of:
                rs.append(("FAIL", f"comparison {cid} not complete by cutoff"))
            if not c.get("finding"):
                rs.append(("FAIL", f"comparison {cid} has no finding"))
            for a in c.get("arm_results", []):
                spend = sum(D.deliv[d]["spend_usd"] for d in a.get("delivery_ids", []) if d in D.deliv)
                if abs(spend - (a.get("spend_usd") or 0)) > 0.011:
                    rs.append(("FAIL", f"{cid} {a.get('arm_id')} spend does not match deliveries"))
        elif c.get("status") == "proposed":
            if not c.get("decision_rule"):
                rs.append(("FAIL", "proposed test lacks a decision rule"))
            if "estimated_cost_usd" in c:
                avail = c.get("available_for_test_usd")
                ua = float(row["unallocated_budget_usd"])
                if avail is None or abs(avail - ua) > 0.011:
                    rs.append(("WARN", "available_for_test_usd differs from rollout remainder"))
                if c.get("fits_budget") is not None and avail is not None and \
                        c["fits_budget"] != (avail >= c["estimated_cost_usd"] - 1e-9):
                    rs.append(("FAIL", "fits_budget inconsistent with its own numbers"))
            if re.search(r"per arm|each arm", req["question"], re.I) and "estimated_cost_usd" not in c:
                rs.append(("WARN", "request gives test prices but no cost estimate"))
        else:
            rs.append(("FAIL", f"comparison status {c.get('status')!r} invalid"))
    proposed = [c for c in cols.get("comparisons_json", []) if c.get("status") == "proposed"]
    zr = re.search(r"follow-up creative test for (ad_\d+) only if the current cohort has a settled count of zero", req["question"])
    if zr:
        target = zr.group(1)
        zero = any(recompute(D, req, target, sid)["ost"] == "confirmed" and recompute(D, req, target, sid)["outcomes"] == 0
                   for sid in case_scopes if any(d["ad_id"] == target for d in D.d_by_scope.get(sid, [])))
        steps.append(f"conditional test rule: {target} settled zero = {zero}")
        if zero and not proposed:
            rs.append(("FAIL", f"{target} has a settled zero count but no follow-up test was proposed"))
        if not zero and proposed:
            rs.append(("FAIL", f"test proposed although {target} does not have a settled zero count"))
    elif re.search(r"propos|follow-up|future test|experiment", req["question"], re.I) and not proposed:
        rs.append(("WARN", "question asks for a test but none proposed"))
    for cr in cols.get("creative_recommendations_json", []):
        src = cr.get("source_id")
        if src and src not in {r.get("source_id") for r in refs}:
            rs.append(("WARN", f"creative source {src} not cited in evidence_refs"))
        if cr.get("ad_variant_id") and cr["ad_variant_id"] not in D.ads:
            rs.append(("FAIL", f"creative for unknown ad {cr['ad_variant_id']}"))
    if not (row.get("rationale") or "").strip():
        rs.append(("FAIL", "empty rationale"))

    # ---------------- Decision ----------------
    allocs = cols.get("allocations_json", [])
    total = 0.0
    scope_sum = defaultdict(float)
    ad_sum = defaultdict(float)
    qmin = re.search(r"Require at least (\d+) confirmed outcomes", req["question"])
    for a in allocs:
        ad, sid, usd = a.get("ad_variant_id"), (a.get("scope") or {}).get("scope_id"), a.get("allocation_usd")
        if not isinstance(usd, (int, float)) or usd <= 0:
            dc.append(("FAIL", f"non-positive allocation {a}"))
            continue
        total += usd
        sc = case_scopes.get(sid)
        if not sc:
            dc.append(("FAIL", f"{sid} is not a scope of this case"))
            continue
        if sc["eligible"] != 1:
            dc.append(("FAIL", f"{sid} is ineligible"))
        if ad not in D.ads or D.ads[ad]["campaign_id"] != req["campaign_id"] or D.ads[ad]["ad_source"] != "campaign":
            dc.append(("FAIL", f"{ad} is not a campaign ad for {req['campaign_id']}"))
        scope_sum[sid] += usd
        ad_sum[(sid, ad)] += usd
        x = recompute(D, req, ad, sid)
        if x["ost"] != "confirmed":
            dc.append(("FAIL", f"{ad}/{sid} funded without settled outcomes"))
        if x["rate"] is None:
            dc.append(("FAIL", f"{ad}/{sid} funded without a settled secondary rate"))
        elif not ok_limit(x["rate"], op, lim):
            dc.append(("FAIL", f"{ad}/{sid} breaks the secondary limit ({x['rate']}%)"))
        if qmin and x["outcomes"] < int(qmin.group(1)):
            dc.append(("FAIL", f"{ad}/{sid} has fewer than {qmin.group(1)} confirmed outcomes"))
        al = active_limit(D, sid, ad, as_of)
        if al and al["max_spend_usd"] is not None and ad_sum[(sid, ad)] > al["max_spend_usd"] + 1e-9:
            dc.append(("FAIL", f"{ad}/{sid} exceeds ad limit {al['limit_id']} (${al['max_spend_usd']:g})"))
    for sid, v in scope_sum.items():
        cap = case_scopes[sid]["max_spend_usd"]
        if cap is not None and v > cap + 1e-9:
            dc.append(("FAIL", f"{sid} allocation ${v:g} exceeds scope cap ${cap:g}"))
    m = re.search(r"shared cap covers ((?:ad_\d+(?:,\s*|\s+and\s+)?)+)", req["question"])
    if m:
        ads = set(re.findall(r"ad_\d+", m.group(1)))
        vals = sorted((d, float(v)) for d, v in re.findall(
            r"shared cap published and effective on (\d{4}-\d\d-\d\d) (?:is|was) \$(\d+(?:\.\d+)?)", req["question"]) if d <= as_of)
        if vals:
            used = sum(a["allocation_usd"] for a in allocs if a.get("ad_variant_id") in ads)
            if used > vals[-1][1] + 1e-9:
                dc.append(("FAIL", f"shared cap ${vals[-1][1]:g} exceeded (${used:g})"))
    ua = float(row["unallocated_budget_usd"])
    if abs(total + ua - budget) > 0.011:
        dc.append(("FAIL", f"allocations ${total:g} + unallocated ${ua:g} != budget ${budget:g}"))
    if ua < -1e-9:
        dc.append(("FAIL", "negative unallocated budget"))
    steps.append(f"{len(allocs)} allocations totalling ${total:g}; unallocated ${ua:g} of ${budget:g}")

    # missed opportunity: an eligible, settled, limit-passing ad with room left unfunded
    if ua >= 1 and not re.search(r"full-budget alternatives", req["question"]):
        for sid, sc in case_scopes.items():
            if sc["eligible"] != 1:
                continue
            room = (sc["max_spend_usd"] if sc["max_spend_usd"] is not None else budget) - scope_sum.get(sid, 0)
            if room < 1:
                continue
            for ad in {d["ad_id"] for d in D.d_by_scope.get(sid, [])}:
                x = recompute(D, req, ad, sid)
                al = active_limit(D, sid, ad, as_of)
                ad_room = (al["max_spend_usd"] - ad_sum.get((sid, ad), 0)) if al and al["max_spend_usd"] is not None else room
                if al and al["remaining_capacity"] == 0:
                    ad_room = 0
                if x["ost"] == "confirmed" and x["outcomes"] > 0 and x["rate"] is not None and ok_limit(x["rate"], op, lim) \
                        and min(room, ad_room) >= 1 and (not qmin or x["outcomes"] >= int(qmin.group(1))) \
                        and req["objective"] != "net_value" and not m:
                    dc.append(("WARN", f"{ad}/{sid} passes every check and has ${min(room, ad_room):g} room but budget left unallocated"))
                    break

    findings = [("Evidence",) + f for f in ev] + [("Reasoning",) + f for f in rs] + [("Decision",) + f for f in dc]
    if any(f[1] == "FAIL" for f in findings):
        verdict = "FAIL"
    elif any(f[1] == "WARN" for f in findings):
        verdict = "WARN"
    else:
        verdict = "PASS"
    reasons = [f"[{s}] {lvl}: {t}" for s, lvl, t in findings] or ["All evidence, reasoning and decision checks passed."]
    return verdict, reasons, steps


def reference_agreement(rows, ref_path):
    ref = {}
    with open(ref_path, encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            ref[r["case_id"]] = r
    exact, n = 0, 0
    detail = {}
    for cid, row in rows.items():
        if cid not in ref:
            continue
        n += 1
        mine = sorted((a["ad_variant_id"], a["scope"]["scope_id"], a["allocation_usd"]) for a in json.loads(row["allocations_json"]))
        exp = sorted((a["ad_variant_id"], a["scope"]["scope_id"], a["allocation_usd"]) for a in json.loads(ref[cid]["allocations_json"]))
        same = mine == exp and abs(float(row["unallocated_budget_usd"]) - float(ref[cid]["unallocated_budget_usd"])) < 0.011
        exact += same
        detail[cid] = same
    return exact, n, detail


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--requests", default=os.path.join(DATA, "marketing_requests.csv"))
    ap.add_argument("--output", default=os.path.join(ROOT, "output.csv"))
    ap.add_argument("--traces", default=os.path.join(os.path.dirname(HERE), "traces"))
    ap.add_argument("--reference", default=None, help="worked plans to compare allocations against")
    ap.add_argument("--report", default=os.path.join(HERE, "evaluation.md"))
    args = ap.parse_args()

    D = Data()
    with open(args.requests, encoding="utf-8") as fh:
        reqs = list(csv.DictReader(fh))
    with open(args.output, encoding="utf-8", newline="") as fh:
        raw = fh.read()
    fmt = []
    if "\r\n" in raw:
        fmt.append("output uses CRLF line endings")
    rdr = list(csv.reader(raw.splitlines()))
    if rdr[0] != HEADER:
        fmt.append("header does not match the output contract")
    rows = {r["case_id"]: r for r in csv.DictReader(raw.splitlines())}
    missing = [r["case_id"] for r in reqs if r["case_id"] not in rows]
    extra = [c for c in rows if c not in {r["case_id"] for r in reqs}]
    if missing:
        fmt.append(f"{len(missing)} request case_ids missing")
    if extra:
        fmt.append(f"{len(extra)} unexpected case_ids")
    if len(rdr) - 1 != len(reqs):
        fmt.append(f"{len(rdr)-1} data rows for {len(reqs)} requests")

    results = []
    for req in reqs:
        row = rows.get(req["case_id"])
        if row is None:
            results.append((req["case_id"], "FAIL", ["row missing from output"], []))
            continue
        tp = os.path.join(args.traces, f"{req['case_id']}.json")
        trace = json.load(open(tp, encoding="utf-8")) if os.path.exists(tp) else None
        v, reasons, steps = evaluate_case(D, req, row, trace)
        results.append((req["case_id"], v, reasons, steps))

    counts = Counter(v for _, v, _, _ in results)
    agree = reference_agreement(rows, args.reference) if args.reference else None
    lines = ["# Evaluation report", "",
             f"Requests: `{os.path.relpath(args.requests, ROOT)}`  ",
             f"Output: `{os.path.relpath(args.output, ROOT)}`  ",
             f"Evaluator: `code/evaluation/main.py` (independent recomputation from the raw dataset; does not import the agent)", "",
             "## Summary", "",
             f"- Cases evaluated: {len(results)}",
             f"- PASS: {counts['PASS']}  WARN: {counts['WARN']}  FAIL: {counts['FAIL']}",
             f"- File-level checks: {'; '.join(fmt) if fmt else 'header, row count, case_id coverage and LF line endings all correct'}"]
    if agree:
        lines.append(f"- Allocation agreement with reference plans: {agree[0]}/{agree[1]} exact (ads, scopes, amounts and unallocated)")
    reason_counts = Counter(re.sub(r"\d+(\.\d+)?|ad_\d+|scope_\d+|case_\d+", "#", r.split(": ", 1)[-1])[:90]
                            for _, v, rs, _ in results if v != "PASS" for r in rs)
    if reason_counts:
        lines += ["", "### Most common findings", ""]
        lines += [f"- {n} x {t}" for t, n in reason_counts.most_common(12)]
    llm_stat = Counter()
    for _, _, _, st in results:
        for x in st:
            if x.startswith("LLM text step:"):
                llm_stat[x.split(":", 1)[1].split(";")[0].strip()] += 1
    if llm_stat:
        lines += ["", "### LLM text step per case (from the agent traces)", ""] + [f"- {k}: {v}" for k, v in sorted(llm_stat.items())]
    lines += ["", "### Scope and limitations", "",
              "This evaluator recomputes every number and checks every hard constraint and citation independently of the agent. "
              "It does not judge whether free-text recommendations fully answer the intent of each question, and it reads the "
              "ad-limit note wording (superseded / next release / not approved) the same way the agent does; that reading was "
              "validated on the 37 worked plans, where it raises no hard-rule failure on the official answers. A PASS therefore "
              "means the plan is feasible, correctly calculated and evidence-backed, not that it is the best possible answer."]
    lines += ["", "## How verdicts are decided", "",
              "- **FAIL**: a hard rule is broken (ineligible scope, cap or limit exceeded, secondary limit broken or unsettled, budget does not reconcile, evidence after cutoff, metric miscalculated, malformed JSON).",
              "- **WARN**: plan is valid but incomplete or questionable (no test proposed where asked, missing cost estimate, possible unused room).",
              "- **PASS**: every check passed.", "",
              "## Per-case verdicts", "",
              "| case_id | verdict | reasons | relevant steps |", "| --- | --- | --- | --- |"]
    for cid, v, reasons, steps in results:
        extra = ""
        if agree and cid in agree[2]:
            extra = " Reference allocation: " + ("match." if agree[2][cid] else "differs.")
        lines.append(f"| {cid} | {v} | {'<br>'.join(x.replace('|', '/') for x in reasons)}{extra} | {'<br>'.join(s.replace('|', '/') for s in steps)} |")
    with open(args.report, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")
    print(f"PASS {counts['PASS']} WARN {counts['WARN']} FAIL {counts['FAIL']}; report -> {args.report}")
    if fmt:
        print("File-level issues:", fmt)
    if agree:
        print(f"Reference allocation agreement: {agree[0]}/{agree[1]}")


if __name__ == "__main__":
    main()
