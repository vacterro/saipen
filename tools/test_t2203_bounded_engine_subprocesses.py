"""T-2203: Every non-interactive engine subprocess.run call must be timeout-bounded.

An unbounded `subprocess.run(...)` on an autonomous hot path (Git status/ls-files/
check-ignore, scope deletion tracking, validator gate, Windows taskkill cleanup)
can hang an unattended SAIPEN session indefinitely if a child process wedges.

This suite pins:
1. A permanent AST invariant over `tools/saipen_engine/*.py`: ONLY interactive
   host CLI invocation (`host_launch.py`) may omit `timeout=` on `subprocess.run`.
2. Behavioral fail-closed `TimeoutExpired` handling for all 8 bounded sites:
   - `test_runner._terminate_process_tree` (Windows taskkill + `process.kill()` fallback)
   - `convergence.source_worktree_deltas` (returns None / UNKNOWN)
   - `applicability.collect_facts` (falls back to bounded `os.walk`)
   - `operations._plan_record_scope` (refuses `SOURCE_SCOPE_MISSING` fail-closed)
   - `paths._git_from` (returns `(1, "")`)
   - `release_contract._git_ignored` (returns `False`, preserving path on release surface)
   - `release_contract.source_authority_paths` (survives timeout and enumerates live files)
   - `release._run_gate` (returns `{"ok": False, "detail": ...}` without crashing)
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
ENGINE_DIR = TOOLS / "saipen_engine"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import (  # noqa: E402
    applicability,
    convergence,
    operations,
    paths,
    release,
    release_contract,
    test_runner,
)
from test_hermetic_env import force_rmtree  # noqa: E402

INTERACTIVE_SUBPROCESS_ALLOWLIST = frozenset({"host_launch.py"})


class BoundedEngineSubprocessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="t2203-bounded-subproc-")).resolve()
        self.addCleanup(force_rmtree, self.base)

    def test_ast_zero_unbounded_non_interactive_subprocess_run_calls(self) -> None:
        offenders: list[str] = []
        for mod_path in sorted(ENGINE_DIR.glob("*.py")):
            if mod_path.name in INTERACTIVE_SUBPROCESS_ALLOWLIST:
                continue
            tree = ast.parse(mod_path.read_text(encoding="utf-8"), filename=str(mod_path))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                fn = node.func
                if (
                    isinstance(fn, ast.Attribute)
                    and fn.attr == "run"
                    and isinstance(fn.value, ast.Name)
                    and fn.value.id == "subprocess"
                ):
                    kw_names = {kw.arg for kw in node.keywords}
                    if "timeout" not in kw_names and None not in kw_names:
                        offenders.append(f"{mod_path.name}:{node.lineno}")
        self.assertEqual(
            offenders,
            [],
            f"Unbounded non-interactive subprocess.run call(s): {offenders}",
        )

    def test_test_runner_terminate_tree_bounds_taskkill_and_falls_back_to_kill(self) -> None:
        proc = mock.MagicMock()
        proc.pid = 42424
        seen_kwargs: list[dict] = []

        def fake_run(cmd, **kwargs):
            seen_kwargs.append(kwargs)
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 0))

        with mock.patch.object(test_runner.os, "name", "nt"), mock.patch.object(
            test_runner.subprocess, "run", side_effect=fake_run
        ):
            test_runner._terminate_process_tree(proc)

        self.assertEqual(len(seen_kwargs), 1)
        self.assertIn("timeout", seen_kwargs[0])
        self.assertGreater(seen_kwargs[0]["timeout"], 0)
        proc.kill.assert_called_once()

    def test_convergence_source_worktree_deltas_bounds_git_status_and_returns_none(self) -> None:
        seen_kwargs: list[dict] = []

        def fake_run(cmd, **kwargs):
            seen_kwargs.append(kwargs)
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 0))

        with mock.patch.object(convergence.subprocess, "run", side_effect=fake_run):
            result = convergence.source_worktree_deltas(self.base)

        self.assertIsNone(result)
        self.assertEqual(len(seen_kwargs), 1)
        self.assertGreater(seen_kwargs[0].get("timeout", 0), 0)

    def test_applicability_collect_facts_bounds_git_ls_files_and_falls_back_to_walk(self) -> None:
        (self.base / "app.py").write_text("print('ok')\n", encoding="utf-8")
        seen_kwargs: list[dict] = []

        def fake_run(cmd, **kwargs):
            seen_kwargs.append(kwargs)
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 0))

        with mock.patch.object(subprocess, "run", side_effect=fake_run):
            facts = applicability.collect_facts(self.base)

        self.assertTrue(facts.readable)
        self.assertEqual(len(seen_kwargs), 1)
        self.assertGreater(seen_kwargs[0].get("timeout", 0), 0)

    def test_paths_git_from_bounds_git_and_returns_failure_on_timeout(self) -> None:
        seen_kwargs: list[dict] = []

        def fake_run(cmd, **kwargs):
            seen_kwargs.append(kwargs)
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 0))

        with mock.patch.object(paths.subprocess, "run", side_effect=fake_run):
            rc, out = paths._git_from(self.base, "rev-parse", "--show-toplevel")

        self.assertEqual((rc, out), (1, ""))
        self.assertEqual(len(seen_kwargs), 1)
        self.assertGreater(seen_kwargs[0].get("timeout", 0), 0)

    def test_release_contract_git_helpers_bound_subprocesses_and_fail_closed(self) -> None:
        intake_file = self.base / ".saipen" / "intake" / "SRC-001.json"
        intake_file.parent.mkdir(parents=True, exist_ok=True)
        intake_file.write_text("{}\n", encoding="utf-8")
        seen_kwargs: list[dict] = []

        def fake_run(cmd, **kwargs):
            seen_kwargs.append(kwargs)
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 0))

        with mock.patch.object(release_contract.subprocess, "run", side_effect=fake_run):
            ignored = release_contract._git_ignored(self.base, Path(".saipen/STATE.md"))
            surface = release_contract.source_authority_paths(self.base)

        self.assertFalse(ignored)
        self.assertIn(Path(".saipen/intake/SRC-001.json"), surface)
        self.assertEqual(len(seen_kwargs), 2)
        for kw in seen_kwargs:
            self.assertGreater(kw.get("timeout", 0), 0)

    def test_release_run_gate_bounds_validator_and_returns_fail_dict_on_timeout(self) -> None:
        seen_kwargs: list[dict] = []

        def fake_run(cmd, **kwargs):
            seen_kwargs.append(kwargs)
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 0))

        with mock.patch.object(
            release, "_gate_command", return_value=["python", "validate.py", "--gate", "core"]
        ), mock.patch.object(release.subprocess, "run", side_effect=fake_run):
            outcome = release._run_gate(self.base, "core")

        self.assertFalse(outcome["ok"])
        self.assertIn("failed to complete", outcome["detail"])
        self.assertEqual(len(seen_kwargs), 1)
        self.assertGreater(seen_kwargs[0].get("timeout", 0), 0)

    def test_operations_plan_record_scope_bounds_deleted_path_git_check_and_refuses(self) -> None:
        saipen_dir = self.base / ".saipen"
        saipen_dir.mkdir(parents=True)
        (saipen_dir / "STATE.md").write_text(
            "---\nphase: SHIP\ntask: T-1\n---\n", encoding="utf-8"
        )
        (saipen_dir / "BOARD.md").write_text(
            "# BOARD\n\n## DOING\n- [ ] T-1 [P1] test | verify: ok\n",
            encoding="utf-8",
        )
        (saipen_dir / "LOG.md").write_text("# LOG\n", encoding="utf-8")

        fake_freshness = types.ModuleType("freshness")
        fake_freshness.compute_source_identity = lambda _root: {
            "head": "0" * 40,
            "tree_fingerprint": "git-delta-v1:0",
        }
        seen_kwargs: list[dict] = []

        def fake_run(cmd, **kwargs):
            seen_kwargs.append(kwargs)
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 0))

        with mock.patch.dict(sys.modules, {"freshness": fake_freshness}), mock.patch.object(
            operations,
            "_read",
            return_value=(
                {"state": b"", "board": b"", "log": b""},
                {"phase": "SHIP", "task": "T-1"},
                {"errors": [], "tickets": {"T-1": {"id": "T-1", "section": "## DOING"}}},
                {},
            ),
        ), mock.patch.object(subprocess, "run", side_effect=fake_run):
            result = operations._plan_record_scope(
                self.base,
                "T-1",
                "saipen-cli",
                ["removed_file.py"],
                "24.11.26 21:00",
                "2026-11-24T21:00:00Z",
            )

        self.assertFalse(result.ok)
        self.assertEqual(result.code, "SOURCE_SCOPE_MISSING")
        self.assertEqual(len(seen_kwargs), 1)
        self.assertGreater(seen_kwargs[0].get("timeout", 0), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
