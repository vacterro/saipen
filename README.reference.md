<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/saipen-wordmark-dark.png">
  <img src="assets/saipen-wordmark-light.png" alt="SAIPEN" width="480">
</picture>

### Project memory and goal continuity for AI coding agents

[![version](https://img.shields.io/badge/version-0.0.1-D4B86A?style=flat-square)](Cargo.toml)
[![rust](https://img.shields.io/badge/Rust-std--only-D4B86A?style=flat-square&logo=rust&logoColor=white)](Cargo.toml)
[![dependencies](https://img.shields.io/badge/dependencies-0-D4B86A?style=flat-square)](Cargo.lock)
[![license](https://img.shields.io/badge/license-MIT-D4B86A?style=flat-square)](LICENSE)

[Use](#use) · [Hosts](#hosts) · [Tasks](#tasks) · [Handoffs](#handoffs) · [Interface](docs/INTERFACE.md) · [Benchmark](docs/BENCHMARK.md) · [Coming from 8.x](#coming-from-8x) · [Turning it off](#turning-it-off)

</div>

---

A coding agent has three weak spots, and SAIPEN covers exactly those three and
nothing else:

| the agent... | SAIPEN keeps |
|---|---|
| forgets everything when its session ends | **memory**: project knowledge between sessions and between different agents |
| loses its place when the context is compacted or the process dies | **goal and checkpoint**: the objective and the resume point, on disk |
| sometimes calls work done that was never checked | **evidence**: a goal closes only on checks that passed on the current tree |

How to think, plan and work is left to the model.

> [!NOTE]
> Version 0.0.1 is a new generation, not a downgrade. SAIPEN 8.x (a large
> procedural protocol: phases, receipts, crews, ten thousand tests) is archived
> on the `archive/saipen-8.1.3-public` branch and the
> `archive/saipen-8.1.3-public-final` tag. Nothing here depends on it.

## What it keeps

| | where | how it is used |
|---|---|---|
| goal | `.saipen0/goal.md` | the user's objective byte for byte (a pasted handoff with its own headings included), constraints, acceptance criteria |
| checkpoint | `.saipen0/state.md` | next step, recent done items, notes; bound to the goal it belongs to |
| memory | `.saipen0/memory/*.md` | one fact per file: `fact`, `hypothesis` or `stale`; the session sees titles only and recalls bodies on demand |
| tasks | `.saipen0/tasks/T<n>.md` | optional work list for work in parts: title, status (todo, active, blocked, done), priority, the tasks it waits for, progress, evidence; the brief and `cc` show the unfinished ones in working order |
| evidence | `.saipen0/checks.log` | your project's own test commands, exit codes, and a fingerprint of the tree they ran on |
| voice | `.saipen0/style.md` or `~/.saipen0/style.md` | optional personality; `reply_language` and `max_lines` in its frontmatter; never touches code, commands, JSON or evidence |

All of it is plain markdown a human can read and fix by hand. Every
read-modify-write takes an OS file lock on `.saipen0/.lock` (released by the
OS if the process dies), so parallel agents and hooks never lose each other's
updates.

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

`goal done` closes only when the latest run of every command in
`.saipen0/checks` passed on the tree as it is now. With no checks configured,
the latest run of each ad-hoc `saipen check -- <cmd>` on the current tree must
pass (an earlier pass never hides a later failure), or, when nothing was ever
run, an explicit `--evidence "..."` statement. A check during which the tree
changed, or a tree that cannot be fingerprinted (an unreadable file, a failing
git), is never evidence. `--override "why"` closes anyway; the goal then says
`closed_by: override` and `history.md` records `DONE-OVERRIDE`.

What the tree fingerprint sees: in a git work tree, everything git does not
ignore (tracked changes, untracked files, nested repositories and initialized
submodules up to four levels deep) plus the contents of tracked files flagged
`assume-unchanged` or `skip-worktree`, which `git diff` would hide. It does not
see ignored files, `.saipen0/` itself, the handoff inbox (`audit/ingest/`,
`audit/archive/`: bookkeeping, not code), uninitialized submodules, or changes
git is configured to misreport (a faulty fsmonitor, a clean filter that drops
content). Outside git it reads every file except well-known build and cache
directories. A check proves what its command tested on that tree, nothing
more.

Long objectives: `saipen goal set - < handoff.md` reads the objective from
stdin; the brief shows the first 6000 characters and points at the rest.

## Hosts

Claude Code: `saipen init --claude` writes `.claude/settings.local.json` with
three hooks, all silent in projects without `.saipen0/`:

- SessionStart: injects the brief (about 1-2 KB) at startup, resume, clear and
  after compaction.
- Stop: while the goal is open and autonomous, asks the model to keep going
  as long as the work moves: a tree, memory or goal state not seen before
  continues without any fixed limit; a state seen before (a loop), nothing
  changed, or more than two nudges in a row where only the checkpoint wording
  changed lets the model stop. Timestamps never count as progress. This runs
  inside the host session only: when the session ends nothing continues, and
  the next session resumes from the checkpoint (`cc`).
- Every instruction these hooks and the brief give names the goal id
  (`saipen checkpoint --goal <id>`, `saipen goal done --goal <id>`, ...). If
  another session replaces the goal, a session still acting on the old one
  is refused (exit 3, nothing written) instead of filing its checkpoint or
  completion under the new goal; the Stop text names the open goal so a
  model can see it is not its own.
- The Stop hook only carries on sessions that know the open goal: sessions
  that were shown it at SessionStart, or set or resumed it (`cc`, or
  `goal set|resume` run from that session's shell). If another session
  replaced the goal, the old session is let go with a note to the user. It
  is never handed the new goal's id. A goal set from a plain terminal, which
  no session has met yet, is carried by whichever session stops, as before.
- UserPromptSubmit: the chat shortcut `cc` (or `сс`). In an empty session,
  after `/clear`, a restart or another model, `cc` alone is enough: the
  brief brings the goal, checkpoint, memory titles, checks and waiting
  handoffs, and `cc` tells the model to reconcile them with the working tree
  before going on. `cc` resumes the goal and carries it to the end, until it
  is done and clean; with no open goal it points at the waiting handoffs,
  and with none it says so instead of inventing work; `cc <text>` records
  `<text>` verbatim as the goal and carries it to the end. `cc all`,
  `goal cc`, `/goal cc`, `goal cc all` and the host's `Goal set: cc` are the
  same `cc`. Every other message passes through untouched and is kept,
  verbatim, in the operator's journal: `~/.saipen0/said/<hash>.jsonl`, outside
  the project, so no commit, copy or archive of the project carries it.
  Nothing in it becomes a goal by itself and nothing is injected per prompt:
  only a bare `cc` shows it (at most 32 KB; older ones are counted). With a
  goal open, `cc` shows the messages from just before the goal was set and
  since, so a constraint added in an ordinary message is not lost when the
  session dies; with no goal open, the messages since the last goal ended, so
  an ordinary task given in a session that died at once is recovered. The
  model decides what is a task, a constraint or a question. Messages leave
  the journal when their goal is closed or replaced, never before; only past
  2 MB do the oldest go, and `cc` then says how many. A message counts as
  saved once it is on disk under the journal's own lock (never the store's,
  so it waits for no other SAIPEN work); one that cannot be saved is reported
  to the operator and the model at once. The journal belongs to this OS
  account, SAIPEN home and project path: a new host session, host account
  (e.g. another `CLAUDE_CONFIG_DIR`) or model finds it, but another OS
  account, a changed `SAIPEN0_HOME` or a moved project starts a new one, so a
  message not yet recorded as the goal is not shown there (the old journal
  stays in place). Known key formats are masked before writing; that is a
  net for accidents, not secret protection: the journal holds what the
  operator typed.

> [!TIP]
> The hooks name the binary that wrote them, so run `init --claude` from a
> stable copy (e.g. `~/.saipen0/bin/saipen.exe`), not from `target/`: a rebuild
> replaces that file, and on Windows a running hook blocks the rebuild.

Any other host (Codex, opencode, Gemini, scripts): run `saipen` at session
start and put its output in front of the model, for example from `AGENTS.md`:
"At session start run `saipen` and follow it." Programs integrate through
`saipen json` (schema `saipen.v1`, see [docs/INTERFACE.md](docs/INTERFACE.md)).

## Tasks

When work comes in parts that outlive a session, register them:
`saipen task add "Parser" --after T1 --priority 1 [--do "..."] [--accept "..."]`.
`saipen task start|note|block|done <id>` keep each current (`done` wants
`--evidence` and records whether the project's checks pass on the tree);
`saipen task` lists the unfinished ones in working order: an interrupted
(active) one first, then ready ones by priority, then those waiting on
others, then blocked ones. A task cannot start before the tasks it waits for
are done, ids are never reused, a done task is not closed twice, a second
agent cannot start a task another session has active (it picks other work;
`saipen task start <id> --take-over` adopts one whose session stopped), and
a session that only saw a task earlier cannot close or overwrite it once
another session has taken it on. Bare `cc` brings the list back with or without a goal; the
goal stays the one objective the Stop hook carries, so for a long unattended
run make a goal of the tasks. Small work needs no tasks.

## Handoffs

Work for a project arrives as Markdown files in its `audit/ingest/`, from the
operator, a script or another project's agent (`saipen handoff send <dir>
<text|->`). The brief and `cc` list them by name; an agent claims one
(`saipen handoff take <name>`, or `--as-goal` to make it the goal), and when
it is handled, `saipen handoff done <name> --result "..."` moves the original,
with the result appended, to `audit/archive/`. Incoming work is not memory,
and a new file never replaces the open goal on its own. Every handoff command
is safe to run again after a crash. The convention is plain files and works
without SAIPEN: [docs/HANDOFF.md](docs/HANDOFF.md).

## Coming from 8.x

The last 8.x `main` is the branch `archive/pre-rebirth-main-2026-12-15`. This
`main` has its own history, so a clone of the old one cannot fast-forward to
it and nothing switches silently. To stay on 8.x:
`git fetch origin && git switch -c saipen-8x origin/archive/pre-rebirth-main-2026-12-15`.
The final 8.1.3 source is `archive/saipen-8.1.3-public`.

`saipen import-legacy` copies the old `.saipen/KNOWLEDGE`, user notes and open
board items into `.saipen0/import/legacy/` as candidates, read-only. The model
promotes what is still true with `saipen remember`; receipts, logs and
protocol bookkeeping stay in the archive. Active user requests
(`intake/active`) come along verbatim, so unfinished goals are not lost. Each
run replaces the previous candidates (kept once as `legacy.prev`) and lists
every skipped file with the reason. Both generations can live in one project:
8.x uses `.saipen/`, `SAIPEN_HOME` and `tools/saipen.py`; 0.0.1 uses
`.saipen0/`, `SAIPEN0_HOME` (default `~/.saipen0`) and its own binary. Call
the generation you want by its executable path; the brief names the exact
binary when the `saipen` on PATH is the old one.

## Turning it off

Rename `.saipen0/` to `.saipen0-off/`. SAIPEN 0.x and its hooks go silent
there, the 8.x guard stops standing down, and every goal, checkpoint, memory
entry and history line stays on disk; rename it back to return. Remove the
three `saipen ... hook claude` entries from `.claude/settings.local.json` only
if you want them gone for good; leave the rest of that file alone.

> [!WARNING]
> Never delete `.saipen0/` to roll back: it is the project's memory.

## What was deliberately left out

Mandatory phases, crews and sub-agents, receipts and refusal-code registries,
a universal verification gate, background services, databases. Each one can
come back only with a demonstrated failure that something simpler cannot fix.

## Develop

```
cargo test        # unit + end-to-end tests, a few seconds
```

What it costs (startup, hooks, brief size, concurrency) and what it buys
(recovery after an interruption, measured against no notes and plain notes):
[docs/BENCHMARK.md](docs/BENCHMARK.md); harness in `bench/`.

---

<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/saipen-emblem-dark.png">
  <img src="assets/saipen-emblem-light.png" alt="SAIPEN emblem" width="150">
</picture>

<sub><i>The model does the thinking. SAIPEN remembers.</i></sub><br>
<sub>MIT licensed</sub>

</div>
