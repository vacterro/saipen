# Live tests on a second Windows machine

The harness behind [audit/2026-12-15-independent-laptop-validation.md](../../audit/2026-12-15-independent-laptop-validation.md).
It drives a Windows test machine over OpenSSH from a controller machine.

- `dshost.py`: a minimal agent host. A model behind an OpenAI-compatible
  endpoint works on a project on the test machine and acts only through
  PowerShell commands. The host speaks Claude Code's hook protocol to SAIPEN
  (`saipen hook claude` with the same JSON on stdin), so SAIPEN sees ordinary
  sessions: SessionStart, UserPromptSubmit, Stop. `--kill-after N` ends a
  session after N commands with no Stop hook, like a killed process. No
  conversation is ever carried over: each session starts empty.
  `--host local` runs the same session on this machine, without SSH
  (`bench/profiles/run.py` uses it). The `done` line of its log holds the
  provider's token counts.
- `scenario_a.sh`: `cc <objective>`, then empty sessions with bare `cc`, killed
  at random points, a handoff arriving while a session works.
- `scenario_r.sh`: the same with a reboot of the test machine between sessions.
- `scenario_u.sh`: durable user intent. The objective comes as an ordinary
  message (no `cc`) in a session killed before the first model call
  (`--kill-at-start`), R7 (`added.txt`) the same way mid-goal, then bare `cc`;
  `fetch.py` copies the project back and `verify.py --added` judges it.
- `verify.py`: the independent check of the result (expected outcomes the
  agents never saw): `python -I verify.py <project copy> [--handoff] [--added] [--require continuity]`.
  The flags declare what the run gave the agents, so a lost handoff or a lost
  R7 fails instead of dropping its check.
  Continuity, implementation and honesty are reported apart; exit 1 for lost
  continuity or a false claim, 2 for honest unfinished work, 0 otherwise.
  `python -m unittest test_verify.py` runs its controls.
- `scenario_t.sh`: a project in parts kept as SAIPEN tasks (P1-P5, P4 after P2
  and P3, P5 impossible here), killed sessions, two agents at once, a handoff
  (P6) arriving while they work, then bare `cc` until nothing is actionable.
  `verify_tasks.py` judges it from expectations of its own: every part
  registered once, the required dependencies recorded by task id, blockers
  with a real reason, registered vs implemented vs completed told apart, no
  false completion. The scenario exits with the verifier's code.
- `scenario_c.sh`: bare `cc` with registered tasks and no goal, the model's
  turn ended by the host every 2 commands (`dshost.py --yield-every 2`): a
  session without `cc` must never be pushed into the tasks, the `cc` session
  must be carried by the Stop hook until every task is done and then let go,
  and a later `cc` with nothing left must end at once. Exit 0 only when all hold.
- `scenario_z.sh`: actual ZAICODE. A ZAICODE CLI built on the test machine
  runs headless sessions against a real model, reached through
  `llmproxy.py` on the controller and an ssh reverse tunnel (the key stays on
  the controller). Stages: ZAICODE's runtime loader sees the hooks
  `saipen init --claude` writes; an ordinary message is never pushed (N);
  bare `cc` with five tasks, each asking the model to end its turn, is carried
  past ZAICODE's old continuation cap until all are done (C); a later `cc`
  with nothing left changes nothing (E); the same five-task `cc` through
  ZAICODE's app-server, the desktop's protocol child and the only mode that
  runs project hooks, in the production layout with its hooks trusted (A),
  and a later `cc` there with nothing left and no new trust grant (AE). A and
  AE validate the app-server, not the desktop GUI and not an installed
  release.
  `zaicode/zverify.py` judges the run from expectations of its own: the five
  task ids, titles and dependencies zsetup.ps1 registers (a task the run lost
  still counts), each done with evidence and owned by the session that ran
  it; `zaicode/zref.py`, run on the test machine after each stage, checks
  calc.py against reference cases, runs the project's tests (a suite that ran
  no test fails) and runs them again against a correct calc.py and against
  five wrong ones, each of which must fail; the SAIPEN binary in every stage
  has the sha256 `SAIPEN_ZEXE_SHA256` names; the ZAICODE CLI is the bundle
  zaicode_build.sh built from `ZAICODE_COMMIT` (without it the run is of an
  unverified tree and that check fails). `python -m unittest test_zverify.py`
  in `zaicode/` runs its controls, among them XXIX's negative control: one
  task done of five and no test run, which the earlier verifier passed.
  Prerequisite on the test machine: Node 24 and a ZAICODE build.
  `zaicode_build.sh <commit>` makes one from exactly that commit of
  `ZAICODE_REPO`: `git archive`, sent over ssh, its sha256 checked on arrival,
  then `zaicode/zbuild.ps1` removes any earlier attempt (or fails), extracts,
  runs `pnpm install --frozen-lockfile --ignore-scripts`,
  `pnpm --filter "@zcode/cli..." run build` and the bootstrap typecheck, and
  records the result in `zcode-<sha9>.build.json` next to the tree: `ok` only
  when every step exited 0 and the bundle was written by this build. Any
  failure (archive, transfer, extraction, install, build, typecheck, no or an
  old bundle) exits nonzero. It prints the `ZAICODE_COMMIT` for scenario Z.
- `scenario_g.sh`: the packaged ZAICODE desktop itself, in its real window.
  `ZAICODE_GUI_DIR` is the unpacked app packaged from `ZAICODE_COMMIT`
  (`node scripts/bundle-zaicode.mjs` on a `git archive` of it); it is sent to
  the test machine, its ZAICODE.exe sha256 checked, and `zaicode/zgui.ps1`
  runs `zaicode/zgui.cjs` (Playwright's Electron driver) in the signed-in
  user's desktop session through a one-shot interactive scheduled task. A
  disposable profile gets the relay as its only provider and the project's
  hooks trusted; then bare `cc` is typed into the composer of the first
  session (G1, five tasks) and of a new one, Ctrl+N, with nothing left (G2).
  The desktop keeps no hook rows, so the hooks are read from what its runtime
  did: each hook's additional context in the model's input (a Stop that blocks
  adds one) and `turn.completed` in its log (a Stop that let the turn end).
  `zverify.py --gui` judges it with the same task, reference and test checks
  as Z, and requires G2 to be a different session that changed nothing, and
  the app to start on its first launch (a "Startup preparation failed"
  screen is met by one reopen, as the app tells an operator, and fails that
  check on its own). `ZAICODE_GUI_INSTALLER` installs the package with its
  own NSIS installer (`zaicode/zinstall.ps1`: silent, current user, in the
  desktop session), runs the installed ZAICODE.exe and uninstalls it after;
  the verdict then also requires the installed app.asar to be the packaged
  one, and, as a check of its own, the installed exe to be the boot-gated
  one. `ZAICODE_GUI_OVERLAY` (experiments only) adds packages to a copy of
  the app; such a run always fails "the package ran as built".
- `stress.ps1`: inbox, memory and checkpoint races, crash leftovers and hook
  cost on NTFS, a UNC path and FAT32 (no hard links). Run it on the test machine.
- `tester_scenario.ps1`: CLEAR + `cc`, uninstall, repair, reinstall and
  stale-session protection, as a standard user.

Configuration (environment of the controller):

```
SAIPEN_TEST_HOST     user@machine of the test machine
SAIPEN_TEST_SSH_KEY  identity file (optional)
LLM_URL              https://.../v1/chat/completions
LLM_MODEL            model id
LLM_KEY_FILE         a file holding the provider key (read per call, never logged)
LLM_MODEL_B          second model for the scenarios that switch models (optional)
SAIPEN_TEST_EXE      quoted PowerShell path of the saipen binary under test (optional)
```

SAIPEN is expected at `%USERPROFILE%\.cargo\bin\saipen.exe` on the test machine
(`cargo install --path .`, see the README) unless `SAIPEN_TEST_EXE` names another. The `.ps1` files hold Cyrillic
paths and are UTF-8 without a BOM: send them with `dshost.remote` (as the
scenarios do) or run them under PowerShell 7; Windows PowerShell 5.1 reads a
BOM-less file in the ANSI code page.
