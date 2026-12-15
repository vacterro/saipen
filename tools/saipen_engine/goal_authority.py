"""GOAL-01: one continuation grant, independent of who invokes continue.

STATE records the scope. The existing source/journal owners prove its origin;
an invocation, a remembered request or a convenient counter value proves none.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from .registry import load_registry, require_mapping

FIELDS = ("continuation_authority", "authority_source", "authority_until", "safety_valve_mode")
#: The closed set of scopes a grant may carry. Anything else is not a grant.
GRANT_SCOPES = ("goal_complete", "continuous_maintenance")
_LIMITS = require_mapping(require_mapping(load_registry(), "goal_authority"), "limits")
GOAL_WAVE_CAP, GOAL_TICKET_CAP = _LIMITS["waves"], _LIMITS["tickets"]
if any(type(value) is not int or value <= 0 for value in (GOAL_WAVE_CAP, GOAL_TICKET_CAP)):
    raise ValueError("goal authority limits must be positive integers")

#: The bounded-run safety valve is an OPERATOR CONVENIENCE, not a source of
#: authority: the ticket/wave cap exists so one goal grant gets a periodic look
#: at its own work, and switching it off removes that artificial pause. It never
#: grants continuation the operator did not ask for -- a goal run still starts
#: from a real grant, and every other brake (`user brake`, `destructive-op`,
#: `first-publish`, `manual-verify`) keeps its WAIT.
#:
#: Precedence is session > project > protocol registry, so one session can
#: re-arm the cap without editing the project:
#:
#:   * session:  ``SAIPEN_GOAL_BUDGET=on`` | ``off`` | ``<tickets>``
#:   * project:  ``<project>/.saipen/policy.json`` -> ``"goal_budget"``,
#:               either ``"on"``/``"off"`` or
#:               ``{"enforcement": "on"|"off", "tickets": N, "waves": N}``
#:   * registry: ``goal_authority.enforcement`` (+ its ``limits``)
#:
#: A value that cannot be parsed is a CONFIGURATION DIAGNOSTIC, not an
#: authorization: the invalid surface is ignored, the decision falls through to
#: the next precedence level, and ``problem`` names the broken file/variable.
#: A typo in an optional budget must never resurrect a historical execution cap
#: (the shipped default is OFF), and it must never be misread as the operator
#: arming one. Unrelated effect/security policies keep their own fail-safe
#: reading; this one is advisory, so it degrades open and out loud.
POLICY_REL = (".saipen", "policy.json")
POLICY_KEY = "goal_budget"
ENV_TOGGLE = "SAIPEN_GOAL_BUDGET"
ENFORCEMENT = ("on", "off")


def _positive_int(value: object) -> int:
    if isinstance(value, bool) or type(value) is not int or value <= 0:
        raise ValueError(f"expected a positive integer, got {value!r}")
    return value


def _parse_budget_value(value: object) -> tuple[bool, int | None, int | None]:
    """One closed parse for both override surfaces.

    Returns ``(enabled, waves, tickets)`` with ``None`` meaning "keep the
    registry default" for that limit. Anything outside the closed shapes raises.
    """
    if isinstance(value, bool):
        raise ValueError("expected 'on', 'off' or a positive ticket count")
    if type(value) is int:
        return True, None, _positive_int(value)
    if isinstance(value, str):
        token = value.strip().lower()
        if token in ("off", "none", "unlimited"):
            return False, None, None
        if token == "on":
            return True, None, None
        if token.isdecimal():
            return True, None, _positive_int(int(token))
        raise ValueError(
            f"expected 'on', 'off' or a positive ticket count, got {value!r}"
        )
    if isinstance(value, dict):
        unknown = sorted(set(value) - {"enforcement", "waves", "tickets"})
        if unknown:
            raise ValueError("unknown goal_budget key(s): " + ", ".join(unknown))
        enforcement = value.get("enforcement", "on")
        if enforcement not in ENFORCEMENT:
            raise ValueError(f"goal_budget.enforcement must be one of {ENFORCEMENT}")
        waves = _positive_int(value["waves"]) if "waves" in value else None
        tickets = _positive_int(value["tickets"]) if "tickets" in value else None
        return enforcement == "on", waves, tickets
    raise ValueError(f"unsupported goal_budget shape: {type(value).__name__}")


def _registry_policy() -> dict:
    block = require_mapping(load_registry(), "goal_authority")
    enforcement = block.get("enforcement", "off")
    if enforcement not in ENFORCEMENT:
        raise ValueError(f"goal_authority.enforcement must be one of {ENFORCEMENT}")
    return {
        "enabled": enforcement == "on",
        "waves": GOAL_WAVE_CAP,
        "tickets": GOAL_TICKET_CAP,
        "source": "registry",
        "problem": None,
    }


def _finish_policy(policy: dict, source: str, problem: str | None) -> dict:
    """Add the EFFECTIVE view beside the configured ceilings.

    ``waves``/``tickets`` stay the configured ceilings (compatibility: they are
    what an armed valve would use), while ``effective`` says what actually
    governs this run. When the valve is off both effective ceilings are None =
    unlimited, so no consumer has to re-derive "does the number mean anything"
    from ``enabled``.
    """
    enabled = bool(policy["enabled"])
    return {
        **policy,
        "enabled": enabled,
        "source": source,
        "problem": problem,
        "unlimited": not enabled,
        "effective": (
            {"waves": policy["waves"], "tickets": policy["tickets"]}
            if enabled
            else {"waves": None, "tickets": None}
        ),
    }


def budget_policy(root: Path | str | None = None) -> dict:
    """The effective cap: ``{enabled, waves, tickets, source, problem, ...}``.

    Read-only. ``root`` is needed only for the per-project override; without it
    the registry default plus the session variable still decide.

    An unreadable or malformed surface is reported in ``problem`` and SKIPPED:
    the decision falls through to the next precedence level (session > project
    > registry). A broken optional-budget file therefore cannot arm a budget
    the operator did not ask for, and cannot demand one either.
    """
    policy = _registry_policy()
    source = policy["source"]
    problem: str | None = None
    if root is not None:
        path = Path(root).joinpath(*POLICY_REL)
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            raw = None
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raw = None
            problem = f"{path}: {exc}"
        if isinstance(raw, dict) and POLICY_KEY in raw:
            try:
                enabled, waves, tickets = _parse_budget_value(raw[POLICY_KEY])
            except ValueError as exc:
                problem = f"{path}: {POLICY_KEY}: {exc}"
            else:
                policy["enabled"] = enabled
                source = "project"
                if waves is not None:
                    policy["waves"] = waves
                if tickets is not None:
                    policy["tickets"] = tickets
    raw_env = os.environ.get(ENV_TOGGLE)
    if raw_env is not None and raw_env.strip():
        try:
            enabled, waves, tickets = _parse_budget_value(raw_env)
        except ValueError as exc:
            problem = f"{ENV_TOGGLE}: {exc}"
        else:
            policy["enabled"] = enabled
            source = "session"
            if waves is not None:
                policy["waves"] = waves
            if tickets is not None:
                policy["tickets"] = tickets
    return _finish_policy(policy, source, problem)


def effective_caps(root: Path | str | None = None) -> tuple[int, int] | None:
    """``(waves, tickets)`` while the valve is enforced, else ``None``."""
    policy = budget_policy(root)
    return (policy["waves"], policy["tickets"]) if policy["enabled"] else None


def budget_exhausted(state: dict, root: Path | str | None = None) -> bool:
    """One policy-backed goal-boundary decision; it grants no reset authority."""
    if state.get("execution_intent") != "goal":
        return False
    caps = effective_caps(root)
    if caps is None:
        return False
    waves, tickets = caps
    return (
        int(state.get("goal_waves") or 0) >= waves
        or int(state.get("goal_tickets") or 0) >= tickets
    )


def grant_fields(source: str, *, until: str = "goal_complete") -> dict:
    if until not in GRANT_SCOPES:
        until = "goal_complete"
    return dict(zip(FIELDS, ("operator_persistent", source, until, "checkpoint")))


def shape_errors(state: dict) -> list[str]:
    present = [key for key in FIELDS if key in state]
    if not present:
        return []  # Legacy goals are bounded; absence never grants persistence.
    if state.get("execution_intent") != "goal":
        return ["continuation authority is legal only with execution_intent goal"]
    if len(present) != len(FIELDS):
        return ["continuation authority requires the complete authority family"]
    from .registry import load_registry, require_mapping

    policy = require_mapping(load_registry(), "goal_authority")
    for field, key in ((FIELDS[0], "continuation"), (FIELDS[2], "until"), (FIELDS[3], "valve")):
        if state.get(field) not in policy[key]:
            return [f"{field} outside its closed enum"]
    persistent = state[FIELDS[0]] == "operator_persistent"
    valid_until = ("goal_complete", "continuous_maintenance") if persistent else ("budget",)
    valid_valve = ("checkpoint",) if persistent else ("hard_wait",)
    if state[FIELDS[2]] not in valid_until or state[FIELDS[3]] not in valid_valve:
        return ["continuation authority has an inconsistent scope/valve tuple"]
    source = state.get("authority_source")
    if not isinstance(source, str) or not re.fullmatch(r"(?:E|SRC)-0*[1-9][0-9]*", source):
        return ["authority_source must name its SRC or GOAL event"]
    if persistent and not re.fullmatch(r"goal-[0-9a-f]{16}", str(state.get("goal_ingress") or "")):
        return ["persistent authority requires its goal_ingress binding"]
    return []


def persistent(state: dict) -> bool:
    return state.get("continuation_authority") == "operator_persistent" and not shape_errors(state)


def is_continuous_maintenance(state: dict) -> bool:
    """Whether the state CARRIES a continuous-maintenance grant (shape only).

    T-1875 (SRC-304): shape is not proof. This answers "does this STATE claim a
    standing campaign"; every routing decision must use
    `continuous_maintenance_proven` instead, which also walks the operator
    grant. It stays a separate predicate because the pure router has no project
    root to prove against, and because callers that already hold a verified
    grant need a cheap re-check of the tuple they verified.
    """
    if not persistent(state):
        return False
    return (
        state.get("authority_until") == "continuous_maintenance"
        or state.get("continuous_maintenance") in ("authorized", "active", "quiescent", "true")
    )


def continuous_maintenance_proven(root: Path | str | None, state: dict) -> bool:
    """Continuous maintenance authorized AND proved against its operator grant.

    This is the ONE answer `continue` routing may consume. `shape_errors` alone
    proves only that a state file is well-formed; `prove` walks the goal pivot
    journal, the committed entry/transition record and the separated operator
    broker, so a hand-edited STATE cannot promote a bounded goal into a
    standing campaign (SRC-304 G05/G06, H02).
    """
    if root is None or not is_continuous_maintenance(state):
        return False
    try:
        return not prove(root, state)
    except (OSError, ValueError, KeyError, TypeError):
        return False


def protocol_home(root: Path | str) -> bool:
    """SRC-249: the protocol's own repository holds standing operator authority.

    True when the project's canonical lineage is the lineage of the engine
    answering this call: the protocolist working on SAIPEN itself. Its goal
    budget is a self-clearing checkpoint, never a human gate. A consumer
    project, an absent lineage or an unreadable home is not the protocol home.
    """
    from .paths import project_lineage_identity
    from .state import running_home

    try:
        own = project_lineage_identity(root)
        return bool(own) and own == project_lineage_identity(running_home())
    except (OSError, ValueError):
        return False


def protocol_home_checkpoint(root: Path | str, state: dict) -> bool:
    """A tripped goal valve that `cc` clears without an operator (SRC-249)."""
    from .state import parse_wait

    return (
        state.get("execution_intent") == "goal"
        and parse_wait(str(state.get("next_action") or "")) == "safety valve"
        and protocol_home(root)
    )


def trip_checkpoint(root: Path | str, state: dict) -> dict | None:
    """How a TRIPPED budget clears itself, or None when a human must decide.

    T-1864 (SRC-296). The cap counts WORK, not authority: reaching the 20th
    ticket says nothing the original grant did not already say. Writing a
    `WAIT: safety valve ...` there turned a mechanical checkpoint into an
    operator obligation -- the run stopped, a human was asked to type `cc`, and
    the engine then cleared the same counters by itself one command later. The
    budget MUST still exist (it is how an unbounded session gets a periodic
    look at its own work), so the checkpoint is recorded either way; the only
    question this answers is who has to be awake for it.

    It answers `None` -- a real operator boundary -- exactly when the budget is
    the ONLY authority the run has: no persisting grant and no protocol home.
    A bounded grant is the operator saying "do up to N, then ask me", and
    auto-renewing it would fabricate authority. Every other brake in the system
    (`user brake`, `destructive-op`, `first-publish`, `manual-verify`) is
    untouched and keeps its WAIT.
    """
    if not budget_exhausted(state, root):
        return None
    if protocol_home(root):
        return {"source": "protocol_home"}
    if persistent(state):
        try:
            errors = prove(root, state)
        except (OSError, ValueError, KeyError, TypeError):
            # An unreadable grant is not a proven grant. Degrade to the human
            # boundary rather than crashing the transition that tripped the cap.
            return None
        if not errors:
            return {"source": state["authority_source"]}
    return None


def _pin_record(root: Path, record: dict, dependencies: dict) -> None:
    from .journal import Journal, hash_file_dependency

    journal = Journal(root, record["op_id"])
    before = hash_file_dependency(journal.manifest)
    live = journal.read()
    if live != record or before != hash_file_dependency(journal.manifest):
        raise ValueError("continuation journal changed while being read")
    dependencies[journal.manifest.relative_to(root).as_posix()] = before


MAINTENANCE_EXCLUDED_ACTIONS = ("release", "publication")


def active_maintenance_goals(root: Path | str | None) -> list:
    """The unpaused maintenance goals this project still owns.

    T-2294 R006 (F02): the maintenance-recovery precondition and the
    granted-policy digest both ask "which maintenance goal is the grant
    bound to". That owner was referenced but never existed, so every
    caller raised AttributeError, the precondition swallowed it, and the
    authority-only restore path was dead while still advertising itself.

    A goal counts only when it carries the MAINTENANCE scope and the
    operator has not paused it: a withdrawal is never silently re-armed.
    """
    from .persistent_goal import SCOPE_MAINTENANCE, list_goals

    try:
        goals = list_goals(root)
    except (OSError, ValueError, TypeError):
        return []
    return [
        goal
        for goal in goals
        if str(goal.authorization_scope or "") == SCOPE_MAINTENANCE
        and not bool(getattr(goal, "paused", False))
    ]


def maintenance_goal_digest(goal) -> str:
    """Canonical SHA-256 digest over a registered maintenance PersistentGoal's identity."""
    payload = {
        "goal_id": str(getattr(goal, "goal_id", "")),
        "project_id": str(getattr(goal, "project_id", "")),
        "title": str(getattr(goal, "title", "")),
        "objective": str(getattr(goal, "objective", "")),
        "authorization_scope": str(getattr(goal, "authorization_scope", "")),
        "evidence_provider": str(getattr(goal, "evidence_provider", "")),
        "success_criteria": dict(getattr(goal, "success_criteria", None) or {}),
        "admission_policy": dict(getattr(goal, "admission_policy", None) or {}),
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def maintenance_policy_drift(
    root: Path | str, goal_id: str, expected_digest: str | None
) -> list[str]:
    """Did the granted goal's policy move since the admission decision?

    The authority gate proves the grant against the LIVE goal file, but that
    proof and the ticket write are separate steps. This re-reads the goal from
    disk and compares its canonical digest against the one the admission was
    made on, so a policy edit landing in that window refuses the write instead
    of slipping under an already-green proof. `expected_digest` is None only
    when the caller had no granted policy to bind.
    """
    from .persistent_goal import get_goal

    if not expected_digest:
        return []
    goal = get_goal(Path(root), goal_id)
    if goal is None:
        return [f"maintenance goal {goal_id!r} disappeared after the admission decision"]
    live = maintenance_goal_digest(goal)
    if live != expected_digest:
        return [
            f"maintenance goal {goal_id!r} policy changed between evaluation and "
            f"admission ({expected_digest} -> {live}); the standing grant no longer "
            "covers this policy and fresh operator approval is required"
        ]
    return []


def _normalize_objective(text: object) -> str:
    return " ".join(str(text or "").split())


def is_protected_goal_request(root: Path | str, text: str) -> dict | None:
    """Classify whether a user request text targets or mimics a protected operator goal.

    A model may propose engineering work, but may NOT create or renew operator-owned
    maintenance goals by imitating their goal-entry text without operator carrier.
    """
    clean_text = _normalize_objective(text)
    if not clean_text:
        return None
    for goal in active_maintenance_goals(root):
        goal_obj = _normalize_objective(goal.objective)
        if clean_text == goal_obj or clean_text.lower() == goal_obj.lower():
            return {
                "protected": True,
                "goal_id": goal.goal_id,
                "scope": goal.authorization_scope,
                "objective": goal.objective,
                "reason": "exact match for registered maintenance goal objective",
            }
        if "authorize the current self-maintenance" in clean_text.lower():
            return {
                "protected": True,
                "goal_id": goal.goal_id,
                "scope": goal.authorization_scope,
                "objective": goal.objective,
                "reason": "requests self-maintenance goal authorization",
            }
        if len(clean_text) > 30 and (
            clean_text.lower() in goal_obj.lower() or goal_obj.lower() in clean_text.lower()
        ):
            return {
                "protected": True,
                "goal_id": goal.goal_id,
                "scope": goal.authorization_scope,
                "objective": goal.objective,
                "reason": "paraphrases registered maintenance goal objective",
            }
    return None


def protected_goal_blocker(root: Path | str, protected: dict, tickets: dict) -> str | None:
    """Reuse exact blocked Source membership, or the same classifier hit.

    Maintenance prose never links Work by itself. A BLOCKED ticket qualifies
    when (a) it carries the exact blocked Source membership whose request
    clause equals the protected objective, or (b) the ONE protected-goal
    classifier already reads its description as a request to authorize the
    SAME registered goal. Both are mechanical; neither compares free prose.
    """
    from . import intake

    index = intake._read_index(Path(root)).get("active", {})
    objective = _normalize_objective(protected["objective"])
    matches = []
    for ticket_id, ticket in tickets.items():
        fields = ticket.get("fields") or {}
        blocker = str(fields.get("blocker") or "").partition(" -- ")[0].strip()
        if ticket.get("section") != "## BLOCKED" or blocker not in (
            "CONTINUATION_AUTHORITY_UNPROVEN", "BLOCKED_AUTHORITY_GATE",
        ):
            continue
        receipts = str(fields.get("source_receipts") or "").split(",")
        for receipt in (value.strip() for value in receipts if value.strip()):
            found = intake.read_body(root, receipt)
            meta = found.get("meta") or {}
            if (not found.get("ok") or found.get("location") != "active"
                    or meta.get("source_kind") not in intake.REQUEST_KINDS
                    or not intake.is_linked_to(meta, ticket_id)
                    or not intake.is_linked_to(index.get(receipt), ticket_id)):
                continue
            body = found.get("body") or ""
            request = intake.request_clause_text(body) or body
            if _normalize_objective(request) == objective:
                matches.append(ticket_id)
                break
    if matches:
        return matches[0] if len(matches) == 1 else None
    # (b) The same protected-goal classifier on an existing BLOCKED row: the
    # authorization request already exists, so this request links to it and
    # never creates duplicate Work.
    for ticket_id, ticket in tickets.items():
        if ticket.get("section") != "## BLOCKED":
            continue
        description = str(ticket.get("description") or "")
        if not description:
            continue
        classified = is_protected_goal_request(root, description)
        if classified is not None and classified.get("goal_id") == protected.get("goal_id"):
            matches.append(ticket_id)
    return matches[0] if len(matches) == 1 else None


def maintenance_binding_fields(
    root: Path | str, pivot_objective: str, *, goal_id: str | None = None
) -> dict:
    """The exact maintenance identity a `continuous_maintenance` grant binds.

    SRC-393 P0-2. The continuation binding used to be derived from the latest
    committed goal pivot alone, so a capsule for the operator's self-maintenance
    objective described whatever a historic test pivot said ("T-1599 (SRC-164):
    test1") and the apply path wrote that old goal's authority into STATE. This
    binds the grant to the registered PersistentGoal instead:

    * exactly ONE unpaused MAINTENANCE goal (ambiguous -> fail closed);
    * its canonical objective must EQUAL the current pivot objective (a test
      pivot can never stand in for the maintenance objective);
    * the goal must belong to this project;
    * the identity digest is returned so proposal, apply and `prove` agree.

    Raises ValueError -- fail closed -- on any mismatch, so a wrong goal, a
    stale source, an altered objective, a mismatched provider or a mismatched
    project never produces a capsule at all.
    """
    goals = active_maintenance_goals(root)
    if not goals:
        raise ValueError("no unpaused maintenance goal is registered in this project")
    if goal_id is not None:
        goals = [goal for goal in goals if goal.goal_id == goal_id]
        if not goals:
            raise ValueError(f"maintenance goal {goal_id!r} is not registered as ACTIVE")
    if len(goals) != 1:
        raise ValueError(
            "ambiguous maintenance objective: "
            f"{len(goals)} ACTIVE MAINTENANCE goals ({', '.join(g.goal_id for g in goals)})"
        )
    goal = goals[0]
    if _normalize_objective(goal.objective) != _normalize_objective(pivot_objective):
        # SRC-395: the operator must not have to guess the goal identity. The
        # refusal carries the exact canonical objective so the approval surface
        # can print the one entry command that resolves it.
        raise MaintenanceObjectiveMismatch(
            goal.goal_id,
            _normalize_objective(goal.objective),
            "the current goal pivot does not describe the registered maintenance goal "
            f"{goal.goal_id!r}; re-enter the goal with its exact objective before approving",
        )
    if (
        _normalize_objective(goal.project_id)
        and _normalize_objective(goal.project_id) != _normalize_objective(Path(root).name)
    ):
        raise ValueError(
            f"maintenance goal {goal.goal_id!r} belongs to another project ({goal.project_id!r})"
        )
    return {
        "maintenance_goal_id": goal.goal_id,
        "maintenance_goal_digest": maintenance_goal_digest(goal),
        "maintenance_scope": _normalize_objective(goal.authorization_scope).upper(),
        "maintenance_provider": goal.evidence_provider,
        "excluded_actions": list(MAINTENANCE_EXCLUDED_ACTIONS),
    }


def _resolve_maintenance_goal(root: Path, pivot_objective: str, dependencies: dict):
    """Resolve and bind the unique registered maintenance PersistentGoal (T-2023/SRC-393)."""
    from .journal import hash_file_dependency
    from .paths import project_identity
    from .persistent_goal import SCOPE_MAINTENANCE, goals_dir, list_goals

    goals = [
        g for g in list_goals(root) if str(g.authorization_scope or "") == SCOPE_MAINTENANCE
    ]
    if not goals:
        raise ValueError("no registered maintenance goal exists for this project")
    if len(goals) > 1:
        raise ValueError(
            "ambiguous maintenance goals registered: "
            + ", ".join(g.goal_id for g in goals)
        )
    goal = goals[0]
    expected_project_ids = {root.name, root.resolve().name}
    try:
        ident = project_identity(root)
        if ident:
            expected_project_ids.add(ident)
    except (OSError, ValueError):
        pass
    if str(goal.project_id or "").strip() not in expected_project_ids:
        raise ValueError(
            f"maintenance goal '{goal.goal_id}' belongs to another project "
            f"({goal.project_id!r}, expected {root.name!r})"
        )
    if " ".join(str(goal.objective or "").split()) != " ".join(str(pivot_objective or "").split()):
        raise ValueError(
            f"the live goal pivot does not describe the registered maintenance goal '{goal.goal_id}'"
        )
    goal_file = goals_dir(root) / f"{goal.goal_id}.json"
    if goal_file.is_file():
        dependencies[goal_file.relative_to(root).as_posix()] = hash_file_dependency(goal_file)
    return goal


def current_binding(
    root: Path | str, state: dict, history_events, dependencies: dict, *, until: str | None = None
) -> dict:
    """Bind a prospective grant to an existing, committed goal, never rename it.

    `until` is the SCOPE the operator asked for. It is never inferred from a
    convenient default when the caller is validating a capsule: the capsule is
    the only place a wider scope may be requested, and the closed set below is
    the only set it can land in. Omitted, it reads the goal's own recorded
    scope, which keeps `prove`/`transition_grant` re-deriving exactly what was
    granted.
    """
    from .journal import Journal, hash_file_dependency
    from .cold_recovery import goal_ingress_identity
    from .paths import project_lineage_identity

    if until is None:
        # A persistent state re-derives the scope it actually carries; a
        # bounded goal carries `budget`, which is not a grant scope at all.
        carried = state.get("authority_until")
        until = carried if carried in GRANT_SCOPES else "goal_complete"
    if until not in GRANT_SCOPES:
        raise ValueError("the requested grant scope is outside the closed set")
    root = Path(root)
    if state.get("execution_intent") != "goal":
        raise ValueError("an existing active goal is required")
    identity_path = root / ".saipen/IDENTITY.md"
    before = hash_file_dependency(identity_path)
    lineage = project_lineage_identity(root)
    if not lineage or before != hash_file_dependency(identity_path):
        raise ValueError("canonical project lineage is absent or changed")
    dependencies[".saipen/IDENTITY.md"] = before
    pivots = [
        e
        for e in history_events
        if e.get("taxonomy") == "DEC"
        and str(e.get("text") or "").startswith("goal pivot -- ")
        and int(e.get("event") or 0) <= int(state.get("last_event") or 0)
    ]
    if not pivots:
        raise ValueError("the original goal objective cannot be recovered")
    pivot = pivots[-1]
    original = Journal(root, str(pivot.get("op_id") or "")).read()
    if (
        original.get("status") != "COMMITTED"
        or original.get("operation") not in {"goal", "goal_entry"}
        or original.get("project_lineage") != lineage
    ):
        raise ValueError("the original goal has no committed journal in this project lineage")
    _pin_record(root, original, dependencies)
    event = {
        k: pivot.get(k)
        for k in ("date", "event", "parent", "ticket", "agent", "op_id", "taxonomy", "text")
    }
    digest = hashlib.sha256(
        json.dumps(event, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    original_grant = (original.get("receipt_metadata") or {}).get("goal_authority")
    if original_grant is not None and not isinstance(original_grant, dict):
        raise ValueError("the original goal authority metadata is malformed")
    original_grant = original_grant or {}
    ingress = original_grant.get("goal_ingress") or goal_ingress_identity(digest, lineage)
    if not re.fullmatch(r"goal-[0-9a-f]{16}", str(ingress)):
        raise ValueError("the original goal ingress binding is invalid")
    objective = pivot["text"][len("goal pivot -- ") :]
    binding = {
        "kind": "saipen-goal-continuation",
        "project_lineage": lineage,
        **grant_fields(f"E-{pivot['event']}", until=until),
        "goal_objective": objective,
        "goal_event_sha256": digest,
        "goal_ingress": ingress,
    }
    if until == "continuous_maintenance":
        goal = _resolve_maintenance_goal(root, objective, dependencies)
        binding.update(
            {
                "maintenance_goal_id": goal.goal_id,
                "maintenance_scope": goal.authorization_scope,
                "maintenance_provider": goal.evidence_provider,
                "maintenance_goal_digest": maintenance_goal_digest(goal),
                "excluded_actions": list(MAINTENANCE_EXCLUDED_ACTIONS),
            }
        )
    return binding


def propose_capsule(
    root: Path | str,
    state: dict,
    history_events,
    *,
    until: str = "continuous_maintenance",
) -> dict:
    """Derive a read-only pasteable operator approval capsule and preview (T-2023/SRC-393).

    Fails closed with `PROPOSAL_UNAVAILABLE` whenever the live goal pivot or
    registered maintenance PersistentGoal cannot be bound unambiguously.
    """
    try:
        binding = current_binding(root, state, history_events, {}, until=until)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {"ok": False, "code": "PROPOSAL_UNAVAILABLE", "detail": str(exc)}
    excluded = list(binding.get("excluded_actions") or MAINTENANCE_EXCLUDED_ACTIONS)
    policy = budget_policy(root)
    capsule_text = json.dumps(
        binding, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return {
        "ok": True,
        "code": None,
        "capsule": binding,
        "capsule_text": capsule_text,
        "preview": {
            "objective": binding["goal_objective"],
            "allowed_operations": [
                "scout",
                "build",
                "verify",
                "review",
                "ship",
                "maintain",
            ],
            "project": Path(root).name,
            "scope": binding["authority_until"],
            # F06: the preview advertises the EFFECTIVE budget, not the
            # historical 3/20 pair. The configured fallback ceilings stay
            # visible beside it so an operator can see what an armed valve
            # would use, but `enabled`/`unlimited`/`effective` say what is
            # actually enforced right now.
            "budget": {
                "enabled": policy["enabled"],
                "unlimited": policy["unlimited"],
                "configured": {
                    "waves": policy["waves"],
                    "tickets": policy["tickets"],
                },
                "effective": policy["effective"],
                "source": policy["source"],
                "problem": policy["problem"],
                "waves": policy["effective"]["waves"],
                "tickets": policy["effective"]["tickets"],
                "valve": binding["safety_valve_mode"],
            },
            "expiry_policy": "checkpointed until native host origin is revoked or goal changes",
            "revocation_path": (
                "native host broker revoke-origin only (no public CLI revocation command)"
            ),
            "excluded_actions": excluded,
        },
    }


def parse_capsule(text: str) -> dict:
    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError("duplicate authorization field")
            value[key] = item
        return value

    value = json.loads(text, object_pairs_hook=unique)
    if not isinstance(value, dict):
        raise ValueError("goal authorization must be an explicit JSON capsule")
    return value


def source_proof(
    root: Path | str, receipt: str, binding: dict, dependencies: dict, *, operation=None,
    capability="goal_pivot",
) -> dict:
    """Use SRC-164's immutable origin; a later carrier cannot promote a source."""
    from . import intake, operator_task
    from .distribution import distribution_record_rel, quarantine_body_rel
    from .journal import hash_file_dependency
    from .retirement import RETIRED_DIR

    root = Path(root)
    if not re.fullmatch(r"SRC-[0-9]+", str(receipt)):
        raise ValueError("goal authorization requires its ingress receipt")
    paths = [
        f"{prefix}/{receipt}{suffix}"
        for prefix in (".saipen/intake/active", ".saipen/archive/source", RETIRED_DIR)
        for suffix in (".md", ".meta.json")
    ]
    paths.extend((distribution_record_rel(receipt), quarantine_body_rel(receipt)))
    pins = {p: hash_file_dependency(root / p) for p in paths}
    found = intake.read_body(root, receipt)
    meta = found.get("meta") or {}
    if operation is None:
        authorized = operator_task.authority_for_receipt(root, receipt).get(capability, False)
    else:
        from .host_authority_client import verify_operator_goal

        provenance = meta.get("request_provenance") or {}
        authorized = (
            capability == "goal_pivot"
            and provenance.get("witness") == operator_task.WITNESS_CARRIER
            and verify_operator_goal(
                provenance.get("operator_origin"), project=root, operation=operation,
                grant={key: binding[key] for key in (*FIELDS, "goal_ingress")},
            )
        )
    if (
        not found.get("ok")
        or found.get("location") not in {"active", "archive"}
        or meta.get("source_kind") != "user_instruction"
        or meta.get("status") not in {intake.ACTIVE_STATUS, intake.CLOSED_STATUS}
        or meta.get("projection_policy") != intake.PROJECTION_AUTHORITY_ONLY
        or (found.get("distribution") or {}).get("state") != intake.DISTRIBUTABLE
        or not authorized
        or parse_capsule(found.get("body") or "") != binding
    ):
        raise ValueError("goal authorization source is invalid, revoked or not operator-backed")
    if pins != {p: hash_file_dependency(root / p) for p in paths}:
        raise ValueError("goal authorization source changed while being read")
    dependencies.update(pins)
    return {
        "receipt": receipt,
        "source_sha256": meta["source_sha256"],
        "request_provenance": meta["request_provenance"],
    }


def transition_grant(
    root: Path | str, state: dict, history_events, dependencies: dict
) -> dict | None:
    from .journal import semantic_receipts_for_operation_safe

    root = Path(root)
    records, errors = semantic_receipts_for_operation_safe(root, "goal_authorize")
    if errors:
        raise ValueError("continuation transition journal is corrupt: " + "; ".join(errors[:2]))
    binding = current_binding(root, state, history_events, dependencies)
    for record in records:
        grant = (record.get("receipt_metadata") or {}).get("goal_authority_transition")
        if not isinstance(grant, dict) or grant.get("binding") != binding:
            continue
        if (
            record.get("status") != "COMMITTED"
            or record.get("project_lineage") != binding["project_lineage"]
            or grant.get("goal_ingress") != state.get("goal_ingress")
            or any(binding[key] != state.get(key) for key in FIELDS)
        ):
            continue
        events = [
            e
            for e in history_events
            if e.get("op_id") == record["op_id"]
            and e.get("event") == grant.get("transition_event")
            and e.get("taxonomy") == "DEC"
            and str(e.get("text") or "").startswith("goal authority transition -- ")
            and int(e.get("event") or 0) <= int(state.get("last_event") or 0)
        ]
        if len(events) != 1:
            continue
        source = source_proof(
            root, grant.get("authorization_receipt"), binding, dependencies,
            operation=record["op_id"],
        )
        if source["source_sha256"] != grant.get("authorization_sha256") or source[
            "request_provenance"
        ] != grant.get("request_provenance"):
            raise ValueError("continuation grant disagrees with its original ingress")
        _pin_record(root, record, dependencies)
        return record
    return None

def prove(root: Path | str, state: dict, *, history_events=None, dependencies=None) -> list[str]:
    """Verify the original grant, not a stronger carrier supplied on a retry."""
    errors = shape_errors(state)
    if errors or not persistent(state):
        return errors
    from . import operator_task

    source = state["authority_source"]
    if not source.startswith("E-"):
        return ["persistent authority requires its canonical goal-entry event"]
    from .journal import Journal, hash_file_dependency, semantic_receipts_for_operation_safe
    from .log import read_history_snapshot

    if history_events is None:
        history_events = read_history_snapshot(Path(root), lean=True).events
    pivots = [event for event in history_events if event.get("taxonomy") == "DEC"
              and str(event.get("text") or "").startswith("goal pivot --")
              and int(event.get("event") or 0) <= int(state.get("last_event") or 0)]
    if not pivots or source != f"E-{pivots[-1]['event']}":
        return ["persistent authority does not name the current goal pivot"]
    records, problems = semantic_receipts_for_operation_safe(Path(root), "goal_entry")
    if problems:
        return ["continuation grant journal is corrupt: " + "; ".join(problems[:2])]
    for record in records:
        metadata = record.get("receipt_metadata")
        grant = metadata.get("goal_authority") if isinstance(metadata, dict) else None
        if not isinstance(grant, dict) or grant.get("authority_source") != source:
            continue
        if (record.get("status") != "COMMITTED"
                or record.get("op_id") != pivots[-1].get("op_id")
                or grant.get("goal_ingress") != state.get("goal_ingress")):
            continue
        if any(grant.get(key) != state[key] for key in FIELDS):
            continue
        from .host_authority_client import verify_operator_goal

        provenance = grant.get("request_provenance") or {}
        if (provenance.get("witness") == operator_task.WITNESS_CARRIER
                and verify_operator_goal(
                    provenance.get("operator_origin"), project=root, operation=record["op_id"],
                    grant={key: state[key] for key in (*FIELDS, "goal_ingress")},
                )):
            if dependencies is not None:
                journal = Journal(Path(root), record["op_id"])
                try:
                    before = hash_file_dependency(journal.manifest)
                    live = journal.read()
                    after = hash_file_dependency(journal.manifest)
                except (OSError, ValueError):
                    return ["continuation grant became unreadable while being read"]
                if live != record or before != after:
                    return ["continuation grant changed while being read"]
                dependencies[journal.manifest.relative_to(Path(root)).as_posix()] = before
            return []
    try:
        if transition_grant(root, state, history_events,
                            dependencies if dependencies is not None else {}):
            return []
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return ["continuation authority transition is invalid: " + str(exc)]
    return ["persistent authority has no committed operator grant for this goal"]


def describe(root: Path | str, state: dict, *, history_events=None) -> dict:
    """Explain existing proof; status never captures or upgrades authority."""
    due = budget_exhausted(state, root)
    errors = prove(root, state, history_events=history_events)
    budget = budget_policy(root)
    budget_enabled = bool(budget.get("enabled"))
    configured = {
        "continuation_authority": state.get("continuation_authority"),
        "authority_until": state.get("authority_until"),
        "safety_valve_mode": state.get("safety_valve_mode"),
    }
    in_goal = state.get("execution_intent") == "goal"
    hard_wait_active = bool(
        in_goal and due and budget_enabled and state.get("safety_valve_mode") == "hard_wait"
    )
    if errors:
        return {
            "state": "invalid",
            "detail": "Persistent authority invalid or revoked: " + "; ".join(errors),
            "original_event": state.get("authority_source"),
            "checkpoint_due": due,
            "budget": budget,
            "configured": configured,
            "effective": {
                "continuation_authority": "invalid",
                "safety_valve_mode": str(state.get("safety_valve_mode") or "off") if budget_enabled else "off",
                "hard_wait_active": False,
                "budget_enabled": budget_enabled,
            },
        }
    if persistent(state):
        return {
            "state": "persistent_verified",
            "detail": "Persistent operator authority verified"
            + ("; goal checkpoint reached" if due else ""),
            "original_event": state["authority_source"],
            "checkpoint_due": due,
            "budget": budget,
            "configured": configured,
            "effective": {
                "continuation_authority": "operator_persistent",
                "safety_valve_mode": str(state.get("safety_valve_mode") or "off") if budget_enabled else "off",
                "hard_wait_active": False,
                "budget_enabled": budget_enabled,
            },
        }
    if in_goal and protocol_home(root):
        return {
            "state": "protocol_home",
            "detail": "Protocol home: the goal budget checkpoint clears itself on cc",
            "original_event": state.get("authority_source"),
            "checkpoint_due": due,
            "budget": budget,
            "configured": configured,
            "effective": {
                "continuation_authority": "protocol_home",
                "safety_valve_mode": str(state.get("safety_valve_mode") or "off") if budget_enabled else "off",
                "hard_wait_active": False,
                "budget_enabled": budget_enabled,
            },
        }
    if not budget_enabled:
        valve_note = (
            " (configured safety_valve_mode=hard_wait is inactive while budget is disabled)"
            if in_goal and state.get("safety_valve_mode") == "hard_wait"
            else ""
        )
        detail = "No persistent grant; budget valve is off" + valve_note
    else:
        detail = "Bounded authority requires operator" if due else "No persistent grant"
    return {
        "state": "bounded" if in_goal else "inactive",
        "detail": detail,
        "original_event": state.get("authority_source"),
        "checkpoint_due": due,
        "budget": budget,
        "configured": configured,
        "effective": {
            "continuation_authority": (
                ("operator_required" if budget_enabled else "unbounded_budget_off")
                if in_goal
                else "inactive"
            ),
            "safety_valve_mode": str(state.get("safety_valve_mode") or "off") if budget_enabled else "off",
            "hard_wait_active": hard_wait_active,
            "budget_enabled": budget_enabled,
        },
    }

def fresh_cc_provenance(root: Path | str | None = None) -> dict | None:
    """A declared operator carrier for the resume key, not CLI spelling."""
    from . import operator_task
    from .commands import resume_policy

    for text in resume_policy()["operator_inputs"]:
        provenance = operator_task.witness(text, root=root)
        if not provenance.get("code") and operator_task.authority_for_provenance(
            provenance, root=root,
        )["reset_bounded_authority"]:
            return provenance
    return None


def _detect_session_host(env: dict | None = None) -> str | None:
    """Identify the current host adapter conservatively for error diagnostics only.

    Environment markers NEVER grant continuation or protocol-home authority;
    they only let refusal messages state accurately when the current host lacks
    a native prompt hook to deliver ``operator_carrier``.
    """
    import os

    source = os.environ if env is None else env
    explicit = str(source.get("SAIPEN_HOST") or source.get("AGENT_HOST") or "").strip().lower()
    if explicit:
        return explicit
    # Prefer OS process ancestry over ambient machine env vars when inspecting
    # the live process (e.g. Antigravity `agy.exe` opened while ambient
    # ZAICODE_HOME is set in the Windows user profile).
    if env is None:
        from . import host_authority_process as _proc

        os_info = _proc.identify_actual_host(env=source)
        if os_info.get("source") == "os_ancestry" and os_info.get("actual_host") not in (None, "unknown"):
            return str(os_info["actual_host"])
    from . import operator_task

    if operator_task.is_freebuff_host(source):
        return "freebuff"
    if any(source.get(k) for k in ("ANTIGRAVITY_AGENT", "ANTIGRAVITY_CLI_ALIAS", "ANTIGRAVITY_SESSION")):
        return "antigravity"
    if any(source.get(k) for k in ("GEMINI_CLI", "GEMINI_SESSION_ID")):
        return "gemini"
    if any(source.get(k) for k in ("ZAICODE_HOME", "ZCODE_HOME", "ZCODE_SESSION")):
        return "zaicode"
    if any(source.get(k) for k in ("OPENCODE", "OPENCODE_SESSION_ID")):
        return "opencode"
    if any(source.get(k) for k in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")):
        return "claude"
    return None


def host_ingress_capability(host: str | None = None, *, env: dict | None = None) -> dict | None:
    """Look up adapter prompt-ingress capability from extensions/adapters/registry.json."""
    target = (host or _detect_session_host(env) or "").strip().lower()
    if not target:
        return None
    from . import state as state_mod

    reg_path = state_mod.running_home() / "extensions" / "adapters" / "registry.json"
    try:
        reg = json.loads(reg_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    adapters = reg.get("adapters") if isinstance(reg, dict) else None
    if not isinstance(adapters, list):
        return None
    entry = next(
        (item for item in adapters if isinstance(item, dict) and str(item.get("id") or "").lower() == target),
        None,
    )
    if entry is None:
        return None
    cap = entry.get("operator_ingress_capability") or {}
    prompt_avail = bool(cap.get("host_prompt_available"))
    return {
        "host": str(entry.get("id") or target),
        "host_prompt_available": prompt_avail,
        "separated_authority": bool(entry.get("separated_authority") or entry.get("admission_authority")),
        "pre_output_interception": str(entry.get("pre_output_interception") or "NONE"),
        "prompt_to_work_binding": str(cap.get("prompt_to_work_binding") or "NOT_INSTALLED"),
        "can_deliver_operator_carrier": prompt_avail,
    }


def bounded_resume_requirement(*, host: str | None = None) -> dict:
    """ONE missing-input description for the valve executor and its projections."""
    cap = host_ingress_capability(host=host)
    if cap is not None and not cap["host_prompt_available"]:
        host_id = cap["host"]
        return {
            "mode": "wait",
            "detail": (
                "bounded run requires a fresh operator cc through authenticated native ingress; "
                f"host adapter {host_id!r} exposes no prompt hook"
            ),
            "required_ingress": "operator_carrier",
            "canonical_next_command": None,
            "host_capability": cap,
            "operator_action": (
                f"Host {host_id!r} has no native prompt-hook ingress "
                f"(host_prompt_available=false, separated_authority={str(cap['separated_authority']).lower()}), "
                "so an agent CLI replay cannot deliver authenticated operator_carrier cc here. "
                "Send fresh cc from a prompt-hook-capable host (such as Antigravity, ZAICODE, OpenCode, or Claude Code)."
            ),
        }
    result = {
        "mode": "wait",
        "detail": "bounded run requires a fresh operator cc through authenticated native ingress",
        "required_ingress": "operator_carrier",
        "canonical_next_command": None,
        "operator_action": (
            "Send fresh cc through authenticated native host ingress; an agent CLI replay "
            "cannot renew this budget. Restore the host ingress bridge if it is unavailable."
        ),
    }
    if cap is not None:
        result["host_capability"] = cap
    return result


def reset_authority(
    root: Path | str, state: dict, source: str | None = None, *, host: str | None = None
) -> dict:
    """Decide whether this reset spends an existing grant or a fresh one."""
    from . import operator_task

    home = protocol_home(root)
    if source is not None and not home and not operator_task.authority_for_receipt(
        Path(root), source
    )["reset_bounded_authority"]:
        return {"mode": "wait", "detail": "the named Source has no operator reset authority"}
    if not budget_policy(root)["enabled"]:
        # The cap is switched off for this project/session, so there is no
        # budget boundary to reauthorize. The grant itself is untouched.
        return {"mode": "reauthorize", "source": "budget_disabled"}
    if persistent(state):
        errors = prove(root, state)
        return ({"mode": "wait", "detail": "; ".join(errors)} if errors
                else {"mode": "checkpoint", "source": state["authority_source"]})
    if home:
        return {"mode": "reauthorize", "source": "protocol_home"}
    if source is not None:
        return {"mode": "reauthorize", "source": source}
    provenance = fresh_cc_provenance(root=root)
    if provenance:
        return {"mode": "reauthorize", "source": "operator_carrier", "provenance": provenance}
    return bounded_resume_requirement(host=host)


def goal_completion_verdict(
    state: dict,
    tickets: dict,
    audit_inbox: dict | None = None,
    future_gate: dict | None = None,
    now=None,
    publication_evidence=None,
    source_generation: str | None = None,
    persistent_goals=None,
    source_evidence: dict | None = None,
    discovery_dispatch: dict | None = None,
    current_agent: str | None = None,
) -> dict:
    """Truthful goal completion verdict (SAIHANDOFF / T-1619 / MAINTENANCE GOAL-01).

    Distinguishes ALL_REQUIREMENTS_COMPLETE / ALL_WORK_COMPLETE from
    NO_ADMISSIBLE_WORK (IDLE_BLOCKED_EXTERNAL, IDLE_OPERATOR_REQUIRED,
    IDLE_FUTURE_GATED).

    ONE consumer of the same evidence envelope `classify_idle_work` reads: the
    publication carrier, discovery carriers and the CERTIFIED completion law
    travel through unchanged, so a caller can never hold a completion claim the
    classifier withheld.
    """
    from .board import classify_idle_work

    return classify_idle_work(
        tickets,
        audit_inbox=audit_inbox,
        future_gate=future_gate,
        state=state,
        now=now,
        persistent_goals=persistent_goals,
        source_evidence=source_evidence,
        publication_evidence=publication_evidence,
        source_generation=source_generation,
        discovery_dispatch=discovery_dispatch,
        current_agent=current_agent,
    )
