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

[Install](#install-and-verify) · [Use](#use) · [Hosts](#hosts) · [Operator journal](#operator-journal) · [Behavior](#behavior-profile) · [Tasks](#tasks) · [Handoffs](#handoffs) · [Interface](docs/INTERFACE.md) · [Benchmark](docs/BENCHMARK.md) · [Tested](#tested-configurations-and-limits) · [Coming from 8.x](#coming-from-8x) · [Turning it off](#turning-it-off)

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
| goal | `.saipen/goal.md` | the user's objective byte for byte (a pasted handoff with its own headings included), constraints, acceptance criteria |
| checkpoint | `.saipen/state.md` | next step, recent done items, notes; bound to the goal it belongs to |
| memory | `.saipen/memory/*.md` | one fact per file: `fact`, `hypothesis` or `stale`; the session sees titles only and recalls bodies on demand |
| tasks | `.saipen/tasks/T<n>.md` | optional work list for work in parts: title, status (todo, active, blocked, done), priority, the tasks it waits for, progress, evidence; the brief and `cc` show the unfinished ones in working order |
| evidence | `.saipen/checks.log` | your project's own test commands, exit codes, and a fingerprint of the tree they ran on |
| behavior | `~/.saipen/style.md`, then `.saipen/style.md` | optional [behavior profile](#behavior-profile): implementation, communication level, personality, principles, reply language; never touches the goal, memory, code, commands, JSON or evidence |

All of it is plain markdown a human can read and fix by hand. The paths above
are those of the canonical store `saipen init` creates; a store an older
binary made (`.saipen0/`) holds the same files until `saipen migrate` moves it
(see [Canonical store](#canonical-store-and-saipen-migrate)). Every
read-modify-write takes an OS file lock on `.saipen/.lock` (released by the
OS if the process dies), so parallel agents and hooks never lose each other's
updates.

## Install and verify

From source, with Rust 1.89 or newer and nothing else:

```
git clone https://github.com/vacterro/saipen.git
cd saipen
cargo install --path . --locked  # saipen(.exe) lands in ~/.cargo/bin
```

On Windows, Rust's default (MSVC) toolchain links with the Visual Studio C++
Build Tools. Without them, use the self-contained GNU toolchain:
`rustup toolchain install stable-x86_64-pc-windows-gnu --profile minimal`,
then `cargo +stable-x86_64-pc-windows-gnu install --path . --locked`.

The build is reproducible on Windows: `.cargo/config.toml` stops both linkers
from stamping the link time into the executable, so one commit built with one
toolchain gives the same bytes in any folder (checked with rustc 1.97.1: two
GNU builds in different folders identical, two MSVC builds likewise). To check
a binary someone gave you, build the same commit with the toolchain its
release notes name and compare SHA-256 (`sha256sum`, or
`certutil -hashfile saipen.exe SHA256`). A release archive comes with a
`SHA256SUMS` file: check it before running anything from the archive.

Hooks call the binary by its full path (see the tip under [Hosts](#hosts)),
so give it a stable home such as `~/.saipen/bin/saipen.exe` and run
`saipen init --claude` from there. PATH is optional: neither the hooks nor
the brief depend on it.

## Use

```
cargo build --release            # one std-only binary, no dependencies
saipen init                      # creates .saipen/ (beside an 8.x .saipen/: .saipen0/, see migrate)
saipen goal set "Port the parser to Rust" --accept "all fixtures pass"
saipen checkpoint --done "lexer ported" --next "expression parser, fixtures 12-30 red"
saipen remember "Never write repo files with PowerShell Set-Content" --kind trap --body "PS 5.1 writes a BOM ..."
saipen recall powershell encoding
echo cargo test >> .saipen/checks
saipen check                     # runs the checks, records exit code + tree fingerprint
saipen goal done                 # refused unless every check passed on the current tree
saipen                           # the brief: what a model sees at session start
```

`goal done` closes only when the latest run of every command in
`.saipen/checks` passed on the tree as it is now. With no checks configured,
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
see ignored files, the store itself (`.saipen/`, `.saipen0/`), the handoff inbox (`audit/ingest/`,
`audit/archive/`: bookkeeping, not code), uninitialized submodules, or changes
git is configured to misreport (a faulty fsmonitor, a clean filter that drops
content). Outside git it reads every file except well-known build and cache
directories. A check proves what its command tested on that tree, nothing
more.

Long objectives: `saipen goal set - < handoff.md` reads the objective from
stdin; the brief shows the first 6000 characters and points at the rest.

## Hosts

Claude Code: `saipen init --claude` writes `.claude/settings.local.json` with
three hooks, all silent in projects without a store:

- SessionStart: injects the brief (about 1-2 KB) at startup, resume, clear and
  after compaction.
- Stop: asks the model to keep going while there is work it can do: the
  open autonomous goal, and in a session the operator put on the project
  with `cc` (any form, or `goal set|resume` from that session's shell) the
  registered tasks actionable for it (todo or its own active ones whose
  dependencies are done; not one another session has active, not a blocked
  one) and handoffs waiting in the inbox. `cc` thus works as a standing
  goal: a blocked goal or task never holds up independent work, and with
  nothing left that the session can do it stops instead of inventing work.
  It keeps going as long as the work moves: a tree, memory, goal or task
  state (status, dependencies, evidence) not seen before continues without
  any fixed limit; a state seen before (a loop), nothing changed, or more
  than two nudges in a row where only the checkpoint or task notes changed
  lets the model stop. Timestamps never count as progress. `saipen goal
  pause` (with or without a goal) stops all of it until the next `cc`. This
  runs inside the host session only: when the session ends nothing
  continues, and the next session resumes from the checkpoint (`cc`).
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
  verbatim, in the [operator journal](#operator-journal), which only a bare
  `cc` reads back.

> [!TIP]
> The hooks name the binary that wrote them, so run `init --claude` from a
> stable copy (e.g. `~/.saipen/bin/saipen.exe`), not from `target/`: a rebuild
> replaces that file, and on Windows a running hook blocks the rebuild.

Any other host (Codex, opencode, Gemini, scripts): run `saipen` at session
start and put its output in front of the model, for example from `AGENTS.md`:
"At session start run `saipen` and follow it." Programs integrate through
`saipen json` (schema `saipen.v1`, see [docs/INTERFACE.md](docs/INTERFACE.md)).

## Behavior profile

How the agent works and talks, kept apart from the goal and memory. Without a
`style.md` SAIPEN adds nothing: the host's own professional default applies.
Every key is independent; set only the ones you want:

```markdown
---
implementation: minimal          # default | minimal
communication: full              # normal | light | full | ultra
personality: ded                 # none | ded
principles: rust-first, quality-over-time, evidence-first, yagni-kiss
reply_language: auto             # or a language, e.g. ru
max_lines: 12                    # optional cap on routine chat reports
---
Optional free text: your own voice, in your words.
```

- **implementation: minimal**: read before writing, reuse what the project
  has, the smallest change that solves the whole task (callers, tests and
  configuration included); nothing speculative. Validation, error handling,
  security, accessibility, compatibility and needed tests are never cut.
- **communication**: `light` drops filler and restating; `full` leads with
  the result, no narration of routine steps, no repeated blockers, no recaps,
  routine reports as status, change, verification, what remains; `ultra` also
  compresses wording. Every level expands when complexity, safety, uncertainty
  or the user asks for it, and none shortens code, commands, numbers, errors,
  evidence, acceptance criteria or handoffs. "normal mode" or "stop caveman"
  turns it off for the session.
- **personality: ded**: a direct, witty, skeptical old hand
  ([styles/ded.md](styles/ded.md)); chat only.
- **max_lines**: caps routine chat reports only; code, diagnostics, necessary
  evidence, handoffs and explanations the user asks for are never cut to fit.
- **principles**: Rust first (port a legacy part only with verified parity,
  for example with [rust-anything](https://github.com/erkamyaman/rust-anything)),
  quality over time, evidence first, YAGNI and KISS.

`~/.saipen/style.md` holds the user's defaults; a project's `.saipen0/style.md`
overrides them key by key (its free text replaces the user's). An unknown key or
value is reported in the brief and in `saipen json`, never guessed. The profile is
part of the brief, so it comes back after `/clear`, compaction, a restart, a
model switch and in an empty session; `saipen json` exposes the merged result
as `style` for other hosts. Code, comments, commits and docs stay professional
whatever the voice. A native skill for the same part (a caveman or ponytail
skill) takes precedence while active, so the two are never applied together.
The idea comes from [Ponytail](https://github.com/DietrichGebert/ponytail) (MIT)
and [Caveman](https://github.com/JuliusBrussee/caveman) (Apache-2.0); SAIPEN's
text is its own, nothing is copied or downloaded.

## Operator journal

With the Claude Code hooks installed, every chat message that is not `cc` is
kept verbatim, so an instruction given in passing survives a session that
dies before the model records it. It is local, plain and bounded:

- **Where.** `~/.saipen/said/<hash of the project path>.jsonl` (under
  `SAIPEN0_HOME` when that is set): outside the project, so no commit, copy
  or archive of the project carries it. Only when no SAIPEN home can be found
  does it fall back to the store's `said.jsonl`, and the store's `.gitignore` is
  then made to list it.
- **What.** One JSON line per message: UTC time, the first 8 characters of
  the host session id, the text. A goal being set or closed adds a mark line.
  A message over 64 KB keeps its first 64 KB and a note of how much was cut.
  Text that starts like a known key (`sk-`, `ghp_`, `github_pat_`, `glpat-`,
  `AKIA`, `AIza`, `hf_`, `xoxb-`, ... and private-key blocks) is masked before
  writing. That is a net for accidents, not secret protection: the journal
  holds what the operator typed, unencrypted, readable by this OS account.
- **When it is read.** Only a bare `cc` shows it, at most 32 KB (older
  messages are counted, not shown). With a goal open: the messages from just
  before the goal was set, and since, so a constraint added in an ordinary
  message is not lost when the session dies. With no goal open: the messages
  since the last goal ended, so an ordinary task given in a session that died
  at once is recovered. Nothing in it becomes a goal by itself and nothing is
  injected per prompt; the model decides what is a task, a constraint or a
  question.
- **How long.** Messages leave when their goal is closed or replaced, never
  before. Past 2 MB the oldest go, and `cc` then says how many.
- **Saved means on disk.** A message counts as saved once it is written
  under the journal's own lock (never the store's, so it waits for no other
  SAIPEN work); one that cannot be saved is reported to the operator and the
  model at once.
- **Whose.** One journal per OS account, SAIPEN home and project path. A new
  host session, host account (another `CLAUDE_CONFIG_DIR`) or model finds it;
  another OS account, a changed `SAIPEN0_HOME` or a moved project starts a
  new one (the old file stays where it was), so a message not yet recorded as
  the goal is not shown there.
- **Clearing or stopping it.** The file is yours to read or delete; deleting
  it loses only messages that were never recorded as a goal, task or memory.
  There is no separate switch: removing the UserPromptSubmit entry from
  `.claude/settings.local.json` stops the journal, and the `cc` shortcut with
  it.

## Tasks

When work comes in parts that outlive a session, register them:
`saipen task add "Parser" --after T1 --priority 1 [--do "..."] [--accept "..."]`.
`saipen task start|note|block|done <id>` keep each current (`done` wants
`--evidence` and records whether the project's checks pass on the tree);
`saipen task` lists every unfinished one in working order: an interrupted
(active) one first, then ready ones by priority, then those waiting on
others, then blocked ones (`--all` adds the done ones; the brief, `cc` and
the Stop hook show at most 20 and say how many more; `saipen json` holds
every task). There is no limit on how many tasks are registered.

What the registry enforces, and nothing more (the model decides the rest):

- Dependencies are task ids (`T2`, `t2` or `2`; `--after T2,T3` or
  `--after T2 --after T3`). Anything else (`P2`) is refused with nothing
  written, never dropped; one written by hand that names no task keeps the
  task waiting, shown as `not a task id`. Cycles and unknown tasks are
  refused. An option that holds one value (`--priority`, `--title`, ...)
  given twice is refused.
- A task starts and closes only when everything it waits for is done.
  `done` closes an active task: a todo one is started first, a blocked one
  is started again once its blocker is gone. A done task is not closed
  twice. Reopening a task names the active or done tasks that waited for it
  (no cascade); a done task cannot be given an unfinished dependency unless
  it is reopened in the same call; an active one given one is told it now
  waits.
- Ids are never reused. A blocker needs a reason (`task block <id> "<what
  and who>"`).
- An active task belongs to the session that started it. Any other writer,
  including one that names no session, has a stale view: every change to
  it (`note`, `block`, `done`, `set`) is refused, exit 3, until it takes the
  task over with `saipen task start <id> --take-over` (for a session that
  stopped). A second agent's plain `start` is refused, so it picks other
  work. After a take-over, a block or a reopen, the old writer cannot close
  the task: it is someone else's, blocked, or not started.

Session identity comes from the host: `CLAUDE_CODE_SESSION_ID` in the
environment of the agent's commands. Claude Code sets it for every command
its agent runs; another host gives its agent's commands the same variable
(the `session_id` it sends to the hooks). An id that is empty, over 128
characters or not `[A-Za-z0-9._-]` counts as none. Without session ids the
registry cannot tell two agents apart: every writer is the same writer, so
two such agents could both start or close one task; the dependency, blocker,
done-once, id and lock rules still hold, and a sessionless writer is still
refused on a task a named session has active. A task started or taken over
by a sessionless writer has no owner, so any writer may change it.

Bare `cc` brings the list back with or without a goal, and from then on the
Stop hook carries the session through the actionable tasks (see Hosts).
Small work needs no tasks.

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
board items into the store's `import/legacy/` as candidates, read-only. The model
promotes what is still true with `saipen remember`, then deletes the folder;
until then the brief and a bare `cc` name the waiting candidates, as material
and never as instructions. Receipts, logs and protocol bookkeeping stay in the
archive. Active user requests
(`intake/active`) come along verbatim, so unfinished goals are not lost;
`open-work.md` gives each one the board state of the tickets it names, and
one whose tickets are all done is marked finished, never to be reopened. Each
run replaces the previous candidates (kept once as `legacy.prev`) and lists
every skipped file with the reason. Both generations can live in one project:
8.x uses an unmarked `.saipen/`, `SAIPEN_HOME` and `tools/saipen.py`; 0.0.1
uses `.saipen/` with a `format` marker (`.saipen0/` until migrated),
`SAIPEN0_HOME` (default `~/.saipen`; `~/.saipen0` where an older install still has it) and its own binary. Call
the generation you want by its executable path; the brief names the exact
binary when the `saipen` on PATH is the old one.

A project's store is the nearest store at or above the working folder: a
`.saipen/` whose `format` file reads `saipen-rebirth 1`, or else a
`.saipen0/`. A `.saipen/` without that marker is 8.x history and is passed
over; a store that cannot be read (a marker naming another format, a file
where the folder should be) stops every command with exit `1` instead of
falling back to another folder. The user's SAIPEN home (`SAIPEN0_HOME`, or
`.saipen0` in the account's home folder) is never a project store: it holds
the user's journal, style and installed binaries, so it never binds the
projects below it, and `saipen init` refuses to make a store there (exit `3`).
The same holds for the account home's `.saipen` (the 8.x home), marked or not.

### Canonical store and `saipen migrate`

`.saipen0/` is transitional: binaries before the canonical store made it, and
`saipen init` still makes it beside an 8.x `.saipen/`. `saipen migrate` moves
a project to the canonical `.saipen/`. It prints its plan and changes nothing; `saipen
migrate --apply` carries it out. Every step is a rename, never a copy, so
there is one writable store at every moment:

1. an 8.x `.saipen/` is parked inside the store as `legacy-8x/` (a project
   with only the 8.x folder first gets a new store);
2. the marker `.saipen0/format` (`saipen-rebirth 1`) is written and
   `.saipen0/` is renamed to `.saipen/`; goal, checkpoint, tasks, memory,
   style, checks and history move byte for byte;
3. `legacy-8x/` is cut to what is worth keeping: STATE, BOARD, LOG and the
   other top-level 8.x files, `KNOWLEDGE/`, `intake/`, and notes (`.md`,
   `.txt` up to 256 KB) anywhere else. Backups, caches, locks, logs,
   receipts, audio and other generated output go. Only a file whose bytes
   equal the last commit's, with nothing else staged for it, is in git
   history: a tracked file changed since, a file only staged (also before
   the first commit) and one with a staged change are unique work and are
   kept. Links and junctions are left as they are and
   never followed. `legacy-8x/RETENTION.md` lists every discarded file; it
   is read back, and every file to keep checked, before anything is deleted.
   What is kept is meant to fit 100 MB; more is reported as an exception
   and kept, never deleted;
4. live 8.x work and knowledge come in as import candidates, as with
   `saipen import-legacy`, once (`RETENTION.md` records it, so candidates
   the model reviewed and deleted never come back); finished 8.x work is
   not reopened.

`legacy-8x/` is listed in the store's `.gitignore`: private, never published.
In git the 8.x files then show as deleted (their history keeps them);
committing that is the owner's step. A run stopped anywhere is finished by
the next one, and a finished project answers "already canonical". Nothing is
overwritten: the run refuses (exit `3`, nothing changed, the dry run says so
too) while

- an 8.x guard is still wired in the project's or the account's Claude,
  Codex or ZAICODE configuration (it would take `.saipen/` for its own);
- the Claude hooks run a `saipen` older than the canonical store (it would
  find no store after the move: install the new binary first);
- the 8.x `.saipen/` was written in the last 15 minutes, or an 8.x process
  runs for this project (named on its command line, or started in the
  project's folder, or in a folder that cannot be read), or a pid file in
  the store names a running process: quiet files alone do not prove a
  session ended;
- `.saipen/` or `.saipen0/` is itself a link to another place;
- the project is inside a git repository that git cannot read here (git
  missing, `safe.directory`, a damaged repository): committed files cannot
  be told from uncommitted ones;
- a `legacy-8x/` already exists, or a stray `.saipen0/` beside `.saipen/`
  holds a different version of a file, or one that cannot be read (files
  the store lacks move in; identical ones go; `.gitignore` and `said.jsonl`
  gain the lines they lack). The guard and hook checks above apply to a
  stray `.saipen0/` too: it is what an older binary writes. A merge that
  cannot remove the stray folder exits `3`: two stores remain, run again.

`saipen init` creates `.saipen/` and writes its marker first (a `.saipen/`
without it reads as 8.x history); a run cut short is completed by the next.
Beside an 8.x `.saipen/` it creates `.saipen0/`, which `saipen migrate` then
moves.

## Turning it off

Rename `.saipen/` to `.saipen-off/` (a store from an older binary: `.saipen0/`
to `.saipen0-off/`). SAIPEN 0.x and its hooks go silent there, the 8.x guard stops standing down, and every goal, checkpoint, memory
entry and history line stays on disk; rename it back to return. Remove the
three `saipen ... hook claude` entries from `.claude/settings.local.json` only
if you want them gone for good; leave the rest of that file alone.

> [!WARNING]
> Never delete `.saipen/` (or `.saipen0/`) to roll back: it is the
> project's memory.

## Tested configurations and limits

What this release was checked on (raw results: the
[independent validation audit](audit/2026-12-15-independent-laptop-validation.md)
and the [benchmark](docs/BENCHMARK.md)):

| configuration | what passed |
|---|---|
| Windows 11 x64, Rust 1.97.1 (GNU and MSVC toolchains) and Rust 1.89 (GNU, the minimum) | build; 14 unit and 58 end-to-end tests |
| a second machine: Windows 11 Pro 25H2 x64, administrator and standard user, Cyrillic letters and spaces in paths, a local SMB share, a FAT32 volume | install, CLI, hooks, handoff inbox |
| Claude Code 2.1.34x with the three hooks | brief, `cc`, Stop continuation, recovery after an interruption, with Claude and DeepSeek models |
| ZAICODE test builds (a desktop host running the same hooks), DeepSeek V4.1 Flash | app-server 20 of 20; packaged desktop window 13 of 13; installed through its own installer 13 of 14 (the one miss is in the host's installer) |
| cmd, Windows PowerShell 5.1, Git Bash | the CLI resolves and runs from each |

Not tested, or not supported:

- **Other systems.** Linux, macOS, ARM64, Windows 10 and virtual machines
  were not tested. The code is std-only Rust and may well build there;
  nothing is promised.
- **Other hosts.** Only Claude Code (and hosts that run its hooks, such as
  ZAICODE) has an adapter. Elsewhere the host or its `AGENTS.md` runs
  `saipen` and hands the output to the model; there is no Stop continuation.
- **Several OS accounts.** The hooks name a binary inside one user's
  profile, which another account usually cannot read, and the operator
  journal is per account.
- **Remote and removable storage.** A local SMB share worked with hooks about
  nine times slower; real network drives and USB sticks were not tested.
  `.saipen0/` needs working file locks.
- **No service.** Nothing runs while no host session runs, and a check proves
  only what its command tested.

## What was deliberately left out

Mandatory phases, crews and sub-agents, receipts and refusal-code registries,
a universal verification gate, background services, databases. Each one can
come back only with a demonstrated failure that something simpler cannot fix.

## Develop

```
cargo test --locked   # 14 unit + 58 end-to-end tests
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
