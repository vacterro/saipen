"""T-2271: the bounded-run safety valve is a switch, default OFF.

The operator asked for a cap that can be switched, shipped off, so one goal
grant is not handed an artificial 20-ticket stop sign. This module owns the
mechanical proof:

  1. The shipped registry default is ``enforcement: off`` and a STATE at the
     old ceilings (0 waves / 20 tickets) is NOT a tripped valve: no brake, no
     ``RECONCILE_REAUTH_REQUIRED``, and ``continue`` routes normally.
  2. ``.saipen/policy.json`` -> ``goal_budget`` can arm the valve again, with
     the default or custom ceilings, and then the refusal path is unchanged.
  3. ``SAIPEN_GOAL_BUDGET`` (session) outranks the project value, so one
     session re-arms or lifts the cap without editing the project.
  4. A typo or unreadable override is a CONFIGURATION DIAGNOSTIC, not an
     authorization: the broken surface is named in ``problem`` and ignored, so
     it can neither arm a historical cap nor grant unlimited work.
  5. The switch grants no continuation authority: it only removes the budget
     boundary, and ``reset_authority`` says so (``budget_disabled``, no
     operator carrier demanded).
  6. ``.saipen/policy.json`` also carries effect levels; ``goal_budget`` is
     not mistaken for one (no ``dropped:`` note).
  7. The STATE transition PRODUCERS (VERIFY->REVIEW tickets, HUNT->ADD waves)
     ask the canonical policy for every boundary: OFF never writes a
     safety-valve WAIT, armed honours the ceiling the operator set, and a
     stale WAIT is not replanted. Planning (goal-entry clause decomposition and
     ticket allocation) is not bounded by an execution budget at all.
  8. Host guards resolve that policy against the CONSUMER project root, so a
     project-level override is visible to ZAICODE and Antigravity.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
REPO = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import importlib.util  # noqa: E402
import re  # noqa: E402

from saipen_engine import (  # noqa: E402
    codec, effects, goal_authority, iteration_verdict, operations, reconcile, router, state,
)
from test_hermetic_env import isolate_host_session  # noqa: E402
from test_t1864_autonomous_valve import _HuntProject, _Project  # noqa: E402

CURRENT_STYLE_CONTRACT = "ded-069a4c52"
CONSUMER_LINEAGE = "lineage-fedcba9876543210fedcba9876543210"
VALVE_WAIT = "WAIT: safety valve reached (0 waves / 20 tickets) -- run 'cc' to continue"


def setUpModule() -> None:
    isolate_host_session()


def _write_policy(root: Path, value: object) -> None:
    (root / ".saipen").mkdir(parents=True, exist_ok=True)
    (root / ".saipen" / "policy.json").write_text(
        json.dumps({"goal_budget": value}), encoding="utf-8"
    )


def _build_goal_project(
    root: Path,
    *,
    tickets: int = 20,
    waves: int = 0,
    next_action: str = VALVE_WAIT,
    saipen_home: Path | str | None = None,
) -> Path:
    """A bounded consumer goal sitting exactly on the old ceilings."""
    (root / ".saipen").mkdir(parents=True, exist_ok=True)
    (root / ".saipen" / "IDENTITY.md").write_text(
        f"---\nproject_lineage: {CONSUMER_LINEAGE}\n---\n", encoding="utf-8"
    )
    lines = [
        "# Log",
        "- 01.01.20 00:00 [E-001] [agent: a] [op: goal-1] DEC: goal pivot -- work",
    ]
    ev = 2
    for index in range(tickets):
        lines.append(
            f"- 01.01.20 00:01 [E-{ev:03d}] [agent: a] [op: tick-{index}] "
            f"DEC: goal_tickets {index}->{index + 1}"
        )
        ev += 1
    (root / ".saipen" / "LOG.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (root / ".saipen" / "BOARD.md").write_text(
        "# Board\n## DOING\n## TODO\n## DONE\n## BLOCKED\n", encoding="utf-8"
    )
    (root / ".saipen" / "STATE.md").write_text(
        "---\n"
        "phase: DONE\n"
        "task: none\n"
        f'next_action: "{next_action}"\n'
        "blocker: none\n"
        "transition_from: SHIP\n"
        "saipen_version: 8\n"
        "schema_version: 3\n"
        f"style_contract: {CURRENT_STYLE_CONTRACT}\n"
        "agent: a\n"
        "mode: full\n"
        "updated: 2020-01-01T00:00:00Z\n"
        f"last_event: {ev - 1}\n"
        "execution_intent: goal\n"
        f"goal_waves: {waves}\n"
        f"goal_tickets: {tickets}\n"
        "continuation_authority: operator_required\n"
        "authority_source: E-001\n"
        "authority_until: budget\n"
        "safety_valve_mode: hard_wait\n"
        f"saipen_home: {saipen_home if saipen_home is not None else REPO}\n"
        "---\n",
        encoding="utf-8",
    )
    return root


def _cli(root: Path, *args: str, env_extra: dict | None = None) -> tuple[int, dict]:
    env = dict(os.environ)
    env.pop(goal_authority.ENV_TOGGLE, None)
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        [sys.executable, str(TOOLS / "saipen.py"), "--project-root", str(root), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=180,
    )
    payload: dict = {}
    if proc.stdout.strip().startswith("{"):
        try:
            payload = json.loads(proc.stdout)
        except ValueError:
            payload = {}
    return proc.returncode, payload


class GoalBudgetToggleTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="saipen-t2271-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self._env = mock.patch.dict(os.environ, {}, clear=False)
        self._env.start()
        self.addCleanup(self._env.stop)
        os.environ.pop(goal_authority.ENV_TOGGLE, None)

    # -- 1. shipped default --------------------------------------------------
    def test_registry_ships_the_valve_off(self):
        registry = json.loads((REPO / "saipen" / "REGISTRY.json").read_text(encoding="utf-8-sig"))
        self.assertEqual(registry["goal_authority"]["enforcement"], "off")
        policy = goal_authority.budget_policy(None)
        self.assertFalse(policy["enabled"])
        self.assertIsNone(policy["problem"])
        self.assertIsNone(goal_authority.effective_caps(None))

    def test_state_on_the_old_ceilings_is_not_a_tripped_valve(self):
        root = _build_goal_project(self.base / "off")
        goal_state = {
            "execution_intent": "goal",
            "goal_waves": 0,
            "goal_tickets": 20,
        }
        self.assertFalse(goal_authority.budget_exhausted(goal_state, root))
        self.assertFalse(goal_authority.budget_exhausted(goal_state, None))
        parsed = state.parse_state_or_error((root / ".saipen" / "STATE.md").read_text("utf-8"))[0]
        self.assertIsNone(state.binding_brake(parsed, root=root))
        self.assertIsNone(state.binding_brake(parsed))
        result = reconcile.reconcile_protocol_state(root, "a", dry_run=True)
        self.assertNotEqual(result.get("code"), "RECONCILE_REAUTH_REQUIRED", result)
        # F06: the machine-readable surfaces say it too, and say it with the
        # EFFECTIVE semantics -- unlimited, nothing due -- not the 3/20 pair.
        code, payload = _cli(root, "status", "--json")
        self.assertEqual(code, 0, payload)
        automation = payload.get("automation") or {}
        self.assertNotEqual(automation.get("disposition"), "WAIT_USER", automation)
        self.assertFalse(automation.get("operator_action_due"), automation)
        authority = payload.get("goal_authority") or {}
        self.assertFalse(authority.get("checkpoint_due"), authority)
        budget = authority.get("budget") or {}
        self.assertFalse(budget.get("enabled"), budget)
        self.assertTrue(budget.get("unlimited"), budget)
        self.assertEqual(budget.get("effective"), {"waves": None, "tickets": None}, budget)
        # Compatibility keys still name the CONFIGURED fallback ceilings; the
        # effective view above is the one that says what governs this run.
        self.assertEqual((budget.get("waves"), budget.get("tickets")), (3, 20), budget)

    def test_continue_resumes_a_capped_state_once_the_valve_is_off(self):
        root = _build_goal_project(self.base / "resume")
        _code, payload = _cli(root, "continue", "--json")
        # The stale safety-valve WAIT line must not keep the project stopped and
        # must not demand an operator carrier: the budget it named is gone.
        self.assertNotEqual(payload.get("code"), "RECONCILE_REAUTH_REQUIRED", payload)
        self.assertNotIn("safety valve", json.dumps(payload), payload)
        checkpoint = (root / ".saipen" / "STATE.md").read_text(encoding="utf-8")
        self.assertNotIn("safety valve", checkpoint, checkpoint)

    # -- 2. project opt-in ---------------------------------------------------
    def test_project_opt_in_arms_the_valve(self):
        root = _build_goal_project(self.base / "on", next_action="saipen continue")
        _write_policy(root, "on")
        policy = goal_authority.budget_policy(root)
        self.assertTrue(policy["enabled"])
        self.assertEqual(policy["source"], "project")
        goal_state = {
            "execution_intent": "goal",
            "goal_waves": 0,
            "goal_tickets": 20,
        }
        self.assertTrue(goal_authority.budget_exhausted(goal_state, root))
        result = reconcile.reconcile_protocol_state(root, "a", dry_run=True)
        self.assertTrue(result.get("safety_valve_tripped"), result)

    def test_project_custom_ceilings(self):
        root = _build_goal_project(self.base / "custom")
        goal_state = {
            "execution_intent": "goal",
            "goal_waves": 0,
            "goal_tickets": 20,
        }
        _write_policy(root, {"enforcement": "on", "tickets": 25, "waves": 1})
        self.assertFalse(goal_authority.budget_exhausted(goal_state, root))
        _write_policy(root, {"enforcement": "on", "tickets": 4})
        self.assertTrue(goal_authority.budget_exhausted(goal_state, root))

    def test_maintenance_refusal_names_the_effective_checkpoint(self):
        """F04/T-2294: the refusal must not advertise a hardcoded default.

        The payload is the operator's only view while a maintenance grant is
        missing; claiming the historical 3/20 pair as THIS project's
        checkpoint when the valve is OFF is a misleading authority claim.
        """
        from saipen_engine import replenishment

        root = _build_goal_project(self.base / "checkpoint-truth")
        off = replenishment.maintenance_authority(root)
        self.assertFalse(off["authorized"], off)
        self.assertFalse(off["budget_enabled"], off)
        self.assertIsNone(off["checkpoint_ticket_limit"], off)
        self.assertIsNone(off["checkpoint_wave_limit"], off)
        _write_policy(root, {"enforcement": "on", "tickets": 5, "waves": 2})
        armed = replenishment.maintenance_authority(root)
        self.assertFalse(armed["authorized"], armed)
        self.assertTrue(armed["budget_enabled"], armed)
        self.assertEqual(
            (armed["checkpoint_ticket_limit"], armed["checkpoint_wave_limit"]),
            (5, 2),
            armed,
        )

    def test_project_off_explicitly_disarms(self):
        root = _build_goal_project(self.base / "explicit-off")
        _write_policy(root, {"enforcement": "off", "tickets": 1, "waves": 1})
        policy = goal_authority.budget_policy(root)
        self.assertFalse(policy["enabled"])
        self.assertEqual(policy["source"], "project")

    # -- 3. session precedence ----------------------------------------------
    def test_session_off_outranks_an_armed_project(self):
        root = _build_goal_project(self.base / "session-off")
        _write_policy(root, "on")
        goal_state = {
            "execution_intent": "goal",
            "goal_waves": 0,
            "goal_tickets": 20,
        }
        with mock.patch.dict(os.environ, {goal_authority.ENV_TOGGLE: "off"}):
            policy = goal_authority.budget_policy(root)
            self.assertFalse(policy["enabled"])
            self.assertEqual(policy["source"], "session")
            self.assertFalse(goal_authority.budget_exhausted(goal_state, root))

    def test_session_ticket_count_arms_one_session(self):
        root = _build_goal_project(self.base / "session-count")
        goal_state = {
            "execution_intent": "goal",
            "goal_waves": 0,
            "goal_tickets": 2,
        }
        with mock.patch.dict(os.environ, {goal_authority.ENV_TOGGLE: "2"}):
            policy = goal_authority.budget_policy(root)
            self.assertTrue(policy["enabled"])
            self.assertEqual(policy["tickets"], 2)
            self.assertTrue(goal_authority.budget_exhausted(goal_state, root))

    # -- 4. a broken optional setting is a diagnostic, not an authorization ---
    def test_invalid_project_value_is_a_diagnostic_not_an_armed_cap(self):
        root = _build_goal_project(self.base / "typo")
        _write_policy(root, {"enforcement": "on", "ticket": 5})
        policy = goal_authority.budget_policy(root)
        self.assertFalse(policy["enabled"], policy)
        self.assertTrue(policy["unlimited"], policy)
        self.assertEqual(policy["source"], "registry")
        self.assertIn("unknown goal_budget key", policy["problem"])
        self.assertIsNone(goal_authority.effective_caps(root))
        self.assertFalse(
            goal_authority.budget_exhausted(
                {"execution_intent": "goal", "goal_waves": 3, "goal_tickets": 40}, root
            )
        )

    def test_unreadable_project_policy_is_a_diagnostic_not_an_armed_cap(self):
        root = _build_goal_project(self.base / "broken")
        (root / ".saipen").mkdir(parents=True, exist_ok=True)
        (root / ".saipen" / "policy.json").write_text("{not json", encoding="utf-8")
        policy = goal_authority.budget_policy(root)
        self.assertFalse(policy["enabled"], policy)
        self.assertEqual(policy["source"], "registry")
        self.assertIsNotNone(policy["problem"])

    def test_invalid_session_value_falls_through_to_the_project(self):
        root = _build_goal_project(self.base / "session-typo")
        _write_policy(root, "on")
        with mock.patch.dict(os.environ, {goal_authority.ENV_TOGGLE: "banana"}):
            policy = goal_authority.budget_policy(root)
        self.assertTrue(policy["enabled"], policy)
        self.assertEqual(policy["source"], "project")
        self.assertIn(goal_authority.ENV_TOGGLE, policy["problem"])

    def test_a_valid_session_override_outranks_an_invalid_project_block(self):
        root = _build_goal_project(self.base / "session-over-broken")
        (root / ".saipen").mkdir(parents=True, exist_ok=True)
        (root / ".saipen" / "policy.json").write_text("{not json", encoding="utf-8")
        with mock.patch.dict(os.environ, {goal_authority.ENV_TOGGLE: "off"}):
            policy = goal_authority.budget_policy(root)
        self.assertFalse(policy["enabled"], policy)
        self.assertEqual(policy["source"], "session")
        self.assertIsNotNone(policy["problem"])

    def test_boolean_and_non_positive_counts_refuse(self):
        for value in (True, 0, -3, {"enforcement": "maybe"}, {"tickets": 0}):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    goal_authority._parse_budget_value(value)

    # -- 5. the switch grants no authority ----------------------------------
    def test_off_valve_needs_no_operator_carrier_to_reset(self):
        root = _build_goal_project(self.base / "reset")
        goal_state = {
            "execution_intent": "goal",
            "goal_waves": 0,
            "goal_tickets": 20,
        }
        decision = goal_authority.reset_authority(root, goal_state)
        self.assertEqual(decision["mode"], "reauthorize")
        self.assertEqual(decision["source"], "budget_disabled")
        self.assertNotIn("required_ingress", decision)
        # E07: clearing a budget is not a grant. The switch cannot mint
        # continuation authority the operator never gave.
        self.assertFalse(goal_authority.persistent(goal_state))

    def test_armed_valve_still_demands_a_carrier(self):
        root = _build_goal_project(self.base / "armed-reset")
        _write_policy(root, "on")
        goal_state = {
            "execution_intent": "goal",
            "goal_waves": 0,
            "goal_tickets": 20,
        }
        decision = goal_authority.reset_authority(root, goal_state)
        self.assertEqual(decision["mode"], "wait", decision)
        self.assertEqual(decision["required_ingress"], "operator_carrier")

    # -- 6. iteration verdict and effect policy -----------------------------
    def test_iteration_verdict_valve_bit_follows_the_switch(self):
        root = _build_goal_project(self.base / "verdict")
        verdict = iteration_verdict.project_iteration_verdict(
            root,
            executor_caps={
                "filesystem_read": True,
                "filesystem_write": True,
                "process_execution": True,
                "git": True,
                "python": True,
                "patch_application": True,
                "saipen_control": True,
            },
        )
        self.assertFalse(verdict.get("valve_tripped"), verdict)
        _write_policy(root, "on")
        verdict = iteration_verdict.project_iteration_verdict(
            root,
            executor_caps={
                "filesystem_read": True,
                "filesystem_write": True,
                "process_execution": True,
                "git": True,
                "python": True,
                "patch_application": True,
                "saipen_control": True,
            },
        )
        self.assertTrue(verdict.get("valve_tripped"), verdict)

    def test_effect_policy_does_not_mistake_goal_budget_for_an_effect(self):
        root = _build_goal_project(self.base / "effects")
        _write_policy(root, "off")
        loaded = effects.load_policy(root, capability="full")
        self.assertFalse(
            [item for item in loaded["overrides"] if "goal_budget" in item], loaded
        )

    # -- 7. the route projection follows the machine generation --------------
    def test_route_projection_follows_the_current_machine_generation(self):
        """A pruned generation pointer still yields a loadable route.

        `persisted_home_access` judges a recorded machine-runtime generation as
        the CURRENT generation (T-1743). The operator-facing cold route used the
        literal pointer, so after an upgrade it reported `protocol_dir: null`,
        no boot document and no phase module -- a routed action with nothing to
        read. Both owners must apply the same redirect.
        """
        machine = self.base / "machine"
        current = machine / "runtime" / "aaaa1111bbbb2222"
        (current / "saipen" / "phases").mkdir(parents=True, exist_ok=True)
        (current / "saipen" / "BOOT.md").write_text("# boot\n", encoding="utf-8")
        (current / "saipen" / "STYLE.md").write_text(
            f"`style_contract: {CURRENT_STYLE_CONTRACT}`\n", encoding="utf-8"
        )
        (current / "saipen" / "REGISTRY.json").write_text(
            json.dumps(
                {
                    "kind": "saipen-machine-registry",
                    "schema_version": 1,
                    "goal_authority": {"enforcement": "off", "limits": {"waves": 3, "tickets": 20}},
                }
            ),
            encoding="utf-8",
        )
        (machine / "registration.json").write_text(
            json.dumps(
                {
                    "kind": "saipen-machine-runtime",
                    "schema": 1,
                    "runtime": "runtime/aaaa1111bbbb2222",
                    "saipen_version": "8.1.2",
                }
            ),
            encoding="utf-8",
        )
        root = _build_goal_project(
            self.base / "pruned",
            tickets=0,
            waves=0,
            next_action="saipen continue",
            saipen_home=machine / "runtime" / "9999pruned",
        )
        _code, payload = _cli(
            root, "status", "--json", env_extra={"SAIPEN_MACHINE_ROOT": str(machine)}
        )
        route = payload.get("cold_route") or {}
        self.assertIsNotNone(route.get("protocol_dir"), payload)
        self.assertEqual(
            Path(route["protocol_dir"]).resolve(), (current / "saipen").resolve()
        )
        self.assertIsNotNone(route.get("boot"), payload)
        # RED control: without the machine root named, the pointer is a pruned
        # directory under no registered root, so there is nothing to redirect
        # to and the projection must stay empty rather than invent a protocol.
        _code, control = _cli(root, "status", "--json")
        self.assertIsNone((control.get("cold_route") or {}).get("protocol_dir"), control)

    # -- 8. the registry file must parse as the engine expects --------------
    def test_registry_goal_authority_block_is_closed(self):
        registry = json.loads((REPO / "saipen" / "REGISTRY.json").read_text(encoding="utf-8-sig"))
        block = registry["goal_authority"]
        self.assertIn(block["enforcement"], goal_authority.ENFORCEMENT)
        self.assertIsInstance(block["limits"]["waves"], int)
        self.assertIsInstance(block["limits"]["tickets"], int)

    # -- 9. F01/F02: the TRANSITION PRODUCERS follow the policy --------------
    def test_ticket_boundaries_never_trip_while_the_valve_is_off(self):
        """A01/A02/A03/A05: 19->20->21, 39->40->41, 99->100->101 under OFF."""
        for tickets in (19, 20, 39, 40, 99, 100):
            with self.subTest(tickets=tickets):
                project = _Project(
                    self.base / f"off-t{tickets}", CONSUMER_LINEAGE, tickets=tickets
                )
                result = operations.transition_phase(project.root, "REVIEW", "aleks")
                self.assertTrue(result.ok, result.to_dict())
                current = project.read()
                self.assertEqual(current["goal_tickets"], tickets + 1)
                self.assertEqual(current["next_action"], "PHASE REVIEW T-010")
                self.assertNotIn("safety valve", project.log_text())
                self.assertEqual(result.data.get("goal_tickets"), tickets + 1)
                self.assertIsNone(state.binding_brake(current, root=project.root))

    def test_wave_boundaries_never_trip_while_the_valve_is_off(self):
        """A04/A06: 2->3->4 and 9->10 waves without an artificial WAIT."""
        for waves in (2, 3, 9):
            with self.subTest(waves=waves):
                project = _HuntProject(
                    self.base / f"off-w{waves}", CONSUMER_LINEAGE, waves=waves
                )
                result = operations.transition_phase(project.root, "ADD", "aleks")
                self.assertTrue(result.ok, result.to_dict())
                current = project.read()
                self.assertEqual(current["goal_waves"], waves + 1)
                self.assertEqual(current["next_action"], "PHASE ADD")
                self.assertNotIn("safety valve", project.log_text())

    def test_armed_default_ceiling_still_trips_at_twenty(self):
        """B01: the RED control -- an armed 3/20 valve is unchanged."""
        project = _Project(self.base / "armed-default", CONSUMER_LINEAGE, tickets=19)
        _write_policy(project.root, "on")
        result = operations.transition_phase(project.root, "REVIEW", "aleks")
        self.assertTrue(result.ok, result.to_dict())
        current = project.read()
        self.assertEqual(current["goal_tickets"], 20)
        self.assertEqual(current["next_action"], VALVE_WAIT)
        self.assertEqual(state.binding_brake(current, root=project.root)[0], "wait")

    def test_custom_ticket_ceiling_is_enforced_where_it_is_set(self):
        """B02/B03: below and above 20, the operator's number is the boundary."""
        low = _Project(self.base / "armed-low", CONSUMER_LINEAGE, tickets=3)
        _write_policy(low.root, {"enforcement": "on", "tickets": 4})
        self.assertTrue(operations.transition_phase(low.root, "REVIEW", "aleks").ok)
        self.assertEqual(low.read()["goal_tickets"], 4)
        self.assertIn("safety valve", low.read()["next_action"])

        under = _Project(self.base / "armed-under", CONSUMER_LINEAGE, tickets=19)
        _write_policy(under.root, {"enforcement": "on", "tickets": 25})
        self.assertTrue(operations.transition_phase(under.root, "REVIEW", "aleks").ok)
        self.assertEqual(under.read()["goal_tickets"], 20)
        self.assertEqual(under.read()["next_action"], "PHASE REVIEW T-010")

        over = _Project(self.base / "armed-over", CONSUMER_LINEAGE, tickets=24)
        _write_policy(over.root, {"enforcement": "on", "tickets": 25})
        self.assertTrue(operations.transition_phase(over.root, "REVIEW", "aleks").ok)
        self.assertEqual(over.read()["goal_tickets"], 25)
        self.assertIn("safety valve", over.read()["next_action"])

    def test_custom_wave_ceiling_is_enforced_where_it_is_set(self):
        """B04/B05: below and above the historical 3 waves."""
        low = _HuntProject(self.base / "waves-low", CONSUMER_LINEAGE, waves=0)
        _write_policy(low.root, {"enforcement": "on", "waves": 1})
        self.assertTrue(operations.transition_phase(low.root, "ADD", "aleks").ok)
        self.assertEqual(low.read()["goal_waves"], 1)
        self.assertIn("safety valve", low.read()["next_action"])

        high = _HuntProject(self.base / "waves-high", CONSUMER_LINEAGE, waves=2)
        _write_policy(high.root, {"enforcement": "on", "waves": 5})
        self.assertTrue(operations.transition_phase(high.root, "ADD", "aleks").ok)
        self.assertEqual(high.read()["goal_waves"], 3)
        self.assertEqual(high.read()["next_action"], "PHASE ADD")

    def test_session_override_rearms_and_disarms_the_producer(self):
        """B08/B09: the session switch outranks the project at the producer."""
        off_project = _Project(self.base / "sess-on", CONSUMER_LINEAGE, tickets=19)
        _write_policy(off_project.root, "off")
        with mock.patch.dict(os.environ, {goal_authority.ENV_TOGGLE: "20"}):
            self.assertTrue(operations.transition_phase(off_project.root, "REVIEW", "aleks").ok)
        self.assertIn("safety valve", off_project.read()["next_action"])

        on_project = _Project(self.base / "sess-off", CONSUMER_LINEAGE, tickets=19)
        _write_policy(on_project.root, "on")
        with mock.patch.dict(os.environ, {goal_authority.ENV_TOGGLE: "off"}):
            self.assertTrue(operations.transition_phase(on_project.root, "REVIEW", "aleks").ok)
        self.assertEqual(on_project.read()["next_action"], "PHASE REVIEW T-010")

    def test_a_stale_valve_wait_is_not_replanted_by_a_completion(self):
        """A08/A10: the DONE projection stops re-planting a dead budget WAIT."""
        root = _build_goal_project(self.base / "stale-wait")
        current = state.parse_state(
            (root / ".saipen" / "STATE.md").read_text(encoding="utf-8")
        )
        self.assertIsNone(
            operations._tripped_consumer_valve_wait(root, current, VALVE_WAIT)
        )
        _write_policy(root, "on")
        self.assertEqual(
            operations._tripped_consumer_valve_wait(root, current, VALVE_WAIT),
            VALVE_WAIT,
        )

    def test_a_legacy_budget_wait_recovers_outside_done_too(self):
        """A08: recovery is not DONE-specific and needs no operator carrier."""
        root = _build_goal_project(
            self.base / "recover-hunt", tickets=20, next_action=VALVE_WAIT
        )
        path = root / ".saipen" / "STATE.md"
        path.write_text(
            state.patch_state(
                codec.read_doc(path), {"phase": "HUNT", "task": "none"}
            ),
            encoding="utf-8",
        )
        result = reconcile.reconcile_protocol_state(root, "a", dry_run=False)
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(result.get("code"), "REPAIRED", result)
        current = state.parse_state(path.read_text(encoding="utf-8"))
        self.assertEqual(current["next_action"], "saipen continue")
        # Journal history keeps the counters and the old marker; only the
        # claim that a budget boundary still exists is withdrawn.
        self.assertIn("goal_tickets", path.read_text(encoding="utf-8"))

    def test_router_budget_view_uses_the_consumer_project_root(self):
        """F05: promotion routing sees the project override, not the default."""
        root = _build_goal_project(self.base / "router-root")
        goal_state = {"execution_intent": "goal", "goal_waves": 0, "goal_tickets": 20}
        self.assertFalse(router._goal_valve_exhausted(goal_state, root))
        self.assertFalse(router._goal_valve_exhausted(goal_state))
        _write_policy(root, "on")
        self.assertTrue(router._goal_valve_exhausted(goal_state, root))

    def test_capsule_preview_advertises_the_effective_budget(self):
        """F06: preview/status separate fallback ceilings from enforcement."""
        root = _build_goal_project(self.base / "preview")
        binding = {
            "goal_objective": "work",
            "authority_until": "goal_complete",
            "safety_valve_mode": "checkpoint",
        }
        with mock.patch.object(goal_authority, "current_binding", return_value=binding):
            off = goal_authority.propose_capsule(root, {}, [])["preview"]["budget"]
        self.assertFalse(off["enabled"])
        self.assertTrue(off["unlimited"])
        self.assertIsNone(off["waves"])
        self.assertIsNone(off["tickets"])
        self.assertEqual(off["configured"], {"waves": 3, "tickets": 20})
        self.assertEqual(off["effective"], {"waves": None, "tickets": None})

        _write_policy(root, {"enforcement": "on", "tickets": 50, "waves": 10})
        with mock.patch.object(goal_authority, "current_binding", return_value=binding):
            armed = goal_authority.propose_capsule(root, {}, [])["preview"]["budget"]
        self.assertTrue(armed["enabled"])
        self.assertFalse(armed["unlimited"])
        self.assertEqual(armed["effective"], {"waves": 10, "tickets": 50})

    def test_an_operator_stop_survives_the_switched_off_budget(self):
        """E01: OFF removes one brake, never the operator's own."""
        root = _build_goal_project(
            self.base / "operator-brake",
            next_action="WAIT: user brake -- operator asked to stop",
        )
        current = state.parse_state(
            (root / ".saipen" / "STATE.md").read_text(encoding="utf-8")
        )
        brake = state.binding_brake(current, empty_todo=True, root=root)
        self.assertIsNotNone(brake)
        self.assertEqual(brake[0], "wait")


class PlanningIntegrityTests(unittest.TestCase):
    """F03/C01-C08: an execution budget never truncates an objective.

    Planning and execution are different concepts. A 25/50/100-clause objective
    must land in the DURABLE backlog whole; a bounded run then spends its budget
    against that backlog instead of deleting requirements it cannot count.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="saipen-t2271-plan-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    def test_clause_decomposition_keeps_every_requirement(self):
        for count in (25, 50, 100):
            with self.subTest(count=count):
                objective = "; ".join(f"clause {index}" for index in range(1, count + 1))
                steps = operations._goal_plan_steps(objective)
                self.assertEqual(len(steps), count)
                self.assertEqual(steps[0], "clause 1")
                self.assertEqual(steps[-1], f"clause {count}")

    def test_ticket_allocation_has_no_execution_ceiling(self):
        ids = operations._goal_plan_ticket_ids("# Board\n## TODO\n", "# Log\n", 100)
        self.assertEqual(len(ids), 100)
        self.assertEqual(len(set(ids)), 100)
        self.assertEqual(ids[0], "T-1")
        self.assertEqual(ids[-1], "T-100")
        with self.assertRaises(ValueError):
            operations._goal_plan_ticket_ids("# Board\n## TODO\n", "# Log\n", -1)

    def test_goal_entry_plans_every_clause_into_the_durable_backlog(self):
        """C04/C05/C06/C07: whole objective, unique ids, restart-safe backlog.

        The witnessed goal-entry door (the one that actually decomposes an
        objective; an unwitnessed request keeps the single local-Work ticket by
        design) must plan every clause under BOTH polarities.
        """
        from saipen_engine import codec
        from test_operator_origin_support import native_operator, use_case_owner
        from test_t1363_zero_manual_entry import project

        for count in (25, 100):
            for armed in ("off", "on"):
                with self.subTest(count=count, armed=armed):
                    root = project(self)
                    state_path = root / ".saipen" / "STATE.md"
                    state_path.write_text(
                        state.patch_state(
                            codec.read_doc(state_path), {"saipen_home": str(REPO)}
                        ),
                        encoding="utf-8",
                    )
                    use_case_owner(self, root)
                    objective = "; ".join(
                        f"deliver requirement {index}" for index in range(1, count + 1)
                    )
                    with mock.patch.dict(
                        os.environ, {goal_authority.ENV_TOGGLE: armed}
                    ), native_operator(root, objective, action="goal"):
                        result = operations.goal_entry(root, "test-agent", objective)
                    self.assertTrue(result.ok, result.to_dict())
                    board = (root / ".saipen" / "BOARD.md").read_text(encoding="utf-8")
                    ids = re.findall(r"^- \[[ x/]\] (T-\d+) ", board, re.M)
                    self.assertEqual(len(ids), count, board)
                    self.assertEqual(len(set(ids)), count, board)
                    for index in range(1, count + 1):
                        self.assertIn(f"deliver requirement {index}", board)
                    log = (root / ".saipen" / "LOG.md").read_text(encoding="utf-8")
                    self.assertEqual(
                        log.count("ticket added via SAIOPS -- goal entry"), count
                    )
                    current = state.parse_state(
                        (root / ".saipen" / "STATE.md").read_text(encoding="utf-8")
                    )
                    self.assertEqual(current["next_action"], f"PHASE SCOUT {ids[0]}")

    def test_budget_exhaustion_never_deletes_unexecuted_requirements(self):
        """C08: a tripped valve refuses continuation; it does not prune work."""
        root = _build_goal_project(self.base / "keep-requirements")
        requirements = "".join(
            f"- [ ] T-{index} [P1] requirement {index} | verify: ok\n"
            for index in range(1, 26)
        )
        (root / ".saipen" / "BOARD.md").write_text(
            "# Board\n## DOING\n## TODO\n" + requirements + "## DONE\n## BLOCKED\n",
            encoding="utf-8",
        )
        _write_policy(root, "on")
        before = (root / ".saipen" / "BOARD.md").read_bytes()
        code, payload = _cli(root, "cc", "--json")
        self.assertNotEqual(code, 0)
        self.assertEqual(payload.get("code"), "RECONCILE_REAUTH_REQUIRED", payload)
        self.assertEqual((root / ".saipen" / "BOARD.md").read_bytes(), before)


class HostAdapterPolicyTests(unittest.TestCase):
    """F04/D02/D03/D07: host guards resolve the CONSUMER project's policy."""

    ADAPTERS = ("zaicode", "antigravity")

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="saipen-t2271-host-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self._env = mock.patch.dict(os.environ, {}, clear=False)
        self._env.start()
        self.addCleanup(self._env.stop)
        os.environ.pop(goal_authority.ENV_TOGGLE, None)

    @staticmethod
    def _load(host: str):
        path = REPO / "extensions" / "adapters" / host / "saipen-guard.py"
        spec = importlib.util.spec_from_file_location(f"saipen_guard_{host}", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_guard_reads_the_consumer_project_policy(self):
        for host in self.ADAPTERS:
            with self.subTest(host=host):
                root = _build_goal_project(self.base / host)
                module = self._load(host)
                # RED: the guard used to resolve the shipped default regardless
                # of the project, so an armed project still read "not tripped".
                self.assertFalse(module._valve_tripped(root, REPO))
                _write_policy(root, "on")
                self.assertTrue(module._valve_tripped(root, REPO))

    def test_guard_agrees_with_the_canonical_policy_under_a_session_override(self):
        root = _build_goal_project(self.base / "session")
        _write_policy(root, "on")
        for host in self.ADAPTERS:
            module = self._load(host)
            with mock.patch.dict(os.environ, {goal_authority.ENV_TOGGLE: "off"}):
                self.assertFalse(module._valve_tripped(root, REPO))
            with mock.patch.dict(os.environ, {goal_authority.ENV_TOGGLE: "on"}):
                self.assertTrue(module._valve_tripped(root, REPO))


if __name__ == "__main__":
    unittest.main(verbosity=2)
