"""Re-derive intake-index authority from carriers that are still on disk (T-2051).

The index lost the entries for receipts whose complete bundles still sit in
`.saipen/archive/source/`, so BOARD rows kept naming identities the index could
not resolve: `BOARD Work T-x references missing source receipt SRC-y`, a FAIL
with no verb behind it. Nothing had to be invented or purged -- the carriers
were never gone, only the index did not admit them.

This module classifies every unresolved reference against the carriers that
actually exist and derives a tombstone ONLY from a bundle the canonical reader
(`intake._closed_archive_bundle`) can prove end to end: identity, digests,
archive reference, contract/coverage agreement, revision chain, terminal
coverage. Anything it cannot prove is reported as `NO_EVIDENCE` with the exact
missing carrier, which is a terminal blocker rather than a guess.

Read-only. `operations.reconcile_source_index` is the journaled writer.
"""

from __future__ import annotations

import json
from pathlib import Path

ARCHIVE_REL = ".saipen/archive/source"
CARRIERS = ("meta.json", "contract.json", "coverage.json", "md")
RECOVERABLE = "RECOVERABLE"
RESUME_CARRIER = "RESUME_CARRIER"
REPAIR_DRIFT = "REPAIR_DRIFT"
NO_EVIDENCE = "NO_EVIDENCE"
#: States the journaled writer may act on. `RESUME_CARRIER` is the idempotent
#: half-state a crash between the projection write and the carrier write leaves
#: behind: the index already names a record whose carrier file is absent.
RECOVERABLE_STATES = (RECOVERABLE, RESUME_CARRIER, REPAIR_DRIFT)

# T-1610: the same half-state, one generation wider. The FastPrompter index
# regressed to `next_id=93` while receipts up to SRC-247 sat proven on disk:
# 143 closed bundles, 8 receipt-only retirements and 6 receipts retired in
# E-4685..E-4690 (still indexed ACTIVE) carried no index projection at all,
# and `_decode_index` then refused every read, including this planner's.
# The planner therefore reads the index RAW when (and only when) the
# canonical decoder refuses solely on allocator ordering, censuses every
# receipt id present on disk -- not only BOARD-referenced ones -- and proves
# retired bundles through the retirement module's own predicates. An id that
# carries TWO terminal authorities (SRC-090: a closed archive bundle AND a
# receipt-only retirement) is reported, never silently registered.
RETIRED_RECOVERABLE = "RETIRED_RECOVERABLE"
ACTIVE_RETIRED = "ACTIVE_RETIRED"
RETIRED_CONSUMES_ACTIVE = "RETIRED_CONSUMES_ACTIVE"
SEED_HEAD_ARCHIVED = "SEED_HEAD_ARCHIVED"
DUAL_AUTHORITY = "DUAL_AUTHORITY"
ALLOCATOR_REPAIR_STATES = (RETIRED_RECOVERABLE, ACTIVE_RETIRED)

#: Directories whose SRC-* files make a receipt id "present on disk" for the
#: census. The intake contract/coverage ledgers alone never prove a bundle;
#: they only admit the id into the census so it is reported NO_EVIDENCE.
_CENSUS_DIRS = (
    ".saipen/intake/active",
    ".saipen/intake/contracts",
    ".saipen/intake/coverage",
    ".saipen/intake/tombstones",
    ".saipen/archive/source",
    ".saipen/archive/retired",
)


def _carrier_rel(receipt_id: str) -> str:
    return f".saipen/intake/tombstones/{receipt_id}.json"


def _is_other_authority(projection: object) -> bool:
    """Retired and purged records are not closed-archive projections."""
    if not isinstance(projection, dict):
        return True
    if projection.get("purged"):
        return True
    from .retirement import is_retired_tombstone

    try:
        return bool(is_retired_tombstone(projection))
    except (OSError, ValueError):
        return True


def _pair_is_consistent(root: Path | str, receipt_id: str, projection: object) -> bool:
    """Is the index projection and its tombstone carrier the same record?

    Only a consistent pair is out of scope. A missing carrier or a carrier that
    disagrees is exactly the half-state this command exists to settle.
    """
    path = Path(root) / _carrier_rel(receipt_id)
    if not path.is_file():
        return False
    try:
        return json.loads(path.read_text(encoding="utf-8-sig")) == projection
    except (OSError, ValueError):
        return False


def carrier_state(root: Path | str, receipt_id: str) -> dict[str, bool]:
    base = Path(root) / ARCHIVE_REL
    return {name: (base / f"{receipt_id}.{name}").exists() for name in CARRIERS}


def _index_path(root: Path) -> Path:
    return root / ".saipen/intake/index.json"


def read_index_raw(root: Path) -> tuple[dict | None, str | None]:
    """The persisted index without the canonical allocator gate (T-1610).

    Returns ``(doc, None)`` only when the document is structurally an index
    (object root, object `active`/`tombstones`, positive int `next_id`) whose
    sole canonical refusal is ordering: ``next_id`` at or below the highest
    registered id. Every other malformation returns ``(None, detail)`` so the
    planner refuses instead of inventing authority -- a damaged index is
    never silently emptied, exactly as `_decode_index` itself insists.
    """
    path = _index_path(root)
    try:
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {"active": {}, "tombstones": {}, "next_id": 1, "schema_version": 1}, None
    except (OSError, ValueError) as exc:
        return None, f"source intake index unreadable: {exc}"
    if not isinstance(doc, dict):
        return None, "source intake index corrupt: root is not an object"
    if not isinstance(doc.get("active"), dict) or not isinstance(doc.get("tombstones"), dict):
        return None, "source intake index corrupt: active/tombstones is not an object"
    next_id = doc.get("next_id")
    if not isinstance(next_id, int) or isinstance(next_id, bool) or next_id < 1:
        return None, "source intake index corrupt: next_id must be a positive integer"
    from . import intake

    try:
        intake._decode_index(doc)
    except ValueError as exc:
        if "does not follow receipt ids" not in str(exc):
            return None, str(exc)
    return doc, None


def allocator_lag(index: dict) -> dict:
    """How far `next_id` lags the ids the index itself registers (T-1610)."""
    highest = 0
    for group in (index.get("active") or {}, index.get("tombstones") or {}):
        for receipt_id in group:
            if isinstance(receipt_id, str) and receipt_id.startswith("SRC-"):
                try:
                    highest = max(highest, int(receipt_id.split("-", 1)[1]))
                except ValueError:
                    continue
    next_id = index.get("next_id")
    lagging = not (isinstance(next_id, int) and next_id > highest)
    return {
        "next_id": next_id,
        "highest_registered": highest,
        "lagging": lagging,
        "repaired_next_id": highest + 1 if lagging else next_id,
    }


def census_receipt_ids(root: Path) -> list[str]:
    """Every receipt id present on disk under the intake/archive surfaces."""
    import re

    found: set[str] = set()
    for rel in _CENSUS_DIRS:
        directory = root / rel
        if not directory.is_dir():
            continue
        for path in directory.glob("SRC-*.*"):
            match = re.match(r"(SRC-\d+)", path.name)
            if match:
                found.add(match.group(1))
    return sorted(found)


def _read_carrier(root: Path, receipt_id: str) -> tuple[dict | None, str]:
    path = root / _carrier_rel(receipt_id)
    if not path.is_file():
        return None, "absent"
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        return None, f"unreadable: {exc}"
    if not isinstance(value, dict):
        return None, "not an object"
    return value, "ok"


def retired_proof(root: Path, receipt_id: str) -> tuple[dict | None, str | None]:
    """Prove a receipt-only retirement from its own carriers (T-1610).

    The tombstone is returned VERBATIM from its carrier file, and only after
    the retirement module's own predicates accept it end to end: tombstone
    shape, archived body digest, archived metadata. Nothing is derived,
    defaulted or copied from a neighbour -- the same rule the closed path
    follows for its carrier.
    """
    from . import retirement

    tomb, state = _read_carrier(root, receipt_id)
    if tomb is None:
        return None, f"retired tombstone carrier {state}"
    if not retirement.is_retired_tombstone(tomb):
        return None, "tombstone carrier is not a retired (INVALID) record"
    errors = retirement.retirement_tombstone_errors(receipt_id, tomb)
    errors += retirement.retired_archive_errors(root, receipt_id, tomb)
    if errors:
        return None, "; ".join(errors[:3])
    return tomb, None


def _carrier_claims_terminal(root: Path, receipt_id: str) -> bool:
    """True when a terminal carrier elsewhere claims this ACTIVE id.

    A healthy ACTIVE receipt has no tombstone file and no archive bundle;
    one that does is either an interrupted close (CLOSED carrier, seed
    residue), a completed retirement whose index projection never settled
    (INVALID carrier), or a closed bundle whose head regressed (seed
    residue in intake, terminal bundle in the archive). All three are
    candidates; a live receipt with no terminal carrier is not.
    """
    if (root / _carrier_rel(receipt_id)).is_file():
        return True
    if (root / f".saipen/archive/retired/{receipt_id}.md").is_file():
        return True
    return any(carrier_state(root, receipt_id).values())


def _is_seed_head(root: Path, receipt_id: str) -> bool:
    """True when the ACTIVE contract is the never-developed seed residue."""
    from . import intake

    path = root / f".saipen/intake/contracts/{receipt_id}.json"
    if not path.is_file():
        return False
    try:
        contract = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return False
    return (
        isinstance(contract, dict)
        and intake._active_contract_state(contract) == intake._RECOVERED_CONTRACT_RESIDUE
    )


def derived_tombstone(root: Path | str, receipt_id: str) -> dict:
    """Derive a closed-archive tombstone from the bytes already on disk.

    Raises `ValueError` carrying the precise reason the bundle cannot be
    proven. No field is defaulted, inferred from the BOARD, or copied from a
    neighbouring receipt: every value comes out of the canonical reader.
    """
    from . import intake

    meta_path = Path(root) / ARCHIVE_REL / f"{receipt_id}.meta.json"
    try:
        raw = meta_path.read_text(encoding="utf-8-sig")
    except FileNotFoundError as exc:
        raise ValueError(
            f"no archived bundle carrier: {ARCHIVE_REL}/{receipt_id}.meta.json"
        ) from exc
    except OSError as exc:
        raise ValueError(f"archived bundle unreadable: {exc}") from exc
    try:
        meta = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"archived metadata is not valid JSON: {exc}") from exc
    if not isinstance(meta, dict):
        raise ValueError("archived metadata is not an object")
    projection = {
        "source_sha256": meta.get("source_sha256"),
        "linked_work": meta.get("linked_work"),
    }
    verified, contract, _coverage, summary = intake._closed_archive_bundle(
        root, receipt_id, projection
    )
    clauses = contract.get("clauses")
    if not isinstance(clauses, dict):
        raise ValueError(f"archived Contract {receipt_id} carries no clause map")
    tombstone = {
        "actionable": summary["actionable"],
        "archive_ref": verified.get("archive_ref"),
        "closed_at": verified.get("closed_at"),
        "closure_event": verified.get("closure_event"),
        "linked_work": verified.get("linked_work"),
        "receipt_id": receipt_id,
        "requirements": summary["requirements"],
        "schema_version": 1,
        "source_sha256": verified.get("source_sha256"),
        "status": "CLOSED",
        "unresolved": 0,
    }
    if len(clauses) != tombstone["requirements"]:
        raise ValueError(
            f"archived Contract {receipt_id} clause count disagrees with its coverage ledger"
        )
    # Close-time wrote the record twice: the tombstone carrier and its index
    # projection. Where the carrier survived and the projection did not, the
    # carrier is the older artifact and the one to restore -- but only after
    # every field this derivation actually proved agrees with it. Its extra
    # fields are close-time facts this reader does not rederive, so they are
    # carried, never invented.
    carrier_path = Path(root) / _carrier_rel(receipt_id)
    if carrier_path.is_file():
        try:
            carrier = json.loads(carrier_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"tombstone carrier unreadable: {exc}") from exc
        if not isinstance(carrier, dict):
            raise ValueError("tombstone carrier is not an object")
        mismatch = sorted(
            field
            for field, value in tombstone.items()
            if carrier.get(field) != value
        )
        if mismatch:
            raise ValueError(
                "tombstone carrier disagrees with its archived bundle on "
                + ", ".join(mismatch)
            )
        return carrier
    return tombstone


def _classify(root: Path, receipt_id: str, *, in_active: bool, tombstones: dict,
              referenced_by: list[str]) -> dict:
    """Classify one candidate id against every authority that claims it."""
    carriers = carrier_state(root, receipt_id)
    entry = {
        "receipt_id": receipt_id,
        "referenced_by": sorted(referenced_by),
        "carriers": carriers,
        "present_carriers": sorted(name for name, ok in carriers.items() if ok),
        "carrier_present": (root / _carrier_rel(receipt_id)).exists(),
        "in_active": in_active,
        "in_tombstones": receipt_id in tombstones,
    }
    closed_tomb: dict | None = None
    closed_error: str | None = None
    if any(carriers.values()) or referenced_by:
        try:
            closed_tomb = derived_tombstone(root, receipt_id)
        except (OSError, ValueError) as exc:
            closed_error = str(exc)
            # derived_tombstone insists the on-disk carrier agree with the
            # bundle -- correct for registration, but it hides the dual case:
            # a RETIRED carrier sitting over a proven CLOSED bundle. Prove the
            # bundle directly so the conflict is reported, not masked.
            if "tombstone carrier disagrees" in closed_error:
                from . import intake as _intake

                meta_path = root / ARCHIVE_REL / f"{receipt_id}.meta.json"
                try:
                    archived_meta = json.loads(meta_path.read_text(encoding="utf-8-sig"))
                    _m, _c, _cov, summary = _intake._closed_archive_bundle(
                        root,
                        receipt_id,
                        {
                            "source_sha256": archived_meta.get("source_sha256"),
                            "linked_work": archived_meta.get("linked_work"),
                        },
                    )
                    closed_tomb = {
                        "actionable": summary["actionable"],
                        "archive_ref": archived_meta.get("archive_ref"),
                        "closed_at": archived_meta.get("closed_at"),
                        "closure_event": archived_meta.get("closure_event"),
                        "linked_work": archived_meta.get("linked_work"),
                        "receipt_id": receipt_id,
                        "requirements": summary["requirements"],
                        "schema_version": 1,
                        "source_sha256": archived_meta.get("source_sha256"),
                        "status": "CLOSED",
                        "unresolved": 0,
                    }
                    closed_error = None
                except (OSError, ValueError, KeyError) as exc2:
                    closed_error = f"{closed_error}; bundle re-proof: {exc2}"
    retired_tomb, retired_error = retired_proof(root, receipt_id)
    # A receipt carrying BOTH terminal authorities is a real conflict: the
    # writer must never silently pick one (SRC-090). Report and stop.
    if closed_tomb is not None and retired_tomb is not None:
        entry.update(
            state=DUAL_AUTHORITY,
            tombstone=None,
            closed_tombstone=closed_tomb,
            retired_tombstone=retired_tomb,
            missing_proof=(
                "receipt carries both a proven CLOSED archive bundle and a proven "
                "receipt-only retirement; no verb may silently register one over "
                "the other -- an owner decision names the surviving authority"
            ),
        )
        return entry
    if retired_tomb is not None:
        entry["tombstone"] = retired_tomb
        entry["retired_tombstone"] = retired_tomb
        entry["missing_proof"] = None
        if in_active:
            entry["state"] = ACTIVE_RETIRED
        elif receipt_id in tombstones and tombstones[receipt_id] == retired_tomb:
            entry["state"] = RESUME_CARRIER
        else:
            entry["state"] = RETIRED_RECOVERABLE
        return entry
    if closed_tomb is not None:
        entry["tombstone"] = closed_tomb
        entry["closed_tombstone"] = closed_tomb
        if not in_active and receipt_id not in tombstones:
            entry["state"] = RECOVERABLE
            entry["missing_proof"] = None
        elif in_active and receipt_id not in tombstones:
            if _is_seed_head(root, receipt_id):
                entry["state"] = SEED_HEAD_ARCHIVED
                entry["missing_proof"] = (
                    "ACTIVE receipt whose contract head regressed to the seed residue "
                    "while a proven terminal bundle sits in the archive; registering "
                    "the closed tombstone consumes the active projection and the "
                    "ordinary close-settle owns the residue move"
                )
            else:
                entry["state"] = NO_EVIDENCE
                entry["missing_proof"] = (
                    "receipt is ACTIVE with a developed contract and also carries a "
                    "proven closed archive bundle; one of the two is stale and this "
                    "planner will not guess which"
                )
        elif tombstones.get(receipt_id) == closed_tomb:
            entry["state"] = RESUME_CARRIER
            entry["missing_proof"] = None
        elif entry["carrier_present"]:
            entry["state"] = REPAIR_DRIFT
            entry["missing_proof"] = (
                "the index projection disagrees with the tombstone carrier that close-time "
                "wrote beside it; the carrier is restored"
            )
        else:
            entry["state"] = NO_EVIDENCE
            entry["missing_proof"] = (
                "the index already records this receipt differently from its archived "
                "bundle, so one of the two carries a real conflict"
            )
        return entry
    entry["state"] = NO_EVIDENCE
    entry["tombstone"] = None
    # Prefer the closed-bundle proof gap: it names the exact missing carrier
    # (.meta.json/.contract.json/...), which is the actionable fact. The
    # retired gap ("carrier absent") is the absence of the other authority.
    entry["missing_proof"] = closed_error or retired_error or "no proven bundle on disk"
    return entry


def plan(root: Path | str) -> dict:
    """Read-only: classify every unresolved BOARD -> receipt reference."""
    from . import intake

    root = Path(root)
    try:
        links = intake._board_source_links(root)
    except (OSError, ValueError) as exc:
        return {
            "ok": False,
            "code": "VALIDATION_FAILED",
            "detail": f"BOARD source projection unreadable: {exc}",
            "entries": [],
            "counts": {},
            "allocator": {},
        }
    index, index_error = read_index_raw(root)
    if index is None:
        return {
            "ok": False,
            "code": "VALIDATION_FAILED",
            "detail": index_error or "source intake index unreadable",
            "entries": [],
            "counts": {},
            "allocator": {},
        }
    active = set(index.get("active") or {})
    tombstones = index.get("tombstones") or {}
    references: dict[str, list[str]] = {}
    for work, receipts in links.items():
        for receipt_id in sorted(receipts):
            if receipt_id in active:
                continue
            if receipt_id in tombstones:
                # A retired or purged record already registered in the index
                # is a different authority entirely: it was never a
                # closed-archive bundle, so this reader has nothing to say
                # about it and must not re-derive one.
                if _is_other_authority(tombstones[receipt_id]):
                    continue
                if _pair_is_consistent(root, receipt_id, tombstones[receipt_id]):
                    continue
            references.setdefault(receipt_id, []).append(work)
    # T-1610: an index that lost its allocator also lost projections nobody
    # on the BOARD names any more. Census the disk so those ids are classified
    # (and reported) instead of silently skipped. The census is keyed on
    # DISK truth, not on allocator lag: raising next_id in an earlier partial
    # run must not switch the retired census off while retired projections
    # are still unregistered.
    allocator = allocator_lag(index)
    lagging = bool(allocator["lagging"])
    known_ids = set(active) | set(tombstones)
    disk_ids = set(census_receipt_ids(root))
    unregistered = disk_ids - known_ids
    claimed_active = {
        receipt_id
        for receipt_id in active
        if receipt_id not in references and _carrier_claims_terminal(root, receipt_id)
    }
    candidates = sorted(set(references) | unregistered | claimed_active)
    entries: list[dict] = []
    for receipt_id in candidates:
        if receipt_id in tombstones and _is_other_authority(tombstones[receipt_id]):
            continue
        if (
            receipt_id in tombstones
            and not (receipt_id in active)
            and _pair_is_consistent(root, receipt_id, tombstones[receipt_id])
            and receipt_id not in references
        ):
            continue
        # A healthy ACTIVE receipt (meta present, developed contract) is not
        # a candidate: the census only admits actives that carry terminal
        # proof elsewhere (see _classify). Skipping them here keeps the
        # survey about the damage, not about every live receipt.
        if receipt_id in active and receipt_id not in references:
            from . import intake as _intake

            if _intake._read_meta(root, receipt_id) is not None and not _carrier_claims_terminal(
                root, receipt_id
            ):
                continue
        entries.append(
            _classify(
                root,
                receipt_id,
                in_active=receipt_id in active,
                tombstones=tombstones,
                referenced_by=references.get(receipt_id, []),
            )
        )
    recoverable = [
        entry
        for entry in entries
        if entry["state"] in RECOVERABLE_STATES
        or entry["state"] in ALLOCATOR_REPAIR_STATES
        or entry["state"] == SEED_HEAD_ARCHIVED
    ]
    blocked = [entry for entry in entries if entry["state"] not in (
        RECOVERABLE_STATES + ALLOCATOR_REPAIR_STATES + (SEED_HEAD_ARCHIVED,)
    )]
    counts: dict[str, int] = {"references": len(references), "candidates": len(entries)}
    for entry in entries:
        counts[entry["state"]] = counts.get(entry["state"], 0) + 1
    return {
        "ok": True,
        "code": "SOURCE_INDEX_PLAN" if entries or lagging else "NOTHING_TO_RECONCILE",
        "detail": (
            f"{len(recoverable)} receipt(s) can be re-registered from a proven bundle "
            f"on disk; {len(blocked)} have no proven carrier"
            + (
                f"; allocator lagging (next_id {allocator['next_id']} <= highest "
                f"registered SRC-{allocator['highest_registered']:03d})"
                if lagging
                else ""
            )
        ),
        "entries": entries,
        "recoverable": [entry["receipt_id"] for entry in recoverable],
        "no_evidence": [entry["receipt_id"] for entry in blocked],
        "counts": counts,
        "allocator": allocator,
    }
