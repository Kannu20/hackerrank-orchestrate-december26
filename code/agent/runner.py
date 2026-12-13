"""Runs the agent for every request and writes output.csv plus per-case traces."""
import csv
import io
import json
import os

from .planner import Planner
from .tools import Store, ToolTrace, load_requests
from .writer import Writer

HEADER = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
          "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]


def compact(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def num(x):
    x = float(x)
    return int(x) if abs(x - round(x)) < 1e-9 else round(x, 2)


def run_case(store, req, llm=None):
    trace = ToolTrace(req["case_id"])
    p = Planner(store, req, trace)
    p.gather()
    p.allocate()
    row = Writer(p).build()
    if llm is not None:
        row = llm.refine(req, p, row, trace)
    note = row.pop("_reference_note", "")
    if note and not row["rationale"].startswith(note):
        # the deterministic benchmark verdict always leads the rationale
        row["rationale"] = note + " " + row["rationale"]
    return row, trace


def write_csv(rows, path):
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(HEADER)
    for r in rows:
        w.writerow([r["case_id"], compact(r["allocations_json"]), num(r["unallocated_budget_usd"]),
                    compact(r["decision_metrics_json"]), compact(r["creative_recommendations_json"]),
                    compact(r["comparisons_json"]), compact(r["evidence_refs_json"]), r["rationale"]])
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(buf.getvalue())


def run_all(requests_path, out_path, traces_dir=None, llm=None, progress=True):
    store = Store()
    reqs = load_requests(requests_path)
    rows = []
    if traces_dir:
        os.makedirs(traces_dir, exist_ok=True)
    for i, req in enumerate(reqs, 1):
        row, trace = run_case(store, req, llm)
        rows.append(row)
        if traces_dir:
            with open(os.path.join(traces_dir, f"{req['case_id']}.json"), "w", encoding="utf-8", newline="\n") as fh:
                json.dump({"case_id": req["case_id"], "request": req, "steps": trace.steps, "output": row},
                          fh, ensure_ascii=False, indent=1)
        if progress and i % 50 == 0:
            print(f"  {i}/{len(reqs)} cases planned", flush=True)
    write_csv(rows, out_path)
    return rows
