"""T-542 regression: collect -> ordinary close -> redo-ticket bound review -> dispose.

The linked ticket is closed through the ordinary chain WITHOUT the bound
review shape (the real-world deadlock). A redo ticket then carries the exact
proof: its own VERIFY boundary, focused evidence citation, and a review
checkpoint naming all seven bindings for the LINKED ticket's generation.
sub_disposition must accept it via the redo path; a wrong-generation binding
must still be refused.

Run from the SAIPEN tools dir:  python -m unittest test_redo_ticket_review
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import focused_unit, journal, operations, subs  # noqa: E402
from test_t1363_zero_manual_entry import healthy  # noqa: E402
import test_sub_dispose_after_collect as original  # noqa: E402
from test_hermetic_env import isolate_host_session  # noqa: E402


def setUpModule():
    isolate_host_session()

AGENT = "test-agent"


class RedoTicketReviewTests(unittest.TestCase):
    def _setup(self):
        from freshness import compute_source_identity
        from saipen_engine.board import parse_board
        root = healthy(self)
        (root / "tools").mkdir()
        (root / "tools/test_review.py").write_text(
            "import unittest\nclass Review(unittest.TestCase):\n"
            "    def test_premise(self): self.assertEqual(2 + 2, 4)\n", encoding="utf-8")
        self.assertTrue(subs.sub_spawn(root, original.ROLE, str(TOOLS.parent),
                                       agent=AGENT).ok)
        source = compute_source_identity(root)
        revision = subs.current_local_role_revision(root, original.ROLE, str(TOOLS.parent))
        outbox = root / subs.SUBS_REL / original.ROLE / "kitchen/OUTBOX.md"
        outbox.write_text(
            "# OUTBOX\n\n## UI-001: hypothesis claims two plus two differs from four\n"
            "- **status:** ready\n- **summary:** Independently test the arithmetic premise\n"
            "- **main_project_refs:** [tools/test_review.py]\n- **critical:** false\n"
            f"- **severity:** P3\n- **producer:** {original.ROLE}\n"
            f"- **source_head:** {source.source_head}\n"
            f"- **source_tree_fingerprint:** {source.source_tree_fingerprint}\n"
            f"- **role_revision:** {revision}\n- **coverage:** tools/test_review.py\n"
            "- **payload:** []\n- **verified:** PASS -- producer report only\n"
            "- **instructions:** Core independently rejects the arithmetic premise\n",
            encoding="utf-8")
        package = subs.parse_outbox(outbox.read_text(encoding="utf-8"), original.ROLE).packages[0]
        collected = subs.sub_collect(root, original.ROLE, agent=AGENT)
        self.assertTrue(collected.ok, collected.to_dict())
        ticket = collected.data["tickets"][0]["ticket"]
        redo = operations.ticket_add(root, AGENT, "P2", "redo review for " + ticket,
                                     [], "bound review + dispose")
        self.assertTrue(redo.ok, redo.to_dict())
        redo_ticket_value = None
        if isinstance(getattr(redo, "data", None), dict):
            redo_ticket_value = redo.data.get("ticket")
        self._redo_ticket_value = redo_ticket_value
        redo_ticket = None
        board = parse_board((root / ".saipen/BOARD.md").read_text(encoding="utf-8"))
        for tid, row in board["tickets"].items():
            if tid != ticket and row.get("section") == "## TODO":
                redo_ticket = tid
                break
        self.assertIsNotNone(redo_ticket, "no redo TODO ticket found")
        return root, package, collected, ticket, redo_ticket

    def _close_ticket_ordinary(self, root, ticket):
        self.assertTrue(operations.apply_claim(root, ticket, AGENT, explicit=True).ok)
        for phase in ("BUILD", "VERIFY"):
            self.assertTrue(operations.transition_phase(root, phase, AGENT, ticket).ok)
        self.assertTrue(operations.checkpoint(
            root, AGENT, "RUN", ticket,
            "verify -> PASS [target: %s] conf: high -- ordinary close" % ticket).ok)
        for phase in ("REVIEW", "SHIP"):
            self.assertTrue(operations.transition_phase(root, phase, AGENT, ticket).ok)
        self.assertTrue(operations.finish_ticket(root, ticket, AGENT,
                                                 closure_mode="own_patch").ok)
        self.assertTrue(operations.transition_phase(root, "DONE", AGENT, ticket).ok)

    def _run_focused(self, root, ticket):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = focused_unit.evidence(
                root, SimpleNamespace(pattern=["test_review.py"], timeout=60,
                                      fresh=True, agent=AGENT, ticket=ticket))
        evidence = json.loads(output.getvalue())
        self.assertEqual(code, 0, evidence)
        self.assertTrue(evidence["ok"], evidence)
        relative = evidence["record"]
        digest = hashlib.sha256((root / relative).read_bytes()).hexdigest()
        return relative, digest

    def _drive_redo(self, root, redo_ticket, review_text):
        self.assertTrue(operations.apply_claim(root, redo_ticket, AGENT, explicit=True).ok)
        for phase in ("BUILD", "VERIFY"):
            self.assertTrue(operations.transition_phase(root, phase, AGENT, redo_ticket).ok)
        relative, digest = self._run_focused(root, redo_ticket)
        citation = f"record:{relative} sha256:{digest}"
        reviewed = operations.checkpoint(root, AGENT, "RUN", redo_ticket,
                                         review_text(citation))
        self.assertTrue(reviewed.ok, reviewed.to_dict())
        for phase in ("REVIEW", "SHIP"):
            self.assertTrue(operations.transition_phase(root, phase, AGENT, redo_ticket).ok)
        self.assertTrue(operations.finish_ticket(root, redo_ticket, AGENT,
                                                 closure_mode="own_patch").ok)
        self.assertTrue(operations.transition_phase(root, "DONE", AGENT, redo_ticket).ok)

    def test_dispose_accepts_redo_ticket_bound_review(self):
        root, package, collected, ticket, redo_ticket = self._setup()
        self._close_ticket_ordinary(root, ticket)
        proof, problem = subs._independent_core_review(
            root, package, ticket, collected.op_id,
            tuple(subs._iter_operation_records(root)))
        self.assertIsNone(proof, problem)
        bindings = subs._package_review_bindings(package, collected.op_id)
        binding_text = "; ".join(f"{k}={v}" for k, v in bindings.items())

        def review_text(citation):
            return ("review -> PASS [target: %s] conf: high -- redo bound review; %s; %s"
                    % (ticket, binding_text, citation))

        self._drive_redo(root, redo_ticket, review_text)
        disposed = subs.sub_disposition(root, original.ROLE, package.package_id, agent=AGENT)
        self.assertTrue(disposed.ok, disposed.to_dict())
        self.assertEqual(disposed.code, "SUB_DISPOSITIONED")
        receipt = journal.Journal(root, disposed.op_id).read()
        self.assertEqual(receipt["receipt_metadata"].get("review_ticket"), redo_ticket)
        self.assertEqual(journal.verify_sub_disposition(
            root, receipt["targets"], receipt["receipt_metadata"]), [])

    def test_dispose_rejects_wrong_generation_redo_review(self):
        root, package, collected, ticket, redo_ticket = self._setup()
        self._close_ticket_ordinary(root, ticket)
        bindings = subs._package_review_bindings(package, collected.op_id)
        bindings["source_tree_fingerprint"] = "git-delta-v1:" + "0" * 64
        binding_text = "; ".join(f"{k}={v}" for k, v in bindings.items())

        def review_text(citation):
            return ("review -> PASS [target: %s] conf: high -- wrong generation; %s; %s"
                    % (ticket, binding_text, citation))

        self._drive_redo(root, redo_ticket, review_text)
        disposed = subs.sub_disposition(root, original.ROLE, package.package_id, agent=AGENT)
        self.assertFalse(disposed.ok, disposed.to_dict())


if __name__ == "__main__":
    unittest.main()
