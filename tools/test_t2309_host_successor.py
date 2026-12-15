"""T-2309: host successor dispatch honours a typed receipt, not a raw exit code.

The dispatch boundary used to treat every nonzero host-process exit as a
refusal, even when the same terminal output carried a structurally valid,
broker-verified acceptance receipt for THIS request. Real host CLIs commonly
schedule a successor and exit nonzero; the successor was discarded and the
campaign reported a dead host. This also pins the existing durable identity
guards: duplicate dispatch never invokes the host twice, truncated/non-JSON
output is never read as acceptance, and an explicit refusal payload stays a
refusal.
"""

from __future__ import annotations

import os
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import host_dispatch  # noqa: E402
from test_hermetic_env import force_rmtree, isolate_host_session  # noqa: E402

HOST_SCRIPT = textwrap.dedent(
    """
    import json
    import pathlib
    import sys

    counter = pathlib.Path(sys.argv[1])
    exit_code = int(sys.argv[2])
    mode = sys.argv[3] if len(sys.argv) > 3 else "accept"
    payload = json.loads(sys.argv[4])
    with counter.open("a", encoding="utf-8") as handle:
        handle.write("dispatch\\n")
    if mode == "truncated":
        sys.stdout.write('{"schema_version":1,"status":"HOST_ACC')
        raise SystemExit(exit_code)
    if mode == "refusal":
        sys.stdout.write(json.dumps({
            "ok": False, "status": "REFUSED", "detail": "the host declined this request"
        }))
        raise SystemExit(exit_code)
    receipt = {
        "schema_version": 1,
        "status": "HOST_ACCEPTED",
        "campaign_id": payload["campaign_id"],
        "iteration_id": payload["iteration_id"],
        "worker_generation": payload["worker_generation"],
        "idempotency_key": payload["idempotency_key"],
        "accepting_host": "zaicode-test",
        "project_lineage": payload["project_lineage"],
        "accepted_request_id": payload["idempotency_key"],
    }
    sys.stdout.write(json.dumps(receipt))
    raise SystemExit(exit_code)
    """
)


def setUpModule() -> None:
    isolate_host_session()


class HostSuccessorDispatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="t2309-host-"))
        self.addCleanup(force_rmtree, self.root)
        (self.root / ".saipen").mkdir(parents=True)
        (self.root / ".saipen" / "STATE.md").write_text(
            "---\nphase: BUILD\ntask: T-2309\n---\n", encoding="utf-8"
        )
        self.script = self.root / "fake-host.py"
        self.script.write_text(HOST_SCRIPT, encoding="utf-8")
        self.counter = self.root / "calls.txt"

    def _command(self, exit_code: int, mode: str = "accept") -> str:
        return (
            f'"{sys.executable}" "{self.script}" "{self.counter}" {exit_code} {mode}'
        )

    def _dispatch(self, payload: dict, command: str) -> dict:
        env_patch = mock.patch.dict(
            os.environ,
            {"HOST_SCHEDULER_DISPATCH_CMD": command, "HOST_DISPATCH_ENDPOINT": ""},
            clear=False,
        )
        broker_patch = mock.patch.object(
            host_dispatch, "_broker_verified_receipt", return_value=True
        )
        with env_patch, broker_patch:
            return host_dispatch.dispatch_next_turn(
                self.root, payload, print_advisory=False
            )

    def _calls(self) -> int:
        if not self.counter.is_file():
            return 0
        return len(self.counter.read_text(encoding="utf-8").splitlines())

    def _payload(self) -> dict:
        return host_dispatch.build_dispatch_payload(
            self.root, campaign_id="campaign-t2309", iteration_id=7
        )

    def test_a_nonzero_exit_carrying_a_legitimate_receipt_is_accepted(self):
        payload = self._payload()
        outcome = self._dispatch(payload, self._command(3))
        self.assertTrue(outcome["ok"], outcome)
        self.assertTrue(outcome["dispatched"], outcome)
        self.assertEqual(outcome["status"], "HOST_ACCEPTED", outcome)
        self.assertEqual(outcome["returncode"], 3, outcome)
        self.assertEqual(self._calls(), 1)

    def test_a_duplicate_dispatch_never_invokes_the_host_twice(self):
        payload = self._payload()
        command = self._command(0)
        first = self._dispatch(payload, command)
        second = self._dispatch(payload, command)
        self.assertEqual(first["status"], "HOST_ACCEPTED", first)
        self.assertEqual(second["status"], "ALREADY_DISPATCHED", second)
        self.assertFalse(second["dispatched"], second)
        self.assertEqual(self._calls(), 1, "the host ran exactly once")

    def test_truncated_terminal_output_is_never_acceptance(self):
        payload = self._payload()
        nonzero = self._dispatch(payload, self._command(4, "truncated"))
        self.assertFalse(nonzero["ok"], nonzero)
        self.assertEqual(nonzero["status"], "REFUSED", nonzero)

        other = host_dispatch.build_dispatch_payload(
            self.root, campaign_id="campaign-t2309", iteration_id=8
        )
        zero = self._dispatch(other, self._command(0, "truncated"))
        self.assertFalse(zero["ok"], zero)
        self.assertEqual(zero["status"], "ACCEPTANCE_UNVERIFIED", zero)

    def test_an_explicit_refusal_payload_stays_a_refusal(self):
        payload = self._payload()
        outcome = self._dispatch(payload, self._command(5, "refusal"))
        self.assertFalse(outcome["ok"], outcome)
        self.assertEqual(outcome["status"], "REFUSED", outcome)
        self.assertEqual(self._calls(), 1)


if __name__ == "__main__":
    unittest.main()
