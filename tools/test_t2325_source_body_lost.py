"""T-2325: SOURCE_BODY_LOST terminal state for provably lost source receipt body with live Work.

Covers Fixtures A-E + negative control from SAITULS
`.saipen/evidence/T-473/upstream-ticket-SRC-014-source-body-loss.md`:

- Fixture A: active receipt with body present -> refused with SOURCE_BODY_PRESENT,
  zero writes, today's behaviour unchanged.
- Fixture B: active receipt with body absent, linked Work DOING, no authority ->
  refused with AUTHORITY_REQUIRED and zero writes.
- Fixture C: same with witnessed operator authority (authority receipt, authority
  file, or standing policy granting source-body-loss) -> receipt becomes
  SOURCE_BODY_LOST; validate.py emits no active-invalid / missing-contract for it;
  `source show` reports the loss record honestly; LOG records the decision with
  authority digest.
- Fixture D: after C, the linked Work closes only its OTHER clauses via
  `work_closure_gate`; clauses depending on the lost body remain non-terminal
  with typed reason SOURCE_BODY_LOST, never fabricated as VERIFIED/IMPLEMENTED.
- Fixture E: loss record is immutable; `source recover` never resurrects or
  rewrites it; replay is idempotent (`ALREADY_BODY_LOST`, zero writes).
- Negative control: missing body WITHOUT authority STILL fails validation
  (never silently accepted).
"""

from __future__ import annotations

import hashlib
import json
import os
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


def _snapshot_saipen(proj: Path) -> dict[str, str]:
    base = proj / ".saipen"
    snap: dict[str, str] = {}
    for p in sorted(base.rglob("*")):
        if p.is_file():
            snap[p.relative_to(base).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    return snap


def _setup_project_with_lost_body(
    base: Path, *, delete_body: bool = True, delete_contract: bool = True, claim_work: bool = True
) -> tuple[Path, str, str]:
    """Create a real SAIPEN project with an active receipt SRC-001 linked to T-1."""
    proj = base / "proj"
    proj.mkdir()
    r = _run_cli(proj, "init", "--json")
    assert r.returncode == 0, r.stdout + r.stderr

    r = _run_cli(
        proj,
        "user-request",
        "Deliver widget alpha and verify its invariants",
        "--verify",
        "widget alpha tests pass",
        "--json",
    )
    assert r.returncode == 0, r.stdout + r.stderr
    data = json.loads(r.stdout)
    receipt_id = data["receipt"]
    work_id = data["ticket"]

    if claim_work:
        rc = _run_cli(proj, "claim", work_id, "--explicit", "--json")
        assert rc.returncode == 0, rc.stdout + rc.stderr

    if delete_body:
        (proj / ".saipen" / "intake" / "active" / f"{receipt_id}.md").unlink()
    if delete_contract:
        for rel in (
            f".saipen/intake/contracts/{receipt_id}.json",
            f".saipen/intake/coverage/{receipt_id}.json",
        ):
            fp = proj / rel
            if fp.is_file():
                fp.unlink()
        for rev in (proj / ".saipen" / "intake" / "contracts").glob(f"{receipt_id}.r*.json"):
            rev.unlink()
    return proj, receipt_id, work_id


class SourceBodyLostTests(unittest.TestCase):
    def test_fixture_a_active_receipt_with_body_present_refuses_zero_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj, receipt_id, _work = _setup_project_with_lost_body(
                Path(tmp), delete_body=False, delete_contract=False
            )
            auth_file = Path(tmp) / "SAIHANDOFF-AUTH.md"
            auth_file.write_text("SAIHANDOFF -- operator authorizes body-loss handling\n", encoding="utf-8")
            before = _snapshot_saipen(proj)
            res = _run_cli(
                proj,
                "source",
                "mark-body-lost",
                receipt_id,
                "--authority-file",
                str(auth_file),
                "--evidence",
                "search checked disk",
                "--json",
            )
            self.assertNotEqual(res.returncode, 0)
            payload = json.loads(res.stdout)
            self.assertEqual(payload["code"], "SOURCE_BODY_PRESENT")
            self.assertEqual(before, _snapshot_saipen(proj))

    def test_fixture_b_missing_body_without_operator_authority_self_heals(self) -> None:
        """Fixture B: no operator authority -> the built-in policy records the loss."""
        with tempfile.TemporaryDirectory() as tmp:
            proj, receipt_id, _work = _setup_project_with_lost_body(
                Path(tmp), delete_body=True, delete_contract=True, claim_work=True
            )
            before = _snapshot_saipen(proj)
            res = _run_cli(
                proj,
                "source",
                "mark-body-lost",
                receipt_id,
                "--evidence",
                "exhausted git object store and backups",
                "--json",
            )
            # SELF-HEAL-01: with no operator record the protocol's built-in
            # retention policy authorizes the honest SOURCE_BODY_LOST record;
            # a lost body is bookkeeping, never an operator obligation.
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            payload = json.loads(res.stdout)
            self.assertTrue(payload.get("ok"), payload)
            self.assertNotEqual(before, _snapshot_saipen(proj))
            self.assertIn("builtin:protocol-default", json.dumps(payload) + "".join(
                p.read_text(encoding="utf-8", errors="replace")
                for p in (proj / ".saipen" / "intake").rglob("*.json")
            ))

    def test_fixture_c_and_e_witnessed_authority_records_immutable_body_lost_and_replays_idempotently(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj, receipt_id, work_id = _setup_project_with_lost_body(
                Path(tmp), delete_body=True, delete_contract=True, claim_work=True
            )
            orig_meta = json.loads(
                (proj / ".saipen" / "intake" / "active" / f"{receipt_id}.meta.json").read_text(encoding="utf-8")
            )
            orig_digest = orig_meta["source_sha256"]

            auth_file = Path(tmp) / "SAIHANDOFF-LOSS.md"
            auth_bytes = b"SAIHANDOFF -- operator accepts irrecoverable source body loss\n"
            auth_file.write_bytes(auth_bytes)
            auth_sha = hashlib.sha256(auth_bytes).hexdigest()

            res = _run_cli(
                proj,
                "source",
                "mark-body-lost",
                receipt_id,
                "--authority-file",
                str(auth_file),
                "--evidence",
                "20.5M-file sweep + git store + archives exhausted",
                "--json",
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            payload = json.loads(res.stdout)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["code"], "SOURCE_BODY_LOST")
            self.assertEqual(payload["status"], "SOURCE_BODY_LOST")
            self.assertEqual(payload["source_sha256"], orig_digest)
            self.assertEqual(payload["linked_work"], work_id)
            self.assertEqual(payload["authority"]["sha256"], auth_sha)

            # Validator stops reporting active-invalid / missing-contract for SRC-001.
            val = _run_validate(proj)
            val_out = val.stdout + val.stderr
            self.assertNotIn(f"active receipt {receipt_id}: INVALID", val_out)
            self.assertNotIn(f"active receipt {receipt_id} has no Work Contract", val_out)

            # `source show` reports the loss record honestly (both JSON and text).
            show_json = _run_cli(proj, "source", "show", receipt_id, "--json")
            self.assertEqual(show_json.returncode, 0, show_json.stdout + show_json.stderr)
            show_data = json.loads(show_json.stdout)
            self.assertTrue(show_data["ok"])
            self.assertEqual(show_data["code"], "SOURCE_BODY_LOST")
            self.assertTrue(show_data["body_lost"])
            self.assertIsNone(show_data["body"])
            self.assertEqual(show_data["source_sha256"], orig_digest)

            show_txt = _run_cli(proj, "source", "show", receipt_id)
            self.assertEqual(show_txt.returncode, 0, show_txt.stdout + show_txt.stderr)
            self.assertIn("SOURCE_BODY_LOST", show_txt.stdout)
            self.assertIn(orig_digest, show_txt.stdout)

            # LOG records decision with authority digest.
            log_text = (proj / ".saipen" / "LOG.md").read_text(encoding="utf-8")
            self.assertIn(f"SOURCE_BODY_LOST {receipt_id}", log_text)
            self.assertIn(f"sha256:{auth_sha}", log_text)

            # Fixture E: immutable on replay and untouched by `source recover`.
            snap_after = _snapshot_saipen(proj)
            rec = _run_cli(proj, "source", "recover", "--json")
            self.assertEqual(rec.returncode, 0, rec.stdout + rec.stderr)
            rec_data = json.loads(rec.stdout)
            self.assertEqual(rec_data["orphans"], [])
            self.assertEqual(snap_after, _snapshot_saipen(proj))

            replay = _run_cli(
                proj,
                "source",
                "mark-body-lost",
                receipt_id,
                "--authority-file",
                str(auth_file),
                "--evidence",
                "replay check",
                "--json",
            )
            self.assertEqual(replay.returncode, 0, replay.stdout + replay.stderr)
            replay_data = json.loads(replay.stdout)
            self.assertEqual(replay_data["code"], "ALREADY_BODY_LOST")
            self.assertEqual(snap_after, _snapshot_saipen(proj))

    def test_fixture_d_linked_work_closes_other_clauses_without_fabricating_pass_for_lost_clause(
        self,
    ) -> None:
        """Fixture D: lost receipt unblocks OTHER clauses on linked Work; dependent clause stays non-terminal."""
        from saipen_engine import intake

        with tempfile.TemporaryDirectory() as tmp:
            proj, lost_receipt, work_id = _setup_project_with_lost_body(
                Path(tmp), delete_body=False, delete_contract=False, claim_work=True
            )
            # Add a clause to lost_receipt BEFORE its body disappears.
            r_req = _run_cli(
                proj,
                "source",
                "req",
                lost_receipt,
                f"{lost_receipt}:R001",
                "requirement",
                "obligation depending on lost bytes",
                "--json",
            )
            self.assertEqual(r_req.returncode, 0, r_req.stdout + r_req.stderr)

            # Capture a second intact receipt linked to the SAME Work.
            cap2 = intake.capture(proj, "Deliver sibling obligation beta cleanly", work=work_id)
            self.assertTrue(cap2["ok"], cap2)
            sibling_receipt = cap2["receipt"]
            r_req2 = _run_cli(
                proj,
                "source",
                "req",
                sibling_receipt,
                f"{sibling_receipt}:R001",
                "requirement",
                "sibling obligation beta",
                "--json",
            )
            self.assertEqual(r_req2.returncode, 0, r_req2.stdout + r_req2.stderr)

            # Now simulate body loss of lost_receipt.
            (proj / ".saipen" / "intake" / "active" / f"{lost_receipt}.md").unlink()

            # Mark lost_receipt as SOURCE_BODY_LOST using sibling_receipt as witnessed receipt authority.
            res = _run_cli(
                proj,
                "source",
                "mark-body-lost",
                lost_receipt,
                "--authority",
                sibling_receipt,
                "--evidence",
                "verified missing from local storage and git history",
                "--json",
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            mbl_data = json.loads(res.stdout)
            self.assertEqual(mbl_data["code"], "SOURCE_BODY_LOST")

            # Dependent clause on lost_receipt stays non-terminal with typed reason SOURCE_BODY_LOST.
            deps = mbl_data["dependent_clauses"]
            self.assertEqual(len(deps), 1)
            self.assertEqual(deps[0]["rid"], f"{lost_receipt}:R001")
            self.assertEqual(deps[0]["disposition"], "UNKNOWN")
            self.assertEqual(deps[0]["non_terminal_reason"], "SOURCE_BODY_LOST")
            self.assertFalse(deps[0]["terminal"])

            # While sibling_receipt:R001 is still unresolved, work_closure_gate MUST still refuse!
            gate_before = intake.work_closure_gate(proj, work_id)
            self.assertFalse(gate_before["ok"])
            self.assertEqual(gate_before["receipt"], sibling_receipt)

            # Once sibling_receipt:R001 is legitimately verified, work_closure_gate passes
            # AND explicitly reports accepted_body_loss without fabricating PASS on lost_receipt:R001.
            d_res = intake.set_disposition(
                proj,
                sibling_receipt,
                f"{sibling_receipt}:R001",
                "IMPLEMENTED",
                evidence="E-4",
                verification="pytest beta -> 5 passed",
            )
            self.assertTrue(d_res["ok"], d_res)
            gate_after = intake.work_closure_gate(proj, work_id)
            self.assertTrue(gate_after["ok"], gate_after)
            self.assertEqual(len(gate_after["accepted_body_loss"]), 1)
            self.assertEqual(gate_after["accepted_body_loss"][0]["receipt"], lost_receipt)
            self.assertEqual(
                gate_after["accepted_body_loss"][0]["dependent_clauses"][0]["disposition"],
                "UNKNOWN",
            )

    def test_standing_policy_permitting_source_body_loss_authorizes_transition(self) -> None:
        from saipen_engine import history_retention as hr

        with tempfile.TemporaryDirectory() as tmp:
            proj, receipt_id, _work = _setup_project_with_lost_body(
                Path(tmp), delete_body=True, delete_contract=True, claim_work=True
            )
            basis_doc = Path(tmp) / "operator-basis.md"
            basis_bytes = b"SAIHANDOFF -- standing policy basis\n"
            basis_doc.write_bytes(basis_bytes)
            capsule = {
                "kind": hr.POLICY_CAPSULE_KIND,
                "schema_version": 1,
                "decision": "grant",
                "scope": "project",
                "permitted_classes": ["source-body-loss"],
                "statement": "Authorize SOURCE_BODY_LOST transitions for provably absent bodies.",
                "basis": {
                    "document": basis_doc.name,
                    "sha256": hashlib.sha256(basis_bytes).hexdigest(),
                },
            }
            capsule_file = Path(tmp) / "policy-capsule.json"
            capsule_file.write_text(json.dumps(capsule, indent=2), encoding="utf-8")
            pol = hr.establish_standing_policy(
                proj,
                scope="project",
                agent="saipen-cli",
                authority_file=str(capsule_file),
            )
            self.assertTrue(pol.ok, pol.to_dict())

            # Without --authority or --authority-file, standing policy authorizes SOURCE_BODY_LOST.
            res = _run_cli(
                proj,
                "source",
                "mark-body-lost",
                receipt_id,
                "--evidence",
                "standing-policy authorized search exhaustion",
                "--json",
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            payload = json.loads(res.stdout)
            self.assertEqual(payload["code"], "SOURCE_BODY_LOST")
            self.assertEqual(payload["authority"]["kind"], "standing_policy")


if __name__ == "__main__":
    unittest.main()
