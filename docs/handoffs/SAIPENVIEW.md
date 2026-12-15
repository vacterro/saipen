# SAIPENVIEW - SAIHANDOFF - READ MODEL ON saipen.v1

XXII 2026-12-15 (owner transfer): the pin is on `main` (owner push) and its validator step is green; the 6 failing tests predate it. Next: the `saipen.v1` read model (DO 2). Legacy 8.x viewing stays optional, never required for a new project.

EXECUTOR: SAIPENVIEW maintainer. Repository: `V:\___VAC\__K\__CODE\_PY\_SAIPENVIEW`.

FACT
- `saipenview/parser.py`, `api.py`, `scanner.py`, `watcher.py` parse 8.x `.saipen/` files.
- `saipenview/saio.py:5,130-178` resolves an 8.x home and writes through
  `tools/saipen_engine` OperationPlan/APPLY.

STATUS 2026-12-15 evening: CI pin rebased as `rebirth/saipen-8x-pin-on-main` f0f3903; push
needs a GitHub token with `workflow` scope. Read model not started.

PROBLEM
The viewer reproduces the 8.x protocol to display it. 0.0.1 exposes everything a viewer
needs in `saipen json`.

DO
1. New read model: per project, `saipen json` -> goal, checkpoint, memory index (titles,
   kinds, statuses), recent checks. Watch `.saipen0/` for changes and re-read.
2. Writes only through the CLI (`saipen goal ...`, `checkpoint`, `remember`); no direct
   file writes, no engine import.
3. Keep the 8.x view as a legacy tab while 8.x projects exist; do not port its
   write pipeline.
4. UI per SAIPEN UI.md (Win95 dark golden, Verdana, no AA).

ACCEPT
- Shows a `.saipen0/` project with no 8.x install present.
- `saipen` missing: viewer starts, shows "SAIPEN 0.0.1 not found" per project.
