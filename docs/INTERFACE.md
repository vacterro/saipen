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
  "goal": {
    "status": "open | blocked | done",
    "auto": true,
    "created": "2026-12-15T16:00:00Z",
    "objective": "verbatim objective text",
    "blocked": "reason or null",
    "evidence": "closing evidence or null"
  },
  "checkpoint": {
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
  "checks_configured": ["cargo test"],
  "checks_recent": [
    {"ts": "...", "cmd": "cargo test", "exit": 0, "ms": 5230, "fingerprint": "9f2c..."}
  ]
}
```

Without a store: `{"schema":"saipen.v1","version":"0.0.1","present":false}`.
`goal` is `null` when none was ever set. Unknown fields may be added within
`saipen.v1`; a field is never removed or changes meaning without a new schema.

`saipen recall <words> --json` returns
`{"schema":"saipen.v1","query":"...","results":[{...entry, "score":N, "body":"..."}]}`.

## Writes

Use the CLI; it writes atomically. Exit codes: `0` ok, `1` error, `2` usage,
`3` refused (for example `goal done` without evidence).

```
saipen goal set "<objective>" [--accept A]... [--constraint C]... [--manual]
saipen checkpoint [--next N] [--done D]... [--note N]...
saipen remember "<title>" --body "<text>" [--kind K] [--tags a,b] [--hypothesis]
saipen check [-- <command>]
saipen goal done [--evidence E] | block "<why>" | pause | resume
```

## Files (`.saipen0/`)

Plain UTF-8 markdown, LF, readable and editable by hand. Readers should
prefer `saipen json`; the file layout may change between schemas.

| path | content |
|------|---------|
| `goal.md` | frontmatter `status`, `auto`, `created`, `updated`; sections Objective, Constraints, Acceptance |
| `state.md` | frontmatter `updated`, `head`; sections Next, Done, Notes (bounded) |
| `memory/<id>.md` | frontmatter `title`, `kind`, `status`, `tags`, `created`, `updated`; body |
| `checks` | one verification command per line |
| `checks.log` | TSV: ts, fingerprint, exit, ms, command |
| `history.md` | closed and replaced goals with their evidence |
| `style.md` | optional project voice (else `~/.saipen0/style.md`) |

Machine-local, git-ignored: `.stop-guard`, `checks.log`, `last-check.log`, `import/`. Check evidence is bound to a tree fingerprint, so a fresh clone re-earns it.
