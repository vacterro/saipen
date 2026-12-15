"""T-2315/T-2321: the Rust dependency-check port matches Python under failure.

The migrated component is the pure check decision: the interval cache, the
offline answer, the version comparison and the state transition. The release
binary is selected through an installed-artifact manifest (binary + SHA-256);
the crate's `target/release` path is a build output, not production identity.
`engine='python'` is the retained rollback.

`--wrong` is compiled only with the test-only `wrong-port` feature. In the
production binary the flag must have no effect.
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
from unittest import mock

TOOLS = Path(__file__).resolve().parent
REPO = TOOLS.parent
CRATE = REPO / "rust" / "saipen-dep-check"
BINARY = CRATE / "target" / "release" / (
    "saipen-dep-check.exe" if sys.platform == "win32" else "saipen-dep-check"
)
WRONG_TARGET = CRATE / "target" / "wrong-port"
WRONG_BINARY = WRONG_TARGET / "release" / BINARY.name

if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import rust_anything_update as R  # noqa: E402
from rust_anything_update import _check_python, check  # noqa: E402

CHECKSUM = "a" * 64


def _binary_is_fresh(binary: Path, crate: Path) -> bool:
    return bool(R.verify_prebuilt_freshness(crate, binary, allow_mtime_fallback=True).get("fresh"))


def setUpModule() -> None:
    cargo = shutil.which("cargo")
    if cargo is None:
        if _binary_is_fresh(BINARY, CRATE):
            return
        raise unittest.SkipTest(
            "cargo is unavailable and prebuilt Rust release binary is missing or stale"
        )
    for argv in (
        [cargo, "build", "--release"],
        [cargo, "build", "--release", "--features", "wrong-port",
         "--target-dir", str(WRONG_TARGET)],
    ):
        completed = subprocess.run(
            argv, cwd=str(CRATE), capture_output=True, text=True,
            encoding="utf-8", errors="replace", check=False, timeout=600,
        )
        if completed.returncode != 0:
            raise RuntimeError(
                "the required Rust port did not build: "
                + (completed.stderr or completed.stdout)[-1200:]
            )
    assert BINARY.is_file() and WRONG_BINARY.is_file()
    R.write_build_identity(CRATE, BINARY, wrong_binary=WRONG_BINARY)


def iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class RustHome:
    """A temporary installed-artifact home with a real signed manifest."""

    def __init__(self, binary: Path = BINARY) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="t2315-home-"))
        self.binary = binary
        home = self.base / "home"
        home.mkdir()
        sha = hashlib.sha256(binary.read_bytes()).hexdigest()
        (home / "current.json").write_text(json.dumps({
            "schema": 1, "name": "saipen-dep-check", "version": "0.1.0",
            "binary": str(binary), "sha256": sha,
        }), encoding="utf-8")
        self.home = home
        self.patch = mock.patch.dict("os.environ", {"SAIPEN_DEP_CHECK_HOME": str(home)})

    def __enter__(self) -> "RustHome":
        self.patch.start()
        return self

    def __exit__(self, *exc) -> None:
        self.patch.stop()
        shutil.rmtree(self.base, True)


def run_rust(state: Path, *, now: datetime, current: str,
             upstream: dict | None, wrong: bool = False,
             binary: Path = BINARY, interval: float = 24.0,
             offline_detail: str | None = None,
             upstream_file: Path | None = None) -> dict:
    argv = [str(binary), "--state", str(state), "--now-epoch", str(int(now.timestamp())),
            "--interval-hours", str(interval), "--current", current]
    if upstream is not None:
        path = upstream_file or state.with_suffix(".upstream.json")
        path.write_text(json.dumps(upstream), encoding="utf-8")
        argv += ["--upstream", str(path)]
    if offline_detail is not None:
        argv += ["--offline-detail", offline_detail]
    if wrong:
        argv.append("--wrong")
    completed = subprocess.run(
        argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
        check=False, timeout=60,
    )
    return json.loads(completed.stdout)


class ParityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="t2315-parity-"))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.now = datetime.now(timezone.utc).replace(microsecond=0)

    def compare(self, *, state: dict, current: str, upstream: dict | None,
                fetch_error: bool = False, interval: float = 24.0) -> tuple[dict, dict]:
        rust_state = self.base / "rust-state.json"
        py_state = self.base / "py-state.json"
        rust_state.write_text(json.dumps(state), encoding="utf-8")
        py_state.write_text(
            json.dumps({**state, "current_version": current}), encoding="utf-8"
        )

        def fetch():
            if fetch_error:
                raise OSError("network down")
            assert upstream is not None
            return dict(upstream, source="fixture")

        rust = run_rust(rust_state, now=self.now, current=current,
                        upstream=upstream, interval=interval)
        python = _check_python(
            py_state, now=self.now, interval_hours=interval, fetch=fetch,
            binary=self.base / "missing.exe",
        )
        for key in ("code", "current_version", "latest_version", "checksum"):
            self.assertEqual(rust.get(key), python.get(key), (key, rust, python))
        return rust, python

    def test_the_cached_decision_matches(self):
        state = {"last_check_utc": iso(self.now - timedelta(hours=1)),
                 "latest_version": "9.9.9", "checksum": CHECKSUM}
        rust, _ = self.compare(state=state, current="1.4.0", upstream=None)
        self.assertEqual(rust["code"], "CACHED", rust)

    def test_an_available_update_matches(self):
        rust, python = self.compare(
            state={}, current="1.4.0",
            upstream={"version": "9.9.9", "checksum": CHECKSUM},
        )
        self.assertEqual(rust["code"], "UPDATE_AVAILABLE", rust)
        self.assertEqual(python["code"], "UPDATE_AVAILABLE", python)

    def test_the_current_version_matches(self):
        rust, _ = self.compare(
            state={}, current="9.9.9",
            upstream={"version": "9.9.9", "checksum": CHECKSUM},
        )
        self.assertEqual(rust["code"], "CURRENT", rust)

    def test_the_offline_answer_matches(self):
        rust, python = self.compare(
            state={"current_version": "1.4.0"}, current="1.4.0",
            upstream=None, fetch_error=True,
        )
        self.assertEqual(rust["code"], "OFFLINE", rust)
        self.assertEqual(python["code"], "OFFLINE", python)

    def test_a_fractional_interval_matches(self):
        state = {"last_check_utc": iso(self.now - timedelta(minutes=24)),
                 "latest_version": "9.9.9", "checksum": CHECKSUM}
        fresh, _ = self.compare(state=state, current="1.4.0", upstream=None,
                                interval=0.5)
        self.assertEqual(fresh["code"], "CACHED", fresh)
        stale, _ = self.compare(state=state, current="1.4.0", upstream=None,
                                fetch_error=True, interval=0.25)
        self.assertEqual(stale["code"], "OFFLINE", stale)

    def test_the_wrong_port_fails_parity_only_in_the_test_build(self):
        production_state = self.base / "production-state.json"
        flag_state = self.base / "flag-state.json"
        wrong_state = self.base / "wrong-state.json"
        for path in (production_state, flag_state, wrong_state):
            path.write_text("{}", encoding="utf-8")
        production = run_rust(production_state, now=self.now, current="1.4.0",
                              upstream={"version": "9.9.9", "checksum": CHECKSUM})
        production_flag = run_rust(flag_state, now=self.now, current="1.4.0",
                                   upstream={"version": "9.9.9", "checksum": CHECKSUM},
                                   wrong=True)
        self.assertEqual(production["code"], "UPDATE_AVAILABLE", production)
        self.assertEqual(production["code"], production_flag["code"],
                         "--wrong must be inert in the production binary")
        if not _binary_is_fresh(WRONG_BINARY, CRATE):
            self.skipTest(
                "wrong-port test build unavailable without cargo (excluded from shard sandbox)"
            )
        wrong = run_rust(wrong_state, now=self.now, current="1.4.0",
                         upstream={"version": "9.9.9", "checksum": CHECKSUM},
                         binary=WRONG_BINARY, wrong=True)
        self.assertEqual(wrong["code"], "CURRENT", wrong)

    def test_the_production_dispatcher_uses_the_installed_artifact(self):
        with RustHome():
            result = check(
                self.base / "dispatch-state.json", now=self.now,
                fetch=lambda: {"version": "9.9.9", "checksum": CHECKSUM},
                binary=self.base / "missing.exe", engine="rust",
            )
        self.assertEqual(result.get("engine"), "rust", result)
        self.assertEqual(result["code"], "UPDATE_AVAILABLE", result)

    def test_a_tampered_artifact_identity_falls_back_to_python(self):
        with RustHome() as home:
            manifest = home.home / "current.json"
            record = json.loads(manifest.read_text(encoding="utf-8"))
            record["sha256"] = "0" * 64
            manifest.write_text(json.dumps(record), encoding="utf-8")
            self.assertIsNone(R.rust_check_binary())
            result = check(
                self.base / "fallback-state.json", now=self.now,
                fetch=lambda: {"version": "9.9.9", "checksum": CHECKSUM},
                binary=self.base / "missing.exe",
            )
        self.assertNotEqual(result.get("engine"), "rust", result)
        self.assertEqual(result["code"], "UPDATE_AVAILABLE", result)

    def test_the_python_rollback_path_still_answers(self):
        result = check(
            self.base / "rollback-state.json", now=self.now,
            fetch=lambda: {"version": "9.9.9", "checksum": CHECKSUM},
            binary=self.base / "missing.exe", engine="python",
        )
        self.assertNotEqual(result.get("engine"), "rust", result)
        self.assertEqual(result["code"], "UPDATE_AVAILABLE", result)


class StateAndFailureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="t2315-state-"))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.now = datetime.now(timezone.utc).replace(microsecond=0)

    def test_a_missing_state_parent_is_created(self):
        state = self.base / "missing" / "dir" / "state.json"
        upstream = self.base / "upstream.json"
        result = run_rust(state, now=self.now, current="1.4.0",
                          upstream={"version": "9.9.9", "checksum": CHECKSUM},
                          upstream_file=upstream)
        self.assertEqual(result["code"], "UPDATE_AVAILABLE", result)
        self.assertTrue(state.is_file())

    def test_the_rust_binary_rejects_an_invalid_interval(self):
        completed = subprocess.run(
            [str(BINARY), "--state", str(self.base / "s.json"),
             "--interval-hours", "not-a-number"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            check=False, timeout=60,
        )
        self.assertEqual(completed.returncode, 2)
        self.assertIn("INVALID_INTERVAL", completed.stdout)

    def test_a_broken_rust_response_falls_back_to_python(self):
        state = self.base / "state.json"
        state.write_text("{}", encoding="utf-8")
        with RustHome():
            original = R.subprocess.run

            def fake_run(argv, **kwargs):
                return subprocess.CompletedProcess(argv, 1, stdout="not-json", stderr="")

            with mock.patch.object(R.subprocess, "run", side_effect=fake_run):
                result = R.check(
                    state, now=self.now,
                    fetch=lambda: {"version": "9.9.9", "checksum": CHECKSUM},
                    binary=self.base / "missing.exe", engine="rust",
                )
        self.assertEqual(result["code"], "UPDATE_AVAILABLE", result)
        self.assertNotEqual(result.get("engine"), "rust", result)

    def test_the_rust_offline_detail_matches_python(self):
        state = self.base / "offline.json"
        state.write_text(json.dumps({"current_version": "1.4.0"}), encoding="utf-8")
        with RustHome():
            result = R.check(
                state, now=self.now,
                fetch=lambda: (_ for _ in ()).throw(OSError("network down")),
                binary=self.base / "missing.exe", engine="rust",
            )
        self.assertEqual(result["code"], "OFFLINE", result)
        self.assertTrue(str(result.get("detail", "")).startswith("OSError"), result)
        saved = R.load_state(state)
        self.assertTrue(str(saved.get("last_error", "")).startswith("OSError"), saved)


if __name__ == "__main__":
    unittest.main()
