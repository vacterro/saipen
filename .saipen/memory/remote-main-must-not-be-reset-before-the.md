---
title: Remote main is SAIPEN 0.0.1 since 2026-12-15
kind: reference
status: fact
tags: migration,zaicode,saipenview,release
created: 2026-12-15T16:13:56Z
updated: 2026-12-16T21:31:15Z
---

GitHub vacterro/saipen main = 0.0.1 (a4998e306 by a leased single-ref push from 5ad7c931e, then fast-forwards). 2026-12-16 (SAIHANDOFF XXXVI, operator approved): main ceb8eb21e and rebirth/0.0.1 d7bf84ac9 both fast-forwarded to 4e7df3744; no force, no tag, no private archive ref. Local main is still 8.x (checked out in the _SAIPEN checkout); it moves with T21. Consumer pins shipped first: ZAICODE GitLab master 004a5eb0 (installer + setup exe), SAIPENVIEW main f0f3903. An 8.x clone is refused a fast-forward (unrelated histories), never switched silently. Rollback: git push --force-with-lease=refs/heads/main:<current main> github-backup 5ad7c931e2fed4913aac8e8969d5d7850c60d156:refs/heads/main. The SAI website's canonical:sync defaults to main and fails until its SAIPEN section is rebuilt (docs/handoffs/SAI_WEBSITE.md).
