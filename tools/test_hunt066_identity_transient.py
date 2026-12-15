"""HUNT-066 F1: a transient source-identity failure is not an operator stop.

`conformance._source_identity` swallowed every exception into `None`, and the
empty identity became `STALE_FAIL / source-identity-unavailable` with
`retry_blocked` and the note "re-running the canonical validator cannot change
this condition". Under host memory exhaustion the identical validate passed
minutes later, so the note was false and `continue` stopped on it.

Pinned both ways:
* a resource/race failure is retried in place and, if it persists, typed
  `source-identity-transient`: recoverable, not retry-blocked, still no binding;
* a defective input (declared nested repository gone, git missing) keeps the
  retry-proof verdict and now names its cause.
"""

from __future__ import annotations

import errno
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import freshness  # noqa: E402
from freshness import FreshnessError  # noqa: E402
from saipen_engine import conformance as C  # noqa: E402
from test_t1412_conformance_truth import T1412Base, write_receipt  # noqa: E402


def _chained(outer: str, cause: BaseException) -> FreshnessError:
    try:
        raise FreshnessError(outer) from cause
    except FreshnessError as exc:
        return exc


class Classification(unittest.TestCase):
    def test_resource_and_race_failures_are_transient(self) -> None:
        oom = OSError(errno.ENOMEM, "no memory")
        paging = OSError(None, "paging file too small")
        paging.winerror = 1455
        for exc in (
            MemoryError(),
            _chained("Git discovery failed: x", oom),
            _chained("Git discovery failed: x", paging),
            FreshnessError("git rev-parse HEAD failed with exit 3221225794"),
            FreshnessError("git diff failed with exit 128: fatal: Out of memory, malloc failed"),
            # Measured live (2026-12-12): the git launcher could not start git.
            FreshnessError("git rev-parse --verify HEAD failed with exit 1: error launching "
                           "git: The paging file is too small for this operation to complete."),
            FreshnessError("source content changed while fingerprint inputs were being read"),
        ):
            with self.subTest(exc=repr(exc)):
                self.assertTrue(C.identity_failure_transient(exc))

    def test_defective_inputs_stay_permanent(self) -> None:
        for exc in (
            FreshnessError("declared nested repository is missing: 'vendor/gone'"),
            FreshnessError("project root is not a directory: X"),
            _chained("Git repository discovery failed: x", FileNotFoundError(2, "git")),
            FreshnessError("Git metadata exists but work-tree discovery failed: not a git repo"),
        ):
            with self.subTest(exc=repr(exc)):
                self.assertFalse(C.identity_failure_transient(exc))


class Retry(unittest.TestCase):
    def setUp(self) -> None:
        C._IDENTITY_FAILURES.clear()
        sleep = mock.patch("time.sleep")
        sleep.start()
        self.addCleanup(sleep.stop)
        self.addCleanup(C._IDENTITY_FAILURES.clear)

    def test_a_transient_failure_heals_inside_the_call(self) -> None:
        good = object()
        calls = mock.Mock(side_effect=[MemoryError(), good])
        with mock.patch.object(freshness, "compute_source_identity", calls):
            self.assertIs(C._source_identity(Path(".")), good)
        self.assertEqual(calls.call_count, 2)
        self.assertEqual(C._IDENTITY_FAILURES, {})

    def test_a_permanent_failure_is_not_retried(self) -> None:
        calls = mock.Mock(side_effect=FreshnessError("declared nested repository is missing: 'v'"))
        with mock.patch.object(freshness, "compute_source_identity", calls):
            self.assertIsNone(C._source_identity(Path(".")))
        self.assertEqual(calls.call_count, 1)
        (transient, message), = C._IDENTITY_FAILURES.values()
        self.assertFalse(transient)
        self.assertIn("declared nested repository is missing", message)

    def test_retries_are_bounded(self) -> None:
        calls = mock.Mock(side_effect=MemoryError())
        with mock.patch.object(freshness, "compute_source_identity", calls):
            self.assertIsNone(C._source_identity(Path(".")))
        self.assertEqual(calls.call_count, C._IDENTITY_ATTEMPTS)


class Verdict(unittest.TestCase):
    def setUp(self) -> None:
        self._fixture = T1412Base(methodName="runTest")
        self._fixture.setUp()
        self.addCleanup(self._fixture.doCleanups)
        C._IDENTITY_FAILURES.clear()
        self.addCleanup(C._IDENTITY_FAILURES.clear)
        sleep = mock.patch("time.sleep")
        sleep.start()
        self.addCleanup(sleep.stop)
        self.root = self._fixture.make_project("f1")
        self._fixture.assert_fast_gate_clean(self.root)
        write_receipt(self.root, "PASS")

    def _status(self, error: BaseException) -> dict:
        with mock.patch.object(freshness, "compute_source_identity", side_effect=error):
            return C.conformance_status(self.root, gate="core")

    def test_transient_failure_is_recoverable_and_never_binds(self) -> None:
        status = self._status(MemoryError())
        self.assertEqual(status["status"], C.STATUS_STALE_FAIL)
        self.assertEqual(status["stale_reason"], C.STALE_REASON_SOURCE_IDENTITY_TRANSIENT)
        self.assertFalse(status.get("retry_blocked"))
        self.assertTrue(C.stale_recoverable(status))
        self.assertIn("MemoryError", status["reason"])

    def test_transient_decision_routes_the_validator_not_the_operator(self) -> None:
        with mock.patch.object(freshness, "compute_source_identity", side_effect=MemoryError()):
            decision = C.conformance_decision(self.root, gate="core")
        self.assertFalse(decision["healthy"])
        self.assertFalse(decision["retry_blocked"])
        self.assertEqual(decision["repair_status"], "REFRESH_REQUIRED")
        self.assertEqual(decision["remediation_command"], C.CONFORMANCE_REMEDIATION_COMMAND)

    def test_defective_input_keeps_the_retry_proof_verdict_and_names_it(self) -> None:
        status = self._status(FreshnessError("declared nested repository is missing: 'vendor/gone'"))
        self.assertEqual(status["stale_reason"], C.STALE_REASON_SOURCE_IDENTITY_UNAVAILABLE)
        self.assertTrue(status["retry_blocked"])
        self.assertFalse(C.stale_recoverable(status))
        self.assertIn("vendor/gone", status["reason"])

    def test_recovery_returns_the_current_pass(self) -> None:
        self._status(MemoryError())
        status = C.conformance_status(self.root, gate="core")
        self.assertEqual(status["status"], C.STATUS_CURRENT_PASS, status)

    def test_concurrent_callers_do_not_clobber_failure_classification(self) -> None:
        """Concurrent threads measuring the same root keep their own transient vs
        permanent classification even when another thread succeeds mid-flight."""
        import threading

        entered_fail = threading.Event()
        succeeded_other = threading.Event()
        real_latest = C.latest_receipt
        orig_compute = freshness.compute_source_identity
        results: dict[str, dict] = {}
        fail_tid = [None]

        def patched_compute(root_path: Path):
            if threading.get_ident() == fail_tid[0]:
                raise MemoryError("transient in thread A")
            return orig_compute(root_path)

        def patched_latest(project_root, gate="core"):
            if threading.get_ident() == fail_tid[0]:
                entered_fail.set()
                succeeded_other.wait(timeout=5.0)
            return real_latest(project_root, gate)

        def worker_a() -> None:
            fail_tid[0] = threading.get_ident()
            results["a"] = C.conformance_status(self.root, gate="core")

        def worker_b() -> None:
            entered_fail.wait(timeout=5.0)
            results["b"] = C.conformance_status(self.root, gate="core")
            succeeded_other.set()

        with mock.patch.object(freshness, "compute_source_identity", patched_compute):
            with mock.patch.object(C, "latest_receipt", patched_latest):
                ta = threading.Thread(target=worker_a)
                tb = threading.Thread(target=worker_b)
                ta.start()
                tb.start()
                ta.join(timeout=10.0)
                tb.join(timeout=10.0)

        self.assertEqual(results["b"]["status"], C.STATUS_CURRENT_PASS, results)
        self.assertEqual(results["a"]["status"], C.STATUS_STALE_FAIL, results)
        self.assertEqual(
            results["a"]["stale_reason"],
            C.STALE_REASON_SOURCE_IDENTITY_TRANSIENT,
            results["a"],
        )
        self.assertFalse(results["a"].get("retry_blocked"))

    def test_per_root_failure_cache_is_bounded(self) -> None:
        for i in range(C._IDENTITY_FAILURES_MAX + 25):
            C._record_identity_failure(f"/synthetic/root-{i}", True, f"err-{i}")
        self.assertLessEqual(len(C._IDENTITY_FAILURES), C._IDENTITY_FAILURES_MAX)


if __name__ == "__main__":
    unittest.main()
