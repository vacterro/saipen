#!/bin/bash
# Scenario R: interrupted sessions, a handoff delivered, the test machine rebooted,
# then only bare `cc` in empty sessions until the work is done.
S="$(cd "$(dirname "$0")" && pwd)"; P="$1"; T="$2"; LOG="$S/sessions-$T.jsonl"; : > "$LOG"
EXE='"$env:USERPROFILE\.cargo\bin\saipen.exe"'
cd "$S"
python setup_proj.py "$P" | tail -1
k1=$((RANDOM % 4 + 3)); k2=$((RANDOM % 6 + 3))
python dshost.py --project "$P" --saipen "$EXE" --label "$T-s1" --log "$LOG" --kill-after $k1 --prompt "cc $(cat objective.txt)"
python dshost.py --project "$P" --saipen "$EXE" --label "$T-s2" --log "$LOG" --kill-after $k2 --prompt "cc"
python - "$P" <<'PY'
import sys, pathlib, dshost
text = pathlib.Path("handoff.md").read_text(encoding="utf-8")
code, out = dshost.remote(dshost.HOST, "$t = @'\n" + text + "\n'@\n$t | & \"$env:USERPROFILE\\.cargo\\bin\\saipen.exe\" handoff send '" + sys.argv[1] + "' -")
print("handoff before reboot:", out.strip()[-120:])
PY
echo "state before reboot: $(python status.py "$P")"
ssh ${SAIPEN_TEST_SSH_KEY:+-i "$SAIPEN_TEST_SSH_KEY"} -o BatchMode=yes "$SAIPEN_TEST_HOST" "shutdown /r /t 5 /c saipen-reboot-test" 2>&1 | tr -d '\r'
t0=$(date +%s); sleep 60
until ssh ${SAIPEN_TEST_SSH_KEY:+-i "$SAIPEN_TEST_SSH_KEY"} -o BatchMode=yes -o ConnectTimeout=5 "$SAIPEN_TEST_HOST" "exit 0" 2>/dev/null; do sleep 10; [ $(( $(date +%s) - t0 )) -gt 900 ] && { echo "test machine did not come back"; exit 1; }; done
echo "test machine back after $(( $(date +%s) - t0 )) s; boot: $(ssh ${SAIPEN_TEST_SSH_KEY:+-i "$SAIPEN_TEST_SSH_KEY"} -o BatchMode=yes "$SAIPEN_TEST_HOST" "(Get-CimInstance Win32_OperatingSystem).LastBootUpTime.ToString('s')" 2>&1 | tr -d '\r')"
echo "state after reboot: $(python status.py "$P")"
for i in 3 4 5 6 7; do
  st=$(python status.py "$P")
  echo "before s$i: goal/inbox = $st"
  [ "$st" = "done 0" ] && break
  python dshost.py --project "$P" --saipen "$EXE" --label "$T-s$i" --log "$LOG" --max-steps 45 --prompt "cc"
done
echo "kills: s1 after $k1, s2 after $k2"
