"""First-run SAIMAIL mailbox binding (SRC-136, T-1557).

A new user's ZAICODE session reaches SAIPEN through the launcher; SAIMAIL
is the transport that lets seats exchange sealed letters. The missing leg
was that nothing on the SAIPEN side ever named a mailbox: the turn-entry
read stayed NOT_CONFIGURED until the operator manually exported
``SAIMAIL_WORKSPACE``. This module is that leg, and nothing more:

* ``default_workspace()`` -- the per-user machine mailbox root. One user,
  one mailbox, shared by every project on the machine, so agents in
  different projects are reachable under one identity.
* ``host_bound_workspace()`` -- the mailbox the enclosing host application
  already registered (ZAICODE's launcher setting names the durable
  operator mailbox on the storage drive). Reading it is discovery, never a
  mutation: an uninitialized or absent value falls through.
* ``bound_workspace()`` -- the pure resolution the turn-entry read uses:
  an explicit ``SAIMAIL_WORKSPACE`` always wins (an operator's own binding
  is never silently replaced), then an initialized host binding, then an
  initialized durable mailbox under the project's SAIPEN home, then the
  per-user default when SAIMAIL already initialized it.
* ``deliver_pending_directive()`` -- one durable mailbox delivery. The
  pending envelope created on the FIRST attempt is the immutable delivery
  identity: a retry names the same message id, exact bytes, project
  lineage and Work, and a changed retry is refused rather than captured.
  The acknowledgment is valid only when it names an intact Source receipt
  with the same body digest; a file merely named like an acknowledgment is
  never enough.
* ``migrate_pending()`` -- copy unique pending directives from a superseded
  workspace into the durable owner, never overwriting and never deleting
  the source copy.
* ``provision()`` -- the one EFFECT: ask ``saimail-local saipen init`` to
  create the mailbox for the acting seat. Idempotent by SAIMAIL's own
  ALREADY_EXISTS answer; never raises, never writes inside any project.

SAIMAIL carries internal letters only; electronic mail is not part of this
binding and never implied by it.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

EXECUTABLE = "saimail-local"
WORKSPACE_ENV = "SAIMAIL_WORKSPACE"
#: The file SAIMAIL's `init` writes at a workspace root; its presence is
#: the cheap stat that says "this root is a real initialized mailbox".
MARKER_NAME = "saimail-workspace.json"
PROVISION_TIMEOUT_S = 60
SCHEMA_VERSION = 2


def default_workspace() -> Path | None:
    """The per-user machine mailbox root, or None where no user home exists.

    Windows: ``%LOCALAPPDATA%/saipen/saimail`` -- the same per-user runtime
    dir the scheduled injector already owns (``autoinject.scheduler_log``),
    so machine-level SAIPEN state stays in one place. Everywhere else the
    XDG state home, defaulting under ``~/.local/state``.
    """
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return Path(base) / "saipen" / "saimail"
    xdg = os.environ.get("XDG_STATE_HOME")
    if xdg:
        return Path(xdg) / "saipen" / "saimail"
    home = Path.home()
    return home / ".local" / "state" / "saipen" / "saimail"


def is_initialized(workspace: Path | str | None) -> bool:
    """True when `workspace` is an already-initialized SAIMAIL mailbox."""
    if workspace is None:
        return False
    return (Path(workspace) / MARKER_NAME).is_file()


def durable_workspace(saipen_home: Path | str | None = None) -> Path | None:
    """Optional durable mailbox workspace inside a persistent SAIPEN home.

    Survives OS/profile replacement when the operator stores SAIMAIL inside a
    non-system durable SAIPEN home instead of machine-local ``%LOCALAPPDATA%``.
    """
    if saipen_home is None:
        return None
    home = Path(saipen_home)
    return home / ".saipen" / "saimail"


def project_saipen_home(project_root: Path | str | None) -> Path | None:
    """The SAIPEN home recorded by the project's own STATE, or None.

    Read from the bounded STATE head with the same anchored spelling the
    protocol uses elsewhere; no search and no import of the STATE owner (this
    module is imported by the CLI entry itself).
    """
    if not project_root:
        return None
    state_path = Path(project_root) / ".saipen" / "STATE.md"
    try:
        head = state_path.read_text(encoding="utf-8-sig")[:4096]
    except (OSError, UnicodeDecodeError):
        return None
    match = re.search(
        r'^saipen_home:\s*"?([^"\r\n]+?)"?\s*$', head, re.MULTILINE | re.IGNORECASE
    )
    if not match:
        return None
    value = match.group(1).strip()
    return Path(value).expanduser() if value else None


def _machine_local_prefixes() -> tuple[Path, ...]:
    prefixes: list[Path] = []
    for name in ("LOCALAPPDATA", "APPDATA", "PROGRAMDATA", "SYSTEMROOT", "WINDIR"):
        value = str(os.environ.get(name) or "").strip()
        if value:
            prefixes.append(Path(value))
    return tuple(prefixes)


def is_durable_home(saipen_home: Path | str | None) -> bool:
    """True when `saipen_home` is not a machine-local C: runtime projection."""
    if saipen_home is None:
        return False
    try:
        home = Path(saipen_home).resolve()
    except OSError:
        return False
    for prefix in _machine_local_prefixes():
        try:
            home.relative_to(prefix.resolve())
        except (OSError, ValueError):
            continue
        return False
    return True


def host_bound_workspace() -> Path | None:
    """The initialized mailbox the enclosing host application registered.

    ZAICODE's launcher settings persist the durable operator mailbox path
    (``saimailWorkspace``). Reading that registration is what makes ordinary
    portability work without a manually exported environment variable; a
    missing, malformed or uninitialized value falls through to the other
    owners. The setting is data, not authority: it can only select an already
    initialized mailbox.
    """
    appdata = str(os.environ.get("APPDATA") or "").strip()
    if not appdata:
        return None
    config = Path(appdata) / "ZAICODE" / "zaicode-launcher.json"
    try:
        data = json.loads(config.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    value = data.get("saimailWorkspace") if isinstance(data, dict) else None
    if not isinstance(value, str) or not value.strip():
        return None
    workspace = Path(value.strip())
    return workspace if is_initialized(workspace) else None


def bound_workspace(
    *, saipen_home: Path | str | None = None, project_root: Path | str | None = None
) -> tuple[Path, str] | None:
    """(mailbox root, where the binding came from), or None.

    Resolution order: the explicit ``SAIMAIL_WORKSPACE`` environment value,
    then an initialized host registration, then an initialized durable mailbox
    under ``saipen_home`` (explicit, else read from the project's STATE), then
    the per-user default root when SAIMAIL has already initialized it.
    An environment value is taken as-is -- an operator who points somewhere
    that is not yet initialized did so on purpose, and SAIMAIL answers that
    honestly at read time; inventing a "not initialized, ignore it" silent
    fallback here would hide the operator's own mistake.
    """
    explicit = str(os.environ.get(WORKSPACE_ENV) or "").strip()
    if explicit:
        return Path(explicit), "environment"
    host = host_bound_workspace()
    if host is not None:
        return host, "host_binding"
    home = Path(saipen_home) if saipen_home is not None else project_saipen_home(project_root)
    durable = durable_workspace(home)
    if durable is not None and is_initialized(durable):
        return durable, "durable_home"
    default = default_workspace()
    if default is not None and is_initialized(default):
        return default, "default"
    return None


# ------------------------------------------------------------------ delivery


def _utc_now() -> str:
    from datetime import datetime, timezone

    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _safe_id(message_id: str) -> str:
    return "".join(ch for ch in str(message_id) if ch.isalnum() or ch in ("-", "_", "."))


def _delivery_key(message_id: str) -> str:
    """A filesystem key derived from the RAW message id (collision-safe)."""
    return hashlib.sha256(str(message_id).encode("utf-8")).hexdigest()[:24]


def _delivery_paths(workspace: Path, message_id: str) -> dict[str, Path]:
    safe = _safe_id(message_id)
    key = _delivery_key(message_id)
    return {
        "pending": workspace / "pending" / f"delivery-{key}.json",
        "legacy_pending": workspace / "pending" / f"{safe}.json",
        "acked": workspace / "acked" / f"delivery-{key}.json",
        "legacy_acked": workspace / "acked" / f"{safe}.json",
    }


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _publish_exclusive(path: Path, payload: dict) -> bool:
    """Create `path` with `payload` only if it does not already exist.

    A same-directory temp file is written completely first and hard-linked
    into place, so a concurrent reader can never observe a partial envelope
    (the record IS the delivery identity, not a status cache). Filesystems
    without hard links fall back to an exclusive open.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}-{time.time_ns()}")
    try:
        tmp.write_bytes(data)
        try:
            os.link(tmp, path)
            return True
        except FileExistsError:
            return False
        except OSError:
            try:
                handle = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                return False
            try:
                os.write(handle, data)
            finally:
                os.close(handle)
            return True
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}-{time.time_ns()}")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _project_lineage(project_root: Path | str | None) -> str | None:
    if not project_root:
        return None
    try:
        from .paths import project_lineage_identity

        return project_lineage_identity(Path(project_root))
    except Exception:
        return None


def _norm_path(value: object) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return os.path.normcase(str(Path(text).resolve()))
    except OSError:
        return os.path.normcase(text.replace("\\", "/"))


def _envelope_from(
    message_id: str,
    body: str,
    project_root: Path | str,
    work: str | None,
    *,
    lineage: str | None = None,
    created_at: str | None = None,
    project_root_text: str | None = None,
) -> dict:
    return {
        "schema": SCHEMA_VERSION,
        "message_id": str(message_id),
        "delivery_id": str(message_id),
        "body": body,
        "body_sha256": _sha(body),
        "project_lineage": lineage,
        "project_root": str(
            project_root_text if project_root_text is not None else Path(project_root)
        ),
        "work": work,
        "created_at": created_at or _utc_now(),
    }


def _envelope_sha(envelope: dict) -> str:
    material = json.dumps(envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return _sha(material)


def _load_pending(
    paths: dict[str, Path], message_id: str
) -> tuple[dict | None, Path | None, dict | None]:
    """(envelope, live path, refusal). The pending record is authoritative."""
    new_path = paths["pending"]
    legacy_path = paths["legacy_pending"]
    envelope = _read_json(new_path) if new_path.is_file() else None
    live = new_path
    legacy = False
    if envelope is None and legacy_path.is_file():
        envelope = _read_json(legacy_path)
        live = legacy_path
        legacy = True
    if envelope is None:
        if new_path.is_file() or legacy_path.is_file():
            return None, None, {
                "ok": False,
                "code": "PENDING_CORRUPT",
                "message_id": message_id,
                "detail": "the pending delivery record is unreadable; original bytes are preserved",
            }
        return None, None, None
    if str(envelope.get("message_id") or "") != str(message_id):
        return None, None, {
            "ok": False,
            "code": "MESSAGE_ID_COLLISION",
            "message_id": message_id,
            "detail": (
                "a pending record with a colliding sanitized filename belongs to "
                f"another message id ({envelope.get('message_id')!r}); refusing to reuse it"
            ),
        }
    if legacy:
        # Upgrade the persisted shape in ONE atomic step and keep the source
        # until the new record is verified readable. A crash at any point
        # leaves one complete record naming this exact message.
        body = envelope.get("body")
        if not isinstance(body, str):
            return None, None, {
                "ok": False,
                "code": "PENDING_CORRUPT",
                "message_id": message_id,
                "detail": "legacy pending record has no body string",
            }
        root_text = str(envelope.get("project_root") or "").strip()
        upgraded = _envelope_from(
            message_id,
            body,
            root_text or ".",
            envelope.get("work") if isinstance(envelope.get("work"), str) else None,
            lineage=_project_lineage(root_text) if root_text else None,
            created_at=str(envelope.get("created_at") or "") or None,
            project_root_text=root_text or None,
        )
        if not new_path.exists():
            _publish_exclusive(new_path, upgraded)
        live_record = _read_json(new_path)
        if not live_record or live_record.get("body_sha256") != upgraded["body_sha256"]:
            return None, None, {
                "ok": False,
                "code": "PENDING_CORRUPT",
                "message_id": message_id,
                "detail": "legacy pending record could not be upgraded safely",
            }
        try:
            legacy_path.unlink()
        except OSError:
            pass
        envelope, live = live_record, new_path
    return envelope, live, None


def _identity_refusal(
    envelope: dict,
    message_id: str,
    body: str,
    project_root: Path,
    lineage: str | None,
    work: str | None,
) -> dict | None:
    if str(envelope.get("message_id") or "") != str(message_id):
        return {
            "ok": False,
            "code": "MESSAGE_ID_COLLISION",
            "message_id": message_id,
            "detail": "the pending record belongs to another message id",
        }
    envelope_body = envelope.get("body")
    if (
        not isinstance(envelope_body, str)
        or envelope_body != body
        or envelope.get("body_sha256") != _sha(body)
    ):
        return {
            "ok": False,
            "code": "MESSAGE_ID_CONTENT_MISMATCH",
            "message_id": message_id,
            "pending_sha256": envelope.get("body_sha256"),
            "supplied_sha256": _sha(body),
            "pending_preserved": True,
            "detail": (
                "message id already names different original bytes; the pending "
                "envelope was NOT replaced and nothing was captured"
            ),
        }
    envelope_lineage = envelope.get("project_lineage")
    if envelope_lineage:
        if envelope_lineage != lineage:
            return {
                "ok": False,
                "code": "MESSAGE_ID_DESTINATION_MISMATCH",
                "message_id": message_id,
                "pending_lineage": envelope_lineage,
                "supplied_lineage": lineage,
                "pending_preserved": True,
                "detail": (
                    "message id already names another project lineage; a project "
                    "relocation keeps the lineage and changes only the path"
                ),
            }
    else:
        # Legacy records predate the stable lineage binding. An exact path is
        # the only destination proof they carry; anything else is unresolvable
        # without inventing authority.
        if _norm_path(envelope.get("project_root")) != _norm_path(project_root):
            return {
                "ok": False,
                "code": "PROJECT_RELOCATION_UNRECONCILED",
                "message_id": message_id,
                "pending_project": envelope.get("project_root"),
                "supplied_project": str(project_root),
                "pending_preserved": True,
                "detail": (
                    "the pending record has no stable project lineage, so a "
                    "relocated destination cannot be proven; re-deliver from the "
                    "recorded project or preserve the pending bytes"
                ),
            }
    envelope_work = envelope.get("work")
    if isinstance(envelope_work, str) and envelope_work and work and envelope_work != work:
        return {
            "ok": False,
            "code": "MESSAGE_ID_WORK_MISMATCH",
            "message_id": message_id,
            "pending_work": envelope_work,
            "supplied_work": work,
            "pending_preserved": True,
            "detail": "message id already names a different intended Work",
        }
    return None


def _receipt_refusal(
    project_root: Path, receipt: object, body_sha256: str, work: str | None
) -> str | None:
    receipt_id = str(receipt or "").strip()
    if not re.fullmatch(r"SRC-\d+", receipt_id):
        return "acknowledgment names no Source receipt"
    from . import intake

    integrity = intake.verify_integrity(project_root, receipt_id)
    if not integrity.get("ok"):
        return (
            f"acknowledged receipt {receipt_id} is not intact "
            f"({integrity.get('code') or 'INVALID'})"
        )
    meta = intake._read_meta(project_root, receipt_id) or {}
    if meta.get("source_sha256") != body_sha256:
        return (
            f"acknowledged receipt {receipt_id} records a different body digest "
            f"({meta.get('source_sha256')})"
        )
    linked = meta.get("linked_work")
    if work and linked and linked != work:
        return f"acknowledged receipt {receipt_id} is linked to {linked}, not {work}"
    return None


def _acknowledgment_refusal(
    ack: dict,
    envelope: dict | None,
    project_root: Path,
    lineage: str | None,
    body_sha256: str,
    work: str | None,
    message_id: str,
) -> str | None:
    """Why this acknowledgment cannot prove the delivery, or None.

    With no pending envelope the caller's own identity is the only shape
    available; the stored envelope hash cannot be recomputed then (a derived
    envelope would differ in clock fields), so it is checked only when the
    original pending record is still present.
    """
    if str(ack.get("message_id") or "") != str(message_id):
        return "acknowledgment names another message id"
    ack_sha = ack.get("body_sha256")
    if ack_sha and ack_sha != body_sha256:
        return "acknowledgment records a different body digest"
    ack_lineage = ack.get("project_lineage")
    if ack_lineage:
        if ack_lineage != lineage:
            return "acknowledgment records another project lineage"
    elif _norm_path(ack.get("project_root")) != _norm_path(project_root):
        return "acknowledgment records another project path"
    ack_envelope_sha = ack.get("envelope_sha256")
    if envelope is not None and ack_envelope_sha and ack_envelope_sha != _envelope_sha(envelope):
        return "acknowledgment belongs to a different original envelope"
    return _receipt_refusal(project_root, ack.get("receipt"), body_sha256, work)


def _capture_with_retry(project_root: Path, body: str, work: str | None) -> dict:
    from . import intake

    last: PermissionError | None = None
    for attempt in range(4):
        try:
            return intake.capture(project_root, body, work=work)
        except PermissionError as exc:
            if "WRITER_BUSY" not in str(exc):
                raise
            last = exc
            time.sleep(0.2 * (attempt + 1))
    return {
        "ok": False,
        "code": "WRITER_BUSY",
        "detail": str(last) if last else "the project writer lock stayed busy",
    }


def deliver_pending_directive(
    workspace: Path | str,
    message_id: str,
    body: str,
    project_root: Path | str,
    *,
    work: str | None = None,
) -> dict:
    """Durably deliver one pending directive from a mailbox into project intake.

    Lifecycle contract (SRC-487 §8, SAIHANDOFF XXV §2/§3):
    1. The FIRST attempt writes ``<workspace>/pending/delivery-<key>.json`` and
       that envelope is the immutable delivery identity: exact bytes, project
       lineage, intended Work and message id. A retry MUST match it; changed
       bytes, destination or Work are refused and the pending bytes preserved.
    2. Delivery writes the durable ``SRC-###`` receipt inside the target
       project's ``.saipen/intake/`` via ``intake.capture()`` (idempotent by
       canonical digest, so a crash after capture is recoverable).
    3. An acknowledgment is valid only when it names the same message id,
       envelope, body digest and lineage AND the named receipt is intact with
       that body digest. A file merely named like an acknowledgment never
       suppresses a retry.
    4. The pending copy is retired only AFTER the acknowledgment is durable.
    """
    raw_id = str(message_id or "")
    if not _safe_id(raw_id):
        return {"ok": False, "code": "INVALID_MESSAGE_ID", "detail": "empty message_id"}
    ws = Path(workspace)
    paths = _delivery_paths(ws, raw_id)
    for directory in (ws / "pending", ws / "acked"):
        directory.mkdir(parents=True, exist_ok=True)
    root = Path(project_root)
    lineage = _project_lineage(root)
    supplied_sha = _sha(body if isinstance(body, str) else "")

    envelope, pending_path, refusal = _load_pending(paths, raw_id)
    if refusal is not None:
        return refusal

    ack_path = paths["acked"]
    ack = _read_json(ack_path) or _read_json(paths["legacy_acked"])
    if envelope is None and ack is not None:
        # No pending bytes survive, so a stored acknowledgment is the only
        # claim. It suppresses the retry only when it names this message, this
        # body digest, this lineage and an INTACT receipt; otherwise the
        # caller's bytes are NOT promoted into a new original envelope.
        ack_invalid = _acknowledgment_refusal(
            ack, None, root, lineage, supplied_sha, work, raw_id
        )
        if ack_invalid is None:
            return {
                "ok": True,
                "code": "DUPLICATE_SUPPRESSED",
                "message_id": raw_id,
                "receipt": ack.get("receipt"),
                "project_root": ack.get("project_root") or str(root),
                "project_lineage": ack.get("project_lineage") or lineage,
                "body_sha256": supplied_sha,
                "pending_removed": True,
            }
        return {
            "ok": False,
            "code": "ACKNOWLEDGMENT_INVALID",
            "message_id": raw_id,
            "detail": ack_invalid,
        }
    if envelope is None:
        envelope = _envelope_from(raw_id, body, root, work, lineage=lineage)
        if not _publish_exclusive(paths["pending"], envelope):
            # A concurrent first delivery won the exclusive create; its record
            # is the identity, so re-read it instead of overwriting.
            envelope, pending_path, refusal = _load_pending(paths, raw_id)
            if refusal is not None:
                return refusal
            if envelope is None:
                return {
                    "ok": False,
                    "code": "PENDING_WRITE_FAILED",
                    "message_id": raw_id,
                    "detail": "the pending delivery record could not be published",
                }
        else:
            pending_path = paths["pending"]

    mismatch = _identity_refusal(envelope, raw_id, body, root, lineage, work)
    if mismatch is not None:
        return mismatch
    effective_work = envelope.get("work") or work
    effective_work = effective_work if isinstance(effective_work, str) else None

    ack_invalid: str | None = None
    if ack is not None:
        ack_invalid = _acknowledgment_refusal(
            ack, envelope, root, lineage, supplied_sha, effective_work, raw_id
        )
        if ack_invalid is None:
            removed = True
            if pending_path is not None and pending_path.exists():
                try:
                    pending_path.unlink()
                except OSError:
                    removed = False
            return {
                "ok": True,
                "code": "DUPLICATE_SUPPRESSED",
                "message_id": raw_id,
                "receipt": ack.get("receipt"),
                "project_root": ack.get("project_root") or str(root),
                "project_lineage": ack.get("project_lineage") or lineage,
                "body_sha256": supplied_sha,
                "pending_removed": removed,
            }

    if pending_path is None or not pending_path.exists():
        return {
            "ok": False,
            "code": "ACKNOWLEDGMENT_INVALID",
            "message_id": raw_id,
            "detail": ack_invalid or "an acknowledgment exists but its pending envelope is gone",
        }

    captured = _capture_with_retry(root, envelope["body"], effective_work)
    if not captured.get("ok"):
        if captured.get("code") == "SOURCE_WORK_CONFLICT":
            return {
                "ok": False,
                "code": "MESSAGE_ID_WORK_MISMATCH",
                "message_id": raw_id,
                "receipt": captured.get("receipt"),
                "pending_preserved": True,
                "detail": captured.get("detail")
                or "the existing receipt is linked to a different Work",
            }
        return {
            "ok": False,
            "code": "DELIVERY_DEFERRED",
            "message_id": raw_id,
            "pending_preserved": str(pending_path),
            "detail": captured.get("detail") or captured.get("code"),
        }
    ack_payload = {
        "schema": SCHEMA_VERSION,
        "message_id": raw_id,
        "envelope_sha256": _envelope_sha(envelope),
        "body_sha256": envelope["body_sha256"],
        "project_lineage": envelope.get("project_lineage") or lineage,
        "project_root": str(root),
        "work": effective_work,
        "receipt": captured.get("receipt"),
        "acknowledged": True,
        "acknowledged_at": _utc_now(),
        "ack_repaired": bool(ack_invalid),
    }
    _write_json_atomic(ack_path, ack_payload)
    try:
        pending_path.unlink()
    except OSError:
        pass
    return {
        "ok": True,
        "code": "DELIVERED_AND_ACKNOWLEDGED",
        "message_id": raw_id,
        "receipt": captured.get("receipt"),
        "project_root": str(root),
        "project_lineage": ack_payload["project_lineage"],
        "body_sha256": envelope["body_sha256"],
        "work": effective_work,
        "acknowledged": True,
        "ack_repaired": bool(ack_invalid),
    }


def deliver_pending(
    workspace: Path | str, message_id: str, *, project_root: Path | str | None = None
) -> dict:
    """Deliver one existing pending record through the canonical lifecycle.

    The pending envelope supplies the authoritative bytes, lineage and Work;
    ``project_root`` may name the current relocated path, but identity is
    checked against the recorded lineage. This is the transport consumer the
    CLI calls -- nothing here reconstructs a task from a different message.
    """
    raw_id = str(message_id or "")
    if not _safe_id(raw_id):
        return {"ok": False, "code": "INVALID_MESSAGE_ID", "detail": "empty message_id"}
    paths = _delivery_paths(Path(workspace), raw_id)
    envelope, _pending_path, refusal = _load_pending(paths, raw_id)
    if refusal is not None:
        return refusal
    if envelope is None:
        return {
            "ok": False,
            "code": "PENDING_NOT_FOUND",
            "message_id": raw_id,
            "detail": "no pending delivery record exists for this message id",
        }
    root = Path(project_root) if project_root is not None else Path(
        str(envelope.get("project_root") or ".")
    )
    return deliver_pending_directive(
        workspace,
        raw_id,
        str(envelope.get("body") or ""),
        root,
        work=envelope.get("work") if isinstance(envelope.get("work"), str) else None,
    )


def migrate_pending(source: Path | str, target: Path | str) -> dict:
    """Copy unique pending records into a durable workspace; never overwrite.

    The source copy is left in place: an operator or a later cleanup decides
    when the old carrier is retired, and a crash mid-migration leaves both
    sides readable. Same message id + same bytes is a duplicate; same id with
    different bytes is a conflict and nothing is written.
    """
    source_dir = Path(source) / "pending"
    target_dir = Path(target) / "pending"
    target_dir.mkdir(parents=True, exist_ok=True)
    migrated: list[str] = []
    skipped: list[str] = []
    conflicts: list[dict] = []
    if not source_dir.is_dir():
        return {
            "ok": True,
            "code": "MIGRATION_EMPTY",
            "migrated": [],
            "skipped": [],
            "conflicts": [],
            "target": str(target_dir),
        }
    for item in sorted(source_dir.glob("*.json")):
        data = _read_json(item)
        if data is None or not isinstance(data.get("message_id"), str):
            conflicts.append({"file": item.name, "reason": "unreadable pending record"})
            continue
        raw_id = data["message_id"]
        body = data.get("body")
        if not isinstance(body, str):
            conflicts.append({"message_id": raw_id, "reason": "pending record has no body"})
            continue
        key = _delivery_key(raw_id)
        destination = target_dir / f"delivery-{key}.json"
        existing = _read_json(destination) if destination.is_file() else None
        if existing is not None:
            if (
                existing.get("message_id") == raw_id
                and existing.get("body_sha256") == _sha(body)
            ):
                skipped.append(raw_id)
            else:
                conflicts.append(
                    {"message_id": raw_id, "reason": "target record differs; not overwritten"}
                )
            continue
        root_text = str(data.get("project_root") or "").strip()
        envelope = _envelope_from(
            raw_id,
            body,
            root_text or ".",
            data.get("work") if isinstance(data.get("work"), str) else None,
            lineage=_project_lineage(root_text) if root_text else None,
            created_at=str(data.get("created_at") or "") or None,
            project_root_text=root_text or None,
        )
        if _publish_exclusive(destination, envelope):
            verified = _read_json(destination)
            if verified and verified.get("body_sha256") == envelope["body_sha256"]:
                migrated.append(raw_id)
            else:
                conflicts.append(
                    {"message_id": raw_id, "reason": "target record failed readback"}
                )
        else:
            skipped.append(raw_id)
    return {
        "ok": True,
        "code": "MIGRATION_COMPLETE",
        "migrated": migrated,
        "skipped": skipped,
        "conflicts": conflicts,
        "target": str(target_dir),
    }


def provision(
    project_root: Path | str,
    seat: str,
    *,
    workspace: Path | str | None = None,
    saipen_home: Path | str | None = None,
    timeout_s: int = PROVISION_TIMEOUT_S,
) -> dict:
    """Create (or confirm) the acting seat's mailbox via `saimail-local`.

    Runs ``saimail-local saipen init`` against the caller-supplied workspace,
    an already registered/bound mailbox (nothing to create), or the durable
    SAIPEN-home owner. It never creates a second mailbox beside a live host
    registration, and never places the durable mailbox inside an installed
    C: runtime projection. Returns a schema-stable dict and never raises:
    provisioning is an attachment to first-run, not a dependency of it.
    """
    bound = bound_workspace(saipen_home=saipen_home, project_root=project_root)
    if workspace is None and bound is not None:
        return {
            "ok": True,
            "code": "MAILBOX_ALREADY_BOUND",
            "workspace": str(bound[0]),
            "source": bound[1],
            "detail": "an initialized mailbox is already bound; nothing was created",
        }
    if workspace is not None:
        root = Path(workspace)
    else:
        home = Path(saipen_home) if saipen_home is not None else project_saipen_home(project_root)
        durable = durable_workspace(home) if is_durable_home(home) else None
        root = durable if durable is not None else default_workspace()
    executable = shutil.which(EXECUTABLE)
    if root is None:
        return {
            "ok": False,
            "code": "MAILBOX_NO_HOME",
            "detail": "no per-user home to place the mailbox in",
        }
    if executable is None:
        return {
            "ok": False,
            "code": "MAILBOX_UNAVAILABLE",
            "workspace": str(root),
            "detail": f"{EXECUTABLE} is not on PATH; install SAIMAIL to bind a mailbox",
        }
    command = [
        executable,
        "--json",
        "saipen",
        "init",
        "--workspace",
        str(root),
        "--project-root",
        str(Path(project_root)),
        "--seat",
        str(seat),
    ]
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            timeout=timeout_s,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "code": "MAILBOX_TIMEOUT",
            "workspace": str(root),
            "detail": f"{EXECUTABLE} did not answer in {timeout_s} s",
        }
    except OSError as exc:
        return {
            "ok": False,
            "code": "MAILBOX_UNAVAILABLE",
            "workspace": str(root),
            "detail": f"{EXECUTABLE} could not run: {exc}"[:300],
        }
    try:
        answer = json.loads(proc.stdout.decode("utf-8", errors="replace"))
    except ValueError:
        answer = None
    status = answer.get("status") if isinstance(answer, dict) else None
    detail = answer.get("detail") if isinstance(answer, dict) else None
    ok = proc.returncode == 0 and isinstance(answer, dict) and answer.get("ok") is True
    if ok and not is_initialized(root):
        # SAIMAIL said yes but the marker the read side keys on is absent:
        # report the disagreement instead of claiming the bound mailbox.
        ok = False
    return {
        "ok": ok,
        "code": "MAILBOX_BOUND" if ok else "MAILBOX_REFUSED",
        "workspace": str(root),
        "source": "explicit" if workspace is not None else "durable_home",
        "status": status,
        "detail": detail or (proc.stderr.decode("utf-8", errors="replace")[:300] or None),
    }
