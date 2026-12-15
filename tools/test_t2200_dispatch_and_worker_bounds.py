"""T-2200: Harden `host_dispatch` and `worker` autonomous execution boundaries.

Proves six concrete autonomous-execution bugs are closed:
  1. `HOST_SCHEDULER_DISPATCH_CMD` on Windows preserves executable path
     backslashes (and strips outer quotes) instead of letting `shlex.split(..., posix=True)`
     strip backslashes and silently fail execution.
  2. `HOST_SCHEDULER_DISPATCH_CMD` enforces `host_deadline_s` (default
     `HOST_INVOCATION_DEADLINE_S`) and commits `UNKNOWN_OUTCOME` / returns
     `DISPATCH_TIMEOUT` (`reconcile_required=True`) on timeout instead of
     hanging indefinitely under the project dispatch lock.
  3. `HOST_DISPATCH_ENDPOINT` refuses non-HTTP(S) schemes (`file://`, etc.)
     before `urllib.request.urlopen` is ever called.
  4. `resolve_project_lineage` bounds `git rev-parse HEAD` with a finite timeout
     and falls back deterministically on `TimeoutExpired`.
  5. `worker._kill_tree` bounds Windows `taskkill /T /F` and still invokes
     `proc.kill()` when `taskkill` raises `TimeoutExpired` or `OSError`.
  6. `worker._run_generation` bounds `proc.wait()` after killing a timed-out
     generation instead of hanging before the supervisor can fence the lease.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import host_dispatch, worker  # noqa: E402
from test_hermetic_env import force_rmtree, isolate_host_session  # noqa: E402


def setUpModule() -> None:
    isolate_host_session()


class HostDispatchAndWorkerBoundsTests(unittest.TestCase):
    def _make_root(self) -> Path:
        root = Path(tempfile.mkdtemp(prefix="saipen-t2200-"))
        self.addCleanup(force_rmtree, root)
        (root / ".saipen").mkdir(parents=True)
        (root / ".saipen" / "STATE.md").write_text(
            "---\nphase: BUILD\ntask: T-1\n---\n", encoding="utf-8"
        )
        return root

    def test_split_command_line_preserves_windows_backslashes_and_quoted_paths(self) -> None:
        raw = r'"C:\Program Files\SAIPEN Host\dispatch.exe" --project C:\Work\proj'
        tokens = host_dispatch._split_command_line(raw, is_windows=True)
        self.assertEqual(
            tokens,
            [r"C:\Program Files\SAIPEN Host\dispatch.exe", "--project", r"C:\Work\proj"],
        )

    def test_host_scheduler_dispatch_cmd_enforces_deadline_and_records_unknown_outcome(self) -> None:
        root = self._make_root()
        payload = host_dispatch.build_dispatch_payload(
            root,
            campaign_id="CAMP-T2200-TIMEOUT",
            worker_generation=1,
            iteration_id=1,
        )
        payload["host_deadline_s"] = 0.25
        # Real Python sleeper command proving both Windows backslash preservation
        # (sys.executable has backslashes on Windows) AND timeout enforcement.
        cmd = f'"{sys.executable}" -c "import time; time.sleep(10)"'
        with mock.patch.dict(
            os.environ,
            {"HOST_SCHEDULER_DISPATCH_CMD": cmd},
            clear=False,
        ):
            res = host_dispatch.dispatch_next_turn(root, payload, print_advisory=False)

        self.assertFalse(res["ok"], res)
        self.assertEqual(res["status"], host_dispatch.DISPATCH_TIMEOUT, res)
        self.assertEqual(res["outcome"], host_dispatch.UNKNOWN_OUTCOME, res)
        self.assertTrue(res["reconcile_required"], res)
        self.assertEqual(res["deadline_s"], 0.25)

    def test_host_dispatch_endpoint_refuses_file_scheme_before_urlopen(self) -> None:
        root = self._make_root()
        payload = host_dispatch.build_dispatch_payload(
            root,
            campaign_id="CAMP-T2200-SCHEME",
            worker_generation=1,
            iteration_id=2,
        )
        with (
            mock.patch.dict(
                os.environ,
                {"HOST_DISPATCH_ENDPOINT": "file:///C:/Windows/win.ini"},
                clear=False,
            ),
            mock.patch.object(host_dispatch.urllib.request, "urlopen") as mock_open,
        ):
            res = host_dispatch.dispatch_next_turn(root, payload, print_advisory=False)

        mock_open.assert_not_called()
        self.assertFalse(res["ok"], res)
        self.assertEqual(res["status"], host_dispatch.DISPATCH_REFUSED, res)
        self.assertIn("scheme", res.get("error", "").lower())

    def test_resolve_project_lineage_handles_git_timeout_cleanly(self) -> None:
        root = self._make_root()
        with mock.patch.object(
            host_dispatch.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(["git"], 10.0),
        ) as mock_run:
            lineage = host_dispatch.resolve_project_lineage(root)
        self.assertTrue(lineage.startswith("lineage-local-"), lineage)
        self.assertIn("timeout", mock_run.call_args.kwargs)

    def test_worker_kill_tree_bounds_taskkill_and_always_falls_back_to_proc_kill(self) -> None:
        class FakeProc:
            pid = 424242

            def __init__(self) -> None:
                self.killed = False

            def poll(self):
                return None

            def kill(self) -> None:
                self.killed = True

        proc = FakeProc()
        with (
            mock.patch.object(worker.os, "name", "nt"),
            mock.patch.object(
                subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired(["taskkill"], 15.0),
            ) as mock_run,
        ):
            worker._kill_tree(proc)

        self.assertTrue(proc.killed, "proc.kill() must still execute after taskkill timeout")
        self.assertIn("timeout", mock_run.call_args.kwargs)

    def test_run_generation_bounds_post_kill_wait_on_wedged_child(self) -> None:
        root = self._make_root()

        class WedgedProc:
            pid = 515151

            def __init__(self) -> None:
                self.wait_timeouts: list = []
                self.killed = False

            def poll(self):
                return None

            def kill(self) -> None:
                self.killed = True

            def wait(self, timeout=None):
                self.wait_timeouts.append(timeout)
                raise subprocess.TimeoutExpired(["fake"], timeout or 1.0)

        fake = WedgedProc()
        ticks = iter([0.0, 2.0, 5.0])

        with (
            mock.patch.object(subprocess, "Popen", return_value=fake),
            mock.patch.object(worker, "_kill_tree", side_effect=lambda p: p.kill()),
        ):
            outcome = worker._run_generation(
                root,
                ["fake-agent"],
                "worker-1",
                1,
                run_id="run-t2200",
                slice_timeout=1.0,
                max_slice_seconds=10.0,
                heartbeat_every=5.0,
                env=None,
                clock=lambda: next(ticks, 5.0),
            )

        self.assertTrue(outcome["timed_out"], outcome)
        self.assertIsNone(outcome["returncode"])
        self.assertTrue(fake.killed)
        self.assertEqual(fake.wait_timeouts, [worker.KILL_TREE_TIMEOUT_S])


if __name__ == "__main__":
    unittest.main(verbosity=2)
