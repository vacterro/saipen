"""T-2012/SRC-383: a Contract head reset to the seed residue is recoverable.

Measured defect: SRC-383's canonical `.saipen/intake/contracts/SRC-383.json`
was rewritten to the seed residue (revision 0, empty clauses, no derived_at)
on 2026-11-13 while immutable revisions r001..r006 stayed on disk. Every
Contract re-read then answered CONTRACT_DRIFT, the owning Work could not leave
SCOUT, and retiring the receipt under live Work is refused (T-1476) -- no
command could repair the state.

`intake.repair_contract_head` restores ONLY that shape from the newest
surviving revision and rebuilds the coverage skeleton with UNKNOWN
dispositions. These controls cover the green path, the idempotent second run,
and the refusals (broken chain, populated coverage, developed head).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from saipen_engine import intake  # noqa: E402

CLI = ROOT / "tools" / "saipen.py"
SCENARIO = ROOT / "tests" / "scenarios" / "stale-state-reconciliation" / ".saipen"


class ContractHeadRepairTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="saipen-contract-repair-")
        self.root = Path(self.tmp.name) / "project"
        self.root.mkdir()
        shutil.copytree(SCENARIO, self.root / ".saipen")
        self.config = Path(self.tmp.name) / "user-config"
        self.env = patch.dict(os.environ, {"SAIPEN_USER_CONFIG_HOME": str(self.config)})
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()

    # -- helpers ---------------------------------------------------------

    def capture(self, text: str = "Repair installed-host acceptance") -> str:
        result = intake.capture(self.root, text, source_kind="user_instruction")
        self.assertTrue(result.get("ok"), result)
        return result["receipt"]

    def contract_path(self, receipt: str) -> Path:
        return self.root / ".saipen" / "intake" / "contracts" / f"{receipt}.json"

    def coverage_path(self, receipt: str) -> Path:
        return self.root / ".saipen" / "intake" / "coverage" / f"{receipt}.json"

    def reset_head_to_residue(self, receipt: str) -> None:
        head = json.loads(self.contract_path(receipt).read_text(encoding="utf-8"))
        head["interpretation_revision"] = 0
        head["clauses"] = {}
        head["derived_at"] = None
        self.contract_path(receipt).write_text(json.dumps(head), encoding="utf-8")

    def reset_both_ledgers_to_residue(self, receipt: str) -> None:
        """The measured defect shape: the head AND the coverage were reset."""
        self.reset_head_to_residue(receipt)
        self.coverage_path(receipt).write_text(
            json.dumps({"requirements": {}, "schema_version": 1}), encoding="utf-8"
        )

    def two_clauses(self, receipt: str) -> None:
        self.assertTrue(
            intake.add_requirement(
                self.root, receipt, rid="R001", text="first derived clause"
            )["ok"]
        )
        self.assertTrue(
            intake.add_requirement(
                self.root, receipt, rid="R002", text="second derived clause"
            )["ok"]
        )

    # -- green path ------------------------------------------------------

    def test_repair_restores_the_newest_revision_and_rebuilds_coverage(self) -> None:
        receipt = self.capture()
        self.two_clauses(receipt)
        self.reset_both_ledgers_to_residue(receipt)
        meta = intake._read_meta(self.root, receipt)
        # Red: the corrupted head fails the same integrity oracle the gates use.
        self.assertEqual(
            intake._contract_integrity(self.root, receipt, meta)["code"], "CONTRACT_DRIFT"
        )
        result = intake.repair_contract_head(self.root, receipt)
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(result["code"], "CONTRACT_HEAD_REPAIRED")
        self.assertEqual(result["revision"], 2)
        head = json.loads(self.contract_path(receipt).read_text(encoding="utf-8"))
        self.assertEqual(head["interpretation_revision"], 2)
        self.assertEqual(
            sorted(head["clauses"]), [f"{receipt}:R001", f"{receipt}:R002"]
        )
        ledger = json.loads(self.coverage_path(receipt).read_text(encoding="utf-8"))
        self.assertEqual(
            {rid: entry["disposition"] for rid, entry in ledger["requirements"].items()},
            {f"{receipt}:R001": "UNKNOWN", f"{receipt}:R002": "UNKNOWN"},
        )
        # Green: the same oracle accepts the repaired bytes.
        self.assertTrue(intake._contract_integrity(self.root, receipt, meta)["ok"])
        # Idempotent: a second run writes nothing and says so.
        again = intake.repair_contract_head(self.root, receipt)
        self.assertTrue(again.get("ok"), again)
        self.assertEqual(again["code"], "ALREADY_COHERENT")

    # -- refusals --------------------------------------------------------

    def test_repair_refuses_a_broken_revision_chain(self) -> None:
        receipt = self.capture()
        self.two_clauses(receipt)
        self.reset_both_ledgers_to_residue(receipt)
        (self.root / ".saipen" / "intake" / "contracts" / f"{receipt}.r001.json").unlink()
        result = intake.repair_contract_head(self.root, receipt)
        self.assertFalse(result.get("ok"))
        self.assertEqual(result["code"], "CONTRACT_DRIFT")

    def test_repair_refuses_a_populated_coverage(self) -> None:
        receipt = self.capture()
        self.two_clauses(receipt)
        self.reset_head_to_residue(receipt)
        # The defect shape resets BOTH ledgers; a populated coverage is a
        # different corruption this verb must not launder.
        ledger = json.loads(self.coverage_path(receipt).read_text(encoding="utf-8"))
        self.assertTrue(ledger["requirements"])
        result = intake.repair_contract_head(self.root, receipt)
        self.assertFalse(result.get("ok"))
        self.assertEqual(result["code"], "CONTRACT_DRIFT")

    def test_a_developed_head_is_already_coherent(self) -> None:
        receipt = self.capture()
        self.two_clauses(receipt)
        head_before = self.contract_path(receipt).read_bytes()
        result = intake.repair_contract_head(self.root, receipt)
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(result["code"], "ALREADY_COHERENT")
        self.assertEqual(self.contract_path(receipt).read_bytes(), head_before)

    def test_cli_refuses_a_non_receipt_argument(self) -> None:
        result = subprocess.run(
            [sys.executable, str(CLI), "source", "repair-contract", "not-a-receipt",
             "--project-root", str(self.root), "--json"],
            capture_output=True, text=True, timeout=60,
        )
        self.assertNotIn("Traceback", result.stderr)
        payload = json.loads(result.stdout)
        self.assertFalse(payload.get("ok"))


if __name__ == "__main__":
    unittest.main()
