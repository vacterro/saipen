---
title: Chain git tag after commit with &&
kind: trap
status: fact
tags: git,release
created: 2026-12-15T15:12:04Z
updated: 2026-12-15T15:12:04Z
---

A separate git tag statement runs even when the commit failed and tags the PREVIOUS commit; pushing a tag does not check what it points at. Happened twice in 8.x and shipped a wrong GitHub release once. Use: git commit ... && git tag -a vX -m ... && git push origin main && git push origin vX. Moving a published tag is a force-push: owner OK first. Source: 8.x traps.md.
