# SAITULS - SAIHANDOFF - GENERATION-AWARE SAIPEN READINESS

XXII 2026-12-15 (owner transfer): implement generation-aware readiness and hook projection (DO 1-2). Accounts, models and providers must work with no SAIPEN installed. No global 0.x hooks: 0.x hooks are per project.

EXECUTOR: SAITULS maintainer. Repository: `V:\___VAC\__K\__CODE\__SAITULS`.

FACT
- `Scripts/accounts/SaiAccounts.cs:2927-2955` `saipen_readiness` probes the 8.x machine
  runtime; `:5262-5271` fixed path `C:\ProgramData\SAI\SAIPEN\bin\saipen.cmd`.
- `:5953-5962` PATH injection returns early when that launcher is absent (soft).
- `SAITULS.cs:9446-10554` shows the readiness verdict per account.
- `Scripts/consoles/claude_hooks.py` projects 8.x guard hooks into account Claude profiles.
- 2026-12-15: the machine runtime `C:\ProgramData\SAI\SAIPEN\runtime\a9325baa87246e0a` (8.1.3,
  installed 2026-12-14) and its projections (`~/.codex/skills/saipen`, `~/.agents/skills/saipen`,
  every `ProgramData\SAI\Accounts\managed-temp\*` copy) still carry the guard from before the
  `.saipen0/` stand-down (claude guard sha256 4ae4ea41f018..., no `saipen0` check). The owner's
  own hooks (`~/.claude/hooks`, `~/.codex/hooks`, `~/.zcode/hooks`) and the source checkout
  have the stand-down. An account profile that gets its guard from the runtime therefore
  injects the 8.x protocol into a `.saipen0/` project as well.

STATUS 2026-12-15 evening: machine runtime refreshed to generation 3e89a209 (guards stand
down in `.saipen0/` projects, verified 0 B). DO 1-3 (generation-aware readiness, projection)
remain SAITULS code work.

PROBLEM
Readiness and hook projection know only 8.x. Account/provider management itself does not
need SAIPEN and must stay independent.

DO
1. Readiness reports per generation: `8.x: READY|ABSENT|BROKEN`, `0.0.1: READY|ABSENT`
   (`saipen version` on a configured path). ABSENT is a neutral state, not a failure.
2. Hook projection: project 8.x hooks only into profiles that still use 8.x; never add
   0.0.1 hooks globally (0.0.1 hooks are per project).
   Until the machine runtime is refreshed from legacy `main` f21905a00 or later, project the
   guard from the source checkout, or from the owner's `~/.claude/hooks/saipen-guard.py`.
3. Nothing in account/provider operations waits on SAIPEN.

ACCEPT
- With ProgramData SAIPEN renamed away: SAITULS starts, accounts work, readiness shows ABSENT.
- A managed account that opens a `.saipen0/` project gets 0 B from the 8.x guard at SessionStart.
