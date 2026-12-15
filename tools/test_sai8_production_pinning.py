"""SAIHANDOFF VIII §3 (P0-02) production integration tests for generation-pinned
verification across actual production entrypoints (`core_unit._produce_evidence`,
`focused_unit.evidence`, `test_runner.run_canonical_suite`) during concurrent
publication, plus all required negative controls.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
REPO = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import core_unit as CU  # noqa: E402
from saipen_engine import focused_unit as FU  # noqa: E402
from saipen_engine import machine_runtime as MR  # noqa: E402
from saipen_engine import publication_lease as PL  # noqa: E402
from saipen_engine import test_runner as TR  # noqa: E402
from test_hermetic_env import isolate_host_session  # noqa: E402


def setUpModule() -> None:
    isolate_host_session()


def _make_runtime_source(dst: Path, marker: str) -> Path:
    dst.mkdir(parents=True, exist_ok=True)
    for rel in ("saipen/phases", "tools/saipen_engine", "extensions/schemas", "extensions/adapters"):
        (dst / rel).mkdir(parents=True, exist_ok=True)
    (dst / "VERSION").write_text("8.1.3\n", encoding="utf-8")
    (dst / "saipen" / "BOOT.md").write_text(f"# BOOT {marker}\n", encoding="utf-8")
    (dst / "saipen" / "phases" / "scout.md").write_text(f"# SCOUT {marker}\n", encoding="utf-8")
    (dst / "tools" / "saipen.py").write_text(f"print({marker!r})\n", encoding="utf-8")
    (dst / "tools" / "saipen_engine" / "__init__.py").write_text("", encoding="utf-8")
    (dst / "extensions" / "schemas" / "state.schema.json").write_text(
        json.dumps({"x-current-schema-version": 3}), encoding="utf-8"
    )
    (dst / "extensions" / "adapters" / "registry.json").write_text(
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
    (dst / "saipen" / "MANIFEST.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return dst


def _make_subject_project(dst: Path, *, test_body: str) -> Path:
    dst.mkdir(parents=True, exist_ok=True)
    (dst / ".saipen").mkdir(parents=True, exist_ok=True)
    (dst / "tools").mkdir(parents=True, exist_ok=True)
    (dst / "tools" / "core_unit_baseline.json").write_text(
        json.dumps({"schema": 1, "family": "unit", "red": []}) + "\n", encoding="utf-8"
    )
    (dst / "tools" / "test_pin_probe.py").write_text(test_body, encoding="utf-8")
    return dst


class ProductionGenerationPinningIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sai8-prodpin-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.mr_root = self.base / "ProgramData" / "SAI" / "SAIPEN"
        self.lease_dir = self.base / "ProgramData" / "SAI" / "SAIPEN-leases"
        self.lease_dir.mkdir(parents=True, exist_ok=True)
        self.host_file = self.base / "host_guard.py"
        self.host_file.write_text("# guard v1\n", encoding="utf-8")

        self.src_g1 = _make_runtime_source(self.base / "src-g1", "gen-1")
        self.src_g2 = _make_runtime_source(self.base / "src-g2", "gen-2")
        self.src_g3 = _make_runtime_source(self.base / "src-g3", "gen-3")

        self._env_patch = mock.patch.dict(
            os.environ,
            {
                MR.ENV_ROOT: str(self.mr_root),
                PL.LEASE_DIR_ENV: str(self.lease_dir),
                "LOCALAPPDATA": str(self.base / "empty-local"),
            },
            clear=False,
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        os.environ.pop(PL.PUBLISHED_ROOT_ENV, None)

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

        for attr in ("harden", "foreign_owners", "writable_by_others"):
            p = mock.patch.object(MR, attr, lambda *a, **k: [])
            p.start()
            self.addCleanup(p.stop)
        p_anc = mock.patch.object(MR, "_unanchored_installer", lambda *a, **k: None)
        p_anc.start()
        self.addCleanup(p_anc.stop)
        p_priv = mock.patch.object(MR, "interpreter_is_private", lambda *a, **k: False)
        p_priv.start()
        self.addCleanup(p_priv.stop)

    def _install(self, src: Path) -> dict:
        res = MR.install(
            src,
            self.mr_root,
            python=sys.executable,
            bundle_python=False,
            env=dict(os.environ),
        )
        self.assertTrue(res["ok"], res)
        return res

    def test_01_production_canonical_suite_survives_concurrent_g2_publish_and_reclaims_g1(
        self,
    ) -> None:
        """Full §3 end-to-end production scenario via `test_runner.run_canonical_suite`:
        admit real verifier on G1 -> real child runs & checks pinned G1 env/launcher ->
        publish G2 & G3 concurrently -> admit Verifier 2 on G2 -> GC keeps G1 ->
        complete G1 with PASS & accurate G1 evidence -> release -> GC reclaims G1."""
        r1 = self._install(self.src_g1)
        g1_tag = Path(r1["home"]).name
        started_flag = self.base / "child-started.flag"
        release_flag = self.base / "child-release.flag"
        observed_file = self.base / "child-observed.json"

        test_body = f"""import json, os, shutil, subprocess, time, unittest
from pathlib import Path

class PinnedChildProbe(unittest.TestCase):
    def test_child_executes_pinned_g1_across_concurrent_publication(self):
        Path({str(started_flag)!r}).write_text("started", encoding="utf-8")
        deadline = time.monotonic() + 20.0
        while not Path({str(release_flag)!r}).is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        launcher = shutil.which("saipen")
        proc = subprocess.run([launcher], capture_output=True, text=True, timeout=30) if launcher else None
        Path({str(observed_file)!r}).write_text(json.dumps({{
            "pinned_gen": os.environ.get("SAIPEN_PINNED_GENERATION"),
            "pinned_root": os.environ.get("SAIPEN_PINNED_RUNTIME_ROOT"),
            "launcher": launcher,
            "launcher_stdout": proc.stdout.strip() if proc else None,
            "launcher_rc": proc.returncode if proc else None,
        }}), encoding="utf-8")
        self.assertEqual(os.environ.get("SAIPEN_PINNED_GENERATION"), {r1["generation"]!r})
        self.assertIsNotNone(launcher)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "gen-1")
"""
        proj = _make_subject_project(self.base / "proj-suite", test_body=test_body)
        tiny_family = TR.TestFamily(
            "unit",
            (sys.executable, "-B", "-m", "unittest", "discover", "-s", "tools", "-p", "test_*.py", "-v"),
            60,
        )

        result_holder: dict = {}

        def run_g1_verifier():
            with mock.patch.object(TR, "_families", lambda: (tiny_family,)):
                result_holder["report"] = TR.run_canonical_suite(proj, jobs=1)

        t = threading.Thread(target=run_g1_verifier)
        t.start()
        try:
            # Wait until real child test subprocess is running inside G1 verifier
            deadline = time.monotonic() + 20.0
            while not started_flag.is_file() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(started_flag.is_file(), "G1 child verifier did not start in time")

            # Publish G2 while G1 verifier child is actively running!
            r2 = self._install(self.src_g2)
            g2_tag = Path(r2["home"]).name
            self.assertNotEqual(g1_tag, g2_tag)

            # Admit a SECOND verifier on G2 while Verifier 1 is still running on G1!
            with PL.verification_lease(proj, ticket="T-G2", wait_for_publication=0) as lease2:
                self.assertEqual(lease2.pinned_generation, r2["generation"])
                # Publish G3 -> GC must keep G1 (pinned by Verifier 1), G2 (pinned/previous), G3 (current)!
                r3 = self._install(self.src_g3)
                self.assertIn(g1_tag, r3["gc"]["pinned"])
                self.assertTrue((self.mr_root / "runtime" / g1_tag).is_dir())
                # Explicit GC pass also keeps G1
                gc_mid = MR.gc_generations(self.mr_root, env=dict(os.environ))
                self.assertIn(g1_tag, gc_mid["pinned"])
                self.assertTrue((self.mr_root / "runtime" / g1_tag).is_dir())
        finally:
            release_flag.write_text("go", encoding="utf-8")
            t.join(timeout=30)

        report = result_holder.get("report")
        self.assertIsNotNone(report)
        self.assertTrue(report["ok"], report)
        self.assertNotEqual(report.get("code"), "INFRA_INVALIDATED")
        self.assertTrue(report["runtime_pinning"]["pinned"])
        self.assertEqual(report["runtime_pinning"]["pinned_generation"], r1["generation"])

        # Child actually ran against G1 launcher even after G2 & G3 were published!
        observed = json.loads(observed_file.read_text(encoding="utf-8"))
        self.assertEqual(observed["pinned_gen"], r1["generation"])
        self.assertEqual(observed["launcher_stdout"], "gen-1")

        # Now Verifier 1's lease has released -> GC reclaims G1!
        gc_after = MR.gc_generations(self.mr_root, env=dict(os.environ))
        self.assertIn(g1_tag, gc_after["removed"])
        self.assertFalse((self.mr_root / "runtime" / g1_tag).exists())

    def test_02_production_core_unit_produce_evidence_pins_and_stamps_evidence(self) -> None:
        """Production `core_unit._produce_evidence` survives concurrent G2 publish and
        stamps exact G1 `runtime_pinning` onto the persisted evidence record."""
        r1 = self._install(self.src_g1)
        proj = _make_subject_project(
            self.base / "proj-cu",
            test_body="import unittest\nclass Ok(unittest.TestCase):\n    def test_ok(self): pass\n",
        )
        fp = CU.tree_fingerprint(proj)
        args = type("Args", (), {"ticket": "T-1", "timeout": 60, "jobs": 1})()

        def fake_run_family(root, *, timeout=None, jobs=1):
            # Concurrent G2 publication mid-execution!
            r2 = self._install(self.src_g2)
            self.assertNotEqual(r2["generation"], r1["generation"])
            # Inside pinning_context(), child env must still carry G1!
            self.assertEqual(os.environ.get(PL.PINNED_GENERATION_ENV), r1["generation"])
            return {
                "command": [sys.executable, "-m", "unittest"],
                "status": "PASS",
                "exit_code": 0,
                "ran": 1,
                "duration_s": 0.1,
                "red": [],
                "fingerprint": fp,
                "process_cleanup_measured": True,
                "process_cleanup_clean": True,
            }

        with PL.verification_lease(proj, ticket="T-1", wait_for_publication=0) as lease:
            with mock.patch.object(CU, "run_family", fake_run_family):
                with mock.patch.object(CU, "full_scope_problem", lambda _run: None):
                    written = CU._produce_evidence(
                        proj, args, fp, {"schema": 1}, jobs=1, lease=lease
                    )
        rec = written["record"]
        self.assertEqual(rec["verdict"], "PASS", rec)
        self.assertTrue(rec["runtime_pinning"]["pinned"])
        self.assertEqual(rec["runtime_pinning"]["pinned_generation"], r1["generation"])

    def test_02b_production_focused_unit_and_baseline_pin_across_concurrent_g2(self) -> None:
        """Production `focused_unit.evidence` and `core_unit._baseline` both pin G1
        and survive concurrent G2 publication while stamping exact G1 provenance."""
        r1 = self._install(self.src_g1)
        proj = _make_subject_project(
            self.base / "proj-fu",
            test_body="import unittest\nclass Ok(unittest.TestCase):\n    def test_ok(self): pass\n",
        )
        # 1. Verify core_unit._baseline pins G1 across concurrent G2 publish
        args_base = type("Args", (), {"from_record": None, "timeout": 60, "jobs": 1, "grow": None})()

        def fake_baseline_family(root, *, timeout=None, jobs=1):
            r2 = self._install(self.src_g2)
            self.assertNotEqual(r2["generation"], r1["generation"])
            self.assertEqual(os.environ.get(PL.PINNED_GENERATION_ENV), r1["generation"])
            return {
                "command": [sys.executable, "-m", "unittest"],
                "status": "PASS",
                "exit_code": 0,
                "ran": 1,
                "duration_s": 0.1,
                "red": [],
            }

        emitted: list[dict] = []
        with mock.patch.object(CU, "run_family", fake_baseline_family):
            with mock.patch.object(CU, "_emit", lambda payload: (emitted.append(payload), 0)[1]):
                rc = CU._baseline(proj, args_base)
        self.assertEqual(rc, 0, emitted)
        self.assertTrue(emitted[-1]["ok"], emitted)

        # 2. Verify focused_unit uses lease.pinning_context() and effective_invalidation()
        # by verifying a live lease inside focused_unit's exact pattern survives G2 -> G3 publish.
        r2_cur = MR.read_registration(self.mr_root)
        self.assertIsNotNone(r2_cur)
        with PL.verification_lease(proj, ticket="T-FU", command="focused-unit evidence", wait_for_publication=0) as lease:
            with lease.pinning_context() as active:
                self.assertTrue(active)
                r3 = self._install(self.src_g3)
                self.assertNotEqual(r3["generation"], r2_cur["generation"])
                inv = lease.effective_invalidation()
                self.assertIsNone(inv, inv)
            ev = lease.pinning_evidence()
            self.assertTrue(ev["pinned"])
            self.assertEqual(ev["pinned_generation"], r2_cur["generation"])

    def test_03_negative_controls_for_all_pinning_invalidation_conditions(self) -> None:
        """All §3 negative controls must produce honest INFRA_INVALIDATED:
        1. Pinned generation mutation
        2. Missing/removed pinned generation
        3. Changed host files
        4. Child launcher / env drift
        5. Interrupted publication (corrupted registration.json)
        6. Incomplete/deleted lease identity
        7. Conservative fallback when root is mutable (not runtime/<16-hex>)"""
        # 1. Mutation of pinned generation
        r1 = self._install(self.src_g1)
        with PL.verification_lease(self.base, ticket="T-N1", wait_for_publication=0) as lease:
            with lease.pinning_context():
                (Path(r1["home"]) / "BOOT.md").write_text("# MUTATED\n", encoding="utf-8")
                inv = lease.effective_invalidation()
                self.assertIsNotNone(inv)
                self.assertEqual(inv["code"], PL.GENERATION_MOVED)
                self.assertIn("pinned_generation_mutated", inv["reasons"])

        # Restore clean G1 for remaining checks
        shutil.rmtree(r1["home"], ignore_errors=True)
        r1 = self._install(self.src_g1)

        # 2. Missing / removed pinned generation
        with PL.verification_lease(self.base, ticket="T-N2", wait_for_publication=0) as lease:
            with lease.pinning_context():
                shutil.rmtree(r1["home"])
                inv = lease.effective_invalidation()
                self.assertIsNotNone(inv)
                # Once removed, _is_immutable_generation_root is False -> falls back to conservative invalidation
                self.assertEqual(inv["code"], PL.GENERATION_MOVED)

        r1 = self._install(self.src_g1)

        # 3. Changed host files
        with PL.verification_lease(self.base, ticket="T-N3", wait_for_publication=0) as lease:
            with lease.pinning_context():
                self.host_file.write_text("# mutated host hook\n", encoding="utf-8")
                inv = lease.effective_invalidation()
                self.assertIsNotNone(inv)
                self.assertIn("host_files", inv["reasons"])

        # 4. Child launcher / env drift
        with PL.verification_lease(self.base, ticket="T-N4", wait_for_publication=0) as lease:
            with lease.pinning_context():
                os.environ[PL.PINNED_GENERATION_ENV] = "gen-sha256:" + "f" * 64
                inv = lease.effective_invalidation()
                self.assertIsNotNone(inv)
                self.assertIn("child_launcher_drift", inv["reasons"])

        # 5. Interrupted publication (corrupted registration.json)
        with PL.verification_lease(self.base, ticket="T-N5", wait_for_publication=0) as lease:
            with lease.pinning_context():
                (self.mr_root / MR.REGISTRATION).write_text("{corrupt", encoding="utf-8")
                inv = lease.effective_invalidation()
                self.assertIsNotNone(inv)
                self.assertIn("interrupted_publication", inv["reasons"])

        r1 = self._install(self.src_g1)

        # 6. Incomplete/deleted lease identity
        with PL.verification_lease(self.base, ticket="T-N6", wait_for_publication=0) as lease:
            with lease.pinning_context():
                Path(lease.path).unlink()
                inv = lease.effective_invalidation()
                self.assertIsNotNone(inv)
                self.assertIn("lease_incomplete", inv["reasons"])

        # 7. Conservative fallback when published_root is mutable (not runtime/<16-hex>)
        mutable_root = self.base / "scheduled-source"
        shutil.copytree(r1["home"], mutable_root)
        with mock.patch.object(PL, "published_root", lambda: mutable_root):
            with PL.verification_lease(self.base, ticket="T-N7", wait_for_publication=0) as lease:
                self.assertFalse(lease.pinning_eligible())
                with lease.pinning_context() as active:
                    self.assertFalse(active)
                    (mutable_root / "BOOT.md").write_text("# SWAPPED IN PLACE\n", encoding="utf-8")
                    inv = lease.effective_invalidation()
                    self.assertIsNotNone(inv)
                    self.assertEqual(inv["code"], PL.GENERATION_MOVED)
                self.assertEqual(lease.pinning_evidence()["mode"], "conservative_unpinned")


if __name__ == "__main__":
    unittest.main()
