# Campaign budget agent — HackerRank Orchestrate December 2026

Recommends which ads to fund, where, and how much for each request in
`dataset/marketing_requests.csv`, and writes `output.csv` at the repository root.

## Setup

* Python 3.9+ (standard library only — no packages to install; `requirements.txt` is intentionally empty).
* Run from the repository root of the challenge checkout so `dataset/` is next to `code/`
  (or set `CAMPAIGN_DATASET_DIR` to the dataset folder).

## Reproduce `output.csv` (one command)

```bash
python code/main.py            # Windows: py code\main.py
```

* With no API key set this runs fully deterministic (identical output on every run).
* To enable the optional LLM text step, set **one** key in your shell first (never in files):

```powershell
# Windows PowerShell
$env:GEMINI_API_KEY = "<your key>"      # or: $env:GROQ_API_KEY = "<your key>"
py code\main.py
```

```bash
export GEMINI_API_KEY=...   # or GROQ_API_KEY=...
python code/main.py
```

Optional variables (see `.env.example`): `LLM_PROVIDER` (`gemini`|`groq`), `LLM_MODEL`
(defaults `gemini-3.5-flash-lite` / `openai/gpt-oss-120b`), `LLM_PRICE_IN_PER_M`,
`LLM_PRICE_OUT_PER_M`, `LLM_MIN_INTERVAL_S`, `LLM_MAX_RETRIES`, `LLM_CACHE_DIR`.
`python code/main.py --no-llm` forces deterministic mode even when a key is set.

Each run also writes:

* `code/traces/<case_id>.json` — the scored agent trace for every case (tool calls, intermediate metrics, allocation steps, LLM step status and output).
* `code/evaluation/usage.json` and `code/evaluation/usage_report.md` — model calls, tokens and cost for that run.

## Running from `code.zip`

`code.zip` holds the contents of the repository's `code/` folder. Extract it into `code/` inside a
checkout of the challenge repository (so `dataset/` sits next to it), then run the commands above
from the repository root. `LLM_CACHE_ONLY=1` replays cached LLM responses without network calls
(cache misses fall back to the deterministic text); the cache itself is not shipped.

## The submitted run

`output.csv` was produced by one live hybrid run (Gemini `gemini-3.5-flash-lite`) on 2026-12-13:
224 fresh calls plus 96 responses reused from the cache of the previous run (same prompts), 5 cases
fell back to deterministic text after retries, 175 cases did not need the LLM. Evaluator result:
PASS 500 / WARN 0 / FAIL 0. Allocations, unallocated budgets and decision metrics are byte-identical
to `--no-llm` mode. Full numbers: `evaluation/usage_report.md`; earlier live runs are recorded in
`evaluation/usage_gemini_run_1209.json` (restored copy, see its `_provenance` field) and
`evaluation/usage_gemini_run_1316.json`. Per-case traces: `traces/`.

## Run the evaluator

```bash
python code/evaluation/main.py                 # audits output.csv + traces -> code/evaluation/evaluation.md
# development check against the 37 worked plans:
python code/main.py --no-llm --requests dataset/sample_marketing_requests.csv --out sample_run.csv --traces sample_traces
python code/evaluation/main.py --requests dataset/sample_marketing_requests.csv --output sample_run.csv --traces sample_traces --reference dataset/sample_output.csv --report sample_eval.md
```

## How the agent works

`agent/tools.py` — retrieval tools. Every tool is cut off at the request's `as_of`: deliveries
on or before the cutoff, the latest outcome / secondary snapshot reported by the cutoff
(a snapshot with a null count and a `settles_on` date is **pending**), ad limits reported by
the cutoff, A/B tests whose every row is reported by the cutoff, and video segments.

`agent/planner.py` — all money and constraint logic, in plain Python:

1. Gather the case scopes (`case_scopes.case_id`), their deliveries and the reports for the
   request's `success_event` and `secondary_metric`. Pool deliveries per (ad, scope).
2. Metrics: cost per outcome = spend / confirmed outcomes; max_confirmed_outcomes = count;
   net value = outcomes × per-outcome value − spend. The per-outcome value comes from the
   signed per-ad terms in an in-force ad limit, else per-ad values written in the question,
   else `outcome_value_usd`, minus `incentive_cost_usd`. For "full-budget alternatives"
   the reservation formula from the question is applied (projected outcomes = floor(price ×
   outcomes per historical dollar)). Secondary rate = Σ numerator / Σ denominator.
3. Caps: the scope `max_spend_usd` (null = no scope cap); the ad limit in force is the latest one
   reported **and** effective by the cutoff — earlier limits are superseded, and notes marked
   "next release / next allocation window / next booking proposal / not approved / superseded"
   are cited but not applied; `remaining_capacity = 0` closes the line. Shared caps stated in the
   question are applied across the named ads using the latest value effective by the cutoff.
4. Fundable = eligible scope, settled outcomes, settled secondary rate that meets the limit,
   room > 0, at least the "Require at least N confirmed outcomes" minimum, positive net value.
5. Greedy fill: candidates sorted by the objective (lowest cost per outcome; highest net value
   per dollar; most outcomes) take min(own cap, scope room left, shared-cap room, budget left),
   in whole dollars. A scope's leftover room passes to the next passing ad. Anything not
   supported stays in `unallocated_budget_usd`.

`agent/writer.py` — builds the eight columns: decision metrics for every eligible (ad, scope)
with status (`confirmed` / `pending` / `unavailable`) and the limit check; evidence citations
for the case, scopes, reports, limits, deliveries, tests and segments; a rationale.

### How comparison results are used

* **Completed A/B tests** that touch the case's deliveries and are fully reported by `as_of`
  are analyzed from their own arm deliveries: spend, qualifying outcomes, cost per outcome and
  the secondary rate per arm, pooled when an arm has several deliveries. `varied` and
  `held_fixed` come from the test record, so an element is credited only as far as the test
  isolated it. The finding states which arm clears the secondary limit; the allocation itself
  always comes from the scope-level evidence, so a test result never overrides a limit breach.
* **Proposed tests** are written when the question asks for one. Python fills the cost fields:
  `estimated_cost_usd` = 2 × stated per-arm price + one-time fees (parsed from the question or
  the in-force ad-limit note), `available_for_test_usd` = rollout remainder, and `fits_budget`.
  The rule "recommend a follow-up test for ad_N only if its cohort has a settled count of zero"
  is checked against the data.
* **Creative recommendations** use the strongest later video segment by CTA clicks per playback
  (cited with its timestamp and segment ID), the image path, or the first line of copy.

### Optional LLM step (hybrid mode) — `agent/llm.py`, `agent/prompts.py`

Used only for requests whose wording asks for a test, creative edit, peer idea or explanation
(325 of 500). The model receives a compact JSON evidence pack plus the Python allocation, and
may only rewrite the creative recommendation, the test design (arms / varied / held_fixed /
decision rule) and the rationale. Its output is **validated**: unknown ad or source IDs, an
incomplete test, or any number in the rationale that does not appear in the evidence cause the
output to be discarded. Allocations, amounts, metrics and cost fields always come from Python.
Rate limits and errors are retried with backoff, then fall back to the deterministic text; five
consecutive failures open a circuit breaker for the rest of the run. Responses are cached on
disk (`code/.llm_cache/`, not shipped) by prompt hash.

## How the evaluator reviews decisions — `evaluation/main.py`

It does not import the agent. It reloads the dataset and recomputes every metric with its own
code, then checks each case:

* **Evidence** — the trace shows the brief and the case's own scopes were retrieved; every cited
  `source_id` exists, belongs to the case and was visible by `as_of`.
* **Reasoning** — every decision-metric row is recomputed (spend, outcomes, cost per outcome,
  secondary rate, statuses, `meets_limit`); analyzed tests exist, are complete by the cutoff and
  their arm spend matches the deliveries; proposed tests have arms, varied, held_fixed and a
  decision rule, and cost fields are internally consistent; conditional test rules are checked.
* **Decision** — allocations + unallocated = budget; only eligible case scopes and the campaign's
  own ads; scope caps, the in-force ad limit, shared caps and minimum-outcome rules respected; every
  funded line has settled outcomes and a settled secondary rate inside the limit; it also warns when
  a passing ad with room was left unfunded.

Verdicts: FAIL (hard rule broken), WARN (valid but incomplete), PASS. File-level checks: exact
header, one row per scored `case_id`, LF line endings. With `--reference` it also reports exact
allocation agreement with worked plans (37/37 on the samples).

**Limitations, stated honestly.** The evaluator verifies arithmetic, constraints and citations.
It cannot judge whether free-text recommendations fully answer the question's intent, and it
shares the agent's reading of the limit-note wording (both treat "next release" or "superseded"
notes as not in force). That reading was validated on the 37 worked plans, where the evaluator
raises no hard-rule failure on the official answers.

## Reproducibility and cost

Deterministic mode is fully reproducible. In hybrid mode the model runs at temperature 0, but
provider outputs can still vary between runs, so the cache is what makes reruns identical.
Allocations, budgets and metrics are identical in both modes; only text fields can differ.
Token counts and estimated cost for the submitted run are in `evaluation/usage_report.md`.
