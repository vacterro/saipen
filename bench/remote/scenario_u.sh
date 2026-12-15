#!/bin/bash
# Scenario U: durable user intent on the test machine. The objective arrives as
# an ordinary message (no `cc`) and the session dies before the first model
# call; later R7 arrives the same way mid-goal; between them and after, only
# bare `cc` in empty sessions, killed at random points.
# usage: scenario_u.sh <remote project dir> <label> <local copy dir>
S="$(cd "$(dirname "$0")" && pwd)"; P="$1"; T="$2"; L="$3"; LOG="$S/sessions-$T.jsonl"; : > "$LOG"
# saipen on the test machine as PowerShell reads it; SAIPEN_TEST_EXE overrides
EXE='"$env:USERPROFILE\.cargo\bin\saipen.exe"'
[ -n "$SAIPEN_TEST_EXE" ] && EXE="$SAIPEN_TEST_EXE"
cd "$S"
python setup_proj.py "$P" | tail -1
run() { python dshost.py --project "$P" --saipen "$EXE" --log "$LOG" "$@"; }
run --label "$T-s1" --kill-at-start --prompt "$(cat objective.txt)"
run --label "$T-s2" --kill-after $((RANDOM % 4 + 3)) --prompt "cc"
run --label "$T-s3" --kill-at-start --prompt "$(cat added.txt)"
for i in 4 5 6 7 8; do
  st=$(python status.py "$P")
  echo "before s$i: goal/inbox = $st"
  [ "${st%% *}" = done ] && break
  run --label "$T-s$i" --max-steps 45 --prompt "cc"
done
python fetch.py "$P" "$L"
python -I verify.py "$L" --added; rc=$?; echo "verify exit $rc"; exit $rc
