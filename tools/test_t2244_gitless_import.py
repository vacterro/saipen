"""T-2244 regression: the object-store module imports on a host WITHOUT git.

The subject's own docstring says skipping is honest where no git object store
exists. The defect was that a MISSING git executable made its import raise, so
unittest discovery reported `_FailedTest` and the declared family's cheap
admission refused the whole suite before one test ran (measured 2026-11-28).

This module is the oracle for T-2244: it imports the subject in a child whose
PATH contains no git executable (verified inside the child, not inferred) and
requires that import to succeed. Run standalone:

    python tools/test_t2244_gitless_import.py
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SUBJECT = Path(__file__).resolve().parent / "test_t1888_object_store.py"


class GitLessImport(unittest.TestCase):
    def test_the_object_store_module_imports_without_a_git_executable(self):
        bare = tempfile.mkdtemp(prefix="no-git-")
        env = {**os.environ, "PATH": bare}
        probe = subprocess.run(
            [
                sys.executable,
                "-c",
                "import subprocess;subprocess.run(['git','--version'],check=True,"
                "capture_output=True)",
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(probe.returncode, 0, "the child PATH still resolves git")
        imported = subprocess.run(
            [sys.executable, "-c", "import test_t1888_object_store"],
            cwd=str(SUBJECT.parent),
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(
            imported.returncode,
            0,
            "importing the module without git failed:\n" + imported.stderr[-1200:],
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
