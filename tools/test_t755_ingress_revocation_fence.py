"""T-755 / MODE2-41 §3: the Host's revocation fence is authoritative.

The previous ZAICODE revocation helper rewrote ingress JSON best-effort: a
readdir/read/write failure collapsed into an empty result, so a cancelled or
superseded message looked revoked while its sealed receipt stayed usable.
T-755 splits the contract:

* the Host writes ``.saipen/cache/ingress-revocations/<sha256(message_id)>.json``
  BEFORE touching any receipt;
* SAIPEN reads that fence at admission and when listing active ingress.

A pending fence is already authoritative. An unreadable fence fails closed for
that message only. A genuinely consumed receipt is never rewritten by a late
cancellation; that race is covered by the ZAICODE test.
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))
from saipen_engine import operator_task  # noqa: E402
from saipen_engine.pending_ingress import ingress_digest  # noqa: E402


def _record(*, ingress_id: str, message_id: str, text: str, revision_id: str | None = None) -> dict:
    record = {
        "ingress_id": ingress_id,
        "message_id": message_id,
        "delivery_id": message_id,
        "request_text": text,
        "request_digest": ingress_digest(text),
        "session_id": "sess-t755",
        "destination_op": "start",
        "consumed": False,
        "consumed_by": None,
        "created_at": "2026-12-07T00:00:00Z",
        "witness": "operator_carrier",
        "operator_origin": {"schema": 1, "kind": "operator-origin"},
    }
    if revision_id is not None:
        record["revision_id"] = revision_id
    return record


class IngressRevocationFenceTests(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.TemporaryDirectory(prefix="saipen-t755-")
        self.addCleanup(self.base.cleanup)
        self.root = Path(self.base.name)
        self.ingress = operator_task.ingress_cache_dir(self.root)
        self.ingress.mkdir(parents=True)

    def _write_record(self, record: dict) -> Path:
        path = self.ingress / f"{record['ingress_id']}.json"
        path.write_text(json.dumps(record, indent=2), encoding="utf-8")
        return path

    def _write_fence(self, message_id: str, **overrides) -> Path:
        payload = {
            "schema": 1,
            "message_id": message_id,
            "reason": "cancelled",
            "keep_digest": None,
            "keep_revision_id": None,
            "state": "pending",
            "revoked_ingress_ids": [],
            "failures": [],
        }
        payload.update(overrides)
        path = operator_task.ingress_revocation_fence_path(self.root, message_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return path

    def _active_ids(self, **kwargs) -> list[str]:
        return [r["ingress_id"] for r in operator_task.active_host_ingress(self.root, **kwargs)]

    def test_fence_path_is_message_scoped(self):
        path = operator_task.ingress_revocation_fence_path(self.root, "m-1")
        self.assertEqual(
            path.name,
            f"{hashlib.sha256(b'm-1').hexdigest()}.json",
            "the path must be a hash, never a message id usable as a path segment",
        )
        self.assertNotEqual(
            path, operator_task.ingress_revocation_fence_path(self.root, "m-2")
        )

    def test_cancelled_fence_hides_every_revision_from_active_ingress(self):
        self._write_record(
            _record(ingress_id="ing-v1", message_id="m-cancel", text="task v1", revision_id="m-cancel:r1:x")
        )
        self._write_record(_record(ingress_id="ing-other", message_id="m-other", text="other"))
        self.assertIn("ing-v1", self._active_ids())

        self._write_fence("m-cancel", reason="cancelled", state="complete")
        active = self._active_ids()
        self.assertNotIn("ing-v1", active, "a cancelled message must never be active")
        self.assertIn("ing-other", active, "another message's receipt must stay active")

    def test_admission_refuses_a_late_publish_for_a_cancelled_message(self):
        self._write_record(_record(ingress_id="ing-old", message_id="m-race", text="original"))
        self._write_fence("m-race", reason="cancelled", state="pending")
        late = operator_task.admit_host_ingress(
            {
                "message_id": "m-race",
                "delivery_id": "m-race",
                "request_text": "late publish",
                "request_digest": ingress_digest("late publish"),
                "session_id": "sess-t755",
            },
            self.root,
        )
        self.assertFalse(late.get("ok"), late)
        self.assertEqual(late.get("code"), "INGRESS_REVOKED")

    def test_supersede_keeps_the_current_revision_and_refuses_the_old_one(self):
        current_text = "edited task"
        old_text = "original task"
        current_revision = "m-edit:r2:current"
        self._write_record(
            _record(
                ingress_id="ing-current",
                message_id="m-edit",
                text=current_text,
                revision_id=current_revision,
            )
        )
        self._write_record(
            _record(
                ingress_id="ing-old",
                message_id="m-edit",
                text=old_text,
                revision_id="m-edit:r1:old",
            )
        )
        self._write_fence(
            "m-edit",
            reason="superseded",
            state="complete",
            keep_digest=ingress_digest(current_text),
            keep_revision_id=current_revision,
        )
        self.assertEqual(self._active_ids(), ["ing-current"])
        allowed = operator_task.admit_host_ingress(
            {
                "message_id": "m-edit",
                "delivery_id": "m-edit",
                "request_text": current_text,
                "request_digest": ingress_digest(current_text),
                "session_id": "sess-t755",
                "revision_id": current_revision,
            },
            self.root,
        )
        self.assertTrue(allowed.get("ok"), allowed)
        refused = operator_task.admit_host_ingress(
            {
                "message_id": "m-edit",
                "delivery_id": "m-edit",
                "request_text": old_text,
                "request_digest": ingress_digest(old_text),
                "session_id": "sess-t755",
                "revision_id": "m-edit:r1:old",
            },
            self.root,
        )
        self.assertFalse(refused.get("ok"), refused)
        self.assertEqual(refused.get("code"), "INGRESS_REVOKED")

    def test_unreadable_fence_fails_closed_for_that_message_only(self):
        self._write_record(_record(ingress_id="ing-a", message_id="m-a", text="a"))
        self._write_record(_record(ingress_id="ing-b", message_id="m-b", text="b"))
        path = operator_task.ingress_revocation_fence_path(self.root, "m-a")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
        active = self._active_ids()
        self.assertNotIn("ing-a", active)
        self.assertIn("ing-b", active)
        refused = operator_task.admit_host_ingress(
            {
                "message_id": "m-a",
                "delivery_id": "m-a",
                "request_text": "a",
                "request_digest": ingress_digest("a"),
                "session_id": "sess-t755",
            },
            self.root,
        )
        self.assertFalse(refused.get("ok"), refused)
        self.assertIn("unreadable", str(refused.get("detail") or ""))

    def test_mismatched_fence_body_fails_closed(self):
        self._write_record(_record(ingress_id="ing-a", message_id="m-a", text="a"))
        path = operator_task.ingress_revocation_fence_path(self.root, "m-a")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "schema": 1,
                    "message_id": "m-other",
                    "reason": "cancelled",
                    "keep_digest": None,
                    "keep_revision_id": None,
                }
            ),
            encoding="utf-8",
        )
        self.assertNotIn("ing-a", self._active_ids())

    def test_consume_refuses_a_fenced_receipt(self):
        self._write_record(_record(ingress_id="ing-a", message_id="m-a", text="a"))
        self._write_fence("m-a", reason="cancelled", state="pending")
        self.assertFalse(
            operator_task.consume_host_ingress(self.root, "ing-a", "SRC-999"),
            "a cancelled receipt must not be consumed into authority",
        )

    def test_without_a_fence_the_previous_behavior_is_unchanged(self):
        self._write_record(_record(ingress_id="ing-a", message_id="m-a", text="a"))
        self.assertEqual(self._active_ids(), ["ing-a"])
        admitted = operator_task.admit_host_ingress(
            {
                "message_id": "m-a",
                "delivery_id": "m-a",
                "request_text": "a",
                "request_digest": ingress_digest("a"),
                "session_id": "sess-t755",
            },
            self.root,
        )
        self.assertTrue(admitted.get("ok"), admitted)


if __name__ == "__main__":
    unittest.main()
