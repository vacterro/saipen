---
title: Only cc remains as a shortcut
kind: decision
status: fact
tags: shortcuts,hooks
created: 2026-12-15T16:13:56Z
updated: 2026-12-15T16:13:56Z
---

Owner decision 2026-12-15: of the 8.x shortcuts (gg, hh, ff, xx, cc, ccc, st, ...) only cc and Cyrillic сс survive. A whole-prompt cc means: resume the current goal and carry it to the end; cc <text> sets <text> as the goal and does the same. The old goal/cc/all variants are merged into this one cc. Do not add other shortcuts back without an owner request.
