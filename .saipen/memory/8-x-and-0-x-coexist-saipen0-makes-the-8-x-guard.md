---
title: 8.x and 0.x coexist: .saipen0/ makes the 8.x guard stand down
kind: decision
status: fact
tags: generation,hooks,migration
created: 2026-12-15T16:13:56Z
updated: 2026-12-15T16:13:56Z
---

Both generations stay installed during migration. The 8.x guard (saipen-guard.py of 2026-12-15 or later, in ~/.claude, ~/.codex, ~/.zcode hooks) returns no project root at or below a directory holding .saipen0/, so it injects nothing there; elsewhere 8.x protections are unchanged. The global CLAUDE.md "saipen protocol" section carries a SCOPE line saying the same. Rollback for one project: remove its .saipen0/. Pre-edit copies of the guards and CLAUDE.md were kept as session backups (scratch). The 0.x binary is never called through PATH: `saipen` on PATH is 8.x, the brief prints the full 0.x path.
