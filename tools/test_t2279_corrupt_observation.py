"""T-2279: corrupt recovery evidence no longer blinds read-only surfaces.

The measured defect (agent complaint, 01.12.26): ONE corrupt recovery
receipt made every agent-facing surface refuse --

    REFUSE [CORRUPT_JOURNAL]   status / brief / context cold / next /
                               continue --dry-run / recover / recover inspect

so a working agent read the protocol as "blocked by a damaged journal",
disengaged, and proceeded UNTRACKED with read-only work. `recover inspect`
-- the exact command the refusal text named as the way to look -- refused
with the same one-line error and showed nothing.

The fix keeps the fail-closed gate where it belongs (`recovery_preflight`
gates NEW MUTATIONS; `continue` and bare `recover` replay stay refused)
and makes every READ-ONLY surface tell the scoped truth instead:

  * status / brief / context cold/hot/audit render normally and carry a
    banner that states the exact scope -- new canonical writes only -- the
    corrupt op_ids, and the working `saipen recover inspect <id>` command;
  * the router classifies corrupt evidence as `recovery-corrupt` (distinct
    from pending/conflict) and names the inspection, never the replay;
  * `recover inspect` on corrupt evidence RETURNS the evidence: file
    inventory, the readable operation.json manifest, the decode refusal,
    and the operator-decision settlement framing.

Run standalone:
    python tools/test_t2279_corrupt_observation.py
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

SAIPEN_CLI = TOOLS / "saipen.py"

from saipen_engine import journal as J  # noqa: E402
from saipen_engine.paths import runtime_lock_identity  # noqa: E402
from test_fixture_support import CURRENT_STYLE_CONTRACT  # noqa: E402
from test_hermetic_env import isolate_host_session  # noqa: E402


def setUpModule() -> None:
    isolate_host_session()


_LOG = (
    "# Log\n"
    "- 14.09.26 00:00 [E-0001] [agent: tester] "
    f"[op: transition-{'a' * 32}] RUN: transition to SCOUT\n"
)
OP_ID = "op-t2279-corrupt"


def _project_bytes() -> bytes:
    return b"before\n"


def _targets() -> list[dict]:
    return [
        {
            "path": "work.txt",
            "role": "generic",
            "content": b"after\n",
            "before_hash": J.hash_bytes(b"before\n"),
            "after_hash": J.hash_bytes(b"after\n"),
        }
    ]


def _write_checkpoint(root: Path) -> None:
    (root / ".saipen" / "LOG.md").write_text(_LOG, encoding="utf-8")
    (root / ".saipen" / "STATE.md").write_text(
        "---\n"
        "phase: SCOUT\n"
        "task: T-001\n"
        'next_action: "PHASE SCOUT T-001"\n'
        'blocker: "none"\n'
        "transition_from: DONE\n"
        "saipen_version: 8\n"
        "schema_version: 3\n"
        "last_event: 1\n"
        "style_contract: " + CURRENT_STYLE_CONTRACT + "\n"
        "agent: tester\n"
        "mode: full\n"
        "updated: 2026-12-01T00:00:00Z\n"
        "execution_intent: normal\n"
        "---\n",
        encoding="utf-8",
    )
    (root / ".saipen" / "BOARD.md").write_text(
        "## DOING\n"
        "- [/] T-001 [P1] fix | verify: test | owner: tester | "
        "claim_time: 2026-12-01T00:00:00Z\n"
        "## TODO\n## DONE\n## BLOCKED\n",
        encoding="utf-8",
    )


def _plant_corrupt_receipt(root: Path) -> None:
    """ONE PREPARED operation whose sidecar the strict decoder refuses."""
    journal = J.Journal(root, OP_ID)
    journal.start("op", "probe", runtime_lock_identity(root), "t2279", _targets())
    (journal.dir / "progress.json").write_bytes(b"{not json")


def _make_project(*, corrupt: bool = True) -> Path:
    root = Path(tempfile.mkdtemp(prefix="t2279-corrupt-"))
    (root / ".saipen").mkdir()
    _write_checkpoint(root)
    (root / "work.txt").write_bytes(_project_bytes())
    if corrupt:
        _plant_corrupt_receipt(root)
    return root


def _tree_snapshot(root: Path) -> dict[str, bytes]:
    snap: dict[str, bytes] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            snap[str(path.relative_to(root))] = path.read_bytes()
    return snap


def _run_cli(root: Path, *args: str) -> subprocess.CompletedProcess:
    env = {**os.environ}
    env.pop("PWD", None)
    env.pop("OLDPWD", None)
    return subprocess.run(
        [sys.executable, str(SAIPEN_CLI), "--project-root", str(root), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=str(TOOLS.parent),
        timeout=600,
    )


class CorruptObservationFixture(unittest.TestCase):
    """One disposable project per test, holding ONE corrupt receipt."""

    def setUp(self) -> None:
        self.root = _make_project(corrupt=True)
        self.addCleanup(lambda: shutil.rmtree(self.root, ignore_errors=True))


class ObservationSurfacesRenderTests(CorruptObservationFixture):
    """The agent's eyes stay open under corrupt evidence."""

    def test_context_cold_renders_with_the_scoped_banner(self) -> None:
        from saipen_engine.context import context_cold

        result = context_cold(self.root)
        self.assertTrue(result.ok, result)
        surface = result.data["surface"]
        self.assertIn("recovery_corrupt: True", surface)
        self.assertIn(OP_ID, surface)
        self.assertIn(
            "corrupt evidence blocks new canonical writes only; "
            "read-only commands still work",
            surface,
        )
        self.assertIn(f"inspect: saipen recover inspect {OP_ID}", surface)
        self.assertIn("OPERATOR_DECISION_REQUIRED", surface)

    def test_context_hot_renders_with_the_scoped_banner(self) -> None:
        from saipen_engine.context import context_hot

        result = context_hot(self.root)
        self.assertTrue(result.ok, result)
        surface = result.data["surface"]
        self.assertIn("recovery_corrupt: True", surface)
        self.assertIn(f"corrupt_ops: {OP_ID}", surface)
        self.assertIn(
            "corrupt evidence blocks new canonical writes only; "
            "read-only commands still work",
            surface,
        )

    def test_context_audit_reports_the_corrupt_records(self) -> None:
        from saipen_engine.context import context_audit

        result = context_audit(self.root)
        self.assertTrue(result.ok, result)
        self.assertEqual(result.data["recovery_corrupt"], 1)
        self.assertEqual(result.data["corrupt_ops"][0]["op_id"], OP_ID)

    def test_brief_carries_the_corrupt_carrier(self) -> None:
        from saipen_engine.context import brief_projection

        result = brief_projection(self.root)
        self.assertTrue(result.ok, result)
        surface = result.data["surface"]
        self.assertIn(f"CORRUPT_EVIDENCE: {OP_ID}", surface)
        self.assertIn("blocks new canonical writes only", surface)
        self.assertIn(f"- INSPECT: saipen recover inspect {OP_ID}", surface)
        self.assertIn("- SETTLE: operator decision", surface)
        self.assertTrue(result.data["json"]["corrupt_evidence"])

    def test_status_renders_with_the_corrupt_banner(self) -> None:
        run = _run_cli(self.root, "status")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        out = run.stdout + run.stderr
        self.assertIn("phase: SCOUT", out)
        self.assertIn(
            "Recovery: CORRUPT evidence -- blocks new canonical writes only;"
            " read-only commands still work",
            out,
        )
        self.assertIn(f"inspect: saipen recover inspect {OP_ID}", out)
        self.assertIn("operator decision (OPERATOR_DECISION_REQUIRED)", out)

    def test_status_agent_view_carries_the_corrupt_facts(self) -> None:
        run = _run_cli(self.root, "status", "--view", "agent", "--json")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        payload = json.loads(run.stdout)
        # T-2089: the bounded envelope caps per-record fields, so the op id
        # rides the dedicated command field -- the routing identity an agent
        # needs is present, with `detail_ref` naming the full projection.
        self.assertTrue(payload["recovery_corrupt"])
        self.assertEqual(
            payload["corrupt_inspect_command"], f"saipen recover inspect {OP_ID}"
        )
        full = _run_cli(self.root, "status", "--json")
        self.assertEqual(
            json.loads(full.stdout)["corrupt_ops"][0]["op_id"], OP_ID
        )

    def test_next_names_the_working_inspection_not_a_self_loop(self) -> None:
        run = _run_cli(self.root, "next", "--json")
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        payload = json.loads(run.stdout)
        self.assertEqual(payload["code"], "CORRUPT_JOURNAL")
        self.assertEqual(payload["reason"], "recovery-corrupt")
        self.assertIn("read-only commands still work", payload["detail"])
        self.assertEqual(
            payload["inspect_command"], f"saipen recover inspect {OP_ID}"
        )
        self.assertTrue(payload["operator_decision_available"])
        # The named command is NOT the self-loop: it works (below).

    def test_the_named_inspection_actually_works(self) -> None:
        run = _run_cli(self.root, "recover", "inspect", OP_ID)
        out = run.stdout + run.stderr
        self.assertIn("evidence: ", out)
        self.assertIn("operation.json", out)
        self.assertIn("progress.json", out)
        self.assertIn("settle: operator decision (OPERATOR_DECISION_REQUIRED)", out)

    def test_recover_inspect_returns_the_evidence_inventory(self) -> None:
        decoded = J.inspect_op(self.root, OP_ID)
        self.assertFalse(decoded["ok"])
        self.assertEqual(decoded["op_id"], OP_ID)
        self.assertTrue(decoded["operator_decision_available"])
        evidence = decoded["evidence"]
        names = {item["name"] for item in evidence["files"]}
        self.assertIn("operation.json", names)
        self.assertIn("progress.json", names)
        # The manifest is the readable part of the receipt an operator needs.
        self.assertEqual(evidence["manifest"]["op_id"], OP_ID)
        self.assertEqual(evidence["manifest"]["status"], "PREPARED")
        self.assertIn("OPERATOR_DECISION_REQUIRED", evidence["settlement"])

    def test_observation_leaves_every_byte_untouched(self) -> None:
        before = _tree_snapshot(self.root)
        for command in (("status",), ("brief",), ("context", "cold"), ("next",)):
            run = _run_cli(self.root, *command)
            self.assertIn(run.returncode, (0, 1), run.stdout + run.stderr)
        self.assertEqual(_tree_snapshot(self.root), before)


class MutationsStayFailClosedTests(CorruptObservationFixture):
    """The corrupt-evidence partition for NEW WRITES is unchanged."""

    def test_recovery_preflight_still_refuses_new_mutations(self) -> None:
        preflight = J.recovery_preflight(self.root)
        self.assertFalse(preflight["ok"])
        self.assertEqual(preflight["code"], "CORRUPT_JOURNAL")
        self.assertEqual(preflight["op_ids"], [OP_ID])
        self.assertEqual(preflight["inspect_command"], f"saipen recover inspect {OP_ID}")
        self.assertIn("read-only commands still work", preflight["detail"])

    def test_continue_still_refuses_with_the_scoped_truth(self) -> None:
        run = _run_cli(self.root, "continue")
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        out = run.stdout + run.stderr
        self.assertIn("REFUSE [CORRUPT_JOURNAL]", out)
        self.assertIn("blocks new canonical writes", out)
        self.assertIn(f"next: saipen recover inspect {OP_ID}", out)

    def test_bare_recover_still_refuses_the_replay(self) -> None:
        run = _run_cli(self.root, "recover")
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        out = run.stdout + run.stderr
        self.assertIn("REFUSE [CORRUPT_JOURNAL]", out)
        self.assertIn(f"next: saipen recover inspect {OP_ID}", out)
        # Nothing was settled by the refusal: the receipt is still there.
        self.assertTrue((self.root / ".saipen" / "recovery" / "ops" / OP_ID).is_dir())

    def test_router_classifies_corrupt_away_from_pending(self) -> None:
        from saipen_engine.router import route_next, routing_failure_code

        state_text = (self.root / ".saipen" / "STATE.md").read_text(encoding="utf-8")
        board_text = (self.root / ".saipen" / "BOARD.md").read_text(encoding="utf-8")
        routed = route_next(
            state_text,
            board_text,
            [OP_ID],
            [],
            corrupt_ops=[OP_ID],
        )
        self.assertFalse(routed["ok"])
        self.assertEqual(routed["reason"], "recovery-corrupt")
        self.assertEqual(routing_failure_code(routed), "CORRUPT_JOURNAL")
        self.assertIn(f"saipen recover inspect {OP_ID}", routed["detail"])
        self.assertIn("read-only commands still work", routed["detail"])


class HealthyControlTests(unittest.TestCase):
    """A healthy journal keeps the exact clean shape: no banner, no fields."""

    def setUp(self) -> None:
        self.root = _make_project(corrupt=False)
        self.addCleanup(lambda: shutil.rmtree(self.root, ignore_errors=True))

    def test_status_has_no_corrupt_banner(self) -> None:
        run = _run_cli(self.root, "status")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertNotIn("Recovery: CORRUPT", run.stdout)

    def test_status_agent_view_stays_clean(self) -> None:
        run = _run_cli(self.root, "status", "--view", "agent", "--json")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        payload = json.loads(run.stdout)
        self.assertFalse(payload.get("recovery_corrupt"))
        self.assertNotIn("corrupt_inspect_command", payload)

    def test_cold_surface_stays_clean(self) -> None:
        from saipen_engine.context import context_cold

        result = context_cold(self.root)
        self.assertTrue(result.ok, result)
        self.assertIn("recovery_corrupt: False", result.data["surface"])
        self.assertIn("corrupt_ops: none", result.data["surface"])
        self.assertNotIn("blocks new canonical writes", result.data["surface"])


if __name__ == "__main__":
    unittest.main()
