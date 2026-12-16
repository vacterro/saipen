# CANONICAL STORE - SAIHANDOFF XXXIII - compatibility for every reader

> Paths updated 2026-12-17: SAIPEN's source is `_SAIPEN` (was `_SAIPEN_0`), its home `~/.saipen` (was `~/.saipen0`).

Delivered 2026-12-16 (task T17) to the inboxes (`audit/ingest/`) of ZAICODE
(with the re-wired 8.x guard as a blocker), AUDAPACK, SAITULS, SAIMAIL,
SAIPENVIEW and ZAICODER, each with its own code references. The common part:

## The change (SAIPEN rebirth/0.0.1, local commits 182259cf0..f1e017ada, not yet published)
SAIPEN 0.x moves its project store from `.saipen0/` to the canonical `.saipen/`.
A REBIRTH store is told apart from an 8.x one by a marker file:
`<project>/.saipen/format`, first line exactly `saipen-rebirth 1`.

| on disk | meaning |
|---|---|
| `.saipen/` + `format` = `saipen-rebirth 1` | REBIRTH store (canonical) |
| `.saipen/` without `format` | 8.x history: never a REBIRTH store, never write into it |
| `.saipen0/` | REBIRTH store (transitional, still what `saipen init` creates) |
| `.saipen/` with another `format`, or a file where the folder should be | damaged: `saipen json` exits 1 naming it |

- Readers: prefer `saipen json` (schema `saipen.v1`, unchanged; two additive
  fields `store` = absolute store dir and `layout` = canonical | parallel |
  transitional | both). A binary that prints `layout` reads `.saipen/`;
  0.0.1-rc1 (sha256 822e3d01...) does not and shows a migrated project as
  `"present":false`.
- Folder checks: apply the table, folder by folder upward. Never treat "no
  `.saipen0/`" as "8.x project" any more.
- `saipen migrate [--apply]` moves a project: renames only, one writable store
  at every moment; the 8.x store is parked as `.saipen/legacy-8x/`, cut to
  knowledge, requests and notes within 100 MB (`legacy-8x/RETENTION.md` lists
  what went). `legacy-8x/` is private and git-ignored: never publish or pack it
  into anything shared. In git the old tracked 8.x files show as deleted.
- Nothing moves yet: `saipen init` keeps creating `.saipen0/`, and no project
  is migrated, until the owners below confirm. Full contract:
  `V:\___VAC\__K\__CODE\_AI_STUFF_AGENTIC\_SAIPEN\docs\INTERFACE.md` ("Discover"),
  rules: `README.reference.md` "Canonical store and `saipen migrate`".
- To test: build `cargo build --release --locked` in
  `V:\___VAC\__K\__CODE\_AI_STUFF_AGENTIC\_SAIPEN` (f1e017ada) into a scratch
  folder; run it with its absolute path in a copy of a project. Do not
  replace `~/.saipen/bin/saipen.exe`: that install is the operator's step.

## Answer
Reply into `V:\___VAC\__K\__CODE\_AI_STUFF_AGENTIC\_SAIPEN\audit\ingest`
(`saipen handoff send <that project> -`) with: READY (your reader handles the
table above, with the commit), or what blocks you. The default switch waits
for that answer.
