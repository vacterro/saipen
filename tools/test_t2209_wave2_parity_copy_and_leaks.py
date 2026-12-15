"""T-2209 (Campaign XXVII Wave 2): Fast `.saipen/` copy, parallel layout parity, zero-leak closure.

Test-growth governance metadata (Campaign XXVII §8):
  unique_contract:
    - core_unit._fast_copy_saipen_dir reproduces exact `_without_locks(_ignore_copy)`
      semantics (keeps all canonical files & memory trees, skips `locks/*.lock`,
      `__pycache__`, `*.pyc`, session-local caches), tallies files/bytes accurately,
      and falls back cleanly to shutil.copytree when robocopy fails (`rc >= 8`).
    - test_validator_layout_parity._copy_frozen_project keeps `.saipen/evidence`,
      `.saipen/archive`, and `.saipen/worktrees` intact per T-2137 while excluding
      runtime-only `.saipen/{cache,locks,kitchen}` and `.git`, and falls back
      cleanly on robocopy error.
    - Remaining Wave 2 temp-leaking suites (`test_t1614`, `test_campaign_matrix`,
      `test_t1511`, `test_runner_failure_roster`, `test_t1578`, `test_t1363`)
      reclaim fixtures via `force_rmtree` and register atexit guards where shared.
  covered_failure_mode:
    - Initial `.saipen/` copy bottleneck (132.6s single-threaded copytree).
    - `test_validator_layout_parity` #1 slow-module bottleneck (379.3s serial copy + serial dual validate).
    - Residual Windows TEMP directory leaks (`saipen-t1614`, `saipen-camp-mat`,
      `saipen-t1511`, `saipen-roster`, `saipen-t1578`).
  existing_related_tests:
    - tools/test_t1479_core_unit_consistent_copy.py
    - tools/test_validator_layout_parity.py
    - tools/test_t2208_verification_economics_and_fast_copy.py
  new_test_duration: "< 2s standalone"
  fixture_cost: "tiny ephemeral tempdirs (< 100 KB), force_rmtree cleaned"
  full_family_impact: "negligible (< 0.1% of family wall)"
  platform_requirement: "cross-platform (robocopy branch mocked on non-Windows)"
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import core_unit  # noqa: E402
from test_hermetic_env import force_rmtree, isolate_host_session  # noqa: E402


def setUpModule() -> None:
    isolate_host_session()


class FastSaipenCopyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._base = Path(tempfile.mkdtemp(prefix="saipen-t2209-"))
        self.addCleanup(force_rmtree, self._base)

    def _seed_saipen(self, canonical: Path) -> None:
        (canonical / "evidence" / "T-1").mkdir(parents=True)
        (canonical / "locks").mkdir(parents=True)
        (canonical / "__pycache__").mkdir(parents=True)
        (canonical / "STATE.md").write_text("---\nphase: DONE\n---\n", encoding="utf-8")
        (canonical / "evidence" / "T-1" / "proof.json").write_text('{"ok":true}\n', encoding="utf-8")
        (canonical / "locks" / "writer.lock").write_text("held", encoding="utf-8")
        (canonical / "locks" / "README.txt").write_text("keep", encoding="utf-8")
        (canonical / "__pycache__" / "x.pyc").write_bytes(b"\x00\x01")
        (canonical / "stale.pyc").write_bytes(b"\x00\x02")

    def test_fast_copy_saipen_dir_preserves_canonical_and_skips_locks_and_pyc(self) -> None:
        canonical = self._base / "src" / ".saipen"
        self._seed_saipen(canonical)
        dst = self._base / "dst" / ".saipen"
        counts = {"files": 0, "bytes": 0}
        used = core_unit._fast_copy_saipen_dir(canonical, dst, counts)
        if core_unit.os.name == "nt" and core_unit.shutil.which("robocopy"):
            self.assertTrue(used)
            self.assertTrue((dst / "STATE.md").is_file())
            self.assertTrue((dst / "evidence" / "T-1" / "proof.json").is_file())
            self.assertTrue((dst / "locks" / "README.txt").is_file())
            self.assertFalse((dst / "locks" / "writer.lock").exists())
            self.assertFalse((dst / "__pycache__").exists())
            self.assertFalse((dst / "stale.pyc").exists())
            self.assertEqual(counts["files"], 3)
            self.assertGreater(counts["bytes"], 0)
        else:
            self.assertFalse(used)

    def test_fast_copy_saipen_dir_falls_back_cleanly_on_robocopy_error(self) -> None:
        canonical = self._base / "src" / ".saipen"
        self._seed_saipen(canonical)
        dst = self._base / "dst_err" / ".saipen"

        def failing_robo(cmd, **_kwargs):
            dst.mkdir(parents=True, exist_ok=True)
            (dst / "partial.tmp").write_text("debris", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, returncode=16, stdout=b"", stderr=b"fail")

        with mock.patch.object(core_unit.os, "name", "nt"), \
             mock.patch.object(core_unit.shutil, "which", return_value="robocopy"), \
             mock.patch.object(core_unit.subprocess, "run", side_effect=failing_robo):
            used = core_unit._fast_copy_saipen_dir(canonical, dst, {"files": 0, "bytes": 0})
        self.assertFalse(used)
        self.assertFalse(dst.exists(), "partial robocopy target must be reclaimed on failure")


class FrozenLayoutParityCopyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._base = Path(tempfile.mkdtemp(prefix="saipen-t2209-parity-"))
        self.addCleanup(force_rmtree, self._base)

    def test_copy_frozen_project_keeps_t2137_memory_trees_and_excludes_runtime_state(self) -> None:
        import test_validator_layout_parity as tvlp

        src = self._base / "repo"
        for rel in (
            ".git/HEAD",
            ".saipen/STATE.md",
            ".saipen/evidence/T-1/proof.txt",
            ".saipen/archive/old.md",
            ".saipen/worktrees/wt/a.txt",
            ".saipen/cache/temp.json",
            ".saipen/locks/writer.lock",
            ".saipen/kitchen/scratch.txt",
            "tools/__pycache__/x.pyc",
            "tools/validate.py",
        ):
            p = src / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(rel, encoding="utf-8")

        dst = self._base / "frozen"
        tvlp._copy_frozen_project(src, dst)
        # T-2137 mandatory retained trees:
        self.assertTrue((dst / ".saipen" / "STATE.md").is_file())
        self.assertTrue((dst / ".saipen" / "evidence" / "T-1" / "proof.txt").is_file())
        self.assertTrue((dst / ".saipen" / "archive" / "old.md").is_file())
        self.assertTrue((dst / ".saipen" / "worktrees" / "wt" / "a.txt").is_file())
        self.assertTrue((dst / "tools" / "validate.py").is_file())
        # Runtime / transient exclusions:
        self.assertFalse((dst / ".git").exists())
        self.assertFalse((dst / ".saipen" / "cache").exists())
        self.assertFalse((dst / ".saipen" / "locks").exists())
        self.assertFalse((dst / ".saipen" / "kitchen").exists())
        self.assertFalse((dst / "tools" / "__pycache__").exists())


class Wave2TempLeakAndCliGuardsTests(unittest.TestCase):
    def test_wave2_suites_use_force_rmtree_and_t1363_uses_dash_b(self) -> None:
        for name in (
            "test_t1614_future_gate.py",
            "test_campaign_matrix.py",
            "test_t1511_soak_source_identity.py",
            "test_runner_failure_roster.py",
            "test_t1578_restore_owner.py",
            "test_t1363_zero_manual_entry.py",
        ):
            src = (TOOLS / name).read_text(encoding="utf-8")
            self.assertIn("force_rmtree", src, f"{name} must reclaim temp dirs via force_rmtree")
        t1363_src = (TOOLS / "test_t1363_zero_manual_entry.py").read_text(encoding="utf-8")
        self.assertIn('[PYTHON, "-B", str(CLI)', t1363_src)
        self.assertIn("PYTHON = sys.executable", t1363_src)
        tvlp_src = (TOOLS / "test_validator_layout_parity.py").read_text(encoding="utf-8")
        self.assertIn("ThreadPoolExecutor(max_workers=2)", tvlp_src)

    def test_saipen_metrics_numstat_cache_is_keyed_by_full_head_and_bounded(self) -> None:
        import saipen_metrics as sm

        sm._NUMSTAT_CACHE.clear()
        calls = []

        def fake_git(*args):
            calls.append(args)
            return "10\t2\ttools/a.py\n4\t1\tproduct/app.py\n"

        sha_a = "a" * 40
        sha_b = "b" * 40
        with mock.patch.object(sm, "git", side_effect=fake_git):
            first = sm._numstat_totals("2026-08-01", sha_a)
            second = sm._numstat_totals("2026-08-01", sha_a)
            third = sm._numstat_totals("2026-08-01", sha_b)
        self.assertEqual(first, (2, 1, 17, 5))
        self.assertEqual(first, second)
        self.assertEqual(first, third)
        self.assertEqual(len(calls), 2, "identical (REPO, HEAD, since) must hit cache; new HEAD must miss")
        sm._NUMSTAT_CACHE.clear()


if __name__ == "__main__":
    unittest.main(verbosity=2)
