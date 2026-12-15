"""Compatible verification identities and single-flight over existing OS locks.

This coordinates executions, never creates PASS. Every shared result is read
from an intact actual execution record; FAIL stays FAIL. Old records remain
readable but cannot establish newly required environment compatibility.
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import os
import platform
import re
import shutil
import sys
import tempfile
import time
import uuid
from pathlib import Path

from .lock import FileLockBusy, FileWriterLock
from .paths import (
    prove_owned_dir_chain,
    prove_owned_regular,
    read_bound_regular_bytes,
    safe_atomic_write_bytes,
)

_ACTIVE = contextvars.ContextVar("saipen_verification_flight", default=None)
_TOOLS = (
    "git",
    "node",
    "npm",
    "npx",
    "bash",
    "pwsh",
    "powershell",
    "opencode",
    "claude",
    "codex",
    "ruff",
)
_VERIFIERS = (
    "core_unit.py",
    "core_unit_shard.py",
    "test_runner.py",
    "focused_unit.py",
    "verification_cache.py",
    "process_tree.py",
    "verification_bootstrap.py",
    "verification_impact.py",
)


def _json_bytes(value) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()


def digest(value) -> str:
    return hashlib.sha256(_json_bytes(value)).hexdigest()


def file_identity(path: Path) -> dict:
    path = path.resolve()
    if not path.exists():
        return {"path": str(path), "exists": False}
    if not path.is_file():
        raise ValueError(f"verification dependency is not a regular file: {path}")
    before = path.stat()
    with path.open("rb") as stream:
        hashed = hashlib.file_digest(stream, "sha256").hexdigest()
    after = path.stat()
    if (before.st_ino, before.st_size, before.st_mtime_ns) != (
        after.st_ino,
        after.st_size,
        after.st_mtime_ns,
    ):
        raise ValueError(f"verification dependency changed while hashing: {path}")
    return {"path": str(path), "exists": True, "sha256": hashed}


_NPM_PACKAGES = {
    "npm": "npm",
    "npx": "npm",
    "codex": "@openai/codex",
    "opencode": "opencode-ai",
    "claude": "@anthropic-ai/claude-code",
}


def _package_identity(root: Path, memo: dict) -> dict:
    """Bind script shims to their actual installed runtime and declared dependencies."""
    from .core_unit import tree_fingerprint

    root = root.resolve()
    key = str(root)
    if "node_modules" not in root.parts:
        return {"root": key, "unknown_runtime_closure": True}
    if key in memo:
        return {"reference": key}
    memo[key] = True
    metadata = json.loads((root / "package.json").read_text(encoding="utf-8"))
    dependencies = {}
    for name in sorted(
        {**(metadata.get("dependencies") or {}), **(metadata.get("optionalDependencies") or {})}
    ):
        if not re.fullmatch(r"(?:@[a-zA-Z0-9_.-]+/)?[a-zA-Z0-9_.-]+", name) or name in {".", ".."}:
            raise ValueError("verification runtime declares an unsafe dependency name")
        found = next(
            (
                parent / "node_modules" / name
                for parent in (root, *root.parents)
                if (parent / "node_modules" / name / "package.json").is_file()
            ),
            None,
        )
        dependencies[name] = _package_identity(found, memo) if found else None
    return {
        "root": key,
        "tree_sha256": tree_fingerprint(root, exclude_top=(".git",)),
        "dependencies": dependencies,
    }


def _tool_identity(name: str, path: str | None, memo: dict) -> dict | None:
    if not path:
        return None
    resolved = Path(path).resolve()
    try:
        value = file_identity(resolved)
    except OSError as exc:
        # T-2256: a Windows App Execution Alias is a PATH name, not a file --
        # the Microsoft Store `pwsh` answers open() with Errno 22 (EINVAL) --
        # and one unopenable tool aborted the WHOLE capture, so focused
        # evidence and the SHIP identity check failed with "this verification
        # environment cannot be captured". Identity answers "same environment?",
        # not "is the tool good": the same entry and the same failure are a
        # deterministic identity, a PATH change to a readable tool produces a
        # different one, and the marker names the candidate.
        value = {
            "path": str(resolved),
            "exists": True,
            "unreadable": type(exc).__name__,
            "errno": exc.errno,
        }
    # An unrelated package.json in a user-home ancestor is not this executable's
    # runtime. Never turn an identity probe into a walk over the whole profile.
    package = next(
        (
            p
            for p in resolved.parents
            if "node_modules" in p.parts and (p / "package.json").is_file()
        ),
        None,
    )
    if package is None and name in _NPM_PACKAGES and resolved.suffix.lower() in {".cmd", ".ps1"}:
        candidate = resolved.parent / "node_modules" / _NPM_PACKAGES[name]
        if (candidate / "package.json").is_file():
            package = candidate
        else:
            value["unknown_runtime_closure"] = True
    if package is not None:
        value["package"] = _package_identity(package, memo)
    return value


#: T-1865: which names decide identity. A record captured before this rule
#: hashed the whole environment, so it agrees with no capture taken after it --
#: not because its tree changed, but because the question changed. Naming the
#: rule makes that difference legible instead of surfacing as the generic
#: "missing or incompatible verification environment identity".
#: canonical-child-3 = canonical-child-2 plus the host-instrumentation
#: exclusions (per-call tracing prefix, per-session UUID): the digest no
#: longer names HOW the harness started the process.
#: canonical-child-4 = canonical-child-3 plus the host-APPLICATION exclusions
#: (RE-1: ZAICODE parity/process/CUA carriers, unrelated app residue
#: namespaces, and the launcher-shape `PATHEXT`/`PSMODULEPATH`): the digest no
#: longer names WHICH application instance launched the agent or WHICH shell
#: spelled its command. Older records honestly refuse with the rule sentence
#: and ask for a fresh run, instead of surfacing as a phantom "host
#: environment changed".
IDENTITY_RULE = "canonical-child-4"


def host_surface_paths(env: dict | None = None) -> list[Path]:
    """The installed hook artifacts and host configs a verification reads.

    ONE list, shared by the full identity (:func:`capture`), which decides
    environment compatibility, and the T-2243 generation lease, which decides
    whether the installed surface moved during a run. A second hand-written
    list would let those two questions disagree.
    """
    if env is None:
        from .test_runner import TestFamily, family_environment

        env = family_environment(TestFamily("identity", (sys.executable,), 1))
    home = Path.home()
    codex_home = Path(env.get("CODEX_HOME") or home / ".codex")
    config_paths = [
        codex_home / "config.toml",
        codex_home / "hooks.json",
        home / ".claude/settings.json",
        home / ".config/opencode/opencode.json",
        home / ".config/opencode/plugins/saipen-guard.js",
        home / ".config/opencode/plugin/saipen-guard.js",
        home / ".gitconfig",
        home / ".config/git/config",
    ]
    if env.get("APPDATA"):
        config_paths.extend(
            [
                Path(env["APPDATA"]) / "opencode/opencode.json",
                Path(env["APPDATA"]) / "opencode/plugins/saipen-guard.js",
            ]
        )
    for variable in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
        if env.get(variable):
            config_paths.append(Path(env[variable]))
    return config_paths


def capture(root: Path, configuration: dict) -> dict:
    """Observed compatibility, with no raw inherited environment values stored.

    Live external service/host acceptance remains at its owning fresh gate; a
    generic unit result does not authorize that separate acceptance.
    """
    from .test_runner import TestFamily, family_environment, identity_environment

    env = family_environment(TestFamily("identity", (sys.executable,), 1))
    config_paths = host_surface_paths(env)
    interpreter = Path(sys.executable)
    runtime = [interpreter]
    if os.name == "nt":
        runtime.append(
            interpreter.parent / f"python{sys.version_info.major}{sys.version_info.minor}.dll"
        )
    names = configuration.get("environment_tools")
    if names is None:
        names = _TOOLS
    if not isinstance(names, (list, tuple)) or any(not isinstance(name, str) for name in names):
        raise ValueError("verification environment tool scope must be a declared list")
    tools = {name: shutil.which(name, path=env.get("PATH")) for name in names}
    memo = {}
    return {
        "schema": 1,
        "configuration": configuration,
        "python": {
            "version": sys.version,
            "implementation": sys.implementation.name,
            "prefix": sys.prefix,
            "runtime": [file_identity(p) for p in runtime],
        },
        "platform": {
            "os": os.name,
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "node": platform.node(),
        },
        "environment_sha256": digest(identity_environment(env)),
        "identity_rule": IDENTITY_RULE,
        "toolchain": {name: _tool_identity(name, path, memo) for name, path in tools.items()},
        "configuration_files": [file_identity(path) for path in config_paths],
        "verifiers": {name: file_identity(Path(__file__).with_name(name)) for name in _VERIFIERS},
        "baseline": file_identity(root / "tools/core_unit_baseline.json"),
    }


def compatible(root: Path, recorded: object) -> bool:
    if not isinstance(recorded, dict) or not isinstance(recorded.get("configuration"), dict):
        return False
    try:
        return recorded == capture(root, recorded["configuration"])
    except (OSError, ValueError):
        return False


def incompatibility(recorded: object) -> str | None:
    """Why a record cannot establish compatibility, or None when it does.

    A refusal that names only "incompatible" leaves the reader unable to tell a
    changed TREE (re-run and the answer changes) from an identity captured
    under an older RULE (re-running is the only way forward, and it will
    succeed). Both are legitimate refusals; they are not the same instruction.
    """
    if not isinstance(recorded, dict) or not isinstance(recorded.get("configuration"), dict):
        return "record carries no verification environment identity"
    rule = recorded.get("identity_rule")
    if rule != IDENTITY_RULE:
        return (
            f"record was captured under verification identity rule {rule or 'legacy (pre-rule)'}; "
            "this engine requires "
            f"{IDENTITY_RULE} -- re-run the verifier to capture a current record"
        )
    return None


#: T-2163: the identity dimensions, in the order a refusal explains them.
#: Anything the classifier names here is a difference ``compatible`` already
#: refuses; the classifier adds words, never permission.
_DIMENSIONS = (
    "schema",
    "configuration",
    "identity_rule",
    "python",
    "platform",
    "environment_sha256",
    "toolchain",
    "configuration_files",
    "baseline",
    "verifiers",
)


def _sha_excerpt(value: object) -> str:
    if (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    ):
        return f"sha256:{value[:16]}"
    return repr(value)


def _leaf_diffs(current: object, recorded: object, path: str) -> list[str]:
    """Leaf-level disagreement paths between two identity subtrees."""
    diffs: list[str] = []
    if isinstance(current, dict) and isinstance(recorded, dict):
        for key in sorted(set(current) | set(recorded)):
            diffs += _leaf_diffs(current.get(key), recorded.get(key), f"{path}.{key}")
    elif isinstance(current, list) and isinstance(recorded, list):
        if len(current) != len(recorded):
            diffs.append(f"{path} length {len(recorded)} -> {len(current)}")
        for index, (leaf_current, leaf_recorded) in enumerate(zip(current, recorded)):
            diffs += _leaf_diffs(leaf_current, leaf_recorded, f"{path}[{index}]")
    elif current != recorded:
        diffs.append(
            f"{path} {_sha_excerpt(recorded)} -> {_sha_excerpt(current)}"
        )
    return diffs


def _dimension_reason(key: str, current: object, recorded: object) -> str:
    if key == "environment_sha256":
        return (
            "identity environment differs: the identity-relevant host "
            f"environment changed (recorded {_sha_excerpt(recorded)}, "
            f"this one {_sha_excerpt(current)})"
        )
    if key == "identity_rule":
        return (
            f"identity rule differs: recorded {recorded!r}, "
            f"this engine requires {IDENTITY_RULE!r}"
        )
    if key == "schema":
        return f"identity schema differs: recorded {recorded!r}, current {current!r}"
    if key == "configuration":
        return "verification configuration differs: recorded "
    if key == "python":
        return "python runtime identity differs: "
    if key == "platform":
        return "host platform differs: "
    if key == "toolchain":
        return "toolchain identity differs: "
    if key == "configuration_files":
        return "host configuration files differ: "
    if key == "baseline":
        return "baseline file identity differs: "
    return f"{key} differs: "


def _resource_reasons(
    key: str, label: str, current: object, recorded: object
) -> list[str]:
    diffs = _leaf_diffs(current, recorded, key)
    return [f"{label}{'; '.join(diffs)}"] if diffs else []


def _verifier_reasons(current: dict, recorded: dict) -> list[str]:
    """The measured T-2162 route case gets its own words.

    The same engine bytes under a different install path are still an identity
    mismatch -- records are not reusable across routes -- but naming the route
    turns a mystery into a routing decision instead of a re-run.
    """
    reasons: list[str] = []
    route_pairs: list[tuple[str, object, object]] = []
    other: list[str] = []
    for name in sorted(set(current) | set(recorded)):
        leaf_current = current.get(name)
        leaf_recorded = recorded.get(name)
        if leaf_current == leaf_recorded:
            continue
        if (
            isinstance(leaf_current, dict)
            and isinstance(leaf_recorded, dict)
            and leaf_current.get("sha256") == leaf_recorded.get("sha256")
            and leaf_current.get("path") != leaf_recorded.get("path")
        ):
            route_pairs.append(
                (name, leaf_recorded.get("path"), leaf_current.get("path"))
            )
            continue
        other.extend(_leaf_diffs(leaf_current, leaf_recorded, f"verifiers.{name}"))
    if route_pairs:
        recorded_roots = {Path(str(item[1])).parent for item in route_pairs}
        current_roots = {Path(str(item[2])).parent for item in route_pairs}
        if len(recorded_roots) == 1 and len(current_roots) == 1:
            reasons.append(
                "verifier route differs: the engine bytes agree (every sha256 "
                f"matches) but were reached through a different install route "
                f"-- recorded verifiers under {next(iter(recorded_roots))}, "
                f"evaluator verifiers under {next(iter(current_roots))}; a "
                "record is not reusable across routes: rerun the verifier "
                "through this evaluator route, or evaluate through the "
                "record's route by launching the canonical saipen transport "
                f"installed from {next(iter(recorded_roots))}; a route "
                "choice only routes the same engine bytes to the records "
                "that route owns, it never converts this record into a "
                "compatible one"
            )
        else:
            for name, recorded_path, current_path in route_pairs:
                reasons.append(
                    f"verifier route differs for {name}: recorded "
                    f"{recorded_path!r}, evaluator {current_path!r}"
                )
    for item in other:
        reasons.append(f"verifier identity differs: {item}")
    return reasons


def dimension_mismatches(current: object, recorded: object) -> list[str]:
    """Why two identity captures disagree, dimension by dimension.

    Pure classification of an already-refused record; it never changes the
    compatibility decision and never names keys it does not recognize.
    Same-rule dimension differences, the failed legacy-rule case and a
    truncated record each get their own words, so the reader's next action
    is a routing decision, not a reflex re-run.
    """
    if not isinstance(current, dict):
        return ["the evaluator captured no verification environment identity"]
    if not isinstance(recorded, dict):
        return ["the recorded verification environment identity is not a mapping"]
    reasons: list[str] = []
    for key in _DIMENSIONS:
        if key == "verifiers":
            if current.get("verifiers") != recorded.get("verifiers"):
                current_verifiers = current.get("verifiers") or {}
                recorded_verifiers = recorded.get("verifiers") or {}
                reasons.extend(_verifier_reasons(current_verifiers, recorded_verifiers))
            continue
        if key not in current:
            continue
        if key not in recorded:
            reasons.append(f"recorded identity is missing the {key} dimension")
            continue
        leaf_current = current.get(key)
        leaf_recorded = recorded.get(key)
        if leaf_current == leaf_recorded:
            continue
        label = _dimension_reason(key, leaf_current, leaf_recorded)
        if key in ("environment_sha256", "identity_rule", "schema"):
            reasons.append(label)
        else:
            reasons.extend(_resource_reasons(key, label, leaf_current, leaf_recorded))
    for key in sorted(set(recorded) - set(_DIMENSIONS)):
        reasons.append(f"recorded identity carries an unrecognized field {key}")
    for key in sorted(set(current) - set(_DIMENSIONS)):
        reasons.append(f"recorded identity is missing the {key} dimension")
    return reasons


def incompatibility_detail(
    root: Path,
    recorded: object,
    configuration: object = None,
    *,
    current: dict | None = None,
) -> str | None:
    """A reader-actionable reason an identity cannot be accepted here.

    ``incompatibility`` stays the rule owner; this adds the dimension words
    for same-rule records. ``current`` is the calling evaluator's live
    capture when it already holds one; the classifier only words the
    difference, it never decides admission.
    """
    reason = incompatibility(recorded)
    if reason is not None:
        return reason
    if current is None:
        try:
            current = capture(root, configuration or recorded["configuration"])
        except (OSError, ValueError) as exc:
            return f"this verification environment cannot be captured: {exc}"
    if current == recorded:
        return None
    reasons = dimension_mismatches(current, recorded)
    return "; ".join(reasons) if reasons else (
        "verification environment identity differs in a way this classifier "
        "does not name"
    )


def replay_supported(recorded: dict) -> bool:
    def unknown(value):
        if isinstance(value, dict):
            return value.get("unknown_runtime_closure") is True or any(
                unknown(child) for child in value.values()
            )
        return isinstance(value, list) and any(unknown(child) for child in value)

    return not unknown(recorded.get("toolchain") or {})


def _write(root: Path, path: Path, payload: dict):
    safe_atomic_write_bytes(
        path, _json_bytes(payload), kind="verification flight", ownership_root=root
    )


def _read_state(root: Path, path: Path) -> dict:
    try:
        prove_owned_dir_chain(path.parent, kind="verification state", ownership_root=root)
        info = prove_owned_regular(path, kind="verification state")
        value = json.loads(read_bound_regular_bytes(path, info, max_bytes=256 * 1024))
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise ValueError("verification state is not an object")
    if not isinstance(value.get("project"), str):
        raise ValueError("verification state has no local project binding")
    if value["project"] != str(root.resolve()):
        # A disposable copied project does not inherit its source's local
        # execution lease. The original namespace is never touched.
        return {}
    return value


def _acquire(lock: FileWriterLock, deadline: float):
    while True:
        if time.monotonic() >= deadline:
            raise TimeoutError("verification executor is still busy; no duplicate was launched")
        try:
            lock.acquire()
            return
        except FileLockBusy:
            time.sleep(0.05)


def _valid_key(value) -> bool:
    return (
        isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)
    )


def _acquire_observed(lock, deadline, observation):
    started = time.monotonic()
    try:
        _acquire(lock, deadline)
    finally:
        observation["coordination_wait_wall_s"] = round(
            observation.get("coordination_wait_wall_s", 0) + time.monotonic() - started, 6
        )


def _observe(root: Path, path: Path, payload: dict):
    # Advisory: missing telemetry cannot turn a valid execution into a failure.
    with contextlib.suppress(OSError, ValueError):
        _write(root, path, payload)


def _load_written(
    root: Path, reference: object, identity: dict, *, allow_infrastructure: bool = False
) -> dict | None:
    """Validate one written receipt against the requested immutable identity.

    ``allow_infrastructure`` is for the LEADER's own publication only (T-2243):
    an INV-INFRA record is a real execution receipt, but it is never a joinable
    or reusable result, so every reuse/join path keeps the default False.
    """
    if not isinstance(reference, dict):
        return None
    try:
        path = root / reference["path"]
        if not path.resolve().is_relative_to((root / ".saipen/evidence").resolve()):
            return None
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != reference.get("sha256"):
            return None
        record = json.loads(raw)
        if not isinstance(record, dict):
            return None
        verdicts = {"PASS", "FAIL"}
        if allow_infrastructure:
            verdicts.add("INFRA_INVALIDATED")
        if (
            record.get("fingerprint") != identity.get("fingerprint")
            or record.get("verification_identity") != identity.get("verification_identity")
            or record.get("family") != identity.get("family")
            or record.get("verdict") not in verdicts
        ):
            return None
        if record.get("verdict") == "PASS" and (
            type(record.get("ran")) is not int or record["ran"] < 1
        ):
            return None
        if record["family"] == "unit":
            from . import core_unit

            if core_unit.full_scope_problem(record):
                return None
            baseline, error = core_unit.load_baseline(root)
            required = ("status", "exit_code", "ran", "red", "new_red", "fixed", "problems")
            if error or any(name not in record for name in required):
                return None
            if core_unit.judge(record, baseline["red"])["verdict"] != record["verdict"]:
                return None
        elif record["family"] == "focused-unit":
            from .focused_unit import record_problem

            if record["verdict"] == "PASS" and record_problem(
                root, record, verification_identity=identity["verification_identity"]
            ):
                return None
        else:
            return None
        return {"path": reference["path"], "sha256": reference["sha256"], "record": record}
    except (KeyError, OSError, ValueError, TypeError, AttributeError):
        return None


class Flight:
    def __init__(self, root: Path, path: Path, identity: dict, prior: dict, requested: int):
        self.root, self.path, self.identity = root, path, identity
        self.state = prior
        self.requested = requested
        self.written = None
        self.reused = False
        self.joined = False

    def publish(self, written: dict):
        valid = _load_written(self.root, written, self.identity, allow_infrastructure=True)
        if valid is None:
            raise ValueError("verification result does not match its requested immutable identity")
        if (
            valid["record"].get("verdict") == "INFRA_INVALIDATED"
            and isinstance(valid["record"].get("infrastructure"), dict)
        ):
            # T-2243: the installed generation moved during the run, so the
            # environment that `compatible` would recompute is NOT the one the
            # run was started against -- that mismatch is the typed finding,
            # not a reason to discard the receipt. The record stays non-PASS
            # and every reuse/join path refuses it.
            pass
        elif not compatible(self.root, self.identity.get("verification_identity")):
            raise ValueError("verification environment changed during execution")
        self.state.update(
            status="COMPLETE",
            finished_ns=time.time_ns(),
            result={"path": written["path"], "sha256": written["sha256"]},
        )
        _write(self.root, self.path, self.state)
        self.written = valid


def _current_account() -> str:
    """Stable local OS account label for cross-account flight diagnostics."""
    if os.name == "nt":
        user = (os.environ.get("USERNAME") or "").strip().lower()
        domain = (os.environ.get("USERDOMAIN") or "").strip().lower()
        if user:
            return f"{domain}\\{user}" if domain else user
        return ""
    try:
        return f"uid:{os.getuid()}"
    except AttributeError:
        return (os.environ.get("USER") or "").strip().lower()


def _is_timestamp(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _flight_start_s(state: dict) -> float | None:
    started_ns = state.get("started_ns")
    if _is_timestamp(started_ns) and started_ns > 0:
        return float(started_ns) / 1_000_000_000.0
    return None


def _pid_identity_state(
    pid: object,
    expected_created: object,
    *,
    flight_start: float | None,
    pid_alive_fn,
    process_created_fn,
) -> str:
    """Classify one recorded PID against its creation time and flight start.

    Never sends signals or terminates any process. Distinguishes a proven live
    owned process (`ALIVE_MATCHED`) from a dead process (`DEAD`), a proven
    reused PID (`REUSED`), an un-timestamped live PID (`UNPROVEN`), and a live
    PID whose creation time the OS refused to expose (`INACCESSIBLE`, e.g.,
    Windows ERROR_ACCESS_DENIED on a reused SYSTEM/foreign service PID).
    """
    if type(pid) is not int or pid <= 0:
        return "DEAD"
    if not pid_alive_fn(pid):
        return "DEAD"
    observed = process_created_fn(pid)
    if _is_timestamp(observed):
        if _is_timestamp(expected_created):
            if abs(float(expected_created) - float(observed)) < 2.0:
                return "ALIVE_MATCHED"
            return "REUSED"
        if flight_start is not None and float(observed) < flight_start - 2.0:
            return "REUSED"
        return "UNPROVEN"
    # Process may have exited between pid_alive() and _process_created().
    if not pid_alive_fn(pid):
        return "DEAD"
    return "INACCESSIBLE"


def _owner_identity_state(
    state: dict,
    owner: dict | None,
    *,
    pid_alive_fn,
    process_created_fn,
) -> str:
    """Classify the flight creator/owner process (never kills anything)."""
    owner_pid = (
        owner.get("pid")
        if isinstance(owner, dict) and type(owner.get("pid")) is int
        else state.get("pid")
    )
    owner_created = (
        owner.get("pid_created")
        if isinstance(owner, dict) and owner.get("pid_created") is not None
        else state.get("pid_created")
    )
    return _pid_identity_state(
        owner_pid,
        owner_created,
        flight_start=None,
        pid_alive_fn=pid_alive_fn,
        process_created_fn=process_created_fn,
    )


def register_sandbox(path: Path):
    """Attach existing owner-stamped sandboxes to an execution's recovery record."""
    current = _ACTIVE.get()
    if current is None:
        return
    resolved = path.resolve()
    current.state.setdefault("sandboxes", []).append(str(resolved))
    current.state.setdefault("temp_root", str(resolved.parent))
    from .core_unit import SANDBOX_OWNER

    stamp_path = resolved / SANDBOX_OWNER
    stamp = json.loads(stamp_path.read_text(encoding="utf-8"))
    stamp["verification_flight"] = current.state["execution"]
    if current.state.get("pid_created") is not None:
        stamp.setdefault("pid_created", current.state["pid_created"])
    if current.state.get("account"):
        stamp.setdefault("account", current.state["account"])
    stamp_path.write_text(json.dumps(stamp), encoding="utf-8")
    _write(current.root, current.path, current.state)


def _is_cross_account_flight(state: dict, owner: dict | None) -> bool:
    flight_account = (
        (owner.get("account") if isinstance(owner, dict) else None)
        or state.get("account")
        or ""
    )
    current_account = _current_account()
    return bool(flight_account and current_account and flight_account != current_account)


def _readers_alive(state: dict) -> bool:
    """Whether an interrupted verification flight still has a proven live reader.

    T-2177: PID existence alone is not ownership. On Windows, a dead reader PID
    reused by a SYSTEM/foreign service makes `pid_alive()` answer True
    (ERROR_ACCESS_DENIED) while `_process_created()` returns None. Failing open
    on `observed is None` locked fresh verifications forever. Equally, another
    OS account on the same host can run with a different TEMP root; recovery
    accepts a non-symlink `saipen-core-unit-*` sandbox in another temp root
    ONLY when its `owner.json` (or recorded flight `temp_root`) proves binding
    to the exact project and execution flight, and never deletes or kills
    foreign resources.
    """
    from .core_unit import SANDBOX_OWNER, pid_alive
    from .inflight import _process_created

    temp = Path(tempfile.gettempdir()).resolve()
    flight_start = _flight_start_s(state)
    recorded_temp_raw = state.get("temp_root")
    recorded_temp: Path | None = None
    if isinstance(recorded_temp_raw, str) and recorded_temp_raw.strip():
        with contextlib.suppress(OSError, ValueError):
            recorded_temp = Path(recorded_temp_raw).resolve()

    for raw in state.get("sandboxes") or []:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(
                "verification recovery names a sandbox outside its owned temp namespace"
            )
        raw_path = Path(raw)
        if not raw_path.name.startswith("saipen-core-unit-") or raw_path.is_symlink():
            raise ValueError(
                "verification recovery names a sandbox outside its owned temp namespace"
            )
        path = raw_path.resolve()
        if not path.name.startswith("saipen-core-unit-") or path.is_symlink():
            raise ValueError(
                "verification recovery names a sandbox outside its owned temp namespace"
            )
        same_temp = path.parent == temp
        cross_temp_recorded = recorded_temp is not None and path.parent == recorded_temp
        stamp_path = path / SANDBOX_OWNER
        if stamp_path.is_symlink():
            raise ValueError("verification recovery sandbox ownership is unreadable")
        if not same_temp:
            # Cross-account TEMP recovery (Campaign XXIII §7): only a genuine
            # `saipen-core-unit-*` sandbox bound to THIS project and execution
            # flight (or its recorded temp_root) is admitted for read-only
            # liveness inspection. Arbitrary outside paths stay refused.
            #
            # T-2202: When TEMP migrates (e.g. C:\Temp -> V:\_TEMP_) after a
            # legacy flight that did not record `temp_root`, a recorded
            # `saipen-core-unit-*` sandbox directory that no longer exists on
            # disk cannot host a live reader; admit recovery ONLY when the
            # recorded flight owner PID is valid and proven DEAD or REUSED.
            try:
                owner = json.loads(stamp_path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                if cross_temp_recorded:
                    continue
                if not raw_path.exists() and not path.exists():
                    owner_pid = state.get("pid")
                    if type(owner_pid) is int and owner_pid > 0:
                        owner_state = _owner_identity_state(
                            state,
                            None,
                            pid_alive_fn=pid_alive,
                            process_created_fn=_process_created,
                        )
                        if owner_state in {"DEAD", "REUSED"}:
                            continue
                raise ValueError(
                    "verification recovery names a sandbox outside its owned temp namespace"
                ) from None
            except PermissionError:
                owner_state = _owner_identity_state(
                    state, None, pid_alive_fn=pid_alive, process_created_fn=_process_created
                )
                if cross_temp_recorded and owner_state in {"DEAD", "REUSED"}:
                    continue
                raise ValueError(
                    "verification recovery sandbox ownership is unreadable across accounts"
                ) from None
            except (OSError, ValueError):
                raise ValueError("verification recovery sandbox ownership is unreadable") from None
            if (
                not isinstance(owner, dict)
                or owner.get("verification_flight") != state.get("execution")
                or owner.get("project") != state.get("project")
            ):
                raise ValueError(
                    "verification recovery names a sandbox outside its owned temp namespace"
                )
        else:
            try:
                owner = json.loads(stamp_path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                raise ValueError("verification recovery sandbox ownership is unreadable") from None
            if not isinstance(owner, dict) or owner.get("verification_flight") != state.get(
                "execution"
            ):
                raise ValueError("verification recovery sandbox has a different execution owner")

        pid = owner.get("reader")
        spawn_phase = owner.get("spawn_phase")
        if pid is None:
            if os.name != "nt" and spawn_phase == "STARTING":
                if owner.get("spawn_guard") == "posix-pipe-v1":
                    continue  # The bootstrap cannot release a verifier before PID registration.
                raise ValueError("interrupted spawn has no bound reader; platform recovery required")
            # COPYING or Windows Job-guarded STARTING with no bound reader PID.
            continue

        if type(pid) is not int:
            continue

        created = owner.get("reader_created")
        reader_state = _pid_identity_state(
            pid,
            created,
            flight_start=flight_start,
            pid_alive_fn=pid_alive,
            process_created_fn=_process_created,
        )
        if reader_state == "ALIVE_MATCHED":
            return True
        if reader_state == "REUSED":
            # Proven different process (creation time mismatch): never check
            # process group under the reused PID and never kill anything.
            continue
        if reader_state == "DEAD":
            if os.name != "nt":
                from .process_tree import ProcessTree

                if ProcessTree.group_pids(pid):
                    return True
            continue

        # `reader_state` is `INACCESSIBLE` (observed is None while pid_alive is
        # True, e.g., Windows ERROR_ACCESS_DENIED on a reused SYSTEM service)
        # or `UNPROVEN` (missing `reader_created` timestamp). Never fail open
        # on `None` alone: require independent positive ownership proof.
        owner_state = _owner_identity_state(
            state, owner, pid_alive_fn=pid_alive, process_created_fn=_process_created
        )
        if owner_state == "ALIVE_MATCHED":
            return True
        if _is_cross_account_flight(state, owner) and owner_state not in {"DEAD", "REUSED"}:
            return True
        if os.name != "nt":
            from .process_tree import ProcessTree

            if ProcessTree.group_pids(pid):
                return True
    return False


@contextlib.contextmanager
def single_flight(
    root: Path,
    identity: dict,
    *,
    fresh=False,
    timeout=33000,
    available=None,
    request_started_ns=None,
    request_started_monotonic=None,
    consumer=None,
):
    """One execution per compatible identity; OS death releases ownership.

    Waiter cancellation never cancels the executor. An interrupted executor's
    still-live recorded reader prevents an overlapping replacement.
    """
    root = root.resolve()
    key = digest(identity)
    registered = time.time_ns()
    requested = request_started_ns or registered
    began = request_started_monotonic or time.monotonic()
    deadline = began + timeout
    path = root / ".saipen/cache/verification-flights" / f"{key}.json"
    observation_path = root / ".saipen/cache/verification-observations" / f"{uuid.uuid4().hex}.json"
    observation = {
        "schema": 1,
        "kind": "single-flight-request",
        "key": key,
        "family": identity.get("family"),
        "fingerprint": identity.get("fingerprint"),
        "requested_ns": requested,
        "pid": os.getpid(),
        "fresh": bool(fresh),
        "status": "REQUESTED",
    }
    if consumer is not None:
        observation["ticket"] = consumer
    _observe(root, observation_path, observation)
    lock = FileWriterLock(root / ".saipen/locks" / f"verification-{key}.lock", root)
    executor = None
    try:
        _acquire_observed(lock, deadline, observation)
        prior = _read_state(root, path)
        if prior and (prior.get("schema") != 1 or prior.get("identity") != identity):
            raise ValueError("verification flight identity is mismatched or incomplete")
        flight = Flight(root, path, identity, prior, requested)
        if prior.get("identity") == identity and prior.get("status") == "COMPLETE":
            written = _load_written(root, prior.get("result"), identity)
            replay = replay_supported(identity.get("verification_identity") or {})
            joined = (prior.get("finished_ns") or 0) >= (requested if replay else registered)
            if written is None:
                # Superseded stale flight (T-1604): the prior COMPLETE
                # receipt no longer loads for THIS identity -- most often
                # an INFRA_INVALIDATED record, which _load_written rejects
                # by design on every reuse/join path. That is proof the
                # machine moved during that run, not proof this request is
                # invalid: fall through and re-execute instead of wedging
                # every future verification of this identity (including
                # --fresh, which previously could not bypass the raise).
                # A digest-corrupt PASS/FAIL record still cannot be
                # JOINED -- publish-time validation refuses it -- it just
                # stops blocking replacement executions.
                flight.state = {}
            elif replay and (joined or not fresh):
                flight.written, flight.reused, flight.joined = written, True, joined
        if (
            flight.written is None
            and available is not None
            and not fresh
            and replay_supported(identity.get("verification_identity") or {})
        ):
            from .inflight import _process_created

            flight.state = {
                "schema": 1,
                "project": str(root),
                "identity": identity,
                "pid": os.getpid(),
                "pid_created": _process_created(os.getpid()),
                "account": _current_account(),
                "temp_root": str(Path(tempfile.gettempdir()).resolve()),
                "execution": uuid.uuid4().hex,
                "started_ns": time.time_ns(),
                "sandboxes": [],
            }
            flight.publish(available)
            flight.reused = True
        if flight.written is None:
            # Serialize incompatible configurations too: they cannot overwrite
            # the single project in-flight marker or oversubscribe the host.
            executor = FileWriterLock(root / ".saipen/locks/verification-executor.lock", root)
            _acquire_observed(executor, deadline, observation)
            lane_path = root / ".saipen/cache/verification-executor.json"
            lane = _read_state(root, lane_path)
            if lane.get("key") and lane["key"] != key:
                if not _valid_key(lane["key"]):
                    raise ValueError("verification executor lease identity is invalid")
                old_state = _read_state(root, path.with_name(f"{lane['key']}.json"))
                if old_state.get("status") in {"RUNNING", "INTERRUPTED"} and _readers_alive(
                    old_state
                ):
                    raise ValueError("previous verification has a live owned reader")
            if prior.get("status") in {"RUNNING", "INTERRUPTED"} and _readers_alive(prior):
                raise ValueError(
                    "interrupted verification still has a live owned reader; replacement refused"
                )
            from .inflight import _process_created

            flight.state = {
                "schema": 1,
                "project": str(root),
                "identity": identity,
                "status": "RUNNING",
                "started_ns": time.time_ns(),
                "pid": os.getpid(),
                "pid_created": _process_created(os.getpid()),
                "account": _current_account(),
                "temp_root": str(Path(tempfile.gettempdir()).resolve()),
                "execution": uuid.uuid4().hex,
                "sandboxes": [],
            }
            _write(root, path, flight.state)
            _write(root, lane_path, {"schema": 1, "project": str(root), "key": key})
        token = _ACTIVE.set(flight if flight.written is None else None)
        try:
            yield flight
            if flight.written is None:
                raise ValueError(
                    "verification exited without publishing a complete execution receipt"
                )
            observation.update(
                status="COMPLETE",
                reused=flight.reused,
                joined=flight.joined,
                verdict=flight.written["record"]["verdict"],
                record=flight.written["path"],
            )
        except BaseException:
            if flight.written is None:
                flight.state.update(status="INTERRUPTED", finished_ns=time.time_ns())
                _write(root, path, flight.state)
            raise
        finally:
            _ACTIVE.reset(token)
    finally:
        observation.update(elapsed_wall_s=round(time.monotonic() - began, 6))
        if observation["status"] == "REQUESTED":
            observation["status"] = "INTERRUPTED"
        _observe(root, observation_path, observation)
        if executor is not None:
            executor.release()
        lock.release()
