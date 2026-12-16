---
title: Set time bounds from measured worst case plus headroom
kind: trap
status: fact
tags: timeouts,testing,hooks
created: 2026-12-15T15:12:04Z
updated: 2026-12-15T15:12:04Z
---

Bounds set when the subject was smaller turned healthy work into TIMEOUT failures in 8.x (a 5400 s family bound vs a 6880-7460 s run; a 15 s hook timeout vs 20 s cold). Measure cold, warm and concurrent, set the bound from the slowest plus headroom, write the measurement next to the bound. Retries do not fix a bound that is too small. Source: 8.x cards/a-bound-set-from-an-expectation-answers-no-to-success.md (T-1826).
