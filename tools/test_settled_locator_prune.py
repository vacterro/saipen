"""T-2351: a rebuild must prune locators for operations that lost all members.

RED (pre-fix): the one canonical `rebuild_projection` wrote a locator for every
operation it found in the settled membership but never removed locators for
operations that no longer had any. Receipt retention can empty an operation, so
the orphan locator kept advertising names no segment carried, and every read of
that operation failed closed forever with "locator advertises names the segment
does not carry" -- blocking convergence attribution with "operation receipt
corruption" and no receipt left to blame.

GREEN: after the rebuild, an operation with zero membership has no locator,
its query answers the honest empty list with no error, a live operation's
locator survives, and the projection still validates deep.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import journal as journal_mod  # noqa: E402
from saipen_engine import settled_projection as SP  # noqa: E402
from saipen_engine.operations import (  # noqa: E402
    apply_claim,
    checkpoint,
)
from test_hermetic_env import isolate_host_session  # noqa: E402
from test_orchestration_repair import OrchestrationFixture  # noqa: E402


def setUpModule() -> None:
    isolate_host_session()


class LocatorPruneTests(OrchestrationFixture):
    def test_rebuild_prunes_a_locator_whose_operation_lost_all_membership(self):
        project = self.make_project()
        ticket = self.add(project, "locator prune fixture")
        self.assertTrue(apply_claim(project, ticket, "tester").ok)
        self.assertTrue(checkpoint(project, "tester", "RUN", ticket, "step 0").ok)
        self.assertTrue(checkpoint(project, "tester", "RUN", ticket, "step 1").ok)
        self.assertEqual(SP.state(project), SP.STATE_CURRENT)
        checkpoint_locator = SP._locator_path(project, "checkpoint")
        claim_locator = SP._locator_path(project, "claim")
        self.assertTrue(checkpoint_locator.exists())

        # Simulate retention emptying the operation after the last rebuild.
        for entry in (project / journal_mod.SETTLED_DIR).iterdir():
            if entry.is_dir() and entry.name.startswith("checkpoint-"):
                shutil.rmtree(entry)

        rebuilt = SP.rebuild_projection(project)
        self.assertTrue(rebuilt["ok"], rebuilt)
        self.assertFalse(
            checkpoint_locator.exists(),
            "a locator whose operation has no membership must not survive the rebuild",
        )
        records, errors = journal_mod.semantic_receipts_for_operation_safe(
            project, "checkpoint"
        )
        self.assertEqual(records, [])
        self.assertEqual(tuple(errors), ())
        self.assertTrue(claim_locator.exists(), "a live operation's locator must survive")
        self.assertEqual(SP.validate_projection_deep(project), (True, []))


class LocatorValidationTests(OrchestrationFixture):
    """T-2357: the forensic validator must prove the locator map too."""

    def busy(self):
        project = self.make_project()
        ticket = self.add(project, "locator validation fixture")
        self.assertTrue(apply_claim(project, ticket, "tester").ok)
        self.assertTrue(checkpoint(project, "tester", "RUN", ticket, "step 0").ok)
        self.assertEqual(SP.state(project), SP.STATE_CURRENT)
        return project

    def test_a_dangling_locator_is_reported_and_the_rebuild_prunes_it(self):
        project = self.busy()
        SP._write_locator(
            project, "ghost-op", [{"loc": SP.ACTIVE_ID, "names": ["ghost-name"]}]
        )
        ok, errors = SP.validate_projection_deep(project)
        self.assertFalse(ok, "deep validation trusted a dangling locator")
        self.assertTrue(
            any("does not carry" in error or "membership diverges" in error for error in errors),
            errors,
        )
        rebuilt = SP.rebuild_projection(project)
        self.assertTrue(rebuilt["ok"], rebuilt)
        self.assertFalse(SP._locator_path(project, "ghost-op").exists())
        self.assertEqual(SP.validate_projection_deep(project), (True, []))

    def test_a_missing_locator_is_refused_not_silently_empty(self):
        project = self.busy()
        claim_locator = SP._locator_path(project, "claim")
        self.assertTrue(claim_locator.exists())
        claim_locator.unlink()
        # T-2363: a lost locator now FAILS CLOSED instead of answering a silent
        # zero (or partial) match; the head's bound key set makes the loss
        # visible to the bounded reader itself.
        records, errors = journal_mod.semantic_receipts_for_operation_safe(project, "claim")
        self.assertEqual(records, [])
        self.assertTrue(
            tuple(errors),
            "a lost locator must refuse bounded trust, never answer zero matches",
        )
        self.assertTrue(
            any("locator key set diverges" in error for error in errors), errors
        )
        ok, errors = SP.validate_projection_deep(project)
        self.assertFalse(ok, "deep validation missed a missing locator")
        self.assertTrue(
            any("locator missing for settled operation" in error for error in errors),
            errors,
        )
        rebuilt = SP.rebuild_projection(project)
        self.assertTrue(rebuilt["ok"], rebuilt)
        self.assertEqual(SP.validate_projection_deep(project), (True, []))


if __name__ == "__main__":
    import unittest

    unittest.main()
