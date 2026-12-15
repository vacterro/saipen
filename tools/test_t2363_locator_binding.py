"""T-2363: the head binds the locator key set, so a lost locator cannot be
silently republished as a partial one.

RED (pre-fix, reproduced live): 135 checkpoint settlements produced one sealed
segment (128) and a tail (7). Deleting the checkpoint locator and settling one
more receipt made the fold treat the operation as first-ever, publish a
locator carrying ONLY the new name, and advance the head. A bounded query then
returned 11 of 136 records with NO error -- sealed evidence silently vanished.

GREEN: the head carries the exact locator key set. A settlement that finds the
key set inconsistent with the directory rebuilds instead of folding; a reader
whose head and directory disagree fails closed; the deep validator proves the
set in both directions; and a genuinely first-ever operation still settles
without a rebuild.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import journal as journal_mod  # noqa: E402
from saipen_engine import settled_projection as SP  # noqa: E402
from saipen_engine.operations import (  # noqa: E402
    apply_claim,
    checkpoint,
    ticket_add,
)
from test_hermetic_env import isolate_host_session  # noqa: E402
from test_orchestration_repair import OrchestrationFixture  # noqa: E402


def setUpModule() -> None:
    isolate_host_session()


class LocatorBindingTests(OrchestrationFixture):
    def busy(self) -> tuple[Path, str]:
        project = self.make_project()
        added = ticket_add(project, "tester", "P2", "locator binding fixture", [], "proof")
        self.assertTrue(added.ok, added.to_dict())
        ticket = added.data["ticket"]
        self.assertTrue(apply_claim(project, ticket, "tester").ok)
        return project, ticket

    def test_a_lost_locator_is_repaired_by_the_next_settlement(self):
        project, ticket = self.busy()
        for step in range(129):
            result = checkpoint(project, "tester", "RUN", ticket, f"step {step}")
            self.assertTrue(result.ok, result.to_dict())
        head = SP._read_head(project)[0]
        self.assertEqual(head["sealed_count"], 1)
        self.assertIn(
            SP._locator_key("checkpoint"),
            head["locator_keys"],
            "the head must bind the checkpoint locator key",
        )
        before, errors = journal_mod.semantic_receipts_for_operation_safe(
            project, "checkpoint"
        )
        self.assertEqual(len(before), 129)
        self.assertEqual(tuple(errors), ())

        SP._locator_path(project, "checkpoint").unlink()

        result = checkpoint(project, "tester", "RUN", ticket, "after loss")
        self.assertTrue(result.ok, result.to_dict())
        after, errors = journal_mod.semantic_receipts_for_operation_safe(
            project, "checkpoint"
        )
        self.assertEqual(tuple(errors), ())
        self.assertEqual(
            len(after),
            130,
            "a lost locator must be repaired by the next settlement, never "
            "published as a partial set",
        )
        self.assertEqual(SP.validate_projection_deep(project), (True, []))

    def test_a_lost_locator_makes_the_hot_reader_refuse(self):
        project, ticket = self.busy()
        self.assertTrue(checkpoint(project, "tester", "RUN", ticket, "step 0").ok)
        SP._locator_path(project, "checkpoint").unlink()
        records, errors = journal_mod.semantic_receipts_for_operation_safe(
            project, "checkpoint"
        )
        self.assertEqual(records, [])
        self.assertTrue(errors, "a lost locator must fail closed")
        self.assertTrue(any("locator key set diverges" in error for error in errors), errors)

    def test_a_first_ever_operation_still_settles_without_a_rebuild(self):
        project, ticket = self.busy()
        # ticket_add and claim already settled; a checked builder proves the
        # head is current before the first checkpoint.
        self.assertEqual(SP.state(project), SP.STATE_CURRENT)
        boom = AssertionError("a first-ever operation must not rebuild the projection")

        def explode(root):
            raise boom

        with patch.object(SP, "rebuild_projection", side_effect=explode):
            result = checkpoint(project, "tester", "RUN", ticket, "first")
        self.assertTrue(result.ok, result.to_dict())
        self.assertTrue(SP._locator_path(project, "checkpoint").exists())
        self.assertIn(
            SP._locator_key("checkpoint"),
            SP._read_head(project)[0]["locator_keys"],
        )

    def test_the_validator_reports_a_head_key_set_mismatch(self):
        project, ticket = self.busy()
        self.assertTrue(checkpoint(project, "tester", "RUN", ticket, "step 0").ok)
        SP._locator_path(project, "checkpoint").unlink()
        ok, errors = SP.validate_projection_deep(project)
        self.assertFalse(ok)
        self.assertTrue(any("locator key set diverges" in error for error in errors), errors)


if __name__ == "__main__":
    unittest.main()
