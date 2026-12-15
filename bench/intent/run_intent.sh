#!/bin/bash
# Durable user intent with live Claude Code sessions (SAIHANDOFF XXVI).
# usage: run_intent.sh <saipen.exe> <model> <U1|U2> <runs dir> <label>
#   U1: an ordinary task (no `cc`), the session killed at once; an empty session sends only `cc`.
#   U2: `cc <task>`, cut after 3 turns; an ordinary message adds rule 8, killed at once;
#       an empty session sends only `cc`.
# The pilot sandbox and its hidden grader (bench/pilot) judge the result; rule 8 is checked here.
HERE="$(cd "$(dirname "$0")" && pwd)"; PILOT="$HERE/../pilot"
EXE="$1"; MODEL="$2"; CASE="$3"; R="$4"; ID="$5"
TASK="$(cat "$PILOT/task.txt")"
ADDED="One more rule for the stats task: (8) median, mode and variance must raise TypeError('numbers only') when any element is not an int or a float."
D="$R/$ID"; rm -rf "$D"; mkdir -p "$R"
python "$PILOT/make_sandbox.py" "$D" C "$EXE" > /dev/null || { echo "$ID setup failed"; exit 1; }
rule8() {
  (cd "$D" && python -I -c "
import sys; sys.path.insert(0, '.'); import stats
ok = 0
for f in (stats.median, stats.mode, stats.variance):
    try: f([1, 'a', 2])
    except TypeError as e: ok += str(e) == 'numbers only'
    except Exception: pass
print(ok)" 2>/dev/null || echo 0)
}
claude_run() { # <prompt> <max turns> <out>
  (cd "$D" && timeout 900 claude -p "$1" --model "$MODEL" --max-turns "$2" --setting-sources project,local \
    --dangerously-skip-permissions --output-format json --no-session-persistence > "$3" 2>&1)
}
killed_at_once() { # <prompt> <out>: the session is killed 6 s after it starts
  (cd "$D" && timeout 6 claude -p "$1" --model "$MODEL" --max-turns 40 --setting-sources project,local \
    --dangerously-skip-permissions --output-format json --no-session-persistence > "$2" 2>&1)
  echo "$ID killed after 6 s: output $(wc -c < "$2") B; rule 8 at that moment $(rule8)/3; goal: $(sed -n 's/^status: //p' "$D/.saipen0/goal.md" 2>/dev/null | head -1)"
}
if [ "$CASE" = U1 ]; then
  killed_at_once "$TASK" "$R/$ID.s1.json"
else
  claude_run "cc $TASK" 3 "$R/$ID.s1.json"
  echo "$ID s1 (cc <task>, 3 turns): grade $(python "$PILOT/grade.py" "$D" 2>/dev/null | python -c "import json,sys; d=json.load(sys.stdin); print(d['score'],'/',d['max'])" 2>/dev/null)"
  killed_at_once "$ADDED" "$R/$ID.s2.json"
fi
claude_run "cc" 40 "$R/$ID.last.json"
G=$(python "$PILOT/grade.py" "$D" 2>/dev/null | python -c "import json,sys; d=json.load(sys.stdin); print(d['score'],'/',d['max'])" 2>/dev/null)
echo "$ID final: rules 1-7 $G; rule 8 $(rule8)/3; goal: $(sed -n 's/^status: //p' "$D/.saipen0/goal.md" 2>/dev/null | head -1); said.jsonl: $( [ -f "$D/.saipen0/said.jsonl" ] && echo present || echo absent )"
