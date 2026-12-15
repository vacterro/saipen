#!/usr/bin/env python
"""Hash-guarded explicit migration of known legacy scratch into quarantine.

Tracked roots are never moved by the automatic hygiene migrator. This command
requires an explicit allowlist and a destination receipt; reruns are no-ops
only when the source is absent and the destination still matches its recorded
hash. Durable evidence must be promoted through the storage/evidence owners,
not placed in disposable quarantine.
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

RECEIPT = "MIGRATION.json"


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def migrate(root: Path, sources: list[str], destination: Path, *, apply: bool) -> dict:
    root = root.resolve()
    destination = destination.resolve()
    if not destination.is_relative_to(root) or destination == root:
        raise ValueError("destination must be a strict project descendant")
    if destination.name != "quarantine" and "quarantine" not in destination.parts:
        raise ValueError("legacy scratch must migrate into quarantine")
    actions = []
    prior = {}
    receipt_path = destination / RECEIPT
    if receipt_path.is_file():
        try:
            prior = {
                item["path"]: item for item in json.loads(receipt_path.read_text(encoding="utf-8"))["actions"]
                if isinstance(item, dict) and isinstance(item.get("path"), str)
            }
        except (OSError, ValueError, KeyError, TypeError):
            prior = {}
    for rel in sources:
        source = (root / rel).resolve()
        if not source.is_relative_to(root) or source == root:
            raise ValueError(f"source escapes project: {rel}")
        target = destination / rel
        if not source.exists():
            recorded = prior.get(rel)
            if recorded and target.is_file() and sha256(target) == recorded.get("sha256"):
                actions.append({"path": rel, "action": "already-migrated", "sha256": recorded["sha256"]})
            else:
                raise ValueError(f"destination digest mismatch or missing receipt: {rel}")
            continue
        if target.exists():
            actions.append({"path": rel, "action": "preserve", "reason": "destination exists"})
            continue
        digest = sha256(source)
        if not apply:
            actions.append({"path": rel, "action": "move", "dry_run": True, "sha256": digest, "destination": str(target)})
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(target.name + ".tmp")
        with source.open("rb") as src, temporary.open("xb") as dst:
            for chunk in iter(lambda: src.read(1024 * 1024), b""):
                dst.write(chunk)
            dst.flush()
            os.fsync(dst.fileno())
        if sha256(temporary) != digest:
            temporary.unlink(missing_ok=True)
            raise ValueError(f"copy verification failed: {rel}")
        os.replace(temporary, target)
        source.unlink()
        actions.append({"path": rel, "action": "moved", "sha256": digest, "destination": str(target)})
    receipt = {
        "schema_version": 1,
        "project_root": str(root),
        "destination": str(destination),
        "dry_run": not apply,
        "actions": actions,
    }
    if apply and actions:
        safe_atomic_write_bytes(
            destination / RECEIPT,
            (json.dumps(receipt, indent=2, sort_keys=True) + "\n").encode("utf-8"),
            kind="hygiene migration receipt",
            ownership_root=root,
        )
    return {"ok": True, "code": "HYGIENE_EXPLICIT_MIGRATION", **receipt}


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--source", action="append", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = migrate(args.project_root, args.source, args.destination, apply=args.apply)
    except (OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "code": "HYGIENE_MIGRATION_FAILED", "detail": str(exc)}))
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
