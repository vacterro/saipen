---
title: A harness that reports total failure is usually the broken part
kind: trap
status: fact
tags: testing,harness,windows
created: 2026-12-15T15:12:04Z
updated: 2026-12-15T15:12:04Z
---

On Windows subprocess.run(["bash",...]) can hit the WSL stub in System32 and run nothing; matching internal keys or "FAIL" in prose also fakes totals. A real defect is rarely total; a misconfigured instrument often is. Before believing a negative, run a control with a known answer; if it is silent, fix the instrument. Invoke git-bash by full path. Source: 8.x traps.md.
