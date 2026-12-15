"""T-2321 / SAIHANDOFF XXII: updater rollback and pending-install safety.

Real file-level controls: a verification launch error, timeout, malformed
output or state-persistence failure after the live replacement must restore the
previous binary; a crash marker is recovered; a fresh cached discovery whose
latest version is unapplied still stages; failures are retried only after the
bounded deadline; an installed-newer version is never downgraded; a staging
directory without the producer marker is never deleted.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import rust_anything_update as R  # noqa: E402
from saipen_engine.lock import FileWriterLock  # noqa: E402

CHECKSUM = "a" * 64


def refreshed(binary, **kwargs):
    return {"ok": True, "code": "INTEGRATIONS_REFRESHED", "agents": ["codex"]}


def ok_bin(argv, **kwargs):
    if "analyze" in argv:
        return SimpleNamespace(returncode=0, stdout="{}", stderr="")
    return SimpleNamespace(returncode=0, stdout="rust-anything 9.9.9", stderr="")


def wrong_bin(argv, **kwargs):
    return SimpleNamespace(returncode=0, stdout="rust-anything 0.0.0", stderr="")


def cargo_ok(argv, **kwargs):
    root = Path(argv[argv.index("--root") + 1])
    binary = root / "bin" / "rust-anything.exe"
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_bytes(b"NEW-BINARY")
    return SimpleNamespace(returncode=0, stdout="installed", stderr="")


class ActivationRollbackTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="t2321-act-"))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.live = self.base / "live" / "rust-anything.exe"
        self.live.parent.mkdir(parents=True)
        self.live.write_bytes(b"OLD-BINARY")
        self.staged = self.base / "candidate.exe"
        self.staged.write_bytes(b"NEW-BINARY")
        self.rollback = self.base / "rollback"
        self.state = self.base / "state.json"

    def activate(self, run) -> dict:
        return R.activate(
            self.staged, "9.9.9", previous_version="1.4.0",
            target=self.live, rollback_root=self.rollback,
            state_path=self.state, run=run,
        )

    def test_a_launch_error_restores_the_previous_binary(self):
        def raising(argv, **kwargs):
            raise OSError("cannot launch")

        result = self.activate(raising)
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["code"], "ACTIVATION_ROLLED_BACK", result)
        self.assertTrue(result["restored"], result)
        self.assertEqual(self.live.read_bytes(), b"OLD-BINARY")
        self.assertFalse(R._activation_marker(self.live).exists())

    def test_a_verification_timeout_restores_the_previous_binary(self):
        def timeout(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, 1)

        result = self.activate(timeout)
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["code"], "ACTIVATION_ROLLED_BACK", result)
        self.assertEqual(self.live.read_bytes(), b"OLD-BINARY")

    def test_malformed_output_restores_the_previous_binary(self):
        def garbage(argv, **kwargs):
            return SimpleNamespace(returncode=0, stdout="not-a-version", stderr="")

        result = self.activate(garbage)
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["code"], "ACTIVATION_ROLLED_BACK", result)
        self.assertEqual(self.live.read_bytes(), b"OLD-BINARY")

    def test_a_state_persistence_failure_restores_the_previous_binary(self):
        with mock.patch.object(R, "save_state", side_effect=OSError("disk full")):
            result = self.activate(ok_bin)
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["code"], "ACTIVATION_ROLLED_BACK", result)
        self.assertTrue(result["restored"], result)
        self.assertEqual(self.live.read_bytes(), b"OLD-BINARY")

    def test_a_failed_first_installation_removes_the_unverified_candidate(self):
        self.live.unlink()
        result = self.activate(wrong_bin)
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["code"], "ACTIVATION_ROLLED_BACK_NO_PREVIOUS", result)
        self.assertTrue(result["removed"], result)
        self.assertFalse(self.live.exists())

    def test_a_missing_pending_backup_blocks_a_new_baseline(self):
        self.live.write_bytes(b"UNVERIFIED")
        marker = R._activation_marker(self.live)
        marker.write_text(json.dumps({
            "staged": str(self.staged), "backup": str(self.rollback / "gone.exe"),
            "version": "9.9.9", "previous_version": "1.4.0", "had_previous": True,
        }), encoding="utf-8")
        result = R.activate(
            self.staged, "9.9.9", previous_version="1.4.0",
            target=self.live, rollback_root=self.rollback,
            state_path=self.state, run=ok_bin,
        )
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["code"], "ACTIVATION_RECOVERY_REQUIRED", result)
        self.assertEqual(self.live.read_bytes(), b"UNVERIFIED")
        self.assertTrue(marker.exists(), "the only recovery information must survive")

    def test_a_malformed_pending_marker_blocks_a_new_baseline(self):
        self.live.write_bytes(b"UNVERIFIED")
        marker = R._activation_marker(self.live)
        marker.write_text("{not-json", encoding="utf-8")
        result = R.activate(
            self.staged, "9.9.9", previous_version="1.4.0",
            target=self.live, rollback_root=self.rollback,
            state_path=self.state, run=ok_bin,
        )
        self.assertEqual(result["code"], "ACTIVATION_RECOVERY_REQUIRED", result)
        self.assertTrue(marker.exists(), result)

    def test_a_settled_activation_after_persistence_is_not_rolled_back(self):
        self.live.write_bytes(b"NEW-BINARY")
        self.state.write_text(json.dumps({
            "current_version": "9.9.9", "binary_sha256": R._sha256(self.live),
        }), encoding="utf-8")
        marker = R._activation_marker(self.live)
        marker.write_text(json.dumps({
            "staged": str(self.staged), "backup": str(self.rollback / "old.exe"),
            "version": "9.9.9", "previous_version": "1.4.0", "had_previous": True,
        }), encoding="utf-8")
        result = R.recover_pending_activation(self.live, state_path=self.state)
        self.assertTrue(result.get("settled"), result)
        self.assertEqual(self.live.read_bytes(), b"NEW-BINARY")
        self.assertFalse(marker.exists())

    def test_a_crash_marker_restores_the_previous_binary(self):
        self.live.write_bytes(b"NEW-BINARY")
        backup = self.rollback / "1.4.0" / "rust-anything.exe"
        backup.parent.mkdir(parents=True)
        backup.write_bytes(b"OLD-BINARY")
        R._activation_marker(self.live).write_text(json.dumps({
            "staged": str(self.staged), "backup": str(backup),
            "version": "9.9.9", "previous_version": "1.4.0",
            "had_previous": True,
        }), encoding="utf-8")
        result = R.recover_pending_activation(self.live)
        self.assertTrue(result.get("recovered"), result)
        self.assertTrue(result.get("restored"), result)
        self.assertEqual(self.live.read_bytes(), b"OLD-BINARY")
        self.assertFalse(R._activation_marker(self.live).exists())


class PendingInstallTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="t2321-pending-"))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.live = self.base / "live" / "rust-anything.exe"
        self.live.parent.mkdir(parents=True)
        self.live.write_bytes(b"OLD-BINARY")
        self.rollback = self.base / "rollback"
        self.state = self.base / "state.json"
        self.now = datetime.now(timezone.utc).replace(microsecond=0)

    def write_state(self, **fields) -> None:
        data = {
            "current_version": "1.4.0",
            "last_check_utc": R._utc(self.now),
            "latest_version": "9.9.9",
            "checksum": CHECKSUM,
        }
        data.update(fields)
        self.state.write_text(json.dumps(data), encoding="utf-8")

    def apply(self, *, now, cargo=cargo_ok, fetch=None, refresh=refreshed):
        return R.apply(
            self.state, staging_root=self.base / "staging", now=now,
            fetch=fetch or (lambda: {"version": "9.9.9", "checksum": CHECKSUM}),
            run_cargo=cargo, run_bin=ok_bin,
            target=self.live, rollback_root=self.rollback,
            refresh=refresh,
        )

    def test_a_fresh_cached_discovery_still_installs_the_pending_candidate(self):
        self.write_state()
        calls = []

        def cargo(argv, **kwargs):
            calls.append(argv)
            return cargo_ok(argv, **kwargs)

        result = self.apply(now=self.now, cargo=cargo)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["code"], "ACTIVATED", result)
        self.assertEqual(len(calls), 1, calls)
        self.assertEqual(self.live.read_bytes(), b"NEW-BINARY")

    def test_a_successful_activation_refreshes_the_version_matched_integrations(self):
        self.write_state()
        seen = []

        def refresh(binary, **kwargs):
            seen.append(binary)
            return {"ok": True, "code": "INTEGRATIONS_REFRESHED", "agents": ["codex"]}

        result = R.apply(
            self.state, staging_root=self.base / "staging", now=self.now,
            fetch=lambda: {"version": "9.9.9", "checksum": CHECKSUM},
            run_cargo=cargo_ok, run_bin=ok_bin, target=self.live,
            rollback_root=self.rollback, refresh=refresh,
        )
        self.assertEqual(result["code"], "ACTIVATED", result)
        self.assertEqual(result["integrations"]["code"], "INTEGRATIONS_REFRESHED", result)
        self.assertEqual(len(seen), 1, seen)
        self.assertEqual(Path(seen[0]), self.live)

    def test_an_integration_refresh_failure_keeps_the_verified_binary(self):
        self.write_state()
        result = R.apply(
            self.state, staging_root=self.base / "staging", now=self.now,
            fetch=lambda: {"version": "9.9.9", "checksum": CHECKSUM},
            run_cargo=cargo_ok, run_bin=ok_bin, target=self.live,
            rollback_root=self.rollback,
            refresh=lambda binary, **kwargs: {
                "ok": False, "code": "INTEGRATIONS_REFRESH_FAILED", "detail": "no host"
            },
        )
        self.assertEqual(result["code"], "ACTIVATED", result)
        self.assertFalse(result["integrations"]["ok"], result)
        self.assertEqual(self.live.read_bytes(), b"NEW-BINARY")

    def test_a_concurrent_updater_cannot_race_the_installation(self):
        self.write_state()
        lock = FileWriterLock(
            self.state.parent / ".rust-anything-update.lock", self.state.parent
        )
        lock.acquire()
        self.addCleanup(lock.release)
        calls = []

        def cargo(argv, **kwargs):
            calls.append(argv)
            return cargo_ok(argv, **kwargs)

        result = self.apply(now=self.now, cargo=cargo)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["code"], "UPDATE_BUSY", result)
        self.assertEqual(calls, [], "the busy owner staged nothing")
        self.assertEqual(self.live.read_bytes(), b"OLD-BINARY")

    def test_a_failed_integration_refresh_is_durably_pending_and_retried(self):
        self.write_state()
        calls = []

        def refresh(binary, **kwargs):
            calls.append("refresh")
            if len(calls) == 1:
                return {"ok": False, "code": "INTEGRATIONS_REFRESH_FAILED", "detail": "host down"}
            return {"ok": True, "code": "INTEGRATIONS_REFRESHED"}

        cargo = []

        def cargo_run(argv, **kwargs):
            cargo.append(argv)
            return cargo_ok(argv, **kwargs)

        first = self.apply(now=self.now, cargo=cargo_run, refresh=refresh)
        self.assertEqual(first["code"], "ACTIVATED", first)
        self.assertFalse(first["integrations"]["ok"], first)
        self.assertEqual(first["pending_integrations"]["version"], "9.9.9", first)
        second = self.apply(now=self.now + timedelta(minutes=1), cargo=cargo_run, refresh=refresh)
        self.assertEqual(second["code"], "INTEGRATIONS_RETRY_BACKOFF", second)
        self.assertEqual(len(calls), 1, calls)
        third = self.apply(now=self.now + timedelta(hours=2), cargo=cargo_run, refresh=refresh)
        self.assertEqual(third["code"], "INTEGRATIONS_REFRESHED", third)
        self.assertEqual(len(calls), 2, calls)
        self.assertEqual(len(cargo), 1, "the same binary is not reinstalled to refresh skills")
        self.assertNotIn("pending_integrations", json.loads(self.state.read_text(encoding="utf-8")))

    def test_a_failed_stage_is_retried_only_after_the_bounded_deadline(self):
        self.write_state()
        calls = []

        def failing(argv, **kwargs):
            calls.append(argv)
            return SimpleNamespace(returncode=101, stdout="", stderr="cargo failed")

        first = self.apply(now=self.now, cargo=failing)
        self.assertFalse(first["ok"], first)
        self.assertEqual(first["code"], "UPDATE_FAILED_KEPT_CURRENT", first)
        self.assertEqual(len(calls), 1)
        second = self.apply(now=self.now + timedelta(minutes=1), cargo=failing)
        self.assertEqual(second["code"], "RETRY_BACKOFF", second)
        self.assertEqual(len(calls), 1, "no retry before the deadline")
        third = self.apply(now=self.now + timedelta(hours=2), cargo=failing)
        self.assertEqual(third["code"], "UPDATE_FAILED_KEPT_CURRENT", third)
        self.assertEqual(len(calls), 2, "the deadline released one retry")

    def test_an_installed_newer_version_is_not_downgraded(self):
        self.write_state(latest_version="1.4.0", current_version="5.1.1")
        result = self.apply(now=self.now)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["code"], "CURRENT_NEWER", result)
        self.assertEqual(self.live.read_bytes(), b"OLD-BINARY")

    def test_offline_keeps_the_pending_candidate_named(self):
        self.write_state(last_check_utc=R._utc(self.now - timedelta(hours=25)))

        def offline():
            raise OSError("network down")

        result = self.apply(now=self.now, fetch=offline)
        self.assertEqual(result["code"], "OFFLINE", result)
        self.assertEqual(result.get("pending_version"), "9.9.9", result)
        self.assertEqual(self.live.read_bytes(), b"OLD-BINARY")

    def test_explicit_rollback_restores_the_retained_version(self):
        previous = self.rollback / "1.4.0" / "rust-anything.exe"
        previous.parent.mkdir(parents=True)
        previous.write_bytes(b"OLD-ROLLBACK")

        def rollback_runner(argv, **kwargs):
            return SimpleNamespace(returncode=0, stdout="rust-anything 1.4.0", stderr="")

        result = R.rollback(
            self.state, version="1.4.0", target=self.live,
            rollback_root=self.rollback, run=rollback_runner,
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["code"], "ROLLED_BACK", result)
        self.assertEqual(self.live.read_bytes(), b"OLD-ROLLBACK")


class MaintenanceInvocationTests(unittest.TestCase):
    """The production improve owner is the single scheduled invocation."""

    def test_a_real_assignment_runs_one_dependency_move(self):
        from saipen import _run_dependency_maintenance

        with mock.patch(
            "rust_anything_update.apply",
            return_value={
                "ok": True, "code": "CACHED", "current_version": "5.1.1",
                "latest_version": "5.1.1", "pending_version": None,
                "retry_after_utc": None, "detail": "fresh cache", "extra": "noise",
            },
        ) as applied:
            result = _run_dependency_maintenance(False)
        applied.assert_called_once_with()
        self.assertEqual(result["code"], "CACHED", result)
        self.assertNotIn("extra", result)

    def test_a_dry_run_never_touches_the_machine(self):
        from saipen import _run_dependency_maintenance

        with mock.patch("rust_anything_update.apply") as applied:
            result = _run_dependency_maintenance(True)
        applied.assert_not_called()
        self.assertIsNone(result)

    def test_an_unavailable_updater_does_not_block_the_assignment(self):
        from saipen import _run_dependency_maintenance

        with mock.patch("rust_anything_update.apply", side_effect=OSError("missing")):
            result = _run_dependency_maintenance(False)
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["code"], "DEPENDENCY_MAINTENANCE_UNAVAILABLE", result)

    def test_continue_fallthrough_never_runs_dependency_maintenance(self):
        import contextlib
        import io
        import saipen as saipen_cli
        from test_t1497_turn_entry_telegrams import healthy

        root = Path(healthy(self))
        buf = io.StringIO()
        with (
            mock.patch.object(
                saipen_cli,
                "_run_dependency_maintenance",
                side_effect=AssertionError("cc must never invoke dependency maintenance"),
            ) as dep_maint,
            contextlib.redirect_stdout(buf),
        ):
            rc = saipen_cli._continue_improve_fallthrough(
                root, True, False, {"ok": True}, [], [], None
            )
        self.assertEqual(rc, 0, buf.getvalue())
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload.get("ok"), payload)
        self.assertIsNone(payload.get("dependency_maintenance"))
        dep_maint.assert_not_called()



class StagingSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="t2321-stage-"))
        self.addCleanup(shutil.rmtree, self.base, True)

    def test_an_unowned_existing_directory_is_never_deleted(self):
        target = self.base / "user-data"
        target.mkdir()
        user_file = target / "keep.txt"
        user_file.write_text("operator bytes", encoding="utf-8")
        result = R.stage("9.9.9", target, run=cargo_ok)
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["code"], "STAGING_TARGET_UNOWNED", result)
        self.assertEqual(user_file.read_text(encoding="utf-8"), "operator bytes")

    def test_an_owned_staging_root_is_reused(self):
        target = self.base / "staging"
        first = R.stage("9.9.9", target, run=cargo_ok)
        self.assertTrue(first["ok"], first)
        second = R.stage("9.9.9", target, run=cargo_ok)
        self.assertTrue(second["ok"], second)

    def test_the_cached_crate_checksum_is_bound_when_present(self):
        cargo_home = self.base / "cargo"
        crate = cargo_home / "registry" / "cache" / "index.test" / "rust-anything-9.9.9.crate"
        crate.parent.mkdir(parents=True)
        body = b"crate-bytes"
        crate.write_bytes(body)
        digest = hashlib.sha256(body).hexdigest()
        with mock.patch.dict("os.environ", {"CARGO_HOME": str(cargo_home)}):
            ok, detail = R._verified_cached_crate("9.9.9", digest)
            self.assertTrue(ok, detail)
            bad, bad_detail = R._verified_cached_crate("9.9.9", "0" * 64)
        self.assertFalse(bad, bad_detail)
        self.assertIn("!=", bad_detail)

    def test_forged_or_relocated_staging_marker_is_refused(self):
        target = self.base / "forged"
        target.mkdir()
        keep = target / "important.txt"
        keep.write_text("keep-me", encoding="utf-8")
        # Empty marker filename alone is NOT ownership.
        (target / R.STAGING_MARKER).write_text("", encoding="utf-8")
        res1 = R.stage("9.9.9", target, run=cargo_ok)
        self.assertEqual(res1["code"], "STAGING_TARGET_UNOWNED", res1)
        self.assertEqual(keep.read_text(encoding="utf-8"), "keep-me")
        # Marker copied from another directory is NOT ownership of this target.
        (target / R.STAGING_MARKER).write_text(
            json.dumps({"schema": 1, "producer": R.TOOL, "staging_root": str(self.base / "other")}),
            encoding="utf-8",
        )
        res2 = R.stage("9.9.9", target, run=cargo_ok)
        self.assertEqual(res2["code"], "STAGING_TARGET_UNOWNED", res2)
        self.assertEqual(keep.read_text(encoding="utf-8"), "keep-me")
        # Boundary escape is refused.
        outside = self.base / "outside-boundary"
        res3 = R.stage("9.9.9", outside, allowed_parent=self.base / "deps", run=cargo_ok)
        self.assertEqual(res3["code"], "STAGING_TARGET_UNOWNED", res3)


class HandoffXXIIIUpdaterHardeningTests(unittest.TestCase):
    """SRC-487 §§3, 4, 5: backup hash verification, marker unlink failure,
    integration validation/unsupported distinction, truthful restore failure,
    rollback lock/transaction, durable declaration, and strict SemVer."""

    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="t2324-upd-"))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.live = self.base / "live" / "rust-anything.exe"
        self.live.parent.mkdir(parents=True)
        self.live.write_bytes(b"OLD-BINARY")
        self.staged = self.base / "candidate.exe"
        self.staged.write_bytes(b"NEW-BINARY")
        self.rollback = self.base / "rollback"
        self.state = self.base / "state.json"
        self.decl = self.base / "DEPENDENCIES.json"
        self.now = datetime.now(timezone.utc).replace(microsecond=0)

    def test_corrupted_backup_hash_mismatch_is_refused_and_marker_preserved(self):
        self.live.write_bytes(b"UNVERIFIED")
        backup = self.rollback / "1.4.0" / "rust-anything.exe"
        backup.parent.mkdir(parents=True)
        backup.write_bytes(b"TAMPERED-BACKUP")
        marker = R._activation_marker(self.live)
        marker.write_text(
            json.dumps(
                {
                    "staged": str(self.staged),
                    "backup": str(backup),
                    "backup_sha256": hashlib.sha256(b"OLD-BINARY").hexdigest(),
                    "version": "9.9.9",
                    "previous_version": "1.4.0",
                    "had_previous": True,
                }
            ),
            encoding="utf-8",
        )
        rec = R.recover_pending_activation(self.live, state_path=self.state)
        self.assertTrue(rec["unresolved"], rec)
        self.assertIn("hash mismatch", rec["detail"])
        self.assertTrue(marker.exists())
        self.assertEqual(self.live.read_bytes(), b"UNVERIFIED")

    def test_marker_unlink_failure_after_state_persistence_does_not_rollback(self):
        self.live.write_bytes(b"NEW-BINARY")
        self.state.write_text(
            json.dumps({"current_version": "9.9.9", "binary_sha256": R._sha256(self.live)}),
            encoding="utf-8",
        )
        marker = R._activation_marker(self.live)
        marker.write_text(
            json.dumps(
                {
                    "staged": str(self.staged),
                    "backup": str(self.rollback / "old.exe"),
                    "version": "9.9.9",
                    "previous_version": "1.4.0",
                    "had_previous": True,
                }
            ),
            encoding="utf-8",
        )
        with mock.patch.object(Path, "unlink", side_effect=OSError("locked")):
            rec = R.recover_pending_activation(self.live, state_path=self.state)
        self.assertTrue(rec.get("settled"), rec)
        self.assertTrue(rec.get("unresolved"), rec)
        self.assertEqual(self.live.read_bytes(), b"NEW-BINARY")
        self.assertTrue(marker.exists())

    def test_apply_never_collapses_restore_failed_into_kept_current(self):
        self.state.write_text(
            json.dumps(
                {
                    "current_version": "1.4.0",
                    "last_check_utc": R._utc(self.now),
                    "latest_version": "9.9.9",
                    "checksum": CHECKSUM,
                }
            ),
            encoding="utf-8",
        )

        def broken_activate(*args, **kwargs):
            self.live.write_bytes(b"CORRUPTED-LIVE")
            return {
                "ok": False,
                "code": "ACTIVATION_RESTORE_FAILED",
                "version": "9.9.9",
                "restored": False,
                "removed": False,
                "detail": "restore failed",
            }

        with mock.patch.object(R, "activate", side_effect=broken_activate):
            result = R.apply(
                self.state,
                staging_root=self.base / "staging",
                now=self.now,
                fetch=lambda: {"version": "9.9.9", "checksum": CHECKSUM},
                run_cargo=cargo_ok,
                run_bin=ok_bin,
                target=self.live,
                rollback_root=self.rollback,
                refresh=refreshed,
            )
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["code"], "ACTIVATION_RESTORE_FAILED", result)
        self.assertFalse(result.get("current_retained"), result)

    def test_rollback_participates_in_owner_lock_and_pending_activation(self):
        prev = self.rollback / "1.4.0" / "rust-anything.exe"
        prev.parent.mkdir(parents=True)
        prev.write_bytes(b"OLD-ROLLBACK")
        lock = FileWriterLock(self.state.parent / ".rust-anything-update.lock", self.state.parent)
        lock.acquire()
        try:
            busy = R.rollback(
                self.state,
                version="1.4.0",
                target=self.live,
                rollback_root=self.rollback,
                run=lambda argv, **kw: SimpleNamespace(returncode=0, stdout="rust-anything 1.4.0", stderr=""),
            )
        finally:
            lock.release()
        self.assertFalse(busy["ok"], busy)
        self.assertEqual(busy["code"], "UPDATE_BUSY", busy)

    def test_durable_declaration_updated_on_activation_and_rollback(self):
        self.state.write_text(
            json.dumps(
                {
                    "current_version": "1.4.0",
                    "last_check_utc": R._utc(self.now),
                    "latest_version": "9.9.9",
                    "checksum": CHECKSUM,
                }
            ),
            encoding="utf-8",
        )
        applied = R.apply(
            self.state,
            staging_root=self.base / "staging",
            now=self.now,
            fetch=lambda: {"version": "9.9.9", "checksum": CHECKSUM},
            run_cargo=cargo_ok,
            run_bin=ok_bin,
            target=self.live,
            rollback_root=self.rollback,
            declaration_path=self.decl,
            refresh=refreshed,
        )
        self.assertEqual(applied["code"], "ACTIVATED", applied)
        declared = R.dependency_declaration(self.decl)
        self.assertEqual(declared["version"], "9.9.9", declared)
        self.assertEqual(declared["checksum"], CHECKSUM, declared)
        rolled = R.rollback(
            self.state,
            version="1.4.0",
            target=self.live,
            rollback_root=self.rollback,
            declaration_path=self.decl,
            run=lambda argv, **kw: SimpleNamespace(returncode=0, stdout="rust-anything 1.4.0", stderr=""),
        )
        self.assertEqual(rolled["code"], "ROLLED_BACK", rolled)
        self.assertEqual(R.dependency_declaration(self.decl)["version"], "1.4.0")

    def test_integration_refresh_validates_result_and_distinguishes_unsupported(self):
        failed = R.refresh_host_integrations(
            self.live,
            run=lambda argv, **kw: SimpleNamespace(
                returncode=0, stdout=json.dumps({"ok": False, "failed": ["codex"]}), stderr=""
            ),
        )
        self.assertFalse(failed["ok"], failed)
        self.assertEqual(failed["code"], "INTEGRATIONS_REFRESH_FAILED", failed)

        unsupported = R.refresh_host_integrations(
            self.live,
            run=lambda argv, **kw: SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"ok": True, "status": "unsupported", "unsupported": ["unknown-host"]}),
                stderr="",
            ),
        )
        self.assertTrue(unsupported["ok"], unsupported)
        self.assertEqual(unsupported["code"], "INTEGRATIONS_UNSUPPORTED", unsupported)
        self.assertFalse(unsupported["supported"], unsupported)

    def test_semver_ordering_rejects_prereleases_and_malformed_versions(self):
        self.assertFalse(R._is_newer("5.1.1-alpha.1", "5.1.1"))
        self.assertFalse(R._is_newer("5.1.2-rc.1", "5.1.1"))
        self.assertTrue(R._is_newer("5.1.1", "5.1.1-rc.1"))
        self.assertTrue(R._is_newer("5.1.2", "5.1.1"))
        self.assertFalse(R._is_newer("garbage", "5.1.1"))
        self.assertFalse(R._is_newer("5.1", "5.1.1"))
        self.assertTrue(R._is_newer("5.1.1-alpha.2", "5.1.1-alpha.1", allow_prerelease=True))

        # Malformed upstream version is rejected by apply.
        self.state.write_text(
            json.dumps(
                {
                    "current_version": "5.1.1",
                    "last_check_utc": R._utc(self.now),
                    "latest_version": "not-a-semver",
                    "checksum": CHECKSUM,
                }
            ),
            encoding="utf-8",
        )
        bad = R.apply(
            self.state, staging_root=self.base / "s1", now=self.now,
            target=self.live, rollback_root=self.rollback,
        )
        self.assertEqual(bad["code"], "INVALID_UPSTREAM_VERSION", bad)

        # Prerelease upstream version is skipped on stable channel.
        self.state.write_text(
            json.dumps(
                {
                    "current_version": "5.1.1",
                    "last_check_utc": R._utc(self.now),
                    "latest_version": "5.2.0-beta.1",
                    "checksum": CHECKSUM,
                }
            ),
            encoding="utf-8",
        )
        pre = R.apply(
            self.state, staging_root=self.base / "s2", now=self.now,
            target=self.live, rollback_root=self.rollback,
        )
        self.assertEqual(pre["code"], "PRERELEASE_SKIPPED", pre)


if __name__ == "__main__":
    unittest.main()
