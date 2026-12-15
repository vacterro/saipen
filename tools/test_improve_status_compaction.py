"""Improve status emits one shared bookkeeping payload, not one per cycle."""

from __future__ import annotations

import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import saipen as CLI  # noqa: E402


class ImproveStatusCompactionTests(unittest.TestCase):
    def test_repeated_bookkeeping_is_shared_with_verified_references(self):
        root = Path("unused")
        manifest = "cycle_status: archived\nseat_id: core\nreport_path: REPORT.md\nrole: core\n"
        report = "report_status: PASS\nrole: core\n"
        bookkeeping = {"changed": [f"file-{i}" for i in range(100)], "persisted": False}

        def read(path, *args, **kwargs):
            if path.name == "STATE.md":
                return state
            if path.name == "MANIFEST.md":
                return manifest
            if path.name == "REPORT.md":
                return report
            if path.name == "SWEEP.md":
                return ""
            if path.name == "REGISTRY.json":
                with open(path, "r", encoding="utf-8-sig") as handle:
                    return handle.read()
            raise FileNotFoundError(path)

        state = "---\nphase: BUILD\ntask: none\nnext_action: saipen improve status\nblocker: none\ntransition_from: SCOUT\nsaipen_version: 8\nschema_version: 3\nlast_event: 1\nstyle_contract: ded-069a4c52\nsaipen_home: unused\nagent: tester\nmode: full\nupdated: '2026-11-30T00:00:00Z'\nrequires:\n  - filesystem\nexecution_intent: normal\n---\n"
        with mock.patch.object(Path, "is_dir", return_value=True), \
                mock.patch.object(Path, "is_file", return_value=True), \
                mock.patch.object(Path, "read_text", read), \
                mock.patch("saipen_engine.codec.read_doc", side_effect=lambda path: read(path)), \
                mock.patch.object(Path, "iterdir", return_value=[Path("cycle-a"), Path("cycle-b")]), \
                mock.patch("improve.validate_manifest", return_value=[]), \
                mock.patch("improve.validate_report", return_value=[]), \
                mock.patch("improve.validate_sweep", return_value=[]), \
                mock.patch("improve._report_fresh", return_value=[]), \
                mock.patch("improve._seat_block", return_value=""), \
                mock.patch("improve._cycle_schema", return_value="legacy"), \
                mock.patch("improve.derive_status", return_value={}), \
                mock.patch("improve.protocol_git_status", return_value=bookkeeping):
            output = io.StringIO()
            with redirect_stdout(output):
                rc = CLI._improve(root, ["status"], True, False)
        self.assertEqual(rc, 0)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["bookkeeping"], bookkeeping, payload)
        self.assertEqual(len(payload["cycles"]), 2)
        for cycle in payload["cycles"]:
            self.assertEqual(cycle["bookkeeping"]["$ref"], "bookkeeping")
            self.assertEqual(cycle["bookkeeping"]["sha256"], payload["bookkeeping_sha256"])


if __name__ == "__main__":
    unittest.main()
