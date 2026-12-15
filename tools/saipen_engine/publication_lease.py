"""T-2243: one machine-global interlock between verification and publication.

The measured incident (HUNT-040 F1, 2026-11-26): a full core-unit family ran at
tree `3cc5e0b4...`; the scheduled injector published a new installed generation
three minutes later and rewrote the guard artifacts and launcher configs the
family was reading. The record reported 1871 red / 1777 new red against a
baseline of 66; a fresh run of the SAME complete verification identity reported
66 red / 0 new red. The red set was infrastructure invalidation wearing the
name of product regression, and it could block or reopen Work.

Two owners answer it, and this module is the shared contract:

* :func:`verification_lease` -- the verifier writes a live lease for the exact
  lifetime of the execution, waits (bounded) while a publication is in flight,
  and captures the installed generation before and after. A move is reported as
  a typed result, never as PASS and never as reusable product evidence.
* :func:`publication_lease` -- the publisher writes its own lease before it
  touches the installed state. ``bootstrap/schedule-run.ps1`` reads the same
  directory (the JSON schema below is the contract, in both directions),
  defers while a verification lease is live, records the deferral as
  ``PUBLICATION_DEFERRED_VERIFICATION_IN_FLIGHT``, and retries on its next
  tick. After ``SAIPEN_PUBLICATION_DEFERRAL_LIMIT`` consecutive defers it
  publishes anyway, so continuous verification can never starve publication;
  the verifier's generation snapshot is then the safety net.

Leases are files, not OS locks, because BOTH sides must OBSERVE the other while
several projects verify at once. Each side writes a uniquely named file and
installs it with ``os.replace`` (PowerShell: ``WriteAllText`` to a unique name),
so there is no check-then-act race and no cross-process rename contention.
Liveness is the recorded pid AND its process creation time, so a reused pid
never wedges publication; a record whose process cannot be probed is trusted no
longer than ``HARD_MAX_AGE_S``. Stale or corrupt records are swept on read.

This module never decides a verdict by itself: ``judge`` in ``core_unit`` owns
the arithmetic, and a moved generation can only ever turn a run into
``INFRA_INVALIDATED`` -- the FAIL-to-PASS transformation is impossible in both
directions.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
import uuid
from pathlib import Path

LEASE_SCHEMA = 1
KIND_VERIFICATION = "verification"
KIND_PUBLICATION = "publication"
KIND_ADMISSION = "admission"

#: Typed outcomes. These strings are read by tests and by the publisher log.
VERIFICATION_IN_FLIGHT = "VERIFICATION_IN_FLIGHT"
PUBLICATION_IN_FLIGHT = "PUBLICATION_IN_FLIGHT"
PUBLICATION_DEFERRED = "PUBLICATION_DEFERRED_VERIFICATION_IN_FLIGHT"
PUBLICATION_FORCED = "PUBLICATION_FORCED_AFTER_DRAIN_EXHAUSTED"
PUBLICATION_PHASE_DRAINING = "draining"
PUBLICATION_PHASE_ACTIVATING = "activating"
GENERATION_MOVED = "INSTALLED_GENERATION_CHANGED_DURING_VERIFICATION"

#: A live process with a matching creation time is trusted for this long even
#: when it cannot be probed again; a record whose pid is (provably) gone is
#: stale immediately. This is a wedge guard, not a heartbeat.
HARD_MAX_AGE_S = 12 * 3600

#: How long a verifier waits for an in-flight publication before it proceeds.
#: The generation snapshot at the end still catches a move, so this is economy,
#: never correctness. Environment override for tests and large machines.
PUBLICATION_WAIT_ENV = "SAIPEN_PUBLICATION_WAIT_S"
DEFAULT_PUBLICATION_WAIT_S = 180.0
LEASE_DIR_ENV = "SAIPEN_LEASE_DIR"
PUBLISHED_ROOT_ENV = "SAIPEN_PUBLISHED_ROOT"
POLL_S = 0.25

#: Admission is a WRITE-THEN-CHECK critical section, serialized by an exclusive
#: lock FILE so the publisher and the verifier can never both decide from a
#: stale observation (T-2243 review BLOCKER 2). The lock is held for
#: milliseconds and carries its own writer identity for crash breaking.
ADMISSION_LOCK_NAME = "admission.lock"
ADMISSION_TIMEOUT_ENV = "SAIPEN_ADMISSION_LOCK_TIMEOUT_S"
DEFAULT_ADMISSION_TIMEOUT_S = 10.0
ADMISSION_STALE_S = 15.0
#: Durable witness that a publication ATTEMPT began, written before any
#: installed byte changes and never removed on rollback. Endpoint snapshots
#: alone cannot see A -> B -> A (failed publish + rollback); this can.
ATTEMPT_REL = "publication-attempt.json"
MAX_PID = 2**31 - 1
_MAX_LEASE_BYTES = 16 * 1024
_MAX_PINNED_TAGS_PER_PID = 8
PINNED_RUNTIME_ROOT_ENV = "SAIPEN_PINNED_RUNTIME_ROOT"
PINNED_GENERATION_ENV = "SAIPEN_PINNED_GENERATION"
PINNED_LAUNCHER_DIR_ENV = "SAIPEN_PINNED_LAUNCHER_DIR"

CODE_LEASE_NAMESPACE_READY = "LEASE_NAMESPACE_READY"
CODE_LEASE_NAMESPACE_UNAVAILABLE = "LEASE_NAMESPACE_UNAVAILABLE"
CODE_LEASE_NAMESPACE_UNSAFE = "LEASE_NAMESPACE_UNSAFE"
CODE_LEASE_NAMESPACE_INVALID_REGISTRATION = "LEASE_NAMESPACE_INVALID_REGISTRATION"
CODE_LEASE_NAMESPACE_OVERRIDE_MISMATCH = "LEASE_NAMESPACE_OVERRIDE_MISMATCH"


class LeaseNamespaceError(OSError):
    """Fail-closed error when the required coordination lease namespace is unusable."""

    def __init__(
        self,
        message: str,
        *,
        code: str = CODE_LEASE_NAMESPACE_UNAVAILABLE,
        reason: str = "unavailable",
        intended_path: str | None = None,
        info: dict | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.reason = reason
        self.intended_path = intended_path
        self.info = dict(info) if isinstance(info, dict) else {}


def _is_immutable_generation_root(path: Path | str | None, env: dict | None = None) -> bool:
    """True ONLY when `path` is a content-addressed 16-hex immutable generation
    directory under the registered machine runtime (`<mr_root>/runtime/<16hex>`).

    Mutable roots such as `%LOCALAPPDATA%/saipen/scheduled-source` or dev
    working trees MUST return False so verifiers retain conservative invalidation.
    """
    if not path:
        return False
    try:
        p = Path(path)
        if not p.is_dir() or _is_reparse_or_symlink(p):
            return False
        tag = p.name.lower()
        if len(tag) != 16 or not all(c in "0123456789abcdef" for c in tag):
            return False
        from . import machine_runtime

        mr_root = machine_runtime.default_root(env)
        if mr_root is None:
            return False
        expected_parent = mr_root / machine_runtime.RUNTIME_DIR
        return machine_runtime._same_dir(p.parent, expected_parent)
    except Exception:
        return False


def _current_account() -> str:
    """Best-effort current account label for lease observability (never authority)."""
    domain = os.environ.get("USERDOMAIN") or ""
    user = os.environ.get("USERNAME") or os.environ.get("USER") or ""
    if domain and user:
        return f"{domain}\\{user}"
    return user or "unknown"


def _is_reparse_or_symlink(path: Path) -> bool:
    """True when `path` is a symlink or Windows reparse point/junction."""
    try:
        if path.is_symlink():
            return True
        if os.name == "nt":
            st = os.lstat(path)
            return bool(getattr(st, "st_file_attributes", 0) & 0x400)
    except OSError:
        return False
    return False


def _machine_registration_state(
    env: dict | None = None,
) -> tuple[str, Path | None, Path | None]:
    """Classify the host machine-runtime registration state without silent fallback.

    Returns ``(state, mr_root, shared_candidate)`` where ``state`` is:
      - ``"valid"``: registered machine runtime exists and passes validation;
      - ``"invalid"``: machine runtime root or ``registration.json`` is present
        but corrupt, unreadable, or a reparse point (MUST fail closed, never
        downgrade to per-user leases);
      - ``"absent"``: standalone per-user host with no machine registration.
    """
    if os.name != "nt":
        return "absent", None, None
    try:
        from . import machine_runtime

        mr_root = machine_runtime.default_root(env)
        if mr_root is None:
            return "absent", None, None
        mr_norm = Path(os.path.abspath(str(mr_root)))
        shared_candidate = mr_norm.parent / (mr_norm.name + "-leases")
        if _is_reparse_or_symlink(mr_root):
            return "invalid", mr_root, shared_candidate
        try:
            mr_st = os.lstat(mr_root)
            import stat as _stat
            if not _stat.S_ISDIR(mr_st.st_mode):
                return "invalid", mr_root, shared_candidate
        except FileNotFoundError:
            pass
        except OSError:
            return "invalid", mr_root, shared_candidate
        reg_path = mr_root / machine_runtime.REGISTRATION
        try:
            os.lstat(reg_path)
            reg_present = True
        except FileNotFoundError:
            reg_present = False
        except OSError:
            return "invalid", mr_root, shared_candidate
        if not reg_present:
            return "absent", mr_root, None
        if _is_reparse_or_symlink(reg_path):
            return "invalid", mr_root, shared_candidate
        if machine_runtime.read_registration(mr_root) is None:
            return "invalid", mr_root, shared_candidate
        return "valid", mr_root, shared_candidate
    except Exception:
        return "invalid", None, None


def _probe_directory_usable(path: Path, *, ensure: bool = False) -> dict:
    """Verify actual directory existence, non-reparse safety, read, and write access."""
    import stat as _stat

    if _is_reparse_or_symlink(path):
        return {
            "exists": True,
            "usable": False,
            "readable": False,
            "writable": False,
            "code": CODE_LEASE_NAMESPACE_UNSAFE,
            "reason": "reparse_point",
            "error": f"refusing symlink/reparse point lease directory: {path}",
        }
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        if not ensure:
            return {
                "exists": False,
                "usable": False,
                "readable": False,
                "writable": False,
                "code": CODE_LEASE_NAMESPACE_UNAVAILABLE,
                "reason": "missing_directory",
                "error": f"lease directory does not exist: {path}",
            }
        try:
            path.mkdir(parents=True, exist_ok=True)
        except PermissionError as exc:
            return {
                "exists": False,
                "usable": False,
                "readable": False,
                "writable": False,
                "code": CODE_LEASE_NAMESPACE_UNAVAILABLE,
                "reason": "access_denied",
                "error": f"permission denied creating lease directory {path}: {exc}",
            }
        except OSError as exc:
            return {
                "exists": False,
                "usable": False,
                "readable": False,
                "writable": False,
                "code": CODE_LEASE_NAMESPACE_UNAVAILABLE,
                "reason": "create_failed",
                "error": f"could not create lease directory {path}: {exc}",
            }
        if _is_reparse_or_symlink(path):
            return {
                "exists": True,
                "usable": False,
                "readable": False,
                "writable": False,
                "code": CODE_LEASE_NAMESPACE_UNSAFE,
                "reason": "reparse_point",
                "error": f"refusing symlink/reparse point lease directory: {path}",
            }
        try:
            st = os.lstat(path)
        except OSError as exc:
            return {
                "exists": False,
                "usable": False,
                "readable": False,
                "writable": False,
                "code": CODE_LEASE_NAMESPACE_UNAVAILABLE,
                "reason": "access_denied",
                "error": f"cannot inspect lease directory {path}: {exc}",
            }
    except PermissionError as exc:
        return {
            "exists": False,
            "usable": False,
            "readable": False,
            "writable": False,
            "code": CODE_LEASE_NAMESPACE_UNAVAILABLE,
            "reason": "access_denied",
            "error": f"permission denied inspecting lease directory {path}: {exc}",
        }
    except OSError as exc:
        return {
            "exists": False,
            "usable": False,
            "readable": False,
            "writable": False,
            "code": CODE_LEASE_NAMESPACE_UNAVAILABLE,
            "reason": "stat_failed",
            "error": f"cannot inspect lease directory {path}: {exc}",
        }

    if not _stat.S_ISDIR(st.st_mode):
        return {
            "exists": True,
            "usable": False,
            "readable": False,
            "writable": False,
            "code": CODE_LEASE_NAMESPACE_UNSAFE,
            "reason": "not_a_directory",
            "error": f"lease path is not a directory: {path}",
        }

    try:
        os.listdir(path)
    except PermissionError as exc:
        return {
            "exists": True,
            "usable": False,
            "readable": False,
            "writable": False,
            "code": CODE_LEASE_NAMESPACE_UNAVAILABLE,
            "reason": "access_denied",
            "error": f"permission denied reading lease directory {path}: {exc}",
        }
    except OSError as exc:
        return {
            "exists": True,
            "usable": False,
            "readable": False,
            "writable": False,
            "code": CODE_LEASE_NAMESPACE_UNAVAILABLE,
            "reason": "unreadable",
            "error": f"cannot read lease directory {path}: {exc}",
        }

    probe_file = path / f".saipen-probe-{os.getpid()}-{uuid.uuid4().hex}.tmp"
    try:
        fd = os.open(probe_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        try:
            os.close(fd)
        finally:
            with contextlib.suppress(OSError):
                probe_file.unlink()
    except PermissionError as exc:
        return {
            "exists": True,
            "usable": False,
            "readable": True,
            "writable": False,
            "code": CODE_LEASE_NAMESPACE_UNAVAILABLE,
            "reason": "not_writable",
            "error": f"lease directory is not writable ({path}): {exc}",
        }
    except OSError as exc:
        return {
            "exists": True,
            "usable": False,
            "readable": True,
            "writable": False,
            "code": CODE_LEASE_NAMESPACE_UNAVAILABLE,
            "reason": "not_writable",
            "error": f"lease directory write probe failed ({path}): {exc}",
        }

    return {
        "exists": True,
        "usable": True,
        "readable": True,
        "writable": True,
        "code": CODE_LEASE_NAMESPACE_READY,
        "reason": None,
        "error": None,
    }


def shared_lease_root(env: dict | None = None) -> Path | None:
    """Machine-global cross-account lease root sibling to the machine runtime.

    On Windows, when a registered machine runtime exists (default
    `%ProgramData%/SAI/SAIPEN/registration.json`, or `SAIPEN_MACHINE_ROOT`
    when explicitly configured with a registration), leases live in the
    sibling directory `<mr_root>-leases` (`C:\\ProgramData\\SAI\\SAIPEN-leases`).

    Keeping leases as a sibling — NEVER inside `<mr_root>` — preserves the
    strict least-privilege read-only ACL boundary on `C:\\ProgramData\\SAI\\SAIPEN`
    while inheriting `ProgramData` sticky-bit coordination permissions so every
    account (`vacster`, `SAIAG_*`, scheduled publisher, ZAICODE verifiers)
    observes the same leases and publication attempts without being able to
    modify or delete another user's live lease or machine runtime bytes.
    """
    reg_state, _mr_root, candidate = _machine_registration_state(env)
    if reg_state != "valid" or candidate is None:
        return None
    if _is_reparse_or_symlink(candidate):
        return None
    return candidate


def _production_admissible(info: dict) -> bool:
    """SAIHANDOFF X §2: production authority (lease_root, GC, publisher) may act
    in this namespace ONLY when it is usable, coordination-compatible, and --
    whenever a machine runtime is registered -- proven to be the canonical
    shared domain. A usable-but-mismatched explicit override and an invalid
    registration are diagnostic facts, never production authority: no path may
    silently downgrade registered machine operation to account-local leases.
    Standalone operation (no registration) is admissible when usable.
    """
    if not info.get("usable") or not info.get("path"):
        return False
    if info.get("registration_state") == "invalid":
        return False
    if info.get("namespace_mismatch"):
        return False
    if not info.get("coordination_compatible"):
        return False
    if info.get("registration_state") == "valid":
        return bool(info.get("cross_account"))
    return True


def resolve_lease_namespace(env: dict | None = None, *, ensure: bool = False) -> dict:
    """Resolve the canonical lease namespace fail-closed and report true usability.

    Distinguishes:
      - ``intended_path``: where coordination SHOULD live given host state;
      - ``path``: the ACTUAL usable resolved path (``None`` when unavailable);
      - ``usable`` / ``readable`` / ``writable``: live filesystem capability;
      - ``cross_account``: True ONLY when the namespace is usable AND proven
        to be the shared machine coordination domain (never True for broken
        directories or arbitrary unverified overrides);
      - ``coordination_compatible`` / ``namespace_mismatch``: detects override
        drift against a registered shared machine runtime;
      - ``production_admissible``: the single authority bit production paths
        (``lease_root`` enforcement, generation GC, PowerShell publisher)
        consult. False for a mismatched override or invalid registration
        even when the directory itself is usable (SAIHANDOFF X §2).

    When a registered shared machine runtime exists (or its registration is
    present but invalid), NEVER silently falls back to account-local leases.
    """
    from . import machine_runtime

    source = os.environ if env is None else env
    reg_state, mr_root, machine_shared = _machine_registration_state(source)
    override = str(source.get(LEASE_DIR_ENV) or "").strip()

    if override:
        candidate = Path(override)
        probe = _probe_directory_usable(candidate, ensure=ensure)
        usable = bool(probe["usable"])
        if reg_state == "valid" and machine_shared is not None:
            matches_machine = bool(machine_runtime._same_dir(candidate, machine_shared))
            override_verified = matches_machine
            namespace_mismatch = not matches_machine
        elif reg_state == "invalid":
            override_verified = False
            namespace_mismatch = True
        else:
            override_verified = False
            namespace_mismatch = False
        cross_account = bool(usable and override_verified)
        coordination_compatible = bool(usable and not namespace_mismatch)
        reason = probe["reason"]
        code = probe["code"]
        error = probe["error"]
        if reg_state == "invalid":
            reason = "invalid_machine_registration"
            code = CODE_LEASE_NAMESPACE_INVALID_REGISTRATION
            error = (
                f"machine runtime registration at {mr_root} is invalid; "
                "refusing explicit override and silent fallback"
            )
        elif usable and namespace_mismatch:
            reason = "publisher_verifier_namespace_mismatch"
            code = CODE_LEASE_NAMESPACE_OVERRIDE_MISMATCH
        info = {
            "intended_path": str(candidate),
            "path": str(candidate) if usable else None,
            "scope": "explicit_override",
            "effective_scope": "explicit_override" if usable else None,
            "usable": usable,
            "exists": bool(probe["exists"]),
            "readable": bool(probe["readable"]),
            "writable": bool(probe["writable"]),
            "cross_account": cross_account,
            "override_verified": override_verified,
            "coordination_compatible": coordination_compatible,
            "namespace_mismatch": namespace_mismatch,
            "machine_shared_path": str(machine_shared) if machine_shared is not None else None,
            "registration_state": reg_state,
            "code": code,
            "reason": reason,
            "error": error,
        }
        info["production_admissible"] = _production_admissible(info)
        return info

    if reg_state == "invalid":
        info = {
            "intended_path": str(machine_shared) if machine_shared is not None else None,
            "path": None,
            "scope": "machine_shared",
            "effective_scope": None,
            "usable": False,
            "exists": False,
            "readable": False,
            "writable": False,
            "cross_account": False,
            "override_verified": False,
            "coordination_compatible": False,
            "namespace_mismatch": False,
            "machine_shared_path": str(machine_shared) if machine_shared is not None else None,
            "registration_state": "invalid",
            "code": CODE_LEASE_NAMESPACE_INVALID_REGISTRATION,
            "reason": "invalid_machine_registration",
            "error": (
                f"machine runtime registration at {mr_root} is invalid; "
                "refusing silent fallback to account-local leases"
            ),
        }
        info["production_admissible"] = _production_admissible(info)
        return info

    if reg_state == "valid" and machine_shared is not None:
        probe = _probe_directory_usable(machine_shared, ensure=ensure)
        usable = bool(probe["usable"])
        reason = probe["reason"]
        if reason == "missing_directory":
            reason = "missing_shared_directory"
        elif reason == "create_failed":
            reason = "shared_directory_create_denied"
        info = {
            "intended_path": str(machine_shared),
            "path": str(machine_shared) if usable else None,
            "scope": "machine_shared",
            "effective_scope": "machine_shared" if usable else None,
            "usable": usable,
            "exists": bool(probe["exists"]),
            "readable": bool(probe["readable"]),
            "writable": bool(probe["writable"]),
            "cross_account": usable,
            "override_verified": False,
            "coordination_compatible": usable,
            "namespace_mismatch": False,
            "machine_shared_path": str(machine_shared),
            "registration_state": "valid",
            "code": probe["code"],
            "reason": reason,
            "error": probe["error"],
        }
        info["production_admissible"] = _production_admissible(info)
        return info

    # Standalone per-user mode (no registered machine runtime).
    if os.name == "nt":
        base = source.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    else:
        base = source.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    local_dir = Path(base) / "saipen" / "leases"
    probe = _probe_directory_usable(local_dir, ensure=ensure)
    usable = bool(probe["usable"])
    info = {
        "intended_path": str(local_dir),
        "path": str(local_dir) if usable else None,
        "scope": "account_local",
        "effective_scope": "account_local" if usable else None,
        "usable": usable,
        "exists": bool(probe["exists"]),
        "readable": bool(probe["readable"]),
        "writable": bool(probe["writable"]),
        "cross_account": False,
        "override_verified": False,
        "coordination_compatible": usable,
        "namespace_mismatch": False,
        "machine_shared_path": None,
        "registration_state": "absent",
        "code": probe["code"],
        "reason": probe["reason"],
        "error": probe["error"],
    }
    info["production_admissible"] = _production_admissible(info)
    return info


def lease_namespace_info(env: dict | None = None) -> dict:
    """Read-only diagnostic describing the effective lease namespace and usability."""
    return resolve_lease_namespace(env, ensure=False)


def check_namespace_agreement(
    publisher_env: dict | None = None,
    verifier_env: dict | None = None,
) -> dict:
    """Verify whether publisher and verifier resolve the exact same usable lease domain."""
    from . import machine_runtime

    pub = resolve_lease_namespace(publisher_env, ensure=False)
    ver = resolve_lease_namespace(verifier_env, ensure=False)
    pub_path = pub.get("path")
    ver_path = ver.get("path")
    same = bool(
        pub.get("usable")
        and ver.get("usable")
        and pub_path
        and ver_path
        and machine_runtime._same_dir(pub_path, ver_path)
    )
    reason = None
    if not pub.get("usable"):
        reason = f"publisher_namespace_unavailable:{pub.get('reason')}"
    elif not ver.get("usable"):
        reason = f"verifier_namespace_unavailable:{ver.get('reason')}"
    elif not same:
        reason = "publisher_verifier_namespace_mismatch"
    return {
        "compatible": same,
        "reason": reason,
        "publisher": pub,
        "verifier": ver,
    }


def lease_root(env: dict | None = None) -> Path:
    """The authoritative machine-global (or standalone local) lease directory.

    Resolution order (shared identically by Python and `bootstrap/schedule-run.ps1`):
      1. Sibling machine-shared directory (`%ProgramData%/SAI/SAIPEN-leases`)
         whenever a registered machine runtime exists on Windows. An explicit
         `SAIPEN_LEASE_DIR` override is production-admissible there ONLY when
         it names that same canonical directory (SAIHANDOFF X §2).
      2. Standalone per-user directory (`%LOCALAPPDATA%/saipen/leases` on
         Windows, `$XDG_STATE_HOME/saipen/leases` on POSIX) ONLY when no
         machine runtime registration exists; an explicit override is
         admissible in standalone operation.

    Fails closed with `LeaseNamespaceError` when the namespace is unusable,
    incompatible, or registration is invalid -- NEVER silently falling back
    to account-local leases, and never honoring a production override that
    would split publisher/verifier/GC coordination domains.
    """
    info = resolve_lease_namespace(env, ensure=True)
    if not info.get("production_admissible") or not info.get("path"):
        raise LeaseNamespaceError(
            str(info.get("error") or f"lease namespace unavailable ({info.get('reason')})"),
            code=str(info.get("code") or CODE_LEASE_NAMESPACE_UNAVAILABLE),
            reason=str(info.get("reason") or "unavailable"),
            intended_path=info.get("intended_path"),
            info=info,
        )
    return Path(str(info["path"]))


def published_root() -> Path | None:
    """The installed generation every launcher and hook names, if this OS has one.

    Explicit `SAIPEN_PUBLISHED_ROOT` always wins. On Windows, a validly
    registered immutable machine runtime (`%ProgramData%/SAI/SAIPEN/runtime/<gen>`)
    is preferred over mutable `%LOCALAPPDATA%/saipen/scheduled-source` so both
    operator and managed accounts pin content-addressed immutable generations
    instead of falling back to conservative unpinned mode on a mutable folder.
    Standalone hosts with no registered machine runtime fall back to
    `%LOCALAPPDATA%/saipen/scheduled-source`.
    """
    override = os.environ.get(PUBLISHED_ROOT_ENV)
    if override:
        return Path(override)
    if os.name == "nt":
        try:
            from . import machine_runtime

            mr_root = machine_runtime.default_root()
            reg = machine_runtime.read_registration(mr_root)
            if mr_root is not None and reg is not None:
                home = machine_runtime.runtime_home(mr_root, reg)
                if home.is_dir():
                    return home
        except Exception:
            pass
        base = os.environ.get("LOCALAPPDATA")
        if base:
            candidate = Path(base) / "saipen" / "scheduled-source"
            if candidate.is_dir():
                return candidate
    return None


def process_created(pid: int) -> float | None:
    """The creation time of `pid` in epoch seconds, or None when unknowable."""
    from .inflight import _process_created

    return _process_created(pid)


def _alive(pid: object) -> bool:
    from .core_unit import pid_alive

    return (
        isinstance(pid, int)
        and not isinstance(pid, bool)
        and 0 < pid <= MAX_PID
        and pid_alive(pid)
    )


def _created(pid: object) -> float | None:
    if not isinstance(pid, int) or isinstance(pid, bool) or not (0 < pid <= MAX_PID):
        return None
    try:
        return process_created(int(pid))
    except (OSError, OverflowError, ValueError):
        return None


def _read(path: Path) -> dict | None:
    try:
        if _is_reparse_or_symlink(path):
            return None
        st = path.stat()
        if st.st_size > _MAX_LEASE_BYTES:
            return None
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _live(record: dict, now: float | None = None) -> bool:
    """A lease is live only while its writer is the same process that wrote it."""
    if record.get("schema") != LEASE_SCHEMA or record.get("kind") not in (
        KIND_VERIFICATION,
        KIND_PUBLICATION,
        KIND_ADMISSION,
    ):
        return False
    now = time.time() if now is None else now
    started = record.get("started")
    if not isinstance(started, (int, float)) or isinstance(started, bool):
        return False
    if now - started > HARD_MAX_AGE_S or started - now > 300:
        return False
    pid = record.get("pid")
    if not _alive(pid):
        return False
    created = record.get("pid_created")
    observed: float | None = None
    if isinstance(created, (int, float)) and not isinstance(created, bool):
        observed = _created(pid)
        if observed is not None and abs(observed - created) > 2:
            return False
    if observed is None:
        # Cross-account probe could not read process creation time (e.g.
        # ACCESS_DENIED on another account or SYSTEM process after PID reuse).
        # Honor an explicit `expires` bound when present so a dead/reused PID
        # cannot wedge coordination for the full 12-hour HARD_MAX_AGE_S.
        expires = record.get("expires")
        if isinstance(expires, (int, float)) and not isinstance(expires, bool):
            if now > expires:
                return False
    return True


def _replace_with_retry(src: Path, dst: Path) -> None:
    """Atomically install a lease/attempt file, waiting out transient Windows holds."""
    from .paths import _REPLACE_ATTEMPTS, _replace_pause, _transient_replace_error

    for attempt in range(1, _REPLACE_ATTEMPTS + 1):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            if attempt == _REPLACE_ATTEMPTS or not _transient_replace_error(exc):
                with contextlib.suppress(OSError):
                    src.unlink()
                raise
        time.sleep(_replace_pause(attempt))


def _unlink_with_retry(path: Path) -> None:
    """Remove an owned lease/lock file, waiting out transient Windows reader holds."""
    from .paths import _REPLACE_ATTEMPTS, _replace_pause, _transient_replace_error

    for attempt in range(1, _REPLACE_ATTEMPTS + 1):
        try:
            path.unlink()
            return
        except FileNotFoundError:
            return
        except OSError as exc:
            if attempt == _REPLACE_ATTEMPTS or not _transient_replace_error(exc):
                return
        time.sleep(_replace_pause(attempt))


def _write_attempt(head: str | None, run_id: str | None) -> dict:
    """Durable publication-attempt witness (never removed by a rollback)."""
    record = {
        "schema": LEASE_SCHEMA,
        "run": run_id or uuid.uuid4().hex,
        "head": head,
        "started": time.time(),
        "started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "pid": os.getpid(),
    }
    path = lease_root() / ATTEMPT_REL
    staging = path.with_name(path.name + f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    staging.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    _replace_with_retry(staging, path)
    return record


def publication_attempt() -> dict | None:
    """The last publication attempt witnessed on this machine, or None.

    Checks both `lease_root()/publication-attempt.json` (Python owner) and
    `lease_root().parent/publication-attempt.json` (scheduled publisher
    `$LOCALAPPDATA/saipen/publication-attempt.json`), picking the newest valid
    witness so A->B->A rollback detection agrees across both writers.
    """
    root = lease_root()
    candidates = [root / ATTEMPT_REL, root.parent / ATTEMPT_REL]
    best: dict | None = None
    best_started = -1.0
    for path in candidates:
        record = _read(path)
        if not isinstance(record, dict):
            continue
        started = record.get("started")
        score = float(started) if isinstance(started, (int, float)) and not isinstance(started, bool) else 0.0
        if best is None or score >= best_started:
            best = record
            best_started = score
    return best


@contextlib.contextmanager
def admission_lock(timeout_s: float | None = None):
    """Exclusive machine-global admission section; yields True when acquired.

    The lock is a create-exclusive file, the one primitive Python and the
    PowerShell publisher implement identically. A record whose writer is dead
    (or that is older than ADMISSION_STALE_S) is broken by the next waiter, so
    a crash cannot wedge admission. Not acquiring the lock is REPORTED, never
    silently assumed: the caller decides which direction fails closed.
    """
    if timeout_s is None:
        raw = os.environ.get(ADMISSION_TIMEOUT_ENV)
        try:
            timeout_s = float(raw) if raw is not None else DEFAULT_ADMISSION_TIMEOUT_S
        except ValueError:
            timeout_s = DEFAULT_ADMISSION_TIMEOUT_S
    root = lease_root()
    path = root / ADMISSION_LOCK_NAME
    deadline = time.monotonic() + max(0.0, timeout_s)
    acquired = False
    while True:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            payload = {
                "schema": LEASE_SCHEMA,
                "kind": KIND_ADMISSION,
                "pid": os.getpid(),
                "pid_created": process_created(os.getpid()),
                "started": time.time(),
            }
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(json.dumps(payload, sort_keys=True) + "\n")
            acquired = True
            break
        except FileExistsError:
            stale = False
            try:
                record = _read(path)
                if record is None:
                    stale = time.time() - path.stat().st_mtime > 2
                else:
                    # A live holder is never aged out; only a dead or
                    # pid-reused writer can be broken. The HARD_MAX_AGE cap in
                    # `_live` is the wedge guard.
                    stale = not _live(record)
            except (OSError, TypeError, ValueError):
                stale = True
            if stale:
                try:
                    path.unlink()
                    continue
                except FileNotFoundError:
                    continue
                except PermissionError:
                    # Cross-account sticky-bit ACL: a terminated non-admin
                    # account left a dead admission.lock that this non-admin
                    # account cannot delete. Do not spin until timeout; break
                    # out so callers can use Dekker write-then-recheck while
                    # the publisher/admin sweeps the dead lock on next tick.
                    break
                except OSError:
                    break
            if time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        except OSError:
            break
    try:
        yield acquired
    finally:
        if acquired:
            record = _read(path)
            if record is not None and record.get("pid") == os.getpid():
                _unlink_with_retry(path)


def _sweep(path: Path, record: dict | None) -> None:
    """Remove a record this module just proved dead; never a live one."""
    if record is not None and _live(record):
        return
    with contextlib.suppress(OSError):
        path.unlink()


def _records(
    kind: str | None = None,
    now: float | None = None,
    *,
    env: dict | None = None,
) -> list[dict]:
    """Every live lease, stale ones swept. Read-only for live writers."""
    root = lease_root(env)
    live: list[dict] = []
    try:
        paths = sorted(root.glob("*.json"))
    except OSError:
        return []
    for path in paths:
        if path.name == ATTEMPT_REL:
            # Durable publication-attempt witness is NEVER a lease and must
            # NEVER be swept by lease enumeration.
            continue
        if _is_reparse_or_symlink(path):
            continue
        record = _read(path)
        if record is None:
            # Python writers install a complete file with os.replace, so a
            # byte-corrupt verification lease is foreign garbage and is swept
            # at once. The publisher (PowerShell) writes its own unique name
            # directly, so a partial publication lease is only swept once any
            # write could still be in flight.
            try:
                if path.name.startswith(KIND_VERIFICATION + "-") or (
                    time.time() - path.stat().st_mtime > 60
                ):
                    with contextlib.suppress(OSError):
                        path.unlink()
            except OSError:
                pass
            continue
        if not _live(record, now):
            _sweep(path, record)
            continue
        if kind is None or record.get("kind") == kind:
            entry = dict(record)
            entry["path"] = str(path)
            live.append(entry)
    live.sort(key=lambda row: (row.get("started") or 0, str(row.get("path"))))
    return live


def active_verifications(now: float | None = None, *, env: dict | None = None) -> list[dict]:
    return _records(KIND_VERIFICATION, now, env=env)


def active_publications(now: float | None = None, *, env: dict | None = None) -> list[dict]:
    return _records(KIND_PUBLICATION, now, env=env)


def pinned_generations(now: float | None = None, *, env: dict | None = None) -> set[str]:
    """Every runtime generation currently pinned by a live verification lease."""
    pinned: set[str] = set()
    per_pid: dict[int, set[str]] = {}
    for lease in active_verifications(now, env=env):
        pid = int(lease.get("pid") or 0)
        bucket = per_pid.setdefault(pid, set())
        for key in ("pinned_generation", "generation"):
            val = lease.get(key)
            if isinstance(val, str) and val.strip():
                if len(bucket) < _MAX_PINNED_TAGS_PER_PID:
                    bucket.add(val.strip())
                    pinned.add(val.strip())
    return pinned


def pinned_generation_tags(now: float | None = None, *, env: dict | None = None) -> set[str]:
    """16-hex directory tags (`runtime/<tag>`) referenced by live verification leases."""
    tags: set[str] = set()
    per_pid: dict[int, set[str]] = {}
    for lease in active_verifications(now, env=env):
        pid = int(lease.get("pid") or 0)
        bucket = per_pid.setdefault(pid, set())
        for key in ("pinned_generation", "generation"):
            val = lease.get(key)
            if isinstance(val, str) and val.strip():
                tag = val.strip().split(":", 1)[-1][:16].lower()
                if len(tag) == 16 and all(c in "0123456789abcdef" for c in tag):
                    if len(bucket) < _MAX_PINNED_TAGS_PER_PID:
                        bucket.add(tag)
                        tags.add(tag)
        raw_root = lease.get("pinned_root")
        if isinstance(raw_root, str) and raw_root.strip():
            name = Path(raw_root.strip()).name.lower()
            if len(name) == 16 and all(c in "0123456789abcdef" for c in name):
                if len(bucket) < _MAX_PINNED_TAGS_PER_PID:
                    bucket.add(name)
                    tags.add(name)
    return tags


def _write_lease(kind: str, payload: dict) -> Path:
    root = lease_root()
    if _is_reparse_or_symlink(root):
        raise OSError(f"refusing to write lease into symlink/reparse directory: {root}")
    record = {
        "schema": LEASE_SCHEMA,
        "kind": kind,
        "pid": os.getpid(),
        "pid_created": process_created(os.getpid()),
        "account": _current_account(),
        "started": time.time(),
        "started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        **payload,
    }
    name = f"{kind}-{os.getpid()}-{uuid.uuid4().hex}.json"
    path = root / name
    staging = root / (name + ".tmp")
    staging.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    _replace_with_retry(staging, path)
    return path


def _release(path: Path) -> None:
    record = _read(path)
    if record is not None and record.get("pid") != os.getpid():
        return
    _unlink_with_retry(path)


def host_surface_files() -> list[dict]:
    """The installed bytes a verifier reads, hashed the same way capture does.

    ``verification_cache.capture`` already names this set; importing it here
    keeps ONE list. A missing or unreadable entry is recorded, never skipped:
    an unreadable config that later appears IS a move.
    """
    from .verification_cache import file_identity, host_surface_paths

    files: list[dict] = []
    for path in host_surface_paths():
        try:
            files.append(file_identity(path))
        except (OSError, ValueError) as exc:
            files.append({"path": str(path), "exists": None, "error": str(exc)})
    return files


def installed_snapshot() -> dict:
    """What generation the installed runtime is, right now.

    The generation identity covers the whole manifest-declared shipped surface
    (the engine and protocol the hooks execute); ``host_files`` covers the
    installed hook artifacts and host configs a family reads directly. Both
    are cheap enough to take at lease start and at completion (~0.2 s on this
    machine), and neither is inferred from a stamp that a swap could leave
    behind.
    """
    from .runtime_surface import runtime_generation_identity

    root = published_root()
    generation = None
    if root is not None:
        generation = runtime_generation_identity(root)
    attempt = publication_attempt()
    return {
        "schema": 1,
        "published_root": str(root) if root is not None else None,
        "generation": generation,
        "publication_attempt": attempt,
        "host_files": host_surface_files(),
    }


def generation_delta(before: object, after: object) -> dict | None:
    """The typed invalidation when the installed generation moved, else None.

    A move is ANY of: the published generation identity differs (including
    present -> absent), the published root differs, or one host surface file's
    bytes/existence differ. Two unknown generations are not a match either:
    an unprovable surface can never prove that nothing moved.
    """
    if not isinstance(before, dict) or not isinstance(after, dict):
        return None
    reasons: list[str] = []
    if before.get("published_root") != after.get("published_root"):
        reasons.append("published_root")
    gen_before, gen_after = before.get("generation"), after.get("generation")
    has_root = before.get("published_root") is not None or after.get("published_root") is not None
    if gen_before != gen_after:
        reasons.append("generation")
    elif has_root and gen_before is None:
        # Two UNKNOWN generations cannot prove that nothing moved.
        reasons.append("generation_unknown")
    if before.get("publication_attempt") != after.get("publication_attempt"):
        # A->B->A: a failed publish + rollback leaves the endpoints equal but
        # this durable attempt witness non-equal.
        reasons.append("publication_attempt")
    previous = {
        row.get("path"): row for row in before.get("host_files") or () if isinstance(row, dict)
    }
    changed: list[str] = []
    for row in after.get("host_files") or ():
        if not isinstance(row, dict):
            continue
        path = row.get("path")
        old = previous.get(path)
        if old is None or old.get("sha256") != row.get("sha256") or old.get("exists") != row.get(
            "exists"
        ):
            changed.append(str(path))
    if changed:
        reasons.append("host_files")
    if not reasons:
        return None
    return {
        "invalidated": True,
        "code": GENERATION_MOVED,
        "reasons": reasons,
        "generation_before": gen_before,
        "generation_after": gen_after,
        "changed_host_files": changed,
    }


class VerificationLease:
    """One live verifier; the publisher reads exactly this record."""

    def __init__(self, path, record, snapshot, wait_s, timed_out, admitted=None):
        self.path = path
        self.record = record
        self.snapshot = snapshot
        self.wait_s = wait_s
        self.timed_out_waiting = timed_out
        self.pinned_root: str | None = (
            str(snapshot.get("published_root"))
            if isinstance(snapshot, dict) and snapshot.get("published_root")
            else None
        )
        self.pinned_generation: str | None = (
            str(snapshot.get("generation"))
            if isinstance(snapshot, dict) and snapshot.get("generation")
            else None
        )
        #: The value an `admit` callback produced INSIDE the admission section
        #: (the complete verification identity, when the caller passes one).
        self.admitted = admitted
        self._after: dict | None = None
        self._namespace_info: dict = lease_namespace_info()
        self._pinning_bound: bool = False
        self._pinned_interpreter_before: dict | None = None
        self._pinned_launcher_hashes: dict[str, str] = {}
        self._pinned_launcher_dir: str | None = None
        self._pinned_env_snapshot: tuple[str | None, str | None] = (None, None)
        self._pinning_context_open: bool = False

    def pinning_eligible(self) -> bool:
        """Whether this lease satisfies the static prerequisites for pinned execution:
        1. Known content-addressed runtime generation (`gen-sha256:...`).
        2. Immutable generation root under `<mr_root>/runtime/<16-hex>`.
        3. Lease resides in a usable, coordination-compatible cross-account namespace.
        4. Admission did not time out against an active in-flight publication.
        """
        if self.timed_out_waiting:
            return False
        if not self.pinned_root or not self.pinned_generation:
            return False
        if not self.pinned_generation.startswith("gen-sha256:"):
            return False
        if not _is_immutable_generation_root(self.pinned_root):
            return False
        if not (
            bool(self._namespace_info.get("usable"))
            and bool(self._namespace_info.get("cross_account"))
            and bool(self._namespace_info.get("coordination_compatible"))
        ):
            return False
        if self.path is None or not Path(self.path).is_file():
            return False
        return True

    @contextlib.contextmanager
    def pinning_context(self):
        """Bind child processes to this lease's immutable generation when eligible.

        Creates a private temporary launcher shim directory pointing to
        `sys.executable` + `<pinned_root>/tools/saipen.py` and binds
        `SAIPEN_PINNED_RUNTIME_ROOT`, `SAIPEN_PINNED_GENERATION`, and
        `SAIPEN_PINNED_LAUNCHER_DIR` for the exact duration of child execution,
        while recording the starting interpreter and shim file identities so
        any mid-run drift triggers honest `INFRA_INVALIDATED`.
        """
        if not self.pinning_eligible():
            yield False
            return

        import hashlib
        import shutil
        import sys
        import tempfile
        from .verification_cache import file_identity

        pinned_root = Path(str(self.pinned_root))
        pinned_cli = pinned_root / "tools" / "saipen.py"
        if not pinned_cli.is_file():
            yield False
            return

        shim_dir = Path(tempfile.mkdtemp(prefix="saipen-pinned-bin-"))
        cmd_path = shim_dir / "saipen.cmd"
        sh_path = shim_dir / "saipen"
        py_exe = str(Path(sys.executable).resolve())
        cmd_bytes = f'@echo off\r\n"{py_exe}" "{pinned_cli}" %*\r\n'.encode("utf-8")
        sh_bytes = f'#!/bin/sh\nexec "{py_exe}" "{pinned_cli}" "$@"\n'.encode("utf-8")
        cmd_path.write_bytes(cmd_bytes)
        sh_path.write_bytes(sh_bytes)
        try:
            sh_path.chmod(0o755)
        except OSError:
            pass

        self._pinned_launcher_dir = str(shim_dir)
        self._pinned_launcher_hashes = {
            str(cmd_path): hashlib.sha256(cmd_bytes).hexdigest(),
            str(sh_path): hashlib.sha256(sh_bytes).hexdigest(),
        }
        try:
            self._pinned_interpreter_before = file_identity(Path(sys.executable))
        except (OSError, ValueError):
            self._pinned_interpreter_before = None

        keys = (PINNED_RUNTIME_ROOT_ENV, PINNED_GENERATION_ENV, PINNED_LAUNCHER_DIR_ENV)
        prior = {k: os.environ.get(k) for k in keys}
        os.environ[PINNED_RUNTIME_ROOT_ENV] = str(pinned_root)
        os.environ[PINNED_GENERATION_ENV] = str(self.pinned_generation)
        os.environ[PINNED_LAUNCHER_DIR_ENV] = str(shim_dir)
        self._pinned_env_snapshot = (str(pinned_root), str(self.pinned_generation))
        self._pinning_bound = True
        self._pinning_context_open = True
        try:
            yield True
        finally:
            # Verify child env did not drift during execution before restoring.
            self._pinned_env_snapshot = (
                os.environ.get(PINNED_RUNTIME_ROOT_ENV),
                os.environ.get(PINNED_GENERATION_ENV),
            )
            self._pinning_context_open = False
            for k, old in prior.items():
                if old is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = old
            shutil.rmtree(shim_dir, ignore_errors=True)

    def pinning_evidence(self) -> dict:
        """Exact runtime-pinning provenance to stamp onto verification evidence."""
        pinned = bool(self._pinning_bound and self.pinning_eligible())
        return {
            "pinned": pinned,
            "mode": "generation_pinned" if pinned else "conservative_unpinned",
            "pinned_generation": self.pinned_generation,
            "pinned_root": self.pinned_root,
            "lease_namespace": dict(self._namespace_info),
            "child_env_pinned": bool(self._pinning_bound),
        }

    def invalidation(self) -> dict | None:
        """Compare the installed generation now with the one captured at start."""
        self._after = installed_snapshot()
        return generation_delta(self.snapshot, self._after)

    def effective_invalidation(self) -> dict | None:
        """Canonical production invalidation check (SAIHANDOFF VIII §3).

        Allows a verifier to survive concurrent publication of a newer
        generation ONLY when ALL 6 production pinning requirements are proven:
          1. Actual runtime generation is known (`gen-sha256:...`).
          2. Execution is bound to an immutable `<mr_root>/runtime/<16-hex>`
             generation directory with pinned child environment/launcher.
          3. The pinned generation directory and interpreter remain immutable.
          4. Required host files remain unchanged.
          5. The verification lease remains intact and visible to publishers
             and garbage collectors, and machine registration is not corrupted
             by an interrupted publication.
          6. Evidence carries exact `pinning_evidence()` identity.

        Whenever any requirement cannot be established, falls back to
        conservative `self.invalidation()`.
        """
        import hashlib
        import sys
        from . import machine_runtime
        from .verification_cache import file_identity

        # If pinning was not established for this lease, retain conservative invalidation.
        if not self._pinning_bound or not self.pinned_root or not self.pinned_generation:
            return self.invalidation()
        if not self.pinned_generation.startswith("gen-sha256:"):
            return self.invalidation()
        if not _is_immutable_generation_root(self.pinned_root):
            return self.invalidation()
        if not (
            bool(self._namespace_info.get("usable"))
            and bool(self._namespace_info.get("cross_account"))
            and bool(self._namespace_info.get("coordination_compatible"))
        ):
            return self.invalidation()
        if self.timed_out_waiting:
            return self.invalidation()

        # Run core pinned root & host_files verification first.
        base_inv = self.pinned_invalidation()
        reasons: list[str] = list((base_inv or {}).get("reasons") or [])
        changed_host = list((base_inv or {}).get("changed_host_files") or [])

        # Check 5a: Lease file integrity & ownership.
        if self.path is None or not Path(self.path).is_file():
            reasons.append("lease_incomplete")
        else:
            rec = _read(Path(self.path))
            if (
                rec is None
                or rec.get("pid") != os.getpid()
                or rec.get("pinned_generation") != self.pinned_generation
                or not rec.get("pinned_root")
            ):
                reasons.append("lease_incomplete")

        # Check 5b: Machine registration integrity (catches interrupted publication
        # that corrupted/removed registration.json or left staging debris over pinned root).
        mr_root = machine_runtime.default_root()
        if mr_root is None or machine_runtime.read_registration(mr_root) is None:
            reasons.append("interrupted_publication")

        # Check 2: Child launcher / env drift detection.
        observed_env = (
            (
                os.environ.get(PINNED_RUNTIME_ROOT_ENV),
                os.environ.get(PINNED_GENERATION_ENV),
            )
            if self._pinning_context_open
            else self._pinned_env_snapshot
        )
        if observed_env != (str(self.pinned_root), str(self.pinned_generation)):
            reasons.append("child_launcher_drift")
        if self._pinned_launcher_dir and Path(self._pinned_launcher_dir).is_dir():
            for shim_path_str, expected_sha in self._pinned_launcher_hashes.items():
                sp = Path(shim_path_str)
                if not sp.is_file():
                    reasons.append("child_launcher_drift")
                    break
                try:
                    if hashlib.sha256(sp.read_bytes()).hexdigest() != expected_sha:
                        reasons.append("child_launcher_drift")
                        break
                except OSError:
                    reasons.append("child_launcher_drift")
                    break

        # Check 3: Interpreter immutability.
        if self._pinned_interpreter_before is not None:
            try:
                now_interp = file_identity(Path(sys.executable))
                if now_interp != self._pinned_interpreter_before:
                    reasons.append("interpreter_changed")
            except (OSError, ValueError):
                reasons.append("interpreter_changed")

        if not reasons:
            return None
        from .runtime_surface import runtime_generation_identity

        dedup_reasons = list(dict.fromkeys(reasons))
        p_root = Path(self.pinned_root)
        return {
            "invalidated": True,
            "code": GENERATION_MOVED,
            "reasons": dedup_reasons,
            "pinned_root": self.pinned_root,
            "generation_before": self.pinned_generation,
            "generation_after": (
                runtime_generation_identity(p_root) if p_root.is_dir() else None
            ),
            "changed_host_files": changed_host,
        }

    def pinned_invalidation(self) -> dict | None:
        """Generation-pinned invalidation check for immutable generation roots.

        When the verifier started against an immutable generation directory
        (such as `<ProgramData>/SAI/SAIPEN/runtime/<gen16>`), a concurrent
        publication that switches NEW admissions to `<gen2>` does NOT
        invalidate this verifier as long as:
          1. the verifier's own pinned directory still exists and still proves
             the exact `pinned_generation` content identity (zero source/byte
             mutation), AND
          2. no `host_files` surface changed.

        Any mutation of the pinned directory, removal of the pinned directory,
        unknown starting generation, or mutation of `host_files` still fails
        closed with honest `INSTALLED_GENERATION_CHANGED_DURING_VERIFICATION`.
        """
        from .runtime_surface import runtime_generation_identity

        if not isinstance(self.snapshot, dict):
            return None
        pinned_root = self.pinned_root
        pinned_gen = self.pinned_generation
        if not pinned_root:
            return self.invalidation()
        reasons: list[str] = []
        if not pinned_gen:
            reasons.append("generation_unknown")
        else:
            p = Path(pinned_root)
            if not p.is_dir():
                reasons.append("pinned_root_removed")
            else:
                observed_gen = runtime_generation_identity(p)
                if observed_gen != pinned_gen:
                    reasons.append("pinned_generation_mutated")
        after_host = host_surface_files()
        previous = {
            row.get("path"): row
            for row in self.snapshot.get("host_files") or ()
            if isinstance(row, dict)
        }
        changed: list[str] = []
        for row in after_host:
            if not isinstance(row, dict):
                continue
            hp = row.get("path")
            old = previous.get(hp)
            if (
                old is None
                or old.get("sha256") != row.get("sha256")
                or old.get("exists") != row.get("exists")
            ):
                changed.append(str(hp))
        if changed:
            reasons.append("host_files")
        if not reasons:
            return None
        return {
            "invalidated": True,
            "code": GENERATION_MOVED,
            "reasons": reasons,
            "pinned_root": pinned_root,
            "generation_before": pinned_gen,
            "generation_after": (
                runtime_generation_identity(Path(pinned_root))
                if Path(pinned_root).is_dir()
                else None
            ),
            "changed_host_files": changed,
        }


def _wait_for_publication(timeout: float, poll: float) -> tuple[float, bool]:
    started = time.monotonic()
    while True:
        if not active_publications():
            return time.monotonic() - started, False
        if time.monotonic() - started >= timeout:
            return time.monotonic() - started, True
        time.sleep(poll)


def wait_for_publication_settled(timeout: float | None = None, poll: float = POLL_S) -> dict:
    """Bounded wait for a publisher to finish BEFORE a verifier captures identity.

    T-2243 review: waiting inside the lease (after the flight identity was
    captured) let a publication change a hashed host file between capture and
    execution, so a valid run was rejected by the identity validator. Admission
    waits here, before `capture`, so the identity and the execution describe the
    same settled generation.
    """
    if timeout is None:
        raw = os.environ.get(PUBLICATION_WAIT_ENV)
        try:
            timeout = float(raw) if raw is not None else DEFAULT_PUBLICATION_WAIT_S
        except ValueError:
            timeout = DEFAULT_PUBLICATION_WAIT_S
    waited, timed_out = _wait_for_publication(max(0.0, timeout), poll)
    return {"waited_s": round(waited, 3), "timed_out": timed_out}


@contextlib.contextmanager
def verification_lease(
    root: Path | str,
    *,
    ticket: str | None = None,
    command: str | None = None,
    fingerprint: str | None = None,
    timeout_s: int | None = None,
    wait_for_publication: float | None = None,
    poll: float = POLL_S,
    snapshot: bool = True,
    observed: dict | None = None,
    admit=None,
):
    """Hold the interlock for exactly the lifetime of the block.

    Admission is WRITE-THEN-CHECK under :func:`admission_lock`: the verifier
    takes the machine admission section, re-reads publication leases, snapshots
    the installed generation and writes its own lease inside that section. The
    publisher takes the same section, re-reads verification leases and writes
    its own lease there. Whichever side enters first therefore decides, and the
    other side sees a live lease instead of racing it -- there is no
    check-then-act window left. If the lock cannot be acquired within its bound
    the verifier still writes its lease (the generation snapshot is the safety
    net) and records `admission_locked: false`; the publisher fails closed.
    """
    if wait_for_publication is None:
        raw = os.environ.get(PUBLICATION_WAIT_ENV)
        try:
            wait_for_publication = float(raw) if raw is not None else DEFAULT_PUBLICATION_WAIT_S
        except ValueError:
            wait_for_publication = DEFAULT_PUBLICATION_WAIT_S
    wait_for_publication = max(0.0, wait_for_publication)
    admitted_at = time.monotonic()
    waited = 0.0
    timed_out = False
    locked = False
    before: dict = {}
    record: dict = {}
    admitted = None
    path: Path | None = None
    while True:
        started = time.monotonic()
        lock_budget = (
            DEFAULT_ADMISSION_TIMEOUT_S
            if wait_for_publication <= 0
            else min(DEFAULT_ADMISSION_TIMEOUT_S, max(1.0, wait_for_publication))
        )
        with admission_lock(timeout_s=lock_budget) as acquired:
            if acquired:
                locked = True
                pending = active_publications()
                if not pending:
                    admitted = admit() if admit is not None else None
                    before = observed if observed is not None else (
                        installed_snapshot() if snapshot else {}
                    )
                    record = {
                        "project": str(Path(root).resolve()),
                        "ticket": ticket or None,
                        "command": command or None,
                        "fingerprint": fingerprint,
                        "generation": (before or {}).get("generation"),
                        "pinned_generation": (before or {}).get("generation"),
                        "pinned_root": (before or {}).get("published_root"),
                        "publication_wait_s": round(waited + (time.monotonic() - started), 3),
                        "publication_wait_timed_out": False,
                        "admission_locked": True,
                    }
                    if timeout_s is not None:
                        record["expires"] = time.time() + max(60, int(timeout_s) + 900)
                    path = _write_lease(KIND_VERIFICATION, record)
                    break
            else:
                # Cross-account sticky-bit fallback (Dekker write-then-recheck):
                # when a dead foreign admission.lock cannot be unlinked by a
                # non-admin account, write our own lease first, then re-check
                # active_publications(). If no publisher is active we proceed
                # cleanly without wedging; if one appeared we release and wait.
                if not active_publications():
                    admitted = admit() if admit is not None else None
                    before = observed if observed is not None else (
                        installed_snapshot() if snapshot else {}
                    )
                    record = {
                        "project": str(Path(root).resolve()),
                        "ticket": ticket or None,
                        "command": command or None,
                        "fingerprint": fingerprint,
                        "generation": (before or {}).get("generation"),
                        "pinned_generation": (before or {}).get("generation"),
                        "pinned_root": (before or {}).get("published_root"),
                        "publication_wait_s": round(waited + (time.monotonic() - started), 3),
                        "publication_wait_timed_out": False,
                        "admission_locked": False,
                        "admission_protocol": "write_then_recheck",
                    }
                    if timeout_s is not None:
                        record["expires"] = time.time() + max(60, int(timeout_s) + 900)
                    candidate_path = _write_lease(KIND_VERIFICATION, record)
                    # Dekker write-then-recheck: verify neither an active
                    # publication nor a rapid publish+GC altered the snapshotted
                    # generation between snapshot capture and lease visibility.
                    if not active_publications():
                        recheck = installed_snapshot() if (snapshot and observed is None) else before
                        if (recheck or {}).get("generation") == (before or {}).get("generation") and (
                            recheck or {}
                        ).get("published_root") == (before or {}).get("published_root"):
                            path = candidate_path
                            break
                    _release(candidate_path)
        waited += time.monotonic() - started
        if time.monotonic() - admitted_at >= wait_for_publication:
            timed_out = True
            # Bounded failure, not a deadlock: write the lease so a publisher
            # still sees us, and let the generation snapshot type any move.
            admitted = admit() if admit is not None else None
            before = observed if observed is not None else (
                installed_snapshot() if snapshot else {}
            )
            record = {
                "project": str(Path(root).resolve()),
                "ticket": ticket or None,
                "command": command or None,
                "fingerprint": fingerprint,
                "generation": (before or {}).get("generation"),
                "pinned_generation": (before or {}).get("generation"),
                "pinned_root": (before or {}).get("published_root"),
                "publication_wait_s": round(waited, 3),
                "publication_wait_timed_out": True,
                "admission_locked": locked,
            }
            if timeout_s is not None:
                record["expires"] = time.time() + max(60, int(timeout_s) + 900)
            path = _write_lease(KIND_VERIFICATION, record)
            break
        time.sleep(poll)
    try:
        yield VerificationLease(
            path, record, before, record.get("publication_wait_s", 0.0), timed_out, admitted
        )
    finally:
        _release(path)


@contextlib.contextmanager
def publication_lease(
    *,
    run_id: str | None = None,
    head: str | None = None,
    phase: str = PUBLICATION_PHASE_ACTIVATING,
):
    """The publisher's own lease; written before draining or touching installed state."""
    path = _write_lease(
        KIND_PUBLICATION,
        {"run": run_id or uuid.uuid4().hex, "head": head or None, "phase": phase},
    )
    try:
        yield _read(path) or {"schema": LEASE_SCHEMA, "kind": KIND_PUBLICATION, "phase": phase}
    finally:
        _release(path)


def publication_deferral(limit: int | None = None) -> dict:
    """Read-only answer for the publisher: may it swap right now, and why not.

    The PowerShell guard reads the same leases directly; this function is the
    Python owner used by tests and by any other publisher that wants one
    implementation of "is a verifier in flight".
    """
    leases = active_verifications()
    result = {
        "allowed": not leases,
        "code": PUBLICATION_DEFERRED if leases else None,
        "leases": leases,
        "limit": limit,
    }
    return result
