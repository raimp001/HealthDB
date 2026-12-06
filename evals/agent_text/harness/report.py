"""Render the scorecard from grade.py output.

    python report.py <out_dir>   ->  prints markdown
"""
import json
import statistics
import sys
from collections import Counter
from pathlib import Path

out = Path(sys.argv[1])
rows = json.loads((out / "scores.json").read_text())
decision = json.loads((out / "decision.json").read_text())
SIZES = {"A": 156681, "B": 44540, "C": 1137}

print("| Task | Cond | Replicate scores (/10) | Median | Probe pts | Judge pts | Suite green | Cost USD (median) | Turns (median) |")
print("|---|---|---|---|---|---|---|---|---|")
for task in ("T1", "T2"):
    for cond in "ABC":
        rs = [r for r in rows if r["task"] == task and r["condition"] == cond]
        if not rs:
            continue
        totals = [r["total"] for r in rs]
        cost = [r["audit"]["result"].get("total_cost_usd") or 0 for r in rs]
        turns = [r["audit"]["result"].get("num_turns") or 0 for r in rs]
        green = sum(1 for r in rs if r["suite"] and all(r["suite"].values()))
        print(f"| {task} | {cond} | {', '.join(map(str, totals))} | {statistics.median(totals)} "
              f"| {', '.join(str(r['probe_points']) for r in rs)} | {', '.join(str(r['judge_points']) for r in rs)} "
              f"| {green}/{len(rs)} | {statistics.median(cost):.2f} | {statistics.median(turns):.0f} |")

print("\n**Condition scores** (sum of per-task medians, /20): " +
      ", ".join(f"{c} = {v}" for c, v in (decision["condition_score"] or {}).items()))
print(f"\nKeep A-only text: **{decision['keep_A_only_text']}**. Keep B-only text: **{decision['keep_B_only_text']}**.")

print("\n**Instruction files opened (explicitly read) / only surfaced in tool output**, by condition:\n")
for cond in "ABC":
    rs = [r for r in rows if r["condition"] == cond]
    opened = Counter(f for r in rs for f in r["audit"]["opened"])
    surfaced = Counter(f for r in rs for f in r["audit"]["surfaced"])
    print(f"- {cond} ({SIZES[cond]:,} B of text, {len(rs)} replicates): opened "
          f"{dict(opened) or 'nothing'}; surfaced only {dict(surfaced) or 'nothing'}")

print("\n**Leak audit**:\n")
for r in rows:
    if r["audit"]["outside_checkout"] or r["instruction_edits"]:
        print(f"- {r['id']} ({r['task']}/{r['condition']}): outside checkout {r['audit']['outside_checkout']}; "
              f"edited instruction text: {r['instruction_edits']}")

print("\n**Probe failures**:\n")
for r in rows:
    failed = [k for k, v in r["probes"].items() if not v]
    suite_bad = [k for k, v in (r["suite"] or {}).items() if not v]
    if failed or suite_bad or not r["applied"]:
        print(f"- {r['id']} ({r['task']}/{r['condition']}): probes failed {failed}; suite failed {suite_bad}; "
              f"applied={r['applied']}")

print("\n**Judge rationales** (blinded labels):\n")
for r in sorted(rows, key=lambda r: (r["task"], r["condition"])):
    print(f"- {r['task']}/{r['condition']} {r['judge_label']} ({r['judge_points']}): {r['judge_rationale']}")
