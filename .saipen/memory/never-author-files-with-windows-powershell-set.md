---
title: Never author files with Windows PowerShell Set-Content/Add-Content
kind: trap
status: fact
tags: windows,encoding,powershell
created: 2026-12-15T15:12:04Z
updated: 2026-12-15T15:12:04Z
---

PowerShell 5.1 -Encoding utf8 writes a BOM and re-encodes non-ASCII as cp1251-looking garbage. Use editor tools, or explicit UTF-8 without BOM: [IO.File]::AppendAllText(p, s, (New-Object Text.UTF8Encoding($false))), printf, or Python encoding="utf-8". Recovery: git checkout <tag> -- <file>. Source: 8.x KNOWLEDGE/traps.md.
