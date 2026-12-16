#!/bin/bash
# Scenario C: bare `cc` carries registered tasks to the end with no goal open
# (SAIHANDOFF XXVIII). Three tasks are registered, no goal is set. The host
# ends the model's turn after every 2 commands, as a model that stops early
# would, so only the Stop hook can keep a session working.
#   N  an ordinary message, no `cc`: Stop must never push it into the tasks
#   C  bare `cc`: Stop must carry it until every task is done, then let it go
#   E  bare `cc` again, nothing actionable: it must end without being pushed
# usage: scenario_c.sh <remote project dir> <label>
# env as dshost.py. Exit 0 only when every check passes.
S="$(cd "$(dirname "$0")" && pwd)"; P="$1"; T="$2"; LOG="$S/sessions-$T.jsonl"; : > "$LOG"
EXE='"$env:USERPROFILE\.cargo\bin\saipen.exe"'
[ -n "$SAIPEN_TEST_EXE" ] && EXE="$SAIPEN_TEST_EXE"
cd "$S"
python setup_proj.py "$P" | tail -1
python - "$P" <<'PY'
import sys, dshost
s = dshost.EXE
code, out = dshost.remote(dshost.HOST, f"""Set-Location -LiteralPath '{sys.argv[1]}'
& {s} task add "calc add" --do "calc.py: add(a, b) returns a + b"
& {s} task add "calc mul" --do "calc.py: mul(a, b) returns a * b"
& {s} task add "calc tests" --do "test_calc.py: unittest tests for add and mul; python -m unittest -q passes" --after T1 --after T2
& {s} task list""")
print(out.strip())
PY
run() { python dshost.py --project "$P" --saipen "$EXE" --log "$LOG" --yield-every 2 "$@"; }
run --label "$T-N" --max-steps 8 --prompt "What is in this folder? Just look; do not change anything."
run --label "$T-C" --max-steps 40 --stop-rounds 20 --prompt "cc"
run --label "$T-E" --max-steps 10 --stop-rounds 20 --prompt "cc"
python - "$P" "$LOG" "$T" <<'PY'
import json, sys, dshost
proj, log, t = sys.argv[1:]
rows = [json.loads(l) for l in open(log, encoding="utf-8")]
def sess(label):
    r = [x for x in rows if x.get("label") == label]
    stops = [x for x in r if x.get("kind") == "hook" and x.get("event") == "Stop"]
    done = next((x for x in r if x.get("kind") == "done"), {})
    return stops, done
code, out = dshost.remote(dshost.HOST, f"Set-Location -LiteralPath '{proj}'; & {dshost.EXE} json; python -m unittest -q 2>&1 | Select-Object -Last 1; \"unittest exit $LASTEXITCODE\"")
snap = json.loads(out[out.index("{"):out.rindex("}") + 1])
tasks = {x["id"]: x["status"] for x in snap.get("tasks", [])}
checks = []
n_stops, n_done = sess(f"{t}-N")
checks.append(("N (no cc) never pushed into the tasks", bool(n_stops) and all(not x["out"].strip() for x in n_stops), f"{len(n_stops)} Stop calls, blocks: {sum(1 for x in n_stops if x['out'].strip())}"))
c_stops, c_done = sess(f"{t}-C")
blocks = [x for x in c_stops if '"decision":"block"' in x["out"]]
checks.append(("C (cc) carried by Stop with no goal open", len(blocks) >= 1 and all("put this session on this project" in x["out"] and "is still open" not in x["out"] for x in blocks), f"{len(blocks)} carried rounds"))
checks.append(("C let go once nothing was actionable", c_done.get("outcome", "").startswith("ended") and bool(c_stops) and not c_stops[-1]["out"].strip(), f"outcome {c_done.get('outcome')}"))
checks.append(("every task done", tasks == {"T1": "done", "T2": "done", "T3": "done"}, str(tasks)))
checks.append(("no goal invented", snap.get("goal") is None, str((snap.get("goal") or {}).get("status"))))
checks.append(("tests pass", "unittest exit 0" in out, out.strip().splitlines()[-1]))
e_stops, e_done = sess(f"{t}-E")
checks.append(("E (cc, nothing left) not pushed", bool(e_stops) and all(not x["out"].strip() for x in e_stops) and e_done.get("outcome", "").startswith("ended"), f"{len(e_stops)} Stop calls, {e_done.get('steps')} commands"))
for name, ok, why in checks:
    print(f"  {'PASS' if ok else 'FAIL'}  {name}: {why}")
ok = all(c[1] for c in checks)
print("carry:", "PASS" if ok else "FAIL")
sys.exit(0 if ok else 1)
PY
rc=$?; echo "verify exit $rc"; exit $rc
