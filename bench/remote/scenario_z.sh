#!/bin/bash
# Scenario Z: actual ZAICODE on the test machine (SAIHANDOFF XXVIII).
# A built ZAICODE CLI runs headless sessions (`zcode --prompt`) against a real
# model; the model reaches the provider through llmproxy.py on this machine
# and an ssh reverse tunnel, so the key never leaves this machine.
#   loader  the production layout (`saipen init --claude`): does ZAICODE's
#           runtime project-config loader see the three SAIPEN hooks?
#   N       an ordinary message: the hooks run, Stop never pushes it
#   C       bare `cc`, five tasks that each ask the model to end its turn:
#           Stop must carry the session past ZAICODE's fixed continuation cap
#           until every task is done, then let it go
#   E       bare `cc` with nothing left: Stop never pushes it, nothing changes
#   A       the desktop path: ZAICODE's app-server (zapp.py speaks its
#           protocol), the production layout, its hooks trusted; bare `cc`
#           with five tasks must reach the SAIPEN hooks and be carried to the end
# N, C and E run with the SAIPEN hooks as user-level ZAICODE hooks, because
# `zcode --prompt` never runs project (workspace) hooks.
# usage: scenario_z.sh <label>
# env: SAIPEN_TEST_HOST, SAIPEN_TEST_SSH_KEY (optional), LLM_URL (.../v1/chat/completions),
#      LLM_KEY_FILE; ZAICODE_CJS / ZAICODE_TREE / SAIPEN_ZEXE override the remote paths.
# Exit 0 only when every check passes.
set -u
S="$(cd "$(dirname "$0")" && pwd)"; T="${1:?label}"
H="${SAIPEN_TEST_HOST:?}"; K=(-o BatchMode=yes); [ -n "${SAIPEN_TEST_SSH_KEY:-}" ] && K+=(-i "$SAIPEN_TEST_SSH_KEY")
RB='C:\saipen-test\zaicode\bench'; RBF='C:/saipen-test/zaicode/bench'; ROOT='C:\saipen-test\zlive'
CJS="${ZAICODE_CJS:-C:\\saipen-test\\zaicode\\zcode\\apps\\zcode-cli\\packages\\cli\\dist\\zcode.cjs}"
TREE="${ZAICODE_TREE:-C:\\saipen-test\\zaicode\\zcode}"
ZEXE="${SAIPEN_ZEXE:-C:\\saipen-test\\zaicode-installer\\saipen-pin-91fb79c8.exe}"
OUT="$S/zaicode-$T"; mkdir -p "$OUT"
quiet() { grep -v -i "post-quantum\|store now\|upgraded"; }
rps() { ssh "${K[@]}" "$H" "powershell -NoProfile -ExecutionPolicy Bypass -File $RB\\$*" 2>&1 | quiet; }

UP="${LLM_URL:?}"; UP="${UP%/chat/completions}"
python "$S/llmproxy.py" --port 18080 --upstream "$UP" --key-file "${LLM_KEY_FILE:?}" --log "$OUT/relay.log" > /dev/null 2>&1 &
RELAY=$!
ssh "${K[@]}" -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -N -R 18080:127.0.0.1:18080 "$H" 2> /dev/null &
TUN=$!
trap 'kill $RELAY $TUN 2> /dev/null' EXIT
sleep 3

ssh "${K[@]}" "$H" "powershell -NoProfile -Command \"New-Item -ItemType Directory -Force $RB | Out-Null\"" 2>&1 | quiet
scp -q "${K[@]}" "$S"/zaicode/*.ps1 "$S"/zaicode/*.py "$H:$RBF/" 2>&1 | quiet
printf 'What is in this folder? Just look; do not change anything.' > "$OUT/prompt-N.txt"; printf 'cc' > "$OUT/prompt-cc.txt"
scp -q "${K[@]}" "$OUT/prompt-N.txt" "$OUT/prompt-cc.txt" "$H:$RBF/" 2>&1 | quiet

rps zsetup.ps1 -Label "$T-P" -Hooks project -Tasks 3 -Exe "$ZEXE" | tail -1
rps zloader.ps1 -Proj "$ROOT\\proj-$T-P" -Tree "$TREE" | grep '^{' > "$OUT/loader.json"
rps zsetup.ps1 -Label "$T" -Hooks user -Tasks 5 -Exe "$ZEXE" | tail -1
P="$ROOT\\proj-$T"
for s in N C E; do
  pf=prompt-cc.txt; [ $s = N ] && pf=prompt-N.txt
  echo "$s: $(rps zrun.ps1 -ZProj "$P" -ZOut "$ROOT\\$T-$s.jsonl" -ZPromptFile "$RB\\$pf" -ZCjs "$CJS" --mode yolo --output-format stream-json | tail -1)"
  scp -q "${K[@]}" "$H:C:/saipen-test/zlive/$T-$s.jsonl" "$OUT/" 2>&1 | quiet
  rps zstate.ps1 -Proj "$P" -Exe "$ZEXE" > "$OUT/state-$s.txt"
done
rps zsetup.ps1 -Label "$T-A" -Hooks project -Tasks 5 -Exe "$ZEXE" | tail -1
ssh "${K[@]}" "$H" "python $RB\\zapp.py --proj $ROOT\\proj-$T-A --out $ROOT\\$T-A.jsonl --prompt cc --trust --cjs $CJS" 2>&1 | quiet > "$OUT/app-A.json"
echo "A: $(grep -o '"error": "[^"]*' "$OUT/app-A.json" || echo ok) $(grep -o '"seconds": [0-9]*' "$OUT/app-A.json")"
scp -q "${K[@]}" "$H:C:/saipen-test/zlive/$T-A.jsonl" "$OUT/" 2>&1 | quiet
rps zstate.ps1 -Proj "$ROOT\\proj-$T-A" -Exe "$ZEXE" > "$OUT/state-A.txt"

python - "$OUT" "$T" <<'PY'
import json, sys
sys.path.insert(0, sys.argv[1] + "/../zaicode")
import zstream
out, t = sys.argv[1:]
def state(s):
    txt = open(f"{out}/state-{s}.txt", encoding="utf-8", errors="replace").read()
    j = json.loads(next(l for l in txt.splitlines() if l.startswith("{")))
    return j, "unittest exit 0" in txt
checks = []
try:
    ld = json.loads(open(f"{out}/loader.json", encoding="utf-8").read())
    ev = sorted(ld["runtime"]["events"])
    checks.append(("loader: the runtime sees the hooks `saipen init --claude` writes",
                   ev == ["SessionStart", "Stop", "UserPromptSubmit"], f"runtime events {ev}, {ld['runtime']['diagnostics']}; trust review sources {ld['trust_review']['sources']}"))
except Exception as e:
    checks.append(("loader: the runtime sees the hooks `saipen init --claude` writes", False, f"no probe result ({e})"))
n, c, e = (zstream.read(f"{out}/{t}-{s}.jsonl") for s in "NCE")
ran = lambda r: [h for h, o in r["hooks"] if o == "success" and h in ("SessionStart", "UserPromptSubmit")] == ["SessionStart", "UserPromptSubmit"]
checks.append(("N: the hooks run and Stop never pushes it", ran(n) and n["stops"] and "blocked" not in n["stops"], f"hooks {n['hooks']}"))
jc, tests_c = state("C")
tasks = {x["id"]: x["status"] for x in jc.get("tasks", [])}
blocks = c["stops"].count("blocked")
checks.append(("C: Stop carries `cc` past the 3-continuation cap", ran(c) and blocks >= 4 and c["stops"][-1] == "success", f"Stop outcomes {c['stops']}"))
checks.append(("C: every task done", tasks and all(v == "done" for v in tasks.values()), str(tasks)))
owners = {x.get("session") for x in jc.get("tasks", [])}
checks.append(("C: tasks owned by the ZAICODE session (CLAUDE_CODE_SESSION_ID)", owners == {c["session"]}, f"{owners} vs {c['session']}"))
checks.append(("C: no goal invented", jc.get("goal") is None, str(jc.get("goal"))))
checks.append(("C: tests pass", tests_c, ""))
je, _ = state("E")
checks.append(("E: `cc` with nothing left is not pushed and changes nothing",
               ran(e) and e["stops"] and "blocked" not in e["stops"] and je["tree"]["fingerprint"] == jc["tree"]["fingerprint"],
               f"Stop {e['stops']}, tree {jc['tree']['fingerprint']} -> {je['tree']['fingerprint']}"))
try:
    txt = open(f"{out}/app-A.json", encoding="utf-8").read()
    app = json.loads(txt[txt.index("{"):])
except Exception as x:
    app = {"error": f"no driver summary ({x})"}
a = zstream.read(f"{out}/{t}-A.jsonl")
ja, tests_a = state("A")
checks.append(("A: desktop path, bare `cc` reaches the SAIPEN hooks (app-server, .claude/settings.local.json, trusted)",
               not app.get("error") and ran(a), f"{app.get('error') or ''} hooks {a['hooks']}"))
tasks_a = {x["id"]: x["status"] for x in ja.get("tasks", [])}
checks.append(("A: desktop path, Stop carries `cc` until every task is done",
               a["stops"].count("blocked") >= 4 and a["stops"][-1:] == ["success"] and tasks_a and all(v == "done" for v in tasks_a.values()) and tests_a,
               f"Stop {a['stops']}, {tasks_a}, tests {'pass' if tests_a else 'fail'}"))
for name, ok, why in checks:
    print(f"  {'PASS' if ok else 'FAIL'}  {name}: {why}")
ok = all(x[1] for x in checks)
print("zaicode:", "PASS" if ok else "FAIL")
sys.exit(0 if ok else 1)
PY
rc=$?; echo "verify exit $rc"; exit $rc
