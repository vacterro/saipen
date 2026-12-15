# Migration from SAIPEN 8.x

Inventory taken 2026-12-15 by reading each repository (tracked files only,
`git grep`). FACT = seen in code; HYPOTHESIS = inferred, verify before acting.

## Generations side by side

| | 8.x (legacy) | 0.0.1 |
|---|---|---|
| executable | `C:\ProgramData\SAI\SAIPEN\bin\saipen.cmd`, `~/bin/saipen` -> Python `tools/saipen.py` | `saipen.exe`, native, path of your choice |
| project state | `.saipen/` | `.saipen0/` |
| user files | `~/.claude/skills/saipen` and 5 other skill homes | `~/.saipen0/style.md` |
| Claude hooks | global, `~/.claude/settings.json` | per project, `.claude/settings.local.json`, silent without `.saipen0/` |
| source | branch `archive/saipen-8.1.3`, tag `archive/saipen-8.1.3-final` | branch `rebirth/0.0.1` (future `main`) |

No path, directory or hook name is shared, so both run on one machine. The
version reset is safe because nothing compares versions across generations:
legacy tools fail loudly on a 0.0.1 tree (no `tools/saipen.py`, no
`saipen/BOOT.md`) and an existing legacy clone cannot fast-forward onto the
unrelated 0.0.1 history. Rollback for a project = delete `.saipen0/` (and its
hooks file); its `.saipen/` was never written.

## Dependency inventory

| consumer | how it depends on 8.x | hard? | disposition |
|---|---|---|---|
| ZAICODE installer | clones `https://github.com/vacterro/saipen.git` branch `main` into `<root>/saipen` (`install/ZaicodeInstallLib.ps1:25,143`), puts `saipen\bin` on PATH (`:172`) | **yes, for fresh installs once `main` is 0.0.1** | pin the 8.x branch now; add 0.0.1 as optional provider later. **Must land before `main` is replaced.** |
| ZAICODE launcher | sets `SAIPEN_HOME` when `bin\saipen.cmd` exists (`tools/launcher/ZaicodeLauncher.cs:185-198`) | no (skips when absent) | keep; make generation explicit |
| AUDAPACK | pack of any project with `.saipen/` runs `saipen audit manifest --write`; failure => "No archive was produced" (`audapack/packing.py:2317-2350`, `audapack/saipen_manifest_gate.py`) | **yes**: no legacy CLI, no archive | degrade to an honest non-authoritative snapshot; read `.saipen0/` via `saipen json` |
| SAIMAIL | `saimail/saipen_bridge.py` reads caller-given `.saipen/STATE.md`, `IDENTITY.md`, `LOG.md`; imported lazily (`saimail_local.py:106`) | no | add an optional 0.0.1 brief source; native mail untouched |
| ZAICODER | `continue-decide`, `saipen-project --state --board --log` parse 8.x STATE/BOARD/LOG (`crates/zaicoder-app/src/main.rs:317-340,708-761`) | for Director continuation only | read `saipen json` (goal.status, goal.auto, checkpoint.next) |
| SAIPENVIEW | parser and writer of the 8.x data model; writes through `tools/saipen_engine` OperationPlan (`saipenview/saio.py`) | yes, by design (it is a viewer of 8.x) | new read model on `saipen json`; writes via CLI only |
| SAITULS | readiness probe of `C:\ProgramData\SAI\SAIPEN\bin\saipen.cmd` (`Scripts/accounts/SaiAccounts.cs:5262-5271`); PATH injection skips when absent (`:5953-5962`); projects 8.x guard hooks into account profiles (`Scripts/consoles/claude_hooks.py`) | no | make readiness and hook projection generation-aware |
| Claude Code (this machine) | global hooks in `~/.claude/settings.json` (SessionStart ~26 KB, UserPromptSubmit style check ~2 KB every prompt, Pre/PostToolUse, Stop), protocol block in `~/.claude/CLAUDE.md` | for 8.x projects | retire last, after projects move; user-owned config, change only with the user |
| FastPrompter | dev/test tooling resolves the legacy engine (`tools/saipen_engine_path.py`, `tools/core_unit.py`, `tests/_saipen_engine.py`) | dev only | drop with the project's own migration |
| SAIPAL, LIMISAW, FREEBUFF_SAI | validators/probes mention SAIPEN; SAIPAL observes 8.x drift | dev only | per project |
| managed projects | ~60 repositories with `.saipen/` under `V:\___VAC\__K\__CODE` | no runtime link | one at a time: `saipen init`, `import-legacy`, curate; never automatic |

## Order

1. ZAICODE installer pin (blocks replacing `main`).
2. Replace `main` with 0.0.1 (owner authorization).
3. AUDAPACK degraded pack (removes the only hard runtime dependency on the 8.x CLI).
4. Pilot projects on 0.0.1 with project-level hooks; measure.
5. ZAICODER/ZAICODE Director and SAIMAIL read `saipen json`.
6. SAIPENVIEW read model.
7. SAITULS generation-aware readiness.
8. Retire the global 8.x hooks, skill homes and machine runtime when no
   project needs them.

Each step has its own handoff in `docs/handoffs/`.
