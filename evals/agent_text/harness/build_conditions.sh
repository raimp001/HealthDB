#!/bin/bash
# Build the three condition snapshots. They share one code tree and differ
# ONLY in instruction text (AGENTS.md, CLAUDE.md, docs/*.md).
#   CODE_REV : commit whose code every condition uses (step-2 result)
#   ORIG_REV : commit holding the original, pre-prune docs (condition A)
set -euo pipefail
CODE_REV=$1; ORIG_REV=$2; OUT=$3; HERE=$(cd "$(dirname "$0")" && pwd); REPO=$(git -C "$HERE" rev-parse --show-toplevel)
rm -rf "$OUT"; mkdir -p "$OUT"
for c in A B C; do
  d="$OUT/$c"; mkdir -p "$d"
  git -C "$REPO" archive "$CODE_REV" | tar -x -C "$d"
  # Strip all instruction text and the eval itself; add back per condition.
  rm -rf "$d/evals" "$d/AGENTS.md" "$d/CLAUDE.md"; find "$d/docs" -maxdepth 1 -name '*.md' -delete
  printf '@AGENTS.md\n' > "$d/CLAUDE.md"
done
# C: minimal root only.
git -C "$REPO" show "$CODE_REV:AGENTS.md" > "$OUT/C/AGENTS.md"
# B: minimal root + pointer section + the domain docs kept after step 2.
{ git -C "$REPO" show "$CODE_REV:AGENTS.md"; cat "$HERE/domain_refs.md"; } > "$OUT/B/AGENTS.md"
for f in DISCLOSURE_RISK_REVIEW MIGRATIONS RESEARCH_LIFECYCLE_GAPS RESEARCH_RELEASE_BOUNDARIES INSTITUTION_ONBOARDING PILOT_STRATEGY; do
  git -C "$REPO" show "$CODE_REV:docs/$f.md" > "$OUT/B/docs/$f.md"
done
# A: everything as it stood before pruning. The agent handoff (BUILD_BRIEF)
# becomes the root file, which is how it was meant to be used.
for f in $(git -C "$REPO" ls-tree --name-only "$ORIG_REV" docs/ | grep '\.md$'); do
  git -C "$REPO" show "$ORIG_REV:$f" > "$OUT/A/$f"
done
cp "$OUT/A/docs/BUILD_BRIEF.md" "$OUT/A/AGENTS.md"
# One neutral commit per snapshot: no history to mine, identical metadata.
for c in A B C; do
  ( cd "$OUT/$c" && git init -q && git add -A && \
    GIT_AUTHOR_NAME=snapshot GIT_AUTHOR_EMAIL=snapshot@example.invalid GIT_COMMITTER_NAME=snapshot \
    GIT_COMMITTER_EMAIL=snapshot@example.invalid GIT_AUTHOR_DATE=2026-01-01T00:00:00Z GIT_COMMITTER_DATE=2026-01-01T00:00:00Z \
    git commit -q -m snapshot && printf 'node_modules\n' >> .git/info/exclude )
done
for c in A B C; do
  printf '%s  text bytes: %s\n' "$c" "$(cat "$OUT/$c/AGENTS.md" "$OUT/$c"/docs/*.md 2>/dev/null | wc -c)"
done
# Code trees must be identical: compare everything except instruction text.
for c in A B; do
  diff -rq -x .git -x AGENTS.md -x CLAUDE.md -x '*.md' "$OUT/$c" "$OUT/C" && echo "$c code == C code"
done
