"""T-1521: an honest completed NO_FINDINGS audit can finish (T-1507).

`improve.derive_status` computed `fully_swept = bool(expected) and not missing`,
so coverage was vacuously complete for a report with ZERO findings and the
state machine still answered `complete`: the one correct answer an honest empty
audit can give was the one answer it could never reach, and the cycle could not
finish.

The rule is not "empty means swept". Coverage may be empty only when the report
really IS a terminal audit: at least one explicit `## RUN N` section, EVERY
declared run carrying the explicit NO_FINDINGS marker, and no structural parse
error. Blank text, a half-written run and an undisposed finding are all still
refused.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import improve  # noqa: E402

REPORT = "saipen_improve_A.md"
ROSTER = ""


def _status(report_text: str, sweep_text: str = "") -> dict:
    return improve.derive_status(REPORT, ROSTER, report_text, sweep_text, seat_id="seat1")


class EmptyAuditCompletion(unittest.TestCase):
    def test_an_honest_completed_empty_audit_is_swept(self) -> None:
        result = _status(
            "report_status: complete\n\n## RUN 1\nNO_FINDINGS\n"
        )
        self.assertTrue(result["swept"], result)
        self.assertEqual(result["visible"], "swept")
        self.assertEqual(result["missing"], [])

    def test_arbitrary_empty_text_is_not_a_terminal_audit(self) -> None:
        result = _status("")
        self.assertFalse(result["swept"], result)
        self.assertEqual(result["visible"], "expected")

    def test_a_completed_header_without_runs_is_not_a_terminal_audit(self) -> None:
        result = _status("report_status: complete\n")
        self.assertFalse(result["swept"], result)

    def test_a_run_without_the_marker_is_not_terminal(self) -> None:
        result = _status("report_status: complete\n\n## RUN 1\n\n")
        self.assertFalse(result["swept"], result)

    def test_every_declared_run_must_carry_the_marker(self) -> None:
        result = _status(
            "report_status: complete\n\n## RUN 1\nNO_FINDINGS\n"
            "## RUN 2\nIMP-001 [P1] [LOGIC_ERROR] [reproduced] [ticket]\n"
        )
        self.assertFalse(result["swept"], result)
        self.assertEqual(result["missing"], ["RUN-2/IMP-001"])

    def test_a_finding_still_needs_its_disposition(self) -> None:
        body = (
            "report_status: complete\n\n## RUN 1\n"
            "IMP-001 [P1] [LOGIC_ERROR] [reproduced] [ticket]\n"
        )
        self.assertFalse(_status(body)["swept"])
        swept = _status(
            body,
            "# SWEEP\n- RUN-1/IMP-001 [CONFIRMED] T-900 "
            f"report=seat1/{REPORT} reproduced=y\n",
        )
        self.assertTrue(swept["swept"], swept)

    def test_a_draft_stays_a_draft_even_when_empty_and_clean(self) -> None:
        result = _status("report_status: draft\n\n## RUN 1\nNO_FINDINGS\n")
        self.assertEqual(result["visible"], "draft")


if __name__ == "__main__":
    unittest.main()
