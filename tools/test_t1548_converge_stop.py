"""T-1548b: the engine's own converge stop must BIND at DONE + empty TODO.

Measured defect: the closure projection persists `CONVERGE_CONTINUE_WAIT`
("WAIT: blocked -- continuation is refused by the unaccepted conformance red
..."), then core validation FAILs that exact text at `phase: DONE` with an
empty `## TODO` because `binding_wait` recognized only the three § 1.2 brakes.
`saipen stop` preserves a legal WAIT, so no command could rewrite
`next_action`: the engine's own stop deadlocked the project.

Contract proven here:

  * both fixed converge stops BIND at DONE + empty TODO (so the validator and
    the router agree), and the router's T-2261 re-ask still decides whether
    the premise is true;
  * arbitrary `WAIT: blocked -- <prose>` still does NOT bind there (the
    narrowed set is not widened to a fourth free-prose brake);
  * the three § 1.2 brakes keep their exact behaviour;
  * `DONE_EMPTY_BRAKES` itself is unchanged (the scenario gate pins it).

Run standalone:
    python tools/test_t1548_converge_stop.py
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine.state import (  # noqa: E402
    CONVERGE_CONTINUE_WAIT,
    CONVERGE_CREW_WAIT,
    CONVERGE_WAITS,
    DONE_EMPTY_BRAKES,
    MARKHUNT_BRAKE,
    binding_wait,
    is_legal_wait,
)

USER_BRAKE = "WAIT: user brake -- the operator paused this session"
SAFETY_VALVE = "WAIT: safety valve reached (3 waves / 20 tickets) -- run 'cc' to continue"
ARBITRARY_BLOCKED = "WAIT: blocked -- continuation waits for an unrelated external job"


class ConvergeStopBrakeTests(unittest.TestCase):
    def test_both_converge_stops_bind_at_done_with_empty_todo(self):
        for wait in CONVERGE_WAITS:
            with self.subTest(wait=wait):
                self.assertTrue(is_legal_wait(wait), wait)
                self.assertEqual(
                    binding_wait(wait, phase="DONE", empty_todo=True), "blocked", wait
                )

    def test_the_converge_stops_are_exactly_two_fixed_texts(self):
        self.assertEqual(len(CONVERGE_WAITS), 2)
        self.assertEqual(sorted(CONVERGE_WAITS), sorted((CONVERGE_CONTINUE_WAIT, CONVERGE_CREW_WAIT)))

    def test_arbitrary_blocked_prose_does_not_bind_at_done_with_empty_todo(self):
        self.assertIsNone(binding_wait(ARBITRARY_BLOCKED, phase="DONE", empty_todo=True))
        self.assertEqual(
            binding_wait(ARBITRARY_BLOCKED, phase="DONE", empty_todo=False), "blocked"
        )

    def test_the_three_section_12_brakes_keep_their_behaviour(self):
        self.assertEqual(binding_wait(SAFETY_VALVE, phase="DONE", empty_todo=True), "safety valve")
        self.assertEqual(binding_wait(USER_BRAKE, phase="DONE", empty_todo=True), "user brake")
        self.assertEqual(binding_wait(MARKHUNT_BRAKE, phase="DONE", empty_todo=True), "markhunt")

    def test_the_pinned_brake_tuple_is_not_widened(self):
        self.assertEqual(DONE_EMPTY_BRAKES, ("safety valve", "user brake", "markhunt"))

    def test_outside_done_every_legal_wait_binds(self):
        for wait in CONVERGE_WAITS + (ARBITRARY_BLOCKED, USER_BRAKE):
            with self.subTest(wait=wait):
                self.assertIsNotNone(binding_wait(wait, phase="SCOUT", empty_todo=False), wait)


if __name__ == "__main__":
    unittest.main()
