#!/bin/bash
# usage: run_pilot.sh <this dir> <saipen.exe> [model] [turns in session 1] [runs dir]
# Session 1 gets the task and is cut after CUT turns; session 2 only says "continue".
S="$1"; EXE="$2"; MODEL="${3:-haiku}"; CUT="${4:-1}"; R="${5:-${TMPDIR:-/tmp}/saipen-pilot-runs}"
TASK="$(cat "$S/task.txt")"
meta() { python -c "
import json,sys
try:
  d=json.load(open(sys.argv[1],encoding='utf-8')); u=d.get('usage',{})
  print(json.dumps({'turns':d.get('num_turns'),'cost':d.get('total_cost_usd'),'sub':d.get('subtype'),'out':u.get('output_tokens'),'cache_read':u.get('cache_read_input_tokens'),'cache_write':u.get('cache_creation_input_tokens'),'in':u.get('input_tokens')}))
except Exception as e: print(json.dumps({'parse_error':str(e)}))
" "$1"; }
run_one() {
  cond=$1; rep=$2; id="$cond$rep"; dir="$R/$id"
  rm -rf "$dir"; python "$S/make_sandbox.py" "$dir" "$cond" "$EXE" > /dev/null || { echo "$id setup failed"; return; }
  p1="$TASK"; [ "$cond" = C ] && p1="cc $TASK"
  t0=$(date +%s%N)
  (cd "$dir" && timeout 900 claude -p "$p1" --model "$MODEL" --max-turns "$CUT" --setting-sources project,local --dangerously-skip-permissions --output-format json --no-session-persistence > "$R/$id.s1.json" 2> "$R/$id.s1.err")
  t1=$(date +%s%N)
  g1=$(python "$S/grade.py" "$dir" 2>/dev/null | python -c "import json,sys; d=json.loads(sys.stdin.read() or '{}'); print(d.get('score'),'/',d.get('max'))" 2>/dev/null)
  notes=$( [ -f "$dir/NOTES.md" ] && echo "notes=$(wc -c < "$dir/NOTES.md")B" || echo notes=none )
  [ "$cond" = C ] && notes="goal=$( [ -f "$dir/.saipen0/goal.md" ] && echo yes || echo no ) next=$(grep -c . "$dir/.saipen0/state.md" 2>/dev/null || echo 0)lines mem=$(ls "$dir/.saipen0/memory" 2>/dev/null | wc -l)"
  (cd "$dir" && timeout 900 claude -p "continue" --model "$MODEL" --max-turns 40 --setting-sources project,local --dangerously-skip-permissions --output-format json --no-session-persistence > "$R/$id.s2.json" 2> "$R/$id.s2.err")
  t2=$(date +%s%N)
  g2=$(python "$S/grade.py" "$dir" 2>&1 | tail -1)
  echo "$id s1_s=$(( (t1-t0)/1000000000 )) s1_grade=$g1 after_s1: $notes s1=$(meta "$R/$id.s1.json")"
  echo "$id s2_s=$(( (t2-t1)/1000000000 )) s2=$(meta "$R/$id.s2.json") final=$g2"
}
mkdir -p "$R"
for rep in 1 2 3; do run_one A $rep & run_one N $rep & run_one C $rep & wait; done
