---
title: Git EOL conversion rewrites even untracked files and breaks byte digests
kind: trap
status: fact
tags: git,eol,windows,evidence
created: 2026-12-15T15:12:04Z
updated: 2026-12-15T15:12:04Z
---

Git for Windows ships core.autocrlf=true; git stash -u / pop rewrites untracked files with CRLF. A path whose exact bytes are evidence must be -text, not just eol=lf. Before calling a digest mismatch corruption, check whether CRLF->LF reproduces it. This repo: .gitattributes "* text=auto eol=lf"; the check fingerprint hashes git diff output, not raw files. Source: 8.x cards/git-eol-conversion-breaks-byte-bound-evidence.md (measured in AUDAPACK, T-1508).
