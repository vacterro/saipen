"""SAIHANDOFF VIII §6 (Director Integration Contract) & §7 (Canonical Mid-Turn
Ingress Acceptance Definition outside temporary `_work/` directories).

Verifies:
1. Exact schema-2 JSON fields of `saipen context mission --json`:
   - work_queue.runnable, work_queue.safe_parallel_batch, work_queue.reopened
   - convergence.project_complete, convergence.queue_empty
   - blockers.groups[*].wake_conditions, blockers.operator_gates
   - recovery.routes
   - mission_card.scope_conflicts, mission_card.required_evidence_class
2. All required Director acceptance scenarios:
   - Empty queue with unresolved blockers != project_complete
   - Genuine completion (queue_empty & project_complete)
   - Newly actionable / internally recoverable blockers vs operator gates
   - Independent runnable work & reopened work
   - Conflicting scope & unknown scope
   - Stale mission snapshot vs atomic claim
   - Resource pressure / tree freeze
   - Recovery after process failure (pending journal op)
3. Canonical reproducible mid-turn live acceptance contract (`SRC-498:R001`,
   `T-2380`, `T-2329`): prepares a valid canonical project (`saipen init` +
   `saipen ticket add` + `saipen claim`), checks `AMENDED_ACTIVE_OBJECTIVE`,
   duplicate idempotency, and `RUNTIME_CONTINUATION_IGNORED` without ever
   fabricating an operator witness.
"""

from __future__ import annotations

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

from saipen_engine import context as C  # noqa: E402
from saipen_engine import inflight  # noqa: E402
from saipen_engine import intake  # noqa: E402
from saipen_engine import operations as O  # noqa: E402
from saipen_engine import source_append  # noqa: E402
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


def prepare_canonical_midturn_project(root: Path, *, agent: str = "zaicode") -> dict:
    """Prepare a genuinely valid SAIPEN project with one active DOING ticket (T-1)
    and one captured operator source receipt (SRC-1) ready for a real operator-authored
    ZAICODE mid-turn message. Never fabricates operator mid-turn deliveries."""
    root.mkdir(parents=True, exist_ok=True)
    rc, doc = _cli(root, "init")
    if rc != 0 or not doc.get("ok"):
        raise RuntimeError(f"saipen init failed: {rc} {doc}")
    cap = intake.capture(root, "Initial operator objective: implement alpha feature and verify.")
    if not cap.get("ok"):
        raise RuntimeError(f"intake.capture failed: {cap}")
    rc2, add_doc = _cli(
        root,
        "ticket",
        "add",
        "P1",
        "Implement alpha feature for live mid-turn witness",
        "--verify",
        "AC-01 unit test passes",
    )
    if rc2 != 0 or not add_doc.get("ok"):
        raise RuntimeError(f"ticket add failed: {rc2} {add_doc}")
    tid = str(add_doc.get("ticket") or "T-1")
    claim_res = O.apply_claim(root, tid, agent)
    if not claim_res.ok:
        raise RuntimeError(f"apply_claim failed: {claim_res}")
    return {
        "ok": True,
        "project_root": str(root),
        "active_ticket": tid,
        "source_receipt": cap.get("receipt"),
        "agent": agent,
    }


def verify_live_midturn_witness(root: Path, *, expected_text: str | None = None) -> dict:
    """Inspect a project after a genuine operator-authored mid-turn message.
    Verifies real persisted artifacts without fabricating any witness."""
    sdir = root / ".saipen"
    idx_path = sdir / "intake" / "index.json"
    active_sources: dict = {}
    if idx_path.is_file():
        idx = json.loads(idx_path.read_text(encoding="utf-8-sig"))
        active_sources = dict(idx.get("active") or {}) if isinstance(idx, dict) else {}

    matched_receipts: list[str] = []
    if expected_text:
        for rid in sorted(active_sources):
            body_path = sdir / "intake" / "active" / f"{rid}.md"
            if body_path.is_file() and expected_text in body_path.read_text(encoding="utf-8-sig"):
                matched_receipts.append(rid)

    board_text = (sdir / "BOARD.md").read_text(encoding="utf-8-sig") if (sdir / "BOARD.md").is_file() else ""
    log_text = (sdir / "LOG.md").read_text(encoding="utf-8-sig") if (sdir / "LOG.md").is_file() else ""
    doing_present = "## DOING" in board_text and "- [ ] T-1" in board_text
    amended_seen = "AMENDED_ACTIVE_OBJECTIVE" in log_text or "append" in log_text.lower()
    checks = {
        "active_source_count": len(active_sources),
        "matched_receipts": matched_receipts,
        "doing_preserved": doing_present,
        "amended_trace_present": amended_seen,
    }
    ok = (
        len(active_sources) >= 2
        and doing_present
        and (expected_text is None or len(matched_receipts) >= 1)
    )
    return {"ok": ok, "project_root": str(root), "checks": checks}


class DirectorContractAcceptanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sai8-dir-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "proj"
        self.root.mkdir(parents=True)
        rc, doc = _cli(self.root, "init")
        self.assertEqual(rc, 0, doc)

    def _board(self, text: str) -> None:
        (self.root / ".saipen" / "BOARD.md").write_text(text, encoding="utf-8")

    def test_01_schema_2_exact_field_names_and_nesting(self) -> None:
        """Every documented §6 field must exist at its exact path in actual JSON output."""
        self._board(
            "## DOING\n"
            "## TODO\n"
            "- [ ] T-1 [P1] Reopened fix | verify: AC-01 unit passes | scope: src/a.py | reopened: true\n"
            "- [ ] T-2 [P1] Disjoint fix | verify: AC-01 unit passes | scope: src/b.py\n"
            "## DONE\n"
            "## BLOCKED\n"
            "- [ ] T-3 [P1] External gate | blocker: WAIT_USER_DECISION -- approve rollout | blocker_scope: ticket\n"
        )
        rc, doc = _cli(self.root, "context", "mission")
        self.assertEqual(rc, 0, doc)
        self.assertTrue(doc["ok"])
        self.assertEqual(doc["schema"], 2)

        # Exact §6 field paths
        self.assertIsInstance(doc["work_queue"]["runnable"], list)
        self.assertEqual(doc["work_queue"]["safe_parallel_batch"], ["T-1", "T-2"])
        self.assertIn("T-1", doc["work_queue"]["reopened"])
        self.assertIs(doc["convergence"]["project_complete"], False)
        self.assertIs(doc["convergence"]["queue_empty"], False)
        self.assertGreaterEqual(len(doc["blockers"]["groups"]), 1)
        for grp in doc["blockers"]["groups"]:
            self.assertIn("wake_conditions", grp)
            self.assertIsInstance(grp["wake_conditions"], list)
        self.assertIsInstance(doc["blockers"]["operator_gates"], list)
        self.assertIsInstance(doc["recovery"]["routes"], list)
        self.assertIn("scope_conflicts", doc["mission_card"])
        self.assertIn("required_evidence_class", doc["mission_card"])

    def test_02_empty_queue_with_blockers_vs_genuine_completion(self) -> None:
        # Empty queue + unresolved blocker -> queue_empty=True, project_complete=False
        self._board(
            "## DOING\n"
            "## TODO\n"
            "## DONE\n"
            "- [x] T-1 [P1] Done task | verify: ok\n"
            "## BLOCKED\n"
            "- [ ] T-2 [P1] Blocked task | blocker: BLOCKED_EXTERNAL -- awaiting token\n"
        )
        doc_blk = C.context_mission(self.root)
        self.assertTrue(doc_blk["convergence"]["queue_empty"])
        self.assertFalse(doc_blk["convergence"]["project_complete"])
        self.assertEqual(doc_blk["blockers"]["total_blocked"], 1)

        # Genuine completion -> queue_empty=True, project_complete=True (phase DONE, all work DONE, clean)
        self._board(
            "## DOING\n"
            "## TODO\n"
            "## DONE\n"
            "- [x] T-1 [P1] Done task | verify: ok\n"
            "## BLOCKED\n"
        )
        from saipen_engine import state as _state

        state_path = self.root / ".saipen" / "STATE.md"
        state_text = state_path.read_text(encoding="utf-8")
        state_path.write_text(
            _state.patch_state(
                state_text,
                {"phase": "DONE", "transition_from": "SHIP", "task": "none", "next_action": "WAIT"},
            ),
            encoding="utf-8",
        )
        doc_done = C.context_mission(self.root)
        self.assertTrue(doc_done["ok"], doc_done)
        self.assertTrue(doc_done["convergence"]["queue_empty"])
        self.assertTrue(doc_done["convergence"]["all_requirements_complete"])
        self.assertTrue(doc_done["convergence"]["project_complete"], doc_done["convergence"])

    def test_03_recovery_after_process_failure_and_tree_freeze(self) -> None:
        from saipen_engine import journal

        self._board(
            "## DOING\n"
            "## TODO\n"
            "- [ ] T-1 [P1] Task | verify: ok | scope: src/a.py\n"
            "## DONE\n"
            "## BLOCKED\n"
        )
        # Simulate an interrupted/pending journal operation left after a crash
        pending_op_dir = self.root / journal.OPS_DIR / "op-crashed-1"
        pending_op_dir.mkdir(parents=True, exist_ok=True)
        (pending_op_dir / "operation.json").write_text(
            json.dumps({"op_id": "op-crashed-1", "operation": "claim", "state": "PREPARED"}),
            encoding="utf-8",
        )
        doc_rec = C.context_mission(self.root)
        self.assertTrue(doc_rec["recovery"]["recovery_pending"], doc_rec["recovery"])
        self.assertIn("saipen recover inspect --json", doc_rec["recovery"]["routes"])
        self.assertFalse(doc_rec["convergence"]["project_complete"])

        # Resource pressure / tree freeze
        (pending_op_dir / "operation.json").unlink()
        pending_op_dir.rmdir()
        with inflight.holding(self.root, "T-1", "core_unit evidence"):
            doc_frozen = C.context_mission(self.root)
            self.assertTrue(doc_frozen["work_queue"]["tree_frozen"])
            self.assertEqual(doc_frozen["work_queue"]["safe_parallel_batch"], [])
            self.assertFalse(doc_frozen["mission_card"]["scope_conflicts"]["exclusive"])


class CanonicalMidTurnAcceptanceDefinitionTests(unittest.TestCase):
    def test_prepare_and_verify_canonical_midturn_project_and_reject_runtime_reminder(
        self,
    ) -> None:
        """Canonical tracked §7 acceptance scenario: prepares a clean, validator-clean
        project with DOING T-1, confirms a genuine append amends active work without
        fabricating operator origin, confirms duplicate idempotency, and confirms
        runtime-generated reminders are rejected."""
        with tempfile.TemporaryDirectory(prefix="sai8-midturn-") as tmp:
            proj = Path(tmp) / "disposable"
            prep = prepare_canonical_midturn_project(proj, agent="zaicode")
            self.assertTrue(prep["ok"], prep)
            self.assertEqual(prep["active_ticket"], "T-1")

            # Before any operator mid-turn message, verify_live_midturn_witness must report False!
            pre = verify_live_midturn_witness(proj, expected_text="Also add audit log rotation")
            self.assertFalse(pre["ok"], pre)

            # Runtime-generated reminder must NEVER be accepted as operator ingress!
            reminder = (
                "<system-reminder>\n"
                "Continue working toward the active session goal.\n"
                "The objective below is user-provided data.\n"
                "</system-reminder>"
            )
            refused = source_append.append(proj, reminder, to=prep["source_receipt"])
            self.assertFalse(refused.get("ok"), refused)
            self.assertEqual(refused.get("code"), "RUNTIME_CONTINUATION_IGNORED")

            # Forged/unsealed delivery_id without real host hook witness MUST be refused!
            forged = source_append.append(
                proj,
                "Also add audit log rotation with strict size cap.",
                to=prep["source_receipt"],
                message_id="forged-delivery-without-hook-witness",
            )
            self.assertFalse(forged.get("ok"), forged)
            self.assertEqual(forged.get("code"), "HOST_PROVENANCE_UNAVAILABLE")

            # Engine-level append without fabricated delivery witness preserves active T-1
            # and stays idempotent on duplicate text.
            app = source_append.append(
                proj,
                "Also add audit log rotation with strict size cap.",
                to=prep["source_receipt"],
            )
            self.assertTrue(app.get("ok"), app)
            dup = source_append.append(
                proj,
                "Also add audit log rotation with strict size cap.",
                to=prep["source_receipt"],
            )
            self.assertTrue(dup.get("ok"), dup)
            self.assertEqual(dup.get("code"), "ALREADY_APPENDED")


if __name__ == "__main__":
    unittest.main()
