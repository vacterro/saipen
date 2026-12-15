"""Cover the conformance projection `saipen status` reads off the journal.

The projection had a defect in each direction and only one of them was tested.
Against promotion it was armoured: `NOT PASS`, `BYPASS`, `PASSING` and mixed
failure prose must never become a conformance PASS, and that armour was an
end-of-line anchor on the result token. Against silence it had nothing, and the
anchor was the cause: every checkpoint an agent actually writes appends its
evidence after the token, so every real record read UNKNOWN and the gate could
only be made green by hand-writing a bare line (T-1243).

Both directions are asserted here, because fixing one by breaking the other is
the obvious way for this to regress.
"""

import unittest
from unittest import mock

import saipen as cli


class TerminalResultTests(unittest.TestCase):
    def result(self, text):
        return cli._validator_terminal_result(text)

    # --- the shape agents actually write ---------------------------------

    def test_evidence_after_the_token_still_passes(self):
        self.assertEqual(
            self.result("validate.py -> PASS conf: high -- 0 FAIL, 21 WARN, ruff clean"),
            "PASS",
        )

    def test_bare_token_still_passes(self):
        self.assertEqual(self.result("validate.py -> PASS"), "PASS")

    def test_zero_counts_in_the_evidence_are_not_a_failure_claim(self):
        """`0 FAIL` is a count, not a claim -- the distinction the gate lives on."""
        self.assertEqual(
            self.result("ran validate.py -> PASS conf: high -- 0 FAIL 21 WARN"), "PASS"
        )

    def test_portable_floor_record_passes(self):
        self.assertEqual(
            self.result("validate.sh -> PASS conf: high -- portable subset only"), "PASS"
        )

    def test_fail_token_reads_fail(self):
        self.assertEqual(self.result("validate.py -> FAIL -- 2 problems, 21 warnings"), "FAIL")

    # --- nothing is promoted on a substring ------------------------------

    def test_not_pass_is_unknown(self):
        self.assertEqual(self.result("validate.py -> NOT PASS"), "UNKNOWN")

    def test_bypass_is_unknown(self):
        self.assertEqual(self.result("validate.py -> BYPASS"), "UNKNOWN")

    def test_passing_is_unknown(self):
        self.assertEqual(self.result("validate.py -> PASSING"), "UNKNOWN")

    def test_mixed_failure_prose_is_unknown_not_pass(self):
        """A record that claims a pass and names a failure has not proven a pass."""
        self.assertEqual(
            self.result("validate.py -> PASS but the suite failed on linux"), "UNKNOWN"
        )

    def test_no_token_at_all_is_unknown(self):
        self.assertEqual(self.result("ran validate.py and it looked fine"), "UNKNOWN")

    def test_result_before_the_arrow_is_not_a_token(self):
        self.assertEqual(self.result("PASS -- validate.py was run"), "UNKNOWN")


def run(text, date="02.09.26"):
    return {"taxonomy": "RUN", "text": text, "date": date}


class SelectorTests(unittest.TestCase):
    """Naming the validator is not running it."""

    def test_newest_decidable_record_wins(self):
        events = [
            run("validate.py -> PASS conf: high -- 0 FAIL", "01.09.26"),
            run("validate.py -> FAIL -- 2 problems", "02.09.26"),
        ]
        self.assertEqual(cli._project_conformance(events), "FAIL (02.09.26)")

    def test_prose_about_the_validator_does_not_shadow_a_real_run(self):
        """The live defect: a checkpoint discussing validate.py:3871 hid the gate."""
        events = [
            run("validate.py -> PASS conf: high -- 0 FAIL", "01.09.26"),
            run("SCOUT -- root cause sits at validate.py:3871 behind one boolean", "02.09.26"),
        ]
        self.assertEqual(cli._project_conformance(events), "PASS (01.09.26)")

    def test_nothing_decidable_reports_unknown_dated_by_the_newest_mention(self):
        events = [run("ran validate.py, looked fine", "02.09.26")]
        self.assertEqual(cli._project_conformance(events), "UNKNOWN (02.09.26)")

    def test_no_validator_record_at_all_is_none(self):
        self.assertIsNone(cli._project_conformance([run("checkpoint about something else")]))

    def test_non_run_taxonomy_is_ignored(self):
        events = [{"taxonomy": "DEC", "text": "validate.py -> PASS", "date": "02.09.26"}]
        self.assertIsNone(cli._project_conformance(events))

    def test_a_failure_claim_never_becomes_the_reported_pass(self):
        events = [run("validate.py -> PASS but the suite failed on linux", "02.09.26")]
        self.assertEqual(cli._project_conformance(events), "UNKNOWN (02.09.26)")


class LiveProjectionTests(unittest.TestCase):
    """T-2243: the live journal is a SUBJECT, not a stable one.

    Same-identity records disagreed (68f9b76ab7bf892c, 2026-11-26 19:43 vs
    20:16): the first run's sandbox held a LOG segment whose validator mentions
    carried no terminal token and the old oracle failed; the second segment held
    one and passed. The journal is appended to, compacted and rotated between
    runs, so "at least one line somewhere projects" is a property of which
    segment happens to exist -- not of the parser.

    The property that caught T-1243 is narrower and stable: EVERY record that
    actually carries a canonical terminal token (`-> PASS` / `-> FAIL`) must
    project to that token. A record without one cannot be decidable by
    definition, so its absence is a skip, never a failure.
    """

    @staticmethod
    def _records(log) -> list[str]:
        import re

        return [
            line
            for line in log.read_text(encoding="utf-8", errors="replace").splitlines()
            if re.search(r"\bvalidate\.(py|sh|ps1)\b", line)
        ]

    @staticmethod
    def _terminal_token(line: str) -> str:
        import re

        match = re.search(r"->\s*(PASS|FAIL)\b", line)
        if match is None:
            raise AssertionError(f"line carries no terminal token: {line[:200]}")
        return match.group(1)

    def _assert_terminal_records_project(self, lines) -> None:
        """Every record with a terminal token must project exactly its contract.

        Equality, not membership in PASS/FAIL: a FAIL record that projected
        PASS would satisfy membership, which is exactly the inversion this
        oracle exists to refuse. The parser's contract has three outcomes for
        a line carrying a token -- FAIL stays FAIL; PASS with failure prose is
        UNKNOWN; PASS stays PASS -- and every one of them is asserted here.
        """
        from saipen_engine.log import _claims_failure

        for line in lines:
            token = self._terminal_token(line)
            expected = (
                "FAIL" if token == "FAIL"
                else "UNKNOWN" if _claims_failure(line)
                else "PASS"
            )
            projected = cli._validator_terminal_result(line)
            self.assertEqual(
                projected,
                expected,
                f"a real terminal validator record projected {projected} "
                f"instead of {expected}: {line[:200]}",
            )

    def test_the_repository_journal_projects_without_a_hand_written_line(self):
        """The real LOG must yield a decidable gate, which is the whole point."""
        import re
        from pathlib import Path

        log = Path(cli.__file__).resolve().parent.parent / ".saipen" / "LOG.md"
        records = self._records(log)
        terminal = [line for line in records if re.search(r"->\s*(PASS|FAIL)\b", line)]
        if not terminal:
            self.skipTest(
                "live LOG segment carries no validator record with a terminal token"
            )
        self._assert_terminal_records_project(terminal)

    def test_a_fail_to_pass_inversion_cannot_satisfy_the_live_rule(self):
        """The oracle must demand the record's OWN token, not just a decidable one."""
        line = "validate.py -> FAIL conf: high -- 2 problems, 21 warnings"
        projection = mock.patch.object(
            cli, "_validator_terminal_result", return_value="PASS"
        )
        refusal = self.assertRaises(AssertionError)
        with projection, refusal:
            self._assert_terminal_records_project([line])

    def test_a_segment_without_a_terminal_record_is_not_a_failure(self):
        """The exact shape of the 19:43 sandbox: a mention, no terminal token.

        The old oracle asserted that SOMETHING in the segment projects, so this
        segment failed; that is journal state, not parser state. A mention with
        no token is UNKNOWN by contract, and must not be reported as a broken
        live projection.
        """
        line = (
            "- 26.11.26 18:40 [E-24156] [T-2236] DEC: WAIT_USER_DECISION -- "
            "the validator prerequisite validate.py is tracked by T-1653"
        )
        self.assertEqual(cli._validator_terminal_result(line), "UNKNOWN")
        import re

        self.assertFalse(re.search(r"->\s*(PASS|FAIL)\b", line))

    def test_a_real_terminal_record_projects_to_its_token(self):
        self.assertEqual(cli._validator_terminal_result("validate.py -> PASS"), "PASS")
        self.assertEqual(cli._validator_terminal_result("validate.py -> FAIL"), "FAIL")


if __name__ == "__main__":
    unittest.main()
