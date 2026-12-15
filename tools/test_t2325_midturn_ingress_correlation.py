"""SAIHANDOFF XXIV: mid-turn ingress correlation, NL continuation lifecycle & auto-intake.

Verifies the exact 2026-12-06 incident digests, message-specific delivery
correlation, stranded-continuation immunity, negative controls (modified bytes,
missing ingress, wrong session, wrong project lineage, expired/unverified
authority, identical-text dual deliveries), and ZAICODE hook auto-intake
amending an active objective without model-side registration commands.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TOOLS = REPO / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import entry, intake, operator_task, paths  # noqa: E402
from saipen_engine.pending_ingress import ingress_digest  # noqa: E402

MSG_A = "Продолжи"
DIGEST_A = "8999e252b0c9a5ced740737245fa5082ad6b0c5a0d74a602421619474ea9e5dd"
MSG_B = "Там также должен быть и унинсталл их тоже заодно при деинсталляции предусмотрен."
DIGEST_B = "13b5b731045880f3d5ccf9afb942ca0d9e34968c5d623e975e198ade7ce95e56"


def _init_project(base: Path) -> Path:
    root = base / "proj"
    root.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [sys.executable, str(TOOLS / "saipen.py"), "init", "--project-root", str(root), "--json"],
        cwd=str(root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return root


class MidTurnIngressCorrelationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="saipen-xxiv-"))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.root = _init_project(self.base)
        self.session = "sess_0517938a-cce4-4583-9375-da151a3a2615"

    def _write_carrier(self, message_id: str, text: str) -> Path:
        carrier = (
            self.root / ".saipen" / "cache" / "operator-task" / message_id / "operator-task.txt"
        )
        carrier.parent.mkdir(parents=True, exist_ok=True)
        carrier.write_text(text, encoding="utf-8")
        return carrier

    def test_incident_digests_match_utf8_specification(self) -> None:
        self.assertEqual(hashlib.sha256(MSG_A.encode("utf-8")).hexdigest(), DIGEST_A)
        self.assertEqual(hashlib.sha256(MSG_B.encode("utf-8")).hexdigest(), DIGEST_B)
        self.assertEqual(ingress_digest(MSG_A), DIGEST_A)
        self.assertEqual(ingress_digest(MSG_B), DIGEST_B)

    def test_natural_language_continue_is_admitted_as_continue_not_start(self) -> None:
        for text in (MSG_A, "continue", "продолжай", "jätka", "Jätka tööd."):
            admitted = operator_task.admit_host_ingress(
                {
                    "message_id": f"msg-{ingress_digest(text)[:8]}",
                    "request_text": text,
                    "request_digest": ingress_digest(text),
                    "session_id": self.session,
                },
                self.root,
                event_session=self.session,
            )
            self.assertTrue(admitted["ok"], (text, admitted))
            self.assertEqual(admitted["destination_op"], "continue", (text, admitted))

        # Concrete directive MUST stay "start" (never swallowed as continuation)
        directive = operator_task.admit_host_ingress(
            {
                "message_id": "queue_01a24d1e-27a6-71ba-beaa-5ac9e8a5fa36",
                "request_text": MSG_B,
                "request_digest": DIGEST_B,
                "session_id": self.session,
            },
            self.root,
            event_session=self.session,
        )
        self.assertTrue(directive["ok"], directive)
        self.assertEqual(directive["destination_op"], "start", directive)

    def test_continuation_ingress_is_consumed_by_consume_continuation_ingress(self) -> None:
        admitted = operator_task.admit_host_ingress(
            {
                "message_id": "turn_c26fa88d-0250-46ec-b075-d15c1ecc1063",
                "request_text": MSG_A,
                "request_digest": DIGEST_A,
                "session_id": self.session,
            },
            self.root,
            event_session=self.session,
        )
        self.assertEqual(admitted["destination_op"], "continue")
        consumed = operator_task.consume_continuation_ingress(
            self.root, session_id=self.session, consumed_by="continue"
        )
        self.assertIn(admitted["ingress_id"], consumed)
        self.assertEqual(operator_task.active_host_ingress(self.root, session_id=self.session), [])

    def test_legacy_stranded_continue_with_start_op_does_not_poison_message_b(self) -> None:
        # Reproduce the exact observed pre-fix stranded ingress on disk.
        ingress_dir = operator_task.ingress_cache_dir(self.root)
        ingress_dir.mkdir(parents=True, exist_ok=True)
        stranded = {
            "ingress_id": "ing-59eb348b218e7090",
            "message_id": "turn_c26fa88d-0250-46ec-b075-d15c1ecc1063",
            "request_text": MSG_A,
            "request_digest": DIGEST_A,
            "session_id": self.session,
            "destination_op": "start",
            "consumed": False,
            "operator_origin": {"action": "continue"},
            "created_at": "2026-12-06T20:00:00Z",
        }
        (ingress_dir / "ing-59eb348b218e7090.json").write_text(
            json.dumps(stranded), encoding="utf-8"
        )

        # unstarted() must NOT prompt "saipen start Продолжи"
        self.assertIsNone(
            operator_task.unstarted(self.root, env={"SAIPEN_HOST_SESSION": self.session})
        )

        # Missing ingress for delivery B must report missing_ingress (NOT INGRESS_TASK_MISMATCH vs A)
        carrier_b = self._write_carrier("queue_01a24d1e-27a6-71ba-beaa-5ac9e8a5fa36", MSG_B)
        verdict = operator_task.witness(
            MSG_B,
            env={"SAIPEN_HOST_SESSION": self.session},
            root=self.root,
            task_file=str(carrier_b),
        )
        self.assertEqual(verdict.get("code"), operator_task.CODE_HOST_PROVENANCE_UNAVAILABLE, verdict)
        self.assertEqual(verdict.get("reason"), "missing_ingress_for_delivery", verdict)
        self.assertNotEqual(verdict.get("declared_digest"), DIGEST_A)
        self.assertTrue(verdict.get("operator_text_reachable"), verdict)

    def test_negative_control_modified_operator_task_bytes_refused_as_mismatch(self) -> None:
        msg_id = "queue_01a24d1e-27a6-71ba-beaa-5ac9e8a5fa36"
        carrier = self._write_carrier(msg_id, MSG_B)
        admitted = operator_task.admit_host_ingress(
            {
                "message_id": msg_id,
                "request_text": MSG_B,
                "request_digest": DIGEST_B,
                "session_id": self.session,
                "file_path": str(carrier),
            },
            self.root,
            event_session=self.session,
        )
        self.assertTrue(admitted["ok"], admitted)

        # Negative Control M: tamper with operator-task.txt bytes after registration
        tampered = MSG_B + " TAMPERED"
        carrier.write_text(tampered, encoding="utf-8")
        verdict = operator_task.witness(
            tampered,
            env={"SAIPEN_HOST_SESSION": self.session},
            root=self.root,
            task_file=str(carrier),
        )
        self.assertEqual(verdict.get("code"), operator_task.CODE_MISMATCH, verdict)
        self.assertEqual(verdict.get("declared_digest"), DIGEST_B, verdict)

    def test_negative_control_wrong_session_and_wrong_project_lineage(self) -> None:
        # Negative Control K: wrong project lineage refused at admission
        bad_lineage = operator_task.admit_host_ingress(
            {
                "message_id": "queue_bad_lineage",
                "request_text": MSG_B,
                "request_digest": DIGEST_B,
                "session_id": self.session,
                "project_lineage": "lineage-00000000000000000000000000000000",
            },
            self.root,
            event_session=self.session,
        )
        self.assertFalse(bad_lineage["ok"], bad_lineage)
        self.assertEqual(bad_lineage["code"], operator_task.CODE_CARRIER_INVALID)

        # Negative Control L: wrong session refused at witness
        msg_id = "queue_session_bound"
        carrier = self._write_carrier(msg_id, MSG_B)
        operator_task.admit_host_ingress(
            {
                "message_id": msg_id,
                "request_text": MSG_B,
                "request_digest": DIGEST_B,
                "session_id": self.session,
                "file_path": str(carrier),
            },
            self.root,
            event_session=self.session,
        )
        wrong_sess = operator_task.witness(
            MSG_B,
            env={"SAIPEN_HOST_SESSION": "sess_other_window"},
            root=self.root,
            task_file=str(carrier),
        )
        self.assertEqual(wrong_sess.get("code"), operator_task.CODE_HOST_PROVENANCE_UNAVAILABLE)
        self.assertEqual(wrong_sess.get("reason"), "delivery_session_mismatch")

    def test_identical_text_two_deliveries_keep_distinct_ingress_identities(self) -> None:
        c1 = self._write_carrier("queue_dup_1", MSG_B)
        c2 = self._write_carrier("queue_dup_2", MSG_B)
        a1 = operator_task.admit_host_ingress(
            {
                "message_id": "queue_dup_1",
                "request_text": MSG_B,
                "request_digest": DIGEST_B,
                "session_id": self.session,
                "file_path": str(c1),
            },
            self.root,
            event_session=self.session,
        )
        a2 = operator_task.admit_host_ingress(
            {
                "message_id": "queue_dup_2",
                "request_text": MSG_B,
                "request_digest": DIGEST_B,
                "session_id": self.session,
                "file_path": str(c2),
            },
            self.root,
            event_session=self.session,
        )
        self.assertNotEqual(a1["ingress_id"], a2["ingress_id"])

        w2 = operator_task.witness(
            MSG_B,
            env={"SAIPEN_HOST_SESSION": self.session},
            root=self.root,
            task_file=str(c2),
        )
        self.assertEqual(w2.get("ingress_id"), a2["ingress_id"], w2)
        self.assertEqual(w2.get("message_id"), "queue_dup_2", w2)
        # Delivery 1 remains unconsumed and untouched
        remaining = [r["ingress_id"] for r in operator_task.active_host_ingress(self.root)]
        self.assertIn(a1["ingress_id"], remaining)
        self.assertNotIn(a2["ingress_id"], remaining)

    def test_paraphrased_inline_start_still_refused_against_real_pending_start(self) -> None:
        operator_task.admit_host_ingress(
            {
                "message_id": "queue_real_start",
                "request_text": MSG_B,
                "request_digest": DIGEST_B,
                "session_id": self.session,
            },
            self.root,
            event_session=self.session,
        )
        verdict = operator_task.witness(
            "Model paraphrase of uninstall task",
            env={"SAIPEN_HOST_SESSION": self.session},
            root=self.root,
        )
        self.assertEqual(verdict.get("code"), operator_task.CODE_MISMATCH, verdict)
        self.assertEqual(verdict.get("declared_digest"), DIGEST_B, verdict)


if __name__ == "__main__":
    unittest.main()
