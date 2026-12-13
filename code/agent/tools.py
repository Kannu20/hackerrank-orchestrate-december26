"""Deterministic evidence-retrieval tools over the supplied dataset.

Every tool takes the request's `as_of` cutoff and never returns a record
reported after it. Each call is recorded in a ToolTrace so the evaluator can
audit which evidence the agent retrieved.
"""
import csv
import json
import os
import sqlite3
from collections import defaultdict

DATASET = os.environ.get(
    "CAMPAIGN_DATASET_DIR",
    os.path.join(os.path.dirname(__file__), "..", "..", "dataset"),
)


def _rows(db, sql, args=()):
    con = sqlite3.connect(os.path.join(DATASET, db))
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(sql, args).fetchall()]
    finally:
        con.close()


class Store:
    """Loads every table once; tools filter in memory (dataset is small)."""

    def __init__(self):
        self.ads = {r["ad_id"]: r for r in _rows("ads.sqlite", "select * from ads")}
        self.scopes = {r["scope_id"]: r for r in _rows("case_scopes.sqlite", "select * from case_scopes")}
        self.deliveries = _rows("delivery_report.sqlite", "select * from delivery_report")
        self.outcomes = _rows("outcome_reports.sqlite", "select * from outcome_reports")
        self.secondary = _rows("secondary_reports.sqlite", "select * from secondary_reports")
        self.limits = _rows("ad_limits.sqlite", "select * from ad_limits")
        self.ab = _rows("ab_tests.sqlite", "select * from ab_tests")
        self.segments = _rows("video_segment_metrics.sqlite", "select * from video_segment_metrics")
        self.scopes_by_case = defaultdict(list)
        for s in self.scopes.values():
            if s["case_id"]:
                self.scopes_by_case[s["case_id"]].append(s)
        self.deliv_by_scope = defaultdict(list)
        self.deliv = {}
        for d in self.deliveries:
            self.deliv_by_scope[d["scope_id"]].append(d)
            self.deliv[d["delivery_id"]] = d
        self.out_by_deliv = defaultdict(list)
        for o in self.outcomes:
            self.out_by_deliv[o["delivery_id"]].append(o)
        self.sec_by_deliv = defaultdict(list)
        for o in self.secondary:
            self.sec_by_deliv[o["delivery_id"]].append(o)
        self.seg_by_deliv = defaultdict(list)
        for o in self.segments:
            self.seg_by_deliv[o["delivery_id"]].append(o)
        self.briefs = {}
        bdir = os.path.join(DATASET, "campaign_briefs")
        for fn in os.listdir(bdir):
            with open(os.path.join(bdir, fn), encoding="utf-8") as fh:
                self.briefs[fn[:-3]] = fh.read()


def load_requests(path):
    with open(path, encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


class ToolTrace:
    def __init__(self, case_id):
        self.case_id = case_id
        self.steps = []

    def log(self, tool, args, summary):
        self.steps.append({"tool": tool, "args": args, "result": summary})


class Tools:
    """Tool API the planner (and optional LLM step) uses for one request."""

    def __init__(self, store, request, trace):
        self.s = store
        self.r = request
        self.as_of = request["as_of"]
        self.t = trace

    # -- brief -------------------------------------------------------------
    def get_brief(self):
        cid = self.r["campaign_id"]
        text = None
        for k, v in self.s.briefs.items():
            if f"`{cid}`" in v or cid in v.split("\n", 6)[-1][:400] or cid in v:
                text = (k, v)
                break
        self.t.log("get_brief", {"campaign_id": cid}, {"found": bool(text), "file": text[0] if text else None})
        return text

    # -- scopes ------------------------------------------------------------
    def get_case_scopes(self):
        sc = sorted(self.s.scopes_by_case.get(self.r["case_id"], []), key=lambda x: x["scope_id"])
        self.t.log("get_case_scopes", {"case_id": self.r["case_id"]},
                   [{k: s[k] for k in ("scope_id", "region", "eligible", "max_spend_usd")} for s in sc])
        return sc

    # -- deliveries & reports ---------------------------------------------
    def get_deliveries(self, scope_id):
        ds = [d for d in self.s.deliv_by_scope.get(scope_id, []) if d["delivery_date"] <= self.as_of]
        ds.sort(key=lambda d: (d["delivery_date"], d["delivery_id"]))
        self.t.log("get_deliveries", {"scope_id": scope_id, "as_of": self.as_of},
                   [d["delivery_id"] for d in ds])
        return ds

    def latest_outcome(self, delivery_id, event):
        """Latest snapshot visible at cutoff for `event`. Returns (row, status)."""
        rows = [o for o in self.s.out_by_deliv.get(delivery_id, [])
                if o["event"] == event and o["reported_on"] <= self.as_of]
        if not rows:
            return None, "unavailable"
        rows.sort(key=lambda o: (o["reported_on"], o["report_id"]))
        row = rows[-1]
        if row["count"] is None:
            return row, "pending"
        return row, "confirmed"

    def funnel(self, delivery_id):
        rows = [o for o in self.s.out_by_deliv.get(delivery_id, [])
                if o["stage"] == "funnel" and o["reported_on"] <= self.as_of]
        best = {}
        for o in sorted(rows, key=lambda o: (o["reported_on"], o["report_id"])):
            best[o["event"]] = o
        return list(best.values())

    def latest_secondary(self, delivery_id, metric):
        rows = [o for o in self.s.sec_by_deliv.get(delivery_id, [])
                if o["metric"] == metric and o["reported_on"] <= self.as_of]
        if not rows:
            return None, "unavailable"
        rows.sort(key=lambda o: (o["reported_on"], o["report_id"]))
        row = rows[-1]
        if row["numerator"] is None:
            return row, "pending"
        if not row["denominator"]:
            return row, "unavailable"
        return row, "confirmed"

    def get_ad_limits(self, scope_id, ad_id):
        rows = [l for l in self.s.limits if l["scope_id"] == scope_id and l["ad_id"] == ad_id
                and l["reported_on"] <= self.as_of]
        rows.sort(key=lambda l: (l["reported_on"], l["effective_on"], l["limit_id"]))
        return rows

    def get_ab_tests(self, delivery_ids):
        dset = set(delivery_ids)
        comps = defaultdict(list)
        for row in self.s.ab:
            comps[row["comparison_id"]].append(row)
        out = {}
        for cid, rows in comps.items():
            if any(r["delivery_id"] in dset for r in rows) and all(r["reported_on"] <= self.as_of for r in rows):
                out[cid] = sorted(rows, key=lambda r: (r["arm_id"], r["delivery_id"]))
        self.t.log("get_ab_tests", {"n_deliveries": len(dset)}, sorted(out))
        return out

    def get_video_segments(self, delivery_id):
        segs = [s for s in self.s.seg_by_deliv.get(delivery_id, []) if s["reported_on"] <= self.as_of]
        return sorted(segs, key=lambda s: s["segment_start_ms"])

    def get_ad(self, ad_id):
        return self.s.ads.get(ad_id)
