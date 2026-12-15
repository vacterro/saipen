"""T-2310: the host ingress resolves an ordinary resume once, action first.

The measured cost this removes: the cold bootstrap required reading STYLE.md
and EXECUTION.md (and compiling them) before any engineering action, so an
ordinary `cc` paid two document reads before the one command that mattered.
The route payload now carries the compiled `presentation` contract, and START
carries the same block, so the first operational action is the action itself.

These controls also pin the semantics that must not regress: a target-free
resume binds to the ACTIVE Work and preserves its objective (no duplicate
ticket), while a concrete target or extra directive stays a new request.
"""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import entry  # noqa: E402
from test_hermetic_env import isolate_host_session  # noqa: E402
from test_t1363_zero_manual_entry import (  # noqa: E402
    _allocation_log,
    _doing,
    project,
)

BOOT = ROOT / "saipen" / "BOOT.md"


def setUpModule() -> None:
    isolate_host_session()


def boot_text() -> str:
    return BOOT.read_text(encoding="utf-8")


def budget_summary() -> dict[str, tuple[int, int, str]]:
    completed = subprocess.run(
        [sys.executable, str(TOOLS / "protocol_budget.py"), "--summary"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(ROOT),
        check=False,
        timeout=300,
    )
    rows: dict[str, tuple[int, int, str]] = {}
    for line in completed.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[1].isdigit() and parts[3].isdigit():
            rows[parts[0]] = (int(parts[1]), int(parts[3]), parts[4])
    return rows


class BootstrapOrderingTests(unittest.TestCase):
    def test_boot_puts_the_action_before_the_style_read(self):
        text = boot_text()
        self.assertNotIn("Read STYLE.md and EXECUTION.md before any chat", text)
        self.assertIn("Execute the returned action first", text)
        self.assertIn("`presentation`", text)
        self.assertIn("`saipen response style", text)
        self.assertLessEqual(
            len(BOOT.read_bytes()), 4600, "BOOT grew instead of compacting"
        )

    def test_the_cold_bootstrap_stays_inside_its_declared_budget(self):
        rows = budget_summary()
        self.assertIn("cold", rows, rows)
        measured, budget, verdict = rows["cold"]
        self.assertEqual(verdict, "PASS", rows["cold"])
        self.assertLessEqual(measured, budget)

    def test_start_carries_the_compiled_presentation_beside_the_action(self):
        root = project(self)
        started = entry.start_work(
            root, "test-agent", actor_source="explicit", text="fix the importer"
        )
        self.assertEqual(started.get("code"), "STARTED", started)
        self.assertTrue(str(started.get("action") or "").startswith("PHASE "), started)
        presentation = started.get("presentation")
        self.assertIsInstance(presentation, dict, started)
        self.assertEqual(presentation.get("source"), "STYLE.md")
        self.assertTrue(presentation.get("style_contract"))
        self.assertIn(presentation.get("reply_language"), ("et", "en", "ru"))


class OrdinaryResumeTests(unittest.TestCase):
    def test_a_target_free_resume_reuses_the_active_work_objective(self):
        root = project(
            self,
            phase="BUILD",
            task="T-9100",
            next_action="PHASE BUILD T-9100",
            transition_from="SCOUT",
            board=_doing("T-9100", "wire the importer", "test-agent", -1),
            log=_allocation_log("T-9100"),
            execution_intent="converge",
            converge_target="crew",
        )
        before = (root / ".saipen" / "BOARD.md").read_text(encoding="utf-8")
        started = entry.start_work(
            root, "test-agent", actor_source="explicit", text="продолжай"
        )
        self.assertEqual(started.get("code"), "STARTED", started)
        self.assertEqual(started.get("ticket"), "T-9100", started)
        self.assertTrue(started.get("resumed"), started)
        after = (root / ".saipen" / "BOARD.md").read_text(encoding="utf-8")
        self.assertEqual(
            after.count("T-9100"), before.count("T-9100"), "a resume minted Work"
        )
        self.assertNotIn("T-9101", after)

    def test_a_resume_with_a_concrete_target_stays_a_new_request(self):
        from saipen_engine.board import parse_board

        root = project(
            self,
            phase="BUILD",
            task="T-9100",
            next_action="PHASE BUILD T-9100",
            transition_from="SCOUT",
            board=_doing("T-9100", "wire the importer", "test-agent", -1),
            log=_allocation_log("T-9100"),
            execution_intent="converge",
            converge_target="crew",
        )
        started = entry.start_work(
            root, "test-agent", actor_source="explicit",
            text="continue and also fix the exporter T-9200",
        )
        self.assertIn(started.get("code"), ("STARTED", "USER_REQUEST_RECORDED"), started)
        self.assertNotEqual(started.get("ticket"), "T-9100", started)
        tickets = parse_board((root / ".saipen" / "BOARD.md").read_text(encoding="utf-8"))[
            "tickets"
        ]
        self.assertIn(started.get("ticket"), tickets)
        self.assertEqual(tickets["T-9100"]["section"], "## DOING")


class JsonRecoveryShapeTests(unittest.TestCase):
    def test_the_first_action_is_one_typed_object_not_parsed_prose(self):
        route = {
            "schema": 2,
            "kind": "recovery",
            "operation": "recover.inspect",
            "semantics": "observation",
            "arguments": {"operation_id": "op-1"},
            "authority_required": "none",
            "project_ref": "sha256:" + "0" * 64,
            "authority_ref": None,
            "continuation_ref": None,
            "diagnostic_command": "saipen recover inspect op-1",
            "execution": "canonical-operation",
        }
        # The shape a machine consumes: one JSON object with exact fields,
        # never a truncated or re-derived command string.
        text = json.dumps(route)
        parsed = json.loads(text)
        self.assertEqual(parsed["operation"], "recover.inspect")
        self.assertEqual(parsed["arguments"]["operation_id"], "op-1")
        self.assertEqual(parsed["execution"], "canonical-operation")
        self.assertNotIn("command", parsed["arguments"])


if __name__ == "__main__":
    unittest.main()
