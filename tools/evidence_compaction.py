#!/usr/bin/env python
"""Create a reversible, lossless reference envelope for repeated JSON payloads.

The original bytes are never rewritten. Compaction is a derived artifact: it
names the original SHA-256 and reconstructs the exact semantic JSON value. A
consumer verifies that identity before the original may be replaced.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from saipen_engine.paths import safe_atomic_write_bytes

SCHEMA = 1
MAX_BYTES = 512 * 1024 * 1024


def digest(value) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def compact(document: dict) -> tuple[dict, dict]:
    if not isinstance(document, dict) or not isinstance(document.get("cycles"), list):
        raise ValueError("expected an Improve status document with a cycles list")
    shared = None
    references = []
    repeated = 0
    for cycle in document["cycles"]:
        bookkeeping = cycle.get("bookkeeping") if isinstance(cycle, dict) else None
        if not isinstance(bookkeeping, dict):
            references.append(None)
            continue
        canonical = digest(bookkeeping)
        if shared is None:
            shared = {"bookkeeping": bookkeeping, "sha256": canonical}
            references.append({"$ref": "bookkeeping"})
        elif canonical == shared["sha256"]:
            references.append({"$ref": "bookkeeping"})
            repeated += 1
        else:
            references.append(bookkeeping)
    if shared is None or repeated == 0:
        raise ValueError("document has no repeated bookkeeping payload to compact")
    rows = []
    for cycle, reference in zip(document["cycles"], references):
        row = {key: value for key, value in cycle.items() if key != "bookkeeping"}
        row["bookkeeping"] = reference
        rows.append(row)
    return {**{key: value for key, value in document.items() if key != "cycles"}, "cycles": rows}, shared


def reconstruct(envelope: dict) -> dict:
    if envelope.get("schema") != SCHEMA or not isinstance(envelope.get("document"), dict):
        raise ValueError("unsupported compaction envelope")
    shared = envelope.get("shared")
    if not isinstance(shared, dict) or not isinstance(shared.get("bookkeeping"), dict):
        raise ValueError("compaction envelope has no shared payload")
    if digest(shared["bookkeeping"]) != shared.get("sha256"):
        raise ValueError("shared payload digest mismatch")
    cycles = []
    for row in envelope["document"]["cycles"]:
        cycle = dict(row)
        reference = cycle.get("bookkeeping")
        if reference == {"$ref": "bookkeeping"}:
            cycle["bookkeeping"] = shared["bookkeeping"]
        cycles.append(cycle)
    result = dict(envelope["document"])
    result["cycles"] = cycles
    expected = envelope.get("semantic_sha256")
    if not isinstance(expected, str) or digest(result) != expected:
        raise ValueError("document semantic identity missing or mismatched")
    return result


def run(source: Path, destination: Path, *, apply: bool) -> dict:
    if source.resolve(strict=False) == destination.resolve(strict=False):
        raise ValueError("destination must differ from source; original evidence is immutable")
    info = source.lstat()
    if source.is_symlink() or info.st_size > MAX_BYTES:
        raise ValueError("source must be a bounded regular file")
    raw = source.read_bytes()
    document = json.loads(raw.decode("utf-8-sig"))
    projected, shared = compact(document)
    envelope = {
        "schema": SCHEMA,
        "kind": "improve-status-bookkeeping-reference",
        "source": str(source),
        "source_bytes": len(raw),
        "source_sha256": hashlib.sha256(raw).hexdigest(),
        "semantic_sha256": digest(document),
        "shared": shared,
        "document": projected,
    }
    rebuilt = reconstruct(envelope)
    if rebuilt != document or digest(rebuilt) != envelope["semantic_sha256"]:
        raise ValueError("lossless reconstruction control failed")
    body = (json.dumps(envelope, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if apply:
        safe_atomic_write_bytes(destination, body, kind="compacted evidence envelope")
    return {
        "ok": True,
        "code": "EVIDENCE_COMPACTION_PLAN" if not apply else "EVIDENCE_COMPACTED",
        "source": str(source),
        "destination": str(destination),
        "source_bytes": len(raw),
        "compacted_bytes": len(body),
        "saved_bytes": len(raw) - len(body),
        "source_sha256": envelope["source_sha256"],
        "semantic_sha256": envelope["semantic_sha256"],
        "reconstruction_verified": True,
        "dry_run": not apply,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = run(args.source, args.destination, apply=args.apply)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "code": "EVIDENCE_COMPACTION_FAILED", "detail": str(exc)}))
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
