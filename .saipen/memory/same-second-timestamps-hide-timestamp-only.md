---
title: Same-second timestamps hide timestamp-only changes in tests
kind: trap
status: fact
tags: testing,time
created: 2026-12-15T15:36:04Z
updated: 2026-12-15T15:36:04Z
---

now_utc has one-second resolution; two checkpoints in one second produce identical updated: lines, so a test that a re-stamped checkpoint is "not progress" passed even with the guard removed. Force the change deterministically (rewrite the timestamp in the file) instead of sleeping. Test: restamped_checkpoints_and_talk_are_not_progress.
