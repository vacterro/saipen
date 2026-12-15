"""T-2208 (Campaign XXVII): Verification economics, fast shard copy, and zero-leak contracts.

Test-growth governance metadata (Campaign XXVII §8):
  unique_contract:
    - core_unit._copy_shard_tree preserves cryptographic tree_fingerprint parity
      across both shutil.copytree and Windows robocopy /MT paths, and falls back
      cleanly on robocopy failure (rc >= 8 or OSError).
    - test_metrics_acceptance._saipen_digest_map detects 1-byte mutation/add/delete
      via streaming SHA-256 without loading multi-GB .saipen bytes into RAM.
    - bootstrap/schedule-run.ps1 avoids slow Expand-Archive progress stalls and
      legacy powershell.exe downgrade; bootstrap/inject.ps1 resolves Python via
      Get-PythonBin for hook_installer adapters.
    - Top Windows temp-leaking test suites route teardown through force_rmtree.
    - tools/sandbox_scope.json parses fail-closed and covers all newly verified
      slim modules; tools/saipen_engine/verification_impact.plan escalates
      boundary/unknown changes conservatively to FULL.
  covered_failure_mode:
    - Host commit-limit exhaustion (0xC000012D) from multi-GB RAM spikes in tests.
    - Focused verification infra timeout (>300s) from undeclared slim modules.
    - Windows shard-copy bottleneck (297s+) and robocopy partial-copy corruption.
    - Legacy PowerShell 5.1 / Expand-Archive / bare-python hook_installer defects.
    - Uncleaned TEMP directories leaking across Windows full-family runs.
  existing_related_tests:
    - tools/test_t1472_core_unit_shards.py
    - tools/test_t1889_sandbox_scope.py
    - tools/test_t2198_windows_temp_leak_cleanup.py
    - tools/test_metrics_acceptance.py
    - tools/test_t1613_publication_convergence.py
  new_test_duration: "< 2s standalone"
  fixture_cost: "tiny ephemeral tempdirs (< 100 KB), force_rmtree cleaned"
  full_family_impact: "negligible (< 0.1% of family wall)"
  platform_requirement: "cross-platform (robocopy branch mocked on non-Windows)"
"""

from __future__ import annotations

import inspect
import os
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

from saipen_engine import core_unit, sandbox_scope, verification_impact  # noqa: E402
from test_hermetic_env import force_rmtree, isolate_host_session  # noqa: E402


def setUpModule() -> None:
    isolate_host_session()


class FastShardCopyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._base = Path(tempfile.mkdtemp(prefix="saipen-t2208-"))
        self.addCleanup(force_rmtree, self._base)

    def _seed_tree(self, root: Path) -> None:
        (root / "tools").mkdir(parents=True)
        (root / "saipen").mkdir(parents=True)
        (root / "empty_dir").mkdir()
        (root / "tools" / "a.py").write_text("x = 1\n", encoding="utf-8")
        (root / "saipen" / "CORE.md").write_text("# core\n", encoding="utf-8")

    def test_copy_shard_tree_matches_fingerprint_small_and_large_paths(self) -> None:
        src = self._base / "src"
        self._seed_tree(src)
        expected = core_unit.tree_fingerprint(src)

        dst_small = self._base / "dst_small"
        core_unit._copy_shard_tree(src, dst_small, total_files=3)
        self.assertEqual(core_unit.tree_fingerprint(dst_small), expected)
        self.assertTrue((dst_small / "empty_dir").is_dir())

        # Exercise the large-tree path (robocopy on Windows, shutil elsewhere)
        dst_large = self._base / "dst_large"
        core_unit._copy_shard_tree(src, dst_large, total_files=core_unit._ROBOCOPY_MIN_FILES)
        self.assertEqual(core_unit.tree_fingerprint(dst_large), expected)
        self.assertTrue((dst_large / "empty_dir").is_dir())

    def test_copy_shard_tree_falls_back_cleanly_when_robocopy_fails(self) -> None:
        src = self._base / "src"
        self._seed_tree(src)
        expected = core_unit.tree_fingerprint(src)
        dst = self._base / "dst_fallback"

        def failing_robo(cmd, **_kwargs):
            # Simulate robocopy leaving partial debris and exiting rc=16 (fatal)
            dst.mkdir(parents=True, exist_ok=True)
            (dst / "partial.tmp").write_text("debris", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, returncode=16, stdout=b"", stderr=b"err")

        with mock.patch.object(core_unit.os, "name", "nt"), \
             mock.patch.object(core_unit.shutil, "which", return_value="robocopy"), \
             mock.patch.object(core_unit.subprocess, "run", side_effect=failing_robo):
            core_unit._copy_shard_tree(src, dst, total_files=core_unit._ROBOCOPY_MIN_FILES)

        self.assertEqual(core_unit.tree_fingerprint(dst), expected)
        self.assertFalse((dst / "partial.tmp").exists(), "partial robocopy debris survived fallback")


class StreamingDigestAndRuntimePerfTests(unittest.TestCase):
    def setUp(self) -> None:
        self._base = Path(tempfile.mkdtemp(prefix="saipen-t2208-digest-"))
        self.addCleanup(force_rmtree, self._base)

    def test_streaming_saipen_digest_map_detects_single_byte_mutation_add_and_delete(self) -> None:
        import test_metrics_acceptance as tma

        # Anti-regression: the observational test must never load whole `.saipen/` into RAM
        src = inspect.getsource(tma.ObservationalTests.test_a_full_run_writes_nothing_under_saipen)
        self.assertNotIn("read_bytes()", src)

        saipen = self._base / ".saipen"
        (saipen / "sub").mkdir(parents=True)
        f1 = saipen / "STATE.md"
        f2 = saipen / "sub" / "rec.json"
        f1.write_text("hello\n", encoding="utf-8")
        f2.write_bytes(b"\x00\x01\x02\x03")

        d0 = tma._saipen_digest_map(saipen)
        self.assertEqual(set(d0.keys()), {"STATE.md", "sub/rec.json"})
        self.assertEqual(d0, tma._saipen_digest_map(saipen))

        # 1-byte same-length mutation MUST change digest
        f2.write_bytes(b"\x00\x01\x02\x04")
        d1 = tma._saipen_digest_map(saipen)
        self.assertNotEqual(d0, d1)

        # Added file MUST change map
        extra = saipen / "extra.tmp"
        extra.write_text("x", encoding="utf-8")
        d2 = tma._saipen_digest_map(saipen)
        self.assertNotEqual(d1, d2)

        # Deleted file MUST change map
        extra.unlink()
        self.assertEqual(tma._saipen_digest_map(saipen), d1)

    def test_scheduled_publisher_and_injector_perf_and_python_resolution_guards(self) -> None:
        sched = (ROOT / "bootstrap" / "schedule-run.ps1").read_text(encoding="utf-8")
        self.assertIn('$ProgressPreference = "SilentlyContinue"', sched)
        self.assertIn("ZipFile]::ExtractToDirectory", sched)
        self.assertNotIn("Expand-Archive ", sched)
        self.assertNotIn("& powershell -NoProfile", sched)

        inj = (ROOT / "bootstrap" / "inject.ps1").read_text(encoding="utf-8")
        self.assertNotIn("& python $installer", inj)
        self.assertIn("& $pythonBin $installer", inj)

    def test_wave_xxvii_temp_leak_suites_use_force_rmtree(self) -> None:
        hardened = (
            "test_t1612_accidental_success_reproduction.py",
            "test_t1614_future_gate.py",
            "test_t1454_distribution_blocker.py",
            "test_campaign_production_gates.py",
            "test_core_ownership_routing.py",
            "test_orchestration_repair.py",
        )
        for name in hardened:
            src = (TOOLS / name).read_text(encoding="utf-8")
            self.assertTrue(
                "force_rmtree(" in src or "addCleanup(force_rmtree" in src,
                f"{name} must reclaim temp fixtures via force_rmtree",
            )


class SandboxScopeAndImpactGovernanceTests(unittest.TestCase):
    def test_newly_verified_slim_modules_resolve_as_declared_source_only(self) -> None:
        sample = [
            "test_campaign22_antigravity_authority.py",
            "test_t2174_audapack_content_scan.py",
            "test_t2198_windows_temp_leak_cleanup.py",
            "test_t2200_dispatch_and_worker_bounds.py",
            "test_t2206_http_ssrf_and_wait_bounds.py",
            "test_t2207_core_tools_subprocess_bounds.py",
        ]
        resolved = sandbox_scope.resolve(ROOT, sample)
        self.assertEqual(resolved["mode"], sandbox_scope.DECLARED, resolved)
        self.assertEqual(resolved["trees"], [])
        self.assertEqual(resolved["undeclared"], [])

    def test_impact_planner_conservatively_escalates_core_boundary_changes_to_full(self) -> None:
        # Campaign XXVII §5: unknown or verification-boundary edits MUST escalate to FULL.
        plan = verification_impact.plan(ROOT, ["tools/saipen_engine/core_unit.py"])
        self.assertEqual(plan["tier"], "FULL")
        self.assertTrue(plan["escalation_reasons"])
        self.assertIn("FULL unit family", plan["escalation_requirements"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
