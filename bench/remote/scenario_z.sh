#!/bin/bash
# Scenario Z: actual ZAICODE on the test machine (SAIHANDOFF XXVIII, XXIX).
# A built ZAICODE CLI runs headless sessions (`zcode --prompt`) against a real
# model; the model reaches the provider through llmproxy.py on this machine
# and an ssh reverse tunnel, so the key never leaves this machine.
#   loader  the production layout (`saipen init --claude`): does ZAICODE's
#           runtime project-config loader see the three SAIPEN hooks?
#   N       an ordinary message: the hooks run, Stop never pushes it
#   C       bare `cc`, five tasks that each ask the model to end its turn:
#           Stop must carry the session past ZAICODE's old fixed continuation
#           cap until every task is done, then let it go
#   E       bare `cc` with nothing left: Stop never pushes it, nothing changes
#   A       ZAICODE's app-server, the desktop's protocol child (zapp.py speaks
#           its protocol), the production layout, its hooks trusted; bare `cc`
#           with five tasks must reach the SAIPEN hooks and be carried to the end
#   AE      the same app-server project, bare `cc` again with nothing left and
#           no new trust grant: the hooks still run, nothing is pushed or changed
# N, C and E run with the SAIPEN hooks as user-level ZAICODE hooks, because
# `zcode --prompt` never runs project (workspace) hooks. A and AE validate the
# app-server, not the desktop GUI and not an installed release.
# zaicode/zverify.py judges the run from its own expectations; zaicode/zref.py
# checks each project on the test machine independently of the agent's claims.
# usage: scenario_z.sh <label>
# env: SAIPEN_TEST_HOST, SAIPEN_TEST_SSH_KEY (optional), LLM_URL (.../v1/chat/completions),
#      LLM_KEY_FILE; SAIPEN_ZEXE_SHA256 (required: the SAIPEN binary that must run);
#      ZAICODE_COMMIT (a build of zaicode_build.sh; without it the run judges an
#      unverified tree and fails its ZAICODE check); ZAICODE_CJS / ZAICODE_TREE /
#      SAIPEN_ZEXE override the remote paths.
# Exit 0 only when every check passes.
set -u
S="$(cd "$(dirname "$0")" && pwd)"; T="${1:?label}"
H="${SAIPEN_TEST_HOST:?}"; K=(-o BatchMode=yes); [ -n "${SAIPEN_TEST_SSH_KEY:-}" ] && K+=(-i "$SAIPEN_TEST_SSH_KEY")
RB='C:\saipen-test\zaicode\bench'; RBF='C:/saipen-test/zaicode/bench'; ROOT='C:\saipen-test\zlive'
ZC="${ZAICODE_COMMIT:-}"; ZSHA="${SAIPEN_ZEXE_SHA256:?sha256 of the SAIPEN binary under test}"
ZT='C:\saipen-test\zaicode\zcode'; [ -n "$ZC" ] && ZT="C:\\saipen-test\\zaicode\\zcode-${ZC:0:9}"
TREE="${ZAICODE_TREE:-$ZT}"
CJS="${ZAICODE_CJS:-$TREE\\apps\\zcode-cli\\packages\\cli\\dist\\zcode.cjs}"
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

if [ -n "$ZC" ]; then rps zprov.ps1 -Commit "$ZC" -Cjs "$CJS" > "$OUT/zcode.txt"
else echo '{"zcode": {"stamp": null, "note": "no ZAICODE_COMMIT: an unverified tree"}}' > "$OUT/zcode.txt"; fi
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
ssh "${K[@]}" "$H" "python $RB\\zapp.py --proj $ROOT\\proj-$T-A --out $ROOT\\$T-AE.jsonl --prompt cc --cjs $CJS" 2>&1 | quiet > "$OUT/app-AE.json"
echo "AE: $(grep -o '"error": "[^"]*' "$OUT/app-AE.json" || echo ok) $(grep -o '"seconds": [0-9]*' "$OUT/app-AE.json")"
scp -q "${K[@]}" "$H:C:/saipen-test/zlive/$T-AE.jsonl" "$OUT/" 2>&1 | quiet
rps zstate.ps1 -Proj "$ROOT\\proj-$T-A" -Exe "$ZEXE" > "$OUT/state-AE.txt"

python "$S/zaicode/zverify.py" "$OUT" "$T" --saipen-sha256 "$ZSHA" --zaicode-commit "$ZC"
rc=$?; echo "verify exit $rc"; exit $rc
