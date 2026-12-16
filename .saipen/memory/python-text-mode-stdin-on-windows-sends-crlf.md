---
title: Python text-mode stdin on Windows sends CRLF
kind: trap
status: fact
tags: python,windows,git
created: 2026-12-15T16:13:56Z
updated: 2026-12-15T16:13:56Z
---

subprocess.run(..., input=str, text=True) on Windows translates \n to \r\n on the child's stdin. git update-index --index-info then prints "Ignoring path X" for every line (the path ends in \r) and exits 0, so the written tree silently equals the base. Pass bytes (input=s.encode()), and check the resulting diff, not the exit code.
