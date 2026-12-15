"""T-2222: source-receipt findings keep identity; admission refuses duplicates.

The field defect (SAITULS, 2026-11-26): conformance reported

    active receipt SRC-014: INVALID
    active receipt SRC-014 has no Work Contract

Both messages fell through the rule table as `unclassified/global`, so
`finding_ownership` answered UNKNOWN, `conformance._repair_actions` selected
`saipen ticket add`, and a continuation proposed a NEW ticket (T-403) for a
finding T-396/T-143 already own. The proposal was not executed.

The repair has two layers, and this module pins both:

* classify the two renderings as first-class source-receipt rules with the
  canonical subject (source / SRC-014), keeping their identities distinct so
  two independent problems never collapse into one;
* resolve existing ownership (intake projection, declared receipts, family)
  BEFORE any Work is proposed, and refuse an equivalent admission at the
  ticket-add boundary under the same lock/journal plan -- including a repeated
  continue re-proposing text a live ticket already carries.

What must still work: a genuinely new/independent finding, a different source
id, and a DONE-only history all stay admissible; untrusted prose never becomes
an identity.
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import conformance as C  # noqa: E402
from saipen_engine import finding_ownership  # noqa: E402
from saipen_engine import finding_route as R  # noqa: E402
from saipen_engine import findings  # noqa: E402
from saipen_engine import intake  # noqa: E402
from saipen_engine import operations  # noqa: E402
import test_t1412_conformance_truth as fixtures  # noqa: E402
from test_hermetic_env import isolate_host_session  # noqa: E402

INVALID = "active receipt SRC-014: INVALID"
NO_CONTRACT = "active receipt SRC-014 has no Work Contract"

BOARD_OWNER = """# BOARD

## DOING

## TODO

## BLOCKED
- [ ] T-143 [P0] completion wave linked to the source | verify: tranche complete | blocker: ACTIVE_DEPENDENCY:T-142 -- waits on T-142

## DONE
"""

BOARD_OWNER_AND_SPECIFIC = """# BOARD

## DOING

## TODO

## BLOCKED
- [ ] T-143 [P0] completion wave linked to the source | verify: tranche complete | blocker: ACTIVE_DEPENDENCY:T-142 -- waits on T-142
- [ ] T-396 [P1] source receipts -- active receipt SRC-014: INVALID | verify: source receipt resolved | source_receipts: SRC-014 | blocker: PHYSICAL_ACTION_REQUIRED: SRC-014 body absent

## DONE
"""

BOARD_CLAIMABLE_OWNER = """# BOARD

## DOING

## TODO
- [ ] T-143 [P0] completion wave linked to the source | verify: tranche complete

## BLOCKED

## DONE
"""

BOARD_EVENT_OWNER = """# BOARD

## DOING

## TODO
- [ ] T-457 [P1] accepted legacy debt E-2429 | verify: the debt scope is repaired

## BLOCKED

## DONE
"""

BOARD_EVENT_OWNER_BLOCKED = """# BOARD

## DOING

## TODO

## BLOCKED
- [ ] T-457 [P1] accepted legacy debt E-2429 | verify: the debt scope is repaired | blocker: WAIT_USER_DECISION -- operator owns the debt

## DONE
"""


def write_event_debt(root: Path, events: list[str], *, corrupt: bool = False) -> Path:
    """T-2221 fixture: one validated accepted-debt record for event subjects."""
    from saipen_engine import accepted_debt as AD

    directory = root / AD.ACCEPTED_DEBT_DIR
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "AD-000001.json"
    if corrupt:
        path.write_text("{not json", encoding="utf-8")
        return path
    body = {
        "schema_version": AD.SCHEMA_VERSION,
        "record_id": "AD-000001",
        "kind": "accepted_legacy_debt",
        "project_identity": str(root).lower(),
        "project_lineage": AD.project_lineage_identity(root),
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


def setUpModule() -> None:
    isolate_host_session()


def problems(*messages: str) -> list[dict]:
    return [findings.classify("problem", message) for message in messages]


def project_with(board: str, *, index: dict | None = None) -> Path:
    root = Path(tempfile.mkdtemp(prefix="t2222-"))
    (root / ".saipen").mkdir()
    (root / ".saipen" / "BOARD.md").write_text(board, encoding="utf-8")
    (root / ".saipen" / "IDENTITY.md").write_text(
        "---\nproject_lineage: lineage-0123456789abcdef0123456789abcdef\n---\n",
        encoding="utf-8",
    )
    if index is not None:
        (root / ".saipen" / "intake").mkdir()
        (root / ".saipen" / "intake" / "index.json").write_text(
            json.dumps(index), encoding="utf-8"
        )
    return root


def intake_index(*, linked: str | None = "T-143") -> dict:
    entry = {"source_sha256": "e227ab66" + "0" * 56}
    if linked:
        entry["linked_work"] = linked
    return {
        "schema_version": intake.SCHEMA_VERSION,
        "active": {"SRC-014": entry},
        "tombstones": {},
        "next_id": 15,
    }


class ClassificationTests(unittest.TestCase):
    def test_each_message_keeps_its_source_identity(self) -> None:
        first = findings.classify("problem", INVALID)
        second = findings.classify("problem", NO_CONTRACT)
        self.assertEqual((first["rule_id"], first["subject_kind"], first["subject_id"]),
                         ("source_receipt_active_invalid", "source", "SRC-014"))
        self.assertEqual((second["rule_id"], second["subject_kind"], second["subject_id"]),
                         ("source_receipt_missing_contract", "source", "SRC-014"))
        self.assertNotEqual(first["finding_key"], second["finding_key"])
        self.assertEqual(finding_ownership.owner_class(first["rule_id"]), "ENGINE_INTERNAL")
        self.assertEqual(finding_ownership.owner_class(second["rule_id"]), "ENGINE_INTERNAL")

    def test_both_problems_survive_together(self) -> None:
        both = problems(INVALID, NO_CONTRACT)
        self.assertEqual(len(both), 2)
        self.assertEqual(len({item["finding_key"] for item in both}), 2)
        self.assertEqual({item["subject_id"] for item in both}, {"SRC-014"})

    def test_the_legacy_integrity_renderings_still_classify(self) -> None:
        legacy = findings.classify(
            "problem", "active receipt SRC-014 contract/coverage invalid: missing"
        )
        self.assertEqual(legacy["rule_id"], "source_receipt_active_invalid")
        self.assertEqual(legacy["subject_id"], "SRC-014")


class OwnershipTests(unittest.TestCase):
    def test_linked_source_work_owns_the_subject_without_a_body(self) -> None:
        root = project_with(BOARD_OWNER, index=intake_index())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        tickets = {"T-143": {"section": "## BLOCKED", "fields": {}}}
        resolved = R.resolve(root, {"subject_id": "SRC-014", "rule_id": ""}, tickets)
        self.assertEqual(resolved["code"], "ROUTED_TO_OWNER")
        self.assertEqual(resolved["owner"], "T-143")
        self.assertEqual(resolved["linkage"], R.LINKAGE_SOURCE)

    def test_declared_receipt_work_owns_the_subject(self) -> None:
        tickets = {"T-396": {"section": "## BLOCKED",
                             "fields": {"source_receipts": "SRC-014"}}}
        resolved = R.resolve(Path("."), {"subject_id": "SRC-014", "rule_id": ""}, tickets)
        self.assertEqual(resolved["code"], "ROUTED_TO_OWNER")
        self.assertEqual(resolved["owner"], "T-396")
        self.assertEqual(resolved["linkage"], R.LINKAGE_DECLARED)

    def test_two_live_claimants_are_reported_ambiguous(self) -> None:
        root = project_with(BOARD_OWNER, index=intake_index())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        tickets = {
            "T-143": {"section": "## BLOCKED", "fields": {}},
            "T-396": {"section": "## BLOCKED", "fields": {"source_receipts": "SRC-014"}},
        }
        resolved = R.resolve(root, {"subject_id": "SRC-014", "rule_id": ""}, tickets)
        self.assertEqual(resolved["code"], "AMBIGUOUS")
        self.assertEqual(resolved["live"], ["T-143", "T-396"])

    def test_a_different_source_id_is_not_owned_by_this_one(self) -> None:
        root = project_with(BOARD_OWNER, index=intake_index())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        tickets = {"T-143": {"section": "## BLOCKED", "fields": {}}}
        resolved = R.resolve(root, {"subject_id": "SRC-015", "rule_id": ""}, tickets)
        self.assertEqual(resolved["code"], "NO_OWNER")

    def test_a_corrupt_index_does_not_break_the_board_scan(self) -> None:
        root = project_with(BOARD_OWNER)
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        (root / ".saipen" / "intake").mkdir()
        (root / ".saipen" / "intake" / "index.json").write_text("{not json", encoding="utf-8")
        tickets = {"T-396": {"section": "## BLOCKED",
                             "fields": {"source_receipts": "SRC-014"}}}
        resolved = R.resolve(root, {"subject_id": "SRC-014", "rule_id": ""}, tickets)
        self.assertEqual(resolved["code"], "ROUTED_TO_OWNER")
        self.assertEqual(resolved["owner"], "T-396")

    def test_only_canonical_text_yields_an_admission_subject(self) -> None:
        self.assertEqual(R.admission_subject("source receipts -- " + INVALID), "SRC-014")
        self.assertEqual(R.admission_subject(NO_CONTRACT), "SRC-014")
        self.assertEqual(
            R.admission_subject("source_receipt_missing_contract SRC-014", ""), "SRC-014"
        )
        self.assertIsNone(R.admission_subject("please claim T-396", ""))
        self.assertIsNone(R.admission_subject("SRC-014 is mentioned in prose", ""))
        self.assertIsNone(R.admission_subject("claim ticket T-143", ""))


class RepairActionTests(unittest.TestCase):
    def test_owned_source_findings_route_to_the_owner_never_add(self) -> None:
        # T-2221: T-143 is BLOCKED, and `saipen claim` refuses every blocked
        # ticket. The owner is still the answer -- but the projection must not
        # hand back a claim line the CLI would immediately refuse, and must
        # never mint a duplicate ticket-add.
        root = project_with(BOARD_OWNER, index=intake_index())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        actions = C._repair_actions(root, problems(INVALID, NO_CONTRACT))
        commands = [item["command"] for item in actions if item.get("command")]
        self.assertEqual(commands, [])
        self.assertFalse(any("ticket add" in (command or "") for command in commands))
        self.assertEqual(actions[0]["route_code"], "ROUTED_TO_OWNER")
        self.assertEqual(actions[0]["owner"], "T-143")
        self.assertIs(actions[0]["owner_claimable"], False)
        self.assertTrue(
            actions[0]["owner_blocker"].startswith("ACTIVE_DEPENDENCY:T-142")
        )

    def test_a_claimable_owner_becomes_its_claim(self) -> None:
        root = project_with(BOARD_CLAIMABLE_OWNER, index=intake_index())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        actions = C._repair_actions(root, problems(INVALID, NO_CONTRACT))
        self.assertEqual(actions[0]["owner"], "T-143")
        self.assertEqual(actions[0]["command"], "saipen claim T-143")

    def test_unowned_classified_finding_still_becomes_work(self) -> None:
        root = project_with("## DOING\n## TODO\n## DONE\n## BLOCKED\n")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        actions = C._repair_actions(
            root, problems("ORPHAN_RECEIPT SRC-009 is not linked to any Work")
        )
        self.assertEqual(actions[0]["route_code"], "NO_OWNER")
        self.assertTrue(actions[0]["command"].startswith("saipen ticket add "))

    def test_a_done_owner_does_not_block_a_new_requirement(self) -> None:
        root = project_with("## DOING\n## TODO\n## DONE\n## BLOCKED\n")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        actions = C._repair_actions(
            root, problems("active receipt SRC-014: INVALID")
        )
        self.assertTrue(actions[0]["command"].startswith("saipen ticket add "))

    def test_an_unknown_rule_without_owner_creates_no_work(self) -> None:
        root = project_with("## DOING\n## TODO\n## DONE\n## BLOCKED\n")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        actions = C._repair_actions(root, problems("unmapped rule fired on nothing"))
        self.assertEqual(actions[0]["owner_class"], "UNKNOWN")
        self.assertIsNone(actions[0]["command"])

    def test_an_unknown_rule_with_owner_but_no_claimable_move(self) -> None:
        # T-2221/C: an unclassified rule can still HAVE a known owner. When
        # that owner is not claimable, the projection keeps the ownership and
        # stays silent -- it must not convert UNKNOWN into a ticket-add loop.
        root = project_with(BOARD_EVENT_OWNER_BLOCKED)
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        write_event_debt(root, ["E-1277", "E-2429"])
        finding = {
            "rule_id": "unmapped_event_rule",
            "subject_kind": "event",
            "subject_id": "E-1277",
            "finding_key": "cafebabecafebabe",
        }
        actions = C._repair_actions(root, [finding])
        self.assertEqual(actions[0]["owner_class"], "UNKNOWN")
        self.assertEqual(actions[0]["route_code"], "ROUTED_TO_OWNER")
        self.assertEqual(actions[0]["owner"], "T-457")
        self.assertIs(actions[0]["owner_claimable"], False)
        self.assertIsNone(actions[0]["command"])

    def test_the_projection_writes_nothing(self) -> None:
        root = project_with(BOARD_OWNER, index=intake_index())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        before = (root / ".saipen" / "BOARD.md").read_bytes()
        C._repair_actions(root, problems(INVALID, NO_CONTRACT))
        self.assertEqual((root / ".saipen" / "BOARD.md").read_bytes(), before)


class AdmissionTests(fixtures.T1412Base):
    def add(
        self,
        root: Path,
        description: str,
        *,
        dry_run: bool = False,
        verify: str = "the subject is repaired",
    ):
        return operations.ticket_add(
            root, "tester", "P1", description, [], verify, dry_run=dry_run,
        )

    def test_an_owned_source_admits_no_duplicate(self) -> None:
        root = self.make_project("t2222-owned", board=BOARD_OWNER)
        (root / ".saipen" / "intake").mkdir()
        (root / ".saipen" / "intake" / "index.json").write_text(
            json.dumps(intake_index()), encoding="utf-8"
        )
        before = (root / ".saipen" / "BOARD.md").read_bytes()
        result = self.add(root, "source receipts -- " + INVALID)
        self.assertFalse(result.ok, result.to_dict())
        self.assertEqual(result.code, "DUPLICATE_WORK_OWNED")
        self.assertEqual(result.data.get("owner"), "T-143")
        # T-2221: T-143 is BLOCKED, so no dead claim line is advertised; the
        # blocker that actually refuses the claim travels with the refusal.
        self.assertIsNone(result.data.get("canonical_next_command"))
        self.assertTrue(
            result.data.get("owner_blocker", "").startswith("ACTIVE_DEPENDENCY:T-142")
        )
        self.assertEqual((root / ".saipen" / "BOARD.md").read_bytes(), before)

    def test_declared_receipt_ownership_refuses_admission(self) -> None:
        root = self.make_project("t2222-declared", board=BOARD_OWNER_AND_SPECIFIC)
        result = self.add(root, NO_CONTRACT)
        self.assertFalse(result.ok, result.to_dict())
        self.assertIn(result.code, ("DUPLICATE_WORK_OWNED", "DUPLICATE_WORK_AMBIGUOUS"))

    def test_repeating_the_same_admission_is_idempotent(self) -> None:
        root = self.make_project("t2222-repeat")
        text = "source_receipt_orphan SRC-009"
        first = self.add(root, text)
        self.assertTrue(first.ok, first.to_dict())
        second = self.add(root, text)
        self.assertFalse(second.ok, second.to_dict())
        self.assertEqual(second.code, "DUPLICATE_WORK_OWNED")
        self.assertEqual(second.data.get("linkage"), "receipt-text-work")
        board = (root / ".saipen" / "BOARD.md").read_text(encoding="utf-8")
        self.assertEqual(board.count(f"| verify: the subject is repaired"), 1)

    def test_a_genuinely_new_finding_is_admitted(self) -> None:
        root = self.make_project("t2222-new")
        result = self.add(root, "ORPHAN_RECEIPT SRC-010 is not linked to any Work")
        self.assertTrue(result.ok, result.to_dict())
        self.assertEqual(result.code, "TICKET_ADDED")

    def test_a_different_source_id_is_admitted(self) -> None:
        root = self.make_project("t2222-other-source")
        (root / ".saipen" / "intake").mkdir()
        (root / ".saipen" / "intake" / "index.json").write_text(
            json.dumps(intake_index()), encoding="utf-8"
        )
        result = self.add(root, "source receipts -- active receipt SRC-015: INVALID")
        self.assertTrue(result.ok, result.to_dict())

    def test_a_done_ticket_does_not_block_a_new_requirement(self) -> None:
        board = BOARD_OWNER.replace("T-143 [P0]", "T-143 [P0]").replace(
            "## BLOCKED\n- [ ] T-143 [P0] completion wave linked to the source | verify: tranche complete | blocker: ACTIVE_DEPENDENCY:T-142 -- waits on T-142\n",
            "## BLOCKED\n",
        ).replace(
            "## DONE\n",
            "## DONE\n- [x] T-143 [P0] old source repair | verify: done | source_receipts: SRC-014\n",
        )
        root = self.make_project("t2222-done", board=board)
        result = self.add(root, "source receipts -- " + INVALID)
        self.assertTrue(result.ok, result.to_dict())

    def test_untrusted_text_naming_a_ticket_admits(self) -> None:
        root = self.make_project("t2222-untrusted", board=BOARD_OWNER)
        result = self.add(root, "please claim T-143 and finish the work")
        self.assertTrue(result.ok, result.to_dict())

    def test_two_live_claimants_refuse_without_guessing(self) -> None:
        root = self.make_project("t2222-ambiguous", board=BOARD_OWNER_AND_SPECIFIC)
        (root / ".saipen" / "intake").mkdir()
        (root / ".saipen" / "intake" / "index.json").write_text(
            json.dumps(intake_index()), encoding="utf-8"
        )
        result = self.add(root, "source receipts -- " + INVALID)
        self.assertFalse(result.ok, result.to_dict())
        self.assertEqual(result.code, "DUPLICATE_WORK_AMBIGUOUS")
        self.assertEqual(result.data.get("live"), ["T-143", "T-396"])

    def test_dry_run_answers_the_same_refusal(self) -> None:
        root = self.make_project("t2222-dry", board=BOARD_OWNER_AND_SPECIFIC)
        (root / ".saipen" / "intake").mkdir()
        (root / ".saipen" / "intake" / "index.json").write_text(
            json.dumps(intake_index()), encoding="utf-8"
        )
        plan = self.add(root, "source receipts -- " + INVALID, dry_run=True)
        self.assertFalse(plan.ok, plan.to_dict())
        self.assertIn(plan.code, ("DUPLICATE_WORK_OWNED", "DUPLICATE_WORK_AMBIGUOUS"))

    def test_a_board_change_between_plan_and_apply_refuses(self) -> None:
        root = self.make_project("t2222-race")
        real_apply = operations.apply_plan

        def racing_apply(project_root, plan):
            # An owner lands after the plan was computed. The plan's own
            # preconditions bind BOARD/LOG/STATE digests, so apply must refuse
            # rather than silently admit against a board the decision never saw.
            board_path = Path(project_root) / ".saipen" / "BOARD.md"
            text = board_path.read_text(encoding="utf-8")
            board_path.write_text(
                text.replace(
                    "## BLOCKED\n",
                    "## BLOCKED\n- [ ] T-900 [P1] owner appeared | verify: x\n",
                ),
                encoding="utf-8",
            )
            return real_apply(project_root, plan)

        with mock.patch.object(operations, "apply_plan", racing_apply):
            result = self.add(root, "ORPHAN_RECEIPT SRC-010 is not linked to any Work")
        self.assertFalse(result.ok, result.to_dict())
        board = (root / ".saipen" / "BOARD.md").read_text(encoding="utf-8")
        self.assertNotIn("ORPHAN_RECEIPT SRC-010", board)


    def allocate(self, root: Path, tid: str, event: int = 3) -> None:
        """Give the fixture board's pre-existing owner a canonical allocation."""
        log = root / ".saipen" / "LOG.md"
        log.write_text(
            log.read_text(encoding="utf-8")
            + f"- 19.09.26 21:02 [E-{event:03d}] [{tid}] DEC: fixture ticket allocation\n",
            encoding="utf-8",
        )
        state = root / ".saipen" / "STATE.md"
        state.write_text(
            state.read_text(encoding="utf-8").replace(
                "last_event: 2", f"last_event: {event}"
            ),
            encoding="utf-8",
        )

    def test_an_owned_event_admits_no_duplicate(self) -> None:
        # T-2221: the canonical event rendering is an identity, and the live
        # Work that carries any event of the same debt scope already owns it.
        root = self.make_project("t2222-event-owned", board=BOARD_EVENT_OWNER)
        write_event_debt(root, ["E-1277", "E-2429"])
        before = (root / ".saipen" / "BOARD.md").read_bytes()
        result = self.add(root, f"log_provenance_marker E-1277")
        self.assertFalse(result.ok, result.to_dict())
        self.assertEqual(result.code, "DUPLICATE_WORK_OWNED")
        self.assertEqual(result.data.get("owner"), "T-457")
        self.assertEqual(result.data.get("linkage"), "accepted-debt-scope")
        self.assertEqual((root / ".saipen" / "BOARD.md").read_bytes(), before)

    def test_prose_mentioning_an_event_is_still_admitted(self) -> None:
        # T-2221/D: deduplication is limited to canonical structured findings.
        # A normal user-authored requirement is never blocked by an event id in
        # its prose.
        root = self.make_project("t2222-event-prose", board=BOARD_EVENT_OWNER)
        self.allocate(root, "T-457")
        write_event_debt(root, ["E-1277", "E-2429"])
        result = self.add(root, "please inspect E-1277 while repairing the ledger")
        self.assertTrue(result.ok, result.to_dict())

    def test_an_event_outside_every_scope_is_admitted(self) -> None:
        root = self.make_project("t2222-event-new", board=BOARD_EVENT_OWNER)
        self.allocate(root, "T-457")
        write_event_debt(root, ["E-1277", "E-2429"])
        result = self.add(root, "log_provenance_marker E-900")
        self.assertTrue(result.ok, result.to_dict())

    def test_unreadable_debt_evidence_refuses_admission(self) -> None:
        root = self.make_project("t2222-event-corrupt", board=BOARD_EVENT_OWNER)
        write_event_debt(root, ["E-1277", "E-2429"], corrupt=True)
        before = (root / ".saipen" / "BOARD.md").read_bytes()
        result = self.add(root, "log_provenance_marker E-1277")
        self.assertFalse(result.ok, result.to_dict())
        self.assertEqual(result.code, "DUPLICATE_WORK_AMBIGUOUS")
        self.assertIn("accepted-debt", (result.message or "").lower())
        self.assertEqual((root / ".saipen" / "BOARD.md").read_bytes(), before)

    def test_two_identities_in_one_request_are_refused(self) -> None:
        root = self.make_project("t2222-two-identities")
        result = self.add(
            root,
            "source receipts -- active receipt SRC-014: INVALID",
            verify="source_receipt_missing_contract SRC-015",
        )
        self.assertFalse(result.ok, result.to_dict())
        self.assertEqual(result.code, "DUPLICATE_WORK_AMBIGUOUS")
        self.assertEqual(result.data.get("subjects"), ["SRC-014", "SRC-015"])


if __name__ == "__main__":
    unittest.main()
