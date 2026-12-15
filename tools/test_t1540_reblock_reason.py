"""T-1540: `ticket reblock --reason` replaces a stale free-text blocker reason.

Measured defect (T-1539 Wave D): E-6562 reblocked T-1537 from an obsolete
operator-gate reason to BLOCKED_EXTERNAL, but `ticket reblock` owned only the
class prefix -- the obsolete reason tail stayed in BOARD and in every status
projection. `ticket block` refuses an already-BLOCKED ticket and `ticket
unblock` (correctly) refuses without an authenticated operator decision, so no
canonical route could repair the prose.

Contract proven here:

  * the claimholder (or the author of the newest block event) may replace a
    stale reason on the SAME machine class; the ticket stays BLOCKED, the
    prior bytes are archived, and LOG records a SAIOPS DEC with `[op: ...]`;
  * an operator-DECISION gate still owns its own words: reason replacement is
    refused with REBLOCK_AUTHORITY_REQUIRED and zero writes;
  * a foreign agent may not rewrite a reason it does not own;
  * a reason replacement is one line and never a no-op;
  * the class-only reblock keeps its existing no-op refusal.

Run standalone:
    python tools/test_t1540_reblock_reason.py
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine.operations import ticket_move  # noqa: E402
from test_t1363_zero_manual_entry import _allocation_log, project  # noqa: E402
from test_hermetic_env import isolate_host_session  # noqa: E402

STALE_TAIL = "WAIT_USER_DECISION: no candidate EXE can be built ... audio gate"
BLOCKED_EXTERNAL = "BLOCKED_EXTERNAL: " + STALE_TAIL
NEW_REASON = (
    "no clean disposable Windows user/session/VM; the operator's live "
    "instance owns the writer mutex"
)


def setUpModule() -> None:
    isolate_host_session()


def _board(blocker: str, *, owner: str = "saipen-cli") -> str:
    return (
        "## DOING\n"
        "## TODO\n"
        "## DONE\n"
        "## BLOCKED\n"
        f"- [ ] T-9100 [P1] parked work | verify: it holds | owner: {owner} "
        f"| blocker: {blocker} | blocker_scope: ticket\n"
    )


class ReblockReasonTests(unittest.TestCase):
    def _reblock(
        self,
        blocker: str,
        *,
        reason: str,
        agent: str = "saipen-cli",
        owner: str = "saipen-cli",
    ):
        root = project(
            self, board=_board(blocker, owner=owner), log=_allocation_log("T-9100")
        )
        before = {
            name: (root / ".saipen" / name).read_bytes()
            for name in ("STATE.md", "BOARD.md", "LOG.md")
        }
        result = ticket_move(
            root, "reblock", "T-9100", agent, "BLOCKED_EXTERNAL", reason=reason
        )
        after = {
            name: (root / ".saipen" / name).read_bytes()
            for name in ("STATE.md", "BOARD.md", "LOG.md")
        }
        return root, result, before, after

    def test_the_claimholder_replaces_a_stale_reason_on_the_same_class(self):
        root, result, _before, _after = self._reblock(BLOCKED_EXTERNAL, reason=NEW_REASON)
        self.assertTrue(result.ok, result.to_dict())
        board = (root / ".saipen" / "BOARD.md").read_text(encoding="utf-8")
        self.assertIn("- [ ] T-9100", board, "reblock must not move or claim the ticket")
        self.assertIn(f"blocker: BLOCKED_EXTERNAL -- {NEW_REASON}", board)
        self.assertNotIn("WAIT_USER_DECISION", board)
        archive = root / ".saipen" / "recovery" / "blocker-reblock" / "T-9100"
        originals = list(archive.glob("*.BLOCKER.md"))
        self.assertEqual(len(originals), 1, [str(p) for p in archive.iterdir()])
        self.assertEqual(originals[0].read_text(encoding="utf-8"), BLOCKED_EXTERNAL)
        log = (root / ".saipen" / "LOG.md").read_text(encoding="utf-8")
        self.assertIn("reason replaced", log)
        self.assertIn("[op: ticket-", log)

    def test_an_operator_decision_gate_still_owns_its_reason(self):
        blocker = "WAIT_USER_DECISION -- the operator chooses the publication policy"
        _root, result, before, after = self._reblock(blocker, reason=NEW_REASON)
        self.assertFalse(result.ok, result.to_dict())
        self.assertEqual(result.code, "REBLOCK_AUTHORITY_REQUIRED", result.to_dict())
        self.assertEqual(before, after, "a refused replacement must write nothing")

    def test_a_foreign_agent_may_not_rewrite_the_reason(self):
        _root, result, before, after = self._reblock(
            BLOCKED_EXTERNAL, reason=NEW_REASON, agent="buffy", owner="opencode"
        )
        self.assertFalse(result.ok, result.to_dict())
        self.assertEqual(result.code, "REBLOCK_AUTHORITY_REQUIRED", result.to_dict())
        self.assertEqual(before, after)

    def test_multiline_reason_is_refused(self):
        _root, result, before, after = self._reblock(
            BLOCKED_EXTERNAL, reason="first line\nsecond line"
        )
        self.assertFalse(result.ok, result.to_dict())
        self.assertEqual(result.code, "VALIDATION_FAILED", result.to_dict())
        self.assertEqual(before, after)

    def test_an_identical_reason_is_not_a_no_op_rewrite(self):
        _root, result, before, after = self._reblock(
            "BLOCKED_EXTERNAL -- " + NEW_REASON, reason=NEW_REASON
        )
        self.assertFalse(result.ok, result.to_dict())
        self.assertEqual(result.code, "VALIDATION_FAILED", result.to_dict())
        self.assertEqual(before, after)

    def test_class_only_reblock_keeps_its_no_op_refusal(self):
        canonical = "BLOCKED_EXTERNAL -- " + STALE_TAIL
        root = project(self, board=_board(canonical), log=_allocation_log("T-9100"))
        before = (root / ".saipen" / "BOARD.md").read_bytes()
        result = ticket_move(root, "reblock", "T-9100", "saipen-cli", "BLOCKED_EXTERNAL")
        self.assertFalse(result.ok, result.to_dict())
        self.assertIn("already opens with class", result.to_dict().get("message", ""))
        self.assertEqual(before, (root / ".saipen" / "BOARD.md").read_bytes())


if __name__ == "__main__":
    unittest.main()
