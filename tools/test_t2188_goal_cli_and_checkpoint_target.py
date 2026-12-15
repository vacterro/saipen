"""T-2188: `saipen goal` management CLI routes + `checkpoint` active `[target: T-###]` binding.

Two real autonomous-workflow defects fixed here:

1. `tools/saipen.py` only dispatched `saipen goal authorize --file ...` and fell
   straight through to `goal_entry(..., " ".join(args[1:]))` for every other
   `saipen goal <verb>` management command (`propose`, `status`, `list`, `eval`,
   `pause`, `resume`, `add`, `replenish`). Running `saipen goal propose` or
   `saipen goal status` therefore mutated STATE/BOARD/LOG into a bogus goal
   pivot literally named `"propose"` / `"status"`, even though `cold_recovery`,
   `goal_authority`, `persistent_goal`, and `discovery_providers` already owned
   the real primitives.

2. `saipen checkpoint RUN "verify -> PASS [target: T-###] ..."` without the
   redundant positional `T-###` argument wrote an untagged LOG line that
   `transition REVIEW` immediately rejected with `INCOMPLETE_TICKET`. When the
   prose carries `[target: T-###]` matching the live `STATE.task` in a
   ticket-bearing phase, the CLI now binds that ticket automatically (and still
   refuses to cross-bind mismatched tickets or non-ticket phases).
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
REPO = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import saipen as CLI  # noqa: E402
from saipen_engine import command_effects, operations  # noqa: E402
from saipen_engine.paths import identity_file_content, new_project_lineage  # noqa: E402
from saipen_engine.persistent_goal import (  # noqa: E402
    SCOPE_MAINTENANCE,
    PersistentGoal,
    get_goal,
    register_goal,
)
from test_hermetic_env import isolate_host_session  # noqa: E402

MAINTENANCE_OBJECTIVE = (
    "Autonomously discover, evaluate, and repair verified regressions, test "
    "failures, and maintenance backlog to preserve a healthy repository"
)


def setUpModule() -> None:
    isolate_host_session()


def _invoke_cli(root: Path, *args: str, env_overrides: dict[str, str] | None = None):
    argv = ["--json", "--project-root", str(root), *args]
    out = io.StringIO()
    ctx = mock.patch.dict(os.environ, env_overrides, clear=False) if env_overrides else contextlib.nullcontext()
    with ctx, contextlib.redirect_stdout(out):
        rc = CLI.main(argv)
    raw = out.getvalue().strip()
    return rc, json.loads(raw)


def _core_hashes(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for name in ("STATE.md", "BOARD.md", "LOG.md"):
        p = root / ".saipen" / name
        out[name] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def _make_project(
    case: unittest.TestCase,
    *,
    phase: str = "SCOUT",
    task: str = "T-1",
    objective: str | None = MAINTENANCE_OBJECTIVE,
) -> Path:
    tmp = tempfile.mkdtemp(prefix="t2188-")
    case.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
    root = Path(tmp) / "proj"
    saipen_dir = root / ".saipen"
    saipen_dir.mkdir(parents=True)
    (saipen_dir / "IDENTITY.md").write_text(
        identity_file_content(new_project_lineage()), encoding="utf-8", newline="\n"
    )
    if task != "none":
        board_text = (
            "## DOING\n"
            f"- [/] {task} [P1] fixture work | verify: fixture passes | owner: saipen-cli | "
            "claim_time: 2026-11-24T00:00:00Z\n"
            "## TODO\n## DONE\n## BLOCKED\n"
        )
        next_action = f"PHASE {phase} {task}"
        trans_from = "BUILD" if phase == "VERIFY" else "DONE"
    else:
        board_text = (
            "## DOING\n## TODO\n## DONE\n"
            "- [x] T-1 [P1] completed fixture | verify: done | closure_mode: own_patch\n"
            "## BLOCKED\n"
        )
        next_action = "saipen continue"
        trans_from = "SHIP"
    state_lines = [
        "---",
        f"phase: {phase}",
        f"task: {task}",
        f'next_action: "{next_action}"',
        "blocker: none",
        f"transition_from: {trans_from}",
        "saipen_version: 8",
        "schema_version: 3",
        "last_event: 2",
        "style_contract: ded-069a4c52",
        f'saipen_home: "{REPO.resolve().as_posix()}"',
        "agent: saipen-cli",
        "mode: full",
        'updated: "2026-11-24T00:00:00Z"',
        "execution_intent: normal",
        "---",
        "",
    ]
    (saipen_dir / "STATE.md").write_text("\n".join(state_lines), encoding="utf-8", newline="\n")
    (saipen_dir / "BOARD.md").write_text(board_text, encoding="utf-8", newline="\n")
    tag = f" [{task}]" if task != "none" else ""
    log_text = (
        "# Log\n"
        "- 24.11.26 00:00 [E-0001] [T-1] [agent: saipen-cli] "
        "[op: ticket-" + "b" * 32 + "] DEC: ticket add via SAIOPS -- T-1\n"
        f"- 24.11.26 00:01 [E-0002] [parent: E-0001]{tag} [agent: saipen-cli] "
        "[op: transition-" + "a" * 32 + f"] RUN: transition to {phase}\n"
    )
    (saipen_dir / "LOG.md").write_text(log_text, encoding="utf-8", newline="\n")
    (root / "tools").mkdir()
    (root / "saipen").mkdir()
    if objective is not None:
        entered = operations.set_goal_intent(root, "saipen-cli", objective)
        assert entered.ok, entered.to_dict()
    return root


class GoalManagementCliTests(unittest.TestCase):
    def setUp(self) -> None:
        cfg = tempfile.TemporaryDirectory(prefix="t2188-cfg-")
        self.addCleanup(cfg.cleanup)
        patcher = mock.patch.dict(
            os.environ,
            {"SAIPEN_USER_CONFIG_HOME": cfg.name, "SAIPEN_CAPABILITY": "full"},
            clear=False,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_management_verbs_never_pivot_goal_or_mutate_ledger(self) -> None:
        root = _make_project(self)
        before = _core_hashes(root)

        for argv in (
            ("goal", "status"),
            ("goal", "list"),
            ("goal", "eval"),
            ("goal", "propose"),
            ("goal", "replenish"),
        ):
            with self.subTest(argv=argv):
                rc, payload = _invoke_cli(root, *argv)
                if argv[1] in ("status", "list", "eval"):
                    self.assertEqual(rc, 0, payload)
                    self.assertTrue(payload.get("ok"), payload)
                elif argv[1] == "propose":
                    # No maintenance PersistentGoal registered yet -> fails closed PROPOSAL_UNAVAILABLE
                    self.assertEqual(rc, 1, payload)
                    self.assertEqual(payload.get("code"), "PROPOSAL_UNAVAILABLE", payload)
                elif argv[1] == "replenish":
                    self.assertEqual(rc, 2, payload)
                    self.assertEqual(payload.get("code"), "VALIDATION_FAILED", payload)
                self.assertEqual(_core_hashes(root), before, f"{argv} mutated STATE/BOARD/LOG")

        log_text = (root / ".saipen" / "LOG.md").read_text(encoding="utf-8")
        for forbidden in ("goal pivot -- propose", "goal pivot -- status", "goal pivot -- list",
                          "goal pivot -- eval", "goal pivot -- replenish"):
            self.assertNotIn(forbidden, log_text)

    def test_goal_propose_works_under_read_only_and_binds_registered_goal(self) -> None:
        root = _make_project(self)
        goal = PersistentGoal(
            goal_id="self-maintenance-core",
            project_id=root.name,
            title="Continuous Self-Maintenance",
            objective=MAINTENANCE_OBJECTIVE,
            authorization_scope=SCOPE_MAINTENANCE,
            evidence_provider="backlog",
        )
        register_goal(root, goal)
        before = _core_hashes(root)

        rc, payload = _invoke_cli(
            root, "goal", "propose", env_overrides={"SAIPEN_CAPABILITY": "read-only"}
        )
        self.assertEqual(rc, 0, payload)
        self.assertTrue(payload.get("ok"), payload)
        self.assertEqual(payload["capsule"]["maintenance_goal_id"], "self-maintenance-core")
        self.assertEqual(payload["capsule"]["authority_until"], "continuous_maintenance")
        self.assertIn("capsule_text", payload)
        self.assertEqual(_core_hashes(root), before)

    def test_goal_add_list_status_eval_pause_resume_roundtrip(self) -> None:
        root = _make_project(self)
        before_ledger = _core_hashes(root)

        # Dry-run add validates without creating files
        rc, dry = _invoke_cli(
            root,
            "goal",
            "add",
            "maint-backlog",
            "Backlog",
            "Maintenance",
            "--objective",
            MAINTENANCE_OBJECTIVE,
            "--scope",
            "MAINTENANCE",
            "--provider",
            "backlog",
            "--dry-run",
        )
        self.assertEqual(rc, 0, dry)
        self.assertTrue(dry.get("dry_run"), dry)
        self.assertIsNone(get_goal(root, "maint-backlog"))

        # Read-only capability refuses mutating `goal add`
        rc, ro = _invoke_cli(
            root,
            "goal",
            "add",
            "maint-backlog",
            "Backlog Maintenance",
            "--objective",
            MAINTENANCE_OBJECTIVE,
            "--scope",
            "MAINTENANCE",
            "--provider",
            "backlog",
            env_overrides={"SAIPEN_CAPABILITY": "read-only"},
        )
        self.assertEqual(rc, 1, ro)
        self.assertEqual(ro.get("code"), "CAPABILITY_DENIED", ro)

        # Real add registers goal cleanly
        rc, added = _invoke_cli(
            root,
            "goal",
            "add",
            "maint-backlog",
            "Backlog",
            "Maintenance",
            "--objective",
            MAINTENANCE_OBJECTIVE,
            "--scope",
            "MAINTENANCE",
            "--provider",
            "backlog",
        )
        self.assertEqual(rc, 0, added)
        self.assertEqual(added.get("code"), "GOAL_REGISTERED", added)
        self.assertEqual(added["goal"]["title"], "Backlog Maintenance")

        # Duplicate add refuses
        rc, dup = _invoke_cli(
            root,
            "goal",
            "add",
            "maint-backlog",
            "Duplicate",
            "--objective",
            MAINTENANCE_OBJECTIVE,
        )
        self.assertEqual(rc, 1, dup)
        self.assertEqual(dup.get("code"), "VALIDATION_FAILED", dup)

        # List, status, eval all work under read-only
        rc, listed = _invoke_cli(
            root, "goal", "list", env_overrides={"SAIPEN_CAPABILITY": "read-only"}
        )
        self.assertEqual(rc, 0, listed)
        self.assertEqual([g["goal_id"] for g in listed["goals"]], ["maint-backlog"])

        rc, st_out = _invoke_cli(
            root, "goal", "status", env_overrides={"SAIPEN_CAPABILITY": "read-only"}
        )
        self.assertEqual(rc, 0, st_out)
        self.assertEqual(st_out.get("code"), "GOAL_STATUS", st_out)
        self.assertEqual(st_out.get("goal_count"), 1, st_out)
        self.assertIn("authority", st_out)

        rc, ev_out = _invoke_cli(
            root, "goal", "eval", "maint-backlog", env_overrides={"SAIPEN_CAPABILITY": "read-only"}
        )
        self.assertEqual(rc, 0, ev_out)
        self.assertEqual(ev_out.get("code"), "GOAL_EVAL", ev_out)
        self.assertEqual(ev_out["evaluations"][0]["goal_id"], "maint-backlog")
        self.assertTrue(ev_out["evaluations"][0]["ok"])

        # Pause and resume mutate paused flag; read-only refuses them
        rc, ro_pause = _invoke_cli(
            root, "goal", "pause", "maint-backlog", env_overrides={"SAIPEN_CAPABILITY": "read-only"}
        )
        self.assertEqual(rc, 1, ro_pause)
        self.assertEqual(ro_pause.get("code"), "CAPABILITY_DENIED", ro_pause)

        rc, paused = _invoke_cli(root, "goal", "pause", "maint-backlog")
        self.assertEqual(rc, 0, paused)
        self.assertTrue(paused["paused"])
        self.assertTrue(get_goal(root, "maint-backlog").paused)

        rc, resumed = _invoke_cli(root, "goal", "resume", "maint-backlog")
        self.assertEqual(rc, 0, resumed)
        self.assertFalse(resumed["paused"])
        self.assertFalse(get_goal(root, "maint-backlog").paused)

        # None of the persistent goal management verbs ever touched STATE/BOARD/LOG
        self.assertEqual(_core_hashes(root), before_ledger)

    def test_command_effects_and_gg_shortcut_keep_objectives_as_execution(self) -> None:
        self.assertEqual(
            command_effects.classify_tokens(["saipen", "goal", "propose"]),
            command_effects.DIAGNOSTIC,
        )
        self.assertEqual(
            command_effects.classify_tokens(["saipen", "goal", "status"]),
            command_effects.DIAGNOSTIC,
        )
        self.assertEqual(
            command_effects.classify_tokens(["saipen", "hush", "goal", "list"]),
            command_effects.DIAGNOSTIC,
        )
        self.assertEqual(
            command_effects.classify_tokens(["saipen", "goal", "pause", "g1"]),
            command_effects.EXECUTION,
        )
        self.assertEqual(
            command_effects.classify_tokens(["saipen", "goal", "make", "parser", "strict"]),
            command_effects.EXECUTION,
        )
        # Shortcut `gg` is ALWAYS NEW GOAL ONLY, never a DIAGNOSTIC management subcommand
        self.assertEqual(
            command_effects.classify_tokens(["saipen", "gg", "status", "report"]),
            command_effects.EXECUTION,
        )
        self.assertEqual(
            command_effects.classify_tokens(["saipen", "hush", "gg", "propose", "new", "api"]),
            command_effects.EXECUTION,
        )

        # Genuine `gg status of parser` still routes to goal_entry, not `_goal_management`
        root = _make_project(self, objective=None)
        rc, res = _invoke_cli(root, "gg", "status", "of", "parser")
        self.assertEqual(rc, 0, res)
        self.assertNotEqual(res.get("code"), "GOAL_STATUS", res)
        log_after = (root / ".saipen" / "LOG.md").read_text(encoding="utf-8")
        self.assertTrue(
            "goal pivot -- status of parser" in log_after
            or "user request SRC-" in log_after,
            log_after,
        )


class CheckpointAutoTargetTests(unittest.TestCase):
    def setUp(self) -> None:
        cfg = tempfile.TemporaryDirectory(prefix="t2188-cp-cfg-")
        self.addCleanup(cfg.cleanup)
        patcher = mock.patch.dict(
            os.environ,
            {"SAIPEN_USER_CONFIG_HOME": cfg.name, "SAIPEN_CAPABILITY": "full"},
            clear=False,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_omitted_positional_ticket_auto_binds_when_target_matches_active_task(self) -> None:
        root = _make_project(self, phase="VERIFY", task="T-1", objective=None)
        rc, cp = _invoke_cli(
            root, "checkpoint", "RUN", "verify -> PASS [target: T-1] conf: high -- fixture ok"
        )
        self.assertEqual(rc, 0, cp)
        self.assertTrue(cp.get("ok"), cp)
        log_lines = (root / ".saipen" / "LOG.md").read_text(encoding="utf-8").splitlines()
        self.assertIn("[T-1]", log_lines[-1], log_lines[-1])
        self.assertIn("verify -> PASS [target: T-1]", log_lines[-1])

        # Transition to REVIEW succeeds using the auto-bound VERIFY checkpoint
        rc, tr = _invoke_cli(root, "transition", "REVIEW")
        self.assertEqual(rc, 0, tr)
        self.assertEqual(tr.get("phase"), "REVIEW", tr)

    def test_mismatched_target_is_never_cross_bound(self) -> None:
        root = _make_project(self, phase="VERIFY", task="T-1", objective=None)
        rc, cp = _invoke_cli(
            root, "checkpoint", "RUN", "verify -> PASS [target: T-999] conf: high -- other"
        )
        self.assertEqual(rc, 0, cp)
        log_lines = (root / ".saipen" / "LOG.md").read_text(encoding="utf-8").splitlines()
        # No ticket header tag `[T-1]` or `[T-999]` before `[agent:`
        header = log_lines[-1].split("RUN:", 1)[0]
        self.assertNotIn("[T-1]", header, log_lines[-1])
        self.assertNotIn("[T-999]", header, log_lines[-1])

    def test_non_ticket_phase_never_auto_binds_target(self) -> None:
        root = _make_project(self, phase="DONE", task="none", objective=None)
        rc, cp = _invoke_cli(
            root, "checkpoint", "RUN", "post-done note [target: T-1]"
        )
        self.assertEqual(rc, 0, cp)
        log_lines = (root / ".saipen" / "LOG.md").read_text(encoding="utf-8").splitlines()
        header = log_lines[-1].split("RUN:", 1)[0]
        self.assertNotIn("[T-1]", header, log_lines[-1])


if __name__ == "__main__":
    unittest.main(verbosity=2)
