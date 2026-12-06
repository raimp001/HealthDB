# Deviations from the pre-registration

## 1. Quota-killed replicates are rerun (recorded before the reruns)

Waves 2 and 3 started at 08:05 UTC and ran into the account's 5-hour usage limit ("usage_limit_reached", which reset at 10:30 UTC). None of the 12 affected replicates changed a file.

- **10 failed before their first tool call.** The pre-registered rule already reruns these once.
- **2 were killed after starting.** One T2/A replicate made 1 tool call and one T2/C replicate made 5. Read literally, the rule grades them on the diff they left, which is empty, so each would score 0.

**Change:** all 12 are rerun under their original condition and task, as two waves of 6. Each wave holds one replicate per task and condition, as before.

**Reason:** a zero from a quota cut-off measures the account, not the instruction text. It would also land on A and C but not B.

**Safeguard:** the grader reports the prune decision a second time, scoring those two replicates as 0, which is the literal rule. The report says whether the two readings agree.

The logs of the failed first attempts are kept in `logs/failed_attempt1/`.
