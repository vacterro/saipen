"""Project artifact placement and owned disposable-run lifecycle.

`.saipen` remains the canonical control plane. This module owns only ordinary
project placement, ownership markers and cleanup eligibility. Durability,
promotion and evidence retention remain governed by STORAGE.md and the storage,
evidence and garbage-collection owners.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import stat
import tempfile
from pathlib import Path

from .paths import safe_atomic_write_bytes

POLICY_REL = Path(".saipen") / "policy.json"
POLICY_KEY = "project_hygiene"
RUN_MARKER = "RUN.json"
INSTRUCTION_FILE = "AGENTS.md"
MARKER_BEGIN = "<!-- SAIPEN:HYGIENE:BEGIN -->"
MARKER_END = "<!-- SAIPEN:HYGIENE:END -->"
GIT_BEGIN = "# >>> SAIPEN HYGIENE (managed) >>>"
GIT_END = "# <<< SAIPEN HYGIENE (managed) <<<"

CLASSES = (
    "smoke", "probes", "tmp", "logs", "reports", "cache", "build", "sandbox", "quarantine",
)
ZERO_RETENTION = frozenset({"smoke", "tmp", "cache", "build", "sandbox"})
DIAGNOSTIC = frozenset({"logs", "reports", "probes"})
NEVER_AUTO = frozenset({"quarantine"})
SOURCE_CANDIDATES = (
    "src", "app", "lib", "packages", "modules", "addons", "plugins", "content", "engine", "ae", "c4d",
)
TEST_CANDIDATES = ("tests", "test", "spec", "__tests__")
INPUT_CANDIDATES = ("_input", "input", "inputs")
OUTPUT_CANDIDATES = ("_output", "output", "dist", "releases")
DEFAULTS = {
    "enabled": True,
    "workspace_root": "_work",
    "input_root": "_input",
    "output_root": "_output",
    "create_directories": "lazy",
    "cleanup": "owned_disposable",
    "unknown_files": "preserve_and_classify",
    "root_pollution": "preserve_and_classify",
    "retention_hours": 72,
    "allowed_root_extra": [],
}

_RUN_ID = re.compile(r"run-[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_DEVICE_NAMES = frozenset({"nul", "con", "aux", "prn", "com1", "com2", "com3", "com4", "lpt1", "lpt2", "lpt3"})
_SCRATCH_SUFFIXES = (".log", ".out", ".tmp", ".trace", ".orig", ".rej")
_SCRATCH_PREFIXES = ("smoke_", "smoke-", "debug_", "debug-", "probe_", "probe-", "scratch_", "scratch-")


def _now():
    return dt.datetime.now(dt.timezone.utc)


def _stamp(moment=None):
    return (moment or _now()).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_time(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None
    return parsed.replace(tzinfo=dt.timezone.utc)


def _identity(path):
    return os.path.normcase(os.path.abspath(str(path)))


def is_inside(path, root):
    try:
        candidate = _identity(Path(path).resolve(strict=False))
        base = _identity(Path(root).resolve(strict=False))
        return os.path.commonpath((candidate, base)) == base
    except (OSError, ValueError, RuntimeError):
        return False


def is_link(path):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def load_policy(root):
    policy = json.loads(json.dumps(DEFAULTS))
    provenance = "default"
    problem = None
    path = Path(root) / POLICY_REL
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        raw = None
    except (OSError, UnicodeError, ValueError) as exc:
        problem = f"{path}: {exc}"
    if isinstance(raw, dict) and POLICY_KEY in raw:
        block = raw[POLICY_KEY]
        if not isinstance(block, dict):
            problem = f"{path}: {POLICY_KEY} must be an object"
        else:
            unknown = sorted(set(block) - set(DEFAULTS))
            if unknown:
                problem = f"{path}: unknown key(s): {', '.join(unknown)}"
            else:
                merged = json.loads(json.dumps(DEFAULTS))
                merged.update(block)
                valid = True
                for key in ("workspace_root", "input_root", "output_root"):
                    if not isinstance(merged[key], str) or not merged[key].strip():
                        problem = f"{path}: {key} must be a non-empty relative path"
                        valid = False
                if type(merged["retention_hours"]) is not int or merged["retention_hours"] < 0:
                    problem = f"{path}: retention_hours must be a non-negative integer"
                    valid = False
                if not isinstance(merged["allowed_root_extra"], list) or any(
                    not isinstance(item, str) for item in merged["allowed_root_extra"]
                ):
                    problem = f"{path}: allowed_root_extra must be a list of names"
                    valid = False
                if merged["enabled"] is not True:
                    problem = f"{path}: basic hygiene safety cannot be disabled"
                    valid = False
                if valid:
                    candidate = Path(merged["workspace_root"])
                    resolved = (
                        (Path(root).resolve(strict=False) / candidate).resolve(strict=False)
                        if not candidate.is_absolute() else candidate.resolve(strict=False)
                    )
                    if candidate.is_absolute() or not is_inside(resolved, Path(root)) or _identity(resolved) == _identity(Path(root).resolve(strict=False)):
                        problem = f"{path}: workspace_root must be a strict project-relative descendant"
                    else:
                        policy = merged
                        provenance = "project"
    policy["provenance"] = provenance
    policy["problem"] = problem
    return policy


def workspace_root(root, policy=None):
    base = Path(root).resolve(strict=False)
    selected = policy or load_policy(base)
    candidate = Path(selected["workspace_root"])
    if candidate.is_absolute():
        return base / DEFAULTS["workspace_root"]
    resolved = (base / candidate).resolve(strict=False)
    if not is_inside(resolved, base) or _identity(resolved) == _identity(base):
        return base / DEFAULTS["workspace_root"]
    return resolved


def _existing(base, names):
    return [name for name in names if (base / name).is_dir() and not is_link(base / name)]


def discover_layout(root, policy=None):
    base = Path(root)
    selected = policy or load_policy(base)
    return {
        "project_root": str(base),
        "workspace_root": str(workspace_root(base, selected)),
        "source_roots": _existing(base, SOURCE_CANDIDATES),
        "test_roots": _existing(base, TEST_CANDIDATES),
        "approved_native_cache_roots": [
            name for name in (".gradle", ".m2", ".nuget", ".cargo", "node_modules", ".venv", "venv")
            if (base / name).is_dir() and not is_link(base / name)
        ],
        "input_roots": _existing(base, INPUT_CANDIDATES) or [selected["input_root"]],
        "output_roots": _existing(base, OUTPUT_CANDIDATES) or [selected["output_root"]],
        "durable_evidence_roots": [".saipen/evidence"] if (base / ".saipen/evidence").is_dir() else [],
        "approved_build_roots": [name for name in ("build", "dist") if (base / name).is_dir()],
        "policy_provenance": selected["provenance"],
    }


def class_dir(root, cls, policy=None):
    if cls not in CLASSES:
        raise ValueError(f"unknown workspace class {cls!r}")
    return workspace_root(root, policy) / cls


def artifact_path(root, cls, *, producer="saipen", run_id=None, policy=None):
    if cls in ("input", "output"):
        raise ValueError("input/output roots are authoritative locations, not disposable run classes")
    return class_dir(root, cls, policy) / f"run-{run_id or os.urandom(8).hex()}"


def _lease_path(root):
    return Path(root) / ".saipen" / "cache" / "hygiene-ownership.json"


def _load_leases(root):
    path = _lease_path(root)
    if is_link(path) or not path.is_file():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError):
        return {}
    leases = value.get("leases") if isinstance(value, dict) else None
    return leases if isinstance(leases, dict) else {}


def _store_lease(root, run_id, record):
    from .lock import WriterLock

    path = _lease_path(root)
    writer = WriterLock(root)
    writer.acquire()
    try:
        leases = _load_leases(root)
        leases[run_id] = {
            "run": str(Path(record["project_root"]) / workspace_root(root) / record["class"] / f"run-{run_id}"),
            "nonce": record["nonce"],
        }
        safe_atomic_write_bytes(
            path,
            (json.dumps({"schema_version": 1, "leases": leases}, indent=2, sort_keys=True) + "\n").encode("utf-8"),
            kind="hygiene ownership lease registry",
            ownership_root=root,
        )
    finally:
        writer.release()


def _read_marker(run):
    path = Path(run) / RUN_MARKER
    if is_link(path) or not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _write_marker(run, record):
    safe_atomic_write_bytes(
        Path(run) / RUN_MARKER,
        (json.dumps(record, indent=2, sort_keys=True) + "\n").encode("utf-8"),
        kind="hygiene owner marker",
        ownership_root=Path(record["project_root"]),
    )


def new_run(root, cls, producer, *, run_id=None, now=None):
    base = Path(root).resolve(strict=False)
    selected = load_policy(base)
    target_root = workspace_root(base, selected)
    if not is_inside(target_root, base) or _identity(target_root) == _identity(base):
        raise ValueError("workspace root must be a strict descendant of the project")
    identity = run_id or os.urandom(8).hex()
    if not _RUN_ID.fullmatch(f"run-{identity}"):
        raise ValueError("run id must be a bounded safe path component")
    directory = artifact_path(base, cls, producer=producer, run_id=identity, policy=selected)
    if is_link(directory.parent) or is_link(directory):
        raise ValueError("workspace path contains a link or reparse point")
    directory.mkdir(parents=True, exist_ok=False)
    record = {
        "schema_version": 1,
        "project_root": str(base),
        "project_identity": _identity(base),
        "run_id": identity,
        "class": cls,
        "producer": str(producer),
        "state": "active",
        "created_at": _stamp(now),
        "settled_at": None,
        "pinned": False,
        "nonce": os.urandom(32).hex(),
    }
    _write_marker(directory, record)
    _store_lease(base, identity, record)
    return {"ok": True, "code": "HYGIENE_RUN", "run": str(directory), **record}


def settle(run, *, state="settled", detail=None, pinned=False):
    directory = Path(run)
    record = _read_marker(directory)
    if record is None:
        return {"ok": False, "code": "HYGIENE_RUN_UNPROVEN", "run": str(directory)}
    if state not in ("settled", "failed"):
        return {"ok": False, "code": "HYGIENE_FAILED", "detail": f"unknown state {state!r}"}
    if not is_inside(directory, workspace_root(record["project_root"])):
        return {"ok": False, "code": "HYGIENE_RUN_UNPROVEN", "run": str(directory)}
    lease = _load_leases(Path(record["project_root"])).get(record.get("run_id"))
    if not isinstance(lease, dict) or lease.get("nonce") != record.get("nonce"):
        return {"ok": False, "code": "HYGIENE_RUN_UNPROVEN", "run": str(directory)}
    record.update(state=state, settled_at=_stamp(), pinned=bool(pinned))
    if detail:
        record["detail"] = str(detail)
    _write_marker(directory, record)
    return {"ok": True, "code": "HYGIENE_RUN_SETTLED", **record}


def _owned_record(root, run):
    record = _read_marker(run)
    if not record:
        return None
    expected_root = Path(root).resolve(strict=False)
    lease = _load_leases(expected_root).get(record.get("run_id"))
    if not isinstance(lease, dict) or lease.get("nonce") != record.get("nonce"):
        return None
    if Path(lease.get("run") or "").resolve(strict=False) != run.resolve(strict=False):
        return None
    if record.get("schema_version") != 1 or record.get("project_identity") != _identity(expected_root):
        return None
    if Path(record.get("project_root") or "").resolve(strict=False) != expected_root:
        return None
    if record.get("class") not in CLASSES or run.name != f"run-{record.get('run_id')}":
        return None
    if run.parent != class_dir(root, record["class"]):
        return None
    return record


def registered_run(run, root=None):
    """The marker record when `run` is a REGISTERED workspace run, else None.

    SRC-471:R011: the coverage walk asks one question -- may this directory's
    content be excluded from the shipped-document surface as owned temporary
    work? `_owned_record` proves a run is LIVE (lease nonce); a released run
    keeps no lease but keeps its ownership record in its marker. The marker
    JSON is the workspace contract -- schema version, project identity, run
    id, class and placement -- so a bare `RUN.json` filename is never
    ownership and an unregistered scratch directory stays visible instead of
    being pruned as if it were disposable.
    """
    run = Path(run)
    record = _read_marker(run)
    if not record or record.get("schema_version") != 1:
        return None
    if root is not None:
        base = Path(root).resolve(strict=False)
    else:
        try:
            base = Path(str(record.get("project_root") or "")).resolve(strict=False)
        except OSError:
            return None
    if record.get("project_identity") != _identity(base):
        return None
    try:
        if Path(str(record.get("project_root") or "")).resolve(strict=False) != base:
            return None
    except OSError:
        return None
    if record.get("class") not in CLASSES:
        return None
    if run.name != f"run-{record.get('run_id')}":
        return None
    try:
        if run.parent.resolve(strict=False) != class_dir(base, record["class"]):
            return None
    except OSError:
        return None
    return record


def owned_runs(root, policy=None):
    base = Path(root)
    selected = policy or load_policy(base)
    parent_root = workspace_root(base, selected)
    found = []
    if not parent_root.is_dir() or is_link(parent_root):
        return found
    for cls in CLASSES:
        parent = parent_root / cls
        if not parent.is_dir() or is_link(parent):
            continue
        for entry in sorted(parent.iterdir()):
            if not entry.is_dir() or is_link(entry) or entry.name.startswith(".trash-"):
                continue
            record = _owned_record(base, entry)
            if record is None:
                found.append({"run": str(entry), "class": cls, "owned": False, "state": "unproven"})
            else:
                found.append({"run": str(entry), **record, "owned": True})
    return found


def _git_tracked(root):
    import subprocess

    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z"], capture_output=True, timeout=30, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return {item for item in proc.stdout.decode("utf-8", "replace").split("\0") if item}


def _scratch_name(name):
    lowered = name.lower()
    return lowered in _DEVICE_NAMES or lowered.endswith(_SCRATCH_SUFFIXES) or lowered.startswith(_SCRATCH_PREFIXES)


def root_findings(root, policy=None):
    base = Path(root)
    selected = policy or load_policy(base)
    tracked = _git_tracked(base)
    layout = discover_layout(base, selected)
    keep = {
        ".git", ".saipen", ".gitignore", ".gitattributes", ".gitmodules", ".editorconfig",
        "AGENTS.md", "CLAUDE.md", "GEMINI.md", "README", "README.md", "LICENSE", "LICENSE.md",
        "CHANGELOG.md", "VERSION", "Makefile", "Dockerfile", "package.json", "package-lock.json",
        "pnpm-lock.yaml", "yarn.lock", "pyproject.toml", "setup.py", "setup.cfg", "requirements.txt",
        "tox.ini", "ruff.toml", "pytest.ini", "tsconfig.json", "Cargo.toml", "go.mod", "go.sum",
    }
    keep.update({
        ".cbmignore", ".claude", ".freebuff", ".mcp.json", ".pytest_cache", ".ruff_cache",
        ".mypy_cache", ".workbuddy-ai", ".saiwork", ".zcode", ".idea", ".vscode", "audit",
        "bin", "bootstrap", "docs", "assets", "tools", "extensions", "saipen", "tests",
        "desktop.ini", "provable", "impl1.md",
    })
    keep.update(selected["allowed_root_extra"])
    keep.update(layout["source_roots"] + layout["test_roots"] + layout["input_roots"] + layout["output_roots"])
    findings = []
    for entry in sorted(base.iterdir()):
        name = entry.name
        if name in keep or _identity(entry) == _identity(workspace_root(base, selected)):
            continue
        if is_link(entry):
            findings.append({"code": "ROOT_LINK_PRESERVED", "path": name, "action": "preserve"})
        elif tracked is None:
            findings.append({"code": "ROOT_UNVERIFIED", "path": name, "action": "preserve"})
        elif name in tracked or any(item.startswith(name + "/") for item in tracked):
            continue
        elif entry.is_file() and entry.stat().st_size == 0:
            findings.append({"code": "ROOT_EMPTY_FILE", "path": name, "action": "classify"})
        elif entry.is_dir() and _scratch_name(name):
            findings.append({"code": "ROOT_SCRATCH_DIR", "path": name, "action": "classify"})
        elif _scratch_name(name):
            findings.append({"code": "ROOT_SCRATCH_FILE", "path": name, "action": "classify"})
        elif entry.is_dir() and not any(entry.iterdir()):
            findings.append({"code": "ROOT_EMPTY_DIR", "path": name, "action": "preserve"})
        else:
            findings.append({"code": "ROOT_UNKNOWN", "path": name, "action": "preserve"})
    return findings


def _structural_problems(root, run, record):
    problems = []
    if is_link(run):
        problems.append("run is a link/reparse point")
        return problems
    for base, dirs, files in os.walk(run, followlinks=False):
        base_path = Path(base)
        for name in list(dirs):
            child = base_path / name
            if is_link(child):
                problems.append(f"{child.relative_to(root)}: linked/reparse directory")
                dirs.remove(name)
            elif name == ".git":
                problems.append(f"{child.relative_to(root)}: nested Git ownership")
                dirs.remove(name)
        for name in files:
            child = base_path / name
            if is_link(child):
                problems.append(f"{child.relative_to(root)}: linked/reparse file")
            elif getattr(os.lstat(child), "st_nlink", 1) > 1:
                problems.append(f"{child.relative_to(root)}: hard-linked content")
    return problems


def _trash_and_remove(root, run, cls):
    from .gc import _append_progress, _fingerprint, _guarded_hit, git_guard
    from .lock import WriterLock

    writer = WriterLock(root)
    try:
        writer.acquire()
    except PermissionError:
        return False, ["project writer lock is held; cleanup deferred"]
    try:
        return _trash_and_remove_locked(root, run, cls)
    finally:
        writer.release()


def _trash_and_remove_locked(root, run, cls):
    from .effects import FS_DELETE
    from .gc import _append_progress, _fingerprint, _guarded_hit, git_guard
    from .protected_root import check as hold_check

    held = hold_check(root, [run.relative_to(root).as_posix()], effect=FS_DELETE)
    if held["verdict"] != "ALLOW":
        return False, [held["detail"]]
    guard = git_guard(root)
    if not guard.get("ok"):
        return False, [f"Git guard unavailable: {guard.get('code')}"]
    from .gc import _guarded_hit

    relative = run.relative_to(root).as_posix()
    if _guarded_hit(relative, guard["guarded"]):
        return False, ["Git owns the run or a descendant"]
    progress = root / ".saipen" / "gc" / "runs" / f"hygiene-{os.urandom(8).hex()}.progress.jsonl"
    _append_progress(progress, {"event": "DELETE_STARTED", "path": relative})
    tomb = run.with_name(f".trash-{os.urandom(4).hex()}-{run.name}")
    try:
        before = _fingerprint(root, relative)
        if not before or _fingerprint(root, relative) != before:
            return False, ["run changed before cleanup"]
        os.replace(run, tomb)
    except OSError as exc:
        return False, [str(exc)]
    from .gc import _remove_tree

    _removed, problems = _remove_tree(tomb, root, progress, tomb.name)
    _append_progress(progress, {"event": "DELETE_CONFIRMED", "path": relative})
    return not problems, problems


def mark_failure_reviewed(run, note: str, *, now=None):
    """Record that a human/agent reviewed a failed run's diagnostics.

    Review is explicit evidence, never age: an UNREVIEWED failed workspace is
    preserved forever (its diagnostics may be the only copy of a real defect).
    A reviewed failure becomes ordinary disposable work after retention, and
    `clean(reviewed_failures=True)` removes it while its metadata survives in
    the GC progress record.
    """
    directory = Path(run)
    record = _read_marker(directory)
    if record is None:
        return {"ok": False, "code": "HYGIENE_RUN_UNPROVEN", "run": str(directory)}
    if record.get("state") != "failed":
        return {
            "ok": False,
            "code": "HYGIENE_FAILED",
            "detail": "only a FAILED run has diagnostics to review",
            "run": str(directory),
        }
    if not is_inside(directory, workspace_root(record["project_root"])):
        return {"ok": False, "code": "HYGIENE_RUN_UNPROVEN", "run": str(directory)}
    lease = _load_leases(Path(record["project_root"])).get(record.get("run_id"))
    if not isinstance(lease, dict) or lease.get("nonce") != record.get("nonce"):
        return {"ok": False, "code": "HYGIENE_RUN_UNPROVEN", "run": str(directory)}
    record.update(
        failure_reviewed=True,
        failure_review_note=str(note or ""),
        failure_reviewed_at=_stamp(now),
    )
    _write_marker(directory, record)
    return {"ok": True, "code": "HYGIENE_FAILURE_REVIEWED", **record}


def clean(root, *, now=None, dry_run=False, reviewed_failures=False):
    base = Path(root).resolve(strict=False)
    selected = load_policy(base)
    moment = now or _now()
    removed, kept = [], []
    for run in owned_runs(base, selected):
        record = dict(run)
        path = Path(run["run"])
        if not run["owned"]:
            kept.append({**record, "reason": "unproven-owner"})
            continue
        if run["state"] == "active":
            kept.append({**record, "reason": "active"})
            continue
        if run.get("pinned"):
            kept.append({**record, "reason": "pinned"})
            continue
        if run["state"] == "failed" and not (
            reviewed_failures and run.get("failure_reviewed") is True
        ):
            # Unreviewed failure diagnostics are preserved, never age-swept.
            kept.append({**record, "reason": "failure-diagnostics"})
            continue
        cls = run["class"]
        if cls in NEVER_AUTO:
            kept.append({**record, "reason": "never-auto"})
            continue
        settled = _parse_time(run.get("settled_at")) or _parse_time(run.get("created_at"))
        if settled is None:
            kept.append({**record, "reason": "unproven-age"})
            continue
        retention = 0 if cls in ZERO_RETENTION else selected["retention_hours"]
        if (moment - settled).total_seconds() < retention * 3600:
            kept.append({**record, "reason": "retention"})
            continue
        problems = _structural_problems(base, path, record)
        if problems:
            kept.append({**record, "reason": "; ".join(problems)})
            continue
        if dry_run:
            removed.append({**record, "dry_run": True})
            continue
        ok, problems = _trash_and_remove(base, path, cls)
        if ok:
            removed.append(record)
        else:
            kept.append({**record, "reason": "; ".join(problems)})
    if not dry_run:
        for cls in CLASSES:
            parent = class_dir(base, cls, selected)
            if parent.is_dir() and not is_link(parent) and not any(parent.iterdir()):
                try:
                    parent.rmdir()
                except OSError:
                    pass
    if not dry_run and (removed or kept):
        from .gc import _append_progress

        _append_progress(
            base / ".saipen" / "gc" / "runs" / f"hygiene-summary-{os.urandom(8).hex()}.progress.jsonl",
            {"event": "HYGIENE_CLEANED", "removed": len(removed), "kept": len(kept)},
        )
    return {

        "ok": True,
        "code": "HYGIENE_CLEANED",
        "dry_run": dry_run,
        "removed": removed,
        "kept": kept,
        "unknown_root_files_preserved": True,
    }


def audit(root):
    base = Path(root)
    selected = load_policy(base)
    runs = owned_runs(base, selected)
    findings = root_findings(base, selected)
    return {
        "ok": True,
        "code": "HYGIENE_FINDINGS" if findings else "HYGIENE_OK",
        "policy": selected,
        "layout": discover_layout(base, selected),
        "runs": runs,
        "root_findings": findings,
        "cleanup_preview": clean(base, dry_run=True),
    }


def status(root):
    report = audit(root)
    runs = report["runs"]
    return {
        "ok": True,
        "code": "HYGIENE_STATUS",
        "enabled": True,
        "policy_provenance": report["policy"]["provenance"],
        "policy_problem": report["policy"]["problem"],
        "workspace_root": report["layout"]["workspace_root"],
        "active_workspaces": sum(item.get("state") == "active" for item in runs),
        "settled_workspaces": sum(item.get("state") == "settled" for item in runs),
        "unproven_runs": sum(not item["owned"] for item in runs),
        "root_pollution": len(report["root_findings"]),
        "root_findings": report["root_findings"],
    }


def migrate(root, *, apply=False):
    base = Path(root)
    selected = load_policy(base)
    tracked = _git_tracked(base)
    actions = []
    for name in ("_TEMP_", "_tmp_dbg", "thoughts", "scratch", "temp", "tmp", "debug-output", "debug_output"):
        entry = base / name
        if not entry.exists() or is_link(entry):
            actions.append({"path": name, "action": "preserve", "reason": "absent-or-linked"})
            continue
        if tracked is None:
            actions.append({"path": name, "action": "preserve", "reason": "git-unavailable"})
            continue
        if name in tracked or any(item.startswith(name + "/") for item in tracked):
            actions.append({"path": name, "action": "preserve", "reason": "git-tracked"})
            continue
        destination = class_dir(base, "quarantine", selected) / f"legacy-{name}-{_stamp()}"
        if not apply:
            actions.append({"path": name, "action": "quarantine", "dry_run": True, "destination": str(destination)})
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.replace(entry, destination)
            actions.append({"path": name, "action": "quarantined", "destination": str(destination)})
        except OSError as exc:
            actions.append({"path": name, "action": "preserve", "reason": str(exc)})
    return {"ok": True, "code": "HYGIENE_MIGRATION", "apply": apply, "actions": actions}


def instruction_section():
    return "\n".join((
        MARKER_BEGIN,
        "## Project hygiene (managed by SAIPEN)",
        "",
        "Keep the project root clean. Existing project-native source, test, input and output",
        "directories are authoritative; do not create duplicate aliases or empty placeholders.",
        "Put temporary smoke tests, probes, logs, reports, caches, build intermediates and",
        "isolated sandboxes in the registered workspace root (`_work/` by default), one",
        "`_work/<class>/run-<id>/` per run with its `RUN.json` owner marker. Permanent tests",
        "stay in the maintained test tree. Final deliverables go to the authoritative output",
        "root. Never use `.saipen`, parent directories or unrelated drives for unregistered scratch.",
        "Promote indispensable evidence before cleanup. Delete only settled, owned, unpinned",
        "disposable work at a safe boundary. Preserve active runs, failures, quarantine, unknown",
        "files, user inputs and sole copies. `saipen hygiene status|audit` is read-only; cleanup",
        "runs automatically for proven-owned disposable work. Do not report completion while",
        "new agent-created root pollution remains unresolved.",
        MARKER_END,
    ))


def write_instructions(root):
    base = Path(root)
    path = base / INSTRUCTION_FILE
    if is_link(path):
        return {"ok": False, "code": "HYGIENE_LINK_REFUSED", "file": str(path)}
    try:
        existing = path.read_bytes()
    except FileNotFoundError:
        existing = b""
    except OSError as exc:
        return {"ok": False, "code": "HYGIENE_FAILED", "detail": str(exc)}
    section = instruction_section().encode("utf-8")
    begin, end = MARKER_BEGIN.encode(), MARKER_END.encode()
    if existing.count(begin) > 1 or existing.count(end) > 1 or (begin in existing and end not in existing):
        return {"ok": False, "code": "HYGIENE_MARKERS_MALFORMED", "file": str(path)}
    if begin in existing:
        start = existing.index(begin)
        stop = existing.index(end, start) + len(end)
        updated = existing[:start] + section + existing[stop:]
        created = False
    else:
        prefix = existing + (b"\n" if existing and not existing.endswith(b"\n") else b"")
        updated = prefix + (b"\n" if prefix else b"") + section + b"\n"
        created = True
    if updated == existing:
        return {"ok": True, "code": "HYGIENE_INSTRUCTIONS_CURRENT", "changed": False}
    safe_atomic_write_bytes(path, updated, kind="project instructions", ownership_root=base)
    return {"ok": True, "code": "HYGIENE_INSTRUCTIONS_WRITTEN", "changed": True, "created": created}


def write_gitignore(root):
    from . import runtime_namespace

    base = Path(root)
    selected = load_policy(base)
    relative = workspace_root(base, selected).relative_to(base).as_posix()
    block = "\n".join((
        GIT_BEGIN,
        "# Disposable project workspace; promote durable evidence before cleanup.",
        f"/{relative}/",
        GIT_END,
        "",
    ))
    path = base / ".gitignore"
    if is_link(path):
        return {"ok": False, "code": "HYGIENE_LINK_REFUSED", "file": str(path)}
    try:
        existing = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        existing = ""
    except OSError as exc:
        return {"ok": False, "code": "HYGIENE_FAILED", "detail": str(exc)}
    if GIT_BEGIN in existing:
        return {"ok": True, "code": "HYGIENE_GITIGNORE_CURRENT", "changed": False}
    prefix = existing + ("\n" if existing and not existing.endswith("\n") else "")
    updated = prefix + ("\n" if prefix else "") + block
    safe_atomic_write_bytes(path, updated.encode("utf-8"), kind="gitignore", ownership_root=base)
    policy = runtime_namespace.ensure_gitignore_policy(base)
    return {"ok": True, "code": "HYGIENE_GITIGNORE_WRITTEN", "changed": True, "runtime_policy": policy}


def initialize(root):
    base = Path(root)
    instructions = write_instructions(base)
    ignore = write_gitignore(base)
    icon = install_folder_icon(base)
    return {
        "ok": instructions["ok"] and ignore["ok"] and icon["ok"],
        "code": (
            "HYGIENE_INITIALIZED"
            if instructions["ok"] and ignore["ok"] and icon["ok"]
            else "HYGIENE_FAILED"
        ),
        "instructions": instructions,
        "gitignore": ignore,
        "folder_icon": icon,
        "workspace_root": str(workspace_root(base)),
        "created_directories": [],
    }


#: The operator-selected highlighted tile (SHELL32.dll index 263 on this
#: machine's Windows build): the blue arrow tile shown in the "Change Icon"
#: dialog. Desktop.ini is the ONLY supported way to brand a folder; a project
#: can override it with its own IconResource and init preserves that.
FOLDER_ICON_REL = Path(".saipen") / "desktop.ini"
FOLDER_ICON_MARKER = "; SAIPEN managed folder icon"
FOLDER_ICON_TILE = 263


def folder_icon_text() -> str:
    """The managed desktop.ini body for the memory folder."""
    system_root = (os.environ.get("SystemRoot") or r"C:\Windows").rstrip("\\/")
    return (
        f"{FOLDER_ICON_MARKER}\n"
        "[.ShellClassInfo]\n"
        f"IconResource={system_root}\\System32\\SHELL32.dll,{FOLDER_ICON_TILE}\n"
    )


def _apply_folder_icon_attributes(memory: Path, desktop: Path) -> None:
    """Explorer honours a folder icon only on a system folder + system file."""
    import ctypes

    file_attribute_hidden = 0x2
    file_attribute_system = 0x4
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    if not kernel32.SetFileAttributesW(str(desktop), file_attribute_hidden | file_attribute_system):
        raise OSError("cannot mark desktop.ini hidden+system")
    if not kernel32.SetFileAttributesW(str(memory), file_attribute_system):
        raise OSError("cannot mark the memory folder system")


def install_folder_icon(root):
    """Brand ``.saipen`` with the operator-selected icon, idempotently.

    Windows-only and purely cosmetic: it never touches project source, never
    runs on a non-Windows host, and never overwrites a custom IconResource the
    project already declared (only its own marked file is rewritten when the
    managed tile changes)."""
    if os.name != "nt":
        return {"ok": True, "code": "FOLDER_ICON_SKIPPED_NON_WINDOWS", "changed": False}
    base = Path(root)
    memory = base / ".saipen"
    if not memory.is_dir():
        return {"ok": True, "code": "FOLDER_ICON_SKIPPED_NO_MEMORY", "changed": False}
    target = base / FOLDER_ICON_REL
    if is_link(target):
        return {"ok": False, "code": "HYGIENE_LINK_REFUSED", "file": str(target)}
    wanted = folder_icon_text().encode("utf-8")
    try:
        existing = target.read_bytes()
    except FileNotFoundError:
        existing = b""
    except OSError as exc:
        return {"ok": False, "code": "HYGIENE_FAILED", "detail": str(exc)}
    if existing and FOLDER_ICON_MARKER.encode("utf-8") not in existing:
        # A pre-existing custom icon belongs to the operator: adoption of an
        # existing project must never repaint a folder someone branded.
        return {
            "ok": True,
            "code": "FOLDER_ICON_PRESERVED",
            "changed": False,
            "file": str(target),
        }
    changed = existing != wanted
    if changed:
        try:
            safe_atomic_write_bytes(target, wanted, kind="folder icon", ownership_root=base)
        except OSError as exc:
            return {"ok": False, "code": "HYGIENE_FAILED", "detail": str(exc)}
    try:
        _apply_folder_icon_attributes(memory, target)
    except (OSError, AttributeError) as exc:
        return {"ok": False, "code": "FOLDER_ICON_ATTRIBUTES_FAILED", "detail": str(exc)}
    return {
        "ok": True,
        "code": "FOLDER_ICON_INSTALLED" if changed else "FOLDER_ICON_CURRENT",
        "changed": changed,
        "file": str(target),
        "tile": FOLDER_ICON_TILE,
    }
