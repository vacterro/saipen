#!/usr/bin/env python
"""Rust Anything dependency maintenance (T-2314 / SAIHANDOFF XIX).

The canonical tool is installed once (T-2313) and must stay current without a
network request on every command or turn. This owner provides the bounded
maintenance moves:

* ``check`` -- at most one upstream query per ``interval_hours`` (24 by
  default); a fresh cached answer is reused, and an offline host keeps the
  installed version with an honest ``OFFLINE`` result.
* ``stage`` -- builds a candidate in an isolated root with the pinned
  ``cargo install --version <v> --locked`` route. The live binary is untouched.
* ``activate`` -- verifies the staged binary's version, retains the previous
  binary beside a rollback record, then atomically replaces the live binary.
  A failed activation restores the previous binary.

``apply`` chains those moves. A failed check, stage, verification or activation
never removes the last known good installation. The module never stores
credentials and never writes into a project's canonical memory.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

from saipen_engine.lock import FileLockBusy, FileWriterLock

TOOL = "rust-anything"
DEFAULT_INTERVAL_HOURS = 24
API_URL = "https://crates.io/api/v1/crates/rust-anything"
INDEX_URL = "https://index.crates.io/ru/st/rust-anything"
USER_AGENT = "saipen-rust-first/1.0 (dependency maintenance)"


def _local_appdata() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))


def default_state_path() -> Path:
    return _local_appdata() / "saipen" / "deps" / TOOL / "update-state.json"


def default_binary() -> Path:
    return Path.home() / ".cargo" / "bin" / f"{TOOL}.exe"


def default_rollback_root() -> Path:
    return _local_appdata() / "saipen" / "deps" / TOOL / "rollback"


def default_declaration_path() -> Path:
    return Path(__file__).resolve().parents[1] / "saipen" / "DEPENDENCIES.json"


def dependency_declaration(declaration_path: Path | str | None = None) -> dict | None:
    """The portable ecosystem declaration; machine-local state is only a copy."""
    path = Path(declaration_path) if declaration_path else default_declaration_path()
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        declared = (document.get("dependencies") or {}).get(TOOL)
    except (OSError, ValueError):
        return None
    return declared if isinstance(declared, dict) else None


def update_dependency_declaration(
    version: str,
    *,
    checksum: str | None = None,
    binary_sha256: str | None = None,
    previous_version: str | None = None,
    declaration_path: Path | str | None = None,
) -> dict:
    """Persist an accepted dependency version into the durable declaration.

    Machine-local update state is disposable across an OS reinstall; keeping the
    durable declaration in sync ensures future accepted updates survive OS
    replacement without making machine-local history the sole record.
    """
    path = Path(declaration_path) if declaration_path else default_declaration_path()
    try:
        if path.is_file():
            document = json.loads(path.read_text(encoding="utf-8"))
        else:
            document = {"schema": 1, "dependencies": {}}
        if not isinstance(document, dict):
            return {"ok": False, "code": "DECLARATION_MALFORMED", "path": str(path)}
        deps = document.setdefault("dependencies", {})
        if not isinstance(deps, dict):
            return {"ok": False, "code": "DECLARATION_MALFORMED", "path": str(path)}
        entry = dict(deps.get(TOOL) or {})
        entry["version"] = version
        entry["install"] = (
            f"cargo install {TOOL} --version {version} --locked --root <staging>; atomic replace"
        )
        if checksum:
            entry["checksum"] = checksum
        if binary_sha256:
            entry["binary_sha256"] = binary_sha256
        if previous_version:
            entry["previous_version"] = previous_version
        entry["accepted_utc"] = _utc()
        entry.setdefault("source", f"https://crates.io/crates/{TOOL}")
        entry.setdefault("class", "ECOSYSTEM_DURABLE_DECLARATION")
        deps[TOOL] = entry
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    except (OSError, ValueError) as exc:
        return {
            "ok": False,
            "code": "DECLARATION_UPDATE_FAILED",
            "path": str(path),
            "detail": f"{type(exc).__name__}: {exc}",
        }
    return {"ok": True, "code": "DECLARATION_UPDATED", "path": str(path), "version": version}


def _utc(now: _dt.datetime | None = None) -> str:
    instant = now or _dt.datetime.now(_dt.timezone.utc)
    return instant.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(value: object) -> _dt.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return _dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=_dt.timezone.utc
        )
    except ValueError:
        return None


def load_state(path: Path | str | None = None) -> dict:
    target = Path(path or default_state_path())
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_state(state: dict, path: Path | str | None = None) -> None:
    target = Path(path or default_state_path())
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text(
        json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    os.replace(temporary, target)


def installed_version(binary: Path | str | None = None) -> str | None:
    executable = Path(binary or default_binary())
    try:
        completed = subprocess.run(
            [str(executable), "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    words = (completed.stdout or "").split()
    if completed.returncode != 0 or len(words) < 2:
        return None
    return words[1].strip()


def fetch_latest(*, timeout: float = 20.0) -> dict:
    """The latest non-yanked stable version and its crate checksum.

    Two independent upstream documents: the crates.io API names the version,
    and the sparse index carries the checksum cargo itself verifies against.
    A response missing either half is a failure, never a guessed version.
    """
    request = urllib.request.Request(API_URL, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        document = json.load(response)
    crate = document.get("crate") if isinstance(document, dict) else None
    version = str((crate or {}).get("max_stable_version") or "")
    if not version:
        raise ValueError("crates.io answered no max_stable_version")
    index_request = urllib.request.Request(INDEX_URL, headers={"User-Agent": USER_AGENT})
    checksum = ""
    with urllib.request.urlopen(index_request, timeout=timeout) as response:
        for line in response.read().decode("utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if str(row.get("vers") or "") == version and row.get("yanked") is False:
                checksum = str(row.get("cksum") or "")
                break
    if not checksum:
        raise ValueError(f"crates.io index answered no checksum for {version}")
    return {"version": version, "checksum": checksum, "source": API_URL}


def dependency_home() -> Path:
    override = os.environ.get("SAIPEN_DEP_CHECK_HOME")
    return Path(override) if override else _local_appdata() / "saipen" / "deps" / (
        "saipen-dep-check"
    )


def rust_check_binary() -> Path | None:
    """The INSTALLED Rust port, proven by its recorded artifact identity.

    A file named like the port is not the port: the manifest must name both
    the binary and its SHA-256, and the bytes on disk must match. A missing or
    mismatched artifact falls back to the Python owner.
    """
    home = dependency_home()
    try:
        record = json.loads((home / "current.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    binary = Path(str(record.get("binary") or ""))
    expected = str(record.get("sha256") or "").lower()
    if not expected or not binary.is_file():
        return None
    try:
        digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    except OSError:
        return None
    return binary if digest == expected else None


BUILD_IDENTITY_FILENAME = ".saipen-build-identity.json"


def crate_source_digest(crate: Path) -> str:
    """Deterministic content SHA-256 of a Rust crate's build inputs.

    Covers Cargo.toml, Cargo.lock, build.rs (when present), and all src/**/*.rs
    files using LF-normalized bytes and length-framed relative paths so
    timestamp-preserving edits or git checkouts can never masquerade as fresh.
    """
    crate_dir = Path(crate)
    inputs: list[tuple[str, Path]] = []
    for name in ("Cargo.toml", "Cargo.lock", "build.rs"):
        p = crate_dir / name
        if p.is_file():
            inputs.append((name, p))
    src_dir = crate_dir / "src"
    if src_dir.is_dir():
        for p in sorted(src_dir.rglob("*.rs"), key=lambda item: item.relative_to(crate_dir).as_posix()):
            if p.is_file():
                inputs.append((p.relative_to(crate_dir).as_posix(), p))
    digest = hashlib.sha256()
    for rel, path in sorted(inputs, key=lambda pair: pair[0]):
        raw = path.read_bytes()
        if b"\r" in raw and b"\0" not in raw:
            try:
                raw.decode("utf-8")
                raw = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
            except UnicodeDecodeError:
                pass
        digest.update(rel.encode("utf-8") + b"\0")
        digest.update(len(raw).to_bytes(8, "big"))
        digest.update(raw)
    return digest.hexdigest()


def crate_source_mtime(crate: Path) -> float:
    """Newest source mtime across Cargo.toml, Cargo.lock, build.rs, src/**/*.rs."""
    crate_dir = Path(crate)
    mtimes: list[float] = []
    for name in ("Cargo.toml", "Cargo.lock", "build.rs"):
        p = crate_dir / name
        if p.is_file():
            mtimes.append(p.stat().st_mtime)
    src_dir = crate_dir / "src"
    if src_dir.is_dir():
        for p in src_dir.rglob("*.rs"):
            if p.is_file():
                mtimes.append(p.stat().st_mtime)
    return max(mtimes) if mtimes else 0.0


def write_build_identity(
    crate: Path, binary: Path, *, wrong_binary: Path | None = None
) -> Path:
    """Bind a freshly built Rust binary to the exact source content SHA-256."""
    bin_path = Path(binary)
    record: dict[str, object] = {
        "schema": 1,
        "crate": Path(crate).name,
        "source_sha256": crate_source_digest(crate),
        "binary_name": bin_path.name,
        "binary_sha256": hashlib.sha256(bin_path.read_bytes()).hexdigest(),
    }
    if wrong_binary is not None and Path(wrong_binary).is_file():
        record["wrong_binary_sha256"] = hashlib.sha256(
            Path(wrong_binary).read_bytes()
        ).hexdigest()
    target = bin_path.parent / BUILD_IDENTITY_FILENAME
    target.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return target


def verify_prebuilt_freshness(
    crate: Path,
    binary: Path,
    *,
    allow_mtime_fallback: bool = True,
) -> dict[str, object]:
    """Verify whether a prebuilt Rust binary matches the crate's live sources.

    When `.saipen-build-identity.json` exists beside `binary`, BOTH the live
    crate `source_sha256` AND the live `binary_sha256` must match -- even if
    `binary.mtime >= source.mtime`, a content mismatch fails closed (defeating
    timestamp preservation/spoofing). When the sidecar is absent, falls back to
    mtime comparison only if `allow_mtime_fallback=True`, explicitly reporting
    `proof="mtime_only"` instead of `proof="content_bound"`.
    """
    crate_dir = Path(crate)
    bin_path = Path(binary)
    if not bin_path.is_file():
        return {"fresh": False, "proof": "absent", "reason": "binary_missing"}
    live_src = crate_source_digest(crate_dir)
    live_bin = hashlib.sha256(bin_path.read_bytes()).hexdigest()
    sidecar = bin_path.parent / BUILD_IDENTITY_FILENAME
    if sidecar.is_file():
        try:
            doc = json.loads(sidecar.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"fresh": False, "proof": "corrupt_identity", "reason": "identity_unreadable"}
        if not isinstance(doc, dict) or doc.get("schema") != 1:
            return {"fresh": False, "proof": "corrupt_identity", "reason": "identity_schema_invalid"}
        if str(doc.get("source_sha256") or "") != live_src:
            return {
                "fresh": False,
                "proof": "content_bound",
                "reason": "source_digest_mismatch",
                "recorded_source_sha256": doc.get("source_sha256"),
                "live_source_sha256": live_src,
            }
        if str(doc.get("binary_sha256") or "") != live_bin:
            return {
                "fresh": False,
                "proof": "content_bound",
                "reason": "binary_digest_mismatch",
                "recorded_binary_sha256": doc.get("binary_sha256"),
                "live_binary_sha256": live_bin,
            }
        return {
            "fresh": True,
            "proof": "content_bound",
            "reason": "ok",
            "source_sha256": live_src,
            "binary_sha256": live_bin,
        }
    if allow_mtime_fallback and bin_path.stat().st_mtime >= crate_source_mtime(crate_dir):
        return {
            "fresh": True,
            "proof": "mtime_only",
            "reason": "ok_mtime_fallback_no_identity_sidecar",
            "source_sha256": live_src,
            "binary_sha256": live_bin,
        }
    return {
        "fresh": False,
        "proof": "mtime_only" if allow_mtime_fallback else "content_bound",
        "reason": "binary_older_than_source" if allow_mtime_fallback else "identity_missing",
    }


def _rust_check(
    binary: Path,
    state_path: Path | str | None,
    *,
    now: _dt.datetime | None,
    interval_hours: float,
    fetch,
    current: str | None,
) -> dict | None:
    """Run the Rust port twice at most: cached first, then with an upstream."""
    target = Path(state_path or default_state_path())
    instant = now or _dt.datetime.now(_dt.timezone.utc)
    epoch = int(instant.timestamp())
    base = [str(binary), "--state", str(target), "--now-epoch", str(epoch),
            "--interval-hours", str(interval_hours)]
    if current:
        base += ["--current", current]

    def run(upstream: Path | None, offline_detail: str | None = None) -> dict | None:
        argv = list(base)
        if upstream is not None:
            argv += ["--upstream", str(upstream)]
        if offline_detail is not None:
            argv += ["--offline-detail", offline_detail]
        try:
            completed = subprocess.run(
                argv, capture_output=True, text=True, encoding="utf-8",
                errors="replace", check=False, timeout=60,
            )
            if completed.returncode != 0:
                return None
            document = json.loads(completed.stdout)
        except (OSError, ValueError, subprocess.SubprocessError):
            return None
        if not isinstance(document, dict) or document.get("ok") is not True:
            return None
        allowed = {"CACHED", "CURRENT", "UPDATE_AVAILABLE", "OFFLINE"}
        if document.get("code") not in allowed:
            return None
        for key in ("current_version", "latest_version", "checksum"):
            value = document.get(key)
            if value is not None and not isinstance(value, str):
                return None
        return document

    first = run(None)
    if first is None:
        return None
    if first.get("code") == "CACHED":
        return first
    try:
        latest = fetch()
    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc}"
        offline = run(None, offline_detail=detail)
        if offline is not None:
            offline["code"] = "OFFLINE"
            offline["detail"] = detail
            return offline
        first["code"] = "OFFLINE"
        first["detail"] = detail
        return first
    with tempfile.NamedTemporaryFile(
        "w", prefix="saipen-upstream-", suffix=".json", delete=False, encoding="utf-8"
    ) as handle:
        json.dump(latest, handle)
        upstream = Path(handle.name)
    try:
        return run(upstream)
    finally:
        try:
            upstream.unlink()
        except OSError:
            pass


def check(
    state_path: Path | str | None = None,
    *,
    now: _dt.datetime | None = None,
    interval_hours: float = DEFAULT_INTERVAL_HOURS,
    fetch=fetch_latest,
    binary: Path | str | None = None,
    engine: str | None = None,
) -> dict:
    """One cached upstream check; never raises for a network failure.

    The interval/cache/version decision is delegated to the Rust port when it
    is present and parity-proven; ``engine='python'`` is the retained rollback
    path. A missing or broken Rust binary falls back to Python rather than
    failing the maintenance move.
    """
    engine = engine or os.environ.get("SAIPEN_DEP_CHECK", "")
    if engine not in {"python", "rust"}:
        engine = "rust" if rust_check_binary() is not None else "python"
    if engine == "rust":
        discovered = rust_check_binary()
        if discovered is not None:
            current = installed_version(binary) or load_state(state_path).get(
                "current_version"
            )
            rust_result = _rust_check(
                discovered, state_path, now=now, interval_hours=interval_hours,
                fetch=fetch, current=current,
            )
            if rust_result is not None:
                rust_result.setdefault("engine", "rust")
                return rust_result
    return _check_python(
        state_path, now=now, interval_hours=interval_hours, fetch=fetch, binary=binary
    )


def _check_python(
    state_path: Path | str | None = None,
    *,
    now: _dt.datetime | None = None,
    interval_hours: float = DEFAULT_INTERVAL_HOURS,
    fetch=fetch_latest,
    binary: Path | str | None = None,
) -> dict:
    state = load_state(state_path)
    current = installed_version(binary) or state.get("current_version")
    state["current_version"] = current
    last = _parse_utc(state.get("last_check_utc"))
    instant = now or _dt.datetime.now(_dt.timezone.utc)
    if last is not None and 0 <= (instant - last).total_seconds() < interval_hours * 3600:
        return {
            "ok": True,
            "code": "CACHED",
            "current_version": current,
            "latest_version": state.get("latest_version"),
            "checksum": state.get("checksum"),
            "last_check_utc": state.get("last_check_utc"),
            "interval_hours": interval_hours,
        }
    state["last_attempt_utc"] = _utc(instant)
    try:
        latest = fetch()
    except Exception as exc:  # offline or an invalid upstream answer
        state["last_result"] = "OFFLINE"
        state["last_error"] = f"{type(exc).__name__}: {exc}"
        save_state(state, state_path)
        return {
            "ok": True,
            "code": "OFFLINE",
            "current_version": current,
            "latest_version": state.get("latest_version"),
            "detail": state["last_error"],
            "interval_hours": interval_hours,
        }
    state.update(
        latest_version=latest["version"],
        checksum=latest["checksum"],
        last_check_utc=_utc(instant),
        last_result="CHECKED",
    )
    state.pop("last_error", None)
    save_state(state, state_path)
    available = current != latest["version"]
    return {
        "ok": True,
        "code": "UPDATE_AVAILABLE" if available else "CURRENT",
        "current_version": current,
        "latest_version": latest["version"],
        "checksum": latest["checksum"],
        "last_check_utc": state.get("last_check_utc"),
        "interval_hours": interval_hours,
    }


STAGING_MARKER = ".saipen-rust-anything-staging"


def _verified_cached_crate(version: str, checksum: str) -> tuple[bool, str]:
    """Bind the expected checksum to the crate Cargo actually used, if present.

    Cargo verifies the crate against the registry index before building. This
    check is independent only when the cached `.crate` is found: matching
    bytes are then proven, while a missing cache file is honestly reported as
    unverified instead of claimed.
    """
    cargo_home = Path(os.environ.get("CARGO_HOME") or (Path.home() / ".cargo"))
    for path in cargo_home.glob(f"registry/cache/*/{TOOL}-{version}.crate"):
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError as exc:
            return False, f"cached crate unreadable: {exc}"
        if digest.lower() != checksum.lower():
            return False, f"cached crate sha256 {digest} != expected {checksum}"
        return True, f"cached crate {path.name} matches the expected checksum"
    return False, "the cached .crate was not found; Cargo's own index check is the remaining guarantee"


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    attrs = getattr(info, "st_file_attributes", 0)
    return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _validate_owned_staging_target(
    raw_root: Path | str,
    *,
    allowed_parent: Path | str | None = None,
) -> tuple[bool, Path, str]:
    """Validate staging workspace ownership, marker content, resolved location and deletion boundary."""
    raw = Path(raw_root)
    if _is_reparse_or_symlink(raw):
        return False, raw, f"staging target is a symlink or reparse point: {raw}"
    try:
        target = raw.resolve()
    except OSError as exc:
        return False, raw, f"staging target cannot be resolved: {exc}"
    if target.parent == target:
        return False, target, f"refusing to use filesystem root as staging target: {target}"
    forbidden = {Path.home().resolve(), Path(__file__).resolve().parents[1].resolve()}
    if target in forbidden:
        return False, target, f"refusing to use protected directory as staging target: {target}"
    if allowed_parent is not None:
        try:
            parent_resolved = Path(allowed_parent).resolve()
            Path(os.path.normcase(str(target))).relative_to(
                Path(os.path.normcase(str(parent_resolved)))
            )
        except (OSError, ValueError):
            return (
                False,
                target,
                f"staging target {target} escapes allowed staging boundary {allowed_parent}",
            )
    if not target.exists():
        return True, target, "new staging directory"
    if not target.is_dir() or _is_reparse_or_symlink(target):
        return False, target, f"staging target is not a regular owned directory: {target}"
    marker = target / STAGING_MARKER
    if not marker.is_file() or _is_reparse_or_symlink(marker):
        return (
            False,
            target,
            "the staging target exists without a valid producer ownership marker; "
            f"refusing to remove it: {target}",
        )
    try:
        payload = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return (
            False,
            target,
            f"the staging ownership marker is unreadable or malformed: {type(exc).__name__}: {exc}",
        )
    if not isinstance(payload, dict) or payload.get("producer") != TOOL:
        return (
            False,
            target,
            f"the staging ownership marker does not belong to {TOOL}: {target}",
        )
    recorded_root = str(payload.get("staging_root") or "").strip()
    if not recorded_root:
        return (
            False,
            target,
            f"the staging ownership marker lacks a bound staging_root: {target}",
        )
    try:
        expected_resolved = Path(recorded_root).resolve()
    except OSError:
        return False, target, f"the staging ownership marker root cannot be resolved: {target}"
    if os.path.normcase(str(expected_resolved)) != os.path.normcase(str(target)):
        return (
            False,
            target,
            f"the staging ownership marker belongs to {expected_resolved}, not {target}",
        )
    return True, target, "owned staging directory verified"


def stage(
    version: str,
    root: Path | str,
    *,
    checksum: str | None = None,
    run=subprocess.run,
    cargo: str | None = None,
    allowed_parent: Path | str | None = None,
) -> dict:
    """Build one candidate in an isolated root; the live binary is untouched.

    A staging target is removed only when workspace ownership, marker content,
    resolved location and deletion boundary are all verified.
    """
    owned, target, reason = _validate_owned_staging_target(root, allowed_parent=allowed_parent)
    if not owned:
        return {
            "ok": False,
            "code": "STAGING_TARGET_UNOWNED",
            "version": version,
            "detail": reason,
        }
    marker = target / STAGING_MARKER
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.mkdir(parents=True, exist_ok=True)
    marker.write_text(
        json.dumps(
            {
                "schema": 1,
                "producer": TOOL,
                "version": version,
                "staging_root": str(target),
            }
        )
        + "\n",
        encoding="utf-8",
    )
    argv = [cargo or "cargo", "install", TOOL, "--version", version, "--locked",
            "--root", str(target)]
    completed = run(
        argv,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    binary = target / "bin" / f"{TOOL}.exe"
    if completed.returncode != 0 or not binary.is_file():
        return {
            "ok": False,
            "code": "STAGE_FAILED",
            "version": version,
            "detail": (completed.stderr or completed.stdout or "")[-2000:],
        }
    digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    checksum_verified = None
    checksum_detail = "no expected checksum supplied"
    if checksum:
        checksum_verified, checksum_detail = _verified_cached_crate(version, checksum)
        if "!=" in checksum_detail:
            shutil.rmtree(target, ignore_errors=True)
            return {
                "ok": False,
                "code": "STAGE_CHECKSUM_MISMATCH",
                "version": version,
                "detail": checksum_detail,
            }
    return {
        "ok": True,
        "code": "STAGED",
        "version": version,
        "binary": str(binary),
        "sha256": digest,
        "checksum": checksum,
        "checksum_verified": checksum_verified,
        "checksum_detail": checksum_detail,
        "cargo": " ".join(argv),
    }


def verify(
    binary: Path | str,
    expected: str,
    *,
    run=subprocess.run,
    fixture: Path | str | None = None,
) -> dict:
    """The staged binary must report the expected version and execute."""
    executable = Path(binary)
    completed = run(
        [str(executable), "--version"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    words = (completed.stdout or "").split()
    actual = words[1].strip() if len(words) > 1 else None
    if completed.returncode != 0 or actual != expected:
        return {
            "ok": False,
            "code": "VERSION_MISMATCH",
            "expected": expected,
            "actual": actual,
            "detail": (completed.stderr or completed.stdout or "")[-1000:],
        }
    if fixture is not None:
        executed = run(
            [str(executable), "analyze", str(fixture), "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if executed.returncode != 0:
            return {
                "ok": False,
                "code": "EXECUTION_FAILED",
                "version": expected,
                "detail": (executed.stderr or executed.stdout or "")[-1000:],
            }
    return {"ok": True, "code": "VERIFIED", "version": expected, "binary": str(executable)}


_SEMVER_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)


def parse_semver(value: object) -> tuple[int, int, int, tuple[tuple[int, int | str], ...]] | None:
    """Strict SemVer 2.0.0 parser matching Cargo/crates.io version ordering.

    Returns ``(major, minor, patch, prerelease_key)`` or ``None`` for malformed
    strings. Leading zeros on numeric prerelease identifiers are rejected per
    SemVer 2.0.0 section 9.
    """
    text = str(value or "").strip()
    match = _SEMVER_RE.match(text)
    if not match:
        return None
    major, minor, patch = int(match.group(1)), int(match.group(2)), int(match.group(3))
    pre_raw = match.group(4)
    if not pre_raw:
        return (major, minor, patch, ())
    pre_parts: list[tuple[int, int | str]] = []
    for ident in pre_raw.split("."):
        if not ident:
            return None
        if ident.isdigit():
            if len(ident) > 1 and ident.startswith("0"):
                return None
            pre_parts.append((0, int(ident)))
        else:
            pre_parts.append((1, ident))
    return (major, minor, patch, tuple(pre_parts))


def is_stable_semver(value: object) -> bool:
    parsed = parse_semver(value)
    return parsed is not None and not parsed[3]


def _version_key(value: object) -> tuple | None:
    """SemVer 2.0.0 sort key: stable ranks higher than any prerelease of the same core."""
    parsed = parse_semver(value)
    if parsed is None:
        return None
    major, minor, patch, pre = parsed
    return (major, minor, patch, 1 if not pre else 0, pre)


def _is_newer(
    candidate: object, installed: object, *, allow_prerelease: bool = False
) -> bool:
    cand = parse_semver(candidate)
    if cand is None:
        return False
    if cand[3] and not allow_prerelease:
        return False
    inst_text = str(installed or "").strip()
    if not inst_text:
        return True
    inst = parse_semver(inst_text)
    if inst is None:
        return False
    return _version_key(candidate) > _version_key(inst_text)


def _sha256(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _activation_marker(live: Path) -> Path:
    return live.with_name(live.name + ".activation-pending.json")


def recover_pending_activation(
    target: Path | str | None = None,
    *,
    state_path: Path | str | None = None,
) -> dict:
    """Settle an activation a crash left between replacement and acceptance.

    The marker is written beside the live binary before the atomic replace and
    removed only after acceptance is durable. A marker found here means the
    live binary is unverified: restore the retained previous one, or remove the
    first-install replacement. Recovery that cannot complete keeps the marker
    and reports ``unresolved``; a caller must then refuse that dependency
    mutation instead of backing up the unverified bytes as a new baseline.
    A crash AFTER durable acceptance is recognized by the persisted version and
    live hash, so a successful activation is never rolled back.
    """
    live = Path(target or default_binary())
    marker = _activation_marker(live)
    if not marker.exists():
        return {"recovered": False, "unresolved": False}
    try:
        record = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {
            "recovered": True,
            "unresolved": True,
            "marker_retained": str(marker),
            "detail": f"malformed activation marker: {type(exc).__name__}: {exc}",
        }
    if not isinstance(record, dict):
        return {
            "recovered": True,
            "unresolved": True,
            "marker_retained": str(marker),
            "detail": "the activation marker is not an object",
        }
    backup = Path(str(record.get("backup") or "")) if record.get("backup") else None
    had_previous = bool(record.get("had_previous"))
    state = load_state(state_path) if state_path is not None else {}
    if state_path is not None and str(record.get("version") or ""):
        if (
            str(state.get("current_version") or "") == str(record.get("version") or "")
            and state.get("binary_sha256")
            and state.get("binary_sha256") == _sha256(live)
        ):
            try:
                marker.unlink(missing_ok=True)
            except OSError as exc:
                return {
                    "recovered": True,
                    "settled": True,
                    "unresolved": True,
                    "restored": False,
                    "removed": False,
                    "marker_retained": str(marker),
                    "backup": str(backup) if backup else None,
                    "live_sha256": _sha256(live),
                    "detail": f"marker removal failed after state persistence: {type(exc).__name__}: {exc}",
                }
            return {
                "recovered": True,
                "settled": True,
                "unresolved": False,
                "restored": False,
                "removed": False,
                "marker_retained": None,
                "backup": str(backup) if backup else None,
                "live_sha256": _sha256(live),
            }
    restored = False
    removed = False
    try:
        if had_previous:
            if backup is None or not backup.is_file():
                return {
                    "recovered": True,
                    "unresolved": True,
                    "restored": False,
                    "removed": False,
                    "marker_retained": str(marker),
                    "backup": str(backup) if backup else None,
                    "detail": "the pending activation's previous backup is missing",
                }
            actual_backup_sha = _sha256(backup)
            expected_backup_sha = str(record.get("backup_sha256") or "").lower()
            prev_ver = str(record.get("previous_version") or "")
            state_trusted_sha = ""
            if (
                state
                and prev_ver
                and str(state.get("current_version") or "") == prev_ver
                and state.get("binary_sha256")
            ):
                state_trusted_sha = str(state.get("binary_sha256") or "").lower()
            if expected_backup_sha and actual_backup_sha != expected_backup_sha:
                return {
                    "recovered": True,
                    "unresolved": True,
                    "restored": False,
                    "removed": False,
                    "marker_retained": str(marker),
                    "backup": str(backup),
                    "detail": (
                        "retained backup hash mismatch against pending activation marker "
                        f"({actual_backup_sha} != {expected_backup_sha})"
                    ),
                }
            if state_trusted_sha and actual_backup_sha != state_trusted_sha:
                return {
                    "recovered": True,
                    "unresolved": True,
                    "restored": False,
                    "removed": False,
                    "marker_retained": str(marker),
                    "backup": str(backup),
                    "detail": (
                        "retained backup hash mismatch against trusted persisted state "
                        f"({actual_backup_sha} != {state_trusted_sha})"
                    ),
                }
            temporary = live.with_name(live.name + ".recover.tmp")
            shutil.copy2(backup, temporary)
            os.replace(temporary, live)
            restored = _sha256(live) == actual_backup_sha and actual_backup_sha is not None
            if not restored:
                return {
                    "recovered": True,
                    "unresolved": True,
                    "restored": False,
                    "removed": False,
                    "marker_retained": str(marker),
                    "backup": str(backup),
                    "detail": "restored bytes do not match the retained backup",
                }
            if state_path is not None and prev_ver:
                if (
                    str(state.get("current_version") or "") != prev_ver
                    or str(state.get("binary_sha256") or "") != actual_backup_sha
                ):
                    state.update(
                        current_version=prev_ver,
                        binary_sha256=actual_backup_sha,
                        last_result="RECOVERED_PREVIOUS",
                    )
                    save_state(state, state_path)
        elif live.is_file():
            live.unlink()
            removed = True
        if live.exists() and not (restored or removed):
            return {
                "recovered": True,
                "unresolved": True,
                "restored": restored,
                "removed": removed,
                "marker_retained": str(marker),
                "backup": str(backup) if backup else None,
                "detail": "the live binary survived recovery removal",
            }
        marker.unlink(missing_ok=True)
    except OSError as exc:
        return {
            "recovered": True,
            "unresolved": True,
            "restored": restored,
            "removed": removed,
            "marker_retained": str(marker),
            "backup": str(backup) if backup else None,
            "detail": f"{type(exc).__name__}: {exc}",
        }
    return {
        "recovered": True,
        "unresolved": False,
        "restored": restored,
        "removed": removed,
        "marker_retained": None,
        "backup": str(backup) if backup else None,
        "live_sha256": _sha256(live),
    }


def activate(
    staged: Path | str,
    version: str,
    *,
    previous_version: str | None = None,
    target: Path | str | None = None,
    rollback_root: Path | str | None = None,
    state_path: Path | str | None = None,
    declaration_path: Path | str | None = None,
    checksum: str | None = None,
    run=subprocess.run,
) -> dict:
    """Atomically replace the live binary, retaining the previous one.

    Every failure after the live replacement -- a launch error, timeout,
    malformed output, verification refusal, or a state-persistence failure --
    restores the retained previous binary before returning. The marker beside
    the live binary makes a hard interruption recoverable on the next call.
    A first installation with no previous binary removes its unverified
    candidate and never claims a rollback it did not perform.
    """
    live = Path(target or default_binary())
    recovered = recover_pending_activation(live, state_path=state_path)
    if recovered.get("unresolved"):
        return {
            "ok": False,
            "code": "ACTIVATION_RECOVERY_REQUIRED",
            "version": version,
            "restored": False,
            "removed": False,
            "backup": recovered.get("backup"),
            "detail": recovered.get("detail")
            or "a pending activation could not be settled; the unverified live binary is not a rollback baseline",
            "recovered_before": recovered,
        }
    rollback_dir = Path(rollback_root or default_rollback_root()) / (
        previous_version or "previous"
    )
    rollback_dir.mkdir(parents=True, exist_ok=True)
    backup = rollback_dir / f"{TOOL}.exe"
    had_previous = live.is_file()
    backup_sha256: str | None = None
    if had_previous:
        shutil.copy2(live, backup)
        backup_sha256 = _sha256(backup)
    live.parent.mkdir(parents=True, exist_ok=True)
    marker = _activation_marker(live)
    marker.write_text(
        json.dumps(
            {
                "staged": str(staged),
                "backup": str(backup) if had_previous else None,
                "backup_sha256": backup_sha256,
                "version": version,
                "previous_version": previous_version,
                "had_previous": had_previous,
            }
        ),
        encoding="utf-8",
    )
    live_sha256: str | None = None
    try:
        temporary = live.with_name(live.name + ".activate.tmp")
        shutil.copy2(Path(staged), temporary)
        os.replace(temporary, live)
        verdict = verify(live, version, run=run)
        if not verdict.get("ok"):
            raise RuntimeError(str(verdict.get("detail") or verdict.get("code")))
        live_sha256 = _sha256(live)
        state = load_state(state_path)
        state.update(
            current_version=version,
            previous_version=previous_version or state.get("current_version"),
            last_result="ACTIVATED",
            activated_utc=_utc(),
            binary_sha256=live_sha256,
            rollback={
                "version": previous_version,
                "binary": str(backup) if had_previous else None,
                "sha256": backup_sha256,
            },
        )
        state.pop("next_retry_utc", None)
        state.pop("failed_version", None)
        state.pop("failure_count", None)
        state.pop("last_error", None)
        save_state(state, state_path)
    except Exception as exc:
        restored = False
        removed = False
        restore_detail = None
        try:
            if had_previous and backup.is_file():
                temporary = live.with_name(live.name + ".restore.tmp")
                shutil.copy2(backup, temporary)
                os.replace(temporary, live)
                restored = _sha256(live) == backup_sha256 and backup_sha256 is not None
                restore_detail = "previous binary restored" if restored else "restore hash mismatch"
            elif not had_previous and live.is_file():
                live.unlink()
                removed = True
                restore_detail = "first installation candidate removed"
        except OSError as restore_exc:
            restore_detail = f"{type(restore_exc).__name__}: {restore_exc}"
            restored = False
            removed = False
        if restored or removed:
            try:
                marker.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            failed_state = load_state(state_path)
            failed_state.update(
                last_result=(
                    "ACTIVATION_FAILED"
                    if (restored or removed)
                    else "ACTIVATION_RESTORE_FAILED"
                ),
                last_error=f"{type(exc).__name__}: {exc}",
            )
            save_state(failed_state, state_path)
        except Exception:
            pass
        code = (
            "ACTIVATION_ROLLED_BACK"
            if restored
            else "ACTIVATION_ROLLED_BACK_NO_PREVIOUS"
            if removed
            else "ACTIVATION_RESTORE_FAILED"
        )
        return {
            "ok": False,
            "code": code,
            "version": version,
            "restored": restored,
            "removed": removed,
            "backup": str(backup) if had_previous else None,
            "detail": f"{type(exc).__name__}: {exc}",
            "restore_detail": restore_detail,
            "live_sha256": _sha256(live),
            "recovered_before": recovered,
        }
    marker_cleanup_error = None
    try:
        marker.unlink(missing_ok=True)
    except OSError as exc:
        marker_cleanup_error = f"{type(exc).__name__}: {exc}"
    declaration_result = None
    effective_decl = (
        declaration_path
        if declaration_path is not None
        else (default_declaration_path() if state_path is None and target is None else None)
    )
    if effective_decl is not None:
        declaration_result = update_dependency_declaration(
            version,
            checksum=checksum,
            binary_sha256=live_sha256,
            previous_version=previous_version,
            declaration_path=effective_decl,
        )
    return {
        "ok": True,
        "code": "ACTIVATED",
        "version": version,
        "binary": str(live),
        "rollback": str(backup) if had_previous else None,
        "sha256": live_sha256,
        "marker_cleanup_error": marker_cleanup_error,
        "declaration": declaration_result,
        "recovered_before": recovered,
    }


def refresh_host_integrations(
    binary: Path | str | None = None, *, run=subprocess.run
) -> dict:
    """Refresh the version-matched MCP registration and workflow skill.

    Rust Anything's own supported ``setup`` owns both projections. A refresh
    failure is reported but never rolls back an already verified binary: the
    installed dependency remains usable and the next maintenance run retries
    the host projection. Unsupported hosts are distinguished from failed
    refreshes so maintenance does not retry an unavailable host forever and
    never claims complete integration while required projections remain stale.
    """
    executable = Path(binary) if binary else default_binary()
    try:
        completed = run(
            [str(executable), "setup", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=120,
        )
    except Exception as exc:
        return {
            "ok": False,
            "code": "INTEGRATIONS_REFRESH_FAILED",
            "supported": True,
            "detail": f"{type(exc).__name__}: {exc}",
        }
    if completed.returncode != 0:
        return {
            "ok": False,
            "code": "INTEGRATIONS_REFRESH_FAILED",
            "supported": True,
            "detail": (completed.stderr or completed.stdout or "")[-1000:],
        }
    try:
        report = json.loads(completed.stdout or "{}")
    except ValueError:
        return {
            "ok": False,
            "code": "INTEGRATIONS_REFRESH_FAILED",
            "supported": True,
            "detail": "setup returned malformed JSON",
        }
    if not isinstance(report, dict):
        return {
            "ok": False,
            "code": "INTEGRATIONS_REFRESH_FAILED",
            "supported": True,
            "detail": "setup returned a non-object JSON payload",
        }
    failed = report.get("failed") or report.get("errors") or []
    if report.get("ok") is False or (isinstance(failed, list) and failed):
        return {
            "ok": False,
            "code": "INTEGRATIONS_REFRESH_FAILED",
            "supported": True,
            "failed": failed,
            "detail": str(report.get("detail") or report.get("error") or f"host integration failures: {failed}"),
        }
    agents = report.get("agents") or report.get("updated") or []
    unsupported = report.get("unsupported") or report.get("unsupported_hosts") or []
    status_word = str(report.get("status") or "").lower()
    code_word = str(report.get("code") or "").upper()
    if (
        status_word == "unsupported"
        or code_word in {"HOST_UNSUPPORTED", "UNSUPPORTED_HOST", "INTEGRATIONS_UNSUPPORTED"}
        or (report.get("supported") is False)
        or (isinstance(unsupported, list) and unsupported and not agents)
    ):
        return {
            "ok": True,
            "code": "INTEGRATIONS_UNSUPPORTED",
            "supported": False,
            "detail": str(report.get("detail") or "host integration capability is unavailable on this host"),
            "agents": agents if isinstance(agents, list) else [],
            "unsupported": unsupported if isinstance(unsupported, list) else [],
        }
    return {
        "ok": True,
        "code": "INTEGRATIONS_REFRESHED",
        "supported": True,
        "detail": "version-matched MCP registration and workflow skill refreshed",
        "agents": agents if isinstance(agents, list) else [],
        "unsupported": unsupported if isinstance(unsupported, list) else [],
    }


def apply(
    state_path: Path | str | None = None,
    *,
    staging_root: Path | str | None = None,
    now: _dt.datetime | None = None,
    interval_hours: float = DEFAULT_INTERVAL_HOURS,
    fetch=fetch_latest,
    run_cargo=subprocess.run,
    run_bin=subprocess.run,
    fixture: Path | str | None = None,
    target: Path | str | None = None,
    rollback_root: Path | str | None = None,
    declaration_path: Path | str | None = None,
    engine: str | None = None,
    refresh=refresh_host_integrations,
) -> dict:
    """One serialized check/stage/verify/activate move per installation.

    A non-blocking owner lock (the same OS-lock discipline as project writers)
    makes concurrent maintenance invocations safe: only one updater mutates
    the staging tree, the live binary, the rollback copy and the state file.
    A second invocation reports the pending candidate instead of racing it.
    """
    state_file = Path(state_path) if state_path else default_state_path()
    lock_path = state_file.parent / f".{TOOL}-update.lock"
    try:
        lock = FileWriterLock(lock_path, lock_path.parent)
        lock.acquire()
    except FileLockBusy:
        return {
            "ok": True,
            "code": "UPDATE_BUSY",
            "detail": "another updater owns this installation; nothing was staged",
            "pending_version": None,
        }
    except OSError as exc:
        return {
            "ok": False,
            "code": "UPDATE_LOCK_FAILED",
            "detail": f"{type(exc).__name__}: {exc}",
        }
    try:
        return _apply_locked(
            state_path,
            staging_root=staging_root,
            now=now,
            interval_hours=interval_hours,
            fetch=fetch,
            run_cargo=run_cargo,
            run_bin=run_bin,
            fixture=fixture,
            target=target,
            rollback_root=rollback_root,
            declaration_path=declaration_path,
            engine=engine,
            refresh=refresh,
        )
    finally:
        lock.release()


def _apply_locked(
    state_path: Path | str | None = None,
    *,
    staging_root: Path | str | None = None,
    now: _dt.datetime | None = None,
    interval_hours: float = DEFAULT_INTERVAL_HOURS,
    fetch=fetch_latest,
    run_cargo=subprocess.run,
    run_bin=subprocess.run,
    fixture: Path | str | None = None,
    target: Path | str | None = None,
    rollback_root: Path | str | None = None,
    declaration_path: Path | str | None = None,
    engine: str | None = None,
    refresh=refresh_host_integrations,
) -> dict:
    """The locked body of :func:`apply`; never called without its owner lock.

    Upstream freshness and installation completion are separate facts: a
    CACHED answer whose latest version is newer than the installed one still
    stages, verifies and activates that candidate without another network
    request. An installed version newer than upstream is never downgraded.
    Repeated failures are bounded by an explicit retry deadline instead of
    hammering Cargo, and an offline host returns OFFLINE with the pending
    candidate named, never a silent "all done".
    """
    resolved_state = Path(state_path) if state_path else default_state_path()
    recovered = recover_pending_activation(target, state_path=resolved_state)
    if recovered.get("unresolved"):
        return {
            "ok": False,
            "code": "PENDING_ACTIVATION_UNRESOLVED",
            "detail": recovered.get("detail")
            or "a pending activation could not be settled; dependency mutation is restricted",
            "recovered_before": recovered,
        }
    found = check(
        state_path, now=now, interval_hours=interval_hours, fetch=fetch,
        binary=target or None, engine=engine,
    )
    state = load_state(state_path)
    current = str(found.get("current_version") or state.get("current_version") or "")
    latest = str(found.get("latest_version") or state.get("latest_version") or "")
    instant = now or _dt.datetime.now(_dt.timezone.utc)
    pending_refresh = (
        state.get("pending_integrations")
        if isinstance(state.get("pending_integrations"), dict)
        else None
    )
    if pending_refresh and str(pending_refresh.get("version") or "") == current:
        retry_at = _parse_utc(pending_refresh.get("next_retry_utc"))
        if retry_at is not None and instant < retry_at:
            return {
                **found,
                "code": "INTEGRATIONS_RETRY_BACKOFF",
                "integrations_complete": False,
                "pending_version": current,
                "pending_integrations": pending_refresh,
                "retry_after_utc": pending_refresh.get("next_retry_utc"),
                "detail": "a prior host-integration refresh failed; the bounded retry deadline is not reached",
                "recovered_before": recovered,
            }
        refreshed = refresh(Path(target or default_binary()), run=run_bin)
        if refreshed.get("ok"):
            state.pop("pending_integrations", None)
            save_state(state, state_path)
            is_unsupported = refreshed.get("code") == "INTEGRATIONS_UNSUPPORTED"
            return {
                **found,
                "code": "INTEGRATIONS_UNSUPPORTED" if is_unsupported else "INTEGRATIONS_REFRESHED",
                "integrations_complete": not is_unsupported,
                "integrations_unsupported": is_unsupported,
                "pending_version": None,
                "integrations": refreshed,
                "detail": refreshed.get("detail") or "the pending host-integration refresh succeeded",
                "recovered_before": recovered,
            }
        failures = int(pending_refresh.get("failure_count") or 0) + 1
        delay_hours = 1 if failures <= 1 else 6 if failures == 2 else 24
        state["pending_integrations"] = {
            **pending_refresh,
            "version": current,
            "failure_count": failures,
            "last_error": refreshed.get("detail"),
            "next_retry_utc": _utc(instant + _dt.timedelta(hours=delay_hours)),
        }
        try:
            save_state(state, state_path)
        except Exception:
            pass
        return {
            **found,
            "ok": False,
            "code": "INTEGRATIONS_REFRESH_FAILED",
            "integrations_complete": False,
            "pending_version": current,
            "pending_integrations": state["pending_integrations"],
            "retry_after_utc": state["pending_integrations"]["next_retry_utc"],
            "integrations": refreshed,
            "recovered_before": recovered,
        }
    if not latest:
        return {**found, "recovered_before": recovered}
    if parse_semver(latest) is None:
        return {
            **found,
            "ok": False,
            "code": "INVALID_UPSTREAM_VERSION",
            "pending_version": None,
            "detail": f"upstream version is not valid SemVer: {latest!r}",
            "recovered_before": recovered,
        }
    if not is_stable_semver(latest):
        return {
            **found,
            "ok": True,
            "code": "PRERELEASE_SKIPPED",
            "pending_version": None,
            "detail": f"upstream version {latest!r} is a prerelease; stable channel does not auto-install it",
            "recovered_before": recovered,
        }
    if not _is_newer(latest, current):
        if _is_newer(current, latest, allow_prerelease=True):
            return {
                **found,
                "code": "CURRENT_NEWER",
                "detail": "installed version is newer than upstream; no downgrade",
                "pending_version": None,
                "recovered_before": recovered,
            }
        return {**found, "pending_version": None, "recovered_before": recovered}
    if found.get("code") == "OFFLINE":
        return {
            **found,
            "pending_version": latest,
            "recovered_before": recovered,
            "detail": "upstream unavailable; the pending candidate stays recorded",
        }
    retry_at = _parse_utc(state.get("next_retry_utc"))
    if retry_at is not None and instant < retry_at:
        return {
            "ok": True,
            "code": "RETRY_BACKOFF",
            "current_version": current,
            "latest_version": latest,
            "pending_version": latest,
            "retry_after_utc": state.get("next_retry_utc"),
            "detail": "a prior installation failed; the bounded retry deadline is not reached",
            "recovered_before": recovered,
        }
    version = latest
    previous = current or None
    live_path = Path(target or default_binary())
    before_existed = live_path.is_file()
    before_sha256 = _sha256(live_path) if before_existed else None
    root = Path(staging_root or (_local_appdata() / "saipen" / "deps" / TOOL / version))
    try:
        staged = stage(version, root, checksum=found.get("checksum"), run=run_cargo)
        if not staged.get("ok"):
            raise RuntimeError(staged.get("detail") or "stage failed")
        verified = verify(staged["binary"], version, run=run_bin, fixture=fixture)
        if not verified.get("ok"):
            raise RuntimeError(verified.get("detail") or "verification failed")
        activated = activate(
            staged["binary"], version, previous_version=previous,
            target=target, rollback_root=rollback_root,
            state_path=state_path, declaration_path=declaration_path,
            checksum=found.get("checksum"), run=run_bin,
        )
        if not activated.get("ok"):
            after_existed = live_path.is_file()
            after_sha256 = _sha256(live_path) if after_existed else None
            retained_exact = (
                before_existed and after_existed and after_sha256 == before_sha256
            ) or (not before_existed and not after_existed)
            act_code = str(activated.get("code") or "")
            if act_code in {"ACTIVATION_RESTORE_FAILED", "ACTIVATION_RECOVERY_REQUIRED"} or not retained_exact:
                failures = int(state.get("failure_count") or 0) + 1
                delay_hours = 1 if failures <= 1 else 6 if failures == 2 else 24
                state.update(
                    last_result=act_code or "ACTIVATION_RESTORE_FAILED",
                    last_error=str(activated.get("detail") or "activation restore failed"),
                    failure_count=failures,
                    failed_version=version,
                    live_sha256=after_sha256,
                    next_retry_utc=_utc(instant + _dt.timedelta(hours=delay_hours)),
                )
                try:
                    save_state(state, state_path)
                except Exception:
                    pass
                return {
                    "ok": False,
                    "code": act_code if act_code in {"ACTIVATION_RESTORE_FAILED", "ACTIVATION_RECOVERY_REQUIRED"} else "ACTIVATION_RESTORE_FAILED",
                    "current_retained": False,
                    "current_version": previous,
                    "latest_version": version,
                    "pending_version": version,
                    "live_sha256": after_sha256,
                    "expected_previous_sha256": before_sha256,
                    "activation": activated,
                    "detail": str(activated.get("detail") or "previous binary was not retained cleanly"),
                    "recovered_before": recovered,
                }
            raise RuntimeError(activated.get("detail") or "activation failed")
        integrations = refresh(
            activated.get("binary") or target or default_binary(), run=run_bin
        )
        post = load_state(state_path)
        is_unsupported = integrations.get("code") == "INTEGRATIONS_UNSUPPORTED"
        if integrations.get("ok"):
            post.pop("pending_integrations", None)
        else:
            post["pending_integrations"] = {
                "version": version,
                "failure_count": 1,
                "last_error": integrations.get("detail"),
                "next_retry_utc": _utc(instant + _dt.timedelta(hours=1)),
            }
        try:
            save_state(post, state_path)
        except Exception:
            pass
        return {
            **activated,
            "cargo": staged.get("cargo"),
            "checksum": staged.get("checksum"),
            "integrations": integrations,
            "integrations_complete": bool(integrations.get("ok")) and not is_unsupported,
            "integrations_unsupported": is_unsupported,
            "pending_integrations": post.get("pending_integrations"),
            "recovered_before": recovered,
        }
    except Exception as exc:
        after_existed = live_path.is_file()
        after_sha256 = _sha256(live_path) if after_existed else None
        retained_exact = (
            before_existed and after_existed and after_sha256 == before_sha256
        ) or (not before_existed and not after_existed)
        failures = int(state.get("failure_count") or 0) + 1
        delay_hours = 1 if failures <= 1 else 6 if failures == 2 else 24
        result_code = "UPDATE_FAILED_KEPT_CURRENT" if retained_exact else "ACTIVATION_RESTORE_FAILED"
        state.update(
            last_result="FAILED_KEPT_CURRENT" if retained_exact else "ACTIVATION_RESTORE_FAILED",
            last_error=f"{type(exc).__name__}: {exc}",
            failure_count=failures,
            failed_version=version,
            next_retry_utc=_utc(instant + _dt.timedelta(hours=delay_hours)),
        )
        try:
            save_state(state, state_path)
        except Exception:
            pass
        return {
            "ok": False,
            "code": result_code,
            "current_retained": retained_exact,
            "current_version": previous,
            "latest_version": version,
            "pending_version": version,
            "live_sha256": after_sha256,
            "expected_previous_sha256": before_sha256,
            "failure_count": failures,
            "retry_after_utc": state.get("next_retry_utc"),
            "detail": f"{type(exc).__name__}: {exc}",
            "recovered_before": recovered,
        }


def rollback(
    state_path: Path | str | None = None,
    *,
    version: str | None = None,
    target: Path | str | None = None,
    rollback_root: Path | str | None = None,
    declaration_path: Path | str | None = None,
    run=subprocess.run,
) -> dict:
    """Explicitly restore a retained previous binary under the same owner lock and activation marker."""
    state_file = Path(state_path) if state_path else default_state_path()
    lock_path = state_file.parent / f".{TOOL}-update.lock"
    try:
        lock = FileWriterLock(lock_path, lock_path.parent)
        lock.acquire()
    except FileLockBusy:
        return {
            "ok": False,
            "code": "UPDATE_BUSY",
            "detail": "another updater owns this installation; rollback refused",
        }
    except OSError as exc:
        return {
            "ok": False,
            "code": "UPDATE_LOCK_FAILED",
            "detail": f"{type(exc).__name__}: {exc}",
        }
    try:
        return _rollback_locked(
            state_path,
            version=version,
            target=target,
            rollback_root=rollback_root,
            declaration_path=declaration_path,
            run=run,
        )
    finally:
        lock.release()


def _rollback_locked(
    state_path: Path | str | None = None,
    *,
    version: str | None = None,
    target: Path | str | None = None,
    rollback_root: Path | str | None = None,
    declaration_path: Path | str | None = None,
    run=subprocess.run,
) -> dict:
    live = Path(target or default_binary())
    resolved_state = Path(state_path) if state_path else default_state_path()
    recovered = recover_pending_activation(live, state_path=resolved_state)
    if recovered.get("unresolved"):
        return {
            "ok": False,
            "code": "PENDING_ACTIVATION_UNRESOLVED",
            "detail": recovered.get("detail")
            or "an unresolved pending activation exists; settle it before explicit rollback",
            "recovered_before": recovered,
        }
    state = load_state(state_path)
    record = state.get("rollback") if isinstance(state.get("rollback"), dict) else {}
    chosen = str(version or record.get("version") or "")
    backup = (
        Path(rollback_root or default_rollback_root()) / chosen / f"{TOOL}.exe"
        if chosen
        else Path(str(record.get("binary") or ""))
    )
    if not chosen or not backup.is_file():
        return {
            "ok": False,
            "code": "ROLLBACK_NOT_FOUND",
            "version": chosen or None,
            "detail": "no retained binary for that version",
        }
    verdict = verify(backup, chosen, run=run)
    if not verdict.get("ok"):
        return {
            "ok": False,
            "code": "ROLLBACK_UNVERIFIED",
            "version": chosen,
            "detail": verdict,
        }
    previous_version = str(state.get("current_version") or "") or None
    had_previous = live.is_file()
    prev_backup = (
        Path(rollback_root or default_rollback_root()) / (previous_version or "pre-rollback") / f"{TOOL}.exe"
    )
    prev_backup_sha = None
    if had_previous:
        prev_backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(live, prev_backup)
        prev_backup_sha = _sha256(prev_backup)
    marker = _activation_marker(live)
    live.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(
        json.dumps(
            {
                "staged": str(backup),
                "backup": str(prev_backup) if had_previous else None,
                "backup_sha256": prev_backup_sha,
                "version": chosen,
                "previous_version": previous_version,
                "had_previous": had_previous,
                "operation": "rollback",
            }
        ),
        encoding="utf-8",
    )
    try:
        temporary = live.with_name(live.name + ".rollback.tmp")
        shutil.copy2(backup, temporary)
        os.replace(temporary, live)
        live_sha = _sha256(live)
        if live_sha != _sha256(backup):
            raise RuntimeError("rollback bytes mismatch after replace")
        state.update(
            current_version=chosen,
            last_result="ROLLED_BACK",
            rolled_back_utc=_utc(),
            binary_sha256=live_sha,
        )
        state.pop("failure_count", None)
        state.pop("next_retry_utc", None)
        save_state(state, state_path)
    except Exception as exc:
        restored = False
        try:
            if had_previous and prev_backup.is_file():
                tmp_r = live.with_name(live.name + ".rollback-restore.tmp")
                shutil.copy2(prev_backup, tmp_r)
                os.replace(tmp_r, live)
                restored = _sha256(live) == prev_backup_sha
        except OSError:
            restored = False
        if restored:
            try:
                marker.unlink(missing_ok=True)
            except OSError:
                pass
        return {
            "ok": False,
            "code": "ROLLBACK_FAILED" if restored else "ACTIVATION_RESTORE_FAILED",
            "version": chosen,
            "restored": restored,
            "detail": f"{type(exc).__name__}: {exc}",
        }
    try:
        marker.unlink(missing_ok=True)
    except OSError:
        pass
    effective_decl = (
        declaration_path
        if declaration_path is not None
        else (default_declaration_path() if state_path is None and target is None else None)
    )
    declaration_result = None
    if effective_decl is not None:
        declaration_result = update_dependency_declaration(
            chosen,
            binary_sha256=state["binary_sha256"],
            previous_version=previous_version,
            declaration_path=effective_decl,
        )
    return {
        "ok": True,
        "code": "ROLLED_BACK",
        "version": chosen,
        "binary": str(live),
        "sha256": state["binary_sha256"],
        "declaration": declaration_result,
        "recovered_before": recovered,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "apply", "rollback", "status"))
    parser.add_argument("--state", type=Path, default=None)
    parser.add_argument("--interval-hours", type=float, default=DEFAULT_INTERVAL_HOURS)
    parser.add_argument("--version", default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.action == "status":
        result = {
            "ok": True,
            "code": "STATUS",
            "state": load_state(args.state),
            "installed": installed_version(),
            "declared": dependency_declaration(),
            "state_path": str(Path(args.state or default_state_path())),
        }
    elif args.action == "check":
        result = check(args.state, interval_hours=args.interval_hours)
    elif args.action == "rollback":
        result = rollback(args.state, version=args.version)
    else:
        result = apply(args.state, interval_hours=args.interval_hours)
    print(json.dumps(result, indent=2, sort_keys=True) if args.json else result.get("code"))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
