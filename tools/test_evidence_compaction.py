"""Lossless reference compaction controls for repeated evidence payloads."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import evidence_compaction as C  # noqa: E402


class CompactionTests(unittest.TestCase):
    def document(self):
        bookkeeping = {"changed": [f"file-{i}.txt" for i in range(100)], "persisted": False}
        return {
            "ok": True,
            "code": "IMPROVE_STATUS",
            "cycles": [
                {"cycle": f"cycle-{i}", "cycle_status": "archived", "seats": [], "bookkeeping": bookkeeping}
                for i in range(4)
            ],
        }

    def test_round_trip_preserves_every_semantic_value(self):
        document = self.document()
        projected, shared = C.compact(document)
        envelope = {
            "schema": C.SCHEMA, "document": projected, "shared": shared,
            "semantic_sha256": C.digest(document),
        }
        self.assertEqual(C.reconstruct(envelope), document)
        self.assertEqual(C.digest(C.reconstruct(envelope)), C.digest(document))
        self.assertGreater(len(json.dumps(document)), len(json.dumps(envelope)) * 2)

    def test_missing_or_changed_shared_payload_refuses(self):
        document = self.document()
        projected, shared = C.compact(document)
        envelope = {"schema": C.SCHEMA, "document": projected, "shared": shared}
        envelope["shared"]["bookkeeping"]["persisted"] = True
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            C.reconstruct(envelope)

    def test_mixed_payloads_remain_inline(self):
        document = self.document()
        document["cycles"][-1]["bookkeeping"] = {"changed": ["different"]}
        projected, shared = C.compact(document)
        envelope = {
            "schema": C.SCHEMA, "document": projected, "shared": shared,
            "semantic_sha256": C.digest(document),
        }
        self.assertEqual(C.reconstruct(envelope), document)
        self.assertEqual(projected["cycles"][-1]["bookkeeping"], {"changed": ["different"]})

    def test_changed_document_is_rejected_by_semantic_identity(self):
        document = self.document()
        projected, shared = C.compact(document)
        envelope = {
            "schema": C.SCHEMA,
            "document": projected,
            "shared": shared,
            "semantic_sha256": C.digest(document),
        }
        envelope["document"]["cycles"][0]["cycle_status"] = "tampered"
        with self.assertRaisesRegex(ValueError, "semantic"):
            C.reconstruct(envelope)

    def test_missing_semantic_identity_fails_closed(self):
        document = self.document()
        projected, shared = C.compact(document)
        envelope = {"schema": C.SCHEMA, "document": projected, "shared": shared}
        envelope["document"]["cycles"][0]["cycle_status"] = "tampered"
        with self.assertRaisesRegex(ValueError, "semantic identity"):
            C.reconstruct(envelope)

    def test_source_cannot_be_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.json"
            source.write_text(json.dumps(self.document()), encoding="utf-8")
            before = source.read_bytes()
            with self.assertRaisesRegex(ValueError, "destination must differ"):
                C.run(source, source, apply=True)
            self.assertEqual(source.read_bytes(), before)

    def test_non_repeated_document_is_not_compacted(self):
        document = {"ok": True, "cycles": [{"bookkeeping": {"changed": []}}]}
        with self.assertRaisesRegex(ValueError, "no repeated"):
            C.compact(document)

    def test_apply_writes_a_verified_derived_artifact(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.json"
            destination = Path(tmp) / "compact.json"
            source.write_text(json.dumps(self.document()), encoding="utf-8")
            result = C.run(source, destination, apply=True)
            self.assertTrue(result["reconstruction_verified"])
            self.assertTrue(destination.is_file())
            self.assertEqual(json.loads(source.read_text(encoding="utf-8")), self.document())


if __name__ == "__main__":
    unittest.main()
