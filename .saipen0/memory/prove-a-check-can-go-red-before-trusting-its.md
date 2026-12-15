---
title: Prove a check can go red before trusting its green; repeat controls
kind: convention
status: fact
tags: testing,mutation,red-control
created: 2026-12-15T15:12:04Z
updated: 2026-12-15T15:12:04Z
---

A green result also describes a check that cannot fail. Break the guarded property, see the specific test go red, restore, see green. Repeat new tests and mutation controls and compare the red names: one run can be a coin flip (an assertion on the order of same-second records passed 6 of 12 runs in 8.x). Assert membership/canonical equality, never a position in an engine-ordered list. Done for 0.0.1: stale-fingerprint, untracked-content, stop-progress and held-file mutations each went red. Source: 8.x cards/red-control-before-green.md, a-control-run-once-counts-a-coin-flip.md.
