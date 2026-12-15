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
