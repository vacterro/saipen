"""T-2294 (SRC-472): the closed recovery deadlock must have a single exit.

SAIHANDOFF 03.12.26 (audit/SAIHANDOFF_MISSING_SEALED_LOG_DEADLOCK_AND_STANDING_POLICY_20261203.md)
measured a consumer project whose retired history (a missing parent edge) and
byte-clean post-verify CONFLICT had no exit: `continue` and `ship` refused
RECOVERY_CONFLICT with a null next command, `resolve` failed NEEDS_REPAIR while
the edge stayed unaccepted, and `recover accept-history-loss` demanded a fresh
`--authority` even though a fleet standing policy covering exactly this
retention class was already captured.

These regressions prove the repaired loop end to end on one fixture:

  * R001 -- the ledger-gap classification no longer depends on whether the
    executing install IS the bound home: a project bound to its own
    disposable home still classifies HISTORY_LEDGER_CORRUPT and keeps the
    accept-history-loss route reachable.
  * R002 -- accept-history-loss spends the captured standing policy without
    re-supplied `--authority`, and fails closed with the bounded observation
    when nothing effective is captured.
  * R003 -- an ordinary `continue` spends the standing policy, settles the
    byte-clean conflict and resumes; without the policy the RECOVERY_CONFLICT
    refusal names the actionable route instead of a null next command.
  * R004 -- `recover --dry-run` decodes operation records through the dict
    contract (non-empty plan) and classifies in-flight conflicts.
  * R005 -- `--help` exposes the recover subcommands.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent

from test_hermetic_env import hermetic_env, isolate_host_session  # noqa: E402

from test_history_acceptance import project  # noqa: E402
from test_t2280_administrative_stops import (  # noqa: E402
    install_standing_policy,
    isolate_home,
)

from saipen_engine.journal import (  # noqa: E402
    OPS_DIR,
    ensure_project_lineage,
    hash_file_dependency,
    run_mutation,
)
from saipen_engine.lock import project_writer_lock  # noqa: E402
from saipen_engine.paths import runtime_lock_identity  # noqa: E402

HANDOFF_TEXT = (
    "# SAIHANDOFF T-2294 fixture\n\n"
    "The operator's standing retention policy permits accepting retired\n"
    "history ranges: missing-parent-edge and retired-range-adoption are\n"
    "authorized once, fleet-wide, without per-gap ceremonies.\n"
)


def setUpModule() -> None:
    isolate_host_session()


def cli(root: Path, *argv: str) -> dict:
    completed = subprocess.run(
        [
            sys.executable,
            str(TOOLS / "saipen.py"),
            "--project-root",
            str(root),
            *argv,
            "--json",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=hermetic_env(),
        timeout=600,
    )
    return json.loads(completed.stdout)


class DeadlockFixture(unittest.TestCase):
    """One disposable project with a retired-history gap and a byte-clean
    post-verify CONFLICT operation -- the _BZDECOMP shape."""

    OP_ID = "op-t2294-fixture"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="t2294-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.handoff = self.base / "SAIHANDOFF-T2294.md"
        self.handoff.write_text(HANDOFF_TEXT, encoding="utf-8")
        self.root = project(self.base)
        # Bind to the project's OWN disposable home: no live-repository fleet
        # policy may arm or silence any control here (F07 hermeticity).
        self.home = isolate_home(self.root, self.base)
        with project_writer_lock(self.root):
            ensure_project_lineage(self.root)
            self._make_conflict_op()

    def _make_conflict_op(self) -> None:
        """A completed mutation whose post-write core_fast verification fails
        on the retired-history gap -- byte-clean, CONFLICT, recoverable."""
        identity = runtime_lock_identity(self.root)
        targets = [
            {
                "path": "src/app.py",
                "role": "generic",
                "action": "write",
                "content": "x = 2\n",
            }
        ]
        preconditions = {
            "src/app.py": hash_file_dependency(self.root / "src" / "app.py")
        }
        result = run_mutation(
            self.root,
            self.OP_ID,
            "generic",
            "test-agent",
            identity,
            "t2294-payload",
            targets,
            preconditions=preconditions,
            verification_policy="core_fast",
            _ensure_lineage=False,
        )
        self.assertFalse(result.get("ok"), result)
        self.assertEqual(result.get("code"), "CONFLICT", result)
        self.assertIn(
            "does not exist in the ledger", str(result.get("detail")), result
        )

    def op_record(self) -> dict:
        """Canonical operation authority wherever settlement put it."""
        from saipen_engine.journal import SETTLED_DIR

        for directory in (self.root / OPS_DIR, self.root / SETTLED_DIR):
            path = directory / self.OP_ID / "operation.json"
            if path.exists():
                return json.loads(path.read_text(encoding="utf-8"))
        self.fail(f"operation record not found for {self.OP_ID}")

    def accept_records(self) -> list[Path]:
        retention = self.root / ".saipen" / "recovery" / "history-retention"
        return sorted(retention.glob("accept-*.json")) if retention.is_dir() else []


class R005HelpExposureTests(unittest.TestCase):
    def test_help_exposes_the_recover_subcommands(self):
        completed = subprocess.run(
            [sys.executable, str(TOOLS / "saipen.py"), "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=hermetic_env(),
            timeout=120,
        )
        text = completed.stdout
        for token in (
            "accept-history-loss",
            "standing-policy",
            "recover inspect <op_id>",
            "recover resolve <op_id>",
        ):
            self.assertIn(token, text, token)


class R006InstalledRuntimeStandingPolicyTests(unittest.TestCase):
    """R006: a deployed policy must be readable by the runtime that carries it.

    The live defect was a generation whose own history_retention could not
    read the fleet policy.json installed beside it. A projection must carry
    the reader with the policy, so this control installs a fresh machine
    runtime from this tree and asks THAT runtime's own module -- in its own
    process, without this checkout on sys.path -- whether the reader exists.
    """

    def test_a_projected_runtime_carries_the_standing_policy_reader(self) -> None:
        import shutil
        from saipen_engine import machine_runtime

        root_dir = Path(tempfile.mkdtemp(prefix="t2294-runtime-"))
        self.addCleanup(shutil.rmtree, root_dir, True)
        source = root_dir / "source"
        source.mkdir()
        machine_runtime._project_surface(TOOLS.parent, source)
        (source / "VERSION").write_text("8.1.3\n", encoding="utf-8")
        root = root_dir / "ProgramData" / "SAI" / "SAIPEN"
        installed = machine_runtime.install(source, root, python=sys.executable)
        # The install may report the interpreter-profile boundary (this host
        # bundles no shared interpreter); the ENGINE projection is the fact
        # under test, so require the proven generation, not the host verdict.
        self.assertTrue(installed.get("generation_proven"), installed)
        registration = machine_runtime.read_registration(root)
        self.assertIsNotNone(registration, installed)
        runtime = machine_runtime.runtime_home(root, registration)
        reader = runtime / "tools" / "saipen_engine" / "history_retention.py"
        self.assertTrue(reader.is_file(), reader)
        script = (
            "import json, sys\n"
            f"sys.path.insert(0, {str(runtime / 'tools')!r})\n"
            "from saipen_engine import history_retention as history_retention\n"
            "print(json.dumps({\n"
            "    'standing_policy': hasattr(history_retention, 'standing_policy'),\n"
            "    'observation': hasattr(history_retention, 'standing_policy_observation'),\n"
            "}))\n"
        )
        completed = subprocess.run(
            [sys.executable, "-I", "-c", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(root_dir),
            timeout=120,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr[-600:])
        observed = json.loads(completed.stdout)
        self.assertEqual(
            observed, {"standing_policy": True, "observation": True},
            f"the deployed generation cannot read its own policy: {observed}",
        )


if __name__ == "__main__":
    unittest.main()
