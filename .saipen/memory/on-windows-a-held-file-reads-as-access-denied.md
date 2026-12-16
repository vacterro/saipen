---
title: On Windows a held file reads as access denied, not as missing
kind: trap
status: fact
tags: windows,io,atomic-write
created: 2026-12-15T15:12:04Z
updated: 2026-12-15T15:12:04Z
---

A rename over a file another process holds without delete sharing, and an open racing that rename, both fail as access denied / sharing violation. Treating that as "absent" gives false negatives. Retry by number of looks (5 ms doubling to 50 ms, 40 looks ~1.8 s; 8 looks lost 4% under load in 8.x measurements); answer NotFound at once. Implemented in src/store.rs patient(), test write_and_read_wait_out_a_briefly_held_file (red without the retry). Source: 8.x cards/windows-replace-read-sharing-race.md (T-1500, T-1648).
