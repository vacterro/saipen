---
title: Final 8.x retirement: delete legacy .saipen junk, then .saipen0 becomes .saipen
kind: note
status: fact
tags: 
created: 2026-12-15T19:12:00Z
updated: 2026-12-15T19:12:00Z
---

Owner decision 2026-12-15: when 0.x is mature and nothing reads 8.x, per project run import-legacy for the useful knowledge, delete the 8.x .saipen/ with its evidence folders (no museum of 8.x project output; the source history stays archived), then rename .saipen0/ to .saipen/. Needs a release that reads .saipen/ as its store; only safe once no 8.x runtime, guard or consumer can find the folder. Recorded in docs/MIGRATION.md step 9.
