---
title: The stored GitHub token cannot push workflow files
kind: trap
status: stale
tags: git,github
created: 2026-12-15T17:35:47Z
updated: 2026-12-15T17:51:23Z
note: 2026-12-15 evening: the owner re-authorized gh with the workflow scope; the SAIPENVIEW pin is on main
---

gh/git credential on this machine lacks the workflow scope: any push that changes .github/workflows/* is refused (SAIPENVIEW CI pin, 2026-12-15). Owner fixes it with gh auth refresh -h github.com -s workflow; never work around it.
