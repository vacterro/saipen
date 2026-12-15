"""SAIHANDOFF AGENT_DRIFT (SRC-476): machine-actionable recovery + claim truth.

DRIFT-001: a coverage refusal already carries its canonical recovery command
inside the owner diagnostic; the TOP-LEVEL answer must expose it instead of
leaving the caller to reverse-engineer the intake inbox.

DRIFT-002: a phase route is not ownership. A START that selects a workable
ticket while STATE.task is `none` must say claim_required and name
`saipen claim <id>` as the executable next action.
"""

from __future__ import annotations

import datetime as dt
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from test_campaign_continuation_assessment import _format_state  # noqa: E402
from test_hermetic_env import isolate_host_session  # noqa: E402
from test_t1363_zero_manual_entry import project  # noqa: E402

from saipen_engine import intake, operations, router  # noqa: E402

T0 = dt.datetime(2026, 10, 25, 12, 0, tzinfo=dt.timezone.utc)

BOARD_TODO = (
    "## DOING\n## TODO\n"
    "- [ ] T-1 [P1] do the thing | verify: exact local test\n"
    "## DONE\n## BLOCKED\n"
)


def setUpModule() -> None:
    isolate_host_session()


class ClaimExplicitnessTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="t2298-claim-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root = self.base / "project"
        (self.root / ".saipen").mkdir(parents=True)
        (self.root / ".saipen" / "LOG.md").write_text(
            "- 25.10.26 12:00 [E-100] [agent: tester] RUN: fixture -> PASS\n",
            encoding="utf-8",
        )

    def route(self, state_text: str, board_text: str = BOARD_TODO) -> dict:
        return router.route_next(
            state_text,
            board_text,
            pending_ops=[],
            conflict_ops=[],
            current_agent="tester",
            now=T0,
        )

    def test_start_route_names_the_claim_before_a_ticket_bearing_action(self):
        result = self.route(_format_state(phase="DONE", task="none"))
        self.assertEqual(result["action"], "PHASE SCOUT T-1", result)
        self.assertEqual(result["route_selected"], "T-1", result)
        self.assertEqual(result["claim_status"], "UNCLAIMED", result)
        self.assertTrue(result["claim_required"], result)
        self.assertFalse(result["claim_confirmed"], result)
        self.assertEqual(result["owner"], "", result)
        self.assertEqual(result["current_state_task"], "none", result)
        self.assertEqual(result["next_executable_action"], "saipen claim T-1", result)

    def test_a_claimed_ticket_lives_in_doing_and_routes_as_owned_work(self):
        # The confirmed-ownership form of the same ticket is a DOING claim with
        # STATE.task bound to it; routing then resumes that Work directly and
        # never asks for a second claim.
        board = (
            "## DOING\n"
            "- [/] T-1 [P1] do the thing | verify: exact local test"
            " | owner: tester | claim_time: 2026-10-25T11:55:00Z\n"
            "## TODO\n## DONE\n## BLOCKED\n"
        )
        result = self.route(
            _format_state(phase="BUILD", task="T-1", next_action='"PHASE BUILD T-1"'),
            board,
        )
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(result.get("ticket"), "T-1", result)
        self.assertEqual(result.get("action"), "PHASE BUILD T-1", result)
        self.assertNotIn("claim_required", result, result)


class LiftedRecoveryCommandTests(unittest.TestCase):
    def test_capture_refusal_exposes_the_owner_recovery_command_at_top_level(self):
        root = project(self)
        diagnostic = {
            "ok": False,
            "code": "SOURCE_UNRESOLVED",
            "receipt": "SRC-001",
            "detail": "the receipt has no contract",
            "canonical_next_command": (
                "saipen source req SRC-001 R001 requirement '<what the receipt asks for>'"
            ),
        }
        with mock.patch.object(intake, "capture", return_value=diagnostic):
            result = operations.user_request(
                root, "tester", "do a thing nobody can contract", priority="P1",
            )
        self.assertFalse(result.ok, result.to_dict())
        payload = result.to_dict()
        self.assertEqual(payload["receipt"], "SRC-001", payload)
        self.assertEqual(
            payload["canonical_next_command"], diagnostic["canonical_next_command"], payload
        )
        self.assertIs(payload["diagnostic"], diagnostic, payload)


if __name__ == "__main__":
    unittest.main()
