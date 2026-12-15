"""T-2234: a parsing artifact with no Source can be retired as INVALID_INVOCATION.

Four rows (T-1321/T-1195/T-1172/T-1155) carry the canonical non-work
classification event but no `source_receipts`: they were minted by an
accidental CLI invocation, so there is no Source to integrity-check. The
retirement route required a receipt anyway and refused every one of them,
which is why the rows survived as "no canonical route retires a Work row".

The fix: `INVALID_INVOCATION` is authorized by its canonical non-work
classification event; the receipt requirement remains for every other system
correction and for ordinary retirements. A receipt, when present, is still
validated exactly as before.
"""

from __future__ import annotations

import datetime as dt
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from test_fixture_support import CURRENT_STYLE_CONTRACT  # noqa: E402
from saipen_engine.board import parse_board  # noqa: E402
from saipen_engine.journal import ensure_project_lineage  # noqa: E402
from saipen_engine.operations import retire_ticket, ticket_move  # noqa: E402

AGENT = "tester"


class NonWorkRetirementTests(unittest.TestCase):
    def make_project(self) -> Path:
        base = Path(tempfile.mkdtemp(prefix="t2234-nonwork-"))
        self.addCleanup(lambda: shutil.rmtree(base, ignore_errors=True))
        project = base / "project"
        (project / ".saipen").mkdir(parents=True)
        now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        (project / ".saipen" / "STATE.md").write_text(
            "---\n"
            "phase: BUILD\n"
            "task: T-7\n"
            'next_action: "PHASE BUILD T-7"\n'
            'blocker: ""\n'
            "transition_from: SCOUT\n"
            "saipen_version: 8\n"
            "schema_version: 3\n"
            "last_event: 1\n"
            f"style_contract: {CURRENT_STYLE_CONTRACT}\n"
            f'saipen_home: "{str(ROOT).replace(chr(92), chr(92) * 2)}"\n'
            f"agent: {AGENT}\n"
            "requires:\n  - filesystem\n  - python\n"
            "mode: full\n"
            f'updated: "{now}"\n'
            "---\n",
            encoding="utf-8",
        )
        (project / ".saipen" / "BOARD.md").write_text(
            "## DOING\n"
            f"- [/] T-7 [P0] Real project Work | verify: the real acceptance | "
            f"owner: {AGENT} | claim_time: {now}\n"
            "## TODO\n"
            "- [ ] T-9 [P1] --help | verify: --help is complete\n"
            "## DONE\n## BLOCKED\n",
            encoding="utf-8",
        )
        (project / ".saipen" / "LOG.md").write_text(
            f"- 26.11.26 00:00 [E-001] [T-7] [agent: {AGENT}] RUN: fixture -> PASS\n",
            encoding="utf-8",
        )
        ensure_project_lineage(project)
        return project

    def classify_non_work(self, project: Path) -> str:
        """The canonical classification event, written by the real block route."""
        moved = ticket_move(
            project,
            "block",
            "T-9",
            AGENT,
            "INVALID_INVOCATION -- accidental 'saipen goal --help' CLI probe parsed as goal text",
        )
        self.assertTrue(moved.ok, moved.to_dict())
        text = (project / ".saipen" / "LOG.md").read_text(encoding="utf-8")
        for line in text.splitlines():
            if "[T-9]" in line and "INVALID_INVOCATION" in line and "ticket block" in line:
                return line.split("[E-")[1].split("]")[0]
        self.fail("canonical non-work event not written")

    def retirement(self, project: Path, event: str, reason: str = "INVALID_INVOCATION"):
        return retire_ticket(
            project,
            "T-9",
            AGENT,
            reason=reason,
            evidence=f"E-{event}",
            authority="",
        )

    def test_a_canonical_non_work_event_authorizes_retirement_without_a_receipt(self):
        project = self.make_project()
        event = self.classify_non_work(project)
        retired = self.retirement(project, event)
        self.assertTrue(retired.ok, retired.to_dict())
        board = parse_board((project / ".saipen" / "BOARD.md").read_text(encoding="utf-8"))
        self.assertNotIn("T-9", board["tickets"])
        self.assertFalse(any(
            t.get("section") == "## DONE" and ticket == "T-9"
            for ticket, t in board["tickets"].items()
        ))
        archive = project / ".saipen" / "archive" / "retired" / "T-9.json"
        self.assertTrue(archive.is_file())
        self.assertIn("INVALID_INVOCATION", archive.read_text(encoding="utf-8"))

    def test_without_the_classification_event_retirement_still_refuses(self):
        project = self.make_project()
        refused = self.retirement(project, "001")
        self.assertFalse(refused.ok, refused.to_dict())
        self.assertEqual(refused.code, "RETIREMENT_AUTHORITY_REQUIRED", refused.to_dict())

    def test_a_false_authority_correction_still_requires_its_receipt(self):
        project = self.make_project()
        event = self.classify_non_work(project)
        refused = self.retirement(project, event, reason="FALSE_AUTHORITY_PROJECTION")
        self.assertFalse(refused.ok, refused.to_dict())
        self.assertEqual(refused.code, "RETIREMENT_AUTHORITY_REQUIRED", refused.to_dict())

    def test_an_ordinary_retirement_still_requires_operator_authority(self):
        project = self.make_project()
        event = self.classify_non_work(project)
        refused = self.retirement(project, event, reason="MISROUTED_PROJECT_BINDING")
        self.assertFalse(refused.ok, refused.to_dict())
        self.assertEqual(refused.code, "RETIREMENT_AUTHORITY_REQUIRED", refused.to_dict())


if __name__ == "__main__":
    unittest.main()
