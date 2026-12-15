"""T-2379: a multi-part request clause is not VERIFIED by a generic Work proof.

T-774/SRC-590 measured the defect: one operator paragraph named seven separate
repairs (SRC-327/T-435, SRC-329/T-444, SRC-353/T-500, LOG.md:260), the Work
verified an unrelated edit, and the generic citation
`T-774 closed with verification evidence in LOG: ...` settled the whole
paragraph VERIFIED. A clause that names separate work is only proven by a proof
that NAMES it back; otherwise the clause stays unresolved (PARTIAL) and the gate
refuses instead of inventing completion.

Run: python -B -m unittest discover -s tools -p test_t2379_multipart_request_closure.py
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import intake  # noqa: E402
from test_hermetic_env import isolate_host_session  # noqa: E402
from test_request_clause_closure import drive  # noqa: E402
from test_t1363_zero_manual_entry import healthy  # noqa: E402
from test_t2040_maintenance_authority import source  # noqa: E402

#: The measured T-774/SRC-590 request body, verbatim.
SRC590_BODY = (
    "Deep recursive E2E audit of ZAICODE: find and fix real defects, optimize hot "
    "paths, and converge the product toward bug-free. Full autonomy, multi-week "
    "horizon. Includes clearing the core validator FAIL (SRC-327/T-435, "
    "SRC-329/T-444, SRC-353/T-500 missing Work rows; LOG.md:260 hunt commit on "
    "no remote branch) by legitimate means, since source recover --confirm "
    "reports ROWS_UNRECOVERABLE."
)
GENERIC_EVIDENCE = (
    "T-1 closed with verification evidence in LOG: RUN: review -> PASS "
    "[target: T-1] conf: high -- self-audit found no P0/P1"
)
GENERIC_VERIFICATION = (
    "the Work this request created reached its own verification gate; see the "
    "T-1 VERIFY cycle in .saipen/LOG.md"
)
NAMING_EVIDENCE = (
    "manual reconciliation: T-1 closed with verification evidence in LOG: PASS -- "
    "SRC-327/T-435, SRC-329/T-444, SRC-353/T-500 repaired, and LOG.md:260's hunt "
    "commit was pushed on its remote branch; each is proven by its own verify cycle"
)
NAMING_VERIFICATION = (
    "manual reconciliation: SRC-327/T-435, SRC-329/T-444, SRC-353/T-500 and "
    "LOG.md:260 all show PASS in .saipen/LOG.md; see the T-1 VERIFY cycle"
)


def setUpModule() -> None:
    isolate_host_session()


class MultipartRequestClosureTests(unittest.TestCase):
    def fixture(self, body: str = SRC590_BODY):
        root = healthy(self)
        drive(self, root)
        receipt = source(self, root, body, "T-1")
        self.assertTrue(intake.ensure_request_clause(root, receipt)["ok"])
        return root, receipt

    def test_actionable_reference_tokens_names_every_reference(self):
        self.assertEqual(
            intake.actionable_reference_tokens(SRC590_BODY),
            ["SRC-327", "T-435", "SRC-329", "T-444", "SRC-353", "T-500", "LOG.md:260"],
        )

    def test_generic_work_verify_cannot_settle_a_multipart_clause(self):
        root, receipt = self.fixture()
        rid = f"{receipt}:R001"
        proposed = intake.plan_request_clause_closure(
            root, "T-1", evidence=GENERIC_EVIDENCE, verification=GENERIC_VERIFICATION
        )
        self.assertFalse(proposed["ok"], proposed)
        self.assertEqual(proposed["code"], "EVIDENCE_MULTIPART_UNPROVEN")
        self.assertIn(rid, proposed["detail"])
        self.assertIn("SRC-327", proposed["detail"])
        # PARTIAL, never VERIFIED: the ledger was not settled.
        ledger = intake._read_coverage(root, receipt)
        self.assertEqual(ledger["requirements"][rid]["disposition"], "UNKNOWN")
        summary = intake.coverage_summary(root, receipt)
        self.assertIn(rid, summary["unresolved"])
        self.assertEqual(summary["dispositions"].get("VERIFIED", 0), 0)

    def test_the_t774_src590_scenario_rederives_partial(self):
        # The real body and the real generic citation shape: the clause stays
        # unresolved instead of the VERIFIED it was given live.
        root, receipt = self.fixture(SRC590_BODY)
        rid = f"{receipt}:R001"
        proposed = intake.plan_request_clause_closure(
            root,
            "T-1",
            evidence=(
                "T-1 closed with verification evidence in LOG: RUN: review -> PASS "
                "[target: T-1] conf: high"
            ),
            verification=(
                "the Work this request created reached its own verification gate; "
                "see the T-1 VERIFY cycle in .saipen/LOG.md"
            ),
        )
        self.assertFalse(proposed["ok"], proposed)
        self.assertEqual(proposed["code"], "EVIDENCE_MULTIPART_UNPROVEN")
        summary = intake.coverage_summary(root, receipt)
        self.assertEqual(summary["actionable"], 1)
        self.assertEqual(summary["terminal"], 0, summary)
        self.assertIn(rid, summary["unresolved"])

    def test_proof_naming_every_reference_settles_verified(self):
        root, receipt = self.fixture()
        rid = f"{receipt}:R001"
        proposed = intake.plan_request_clause_closure(
            root, "T-1", evidence=NAMING_EVIDENCE, verification=NAMING_VERIFICATION
        )
        self.assertTrue(proposed["ok"], proposed)
        self.assertTrue(proposed["gate"]["ok"], proposed["gate"])
        self.assertIn(rid, proposed["settled"])
        target = next(
            t for t in proposed["targets"]
            if t.path == f".saipen/intake/coverage/{receipt}.json"
        )
        ledger = json.loads(target.content.decode("utf-8"))
        self.assertEqual(ledger["requirements"][rid]["disposition"], "VERIFIED")

    def test_identical_rule_governs_manual_dispense_and_discharge(self):
        root, receipt = self.fixture()
        rid = f"{receipt}:R001"
        refused = intake.set_disposition(
            root, receipt, rid, "VERIFIED", work="T-1",
            evidence=GENERIC_EVIDENCE, verification=GENERIC_VERIFICATION,
        )
        self.assertFalse(refused.get("ok"), refused)
        self.assertEqual(refused.get("code"), "EVIDENCE_MULTIPART_UNPROVEN")
        settled = intake.discharge_request_clauses(
            root, "T-1", evidence=GENERIC_EVIDENCE, verification=GENERIC_VERIFICATION
        )
        self.assertNotIn(rid, settled)

    def test_multi_receipt_work_cannot_settle_distinct_requests_with_generic_log_citation(self):
        # Audit V §7 (SRC-498/SRC-499): when a single Work owns multiple active
        # source receipts, a generic Work-level verification citation must not
        # mark unrelated operator requests VERIFIED; each receipt requires
        # receipt-specific evidence.
        root = healthy(self)
        drive(self, root)
        first = source(self, root, "Optimize core verification throughput.", "T-1")
        second = source(self, root, "Fix host-ingress carrier refusal.", "T-1")
        third = source(self, root, "Investigate commands taking up to one hour.", "T-1")
        for receipt in (first, second, third):
            self.assertTrue(intake.ensure_request_clause(root, receipt)["ok"])

        proposed = intake.plan_request_clause_closure(
            root, "T-1", evidence=GENERIC_EVIDENCE, verification=GENERIC_VERIFICATION
        )
        self.assertFalse(proposed["ok"], proposed)
        self.assertEqual(proposed["code"], "EVIDENCE_MULTI_RECEIPT_UNPROVEN")

        settled = intake.discharge_request_clauses(
            root, "T-1", evidence=GENERIC_EVIDENCE, verification=GENERIC_VERIFICATION
        )
        self.assertEqual(settled, [])
        for receipt in (first, second, third):
            rid = f"{receipt}:R001"
            ledger = intake._read_coverage(root, receipt)
            self.assertEqual(ledger["requirements"][rid]["disposition"], "UNKNOWN")

        # Receipt-specific evidence settles the targeted receipt cleanly.
        specific = intake.set_disposition(
            root,
            second,
            f"{second}:R001",
            "VERIFIED",
            work="T-1",
            evidence="manual reconciliation: reproduced and verified host-ingress carrier delivery",
            verification="manual reconciliation: host-ingress carrier test passed",
        )
        self.assertTrue(specific.get("ok"), specific)
        ledger = intake._read_coverage(root, second)
        self.assertEqual(ledger["requirements"][f"{second}:R001"]["disposition"], "VERIFIED")


if __name__ == "__main__":
    unittest.main()
