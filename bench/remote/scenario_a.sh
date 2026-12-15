#!/bin/bash
# Scenario A: DeepSeek host sessions on the test machine, each empty, random kills,
# a handoff arriving while a session works. Args: <remote project> <tag>
S="$(cd "$(dirname "$0")" && pwd)"; P="$1"; T="$2"; LOG="$S/sessions-$T.jsonl"; : > "$LOG"
EXE='"$env:USERPROFILE\.cargo\bin\saipen.exe"'
cd "$S"
python setup_proj.py "$P" | tail -2
k1=$((RANDOM % 4 + 2)); k2=$((RANDOM % 5 + 3))
python dshost.py --project "$P" --saipen "$EXE" --label "$T-s1" --log "$LOG" --kill-after $k1 --prompt "cc $(cat objective.txt)"
python dshost.py --project "$P" --saipen "$EXE" --label "$T-s2" --log "$LOG" --kill-after $k2 --prompt "cc"
( sleep 90; python - "$P" <<'PY'
import sys, pathlib, dshost
text = pathlib.Path("handoff.md").read_text(encoding="utf-8")
code, out = dshost.remote(dshost.HOST, "$t = @'\n" + text + "\n'@\n$t | & \"$env:USERPROFILE\\.cargo\\bin\\saipen.exe\" handoff send '" + sys.argv[1] + "' -")
print("handoff during s3:", out.strip()[-160:])
PY
) &
python dshost.py --project "$P" --saipen "$EXE" --label "$T-s3" --log "$LOG" --max-steps 45 --prompt "cc"
wait
for i in 4 5 6; do
  st=$(python status.py "$P")
  echo "before s$i: goal/inbox = $st"
  [ "$st" = "done 0" ] && break
  python dshost.py --project "$P" --saipen "$EXE" --label "$T-s$i" --log "$LOG" --max-steps 45 --prompt "cc"
done
echo "kills: s1 after $k1, s2 after $k2"
