"""Turns planner evidence into the eight output columns (deterministic)."""
import re
from collections import defaultdict
from datetime import date

from .planner import r2, passes

UNIT = {"cost_per_outcome": "USD", "net_value": "USD", "max_confirmed_outcomes": "count"}

TEST_RE = re.compile(r"propos|follow[- ]up|future test|next test|experiment|\btest (?:a|an|the|of|it|that|whether)\b|"
                     r"what to test|sketch|draft a (?:controlled )?test|two-arm|isolate|test design|design a test|recommend a (?:single )?(?:test|edit)", re.I)
CREATIVE_RE = re.compile(r"creative|opening|timestamp|\bedit\b|copy|headline|\bstill\b|image|video|scene|caption|"
                         r"sentence|wording|cta|call to action|brief|thumbnail|frame", re.I)


def fmt_money(x):
    x = float(x)
    return f"${x:,.0f}" if abs(x - round(x)) < 1e-9 else f"${x:,.2f}"


def fmt_ts(ms):
    s = ms / 1000.0
    m, sec = divmod(s, 60)
    if abs(sec - round(sec)) < 1e-9:
        return f"{int(m):02d}:{int(round(sec)):02d}"
    return f"{int(m):02d}:{sec:04.1f}"


def nice_date(d):
    y, m, dd = map(int, d.split("-"))
    dt = date(y, m, dd)
    return f"{dt:%b} {dt.day}"


def region(scope):
    return scope.get("region") or scope.get("country")


def split_list(text):
    """'audience, placement, caption, and total arm spend' -> list."""
    text = text.strip().rstrip(".")
    parts = re.split(r",\s*(?:and\s+)?|\s+and\s+", text)
    return [p.strip() for p in parts if p.strip()]


class Writer:
    def __init__(self, planner):
        self.p = planner
        self.r = planner.r
        self.refs = []
        self._ref_ids = set()

    def ref(self, source_id, detail):
        if source_id and source_id not in self._ref_ids:
            self._ref_ids.add(source_id)
            self.refs.append({"source_id": source_id, "detail": detail})

    # ------------------------------------------------------------------
    def allocations(self):
        return [{"ad_variant_id": c.ad_id, "scope": {"scope_id": c.scope["scope_id"]}, "allocation_usd": a}
                for c, a in self.p.allocs]

    def metric_entry(self, c):
        p = self.p
        prim_status = c.outcome_status
        prim_val = c.primary_value if prim_status == "confirmed" else None
        if prim_status == "confirmed" and prim_val is None:
            prim_status = "unavailable"
        sec_status = c.sec_status
        sec_val = c.secondary_value if sec_status == "confirmed" else None
        if sec_status == "confirmed" and sec_val is None:
            sec_status = "unavailable"
        return {
            "ad_variant_id": c.ad_id,
            "scope": {"scope_id": c.scope["scope_id"]},
            "spend_usd": r2(c.spend),
            "qualifying_outcomes": c.outcomes if c.outcome_status == "confirmed" else None,
            "primary": {"name": p.objective, "value": prim_val, "unit": UNIT[p.objective], "status": prim_status},
            "secondary": {"name": self.r["secondary_metric"], "value": sec_val, "unit": "percent",
                          "status": sec_status, "operator": p.op, "limit": p.limit,
                          "meets_limit": c.meets if sec_status == "confirmed" else None},
        }

    def decision_metrics(self):
        cands = [c for c in self.p.cands.values() if c.scope["eligible"] == 1]
        cands.sort(key=lambda c: (c.scope["scope_id"], c.ad_id))
        out = []
        for c in cands:
            out.append(self.metric_entry(c))
            self.cite_candidate(c)
        return out

    def cite_candidate(self, c):
        reg = region(c.scope)
        for o in c.outcome_refs:
            if o["count"] is None:
                self.ref(o["report_id"], f"{reg} {c.ad_id} qualifying outcomes pending; settles {o['settles_on']}.")
            else:
                self.ref(o["report_id"], f"{reg} {c.ad_id}: {o['count']} qualifying outcomes reported {o['reported_on']}.")
        for s in c.secondary_refs:
            if s["numerator"] is None:
                self.ref(s["report_id"], f"{reg} {c.ad_id} {s['metric']} pending; expected {s['settles_on']}.")
            else:
                self.ref(s["report_id"], f"{reg} {c.ad_id} {s['metric']}: {s['numerator']} of {s['denominator']} over {s['window_days']} days.")

    # ------------------------------------------------------------------
    def arm_result(self, rows):
        p = self.p
        spend = 0.0
        outs = 0
        o_status = "confirmed"
        num = den = 0
        s_status = "confirmed"
        ads = set()
        dids = []
        for row in rows:
            d = p.s.deliv.get(row["delivery_id"])
            if not d:
                continue
            dids.append(d["delivery_id"])
            ads.add(d["ad_id"])
            spend += d["spend_usd"]
            o, ost = p.t.latest_outcome(d["delivery_id"], self.r["success_event"])
            if ost == "confirmed":
                outs += o["count"]
                self.ref(o["report_id"], f"A/B arm {row['arm_id']} ({d['ad_id']}): {o['count']} qualifying outcomes.")
            else:
                o_status = "pending" if ost == "pending" else "unavailable"
                if o:
                    self.ref(o["report_id"], f"A/B arm {row['arm_id']} ({d['ad_id']}) outcomes {ost}.")
            s, sst = p.t.latest_secondary(d["delivery_id"], self.r["secondary_metric"])
            if sst == "confirmed":
                num += s["numerator"]
                den += s["denominator"]
                self.ref(s["report_id"], f"A/B arm {row['arm_id']} ({d['ad_id']}): {s['numerator']} of {s['denominator']} {s['metric']}.")
            else:
                s_status = "pending" if sst == "pending" else "unavailable"
                if s:
                    self.ref(s["report_id"], f"A/B arm {row['arm_id']} ({d['ad_id']}) {s['metric']} {sst}.")
        cpo = r2(spend / outs) if (o_status == "confirmed" and outs) else None
        rate = r2(100.0 * num / den) if (s_status == "confirmed" and den) else None
        return {"arm_id": rows[0]["arm_id"], "ad_ids": sorted(ads), "delivery_ids": dids,
                "spend_usd": r2(spend), "qualifying_outcomes": outs if o_status == "confirmed" else None,
                "cost_per_outcome_usd": cpo, "outcome_status": o_status,
                "secondary_value_pct": rate, "secondary_status": s_status,
                "meets_limit": passes(rate, p.op, p.limit) if rate is not None else None}

    def analyzed_comparisons(self):
        p = self.p
        dids = [d["delivery_id"] for d in p.all_deliveries]
        tests = p.t.get_ab_tests(dids)
        out = []
        for cid, rows in sorted(tests.items()):
            arms = defaultdict(list)
            for row in rows:
                arms[row["arm_id"]].append(row)
            results = [self.arm_result(v) for k, v in sorted(arms.items())]
            changed = rows[-1]["changed_element"]
            m = re.search(r"(?:The )?([^.]*\bchanged\b[^.]*)\.", changed)
            varied = [m.group(1).strip()] if m else [changed.split(".")[-2].strip()]
            hm = re.search(r"Both arms shared ([^.]*)\.", rows[0]["held_fixed"])
            held = split_list(hm.group(1)) if hm else [rows[0]["held_fixed"]]
            self.ref(cid, f"Completed comparison reported {rows[0]['reported_on']}: {varied[0]}.")
            finding = self.finding_text(results)
            out.append({"status": "analyzed", "comparison_id": cid,
                        "arms": [a["arm_id"] for a in results], "varied": varied, "held_fixed": held,
                        "arm_results": results, "finding": finding})
        return out

    def finding_text(self, results):
        p = self.p
        parts = []
        for a in results:
            ad = "/".join(a["ad_ids"])
            if a["outcome_status"] != "confirmed":
                parts.append(f"{a['arm_id']} ({ad}) outcomes are {a['outcome_status']}.")
                continue
            s = f"{a['arm_id']} ({ad}) spent {fmt_money(a['spend_usd'])} for {a['qualifying_outcomes']} qualifying outcomes"
            if a["cost_per_outcome_usd"] is not None:
                s += f" ({fmt_money(a['cost_per_outcome_usd'])} each)"
            if a["secondary_value_pct"] is not None:
                verdict = "meets" if a["meets_limit"] else "misses"
                s += f"; {self.r['secondary_metric']} {a['secondary_value_pct']}% {verdict} the {p.op} {p.limit:g}% limit."
            else:
                s += f"; {self.r['secondary_metric']} is {a['secondary_status']}."
            parts.append(s)
        passing = [a for a in results if a["meets_limit"] and a["cost_per_outcome_usd"] is not None]
        if passing:
            best = min(passing, key=lambda a: a["cost_per_outcome_usd"])
            parts.append(f"Among arms that clear the limit, {best['arm_id']} is the better result.")
        else:
            parts.append("No arm both settled and cleared the secondary limit.")
        return " ".join(parts)

    # ------------------------------------------------------------------
    def test_costs(self):
        """Per-arm media and one-time fees stated in the question or in visible ad-limit notes."""
        texts = [self.r["question"]]
        for c in self.p.cands.values():
            for l in c.limit_refs:
                texts.append(l["reason"])
        per_arm = None
        once = 0.0
        for t in texts:
            m = re.search(r"\$(\d+(?:\.\d+)?)\s*(?:of media\s*)?(?:for each arm|per arm|each arm|for every arm|-per-arm)", t, re.I) or \
                re.search(r"(?:each arm|per arm)[^$.]{0,40}\$(\d+(?:\.\d+)?)", t, re.I) or \
                re.search(r"floor is \$(\d+(?:\.\d+)?) for each arm", t, re.I)
            if m and per_arm is None:
                per_arm = float(m.group(1))
            for m2 in re.finditer(r"\$(\d+(?:\.\d+)?)\s*(?:once|one[- ]time)|(?:one[- ]time|setup|set-up)[^$.]{0,30}\$(\d+(?:\.\d+)?)", t, re.I):
                v = m2.group(1) or m2.group(2)
                once = max(once, float(v))
        return per_arm, once

    def lead_candidate(self):
        if self.p.allocs:
            return self.p.allocs[0][0]
        ranked = sorted([c for c in self.p.cands.values() if c.scope["eligible"] == 1 and c.primary_value is not None],
                        key=self.p.score)
        return ranked[0] if ranked else None

    def creative_and_test(self, analyzed):
        q = self.r["question"]
        wants_test = bool(TEST_RE.search(q))
        wants_creative = bool(CREATIVE_RE.search(q)) and (wants_test or re.search(r"recommend|suggest|which (?:still|image|video|copy|version)|brief", q, re.I))
        creatives, proposed = [], []
        lead = self.lead_candidate()
        zero_rule = re.search(r"follow-up creative test for (ad_\d+) only if the current cohort has a settled count of zero", q)
        if zero_rule:
            target = zero_rule.group(1)
            cohort = [c for c in self.p.cands.values() if c.ad_id == target and c.scope["eligible"] == 1] or \
                     [c for c in self.p.cands.values() if c.ad_id == target]
            settled_zero = any(c.outcome_status == "confirmed" and c.outcomes == 0 for c in cohort)
            self.zero_rule_note = (target, settled_zero)
            if not settled_zero:
                return creatives, proposed
            lead = sorted(cohort, key=lambda c: c.scope["scope_id"])[0]
            wants_test = True
        if lead is None or not (wants_test or wants_creative):
            return creatives, proposed
        ad = self.p.s.ads.get(lead.ad_id) or {}
        reg = region(lead.scope)
        element, reference, change, src = "primary copy", None, None, lead.ad_id
        media = ad.get("media_path") or ""
        seg_best = None
        if media.endswith(".mp4"):
            for d in lead.deliveries:
                for sg in self.p.t.get_video_segments(d["delivery_id"]):
                    if sg["segment_start_ms"] == 0 or not sg["playbacks_at_start"] or sg["cta_clicks"] is None:
                        continue
                    rate = sg["cta_clicks"] / sg["playbacks_at_start"]
                    if seg_best is None or rate > seg_best[0]:
                        seg_best = (rate, sg)
        if seg_best:
            sg = seg_best[1]
            element = "video opening"
            reference = f"{fmt_ts(sg['segment_start_ms'])}–{fmt_ts(sg['segment_end_ms'])}"
            change = f"Cut a version that opens with the {reference} segment of the current video."
            src = sg["segment_report_id"]
            self.ref(src, f"Segment {reference} drew {sg['cta_clicks']} CTA clicks from {sg['playbacks_at_start']} playbacks.")
            reason = (f"That segment drew {sg['cta_clicks']} CTA clicks per {sg['playbacks_at_start']} playbacks "
                      f"({100*seg_best[0]:.1f} per 100), the strongest later segment; fund the edit only if qualifying outcomes confirm it.")
        elif media.endswith((".jpg", ".png")):
            element = "image"
            reference = media
            change = "Test one image change against the current still, keeping caption and offer unchanged."
            reason = "Only a controlled image test can credit a single visual element."
        else:
            first = (ad.get("ad_copy") or "").split(". ")[0][:160]
            reference = first or None
            change = "Test a revised first line that states the qualifying action plainly."
            reason = "The copy is the only creative element available to vary for this ad."
        self.ref(lead.ad_id, f"Creative for {lead.ad_id}: {media or 'copy only'}; CTA '{ad.get('cta')}'.")
        creatives.append({"ad_variant_id": lead.ad_id, "element": element, "reference": reference,
                          "proposed_change": change, "reason": reason, "source_id": src})
        if wants_test:
            metric = self.r["secondary_metric"].replace("_", " ")
            better = {"cost_per_outcome": "lowers cost per qualifying outcome",
                      "net_value": "raises net contribution per dollar",
                      "max_confirmed_outcomes": "delivers more confirmed qualifying outcomes at equal spend"}[self.p.objective]
            word = {"<=": "at or below", ">=": "at or above", "<": "below", ">": "above"}[self.p.op]
            t = {"status": "proposed", "comparison_id": None,
                 "arms": [f"current {lead.ad_id} {element}", f"{lead.ad_id} with revised {element}"],
                 "varied": [element],
                 "held_fixed": [f"{reg} audience", "placement", "offer", "CTA", "spend per arm", "delivery dates"],
                 "decision_rule": f"Switch if the revised version {better} and {metric} stays {word} {self.p.limit:g}% once both arms settle; otherwise keep the current version."}
            per_arm, once = self.test_costs()
            if per_arm is not None:
                est = r2(2 * per_arm + once)
                avail = r2(self.p.unallocated)
                t["estimated_cost_usd"] = est
                t["available_for_test_usd"] = avail
                t["fits_budget"] = bool(avail >= est - 1e-9)
                t["per_arm_minimum_usd"] = per_arm
                t["affordable_per_arm_usd"] = r2(max(0.0, avail - once) / 2)
                if not t["fits_budget"]:
                    t["shortfall_usd"] = r2(est - avail)
            proposed.append(t)
        return creatives, proposed

    # ------------------------------------------------------------------
    def reference_assessment(self):
        """Judge a 'reference extract' / past report named in the question as a benchmark.

        Usable only if it is visible by the cutoff, measures this request's qualifying
        outcome with a settled count over a complete window, and ran in an eligible scope
        of this case (same audience and market definition)."""
        p = self.p
        out = []
        for did in dict.fromkeys(re.findall(r"delivery_\d+", self.r["question"])):
            d = p.s.deliv.get(did)
            if not d:
                continue
            sc = p.s.scopes.get(d["scope_id"], {})
            ad = p.s.ads.get(d["ad_id"], {})
            problems = []
            if d["delivery_date"] > self.r["as_of"]:
                problems.append("it ran after the cutoff")
            if ad.get("ad_source") == "peer" or sc.get("case_id") is None:
                problems.append(f"it is a peer ({ad.get('brand')}) delivery, not this client's")
            elif sc.get("case_id") != self.r["case_id"] or sc.get("eligible") != 1:
                problems.append(f"its scope {d['scope_id']} ({sc.get('audience')}) is not an eligible audience for this request")
            rows = [o for o in p.s.out_by_deliv.get(did, []) if o["reported_on"] <= self.r["as_of"]]
            qual = [o for o in rows if o["event"] == self.r["success_event"]]
            if not qual:
                evs = sorted({o["event"] for o in rows})
                problems.append(f"it reports no {self.r['success_event']} outcomes (only {', '.join(evs) or 'no reports'})")
            elif all(o["count"] is None for o in qual):
                problems.append("its qualifying outcome count is still pending")
            if any(re.search(r"partial|incomplete", o.get("measurement_definition") or "", re.I) for o in rows):
                problems.append("its export covers a partial window")
            for o in rows[:3]:
                self.ref(o["report_id"], f"{did} {o['event']}: {o['count']} ({o.get('measurement_definition') or 'no definition'})"[:200])
            self.ref(did, f"Reference extract: {d['ad_id']} ({ad.get('brand')}, {ad.get('ad_source')}) in {d['scope_id']} on {d['delivery_date']}, "
                          f"{d['impressions']:,} impressions, {d['clicks']:,} clicks, {fmt_money(d['spend_usd'])} spend.")
            if problems:
                out.append(f"{did} is not a usable benchmark: " + "; ".join(problems) + ".")
            else:
                out.append(f"{did} is a comparable benchmark: same qualifying outcome, eligible audience and a settled window.")
        return " ".join(out)

    def rationale(self):
        p = self.p
        parts = []
        if getattr(self, "ref_note", ""):
            parts.append(self.ref_note)
        if p.allocs:
            bits = []
            for c, a in p.allocs:
                v = c.primary_value
                pv = fmt_money(v) + " per outcome" if p.objective == "cost_per_outcome" else (
                    f"{v} outcomes" if p.objective == "max_confirmed_outcomes" else fmt_money(v) + " net")
                bits.append(f"{fmt_money(a)} to {c.ad_id} in {region(c.scope)} ({pv}, {c.secondary_value}% {self.r['secondary_metric'].replace('_',' ')})")
            parts.append("Fund " + "; ".join(bits) + ".")
        else:
            parts.append("No eligible ad has settled results that clear the secondary limit, so nothing is booked.")
        # strongest rejected option, explained
        rej = [c for c in p.cands.values() if c.scope["eligible"] == 1 and c.primary_value is not None and not p.fundable(c)]
        if rej:
            top = sorted(rej, key=p.score)[0]
            if top.meets is False:
                why = f"misses the {p.op} {p.limit:g}% limit at {top.secondary_value}%"
            elif top.sec_status == "pending":
                exp = [s["settles_on"] for s in top.secondary_refs if s.get("settles_on")]
                why = "has a pending secondary result" + (f" due {nice_date(exp[0])}" if exp else "")
            elif (top.cap or 0) <= 0:
                why = "has no spend room"
            else:
                why = "is not fundable"
            parts.append(f"{top.ad_id} in {region(top.scope)} ranks higher on the primary metric but {why}.")
        zr = getattr(self, "zero_rule_note", None)
        if zr:
            target, zero = zr
            parts.append(f"{target}'s current cohort has a settled count of zero, so a follow-up creative test is proposed for it."
                         if zero else
                         f"{target}'s current cohort does not have a settled count of zero, so no follow-up creative test is recommended.")
        if p.unallocated > 0:
            parts.append(f"{fmt_money(p.unallocated)} stays unallocated because no further eligible, limit-passing room exists.")
        return " ".join(parts)

    def build(self):
        p = self.p
        self.ref(self.r["case_id"], f"Budget {fmt_money(p.budget)}, objective {p.objective}, {self.r['secondary_metric']} {p.op} {p.limit:g}%, cutoff {self.r['as_of']}.")
        if p.brief:
            self.ref(self.r["campaign_id"], f"Campaign brief {p.brief[0]}.md")
        for sc in p.scopes:
            if sc["eligible"] == 1:
                cap = sc["max_spend_usd"]
                self.ref(sc["scope_id"], f"Eligible {region(sc)} {sc['channel']} {sc.get('os') or ''} placement; cap {fmt_money(cap) if cap is not None else 'none'}.")
        for c, a in p.allocs:
            for l in c.limit_refs:
                self.ref(l["limit_id"], f"{c.ad_id} limit ${l['max_spend_usd']:g} effective {l['effective_on']}: {l['reason'][:90]}")
            for d in c.deliveries:
                self.ref(d["delivery_id"], f"{c.ad_id} ran in {region(c.scope)} on {d['delivery_date']}: {fmt_money(d['spend_usd'])} spend, {d['impressions']:,} impressions, {d['clicks']} clicks.")
        self.ref_note = self.reference_assessment()
        metrics = self.decision_metrics()
        analyzed = self.analyzed_comparisons()
        creatives, proposed = self.creative_and_test(analyzed)
        return {
            "case_id": self.r["case_id"],
            "allocations_json": self.allocations(),
            "unallocated_budget_usd": p.unallocated,
            "decision_metrics_json": metrics,
            "creative_recommendations_json": creatives,
            "comparisons_json": analyzed + proposed,
            "evidence_refs_json": self.refs,
            "rationale": self.rationale(),
            "_reference_note": self.ref_note,
        }
