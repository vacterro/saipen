"""T-2327: Post-closure requirement decomposition preserving closed receipt immutability.

Verifies:
1. Pre-closure decomposition (`source req` / `intake.add_requirements`) is unchanged.
2. Post-closure decomposition (`source decompose-closed`) with unresolved clauses:
   - leaves the closed receipt's archived body, metadata, contract, coverage,
     revisions, and tombstone byte-for-byte immutable;
   - creates an active successor receipt + successor Work (or binds an explicit
     open `--work T-###`);
   - records verified clauses with their executed evidence and keeps open clauses
     honestly non-terminal (`BLOCKED` / `UNKNOWN`), never fabricating `IMPLEMENTED`;
   - passes `validate.py` cleanly without reporting the closed receipt invalid;
   - preserves all historical digests (`origin_source_sha256`, `origin_meta_sha256`,
     `origin_contract_sha256`, `origin_coverage_sha256`, `origin_revision`).
3. Anti-fabrication gate refuses marking a clause `IMPLEMENTED`/`VERIFIED` without
   executed evidence and verification (zero writes).
4. Replay is idempotent (`ALREADY_DECOMPOSED`, zero writes).
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

SAIPEN_CLI = TOOLS / "saipen.py"
VALIDATE = TOOLS / "validate.py"


def _run_cli(proj: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SAIPEN_CLI), *args, "--project-root", str(proj)],
        cwd=str(proj),
        capture_output=True,
        text=True,
        check=False,
    )


def _run_validate(proj: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(VALIDATE)],
        cwd=str(proj),
        capture_output=True,
        text=True,
        check=False,
    )


def _snapshot_files(paths: list[Path]) -> dict[str, str]:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in paths if p.is_file()}


def _make_closed_receipt_project(base: Path) -> tuple[Path, str, str]:
    """Create a real SAIPEN project with one canonically CLOSED archived compound receipt SRC-001."""
    from saipen_engine import intake

    proj = base / "proj"
    proj.mkdir()
    r = _run_cli(proj, "init", "--json")
    assert r.returncode == 0, r.stdout + r.stderr

    r = _run_cli(
        proj,
        "user-request",
        "Compound obligation: TEMP repair, admin profile, UI, AUDAPACK integration, deployment",
        "--verify",
        "all obligations verified",
        "--json",
    )
    assert r.returncode == 0, r.stdout + r.stderr
    data = json.loads(r.stdout)
    receipt_id = data["receipt"]
    work_id = data["ticket"]

    # Walk T-1 through the canonical lifecycle so SRC-001 is archived genuinely.
    assert _run_cli(proj, "claim", work_id, "--explicit", "--json").returncode == 0
    assert _run_cli(proj, "transition", "SCOUT", work_id, "--reason", "scout", "--json").returncode == 0
    assert _run_cli(proj, "transition", "BUILD", work_id, "--reason", "build", "--json").returncode == 0
    assert _run_cli(proj, "transition", "VERIFY", work_id, "--reason", "verify", "--json").returncode == 0
    add = intake.add_requirement(
        proj,
        receipt_id,
        rid=f"{receipt_id}:R001",
        text="Compound obligation covering TEMP repair, admin profile, UI, integration, deployment",
        clause_class="requirement",
    )
    assert add["ok"], add
    v_chk = _run_cli(
        proj,
        "checkpoint",
        "RUN",
        f"verify -> PASS [target: {work_id}] conf: high -- managed TEMP checks green",
        "--json",
    )
    assert v_chk.returncode == 0, v_chk.stdout + v_chk.stderr
    v_ev = json.loads(v_chk.stdout)["event_id"]
    disp = intake.set_disposition(
        proj,
        receipt_id,
        f"{receipt_id}:R001",
        "IMPLEMENTED",
        evidence=v_ev,
        verification="managed TEMP verification passed (26 checks green)",
    )
    assert disp["ok"], disp
    assert _run_cli(proj, "transition", "REVIEW", work_id, "--reason", "review", "--json").returncode == 0
    assert _run_cli(proj, "checkpoint", "DEC", "SHIP -- review clean", "--json").returncode == 0
    assert _run_cli(proj, "transition", "SHIP", work_id, "--reason", "ship", "--json").returncode == 0
    done = _run_cli(proj, "ticket", "done", work_id, "--json")
    assert done.returncode == 0, done.stdout + done.stderr
    done_ev = json.loads(done.stdout)["event_id"]
    # Archive SRC-001 if ticket done didn't already archive it.
    if (proj / ".saipen" / "intake" / "active" / f"{receipt_id}.meta.json").is_file():
        closed = intake.close_receipt(proj, receipt_id, closure_event=done_ev)
        assert closed["ok"], closed
    return proj, receipt_id, work_id


class PostClosureDecompositionTests(unittest.TestCase):
    def test_pre_closure_decomposition_remains_unchanged(self) -> None:
        from saipen_engine import intake

        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "proj"
            proj.mkdir()
            self.assertEqual(_run_cli(proj, "init", "--json").returncode, 0)
            ur = json.loads(
                _run_cli(proj, "user-request", "Active multi-part task", "--verify", "pass", "--json").stdout
            )
            rid = ur["receipt"]
            res = intake.add_requirements(
                proj,
                rid,
                [
                    {"rid": f"{rid}:R001", "text": "Part one", "class": "requirement"},
                    {"rid": f"{rid}:R002", "text": "Part two", "class": "requirement"},
                ],
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["rids"], [f"{rid}:R001", f"{rid}:R002"])

            # `decompose-closed` refuses active receipts (points to pre-closure route).
            clauses_file = Path(tmp) / "clauses.json"
            clauses_file.write_text(json.dumps([{"text": "Part three"}]), encoding="utf-8")
            dc = _run_cli(proj, "source", "decompose-closed", rid, "--clauses-file", str(clauses_file), "--json")
            self.assertNotEqual(dc.returncode, 0)
            self.assertEqual(json.loads(dc.stdout)["code"], "SOURCE_NOT_CLOSED")

    def test_post_closure_decomposition_preserves_closed_immutability_creates_successor_and_is_idempotent(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj, closed_id, _orig_work = _make_closed_receipt_project(Path(tmp))
            archive_dir = proj / ".saipen" / "archive" / "source"
            tomb_file = proj / ".saipen" / "intake" / "tombstones" / f"{closed_id}.json"
            immutable_targets = [
                archive_dir / f"{closed_id}.md",
                archive_dir / f"{closed_id}.meta.json",
                archive_dir / f"{closed_id}.contract.json",
                archive_dir / f"{closed_id}.coverage.json",
                archive_dir / f"{closed_id}.r001.json",
                tomb_file,
            ]
            before_closed = _snapshot_files(immutable_targets)
            self.assertEqual(len(before_closed), len(immutable_targets))

            # SAITULS SRC-239 shape: 3 verified + 2 honestly open/BLOCKED clauses.
            clauses = [
                {
                    "origin_clause": f"{closed_id}:R002",
                    "text": "managed TEMP repair",
                    "disposition": "IMPLEMENTED",
                    "evidence": ".saipen/evidence/T-480/managed-temp-repair.md",
                    "verification": "test_managed_temp_production_policy.py -> PASS 26",
                },
                {
                    "origin_clause": f"{closed_id}:R003",
                    "text": "trusted administrator profile",
                    "disposition": "IMPLEMENTED",
                    "evidence": ".saipen/evidence/T-480/trusted-administrator-profile.md",
                    "verification": "test_access_profile_repair_preservation.py -> PASS 20",
                },
                {
                    "origin_clause": f"{closed_id}:R004",
                    "text": "Folder Access Manager UI",
                    "disposition": "IMPLEMENTED",
                    "evidence": ".saipen/evidence/T-480/folder-access-manager.md",
                    "verification": "test_acl_operation_lifecycle.py -> PASS 37",
                },
                {
                    "origin_clause": f"{closed_id}:R005",
                    "text": "AUDAPACK integration",
                    "disposition": "BLOCKED",
                    "evidence": ".saipen/evidence/T-480/audapack-integration-contract.md",
                    "verification": "owner package admission pending",
                },
                {
                    "origin_clause": f"{closed_id}:R006",
                    "text": "deployment convergence",
                    "disposition": "UNKNOWN",
                },
            ]
            clauses_file = Path(tmp) / "src239-clauses.json"
            clauses_file.write_text(json.dumps(clauses, indent=2), encoding="utf-8")

            res = _run_cli(
                proj, "source", "decompose-closed", closed_id, "--clauses-file", str(clauses_file), "--json"
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            payload = json.loads(res.stdout)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["code"], "SOURCE_DECOMPOSED")
            self.assertEqual(payload["origin_receipt"], closed_id)
            succ_receipt = payload["successor_receipt"]
            succ_work = payload["successor_work"]
            self.assertEqual(payload["clauses"], 5)
            self.assertEqual(payload["open_clauses"], 2)

            # Closed archive + tombstone are byte-for-byte immutable.
            after_closed = _snapshot_files(immutable_targets)
            self.assertEqual(before_closed, after_closed)

            # Historical digests match the untouched archived files exactly.
            hd = payload["historical_digests"]
            self.assertEqual(hd["origin_meta_sha256"], before_closed[f"{closed_id}.meta.json"])
            self.assertEqual(hd["origin_contract_sha256"], before_closed[f"{closed_id}.contract.json"])
            self.assertEqual(hd["origin_coverage_sha256"], before_closed[f"{closed_id}.coverage.json"])

            # Successor coverage keeps R005 BLOCKED and R006 UNKNOWN (never fabricated IMPLEMENTED).
            succ_cov = json.loads(
                (proj / ".saipen" / "intake" / "coverage" / f"{succ_receipt}.json").read_text(encoding="utf-8")
            )
            reqs = succ_cov["requirements"]
            self.assertEqual(reqs[f"{succ_receipt}:R001"]["disposition"], "IMPLEMENTED")
            self.assertEqual(reqs[f"{succ_receipt}:R004"]["disposition"], "BLOCKED")
            self.assertEqual(reqs[f"{succ_receipt}:R005"]["disposition"], "UNKNOWN")

            # Validator reports ZERO errors on closed receipt AND zero errors on successor receipt.
            val = _run_validate(proj)
            val_out = val.stdout + val.stderr
            self.assertNotIn("closed receipt", val_out)
            self.assertNotIn("source_receipt_closed_archive_invalid", val_out)
            self.assertNotIn(f"active receipt {succ_receipt}", val_out)

            # Replay is idempotent: returns ALREADY_DECOMPOSED with zero writes.
            log_before = (proj / ".saipen" / "LOG.md").read_bytes()
            board_before = (proj / ".saipen" / "BOARD.md").read_bytes()
            replay = _run_cli(
                proj, "source", "decompose-closed", closed_id, "--clauses-file", str(clauses_file), "--json"
            )
            self.assertEqual(replay.returncode, 0, replay.stdout + replay.stderr)
            replay_data = json.loads(replay.stdout)
            self.assertEqual(replay_data["code"], "ALREADY_DECOMPOSED")
            self.assertEqual(replay_data["successor_receipt"], succ_receipt)
            self.assertEqual(replay_data["successor_work"], succ_work)
            self.assertEqual((proj / ".saipen" / "LOG.md").read_bytes(), log_before)
            self.assertEqual((proj / ".saipen" / "BOARD.md").read_bytes(), board_before)

    def test_anti_fabrication_refuses_implemented_without_executed_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj, closed_id, _orig_work = _make_closed_receipt_project(Path(tmp))
            bad_clauses = [
                {
                    "origin_clause": f"{closed_id}:R005",
                    "text": "unverified obligation",
                    "disposition": "IMPLEMENTED",
                }
            ]
            clauses_file = Path(tmp) / "bad.json"
            clauses_file.write_text(json.dumps(bad_clauses), encoding="utf-8")
            log_before = (proj / ".saipen" / "LOG.md").read_bytes()
            res = _run_cli(
                proj, "source", "decompose-closed", closed_id, "--clauses-file", str(clauses_file), "--json"
            )
            self.assertNotEqual(res.returncode, 0)
            payload = json.loads(res.stdout)
            self.assertEqual(payload["code"], "VALIDATION_FAILED")
            self.assertIn("without executed evidence", payload["detail"])
            self.assertEqual((proj / ".saipen" / "LOG.md").read_bytes(), log_before)

    def test_bind_to_existing_open_successor_work(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj, closed_id, _orig_work = _make_closed_receipt_project(Path(tmp))
            added = json.loads(
                _run_cli(
                    proj,
                    "ticket",
                    "add",
                    "P1",
                    "Track remaining obligations",
                    "--verify",
                    "all open obligations pass",
                    "--json",
                ).stdout
            )
            open_work = added["ticket"]
            clauses_file = Path(tmp) / "open.json"
            clauses_file.write_text(
                json.dumps([{"origin_clause": f"{closed_id}:R005", "text": "Open obligation"}]),
                encoding="utf-8",
            )
            res = _run_cli(
                proj,
                "source",
                "decompose-closed",
                closed_id,
                "--clauses-file",
                str(clauses_file),
                "--work",
                open_work,
                "--json",
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            payload = json.loads(res.stdout)
            self.assertEqual(payload["successor_work"], open_work)
            board_text = (proj / ".saipen" / "BOARD.md").read_text(encoding="utf-8")
            self.assertIn(f"source_receipts: {payload['successor_receipt']}", board_text)


if __name__ == "__main__":
    unittest.main()
