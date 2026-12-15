# SAIMAIL - SAIHANDOFF - OPTIONAL SAIPEN 0.0.1 CONTEXT

XXII 2026-12-15 (owner transfer): connect `saipen0_context.py` to the optional brief (DO 2 remainder). Native mail operations never import it and keep working without any SAIPEN.

EXECUTOR: SAIMAIL maintainer. Repository: `V:\___VAC\__K\__CODE\_AI_STUFF_AGENTIC\__SAIMAIL__`.

FACT
- `saimail/saipen_bridge.py` reads caller-supplied 8.x `STATE.md`, `IDENTITY.md`, `LOG.md`
  (seat binding, LOG-event citations by line hash, telegrams, `work_brief`).
- Imported lazily: `saimail_local.py:106-109` `_saipen_engine()`; native mail commands do
  not import it. `saimail/workspace.py:1605-1609` renders the 8.x seat line when present.

STATUS 2026-12-15 evening: DO 2 source DONE as `saimail/saipen0_context.py` (+5 tests).
Remaining: show `brief_line(project_context(root))` in the work brief for a `.saipen0/`
project.

PROBLEM
0.0.1 has no seat, no LOG and no event ids. The bridge's concepts exist only in 8.x.

DO
1. Keep the 8.x bridge as an isolated adapter, untouched, for projects still on 8.x.
2. Add an optional 0.0.1 source: run `saipen json` in the project; use `goal.objective`,
   `goal.status`, `checkpoint.next` for `work_brief`, and cite memory entries by `id`
   instead of LOG events. Binary missing or `present:false`: omit the section, say
   "SAIPEN context unavailable", never fail the mail operation.
3. Do not add SAIPEN to any path native mail needs.

ACCEPT
- All mail commands pass with `saipen` absent from PATH.
- A `.saipen0/` project shows goal + next in the brief; an 8.x project shows the old seat line.
