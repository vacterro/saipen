# SAI_WEBSITE - SAIHANDOFF - REBUILD SAIPEN SECTION FOR 0.0.1

STATUS 2026-12-15: `vacterro/saipen` `main` is SAIPEN 0.0.1; 8.x is archived on `archive/saipen-8.1.3-public` (tag `archive/saipen-8.1.3-public-final`) and `archive/pre-rebirth-main-2026-12-15` (commit `5ad7c931e`). This handoff covers the website only. `.saipen/` is left to the project's own migration.

XXII 2026-12-15: the owner decided to strike the 8.x SAIPEN content and rebuild the section. Drafted with a DeepSeek worker, every FACT checked against the repository.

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
1. Stop canonical sync depending on 8.x `main`. In `sources.json` remove `saipen.protocol.registry`, `saipen.protocol.state-schema`, `saipen.protocol.adapters`, `saipen.protocol.meta`, and the `saipen.reference.*` main-pinned sources (`README.md` and `LICENSE` exist on the new `main` and may point at it); update `scripts/sync-canonical.mjs` so the default `SAIPEN_REF` is not `main` and it no longer fetches the three 8.x files, `VERSION`, or reference docs from `main`. If a historical page needs an 8.x artifact, pin only that source to `archive/saipen-8.1.3-public` and mark the page historical. Keep `validate:canonical` offline over committed snapshots.
2. Remove or archive every 8.x docs page in `src/content/docs/**` listed in FACT, and the 8.x spec/compatibility/download surfaces that read the snapshot. Old URLs must resolve: redirect to the new SAIPEN 0.0.1 section or a short "SAIPEN 8.x is archived" page linking `https://github.com/vacterro/saipen/tree/archive/saipen-8.1.3-public`; no 404 storm. Do not leave 8.x mechanics as current.
3. Write the new minimal SAIPEN 0.0.1 section from the attached README and INTERFACE only: what it keeps (`.saipen0/goal.md`, `state.md`, `memory/*.md`, `checks.log`, `style.md`), use (`saipen init`, `goal set`, `checkpoint`, `remember`, `recall`, `check`, `goal done`, `saipen`), hosts (Claude Code hooks; other hosts via `saipen`/`AGENTS.md`), `saipen json` schema `saipen.v1`, and turning it off by renaming `.saipen0/` to `.saipen0-off/` without deleting memory. Mention `saipen import-legacy` only as in README. Make no claim the README/INTERFACE do not make; use numbers only from `docs/BENCHMARK.md` if used.
4. Keep `src/content/blog/*.md` and `src/content/changelog/*.md` as dated history; add a one-line "describes SAIPEN 8.x" note to each post that documents 8.x mechanics. Do not rewrite them as current docs.
5. Keep site UI rules from `SAIPEN UI.md` unchanged. Leave `.saipen/` untouched; it is project bookkeeping and belongs to the project's own migration (`saipen init` + `import-legacy`), never delete it in this work.

ACCEPT
- `npm run build` and `npm run check` pass.
- `npm run validate:canonical` passes with network disabled (committed snapshot only); `npm run canonical:sync` no longer defaults to 8.x `main` and does not fetch the three 8.x files from `main`.
- `npm run validate:content`, `npm run validate:registry`, and `npm run site:doctor` pass; internal link check passes.
- No page in `src/content/docs/**` states 8.x phases, tickets, board, claims, receipts, `REGISTRY.json`, state schema, or adapters registry as current.
- Every old 8.x docs/spec URL resolves to a redirect or the archived page; no 404 storm.
- New SAIPEN section contains only README/INTERFACE facts; any number is sourced from `docs/BENCHMARK.md`.
- `.saipen/` unchanged; no deletion.