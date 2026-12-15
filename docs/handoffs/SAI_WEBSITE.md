# SAI_WEBSITE - SAIHANDOFF - REBUILD SAIPEN SECTION FOR 0.0.1

STATUS 2026-12-15: `vacterro/saipen` `main` is SAIPEN 0.0.1; 8.x is archived on `archive/saipen-8.1.3-public` (tag `archive/saipen-8.1.3-public-final`) and `archive/pre-rebirth-main-2026-12-15` (commit `5ad7c931e`). This handoff covers the website only. `.saipen/` is left to the project's own migration.

XXII 2026-12-15: the owner decided to strike the 8.x SAIPEN content and rebuild the section.
XXIII 2026-12-15: the rebuilt section documents 0.0.1 as the product, the 8.x pages are kept separately as history (not deleted), `canonical:sync` is repaired, and the site states the limits of 0.0.1 as plainly as what it does. This repository's own agent does the work. Drafted with a DeepSeek worker, every FACT checked against the repository.

EXECUTOR: SAI website maintainer. Repository: `_HTML/_SAI_WEBSITE` (Astro, GitLab).

FACT
- `package.json`: `canonical:sync` runs `node scripts/sync-canonical.mjs`; `validate:canonical` runs `node scripts/validate-canonical.mjs`; `build`, `check`, `lint`, `validate:content`, `validate:registry`, `site:doctor` are CI gates.
- `scripts/sync-canonical.mjs`: defaults `SAIPEN_REF` to `main`; fetches `saipen/REGISTRY.json`, `extensions/schemas/state.schema.json`, `extensions/adapters/registry.json`, `VERSION`, and `referenceSources()` docs; writes `src/data/canonical/{registry,stateSchema,adapters,meta,documentation}.json`; validates the snapshot. Once `main` is 0.0.1 these paths are absent, so sync fails.
- `sources.json`: `saipen.protocol.registry`, `saipen.protocol.state-schema`, `saipen.protocol.adapters`, `saipen.protocol.meta` and `saipen.reference.*` point at `github.com/vacterro/saipen/blob/main/...` with `refresh: npm run canonical:sync`; `site.project-memory` points at `.saipen` (adapter `volatile`).
- `.github/workflows/ci.yml`: runs `npm run build`, `check`, `lint`, `validate:themes`, `validate:canonical`, `validate:content`, `validate:registry`, `site:doctor`, `i18n:validate`, `test:engine`, `i18n:scale`, `validate:baselines`; it does not run `canonical:sync`, so CI uses committed snapshots offline.
- Committed snapshots: `src/data/canonical/registry.json`, `stateSchema.json`, `adapters.json`, `meta.json`, `documentation.json`. 8.x spec/compatibility/download surfaces include `src/pages/spec/[version]/*.astro`, `src/pages/spec/latest/`, `src/pages/spec/index.astro`, `src/pages/compatibility/index.astro`, `src/pages/downloads/index.astro`.
- 8.x docs pages (28 pages, 161 mentions), all under `src/content/docs/`: `docs/protocol` 7/23 (`checkpointing.md`, `concurrency.md`, `goal-mode-and-maintenance.md`, `lifecycle.md`, `routing.md`, `verification.md`, `wait-boundaries.md`); `docs/concepts` 8/28 (`board-and-tickets.md`, `claims-and-ownership.md`, `knowledge.md`, `log-and-events.md`, `modes-and-capabilities.md`, `project-memory.md`, `state-and-next-action.md`, `work-and-attempts.md`); `docs/evidence` 2/5 (`guarantees.md`, `overview.md`); `docs/recovery` 3/11 (`corrupt-state.md`, `interrupted-work.md`, `overview.md`); `docs/operation` 2/22 (`commands.md`, `hosts-and-install.md`); `getting-started` 4/51 (`introduction.md`, `mental-model.md`, `quickstart.md`, `why-saipen.md`); `reference` 2/21 (`faq.md`, `glossary.md`).
- Blog 4 pages/17 mentions: `src/content/blog/a-gate-must-prove-it-can-fail.md`, `how-saipen-is-built.md`, `memory-beside-the-project.md`, `no-antialiasing-on-the-web.md`. Changelog 5 pages/7 mentions: `src/content/changelog/1.0.0.md`, `1.1.0.md`, `1.2.0.md`, `1.4.0.md`, `1.5.0.md`.
- `.saipen/` is the site's own 8.x project memory (`sources.json` `site.project-memory`); it is bookkeeping, not site content.

PROBLEM
The site documents 8.x in depth and canonical sync defaults to `main`. Once `main` is 0.0.1, sync fails and 8.x pages present retired mechanics as current. The SAIPEN section must be rebuilt for 0.0.1 without breaking the rest of the site or deleting `.saipen/`.

DO
1. Repair `canonical:sync`. Drop the three 8.x sources (`saipen.protocol.registry`, `saipen.protocol.state-schema`, `saipen.protocol.adapters`) and the `saipen.reference.*` entries whose files are gone from `main`; point the current product at what 0.0.1 `main` publishes (`README.md`, `LICENSE`, `docs/INTERFACE.md`, `docs/BENCHMARK.md`). Historical snapshots, if a historical page needs them, are pinned to `archive/saipen-8.1.3-public`, never to `main`. `SAIPEN_REF=main npm run canonical:sync` must succeed again; `validate:canonical` stays offline over committed snapshots.
2. Keep the 8.x documentation as history, separately: move the 28 docs pages and the spec/compatibility/download surfaces listed in FACT under one historical section (for example `/history/saipen-8/...`), each marked "SAIPEN 8.x, archived" with a link to `https://github.com/vacterro/saipen/tree/archive/saipen-8.1.3-public`. Old URLs redirect to their historical page, or to the 0.0.1 page that replaces them; no 404s.
3. Write the current SAIPEN section from the 0.0.1 README and INTERFACE only: what it keeps (`.saipen0/goal.md`, `state.md`, `memory/*.md`, `checks.log`, `style.md`), use (`saipen init`, `goal set`, `checkpoint`, `remember`, `recall`, `check`, `goal done`, `saipen`), hosts (Claude Code hooks; other hosts via `saipen` or `AGENTS.md`), `saipen json` schema `saipen.v1`, coming from 8.x (`import-legacy`, both generations side by side), turning it off by renaming `.saipen0/` to `.saipen0-off/`.
4. Give the limits the same weight as the features, in the README's words: the Stop hook continues work only inside a running host session (nothing runs when it ends); a check proves only what its command tested on that tree; the fingerprint does not see ignored files, uninitialized submodules or changes git misreports; Claude Code is the only host with hooks, others call `saipen` themselves; what was deliberately left out (phases, crews, receipts, a universal gate, services, databases). Numbers only from `docs/BENCHMARK.md`, with its conditions.
5. Blog and changelog posts stay as dated history with a one-line "describes SAIPEN 8.x" note. Site UI rules stay. The site's own `.saipen/` is the project's bookkeeping: leave it to the project's own migration, never delete it in this work.

ACCEPT
- `npm run build`, `check`, `validate:content`, `validate:registry`, `site:doctor` and the internal link check pass.
- `SAIPEN_REF=main npm run canonical:sync` succeeds against 0.0.1 `main`; `validate:canonical` passes with the network off; no source points at an 8.x path on `main`.
- Every 8.x page is reachable under the historical section, marked archived; every old URL answers with a redirect, none with 404.
- No current page presents phases, tickets, board, claims, receipts, `REGISTRY.json`, the state schema or the adapters registry as part of SAIPEN today.
- Every claim in the current section can be found in the 0.0.1 README, INTERFACE or BENCHMARK; the limits of item 4 are on the site.
- `.saipen/` unchanged.
