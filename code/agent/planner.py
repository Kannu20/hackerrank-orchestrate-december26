"""Deterministic campaign planner.

All money, eligibility and limit arithmetic lives here in plain Python.
"""
import math
import re
from collections import defaultdict

from .tools import Tools


def r2(x):
    return None if x is None else round(float(x) + 0.0, 2)


def fnum(x):
    if x in (None, ""):
        return None
    return float(x)


def passes(value, op, limit):
    if value is None:
        return None
    if op == "<=":
        return value <= limit + 1e-9
    if op == ">=":
        return value >= limit - 1e-9
    if op == "<":
        return value < limit
    if op == ">":
        return value > limit
    raise ValueError(op)


class Candidate:
    """Pooled evidence for one ad in one scope."""

    def __init__(self, ad_id, scope):
        self.ad_id = ad_id
        self.scope = scope
        self.deliveries = []
        self.spend = 0.0
        self.outcomes = 0
        self.outcome_status = "confirmed"
        self.sec_num = 0
        self.sec_den = 0
        self.sec_status = "confirmed"
        self.outcome_refs = []
        self.secondary_refs = []
        self.primary_value = None
        self.secondary_value = None
        self.meets = None
        self.cap = None
        self.limit_refs = []

    @property
    def key(self):
        return (self.ad_id, self.scope["scope_id"])


STATUS_RANK = {"confirmed": 0, "partial_window": 1, "pending": 2, "unavailable": 3}


def worst(a, b):
    return a if STATUS_RANK[a] >= STATUS_RANK[b] else b


def unit_values_from_question(question):
    """Per-ad unit values written in the question, e.g. '$22 per qualifying unit for ad_09 and $25 for ad_11'."""
    vals = {}
    for m in re.finditer(r"\$(\d+(?:\.\d+)?)\s*(?:per [a-z ]+?)?\s*for\s+(ad_\d+)", question):
        vals[m.group(2)] = float(m.group(1))
    return vals


def parse_shared_cap(question, as_of):
    """'The shared cap covers ad_1 and ad_2 together. The shared cap published and
    effective on D is $N.' Several dated values may appear; the latest one effective
    by the cutoff applies."""
    m = re.search(r"shared cap covers ((?:ad_\d+(?:,\s*|\s+and\s+)?)+)", question)
    if not m:
        return None
    ads = re.findall(r"ad_\d+", m.group(1))
    vals = [(d, float(v)) for d, v in re.findall(
        r"shared cap published and effective on (\d{4}-\d\d-\d\d) (?:is|was) \$(\d+(?:\.\d+)?)", question)]
    vals = [x for x in vals if x[0] <= as_of]
    if not vals:
        return None
    d, v = sorted(vals)[-1]
    return {"ads": ads, "cap": v, "effective_on": d}


NOT_IN_FORCE = re.compile(r"not approved|superseded|next[- ]cycle|next release|next allocation window|next booking proposal", re.I)
CONTRIB = re.compile(r"[Cc]ontribution is \$(\d+(?:\.\d+)?) per qualifying", re.I)


class Planner:
    def __init__(self, store, request, trace):
        self.s = store
        self.r = request
        self.trace = trace
        self.t = Tools(store, request, trace)
        self.budget = float(request["budget_usd"])
        self.op = request["secondary_operator"]
        self.limit = float(request["secondary_limit_pct"])
        self.objective = request["objective"]
        q = request["question"]
        self.unit_values = unit_values_from_question(q)
        m = re.search(r"Require at least (\d+) confirmed outcomes", q)
        self.min_outcomes = int(m.group(1)) if m else 0
        self.shared_cap = parse_shared_cap(q, request["as_of"])
        self.reservation = bool(re.search(r"full-budget alternatives", q))
        self.incentive = fnum(request["incentive_cost_usd"]) or 0.0

    # ------------------------------------------------------------------
    def gather(self):
        self.brief = self.t.get_brief()
        self.scopes = self.t.get_case_scopes()
        self.cands = {}
        self.all_deliveries = []
        for sc in self.scopes:
            for d in self.t.get_deliveries(sc["scope_id"]):
                self.all_deliveries.append(d)
                c = self.cands.setdefault((d["ad_id"], sc["scope_id"]), Candidate(d["ad_id"], sc))
                c.deliveries.append(d)
                c.spend += d["spend_usd"]
                orow, ost = self.t.latest_outcome(d["delivery_id"], self.r["success_event"])
                if orow:
                    c.outcome_refs.append(orow)
                if ost == "confirmed":
                    c.outcomes += orow["count"]
                c.outcome_status = worst(c.outcome_status, ost)
                srow, sst = self.t.latest_secondary(d["delivery_id"], self.r["secondary_metric"])
                if srow:
                    c.secondary_refs.append(srow)
                if sst == "confirmed":
                    c.sec_num += srow["numerator"]
                    c.sec_den += srow["denominator"]
                c.sec_status = worst(c.sec_status, sst)
        for c in self.cands.values():
            self._cap(c)
            self._metrics(c)
            if c.cap is not None and c.cap > 0 and self.objective == "cost_per_outcome":
                pass
        self.trace.log("compute_metrics", {"n_candidates": len(self.cands)}, [
            {"ad": c.ad_id, "scope": c.scope["scope_id"], "spend": c.spend, "outcomes": c.outcomes,
             "primary": c.primary_value, "secondary": c.secondary_value, "meets": c.meets,
             "status": [c.outcome_status, c.sec_status], "cap": c.cap}
            for c in sorted(self.cands.values(), key=lambda c: c.key)])

    def _metrics(self, c):
        if c.outcome_status == "confirmed":
            if self.objective == "cost_per_outcome":
                c.primary_value = r2(c.spend / c.outcomes) if c.outcomes else None
            elif self.objective == "max_confirmed_outcomes":
                c.primary_value = c.outcomes
            elif self.objective == "net_value":
                self._net_value(c)
        if c.sec_status == "confirmed" and c.sec_den:
            c.secondary_value = r2(100.0 * c.sec_num / c.sec_den)
            c.meets = passes(c.secondary_value, self.op, self.limit)

    def unit_value(self, c):
        """Per-outcome value: signed per-ad terms > per-ad values in the question > request value."""
        if getattr(c, "contribution", None):
            return c.contribution[0] - self.incentive, c.contribution[1]
        if c.ad_id in self.unit_values:
            return self.unit_values[c.ad_id], self.r["case_id"]
        v = fnum(self.r["outcome_value_usd"])
        if v is None:
            return None, None
        return v - self.incentive, self.r["case_id"]

    def _net_value(self, c):
        v, src = self.unit_value(c)
        c.value_source = src
        c.unit_value = v
        c.projected_outcomes = None
        if v is None:
            c.primary_value = None
            return
        if self.reservation:
            price = c.scope["max_spend_usd"] if c.scope["max_spend_usd"] is not None else self.budget
            price = min(price, self.budget)
            c.projected_outcomes = math.floor(price * c.outcomes / c.spend + 1e-9) if c.spend else 0
            c.primary_value = r2(c.projected_outcomes * v - price)
        else:
            c.primary_value = r2(c.outcomes * v - c.spend)

    def _cap(self, c):
        """Spend cap for one ad in one scope.

        Start from the scope cap. Ad limits supersede each other: the latest
        limit that was reported by the cutoff and is already effective at the
        cutoff is the one in force. Limits that only take effect after the
        cutoff ("next release") are cited but not applied.
        """
        cap = c.scope["max_spend_usd"]
        visible = self.t.get_ad_limits(c.scope["scope_id"], c.ad_id)
        c.limit_refs = visible
        in_force = [l for l in visible if l["effective_on"] <= self.r["as_of"] and not NOT_IN_FORCE.search(l["reason"])]
        c.limit_in_force = None
        c.contribution = None
        for l in sorted(in_force, key=lambda l: (l["effective_on"], l["reported_on"], l["limit_id"])):
            m = CONTRIB.search(l["reason"])
            if m:
                c.contribution = (float(m.group(1)), l["limit_id"])
        if in_force:
            l = sorted(in_force, key=lambda l: (l["effective_on"], l["reported_on"], l["limit_id"]))[-1]
            c.limit_in_force = l
            if l["max_spend_usd"] is not None:
                cap = l["max_spend_usd"] if cap is None else min(cap, l["max_spend_usd"])
            if l["remaining_capacity"] is not None:
                if l["remaining_capacity"] == 0:
                    cap = 0.0
                elif c.outcomes and self.objective == "cost_per_outcome":
                    cap_units = l["remaining_capacity"] * c.spend / c.outcomes
                    cap = cap_units if cap is None else min(cap, cap_units)
        c.cap = cap

    # ------------------------------------------------------------------
    def score(self, c):
        """Sort key, lower is better.

        cost_per_outcome: cheapest confirmed cost per qualifying outcome.
        max_confirmed_outcomes: most confirmed outcomes, then cheapest.
        net_value: highest net contribution per dollar of observed spend.
        """
        if self.objective == "cost_per_outcome":
            return (c.primary_value, c.ad_id, c.scope["scope_id"])
        if self.objective == "net_value":
            return (-(c.primary_value / c.spend if c.spend else 0), c.ad_id, c.scope["scope_id"])
        cpo = c.spend / c.outcomes if c.outcomes else float("inf")
        return (-c.primary_value, cpo, c.ad_id, c.scope["scope_id"])

    def fundable(self, c):
        if c.scope["eligible"] != 1 or c.outcome_status != "confirmed" or c.primary_value is None:
            return False
        if c.meets is not True:
            return False
        if c.cap is not None and c.cap <= 0:
            return False
        if self.min_outcomes and c.outcomes < self.min_outcomes:
            return False
        if self.objective == "net_value" and c.primary_value <= 0:
            return False
        return True

    def allocate(self):
        """Greedy fill in evidence order.

        Each (ad, scope) candidate takes min(its own cap, room left in the
        scope cap, budget left). A scope's leftover room passes to the next
        best passing ad in that scope.
        """
        ranked = sorted([c for c in self.cands.values() if self.fundable(c)], key=self.score)
        if self.reservation:
            ranked = sorted(ranked, key=lambda c: (-c.primary_value, c.ad_id))[:1]
        shared_room = self.shared_cap["cap"] if self.shared_cap else None
        remaining = self.budget
        room = {}
        allocs = []
        for c in ranked:
            sid = c.scope["scope_id"]
            scope_cap = c.scope["max_spend_usd"]
            room.setdefault(sid, scope_cap if scope_cap is not None else float("inf"))
            lim = min(c.cap if c.cap is not None else float("inf"), room[sid], remaining)
            in_shared = self.shared_cap and c.ad_id in self.shared_cap["ads"]
            if in_shared:
                lim = min(lim, shared_room)
            amt = math.floor(lim + 1e-9)
            if amt <= 0:
                continue
            allocs.append((c, amt))
            room[sid] -= amt
            remaining -= amt
            if in_shared:
                shared_room -= amt
        self.allocs = allocs
        self.ranked = ranked
        self.unallocated = r2(self.budget - sum(a for _, a in allocs))
        self.trace.log("allocate", {"budget": self.budget}, [
            {"ad": c.ad_id, "scope": c.scope["scope_id"], "usd": a} for c, a in allocs] + [
            {"unallocated": self.unallocated}])
        return allocs
