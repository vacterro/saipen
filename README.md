# SAIPEN 0.0.1

A coding agent forgets everything when its session ends, loses its place when
the context is compacted or the process dies, and sometimes calls work done
that was never checked. SAIPEN is a small tool that fixes exactly those three
things and nothing else: it keeps project knowledge between sessions and
between different agents, keeps the goal and the resume point on disk, and
only lets a goal close on evidence. How to think, plan and work is left to the
model.

Version 0.0.1 is a new generation, not a downgrade. SAIPEN 8.x (a large
procedural protocol: phases, receipts, crews, ten thousand tests) is archived
on the `archive/saipen-8.1.3` branch and the `archive/saipen-8.1.3-final`
tag. Nothing here depends on it.

## What it keeps

| | where | how it is used |
|---|---|---|
| goal | `.saipen0/goal.md` | the user's objective, verbatim, with constraints and acceptance criteria |
| checkpoint | `.saipen0/state.md` | next step, recent done items, notes; written atomically |
| memory | `.saipen0/memory/*.md` | one fact per file: `fact`, `hypothesis` or `stale`; the session sees titles only and recalls bodies on demand |
| evidence | `.saipen0/checks.log` | your project's own test commands, exit codes, and a fingerprint of the tree they ran on |
| voice | `~/.saipen0/style.md` | optional personality, kept apart from everything else |

All of it is plain markdown a human can read and fix by hand.

## Use

```
cargo build --release            # one std-only binary, no dependencies
saipen init                      # creates .saipen0/ (never touches a legacy .saipen/)
saipen goal set "Port the parser to Rust" --accept "all fixtures pass"
saipen checkpoint --done "lexer ported" --next "expression parser, fixtures 12-30 red"
saipen remember "Never write repo files with PowerShell Set-Content" --kind trap --body "PS 5.1 writes a BOM ..."
saipen recall powershell encoding
echo cargo test >> .saipen0/checks
saipen check                     # runs the checks, records exit code + tree fingerprint
saipen goal done                 # refused unless every check passed on the current tree
saipen                           # the brief: what a model sees at session start
```

`goal done` closes only when every command in `.saipen0/checks` passed on the
tree as it is now; with no checks configured it wants a passing
`saipen check -- <cmd>` or an explicit `--evidence "..."`. `--override "why"`
closes anyway and writes the override into `history.md` where it is seen.

## Hosts

Claude Code: `saipen init --claude` writes `.claude/settings.local.json` with
three hooks, all silent in projects without `.saipen0/`:

- SessionStart: injects the brief (about 1-2 KB) at startup, resume, clear and
  after compaction.
- Stop: while the goal is open and autonomous, asks the model to keep going,
  but only if something actually changed since the last nudge (tree, goal or
  checkpoint) and at most 40 times per goal, so a stuck model cannot loop.
- UserPromptSubmit: the chat shortcut `cc` (or `сс`). `cc` resumes the goal
  and carries it to the end; `cc <text>` records `<text>` verbatim as the goal
  and carries it to the end. Every other message passes through untouched.

Any other host (Codex, opencode, Gemini, scripts): run `saipen` at session
start and put its output in front of the model, for example from `AGENTS.md`:
"At session start run `saipen` and follow it." Programs integrate through
`saipen json` (schema `saipen.v1`, see [docs/INTERFACE.md](docs/INTERFACE.md)).

## Coming from 8.x

`saipen import-legacy` copies the old `.saipen/KNOWLEDGE`, user notes and open
board items into `.saipen0/import/legacy/` as candidates, read-only. The model
promotes what is still true with `saipen remember`; receipts, logs and
protocol bookkeeping stay in the archive. Both generations can live in one
project: 8.x uses `.saipen/` and `tools/saipen.py`, 0.0.1 uses `.saipen0/` and
its own binary. Call the generation you want by its executable path.

## What was deliberately left out

Mandatory phases, crews and sub-agents, receipts and refusal-code registries,
a universal verification gate, background services, databases. Each one can
come back only with a demonstrated failure that something simpler cannot fix.

## Develop

```
cargo test        # unit + end-to-end tests, a few seconds
```

MIT licensed.
