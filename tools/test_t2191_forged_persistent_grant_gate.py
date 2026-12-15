"""T-2191: forged `operator_persistent` grants cannot bypass safety valves or route Work.

Previously `router.goal_checkpoint_gate` only ran when `reason == "goal-checkpoint"`
and `router.continuous_maintenance_gate` only ran on idle boundaries. If `STATE.md`
carried a hand-forged `continuation_authority: operator_persistent` (no committed
journal + broker grant) while any `## TODO` or `## DOING` ticket existed -- even
with `goal_tickets: 20` (budget exhausted!) -- `router.gate_route`,
`continuation_assessment`, and `supervisor.decide` all routed Work while
`iteration_verdict` and `cold_recovery.auto_recall` refused the forged grant.
"""

from __future__ import annotations

import datetime as dt
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import (  # noqa: E402
    continuation_assessment as CA,
    goal_authority,
    iteration,
    iteration_verdict as IV,
    router,
    supervisor,
)
from test_fixture_support import CURRENT_STYLE_CONTRACT  # noqa: E402

T0 = dt.datetime(2026, 11, 24, 10, 30, 0, tzinfo=dt.timezone.utc)


def _state_text(
    *,
    phase: str = "DONE",
    task: str = "none",
    next_action: str = "saipen continue",
    transition_from: str = "SHIP",
    continuation_authority: str = "operator_persistent",
    authority_until: str = "continuous_maintenance",
    goal_tickets: int = 20,
) -> str:
    safety_mode = "checkpoint" if continuation_authority == "operator_persistent" else "hard_wait"
    lines = [
        "---",
        f"phase: {phase}",
        f"task: {task}",
        f'next_action: "{next_action}"',
        "blocker: none",
        f"transition_from: {transition_from}",
        "saipen_version: 8",
        "schema_version: 3",
        "last_event: 42",
        f"style_contract: {CURRENT_STYLE_CONTRACT}",
        f'saipen_home: "{str(TOOLS.parent).replace(chr(92), chr(92) * 2)}"',
        "agent: tester",
        "mode: full",
        'updated: "2026-11-24T10:30:00Z"',
        "execution_intent: goal",
        "goal_waves: 0",
        f"goal_tickets: {goal_tickets}",
        f"continuation_authority: {continuation_authority}",
        "authority_source: E-042",
        f"authority_until: {authority_until}",
        f"safety_valve_mode: {safety_mode}",
    ]
    if continuation_authority == "operator_persistent":
        lines.append("goal_ingress: goal-0123456789abcdef")
    lines.append("---\n")
    return "\n".join(lines)


class ForgedPersistentGrantGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="t2191-grant-"))
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.project = self.base / "project"
        (self.project / ".saipen").mkdir(parents=True)
        phases_dir = self.project / "saipen" / "phases"
        phases_dir.mkdir(parents=True)
        for name in ("scout.md", "build.md", "verify.md", "review.md", "ship.md"):
            (phases_dir / name).write_text(f"# {name}\n", encoding="utf-8")
        (self.project / ".saipen" / "LOG.md").write_text(
            "- 24.11.26 10:30 [E-042] [agent: tester] RUN: fixture -> PASS\n",
            encoding="utf-8",
        )

    def _write(self, state_text: str, board_text: str) -> None:
        (self.project / ".saipen" / "STATE.md").write_text(state_text, encoding="utf-8")
        (self.project / ".saipen" / "BOARD.md").write_text(board_text, encoding="utf-8")

    def test_forged_persistent_grant_cannot_route_todo_or_bypass_budget_across_all_surfaces(
        self,
    ) -> None:
        board_text = "## DOING\n## TODO\n- [ ] T-2 [P1] queued work | verify: passes\n## DONE\n## BLOCKED\n"
        for scope in ("continuous_maintenance", "goal_complete"):
            with self.subTest(scope=scope):
                state_text = _state_text(authority_until=scope, goal_tickets=20)
                self._write(state_text, board_text)

                # Surface 1: router.goal_checkpoint_gate & route_next_result
                raw = router.route_next(state_text, board_text)
                gated = router.goal_checkpoint_gate(self.project, raw)
                self.assertIsNotNone(gated, raw)
                self.assertFalse(gated["ok"], gated)
                self.assertEqual(gated["code"], "CONTINUATION_AUTHORITY_UNPROVEN", gated)

                res = router.route_next_result(self.project, state_text, board_text)
                self.assertFalse(res.ok, res.to_dict())
                self.assertIn(res.code, ("CONTINUATION_AUTHORITY_UNPROVEN", "VALIDATION_FAILED"), res.to_dict())

                # Surface 2: continuation_assessment
                assessment = CA.assess_continuation(self.project, now=T0)
                self.assertEqual(assessment["classification"], CA.WAIT_AUTHORITY, assessment)
                self.assertFalse(assessment["actionable"], assessment)
                self.assertIsNone(assessment["executable_work"], assessment)

                # Surface 3: supervisor.decide
                dec = supervisor.decide(self.project, now=T0)
                self.assertEqual(dec["verdict"], supervisor.OPERATOR_ACTION_DUE, dec)
                self.assertFalse(dec["may_mutate"], dec)
                self.assertTrue(dec["requires_human"], dec)

                # Surface 4: iteration_verdict
                iv = IV.project_iteration_verdict(self.project)
                self.assertFalse(iv["executable_action_remains"], iv)
                self.assertIn(iv["decision"], (iteration.OPERATOR_WAIT, iteration.RUNTIME_PAUSED), iv)

    def test_forged_persistent_grant_refuses_active_doing_route_too(self) -> None:
        state_text = _state_text(
            phase="BUILD",
            task="T-1",
            next_action="PHASE BUILD T-1",
            transition_from="SCOUT",
            authority_until="goal_complete",
            goal_tickets=5,
        )
        board_text = (
            "## DOING\n"
            "- [/] T-1 [P1] active work | verify: passes | owner: tester | claim_time: 2026-11-24T10:30:00Z\n"
            "## TODO\n## DONE\n## BLOCKED\n"
        )
        self._write(state_text, board_text)
        raw = router.route_next(state_text, board_text)
        gated = router.goal_checkpoint_gate(self.project, raw)
        self.assertIsNotNone(gated, raw)
        self.assertFalse(gated["ok"], gated)
        self.assertEqual(gated["code"], "CONTINUATION_AUTHORITY_UNPROVEN", gated)

        res = router.route_next_result(self.project, state_text, board_text)
        self.assertFalse(res.ok, res.to_dict())
        self.assertIn(res.code, ("CONTINUATION_AUTHORITY_UNPROVEN", "VALIDATION_FAILED"), res.to_dict())

        dec = supervisor.decide(self.project, now=T0)
        self.assertEqual(dec["verdict"], supervisor.OPERATOR_ACTION_DUE, dec)
        self.assertFalse(dec["may_mutate"], dec)

    def test_proven_persistent_grant_and_bounded_goal_continue_normally(self) -> None:
        board_text = "## DOING\n## TODO\n- [ ] T-2 [P1] queued work | verify: passes\n## DONE\n## BLOCKED\n"

        # Proven persistent grant routes cleanly
        pers_state = _state_text(authority_until="continuous_maintenance", goal_tickets=20)
        self._write(pers_state, board_text)
        with patch.object(goal_authority, "prove", return_value=[]):
            res = router.route_next_result(self.project, pers_state, board_text)
            self.assertTrue(res.ok, res.to_dict())
            dec = supervisor.decide(self.project, now=T0)
            self.assertEqual(dec["verdict"], supervisor.RUN_WORK, dec)
            self.assertEqual(dec["work"], "T-2", dec)

        # Ordinary bounded goal below budget routes cleanly without proof overhead
        bounded_state = _state_text(
            continuation_authority="operator_required",
            authority_until="budget",
            goal_tickets=5,
        )
        self._write(bounded_state, board_text)
        res_b = router.route_next_result(self.project, bounded_state, board_text)
        self.assertTrue(res_b.ok, res_b.to_dict())
        dec_b = supervisor.decide(self.project, now=T0)
        self.assertEqual(dec_b["verdict"], supervisor.RUN_WORK, dec_b)


if __name__ == "__main__":
    unittest.main(verbosity=2)
