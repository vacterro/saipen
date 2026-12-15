"""T-461: an operator-gated unblock needs AUTHORITY, never proof-shaped text.

Measured defect (MODE 2 handoff 2026-11-25, T-461): ``ticket_move``'s unblock
branch asked ``operator_task.witness(payload)`` for a verified carrier, then
ALSO accepted four substrings anywhere in the same payload --
``authorized by operator``, ``operator_approved``, ``live_receipt``,
``vendor_session_probe`` -- as proof. No canonical verifier exists for the
last two anywhere in the engine, and the first two are ordinary English. A
BLOCKED row whose head is a genuine operator gate could therefore be lifted
by typing the word.

The same row family exposed the second defect: ``unblock_requires_operator``
classified only recognized head tokens, so T-012's free-prose blocker
("Real Windows end-to-end production acceptance requires live operator
interaction...") read as NOT operator-gated and ``ticket unblock`` planned a
silent lift by any agent.

Contract proven here:

  * payload text alone never lifts an operator-gated blocker, and never
    writes a byte;
  * a verified carrier whose authenticated action is ``resolve-gate`` does;
  * a verified carrier with any other action does not;
  * an unrecognized blocker head is fail-closed for a FOREIGN agent and
    carries the explicit ``UNKNOWN_BLOCKER_CLASS`` diagnostic;
  * the ticket's own claimholder may still lift its own free-prose blocker;
  * ``ticket reblock <T-###> <CLASS>`` is the canonical repair: it rewrites
    the machine class, preserves the original reason bytes in a recoverable
    archive, keeps the ticket BLOCKED, and may only LOOSEN a gate with
    verified operator authority;
  * T-2077's dependency-hold lift and vendor/operator refusals do not regress.

Run standalone:
    python tools/test_t461_unblock_authority.py
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import operator_task  # noqa: E402
from saipen_engine.operations import ticket_move  # noqa: E402
from test_t1363_zero_manual_entry import _allocation_log, project  # noqa: E402
from test_hermetic_env import isolate_host_session  # noqa: E402

T012_BLOCKER = (
    "Real Windows end-to-end production acceptance requires live operator "
    "interaction this headless agent session cannot perform: Tkinter GUI project "
    "moves (Scenario D/E), Scheduled Task manual trigger + stop/start cycles (A)"
)
OPERATOR_GATE = "WAIT_USER_DECISION -- the operator chooses the publication policy"
VENDOR_GATE = "VENDOR_ACCEPTANCE -- the vendor must accept the live run"
PROOF_SHAPED = (
    "authorized by operator",
    "operator_approved",
    "live_receipt",
    "vendor_session_probe",
    "AUTHORIZED BY OPERATOR - the operator said so",
)


def setUpModule() -> None:
    isolate_host_session()


def _board(blocker: str, *, owner: str = "opencode", scope: str = "ticket") -> str:
    owner_field = f"| owner: {owner} " if owner else ""
    return (
        "## DOING\n"
        "## TODO\n"
        "## DONE\n"
        "## BLOCKED\n"
        f"- [ ] T-9100 [P1] parked work | verify: it holds {owner_field}"
        f"| blocker: {blocker} | blocker_scope: {scope}\n"
    )


DUPLICATE_PROSE = (
    "DUPLICATE_CONTINUATION: identical closure_provenance_drift text already "
    "exists as T-2236"
)


def _block_log(agent: str, blocker: str = DUPLICATE_PROSE) -> str:
    """The allocation LOG plus the `ticket block` event an author wrote."""
    return _allocation_log("T-9100") + (
        "- 14.09.26 00:03 [E-0003] [parent: E-0002] [T-9100] "
        f"[agent: {agent}] [op: ticket-{'z' * 32}] "
        f"DEC: ticket block via SAIOPS -- {blocker}\n"
    )


EXTERNAL_PROSE = "BLOCKED_EXTERNAL -- the host has no git executable"


class UnblockAuthorityTests(unittest.TestCase):
    def _move(
        self,
        blocker: str,
        decision: str,
        *,
        agent: str = "buffy",
        owner: str = "opencode",
        log: str | None = None,
    ):
        root = project(
            self,
            board=_board(blocker, owner=owner),
            log=log if log is not None else _allocation_log("T-9100"),
        )
        before = {
            name: (root / ".saipen" / name).read_bytes()
            for name in ("STATE.md", "BOARD.md", "LOG.md")
        }
        result = ticket_move(root, "unblock", "T-9100", agent, decision)
        after = {
            name: (root / ".saipen" / name).read_bytes()
            for name in ("STATE.md", "BOARD.md", "LOG.md")
        }
        return root, result, before, after

    def _reblock(self, blocker: str, new_class: str, *, agent: str = "buffy", owner: str = "opencode"):
        root = project(self, board=_board(blocker, owner=owner), log=_allocation_log("T-9100"))
        before = {
            name: (root / ".saipen" / name).read_bytes()
            for name in ("STATE.md", "BOARD.md", "LOG.md")
        }
        result = ticket_move(root, "reblock", "T-9100", agent, new_class)
        after = {
            name: (root / ".saipen" / name).read_bytes()
            for name in ("STATE.md", "BOARD.md", "LOG.md")
        }
        return root, result, before, after

    def _stub_witness(self, result: dict) -> None:
        original = operator_task.witness

        def fake(text, **kwargs):  # noqa: ANN001, ANN003
            return dict(result)

        operator_task.witness = fake
        self.addCleanup(lambda: setattr(operator_task, "witness", original))

    # -- text is never authority ------------------------------------------

    def test_proof_shaped_text_never_lifts_an_operator_gate(self):
        for payload in PROOF_SHAPED:
            with self.subTest(payload=payload):
                _root, result, before, after = self._move(OPERATOR_GATE, payload)
                self.assertFalse(result.ok, result.to_dict())
                self.assertEqual(result.code, "WAIT_USER_DECISION", result.to_dict())
                self.assertEqual(before, after, "a refused unblock must write nothing")

    def test_proof_shaped_text_never_lifts_a_vendor_gate(self):
        for payload in PROOF_SHAPED:
            with self.subTest(payload=payload):
                _root, result, before, after = self._move(VENDOR_GATE, payload)
                self.assertFalse(result.ok, result.to_dict())
                self.assertEqual(result.code, "VENDOR_ACCEPTANCE_BLOCKED", result.to_dict())
                self.assertEqual(before, after)

    def test_t012_shaped_free_prose_is_fail_closed_for_a_foreign_agent(self):
        for payload in PROOF_SHAPED:
            with self.subTest(payload=payload):
                _root, result, before, after = self._move(T012_BLOCKER, payload)
                self.assertFalse(result.ok, result.to_dict())
                self.assertEqual(result.code, "UNKNOWN_BLOCKER_CLASS", result.to_dict())
                self.assertEqual(before, after)

    def test_t012_shape_still_refuses_after_the_class_is_declared(self):
        declared = "OPERATOR_REQUIRED: " + T012_BLOCKER
        _root, result, before, after = self._move(declared, "authorized by operator")
        self.assertFalse(result.ok, result.to_dict())
        self.assertEqual(result.code, "WAIT_USER_DECISION", result.to_dict())
        self.assertEqual(before, after)

    # -- real authority ----------------------------------------------------

    def test_verified_resolve_gate_authority_lifts_the_gate(self):
        self._stub_witness(
            {
                "witness": "operator_carrier",
                "compared_digest": "0" * 64,
                "operator_origin": {"action": "resolve-gate"},
            }
        )
        _root, result, _before, _after = self._move(OPERATOR_GATE, "operator decision")
        self.assertTrue(result.ok, result.to_dict())

    def test_verified_carrier_with_a_non_decision_action_does_not_lift(self):
        for action in ("continue", "report", "start"):
            with self.subTest(action=action):
                self._stub_witness(
                    {
                        "witness": "operator_carrier",
                        "compared_digest": "0" * 64,
                        "operator_origin": {"action": action},
                    }
                )
                _root, result, before, after = self._move(OPERATOR_GATE, "operator words")
                self.assertFalse(result.ok, result.to_dict())
                self.assertEqual(result.code, "WAIT_USER_DECISION", result.to_dict())
                self.assertEqual(before, after)

    def test_carrier_without_a_verified_action_is_not_authority(self):
        self._stub_witness({"witness": "operator_carrier", "compared_digest": "0" * 64})
        _root, result, before, after = self._move(OPERATOR_GATE, "operator words")
        self.assertFalse(result.ok, result.to_dict())
        self.assertEqual(result.code, "WAIT_USER_DECISION", result.to_dict())
        self.assertEqual(before, after)

    # -- owner-scoped unknown class ---------------------------------------

    def test_owner_may_lift_its_own_unrecognized_blocker(self):
        _root, result, _before, _after = self._move(
            T012_BLOCKER, "the infrastructure recovered", owner="buffy"
        )
        self.assertTrue(result.ok, result.to_dict())
        self.assertEqual(
            result.data.get("unblock_classification"), "UNKNOWN_BLOCKER_CLASS_OWNER_ASSERTED"
        )

    def test_foreign_agent_may_not_lift_an_unrecognized_blocker(self):
        _root, result, before, after = self._move(
            T012_BLOCKER, "the infrastructure recovered", owner="opencode"
        )
        self.assertFalse(result.ok, result.to_dict())
        self.assertEqual(result.code, "UNKNOWN_BLOCKER_CLASS", result.to_dict())
        self.assertEqual(before, after)

    # -- author-scoped unknown class (a row blocked before any claim) ------

    def test_the_agent_whose_own_block_event_wrote_the_row_may_lift_it(self):
        """T-2239: blocked by saipen-cli before it was ever claimed.

        The claimholder escape cannot fire on an ownerless row, so the writer
        of the ledger's newest block event is the one who may correct it.
        """
        _root, result, _before, _after = self._move(
            DUPLICATE_PROSE,
            "measured: the duplicate premise is false, this Work is independent",
            agent="buffy",
            owner="",
            log=_block_log("buffy"),
        )
        self.assertTrue(result.ok, result.to_dict())
        self.assertEqual(
            result.data.get("unblock_classification"), "UNKNOWN_BLOCKER_CLASS_AUTHOR_ASSERTED"
        )

    def test_another_agents_prose_block_stays_fail_closed(self):
        _root, result, before, after = self._move(
            DUPLICATE_PROSE,
            "measured: the duplicate premise is false",
            agent="buffy",
            owner="",
            log=_block_log("opencode"),
        )
        self.assertFalse(result.ok, result.to_dict())
        self.assertEqual(result.code, "UNKNOWN_BLOCKER_CLASS", result.to_dict())
        self.assertEqual(before, after)

    # -- T-2245: an agent may withdraw its OWN external-dependency block ----

    def test_the_author_may_withdraw_its_own_blocked_external(self):
        """The measured deadlock: git installed but off PATH, block permanent."""
        _root, result, _before, _after = self._move(
            EXTERNAL_PROSE,
            "re-measured: git 2.56.1 runs and validate reports the agent conformant",
            agent="buffy",
            owner="",
            log=_block_log("buffy", EXTERNAL_PROSE),
        )
        self.assertTrue(result.ok, result.to_dict())
        self.assertEqual(
            result.data.get("unblock_classification"),
            "EXTERNAL_DEPENDENCY_AUTHOR_WITHDRAWN",
        )

    def test_another_agents_blocked_external_still_needs_the_operator(self):
        _root, result, before, after = self._move(
            EXTERNAL_PROSE,
            "re-measured: git 2.56.1 runs",
            agent="buffy",
            owner="",
            log=_block_log("opencode", EXTERNAL_PROSE),
        )
        self.assertFalse(result.ok, result.to_dict())
        self.assertEqual(result.code, "WAIT_USER_DECISION", result.to_dict())
        self.assertEqual(before, after)

    def test_human_authority_is_never_self_withdrawn(self):
        """WAIT_USER_DECISION names a person: authorship grants nothing."""
        _root, result, before, after = self._move(
            OPERATOR_GATE,
            "the operator should decide this tomorrow",
            agent="buffy",
            owner="",
            log=_block_log("buffy", OPERATOR_GATE),
        )
        self.assertFalse(result.ok, result.to_dict())
        self.assertEqual(result.code, "WAIT_USER_DECISION", result.to_dict())
        self.assertEqual(before, after)

    # -- canonical reblock -------------------------------------------------

    def test_reblock_tightens_a_free_prose_blocker_and_preserves_the_reason(self):
        root, result, before, after = self._reblock(T012_BLOCKER, "OPERATOR_REQUIRED")
        self.assertTrue(result.ok, result.to_dict())
        self.assertEqual(result.code, "REBLOCKED", result.to_dict())
        board = (root / ".saipen" / "BOARD.md").read_text(encoding="utf-8")
        self.assertIn("- [ ] T-9100", board, "reblock must not move or claim the ticket")
        self.assertIn("blocker: OPERATOR_REQUIRED: " + T012_BLOCKER, board)
        from saipen_engine.state import parse_state

        before_state = parse_state(before["STATE.md"].decode("utf-8"))
        after_state = parse_state(after["STATE.md"].decode("utf-8"))
        for field in ("phase", "task", "next_action", "blocker", "transition_from"):
            self.assertEqual(
                before_state.get(field), after_state.get(field), f"reblock changed {field}"
            )
        archive = root / ".saipen" / "recovery" / "blocker-reblock" / "T-9100"
        originals = list(archive.glob("*.BLOCKER.md"))
        self.assertEqual(len(originals), 1, [str(p) for p in archive.iterdir()])
        self.assertEqual(originals[0].read_bytes(), T012_BLOCKER.encode("utf-8"))
        self.assertEqual(
            originals[0].name, f"{result.data.get('prior_blocker_sha256')}.BLOCKER.md"
        )

    def test_reblock_keeps_an_existing_reason_tail(self):
        root, result, _before, _after = self._reblock(
            "Real prose head -- the measured reason survives", "OPERATOR_REQUIRED"
        )
        self.assertTrue(result.ok, result.to_dict())
        board = (root / ".saipen" / "BOARD.md").read_text(encoding="utf-8")
        self.assertIn("blocker: OPERATOR_REQUIRED -- the measured reason survives", board)

    def test_reblock_cannot_loosen_an_operator_gate_without_authority(self):
        root, result, before, after = self._reblock(
            "OPERATOR_REQUIRED: " + T012_BLOCKER, "HELD"
        )
        self.assertFalse(result.ok, result.to_dict())
        self.assertEqual(result.code, "REBLOCK_AUTHORITY_REQUIRED", result.to_dict())
        self.assertEqual(before, after)

    def test_reblock_rejects_an_unsupported_class(self):
        _root, result, before, after = self._reblock(T012_BLOCKER, "SOMETHING_MADE_UP")
        self.assertFalse(result.ok, result.to_dict())
        self.assertEqual(result.code, "VALIDATION_FAILED", result.to_dict())
        self.assertEqual(before, after)

    def test_reblock_unknown_to_non_operator_needs_the_owner(self):
        _root, result, before, after = self._reblock(
            T012_BLOCKER, "HELD", agent="buffy", owner="opencode"
        )
        self.assertFalse(result.ok, result.to_dict())
        self.assertEqual(result.code, "REBLOCK_AUTHORITY_REQUIRED", result.to_dict())
        self.assertEqual(before, after)
        root2, result2, _b2, _a2 = self._reblock(
            T012_BLOCKER, "HELD", agent="opencode", owner="opencode"
        )
        self.assertTrue(result2.ok, result2.to_dict())
        self.assertIn(
            "blocker: HELD: " + T012_BLOCKER,
            (root2 / ".saipen" / "BOARD.md").read_text(encoding="utf-8"),
        )

    # -- T-2077 non-regression --------------------------------------------

    def test_dependency_hold_with_an_operator_word_in_its_tail_still_lifts(self):
        _root, result, _before, _after = self._move(
            "ACTIVE_DEPENDENCY:T-9000 -- waits on T-9000, which mentions "
            "WAIT_USER_DECISION and OPERATOR_REQUIRED in its tail",
            "the dependency completed; release the seat",
        )
        self.assertTrue(result.ok, result.to_dict())

    def test_genuine_operator_head_still_refuses(self):
        _root, result, before, after = self._move(
            "WAIT_USER_DECISION -- the operator chooses", "release the seat"
        )
        self.assertFalse(result.ok, result.to_dict())
        self.assertEqual(result.code, "WAIT_USER_DECISION", result.to_dict())
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
