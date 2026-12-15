"""T-2199: `intake.link_work_to` journals BOARD + meta + index atomically under
writer lock + CAS, and `saipen source link --dry-run` validates through the
same CORE-002 planner.

Proves:
  1. `link_work_to` commits `.saipen/BOARD.md`, `.saipen/intake/active/<SRC>.meta.json`,
     and `.saipen/intake/index.json` together through `OperationPlan`/`apply_plan`,
     recording a settled `COMMITTED` journal operation (`source-link-<16hex>`).
  2. Concurrent mutation of `.saipen/BOARD.md` between PLAN and APPLY refuses
     with `STALE_STATE` and overwrites zero bytes across BOARD, meta, and index.
  3. A simulated mid-commit crash after `BOARD.md` landed but before `meta.json`
     and `index.json` were updated is converged atomically by `journal.recover`
     so all three canonical authorities agree (zero split-brain).
  4. `saipen source link --dry-run` refuses unknown/invalid Work IDs with zero
     writes, returns concrete planned `targets` for unlinked work, and reports
     `would_add: False` with `targets: []` for already-linked work.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
SAIPEN_PY = TOOLS / "saipen.py"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import intake, journal, plan as plan_mod  # noqa: E402
from saipen_engine.board import parse_board  # noqa: E402
from saipen_engine.journal import ensure_project_lineage  # noqa: E402
from saipen_engine.lock import project_writer_lock  # noqa: E402
from saipen_engine.operations import ticket_add  # noqa: E402
from test_fixture_support import CURRENT_STYLE_CONTRACT  # noqa: E402
from test_hermetic_env import force_rmtree, isolate_host_session  # noqa: E402


def setUpModule() -> None:
    isolate_host_session()


BODY = (
    "# User request\n\n"
    "priority: P1\n"
    "verify: multi-work link is journaled atomically\n\n"
    "## Request\n\n"
    "one mission linked to multiple work items\n"
)


def _cli(project: Path, *args: str) -> tuple[int, dict]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("SAIPEN")}
    env["PYTHONUTF8"] = "1"
    proc = subprocess.run(
        [sys.executable, "-B", str(SAIPEN_PY), *args, "--project-root", str(project), "--json"],
        cwd=str(project),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    payload = (
        json.loads(proc.stdout)
        if proc.stdout.strip().startswith("{")
        else {"raw": proc.stdout + proc.stderr}
    )
    return proc.returncode, payload


class LinkJournalParityTests(unittest.TestCase):
    def make_project(self) -> Path:
        base = Path(tempfile.mkdtemp(prefix="saipen-t2199-link-"))
        self.addCleanup(force_rmtree, base)
        project = base / "project"
        (project / ".saipen").mkdir(parents=True)
        now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        (project / ".saipen" / "STATE.md").write_text(
            "---\n"
            "phase: DONE\n"
            "task: none\n"
            'next_action: "saipen continue"\n'
            'blocker: ""\n'
            "transition_from: SHIP\n"
            "saipen_version: 8\n"
            "schema_version: 3\n"
            "last_event: 1\n"
            f"style_contract: {CURRENT_STYLE_CONTRACT}\n"
            f'saipen_home: "{str(ROOT).replace(chr(92), chr(92) * 2)}"\n'
            'agent: "tester"\n'
            "requires:\n  - filesystem\n  - python\n"
            "mode: full\n"
            f'updated: "{now}"\n'
            "---\n",
            encoding="utf-8",
        )
        (project / ".saipen" / "BOARD.md").write_text(
            "## DOING\n## TODO\n## DONE\n## BLOCKED\n", encoding="utf-8"
        )
        (project / ".saipen" / "LOG.md").write_text(
            "- 21.09.26 00:00 [E-001] [agent: tester] DEC: fixture\n",
            encoding="utf-8",
        )
        (project / "VERSION").write_text("8.0.1\n", encoding="utf-8")
        ensure_project_lineage(project)
        return project

    def add(self, project: Path, description: str) -> str:
        res = ticket_add(
            project, "tester", "P1", description, [], "verified by focused suite"
        )
        self.assertTrue(res.ok, res.to_dict())
        return res.data["ticket"]

    def capture(self, project: Path, work: str) -> str:
        cap = intake.capture(project, BODY, source_kind="user_instruction", work=work)
        self.assertTrue(cap.get("ok"), cap)
        return cap["receipt"]

    def test_link_work_to_commits_atomic_settled_journal_for_board_meta_and_index(self) -> None:
        project = self.make_project()
        a = self.add(project, "primary work")
        b = self.add(project, "secondary work")
        receipt = self.capture(project, a)

        res = intake.link_work_to(project, receipt, b)
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(res.get("code"), "SOURCE_LINKED")
        op_id = res.get("op_id")
        self.assertIsInstance(op_id, str)
        self.assertTrue(op_id.startswith("source-link-"), op_id)
        self.assertEqual(journal.validate_op_id(op_id), op_id)

        settled = project / ".saipen" / "recovery" / "settled" / op_id / "operation.json"
        self.assertTrue(settled.is_file(), f"missing settled journal record {settled}")
        rec = json.loads(settled.read_text(encoding="utf-8"))
        self.assertEqual(rec["status"], "COMMITTED")
        self.assertEqual(rec["operation"], "source.link")
        targets = {t["path"]: t for t in rec["targets"]}
        board_rel = ".saipen/BOARD.md"
        meta_rel = f".saipen/intake/active/{receipt}.meta.json"
        index_rel = ".saipen/intake/index.json"
        for rel in (board_rel, meta_rel, index_rel):
            self.assertIn(rel, targets)
            self.assertEqual(targets[rel]["after_hash"], journal.hash_bytes((project / rel).read_bytes()))
        rows = parse_board((project / board_rel).read_text(encoding="utf-8"))
        self.assertIn(receipt, rows["tickets"][b]["fields"]["source_receipts"])

    def test_link_cas_refuses_concurrent_board_edit_without_overwrite(self) -> None:
        project = self.make_project()
        a = self.add(project, "primary work")
        b = self.add(project, "secondary work")
        receipt = self.capture(project, a)

        planned, outcome = intake._plan_link_work_to(project, receipt, b)
        self.assertIsNone(outcome)
        self.assertIsNotNone(planned)

        meta_path = project / ".saipen" / "intake" / "active" / f"{receipt}.meta.json"
        index_path = project / ".saipen" / "intake" / "index.json"
        meta_before = meta_path.read_bytes()
        index_before = index_path.read_bytes()

        # Concurrent BOARD change lands between PLAN and APPLY.
        self.add(project, "unrelated concurrent ticket")
        board_after_concurrent = (project / ".saipen" / "BOARD.md").read_bytes()

        applied = plan_mod.apply_plan(project, planned)
        self.assertFalse(applied.ok, applied.to_dict())
        self.assertEqual(applied.code, "STALE_STATE")
        self.assertEqual((project / ".saipen" / "BOARD.md").read_bytes(), board_after_concurrent)
        self.assertEqual(meta_path.read_bytes(), meta_before)
        self.assertEqual(index_path.read_bytes(), index_before)

    def test_interrupted_link_recovers_board_meta_and_index_atomically(self) -> None:
        project = self.make_project()
        a = self.add(project, "primary work")
        b = self.add(project, "secondary work")
        receipt = self.capture(project, a)

        planned, outcome = intake._plan_link_work_to(project, receipt, b)
        self.assertIsNone(outcome)
        self.assertIsNotNone(planned)

        j = journal.Journal(project, planned.op_id)
        written = {t.path for t in planned.targets}
        j.start(
            planned.operation,
            planned.agent,
            planned.project_identity,
            planned.semantic_payload_hash,
            [
                {
                    "path": t.path,
                    "role": t.role,
                    "action": t.action,
                    "content": t.content,
                    "before_hash": t.before_hash,
                    "after_hash": t.after_hash,
                }
                for t in planned.targets
            ],
            preconditions={p: h for p, h in planned.preconditions.items() if p in written},
            read_preconditions={p: h for p, h in planned.preconditions.items() if p not in written},
            verification_policy="core_fast",
            receipt_metadata=planned.receipt_metadata,
        )
        j.mark("APPLYING", progress_index=0, target_index=0)
        # Simulate crash right after BOARD.md wrote, before meta.json and index.json updated.
        board_target = next(t for t in planned.targets if t.path == ".saipen/BOARD.md")
        (project / board_target.path).write_bytes(board_target.content)
        self.assertNotIn(b, intake.linked_works(intake._read_meta(project, receipt)))

        recovered = journal.recover(project, planned.op_id)
        self.assertTrue(recovered.get("ok"), recovered)
        self.assertIn(b, intake.linked_works(intake._read_meta(project, receipt)))
        self.assertIn(b, intake._read_index(project)["active"][receipt].get("linked_works", []))

    def test_cli_link_dry_run_validates_through_same_planner_with_zero_writes(self) -> None:
        project = self.make_project()
        a = self.add(project, "primary work")
        b = self.add(project, "secondary work")
        receipt = self.capture(project, a)
        board_before = (project / ".saipen" / "BOARD.md").read_bytes()
        meta_before = (project / ".saipen" / "intake" / "active" / f"{receipt}.meta.json").read_bytes()

        # Unknown BOARD ticket must be refused even under --dry-run (CORE-002).
        rc_miss, miss = _cli(project, "source", "link", receipt, "--work", "T-999", "--dry-run")
        self.assertNotEqual(rc_miss, 0, miss)
        self.assertEqual(miss.get("code"), "ORPHAN_RECEIPT")

        # Valid dry-run returns exact target list with zero writes.
        rc_ok, ok = _cli(project, "source", "link", receipt, "--work", b, "--dry-run")
        self.assertEqual(rc_ok, 0, ok)
        self.assertEqual(ok.get("code"), "DRY_RUN_PLAN")
        self.assertTrue(ok.get("would_add"))
        self.assertEqual(ok.get("writes"), 0)
        self.assertIn(".saipen/BOARD.md", ok.get("targets", []))
        self.assertIn(f".saipen/intake/active/{receipt}.meta.json", ok.get("targets", []))
        self.assertIn(".saipen/intake/index.json", ok.get("targets", []))
        self.assertEqual((project / ".saipen" / "BOARD.md").read_bytes(), board_before)
        self.assertEqual(
            (project / ".saipen" / "intake" / "active" / f"{receipt}.meta.json").read_bytes(),
            meta_before,
        )

        # Already-linked work reports DRY_RUN_PLAN with would_add=False, targets=[], writes=0.
        rc_already, already = _cli(project, "source", "link", receipt, "--work", a, "--dry-run")
        self.assertEqual(rc_already, 0, already)
        self.assertEqual(already.get("code"), "DRY_RUN_PLAN")
        self.assertFalse(already.get("would_add"))
        self.assertEqual(already.get("targets"), [])
        self.assertEqual(already.get("writes"), 0)

    def test_link_work_to_refuses_writer_busy_when_lock_held(self) -> None:
        project = self.make_project()
        a = self.add(project, "primary work")
        b = self.add(project, "secondary work")
        receipt = self.capture(project, a)
        board_before = (project / ".saipen" / "BOARD.md").read_bytes()
        meta_before = (project / ".saipen" / "intake" / "active" / f"{receipt}.meta.json").read_bytes()
        with project_writer_lock(project):
            res = intake.link_work_to(project, receipt, b)
        self.assertFalse(res.get("ok"), res)
        self.assertEqual(res.get("code"), "WRITER_BUSY")
        self.assertEqual((project / ".saipen" / "BOARD.md").read_bytes(), board_before)
        self.assertEqual(
            (project / ".saipen" / "intake" / "active" / f"{receipt}.meta.json").read_bytes(),
            meta_before,
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
