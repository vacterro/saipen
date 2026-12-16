# Migration from SAIPEN 8.x

Inventory taken 2026-12-15 by reading each repository (tracked files only,
`git grep`). FACT = seen in code; HYPOTHESIS = inferred, verify before acting.

## Generations side by side

| | 8.x (legacy) | 0.0.1 |
|---|---|---|
| executable | `C:\ProgramData\SAI\SAIPEN\bin\saipen.cmd`, `~/bin/saipen` -> Python `tools/saipen.py` | `saipen.exe`, native, path of your choice |
| project state | `.saipen/` (no `format` file) | `.saipen0/` (transitional); after `saipen migrate`, `.saipen/` with `format` = `saipen-rebirth 1` |
| user files | `~/.claude/skills/saipen` and 5 other skill homes | `~/.saipen0/style.md` |
| Claude hooks | global, `~/.claude/settings.json` | per project, `.claude/settings.local.json`, silent without a store |
| source | local: branch `archive/saipen-8.1.3`, tag `archive/saipen-8.1.3-final`, full history in the museum `V:\___VAC\__K\__CODE\ARCHIVE\SAIPEN-8x\git\` (private; `_SAIPEN_ARCHIVE_8x/` until 2026-12-17); remote: `archive/pre-rebirth-main-2026-12-15` | GitHub `main` (from branch `rebirth/0.0.1`) |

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

## Status 2026-12-15 (evening, SAIHANDOFF XXI)

| step | state | where |
|---|---|---|
| full 8.x history, all local work | DONE, verified (bundle verify, mirror fsck) | `V:\___VAC\__K\__CODE\ARCHIVE\SAIPEN-8x\git\` (until 2026-12-17 `_SAIPEN_ARCHIVE_8x\`; private: holds a since-rotated API key, env dumps and personal data in history) |
| ZAICODE installer pin | DONE, pushed | GitLab `master` 506daa88..004a5eb0 (fast-forward: pin 16020992 + `install/ZAICODE-Setup.exe` rebuilt with the pinned scripts embedded, guard-only like the committed one). `Test-ZaicodeUpdate.ps1` and `Test-ZaicodeUpdateRegression.ps1` PASS on it. Every install updates its workspace from `master`, so the pin reaches existing installs on their next update. Local ZAICODE `master` holds 7 unpushed commits of another session (from 5e64b676 back) and now has to be rebased onto `origin/master`. A new offline customer release was not built: it still embeds SAIPEN by `release/runtime-lock.json` (5ad7c931e, the same 8.x commit) |
| SAIPENVIEW CI pin | DONE, pushed by the owner | GitHub `main` f0f3903. CI run 49605404417: "Fetch canonical SAIPEN validator" (the pinned clone) passes; pytest has 6 failures, all already failing on `main` before the pin (11 there): SAIPENVIEW's own 8.x memory conformance, protocol sync against the engine, one path test. None comes from the pin |
| AUDAPACK pack without 8.x CLI | DONE on a branch, not merged | branch `rebirth/pack-without-8x` f174eeb (a fast-forward of `main`). The working tree still refuses (`No archive was produced`), and a live session was editing `packing.py` and `saipen_evidence.py` at 19:28; the patch does not apply cleanly to its uncommitted lines. That session (or the next one after it commits) merges f174eeb by hand |
| sanitized public archive | DONE, pushed to GitHub (`vacterro/saipen`) | legacy repo branch `archive/saipen-8.1.3-public`, tag `archive/saipen-8.1.3-public-final` (bfe92054a): public `main` 5ad7c931e + 419 source/doc paths of the final tree; `.saipen/` and `_TEMP_/` stay at 5ad7c931e; scanned, only synthetic test credentials; rescanned before the push against the keys in `~/.secrets` and every high-entropy token of f9ac32673/7754ad54d: none present. The full local branch `archive/saipen-8.1.3` must never be pushed |
| push guard on the 8.x repo | DONE, local | `_SAIPEN/.git/hooks/pre-push` refuses any push containing f9ac32673 or 7754ad54d (the since-rotated API key, env dumps; in local `main` and `legacy/8.x`, in neither remote) and any push of the private archive refs; tested red on `main` and the stash tags, green on the public archive refs and `rebirth/0.0.1` |
| pilot in one managed project | DONE, verified | `_PY/_LIMISAW`: `init --claude`, `import-legacy`, 10 of 42 candidates promoted (8 knowledge files re-checked against source, 1 open-defect list, 1 naming note), check `build.ps1 -Tests` registered and run through `saipen check`: FAIL recorded honestly in place (the running LIMISAW.exe locks the build output); the same suite on a copy of the tree is all green once the agent session's `CLAUDE_CONFIG_DIR` is unset (593 s); both traps recorded as memory. Hooks now name the stable `~/.saipen0/bin/saipen.exe`, no longer `target/release`. 8.x guard injects 0 B there, 30,006 B in SAIMAIL; `.saipen0/` left untracked for the owner |
| 8.x guard stand-down for `.saipen0/` | DONE, installed | legacy `main` f21905a00 = branch `legacy/8.x`; backups of the old guards kept |
| machine runtime (`C:\ProgramData\SAI\SAIPEN`) | DONE, refreshed | `host machine install` from `_SAIPEN` (its tree is the archived final 8.1.3 state plus only the guard stand-down): generation 3e89a209, ACL hardened, `bc94...` collected, `a9325...` kept for running sessions. Its claude/codex/zaicode guards stand down (0 B in LIMISAW). SAITULS projects the hook command it finds in `~/.claude/settings.json`, which names the owner's guard (stand-down). The `managed-temp/*/tmp*` guard copies are 8.x test-fixture homes no profile references. The skill-home copies (`~/.agents`, `~/.codex/skills`, ...) are still pre-stand-down but no hook config runs them |
| ZAICODER Director | DONE in its working tree (uncommitted, like the rest of that tree) | `crates/zaicoder-saipen/src/v1.rs` (`saipen.v1` -> continuable / waiting / paused / done / no-goal / absent, a checkpoint of another goal never becomes the next step) and `zaicoder saipen-v1 (--file F | --project P [--exe E])`; 5 unit tests, all 139+ app tests green, checked against real projects |
| SAIMAIL context | module DONE, not wired into a command | `saimail/saipen0_context.py` + `tests/test_saipen0_context.py` (5 pass): reads `saipen json`, unavailable with a reason otherwise (also when `saipen` on PATH is 8.x); no native mail path imports it |
| replace remote `main` | DONE 2026-12-15 | `git push --force-with-lease=refs/heads/main:5ad7c931e... github-backup a4998e306:refs/heads/main`: one explicit ref, nothing else pushed; then 243025773 (README) as a plain fast-forward. Before: full-history secret and personal-data scan of the branch (none), tests on a clean clone of the exact commit. After: a fresh GitHub clone builds and passes all tests; an 8.x clone running `merge --ff-only origin/main` is refused (unrelated histories) and stays on 8.x; all archive refs unchanged; repository name, visibility and default branch unchanged |
| EXA key in the private 8.x history (f9ac32673) | DONE by the owner | rotated, the old key no longer works (owner, 2026-12-15). The history still holds env dumps and personal data: the archive stays private |
| rollback of `main` | ready, dry-run accepted | `git push --force-with-lease=refs/heads/main:<current main> github-backup 5ad7c931e2fed4913aac8e8969d5d7850c60d156:refs/heads/main` (= `archive/pre-rebirth-main-2026-12-15`) |
| SAI website | handoff written (XXIII requirements), the site's own agent does it | `npm run canonical:sync` defaults to `SAIPEN_REF=main` and now fails (the three 8.x canonical files are gone from `main`); its CI validates the committed snapshot offline and is unaffected. [handoffs/SAI_WEBSITE.md](handoffs/SAI_WEBSITE.md) |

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
| ZAICODE installer | clones `https://github.com/vacterro/saipen.git` branch `main` into `<root>/saipen` (`install/ZaicodeInstallLib.ps1:25,143`), puts `saipen\bin` on PATH (`:172`) | **yes, for fresh installs once `main` is 0.0.1** | pinned on GitLab `master` (pushed before `main` was replaced); add 0.0.1 as an optional provider later |
| SAIPENVIEW CI | `git clone --depth 1` of saipen `main` as the validator (`.github/workflows/ci.yml:51`) | for CI | pinned on `main` |
| SAI website | `scripts/sync-canonical.mjs` fetches `saipen/REGISTRY.json`, `extensions/schemas/state.schema.json`, `extensions/adapters/registry.json` from `main`; 28 docs pages describe 8.x | for refreshing the snapshot only | rebuild the SAIPEN section for 0.0.1, old URLs redirected |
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
   project needs them. Done on the development machine 2026-12-16: the
   scheduled injection is disabled; the guard hooks are gone from every host
   config (other applications' hooks kept); the skill homes, the global
   protocol blocks and the `saipen.cmd` launchers are retired; PATH resolves
   `saipen` to the 0.x binary in cmd, PowerShell and Git Bash. Every step is
   reversible from a local rollback store (manifest plus originals,
   `restore.py`; dry run by default). Still kept, because live consumers use
   them: the 8.x CLI copy that AUDAPACK's pack gate calls and the machine
   runtime, until AUDAPACK merges its 8.x-free pack and SAITULS's launch
   readiness stops requiring 8.x (handoffs delivered to both owners, and to
   ZAICODE for its launcher's `SAIPEN_HOME`).
9. Canonical store (SAIHANDOFF XXXIII, 2026-12-16; it replaces the earlier
   plan to delete the 8.x store outright): `saipen migrate --apply` per
   project parks the 8.x `.saipen/` as `legacy-8x/` inside the store, cut to
   its knowledge, requests and notes within 100 MB (what goes is listed in
   `legacy-8x/RETENTION.md`; more than 100 MB worth keeping is reported, not
   deleted), writes the `format` marker and renames `.saipen0/` to
   `.saipen/`. Rules, refusals and restart behavior: the
   [reference](../README.reference.md#canonical-store-and-saipen-migrate).
   Order: (a) install a saipen that reads `.saipen/` wherever hooks or hosts
   call one (migrate refuses while a Claude hook names an older binary);
   (b) every 8.x guard unwired (migrate refuses while one is wired); (c) the
   hosts that read stores confirm `.saipen/` (handoffs in `docs/handoffs/`);
   (d) projects one by one, under the operator's policy; the user home
   (`~/.saipen0`) stays where it is: it is never a project store (T20).
   `saipen init` creates `.saipen/` since d7bf84ac9.

Each step has its own handoff in `docs/handoffs/`.

## Canonical store: inventory 2026-12-16 (dry runs, before the move)

71 projects under `V:\___VAC\__K\__CODE`: 65 with the 8.x store only, 1
transitional (`_SAIPEN_0`), 5 with both (`_ZAICODE`, `__SAIMAIL__`,
`_AUDAPACK`, `_LIMISAW`, `__SAITULS`). 8.x stores hold about 16.3 GB, 10 of
them over 100 MB (largest `_FastPrompter`, 4.0 GB), 42 tracked in git. The
retention rules keep, for example: `_ZAICODE` 40.0 of 469.0 MB, `__SAITULS`
18.4 of 3742.3 MB, `_FastPrompter` 5.1 of 4010.4 MB, `_SAIPEN` 98.7 of
1784.9 MB. Every `--apply` is refused today: ZAICODE's
`~/.zcode/cli/config.json` wires the 8.x `saipen-guard.py` again
(UserPromptSubmit, Stop), and the installed `~/.saipen0/bin/saipen.exe` is
0.0.1-rc1, which does not read `.saipen/`.

## Canonical store: fleet migration 2026-12-16 (SAIHANDOFF XXXIV)

Built and installed d7bf84ac9 (`~/.saipen0/bin/saipen.exe`, sha256
b99739947a…; RC1 kept in `~/.saipen0/prev/`). A rescan of
`V:\___VAC\__K\__CODE` (6 levels) found 119 folders with a store. Each one
not skipped got a dry run, then `saipen migrate --apply` when the dry run
passed. Results:

- **42 migrated**, none failed. Each check passed: one store, `.saipen/`
  with its `format` marker, `legacy-8x/RETENTION.md` saying `status:
  complete`, a rerun that says "already canonical: nothing to do". Together
  they keep 57.7 MB of 8.x knowledge, requests and notes (65 MB on disk; the
  largest is `_BZ_ODF_SHAMAN` at 36.8 MB) and drop 1380 MB of generated
  files. 12890 of the dropped files are committed, so git history still
  holds them. No project needed more than 100 MB.
  - Migrated: COMPLIANCE_CAMPAIGN, Gemini-CLI-UI, HOVERSTRATA,
    ProBlipAndroid, ProTrail, SubtitleEditContextMenu, UPDATE_CAMPAIGN,
    _9router_extra, _AICHATBUTTONS, _BZ_MAP_CONVERTER, _BZ_ODF_SHAMAN,
    _BZ_TOTAL_RETRANSLATE, _BZ_WORKSHOP_CREATOR, _BZ_XSI_MSH_FBX_CONVERTER,
    _C4D_STUDY, _CGHOTMAN_STUDY, _EAGLECOOL_REA, _FREEBUFF_SAI,
    _FastVRecorder, _GREYSCALEGORILLA_STUDY, _LUMIS_STUDY, _NEXUS_STUDY,
    _PR Video Random Cut, _PROBLIP, _SAIAUDIT, _SAICODE, _archive\_SAICONT,
    _SAIMASTER, _SAIPAL, _SAIPET, _SAIRELAY, _SAITALK,
    _SMART_VAC_DUPLICATE_REMOVER, _SMART_VAC_MEDIA_COMPRESSOR,
    _SPLINEKIT_STUDY, _SUNO_DOWNLOADER, _ZAICODER, _archive\__TERMISAI,
    _toetus, _yt_cm, _WIN95THEME\archive, vac34_ae_plugs.
  - In git, the migrated projects show their tracked 8.x files as deleted.
    Committing that is each owner's step.
- **Recovered work**: 41 projects got `.saipen/import/legacy/`:
  - `open-work.md`: the board's TODO/DOING/BLOCKED items and the active
    requests (`intake/active`), never a done ticket. Since 2026-12-16 each
    request names the board state of its linked tickets; one whose tickets
    are all done is marked finished, never to be reopened;
  - the request texts, knowledge, IDENTITY and the last 8.x state.

  `saipen init --claude` wired the three hooks in all 42 (a new
  `.claude/settings.local.json`; none had one). Bare `cc` there names the
  candidates and how to review them. The global SAIPEN block (Claude x3,
  Codex, ZAICODE, Gemini, OpenCode) now names the marked `.saipen/` as the
  0.x store and an unmarked one as 8.x history. The 8.x `pre-commit` hook in
  this repository's `.git` (it validated any `.saipen/` as 8.x and refused
  the commit) is renamed `pre-commit.retired-8x-20261216`, recorded in the
  retirement manifest. A request
  stays material until the project shows it unfinished (ProTrail: 2 blocked
  tickets and 21 active requests; SRC-001 names T-013, which the 8.x board
  marks done, so the review must check before acting). Checked on copies of
  _BZ_ODF_SHAMAN, ProTrail and _SAIPAL. A read-only scan of the imports
  (2026-12-16T21:30Z) found 107 active requests in 20 projects: 56 name only
  tickets the 8.x board marks done (ProTrail 20 of 21, _SAIPAL 14 of 15,
  _SAIMASTER 13 of 14, _BZ_XSI_MSH_FBX_CONVERTER 3, _SAICODE 3, __TERMISAI,
  _SAIRELAY and _PROBLIP 1 each). The 19 imported `open-work.md` files
  that list requests with tickets now carry the same per-request note as a
  new import: 53 requests are marked finished (a request the import skipped,
  with its reason in `INDEX.md`, has no line to mark). The originals are
  kept in the private `audit/evidence/20261216/openwork-orig/`.
- **19 skipped as active**: an 8.x or 0.x store written in the last 6 h, a
  Claude session here in the last 3 h, or a ZAICODE session naming the
  folder in the last 3 h.
  - The projects: _ZAICODE, __SAIMAIL__, __SAITULS, _AUDAPACK, _LIMISAW,
    _SAIPENVIEW, _SAIPLAN, _SAISENT, _SMART_VAC_CLEANER, _VACZEN_CALENDAR,
    _VacWPlayer, _FastPrompter, _SAI_WEBSITE, Wintage, _BZDECOMP,
    _BZ_MAP_MAG, _BZ_REA (a live 8.x session, T-602), _OCTANE_STUDY,
    _RESONIC_STUDY.
  - Later, once a project is quiet, run `saipen migrate --apply` in it.
    Migrate refuses on its own while 8.x writes there, a guard is wired or
    an 8.x process works there.
  - Recheck 2026-12-16T20:35Z (T22), with a93a789a3 installed
    (sha256 da0c40bf…). Since that build, a file that is only staged, or
    has a staged change, is kept, and a repository git cannot read
    refuses. Installed now: 05d58e4e5 (`~/.saipen0/bin/saipen.exe` sha256
    7b8e66f9…, adds the finished-request note to imports); da0c40bf and
    b9973994 are kept in `~/.saipen0/prev/`. A read-only audit of the 42 found no staged file among the
    52 899 discarded ones. Then none of the 19 was migrated, because at
    19:51:52Z the 8.x guard was wired into `~/.zcode/cli/config.json`
    again (`_SAIPEN/tools/install_host_guard.py`, run with the 8.x machine
    Python; the guard file equals machine runtime 3e89a209).
  - Unwired 2026-12-16 21:24Z (SAIHANDOFF XXXVI, operator-approved): the
    two guard entries (UserPromptSubmit, Stop) are removed and every other
    setting is kept; the config now equals its state before the rewire
    (`config.json.2cd91a422a18e84f.bak`). `~/.zcode/hooks/saipen-guard.py`
    is the 8.x inert stand-in (`SAIPEN_RETIRED_HOST_HOOK = True`, exits 0),
    so a ZAICODE session that loaded the old command keeps running, and 8.x
    host checks read the hook as retired, not stale. Rollback: config,
    guard and manifest in `~/.saipen-8x-retired/20261216/zcode-unwire/`,
    plus `config.json.saipen0-unwire-20261216.bak`. No other host config
    wires the guard. Not found: which live 8.x process ran the installer.
    The self-repair markers (`~/.saipen/self-repair/`), the injection log,
    the disabled `saipen-inject` task, the ZAICODE app and launcher, and
    SAITULS's hook projection were all ruled out. An explicit 8.x install
    would wire it again; migrate then refuses again, and nothing is lost.
  - Then (21:25Z) the 7 quiet projects were migrated with 7b8e66f9:
    _AUDAPACK, _LIMISAW, _SAIPLAN, _SAISENT, _SMART_VAC_CLEANER,
    _VACZEN_CALENDAR, _VacWPlayer. In each: one store (`saipen-rebirth 1`),
    no `.saipen0/`, RETENTION status complete, a rerun says nothing to do.
    `saipen check` there reports the projects' own state, unchanged by
    migrate: in _AUDAPACK, lint findings plus a registered test file the
    owner's working tree deletes; in the others, no checks registered.
  - Still deferred, 12 of 19:
    - 2 wait on their owners, because their own code reads the 8.x store
      at its old path: _SAIPENVIEW (tests and `tools/export_source.py`
      read `.saipen/STATE.md`, `BOARD.md` and `LOG.md`) and _BZ_MAP_MAG
      (`.audapack/audit.json` names `.saipen/evidence/suite/*.json`).
    - 10 are still active: _ZAICODE, __SAIMAIL__, __SAITULS, _BZDECOMP,
      _BZ_REA, _OCTANE_STUDY, _RESONIC_STUDY, _FastPrompter,
      _SAI_WEBSITE and Wintage.
  - While it was wired, the 8.x guard took any folder that has
    `.saipen/STATE.md` for 8.x. On Windows the canonical store's
    `state.md` matches that name. With the stand-in, no canonical store
    is read as an 8.x store.
- **Left as they are**:
  - `_AI_STUFF_AGENTIC`: a category folder. A store there would bind every
    store-less project below it.
  - `_SAIPEN` and `_SAIPEN_0`: they move together (T21). `_SAIPEN_0`'s own
    store is canonical since 2026-12-16. The `_SAIPEN` checkout still serves
    live 8.x stores: `_BZ_REA`, `_BZDECOMP`, `_BZ_MAP_MAG`, `__SAIMAIL__`,
    `__SAITULS` and `_FastPrompter` have `saipen_home` = `_SAIPEN` in their
    8.x STATE.md, so its 8.x tree stays until T7's condition clears.
  - 55 nested copies and fixtures inside other projects: 8.x test homes,
    vendored trees and the like. They stay as read-only history.

## Main cutover (prepared 2026-12-16; remote steps run 2026-12-16; local step 4 run 2026-12-17)

Run 2026-12-16 21:40Z with the operator's approval (SAIHANDOFF XXXVI), after
the final verification: `cargo test` 14 + 69 PASS, `saipen check` PASS, a
secrets scan of the 7 new commits found nothing, and T6 is closed. Steps 2
and 3 ran as plain fast-forward pushes: github-backup `rebirth/0.0.1`
d7bf84ac9 → 4e7df3744 and `main` ceb8eb21 → 4e7df3744 (`ls-remote` checked
before and after). No force, no tag, no private archive ref. GitLab `origin`
was not touched. Step 4, which moves local `main`, waits on T21: `main` is
still checked out in the `_SAIPEN` checkout that serves the live 8.x stores.

Remote refs checked before the push, 2026-12-16 (`git ls-remote`):

| remote | ref | commit | note |
|---|---|---|---|
| github-backup | main | ceb8eb21 | 0.x public tree, ancestor of rebirth/0.0.1 |
| github-backup | rebirth/0.0.1 | d7bf84ac9 | canonical-store build |
| github-backup | archive/pre-rebirth-main-2026-12-15 | 5ad7c931 | public 8.x main before the rebirth |
| github-backup | archive/saipen-8.1.3-public | bfe92054 | |
| origin (GitLab) | main | 60783ac4 | 8.x; ancestor of local main, not of rebirth |

Archive recoverability, verified the same day: the private bundle
`_SAIPEN_ARCHIVE_8x/saipen-8.x-full-history.bundle` (since 2026-12-17 in the museum `git/`; sha256 c5ef7bd5…, as its
README says) passes `git bundle verify` as complete history with 428 refs,
including main and `legacy/8.x` = f21905a00 and `archive/saipen-8.1.3` =
5485271b3. The checkout's uncommitted 8.x work outside `.saipen/` (87 files)
is the local branch `archive/8x-uncommitted-2026-12-16` (e4521213c), each blob
checked against its working file; `saipen-8x-uncommitted-2026-12-16.bundle`
beside the full bundle holds that commit too (restore checked). Both bundles
are private: never push them.

Steps, each only with the operator's approval:

1. Preconditions: T6 closed on ZAICODE's final pinned installer; T21 done
   (the `_SAIPEN` checkout runs `rebirth/0.0.1`).
2. Recheck: `git ls-remote github-backup refs/heads/main` still prints
   ceb8eb21, and `git merge-base --is-ancestor ceb8eb21 rebirth/0.0.1`.
   Anything else on the remote main: stop and ask.
3. Publish: `git push github-backup rebirth/0.0.1:refs/heads/main`. A plain
   push: the remote refuses it unless it is a fast-forward. No `--force`, no
   tag.
4. Local: `git branch -f main rebirth/0.0.1` (its old commit stays on
   `legacy/8.x`), then `git branch --unset-upstream main` or point it at
   `github-backup/main`.
5. GitLab `origin` keeps its 8.x main: rebirth does not descend from it, so
   only a force push could replace it. Leave it, or retire the remote, as the
   operator decides.

## Final retirement (2026-12-17, SAIHANDOFF XXXVII and the operator's requests)

The operator asked for the old SAIPEN to go fully, kept in a museum that
weighs almost nothing, and for the new one to take the old paths
(`_SAIPEN_0` into `_SAIPEN`, `~/.saipen0` into `~/.saipen`). ZAICODE was
stopped for the switch (22:17Z) and restarted after it (22:33Z).

- **T22, the last 9 active projects**, migrated 22:24-22:33Z once each 8.x
  store had been quiet for 15 minutes: `_ZAICODE` (keep 47.9 MB), `__SAIMAIL__`
  (6.0), `__SAITULS` (18.5), `_BZDECOMP` (14.7), `_BZ_REA` (8.1),
  `_OCTANE_STUDY` (0.3), `_RESONIC_STUDY` (0.7), `_FastPrompter` (5.2),
  `_SAI_WEBSITE` (3.1). Each: format `saipen-rebirth 1`, no `.saipen0/`,
  RETENTION complete, a rerun says nothing to do, hooks wired (`_BZDECOMP`'s
  merged by hand into its existing settings). `_FastPrompter` first refused:
  a stray git fsmonitor daemon watched a worktree inside an old 8.x recovery
  copy; stopping it cleared the lock. Each project got an inbox note (8.x is
  over; never write STATE/BOARD/LOG or anything 8.x in `.saipen/`; rerun the
  job the stop killed). Logs: `audit/evidence/20261216/t22/`. Still on 8.x by
  their owners' step: `_SAIPENVIEW`, `_BZ_MAP_MAG` (handoffs 20261216-220932).
- **T7, machine leftovers**: `C:\ProgramData\SAI\SAIPEN` (incl. leases), the
  8.x home `~/.saipen`, the guard stand-in and the 8.x files in
  `%LOCALAPPDATA%\saipen` were moved into the rollback store; its generated
  `scheduled-source` copy (1.62 GB) was deleted; the authority service was
  stopped; the disabled task `\saipen-inject` was deleted (XML kept). Then
  the whole rollback store went into the museum. Left in
  `%LOCALAPPDATA%\saipen`: `deps/` and `rollback/` (rust-anything) and
  `saimail/` (SAIMAIL), which are not 8.x.
- **Museum** `V:\___VAC\__K\__CODE\ARCHIVE\SAIPEN-8x` (README there; private):
  the git bundles, `machine-retirement-20261216.7z` (369 MB -> 27 MB),
  `checkout-8x-_SAIPEN-leftovers.7z` (641 MB -> 30 MB),
  `user-profile-leftovers-20261217.7z` (1004 skill backups and other 8.x
  leftovers in the profile, 146 MB -> 4.7 MB), the instruction files before
  their last edit. Every archive passed `7z t` with its file count checked
  before the originals were deleted.
- **T21, `_SAIPEN_0` into `_SAIPEN`**: the checkout's last uncommitted 8.x
  source state became `archive/8x-uncommitted-2026-12-17` (2ecaf6276, three
  files newer than e4521213c) and a bundle in the museum; `saipen migrate`
  cut its 8.x store (1784.9 MB) to 98.9 MB, which went to the museum with the
  ignored 8.x leftovers; its 190 import candidates are in
  `_SAIPEN\.saipen\import\legacy\`. Then `git checkout -f -B main
  rebirth/0.0.1` in `_SAIPEN` (cutover step 4; the old main stays as
  `legacy/8.x` f21905a00), upstream `github-backup/main`, and the untracked
  REBIRTH state (goal, checkpoint, inbox, evidence, bench logs) moved over.
  The `_SAIPEN_0` worktree was removed; `_SAIPEN_0_release` is
  `_SAIPEN_release`; AUDAPACK's `saipen_0` entry packs `_SAIPEN` as `SAIPEN`
  (the disabled 8.x entry is gone).
- **Home `~/.saipen0` into `~/.saipen`** (3df922ede): the binary's default
  home is `SAIPEN0_HOME`, else `~/.saipen0` where an older install still has
  it, else `~/.saipen`. Installed `~/.saipen/bin/saipen.exe` (sha256
  6a760090…; 7b8e66f9 and older in `~/.saipen/prev/`), journal and style
  moved, user env `SAIPEN0_HOME` and the PATH entry point there, all 58
  project hook files rewritten, the 7 agent instruction files name the new
  home. Handoffs for the parts other projects own: ZAICODE (installer,
  doctor, executable selection, full 0.x alignment), SAITULS (SaiAccounts),
  SAI_WEBSITE (docs), AUDAPACK (memory).
- **Audit packs (XXXVII)**: `--pack-project saipen_0` packs `_SAIPEN` with
  no `target/` (255 entries, 0.78 MB, with a fresh `target/` on disk) and
  `--pack-project bz_map_mag` (8.x) passes with the 8.x runtime gone. AUDAPACK
  refuses a migrated project whose `.saipen/state.md` exists: its operator
  `always_include` still names the 8.x `.saipen/STATE.md`, and the exact-path
  probe (`source_inventory.py` step 5a) matches case-insensitively, keeping
  the pattern's spelling (a false case collision). That fix is AUDAPACK's
  (P0 handoff 20261216-225541); the pack above ran with the checkpoint set
  aside for the run.
