"""T-2271 narrowed sandbox keeps the host guards its real controls execute."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import core_unit, sandbox_scope  # noqa: E402
from saipen_engine.test_runner import _ignore_copy  # noqa: E402

TARGET = "tools.test_t2271_goal_budget_toggle.HostAdapterPolicyTests.test_guard_reads_the_consumer_project_policy"
GUARD = Path("extensions/adapters/zaicode/saipen-guard.py")


class NarrowedScopeTests(unittest.TestCase):
    def test_required_host_guard_has_a_known_good_and_a_removal_red_control(self):
        scope = sandbox_scope.resolve(ROOT, ["test_t2271_goal_budget_toggle.py"])
        self.assertEqual(scope["mode"], sandbox_scope.DECLARED)
        self.assertEqual(scope["trees"], [])
        with tempfile.TemporaryDirectory(prefix="t2271-scope-") as temporary:
            sandbox = Path(temporary) / "project"
            core_unit.copy_tree_consistent(ROOT, sandbox, _ignore_copy, scope=scope)
            env = {
                key: value for key, value in os.environ.items()
                if not key.startswith("SAIPEN_") and key not in {"SAIMAIL_WORKSPACE", "ZAICODE_HOME"}
            }
            command = [sys.executable, "-B", "-m", "unittest", TARGET, "-v"]
            good = subprocess.run(
                command, cwd=sandbox, env=env, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=90,
            )
            self.assertEqual(good.returncode, 0, good.stdout + good.stderr)
            (sandbox / GUARD).unlink()
            red = subprocess.run(
                command, cwd=sandbox, env=env, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=90,
            )
            self.assertNotEqual(red.returncode, 0, red.stdout + red.stderr)
            self.assertIn(GUARD.name, red.stdout + red.stderr)


if __name__ == "__main__":
    unittest.main()
