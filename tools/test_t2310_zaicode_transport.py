"""T-2310: ZAICODE's installed successor transport is real, not synthetic.

T-2010 recorded `HOST_CAPABILITY_MISSING: ZAICODE successor-turn scheduler
transport is missing`. That finding is stale for the installed host: its own
bundle parses a Stop hook answer, maps `continue: true` (or `decision: block`)
onto `stopShouldContinue`, injects the hook's `additionalContext` into message
history and runs another model request in the same session, bounded to three
consecutive continuations (`shouldContinueAfterStopHooks`).

These controls use the ACTUAL installed artifacts:

* the running ZAICODE app's own `resources/glm/zcode.cjs` (read-only source
  proof of the transport contract), and
* the installed `saipen-guard.py` named by the live ZAICODE config, executed
  as the host executes it, against a real AUTO_KICK project.

The guard's answer is the dispatch: exact operation, typed arguments, and the
one host reminder. No synthetic host process and no mocked broker are used.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import iteration_verdict as IV  # noqa: E402
from test_campaign_continuation_assessment import _format_state  # noqa: E402
from test_hermetic_env import isolate_host_session  # noqa: E402

INSTALL_DIR = Path(
    os.environ.get("ZCODE_WINDOWS_APP_INSTALL_DIR")
    or Path.home() / "AppData" / "Local" / "Programs" / "ZCode"
)
HOST_BUNDLE = INSTALL_DIR / "resources" / "glm" / "zcode.cjs"
CONFIG = Path.home() / ".zcode" / "cli" / "config.json"
REPO_GUARD = ROOT / "extensions" / "adapters" / "zaicode" / "saipen-guard.py"


def setUpModule() -> None:
    isolate_host_session()


def installed_stop_command() -> list[str] | None:
    """The command the live host runs for Stop, as configured."""
    try:
        config = json.loads(CONFIG.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    events = ((config.get("hooks") or {}).get("events") or {}).get("Stop") or []
    for group in events:
        for hook in group.get("hooks") or []:
            command = hook.get("command")
            args = hook.get("args") or []
            if isinstance(command, str) and any("saipen-guard" in str(a) for a in args):
                return [command, *[str(a) for a in args]]
    return None


def stop_event(project: Path, *, reentry: bool = False, preview: str = "done") -> dict:
    return {
        "hook_event_name": "Stop",
        "cwd": str(project),
        "session_id": "zaicode-transport-t2310",
        "stop_hook_active": reentry,
        "last_assistant_message": preview,
    }


def run_stop(command: list[str], project: Path, **kwargs) -> dict:
    proc = subprocess.run(
        command,
        input=json.dumps(stop_event(project, **kwargs)),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(ROOT),
        check=False,
        timeout=180,
    )
    text = (proc.stdout or "").strip()
    try:
        answer = json.loads(text) if text else None
    except json.JSONDecodeError:
        answer = {"raw": text}
    if not isinstance(answer, dict):
        raise AssertionError(f"the installed guard answered no object: {proc.stdout!r}")
    return answer


class InstalledHostContractTests(unittest.TestCase):
    def test_the_running_host_bundle_implements_stop_continuation(self):
        if not HOST_BUNDLE.is_file():
            raise unittest.SkipTest(f"the installed ZAICODE bundle is not here: {HOST_BUNDLE}")
        source = HOST_BUNDLE.read_text(encoding="utf-8", errors="replace")
        for marker in (
            "stop_hook_active",
            "stopShouldContinue",
            "shouldContinueAfterStopHooks",
            "runStopHooks",
            "additionalContext",
        ):
            self.assertIn(marker, source, marker)
        # The continuation is bounded: a successive kick count is compared to
        # a literal ceiling in the same predicate, and the loop increments it.
        self.assertRegex(
            source, r"stopShouldContinue===!0&&[^;]{0,160}<\s*[A-Za-z0-9_$]+"
        )
        self.assertIn("stopHookContinuationCount", source)

    def test_the_live_config_runs_the_current_guard_for_stop(self):
        command = installed_stop_command()
        if command is None:
            raise unittest.SkipTest(f"the live ZAICODE config names no Stop guard: {CONFIG}")
        self.assertIn("zaicode", command)
        guard = next((Path(a) for a in command if a.endswith("saipen-guard.py")), None)
        self.assertIsNotNone(guard, command)
        self.assertTrue(guard.is_file(), guard)
        self.assertEqual(
            hashlib.sha256(guard.read_bytes()).hexdigest(),
            hashlib.sha256(REPO_GUARD.read_bytes()).hexdigest(),
            "the installed Stop guard is not the current artifact",
        )


class AutoKickTransportTests(unittest.TestCase):
    def setUp(self) -> None:
        command = installed_stop_command()
        if command is None:
            raise unittest.SkipTest("the live ZAICODE config names no Stop guard")
        self.command = command
        self.base = Path(tempfile.mkdtemp(prefix="t2310-transport-"))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.project = self.base / "project"
        saipen = self.project / ".saipen"
        saipen.mkdir(parents=True)
        (saipen / "LOG.md").write_text(
            "- 25.10.26 12:00 [E-100] [agent: tester] RUN: fixture -> PASS\n",
            encoding="utf-8",
        )
        self.write_board()
        self.write_state("BUILD", "T-1618", '"PHASE BUILD T-1618"')

    def write_board(self) -> None:
        (self.project / ".saipen" / "BOARD.md").write_text(
            "## DOING\n"
            "- [/] T-1618 [P1] Active work | owner: tester | "
            "claim_time: 2026-10-25T12:00:00Z\n"
            "## TODO\n## DONE\n## BLOCKED\n",
            encoding="utf-8",
        )

    def write_state(self, phase: str, task: str, next_action: str) -> None:
        (self.project / ".saipen" / "STATE.md").write_text(
            _format_state(phase=phase, task=task, next_action=next_action),
            encoding="utf-8",
        )

    def test_a_real_auto_kick_project_yields_the_exact_successor_action(self):
        verdict = IV.project_iteration_verdict(self.project)
        self.assertEqual(verdict["decision"], "AUTO_KICK", verdict)
        self.assertTrue(verdict["executable_action_remains"])
        envelope = verdict["action_envelope"]
        self.assertEqual(envelope["operation"], "continue.phase")

        answer = run_stop(self.command, self.project)
        self.assertTrue(answer.get("ok"), answer)
        self.assertTrue(answer.get("kick"), answer)
        self.assertTrue(answer.get("continue"), answer)
        self.assertEqual(answer.get("operation"), envelope["operation"], answer)
        self.assertEqual(answer.get("arguments"), envelope["arguments"], answer)
        reminder = str(answer.get("additionalContext") or "")
        self.assertIn("operation=continue.phase", reminder)
        self.assertIn("never parse prose", reminder)
        self.assertIn("Do not report goal completion", reminder)

    def test_a_duplicate_stop_reentry_without_progress_is_bounded(self):
        first = run_stop(self.command, self.project, reentry=False)
        self.assertTrue(first.get("kick"), first)
        state_before = (self.project / ".saipen" / "STATE.md").read_bytes()
        second = run_stop(self.command, self.project, reentry=True)
        self.assertFalse(second.get("kick"), second)
        self.assertEqual(second.get("code"), "SAIPEN_ITERATION_NO_PROGRESS")
        self.assertEqual((self.project / ".saipen" / "STATE.md").read_bytes(), state_before)

    def test_restart_rebuilds_the_same_pending_action(self):
        first = run_stop(self.command, self.project)
        self.assertTrue(first.get("kick"), first)
        # A new host process holds no memory: the cache is the only local
        # state, and it is not authority. Removing it (restart) and rewriting
        # the canonical STATE bytes must rebuild the identical typed action
        # from canonical memory.
        cache = self.project / ".saipen" / "cache" / "host-iteration.json"
        if cache.is_file():
            cache.unlink()
        state_path = self.project / ".saipen" / "STATE.md"
        state_path.write_bytes(state_path.read_bytes())
        second = run_stop(self.command, self.project, reentry=False)
        self.assertEqual(first.get("operation"), second.get("operation"))
        self.assertEqual(first.get("arguments"), second.get("arguments"))

    def test_an_explicit_operator_gate_is_a_stop_not_a_kick(self):
        self.write_state("DONE", "none", '"saipen continue"')
        (self.project / ".saipen" / "BOARD.md").write_text(
            "## DOING\n## TODO\n## DONE\n## BLOCKED\n", encoding="utf-8"
        )
        verdict = IV.project_iteration_verdict(self.project)
        self.assertNotEqual(verdict["decision"], "AUTO_KICK", verdict)
        answer = run_stop(self.command, self.project)
        self.assertFalse(answer.get("kick"), answer)
        self.assertNotEqual(answer.get("iteration"), "AUTO_KICK")

    def test_truncated_terminal_previews_do_not_change_machine_dispatch(self):
        truncated = run_stop(
            self.command,
            self.project,
            preview='{"schema_version":1,"status":"HOST_ACC',
        )
        normal = run_stop(self.command, self.project, preview="a finished answer")
        self.assertTrue(truncated.get("kick"), truncated)
        self.assertEqual(truncated.get("operation"), normal.get("operation"))
        self.assertEqual(truncated.get("arguments"), normal.get("arguments"))


if __name__ == "__main__":
    unittest.main()
