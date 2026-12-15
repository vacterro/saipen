"""T-1610: intake index that lost its allocator + retired/closed projections.

Measured on FastPrompter 2026-12-14: index `next_id=93` while receipts up to
SRC-247 sat proven on disk (143 closed bundles, 8 receipt-only retirements,
5 ACTIVE-but-retired, SRC-090 dual authority, SRC-077 seed head). The
canonical decoder refused every index read, so no verb could repair the
index that refused it. `source_reindex.plan` now reads the index raw when
the sole refusal is allocator ordering, censuses the disk, and proves
retired bundles through the retirement predicates; the journaled writer
raises `next_id` in the same transaction that registers the ids.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from saipen_engine import source_reindex


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _json_bytes(value: dict) -> str:
    return json.dumps(value, indent=2, sort_keys=True) + "\n"


def _digest(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _board(root: Path, rows: list[tuple[str, str]]) -> None:
    lines = ["# BOARD", "", "## TODO", ""]
    for ticket, receipts in rows:
        lines.append(f"- [ ] {ticket} [P2] work item | source_receipts: {receipts}")
    for heading in ("## DOING", "## DONE", "## BLOCKED"):
        lines.extend(["", heading, ""])
    _write(root / ".saipen/BOARD.md", "\n".join(lines).rstrip("\n") + "\n")


def _index(root: Path, *, active=None, tombstones=None, next_id: int = 411) -> None:
    _write(
        root / ".saipen/intake/index.json",
        _json_bytes(
            {
                "active": active or {},
                "next_id": next_id,
                "schema_version": 1,
                "tombstones": tombstones or {},
            }
        ),
    )


def _closed_bundle(root: Path, receipt_id: str, *, linked_work: str = "T-0001") -> str:
    """A byte-exact CLOSED bundle under archive/source/ (T-2051 fixture)."""
    body = f"{receipt_id} body\n"
    digest = _digest(body)
    clause = {
        "actionable": True,
        "class": "requirement",
        "text": "clause 1",
    }
    _write(root / ".saipen/archive/source" / f"{receipt_id}.md", body)
    _write(
        root / ".saipen/archive/source" / f"{receipt_id}.contract.json",
        _json_bytes(
            {
                "clauses": {f"{receipt_id}:R001": clause},
                "derived_at": "2026-11-12T10:00:00Z",
                "derived_from": receipt_id,
                "interpretation_revision": 0,
                "schema_version": 1,
                "source_sha256": digest,
            }
        ),
    )
    _write(
        root / ".saipen/archive/source" / f"{receipt_id}.coverage.json",
        _json_bytes(
            {
                "requirements": {
                    f"{receipt_id}:R001": {
                        "actionable": True,
                        "class": "requirement",
                        "disposition": "VERIFIED",
                        "evidence": "T-0001 closed with verification evidence in LOG",
                        "text": "clause 1",
                        "verification": "verify -> PASS [target: T-0001] conf: high",
                        "work": linked_work,
                    }
                },
                "schema_version": 1,
            }
        ),
    )
    _write(
        root / ".saipen/archive/source" / f"{receipt_id}.meta.json",
        _json_bytes(
            {
                "archive_ref": f".saipen/archive/source/{receipt_id}.md",
                "closed_at": "2026-11-12T10:00:00Z",
                "closure_event": "E-00001",
                "linked_work": linked_work,
                "receipt_id": receipt_id,
                "received_at": "2026-11-11T10:00:00Z",
                "reread_at": "2026-11-12T10:00:00Z",
                "schema_version": 1,
                "source_kind": "user_instruction",
                "source_sha256": digest,
                "status": "CLOSED",
                "storage_status": "ARCHIVED",
            }
        ),
    )
    return digest


def _retired_bundle(root: Path, receipt_id: str, *, linked_work: str = "T-0002") -> dict:
    """A byte-exact receipt-only retirement under archive/retired/."""
    body = f"{receipt_id} retired body\n"
    digest = _digest(body)
    stamp = "2026-10-30T18:55:36Z"
    block = {
        "digest_mismatch": False,
        "measured_sha256": digest,
        "note": "",
        "reason": "ORPHANED_RECEIPT",
        "receipt_only": True,
        "recorded_sha256": digest,
        "retired_at": stamp,
        "retired_by": "saipen-cli",
        "retirement_event": "E-04685",
        "schema_version": 2,
        "source_reason": "ORPHANED_RECEIPT",
        "successor": "",
    }
    tomb = {
        "archive_ref": f".saipen/archive/retired/{receipt_id}.md",
        "linked_work": linked_work,
        "measured_sha256": digest,
        "receipt_id": receipt_id,
        "retired_at": stamp,
        "retired_by": "saipen-cli",
        "retirement": block,
        "retirement_event": "E-04685",
        "schema_reason": "ORPHANED_RECEIPT",
        "schema_version": 2,
        "source_reason": "ORPHANED_RECEIPT",
        "source_sha256": digest,
        "status": "INVALID",
    }
    tomb.pop("schema_reason")
    _write(root / ".saipen/archive/retired" / f"{receipt_id}.md", body)
    _write(
        root / ".saipen/archive/retired" / f"{receipt_id}.meta.json",
        _json_bytes(
            {
                "linked_work": linked_work,
                "receipt_id": receipt_id,
                "retirement": block,
                "schema_version": 2,
                "source_sha256": digest,
                "status": "INVALID",
            }
        ),
    )
    _write(
        root / ".saipen/intake/tombstones" / f"{receipt_id}.json",
        _json_bytes(tomb),
    )
    return tomb


def _seed_head_active(root: Path, receipt_id: str, digest: str) -> None:
    """ACTIVE body+meta with the never-developed seed contract/coverage."""
    body = f"{receipt_id} body\n"
    _write(root / ".saipen/intake/active" / f"{receipt_id}.md", body)
    _write(
        root / ".saipen/intake/active" / f"{receipt_id}.meta.json",
        _json_bytes(
            {
                "linked_work": "T-0003",
                "receipt_id": receipt_id,
                "schema_version": 1,
                "source_kind": "user_instruction",
                "source_sha256": digest,
                "status": "ACTIVE",
            }
        ),
    )
    _write(
        root / ".saipen/intake/contracts" / f"{receipt_id}.json",
        _json_bytes(
            {
                "clauses": {},
                "derived_at": None,
                "derived_from": receipt_id,
                "interpretation_revision": 0,
                "schema_version": 1,
                "source_sha256": digest,
            }
        ),
    )
    _write(
        root / ".saipen/intake/coverage" / f"{receipt_id}.json",
        _json_bytes({"requirements": {}, "schema_version": 1}),
    )


class AllocatorLagTests(unittest.TestCase):
    def test_lagging_allocator_is_reported_not_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _closed_bundle(root, "SRC-385")
            _board(root, [])
            _index(root, next_id=2)
            # Register a tombstone past next_id: raw read must tolerate the
            # ordering refusal and report the lag instead of dying.
            _index(
                root,
                tombstones={
                    "SRC-385": {
                        "source_sha256": "0" * 64,
                        "status": "CLOSED",
                    }
                },
                next_id=2,
            )
            report = source_reindex.plan(root)
            self.assertTrue(report["ok"], report.get("detail"))
            self.assertTrue(report["allocator"]["lagging"])
            self.assertEqual(report["allocator"]["repaired_next_id"], 386)

    def test_other_index_corruption_still_refuses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _board(root, [])
            _write(root / ".saipen/intake/index.json", "{nope")
            report = source_reindex.plan(root)
            self.assertFalse(report["ok"])


class RetiredCensusTests(unittest.TestCase):
    def test_retired_unregistered_is_classified_verbatim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tomb = _retired_bundle(root, "SRC-401")
            _board(root, [])
            _index(root, next_id=3)
            # Force the census path: lagging allocator (highest registered 0
            # here, so lag by registering nothing but next_id small is NOT
            # lagging) -> use a registered high id instead.
            _index(
                root,
                tombstones={
                    "SRC-900": {"source_sha256": "1" * 64, "status": "CLOSED"}
                },
                next_id=3,
            )
            report = source_reindex.plan(root)
            self.assertTrue(report["ok"], report.get("detail"))
            entry = next(e for e in report["entries"] if e["receipt_id"] == "SRC-401")
            self.assertEqual(entry["state"], source_reindex.RETIRED_RECOVERABLE)
            self.assertEqual(entry["tombstone"], tomb)

    def test_active_but_retired_consumes_active_projection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tomb = _retired_bundle(root, "SRC-402")
            _board(root, [])
            _index(
                root,
                active={
                    "SRC-402": {
                        "linked_work": "T-0002",
                        "source_sha256": tomb["source_sha256"],
                    },
                },
                tombstones={
                    "SRC-900": {"source_sha256": "1" * 64, "status": "CLOSED"}
                },
                next_id=3,
            )
            report = source_reindex.plan(root)
            entry = next(e for e in report["entries"] if e["receipt_id"] == "SRC-402")
            self.assertEqual(entry["state"], source_reindex.ACTIVE_RETIRED)
            self.assertTrue(entry["in_active"])

    def test_tampered_retired_body_is_no_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _retired_bundle(root, "SRC-403")
            _write(root / ".saipen/archive/retired" / "SRC-403.md", "tampered\n")
            _board(root, [])
            _index(
                root,
                tombstones={
                    "SRC-900": {"source_sha256": "1" * 64, "status": "CLOSED"}
                },
                next_id=3,
            )
            report = source_reindex.plan(root)
            entry = next(e for e in report["entries"] if e["receipt_id"] == "SRC-403")
            self.assertEqual(entry["state"], source_reindex.NO_EVIDENCE)


class SeedHeadTests(unittest.TestCase):
    def test_seed_head_over_proven_bundle_is_seed_head_archived(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            digest = _closed_bundle(root, "SRC-404", linked_work="T-0003")
            _seed_head_active(root, "SRC-404", digest)
            _board(root, [])
            _index(
                root,
                active={
                    "SRC-404": {"linked_work": "T-0003", "source_sha256": digest},
                },
                tombstones={
                    "SRC-900": {"source_sha256": "1" * 64, "status": "CLOSED"}
                },
                next_id=3,
            )
            report = source_reindex.plan(root)
            entry = next(e for e in report["entries"] if e["receipt_id"] == "SRC-404")
            self.assertEqual(entry["state"], source_reindex.SEED_HEAD_ARCHIVED)

    def test_dual_authority_is_reported_not_registered(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _closed_bundle(root, "SRC-405", linked_work="T-0004")
            _retired_bundle(root, "SRC-405", linked_work="T-0004")
            _board(root, [])
            _index(
                root,
                tombstones={
                    "SRC-900": {"source_sha256": "1" * 64, "status": "CLOSED"}
                },
                next_id=3,
            )
            report = source_reindex.plan(root)
            entry = next(e for e in report["entries"] if e["receipt_id"] == "SRC-405")
            self.assertEqual(entry["state"], source_reindex.DUAL_AUTHORITY)
            self.assertIsNone(entry["tombstone"])


if __name__ == "__main__":
    unittest.main()
