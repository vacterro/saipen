"""Lossless source receipts (T-1162, INC-LOSSY-WORK-SUMMARY-001).

A large user audit must survive model switches, context loss, session death
and cold continuation WITHOUT being reduced to a lossy BOARD summary. The
law (CORE § 1.10): PRESERVE THE SOURCE BEFORE INTERPRETING THE SOURCE;
BOARD MAY SUMMARIZE INTENT, BOARD MUST NEVER BE THE ONLY SURVIVING COPY OF
DETAILED INTENT.

Storage (all under ``.saipen/intake/``):

    active/SRC-###.md        immutable verbatim source body
    active/SRC-###.meta.json metadata sidecar (digest, kind, status, work)
    coverage/SRC-###.json    coverage ledger (requirement -> disposition)
    tombstones/SRC-###.json  small closed record (no body)
    ../archive/source/SRC-###.md+.meta cold body + metadata (excluded from hot scans)
    index.json               active + tombstone projection (rebuildable)

Invariants:

- SOURCE IS DATA. The body is opaque content during capture and is never
  routed as a command (a source containing "saipen ship" must not ship).
- DURABILITY PRECEDES INTERPRETATION: body + digest are written BEFORE any
  Work linkage commits.
- receipt_id is stable protocol identity; source_sha256 is content identity.
- EXACT canonical digest dedupes; near-duplicate is a new source; amendments
  are new immutable receipts linked ``amends``.
- CLOSED requires full terminal disposition on every actionable requirement
  (coverage ledger), never merely a green parent ticket.
- Integrity check recomputes the body digest; mismatch fails closed.
"""

from __future__ import annotations

import contextlib
import base64
import hashlib
import json
import os
import re
import shutil
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import codec
from .distribution import (
    DISTRIBUTABLE,
    QUARANTINED,
    distribution_record_rel,
    quarantine_body_rel,
)
from .journal import _atomic_write, owned_target_path
from .lock import project_writer_lock
from .paths import (
    prove_owned_dir_chain,
    prove_owned_regular,
    read_bound_regular_bytes,
    safe_unlink_owned,
)

ACTIVE_STATUS = "ACTIVE"
CLOSED_STATUS = "CLOSED"
SUPERSEDED_STATUS = "SUPERSEDED"
INVALID_STATUS = "INVALID"
BODY_LOST_STATUS = "SOURCE_BODY_LOST"
WORK_LOST_STATUS = "SOURCE_WORK_LOST"
ARCHIVED_STATUS = "ARCHIVED"
BODY_LOST_DIR = ".saipen/archive/body-lost"
WORK_LOST_DIR = ".saipen/archive/work-lost"

COVERAGE_STATE_PRESENT = "PRESENT"
COVERAGE_STATE_EMPTY = "EMPTY_INVENTORY"
COVERAGE_STATE_UNRECOVERABLE = "COVERAGE_UNRECOVERABLE"
VALID_COVERAGE_STATES = frozenset(
    {
        COVERAGE_STATE_PRESENT,
        COVERAGE_STATE_EMPTY,
        COVERAGE_STATE_UNRECOVERABLE,
    }
)

_COVERAGE_CORE_ENTRY_FIELDS = frozenset(
    {
        "class",
        "text",
        "actionable",
        "disposition",
        "work",
        "evidence",
        "verification",
    }
)
_COVERAGE_OPTIONAL_ENTRY_FIELDS = frozenset(
    {
        "environment_evidence",
        "actual_evidence_class",
        "required_evidence_class",
        "evidence_payload",
        "when_environment",
    }
)
_COVERAGE_WORK_LOST_ENTRY_FIELDS = frozenset(
    {
        "prior_disposition",
        "non_terminal_reason",
        "terminal_class",
    }
)


def _valid_hex64(value: object) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{64}", value))


def _valid_authority_binding(auth: object) -> bool:
    return (
        isinstance(auth, dict)
        and auth.get("kind") in ("receipt", "file", "standing_policy")
        and isinstance(auth.get("ref"), str)
        and bool(auth["ref"].strip())
        and _valid_hex64(auth.get("sha256"))
    )


def _valid_utc_iso(value: object) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None and parsed.utcoffset() == timezone.utc.utcoffset(parsed)


def validate_coverage_document(
    receipt_id: str,
    cov_doc: object,
    *,
    expected_digest: str | None = None,
    allow_work_lost_fields: bool = False,
) -> dict[str, dict]:
    """Validate coverage identity, schema, and every requirement entry fail-closed."""
    if not isinstance(cov_doc, dict):
        raise ValueError(f"source {receipt_id} coverage root is not an object")
    schema = cov_doc.get("schema_version")
    if not isinstance(schema, int) or isinstance(schema, bool) or schema != SCHEMA_VERSION:
        raise ValueError(
            f"source {receipt_id} coverage has invalid schema_version {schema!r}"
        )
    allowed_top = {"schema_version", "requirements", "receipt_id", "source_sha256"}
    extra_top = set(cov_doc) - allowed_top
    if extra_top:
        raise ValueError(
            f"source {receipt_id} coverage has unexpected top-level keys: {sorted(extra_top)}"
        )
    if "receipt_id" in cov_doc and cov_doc["receipt_id"] != receipt_id:
        raise ValueError(
            f"source {receipt_id} coverage receipt_id drift: {cov_doc['receipt_id']!r}"
        )
    if "source_sha256" in cov_doc:
        cov_sha = cov_doc["source_sha256"]
        if not _valid_hex64(cov_sha) or (expected_digest and cov_sha != expected_digest):
            raise ValueError(f"source {receipt_id} coverage source_sha256 drift")
    reqs = cov_doc.get("requirements")
    if not isinstance(reqs, dict):
        raise ValueError(f"source {receipt_id} coverage requirements is not an object")

    allowed_fields = set(_COVERAGE_CORE_ENTRY_FIELDS) | set(_COVERAGE_OPTIONAL_ENTRY_FIELDS)
    if allow_work_lost_fields:
        allowed_fields |= set(_COVERAGE_WORK_LOST_ENTRY_FIELDS)
    allowed_disps = ALL_DISPOSITIONS if allow_work_lost_fields else USER_SETTABLE_DISPOSITIONS

    for rid, entry in reqs.items():
        if not isinstance(rid, str) or not re.fullmatch(rf"{re.escape(receipt_id)}:R\d+", rid):
            raise ValueError(f"source {receipt_id} coverage has invalid requirement id {rid!r}")
        if not isinstance(entry, dict):
            raise ValueError(f"source {receipt_id} coverage entry {rid} is not an object")
        entry_keys = set(entry)
        if not _COVERAGE_CORE_ENTRY_FIELDS.issubset(entry_keys) or not entry_keys.issubset(
            allowed_fields
        ):
            raise ValueError(
                f"source {receipt_id} coverage entry {rid} has extra or missing fields"
            )
        clause_class = entry.get("class")
        text = entry.get("text")
        actionable = entry.get("actionable")
        if clause_class not in CLAUSE_CLASSES or not isinstance(text, str) or not text.strip():
            raise ValueError(f"source {receipt_id} coverage entry {rid} has invalid class/text")
        if not isinstance(actionable, bool) or actionable != (clause_class in ACTIONABLE_CLASSES):
            raise ValueError(
                f"source {receipt_id} coverage entry {rid} has invalid actionable flag"
            )
        disp = entry.get("disposition")
        if not isinstance(disp, str) or disp not in allowed_disps:
            raise ValueError(
                f"source {receipt_id} coverage entry {rid} has invalid disposition {disp!r}"
            )
        work = entry.get("work")
        if work is not None and (not isinstance(work, str) or not work.strip()):
            raise ValueError(f"source {receipt_id} coverage entry {rid} has invalid work field")
        for field in ("evidence", "verification"):
            value = entry.get(field)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ValueError(
                    f"source {receipt_id} coverage entry {rid} has invalid {field}"
                )
    return reqs


def validate_contract_document(
    receipt_id: str, contract: object, *, expected_digest: str
) -> dict:
    """Validate Work Contract identity, schema, digest, and clause entries fail-closed."""
    if not isinstance(contract, dict):
        raise ValueError(f"source {receipt_id} contract root is not an object")
    schema = contract.get("schema_version")
    if not isinstance(schema, int) or isinstance(schema, bool) or schema != SCHEMA_VERSION:
        raise ValueError(
            f"source {receipt_id} contract has invalid schema_version {schema!r}"
        )
    if contract.get("derived_from") != receipt_id:
        raise ValueError(
            f"source {receipt_id} contract derived_from drift: {contract.get('derived_from')!r}"
        )
    if contract.get("source_sha256") != expected_digest:
        raise ValueError(f"source {receipt_id} contract source_sha256 drift")
    revision = contract.get("interpretation_revision", 0)
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 0:
        raise ValueError(f"source {receipt_id} contract has invalid interpretation_revision")
    clauses = contract.get("clauses")
    if not isinstance(clauses, dict):
        raise ValueError(f"source {receipt_id} contract clauses is not an object")
    for rid, clause in clauses.items():
        if not isinstance(rid, str) or not re.fullmatch(rf"{re.escape(receipt_id)}:R\d+", rid):
            raise ValueError(f"source {receipt_id} contract has invalid clause id {rid!r}")
        if not isinstance(clause, dict):
            raise ValueError(f"source {receipt_id} contract clause {rid} is not an object")
        clause_class = clause.get("class")
        text = clause.get("text")
        actionable = clause.get("actionable")
        if clause_class not in CLAUSE_CLASSES or not isinstance(text, str) or not text.strip():
            raise ValueError(f"source {receipt_id} contract clause {rid} has invalid class/text")
        if not isinstance(actionable, bool) or actionable != (clause_class in ACTIONABLE_CLASSES):
            raise ValueError(
                f"source {receipt_id} contract clause {rid} has invalid actionable flag"
            )
        if not {"class", "text", "actionable"}.issubset(clause) or not set(clause).issubset(
            {"class", "text", "actionable", "when_environment"}
        ):
            raise ValueError(
                f"source {receipt_id} contract clause {rid} has extra or missing fields"
            )
    return contract


def load_active_evidence_for_loss(
    root: Path,
    receipt_id: str,
    meta: dict,
    *,
    require_coverage: bool = True,
    require_contract: bool = True,
) -> dict:
    """Load and strictly validate active contract, revisions, and coverage for loss transitions.

    Shared canonical primitive used by both `accept_source_work_loss` and
    `mark_source_body_lost` so neither path can silently swallow malformed
    coverage/contract JSON, skip invalid entries, or conflate missing mandatory
    coverage with a legitimately empty requirement inventory.
    """
    source_sha256 = str(meta.get("source_sha256") or "")
    con_rel = f".saipen/intake/contracts/{receipt_id}.json"
    cov_rel = f".saipen/intake/coverage/{receipt_id}.json"

    contract_raw: bytes | None = None
    contract_doc: dict | None = None
    revisions: list[tuple[int, str, str, bytes]] = []
    try:
        contract_raw = _read_owned_file(
            root, con_rel, kind="source Work Contract", max_bytes=_LEDGER_MAX
        )
    except FileNotFoundError:
        contract_raw = None
    except (OSError, ValueError) as exc:
        return {
            "ok": False,
            "code": "SOURCE_CORRUPTION",
            "detail": f"{receipt_id} contract unreadable: {exc}",
        }

    if contract_raw is not None:
        try:
            parsed_con = json.loads(contract_raw.decode("utf-8-sig"))
            contract_doc = validate_contract_document(
                receipt_id, parsed_con, expected_digest=source_sha256
            )
        except (UnicodeDecodeError, ValueError) as exc:
            return {
                "ok": False,
                "code": "SOURCE_CORRUPTION",
                "detail": f"{receipt_id} contract invalid: {exc}",
            }
        try:
            _contract_revision_integrity(root, receipt_id, contract_doc)
        except (OSError, ValueError) as exc:
            return {
                "ok": False,
                "code": "CONTRACT_DRIFT",
                "detail": f"{receipt_id} contract revision integrity failed: {exc}",
            }
        rev_count = int(contract_doc.get("interpretation_revision", 0))
        for num in range(1, rev_count + 1):
            rev_name = f"{receipt_id}.r{num:03d}.json"
            rev_rel = f".saipen/intake/contracts/{rev_name}"
            try:
                rev_raw = _read_owned_file(
                    root, rev_rel, kind="source Contract revision", max_bytes=_LEDGER_MAX
                )
            except (FileNotFoundError, OSError, ValueError) as exc:
                return {
                    "ok": False,
                    "code": "CONTRACT_DRIFT",
                    "detail": f"{receipt_id} revision {rev_name} unreadable: {exc}",
                }
            revisions.append((num, rev_rel, rev_name, rev_raw))
    else:
        # Check for stray revision files when contract head is absent.
        cdir = _contract_dir(root)
        if cdir.is_dir() and not _is_link_or_reparse(cdir):
            stray = sorted(cdir.glob(f"{receipt_id}.r*.json"))
            if stray:
                return {
                    "ok": False,
                    "code": "CONTRACT_DRIFT",
                    "detail": (
                        f"{receipt_id} lacks active contract head {con_rel} "
                        f"but carries {len(stray)} revision file(s)"
                    ),
                }

    cov_raw: bytes | None = None
    cov_doc: dict | None = None
    try:
        cov_raw = _read_owned_file(
            root, cov_rel, kind="source coverage ledger", max_bytes=_LEDGER_MAX
        )
    except FileNotFoundError:
        cov_raw = None
    except (OSError, ValueError) as exc:
        return {
            "ok": False,
            "code": "SOURCE_CORRUPTION",
            "detail": f"{receipt_id} coverage unreadable: {exc}",
        }

    if cov_raw is not None:
        try:
            parsed_cov = json.loads(cov_raw.decode("utf-8-sig"))
            validate_coverage_document(
                receipt_id,
                parsed_cov,
                expected_digest=source_sha256,
                allow_work_lost_fields=False,
            )
            cov_doc = parsed_cov
        except (UnicodeDecodeError, ValueError) as exc:
            return {
                "ok": False,
                "code": "SOURCE_CORRUPTION",
                "detail": f"{receipt_id} coverage invalid: {exc}",
            }

    if contract_doc is not None and cov_doc is not None:
        try:
            _validate_contract_coverage(receipt_id, contract_doc, cov_doc)
        except (OSError, ValueError) as exc:
            return {
                "ok": False,
                "code": "CONTRACT_DRIFT",
                "detail": f"{receipt_id} contract/coverage mismatch: {exc}",
            }

    if require_contract and contract_doc is None:
        return {
            "ok": False,
            "code": "CONTRACT_ABSENT",
            "detail": f"{receipt_id} active Work Contract is missing at {con_rel}",
        }

    if require_coverage and cov_doc is None:
        clause_hint = (
            f" (contract records {len(contract_doc.get('clauses') or {})} clause(s))"
            if contract_doc is not None
            else ""
        )
        return {
            "ok": False,
            "code": "STORAGE_ARTIFACT_MISSING",
            "detail": (
                f"{receipt_id} mandatory active coverage artifact is missing at {cov_rel}"
                f"{clause_hint}; refusing to equate unknown requirement count with zero. "
                "Restore the coverage artifact or supply explicit separately authorized "
                "--coverage-unrecoverable with --coverage-loss-authority and --coverage-loss-evidence"
            ),
        }

    if cov_doc is None:
        coverage_state = COVERAGE_STATE_UNRECOVERABLE
    elif len(cov_doc.get("requirements") or {}) == 0:
        coverage_state = COVERAGE_STATE_EMPTY
    else:
        coverage_state = COVERAGE_STATE_PRESENT

    return {
        "ok": True,
        "contract_rel": con_rel if contract_doc is not None else None,
        "contract_doc": contract_doc,
        "contract_raw": contract_raw,
        "revisions": revisions,
        "coverage_rel": cov_rel if cov_doc is not None else None,
        "coverage_doc": cov_doc,
        "coverage_raw": cov_raw,
        "coverage_state": coverage_state,
    }


def _verify_loss_log_event(
    root: Path, event_id: str, *, expected_status: str, receipt_id: str, tomb: dict
) -> list[str]:
    """Bind the loss decision to retained history, including sealed segments."""
    from . import history_retention, log

    label = f"{expected_status} tombstone {receipt_id} LOG event {event_id}"
    try:
        snapshot = log.read_history_snapshot(root, lean=True)
        problems = log.snapshot_contract_errors(snapshot)
        if problems:
            return [f"{label} cannot be verified: {problems[0]}"]
        event = next((e for e in snapshot.events if f"E-{e['event']}" == event_id), None)
        if event is None:
            number = int(event_id.removeprefix("E-"))
            if event_id == f"E-{number}" and history_retention.is_retired_event(root, number):
                return []
            return [f"{label} is absent from retained history"]
    except (OSError, ValueError) as exc:
        return [f"{label} cannot be verified: {exc}"]

    if event["taxonomy"] != "DEC" or event.get("detail_integrity") == "invalid":
        return [f"{label} is not an intact decision"]
    # _actor_provenance optionally prefixes decisions made outside the seated agent.
    payload = event["text"]
    if payload.startswith(f"actor {event['agent']} (seat "):
        payload = payload.partition("); ")[2]

    def binding(auth: dict) -> str:
        return f"{auth['kind']}:{auth['ref']} sha256:{auth['sha256']}"

    # Compare complete fields in producer order. Free-form notes and evidence
    # cannot supply a missing binding, even if they quote a genuine decision.
    fields = [f"{expected_status} {receipt_id} -- "]
    work_loss = expected_status == WORK_LOST_STATUS
    if work_loss:
        fields[0] += f"lost_work {tomb['lost_work']}"
    else:
        fields[0] += f"linked_work {tomb.get('linked_work') or 'none'}"
    fields.append(f"source_sha256 {tomb.get('source_sha256')}")
    if not work_loss:
        fields.append(f"missing {tomb.get('missing_body_path')}")
    fields.append(f"authority {binding(tomb['authority'])}")
    if work_loss:
        count = tomb.get("history_lost_requirements")
        fields.append(f"requirements_marked_history_lost={count if count is not None else 'unknown'}")
        fields.append(f"coverage_state={tomb.get('coverage_state')}")
        coverage_auth = tomb.get("coverage_loss_authority")
        if _valid_authority_binding(coverage_auth):
            fields.append(f"coverage_loss_authority {binding(coverage_auth)}")
    boundary = "; non-PASS accepted loss," if work_loss else "; evidence: "
    if not payload.startswith("; ".join(fields) + boundary):
        return [f"{label} payload disagrees with tombstone"]
    return []


STATUSES = (
    ACTIVE_STATUS,
    CLOSED_STATUS,
    SUPERSEDED_STATUS,
    INVALID_STATUS,
    BODY_LOST_STATUS,
    WORK_LOST_STATUS,
)


def is_body_lost_tombstone(entry: object) -> bool:
    """True when ``entry`` is a ``SOURCE_BODY_LOST`` terminal tombstone (T-2325)."""
    return isinstance(entry, dict) and entry.get("status") == BODY_LOST_STATUS


def body_lost_tombstone_errors(root: Path, receipt_id: str, tomb: dict) -> list[str]:
    """Validate an immutable ``SOURCE_BODY_LOST`` tombstone and its preserved metadata (T-2325)."""
    errors: list[str] = []
    if not is_body_lost_tombstone(tomb):
        return [f"tombstone {receipt_id} is not SOURCE_BODY_LOST"]
    if tomb.get("receipt_id") != receipt_id or tomb.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"body-lost tombstone {receipt_id} has invalid identity/schema")
    digest = tomb.get("source_sha256")
    if not _valid_hex64(digest):
        errors.append(f"body-lost tombstone {receipt_id} has invalid source_sha256")
    orig_meta_sha = tomb.get("original_meta_sha256")
    if not _valid_hex64(orig_meta_sha):
        errors.append(f"body-lost tombstone {receipt_id} has invalid original_meta_sha256")
    if not isinstance(tomb.get("missing_body_path"), str) or not tomb["missing_body_path"].strip():
        errors.append(f"body-lost tombstone {receipt_id} lacks missing_body_path")
    if not isinstance(tomb.get("search_evidence"), str) or not tomb["search_evidence"].strip():
        errors.append(f"body-lost tombstone {receipt_id} lacks search_evidence")
    auth = tomb.get("authority")
    if not _valid_authority_binding(auth):
        errors.append(f"body-lost tombstone {receipt_id} lacks witnessed authority binding")
    recorded_at = tomb.get("recorded_at")
    if not _valid_utc_iso(recorded_at):
        errors.append(f"body-lost tombstone {receipt_id} has invalid/non-UTC recorded_at")
    event_id = tomb.get("event_id")
    if not isinstance(event_id, str) or not re.fullmatch(r"E-\d+", event_id):
        errors.append(f"body-lost tombstone {receipt_id} lacks canonical event_id")
    dep_clauses = tomb.get("dependent_clauses")
    if not isinstance(dep_clauses, list):
        errors.append(f"body-lost tombstone {receipt_id} has invalid dependent_clauses")
    else:
        for item in dep_clauses:
            if not isinstance(item, dict):
                errors.append(f"body-lost tombstone {receipt_id} has non-object dependent clause")
                continue
            disp = str(item.get("disposition") or "").upper()
            if disp in ("IMPLEMENTED", "VERIFIED"):
                errors.append(
                    f"body-lost tombstone {receipt_id} fabricates terminal disposition {disp}"
                )
    expected_archive = f"{BODY_LOST_DIR}/{receipt_id}.meta.json"
    if tomb.get("archive_ref") != expected_archive:
        errors.append(f"body-lost tombstone {receipt_id} has invalid archive_ref")
    else:
        try:
            raw_meta = _read_owned_file(
                root,
                expected_archive,
                kind="body-lost archive metadata",
                max_bytes=_META_MAX,
            )
            arch_meta_sha = tomb.get("archived_meta_sha256")
            if arch_meta_sha is not None:
                if not _valid_hex64(arch_meta_sha) or hashlib.sha256(raw_meta).hexdigest() != arch_meta_sha:
                    errors.append(f"body-lost archived metadata {receipt_id} sha256 mismatch")
            archived_meta = json.loads(raw_meta.decode("utf-8-sig"))
            if (
                not isinstance(archived_meta, dict)
                or archived_meta.get("receipt_id") != receipt_id
                or archived_meta.get("source_sha256") != digest
                or archived_meta.get("status") != BODY_LOST_STATUS
            ):
                errors.append(f"body-lost archived metadata {receipt_id} identity/status drift")
            else:
                bl = archived_meta.get("body_loss")
                if not isinstance(bl, dict) or bl.get("authority") != auth or bl.get("event_id") != event_id:
                    errors.append(f"body-lost archived metadata {receipt_id} authority/event drift")
        except (FileNotFoundError, OSError, ValueError) as exc:
            errors.append(f"body-lost archived metadata {receipt_id} invalid: {exc}")
    if tomb.get("archived_coverage_sha256") is not None:
        cov_ref = f"{BODY_LOST_DIR}/{receipt_id}.coverage.json"
        try:
            raw_cov = _read_owned_file(root, cov_ref, kind="body-lost archived coverage", max_bytes=_LEDGER_MAX)
            if hashlib.sha256(raw_cov).hexdigest() != tomb.get("archived_coverage_sha256"):
                errors.append(f"body-lost archived coverage {receipt_id} sha256 mismatch")
            validate_coverage_document(
                receipt_id,
                json.loads(raw_cov.decode("utf-8-sig")),
                expected_digest=digest if isinstance(digest, str) else None,
                allow_work_lost_fields=False,
            )
        except (FileNotFoundError, OSError, ValueError) as exc:
            errors.append(f"body-lost archived coverage {receipt_id} invalid: {exc}")
    if tomb.get("archived_contract_sha256") is not None:
        con_ref = f"{BODY_LOST_DIR}/{receipt_id}.contract.json"
        try:
            raw_con = _read_owned_file(root, con_ref, kind="body-lost archived contract", max_bytes=_LEDGER_MAX)
            if hashlib.sha256(raw_con).hexdigest() != tomb.get("archived_contract_sha256"):
                errors.append(f"body-lost archived contract {receipt_id} sha256 mismatch")
            if isinstance(digest, str):
                validate_contract_document(
                    receipt_id, json.loads(raw_con.decode("utf-8-sig")), expected_digest=digest
                )
        except (FileNotFoundError, OSError, ValueError) as exc:
            errors.append(f"body-lost archived contract {receipt_id} invalid: {exc}")
    if isinstance(event_id, str) and _valid_authority_binding(auth):
        errors.extend(
            _verify_loss_log_event(
                root,
                event_id,
                expected_status=BODY_LOST_STATUS,
                receipt_id=receipt_id,
                tomb=tomb,
            )
        )
    # Must be detached from the active surface.
    for active_rel in (
        f".saipen/intake/active/{receipt_id}.md",
        f".saipen/intake/active/{receipt_id}.meta.json",
        f".saipen/intake/coverage/{receipt_id}.json",
        f".saipen/intake/contracts/{receipt_id}.json",
    ):
        if (root / active_rel).exists():
            errors.append(f"body-lost receipt {receipt_id} still has active artifact {active_rel}")
    return errors


def is_work_lost_tombstone(entry: object) -> bool:
    """True when ``entry`` is a ``SOURCE_WORK_LOST`` accepted-loss tombstone (F1)."""
    return isinstance(entry, dict) and entry.get("status") == WORK_LOST_STATUS


def work_lost_tombstone_errors(root: Path, receipt_id: str, tomb: dict) -> list[str]:
    """Validate an immutable ``SOURCE_WORK_LOST`` tombstone and all digest-bound archived evidence."""
    errors: list[str] = []
    if not is_work_lost_tombstone(tomb):
        return [f"tombstone {receipt_id} is not SOURCE_WORK_LOST"]
    if tomb.get("receipt_id") != receipt_id or tomb.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"work-lost tombstone {receipt_id} has invalid identity/schema")
    digest = tomb.get("source_sha256")
    if not _valid_hex64(digest):
        errors.append(f"work-lost tombstone {receipt_id} has invalid source_sha256")
    orig_meta_sha = tomb.get("original_meta_sha256")
    if not _valid_hex64(orig_meta_sha):
        errors.append(f"work-lost tombstone {receipt_id} has invalid original_meta_sha256")
    lost_work = tomb.get("lost_work")
    if not isinstance(lost_work, str) or not re.fullmatch(r"T-\d+", lost_work):
        errors.append(f"work-lost tombstone {receipt_id} has invalid lost_work")
    if tomb.get("accepted_loss") is not True:
        errors.append(f"work-lost tombstone {receipt_id} lacks accepted_loss marker")
    auth = tomb.get("authority")
    if not _valid_authority_binding(auth):
        errors.append(f"work-lost tombstone {receipt_id} lacks witnessed authority binding")
    recorded_at = tomb.get("recorded_at")
    if not _valid_utc_iso(recorded_at):
        errors.append(f"work-lost tombstone {receipt_id} has invalid/non-UTC recorded_at")
    recorded_by = tomb.get("recorded_by")
    if not isinstance(recorded_by, str) or not recorded_by.strip():
        errors.append(f"work-lost tombstone {receipt_id} lacks recorded_by")
    event_id = tomb.get("event_id")
    if not isinstance(event_id, str) or not re.fullmatch(r"E-\d+", event_id):
        errors.append(f"work-lost tombstone {receipt_id} lacks canonical event_id")

    cov_state = tomb.get("coverage_state")
    if cov_state not in VALID_COVERAGE_STATES:
        errors.append(f"work-lost tombstone {receipt_id} has invalid coverage_state {cov_state!r}")
    req_count_known = tomb.get("requirement_count_known")
    expected_known = cov_state in (COVERAGE_STATE_PRESENT, COVERAGE_STATE_EMPTY)
    if not isinstance(req_count_known, bool) or req_count_known != expected_known:
        errors.append(
            f"work-lost tombstone {receipt_id} requirement_count_known disagrees with coverage_state"
        )

    # 1. Verify archived body bytes verbatim.
    expected_body = f"{WORK_LOST_DIR}/{receipt_id}.md"
    if tomb.get("archive_ref") != expected_body:
        errors.append(f"work-lost tombstone {receipt_id} has invalid archive_ref")
    else:
        try:
            raw_body = _read_owned_file(
                root,
                expected_body,
                kind="work-lost archived receipt body",
                max_bytes=_BODY_MAX,
            )
            if isinstance(digest, str) and hashlib.sha256(raw_body).hexdigest() != digest:
                errors.append(f"work-lost archived body {receipt_id} sha256 mismatch")
        except (FileNotFoundError, OSError, ValueError) as exc:
            errors.append(f"work-lost archived body {receipt_id} invalid: {exc}")

    # 2. Verify archived metadata digest and authority/event consistency.
    expected_meta = f"{WORK_LOST_DIR}/{receipt_id}.meta.json"
    archived_meta_sha = tomb.get("archived_meta_sha256")
    if not _valid_hex64(archived_meta_sha):
        errors.append(f"work-lost tombstone {receipt_id} lacks valid archived_meta_sha256")
    if tomb.get("archive_meta_ref") != expected_meta:
        errors.append(f"work-lost tombstone {receipt_id} has invalid archive_meta_ref")
    else:
        try:
            raw_meta = _read_owned_file(
                root,
                expected_meta,
                kind="work-lost archived metadata",
                max_bytes=_META_MAX,
            )
            if _valid_hex64(archived_meta_sha) and hashlib.sha256(raw_meta).hexdigest() != archived_meta_sha:
                errors.append(f"work-lost archived metadata {receipt_id} sha256 mismatch")
            archived_meta = json.loads(raw_meta.decode("utf-8-sig"))
            if (
                not isinstance(archived_meta, dict)
                or archived_meta.get("receipt_id") != receipt_id
                or archived_meta.get("source_sha256") != digest
                or archived_meta.get("status") != WORK_LOST_STATUS
                or archived_meta.get("storage_status") != "WORK_LOST"
            ):
                errors.append(f"work-lost archived metadata {receipt_id} identity/status drift")
            else:
                wl = archived_meta.get("work_loss")
                if not isinstance(wl, dict):
                    errors.append(f"work-lost archived metadata {receipt_id} lacks work_loss block")
                else:
                    for key in (
                        "lost_work",
                        "authority",
                        "recorded_at",
                        "recorded_by",
                        "event_id",
                        "original_meta_sha256",
                        "coverage_state",
                    ):
                        if wl.get(key) != tomb.get(key):
                            errors.append(
                                f"work-lost archived metadata {receipt_id} work_loss.{key} disagrees with tombstone"
                            )
                    if cov_state == COVERAGE_STATE_UNRECOVERABLE:
                        if wl.get("coverage_loss_authority") != tomb.get("coverage_loss_authority"):
                            errors.append(
                                f"work-lost archived metadata {receipt_id} coverage_loss_authority drift"
                            )
                        if wl.get("coverage_loss_evidence") != tomb.get("coverage_loss_evidence"):
                            errors.append(
                                f"work-lost archived metadata {receipt_id} coverage_loss_evidence drift"
                            )
        except (FileNotFoundError, OSError, ValueError) as exc:
            errors.append(f"work-lost archived metadata {receipt_id} invalid: {exc}")

    # 3. Verify LOG event authority consistency.
    if isinstance(event_id, str) and _valid_authority_binding(auth) and isinstance(lost_work, str):
        errors.extend(
            _verify_loss_log_event(
                root,
                event_id,
                expected_status=WORK_LOST_STATUS,
                receipt_id=receipt_id,
                tomb=tomb,
            )
        )

    # 4. Verify archived contract & contiguous revisions (digest-bound).
    archived_contract: dict | None = None
    contract_ref = tomb.get("archive_contract_ref")
    contract_sha = tomb.get("archived_contract_sha256")
    archived_revs = tomb.get("archived_revisions")
    expect_contract = cov_state in (COVERAGE_STATE_PRESENT, COVERAGE_STATE_EMPTY) or contract_ref is not None
    if expect_contract:
        expected_con_ref = f"{WORK_LOST_DIR}/{receipt_id}.contract.json"
        if contract_ref != expected_con_ref or not _valid_hex64(contract_sha):
            errors.append(f"work-lost tombstone {receipt_id} has invalid archived contract binding")
        else:
            try:
                raw_con = _read_owned_file(
                    root, expected_con_ref, kind="work-lost archived contract", max_bytes=_LEDGER_MAX
                )
                if hashlib.sha256(raw_con).hexdigest() != contract_sha:
                    errors.append(f"work-lost archived contract {receipt_id} sha256 mismatch")
                parsed_con = json.loads(raw_con.decode("utf-8-sig"))
                if isinstance(digest, str):
                    archived_contract = validate_contract_document(
                        receipt_id, parsed_con, expected_digest=digest
                    )
            except (FileNotFoundError, OSError, ValueError) as exc:
                errors.append(f"work-lost archived contract {receipt_id} invalid: {exc}")

        if archived_contract is not None:
            expected_rev_count = int(archived_contract.get("interpretation_revision", 0))
            if not isinstance(archived_revs, list) or len(archived_revs) != expected_rev_count:
                errors.append(
                    f"work-lost tombstone {receipt_id} archived_revisions count drift"
                )
            else:
                for idx_num, item in enumerate(archived_revs, 1):
                    expected_rev_ref = f"{WORK_LOST_DIR}/{receipt_id}.r{idx_num:03d}.json"
                    if (
                        not isinstance(item, dict)
                        or item.get("revision") != idx_num
                        or item.get("ref") != expected_rev_ref
                        or not _valid_hex64(item.get("sha256"))
                    ):
                        errors.append(
                            f"work-lost tombstone {receipt_id} archived revision r{idx_num:03d} binding invalid"
                        )
                        continue
                    try:
                        raw_rev = _read_owned_file(
                            root,
                            expected_rev_ref,
                            kind="work-lost archived contract revision",
                            max_bytes=_LEDGER_MAX,
                        )
                        if hashlib.sha256(raw_rev).hexdigest() != item["sha256"]:
                            errors.append(
                                f"work-lost archived revision {receipt_id} r{idx_num:03d} sha256 mismatch"
                            )
                        rev_doc = json.loads(raw_rev.decode("utf-8-sig"))
                        if (
                            not isinstance(rev_doc, dict)
                            or rev_doc.get("derived_from", receipt_id) != receipt_id
                            or rev_doc.get("source_sha256") != digest
                            or rev_doc.get("schema_version") != SCHEMA_VERSION
                            or rev_doc.get("interpretation_revision") != idx_num
                        ):
                            errors.append(
                                f"work-lost archived revision {receipt_id} r{idx_num:03d} identity drift"
                            )
                        elif idx_num == expected_rev_count and not _contract_semantics_equal(
                            archived_contract, rev_doc
                        ):
                            errors.append(
                                f"work-lost archived contract {receipt_id} differs from final revision r{idx_num:03d}"
                            )
                    except (FileNotFoundError, OSError, ValueError) as exc:
                        errors.append(
                            f"work-lost archived revision {receipt_id} r{idx_num:03d} invalid: {exc}"
                        )

    # 5. Validate requirements, archived coverage, original coverage, and accounting.
    reqs = tomb.get("requirements")
    if not isinstance(reqs, list):
        errors.append(f"work-lost tombstone {receipt_id} has invalid requirements list")
        reqs = []
    tomb_by_rid: dict[str, dict] = {}
    for item in reqs:
        if not isinstance(item, dict):
            errors.append(f"work-lost tombstone {receipt_id} has non-object requirement entry")
            continue
        rid = item.get("rid")
        if not isinstance(rid, str) or not re.fullmatch(rf"{re.escape(receipt_id)}:R\d+", rid):
            errors.append(f"work-lost tombstone {receipt_id} has invalid requirement id {rid!r}")
            continue
        if rid in tomb_by_rid:
            errors.append(f"work-lost tombstone {receipt_id} has duplicate requirement {rid}")
            continue
        tomb_by_rid[rid] = item
        disp = str(item.get("disposition") or "").upper()
        if item.get("was_open") and disp != HISTORY_LOST_DISPOSITION:
            errors.append(
                f"work-lost tombstone {receipt_id} open requirement {rid} must be {HISTORY_LOST_DISPOSITION}, got {disp}"
            )
        if item.get("was_open") and disp in ("IMPLEMENTED", "VERIFIED"):
            errors.append(
                f"work-lost tombstone {receipt_id} fabricates PASS disposition {disp} for {rid}"
            )

    hl_count = tomb.get("history_lost_requirements")
    if cov_state in (COVERAGE_STATE_PRESENT, COVERAGE_STATE_EMPTY):
        if not isinstance(hl_count, int) or isinstance(hl_count, bool) or hl_count < 0:
            errors.append(
                f"work-lost tombstone {receipt_id} has invalid history_lost_requirements {hl_count!r}"
            )
        expected_cov_ref = f"{WORK_LOST_DIR}/{receipt_id}.coverage.json"
        expected_orig_cov_ref = f"{WORK_LOST_DIR}/{receipt_id}.coverage.original.json"
        arch_cov_sha = tomb.get("archived_coverage_sha256")
        orig_cov_sha = tomb.get("original_coverage_sha256")
        if tomb.get("archive_coverage_ref") != expected_cov_ref or not _valid_hex64(arch_cov_sha):
            errors.append(f"work-lost tombstone {receipt_id} has invalid archived coverage binding")
        if tomb.get("archive_original_coverage_ref") != expected_orig_cov_ref or not _valid_hex64(
            orig_cov_sha
        ):
            errors.append(
                f"work-lost tombstone {receipt_id} has invalid original coverage binding"
            )

        archived_cov_reqs: dict[str, dict] | None = None
        orig_cov_reqs: dict[str, dict] | None = None
        try:
            raw_cov = _read_owned_file(
                root, expected_cov_ref, kind="work-lost archived coverage", max_bytes=_LEDGER_MAX
            )
            if _valid_hex64(arch_cov_sha) and hashlib.sha256(raw_cov).hexdigest() != arch_cov_sha:
                errors.append(f"work-lost archived coverage {receipt_id} sha256 mismatch")
            cov_doc = json.loads(raw_cov.decode("utf-8-sig"))
            archived_cov_reqs = validate_coverage_document(
                receipt_id,
                cov_doc,
                expected_digest=digest if isinstance(digest, str) else None,
                allow_work_lost_fields=True,
            )
        except (FileNotFoundError, OSError, ValueError) as exc:
            errors.append(f"work-lost archived coverage {receipt_id} invalid: {exc}")

        try:
            raw_orig_cov = _read_owned_file(
                root,
                expected_orig_cov_ref,
                kind="work-lost original coverage",
                max_bytes=_LEDGER_MAX,
            )
            if _valid_hex64(orig_cov_sha) and hashlib.sha256(raw_orig_cov).hexdigest() != orig_cov_sha:
                errors.append(f"work-lost original coverage {receipt_id} sha256 mismatch")
            orig_cov_doc = json.loads(raw_orig_cov.decode("utf-8-sig"))
            orig_cov_reqs = validate_coverage_document(
                receipt_id,
                orig_cov_doc,
                expected_digest=digest if isinstance(digest, str) else None,
                allow_work_lost_fields=False,
            )
            if archived_contract is not None:
                _validate_contract_coverage(receipt_id, archived_contract, orig_cov_doc)
        except (FileNotFoundError, OSError, ValueError) as exc:
            errors.append(f"work-lost original coverage {receipt_id} invalid: {exc}")

        if archived_cov_reqs is not None and orig_cov_reqs is not None:
            if set(archived_cov_reqs) != set(orig_cov_reqs):
                errors.append(
                    f"work-lost archived coverage {receipt_id} requirement set differs from original coverage"
                )
            if set(tomb_by_rid) != set(archived_cov_reqs) or len(reqs) != len(archived_cov_reqs):
                errors.append(
                    f"work-lost tombstone {receipt_id} requirements disagree with archived coverage"
                )
            if archived_contract is not None and set(archived_cov_reqs) != set(
                archived_contract.get("clauses") or {}
            ):
                errors.append(
                    f"work-lost archived coverage {receipt_id} disagrees with archived contract clauses"
                )
            if cov_state == COVERAGE_STATE_EMPTY and len(archived_cov_reqs) != 0:
                errors.append(
                    f"work-lost tombstone {receipt_id} declares EMPTY_INVENTORY but has {len(archived_cov_reqs)} requirements"
                )
            if cov_state == COVERAGE_STATE_PRESENT and len(archived_cov_reqs) == 0:
                errors.append(
                    f"work-lost tombstone {receipt_id} declares PRESENT coverage but has 0 requirements"
                )
            expected_hl = 0
            for rid in sorted(set(orig_cov_reqs) & set(archived_cov_reqs)):
                orig_entry = orig_cov_reqs[rid]
                arch_entry = archived_cov_reqs[rid]
                tomb_entry = tomb_by_rid.get(rid)
                orig_disp = str(orig_entry["disposition"]).upper()
                was_open = orig_disp not in TERMINAL_DISPOSITIONS
                if (
                    arch_entry.get("text") != orig_entry.get("text")
                    or arch_entry.get("class") != orig_entry.get("class")
                    or arch_entry.get("actionable") != orig_entry.get("actionable")
                ):
                    errors.append(
                        f"work-lost archived coverage {receipt_id} requirement {rid} metadata/text drift"
                    )
                if tomb_entry is not None and tomb_entry.get("text") != orig_entry.get("text"):
                    errors.append(
                        f"work-lost tombstone {receipt_id} requirement {rid} text disagrees with original coverage"
                    )
                if was_open:
                    expected_hl += 1
                    if arch_entry.get("disposition") != HISTORY_LOST_DISPOSITION:
                        errors.append(
                            f"work-lost archived coverage {receipt_id} open requirement {rid} drifted to {arch_entry.get('disposition')!r} (must be {HISTORY_LOST_DISPOSITION})"
                        )
                    if (
                        arch_entry.get("prior_disposition") != orig_disp
                        or arch_entry.get("non_terminal_reason") != WORK_LOST_STATUS
                        or arch_entry.get("terminal_class") != "non_pass_accepted_loss"
                        or arch_entry.get("evidence") != event_id
                    ):
                        errors.append(
                            f"work-lost archived coverage {receipt_id} open requirement {rid} accepted-loss binding drift"
                        )
                    if tomb_entry is not None and (
                        tomb_entry.get("disposition") != HISTORY_LOST_DISPOSITION
                        or tomb_entry.get("prior_disposition") != orig_disp
                        or tomb_entry.get("was_open") is not True
                        or tomb_entry.get("terminal_class") != "non_pass_accepted_loss"
                    ):
                        errors.append(
                            f"work-lost tombstone {receipt_id} open requirement {rid} disagrees with archived coverage"
                        )
                else:
                    if arch_entry.get("disposition") != orig_disp:
                        errors.append(
                            f"work-lost archived coverage {receipt_id} terminal requirement {rid} disposition drifted from {orig_disp!r} to {arch_entry.get('disposition')!r}"
                        )
                    if arch_entry.get("evidence") != orig_entry.get("evidence"):
                        errors.append(
                            f"work-lost archived coverage {receipt_id} terminal requirement {rid} evidence drifted"
                        )
                    if tomb_entry is not None and (
                        tomb_entry.get("disposition") != orig_disp
                        or tomb_entry.get("prior_disposition") != orig_disp
                        or tomb_entry.get("was_open") is not False
                        or tomb_entry.get("terminal_class") != "prior_terminal"
                    ):
                        errors.append(
                            f"work-lost tombstone {receipt_id} terminal requirement {rid} disagrees with archived coverage"
                        )
            if isinstance(hl_count, int) and not isinstance(hl_count, bool) and hl_count != expected_hl:
                errors.append(
                    f"work-lost tombstone {receipt_id} history_lost_requirements mismatch: "
                    f"recorded={hl_count} expected={expected_hl}"
                )
    elif cov_state == COVERAGE_STATE_UNRECOVERABLE:
        if hl_count is not None:
            errors.append(
                f"work-lost tombstone {receipt_id} with COVERAGE_UNRECOVERABLE must record history_lost_requirements=null, got {hl_count!r}"
            )
        cov_auth = tomb.get("coverage_loss_authority")
        if not _valid_authority_binding(cov_auth):
            errors.append(
                f"work-lost tombstone {receipt_id} with COVERAGE_UNRECOVERABLE lacks witnessed coverage_loss_authority"
            )
        cov_ev = tomb.get("coverage_loss_evidence")
        if not isinstance(cov_ev, str) or not cov_ev.strip():
            errors.append(
                f"work-lost tombstone {receipt_id} with COVERAGE_UNRECOVERABLE lacks coverage_loss_evidence"
            )
        if tomb.get("archive_coverage_ref") is not None or tomb.get("archived_coverage_sha256") is not None:
            errors.append(
                f"work-lost tombstone {receipt_id} with COVERAGE_UNRECOVERABLE must not claim archived coverage"
            )
        if (root / f"{WORK_LOST_DIR}/{receipt_id}.coverage.json").exists():
            errors.append(
                f"work-lost receipt {receipt_id} with COVERAGE_UNRECOVERABLE has unexpected archived coverage file"
            )
        if archived_contract is not None:
            clauses = archived_contract.get("clauses") or {}
            if set(tomb_by_rid) != set(clauses):
                errors.append(
                    f"work-lost tombstone {receipt_id} COVERAGE_UNRECOVERABLE requirements disagree with archived contract"
                )
            for rid, clause in clauses.items():
                tomb_entry = tomb_by_rid.get(rid)
                if tomb_entry is None:
                    continue
                if (
                    tomb_entry.get("text") != clause.get("text")
                    or tomb_entry.get("disposition") != HISTORY_LOST_DISPOSITION
                    or tomb_entry.get("prior_disposition") != "UNKNOWN_COVERAGE_LOST"
                    or tomb_entry.get("was_open") is not True
                    or tomb_entry.get("terminal_class") != "non_pass_coverage_unrecoverable"
                ):
                    errors.append(
                        f"work-lost tombstone {receipt_id} COVERAGE_UNRECOVERABLE requirement {rid} drift"
                    )

    # 6. Must be fully detached from the active surface.
    for active_rel in (
        f".saipen/intake/active/{receipt_id}.md",
        f".saipen/intake/active/{receipt_id}.meta.json",
        f".saipen/intake/coverage/{receipt_id}.json",
        f".saipen/intake/contracts/{receipt_id}.json",
    ):
        if (root / active_rel).exists():
            errors.append(f"work-lost receipt {receipt_id} still has active artifact {active_rel}")
    cdir = _contract_dir(root)
    if cdir.is_dir() and not _is_link_or_reparse(cdir):
        for rev_path in sorted(cdir.glob(f"{receipt_id}.r*.json")):
            errors.append(
                f"work-lost receipt {receipt_id} still has active contract revision {rev_path.name}"
            )
    return errors


def accepted_work_loss_markers(root: Path | str) -> list[dict]:
    """Return visible accepted-loss markers for valid ``SOURCE_WORK_LOST`` tombstones."""
    root = Path(root)
    if not _index_path(root).is_file():
        return []
    try:
        index = _read_index(root)
    except (OSError, ValueError):
        return []
    markers: list[dict] = []
    for receipt_id, tomb in sorted((index.get("tombstones") or {}).items()):
        if not is_work_lost_tombstone(tomb):
            continue
        if work_lost_tombstone_errors(root, receipt_id, tomb):
            continue
        auth = tomb.get("authority") or {}
        cov_state = tomb.get("coverage_state", COVERAGE_STATE_PRESENT)
        if cov_state == COVERAGE_STATE_UNRECOVERABLE:
            lost_count: int | None = None
        else:
            reqs = tomb.get("requirements") or []
            lost_count = sum(
                1 for r in reqs if isinstance(r, dict) and r.get("disposition") == HISTORY_LOST_DISPOSITION
            )
        markers.append(
            {
                "receipt": receipt_id,
                "lost_work": tomb.get("lost_work"),
                "authority_kind": auth.get("kind"),
                "authority_ref": auth.get("ref"),
                "authority_sha256": auth.get("sha256"),
                "event_id": tomb.get("event_id"),
                "coverage_state": cov_state,
                "requirement_count_known": bool(tomb.get("requirement_count_known", True)),
                "history_lost_requirements": lost_count,
                "archive_ref": tomb.get("archive_ref"),
            }
        )
    return markers


def _write_refusal(exc: Exception) -> dict:
    """Classify a mutator's filesystem refusal.

    `project_writer_lock` raises `PermissionError("WRITER_BUSY")` when another
    live writer holds the project. A blanket `except (OSError, PermissionError,
    ValueError)` flattened that into `VALIDATION_FAILED`, so a busy lock read as
    a malformed receipt -- indistinguishable from real corruption, and with no
    way for a caller to tell "retry later" from "fix your data". Only the lock's
    own signal is reclassified; every other `PermissionError` keeps the
    validation code, because an unopenable file is still a validation failure.
    """
    if isinstance(exc, PermissionError) and "WRITER_BUSY" in str(exc):
        return {"ok": False, "code": "WRITER_BUSY", "detail": str(exc)}
    return {"ok": False, "code": "VALIDATION_FAILED", "detail": str(exc)}


SOURCE_KINDS = (
    "user_audit",
    "user_instruction",
    "implementation_mission",
    "review_handoff",
    "external_audit",
    "imported_spec",
    "corrective_followup",
)

#: What capturing this Source produces (T-1414). `work` is the historical
#: behaviour: callers may project the receipt as Work. `authority_only` marks
#: bytes that exist to GRANT something (an operator retirement decision): they
#: persist with full authority and NEVER project Work, a ticket, a goal or an
#: Improve cycle. The policy is typed data on the receipt, not a title prefix.
PROJECTION_POLICIES = ("work", "authority_only")
PROJECTION_WORK = "work"
PROJECTION_AUTHORITY_ONLY = "authority_only"

INTENT_RE = re.compile(r"^(SRC-\d+)$")

# Requirement clause classes (agent-normalized, recorded durably).
CLAUSE_CLASSES = (
    "requirement",
    "invariant",
    "non-goal",
    "acceptance-criterion",
    "context",
    "example",
    "rationale",
    "open-question",
)

# Dispositions (terminal = enough evidence to close the source).
HISTORY_LOST_DISPOSITION = "HISTORY_LOST"
NON_PASS_TERMINAL_DISPOSITIONS = frozenset({HISTORY_LOST_DISPOSITION})
TERMINAL_DISPOSITIONS = {
    "IMPLEMENTED",
    "VERIFIED",
    "REJECTED",
    "DUPLICATE",
    "SUPERSEDED",
    "NOT_APPLICABLE",
    "UNAVAILABLE_ENVIRONMENT",
}
USER_SETTABLE_DISPOSITIONS = TERMINAL_DISPOSITIONS | {"BLOCKED", "DEFERRED", "UNKNOWN"}
ALL_DISPOSITIONS = USER_SETTABLE_DISPOSITIONS | set(NON_PASS_TERMINAL_DISPOSITIONS)
ACTIONABLE_CLASSES = {
    "requirement",
    "invariant",
    "non-goal",
    "acceptance-criterion",
    "open-question",
}

SCHEMA_VERSION = 1
INDEX_FIELDS = ("schema_version", "next_id", "active", "tombstones")


def capture_worthy(body: str, *, source_kind: str | None = None, explicit: bool = False) -> dict:
    """Bounded intake classification; length alone can never force capture."""
    if explicit:
        return {"capture_required": True, "reason": "explicit"}
    if source_kind in set(SOURCE_KINDS) - {"user_instruction"}:
        return {"capture_required": True, "reason": f"source_kind:{source_kind}"}
    text = body if isinstance(body, str) else ""
    heading = bool(
        re.search(
            r"(?im)^\s*(?:#{1,6}\s*)?(?:audit|mission|implementation mission|"
            r"implementation handoff|"
            r"review handoff|requirements?|acceptance criteria|specification)\b",
            text,
        )
    )
    sections = len(re.findall(r"(?m)^\s*(?:#{1,6}\s+|\d+[.)]\s+)", text))
    conditions = len(
        re.findall(
            r"(?i)\b(?:must|must not|required|expected|acceptance|invariant|"
            r"do not|never|always|verify|test)\b",
            text,
        )
    )
    required = heading and sections >= 2 and conditions >= 3
    return {
        "capture_required": required,
        "reason": "recognized-high-information-workflow" if required else "ordinary-input",
        "signals": {"heading": heading, "sections": sections, "conditions": conditions},
    }


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _utc() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _agent_for_intake(root: Path | None = None) -> str:
    """The acting seat recorded in the current project STATE, or the default.

    Used to bind journaled source mutations (CORE-001) to the same agent the
    rest of the protocol attributes them to. Never raises: an unreadable or
    malformed STATE is not a reason to refuse a source transaction.
    """
    try:
        from .state import parse_state

        state_path = (root or Path(".")).resolve() / ".saipen" / "STATE.md"
        if state_path.is_file():
            state = parse_state(state_path.read_text(encoding="utf-8-sig"))
            agent = state.get("agent")
            if agent:
                return agent
    except Exception:
        pass
    return "saipen-autonomous"


def _json_bytes(value: dict) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _looks_sensitive(text: str) -> bool:
    """Conservative metadata signal; never redacts or echoes the source."""
    return bool(
        re.search(
            r"(?im)\b(?:api[_-]?key|access[_-]?token|token|password|secret)"
            r"\b[ \t]*[:=][ \t]*(?!<redacted>|\*{3})\S+",
            text,
        )
    )


_CREDENTIAL_ASSIGNMENT_RE = re.compile(
    r"(?im)(\b(?:api[_-]?key|access[_-]?token|token|password|secret)\b[ \t]*[:=][ \t]*)\S+"
)


def _redact_text(text: str) -> str:
    """Mask credential-looking assignments in a body for DISPLAY/EXPORT only.

    CORE-001: this is a derived, explicitly non-authoritative view. Two
    byte-distinct sources mask to identical text (`token = A` and `token = B`
    both become `token = <redacted>`), so anything hashed or deduplicated over
    this value is not source identity. Only `capture` writes canonical bytes,
    and it never calls this function.
    """
    masked = codec.redact_credentials(text)
    return _CREDENTIAL_ASSIGNMENT_RE.sub(r"\1<redacted>", masked)


def _redacted_derivative(text: str) -> tuple[str, dict]:
    """Build an explicitly NON-authoritative masked copy of an exact body."""
    masked = _redact_text(text)
    return masked, {
        "applied": masked != text,
        "authoritative": False,
        "original_sha256": _sha256(text),
        "sanitized_sha256": _sha256(masked),
    }


def _source_authority(meta: dict) -> dict:
    """Project how a receipt's stored bytes relate to the original source.

    A receipt captured before CORE-001 stored a redacted DERIVATIVE as its
    body. Its `original_sha256` is then a fact about bytes that exist nowhere
    -- a digest over a body that was discarded -- not a recoverable copy. This
    projection states that instead of letting a caller silently treat the
    derivative as authority.
    """
    digest = meta.get("source_sha256")
    redaction = meta.get("redaction")
    applied = isinstance(redaction, dict) and redaction.get("applied") is True
    if applied:
        return {
            "mode": "redacted-derivative",
            "original_available": False,
            "body_sha256": digest,
            "original_sha256": redaction.get("original_sha256"),
            "note": (
                "stored bytes are a redacted derivative; the original body was "
                "not retained and cannot be reconstructed from original_sha256"
            ),
        }
    return {
        "mode": "exact",
        "original_available": True,
        "body_sha256": digest,
        "original_sha256": digest,
    }


def _exact_authority_record(digest: str) -> tuple[dict, dict]:
    """Redaction + authority records for a capture that stored exact bytes.

    Nothing was masked, so the "sanitized" digest deliberately coincides with
    the canonical digest: it asserts `redact(body) == body`, which the release
    gate re-checks, rather than claiming a second body exists.
    """
    redaction = {
        "applied": False,
        "authoritative": False,
        "original_sha256": digest,
        "sanitized_sha256": digest,
    }
    authority = {
        "mode": "exact",
        "original_available": True,
        "body_sha256": digest,
    }
    return redaction, authority


def _link_or_reparse(info) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _is_link_or_reparse(path: Path) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return _link_or_reparse(info)


def _safe_path(root: Path, rel: str, *, expect_file: bool = False) -> Path:
    """Resolve one project-owned intake path without following hostile nodes.

    One `lstat` per existing ancestor decides existence, link/reparse topology
    and directory-ness together. The former `exists()` + `lstat` + `is_dir()`
    triple asked the filesystem the same question three times on every read,
    which dominated the ownership-safe read on a memory tree with thousands of
    receipts."""
    path = owned_target_path(root, rel, kind="source-receipt")
    current = root
    for part in Path(rel).parts[:-1]:
        current = current / part
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            break
        except OSError as exc:
            raise ValueError(f"unreadable source-receipt container: {current}: {exc}") from exc
        if _link_or_reparse(info) or not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"unsafe source-receipt container: {current}")
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return path
    except OSError as exc:
        raise ValueError(f"unreadable source-receipt node: {path}: {exc}") from exc
    if _link_or_reparse(info) or (expect_file and not stat.S_ISREG(info.st_mode)):
        raise ValueError(f"unsafe source-receipt node: {path}")
    return path


# Bounded ownership-safe read caps for every intake authority file. These are
# generous safety ceilings (far above any legitimate receipt) so a hostile or
# corrupted authority can never force an unbounded descriptor read.
_INDEX_MAX = 4 * 1024 * 1024
_META_MAX = 1024 * 1024
_LEDGER_MAX = 8 * 1024 * 1024
_BODY_MAX = 64 * 1024 * 1024
_BOARD_MAX = 8 * 1024 * 1024


def _read_owned_file(
    root: Path, rel: str, *, kind: str = "source authority", max_bytes: int
) -> bytes:
    """Bounded ownership-safe read of ONE project-owned authority file.

    This is the single reader every intake READ path routes through (CORE-002):
    index, active metadata/body, Contract, coverage, tombstones, archive
    metadata/body, and the BOARD state consulted by intake.

    ``_safe_path`` proves every existing ancestor AND the final node with
    no-follow lstat (refuses symlink/junction/reparse/non-regular topology and
    any escape from the project root); ``prove_owned_regular`` re-witnesses the
    exact final node; ``read_bound_regular_bytes`` reads through a descriptor
    bound to that exact node, closing the lstat/open race and refusing any
    pivot or oversized authority.

    Raises ``FileNotFoundError`` when absent and ``ValueError`` (or its
    ``InvalidIdError`` subclass) on any unsafe/racing/oversized topology.
    """
    path = _safe_path(root, rel, expect_file=True)
    expected = prove_owned_regular(path, kind=kind)
    return read_bound_regular_bytes(path, expected, max_bytes=max_bytes)


def _valid_receipt_id(receipt_id: str) -> bool:
    return bool(INTENT_RE.fullmatch(receipt_id))


def _invalid_receipt_id(receipt_id: str) -> dict:
    return {"ok": False, "code": "INVALID_ID", "detail": receipt_id}


def _index_path(root: Path) -> Path:
    return root / ".saipen" / "intake" / "index.json"


def _active_dir(root: Path) -> Path:
    return root / ".saipen" / "intake" / "active"


def _coverage_dir(root: Path) -> Path:
    return root / ".saipen" / "intake" / "coverage"


def _tombstone_dir(root: Path) -> Path:
    return root / ".saipen" / "intake" / "tombstones"


def _archive_dir(root: Path) -> Path:
    return root / ".saipen" / "archive" / "source"


def _contract_dir(root: Path) -> Path:
    return root / ".saipen" / "intake" / "contracts"


_DISTRIBUTION_SCHEMA_VERSION = 1
_DISTRIBUTION_REASON_RE = re.compile(r"[A-Z][A-Z0-9_-]{0,63}")


def _read_distribution_record(root: Path, receipt_id: str) -> dict | None:
    """Read the canonical distribution overlay for one receipt.

    Record absence preserves the pre-T-1400 state: the receipt body remains in
    its ordinary active/archive location and is distributable.  Once a record
    exists, quarantine is monotonic; no operation removes or downgrades it.
    """
    if not _valid_receipt_id(receipt_id):
        raise ValueError(f"invalid source receipt id: {receipt_id!r}")
    rel = distribution_record_rel(receipt_id)
    try:
        raw = _read_owned_file(
            root, rel, kind="source distribution record", max_bytes=_META_MAX
        )
    except FileNotFoundError:
        return None
    try:
        record = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"malformed distribution record {receipt_id}: {exc}") from exc
    expected_body = quarantine_body_rel(receipt_id)
    if not isinstance(record, dict):
        raise ValueError(f"malformed distribution record {receipt_id}: root is not an object")
    if (
        record.get("schema_version") != _DISTRIBUTION_SCHEMA_VERSION
        or record.get("receipt_id") != receipt_id
        or record.get("state") != QUARANTINED
        or record.get("body_ref") != expected_body
        or not isinstance(record.get("source_sha256"), str)
        or not re.fullmatch(r"[0-9a-f]{64}", record["source_sha256"])
        or not isinstance(record.get("quarantined_at"), str)
        or not record["quarantined_at"]
        or not isinstance(record.get("reason"), str)
        or not _DISTRIBUTION_REASON_RE.fullmatch(record["reason"])
    ):
        raise ValueError(f"distribution record {receipt_id} identity/state drift")
    return record


def _write_distribution_record(root: Path, receipt_id: str, record: dict) -> None:
    path = _safe_path(root, distribution_record_rel(receipt_id), expect_file=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(path, _json_bytes(record), ownership_root=root)


def _protected_body_exists(root: Path, receipt_id: str) -> bool:
    try:
        _read_owned_file(
            root,
            quarantine_body_rel(receipt_id),
            kind="quarantined source body",
            max_bytes=_BODY_MAX,
        )
    except FileNotFoundError:
        return False
    return True


def _distribution_projection(root: Path, receipt_id: str, digest: str) -> dict:
    """Return trusted distribution state bound to canonical content identity."""
    record = _read_distribution_record(root, receipt_id)
    if record is None:
        if _protected_body_exists(root, receipt_id):
            raise ValueError(
                f"quarantined body {receipt_id} lacks its distribution record"
            )
        return {
            "state": DISTRIBUTABLE,
            "receipt_id": receipt_id,
            "source_sha256": digest,
        }
    if record["source_sha256"] != digest:
        raise ValueError(f"distribution record {receipt_id} digest drift")
    return dict(record)


def _canonical_body_rel(root: Path, receipt_id: str, digest: str, location: str) -> str:
    distribution = _distribution_projection(root, receipt_id, digest)
    if distribution["state"] == QUARANTINED:
        return distribution["body_ref"]
    if location == "active":
        return f".saipen/intake/active/{receipt_id}.md"
    return f".saipen/archive/source/{receipt_id}.md"


def _archive_ref_matches(reference: object, receipt_id: str, current_ref: str) -> bool:
    """A later quarantine preserves the immutable reference recorded at closure.

    The caller resolves current_ref through the digest-bound distribution
    overlay first. Only that reference or the original archive location is
    legal; the body itself is still read and verified at current_ref.
    """
    return reference in (current_ref, f".saipen/archive/source/{receipt_id}.md")


def _read_index(root: Path) -> dict:
    try:
        raw = _read_owned_file(
            root, ".saipen/intake/index.json", kind="source intake index", max_bytes=_INDEX_MAX
        )
    except FileNotFoundError:
        return {"active": {}, "tombstones": {}, "next_id": 1}
    try:
        doc = json.loads(raw.decode("utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"malformed source intake index: {exc}") from exc
    return _decode_index(doc)


def _decode_index(doc: object) -> dict:
    """Decode the persisted intake index once, fail-closed.

    The index is discoverability authority.  A mutator must never turn a
    damaged index into a new empty one: doing so silently strands receipts or
    erases tombstone history.  Validation and every mutator therefore share
    this decoder instead of each inventing a weaker shape check.
    """
    if not isinstance(doc, dict):
        raise ValueError("source intake index corrupt: root is not an object")
    schema = doc.get("schema_version", SCHEMA_VERSION)
    if not isinstance(schema, int) or isinstance(schema, bool) or schema != SCHEMA_VERSION:
        raise ValueError(f"source intake index corrupt: invalid schema_version {schema!r}")
    next_id = doc.get("next_id")
    if not isinstance(next_id, int) or isinstance(next_id, bool) or next_id < 1:
        raise ValueError("source intake index corrupt: next_id must be a positive integer")
    decoded = dict(doc)
    for field in ("active", "tombstones"):
        value = doc.get(field)
        if not isinstance(value, dict):
            raise ValueError(f"source intake index corrupt: {field} is not an object")
        checked: dict[str, dict] = {}
        for receipt_id, entry in value.items():
            if not isinstance(receipt_id, str) or not _valid_receipt_id(receipt_id):
                raise ValueError(f"source intake index corrupt: invalid {field} id {receipt_id!r}")
            if not isinstance(entry, dict):
                raise ValueError(
                    f"source intake index corrupt: {field} entry {receipt_id} is not an object"
                )
            if field == "active":
                digest = entry.get("source_sha256")
                if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                    raise ValueError(
                        f"source intake index corrupt: active entry {receipt_id} has invalid digest"
                    )
                linked = entry.get("linked_work")
                if linked is not None and (
                    not isinstance(linked, str) or not re.fullmatch(r"T-\d+", linked)
                ):
                    raise ValueError(
                        "source intake index corrupt: active entry "
                        f"{receipt_id} has invalid linked_work"
                    )
            else:
                digest = entry.get("source_sha256")
                if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                    raise ValueError(
                        f"source intake index corrupt: tombstone {receipt_id} has invalid digest"
                    )
                # A tombstone is terminal, not necessarily SUCCESSFUL. CLOSED
                # means "implemented and proven"; INVALID means the Work never
                # belonged to this project at all and was RETIRED with operator
                # authority (`retirement.py`). Refusing the second shape here
                # would force a retirement to masquerade as a closure, which is
                # the exact fabrication the retirement path exists to remove.
                from .retirement import is_retired_tombstone

                if (
                    entry.get("status") != CLOSED_STATUS
                    and not is_retired_tombstone(entry)
                    and not is_body_lost_tombstone(entry)
                    and not is_work_lost_tombstone(entry)
                ):
                    raise ValueError(
                        f"source intake index corrupt: tombstone {receipt_id} is neither "
                        f"CLOSED, retired (INVALID), SOURCE_BODY_LOST, nor SOURCE_WORK_LOST"
                    )
            checked[receipt_id] = entry
        decoded[field] = checked
    overlap = set(decoded["active"]) & set(decoded["tombstones"])
    if overlap:
        raise ValueError(
            "source intake index corrupt: receipt appears active and tombstoned: "
            + ", ".join(sorted(overlap))
        )
    highest = max(
        (int(receipt_id.split("-", 1)[1]) for group in (decoded["active"], decoded["tombstones"])
         for receipt_id in group),
        default=0,
    )
    if next_id <= highest:
        raise ValueError(
            f"source intake index corrupt: next_id {next_id} does not follow receipt ids"
        )
    decoded["next_id"] = next_id
    decoded["schema_version"] = schema
    return decoded


def _write_index(root: Path, index: dict) -> None:
    index["schema_version"] = SCHEMA_VERSION
    path = _safe_path(root, ".saipen/intake/index.json", expect_file=True)
    _atomic_write(path, _json_bytes(index), ownership_root=root)


def _read_meta(root: Path, receipt_id: str) -> dict | None:
    if not _valid_receipt_id(receipt_id):
        raise ValueError(f"invalid source receipt id: {receipt_id!r}")
    rel = f".saipen/intake/active/{receipt_id}.meta.json"
    try:
        raw = _read_owned_file(root, rel, kind="source receipt metadata", max_bytes=_META_MAX)
    except FileNotFoundError:
        return None
    try:
        doc = json.loads(raw.decode("utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"malformed source metadata {receipt_id}: {exc}") from exc
    if not isinstance(doc, dict):
        raise ValueError(f"malformed source metadata {receipt_id}: root is not an object")
    return doc


def _write_meta(root: Path, receipt_id: str, meta: dict) -> None:
    path = _safe_path(root, f".saipen/intake/active/{receipt_id}.meta.json", expect_file=True)
    _atomic_write(path, _json_bytes(meta), ownership_root=root)


def _read_archived_meta(root: Path, receipt_id: str) -> dict | None:
    rel = f".saipen/archive/source/{receipt_id}.meta.json"
    try:
        raw = _read_owned_file(
            root, rel, kind="source archive metadata", max_bytes=_META_MAX
        )
    except FileNotFoundError:
        return None
    try:
        value = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"malformed archived metadata {receipt_id}: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"malformed archived metadata {receipt_id}: root is not an object")
    return value


def _write_body(root: Path, receipt_id: str, body: str) -> None:
    path = _safe_path(root, f".saipen/intake/active/{receipt_id}.md", expect_file=True)
    if path.exists():
        raise ValueError(f"immutable source body already exists: {receipt_id}")
    _atomic_write(path, body.encode("utf-8"), ownership_root=root)


def _coverage_path(root: Path, receipt_id: str) -> Path:
    if not _valid_receipt_id(receipt_id):
        raise ValueError(f"invalid source receipt id: {receipt_id!r}")
    return _coverage_dir(root) / f"{receipt_id}.json"


def _read_coverage(root: Path, receipt_id: str) -> dict:
    rel = f".saipen/intake/coverage/{receipt_id}.json"
    try:
        raw = _read_owned_file(root, rel, kind="source coverage ledger", max_bytes=_LEDGER_MAX)
    except FileNotFoundError:
        return {"requirements": {}}
    try:
        doc = json.loads(raw.decode("utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"malformed source coverage {receipt_id}: {exc}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("requirements"), dict):
        raise ValueError(f"malformed source coverage {receipt_id}: requirements is not an object")
    return doc


def _write_coverage(root: Path, receipt_id: str, ledger: dict) -> None:
    path = _safe_path(root, f".saipen/intake/coverage/{receipt_id}.json", expect_file=True)
    _atomic_write(path, _json_bytes(ledger), ownership_root=root)


def _contract_path(root: Path, receipt_id: str) -> Path:
    if not _valid_receipt_id(receipt_id):
        raise ValueError(f"invalid source receipt id: {receipt_id!r}")
    return _contract_dir(root) / f"{receipt_id}.json"


def _read_contract(root: Path, receipt_id: str) -> dict | None:
    rel = f".saipen/intake/contracts/{receipt_id}.json"
    try:
        raw = _read_owned_file(root, rel, kind="source Work Contract", max_bytes=_LEDGER_MAX)
    except FileNotFoundError:
        return None
    try:
        value = json.loads(raw.decode("utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"malformed source Work Contract {receipt_id}: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"malformed source Work Contract {receipt_id}: root is not an object")
    return value


def _write_contract(root: Path, receipt_id: str, contract: dict) -> None:
    path = _safe_path(root, f".saipen/intake/contracts/{receipt_id}.json", expect_file=True)
    _atomic_write(path, _json_bytes(contract), ownership_root=root)


def _write_contract_revision(root: Path, receipt_id: str, contract: dict) -> None:
    revision = int(contract.get("interpretation_revision", 0))
    path = _safe_path(
        root,
        f".saipen/intake/contracts/{receipt_id}.r{revision:03d}.json",
        expect_file=True,
    )
    if path.exists():
        raise ValueError(f"contract revision already exists: {receipt_id} r{revision}")
    _atomic_write(path, _json_bytes(contract), ownership_root=root)


def _write_tombstone(root: Path, receipt_id: str, tombstone: dict) -> None:
    path = _safe_path(root, f".saipen/intake/tombstones/{receipt_id}.json", expect_file=True)
    _atomic_write(path, _json_bytes(tombstone), ownership_root=root)


def _strip_source_receipts_pseudo_link(ticket: dict) -> str | None:
    """Cleaned `verify` value with an embedded `source_receipts:` pseudo-link
    removed, or None when the value carries none (T-1316 authorized repair).

    A pseudo-link (`verify: ... ; source_receipts: SRC-027`) is malformed
    structured state: the parser rejects it, validation refuses the record,
    and nothing may silently normalize it ON READ. The ONE permitted writer
    is the authorized source-linkage projection below -- the same canonical
    operation that binds the receipt properly. The pseudo-marker is stripped
    only when it names the exact receipt being linked, so this can never
    launder an unrelated or fabricated reference.
    """
    verify = str((ticket.get("fields") or {}).get("verify") or "")
    pattern = re.compile(
        r"\s*[;,]?\s*source_receipts:\s*(?P<ids>[A-Za-z0-9][A-Za-z0-9, \\-]*)"
    )
    match = pattern.search(verify)
    if not match:
        return None
    named = {part.strip() for part in match.group("ids").split(",") if part.strip()}
    if match.group("ids").strip() not in named:
        return None
    cleaned = verify[: match.start()] + verify[match.end() :]
    cleaned = cleaned.rstrip(" ;,") + (" " if verify[: match.start()].rstrip() else "")
    return cleaned.strip()


def _board_link_proposal(root: Path, work: str, receipt_id: str, *, op_id: str) -> dict:
    """PROPOSE the canonical BOARD receipt projection (read-only).

    T-1326 P1 (intake half-commit): the projection is computed -- including the
    shared resulting-row compaction -- BEFORE anything is written. The previous
    implementation wrote the durable metadata `linked_work` and the intake index
    link first and only then discovered that the BOARD row could not accept the
    receipt (`BOARD_RECORD_OVERSIZE`), leaving three authorities in disagreement:
    durable state said linked, BOARD said nothing.

    Returns the complete commit set for `_commit_source_link`, or a refusal that
    writes nothing at all.
    """
    from . import codec
    from .board import parse_board, set_ticket_field
    from .board_compaction import MAX_LIVE_RECORD_CHARS, prepare_existing, prepare_expanded

    path = _safe_path(root, ".saipen/BOARD.md", expect_file=True)
    try:
        raw = _read_owned_file(
            root, ".saipen/BOARD.md", kind="source BOARD authority", max_bytes=_BOARD_MAX
        )
        document = codec.read_document(path, raw=raw)
    except (OSError, ValueError) as exc:
        return {"ok": False, "code": "ORPHAN_RECEIPT", "detail": str(exc)}
    board_text = document.text_norm

    def project(text: str) -> tuple[str, bool]:
        board = parse_board(text)
        ticket = board.get("tickets", {}).get(work)
        if not ticket:
            raise KeyError(f"source durable but linked Work {work} is missing")
        existing = [
            value.strip()
            for value in str(ticket.get("fields", {}).get("source_receipts") or "").split(",")
            if value.strip()
        ]
        # Authorized normalization (T-1316): the projection that binds receipt_id
        # is also the only writer allowed to remove the matching pseudo-link from
        # `verify` -- read-side normalization stays forbidden. The ORIGINAL raw
        # line stays the replace anchor; only the replacement carries the strip.
        original_raw = ticket["raw"]
        cleaned_verify = _strip_source_receipts_pseudo_link(ticket)
        already_linked = receipt_id in existing
        if already_linked and cleaned_verify is None:
            return text, True
        if not already_linked:
            existing.append(receipt_id)
        # The size ceiling is lifted for the PROPOSED mutation only: phase 3
        # externalizes an oversized result losslessly in this SAME journaled
        # transaction. The record boundary (never a second physical ticket) is
        # still enforced by `set_ticket_field` itself.
        if cleaned_verify is not None:
            replacement = set_ticket_field(
                original_raw, "verify", cleaned_verify, enforce_cap=False
            )
        else:
            replacement = original_raw
        replacement = set_ticket_field(
            replacement, "source_receipts", ",".join(existing), enforce_cap=False
        )
        updated = text.replace(original_raw, replacement, 1)
        if updated == text:
            raise KeyError(f"could not project {receipt_id} onto BOARD {work}")
        return updated, False

    targets: list = []
    try:
        # Phase 1: a readable but oversized historical row is compacted FIRST, so
        # the projection edits a legal record. Phase 2: the mutation itself is
        # run with the cap lifted. Phase 3: a row the projection left oversized
        # (the near-cap reproduction) is externalized LOSSLESSLY in the same
        # transaction instead of refusing the receipt.
        compacted = prepare_existing(
            root,
            board_text,
            [work],
            op_id=op_id,
            event_id=None,
            reason="existing oversized BOARD record requires canonical source receipt link",
        )
        targets.extend(compacted.targets)
        proposed, already_linked = project(compacted.board_text)
        if already_linked and not compacted.targets:
            return {"ok": True, "already_linked": True, "board_text": proposed, "targets": []}
        grown = prepare_expanded(
            root,
            proposed,
            [work],
            op_id=op_id,
            event_id=None,
            reason="source receipt link grew the BOARD record past the live cap",
        )
        targets.extend(grown.targets)
    except KeyError as exc:
        return {"ok": False, "code": "ORPHAN_RECEIPT", "detail": str(exc.args[0])}
    except ValueError as exc:
        # Covers the compaction refusal for machine truth that cannot fit: the
        # exact receipt token is never truncated, and nothing is linked.
        return {
            "ok": False,
            "code": (
                "BOARD_RECORD_OVERSIZE"
                if "oversize" in str(exc).lower()
                else "VALIDATION_FAILED"
            ),
            "detail": str(exc),
        }
    return {
        "ok": True,
        "already_linked": False,
        "board_text": grown.board_text,
        "targets": targets,
        "oversize_limit": MAX_LIVE_RECORD_CHARS,
    }


def _link_undo(root: Path, rel: str) -> tuple[str, bytes | None]:
    """Snapshot one path before the linkage transaction can overwrite it.

    `None` means the path does not exist yet, so its undo is a delete. A
    rollback that cannot express "this did not exist" leaves a half-committed
    transaction behind, which is what the newly-created half of a commit set
    needs. The plan targets carry only a `before_hash`, which proves what a
    path WAS but cannot put it back.
    """
    path = _safe_path(root, rel)
    if path.is_file() and not _is_link_or_reparse(path):
        return rel, path.read_bytes()
    return rel, None


def _run_link_undo(root: Path, undo: list[tuple[str, bytes | None]]) -> None:
    for rel, content in reversed(undo):
        path = _safe_path(root, rel)
        if content is None:
            with contextlib.suppress(OSError, ValueError):
                path.unlink()
        else:
            _atomic_write(path, content, ownership_root=root)


def _commit_source_link(root: Path, work: str, receipt_id: str, *, op_id: str) -> dict:
    """ONE linkage transaction: metadata + index + BOARD (or none of them).

    Commit order is BOARD first (its projection carries the only operator-visible
    truth and it is the step that can fail), then the durable metadata and the
    intake index. If ANY durable write fails, EVERY authority this transaction
    touched is rolled back -- the BOARD projection, the compaction detail files
    it externalized, the receipt metadata and the intake index -- so every
    failure leaves all of them agreeing that the source is NOT linked, which is
    exactly what a retry needs to converge from. Restoring BOARD alone left the
    detail files and the durable metadata describing a link nobody committed,
    and `intake.validate_project` then reported an active receipt whose linkage
    was missing from BOARD.
    """
    proposal = _board_link_proposal(root, work, receipt_id, op_id=op_id)
    if not proposal.get("ok"):
        return {
            "ok": False,
            "code": proposal.get("code", "ORPHAN_RECEIPT"),
            "detail": proposal.get("detail"),
            "linked_work": None,
        }
    if proposal.get("already_linked") and not proposal.get("targets"):
        linked = _relink_authorities(root, work, receipt_id)
        return {
            "ok": bool(linked.get("ok")),
            "code": "SOURCE_LINKED" if linked.get("ok") else "ORPHAN_RECEIPT",
            "linked_work": work if linked.get("ok") else None,
            "detail": linked.get("detail"),
        }
    path = _safe_path(root, ".saipen/BOARD.md", expect_file=True)
    before = _read_owned_file(
        root, ".saipen/BOARD.md", kind="source BOARD authority", max_bytes=_BOARD_MAX
    )
    board_written = False
    undo: list[tuple[str, bytes | None]] = [_link_undo(root, ".saipen/BOARD.md")]
    try:
        from . import codec

        document = codec.read_document(path, raw=before)
        for target in proposal["targets"]:
            owned_target_path(root, target.path, kind="source BOARD compaction detail")
            undo.append(_link_undo(root, target.path))
            _atomic_write(root / target.path, target.content, ownership_root=root)
        _atomic_write(path, document.encode(proposal["board_text"]), ownership_root=root)
        board_written = True
        # `_relink_authorities` writes the metadata and THEN the index, so a
        # failure between them is the exact split this rollback has to cover.
        undo.append(_link_undo(root, f".saipen/intake/active/{receipt_id}.meta.json"))
        undo.append(_link_undo(root, ".saipen/intake/index.json"))
        linked = _relink_authorities(root, work, receipt_id)
        if not linked.get("ok"):
            raise OSError(str(linked.get("detail") or "durable linkage refused"))
    except (OSError, ValueError) as exc:
        if board_written:
            # pragma: no cover - rollback is best effort
            with contextlib.suppress(OSError, ValueError):
                _run_link_undo(root, undo)
        return {
            "ok": False,
            "code": "ORPHAN_RECEIPT",
            "linked_work": None,
            "detail": f"source linkage transaction did not commit: {exc}",
        }
    return {"ok": True, "code": "SOURCE_LINKED", "work": work, "linked_work": work}


def linked_works(meta: dict | None) -> set[str]:
    """Every Work a receipt's durable metadata names (T-1437).

    ONE source receipt may legitimately produce several independent Work
    items. `linked_work` stays the historical PRIMARY (single-work receipts
    are byte-for-byte unchanged), and the optional `linked_works` list carries
    the remaining membership. Linkage checks consume MEMBERSHIP; the primary
    is display/back-compat only, so closing one child never rewrites the
    ownership away from its siblings.
    """
    works: set[str] = set()
    primary = str((meta or {}).get("linked_work") or "").strip()
    if primary:
        works.add(primary)
    extra = (meta or {}).get("linked_works")
    if isinstance(extra, list):
        for item in extra:
            value = str(item or "").strip()
            if value:
                works.add(value)
    return works


def is_linked_to(meta: dict | None, work: str) -> bool:
    """Is `work` a canonical member of this receipt's Work membership?"""
    return str(work or "").strip() in linked_works(meta)


def _relink_authorities(root: Path, work: str, receipt_id: str) -> dict:
    """Durably record the link in the metadata and the intake index.

    T-1437: an EMPTY primary takes the Work (single-work receipts keep their
    exact old shape); an existing DIFFERENT primary is never moved -- the Work
    joins `linked_works` instead.
    """
    try:
        meta = _read_meta(root, receipt_id)
        primary = str(meta.get("linked_work") or "").strip()
        if not primary:
            meta["linked_work"] = work
        elif primary != work:
            extra = sorted(
                {value for value in (meta.get("linked_works") or []) if str(value).strip()}
                | {work}
            )
            meta["linked_works"] = extra
        _write_meta(root, receipt_id, meta)
        index = _read_index(root)
        entry = index.setdefault("active", {}).get(receipt_id)
        if entry is None:
            return {"ok": False, "detail": f"{receipt_id} is not in the active intake index"}
        entry["linked_work"] = meta.get("linked_work")
        if meta.get("linked_works"):
            entry["linked_works"] = list(meta["linked_works"])
        _write_index(root, index)
    except (OSError, ValueError) as exc:
        return {"ok": False, "detail": str(exc)}
    return {"ok": True}


def _plan_link_work_to(root: Path | str, receipt_id: str, work: str):
    """Build a zero-write OperationPlan for `link_work_to` (T-2199).

    Plans BOARD projection (including any lossless compaction detail files),
    receipt metadata membership update, and intake index update into ONE atomic
    journaled transaction with CAS preconditions on BOARD, body, metadata, and
    index. Returns ``(OperationPlan, None)`` when work should be linked, or
    ``(None, outcome_dict)`` for an idempotent ``ALREADY_LINKED`` or refusal.
    """
    root = Path(root)
    if not _valid_receipt_id(receipt_id):
        return None, _invalid_receipt_id(receipt_id)
    work = str(work or "").strip()
    if not _WORK_ID_RE.match(work):
        return None, {
            "ok": False,
            "code": "INVALID_ID",
            "detail": f"source link needs a T-### Work id, got {work!r}",
        }
    index = _read_index(root)
    if receipt_id not in index.get("active", {}):
        return None, {
            "ok": False,
            "code": "SOURCE_RECEIPT_MISSING",
            "detail": f"{receipt_id} is not on the active intake surface",
        }
    if not _board_has_work(root, work):
        return None, {
            "ok": False,
            "code": "ORPHAN_RECEIPT",
            "detail": f"linked Work {work} is missing from BOARD",
        }
    integrity = verify_integrity(root, receipt_id)
    if not integrity.get("ok"):
        return None, integrity
    meta = _read_meta(root, receipt_id) or {}
    if work in linked_works(meta):
        return None, {
            "ok": True,
            "code": "ALREADY_LINKED",
            "receipt": receipt_id,
            "work": work,
            "linked_work": meta.get("linked_work"),
            "linked_works": sorted(linked_works(meta)),
        }

    link_op_id = (
        "source-link-"
        + hashlib.sha256(f"{receipt_id}:{work}".encode("utf-8")).hexdigest()[:16]
    )
    proposal = _board_link_proposal(root, work, receipt_id, op_id=link_op_id)
    if not proposal.get("ok"):
        return None, {
            "ok": False,
            "code": proposal.get("code", "ORPHAN_RECEIPT"),
            "detail": proposal.get("detail"),
            "linked_work": None,
        }

    updated_meta = dict(meta)
    primary = str(updated_meta.get("linked_work") or "").strip()
    if not primary:
        updated_meta["linked_work"] = work
    elif primary != work:
        extra = sorted(
            {value for value in (updated_meta.get("linked_works") or []) if str(value).strip()}
            | {work}
        )
        updated_meta["linked_works"] = extra

    updated_index = {
        **index,
        "schema_version": SCHEMA_VERSION,
        "active": {k: dict(v) for k, v in (index.get("active") or {}).items()},
    }
    entry = updated_index["active"].get(receipt_id)
    if entry is None:
        return None, {
            "ok": False,
            "code": "SOURCE_RECEIPT_MISSING",
            "detail": f"{receipt_id} is not in the active intake index",
        }
    entry["linked_work"] = updated_meta.get("linked_work")
    if updated_meta.get("linked_works"):
        entry["linked_works"] = list(updated_meta["linked_works"])

    from .journal import hash_bytes
    from .paths import project_identity as _project_identity
    from .plan import TargetPlan, build_plan

    def _before(target: Path) -> str:
        try:
            return hash_bytes(target.read_bytes())
        except FileNotFoundError:
            return ""

    targets: list[TargetPlan] = []
    preconditions: dict[str, str] = {}

    for ct in proposal["targets"]:
        owned_target_path(root, ct.path, kind="source BOARD compaction detail")
        ct_path = _safe_path(root, ct.path)
        ct_before = getattr(ct, "before_hash", None)
        if not isinstance(ct_before, str):
            ct_before = _before(ct_path)
        ct_after = getattr(ct, "after_hash", None)
        if not isinstance(ct_after, str):
            ct_after = hash_bytes(ct.content)
        targets.append(TargetPlan(ct.path, "generic", ct.content, ct_before, ct_after))
        preconditions[ct.path] = ct_before

    board_rel = ".saipen/BOARD.md"
    board_path = _safe_path(root, board_rel, expect_file=True)
    raw_board = _read_owned_file(
        root, board_rel, kind="source BOARD authority", max_bytes=_BOARD_MAX
    )
    before_board = hash_bytes(raw_board)
    preconditions[board_rel] = before_board
    if not (proposal.get("already_linked") and not proposal.get("targets")):
        document = codec.read_document(board_path, raw=raw_board)
        board_bytes = document.encode(proposal["board_text"])
        targets.append(
            TargetPlan(board_rel, "board", board_bytes, before_board, hash_bytes(board_bytes))
        )

    meta_rel = f".saipen/intake/active/{receipt_id}.meta.json"
    index_rel = ".saipen/intake/index.json"
    meta_path = _safe_path(root, meta_rel, expect_file=True)
    index_path = _safe_path(root, index_rel, expect_file=True)
    before_meta = _before(meta_path)
    before_index = _before(index_path)
    meta_bytes = _json_bytes(updated_meta)
    index_bytes = _json_bytes(updated_index)
    preconditions[meta_rel] = before_meta
    preconditions[index_rel] = before_index
    targets.append(
        TargetPlan(meta_rel, "generic", meta_bytes, before_meta, hash_bytes(meta_bytes))
    )
    targets.append(
        TargetPlan(index_rel, "generic", index_bytes, before_index, hash_bytes(index_bytes))
    )

    body_rel = f".saipen/intake/active/{receipt_id}.md"
    body_path = _safe_path(root, body_rel, expect_file=True)
    if body_path.is_file():
        preconditions[body_rel] = _before(body_path)

    semantic_request = {"receipt": receipt_id, "work": work}
    expected = {
        "ok": True,
        "code": "SOURCE_LINKED",
        "receipt": receipt_id,
        "work": work,
        "linked_work": updated_meta.get("linked_work"),
        "linked_works": sorted(linked_works(updated_meta)),
    }
    plan = build_plan(
        operation="source.link",
        agent=_agent_for_intake(root),
        project_identity=_project_identity(root),
        semantic_request=semantic_request,
        preconditions=preconditions,
        targets=targets,
        expected=expected,
        op_id=link_op_id,
        receipt_metadata=dict(semantic_request),
    )
    return plan, None


def link_work_to(root: Path | str, receipt_id: str, work: str) -> dict:
    """Canonically add ONE Work to a receipt's durable membership (T-1437; T-2199).

    Fail closed on an unknown receipt, a Work missing from BOARD, a byte
    integrity failure, or an invalid identity. Idempotent: a Work already in
    the membership returns ALREADY_LINKED with zero writes. Commits BOARD,
    compaction detail files (when needed), receipt metadata, and intake index
    together through one journaled OperationPlan under the project writer lock.
    """
    root = Path(root)
    try:
        plan, outcome = _plan_link_work_to(root, receipt_id, work)
        if outcome is not None:
            return outcome
        assert plan is not None
        from .plan import apply_plan

        committed = apply_plan(root, plan)
        if not committed.get("ok"):
            return {
                "ok": False,
                "code": committed.get("code", "ORPHAN_RECEIPT"),
                "op_id": committed.op_id,
                "receipt": receipt_id,
                "work": str(work or "").strip(),
                "detail": committed.get("message")
                or committed.get("detail", "source linkage transaction did not commit"),
            }
        after = _read_meta(root, receipt_id) or {}
        return {
            "ok": True,
            "code": "SOURCE_LINKED",
            "op_id": committed.op_id,
            "receipt": receipt_id,
            "work": str(work or "").strip(),
            "linked_work": after.get("linked_work"),
            "linked_works": sorted(linked_works(after)),
        }
    except (OSError, PermissionError, ValueError) as exc:
        return _write_refusal(exc)


def _board_work_workable(root: Path, work: str) -> bool:
    """Is `work` on the BOARD and in a workable section (TODO or DOING)?

    A rebind target must be able to carry the receipt's closure work; a DONE
    or BLOCKED row cannot, and a pruned row (the measured ZAICODE case) is not
    on the BOARD at all.
    """
    if not work:
        return False
    try:
        from .board import parse_board

        raw = _read_owned_file(
            root, ".saipen/BOARD.md", kind="source BOARD authority", max_bytes=_BOARD_MAX
        )
        board = parse_board(raw.decode("utf-8-sig"))
    except (OSError, ValueError):
        return False
    ticket = board.get("tickets", {}).get(work)
    if not isinstance(ticket, dict):
        return False
    return str(ticket.get("section") or "") in ("## TODO", "## DOING")


def _plan_rebind_work_to(
    root: Path | str,
    receipt_id: str,
    work: str,
    *,
    reason: str,
    authority: str,
):
    """Build a zero-write OperationPlan for `rebind_work_to` (T-2197).

    Validates receipt identity, authority receipt, workable BOARD target,
    receipt byte integrity, and non-noop state, then prepares exact bytes for
    both `.saipen/intake/active/<SRC>.meta.json` and `.saipen/intake/index.json`
    with read-only CAS preconditions on `.saipen/BOARD.md` and the source body.
    Returns ``(OperationPlan, None)`` or ``(None, refusal_dict)``.
    """
    root = Path(root)
    if not _valid_receipt_id(receipt_id):
        return None, _invalid_receipt_id(receipt_id)
    work = str(work or "").strip()
    reason = str(reason or "").strip()
    authority = str(authority or "").strip()
    if not _WORK_ID_RE.match(work):
        return None, {
            "ok": False,
            "code": "INVALID_ID",
            "detail": f"source rebind needs a T-### Work id, got {work!r}",
        }
    if not reason or not reason.replace("_", "").isalnum() or reason.upper() != reason:
        return None, {
            "ok": False,
            "code": "VALIDATION_FAILED",
            "detail": (
                "source rebind needs --reason CODE (one uppercase token naming "
                "why the primary moved)"
            ),
        }
    if not _valid_receipt_id(authority):
        return None, {
            "ok": False,
            "code": "INVALID_ID",
            "detail": f"source rebind needs --authority SRC-###, got {authority!r}",
        }
    index = _read_index(root)
    if receipt_id not in index.get("active", {}):
        return None, {
            "ok": False,
            "code": "SOURCE_RECEIPT_MISSING",
            "detail": f"{receipt_id} is not on the active intake surface",
        }
    if authority != receipt_id and authority not in index.get("active", {}):
        authority_meta = _read_meta(root, authority)
        if authority_meta is None:
            return None, {
                "ok": False,
                "code": "SOURCE_RECEIPT_MISSING",
                "detail": (
                    f"authority {authority} is not a receipt on this intake "
                    "surface; only a real receipt can authorize a primary move"
                ),
            }
    if not _board_work_workable(root, work):
        return None, {
            "ok": False,
            "code": "ORPHAN_RECEIPT",
            "detail": (
                f"rebind target {work} is missing from BOARD or not workable "
                "(only a TODO or DOING row can carry the receipt's Work)"
            ),
        }
    integrity = verify_integrity(root, receipt_id)
    if not integrity.get("ok"):
        return None, integrity
    meta = _read_meta(root, receipt_id) or {}
    previous = str(meta.get("linked_work") or "").strip()
    if previous == work:
        return None, {
            "ok": False,
            "code": "REBIND_NOOP",
            "detail": f"{receipt_id} already names {work} as its primary Work; refusing a no-op rebind",
            "receipt": receipt_id,
            "linked_work": previous,
            "linked_works": sorted(linked_works(meta)),
        }
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    members = sorted(
        {value for value in linked_works(meta) if value}
        | {work}
        | ({previous} if previous else set())
    )
    rebind_op_id = (
        "source-rebind-"
        + hashlib.sha256(f"{receipt_id}:{previous}:{work}:{now}".encode("utf-8")).hexdigest()[:16]
    )
    history = [item for item in (meta.get("rebinds") or []) if isinstance(item, dict)]
    history.append(
        {
            "from": previous,
            "to": work,
            "reason": reason,
            "authority": authority,
            "at": now,
            "op_id": rebind_op_id,
        }
    )
    updated_meta = dict(meta)
    updated_meta["linked_work"] = work
    updated_meta["linked_works"] = members
    updated_meta["previous_linked_work"] = previous
    updated_meta["rebinds"] = history
    updated_meta["rebound_at"] = now

    updated_index = {
        **index,
        "schema_version": SCHEMA_VERSION,
        "active": {k: dict(v) for k, v in (index.get("active") or {}).items()},
    }
    entry = updated_index["active"].get(receipt_id)
    if entry is None:
        return None, {
            "ok": False,
            "code": "SOURCE_RECEIPT_MISSING",
            "detail": f"{receipt_id} is not on the active intake surface",
        }
    entry["linked_work"] = updated_meta.get("linked_work")
    if updated_meta.get("linked_works"):
        entry["linked_works"] = list(updated_meta["linked_works"])

    from .journal import hash_bytes
    from .paths import project_identity as _project_identity
    from .plan import TargetPlan, build_plan

    meta_rel = f".saipen/intake/active/{receipt_id}.meta.json"
    index_rel = ".saipen/intake/index.json"
    meta_path = _safe_path(root, meta_rel, expect_file=True)
    index_path = _safe_path(root, index_rel, expect_file=True)
    meta_bytes = _json_bytes(updated_meta)
    index_bytes = _json_bytes(updated_index)

    def _before(target: Path) -> str:
        try:
            return hash_bytes(target.read_bytes())
        except FileNotFoundError:
            return ""

    before_meta = _before(meta_path)
    before_index = _before(index_path)
    preconditions = {
        meta_rel: before_meta,
        index_rel: before_index,
    }
    for dep_rel in (".saipen/BOARD.md", f".saipen/intake/active/{receipt_id}.md"):
        dep_path = _safe_path(root, dep_rel, expect_file=True)
        if dep_path.is_file():
            preconditions[dep_rel] = _before(dep_path)

    semantic_request = {
        "receipt": receipt_id,
        "from": previous,
        "to": work,
        "reason": reason,
        "authority": authority,
    }
    expected = {
        "ok": True,
        "code": "SOURCE_REBOUND",
        "receipt": receipt_id,
        "work": work,
        "previous_linked_work": previous,
        "linked_work": work,
        "linked_works": members,
        "rebinds": len(history),
        "reason": reason,
        "authority": authority,
    }
    plan = build_plan(
        operation="source.rebind",
        agent=_agent_for_intake(root),
        project_identity=_project_identity(root),
        semantic_request=semantic_request,
        preconditions=preconditions,
        targets=[
            TargetPlan(
                meta_rel,
                "generic",
                meta_bytes,
                before_meta,
                hash_bytes(meta_bytes),
            ),
            TargetPlan(
                index_rel,
                "generic",
                index_bytes,
                before_index,
                hash_bytes(index_bytes),
            ),
        ],
        expected=expected,
        op_id=rebind_op_id,
        receipt_metadata=dict(semantic_request),
    )
    return plan, None


def rebind_work_to(
    root: Path | str,
    receipt_id: str,
    work: str,
    *,
    reason: str,
    authority: str,
) -> dict:
    """Re-point a receipt's primary linked Work (ZAICODE audit finding C; T-2197).

    `link_work_to` (T-1437) is membership-only and never moves a primary;
    this is the separate authorized mutation for the measured case where the
    recorded primary row is gone from the BOARD and only a re-point can bring
    the receipt back to a live owner. Fail closed on an unknown receipt, a
    target missing from the BOARD or not workable, a missing authority
    receipt, an invalid reason token, or a no-op rebind; a no-op refuses
    without a trace. The transaction commits receipt metadata and the intake
    index together through a journaled OperationPlan under the project writer
    lock with CAS preconditions on BOARD, body, metadata, and index, records
    `previous_linked_work`, the reason, the authority and a UTC timestamp in a
    durable `rebinds` journal, and never rewrites clause coverage, bodies or
    the retirement state.
    """
    root = Path(root)
    try:
        plan, refusal = _plan_rebind_work_to(
            root,
            receipt_id,
            work,
            reason=reason,
            authority=authority,
        )
        if refusal is not None:
            return refusal
        assert plan is not None
        from .plan import apply_plan

        committed = apply_plan(root, plan)
        if not committed.get("ok"):
            return {
                "ok": False,
                "code": committed.get("code", "VALIDATION_FAILED"),
                "op_id": committed.op_id,
                "receipt": receipt_id,
                "work": str(work or "").strip(),
                "detail": committed.get("message")
                or committed.get("detail", "plan apply failed"),
            }
        after = _read_meta(root, receipt_id) or {}
        history = [item for item in (after.get("rebinds") or []) if isinstance(item, dict)]
        return {
            "ok": True,
            "code": "SOURCE_REBOUND",
            "op_id": committed.op_id,
            "receipt": receipt_id,
            "work": str(work or "").strip(),
            "previous_linked_work": plan.expected.get("previous_linked_work", ""),
            "linked_work": after.get("linked_work"),
            "linked_works": sorted(linked_works(after)),
            "rebinds": len(history),
            "reason": str(reason or "").strip(),
            "authority": str(authority or "").strip(),
        }
    except (OSError, PermissionError, ValueError) as exc:
        return _write_refusal(exc)


def _board_source_links(root: Path) -> dict[str, set[str]]:
    """Return the reverse BOARD projection: Work -> durable receipt IDs."""
    from . import codec
    from .board import parse_board

    raw = _read_owned_file(
        root, ".saipen/BOARD.md", kind="source BOARD authority", max_bytes=_BOARD_MAX
    )
    document = codec.read_document(root / ".saipen" / "BOARD.md", raw=raw)
    board = parse_board(document.text_norm)
    if board.get("errors"):
        raise ValueError("BOARD parse error: " + "; ".join(board["errors"][:3]))
    result: dict[str, set[str]] = {}
    for work, ticket in board.get("tickets", {}).items():
        values = {
            value.strip()
            for value in str(ticket.get("fields", {}).get("source_receipts") or "").split(",")
            if value.strip()
        }
        if values:
            result[work] = values
    return result


def _board_has_work(root: Path, work: str) -> bool:
    """Canonical BOARD authority check (CORE-004): does `work` exist?

    Only this canonical projection may authorize a durable Work linkage.
    Reads through the bounded ownership-safe reader and never through a raw
    pathname, so a hostile/racing BOARD is refused rather than consulted.
    """
    if not work:
        return False
    try:
        from .board import parse_board

        raw = _read_owned_file(
            root, ".saipen/BOARD.md", kind="source BOARD authority", max_bytes=_BOARD_MAX
        )
        board = parse_board(raw.decode("utf-8-sig"))
    except (OSError, ValueError):
        return False
    return work in board.get("tickets", {})


def _amends_resolvable(root: Path, amends: str) -> bool:
    """CORE-004: an `amends` target must name an existing receipt identity
    across the active OR tombstone history before it is made authoritative.
    A dangling amendment reference is never committed to durable metadata."""
    if not _valid_receipt_id(amends):
        return False
    index = _read_index(root)
    if amends in index.get("active", {}):
        return True
    return amends in index.get("tombstones", {})


# T-1299 (AUDAPACK T-170, SRC-034): the semantic identity of a Contract is
# exactly these fields. `derived_at` is NON-SEMANTIC derivation metadata --
# a settled close refuses on it only as unknown-field noise, never as
# content. Every other canonical field is semantic; a field outside both
# sets is a schema violation and fails closed rather than being silently
# ignored (a nested semantic field must never become invisible because a
# name looks timestamp-like).
_CONTRACT_SEMANTIC_FIELDS = (
    "schema_version",
    "derived_from",
    "source_sha256",
    "interpretation_revision",
    "clauses",
)
_CONTRACT_NON_SEMANTIC_FIELDS = ("derived_at",)
_CONTRACT_KNOWN_FIELDS = frozenset(_CONTRACT_SEMANTIC_FIELDS + _CONTRACT_NON_SEMANTIC_FIELDS)


def _contract_semantics_equal(current: object, revision: object) -> bool:
    """One canonical semantic Contract comparator (T-1299).

    True only when both documents are Contract objects carrying exactly the
    known field set and every semantic field agrees byte-for-byte. Unknown
    extra fields refuse (schema violation), and ONLY `derived_at` may differ.
    """
    if not isinstance(current, dict) or not isinstance(revision, dict):
        return False
    if set(current) - _CONTRACT_KNOWN_FIELDS or set(revision) - _CONTRACT_KNOWN_FIELDS:
        return False
    return all(
        current.get(field) == revision.get(field) for field in _CONTRACT_SEMANTIC_FIELDS
    )


def _contract_revision_integrity(root: Path, receipt_id: str, contract: dict) -> None:
    """Validate the owned contiguous contract revision chain (W2-004).

    Revisions may live under the active contract directory (.saipen/intake/contracts)
    or the archive (.saipen/archive/source) when an interrupted close moved
    some targets. The chain is valid when the union of owned regular revision
    files exactly matches the contiguous set r001..rN and every revision
    carries matching receipt/derived_from/source_sha256/schema_version/
    interpretation_revision identity.
    """
    revision = contract.get("interpretation_revision", 0)
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 0:
        raise ValueError(f"source {receipt_id} has invalid interpretation revision")
    expected = set(range(1, revision + 1))
    active_dir = _contract_dir(root)
    archive_dir = _archive_dir(root)
    found: dict[int, Path] = {}
    for directory in (active_dir, archive_dir):
        if not directory.is_dir() or _is_link_or_reparse(directory):
            continue
        for path in directory.glob(f"{receipt_id}.r*.json"):
            match = re.fullmatch(rf"{re.escape(receipt_id)}\.r(\d+)\.json", path.name)
            if not match:
                raise ValueError(
                    f"source {receipt_id} has invalid contract revision file {path.name}"
                )
            number = int(match.group(1))
            if not path.is_file() or _is_link_or_reparse(path):
                raise ValueError(
                    f"source {receipt_id} revision r{number:03d} is a symlink/reparse"
                )
            if number in found:
                raise ValueError(
                    f"source {receipt_id} has duplicate revision r{number:03d}"
                )
            found[number] = path
    if set(found) != expected:
        raise ValueError(
            f"source {receipt_id} contract revision chain is not contiguous: "
            f"expected {sorted(expected)}, found {sorted(found)}"
        )
    for number in sorted(expected):
        path = found[number]
        rel = path.relative_to(root).as_posix()
        raw = _read_owned_file(
            root,
            rel,
            kind="source Contract revision",
            max_bytes=_LEDGER_MAX,
        )
        try:
            historical = json.loads(raw.decode("utf-8-sig"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError(
                f"source {receipt_id} revision r{number:03d} is malformed: {exc}"
            ) from exc
        if not isinstance(historical, dict):
            raise ValueError(f"source {receipt_id} revision r{number:03d} is not an object")
        if (
            historical.get("receipt_id", receipt_id) != receipt_id
            or historical.get("derived_from", receipt_id) != receipt_id
            or historical.get("source_sha256") != contract.get("source_sha256")
            or historical.get("schema_version") != contract.get("schema_version")
            or historical.get("interpretation_revision") != number
        ):
            raise ValueError(f"source {receipt_id} revision r{number:03d} identity drift")
        # T-1299: semantic equality, not document equality. derived_at is
        # derivation provenance and may differ between the live Contract and
        # its final revision; any semantic field may not.
        if number == revision and not _contract_semantics_equal(contract, historical):
            raise ValueError(
                f"source {receipt_id} current Contract differs from revision r{number:03d}"
            )


def _contract_integrity(root: Path, receipt_id: str, meta: dict) -> dict:
    """Bind Contract, contiguous revisions and coverage to one source digest."""
    try:
        contract = _read_contract(root, receipt_id)
        if not contract or contract.get("source_sha256") != meta.get("source_sha256"):
            return {"ok": False, "code": "CONTRACT_DRIFT", "receipt": receipt_id}
        ledger = _read_coverage(root, receipt_id)
        clauses = contract.get("clauses")
        requirements = ledger.get("requirements")
        if not isinstance(clauses, dict) or not isinstance(requirements, dict):
            return {
                "ok": False,
                "code": "CONTRACT_DRIFT",
                "receipt": receipt_id,
                "detail": "Contract clauses or coverage requirements are not objects",
            }
        if set(clauses) != set(requirements):
            return {
                "ok": False,
                "code": "CONTRACT_DRIFT",
                "receipt": receipt_id,
                "detail": "Contract and coverage clause identities differ",
            }
        _validate_contract_coverage(receipt_id, contract, ledger)
        _contract_revision_integrity(root, receipt_id, contract)
    except (OSError, ValueError) as exc:
        return {"ok": False, "code": "CONTRACT_DRIFT", "receipt": receipt_id, "detail": str(exc)}
    return {"ok": True, "code": "CONTRACT_INTEGRITY_OK", "receipt": receipt_id}


def _validate_contract_coverage(receipt_id: str, contract: object, coverage: object) -> None:
    """Validate the nested source ledger shared by active and archive paths."""
    if not isinstance(contract, dict) or not isinstance(coverage, dict):
        raise ValueError(f"source {receipt_id} Contract/coverage root is not an object")
    clauses = contract.get("clauses")
    requirements = coverage.get("requirements")
    if not isinstance(clauses, dict) or not isinstance(requirements, dict):
        raise ValueError(f"source {receipt_id} Contract/coverage containers are not objects")
    if set(clauses) != set(requirements):
        raise ValueError(f"source {receipt_id} Contract/coverage clause identities differ")
    for rid, clause in clauses.items():
        if not isinstance(rid, str) or not re.fullmatch(rf"{re.escape(receipt_id)}:R\d+", rid):
            raise ValueError(f"source {receipt_id} has invalid clause id {rid!r}")
        entry = requirements[rid]
        if not isinstance(clause, dict) or not isinstance(entry, dict):
            raise ValueError(f"source {receipt_id} clause {rid} is not an object")
        clause_class = clause.get("class")
        text = clause.get("text")
        actionable = clause.get("actionable")
        if clause_class not in CLAUSE_CLASSES or not isinstance(text, str) or not text.strip():
            raise ValueError(f"source {receipt_id} clause {rid} has invalid structure")
        if not isinstance(actionable, bool) or actionable != (clause_class in ACTIONABLE_CLASSES):
            raise ValueError(f"source {receipt_id} clause {rid} has invalid actionable flag")
        if set(clause) != {"class", "text", "actionable"}:
            raise ValueError(
                f"source {receipt_id} Contract clause {rid} has extra or missing fields"
            )
        # The core seven are mandatory; the evidence-fitness fields are
        # OPTIONAL and are written by the same module that reads them
        # (`source disp --evidence-class` persists `actual_evidence_class`,
        # `coverage_summary` reads all four). Requiring exact equality here
        # made those fields a CONTRACT_DRIFT trap: a clause whose evidence
        # genuinely declares a non-unit class could never pass a boundary
        # gate. Absent when unused, so an untouched ledger is unchanged.
        _OPTIONAL_ENTRY_FIELDS = {
            "environment_evidence",
            "actual_evidence_class",
            "required_evidence_class",
            "evidence_payload",
        }
        if not {
            "class",
            "text",
            "actionable",
            "disposition",
            "work",
            "evidence",
            "verification",
        }.issubset(entry) or not set(entry).issubset({
            "class",
            "text",
            "actionable",
            "disposition",
            "work",
            "evidence",
            "verification",
        } | _OPTIONAL_ENTRY_FIELDS):
            raise ValueError(
                f"source {receipt_id} coverage clause {rid} has extra or missing fields"
            )
        if any(entry.get(field) != clause.get(field) for field in ("class", "text", "actionable")):
            raise ValueError(f"source {receipt_id} clause {rid} drift")
        disposition = entry.get("disposition", "UNKNOWN")

        if disposition not in ALL_DISPOSITIONS:
            raise ValueError(f"source {receipt_id} requirement {rid} has invalid disposition")
        for field in ("evidence", "verification"):
            value = entry.get(field)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ValueError(f"source {receipt_id} requirement {rid} has invalid {field}")


_ANY_ORIGIN = object()


def _same_operator_event(meta: dict | None, provenance: object) -> bool:
    """Identity only: a proof-shaped value never authenticates its supplier.

    Byte-only diagnostic callers may inspect any event. Capture compares both
    directions so a fresh native event cannot promote an older model Source,
    and a model retry cannot borrow a genuine Source's historical provenance.
    """
    if provenance is _ANY_ORIGIN:
        return True
    recorded = (meta or {}).get("request_provenance") or {}
    if not isinstance(recorded, dict):
        raise ValueError("source request provenance is not an object")
    incoming = provenance if isinstance(provenance, dict) else {}
    proof = recorded.get("operator_origin")
    return proof == incoming.get("operator_origin") and (
        proof is None or recorded.get("witness") == incoming.get("witness")
    )


def _find_exact_duplicate(
    root: Path, digest: str, *, request_provenance: object = _ANY_ORIGIN,
) -> dict | None:
    index = _read_index(root)
    for receipt_id in index.get("active", {}):
        meta = _read_meta(root, receipt_id)
        if meta and meta.get("source_sha256") == digest:
            integrity = verify_integrity(root, receipt_id)
            if not integrity["ok"]:
                return {"receipt_id": receipt_id, "meta": meta, "invalid": integrity}
            if _same_operator_event(meta, request_provenance):
                return {"receipt_id": receipt_id, "meta": meta}
    for receipt_id, tomb in index.get("tombstones", {}).items():
        if tomb.get("source_sha256") == digest:
            if request_provenance is not _ANY_ORIGIN:
                found = read_body(root, receipt_id)
                if not found.get("ok"):
                    return {"receipt_id": receipt_id, "invalid": found}
                if not _same_operator_event(found.get("meta"), request_provenance):
                    continue
            return {"receipt_id": receipt_id, "tombstone": tomb, "closed": True}
    # Crash window: body durable, process died before metadata/index commit.
    # Exact retry must adopt this orphan instead of allocating SRC-N+1.
    active = _active_dir(root)
    if active.is_dir() and not _is_link_or_reparse(active):
        for body_path in sorted(active.glob("SRC-*.md")):
            receipt_id = body_path.stem
            if not INTENT_RE.fullmatch(receipt_id) or _is_link_or_reparse(body_path):
                continue
            # T-1323: a leftover active body whose id is ALREADY a tombstone is
            # stale residue from a completed close, never an adoptable orphan.
            # Adopting it would resurrect a closed receipt with its old id.
            if receipt_id in index.get("tombstones", {}):
                continue
            # A Source skipped for a different event is still a committed
            # Source, never a body-only crash orphan whose metadata can change.
            if receipt_id in index.get("active", {}):
                continue
            try:
                raw = _read_owned_file(
                    root,
                    f".saipen/intake/active/{receipt_id}.md",
                    kind="source body",
                    max_bytes=_BODY_MAX,
                )
                if hashlib.sha256(raw).hexdigest() == digest:
                    try:
                        meta = _read_meta(root, receipt_id)
                    except (OSError, ValueError) as exc:
                        return {"receipt_id": receipt_id, "invalid": {
                            "ok": False, "code": "SOURCE_CORRUPTION", "detail": str(exc),
                        }}
                    if meta and meta.get("source_sha256") != digest:
                        return {"receipt_id": receipt_id, "invalid": {
                            "ok": False, "code": "SOURCE_CORRUPTION",
                            "detail": f"orphan source {receipt_id} metadata digest drift",
                        }}
                    try:
                        if meta and not _same_operator_event(meta, request_provenance):
                            continue
                    except ValueError as exc:
                        return {"receipt_id": receipt_id, "invalid": {
                            "ok": False, "code": "SOURCE_CORRUPTION", "detail": str(exc),
                        }}
                    return {"receipt_id": receipt_id, "orphan": True, "meta": meta}
            except (OSError, ValueError):
                continue
    return None


def find_by_body(
    root: Path | str,
    body: str,
    *,
    request_provenance: object = _ANY_ORIGIN,
) -> dict | None:
    """The existing receipt for these EXACT bytes, or None (read-only).

    The public idempotency probe. `capture` is already content-addressed, but
    a caller that also projects Work (CORE-003 `user_request`) has to know
    BEFORE it writes whether this request already has an authority AND a Work
    line -- otherwise a retry mints a second ticket for one request.
    """
    root = Path(root)
    found = _find_exact_duplicate(root, _sha256(body), request_provenance=request_provenance)
    if not found:
        return None
    meta = found.get("meta") or {}
    return {
        "receipt": found.get("receipt_id"),
        "linked_work": meta.get("linked_work"),
        "status": meta.get("status") or (CLOSED_STATUS if found.get("closed") else None),
        "orphan": bool(found.get("orphan")),
        "invalid": found.get("invalid"),
        "projection_policy": meta.get("projection_policy") or PROJECTION_WORK,
    }


def _next_receipt_id(root: Path, index: dict) -> str:
    used: set[int] = set()
    for collection in (index.get("active", {}), index.get("tombstones", {})):
        for receipt_id in collection:
            if INTENT_RE.fullmatch(receipt_id):
                used.add(int(receipt_id.split("-", 1)[1]))
    for directory in (_active_dir(root), _archive_dir(root), _tombstone_dir(root)):
        if not directory.is_dir() or _is_link_or_reparse(directory):
            continue
        for path in directory.glob("SRC-*.*"):
            match = re.match(r"SRC-(\d+)", path.name)
            if match:
                used.add(int(match.group(1)))
    value = max(int(index.get("next_id", 1)), max(used, default=0) + 1)
    while value in used:
        value += 1
    index["next_id"] = value + 1
    return f"SRC-{value:03d}"


#: Content-addressed preservation of the host's delivered original bytes.
_ATTACHMENT_REL = ".saipen/intake/attachments"


def _attachment_identity(attachment: dict | None) -> dict | None:
    """The host delivery identity, or None when absent/malformed.

    ``{delivery, path, sha256, size_bytes}`` is what a host can honestly say
    about an attachment; nothing here claims the bytes are operator-authored.
    """
    if not isinstance(attachment, dict):
        return None
    path = str(attachment.get("path") or "").strip()
    digest = str(attachment.get("sha256") or "").strip().lower()
    size = attachment.get("size_bytes", attachment.get("size"))
    if not path or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return None
    if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
        return None
    return {
        "delivery": str(attachment.get("delivery") or "host_file"),
        "path": path,
        "sha256": digest,
        "size_bytes": size,
        "preserved": f"{_ATTACHMENT_REL}/{digest}",
    }


def _preserve_attachment_bytes(root: Path, record: dict | None) -> None:
    """Copy the delivered bytes to the content-addressed sidecar, once.

    Best-effort and honest: a delivery whose file is gone, or whose bytes no
    longer hash to the recorded digest, is still described by the metadata but
    never fabricated. The sidecar path is deterministic from the digest, so a
    retry is idempotent and a queued request keeps its original source even
    when requirement derivation is deferred.
    """
    if record is None:
        return
    target = root / _ATTACHMENT_REL / record["sha256"]
    if target.is_file():
        try:
            existing = target.read_bytes()
        except OSError:
            existing = b""
        if hashlib.sha256(existing).hexdigest() == record["sha256"]:
            return
    try:
        raw = Path(record["path"]).read_bytes()
    except OSError:
        return
    if hashlib.sha256(raw).hexdigest() != record["sha256"]:
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = target.with_name(target.name + f".{os.getpid()}.tmp")
    try:
        staging.write_bytes(raw)
        os.replace(staging, target)
    finally:
        with contextlib.suppress(OSError):
            if staging.exists():
                staging.unlink()


def capture(
    root: Path | str,
    body: str,
    *,
    source_kind: str = "user_instruction",
    work: str | None = None,
    amends: str | None = None,
    force: bool = False,
    transport_transform: str = "none",
    newline_normalization: str = "none",
    request_provenance: dict | None = None,
    projection_policy: str = PROJECTION_WORK,
    attachment: dict | None = None,
) -> dict:
    """Capture an authoritative source VERBATIM before any interpretation.

    Idempotent: an exact canonical digest returns the existing receipt
    (duplicate=true) and never creates a second one. Body is written first,
    then metadata, then the index -- so a crash after the body leaves a
    detectable orphan that recovery can reconcile, and a crash before any
    durable write loses nothing.

    ``attachment`` (SRC-490 R003, T-2330): the host's own delivery of the
    original bytes -- ``{delivery, path, sha256, size_bytes}``. The raw bytes
    are preserved verbatim under ``.saipen/intake/attachments/<sha256>``
    immediately, BEFORE any derivation, so a queued request keeps its original
    source even when its requirements are derived later. The receipt body
    remains the exact text this intake was handed; the attachment identity is
    recorded beside it and never claims operator authorship the delivery did
    not prove.
    """
    root = Path(root)
    if not isinstance(body, str) or not body:
        return {"ok": False, "code": "INVALID_SOURCE", "detail": "empty source body"}
    # CORE-001: the received UTF-8 body IS the authority. Credential masking is
    # a display/export concern and must never run before the canonical digest,
    # dedupe or persistence -- masking before identity made two byte-distinct
    # sources collapse onto one receipt (SOURCES.md:38-44).
    detected_sensitive = _looks_sensitive(body)
    sensitive = detected_sensitive
    body_bytes = body.encode("utf-8")

    if len(body_bytes) > _BODY_MAX:
        return {
            "ok": False,
            "code": "VALIDATION_FAILED",
            "detail": f"source body exceeds {_BODY_MAX} byte limit",
        }
    if source_kind not in SOURCE_KINDS:
        return {
            "ok": False,
            "code": "VALIDATION_FAILED",
            "detail": f"unknown source kind {source_kind!r}",
        }
    if projection_policy not in PROJECTION_POLICIES:
        return {
            "ok": False,
            "code": "VALIDATION_FAILED",
            "detail": f"unknown projection policy {projection_policy!r}",
        }
    if work is not None and not re.fullmatch(r"T-\d+", work):
        return {"ok": False, "code": "INVALID_ID", "detail": f"work {work!r}"}
    if amends and not INTENT_RE.fullmatch(amends):
        return {"ok": False, "code": "INVALID_ID", "detail": f"amends {amends!r}"}
    digest = _sha256(body)
    redaction, authority = _exact_authority_record(digest)
    try:
        with project_writer_lock(root):
            existing = _find_exact_duplicate(root, digest, request_provenance=request_provenance)
            if existing and not force:
                if existing.get("invalid"):
                    return existing["invalid"]
                if existing.get("closed"):
                    # Terminal, but not necessarily SUCCESSFUL: a retired
                    # receipt is terminal because the request never belonged
                    # here. Reporting CLOSED for it would tell the caller the
                    # work was done, which is the exact lie this whole path
                    # exists to make impossible.
                    _tomb = existing.get("tombstone") or {}
                    return {
                        "ok": True,
                        "code": "SOURCE_DUPLICATE_CLOSED",
                        "receipt": existing["receipt_id"],
                        "source_sha256": digest,
                        "status": _tomb.get("status") or CLOSED_STATUS,
                        "closure": existing.get("tombstone"),
                    }
                if not existing.get("orphan"):
                    meta = existing.get("meta") or {}
                    linked_work = meta.get("linked_work")
                    if work and linked_work and linked_work != work:
                        return {
                            "ok": False,
                            "code": "SOURCE_WORK_CONFLICT",
                            "receipt": existing["receipt_id"],
                            "linked_work": linked_work,
                            "requested_work": work,
                        }
                    if amends and not _amends_resolvable(root, amends):
                        return {
                            "ok": False,
                            "code": "VALIDATION_FAILED",
                            "detail": f"amends references unknown receipt {amends}",
                        }
                    if work and not linked_work:
                        if not _board_has_work(root, work):
                            return {
                                "ok": False,
                                "code": "ORPHAN_RECEIPT",
                                "receipt": existing["receipt_id"],
                                "detail": f"linked Work {work} is missing from BOARD",
                            }
                        linked_work = work
                    if linked_work:
                        # ONE linkage transaction: BOARD, metadata and index move
                        # together, or the source stays unlinked everywhere
                        # (T-1326 P1).
                        linkage = _commit_source_link(
                            root,
                            linked_work,
                            existing["receipt_id"],
                            op_id="source-link-"
                            + hashlib.sha256(
                                f"{existing['receipt_id']}:{linked_work}".encode("utf-8")
                            ).hexdigest()[:16],
                        )
                        if not linkage.get("ok"):
                            return {
                                "ok": False,
                                "code": linkage.get("code", "ORPHAN_RECEIPT"),
                                "receipt": existing["receipt_id"],
                                "linked_work": None,
                                "detail": linkage.get("detail"),
                            }
                        linked_work = linkage.get("linked_work") or linked_work
                        meta["linked_work"] = linked_work
                    return {
                        "ok": True,
                        "code": "SOURCE_DUPLICATE",
                        "receipt": existing["receipt_id"],
                        "source_sha256": digest,
                        "status": meta.get("status", ACTIVE_STATUS),
                        "linked_work": linked_work,
                        "coverage": coverage_summary(root, existing["receipt_id"]),
                        "distribution": _distribution_projection(
                            root, existing["receipt_id"], digest
                        ),
                    }

            index = _read_index(root)
            receipt_id = (
                existing["receipt_id"]
                if existing and existing.get("orphan") and not force
                else _next_receipt_id(root, index)
            )
            if amends and not _amends_resolvable(root, amends):
                return {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"amends references unknown receipt {amends}",
                }
            # CORE-004: never commit an invalid Work reference as authoritative.
            # The canonical BOARD decides whether `work` may be linked. A
            # missing/invalid Work leaves the captured source recoverably
            # UNLINKED (linked_work stays None in durable metadata + index);
            # a later exact retry with the correct Work attaches it.
            # T-1326 P1: the source becomes durable as UNLINKED. The linkage is
            # committed only after the BOARD projection (including any required
            # resulting-row compaction) has been computed and can actually
            # succeed, so no failure can leave metadata/index claiming a link the
            # BOARD does not carry.
            intended_work = work if (work and _board_has_work(root, work)) else None
            linked_work = None
            meta = {
                "receipt_id": receipt_id,
                "received_at": _utc(),
                "source_kind": source_kind,
                "source_sha256": digest,
                "status": ACTIVE_STATUS,
                "linked_work": linked_work,
                "sensitive": sensitive,
                "redaction": redaction,
                "source_authority": authority,
                "schema_version": SCHEMA_VERSION,
                "transport": {
                    "source_encoding": "utf-8",
                    "newline_normalization": newline_normalization,
                    "transport_transform": transport_transform,
                },
                # T-1376: `source_authority: exact` is true about BYTES -- the
                # stored body is the body we were handed. It was being read as a
                # statement about WORDS, and a session that reworded its own
                # task produced a receipt nothing contradicted. This records who
                # compared the arriving text with what the operator wrote, and
                # `model_supplied` means nobody did.
                "request_provenance": dict(request_provenance)
                if isinstance(request_provenance, dict)
                else {"witness": "model_supplied"},
            }
            attachment_record = _attachment_identity(attachment)
            if attachment_record is not None:
                meta["operator_attachment"] = attachment_record
            if projection_policy != PROJECTION_WORK:
                # Typed, explicit and additive: only a non-default policy is
                # recorded, so every historical receipt keeps its exact shape
                # while an authority-only receipt says what it is.
                meta["projection_policy"] = projection_policy
            if amends:
                meta["amends"] = amends

            # CRASH ORDER: body first, verified readback, then metadata,
            # contract/coverage, finally the discoverability index.
            if not (existing and existing.get("orphan") and not force):
                _write_body(root, receipt_id, body)
            try:
                raw_body = _read_owned_file(
                    root,
                    f".saipen/intake/active/{receipt_id}.md",
                    kind="source body",
                    max_bytes=_BODY_MAX,
                )
            except (ValueError, OSError) as exc:
                return {"ok": False, "code": "SOURCE_CORRUPTION", "detail": str(exc)}
            actual = hashlib.sha256(raw_body).hexdigest()
            if actual != digest:
                return {
                    "ok": False,
                    "code": "SOURCE_CORRUPTION",
                    "recorded": digest,
                    "actual": actual,
                }
            if existing and existing.get("orphan") and existing.get("meta"):
                # A crash after metadata persisted has already fixed the event
                # and receipt time. Recover the index without relabelling them.
                meta = existing["meta"]
            else:
                _write_meta(root, receipt_id, meta)
            # SRC-490 R003: preserve the ORIGINAL delivered bytes beside the
            # receipt immediately, before any derivation. Content-addressed, so
            # a retry is idempotent and a queued request never loses its source.
            _preserve_attachment_bytes(root, attachment_record)
            _write_contract(
                root,
                receipt_id,
                {
                    "schema_version": SCHEMA_VERSION,
                    "derived_from": receipt_id,
                    "source_sha256": digest,
                    "derived_at": None,
                    "interpretation_revision": 0,
                    "clauses": {},
                },
            )
            _write_coverage(
                root,
                receipt_id,
                {"schema_version": SCHEMA_VERSION, "requirements": {}},
            )
            index["active"][receipt_id] = {
                "source_sha256": digest,
                "linked_work": linked_work,
            }
            # W2-001: the allocator invariant `next_id > max(existing ids)`
            # must be restored whenever a receipt id is adopted. An orphan
            # recovery reuses `existing["receipt_id"]` without advancing
            # `next_id`, so the persisted index would later be rejected by
            # `_decode_index` as corrupt. Raise `next_id` to one past the
            # adopted id (and any existing higher value) BEFORE writing.
            try:
                adopted_numeric = int(receipt_id.split("-", 1)[1])
            except (IndexError, ValueError):
                adopted_numeric = 0
            current_next = int(index.get("next_id", 0))
            index["next_id"] = max(current_next, adopted_numeric + 1)
            _write_index(root, index)
            if intended_work is not None:
                linkage = _commit_source_link(
                    root,
                    intended_work,
                    receipt_id,
                    op_id="source-link-"
                    + hashlib.sha256(
                        f"{receipt_id}:{intended_work}".encode("utf-8")
                    ).hexdigest()[:16],
                )
                linked_work = linkage.get("linked_work")
            else:
                linkage = {"ok": True, "detail": None}
            if not index.get("tombstones") and len(index.get("active") or {}) == 1:
                # T-1435 M6: the FIRST durable capture in a project is its
                # adoption boundary, so the canonical machine-local runtime
                # ignore policy is established beside it. Best-effort
                # project-file policy: its failure never loses a source
                # transaction, and an existing policy is never duplicated.
                from . import runtime_namespace

                runtime_namespace.ensure_gitignore_policy(root)
            # T-1508: every new body is byte-bound evidence, so the `-text`
            # protection is re-established whenever it is missing -- not only
            # at adoption, because a project adopted before the policy
            # existed is exactly the one a `git stash -u` round-trip under
            # core.autocrlf already converted. Best-effort, like the ignore
            # policy: a project-file failure never loses a source.
            from . import runtime_namespace

            runtime_namespace.ensure_gitattributes_policy(root)
            return {
                "ok": bool(linkage.get("ok")),
                "code": "ORPHAN_RECEIPT_RECOVERED"
                if existing and existing.get("orphan") and not force
                else (
                    "SOURCE_RECEIVED"
                    if linkage.get("ok")
                    else linkage.get("code", "ORPHAN_RECEIPT")
                ),
                "receipt": receipt_id,
                "source_sha256": digest,
                "status": ACTIVE_STATUS,
                "linked_work": linked_work,
                "duplicate": False,
                "requirements": 0,
                "sensitive": meta["sensitive"],
                "redaction": redaction,
                "source_authority": authority,
                "distribution": {
                    "state": DISTRIBUTABLE,
                    "receipt_id": receipt_id,
                    "source_sha256": digest,
                },
                "detail": linkage.get("detail"),
            }
    except (OSError, PermissionError, ValueError) as exc:
        return _write_refusal(exc)


def quarantine_receipt(
    root: Path | str, receipt_id: str, *, reason: str = "OPERATOR_MARKED"
) -> dict:
    """Make an active or archived receipt non-distributable without rewriting it.

    The exact body is moved into the protected local-authority namespace first;
    only then is the export-safe, digest-bound distribution record written.
    Thus every interruption is fail-closed for export.  A retry repairs the
    narrow body-moved/record-missing crash state.  No inverse operation exists:
    quarantine is monotonic and cannot grant or remove source authority.
    """
    root = Path(root)
    if not _valid_receipt_id(receipt_id):
        return _invalid_receipt_id(receipt_id)
    if not isinstance(reason, str) or not _DISTRIBUTION_REASON_RE.fullmatch(reason):
        return {
            "ok": False,
            "code": "VALIDATION_FAILED",
            "detail": "quarantine reason must match [A-Z][A-Z0-9_-]{0,63}",
        }
    try:
        with project_writer_lock(root):
            meta = _read_meta(root, receipt_id)
            location = "active"
            if meta is None:
                meta = _read_archived_meta(root, receipt_id)
                location = "archive"
            if meta is None:
                return {"ok": False, "code": "TICKET_NOT_FOUND", "detail": receipt_id}
            digest = meta.get("source_sha256")
            if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                return {
                    "ok": False,
                    "code": "SOURCE_CORRUPTION",
                    "detail": f"source {receipt_id} metadata has invalid digest",
                }

            standard_rel = (
                f".saipen/intake/active/{receipt_id}.md"
                if location == "active"
                else f".saipen/archive/source/{receipt_id}.md"
            )
            protected_rel = quarantine_body_rel(receipt_id)
            standard = _safe_path(root, standard_rel, expect_file=True)
            protected = _safe_path(root, protected_rel, expect_file=True)

            existing_record = _read_distribution_record(root, receipt_id)
            if existing_record is not None and existing_record["source_sha256"] != digest:
                return {
                    "ok": False,
                    "code": "SOURCE_CORRUPTION",
                    "detail": f"distribution record {receipt_id} digest drift",
                }

            standard_raw = None
            protected_raw = None
            with contextlib.suppress(FileNotFoundError):
                standard_raw = _read_owned_file(
                    root, standard_rel, kind="source body", max_bytes=_BODY_MAX
                )
            with contextlib.suppress(FileNotFoundError):
                protected_raw = _read_owned_file(
                    root, protected_rel, kind="quarantined source body", max_bytes=_BODY_MAX
                )
            if standard_raw is None and protected_raw is None:
                return {
                    "ok": False,
                    "code": "SOURCE_CORRUPTION",
                    "detail": f"source body {receipt_id} is missing",
                }
            if standard_raw is not None and hashlib.sha256(standard_raw).hexdigest() != digest:
                return {
                    "ok": False,
                    "code": "SOURCE_CORRUPTION",
                    "detail": f"source body {receipt_id} digest mismatch",
                }
            if protected_raw is not None and hashlib.sha256(protected_raw).hexdigest() != digest:
                return {
                    "ok": False,
                    "code": "SOURCE_CORRUPTION",
                    "detail": f"quarantined source body {receipt_id} digest mismatch",
                }
            if standard_raw is not None and protected_raw is not None:
                if standard_raw != protected_raw:
                    return {
                        "ok": False,
                        "code": "SOURCE_CORRUPTION",
                        "detail": f"source body {receipt_id} disagrees across locations",
                    }
                safe_unlink_owned(
                    standard, kind="duplicate distributable source body", ownership_root=root
                )
            elif protected_raw is None:
                prove_owned_regular(standard, kind="source body")
                protected.parent.mkdir(parents=True, exist_ok=True)
                prove_owned_dir_chain(
                    protected.parent, kind="quarantine source body", ownership_root=root
                )
                os.replace(standard, protected)

            record = existing_record or {
                "schema_version": _DISTRIBUTION_SCHEMA_VERSION,
                "receipt_id": receipt_id,
                "source_sha256": digest,
                "state": QUARANTINED,
                "reason": reason,
                "quarantined_at": _utc(),
                "body_ref": protected_rel,
                "authoritative_body_exported": False,
            }
            if existing_record is None:
                _write_distribution_record(root, receipt_id, record)
            return {
                "ok": True,
                "code": "SOURCE_QUARANTINED"
                if existing_record is None
                else "ALREADY_SATISFIED",
                "receipt": receipt_id,
                "source_sha256": digest,
                "distribution": dict(record),
                "source_authority": _source_authority(meta),
            }
    except (OSError, PermissionError, ValueError) as exc:
        return _write_refusal(exc)


def distribution_status(root: Path | str, receipt_id: str) -> dict:
    """Read-only distribution projection; never opens or exposes body bytes."""
    root = Path(root)
    if not _valid_receipt_id(receipt_id):
        return _invalid_receipt_id(receipt_id)
    try:
        meta = _read_meta(root, receipt_id) or _read_archived_meta(root, receipt_id)
        if meta is None:
            tomb = _read_index(root).get("tombstones", {}).get(receipt_id)
            if not isinstance(tomb, dict):
                return {"ok": False, "code": "TICKET_NOT_FOUND", "detail": receipt_id}
            digest = tomb.get("source_sha256")
        else:
            digest = meta.get("source_sha256")
        if not isinstance(digest, str):
            raise ValueError(f"source {receipt_id} has no valid content identity")
        projection = _distribution_projection(root, receipt_id, digest)
        return {"ok": True, "code": "SOURCE_DISTRIBUTION", **projection}
    except (OSError, ValueError) as exc:
        return {"ok": False, "code": "SOURCE_CORRUPTION", "detail": str(exc)}


def validate_requirement_clauses(
    receipt_id: str, clauses: list[dict]
) -> tuple[list[tuple[str, str, str, str | None]] | None, dict | None]:
    """The ONE grammar authority for a `source req` request (T-1277).

    Returns ``(normalized, None)`` on success or ``(None, refusal)`` on the
    first refusal, with the exact code the caller emits. `add_requirements`
    consumes this before any write, and the CLI `--dry-run` planner consumes
    the SAME function -- so a dry-run can never certify input the apply path
    would refuse. This is pure and stateless (no disk read): it decides only
    what the grammar decides, which is what both paths must agree on. State
    checks (receipt exists, clause already present) stay in the mutator.
    """
    if not INTENT_RE.fullmatch(receipt_id):
        return None, {"ok": False, "code": "INVALID_ID", "detail": receipt_id}
    if not clauses:
        return None, {"ok": False, "code": "VALIDATION_FAILED", "detail": "no clause to add"}
    normalized: list[tuple[str, str, str, str | None]] = []
    for item in clauses:
        rid = str(item.get("rid") or "")
        text = str(item.get("text") or "")
        clause_class = str(item.get("class") or "requirement")
        when_environment = item.get("when_environment")
        if re.fullmatch(r"R\d+", rid):
            rid = f"{receipt_id}:{rid}"
        if not re.fullmatch(rf"{re.escape(receipt_id)}:R\d+", rid):
            return None, {"ok": False, "code": "INVALID_ID", "detail": rid}
        if not text.strip():
            return None, {"ok": False, "code": "VALIDATION_FAILED", "detail": "empty clause text"}
        if clause_class not in CLAUSE_CLASSES:
            return None, {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": f"unknown clause class {clause_class!r}",
            }
        if when_environment is not None and not re.fullmatch(r"[a-z0-9_-]+", when_environment):
            return None, {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": f"invalid environment identity {when_environment!r}",
            }
        normalized.append((rid, text, clause_class, when_environment))
    return normalized, None


def validate_disposition_request(
    receipt_id: str, rid: str, disposition: str
) -> tuple[str | None, dict | None]:
    """The ONE stateless grammar authority for a `source disp` request (T-1277).

    Returns ``(normalized_rid, None)`` or ``(None, refusal)``. Shared by
    `set_disposition` and the CLI `--dry-run` planner so the two never
    disagree on a receipt id or disposition the grammar refuses. Clause
    membership is a state question and stays in the mutator.
    """
    if not _valid_receipt_id(receipt_id):
        return None, _invalid_receipt_id(receipt_id)
    if disposition in NON_PASS_TERMINAL_DISPOSITIONS:
        return None, {
            "ok": False,
            "code": "VALIDATION_FAILED",
            "detail": (
                f"disposition {disposition!r} is reserved for authority-witnessed work-loss "
                f"acceptance (`saipen source accept-work-loss {receipt_id} --work <T-###> "
                "--authority <SRC-###>`); allowed `source disp` values: "
                + ", ".join(sorted(USER_SETTABLE_DISPOSITIONS))
            ),
        }
    if disposition not in USER_SETTABLE_DISPOSITIONS:
        return None, {
            "ok": False,
            "code": "VALIDATION_FAILED",
            "detail": (
                f"disposition {disposition!r} is invalid; allowed values: "
                + ", ".join(sorted(USER_SETTABLE_DISPOSITIONS))
            ),
        }
    if re.fullmatch(r"R\d+", rid):
        rid = f"{receipt_id}:{rid}"
    return rid, None


def add_requirement(
    root: Path | str,
    receipt_id: str,
    *,
    rid: str,
    text: str,
    clause_class: str = "requirement",
    when_environment: str | None = None,
) -> dict:
    """Persist one new requirement clause as ONE recoverable transaction.

    CORE-001: Contract + immutable revision + coverage ledger bytes are
    computed together, integrity-gated as a single generation, and committed
    through one OperationPlan under the canonical writer lock. Any failure
    before COMMIT leaves the on-disk state byte-identical to the pre-call
    generation; a successful commit advances the immutable revision
    monotonically. Seeded Contract/coverage drift refuses the request with
    ZERO writes. The one-clause case of `add_requirements`.
    """
    result = add_requirements(
        root,
        receipt_id,
        [
            {
                "rid": rid,
                "text": text,
                "class": clause_class,
                "when_environment": when_environment,
            }
        ],
    )
    if not result.get("ok"):
        return result
    return {
        "ok": True,
        "code": "REQUIREMENT_ADDED",
        "receipt": receipt_id,
        "rid": result["rids"][0],
        "revision": result["revision"],
    }


def add_requirements(root: Path | str, receipt_id: str, clauses: list[dict]) -> dict:
    """Persist N new requirement clauses as ONE recoverable transaction (T-1462).

    Each clause is `{"rid", "text", "class", "when_environment"}` and is
    judged exactly as `add_requirement` judges one; any refusal refuses the
    whole batch with ZERO writes. The batch is ONE contract revision and ONE
    OperationPlan under the writer lock: measured 2026-09-22, projecting the
    156 clauses of SRC-105 one plan per clause pushed `saipen continue` past
    its 120-second interactive bound.
    """
    root = Path(root)
    normalized, refusal = validate_requirement_clauses(receipt_id, clauses)
    if refusal is not None:
        return refusal
    assert normalized is not None
    try:
        meta = _read_meta(root, receipt_id)
        if not meta:
            return {
                "ok": False,
                "code": "TICKET_NOT_FOUND",
                "detail": f"no active receipt {receipt_id}",
            }
        # CORE-001: refuse split Contract/coverage state BEFORE any mutation
        # planning. The same gate the verify_integrity path uses is the
        # precondition of a permitted commit; an already-red state cannot
        # receive REQUIREMENT_ADDED.
        integrity = verify_integrity(root, receipt_id)
        if not integrity["ok"]:
            return integrity
        contract_gate = _contract_integrity(root, receipt_id, meta)
        if not contract_gate["ok"]:
            return contract_gate
        ledger = _read_coverage(root, receipt_id)
        contract = _read_contract(root, receipt_id)
        if not contract or contract.get("source_sha256") != meta.get("source_sha256"):
            return {
                "ok": False,
                "code": "CONTRACT_DRIFT",
                "detail": "contract missing or source digest mismatch",
            }
        for rid, text, clause_class, when_environment in normalized:
            if rid in ledger["requirements"]:
                return {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"requirement {rid} exists",
                }
            clause = {
                "class": clause_class,
                "text": text,
                "actionable": clause_class in ACTIONABLE_CLASSES,
                "disposition": "UNKNOWN",
                "work": meta.get("linked_work"),
                "evidence": None,
                "verification": None,
            }
            contract_clause = {
                "class": clause_class,
                "text": text,
                "actionable": clause_class in ACTIONABLE_CLASSES,
            }
            if when_environment:
                clause["when_environment"] = when_environment
                contract_clause["when_environment"] = when_environment
            ledger["requirements"][rid] = clause
            contract.setdefault("clauses", {})[rid] = contract_clause
        new_revision = int(contract.get("interpretation_revision", 0)) + 1
        contract["interpretation_revision"] = new_revision
        contract["derived_at"] = _utc()
        # CORE-001: build the exact future bytes for all three targets so a
        # single OperationPlan binds them under one writer lock and one
        # journal. Direct sequential _write_* are never called here.
        from .journal import hash_bytes
        from .paths import project_identity as _project_identity
        from .plan import TargetPlan, apply_plan, build_plan

        contract_rel = f".saipen/intake/contracts/{receipt_id}.json"
        revision_rel = f".saipen/intake/contracts/{receipt_id}.r{new_revision:03d}.json"
        coverage_rel = f".saipen/intake/coverage/{receipt_id}.json"
        contract_bytes = _json_bytes(contract)
        coverage_bytes = _json_bytes(ledger)
        contract_path = _safe_path(root, contract_rel, expect_file=True)
        revision_path = _safe_path(root, revision_rel, expect_file=True)
        coverage_path = _safe_path(root, coverage_rel, expect_file=True)
        if revision_path.exists():
            return {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": f"contract revision already exists: {receipt_id} r{new_revision}",
            }

        def _before(path: Path) -> str:
            try:
                return hash_bytes(path.read_bytes())
            except FileNotFoundError:
                return ""

        rids = [rid for rid, _text, _klass, _env in normalized]
        if len(normalized) == 1:
            rid, _text, clause_class, when_environment = normalized[0]
            semantic_request = {
                "receipt": receipt_id,
                "rid": rid,
                "class": clause_class,
                "revision": new_revision,
                "when_environment": when_environment,
            }
            expected = {"ok": True, "code": "REQUIREMENT_ADDED", "receipt": receipt_id, "rid": rid}
        else:
            semantic_request = {
                "receipt": receipt_id,
                "rids": rids,
                "classes": [klass for _rid, _text, klass, _env in normalized],
                "revision": new_revision,
            }
            expected = {
                "ok": True,
                "code": "REQUIREMENT_ADDED",
                "receipt": receipt_id,
                "rids": rids,
            }
        plan = build_plan(
            operation="source.requirement_add",
            agent=_agent_for_intake(root),
            project_identity=_project_identity(root),
            semantic_request=semantic_request,
            preconditions={
                contract_rel: _before(contract_path),
                revision_rel: "",
                coverage_rel: _before(coverage_path),
            },
            targets=[
                TargetPlan(
                    contract_rel,
                    "contract",
                    contract_bytes,
                    _before(contract_path),
                    hash_bytes(contract_bytes),
                ),
                TargetPlan(
                    revision_rel,
                    "contract_revision",
                    contract_bytes,
                    "",
                    hash_bytes(contract_bytes),
                ),
                TargetPlan(
                    coverage_rel,
                    "coverage",
                    coverage_bytes,
                    _before(coverage_path),
                    hash_bytes(coverage_bytes),
                ),
            ],
            expected=expected,
        )
        committed = apply_plan(root, plan)
        if not committed.get("ok"):
            return {
                "ok": False,
                "code": committed.get("code", "VALIDATION_FAILED"),
                "receipt": receipt_id,
                "rid": rids[0] if len(rids) == 1 else None,
                "rids": rids,
                "detail": committed.get("message")
                or committed.get("detail", "plan apply failed"),
            }
        return {
            "ok": True,
            "code": "REQUIREMENT_ADDED",
            "receipt": receipt_id,
            "rids": rids,
            "revision": new_revision,
        }
    except (OSError, PermissionError, ValueError) as exc:
        return _write_refusal(exc)


def repair_contract_head(root: Path | str, receipt_id: str, *, dry_run: bool = False) -> dict:
    """Recover a Contract head reset to the seed residue while revisions survive.

    Measured defect (T-2012/SRC-383): the canonical head was rewritten to the
    seed residue (revision 0, empty clauses, no derived_at) ten days after
    revisions r001..r006 had been committed. Every Contract re-read then
    answered CONTRACT_DRIFT, the owning Work could not leave SCOUT, and
    retiring the receipt under live Work is refused by design (T-1476) -- a
    deadlock with no canonical verb.

    This verb repairs ONLY that exact shape: the head is the seed residue, the
    ACTIVE revision chain is contiguous r001..rN and identity-valid, and the
    coverage ledger carries no requirements. It restores the head to the
    newest revision's exact bytes and rebuilds the coverage skeleton with
    UNKNOWN dispositions -- old dispositions are unrecoverable and are never
    invented. A developed head, a broken chain, a populated coverage or a
    digest mismatch refuses with zero writes.
    """
    root = Path(root)
    if not _valid_receipt_id(receipt_id):
        return _invalid_receipt_id(receipt_id)
    receipt_id = receipt_id.upper()
    try:
        meta = _read_meta(root, receipt_id)
        if not meta or str(meta.get("status")) != ACTIVE_STATUS:
            return {
                "ok": False,
                "code": "NOT_ACTIVE_SOURCE",
                "receipt": receipt_id,
                "detail": "repair-contract only restores an ACTIVE receipt's head",
            }
        identity = verify_integrity(root, receipt_id)
        if not identity.get("ok"):
            return identity
        contract = _read_contract(root, receipt_id)
        if contract is None:
            return {
                "ok": False,
                "code": "CONTRACT_ABSENT",
                "receipt": receipt_id,
                "detail": "no canonical Contract file to repair",
            }
        coverage = _read_coverage(root, receipt_id)
        if contract.get("source_sha256") != meta.get("source_sha256"):
            return {
                "ok": False,
                "code": "CONTRACT_DRIFT",
                "receipt": receipt_id,
                "detail": "active Contract digest differs from the receipt metadata",
            }
        if _active_contract_state(contract) != _RECOVERED_CONTRACT_RESIDUE:
            integrity = _contract_integrity(root, receipt_id, meta)
            if integrity.get("ok"):
                return {"ok": True, "code": "ALREADY_COHERENT", "receipt": receipt_id}
            return {
                "ok": False,
                "code": "CONTRACT_DRIFT",
                "receipt": receipt_id,
                "detail": "Contract is developed but its ledger is incoherent; "
                "repair-contract restores only a seed-residue head",
            }
        if coverage.get("requirements"):
            return {
                "ok": False,
                "code": "CONTRACT_DRIFT",
                "receipt": receipt_id,
                "detail": "coverage already carries requirements; refusing to rebuild it",
            }
        contract_dir = _contract_dir(root)
        revisions: dict[int, dict] = {}
        for path in sorted(contract_dir.glob(f"{receipt_id}.r*.json")):
            match = re.fullmatch(rf"{re.escape(receipt_id)}\.r(\d+)\.json", path.name)
            if not match:
                continue
            number = int(match.group(1))
            if not path.is_file() or _is_link_or_reparse(path):
                return {
                    "ok": False,
                    "code": "CONTRACT_DRIFT",
                    "receipt": receipt_id,
                    "detail": f"revision r{number:03d} is not a regular file",
                }
            rel = path.relative_to(root).as_posix()
            raw = _read_owned_file(root, rel, kind="source Contract revision", max_bytes=_LEDGER_MAX)
            try:
                value = json.loads(raw.decode("utf-8-sig"))
            except (UnicodeDecodeError, ValueError) as exc:
                return {
                    "ok": False,
                    "code": "CONTRACT_DRIFT",
                    "receipt": receipt_id,
                    "detail": f"revision r{number:03d} is unreadable: {exc}",
                }
            revisions[number] = value
        if not revisions:
            return {
                "ok": False,
                "code": "CONTRACT_ABSENT",
                "receipt": receipt_id,
                "detail": "no surviving revision to restore the head from",
            }
        numbers = sorted(revisions)
        if numbers != list(range(1, numbers[-1] + 1)):
            return {
                "ok": False,
                "code": "CONTRACT_DRIFT",
                "receipt": receipt_id,
                "detail": f"surviving revision chain is not contiguous: found {numbers}",
            }
        previous: set[str] = set()
        for number in numbers:
            revision = revisions[number]
            if (
                not isinstance(revision, dict)
                or revision.get("derived_from") != receipt_id
                or revision.get("schema_version") != contract.get("schema_version")
                or revision.get("source_sha256") != meta.get("source_sha256")
                or revision.get("interpretation_revision") != number
                or not isinstance(revision.get("clauses"), dict)
            ):
                return {
                    "ok": False,
                    "code": "CONTRACT_DRIFT",
                    "receipt": receipt_id,
                    "detail": f"revision r{number:03d} identity is invalid",
                }
            if not previous.issubset(set(revision["clauses"])):
                return {
                    "ok": False,
                    "code": "CONTRACT_DRIFT",
                    "receipt": receipt_id,
                    "detail": f"revision r{number:03d} drops a clause its predecessor carried",
                }
            previous = set(revision["clauses"])
        restored = revisions[numbers[-1]]
        if not restored["clauses"]:
            return {
                "ok": False,
                "code": "CONTRACT_DRIFT",
                "receipt": receipt_id,
                "detail": "the newest surviving revision carries no clauses",
            }
        ledger = {"requirements": {}, "schema_version": 1}
        for rid, clause in restored["clauses"].items():
            if not isinstance(clause, dict) or "when_environment" in clause:
                return {
                    "ok": False,
                    "code": "CONTRACT_DRIFT",
                    "receipt": receipt_id,
                    "detail": f"clause {rid} cannot be rebuilt into a coverage entry",
                }
            ledger["requirements"][rid] = {
                "class": clause.get("class"),
                "text": clause.get("text"),
                "actionable": clause.get("actionable"),
                "disposition": "UNKNOWN",
                "work": meta.get("linked_work"),
                "evidence": None,
                "verification": None,
            }
        try:
            _validate_contract_coverage(receipt_id, restored, ledger)
            _contract_revision_integrity(root, receipt_id, restored)
        except (OSError, ValueError) as exc:
            return {"ok": False, "code": "CONTRACT_DRIFT", "receipt": receipt_id, "detail": str(exc)}
        if dry_run:
            return {
                "ok": True,
                "code": "CONTRACT_HEAD_REPAIR_PLAN",
                "receipt": receipt_id,
                "revision": numbers[-1],
                "clauses": sorted(restored["clauses"]),
                "dry_run": True,
            }
        from .journal import hash_bytes
        from .paths import project_identity as _project_identity
        from .plan import TargetPlan, apply_plan, build_plan

        contract_rel = f".saipen/intake/contracts/{receipt_id}.json"
        coverage_rel = f".saipen/intake/coverage/{receipt_id}.json"
        contract_path = _safe_path(root, contract_rel, expect_file=True)
        coverage_path = _safe_path(root, coverage_rel, expect_file=True)
        head_before = hash_bytes(contract_path.read_bytes())
        coverage_before = hash_bytes(coverage_path.read_bytes())
        head_bytes = _json_bytes(restored)
        coverage_bytes = _json_bytes(ledger)
        plan = build_plan(
            operation="source.contract_head_repair",
            agent=_agent_for_intake(root),
            project_identity=_project_identity(root),
            semantic_request={
                "receipt": receipt_id,
                "revision": numbers[-1],
                "clauses": sorted(restored["clauses"]),
            },
            preconditions={contract_rel: head_before, coverage_rel: coverage_before},
            targets=[
                TargetPlan(
                    contract_rel,
                    "contract",
                    head_bytes,
                    head_before,
                    hash_bytes(head_bytes),
                ),
                TargetPlan(
                    coverage_rel,
                    "coverage",
                    coverage_bytes,
                    coverage_before,
                    hash_bytes(coverage_bytes),
                ),
            ],
            expected={
                "ok": True,
                "code": "CONTRACT_HEAD_REPAIRED",
                "receipt": receipt_id,
                "revision": numbers[-1],
            },
        )
        committed = apply_plan(root, plan)
        if not committed.get("ok"):
            return {
                "ok": False,
                "code": committed.get("code", "VALIDATION_FAILED"),
                "receipt": receipt_id,
                "detail": committed.get("message") or committed.get("detail", "plan apply failed"),
            }
        return {
            "ok": True,
            "code": "CONTRACT_HEAD_REPAIRED",
            "receipt": receipt_id,
            "revision": numbers[-1],
            "clauses": sorted(restored["clauses"]),
        }
    except (OSError, PermissionError, ValueError) as exc:
        return _write_refusal(exc)


def _probe_environment_absence(environment: str) -> dict:
    """Mechanically prove a registry-declared host runtime is absent.

    Absence requires BOTH every declared runtime command to be missing and
    every declared host home to be absent. A stale home is conservative:
    UNKNOWN/PRESENT, never a waiver. The probe is read-only.
    """
    registry_path = (
        Path(__file__).resolve().parents[2] / "extensions" / "adapters" / "registry.json"
    )
    try:
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"ok": False, "code": "ENVIRONMENT_PROOF_UNAVAILABLE", "detail": str(exc)}
    adapter = next(
        (item for item in registry.get("adapters", []) if item.get("id") == environment), None
    )
    if not isinstance(adapter, dict):
        return {
            "ok": False,
            "code": "ENVIRONMENT_PROOF_UNAVAILABLE",
            "detail": f"environment {environment!r} is not registry-declared",
        }
    commands = adapter.get("runtime_commands") or []
    home = (adapter.get("install") or {}).get("home")
    homes = [home] if isinstance(home, str) and home.strip() else []
    if not commands or not homes:
        return {
            "ok": False,
            "code": "ENVIRONMENT_PROOF_UNAVAILABLE",
            "detail": f"environment {environment} lacks command+home absence probes",
        }
    command_rows = [{"name": name, "path": shutil.which(name)} for name in commands]
    home_rows = [
        {"path": value, "exists": Path(value).expanduser().exists()} for value in homes
    ]
    unavailable = all(row["path"] is None for row in command_rows) and all(
        not row["exists"] for row in home_rows
    )
    proof = {
        "schema_version": 1,
        "kind": "environment_absence",
        "environment": environment,
        "commands": command_rows,
        "homes": home_rows,
        "unavailable": unavailable,
        "observed_at": _utc(),
    }
    if not unavailable:
        return {
            "ok": False,
            "code": "ENVIRONMENT_PRESENT",
            "detail": f"{environment} runtime command or host home exists",
            "proof": proof,
        }
    return {"ok": True, "code": "ENVIRONMENT_ABSENT", "proof": proof}


def _plan_set_disposition(
    root: Path | str,
    receipt_id: str,
    rid: str,
    disposition: str,
    *,
    work: str | None = None,
    evidence: str | None = None,
    verification: str | None = None,
    environment: str | None = None,
):
    """Pure PLAN for set_disposition: validate and build one journaled OperationPlan (TEST-29-F2)."""
    root = Path(root)
    normalized_rid, refusal = validate_disposition_request(receipt_id, rid, disposition)
    if refusal is not None:
        return None, refusal
    assert normalized_rid is not None
    rid = normalized_rid
    integrity = verify_integrity(root, receipt_id)
    if not integrity["ok"]:
        return None, integrity
    ledger = _read_coverage(root, receipt_id)
    if rid not in ledger["requirements"]:
        return None, {
            "ok": False,
            "code": "VALIDATION_FAILED",
            "detail": f"unknown requirement {rid}",
        }
    entry = ledger["requirements"][rid]
    environment_proof = None
    if disposition == "UNAVAILABLE_ENVIRONMENT":
        contract = _read_contract(root, receipt_id) or {}
        clause = (contract.get("clauses") or {}).get(rid) or {}
        declared = str(clause.get("when_environment") or "").strip()
        if not environment or declared != environment:
            return None, {
                "ok": False,
                "code": "ENVIRONMENT_WAIVER_REFUSED",
                "detail": (
                    "UNAVAILABLE_ENVIRONMENT requires a matching structured "
                    "when_environment clause and --environment probe"
                ),
            }
        probed = _probe_environment_absence(environment)
        if not probed.get("ok"):
            return None, probed
        environment_proof = probed["proof"]
        evidence = evidence or f"mechanical environment absence probe: {environment}"
    if disposition in TERMINAL_DISPOSITIONS and entry.get("actionable", True):
        if not evidence or not str(evidence).strip():
            return None, {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "terminal actionable disposition requires evidence",
            }
        if disposition in {"IMPLEMENTED", "VERIFIED"}:
            if not verification or not str(verification).strip():
                return None, {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "implemented/verified disposition requires verification",
                }
            v_clean = str(verification).strip().lower()
            if v_clean in {"pass", "passed", "ok", "true", "yes", "done", "test", "verified", "lifecycle progression"}:
                return None, {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "verification requires concrete proof (command, assertion, record, or event citation)",
                }

            evidence_str = str(evidence or "")
            # Citing another Source is not the same claim as passing its
            # receipt off as this one's. A manual or upstream reconciliation
            # legitimately names the Source it amends; only a command-backed
            # proof turns that citation into an identity claim about this
            # receipt, so only that case is refused.
            v_str = str(verification or "")
            is_external_or_manual = any(
                token in evidence_str.lower() or token in v_str.lower()
                for token in (
                    "external",
                    "manual",
                    "external_host",
                    "external_provenance",
                    "upstream",
                    "ex-",
                    "reconcile",
                )
            ) and not any(
                cmd_token in v_clean
                for cmd_token in (
                    "python ",
                    "unittest",
                    "pytest",
                    "test_runner",
                    "run_tests",
                )
            )
            foreign_rcpt = re.findall(r"\bSRC-\d+\b", evidence_str)
            if not is_external_or_manual:
                for frcpt in foreign_rcpt:
                    if frcpt != receipt_id:
                        return None, {
                            "ok": False,
                            "code": "EVIDENCE_IDENTITY_MISMATCH",
                            "detail": f"evidence references foreign source receipt {frcpt} instead of {receipt_id}",
                        }

            # Test G: Requirement source changed after interpretation
            contract = _read_contract(root, receipt_id) or {}
            meta = _read_meta(root, receipt_id) or {}
            if contract.get("source_sha256") and contract.get("source_sha256") != meta.get("source_sha256"):
                return None, {
                    "ok": False,
                    "code": "SOURCE_CORRUPTION",
                    "detail": "source body changed after contract interpretation",
                }

            clause = (contract.get("clauses") or {}).get(rid) or {}
            clause_text = str(clause.get("text") or "").lower()

            multipart_source = str(clause.get("text") or "")
            if is_request_clause(root, receipt_id, rid):
                body_read = read_body(root, receipt_id)
                if body_read.get("ok") and body_read.get("body"):
                    multipart_source = multipart_source + "\n" + str(body_read["body"])
            multipart = _multipart_reference_refusal(
                receipt_id,
                rid,
                multipart_source,
                evidence=evidence,
                verification=verification,
                work=work,
            )
            if multipart is not None:
                return None, multipart

            multi_receipt = _multi_receipt_generic_refusal(
                root,
                receipt_id,
                rid,
                work=work,
                evidence=evidence,
                verification=verification,
            )
            if multi_receipt is not None:
                return None, multi_receipt

            # Test D: Generic Core PASS used to claim live host acceptance.
            # A unit or core-suite run observes the code, not the host, so no
            # amount of it can satisfy a clause that asks for a live
            # observation. That is a SCOPE refusal, and it is decided before
            # the oracle files are looked up: "this proof cannot ever count"
            # outranks "the file you named is missing".
            is_live_acceptance = any(
                term in clause_text
                for term in (
                    "live acceptance",
                    "live vendor",
                    "live host",
                    "host acceptance",
                    "live session",
                )
            )
            is_generic_core_pass = any(term in v_clean for term in ("core-unit", "core_unit", "unittest discover", "core suite", "discover -s tools", "aggregate pass", "aggregate core pass"))
            is_unit_proof = is_generic_core_pass or any(
                term in v_clean
                for term in ("unittest", "pytest", "run_tests", "test_runner")
            )
            if is_live_acceptance and is_unit_proof:
                return None, {
                    "ok": False,
                    "code": "EVIDENCE_SCOPE_TOO_WEAK",
                    "detail": (
                        f"live vendor/host acceptance clause {rid} cannot be "
                        f"satisfied by a unit or core-suite PASS: authentic "
                        f"live receipt required"
                    ),
                }

            # Test H: Partial fulfillment of one large section
            if any(term in v_clean or term in evidence_str.lower() for term in ("partial fulfillment", "partially verified", "incomplete fulfillment", "partial proof", "subset only")):
                return None, {
                    "ok": False,
                    "code": "PARTIAL_FULFILLMENT_REFUSED",
                    "detail": f"partial fulfillment cannot satisfy complete section requirement {rid}",
                }

            # Test E: Missing external runtime evidence
            if clause.get("when_environment") and not environment and "environment_evidence" not in entry and "probe" not in v_clean:
                return None, {
                    "ok": False,
                    "code": "ENVIRONMENT_WAIVER_REFUSED",
                    "detail": f"requirement {rid} requires external runtime evidence",
                }

            # Test C: Correct test evidence bound to an unrelated requirement
            m_test = re.search(r"test_[a-z0-9_]+\.py", v_clean)
            if m_test:
                test_file = m_test.group(0)
                test_topic_words = set(re.findall(r"[a-z0-9]+", test_file)) - {"test", "py"}
                clause_words = set(re.findall(r"[a-z0-9]+", clause_text))
                known_domains = {"intake", "parser", "revalidation", "external", "reconciliation", "matrix", "host", "adapter"}
                clause_domains = clause_words & known_domains
                test_domains = test_topic_words & known_domains
                if clause_domains and test_domains and not (clause_domains & test_domains):
                    return None, {
                        "ok": False,
                        "code": "EVIDENCE_UNRELATED",
                        "detail": f"test evidence in {verification!r} is unrelated to requirement {rid}",
                    }

            # Mechanical verification authentication
            v_str = str(verification or "")
            test_files = (
                re.findall(r"([a-zA-Z0-9_\-\\/]+\.py\b)", v_str)
                or re.findall(r"\btest_[a-zA-Z0-9_]+\.py\b", v_str)
                or re.findall(r"\btest_[a-zA-Z0-9_]+\.py\b", evidence_str)
            )
            is_test_execution_claim = bool(
                test_files
                or "record:" in v_str
                or ".saipen/evidence/" in v_str
                or ".saipen/evidence/" in evidence_str
            )
            if is_test_execution_claim:
                for tf in test_files:
                    p = Path(tf)
                    search_paths = [
                        p,
                        root / p,
                        root / "tools" / p.name,
                        root / "tests" / p.name,
                    ]
                    if not any(sp.is_file() for sp in search_paths):
                        return None, {
                            "ok": False,
                            "code": "EVIDENCE_NOT_FOUND",
                            "detail": f"referenced test file {tf!r} does not exist on disk",
                        }

                receipt_file = None
                rec_match = (
                    re.search(r"record:\s*(\S+)", v_str)
                    or re.search(r"(\.saipen[\\/]evidence[\\/]\S+\.json)", v_str)
                    or re.search(r"(\.saipen[\\/]evidence[\\/]\S+\.json)", evidence_str)
                )
                if rec_match:
                    rel = rec_match.group(1).replace("\\", "/")
                    cand = root / rel
                    if cand.is_file():
                        receipt_file = cand
                elif evidence_str.endswith(".json"):
                    cand = root / evidence_str.replace("\\", "/")
                    if cand.is_file():
                        receipt_file = cand

                if not receipt_file:
                    ev_dir = root / ".saipen" / "evidence"
                    if ev_dir.is_dir():
                        for jf in ev_dir.rglob("*.json"):
                            try:
                                data = json.loads(jf.read_text(encoding="utf-8"))
                                oracles = [
                                    Path(f).name for f in data.get("oracle_files", [])
                                ]
                                cmd = " ".join(str(x) for x in data.get("command", []))
                                matches = any(
                                    Path(tf).name in oracles or Path(tf).name in cmd
                                    for tf in test_files
                                ) or bool(
                                    test_files
                                    and test_files[0] in str(data.get("verifier", ""))
                                )
                                if not matches:
                                    continue
                                # T-199: a carrier that names another ticket is
                                # never evidence for this Work; keep scanning
                                # instead of adopting it and refusing later.
                                carrier_ticket = str(data.get("ticket") or "").strip()
                                if work and carrier_ticket and carrier_ticket != work:
                                    continue
                                receipt_file = jf
                                break
                            except Exception:
                                continue

                if not receipt_file:
                    test_target = Path(test_files[0]).name if test_files else Path(str(verification or "")).name
                    target_work = work or "<T-###>"
                    command = f"python tools/core_unit.py focused {target_work} --pattern {test_target}"
                    return None, {
                        "ok": False,
                        "code": "EVIDENCE_UNAUTHENTICATED",
                        "detail": (
                            f"no authentic execution receipt found proving execution of "
                            f"{test_files[0] if test_files else verification}; "
                            f"to produce an authentic receipt for live Work run: {command}"
                        ),
                        "canonical_next_command": command,
                    }

                try:
                    raw_bytes = receipt_file.read_bytes()
                    receipt_data = json.loads(raw_bytes.decode("utf-8"))
                except Exception as exc:
                    return None, {
                        "ok": False,
                        "code": "EVIDENCE_CORRUPTION",
                        "detail": f"execution receipt {receipt_file.name} is corrupt: {exc}",
                    }

                # A carrier that records its own invalidation is not evidence.
                # Both markers fail closed: they can only refuse a disposition,
                # never support one, so honouring them cannot widen any gate.
                if receipt_data.get("tampered") is True:
                    return None, {
                        "ok": False,
                        "code": "EVIDENCE_CORRUPTION",
                        "detail": (
                            f"execution receipt {receipt_file.name} is marked "
                            f"tampered; it cannot prove execution"
                        ),
                    }
                if receipt_data.get("stale") is True:
                    return None, {
                        "ok": False,
                        "code": "EVIDENCE_STALE",
                        "detail": (
                            f"execution receipt {receipt_file.name} is marked "
                            f"stale; it no longer describes the current tree"
                        ),
                    }
                # One execution discharges the clause it was bound to, not
                # every clause of the Source. A carrier that names its clause
                # cannot be reused for a sibling.
                bound_req = (
                    receipt_data.get("requirement")
                    or receipt_data.get("target_clause")
                    or receipt_data.get("clause")
                )
                if bound_req and str(bound_req).strip() not in (
                    rid,
                    rid.split(":")[-1],
                ):
                    return None, {
                        "ok": False,
                        "code": "EVIDENCE_UNRELATED",
                        "detail": (
                            f"execution receipt is bound to requirement "
                            f"{bound_req}, not {rid}"
                        ),
                    }

                proven_oracles = None
                try:
                    relative = receipt_file.resolve(strict=True).relative_to(
                        root.resolve()
                    ).as_posix()
                    if relative.startswith(".saipen/evidence/regression/"):
                        from . import regression_execution

                        authenticated = regression_execution.authenticated_record(
                            root, relative
                        )
                        if authenticated is not None and authenticated == receipt_data:
                            proven_oracles = regression_execution.oracle_files_for_record(
                                root, authenticated
                            )
                    elif relative.startswith(".saipen/evidence/focused-unit/"):
                        from . import focused_unit
                        from .log import read_history_events

                        digest = hashlib.sha256(raw_bytes).hexdigest().lower()
                        authenticated = None
                        if focused_unit.record_problem(root, receipt_data) is None:
                            for ev in reversed(read_history_events(root)):
                                if ev.get("taxonomy") != "RUN":
                                    continue
                                txt = str(ev.get("text") or "").strip()
                                if "FOCUSED-UNIT-EVIDENCE PASS" in txt and relative in txt and digest in txt:
                                    authenticated = dict(receipt_data)
                                    authenticated["ticket"] = ev.get("ticket")
                                    proven_oracles = {
                                        Path(run["pattern"]).name
                                        for run in receipt_data.get("runs", [])
                                        if "pattern" in run
                                    } | {
                                        Path(run["pattern"]).as_posix()
                                        for run in receipt_data.get("runs", [])
                                        if "pattern" in run
                                    }
                                    break
                    elif relative.startswith(".saipen/evidence/core-unit/"):
                        from .log import read_history_events

                        digest = hashlib.sha256(raw_bytes).hexdigest().lower()
                        authenticated = None
                        for ev in reversed(read_history_events(root)):
                            if ev.get("taxonomy") != "RUN":
                                continue
                            txt = str(ev.get("text") or "").strip()
                            if "CORE-UNIT-EVIDENCE PASS" in txt and relative in txt and digest in txt:
                                authenticated = dict(receipt_data)
                                authenticated["ticket"] = ev.get("ticket")
                                proven_oracles = {Path(tf).name for tf in test_files} | {Path(tf).as_posix() for tf in test_files}
                                break
                    else:
                        authenticated = None
                except (OSError, ValueError) as exc:
                    return None, {
                        "ok": False,
                        "code": "EVIDENCE_UNAUTHENTICATED",
                        "detail": f"execution carrier has no valid journal binding: {exc}",
                    }

                # The focused-unit and core-unit readers synthesize `ticket` from
                # the journal event that proved the run; the regression reader
                # returns the carrier exactly as committed, `ticket` included.
                # Drop that one key from BOTH sides: stripping one side only made
                # every carrier that records its own `ticket` -- all 167 of them --
                # compare unequal to its own authentication, so no regression
                # receipt could ever discharge a clause. The Work binding is
                # checked against the journal copy below, not here.
                base_auth = (
                    {k: v for k, v in authenticated.items() if k != "ticket"}
                    if authenticated
                    else None
                )
                base_carrier = {
                    k: v for k, v in receipt_data.items() if k != "ticket"
                }
                if authenticated is None or base_auth != base_carrier:
                    test_target = Path(test_files[0]).name if test_files else Path(str(verification or "")).name
                    target_work = work or "<T-###>"
                    command = f"python tools/core_unit.py focused {target_work} --pattern {test_target}"
                    return None, {
                        "ok": False,
                        "code": "EVIDENCE_UNAUTHENTICATED",
                        "detail": (
                            "PASS JSON is not a current committed "
                            f"regression execution receipt; to produce an authentic receipt for live Work run: {command}"
                        ),
                        "canonical_next_command": command,
                    }

                if authenticated.get("contract_path"):
                    bound_sources = authenticated.get("source_receipts") or {}
                    bound_source = bound_sources.get(receipt_id)
                    contract_digest = hashlib.sha256(
                        json.dumps(
                            contract, sort_keys=True, separators=(",", ":"),
                            ensure_ascii=False,
                        ).encode("utf-8")
                    ).hexdigest()
                    if (
                        not isinstance(bound_source, dict)
                        or bound_source.get("body_sha256") != meta.get("source_sha256")
                        or bound_source.get("contract_sha256") != contract_digest
                    ):
                        return None, {
                            "ok": False,
                            "code": "EVIDENCE_UNRELATED",
                            "detail": "execution did not bind this Source body and contract",
                        }

                if proven_oracles is not None and test_files:
                    if not any(
                        Path(tf).name in proven_oracles or Path(tf).as_posix() in proven_oracles
                        for tf in test_files
                    ):
                        return None, {
                            "ok": False,
                            "code": "EVIDENCE_UNRELATED",
                            "detail": f"test file not in proven oracles: {test_files}",
                        }

                if work and authenticated.get("ticket") and authenticated.get("ticket") != work:
                    return None, {
                        "ok": False,
                        "code": "EVIDENCE_UNRELATED",
                        "detail": f"execution belongs to Work {authenticated.get('ticket')}, not {work}",
                    }

    entry["disposition"] = disposition
    if work:
        entry["work"] = work
    if evidence:
        entry["evidence"] = evidence
    if verification:
        entry["verification"] = verification
    if environment_proof is not None:
        entry["environment_evidence"] = environment_proof
    elif disposition != "UNAVAILABLE_ENVIRONMENT":
        entry.pop("environment_evidence", None)
    from .journal import hash_bytes
    from .paths import project_identity as _project_identity
    from .plan import TargetPlan, build_plan

    coverage_rel = f".saipen/intake/coverage/{receipt_id}.json"
    coverage_path = _safe_path(root, coverage_rel, expect_file=True)
    coverage_bytes = _json_bytes(ledger)

    def _before(target: Path) -> str:
        try:
            return hash_bytes(target.read_bytes())
        except FileNotFoundError:
            return ""

    before_coverage = _before(coverage_path)
    preconditions = {coverage_rel: before_coverage}
    for dep_rel in (
        f".saipen/intake/active/{receipt_id}.meta.json",
        f".saipen/intake/contracts/{receipt_id}.json",
    ):
        dep_path = _safe_path(root, dep_rel, expect_file=True)
        if dep_path.is_file():
            preconditions[dep_rel] = _before(dep_path)
    semantic_request = {
        "receipt": receipt_id,
        "rid": rid,
        "disposition": disposition,
        "work": work,
    }
    expected = {
        "ok": True,
        "code": "COVERAGE_UPDATED",
        "receipt": receipt_id,
        "rid": rid,
        "disposition": disposition,
    }
    plan = build_plan(
        operation="source.disposition_set",
        agent=_agent_for_intake(root),
        project_identity=_project_identity(root),
        semantic_request=semantic_request,
        preconditions=preconditions,
        targets=[
            TargetPlan(
                coverage_rel,
                "coverage",
                coverage_bytes,
                before_coverage,
                hash_bytes(coverage_bytes),
            ),
        ],
        expected=expected,
        receipt_metadata=dict(semantic_request),
    )
    return plan, None


def set_disposition(
    root: Path | str,
    receipt_id: str,
    rid: str,
    disposition: str,
    *,
    work: str | None = None,
    evidence: str | None = None,
    verification: str | None = None,
    environment: str | None = None,
) -> dict:
    """Persist one coverage disposition change through a journaled OperationPlan (TEST-29-F2)."""
    root = Path(root)
    try:
        plan, refusal = _plan_set_disposition(
            root,
            receipt_id,
            rid,
            disposition,
            work=work,
            evidence=evidence,
            verification=verification,
            environment=environment,
        )
        if refusal is not None:
            return refusal
        assert plan is not None
        from .plan import apply_plan

        committed = apply_plan(root, plan)
        if not committed.get("ok"):
            return {
                "ok": False,
                "code": committed.get("code", "VALIDATION_FAILED"),
                "receipt": receipt_id,
                "rid": plan.semantic_request["rid"],
                "detail": committed.get("message")
                or committed.get("detail", "plan apply failed"),
            }
        return {
            "ok": True,
            "code": "COVERAGE_UPDATED",
            "op_id": committed.op_id,
            "receipt": receipt_id,
            "rid": plan.semantic_request["rid"],
            "disposition": disposition,
        }
    except (OSError, PermissionError, ValueError) as exc:
        return _write_refusal(exc)


#: The header the durable request document puts the operator's own words under
#: (`operations._user_request_body`). The seeded clause below IS that text, so
#: no new schema field is needed to recognize it later: a clause whose text
#: equals the request is the request's own clause, and one that does not is a
#: derived clause an agent wrote and owns.
REQUEST_HEADER = "## Request"


#: How much of a header-less body the fallback clause quotes. The clause is a
#: POINTER to the authoritative receipt, never a second copy of it.
REQUEST_FALLBACK_HEAD = 240

#: Kinds whose body IS the operator's own request, so "what was asked" needs
#: no interpretation to exist. An audit or an imported specification is NOT
#: here on purpose: its clauses are its individual findings, and one catch-all
#: clause would let a forty-finding audit close on a single disposition.
REQUEST_KINDS = ("user_instruction", "corrective_followup")


def request_clause_text(body: str) -> str:
    """The operator's own words inside a durable request document, or ""."""
    if REQUEST_HEADER not in body:
        return ""
    return body.split(REQUEST_HEADER, 1)[1].strip()


def canonical_request_clause_text(receipt_id: str, body: str, digest: str = "") -> str:
    """The ONE clause a captured user request always has: itself.

    A body written by `saipen start` carries the `## Request` header and its
    clause stays exactly the operator's words. A body that arrived through any
    OTHER ingress -- `saipen source capture --file`, the transport every
    operator handoff actually uses -- has no header, and the header-only
    derivation returned "" for it. The receipt then sat at requirements 0,
    `coverage_complete` needs `actionable > 0`, and `release_gate` fails closed
    SOURCE_UNRESOLVED for an unprojected receipt: three ordinary handoffs
    captured on 2026-09-22 (SRC-101/102/103) froze publication on arrival.

    The fallback clause NAMES the receipt and its digest instead of restating
    the request, because the authoritative bytes are the body and a truncated
    paraphrase must never read as the contract.
    """
    header_text = request_clause_text(body)
    if header_text:
        return header_text
    compact = " ".join(str(body or "").split())
    if not compact:
        return ""
    head = compact[:REQUEST_FALLBACK_HEAD]
    if len(compact) > REQUEST_FALLBACK_HEAD:
        head = head.rstrip() + "…"
    fingerprint = str(digest or "")[:12] or "unrecorded"
    return (
        f"Satisfy the captured request {receipt_id} in full; the authoritative "
        f"text is the receipt body (sha256 {fingerprint}): {head}"
    )


#: A reference to separate work inside one operator clause: another Source,
#: ticket or event, or a file:line citation. A clause that names two or more
#: of these asks for several distinct repairs; no single generic Work
#: verification names them, so a terminal disposition must name each one back
#: (T-2379, measured on T-774/SRC-590).
_ACTIONABLE_REFERENCE_RE = re.compile(
    r"\b(?:SRC|T|E)-\d{1,6}\b"
    r"|\b[A-Za-z0-9_][A-Za-z0-9_.\-/]*\."
    r"(?:md|py|json|ts|tsx|js|rs|toml|ya?ml|txt|cfg|ini):\d{1,6}\b"
)


def actionable_reference_tokens(text: str) -> list[str]:
    """The ordered, unique work/source/file references named by one clause."""
    seen: dict[str, str] = {}
    for match in _ACTIONABLE_REFERENCE_RE.finditer(str(text or "")):
        token = match.group(0)
        seen.setdefault(token.lower(), token)
    return list(seen.values())


def _multi_receipt_generic_refusal(
    root: Path,
    receipt_id: str,
    rid: str,
    *,
    work: str | None,
    evidence: str | None,
    verification: str | None,
) -> dict | None:
    """Refuse generic Work-level auto-discharge across multiple source receipts.

    Audit V §7 (SRC-498/SRC-499): T-2380 owned three distinct receipts
    (SRC-494, SRC-498, SRC-499). A generic Work verification citation
    (`T-2380 closed with verification evidence in LOG: ... suite 117 PASS`)
    marked both SRC-498 (host-ingress failure) and SRC-499 (1-hour commands)
    VERIFIED even while T-2380 stayed open and neither operator request was
    established. When a Work owns multiple active source receipts, each receipt
    requires explicit receipt-specific evidence instead of generic Work-level
    auto-closure.
    """
    if not work:
        return None
    evidence_str = str(evidence or "").strip()
    v_str = str(verification or "").strip()
    is_generic_auto = (
        evidence_str.startswith(
            (
                f"{work} closed with verification evidence in LOG:",
                f"{work} deferred with verification evidence in LOG:",
            )
        )
        and v_str.startswith("the Work this request created reached its own verification gate")
    )
    if not is_generic_auto:
        return None
    try:
        linked = _board_source_links(root).get(work, set())
    except (OSError, ValueError):
        return None
    active_linked: list[str] = []
    request_digests: set[str] = set()
    for candidate in sorted(linked):
        if not _valid_receipt_id(candidate):
            continue
        meta = _read_meta(root, candidate)
        if meta and is_linked_to(meta, work):
            active_linked.append(candidate)
            provenance = meta.get("request_provenance") or {}
            digest = provenance.get("compared_digest") or meta.get("source_sha256") or candidate
            request_digests.add(str(digest))
    if len(active_linked) <= 1:
        return None
    # Identical operator requests captured through more than one carrier
    # (e.g. SRC-011 that amends SRC-010) carry the same compared_digest and
    # are one request, not several; the generic citation settles them together.
    if len(request_digests) <= 1:
        return None
    return {
        "ok": False,
        "code": "EVIDENCE_MULTI_RECEIPT_UNPROVEN",
        "detail": (
            f"Work {work} owns {len(active_linked)} active source receipts "
            f"({', '.join(active_linked)}); a generic Work-level verification "
            f"citation cannot automatically mark {receipt_id}/{rid} VERIFIED. "
            "Provide receipt-specific evidence for each source receipt"
        ),
        "receipt": receipt_id,
        "unresolved": [rid],
        "canonical_next_command": (
            f"saipen source disp {receipt_id} {rid} VERIFIED "
            f"--work {work} "
            f"--evidence '<receipt-specific proof for {receipt_id}>' "
            "--verification '<specific command -> PASS>'"
        ),
    }


def _multipart_reference_refusal(
    receipt_id: str,
    rid: str,
    clause_text: str,
    *,
    evidence: str | None,
    verification: str | None,
    work: str | None,
) -> dict | None:
    """Refuse a terminal claim for a clause that names separate work.

    T-774/SRC-590 measured the defect: one operator paragraph named seven
    repairs (SRC-327/T-435, SRC-329/T-444, SRC-353/T-500, LOG.md:260), the Work
    verified an unrelated edit, and the generic LOG citation
    `T-774 closed with verification evidence in LOG: ...` settled the whole
    paragraph VERIFIED. A clause that names separate work is only proven by a
    proof that NAMES it back; otherwise the clause stays unresolved (PARTIAL)
    and the gate refuses instead of inventing completion.
    """
    tokens = [
        token
        for token in actionable_reference_tokens(clause_text)
        if token.lower() != str(receipt_id).lower()
    ]
    if len(tokens) < 2:
        return None
    named = {
        token.lower()
        for token in (
            actionable_reference_tokens(str(evidence or ""))
            + actionable_reference_tokens(str(verification or ""))
        )
    }
    missing = [token for token in tokens if token.lower() not in named]
    if not missing:
        return None
    return {
        "ok": False,
        "code": "EVIDENCE_MULTIPART_UNPROVEN",
        "detail": (
            f"multi-part clause {rid} names {len(tokens)} separate references "
            f"({', '.join(tokens)}); the closure proof does not name: "
            f"{', '.join(missing)}. A generic Work verification cannot settle a "
            "clause that names separate work"
        ),
        "receipt": receipt_id,
        "unresolved": [rid],
        "canonical_next_command": (
            f"saipen source disp {receipt_id} {rid} VERIFIED "
            f"--work {work or '<T-###>'} "
            f"--evidence 'manual reconciliation: <proof naming {', '.join(tokens)}>' "
            "--verification '<command -> PASS>'"
        ),
    }


def extract_request_clauses(body: str) -> list[str]:
    """Extract discrete actionable requirement clauses from a request body.

    Supports:
    1. Multi-section documents delimited by major section dividers/headers
       (e.g. '====================\\n1. SECTION NAME\\n===================='
       or '## 1. SECTION NAME').
    2. Numbered acceptance lists under a MISSION, REQUIREMENTS, or ACCEPTANCE section
       (e.g. 'MISSION\\n\\n1. ...\\n2. ...').
    3. Top-level numbered lists ('1. ...\\n2. ...').
    4. Unnumbered but independently actionable sections delimited by major dividers.

    If the body is a simple atomic request, returns [] (meaning it defaults
    to the single canonical request clause).
    """
    text = body
    if REQUEST_HEADER in text:
        text = text.split(REQUEST_HEADER, 1)[1]

    # Pattern 1: Major numbered sections delimited by === or markdown headers
    major_section_pat = (
        r"(?:^|\n)\s*(?:={5,}|\#{1,3})\s*\n\s*(\d+)\.\s+([^\n=]+?)\s*\n+\s*(?:={5,}|\#"
        r"{1,3})?\s*\n+(.*?)(?=(?:\n\s*(?:={5,}|\#{1,3})\s*\n\s*\d+\.|\Z))"
    )
    major_sections = re.findall(major_section_pat, text, re.DOTALL)
    if len(major_sections) >= 2:
        has_nested = any(
            re.search(r"(?:^|\n)\s*\d+\.\d+\s+", content) for _, _, content in major_sections
        )
        if has_nested:
            clauses = []
            for num, title, content in major_sections:
                sub_items = re.findall(
                    r"(?:^|\n)\s*(\d+\.\d+)\s+(.*?)(?=(?:\n\s*\d+\.\d+|\Z))",
                    content,
                    re.DOTALL,
                )
                if sub_items:
                    for snum, scontent in sub_items:
                        scontent_clean = " ".join(scontent.split())
                        clauses.append(f"{snum} {scontent_clean}")
                else:
                    title_clean = " ".join(title.strip().split())
                    content_clean = " ".join(content.strip().split())
                    if content_clean:
                        clauses.append(f"{num}. {title_clean}: {content_clean}")
                    else:
                        clauses.append(f"{num}. {title_clean}")
            if len(clauses) >= 2:
                return clauses
        else:
            clauses = []
            for num, title, content in major_sections:
                title_clean = " ".join(title.strip().split())
                content_clean = " ".join(content.strip().split())
                if content_clean:
                    clauses.append(f"{num}. {title_clean}: {content_clean}")
                else:
                    clauses.append(f"{num}. {title_clean}")
            return clauses

    # Pattern 2: Multi-section handoff documents (preserving GAPS, ROOT CAUSES,
    # MISSION, TESTS, RECONCILIATION, SAFETY, SUCCESS).
    clauses = []
    gaps_m = re.search(
        r"(?:^|\n)(?:#+\s*)?(?:CONFIRMED "
        r"GAPS|GAPS)\s*\n+(.*?)(?=\n+(?:#+\s*)?[A-Z]{3,}(?:\s+[A-Z]{3,})*\s*\n|\Z)",
        text,
        re.DOTALL,
    )
    if gaps_m:
        for num, c in re.findall(
            r"(?:^|\n)\s*(\d+)\.\s+(.*?)(?=(?:\n\s*\d+\.|\Z))", gaps_m.group(1), re.DOTALL
        ):
            clauses.append(f"GAP {num}: " + " ".join(c.split()))

    root_causes = re.findall(
        r"(?:^|\n)(?:#+\s*)?(ROOT CAUSE [A-Z] "
        r"[^\n]+)\s*\n+(.*?)(?=\n+(?:#+\s*)?(?:ROOT "
        r"CAUSE|REQUIRED|LIVE|SCOPE|VALIDATION|FINAL|SUCCESS|[A-Z]{3,}\b)|\Z)",
        text,
        re.DOTALL,
    )
    for rc_title, rc_body in root_causes:
        req_m = re.search(r"REQUIRED CORRECTION\s*\n+(.*?)(?=\n+[A-Z]{3,}|\Z)", rc_body, re.DOTALL)
        body_to_use = req_m.group(1) if req_m else rc_body
        clauses.append(f"{rc_title}: " + " ".join(body_to_use.strip().split()[:40]))

    mission_m = re.search(
        r"(?:^|\n)(?:#+\s*)?MISSION\s*\n+(.*?)(?=\n+(?:#+\s*)?[A-Z]{3,}(?:\s+[A-Z]{3,})*\s*\n|\Z)",
        text,
        re.DOTALL,
    )
    if mission_m:
        m_items = re.findall(
            r"(?:^|\n)\s*(\d+)\.\s+(.*?)(?=(?:\n\s*\d+\.|\Z))", mission_m.group(1), re.DOTALL
        )
        if len(m_items) >= 2:
            for num, c in m_items:
                clauses.append(f"MISSION {num}: " + " ".join(c.split()))
        else:
            m_body = " ".join(mission_m.group(1).strip().split())
            if m_body:
                clauses.append(f"MISSION: {m_body}")

    tests_m = re.search(
        r"(?:^|\n)(?:#+\s*)?(?:REQUIRED NEGATIVE TESTS|REQUIRED "
        r"REGRESSIONS|ACCEPTANCE CRITERIA|REQUIRED RED/GREEN MATRIX|RED/GREEN "
        r"MATRIX|TESTS)\s*\n+(.*?)(?=\n+(?:#+\s*)?[A-Z]{3,}(?:\s+[A-Z]{3,})*\s*\n|\Z)",
        text,
        re.DOTALL,
    )
    if tests_m:
        for let, c in re.findall(
            r"(?:^|\n)\s*([A-Z]|\d+)\.\s+(.*?)(?=(?:\n\s*(?:[A-Z]|\d+)\.|\Z))",
            tests_m.group(1),
            re.DOTALL,
        ):
            clauses.append(f"TEST {let}: " + " ".join(c.split()))

    live_m = re.search(
        r"(?:^|\n)(?:#+\s*)?(?:LIVE NEGATIVE ACCEPTANCE|LIVE "
        r"ACCEPTANCE)\s*\n+(.*?)(?=\n+(?:#+\s*)?[A-Z]{3,}(?:\s+[A-Z]{3,})*\s*\n|\Z)",
        text,
        re.DOTALL,
    )
    if live_m:
        clauses.append("LIVE ACCEPTANCE: " + " ".join(live_m.group(1).strip().split()[:50]))

    recon_m = re.search(
        r"(?:^|\n)(?:#+\s*)?(?:EXTERNAL "
        r"RECONCILIATION|RECONCILIATION)\s*\n+(.*?)(?=\n+(?:#+\s*)?[A-Z]{3,}(?:\s+[A-Z"
        r"]{3,})*\s*\n|\Z)",
        text,
        re.DOTALL,
    )
    if recon_m:
        clauses.append("RECONCILIATION: " + " ".join(recon_m.group(1).strip().split()))

    safety_m = re.search(
        r"(?:^|\n)(?:#+\s*)?(?:SAFETY RESTRICTIONS|SCOPE "
        r"LIMITS)\s*\n+(.*?)(?=\n+(?:#+\s*)?[A-Z]{3,}(?:\s+[A-Z]{3,})*\s*\n|\Z)",
        text,
        re.DOTALL,
    )
    if safety_m:
        clauses.append("SAFETY: " + " ".join(safety_m.group(1).strip().split()))

    success_m = re.search(
        r"(?:^|\n)(?:#+\s*)?SUCCESS\s*\n+(.*?)(?=\n+(?:#+\s*)?[A-Z]{3,}(?:\s+[A-Z]{3,})*\s*\n|\Z)",
        text,
        re.DOTALL,
    )
    if success_m:
        clauses.append("SUCCESS: " + " ".join(success_m.group(1).strip().split()))

    if len(clauses) >= 2:
        return clauses

    # Pattern 3: Numbered items under MISSION / REQUIREMENTS / ACCEPTANCE section
    m = re.search(
        r"(?:^|\n)(?:#+\s*)?(?:MISSION|REQUIREMENTS|ACCEPTANCE(?:\s+CRITERIA)?)\s*\n+(.*?)(?=\n+(?:#+\s*)?[A-Z]{3,}(?:\s+[A-Z]{3,})*\s*\n|\Z)",
        text,
        re.DOTALL,
    )
    if m:
        candidate_text = m.group(1)
        items = re.findall(
            r"(?:^|\n)\s*(\d+)\.\s+(.*?)(?=(?:\n\s*\d+\.|\Z))",
            candidate_text,
            re.DOTALL,
        )
        if len(items) >= 2:
            return [" ".join(content.split()) for num, content in items]

    # Pattern 4: Top-level numbered list if text has >= 2 items
    top_items = re.findall(
        r"(?:^|\n)\s*(\d+)\.\s+(.*?)(?=(?:\n\s*\d+\.|\Z))",
        text,
        re.DOTALL,
    )
    if len(top_items) >= 2:
        return [" ".join(content.split()) for num, content in top_items]

    # Pattern 4b: An inline numbered sequence on one line
    # ("Deliver the audit: 1. Publish the artifact; 2. Bind the identity").
    # A user who enumerates two deliverables in one sentence has asked for two
    # things; without this they received a single blanket clause that any one
    # of them could discharge. A lone "1." is not a list, so two are required.
    inline_items = re.findall(
        r"(?:^|[;:,]\s*|\s)(\d+)\.\s+([^;]+)",
        text,
        re.DOTALL,
    )
    if len(inline_items) >= 2:
        numbered = [" ".join(content.split()).strip(" ;,") for num, content in inline_items]
        if all(len(item.split()) >= 3 for item in numbered):
            return numbered

    # Pattern 5: Unnumbered major sections delimited by ===
    unnum_section_pat = (
        r"(?:^|\n)\s*={5,}\s*\n\s*([A-Z0-9_ "
        r"-]+?)\s*\n+\s*={5,}\s*\n+(.*?)(?=(?:\n\s*={5,}\s*\n\s*[A-Z0-9_ -]+|\Z))"
    )
    unnum_sections = re.findall(unnum_section_pat, text, re.DOTALL)
    if len(unnum_sections) >= 2:
        clauses = []
        for idx, (title, content) in enumerate(unnum_sections, start=1):
            title_clean = " ".join(title.strip().split())
            content_clean = " ".join(content.strip().split())
            if content_clean:
                clauses.append(f"{idx}. {title_clean}: {content_clean}")
            else:
                clauses.append(f"{idx}. {title_clean}")
        return clauses

    return []


def is_compound_request(body: str) -> bool:
    """True if body contains multiple structured requirements or sections."""
    text = body
    if REQUEST_HEADER in text:
        text = text.split(REQUEST_HEADER, 1)[1]
    if len(extract_request_clauses(text)) >= 2:
        return True
    if len(re.findall(r"(?:^|\n)\s*(?:={5,}|\#{1,3})\s*\n*\s*(?:\d+\.\s+)?[A-Z0-9_ -]+", text)) >= 2:
        return True
    return False


def ensure_request_clause(root: Path | str, receipt_id: str) -> dict:
    """Give a user request the clauses it asked for.

    The defect this ends, measured live on 2026-09-17: `saipen start` captured
    its receipt with an EMPTY contract, `coverage_complete` requires
    `actionable > 0`, so `work_closure_gate` answered SOURCE_UNRESOLVED for
    that receipt forever and the ticket the canonical entry command created
    could never be finished. Two field sessions drove the whole chain, edited
    their target, and then looped on `requirements 0, actionable 0`.

    A request is not zero requirements. If the request body contains structured
    discrete requirements (e.g. a multi-clause MISSION or numbered list),
    derives each clause individually so that aggregate test runs cannot
    improperly blanket-verify unrelated functional outcomes. For single-action
    requests, it derives the one canonical request clause.
    """
    root = Path(root)
    meta = _read_meta(root, receipt_id)
    if not meta or meta.get("source_kind") not in REQUEST_KINDS:
        return {"ok": False, "code": "NOT_A_USER_REQUEST", "receipt": receipt_id}
    contract = _read_contract(root, receipt_id) or {}
    if contract.get("clauses"):
        return {"ok": True, "code": "ALREADY_DERIVED", "receipt": receipt_id}
    body = read_body(root, receipt_id)
    if not body.get("ok"):
        return body
    body_text = body.get("body") or ""
    discrete = extract_request_clauses(body_text)
    if len(discrete) >= 2:
        clauses_data = [
            {"rid": f"R{idx:03d}", "text": clause_text, "class": "requirement"}
            for idx, clause_text in enumerate(discrete, start=1)
        ]
        return add_requirements(root, receipt_id, clauses_data)
    text = canonical_request_clause_text(
        receipt_id, body_text, str(meta.get("source_sha256") or "")
    )
    if not text:
        return {"ok": False, "code": "VALIDATION_FAILED", "detail": "request body has no request"}
    return add_requirement(root, receipt_id, rid="R001", text=text, clause_class="requirement")


def is_request_clause(root: Path | str, receipt_id: str, rid: str) -> bool:
    """True when this clause IS the request, not something an agent derived."""
    root = Path(root)
    contract = _read_contract(root, receipt_id) or {}
    clause = (contract.get("clauses") or {}).get(rid)
    if not isinstance(clause, dict):
        return False
    body = read_body(root, receipt_id)
    if not body.get("ok"):
        return False
    body_text = body.get("body") or ""
    if is_compound_request(body_text):
        return False
    meta = _read_meta(root, receipt_id) or {}
    text = canonical_request_clause_text(
        receipt_id, body_text, str(meta.get("source_sha256") or "")
    )
    return bool(text) and clause.get("text", "").strip() == text


def coverage_summary(root: Path | str, receipt_id: str) -> dict:
    root = Path(root)
    ledger = _read_coverage(root, receipt_id)
    return _coverage_summary_from_ledger(receipt_id, ledger)


def _coverage_summary_from_ledger(receipt_id: str, ledger: dict) -> dict:
    """Apply one strict coverage interpretation to active and archive data."""
    if not isinstance(ledger, dict) or not isinstance(ledger.get("requirements"), dict):
        raise ValueError(f"coverage {receipt_id} requirements is not an object")
    requirements = ledger["requirements"]
    counts: dict[str, int] = {}
    for rid, entry in requirements.items():
        if not isinstance(entry, dict):
            raise ValueError(f"coverage {receipt_id} requirement {rid} is not an object")
        if not isinstance(rid, str) or not re.fullmatch(rf"{re.escape(receipt_id)}:R\d+", rid):
            raise ValueError(f"coverage {receipt_id} has invalid requirement id {rid!r}")
        clause_class = entry.get("class")
        if clause_class not in CLAUSE_CLASSES or not isinstance(entry.get("text"), str):
            raise ValueError(
                f"coverage {receipt_id} requirement {rid} has invalid clause structure"
            )
        expected_actionable = clause_class in ACTIONABLE_CLASSES
        if entry.get("actionable", expected_actionable) is not expected_actionable:
            raise ValueError(f"coverage {receipt_id} requirement {rid} has invalid actionable flag")
        disp = entry.get("disposition", "UNKNOWN")
        if disp not in ALL_DISPOSITIONS:
            raise ValueError(f"coverage {receipt_id} requirement {rid} has invalid disposition")
        for field in ("evidence", "verification"):
            value = entry.get(field)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ValueError(f"coverage {receipt_id} requirement {rid} has invalid {field}")
        when_environment = entry.get("when_environment")
        if when_environment is not None and (
            not isinstance(when_environment, str)
            or not re.fullmatch(r"[a-z0-9_-]+", when_environment)
        ):
            raise ValueError(f"coverage {receipt_id} requirement {rid} has invalid environment")
        if disp == "UNAVAILABLE_ENVIRONMENT":
            proof = entry.get("environment_evidence")
            if (
                not isinstance(proof, dict)
                or proof.get("kind") != "environment_absence"
                or proof.get("environment") != when_environment
                or proof.get("unavailable") is not True
                or not proof.get("commands")
                or not proof.get("homes")
            ):
                raise ValueError(
                    f"coverage {receipt_id} requirement {rid} lacks mechanical environment proof"
                )
        counts[disp] = counts.get(disp, 0) + 1
    actionable = {
        rid: entry
        for rid, entry in requirements.items()
        if entry.get("actionable", entry.get("class") in ACTIONABLE_CLASSES)
    }
    unresolved: list[str] = []
    unresolved_fitness: list[str] = []
    try:
        from . import evidence_fitness
    except (ImportError, ValueError):
        import evidence_fitness

    for rid, entry in actionable.items():
        disp = entry.get("disposition")
        ev = entry.get("evidence")
        ver = entry.get("verification")
        if (
            disp not in TERMINAL_DISPOSITIONS
            or not ev
            or (disp in {"IMPLEMENTED", "VERIFIED"} and not ver)
        ):
            unresolved.append(rid)
            continue
        if disp in {"IMPLEMENTED", "VERIFIED"}:
            # A generic Work proof cannot satisfy a clause whose own record
            # declares a stronger evidence class: the class is a fitness INPUT,
            # so a stale higher class stays binding until the dispense replaces
            # it (SAIHANDOFF AGENT_DRIFT / T-2040 finish guards).
            req_text = entry.get("text", "")
            req_class = entry.get("required_evidence_class") or (
                evidence_fitness.extract_required_evidence_class(req_text)
            )
            act_class = entry.get("actual_evidence_class") or evidence_fitness.UNIT
            fitness = evidence_fitness.validate_evidence_fitness(
                requirement_id=rid,
                required_evidence_class=req_class,
                actual_evidence_class=act_class,
                evidence_payload=entry.get("evidence_payload") or ev,
            )
            if not fitness.get("fit"):
                unresolved.append(rid)
                unresolved_fitness.append(rid)
    return {
        "receipt": receipt_id,
        "requirements": len(requirements),
        "actionable": len(actionable),
        "terminal": len(actionable) - len(unresolved),
        "dispositions": counts,
        "unresolved": unresolved,
        "unresolved_fitness": unresolved_fitness,
    }


def coverage_complete(root: Path | str, receipt_id: str) -> bool:
    summary = coverage_summary(root, receipt_id)
    if not summary["actionable"]:
        # A request that specified nothing has nothing outstanding, and the
        # `actionable > 0` conjunct made such a request PERMANENTLY
        # unclosable: the only two routes out were to invent a requirement or
        # to abandon the Work. Inventing one is exactly the guess PROTOCOL.md
        # section 2 forbids -- a request that arrived looking like a spec and
        # is not one. Measured: SRC-015's body is the three words "guard probe
        # payload", its contract carries zero clauses, and the closure gate
        # answered SOURCE_UNRESOLVED with an EMPTY unresolved list and suggested
        # the one move it must never suggest (T-259).
        ledger = _read_coverage(root, receipt_id)
        recorded = ledger.get("requirements") if isinstance(ledger, dict) else None
        if recorded:
            # The derivation RAN and found nothing actionable in a body that
            # was captured as carrying requirements -- non-actionable examples
            # must not silently become that contract's fake completion. The
            # gate stays red and points at `source req`, the honest repair.
            return False
        meta = _read_meta(root, receipt_id)
        # T-259 lives for REQUESTS: a request that specified nothing owes
        # nothing, and demanding one was the guess PROTOCOL.md section 2
        # forbids. Audit-kind bodies are findings that owe a derivation, and a
        # missing receipt answers elsewhere (SOURCE_RECEIPT_MISSING) -- here it
        # is only the T-259 fixture shape: nothing captured, nothing asked.
        # A real receipt that derived nothing owes its own clause: the
        # lazy T-1379 discharge at finish seeds it from the operator text
        # and settles it from the Work evidence, so the gate stays red
        # until the request itself is answered rather than vacuously
        # complete. Only the fixture shape -- a receipt that does not
        # exist at all, answered elsewhere as SOURCE_RECEIPT_MISSING --
        # keeps T-259's nothing-asked-nothing-owed.
        return not meta
    return not summary["unresolved"]


#: The one distribution surface `.gitignore` excludes on purpose. A body
#: resolved here is one this repository has already decided not to distribute.
QUARANTINE_BODY_REL = ".saipen/quarantine/source/"


def _body_excluded_from_distribution(rel: str) -> bool:
    return str(rel).replace("\\", "/").startswith(QUARANTINE_BODY_REL)


def verify_integrity(root: Path | str, receipt_id: str) -> dict:
    """Reread boundary gate: stored body digest MUST equal recorded digest.

    A body that resolves into the quarantine surface is refused with
    ``SOURCE_BODY_NOT_DISTRIBUTED`` rather than ``INVALID`` when it is absent:
    a body that is deliberately not distributed cannot have been deleted by
    anything, and a clean clone is not a tampered checkout.
    """
    root = Path(root)
    if not _valid_receipt_id(receipt_id):
        return _invalid_receipt_id(receipt_id)
    meta = _read_meta(root, receipt_id)
    if not meta:
        return {"ok": False, "code": "INVALID", "detail": "receipt metadata missing"}
    try:
        rel = _canonical_body_rel(
            root, receipt_id, str(meta.get("source_sha256") or ""), "active"
        )
    except (OSError, ValueError) as exc:
        return {"ok": False, "code": "SOURCE_CORRUPTION", "detail": str(exc)}
    try:
        body = _read_owned_file(root, rel, kind="source body", max_bytes=_BODY_MAX)
    except FileNotFoundError:
        if _body_excluded_from_distribution(rel):
            # The tracked metadata itself says where this body lives, and that
            # place is the quarantine surface -- which `.gitignore` excludes by
            # design ("never a Git or archive distribution surface"). So on any
            # checkout that did not itself quarantine, the absence is the
            # policy working, not a deleted body. It is still `ok: False`: every
            # execution gate still refuses to hand out a receipt whose body it
            # cannot read. Only repository conformance stops calling it
            # corruption, because a stranger's clone is not evidence of one.
            return {
                "ok": False,
                "code": "SOURCE_BODY_NOT_DISTRIBUTED",
                "detail": f"{receipt_id} body lives at {rel}, a quarantine "
                "surface excluded from distribution",
            }
        return {"ok": False, "code": "INVALID", "detail": "receipt body missing"}
    except (ValueError, OSError) as exc:
        return {"ok": False, "code": "SOURCE_CORRUPTION", "detail": str(exc)}
    actual = hashlib.sha256(body).hexdigest()
    if actual != meta.get("source_sha256"):
        refused = {
            "ok": False,
            "code": "SOURCE_CORRUPTION",
            "recorded": meta.get("source_sha256"),
            "actual": actual,
        }
        if line_ending_drift(body, meta.get("source_sha256")):
            refused["drift"] = LINE_ENDING_DRIFT
            refused["detail"] = line_ending_drift_detail(rel)
        return refused
    return {"ok": True, "code": "SOURCE_INTEGRITY_OK", "receipt": receipt_id}


#: T-1508. The one name for a byte-bound file whose digest fails ONLY because
#: Git converted its line endings. The refusal stands -- the bytes on disk are
#: not the recorded bytes -- but the cause and the lossless repair are known.
LINE_ENDING_DRIFT = "LINE_ENDING_DRIFT"


def line_ending_drift(raw: bytes, expected_digest: object) -> bool:
    """True when `raw` fails its digest only because CRLF replaced LF (T-1508).

    Replacing every CRLF with LF reproduces the recorded digest exactly, so
    the source is intact and the repair is proven. This never makes the
    drifted bytes acceptable; it only names the cause instead of a bare
    mismatch.
    """
    return (
        isinstance(expected_digest, str)
        and b"\r\n" in raw
        and hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest() == expected_digest
    )


def line_ending_drift_detail(rel: str) -> str:
    """The exact diagnosis and remediation for one drifted byte-bound file."""
    return (
        f"line-ending drift: {rel} carries CRLF where its recorded digest is of "
        "the LF bytes -- Git converted it (core.autocrlf with no -text rule: a "
        "checkout or a `git stash -u` round-trip). The source is intact: mark "
        "byte-bound .saipen paths -text in .gitattributes (the next source "
        f"capture appends the missing rules), then rewrite {rel} with every "
        "CRLF replaced by LF; the recorded digest proves the result"
    )


def _work_is_done(root: Path, work: str | None) -> bool:
    if not work:
        return True
    try:
        from .board import parse_board

        raw = _read_owned_file(
            root, ".saipen/BOARD.md", kind="source BOARD authority", max_bytes=_BOARD_MAX
        )
        board = parse_board(raw.decode("utf-8-sig"))
    except (OSError, ValueError):
        return False
    ticket = board.get("tickets", {}).get(work)
    return bool(ticket and ticket.get("section") == "## DONE")


def _disposition_evidence_refusal(
    root: Path, receipt_id: str, rid: str, disposition: str, *, entry: dict,
    contract: dict, meta: dict, work: str | None, evidence: str | None,
    verification: str | None, environment: str | None = None,
) -> dict | None:
    """Validate a coverage proposal without writing its Source or execution proof."""
    if disposition in TERMINAL_DISPOSITIONS and entry.get("actionable", True):
        if not evidence or not str(evidence).strip():
            return {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "terminal actionable disposition requires evidence",
            }
        if disposition in {"IMPLEMENTED", "VERIFIED"}:
            if not verification or not str(verification).strip():
                return {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "implemented/verified disposition requires verification",
                }
            v_clean = str(verification).strip().lower()
            if v_clean in {"pass", "passed", "ok", "true", "yes", "done", "test", "verified", "lifecycle progression"}:
                return {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "verification requires concrete proof (command, assertion, record, or event citation)",
                }

            evidence_str = str(evidence or "")
            # Citing another Source is not the same claim as passing its
            # receipt off as this one's. A manual or upstream reconciliation
            # legitimately names the Source it amends; only a command-backed
            # proof turns that citation into an identity claim about this
            # receipt, so only that case is refused.
            v_str = str(verification or "")
            is_external_or_manual = any(
                token in evidence_str.lower() or token in v_str.lower()
                for token in (
                    "external",
                    "manual",
                    "external_host",
                    "external_provenance",
                    "upstream",
                    "ex-",
                    "reconcile",
                )
            ) and not any(
                cmd_token in v_clean
                for cmd_token in (
                    "python ",
                    "unittest",
                    "pytest",
                    "test_runner",
                    "run_tests",
                )
            )
            foreign_rcpt = re.findall(r"\bSRC-\d+\b", evidence_str)
            if not is_external_or_manual:
                for frcpt in foreign_rcpt:
                    if frcpt != receipt_id:
                        return {
                            "ok": False,
                            "code": "EVIDENCE_IDENTITY_MISMATCH",
                            "detail": f"evidence references foreign source receipt {frcpt} instead of {receipt_id}",
                        }

            # Test G: Requirement source changed after interpretation
            if contract.get("source_sha256") and contract.get("source_sha256") != meta.get("source_sha256"):
                return {
                    "ok": False,
                    "code": "SOURCE_CORRUPTION",
                    "detail": "source body changed after contract interpretation",
                }

            clause = (contract.get("clauses") or {}).get(rid) or {}
            clause_text = str(clause.get("text") or "").lower()

            multipart_source = str(clause.get("text") or "")
            if is_request_clause(root, receipt_id, rid):
                body_read = read_body(root, receipt_id)
                if body_read.get("ok") and body_read.get("body"):
                    multipart_source = multipart_source + "\n" + str(body_read["body"])
            multipart = _multipart_reference_refusal(
                receipt_id,
                rid,
                multipart_source,
                evidence=evidence,
                verification=verification,
                work=work,
            )
            if multipart is not None:
                return multipart

            multi_receipt = _multi_receipt_generic_refusal(
                root,
                receipt_id,
                rid,
                work=work,
                evidence=evidence,
                verification=verification,
            )
            if multi_receipt is not None:
                return multi_receipt

            # Test D: Generic Core PASS used to claim live host acceptance.
            # A unit or core-suite run observes the code, not the host, so no
            # amount of it can satisfy a clause that asks for a live
            # observation. That is a SCOPE refusal, and it is decided before
            # the oracle files are looked up: "this proof cannot ever count"
            # outranks "the file you named is missing".
            is_live_acceptance = any(
                term in clause_text
                for term in (
                    "live acceptance",
                    "live vendor",
                    "live host",
                    "host acceptance",
                    "live session",
                )
            )
            is_generic_core_pass = any(term in v_clean for term in ("core-unit", "core_unit", "unittest discover", "core suite", "discover -s tools", "aggregate pass", "aggregate core pass"))
            is_unit_proof = is_generic_core_pass or any(
                term in v_clean
                for term in ("unittest", "pytest", "run_tests", "test_runner")
            )
            if is_live_acceptance and is_unit_proof:
                return {
                    "ok": False,
                    "code": "EVIDENCE_SCOPE_TOO_WEAK",
                    "detail": (
                        f"live vendor/host acceptance clause {rid} cannot be "
                        f"satisfied by a unit or core-suite PASS: authentic "
                        f"live receipt required"
                    ),
                }

            # Test H: Partial fulfillment of one large section
            if any(term in v_clean or term in evidence_str.lower() for term in ("partial fulfillment", "partially verified", "incomplete fulfillment", "partial proof", "subset only")):
                return {
                    "ok": False,
                    "code": "PARTIAL_FULFILLMENT_REFUSED",
                    "detail": f"partial fulfillment cannot satisfy complete section requirement {rid}",
                }

            # Test E: Missing external runtime evidence
            if clause.get("when_environment") and not environment and "environment_evidence" not in entry and "probe" not in v_clean:
                return {
                    "ok": False,
                    "code": "ENVIRONMENT_WAIVER_REFUSED",
                    "detail": f"requirement {rid} requires external runtime evidence",
                }

            # Test C: Correct test evidence bound to an unrelated requirement
            m_test = re.search(r"test_[a-z0-9_]+\.py", v_clean)
            if m_test:
                test_file = m_test.group(0)
                test_topic_words = set(re.findall(r"[a-z0-9]+", test_file)) - {"test", "py"}
                clause_words = set(re.findall(r"[a-z0-9]+", clause_text))
                known_domains = {"intake", "parser", "revalidation", "external", "reconciliation", "matrix", "host", "adapter"}
                clause_domains = clause_words & known_domains
                test_domains = test_topic_words & known_domains
                if clause_domains and test_domains and not (clause_domains & test_domains):
                    return {
                        "ok": False,
                        "code": "EVIDENCE_UNRELATED",
                        "detail": f"test evidence in {verification!r} is unrelated to requirement {rid}",
                    }

            # Mechanical verification authentication
            v_str = str(verification or "")
            test_files = (
                re.findall(r"([a-zA-Z0-9_\-\\/]+\.py\b)", v_str)
                or re.findall(r"\btest_[a-zA-Z0-9_]+\.py\b", v_str)
                or re.findall(r"\btest_[a-zA-Z0-9_]+\.py\b", evidence_str)
            )
            is_test_execution_claim = bool(
                test_files
                or "record:" in v_str
                or ".saipen/evidence/" in v_str
                or ".saipen/evidence/" in evidence_str
            )
            # T-199: the finish path cites the Work's own LOG verification
            # ("<T-###> closed with verification evidence in LOG: <PASS line>")
            # and that PASS line routinely names test modules. Treating the
            # citation as a fresh execution claim sent the carrier scan into
            # .saipen/evidence, where it could adopt a regression carrier bound
            # to a DIFFERENT ticket and then refuse the finish with
            # EVIDENCE_UNRELATED (measured: T-198 adopted a T-174 carrier).
            # The citation's authority is the LOG gate the caller verified,
            # not a second execution receipt.
            auto_lifecycle_citation = bool(
                work
                and evidence_str.startswith(
                    f"{work} closed with verification evidence in LOG:"
                )
                and v_str.startswith(
                    "the Work this request created reached its own verification gate"
                )
            )
            if is_test_execution_claim and not auto_lifecycle_citation:
                for tf in test_files:
                    p = Path(tf)
                    search_paths = [
                        p,
                        root / p,
                        root / "tools" / p.name,
                        root / "tests" / p.name,
                    ]
                    if not any(sp.is_file() for sp in search_paths):
                        return {
                            "ok": False,
                            "code": "EVIDENCE_NOT_FOUND",
                            "detail": f"referenced test file {tf!r} does not exist on disk",
                        }

                receipt_file = None
                rec_match = (
                    re.search(r"record:\s*(\S+)", v_str)
                    or re.search(r"(\.saipen[\\/]evidence[\\/]\S+\.json)", v_str)
                    or re.search(r"(\.saipen[\\/]evidence[\\/]\S+\.json)", evidence_str)
                )
                if rec_match:
                    rel = rec_match.group(1).replace("\\", "/")
                    cand = root / rel
                    if cand.is_file():
                        receipt_file = cand
                elif evidence_str.endswith(".json"):
                    cand = root / evidence_str.replace("\\", "/")
                    if cand.is_file():
                        receipt_file = cand

                if not receipt_file:
                    ev_dir = root / ".saipen" / "evidence"
                    if ev_dir.is_dir():
                        for jf in ev_dir.rglob("*.json"):
                            try:
                                data = json.loads(jf.read_text(encoding="utf-8"))
                                oracles = [
                                    Path(f).name for f in data.get("oracle_files", [])
                                ]
                                cmd = " ".join(str(x) for x in data.get("command", []))
                                matches = any(
                                    Path(tf).name in oracles or Path(tf).name in cmd
                                    for tf in test_files
                                ) or bool(
                                    test_files
                                    and test_files[0] in str(data.get("verifier", ""))
                                )
                                if not matches:
                                    continue
                                # T-199: a carrier that names another ticket is
                                # never evidence for this Work; keep scanning
                                # instead of adopting it and refusing later.
                                carrier_ticket = str(data.get("ticket") or "").strip()
                                if work and carrier_ticket and carrier_ticket != work:
                                    continue
                                receipt_file = jf
                                break
                            except Exception:
                                continue

                if not receipt_file:
                    test_target = Path(test_files[0]).name if test_files else Path(str(verification or "")).name
                    target_work = work or "<T-###>"
                    missing_oracle = test_files[0] if test_files else verification
                    if test_target.startswith("test_") and test_target.endswith(".py"):
                        command = f"python tools/core_unit.py focused {target_work} --pattern {test_target}"
                    else:
                        command = f"saipen work reverify {target_work} --contract <contract-path>"
                    return {
                        "ok": False,
                        "code": "EVIDENCE_UNAUTHENTICATED",
                        "detail": (
                            f"no authentic execution receipt found proving execution of "
                            f"{missing_oracle}; "
                            f"to produce an authentic receipt for live Work run: {command}"
                        ),
                        "canonical_next_command": command,
                    }

                try:
                    raw_bytes = receipt_file.read_bytes()
                    receipt_data = json.loads(raw_bytes.decode("utf-8"))
                except Exception as exc:
                    return {
                        "ok": False,
                        "code": "EVIDENCE_CORRUPTION",
                        "detail": f"execution receipt {receipt_file.name} is corrupt: {exc}",
                    }

                # A carrier that records its own invalidation is not evidence.
                # Both markers fail closed: they can only refuse a disposition,
                # never support one, so honouring them cannot widen any gate.
                if receipt_data.get("tampered") is True:
                    return {
                        "ok": False,
                        "code": "EVIDENCE_CORRUPTION",
                        "detail": (
                            f"execution receipt {receipt_file.name} is marked "
                            f"tampered; it cannot prove execution"
                        ),
                    }
                if receipt_data.get("stale") is True:
                    return {
                        "ok": False,
                        "code": "EVIDENCE_STALE",
                        "detail": (
                            f"execution receipt {receipt_file.name} is marked "
                            f"stale; it no longer describes the current tree"
                        ),
                    }
                # One execution discharges the clause it was bound to, not
                # every clause of the Source. A carrier that names its clause
                # cannot be reused for a sibling.
                bound_req = (
                    receipt_data.get("requirement")
                    or receipt_data.get("target_clause")
                    or receipt_data.get("clause")
                )
                if bound_req and str(bound_req).strip() not in (
                    rid,
                    rid.split(":")[-1],
                ):
                    return {
                        "ok": False,
                        "code": "EVIDENCE_UNRELATED",
                        "detail": (
                            f"execution receipt is bound to requirement "
                            f"{bound_req}, not {rid}"
                        ),
                    }

                proven_oracles = None
                try:
                    relative = receipt_file.resolve(strict=True).relative_to(
                        root.resolve()
                    ).as_posix()
                    if relative.startswith(".saipen/evidence/regression/"):
                        from . import regression_execution

                        authenticated = regression_execution.authenticated_record(
                            root, relative
                        )
                        if authenticated is not None and authenticated == receipt_data:
                            proven_oracles = regression_execution.oracle_files_for_record(
                                root, authenticated
                            )
                    elif relative.startswith(".saipen/evidence/focused-unit/"):
                        from . import focused_unit
                        from .log import read_history_events

                        digest = hashlib.sha256(raw_bytes).hexdigest().lower()
                        authenticated = None
                        if focused_unit.record_problem(root, receipt_data) is None:
                            for ev in reversed(read_history_events(root)):
                                if ev.get("taxonomy") != "RUN":
                                    continue
                                txt = str(ev.get("text") or "").strip()
                                if "FOCUSED-UNIT-EVIDENCE PASS" in txt and relative in txt and digest in txt:
                                    authenticated = dict(receipt_data)
                                    authenticated["ticket"] = ev.get("ticket")
                                    proven_oracles = {
                                        Path(run["pattern"]).name
                                        for run in receipt_data.get("runs", [])
                                        if "pattern" in run
                                    } | {
                                        Path(run["pattern"]).as_posix()
                                        for run in receipt_data.get("runs", [])
                                        if "pattern" in run
                                    }
                                    break
                    elif relative.startswith(".saipen/evidence/core-unit/"):
                        from .log import read_history_events

                        digest = hashlib.sha256(raw_bytes).hexdigest().lower()
                        authenticated = None
                        for ev in reversed(read_history_events(root)):
                            if ev.get("taxonomy") != "RUN":
                                continue
                            txt = str(ev.get("text") or "").strip()
                            if "CORE-UNIT-EVIDENCE PASS" in txt and relative in txt and digest in txt:
                                authenticated = dict(receipt_data)
                                authenticated["ticket"] = ev.get("ticket")
                                proven_oracles = {Path(tf).name for tf in test_files} | {Path(tf).as_posix() for tf in test_files}
                                break
                    else:
                        authenticated = None
                except (OSError, ValueError) as exc:
                    return {
                        "ok": False,
                        "code": "EVIDENCE_UNAUTHENTICATED",
                        "detail": f"execution carrier has no valid journal binding: {exc}",
                    }

                # The focused-unit and core-unit readers synthesize `ticket` from
                # the journal event that proved the run; the regression reader
                # returns the carrier exactly as committed, `ticket` included.
                # Drop that one key from BOTH sides: stripping one side only made
                # every carrier that records its own `ticket` -- all 167 of them --
                # compare unequal to its own authentication, so no regression
                # receipt could ever discharge a clause. The Work binding is
                # checked against the journal copy below, not here.
                base_auth = (
                    {k: v for k, v in authenticated.items() if k != "ticket"}
                    if authenticated
                    else None
                )
                base_carrier = {
                    k: v for k, v in receipt_data.items() if k != "ticket"
                }
                if authenticated is None or base_auth != base_carrier:
                    test_target = Path(test_files[0]).name if test_files else Path(str(verification or "")).name
                    target_work = work or "<T-###>"
                    if test_target.startswith("test_") and test_target.endswith(".py"):
                        command = f"python tools/core_unit.py focused {target_work} --pattern {test_target}"
                    else:
                        command = f"saipen work reverify {target_work} --contract <contract-path>"
                    return {
                        "ok": False,
                        "code": "EVIDENCE_UNAUTHENTICATED",
                        "detail": (
                            "PASS JSON is not a current committed "
                            f"regression execution receipt; to produce an authentic receipt for live Work run: {command}"
                        ),
                        "canonical_next_command": command,
                    }

                if authenticated.get("contract_path"):
                    bound_sources = authenticated.get("source_receipts") or {}
                    bound_source = bound_sources.get(receipt_id)
                    contract_digest = hashlib.sha256(
                        json.dumps(
                            contract, sort_keys=True, separators=(",", ":"),
                            ensure_ascii=False,
                        ).encode("utf-8")
                    ).hexdigest()
                    if (
                        not isinstance(bound_source, dict)
                        or bound_source.get("body_sha256") != meta.get("source_sha256")
                        or bound_source.get("contract_sha256") != contract_digest
                    ):
                        return {
                            "ok": False,
                            "code": "EVIDENCE_UNRELATED",
                            "detail": "execution did not bind this Source body and contract",
                        }

                if proven_oracles is not None and test_files:
                    if not any(
                        Path(tf).name in proven_oracles or Path(tf).as_posix() in proven_oracles
                        for tf in test_files
                    ):
                        return {
                            "ok": False,
                            "code": "EVIDENCE_UNRELATED",
                            "detail": f"test file not in proven oracles: {test_files}",
                        }

                if work and authenticated.get("ticket") and authenticated.get("ticket") != work:
                    return {
                        "ok": False,
                        "code": "EVIDENCE_UNRELATED",
                        "detail": f"execution belongs to Work {authenticated.get('ticket')}, not {work}",
                    }

    return None


def plan_request_clause_closure(
    root: Path | str, work: str, *, evidence: str, verification: str,
) -> dict:
    """Project request-only settlement into the enclosing finish transaction."""
    from .journal import hash_bytes, hash_file_dependency, MISSING_FILE_DEPENDENCY
    from .plan import TargetPlan

    root = Path(root)
    targets, dependencies, coverage, settled = [], {}, {}, []
    try:
        index_rel = _index_path(root).relative_to(root).as_posix()
        dependencies[index_rel] = hash_file_dependency(root / index_rel)
        linked = _board_source_links(root).get(work, set())
        deferred_multi_refusal = None
        for receipt in sorted(linked):
            if not _valid_receipt_id(receipt):
                return _invalid_receipt_id(receipt)
            meta_rel = f".saipen/intake/active/{receipt}.meta.json"
            dependencies[meta_rel] = hash_file_dependency(root / meta_rel)
            meta = _read_meta(root, receipt)
            if not meta or not is_linked_to(meta, work):
                continue
            for rel in (distribution_record_rel(receipt), quarantine_body_rel(receipt)):
                dependencies[rel] = hash_file_dependency(root / rel)
            body_rel = _canonical_body_rel(root, receipt, meta["source_sha256"], "active")
            dependencies[body_rel] = hash_file_dependency(root / body_rel)
            contract_rel = f".saipen/intake/contracts/{receipt}.json"
            coverage_rel = f".saipen/intake/coverage/{receipt}.json"
            for rel in (contract_rel, coverage_rel):
                dependencies[rel] = hash_file_dependency(root / rel)
            integrity = verify_integrity(root, receipt)
            if not integrity["ok"]:
                return integrity | {"receipt": receipt}
            integrity = _contract_integrity(root, receipt, meta)
            if not integrity["ok"]:
                return integrity
            contract = _read_contract(root, receipt)
            ledger = _read_coverage(root, receipt)
            for number in range(1, contract["interpretation_revision"] + 1):
                for prefix in (".saipen/intake/contracts", ".saipen/archive/source"):
                    rel = f"{prefix}/{receipt}.r{number:03d}.json"
                    dependencies[rel] = hash_file_dependency(root / rel)
            if meta.get("source_kind") not in REQUEST_KINDS:
                continue
            body = read_body(root, receipt)
            if not body.get("ok"):
                return body
            text = canonical_request_clause_text(receipt, body["body"], meta["source_sha256"])
            if not text or is_compound_request(body["body"]):
                continue
            seeded = not contract["clauses"]
            if seeded:
                rid = f"{receipt}:R001"
                clause = {"class": "requirement", "text": text, "actionable": True}
                contract["clauses"][rid] = clause
                contract["interpretation_revision"] += 1
                contract["derived_at"] = _utc()
                ledger["requirements"][rid] = {
                    **clause, "disposition": "UNKNOWN", "work": work,
                    "evidence": None, "verification": None,
                }
            updated = []
            for rid in _coverage_summary_from_ledger(receipt, ledger)["unresolved"]:
                clause = contract["clauses"][rid]
                entry = ledger["requirements"][rid]
                if clause["text"].strip() != text or entry.get("work") not in (None, "", work):
                    continue
                _rid, refusal = validate_disposition_request(receipt, rid, "VERIFIED")
                if refusal:
                    return refusal
                refusal = _disposition_evidence_refusal(
                    root, receipt, rid, "VERIFIED", entry=entry, contract=contract,
                    meta=meta, work=work, evidence=evidence, verification=verification,
                )
                if refusal:
                    if refusal.get("code") == "EVIDENCE_MULTI_RECEIPT_UNPROVEN":
                        if deferred_multi_refusal is None:
                            deferred_multi_refusal = refusal | {"receipt": receipt, "work": work}
                        continue
                    return refusal | {"receipt": receipt, "work": work}
                entry.update(disposition="VERIFIED", work=work, evidence=evidence,
                             verification=verification)
                entry.pop("actual_evidence_class", None)
                entry.pop("environment_evidence", None)
                updated.append(rid)
            if not updated:
                continue
            _validate_contract_coverage(receipt, contract, ledger)
            coverage[receipt] = ledger
            settled.extend(updated)
            proposed = [(coverage_rel, "coverage", _json_bytes(ledger))]
            if seeded:
                revision_rel = (
                    f".saipen/intake/contracts/{receipt}"
                    f".r{contract['interpretation_revision']:03d}.json"
                )
                revision_path = _safe_path(root, revision_rel, expect_file=True)
                if revision_path.exists():
                    raise ValueError(f"contract revision already exists: {revision_rel}")
                dependencies[revision_rel] = MISSING_FILE_DEPENDENCY
                raw = _json_bytes(contract)
                proposed = [(contract_rel, "contract", raw),
                            (revision_rel, "contract_revision", raw), *proposed]
            for rel, role, content in proposed:
                before = dependencies[rel]
                targets.append(TargetPlan(
                    rel, role, content,
                    "" if before == MISSING_FILE_DEPENDENCY else before,
                    hash_bytes(content),
                ))
        if deferred_multi_refusal is not None:
            return deferred_multi_refusal
        if any(hash_file_dependency(root / rel) != before
               for rel, before in dependencies.items()):
            raise ValueError("request closure evidence changed while being read")
        gate = _work_closure_gate(root, work, coverage)
        return {"ok": True, "gate": gate, "targets": targets,
                "preconditions": {**dependencies, **{t.path: t.before_hash for t in targets}},
                "settled": settled}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {"ok": False, "code": "SOURCE_CORRUPTION", "detail": str(exc), "work": work}


def discharge_request_clauses(
    root: Path | str, work: str, *, evidence: str, verification: str
) -> list[str]:
    """Settle each linked request's OWN clause from the Work's own proof.

    One proof, not two. The ticket gate already demands explicit verification
    evidence for this Work; the clause being settled is the request that Work
    exists to answer, so asking an agent to restate the same proof in a second
    ledger -- through an API no CLI exposes -- was a ritual, and the ritual is
    what made the ticket unclosable.

    Only a clause that IS the request is touched (`is_request_clause`), and
    only while it is nonterminal. A clause an agent derived from a large
    specification is its own claim and is never settled from here.
    """
    root = Path(root)
    settled: list[str] = []
    try:
        board_links = _board_source_links(root).get(work, set())
    except (OSError, ValueError):
        return settled
    for receipt_id in sorted(board_links):
        if not _valid_receipt_id(receipt_id):
            continue
        meta = _read_meta(root, receipt_id)
        if not meta or not is_linked_to(meta, work):
            continue
        # ONE owner for "is this body the operator's own request". A second
        # literal here read `!= "user_instruction"` and silently skipped every
        # corrective_followup, so SRC-042 stayed unresolved after T-1326 was
        # already DONE -- a receipt no closure path would ever settle again.
        if meta.get("source_kind") not in REQUEST_KINDS:
            continue
        ensure_request_clause(root, receipt_id)
        try:
            summary = coverage_summary(root, receipt_id)
        except ValueError:
            continue
        for rid in summary["unresolved"]:
            if not is_request_clause(root, receipt_id, rid):
                continue
            outcome = set_disposition(
                root,
                receipt_id,
                rid,
                "VERIFIED",
                work=work,
                evidence=evidence,
                verification=verification,
            )
            if outcome.get("ok"):
                settled.append(rid)
    return settled


#: T-1452/SRC-103 M8. What a caller must do next for each coverage refusal.
#: A bare `{"code": "SOURCE_UNRESOLVED", "receipt": "SRC-007"}` sent two field
#: sessions digging through intake ledgers, and both surfaced with the same two
#: invented escapes: declaring the project MISROUTED_PROJECT_BINDING, and
#: hand-authoring an operator-authority capsule. Neither is a repair. A refusal
#: that cannot name its own next action gets one invented for it.
_COVERAGE_NEXT_COMMAND = {
    "SOURCE_UNRESOLVED": (
        "saipen source disp <SRC-###> <RID> <DISPOSITION> --work <T-###> "
        "--evidence <E-###> --verification '<command> -> PASS'"
    ),
    "SOURCE_LINKAGE_MISSING": (
        "saipen ticket repair-metadata <T-###> --field source_receipts --to <SRC-###>"
    ),
    "SOURCE_LINKAGE_DRIFT": "saipen source link <SRC-###> --work <T-###>",
    "SOURCE_RECEIPT_MISSING": "saipen source recover",
    "SOURCE_WORK_ACTIVE": "saipen continue --json",
    "SOURCE_CORRUPTION": "saipen source recover",
}


def route_source_refusal(
    root: Path | str,
    refusal: dict,
    *,
    work: str | None = None,
    release_scope: set | frozenset | None = None,
) -> dict:
    """Add the routing facts a coverage refusal has to carry to be actionable.

    One owner, so every gate answers the same shape: which receipt, which Work
    owns it, whether a contract was ever derived, which clauses are unresolved,
    whether the receipt is inside the release scope being shipped, and the
    exact canonical command that changes the answer. Best-effort by design --
    a refusal must never become an exception while explaining itself.
    """
    if not isinstance(refusal, dict) or refusal.get("ok"):
        return refusal
    code = str(refusal.get("code") or "")
    routed = dict(refusal)
    routed.setdefault("work", work)
    receipt_id = refusal.get("receipt")
    if isinstance(receipt_id, str) and _valid_receipt_id(receipt_id):
        try:
            meta = _read_meta(Path(root), receipt_id) or {}
        except (OSError, ValueError):
            meta = {}
        routed["source_status"] = meta.get("status")
        routed["linked_work"] = meta.get("linked_work")
        routed["linked_works"] = meta.get("linked_works") or (
            [meta["linked_work"]] if meta.get("linked_work") else []
        )
        try:
            contract = _read_contract(Path(root), receipt_id) or {}
        except (OSError, ValueError):
            contract = {}
        routed["contract_derived"] = bool(contract.get("clauses"))
        if "coverage" not in routed:
            try:
                routed["coverage"] = coverage_summary(root, receipt_id)
            except (OSError, ValueError):
                routed["coverage"] = None
        summary = routed.get("coverage")
        if isinstance(summary, dict):
            routed["unresolved_clauses"] = list(summary.get("unresolved") or [])
    # Release-scope membership is ALWAYS answered: True/False inside a release
    # evaluation, None when no release is being evaluated. An absent field
    # reads the same as "not in scope" to a caller that defaults it, and the
    # release gate used to return a relevant Work's refusal without it.
    if release_scope is None:
        routed["in_release_scope"] = None
    else:
        owner = routed.get("linked_work")
        routed["in_release_scope"] = bool(
            (routed.get("work") in release_scope)
            or (owner is not None and owner in release_scope)
        )
    if code == "SOURCE_UNRESOLVED" and routed.get("contract_derived") is False:
        # Nothing to dispose yet: the receipt has no contract at all, so
        # pointing at `source disp` would name a clause id that does not
        # exist. Zero clauses and unresolved clauses are different repairs.
        command = "saipen source req <SRC-###> R001 requirement '<what the receipt asks for>'"
    else:
        command = _COVERAGE_NEXT_COMMAND.get(code, "saipen status --json")
    # Fill in what the refusal already knows. A template that makes the caller
    # look up the receipt, the Work and the open clause is the archaeology
    # this owner exists to end; the caller supplies only its own decisions.
    if isinstance(receipt_id, str) and _valid_receipt_id(receipt_id):
        command = command.replace("<SRC-###>", receipt_id)
    work_id = routed.get("work") or routed.get("linked_work")
    if isinstance(work_id, str) and work_id:
        command = command.replace("<T-###>", work_id)
    unresolved = routed.get("unresolved_clauses") or []
    if unresolved and "<RID>" in command:
        command = command.replace("<RID>", str(unresolved[0]).rsplit(":", 1)[-1])
    if (
        command == "saipen source recover"
        and isinstance(work_id, str)
        and work_id
        and not recover_reports(root, receipt_id)
    ):
        # T-1476: same rule as closure_readiness -- a read-only diagnostic
        # that does not report this receipt is no route out.
        command = f'saipen ticket block {work_id} "source closure not ready ({code})"'
    routed["canonical_next_command"] = command
    # Said out loud, because both invented escapes were attempts to reclassify
    # a coverage fact as a binding fault.
    routed["binding_fault"] = False
    return routed


def work_closure_gate(
    root: Path | str, work: str, proposed_coverage: dict | None = None
) -> dict:
    """Mechanical DONE/SHIP gate for every active receipt linked to Work.

    `proposed_coverage` lets the finish planner ask the gate about the ledger it
    is ABOUT to commit, so the closure and its Source settlement are one
    preflighted transaction instead of a write followed by a second gate.
    """
    root = Path(root)
    try:
        index = _read_index(root)
        board_links = _board_source_links(root).get(work, set())
    except (OSError, ValueError) as exc:
        return {"ok": False, "code": "VALIDATION_FAILED", "detail": str(exc), "work": work}
    active_linked: set[str] = set()
    for receipt_id in index.get("active", {}):
        meta = _read_meta(root, receipt_id)
        if not meta or not is_linked_to(meta, work):
            continue
        active_linked.add(receipt_id)
    missing_projection = active_linked - board_links
    if missing_projection:
        receipt_id = min(missing_projection)
        return route_source_refusal(
            root,
            {
                "ok": False,
                "code": "SOURCE_LINKAGE_MISSING",
                "receipt": receipt_id,
                "work": work,
            },
            work=work,
        )
    linked: list[str] = []
    accepted_body_loss: list[dict] = []
    for receipt_id in sorted(board_links):
        if not _valid_receipt_id(receipt_id):
            return _invalid_receipt_id(receipt_id) | {"work": work}
        meta = _read_meta(root, receipt_id) if receipt_id in index.get("active", {}) else None
        if not meta:
            tomb = index.get("tombstones", {}).get(receipt_id)
            # A RETIRED source is valid coverage for ANY Work that cites it,
            # provided the retirement itself is complete. The old test also
            # demanded `work in tomb["linked_work(s)"]` -- that the citing
            # ticket be the very one that retired the source -- and that is a
            # PROVENANCE-IDENTITY question, not the one this gate asks. The
            # gate asks whether every source a ticket claims is real and
            # SETTLED. A source retired under different Work is the ordinary
            # case, not an edge: it is how a request closes once its own clause
            # ticket is DONE, while later findings raised under it are still
            # real Work. Requiring identity stranded those findings in
            # BLOCKED forever -- every route then refuses for its own correct
            # reason and the row can never be closed or superseded (T-354,
            # measured on T-250 / SRC-007).
            #
            # Settlement is not weakened: retirement only ever writes
            # `unresolved: 0`, and both that and CLOSED are still required
            # here, so a tombstone with an open clause still refuses.
            if (
                isinstance(tomb, dict)
                and tomb.get("status") == CLOSED_STATUS
                and int(tomb.get("unresolved") or 0) == 0
            ):
                linked.append(receipt_id)
                continue
            if _retired_tombstone_settled(tomb):
                # T-2131: the receipt-only retirement shape is settled the
                # same way the audit inbox's delete_gate (T-134) and classify
                # (T-135) already read it. See `_retired_tombstone_settled`.
                linked.append(receipt_id)
                continue
            if is_body_lost_tombstone(tomb) and not body_lost_tombstone_errors(root, receipt_id, tomb):
                # T-2325: an authority-witnessed SOURCE_BODY_LOST receipt
                # unblocks closure of the linked Work's OTHER clauses while
                # carrying its explicit accepted-loss record; dependent clauses
                # stay non-terminal with reason SOURCE_BODY_LOST and are never
                # fabricated as VERIFIED/IMPLEMENTED.
                linked.append(receipt_id)
                accepted_body_loss.append(
                    {
                        "receipt": receipt_id,
                        "status": BODY_LOST_STATUS,
                        "source_sha256": tomb.get("source_sha256"),
                        "missing_body_path": tomb.get("missing_body_path"),
                        "event_id": tomb.get("event_id"),
                        "dependent_clauses": list(tomb.get("dependent_clauses") or []),
                    }
                )
                continue
            if is_work_lost_tombstone(tomb) and not work_lost_tombstone_errors(root, receipt_id, tomb):
                linked.append(receipt_id)
                continue
            return route_source_refusal(
                root,
                {
                    "ok": False,
                    "code": "SOURCE_RECEIPT_MISSING",
                    "receipt": receipt_id,
                    "work": work,
                },
                work=work,
            )
        if not is_linked_to(meta, work):
            return route_source_refusal(
                root,
                {
                    "ok": False,
                    "code": "SOURCE_LINKAGE_DRIFT",
                    "receipt": receipt_id,
                    "work": work,
                },
                work=work,
            )
        linked.append(receipt_id)
        integrity = verify_integrity(root, receipt_id)
        if not integrity["ok"]:
            return integrity | {"receipt": receipt_id, "work": work}
        contract_gate = _contract_integrity(root, receipt_id, meta)
        if not contract_gate["ok"]:
            return contract_gate | {"work": work}
        if proposed_coverage and receipt_id in proposed_coverage:
            summary = _coverage_summary_from_ledger(receipt_id, proposed_coverage[receipt_id])
            complete = bool(summary["actionable"]) and not summary["unresolved"]
        else:
            summary = coverage_summary(root, receipt_id)
            complete = coverage_complete(root, receipt_id)
        if not complete:
            return route_source_refusal(
                root,
                {
                    "ok": False,
                    "code": "SOURCE_UNRESOLVED",
                    "receipt": receipt_id,
                    "work": work,
                    "coverage": summary,
                },
                work=work,
            )
    result = {"ok": True, "code": "SOURCE_COVERAGE_COMPLETE", "work": work, "receipts": linked}
    if accepted_body_loss:
        result["accepted_body_loss"] = accepted_body_loss
    return result


def _work_closure_gate(
    root: Path | str, work: str, proposed_coverage: dict
) -> dict:
    """The planner's name for the same gate over a PROPOSED coverage ledger."""
    return work_closure_gate(root, work, proposed_coverage)


def _retired_tombstone_settled(tomb: object) -> bool:
    """T-2131: a receipt-only retirement is settlement for a citing Work.

    The sibling audit-inbox surfaces already read this exact state as settled:
    `audit_inbox.delete_gate` (T-134) accepts ``location == "retired"`` for the
    documented "receipt CLOSED WITH A TOMBSTONE" condition, and
    `audit_inbox.classify` (T-135) maps the same tombstone onto
    CLOSED_PENDING_DELETE, because retirement is the only verb that mints one
    and its eligibility gate already proved no unresolved actionable
    requirement was left behind. These two intake gates answered the
    "is every source this ticket cites real and SETTLED?" question with a
    CLOSED-only reading, which refused every receipt the inbox admits and left
    the citing Work structurally unfinishable: the operator-RESTORE reissue
    route (retire -> reissue successor) has no canonical writer that rebinds a
    row's `source_receipts`, so the restored duty was stranded at BUILD with
    `ticket block` as the only finite move. Same reading as the siblings,
    same function shape as `retirement.is_retired_tombstone` -- never a weaker
    local status string test, so the two surfaces cannot drift again.
    """
    from .retirement import is_retired_tombstone

    return isinstance(tomb, dict) and is_retired_tombstone(tomb)


def boundary_gate(root: Path | str, work: str, boundary: str) -> dict:
    """Real targeted original-body read at meaningful execution boundaries."""
    root = Path(root)
    try:
        index = _read_index(root)
        board_links = _board_source_links(root).get(work, set())
    except (OSError, ValueError) as exc:
        return {
            "ok": False,
            "code": "VALIDATION_FAILED",
            "detail": str(exc),
            "boundary": boundary,
        }
    checked: list[str] = []
    for receipt_id in sorted(board_links):
        if not _valid_receipt_id(receipt_id):
            return _invalid_receipt_id(receipt_id) | {"boundary": boundary}
        meta = _read_meta(root, receipt_id) if receipt_id in index.get("active", {}) else None
        if not meta:
            # A RETIRED source has no body left to re-read -- that is what
            # retirement means -- so this gate has nothing to verify about it
            # and refusing unconditionally stranded every Work that cites one.
            # It passes when the retirement is complete (CLOSED, nothing
            # unresolved), the same rule `work_closure_gate` uses, and it
            # refuses otherwise. See T-354.
            tomb = index.get("tombstones", {}).get(receipt_id)
            if (
                isinstance(tomb, dict)
                and tomb.get("status") == CLOSED_STATUS
                and int(tomb.get("unresolved") or 0) == 0
            ):
                checked.append(receipt_id)
                continue
            if _retired_tombstone_settled(tomb):
                # T-2131: the receipt-only retirement shape (INVALID +
                # retired_at, the verified cold-copy retirement) is the same
                # settled reading the audit inbox's delete_gate (T-134) and
                # classify (T-135) already use for this tombstone.
                checked.append(receipt_id)
                continue
            if is_body_lost_tombstone(tomb) and not body_lost_tombstone_errors(root, receipt_id, tomb):
                # T-2325: authority-witnessed SOURCE_BODY_LOST has no body left
                # to reread, and its loss record is intact.
                checked.append(receipt_id)
                continue
            if is_work_lost_tombstone(tomb) and not work_lost_tombstone_errors(root, receipt_id, tomb):
                checked.append(receipt_id)
                continue
            return {
                "ok": False,
                "code": "SOURCE_RECEIPT_MISSING",
                "receipt": receipt_id,
                "boundary": boundary,
            }
        if not is_linked_to(meta, work):
            return {
                "ok": False,
                "code": "SOURCE_LINKAGE_DRIFT",
                "receipt": receipt_id,
                "boundary": boundary,
            }
        integrity = verify_integrity(root, receipt_id)
        if not integrity["ok"]:
            return integrity | {"receipt": receipt_id, "boundary": boundary}
        contract_gate = _contract_integrity(root, receipt_id, meta)
        if not contract_gate["ok"]:
            return contract_gate | {"boundary": boundary}
        checked.append(receipt_id)
    return {
        "ok": True,
        "code": "SOURCE_REREAD_OK",
        "boundary": boundary,
        "receipts": checked,
    }


def _legacy_sensitive_source_gate(root: Path) -> dict:
    """Block release/export of credential-bearing or lost-original source bytes.

    CORE-001 moved credential handling OUT of the capture path, so an exact
    authoritative body may legitimately contain a credential. Publication is
    still refused -- the difference is that the refusal no longer costs the
    receipt its bytes: nothing here rewrites the canonical body, and a masked
    view is never substituted for it.

    Two refusal classes plus one truthful admission:
      * a body whose bytes still match a credential pattern -> refuse, because
        releasing it publishes the credential;
      * an ACTIVE receipt whose stored bytes are a pre-CORE-001 redacted
        derivative -> refuse, because active receipts drive execution and their
        authority must be exact;
      * an ARCHIVED derivative is recorded honestly as a lost original and does
        not block, because its Work is closed and no execution reads it.
    """
    try:
        index = _read_index(root)
        candidates = set(index.get("active", {})) | set(index.get("tombstones", {}))
        for directory in (_active_dir(root), _archive_dir(root)):
            if directory.is_dir() and not _is_link_or_reparse(directory):
                candidates.update(
                    path.name.split(".", 1)[0]
                    for path in directory.glob("SRC-*.meta.json")
                    if INTENT_RE.fullmatch(path.name.split(".", 1)[0])
                )
        lost_originals: list[str] = []
        quarantined: list[str] = []
        for receipt_id in sorted(candidates):
            meta = _read_meta(root, receipt_id)
            location = "active"
            if meta is None:
                try:
                    raw_meta = _read_owned_file(
                        root,
                        f".saipen/archive/source/{receipt_id}.meta.json",
                        kind="source archive metadata",
                        max_bytes=_META_MAX,
                    )
                    meta = json.loads(raw_meta.decode("utf-8-sig"))
                    location = "archive"
                except FileNotFoundError:
                    continue
            if not isinstance(meta, dict):
                return {
                    "ok": False,
                    "code": "SOURCE_CORRUPTION",
                    "detail": f"{location} metadata {receipt_id} is not an object",
                }
            authority = _source_authority(meta)
            # Metadata written before CORE-001 carries no `source_authority`
            # record. For those, `sensitive=True` with `applied=False` really
            # did mean "captured in the redaction window and left unmasked";
            # for current metadata it is the ordinary state of an exact
            # sensitive capture, so the legacy reading must not apply.
            legacy_metadata = "source_authority" not in meta
            redaction = meta.get("redaction")
            applied = isinstance(redaction, dict) and redaction.get("applied") is True
            digest = meta.get("source_sha256")
            if not isinstance(digest, str):
                return {
                    "ok": False,
                    "code": "SOURCE_CORRUPTION",
                    "detail": f"{location} source {receipt_id} has no content digest",
                }
            distribution = _distribution_projection(root, receipt_id, digest)
            rel = _canonical_body_rel(root, receipt_id, digest, location)
            try:
                body = _read_owned_file(
                    root, rel, kind="source body", max_bytes=_BODY_MAX
                ).decode("utf-8")
            except FileNotFoundError:
                continue
            except (UnicodeDecodeError, OSError, ValueError) as exc:
                return {"ok": False, "code": "SOURCE_CORRUPTION", "detail": str(exc)}
            if hashlib.sha256(body.encode("utf-8")).hexdigest() != digest:
                return {
                    "ok": False,
                    "code": "SOURCE_CORRUPTION",
                    "detail": f"{location} source {receipt_id} digest mismatch",
                }
            if legacy_metadata and meta.get("sensitive") is True and not applied:
                return {
                    "ok": False,
                    "code": "SOURCE_CORRUPTION",
                    "detail": f"legacy sensitive unsanitized {location} source {receipt_id}",
                }
            if _redact_text(body) != body and distribution["state"] != QUARANTINED:
                quarantine_command = (
                    f"saipen source quarantine {receipt_id} --reason CREDENTIAL_PATTERN"
                )
                return {
                    "ok": False,
                    "code": "SOURCE_CORRUPTION" if legacy_metadata else "SOURCE_CREDENTIALS_UNSAFE",
                    "detail": (
                        f"unsanitized credential pattern in {location} source {receipt_id}"
                        if legacy_metadata
                        else (
                            f"credential pattern in exact {location} source {receipt_id}; "
                            f"run {quarantine_command} to preserve local authority "
                            "and exclude the body from release"
                        )
                    ),
                    **(
                        {"receipt": receipt_id, "canonical_next_command": quarantine_command}
                        if not legacy_metadata
                        else {}
                    ),
                }
            if distribution["state"] == QUARANTINED:
                quarantined.append(receipt_id)
            if authority["mode"] == "redacted-derivative":
                if location == "active":
                    return {
                        "ok": False,
                        "code": "SOURCE_ORIGINAL_LOST",
                        "detail": (
                            f"active source {receipt_id} stores a redacted derivative; "
                            "capture the exact original or an amendment before release"
                        ),
                    }
                lost_originals.append(receipt_id)
    except (OSError, ValueError, UnicodeError) as exc:
        return {"ok": False, "code": "SOURCE_CORRUPTION", "detail": str(exc)}
    return {
        "ok": True,
        "code": "SOURCE_CREDENTIALS_SAFE",
        "lost_originals": tuple(lost_originals),
        "quarantined": tuple(quarantined),
    }




@dataclass(frozen=True)
class _ReleaseScopeTrust:
    """Trust verdict for one existing release-scope authority record."""

    status: str
    paths: frozenset[str] = frozenset()
    code: str = ""
    detail: str = ""


@dataclass(frozen=True)
class _ReleaseRelevance:
    work: frozenset[str]
    uncertain_work: str | None = None
    scope: _ReleaseScopeTrust | None = None


def _scope_trust(
    status: str, code: str, detail: str, *, paths: set[str] | None = None
) -> _ReleaseScopeTrust:
    return _ReleaseScopeTrust(status, frozenset(paths or ()), code, detail)


def _scope_refusal_trust(exc: Exception) -> _ReleaseScopeTrust:
    """Map one writer-side scope refusal onto the gate's trust vocabulary."""
    code = getattr(exc, "code", "")
    status = {
        "SOURCE_SCOPE_MISSING": "NO_SCOPE",
        "STALE_PLAN": "STALE_SCOPE",
        "PATH_ESCAPE": "FOREIGN_SCOPE",
    }.get(code, "INVALID_SCOPE")
    return _scope_trust(status, code, getattr(exc, "detail", str(exc)))


def _release_scope_trust(root: Path, work: str, source_identity: object) -> _ReleaseScopeTrust:
    """Validate one scope through the writer's source/content identity contract.

    Scope absence or corruption is uncertainty, never evidence of disjointness.
    The status remains separate from paths so callers cannot collapse UNKNOWN
    relevance into an empty set.

    Two legitimate bindings exist. A FRESH scope was reviewed at the live HEAD
    and its tree fingerprint must still match exactly. A CONTINUATION scope was
    reviewed before the release's own content/closure commits landed, so its
    reviewed HEAD is an ancestor of the live HEAD and every reviewed path must
    still hash to its live bytes (the writer's own continuation contract). The
    defect this closes: loading only the fresh binding made every in-flight
    release -- the post-release retry and the fresh-clone continuation above
    all -- fail closed as STALE_SCOPE the moment its own commits moved HEAD.
    """
    if not isinstance(work, str) or not re.fullmatch(r"T-\d+", work):
        return _scope_trust(
            "INVALID_SCOPE", "RECOVERY_CONFLICT", f"invalid release-scope Work id {work!r}"
        )
    from .release import ReleaseRefusal, _load_scope

    live_head = getattr(source_identity, "source_head", None)
    live_tree = getattr(source_identity, "source_tree_fingerprint", None)
    fresh = True
    try:
        record = _load_scope(root, work, live_head, live_tree, continuation=False)
    except ReleaseRefusal as exc:
        if exc.code != "STALE_PLAN":
            return _scope_refusal_trust(exc)
        try:
            record = _load_scope(root, work, live_head, live_tree, continuation=True)
        except ReleaseRefusal as continuation_exc:
            return _scope_refusal_trust(continuation_exc)
        fresh = False
    except (OSError, ValueError, UnicodeError) as exc:
        return _scope_trust(
            "RECOVERY_CONFLICT",
            f"cannot validate release scope for {work}: {exc}",
        )
    recorded_tree = record.get("source_tree_fingerprint")
    if not isinstance(recorded_tree, str):
        return _scope_trust(
            "INVALID_SCOPE", "RECOVERY_CONFLICT", f"release scope for {work} lacks tree identity"
        )
    if fresh and recorded_tree != live_tree:
        return _scope_trust(
            "STALE_SCOPE",
            "STALE_PLAN",
            f"release scope tree identity for {work} differs from the live tree",
        )
    paths = set(record["paths"])
    return _scope_trust(
        "TRUSTED_SCOPE", "SOURCE_SCOPE_TRUSTED", f"release scope for {work} is current",
        paths=paths,
    )


def _release_relevant_work(
    root: Path,
    current_work: str | None,
    board_links: dict[str, set[str]],
    *,
    publish: bool = True,
) -> _ReleaseRelevance:
    """Work that may constrain publication of the CURRENT release artifact.

    Closure is scoped to release-relevant Work: the current Work always, plus
    any other Work whose recorded reviewed release scope overlaps the artifact
    (transitively -- a contributing Work's own scope joins the artifact). With
    no named release target the old repository-wide scope is preserved, which
    keeps the fail-closed behaviour wherever a caller cannot name an artifact.

    `publish=False` (T-1570) is a no-publish LOCAL closure: no artifact leaves
    the repository, so no other Work's unreleased bytes can ride along and
    another Work's missing or stale scope says nothing about it. Only the
    current Work is relevant, and ITS scope must still be trusted.
    """
    if not current_work:
        return _ReleaseRelevance(frozenset(board_links))
    try:
        from freshness import compute_source_identity

        source_identity = compute_source_identity(root)
    except Exception as exc:
        scope = _scope_trust(
            "INVALID_SCOPE",
            "VALIDATION_FAILED",
            f"cannot compute source identity for release relevance: {exc}",
        )
        return _ReleaseRelevance(frozenset({current_work}), current_work, scope)

    if not publish:
        own = _release_scope_trust(root, current_work, source_identity)
        if own.status != "TRUSTED_SCOPE":
            return _ReleaseRelevance(frozenset({current_work}), current_work, own)
        return _ReleaseRelevance(frozenset({current_work}))

    scopes: dict[str, _ReleaseScopeTrust] = {}
    for work in sorted(set(board_links) | {current_work}):
        if work != current_work and _work_is_done(root, work):
            continue
        scope = _release_scope_trust(root, work, source_identity)
        if scope.status != "TRUSTED_SCOPE":
            return _ReleaseRelevance(frozenset({current_work}), work, scope)
        scopes[work] = scope

    relevant = {current_work}
    frontier = set(scopes[current_work].paths)
    changed = True
    while changed:
        changed = False
        for work, scope in sorted(scopes.items()):
            if work in relevant:
                continue
            paths = set(scope.paths)
            if paths and paths & frontier:
                relevant.add(work)
                frontier |= paths
                changed = True
    return _ReleaseRelevance(frozenset(relevant))


def _route_release_refusal(root: Path, gate: dict, work: str, relevant) -> dict:
    """A Work closure refusal, re-answered in the release being evaluated.

    `work_closure_gate` knows nothing about a release, so its refusal carried
    no release-scope membership when the release gate passed it on unchanged
    (T-1455). Only coverage refusals are re-routed; a validation or integrity
    answer keeps exactly the shape its own owner gave it.
    """
    if str(gate.get("code") or "").startswith("SOURCE_"):
        return route_source_refusal(root, gate, work=work, release_scope=relevant)
    return gate


def release_gate(
    root: Path | str, current_work: str | None = None, *, publish: bool = True
) -> dict:
    """Fail ship closed while active source coverage that CAN affect this release
    artifact is unresolved.

    Two classes of gate are deliberately kept apart:

    * REPOSITORY AUTHORITY / INTEGRITY -- credentials, receipt/index integrity
      and unprojected authoritative receipts -- stays global for publication.
      Integrity remains global for local closure too.
    * WORK CLOSURE -- receipt coverage for a Work -- is scoped to Work whose
      recorded release scope overlaps the artifact being released. An unrelated
      parked Work no longer freezes an independent release.

    `publish=False` is a no-publish local closure of `current_work` (T-1570):
    integrity stays global and the current Work's own scope and receipts stay
    fail-closed, but unrelated scope or unprojected coverage cannot block it:
    no artifact leaves the repository. A target-free call remains global.
    """
    root = Path(root)
    credential_gate = _legacy_sensitive_source_gate(root)
    if not credential_gate["ok"]:
        return credential_gate
    try:
        board_links = _board_source_links(root)
    except (OSError, ValueError) as exc:
        return {"ok": False, "code": "VALIDATION_FAILED", "detail": str(exc)}
    try:
        relevance = _release_relevant_work(root, current_work, board_links, publish=publish)
    except (OSError, ValueError) as exc:
        return {"ok": False, "code": "SOURCE_CORRUPTION", "detail": str(exc)}
    if relevance.scope is not None:
        return {
            "ok": False,
            "code": relevance.scope.code,
            "detail": relevance.scope.detail,
            "work": relevance.uncertain_work,
            "scope_status": relevance.scope.status,
        }
    relevant = set(relevance.work)
    checked: set[str] = set()
    for work in sorted(relevant):
        gate = work_closure_gate(root, work)
        if not gate.get("ok"):
            return _route_release_refusal(root, gate, work, relevant)
        checked.update(gate.get("receipts", []))
        if work != current_work and not _work_is_done(root, work):
            return route_source_refusal(
                root,
                {"ok": False, "code": "SOURCE_WORK_ACTIVE", "work": work},
                work=work,
                release_scope=relevant,
            )
    try:
        receipts = active_receipts(root)
    except (OSError, ValueError) as exc:
        return {"ok": False, "code": "SOURCE_CORRUPTION", "detail": str(exc)}
    for item in receipts:
        receipt_id = item["receipt"]
        if receipt_id in checked:
            continue
        # Integrity is repository-global: a receipt whose body no longer matches
        # its recorded digest fails closed for EVERY release, relevant or not.
        integrity = verify_integrity(root, receipt_id)
        if not integrity["ok"]:
            return integrity | {"receipt": receipt_id}
        if not publish and current_work:
            # The current Work's complete linkage/coverage was checked above.
            # Unowned or otherwise unrelated coverage cannot constrain a local
            # closure: no source bytes leave the repository. Integrity remains
            # global, including for these receipts.
            continue
        linked = item.get("linked_work")
        if not linked:
            # UNPROJECTED authoritative receipt: no Work owns its closure, so
            # the repository answers for it -- fail closed.
            if not coverage_complete(root, receipt_id):
                return route_source_refusal(
                    root,
                    {
                        "ok": False,
                        "code": "SOURCE_UNRESOLVED",
                        "receipt": receipt_id,
                        "detail": (
                            "an authoritative receipt no BOARD Work projects: the "
                            "repository answers for its coverage, so link it to the "
                            "Work that owns it or resolve its clauses"
                        ),
                    },
                    release_scope=relevant,
                )
            continue
        if linked in relevant:
            gate = work_closure_gate(root, linked)
            if not gate.get("ok"):
                return _route_release_refusal(root, gate, linked, relevant)
            checked.update(gate.get("receipts", []))
            continue
        if linked not in board_links:
            # A projection naming no BOARD Work is untrustworthy: refuse
            # regardless of release scope.
            return route_source_refusal(
                root,
                {
                    "ok": False,
                    "code": "SOURCE_WORK_ACTIVE",
                    "receipt": receipt_id,
                    "work": linked,
                },
                work=linked,
                release_scope=relevant,
            )
        # Projected to an unrelated Work: coverage is Work-scoped and does not
        # gate this artifact. Integrity was proven above.
    return {
        "ok": True,
        "code": "SOURCE_RELEASE_COVERAGE_COMPLETE",
        "receipts": sorted(checked | {item["receipt"] for item in receipts}),
    }


def _is_archive_commit_pending(root: Path, receipt_id: str, index: dict) -> bool:
    """True when `receipt_id` sits in an interrupted close (CORE-003): still
    indexed as active, the active surface is cleared, and complete archived
    artifacts are present. This is the resumable crash state the close
    transaction must settle before it can be retried.

    CLEARED IS PARTIAL (T-1346). The transaction moves the body, then unlinks
    the active metadata, so a crash between those two steps leaves exactly ONE
    active artifact behind. Requiring the metadata to be gone missed that real
    window and answered a generic `INVALID receipt body missing` for a state
    whose archive bundle is the proof the retry must consult -- measured on
    the corrupt-partial fixture, which must refuse SOURCE_CORRUPTION, and on
    the body-limit recovery fixture, which must classify as pending. The body
    probe resolves through the digest-bound distribution overlay, so a
    quarantined body (which the close never moves) is found at its quarantine
    path.
    """
    if not isinstance(index.get("active", {}).get(receipt_id), dict):
        return False
    projection = index["active"][receipt_id]
    digest = projection.get("source_sha256")
    if not isinstance(digest, str):
        return False
    try:
        active_body_rel = _canonical_body_rel(root, receipt_id, digest, "active")
        archive_body_rel = _canonical_body_rel(root, receipt_id, digest, "archive")
    except (OSError, ValueError):
        return False
    active_present: list[bool] = []
    for active_rel, max_bytes in (
        (active_body_rel, _BODY_MAX),
        (f".saipen/intake/active/{receipt_id}.meta.json", _META_MAX),
    ):
        try:
            _read_owned_file(root, active_rel, kind="source receipt probe", max_bytes=max_bytes)
        except FileNotFoundError:
            active_present.append(False)
            continue
        except (ValueError, OSError):
            return False
        active_present.append(True)
    try:
        _read_owned_file(
            root,
            f".saipen/archive/source/{receipt_id}.meta.json",
            kind="source archive probe",
            max_bytes=_META_MAX,
        )
        _read_owned_file(
            root,
            archive_body_rel,
            kind="source archive probe",
            max_bytes=_BODY_MAX,
        )
    except (FileNotFoundError, ValueError, OSError):
        return False
    return not all(active_present)


def _active_ledger_is_seed_residue(
    root: Path, receipt_id: str, label: str, active_bytes: bytes
) -> bool:
    """True only for the never-developed capture shell (T-1610).

    The seed contract is revision 0 with no clauses and no derived_at; the
    seed coverage carries no requirements. Either one, ALONE, proves nothing
    -- the allowance additionally requires the ACTIVE body and metadata to
    already be gone, so the archived bundle is the sole surviving authority
    and the residue is empty by construction, not by disagreement.
    """
    try:
        value = json.loads(active_bytes.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError):
        return False
    if not isinstance(value, dict):
        return False
    if label == "contract":
        if _active_contract_state(value) != _RECOVERED_CONTRACT_RESIDUE:
            return False
    elif label == "coverage":
        requirements = value.get("requirements")
        if not isinstance(requirements, dict) or requirements:
            return False
    else:
        return False
    for rel in (
        f".saipen/intake/active/{receipt_id}.md",
        f".saipen/intake/active/{receipt_id}.meta.json",
    ):
        if (root / rel).exists():
            return False
    return True


def _closed_archive_bundle(
    root: Path,
    receipt_id: str,
    projection: dict,
    *,
    allow_active_fallback: bool = False,
) -> tuple[dict, dict, dict, dict]:
    """Read and prove every carrier required for a closed receipt."""
    meta_raw = _read_owned_file(
        root,
        f".saipen/archive/source/{receipt_id}.meta.json",
        kind="source archive metadata",
        max_bytes=_META_MAX,
    )
    meta = json.loads(meta_raw.decode("utf-8-sig"))
    if not isinstance(meta, dict):
        raise ValueError("archive metadata is not an object")
    expected_digest = projection.get("source_sha256")
    if not isinstance(expected_digest, str):
        raise ValueError(f"archive projection {receipt_id} has no content digest")
    expected_ref = _canonical_body_rel(
        root, receipt_id, expected_digest, "archive"
    )
    if (
        meta.get("receipt_id") != receipt_id
        or meta.get("source_sha256") != expected_digest
        or meta.get("status") != CLOSED_STATUS
        or meta.get("storage_status") != ARCHIVED_STATUS
        or not _archive_ref_matches(meta.get("archive_ref"), receipt_id, expected_ref)
        or meta.get("linked_work") != projection.get("linked_work")
        or meta.get("source_kind") not in SOURCE_KINDS
        or meta.get("schema_version") != SCHEMA_VERSION
    ):
        raise ValueError(f"archived metadata {receipt_id} identity/status drift")
    for field in ("received_at", "closed_at", "reread_at"):
        value = meta.get(field)
        if not isinstance(value, str) or not value:
            raise ValueError(f"archived metadata {receipt_id} has invalid {field}")
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"archived metadata {receipt_id} has invalid {field}") from exc
        if parsed.tzinfo is None or parsed.utcoffset() != timezone.utc.utcoffset(parsed):
            raise ValueError(f"archived metadata {receipt_id} {field} is not UTC")
    redaction = meta.get("redaction")
    if redaction is not None:
        if not isinstance(redaction, dict) or not isinstance(redaction.get("applied"), bool):
            raise ValueError(f"archived metadata {receipt_id} has invalid redaction metadata")
        sanitized_digest = redaction.get("sanitized_sha256")
        if (
            not isinstance(sanitized_digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", sanitized_digest)
        ):
            raise ValueError(f"archived metadata {receipt_id} has invalid sanitized digest")

    body = _read_owned_file(
        root,
        expected_ref,
        kind="source archive body",
        max_bytes=_BODY_MAX,
    )
    body_digest = hashlib.sha256(body).hexdigest()
    if body_digest != expected_digest:
        if line_ending_drift(body, expected_digest):
            raise ValueError(
                f"archived body {receipt_id} digest mismatch: "
                f"{line_ending_drift_detail(expected_ref)}"
            )
        raise ValueError(f"archived body {receipt_id} digest mismatch")
    if isinstance(redaction, dict) and redaction.get("sanitized_sha256") != body_digest:
        raise ValueError(f"archived metadata {receipt_id} redaction digest drift")
    if meta.get("sensitive") is True and not isinstance(redaction, dict):
        raise ValueError(
            f"archived metadata {receipt_id} sensitive source lacks redaction metadata"
        )

    def read_artifact(label: str) -> bytes:
        archive_rel = f".saipen/archive/source/{receipt_id}.{label}.json"
        active_dir = "contracts" if label == "contract" else "coverage"
        active_rel = f".saipen/intake/{active_dir}/{receipt_id}.json"
        try:
            archived = _read_owned_file(
                root, archive_rel, kind=f"source {label}", max_bytes=_LEDGER_MAX
            )
        except FileNotFoundError:
            if not allow_active_fallback:
                raise
            return _read_owned_file(
                root, active_rel, kind=f"source {label}", max_bytes=_LEDGER_MAX
            )
        if allow_active_fallback:
            try:
                active = _read_owned_file(
                    root, active_rel, kind=f"active source {label}", max_bytes=_LEDGER_MAX
                )
            except FileNotFoundError:
                return archived
            if active != archived:
                # T-1610: a seed-residue active ledger carries no information
                # -- it is the never-developed capture shell (rev 0, no
                # clauses / no requirements). When the ACTIVE body+metadata
                # are already gone the archived bundle is the sole authority
                # and the residue disagrees only by being empty; treating
                # that as corruption wedged SRC-090 forever. A DEVELOPED
                # active ledger that disagrees stays corruption.
                if _active_ledger_is_seed_residue(root, receipt_id, label, active):
                    return archived
                raise ValueError(f"active and archived {label} disagree for {receipt_id}")
        return archived

    contract = json.loads(read_artifact("contract").decode("utf-8-sig"))
    coverage = json.loads(read_artifact("coverage").decode("utf-8-sig"))
    if not isinstance(contract, dict) or contract.get("source_sha256") != expected_digest:
        raise ValueError(f"archived Contract {receipt_id} digest drift")
    _validate_contract_coverage(receipt_id, contract, coverage)
    summary = _coverage_summary_from_ledger(receipt_id, coverage)
    if not summary["actionable"] or summary["unresolved"]:
        raise ValueError(
            f"archived coverage {receipt_id} unresolved: {summary['unresolved']}"
        )
    # W2-004: validate the archived revision chain is contiguous r001..rN
    _validate_archive_revisions(root, receipt_id, contract)
    return meta, contract, coverage, summary


def _validate_archive_revisions(root: Path, receipt_id: str, contract: dict) -> None:
    """Validate archived contract revision chain (W2-004)."""
    revision = contract.get("interpretation_revision", 0)
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 0:
        raise ValueError(
            f"source {receipt_id} archived contract has invalid interpretation revision"
        )
    expected = set(range(1, revision + 1))
    found: set[int] = set()
    for path in sorted(root.glob(f".saipen/archive/source/{receipt_id}.r*.json")):
        if path.is_file() and not _is_link_or_reparse(path):
            match = re.fullmatch(rf"{re.escape(receipt_id)}\.r(\d+)\.json", path.name)
            if match:
                found.add(int(match.group(1)))
    if found != expected:
        raise ValueError(
            f"source {receipt_id} archived contract revision chain is not contiguous: "
            f"expected {sorted(expected)}, found {sorted(found)}"
        )


def _settle_archive_commit(root: Path, receipt_id: str, index: dict) -> dict | None:
    """Settle an ARCHIVE_COMMIT_PENDING close transaction (CORE-003).

    Never infers closure from an archive body alone: it verifies the archived
    body digest and the archived Contract/coverage ledger against the
    still-indexed projection, reconstructs and writes the EXACT tombstone from
    the archived metadata (which retains the close evidence), then atomically
    settles the index active->tombstone. Returns the ``SOURCE_CLOSED`` result
    on success, a stable refusal on any evidence failure, or None when the
    receipt is not in a pending-close state.
    """
    projection = index.get("active", {}).get(receipt_id)
    if not isinstance(projection, dict):
        return None
    try:
        archived_meta, _archived_contract, _archived_cov, summary = _closed_archive_bundle(
            root, receipt_id, projection, allow_active_fallback=True
        )
    except FileNotFoundError:
        return None
    except (ValueError, OSError) as exc:
        return {"ok": False, "code": "SOURCE_CORRUPTION", "detail": str(exc)}
    expected_digest = projection.get("source_sha256")
    requirements = summary["requirements"]
    actionable = summary["actionable"]
    tombstone = {
        "schema_version": SCHEMA_VERSION,
        "receipt_id": receipt_id,
        "source_sha256": expected_digest,
        "linked_work": archived_meta.get("linked_work"),
        "status": CLOSED_STATUS,
        "closed_at": archived_meta.get("closed_at"),
        "closure_event": archived_meta.get("closure_event"),
        "archive_ref": archived_meta.get("archive_ref"),
        "requirements": requirements,
        "actionable": actionable,
        "unresolved": len(summary["unresolved"]),
    }
    # Evidence is now proven. Finish only missing idempotent artifact moves;
    # malformed evidence returned above before any write.
    try:
        _finish_archive_bundle_locked(root, receipt_id)
        _supersede_retired_bundle_locked(root, receipt_id, archived_meta)
    except (OSError, ValueError) as exc:
        return {
            "ok": False,
            "code": "ARCHIVE_COMMIT_PENDING",
            "receipt": receipt_id,
            "detail": str(exc),
        }
    _write_tombstone(root, receipt_id, tombstone)

    index["active"].pop(receipt_id, None)
    index["tombstones"][receipt_id] = tombstone
    _write_index(root, index)
    # T-1817: settling an interrupted close is a REPAIR, and it has to say so.
    # `recovered: True` alone could not distinguish this from the ordinary
    # already-closed repeat, so a caller could not tell whether it had just
    # finished a crash window or whether nothing had been wrong at all.
    return {
        "ok": True,
        "code": "SOURCE_CLOSED",
        "receipt": receipt_id,
        "status": CLOSED_STATUS,
        "archive_ref": tombstone["archive_ref"],
        "outcome": "REPAIR_APPLIED",
        "archive_verified": True,
        "recovered": True,
    }


def _supersede_retired_bundle_locked(
    root: Path, receipt_id: str, archived_meta: dict
) -> None:
    """Remove a superseded receipt-only retirement bundle (T-1610).

    SRC-090 carried BOTH a proven CLOSED archive bundle and a receipt-only
    retirement (E-4690) over the same body bytes. The closed bundle proves
    terminal coverage; the retirement proves only that an earlier operator
    decision discarded the receipt as orphaned. Once the closed bundle is
    proven end to end, the retired artifacts are stale residue of the losing
    authority: the forensic-namespace validator refuses them without a
    retired tombstone, and no verb owned their removal. This helper unlinks
    exactly the retired bundle files, and only when every retired body byte
    equals the archived body byte for byte -- a differing body is a real
    conflict and raises instead of deleting evidence.
    """
    from .retirement import RETIRED_DIR

    retired_dir = root / RETIRED_DIR
    if not retired_dir.is_dir() or _is_link_or_reparse(retired_dir):
        return
    retired_body = retired_dir / f"{receipt_id}.md"
    if not retired_body.is_file() or _is_link_or_reparse(retired_body):
        return
    archived_body_rel = _canonical_body_rel(
        root, receipt_id, str(archived_meta.get("source_sha256") or ""), "archive"
    )
    retired_raw = _read_owned_file(
        root, f"{RETIRED_DIR}/{receipt_id}.md", kind="retired source body", max_bytes=_BODY_MAX
    )
    archived_raw = _read_owned_file(
        root, archived_body_rel, kind="source archive body", max_bytes=_BODY_MAX
    )
    if retired_raw != archived_raw:
        raise ValueError(
            f"retired bundle body for {receipt_id} differs from the archived body; "
            "refusing to supersede divergent evidence"
        )
    for path in sorted(retired_dir.glob(f"{receipt_id}.*")):
        if path.is_file() and not _is_link_or_reparse(path):
            safe_unlink_owned(path, kind="superseded retired artifact", ownership_root=root)


def _move_archive_artifact(
    root: Path,
    source: Path,
    destination: Path,
    *,
    label: str,
    required: bool,
) -> None:
    """Idempotently complete one owned active->archive move."""
    try:
        source_stat = prove_owned_regular(source, kind=f"active {label}")
    except FileNotFoundError:
        source_stat = None
    try:
        destination_stat = prove_owned_regular(destination, kind=f"archived {label}")
    except FileNotFoundError:
        destination_stat = None
    if source_stat is not None and destination_stat is not None:
        source_raw = read_bound_regular_bytes(source, source_stat, max_bytes=_BODY_MAX)
        destination_raw = read_bound_regular_bytes(
            destination, destination_stat, max_bytes=_BODY_MAX
        )
        if source_raw != destination_raw:
            # T-1610: the seed-residue shell is unlinked, never moved over
            # the proven archive; a developed disagreement stays corruption.
            # Active ledgers are named SRC-###.json (one dot); archived ones
            # carry the label infix. Strip the .json suffix, then split once.
            stem = source.name[: -len(".json")] if source.name.endswith(".json") else source.name
            receipt_id = stem.split(".", 1)[0]
            ledger_label = "coverage" if label == "coverage" else "contract"
            if receipt_id and _active_ledger_is_seed_residue(
                root, receipt_id, ledger_label, source_raw
            ):
                safe_unlink_owned(source, kind=f"seed-residue active {label}", ownership_root=root)
                return
            raise ValueError(f"active and archived {label} disagree for {source.name}")
        safe_unlink_owned(source, kind=f"duplicate active {label}", ownership_root=root)
        return
    if source_stat is None:
        if destination_stat is not None or not required:
            return
        raise ValueError(f"both active and archived {label} are missing for {source.name}")
    prove_owned_dir_chain(destination.parent, kind=f"archive {label}", ownership_root=root)
    os.replace(source, destination)


def _finish_archive_bundle_locked(root: Path, receipt_id: str) -> None:
    """Complete artifact moves after a pending close bundle is validated."""
    contract = _read_contract(root, receipt_id)
    # T-1610: a seed-residue head over a proven archived bundle must not
    # drive the revision-chain proof (rev 0 expects an empty chain, but the
    # archive carries r001..rN). The archived contract is the authority.
    if contract is not None and _active_contract_state(contract) == _RECOVERED_CONTRACT_RESIDUE:
        archive_contract_rel = f".saipen/archive/source/{receipt_id}.contract.json"
        try:
            raw = _read_owned_file(
                root, archive_contract_rel, kind="source archive Contract", max_bytes=_LEDGER_MAX
            )
            archived_contract = json.loads(raw.decode("utf-8-sig"))
        except (FileNotFoundError, UnicodeDecodeError, ValueError):
            archived_contract = None
        if isinstance(archived_contract, dict) and archived_contract.get("interpretation_revision"):
            contract = archived_contract
    if contract is None:
        # Active Contract already moved to archive during an interrupted close
        # -- the archived Contract is the canonical authority for the
        # remaining revision chain. Use the one that exposes a non-empty
        # interpretation_revision without rewriting bytes.
        archive_contract_rel = f".saipen/archive/source/{receipt_id}.contract.json"
        try:
            raw = _read_owned_file(
                root, archive_contract_rel, kind="source archive Contract", max_bytes=_LEDGER_MAX
            )
        except FileNotFoundError as exc:
            raise ValueError(
                f"active Contract missing for {receipt_id} and no archive copy: {exc}"
            ) from exc
        contract = json.loads(raw.decode("utf-8-sig"))
        if not isinstance(contract, dict):
            raise ValueError(f"archived Contract {receipt_id} is not an object")
    # W2-004: move exactly the validated contiguous revision chain r001..rN.
    _contract_revision_integrity(root, receipt_id, contract)
    expected_revisions = set(range(1, int(contract.get("interpretation_revision", 0)) + 1))
    for label, path in (
        ("coverage", _coverage_path(root, receipt_id)),
        ("contract", _contract_path(root, receipt_id)),
    ):
        destination = _safe_path(
            root,
            f".saipen/archive/source/{receipt_id}.{label}.json",
            expect_file=True,
        )
        _move_archive_artifact(root, path, destination, label=label, required=True)
    contract_dir = _contract_dir(root)
    archive_dir = _archive_dir(root)
    for number in sorted(expected_revisions):
        active_revision = (
            contract_dir / f"{receipt_id}.r{number:03d}.json"
            if contract_dir.is_dir() and not _is_link_or_reparse(contract_dir)
            else None
        )
        archived_revision = (
            archive_dir / f"{receipt_id}.r{number:03d}.json"
            if archive_dir.is_dir() and not _is_link_or_reparse(archive_dir)
            else None
        )
        if (active_revision and active_revision.is_file()
                and not _is_link_or_reparse(active_revision)):
            revision = _safe_path(
                root,
                f".saipen/intake/contracts/{receipt_id}.r{number:03d}.json",
                expect_file=True,
            )
            destination = _safe_path(
                root, f".saipen/archive/source/{revision.name}", expect_file=True
            )
            _move_archive_artifact(
                root, revision, destination, label="contract revision", required=True
            )
        elif (archived_revision and archived_revision.is_file()
              and not _is_link_or_reparse(archived_revision)):
            # already in archive from a prior _archive_closed_locked call; fine
            continue
        else:
            raise ValueError(
                f"source {receipt_id} revision r{number:03d} missing at archive time"
            )


def _archive_closed_locked(root: Path, receipt_id: str, meta: dict) -> dict:
    archive = _archive_dir(root)
    digest = meta.get("source_sha256")
    if not isinstance(digest, str):
        raise ValueError(f"source {receipt_id} metadata has no content digest")
    distribution = _distribution_projection(root, receipt_id, digest)
    body_rel = _canonical_body_rel(root, receipt_id, digest, "active")
    archive_ref = _canonical_body_rel(root, receipt_id, digest, "archive")
    body = _safe_path(root, body_rel, expect_file=True)
    active_meta = _safe_path(
        root, f".saipen/intake/active/{receipt_id}.meta.json", expect_file=True
    )
    archive_body = _safe_path(root, f".saipen/archive/source/{receipt_id}.md", expect_file=True)
    archive_meta = _safe_path(
        root, f".saipen/archive/source/{receipt_id}.meta.json", expect_file=True
    )
    archive.mkdir(parents=True, exist_ok=True)
    meta = dict(meta)
    meta["storage_status"] = ARCHIVED_STATUS
    meta["archive_ref"] = archive_ref
    _atomic_write(archive_meta, _json_bytes(meta), ownership_root=root)
    if distribution["state"] == QUARANTINED:
        raw = _read_owned_file(
            root, body_rel, kind="quarantined source body", max_bytes=_BODY_MAX
        )
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError(f"quarantined source body {receipt_id} digest mismatch")
    else:
        _move_archive_artifact(root, body, archive_body, label="source body", required=True)
    safe_unlink_owned(active_meta, kind="active source metadata", ownership_root=root)
    for label, path in (
        ("coverage", _coverage_path(root, receipt_id)),
        ("contract", _contract_path(root, receipt_id)),
    ):
        destination = _safe_path(
            root,
            f".saipen/archive/source/{receipt_id}.{label}.json",
            expect_file=True,
        )
        _move_archive_artifact(root, path, destination, label=label, required=True)
    for revision in sorted(_contract_dir(root).glob(f"{receipt_id}.r*.json")):
        if revision.is_file() and not _is_link_or_reparse(revision):
            destination = _safe_path(
                root, f".saipen/archive/source/{revision.name}", expect_file=True
            )
            _move_archive_artifact(
                root, revision, destination, label="contract revision", required=True
            )
    return {
        "ok": True,
        "code": "SOURCE_ARCHIVED",
        "receipt": receipt_id,
        "archive_ref": meta["archive_ref"],
    }


def _settle_closed_residue_locked(root: Path, receipt_id: str, tomb: dict) -> dict:
    """Remove stale `active/` bytes for a receipt that is ALREADY closed.

    The close transaction archives the body, then unlinks the active body and
    metadata. A crash between those steps (or a foreign restore of the hot
    surface) leaves `active/<SRC>.md`(+meta) beside a valid tombstone. The
    receipt is fully reconstructed in the archive, so this is residue, never a
    deletion of SRC-024. Proof is the archived body digest against the
    tombstone's recorded digest; a mismatch is corruption, not a cleanup.
    Caller holds the project writer lock.

    T-1817: the body digest alone is not the archive. A receipt whose Contract,
    coverage or metadata sidecar is missing or weakened is a LOST archive, not
    a closed one, and reporting `ok: True` here hid that loss behind a body
    that happened to survive. The tombstone's own projection is the authority,
    so the whole bundle is proved against it before any residue is removed --
    `_closed_archive_bundle` is the one reader for that, and it already fails
    closed on every carrier it cannot prove.
    """
    try:
        _meta, _contract, _coverage, _summary = _closed_archive_bundle(
            root, receipt_id, tomb
        )
    except FileNotFoundError as exc:
        return {
            "ok": False,
            "code": "SOURCE_CORRUPTION",
            "receipt": receipt_id,
            "detail": f"closed receipt {receipt_id} has an incomplete archive: {exc}",
        }
    except (OSError, ValueError) as exc:
        return {
            "ok": False,
            "code": "SOURCE_CORRUPTION",
            "receipt": receipt_id,
            "detail": str(exc),
        }
    removed = False
    for rel, kind in (
        (f".saipen/intake/active/{receipt_id}.md", "active source body"),
        (f".saipen/intake/active/{receipt_id}.meta.json", "active source metadata"),
    ):
        path = _safe_path(root, rel, expect_file=True)
        if path.is_file() and not _is_link_or_reparse(path):
            safe_unlink_owned(path, kind=kind, ownership_root=root)
            removed = True
    # T-1610: a superseded receipt-only retirement bundle is residue of the
    # losing authority once the closed bundle above is proven. Byte-equality
    # with the archived body is the only licence to unlink it.
    try:
        _supersede_retired_bundle_locked(root, receipt_id, _meta)
    except (OSError, ValueError) as exc:
        return {
            "ok": False,
            "code": "SOURCE_CORRUPTION",
            "receipt": receipt_id,
            "detail": str(exc),
        }
    # T-1817: the caller must be able to tell "nothing to do" from "I just
    # cleaned up after a crash", and neither from "the archive itself is gone".
    # `recovered` used to be unconditionally True, which reported every repeat
    # close as a repair of damage that never happened.
    return {
        "ok": True,
        "code": "SOURCE_CLOSED",
        "receipt": receipt_id,
        "status": CLOSED_STATUS,
        "archive_ref": tomb.get("archive_ref"),
        "outcome": "RESIDUE_SETTLED" if removed else "ALREADY_CLOSED",
        "archive_verified": True,
        "recovered": bool(removed),
        "residue_removed": removed,
    }


def close_receipt(root: Path | str, receipt_id: str, *, closure_event: str | None = None) -> dict:
    """Close only with full terminal coverage; then leave the hot surface.

    Idempotent and self-healing for its own residue: if the receipt is ALREADY a
    tombstone, closure is a done fact, so the only remaining action is to
    deterministically settle any stale `active/` bytes left behind by the
    original close crash window (T-1323) -- verified against the archived body
    digest,     never inferred from the residue alone.
    """
    root = Path(root)
    if not _valid_receipt_id(receipt_id):
        return _invalid_receipt_id(receipt_id)
    try:
        with project_writer_lock(root):
            index = _read_index(root)
            tomb = index.get("tombstones", {}).get(receipt_id)
            if tomb is not None:
                return _settle_closed_residue_locked(root, receipt_id, tomb)
            if _is_archive_commit_pending(root, receipt_id, index):
                settled = _settle_archive_commit(root, receipt_id, index)
                if settled is not None:
                    return settled
            meta = _read_meta(root, receipt_id)
            if not meta:
                return {"ok": False, "code": "TICKET_NOT_FOUND", "detail": receipt_id}
            integrity = verify_integrity(root, receipt_id)
            if not integrity["ok"]:
                return integrity
            contract_gate = _contract_integrity(root, receipt_id, meta)
            if not contract_gate["ok"]:
                return contract_gate
            summary = coverage_summary(root, receipt_id)
            if not coverage_complete(root, receipt_id):
                return {
                    "ok": False,
                    "code": "SOURCE_UNRESOLVED",
                    "detail": f"unresolved: {summary['unresolved']}",
                    "coverage": summary,
                }
            open_members = sorted(
                member
                for member in linked_works(meta)
                if _board_has_work(root, member) and not _work_is_done(root, member)
            )
            if open_members:
                return {
                    "ok": False,
                    "code": "SOURCE_WORK_ACTIVE",
                    "detail": f"linked Work {', '.join(open_members)} is not DONE",
                }
            closed_at = _utc()
            meta["status"] = CLOSED_STATUS
            meta["closed_at"] = closed_at
            meta["reread_at"] = closed_at
            meta["closure_event"] = closure_event
            tombstone = {
                "schema_version": SCHEMA_VERSION,
                "receipt_id": receipt_id,
                "source_sha256": meta["source_sha256"],
                "linked_work": meta.get("linked_work"),
                "linked_works": sorted(linked_works(meta)),
                "status": CLOSED_STATUS,
                "closed_at": closed_at,
                "closure_event": closure_event,
                "archive_ref": _canonical_body_rel(
                    root, receipt_id, meta["source_sha256"], "archive"
                ),
                "requirements": summary["requirements"],
                "actionable": summary["actionable"],
                "unresolved": 0,
            }
            archived = _archive_closed_locked(root, receipt_id, meta)
            index = _read_index(root)
            index["active"].pop(receipt_id, None)
            index["tombstones"][receipt_id] = tombstone
            _write_tombstone(root, receipt_id, tombstone)
            _write_index(root, index)
            return {
                "ok": True,
                "code": "SOURCE_CLOSED",
                "receipt": receipt_id,
                "closure_event": closure_event,
                "status": CLOSED_STATUS,
                "archive_ref": archived["archive_ref"],
            }
    except (OSError, PermissionError, ValueError) as exc:
        return _write_refusal(exc)


def closable_receipts(
    root: Path | str,
    *,
    works: set[str] | list[str] | None = None,
    receipts: set[str] | list[str] | None = None,
) -> list[str]:
    """ACTIVE receipts whose last closing gate is met (T-1666).

    Full terminal coverage, and every linked Work the BOARD holds is DONE --
    with at least one such Work, so a receipt that never produced Work is not
    swept up here. Audit-bound receipts close through the same owner; inbox
    ingestion consumes their transport only after this closure. Pending audit
    references retain the Work row that consumption still reads. `works`
    narrows to receipts linking one of them, `receipts` to the named ones.
    Read-only; `close_receipt` re-proves every gate.
    """
    from .board import parse_board

    root = Path(root)
    try:
        index = _read_index(root)
        raw = _read_owned_file(
            root, ".saipen/BOARD.md", kind="source BOARD authority", max_bytes=_BOARD_MAX
        )
        tickets = parse_board(raw.decode("utf-8-sig")).get("tickets", {})
    except (OSError, ValueError):
        return []
    wanted_works = set(works) if works is not None else None
    wanted = set(receipts) if receipts is not None else None
    found: list[str] = []
    for receipt_id in sorted(index.get("active", {})):
        if wanted is not None and receipt_id not in wanted:
            continue
        meta = _read_meta(root, receipt_id)
        if not meta or meta.get("status", ACTIVE_STATUS) != ACTIVE_STATUS:
            continue
        members = linked_works(meta)
        if wanted_works is not None and not members & wanted_works:
            continue
        held = [tickets[m] for m in members if m in tickets]
        if not held or any(t.get("section") != "## DONE" for t in held):
            continue
        try:
            if not coverage_complete(root, receipt_id):
                continue
        except (OSError, ValueError):
            continue
        found.append(receipt_id)
    return found


def close_finished(
    root: Path | str,
    *,
    works: set[str] | list[str] | None = None,
    receipts: set[str] | list[str] | None = None,
) -> dict:
    """Close every receipt `closable_receipts` names (T-1666).

    Run when a gate can have just been met -- a Work reaching DONE, a clause
    reaching its disposition -- and on entering CLEAN for whatever an older
    engine left open. Each close is `close_receipt`, which re-proves
    integrity, contract, coverage and Work under the writer lock; a refusal
    closes nothing and is reported.
    """
    closed: list[str] = []
    refused: dict[str, str] = {}
    for receipt_id in closable_receipts(root, works=works, receipts=receipts):
        result = close_receipt(root, receipt_id)
        if result.get("ok"):
            closed.append(receipt_id)
        else:
            refused[receipt_id] = str(result.get("code") or "REFUSED")
    return {"ok": not refused, "closed": closed, "refused": refused}


def archive_receipt(root: Path | str, receipt_id: str) -> dict:
    """Move a CLOSED receipt out of the active surface into cold storage."""
    root = Path(root)
    if not _valid_receipt_id(receipt_id):
        return _invalid_receipt_id(receipt_id)
    try:
        with project_writer_lock(root):
            index = _read_index(root)
            if _is_archive_commit_pending(root, receipt_id, index):
                settled = _settle_archive_commit(root, receipt_id, index)
                if settled is not None:
                    return settled
            meta = _read_meta(root, receipt_id)
            if not meta:
                tomb = _read_index(root).get("tombstones", {}).get(receipt_id)
                if tomb and not tomb.get("purged"):
                    _closed_archive_bundle(root, receipt_id, tomb)
                    return {
                        "ok": True,
                        "code": "ALREADY_SATISFIED",
                        "receipt": receipt_id,
                        "archive_ref": _canonical_body_rel(
                            root, receipt_id, tomb["source_sha256"], "archive"
                        ),
                    }
                return {"ok": False, "code": "TICKET_NOT_FOUND", "detail": receipt_id}
            if meta.get("status") != CLOSED_STATUS:
                return {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "only CLOSED receipts archive",
                }
            archived = _archive_closed_locked(root, receipt_id, meta)
            index = _read_index(root)
            index["active"].pop(receipt_id, None)
            tomb = index.get("tombstones", {}).get(receipt_id)
            if tomb is None:
                tomb = {
                    "schema_version": SCHEMA_VERSION,
                    "receipt_id": receipt_id,
                    "source_sha256": meta.get("source_sha256"),
                    "linked_work": meta.get("linked_work"),
                    "status": CLOSED_STATUS,
                    "closed_at": meta.get("closed_at"),
                    "closure_event": meta.get("closure_event"),
                    "archive_ref": _canonical_body_rel(
                        root,
                        receipt_id,
                        str(meta.get("source_sha256") or ""),
                        "archive",
                    ),
                    "requirements": 0,
                    "actionable": 0,
                    "unresolved": 0,
                }
                index["tombstones"][receipt_id] = tomb
                _write_tombstone(root, receipt_id, tomb)
            _write_index(root, index)
            return {
                "ok": True,
                "code": "SOURCE_ARCHIVED",
                "receipt": receipt_id,
                "archive_ref": archived["archive_ref"],
            }
    except (OSError, PermissionError, ValueError) as exc:
        return _write_refusal(exc)


def purge_receipt(root: Path | str, receipt_id: str) -> dict:
    """Optional hard purge: keep the tombstone, remove the cold body.

    W2-003: the entire destructive delete set is PLANNED before the first
    irreversible delete. The journal operation binds the proven closed
    archive bundle, the expected revision set, the post-purge tombstone and
    the intake-index bytes, into one recoverable journal. A crash before
    COMMITTED leaves every planned target either pre- or post-state;
    recovery converges to the complete old set OR the complete new set,
    never a half-purged archive. Repeating the request after success is
    idempotent.
    """
    root = Path(root)
    if not _valid_receipt_id(receipt_id):
        return _invalid_receipt_id(receipt_id)
    try:
        with project_writer_lock(root):
            index = _read_index(root)
            tomb = index.get("tombstones", {}).get(receipt_id)
            if not tomb:
                return {"ok": False, "code": "TICKET_NOT_FOUND", "detail": receipt_id}
            if tomb.get("purged"):
                return {"ok": True, "code": "SOURCE_PURGED", "receipt": receipt_id}
            archive_dir = _archive_dir(root)
            delete_suffixes = (".md", ".meta.json", ".coverage.json", ".contract.json")
            archive_targets: list[Path] = []
            for suffix in delete_suffixes:
                rel = f".saipen/archive/source/{receipt_id}{suffix}"
                path = _safe_path(root, rel, expect_file=True)
                if path.is_file() and not _is_link_or_reparse(path):
                    archive_targets.append(path)
            distribution = _read_distribution_record(root, receipt_id)
            if distribution is not None:
                protected = _safe_path(
                    root, distribution["body_ref"], expect_file=True
                )
                if protected.is_file() and not _is_link_or_reparse(protected):
                    archive_targets.append(protected)
            revision_targets: list[Path] = []
            if archive_dir.is_dir() and not _is_link_or_reparse(archive_dir):
                for revision in sorted(archive_dir.glob(f"{receipt_id}.r*.json")):
                    if revision.is_file() and not _is_link_or_reparse(revision):
                        revision_targets.append(revision)
            new_tomb = dict(tomb)
            new_tomb["purged"] = True
            new_tomb["purged_at"] = _utc()
            index_out = _read_index(root)
            index_out["tombstones"][receipt_id] = new_tomb
            from .journal import hash_bytes, run_mutation
            from .paths import project_identity as _project_identity
            from .plan import semantic_payload_hash

            targets: list[dict] = []
            for path in archive_targets:
                targets.append(
                    {
                        "path": path.relative_to(root).as_posix(),
                        "role": "generic",
                        "action": "delete_file",
                        "content": b"",
                        "before_hash": hash_bytes(path.read_bytes()),
                        "after_hash": "",
                    }
                )
            for path in revision_targets:
                targets.append(
                    {
                        "path": path.relative_to(root).as_posix(),
                        "role": "generic",
                        "action": "delete_file",
                        "content": b"",
                        "before_hash": hash_bytes(path.read_bytes()),
                        "after_hash": "",
                    }
                )
            tomb_rel = f".saipen/intake/tombstones/{receipt_id}.json"
            index_rel = ".saipen/intake/index.json"
            new_tomb_bytes = _json_bytes(new_tomb)
            new_index_bytes = _json_bytes(index_out)
            targets.append(
                {
                    "path": tomb_rel,
                    "role": "generic",
                    "action": "write",
                    "content": new_tomb_bytes,
                    "before_hash": hash_bytes(
                        (_tombstone_dir(root) / f"{receipt_id}.json").read_bytes()
                    ),
                    "after_hash": hash_bytes(new_tomb_bytes),
                }
            )
            targets.append(
                {
                    "path": index_rel,
                    "role": "generic",
                    "action": "write",
                    "content": new_index_bytes,
                    "before_hash": hash_bytes(_index_path(root).read_bytes()),
                    "after_hash": hash_bytes(new_index_bytes),
                }
            )
            semantic_request = {
                "receipt": receipt_id,
                "delete_targets": [t["path"] for t in targets if t["action"] == "delete_file"],
            }
            committed = run_mutation(
                root,
                op_id=f"source.purge-{hash_bytes(tomb_rel.encode('utf-8'))[:12]}",
                operation="source.purge",
                agent=_agent_for_intake(root),
                project_identity=_project_identity(root),
                semantic_payload_hash=semantic_payload_hash(semantic_request),
                targets=targets,
                preconditions={t["path"]: t["before_hash"] for t in targets},
                verification_policy="none",
            )
            if not committed.get("ok"):
                return {
                    "ok": False,
                    "code": committed.get("code", "VALIDATION_FAILED"),
                    "receipt": receipt_id,
                    "detail": committed.get("detail", "plan apply failed"),
                }
            return {"ok": True, "code": "SOURCE_PURGED", "receipt": receipt_id}
    except (OSError, PermissionError, ValueError) as exc:
        return _write_refusal(exc)


def read_body(root: Path | str, receipt_id: str) -> dict:
    """Forensic retrieval: active or archived body, explicitly requested."""
    root = Path(root)
    if not _valid_receipt_id(receipt_id):
        return _invalid_receipt_id(receipt_id)
    try:
        meta = _read_meta(root, receipt_id)
        location = "active"
        rel = f".saipen/intake/active/{receipt_id}.md"
        if not meta:
            # Tombstoned/archived: look in cold storage only on explicit request.
            # Two cold namespaces, one lookup: `archive/source` holds CLOSED
            # receipts, `archive/retired` holds RETIRED ones. Forensic
            # retrieval must reach both, or "the bytes are preserved" would be
            # a promise no reader could cash.
            from .retirement import RETIRED_DIR

            for location_name, prefix in (
                ("archive", ".saipen/archive/source"),
                ("retired", RETIRED_DIR),
            ):
                try:
                    raw_meta = _read_owned_file(
                        root,
                        f"{prefix}/{receipt_id}.meta.json",
                        kind="source archive metadata",
                        max_bytes=_META_MAX,
                    )
                    meta = json.loads(raw_meta.decode("utf-8-sig"))
                    location = location_name
                    rel = f"{prefix}/{receipt_id}.md"
                    break
                except (FileNotFoundError, OSError, ValueError):
                    meta = None
    except (ValueError, OSError) as exc:
        return {"ok": False, "code": "SOURCE_CORRUPTION", "detail": str(exc)}
    if not meta:
        tomb = _read_index(root).get("tombstones", {}).get(receipt_id)
        if tomb and is_body_lost_tombstone(tomb):
            return {
                "ok": True,
                "code": BODY_LOST_STATUS,
                "status": BODY_LOST_STATUS,
                "receipt": receipt_id,
                "location": "body_lost",
                "body": None,
                "body_lost": True,
                "source_sha256": tomb.get("source_sha256"),
                "original_meta_sha256": tomb.get("original_meta_sha256"),
                "linked_work": tomb.get("linked_work"),
                "missing_body_path": tomb.get("missing_body_path"),
                "search_evidence": tomb.get("search_evidence"),
                "authority": tomb.get("authority"),
                "recorded_at": tomb.get("recorded_at"),
                "recorded_by": tomb.get("recorded_by"),
                "event_id": tomb.get("event_id"),
                "archive_ref": tomb.get("archive_ref"),
                "dependent_clauses": list(tomb.get("dependent_clauses") or []),
                "tombstone": tomb,
            }
        if tomb and tomb.get("purged"):
            return {
                "ok": False,
                "code": "SOURCE_PURGED",
                "detail": "body removed by purge; tombstone retains digest/closure",
            }
        return {"ok": False, "code": "TICKET_NOT_FOUND", "detail": receipt_id}
    try:
        distribution = (
            _distribution_projection(root, receipt_id, str(meta.get("source_sha256") or ""))
            if location in {"active", "archive"}
            else {
                "state": DISTRIBUTABLE,
                "receipt_id": receipt_id,
                "source_sha256": meta.get("source_sha256"),
            }
        )
        if location in {"active", "archive"}:
            rel = _canonical_body_rel(
                root, receipt_id, str(meta.get("source_sha256") or ""), location
            )
    except (OSError, ValueError) as exc:
        return {"ok": False, "code": "SOURCE_CORRUPTION", "detail": str(exc)}
    try:
        raw = _read_owned_file(root, rel, kind="source body", max_bytes=_BODY_MAX)
        body = raw.decode("utf-8")
    except UnicodeDecodeError:
        return {"ok": False, "code": "INVALID", "detail": "source body is not UTF-8"}
    except FileNotFoundError:
        return {
            "ok": False,
            "code": "SOURCE_PURGED",
            "detail": "body removed by purge; tombstone retains digest/closure",
        }
    except (ValueError, OSError) as exc:
        return {"ok": False, "code": "SOURCE_CORRUPTION", "detail": str(exc)}
    actual = hashlib.sha256(raw).hexdigest()
    if actual != meta.get("source_sha256"):
        return {
            "ok": False,
            "code": "SOURCE_CORRUPTION",
            "recorded": meta.get("source_sha256"),
            "actual": actual,
        }
    return {
        "ok": True,
        "receipt": receipt_id,
        "location": location,
        "body": body,
        "meta": meta,
        "source_authority": _source_authority(meta),
        "distribution": distribution,
    }


def status(root: Path | str, receipt_id: str) -> dict:
    root = Path(root)
    if not _valid_receipt_id(receipt_id):
        return _invalid_receipt_id(receipt_id)
    try:
        meta = _read_meta(root, receipt_id)
    except (ValueError, OSError) as exc:
        return {"ok": False, "code": "SOURCE_CORRUPTION", "detail": str(exc)}
    location = "active"
    if not meta:
        try:
            raw = _read_owned_file(
                root,
                f".saipen/archive/source/{receipt_id}.meta.json",
                kind="source archive metadata",
                max_bytes=_META_MAX,
            )
            meta = json.loads(raw.decode("utf-8-sig"))
            location = "archive"
        except (FileNotFoundError, OSError, ValueError):
            tomb = _read_index(root).get("tombstones", {}).get(receipt_id)
            if tomb:
                from .retirement import is_retired_tombstone

                if is_body_lost_tombstone(tomb):
                    return {
                        "ok": True,
                        "receipt": receipt_id,
                        "status": BODY_LOST_STATUS,
                        "location": "body_lost",
                        "source_sha256": tomb.get("source_sha256"),
                        "original_meta_sha256": tomb.get("original_meta_sha256"),
                        "linked_work": tomb.get("linked_work"),
                        "missing_body_path": tomb.get("missing_body_path"),
                        "search_evidence": tomb.get("search_evidence"),
                        "authority": tomb.get("authority"),
                        "recorded_at": tomb.get("recorded_at"),
                        "recorded_by": tomb.get("recorded_by"),
                        "event_id": tomb.get("event_id"),
                        "archive_ref": tomb.get("archive_ref"),
                        "dependent_clauses": list(tomb.get("dependent_clauses") or []),
                    }
                if is_retired_tombstone(tomb):
                    return {
                        "ok": True,
                        "receipt": receipt_id,
                        "status": tomb.get("status"),
                        "location": "retired",
                        "source_sha256": tomb.get("source_sha256"),
                        "linked_work": tomb.get("linked_work"),
                        "reason": tomb.get("reason"),
                        "evidence": tomb.get("evidence"),
                        "evidence_note": tomb.get("evidence_note"),
                        "authority_receipt": tomb.get("authority_receipt"),
                        "authority_grant": tomb.get("authority_grant"),
                        "retirement_event": tomb.get("retirement_event"),
                        "discovery_event": tomb.get("discovery_event"),
                        "evidence_bound_event": tomb.get("evidence_bound_event"),
                        "retired_at": tomb.get("retired_at"),
                        "retired_by": tomb.get("retired_by"),
                        "archive_ref": tomb.get("archive_ref"),
                        "ticket_ref": tomb.get("ticket_ref"),
                    }
                if not tomb.get("purged"):
                    try:
                        _closed_archive_bundle(
                            root,
                            receipt_id,
                            tomb,
                            allow_active_fallback=False,
                        )
                    except (FileNotFoundError, OSError, ValueError) as exc:
                        return {"ok": False, "code": "SOURCE_CORRUPTION", "detail": str(exc)}
                try:
                    distribution = _distribution_projection(
                        root,
                        receipt_id,
                        str(tomb.get("source_sha256") or ""),
                    )
                except (OSError, ValueError) as exc:
                    return {"ok": False, "code": "SOURCE_CORRUPTION", "detail": str(exc)}
                return {
                    "ok": True,
                    "receipt": receipt_id,
                    "status": tomb.get("status"),
                    "location": "purged" if tomb.get("purged") else "tombstone",
                    "source_sha256": tomb.get("source_sha256"),
                    "linked_work": tomb.get("linked_work"),
                    "closure_event": tomb.get("closure_event"),
                    "coverage": {
                        "requirements": tomb.get("requirements", 0),
                        "actionable": tomb.get("actionable", 0),
                        "terminal": tomb.get("actionable", 0),
                        "unresolved": [],
                    },
                    "distribution": distribution,
                }
            return {"ok": False, "code": "TICKET_NOT_FOUND", "detail": receipt_id}
    recovery_meta = meta.get("recovery") if isinstance(meta, dict) else None
    if (
        location == "archive"
        and isinstance(recovery_meta, dict)
        and recovery_meta.get("method") in PRESERVING_RECOVERY_METHODS
    ):
        # T-1300: a tombstone-authoritative recovery preserves the legacy
        # Contract/coverage verbatim instead of a valid engine ledger. Its one
        # canonical reader is the attribution proof (T-1315); anything it
        # cannot prove stays corruption.
        proof = evaluate_terminal_recovered_source_attribution(root, receipt_id)
        if not proof.get("attributable"):
            return {
                "ok": False,
                "code": "SOURCE_CORRUPTION",
                "receipt": receipt_id,
                "surface": (
                    f".saipen/archive/source/{receipt_id}.md"
                    if str(proof.get("reason", "")).startswith("ARCHIVE_BODY_")
                    else f".saipen/archive/source/{receipt_id}.*"
                ),
                "reason": proof.get("reason"),
                "detail": f"recovered receipt {receipt_id} is not provable: {proof.get('reason')}",
                "diagnosis": proof,
            }
        summary = {
            "receipt": receipt_id,
            "requirements": proof["requirements"],
            "actionable": proof["requirements"],
            "terminal": proof["terminal"],
            "dispositions": {},
            "unresolved": [],
            "recovery": {
                "method": proof["recovery_method"],
                "record": proof["recovery_record"],
                "linked_work": proof["linked_work"],
            },
        }
    elif location == "archive":
        try:
            raw = _read_owned_file(
                root,
                f".saipen/archive/source/{receipt_id}.coverage.json",
                kind="source archive coverage",
                max_bytes=_LEDGER_MAX,
            )
            archived_ledger = json.loads(raw.decode("utf-8-sig"))
        except (FileNotFoundError, OSError, ValueError) as exc:
            return {"ok": False, "code": "SOURCE_CORRUPTION", "detail": str(exc)}
        try:
            summary = _coverage_summary_from_ledger(receipt_id, archived_ledger)
        except ValueError as exc:
            return {"ok": False, "code": "SOURCE_CORRUPTION", "detail": str(exc)}
        try:
            index = _read_index(root)
            projection = index.get("tombstones", {}).get(receipt_id) or index.get(
                "active", {}
            ).get(receipt_id)
            if not isinstance(projection, dict):
                raise ValueError(f"archive {receipt_id} has no index projection")
            _closed_archive_bundle(
                root,
                receipt_id,
                projection,
                allow_active_fallback=False,
            )
        except (FileNotFoundError, OSError, ValueError) as exc:
            return {"ok": False, "code": "SOURCE_CORRUPTION", "detail": str(exc)}
    else:
        try:
            summary = coverage_summary(root, receipt_id)
        except (OSError, ValueError) as exc:
            return {
                "ok": False,
                "code": "SOURCE_CORRUPTION",
                "receipt": receipt_id,
                "surface": f".saipen/intake/coverage/{receipt_id}.json",
                "detail": str(exc),
                "recovery_action": f"saipen source reconcile {receipt_id}",
            }
    try:
        distribution = _distribution_projection(
            root, receipt_id, str(meta.get("source_sha256") or "")
        )
    except (OSError, ValueError) as exc:
        return {"ok": False, "code": "SOURCE_CORRUPTION", "detail": str(exc)}
    return {
        "ok": True,
        "receipt": receipt_id,
        "status": meta.get("status"),
        "location": location,
        "source_kind": meta.get("source_kind"),
        "source_sha256": meta.get("source_sha256"),
        "linked_work": meta.get("linked_work"),
        "linked_works": sorted(linked_works(meta)),
        "amends": meta.get("amends"),
        "closure_event": meta.get("closure_event"),
        "coverage": summary,
        "distribution": distribution,
    }


def active_receipt_works(root: Path | str) -> tuple[set[str], set[str]]:
    """`(ACTIVE receipt ids, Work held by sources or pending audit)` (T-1640).

    A receipt names a Work by membership (`linked_work`, `linked_works`) or by
    a coverage clause bound to it (`source disp --work`). Each is a lookup a
    later receipt verb performs on the BOARD -- `_work_is_done`,
    `_board_has_work` -- so a consumer that removes BOARD records keeps
    exactly this set, and asks the owner of the receipt shape for it.

    An unconsumed captured audit binding also retains its Work after Source
    closure: deletion still checks that DONE row. Use the audit owner's
    read-only provenance projection; CLOSED receipts never become ACTIVE.

    Raises `ValueError`/`OSError` when the surface cannot be read. A caller
    that prunes must refuse on that: an unreadable receipt is not a receipt
    that names nothing.
    """
    root = Path(root)
    active = _read_index(root).get("active") or {}
    if not isinstance(active, dict):
        raise ValueError("source intake index active projection is not an object")
    works: set[str] = set()
    for receipt_id in sorted(active):
        works |= linked_works(_read_meta(root, receipt_id))
        rows = _read_coverage(root, receipt_id).get("requirements") or {}
        for row in rows.values():
            work = str(row.get("work") or "").strip() if isinstance(row, dict) else ""
            if work:
                works.add(work)
    from . import audit_inbox

    audit = audit_inbox.provenance_trace(root)
    if not audit.get("ok"):
        raise ValueError(f"pending audit references cannot be read: {audit.get('detail')}")
    works.update(
        str(row["work"])
        for row in audit.get("rows") or []
        if row.get("work") and row.get("transport_state") != audit_inbox.DELETED
    )
    return set(active), works


def active_receipts(
    root: Path | str, *, work: str | None = None, coverage: bool = True
) -> list[dict]:
    """Cheap hot projection: index + metadata only; never opens source bodies."""
    root = Path(root)
    result = []
    index = _read_index(root)
    active = index.get("active", {})
    if not isinstance(active, dict):
        raise ValueError("source intake index active projection is not an object")
    for receipt_id in sorted(active):
        if not _valid_receipt_id(receipt_id):
            raise ValueError(f"invalid source receipt id: {receipt_id!r}")
        try:
            meta = _read_meta(root, receipt_id)
        except (OSError, ValueError) as exc:
            raise ValueError(f"active receipt {receipt_id} metadata unreadable: {exc}") from exc
        if not meta:
            raise ValueError(f"active receipt {receipt_id} has no metadata")
        projection = active.get(receipt_id)
        if not isinstance(projection, dict) or projection.get("source_sha256") != meta.get(
            "source_sha256"
        ):
            raise ValueError(f"active receipt {receipt_id} index metadata drift")
        if work is not None and not is_linked_to(meta, work):
            continue
        if not coverage:
            result.append(
                {
                    "receipt": receipt_id,
                    "source_sha256": meta.get("source_sha256"),
                    "linked_work": meta.get("linked_work"),
                }
            )
            continue
        summary = coverage_summary(root, receipt_id)
        result.append(
            {
                "receipt": receipt_id,
                "source_sha256": meta.get("source_sha256"),
                "linked_work": meta.get("linked_work"),
                "requirements": summary["requirements"],
                "terminal": summary["terminal"],
                "unresolved": len(summary["unresolved"]),
                "distribution": _distribution_projection(
                    root, receipt_id, str(meta.get("source_sha256") or "")
                ),
            }
        )
    return result


def recover_orphans(root: Path | str) -> dict:
    """Read-only crash diagnostic; never deletes or invents source intent."""
    root = Path(root)
    index = _read_index(root)
    indexed = set(index.get("active", {}))
    orphans = []
    for receipt_id in sorted(indexed):
        if not _valid_receipt_id(receipt_id):
            continue
        try:
            _read_owned_file(
                root,
                f".saipen/intake/active/{receipt_id}.md",
                kind="source body",
                max_bytes=_BODY_MAX,
            )
            active_body = True
        except FileNotFoundError:
            active_body = False
        except (ValueError, OSError):
            active_body = True
        try:
            _read_owned_file(
                root,
                f".saipen/archive/source/{receipt_id}.md",
                kind="source body",
                max_bytes=_BODY_MAX,
            )
            archived_body = True
        except FileNotFoundError:
            archived_body = False
        except (ValueError, OSError):
            archived_body = False
        if not active_body and archived_body:
            orphans.append(
                {
                    "receipt": receipt_id,
                    "state": "ARCHIVE_COMMIT_PENDING",
                    "source_sha256": index["active"][receipt_id].get("source_sha256"),
                }
            )
    active = _active_dir(root)
    if active.is_dir() and not _is_link_or_reparse(active):
        for body in sorted(active.glob("SRC-*.md")):
            receipt_id = body.stem
            # T-1323: stale active residue of a receipt that is ALREADY a
            # tombstone is not an orphan -- the receipt is reconstructed in the
            # archive. Only a body with no active meta AND no tombstone is a
            # genuine unreconstructed orphan.
            if receipt_id in index.get("tombstones", {}):
                continue
            if receipt_id not in indexed or not _read_meta(root, receipt_id):
                try:
                    raw = _read_owned_file(
                        root,
                        f".saipen/intake/active/{receipt_id}.md",
                        kind="source body",
                        max_bytes=_BODY_MAX,
                    )
                    digest = hashlib.sha256(raw).hexdigest()
                except (OSError, ValueError):
                    digest = None
                orphans.append(
                    {
                        "receipt": receipt_id,
                        "state": "ORPHAN_RECEIPT",
                        "source_sha256": digest,
                    }
                )
    report = {"ok": True, "code": "ORPHAN_RECEIPTS", "orphans": orphans}
    pruned = pruned_work_rows(root)
    if pruned:
        report["pruned_work_rows"] = pruned
        if any(row.get("state") == "PRUNED_ROW" and row.get("evidence") for row in pruned):
            report["recovery_command"] = "saipen source recover --confirm"
        lost_rows = [row for row in pruned if row.get("state") == "ROW_LOST"]
        if lost_rows:
            report["accept_loss_commands"] = [
                f"saipen source accept-work-loss {rid} --work {row['work']} --authority <SRC-###>"
                for row in lost_rows
                for rid in (row.get("receipts") or [])
            ]
    return report


def dangling_linked_work(root: Path | str) -> dict[str, str]:
    """ACTIVE receipts whose `linked_work` is not on the BOARD (T-2050).

    The same edge `validate_project` refuses. Read-only: `{receipt: work}` for
    every active receipt that names a Work the BOARD no longer holds, so both
    the report and the restore act on exactly the link the validator reports.
    """
    root = Path(root)
    index = _read_index(root)
    active = index.get("active") or {}
    if not isinstance(active, dict):
        return {}
    from .board import parse_board

    raw = _read_owned_file(
        root, ".saipen/BOARD.md", kind="source BOARD authority", max_bytes=_BOARD_MAX
    )
    tickets = parse_board(raw.decode("utf-8-sig")).get("tickets", {})
    dangling: dict[str, str] = {}
    for receipt_id in sorted(active):
        if not _valid_receipt_id(receipt_id):
            continue
        linked = str((_read_meta(root, receipt_id) or {}).get("linked_work") or "").strip()
        if linked and linked not in tickets:
            dangling[receipt_id] = linked
    return dangling


def pruned_work_rows(root: Path | str) -> list[dict]:
    """Active receipts whose Work row an earlier scrub moved (T-2050).

    Read-only. A row an ACTIVE receipt still names is a broken link, not a
    deleted record: the scrub moved the line verbatim into
    `SCRUB_EVIDENCE_ROOT`, so the report names both the Work and the evidence
    that still holds it, and `state` says whether the bytes are there at all.
    """
    root = Path(root)
    try:
        dangling = dangling_linked_work(root)
    except (OSError, ValueError):
        return []
    missing = sorted(set(dangling.values()))
    if not missing:
        return []
    receipts_by_work: dict[str, list[str]] = {}
    for receipt_id, work in dangling.items():
        receipts_by_work.setdefault(work, []).append(receipt_id)
    from . import board_scrub

    found = board_scrub.pruned_rows(root, missing)
    return [
        {
            "work": tid,
            "state": "PRUNED_ROW" if tid in found else "ROW_LOST",
            "evidence": found.get(tid, ("", ""))[1] or None,
            "receipts": receipts_by_work[tid],
        }
        for tid in missing
    ]


def recover_reports(root: Path | str, receipt_id: object) -> bool:
    """Does `source recover` have anything to say about this receipt?

    T-1476. `source recover` is read-only, so it is a route out of a stuck
    closure only when it reports the stuck receipt. Anything else -- a receipt
    retired under its live Work, a corrupt body -- gets `orphans: []`, the
    state never changes, and every agent generation re-runs the same route.
    """
    try:
        report = recover_orphans(root)
    except (OSError, ValueError):
        return False
    if any(item.get("receipt") == receipt_id for item in report.get("orphans") or []):
        return True
    # T-2050: a row an earlier scrub moved is now a route, so the receipt that
    # names it is no longer a dead end for this command.
    return bool(report.get("pruned_work_rows"))


def validate_project(root: Path | str) -> list[str]:
    """Structural validation only; no LLM-level semantic interpretation."""
    root = Path(root)
    index_path = _index_path(root)
    try:
        board_links = _board_source_links(root)
    except (OSError, ValueError) as exc:
        return [f"source receipt BOARD projection unreadable: {exc}"]
    if not index_path.exists():
        return [
            f"BOARD Work {work} references missing source receipt {receipt_id}"
            for work, receipts in board_links.items()
            for receipt_id in sorted(receipts)
        ]
    errors: list[str] = []
    try:
        raw = _read_owned_file(
            root, ".saipen/intake/index.json", kind="source intake index", max_bytes=_INDEX_MAX
        )
        index = _decode_index(json.loads(raw.decode("utf-8-sig")))
    except (OSError, ValueError) as exc:
        return [f"source intake index unreadable: {exc}"]
    seen_digests: dict[str, str] = {}
    board: dict | None = None
    board_tickets: dict = {}
    try:
        from .board import parse_board

        raw_board = _read_owned_file(
            root,
            ".saipen/BOARD.md",
            kind="source BOARD authority",
            max_bytes=_BOARD_MAX,
        )
        board = parse_board(raw_board.decode("utf-8-sig"))
        board_tickets = board.get("tickets", {})
    except (OSError, ValueError):
        board = None
        board_tickets = {}
    for receipt_id, projection in index.get("active", {}).items():
        if not INTENT_RE.fullmatch(receipt_id):
            errors.append(f"invalid source receipt id {receipt_id!r}")
            continue
        try:
            meta = _read_meta(root, receipt_id)
        except (OSError, ValueError) as exc:
            errors.append(f"active receipt {receipt_id} metadata unreadable: {exc}")
            continue
        if not meta:
            errors.append(f"active receipt {receipt_id} has no metadata")
            continue
        if meta.get("status") == CLOSED_STATUS:
            errors.append(f"closed receipt {receipt_id} remains in active surface")
        try:
            integrity = verify_integrity(root, receipt_id)
        except (OSError, ValueError) as exc:
            integrity = {"ok": False, "code": "SOURCE_CORRUPTION", "detail": str(exc)}
        if not integrity["ok"]:
            if integrity["code"] != "SOURCE_BODY_NOT_DISTRIBUTED":
                errors.append(f"active receipt {receipt_id}: {integrity['code']}")
        digest = meta.get("source_sha256")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            errors.append(f"active receipt {receipt_id} has invalid source_sha256")
        elif digest in seen_digests:
            errors.append(
                f"exact duplicate active receipts {seen_digests[digest]} and {receipt_id}"
            )
        else:
            seen_digests[digest] = receipt_id
        if not isinstance(projection, dict):
            errors.append(f"active receipt {receipt_id} index projection is not an object")
        elif projection.get("source_sha256") != digest:
            errors.append(f"active receipt {receipt_id} index digest drift")
        try:
            contract = _read_contract(root, receipt_id)
        except (OSError, ValueError) as exc:
            contract = None
            errors.append(f"active receipt {receipt_id} Work Contract unreadable: {exc}")
        if not contract:
            errors.append(f"active receipt {receipt_id} has no Work Contract")
        elif contract.get("source_sha256") != digest:
            errors.append(f"active receipt {receipt_id} CONTRACT_DRIFT")
        else:
            clauses = contract.get("clauses", {})
            try:
                coverage = _read_coverage(root, receipt_id)
            except (OSError, ValueError) as exc:
                errors.append(f"active receipt {receipt_id} coverage unreadable: {exc}")
                coverage = None
            if not isinstance(clauses, dict):
                errors.append(f"active receipt {receipt_id} Contract clauses are not an object")
                clauses = {}
            if coverage is not None:
                try:
                    _validate_contract_coverage(receipt_id, contract, coverage)
                except (OSError, ValueError) as exc:
                    errors.append(
                        f"active receipt {receipt_id} contract/coverage invalid: {exc}"
                    )
            contract_ids = set(clauses)
            coverage_ids = set() if coverage is None else set(coverage.get("requirements", {}))
            if contract_ids != coverage_ids:
                errors.append(
                    f"active receipt {receipt_id} contract/coverage clause drift: "
                    f"contract={len(contract_ids)} coverage={len(coverage_ids)}"
                )
            try:
                revision = int(contract.get("interpretation_revision", 0))
            except (TypeError, ValueError):
                revision = 0
                errors.append(f"active receipt {receipt_id} has invalid contract revision")
            if revision > 0:
                try:
                    _contract_revision_integrity(root, receipt_id, contract)
                except (ValueError, OSError) as exc:
                    errors.append(
                        f"active receipt {receipt_id} contract revision chain: {exc}"
                    )
        linked = meta.get("linked_work")
        if linked:
            ticket = board_tickets.get(linked)
            if ticket is None:
                from . import board_scrub

                pruned_map = board_scrub.pruned_rows(root, [linked])
                if linked in pruned_map:
                    # T-2050: scrub evidence exists -> executable restore route.
                    errors.append(
                        f"active receipt {receipt_id} references missing Work {linked}"
                        " -- saipen source recover --confirm re-inserts the row an earlier scrub moved"
                    )
                else:
                    # F1: ROW_LOST (evidence: null) -> never recommend source recover --confirm
                    # when no scrub evidence exists; offer rebind or authority-witnessed work-loss acceptance.
                    errors.append(
                        f"active receipt {receipt_id} references missing Work {linked} "
                        f"(ROW_LOST, evidence: null) -- rebind with "
                        f"`saipen source rebind {receipt_id} --work <T-###> --reason <CODE> --authority <SRC-###>` "
                        f"or accept loss with "
                        f"`saipen source accept-work-loss {receipt_id} --work {linked} --authority <SRC-###>`"
                    )
            else:
                projected = {
                    value.strip()
                    for value in str(ticket.get("fields", {}).get("source_receipts") or "").split(
                        ","
                    )
                    if value.strip()
                }
                if receipt_id not in projected:
                    errors.append(
                        f"active receipt {receipt_id} linkage missing from BOARD Work {linked}"
                    )
                if ticket.get("section") == "## DONE":
                    try:
                        complete = coverage_complete(root, receipt_id)
                    except (OSError, ValueError) as exc:
                        complete = False
                        errors.append(f"active receipt {receipt_id} coverage unreadable: {exc}")
                    if not complete:
                        errors.append(
                            f"DONE Work {linked} has unresolved source receipt {receipt_id}"
                        )
        amends = meta.get("amends")
        if amends:
            if not _valid_receipt_id(amends):
                errors.append(f"active receipt {receipt_id} has invalid amends {amends!r}")
            elif amends not in index.get("active", {}) and amends not in index.get(
                "tombstones", {}
            ):
                errors.append(
                    f"active receipt {receipt_id} references missing amended receipt {amends}"
                )
    for receipt_id, tomb in index.get("tombstones", {}).items():
        if receipt_id in index.get("active", {}):
            errors.append(f"receipt {receipt_id} is both active and tombstoned")
        if not isinstance(tomb, dict):
            errors.append(f"tombstone {receipt_id} projection is not an object")
            continue
        from .retirement import is_retired_tombstone, retirement_tombstone_errors

        retired = is_retired_tombstone(tomb)
        body_lost = is_body_lost_tombstone(tomb)
        work_lost = is_work_lost_tombstone(tomb)
        if retired:
            errors.extend(retirement_tombstone_errors(receipt_id, tomb))
        elif body_lost:
            errors.extend(body_lost_tombstone_errors(root, receipt_id, tomb))
        elif work_lost:
            errors.extend(work_lost_tombstone_errors(root, receipt_id, tomb))
        elif tomb.get("status") != CLOSED_STATUS or tomb.get("unresolved") != 0:
            errors.append(f"tombstone {receipt_id} lacks verified closed coverage")
        if not retired and not body_lost and not work_lost:
            try:
                expected_archive = _canonical_body_rel(
                    root,
                    receipt_id,
                    str(tomb.get("source_sha256") or ""),
                    "archive",
                )
            except (OSError, ValueError) as exc:
                expected_archive = None
                errors.append(f"tombstone {receipt_id} distribution invalid: {exc}")
            if expected_archive is not None and not _archive_ref_matches(
                tomb.get("archive_ref"), receipt_id, expected_archive
            ):
                errors.append(f"tombstone {receipt_id} has invalid archive_ref")
        tomb_path = _tombstone_dir(root) / f"{receipt_id}.json"
        if not tomb_path.is_file() or _is_link_or_reparse(tomb_path):
            errors.append(f"tombstone {receipt_id} file missing or unsafe")
        else:
            try:
                tomb_raw = _read_owned_file(
                    root,
                    f".saipen/intake/tombstones/{receipt_id}.json",
                    kind="source tombstone",
                    max_bytes=_META_MAX,
                )
                if json.loads(tomb_raw.decode("utf-8-sig")) != tomb:
                    errors.append(f"tombstone {receipt_id} differs from index projection")
            except (OSError, ValueError) as exc:
                errors.append(f"tombstone {receipt_id} unreadable: {exc}")
        if retired:
            # A retired bundle is verified against its OWN carriers: the exact
            # body bytes, the archived metadata's retirement block and the
            # ticket record its `ticket_ref` names. `_closed_archive_bundle`
            # would refuse it for lacking terminal coverage, which is the truth
            # about it, not a defect in it.
            from .retirement import retired_archive_errors

            errors.extend(retired_archive_errors(root, receipt_id, tomb))
        elif body_lost:
            # Validated above via `body_lost_tombstone_errors`: no body exists
            # by definition, and no contract/coverage/PASS is ever fabricated.
            pass
        elif work_lost:
            # Validated above via `work_lost_tombstone_errors`: body, meta,
            # contract and HISTORY_LOST coverage live under WORK_LOST_DIR with
            # exact SHA-256 verification and no PASS evidence is fabricated.
            pass
        elif not tomb.get("purged"):
            try:
                _meta, _contract, _coverage, archive_summary = _closed_archive_bundle(
                    root, receipt_id, tomb
                )
                for field, expected in (
                    ("requirements", archive_summary["requirements"]),
                    ("actionable", archive_summary["actionable"]),
                    ("unresolved", len(archive_summary["unresolved"])),
                ):
                    if tomb.get(field) != expected:
                        errors.append(
                            f"tombstone {receipt_id} {field} count drift: "
                            f"recorded={tomb.get(field)!r} derived={expected!r}"
                        )
            except (FileNotFoundError, OSError, ValueError) as exc:
                errors.append(f"closed receipt {receipt_id} archive bundle invalid: {exc}")
    # The forensic namespace itself: a ticket record nobody points at, a stray
    # bundle, a linked node, or retired Work still on BOARD is invisible to the
    # per-tombstone checks above.
    from .retirement import retired_namespace_errors

    errors.extend(retired_namespace_errors(root, index, board_tickets))
    try:
        credential_gate = _legacy_sensitive_source_gate(root)
    except (OSError, ValueError) as exc:
        credential_gate = {"ok": False, "code": "SOURCE_CORRUPTION", "detail": str(exc)}
    if not credential_gate.get("ok"):
        errors.append(
            f"source credential gate: {credential_gate.get('code', 'SOURCE_CORRUPTION')} "
            f"{credential_gate.get('detail', '')}".rstrip()
        )
    # A closed, archived redacted-derivative receipt is NOT appended here: the
    # archive is immutable, so an error line would be a permanent failure no
    # future work could clear. The fact stays queryable through
    # `_source_authority` / the gate's `lost_originals` field instead.
    known_receipts = set(index.get("active", {})) | set(index.get("tombstones", {}))
    for work, receipts in board_links.items():
        for receipt_id in sorted(receipts):
            if receipt_id not in known_receipts:
                errors.append(f"BOARD Work {work} references missing source receipt {receipt_id}")
    for orphan in recover_orphans(root)["orphans"]:
        errors.append(f"ORPHAN_RECEIPT {orphan['receipt']}")
    return errors


# ---------------------------------------------------------------------------
# T-1300 (AUDAPACK T-171): canonical recovery of contradictory intake state.
#
# The AUDAPACK SRC-038 fixture carried an ACTIVE index entry, an ACTIVE body
# + metadata, a never-developed (seeded-empty) Contract, a 16-requirement
# agent-authored legacy coverage ledger that is terminal 16/16, and an
# agent-authored legacy tombstone asserting the consumed source -- all at
# once, with NO archive bundle. That state must never silently exist and it
# must never be healed by deleting evidence. `reconcile_receipt` surveys every
# authoritative surface, returns a structured contradiction report, and
# converges to the canonical tombstone-authoritative terminal state ONLY when
# every strong-proof gate agrees; any disagreement fails closed with zero
# mutations. Restored 2026-09-24 from XP-000001, which was applied to this
# tree on 2026-09-07 but never committed, and so was lost.
# ---------------------------------------------------------------------------

RECOVERY_METHOD = "TOMBSTONE_AUTHORITATIVE"
_RECOVERED_CONTRACT_RESIDUE = "seeded-empty-invalid-residue"


def _surface_json(
    root: Path, rel: str, kind: str, max_bytes: int
) -> tuple[str, object | None, str | None]:
    """Read one authoritative JSON surface. Returns (state, value, detail).

    state is one of OK | ABSENT | INVALID. Never raises for a bounded
    read/decode problem: the survey must be able to CLASSIFY a broken
    surface, not crash over it.
    """
    try:
        raw = _read_owned_file(root, rel, kind=kind, max_bytes=max_bytes)
    except FileNotFoundError:
        return "ABSENT", None, None
    except (ValueError, OSError) as exc:
        return "INVALID", None, str(exc)
    try:
        return "OK", json.loads(raw.decode("utf-8-sig")), None
    except (UnicodeDecodeError, ValueError) as exc:
        return "INVALID", None, str(exc)


def _board_work_section(root: Path, work: str | None) -> str | None:
    """Canonical BOARD section of `work`, or None when it does not exist."""
    if not work:
        return None
    try:
        from .board import parse_board

        raw = _read_owned_file(
            root, ".saipen/BOARD.md", kind="source BOARD authority", max_bytes=_BOARD_MAX
        )
        board = parse_board(raw.decode("utf-8-sig"))
    except (OSError, ValueError):
        return None
    ticket = board.get("tickets", {}).get(work)
    return ticket.get("section") if isinstance(ticket, dict) else None


def _audit_inbox_entry(root: Path, receipt_id: str) -> dict | None:
    """The audit-inbox layer bound to `receipt_id`, when one exists."""
    state, doc, _detail = _surface_json(
        root, ".saipen/intake/audit_inbox.json", "audit inbox authority", _INDEX_MAX
    )
    if state != "OK" or not isinstance(doc, dict):
        return None
    layers = doc.get("layers")
    if not isinstance(layers, dict):
        return None
    for _name, entry in sorted(layers.items()):
        if isinstance(entry, dict) and entry.get("receipt_id") == receipt_id:
            return entry
    return None


def _archive_surface_names(root: Path, receipt_id: str) -> list[str]:
    archive_dir = _archive_dir(root)
    if not archive_dir.is_dir() or _is_link_or_reparse(archive_dir):
        return []
    return sorted(
        path.name
        for path in archive_dir.glob(f"{receipt_id}.*")
        if path.is_file() and not _is_link_or_reparse(path)
    )


def _active_contract_state(contract: object) -> str:
    """Classify the ACTIVE Contract for recovery: residue or developed."""
    if not isinstance(contract, dict):
        return "INVALID"
    if (
        contract.get("interpretation_revision") == 0
        and contract.get("clauses") == {}
        and contract.get("derived_at") is None
    ):
        return _RECOVERED_CONTRACT_RESIDUE
    return "DEVELOPED"


def _reconcile_survey(root: Path, receipt_id: str) -> dict:
    """Read-only survey of every authoritative surface for one receipt."""
    findings: dict[str, object] = {}
    contradictions: list[str] = []

    index: dict | None = None
    try:
        index = _read_index(root)
    except (OSError, ValueError) as exc:
        contradictions.append(f"intake index unreadable: {exc}")
    index_active = index.get("active", {}).get(receipt_id) if index else None
    index_tomb = index.get("tombstones", {}).get(receipt_id) if index else None
    if index_tomb is not None:
        if index_active is not None:
            return {
                "ok": False,
                "code": "SOURCE_CORRUPTION",
                "receipt": receipt_id,
                "terminal": False,
                "recoverable": False,
                "contradictions": ["intake index holds both active and tombstone projections"],
                "findings": {"index_tombstone": "present", "index_active": "present"},
            }
        terminal_status = status(root, receipt_id)
        if not terminal_status.get("ok"):
            return {
                "ok": False,
                "code": "SOURCE_CORRUPTION",
                "receipt": receipt_id,
                "terminal": True,
                "recoverable": False,
                "contradictions": [terminal_status.get("detail", "terminal status is invalid")],
                "findings": {"index_tombstone": "present", "status": terminal_status},
            }
        return {
            "ok": True,
            "code": "ALREADY_RECONCILED",
            "receipt": receipt_id,
            "terminal": True,
            "recoverable": False,
            "contradictions": [],
            "findings": {"index_tombstone": "present"},
        }
    if index_active is None:
        contradictions.append("intake index has no active projection for this receipt")

    findings["index_active_digest"] = (
        index_active.get("source_sha256") if isinstance(index_active, dict) else None
    )

    active_digest: str | None = None
    try:
        body_raw = _read_owned_file(
            root,
            f".saipen/intake/active/{receipt_id}.md",
            kind="source body",
            max_bytes=_BODY_MAX,
        )
        active_digest = hashlib.sha256(body_raw).hexdigest()
        findings["active_body"] = "present"
    except FileNotFoundError:
        findings["active_body"] = "absent"
        contradictions.append("active source body absent")
    except (ValueError, OSError) as exc:
        findings["active_body"] = "INVALID"
        contradictions.append(f"active source body unreadable: {exc}")

    meta_state, meta, meta_detail = _surface_json(
        root,
        f".saipen/intake/active/{receipt_id}.meta.json",
        "source metadata",
        _META_MAX,
    )
    findings["active_metadata"] = meta_state.lower()
    meta_digest = meta.get("source_sha256") if isinstance(meta, dict) else None
    findings["active_metadata_digest"] = meta_digest
    if meta_state == "ABSENT":
        contradictions.append("active source metadata absent")
    elif meta_state == "INVALID":
        contradictions.append(f"active source metadata invalid: {meta_detail}")
    elif not isinstance(meta, dict) or meta.get("receipt_id") != receipt_id:
        contradictions.append("active source metadata receipt id mismatch")
    elif meta.get("status") != ACTIVE_STATUS:
        contradictions.append(f"active source metadata status {meta.get('status')!r}")

    contract_state, contract, contract_detail = _surface_json(
        root,
        f".saipen/intake/contracts/{receipt_id}.json",
        "source Contract",
        _LEDGER_MAX,
    )
    contract_class = _active_contract_state(contract) if contract_state == "OK" else contract_state
    findings["active_contract"] = contract_class.lower()
    if contract_state == "INVALID":
        contradictions.append(f"active Contract invalid: {contract_detail}")
    if contract_state == "OK" and _active_contract_state(contract) == "DEVELOPED":
        contradictions.append(
            "active Contract is developed (interpretation_revision >= 1): "
            "use the official close path, not tombstone-authoritative recovery"
        )

    coverage_state, coverage, coverage_detail = _surface_json(
        root,
        f".saipen/intake/coverage/{receipt_id}.json",
        "source coverage",
        _LEDGER_MAX,
    )
    findings["active_coverage"] = coverage_state.lower()
    requirements = coverage.get("requirements") if isinstance(coverage, dict) else None
    terminal = 0
    total = 0
    if coverage_state == "ABSENT":
        contradictions.append("active coverage absent")
    elif coverage_state == "INVALID":
        contradictions.append(f"active coverage invalid: {coverage_detail}")
    elif not isinstance(requirements, dict) or not requirements:
        contradictions.append("active coverage carries no requirements")
    else:
        total = len(requirements)
        non_terminal = sorted(
            rid
            for rid, entry in requirements.items()
            if not (isinstance(entry, dict) and entry.get("disposition") in TERMINAL_DISPOSITIONS)
        )
        terminal = total - len(non_terminal)
        if non_terminal:
            contradictions.append(
                "coverage carries non-terminal requirements: " + ", ".join(non_terminal[:5])
            )
    findings["coverage_requirements"] = total
    findings["coverage_terminal"] = terminal

    tomb_state, tomb, tomb_detail = _surface_json(
        root,
        f".saipen/intake/tombstones/{receipt_id}.json",
        "source tombstone",
        _META_MAX,
    )
    findings["tombstone_file"] = tomb_state.lower()
    legacy_digest: str | None = None
    legacy_work: str | None = None
    legacy_closed_at: str | None = None
    legacy_closure_event: str | None = None
    legacy_actionable: int | None = None
    legacy_terminal: int | None = None
    if tomb_state == "ABSENT":
        contradictions.append("terminal tombstone file absent")
    elif tomb_state == "INVALID":
        contradictions.append(f"tombstone file invalid: {tomb_detail}")
    elif not isinstance(tomb, dict):
        contradictions.append("tombstone file is not an object")
    elif tomb.get("archive_ref") is not None:
        contradictions.append(
            "tombstone file already carries the engine schema -- an interrupted "
            "normal close; use the official settle/archive path"
        )
    else:
        closure = tomb.get("closure")
        consumption = tomb.get("consumption")
        legacy_digest = tomb.get("source_sha256")
        legacy_work = tomb.get("linked_work")
        legacy_closed_at = tomb.get("closed_at")
        if tomb.get("receipt_id") != receipt_id:
            contradictions.append("tombstone receipt id mismatch")
        if not isinstance(closure, dict):
            contradictions.append("tombstone closure block missing")
        else:
            legacy_actionable = closure.get("actionable_clauses")
            legacy_terminal = closure.get("terminal_clauses")
            run = closure.get("run")
            legacy_closure_event = run if isinstance(run, str) and run.strip() else None
            if not isinstance(legacy_actionable, int) or isinstance(legacy_actionable, bool):
                legacy_actionable = None
                contradictions.append("tombstone actionable_clauses missing")
            if not isinstance(legacy_terminal, int) or isinstance(legacy_terminal, bool):
                legacy_terminal = None
                contradictions.append("tombstone terminal_clauses missing")
            if (
                isinstance(legacy_actionable, int)
                and isinstance(legacy_terminal, int)
                and legacy_actionable != legacy_terminal
            ):
                contradictions.append(
                    f"tombstone actionable_clauses {legacy_actionable} != terminal_clauses "
                    f"{legacy_terminal}"
                )
        if not isinstance(consumption, dict) or consumption.get("deleted") is not True:
            contradictions.append("tombstone does not record the source as consumed")
        if tomb.get("schema_version") != SCHEMA_VERSION:
            contradictions.append("tombstone schema_version mismatch")
        if legacy_digest is not None and not re.fullmatch(r"[0-9a-f]{64}", str(legacy_digest)):
            legacy_digest = None
            contradictions.append("tombstone source_sha256 malformed")
        if legacy_closed_at is not None and not isinstance(legacy_closed_at, str):
            contradictions.append("tombstone closed_at malformed")
    findings["tombstone_digest"] = legacy_digest
    findings["tombstone_work"] = legacy_work
    findings["tombstone_closure_event"] = legacy_closure_event

    archive_names = _archive_surface_names(root, receipt_id)
    findings["archive_bundle"] = "absent" if not archive_names else sorted(archive_names)
    if archive_names:
        contradictions.append(
            "archive bundle already holds surfaces for this receipt: "
            + ", ".join(archive_names)
        )

    inbox = _audit_inbox_entry(root, receipt_id)
    findings["audit_inbox"] = (
        {"state": inbox.get("state"), "linked_work": inbox.get("linked_work")}
        if isinstance(inbox, dict)
        else None
    )
    inbox_digest = inbox.get("receipt_sha256") or inbox.get("file_sha256") if isinstance(
        inbox, dict
    ) else None
    if isinstance(inbox, dict):
        if inbox.get("state") == "ACTIVE":
            contradictions.append(
                "audit inbox still claims this receipt as a live ACTIVE layer"
            )
        if (
            isinstance(inbox_digest, str)
            and active_digest is not None
            and inbox_digest != active_digest
        ):
            contradictions.append("audit inbox layer digest disagrees with the active source")

    digests = {
        "index": findings["index_active_digest"],
        "body": active_digest,
        "metadata": meta_digest,
        "tombstone": legacy_digest,
        "audit_inbox": inbox_digest if isinstance(inbox_digest, str) else None,
    }
    present = {name: value for name, value in digests.items() if isinstance(value, str)}
    if len(set(present.values())) > 1:
        contradictions.append(
            "source digest disagreement across surfaces: "
            + ", ".join(f"{name}" for name, value in present.items() if value != active_digest)
        )
    findings["digest_agreement"] = len(set(present.values())) <= 1 and bool(present)

    work_values = {
        value
        for value in (
            meta.get("linked_work") if isinstance(meta, dict) else None,
            legacy_work,
            inbox.get("linked_work") if isinstance(inbox, dict) else None,
        )
        if isinstance(value, str) and value
    }
    if len(work_values) > 1:
        contradictions.append(
            "linked Work disagreement across surfaces: " + ", ".join(sorted(work_values))
        )
    work = next(iter(work_values), None)
    findings["linked_work"] = work
    if work:
        section = _board_work_section(root, work)
        findings["linked_work_section"] = section
        if section is None:
            contradictions.append(f"linked Work {work} missing from BOARD")
        elif section != "## DONE":
            contradictions.append(f"linked Work {work} is {section}, not ## DONE")

    counts = {
        value
        for value in (legacy_actionable, legacy_terminal, total or None)
        if value is not None
    }
    if len(counts) > 1:
        contradictions.append(
            "terminal coverage count disagreement across surfaces: "
            + ", ".join(str(value) for value in sorted(counts))
        )
    elif not counts:
        contradictions.append("no terminal coverage count agreed by any surface")

    duplicate_generation = (
        other
        for other, projection in (index or {}).get("active", {}).items()
        if other != receipt_id
        and isinstance(projection, dict)
        and projection.get("source_sha256")
        and active_digest
        and projection.get("source_sha256") == active_digest
    )
    for other in duplicate_generation:
        contradictions.append(
            f"conflicting later active generation {other} holds the same source digest"
        )

    recoverable = not contradictions and all(
        value is not None
        for value in (
            active_digest,
            meta_digest,
            legacy_digest,
            legacy_closed_at,
        )
    )
    return {
        "ok": True,
        "code": "RECONCILE_REPORT",
        "receipt": receipt_id,
        "terminal": False,
        "recoverable": recoverable,
        "contradictions": contradictions,
        "findings": findings,
    }


def _b64_surface(raw: bytes) -> dict:
    """Preserve one original surface verbatim: base64 bytes + file sha256."""
    return {
        "sha256": hashlib.sha256(raw).hexdigest(),
        "bytes": base64.b64encode(raw).decode("ascii"),
    }


def reconcile_receipt(root: Path | str, receipt_id: str, *, apply: bool = False) -> dict:
    """Survey (and, with ``apply``, heal) one contradictory intake receipt.

    Read-only by default: the survey is the structured contradiction report.
    With ``apply`` the same gates re-run under the writer lock and a single
    journaled convergence transaction moves the receipt to the canonical
    tombstone-authoritative terminal state: the active surfaces are archived
    (body + metadata), the invalid residue is preserved verbatim inside a
    recovery record, the legacy tombstone is preserved verbatim inside the
    same record, the engine tombstone becomes authoritative, and the index
    settles active -> tombstone in one atomic commit. Any gate disagreement
    fails closed with zero writes. Repeating a successful recovery is an
    idempotent no-op.
    """
    root = Path(root)
    if not _valid_receipt_id(receipt_id):
        return _invalid_receipt_id(receipt_id)
    if not apply:
        try:
            return _reconcile_survey(root, receipt_id)
        except (OSError, ValueError) as exc:
            return {"ok": False, "code": "SOURCE_CORRUPTION", "detail": str(exc)}
    try:
        with project_writer_lock(root):
            survey = _reconcile_survey(root, receipt_id)
            if not survey.get("ok"):
                return survey
            if survey.get("terminal"):
                return {
                    "ok": True,
                    "code": "ALREADY_RECONCILED",
                    "receipt": receipt_id,
                    "terminal": True,
                }
            if not survey.get("recoverable"):
                return {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "receipt": receipt_id,
                    "detail": "tombstone-authoritative recovery refused: strong proof "
                    "does not agree",
                    "contradictions": survey.get("contradictions", []),
                    "findings": survey.get("findings", {}),
                }
            findings = survey["findings"]
            index = _read_index(root)
            meta_raw = _read_owned_file(
                root,
                f".saipen/intake/active/{receipt_id}.meta.json",
                kind="source metadata",
                max_bytes=_META_MAX,
            )
            meta = json.loads(meta_raw.decode("utf-8-sig"))
            body_raw = _read_owned_file(
                root,
                f".saipen/intake/active/{receipt_id}.md",
                kind="source body",
                max_bytes=_BODY_MAX,
            )
            contract_rel = f".saipen/intake/contracts/{receipt_id}.json"
            contract_raw = None
            try:
                contract_raw = _read_owned_file(
                    root, contract_rel, kind="source Contract", max_bytes=_LEDGER_MAX
                )
            except FileNotFoundError:
                contract_raw = None
            coverage_rel = f".saipen/intake/coverage/{receipt_id}.json"
            coverage_raw = _read_owned_file(
                root, coverage_rel, kind="source coverage", max_bytes=_LEDGER_MAX
            )
            tomb_raw = _read_owned_file(
                root,
                f".saipen/intake/tombstones/{receipt_id}.json",
                kind="source tombstone",
                max_bytes=_META_MAX,
            )
            legacy_tomb = json.loads(tomb_raw.decode("utf-8-sig"))

            archive_ref = f".saipen/archive/source/{receipt_id}.md"
            record_rel = f".saipen/archive/source/{receipt_id}.recovery.json"
            now = _utc()
            archived_meta = dict(meta)
            archived_meta["status"] = CLOSED_STATUS
            archived_meta["storage_status"] = ARCHIVED_STATUS
            archived_meta["archive_ref"] = archive_ref
            # The archive bundle check requires the closed-archive timestamps;
            # the closure instant is the legacy tombstone's, the re-read is now.
            archived_meta["closed_at"] = legacy_tomb.get("closed_at")
            archived_meta.setdefault("reread_at", now)
            archived_meta["linked_work"] = findings["linked_work"]
            archived_meta["recovery"] = {
                "method": RECOVERY_METHOD,
                "record": record_rel,
            }
            recovery_record = {
                "schema_version": RECOVERY_SCHEMA_VERSION,
                "receipt_id": receipt_id,
                "method": RECOVERY_METHOD,
                "recovered_at": now,
                "source_sha256": findings["active_metadata_digest"],
                "terminal_requirements": findings["coverage_requirements"],
                "closure_proof": (
                    "existing terminal tombstone + terminal coverage; the stale "
                    "active Contract was never-developed invalid residue and is "
                    "preserved verbatim below -- no clause text was fabricated"
                ),
                "active_contract_state": findings["active_contract"],
                "original_tombstone": _b64_surface(tomb_raw),
                "original_contract": _b64_surface(contract_raw) if contract_raw else None,
                "original_coverage": _b64_surface(coverage_raw),
            }
            tombstone = {
                "schema_version": SCHEMA_VERSION,
                "receipt_id": receipt_id,
                "source_sha256": findings["active_metadata_digest"],
                "linked_work": findings["linked_work"],
                "status": CLOSED_STATUS,
                "closed_at": legacy_tomb.get("closed_at"),
                "closure_event": findings.get("tombstone_closure_event"),
                "archive_ref": archive_ref,
                "requirements": findings["coverage_requirements"],
                "actionable": findings["coverage_terminal"],
                "unresolved": 0,
                "recovery": {
                    "method": RECOVERY_METHOD,
                    "recovered_at": now,
                    "record": record_rel,
                },
            }
            index_out = dict(index)
            index_out["active"] = {
                key: value for key, value in index["active"].items() if key != receipt_id
            }
            index_out["tombstones"] = dict(index["tombstones"])
            index_out["tombstones"][receipt_id] = tombstone

            from .journal import hash_bytes, run_mutation
            from .paths import project_identity as _project_identity
            from .plan import semantic_payload_hash

            def _target(path: Path, action: str, content: bytes | None) -> dict:
                before = hash_bytes(path.read_bytes()) if path.is_file() else ""
                return {
                    "path": path.relative_to(root).as_posix(),
                    "role": "generic",
                    "action": action,
                    "content": b"" if content is None else content,
                    "before_hash": before,
                    "after_hash": "" if content is None else hash_bytes(content),
                }

            archive_dir = _archive_dir(root)
            targets = [
                _target(archive_dir / f"{receipt_id}.md", "write", body_raw),
                _target(
                    archive_dir / f"{receipt_id}.meta.json",
                    "write",
                    _json_bytes(archived_meta),
                ),
                _target(
                    archive_dir / f"{receipt_id}.recovery.json",
                    "write",
                    _json_bytes(recovery_record),
                ),
                _target(
                    _tombstone_dir(root) / f"{receipt_id}.json",
                    "write",
                    _json_bytes(tombstone),
                ),
                _target(_index_path(root), "write", _json_bytes(index_out)),
            ]
            # The archived Contract/coverage ARE the preserved originals, byte
            # for byte: the attribution proof (T-1315) and the archive-bundle
            # check both read them, and nothing may be re-derived or fabricated.
            if contract_raw:
                targets.append(
                    _target(archive_dir / f"{receipt_id}.contract.json", "write", contract_raw)
                )
            targets.append(
                _target(archive_dir / f"{receipt_id}.coverage.json", "write", coverage_raw)
            )
            for rel in (
                f".saipen/intake/active/{receipt_id}.md",
                f".saipen/intake/active/{receipt_id}.meta.json",
                contract_rel,
                coverage_rel,
            ):
                path = root / rel
                if path.is_file():
                    targets.append(_target(path, "delete_file", None))
            committed = run_mutation(
                root,
                op_id=f"source.reconcile-{hash_bytes(receipt_id.encode('utf-8'))[:12]}",
                operation="source.reconcile",
                agent=_agent_for_intake(root),
                project_identity=_project_identity(root),
                semantic_payload_hash=semantic_payload_hash(
                    {
                        "receipt": receipt_id,
                        "method": RECOVERY_METHOD,
                        "requirements": findings["coverage_requirements"],
                    }
                ),
                targets=targets,
                preconditions={t["path"]: t["before_hash"] for t in targets},
                verification_policy="none",
            )
            if not committed.get("ok"):
                return {
                    "ok": False,
                    "code": committed.get("code", "VALIDATION_FAILED"),
                    "receipt": receipt_id,
                    "detail": committed.get("detail", "plan apply failed"),
                }
            return {
                "ok": True,
                "code": "RECONCILED",
                "receipt": receipt_id,
                "status": CLOSED_STATUS,
                "method": RECOVERY_METHOD,
                "archive_ref": archive_ref,
                "recovery_record": record_rel,
                "terminal_requirements": findings["coverage_requirements"],
            }
    except (OSError, PermissionError, ValueError) as exc:
        return _write_refusal(exc)


_RANGE_RE = re.compile(r"\A(SRC-[0-9]+)\.\.(SRC-[0-9]+)\Z")
MAX_RECEIPT_RANGE_EXPANSION = 512


def _expand_receipt_range(token: str) -> list[str] | None:
    """Expand one bounded range with matching endpoint padding, or refuse it."""
    match = _RANGE_RE.fullmatch(token)
    if not match:
        return None
    first, last = (value[4:] for value in match.groups())
    if len(first) != len(last):
        return None
    try:
        start, end = int(first), int(last)
    except ValueError:
        return None
    if start > end or end - start + 1 > MAX_RECEIPT_RANGE_EXPANSION:
        return None
    return [f"SRC-{number:0{len(first)}d}" for number in range(start, end + 1)]


def _plan_receipt_range_rewrite(
    board_text: str, tickets: dict,
) -> tuple[dict[str, list[str]], list[tuple[str, str]], list[str]]:
    """Plan structured field rewrites; malformed ranges refuse the whole plan."""
    from .board import set_ticket_field

    expansions: dict[str, list[str]] = {}
    rewrites: list[tuple[str, str]] = []
    malformed: list[str] = []
    lines = board_text.splitlines()
    for work, ticket in sorted(tickets.items()):
        field = str(ticket.get("fields", {}).get("source_receipts") or "")
        tokens = [value.strip() for value in field.split(",") if value.strip()]
        if not any(".." in token for token in tokens):
            continue
        explicit: list[str] = []
        expanded_ids: list[str] = []
        invalid = False
        for token in tokens:
            if ".." not in token:
                explicit.append(token)
                continue
            ids = _expand_receipt_range(token)
            if ids is None:
                malformed.append(f"{work}: {token}")
                invalid = True
            else:
                explicit.extend(ids)
                expanded_ids.extend(ids)
        if invalid:
            continue
        line = ticket["raw"]
        index = ticket["line_no"] - 1
        if index < 0 or index >= len(lines) or lines[index] != line:
            malformed.append(f"{work}: BOARD record differs from its parsed line")
            continue
        # Reuse the canonical field mutator: identical text in a description
        # is opaque prose, never the location of this migration's write.
        rewrites.append((line, set_ticket_field(line, "source_receipts", ", ".join(explicit))))
        expansions[work] = expanded_ids
    return expansions, rewrites, malformed


def normalize_receipt_ranges(root: Path | str, *, dry_run: bool = False) -> dict:
    """Restore XP-000001's journaled BOARD migration; never rewrite LOG history."""
    root = Path(root)
    try:
        raw = _read_owned_file(
            root, ".saipen/BOARD.md", kind="source BOARD authority", max_bytes=_BOARD_MAX,
        )
        document = codec.read_document(root / ".saipen/BOARD.md", raw=raw)
        from .board import parse_board

        board = parse_board(document.text_norm)
        if board.get("errors"):
            return {"ok": False, "code": "VALIDATION_FAILED",
                    "detail": "BOARD parse error: " + "; ".join(board["errors"][:3])}
        expansions, rewrites, malformed = _plan_receipt_range_rewrite(
            document.text_norm, board.get("tickets", {}),
        )
        if malformed:
            return {"ok": False, "code": "VALIDATION_FAILED",
                    "detail": "malformed receipt range shorthand refuses normalization: "
                    + "; ".join(malformed[:5])}
        if not rewrites:
            return {"ok": True, "code": "ALREADY_NORMALIZED", "expanded": {}, "rewrites": 0}
        if dry_run:
            return {"ok": True, "code": "RECEIPT_RANGE_PLAN", "expanded": expansions,
                    "rewrites": len(rewrites)}
        replacements = dict(rewrites)
        updated = "".join(
            replacements.get(line.rstrip("\n"), line.rstrip("\n"))
            + ("\n" if line.endswith("\n") else "")
            for line in document.text_norm.splitlines(keepends=True)
        )
        new_bytes = document.encode(updated)
        from .journal import hash_bytes, run_mutation
        from .paths import project_identity as _project_identity
        from .plan import semantic_payload_hash

        fingerprint = hash_bytes(raw) + ";" + ";".join(
            f"{work}:{','.join(ids)}" for work, ids in sorted(expansions.items())
        )
        # The byte precondition still refuses a changed BOARD after planning.
        # A separate before-hash in the operation identity avoids borrowing an
        # earlier migration's receipt after a later legitimate BOARD change.
        with project_writer_lock(root):
            committed = run_mutation(
                root,
                op_id="source.receipt-range-" + hash_bytes(fingerprint.encode("utf-8"))[:12],
                operation="source.receipt_range_normalize",
                agent=_agent_for_intake(root),
                project_identity=_project_identity(root),
                semantic_payload_hash=semantic_payload_hash(
                    {"operation": "source.receipt_range_normalize", "tickets": expansions,
                     "before_hash": hash_bytes(raw)},
                ),
                targets=[{"path": ".saipen/BOARD.md", "role": "board", "action": "write",
                          "content": new_bytes, "before_hash": hash_bytes(raw),
                          "after_hash": hash_bytes(new_bytes)}],
                preconditions={".saipen/BOARD.md": hash_bytes(raw)},
                verification_policy="none",
            )
        if not committed.get("ok"):
            return {"ok": False, "code": committed.get("code", "VALIDATION_FAILED"),
                    "detail": committed.get("detail", "plan apply failed")}
        return {"ok": True, "code": "RECEIPT_RANGES_NORMALIZED", "expanded": expansions,
                "rewrites": len(rewrites)}
    except (OSError, PermissionError, ValueError) as exc:
        return _write_refusal(exc)


# ---------------------------------------------------------------------------
# Terminal recovered-source attribution proof (SAIPEN T-1315 / AUDAPACK T-183)
#
# WHY THIS EXISTS: a terminal TOMBSTONE_AUTHORITATIVE recovery can leave an
# INTENTIONALLY PRESERVED INVALID original Contract as durable residue. Strict
# Core correctly reports it forever -- the archive is immutable and no clause
# may be fabricated to make it valid. Work-delta then classifies the finding
# GLOBAL because it cannot prove who owns the residue, which permanently
# blocks unrelated Work whose only sin is living in a project with honest
# historical debt.
#
# The fix is ATTRIBUTION, never a waiver. This helper is READ-ONLY: it never
# mutates the project, never repairs the contract, never suppresses the strict
# finding and never throws for ordinary invalid evidence. It answers exactly
# one question: "can this recovered source's residue be PROVEN to belong to
# that one terminal linked Work?" Anything unproven returns NOT_ATTRIBUTABLE
# with a machine-readable reason, and the caller keeps the finding blocking.
# ---------------------------------------------------------------------------

RECOVERY_SCHEMA_VERSION = 1
_WORK_ID_RE = re.compile(r"\AT-\d+\Z")

# Only recovery methods whose contract is fully understood by this proof are
# accepted. Arbitrary strings are never trusted.
PRESERVING_RECOVERY_METHODS = frozenset({"TOMBSTONE_AUTHORITATIVE"})

# Fields that exist only in the LEGACY rich tombstone shape the recovery verb
# normalized into the canonical compact form. Their disappearance is the
# documented normalization, never a mutation of closure identity; the identity
# itself is compared through `_closure_identity_view`.
RICH_TOMBSTONE_ONLY_FIELDS = frozenset({"closure", "consumption", "kind", "layer", "transport"})

# Fields the recovery method is allowed to ADD to a tombstone file after the
# original tombstone was embedded. They are journaled recovery metadata, not
# closure identity, so their presence is never corruption.
RECOVERY_ADDITIVE_TOMBSTONE_FIELDS = frozenset({"recovery"})

# The canonical compact CLOSED tombstone the close path writes. A recovery
# that normalized a legacy rich tombstone may introduce exactly these keys;
# any other key that appears is undocumented and refused (T-1315).
CLOSED_TOMBSTONE_FIELDS = frozenset(
    {
        "schema_version",
        "receipt_id",
        "source_sha256",
        "linked_work",
        "linked_works",
        "status",
        "closed_at",
        "closure_event",
        "archive_ref",
        "requirements",
        "actionable",
        "unresolved",
    }
)

RECOVERY_INTEGRITY_REQUIRED = (
    "schema_version",
    "receipt_id",
    "source_sha256",
    "method",
    "recovered_at",
)


def _b64_sha256(text: object) -> str | None:
    """Digest of one embedded base64 payload, or None when undecodable."""
    import base64
    import binascii

    if not isinstance(text, str) or not text.strip():
        return None
    try:
        raw = base64.b64decode(text.encode("ascii"), validate=True)
    except (binascii.Error, ValueError):
        return None
    return hashlib.sha256(raw).hexdigest()


def _load_json_artifact(root: Path, rel: str, *, max_bytes: int = _LEDGER_MAX):
    """Read one owned JSON artifact; returns (doc, error_reason)."""
    try:
        raw = _read_owned_file(root, rel, kind="source recovery artifact", max_bytes=max_bytes)
    except FileNotFoundError:
        return None, f"{rel} is missing"
    except (OSError, ValueError) as exc:
        return None, f"{rel} unreadable: {exc}"
    try:
        doc = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as exc:
        return None, f"{rel} is not valid JSON: {exc}"
    if not isinstance(doc, dict):
        return None, f"{rel} root is not an object"
    return doc, None


def _recovered_requirement_truth(receipt_id: str, coverage: dict) -> tuple[dict | None, str]:
    """Tolerant coverage truth for a PRESERVED (possibly legacy-shaped) ledger.

    Strict `_coverage_summary_from_ledger` deliberately refuses coverage whose
    requirement entries lack canonical clause structure -- that refusal is the
    contract residue this proof is about and must stay. Attribution still needs
    the counts, so this reader computes them without raising:
    actionable = every requirement except ones explicitly marked
    ``actionable: false``; terminal = terminal disposition + evidence (+ a
    verification string for IMPLEMENTED/VERIFIED).
    """
    requirements = coverage.get("requirements") if isinstance(coverage, dict) else None
    if not isinstance(requirements, dict):
        return None, "coverage requirements is not an object"
    if not requirements:
        return None, "coverage has no requirements"
    works: set[str] = set()
    actionable = 0
    terminal = 0
    for rid, entry in requirements.items():
        if not isinstance(rid, str) or not re.fullmatch(rf"{re.escape(receipt_id)}:R\d+", rid):
            return None, f"coverage has invalid requirement id {rid!r}"
        if not isinstance(entry, dict):
            return None, f"coverage requirement {rid} is not an object"
        linked = entry.get("linked_work")
        if not isinstance(linked, str) or not _WORK_ID_RE.match(linked):
            return None, f"coverage requirement {rid} has no canonical linked_work"
        works.add(linked)
        if entry.get("actionable", True) is not False:
            actionable += 1
            disp = entry.get("disposition")
            evidence = entry.get("evidence")
            verification = entry.get("verification")
            if disp not in TERMINAL_DISPOSITIONS:
                continue
            if not isinstance(evidence, str) or not evidence.strip():
                continue
            if disp in {"IMPLEMENTED", "VERIFIED"} and (
                not isinstance(verification, str) or not verification.strip()
            ):
                continue
            terminal += 1
    return {
        "requirements": len(requirements),
        "actionable": actionable,
        "terminal": terminal,
        "linked_works": works,
    }, None


def _recovery_record_path(root: Path, receipt_id: str, tombstone: dict) -> str:
    """The journaled recovery record location, from the tombstone when present."""
    recovery = tombstone.get("recovery")
    if isinstance(recovery, dict):
        declared = recovery.get("record")
        if isinstance(declared, str) and declared.strip():
            return declared.strip()
    return f".saipen/archive/source/{receipt_id}.recovery.json"


def _recovery_record_integrity(receipt_id: str, record: dict, tombstone: dict) -> str | None:
    """Canonical schema/integrity check for one recovery record."""
    for field in RECOVERY_INTEGRITY_REQUIRED:
        if field not in record:
            return f"recovery record missing {field}"
    if record.get("schema_version") != RECOVERY_SCHEMA_VERSION:
        return "recovery record has an unsupported schema_version"
    if record.get("receipt_id") != receipt_id:
        return "recovery record receipt_id mismatch"
    if record.get("source_sha256") != tombstone.get("source_sha256"):
        return "recovery record source_sha256 mismatch"
    method = record.get("method")
    if not isinstance(method, str) or method not in PRESERVING_RECOVERY_METHODS:
        return f"recovery method {method!r} is not supported"
    for field in ("original_contract", "original_coverage", "original_tombstone"):
        block = record.get(field)
        if not isinstance(block, dict):
            return f"recovery record missing {field}"
        if not isinstance(block.get("bytes"), str) or not isinstance(block.get("sha256"), str):
            return f"recovery record {field} is malformed"
    declared = tombstone.get("recovery")
    if isinstance(declared, dict) and declared.get("method") != method:
        return "recovery method disagrees with the tombstone declaration"
    return None


def _closure_identity_view(tombstone: dict) -> dict:
    """Canonical IMMUTABLE closure identity of one tombstone.

    The recovery verb normalized the legacy rich tombstone into the compact
    canonical shape, so the two files are NOT field-for-field identical: the
    rich-only carriers (closure/consumption/kind/layer/transport) exist before
    the recovery and not after. What must never change is the closure identity
    they both carry -- receipt id, source digest, linked Work, the closure
    event/run, closed_at, the requirement/actionable counts and the work_done
    identity -- plus, when the legacy block declares it, the consumption file
    identity. Rich-block fields that the current tombstone DOES carry must
    still agree when they are present in both shapes.
    """
    identity: dict[str, object] = {
        "receipt_id": tombstone.get("receipt_id"),
        "source_sha256": tombstone.get("source_sha256"),
        "linked_work": tombstone.get("linked_work"),
        "closed_at": tombstone.get("closed_at"),
        "schema_version": tombstone.get("schema_version"),
        "requirements": tombstone.get("requirements"),
        "actionable": tombstone.get("actionable"),
        "unresolved": tombstone.get("unresolved"),
    }
    closure = tombstone.get("closure")
    if isinstance(closure, dict):
        identity["closure.work_done"] = closure.get("work_done")
        identity["closure.run"] = closure.get("run")
        identity["closure.terminal_clauses"] = closure.get("terminal_clauses")
        identity["closure.actionable_clauses"] = closure.get("actionable_clauses")
    consumption = tombstone.get("consumption")
    if isinstance(consumption, dict):
        # Consumption file identity is immutable when the recovery schema
        # records it: the same file, the same digest, one generation.
        for field in ("file", "file_sha256", "generation"):
            if field in consumption:
                identity[f"consumption.{field}"] = consumption[field]
    return identity


def _closure_identity(original: dict, current: dict) -> str | None:
    """Semantic equality of IMMUTABLE tombstone closure identity.

    The current tombstone may legitimately carry additive journaled recovery
    metadata, and the legacy rich carriers may have been normalized away. Any
    OTHER field appearing out of nowhere, or any change to closure identity,
    is a refusal. Extra unknown fields are never waved through.
    """
    original_is_rich = bool(RICH_TOMBSTONE_ONLY_FIELDS & set(original))
    current_is_compact = not (RICH_TOMBSTONE_ONLY_FIELDS & set(current))
    if original_is_rich and current_is_compact:
        # Documented recovery normalization: the legacy rich tombstone was
        # rewritten into the canonical compact form. Only the closure identity
        # (compared below) and the shared raw fields are authoritative. The
        # compact form may introduce only its own canonical keys.
        extra = (
            set(current)
            - set(original)
            - RECOVERY_ADDITIVE_TOMBSTONE_FIELDS
            - CLOSED_TOMBSTONE_FIELDS
        )
        if extra:
            return f"tombstone gained undocumented fields: {','.join(sorted(extra))}"
        shared = set(original) & set(current) - RECOVERY_ADDITIVE_TOMBSTONE_FIELDS
        for field in sorted(shared):
            if current[field] != original[field]:
                return f"tombstone immutable field {field} changed"
    else:
        extra = set(current) - set(original) - RECOVERY_ADDITIVE_TOMBSTONE_FIELDS
        if extra:
            return f"tombstone gained undocumented fields: {','.join(sorted(extra))}"
        dropped = set(original) - set(current) - RECOVERY_ADDITIVE_TOMBSTONE_FIELDS
        if dropped:
            return f"tombstone lost immutable field(s): {','.join(sorted(dropped))}"
        for field, expected in original.items():
            if field == "recovery":
                continue
            if current.get(field) != expected:
                return f"tombstone immutable field {field} changed"
    before = _closure_identity_view(original)
    after = _closure_identity_view(current)
    for field, expected in before.items():
        if expected is None:
            continue
        actual = after.get(field)
        if actual is None:
            # A legacy carrier that the current compact tombstone no longer
            # repeats is the documented normalization, not a lost identity --
            # but the counts it carried are compared directly below.
            if field in (
                "closure.run",
                "closure.work_done",
                "closure.terminal_clauses",
                "closure.actionable_clauses",
                "consumption.file",
                "consumption.file_sha256",
                "consumption.generation",
                "unresolved",
                "requirements",
                "actionable",
            ):
                continue
            return f"tombstone lost immutable closure identity {field}"
        if actual != expected:
            return f"tombstone immutable closure identity {field} changed"
    # counts declared inside the legacy closure block are immutable truth
    closure = original.get("closure")
    current_closure = current.get("closure")
    if isinstance(closure, dict) and not isinstance(current_closure, dict):
        for field, key in (
            ("actionable_clauses", "actionable"),
            ("terminal_clauses", "actionable"),
        ):
            value = closure.get(field)
            if isinstance(value, int) and current.get(key) != value:
                return f"tombstone closure {field} disagrees with {key}"
        if isinstance(closure.get("terminal_clauses"), int) and (
            current.get("unresolved") != 0
        ):
            return "tombstone unresolved count contradicts terminal closure"
    return None


def evaluate_terminal_recovered_source_attribution(root: Path | str, receipt_id: str) -> dict:
    """Fail-closed proof that a recovered source's residue belongs to one Work.

    Returns ``{"attributable": True, "linked_work": <T-###>, "recovery_class":
    "terminal_recovered_source_residue", ...}`` only when EVERY condition in
    the attribution contract holds, otherwise ``{"attributable": False,
    "reason": <machine-readable code>, "detail": ...}``.

    Never raises for ordinary invalid evidence. Never mutates the project.
    Never repairs, rewrites or fabricates a Contract clause. This is
    PROVENANCE, never correctness: the strict finding stays exactly as it was.
    """
    root = Path(root)
    if not _valid_receipt_id(receipt_id):
        return {"attributable": False, "reason": "INVALID_RECEIPT_ID", "receipt_id": receipt_id}
    try:
        index = _read_index(root)
    except (OSError, ValueError) as exc:
        return {
            "attributable": False,
            "reason": "INDEX_UNREADABLE",
            "receipt_id": receipt_id,
            "detail": str(exc),
        }
    tombstones = index.get("tombstones", {})
    if not isinstance(tombstones, dict) or receipt_id not in tombstones:
        return {"attributable": False, "reason": "NO_TOMBSTONE", "receipt_id": receipt_id}
    # -- 27/28: a recovered terminal source must be OFF the active surface.
    if receipt_id in index.get("active", {}):
        return {"attributable": False, "reason": "SOURCE_ACTIVE", "receipt_id": receipt_id}
    active_dir = _active_dir(root)
    if active_dir.is_dir() and not _is_link_or_reparse(active_dir):
        for pattern in (f"{receipt_id}.*", f"{receipt_id}.md"):
            if any(active_dir.glob(pattern)):
                return {
                    "attributable": False,
                    "reason": "ACTIVE_ARTIFACT_PRESENT",
                    "receipt_id": receipt_id,
                }
    tombstone, reason = _load_json_artifact(
        root, f".saipen/intake/tombstones/{receipt_id}.json", max_bytes=_META_MAX
    )
    if tombstone is None:
        return {
            "attributable": False,
            "reason": "TOMBSTONE_UNREADABLE",
            "receipt_id": receipt_id,
            "detail": reason,
        }
    if tombstone.get("receipt_id") != receipt_id:
        return {
            "attributable": False,
            "reason": "TOMBSTONE_RECEIPT_MISMATCH",
            "receipt_id": receipt_id,
        }
    if tombstone.get("status") != CLOSED_STATUS:
        return {"attributable": False, "reason": "TOMBSTONE_NOT_CLOSED", "receipt_id": receipt_id}
    linked_work = tombstone.get("linked_work")
    if not isinstance(linked_work, str) or not _WORK_ID_RE.match(linked_work):
        return {"attributable": False, "reason": "LINKED_WORK_MISSING", "receipt_id": receipt_id}

    # -- archived metadata must agree with the tombstone on identity.
    meta, meta_reason = _load_json_artifact(
        root, f".saipen/archive/source/{receipt_id}.meta.json", max_bytes=_META_MAX
    )
    if meta is None:
        return {
            "attributable": False,
            "reason": "ARCHIVE_META_UNREADABLE",
            "receipt_id": receipt_id,
            "detail": meta_reason,
        }
    if meta.get("receipt_id") != receipt_id:
        return {
            "attributable": False,
            "reason": "ARCHIVE_RECEIPT_MISMATCH",
            "receipt_id": receipt_id,
        }
    if meta.get("status") != CLOSED_STATUS or meta.get("storage_status") != ARCHIVED_STATUS:
        return {"attributable": False, "reason": "ARCHIVE_NOT_CLOSED", "receipt_id": receipt_id}
    if meta.get("linked_work") != linked_work:
        return {"attributable": False, "reason": "ARCHIVE_WORK_MISMATCH", "receipt_id": receipt_id}
    digest = tombstone.get("source_sha256")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return {"attributable": False, "reason": "SOURCE_SHA_INVALID", "receipt_id": receipt_id}
    if meta.get("source_sha256") != digest:
        return {"attributable": False, "reason": "ARCHIVE_SHA_MISMATCH", "receipt_id": receipt_id}

    # -- archived body digest must agree too (the source is what it claims).
    try:
        body = _read_owned_file(
            root,
            f".saipen/archive/source/{receipt_id}.md",
            kind="source archive body",
            max_bytes=_BODY_MAX,
        )
    except FileNotFoundError:
        return {"attributable": False, "reason": "ARCHIVE_BODY_MISSING", "receipt_id": receipt_id}
    except (OSError, ValueError) as exc:
        return {
            "attributable": False,
            "reason": "ARCHIVE_BODY_UNREADABLE",
            "receipt_id": receipt_id,
            "detail": str(exc),
        }
    if hashlib.sha256(body).hexdigest() != digest:
        if line_ending_drift(body, digest):
            return {
                "attributable": False,
                "reason": "ARCHIVE_BODY_LINE_ENDING_DRIFT",
                "receipt_id": receipt_id,
                "detail": line_ending_drift_detail(
                    f".saipen/archive/source/{receipt_id}.md"
                ),
            }
        return {
            "attributable": False,
            "reason": "ARCHIVE_BODY_SHA_MISMATCH",
            "receipt_id": receipt_id,
        }

    # -- 29: no newer generation may amend this receipt.
    for other_id in sorted(set(index.get("active", {})) | set(tombstones)):
        if other_id == receipt_id:
            continue
        other_meta = _read_meta(root, other_id)
        if other_meta and other_meta.get("amends") == receipt_id:
            return {
                "attributable": False,
                "reason": "NEWER_GENERATION_EXISTS",
                "receipt_id": receipt_id,
                "detail": other_id,
            }
        other_tomb = tombstones.get(other_id) if isinstance(other_id, str) else None
        if isinstance(other_tomb, dict) and other_tomb.get("amends") == receipt_id:
            return {
                "attributable": False,
                "reason": "NEWER_GENERATION_EXISTS",
                "receipt_id": receipt_id,
                "detail": other_id,
            }

    # -- recovery record: existence, schema, integrity, provenance.
    rel = _recovery_record_path(root, receipt_id, tombstone)
    record, record_reason = _load_json_artifact(root, rel)
    if record is None:
        return {
            "attributable": False,
            "reason": "RECOVERY_RECORD_MISSING",
            "receipt_id": receipt_id,
            "detail": record_reason,
        }
    integrity_reason = _recovery_record_integrity(receipt_id, record, tombstone)
    if integrity_reason:
        return {
            "attributable": False,
            "reason": "RECOVERY_INTEGRITY_INVALID",
            "receipt_id": receipt_id,
            "detail": integrity_reason,
        }

    # -- C1/C2/C3: every embedded original must match its recorded digest.
    decoded: dict[str, object] = {}
    for field in ("original_contract", "original_coverage", "original_tombstone"):
        block = record.get(field)
        declared = block.get("sha256")
        if not isinstance(declared, str) or not re.fullmatch(r"[0-9a-f]{64}", declared or ""):
            return {
                "attributable": False,
                "reason": "RECOVERY_EMBEDDED_DIGEST_INVALID",
                "receipt_id": receipt_id,
                "detail": field,
            }
        actual = _b64_sha256(block.get("bytes"))
        if actual is None:
            return {
                "attributable": False,
                "reason": "RECOVERY_EMBEDDED_BYTES_INVALID",
                "receipt_id": receipt_id,
                "detail": field,
            }
        if actual != declared:
            return {
                "attributable": False,
                "reason": "RECOVERY_EMBEDDED_DIGEST_MISMATCH",
                "receipt_id": receipt_id,
                "detail": field,
            }
        import base64

        decoded[field] = json.loads(base64.b64decode(block["bytes"].encode("ascii")))

    original_tombstone = decoded["original_tombstone"]
    if not isinstance(original_tombstone, dict):
        return {
            "attributable": False,
            "reason": "ORIGINAL_TOMBSTONE_MALFORMED",
            "receipt_id": receipt_id,
        }
    identity_reason = _closure_identity(original_tombstone, tombstone)
    if identity_reason:
        return {
            "attributable": False,
            "reason": "TOMBSTONE_CLOSURE_IDENTITY_CHANGED",
            "receipt_id": receipt_id,
            "detail": identity_reason,
        }

    # -- 18/19: current archived Contract/coverage must still be the preserved
    # originals. Byte-identical is the only thing that proves no fabrication.
    for field, suffix in (("original_contract", "contract"), ("original_coverage", "coverage")):
        try:
            current_raw = _read_owned_file(
                root,
                f".saipen/archive/source/{receipt_id}.{suffix}.json",
                kind="source archive artifact",
                max_bytes=_LEDGER_MAX,
            )
        except FileNotFoundError:
            return {
                "attributable": False,
                "reason": "ARCHIVE_ARTIFACT_MISSING",
                "receipt_id": receipt_id,
                "detail": suffix,
            }
        except (OSError, ValueError) as exc:
            return {
                "attributable": False,
                "reason": "ARCHIVE_ARTIFACT_UNREADABLE",
                "receipt_id": receipt_id,
                "detail": f"{suffix}: {exc}",
            }
        import base64

        if current_raw != base64.b64decode(record[field]["bytes"].encode("ascii")):
            rel = f".saipen/archive/source/{receipt_id}.{suffix}.json"
            if line_ending_drift(current_raw, record[field]["sha256"]):
                return {
                    "attributable": False,
                    "reason": "ARCHIVE_ARTIFACT_LINE_ENDING_DRIFT",
                    "receipt_id": receipt_id,
                    "detail": line_ending_drift_detail(rel),
                }
            return {
                "attributable": False,
                "reason": "PRESERVED_ORIGINAL_REPLACED",
                "receipt_id": receipt_id,
                "detail": suffix,
            }

    coverage = decoded["original_coverage"]
    truth, truth_reason = _recovered_requirement_truth(receipt_id, coverage)
    if truth is None:
        return {
            "attributable": False,
            "reason": "COVERAGE_UNINTERPRETABLE",
            "receipt_id": receipt_id,
            "detail": truth_reason,
        }
    if truth["requirements"] != tombstone.get("requirements"):
        return {
            "attributable": False,
            "reason": "COVERAGE_COUNT_MISMATCH",
            "receipt_id": receipt_id,
        }
    if truth["terminal"] != tombstone.get("actionable"):
        return {
            "attributable": False,
            "reason": "COVERAGE_TERMINAL_MISMATCH",
            "receipt_id": receipt_id,
        }
    if truth["terminal"] != truth["actionable"]:
        return {"attributable": False, "reason": "COVERAGE_NOT_TERMINAL", "receipt_id": receipt_id}
    if len(truth["linked_works"]) != 1 or linked_work not in truth["linked_works"]:
        return {"attributable": False, "reason": "COVERAGE_SPLIT_WORK", "receipt_id": receipt_id}
    if not _work_is_done(root, linked_work):
        return {"attributable": False, "reason": "LINKED_WORK_NOT_DONE", "receipt_id": receipt_id}
    return {
        "attributable": True,
        "reason": None,
        "receipt_id": receipt_id,
        "linked_work": linked_work,
        "recovery_class": "terminal_recovered_source_residue",
        "recovery_method": record.get("method"),
        "recovery_record": rel,
        "source_sha256": digest,
        "requirements": truth["requirements"],
        "terminal": truth["terminal"],
    }
