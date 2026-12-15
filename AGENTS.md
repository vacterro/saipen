<!-- SAIPEN:HYGIENE:BEGIN -->
## Project hygiene (managed by SAIPEN)

Keep the project root clean. Existing project-native source, test, input and output
directories are authoritative; do not create duplicate aliases or empty placeholders.
Put temporary smoke tests, probes, logs, reports, caches, build intermediates and
isolated sandboxes in the registered workspace root (`_work/` by default), one
`_work/<class>/run-<id>/` per run with its `RUN.json` owner marker. Permanent tests
stay in the maintained test tree. Final deliverables go to the authoritative output
root. Never use `.saipen`, parent directories or unrelated drives for unregistered scratch.
Promote indispensable evidence before cleanup. Delete only settled, owned, unpinned
disposable work at a safe boundary. Preserve active runs, failures, quarantine, unknown
files, user inputs and sole copies. `saipen hygiene status|audit` is read-only; cleanup
runs automatically for proven-owned disposable work. Do not report completion while
new agent-created root pollution remains unresolved.
<!-- SAIPEN:HYGIENE:END -->
