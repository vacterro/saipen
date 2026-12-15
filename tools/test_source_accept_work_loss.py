"""Regression controls for F1 (`saipen source accept-work-loss` + honest ROW_LOST
remediation) and F3 (`source disp` error vocabulary).

Verifies:
1. Active receipt referencing a ROW_LOST Work row (evidence: null):
   - `validate_project` and `validate.py --gate core` FAIL and do NOT recommend
     `saipen source recover --confirm` when no scrub evidence exists;
   - `source recover --json` omits `recovery_command: "saipen source recover --confirm"`
     and advertises `accept_loss_commands`;
   - `saipen source accept-work-loss <SRC> --work <T> --authority <AUTH>` closes
     the receipt atomically as `SOURCE_WORK_LOST`, archives original receipt body
     bytes verbatim, marks open requirements `HISTORY_LOST` (non-PASS terminal),
     creates ZERO Work rows on BOARD.md, and lets `--gate core` pass with a
     visible `accepted-work-loss` marker;
   - repeat invocation is idempotent (`ALREADY_WORK_LOST`).
2. Negative controls:
   - missing authority / self-authority -> `AUTHORITY_REQUIRED`;
   - live Work row present on BOARD.md -> `WORK_ROW_PRESENT`;
   - recoverable pruned row with scrub evidence -> `WORK_ROW_RECOVERABLE` (and
     validator keeps recommending `source recover --confirm` for PRUNED_ROW);
   - mismatched `--work` -> `WORK_LINK_MISMATCH`;
   - tampered archived body or fabricated `IMPLEMENTED`/`VERIFIED` in tombstone
     is refused by `validate_project`.
3. F3: `source disp` with an invalid disposition lists allowed values, and
   refuses direct `HISTORY_LOST` on active Work.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
REPO = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import board_scrub, history_retention, intake, log, operations  # noqa: E402
from test_hermetic_env import hermetic_env, isolate_host_session  # noqa: E402


def setUpModule() -> None:
    isolate_host_session()


def _cli(root: Path, *args: str) -> tuple[int, dict]:
    proc = subprocess.run(
        [sys.executable, "-B", str(TOOLS / "saipen.py"), "--project-root", str(root), *args, "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=hermetic_env(),
        timeout=120,
    )
    raw = (proc.stdout or "").strip()
    doc = json.loads(raw) if raw.startswith("{") else {"raw_stdout": raw, "raw_stderr": proc.stderr}
    return proc.returncode, doc


class AcceptSourceWorkLossTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sai11-work-loss-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "proj"
        self.root.mkdir(parents=True)
        rc, doc = _cli(self.root, "init")
        self.assertEqual(rc, 0, doc)
        # Capture SRC-1 (linked to T-435) and SRC-2 (operator authority receipt).
        c1 = intake.capture(self.root, "Original requirement: fix lost-row handling.")
        self.assertTrue(c1.get("ok"), c1)
        self.src1 = str(c1["receipt"])
        self.src1_body = (self.root / ".saipen" / "intake" / "active" / f"{self.src1}.md").read_bytes()
        self.src1_sha = hashlib.sha256(self.src1_body).hexdigest()

        c2 = intake.capture(self.root, "Operator authority: accept loss of T-435 without fabrication.")
        self.assertTrue(c2.get("ok"), c2)
        self.auth_src = str(c2["receipt"])

        # Seed open requirement on SRC-1 and link it to missing T-435 (not on BOARD.md).
        add_req = intake.add_requirement(
            self.root,
            self.src1,
            rid="R001",
            text="Original requirement must be tracked honestly",
        )
        self.assertTrue(add_req.get("ok"), add_req)
        meta_path = self.root / ".saipen" / "intake" / "active" / f"{self.src1}.meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["linked_work"] = "T-435"
        meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")

    def _accepted_log(self):
        result = operations.accept_source_work_loss(
            self.root, self.src1, "T-435", "tester", authority=self.auth_src
        )
        self.assertTrue(result.ok, result)
        self.assertEqual(intake.validate_project(self.root), [])
        path = self.root / ".saipen/LOG.md"
        original = path.read_text(encoding="utf-8")
        event = log.parse_log_line(original.splitlines()[-1])
        self.assertTrue(event["date"])
        return path, original, event["event"]

    def test_canonical_loss_payload_and_core(self):
        path, original, _ = self._accepted_log()
        for old, new in (
            ("lost_work T-435", "lost_work T-999"),
            ("lost_work T-435", "lost_work T-4350"),
            (f"SOURCE_WORK_LOST {self.src1}", f"SOURCE_WORK_LOST {self.src1}0"),
            ("SOURCE_WORK_LOST", "SOURCE_BODY_LOST"),
            (f"authority receipt:{self.auth_src}", f"authority receipt:{self.auth_src}0"),
            ("requirements_marked_history_lost=1", "requirements_marked_history_lost=10"),
            ("coverage_state=PRESENT", "coverage_state=EMPTY"),
        ):
            with self.subTest(new=new):
                self.assertIn(old, original)
                path.write_bytes(original.replace(old, new).encode())
                errors = intake.validate_project(self.root)
                if new == "lost_work T-999":
                    val = subprocess.run(
                        [sys.executable, "-B", str(TOOLS / "validate.py"), "--project-root",
                         str(self.root), "--gate", "core"],
                        capture_output=True, text=True, encoding="utf-8", env=hermetic_env(), timeout=120,
                    )
                    self.assertNotEqual(val.returncode, 0, (errors, val.stdout, val.stderr))
                    self.assertIn("LOG event", val.stdout + val.stderr)
                self.assertIn("LOG event", str(errors))

    def test_sealed_loss_and_corrupt_history(self):
        path, original, _ = self._accepted_log()
        sealed = self.root / log.next_segment_rel(self.root)
        sealed.parent.mkdir(exist_ok=True)
        path.replace(sealed)
        path.write_bytes(b"")
        self.assertEqual(intake.validate_project(self.root), [])
        sealed.write_bytes(original.replace("lost_work T-435", "lost_work T-999").encode())
        self.assertIn("LOG event", str(intake.validate_project(self.root)))
        sealed.write_bytes(b"\xff")
        self.assertTrue(intake.validate_project(self.root))

    def test_missing_loss_requires_retirement(self):
        path, original, number = self._accepted_log()
        child = f"- [E-{number+1}] [parent: E-{number}] RUN: surviving checkpoint\n"
        path.write_bytes(("\n".join(original.splitlines()[:-1]) + f"\n- [E-{number+1}] RUN: later\n").encode())
        self.assertTrue(intake.validate_project(self.root))
        path.write_bytes(child.encode())
        accepted = history_retention.accept(self.root, "tester", authority=self.auth_src)
        self.assertTrue(accepted.ok, accepted)
        self.assertEqual(intake.validate_project(self.root), [])
        path.write_bytes((original.replace("lost_work T-435", "lost_work T-999") + child).encode())
        self.assertIn("LOG event", str(intake.validate_project(self.root)))

    def test_body_loss_canonical_authority(self):
        (self.root / ".saipen/intake/active" / f"{self.src1}.md").unlink()
        result = operations.mark_source_body_lost(
            self.root, self.src1, "tester", authority=self.auth_src, evidence="checked backups"
        )
        self.assertTrue(result.ok, result)
        self.assertEqual(intake.validate_project(self.root), [])
        path = self.root / ".saipen/LOG.md"
        path.write_bytes(path.read_bytes().replace(b"authority receipt:", b"authority file:"))
        self.assertIn("LOG event", str(intake.validate_project(self.root)))

    def test_01_row_lost_remediation_and_accept_work_loss_lifecycle(self) -> None:
        # 1. Validator fails without recommending `source recover --confirm` when evidence is null.
        errs = intake.validate_project(self.root)
        self.assertTrue(any("ROW_LOST" in e and "accept-work-loss" in e for e in errs), errs)
        self.assertFalse(any("source recover --confirm" in e for e in errs), errs)

        # 2. `source recover` omits recovery_command for ROW_LOST and names accept_loss_commands.
        rc_rec, rec = _cli(self.root, "source", "recover")
        self.assertEqual(rc_rec, 0, rec)
        self.assertNotIn("recovery_command", rec)
        self.assertTrue(any("accept-work-loss" in c for c in rec.get("accept_loss_commands") or []), rec)

        board_before = (self.root / ".saipen" / "BOARD.md").read_bytes()

        # 3. Execute accept-work-loss via canonical CLI.
        rc, res = _cli(
            self.root,
            "source",
            "accept-work-loss",
            self.src1,
            "--work",
            "T-435",
            "--authority",
            self.auth_src,
            "--note",
            "ZAICODE F1 test",
        )
        self.assertEqual(rc, 0, res)
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(res.get("code"), intake.WORK_LOST_STATUS)
        self.assertTrue(res.get("accepted_loss"))
        self.assertEqual(res.get("history_lost_requirements"), 1)

        # 4. BOARD.md untouched (zero fabricated Work rows).
        self.assertEqual((self.root / ".saipen" / "BOARD.md").read_bytes(), board_before)

        # 5. Receipt body preserved verbatim in archive, detached from active.
        archived_body = self.root / intake.WORK_LOST_DIR / f"{self.src1}.md"
        self.assertTrue(archived_body.is_file())
        self.assertEqual(hashlib.sha256(archived_body.read_bytes()).hexdigest(), self.src1_sha)
        self.assertFalse((self.root / ".saipen" / "intake" / "active" / f"{self.src1}.md").exists())
        self.assertFalse((self.root / ".saipen" / "intake" / "active" / f"{self.src1}.meta.json").exists())

        # 6. Coverage marks open requirement HISTORY_LOST (non-PASS terminal).
        archived_cov = json.loads(
            (self.root / intake.WORK_LOST_DIR / f"{self.src1}.coverage.json").read_text(encoding="utf-8")
        )
        req_entry = archived_cov["requirements"][f"{self.src1}:R001"]
        self.assertEqual(req_entry["disposition"], intake.HISTORY_LOST_DISPOSITION)
        self.assertEqual(req_entry["terminal_class"], "non_pass_accepted_loss")

        # 7. validate_project is clean AND accepted_work_loss_markers surfaces visible marker.
        self.assertEqual(intake.validate_project(self.root), [])
        markers = intake.accepted_work_loss_markers(self.root)
        self.assertEqual(len(markers), 1, markers)
        self.assertEqual(markers[0]["receipt"], self.src1)
        self.assertEqual(markers[0]["lost_work"], "T-435")

        # 8. Canonical validate.py --gate core passes with visible accepted-work-loss marker.
        val = subprocess.run(
            [sys.executable, "-B", str(TOOLS / "validate.py"), "--project-root", str(self.root), "--gate", "core"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=hermetic_env(),
            timeout=120,
        )
        self.assertEqual(val.returncode, 0, val.stdout + val.stderr)
        self.assertIn("accepted-work-loss", val.stdout + val.stderr)
        self.assertIn("SOURCE_WORK_LOST", val.stdout + val.stderr)

        # 9. Repeat call is idempotent.
        rc_rep, rep = _cli(
            self.root,
            "source",
            "accept-work-loss",
            self.src1,
            "--work",
            "T-435",
            "--authority",
            self.auth_src,
        )
        self.assertEqual(rc_rep, 0, rep)
        self.assertEqual(rep.get("code"), "ALREADY_WORK_LOST")

    def test_02_negative_controls_authority_present_recoverable_mismatch_and_tamper(self) -> None:
        # 1. Missing authority refused.
        r_no_auth = operations.accept_source_work_loss(self.root, self.src1, "T-435", "tester")
        self.assertFalse(r_no_auth.ok)
        self.assertEqual(r_no_auth.code, "AUTHORITY_REQUIRED")

        # 2. Self-authority refused.
        r_self = operations.accept_source_work_loss(
            self.root, self.src1, "T-435", "tester", authority=self.src1
        )
        self.assertFalse(r_self.ok)
        self.assertEqual(r_self.code, "AUTHORITY_REQUIRED")

        # 3. Mismatched --work refused.
        r_mis = operations.accept_source_work_loss(
            self.root, self.src1, "T-999", "tester", authority=self.auth_src
        )
        self.assertFalse(r_mis.ok)
        self.assertEqual(r_mis.code, "WORK_LINK_MISMATCH")

        # 4. Recoverable pruned row (scrub evidence exists) refused and validator keeps recover hint.
        ev_dir = self.root / board_scrub.SCRUB_EVIDENCE_ROOT / "run-1"
        ev_dir.mkdir(parents=True, exist_ok=True)
        (ev_dir / "BOARD.md").write_text("- [x] T-435 [P1] Original row | verify: ok\n", encoding="utf-8")
        r_recov = operations.accept_source_work_loss(
            self.root, self.src1, "T-435", "tester", authority=self.auth_src
        )
        self.assertFalse(r_recov.ok)
        self.assertEqual(r_recov.code, "WORK_ROW_RECOVERABLE")
        errs_pruned = intake.validate_project(self.root)
        self.assertTrue(any("source recover --confirm" in e for e in errs_pruned), errs_pruned)
        (ev_dir / "BOARD.md").unlink()

        # 5. Live Work present on BOARD.md refused.
        rc_add, added = _cli(self.root, "ticket", "add", "P1", "Live ticket", "--verify", "ok")
        self.assertEqual(rc_add, 0, added)
        live_tid = str(added.get("ticket") or "T-1")
        meta_path = self.root / ".saipen" / "intake" / "active" / f"{self.src1}.meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["linked_work"] = live_tid
        meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
        r_live = operations.accept_source_work_loss(
            self.root, self.src1, live_tid, "tester", authority=self.auth_src
        )
        self.assertFalse(r_live.ok)
        self.assertEqual(r_live.code, "WORK_ROW_PRESENT")

        # Restore missing T-435, accept loss, then verify tamper detection.
        meta["linked_work"] = "T-435"
        meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
        r_ok = operations.accept_source_work_loss(
            self.root, self.src1, "T-435", "tester", authority=self.auth_src
        )
        self.assertTrue(r_ok.ok, r_ok)
        archived_body = self.root / intake.WORK_LOST_DIR / f"{self.src1}.md"
        archived_body.write_bytes(b"tampered bytes")
        tamper_errs = intake.validate_project(self.root)
        self.assertTrue(any("sha256 mismatch" in e for e in tamper_errs), tamper_errs)

    def test_03_f3_source_disp_lists_allowed_vocabulary_and_blocks_direct_history_lost(self) -> None:
        _, ref = intake.validate_disposition_request(self.src1, "R001", "X")
        self.assertIsNotNone(ref)
        self.assertIn("VERIFIED", ref["detail"])
        self.assertIn("REJECTED", ref["detail"])
        self.assertIn("UNKNOWN", ref["detail"])
        self.assertNotIn("HISTORY_LOST", ref["detail"])

        _, ref_hl = intake.validate_disposition_request(self.src1, "R001", "HISTORY_LOST")
        self.assertIsNotNone(ref_hl)
        self.assertIn("accept-work-loss", ref_hl["detail"])

    def _snapshot_saipen(self) -> dict[str, str]:
        base = self.root / ".saipen"
        snap: dict[str, str] = {}
        for p in sorted(base.rglob("*")):
            if p.is_file():
                snap[p.relative_to(base).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
        return snap

    def test_04_a1_malformed_coverage_refuses_and_preserves_bytes(self) -> None:
        cov_path = self.root / ".saipen" / "intake" / "coverage" / f"{self.src1}.json"
        corrupt_bytes = b"{not valid json"
        cov_path.write_bytes(corrupt_bytes)
        before = self._snapshot_saipen()

        res = operations.accept_source_work_loss(
            self.root, self.src1, "T-435", "tester", authority=self.auth_src
        )
        self.assertFalse(res.ok, res)
        self.assertEqual(res.code, "SOURCE_CORRUPTION")
        self.assertEqual(cov_path.read_bytes(), corrupt_bytes)
        self.assertEqual(self._snapshot_saipen(), before)

    def test_05_a1_invalid_requirement_entry_and_schema_refuse_zero_writes(self) -> None:
        cov_path = self.root / ".saipen" / "intake" / "coverage" / f"{self.src1}.json"
        orig_bytes = cov_path.read_bytes()

        # 1. Invalid requirement entry (non-object value).
        bad_entry = {"schema_version": 1, "requirements": {f"{self.src1}:R001": "not-a-dict"}}
        bad_entry_bytes = (json.dumps(bad_entry, indent=2) + "\n").encode("utf-8")
        cov_path.write_bytes(bad_entry_bytes)
        before = self._snapshot_saipen()
        r1 = operations.accept_source_work_loss(
            self.root, self.src1, "T-435", "tester", authority=self.auth_src
        )
        self.assertFalse(r1.ok, r1)
        self.assertEqual(r1.code, "SOURCE_CORRUPTION")
        self.assertEqual(cov_path.read_bytes(), bad_entry_bytes)
        self.assertEqual(self._snapshot_saipen(), before)

        # 2. Invalid schema_version.
        bad_schema = json.loads(orig_bytes.decode("utf-8"))
        bad_schema["schema_version"] = 99
        cov_path.write_bytes((json.dumps(bad_schema, indent=2) + "\n").encode("utf-8"))
        before = self._snapshot_saipen()
        r2 = operations.accept_source_work_loss(
            self.root, self.src1, "T-435", "tester", authority=self.auth_src
        )
        self.assertFalse(r2.ok, r2)
        self.assertEqual(r2.code, "SOURCE_CORRUPTION")
        self.assertEqual(self._snapshot_saipen(), before)

        # 3. Invalid coverage identity (wrong receipt_id).
        bad_id = json.loads(orig_bytes.decode("utf-8"))
        bad_id["receipt_id"] = "SRC-999"
        cov_path.write_bytes((json.dumps(bad_id, indent=2) + "\n").encode("utf-8"))
        before = self._snapshot_saipen()
        r3 = operations.accept_source_work_loss(
            self.root, self.src1, "T-435", "tester", authority=self.auth_src
        )
        self.assertFalse(r3.ok, r3)
        self.assertEqual(r3.code, "SOURCE_CORRUPTION")
        self.assertEqual(self._snapshot_saipen(), before)

        # 4. Contract/coverage mismatch (extra or altered clause).
        mismatch = json.loads(orig_bytes.decode("utf-8"))
        mismatch["requirements"][f"{self.src1}:R001"]["text"] = "Drifted text not in contract"
        cov_path.write_bytes((json.dumps(mismatch, indent=2) + "\n").encode("utf-8"))
        before = self._snapshot_saipen()
        r4 = operations.accept_source_work_loss(
            self.root, self.src1, "T-435", "tester", authority=self.auth_src
        )
        self.assertFalse(r4.ok, r4)
        self.assertEqual(r4.code, "CONTRACT_DRIFT")
        self.assertEqual(self._snapshot_saipen(), before)

    def test_06_a2_missing_mandatory_coverage_and_explicit_unrecoverable_recovery(self) -> None:
        cov_path = self.root / ".saipen" / "intake" / "coverage" / f"{self.src1}.json"
        cov_path.unlink()
        before = self._snapshot_saipen()

        # Default call MUST refuse fail-closed (never silently report history_lost_requirements=0).
        r_missing = operations.accept_source_work_loss(
            self.root, self.src1, "T-435", "tester", authority=self.auth_src
        )
        self.assertFalse(r_missing.ok, r_missing)
        self.assertEqual(r_missing.code, "STORAGE_ARTIFACT_MISSING")
        self.assertEqual(self._snapshot_saipen(), before)

        # Explicit coverage_unrecoverable WITHOUT separate coverage-loss authority MUST refuse.
        r_no_cov_auth = operations.accept_source_work_loss(
            self.root,
            self.src1,
            "T-435",
            "tester",
            authority=self.auth_src,
            coverage_unrecoverable=True,
        )
        self.assertFalse(r_no_cov_auth.ok, r_no_cov_auth)
        self.assertEqual(r_no_cov_auth.code, "AUTHORITY_REQUIRED")
        self.assertEqual(self._snapshot_saipen(), before)

        # Explicit separately authorized coverage-unrecoverable recovery succeeds honestly,
        # never conflating unknown requirement count with zero.
        c3 = intake.capture(
            self.root, "Operator coverage-loss authority: original coverage artifact unrecoverable."
        )
        self.assertTrue(c3.get("ok"), c3)
        cov_auth = str(c3["receipt"])
        rc, res = _cli(
            self.root,
            "source",
            "accept-work-loss",
            self.src1,
            "--work",
            "T-435",
            "--authority",
            self.auth_src,
            "--coverage-unrecoverable",
            "--coverage-loss-authority",
            cov_auth,
            "--coverage-loss-evidence",
            "disk sector lost; backups verified absent",
        )
        self.assertEqual(rc, 0, res)
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(res.get("coverage_state"), intake.COVERAGE_STATE_UNRECOVERABLE)
        self.assertFalse(res.get("requirement_count_known"))
        self.assertIsNone(res.get("history_lost_requirements"))
        self.assertEqual(intake.validate_project(self.root), [])
        path = self.root / ".saipen/LOG.md"
        path.write_bytes(path.read_bytes().replace(b"coverage_loss_authority receipt:",
                                                   b"coverage_loss_authority file:"))
        self.assertIn("LOG event", str(intake.validate_project(self.root)))

    def test_07_a3_archived_coverage_metadata_tombstone_drift_and_terminal_preservation(self) -> None:
        # Seed a second requirement that is genuinely terminal (VERIFIED), keeping R001 open.
        add2 = intake.add_requirement(
            self.root, self.src1, rid="R002", text="Already verified requirement stays verified"
        )
        self.assertTrue(add2.get("ok"), add2)
        disp2 = intake.set_disposition(
            self.root,
            self.src1,
            f"{self.src1}:R002",
            "VERIFIED",
            evidence="E-1",
            verification="unit test verified fixture",
        )
        self.assertTrue(disp2.get("ok"), disp2)

        orig_cov_bytes = (
            self.root / ".saipen" / "intake" / "coverage" / f"{self.src1}.json"
        ).read_bytes()

        res = operations.accept_source_work_loss(
            self.root, self.src1, "T-435", "tester", authority=self.auth_src
        )
        self.assertTrue(res.ok, res)
        self.assertEqual(res.data["history_lost_requirements"], 1)
        self.assertEqual(intake.validate_project(self.root), [])

        # Original pre-loss coverage preserved verbatim.
        orig_arch = self.root / intake.WORK_LOST_DIR / f"{self.src1}.coverage.original.json"
        self.assertTrue(orig_arch.is_file())
        self.assertEqual(orig_arch.read_bytes(), orig_cov_bytes)

        # R001 became HISTORY_LOST; R002 preserved genuine VERIFIED.
        cov_arch = self.root / intake.WORK_LOST_DIR / f"{self.src1}.coverage.json"
        cov_doc = json.loads(cov_arch.read_text(encoding="utf-8"))
        self.assertEqual(cov_doc["requirements"][f"{self.src1}:R001"]["disposition"], "HISTORY_LOST")
        self.assertEqual(cov_doc["requirements"][f"{self.src1}:R002"]["disposition"], "VERIFIED")

        # 1. Tamper archived coverage: change R001 from HISTORY_LOST -> VERIFIED.
        cov_backup = cov_arch.read_bytes()
        tampered_cov = json.loads(cov_backup.decode("utf-8"))
        tampered_cov["requirements"][f"{self.src1}:R001"]["disposition"] = "VERIFIED"
        cov_arch.write_text(json.dumps(tampered_cov, indent=2) + "\n", encoding="utf-8")
        errs_cov = intake.validate_project(self.root)
        self.assertTrue(errs_cov, "archived coverage tamper must fail validation")
        val_cov = subprocess.run(
            [sys.executable, "-B", str(TOOLS / "validate.py"), "--project-root", str(self.root), "--gate", "core"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=hermetic_env(),
            timeout=120,
        )
        self.assertNotEqual(val_cov.returncode, 0, val_cov.stdout + val_cov.stderr)
        cov_arch.write_bytes(cov_backup)
        self.assertEqual(intake.validate_project(self.root), [])

        # 2. Tamper archived metadata.
        meta_arch = self.root / intake.WORK_LOST_DIR / f"{self.src1}.meta.json"
        meta_backup = meta_arch.read_bytes()
        tampered_meta = json.loads(meta_backup.decode("utf-8"))
        tampered_meta["work_loss"]["note"] = "forged note"
        meta_arch.write_text(json.dumps(tampered_meta, indent=2) + "\n", encoding="utf-8")
        errs_meta = intake.validate_project(self.root)
        self.assertTrue(errs_meta, "archived metadata tamper must fail validation")
        meta_arch.write_bytes(meta_backup)
        self.assertEqual(intake.validate_project(self.root), [])

        # 3. Tamper tombstone history_lost_requirements count in both tombstone & index.
        tomb_path = self.root / ".saipen" / "intake" / "tombstones" / f"{self.src1}.json"
        idx_path = self.root / ".saipen" / "intake" / "index.json"
        tomb_backup = tomb_path.read_bytes()
        idx_backup = idx_path.read_bytes()
        tampered_tomb = json.loads(tomb_backup.decode("utf-8"))
        tampered_tomb["history_lost_requirements"] = 0
        tomb_path.write_text(json.dumps(tampered_tomb, indent=2) + "\n", encoding="utf-8")
        tampered_idx = json.loads(idx_backup.decode("utf-8"))
        tampered_idx["tombstones"][self.src1] = tampered_tomb
        idx_path.write_text(json.dumps(tampered_idx, indent=2) + "\n", encoding="utf-8")
        errs_cnt = intake.validate_project(self.root)
        self.assertTrue(errs_cnt, "tombstone count mismatch must fail validation")
        tomb_path.write_bytes(tomb_backup)
        idx_path.write_bytes(idx_backup)
        self.assertEqual(intake.validate_project(self.root), [])

    def test_08_a2_legitimately_empty_inventory_and_idempotent_replay(self) -> None:
        c_empty = intake.capture(self.root, "Captured receipt with genuinely zero derived clauses.")
        self.assertTrue(c_empty.get("ok"), c_empty)
        empty_src = str(c_empty["receipt"])
        meta_path = self.root / ".saipen" / "intake" / "active" / f"{empty_src}.meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["linked_work"] = "T-501"
        meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")

        res = operations.accept_source_work_loss(
            self.root, empty_src, "T-501", "tester", authority=self.auth_src
        )
        self.assertTrue(res.ok, res)
        self.assertEqual(res.code, intake.WORK_LOST_STATUS)
        self.assertEqual(res.data["coverage_state"], intake.COVERAGE_STATE_EMPTY)
        self.assertTrue(res.data["requirement_count_known"])
        self.assertEqual(res.data["history_lost_requirements"], 0)
        errs = intake.validate_project(self.root)
        self.assertFalse(any(empty_src in e for e in errs), errs)

        r1 = operations.accept_source_work_loss(
            self.root, self.src1, "T-435", "tester", authority=self.auth_src
        )
        self.assertTrue(r1.ok, r1)
        self.assertEqual(intake.validate_project(self.root), [])

        rep = operations.accept_source_work_loss(
            self.root, empty_src, "T-501", "tester", authority=self.auth_src
        )
        self.assertTrue(rep.ok, rep)
        self.assertEqual(rep.code, "ALREADY_WORK_LOST")

    def test_09_a5_interrupted_journal_recovery_completes_atomically(self) -> None:
        env = hermetic_env()
        env["NITRO_CRASH_AFTER_DELETE_FILE"] = "1"
        crashed = subprocess.run(
            [
                sys.executable,
                "-B",
                str(TOOLS / "saipen.py"),
                "--project-root",
                str(self.root),
                "source",
                "accept-work-loss",
                self.src1,
                "--work",
                "T-435",
                "--authority",
                self.auth_src,
                "--json",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=120,
        )
        self.assertNotEqual(crashed.returncode, 0, crashed.stdout + crashed.stderr)

        rc_rec, rec = _cli(self.root, "recover")
        self.assertEqual(rc_rec, 0, rec)
        self.assertTrue(rec.get("ok"), rec)
        self.assertEqual(intake.validate_project(self.root), [])

        rc_rep, rep = _cli(
            self.root,
            "source",
            "accept-work-loss",
            self.src1,
            "--work",
            "T-435",
            "--authority",
            self.auth_src,
        )
        self.assertEqual(rc_rep, 0, rep)
        self.assertEqual(rep.get("code"), "ALREADY_WORK_LOST")

    def test_10_a4_adjacent_mark_body_lost_refuses_malformed_coverage_zero_writes(self) -> None:
        (self.root / ".saipen" / "intake" / "active" / f"{self.src1}.md").unlink()
        cov_path = self.root / ".saipen" / "intake" / "coverage" / f"{self.src1}.json"
        corrupt_bytes = b"{broken coverage json"
        cov_path.write_bytes(corrupt_bytes)
        before = self._snapshot_saipen()

        res = operations.mark_source_body_lost(
            self.root,
            self.src1,
            "tester",
            authority=self.auth_src,
            evidence="exhausted disk search",
        )
        self.assertFalse(res.ok, res)
        self.assertEqual(res.code, "SOURCE_CORRUPTION")
        self.assertEqual(cov_path.read_bytes(), corrupt_bytes)
        self.assertEqual(self._snapshot_saipen(), before)

    def test_11_src501_f2_goal_authority_configured_vs_effective_projection(self) -> None:
        from unittest import mock
        from saipen_engine import goal_authority

        state = {
            "execution_intent": "goal",
            "continuation_authority": "operator_required",
            "authority_source": "E-1",
            "authority_until": "budget",
            "safety_valve_mode": "hard_wait",
        }
        with mock.patch.dict("os.environ", {goal_authority.ENV_TOGGLE: "off"}):
            desc = goal_authority.describe(self.root, state)
        self.assertEqual(desc["configured"]["continuation_authority"], "operator_required")
        self.assertEqual(desc["configured"]["safety_valve_mode"], "hard_wait")
        self.assertFalse(desc["effective"]["budget_enabled"])
        self.assertEqual(desc["effective"]["continuation_authority"], "unbounded_budget_off")
        self.assertEqual(desc["effective"]["safety_valve_mode"], "off")
        self.assertFalse(desc["effective"]["hard_wait_active"])
        self.assertIn("budget valve is off", desc["detail"])
        self.assertIn("hard_wait is inactive", desc["detail"])

    def test_12_src501_f4_start_does_not_call_active_work_unrelated_and_names_bind_verb(self) -> None:
        # Close SRC-1 first so start isn't blocked by ROW_LOST validation, create and claim T-1.
        r_ok = operations.accept_source_work_loss(
            self.root, self.src1, "T-435", "tester", authority=self.auth_src
        )
        self.assertTrue(r_ok.ok, r_ok)
        rc_add, added = _cli(self.root, "ticket", "add", "P1", "Active release work", "--verify", "ok")
        self.assertEqual(rc_add, 0, added)
        tid = str(added.get("ticket") or "T-1")
        rc_claim, claimed = _cli(self.root, "claim", tid, "--explicit")
        self.assertEqual(rc_claim, 0, claimed)

        # Submit a successor handoff through canonical `saipen start` without preemption authority.
        rc_st, res = _cli(
            self.root,
            "start",
            f"Continue {tid} release convergence with updated verification notes",
        )
        self.assertEqual(rc_st, 0, res)
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(res.get("code"), "USER_REQUEST_RECORDED")
        self.assertNotIn("unrelated", str(res.get("detail") or "").lower())
        self.assertIn("saipen source link", str(res.get("detail") or ""))
        self.assertTrue(str(res.get("bind_to_active_command") or "").startswith("saipen source link "))

    def test_13_src501_f5_status_reports_unclaimed_dirty_paths_in_workspace_and_nested_repo(self) -> None:
        from saipen_engine.convergence import unclaimed_dirty_paths

        # Initialize git in workspace (commit all initial scaffold files) AND a nested product repo.
        git_env = {
            **hermetic_env(),
            "GIT_AUTHOR_NAME": "tester",
            "GIT_AUTHOR_EMAIL": "tester@example.invalid",
            "GIT_COMMITTER_NAME": "tester",
            "GIT_COMMITTER_EMAIL": "tester@example.invalid",
        }
        subprocess.run(["git", "init", "-q"], cwd=self.root, env=git_env, check=True)
        (self.root / "app.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=self.root, env=git_env, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=self.root, env=git_env, check=True)

        nested = self.root / "product"
        nested.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=nested, env=git_env, check=True)
        (nested / "lib.py").write_text("y = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "lib.py"], cwd=nested, env=git_env, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=nested, env=git_env, check=True)

        # Clean repos -> no unclaimed dirty paths.
        self.assertEqual(unclaimed_dirty_paths(self.root), [])

        # Dirty both workspace and nested product repo outside SAIPEN.
        (self.root / "untracked_outside.py").write_text("dirty\n", encoding="utf-8")
        (nested / "lib.py").write_text("y = 2\n", encoding="utf-8")
        found = unclaimed_dirty_paths(self.root)
        by_repo = {item["repo"]: item["paths"] for item in found}
        self.assertIn("untracked_outside.py", by_repo.get(".", []))
        self.assertIn("lib.py", by_repo.get("product", []))

        rc_st, st = _cli(self.root, "status")
        self.assertEqual(rc_st, 0, st)
        st_by_repo = {item["repo"]: item["paths"] for item in (st.get("unclaimed_dirty_paths") or [])}
        self.assertIn("untracked_outside.py", st_by_repo.get(".", []))
        self.assertIn("lib.py", st_by_repo.get("product", []))

    def test_14_src501_f6_findings_json_exposes_warnings_by_category(self) -> None:
        # Close SRC-1 so core gate passes and emits findings-json with warnings_by_category.
        r_ok = operations.accept_source_work_loss(
            self.root, self.src1, "T-435", "tester", authority=self.auth_src
        )
        self.assertTrue(r_ok.ok, r_ok)
        findings_out = self.root / "_findings.json"
        val = subprocess.run(
            [
                sys.executable,
                "-B",
                str(TOOLS / "validate.py"),
                "--project-root",
                str(self.root),
                "--gate",
                "core",
                "--findings-json",
                str(findings_out),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=hermetic_env(),
            timeout=120,
        )
        self.assertEqual(val.returncode, 0, val.stdout + val.stderr)
        doc = json.loads(findings_out.read_text(encoding="utf-8"))
        self.assertIsInstance(doc.get("warnings_by_category"), dict)
        self.assertGreaterEqual(doc["warnings_by_category"].get("accepted-work-loss", 0), 1)


if __name__ == "__main__":
    unittest.main()
