---
title: Every bench step that runs saipen names the binary under test; no pinned default
kind: defect
status: fact
tags: bench,zaicode,harness
created: 2026-12-16T20:47:55Z
updated: 2026-12-16T20:47:55Z
---

2026-12-16 T6 F6a: zgui.cjs defaulted --saipen to the old pin saipen-pin-91fb79c8.exe while scenario G set up the project with b9973994 (canonical .saipen/); its saipen json returned nothing (tasks [], tree None) and G2 failed on the harness, not on ZAICODE. Fixed: zgui.cjs requires --saipen, zgui.ps1 -Saipen is mandatory, scenario_g.sh passes $ZEXE. When one check fails on a value the harness itself recorded as empty, read the harness first.
