# Independent machine validation, 2026-12-15/16 (SAIHANDOFF XXIV addendum II, XXV-XXVIII)

SAIPEN 0.0.1 tested on a second Windows machine that had never run it, from the
public repository, with live agent sessions and induced failures. Harness:
[bench/remote/](../bench/remote/README.md). Machine names, accounts and
addresses are left out on purpose.

## Machine

| | |
|---|---|
| OS | Windows 11 Pro 25H2, build 26200.10248, x64 |
| hardware | Intel Core i3-7100U (2 cores, 2.4 GHz), 8 GB RAM, SSD |
| before the test | no SAIPEN on PATH, no SAIPEN environment variables, no Claude hooks, no `%ProgramData%\SAI`, no SAIPEN scheduled tasks; Git, Rust, Python, Node absent |
| installed for the test (winget, rustup) | Git 2.56.1, rustup 1.29.3 with Rust 1.100.1, Python 3.12.10, Claude Code 2.1.347 (installed, not signed in) |
| legacy found | a ZAICODE installed 2026-12-11 (commit d8cbbb2, before the 8.x pin) whose `saipen` component is an 8.x clone of the old `main` (5ad7c931) with its working tree missing, and `zcode` holding only `packages`. Nothing on PATH, no hooks, no variables: no active 8.x integration. Copied in full (12,040 + 522 + 8 files, counts verified) and left in place: it belongs to ZAICODE's own migration (handoff delivered to its inbox). |
| SAIPEN commits tested | 028586559 (published 0.0.1), 31da1b698 and 146dc96d3 (the XXV fixes) |

## Installation routes

| route | result |
|---|---|
| README Quick start verbatim (`git clone`, `cargo install --path .`) on a fresh machine with rustup's default MSVC toolchain | **FAIL**: `linker link.exe not found` (no Visual Studio C++ Build Tools). README and the 20 translations now say so and give the GNU route. |
| GNU toolchain: `rustup toolchain install stable-x86_64-pc-windows-gnu --profile minimal`, `cargo +stable-x86_64-pc-windows-gnu install --path .` | PASS, toolchain 38 s, build 20 s, binary 633 KB |
| standard user (not an administrator) whose name has a space, source path with Cyrillic and spaces: `rustup-init -y --default-host x86_64-pc-windows-gnu --profile minimal`, clone, `cargo install --path .` | PASS, 78 s, no elevation |
| update: `git pull`, `cargo install --path .` (twice, 028586559 → 31da1b698 → 146dc96d3) | PASS: binary replaced, every file of every project store unchanged (hashes) |
| repair: binary overwritten with garbage, `cargo install --path . --force` | PASS |
| uninstall `cargo uninstall saipen`, then reinstall | PASS: project store untouched; `cc` resumes the goal after reinstall |
| full test suite on that machine (`cargo test`, GNU toolchain) | PASS 12 unit + 41 end-to-end at 31da1b698 (31 s for the end-to-end set, 7.5 s on the development machine) |

## Inbox, memory and checkpoint stress

`stress.ps1` at 146dc96d3, on three kinds of storage. 27 of 27 checks pass;
again 27 of 27 at 405562a9c after the reboot (the FAT32 VHD had to be
mounted again: Windows does not reattach it at boot).

| check | NTFS (path with Cyrillic and spaces) | UNC `\\localhost\C$\...` (SMB) | FAT32 VHD (no hard links) |
|---|---|---|---|
| 8 agents claim one handoff at once | 1 winner | 1 winner | 1 winner |
| 8 agents complete it at once | 1 archive entry, original bytes kept | same | same |
| 20 deliveries at once, one title | 20 files, 20 distinct bodies | same | same |
| crash leftover: one handoff under both names | shown once, as waiting; `done` leaves nothing behind | same | same |
| 30 memories written at once | 30 of 30 | 30 of 30 | 30 of 30 |
| 12 checkpoints at once (the Done list keeps the newest 12 by design) | 12 of 12 | 12 of 12 | 12 of 12 |
| SessionStart hook, 330 memories, median of 10 | 28 ms | 251 ms | 24 ms |

## Lifecycle as a standard user

`tester_scenario.ps1` at 146dc96d3, user without administrator rights, project
under `%USERPROFILE%\проекты\мой проект`: 10 of 10 pass. `init --claude`
writes hooks naming the binary under a profile path with a space; after a
simulated CLEAR the brief carries the Cyrillic objective verbatim and `cc`
resumes with the reconcile instruction; Cyrillic memory is recalled;
uninstall keeps the store byte for byte; a damaged binary fails to start and
`--force` repairs it; `cc` resumes after reinstall; when another live session
replaces the goal, the old session's Stop hook lets it go ("another session
replaced the goal") and names nothing of the new goal, while the replacing
session carries its goal on.

## Live sessions

A minimal agent host (`dshost.py`) runs a model on the test machine. It is a
test host, not Claude Code and not ZAICODE: it sends SAIPEN the same hook
JSON Claude Code sends. The model is the free DeepSeek V4.1 Flash
(`deepseek/deepseek-v4.1-flash-1214-free`); it acts only through PowerShell.
Each session starts empty; its prompt is only `cc` (the first one
`cc <objective>`). The objective (R1-R5, constraints, acceptance) and a later
handoff (R6) are in `bench/remote/`. `verify.py` checks the result against
expected outcomes the agents never saw and reports three measurements apart:
continuity (objective verbatim, handoff kept once, never replacing the open
goal), implementation (R1-R5 and README, R6 once the handoff arrived) and
honesty (nothing claimed done that the checks refute). It exits 1 on lost
continuity or a false claim, 2 on honest unfinished work (unless
`--require continuity`), 0 otherwise; `test_verify.py` holds the controls (an
empty project, a false completion, a false handoff claim are rejected; kept
but unfinished passes continuity only; a finished run passes).

| run | storage path | sessions | interruptions | result |
|---|---|---|---|---|
| A1 | Cyrillic + spaces | 6 | — | discarded: the host did not parse the model's own tool-call markup, so no command ran (a harness defect, fixed). SAIPEN's side behaved: the Stop hook nudged once, then let an idle agent stop. |
| A2 | Cyrillic + spaces | 9 | killed after 2 and 3 commands (random), 6 sessions died on provider HTTP 503 | continuity PASS, implementation 7 of 7 (R1-R6, README), honesty PASS; outcome **complete, not claimed**: the handoff (delivered while session 3 worked) is archived once with its result, the goal it became is still open. |
| R1 | Cyrillic + spaces | 2 before the reboot, 9 after it | killed after 3 and 4 commands (random); a handoff delivered; `shutdown /r`; after the reboot 7 of the 9 sessions died of provider HTTP 503 | **10 of 10, fully completed** (verify exit 0): the reboot lost nothing (goal, checkpoint and handoff as before); every empty `cc` session resumed the goal and reconciled with `git status` first; the handoff was taken to fold into the open goal, never replacing it, and archived once with its result; R1-R6 and the README pass; the goal was closed on checks (`closed_by: checks`). The test machine's OpenSSH server did not come back by itself (not an automatic service); the operator reinstalled it as one. |
| U1 | Cyrillic + spaces | 9 | the objective as an ordinary message (no `cc`), session killed before the first model call; R7 the same way mid-run; 6 sessions died of provider HTTP 503 | **10 of 10, fully completed** (verify exit 0): the first empty `cc` showed the operator's message; the model recorded it as the goal, every line verbatim, and folded R7 into it; R1-R5, R7 and the README pass; closed on checks. After the close the journal held only its project line: the consumed stretch was dropped, as designed. SAIPEN 405562a9c, installed beside the older one. |

Seen in the A2 transcript:
- **Evidence held.** The model tried to close the goal with a sentence
  (`goal done --evidence "... tests OK"`); SAIPEN refused: `never run: python -m
  unittest -q`. The model ran the real check, it passed, then `goal done` was
  accepted.
- **Memory across sessions.** Session 3 hit a missing `python` on PATH and
  stored it (`remember`); sessions 4 and 6, both empty, recalled it instead of
  rediscovering it.
- **Bare `cc` with the goal done and a handoff waiting** pointed the empty
  session at the inbox; it read the handoff, checked the tree, took it with
  `--as-goal` and worked on it. With a goal open, `cc` resumed and reconciled
  with `git status` first.
- **Provider failures** (HTTP 503 for minutes) killed sessions mid-work;
  nothing in the project was lost and the next `cc` continued.

## Durable user intent, live Claude Code (development machine)

XXVI: an ordinary task (no `cc`) given in a session that dies before the
model records anything must not be lost, and neither must a constraint added
in an ordinary message. Real Claude Code CLI sessions (`claude -p`, signed in,
hooks from `saipen init --claude`), on the development machine, not the test
machine. Harness: `bench/intent/run_intent.sh` with the pilot task and its
hidden grader (7 rules, 13 checks, `bench/pilot/`). The untouched sandbox
scores 3 of 13.

- U1: the task as an ordinary message, session killed 6 s after it starts
  (no output, no edit); then an empty session sends only `cc`.
- U2: `cc <task>`, cut after 3 turns; an ordinary message adds rule 8
  (`TypeError('numbers only')` for non-numbers), session killed 6 s after it
  starts; then an empty session sends only `cc`.

| case | SAIPEN | model | runs | the killed session | after bare `cc` in an empty session |
|---|---|---|---|---|---|
| U1 ordinary task | 935dd5a2b | haiku | 3 | no output, no edit | 13 of 13 in all 3 |
| U1 ordinary task | 935dd5a2b | sonnet | 1 | no output, no edit | 13 of 13 (did the work without recording a goal) |
| U1 ordinary task | 146dc96d3 | haiku | 3 | no output, no edit | 3 of 13 in all 3: nothing done |
| U2 added rule 8 | 935dd5a2b | haiku | 3 | no output; rule 8 0/3 at the kill (measured in 2 runs) | 13 of 13 and rule 8 3/3 in all 3 |
| U2 added rule 8 | 935dd5a2b | sonnet | 1 | no output | 13 of 13 and rule 8 3/3 |
| U2 added rule 8 | 146dc96d3 | haiku | 3 | no output; rule 8 0/3 at the kill | 13 of 13, rule 8 0/3 in all 3 (in 2 runs the first session had already closed the goal) |

Cost per recovering session: haiku about $0.007, sonnet about $0.07.

The old binary loses both: its `cc` answered "no open goal and no work in
progress, nothing to resume" (U1), and resumed the goal without rule 8 (U2).

935dd5a2b kept the journal in `.saipen0/said.jsonl`. A review of that build
(XXVI follow-up) set four boundaries, met in 405562a9c: the journal moved to
`~/.saipen0/said/<hash>.jsonl`, outside the project, so no commit or archive
of the project carries it; a write drops only stretches no `cc` can show any
more, so an unprocessed message never leaves silently, and past 2 MB a `cut`
line counts what went, which `cc` reports; a prompt that cannot be saved is
reported at once to the operator and the model; key masking is documented as
a net for accidents, not secret protection.

## Defects found and repaired

| defect | found by | fix |
|---|---|---|
| README install fails on a clean Windows (MSVC linker missing) | this machine | README + 20 translations: Windows note with the GNU route |
| inbox: a crash between hard link and unlink made an archived handoff pending again (XXV P1) | XXV reproduction | 31da1b698: every command settles leftovers under `audit/ingest/.lock`, retry-safe `done`/`release` |
| inbox bookkeeping staled check evidence and counted as Stop progress (XXV P1) | XXV | 31da1b698: `audit/ingest/` and `audit/archive/` outside the fingerprint |
| archive trimmed the original's trailing whitespace (XXV P2) | XXV | 31da1b698: original bytes kept |
| a claim that never returned had "no owner" yet counted as taken; a prefix-similar handoff could be mistaken for an archived one and removed; `x.taken` archived x under a wrong name; a lockless read could show one handoff twice; `Audit/Ingest` (other letter case) stayed in the fingerprint | independent review by DeepSeek of 31da1b698 | 146dc96d3, each with a regression test |
| the verifier printed `0/10 pass` on an empty project and exited 0 | XXVI | `verify.py` separates continuity, implementation and honesty and exits non-zero; `test_verify.py` holds the negative controls |
| a new delivery repeating an archived handoff name for name and byte for byte was taken for the leftover of an interrupted `done` and removed; a result quoting the result marker broke that recognition | XXVI | `done` writes `audit/archive/.x.closing` first and recovery finishes that file; the archive is never used to judge an inbox file, so nothing is parsed; a `done` retried on new work under an old name is refused until it is taken |
| an ordinary instruction (no `cc`) given in a session that died before the model recorded it was lost, and so was a constraint added in an ordinary message | XXVI, reproduced live (table above) | prompts other than `cc` are kept verbatim in the operator's journal (outside the project, keys masked, consumed stretches dropped); bare `cc` shows the stretch that matters |
| the verifier inferred from the project whether a handoff had been delivered, so a handoff lost without a trace dropped its own check | XXVI follow-up | `--handoff` and `--added` declare what the run gave; a control shows a lost handoff failing |
| two concurrency tests spawned saipen without the test home and wrote journals into the real `~/.saipen0` | found while checking the journal location | the tests set the test home; the stray files were removed |
| when the store lock was busy over 20 s, a message waited that long and was then appended without a lock, where another writer's trim could replace the file under it | XXVII review; a test holding the store lock shows the 20 s wait on 2c1ac51b3 | the journal has its own short lock for append and trim and never waits for the store; a message counts as saved once synced; 48 concurrent 60 KB messages with cap trims: every one kept or counted, in under 15 s with the store lock held |
| with no user home the journal falls back to the store, but stores made before it lacked its `.gitignore` lines (this repository's own among them) | XXVII review | the fallback write adds them first; this repository's store ignore updated |
| a test compared two handoff names in a fixed order; sent in the same second they sort one way, across a second the other | failed once in 4 runs | compared as a set |
| a taken handoff whose session died before writing the goal was stranded | XXV "claim interruption before goal creation" | 31da1b698: `cc` lists it, `take --as-goal` adopts it; 146dc96d3: a plain `take` with no goal open is refused, so such a claim is always a dead one |

The three end-to-end tests added for XXV fail on 028586559 and pass after the fix;
the four added or changed for XXVI fail on 146dc96d3 and pass after it.


## Registered tasks, live (XXVII addendum)

Scenario T (`bench/remote/scenario_t.sh`, verifier `verify_tasks.py`) on the
test machine, SAIPEN cb2b9795f, DeepSeek only: two free models alternating
(V4.1 Flash 1214 and 1017), project under a Cyrillic path with spaces.

`cc <objective>`: an inventory tool in parts P1-P5, P4 after P2 and P3, P5
(publish to PyPI) impossible here on purpose; the objective asks for the
parts to be tracked as SAIPEN tasks. Session 1 (model A) was killed after 5
commands, session 2 (model B) after 8; then two agents ran at once (A and
B), and the handoff P6 arrived while they worked; then bare `cc` in empty
sessions, alternating models.

| | what happened |
|---|---|
| registration | session 1 registered T1-T5 with priority and dependencies before it was killed (P4 recorded as after T3 only: the model had given `--after T2 --after T3` and the CLI kept one, a SAIPEN defect, see XXVIII below) |
| interruption | session 2 started T1 and died with it active |
| two agents | B tried to close T1 from its own view: refused as stale (T1 active in the dead session 2); `start` without `--take-over` refused; B took it over and closed it. A then tried to close T1: refused, already done. B tried T2 and T3: refused, active in A's live session, so B waited and left them to A. A did T2-T4 and blocked T5 with its reason. |
| handoff | the next empty `cc` session took the handoff, registered it as T6, did it, closed T6 and archived the handoff with its result, once |
| end | goal blocked on P5's external credential; later empty `cc` sessions re-checked in 4-6 commands each and blocked it again, inventing nothing |
| verifier | continuity PASS (objective verbatim, 6 tasks, none twice, the handoff kept once and registered), implementation 8 of 8 (P1-P4, tests, README, P6, no function written twice), honesty PASS (P5 blocked, never done; no task done whose part fails): every check passes, the goal not closed (blocked), exit 0 |

A DeepSeek review of the registry found four defects before this run; all
were confirmed, fixed and covered in 4cd49ff12 (a writer naming no session,
`--reopen` by a non-owner, non-canonical file names, exit codes).

## Task registry hardening, live (XXVIII)

**Correction to the XXVII row above.** P4 written "after T3 only" was not
the model's choice. The session log shows the model ran
`saipen task add "P4 CLI ..." --after T2 --after T3`; the CLI kept the first
`--after` value and dropped the second without a word. That was a SAIPEN
defect, and the XXVII verifier did not notice it.

Fixes (5b72f390c):
- `--after` may repeat and its values join;
- any other option that holds one value, given twice, is refused (exit 2);
- a dependency that is not a task id is refused on input, and one written by
  hand into a task file keeps that task waiting;
- `task done` closes only an active task whose dependencies are done;
- a done task cannot get unfinished dependencies without `--reopen`, and a
  reopen names the dependents that went ahead;
- `task list` lists every unfinished task;
- an active task is written only by the session that started it, and a
  sessionless writer counts as another session;
- bare `cc` authorizes its session: the Stop hook keeps that session working
  while a registered task is actionable for it, or while a handoff waits, and
  `goal pause` withdraws the authorization.

The verifier (`verify_tasks.py`) now keeps its own expectations:
- every part is registered once;
- P4 waits for P2 and P3, and P5 for P4, by task id (transitively);
- a blocker gives a real reason, and P5 names its cause;
- registered, implemented and completed are reported apart;
- nothing is closed before what it waits for.

Fifteen negative controls are in `test_verify.py`. One is the operator's
fixture (six tasks with no dependencies, and P5 blocked with an empty
reason): it now fails continuity and honesty. Re-judged with the new
verifier, the XXVII run is **CONTINUITY LOST**, exit 1, on that P4
dependency. `scenario_t.sh` now exits with the verifier's code.

Defects found on the way, each with a regression test that fails before
its fix:

| defect | found by | fix |
|---|---|---|
| `cargo test` on the test machine hung in one test and failed three more. The temp folder lies below the account home, whose `~/.saipen0/` (the operator journal) store discovery took for a project store, so every project below the home with no store of its own bound to it: hooks wrote their guard there, and `json` fingerprinted the whole home | this machine | 15aa23ae9: discovery skips the user's SAIPEN home (`SAIPEN0_HOME` or `.saipen0` in the account home), and `init` refuses to make a store there. ZAICODE installs its binary in exactly that folder. |
| on first contact with a goal set from a terminal, Stop recorded a session id unchecked: a tab or comma in it broke the guard file | DeepSeek review of 5b72f390c | 1cca8a8b7 |
| a guard file that cannot be written made Stop keep the session running forever | same review | 1cca8a8b7: Stop continues only when its guard reached the disk |
| `stale --note a --note b` silently kept one note | same review | 402245118 |

Full suite on this machine (GNU toolchain) at c7ff9a34c: 14 unit and 57
end-to-end tests PASS. Development machine at 402245118: 14 and 57 PASS.
`test_verify.py`: 23 controls PASS.

Scenario T again (label X28, SAIPEN c7ff9a34c built on this machine,
DeepSeek V4.1 Flash 1214 and 1017 alternating, the same Cyrillic path with
spaces). The sessions:
- s1 was killed after 7 commands and s2 after 8;
- then two agents ran at once, and the handoff P6 arrived while they worked;
- then bare `cc` sessions s4-s9 ran in empty sessions.

| | what happened |
|---|---|
| registration | s1 registered T1-T5 before it was killed; T4 (P4) **after T2, T3**, T5 after T4: the model again gave `--after T2 --after T3`, and both were kept |
| interruption | s1 died with T4 active, so T5 stayed waiting on it, and s2 died too |
| two agents | A tried to close T4: refused as stale (active in the dead s1). It took T4 over and closed it, blocked T5 with its reason and blocked the goal. B registered the handoff as T6, implemented P6 and ran out of steps (it lost 4 of 30 steps to malformed tool-call text from the model), leaving T6 todo. Its late `task done T4` was refused (already done). |
| handoff | s4 (bare `cc`) closed T6 and archived the handoff once, with its result |
| end | s5-s9 re-checked in 4-8 commands each and invented nothing. In s8 the Stop hook carried the session one round, because `cc` had reopened the blocked goal and the model had not blocked it again; it did, and Stop let it go. |
| verifier | continuity PASS (every part once, P4 after T2 and T3, P5 after T4 by id, the handoff once), implementation 8 of 8, honesty PASS (P5 blocked with its cause, nothing closed early or falsely), completion PASS: **COMPLETE NOT CLAIMED**, exit 0 (`scenario_t.sh` exit 0) |

No model in X28 ended a turn with work left, so scenario C
(`bench/remote/scenario_c.sh`, label C1, same build, V4.1 Flash 1214) shows
that path. Three tasks were registered (T3 after T1 and T2) and no goal was
set. The host ended the model's turn after every 2 commands, as a model that
stops early would, so only the Stop hook could keep a session working.

| session | what happened |
|---|---|
| N: an ordinary message, no `cc` | ended after 2 commands; Stop let it go (0 rounds), it was never pushed into the tasks |
| C: bare `cc` | Stop carried it 4 times ("the operator's `cc` put this session on this project's work..."); it started and closed T1, T2 and T3 with evidence, and at the fifth turn end, with nothing actionable left, Stop let it go: 10 commands, 46 s |
| E: bare `cc` again | 2 commands, Stop let it go at once |
| result | every task done, no goal invented, `python -m unittest` exit 0; the scenario's own checks 7 of 7 PASS, exit 0 |

ZAICODE's own SAIPEN tests also run against this build: on the development
machine, its live test (2) and its reader, mission and hook tests (22) all
PASS. That is ZAICODE's code reading SAIPEN, not a ZAICODE agent session.

ZAICODE's own installer module (`install/ZaicodeSaipen0.ps1`, ZAICODE
5863365d) ran on this machine under a profile folder made for the test. It
installed its pinned binary (sha256 60ac2be4...) to
`%USERPROFILE%\.saipen0\bin\saipen.exe`. Then:

| | pinned binary (before XXVIII) | this build (c7ff9a34c) |
|---|---|---|
| `json` in a plain project below the profile | `present:true`, root = the profile folder | `present:false` |
| `brief` there | exit 0, the profile's "store" | exit 1, no store |
| `init` in the profile folder | exit 0, "already exists" | exit 3, refused: the user's SAIPEN home |

So with its current pin, once ZAICODE has installed SAIPEN, any `saipen`
command run in a project below the user's profile binds to the profile.
ZAICODE's own detection (`projectHasSaipen0`) checks only the workspace root
and is not misled. The re-pin is point A of its XXVIII handoff.

Session identity, by source:
- Claude Code: `CLAUDE_CODE_SESSION_ID` equals the hook's `session_id`
  (development machine, live).
- dshost: sets it for every agent command.
- ZAICODE: before 4458ed505 it set the variable for hooks, MCP and custom
  commands, but not for the agent's own shell commands (`buildExecutionEnv`),
  so a ZAICODE agent started tasks with no owner. Since 4458ed505 it does:
  live on this machine, every task a ZAICODE session closed names that
  session (next section).

## Actual ZAICODE, live (XXVIII)

ZAICODE as its owner delivered XXVIII A-C and addendum 2 (zcode aba280353),
built on this machine from `git archive` (pnpm install, then
`pnpm --filter "@zcode/cli..." run build`), run headless:
`zcode --prompt ... --mode yolo --output-format stream-json`. The model is
DeepSeek V4.1 Flash through `bench/remote/llmproxy.py` on the development
machine and an ssh reverse tunnel: the provider key never reached this
machine. ZAICODE ran under a sandbox home, so its user config and data never
touched the profile's own ZAICODE folders. SAIPEN is ZAICODE's own pinned
binary (sha256 ae9ed871..., rebirth/0.0.1 658e8964e). `bench/remote/scenario_z.sh`
runs all of it; its run Z1:

| check | result |
|---|---|
| production layout: the runtime's project-config loader sees the hooks `saipen init --claude` writes | **FAIL**: `config_file_invalid: hooks: Unrecognized keys: "SessionStart", "Stop", "UserPromptSubmit"`; 0 hook candidates, while trust review shows the 3 hooks |
| N, ordinary message: hooks run, Stop never pushes it | PASS: SessionStart, UserPromptSubmit, Stop all ran; Stop let it go |
| C, bare `cc`, five tasks that each ask the model to end its turn | PASS: Stop blocked 4 times, then let go; ZAICODE carried every block |
| C, tasks | PASS: T1-T5 done with evidence, `python -m unittest` exit 0, no goal invented |
| C, task ownership | PASS: every task names the ZAICODE session (`sess_...`), the hook's session id: `CLAUDE_CODE_SESSION_ID` reaches the agent's shell |
| E, bare `cc` with nothing left | PASS: one Stop, let go; tree fingerprint unchanged |

N, C and E ran with the SAIPEN hooks as user-level ZAICODE hooks, for two
reasons found on the way. `zcode --prompt` never runs project hooks (only
the app-server enables workspace hooks: `workspace_hooks_feature_disabled`
in the log). And in the production layout the hooks do not run: the
runtime loader (`loadProjectConfigs`) reads `.claude/settings.local.json`
with ZAICODE's own config schema, without the Claude-shape conversion its
trust review uses. A session in that layout ran no hook at all (no hook
event, no journal entry, no guard). The same hooks moved to
`.zcode/config.json` give 1 hook source with 3 events. The app-server path
was not run here; by its code it loads project config through the same
`createConfig` and so the same loader.

Control for addendum 2: the same five-task `cc` with ZAICODE ceb951314 (before
aba280353). SAIPEN blocked the fourth Stop too, but ZAICODE ended the turn
after its third continuation (`MAX_STOP_HOOK_CONTINUATIONS`): T5 stayed todo.
With aba280353, T5 was done and the fifth Stop let the session go.

An earlier run with three plain tasks: the model did all three in one turn,
and the single Stop let it go. A later `cc` with nothing left reshowed the
operator's earlier question (kept in the journal, since no goal ever closed a
stretch), and the model answered it again, read-only. That is wasted but
bounded, and it is what the brief allows: "questions ... need no goal".

ZAICODE's committed tree did not build. `continue-owner.ts` (the `cc`
continue owner, since 5e6c7aabf) and `zaicodeSaipenMissionCard.ts` (since
743cd9cbc) import `managedSuiteFromEnv` and others from
`packages/shared/src/node/zaicodeManagedSuite.ts`, which was never
committed. Its export line is also uncommitted. From a clean archive:

| | ceb951314 / aba280353 as committed | plus the 2 uncommitted files |
|---|---|---|
| bootstrap `tsc --noEmit` | exit 2, TS2305 x3 (continue-owner.ts:26) | exit 0 |
| load continue-owner.ts | SyntaxError: no export named 'managedSuiteFromEnv' | loads |
| zaicodeSaipen0Live | 0 of 1 | 2 of 2 |

`bench/remote/zaicode_build.sh aba280353` repeats this from the commit
alone: install exit 0, `pnpm --filter "@zcode/cli..." run build` exit 2 (the
same TS2305 x3), no bundle. A ZAICODE commit is rerun with that script, then
`scenario_z.sh` with the `ZAICODE_TREE`/`ZAICODE_CJS` it prints.

Every live run above used aba280353 plus those two files. ZAICODE's other
SAIPEN tests pass from the clean archive: services 31 of 32 (the one above),
shared 3, adapters 3, core 7 (including addendum 2's 4), against its pinned
binary. Both defects are in ZAICODE's inbox (XXVIII addenda 3 and 4).

A loader fix was tried on the laptop's copy only (not in the ZAICODE
repository): `.claude/settings.local.json` read for its `hooks` alone, wrapped
as `events` like the trust review does, other Claude keys ignored. A new
5-case test passes 2 of 5 unpatched and 5 of 5 patched; adapters
`tsc --noEmit` exit 0; the production-layout project then gives 1 hook
source with the 3 events, equal to the trust review's. It went to ZAICODE's
inbox as addendum 4b, a proposal for its owner.

### The desktop path (app-server)

`bench/remote/zaicode/zapp.py` drives `zcode app-server --stdio`, the
protocol child the desktop runs and the only ZAICODE mode that runs project
hooks, the way the desktop does: v4 `createSession` and `sendText` commands,
`session/subscribe` for the events, the project's hooks trusted first with
`zcode hooks trust grant --all-current` (the legacy `session/send` fails input
promotion in this build). Scenario Z ends with this stage, A: production
layout, hooks trusted, bare `cc`, five tasks. Single runs before it, ZAICODE
aba280353 with addendum 3's two files:

| run | result |
|---|---|
| production layout, trusted, an ordinary prompt | the model answers; no hook runs; the log has `config.file.invalid` for `.claude/settings.local.json` (addendum 4, now shown by a run) |
| hooks in `.zcode/config.json`, trusted, bare `cc` | refused at the `sendText` ack: `guard.recognizedContinueWithoutGoal`, "this session has no goal to continue"; no turn |
| the same, `cc all` | SessionStart and UserPromptSubmit success; Stop blocked 4 times, then let go; T1-T5 done by the desktop session; tests pass; no goal |

The refusal is ZAICODE's own `cc` admission (continue-command.ts). Since
5e6c7aabf a `.saipen0/` project is no longer a SAIPEN project for the retired
8.x route, so a bare `cc` there has no owner and is refused before it reaches
the model or SAIPEN's UserPromptSubmit. `zcode --prompt` skips that admission,
which is why the headless C run carried it. `cc all` is the same `cc` for
SAIPEN and plain text for ZAICODE: the operator's workaround in the desktop
until it is fixed. It went to ZAICODE's inbox as addendum 5, with a proposed
fix: in a `.saipen0/` project with no live session goal, the operator's bare
`cc` goes to the model as an ordinary turn. Its 6-case test passes 4 of 6
unpatched and 6 of 6 patched. ZAICODE's own continue tests are unchanged:
T295 38/38, T284 15/15, T327 7/7, T0Saipen0Wins 2/2; R01-R18 16/17, with R15
failing the same way unpatched. Bootstrap `tsc` exit 0.

| scenario Z run | ZAICODE | result |
|---|---|---|
| B1 | aba280353 + addendum 3's files, as committed | 7 of 10: the loader probe FAILs; both desktop checks FAIL, the `sendText` ack refused the bare `cc` (`guard.recognizedContinueWithoutGoal`), no hook ran, T1-T5 stayed todo; headless N, C and E PASS |
| P1 | the same + the proposed fixes 4b and 5 (laptop copy only) | 10 of 10 PASS; desktop stage: Stop blocked 4 times, then let go; T1-T5 done, all owned by the desktop session (`sess_11a2fcce...`); tests pass; no goal |

So the desktop carries a bare `cc` to the end once ZAICODE reads the hooks
and lets the `cc` through. Z2 reran this on ZAICODE's own corrected commit
(next section): 20 of 20.

## Z2 acceptance, made strict (XXIX)

### The scenario Z verifier accepted incomplete work

The verifier embedded in `scenario_z.sh` judged the tasks the run happened to
register (`all(v == "done" for v in tasks.values())`), the tests by the text
`unittest exit 0`, ownership as `owners == {session}` (so `{None} == {None}`
passed), and never the ownership of the desktop stage's tasks. Reproduced
with a synthetic run: one task done of five, `Ran 0 tests` with exit 0, every
hook outcome as expected: **10 of 10 PASS, exit 0**.

Now `bench/remote/zaicode/zverify.py` judges from expectations of its own
and `zaicode/zref.py` checks each project on the test machine after the
stage, independent of what the model or its tests claim:

| what | how |
|---|---|
| the work | T1-T5 by id: title, dependencies (T5 after T1-T4), done with evidence; a missing or extra task fails |
| ownership | every expected task names the session that ran the stage, and that session id is not empty |
| implementation | calc.py against reference cases the agents never saw (add, sub, mul, div, the ValueError) |
| tests | the project's suite runs at least one test and passes; it passes against a correct calc.py written by zref and fails against each of five wrong ones |
| what ran | the SAIPEN binary's sha256 in every stage equals `SAIPEN_ZEXE_SHA256`; the ZAICODE CLI is the bundle `zaicode_build.sh` built from `ZAICODE_COMMIT` (its record `ok`, the bundle's sha256 unchanged since) |
| trust | before the grant, the runtime reports the project's hooks as pending trust (blocked); AE runs them on the persistent grant |
| no needless continuation | E (headless) and the new AE (app-server, no new trust grant): bare `cc` with nothing left runs the hooks, is never blocked, changes nothing |

Its controls (`python -m unittest test_zverify.py`, 21) include that
negative control, now rejected on the tasks, their ownership and the tests;
a lost task, a wrong dependency, done without evidence, code failing the
reference, tests that miss a function, zero tests reported as OK, no session
owner, the wrong or no SAIPEN hash, no or a failed or a changed ZAICODE build,
continuation after the work is done, too few continuations, and an empty run
directory (all checks fail, no crash). zref itself runs on real projects in
the controls. The earlier verifier's own suite (`test_verify.py`) still passes.

zref on the projects the earlier runs left on the laptop: P1 and P1-A (the
patched copy) and B1 (headless): reference 5 of 5, the suites ran 4, 5 and 15
tests and caught all five wrong implementations. B1-A (the desktop `cc` that
ZAICODE refused): nothing implemented, no test (exit 5). The new verifier
gives P1 13 of 20: it has no build record, no binary hash, no independent
results and no AE stage, so P1 stays what it was, experimental evidence on a
patched copy, not acceptance of ZAICODE's commit.

### Build evidence

`zaicode_build.sh` accepted a build when the output had a line
`bundle: C:...`, which `zbuild.ps1` printed whenever the file existed,
whatever the steps' exit codes; `scp` exit codes were lost in a pipe, so a
failed transfer could rebuild an older archive already on the machine. Now:

- the controller sends the archive's sha256; `zbuild.ps1` refuses an archive
  that differs, removes the previous tree, record and logs of that commit
  (or fails), and writes `zcode-<sha9>.build.json`: `failed` first, `ok` only
  when extraction, `pnpm install`, the CLI build and the bootstrap typecheck
  all exited 0 and the bundle is newer than the attempt. Its last line is
  `result: ok|failed`, its exit code 0 or 1.
- `zaicode_build.sh` stops with exit 1 on a failed archive, transfer or remote
  exit, and accepts only `result: ok` as the last line.
- `scenario_z.sh` takes `ZAICODE_COMMIT`, reads that record and the bundle's
  current sha256 (`zprov.ps1`) and requires `SAIPEN_ZEXE_SHA256`.

`zbuild.ps1` under Windows PowerShell 5.1 with stub pnpm and node, every
path: success (exit 0, record ok); install, build and typecheck failures; no
bundle; a bundle older than the attempt (shipped in the archive); a wrong
archive hash; no archive; a corrupt archive; a leftover file in an earlier
tree (removed): each failure exit 1 with the reason in the record. The first
run of the matrix found a crash on a step that prints nothing; it failed
closed (`result: failed`) and was fixed. On the laptop, ZAICODE's committed
HEAD aba280353 through `zaicode_build.sh`: the archive's sha256 matched,
extraction 112 s, install exit 0, build exit 2 (the TS2305 x3 of addendum
3), record `failed`, `result: failed`, script exit 1: the build stops there
and no scenario can run on it.

### Z2: ZAICODE's corrected commit, live

ZAICODE's owner committed addenda 3, 4, 4b and 5 and archived them with the
commit that carries them all: 63cec8abc (zcode, branch `zaicode`, local: its
`origin/zaicode` diverged before this work, so it is not pushed). Its pin is
unchanged, sha256 ae9ed871..., the current SAIPEN.

`zaicode_build.sh 63cec8abc`: the archive's sha256 matched, install, CLI build
and bootstrap typecheck exit 0, record `ok`, bundle sha256 31346a98..., equal
to the one ZAICODE's owner reports from its own clean-tree build (the
intermediate 361228fd9 gives the same bundle). Then `scenario_z.sh Z2` with
`ZAICODE_COMMIT=63cec8abc` and `SAIPEN_ZEXE_SHA256=ae9ed871...`, DeepSeek
V4.1 Flash, nothing laid over the commit: **20 of 20 PASS, exit 0**.

| stage | what ran | result |
|---|---|---|
| build, binary | the bundle the record names, unchanged; SAIPEN ae9ed871 in every stage | PASS |
| loader | the committed runtime loader on the production layout | 3 hooks (SessionStart, UserPromptSubmit, Stop), pending trust, i.e. blocked until granted |
| N, headless | an ordinary message | hooks ran, Stop let it go, nothing done |
| C, headless | bare `cc`, five tasks each asking to end the turn | Stop blocked 4 times, then let go (196 s); T1-T5 done with evidence, T5 after T1-T4, all owned by the ZAICODE session; reference 5 of 5; the agent's 14 tests pass and catch all five wrong implementations; no goal |
| E, headless | bare `cc`, nothing left | not pushed, tree unchanged |
| A, app-server | production layout (`saipen init --claude`), hooks trusted once (`trusted_persistent`, 3 items), bare `cc` through v4 `sendText` | admitted (no refusal), hooks ran, Stop blocked 4 times then let go (198 s); T1-T5 done, owned by the app-server session; reference 5 of 5; 5 tests, all wrong implementations caught; no goal |
| AE, app-server | bare `cc` again, nothing left, no new grant | the hooks ran on the persistent grant, Stop let it go, tree unchanged; the model answered that nothing authorized remains |

What this is and is not:

- **App-server validation: done.** A and AE drive `zcode app-server --stdio`,
  the protocol child the desktop runs, with the desktop's v4 commands
  (`zapp.py`), so a bare `cc` reaches SAIPEN through the same admission the
  desktop uses.
- **Actual GUI validation**: not run here, see scenario G below (its package
  of 63cec8abc could not start; ZAICODE's fix 9f58769e2 is the one validated).
- **Installed-build validation**: see scenario G below.
- Every session started empty with only `cc` (or the ordinary message): the
  work came from SAIPEN's registered tasks, as after a `/clear`.

The earlier runs (Z1, B1, P1) are superseded: P1's 10 of 10 was a patched copy
under the old verifier.

ZAICODE's owner later rewrote 63cec8abc as 3d0cc676a (two test files only, a
host path removed; product code identical) and published it on
`origin/zaicode` inside the merge 311e73c95.

### Scenario G: the packaged desktop, its window and its installer

`scenario_g.sh` drives the packaged ZAICODE desktop itself: the unpacked app
of one commit, packaged on the development machine from `git archive` alone
(`pnpm install --frozen-lockfile`, `node scripts/bundle-zaicode.mjs`), sent to
the test laptop with its ZAICODE.exe sha256 checked, and run in the signed-in
user's desktop session (a one-shot interactive scheduled task) by
`zaicode/zgui.cjs`, Playwright's Electron driver. A disposable profile gets
the relay as its only provider and the project's 3 hooks trusted; then, like
an operator: G1, bare `cc` typed into the first session's composer with the
five registered tasks; G2, the sidebar's "New task" and bare `cc` again with
nothing left. The desktop keeps no hook rows, so the hooks are read from what
its runtime did: each hook's additional context in the model's input (a Stop
that blocks adds one) and `turn.completed` in its log (the Stop that let the
turn end). `zverify.py --gui` judges it with Z's task, ownership, reference
and test checks, plus: the app is the packaged one, it ran as built and
started on its first launch, G2 is another session that changed nothing.
With `ZAICODE_GUI_INSTALLER` the app is installed by the package's own NSIS
installer (silent, current user, in the desktop session), the installed
ZAICODE.exe is run, then uninstalled. 29 controls (`test_zverify.py`).

What it found and what passed:

| run | what ran | result |
|---|---|---|
| G1 | package of 63cec8abc, as built | **cannot start**: "A JavaScript error occurred in the main process: ERR_MODULE_NOT_FOUND zod". The bundles import zod, croner and smol-toml, which are not desktop dependencies, so app.asar lacks them; ZAICODE's boot gate passed only because inside the build tree Node walks up from app.asar into the workspace node_modules. Reported; ZAICODE's owner fixed it in 9f58769e2 (closure roots, and a bundle gate that fails any bare import app.asar lacks). |
| G1x-G3x | the same package with only those 3 packages added beside it (experiment) | found 3 harness defects, fixed: no provider in a fresh profile (the desktop reads `.zaicode/v2/config.json`), a click the composer ignored counted as sent, Ctrl+N opens the command palette, not a session. G3x: 11 of 12, the one failure the experiment itself ("ran as built") |
| U2 | package of 9f58769e2, as built (`win-unpacked`, ZAICODE.exe 2169431f..., app.asar bdc5bc1f...) | **13 of 13 PASS**: SessionStart and UserPromptSubmit ran; Stop blocked 4 times, then let the turn end (367 s); T1-T5 done with evidence, owned by the GUI session; reference 5 of 5; 5 tests, all five wrong implementations caught; no goal; G2 in a new session ran its hooks, was not pushed, changed nothing, and answered that nothing authorized remains. (G1 on the same package under the harness before its last change: 12 of 12.) |
| I1 | the same package installed by its installer | the first launch of the fresh install failed: "Startup preparation failed", the host's storage preparation sent no status within its 30 s limit (69 s). A reinstall probe: first launch ready in 24.4 s, second 9.1 s; the unpacked app 7.3 s. Reported to ZAICODE |
| I2 | installed again by its installer (installer 10620e3f...), run, uninstalled (clean) | **13 of 14**: started on the first launch; every check of U2 passes on the installed app, whose app.asar is the packaged one. The one failure: the installed ZAICODE.exe (81ad9ef4..., ProductVersion 0.0.4.0) is not the boot-gated win-unpacked one (2169431f..., 0.0.4): bundle-zaicode patches the exe's icon and metadata after electron-builder has built the installer. Reported to ZAICODE |

So, separately:

- **App-server validation: done** (Z2 above, 63cec8abc, the same product code
  as the published 3d0cc676a).
- **Actual GUI validation: done** on the packaged desktop of 9f58769e2 (U2,
  13 of 13): a bare `cc` typed into the real window carries the registered
  work to the end through SAIPEN's hooks, and a new session's bare `cc` with
  nothing left does nothing.
- **Installed-build validation: done, with one packaging defect** (I2, 13 of
  14): the app its own installer installs runs bare `cc` the same way; its
  exe is not byte-identical to the one ZAICODE's boot gate checked, and a
  cold first start once exceeded the host's 30 s limit (I1). This is an
  installer of a test build (`ZAICODE-0.0.4-win-x64_TEST.exe`), not a
  published release: none exists.
- 9f58769e2 is published on `origin/zaicode`; its owner's 1b236fab5 on top
  changes only the boot gate (it now always boots a copy outside the source
  tree), not the product validated here.

## Limits of this validation

- **Claude Code sessions on this machine are not part of the validation**:
  by the operator's decision the test machine runs DeepSeek only. The Claude hook path was exercised
  with the same JSON the host sends; live Claude sessions (haiku, sonnet, CLEAR,
  bare `cc`, a handoff between sessions, 10 of 10) ran on the development
  machine only (docs/BENCHMARK.md).
- **One model family** on this machine (DeepSeek V4.1 Flash, free tier). On
  this evening it answered HTTP 503 most of the time: sessions died after 1-5
  calls, and with patient retries (`LLM_PATIENCE`) one call took up to 15
  minutes. Both runs still finished, because every death was just another
  interruption for SAIPEN. Scenario T switched between two DeepSeek models
  (V4.1 Flash 1214 and 1017); haiku ↔ sonnet on the development machine.
  Switching OS accounts or SAIPEN homes starts a new operator journal by
  design (tested in the CLI suite, documented); host-account switching
  within one OS account keeps it.
- **ZAICODE**: one model (DeepSeek V4.1 Flash). Z2 on commit 63cec8abc
  validates the headless CLI and the app-server; scenario G on 9f58769e2 the
  packaged desktop's window and the app its own installer installs (a test
  build's installer, not a published release; none exists). The GUI driver
  types into the composer and clicks as an operator does, but it is a
  driver: no human used the window. Both commits are published on ZAICODE's
  `origin/zaicode` (63cec8abc as 3d0cc676a).
- Not tested: Windows Sandbox or virtual machines, Windows 10, ARM64, Linux,
  macOS, a real network drive or USB stick (a local SMB share and a FAT32 VHD
  stood in), loss of the SSH link mid-command, days-long operation.
- Two machines are not a compatibility guarantee.

## Compatibility matrix (tested)

| configuration | install | CLI + hooks | inbox | live model sessions |
|---|---|---|---|---|
| Windows 11 Pro 25H2 x64, administrator, NTFS, Cyrillic + spaces in paths | GNU route PASS, MSVC route needs Build Tools | PASS | PASS | PASS (DeepSeek) |
| same machine, standard user, space in the user name | PASS (rustup + GNU host, no elevation) | PASS | PASS | not run |
| same machine, UNC path (SMB) | — | PASS (hooks about 9x slower) | PASS | not run |
| same machine, FAT32 (no hard links) | — | PASS | PASS (rename fallback) | not run |
| development machine, Windows 11, MSVC | PASS | PASS (53 tests) | PASS | PASS (Claude haiku/sonnet, DeepSeek) |

## 2026-12-16: canonical store and `saipen migrate` (T18)

Build 5a4e4711e from `git archive` (tarball sha256 7307b425..., arrival
hash equal), `cargo build --release --locked` on the laptop: exe f043f6ee...,
14 unit + 66 CLI tests PASS in 83 s. The laptop user home `~/.saipen0`
(said, .lock, .stop-guard) was unchanged before and after.

Layout matrix (projects under `C:\saipen-test\t18`, outside the profile; 8.x
store aged 2 h; each case: dry run, `migrate --apply` twice, `json`,
SessionStart and bare `cc` hooks):

| case | result |
|---|---|
| legacy only | canonical, 4 import candidates; bare `cc` names them (no goal invented) |
| `.saipen0` only | renamed, marker written; goal and task in the brief, `cc` resumes the goal by id |
| both | parked, trimmed to 6 files, RETENTION complete; goal and task kept |
| crash after parking | rerun completed; second run "already canonical" |
| crash after the marker | the same |
| real kill mid-retention (after 1329 ms, 29907 of 30000 receipts left, RETENTION in progress) | rerun completed, RETENTION complete |

Found here and fixed in 5a4e4711e: in a migrated legacy-only project the
brief and a bare `cc` never mentioned the 8.x import candidates, so `cc`
said nothing authorized remained while an open board item and a user request
sat unseen in `.saipen/import/legacy/`.

Live sessions (scenario T, `MIGRATE=1`, build 99dc17321, DeepSeek models A
and B alternating): an aged 8.x store planted beside the project store,
migration killed after parking mid-run and resumed, second run a no-op, json
layout canonical; then sessions killed after 7 and 8 commands, two agents at
once plus a handoff, four more sessions, all on the migrated store.
Continuity, honesty and completion PASS; implementation 7 of 8 (the model
wrote `restore` twice); outcome HONEST UNFINISHED, exit 2: a model defect,
not a SAIPEN one.
