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
```

SAIPEN is expected at `%USERPROFILE%\.cargo\bin\saipen.exe` on the test machine
(`cargo install --path .`, see the README). The `.ps1` files hold Cyrillic
paths and are UTF-8 without a BOM: send them with `dshost.remote` (as the
scenarios do) or run them under PowerShell 7; Windows PowerShell 5.1 reads a
BOM-less file in the ANSI code page.
