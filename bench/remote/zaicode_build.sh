#!/bin/bash
# Builds a ZAICODE commit on the test machine for scenario Z: `git archive` of
# exactly that commit (so files its author never committed are missing, as
# they would be for anyone else), sent over ssh, built there by
# zaicode/zbuild.ps1 into C:\saipen-test\zaicode\zcode-<sha>. Prints the two
# overrides scenario_z.sh needs for it.
# usage: zaicode_build.sh <commit>
# env: ZAICODE_REPO (the zcode repository), SAIPEN_TEST_HOST, SAIPEN_TEST_SSH_KEY (optional)
# Exit 0 only when the CLI bundle was built.
set -u
S="$(cd "$(dirname "$0")" && pwd)"
R="${ZAICODE_REPO:?path to the zcode repository}"
H="${SAIPEN_TEST_HOST:?}"; K=(-o BatchMode=yes); [ -n "${SAIPEN_TEST_SSH_KEY:-}" ] && K+=(-i "$SAIPEN_TEST_SSH_KEY")
SHA="$(git -C "$R" rev-parse --short=9 "${1:?commit}^{commit}")" || exit 2
OUT="$S/zaicode-build-$SHA"; mkdir -p "$OUT"
quiet() { grep -v -i "post-quantum\|store now\|upgraded"; }
git -C "$R" archive --format=zip -o "$OUT/zcode-$SHA.zip" "$SHA" || exit 2
scp -q "${K[@]}" "$OUT/zcode-$SHA.zip" "$H:C:/saipen-test/zaicode/" 2>&1 | quiet
scp -q "${K[@]}" "$S/zaicode/zbuild.ps1" "$H:C:/saipen-test/zaicode/bench/" 2>&1 | quiet
ssh "${K[@]}" "$H" "powershell -NoProfile -ExecutionPolicy Bypass -File C:\\saipen-test\\zaicode\\bench\\zbuild.ps1 -Commit $SHA" 2>&1 | quiet | tee "$OUT/build.txt"
rm -f "$OUT/zcode-$SHA.zip"
grep -q '^bundle: C:' "$OUT/build.txt" || { echo "no bundle for $SHA"; exit 1; }
echo "scenario Z on it: ZAICODE_TREE='C:\\saipen-test\\zaicode\\zcode-$SHA' ZAICODE_CJS='C:\\saipen-test\\zaicode\\zcode-$SHA\\apps\\zcode-cli\\packages\\cli\\dist\\zcode.cjs' bash $S/scenario_z.sh <label>"
