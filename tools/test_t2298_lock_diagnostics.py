"""Lock diagnostics (SRC-476 WAVE A): who holds it, for how long, and why.

A writer that stalls needs ONE read-only answer: holder pid AND process start
time (a reused PID must not blame an innocent process), how long the lock has
been held, whether the holder is still alive, whether a bounded retry is safe,
and whether an unsettled journal is the other half of the stall. The probe
must never acquire the lock, never create it, and never delete it.
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from test_hermetic_env import hermetic_env, isolate_host_session  # noqa: E402
from test_t1363_zero_manual_entry import project  # noqa: E402

from saipen_engine.lock import LOCK_DIR, lock_status, project_writer_lock  # noqa: E402


def setUpModule() -> None:
    isolate_host_session()


def cli(root: Path, *argv: str) -> dict:
    import subprocess

    completed = subprocess.run(
        [sys.executable, str(TOOLS / "saipen.py"), "--project-root", str(root), *argv, "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=hermetic_env(),
        timeout=120,
    )
    return json.loads(completed.stdout)


class LockDiagnosticTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = project(self)
        self.lock_path = self.root / LOCK_DIR / "core.lock"

    def test_free_lock_projection_names_identity_and_retry_safety(self) -> None:
        payload = lock_status(self.root)
        self.assertFalse(payload["held"], payload)
        self.assertEqual(payload["state"], "free")
        self.assertEqual(payload["mode"], "write")
        self.assertTrue(payload["retry_safe"])
        self.assertEqual(payload["waiting"], [])
        self.assertEqual(payload["waiting_scope"], "in-process")
        self.assertEqual(payload["project_root"], str(self.root.resolve()))
        self.assertFalse(self.lock_path.exists(), "the probe never creates the lock file")

    def test_held_lock_projection_names_the_live_process(self) -> None:
        with project_writer_lock(self.root):
            payload = lock_status(self.root)
            self.assertTrue(payload["held"], payload)
            self.assertEqual(payload["holder"]["pid"], os.getpid())
            self.assertTrue(payload["holder"]["alive"], payload)
            self.assertTrue(payload["holder"]["process_started_at"], payload)
            self.assertGreaterEqual(payload["held_for_seconds"], 0.0)
            self.assertTrue(payload["retry_safe"])
            sidecar = self.lock_path.with_name(self.lock_path.name + ".holder")
            record = json.loads(sidecar.read_text(encoding="utf-8"))
            self.assertEqual(record["pid"], os.getpid())
            self.assertEqual(record["mode"], "write")
            self.assertEqual(record["project_root"], str(self.root.resolve()))
            self.assertTrue(record.get("process_started_at"), record)
        self.assertEqual(lock_status(self.root)["state"], "free")

    def test_lock_command_carries_recovery_truth_and_stays_read_only(self) -> None:
        payload = cli(self.root, "lock", "status")
        self.assertTrue(payload.get("ok"), payload)
        self.assertEqual(payload["state"], "free")
        recovery = payload.get("recovery") or {}
        self.assertEqual(recovery.get("settlement"), "clean", payload)
        self.assertEqual(recovery.get("pending_operations"), 0, payload)
        self.assertEqual(recovery.get("conflict_operations"), 0, payload)
        self.assertFalse(self.lock_path.exists(), "the diagnostic never creates the mutex")

    def test_human_output_names_holder_and_recovery(self) -> None:
        import subprocess

        completed = subprocess.run(
            [
                sys.executable,
                str(TOOLS / "saipen.py"),
                "--project-root",
                str(self.root),
                "lock",
                "status",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=hermetic_env(),
            timeout=120,
        )
        text = completed.stdout
        self.assertEqual(completed.returncode, 0, text + completed.stderr)
        self.assertIn("project:", text)
        self.assertIn("retry_safe: True", text)
        self.assertIn("recovery: clean", text)


if __name__ == "__main__":
    unittest.main()
