"""Re-run only the judge step over an existing grade (probes are untouched).

    python rejudge.py <out_dir>

Used when judge calls failed for infrastructure reasons (see DEVIATIONS.md).
Labels and order are the ones grade.py already assigned.
"""
import json
import sys
from pathlib import Path

import grade

out = Path(sys.argv[1])
rows = json.loads((out / "scores.json").read_text())
for row in sorted(rows, key=lambda r: r["judge_label"]):
    patch = (out / row["id"] / "code.patch").read_text()
    row["judge_points"], row["judge_rationale"] = grade.judge(row["task"], patch)
    row["total"] = row["probe_points"] + row["judge_points"]
    print(row["judge_label"], row["judge_points"], row["judge_rationale"][:80], flush=True)
(out / "scores.json").write_text(json.dumps(rows, indent=1, default=str))
grade.decide(rows, out)
