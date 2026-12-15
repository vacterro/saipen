"""SRC-276 R002 / F-01+F-02: a blocked finding routes to its existing owner.

The measured field defect: `cc all` hit `CONFORMANCE_UNHEALTHY` with
`ENGINEERING_REQUIRED, action: null`; the agent then ran `saipen start` with the
blocked finding as its text and minted SRC-011/T-62 over a subject T-57 already
tracked. Nothing was repaired and the project carried a duplicate record.

These controls pin the resolver's contract. They are the reason a continuation
can name existing Work instead of opening a new one, and they pin the two ways
that must still be refused: reopening DONE Work, and guessing between two live
claimants.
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

from saipen_engine import accepted_debt as AD  # noqa: E402
from saipen_engine import finding_route as R  # noqa: E402


def tickets(**spec) -> dict:
    """Minimal parsed-BOARD shape: section, description, fields."""
    out = {}
    for tid, body in spec.items():
        section, fields = body
        out[tid] = {"id": tid, "section": section, "description": "", "fields": fields}
    return out


def finding(rule_id: str, subject: str) -> dict:
    return {"rule_id": rule_id, "subject_id": subject, "subject_kind": "source"}


class SubjectWorkTests(unittest.TestCase):
    def test_a_work_subject_routes_to_its_own_ticket(self):
        result = R.resolve(
            Path("."),
            finding("work_closure_evidence", "T-7"),
            tickets(**{"T-7": ("## TODO", {})}),
        )
        self.assertEqual(result["code"], "ROUTED_TO_OWNER")
        self.assertEqual(result["owner"], "T-7")
        self.assertEqual(result["linkage"], R.LINKAGE_SUBJECT)

    def test_a_missing_subject_ticket_is_not_invented(self):
        result = R.resolve(
            Path("."),
            finding("work_closure_evidence", "T-999"),
            tickets(**{"T-7": ("## TODO", {})}),
        )
        self.assertEqual(result["code"], "NO_OWNER")
        self.assertIsNone(result["owner"])

    def test_a_done_subject_ticket_is_never_reopened(self):
        result = R.resolve(
            Path("."),
            finding("work_closure_evidence", "T-7"),
            tickets(**{"T-7": ("## DONE", {})}),
        )
        self.assertEqual(result["code"], "DONE_ONLY")
        self.assertIsNone(result["owner"])
        self.assertEqual(result["done"], ["T-7"])


class FamilyRoutingTests(unittest.TestCase):
    def test_an_open_ticket_already_carrying_the_rule_is_the_owner(self):
        blocked = {
            "blocker": "ACTIVE_DEPENDENCY:T-9 -- source_receipt_closed_archive_invalid SRC-003"
        }
        result = R.resolve(
            Path("."),
            finding("source_receipt_closed_archive_invalid", "SRC-003"),
            tickets(**{"T-9": ("## BLOCKED", blocked)}),
        )
        self.assertEqual(result["code"], "ROUTED_TO_OWNER")
        self.assertEqual(result["owner"], "T-9")
        self.assertEqual(result["linkage"], R.LINKAGE_FAMILY)

    def test_a_near_miss_subject_is_not_an_owner(self):
        # SRC-003 must never match SRC-0030: a prefix match would hand a
        # finding to an unrelated ticket.
        blocked = {"blocker": "source_receipt_closed_archive_invalid SRC-0030"}
        result = R.resolve(
            Path("."),
            finding("source_receipt_closed_archive_invalid", "SRC-003"),
            tickets(**{"T-9": ("## BLOCKED", blocked)}),
        )
        self.assertEqual(result["code"], "NO_OWNER")

    def test_two_live_claimants_are_ambiguity_not_a_guess(self):
        field = {"blocker": "source_receipt_closed_archive_invalid SRC-003"}
        result = R.resolve(
            Path("."),
            finding("source_receipt_closed_archive_invalid", "SRC-003"),
            tickets(**{"T-9": ("## BLOCKED", field), "T-10": ("## TODO", dict(field))}),
        )
        self.assertEqual(result["code"], "AMBIGUOUS")
        self.assertIsNone(result["owner"])
        self.assertEqual(result["live"], ["T-9", "T-10"])

    def test_a_done_claimant_does_not_make_a_live_one_ambiguous(self):
        field = {"blocker": "source_receipt_closed_archive_invalid SRC-003"}
        result = R.resolve(
            Path("."),
            finding("source_receipt_closed_archive_invalid", "SRC-003"),
            tickets(**{"T-9": ("## TODO", dict(field)), "T-10": ("## DONE", dict(field))}),
        )
        self.assertEqual(result["code"], "ROUTED_TO_OWNER")
        self.assertEqual(result["owner"], "T-9")


class RouteCommandTests(unittest.TestCase):
    def test_a_routed_finding_names_claim_and_never_start(self):
        result = {"code": "ROUTED_TO_OWNER", "owner": "T-9"}
        command = R.route_command(result)
        # T-2056: the real verb is `saipen claim`; `saipen ticket claim` is not
        # an action the CLI has, so the resolver used to hand back a dead line.
        self.assertEqual(command, "saipen claim T-9")
        self.assertNotIn("saipen start", command)

    def test_every_other_outcome_invents_no_command(self):
        for code in ("DONE_ONLY", "NO_OWNER", "AMBIGUOUS"):
            self.assertIsNone(R.route_command({"code": code}), code)

    def test_the_measured_duplicate_shape_resolves_instead_of_starting(self):
        # The real shape: a closed-archive finding on SRC-003, while the
        # existing engine-owned ticket for exactly that subject is still open.
        # T-2221: this owner carries a blocker field, and `saipen claim` refuses
        # every blocked ticket (`TICKET_NOT_WORKABLE`). Ownership is still
        # preserved and exposed; the only difference is that no dead claim line
        # is advertised.
        blocked = {
            "blocker": "BLOCKED_EXTERNAL -- SRC-003 archive bundle invalid; "
                       "source_receipt_closed_archive_invalid SRC-003"
        }
        result = R.resolve(
            Path("."),
            finding("source_receipt_closed_archive_invalid", "SRC-003"),
            tickets(**{"T-57": ("## DOING", blocked)}),
        )
        self.assertEqual(result["code"], "ROUTED_TO_OWNER")
        self.assertEqual(result["owner"], "T-57")
        self.assertIs(result["owner_claimable"], False)
        self.assertEqual(result["owner_blocker"], blocked["blocker"])
        self.assertIsNone(R.route_command(result))


class AcceptedDebtScopeTests(unittest.TestCase):
    """T-2221: an event subject routes through its validated debt scope.

    An accepted-debt record binds ONE rule and the EXACT set of historical
    events it covers. A finding whose subject is one of those events is already
    owned when a live Work carries any event of that same set -- the sibling
    event is the scope, not a similar sentence.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="t2221-debt-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "project"
        (self.root / ".saipen").mkdir(parents=True)
        self.lineage = "lineage-0123456789abcdef0123456789abcdef"
        (self.root / ".saipen" / "IDENTITY.md").write_text(
            f"---\nproject_lineage: {self.lineage}\n---\n", encoding="utf-8"
        )

    def write_record(self, record_id: str, events: list[str], *, corrupt: bool = False) -> Path:
        directory = self.root / AD.ACCEPTED_DEBT_DIR
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{record_id}.json"
        if corrupt:
            path.write_text("{not json", encoding="utf-8")
            return path
        body = {
            "schema_version": AD.SCHEMA_VERSION,
            "record_id": record_id,
            "kind": "accepted_legacy_debt",
            "project_identity": str(self.root).lower(),
            "project_lineage": self.lineage,
            "check_id": AD.RULE_ID,
            "check_version": AD.CHECK_VERSION,
            "accepted_missing_events": list(events),
            "evidence": [],
            "reason": "fixture: sealed historical events (Decision B)",
            "registered_at": "2026-01-01T00:00:00Z",
        }
        body["integrity_digest"] = AD._integrity_digest(body)
        path.write_text(json.dumps(body), encoding="utf-8")
        return path

    def event_finding(self, subject: str) -> dict:
        return {"rule_id": AD.RULE_ID, "subject_id": subject, "subject_kind": "event"}

    def board(self, spec: dict) -> dict:
        """Parsed-BOARD shape with a TOP-LEVEL description, as parse_board emits."""
        out = {}
        for tid, (section, description, fields) in spec.items():
            out[tid] = {
                "id": tid,
                "section": section,
                "description": description,
                "fields": fields,
            }
        return out

    def test_a_sibling_event_of_one_record_routes_to_the_owner(self) -> None:
        self.write_record("AD-000001", ["E-1277", "E-2429"])
        result = R.resolve(
            self.root,
            self.event_finding("E-1277"),
            self.board({"T-457": ("## TODO", "accepted debt E-2429", {})}),
        )
        self.assertEqual(result["code"], "ROUTED_TO_OWNER")
        self.assertEqual(result["owner"], "T-457")
        self.assertEqual(result["linkage"], R.LINKAGE_DEBT)
        self.assertIs(result["owner_claimable"], True)
        self.assertEqual(R.route_command(result), "saipen claim T-457")

    def test_the_subject_may_change_within_the_same_scope(self) -> None:
        self.write_record("AD-000001", ["E-1277", "E-2429"])
        board = self.board({"T-457": ("## TODO", "accepted debt E-2429", {})})
        for subject in ("E-2429", "E-01277", "E-1277"):
            with self.subTest(subject=subject):
                result = R.resolve(self.root, self.event_finding(subject), board)
                self.assertEqual(result["code"], "ROUTED_TO_OWNER", subject)
                self.assertEqual(result["owner"], "T-457")

    def test_an_event_of_another_record_is_not_this_owner(self) -> None:
        self.write_record("AD-000001", ["E-1277", "E-2429"])
        result = R.resolve(
            self.root,
            self.event_finding("E-300"),
            self.board({"T-457": ("## TODO", "accepted debt E-2429", {})}),
        )
        self.assertEqual(result["code"], "NO_OWNER")
        self.assertEqual(result["candidates"], [])

    def test_distinct_scopes_do_not_merge(self) -> None:
        self.write_record("AD-000001", ["E-1277", "E-2429"])
        self.write_record("AD-000002", ["E-301", "E-302"])
        result = R.resolve(
            self.root,
            self.event_finding("E-1277"),
            self.board({"T-9": ("## TODO", "other scope E-301", {})}),
        )
        self.assertEqual(result["code"], "NO_OWNER")
        self.assertEqual(result["candidates"], [])

    def test_a_prefix_mention_is_not_an_event_identity(self) -> None:
        self.write_record("AD-000001", ["E-1277", "E-2429"])
        result = R.resolve(
            self.root,
            self.event_finding("E-1277"),
            self.board({"T-457": ("## TODO", "unrelated E-24290", {})}),
        )
        self.assertEqual(result["code"], "NO_OWNER")

    def test_two_live_owners_are_ambiguity_not_a_guess(self) -> None:
        self.write_record("AD-000001", ["E-1277", "E-2429"])
        result = R.resolve(
            self.root,
            self.event_finding("E-1277"),
            self.board({
                "T-457": ("## TODO", "accepted debt E-2429", {}),
                "T-458": ("## BLOCKED", "", {"blocker": "HELD -- E-1277"}),
            }),
        )
        self.assertEqual(result["code"], "AMBIGUOUS")
        self.assertIsNone(result["owner"])
        self.assertEqual(result["live"], ["T-457", "T-458"])

    def test_a_done_owner_is_history_not_a_queue_slot(self) -> None:
        self.write_record("AD-000001", ["E-1277", "E-2429"])
        result = R.resolve(
            self.root,
            self.event_finding("E-1277"),
            self.board({"T-457": ("## DONE", "accepted debt E-2429", {})}),
        )
        self.assertEqual(result["code"], "DONE_ONLY")
        self.assertIsNone(result["owner"])
        self.assertEqual(result["done"], ["T-457"])

    def test_a_blocked_owner_keeps_ownership_without_a_dead_claim(self) -> None:
        self.write_record("AD-000001", ["E-1277", "E-2429"])
        result = R.resolve(
            self.root,
            self.event_finding("E-1277"),
            self.board({
                "T-457": (
                    "## BLOCKED",
                    "accepted debt E-2429",
                    {"blocker": "WAIT_USER_DECISION -- E-2429 belongs to the debt"},
                )
            }),
        )
        self.assertEqual(result["code"], "ROUTED_TO_OWNER")
        self.assertEqual(result["owner"], "T-457")
        self.assertIs(result["owner_claimable"], False)
        self.assertTrue(result["owner_blocker"].startswith("WAIT_USER_DECISION"))
        self.assertIsNone(R.route_command(result))

    def test_a_corrupt_record_fails_safely(self) -> None:
        self.write_record("AD-000001", ["E-1277"], corrupt=True)
        result = R.resolve(
            self.root,
            self.event_finding("E-1277"),
            self.board({"T-457": ("## TODO", "accepted debt E-2429", {})}),
        )
        self.assertEqual(result["code"], "DEBT_EVIDENCE_UNREADABLE")
        self.assertIs(result["ok"], False)
        self.assertIsNone(result["owner"])
        self.assertIsNone(R.route_command(result))
        self.assertIn("AD-000001", result["detail"])

    def test_a_valid_record_beside_a_corrupt_one_still_routes(self) -> None:
        self.write_record("AD-000001", ["E-1277", "E-2429"])
        self.write_record("AD-000002", ["E-500"], corrupt=True)
        result = R.resolve(
            self.root,
            self.event_finding("E-1277"),
            self.board({"T-457": ("## TODO", "accepted debt E-2429", {})}),
        )
        self.assertEqual(result["code"], "ROUTED_TO_OWNER")
        self.assertEqual(result["owner"], "T-457")

    def test_no_registry_is_ordinary_absence_not_a_refusal(self) -> None:
        result = R.resolve(
            self.root,
            self.event_finding("E-1277"),
            self.board({"T-457": ("## TODO", "accepted debt E-2429", {})}),
        )
        self.assertEqual(result["code"], "NO_OWNER")
        self.assertIs(result["ok"], True)

    def test_a_record_of_another_lineage_proves_nothing(self) -> None:
        path = self.write_record("AD-000001", ["E-1277", "E-2429"])
        record = json.loads(path.read_text(encoding="utf-8"))
        record["project_lineage"] = "lineage-ffffffffffffffffffffffffffffffff"
        body = {k: v for k, v in record.items() if k != "integrity_digest"}
        record["integrity_digest"] = AD._integrity_digest(body)
        path.write_text(json.dumps(record), encoding="utf-8")
        result = R.resolve(
            self.root,
            self.event_finding("E-1277"),
            self.board({"T-457": ("## TODO", "accepted debt E-2429", {})}),
        )
        self.assertEqual(result["code"], "DEBT_EVIDENCE_UNREADABLE")
        self.assertIsNone(result["owner"])


class AdmissionIdentityTests(unittest.TestCase):
    """T-2221: admission reads ONE identity, and ambiguity is not a guess."""

    def test_conflicting_identities_are_reported_together(self) -> None:
        identities = R.admission_identities(
            "source receipts -- active receipt SRC-014: INVALID",
            "source_receipt_missing_contract SRC-015",
        )
        self.assertEqual(identities, ["SRC-014", "SRC-015"])
        # A single-identity read would silently admit a repair for one of them.
        self.assertIsNone(R.admission_subject(
            "source receipts -- active receipt SRC-014: INVALID",
            "source_receipt_missing_contract SRC-015",
        ))

    def test_the_event_finding_rendering_is_an_identity(self) -> None:
        self.assertEqual(
            R.admission_identities(f"{AD.RULE_ID} E-1277"), ["E-1277"]
        )
        self.assertEqual(
            R.admission_identities("", f"{AD.RULE_ID} E-02429"), ["E-2429"]
        )

    def test_prose_that_mentions_an_event_is_not_an_identity(self) -> None:
        for text in (
            "please look at E-1277 while repairing the ledger",
            "E-1277 needs a decision",
            "an unrelated rule E-1277",
        ):
            with self.subTest(text=text):
                self.assertEqual(R.admission_identities(text), [])

    def test_receipt_text_matching_is_symmetric(self) -> None:
        board = {
            "T-9": {
                "id": "T-9",
                "section": "## TODO",
                "description": f"[P1] {AD.RULE_ID} E-1277",
                "fields": {"verify": "proof"},
            }
        }
        # The same finding text arriving in the request verify must match too.
        self.assertEqual(
            R.receipt_text_owners(board, "unrelated title", f"{AD.RULE_ID} E-1277"),
            ["T-9"],
        )

    def test_two_exact_text_owners_are_ambiguous(self) -> None:
        board = {
            tid: {
                "id": tid,
                "section": "## TODO",
                "description": f"{AD.RULE_ID} E-1277",
                "fields": {},
            }
            for tid in ("T-9", "T-10")
        }
        self.assertEqual(R.receipt_text_owners(board, f"{AD.RULE_ID} E-1277"), ["T-9", "T-10"])
        self.assertIsNone(R.receipt_text_owner(board, "E-1277", f"{AD.RULE_ID} E-1277"))


if __name__ == "__main__":
    unittest.main()
