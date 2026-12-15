"""SRC-475 R003/R005 + T-2309: the typed machine action for a routed continuation.

The incident (SAIHANDOFF XIII): a 31-field response left the agent parsing
truncated JSON, reconstructing commands and guessing authority. The route
payload now carries ONE structured action -- kind, operation, arguments,
project_ref, authority_ref, continuation_ref -- beside the readable diagnostic
command. These controls hold the contract to behavior: the kind/operation
vocabularies are closed, inspect and resolve are distinct operations with
distinct semantics, an unregistered subcommand stays diagnostic-only, the
project is bound, an existing standing policy is named (never treated as a
blanket grant), and the dispatcher executes from the typed fields alone --
never by parsing the diagnostic command.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import journal  # noqa: E402
from saipen_engine.action_envelope import (  # noqa: E402
    KINDS,
    OPERATIONS,
    SEMANTICS,
    build_action,
    dispatch_action,
)
from saipen_engine.journal import hash_bytes  # noqa: E402
from saipen_engine.paths import runtime_lock_identity  # noqa: E402
from test_hermetic_env import hermetic_env, isolate_host_session  # noqa: E402
from test_t1363_zero_manual_entry import project  # noqa: E402


def setUpModule() -> None:
    isolate_host_session()


def conflict_project(case: unittest.TestCase, op_id: str = "op-2309conflict") -> Path:
    """A real CONFLICT journal entry: one applied target, one diverged target."""
    root = project(case, agent="saipen")
    saipen = root / ".saipen"
    log_bytes = (saipen / "LOG.md").read_bytes()
    state_bytes = (saipen / "STATE.md").read_bytes()
    new_log = log_bytes + b"\n- 05.12.26 00:01 [E-2] RUN: probe\n"
    new_state = state_bytes.replace(b"phase: DONE", b"phase: BUILD")
    entry = journal.Journal(root, op_id)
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
            {
                "path": ".saipen/STATE.md",
                "role": "state",
                "content": new_state,
                "before_hash": hash_bytes(state_bytes),
                "after_hash": hash_bytes(new_state),
            },
        ],
        verification_policy="none",
    )
    (saipen / "LOG.md").write_bytes(new_log)
    entry.mark("APPLYING", progress_index=1, target_index=0)
    (saipen / "STATE.md").write_bytes(
        state_bytes.replace(b"phase: DONE", b"phase: HUNT")
    )
    outcome = journal.recover(root, op_id)
    case.assertEqual(outcome.get("code"), "RECOVERY_CONFLICT", outcome)
    case.assertEqual(journal.inspect_op(root, op_id).get("status"), "CONFLICT")
    return root


class KindTests(unittest.TestCase):
    def envelope(self, routed: dict, ticket: str | None = None) -> dict:
        root = Path(tempfile.mkdtemp(prefix="t2297-env-"))
        try:
            return build_action(root, routed, ticket=ticket)
        finally:
            import shutil

            shutil.rmtree(root, ignore_errors=True)

    def test_a_phase_route_is_a_typed_continue(self):
        row = self.envelope({"action": "PHASE SCOUT T-7"}, ticket="T-7")
        self.assertEqual(row["kind"], "continue_work")
        self.assertEqual(row["arguments"]["phase"], "SCOUT")
        self.assertEqual(row["arguments"]["ticket"], "T-7")
        self.assertEqual(row["continuation_ref"], "T-7")
        self.assertEqual(row["execution"], "canonical-operation")

    def test_a_recovery_route_is_typed_and_names_its_operations(self):
        row = self.envelope(
            {"action": "saipen recover inspect op-3", "op_ids": ["op-3"]}
        )
        self.assertEqual(row["kind"], "recovery")
        self.assertEqual(row["arguments"]["operation_ids"], ["op-3"])

    def test_an_audit_route_is_typed(self):
        self.assertEqual(
            self.envelope({"action": "saipen audit ingest"})["kind"], "audit_ingest"
        )

    def test_a_future_gate_kind_is_preserved_as_a_typed_machine_kind(self):
        row = self.envelope(
            {"action": "saipen future refresh", "action_kind": "FUTURE_GATE_REFRESH"}
        )
        self.assertEqual(row["kind"], "future_gate")
        self.assertEqual(row["operation"], "future.refresh")

    def test_the_router_long_form_kinds_map_to_the_same_operations(self):
        for kind, action, operation in (
            ("FUTURE_GATE_REFINEMENT", "saipen future refine FG-12", "future.refine"),
            ("FUTURE_GATE_PROMOTION", "saipen future promote FG-12", "future.promote"),
        ):
            with self.subTest(kind=kind):
                row = self.envelope({"action": action, "action_kind": kind})
                self.assertEqual(row["operation"], operation)
        explicit_only = self.envelope(
            {"action": "", "action_kind": "FUTURE_GATE_PROMOTION"}
        )
        self.assertEqual(explicit_only["operation"], "future.promote")

    def test_an_unknown_command_is_diagnostic_only(self):
        row = self.envelope({"action": "some improvised glue"})
        self.assertEqual(row["kind"], "unclassified")
        self.assertEqual(row["execution"], "diagnostic-only")

    def test_every_kind_is_in_the_closed_vocabulary(self):
        for routed in (
            {"action": "PHASE SCOUT T-1"},
            {"action": "saipen recover x"},
            {"action": "saipen audit ingest"},
            {"action": "saipen improve"},
            {"action": "saipen status"},
            {},
            {"action": "whatever"},
        ):
            self.assertIn(self.envelope(routed)["kind"], KINDS, routed)

    def test_the_readable_command_is_never_an_argument(self):
        row = self.envelope({"action": "PHASE BUILD T-2"}, ticket="T-2")
        self.assertNotIn("command", row["arguments"])
        self.assertEqual(row["diagnostic_command"], "PHASE BUILD T-2")


class AuthorityAndProjectTests(unittest.TestCase):
    def isolated(self):
        """A disposable home, so no live fleet policy can arm or silence this."""
        from test_t2280_administrative_stops import isolate_home

        root = project(self)
        base = root.parent
        isolate_home(root, base)
        return root

    def test_the_project_ref_is_bound(self):
        root = self.isolated()
        row = build_action(root, {"action": "PHASE SCOUT T-1"}, ticket="T-1")
        self.assertTrue(row["project_ref"])
        self.assertEqual(row["continuation_ref"], "T-1")

    def test_a_captured_standing_policy_is_named_not_invented(self):
        from test_t2280_administrative_stops import install_standing_policy

        root = self.isolated()
        handoff = root.parent / f"{root.name}-policy.md"
        handoff.write_text(
            "The operator's standing retention policy permits accepting retired "
            "history ranges: missing-parent-edge and retired-range-adoption.\n",
            encoding="utf-8",
        )
        self.addCleanup(handoff.unlink, missing_ok=True)
        install_standing_policy(root, handoff)
        row = build_action(root, {"action": "saipen recover inspect op-1"})
        self.assertIsNotNone(row["authority_ref"], row)
        self.assertTrue(row["authority_ref"].startswith("standing-policy:"))

    def test_without_a_policy_no_authority_is_claimed(self):
        from unittest import mock

        from saipen_engine import history_retention

        root = self.isolated()
        with mock.patch.object(history_retention, "standing_policy", return_value=None):
            row = build_action(root, {"action": "saipen recover inspect op-1"})
        self.assertIsNone(row["authority_ref"])


class OperationIdentityTests(unittest.TestCase):
    """T-2309: `kind` alone never distinguished the operation."""

    def envelope(self, routed: dict, ticket: str | None = None) -> dict:
        root = Path(tempfile.mkdtemp(prefix="t2297-op-"))
        try:
            return build_action(root, routed, ticket=ticket)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_recover_inspect_and_resolve_are_distinct_operations(self):
        inspect = self.envelope(
            {"action": "saipen recover inspect op-3", "op_ids": ["op-3"]}
        )
        resolve = self.envelope(
            {"action": "saipen recover resolve op-3", "op_ids": ["op-3"]}
        )
        self.assertEqual(inspect["operation"], "recover.inspect")
        self.assertEqual(resolve["operation"], "recover.resolve")
        self.assertEqual(inspect["kind"], resolve["kind"], "same family")
        self.assertEqual(inspect["semantics"], "observation")
        self.assertEqual(resolve["semantics"], "mutation")
        self.assertNotEqual(inspect["operation"], resolve["operation"])

    def test_an_unsupported_recover_subcommand_is_diagnostic_only(self):
        row = self.envelope({"action": "saipen recover nonsense", "op_ids": ["op-3"]})
        self.assertIsNone(row["operation"])
        self.assertEqual(row["kind"], "unclassified")
        self.assertEqual(row["execution"], "diagnostic-only")

    def test_status_and_next_are_distinct_observations(self):
        status = self.envelope({"action": "saipen status"})
        next_action = self.envelope({"action": "saipen next"})
        self.assertEqual(status["operation"], "status.read")
        self.assertEqual(next_action["operation"], "next.read")
        self.assertNotEqual(status["operation"], next_action["operation"])
        self.assertEqual(status["semantics"], "observation")
        self.assertEqual(next_action["semantics"], "observation")

    def test_an_ambiguous_recovery_id_set_is_not_executable(self):
        row = self.envelope(
            {"action": "saipen recover resolve op-3", "op_ids": ["op-3", "op-4"]}
        )
        self.assertIsNone(row["operation"])
        self.assertEqual(row["execution"], "diagnostic-only")

    def test_a_large_recovery_set_is_bound_by_its_actual_contents(self):
        # T-2309: a route may name many historical operations. The envelope
        # never substitutes a count for the ids; the digest binds the exact
        # set so a dispatcher can prove it received the same contents.
        operation_ids = [f"op-{index:032x}" for index in range(200)]
        row = self.envelope({"action": "saipen recover", "op_ids": operation_ids})
        self.assertEqual(row["operation"], "recover.run")
        self.assertEqual(row["arguments"]["operation_ids"], operation_ids)
        self.assertTrue(row["arguments"]["operation_set_sha256"].startswith("ops:"))
        smaller = self.envelope({"action": "saipen recover", "op_ids": operation_ids[:-1]})
        self.assertNotEqual(
            row["arguments"]["operation_set_sha256"],
            smaller["arguments"]["operation_set_sha256"],
        )

    def test_every_registered_operation_has_the_closed_semantics_and_authority(self):
        from saipen_engine.action_envelope import AUTHORITIES

        for operation, spec in OPERATIONS.items():
            self.assertIn(spec["semantics"], SEMANTICS, operation)
            self.assertIn(spec["authority"], AUTHORITIES, operation)
            self.assertIn(spec["kind"], KINDS, operation)


class DispatchTests(unittest.TestCase):
    """Execution is driven by the typed envelope, never the diagnostic string."""

    def test_inspect_executes_read_only(self):
        root = conflict_project(self, "op-inspect")
        envelope = build_action(
            root, {"action": "saipen recover inspect op-inspect", "op_ids": ["op-inspect"]}
        )
        before = {
            rel: (root / rel).read_bytes()
            for rel in (".saipen/LOG.md", ".saipen/STATE.md", ".saipen/BOARD.md")
        }
        outcome = dispatch_action(root, envelope)
        self.assertTrue(outcome["ok"], outcome)
        self.assertTrue(outcome["dispatched"])
        self.assertEqual(outcome["operation"], "recover.inspect")
        self.assertEqual(outcome["semantics"], "observation")
        self.assertEqual(outcome["code"], "CONFLICT_INSPECT")
        self.assertEqual(outcome["result"]["status"], "CONFLICT")
        for rel, content in before.items():
            self.assertEqual((root / rel).read_bytes(), content, rel)

    def test_resolve_executes_the_typed_operation_even_with_a_tampered_diagnostic(self):
        root = conflict_project(self, "op-resolve")
        envelope = build_action(
            root, {"action": "saipen recover resolve op-resolve", "op_ids": ["op-resolve"]}
        )
        envelope["diagnostic_command"] = "saipen status"
        outcome = dispatch_action(root, envelope)
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(outcome["operation"], "recover.resolve")
        self.assertEqual(outcome["semantics"], "mutation")
        self.assertEqual(outcome["code"], "RESOLVED")
        status = journal.inspect_op(root, "op-resolve")
        self.assertEqual(status["status"], "RESOLVED")

    def test_a_replayed_resolve_is_idempotent(self):
        root = conflict_project(self, "op-replay")
        envelope = build_action(
            root, {"action": "saipen recover resolve op-replay", "op_ids": ["op-replay"]}
        )
        first = dispatch_action(root, envelope)
        second = dispatch_action(root, envelope)
        self.assertEqual(first["code"], "RESOLVED")
        self.assertTrue(second["ok"], second)
        self.assertEqual(second["code"], "ALREADY_APPLIED")

    def test_a_stale_operation_cannot_execute(self):
        root = project(self)
        envelope = build_action(
            root, {"action": "saipen recover inspect op-absent", "op_ids": ["op-absent"]}
        )
        outcome = dispatch_action(root, envelope)
        self.assertFalse(outcome["ok"])
        self.assertEqual(outcome["code"], "TICKET_NOT_FOUND")

    def test_a_wrong_project_action_cannot_execute(self):
        owner = project(self)
        other = project(self)
        envelope = build_action(
            owner, {"action": "saipen recover inspect op-absent", "op_ids": ["op-absent"]}
        )
        outcome = dispatch_action(other, envelope)
        self.assertFalse(outcome["ok"])
        self.assertEqual(outcome["code"], "ACTION_WRONG_PROJECT")

    def test_an_unregistered_operation_never_executes(self):
        root = project(self)
        envelope = build_action(
            root, {"action": "saipen recover nonsense", "op_ids": ["op-3"]}
        )
        outcome = dispatch_action(root, envelope)
        self.assertFalse(outcome["ok"])
        self.assertEqual(outcome["code"], "UNKNOWN_OPERATION")

    def test_argument_vocabulary_is_closed(self):
        root = conflict_project(self, "op-args")
        envelope = build_action(
            root, {"action": "saipen recover inspect op-args", "op_ids": ["op-args"]}
        )
        envelope["arguments"]["resolution"] = "replan"
        outcome = dispatch_action(root, envelope)
        self.assertFalse(outcome["ok"])
        self.assertEqual(outcome["code"], "INVALID_ACTION_ARGUMENTS")

    def test_status_and_next_dispatch_by_typed_operation(self):
        root = project(self)
        status = build_action(root, {"action": "saipen status"})
        next_action = build_action(root, {"action": "saipen next"})
        status_out = dispatch_action(root, status)
        next_out = dispatch_action(root, next_action)
        self.assertEqual(status_out["operation"], "status.read")
        self.assertEqual(next_out["operation"], "next.read")
        self.assertFalse(status_out["dispatched"])
        self.assertFalse(next_out["dispatched"])
        # Tampering with the readable text changes nothing the dispatcher sees.
        status["diagnostic_command"] = "saipen next"
        again = dispatch_action(root, status)
        self.assertEqual(again["operation"], "status.read")


class PayloadIntegrationTests(unittest.TestCase):
    def test_the_continue_payload_carries_the_typed_action(self):
        import test_t1614_future_gate as H

        base, root = H._project(intent="converge")
        self.addCleanup(__import__("shutil").rmtree, base, True)
        H._add(root, "the fixture work of the envelope control")
        state = root / ".saipen" / "STATE.md"
        lines = []
        for line in state.read_text(encoding="utf-8").splitlines():
            lines.append(line)
            if line.startswith("execution_intent: converge"):
                lines.append("converge_target: crew")
        state.write_text(chr(10).join(lines) + chr(10), encoding="utf-8")
        completed = subprocess.run(
            [sys.executable, str(TOOLS / "saipen.py"), "--json",
             "--project-root", str(root), "continue"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=hermetic_env(), timeout=180, check=False,
        )
        payload = json.loads(completed.stdout)
        envelope = payload.get("action_envelope")
        self.assertIsInstance(envelope, dict, payload)
        self.assertIn(envelope["kind"], KINDS, envelope)
        self.assertEqual(envelope["continuation_ref"], payload.get("ticket"), envelope)
        self.assertTrue(envelope["project_ref"], envelope)
        self.assertEqual(envelope["diagnostic_command"], payload.get("action"), envelope)
        # T-2309: the first output contract travels with the first action.
        presentation = payload.get("presentation")
        self.assertIsInstance(presentation, dict, payload)
        self.assertEqual(presentation.get("reply_language"), "et", presentation)
        self.assertEqual(presentation.get("source"), "STYLE.md", presentation)
        self.assertTrue(presentation.get("style_contract"), presentation)


if __name__ == "__main__":
    unittest.main()
