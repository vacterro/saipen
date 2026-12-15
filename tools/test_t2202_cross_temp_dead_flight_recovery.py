"""T-2202: Cross-TEMP recovery for legacy interrupted flights whose sandbox is gone.

Reproduced live 2026-11-24 when migrating TEMP from C:\\Temp to V:\\_TEMP_:
an interrupted verification flight created by an older runtime without a
recorded `temp_root` field still listed its deleted `C:\\Temp\\saipen-core-unit-*`
directories in `sandboxes`. `_readers_alive()` raised
    "verification recovery names a sandbox outside its owned temp namespace"
forever even though the directory no longer existed on disk and the flight
owner process was already dead.

Recovery must admit a missing cross-TEMP `saipen-core-unit-*` sandbox ONLY when
the recorded flight owner PID is a valid positive integer proven DEAD or REUSED,
while keeping fail-closed refusal for live/unknown owners, missing/invalid PIDs,
existing unstamped directories, foreign owner stamps, and non-sandbox paths.
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import core_unit, inflight, verification_cache as cache  # noqa: E402
from test_hermetic_env import force_rmtree  # noqa: E402


def _seed_prior_flight(project: Path, prior_identity: dict, state: dict) -> str:
    key = cache.digest(prior_identity)
    flights = project / ".saipen" / "cache" / "verification-flights"
    flights.mkdir(parents=True, exist_ok=True)
    (flights / f"{key}.json").write_text(json.dumps(state), encoding="utf-8")
    lane = project / ".saipen" / "cache" / "verification-executor.json"
    lane.write_text(
        json.dumps({"schema": 1, "project": str(project.resolve()), "key": key}),
        encoding="utf-8",
    )
    return key


class CrossTempDeadFlightRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="t2202-cross-temp-")).resolve()
        self.addCleanup(force_rmtree, self.base)
        self.project = self.base / "proj"
        (self.project / ".saipen").mkdir(parents=True)
        self.other_temp = self.base / "old-temp-root"
        self.other_temp.mkdir()

    def _identity(self, tag: str) -> dict:
        return {
            "family": "unit",
            "fingerprint": hashlib.sha256(tag.encode("utf-8")).hexdigest(),
            "verification_identity": {
                "schema": 1,
                "configuration": {"family": "unit", "tag": tag},
            },
        }

    def _legacy_state(
        self,
        sandboxes: list[str],
        *,
        pid: object = 28380,
        pid_created: float | None = 1_795_400_001.0,
        execution: str = "exec-t2202-legacy",
        prior_id: dict | None = None,
    ) -> dict:
        state: dict = {
            "schema": 1,
            "project": str(self.project),
            "status": "INTERRUPTED",
            "started_ns": int(1_795_400_000.0 * 1_000_000_000),
            "pid": pid,
            "execution": execution,
            "sandboxes": sandboxes,
        }
        if pid_created is not None:
            state["pid_created"] = pid_created
        if prior_id is not None:
            state["identity"] = prior_id
        return state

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

    def test_legacy_cross_temp_missing_sandbox_dead_owner_recovers_single_flight(self) -> None:
        gone = self.other_temp / "saipen-core-unit-legacy-gone"
        self.assertFalse(gone.exists())
        prior_id = self._identity("prior-legacy-gone")
        new_id = self._identity("fresh-after-temp-migration")
        state = self._legacy_state([str(gone)], pid=28380, prior_id=prior_id)
        self.assertNotIn("temp_root", state)
        _seed_prior_flight(self.project, prior_id, state)

        with mock.patch.object(core_unit, "pid_alive", return_value=False):
            self.assertFalse(cache._readers_alive(state))
            entered = False
            with cache.single_flight(self.project, new_id, timeout=2) as flight:
                entered = True
                self._publish_minimal_pass(flight, "migrated")
            self.assertTrue(entered)

    def test_legacy_cross_temp_missing_sandbox_reused_owner_pid_recovers(self) -> None:
        gone = self.other_temp / "saipen-core-unit-legacy-reused"
        state = self._legacy_state([str(gone)], pid=28380, pid_created=1_795_400_001.0)
        with mock.patch.object(core_unit, "pid_alive", return_value=True), mock.patch.object(
            inflight, "_process_created", return_value=1_795_401_800.0
        ):
            self.assertFalse(cache._readers_alive(state))

    def test_legacy_cross_temp_missing_sandbox_live_or_unproven_owner_refuses(self) -> None:
        gone = self.other_temp / "saipen-core-unit-legacy-live"
        state = self._legacy_state([str(gone)], pid=28380, pid_created=1_795_400_001.0)
        # Live matched owner must refuse fail-closed.
        with mock.patch.object(core_unit, "pid_alive", return_value=True), mock.patch.object(
            inflight, "_process_created", return_value=1_795_400_001.2
        ):
            with self.assertRaisesRegex(ValueError, "outside its owned temp namespace"):
                cache._readers_alive(state)
        # Inaccessible owner creation time must also refuse fail-closed.
        with mock.patch.object(core_unit, "pid_alive", return_value=True), mock.patch.object(
            inflight, "_process_created", return_value=None
        ):
            with self.assertRaisesRegex(ValueError, "outside its owned temp namespace"):
                cache._readers_alive(state)

    def test_legacy_cross_temp_missing_sandbox_invalid_owner_pid_refuses(self) -> None:
        gone = self.other_temp / "saipen-core-unit-legacy-nopid"
        for bad_pid in (None, 0, -5, True, "28380"):
            with self.subTest(bad_pid=bad_pid):
                state = self._legacy_state([str(gone)], pid=bad_pid)
                with mock.patch.object(core_unit, "pid_alive", return_value=False):
                    with self.assertRaisesRegex(ValueError, "outside its owned temp namespace"):
                        cache._readers_alive(state)

    def test_existing_cross_temp_sandbox_without_owner_stamp_still_refuses(self) -> None:
        unstamped = self.other_temp / "saipen-core-unit-unstamped"
        unstamped.mkdir()
        state = self._legacy_state([str(unstamped)], pid=28380)
        with mock.patch.object(core_unit, "pid_alive", return_value=False):
            with self.assertRaisesRegex(ValueError, "outside its owned temp namespace"):
                cache._readers_alive(state)

    def test_non_sandbox_missing_path_outside_temp_still_refuses(self) -> None:
        arbitrary = self.other_temp / "not-a-saipen-sandbox"
        state = self._legacy_state([str(arbitrary)], pid=28380)
        with mock.patch.object(core_unit, "pid_alive", return_value=False):
            with self.assertRaisesRegex(ValueError, "outside its owned temp namespace"):
                cache._readers_alive(state)


if __name__ == "__main__":
    unittest.main(verbosity=2)
