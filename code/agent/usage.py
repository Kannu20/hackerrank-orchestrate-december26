"""Writes evaluation/usage_report.md from the usage.json of the run that produced output.csv.

If that run replayed cached LLM responses (LLM_CACHE_ONLY=1), the report also includes the
live run that originally generated and paid for those responses (evaluation/usage_*_run_*.json).
"""
import glob
import json
import os
from datetime import datetime, timezone


def _cost(u, tin, tout):
    return tin / 1e6 * u["price_in_per_m"] + tout / 1e6 * u["price_out_per_m"]


def _table(rows):
    out = ["| Provider | Model | Model calls | Input tokens | Output tokens | Total tokens | Est. cost (USD) |",
           "| --- | --- | ---: | ---: | ---: | ---: | ---: |"]
    for r in rows:
        out.append("| " + " | ".join(str(x) for x in r) + " |")
    return out


def write_usage_report(usage_path, report_path, requests_path, out_path):
    with open(usage_path, encoding="utf-8") as fh:
        u = json.load(fh)
    n = u.get("requests_in_run") or 0
    lines = ["# Token usage and cost report", "",
             f"Generated {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} by `code/main.py` for the run that wrote "
             f"`{os.path.basename(out_path)}` from `{os.path.basename(requests_path)}` ({n} requests).", ""]
    if not u.get("provider"):
        lines += ["## Mode: deterministic (no model calls)", ""] + _table([["none", "none", 0, 0, 0, 0, "0.00"]]) + [
            "", f"- Requests in run: {n}", "- Average tokens per request: 0",
            "- Estimated total cost: $0.00; per request: $0.00", f"- Wall-clock time: {u.get('wall_seconds')} s"]
    else:
        live = None
        if u.get("mode") == "cache_replay":
            cands = sorted(glob.glob(os.path.join(os.path.dirname(usage_path), "usage_*_run_*.json")))
            if cands:
                with open(cands[-1], encoding="utf-8") as fh:
                    live = json.load(fh)
                live_name = os.path.basename(cands[-1])
        if live:
            tin, tout = live["input_tokens"], live["output_tokens"]
            cost = _cost(live, tin, tout)
            ln = live.get("requests_in_run") or n
            lines += ["## Live model run that generated the LLM text (full 500-request run)", "",
                      f"Source: `evaluation/{live_name}`." + (f" Note: {live['_provenance']}" if live.get("_provenance") else
                                                         " Written by `code/main.py` during the live run on the participant's machine."), ""]
            lines += _table([[live["provider"], live["model"], live["calls"], f"{tin:,}", f"{tout:,}", f"{tin + tout:,}", f"{cost:.4f}"],
                             ["**Total**", "", f"**{live['calls']}**", f"**{tin:,}**", f"**{tout:,}**", f"**{tin + tout:,}**", f"**{cost:.4f}**"]])
            lines += ["",
                      f"- Requests in run: {ln}; requests that needed the LLM: {live['refined_cases'] + live['fallback_cases']}; did not: {live['skipped_cases']}",
                      f"- Average tokens per request (over all {ln} requests): {(tin + tout) / ln:,.1f}; per LLM call: {(tin + tout) / max(1, live['calls']):,.1f}",
                      f"- Estimated total cost: ${cost:.4f}; per request: ${cost / ln:.6f}",
                      f"- Failed API attempts, all retried successfully: {live['failed_calls']} {live.get('error_codes', {})}",
                      f"- Model versions reported by the API: {live.get('model_versions')}",
                      f"- Wall-clock time: {live.get('wall_seconds')} s", ""]
            lines += ["## Final run that wrote the submitted output.csv (cache replay, no new API calls)", "",
                      "After the live run the agent's validation was tightened (a proposed test is accepted only when the Python engine "
                      "decides a test is warranted). `output.csv` was then regenerated with `LLM_CACHE_ONLY=1`, which replays the exact "
                      "Gemini responses from the live run (cache keyed by prompt hash) and makes no network calls.", ""]
            lines += _table([[u["provider"], u["model"], 0, 0, 0, 0, "0.0000"]])
            lines += ["",
                      f"- Responses replayed from cache: {u.get('cache_hits', 0)} (originally {u.get('cached_input_tokens', 0):,} input / "
                      f"{u.get('cached_output_tokens', 0):,} output tokens, already counted in the live run above)",
                      f"- Cache misses that fell back to deterministic text: {u.get('fallback_cases', 0)}",
                      f"- Wall-clock time: {u.get('wall_seconds')} s"]
        else:
            tin, tout = u["input_tokens"], u["output_tokens"]
            cost = _cost(u, tin, tout)
            lines += ["## Mode: hybrid (deterministic engine + LLM text step)", ""]
            lines += _table([[u["provider"], u["model"], u["calls"], f"{tin:,}", f"{tout:,}", f"{tin + tout:,}", f"{cost:.4f}"],
                             ["**Total**", "", f"**{u['calls']}**", f"**{tin:,}**", f"**{tout:,}**", f"**{tin + tout:,}**", f"**{cost:.4f}**"]])
            ch = u.get("cache_hits", 0)
            cin, cout = u.get("cached_input_tokens", 0), u.get("cached_output_tokens", 0)
            lines += ["", f"- Requests in run: {n}",
                      f"- Fresh API calls in this run: {u['calls']} ({tin + tout:,} tokens, est. ${cost:.4f})",
                      f"- LLM responses replayed from the on-disk cache: {ch} (generated by an earlier live run listed below; "
                      f"originally {cin:,} input / {cout:,} output tokens, est. ${_cost(u, cin, cout):.4f}, billed in that run)" if ch else None,
                      f"- Tokens behind the LLM text in the submitted output (fresh + replayed): {tin + tout + cin + cout:,}; "
                      f"est. cost ${cost + _cost(u, cin, cout):.4f}; per request (over all {n}): "
                      f"{(tin + tout + cin + cout) / n:,.1f} tokens, ${(cost + _cost(u, cin, cout)) / n:.6f}" if n else None,
                      f"- Average fresh tokens per request (over all {n} requests): {(tin + tout) / n:,.1f}" if n else None,
                      f"- Failed API attempts (retried or fell back): {u['failed_calls']} {u.get('error_codes', {})}",
                      f"- Model versions reported by the API: {u.get('model_versions')}",
                      f"- Wall-clock time: {u.get('wall_seconds')} s"]
        if u.get("mode") != "cache_replay":
            earlier = sorted(glob.glob(os.path.join(os.path.dirname(usage_path), "usage_*_run_*.json")))
            if earlier:
                lines += ["", "## Earlier live runs (their output.csv files were superseded)", ""]
                for f in earlier:
                    with open(f, encoding="utf-8") as fh:
                        e = json.load(fh)
                    lines.append(f"- `{os.path.basename(f)}`: {e['provider']} {e['model']}, {e['calls']} calls, "
                                 f"{e['input_tokens']:,} input / {e['output_tokens']:,} output tokens, "
                                 f"est. ${_cost(e, e['input_tokens'], e['output_tokens']):.4f}. "
                                 "Its output.csv was superseded; any of its responses whose prompt is unchanged are reused through the cache "
                                 "and counted above as replayed.")
        lines += ["", "## LLM step outcomes in the submitted run", "",
                  f"- Text applied after validation: {u['refined_cases']}; applied with the deterministic rationale kept: "
                  f"{u.get('rationale_rejected', 0)}; rejected entirely: {u['rejected_outputs']}; deterministic fallback: {u['fallback_cases']}",
                  "- Allocations, unallocated budgets and all decision metrics are computed in Python and are identical to the "
                  "deterministic mode; the model only writes creative recommendations, proposed-test wording and rationales.",
                  f"- Prices used: ${u['price_in_per_m']}/1M input, ${u['price_out_per_m']}/1M output (Gemini paid-tier list price; "
                  "a free-tier key is billed $0)."]
    with open(report_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(x for x in lines if x is not None) + "\n")
