# Deviations from the pre-registration

## 1. Quota-killed replicates are rerun (recorded before the reruns)

Waves 2 and 3 started at 08:05 UTC and ran into the account's 5-hour usage limit ("usage_limit_reached", which reset at 10:30 UTC). None of the 12 affected replicates changed a file.

- **10 failed before their first tool call.** The pre-registered rule already reruns these once.
- **2 were killed after starting.** One T2/A replicate made 1 tool call and one T2/C replicate made 5. Read literally, the rule grades them on the diff they left, which is empty, so each would score 0.

**Change:** all 12 are rerun under their original condition and task, as two waves of 6. Each wave holds one replicate per task and condition, as before.

**Reason:** a zero from a quota cut-off measures the account, not the instruction text. It would also land on A and C but not B.

**Safeguard:** the grader reports the prune decision a second time, scoring those two replicates as 0, which is the literal rule. The report says whether the two readings agree.

The logs of the failed first attempts are kept in `logs/failed_attempt1/`.

## 2. Judge step rerun (recorded before the rerun)

The first grading pass, 11:00–17:00 UTC, scored the probes and the suite. Every one of the 18 judge calls then returned no parseable verdict, and the grader recorded each as 0 with "judge failed to return a valid verdict". The raw replies were not kept, so the cause cannot be confirmed. The worker process restarted twice during that window, and the account had hit its usage limit earlier that day.

A hand-run judge call at 17:58 UTC returned a valid verdict.

**Change:** `harness/rejudge.py` reruns only the judge step. It uses the same model, prompt, rubric, blinded labels, order and diffs. Probe and suite scores are untouched. The grader now keeps the judge's raw reply whenever a verdict fails.

**Effect on the decision:** none. The judge can add at most 3 points (T1) or 2 points (T2) per replicate, and every condition tied on probe points. Judge scores are still needed for the scorecard and for any difference they create.
