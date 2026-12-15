"""T-2330 / SRC-490: machine continuation disposition, wait contract, attachment identity.

Covers the handoff's required demonstrations that live in this engine:

A. A healthy background gate produces a non-runnable wait disposition.
B. Independent authorized work remains available while a gate runs.
C. A completed (absent/stale) gate makes the successor action runnable.
D. A failed/stale marker never freezes the project (repair stays routed).
E. Duplicate completion observations are safe/deterministic.
F. Original attachment bytes survive queued admission.
G. A model-authored summary cannot replace the recorded original source identity.
H. A correct authorization refusal cannot satisfy an absent mutation (external
   dependency evidence is UNFIT, never FIT).
I. Unrelated focused UNIT PASS cannot satisfy a live/runtime requirement.
J. The compact continuation projection preserves the critical facts.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import continuation, evidence_fitness, inflight, intake  # noqa: E402

LANE = {
    "kind": "core-unit",
    "ticket": "T-2328",
    "pid": 4242,
    "since": "2026-12-08T01:29:08Z",
    "tree_frozen": True,
    "refusal_code": "TREE_UNDER_TEST",
    "await": inflight.AWAIT_RULE,
    "parallel_lane": list(inflight.PARALLEL_LANE),
}
STATE = {"phase": "REVIEW", "task": "T-2328", "next_action": "PHASE REVIEW T-2328"}
ROUTED = {"action": "PHASE REVIEW T-2328", "ticket": "T-2328", "reason": "finish"}


class ContinuationDispositionTests(unittest.TestCase):
    def test_a_healthy_gate_is_a_non_runnable_wait_not_a_phase_instruction(self):
        projected = continuation.project(
            STATE, ROUTED, lane=LANE, project_ref="p", subject={"id": "T-2328"}
        )
        self.assertEqual(projected["disposition"], continuation.AWAITING_VERIFICATION)
        self.assertFalse(projected["runnable"])
        self.assertEqual(projected["action"], "PHASE REVIEW T-2328")
        self.assertEqual(projected["successor_action"], "PHASE REVIEW T-2328")
        self.assertEqual(projected["awaited_operation"]["pid"], 4242)
        self.assertEqual(projected["awaited_operation"]["ticket"], "T-2328")
        self.assertIn("4242", projected["resume_on"])
        self.assertFalse(projected["requires_operator"])

    def test_b_independent_work_is_projected_while_the_gate_runs(self):
        projected = continuation.project(STATE, ROUTED, lane=LANE, project_ref="p")
        self.assertTrue(projected["independent_work"]["available"])
        self.assertTrue(projected["independent_work"]["items"])
        self.assertEqual(
            projected["independent_work"]["items"], list(inflight.PARALLEL_LANE)
        )

    def test_c_completed_gate_makes_the_successor_runnable(self):
        projected = continuation.project(STATE, ROUTED, lane=None, project_ref="p")
        self.assertEqual(projected["disposition"], continuation.RUNNABLE)
        self.assertTrue(projected["runnable"])
        self.assertIsNone(projected["awaited_operation"])
        self.assertIsNone(projected["resume_on"])
        self.assertEqual(projected["subject"]["verification"], "PENDING")

    def test_d_stale_and_dead_markers_never_freeze_or_require_an_operator(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            marker = root / inflight.MARKER_REL
            marker.parent.mkdir(parents=True)
            for stale in (
                {"pid": 2 ** 31 - 3},
                {"started": time.time() - inflight.MAX_AGE_S - 60},
                {"schema": 2},
            ):
                record = {
                    "schema": 1,
                    "kind": "core-unit",
                    "ticket": "T-9",
                    "command": "core_unit evidence",
                    "pid": os.getpid(),
                    "pid_created": inflight._process_created(os.getpid()),
                    "started": time.time(),
                    "started_utc": "2026-12-08T00:00:00Z",
                }
                record.update(stale)
                marker.write_text(json.dumps(record), encoding="utf-8")
                self.assertIsNone(inflight.current(root))
                self.assertIsNone(inflight.lane(root))
            # With no live lane the routed repair action is runnable again.
            projected = continuation.project(STATE, ROUTED, lane=None, project_ref="p")
            self.assertEqual(projected["disposition"], continuation.RUNNABLE)

    def test_e_duplicate_completion_observation_is_deterministic(self):
        first = continuation.project(STATE, ROUTED, lane=LANE, project_ref="p")
        second = continuation.project(STATE, ROUTED, lane=LANE, project_ref="p")
        self.assertEqual(first, second)

    def test_j_compact_projection_preserves_the_critical_facts(self):
        projected = continuation.project(
            STATE, ROUTED, lane=LANE, project_ref="v:\\project"
        )
        for key in (
            "schema",
            "project_ref",
            "ticket",
            "phase",
            "subject",
            "disposition",
            "runnable",
            "action",
            "awaited_operation",
            "resume_on",
            "successor_action",
            "independent_work",
            "requires_operator",
            "reason",
        ):
            self.assertIn(key, projected)
        self.assertEqual(projected["project_ref"], "v:\\project")
        self.assertEqual(projected["ticket"], "T-2328")
        self.assertEqual(projected["phase"], "REVIEW")
        self.assertEqual(projected["subject"]["ticket"], "T-2328")
        self.assertEqual(projected["subject"]["phase"], "REVIEW")
        self.assertEqual(projected["subject"]["verification"], "IN_FLIGHT")

    def test_operator_wait_and_terminal_are_distinct(self):
        wait = continuation.project(STATE, {"action": "WAIT: operator decision"})
        self.assertEqual(wait["disposition"], continuation.OPERATOR_REQUIRED)
        self.assertFalse(wait["runnable"])
        self.assertTrue(wait["requires_operator"])
        terminal = continuation.project(
            STATE, {"action": "saiops idle", "stop_reason": "NO_ADMISSIBLE_WORK"}
        )
        self.assertEqual(terminal["disposition"], continuation.TERMINAL)
        recovery = continuation.project(STATE, ROUTED, recovery_pending=True)
        self.assertEqual(recovery["disposition"], continuation.RECOVERY_REQUIRED)


class AttachmentIdentityTests(unittest.TestCase):
    def _project(self) -> Path:
        from test_guard_hostile_matrix import active_project

        return active_project()

    def test_f_original_bytes_survive_queued_admission_before_derivation(self):
        root = self._project()
        with tempfile.TemporaryDirectory() as tmp:
            delivered = Path(tmp) / "SAIHANDOFF XXV.txt"
            raw = "\ufeff# HANDOFF\n\nexact operator-delivered bytes\n".encode("utf-8")
            delivered.write_bytes(raw)
            import hashlib

            digest = hashlib.sha256(raw).hexdigest()
            captured = intake.capture(
                root,
                raw.decode("utf-8-sig"),
                source_kind="user_instruction",
                request_provenance={"witness": "model_supplied"},
                attachment={
                    "delivery": "host_file",
                    "path": str(delivered),
                    "sha256": digest,
                    "size_bytes": len(raw),
                },
            )
        self.assertTrue(captured.get("ok"), captured)
        receipt = captured["receipt"]
        meta = json.loads(
            (root / f".saipen/intake/active/{receipt}.meta.json").read_text(
                encoding="utf-8"
            )
        )
        attachment = meta["operator_attachment"]
        self.assertEqual(attachment["sha256"], digest)
        self.assertEqual(attachment["size_bytes"], len(raw))
        self.assertEqual(attachment["delivery"], "host_file")
        sidecar = root / attachment["preserved"]
        self.assertTrue(sidecar.is_file())
        self.assertEqual(sidecar.read_bytes(), raw)
        # The body is the exact text handed to intake; derivation is deferred.
        body = (root / f".saipen/intake/active/{receipt}.md").read_text(encoding="utf-8")
        self.assertEqual(body, raw.decode("utf-8-sig"))
        self.assertEqual(json.loads(
            (root / f".saipen/intake/contracts/{receipt}.json").read_text(encoding="utf-8")
        )["clauses"], {})

    def test_g_a_model_summary_never_borrows_the_attachment_identity(self):
        root = self._project()
        summary = intake.capture(
            root,
            "# User request\n\nexecute SAIHANDOFF XXV: durable mailbox message identity\n",
            source_kind="user_instruction",
            request_provenance={"witness": "model_supplied"},
        )
        self.assertTrue(summary.get("ok"), summary)
        meta = json.loads(
            (root / f".saipen/intake/active/{summary['receipt']}.meta.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertNotIn("operator_attachment", meta)
        self.assertEqual(meta["request_provenance"]["witness"], "model_supplied")

        with tempfile.TemporaryDirectory() as tmp:
            delivered = Path(tmp) / "original.txt"
            raw = b"# ORIGINAL\n\noperator delivered\n"
            delivered.write_bytes(raw)
            import hashlib

            original = intake.capture(
                root,
                raw.decode("utf-8"),
                source_kind="user_instruction",
                request_provenance={"witness": "model_supplied"},
                attachment={
                    "delivery": "host_file",
                    "path": str(delivered),
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "size_bytes": len(raw),
                },
            )
        self.assertTrue(original.get("ok"), original)
        self.assertNotEqual(original["receipt"], summary["receipt"])
        # The summary's provenance stays model_supplied: an attachment beside a
        # different receipt never retroactively authenticates the summary.
        summary_meta = json.loads(
            (root / f".saipen/intake/active/{summary['receipt']}.meta.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertNotIn("operator_attachment", summary_meta)

    def test_h_a_corrupt_sidecar_is_repaired_not_trusted(self):
        root = self._project()
        import hashlib

        with tempfile.TemporaryDirectory() as tmp:
            delivered = Path(tmp) / "original.txt"
            raw = b"# ORIGINAL\n\noperator delivered\n"
            delivered.write_bytes(raw)
            digest = hashlib.sha256(raw).hexdigest()
            attachment = {
                "delivery": "host_file",
                "path": str(delivered),
                "sha256": digest,
                "size_bytes": len(raw),
            }
            captured = intake.capture(
                root,
                raw.decode("utf-8"),
                source_kind="user_instruction",
                request_provenance={"witness": "model_supplied"},
                attachment=attachment,
            )
            self.assertTrue(captured.get("ok"), captured)
            sidecar = root / f".saipen/intake/attachments/{digest}"
            self.assertTrue(sidecar.is_file())
            self.assertEqual(sidecar.read_bytes(), raw)
            # A crashed or foreign writer must not turn the content-addressed
            # claim into a lie: a rerun verifies the bytes on disk, not the
            # path, and repairs from the still-present delivered file.
            sidecar.write_bytes(b"corrupted bytes          ")
            intake._preserve_attachment_bytes(root, attachment)
            self.assertEqual(sidecar.read_bytes(), raw)
            # Once the delivered file is gone a corrupt sidecar cannot be
            # fabricated back; preservation stays honest, never invented.
            delivered.unlink()
            sidecar.write_bytes(b"corrupted bytes          ")
            intake._preserve_attachment_bytes(root, attachment)
            self.assertEqual(sidecar.read_bytes(), b"corrupted bytes          ")

class ContinuationCliTests(unittest.TestCase):
    """The published status answer, not just the pure decision."""

    def test_status_projects_the_wait_for_a_live_gate(self):
        import subprocess

        from test_guard_hostile_matrix import active_project

        root = active_project()
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        marker = root / inflight.MARKER_REL
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "kind": "core-unit",
                        "ticket": "T-9",
                        "command": "core_unit evidence",
                        "pid": child.pid,
                        "pid_created": inflight._process_created(child.pid),
                        "started": time.time(),
                        "started_utc": "2026-12-08T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            completed = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "tools" / "saipen.py"),
                    "status",
                    "--json",
                    "--project-root",
                    str(root),
                ],
                capture_output=True,
                text=True,
                timeout=120,
            )
            payload = json.loads(completed.stdout)
        finally:
            child.kill()
            child.wait(timeout=10)
            with __import__("contextlib").suppress(OSError):
                marker.unlink()
        projected = payload.get("continuation")
        self.assertIsInstance(projected, dict, payload)
        self.assertEqual(projected["disposition"], continuation.AWAITING_VERIFICATION)
        self.assertFalse(projected["runnable"])
        self.assertEqual(projected["awaited_operation"]["pid"], child.pid)
        self.assertTrue(projected["independent_work"]["available"])
        self.assertEqual(payload.get("inflight", {}).get("refusal_code"), "TREE_UNDER_TEST")


class EvidenceBindingTests(unittest.TestCase):
    def test_runtime_goal_continuation_carrier_cannot_spend_operator_authority(self):
        from saipen_engine import operator_task

        runtime = (
            "<system-reminder>\nContinue working toward the active session goal.\n"
            "The objective below is user-provided data.\n</system-reminder>\n/goal cc all\n"
        )
        self.assertTrue(operator_task.is_runtime_generated_goal_continuation(runtime))
        verdict = operator_task.witness(runtime, env={})
        self.assertEqual(verdict["witness"], "runtime_generated")
        authority = operator_task.authority_for_provenance(verdict)
        self.assertFalse(authority["user_explicit"])
        human = (
            "Please continue working toward the active session goal ticket, "
            "then fix the board."
        )
        self.assertFalse(operator_task.is_runtime_generated_goal_continuation(human))

    def test_h_a_correct_refusal_is_not_a_completed_mutation(self):
        verdict = evidence_fitness.validate_evidence_fitness(
            requirement_id="SRC-488:R005",
            required_evidence_class=evidence_fitness.UNIT,
            actual_evidence_class=evidence_fitness.UNIT,
            external_dependency=(
                "AUDAPACK operator resolve-gate decision: the canonical CLI correctly "
                "refused ILLEGAL_TICKET_LIFECYCLE and REBLOCK_AUTHORITY_REQUIRED"
            ),
        )
        self.assertFalse(verdict["fit"])
        self.assertEqual(verdict["verdict"], "UNFIT_EXTERNAL_BLOCKED")

    def test_i_unrelated_unit_pass_cannot_satisfy_a_live_outcome(self):
        verdict = evidence_fitness.validate_evidence_fitness(
            requirement_id="SRC-489:R001",
            required_evidence_class=evidence_fitness.LIVE_END_TO_END,
            actual_evidence_class=evidence_fitness.UNIT,
        )
        self.assertFalse(verdict["fit"])
        self.assertEqual(verdict["verdict"], "UNFIT_CLASS_MISMATCH")
        good = evidence_fitness.validate_evidence_fitness(
            requirement_id="SRC-489:R001",
            required_evidence_class=evidence_fitness.LIVE_END_TO_END,
            actual_evidence_class=evidence_fitness.LIVE_END_TO_END,
        )
        self.assertTrue(good["fit"])


if __name__ == "__main__":
    unittest.main()
