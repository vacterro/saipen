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
| source | local: branch `archive/saipen-8.1.3`, tag `archive/saipen-8.1.3-final`, full history in `_SAIPEN_ARCHIVE_8x/` (private); remote: `archive/pre-rebirth-main-2026-12-15` | branch `rebirth/0.0.1` (future `main`) |

No path, directory or hook name is shared, so both run on one machine. The
version reset is safe because nothing compares versions across generations:
legacy tools fail loudly on a 0.0.1 tree (no `tools/saipen.py`, no
`saipen/BOOT.md`) and an existing legacy clone cannot fast-forward onto the
unrelated 0.0.1 history.

Rollback for a project disables the integration and keeps the memory it
gathered: rename `.saipen0/` to `.saipen0-off/`. The 0.x hooks go silent
(they look for `.saipen0/` only), the 8.x guard resumes (it stands down only
while `.saipen0/` exists), and goal, checkpoint, memory, history and check
log stay on disk as plain markdown. `.saipen/` was never written by 0.x, so
8.x continues exactly where it stopped. Optionally remove the
`saipen ... hook claude` entries from `.claude/settings.local.json` (edit the
entries, do not delete the file: it may hold other settings). To return,
rename the directory back. Never delete `.saipen0/` as a rollback step: it
holds knowledge recorded since the switch that exists nowhere else.

The 8.x guard hook (from `legacy/8.x` f21905a00, installed 2026-12-15 in
`~/.claude/hooks`, `~/.codex/hooks`, `~/.zcode/hooks`) stays silent in any
directory at or below one holding `.saipen0/`, so an opted-in project gets the
0.x brief only; every other project keeps the full 8.x protocol. The global
`~/.claude/CLAUDE.md` protocol block carries the same scope line.

## Status 2026-12-15

| step | state | where |
|---|---|---|
| full 8.x history, all local work | DONE, verified (bundle verify, mirror fsck) | `V:\___VAC\__K\__CODE\_AI_STUFF_AGENTIC\_SAIPEN_ARCHIVE_8x\` (private: holds a live API key and personal data in history) |
| ZAICODE installer pin | DONE locally, not pushed | ZAICODE branch `rebirth/saipen-8x-pin` 31c8bd9f; `Test-ZaicodeUpdate.ps1` 59 ok, red with the move disabled |
| SAIPENVIEW CI pin (found in this pass) | DONE locally, not pushed | SAIPENVIEW branch `rebirth/saipen-8x-pin` d70ac5b |
| AUDAPACK pack without 8.x CLI | DONE locally, not merged | AUDAPACK branch `rebirth/pack-without-8x` f174eeb; another session has uncommitted work on the same lines of `packing.py`/`models.py`, merge by hand |
| sanitized public archive | DONE locally, not pushed | legacy repo branch `archive/saipen-8.1.3-public`, tag `archive/saipen-8.1.3-public-final` (bfe92054a): public `main` 5ad7c931e + 419 source/doc paths of the final tree; `.saipen/` and `_TEMP_/` stay at 5ad7c931e; scanned, only synthetic test credentials. The full local branch `archive/saipen-8.1.3` must never be pushed |
| push guard on the 8.x repo | DONE, local | `_SAIPEN/.git/hooks/pre-push` refuses any push containing f9ac32673 or 7754ad54d (live API key, env dumps; in local `main` and `legacy/8.x`, in neither remote) and any push of the private archive refs; tested red on `main` and the stash tags, green on the public archive refs and `rebirth/0.0.1` |
| pilot in one managed project | DONE | `_PY/_LIMISAW`: `init --claude`, `import-legacy`, 10 of 42 candidates promoted (8 knowledge files re-checked against source, 1 open-defect list, 1 naming note), check `build.ps1 -Tests` registered, not run; 8.x guard injects 0 B there (29,940 B in SAIMAIL); `.saipen0/` left untracked for the owner |
| 8.x guard stand-down for `.saipen0/` | DONE, installed | legacy `main` f21905a00 = branch `legacy/8.x`; backups of the old guards kept |
| replace remote `main` | WAITING for owner | after the ZAICODE and SAIPENVIEW pins are pushed (ZAICODE also in a release: its setup exe embeds the installer scripts) and the public archive branch is pushed |

Existing ZAICODE installs: their SAIPEN clone follows `main`. With the pin, the
next update moves a clone that has no commits of its own onto
`archive/pre-rebirth-main-2026-12-15` (same commit as today's `main`); a clone
with own commits is left on `main` and reported. Without the pin, a replaced
`main` makes `merge --ff-only` fail: the clone stays on 8.x and is reported as
diverged, it is never switched silently. Offline suite builds are already pinned
by `release/runtime-lock.json` (5ad7c931e, the same commit).

## Dependency inventory

| consumer | how it depends on 8.x | hard? | disposition |
|---|---|---|---|
| ZAICODE installer | clones `https://github.com/vacterro/saipen.git` branch `main` into `<root>/saipen` (`install/ZaicodeInstallLib.ps1:25,143`), puts `saipen\bin` on PATH (`:172`) | **yes, for fresh installs once `main` is 0.0.1** | pinned (branch `rebirth/saipen-8x-pin`); add 0.0.1 as optional provider later. **Must be pushed before `main` is replaced.** |
| SAIPENVIEW CI | `git clone --depth 1` of saipen `main` as the validator (`.github/workflows/ci.yml:51`) | for CI | pinned (branch `rebirth/saipen-8x-pin`) |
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

1. ZAICODE installer pin (blocks replacing `main`). Done locally; push.
2. Replace `main` with 0.0.1 (owner authorization).
3. AUDAPACK degraded pack (removes the only hard runtime dependency on the 8.x CLI). Done on a branch; merge.
4. Pilot projects on 0.0.1 with project-level hooks; measure.
5. ZAICODER/ZAICODE Director and SAIMAIL read `saipen json`.
6. SAIPENVIEW read model.
7. SAITULS generation-aware readiness.
8. Retire the global 8.x hooks, skill homes and machine runtime when no
   project needs them.

Each step has its own handoff in `docs/handoffs/`.
