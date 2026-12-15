"""Deferred conformance refresh resumes without a second operator command.

The finish writer persists the repair route before the host deadline can expire.
The iteration verdict treats that recoverable route as executable work, and the
native host directive carries the same typed action into its successor turn.
"""

from __future__ import annotations

import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import saipen as CLI  # noqa: E402
import test_continue_chain as chain  # noqa: E402
import test_t1412_conformance_truth as fixtures  # noqa: E402
from saipen_engine import audit_manifest, operations, state as S  # noqa: E402
from test_hermetic_env import isolate_host_session  # noqa: E402


def setUpModule():
    isolate_host_session()


class DeferredContinuationTests(fixtures.T1412Base):
    def project(self):
        root = self.make_project("deferred-doctor", state=fixtures._ROUTER_STATE)
        self.assertTrue(audit_manifest.ensure(root)["ok"])
        return root

    def ship_project(self):
        root = self.project()
        added = operations.ticket_add(root, "tester", "P1", "fixture work", [], "fixture passes")
        self.assertTrue(added.ok, added.to_dict())
        ticket = added.data["ticket"]
        claimed = operations.apply_claim(root, ticket, "tester", explicit=True)
        self.assertTrue(claimed.ok, claimed.to_dict())
        chain.ContinueChainTests._advance_to_ship(self, root, ticket)
        fixtures.write_receipt(root, "PASS")
        return root, ticket

    def invoke(self, root, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            rc = CLI.main(["--project-root", str(root), "--json", *args])
        return rc, json.loads(output.getvalue())

    def test_finish_persists_the_deferred_validate_action(self):
        root, ticket = self.ship_project()
        fixtures.write_receipt(root, "PASS", source_head="old", source_fp="old")
        self.assertEqual(fixtures.C.conformance_decision(root)["status"], "STALE_PASS")
        result = operations.finish_ticket(root, ticket, "tester")
        self.assertTrue(result.ok, result.to_dict())
        self.assertEqual(result.data["next_action"], "saipen validate")
        state = S.parse_state(
            (root / ".saipen/STATE.md").read_text(encoding="utf-8")
        )
        self.assertEqual(state["next_action"], "saipen validate")

    def test_host_bounded_finish_defers_without_launching_validation(self):
        root, _ticket = self.ship_project()
        output = io.StringIO()
        with mock.patch.object(CLI, "_validate") as validator, redirect_stdout(output):
            rc = CLI._next_action(root, True, fallthrough_to_improve=True, host_bounded=True)
        self.assertEqual(rc, 1)
        result = json.loads(output.getvalue())
        self.assertEqual(result["canonical_next_command"], "saipen validate")
        self.assertEqual(result["doctor"]["stage"], "DEFERRED")
        self.assertEqual([step["operation"] for step in result["continue_trace"]], ["ticket_done"])
        validator.assert_not_called()
        state = S.parse_state(
            (root / ".saipen/STATE.md").read_text(encoding="utf-8")
        )
        self.assertEqual(state["next_action"], "saipen validate")

    def test_restart_executes_the_persisted_action_and_resumes(self):
        root, _ticket = self.ship_project()
        output = io.StringIO()
        with mock.patch.object(CLI, "_validate") as validator, redirect_stdout(output):
            rc = CLI._next_action(root, True, fallthrough_to_improve=True, host_bounded=True)
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(output.getvalue())["doctor"]["stage"], "DEFERRED")
        validator.assert_not_called()
        rc, result = self.invoke(root, "continue")
        self.assertEqual(rc, 0, result)
        self.assertEqual(result["action"], "saipen crew", result)
        self.assertEqual(result["doctor"]["stage"], "RESUMING")
        self.assertEqual(result["doctor"]["status_after"], "CURRENT_PASS")
        self.assertTrue(fixtures.C.conformance_decision(root)["healthy"])
        rc, final = self.invoke(root, "continue")
        self.assertEqual(rc, 0, final)
        self.assertNotEqual(final.get("canonical_next_command"), "saipen validate", final)
        from saipen_engine.iteration_verdict import project_iteration_verdict
        verdict = project_iteration_verdict(root)
        self.assertNotEqual(verdict["continuation_command"], "saipen validate", verdict)

    def test_iteration_verdict_carries_the_persisted_repair(self):
        from saipen_engine.iteration_verdict import project_iteration_verdict

        root, _ticket = self.ship_project()
        result = operations.finish_ticket(root, _ticket, "tester")
        self.assertTrue(result.ok, result.to_dict())
        verdict = project_iteration_verdict(root)
        self.assertEqual(verdict["decision"], "AUTO_KICK", verdict)
        self.assertTrue(verdict["executable_action_remains"], verdict)
        self.assertFalse(verdict["operator_due"], verdict)
        self.assertEqual(verdict["continuation_command"], "saipen validate")

    def test_native_directive_executes_validate_then_bounded_continue(self):
        import importlib.util

        guard_path = TOOLS.parent / "extensions" / "adapters" / "zaicode" / "saipen-guard.py"
        spec = importlib.util.spec_from_file_location("deferred_zaicode_guard", guard_path)
        guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
        directive = guard._iteration_directive(
            {
                "canonical_task": "none",
                "phase": "DONE",
                "decision": "AUTO_KICK",
                "continuation_command": "saipen validate",
            },
            {
                "operation": "validate.run",
                "semantics": "observation",
                "arguments": {},
            },
        )
        self.assertIn("saipen validate --json", directive)
        self.assertIn("saipen continue --json --host-bounded", directive)
        self.assertLess(directive.index("saipen validate"), directive.index("saipen continue"))


if __name__ == "__main__":
    unittest.main()
