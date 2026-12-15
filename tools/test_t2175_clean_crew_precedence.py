"""T-2175 (SRC-447): unfinished CLEAN phase outranks outer converge/crew intent.

Demonstrated lifecycle violation (pre-fix):
  * `router.route_next()` checked `execution_intent == 'converge' and
    converge_target == 'crew'` BEFORE checking `_MAINTENANCE_PHASES` (`CLEAN`,
    `MARKHUNT`), returning `saipen crew` over an unfinished `CLEAN` phase.
  * `crew._core_fixed_point()` explicitly requires Core phase `DONE`
    (`Core phase is 'CLEAN', not DONE`) and `crew._evaluate()` emits no action
    to finish `CLEAN`, creating a deadlock between `route_next -> saipen crew`
    and `crew -> SC-7 UNSATISFIED (action: None)`.
  * Separately, `_MAINTENANCE_PHASES` sat inside `if top is not None:`, so an
    unfinished `CLEAN` phase with an empty `## TODO` bypassed `PHASE CLEAN`.

Post-fix contract:
  * An unfinished `CLEAN` (or `MARKHUNT`) phase owns continuation (`PHASE CLEAN`
    / `saipen/phases/clean.md`) ahead of `queued_source`, `converge/crew`,
    `audit_inbox`, and `## TODO` selection, whether `## TODO` is empty or
    non-empty.
  * Persisted `execution_intent: converge` / `converge_target: crew` is
    preserved untouched and immediately resumes `saipen crew` once `CLEAN`
    legally exits to `DONE`.
  * The DFA itself is unchanged: `CLEAN -> SCOUT` stays illegal and
    `CLEAN -> DONE` stays legal.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import phases  # noqa: E402
from saipen_engine.router import route_next  # noqa: E402

_STATE_TEMPLATE = """---
phase: {phase}
task: none
next_action: "{next_action}"
blocker: none
transition_from: {transition_from}
saipen_version: 8
schema_version: 3
last_event: 10
style_contract: ded-069a4c52
agent: saipen-cli
mode: full
updated: "2026-11-24T00:00:00Z"
{extra}---
"""

_BOARD_WITH_TODO = """# Board
## DOING
## TODO
- [ ] T-1 [P2] queued work | verify: proof
## DONE
## BLOCKED
"""

_BOARD_EMPTY = """# Board
## DOING
## TODO
## DONE
## BLOCKED
"""


class CleanCrewConvergencePrecedenceTests(unittest.TestCase):
    def test_dfa_invariant_unchanged(self) -> None:
        self.assertFalse(phases.transition_legal("CLEAN", "SCOUT"))
        self.assertTrue(phases.transition_legal("CLEAN", "DONE"))

    def test_unfinished_clean_outranks_converge_crew_with_todo(self) -> None:
        state = _STATE_TEMPLATE.format(
            phase="CLEAN",
            next_action="PHASE CLEAN",
            transition_from="DONE",
            extra="execution_intent: converge\nconverge_target: crew\n",
        )
        routed = route_next(state, _BOARD_WITH_TODO)
        self.assertTrue(routed.get("ok"), routed)
        self.assertEqual(routed.get("action"), "PHASE CLEAN")
        self.assertEqual(routed.get("reason"), "phase-owns-continuation")
        self.assertEqual(routed.get("queued_ticket"), "T-1")
        self.assertEqual(routed.get("load"), "saipen/phases/clean.md")

    def test_unfinished_clean_outranks_converge_crew_with_empty_todo(self) -> None:
        state = _STATE_TEMPLATE.format(
            phase="CLEAN",
            next_action="PHASE CLEAN",
            transition_from="DONE",
            extra="execution_intent: converge\nconverge_target: crew\n",
        )
        routed = route_next(state, _BOARD_EMPTY)
        self.assertTrue(routed.get("ok"), routed)
        self.assertEqual(routed.get("action"), "PHASE CLEAN")
        self.assertEqual(routed.get("reason"), "phase-owns-continuation")
        self.assertNotIn("queued_ticket", routed)
        self.assertEqual(routed.get("load"), "saipen/phases/clean.md")

    def test_unfinished_clean_with_empty_todo_under_normal_intent_does_not_skip_clean(self) -> None:
        state = _STATE_TEMPLATE.format(
            phase="CLEAN",
            next_action="PHASE CLEAN",
            transition_from="DONE",
            extra="",
        )
        routed = route_next(state, _BOARD_EMPTY)
        self.assertTrue(routed.get("ok"), routed)
        self.assertEqual(routed.get("action"), "PHASE CLEAN")
        self.assertEqual(routed.get("reason"), "phase-owns-continuation")
        self.assertEqual(routed.get("load"), "saipen/phases/clean.md")

    def test_unfinished_clean_outranks_queued_explicit_source(self) -> None:
        state = _STATE_TEMPLATE.format(
            phase="CLEAN",
            next_action="PHASE CLEAN",
            transition_from="DONE",
            extra="execution_intent: converge\nconverge_target: crew\n",
        )
        routed = route_next(
            state,
            _BOARD_EMPTY,
            queued_source={
                "receipt": "SRC-999",
                "action": "saipen start --receipt SRC-999",
                "detail": "queued explicit user Source",
            },
        )
        self.assertTrue(routed.get("ok"), routed)
        self.assertEqual(routed.get("action"), "PHASE CLEAN")
        self.assertEqual(routed.get("reason"), "phase-owns-continuation")

    def test_after_clean_exits_to_done_converge_crew_resumes(self) -> None:
        state = _STATE_TEMPLATE.format(
            phase="DONE",
            next_action="saipen crew",
            transition_from="CLEAN",
            extra="execution_intent: converge\nconverge_target: crew\n",
        )
        routed = route_next(state, _BOARD_WITH_TODO)
        self.assertTrue(routed.get("ok"), routed)
        self.assertEqual(routed.get("action"), "saipen crew")
        self.assertEqual(routed.get("reason"), "crew-converge")

    def test_partial_markhunt_retains_markhunt_continue_precedence(self) -> None:
        state = _STATE_TEMPLATE.format(
            phase="MARKHUNT",
            next_action="saipen markhunt",
            transition_from="DONE",
            extra="execution_intent: converge\nconverge_target: crew\n",
        )
        routed = route_next(state, _BOARD_EMPTY)
        self.assertTrue(routed.get("ok"), routed)
        self.assertEqual(routed.get("action"), "saipen markhunt")
        self.assertEqual(routed.get("reason"), "markhunt-continue")


if __name__ == "__main__":
    unittest.main(verbosity=2)
