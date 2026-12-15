"""SAIHANDOFF VIII §4 (P1-01) regression controls for cross-account lease
namespace visibility, ACL preservation, admission recovery, and DoS resistance.
"""

from __future__ import annotations

import json
import os
import subprocess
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

from saipen_engine import machine_runtime as MR  # noqa: E402
from saipen_engine import publication_lease as PL  # noqa: E402
from test_hermetic_env import isolate_host_session  # noqa: E402


def setUpModule() -> None:
    isolate_host_session()


def _make_minimal_runtime_source(dst: Path, marker: str) -> Path:
    dst.mkdir(parents=True, exist_ok=True)
    for rel in ("saipen/phases", "tools/saipen_engine", "extensions/schemas", "extensions/adapters"):
        (dst / rel).mkdir(parents=True, exist_ok=True)
    (dst / "VERSION").write_text("8.1.3\n", encoding="utf-8")
    (dst / "saipen" / "BOOT.md").write_text(f"# BOOT {marker}\n", encoding="utf-8")
    (dst / "saipen" / "phases" / "scout.md").write_text(f"# SCOUT {marker}\n", encoding="utf-8")
    (dst / "tools" / "saipen.py").write_text(f"# cli {marker}\n", encoding="utf-8")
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


class CrossAccountLeaseNamespaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sai8-lease-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.mr_root = self.base / "ProgramData" / "SAI" / "SAIPEN"
        self.src_g1 = _make_minimal_runtime_source(self.base / "src-g1", "g1")
        self.src_g2 = _make_minimal_runtime_source(self.base / "src-g2", "g2")
        self.src_g3 = _make_minimal_runtime_source(self.base / "src-g3", "g3")
        self.local_vacster = self.base / "Users" / "vacster" / "AppData" / "Local"
        self.local_saiag = self.base / "Users" / "SAIAG_1" / "AppData" / "Local"
        self.local_vacster.mkdir(parents=True, exist_ok=True)
        self.local_saiag.mkdir(parents=True, exist_ok=True)

        # Skip real icacls mutations in temp fixtures while keeping real fs operations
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

    @unittest.skipUnless(os.name == "nt", "Windows ProgramData cross-account namespace")
    def test_01_distinct_accounts_without_lease_override_share_sibling_machine_namespace(
        self,
    ) -> None:
        """Two accounts with DIFFERENT LOCALAPPDATA and NO SAIPEN_LEASE_DIR resolve
        identical sibling <mr_root>-leases outside the hardened machine runtime."""
        env_vacster = {
            **os.environ,
            MR.ENV_ROOT: str(self.mr_root),
            "LOCALAPPDATA": str(self.local_vacster),
        }
        env_vacster.pop(PL.LEASE_DIR_ENV, None)
        env_saiag = {
            **os.environ,
            MR.ENV_ROOT: str(self.mr_root),
            "LOCALAPPDATA": str(self.local_saiag),
        }
        env_saiag.pop(PL.LEASE_DIR_ENV, None)

        r1 = MR.install(
            self.src_g1,
            self.mr_root,
            python=sys.executable,
            bundle_python=False,
            env=env_vacster,
        )
        self.assertTrue(r1["ok"], r1)

        info_v = PL.lease_namespace_info(env_vacster)
        info_s = PL.lease_namespace_info(env_saiag)
        self.assertEqual(info_v["scope"], "machine_shared")
        self.assertEqual(info_s["scope"], "machine_shared")
        self.assertTrue(info_v["cross_account"])
        self.assertEqual(
            os.path.normcase(info_v["path"]),
            os.path.normcase(info_s["path"]),
        )
        # Sibling directory must stay strictly OUTSIDE the read-only machine runtime root!
        shared = Path(info_v["path"])
        self.assertEqual(shared.name, "SAIPEN-leases")
        self.assertFalse(MR._under(shared, self.mr_root))

        # SAIAG acquires verification lease under env_saiag; vacster sees it and GC keeps G1!
        with mock.patch.dict(os.environ, env_saiag, clear=True):
            with mock.patch.object(PL, "host_surface_files", lambda: []):
                with PL.verification_lease(self.base, ticket="T-X", wait_for_publication=0) as lease:
                    self.assertEqual(lease.pinned_generation, r1["generation"])
                    # Publisher (vacster) checks active verifications under env_vacster
                    seen = PL.active_verifications(env=env_vacster)
                    self.assertEqual(len(seen), 1, seen)
                    self.assertEqual(seen[0]["ticket"], "T-X")
                    # Publisher installs G2 and G3 under env_vacster -> G1 MUST remain pinned!
                    r2 = MR.install(
                        self.src_g2, self.mr_root, python=sys.executable, bundle_python=False, env=env_vacster
                    )
                    r3 = MR.install(
                        self.src_g3, self.mr_root, python=sys.executable, bundle_python=False, env=env_vacster
                    )
                    self.assertTrue(r2["ok"] and r3["ok"])
                    g1_tag = Path(r1["home"]).name
                    self.assertIn(g1_tag, r3["gc"]["pinned"])
                    self.assertTrue((self.mr_root / "runtime" / g1_tag).is_dir())

        # After SAIAG releases lease, vacster GC reclaims G1.
        gc_after = MR.gc_generations(self.mr_root, env=env_vacster)
        self.assertIn(Path(r1["home"]).name, gc_after["removed"])

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell publisher")
    def test_02_powershell_schedule_run_resolves_identical_shared_lease_dir(self) -> None:
        """bootstrap/schedule-run.ps1 Resolve-LeaseDir agrees 100% with Python lease_root()."""
        from saipen_engine import runtime_bootstrap as RB

        shell = RB._powershell()
        if not shell:
            self.skipTest("no PowerShell on host")

        env_vacster = {
            **os.environ,
            MR.ENV_ROOT: str(self.mr_root),
            "LOCALAPPDATA": str(self.local_vacster),
        }
        env_vacster.pop(PL.LEASE_DIR_ENV, None)
        r1 = MR.install(
            self.src_g1, self.mr_root, python=sys.executable, bundle_python=False, env=env_vacster
        )
        self.assertTrue(r1["ok"], r1)

        # Extract and evaluate Resolve-LeaseDir from schedule-run.ps1 in a real PowerShell process
        ps_src = (REPO / "bootstrap" / "schedule-run.ps1").read_text(encoding="utf-8")
        start = ps_src.index("function Resolve-LeaseDir {")
        end = ps_src.index("$leaseDir = Resolve-LeaseDir")
        func_src = ps_src[start:end]
        script = f'$logDir = Join-Path $env:LOCALAPPDATA "saipen"\n{func_src}\nResolve-LeaseDir\n'
        proc = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env_vacster,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        ps_dir = proc.stdout.strip()
        py_dir = str(PL.lease_root(env_vacster))
        self.assertEqual(os.path.normcase(ps_dir), os.path.normcase(py_dir))

    def test_03_publication_attempt_witness_is_never_swept_by_lease_enumeration(self) -> None:
        """Regression guard: _records()/active_verifications() must NEVER delete publication-attempt.json."""
        lease_dir = self.base / "leases"
        lease_dir.mkdir(parents=True, exist_ok=True)
        with mock.patch.dict(os.environ, {PL.LEASE_DIR_ENV: str(lease_dir)}, clear=False):
            witness = PL._write_attempt("deadbeef", "run-1")
            attempt_file = lease_dir / PL.ATTEMPT_REL
            self.assertTrue(attempt_file.is_file())
            # Calling active_verifications / active_publications must leave publication-attempt.json intact!
            self.assertEqual(PL.active_verifications(), [])
            self.assertEqual(PL.active_publications(), [])
            self.assertTrue(attempt_file.is_file(), "publication-attempt.json was erroneously swept!")
            observed = PL.publication_attempt()
            self.assertIsNotNone(observed)
            self.assertEqual(observed["head"], witness["head"])

    def test_04_unremovable_dead_foreign_admission_lock_falls_back_cleanly_without_wedge(
        self,
    ) -> None:
        """If a terminated non-admin account left a dead admission.lock that this
        account cannot unlink (PermissionError under sticky-bit ACLs), verification_lease
        falls back cleanly via Dekker write-then-recheck without wedging for 10 seconds."""
        lease_dir = self.base / "leases"
        lease_dir.mkdir(parents=True, exist_ok=True)
        lock = lease_dir / PL.ADMISSION_LOCK_NAME
        lock.write_text(
            json.dumps(
                {
                    "schema": 1,
                    "kind": "admission",
                    "pid": 999999,
                    "started": time.time(),
                }
            ),
            encoding="utf-8",
        )
        real_unlink = Path.unlink

        def deny_lock_unlink(path_self: Path, *args, **kwargs):
            if path_self.name == PL.ADMISSION_LOCK_NAME:
                raise PermissionError("simulated cross-account sticky-bit ACL")
            return real_unlink(path_self, *args, **kwargs)

        with mock.patch.dict(os.environ, {PL.LEASE_DIR_ENV: str(lease_dir)}, clear=False):
            with mock.patch.object(PL, "host_surface_files", lambda: []):
                with mock.patch.object(Path, "unlink", deny_lock_unlink):
                    t0 = time.monotonic()
                    with PL.verification_lease(
                        self.base, ticket="T-ACL", wait_for_publication=5.0, snapshot=False
                    ) as lease:
                        elapsed = time.monotonic() - t0
                        self.assertLess(elapsed, 2.0, f"wedged {elapsed:.2f}s on dead foreign lock")
                        self.assertEqual(lease.record.get("admission_protocol"), "write_then_recheck")
                        self.assertEqual(len(PL.active_verifications()), 1)

    def test_05_dos_resistance_oversized_corrupt_and_tag_flood_and_cross_account_expiry(
        self,
    ) -> None:
        """Oversized (>16 KB) files are ignored without OOM; per-PID tag flooding is
        capped; cross-account unprobable PID honors `expires` bound."""
        lease_dir = self.base / "leases"
        lease_dir.mkdir(parents=True, exist_ok=True)
        with mock.patch.dict(os.environ, {PL.LEASE_DIR_ENV: str(lease_dir)}, clear=False):
            # 1. Oversized lease (>16 KB) ignored safely
            big = lease_dir / "verification-big.json"
            big.write_text("{" + (" " * 32768) + "}", encoding="utf-8")
            self.assertIsNone(PL._read(big))
            self.assertEqual(PL.active_verifications(), [])

            # 2. Per-PID pinned-tag flood capped at _MAX_PINNED_TAGS_PER_PID
            created = PL.process_created(os.getpid())
            for i in range(25):
                tag = f"{i:016x}"
                (lease_dir / f"verification-flood-{i:02d}.json").write_text(
                    json.dumps(
                        {
                            "schema": 1,
                            "kind": "verification",
                            "pid": os.getpid(),
                            "pid_created": created,
                            "started": time.time(),
                            "pinned_generation": f"gen-sha256:{tag}{'0' * 48}",
                        }
                    ),
                    encoding="utf-8",
                )
            tags = PL.pinned_generation_tags()
            self.assertLessEqual(len(tags), PL._MAX_PINNED_TAGS_PER_PID)

            # 3. Unprobable cross-account PID (_created returns None) expires past `expires`
            expired_rec = {
                "schema": 1,
                "kind": "verification",
                "pid": os.getpid(),
                "pid_created": created,
                "started": time.time() - 600,
                "expires": time.time() - 10,
            }
            with mock.patch.object(PL, "_created", lambda _pid: None):
                self.assertFalse(PL._live(expired_rec))
                live_rec = dict(expired_rec, expires=time.time() + 600)
                self.assertTrue(PL._live(live_rec))

    def _run_ps_resolve_lease_dir(self, env: dict[str, str]) -> subprocess.CompletedProcess:
        from saipen_engine import runtime_bootstrap as RB

        shell = RB._powershell()
        if not shell:
            self.skipTest("no PowerShell on host")
        ps_src = (REPO / "bootstrap" / "schedule-run.ps1").read_text(encoding="utf-8")
        start = ps_src.index("function Resolve-LeaseDir {")
        end = ps_src.index("$leaseDir = Resolve-LeaseDir")
        func_src = ps_src[start:end]
        script = f'$logDir = Join-Path $env:LOCALAPPDATA "saipen"\n{func_src}\nResolve-LeaseDir\n'
        return subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=30,
        )

    @unittest.skipUnless(os.name == "nt", "Windows shared lease fail-closed controls")
    def test_06_missing_shared_dir_reports_unusable_and_gc_fails_closed(self) -> None:
        """Missing <mr_root>-leases: diagnostics report usable=False/cross_account=False,
        GC fails closed without deleting old generations, and denied creation never
        silently falls back to account-local leases."""
        env_v = {**os.environ, MR.ENV_ROOT: str(self.mr_root), "LOCALAPPDATA": str(self.local_vacster)}
        env_v.pop(PL.LEASE_DIR_ENV, None)
        r1 = MR.install(self.src_g1, self.mr_root, python=sys.executable, bundle_python=False, env=env_v)
        r2 = MR.install(self.src_g2, self.mr_root, python=sys.executable, bundle_python=False, env=env_v)
        r3 = MR.install(self.src_g3, self.mr_root, python=sys.executable, bundle_python=False, env=env_v)
        self.assertTrue(r1["ok"] and r2["ok"] and r3["ok"])

        # Re-seed G1 directory so GC has an unreferenced old generation to consider.
        g1_dir = Path(r1["home"])
        if not g1_dir.exists():
            import shutil

            shutil.copytree(r2["home"], g1_dir)
        shared = self.mr_root.parent / (self.mr_root.name + "-leases")
        if shared.exists():
            import shutil

            shutil.rmtree(shared)

        # Read-only diagnostic must NEVER claim cross_account=True when shared dir is missing.
        info = PL.lease_namespace_info(env_v)
        self.assertEqual(info["scope"], "machine_shared")
        self.assertEqual(os.path.normcase(info["intended_path"]), os.path.normcase(str(shared)))
        self.assertIsNone(info["path"])
        self.assertFalse(info["usable"])
        self.assertFalse(info["exists"])
        self.assertFalse(info["cross_account"])
        self.assertEqual(info["reason"], "missing_shared_directory")

        # GC MUST fail closed and delete ZERO generations.
        gc_res = MR.gc_generations(self.mr_root, env=env_v)
        self.assertTrue(gc_res.get("fail_closed"), gc_res)
        self.assertEqual(gc_res["removed"], [])
        self.assertEqual(gc_res["lease_namespace_error"], "missing_shared_directory")
        self.assertTrue(g1_dir.is_dir())

        # If mkdir of shared dir is denied, lease_root() raises LeaseNamespaceError (NO local fallback!).
        real_mkdir = Path.mkdir

        def deny_shared_mkdir(path_self: Path, *args, **kwargs):
            if os.path.normcase(str(path_self)) == os.path.normcase(str(shared)):
                raise PermissionError("simulated ProgramData create denial")
            return real_mkdir(path_self, *args, **kwargs)

        with mock.patch.object(Path, "mkdir", deny_shared_mkdir):
            with self.assertRaises(PL.LeaseNamespaceError) as ctx:
                PL.lease_root(env_v)
            self.assertEqual(ctx.exception.reason, "access_denied")
            self.assertFalse((self.local_vacster / "saipen" / "leases").exists())

    @unittest.skipUnless(os.name == "nt", "Windows NTFS ACL / read-only fail-closed controls")
    def test_07_acl_denial_and_readonly_shared_dir_fail_closed_in_python_and_powershell(
        self,
    ) -> None:
        """ACL-denied / read-only shared directory fails closed in Python, GC, and
        PowerShell Resolve-LeaseDir without falling back to LOCALAPPDATA, while
        unrelated safe project work continues cleanly."""
        env_v = {**os.environ, MR.ENV_ROOT: str(self.mr_root), "LOCALAPPDATA": str(self.local_vacster)}
        env_v.pop(PL.LEASE_DIR_ENV, None)
        r1 = MR.install(self.src_g1, self.mr_root, python=sys.executable, bundle_python=False, env=env_v)
        self.assertTrue(r1["ok"], r1)
        shared = self.mr_root.parent / (self.mr_root.name + "-leases")
        self.assertTrue(shared.is_dir())

        # 1. Read-only (readable, write denied) via real NTFS icacls (WD,AD) on temp dir.
        user = os.environ.get("USERNAME") or ""
        domain = os.environ.get("USERDOMAIN") or ""
        principal = f"{domain}\\{user}" if domain and user else user
        denied_real_acl = False
        if principal:
            ic = subprocess.run(
                ["icacls", str(shared), "/deny", f"{principal}:(WD,AD)"],
                capture_output=True,
                text=True,
                timeout=20,
            )
            if ic.returncode == 0:
                denied_real_acl = True
                self.addCleanup(
                    lambda: subprocess.run(
                        ["icacls", str(shared), "/remove:d", principal],
                        capture_output=True,
                        timeout=20,
                    )
                )

        if denied_real_acl:
            info = PL.lease_namespace_info(env_v)
            self.assertFalse(info["usable"], info)
            self.assertIsNone(info["path"])
            self.assertFalse(info["cross_account"])
            self.assertTrue(info["readable"], info)
            self.assertFalse(info["writable"], info)
            self.assertEqual(info["reason"], "not_writable")

            with self.assertRaises(PL.LeaseNamespaceError):
                PL.lease_root(env_v)
            self.assertFalse((self.local_vacster / "saipen" / "leases").exists())

            gc_res = MR.gc_generations(self.mr_root, env=env_v)
            self.assertTrue(gc_res.get("fail_closed"), gc_res)
            self.assertEqual(gc_res["removed"], [])

            ps_proc = self._run_ps_resolve_lease_dir(env_v)
            self.assertNotEqual(ps_proc.returncode, 0, ps_proc.stdout)
            self.assertIn("LEASE_NAMESPACE_UNAVAILABLE", ps_proc.stderr + ps_proc.stdout)
            self.assertNotIn(str(self.local_vacster).lower(), ps_proc.stdout.lower())

            # Unrelated safe project diagnostics still succeed cleanly!
            from saipen_engine import runtime_bootstrap as RB

            with mock.patch.dict(os.environ, env_v, clear=True):
                rt_info = PL.lease_namespace_info()
                self.assertFalse(rt_info["usable"])
                self.assertIsNotNone(RB._powershell())

            # 2. Full NTFS ACL denial (list-directory + write denied via (RD,WD,AD),
            # keeping READ_CONTROL/WRITE_DAC on owner so test cleanup can restore ACL).
            subprocess.run(
                ["icacls", str(shared), "/deny", f"{principal}:(RD,WD,AD)"],
                capture_output=True,
                timeout=20,
                check=True,
            )
            info_full_deny = PL.lease_namespace_info(env_v)
            self.assertFalse(info_full_deny["usable"], info_full_deny)
            self.assertFalse(info_full_deny["cross_account"])
            self.assertFalse(info_full_deny["production_admissible"], info_full_deny)
            # Owner processes retain implicit list-directory access on Windows
            # even under an RD deny ACE, so readability may stay True; the
            # write probe is what must fail closed here.
            self.assertFalse(info_full_deny["writable"], info_full_deny)
            self.assertIn(info_full_deny["reason"], ("access_denied", "not_writable"))

            # Restore ACL while the SAME process stays alive -> immediately recovers!
            subprocess.run(
                ["icacls", str(shared), "/remove:d", principal],
                capture_output=True,
                timeout=20,
                check=True,
            )
            recovered = PL.lease_namespace_info(env_v)
            self.assertTrue(recovered["usable"], recovered)
            self.assertTrue(recovered["cross_account"])
            self.assertEqual(os.path.normcase(recovered["path"]), os.path.normcase(str(shared)))
            self.assertEqual(os.path.normcase(str(PL.lease_root(env_v))), os.path.normcase(str(shared)))

        # 3. Simulated listdir PermissionError also fails closed without fallback.
        with mock.patch.object(os, "listdir", side_effect=PermissionError("denied")):
            info_rd = PL.lease_namespace_info(env_v)
            self.assertFalse(info_rd["usable"])
            self.assertFalse(info_rd["readable"])
            self.assertFalse(info_rd["cross_account"])
            self.assertEqual(info_rd["reason"], "access_denied")
            with self.assertRaises(PL.LeaseNamespaceError):
                PL.lease_root(env_v)

    @unittest.skipUnless(os.name == "nt", "Windows NTFS junction reparse-point refusal")
    def test_08_reparse_point_shared_and_override_refused_without_local_fallback(self) -> None:
        """A Windows junction/reparse point at <mr_root>-leases or SAIPEN_LEASE_DIR is
        explicitly refused in Python, GC, and PowerShell without falling back to LOCALAPPDATA."""
        env_v = {**os.environ, MR.ENV_ROOT: str(self.mr_root), "LOCALAPPDATA": str(self.local_vacster)}
        env_v.pop(PL.LEASE_DIR_ENV, None)
        r1 = MR.install(self.src_g1, self.mr_root, python=sys.executable, bundle_python=False, env=env_v)
        self.assertTrue(r1["ok"], r1)

        shared = self.mr_root.parent / (self.mr_root.name + "-leases")
        decoy = self.base / "decoy-target"
        decoy.mkdir(parents=True, exist_ok=True)
        if shared.exists():
            shared.rmdir()
        mk = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(shared), str(decoy)],
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(mk.returncode, 0, mk.stderr or mk.stdout)
        self.addCleanup(lambda: subprocess.run(["cmd", "/c", "rmdir", str(shared)], capture_output=True))

        info = PL.lease_namespace_info(env_v)
        self.assertFalse(info["usable"], info)
        self.assertIsNone(info["path"])
        self.assertFalse(info["cross_account"])
        self.assertEqual(info["code"], PL.CODE_LEASE_NAMESPACE_UNSAFE)
        self.assertEqual(info["reason"], "reparse_point")

        with self.assertRaises(PL.LeaseNamespaceError) as ctx:
            PL.lease_root(env_v)
        self.assertEqual(ctx.exception.reason, "reparse_point")
        self.assertFalse((self.local_vacster / "saipen" / "leases").exists())

        gc_res = MR.gc_generations(self.mr_root, env=env_v)
        self.assertTrue(gc_res.get("fail_closed"), gc_res)
        self.assertEqual(gc_res["removed"], [])

        ps_proc = self._run_ps_resolve_lease_dir(env_v)
        self.assertNotEqual(ps_proc.returncode, 0, ps_proc.stdout)
        self.assertIn("LEASE_NAMESPACE_UNSAFE", ps_proc.stderr + ps_proc.stdout)

        # Explicit SAIPEN_LEASE_DIR pointing to the junction is also refused!
        env_ov = {**env_v, PL.LEASE_DIR_ENV: str(shared)}
        info_ov = PL.lease_namespace_info(env_ov)
        self.assertFalse(info_ov["usable"])
        self.assertEqual(info_ov["reason"], "reparse_point")
        with self.assertRaises(PL.LeaseNamespaceError):
            PL.lease_root(env_ov)
        ps_ov = self._run_ps_resolve_lease_dir(env_ov)
        self.assertNotEqual(ps_ov.returncode, 0, ps_ov.stdout)

    @unittest.skipUnless(os.name == "nt", "Windows invalid registration fail-closed")
    def test_09_invalid_registration_refuses_silent_local_fallback_and_standalone_still_works(
        self,
    ) -> None:
        """Corrupt registration.json MUST NOT silently fall back to account-local leases,
        while a genuinely absent registration preserves standalone per-user operation."""
        # 1. Standalone host (no registration.json) -> account_local works in Python and PowerShell.
        standalone_mr = self.base / "NoMachineRuntime" / "SAIPEN"
        env_standalone = {
            **os.environ,
            MR.ENV_ROOT: str(standalone_mr),
            "LOCALAPPDATA": str(self.local_vacster),
        }
        env_standalone.pop(PL.LEASE_DIR_ENV, None)
        expected_local = self.local_vacster / "saipen" / "leases"
        resolved_local = PL.lease_root(env_standalone)
        self.assertEqual(os.path.normcase(str(resolved_local)), os.path.normcase(str(expected_local)))
        info_local = PL.lease_namespace_info(env_standalone)
        self.assertEqual(info_local["scope"], "account_local")
        self.assertTrue(info_local["usable"])
        self.assertFalse(info_local["cross_account"])
        self.assertEqual(info_local["registration_state"], "absent")
        ps_local = self._run_ps_resolve_lease_dir(env_standalone)
        self.assertEqual(ps_local.returncode, 0, ps_local.stderr)
        self.assertEqual(os.path.normcase(ps_local.stdout.strip()), os.path.normcase(str(expected_local)))

        # 2. Corrupt registration.json -> fail closed in Python, GC, and PowerShell!
        self.mr_root.mkdir(parents=True, exist_ok=True)
        (self.mr_root / MR.REGISTRATION).write_text("{corrupt-json", encoding="utf-8")
        env_bad = {
            **os.environ,
            MR.ENV_ROOT: str(self.mr_root),
            "LOCALAPPDATA": str(self.local_saiag),
        }
        env_bad.pop(PL.LEASE_DIR_ENV, None)
        info_bad = PL.lease_namespace_info(env_bad)
        self.assertFalse(info_bad["usable"])
        self.assertIsNone(info_bad["path"])
        self.assertFalse(info_bad["cross_account"])
        self.assertEqual(info_bad["code"], PL.CODE_LEASE_NAMESPACE_INVALID_REGISTRATION)
        self.assertEqual(info_bad["reason"], "invalid_machine_registration")
        with self.assertRaises(PL.LeaseNamespaceError) as ctx:
            PL.lease_root(env_bad)
        self.assertEqual(ctx.exception.code, PL.CODE_LEASE_NAMESPACE_INVALID_REGISTRATION)
        self.assertFalse((self.local_saiag / "saipen" / "leases").exists())

        ps_bad = self._run_ps_resolve_lease_dir(env_bad)
        self.assertNotEqual(ps_bad.returncode, 0, ps_bad.stdout)
        self.assertIn("LEASE_NAMESPACE_INVALID_REGISTRATION", ps_bad.stderr + ps_bad.stdout)

    @unittest.skipUnless(os.name == "nt", "Windows explicit override mismatch controls")
    def test_10_unverified_explicit_override_and_publisher_verifier_mismatch(self) -> None:
        """Arbitrary SAIPEN_LEASE_DIR differing from <mr_root>-leases is flagged unverified
        (cross_account=False, namespace_mismatch=True), disables generation pinning, and
        GC still preserves generations pinned in the canonical shared namespace."""
        env_pub = {**os.environ, MR.ENV_ROOT: str(self.mr_root), "LOCALAPPDATA": str(self.local_vacster)}
        env_pub.pop(PL.LEASE_DIR_ENV, None)
        r1 = MR.install(self.src_g1, self.mr_root, python=sys.executable, bundle_python=False, env=env_pub)
        self.assertTrue(r1["ok"], r1)
        shared = self.mr_root.parent / (self.mr_root.name + "-leases")

        override_a = self.base / "custom-leases-a"
        override_b = self.base / "custom-leases-b"
        override_a.mkdir(parents=True, exist_ok=True)
        override_b.mkdir(parents=True, exist_ok=True)

        env_ov_a = {**env_pub, PL.LEASE_DIR_ENV: str(override_a)}
        env_ov_b = {**env_pub, PL.LEASE_DIR_ENV: str(override_b)}
        env_ov_match = {**env_pub, PL.LEASE_DIR_ENV: str(shared)}

        # Mismatched override: usable for isolated writes, but unverified & cross_account=False!
        info_a = PL.lease_namespace_info(env_ov_a)
        self.assertTrue(info_a["usable"])
        self.assertEqual(info_a["scope"], "explicit_override")
        self.assertFalse(info_a["override_verified"])
        self.assertFalse(info_a["cross_account"])
        self.assertTrue(info_a["namespace_mismatch"])
        self.assertFalse(info_a["coordination_compatible"])
        self.assertEqual(info_a["code"], PL.CODE_LEASE_NAMESPACE_OVERRIDE_MISMATCH)

        # Publisher vs verifier agreement detects both mismatch and different overrides.
        agr_pub_a = PL.check_namespace_agreement(env_pub, env_ov_a)
        self.assertFalse(agr_pub_a["compatible"])
        self.assertEqual(agr_pub_a["reason"], "publisher_verifier_namespace_mismatch")
        agr_a_b = PL.check_namespace_agreement(env_ov_a, env_ov_b)
        self.assertFalse(agr_a_b["compatible"])
        self.assertEqual(agr_a_b["reason"], "publisher_verifier_namespace_mismatch")

        # Matching override pointing to <mr_root>-leases IS verified cross-account!
        info_match = PL.lease_namespace_info(env_ov_match)
        self.assertTrue(info_match["usable"])
        self.assertTrue(info_match["override_verified"])
        self.assertTrue(info_match["cross_account"])
        self.assertTrue(info_match["coordination_compatible"])
        self.assertFalse(info_match["namespace_mismatch"])
        agr_match = PL.check_namespace_agreement(env_pub, env_ov_match)
        self.assertTrue(agr_match["compatible"])

        # Verifier using unverified override is REFUSED production admission
        # entirely (SAIHANDOFF X §2), so it can never claim pinning either.
        with mock.patch.dict(os.environ, env_ov_a, clear=True):
            with mock.patch.object(PL, "host_surface_files", lambda: []):
                with self.assertRaises(PL.LeaseNamespaceError):
                    PL.verification_lease(self.base, ticket="T-MIS", wait_for_publication=0).__enter__()

        # Verifier pinning G1 in canonical shared dir stays preserved through
        # canonical installs; a GC attempted under the mismatched override
        # fails closed and preserves every generation (SAIHANDOFF X §3).
        with mock.patch.dict(os.environ, env_pub, clear=True):
            with mock.patch.object(PL, "host_surface_files", lambda: []):
                with PL.verification_lease(self.base, ticket="T-CANON", wait_for_publication=0) as lease:
                    self.assertTrue(lease.pinning_eligible())
                    r2 = MR.install(self.src_g2, self.mr_root, python=sys.executable, bundle_python=False, env=env_pub)
                    r3 = MR.install(self.src_g3, self.mr_root, python=sys.executable, bundle_python=False, env=env_pub)
                    self.assertTrue(r2["ok"] and r3["ok"])
                    g1_tag = Path(r1["home"]).name
                    self.assertIn(g1_tag, r3["gc"]["pinned"])
                    self.assertTrue((self.mr_root / "runtime" / g1_tag).is_dir())
                    gc_ov = MR.gc_generations(self.mr_root, env=env_ov_a)
                    self.assertTrue(gc_ov.get("fail_closed"), gc_ov)
                    self.assertEqual(gc_ov["removed"], [])
                    self.assertTrue((self.mr_root / "runtime" / g1_tag).is_dir())

    @unittest.skipUnless(os.name == "nt", "Windows production lease authority controls")
    def test_11_incompatible_override_is_not_production_admissible_anywhere(self) -> None:
        """SAIHANDOFF X §2/§3: when a machine runtime is registered, an explicit
        SAIPEN_LEASE_DIR that is not the canonical shared directory is usable
        for diagnostics but NEVER production-admissible: lease_root() refuses,
        GC fails closed (preserves every generation, machine-readable reason),
        and the PowerShell publisher refuses before touching installed state.
        A matching override and standalone operation stay admissible."""
        env_pub = {**os.environ, MR.ENV_ROOT: str(self.mr_root), "LOCALAPPDATA": str(self.local_vacster)}
        env_pub.pop(PL.LEASE_DIR_ENV, None)
        r1 = MR.install(self.src_g1, self.mr_root, python=sys.executable, bundle_python=False, env=env_pub)
        self.assertTrue(r1["ok"], r1)
        shared = self.mr_root.parent / (self.mr_root.name + "-leases")

        override = self.base / "foreign-leases"
        override.mkdir(parents=True, exist_ok=True)
        env_ov = {**env_pub, PL.LEASE_DIR_ENV: str(override)}

        # Diagnostic truth stays: usable directory, but mismatch is named.
        info = PL.lease_namespace_info(env_ov)
        self.assertTrue(info["usable"], info)
        self.assertTrue(info["namespace_mismatch"], info)
        self.assertFalse(info["production_admissible"], info)
        self.assertFalse(info["cross_account"], info)

        # Production authority refuses the mismatched override outright.
        with self.assertRaises(PL.LeaseNamespaceError) as ctx:
            PL.lease_root(env_ov)
        self.assertEqual(ctx.exception.code, PL.CODE_LEASE_NAMESPACE_OVERRIDE_MISMATCH)
        with mock.patch.dict(os.environ, env_ov, clear=True):
            with mock.patch.object(PL, "host_surface_files", lambda: []):
                with self.assertRaises(PL.LeaseNamespaceError):
                    PL.verification_lease(self.base, ticket="T-X11", wait_for_publication=0).__enter__()

        # GC under the mismatched override fails closed: nothing removed even
        # though the canonical shared namespace is itself usable, and the
        # refusal reason is machine-readable. Installs G2/G3 keep G1 as the
        # registered previous/kept generation, so re-seed an unreferenced G1
        # copy (the tag dir itself is kept while referenced) -- the assertion
        # that matters is fail_closed + zero removals under the override.
        r2 = MR.install(self.src_g2, self.mr_root, python=sys.executable, bundle_python=False, env=env_pub)
        r3 = MR.install(self.src_g3, self.mr_root, python=sys.executable, bundle_python=False, env=env_pub)
        self.assertTrue(r2["ok"] and r3["ok"])
        g1_tag = Path(r1["home"]).name
        # r3's canonical install GC legitimately reclaimed the then-unreferenced
        # G1; re-seed its tag directory so the override-GC below has an old
        # generation it must preserve (same pattern as test_06).
        g1_dir = self.mr_root / "runtime" / g1_tag
        if not g1_dir.is_dir():
            import shutil

            shutil.copytree(r3["home"], g1_dir)
        gc_res = MR.gc_generations(self.mr_root, env=env_ov)
        self.assertTrue(gc_res.get("fail_closed"), gc_res)
        self.assertEqual(gc_res["removed"], [])
        self.assertEqual(gc_res["lease_namespace_error"], "publisher_verifier_namespace_mismatch")
        self.assertTrue(g1_dir.is_dir())

        # PowerShell publisher refuses the same mismatched override.
        ps_ov = self._run_ps_resolve_lease_dir(env_ov)
        self.assertNotEqual(ps_ov.returncode, 0, ps_ov.stdout)
        self.assertIn("LEASE_NAMESPACE_OVERRIDE_MISMATCH", ps_ov.stderr + ps_ov.stdout)

        # Matching override remains production-admissible everywhere.
        env_match = {**env_pub, PL.LEASE_DIR_ENV: str(shared)}
        self.assertTrue(PL.lease_namespace_info(env_match)["production_admissible"])
        self.assertEqual(os.path.normcase(str(PL.lease_root(env_match))), os.path.normcase(str(shared)))
        ps_match = self._run_ps_resolve_lease_dir(env_match)
        self.assertEqual(ps_match.returncode, 0, ps_match.stderr)
        self.assertEqual(os.path.normcase(ps_match.stdout.strip()), os.path.normcase(str(shared)))

        # Invalid registration + explicit override (SAIHANDOFF XI §3.2):
        # verify executable refusal across Python lease admission, generation GC
        # with a reclaimable old generation, PowerShell publisher admission, and
        # preservation of installed, rollback, and registration bytes.
        import shutil

        bad_root = self.base / "BadReg" / "SAIPEN"
        env_bad_init = {**env_pub, MR.ENV_ROOT: str(bad_root)}
        b1 = MR.install(self.src_g1, bad_root, python=sys.executable, bundle_python=False, env=env_bad_init)
        b2 = MR.install(self.src_g2, bad_root, python=sys.executable, bundle_python=False, env=env_bad_init)
        b3 = MR.install(self.src_g3, bad_root, python=sys.executable, bundle_python=False, env=env_bad_init)
        self.assertTrue(b1["ok"] and b2["ok"] and b3["ok"])
        b1_dir = bad_root / "runtime" / Path(b1["home"]).name
        b2_dir = bad_root / "runtime" / Path(b2["home"]).name
        b3_dir = bad_root / "runtime" / Path(b3["home"]).name
        if not b1_dir.is_dir():
            shutil.copytree(b3_dir, b1_dir)
        self.assertTrue(b1_dir.is_dir() and b2_dir.is_dir() and b3_dir.is_dir())

        corrupt_reg_text = "{corrupt"
        reg_file = bad_root / MR.REGISTRATION
        reg_file.write_text(corrupt_reg_text, encoding="utf-8")
        env_bad_ov = {
            **env_pub,
            MR.ENV_ROOT: str(bad_root),
            PL.LEASE_DIR_ENV: str(override),
        }

        # 1. Python lease admission refuses with INVALID_REGISTRATION parity.
        info_bad = PL.lease_namespace_info(env_bad_ov)
        self.assertFalse(info_bad["production_admissible"], info_bad)
        self.assertEqual(info_bad["code"], PL.CODE_LEASE_NAMESPACE_INVALID_REGISTRATION)
        self.assertEqual(info_bad["reason"], "invalid_machine_registration")
        with self.assertRaises(PL.LeaseNamespaceError) as ctx_bad:
            PL.lease_root(env_bad_ov)
        self.assertEqual(ctx_bad.exception.code, PL.CODE_LEASE_NAMESPACE_INVALID_REGISTRATION)
        with mock.patch.dict(os.environ, env_bad_ov, clear=True):
            with mock.patch.object(PL, "host_surface_files", lambda: []):
                with self.assertRaises(PL.LeaseNamespaceError) as ctx_vl:
                    PL.verification_lease(self.base, ticket="T-BADOV", wait_for_publication=0).__enter__()
                self.assertEqual(ctx_vl.exception.code, PL.CODE_LEASE_NAMESPACE_INVALID_REGISTRATION)

        # 2. Generation GC with reclaimable old generation fails closed and preserves all dirs.
        gc_bad = MR.gc_generations(bad_root, env=env_bad_ov)
        self.assertTrue(gc_bad.get("fail_closed"), gc_bad)
        self.assertEqual(gc_bad["removed"], [])
        self.assertEqual(gc_bad["lease_namespace_error"], "invalid_machine_registration")

        # 3. PowerShell publisher admission refuses with identical INVALID_REGISTRATION code.
        ps_bad_ov = self._run_ps_resolve_lease_dir(env_bad_ov)
        self.assertNotEqual(ps_bad_ov.returncode, 0, ps_bad_ov.stdout)
        self.assertIn("LEASE_NAMESPACE_INVALID_REGISTRATION", ps_bad_ov.stderr + ps_bad_ov.stdout)

        # 4. Installed (b3), rollback (b2), reclaimable (b1) generations and registration bytes preserved.
        self.assertTrue(b1_dir.is_dir(), "reclaimable old generation deleted under invalid registration")
        self.assertTrue(b2_dir.is_dir(), "rollback generation deleted under invalid registration")
        self.assertTrue(b3_dir.is_dir(), "installed generation deleted under invalid registration")
        self.assertEqual(reg_file.read_text(encoding="utf-8"), corrupt_reg_text)

    @unittest.skipUnless(os.name == "nt", "Windows GC target vs ENV_ROOT authority controls")
    def test_12_gc_explicit_root_contradicting_env_root_fails_closed_without_deletion(self) -> None:
        """SAIHANDOFF XI §3.1: gc_generations(target_root, env={SAIPEN_MACHINE_ROOT: other_root})
        must NEVER inspect other_root's lease domain to delete generations in target_root.
        Empty ENV_ROOT binds deterministically to target_root."""
        import shutil

        root_a = self.base / "RootA" / "SAIPEN"
        root_b = self.base / "RootB" / "SAIPEN"
        env_a = {**os.environ, MR.ENV_ROOT: str(root_a), "LOCALAPPDATA": str(self.local_vacster)}
        env_a.pop(PL.LEASE_DIR_ENV, None)
        env_b = {**os.environ, MR.ENV_ROOT: str(root_b), "LOCALAPPDATA": str(self.local_vacster)}
        env_b.pop(PL.LEASE_DIR_ENV, None)

        a1 = MR.install(self.src_g1, root_a, python=sys.executable, bundle_python=False, env=env_a)
        a2 = MR.install(self.src_g2, root_a, python=sys.executable, bundle_python=False, env=env_a)
        a3 = MR.install(self.src_g3, root_a, python=sys.executable, bundle_python=False, env=env_a)
        b1 = MR.install(self.src_g1, root_b, python=sys.executable, bundle_python=False, env=env_b)
        self.assertTrue(a1["ok"] and a2["ok"] and a3["ok"] and b1["ok"])

        # Re-seed reclaimable G1 in root_a AND pin it inside root_a's own shared lease dir.
        a1_tag = Path(a1["home"]).name
        a1_dir = root_a / "runtime" / a1_tag
        if not a1_dir.is_dir():
            shutil.copytree(a3["home"], a1_dir)
        # root_b has a completely valid, empty shared lease dir (no leases).
        # Calling gc_generations(root_a, env=env_b) MUST FAIL CLOSED and never delete a1_dir!
        gc_mismatch = MR.gc_generations(root_a, env=env_b)
        self.assertTrue(gc_mismatch.get("fail_closed"), gc_mismatch)
        self.assertEqual(gc_mismatch["removed"], [])
        self.assertEqual(gc_mismatch["lease_namespace_error"], "gc_target_root_authority_mismatch")
        self.assertTrue(a1_dir.is_dir(), "contradictory ENV_ROOT deleted generation from target root!")

        # Empty ENV_ROOT="" with explicit root binds deterministically to target root_a (not ProgramData).
        env_empty_root = {**env_a, MR.ENV_ROOT: ""}
        gc_bound = MR.gc_generations(root_a, env=env_empty_root)
        self.assertFalse(gc_bound.get("fail_closed"), gc_bound)
        self.assertIn(a1_tag, gc_bound["removed"])

    @unittest.skipUnless(os.name == "nt", "Windows Python/PowerShell lease parity controls")
    def test_13_python_powershell_registration_and_path_normalization_parity(self) -> None:
        """SAIHANDOFF XI §3.2: verify registration-state (case-sensitive runtime, strict int schema,
        non-directory root) and path-normalization (forward slashes, trailing slash, dot segments)
        parity between Python and PowerShell Resolve-LeaseDir."""
        env_base = {**os.environ, "LOCALAPPDATA": str(self.local_vacster)}
        env_base.pop(PL.LEASE_DIR_ENV, None)
        env_v = {**env_base, MR.ENV_ROOT: str(self.mr_root)}
        r1 = MR.install(self.src_g1, self.mr_root, python=sys.executable, bundle_python=False, env=env_v)
        self.assertTrue(r1["ok"], r1)
        shared = self.mr_root.parent / (self.mr_root.name + "-leases")

        # 1. Path normalization: trailing slash, forward slashes, and dot segment on MR_ROOT & LEASE_DIR.
        norm_variants = [
            (str(self.mr_root) + "\\", str(shared) + "\\"),
            (str(self.mr_root).replace("\\", "/") + "/", str(shared).replace("\\", "/") + "/"),
            (str(self.mr_root) + "\\.", str(shared) + "\\."),
        ]
        for mr_var, ov_var in norm_variants:
            env_var = {**env_base, MR.ENV_ROOT: mr_var, PL.LEASE_DIR_ENV: ov_var}
            py_info = PL.lease_namespace_info(env_var)
            self.assertTrue(py_info["production_admissible"], (mr_var, ov_var, py_info))
            ps_res = self._run_ps_resolve_lease_dir(env_var)
            self.assertEqual(ps_res.returncode, 0, (mr_var, ov_var, ps_res.stderr, ps_res.stdout))
            self.assertEqual(
                os.path.normcase(ps_res.stdout.strip()),
                os.path.normcase(str(PL.lease_root(env_var))),
            )

        # 2. Registration-state parity: uppercase hex in runtime, string/bool schema, file-as-root.
        bad_payloads = [
            {"kind": "saipen-machine-runtime", "schema": 1, "runtime": "runtime/ABCDEF0123456789"},
            {"kind": "saipen-machine-runtime", "schema": "1", "runtime": "runtime/0123456789abcdef"},
            {"kind": "saipen-machine-runtime", "schema": True, "runtime": "runtime/0123456789abcdef"},
            {"kind": "SAIPEN-MACHINE-RUNTIME", "schema": 1, "runtime": "runtime/0123456789abcdef"},
        ]
        for idx, payload in enumerate(bad_payloads):
            root_i = self.base / f"ParityBad-{idx}" / "SAIPEN"
            root_i.mkdir(parents=True, exist_ok=True)
            (root_i / MR.REGISTRATION).write_text(json.dumps(payload), encoding="utf-8")
            env_i = {**env_base, MR.ENV_ROOT: str(root_i)}
            info_i = PL.lease_namespace_info(env_i)
            self.assertEqual(info_i["registration_state"], "invalid", (payload, info_i))
            self.assertFalse(info_i["production_admissible"], (payload, info_i))
            ps_i = self._run_ps_resolve_lease_dir(env_i)
            self.assertNotEqual(ps_i.returncode, 0, (payload, ps_i.stdout))
            self.assertIn("LEASE_NAMESPACE_INVALID_REGISTRATION", ps_i.stderr + ps_i.stdout)

        file_root = self.base / "FileAsRoot"
        file_root.write_text("not a dir", encoding="utf-8")
        env_file = {**env_base, MR.ENV_ROOT: str(file_root)}
        self.assertEqual(PL.lease_namespace_info(env_file)["registration_state"], "invalid")
        ps_file = self._run_ps_resolve_lease_dir(env_file)
        self.assertNotEqual(ps_file.returncode, 0, ps_file.stdout)
        self.assertIn("LEASE_NAMESPACE_INVALID_REGISTRATION", ps_file.stderr + ps_file.stdout)


if __name__ == "__main__":
    unittest.main()
