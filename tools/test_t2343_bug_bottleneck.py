"""T-2343 / SRC-492: crew-blocked automation class and applicability facts cache.

BUG (fixed): `automation._routing_disposition` classified the router's
legitimate `crew-blocked` WAIT as INVALID because the closed `named` table
lacked the reason. A correct external wait must travel as WAIT_EXTERNAL with
no `next_command`, never as a fail-closed automation failure.

BOTTLENECK (measured, fix reverted): `crew._project_facts` walks the tree in
~2.5 s (58,939 files) on every `continue`/`status` while the crew target is
active. Caching it by source tree fingerprint was tried and reverted because
`crew_snapshot` also drives dry-run/read-only surfaces under a strict
"no byte written" contract (the T-2343 family caught it: 8 reds in the
zero-write and snapshot-stability suites). The walk is required inside the
observation window; the cost is documented, not cached away.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import automation  # noqa: E402


class CrewBlockedAutomationTests(unittest.TestCase):
    def test_crew_blocked_is_an_external_wait_not_invalid(self):
        routed = {
            "ok": True,
            "action": "WAIT: blocked -- crew convergence is blocked on closure-blocking ticket(s) T-1",
            "reason": "crew-blocked",
            "action_kind": "wait",
        }
        disposition, reason_code = automation._routing_disposition(
            routed, routed["action"], "crew-blocked"
        )
        self.assertEqual((disposition, reason_code), (automation.WAIT_EXTERNAL, "crew-blocked"))
        self.assertIsNone(automation._NEXT_COMMAND.get(disposition))

    def test_executable_crew_route_still_continues(self):
        disposition, _reason = automation._routing_disposition(
            {"ok": True, "action": "saipen crew", "reason": "crew-converge"},
            "saipen crew",
            "crew-converge",
        )
        self.assertEqual(disposition, automation.CONTINUE)


if __name__ == "__main__":
    unittest.main()
