"""Campaign budget agent: generates output.csv for the scored requests.

Usage (from the repository root):
    python code/main.py                      # deterministic, or hybrid if an LLM key is set
    python code/main.py --no-llm             # force deterministic mode
    python code/main.py --requests dataset/sample_marketing_requests.csv --out sample_run.csv
"""
import argparse
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
ROOT = os.path.dirname(HERE)

from agent.runner import run_all  # noqa: E402
from agent.usage import write_usage_report  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--requests", default=os.path.join(ROOT, "dataset", "marketing_requests.csv"))
    ap.add_argument("--out", default=os.path.join(ROOT, "output.csv"))
    ap.add_argument("--traces", default=os.path.join(HERE, "traces"))
    ap.add_argument("--no-llm", action="store_true", help="deterministic mode only")
    args = ap.parse_args()

    llm = None
    if not args.no_llm:
        from agent.llm import make_client
        llm = make_client(usage_path=os.path.join(HERE, "evaluation", "usage.json"))
    print(f"Mode: {'hybrid (' + llm.describe() + ')' if llm else 'deterministic'}")
    t0 = time.time()
    rows = run_all(args.requests, args.out, args.traces, llm)
    # Only the scored run writes the official usage files; side runs write next to their output.
    is_official = os.path.abspath(args.out) == os.path.abspath(os.path.join(ROOT, "output.csv"))
    usage_dir = os.path.join(HERE, "evaluation") if is_official else os.path.dirname(os.path.abspath(args.out))
    usage_path = os.path.join(usage_dir, "usage.json" if is_official else "usage_side_run.json")
    if llm:
        llm.usage["wall_seconds"] = round(time.time() - t0, 1)
        llm.usage_path = usage_path
        llm.save_usage(len(rows))
    else:
        with open(usage_path, "w", encoding="utf-8", newline="\n") as fh:
            json.dump({"provider": None, "model": None, "calls": 0, "input_tokens": 0, "output_tokens": 0,
                       "requests_in_run": len(rows), "wall_seconds": round(time.time() - t0, 1),
                       "mode": "deterministic"}, fh, indent=1)
    write_usage_report(usage_path, os.path.join(usage_dir, "usage_report.md" if is_official else "usage_report_side_run.md"),
                       args.requests, args.out)
    print(f"Wrote {len(rows)} plans to {args.out}")


if __name__ == "__main__":
    main()
