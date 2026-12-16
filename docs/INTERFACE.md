# SAIPEN interface, schema `saipen.v1`

This is the whole contract for programs that integrate with SAIPEN (ZAICODE,
SAIPENVIEW, SAIMAIL, AUDAPACK, host adapters). Integration is optional by
design: a program must keep working when `saipen` is not installed, fails, or
the project has no store.

## Discover

```
saipen version            -> "saipen 0.0.1"          (exit 0)
saipen json               -> snapshot, see below     (exit 0, also without a store)
```

The store is the nearest store at or above the working folder, never the
user's SAIPEN home (`$SAIPEN0_HOME`, default `~/.saipen`, or `~/.saipen0` where an older install still has it, where an installer
may put the binary): a project below the home folder with no store of its own
reports `"present":false`. Prefer `saipen json` (its `store` field) to looking
for folders yourself; if you must, apply the same rule, folder by folder
upward:

| layout (`json` field) | on disk | the store |
|---|---|---|
| `canonical` | `.saipen/` whose `format` file's first line is `saipen-rebirth 1` | `.saipen/` |
| `parallel` | as canonical, plus a stray `.saipen0/` | `.saipen/` (the brief warns; `saipen migrate --apply` merges) |
| `transitional` | `.saipen0/`, no `.saipen/` | `.saipen0/` |
| `both` | `.saipen0/` and an 8.x `.saipen/` (no `format` file) | `.saipen0/` |
| `legacy` | an 8.x `.saipen/` only | none here: keep looking upward |
| `plain` | neither | none here: keep looking upward |
| damaged | `.saipen/` with another `format`, or a file where a store folder should be | none: commands and `json` exit `1` naming it, the hooks say it |

A `.saipen/` without the marker is 8.x and is never a REBIRTH store; a marker
naming another format belongs to a saipen this one cannot read. `.saipen0/`
is transitional: `saipen init` creates it until the hosts confirm `.saipen/`,
and `saipen migrate --apply` moves a project to `.saipen/` (see the
[reference](../README.reference.md#canonical-store-and-saipen-migrate)). A
binary that knows the canonical store prints `layout` in `saipen json`; one
that does not (0.0.1-rc1) shows a migrated project as `"present":false`.

Not on PATH, exit code non-zero, or unparsable output: treat SAIPEN as
unavailable and say so. Never report a SAIPEN feature as working when it is not.

Generation check: 8.x prints `saipen_version` 8.x in its own registration and
has `tools/saipen.py`; 0.0.1 is a single native binary whose `version` output
starts with `saipen 0.`. Select the generation explicitly by the executable
path you call; never by comparing version numbers across generations.

## Snapshot (`saipen json`)

```json
{
  "schema": "saipen.v1",
  "version": "0.0.1",
  "present": true,
  "root": "C:\\path\\to\\project",
  "store": "C:\\path\\to\\project\\.saipen",
  "layout": "canonical | parallel | transitional | both",
  "goal": {
    "id": "g20261215T160000Z-3fa2c1",
    "status": "open | blocked | done",
    "auto": true,
    "created": "2026-12-15T16:00:00Z",
    "updated": "2026-12-15T16:00:00Z",
    "objective": "the objective exactly as given (multi-line, any headings)",
    "constraints": ["..."],
    "acceptance": ["..."],
    "blocked": "reason or null",
    "closed": "timestamp or null",
    "closed_by": "checks | statement | override | null",
    "evidence": "closing evidence or null"
  },
  "checkpoint": {
    "goal": "id of the goal this checkpoint belongs to",
    "updated": "2026-12-15T16:30:00Z",
    "head": "abc1234",
    "next": "the resume point",
    "done": ["12-15T16:20 lexer ported"],
    "notes": []
  },
  "memory": [
    {"id": "never-write-with-set-content", "title": "...", "kind": "trap",
     "status": "fact | hypothesis | stale", "tags": ["windows"], "updated": "..."}
  ],
  "tree": {"fingerprint": "9f2c... or null", "error": "why it cannot be computed, or null"},
  "checks_configured": ["cargo test"],
  "checks_recent": [
    {"ts": "...", "cmd": "cargo test", "exit": 0, "ms": 5230, "fingerprint": "9f2c... | moved | unknown",
     "current": true}
  ],
  "evidence": {"proof": ["cargo test PASS"], "problems": []},
  "inbox": {"pending": ["20261215-201500-saihandoff-xxiv"], "taken": []},
  "tasks": [
    {"id": "T2", "title": "Parser", "status": "todo | active | blocked | done", "priority": 1,
     "after": ["T1"], "waiting_on": [], "accept": ["fixtures 1-30 green"], "progress": null,
     "blocked": null, "evidence": null, "session": null, "created": "...", "updated": "...",
     "closed": null, "body": "the task's own words"}
  ],
  "task_order": ["T2", "T4", "T3"],
  "style": {"sources": ["C:\\Users\\me\\.saipen0\\style.md", ".saipen/style.md"],
    "implementation": "default | minimal", "communication": "normal | light | full | ultra",
    "personality": "none | ded", "principles": ["rust-first"], "reply_language": null,
    "max_lines": null, "voice": false, "warnings": []}
}
```

`style` is the merged behavior profile (`null` without any `style.md`): the
user's file first, the project's over it key by key; `voice` says whether free
voice text is present, `warnings` lists keys or values that were ignored.

`tasks` holds every registered task, done ones included; `task_order` lists
the unfinished ones in working order: active (interrupted) first, then todo
tasks whose `after` tasks are all done, by `priority` (1 first, none last),
then tasks still `waiting_on` others, then blocked ones. `after` holds what
the task waits for as written: task ids, or, in a file edited by hand, an
entry that names no task (it is never done, so the task keeps waiting). A
scheduler such as a host's Director reads these and decides; SAIPEN
schedules nothing. `session` is the host session that started an active
task: only that session writes it (see Writes).

`inbox` lists the SAIHANDOFF files in `audit/ingest/` by name only (without
`.md`; `taken` ones are `<name>.taken.md`). The convention and the commands are
in [HANDOFF.md](HANDOFF.md); the content is read from the file when acted on.

The snapshot is taken under the store lock, so it never shows half of a
concurrent write; `checkpoint` is always the checkpoint of the `goal` in the
same snapshot (`checkpoint.goal == goal.id`, or `checkpoint` empty).

Without a store: `{"schema":"saipen.v1","version":"0.0.1","present":false}`.
`goal` is `null` when none was ever set. Unknown fields may be added within
`saipen.v1`; a field is never removed or changes meaning without a new schema.

`saipen recall <words> --json` returns
`{"schema":"saipen.v1","query":"...","results":[{...entry, "score":N, "body":"..."}]}`.

## Writes

Use the CLI; it writes atomically. Exit codes: `0` ok, `1` error, `2` usage,
`3` refused (for example `goal done` without evidence).

```
saipen goal set "<objective>" | - [--accept A]... [--constraint C]... [--manual]   (- = stdin)
saipen checkpoint [--next N] [--done D]... [--note N]...
saipen remember "<title>" --body "<text>" [--kind K] [--tags a,b] [--hypothesis]
saipen check [-- <command>]
saipen goal done [--evidence E] | block "<why>" | pause | resume
saipen task add "<title>" [--do <text|->] [--after T1,T2]... [--priority N] [--accept A]...
saipen task start <id> [--take-over] | note <id> "<progress>" | block <id> "<why>" | done <id> --evidence E
saipen task set <id> [--title T] [--priority N] [--after IDS|-]... [--accept A]... [--reopen]
saipen handoff take <name> [--as-goal [--replace]] | done <name> --result R | release <name>
saipen handoff send <project-dir> <text|-> [--title T]
```

Every write about a goal (`checkpoint`, `goal done|block|pause|resume`)
accepts `--goal <id>`: when that goal is no longer current the write is
refused with exit `3` and nothing is written. A program or agent acting for
a goal it read earlier (from `saipen json` or the brief) must pass its id, so
a replacement goal never inherits its checkpoint or its completion. Every
command text SAIPEN itself generates (brief, `cc`, Stop hook) already does.

Task writes carry their session in the environment instead:
`CLAUDE_CODE_SESSION_ID`, the id the host also sends to the hooks as
`session_id` (Claude Code sets it for every command its agent runs; a host
such as ZAICODE sets it for its agent's shell commands too). An active task
is written only by the session that started it: any other writer, including
one with no session, is refused with exit `3` and must take the task over
(`task start <id> --take-over`) first. Without an id, writers cannot be
told apart (see the [reference](../README.reference.md#tasks)). A task
dependency that is not a task id, a `done` whose task is not active or still
waits for another, and an option that holds one value given twice are
refused (exit `3`, or `2` for the option), never silently dropped. `goal
pause` with no goal open stops the Stop hook from carrying tasks and the
inbox until the next `cc`.

## Files (the store: `.saipen/`, or `.saipen0/` until migrated)

Plain UTF-8 markdown, LF, readable and editable by hand. Readers should
prefer `saipen json`; the file layout may change between schemas.

| path | content |
|------|---------|
| `goal.md` | frontmatter `id`, `status`, `auto`, `created`, `updated`, repeated `constraint:` and `accept:` (line breaks escaped as `\n`, backslash as `\\`), `closed`, `closed_by`, `evidence`; the body is the objective, verbatim |
| `state.md` | frontmatter `goal` (owning goal id), `updated`, `head`; sections Next, Done, Notes (bounded). A state whose `goal` differs from the goal's `id` is ignored |
| `memory/<id>.md` | frontmatter `title`, `kind`, `status`, `tags`, `created`, `updated`; body |
| `tasks/T<n>.md` | one registered task: frontmatter `title`, `status` (todo, active, blocked, done), optional `priority`, `after` (ids), repeated `accept:`, `progress`, `blocked`, `evidence`, `session` (who started it), `created`, `updated`, `closed`; the body is the task's own words. `tasks/.next` keeps ids from being reused |
| `checks` | one verification command per line |
| `checks.log` | TSV: ts, fingerprint (`moved`/`unknown` when the run is not evidence), exit, ms, command |
| `history.md` | closed and replaced goals with their evidence |
| `format` | canonical store only: `saipen-rebirth 1`, the store format |
| `legacy-8x/` | after `saipen migrate`, the parked 8.x store cut to its knowledge, requests and notes; `RETENTION.md` lists what was discarded. Private: git-ignored, never published |
| `style.md` | optional behavior profile; frontmatter keys `implementation`, `communication`, `personality`, `principles`, `reply_language`, `max_lines`, the body is free voice text. Overrides `~/.saipen/style.md` key by key |

Machine-local, git-ignored: `.lock`, `.stop-guard`, `checks.log`, `last-check.log`, `import/`, `legacy-8x/`, and only when no user home is known `said.jsonl`, `said.jsonl.lock`.

The operator's journal is not in the project: `~/.saipen/said/<FNV-1a 64 of
the canonical project root>.jsonl` (`$SAIPEN0_HOME/said/...`; in the store as
`said.jsonl` only when no home is known, and then the store's `.gitignore`
is made to list it first, so git and exports that follow git's ignore rules
leave it out; a plain copy or zip of the folder still takes it along). One JSON object a
line: `{"project"}` first, `{"t","s","text"}` for a prompt other than `cc`
(verbatim, known key formats masked), `{"t","goal","event"}` when a goal is
`set` or `closed`, `{"t","event":"cut","dropped"}` when the 2 MB cap dropped
messages. Only a bare `cc` reads it back. A write drops the stretches no
`cc` can show any more (those of closed or replaced goals). Every append and
trim holds an exclusive OS lock on `<journal>.lock`, not the store lock, and
a message is synced to disk before the hook stays silent; a failed write is
reported. The key is the OS account's home and the canonical path: another
account, home or path does not see it (by design for accounts; a moved
project does not take its unrecorded messages along).
Writers take an exclusive OS lock on `.lock` for each read-modify-write; a program
that edits files directly should do the same or use the CLI. Check evidence is bound to a tree fingerprint, so a fresh clone re-earns it.
The fingerprint covers what git does not ignore, nested repositories and
initialized submodules (four levels), and the contents of tracked files
flagged `assume-unchanged`/`skip-worktree`; it does not cover ignored files,
the store (`.saipen/`, `.saipen0/`), the handoff inbox (`audit/ingest/`, `audit/archive/`),
uninitialized submodules, or what git is configured to misreport.

Disable a project without losing anything: rename `.saipen/` to
`.saipen-off/` (a store from an older binary: `.saipen0/` to `.saipen0-off/`;
rename back to re-enable). Never delete it.
