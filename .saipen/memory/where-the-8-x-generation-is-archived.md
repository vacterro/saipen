---
title: Where the 8.x generation is archived
kind: reference
status: fact
tags: archive,git,security
created: 2026-12-15T16:13:56Z
updated: 2026-12-16T22:51:33Z
---

- Museum, private, read-only, complete: V:\___VAC\__K\__CODE\ARCHIVE\SAIPEN-8x\ (README.md there). git/: saipen-8.x-full-history.bundle (git bundle --all, sha256 c5ef7bd5...) and the uncommitted-work bundles of 2026-12-16 and -17; machine-retirement-20261216.7z (the rollback store with manifest and restore.py); checkout-8x-_SAIPEN-leftovers.7z (the 8.x checkout's store keep-set legacy-8x 98.9 MB, _work, audit, bin); user-profile-leftovers-20261217.7z; instruction files before 2026-12-17. The EXA key in the history was rotated by the owner (old key dead, 2026-12-15); env dumps, local DBs and personal data remain: never publish.
- In this repo: legacy/8.x (f21905a00, the last local 8.x main), archive/saipen-8.1.3 (= tag archive/saipen-8.1.3-final, 5485271b3), archive/8x-uncommitted-2026-12-16 (e4521213c) and -17 (2ecaf6276): private, never push.
- Public on GitHub vacterro/saipen (pushed 2026-12-15): archive/saipen-8.1.3-public + tag archive/saipen-8.1.3-public-final (bfe92054a, sanitized), archive/pre-rebirth-main-2026-12-15 (5ad7c931e, the last 8.x main and the rollback target for main).
- The 8.x refs contain f9ac32673 and 7754ad54d: never push. .git/hooks/pre-push refuses them and the private archive refs. main (the 0.x line, = GitHub main) has its own root and passes.
