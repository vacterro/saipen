"""T-2205: Public Result/dict writer-lock entry points must return structured WRITER_BUSY.

Previously, 13 public entry points across `subs.py` (8), `operations.py` (2),
`gc.py` (2), and `audit_inbox.py` (`consume`) called `project_writer_lock(root)`
without catching `WriterBusy` / `NOT_WRITABLE`, crashing unattended autonomous
runs with raw `PermissionError` tracebacks instead of returning structured
`WRITER_BUSY` / `CAPABILITY_READ_ONLY` refusals carrying holder and remediation
payloads. (Library APIs `debt.create_snapshot` and `producer.integrate_packages_core`
intentionally raise `PermissionError("WRITER_BUSY")` per `test_debt_gate` and
`test_v7_producer_parallelism` and are preserved untouched.)

This suite pins:
1. A permanent AST invariant over `subs.py`, `operations.py`, `gc.py`, and
   `audit_inbox.py` verifying zero uncaught public `project_writer_lock` calls.
2. Live behavioral tests exercising `WriterBusy`, `NOT_WRITABLE`, and unrelated
   `PermissionError` (which must still propagate) across the fixed modules.
"""

from __future__ import annotations

import ast
import contextlib
import datetime as dt
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
ENGINE_DIR = TOOLS / "saipen_engine"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import (  # noqa: E402
    audit_inbox,
    gc,
    lock,
    operations,
    subs,
)
from saipen_engine.journal import ensure_project_lineage  # noqa: E402
from saipen_engine.state import running_style_token  # noqa: E402
from test_hermetic_env import force_rmtree  # noqa: E402

# Internal low-level helpers that intentionally propagate lock exceptions to callers.
INTERNAL_PROPAGATING_HELPERS = frozenset(
    {
        ("audit_inbox.py", "record_named_first_seen"),
        ("audit_inbox.py", "bind_layer"),
    }
)


def _enclosing_func(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> str:
    cur = node
    while cur in parents:
        cur = parents[cur]
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return cur.name
    return "<module>"


def _is_guarded_by_permission_error(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    """True if `node` (or an assignment whose name enters a guarded __enter__) is inside try/except PermissionError."""
    cur = node
    while cur in parents:
        cur = parents[cur]
        if isinstance(cur, ast.Try):
            for handler in cur.handlers:
                if handler.type is None:
                    return True
                text = ast.unparse(handler.type)
                if any(name in text for name in ("PermissionError", "OSError", "Exception")):
                    return True
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for sub in ast.walk(cur):
                if isinstance(sub, ast.Try):
                    has_perm = any(
                        h.type is None or "PermissionError" in ast.unparse(h.type)
                        for h in sub.handlers
                    )
                    if has_perm and any(
                        isinstance(c, ast.Call)
                        and isinstance(c.func, ast.Attribute)
                        and c.func.attr == "__enter__"
                        for stmt in sub.body
                        for c in ast.walk(stmt)
                    ):
                        return True
            break
    return False


class WriterBusyStructuredRefusalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="t2205-writer-busy-")).resolve()
        self.addCleanup(force_rmtree, self.base)

    def _make_project(self, name: str = "proj") -> Path:
        project = self.base / name
        (project / ".saipen").mkdir(parents=True, exist_ok=True)
        now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        home_escaped = str(ROOT).replace("\\", "\\\\")
        (project / ".saipen" / "STATE.md").write_text(
            "---\n"
            "phase: DONE\n"
            "task: none\n"
            'next_action: "saipen continue"\n'
            'blocker: ""\n'
            "transition_from: DONE\n"
            "saipen_version: 7\n"
            "schema_version: 3\n"
            "last_event: 1\n"
            f"style_contract: {running_style_token()}\n"
            f'saipen_home: "{home_escaped}"\n'
            "agent: tester\n"
            "requires:\n  - filesystem\n  - python\n"
            "mode: full\n"
            f'updated: "{now}"\n'
            "execution_intent: normal\n"
            "---\n",
            encoding="utf-8",
        )
        (project / ".saipen" / "BOARD.md").write_text(
            "## DOING\n## TODO\n## DONE\n## BLOCKED\n",
            encoding="utf-8",
        )
        (project / ".saipen" / "LOG.md").write_text(
            "- 24.08.26 00:00 [E-001] [agent: tester] RUN: fixture -> PASS\n",
            encoding="utf-8",
        )
        ensure_project_lineage(project)
        return project

    def _busy_lock(self, detail: str = "held by pid 9999", pid: int = 9999):
        @contextlib.contextmanager
        def _fake(_root):
            raise lock.WriterBusy(detail, holder={"pid": pid, "command": "saipen continue"})
            yield

        return _fake

    def _readonly_lock(self):
        @contextlib.contextmanager
        def _fake(_root):
            raise PermissionError(f"{lock.NOT_WRITABLE}: project directory is read-only")
            yield

        return _fake

    def test_ast_all_public_writer_locks_in_target_modules_guard_permission_error(self) -> None:
        checked_modules = (
            "subs.py",
            "operations.py",
            "gc.py",
            "audit_inbox.py",
        )
        unguarded: list[str] = []
        for mod_name in checked_modules:
            mod_path = ENGINE_DIR / mod_name
            tree = ast.parse(mod_path.read_text(encoding="utf-8"), filename=str(mod_path))
            parents = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                name = (
                    node.func.id
                    if isinstance(node.func, ast.Name)
                    else (node.func.attr if isinstance(node.func, ast.Attribute) else "")
                )
                if name != "project_writer_lock":
                    continue
                fn_name = _enclosing_func(node, parents)
                if (mod_name, fn_name) in INTERNAL_PROPAGATING_HELPERS:
                    continue
                if not _is_guarded_by_permission_error(node, parents):
                    unguarded.append(f"{mod_name}:{node.lineno} ({fn_name})")
        self.assertEqual(unguarded, [], f"Uncaught project_writer_lock site(s): {unguarded}")

    def test_gc_configure_and_execute_return_structured_writer_busy_and_read_only(self) -> None:
        project = self._make_project("gc-busy")
        with mock.patch.object(lock, "project_writer_lock", side_effect=self._busy_lock()):
            cfg = gc.configure(project, "tester", {"interval_done": 10})
            self.assertFalse(cfg["ok"])
            self.assertEqual(cfg["code"], "WRITER_BUSY")
            self.assertIn("remediation", cfg)
            self.assertEqual(cfg["holder"]["pid"], 9999)

            col = gc.execute(project, "tester")
            self.assertFalse(col["ok"])
            self.assertEqual(col["code"], "WRITER_BUSY")
            self.assertEqual(col["bytes_reclaimed"], 0)
            self.assertEqual(col["holder"]["pid"], 9999)

        with mock.patch.object(lock, "project_writer_lock", side_effect=self._readonly_lock()):
            cfg_ro = gc.configure(project, "tester", {"interval_done": 10})
            self.assertFalse(cfg_ro["ok"])
            self.assertEqual(cfg_ro["code"], "CAPABILITY_READ_ONLY")

            col_ro = gc.execute(project, "tester")
            self.assertFalse(col_ro["ok"])
            self.assertEqual(col_ro["code"], "CAPABILITY_READ_ONLY")
            self.assertEqual(col_ro["bytes_reclaimed"], 0)

    def test_operations_record_scope_returns_structured_writer_busy_and_read_only(self) -> None:
        project = self._make_project("ops-busy")
        with mock.patch.object(lock, "project_writer_lock", side_effect=self._busy_lock()):
            res = operations.record_scope(project, "T-1", "tester", ["a.py"], dry_run=False)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, "WRITER_BUSY")
        self.assertEqual(res.data["holder"]["pid"], 9999)

        with mock.patch.object(lock, "project_writer_lock", side_effect=self._readonly_lock()):
            res_ro = operations.record_scope(project, "T-1", "tester", ["a.py"], dry_run=False)
        self.assertFalse(res_ro.ok)
        self.assertEqual(res_ro.code, "CAPABILITY_READ_ONLY")

    def test_subs_sync_returns_structured_writer_busy_and_preserves_unrelated_permission_error(self) -> None:
        project = self._make_project("subs-busy")
        fake_plan = {
            "ok": True,
            "drift": True,
            "source_root": ROOT / "extensions" / "subs",
            "source_tree_plan_hash": "0" * 64,
            "receipt": None,
            "receipt_metadata": {"kind": "sub_sync"},
            "changed": [
                {
                    "path": ".saipen/extensions/subs/PROTOCOL.md",
                    "role": "manifest",
                    "content": b"# proto\n",
                    "before_hash": "",
                }
            ],
            "delete_files": [],
            "delete_dirs": [],
            "unexpected": [],
        }
        with mock.patch.object(subs, "plan_sub_sync", return_value=fake_plan), mock.patch.object(
            subs, "project_writer_lock", side_effect=self._busy_lock()
        ):
            res = subs.sub_sync(project, str(ROOT), "tester")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, "WRITER_BUSY")
        self.assertEqual(res.data["holder"]["pid"], 9999)

        with mock.patch.object(subs, "plan_sub_sync", return_value=fake_plan), mock.patch.object(
            subs, "project_writer_lock", side_effect=self._readonly_lock()
        ):
            res_ro = subs.sub_sync(project, str(ROOT), "tester")
        self.assertFalse(res_ro.ok)
        self.assertEqual(res_ro.code, "CAPABILITY_READ_ONLY")

        # Unrelated PermissionError must NOT be misclassified as WRITER_BUSY.
        @contextlib.contextmanager
        def _unrelated_perm(_root):
            raise PermissionError("unrelated EPERM inside filesystem")
            yield

        with mock.patch.object(subs, "plan_sub_sync", return_value=fake_plan), mock.patch.object(
            subs, "project_writer_lock", side_effect=_unrelated_perm
        ):
            with self.assertRaisesRegex(PermissionError, "unrelated EPERM"):
                subs.sub_sync(project, str(ROOT), "tester")

    def test_audit_inbox_consume_returns_structured_writer_busy(self) -> None:
        project = self._make_project("audit-busy")
        rel = "audit/SAIPEN_01.md"
        fake_gate = {
            "ok": True,
            "code": "AUDIT_ALREADY_ABSENT",
            "rel": rel,
            "path": rel,
            "receipt": "SRC-001",
            "linked_work": "T-1",
            "layer": 1,
            "sha256": "a" * 64,
            "record": {
                "layer": 1,
                "generation": 1,
                "file_sha256": "a" * 64,
                "receipt_id": "SRC-001",
                "linked_work": "T-1",
                "state": "CAPTURED",
            },
        }
        fake_binding = {"schema_version": 1, "layers": {rel: dict(fake_gate["record"])}}
        with mock.patch.object(audit_inbox, "delete_gate", return_value=fake_gate), mock.patch.object(
            audit_inbox, "read_binding", return_value=fake_binding
        ), mock.patch.object(
            audit_inbox, "_binding_precondition", return_value=""
        ), mock.patch.object(
            lock, "project_writer_lock", side_effect=self._busy_lock()
        ):
            res = audit_inbox.consume_layer(project, rel, "tester")
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "WRITER_BUSY")
        self.assertEqual(res["holder"]["pid"], 9999)


if __name__ == "__main__":
    unittest.main(verbosity=2)
