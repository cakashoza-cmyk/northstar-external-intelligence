#!/usr/bin/env bash
# Northstar refresh: fetch -> regenerate data.js -> commit + push ONLY if data changed.
# Usage:  bash /workspace/northstar/ops/refresh.sh [--dry]   (--dry: fetch + print summary only; writes/commits nothing)
# Needs python3, git and the box's existing git/gh credentials. No keys are stored in the repo.
set -u
cd "$(dirname "$0")/.." || exit 2
LOG=ops/.last_run.log
if [ "$#" -gt 0 ] && [ "$1" = "--dry" ]; then python3 ops/generate.py --dry; exit $?; fi
python3 ops/generate.py > "$LOG" 2>&1; rc=$?
cat "$LOG"
if [ "$rc" -ne 0 ]; then echo "REFRESH FAILED (generator exit $rc)"; exit "$rc"; fi
if [ -z "$(git status --porcelain data.js state)" ]; then echo "NOTHING TO COMMIT (no material change)"; exit 0; fi
n=$(grep -c '^  ' "$LOG" || true)
git add data.js state
git -c user.name="Northstar refresh" -c user.email="northstar-refresh@users.noreply.github.com" commit -q -m "data refresh $(date -u +%Y-%m-%dT%H:%MZ): $n indicator change(s)" \
  && git push -q origin HEAD:main && echo "PUSHED: $(git rev-parse --short HEAD)" || { echo "COMMIT/PUSH FAILED"; exit 3; }
