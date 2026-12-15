# ZAICODE - SAIHANDOFF

CURRENT OBJECTIVE (XXIV, 2026-12-15): integrate SAIPEN 0.x through `saipen.v1`;
no mandatory 8.x runtime, protocol injection, legacy Director integration or
authority gates; ZAICODE fully working without SAIPEN; installation, update,
repair, uninstall and existing installs migrated and verified. Delivered to the
owning agent's inbox, still waiting there (not yet taken) at the last look:

- `_ZAICODE/audit/ingest/20261215-181758-saihandoff-zaicode-saipen-0-0-1-integration.md`
  (the objective, acceptance and the 8.x dependency map)
- `_ZAICODE/audit/ingest/20261215-191523-saihandoff-xxv-zaicode-facts-for-the-saipen-0-x.md`
  (XXV: crash-safe inbox, Windows toolchain facts from a clean laptop, the
  state of a pre-pin install found there)

Everything below is the historical 8.x pin, done and kept only so installs did
not break while `main` changed. It is not the target.

## History: pin SAIPEN generation before the main reset

STATUS 2026-12-15 evening: pin pushed to GitLab `master` (004a5eb0, setup exe rebuilt with
the pin embedded). Earlier: install/update/repair pin on branch
`rebirth/saipen-8x-pin` (31c8bd9f). Remaining here: the optional
0.x provider. Rebuild `install/ZAICODE-Setup.exe` with the next release (it
embeds the install scripts; until then the first update after install applies
the pin).

XXII 2026-12-15 (owner transfer): `main` of SAIPEN is 0.0.1 now; the published pin (004a5eb0) is what keeps installs on 8.x. The owning session rebases its 7 local commits (local `master` 7 ahead, 2 behind `origin/master`) without dropping the pin. `saipen.v1` integration stays optional.

EXECUTOR: ZAICODE maintainer. Repository: `V:\___VAC\__K\__CODE\_AI_STUFF_AGENTIC\_ZAICODE`.
PRIORITY: blocks replacing `vacterro/saipen` `main` with SAIPEN 0.0.1.

FACT
- `install/ZaicodeInstallLib.ps1:25` `SaipenRepo = 'https://github.com/vacterro/saipen.git'`;
  `:143` component `saipen` clones branch `'main'`; `:188` writes `saipen = 'main'` into the
  install record; `:166,172` set `SAIPEN_HOME` and put `<root>\saipen\bin` on PATH.
- `:476-503` an existing clone is fetched and fast-forwarded on its branch.
- `tools/launcher/ZaicodeLauncher.cs:185-198` sets `SAIPEN_HOME` only when `bin\saipen.cmd` exists.

PROBLEM
Once `main` is the 0.0.1 tree (no `bin/saipen.cmd`, no `tools/saipen.py`), a fresh install
clones a SAIPEN that ZAICODE's 8.x integration cannot run; existing clones fail to
fast-forward (unrelated history). Neither is announced as a generation change.

DO
1. Pin the 8.x generation explicitly: branch `archive/saipen-8.1.3` (exists after the
   archive push) for the `saipen` component, in the defaults (`:143`, `:188`) and in the
   update path, so fresh installs and updates keep working unchanged.
2. Updating an existing clone whose recorded branch is `main` and whose remote `main` is no
   longer a descendant: switch it to the pinned branch, say so in the installer output;
   never reset or delete local changes.
3. Leave 0.0.1 out of the installer for now. Later, as a separate change: optional
   provider = a `saipen.exe` path; detect with `saipen version` (`saipen 0.`) and read
   `saipen json` (schema `saipen.v1`, see SAIPEN `docs/INTERFACE.md`).
4. ZAICODE must start and run sessions with no SAIPEN at all; report the missing
   provider in its status, never as success.

ACCEPT
- Fresh install from a clean dir checks out `archive/saipen-8.1.3`, `bin\saipen.cmd` exists.
- Update of an existing `main` clone ends on the pinned branch, local edits kept.
- Launch with the `saipen` dir removed: ZAICODE starts, status shows SAIPEN unavailable.
