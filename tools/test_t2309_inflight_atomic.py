"""T-2309: the in-flight verification gate is acquired atomically.

The previous `begin` read `current(root)` and then replaced the marker as two
independent steps. Two processes that both observed "absent" could both pass
the check and both replace the marker -- measured against the 05.12 archive as
two successful acquisitions (PID 552 and PID 551, final owner PID 551). Every
regression here starts its workers at a shared barrier AFTER module import, so
the losing worker cannot be dismissed as "the first holder was already
established before the second tried".

The acquisition mutex is `.saipen/locks/inflight.lock` (existing FileWriterLock
machinery) and is held only for the check-and-write window. The suite run
itself is not serialized by it: that would refuse every unrelated mutation for
minutes.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from test_hermetic_env import hermetic_env, isolate_host_session  # noqa: E402

from saipen_engine import inflight  # noqa: E402
from saipen_engine.lock import lock_status  # noqa: E402

CHILD = textwrap.dedent(
    """
    import json
    import os
    import sys
    import time
    from pathlib import Path

    sys.path.insert(0, sys.argv[1])
    from saipen_engine.inflight import begin

    root = Path(sys.argv[2])
    go = Path(sys.argv[3])
    result = Path(sys.argv[4])
    hold = sys.argv[5] == "hold"

    def publish_result(target: Path, payload: dict) -> None:
        tmp = target.with_name(f".{target.name}.{os.getpid()}.{time.monotonic_ns()}.tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload))
        os.replace(tmp, target)

    deadline = time.monotonic() + 60.0
    while not go.exists():
        if time.monotonic() > deadline:
            publish_result(result, {"acquired": False, "detail": "barrier timeout"})
            raise SystemExit(3)
        time.sleep(0.002)

    try:
        begin(root, "", "barrier gate")
    except LookupError as exc:
        publish_result(result, {"acquired": False, "detail": str(exc)})
        raise SystemExit(0)
    publish_result(result, {"acquired": True, "pid": os.getpid()})
    if hold:
        time.sleep(600)
    """
)


def _publish_result_atomic(target: Path, payload: dict) -> None:
    """Write complete JSON to a unique sibling temp file, close it, then os.replace."""
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{time.monotonic_ns()}.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(payload))
    os.replace(tmp, target)

END_ONLY = textwrap.dedent(
    """
    import sys
    from pathlib import Path

    sys.path.insert(0, sys.argv[1])
    from saipen_engine.inflight import end

    end(Path(sys.argv[2]))
    """
)

SLEEPER = "import time\ntime.sleep(600)\n"


def setUpModule() -> None:
    isolate_host_session()


class InflightAtomicTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="t2309-inflight-"))
        self.addCleanup(self._cleanup_tree, self.root)
        self.children: list[subprocess.Popen] = []
        self.addCleanup(self._reap)

    def _cleanup_tree(self, root: Path) -> None:
        self._reap()
        from test_t1363_zero_manual_entry import force_rmtree

        force_rmtree(root)

    def _reap(self) -> None:
        for proc in self.children:
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(OSError):
                proc.wait(10)

    def _spawn_worker(self, root: Path, go: Path, result: Path, *, hold: bool) -> subprocess.Popen:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                CHILD,
                str(TOOLS),
                str(root),
                str(go),
                str(result),
                "hold" if hold else "exit",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=hermetic_env(),
        )
        self.children.append(proc)
        return proc

    @staticmethod
    def _wait_results(results: list[Path], timeout: float = 60.0) -> list[dict]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if all(path.is_file() for path in results):
                return [json.loads(path.read_text(encoding="utf-8")) for path in results]
            time.sleep(0.01)
        missing = [str(path) for path in results if not path.is_file()]
        raise AssertionError(f"workers did not answer at the barrier: {missing}")

    def _barrier(self, count: int, root: Path, *, hold: bool = True) -> tuple[list[dict], Path]:
        staging = Path(tempfile.mkdtemp(prefix="t2309-barrier-"))
        self.addCleanup(self._cleanup_tree, staging)
        go = staging / "go"
        results = [staging / f"worker-{index}.json" for index in range(count)]
        for index in range(count):
            self._spawn_worker(root, go, results[index], hold=hold)
        time.sleep(0.15)  # every worker is parked on the barrier, not on begin()
        go.write_text("go\n", encoding="utf-8")
        return self._wait_results(results), staging

    def test_two_simultaneous_acquisitions_have_exactly_one_winner(self) -> None:
        outcomes, _ = self._barrier(2, self.root)
        winners = [row for row in outcomes if row.get("acquired")]
        losers = [row for row in outcomes if not row.get("acquired")]
        self.assertEqual(len(winners), 1, outcomes)
        self.assertIn("already in flight", losers[0]["detail"])
        marker = inflight.current(self.root)
        self.assertIsNotNone(marker)
        self.assertEqual(marker["pid"], winners[0]["pid"])
        # The gate mutex is NOT the project writer lock, and it is released.
        self.assertEqual(lock_status(self.root)["state"], "free")
        self.assertNotEqual(
            str(inflight.ACQUIRE_LOCK_REL), ".saipen/locks/core.lock"
        )

    def test_four_simultaneous_acquisitions_have_exactly_one_winner(self) -> None:
        outcomes, _ = self._barrier(4, self.root)
        winners = [row for row in outcomes if row.get("acquired")]
        self.assertEqual(len(winners), 1, outcomes)
        for row in outcomes:
            if not row.get("acquired"):
                self.assertIn("already in flight", row["detail"])
        self.assertEqual(inflight.current(self.root)["pid"], winners[0]["pid"])

    def test_dead_holder_is_replaced_after_the_barrier(self) -> None:
        outcomes, _ = self._barrier(2, self.root)
        next(row for row in outcomes if row.get("acquired"))
        self._reap()  # the winner dies with the marker still on disk
        self.assertIsNone(inflight.current(self.root))
        marker = inflight.begin(self.root, "", "replacement gate")
        self.assertTrue(marker.is_file())
        self.assertEqual(inflight.current(self.root)["pid"], os.getpid())
        inflight.end(self.root)
        self.assertIsNone(inflight.current(self.root))

    def test_concurrent_recovery_of_one_stale_marker_has_one_winner(self) -> None:
        dead = subprocess.Popen(
            [sys.executable, "-c", "pass"], env=hermetic_env()
        )
        dead.wait(30)
        dead_pid = dead.pid
        marker_path = self.root / inflight.MARKER_REL
        marker_path.parent.mkdir(parents=True, exist_ok=True)
        marker_path.write_text(
            json.dumps(
                {
                    "schema": 1,
                    "kind": "core-unit",
                    "ticket": "",
                    "command": "crashed gate",
                    "pid": dead_pid,
                    "pid_created": None,
                    "started": time.time(),
                    "started_utc": "2026-12-05T00:00:00Z",
                }
            ),
            encoding="utf-8",
        )
        self.assertIsNone(inflight.current(self.root), "a dead pid is stale")
        outcomes, _ = self._barrier(2, self.root)
        winners = [row for row in outcomes if row.get("acquired")]
        self.assertEqual(len(winners), 1, outcomes)
        self.assertEqual(inflight.current(self.root)["pid"], winners[0]["pid"])

    def test_non_owner_release_never_removes_a_live_marker(self) -> None:
        inflight.begin(self.root, "", "owner gate")
        self.addCleanup(self._end_if_ours)
        subprocess.run(
            [sys.executable, "-c", END_ONLY, str(TOOLS), str(self.root)],
            capture_output=True,
            text=True,
            env=hermetic_env(),
            check=True,
        )
        live = inflight.current(self.root)
        self.assertIsNotNone(live)
        self.assertEqual(live["pid"], os.getpid())
        inflight.end(self.root)
        self.assertIsNone(inflight.current(self.root))

    def test_end_requires_the_same_process_creation_time(self) -> None:
        inflight.begin(self.root, "", "owner gate")
        marker_path = self.root / inflight.MARKER_REL
        record = json.loads(marker_path.read_text(encoding="utf-8"))
        record["pid_created"] = (record.get("pid_created") or time.time()) - 3600.0
        marker_path.write_text(json.dumps(record), encoding="utf-8")
        inflight.end(self.root)
        self.assertTrue(marker_path.exists(), "a reused pid never owns this marker")
        marker_path.unlink()

    def test_pid_reuse_is_not_a_live_holder(self) -> None:
        sleeper = subprocess.Popen(
            [sys.executable, "-c", SLEEPER],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=hermetic_env(),
        )
        self.children.append(sleeper)
        marker_path = self.root / inflight.MARKER_REL
        marker_path.parent.mkdir(parents=True, exist_ok=True)
        marker_path.write_text(
            json.dumps(
                {
                    "schema": 1,
                    "kind": "core-unit",
                    "ticket": "",
                    "command": "pre-crash gate",
                    "pid": sleeper.pid,
                    "pid_created": time.time() - 7200.0,
                    "started": time.time(),
                    "started_utc": "2026-12-05T00:00:00Z",
                }
            ),
            encoding="utf-8",
        )
        self.assertIsNone(
            inflight.current(self.root),
            "an alive pid with a different creation time names another process",
        )
        inflight.begin(self.root, "", "post-reuse gate")
        self.assertEqual(inflight.current(self.root)["pid"], os.getpid())
        inflight.end(self.root)

    def test_independent_projects_acquire_independently(self) -> None:
        other = Path(tempfile.mkdtemp(prefix="t2309-inflight-other-"))
        self.addCleanup(self._cleanup_tree, other)
        staging = Path(tempfile.mkdtemp(prefix="t2309-both-"))
        self.addCleanup(self._cleanup_tree, staging)
        go = staging / "go"
        results = [staging / "one.json", staging / "two.json"]
        self._spawn_worker(self.root, go, results[0], hold=True)
        self._spawn_worker(other, go, results[1], hold=True)
        time.sleep(0.15)
        go.write_text("go\n", encoding="utf-8")
        outcomes = self._wait_results(results)
        self.assertTrue(all(row.get("acquired") for row in outcomes), outcomes)
        self.assertNotEqual(
            inflight.current(self.root)["pid"], inflight.current(other)["pid"]
        )

    def test_atomic_result_publication_hides_unpublished_temp_and_fails_on_corrupt_commit(self) -> None:
        """Deterministic negative control for premature visibility (Wave B1).

        1. A sibling temp file written before `os.replace` is invisible to `_wait_results`.
        2. Atomic publication via `_publish_result_atomic` makes the complete JSON visible.
        3. A malformed *committed* result file still raises JSONDecodeError immediately
           (never hidden behind retry loops).
        """
        staging = Path(tempfile.mkdtemp(prefix="t2309-pub-"))
        self.addCleanup(self._cleanup_tree, staging)
        target = staging / "worker-0.json"
        partial_tmp = target.with_name(f".{target.name}.{os.getpid()}.partial.tmp")
        partial_tmp.write_text('{"acquired":', encoding="utf-8")

        with self.assertRaises(AssertionError):
            self._wait_results([target], timeout=0.05)

        _publish_result_atomic(target, {"acquired": True, "pid": os.getpid()})
        outcomes = self._wait_results([target], timeout=1.0)
        self.assertEqual(outcomes, [{"acquired": True, "pid": os.getpid()}])

        corrupt_target = staging / "worker-corrupt.json"
        corrupt_target.write_text("{corrupt", encoding="utf-8")
        with self.assertRaises(json.JSONDecodeError):
            self._wait_results([corrupt_target], timeout=1.0)

    def _end_if_ours(self) -> None:
        with contextlib.suppress(OSError, ValueError):
            inflight.end(self.root)


if __name__ == "__main__":
    unittest.main()
