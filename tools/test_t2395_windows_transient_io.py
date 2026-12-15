"""T-2395 regression oracle: Windows transient reader holds on persistent_goal and publication_lease.

Reproduces both E-27150 failures:
1. persistent_goal.save_goal() used bare tmp.replace(path), failing with
   [WinError 5] Access is denied when a concurrent reader held the goal JSON.
2. publication_lease._release() and admission_lock release suppressed OSError
   on a single path.unlink() without retry, leaving a live verification lease
   or admission lock on disk whenever schedule-run.ps1's Get-Content held a
   brief non-delete-sharing handle -- causing drain timeout and forced
   publication in test_t2243_publication_interlock.
3. publication_lease._write_lease() and _write_attempt() used bare os.replace
   without transient WinError 5/32 retry.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import persistent_goal, publication_lease  # noqa: E402

REAL_REPLACE = os.replace
REAL_UNLINK = Path.unlink


def _locked(winerror: int = 5) -> PermissionError:
    exc = PermissionError(13, "Access is denied")
    exc.winerror = winerror
    return exc


class PersistentGoalTransientReplaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="saipen-t2395-goal-"))
        self.addCleanup(shutil.rmtree, self.root, True)

    def _make_goal(self, title: str) -> persistent_goal.PersistentGoal:
        return persistent_goal.PersistentGoal(
            goal_id="self-maintenance-core",
            project_id="proj-t2395",
            title=title,
            objective="regression fixture",
        )

    @unittest.skipUnless(os.name == "nt", "Windows sharing holds require nt")
    def test_save_goal_waits_out_real_reader_handle(self) -> None:
        path = persistent_goal.save_goal(self.root, self._make_goal("before"))
        reader = open(path, "rb")  # noqa: SIM115 -- held open on purpose
        self.addCleanup(reader.close)
        naps: list[float] = []

        def nap(seconds: float) -> None:
            naps.append(seconds)
            if len(naps) == 2:
                reader.close()

        with mock.patch("time.sleep", nap):
            persistent_goal.save_goal(self.root, self._make_goal("after"))

        loaded = persistent_goal.get_goal(self.root, "self-maintenance-core")
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.title, "after")
        self.assertGreaterEqual(len(naps), 2)
        leftovers = [p.name for p in path.parent.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])


class PublicationLeaseTransientIoTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="saipen-t2395-lease-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.lease_dir = self.root / "leases"
        self.lease_dir.mkdir(parents=True, exist_ok=True)
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                publication_lease.LEASE_DIR_ENV: str(self.lease_dir),
                "SAIPEN_MACHINE_ROOT": str(self.root / "no-machine-runtime"),
            },
            clear=False,
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    @unittest.skipUnless(os.name == "nt", "Windows sharing holds require nt")
    def test_release_waits_out_real_reader_and_removes_lease(self) -> None:
        lease_path = publication_lease._write_lease(
            publication_lease.KIND_VERIFICATION,
            {"project": str(self.root), "ticket": "T-2395"},
        )
        self.assertTrue(lease_path.is_file())
        reader = open(lease_path, "rb")  # noqa: SIM115 -- simulates Get-Content
        self.addCleanup(reader.close)
        naps: list[float] = []

        def nap(seconds: float) -> None:
            naps.append(seconds)
            if len(naps) == 2:
                reader.close()

        with mock.patch("time.sleep", nap):
            publication_lease._release(lease_path)

        self.assertFalse(
            lease_path.exists(),
            "lease file survived _release under a transient Windows reader hold",
        )
        self.assertGreaterEqual(len(naps), 2)

    def test_release_retries_winerror_32_on_unlink(self) -> None:
        lease_path = publication_lease._write_lease(
            publication_lease.KIND_VERIFICATION,
            {"project": str(self.root), "ticket": "T-2395"},
        )
        attempts = 0

        def flaky_unlink(path_self: Path, *args, **kwargs):
            nonlocal attempts
            if path_self == lease_path:
                attempts += 1
                if attempts <= 2:
                    raise _locked(32)
            return REAL_UNLINK(path_self, *args, **kwargs)

        with (
            mock.patch.object(publication_lease.os, "name", "nt"),
            mock.patch("saipen_engine.paths.os.name", "nt"),
            mock.patch("time.sleep", lambda _s: None),
            mock.patch.object(Path, "unlink", flaky_unlink),
        ):
            publication_lease._release(lease_path)

        self.assertEqual(attempts, 3)
        self.assertFalse(lease_path.exists())

    def test_write_attempt_retries_transient_replace(self) -> None:
        calls = 0

        def flaky_replace(src, dst):
            nonlocal calls
            calls += 1
            if calls <= 2:
                raise _locked(5)
            return REAL_REPLACE(src, dst)

        with (
            mock.patch.object(publication_lease.os, "name", "nt"),
            mock.patch("saipen_engine.paths.os.name", "nt"),
            mock.patch("time.sleep", lambda _s: None),
            mock.patch.object(publication_lease.os, "replace", flaky_replace),
        ):
            rec = publication_lease._write_attempt("deadbeef", "run-1")

        self.assertEqual(calls, 3)
        self.assertEqual(rec["head"], "deadbeef")
        self.assertTrue((self.lease_dir / publication_lease.ATTEMPT_REL).is_file())

    def test_write_lease_retries_transient_replace(self) -> None:
        calls = 0

        def flaky_replace(src, dst):
            nonlocal calls
            calls += 1
            if calls <= 2:
                raise _locked(32)
            return REAL_REPLACE(src, dst)

        with (
            mock.patch.object(publication_lease.os, "name", "nt"),
            mock.patch("saipen_engine.paths.os.name", "nt"),
            mock.patch("time.sleep", lambda _s: None),
            mock.patch.object(publication_lease.os, "replace", flaky_replace),
        ):
            lease_path = publication_lease._write_lease(
                publication_lease.KIND_VERIFICATION,
                {"project": str(self.root), "ticket": "T-2395"},
            )

        self.assertEqual(calls, 3)
        self.assertTrue(lease_path.is_file())

    @unittest.skipUnless(os.name == "nt", "Windows sharing holds require nt")
    def test_admission_lock_exit_waits_out_real_reader(self) -> None:
        lock_path = self.lease_dir / publication_lease.ADMISSION_LOCK_NAME
        naps: list[float] = []

        def nap(seconds: float) -> None:
            naps.append(seconds)
            if len(naps) == 2 and reader is not None:
                reader.close()

        reader = None
        with publication_lease.admission_lock(timeout_s=2.0) as acquired:
            self.assertTrue(acquired)
            self.assertTrue(lock_path.is_file())
            reader = open(lock_path, "rb")  # noqa: SIM115 -- held across __exit__
            self.addCleanup(reader.close)
            # Hold reader during the context exit's finally block:
            patcher = mock.patch("time.sleep", nap)
            patcher.start()
            self.addCleanup(patcher.stop)

        self.assertFalse(
            lock_path.exists(),
            "admission.lock survived context exit under a transient Windows reader hold",
        )
        self.assertGreaterEqual(len(naps), 2)


if __name__ == "__main__":
    unittest.main()
