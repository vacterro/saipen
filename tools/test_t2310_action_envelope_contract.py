"""T-2310 / SAIHANDOFF XVIII: the machine dispatcher validates its whole contract.

The reproduced defect: a valid recover.resolve envelope was corrupted on four
independent fields -- schema 999, authority_ref None, a false operation-set
digest, and a plural id naming another operation -- and dispatch_action still
settled a real conflict. The dispatcher's docstring promised schema validation
it never performed, and no cross-field identity bound the singular operation id
to the plural set.

These controls drive a REAL conflict journal fixture (one applied target, one
diverged target) and assert that every invalid field, alone and in
combination, is refused before any journal byte moves. The valid action still
executes, so routine recovery is preserved. The long `--adopt-legacy` command
from the original incident has an exact typed representation and remains
operator-owned.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import journal  # noqa: E402
from saipen_engine.action_envelope import (  # noqa: E402
    SCHEMA_VERSION,
    _operation_set_digest,
    build_action,
    dispatch_action,
)
from saipen_engine.journal import hash_bytes  # noqa: E402
from saipen_engine.paths import runtime_lock_identity  # noqa: E402
from test_hermetic_env import isolate_host_session  # noqa: E402
from test_t2297_action_envelope import conflict_project  # noqa: E402
from test_t1363_zero_manual_entry import project  # noqa: E402


def setUpModule() -> None:
    isolate_host_session()


JOURNAL_BYTES = (".saipen/LOG.md", ".saipen/STATE.md", ".saipen/BOARD.md")


def snapshot(root: Path) -> dict:
    found = {
        rel: (root / rel).read_bytes() for rel in JOURNAL_BYTES if (root / rel).is_file()
    }
    found["journal"] = b"|".join(
        path.read_bytes()
        for path in sorted((root / ".saipen" / "recovery").rglob("*"))
        if path.is_file()
    )
    return found


class InvalidEnvelopeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = conflict_project(self, "op-contract")
        self.envelope = build_action(
            self.root,
            {
                "action": "saipen recover resolve op-contract",
                "op_ids": ["op-contract"],
            },
        )
        self.assertEqual(self.envelope["operation"], "recover.resolve")

    def assert_refused(self, outcome: dict, code: str | None = None) -> None:
        self.assertFalse(outcome.get("ok"), outcome)
        if code is not None:
            self.assertEqual(outcome.get("code"), code, outcome)
        self.assertEqual(
            journal.inspect_op(self.root, "op-contract").get("status"),
            "CONFLICT",
            "a refused envelope must not settle the conflict",
        )

    def test_the_valid_envelope_still_settles_the_conflict(self):
        envelope = dict(self.envelope, arguments=dict(self.envelope["arguments"]))
        outcome = dispatch_action(self.root, envelope)
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(outcome["code"], "RESOLVED")
        self.assertEqual(outcome.get("authority_basis"), "canonical-conflict-applicability")
        self.assertEqual(
            journal.inspect_op(self.root, "op-contract").get("status"), "RESOLVED"
        )

    def test_an_unsupported_schema_is_refused(self):
        for value in (999, 1, "2", None):
            with self.subTest(schema=value):
                envelope = dict(self.envelope, arguments=dict(self.envelope["arguments"]))
                envelope["schema"] = value
                self.assert_refused(
                    dispatch_action(self.root, envelope), "ACTION_SCHEMA_UNSUPPORTED"
                )

    def test_a_missing_schema_is_refused(self):
        envelope = dict(self.envelope, arguments=dict(self.envelope["arguments"]))
        envelope.pop("schema")
        self.assert_refused(
            dispatch_action(self.root, envelope), "ACTION_SCHEMA_UNSUPPORTED"
        )

    def test_family_semantics_and_authority_tokens_must_match_the_registry(self):
        cases = (
            ("kind", "observe"),
            ("semantics", "observation"),
            ("authority_required", "none"),
            ("continuation_ref", "not-a-ticket"),
        )
        for field, value in cases:
            with self.subTest(field=field):
                envelope = dict(self.envelope, arguments=dict(self.envelope["arguments"]))
                envelope[field] = value
                self.assert_refused(dispatch_action(self.root, envelope), "INVALID_ACTION")

    def test_a_forged_authority_reference_is_refused(self):
        envelope = dict(self.envelope, arguments=dict(self.envelope["arguments"]))
        envelope["authority_ref"] = "standing-policy:" + "0" * 64
        self.assert_refused(
            dispatch_action(self.root, envelope), "ACTION_AUTHORITY_REFERENCE_UNKNOWN"
        )

    def test_an_operation_id_outside_its_grammar_is_refused(self):
        for value in ("../escape", "op id", "", "op-contract\n"):
            with self.subTest(operation_id=value):
                envelope = dict(self.envelope, arguments=dict(self.envelope["arguments"]))
                envelope["arguments"]["operation_id"] = value
                if "operation_ids" in envelope["arguments"]:
                    envelope["arguments"]["operation_ids"] = [value]
                    envelope["arguments"]["operation_set_sha256"] = _operation_set_digest([value])
                self.assert_refused(
                    dispatch_action(self.root, envelope), "INVALID_ACTION_ARGUMENTS"
                )

    def test_a_plural_id_set_that_disagrees_with_the_singular_id_is_refused(self):
        envelope = dict(self.envelope, arguments=dict(self.envelope["arguments"]))
        envelope["arguments"]["operation_ids"] = ["op-other"]
        envelope["arguments"]["operation_set_sha256"] = _operation_set_digest(["op-other"])
        self.assert_refused(
            dispatch_action(self.root, envelope), "INVALID_ACTION_ARGUMENTS"
        )

    def test_a_second_plural_id_is_refused(self):
        envelope = dict(self.envelope, arguments=dict(self.envelope["arguments"]))
        ids = ["op-contract", "op-other"]
        envelope["arguments"]["operation_ids"] = ids
        envelope["arguments"]["operation_set_sha256"] = _operation_set_digest(ids)
        self.assert_refused(
            dispatch_action(self.root, envelope), "INVALID_ACTION_ARGUMENTS"
        )

    def test_an_incorrect_operation_set_digest_is_refused(self):
        for value in ("ops:incorrect", "ops:" + "0" * 64, None):
            with self.subTest(digest=value):
                envelope = dict(self.envelope, arguments=dict(self.envelope["arguments"]))
                if value is None:
                    envelope["arguments"].pop("operation_set_sha256")
                else:
                    envelope["arguments"]["operation_set_sha256"] = value
                self.assert_refused(
                    dispatch_action(self.root, envelope), "INVALID_ACTION_ARGUMENTS"
                )

    def test_a_digest_without_ids_is_refused(self):
        envelope = dict(self.envelope, arguments=dict(self.envelope["arguments"]))
        envelope["arguments"].pop("operation_ids")
        envelope["arguments"]["operation_set_sha256"] = _operation_set_digest(["op-contract"])
        self.assert_refused(
            dispatch_action(self.root, envelope), "INVALID_ACTION_ARGUMENTS"
        )

    def test_a_resolution_outside_the_closed_vocabulary_is_refused(self):
        for value in ("nuke", "ACCEPT_LIVE", ""):
            with self.subTest(resolution=value):
                envelope = dict(self.envelope, arguments=dict(self.envelope["arguments"]))
                envelope["arguments"]["resolution"] = value
                self.assert_refused(
                    dispatch_action(self.root, envelope), "INVALID_ACTION_ARGUMENTS"
                )

    def test_non_conflict_operation_is_not_an_applicable_mutation(self):
        # A real journal operation that is mid-apply, not a conflict: there is
        # no settlement to perform, so the dispatcher must not invent one.
        root = project(self)
        saipen = root / ".saipen"
        log_bytes = (saipen / "LOG.md").read_bytes()
        new_log = log_bytes + b"\n- 05.12.26 00:02 [E-3] RUN: probe\n"
        entry = journal.Journal(root, "op-applying")
        entry.start(
            "checkpoint",
            "saipen",
            runtime_lock_identity(root),
            "h",
            [
                {
                    "path": ".saipen/LOG.md",
                    "role": "log",
                    "content": new_log,
                    "before_hash": hash_bytes(log_bytes),
                    "after_hash": hash_bytes(new_log),
                },
            ],
            verification_policy="none",
        )
        entry.mark("APPLYING", progress_index=1, target_index=0)
        envelope = build_action(
            root, {"action": "saipen recover resolve op-applying", "op_ids": ["op-applying"]}
        )
        before = snapshot(root)
        outcome = dispatch_action(root, envelope)
        self.assertFalse(outcome["ok"], outcome)
        self.assertEqual(outcome["code"], "ACTION_NOT_APPLICABLE", outcome)
        self.assertEqual(outcome.get("operation_status"), "APPLYING")
        self.assertEqual(snapshot(root), before)

    def test_a_settled_operation_never_reports_a_fresh_mutation(self):
        root = conflict_project(self, "op-settled")
        envelope = build_action(
            root, {"action": "saipen recover resolve op-settled", "op_ids": ["op-settled"]}
        )
        self.assertTrue(dispatch_action(root, envelope)["ok"])
        again = build_action(
            root, {"action": "saipen recover resolve op-settled", "op_ids": ["op-settled"]}
        )
        outcome = dispatch_action(root, again)
        self.assertEqual(outcome["code"], "ALREADY_APPLIED")
        self.assertTrue(outcome["ok"])

    def test_every_corruption_in_combination_is_refused_before_any_effect(self):
        envelope = dict(self.envelope, arguments=dict(self.envelope["arguments"]))
        envelope["schema"] = 999
        envelope["authority_ref"] = None
        envelope["arguments"]["operation_set_sha256"] = "ops:incorrect"
        envelope["arguments"]["operation_ids"] = ["op-other"]
        envelope["arguments"]["resolution"] = "replan"
        # The exact reported reproduction: five fields disagree, the conflict
        # must survive untouched.
        self.assert_refused(dispatch_action(self.root, envelope))
        inspected = journal.inspect_op(self.root, "op-contract")
        self.assertEqual(inspected["status"], "CONFLICT")
        self.assertEqual(inspected["conflicting_locations"], [".saipen/STATE.md"])

    def test_the_diagnostic_text_is_still_never_the_interface(self):
        envelope = dict(self.envelope, arguments=dict(self.envelope["arguments"]))
        envelope["diagnostic_command"] = "saipen status"
        outcome = dispatch_action(self.root, envelope)
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(outcome["operation"], "recover.resolve")


class AdoptLegacyRepresentationTests(unittest.TestCase):
    def test_the_long_recovery_command_has_an_exact_typed_shape(self):
        root = project(self)
        ids = ["T-11", "T-12", "T-13"]
        routed = {
            "action": "saipen recover --adopt-legacy " + ",".join(ids),
            "op_ids": ids,
        }
        envelope = build_action(root, routed)
        self.assertEqual(envelope["operation"], "recover.adopt_legacy")
        self.assertEqual(envelope["semantics"], "mutation")
        self.assertEqual(envelope["authority_required"], "operator-decision")
        self.assertEqual(envelope["arguments"]["operation_ids"], ids)
        self.assertEqual(
            envelope["arguments"]["operation_set_sha256"], _operation_set_digest(ids)
        )
        self.assertNotIn("tickets", envelope["arguments"])
        outcome = dispatch_action(root, envelope)
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(outcome["code"], "HOST_DISPATCH_REQUIRED")
        self.assertFalse(outcome["dispatched"])

    def test_an_id_set_that_disagrees_with_the_command_is_not_typed(self):
        root = project(self)
        envelope = build_action(
            root,
            {
                "action": "saipen recover --adopt-legacy T-11,T-12",
                "op_ids": ["T-11"],
            },
        )
        self.assertIsNone(envelope["operation"])
        self.assertEqual(envelope["execution"], "diagnostic-only")

    def test_the_typed_set_is_still_refused_when_the_digest_lies(self):
        root = project(self)
        envelope = build_action(
            root, {"action": "saipen recover --adopt-legacy T-11,T-12"}
        )
        envelope = dict(envelope, arguments=dict(envelope["arguments"]))
        envelope["arguments"]["operation_set_sha256"] = "ops:incorrect"
        outcome = dispatch_action(root, envelope)
        self.assertFalse(outcome["ok"], outcome)
        self.assertEqual(outcome["code"], "INVALID_ACTION_ARGUMENTS")
        self.assertFalse(outcome.get("dispatched"))


class RealFixtureMutationTests(unittest.TestCase):
    """The refusal is proven by journal bytes, not only by the answer code."""

    def test_every_refused_field_leaves_the_fixture_untouched(self):
        fields = (
            ("schema", 999),
            ("authority_required", "none"),
            ("continuation_ref", "bogus"),
        )
        for field, value in fields:
            with self.subTest(field=field):
                root = conflict_project(self, "op-bytes")
                envelope = build_action(
                    root, {"action": "saipen recover resolve op-bytes", "op_ids": ["op-bytes"]}
                )
                envelope = dict(envelope, arguments=dict(envelope["arguments"]))
                envelope[field] = value
                before = snapshot(root)
                outcome = dispatch_action(root, envelope)
                self.assertFalse(outcome.get("ok"), outcome)
                self.assertEqual(snapshot(root), before, field)
                self.assertEqual(
                    journal.inspect_op(root, "op-bytes").get("status"), "CONFLICT"
                )

    def test_a_valid_schema_bound_envelope_is_the_only_one_that_moves_bytes(self):
        root = conflict_project(self, "op-valid")
        envelope = build_action(
            root, {"action": "saipen recover resolve op-valid", "op_ids": ["op-valid"]}
        )
        before = snapshot(root)
        outcome = dispatch_action(root, envelope)
        self.assertTrue(outcome["ok"], outcome)
        self.assertNotEqual(snapshot(root), before)
        self.assertEqual(outcome["code"], "RESOLVED")
        self.assertEqual(SCHEMA_VERSION, 2)


if __name__ == "__main__":
    unittest.main()
