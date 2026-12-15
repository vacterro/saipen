"""ONE machine-readable answer to "should the model run now?" (SRC-490, T-2330).

A phase name alone used to imply that another agent invocation was required:
`continue` answered `action: PHASE REVIEW T-2328` even when a healthy declared
family owned the tree and the only remaining prerequisite was that run's own
completion event. The host then reactivated the model with nothing executable
to do -- an administrative loop.

This module is the DECISION only. It reads the route the existing owners
already computed and the existing in-flight marker, and projects a closed
disposition beside them. It writes nothing and schedules nothing: the host's
background-job signal remains the resumption trigger, and the atomic in-flight
gate remains the one owner of the frozen tree.

Vocabulary (closed):

* ``RUNNABLE`` -- the routed action can execute in this invocation.
* ``AWAITING_VERIFICATION`` -- a healthy gate holds the tree; do not invoke
  for the routed objective until its completion event. The awaited operation,
  the resumption condition and the successor action are named.
* ``OPERATOR_REQUIRED`` -- the route is a WAIT / operator decision.
* ``RECOVERY_REQUIRED`` -- a journal operation needs inspection or resolution.
* ``TERMINAL`` -- no admissible work remains.

Independent read-only work (the existing parallel lane) is projected as
``independent_work`` rather than as a second routed action, so the machine
still gets one unambiguous answer for the routed objective.
"""

from __future__ import annotations

import re

SCHEMA = 1

RUNNABLE = "RUNNABLE"
AWAITING_VERIFICATION = "AWAITING_VERIFICATION"
OPERATOR_REQUIRED = "OPERATOR_REQUIRED"
RECOVERY_REQUIRED = "RECOVERY_REQUIRED"
TERMINAL = "TERMINAL"

DISPOSITIONS = (
    RUNNABLE,
    AWAITING_VERIFICATION,
    OPERATOR_REQUIRED,
    RECOVERY_REQUIRED,
    TERMINAL,
)

_PHASE_ACTION = re.compile(r"^PHASE\s+[A-Z]+\s+(T-\d+)\s*$")


def _is_phase_action(action: str) -> bool:
    return bool(_PHASE_ACTION.match(str(action or "").strip()))


def project(
    state: dict,
    routed: dict,
    *,
    subject: dict | None = None,
    lane: dict | None = None,
    recovery_pending: bool = False,
    recovery_conflict: bool = False,
    project_ref: str | None = None,
) -> dict:
    """The continuation disposition for one routed answer.

    ``lane`` is the existing ``inflight.lane()`` projection; its presence means
    a healthy gate holds the tree (the marker is only live while its writer
    process runs, so a crashed run never strands this answer).
    """
    action = str(routed.get("action") or "").strip()
    stop_reason = str(routed.get("stop_reason") or "").strip()
    phase = str(state.get("phase") or "").strip() or None
    ticket = str(
        routed.get("ticket")
        or state.get("task")
        or (subject or {}).get("id")
        or ""
    ).strip() or None

    base = {
        "schema": SCHEMA,
        "project_ref": project_ref,
        "ticket": ticket,
        "phase": phase,
        "subject": {
            "ticket": ticket,
            "phase": phase,
            "verification": "IN_FLIGHT" if lane is not None else "PENDING",
        },
        "action": action or None,
        "awaited_operation": None,
        "resume_on": None,
        "successor_action": None,
        "independent_work": {"available": False, "items": []},
        "requires_operator": False,
        "reason": None,
    }

    if recovery_pending or recovery_conflict:
        return {
            **base,
            "disposition": RECOVERY_REQUIRED,
            "runnable": True,
            "reason": (
                "journal recovery is pending; inspect and resolve the operation "
                "before ordinary routing"
            ),
        }

    if not action or action.startswith("WAIT") or routed.get("action_kind") == "wait":
        return {
            **base,
            "disposition": OPERATOR_REQUIRED,
            "runnable": False,
            "requires_operator": True,
            "reason": stop_reason or "the route is a WAIT / operator decision",
        }

    if stop_reason == "NO_ADMISSIBLE_WORK" and not routed.get("future_gate"):
        return {
            **base,
            "disposition": TERMINAL,
            "runnable": False,
            "reason": "no admissible work remains",
        }

    if lane is not None and _is_phase_action(action):
        independent = [
            str(item) for item in (lane.get("parallel_lane") or []) if str(item).strip()
        ]
        awaited = {
            "kind": lane.get("kind"),
            "ticket": lane.get("ticket"),
            "pid": lane.get("pid"),
            "since": lane.get("since"),
        }
        return {
            **base,
            "disposition": AWAITING_VERIFICATION,
            "runnable": False,
            "awaited_operation": awaited,
            "resume_on": (
                f"host background-job completion event for pid {awaited['pid']} "
                "(the gate's own process); a failed or interrupted run makes the "
                "successor action runnable again"
            ),
            "successor_action": action,
            "independent_work": {
                "available": bool(independent),
                "items": independent,
            },
            "reason": (
                "a healthy declared-family gate holds the frozen tree; its record "
                "binds this exact subject"
            ),
        }

    return {
        **base,
        "disposition": RUNNABLE,
        "runnable": True,
        "reason": stop_reason or None,
    }
