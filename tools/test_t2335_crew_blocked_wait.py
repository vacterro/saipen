"""T-2335: a blocked crew circuit is a closed WAIT, not a runnable action.

The measured live defect: with execution_intent=converge/converge_target=crew,
`continue`/`status` reported action `saipen crew` as RUNNABLE and the host
auto-kicked the model, while `saipen crew` itself answered CREW_BLOCKED (SC-7
blocked by closure-blocking tickets). The circuit's own predicate now decides:
a blocked plan yields `WAIT: blocked -- ...` naming the tickets, an actionable
or complete plan is not a wait.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import continuation, crew  # noqa: E402
from saipen_engine.state import parse_wait  # noqa: E402

STATE = {"phase": "DONE", "task": "none", "next_action": "saipen crew"}

class CrewBlockedWaitTests(unittest.TestCase):
    """T-2335: a blocked circuit is a WAIT, not a runnable crew action."""

    def test_a_blocked_crew_plan_yields_the_closed_blocked_wait(self):
        from saipen_engine import crew
        from saipen_engine.state import parse_wait

        plan = {"crew_complete": False, "action_required": False}
        wait = crew.crew_blocked_wait(
            plan, ["closure-blocking ticket(s): T-2329, T-2331, T-2010"]
        )
        self.assertIsNotNone(wait)
        self.assertTrue(wait.startswith("WAIT: blocked -- "))
        self.assertIsNotNone(parse_wait(wait), wait)
        self.assertIn("T-2329", wait)
        projected = continuation.project(STATE, {"action": wait})
        self.assertEqual(projected["disposition"], continuation.OPERATOR_REQUIRED)
        self.assertFalse(projected["runnable"])
        self.assertTrue(projected["requires_operator"])

    def test_an_actionable_or_complete_crew_plan_is_not_a_wait(self):
        from saipen_engine import crew

        # T-2339: availability is the FIRST UNSATISFIED STAGE'S ACTION.
        self.assertIsNone(
            crew.crew_blocked_wait(
                {
                    "crew_complete": False,
                    "action_required": True,
                    "first_unsatisfied": "SC-2",
                    "stages": [
                        {"stage": "SC-2", "state": "UNSATISFIED", "action": {"action": "RUN_ROLE"}}
                    ],
                },
                ["closure-blocking ticket(s): T-1"],
            )
        )
        self.assertIsNone(crew.crew_blocked_wait({"crew_complete": True}))
        self.assertIsNone(crew.crew_blocked_wait(None))

    def test_a_blocked_stage_wins_over_the_incomplete_action_required_flag(self):
        # The live T-2335 bug: action_required is true for every unfinished
        # circuit, including the blocked one whose stage action is null.
        from saipen_engine import crew

        plan = {
            "crew_complete": False,
            "action_required": True,
            "first_unsatisfied": "SC-7",
            "stages": [
                {"stage": "SC-7", "name": "core-converge", "state": "UNSATISFIED", "action": None}
            ],
        }
        wait = crew.crew_blocked_wait(
            plan, ["closure-blocking ticket(s): T-2329, T-2331, T-2010"]
        )
        self.assertIsNotNone(wait, plan)
        self.assertIn("T-2329", wait)
        # A plan with no stage information keeps the documented fallback.
        self.assertIsNone(crew.crew_blocked_wait({"action_required": True}))

    def test_workable_work_is_a_route_not_an_external_wait(self):
        """T-2368: the external WAIT must never mask actionable tickets.

        Measured live: with three collected review tickets and the same
        closure-blocking tickets, `continue` answered OPERATOR_REQUIRED and hid
        the work, contradicting this function's own contract that ordinary
        workable tickets are not a crew-blocked boundary.
        """
        from saipen_engine import crew

        plan = {
            "crew_complete": False,
            "action_required": True,
            "first_unsatisfied": "SC-7",
            "stages": [
                {"stage": "SC-7", "name": "core-converge", "state": "UNSATISFIED", "action": None}
            ],
        }
        self.assertIsNone(
            crew.crew_blocked_wait(
                plan,
                ["workable TODO: T-2365, T-2366, T-2367", "closure-blocking ticket(s): T-2329"],
            ),
            "a workable TODO is a real circuit route",
        )
        self.assertIsNone(
            crew.crew_blocked_wait(
                plan, ["active DOING: T-2368", "closure-blocking ticket(s): T-2329"]
            ),
            "an active ticket is a real circuit route",
        )
        wait = crew.crew_blocked_wait(plan, ["closure-blocking ticket(s): T-2329"])
        self.assertIsNotNone(wait, "with no workable work the external boundary is the wait")


class CrewBlockedRouteTests(unittest.TestCase):
    """The router seam: a blocked plan becomes the WAIT, an actionable one does not."""

    def _board(self):
        return {
            "errors": [],
            "tickets": {
                "T-9": {
                    "id": "T-9",
                    "section": "## BLOCKED",
                    "fields": {"blocker": "BLOCKED_EXTERNAL -- x", "blocker_scope": "ticket"},
                }
            },
        }

    def test_blocked_plan_is_routed_as_the_closed_wait(self):
        from unittest import mock

        from saipen_engine import router

        blocked = {
            "crew_complete": False,
            "action_required": False,
            "first_unsatisfied": "SC-7",
            "stages": [
                {
                    "stage": "SC-7",
                    "name": "core-converge",
                    "state": "UNSATISFIED",
                    "reason": "closure-blocking ticket(s): T-9",
                    "action": None,
                }
            ],
        }
        state = {"execution_intent": "converge", "converge_target": "crew"}
        with mock.patch("saipen_engine.crew.crew_plan", return_value=blocked):
            routed = router.crew_blocked_route(state, self._board(), project_root="x")
        self.assertIsNotNone(routed)
        self.assertEqual(routed["reason"], "crew-blocked")
        self.assertEqual(routed["action_kind"], "wait")
        self.assertTrue(routed["action"].startswith("WAIT: blocked -- "))
        self.assertIn("T-9", routed["action"])

    def test_actionable_complete_or_pure_plans_are_not_a_wait(self):
        from unittest import mock

        from saipen_engine import router

        state = {"execution_intent": "converge", "converge_target": "crew"}
        actionable = {"crew_complete": False, "action_required": True, "action": {"action": "RUN_ROLE"}}
        with mock.patch("saipen_engine.crew.crew_plan", return_value=actionable):
            self.assertIsNone(router.crew_blocked_route(state, self._board(), project_root="x"))
        with mock.patch("saipen_engine.crew.crew_plan", return_value={"crew_complete": True}):
            self.assertIsNone(router.crew_blocked_route(state, self._board(), project_root="x"))
        self.assertIsNone(
            router.crew_blocked_route(state, self._board(), project_root=None)
        )
        non_converge = {"execution_intent": "normal"}
        self.assertIsNone(router.crew_blocked_route(non_converge, self._board(), project_root="x"))

