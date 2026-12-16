---
title: Where the 8.x generation is archived
kind: reference
status: fact
tags: archive,git,security
created: 2026-12-15T16:13:56Z
updated: 2026-12-15T18:06:03Z
---

- Private, complete: V:\___VAC\__K\__CODE\_AI_STUFF_AGENTIC\_SAIPEN_ARCHIVE_8x\saipen-8.x-full-history.bundle (git bundle --all, sha256 c5ef7bd5...; README there). The EXA key in its history was rotated by the owner (old key dead, 2026-12-15); env dumps, local DBs and personal data remain: never publish.
- Local branch archive/saipen-8.1.3 (= tag archive/saipen-8.1.3-final, 5485271b3) in _SAIPEN: full final state, same problem, never push.
- Public on GitHub vacterro/saipen (pushed 2026-12-15): archive/saipen-8.1.3-public + tag archive/saipen-8.1.3-public-final (bfe92054a, sanitized, rescanned before the push), archive/pre-rebirth-main-2026-12-15 (5ad7c931e, the last 8.x main and the rollback target for main).
- Local 8.x main and legacy/8.x contain f9ac32673 and 7754ad54d: never push. _SAIPEN/.git/hooks/pre-push refuses them and the private archive refs. rebirth/0.0.1 (= GitHub main) has its own root and passes.
