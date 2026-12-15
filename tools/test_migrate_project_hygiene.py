"""Explicit tracked-scratch migration preserves bytes and rerun identity."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from migrate_project_hygiene import migrate, sha256  # noqa: E402


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="hygiene-migrate-")
        self.root = Path(self.tmp.name) / "project"
        self.root.mkdir()
        subprocess.run(["git", "init", "-q", str(self.root)], check=True, capture_output=True)
        self.source = self.root / "_TEMP_/probe.py"
        self.source.parent.mkdir()
        self.source.write_text("print('probe')\n", encoding="utf-8")
        subprocess.run(["git", "add", "_TEMP_/probe.py"], cwd=self.root, check=True)
        self.destination = self.root / "_work/quarantine/legacy"

    def tearDown(self):
        self.tmp.cleanup()

    def test_dry_run_preserves_source_and_index(self):
        before = sha256(self.source)
        result = migrate(self.root, ["_TEMP_/probe.py"], self.destination, apply=False)
        self.assertTrue(result["dry_run"])
        self.assertEqual(sha256(self.source), before)
        self.assertFalse(self.destination.exists())
        tracked = subprocess.run(
            ["git", "ls-files"], cwd=self.root, capture_output=True, text=True, check=True
        ).stdout
        self.assertIn("_TEMP_/probe.py", tracked)

    def test_apply_moves_verified_bytes_and_writes_receipt(self):
        before = sha256(self.source)
        result = migrate(self.root, ["_TEMP_/probe.py"], self.destination, apply=True)
        self.assertEqual(result["actions"][0]["action"], "moved")
        self.assertFalse(self.source.exists())
        moved = self.destination / "_TEMP_/probe.py"
        self.assertEqual(sha256(moved), before)
        self.assertTrue((self.destination / "MIGRATION.json").is_file())

    def test_rerun_is_idempotent_after_source_removal(self):
        migrate(self.root, ["_TEMP_/probe.py"], self.destination, apply=True)
        result = migrate(self.root, ["_TEMP_/probe.py"], self.destination, apply=True)
        self.assertEqual(result["actions"][0]["action"], "already-migrated")
        self.assertTrue((self.destination / "_TEMP_/probe.py").is_file())

    def test_rerun_verifies_destination_digest_before_noop(self):
        migrate(self.root, ["_TEMP_/probe.py"], self.destination, apply=True)
        moved = self.destination / "_TEMP_/probe.py"
        moved.write_text("tampered", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "destination digest mismatch"):
            migrate(self.root, ["_TEMP_/probe.py"], self.destination, apply=True)

    def test_external_destination_is_refused(self):
        with self.assertRaisesRegex(ValueError, "strict project descendant"):
            migrate(self.root, ["_TEMP_/probe.py"], self.root.parent / "outside", apply=True)
        self.assertTrue(self.source.is_file())


if __name__ == "__main__":
    unittest.main()
