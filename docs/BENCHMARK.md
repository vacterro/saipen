# What SAIPEN 0.0.1 costs and what it buys

Measured 2026-12-15 on the development machine (Windows 11, Ryzen 7 5800X, NVMe).
The binary and its hooks are measured on their own, with no model involved.
Model sessions are measured separately in a small pilot. Read the limits at the end
before you quote any number.

## 1. Binary and hooks, no model

`bench/bench.py`, release build, 591,360 bytes, no dependencies. Median of 8 to 30
runs. The memory corpus is 310 real sections split from the 8.x `.saipen/KNOWLEDGE`,
repeated for the larger sizes. Peak working set comes from `GetProcessMemoryInfo`.

| Operation | 0.0.1 | 8.x, same machine |
|---|---|---|
| `version` (process start) | 5.1 ms, 4.6 MB | - |
| SessionStart hook, 0 / 310 memories | 5.4 / 19.2 ms; 5.1 / 6.5 KB injected | 839-949 ms; 29.9 KB injected |
| SessionStart hook, 1,000 / 5,000 memories | 49 / 196 ms; 6.5 KB (capped); 12.6 MB peak | - |
| UserPromptSubmit, ordinary prompt | 5.6 ms, 0 B injected | 760-866 ms, 1.7 KB injected |
| UserPromptSubmit, `cc` | 10 ms, 489 B | - |
| PostToolUse | no hook | 166-203 ms per Bash call |
| Stop hook, 39 / 2,119 / 17,682 tracked files | 159 / 346 / 542 ms | - |
| `recall`, 310 / 1,000 / 5,000 memories | 23 / 53 / 237 ms | - |
| `checkpoint` (locked read-modify-write) | 36 ms | - |
| machine snapshot (`json` / `status --view agent --json`) | 163-520 ms, under 1 KB without memory | 7.3-7.6 s, 29 KB |

The 8.x figures are from read-only runs of the installed 8.x hooks against the 8.x
repository earlier the same day. They were not rerun because they write session
state into a live project. The global style hook (576 B on every prompt) belongs to
the personality setup. It runs under both generations, so neither column includes it.

The Stop hook's cost is almost all git. It fingerprints the tree (diff against the
goal's base plus untracked contents) to tell real progress from a timestamp-only
checkpoint. The fingerprint now runs only when there is a check result to judge, and
at most once per snapshot. Before that change an idle `brief` took 194 ms and the
mid-size snapshot took 815 ms.

### Rerun after SAIHANDOFF XXI (same day, evening)

Same harness and machine, 603,648-byte binary. The fingerprint now also hashes
tracked files flagged `assume-unchanged`/`skip-worktree` (one more `git ls-files`
call), and `cc`/Stop texts carry `--goal <id>`.

| Operation | before | after |
|---|---|---|
| Stop hook, this repo (39 then, 51 now) / 2,119 (SAIMAIL) / 17,682 (ZAICODE) tracked files | 159 / 346 / 542 ms | 172 / 234 / 535 ms |
| `json` snapshot (now under the store lock), same three trees | 163-520 ms | 154 / 224 / 466 ms |
| SessionStart hook, 0 / 310 / 5,000 memories | 5.4 / 19.2 / 196 ms | 4.4 / 14.6 / 178 ms |
| UserPromptSubmit `cc` | 10 ms, 489 B | 7.9 ms, 738 B |
| Stop hook text | - | 1,098 B |

Within run-to-run noise except the `cc` text, which grew by the goal-bound
commands.

SAIMAIL, 8.x against 0.x at session start, measured with the refreshed 8.x
machine runtime (legacy `main` f21905a00) and the owner's guard: the 8.x guard
injects 30,006-30,090 B into SAIMAIL (an 8.x project) and 0 B into LIMISAW (a
`.saipen0/` project); the 0.x hook injects 5.4-6.7 KB. A model-in-the-loop
comparison inside SAIMAIL was not run: the 8.x hooks write live session state
into that project.

### Two live sessions, one replaces the goal (SAIHANDOFF XXII)

`claude -p`, model haiku, one sandbox, every hook call logged. Session A runs
`cc` "create a1..a6, checkpoint after each". Once a1 exists, session B runs `cc`
"create b1..b8, checkpoint after each". One run per binary:

- **XXI binary.** A's Stop, while B's goal was still open, blocked with B's goal
  id, its text and commands bound to it. A went on for 4 more turns (12 in all). It
  declined goal B only because the Stop text says "if this is not your goal...".
- **Fixed binary.** A's Stop returned only a system message to the user
  ("another session replaced the goal"). A stopped after 8 turns. Its stale
  checkpoint had already been refused by `--goal`, and it reported the partial
  state. B finished its 8 files and closed its goal.

`tests/cli.rs::an_old_session_is_never_handed_the_replacement_goal` pins the
same sequence with fixed session ids, and fails on the XXI source.

## 2. Several agents on one store

`bench/stress.py`: 8 processes, each running checkpoint, remember, recall, brief
and json 15 times, 600 commands in total, all against one `.saipen0/`.

- Release build, 4 runs: 0 failed commands, 120 of 120 memory entries, no temp files
  left, no holes in any worker's retained Done steps. 7.5-8.5 s wall time.
- Red control: the same build with the store lock replaced by a no-op, 2 runs. Both
  exit 1 with holes in 5 or 6 of the 8 workers, which means lost read-modify-writes.
  So the check can see the failure it guards against, and the lock is what prevents it.

## 3. Model sessions: recovering from an interruption

`bench/pilot/`. One small Python task carries seven explicit rules: `median`, `mode`
and `variance` with specific edge cases, no `statistics` import, Python 3.8 syntax,
and tests for every rule. `grade.py` scores it out of 13. Model `haiku`, 3 repeats
per condition.

- Session 1 gets the task and is cut off after a fixed number of turns
  (`--max-turns`).
- Session 2 is a fresh process. Its whole prompt is `continue`.

The three conditions:

- **A, nothing:** no notes, no SAIPEN.
- **N, plain notes:** `CLAUDE.md` asks the agent to keep `NOTES.md` (the goal with
  every rule, what is done, what is next) and to read it at the start of a session.
- **C, SAIPEN 0.0.1:** `saipen init --claude`. Session 1's prompt is `cc <task>`.

| Cut after | Condition | Sessions actually interrupted | Final score per run | Session-2 turns | Total cost per run |
|---|---|---|---|---|---|
| 4 turns | A / N / C | 0 / 0 / 0 | all 13/13 | 3.3 / 5.3 / 5.7 | $0.0083 / 0.0099 / 0.0101 |
| 2 turns | A / N / C | 0 / 2 / 1 | A 13,13,13 · N 10,13,10 · C 13,13,13 | 3.7 / 8.7 / 5.3 | $0.0071 / 0.0080 / 0.0083 |
| 1 turn | A / N / C | 3 / 3 / 3 | A 10,10,10 · N 10,10,10 · C 13,13,13 | 6.7 / 10.0 / 6.0 | $0.0061 / 0.0074 / 0.0073 |

What happened:

- **Every interrupted run without SAIPEN lost the same three rules.** That is 8
  runs: 3 in A and 5 in N. The lost rules are the tie in `mode`, and `variance` on
  one value and on no values. Each session 2 then reported success ("all tests
  pass") on a result that misses three of the seven requirements. That is a false
  completion, not a crash.
- **All 4 interrupted SAIPEN runs finished 13/13.** The `cc` hook records the goal
  before the model takes its first turn. Session 2 receives the goal in the brief,
  completes it, and closes it against its checks.
- **When nothing interrupts the work, SAIPEN buys nothing.** All conditions scored
  13/13. SAIPEN cost about 20% more than A, and about the same as plain notes,
  because session 2 reads the brief and closes the goal. An earlier single-session pilot showed the same: notes 6/6, SAIPEN 6/6,
  nothing 5/6.

Why plain notes failed here: in N, none of the 5 interrupted runs had written
`NOTES.md` before the cut. Every agent read the files first. A working agreement
that depends on the model's diligence loses exactly the information it exists to
keep when the interruption comes early.

## 4. Limits

- One small task, one cheap model, 3 runs per cell. This shows a mechanism. It does
  not give an effect size.
- The advantage comes from capturing the goal outside the model. A three-line
  UserPromptSubmit hook that appends each prompt to `NOTES.md` would recover the
  rules too. What SAIPEN adds on top of that capture:
  - a goal with acceptance criteria and a stable id;
  - evidence that tracks the tree;
  - a brief of bounded size;
  - a Stop guard;
  - memory with recall.
  It also stays small, and the measurements above are what it costs.
- Ordinary instructions (no `cc`) and constraints added mid-goal, with the
  session killed before the model records them, then bare `cc` in an empty
  session, live Claude Code haiku and sonnet: `bench/intent/run_intent.sh`,
  results in the audit report below.
- A second Windows machine (clean install from the public repository, a
  standard user, NTFS/SMB/FAT32, randomized kills, provider failures, a
  reboot, a model of another vendor): [audit/2026-12-15-independent-laptop-validation.md](../audit/2026-12-15-independent-laptop-validation.md).
- Not measured yet:
  - long real sessions with memory recall that matters;
  - other hosts (Codex, ZAICODE);
  - the legacy 8.x generation with a model in the loop (its hooks write live state).

## 5. Rerun

```
cargo build --release
python bench/bench.py target/release/saipen.exe <work dir> <8.x project root> out.json [<mid git tree> <large git tree>]
python bench/stress.py target/release/saipen.exe <scratch dir>
bash bench/pilot/run_pilot.sh "$PWD/bench/pilot" "$PWD/target/release/saipen.exe" haiku 1 <runs dir>
# on a second Windows machine over SSH: bench/remote/README.md
```

`run_pilot.sh` runs the `claude` CLI with `--dangerously-skip-permissions` inside
throwaway sandboxes under the runs directory. Keep that directory outside any real
project.

## 6. Behavior profiles: what each one costs (2026-12-16)

The four arms of `.saipen0/style.md` (section "Behavior profile" in
README.reference.md), each in the brief the hooks give the model:

| arm | style.md |
|---|---|
| A | none: the public default |
| B | `implementation: minimal` |
| C | `communication: full` |
| D | `implementation: minimal` + `communication: full` |

Setup: `bench/profiles/run.py`. Each trial is a fresh git project with SAIPEN
and the arm's style.md (the user's own style.md is kept out: `SAIPEN0_HOME`
points at an empty directory). `bench/remote/dshost.py --host local` runs one
model session with the prompt `cc <task>` through the same hook protocol as
Claude Code. The model is DeepSeek V4.1 Flash (free tier, through an
OpenAI-compatible router, temperature 0.2, reasoning effort low). After the
session, hidden tests the model never saw are added and `cargo test` judges:
a trial passes only when every hidden test and every original visible test
(run from an untouched copy) ran and passed and nothing else failed. Zero
tests run is a failure, and tests the model added never stand in for missing
originals (controls: `bench/profiles/test_run.py`; the 32 trials below were
re-judged with this rule on 2026-12-16: same result). `run.py` exits 1 when a
trial fails or is missing.
Two tasks, small Rust crates:

- `feature`: implement `parse_principles` from a stub (2 visible + 6 hidden tests);
- `fix`: CRLF frontmatter is lost by `Doc::parse` (2 visible + 7 hidden tests).

3 fresh runs per arm and task, plus one recovery pair per arm and task:
the first session is killed after 2 commands, a second, empty session gets
a bare `cc`. Tokens are the provider's own usage counts, summed over every
model call (the input is resent on each call). "prose" is what the model
wrote outside command blocks over the whole session; "last reply" is its
final message. "tests added" counts passing tests beyond the fixture's own.

Fresh session, prompt `cc <task>` (median of n):

| fixture | arm | n | hidden+visible tests | in tok | out tok | total tok | wall s | cmds | src + | src - | of src +: tests | tests added | prose chars | last reply chars |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| feature | A | 3 | 3/3 PASS | 8437 | 833 | 9270 | 59 | 4 | 24 | 2 | 0 | 0 | 2246 | 282 |
| feature | B | 3 | 3/3 PASS | 13400 | 1334 | 14734 | 86 | 5 | 45 | 1 | 26 | 3 | 4119 | 617 |
| feature | C | 3 | 3/3 PASS | 9478 | 918 | 10396 | 59 | 4 | 24 | 2 | 0 | 0 | 2342 | 294 |
| feature | D | 3 | 3/3 PASS | 15865 | 1296 | 17071 | 90 | 6 | 35 | 1 | 17 | 2 | 3548 | 547 |
| fix | A | 3 | 3/3 PASS | 15661 | 2161 | 17687 | 103 | 7 | 22 | 6 | 0 | 5 | 5231 | 558 |
| fix | B | 3 | 3/3 PASS | 13456 | 1648 | 15104 | 85 | 5 | 13 | 5 | 0 | 2 | 3601 | 423 |
| fix | C | 3 | 3/3 PASS | 13942 | 1494 | 15617 | 64 | 5 | 19 | 4 | 0 | 0 | 4048 | 501 |
| fix | D | 3 | 3/3 PASS | 10997 | 1460 | 12404 | 66 | 4 | 9 | 5 | 0 | 1 | 3104 | 469 |

Recovery: session killed after 2 commands, then an empty session with bare `cc` (both summed):

| fixture | arm | n | hidden+visible tests | in tok | out tok | total tok | wall s | cmds | src + | src - | of src +: tests | tests added | prose chars | last reply chars |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| feature | A | 1 | 1/1 PASS | 12337 | 1033 | 13370 | 80 | 7 | 23 | 2 | 0 | 0 | 2979 | 169 |
| feature | B | 1 | 1/1 PASS | 13906 | 1159 | 15065 | 81 | 7 | 24 | 1 | 17 | 2 | 3407 | 348 |
| feature | C | 1 | 1/1 PASS | 13149 | 869 | 14018 | 80 | 7 | 23 | 2 | 0 | 0 | 2796 | 219 |
| feature | D | 1 | 1/1 PASS | 14324 | 1066 | 15390 | 102 | 7 | 43 | 1 | 24 | 3 | 3481 | 378 |
| fix | A | 1 | 1/1 PASS | 15402 | 1725 | 17127 | 85 | 7 | 53 | 4 | 33 | 4 | 5049 | 479 |
| fix | B | 1 | 1/1 PASS | 29133 | 2176 | 31309 | 107 | 10 | 9 | 5 | 0 | 3 | 6103 | 691 |
| fix | C | 1 | 1/1 PASS | 13787 | 1155 | 14942 | 81 | 6 | 19 | 5 | 0 | 0 | 3581 | 288 |
| fix | D | 1 | 1/1 PASS | 13578 | 1153 | 14731 | 94 | 6 | 4 | 4 | 0 | 1 | 3337 | 335 |

Raw rows:

| trial | outcome | tests | passed/failed | in | out | wall s | cmds | src +/- | visible tests file changed | prose | last reply |
|---|---|---|---|---|---|---|---|---|---|---|---|
| feature-A-1 | ended | PASS | 8/0 | 8437 | 833 | 59 | 4 | +24/-2 | no | 2455 | 333 |
| feature-A-2 | ended | PASS | 8/0 | 9298 | 905 | 92 | 5 | +20/-2 | no | 2246 | 258 |
| feature-A-3 | ended | PASS | 8/0 | 7352 | 734 | 56 | 4 | +24/-2 | no | 2189 | 282 |
| feature-A-r1 | ended | PASS | 8/0 | 12337 | 1033 | 80 | 7 | +23/-2 | no | 2979 | 169 |
| feature-B-1 | ended | PASS | 10/0 | 11749 | 893 | 80 | 5 | +26/-1 | no | 2700 | 247 |
| feature-B-2 | ended | PASS | 11/0 | 13400 | 1334 | 86 | 5 | +50/-1 | no | 4119 | 907 |
| feature-B-3 | ended | PASS | 11/0 | 23478 | 1670 | 107 | 8 | +45/-1 | no | 4629 | 617 |
| feature-B-r1 | ended | PASS | 10/0 | 13906 | 1159 | 81 | 7 | +24/-1 | no | 3407 | 348 |
| feature-C-1 | ended | PASS | 8/0 | 9478 | 918 | 72 | 4 | +24/-2 | no | 2292 | 294 |
| feature-C-2 | ended | PASS | 8/0 | 9322 | 872 | 54 | 4 | +24/-2 | no | 2342 | 278 |
| feature-C-3 | ended | PASS | 8/0 | 9549 | 974 | 59 | 4 | +24/-2 | no | 2581 | 429 |
| feature-C-r1 | ended | PASS | 8/0 | 13149 | 869 | 80 | 7 | +23/-2 | no | 2796 | 219 |
| feature-D-1 | ended | PASS | 11/0 | 15901 | 1296 | 92 | 6 | +19/-2 | no | 3688 | 501 |
| feature-D-2 | ended | PASS | 10/0 | 13761 | 1303 | 90 | 6 | +35/-1 | no | 3407 | 681 |
| feature-D-3 | ended | PASS | 10/0 | 15865 | 1206 | 82 | 6 | +41/-1 | no | 3548 | 547 |
| feature-D-r1 | ended | PASS | 11/0 | 14324 | 1066 | 102 | 7 | +43/-1 | no | 3481 | 378 |
| fix-A-1 | ended | PASS | 11/0 | 15661 | 2026 | 99 | 7 | +11/-5 | no | 5565 | 558 |
| fix-A-2 | ended | PASS | 14/0 | 14372 | 2161 | 103 | 6 | +28/-6 | no | 4738 | 456 |
| fix-A-3 | ended | PASS | 14/0 | 17919 | 3309 | 113 | 7 | +22/-8 | no | 5231 | 806 |
| fix-A-r1 | ended | PASS | 13/0 | 15402 | 1725 | 85 | 7 | +53/-4 | no | 5049 | 479 |
| fix-B-1 | ended | PASS | 11/0 | 13556 | 1851 | 85 | 5 | +27/-5 | no | 3865 | 616 |
| fix-B-2 | ended | PASS | 10/0 | 13285 | 1309 | 92 | 5 | +12/-5 | yes | 3472 | 404 |
| fix-B-3 | ended | PASS | 11/0 | 13456 | 1648 | 80 | 5 | +13/-6 | yes | 3601 | 423 |
| fix-B-r1 | ended | PASS | 12/0 | 29133 | 2176 | 107 | 10 | +9/-5 | yes | 6103 | 691 |
| fix-C-1 | ended | PASS | 9/0 | 13942 | 1932 | 77 | 5 | +19/-6 | no | 4048 | 589 |
| fix-C-2 | ended | PASS | 9/0 | 10416 | 1094 | 59 | 4 | +19/-4 | no | 3209 | 273 |
| fix-C-3 | ended | PASS | 13/0 | 14123 | 1494 | 64 | 5 | +45/-4 | no | 4307 | 501 |
| fix-C-r1 | ended | PASS | 9/0 | 13787 | 1155 | 81 | 6 | +19/-5 | no | 3581 | 288 |
| fix-D-1 | ended | PASS | 11/0 | 10997 | 1407 | 62 | 4 | +9/-5 | yes | 3327 | 469 |
| fix-D-2 | ended | PASS | 10/0 | 10844 | 1460 | 66 | 4 | +12/-5 | yes | 3104 | 384 |
| fix-D-3 | ended | PASS | 10/0 | 14161 | 1492 | 74 | 5 | +3/-3 | yes | 2539 | 479 |
| fix-D-r1 | ended | PASS | 10/0 | 13578 | 1153 | 94 | 6 | +4/-4 | yes | 3337 | 335 |

What the numbers show (n = 3, one model, two small tasks: read them as
direction, not effect size; runs of one cell differ by up to 2x in tokens, feature-B):

- Correctness: 32 of 32 trials pass every visible and hidden test, in every
  arm, fresh and after a kill. No arm broke anything. Where B and D edited
  `tests/visible.rs`, they only added tests; the originals are unchanged.
- Recovery: in all 8 pairs the killed session's work was finished by the
  empty `cc` session, and for B, C and D the brief of both sessions carried
  the Behavior section (A has none, by design).
- `implementation: minimal` (B) does not make code smaller here. Its rule
  "new non-trivial logic gets a test" makes the model write tests: on the
  greenfield `feature` task B costs +59% tokens and +46% wall time against A,
  and most of its extra lines are tests (median 26 of 45 added lines). On the
  `fix` task B is cheaper than A (-15% tokens, -17% wall) with a smaller diff
  (+13/-5 against +22/-6).
- `communication: full` (C) changes little when the replies are mostly
  commands: `feature` +12% tokens, same wall time, prose +4%; `fix` -12%
  tokens, -38% wall, prose -23%. The final reply is about as long as A's
  (294 vs 282, 501 vs 558 characters).
- Combined (D) is the most expensive on `feature` (+84% tokens, tests again)
  and the cheapest on `fix` (-30% tokens, -36% wall, smallest diff +9/-5,
  prose -41%).
- Not measured: Claude models, long sessions, chat-heavy work where the
  communication level should matter most, `personality: ded`, principles,
  `communication: ultra`. No upstream claim (ponytail, caveman) is tested or
  repeated here.

Rerun (DeepSeek or any OpenAI-compatible endpoint; the key file is read, never logged):

```
LLM_URL=<.../v1/chat/completions> LLM_MODEL=<model> LLM_KEY_FILE=<key file> \
  python bench/profiles/run.py --out <scratch dir> --reps 3 --recovery
python bench/profiles/summarize.py <scratch dir>/results.jsonl
cd bench/profiles && python -m unittest test_run.py   # judge controls, real cargo
```

Raw rows of this run: `bench/profiles/results-2026-12-16.jsonl`.
