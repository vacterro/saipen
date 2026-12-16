#!/bin/bash
# Builds a ZAICODE commit on the test machine for scenario Z: `git archive` of
# exactly that commit (so files its author never committed are missing, as
# they would be for anyone else), sent over ssh, built there by
# zaicode/zbuild.ps1 into C:\saipen-test\zaicode\zcode-<sha9>, which records
# the result in zcode-<sha9>.build.json. Every step's failure stops it with a
# nonzero exit: archive, transfer, the archive's sha256 on arrival,
# extraction, install, build, typecheck, a bundle this build did not write.
# Prints the ZAICODE_COMMIT that points scenario_z.sh at the build.
# usage: zaicode_build.sh <commit>
# env: ZAICODE_REPO (the zcode repository), SAIPEN_TEST_HOST, SAIPEN_TEST_SSH_KEY (optional)
# Exit 0 only when zbuild.ps1 exited 0 and reported `result: ok`.
set -u
S="$(cd "$(dirname "$0")" && pwd)"
R="${ZAICODE_REPO:?path to the zcode repository}"
H="${SAIPEN_TEST_HOST:?}"; K=(-o BatchMode=yes); [ -n "${SAIPEN_TEST_SSH_KEY:-}" ] && K+=(-i "$SAIPEN_TEST_SSH_KEY")
FULL="$(git -C "$R" rev-parse --verify "${1:?commit}^{commit}")" || exit 2
SHA="${FULL:0:9}"
OUT="$S/zaicode-build-$SHA"; rm -rf "$OUT"; mkdir -p "$OUT"
quiet() { grep -v -i "post-quantum\|store now\|upgraded"; }
fail() { echo "FAILED: $*" | tee -a "$OUT/build.txt"; exit 1; }
step() { local o rc; o="$("$@" 2>&1)"; rc=$?; [ -n "$o" ] && printf '%s\n' "$o" | quiet; return $rc; }
git -C "$R" archive --format=zip -o "$OUT/zcode-$SHA.zip" "$FULL" || fail "git archive $FULL"
ZSUM="$(sha256sum "$OUT/zcode-$SHA.zip" | cut -c1-64)"
echo "commit $FULL, archive sha256 $ZSUM" > "$OUT/build.txt"
step scp -q "${K[@]}" "$OUT/zcode-$SHA.zip" "$H:C:/saipen-test/zaicode/" || fail "sending the archive"
step scp -q "${K[@]}" "$S/zaicode/zbuild.ps1" "$H:C:/saipen-test/zaicode/bench/" || fail "sending zbuild.ps1"
rm -f "$OUT/zcode-$SHA.zip"
ssh "${K[@]}" "$H" "powershell -NoProfile -ExecutionPolicy Bypass -File C:\\saipen-test\\zaicode\\bench\\zbuild.ps1 -Commit $FULL -ZipSha256 $ZSUM" > "$OUT/build.raw" 2>&1
rc=$?
quiet < "$OUT/build.raw" | tee -a "$OUT/build.txt"
[ $rc -eq 0 ] || fail "remote build exit $rc"
[ "$(tail -n 1 "$OUT/build.txt" | tr -d '\r')" = "result: ok" ] || fail "the build did not report result: ok"
echo "scenario Z on it: ZAICODE_COMMIT=$FULL SAIPEN_ZEXE_SHA256=<sha256 of the SAIPEN binary under test> bash $S/scenario_z.sh <label>"
