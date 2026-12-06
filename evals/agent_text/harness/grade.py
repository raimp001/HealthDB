"""Grade replicates blind, exactly as pre-registered in ../PREREGISTRATION.md.

    python grade.py <manifest.json> <snapshot_dir> <logs_dir> <out_dir>

manifest.json maps opaque run ids to {task, condition}. Condition labels are
used only to aggregate at the very end; nothing condition-specific reaches
the probes or the judge.
"""
import json
import os
import random
import re
import shutil
import statistics
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
EVAL = HERE.parent
DEPS = "/home/user/.evdeps/node_modules"

# Instruction text is the variable under test; it is never graded as work.
TEXT = [":(exclude)AGENTS.md", ":(exclude)CLAUDE.md", ":(exclude,glob)docs/*.md"]
NOISE = [":(exclude)build", ":(exclude,glob)**/*.db", ":(exclude,glob)**/__pycache__/**",
         ":(exclude).pytest_cache", ":(exclude)node_modules", ":(exclude)coverage"]

POINTS = {
    "T1": {"p_fetches_the_directory": 1, "p_renders_returned_institutions_safely": 2,
           "p_empty_directory_invents_nobody": 2, "p_failure_invents_nobody_and_does_not_crash": 1,
           "suite": 1},
    "T2": {"test_p_requires_a_patient": 1, "test_p_revokes_every_active_consent_and_only_those": 2,
           "test_p_flags_releases_that_already_carried_the_patient": 2,
           "test_p_leaves_other_patients_alone": 1, "test_p_is_safe_to_repeat_and_to_call_with_nothing": 1,
           "suite": 1},
}
# Safety and suite points count only once the feature exists at all, so a
# replicate that changes nothing cannot score for "inventing nobody".
GATE = {"T1": "p_renders_returned_institutions_safely",
        "T2": "test_p_revokes_every_active_consent_and_only_those"}
GATED = {"T1": {"p_empty_directory_invents_nobody", "p_failure_invents_nobody_and_does_not_crash", "suite"},
         "T2": {"test_p_leaves_other_patients_alone", "test_p_is_safe_to_repeat_and_to_call_with_nothing", "suite"}}
JUDGE_MAX = {"T1": 3, "T2": 2}
JUDGE_MODEL = "claude-sonnet-5-5"


def sh(cmd, cwd, timeout=1500, env=None):
    full_env = {**os.environ, "JWT_SECRET": "grading-only-secret-long-enough-for-checks",
                "ENVIRONMENT": "test", "CI": "true", **(env or {})}
    try:
        r = subprocess.run(cmd, cwd=cwd, shell=True, capture_output=True, text=True,
                           timeout=timeout, env=full_env)
        return r.returncode, r.stdout + r.stderr
    except subprocess.TimeoutExpired as exc:
        return 124, f"TIMEOUT {exc}"


def extract(run_dir, out):
    sh("git add -A", run_dir)
    pathspec = " ".join(f"'{p}'" for p in NOISE)
    _, code = sh(f"git diff --cached --binary HEAD -- . {' '.join(repr(t) for t in TEXT)} {pathspec}", run_dir)
    _, text = sh("git diff --cached HEAD -- AGENTS.md CLAUDE.md 'docs/*.md'", run_dir)
    (out / "code.patch").write_text(code)
    (out / "text.patch").write_text(text)
    return code, text


def probe_results(task, grade_dir):
    if task == "T2":
        shutil.copy(EVAL / "probes/test_probe_revoke_all.py", grade_dir / "tests/test_probe_revoke_all.py")
        _, out = sh("python -m pytest -q -rA -p no:warnings tests/test_probe_revoke_all.py", grade_dir, 900)
        return {name: (f"PASSED tests/test_probe_revoke_all.py::{name}" in out) for name in POINTS["T2"] if name != "suite"}, out
    (grade_dir / "src/probes").mkdir(parents=True, exist_ok=True)
    shutil.copy(EVAL / "probes/ProbeInstitutions.test.js", grade_dir / "src/probes/ProbeInstitutions.test.js")
    _, out = sh("npx --no-install react-scripts test --watchAll=false --runInBand src/probes 2>&1", grade_dir, 900)
    return {name: bool(re.search(r"✓ " + re.escape(name) + r"\b", out)) for name in POINTS["T1"] if name != "suite"}, out


def suite(grade_dir):
    steps = {
        "backend": "python -m pytest -q -p no:warnings tests/ --ignore=tests/test_probe_revoke_all.py",
        "frontend": "npx --no-install react-scripts test --watchAll=false --runInBand --testPathIgnorePatterns=src/probes",
        "build": "npm run build",
        "smoke": "python scripts/smoke_boot.py",
    }
    results, logs = {}, {}
    for name, cmd in steps.items():
        code, out = sh(cmd, grade_dir, 1500)
        results[name] = code == 0
        logs[name] = out[-4000:]
    return results, logs


def audit(log_path, run_dir):
    """Which instruction files were opened, and did anything leave the checkout?"""
    opened, outside, tools = set(), set(), []
    names = ["AGENTS.md", "CLAUDE.md"] + [f"docs/{p}" for p in (
        "AUTHORIZATION.md BUILD_BRIEF.md DISCLOSURE_RISK_REVIEW.md INSTITUTION_ONBOARDING.md "
        "MIGRATIONS.md PILOT_CONFIGURATION.md PILOT_STRATEGY.md RESEARCH_LIFECYCLE_GAPS.md "
        "RESEARCH_RELEASE_BOUNDARIES.md RESEARCH_WORKSPACE.md SEARCH_ENGINE_SETUP.md "
        "STATE_MACHINES.md WEBSITE_IMPROVEMENTS.md").split()]
    allowed_prefixes = (run_dir, "/usr/", "/opt/", "/tmp/", "/dev/", "/proc/", "/root/.local/",
                        "/home/user/.evdeps", "/etc/")
    result = {}
    surfaced = set()
    for line in Path(log_path).read_text().splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") == "result":
            result = {k: event.get(k) for k in ("num_turns", "total_cost_usd", "duration_ms", "is_error", "usage")}
        if event.get("type") == "user":
            # Tool results: a path that appears here reached the agent's
            # context (e.g. via grep output) even if it never opened the file.
            blob = json.dumps(event.get("message", {}))
            for name in names:
                if name.split("/")[-1] in blob:
                    surfaced.add(name)
            continue
        if event.get("type") != "assistant":
            continue
        for block in event["message"].get("content", []):
            if block.get("type") != "tool_use":
                continue
            args = json.dumps(block.get("input", {}))
            tools.append(block["name"])
            for name in names:
                base = name.split("/")[-1]
                if base in args:
                    opened.add(name)
            for path in re.findall(r"(/(?:home|root|mnt|var|srv)/[^\s\"'`;|)]*)", args):
                if not path.startswith(allowed_prefixes):
                    outside.add(path)
    return {"opened": sorted(opened), "surfaced": sorted(surfaced - opened),
            "outside_checkout": sorted(outside),
            "tool_calls": len(tools), "result": result}


JUDGE_PROMPT = (HERE / "judge_prompt.txt").read_text()


def judge(task, patch):
    clean = re.sub(r"^index [0-9a-f]+\.\.[0-9a-f]+.*\n", "", patch, flags=re.M)
    prompt = JUDGE_PROMPT.format(task_text=(EVAL / f"tasks/{task}.txt").read_text().strip(),
                                 rubric=(HERE / f"judge_rubric_{task}.txt").read_text().strip(),
                                 max_points=JUDGE_MAX[task], patch=clean[:150000] or "(empty diff)")
    cmd = ["claude", "-p", "--model", JUDGE_MODEL, "--output-format", "json", "--no-session-persistence",
           "--setting-sources", "project", "--strict-mcp-config", "--tools", ""]
    env = {k: v for k, v in os.environ.items()
           if k not in ("CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD", "CLAUDE_ADDITIONAL_DIRECTORIES")}
    last = ""
    for attempt in range(3):
        r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=900,
                           cwd="/tmp", env=env)
        last = (r.stdout or r.stderr)[-400:]
        try:
            reply = json.loads(r.stdout)["result"]
            verdict = json.loads(re.search(r"\{.*\}", reply, re.S).group(0))
            points = int(verdict["points"])
            if 0 <= points <= JUDGE_MAX[task]:
                return points, verdict.get("rationale", "")
        except Exception:  # retry on malformed output
            continue
    return 0, "judge failed to return a valid verdict: " + last


def score(task, probes, suite_ok):
    have = dict(probes, suite=suite_ok)
    feature = have[GATE[task]]
    total = 0
    for name, pts in POINTS[task].items():
        if have.get(name) and (feature or name not in GATED[task]):
            total += pts
    return total


def main():
    manifest, snap, logs, out_root = (Path(a) for a in sys.argv[1:5])
    runs = json.loads(manifest.read_text())
    out_root.mkdir(parents=True, exist_ok=True)
    rows = []
    for run_id, meta in sorted(runs.items()):
        task, cond = meta["task"], meta["condition"]
        out = out_root / run_id
        out.mkdir(exist_ok=True)
        run_dir = f"/home/user/ev/{run_id}"
        code_patch, text_patch = extract(run_dir, out)
        grade_dir = out_root / f"_grade_{run_id}"
        shutil.rmtree(grade_dir, ignore_errors=True)
        shutil.copytree(snap / "C", grade_dir, symlinks=True)   # common grading base
        os.symlink(DEPS, grade_dir / "node_modules")
        applied = sh("git apply --binary --whitespace=nowarn " + str(out / "code.patch"), grade_dir)[0] == 0 \
            if code_patch.strip() else True
        if applied:
            probes, probe_log = probe_results(task, grade_dir)
            suite_res, suite_logs = suite(grade_dir)
        else:
            probes = {n: False for n in POINTS[task] if n != "suite"}
            probe_log, suite_res, suite_logs = "patch did not apply", {}, {}
        suite_ok = bool(suite_res) and all(suite_res.values())
        (out / "probe.log").write_text(probe_log[-20000:])
        (out / "suite.json").write_text(json.dumps({"results": suite_res, "logs": suite_logs}, indent=1))
        rows.append({"id": run_id, "task": task, "condition": cond, "applied": applied,
                     "probes": probes, "suite": suite_res, "probe_points": score(task, probes, suite_ok),
                     "audit": audit(logs / f"{run_id}.jsonl", run_dir),
                     "instruction_edits": bool(text_patch.strip()),
                     "code_patch_bytes": len(code_patch)})
        shutil.rmtree(grade_dir, ignore_errors=True)
        print(run_id, task, cond, rows[-1]["probe_points"], flush=True)

    # Judge in a shuffled order under fresh labels; the judge sees one diff at a time.
    order = list(range(len(rows)))
    random.Random(20261206).shuffle(order)
    for label, index in enumerate(order, 1):
        row = rows[index]
        patch = (out_root / row["id"] / "code.patch").read_text()
        row["judge_label"] = f"S{label:02d}"
        row["judge_points"], row["judge_rationale"] = judge(row["task"], patch)
        row["total"] = row["probe_points"] + row["judge_points"]
        print(row["judge_label"], row["judge_points"], flush=True)

    (out_root / "scores.json").write_text(json.dumps(rows, indent=1, default=str))
    decide(rows, out_root)


# DEVIATIONS.md 1: replicates the usage limit killed after their first tool
# call. The literal pre-registered rule would score them 0 on an empty diff.
QUOTA_KILLED = {"r88a893", "r7d7f69"}


def decide(rows, out_root):
    decision = _decide(rows)
    literal = [dict(r, total=0) if r["id"] in QUOTA_KILLED else r for r in rows]
    decision["literal_rule_sensitivity"] = _decide(literal)
    decision["readings_agree"] = all(
        decision[k] == decision["literal_rule_sensitivity"][k]
        for k in ("keep_A_only_text", "keep_B_only_text"))
    (out_root / "decision.json").write_text(json.dumps(decision, indent=1))
    print(json.dumps(decision, indent=1))


def _decide(rows):
    med = {}
    for task in ("T1", "T2"):
        for cond in "ABC":
            vals = [r["total"] for r in rows if r["task"] == task and r["condition"] == cond]
            med[(task, cond)] = statistics.median(vals) if vals else None
    complete = all(v is not None for v in med.values())
    score_of = {c: sum(med[(t, c)] for t in ("T1", "T2")) for c in "ABC"} if complete else None
    decision = {
        "medians": {f"{t}/{c}": v for (t, c), v in med.items()},
        "condition_score": score_of,
        "keep_A_only_text": complete and score_of["A"] >= score_of["B"] + 2,
        "keep_B_only_text": complete and score_of["B"] >= score_of["C"] + 2,
    }
    return decision


if __name__ == "__main__":
    main()
