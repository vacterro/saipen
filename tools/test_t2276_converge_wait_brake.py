"""T-2276: a converge-conformance WAIT stops binding when its premise is gone.

Measured live: the finish that closed the batch persisted
`WAIT: blocked -- crew entry is refused by the conformance gate ...`. The gate
was then cleared (receipt CURRENT_PASS), the router recognised the stale
premise and routed the action the WAIT replaced -- but the brake kept binding
the old text, so every new `claim` was refused and the next ticket could not
start. An administrative line whose premise is resolved must not outrank
authorized work (SAIHANDOFF: a broken administrative mechanism must not
prevent its own authorized repair).

The brake now consults the SAME conformance decision the gate does:

* REMEDIATION_REQUIRED (CURRENT_FAIL on the current receipt) -> binds;
* HEALTHY or UNPROVEN (stale/not-run -- never a stop for a fresh project)
  -> does not bind;
* any other WAIT category keeps its existing binding.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import conformance, state  # noqa: E402

CONVERGE_STATE = {
    "phase": "HUNT",
    "task": "none",
    "next_action": state.CONVERGE_CREW_WAIT,
    "blocker": "",
    "execution_intent": "converge",
    "converge_target": "crew",
}


class ConvergeWaitBrakeTests(unittest.TestCase):
    def decision(self, disposition: str):
        return {"disposition": disposition, "status": "fixture"}

    def brake(self, state_dict: dict, disposition: str | None):
        with tempfile.TemporaryDirectory(prefix="t2276-brake-") as tmp:
            with mock.patch.object(
                conformance,
                "conformance_decision",
                return_value=self.decision(disposition) if disposition else {},
            ):
                return state.binding_brake(state_dict, root=Path(tmp))

    def test_a_current_fail_keeps_the_brake(self) -> None:
        brake = self.brake(
            CONVERGE_STATE, conformance.CONFORMANCE_DISPOSITION_REMEDIATION_REQUIRED
        )
        self.assertIsNotNone(brake, brake)
        self.assertEqual(brake[0], "wait", brake)

    def test_a_healthy_receipt_releases_the_brake(self) -> None:
        brake = self.brake(
            CONVERGE_STATE, conformance.CONFORMANCE_DISPOSITION_HEALTHY
        )
        self.assertIsNone(brake, brake)

    def test_an_unproven_receipt_releases_the_brake(self) -> None:
        """Stale/not-run is never a stop; the doctor revalidates once."""
        brake = self.brake(
            CONVERGE_STATE, conformance.CONFORMANCE_DISPOSITION_UNPROVEN
        )
        self.assertIsNone(brake, brake)

    def test_the_continue_variant_is_covered_too(self) -> None:
        state_dict = dict(CONVERGE_STATE, next_action=state.CONVERGE_CONTINUE_WAIT)
        self.assertIsNone(
            self.brake(state_dict, conformance.CONFORMANCE_DISPOSITION_HEALTHY)
        )
        self.assertIsNotNone(
            self.brake(
                state_dict,
                conformance.CONFORMANCE_DISPOSITION_REMEDIATION_REQUIRED,
            )
        )

    def test_other_wait_categories_are_unchanged(self) -> None:
        user_brake = dict(CONVERGE_STATE, next_action="WAIT: user brake -- stop here")
        brake = self.brake(user_brake, conformance.CONFORMANCE_DISPOSITION_HEALTHY)
        self.assertIsNotNone(brake, brake)
        self.assertEqual(brake[0], "wait", brake)


if __name__ == "__main__":
    unittest.main()
