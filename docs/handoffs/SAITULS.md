# SAITULS - SAIHANDOFF - GENERATION-AWARE SAIPEN READINESS

EXECUTOR: SAITULS maintainer. Repository: `V:\___VAC\__K\__CODE\__SAITULS`.

FACT
- `Scripts/accounts/SaiAccounts.cs:2927-2955` `saipen_readiness` probes the 8.x machine
  runtime; `:5262-5271` fixed path `C:\ProgramData\SAI\SAIPEN\bin\saipen.cmd`.
- `:5953-5962` PATH injection returns early when that launcher is absent (soft).
- `SAITULS.cs:9446-10554` shows the readiness verdict per account.
- `Scripts/consoles/claude_hooks.py` projects 8.x guard hooks into account Claude profiles.

PROBLEM
Readiness and hook projection know only 8.x. Account/provider management itself does not
need SAIPEN and must stay independent.

DO
1. Readiness reports per generation: `8.x: READY|ABSENT|BROKEN`, `0.0.1: READY|ABSENT`
   (`saipen version` on a configured path). ABSENT is a neutral state, not a failure.
2. Hook projection: project 8.x hooks only into profiles that still use 8.x; never add
   0.0.1 hooks globally (0.0.1 hooks are per project).
3. Nothing in account/provider operations waits on SAIPEN.

ACCEPT
- With ProgramData SAIPEN renamed away: SAITULS starts, accounts work, readiness shows ABSENT.
