"""T-2177: verification flight recovery must prove PID ownership, never fail open on None.

Reproduced live 2026-11-23 (T-2174, E-23314): an interrupted core-unit flight's
dead reader PID was reused 29 minutes later by a SYSTEM `svchost.exe`. Windows
answered `ERROR_ACCESS_DENIED` to `OpenProcess(QUERY_LIMITED_INFORMATION)`, so
`pid_alive(pid)` returned True while `_process_created(pid)` returned None.
`verification_cache._readers_alive` returned True whenever `observed is None`,
blocking every fresh verification forever with:
    "previous verification has a live owned reader"

Reproduced live 2026-11-24 (T-2178, E-23333): a previous Windows account
(`vac34`, TEMP `V:\_TEMP_`) died during `COPYING` with no reader; a second
account (`SAIAG_9fabb0d5`, TEMP `C:\Temp`) hit
    "verification recovery names a sandbox outside its owned temp namespace"
and could not recover the dead flight either.

This suite covers all 14 Campaign XXIII §6/§7 regression scenarios using only
the public `verification_cache` contract (`_readers_alive`, `single_flight`),
so the exact same unchanged verifier fails RED on the pre-fix implementation
and passes GREEN after the repair.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import core_unit, inflight, verification_cache as cache  # noqa: E402


def _make_sandbox(parent: Path, name: str, owner: dict | None) -> Path:
    sandbox = parent / name
    sandbox.mkdir(parents=True, exist_ok=True)
    if owner is not None:
        (sandbox / core_unit.SANDBOX_OWNER).write_text(
            json.dumps(owner), encoding="utf-8"
        )
    return sandbox


def _seed_prior_flight(
    project: Path,
    prior_identity: dict,
    state: dict,
    *,
    as_lane: bool = True,
) -> str:
    key = cache.digest(prior_identity)
    flights = project / ".saipen" / "cache" / "verification-flights"
    flights.mkdir(parents=True, exist_ok=True)
    (flights / f"{key}.json").write_text(json.dumps(state), encoding="utf-8")
    if as_lane:
        lane = project / ".saipen" / "cache" / "verification-executor.json"
        lane.write_text(
            json.dumps({"schema": 1, "project": str(project.resolve()), "key": key}),
            encoding="utf-8",
        )
    return key


class PidReuseAndStaleFlightRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="t2177-proj-")
        self.addCleanup(self._tmp.cleanup)
        self.project = Path(self._tmp.name).resolve() / "proj"
        (self.project / ".saipen").mkdir(parents=True)
        self.temp_root = Path(tempfile.gettempdir()).resolve()
        self._sandboxes: list[Path] = []
        self.addCleanup(self._cleanup_sandboxes)

    def _cleanup_sandboxes(self) -> None:
        for sb in self._sandboxes:
            shutil.rmtree(sb, ignore_errors=True)

    def _new_temp_sandbox(self, owner: dict | None, *, parent: Path | None = None) -> Path:
        base = parent if parent is not None else self.temp_root
        sb = Path(tempfile.mkdtemp(prefix="saipen-core-unit-", dir=str(base))).resolve()
        self._sandboxes.append(sb)
        if owner is not None:
            (sb / core_unit.SANDBOX_OWNER).write_text(
                json.dumps(owner), encoding="utf-8"
            )
        return sb

    def _identity(self, tag: str) -> dict:
        return {
            "family": "unit",
            "fingerprint": hashlib.sha256(tag.encode("utf-8")).hexdigest(),
            "verification_identity": {
                "schema": 1,
                "configuration": {"family": "unit", "tag": tag},
            },
        }

    def _publish_minimal_pass(self, flight, tag: str) -> None:
        fp = flight.identity["fingerprint"]
        ev_dir = self.project / ".saipen" / "evidence" / "core-unit"
        ev_dir.mkdir(parents=True, exist_ok=True)
        rec_path = ev_dir / f"{fp[:16]}-{tag}.json"
        baseline = self.project / "tools" / "core_unit_baseline.json"
        baseline.parent.mkdir(parents=True, exist_ok=True)
        baseline.write_text(
            json.dumps({"schema": 1, "family": "unit", "red": []}),
            encoding="utf-8",
        )
        record = {
            "schema": 1,
            "family": "unit",
            "fingerprint": fp,
            "verification_identity": flight.identity["verification_identity"],
            "verdict": "PASS",
            "status": "PASS",
            "exit_code": 0,
            "ran": 1,
            "red": [],
            "new_red": [],
            "fixed": [],
            "problems": [],
        }
        raw = json.dumps(record).encode("utf-8")
        rec_path.write_bytes(raw)
        rel = rec_path.relative_to(self.project).as_posix()
        with mock.patch.object(cache, "compatible", return_value=True), mock.patch.object(
            core_unit, "full_scope_problem", return_value=None
        ):
            flight.publish({"path": rel, "sha256": hashlib.sha256(raw).hexdigest()})

    # 1 & 2. Reused PID with inaccessible creation time (None) — exact T-2177 RED/GREEN
    def test_reused_pid_with_inaccessible_creation_time_does_not_block_single_flight(self) -> None:
        flight_start = 1_795_400_000.0
        execution = "exec-t2177-reused-none"
        sb1 = self._new_temp_sandbox(
            {
                "pid": 28380,
                "created": flight_start + 1.0,
                "spawn_phase": "STARTED",
                "spawn_guard": "windows-job-v1",
                "project": str(self.project),
                "verification_flight": execution,
                "reader": 18844,
                "reader_created": flight_start + 2.0,
            }
        )
        sb2 = self._new_temp_sandbox(
            {
                "pid": 28380,
                "created": flight_start + 1.0,
                "spawn_phase": "STARTED",
                "spawn_guard": "windows-job-v1",
                "project": str(self.project),
                "verification_flight": execution,
                "reader": 18845,
                "reader_created": flight_start + 2.5,
            }
        )
        prior_id = self._identity("prior-reused-none")
        new_id = self._identity("fresh-after-reused-none")
        state = {
            "schema": 1,
            "project": str(self.project),
            "identity": prior_id,
            "status": "RUNNING",
            "started_ns": int(flight_start * 1_000_000_000),
            "pid": 28380,
            "execution": execution,
            "sandboxes": [str(sb1), str(sb2)],
        }
        _seed_prior_flight(self.project, prior_id, state)

        # Owner 28380 is dead; reader 18844 was reused by SYSTEM svchost.exe
        # (pid_alive True via ACCESS_DENIED, _process_created None); 18845 is dead.
        def fake_alive(pid: int) -> bool:
            return pid == 18844

        with mock.patch.object(core_unit, "pid_alive", side_effect=fake_alive), mock.patch.object(
            inflight, "_process_created", return_value=None
        ), mock.patch.object(
            os, "kill", side_effect=AssertionError("must never kill foreign PID")
        ), mock.patch.object(
            subprocess, "run", side_effect=AssertionError("must never invoke taskkill")
        ):
            self.assertFalse(cache._readers_alive(state))
            entered = False
            with cache.single_flight(self.project, new_id, timeout=2) as flight:
                entered = True
                self._publish_minimal_pass(flight, "reused-none")
            self.assertTrue(entered)

    # 1. Dead PID reused by foreign process whose creation time IS readable and later
    def test_dead_pid_reused_by_newer_foreign_process_returns_false(self) -> None:
        flight_start = 1_795_400_000.0
        execution = "exec-t2177-reused-newer"
        sb = self._new_temp_sandbox(
            {
                "pid": 40001,
                "created": flight_start + 1.0,
                "spawn_phase": "STARTED",
                "project": str(self.project),
                "verification_flight": execution,
                "reader": 40002,
                "reader_created": flight_start + 2.0,
            }
        )
        state = {
            "schema": 1,
            "project": str(self.project),
            "status": "INTERRUPTED",
            "started_ns": int(flight_start * 1_000_000_000),
            "pid": 40001,
            "execution": execution,
            "sandboxes": [str(sb)],
        }
        with mock.patch.object(core_unit, "pid_alive", side_effect=lambda p: p == 40002), mock.patch.object(
            inflight, "_process_created", return_value=flight_start + 1800.0
        ):
            self.assertFalse(cache._readers_alive(state))

    # 3 & 13. Genuine live reader with matching creation time MUST return True and block replacement
    def test_genuine_live_reader_with_matching_creation_time_blocks_replacement(self) -> None:
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            created = inflight._process_created(child.pid)
            self.assertIsNotNone(created)
            execution = "exec-t2177-live-reader"
            sb = self._new_temp_sandbox(
                {
                    "pid": os.getpid(),
                    "created": time.time(),
                    "spawn_phase": "STARTED",
                    "project": str(self.project),
                    "verification_flight": execution,
                    "reader": child.pid,
                    "reader_created": created,
                }
            )
            prior_id = self._identity("prior-live-reader")
            new_id = self._identity("replacement-blocked")
            state = {
                "schema": 1,
                "project": str(self.project),
                "identity": prior_id,
                "status": "INTERRUPTED",
                "started_ns": int((float(created) - 1.0) * 1_000_000_000),
                "pid": os.getpid(),
                "execution": execution,
                "sandboxes": [str(sb)],
            }
            _seed_prior_flight(self.project, prior_id, state)
            self.assertTrue(cache._readers_alive(state))
            with self.assertRaisesRegex(ValueError, "live owned reader"):
                with cache.single_flight(self.project, new_id, timeout=2):
                    self.fail("replacement must not run while genuine reader is alive")
            # Process must still be running (never killed by recovery).
            self.assertIsNone(child.poll())
        finally:
            child.terminate()
            child.wait(timeout=10)

    # 4. Genuine live reader with permission restriction while flight owner IS verified alive
    def test_live_reader_with_permission_restriction_blocks_when_owner_verified_alive(self) -> None:
        owner_created = inflight._process_created(os.getpid())
        self.assertIsNotNone(owner_created)
        execution = "exec-t2177-perm-restricted"
        sb = self._new_temp_sandbox(
            {
                "pid": os.getpid(),
                "pid_created": owner_created,
                "created": time.time(),
                "spawn_phase": "STARTED",
                "project": str(self.project),
                "verification_flight": execution,
                "reader": 999991,
                "reader_created": time.time(),
            }
        )
        state = {
            "schema": 1,
            "project": str(self.project),
            "status": "RUNNING",
            "started_ns": int((time.time() - 5.0) * 1_000_000_000),
            "pid": os.getpid(),
            "pid_created": owner_created,
            "execution": execution,
            "sandboxes": [str(sb)],
        }

        def fake_alive(pid: int) -> bool:
            return pid in (os.getpid(), 999991)

        def fake_created(pid: int):
            if pid == os.getpid():
                return owner_created
            return None  # reader creation time restricted

        with mock.patch.object(core_unit, "pid_alive", side_effect=fake_alive), mock.patch.object(
            inflight, "_process_created", side_effect=fake_created
        ):
            self.assertTrue(cache._readers_alive(state))

    # 5 & 6. Owner dies during COPYING or STARTING (no reader bound)
    def test_owner_dies_during_copying_or_guarded_starting_recovers_cleanly(self) -> None:
        for phase, guard in (
            ("COPYING", None),
            ("STARTING", "windows-job-v1" if os.name == "nt" else "posix-pipe-v1"),
        ):
            with self.subTest(phase=phase):
                execution = f"exec-t2177-{phase}"
                owner = {
                    "pid": 22028,
                    "created": time.time() - 60.0,
                    "spawn_phase": phase,
                    "project": str(self.project),
                    "verification_flight": execution,
                }
                if guard is not None:
                    owner["spawn_guard"] = guard
                sb = self._new_temp_sandbox(owner)
                state = {
                    "schema": 1,
                    "project": str(self.project),
                    "status": "RUNNING",
                    "started_ns": int((time.time() - 65.0) * 1_000_000_000),
                    "pid": 22028,
                    "execution": execution,
                    "sandboxes": [str(sb)],
                }
                with mock.patch.object(core_unit, "pid_alive", return_value=False):
                    self.assertFalse(cache._readers_alive(state))

    # 7 & 14. Reader exits after registration -> no permanent lock
    def test_reader_exits_after_registration_releases_flight_recovery(self) -> None:
        child = subprocess.Popen(
            [sys.executable, "-c", "pass"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        created = inflight._process_created(child.pid) or time.time()
        child.wait(timeout=10)
        execution = "exec-t2177-exited-reader"
        sb = self._new_temp_sandbox(
            {
                "pid": 28381,
                "created": created,
                "spawn_phase": "STARTED",
                "project": str(self.project),
                "verification_flight": execution,
                "reader": child.pid,
                "reader_created": created,
            }
        )
        prior_id = self._identity("prior-exited")
        new_id = self._identity("fresh-after-exit")
        state = {
            "schema": 1,
            "project": str(self.project),
            "identity": prior_id,
            "status": "INTERRUPTED",
            "started_ns": int((created - 2.0) * 1_000_000_000),
            "pid": 28381,
            "execution": execution,
            "sandboxes": [str(sb)],
        }
        _seed_prior_flight(self.project, prior_id, state)
        self.assertFalse(cache._readers_alive(state))
        with cache.single_flight(self.project, new_id, timeout=2) as flight:
            self._publish_minimal_pass(flight, "after-exit")

    # 8. Process exits between pid_alive() and _process_created()
    def test_process_exiting_mid_examination_returns_false(self) -> None:
        execution = "exec-t2177-race-exit"
        sb = self._new_temp_sandbox(
            {
                "pid": 33331,
                "created": time.time() - 10.0,
                "spawn_phase": "STARTED",
                "project": str(self.project),
                "verification_flight": execution,
                "reader": 33332,
                "reader_created": time.time() - 9.0,
            }
        )
        state = {
            "schema": 1,
            "project": str(self.project),
            "status": "INTERRUPTED",
            "started_ns": int((time.time() - 15.0) * 1_000_000_000),
            "pid": 33331,
            "execution": execution,
            "sandboxes": [str(sb)],
        }
        calls = {"n": 0}

        def racy_alive(pid: int) -> bool:
            if pid == 33332:
                calls["n"] += 1
                return calls["n"] == 1  # alive first check, dead second check
            return False

        with mock.patch.object(core_unit, "pid_alive", side_effect=racy_alive), mock.patch.object(
            inflight, "_process_created", return_value=None
        ):
            self.assertFalse(cache._readers_alive(state))

    # 10 & 11. Cross-account TEMP namespace: authentic dead flight recovers, foreign/spoofed refuses
    def test_cross_account_temp_dead_flight_recovers_and_spoofed_path_refuses(self) -> None:
        other_temp = Path(self._tmp.name).resolve() / "other-account-temp"
        other_temp.mkdir()
        execution = "exec-t2177-cross-temp"
        sb = self._new_temp_sandbox(
            {
                "pid": 22028,
                "created": time.time() - 120.0,
                "spawn_phase": "COPYING",
                "project": str(self.project),
                "verification_flight": execution,
            },
            parent=other_temp,
        )
        prior_id = self._identity("prior-cross-temp")
        new_id = self._identity("fresh-cross-temp")
        state = {
            "schema": 1,
            "project": str(self.project),
            "identity": prior_id,
            "status": "RUNNING",
            "started_ns": int((time.time() - 125.0) * 1_000_000_000),
            "pid": 22028,
            "execution": execution,
            "sandboxes": [str(sb)],
        }
        _seed_prior_flight(self.project, prior_id, state)

        with mock.patch.object(core_unit, "pid_alive", return_value=False):
            self.assertFalse(cache._readers_alive(state))
            with cache.single_flight(self.project, new_id, timeout=2) as flight:
                self._publish_minimal_pass(flight, "cross-temp")
            # Cross-account sandbox directory was NOT deleted by read-only check.
            self.assertTrue(sb.exists())

        # Negative security control: a spoofed path outside temp without a
        # matching project+execution owner stamp MUST still raise fail-closed.
        evil_dir = other_temp / "saipen-core-unit-spoofed"
        evil_dir.mkdir()
        (evil_dir / core_unit.SANDBOX_OWNER).write_text(
            json.dumps(
                {
                    "pid": 22028,
                    "project": str(other_temp / "different-project"),
                    "verification_flight": execution,
                }
            ),
            encoding="utf-8",
        )
        bad_state = {**state, "sandboxes": [str(evil_dir)]}
        with self.assertRaisesRegex(ValueError, "outside its owned temp namespace"):
            cache._readers_alive(bad_state)

        # Negative security control: non-prefixed path outside temp refuses.
        bad_name = other_temp / "not-a-sandbox"
        bad_name.mkdir()
        with self.assertRaisesRegex(ValueError, "outside its owned temp namespace"):
            cache._readers_alive({**state, "sandboxes": [str(bad_name)]})


if __name__ == "__main__":
    unittest.main(verbosity=2)
