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
  the controller). Checks: ZAICODE's runtime loader sees the hooks
  `saipen init --claude` writes; an ordinary message is never pushed; bare
  `cc` with five tasks, each asking the model to end its turn, is carried past
  ZAICODE's fixed continuation cap until all are done, by the ZAICODE session
  that owns them; a later `cc` with nothing left changes nothing; and the
  same five-task `cc` through ZAICODE's app-server (the desktop's protocol
  child, the only mode that runs project hooks) in the production layout,
  its hooks trusted, reaches the SAIPEN hooks and is carried to the end. The
  remote side is `zaicode/*.ps1` (sandbox home, provider config, project, run,
  state, loader probe), `zaicode/zapp.py` (a minimal desktop host: v4
  createSession/sendText, session events) and `zaicode/zstream.py` (reads the
  event stream).
  Prerequisite on the test machine: Node 24, a ZAICODE tree from
  `git archive`, `pnpm install --frozen-lockfile --ignore-scripts`, then
  `pnpm --filter "@zcode/cli..." run build`. `zaicode_build.sh <commit>`
  does this for one exact commit of `ZAICODE_REPO` (remote side
  `zaicode/zbuild.ps1`, each step's log kept next to the tree) and prints the
  `ZAICODE_TREE` and `ZAICODE_CJS` that point `scenario_z.sh` at it.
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
