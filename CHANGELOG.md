# Changelog
> Older entries live in [CHANGELOG_ARCHIVE.md](CHANGELOG_ARCHIVE.md) -- this file keeps the most recent ~10.

## Unreleased -- 2026-12-11 -- Obstacles become permitted actions (T-2380, SRC-494)

- Self-heal retired history (SELF-HEAL-01): a LOG whose only damage is a child event citing a parent that no longer exists records its retention boundary once, on the first complete-history read, under the effective policy -- the protocol's built-in default when the operator wrote none. No `accept-history-loss` ceremony, no archaeology; duplicate, future-parent and hand-typed-head damage still refuses, a damaged operator policy fails closed and an explicit operator revocation still wins.
- Never block the operator's prompt on a stale host generation (SELF-HEAL-02): FRESHNESS-family failures (HOOK_STALE, RUNTIME_STALE, ...) admit degraded in every mode and spawn one detached, deduplicated `host repair`; forged/replayed capabilities and STRICT non-freshness failures still block.
- Make a bare `saipen host repair` converge: it repairs every `.claude`/`.claude-*` profile of the repaired home (never a foreign one) and starts the shared authority from a current copy, so one repair ends `HOST_REPAIRED` instead of `REPAIR_INCOMPLETE`.
- Constitution: AUTONOMY-01 (obstacles become permitted actions; only a genuine decision, a security conflict or an explicit operator gate stops work) and one fact / one owner; VERIFY gains ADVERSARIAL-01 (state invariants and try to break the solution before DONE).
- Retire the obsolete ceremony tests and pin the new contract in `tools/test_self_heal.py`.

## 8.1.3 -- 2026-11-29 -- The goal budget becomes a switch that ships off (T-2271)

- Replace the fixed 3-wave/20-ticket execution ceiling with one optional policy: `goal_authority.budget_policy` reads the session variable `SAIPEN_GOAL_BUDGET`, then the project's `.saipen/policy.json` -> `goal_budget`, then the registry default, and reports the configured ceilings beside the effective ones. Session overrides project overrides registry, and the shipped default is OFF, so an unarmed run continues until the objective is mature.
- Degrade malformed configuration open and out loud: an unreadable or invalid override names the broken file/variable in `problem`, is skipped, and the decision falls through to the next level, so a typo can neither arm a budget the operator did not request nor resurrect the historical cap.
- Make every cap consumer read the effective policy instead of the bare constant: `budget_exhausted`, the reconcile counter and tripped-valve repairs, the STATE binding brake, the iteration verdict, planner ticket allocation, and the validator's goal-budget section. A stale valve WAIT written under a now-disabled valve no longer brakes continuation and does not survive reconciliation.
- Keep the producer honest: `_trip_checkpoint` no longer records a tripped valve when the effective policy does not exhaust, and the cold route threads the consumer project root to the host adapter so a per-project override is read where it applies.
- Pin the switch with `test_t2271_goal_budget_toggle.py` (precedence, fail-open parse, producer, planner, router and host-adapter consumption) and keep the existing valve/idempotence oracles green with enforcement off by default: `t1614`, `t1619`, `t1857`, `t1859`, `t1861`, `t2190`, `audit_2026_08_27`, `t1933`.

## 8.1.2 -- 2026-11-26 -- A finished host turn no longer finishes the campaign (T-2232, T-2212)

- Install the ZAICODE turn-boundary iteration gate: the same hook artifact now owns `UserPromptSubmit` and `Stop`, asks the canonical `saipen iteration` verdict after every model turn, and answers the host's `continue: true` on `AUTO_KICK`. The next iteration runs in the same session with no manual `cc`; `OPERATOR_WAIT`, `VALID_TERMINAL`, a tripped valve and an unreadable verdict all allow the stop, and a Stop-hook re-entry whose STATE `last_event` did not move is refused as `SAIPEN_ITERATION_NO_PROGRESS`. The host keeps its own continuation bound.
- Record the owner selection instead of re-enabling the obsolete watcher: SAICONT targets only other projects and its last remote target stopped answering, `saipen-inject` publishes generations only, and `worker supervise` has no headless ZAICODE launch route to bind.
- Bind verification-cost environment identity to the record: the T-2212 report attributed the latest family record to a parent-launch digest (`9e1526c87c28d5ef`) while the record itself carries `6e91059357c29afa`. The addendum preserves the original bytes and shows both values per record; `verification_metrics` now exposes `environment_identities` and `python_versions` read from the record, so a future report cannot repeat the launch-side assumption.
- The 209a repeat is interpreter-mandatory (Python 3.14.10 to 3.11.9), not a second environment identity; both records carry the same canonical environment.
- Pin both repairs with focused controls: ten Stop-gate/installer tests, an installer-drift control, and a record-bound metrics control. The full family at the shipped tree reports no new red.
- Adopt the parallel remote hardening line at the release boundary: a STATE scalar carrying a physical record separator is refused instead of reopening the record, an unknown phase enum is rejected, the zero-hop hook policy has its own control, and the injector refuses before publication when any binding cannot be snapshotted -- a locked original is never recorded as absent, and same-named launchers in different directories keep separate bytes.

## 8.1.1 -- 2026-11-16 -- Gate-pinned rows and the ingest route (T-2070, T-2071)

- Keep a closed BOARD record that a PROMOTED future gate resolves as a slice under a `gate` retention guard, and admit such a record to the journaled row restore, so a scrub can no longer remove the implementation link a promoted gate reads. A gate record outlives the row it names; without this half a satisfied slice failed the core gate and no verb could put the row back.
- Accept a slice ticket absent from the live BOARD when the complete LOG holds a closing event for it, because the canonical scrub already requires that event before a closed row may leave. An unreadable ledger keeps the rule failing, and a live row still needs no ledger lookup.
- Stop the Audit Inbox route from owning `saipen audit ingest` for a layer whose linked Work is not DONE. The executor consumes CLOSED_PENDING_DELETE first and refuses with `SOURCE_UNRESOLVED`, so the route only handed out a command guaranteed to refuse while the validator blamed the honest next action.
- Pin all three repairs with focused tests, including red controls that disable the fix and observe the original failure.

## 8.1.0 -- 2026-10-04 -- Public installation and removal

- Make the documented install, set, cold continue, validate, uninstall, and reinstall lifecycle executable through the installed launchers on Windows, macOS, Linux, and Git Bash.
- Preserve instruction-file bytes, user settings and hooks, project memory, added files, and edited installed files during removal. Record per-file ownership instead of recursively deleting skill directories.
- Fix Git Bash removal of native hooks when Windows Python emits CRLF; preserve edited OpenCode guard artifacts.
- Integrate completed continuation, recovery, module-identity, evidence-cleanup, closure, and remediation fixes from the development branches. Leave unfinished source normalization and failed operator-WAIT work in their existing branches.
- Preserve exact project-memory bytes across checkouts. Validate exported closed quarantine records without requiring private bodies that are deliberately excluded; authority reads and recovery still require the originals.
- Refresh Quick Start with Python prerequisites, exact platform commands, installed terminal launchers, cold-start behavior, removal guarantees, and reinstall steps.
- Require successful validation of the exact tagged commit before GitHub creates a release. All runtime operations remain local and use Python's standard library.
- Name a root file outside the host's encoding the way a user sees it. Under `LC_ALL=C` the C runtime decodes each directory-entry byte with ASCII, so `os.listdir()` returns a non-ASCII filename surrogate-escaped and `[root-file-set]` printed those escapes instead of the name, which is the unreadable finding T-1475 exists to prevent.
- Report every failing test id in the CI unit gate, not only the ones the log tail kept. The family report carried an 8,000-character tail, so a run with 21 failures showed four names and hid the rest behind GitHub's log truncation.

## 8.0.2 -- 2026-10-02 -- A tree that actually runs (T-1582, T-1593)

The committed tree at the previous tag could not execute: 33 modules failed to import, so every command that touched them was dead on arrival. This release ships the accumulated `tools/` delta as four commits and restores the run.

- Fix the release-executor scenario fixture: its four journal events carried hand-authored operation ids, so `op_id_provenance` classified them as untrusted and the finish gate ignored the VERIFY boundary the harness had just written. The release-executor group goes from 106 PASS / 34 red to 140 PASS / 0 red, and the full scenario suite from 1197 PASS / 34 failures to 1231 PASS, exit 0.
- Give the sweep's `SYMLINK_EXTERNAL` control a reason that distinguishes a construction-time host-capability refusal (`WinError 1314`, the Windows symlink privilege) from a genuinely missing file or a moved anchor, reusing the same capability test the probe itself uses, so an honest `ProbeUnproven` cannot be misread as a missing artifact.
- Restore four modules the validator and its tests import at module level but which were never committed.
- Restamp the T-1589 style-contract subject with the fixture it imports.
- Verification: core-unit 4,623 checks, 0 red; scenario suite 1,231 PASS; ruff clean on the tracked surface.

## 8.0.1 -- 2026-09-08 -- Audit release integrity and bounded receipt lookups (T-1298, SRC-025)

- Preserve exact reviewed release identities, crew semantic applicability, and fail-closed audit transport authority.
- Bound settled-operation and conformance-lineage hot lookups and appends while retaining explicit deep validation.
- Centralize producer-gate severity policy and handle audit sweeps with zero runnable controls.
- Restore complete structured validator findings for debt consumers; a classifier failure makes the export unavailable instead of publishing partial evidence.
- Select the latest rebuilt conformance receipt by completion time and receipt identity, independently of filename order.
- Remove residual CLI handlers for unavailable source-recovery functions; keep unfinished debt commands and orchestration work outside this publication.

## 8.0.0 -- 2026-09-06 -- Distinct STOP Shortcut (T-1297, SRC-024)

STOP shortcut changes from `ss` to `st` because repeated-letter `ss`/`sss` caused STOP/STATUS ambiguity for agents. `sss` remains STATUS; old `ss` is retired fail-closed and performs no action. Long-form commands are unchanged.

## 7.257.0 -- 2026-09-06 -- The Run-to-Closure Producer Wave Closes Itself (T-1296, SRC-023)

The producer-side implementation order (audit/10.md) was largely satisfied by the v7.256.0 automation contract; this release adds what the audit explicitly demanded on top of it.

- Render the display-only `SAIPEN_CLOSURE_COMPLETE` line (with compact `audit=`/`source=` evidence) only when the mechanical disposition is COMPLETE; the JSON automation block stays byte-clean and remains the only machine truth.
- Add the missing deterministic test cases: an empty physical folder with an unsettled canonical intake (MISSING_AFTER_CAPTURE orphan) is not quiescent, DONE phase and empty board alone are insufficient, structural corruption is INVALID fail-closed, identical epoch + source yield byte-stable output, manual semantics outside Run to Closure are unchanged, and a real `saipen status --json` subprocess run writes zero project bytes.
- Add the §10 acceptance fixture: a disposable three-layer project driven through the real audit transport proves work → CONTINUE, first quiescence with a pre-boundary pass → not COMPLETE, a post-boundary fresh pass → COMPLETE, a new `audit/4.md` invalidates the prior closure and drifts the epoch, and after it drains a stale pass stays CONTINUE until a fresh pass restores COMPLETE.
- Document the contract in the smallest owners: the `automation.py` module docstring and one indexed KNOWLEDGE card naming that only the automation block is machine truth.
- Verification: 1,217 unit tests (one skip), 29 automation tests, ruff clean on the tracked surface, validator 0 FAIL / 27 known warnings.

## 7.256.1 -- 2026-09-06 -- Cross-Repository Wave 1 Closed By Its Own Deliverable (T-1295, SRC-022)

The external execution-order audit (audit/9.md) directed SAIPEN to implement the authoritative `saipen status --json` automation contract, prove audit quiescence and post-empty convergence, and ship tests. Wave 1 of that order is exactly the v7.256.0 deliverable: the contract shipped there with its 22 red controls, and the wave-2 consumer (SAITULS) is excluded from this repository's writable scope by the audit's own ordering.

- Capture audit/9.md as SRC-022, normalize its Wave-1 clause, and disposition it VERIFIED against the shipped v7.256.0 evidence (SRC-021 R1-R8 lineage), with the live CLI surface re-verified.
- No code change: the actionable content was already terminal; this release closes the audit layer's source receipt and consumes the transport file through the journaled inbox cleanup.
- Verification: SRC-022 coverage 1/1 terminal, `test_automation_block` 22/22 re-executed, validator 0 FAIL / 27 known warnings.

## 7.256.0 -- 2026-09-06 -- The Machine Surface Run-to-Closure Consumes (T-1294, SRC-021)

External transport automation (SAIPATCH) had no machine answer to "should I continue or stop": the only signals were human prose and a router verdict inside `saipen next`, so an automation loop could only guess. The SAIPEN ↔ SAIPATCH Run to Closure contract makes SAIPEN own that semantic truth and publishes it as a read-only projection.

- Add `saipen_engine/automation.py`: the `automation` block on `saipen status --json` carries the closed disposition vocabulary (CONTINUE | COMPLETE | WAIT_USER | WAIT_EXTERNAL | BLOCKED | INVALID) mapped from the same router verdict status already computes, `next_command` = `cc` exactly for CONTINUE and null otherwise, audit quiescence and a deterministic audit epoch from the transport's own classification, convergence currency from the canonical convergence verdict, and `completed_at` from the newest closure receipt when the gate passes.
- Implement the eight-condition COMPLETE gate (R5) with the race rule (R6): a consume event at or after the closure instant vetoes COMPLETE, same-minute stamp ambiguity fails closed, and a physically empty `audit/` is not sufficient (residue and missing-after-capture orphans veto quiescence).
- Enforce the pre-authorization limits (R7): a safety-valve WAIT keeps ordinary `cc` legal; user brake, manual-verify, destructive-op and first-publish are WAIT_USER; foreign-live progress is WAIT_EXTERNAL; read-only sessions and unreadable states are BLOCKED or INVALID with `next_command: null` — every projection failure fails closed, never into a healthy-looking block.
- Verification: 1,210 unit tests (two skips, 22 new), ruff clean on the tracked surface, validator 0 FAIL / 29 known warnings, live `status --json` block verified CONTINUE+`cc` while the audit layer is still active.
