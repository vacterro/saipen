"""Universal project placement, ownership and cleanup controls."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import project_hygiene as H  # noqa: E402


class HygieneTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="hygiene-test-")
        self.root = Path(self.tmp.name) / "project"
        self.root.mkdir()
        import subprocess
        subprocess.run(["git", "init", "-q", str(self.root)], check=True, capture_output=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_initialize_is_idempotent_and_creates_no_directories(self):
        first = H.initialize(self.root)
        self.assertTrue(first["ok"], first)
        self.assertEqual(first["created_directories"], [])
        agents = (self.root / "AGENTS.md").read_bytes()
        ignore = (self.root / ".gitignore").read_bytes()
        second = H.initialize(self.root)
        self.assertTrue(second["ok"], second)
        self.assertEqual((self.root / "AGENTS.md").read_bytes(), agents)
        self.assertEqual((self.root / ".gitignore").read_bytes(), ignore)
        self.assertFalse((self.root / "_work").exists())

    def test_live_agents_contract_has_one_managed_pair(self):
        path = TOOLS.parent / "AGENTS.md"
        data = path.read_bytes()
        self.assertEqual(data.count(H.MARKER_BEGIN.encode()), 1)
        self.assertEqual(data.count(H.MARKER_END.encode()), 1)
        self.assertIn(b"Project hygiene (managed by SAIPEN)", data)
        self.assertIn(b"_work/<class>/run-<id>/", data)

    def test_existing_agents_content_survives(self):
        path = self.root / "AGENTS.md"
        path.write_bytes(b"# User rules\r\nKeep this exactly.\r\n")
        H.initialize(self.root)
        data = path.read_bytes()
        self.assertTrue(data.startswith(b"# User rules\r\nKeep this exactly.\r\n"))
        self.assertIn(H.MARKER_BEGIN.encode(), data)

    def test_native_layout_is_registered_without_aliases(self):
        for name in ("src", "tests", "dist"):
            (self.root / name).mkdir()
        layout = H.discover_layout(self.root)
        self.assertEqual(layout["source_roots"], ["src"])
        self.assertEqual(layout["test_roots"], ["tests"])
        self.assertIn("dist", layout["output_roots"])
        self.assertFalse((self.root / "_input").exists())
        self.assertFalse((self.root / "_output").exists())

    def test_owned_run_settles_and_cleans_but_active_survives(self):
        active = H.new_run(self.root, "smoke", "test")
        settled = H.new_run(self.root, "tmp", "test")
        Path(settled["run"], "result.txt").write_text("disposable", encoding="utf-8")
        self.assertTrue(H.settle(settled["run"])["ok"])
        result = H.clean(self.root)
        self.assertTrue(result["ok"], result)
        self.assertFalse(Path(settled["run"]).exists())
        self.assertTrue(Path(active["run"]).is_dir())

    def test_failed_quarantine_unknown_and_pinned_survive(self):
        for cls, state in (("probes", "failed"), ("quarantine", "settled"), ("reports", "settled")):
            run = H.new_run(self.root, cls, "test")
            Path(run["run"], "only-copy.txt").write_text(cls, encoding="utf-8")
            H.settle(run["run"], state=state)
        pinned = H.new_run(self.root, "logs", "test")
        marker = Path(pinned["run"], H.RUN_MARKER)
        doc = json.loads(marker.read_text(encoding="utf-8"))
        doc["pinned"] = True
        marker.write_text(json.dumps(doc), encoding="utf-8")
        H.clean(self.root)
        for cls in ("probes", "quarantine", "reports", "logs"):
            parent = self.root / "_work" / cls
            self.assertTrue(any(parent.iterdir()), cls)

    def test_forged_marker_cannot_authorize_cleanup(self):
        run = Path(H.new_run(self.root, "tmp", "test")["run"])
        marker = run / H.RUN_MARKER
        doc = json.loads(marker.read_text(encoding="utf-8"))
        doc["project_root"] = str(self.root.parent)
        doc["state"] = "settled"
        marker.write_text(json.dumps(doc), encoding="utf-8")
        H.clean(self.root)
        self.assertTrue(run.is_dir())

    def test_well_formed_forged_marker_cannot_authorize_cleanup(self):
        forged = self.root / "_work/tmp/run-forged"
        forged.mkdir(parents=True)
        payload = forged / "only-copy.txt"
        payload.write_text("user data", encoding="utf-8")
        marker = {
            "schema_version": 1,
            "project_root": str(self.root.resolve()),
            "project_identity": H._identity(self.root.resolve()),
            "run_id": "forged",
            "class": "tmp",
            "producer": "test",
            "state": "settled",
            "created_at": "2020-01-01T00:00:00Z",
            "settled_at": "2020-01-01T00:00:00Z",
            "pinned": False,
        }
        (forged / H.RUN_MARKER).write_text(json.dumps(marker), encoding="utf-8")
        H.clean(self.root)
        self.assertEqual(payload.read_text(encoding="utf-8"), "user data")

    def test_external_and_ancestor_workspace_are_refused(self):
        for configured in (str(self.root.parent), str(self.root / ".." / "outside")):
            (self.root / ".saipen").mkdir(exist_ok=True)
            (self.root / ".saipen/policy.json").write_text(json.dumps({
                "project_hygiene": {"workspace_root": configured}
            }), encoding="utf-8")
            policy = H.load_policy(self.root)
            self.assertIsNotNone(policy["problem"])
            self.assertEqual(Path(H.workspace_root(self.root, policy)), self.root / "_work")

    def test_unknown_root_file_is_preserved(self):
        path = self.root / "debug.py"
        path.write_text("print('product code')\n", encoding="utf-8")
        findings = H.root_findings(self.root)
        self.assertEqual(findings[0]["action"], "preserve")
        H.clean(self.root)
        self.assertTrue(path.is_file())

    def test_link_inside_owned_run_blocks_cleanup(self):
        run = Path(H.new_run(self.root, "tmp", "test")["run"])
        outside = self.root.parent / "outside.txt"
        outside.write_text("user data", encoding="utf-8")
        try:
            os.symlink(outside, run / "linked.txt")
        except OSError:
            self.skipTest("symlink creation unavailable")
        H.settle(run)
        H.clean(self.root)
        self.assertTrue(run.is_dir())
        self.assertEqual(outside.read_text(encoding="utf-8"), "user data")

    def test_dry_run_writes_nothing(self):
        run = H.new_run(self.root, "tmp", "test")
        H.settle(run["run"])
        before = {str(p.relative_to(self.root)): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        result = H.clean(self.root, dry_run=True)
        self.assertTrue(result["dry_run"])
        after = {str(p.relative_to(self.root)): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        self.assertEqual(before, after)

    def test_global_dry_run_writes_nothing(self):
        import saipen as CLI
        from unittest import mock

        before = {str(p.relative_to(self.root)): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        with mock.patch.object(CLI, "_negotiate_capability", return_value="read-only"):
            rc = CLI._hygiene_command(self.root, ["init"], True, True)
        self.assertEqual(rc, 0)
        after = {str(p.relative_to(self.root)): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        self.assertEqual(before, after)
        self.assertFalse((self.root / "AGENTS.md").exists())

    def test_cleanup_refuses_a_read_only_session_before_mutation(self):
        import saipen as CLI
        from unittest import mock

        run = H.new_run(self.root, "tmp", "test")
        Path(run["run"], "only-copy.txt").write_text("keep", encoding="utf-8")
        H.settle(run["run"])
        with mock.patch.object(CLI, "_negotiate_capability", return_value="read-only"):
            rc = CLI._hygiene_command(self.root, ["clean", "--apply"], True, False)
        self.assertEqual(rc, 1)
        self.assertEqual(Path(run["run"], "only-copy.txt").read_text(encoding="utf-8"), "keep")

    def test_four_workers_keep_isolated_runs(self):
        runs = [H.new_run(self.root, "sandbox", f"worker-{i}") for i in range(4)]
        self.assertEqual(len({item["run_id"] for item in runs}), 4)
        for item in runs:
            Path(item["run"], "worker.txt").write_text(item["producer"], encoding="utf-8")
        H.clean(self.root)
        for item in runs:
            self.assertTrue(Path(item["run"], "worker.txt").is_file())


if __name__ == "__main__":
    unittest.main()
