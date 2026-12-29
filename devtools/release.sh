#!/bin/bash
# Test, then push the branch and main. Stops at the first failing test. Usage: devtools/release.sh "vX: message"
cd "$(dirname "$0")/.." || exit 1
python3 -m compileall -q matcher devtools || exit 1
for t in safety hunter_pack; do
  r=$(SHOKO_URL=http://x SHOKO_API_KEY=x DB_PATH=/tmp/t.db PYTHONPATH=. python3 devtools/tools_${t}_test.py 2>&1 | tail -6)
  echo "$r" | tail -1
  echo "$r" | tail -1 | grep -q "failures: 0$" || { echo "$r"; echo "NOT RELEASED"; exit 1; }
done
git add -A; git commit -q --allow-empty -m "$1"; git push -q origin test-v10.14 || exit 1
echo "test sha $(git rev-parse HEAD)"
git checkout -q main && git fetch -q && git reset -q --hard origin/main && git checkout test-v10.14 -- matcher README.md Dockerfile entrypoint.sh && git commit -qm "$1" && git push -q origin main
M=$(git rev-parse HEAD); git checkout -q test-v10.14
for i in $(seq 1 45); do r=$(gh api "repos/Dumbkid234/shoko-ai-matcher/actions/runs?head_sha=$M" --jq '.workflow_runs[0]|"\(.status) \(.conclusion)"' 2>&1); case "$r" in completed*) break;; esac; sleep 11; done
echo "build: $r"
