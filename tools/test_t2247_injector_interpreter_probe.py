"""T-2247: the POSIX injector resolves a Python that can actually run.

`command -v python3` is not proof of an interpreter. On Windows the Microsoft
Store App Execution Alias answers for `python3` (and often `python`) with a
stub that prints "Python was not found; run without arguments to install from
the Microsoft Store..." and exits, so the old path-only selection picked an
interpreter that cannot start and every later call failed with
"FATAL: adapter registry unreadable" (reproduced 2026-11-28: 33 family reds
in the injector/parity smokes came from this one line).

Contract proven here:

  * a `python3` that cannot answer a probe is skipped for a working `python`;
  * a working `python3` is still preferred over `python`;
  * no surface is written when no candidate answers.

Run standalone:
    python tools/test_t2247_injector_interpreter_probe.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
BASH = shutil.which("bash")
INJECT = ROOT / "bootstrap" / "inject.sh"
STORE_MESSAGE = (
    "Python was not found; run without arguments to install from the "
    "Microsoft Store, or disable this shortcut from Settings > Apps > "
    "Advanced app settings > App execution aliases."
)


def shim(path: Path, body: str) -> Path:
    """A runnable POSIX script at `path` (no extension: PATH lookup finds it)."""
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def stub(path: Path) -> Path:
    return shim(path, "#!/bin/sh\nprintf '%s\\n' " + repr(STORE_MESSAGE) + " >&2\nexit 1\n")


def marker(path: Path, name: str) -> Path:
    """A shim that runs the real interpreter and records that it was chosen."""
    target = sys.executable.replace("\\", "/")
    return shim(
        path,
        f'#!/bin/sh\nprintf "%s" "{name}" >> "$PROBE_MARKER"\nexec "{target}" "$@"\n',
    )


@unittest.skipUnless(BASH, "working bash runtime unavailable")
class InjectorInterpreterProbeTests(unittest.TestCase):
    def _fixture(self) -> tuple[tempfile.TemporaryDirectory, Path, Path]:
        tmp = tempfile.TemporaryDirectory()
        home = Path(tmp.name)
        (home / ".claude").mkdir()
        bin_dir = home / "bin"
        bin_dir.mkdir()
        return tmp, home, bin_dir

    def _run(self, home: Path, bin_dir: Path, marker_file: Path) -> subprocess.CompletedProcess:
        env = {
            **os.environ,
            "HOME": str(home).replace("\\", "/"),
            "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
            "PROBE_MARKER": str(marker_file).replace("\\", "/"),
        }
        env.pop("SAIPEN_PYTHON", None)
        return subprocess.run(
            [BASH, str(INJECT), "--adapter", "claude"],
            capture_output=True,
            text=True,
            env=env,
            timeout=300,
        )

    def test_a_store_alias_python3_is_skipped_for_a_working_python(self):
        tmp, home, bin_dir = self._fixture()
        self.addCleanup(tmp.cleanup)
        stub(bin_dir / "python3")
        marker(bin_dir / "python", "python\n")
        marker_file = home / "probe.log"
        proc = self._run(home, bin_dir, marker_file)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("Python was not found", proc.stdout + proc.stderr)
        used = set(marker_file.read_text(encoding="utf-8").split())
        self.assertEqual(used, {"python"})
        instructions = home / ".claude" / "CLAUDE.md"
        self.assertTrue(instructions.is_file(), proc.stdout)
        self.assertIn("SAIPEN:BEGIN", instructions.read_text(encoding="utf-8"))

    def test_a_working_python3_is_still_preferred(self):
        tmp, home, bin_dir = self._fixture()
        self.addCleanup(tmp.cleanup)
        marker(bin_dir / "python3", "python3\n")
        marker(bin_dir / "python", "python\n")
        marker_file = home / "probe.log"
        proc = self._run(home, bin_dir, marker_file)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        used = set(marker_file.read_text(encoding="utf-8").split())
        self.assertEqual(used, {"python3"})

    def test_no_surface_is_written_when_no_candidate_answers(self):
        tmp, home, bin_dir = self._fixture()
        self.addCleanup(tmp.cleanup)
        stub(bin_dir / "python3")
        stub(bin_dir / "python")
        marker_file = home / "probe.log"
        proc = self._run(home, bin_dir, marker_file)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("FATAL", proc.stdout + proc.stderr)
        self.assertIn("Python", proc.stdout + proc.stderr)
        self.assertFalse((home / ".claude" / "CLAUDE.md").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
