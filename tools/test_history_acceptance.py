"""Owner-authorized history retirement: the measured deadlock and its exit.

SAIHANDOFF 30.11.26: the operator intentionally retired obsolete historical
artifacts. The active LOG then began at an event whose parent lived in a sealed
segment that no longer exists, and every canonical mutation refused
HISTORY_LEDGER_CORRUPT -- so the project could not record the work that repairs
it. The exit is an explicit retention boundary:

* only an owner-accepted missing parent edge is excused;
* surviving history stays byte-identical and no event is fabricated;
* duplicate ids, out-of-order events, illegal lines and a changed parent stay
  fully armed;
* a record is bound to the project lineage, a captured authority receipt and
  its own digest, and is ignored (fail-closed) when any binding breaks;
* the public recovery command is reachable while the strict reader refuses and
  is idempotent, so a cancelled response cannot duplicate the boundary.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))
from test_fixture_support import CURRENT_STYLE_CONTRACT  # noqa: E402
from test_hermetic_env import hermetic_env, isolate_host_session  # noqa: E402

from saipen_engine.paths import identity_file_content, new_project_lineage  # noqa: E402

HOME = TOOLS.parent


def setUpModule() -> None:
    isolate_host_session()


STATE = (
    "---\nphase: BUILD\ntask: T-1\nnext_action: \"PHASE BUILD T-1\"\nblocker: \"\"\n"
    "transition_from: SCOUT\nsaipen_version: 8\nschema_version: 3\nlast_event: {last}\n"
    "style_contract: " + CURRENT_STYLE_CONTRACT + "\nsaipen_home: \"{home}\"\nmode: full\n"
    "updated: 2026-11-30T00:00:00Z\nagent: test-agent\n---\n"
)
BOARD = (
    "## DOING\n- [/] T-1 [P1] retained-history fixture | verify: the exit runs "
    "| owner: test-agent | claim_time: 2026-11-30T00:00:00Z\n"
    "## TODO\n## DONE\n## BLOCKED\n"
)
#: The measured shape: the active LOG's first parent is retired, and the
#: surviving events are otherwise a legal contiguous chain.
GAP_LOG = (
    "- 30.11.26 10:00 [E-4055] [parent: E-4054] [agent: test-agent] "
    "[op: checkpoint-fixture] RUN: the first surviving event\n"
    "- 30.11.26 10:01 [E-4056] [parent: E-4055] [agent: test-agent] "
    "[op: checkpoint-fixture] RUN: the second surviving event\n"
)
GAP_LAST = 4056


def project(
    base: Path,
    log: str = GAP_LOG,
    last: int = GAP_LAST,
    *,
    receipts: tuple[str, ...] = ("SRC-1",),
) -> Path:
    root = base / "project"
    saipen = root / ".saipen"
    saipen.mkdir(parents=True)
    (saipen / "STATE.md").write_text(
        STATE.format(home=HOME.as_posix(), last=last), encoding="utf-8"
    )
    (saipen / "BOARD.md").write_text(BOARD, encoding="utf-8")
    (saipen / "LOG.md").write_text(log, encoding="utf-8")
    (saipen / "IDENTITY.md").write_text(
        identity_file_content(new_project_lineage()), encoding="utf-8"
    )
    intake = saipen / "intake"
    (intake / "active").mkdir(parents=True)
    index = {"schema_version": 1, "next_id": 99, "active": {}, "tombstones": {}}
    for receipt in receipts:
        index["active"][receipt] = {"linked_work": None, "source_sha256": "0" * 64}
        (intake / "active" / f"{receipt}.md").write_text(
            "# User request\n\noperator-authorized acceptance\n", encoding="utf-8"
        )
    (intake / "index.json").write_text(json.dumps(index), encoding="utf-8")
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    return root


def cli(root: Path, *argv: str) -> dict:
    completed = subprocess.run(
        [sys.executable, str(TOOLS / "saipen.py"), "--project-root", str(root), *argv, "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=hermetic_env(),
        timeout=600,
    )
    return json.loads(completed.stdout)


def accept(
    root: Path,
    authority: str | None = "SRC-1",
    dry_run: bool = False,
    authority_file: str | None = None,
) -> dict:
    from saipen_engine.history_retention import accept as _accept

    return _accept(
        root,
        "test-agent",
        authority=authority,
        dry_run=dry_run,
        authority_file=authority_file,
    ).to_dict()


def checkpoint(root: Path, text: str = "ordinary work") -> dict:
    from saipen_engine.operations import checkpoint as _checkpoint

    return _checkpoint(root, "test-agent", "RUN", "T-1", text).to_dict()


def records(root: Path) -> list[Path]:
    base = root / ".saipen" / "recovery" / "history-retention"
    return sorted(base.glob("*.json")) if base.is_dir() else []


class AcceptanceFixtureTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="histret-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name).resolve()

    def log_bytes(self, root: Path) -> bytes:
        return (root / ".saipen" / "LOG.md").read_bytes()

    def test_acceptance_is_idempotent(self) -> None:
        root = project(self.base)
        first = accept(root)
        self.assertTrue(first.get("ok"), first)
        second = accept(root)
        self.assertTrue(second.get("ok"), second)
        self.assertEqual(second.get("code"), "NO_HISTORY_GAP", second)
        self.assertEqual(len(records(root)), 1)

    def test_remaining_ledger_damage_stays_armed(self) -> None:
        duplicate = (
            "- 30.11.26 10:00 [E-4055] [parent: E-4054] [agent: a] [op: x] RUN: one\n"
            "- 30.11.26 10:01 [E-4055] [parent: E-4054] [agent: a] [op: x] RUN: two\n"
        )
        root = project(self.base, log=duplicate)
        refused = accept(root)
        self.assertFalse(refused.get("ok"), refused)
        self.assertEqual(refused.get("code"), "HISTORY_NOT_ACCEPTABLE", refused)
        self.assertEqual(records(root), [])
        # Even a legitimately accepted edge elsewhere does not excuse it.
        gap_root = project(self.base / "gap")
        self.assertTrue(accept(gap_root).get("ok"))
        out_of_order = (
            "- 30.11.26 10:00 [E-4055] [parent: E-4054] [agent: a] [op: x] RUN: one\n"
            "- 30.11.26 10:01 [E-4054] [parent: E-4053] [agent: a] [op: x] RUN: two\n"
        )
        broken = project(self.base / "order", log=out_of_order)
        self.assertEqual(checkpoint(broken).get("code"), "HISTORY_LEDGER_CORRUPT")

    def test_retired_range_bounds_only_historical_citations(self) -> None:
        from saipen_engine.retirement import retirement_history_errors

        record = {
            "retirement_event": "E-10",
            "evidence_bound_event": "E-10",
            "evidence": {"kind": "event", "ref": "E-9"},
        }
        events: dict = {}
        strict = retirement_history_errors("T-9", record, events)
        self.assertTrue(any("absent from LOG" in error for error in strict), strict)
        accepted = retirement_history_errors("T-9", record, events, retired_before=11)
        self.assertEqual(accepted, [], accepted)
        # A citation ABOVE the accepted boundary is still current corruption.
        above = retirement_history_errors("T-9", record, events, retired_before=5)
        self.assertTrue(any("absent from LOG" in error for error in above), above)

    def test_boundary_upgrade_for_a_pre_field_record(self) -> None:
        """An older acceptance still covers its edges; the range is recorded.

        The range is what lets historical citations be told apart from current
        damage, so a record written before the field existed is re-anchored
        once, idempotently, under the SAME operator authority."""
        from saipen_engine import history_retention

        root = project(self.base)
        legacy = {
            "schema_version": 1,
            "kind": history_retention.KIND,
            "project_lineage": history_retention._lineage(root),
            "accepted_at": "2026-11-30T00:00:00Z",
            "authority": "SRC-1",
            "last_event_at_acceptance": 4056,
            "accepted_edges": [{"child": 4055, "parent": 4054}],
            "observed_errors": ["E-4055 parent E-4054 does not exist in the ledger"],
            "history_complete": False,
            "note": "pre-field record",
        }
        legacy["record_sha256"] = history_retention._record_digest(legacy)
        target = root / ".saipen" / "recovery" / "history-retention"
        target.mkdir(parents=True)
        (target / "accept-legacy.json").write_text(
            json.dumps(legacy), encoding="utf-8"
        )
        upgraded = accept(root)
        self.assertTrue(upgraded.get("ok"), upgraded)
        self.assertEqual(upgraded.get("code"), "HISTORY_BOUNDARY_RECORDED", upgraded)
        self.assertEqual(upgraded.get("retired_before"), 4055)
        again = accept(root)
        self.assertEqual(again.get("code"), "NO_HISTORY_GAP", again)

    def test_retired_lifecycle_rule_boundaries(self) -> None:
        """A retired legacy row is history; a surviving cycle keeps the gate."""
        from saipen_engine.closure import retired_lifecycle_only

        adoption = [
            {
                "event": 25048,
                "ticket": "T-1302",
                "taxonomy": "DEC",
                "text": "DEC: ticket adopted under the operator's legacy decision",
            }
        ]
        self.assertTrue(retired_lifecycle_only(adoption, "T-1302", 24928))
        self.assertFalse(retired_lifecycle_only(adoption, "T-1302", None))
        with_cycle = adoption + [
            {
                "event": 25100,
                "ticket": "T-1302",
                "taxonomy": "RUN",
                "text": "transition to VERIFY -- x",
            }
        ]
        self.assertFalse(retired_lifecycle_only(with_cycle, "T-1302", 24928))
        # An event below the boundary is retired text, not a surviving cycle.
        below = [
            {
                "event": 12,
                "ticket": "T-1302",
                "taxonomy": "RUN",
                "text": "transition to VERIFY -- before the boundary",
            }
        ]
        self.assertTrue(retired_lifecycle_only(below, "T-1302", 24928))

    def test_cycle_predates_acceptance(self) -> None:
        from saipen_engine.history_retention import cycle_predates_acceptance

        root = project(self.base)
        self.assertFalse(cycle_predates_acceptance(root, "imp-x-20260810-1"))
        self.assertTrue(accept(root).get("ok"))
        self.assertTrue(cycle_predates_acceptance(root, "imp-x-20260810-1"))
        self.assertFalse(cycle_predates_acceptance(root, "imp-x-20991231-1"))
        self.assertFalse(cycle_predates_acceptance(root, "not-dated"))

    def test_resume_payload_carries_the_history_status(self) -> None:
        """`continue`/`next` is where an agent actually lands; it must answer."""
        root = project(self.base)
        self.assertTrue(accept(root).get("ok"))
        resumed = cli(root, "next")
        self.assertTrue(resumed.get("ok"), resumed)
        history = resumed.get("history") or {}
        self.assertEqual(history.get("history_status"), "PARTIAL_ACCEPTED", resumed)
        self.assertFalse(history.get("history_complete"), resumed)

    def test_status_reports_operational_truth_without_claiming_complete_history(
        self,
    ) -> None:
        root = project(self.base)
        self.assertTrue(accept(root).get("ok"))
        status = cli(root, "status")
        history = status.get("history") or {}
        self.assertEqual(history.get("history_status"), "PARTIAL_ACCEPTED", status)
        self.assertFalse(history.get("history_complete"), status)
        self.assertEqual(
            history["accepted_records"][0]["accepted_edges"],
            [{"child": 4055, "parent": 4054}],
        )


class AcceptanceConcurrencyTests(unittest.TestCase):
    """SAIHANDOFF VI §9 / B06-B07: semantic idempotence, proven.

    Atomic single-file publication never proved that two racing accepts of
    ONE boundary are ONE transaction: a timestamp-derived record name let
    both writers publish a duplicate. The name and the duplicate check are
    derived from the boundary CONTENT (lineage + retired range + exact
    edges), so racing writers converge on one file, and an interrupted
    acceptance resumes as ALREADY_ACCEPTED with no duplicate mutation.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="histret-race-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root = project(self.base)

    def _accept_argv(self) -> list[str]:
        return [
            sys.executable,
            str(TOOLS / "saipen.py"),
            "--project-root",
            str(self.root),
            "recover",
            "accept-history-loss",
            "--authority",
            "SRC-1",
            "--json",
        ]

    def test_b06_concurrent_identical_acceptance_is_one_transaction(self) -> None:
        """Two racing accepts of the same gap: both answer ok, exactly ONE
        durable record exists, and neither fabricates a duplicate boundary
        transaction regardless of how the writers interleave."""
        env = hermetic_env()
        processes = [
            subprocess.Popen(
                self._accept_argv(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
            )
            for _ in range(2)
        ]
        payloads = []
        for process in processes:
            out, _err = process.communicate(timeout=600)
            self.assertEqual(process.returncode, 0, out)
            payloads.append(json.loads(out))
        for payload in payloads:
            self.assertTrue(payload.get("ok"), payload)
            self.assertIn(
                payload.get("code"),
                # A racer that read the ledger before the other's commit
                # accepts; one that read after it sees the excused edge as
                # no gap at all. Both are one transaction, never a duplicate.
                {"HISTORY_LOSS_ACCEPTED", "ALREADY_ACCEPTED", "NO_HISTORY_GAP"},
                payload,
            )
        self.assertEqual(
            len(records(self.root)),
            1,
            "racing identical accepts converge on one boundary record",
        )

    def test_b07_an_interrupted_acceptance_resumes_without_duplicate_mutation(
        self,
    ) -> None:
        """A durable commit that survived an interruption is never repeated:
        the resumed decision answers ALREADY_ACCEPTED and the retention
        directory still holds exactly one record for the boundary."""
        first = subprocess.run(
            self._accept_argv(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=hermetic_env(),
            timeout=600,
        )
        self.assertEqual(first.returncode, 0, first.stdout)
        self.assertTrue(json.loads(first.stdout).get("ok"), first.stdout)
        resumed = subprocess.run(
            self._accept_argv(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=hermetic_env(),
            timeout=600,
        )
        again = json.loads(resumed.stdout)
        self.assertTrue(again.get("ok"), again)
        self.assertIn(
            again.get("code"),
            # The resumed decision answers ALREADY_ACCEPTED when it saw the
            # same unexcused edge, or NO_HISTORY_GAP when the accepted edge
            # is already excused on the read -- either way nothing changed.
            {"ALREADY_ACCEPTED", "NO_HISTORY_GAP"},
            again,
        )
        self.assertEqual(len(records(self.root)), 1)
        self.assertTrue(cli(self.root, "checkpoint", "RUN", "after resume").get("ok"))


if __name__ == "__main__":
    unittest.main()
