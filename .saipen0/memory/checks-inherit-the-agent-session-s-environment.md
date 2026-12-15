---
title: Checks inherit the agent session's environment
kind: trap
status: fact
tags: check,claude
created: 2026-12-15T17:35:47Z
updated: 2026-12-15T17:35:47Z
---

saipen check runs the project's command with the caller's environment. Inside Claude Code that includes CLAUDE_CONFIG_DIR, which made two LIMISAW harnesses fail (account discovery, child env assertions) although the suite is green without it. A red check run from an agent session: rerun with the host variables unset before calling it a code failure.
