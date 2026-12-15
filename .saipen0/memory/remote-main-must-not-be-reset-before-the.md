---
title: Remote main must not be reset before the consumer pins ship
kind: constraint
status: fact
tags: migration,zaicode,saipenview,release
created: 2026-12-15T16:13:56Z
updated: 2026-12-15T16:13:56Z
---

ZAICODE installs and updates SAIPEN from github main (ff-only). Its pin to archive/pre-rebirth-main-2026-12-15 lives on ZAICODE branch rebirth/saipen-8x-pin (31c8bd9f, install tests 59 ok, red control 5 FAIL); SAIPENVIEW CI pin on its branch rebirth/saipen-8x-pin (d70ac5b). Both must be merged, pushed and in a ZAICODE release (setup exe embeds the scripts) before main is replaced, and the replacement itself needs explicit owner authorization. Clones still on main move to the pin through the installer update; an unpinned clone sees "diverged", never a silent switch.
