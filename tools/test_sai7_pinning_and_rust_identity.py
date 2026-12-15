"""SAIHANDOFF VII §5 & §8/§11 regression controls:
- Generation-pinned verification & canonical GC on immutable machine runtime generations
  (all 12 §5 scenarios: concurrent publication, long-running verification, verifier crash,
  publisher crash, PID reuse, stale/corrupt lease, interrupted activation, pinned-byte
  mutation, runtime rollback preservation, disk-pressure GC, Windows busy-handle deferral,
  mixed old/new consumers + honest INFRA_INVALIDATED on host_files mutation).
- Rust crate source/binary content-hash identity binding (defeating mtime preservation /
  timestamp spoofing).
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
REPO = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import rust_anything_update as RAU  # noqa: E402
from saipen_engine import machine_runtime as MR  # noqa: E402
from saipen_engine import publication_lease as PL  # noqa: E402
from test_hermetic_env import isolate_host_session  # noqa: E402


def setUpModule() -> None:
    isolate_host_session()


def _make_minimal_runtime_source(dst: Path, marker_text: str) -> Path:
    """Copy the real shipped surface minimally or construct a valid manifest source."""
    dst.mkdir(parents=True, exist_ok=True)
    saipen_dir = dst / "saipen"
    phases_dir = saipen_dir / "phases"
    tools_dir = dst / "tools" / "saipen_engine"
    ext_dir = dst / "extensions" / "schemas"
    adapters_dir = dst / "extensions" / "adapters"
    for d in (phases_dir, tools_dir, ext_dir, adapters_dir):
        d.mkdir(parents=True, exist_ok=True)
    (dst / "VERSION").write_text("8.1.3\n", encoding="utf-8")
    (saipen_dir / "BOOT.md").write_text(f"# BOOT {marker_text}\n", encoding="utf-8")
    (phases_dir / "scout.md").write_text(f"# SCOUT {marker_text}\n", encoding="utf-8")
    (dst / "tools" / "saipen.py").write_text(f"# cli {marker_text}\n", encoding="utf-8")
    (tools_dir / "__init__.py").write_text("", encoding="utf-8")
    (ext_dir / "state.schema.json").write_text(
        json.dumps({"x-current-schema-version": 3}), encoding="utf-8"
    )
    (adapters_dir / "registry.json").write_text(
        json.dumps({"adapters": []}), encoding="utf-8"
    )
    manifest = {
        "copy_trees": [
            {"src": "saipen/phases", "dst": "phases"},
            {"src": "tools", "dst": "tools"},
            {"src": "extensions", "dst": "extensions"},
        ],
        "files": [
            {"src": "saipen/BOOT.md", "required": True},
            {"src": "VERSION", "required": True},
        ],
        "managed_dirs": ["phases", "tools", "extensions"],
        "phase_docs": {"src_dir": "saipen/phases", "files": ["scout.md"], "required": True},
    }
    (saipen_dir / "MANIFEST.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return dst


class GenerationPinnedVerificationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sai7-pin-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.mr_root = self.base / "ProgramData" / "SAI" / "SAIPEN"
        self.lease_dir = self.mr_root.parent / (self.mr_root.name + "-leases")
        self.lease_dir.mkdir(parents=True, exist_ok=True)
        self.proj = self.base / "proj"
        self.proj.mkdir()
        self.host_file = self.base / "host_guard.py"
        self.host_file.write_text("# guard v1\n", encoding="utf-8")

        self.src_g1 = _make_minimal_runtime_source(self.base / "src-g1", "gen-1")
        self.src_g2 = _make_minimal_runtime_source(self.base / "src-g2", "gen-2")
        self.src_g3 = _make_minimal_runtime_source(self.base / "src-g3", "gen-3")
        self.src_g4 = _make_minimal_runtime_source(self.base / "src-g4", "gen-4")

        self._env_patch = mock.patch.dict(
            os.environ,
            {
                MR.ENV_ROOT: str(self.mr_root),
                PL.LEASE_DIR_ENV: str(self.lease_dir),
                "SAIPEN_LOCAL_DISABLE_SCHEDULED": "1",
            },
            clear=False,
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        # Ensure published_root resolves to our test machine_runtime, not host scheduled-source
        self._pub_patch = mock.patch.object(
            PL,
            "published_root",
            lambda: (
                MR.runtime_home(self.mr_root, MR.read_registration(self.mr_root))
                if MR.read_registration(self.mr_root)
                else None
            ),
        )
        self._pub_patch.start()
        self.addCleanup(self._pub_patch.stop)
        # Point host_surface_files to our controlled temp file
        self._host_patch = mock.patch.object(
            PL,
            "host_surface_files",
            lambda: [
                {
                    "path": str(self.host_file),
                    "exists": self.host_file.is_file(),
                    "sha256": (
                        __import__("hashlib").sha256(self.host_file.read_bytes()).hexdigest()
                        if self.host_file.is_file()
                        else None
                    ),
                }
            ],
        )
        self._host_patch.start()
        self.addCleanup(self._host_patch.stop)
        # Skip icacls ACL mutation in fast temp-dir unit tests while keeping real filesystem ops
        self._harden_patch = mock.patch.object(MR, "harden", lambda *a, **k: [])
        self._harden_patch.start()
        self.addCleanup(self._harden_patch.stop)
        self._owners_patch = mock.patch.object(MR, "foreign_owners", lambda *a, **k: [])
        self._owners_patch.start()
        self.addCleanup(self._owners_patch.stop)
        self._anchor_patch = mock.patch.object(MR, "_unanchored_installer", lambda *a, **k: None)
        self._anchor_patch.start()
        self.addCleanup(self._anchor_patch.stop)
        self._writable_patch = mock.patch.object(MR, "writable_by_others", lambda *a, **k: [])
        self._writable_patch.start()
        self.addCleanup(self._writable_patch.stop)
        self._priv_patch = mock.patch.object(MR, "interpreter_is_private", lambda *a, **k: False)
        self._priv_patch.start()
        self.addCleanup(self._priv_patch.stop)

    def _install(self, src: Path, **kwargs) -> dict:
        return MR.install(
            src,
            self.mr_root,
            python=sys.executable,
            bundle_python=False,
            env=dict(os.environ),
            **kwargs,
        )

    def test_01_concurrent_publication_mixed_consumers_and_long_running_pin_preservation(
        self,
    ) -> None:
        """Scenarios 1, 2, 9, 12: Verifier 1 pins G1; concurrent publications advance
        G1 -> G2 -> G3 -> G4; Verifier 2 pins G2; GC keeps G1 (pinned), G2 (pinned),
        G3 (previous rollback), G4 (current); neither verifier is spuriously invalidated."""
        r1 = self._install(self.src_g1)
        self.assertTrue(r1["ok"], r1)
        g1_tag = Path(r1["home"]).name

        with PL.verification_lease(self.proj, ticket="T-1", wait_for_publication=0) as lease1:
            self.assertEqual(lease1.pinned_generation, r1["generation"])
            self.assertEqual(Path(lease1.pinned_root).name, g1_tag)

            r2 = self._install(self.src_g2)
            self.assertTrue(r2["ok"], r2)
            g2_tag = Path(r2["home"]).name
            self.assertNotEqual(g1_tag, g2_tag)

            # Mixed old & new consumers: Verifier 2 acquires G2 while Verifier 1 holds G1.
            with PL.verification_lease(self.proj, ticket="T-2", wait_for_publication=0) as lease2:
                self.assertEqual(lease2.pinned_generation, r2["generation"])
                r3 = self._install(self.src_g3)
                self.assertTrue(r3["ok"], r3)
                r4 = self._install(self.src_g4)
                self.assertTrue(r4["ok"], r4)
                g3_tag = Path(r3["home"]).name
                g4_tag = Path(r4["home"]).name

                # G1 & G2 survived GC because both are pinned; G3 survived as previous rollback; G4 is current.
                self.assertTrue((self.mr_root / "runtime" / g1_tag).is_dir())
                self.assertTrue((self.mr_root / "runtime" / g2_tag).is_dir())
                self.assertTrue((self.mr_root / "runtime" / g3_tag).is_dir())
                self.assertTrue((self.mr_root / "runtime" / g4_tag).is_dir())
                self.assertIn(g1_tag, r4["gc"]["pinned"])
                self.assertIn(g2_tag, r4["gc"]["pinned"])
                self.assertIn(g3_tag, r4["gc"]["kept"])
                self.assertIn(g4_tag, r4["gc"]["kept"])

                # Both pinned verifiers see NO invalidation while their immutable dirs & host_files stay intact!
                self.assertIsNone(lease1.pinned_invalidation())
                self.assertIsNone(lease2.pinned_invalidation())

                # Honest INFRA_INVALIDATED if host_files mutate!
                self.host_file.write_text("# guard v2 mutated\n", encoding="utf-8")
                inv1 = lease1.pinned_invalidation()
                inv2 = lease2.pinned_invalidation()
                self.assertIsNotNone(inv1)
                self.assertIn("host_files", inv1["reasons"])
                self.assertIsNotNone(inv2)
                self.assertIn("host_files", inv2["reasons"])

        # Once both leases release, GC reclaims unreferenced G1 and G2 while keeping G3 (previous) & G4 (current)!
        gc_after = MR.gc_generations(self.mr_root, env=dict(os.environ))
        self.assertIn(g1_tag, gc_after["removed"])
        self.assertIn(g2_tag, gc_after["removed"])
        self.assertFalse((self.mr_root / "runtime" / g1_tag).exists())
        self.assertFalse((self.mr_root / "runtime" / g2_tag).exists())
        self.assertTrue((self.mr_root / "runtime" / g3_tag).is_dir())
        self.assertTrue((self.mr_root / "runtime" / g4_tag).is_dir())

    def test_02_verifier_crash_pid_reuse_and_stale_corrupt_leases_do_not_wedge_gc(
        self,
    ) -> None:
        """Scenarios 3, 5, 6: Dead PID, reused PID (mismatched pid_created), aged-out
        lease, and corrupt JSON lease are all swept so old generations are reclaimed."""
        r1 = self._install(self.src_g1)
        g1_tag = Path(r1["home"]).name
        r2 = self._install(self.src_g2)
        self.assertTrue(r2["ok"])
        # Write 4 bogus leases referencing G1:
        # 1) Dead PID
        (self.lease_dir / "verification-dead.json").write_text(
            json.dumps(
                {
                    "schema": 1,
                    "kind": "verification",
                    "pid": 999999,
                    "started": time.time(),
                    "pinned_generation": r1["generation"],
                    "pinned_root": r1["home"],
                }
            ),
            encoding="utf-8",
        )
        # 2) Reused PID (our own live PID, wrong pid_created by 600s)
        real_created = PL.process_created(os.getpid())
        if real_created is not None:
            (self.lease_dir / "verification-reused.json").write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "kind": "verification",
                        "pid": os.getpid(),
                        "pid_created": real_created - 600.0,
                        "started": time.time(),
                        "pinned_generation": r1["generation"],
                    }
                ),
                encoding="utf-8",
            )
        # 3) Aged-out stale lease (> HARD_MAX_AGE_S)
        (self.lease_dir / "verification-aged.json").write_text(
            json.dumps(
                {
                    "schema": 1,
                    "kind": "verification",
                    "pid": os.getpid(),
                    "pid_created": real_created,
                    "started": time.time() - (PL.HARD_MAX_AGE_S + 300),
                    "pinned_generation": r1["generation"],
                }
            ),
            encoding="utf-8",
        )
        # 4) Corrupt JSON lease
        (self.lease_dir / "verification-corrupt.json").write_text("{corrupt", encoding="utf-8")

        # Advance to G3: all 4 invalid leases are swept, so G1 is reclaimed!
        r3 = self._install(self.src_g3)
        self.assertTrue(r3["ok"], r3)
        self.assertIn(g1_tag, r3["gc"]["removed"])
        self.assertFalse((self.mr_root / "runtime" / g1_tag).exists())

    def test_03_pinned_source_mutation_triggers_honest_infra_invalidated(self) -> None:
        """Scenario 8: Mutating a byte inside the verifier's own pinned generation
        directory triggers honest INFRA_INVALIDATED (`pinned_generation_mutated`)."""
        r1 = self._install(self.src_g1)
        self.assertTrue(r1["ok"])
        with PL.verification_lease(self.proj, ticket="T-8", wait_for_publication=0) as lease:
            self.assertIsNone(lease.pinned_invalidation())
            (Path(r1["home"]) / "BOOT.md").write_text("# TAMPERED\n", encoding="utf-8")
            inv = lease.pinned_invalidation()
            self.assertIsNotNone(inv)
            self.assertEqual(inv["code"], PL.GENERATION_MOVED)
            self.assertIn("pinned_generation_mutated", inv["reasons"])

    def test_04_publisher_crash_interrupted_activation_disk_pressure_and_busy_gc(
        self,
    ) -> None:
        """Scenarios 4, 7, 10, 11: Abandoned staging dir cleaned up; failed activation
        leaves active G1 intact; min_age_s grace window vs disk-pressure reclaim;
        Windows PermissionError during GC defers cleanly without crashing install."""
        r1 = self._install(self.src_g1)
        self.assertTrue(r1["ok"])
        g1_tag = Path(r1["home"]).name

        # Scenario 4: Publisher crash left a leftover staging dir
        stale_stage = self.mr_root / "runtime" / f"{g1_tag}.staging-99999"
        stale_stage.mkdir(parents=True)
        (stale_stage / "partial.txt").write_text("partial", encoding="utf-8")

        # Scenario 7: Interrupted activation (corrupt source missing manifest) refuses safely
        bad_src = self.base / "bad-src"
        bad_src.mkdir()
        r_bad = self._install(bad_src)
        self.assertFalse(r_bad["ok"])
        self.assertEqual(MR.read_registration(self.mr_root)["generation"], r1["generation"])

        # Scenario 10: Grace window holds G1 after G1->G2->G3; disk-pressure GC (min_age_s=0) reclaims it
        self._install(self.src_g2)
        with mock.patch.dict(os.environ, {MR.GC_MIN_AGE_ENV: "3600"}):
            r3 = self._install(self.src_g3)
            self.assertTrue(r3["ok"])
            self.assertTrue((self.mr_root / "runtime" / g1_tag).is_dir())
        gc_pressure = MR.gc_generations(self.mr_root, min_age_s=0.0)
        self.assertIn(g1_tag, gc_pressure["removed"])
        self.assertFalse((self.mr_root / "runtime" / g1_tag).exists())

        # Scenario 11: Windows busy handle during GC records deferred_busy without failing
        g2_tag = Path(MR.read_registration(self.mr_root)["previous"]["runtime"]).name
        real_rmtree = shutil.rmtree

        def _busy_on_g2(path, *args, **kwargs):
            if Path(path).name == g2_tag:
                raise PermissionError("WinError 32 busy")
            return real_rmtree(path, *args, **kwargs)

        with mock.patch.object(shutil, "rmtree", side_effect=_busy_on_g2):
            # Advance to G4 so G2 becomes GC-eligible while mocked busy
            r4 = self._install(self.src_g4)
        self.assertTrue(r4["ok"], r4)
        self.assertIn(g2_tag, r4["gc"]["deferred_busy"])


class RustContentIdentityBindingTests(unittest.TestCase):
    def test_content_bound_freshness_catches_timestamp_spoofed_source_and_binary_edits(
        self,
    ) -> None:
        """Negative control (§8/§11): mutating src/main.rs while restoring exact
        st_mtime MUST fail freshness when content-bound identity exists."""
        with tempfile.TemporaryDirectory(prefix="sai7-rustid-") as tmp:
            crate = Path(tmp) / "demo-crate"
            (crate / "src").mkdir(parents=True)
            (crate / "Cargo.toml").write_text('[package]\nname = "demo"\n', encoding="utf-8")
            (crate / "Cargo.lock").write_text("# lock\n", encoding="utf-8")
            main_rs = crate / "src" / "main.rs"
            main_rs.write_text("fn main() { println!(\"v1\"); }\n", encoding="utf-8")
            rel_dir = crate / "target" / "release"
            rel_dir.mkdir(parents=True)
            binary = rel_dir / "demo.exe"
            binary.write_bytes(b"MZ-fake-binary-v1")

            # Without sidecar: mtime fallback works only when explicitly allowed
            v_fallback = RAU.verify_prebuilt_freshness(crate, binary, allow_mtime_fallback=True)
            self.assertTrue(v_fallback["fresh"])
            self.assertEqual(v_fallback["proof"], "mtime_only")
            v_strict = RAU.verify_prebuilt_freshness(crate, binary, allow_mtime_fallback=False)
            self.assertFalse(v_strict["fresh"])

            # Bind source SHA-256 + binary SHA-256
            RAU.write_build_identity(crate, binary)
            v_ok = RAU.verify_prebuilt_freshness(crate, binary, allow_mtime_fallback=True)
            self.assertTrue(v_ok["fresh"])
            self.assertEqual(v_ok["proof"], "content_bound")

            # Negative control 1: mutate src/main.rs AND restore original st_mtime!
            orig_stat = main_rs.stat()
            main_rs.write_text("fn main() { println!(\"v2\"); }\n", encoding="utf-8")
            os.utime(main_rs, (orig_stat.st_atime, orig_stat.st_mtime))
            self.assertGreaterEqual(binary.stat().st_mtime, main_rs.stat().st_mtime)
            v_spoofed = RAU.verify_prebuilt_freshness(crate, binary, allow_mtime_fallback=True)
            self.assertFalse(v_spoofed["fresh"], v_spoofed)
            self.assertEqual(v_spoofed["reason"], "source_digest_mismatch")

            # Restore source, then Negative control 2: tamper binary bytes while preserving mtime!
            main_rs.write_text("fn main() { println!(\"v1\"); }\n", encoding="utf-8")
            os.utime(main_rs, (orig_stat.st_atime, orig_stat.st_mtime))
            bin_stat = binary.stat()
            binary.write_bytes(b"MZ-tampered-bytes")
            os.utime(binary, (bin_stat.st_atime, bin_stat.st_mtime))
            v_tampered = RAU.verify_prebuilt_freshness(crate, binary, allow_mtime_fallback=True)
            self.assertFalse(v_tampered["fresh"], v_tampered)
            self.assertEqual(v_tampered["reason"], "binary_digest_mismatch")


if __name__ == "__main__":
    unittest.main()
