"""T-2207: Bound all production Git subprocess.run calls in core tools + strip URL creds.

Closes 20 remaining unbounded `subprocess.run(...)` calls across SAIPEN's core
production tools (`tools/freshness.py`, `tools/validate.py`, `tools/release_provenance.py`,
and `tools/improve.py`), including network `git ls-remote` calls inside `validate.py`,
and strips embedded URL credentials from `improve.project_key` so remote tokens
can never leak into improve cycle slugs.
"""

from __future__ import annotations

import ast
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import freshness  # noqa: E402
import improve  # noqa: E402
import release_provenance  # noqa: E402
from test_hermetic_env import force_rmtree  # noqa: E402


class CoreToolsSubprocessBoundsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="t2207-core-tools-")).resolve()
        self.addCleanup(force_rmtree, self.base)

    def test_ast_zero_unbounded_subprocess_run_calls_in_core_tools(self) -> None:
        offenders: list[str] = []
        for name in ("freshness.py", "validate.py", "release_provenance.py", "improve.py"):
            mod_path = TOOLS / name
            tree = ast.parse(mod_path.read_text(encoding="utf-8"), filename=str(mod_path))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "run"
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "subprocess"
                ):
                    kws = {k.arg for k in node.keywords}
                    if "timeout" not in kws and None not in kws:
                        offenders.append(f"{name}:{node.lineno}")
        self.assertEqual(offenders, [], f"Unbounded subprocess.run call(s): {offenders}")

    def test_freshness_git_helpers_pass_timeout_and_fail_closed_on_timeout(self) -> None:
        seen: list[dict] = []

        def fake_run(cmd, **kwargs):
            seen.append(kwargs)
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 0))

        with mock.patch.object(freshness.subprocess, "run", side_effect=fake_run):
            with self.assertRaises(freshness.FreshnessError):
                freshness._run_git(self.base, "rev-parse", "HEAD")
            with self.assertRaises(freshness.FreshnessError):
                freshness._run_git_optional(self.base, "rev-parse", "HEAD")
            # On a project WITH a .git marker, compute_source_identity must raise FreshnessError.
            (self.base / ".git").mkdir()
            with self.assertRaises(freshness.FreshnessError):
                freshness.compute_source_identity(self.base)

        self.assertEqual(len(seen), 3)
        for kw in seen:
            self.assertIsNotNone(kw.get("timeout"))
            self.assertGreater(kw["timeout"], 0)

    def test_release_provenance_git_bounds_timeout_and_returns_empty_on_timeout(self) -> None:
        seen: list[dict] = []

        def fake_run(cmd, **kwargs):
            seen.append(kwargs)
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 0))

        with mock.patch.object(release_provenance.subprocess, "run", side_effect=fake_run):
            self.assertEqual(release_provenance._git(self.base, "rev-parse", "HEAD"), "")

        self.assertEqual(len(seen), 1)
        self.assertGreater(seen[0].get("timeout", 0), 0)

    def test_improve_project_key_bounds_git_timeout_and_strips_embedded_credentials(self) -> None:
        proj = self.base / "demo-proj"
        proj.mkdir()
        seen: list[dict] = []

        def fake_timeout(cmd, **kwargs):
            seen.append(kwargs)
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 0))

        with mock.patch.object(subprocess, "run", side_effect=fake_timeout):
            key = improve.portable_project_key(proj)
        self.assertEqual(key, "demo-proj")
        self.assertEqual(len(seen), 1)
        self.assertGreater(seen[0].get("timeout", 0), 0)

        # Embedded credentials in single-segment or multi-segment HTTPS URLs must never leak into key.
        for remote, expected in (
            (b"https://user:ghp_SUPERSECRETTOKEN@github.com/owner/repo.git\n", "owner-repo"),
            (b"https://user:ghp_SUPERSECRETTOKEN@internal.host/onlyrepo.git\n", "onlyrepo"),
            (b"git@github.com:org/tool.git\n", "org-tool"),
        ):
            fake_ok = subprocess.CompletedProcess(["git"], 0, stdout=remote, stderr=b"")
            with mock.patch.object(subprocess, "run", return_value=fake_ok):
                slug = improve.portable_project_key(proj)
            self.assertEqual(slug, expected)
            self.assertNotIn("SUPERSECRETTOKEN", slug)
            self.assertNotIn("ghp_", slug)


if __name__ == "__main__":
    unittest.main(verbosity=2)
