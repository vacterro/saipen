"""T-2189: Antigravity + ZAICODE guard parity for wrapped `_grant_file` and goal-management verbs.

Two real defects reproduced from live host adapters:

1. Both `extensions/adapters/antigravity/saipen-guard.py` and
   `extensions/adapters/zaicode/saipen-guard.py` checked
   `if len(tokens) == 2 and tokens[0].lower() == "saipen":` in `_grant_file()`.
   When an operator prefixed the canonical CLI form with a host wrapper such as
   `/goal saipen goal authorize --file capsule.json`, stripping the outer
   wrapper left 5 tokens (`["saipen", "goal", "authorize", "--file", "capsule.json"]`),
   so `len(tokens) == 2` was always false and `_grant_file()` returned `None`,
   downgrading an explicit grant into `start`/`continue`.

2. `extensions/adapters/antigravity/saipen-guard.py` classified every
   `saipen goal <management-verb>` (`propose`, `status`, `list`, `eval`,
   `replenish`, `pause`, `resume`, `add`) as `action="start"` and sealed +
   admitted a pending ingress envelope in `_handle_pre_invocation()`. Goal
   management commands must never be sealed as `start` or `goal`, must never
   admit ingress, and must never renew a tripped safety valve.
"""

from __future__ import annotations

import ast
import importlib.util
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
REPO = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import host_authority_client as HAC  # noqa: E402
from test_hermetic_env import isolate_host_session  # noqa: E402

AG_HOOK = REPO / "extensions" / "adapters" / "antigravity" / "saipen-guard.py"
ZC_HOOK = REPO / "extensions" / "adapters" / "zaicode" / "saipen-guard.py"


def setUpModule() -> None:
    isolate_host_session()


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


class GuardGrantAndGoalMgmtParityTests(unittest.TestCase):
    MANAGEMENT_COMMANDS = (
        "saipen goal propose",
        "saipen goal status",
        "saipen goal list",
        "saipen goal eval",
        "saipen goal replenish",
        "saipen goal pause self-maintenance-core",
        "saipen goal resume self-maintenance-core",
        "saipen goal add foo A title --objective bar",
        "/goal saipen goal propose",
    )

    def test_wrapped_grant_file_forms_resolve_on_both_guards(self) -> None:
        ag = _load("t2189_ag_grant", AG_HOOK)
        zc = _load("t2189_zc_grant", ZC_HOOK)

        valid_forms = (
            "saipen goal authorize --file capsule.json",
            "/saipen goal authorize --file capsule.json",
            "/goal saipen goal authorize --file capsule.json",
            "/saipen saipen goal authorize --file capsule.json",
            "/goal saipen goal authorize --file grants/capsule.json",
        )
        for label, mod in (("antigravity", ag), ("zaicode", zc)):
            for text in valid_forms:
                with self.subTest(host=label, text=text):
                    expected = "grants/capsule.json" if "grants/" in text else "capsule.json"
                    self.assertEqual(mod._grant_file(text), expected, (label, text))
                    self.assertEqual(mod.declared_action(text, REPO), "authorize-goal", (label, text))

            for bad in (
                "goal authorize --file grants/capsule.json",
                "/goal saipen goal authorize --file ../escape.json",
                "saipen goal authorize --file /etc/passwd",
                "saipen goal authorize --file C:\\temp\\capsule.json",
            ):
                with self.subTest(host=label, bad=bad):
                    self.assertIsNone(mod._grant_file(bad), (label, bad))

    def test_antigravity_declared_action_never_classifies_management_as_start_or_goal(self) -> None:
        ag = _load("t2189_ag_action", AG_HOOK)
        for text in self.MANAGEMENT_COMMANDS:
            with self.subTest(text=text):
                self.assertEqual(ag.declared_action(text, REPO), "continue", text)
                self.assertIsNotNone(ag._goal_management_command(text, REPO), text)
                preview = ag._goal_management_preview(REPO, REPO, text)
                self.assertTrue(preview["ok"], preview)
                self.assertFalse(preview["mutated"], preview)
                self.assertEqual(preview["code"], "GOAL_MANAGEMENT_TERMINAL", preview)

        # Genuine entries keep their exact actions
        self.assertEqual(ag.declared_action("gg make parser strict", REPO), "goal")
        self.assertEqual(ag.declared_action("saipen goal make parser strict", REPO), "goal")
        self.assertEqual(ag.declared_action("fix the parser bug", REPO), "start")

    def test_antigravity_pre_invocation_short_circuits_management_without_sealing_or_ingress(
        self,
    ) -> None:
        ag = _load("t2189_ag_preinv", AG_HOOK)
        tmp = Path(tempfile.mkdtemp(prefix="t2189-proj-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / ".saipen").mkdir(parents=True)
        (tmp / ".saipen" / "STATE.md").write_text(
            "---\n"
            "phase: VERIFY\n"
            "task: T-1\n"
            'next_action: "WAIT: safety valve -- budget exhausted"\n'
            "blocker: none\n"
            "execution_intent: goal\n"
            "goal_waves: 99\n"
            "goal_tickets: 99\n"
            "continuation_authority: operator_required\n"
            "authority_until: budget\n"
            "safety_valve_mode: hard_wait\n"
            "---\n",
            encoding="utf-8",
        )
        state_before = (tmp / ".saipen" / "STATE.md").read_bytes()

        with mock.patch.object(
            HAC,
            "issue_operator_origin",
            side_effect=AssertionError("goal management command must never request an operator seal"),
        ):
            for text in self.MANAGEMENT_COMMANDS:
                with self.subTest(text=text):
                    out = ag._handle_pre_invocation(
                        {"lastUserInput": text, "invocationNum": 0},
                        project=tmp,
                        root=REPO,
                        host="antigravity",
                        home=tmp / "home",
                        session="sess-t2189",
                        deadline=time.monotonic() + 20.0,
                    )
                    self.assertEqual(out, {}, (text, out))

        self.assertEqual((tmp / ".saipen" / "STATE.md").read_bytes(), state_before)
        ingress_dir = tmp / ".saipen" / "cache" / "ingress"
        self.assertFalse(ingress_dir.exists() and any(ingress_dir.glob("*.json")))

    def test_antigravity_guard_has_no_unused_re_import(self) -> None:
        tree = ast.parse(AG_HOOK.read_text(encoding="utf-8"))
        imported_re = any(
            isinstance(node, ast.Import) and any(alias.name == "re" for alias in node.names)
            for node in tree.body
        )
        self.assertFalse(imported_re, "unused `import re` should not remain in antigravity guard")


if __name__ == "__main__":
    unittest.main(verbosity=2)
