"""SRC-470 R006 / SRC-473: four concurrent independent writers settle safely.

Each child is a separate process that takes the canonical project writer lock,
commits ONE distinct journaled mutation, and releases. The receipts must be
individually settled, the journal must carry no pending/conflict/corrupt
evidence, and the settled projection must not report committed corruption
because a directory was momentarily empty. A duplicate request resolves
idempotently to one receipt, never two conflicting ones.
"""

from __future__ import annotations

import contextlib
import json
import subprocess
import sys
import textwrap
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from test_hermetic_env import hermetic_env, isolate_host_session  # noqa: E402
from test_t1363_zero_manual_entry import project  # noqa: E402

from saipen_engine import settled_projection  # noqa: E402
from saipen_engine.journal import (  # noqa: E402
    ensure_project_lineage,
    scan_pending,
    semantic_receipt_snapshot,
)
from saipen_engine.lock import lock_status, project_writer_lock  # noqa: E402

CHILD = textwrap.dedent(
    """
    import json
    import sys
    from pathlib import Path

    sys.path.insert(0, sys.argv[1])
    from saipen_engine.journal import hash_bytes, run_mutation
    from saipen_engine.lock import project_writer_lock
    from saipen_engine.paths import runtime_lock_identity

    root = Path(sys.argv[2])
    name = sys.argv[3]
    op_id = sys.argv[4]
    target = f"src/app{name}.py"
    content = f"x = {name}\\n"
    try:
        with project_writer_lock(root):
            result = run_mutation(
                root,
                op_id,
                "generic",
                f"worker-{name}",
                runtime_lock_identity(root),
                hash_bytes(("payload-" + name).encode("utf-8")),
                [{"path": target, "role": "generic", "action": "write",
                  "content": content}],
                verification_policy="none",
                _ensure_lineage=False,
            )
    except PermissionError as exc:
        result = {"ok": False, "code": "WRITER_BUSY", "detail": str(exc)}
    print(json.dumps(result))
    """
)


def setUpModule() -> None:
    isolate_host_session()


class FourWorkerJournalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = project(self)
        with project_writer_lock(self.root):
            ensure_project_lineage(self.root)

    def _spawn(self, name: str, op_id: str) -> subprocess.Popen:
        return subprocess.Popen(
            [sys.executable, "-c", CHILD, str(TOOLS), str(self.root), name, op_id],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=hermetic_env(),
        )

    @staticmethod
    def _result(proc: subprocess.Popen) -> dict:
        stdout, stderr = proc.communicate(timeout=120)
        lines = [line for line in stdout.splitlines() if line.strip()]
        if not lines:
            raise AssertionError(f"child produced no verdict; stderr={stderr[-600:]}")
        return json.loads(lines[-1])

    def _assert_clean(self) -> None:
        pending, conflicts = scan_pending(self.root)
        self.assertEqual(pending, [], pending)
        self.assertEqual(conflicts, [], conflicts)
        snapshot = semantic_receipt_snapshot(self.root)
        self.assertFalse(snapshot.errors, snapshot.errors)
        self.assertNotEqual(
            settled_projection.state(self.root),
            settled_projection.STATE_UNTRUSTED,
            "the settled projection must never read a committed namespace as corrupt",
        )
        self.assertEqual(lock_status(self.root)["state"], "free")

    def test_four_independent_writers_all_settle(self) -> None:
        procs = {
            name: self._spawn(name, "userreq-" + name * 32)
            for name in ("1", "2", "3", "4")
        }
        results = {name: self._result(proc) for name, proc in procs.items()}
        for name, result in results.items():
            self.assertTrue(result.get("ok"), (name, result))
            self.assertEqual(result.get("code"), "COMMITTED", (name, result))
        for name in ("1", "2", "3", "4"):
            self.assertEqual(
                (self.root / "src" / f"app{name}.py").read_text(encoding="utf-8"),
                f"x = {name}\n",
            )
            record = (
                self.root
                / ".saipen/recovery/settled"
                / ("userreq-" + name * 32)
                / "operation.json"
            )
            self.assertTrue(record.is_file(), record)
        self._assert_clean()

    def test_a_second_live_gate_on_the_same_root_is_refused(self) -> None:
        from saipen_engine.inflight import begin as inflight_begin, current

        holder = subprocess.Popen(
            [
                sys.executable,
                "-c",
                textwrap.dedent(
                    """
                    import sys,time
                    sys.path.insert(0, sys.argv[1])
                    from saipen_engine.inflight import begin
                    begin(sys.argv[2], '', 'holder gate')
                    print('READY', flush=True)
                    time.sleep(60)
                    """
                ),
                str(TOOLS),
                str(self.root),
            ],
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=hermetic_env(),
        )
        try:
            self.assertIn("READY", holder.stdout.readline())
            with self.assertRaises(LookupError) as caught:
                inflight_begin(self.root, "", "second gate")
            self.assertIn(str(holder.pid), str(caught.exception))
            self.assertIn("already in flight", str(caught.exception))
            self.assertEqual(current(self.root)["pid"], holder.pid)
        finally:
            holder.kill()
            holder.wait(10)
            with contextlib.suppress(OSError):
                holder.stdout.close()
        # A dead holder's marker is stale, never a wedge.
        self.assertIsNone(current(self.root))

    def test_duplicate_request_settles_once(self) -> None:
        op_id = "userreq-" + "a" * 32
        procs = [self._spawn("1", op_id), self._spawn("1", op_id)]
        results = [self._result(proc) for proc in procs]
        for result in results:
            self.assertTrue(result.get("ok"), result)
            self.assertIn(result.get("code"), ("COMMITTED", "ALREADY_APPLIED"), result)
        record = (
            self.root / ".saipen/recovery/settled" / op_id / "operation.json"
        )
        self.assertTrue(record.is_file(), record)
        self.assertEqual(
            (self.root / "src" / "app1.py").read_text(encoding="utf-8"), "x = 1\n"
        )
        self._assert_clean()


if __name__ == "__main__":
    unittest.main()
