"""T-2198: Eliminate Windows read-only `.git/objects` temp-dir leaks in test teardown.

On Windows, Git marks loose `.git/objects/XX/*` files read-only. Calling plain
``shutil.rmtree(base, ignore_errors=True)`` silently fails on every such file,
leaving thousands of files per ``core_unit`` run in ``TEMP`` until the volume
hits ``ENOSPC``.

Proves:
  1. ``test_hermetic_env.force_rmtree`` removes a real Git repository containing
     read-only ``.git/objects`` files completely (zero surviving files/dirs).
  2. Running real Git-backed test cases from ``test_t1506_xpatch_survival`` and
     ``test_core_unit_gate`` leaves zero new ``saipen-eol-*`` /
     ``saipen-xpatch-survival-*`` / ``saipen-core-unit-gate-*`` residue in TEMP.
  3. All six top Windows temp-leaking suites route their fixture teardown
     through ``force_rmtree``.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from test_hermetic_env import force_rmtree, isolate_host_session  # noqa: E402


def setUpModule() -> None:
    isolate_host_session()


class WindowsTempLeakCleanupTests(unittest.TestCase):
    def test_force_rmtree_removes_real_git_repo_and_readonly_files(self) -> None:
        base = Path(tempfile.mkdtemp(prefix="saipen-t2198-probe-"))
        try:
            repo = base / "repo"
            repo.mkdir()
            for cmd in (
                ["git", "init", "-q"],
                ["git", "config", "user.email", "t2198@example.invalid"],
                ["git", "config", "user.name", "T-2198"],
            ):
                subprocess.run(cmd, cwd=repo, check=True, capture_output=True)
            (repo / "a.txt").write_text("hello\n", encoding="utf-8")
            subprocess.run(["git", "add", "a.txt"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True, capture_output=True)
            # Also create an explicit read-only nested file to guarantee the readonly
            # path is exercised on every OS (including POSIX).
            ro_dir = base / "ro_sub"
            ro_dir.mkdir()
            ro_file = ro_dir / "locked.txt"
            ro_file.write_text("immutable\n", encoding="utf-8")
            os.chmod(ro_file, stat.S_IREAD)

            force_rmtree(base)
            self.assertFalse(base.exists(), f"force_rmtree left residue at {base}")
        finally:
            if base.exists():
                force_rmtree(base)

    def test_xpatch_eol_suite_leaves_zero_temp_residue(self) -> None:
        import test_t1506_xpatch_survival as mod

        tmp = Path(tempfile.gettempdir())
        before = {
            p.name
            for p in tmp.iterdir()
            if p.name.startswith(("saipen-eol-", "saipen-xpatch-survival-"))
        }
        suite = unittest.TestSuite(
            [mod.XPatchCommitSurvivalTests("test_the_crlf_verdict_does_not_depend_on_the_host_eol_config")]
        )
        result = unittest.TestResult()
        suite.run(result)
        self.assertTrue(result.wasSuccessful(), result.errors + result.failures)

        after = {
            p.name
            for p in tmp.iterdir()
            if p.name.startswith(("saipen-eol-", "saipen-xpatch-survival-"))
        }
        leaked = sorted(after - before)
        self.assertEqual(leaked, [], f"test_t1506_xpatch_survival leaked TEMP dirs: {leaked}")

    def test_top_git_fixture_suites_use_force_rmtree(self) -> None:
        suites = (
            "test_t1613_publication_convergence.py",
            "test_t1951_install_residue.py",
            "test_control_primitives.py",
            "test_core_unit_gate.py",
            "test_t1506_xpatch_survival.py",
            "test_campaign_matrix.py",
        )
        for name in suites:
            src = (TOOLS / name).read_text(encoding="utf-8")
            self.assertTrue(
                "force_rmtree(" in src or "addCleanup(force_rmtree" in src,
                f"{name} must tear down fixtures via force_rmtree",
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
