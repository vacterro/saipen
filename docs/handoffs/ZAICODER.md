# ZAICODER - SAIHANDOFF - DIRECTOR READS saipen.v1

XXII 2026-12-15 (owner transfer): finalize `zaicoder_saipen::v1` and its tests and commit them with this tree. The Director stays in ZAICODER; SAIPEN only reports `saipen json`.

EXECUTOR: ZAICODER maintainer. Repository: `V:\___VAC\__K\__CODE\_AI_STUFF_AGENTIC\_ZAICODER`.

FACT
- `crates/zaicoder-app/src/main.rs:317-340` subcommands `continue-decide ... [--saipen]`,
  `continue-plan --project 'KEY|NAME|DISABLED|SAIPEN|STATE|MAIN'`,
  `saipen-project --state FILE --board FILE --log FILE`; parsing at `:708-761`.

STATUS 2026-12-15 evening: DO 1 DONE in the working tree: `zaicoder_saipen::v1` and the
`saipen-v1` subcommand, unit tests for open/blocked/paused/done/absent. Not yet used by
`continue-plan`; the 8.x adapter is untouched.

PROBLEM
Autonomous continuation decides from 8.x STATE/BOARD/LOG files. 0.0.1 keeps the same
decision inputs in one versioned document.

DO
1. Add a source that runs `saipen json` (or reads it from a given file) and maps:
   `goal.status == "open" && goal.auto` -> continuable; `goal.status == "blocked"` -> waiting
   with `goal.blocked` as reason; `checkpoint.next` -> next action text.
2. Keep the 8.x parser as a separate adapter until no 8.x project is managed.
3. No SAIPEN: projects are plain projects; continuation falls back to session state.

ACCEPT
- Unit tests with fixture `saipen.v1` documents for open/blocked/done/absent.
- Existing 8.x fixtures still decide the same.
