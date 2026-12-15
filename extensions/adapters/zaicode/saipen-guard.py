"""ZAICODE transport for authenticated operator ingress and turn continuation.

This artifact is the host's own hook: it mints nothing itself. For an operator
event it asks the separated SAIPEN host-authority broker to seal an
`operator_origin`, binds that origin to the delivered ingress envelope, and
writes the envelope into the engine's ingress cache. A model can write the same
bytes; it cannot produce a broker-sealed origin.

The same artifact is the host's iteration controller (T-2232). ZAICODE runs
`Stop` hooks before it accepts a model turn as final and continues the same
session when the hook answers `continue: true`. That answer is never derived
from the model's own prose: this hook queries the canonical `saipen iteration`
projection, translates `AUTO_KICK` into the host's continuation answer, and
allows every other verdict (OPERATOR_WAIT, VALID_TERMINAL, RUNTIME_PAUSED, an
unreadable verdict) to stop. The continuation is bounded by the host and by
durable canonical progress: a Stop-hook re-entry whose STATE `last_event` did
not move is not kicked again.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

MAX_BYTES = 256 * 1024
#: The host gives a hook 30s and replaces the turn on timeout. A renewal that
#: cannot answer inside this budget is reported, never waited past.
RENEWAL_TIMEOUT = 20.0
HOOK_WORK_BUDGET = 27.0

#: What a transport failure kind means for the human reading the hook's answer
#: (SRC-324 A04): an absent service is repaired by starting it, an endpoint
#: served by an impostor is NEVER replaced -- the endpoint, not the start, is
#: the problem.
_FAULT_CLASS = {
    "absent": ("unavailable", "no broker service is listening on the endpoint"),
    "timeout": ("unavailable", "the broker did not answer inside the hook budget"),
    "io": ("unavailable", "the broker endpoint closed during the exchange"),
    "frame": ("unavailable", "the broker answered outside the frame contract"),
    "bind": ("conflict", "another process holds the broker endpoint"),
    "impostor": ("untrusted", "the endpoint failed server identity verification"),
}

#: Turn-boundary state this hook keeps: the last canonical event it saw when it
#: answered a Stop with `continue: true`. The journal is process-local cache
#: (`.saipen/cache/` is ignored), never canonical memory: it lets a Stop-hook
#: re-entry detect that the previous continuation produced no durable progress.
ITERATION_CACHE_REL = Path(".saipen") / "cache" / "host-iteration.json"


def _state_last_event(project: Path) -> str | None:
    """The durable canonical progress counter from STATE front matter, or None.

    QUALITY-TIME-01 names STATE `last_event` as one of the durable progress
    signals. Reading it here is what distinguishes a turn that did real Work
    from a re-entry that only returned text again.
    """
    try:
        text = (project / ".saipen" / "STATE.md").read_text(
            encoding="utf-8", errors="replace"
        )
    except OSError:
        return None
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if line.startswith("last_event:"):
            return line.partition(":")[2].strip() or None
    return None


def _read_iteration_cache(project: Path) -> dict:
    try:
        data = json.loads((project / ITERATION_CACHE_REL).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_iteration_cache(project: Path, *, task: object, last_event: str | None) -> None:
    path = project / ITERATION_CACHE_REL
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(
            json.dumps(
                {
                    "task": task,
                    "last_event": last_event,
                    "kicked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                },
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, path)
    except OSError:
        # The cache is an optimisation against token loops, never authority:
        # a project that cannot write `.saipen/cache/` still gets the first
        # kick, and the host's own continuation bound still applies.
        return


#: Closed phase vocabulary for the host reminder. A project cannot widen it:
#: anything else is reported as UNKNOWN, never copied.
_ITERATION_PHASES = frozenset(
    {"SCOUT", "BUILD", "VERIFY", "REVIEW", "SHIP", "CLEAN", "DONE", "BLOCKED", "WAIT"}
)
_ITERATION_TASK = re.compile(r"^T-\d+$")


def _iteration_directive(verdict: dict, envelope: dict) -> str:
    """The ONE host reminder for AUTO_KICK: validated machine fields only.

    Project `next_action` is never copied into the reminder. T-2309: the
    reminder carries the exact registered operation and its structured
    arguments from the engine's action envelope -- the host validates that
    envelope before answering `continue`, and the next turn never has to parse
    prose, re-derive the operation, or reconstruct a command.
    """
    raw_task = str(verdict.get("canonical_task") or "")
    task = raw_task if _ITERATION_TASK.fullmatch(raw_task) else "none"
    raw_phase = str(verdict.get("phase") or "").upper()
    phase = raw_phase if raw_phase in _ITERATION_PHASES else "UNKNOWN"
    operation = str(envelope.get("operation") or "")
    arguments = envelope.get("arguments") if isinstance(envelope.get("arguments"), dict) else {}
    typed = (
        f"operation={operation} "
        f"arguments={json.dumps(arguments, sort_keys=True, ensure_ascii=False)}"
    )
    semantics = str(envelope.get("semantics") or "")
    if operation == "validate.run":
        first = (
            "run `saipen validate --json` now, then run `saipen continue --json "
            "--host-bounded` and execute only the action it returns"
        )
    elif operation == "continue.phase":
        load_path = str(arguments.get("load_path") or "")
        target = (
            load_path
            if load_path
            else f"saipen/phases/{phase.lower()}.md"
        )
        first = f"read {target} and execute that phase's Work"
    elif semantics == "observation":
        first = "execute exactly this observation through the canonical operation"
    else:
        first = "execute exactly this mutation through the canonical operation"
    return (
        "SAIPEN_ITERATION AUTO_KICK: executable Work remains "
        f"(task={task}, phase={phase}, decision=AUTO_KICK). "
        f"Typed machine action: {typed}. {first} before any conversational text; "
        "never parse prose, re-derive the operation, or rebuild a command from a "
        "diagnostic string. Reach the same canonical entry with "
        "`saipen continue --json --host-bounded` only when that operation cannot be "
        "executed directly, and execute only the action it returns. "
        "Do not report goal completion."
    )


def _validated_action(verdict: dict, project: Path) -> dict | None:
    """The engine's envelope, validated by the host before a kick is allowed.

    T-2309: answering `continue: true` is the host dispatching a successor
    turn, so the action it dispatches must be exact. Missing, malformed,
    unregistered, wrong-project or diagnostic-only envelopes all return None;
    the hook then lets the turn stop instead of making the model the fallback
    parser. Validation is read-only and never invents an operation.
    """
    envelope = verdict.get("action_envelope")
    if not isinstance(envelope, dict):
        return None
    if envelope.get("schema") != 2:
        return None
    if envelope.get("execution") != "canonical-operation":
        return None
    operation = envelope.get("operation")
    if not isinstance(operation, str) or not operation:
        return None
    arguments = envelope.get("arguments")
    if not isinstance(arguments, dict):
        return None
    try:
        from saipen_engine.action_envelope import OPERATIONS
        from saipen_engine.paths import project_identity
    except Exception:
        return None
    if operation not in OPERATIONS:
        return None
    if str(envelope.get("project_ref") or "") != str(project_identity(project)):
        return None
    return envelope


def handle_stop(event: dict, project: Path) -> dict:
    """The host's turn-exit iteration controller.

    `saipen iteration` is the ONE public verdict; this function only translates
    it into ZAICODE's Stop-hook answer. A failure to read the verdict allows the
    turn to stop -- a hook that cannot prove continuation must never trap the
    operator in a loop. `stop_hook_active` (the host's own re-entry flag) plus an
    unchanged durable progress counter is the no-progress bound: the first kick
    is recorded, and an immediate re-entry that produced no canonical progress is
    allowed to stop instead of spending another turn.

    T-2309: continuation also requires an EXACT machine action. The host
    validates the engine's envelope (schema, registered operation, project
    binding) before it answers `continue`; an unvalidated action is a stop,
    never a model-parsing exercise.
    """
    try:
        from saipen_engine import iteration_verdict
    except Exception as exc:
        return {"ok": True, "iteration": "UNKNOWN", "kick": False,
                "detail": f"engine-unreachable:{type(exc).__name__}"}
    try:
        verdict = iteration_verdict.project_iteration_verdict(project)
    except Exception as exc:
        return {"ok": True, "iteration": "UNKNOWN", "kick": False,
                "detail": f"verdict-failed:{type(exc).__name__}"}
    if not isinstance(verdict, dict):
        return {"ok": True, "iteration": "UNKNOWN", "kick": False}

    decision = str(verdict.get("decision") or "UNKNOWN")
    if decision != "AUTO_KICK" or verdict.get("executable_action_remains") is not True:
        return {"ok": True, "iteration": decision, "kick": False}
    if (
        verdict.get("operator_due") is True
        or verdict.get("requires_human") is True
        or verdict.get("valve_tripped") is True
    ):
        # A due operator gate is a real stop even if a stale AUTO_KICK field
        # somehow disagrees; the human boundary wins.
        return {"ok": True, "iteration": "OPERATOR_WAIT", "kick": False}

    action = _validated_action(verdict, project)
    if action is None:
        return {
            "ok": True,
            "iteration": decision,
            "kick": False,
            "code": "SAIPEN_ITERATION_ACTION_INVALID",
            "detail": (
                "the engine published no validated exact machine action for this "
                "continuation; a successor turn is never dispatched from prose"
            ),
        }

    task = verdict.get("canonical_task")
    last_event = _state_last_event(project)
    reentry = (
        event.get("stop_hook_active") is True
        or event.get("stopHookActive") is True
    )
    cache = _read_iteration_cache(project)
    if reentry and cache.get("last_event") == last_event and cache.get("task") == task:
        return {
            "ok": True,
            "iteration": decision,
            "kick": False,
            "code": "SAIPEN_ITERATION_NO_PROGRESS",
        }

    _write_iteration_cache(project, task=task, last_event=last_event)
    return {
        "ok": True,
        "iteration": decision,
        "kick": True,
        "continue": True,
        "operation": action.get("operation"),
        "arguments": action.get("arguments"),
        "additionalContext": _iteration_directive(verdict, action),
    }


def seal_diagnostic(origin, fault, worker_result, worker_fault, sealed: bool) -> dict:
    """Typed, non-secret answer for the SEALING half of this hook (SRC-324 A01).

    The measured incident shipped `ok: true, sealed: false`: the hook tried to
    staple an operator origin onto the envelope, failed, and printed the
    admission answer as if nothing had gone wrong -- so the operator saw a
    genuine prompt recorded as `model_supplied` with no clue which stage broke.

    Stages are distinct (A03): `issue-origin` is the broker declining to mint a
    proof, `register-worker` is a minted proof whose worker binding was refused.
    Categories separate an unavailable service from a responding broker that
    refused identity (A04), and an authenticated proof from its persistence
    in the envelope (A05). Nothing here is a secret and nothing here grants
    authority: the engine still owns admission.
    """
    if sealed:
        return {
            "ok": True,
            "stage": "sealed",
            "code": "SEALED",
            "category": "authenticated",
            "detail": "broker-sealed origin bound to a registered worker",
        }

    def refusal(stage: str, reply, transport_fault: str | None) -> dict:
        prefix = "ORIGIN" if stage == "issue-origin" else "WORKER"
        category, detail = _FAULT_CLASS.get(
            str(transport_fault or ""), ("refused", "the broker refused this request")
        )
        recovery = reply.get("recovery") if isinstance(reply, dict) else None
        if isinstance(reply, dict) and reply.get("code") and transport_fault != "impostor":
            code = str(reply["code"])
            category = "refused" if isinstance(recovery, dict) and recovery.get("state") == "not_a_host_client" else category
            if isinstance(reply.get("detail"), str):
                detail = reply["detail"]
            elif isinstance(recovery, dict) and isinstance(recovery.get("detail"), str):
                detail = recovery["detail"]
        elif transport_fault in ("absent", "timeout", "io", "frame"):
            code = f"{prefix}_SERVICE_UNAVAILABLE"
        elif transport_fault == "bind":
            code = f"{prefix}_ENDPOINT_CONFLICT"
        elif transport_fault == "impostor":
            code = f"{prefix}_ENDPOINT_UNTRUSTED"
        elif transport_fault:
            code = f"{prefix}_TRANSPORT_{str(transport_fault).upper()}"
        elif isinstance(reply, dict) and reply.get("code"):
            # The broker ANSWERED and refused: its own exact code is kept (A02).
            code = str(reply["code"])
            category = "refused"
        else:
            code = f"{prefix}_UNREACHABLE"
            category = "unavailable"
        answer = {"ok": False, "stage": stage, "code": code,
                  "category": category, "detail": detail}
        if isinstance(recovery, dict):
            answer["recovery"] = recovery
        return answer

    if not (isinstance(origin, dict) and origin.get("ok") is True):
        return refusal("issue-origin", origin, fault)
    if not (isinstance(worker_result, dict) and worker_result.get("ok") is True):
        return refusal("register-worker", worker_result, worker_fault)
    return {
        "ok": False,
        "stage": "envelope",
        "code": "ENVELOPE_NOT_SEALED",
        "category": "refused",
        "detail": "proof authenticated but was not bound to the delivered envelope",
    }


def project_root(cwd: str | None) -> Path | None:
    if not cwd:
        return None
    try:
        start = Path(cwd).resolve()
    except OSError:
        return None
    for node in (start, *start.parents):
        if (node / ".saipen" / "STATE.md").is_file():
            return node
    return None


def _declared_ingress(event: dict) -> dict | None:
    """The ingress this event delivers, or None when it carries no request.

    ZCODE sends `prompt` on its `UserPromptSubmit` hook input
    (`createCompatibleHookStdin` in the CLI's `configured-runner-input`), never
    a `host_ingress` key. Reading only that key meant every real operator
    message was dropped here with `ingress_id: null` -- the hook ran, answered
    green, and sealed nothing, so the engine saw no operator carrier and
    recorded the operator's own words as `model_supplied`. That is why a
    bounded run kept demanding reauthorization the operator had already given.

    A declared envelope is still honoured first and unchanged: something that
    carries one says what its own fields are. Everything else is built from the
    host's fields, and the DIGEST is computed with the engine's own
    `ingress_digest`, so the admission path recomputes exactly the value that
    was declared instead of rejecting a format the hook invented.
    """
    declared = event.get("host_ingress")
    if isinstance(declared, dict):
        return declared

    name = event.get("hook_event_name") or event.get("hookEventName")
    if name != "UserPromptSubmit":
        return None
    prompt = event.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return None
    if len(prompt.encode("utf-8")) > MAX_BYTES:
        return None

    tools = None
    for entry in sys.path:
        candidate = Path(entry)
        if (candidate / "saipen_engine" / "pending_ingress.py").is_file():
            tools = candidate
            break
    if tools is None:
        return None
    try:
        from saipen_engine.pending_ingress import ingress_digest
    except Exception:
        return None

    envelope = {
        "request_text": prompt,
        "request_digest": ingress_digest(prompt),
    }
    session = event.get("session_id") or event.get("sessionId")
    if isinstance(session, str) and session:
        envelope["session_id"] = session
    # A host turn/delivery id names THIS delivery; two sends of the same words
    # are two deliveries, and the engine keys its cache on the delivery id.
    for key in (
        "delivery_id",
        "deliveryId",
        "message_id",
        "messageId",
        "turnId",
        "turn_id",
        "traceId",
        "trace_id",
    ):
        value = event.get(key)
        if isinstance(value, str) and value:
            envelope["message_id"] = value
            if key in ("delivery_id", "deliveryId"):
                envelope["delivery_id"] = value
            break
    if event.get("auto_intake") is not None:
        envelope["auto_intake"] = bool(event.get("auto_intake"))
    if event.get("mid_turn") is not None:
        envelope["mid_turn"] = bool(event.get("mid_turn"))
    carrier = event.get("file_path") or event.get("carrier_path")
    if isinstance(carrier, str) and carrier.strip():
        envelope["file_path"] = carrier.strip()
    return envelope


#: The registry row this hook reads: which declared shortcuts mean "enter a goal".
_GOAL_ROUTE = "saipen goal"

#: Used only when the runtime's own shortcut table cannot be read. `gg` is the
#: one stable spelling of the goal command; the table is authoritative whenever
#: it loads, and this is the fallback for a runtime too old to export it.
_GOAL_SHORTCUTS = frozenset({"gg"})

#: The closed capsule marker `goal_authority.parse_capsule` documents. A grant
#: is that exact document, never prose that happens to mention authorization.
_CAPSULE_KIND = "saipen-goal-continuation"

#: The gate-decision capsule marker `gate_decision.parse_capsule` documents
#: (SRC-228). Same closed-document rule: the broker still parses the exact
#: bytes and binds them to the frozen gate before any authority flows.
_GATE_DECISION_KIND = "saipen-gate-decision"

#: The Work-supersession grant header `supersession.authority_grants`
#: documents. A prose capsule, not JSON: the closed header line, one
#: `T-OLD - T-NEW` line per grant, then the terminator. The broker still
#: parses the exact bytes and binds the pair before any authority flows.
_SUPERSESSION_GRANT_HEADER = (
    "This message supplies operator authority for Work supersession:"
)
_SUPERSESSION_GRANT_TERMINATOR = "only."

#: Host command sigils this hook understands as PREFIXES around a protocol
#: command (`/goal cc all` is the native spelling of `saipen cc all`).
_HOST_WRAPPERS = ("saipen", "goal")

#: Management subcommands under `saipen goal <verb>` (T-2023/SRC-393). Never
#: sealed as goal pivots; fallback mirror of `cold_recovery.GOAL_MANAGEMENT_VERBS`.
_GOAL_MANAGEMENT_VERBS = frozenset(
    {"propose", "status", "list", "eval", "replenish", "pause", "resume", "add"}
)


def _goal_shortcut(token: str, root: Path | None) -> bool:
    """Is this whole token a DECLARED shortcut whose route is the goal command?

    The registry is the only authority (CMD-ROUTING-01): the token is folded by
    the engine's own normalizer and looked up exactly. No word list here, so a
    new spelling of the goal command needs no edit in this file.
    """
    if root is not None:
        tools = root / "tools"
        if str(tools) not in sys.path:
            sys.path.insert(0, str(tools))
    try:
        from saipen_engine.commands import load_shortcut_table, resolve_shortcut

        table = load_shortcut_table()
        key = resolve_shortcut(token, table=table)
        return key is not None and table.get(key) == _GOAL_ROUTE
    except Exception:
        return token.strip().lower() in _GOAL_SHORTCUTS


def _goal_objective(text: str, root: Path | None = None) -> str | None:
    """The objective when this operator text is UNAMBIGUOUSLY a goal entry.

    SRC-339 R001/R002. The hook sealed `action = "continue"` for every prompt,
    so `operator_origin` -- which reserves goal authority for `goal`/
    `authorize-goal` only -- could never mint a persistent grant for a ZAICODE
    operator. Every 20 tickets the valve therefore tripped into `hard_wait`
    demanding another manual cc, and the persistent-grant route was unreachable.

    The action is read from the operator's OWN bytes: the same `request_text`
    the broker hashes into `request_digest`. Nothing here reads a caller-named
    intent field, so a model cannot ask for a seal it was not handed.

    The accepted shapes cannot be prose:

    * `gg <objective>` -- a declared goal shortcut, never an English word;
    * `saipen goal <objective>` / `saipen gg <objective>` -- canonical form;
    * `/goal gg <objective>` / `/saipen goal <objective>` -- host syntax.

    A bare `goal <words>` is NOT one: "goal of this task is X" is prose, and
    reading it as a pivot would demote live Work on an operator's sentence.
    Neither is `/goal cc all`, which `host_command_body` reads as `cc all` --
    the native spelling of the continuation, which must stay `continue`.

    SRC-342 R002: this now delegates to `cold_recovery.goal_objective_text`,
    the same function the broker calls to choose what a goal proof binds. A
    second copy here was two parsers drifting apart, and they already had: the
    hook extracted `cc all` correctly while the broker hashed the raw
    `gg cc all`, so `prepare_goal` could never match the reserved target. The
    local grammar below stays as the fallback for a runtime too old to import
    the canonical one; it is never reached when the engine loads.
    """
    if root is not None:
        tools = root / "tools"
        if str(tools) not in sys.path:
            sys.path.insert(0, str(tools))
        registry = root / "saipen"
    else:
        registry = None
    try:
        from saipen_engine.cold_recovery import goal_objective_text

        return goal_objective_text(
            text, protocol_dir=registry if registry and (registry / "REGISTRY.json").is_file() else None
        )
    except Exception:
        pass
    return _goal_objective_local(text, root)


def _goal_objective_local(text: str, root: Path | None = None) -> str | None:
    """The fallback grammar, byte-identical in meaning to the canonical one.

    SRC-342 section 4: a multiline body is a document, not a command, so it is
    never promoted -- not even when its first line is `gg <words>`.
    """
    raw = str(text or "")
    if len([line for line in raw.splitlines() if line.strip()]) > 1:
        return None
    compact = " ".join(raw.split())
    if not compact:
        return None
    aliased = compact.startswith("/")
    body = compact[1:].strip() if aliased else compact
    if not body:
        return None
    lowered = body.lower()
    for wrapper in _HOST_WRAPPERS:
        if lowered == wrapper:
            return None
        if lowered.startswith(wrapper + " "):
            body = body[len(wrapper):].strip()
            aliased = True
            break
    if not body:
        return None
    tokens = body.split()
    canonical = False
    if tokens[0].lower() == "saipen":
        tokens = tokens[1:]
        canonical = True
        if not tokens:
            return None
    head, rest = tokens[0], tokens[1:]
    if not rest:
        # Bare `gg` / `saipen goal` is the protocol's own zero-write refusal
        # ("Use: gg <objective>"), not a goal entry to seal.
        return None
    if head.lower() == "goal" and (canonical or aliased):
        # `saipen goal authorize --file <capsule>` is the authorization form,
        # and `_GOAL_MANAGEMENT_VERBS` are goal-management subcommands (T-2023).
        # Neither is ever a new goal objective.
        if rest[0].lower() in (_GOAL_MANAGEMENT_VERBS | {"authorize"}):
            return None
        return " ".join(rest)
    if _goal_shortcut(head, root):
        return " ".join(rest)
    return None


def _goal_management_command(text: str, root: Path | None = None) -> str | None:
    """Canonical management command string for `saipen goal <verb> ...`, or None."""
    if root is not None:
        tools = root / "tools"
        if str(tools) not in sys.path:
            sys.path.insert(0, str(tools))
    try:
        from saipen_engine.cold_recovery import goal_management_command

        return goal_management_command(text)
    except Exception:
        pass
    raw = str(text or "")
    if len([line for line in raw.splitlines() if line.strip()]) > 1:
        return None
    compact = " ".join(raw.split())
    if not compact:
        return None
    aliased = compact.startswith("/")
    body = compact[1:].strip() if aliased else compact
    if not body:
        return None
    lowered = body.lower()
    for wrapper in _HOST_WRAPPERS:
        if lowered == wrapper:
            return None
        if lowered.startswith(wrapper + " "):
            body = body[len(wrapper) :].strip()
            aliased = True
            break
    tokens = body.split()
    canonical = False
    if tokens and tokens[0].lower() == "saipen":
        tokens = tokens[1:]
        canonical = True
    if len(tokens) < 2:
        return None
    head, rest = tokens[0], tokens[1:]
    if head.lower() == "goal" and (canonical or aliased) and rest[0].lower() in _GOAL_MANAGEMENT_VERBS:
        return "saipen goal " + " ".join(rest)
    return None


def _goal_management_preview(project: Path | None, root: Path | None, text: str) -> dict:
    """Read-only preview for goal-management commands; never mutates or seals."""
    cmd = _goal_management_command(text, root)
    if not cmd:
        return {
            "ok": False,
            "mutated": False,
            "code": "GOAL_MANAGEMENT_UNRECOGNIZED",
            "detail": "text is not a recognized goal-management command",
        }
    return {
        "ok": True,
        "mutated": False,
        "code": "GOAL_MANAGEMENT_TERMINAL",
        "command": cmd,
        "project": str(project) if project is not None else None,
        "detail": "read-only goal-management route; never sealed as a goal pivot",
    }


def _grant_file(text: str) -> str | None:
    """The capsule path an operator named, when the text is the CLI's own form.

    Section 4 lists `saipen goal authorize --file <capsule>` as one of the
    three native actions that must classify correctly. Before this, it fell
    through to the goal branch and was sealed as a NEW goal whose objective was
    the literal string `authorize --file <path>` -- a grant turned into an
    entry, with the capsule never verified.

    Returns the path only; the bytes are read by the caller and validated by
    `operations.authorize_goal_continuation`, so this is classification and
    never proof. A path is a path: an absolute path, a `..` traversal or a
    path outside the project is refused here rather than handed to a reader.
    """
    compact = " ".join(str(text or "").split())
    aliased = compact.startswith("/")
    body = compact[1:].strip() if aliased else compact
    for wrapper in _HOST_WRAPPERS:
        if body.lower().startswith(wrapper + " "):
            body = body[len(wrapper):].strip()
            aliased = True
            break
    tokens = body.split()
    if len(tokens) >= 2 and tokens[0].lower() == "saipen":
        tokens = tokens[1:]
    if len(tokens) != 4 or tokens[0].lower() != "goal":
        return None
    if tokens[1].lower() != "authorize" or tokens[2] != "--file":
        return None
    raw = tokens[3].strip("\"'")
    if not raw:
        return None
    path = Path(raw)
    if path.is_absolute() or path.anchor or raw.startswith(("/", "\\")) or ".." in path.parts:
        return None
    return raw


def _capsule_kind(text: str) -> str | None:
    """The closed `kind` of this text when it IS one exact capsule document.

    Shape only: the broker still parses the full document and binds it (to
    the live goal binding, or to the frozen gate) before any authority
    flows, so a capsule naming any other scope is refused there rather
    than trusted here. Prose is never a capsule.
    """
    stripped = str(text or "").lstrip()
    if not stripped.startswith("{"):
        return None
    if len(stripped.encode("utf-8")) > MAX_BYTES:
        return None
    try:
        value = json.loads(stripped)
    except ValueError:
        return None
    if not isinstance(value, dict):
        return None
    kind = value.get("kind")
    return kind if isinstance(kind, str) else None


def _grant_capsule(text: str) -> bool:
    """True when this text IS an exact goal-authorization capsule."""
    return _capsule_kind(text) == _CAPSULE_KIND


def _gate_decision_capsule(text: str) -> bool:
    """True when this text IS an exact gate-decision capsule (SRC-228)."""
    return _capsule_kind(text) == _GATE_DECISION_KIND


_SUPERSESSION_PAIR_RE = re.compile(r"^[ \t]*(T-\d+)[ \t]+-[ \t]+(T-\d+)[ \t]*$")


def _supersession_capsule(text: str) -> bool:
    """True when this text IS a closed Work-supersession grant capsule.

    Shape only, mirroring `supersession.authority_grants`: the exact header
    line, one or more `T-OLD - T-NEW` lines, then the terminator line, with
    nothing else outside the block. The broker still parses the full bytes
    and binds the exact pair before any authority flows. Prose mentioning
    supersession is never a capsule.
    """
    raw = str(text or "")
    if len(raw.encode("utf-8")) > MAX_BYTES:
        return False
    lines = raw.splitlines()
    header_at = None
    for i, line in enumerate(lines):
        if line.rstrip() == _SUPERSESSION_GRANT_HEADER:
            header_at = i
            break
    if header_at is None:
        return False
    pairs = 0
    j = header_at + 1
    while j < len(lines):
        candidate = lines[j]
        if not candidate.strip():
            j += 1
            continue
        if candidate.rstrip() == _SUPERSESSION_GRANT_TERMINATOR:
            break
        if not _SUPERSESSION_PAIR_RE.fullmatch(candidate):
            return False
        pairs += 1
        j += 1
    else:
        return False
    return pairs >= 1


def declared_action(text: str, root: Path | None = None) -> str:
    """The one action this operator text declares, from the closed set.

    `operator_origin.ACTIONS` is the broker's set; this hook declares only
    these three. Anything not provably a grant or a goal entry stays the
    continuation it already was, so the safety valve keeps tripping for a run
    that never asked for persistence.
    """
    if _gate_decision_capsule(text):
        return "resolve-gate"
    if _supersession_capsule(text):
        return "supersede"
    if _grant_capsule(text):
        return "authorize-goal"
    if _grant_file(text) is not None:
        return "authorize-goal"
    if _goal_objective(text, root) is not None:
        return "goal"
    return "continue"


def grant_capsule_text(text: str, project: Path) -> str | None:
    """The capsule BYTES this operator text authorizes, or None.

    Two spellings name a grant: the capsule document itself pasted as the
    message, and the CLI's `saipen goal authorize --file <path>`. Both must end
    at the same place -- the exact bytes compared against
    `goal_authority.current_binding` -- so this is the ONE resolver for both.
    The path form is read here, from the project root, and the bytes are never
    rewritten; a missing or unreadable file yields None, which the caller
    reports rather than turning into a different action.
    """
    if _grant_capsule(text) or _gate_decision_capsule(text) or _supersession_capsule(text):
        return str(text)
    relative = _grant_file(text)
    if relative is None:
        return None
    try:
        path = (project / relative).resolve()
        path.relative_to(project.resolve())
        data = path.read_bytes()
    except (OSError, ValueError):
        return None
    if len(data) > MAX_BYTES:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _valve_tripped(project: Path, root: Path | None) -> bool:
    """Does this project's own STATE hold a spent bounded run? Read-only."""
    if root is not None:
        tools = root / "tools"
        if str(tools) not in sys.path:
            sys.path.insert(0, str(tools))
    try:
        from saipen_engine import goal_authority
        from saipen_engine.state import parse_state

        text = (project / ".saipen" / "STATE.md").read_text(encoding="utf-8-sig")
        # F04: the CONSUMER project root decides the effective budget. Resolving
        # it against the engine directory made a project-level `goal_budget`
        # override invisible to this hook.
        return bool(goal_authority.budget_exhausted(parse_state(text), project))
    except Exception:
        return False


def _engine_reply(
    project: Path,
    root: Path,
    argv: list[str],
    *,
    deadline: float | None,
    prefix: str,
    timeout: float | None = None,
    extra_env: dict[str, str] | None = None,
) -> dict:
    """Run the canonical engine from THIS hook and read its one JSON answer.

    The broker binds a proof to the OS worker that registered it and accepts a
    verifier only BELOW that worker. A model's shell tool call is the hook's
    sibling, not its child, so `saipen` run by the agent can never consume this
    seal -- measured: the same proof verifies from a child of the hook and is
    refused from a sibling. The engine started here is the one shape the kernel
    allows ("below the hook only the engine it started").

    A refusal code is prefixed per caller (`RENEWAL_*`, `GOAL_*`) so a reader
    can tell WHICH command the hook could not complete.
    """
    entry = root / "tools" / "saipen.py"
    if not entry.is_file():
        return {"ok": False, "code": f"{prefix}_UNAVAILABLE", "detail": "no engine entry point"}
    remaining = (deadline - time.monotonic()) if deadline is not None else (
        timeout if timeout is not None else RENEWAL_TIMEOUT
    )
    if remaining <= 0:
        return {"ok": False, "code": f"{prefix}_TIMEOUT", "detail": "hook callback budget exhausted"}
    child_env = dict(os.environ)
    if extra_env:
        child_env.update({k: v for k, v in extra_env.items() if v is not None})
    try:
        proc = subprocess.run(
            [sys.executable, str(entry), *argv, "--json", "--project-root", str(project)],
            cwd=str(project), capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=child_env,
            timeout=min(RENEWAL_TIMEOUT, remaining),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "code": f"{prefix}_UNAVAILABLE", "detail": type(exc).__name__}
    # The canonical engine pretty-prints, so its answer spans many lines and a
    # line-by-line scan finds nothing to parse. Decode the whole stream first
    # and fall back to the last single-line object for any engine that streams.
    text = (proc.stdout or "").strip()
    doc = None
    if text:
        try:
            doc = json.loads(text)
        except ValueError:
            doc = None
    if not isinstance(doc, dict):
        for line in reversed(text.splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                candidate = json.loads(line)
            except ValueError:
                continue
            if isinstance(candidate, dict):
                doc = candidate
                break
    if isinstance(doc, dict):
        return {"ok": bool(doc.get("ok")), "code": doc.get("code"), "document": doc}
    return {"ok": False, "code": f"{prefix}_UNREADABLE"}


def _renew(project: Path, root: Path | None, *, deadline: float | None = None) -> dict | None:
    """Complete the operator's cc from the engine THIS hook starts."""
    if root is None:
        return None
    if not (root / "tools" / "saipen.py").is_file():
        return None
    reply = _engine_reply(
        project, root, ["continue", "--host-bounded"], deadline=deadline, prefix="RENEWAL"
    )
    if "document" not in reply:
        return reply
    doc = reply["document"]
    return {
        "ok": bool(doc.get("ok")),
        "code": doc.get("code"),
        "goal_waves": doc.get("goal_waves"),
        "goal_tickets": doc.get("goal_tickets"),
    }


def _has_active_work_for_append(project: Path, root: Path | None) -> bool:
    """True when the project currently has an active controlling source to amend."""
    if root is not None:
        tools = root / "tools"
        if str(tools) not in sys.path:
            sys.path.insert(0, str(tools))
    try:
        from saipen_engine import source_append

        target = source_append.resolve_controlling_source(project)
        return bool(isinstance(target, dict) and target.get("ok") and target.get("source"))
    except Exception:
        return False


def _spend_mid_turn_intake(
    project: Path,
    root: Path,
    *,
    carrier_path: str,
    action: str,
    session: str,
    message_id: str,
    deadline: float | None,
) -> dict:
    """Complete machine-owned mid-turn intake below this registered worker.

    SAIHANDOFF XXIV §7: the model must not run registration commands supplied
    through host reminders. Running intake as a child of the hook both passes
    the broker's worker-ancestry check and consumes the exact delivery ingress
    atomically before the directive is surfaced to the model.
    """
    extra_env: dict[str, str] = {}
    if session:
        extra_env["SAIPEN_HOST_SESSION"] = session
    if message_id:
        extra_env["SAIPEN_MESSAGE_ID"] = message_id
    if action == "append":
        appended = _engine_reply(
            project,
            root,
            ["source", "append", "--file", carrier_path],
            deadline=deadline,
            prefix="INTAKE",
            extra_env=extra_env,
        )
        doc = appended.get("document") if isinstance(appended, dict) else None
        if not (isinstance(doc, dict) and doc.get("ok") and doc.get("receipt")):
            return {
                "ok": False,
                "code": (doc or appended).get("code") if isinstance(doc or appended, dict) else "INTAKE_FAILED",
                "detail": (doc or appended).get("detail") if isinstance(doc or appended, dict) else None,
                "disposition": "PENDING_AUTHORITY",
                "amended": False,
            }
        receipt_id = str(doc["receipt"])
        append_code = str(doc.get("code") or "")
        if append_code == "APPEND_IS_SOURCE":
            return {
                "ok": True,
                "code": append_code,
                "disposition": "UNCHANGED_SOURCE",
                "receipt": receipt_id,
                "source": doc.get("source"),
                "ticket": None,
                "amended": False,
                "duplicate": True,
                "added_requirements": [],
                "next_action": "saipen continue --json",
            }
        if append_code == "ALREADY_APPENDED" and str(doc.get("state") or "").upper() == "PROJECTED":
            return {
                "ok": True,
                "code": append_code,
                "disposition": "AMENDED_ACTIVE_OBJECTIVE",
                "receipt": receipt_id,
                "source": doc.get("source"),
                "ticket": None,
                "amended": True,
                "duplicate": True,
                "added_requirements": [],
                "next_action": doc.get("canonical_next_command") or "saipen continue --json",
            }
        applied = _engine_reply(
            project,
            root,
            ["source", "apply-append", receipt_id],
            deadline=deadline,
            prefix="INTAKE_APPLY",
            extra_env=extra_env,
        )
        adoc = applied.get("document") if isinstance(applied, dict) else None
        if isinstance(adoc, dict) and adoc.get("ok"):
            created_work = adoc.get("created_work")
            auth_block = adoc.get("authority") if isinstance(adoc.get("authority"), dict) else {}
            amended_active = (not created_work) and (auth_block.get("amend_work", True) is not False)
            derived = adoc.get("derived_clauses")
            if not isinstance(derived, list):
                derived = adoc.get("added_requirements") or []
            return {
                "ok": True,
                "code": adoc.get("code") or "APPEND_APPLIED",
                "disposition": (
                    "AMENDED_ACTIVE_OBJECTIVE"
                    if amended_active
                    else "CREATED_CANDIDATE_WORK"
                ),
                "receipt": receipt_id,
                "source": doc.get("source"),
                "ticket": adoc.get("work") or adoc.get("ticket"),
                "created_work": created_work,
                "amended": amended_active,
                "duplicate": append_code == "ALREADY_APPENDED",
                "added_requirements": list(derived),
                "next_action": adoc.get("next_action") or adoc.get("canonical_next_command"),
            }
        return {
            "ok": True,
            "code": doc.get("code") or "APPEND_RECORDED",
            "disposition": "RECORDED_PENDING_APPLY",
            "receipt": receipt_id,
            "source": doc.get("source"),
            "ticket": (adoc or {}).get("work") if isinstance(adoc, dict) else None,
            "amended": False,
            "apply_code": (adoc or applied).get("code") if isinstance(adoc or applied, dict) else None,
            "next_action": doc.get("canonical_next_command") or f"saipen source apply-append {receipt_id}",
        }
    started = _engine_reply(
        project,
        root,
        ["start", "--file", carrier_path],
        deadline=deadline,
        prefix="INTAKE",
        extra_env=extra_env,
    )
    sdoc = started.get("document") if isinstance(started, dict) else None
    if isinstance(sdoc, dict) and sdoc.get("ok"):
        return {
            "ok": True,
            "code": sdoc.get("code") or "STARTED",
            "disposition": "STARTED_OR_RECORDED",
            "receipt": sdoc.get("receipt"),
            "ticket": sdoc.get("ticket"),
            "amended": False,
            "next_action": sdoc.get("action") or sdoc.get("next_action") or sdoc.get("canonical_next_command"),
        }
    return {
        "ok": False,
        "code": (sdoc or started).get("code") if isinstance(sdoc or started, dict) else "INTAKE_FAILED",
        "detail": (sdoc or started).get("detail") if isinstance(sdoc or started, dict) else None,
        "disposition": "PENDING_AUTHORITY",
        "amended": False,
    }


def _spend_goal(project: Path, root: Path, text: str, *, deadline: float | None) -> dict:
    """Enter the goal this hook just sealed, from the hook's own child engine.

    The seal is only real if something below the registered worker spends it;
    that is the same constraint `_renew` exists for. The engine is handed the
    operator's EXACT bytes, because the broker's reserved `goal_ingress` is
    derived from the text it hashed -- a reworded objective could not match it.
    """
    reply = _engine_reply(project, root, ["goal", text], deadline=deadline, prefix="GOAL")
    if "document" not in reply:
        return reply
    doc = reply["document"]
    return {
        "ok": bool(doc.get("ok")),
        "code": doc.get("code"),
        "ticket": doc.get("ticket"),
        "phase": doc.get("phase"),
        "next_action": doc.get("next_action"),
        "goal_waves": doc.get("goal_waves"),
        "goal_tickets": doc.get("goal_tickets"),
    }


def _spend_grant(project: Path, root: Path, text: str, *, deadline: float | None) -> dict:
    """Authorize the existing goal with the capsule this hook just sealed.

    `saipen goal authorize` reads the capsule from a FILE, so the exact operator
    bytes are staged beside the project and removed whatever happens. Nothing is
    rewritten: the digest the broker verifies is of these unmodified bytes.
    """
    import tempfile

    handle = tempfile.NamedTemporaryFile(
        "wb", prefix="saipen-grant-", suffix=".json", delete=False
    )
    try:
        handle.write(text.encode("utf-8"))
        handle.close()
        reply = _engine_reply(
            project, root, ["goal", "authorize", "--file", handle.name],
            deadline=deadline, prefix="GRANT",
        )
    finally:
        with suppress(OSError):
            Path(handle.name).unlink()
    if "document" not in reply:
        return reply
    doc = reply["document"]
    return {
        "ok": bool(doc.get("ok")),
        "code": doc.get("code"),
        "authority_source": doc.get("authority_source"),
        "authorization_receipt": doc.get("authorization_receipt"),
    }


def _spend_supersede_capture(project: Path, root: Path, text: str, *, deadline: float | None) -> dict:
    """Capture the Work-supersession capsule this hook just sealed.

    `saipen authority capture --file <path>` reads the capsule from a FILE,
    so the exact operator bytes are staged and removed whatever happens.
    Nothing is rewritten: the digest the broker verifies is of these
    unmodified bytes. The result names the minted authority-only Source;
    the supersession itself (`ticket supersede --authority <SRC-###>`)
    stays a separate, explicitly journaled step. This capture is NOT a
    gate-decision spend: the supersession authority is read from the
    captured Source's own grant lines by `supersession.authority_error`.
    """
    import tempfile

    handle = tempfile.NamedTemporaryFile(
        "wb", prefix="saipen-supersede-", suffix=".txt", delete=False
    )
    try:
        handle.write(text.encode("utf-8"))
        handle.close()
        reply = _engine_reply(
            project, root, ["authority", "capture", "--file", handle.name],
            deadline=deadline, prefix="SUPERSEDE_CAPTURE",
        )
    finally:
        with suppress(OSError):
            Path(handle.name).unlink()
    if "document" not in reply:
        return reply
    doc = reply["document"]
    return {
        "ok": bool(doc.get("ok")),
        "code": doc.get("code"),
        "receipt": doc.get("receipt"),
        "detail": doc.get("detail"),
    }


def _spend_gate_decision_capture(project: Path, root: Path, text: str, *, deadline: float | None) -> dict:
    """Capture the gate-decision capsule this hook just sealed as resolve-gate.

    `saipen authority capture --file <path>` reads the capsule from a FILE,
    so the exact operator bytes are staged and removed whatever happens.
    Nothing is rewritten: the digest the broker verifies is of these
    unmodified bytes. The result names the minted authority-only Source;
    consumption (`recover resolve-blocker <SRC-###>`) stays a separate,
    explicitly journaled step the operator's next action performs.
    """
    import tempfile

    handle = tempfile.NamedTemporaryFile(
        "wb", prefix="saipen-gate-decision-", suffix=".json", delete=False
    )
    try:
        handle.write(text.encode("utf-8"))
        handle.close()
        reply = _engine_reply(
            project, root, ["authority", "capture", "--file", handle.name],
            deadline=deadline, prefix="GATE_CAPTURE",
        )
    finally:
        with suppress(OSError):
            Path(handle.name).unlink()
    if "document" not in reply:
        return reply
    doc = reply["document"]
    return {
        "ok": bool(doc.get("ok")),
        "code": doc.get("code"),
        "receipt": doc.get("receipt"),
        "detail": doc.get("detail"),
    }


def read_command_line(argv: list[str] | None = None) -> tuple[argparse.Namespace, str | None]:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--host", nargs="?")
    parser.add_argument("--saipen-root", type=Path, nargs="?")
    parser.add_argument("--home", type=Path, nargs="?")
    parser.add_argument("--self-test", action="store_true")
    try:
        args, unread = parser.parse_known_args(argv)
    except SystemExit as exc:
        ns = argparse.Namespace(host=None, saipen_root=None, home=None, self_test=False, unread=0)
        return ns, f"hook command line: {exc}"
    args.unread = len(unread)
    if args.host not in (None, "zaicode"):
        return args, f"hook command line names host {args.host!r}; this artifact serves zaicode"
    if args.self_test:
        return args, None
    if args.saipen_root is None:
        return args, "hook command line names no --saipen-root"
    return args, None


def main() -> int:
    deadline = time.monotonic() + HOOK_WORK_BUDGET
    args, fault = read_command_line()
    if fault:
        print(json.dumps({"ok": False, "code": "HOOK_COMMAND_FAULT", "detail": fault}))
        return 0
    if getattr(args, "self_test", False):
        return 0

    try:
        event = json.loads(sys.stdin.read() or "{}")
    except (ValueError, OSError):
        event = {}
    if not isinstance(event, dict):
        event = {}

    host = str(args.host or "zaicode")
    root = args.saipen_root
    home = args.home

    if root is not None:
        tools = root / "tools"
        if str(tools) not in sys.path:
            sys.path.insert(0, str(tools))

    project = project_root(event.get("cwd") if isinstance(event.get("cwd"), str) else None)
    if project is None:
        print(json.dumps({"ok": False, "code": "PROJECT_UNBOUND", "detail": "no SAIPEN project for this event"}))
        return 0

    # T-2232: the turn boundary. ZAICODE runs this artifact as its Stop hook
    # and accepts `continue: true` as permission to run the next model request
    # in the same session. The verdict is canonical; this branch only ports it.
    if (event.get("hook_event_name") or event.get("hookEventName")) == "Stop":
        print(json.dumps(handle_stop(event, project)))
        return 0

    session = event.get("session_id")
    if not isinstance(session, str) or not session:
        session = event.get("sessionId")
    session = str(session or "")

    ingress = _declared_ingress(event)
    if ingress is None:
        print(json.dumps({"ok": True, "ingress_id": None, "sealed": False}))
        return 0

    text = str(ingress.get("request_text") or "")
    message_id = str(ingress.get("message_id") or ingress.get("delivery_id") or "")
    auto_intake_requested = bool(ingress.get("auto_intake") or ingress.get("mid_turn"))
    carrier_path = str(ingress.get("file_path") or "").strip() or None
    action = declared_action(text, root)

    try:
        from saipen_engine import host_authority_client as HAC
        from saipen_engine import operator_task
    except Exception as exc:
        print(json.dumps({"ok": False, "code": "ENGINE_UNREACHABLE", "detail": f"runtime import failed: {type(exc).__name__}"}))
        return 0

    _is_rt_cont = getattr(operator_task, "is_runtime_generated_goal_continuation", None)
    if callable(_is_rt_cont) and _is_rt_cont(text):
        print(
            json.dumps(
                {
                    "ok": True,
                    "code": "RUNTIME_CONTINUATION_IGNORED",
                    "ingress_id": None,
                    "sealed": False,
                    "authenticated": False,
                    "auto_intake": None,
                }
            )
        )
        return 0

    if (
        auto_intake_requested
        and carrier_path
        and action == "continue"
        and _goal_management_command(text, root) is None
        and not operator_task._is_continuation_text(text)
    ):
        action = "append" if _has_active_work_for_append(project, root) else "start"

    origin = None
    fault = None
    sealed = False
    worker_result = None
    worker_fault = None
    try:
        origin_res = HAC.issue_operator_origin(
            project=project,
            session=session,
            host=host,
            request_text=text,
            event_id=message_id,
            action=action,
            authority_root=root,
            home=home,
            diagnose=True,
            deadline=deadline,
        )
        if isinstance(origin_res, tuple) and len(origin_res) == 2:
            origin, fault = origin_res
        else:
            origin, fault = origin_res, None
    except Exception as exc:
        origin = {"ok": False, "code": "ENGINE_UNREACHABLE", "detail": f"{type(exc).__name__}"}
        fault = "engine"

    proof = origin.get("proof") if (isinstance(origin, dict) and isinstance(origin.get("proof"), dict)) else origin
    if isinstance(origin, dict) and origin.get("ok") is True and isinstance(proof, dict):
        sealed = True
        try:
            # This hook process, not its parent. ZAICODE spawns a hook from the
            # host's own execution port (`spawn(file, args)` in the host's
            # runner), so `getppid()` IS the host pid -- and the broker refuses
            # exactly that as a worker ("worker is not an observed child of the
            # proven native host"). Registering the host meant sealing failed on
            # every genuine prompt, so the operator's own cc was recorded as
            # `model_supplied` and the valve never cleared.
            worker = os.getpid()
            reg_res = HAC.register_operator_worker(
                proof, worker, home=home, diagnose=True, deadline=deadline
            )
            if isinstance(reg_res, tuple) and len(reg_res) == 2:
                worker_result, worker_fault = reg_res
            else:
                worker_result, worker_fault = reg_res, None
            if not (isinstance(worker_result, dict) and worker_result.get("ok") is True):
                sealed = False
        except Exception as exc:
            sealed = False
            worker_fault = "engine"
            worker_result = {"ok": False, "code": "ENGINE_UNREACHABLE", "detail": f"{type(exc).__name__}"}

    envelope = dict(ingress)
    if message_id and not envelope.get("message_id"):
        envelope["message_id"] = message_id
    if sealed and isinstance(proof, dict):
        envelope["operator_origin"] = proof

    try:
        result = operator_task.admit_host_ingress(envelope, project, event_session=session or None)
    except Exception as exc:
        print(json.dumps({"ok": False, "code": "ENGINE_UNREACHABLE", "detail": f"admit failed: {type(exc).__name__}"}))
        return 0

    if not isinstance(result, dict):
        result = {"ok": False, "code": "ENGINE_UNREACHABLE", "detail": "no admission answer"}
    result["sealed"] = sealed
    # The sealing verdict is its own typed answer (SRC-324 A01-A06). Admission
    # answering ok never proves the origin was sealed: `authenticated` states
    # the broker side, `seal` names the stage and the exact refusal code.
    result["authenticated"] = sealed
    result["seal"] = seal_diagnostic(origin, fault, worker_result, worker_fault, sealed)
    if sealed and isinstance(proof, dict):
        result["operator_origin"] = proof

    # A sealed cc that reached a project with a spent budget is the renewal the
    # operator already gave. Spend it from the engine THIS hook starts, because
    # the broker accepts a verifier only below the worker that registered the
    # proof -- the agent's own shell is that worker's sibling, not its child.
    # Only a continuation: a NEW task enters through `saipen start`, which owns
    # its own receipt path, so renewing here would judge the wrong command.
    mgmt_command = _goal_management_command(text, root)
    if mgmt_command is not None:
        result["goal_management"] = _goal_management_preview(project, root, text)
    elif sealed and result.get("destination_op") == "continue" and _valve_tripped(project, root):
        renewal = _renew(project, root, deadline=deadline)
        if renewal is not None:
            result["renewal"] = renewal

    # The same constraint decides the two actions this hook can now declare
    # (SRC-339). Sealing `goal`/`authorize-goal` without spending them from
    # BELOW the registered worker would leave a proof nothing in the session
    # can ever verify: the broker refuses the agent's sibling shell. So the
    # hook completes exactly the command the operator's own bytes named, and
    # reports it under its own key so a reader can tell it apart from admission.
    if sealed and root is not None and action == "supersede":
        capsule = grant_capsule_text(text, project)
        if capsule is None:
            result["supersede_capture"] = {
                "ok": False,
                "code": "SUPERSESSION_CAPSULE_UNREADABLE",
                "detail": "the supersession capsule bytes could not be read; "
                          "nothing was captured",
            }
        else:
            result["supersede_capture"] = _spend_supersede_capture(
                project, root, capsule, deadline=deadline
            )
    elif sealed and root is not None and action == "resolve-gate":
        capsule = grant_capsule_text(text, project)
        if capsule is None:
            result["gate_decision_capture"] = {
                "ok": False,
                "code": "GATE_CAPSULE_UNREADABLE",
                "detail": "the gate-decision capsule bytes could not be read; "
                          "nothing was captured",
            }
        else:
            result["gate_decision_capture"] = _spend_gate_decision_capture(
                project, root, capsule, deadline=deadline
            )
    elif sealed and root is not None and action == "goal":
        objective = _goal_objective(text, root)
        if objective:
            result["goal_entry"] = _spend_goal(project, root, objective, deadline=deadline)
    elif sealed and root is not None and action == "authorize-goal":
        capsule = grant_capsule_text(text, project)
        if capsule is None:
            result["goal_authorization"] = {
                "ok": False,
                "code": "GRANT_CAPSULE_UNREADABLE",
                "detail": "the named capsule file is missing, escapes the project, "
                          "or is not UTF-8 JSON; nothing was authorized",
            }
        else:
            result["goal_authorization"] = _spend_grant(
                project, root, capsule, deadline=deadline
            )
    elif (
        sealed
        and root is not None
        and auto_intake_requested
        and carrier_path
        and action in ("append", "start")
        and result.get("ok") is True
    ):
        result["auto_intake"] = _spend_mid_turn_intake(
            project,
            root,
            carrier_path=carrier_path,
            action=action,
            session=session,
            message_id=message_id,
            deadline=deadline,
        )

    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
