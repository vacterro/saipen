"""T-2358: an externally blocked crew circuit is not an execution failure.

RED (pre-fix): the second identical CREW_BLOCKED carrier whose reason names
closure-blocking tickets was reported as `CREW_STALLED` with "this is an
execution/conformance failure, not a user-action requirement" -- while the
same state is classified WAIT_EXTERNAL by the automation transport (T-2343)
and its resolution needs the named operator/external action.

GREEN: that shape reports a truthful non-stall boundary naming the tickets on
every call and records no stall history; a genuinely actionable carrier
repeated still yields CREW_STALLED, so the real mechanism is not weakened.
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import saipen as CLI  # noqa: E402
from saipen_engine import liveness as L  # noqa: E402


class _Result:
    """The production Result shape: `code` is an ATTRIBUTE, data is the payload."""

    def __init__(self, data: dict, code: str = "") -> None:
        self.data = data
        self.code = code


def _blocked_carrier() -> _Result:
    return _Result(
        {
            "reason": "closure-blocking ticket(s): T-1, T-2",
            "plan": {
                "crew_complete": False,
                "action_required": True,
                "first_unsatisfied": "SC-7",
                "stages": [
                    {
                        "stage": "SC-7",
                        "state": "UNSATISFIED",
                        "action": None,
                        "reason": "closure-blocking ticket(s): T-1, T-2",
                    }
                ],
            },
            "action": {},
            "action_fingerprint": "a" * 32,
        },
        code="CREW_BLOCKED",
    )


class CrewBlockedLivenessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="t2358-"))
        (self.root / ".saipen").mkdir()
        self.addCleanup(shutil.rmtree, self.root, True)

    def test_an_external_block_is_a_truthful_non_stall(self) -> None:
        for _ in range(2):
            payload = CLI._crew_liveness(
                self.root, _blocked_carrier(), capability=None, dry_run=False
            )
            block = payload.get("liveness") or {}
            self.assertFalse(block.get("stalled"), block)
            self.assertEqual(block.get("verdict"), "CREW_BLOCKED_EXTERNAL")
            self.assertEqual(block.get("blocked_by"), ["T-1", "T-2"])
            self.assertNotIn("execution/conformance failure", block.get("detail", ""))
        self.assertFalse(
            (self.root / L.CACHE_REL).exists(),
            "the external boundary must not leave a stall history",
        )

    def test_a_repeated_actionable_carrier_still_stalls(self) -> None:
        carrier = _Result(
            {
                "action_fingerprint": "b" * 32,
                "plan": {"crew_complete": False, "action_required": True},
            },
            code="CREW_ACTION",
        )
        first = CLI._crew_liveness(
            self.root, carrier, capability=None, dry_run=False
        )
        self.assertEqual(first, {})
        second = CLI._crew_liveness(
            self.root, carrier, capability=None, dry_run=False
        )
        self.assertTrue((second.get("liveness") or {}).get("stalled"))


if __name__ == "__main__":
    unittest.main()
