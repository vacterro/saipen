# AUDAPACK - SAIHANDOFF - PACK WITHOUT THE 8.x PROTOCOL CLI

STATUS 2026-12-15: DO 1 DONE on AUDAPACK branch `rebirth/pack-without-8x`
(f174eeb): absent/ungeneratable manifest => archive + WARN + `PackResult.warnings`,
snapshot non-authoritative; malformed/unknown contract still refuses. DO 2 needs
no code: `.saipen0/` is plain files, packed by the normal inventory, machine-local
files excluded by `.saipen0/.gitignore` (verified on a real pack, 2026-12-15).
The 30 `target/tmp/cli/**/.saipen/*` files in the 17:08 audit zip did not
reproduce with the library pack path (plain repo, linked worktree, nested repo
in an ignored dir): root cause UNVERIFIED; the 0.x tests no longer write
fixtures under `target/`.

XXII 2026-12-15 (owner transfer): `main` is 0.0.1 now, so the 8.x CLI is no longer a given. Merging f174eeb is this maintainer's: after the session editing `packing.py` (again at 19:41) and `saipen_evidence.py` commits, keep every unrelated change and accept on a real standalone archive of a project with `.saipen/` and no 8.x CLI.

EXECUTOR: AUDAPACK maintainer. Repository: `V:\___VAC\__K\__CODE\_PY\_AUDAPACK`.

FACT
- `audapack/packing.py:2317-2350`: every pack calls `saipen_manifest_gate.prepare(source)`;
  for a project with `.saipen/`, any gate result other than ok / NOT_SAIPEN returns a
  refusal ending "No archive was produced", including
  `AUDIT_MANIFEST_GENERATION_FAILED` when `saipen audit manifest --write` cannot run.
- `audapack/saipen_manifest_gate.py` launches the 8.x CLI (`saipen.cmd` / `bin/saipen`).
- `audapack/fidelity.py:1601-1629,1810,1920` filters export by the 8.x evidence contract.

PROBLEM
Packing a project is native AUDAPACK work, yet it is impossible for any `.saipen/`
project when the 8.x CLI is missing or broken. Retiring 8.x would silently disable packing
for ~60 repositories.

DO
1. Gate outcome "protocol CLI unavailable / generation failed" becomes a degraded pack:
   the archive is produced, the snapshot says `authoritative_state: false` with the exact
   reason, and the UI/CLI shows it as a warning. Keep the fail-closed refusal only for a
   present-but-malformed contract the user can repair (`MANIFEST_MALFORMED`).
2. Recognise `.saipen0/` (SAIPEN 0.0.1): if `saipen json` is available, embed its snapshot
   (`schema: saipen.v1`) as the project-memory record; include `.saipen0/` files except
   `.stop-guard`, `checks.log`, `last-check.log`, `import/`. Without the binary, pack the files as-is.
3. Keep read compatibility for 8.x archives; do not require 8.x evidence to create one.

ACCEPT
- `.saipen/` project + no `saipen` on PATH: archive created, snapshot non-authoritative
  with reason, exit 0 with warning (test with PATH stripped).
- `.saipen0/` project: archive contains the `saipen.v1` snapshot.
- Existing tests for malformed manifests still refuse.
