---
title: Pass the chosen user profile explicitly to child processes
kind: trap
status: fact
tags: windows,installer,home,tests
created: 2026-12-15T15:12:04Z
updated: 2026-12-15T15:36:04Z
---

Git-bash HOME and Windows USERPROFILE / Path.home() can name different profiles. An 8.x test family redirected only HOME and its child rewrote the operator real launchers under USERPROFILE. Pass the anchor explicitly (here: SAIPEN0_HOME; tests set it per project and remove the 8.x SAIPEN_HOME) and give both profiles canaries in installer tests. Source: 8.x cards/a-child-must-receive-the-selected-profile.md (T-1683).
