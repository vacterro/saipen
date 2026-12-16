---
title: Restoring a backup with its old mtime leaves the cargo build stale
kind: trap
status: fact
tags: rust,cargo,testing,mutation
created: 2026-12-15T15:36:04Z
updated: 2026-12-15T15:36:04Z
---

A mutation script restored src files with shutil.move from a .bak copied before the mutation; the restored file was older than the build made from the mutated source, so cargo reused the mutated binary and the restored suite failed (import tests: "cannot publish the import"). After restoring, touch the file (os.utime). Same for git checkout of old content under some tools. Found 2026-12-15 in scratchpad mut/mutate.py.
