#!/bin/bash
# Scenario T: a project in parts, tracked as SAIPEN tasks (SAIHANDOFF XXVII
# addendum). `cc <objective>` gives P1-P5 (P5 cannot be done here, on
# purpose) and is killed at a random point; the next session runs on the
# other model and is killed too; then two agents work at once on the same
# project while a handoff (P6) arrives; then bare `cc` in empty sessions,
# alternating models, until the goal is closed.
# With MIGRATE=1 (SAIHANDOFF XXXIII) the project also holds an old 8.x
# store, and after session 1 the store moves to the canonical .saipen/ by
# `saipen migrate --apply` resuming a run killed after its first step; every
# later session works on the migrated store.
# usage: scenario_t.sh <remote project dir> <label> <local copy dir>
# env as dshost.py, plus LLM_MODEL_B (the second model; default LLM_MODEL).
S="$(cd "$(dirname "$0")" && pwd)"; P="$1"; T="$2"; L="$3"; LOG="$S/sessions-$T.jsonl"; : > "$LOG"
EXE='"$env:USERPROFILE\.cargo\bin\saipen.exe"'
[ -n "$SAIPEN_TEST_EXE" ] && EXE="$SAIPEN_TEST_EXE"
A="$LLM_MODEL"; B="${LLM_MODEL_B:-$LLM_MODEL}"
cd "$S"
python setup_proj.py "$P" | tail -1
remote() { python - "$P" "$1" <<'PY'
import sys, dshost
code, out = dshost.remote(dshost.HOST, "$env:PATH = [Environment]::GetEnvironmentVariable('PATH','Machine') + ';' + [Environment]::GetEnvironmentVariable('PATH','User')\nSet-Location -LiteralPath '" + sys.argv[1] + "'\n" + sys.argv[2].replace("SAIPEN", dshost.EXE))
print(out.strip())
PY
}
if [ -n "$MIGRATE" ]; then
  remote '$o = (Get-Date).AddHours(-2)
foreach ($d in ".saipen\KNOWLEDGE", ".saipen\recovery", ".saipen\evidence\run-1", ".saipen\logs") { New-Item -ItemType Directory -Force -Path $d | Out-Null }
$u = New-Object Text.UTF8Encoding $false
[IO.File]::WriteAllText("$PWD\.saipen\STATE.md", "phase: idle`nlast: T-1 done`n", $u)
[IO.File]::WriteAllText("$PWD\.saipen\BOARD.md", "# Board`n`n## DONE`n- T-1 repository set up`n", $u)
[IO.File]::WriteAllText("$PWD\.saipen\KNOWLEDGE\windows.md", "Never write repository files with Set-Content: Windows PowerShell 5.1 adds a BOM.`n", $u)
[IO.File]::WriteAllText("$PWD\.saipen\recovery\20261201-STATE.md", "phase: old copy`n", $u)
[IO.File]::WriteAllBytes("$PWD\.saipen\evidence\run-1\out.wav", [byte[]]::new(4096))
[IO.File]::WriteAllText("$PWD\.saipen\logs\run.log", "x`n", $u)
Get-ChildItem -LiteralPath .saipen -Recurse -Force | ForEach-Object { $_.LastWriteTime = $o }
"legacy 8.x store planted: $((Get-ChildItem .saipen -Recurse -File).Count) files"'
fi
k1=$((RANDOM % 4 + 4)); k2=$((RANDOM % 6 + 5))
run() { python dshost.py --project "$P" --saipen "$EXE" --log "$LOG" "$@"; }
run --label "$T-s1" --model "$A" --kill-after $k1 --prompt "cc $(cat tasks_objective.txt)"
echo "after s1: $(python tasks.py "$P")"
if [ -n "$MIGRATE" ]; then
  remote 'Move-Item -LiteralPath .saipen -Destination .saipen0\legacy-8x
"killed after parking: $((Get-ChildItem -Directory -Force -Filter .saipen*).Name -join " ")"
& SAIPEN migrate --apply; "exit $LASTEXITCODE"
& SAIPEN migrate --apply | Select-Object -Last 1
(& SAIPEN json) -match "\"layout\":\"canonical\"" | ForEach-Object { if ($_) { "json layout canonical" } else { "json layout NOT canonical" } }'
fi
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
code, out = dshost.remote(dshost.HOST, "$t = @'\n" + text + "\n'@\n$t | & " + dshost.EXE + " handoff send '" + sys.argv[1] + "' -")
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
python -I verify_tasks.py "$L"; rc=$?; echo "verify exit $rc"; exit $rc
