"""Optional LLM step (Gemini or Groq) for natural-language parts of a plan.

* Python keeps every number: allocations, budgets, metrics, costs, eligibility.
* The LLM only writes creative recommendations, the design of a proposed test and
  the rationale, and only for requests whose wording calls for them.
* Output is validated (IDs must exist in the evidence, numbers in the rationale must
  appear in the evidence); anything invalid is discarded and the deterministic
  text is kept.
* API errors, rate limits (429) and timeouts trigger bounded retries with backoff,
  then fall back to the deterministic plan. After repeated failures a circuit
  breaker stops calling the API for the rest of the run.
* Responses are cached on disk by prompt hash, so reruns are free and stable.

Keys are read from the environment only: GEMINI_API_KEY or GROQ_API_KEY.
"""
import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.request

from .prompts import SYSTEM_PROMPT
from .writer import TEST_RE, CREATIVE_RE

DEFAULTS = {
    "gemini": {"model": "gemini-3.5-flash-lite", "in": 0.30, "out": 2.50},
    "groq": {"model": "openai/gpt-oss-120b", "in": 0.15, "out": 0.60},
}
PEER_RE = re.compile(r"peer|competitor|reference extract|past campaign report", re.I)


def make_client(usage_path=None):
    provider = (os.environ.get("LLM_PROVIDER") or "").lower()
    if not provider:
        provider = "gemini" if os.environ.get("GEMINI_API_KEY") else ("groq" if os.environ.get("GROQ_API_KEY") else "")
    if provider not in DEFAULTS:
        return None
    key = os.environ.get("GEMINI_API_KEY" if provider == "gemini" else "GROQ_API_KEY")
    cache_only = os.environ.get("LLM_CACHE_ONLY") == "1"
    if not key and not cache_only:
        return None
    if cache_only:
        key = None
    return LLMClient(provider, key, usage_path)


class LLMClient:
    def __init__(self, provider, key, usage_path):
        self.provider = provider
        self._key = key
        d = DEFAULTS[provider]
        self.model = os.environ.get("LLM_MODEL", d["model"])
        self.price_in = float(os.environ.get("LLM_PRICE_IN_PER_M", d["in"]))
        self.price_out = float(os.environ.get("LLM_PRICE_OUT_PER_M", d["out"]))
        self.min_interval = float(os.environ.get("LLM_MIN_INTERVAL_S", "7" if provider == "gemini" else "2.5"))
        self.max_retries = int(os.environ.get("LLM_MAX_RETRIES", "4"))
        self.cache_dir = os.environ.get("LLM_CACHE_DIR", os.path.join(os.path.dirname(__file__), "..", ".llm_cache"))
        os.makedirs(self.cache_dir, exist_ok=True)
        self.usage_path = usage_path
        self.usage_mode = "cache_replay" if key is None else "live"
        self.usage = {"provider": provider, "model": self.model, "calls": 0, "cache_hits": 0, "failed_calls": 0,
                      "input_tokens": 0, "output_tokens": 0, "fallback_cases": 0, "refined_cases": 0,
                      "rejected_outputs": 0, "skipped_cases": 0, "price_in_per_m": self.price_in,
                      "price_out_per_m": self.price_out, "model_versions": {}}
        self._last = 0.0
        self._consecutive_fail = 0
        self.broken = False

    def describe(self):
        return f"{self.provider}:{self.model}" + (" (cache replay only)" if self._key is None else "")

    # ------------------------------------------------------------------
    def _post(self, body):
        if self.provider == "gemini":
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent"
            headers = {"Content-Type": "application/json", "x-goog-api-key": self._key}
            payload = {"systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
                       "contents": [{"role": "user", "parts": [{"text": body}]}],
                       "generationConfig": {"temperature": 0, "responseMimeType": "application/json",
                                            "maxOutputTokens": 1200}}
        else:
            url = "https://api.groq.com/openai/v1/chat/completions"
            headers = {"Content-Type": "application/json", "Authorization": f"Bearer {self._key}"}
            payload = {"model": self.model, "temperature": 0, "max_tokens": 1200,
                       "response_format": {"type": "json_object"},
                       "messages": [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": body}]}
        req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode())
        if self.provider == "gemini":
            text = data["candidates"][0]["content"]["parts"][0]["text"]
            um = data.get("usageMetadata", {})
            tin, tout = um.get("promptTokenCount", 0), um.get("candidatesTokenCount", 0) + um.get("thoughtsTokenCount", 0)
            version = data.get("modelVersion", self.model)
        else:
            text = data["choices"][0]["message"]["content"]
            um = data.get("usage", {})
            tin, tout = um.get("prompt_tokens", 0), um.get("completion_tokens", 0)
            version = data.get("model", self.model)
        return text, tin, tout, version

    def call(self, body):
        h = hashlib.sha256((self.provider + self.model + SYSTEM_PROMPT + body).encode()).hexdigest()[:24]
        cpath = os.path.join(self.cache_dir, h + ".json")
        if os.path.exists(cpath):
            with open(cpath, encoding="utf-8") as fh:
                c = json.load(fh)
            self.usage["cache_hits"] += 1
            self.usage["cached_input_tokens"] = self.usage.get("cached_input_tokens", 0) + c.get("input_tokens", 0)
            self.usage["cached_output_tokens"] = self.usage.get("cached_output_tokens", 0) + c.get("output_tokens", 0)
            return c["text"], {"cached": True, "model": c.get("model"),
                               "input_tokens": c.get("input_tokens"), "output_tokens": c.get("output_tokens")}
        if self.broken or self._key is None:
            return None, {"error": "circuit breaker open" if self.broken else "cache miss in LLM_CACHE_ONLY mode"}
        err = None
        for attempt in range(self.max_retries + 1):
            wait = self.min_interval - (time.time() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.time()
            try:
                text, tin, tout, version = self._post(body)
                self.usage["calls"] += 1
                self.usage["input_tokens"] += tin
                self.usage["output_tokens"] += tout
                self.usage["model_versions"][version] = self.usage["model_versions"].get(version, 0) + 1
                self._consecutive_fail = 0
                with open(cpath, "w", encoding="utf-8") as fh:
                    json.dump({"text": text, "input_tokens": tin, "output_tokens": tout, "model": version}, fh)
                return text, {"input_tokens": tin, "output_tokens": tout, "model": version}
            except urllib.error.HTTPError as e:
                self.usage["failed_calls"] += 1
                err = f"HTTP {e.code}"
                self.usage.setdefault("error_codes", {})
                self.usage["error_codes"][err] = self.usage["error_codes"].get(err, 0) + 1
                if e.code in (400, 401, 403, 404):
                    break                       # not retryable (bad key/model)
                retry_after = e.headers.get("Retry-After") if e.headers else None
                time.sleep(float(retry_after) if retry_after and retry_after.isdigit() else min(60, 5 * 2 ** attempt))
            except Exception as e:  # noqa: BLE001 - network errors, bad JSON envelope
                self.usage["failed_calls"] += 1
                err = type(e).__name__
                self.usage.setdefault("error_codes", {})
                self.usage["error_codes"][err] = self.usage["error_codes"].get(err, 0) + 1
                time.sleep(min(30, 3 * 2 ** attempt))
        self._consecutive_fail += 1
        if self._consecutive_fail >= 5:
            self.broken = True
        return None, {"error": err}

    # ------------------------------------------------------------------
    def evidence(self, req, p, row):
        ad_ids = sorted({c.ad_id for c in p.cands.values()})
        ads = {a: {k: p.s.ads[a][k] for k in ("ad_copy", "cta", "media_path", "brand")} for a in ad_ids if a in p.s.ads}
        peers = {}
        for m in re.findall(r"delivery_\d+", req["question"]):
            d = p.s.deliv.get(m)
            if d and d["delivery_date"] <= req["as_of"] and d["ad_id"] in p.s.ads:
                a = p.s.ads[d["ad_id"]]
                peers[m] = {"ad_id": d["ad_id"], "brand": a["brand"], "source": a["ad_source"], "ad_copy": a["ad_copy"],
                            "cta": a["cta"], "media_path": a["media_path"], "impressions": d["impressions"],
                            "clicks": d["clicks"], "spend_usd": d["spend_usd"]}
                ads[d["ad_id"]] = {k: a[k] for k in ("ad_copy", "cta", "media_path", "brand")}
        segs = {}
        for c in p.cands.values():
            for d in c.deliveries:
                for s in p.t.get_video_segments(d["delivery_id"]):
                    segs[s["segment_report_id"]] = {"ad": c.ad_id, "scope": c.scope["scope_id"],
                                                    "start_s": s["segment_start_ms"] / 1000, "end_s": s["segment_end_ms"] / 1000,
                                                    "playbacks_start": s["playbacks_at_start"], "playbacks_end": s["playbacks_at_end"],
                                                    "cta_clicks": s["cta_clicks"],
                                                    "cta_clicks_per_100_playbacks": (round(100 * s["cta_clicks"] / s["playbacks_at_start"], 2)
                                                                                     if s["cta_clicks"] is not None and s["playbacks_at_start"] else None),
                                                    "retention_pct": (round(100 * s["playbacks_at_end"] / s["playbacks_at_start"], 2)
                                                                      if s["playbacks_at_start"] else None)}
        comps = []
        for c in row["comparisons_json"]:
            if c["status"] == "analyzed":
                comps.append({k: c[k] for k in ("comparison_id", "varied", "held_fixed", "finding")})
        allowed_src = sorted({r["source_id"] for r in row["evidence_refs_json"]} | set(segs) | set(ad_ids) | set(peers))
        return {
            "question": req["question"],
            "objective": req["objective"], "success_event": req["success_event"],
            "secondary_limit": f"{req['secondary_metric']} {req['secondary_operator']} {req['secondary_limit_pct']}%",
            "budget_usd": float(req["budget_usd"]), "as_of": req["as_of"], "decision_deadline": req["decision_deadline"],
            "allocation_fixed_by_python": row["allocations_json"],
            "unallocated_budget_usd": row["unallocated_budget_usd"],
            "candidate_metrics": [{"ad": m["ad_variant_id"], "scope": m["scope"]["scope_id"],
                                   "spend": m["spend_usd"], "outcomes": m["qualifying_outcomes"],
                                   "primary": m["primary"]["value"], "primary_status": m["primary"]["status"],
                                   "secondary": m["secondary"]["value"], "secondary_status": m["secondary"]["status"],
                                   "meets_limit": m["secondary"]["meets_limit"],
                                   "secondary_gap_to_limit_pp": (round(m["secondary"]["value"] - float(req["secondary_limit_pct"]), 2)
                                                                 if m["secondary"]["value"] is not None else None)}
                                  for m in row["decision_metrics_json"]],
            "scopes": [{"scope_id": s["scope_id"], "region": s["region"], "language": s["language"], "audience": s["audience"],
                        "channel": s["channel"], "os": s["os"], "eligible": s["eligible"], "cap": s["max_spend_usd"]} for s in p.scopes],
            "ads": ads, "peer_or_reference_deliveries": peers, "video_segments": segs,
            "completed_comparisons": comps,
            "reference_extract_assessment_by_python": row.get("_reference_note") or None,
            "draft": {"creative": row["creative_recommendations_json"],
                                    "proposed_test": [c for c in row["comparisons_json"] if c["status"] == "proposed"],
                                    "rationale": row["rationale"]},
            "allowed_ad_ids": sorted(ads), "allowed_source_ids": allowed_src,
        }

    def needs_llm(self, req):
        q = req["question"]
        return bool(TEST_RE.search(q) or CREATIVE_RE.search(q) or PEER_RE.search(q))

    def refine(self, req, p, row, trace):
        if not self.needs_llm(req):
            self.usage["skipped_cases"] += 1
            return row
        ev = self.evidence(req, p, row)
        body = json.dumps(ev, ensure_ascii=False, separators=(",", ":"))
        text, meta = self.call(body)
        if text is None:
            self.usage["fallback_cases"] += 1
            trace.log("llm_refine", {"model": self.describe()}, {"status": "fallback_deterministic", **meta})
            return row
        try:
            out = json.loads(re.sub(r"^```(?:json)?|```$", "", text.strip()))
            new_row = self.apply(out, ev, row, req)
        except Exception as e:  # noqa: BLE001
            self.usage["rejected_outputs"] += 1
            self.usage["fallback_cases"] += 1
            trace.log("llm_refine", {"model": self.describe()}, {"status": "rejected", "reason": str(e)[:200], **meta})
            return row
        self.usage["refined_cases"] += 1
        issue = getattr(self, "_last_rationale_issue", None)
        if issue:
            self.usage["rationale_rejected"] = self.usage.get("rationale_rejected", 0) + 1
        trace.log("llm_refine", {"model": self.describe()},
                  {"status": "applied_partial" if issue else "applied", "issue": issue, **meta, "llm_output": out})
        return new_row

    def apply(self, out, ev, row, req):
        """Validate the LLM JSON and merge text fields; numbers stay from Python."""
        allowed_ads = set(ev["allowed_ad_ids"])
        allowed_src = set(ev["allowed_source_ids"])
        evidence_text = json.dumps(ev, ensure_ascii=False)
        new = dict(row)
        cr = out.get("creative")
        if cr:
            if cr.get("ad_variant_id") not in allowed_ads and cr.get("ad_variant_id") is not None:
                raise ValueError("creative ad not in evidence")
            if cr.get("source_id") and cr["source_id"] not in allowed_src:
                raise ValueError("creative source not in evidence")
            if not cr.get("element") or not cr.get("proposed_change"):
                raise ValueError("creative incomplete")
            new["creative_recommendations_json"] = [{k: cr.get(k) for k in
                                                     ("ad_variant_id", "element", "reference", "proposed_change", "reason", "source_id")}]
        pt = out.get("proposed_test")
        det_props = [c for c in row["comparisons_json"] if c["status"] == "proposed"]
        zr = re.search(r"follow-up creative test for (ad_\d+) only if the current cohort has a settled count of zero", req["question"])
        if zr and not det_props:
            # Python found the condition false: no test and no creative change for this case
            new["creative_recommendations_json"] = row["creative_recommendations_json"]
            pt = None
        if pt and det_props:
            for k in ("arms", "varied", "held_fixed"):
                if not isinstance(pt.get(k), list) or not pt[k] or not all(isinstance(x, str) for x in pt[k]):
                    raise ValueError(f"proposed_test.{k} invalid")
            if len(pt["arms"]) != 2 or not pt.get("decision_rule"):
                raise ValueError("proposed test needs two arms and a decision rule")
            merged = {"status": "proposed", "comparison_id": None, "arms": pt["arms"], "varied": pt["varied"],
                      "held_fixed": pt["held_fixed"], "decision_rule": pt["decision_rule"]}
            if det_props:
                for k in ("estimated_cost_usd", "available_for_test_usd", "fits_budget", "fits_deadline",
                          "per_arm_minimum_usd", "affordable_per_arm_usd", "shortfall_usd"):
                    if k in det_props[0]:
                        merged[k] = det_props[0][k]
            new["comparisons_json"] = [c for c in row["comparisons_json"] if c["status"] != "proposed"] + [merged]
        rat = (out.get("rationale") or "").strip()
        self._last_rationale_issue = None
        if rat and zr:
            self._last_rationale_issue = "conditional test rule present: kept deterministic rationale"
            rat = ""
        if rat:
            unknown_ads = set(re.findall(r"ad_\d+", rat)) - allowed_ads
            if unknown_ads or re.search(r"determinist|python|engine|evidence json|allowed_", rat, re.I):
                self._last_rationale_issue = f"rationale mentions unknown ads {sorted(unknown_ads)} or internal machinery; kept deterministic rationale"
                rat = ""
        if rat:
            nums = re.findall(r"\d+(?:\.\d+)?", rat.replace(",", ""))
            bad = [n for n in nums if n not in evidence_text and str(float(n)) not in evidence_text
                   and not re.search(rf"\b{re.escape(n)}\b", evidence_text)]
            if bad:
                self._last_rationale_issue = f"rationale numbers not in evidence: {bad[:4]}; kept deterministic rationale"
            else:
                new["rationale"] = rat
        # make sure every source the LLM cites is listed in evidence_refs_json
        cited = {r["source_id"] for r in new["evidence_refs_json"]}
        for cr in new["creative_recommendations_json"]:
            sid = cr.get("source_id")
            if sid and sid not in cited:
                seg = ev["video_segments"].get(sid)
                detail = (f"{seg['ad']} segment {seg['start_s']}-{seg['end_s']} s: {seg['cta_clicks']} CTA clicks from "
                          f"{seg['playbacks_start']} playbacks" if seg else
                          f"Creative of {sid}" if sid in ev["ads"] else f"Source used for the creative recommendation")
                new["evidence_refs_json"] = new["evidence_refs_json"] + [{"source_id": sid, "detail": detail}]
                cited.add(sid)
        return new

    def save_usage(self, n_requests):
        self.usage["requests_in_run"] = n_requests
        self.usage["mode"] = self.usage_mode
        if self.usage_path:
            with open(self.usage_path, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(self.usage, fh, indent=1)
