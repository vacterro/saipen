"""T-2184 / TEST-29-F2: intake.set_disposition coverage writes commit through the journal.

Previously `intake.set_disposition` overwrote `.saipen/intake/coverage/<SRC>.json`
directly under the writer lock without creating an OperationPlan/journal record,
leaving a durable ledger mutation class unattributable and unrecoverable on crash
(reproduced by saitest TEST-29 S5).
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import intake, journal, plan as plan_mod  # noqa: E402
from saipen_engine.paths import identity_file_content, new_project_lineage  # noqa: E402
from test_fixture_support import CURRENT_STYLE_CONTRACT  # noqa: E402
from test_hermetic_env import isolate_host_session  # noqa: E402


def setUpModule() -> None:
    isolate_host_session()


def _make_project(case: unittest.TestCase) -> Path:
    root = Path(tempfile.mkdtemp(prefix="saipen-t2184-"))
    case.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
    saipen = root / ".saipen"
    saipen.mkdir(parents=True)
    (saipen / "IDENTITY.md").write_text(
        identity_file_content(new_project_lineage()), encoding="utf-8"
    )
    (saipen / "STATE.md").write_text(
        "---\n"
        "phase: VERIFY\n"
        "task: T-1\n"
        'next_action: "PHASE VERIFY T-1"\n'
        "blocker: none\n"
        "transition_from: BUILD\n"
        "saipen_version: 8\n"
        "schema_version: 3\n"
        f"style_contract: {CURRENT_STYLE_CONTRACT}\n"
        "agent: tester\n"
        "mode: full\n"
        "last_event: 2\n"
        'updated: "2026-11-24T00:00:00Z"\n'
        "---\n",
        encoding="utf-8",
    )
    (saipen / "BOARD.md").write_text(
        "# Board\n"
        "## DOING\n"
        "- [/] T-1 [P1] fix coverage journaling | verify: unittest | owner: tester | "
        "claim_time: 2026-11-24T00:00:00Z | source_receipts: SRC-001\n"
        "## TODO\n"
        "## DONE\n"
        "## BLOCKED\n",
        encoding="utf-8",
    )
    (saipen / "LOG.md").write_text(
        "# Log\n"
        "- 24.11.26 00:00 [E-0001] [agent: tester] [op: transition-" + "a" * 32 + "] "
        "RUN: transition to BUILD\n"
        "- 24.11.26 00:01 [E-0002] [parent: E-0001] [T-1] [agent: tester] "
        "[op: checkpoint-" + "b" * 32 + "] RUN: verify -> PASS [target: T-1] "
        "conf: high -- fixture verified\n",
        encoding="utf-8",
    )
    return root


def _settled_disposition_records(root: Path) -> list[dict]:
    settled_dir = root / ".saipen" / "recovery" / "settled"
    if not settled_dir.is_dir():
        return []
    records: list[dict] = []
    for op_json in sorted(settled_dir.glob("*/operation.json")):
        rec = json.loads(op_json.read_text(encoding="utf-8"))
        if rec.get("operation") == "source.disposition_set":
            records.append(rec)
    return records


class DispositionJournalParityTests(unittest.TestCase):
    def test_set_disposition_commits_journaled_operation_record(self) -> None:
        root = _make_project(self)
        cap = intake.capture(
            root,
            "Ensure every coverage disposition writes through the operation journal.",
            source_kind="user_instruction",
            request_provenance={"witness": "model_supplied"},
        )
        self.assertTrue(cap.get("ok"), cap)
        receipt = cap["receipt"]
        added = intake.add_requirement(
            root,
            receipt,
            rid="R001",
            text="Coverage disposition writes are journaled.",
            clause_class="requirement",
        )
        self.assertTrue(added.get("ok"), added)

        res = intake.set_disposition(
            root,
            receipt,
            "R001",
            "VERIFIED",
            work="T-1",
            evidence="E-0002 journal parity verified",
            verification="E-0002 in .saipen/LOG.md confirms journal parity",
        )
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(res.get("code"), "COVERAGE_UPDATED")
        op_id = res.get("op_id")
        self.assertIsInstance(op_id, str)
        self.assertTrue(op_id.startswith("source.disposition_set-"), op_id)
        self.assertEqual(journal.validate_op_id(op_id), op_id)

        record_path = root / ".saipen" / "recovery" / "settled" / op_id / "operation.json"
        self.assertTrue(record_path.is_file(), f"missing settled journal record {record_path}")
        record = json.loads(record_path.read_text(encoding="utf-8"))
        self.assertEqual(record["status"], "COMMITTED")
        self.assertEqual(record["operation"], "source.disposition_set")
        cov_rel = f".saipen/intake/coverage/{receipt}.json"
        live_hash = journal.hash_bytes((root / cov_rel).read_bytes())
        target = next(t for t in record["targets"] if t["path"] == cov_rel)
        self.assertEqual(target["after_hash"], live_hash)
        self.assertEqual(record["receipt_metadata"]["receipt"], receipt)
        self.assertEqual(record["receipt_metadata"]["rid"], f"{receipt}:R001")
        self.assertEqual(record["receipt_metadata"]["disposition"], "VERIFIED")
        self.assertEqual(record["receipt_metadata"]["work"], "T-1")

    def test_discharge_request_clauses_journals_coverage_mutation(self) -> None:
        """TEST-29 S5 reproducer: request-clause discharge must not overwrite unjournaled."""
        root = _make_project(self)
        cap = intake.capture(
            root,
            "# User request\n## Request\nFix the coverage journal gap\n",
            source_kind="user_instruction",
            request_provenance={"witness": "model_supplied"},
        )
        self.assertTrue(cap.get("ok"), cap)
        receipt = cap["receipt"]
        linked = intake.link_work_to(root, receipt, "T-1")
        self.assertTrue(linked.get("ok"), linked)

        settled = intake.discharge_request_clauses(
            root,
            "T-1",
            evidence="T-1 closed with verification evidence in LOG: E-0002",
            verification="the Work this request created reached its own verification gate; see T-1 in .saipen/LOG.md",
        )
        self.assertEqual(settled, [f"{receipt}:R001"])

        cov_rel = f".saipen/intake/coverage/{receipt}.json"
        live_hash = journal.hash_bytes((root / cov_rel).read_bytes())
        records = _settled_disposition_records(root)
        self.assertEqual(len(records), 1, records)
        self.assertEqual(records[0]["status"], "COMMITTED")
        self.assertEqual(records[0]["targets"][0]["path"], cov_rel)
        self.assertEqual(records[0]["targets"][0]["after_hash"], live_hash)

    def test_refused_disposition_writes_no_journal_and_preserves_coverage_bytes(self) -> None:
        root = _make_project(self)
        cap = intake.capture(
            root,
            "Refused disposition must leave zero journal records.",
            source_kind="user_instruction",
            request_provenance={"witness": "model_supplied"},
        )
        receipt = cap["receipt"]
        self.assertTrue(
            intake.add_requirement(
                root, receipt, rid="R001", text="Reject bare pass", clause_class="requirement"
            ).get("ok")
        )
        cov_path = root / ".saipen" / "intake" / "coverage" / f"{receipt}.json"
        before = cov_path.read_bytes()

        res = intake.set_disposition(
            root, receipt, "R001", "VERIFIED", work="T-1", evidence="ok", verification="pass"
        )
        self.assertFalse(res.get("ok"), res)
        self.assertEqual(cov_path.read_bytes(), before)
        self.assertEqual(_settled_disposition_records(root), [])

    def test_stale_coverage_precondition_refuses_cas_without_overwrite(self) -> None:
        root = _make_project(self)
        cap = intake.capture(
            root,
            "Concurrent coverage change must fail closed on CAS.",
            source_kind="user_instruction",
            request_provenance={"witness": "model_supplied"},
        )
        receipt = cap["receipt"]
        self.assertTrue(
            intake.add_requirement(
                root, receipt, rid="R001", text="CAS protected", clause_class="requirement"
            ).get("ok")
        )
        plan, refusal = intake._plan_set_disposition(
            root,
            receipt,
            "R001",
            "VERIFIED",
            work="T-1",
            evidence="E-0002",
            verification="E-0002 verified in LOG",
        )
        self.assertIsNone(refusal)
        self.assertIsNotNone(plan)

        cov_path = root / ".saipen" / "intake" / "coverage" / f"{receipt}.json"
        concurrent = cov_path.read_text(encoding="utf-8") + "\n"
        cov_path.write_text(concurrent, encoding="utf-8")

        applied = plan_mod.apply_plan(root, plan)
        self.assertFalse(applied.ok, applied.to_dict())
        self.assertEqual(applied.code, "STALE_STATE")
        self.assertEqual(cov_path.read_text(encoding="utf-8"), concurrent)

    def test_interrupted_disposition_recovers_atomically_via_journal(self) -> None:
        root = _make_project(self)
        cap = intake.capture(
            root,
            "Interrupted disposition must complete via journal recovery.",
            source_kind="user_instruction",
            request_provenance={"witness": "model_supplied"},
        )
        receipt = cap["receipt"]
        self.assertTrue(
            intake.add_requirement(
                root, receipt, rid="R001", text="Crash recovery", clause_class="requirement"
            ).get("ok")
        )
        plan, refusal = intake._plan_set_disposition(
            root,
            receipt,
            "R001",
            "VERIFIED",
            work="T-1",
            evidence="E-0002",
            verification="E-0002 verified in LOG",
        )
        self.assertIsNone(refusal)
        self.assertIsNotNone(plan)

        j = journal.Journal(root, plan.op_id)
        written = {t.path for t in plan.targets}
        j.start(
            plan.operation,
            plan.agent,
            plan.project_identity,
            plan.semantic_payload_hash,
            [
                {
                    "path": t.path,
                    "role": t.role,
                    "action": t.action,
                    "content": t.content,
                    "before_hash": t.before_hash,
                    "after_hash": t.after_hash,
                }
                for t in plan.targets
            ],
            preconditions={p: h for p, h in plan.preconditions.items() if p in written},
            read_preconditions={p: h for p, h in plan.preconditions.items() if p not in written},
            verification_policy="core_fast",
            receipt_metadata=plan.receipt_metadata,
        )
        j.mark("APPLYING", progress_index=0, target_index=0)

        recovered = journal.recover(root, plan.op_id)
        self.assertTrue(recovered.get("ok"), recovered)
        cov_path = root / ".saipen" / "intake" / "coverage" / f"{receipt}.json"
        live_hash = journal.hash_bytes(cov_path.read_bytes())
        self.assertEqual(live_hash, plan.targets[0].after_hash)
        ledger = json.loads(cov_path.read_text(encoding="utf-8"))
        self.assertEqual(ledger["requirements"][f"{receipt}:R001"]["disposition"], "VERIFIED")


if __name__ == "__main__":
    unittest.main()
