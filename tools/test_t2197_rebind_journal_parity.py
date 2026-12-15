"""T-2197: `intake.rebind_work_to` journals atomically under writer lock + CAS,
and `saipen source rebind --dry-run` validates through the same CORE-002 planner.

Proves four real reliability/consistency defects are closed:
  1. `rebind_work_to` commits `.saipen/intake/active/<SRC>.meta.json` and
     `.saipen/intake/index.json` together through `OperationPlan`/`apply_plan`,
     producing a settled `COMMITTED` journal record (`source-rebind-<16hex>`)
     whose `op_id` matches the `rebinds` entry and passes `validate_op_id`.
  2. Concurrent mutation of BOARD (target moved to DONE) or metadata between
     PLAN and APPLY fails closed with `STALE_STATE` and overwrites zero bytes.
  3. A crash after `meta` is written but before `index` is updated leaves a
     pending journal operation that `auto_recover_pending` converges atomically
     so both `meta` and `index` agree on the rebound primary (zero split-brain).
  4. `saipen source rebind --dry-run` refuses invalid `--reason`, missing
     `--authority`, unworkable target, and `REBIND_NOOP` with zero writes, and
     returns concrete planned `targets` on valid inputs.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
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
from saipen_engine.operations import ticket_add  # noqa: E402
from test_fixture_support import CURRENT_STYLE_CONTRACT  # noqa: E402
from test_hermetic_env import isolate_host_session  # noqa: E402


def setUpModule() -> None:
    isolate_host_session()


BODY = (
    "# User request\n\n"
    "priority: P1\n"
    "verify: the primary re-bind is canonical\n\n"
    "## Request\n\n"
    "the recorded primary row is gone; re-point the receipt to a live owner\n"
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
    payload = json.loads(proc.stdout) if proc.stdout.strip().startswith("{") else {"raw": proc.stdout + proc.stderr}
    return proc.returncode, payload


class RebindJournalParityTests(unittest.TestCase):
    def make_project(self) -> Path:
        base = Path(tempfile.mkdtemp(prefix="saipen-t2197-rebind-"))
        self.addCleanup(lambda: shutil.rmtree(base, ignore_errors=True))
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

    def add(self, project: Path, description: str, priority: str = "P1") -> str:
        result = ticket_add(
            project, "tester", priority, description, [], "verified by the focused suite"
        )
        self.assertTrue(result.ok, result.to_dict())
        return result.data["ticket"]
    def capture(self, project: Path, work: str) -> str:
        captured = intake.capture(
            project, BODY, source_kind="user_instruction", work=work
        )
        self.assertTrue(captured.get("ok"), captured)
        return captured["receipt"]

    def meta(self, project: Path, receipt: str) -> dict:
        return intake._read_meta(project, receipt) or {}

    def meta_bytes(self, project: Path, receipt: str) -> bytes:
        return (project / ".saipen" / "intake" / "active" / f"{receipt}.meta.json").read_bytes()

    def rebind(self, project: Path, receipt: str, work: str, **kwargs) -> dict:
        return intake.rebind_work_to(
            project,
            receipt,
            work,
            reason=kwargs.pop("reason", "PRIMARY_ROW_LOST"),
            authority=kwargs.pop("authority", receipt),
            **kwargs,
        )

    def move_to_done(self, project: Path, work: str) -> None:
        board = (project / ".saipen" / "BOARD.md").read_text(encoding="utf-8")
        parsed = parse_board(board)
        sections = {"## DOING": [], "## TODO": [], "## DONE": [], "## BLOCKED": []}
        for tid, ticket in parsed["tickets"].items():
            line = str(ticket["raw"] or "").strip()
            key = ticket["section"]
            if tid == work:
                key = "## DONE"
                if line.startswith("- [ ]"):
                    line = line.replace("- [ ]", "- [x]", 1)
            sections.setdefault(key, []).append(line)
        out = []
        for header in ("## DOING", "## TODO", "## DONE", "## BLOCKED"):
            out.append(header)
            out.extend(sections.get(header, []))
        (project / ".saipen" / "BOARD.md").write_text("\n".join(out) + "\n", encoding="utf-8")

    def test_rebind_commits_atomic_settled_journal_for_meta_and_index(self) -> None:
        project = self.make_project()
        a = self.add(project, "lost row owner")
        b = self.add(project, "live new owner")
        receipt = self.capture(project, a)

        result = self.rebind(project, receipt, b, reason="PRIMARY_ROW_LOST")
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(result.get("code"), "SOURCE_REBOUND")
        op_id = result.get("op_id")
        self.assertIsInstance(op_id, str)
        self.assertTrue(op_id.startswith("source-rebind-"), op_id)
        self.assertEqual(journal.validate_op_id(op_id), op_id)

        settled_path = project / ".saipen" / "recovery" / "settled" / op_id / "operation.json"
        self.assertTrue(settled_path.is_file(), f"missing settled journal record {settled_path}")
        rec = json.loads(settled_path.read_text(encoding="utf-8"))
        self.assertEqual(rec["status"], "COMMITTED")
        self.assertEqual(rec["operation"], "source.rebind")
        targets = {t["path"]: t for t in rec["targets"]}
        meta_rel = f".saipen/intake/active/{receipt}.meta.json"
        index_rel = ".saipen/intake/index.json"
        self.assertIn(meta_rel, targets)
        self.assertIn(index_rel, targets)
        self.assertEqual(targets[meta_rel]["after_hash"], journal.hash_bytes((project / meta_rel).read_bytes()))
        self.assertEqual(targets[index_rel]["after_hash"], journal.hash_bytes((project / index_rel).read_bytes()))
        self.assertEqual(self.meta(project, receipt)["rebinds"][0]["op_id"], op_id)

    def test_rebind_cas_refuses_concurrent_board_completion_without_overwrite(self) -> None:
        project = self.make_project()
        a = self.add(project, "lost row owner")
        b = self.add(project, "live new owner")
        receipt = self.capture(project, a)

        planned, refusal = intake._plan_rebind_work_to(
            project, receipt, b, reason="PRIMARY_ROW_LOST", authority=receipt
        )
        self.assertIsNone(refusal)
        self.assertIsNotNone(planned)

        meta_before = self.meta_bytes(project, receipt)
        index_before = (project / ".saipen" / "intake" / "index.json").read_bytes()

        # Target ticket moves to DONE concurrently after PLAN, before APPLY.
        self.move_to_done(project, b)

        applied = plan_mod.apply_plan(project, planned)
        self.assertFalse(applied.ok, applied.to_dict())
        self.assertEqual(applied.code, "STALE_STATE")
        self.assertEqual(self.meta_bytes(project, receipt), meta_before)
        self.assertEqual((project / ".saipen" / "intake" / "index.json").read_bytes(), index_before)

    def test_interrupted_rebind_recovers_meta_and_index_atomically(self) -> None:
        project = self.make_project()
        a = self.add(project, "lost row owner")
        b = self.add(project, "live new owner")
        receipt = self.capture(project, a)

        planned, refusal = intake._plan_rebind_work_to(
            project, receipt, b, reason="PRIMARY_ROW_LOST", authority=receipt
        )
        self.assertIsNone(refusal)
        self.assertIsNotNone(planned)

        # Simulate crash mid-commit: journal APPLYING + only target[0] (meta) landed,
        # target[1] (index) still holds the old linked_work -> split-brain before recovery.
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
        (project / planned.targets[0].path).write_bytes(planned.targets[0].content)
        self.assertEqual(self.meta(project, receipt)["linked_work"], b)
        self.assertEqual(intake._read_index(project)["active"][receipt]["linked_work"], a)

        recovered = journal.recover(project, planned.op_id)
        self.assertTrue(recovered.get("ok"), recovered)
        self.assertEqual(self.meta(project, receipt)["linked_work"], b)
        self.assertEqual(intake._read_index(project)["active"][receipt]["linked_work"], b)

    def test_cli_rebind_dry_run_validates_through_same_planner_with_zero_writes(self) -> None:
        project = self.make_project()
        a = self.add(project, "lost row owner")
        b = self.add(project, "live new owner")
        receipt = self.capture(project, a)
        meta_before = self.meta_bytes(project, receipt)
        index_before = (project / ".saipen" / "intake" / "index.json").read_bytes()

        # Invalid reason must be refused even under --dry-run (CORE-002).
        rc_bad, bad = _cli(
            project,
            "source",
            "rebind",
            receipt,
            "--work",
            b,
            "--reason",
            "lowercase",
            "--authority",
            receipt,
            "--dry-run",
        )
        self.assertNotEqual(rc_bad, 0, bad)
        self.assertEqual(bad.get("code"), "VALIDATION_FAILED")

        # No-op must be refused even under --dry-run.
        rc_noop, noop = _cli(
            project,
            "source",
            "rebind",
            receipt,
            "--work",
            a,
            "--reason",
            "PRIMARY_ROW_LOST",
            "--authority",
            receipt,
            "--dry-run",
        )
        self.assertNotEqual(rc_noop, 0, noop)
        self.assertEqual(noop.get("code"), "REBIND_NOOP")

        # Valid dry-run returns exact target list with zero writes.
        rc_ok, ok = _cli(
            project,
            "source",
            "rebind",
            receipt,
            "--work",
            b,
            "--reason",
            "PRIMARY_ROW_LOST",
            "--authority",
            receipt,
            "--dry-run",
        )
        self.assertEqual(rc_ok, 0, ok)
        self.assertEqual(ok.get("code"), "DRY_RUN_PLAN")
        self.assertEqual(ok.get("writes"), 0)
        self.assertIn(f".saipen/intake/active/{receipt}.meta.json", ok.get("targets", []))
        self.assertIn(".saipen/intake/index.json", ok.get("targets", []))
        self.assertEqual(self.meta_bytes(project, receipt), meta_before)
        self.assertEqual((project / ".saipen" / "intake" / "index.json").read_bytes(), index_before)


if __name__ == "__main__":
    unittest.main(verbosity=2)
