---
title: Give child-process text an explicit UTF-8 encoding; test under a narrow locale
kind: trap
status: fact
tags: windows,encoding,subprocess,tests
created: 2026-12-15T15:12:04Z
updated: 2026-12-15T15:12:04Z
---

Text-mode subprocess I/O uses the host locale (cp1251 here): Estonian letters and box glyphs break. Pass bytes or encoding="utf-8" + errors. Tests that set PYTHONUTF8=1 hide the failure; add a control without it. Rust side: Command output is bytes, decode lossily on purpose. Source: 8.x cards/tests-mask-the-host-locale.md (T-1558).
