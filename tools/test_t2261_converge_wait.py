"""T-2261: a converge-conformance WAIT whose premise is measurably false must not bind.

Measured live on 2026-11-28: closing a ticket in converge mode persisted
`WAIT: blocked -- crew entry is refused by the conformance gate on the current
receipt` while the closure's own STATE write is what invalidated the receipt.
After `saipen validate` answered VALID/CURRENT_PASS, `saipen crew` was accepted,
but `continue` and `next` restated the WAIT, `claim` and `ticket unblock`
refused WAIT_BLOCKED, and no command could rewrite `next_action` -- the only
writer is the closure projection, which re-invalidates the receipt first.

The route wrapper owns the root, so it can re-ask the gate the WAIT replaced:
when the gate accepts that route now, the WAIT is stale and the route is the
answer.

Run standalone:
    python tools/test_t2261_converge_wait.py
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import router  # noqa: E402

CREW_WAIT = (
    "WAIT: blocked -- crew entry is refused by the conformance gate on the "
    "current receipt; run the remediation that saipen status names and "
    "refresh the receipt"
)
CONTINUE_WAIT = (
    "WAIT: blocked -- continuation is refused by the unaccepted conformance "
    "red on the current receipt; run the remediation that saipen status "
    "names and refresh the receipt"
)


def state(next_action: str) -> str:
    return (
        "---\n"
        "phase: DONE\n"
        "task: none\n"
        f'next_action: "{next_action}"\n'
        "blocker: none\n"
        "transition_from: SHIP\n"
        "saipen_version: 8\n"
        "schema_version: 3\n"
        'last_event: 1\n'
        'style_contract: ded-069a4c52\n'
        "saipen_home: .\n"
        "agent: test-agent\n"
        "mode: full\n"
        'updated: "2026-11-28T00:00:00Z"\n'
        "requires:\n  - filesystem\n"
        "execution_intent: converge\n"
        "converge_target: crew\n"
        "---\n"
    )


BOARD = (
    "## DOING\n"
    "## TODO\n"
    "- [ ] T-9100 [P2] queued review | verify: it holds\n"
    "## DONE\n"
    "## BLOCKED\n"
)


class StaleConvergeWaitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_a_wait_the_gate_now_accepts_routes_instead_of_restating(self):
        with mock.patch.object(router, "gate_route", lambda *a, **k: None):
            result = router.route_next_result(self.tmp.name, state(CREW_WAIT), BOARD)
        self.assertTrue(result.ok, result.to_dict())
        self.assertEqual(result.data.get("action"), "saipen crew", result.data)

    def test_a_wait_the_gate_still_refuses_stays_a_stop(self):
        rewrite = {"ok": False, "code": "CONFORMANCE_STALE", "action": "saipen validate"}
        with mock.patch.object(router, "gate_route", lambda *a, **k: dict(rewrite)):
            result = router.route_next_result(self.tmp.name, state(CREW_WAIT), BOARD)
        self.assertFalse(result.ok, result.to_dict())
        self.assertNotEqual(result.code, "ROUTED")

    def test_an_ordinary_user_brake_is_untouched(self):
        with mock.patch.object(router, "gate_route", lambda *a, **k: None):
            result = router.route_next_result(
                self.tmp.name, state("WAIT: user brake -- ask the operator first"), BOARD
            )
        self.assertTrue(result.ok, result.to_dict())
        self.assertTrue(str(result.data.get("action", "")).startswith("WAIT:"), result.data)


if __name__ == "__main__":
    unittest.main(verbosity=2)
