#!/bin/bash
# Scenario T: a project in parts, tracked as SAIPEN tasks (SAIHANDOFF XXVII
# addendum). `cc <objective>` gives P1-P5 (P5 cannot be done here, on
# purpose) and is killed at a random point; the next session runs on the
# other model and is killed too; then two agents work at once on the same
# project while a handoff (P6) arrives; then bare `cc` in empty sessions,
# alternating models, until the goal is closed.
# usage: scenario_t.sh <remote project dir> <label> <local copy dir>
# env as dshost.py, plus LLM_MODEL_B (the second model; default LLM_MODEL).
S="$(cd "$(dirname "$0")" && pwd)"; P="$1"; T="$2"; L="$3"; LOG="$S/sessions-$T.jsonl"; : > "$LOG"
EXE='"$env:USERPROFILE\.cargo\bin\saipen.exe"'
[ -n "$SAIPEN_TEST_EXE" ] && EXE="$SAIPEN_TEST_EXE"
A="$LLM_MODEL"; B="${LLM_MODEL_B:-$LLM_MODEL}"
cd "$S"
python setup_proj.py "$P" | tail -1
k1=$((RANDOM % 4 + 4)); k2=$((RANDOM % 6 + 5))
run() { python dshost.py --project "$P" --saipen "$EXE" --log "$LOG" "$@"; }
run --label "$T-s1" --model "$A" --kill-after $k1 --prompt "cc $(cat tasks_objective.txt)"
echo "after s1: $(python tasks.py "$P")"
run --label "$T-s2" --model "$B" --kill-after $k2 --prompt "cc"
echo "after s2: $(python tasks.py "$P")"
# two agents at once on the same project; the handoff arrives while they work
run --label "$T-s3a" --model "$A" --max-steps 30 --prompt "cc" &
sleep 20
run --label "$T-s3b" --model "$B" --max-steps 30 --prompt "cc" &
sleep 120
python - "$P" <<'PY'
import sys, pathlib, dshost
text = pathlib.Path("tasks_handoff.md").read_text(encoding="utf-8")
code, out = dshost.remote(dshost.HOST, "$t = @'\n" + text + "\n'@\n$t | & \"$env:USERPROFILE\\.cargo\\bin\\saipen.exe\" handoff send '" + sys.argv[1] + "' -")
print("handoff during the two agents:", out.strip()[-120:])
PY
wait
echo "after the two agents: $(python tasks.py "$P")"
for i in 4 5 6 7 8 9; do
  st=$(python status.py "$P"); echo "before s$i: goal/inbox = $st"
  [ "${st%% *}" = done ] && break
  m="$A"; [ $((i % 2)) -eq 1 ] && m="$B"
  run --label "$T-s$i" --model "$m" --max-steps 45 --prompt "cc"
  echo "after s$i: $(python tasks.py "$P")"
done
echo "kills: s1 after $k1, s2 after $k2"
python fetch.py "$P" "$L"
python -I verify_tasks.py "$L"; echo "verify exit $?"
