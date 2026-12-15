---
title: Where the 8.x generation is archived
kind: reference
status: fact
tags: archive,git,security
created: 2026-12-15T16:13:56Z
updated: 2026-12-15T16:30:00Z
---

- Private, complete: V:\___VAC\__K\__CODE\_AI_STUFF_AGENTIC\_SAIPEN_ARCHIVE_8x\saipen-8.x-full-history.bundle (git bundle --all, sha256 c5ef7bd5...; README there). Holds a live third-party API key, env dumps, local DBs and personal data in history: never publish.
- Local branch archive/saipen-8.1.3 (= tag archive/saipen-8.1.3-final, 5485271b3) in _SAIPEN: full final state, same contents problem, never push.
- Local branch archive/saipen-8.1.3-public (tag archive/saipen-8.1.3-public-final, bfe92054a): parent public main 5ad7c931e plus 419 source/doc changes, .saipen/ and _TEMP_/ left at 5ad7c931e. The publishable one; pushing needs owner OK.
- Remote (GitHub vacterro/saipen): archive/pre-rebirth-main-2026-12-15 = 5ad7c931e = main as of 2026-12-15.
- Local 8.x main and legacy/8.x contain commits f9ac32673 and 7754ad54d (the key and env dumps), so they must not be pushed as they are. _SAIPEN/.git/hooks/pre-push refuses any push containing them and any push of the private archive refs (copy: _SAIPEN_ARCHIVE_8x/pre-push.guard). rebirth/0.0.1 has its own root (c1213d4ae) and passes.
