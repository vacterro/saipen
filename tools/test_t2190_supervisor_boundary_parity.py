"""T-2190: supervisor.observe / supervisor.decide enforce project-wide stops even when TODO/DOING work exists.

Previously `supervisor.observe()` computed:
    executable_work = workable[0] if workable else (executable_item if actionable else None)
and `supervisor.decide()` gated `(WAIT_AUTHORITY, SAFETY_STOP)` on `and not executable`,
while never stopping on STATE-level `WAIT:` (`reason == "wait"`) or `CONFORMANCE_STOP`.

Whenever a project hit a tripped safety valve (`SAFETY_STOP`), a STATE-level
operator WAIT (`WAIT: first-publish`, `WAIT: destructive-op`, etc.), an unproven
authority stop (`WAIT_AUTHORITY`), or a red conformance stop (`CONFORMANCE_STOP`)
while ANY `## TODO` or `## DOING` ticket remained on the board, `supervisor.decide()`
disagreed with `continuation_assessment` and returned `RUN_WORK` (`may_mutate=True`)
instead of `OPERATOR_ACTION_DUE` (`may_mutate=False`, `requires_human=True`).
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
    iteration,
    iteration_verdict as IV,
    supervisor,
)
from test_fixture_support import CURRENT_STYLE_CONTRACT  # noqa: E402
from test_hermetic_env import arm_goal_budget  # noqa: E402

T0 = dt.datetime(2026, 11, 24, 10, 0, 0, tzinfo=dt.timezone.utc)


def _make_state(
    *,
    phase: str = "DONE",
    task: str = "none",
    next_action: str = "saipen continue",
    blocker: str = "none",
    transition_from: str = "SHIP",
    extra: list[str] | None = None,
) -> str:
    lines = [
        "---",
        f"phase: {phase}",
        f"task: {task}",
        f'next_action: "{next_action}"',
        f"blocker: {blocker}",
        f"transition_from: {transition_from}",
        "saipen_version: 8",
        "schema_version: 3",
        "last_event: 42",
        f"style_contract: {CURRENT_STYLE_CONTRACT}",
        f'saipen_home: "{str(TOOLS.parent).replace(chr(92), chr(92) * 2)}"',
        "agent: tester",
        "mode: full",
        'updated: "2026-11-24T10:00:00Z"',
    ]
    if extra:
        lines.extend(extra)
    lines.append("---\n")
    return "\n".join(lines)



def setUpModule() -> None:
    # T-2271: this module's fixtures assert the ARMED goal-valve contract, while
    # the shipped registry default is off; pin the session switch for the module.
    arm_goal_budget()

class SupervisorProjectWideBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="t2190-sup-"))
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.project = self.base / "project"
        (self.project / ".saipen").mkdir(parents=True)
        (self.project / ".saipen" / "LOG.md").write_text(
            "- 24.11.26 10:00 [E-042] [agent: tester] RUN: fixture -> PASS\n",
            encoding="utf-8",
        )

    def _write(self, state_text: str, board_text: str) -> None:
        (self.project / ".saipen" / "STATE.md").write_text(state_text, encoding="utf-8")
        (self.project / ".saipen" / "BOARD.md").write_text(board_text, encoding="utf-8")

    def test_tripped_safety_valve_stops_supervisor_even_with_queued_todo_work(self) -> None:
        self._write(
            _make_state(
                phase="DONE",
                task="none",
                next_action="WAIT: safety valve reached (0 waves / 20 tickets) -- run 'cc' to continue",
                extra=[
                    "execution_intent: goal",
                    "goal_waves: 0",
                    "goal_tickets: 20",
                    "continuation_authority: operator_required",
                    "authority_source: E-042",
                    "authority_until: budget",
                    "safety_valve_mode: hard_wait",
                ],
            ),
            "## DOING\n## TODO\n- [ ] T-2 [P1] queued ticket | verify: passes\n## DONE\n## BLOCKED\n",
        )
        assessment = CA.assess_continuation(self.project, now=T0)
        self.assertEqual(assessment["classification"], CA.SAFETY_STOP)
        self.assertFalse(assessment["actionable"])

        obs = supervisor.observe(self.project, now=T0)
        self.assertEqual(obs["workable_work"], ["T-2"])
        self.assertIsNone(obs["executable_work"])

        dec = supervisor.decide(self.project, now=T0)
        self.assertEqual(dec["verdict"], supervisor.OPERATOR_ACTION_DUE)
        self.assertFalse(dec["may_mutate"])
        self.assertTrue(dec["requires_human"])

        iv = IV.project_iteration_verdict(self.project)
        self.assertFalse(iv["executable_action_remains"])
        self.assertIn(iv["decision"], (iteration.OPERATOR_WAIT, iteration.RUNTIME_PAUSED))

    def test_state_level_wait_stops_supervisor_even_with_doing_and_todo_work(self) -> None:
        self._write(
            _make_state(
                phase="SHIP",
                task="T-1",
                next_action="WAIT: first-publish -- confirm repository name and visibility",
                transition_from="REVIEW",
                extra=["execution_intent: normal"],
            ),
            (
                "## DOING\n"
                "- [/] T-1 [P1] publish task | verify: ok | owner: tester | claim_time: 2026-11-24T10:00:00Z\n"
                "## TODO\n"
                "- [ ] T-2 [P1] next queued task | verify: ok\n"
                "## DONE\n## BLOCKED\n"
            ),
        )
        assessment = CA.assess_continuation(self.project, now=T0)
        self.assertEqual(assessment["classification"], CA.WAIT_OPERATOR)
        self.assertEqual(assessment["reason"], "wait")

        obs = supervisor.observe(self.project, now=T0)
        self.assertIsNone(obs["executable_work"])

        dec = supervisor.decide(self.project, now=T0)
        self.assertEqual(dec["verdict"], supervisor.OPERATOR_ACTION_DUE)
        self.assertFalse(dec["may_mutate"])
        self.assertTrue(dec["requires_human"])

    def test_wait_authority_and_conformance_stop_override_queued_todo_work(self) -> None:
        self._write(
            _make_state(phase="DONE", task="none", extra=["execution_intent: normal"]),
            "## DOING\n## TODO\n- [ ] T-2 [P1] queued ticket | verify: passes\n## DONE\n## BLOCKED\n",
        )
        for cls, reason, expected_owner in (
            (CA.WAIT_AUTHORITY, "continuous-maintenance-unproven", ["OPERATOR_AUTHORITY"]),
            (CA.CONFORMANCE_STOP, "conformance-unhealthy", ["CONFORMANCE_REMEDIATION"]),
        ):
            fake = {
                "classification": cls,
                "actionable": False,
                "executable_work": None,
                "action": "saipen validate" if cls == CA.CONFORMANCE_STOP else "saipen status",
                "reason": reason,
                "detail": f"forced {cls}",
                "ticket": None,
                "requires_human": True,
                "quiescent": False,
                "effective_route": {},
                "raw_route": {},
                "continuous_maintenance_proven": False,
                "continuous_maintenance_claimed": False,
                "operator_work": [],
            }
            with self.subTest(classification=cls), patch.object(
                supervisor, "assess_continuation", return_value=fake
            ):
                obs = supervisor.observe(self.project, now=T0)
                self.assertIsNone(obs["executable_work"])
                dec = supervisor.decide(self.project, now=T0)
                self.assertEqual(dec["verdict"], supervisor.OPERATOR_ACTION_DUE)
                self.assertFalse(dec["may_mutate"])
                self.assertTrue(dec["requires_human"])
                self.assertEqual(dec["operator_work"], expected_owner)

    def test_independent_todo_work_still_outranks_ticket_scoped_blocked_external_gate(self) -> None:
        self._write(
            _make_state(phase="DONE", task="none", extra=["execution_intent: normal"]),
            (
                "## DOING\n## TODO\n"
                "- [ ] T-1 [P1] independent local work | verify: passes\n"
                "## DONE\n## BLOCKED\n"
                "- [ ] T-2 [P1] external gate | verify: x | blocker: BLOCKED_EXTERNAL -- wait "
                "| blocker_scope: ticket | retry_not_before: 2026-09-20T21:00:00Z\n"
            ),
        )
        dec = supervisor.decide(self.project, now=T0)
        self.assertEqual(dec["verdict"], supervisor.RUN_WORK)
        self.assertTrue(dec["may_mutate"])
        self.assertEqual(dec["work"], "T-1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
