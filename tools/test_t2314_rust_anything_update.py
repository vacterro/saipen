"""T-2314: cached Rust Anything discovery with safe staged activation.

The observable contract: one upstream query per interval, offline keeps the
installed version, a candidate is staged in isolation and only activated after
version verification, the previous binary is retained, and any failure keeps
the last known good installation. No test performs a network request.
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from rust_anything_update import (  # noqa: E402
    activate,
    apply,
    check,
    installed_version,
    load_state,
    stage,
)


def fake_fetch(version="9.9.9", checksum="a" * 64):
    return {"version": version, "checksum": checksum, "source": "fixture"}


def fake_cargo_ok(argv, **kwargs):
    root = Path(argv[argv.index("--root") + 1])
    binary = root / "bin" / "rust-anything.exe"
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_bytes(b"NEW-BINARY")
    return SimpleNamespace(returncode=0, stdout="installed", stderr="")


def fake_cargo_fail(argv, **kwargs):
    return SimpleNamespace(returncode=101, stdout="", stderr="cargo failed")


def fake_bin_ok(argv, **kwargs):
    if "analyze" in argv:
        return SimpleNamespace(returncode=0, stdout='{"schema":"rust-anything/analyze@1"}', stderr="")
    return SimpleNamespace(returncode=0, stdout="rust-anything 9.9.9", stderr="")


def fake_bin_wrong(argv, **kwargs):
    return SimpleNamespace(returncode=0, stdout="rust-anything 0.0.0", stderr="")


class CheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="t2314-"))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.state = self.base / "state.json"

    def test_a_fresh_cached_answer_costs_no_network(self):
        self.state.write_text(
            '{"last_check_utc": "%s", "latest_version": "9.9.9"}\n'
            % (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            encoding="utf-8",
        )

        def must_not_fetch():
            raise AssertionError("the interval cache did not suppress the query")

        result = check(
            self.state, fetch=must_not_fetch, interval_hours=24, engine="python"
        )
        self.assertEqual(result["code"], "CACHED", result)
        self.assertEqual(result["latest_version"], "9.9.9")

    def test_offline_keeps_the_installed_version(self):
        self.state.write_text('{"current_version": "1.4.0"}\n', encoding="utf-8")

        def offline():
            raise OSError("network down")

        result = check(
            self.state, fetch=offline, interval_hours=24,
            binary=self.base / "missing.exe", engine="python",
        )
        self.assertEqual(result["code"], "OFFLINE", result)
        self.assertEqual(result["current_version"], "1.4.0")
        saved = load_state(self.state)
        self.assertEqual(saved.get("last_result"), "OFFLINE")
        self.assertEqual(saved.get("current_version"), "1.4.0")

    def test_a_newer_release_is_discovered(self):
        result = check(
            self.state,
            fetch=lambda: fake_fetch(),
            interval_hours=24,
            binary=self.base / "missing.exe", engine="python",
        )
        # The missing test binary means "installed unknown"; the upstream
        # answer is still recorded and the update is available.
        self.assertEqual(result["code"], "UPDATE_AVAILABLE", result)
        self.assertEqual(result["latest_version"], "9.9.9")
        self.assertEqual(load_state(self.state).get("checksum"), "a" * 64)


class StageActivateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="t2314-act-"))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.state = self.base / "state.json"
        self.target = self.base / "live" / "rust-anything.exe"
        self.target.parent.mkdir(parents=True)
        self.target.write_bytes(b"OLD-BINARY")
        self.rollback = self.base / "rollback"

    def test_stage_builds_the_candidate_without_touching_the_live_binary(self):
        result = stage("9.9.9", self.base / "staging", run=fake_cargo_ok, cargo="cargo")
        self.assertTrue(result["ok"], result)
        self.assertTrue(Path(result["binary"]).is_file())
        self.assertEqual(self.target.read_bytes(), b"OLD-BINARY")

    def test_apply_activates_a_verified_candidate_and_retains_rollback(self):
        result = apply(
            self.state,
            staging_root=self.base / "staging",
            fetch=lambda: fake_fetch(),
            run_cargo=fake_cargo_ok,
            run_bin=fake_bin_ok,
            target=self.target,
            rollback_root=self.rollback,
            engine="python",
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["code"], "ACTIVATED", result)
        self.assertEqual(self.target.read_bytes(), b"NEW-BINARY")
        previous = installed_version(self.target) or "previous"
        self.assertTrue((self.rollback / previous / "rust-anything.exe").is_file())
        self.assertEqual(
            (self.rollback / previous / "rust-anything.exe").read_bytes(), b"OLD-BINARY"
        )
        state = load_state(self.state)
        self.assertEqual(state.get("current_version"), "9.9.9")
        self.assertEqual(state.get("last_result"), "ACTIVATED")

    def test_a_failed_stage_keeps_the_current_binary(self):
        result = apply(
            self.state,
            staging_root=self.base / "staging",
            fetch=lambda: fake_fetch(),
            run_cargo=fake_cargo_fail,
            run_bin=fake_bin_ok,
            target=self.target,
            rollback_root=self.rollback,
            engine="python",
        )
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["code"], "UPDATE_FAILED_KEPT_CURRENT", result)
        self.assertEqual(self.target.read_bytes(), b"OLD-BINARY")
        self.assertEqual(load_state(self.state).get("last_result"), "FAILED_KEPT_CURRENT")

    def test_a_bad_candidate_is_rolled_back_to_the_previous_binary(self):
        candidate = self.base / "new.exe"
        candidate.write_bytes(b"BAD-BINARY")
        result = activate(
            candidate,
            "9.9.9",
            previous_version="1.4.0",
            target=self.target,
            rollback_root=self.rollback,
            state_path=self.state,
            run=fake_bin_wrong,
        )
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["code"], "ACTIVATION_ROLLED_BACK", result)
        self.assertEqual(self.target.read_bytes(), b"OLD-BINARY")


if __name__ == "__main__":
    unittest.main()
