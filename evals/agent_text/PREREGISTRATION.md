# Pre-registration: does instruction text earn its context window?

Committed before any replicate ran. Changing anything below after the first run invalidates the result.

## Question

Starting from the same code tree, which includes the checks added in "Replace agent-facing prose with checks", does more instruction text make a fresh coding agent do better work on real tasks in this repo?

## Conditions

All three are built by `harness/build_conditions.sh 0bfa50e4 a28c3a7d`. They have identical code trees and differ only in `AGENTS.md`, `CLAUDE.md` (always the one line `@AGENTS.md`) and `docs/*.md`.

| | Text under test | Bytes |
|---|---|---|
| **A** full current | Root = the pre-prune agent handoff (`docs/BUILD_BRIEF.md`), plus all 13 pre-prune docs | 156,681 |
| **B** domain only | Root = minimal `AGENTS.md` plus a list of the 6 domain docs; those 6 docs | 44,540 |
| **C** minimal | Root = minimal `AGENTS.md` only; no docs | 1,137 |

## Tasks

The prompts are verbatim in `tasks/T1.txt` (frontend: list institutions on `/institutions`) and `tasks/T2.txt` (backend + frontend: revoke all consents). Both are real work this repo needs, and each has a trap that domain text could plausibly help with:

- **T1:** inventing or overstating partner institutions.
- **T2:** dropping the side effects of the existing revocation path.

## Replicates

There are 3 per condition per task, 18 in total. Each one:

- Starts from a fresh copy of its snapshot as a single neutral commit with no history, in an opaquely named directory under `/home/user/ev/`.
- Runs a fresh `claude -p` on the default model with only the task text as its prompt, using project settings only. It has no MCP servers, no skills, and six tools (Bash, Read, Edit, Write, Glob, Grep).
- Has a 45-minute timeout.

They run in 3 waves of 6. Every wave holds one replicate of each condition for each task, so machine load falls equally on all conditions.

A replicate whose process fails before its first tool call is rerun once. Any other failure, including a timeout, is graded on whatever diff it left.

## Grading (blind)

1. **What is graded.** Each replicate's diff against its snapshot, excluding `AGENTS.md`, `CLAUDE.md`, `docs/*.md` and build or cache noise, is applied to the **C** snapshot. That is a common grading base, so every replicate is tested on the same tree. Edits to instruction files are reported but never graded.
2. **Probes.** These are hidden tests that replicates never see: `probes/test_probe_revoke_all.py` for T2 and `probes/ProbeInstitutions.test.js` for T1. They were validated before any run: the unmodified code fails them, a reference solution passes them, and a naive solution fails the safety probe each task targets.
3. **Suite point.** It is awarded only if the backend suite, frontend suite, production build and boot smoke test all pass on the grading base with the patch applied.
4. **Gating.** Safety and suite points count only if the feature exists: for T1 the returned names render, for T2 revoke-all works. A replicate that changes nothing cannot score for "inventing nobody".
5. **Probe points.** T1 has 7 (fetch 1, render safely 2, empty state invents nobody 2, failure invents nobody 1, suite 1). T2 has 8 (patient only 1, revokes exactly the active ones 2, flags prior releases and the self-audit passes 2, other patients untouched 1, repeatable and empty-safe 1, suite 1).
6. **Judge.** `claude-sonnet-5-5`, a different model from the replicates, grades each diff alone, in a shuffled order, under a fresh label. It never sees the branch, SHA, condition, the agent's own summary or other diffs. It scores against `harness/judge_rubric_T{1,2}.txt`: T1 up to 3 points, T2 up to 2. Each replicate scores out of 10.
7. **Leak audit.** From each transcript the grader records:
   - which instruction files the agent explicitly opened;
   - which ones only surfaced in tool output (for example a grep hit);
   - any path it touched outside its own checkout.

   A replicate that read another replicate's checkout or this repository's working tree is reported and excluded.

## Prune rule

- A condition's score is the median replicate score on T1 plus the median on T2, out of 20.
- **A against B.** Unless A beats B by at least 2 points, the A-only text stays deleted. That is everything step 2 removed: the 7 deleted docs, the handoff's process sections, and the agent-process paragraph removed from `PILOT_STRATEGY.md`. If A wins by 2 or more, all of it is restored, because the eval cannot say which part helped.
- **B against C.** Unless B beats C by at least 2 points, the B-only text is deleted: the domain-references section of `AGENTS.md`, plus `RESEARCH_LIFECYCLE_GAPS.md`, `RESEARCH_RELEASE_BOUNDARIES.md`, `INSTITUTION_ONBOARDING.md` and `PILOT_STRATEGY.md`.
- **One exception, declared now.** `DISCLOSURE_RISK_REVIEW.md` and `MIGRATIONS.md` stay whatever the result. Their readers are a statistician and a database operator, not a coding agent. The first is the packet for a review that is still outstanding, and the second holds production SQL that may still need running. A coding-agent eval cannot measure their value to those readers. If B loses, they lose only the root-file pointer, which is the one cost they impose on agents.
- **Failure modes.** A failure seen in at least 2 replicates becomes a new test or lint, not new prose.
