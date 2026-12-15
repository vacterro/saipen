"""T-199: ticket finish must not adopt another Work's execution carrier.

Measured defect: `saipen ticket done T-198` refused with
EVIDENCE_UNRELATED "execution belongs to Work T-174" because the finish's own
LOG citation embeds the VERIFY PASS line, whose test-module names made the
validator scan `.saipen/evidence/**` and adopt a regression carrier that was
bound to a DIFFERENT ticket. The citation is a LOG reference, not a fresh test
claim; and the scan must skip carriers that name another Work.

Runnable directly: `python test_t199_lifecycle_citation.py`
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import intake  # noqa: E402

WORK = "T-198"
RECEIPT = "SRC-045"
RID = f"{RECEIPT}:R001"
AUTO_EVIDENCE = (
    f"{WORK} closed with verification evidence in LOG: verify -> PASS "
    f"[target: {WORK}] conf: high -- python test_x.py reported PASS"
)
AUTO_VERIFICATION = (
    "the Work this request created reached its own verification gate; "
    f"see the {WORK} VERIFY cycle in .saipen/LOG.md"
)


def _validate(root: Path, *, evidence: str, verification: str):
    contract = {
        "clauses": {RID: {"class": "requirement", "text": "fix the intake closure"}},
        "source_sha256": "abc123",
    }
    return intake._disposition_evidence_refusal(
        root,
        RECEIPT,
        RID,
        "VERIFIED",
        entry={"actionable": True},
        contract=contract,
        meta={"source_sha256": "abc123"},
        work=WORK,
        evidence=evidence,
        verification=verification,
    )


class LifecycleCitation(unittest.TestCase):
    def test_auto_lifecycle_citation_is_not_a_test_claim(self) -> None:
        with tempfile.TemporaryDirectory(prefix="t199-auto-") as td:
            root = Path(td)
            refusal = _validate(root, evidence=AUTO_EVIDENCE,
                                verification=AUTO_VERIFICATION)
            self.assertIsNone(refusal, refusal)

    def test_manual_test_claim_without_a_carrier_is_refused(self) -> None:
        with tempfile.TemporaryDirectory(prefix="t199-manual-") as td:
            root = Path(td)
            (root / "test_x.py").write_text("", encoding="utf-8")
            refusal = _validate(
                root,
                evidence=f"{WORK} fixed it",
                verification="python test_x.py PASS conf: high",
            )
            self.assertIsNotNone(refusal, refusal)
            self.assertEqual(refusal["code"], "EVIDENCE_UNAUTHENTICATED", refusal)
            self.assertIn("no authentic execution receipt", refusal["detail"])

    def test_foreign_ticket_carrier_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory(prefix="t199-foreign-") as td:
            root = Path(td)
            (root / "test_x.py").write_text("", encoding="utf-8")
            ev_dir = root / ".saipen" / "evidence"
            ev_dir.mkdir(parents=True)
            (ev_dir / "foreign.json").write_text(
                json.dumps({"ticket": "T-174", "oracle_files": ["test_x.py"],
                            "command": ["python", "test_x.py"]}),
                encoding="utf-8",
            )
            refusal = _validate(
                root,
                evidence=f"{WORK} fixed it",
                verification="python test_x.py PASS conf: high",
            )
            self.assertIsNotNone(refusal, refusal)
            self.assertEqual(refusal["code"], "EVIDENCE_UNAUTHENTICATED", refusal)
            self.assertNotIn("T-174", refusal["detail"])
            self.assertIn("no authentic execution receipt", refusal["detail"])

    def test_unbound_carrier_is_selected_over_foreign(self) -> None:
        with tempfile.TemporaryDirectory(prefix="t199-unbound-") as td:
            root = Path(td)
            (root / "test_x.py").write_text("", encoding="utf-8")
            ev_dir = root / ".saipen" / "evidence"
            ev_dir.mkdir(parents=True)
            (ev_dir / "foreign.json").write_text(
                json.dumps({"ticket": "T-174", "oracle_files": ["test_x.py"],
                            "command": ["python", "test_x.py"]}),
                encoding="utf-8",
            )
            (ev_dir / "mine.json").write_text(
                json.dumps({"oracle_files": ["test_x.py"],
                            "command": ["python", "test_x.py"]}),
                encoding="utf-8",
            )
            refusal = _validate(
                root,
                evidence=f"{WORK} fixed it",
                verification="python test_x.py PASS conf: high",
            )
            self.assertIsNotNone(refusal, refusal)
            self.assertEqual(refusal["code"], "EVIDENCE_UNAUTHENTICATED", refusal)
            self.assertNotIn("T-174", refusal["detail"])
            # The unbound carrier was adopted, so the refusal is the journal
            # binding one, not "no receipt found".
            self.assertIn("committed regression execution receipt", refusal["detail"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
