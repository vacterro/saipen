"""T-2174: the floor-timeout oracle must stay cheap enough for routine runs.

The nine P0-A/B/C controls in ``test_t2163_floor_timeout_remeasure`` are
mandatory, but their synthetic stalls used the production 30 s / 60 s window
literally: three tests waited 31 s, 91 s and 31 s for a measured 214.8 s
module wall. The oracle may scale its controlled windows and stub lifetimes
together -- the verdict classes, the owned-tree kill and the fail-closed
refusal are what the controls prove, not the literal number of seconds.

This test pins the resulting wall contract as a subprocess measurement, so a
future change that restores host-scale waits fails here without a 35-minute
family run.
"""

from __future__ import annotations

import subprocess
import sys
import time
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import core_unit  # noqa: E402

TARGET = TOOLS / "test_t2163_floor_timeout_remeasure.py"
WALL_BUDGET_S = 90.0
EXPECTED_TEST_COUNT = 9


def _format_child_stderr(stderr: str, limit: int = 2000) -> str:
    """Indent child unittest output so its ==== / FAIL: headers stay opaque to core_unit.parse_output."""
    tail = (stderr or "")[-limit:]
    if not tail:
        return ""
    return "\n".join(f"  | {line}" for line in tail.splitlines())


class FloorTimeoutWallTests(unittest.TestCase):
    def test_child_failure_diagnostic_cannot_forge_unittest_headers(self):
        raw = (
            "....F....\n"
            + "=" * 70
            + "\nFAIL: test_5 (__main__.FloorTimeoutRemeasureTests)\n"
            + "-" * 70
            + "\nAssertionError: synthetic\n"
        )
        self.assertEqual(core_unit.parse_output(raw)["headers"], 1)
        formatted = _format_child_stderr(raw)
        self.assertEqual(core_unit.parse_output(formatted)["headers"], 0)
        self.assertIn("AssertionError: synthetic", formatted)

    def test_timeout_oracle_keeps_all_controls_inside_wall_budget(self):
        started = time.monotonic()
        result = subprocess.run(
            [sys.executable, str(TARGET)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        wall = time.monotonic() - started
        self.assertEqual(result.returncode, 0, _format_child_stderr(result.stderr))
        self.assertIn(f"Ran {EXPECTED_TEST_COUNT} tests", result.stderr)
        self.assertLess(
            wall,
            WALL_BUDGET_S,
            f"floor-timeout oracle wall {wall:.1f} s exceeded "
            f"{WALL_BUDGET_S:.0f} s; mandatory controls must not wait on "
            f"host-scale timeouts",
        )


if __name__ == "__main__":
    unittest.main()
