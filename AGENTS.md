# HealthDB

Cancer research data platform in a closed, synthetic-data pilot. React in `src/`, FastAPI in `api/`, deployed by Vercel from `main`.

The checks are the spec: `python -m pytest tests/`, `CI=true npm test -- --watchAll=false`, `npm run build`, `python scripts/smoke_boot.py`. When prose and a check disagree, the check wins.

What no check can decide for you:

- Every record is a person. The patient owns their data, consent is revocable, and researchers see only what they are permitted to. Never weaken consent, revocation, access logs or de-identification to ship, and never loosen a safety test to make it pass.
- Never invent anything that reads as fact: partners, patients, datasets, approvals, certifications, results, counts. An honest empty state beats plausible filler.
- A prototype acknowledgement is not research consent and must never authorize data use.
- "Could not check" is its own answer. Report it as unverified, never as a pass.
- This is research infrastructure, not care. No copy or feature may read as clinical advice.
- Other agents push here. Fetch `main` first; merge, never rewrite or force-push.
