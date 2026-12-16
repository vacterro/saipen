#!/bin/bash
# Scenario G: the packaged ZAICODE desktop app itself, its real window, on the
# test machine (SAIHANDOFF XXIX). The unpacked app of one commit is sent there
# (its ZAICODE.exe sha256 checked on arrival) and zaicode/zgui.ps1 runs
# zaicode/zgui.cjs in the signed-in user's desktop session: a disposable
# profile, the project's hooks trusted, then two new sessions typed into the
# composer like an operator does:
#   G1  bare `cc` in the production layout with five tasks: Stop must carry it
#       until every task is done
#   G2  a new session (as after /clear), bare `cc` with nothing left: the
#       hooks run, nothing is pushed or changed
# zaicode/zverify.py --gui judges it with the same independent checks as Z.
# usage: scenario_g.sh <label>
# env: as scenario_z.sh (SAIPEN_TEST_HOST, LLM_URL, LLM_KEY_FILE, SAIPEN_ZEXE_SHA256,
#      ZAICODE_COMMIT: its CLI build is used for the trust grant), and
#      ZAICODE_GUI_DIR: the unpacked app (win-unpacked) packaged from ZAICODE_COMMIT.
#      ZAICODE_GUI_OVERLAY (experiment only): a folder of packages put in a copy of
#      the app's node_modules; the run then fails "the package ran as built".
#      ZAICODE_GUI_INSTALLER: the NSIS installer packaged with ZAICODE_GUI_DIR; the
#      app is then installed with it (silent, current user) and the installed
#      ZAICODE.exe is run, then uninstalled: installed-build validation.
#      ZAICODE_PLAYWRIGHT: playwright-core from a source build of ZAICODE_COMMIT, when
#      ZAICODE_GUI_DIR is not inside one (an app unpacked from the installer).
# Exit 0 only when every check passes.
set -u
S="$(cd "$(dirname "$0")" && pwd)"; T="${1:?label}"
H="${SAIPEN_TEST_HOST:?}"; K=(-o BatchMode=yes); [ -n "${SAIPEN_TEST_SSH_KEY:-}" ] && K+=(-i "$SAIPEN_TEST_SSH_KEY")
ZC="${ZAICODE_COMMIT:?}"; ZSHA="${SAIPEN_ZEXE_SHA256:?}"; GUI="${ZAICODE_GUI_DIR:?unpacked ZAICODE app}"
RB='C:\saipen-test\zaicode\bench'; RBF='C:/saipen-test/zaicode/bench'; ROOT='C:\saipen-test\zlive'
GR="C:\\saipen-test\\zaicode\\gui-${ZC:0:9}"; GRF="C:/saipen-test/zaicode/gui-${ZC:0:9}"
CLI="C:\\saipen-test\\zaicode\\zcode-${ZC:0:9}\\apps\\zcode-cli\\packages\\cli\\dist\\zcode.cjs"
ZEXE="${SAIPEN_ZEXE:-C:\\saipen-test\\zaicode-installer\\saipen-pin-91fb79c8.exe}"
OUT="$S/zaicode-$T"; rm -rf "$OUT"; mkdir -p "$OUT"
quiet() { grep -v -i "post-quantum\|store now\|upgraded"; }
rps() { ssh "${K[@]}" "$H" "powershell -NoProfile -ExecutionPolicy Bypass -File $RB\\$*" 2>&1 | quiet; }
fail() { echo "FAILED: $*"; exit 1; }

GSHA="$(sha256sum "$GUI/ZAICODE.exe" | cut -c1-64)" || fail "no ZAICODE.exe in $GUI"
ASHA="$(sha256sum "$GUI/resources/app.asar" | cut -c1-64)" || fail "no app.asar in $GUI"
RSHA="$(ssh "${K[@]}" "$H" "powershell -NoProfile -Command \"if (Test-Path $GR\\ZAICODE.exe) { (Get-FileHash $GR\\ZAICODE.exe).Hash.ToLower() }\"" 2>&1 | quiet | tr -d '\r')"
if [ "$RSHA" != "$GSHA" ]; then
  tar -C "$GUI" -cf "$OUT/gui.tar" . || fail "tar of $GUI"
  scp -q "${K[@]}" "$OUT/gui.tar" "$H:C:/saipen-test/zaicode/gui.tar" 2>&1 | quiet
  ssh "${K[@]}" "$H" "powershell -NoProfile -Command \"if (Test-Path $GR) { cmd /c rmdir /s /q $GR }; New-Item -ItemType Directory -Force $GR | Out-Null; tar -xf C:\\saipen-test\\zaicode\\gui.tar -C $GRF; Remove-Item C:\\saipen-test\\zaicode\\gui.tar\"" 2>&1 | quiet
  rm -f "$OUT/gui.tar"
  RSHA="$(ssh "${K[@]}" "$H" "powershell -NoProfile -Command \"(Get-FileHash $GR\\ZAICODE.exe).Hash.ToLower()\"" 2>&1 | quiet | tr -d '\r')"
  [ "$RSHA" = "$GSHA" ] || fail "ZAICODE.exe on the test machine is not the one sent ($RSHA)"
fi
if [ -n "${ZAICODE_GUI_OVERLAY:-}" ]; then
  ls "$ZAICODE_GUI_OVERLAY" > "$OUT/overlay.txt" && tar -C "$ZAICODE_GUI_OVERLAY" -cf "$OUT/overlay.tar" . || fail "overlay $ZAICODE_GUI_OVERLAY"
  scp -q "${K[@]}" "$OUT/overlay.tar" "$H:C:/saipen-test/zaicode/overlay.tar" 2>&1 | quiet
  ssh "${K[@]}" "$H" "powershell -NoProfile -Command \"if (Test-Path $GR-x) { cmd /c rmdir /s /q $GR-x }; robocopy $GR $GR-x /E /NFL /NDL /NJH /NJS /NP | Out-Null; New-Item -ItemType Directory -Force $GR-x\\node_modules | Out-Null; tar -xf C:\\saipen-test\\zaicode\\overlay.tar -C $GRF-x/node_modules; Remove-Item C:\\saipen-test\\zaicode\\overlay.tar\"" 2>&1 | quiet
  rm -f "$OUT/overlay.tar"; GR="$GR-x"
  RSHA="$(ssh "${K[@]}" "$H" "powershell -NoProfile -Command \"(Get-FileHash $GR\\ZAICODE.exe).Hash.ToLower()\"" 2>&1 | quiet | tr -d '\r')"
  [ "$RSHA" = "$GSHA" ] || fail "the overlay copy's ZAICODE.exe is not the one sent ($RSHA)"
  echo "EXPERIMENTAL: added in $GR\\node_modules: $(tr '\n' ' ' < "$OUT/overlay.txt")"
fi
echo "gui: $GR, ZAICODE.exe sha256 $GSHA"

UP="${LLM_URL:?}"; UP="${UP%/chat/completions}"
python "$S/llmproxy.py" --port 18080 --upstream "$UP" --key-file "${LLM_KEY_FILE:?}" --log "$OUT/relay.log" > /dev/null 2>&1 &
RELAY=$!
ssh "${K[@]}" -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -N -R 18080:127.0.0.1:18080 "$H" 2> /dev/null &
TUN=$!
trap 'kill $RELAY $TUN 2> /dev/null' EXIT
sleep 3
if [ -n "${ZAICODE_GUI_INSTALLER:-}" ]; then
  ISHA="$(sha256sum "$ZAICODE_GUI_INSTALLER" | cut -c1-64)" || fail "no installer $ZAICODE_GUI_INSTALLER"
  scp -q "${K[@]}" "$ZAICODE_GUI_INSTALLER" "$H:C:/saipen-test/zaicode/installer-${ZC:0:9}.exe" 2>&1 | quiet
  scp -q "${K[@]}" "$S/zaicode/zinstall.ps1" "$H:$RBF/" 2>&1 | quiet
  GI="C:\\saipen-test\\zaicode\\inst-${ZC:0:9}"
  # set before the install: a failed check must not leave the app installed
  trap 'kill $RELAY $TUN 2> /dev/null; rps zinstall.ps1 -Dir "$GI" -Uninstall > "$OUT/uninstall.json"' EXIT
  rps zinstall.ps1 -Dir "$GI" -Installer "C:\\saipen-test\\zaicode\\installer-${ZC:0:9}.exe" | tr -d '\r' | grep '^{' | tail -1 > "$OUT/install.json"
  echo "installed: $(cat "$OUT/install.json") (installer sha256 here $ISHA)"
  python -c "import json,sys; j=json.load(open(sys.argv[1])); sys.exit(not (j.get('exit')==0 and j.get('installer_sha256')==sys.argv[2] and j.get('exe_sha256')))" "$OUT/install.json" "$ISHA" \
    || fail "the installer did not install this package"
  GR="$GI"
fi

PW="${ZAICODE_PLAYWRIGHT:-$(ls -d "$GUI"/../../../../node_modules/playwright-core "$GUI"/../../../../node_modules/.pnpm/playwright-core@*/node_modules/playwright-core 2>/dev/null | head -1)}"
[ -n "$PW" ] || fail "no playwright-core next to $GUI"
ssh "${K[@]}" "$H" "powershell -NoProfile -Command \"New-Item -ItemType Directory -Force $RB\\node_modules | Out-Null\"" 2>&1 | quiet
scp -q -r "${K[@]}" "$PW" "$H:$RBF/node_modules/" 2>&1 | quiet
scp -q "${K[@]}" "$S"/zaicode/*.ps1 "$S"/zaicode/*.py "$S"/zaicode/*.cjs "$H:$RBF/" 2>&1 | quiet

rps zsetup.ps1 -Label "$T" -Hooks project -Tasks 5 -Exe "$ZEXE" | tail -1
P="$ROOT\\proj-$T"; GO="$ROOT\\$T-gui"
echo "G: $(rps zgui.ps1 -Exe "$GR\\ZAICODE.exe" -Proj "$P" -Out "$GO" -Cli "$CLI" -Saipen "$ZEXE" -Sessions cc,cc -Minutes 40 -Label "$T" | tr -d "\r" | grep -v "^$")"
scp -q -r "${K[@]}" "$H:C:/saipen-test/zlive/$T-gui/." "$OUT/" 2>&1 | quiet
rps zstate.ps1 -Proj "$P" -Exe "$ZEXE" > "$OUT/state-G.txt"

python "$S/zaicode/zverify.py" "$OUT" "$T" --gui --saipen-sha256 "$ZSHA" --gui-sha256 "$GSHA" --gui-asar-sha256 "$ASHA"
rc=$?; echo "verify exit $rc"; exit $rc
