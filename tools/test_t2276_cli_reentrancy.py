"""T-2276: `saipen.main` is re-entrant; per-invocation globals never leak.

Measured defect: an in-process `main(... --agent test-agent)` left
`_AGENT_OVERRIDE` set. The NEXT in-process call then routed its own fixture
under the foreign actor, skipped the conformance gate it should have hit, and
never reached the bounded-host auto-doctor -- so two T-1792 continuation tests
failed ONLY when the family suite ran them after a module that called the CLI
in-process. A one-shot CLI never notices; tests and embedded hosts always do.

The contract: after `main` returns, every per-invocation global is exactly what
it was before the call, and the next call still reaches the auto-doctor.
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import saipen as CLI  # noqa: E402
import test_t1412_conformance_truth as fixtures  # noqa: E402
import test_t1792_deferred_continuation as continuation  # noqa: E402


class MainReentrancyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._saved = {
            name: getattr(CLI, name, None) for name in CLI._MAIN_INVOCATION_GLOBALS
        }

    def tearDown(self) -> None:
        for name, value in self._saved.items():
            setattr(CLI, name, value)

    def test_an_in_process_call_restores_its_actor_and_roots(self) -> None:
        case = continuation.DeferredContinuationTests(
            "test_finish_persists_the_deferred_validate_action"
        )
        case.setUp()
        root, _ticket = case.ship_project()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = CLI.main(
                [
                    "status",
                    "--project-root",
                    str(root),
                    "--agent",
                    "leak-agent",
                    "--json",
                ]
            )
        self.assertIn(rc, (0, 1), out.getvalue()[:400])
        # The call itself is allowed to refuse (a foreign actor sees a foreign
        # live seat); what must never survive it is the acting-actor override.
        self.assertIsNone(CLI._AGENT_OVERRIDE, "the acting-actor override leaked")
        for name, value in self._saved.items():
            self.assertEqual(getattr(CLI, name, None), value, name)

    def test_the_next_call_still_reaches_the_bounded_doctor(self) -> None:
        """The exact regression: a leaking call must not disable the next one."""
        first = continuation.DeferredContinuationTests(
            "test_finish_persists_the_deferred_validate_action"
        )
        first.setUp()
        first_root, _ticket = first.ship_project()
        with contextlib.redirect_stdout(io.StringIO()):
            CLI.main(
                ["status", "--project-root", str(first_root), "--agent", "leak-agent", "--json"]
            )
        case = continuation.DeferredContinuationTests(
            "test_host_bounded_finish_defers_without_launching_validation"
        )
        case.setUp()
        root, _ticket = case.ship_project()
        fixtures.write_receipt(root, "PASS", source_head="old", source_fp="old")
        self.assertEqual(
            fixtures.C.conformance_decision(root)["status"], "STALE_PASS"
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = CLI._next_action(
                root, True, fallthrough_to_improve=True, host_bounded=True
            )
        self.assertEqual(rc, 1)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload.get("canonical_next_command"), "saipen validate")
        self.assertEqual((payload.get("doctor") or {}).get("stage"), "DEFERRED")


if __name__ == "__main__":
    unittest.main()
