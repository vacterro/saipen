"""T-2204: CORE-002 dry-run parity for controls.confirm_cut and published undo_confirm.

Previously, `confirm_cut(..., dry_run=True)` returned `CUT_CONFIRM_PLAN` (`ok=True`,
hardcoded `phase_after="SCOUT"`) BEFORE verifying:
- whether the live tree/state still matches the previewed binding (`STALE_PLAN`),
- whether duplicate or missing pre-cut rollback anchors exist (`INVALID_MANIFEST`),
- whether the cut was already admitted (`ALREADY_APPLIED`),
- whether `create_milestone` and `directive_entry` preconditions pass (e.g., an
  open Attempt owned by another agent, or an active DOING ticket where the new
  cut queues behind active Work instead of switching phase to SCOUT).

Similarly, `undo_confirm(..., dry_run=True)` on a published milestone returned
`FORWARD_REVERT_PLAN` BEFORE validating `directive_entry(..., dry_run=True)`.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import controls, operations  # noqa: E402
from saipen_engine.journal import ensure_project_lineage  # noqa: E402
from saipen_engine.state import running_style_token  # noqa: E402
from test_hermetic_env import force_rmtree  # noqa: E402


def _tree_digest(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            out[path.relative_to(root).as_posix()] = hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
    return out


class ConfirmCutAndForwardRevertDryRunParityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="t2204-controls-dryrun-")).resolve()
        self.addCleanup(force_rmtree, self.base)

    def _make_project(self, name: str = "proj", *, active: bool = False) -> Path:
        project = self.base / name
        (project / ".saipen").mkdir(parents=True, exist_ok=True)
        now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        home_escaped = str(ROOT).replace("\\", "\\\\")
        phase = "BUILD" if active else "DONE"
        task = "T-7" if active else "none"
        next_action = "PHASE BUILD T-7" if active else "saipen continue"
        transition_from = "SCOUT" if active else "DONE"
        (project / ".saipen" / "STATE.md").write_text(
            "---\n"
            f"phase: {phase}\n"
            f"task: {task}\n"
            f'next_action: "{next_action}"\n'
            'blocker: ""\n'
            f"transition_from: {transition_from}\n"
            "saipen_version: 7\n"
            "schema_version: 3\n"
            "last_event: 1\n"
            f"style_contract: {running_style_token()}\n"
            f'saipen_home: "{home_escaped}"\n'
            "agent: tester\n"
            "requires:\n  - filesystem\n  - python\n"
            "mode: full\n"
            f'updated: "{now}"\n'
            "execution_intent: normal\n"
            "---\n",
            encoding="utf-8",
        )
        doing = (
            f"- [/] T-7 [P1] Existing Work | verify: existing proof | owner: tester | claim_time: {now}\n"
            if active
            else ""
        )
        (project / ".saipen" / "BOARD.md").write_text(
            f"## DOING\n{doing}## TODO\n## DONE\n## BLOCKED\n",
            encoding="utf-8",
        )
        ticket_tag = " [T-7]" if active else ""
        (project / ".saipen" / "LOG.md").write_text(
            f"- 24.08.26 00:00 [E-001]{ticket_tag} [agent: tester] RUN: fixture -> PASS\n",
            encoding="utf-8",
        )
        ensure_project_lineage(project)
        return project

    def _resolved_cut(
        self, project: Path, target: str, affected: list[str]
    ) -> tuple[object, dict]:
        semantic = {
            "target_expression": target,
            "resolved_target": f"Remove {target}",
            "affected_paths": affected,
            "remove": ["old flag"],
            "preserve": ["unrelated logic"],
            "risk": "low",
        }
        preview = controls.cut_preview(project, target, semantic)
        self.assertTrue(preview.ok, preview.to_dict())
        bound_plan = {
            **preview.data["resolved_plan"],
            "binding": preview.data["binding"],
            "plan_hash": preview.data["plan_hash"],
        }
        return preview, bound_plan

    def test_confirm_cut_dry_run_refuses_stale_plan_after_source_change(self) -> None:
        project = self._make_project("stale")
        feature = project / "feature.py"
        feature.write_text("enabled = True\n", encoding="utf-8")
        preview, plan = self._resolved_cut(project, "legacy flag", ["feature.py"])

        # Mutate the source after preview -> both dry-run and real must refuse STALE_PLAN.
        feature.write_text("enabled = False\n", encoding="utf-8")
        before = _tree_digest(project)

        dry = controls.confirm_cut(project, "tester", preview.data["cut_id"], plan, dry_run=True)
        self.assertFalse(dry.ok, dry.to_dict())
        self.assertEqual(dry.code, "STALE_PLAN")
        self.assertEqual(_tree_digest(project), before)

        real = controls.confirm_cut(project, "tester", preview.data["cut_id"], plan, dry_run=False)
        self.assertEqual((real.ok, real.code), (dry.ok, dry.code))
        self.assertEqual(_tree_digest(project), before)

    def test_confirm_cut_dry_run_reports_already_applied_and_writes_nothing(self) -> None:
        project = self._make_project("already")
        (project / "feature.py").write_text("x = 1\n", encoding="utf-8")
        preview, plan = self._resolved_cut(project, "legacy x", ["feature.py"])

        first = controls.confirm_cut(project, "tester", preview.data["cut_id"], plan, dry_run=False)
        self.assertTrue(first.ok, first.to_dict())
        self.assertEqual(first.code, "CUT_WORK_STARTED")
        before = _tree_digest(project)

        dry_replay = controls.confirm_cut(
            project, "tester", preview.data["cut_id"], plan, dry_run=True
        )
        self.assertTrue(dry_replay.ok, dry_replay.to_dict())
        self.assertEqual(dry_replay.code, "ALREADY_APPLIED")
        self.assertTrue(dry_replay.data.get("dry_run"))
        self.assertEqual(dry_replay.data.get("rollback_anchor"), first.data["rollback_anchor"])
        self.assertEqual(_tree_digest(project), before)

    def test_confirm_cut_dry_run_refuses_foreign_attempt_and_reports_true_phase_when_queued(self) -> None:
        project = self._make_project("foreign-attempt")
        (project / "feature.py").write_text("x = 1\n", encoding="utf-8")

        # Start an active Work owned by alice (with open attempt A-001 in SCOUT).
        started = controls.directive_entry(project, "alice", "existing work", kind="build")
        self.assertTrue(started.ok, started.to_dict())

        preview, plan = self._resolved_cut(project, "legacy x", ["feature.py"])
        before = _tree_digest(project)

        # Different agent (bob) cannot confirm cut while alice owns the open attempt.
        dry_foreign = controls.confirm_cut(
            project, "bob", preview.data["cut_id"], plan, dry_run=True
        )
        self.assertFalse(dry_foreign.ok, dry_foreign.to_dict())
        self.assertEqual(dry_foreign.code, "VALIDATION_FAILED")
        self.assertEqual(_tree_digest(project), before)

        # An active BUILD project reports accurate phase_after="BUILD" and queued_behind="T-7" under dry-run.
        active_proj = self._make_project("active-build", active=True)
        (active_proj / "feature.py").write_text("x = 1\n", encoding="utf-8")
        preview2, plan2 = self._resolved_cut(active_proj, "legacy x", ["feature.py"])
        before2 = _tree_digest(active_proj)
        dry_same = controls.confirm_cut(
            active_proj, "tester", preview2.data["cut_id"], plan2, dry_run=True
        )
        self.assertTrue(dry_same.ok, dry_same.to_dict())
        self.assertEqual(dry_same.code, "CUT_CONFIRM_PLAN")
        self.assertEqual(dry_same.data.get("phase_after"), "BUILD")
        self.assertEqual(dry_same.data.get("queued_behind"), "T-7")
        self.assertEqual(_tree_digest(active_proj), before2)

    def test_published_undo_confirm_dry_run_refuses_foreign_open_attempt(self) -> None:
        project = self._make_project("published-undo")
        f = project / "app.py"
        f.write_text("v = 1\n", encoding="utf-8")
        m1 = controls.create_milestone(project, "alice", "Base", ["app.py"], published=False)
        self.assertTrue(m1.ok, m1.to_dict())
        f.write_text("v = 2\n", encoding="utf-8")
        m2 = controls.create_milestone(project, "alice", "Published", ["app.py"], published=True)
        self.assertTrue(m2.ok, m2.to_dict())

        # Open an Attempt owned by alice.
        started = controls.directive_entry(project, "alice", "active work", kind="build")
        self.assertTrue(started.ok, started.to_dict())
        before = _tree_digest(project)

        # Bob running undo_confirm(dry_run=True) against published milestone must fail identically to apply.
        dry_bob = controls.undo_confirm(
            project, "bob", m1.data["milestone"], "revert published", dry_run=True
        )
        self.assertFalse(dry_bob.ok, dry_bob.to_dict())
        self.assertEqual(dry_bob.code, "VALIDATION_FAILED")
        self.assertEqual(_tree_digest(project), before)

        real_bob = controls.undo_confirm(
            project, "bob", m1.data["milestone"], "revert published", dry_run=False
        )
        self.assertEqual((real_bob.ok, real_bob.code), (dry_bob.ok, dry_bob.code))
        self.assertEqual(_tree_digest(project), before)

        # Alice running undo_confirm(dry_run=True) succeeds with FORWARD_REVERT_PLAN and zero writes.
        dry_alice = controls.undo_confirm(
            project, "alice", m1.data["milestone"], "revert published", dry_run=True
        )
        self.assertTrue(dry_alice.ok, dry_alice.to_dict())
        self.assertEqual(dry_alice.code, "FORWARD_REVERT_PLAN")
        self.assertTrue(dry_alice.data.get("dry_run"))
        self.assertEqual(_tree_digest(project), before)


if __name__ == "__main__":
    unittest.main(verbosity=2)
