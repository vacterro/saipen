#!/usr/bin/env python
# ruff: noqa: E402
"""saipen -- thin adapter over the SAIPEN engine (NITRO).

Read-only commands: `saipen status`, `saipen next`. Mutating commands run
PLAN/APPLY through the engine's lock + journal + recovery machinery:
`claim`, `transition`, `checkpoint`, `ticket add/done/supersede/retire/block/reblock/unblock`.
`saipen recover` lists and resolves pending operation journals; status and
next derive `recovery_pending` from the real journal state, never a hardcoded
false.

Exit codes: 0 success, 1 refused, 2 usage, 3 not a SAIPEN project.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from contextlib import redirect_stdout, suppress
from io import StringIO
from pathlib import Path

# Public commands promise not to dirty the project merely by importing their
# implementation. Set this before importing project modules so ``tt`` and all
# other read-only routes cannot create ``__pycache__``/``.pyc`` artifacts.
sys.dont_write_bytecode = True

from saipen_engine import codec, snapshot
from saipen_engine.board import parse_board, ticket_is_workable
from saipen_engine.commands import (
    load_shortcut_table,
    resolve_shortcut,
    split_cli_compound_argv,
)
from saipen_engine.paths import resolve_project_root, resolve_protocol_dir, resolve_tool_root
from saipen_engine.state import parse_state, parse_state_or_error

# T-2089 lean startup: the 22 write-planner entrypoints (and the journal
# recovery walker) cost ~100 ms of import time on every invocation, and every
# read-only turn (`--help`, `status`, `response`) paid it before reaching the
# dispatcher. They resolve lazily through module __getattr__ now: the first
# attribute access imports `saipen_engine.operations` once, exactly as the
# eager import did, and the names stay importable/patchable from this module
# as before. `from saipen import finish_ticket` keeps working; nothing about
# the write path changed, only WHEN the module loads.
_LAZY_OPERATIONS = (
    "_ticket_add_route",
    "apply_claim",
    "bind_closed_cohort",
    "checkpoint",
    "compact_board",
    "compact_journal",
    "detach_needs",
    "finish_ticket",
    "plan_claim",
    "repair_metadata",
    "resolve_external_ticket",
    "reconcile_source_index",
    "restore_board_rows",
    "scrub_board",
    "seal_log",
    "supersede_ticket",
    "ticket_add",
    "ticket_move",
    "ticket_reasoning",
    "ticket_requires",
    "ticket_verify",
    "transition_phase",
)
_LAZY_JOURNAL = ("auto_recover_pending",)


def _load_operations_module():
    import saipen_engine.operations as _operations

    return _operations


def _load_journal_module():
    import saipen_engine.journal as _journal

    return _journal


class _LazyOperation:
    """A real module global that imports the write planner on first CALL.

    PEP 562 `__getattr__` never fires for plain name lookup inside this
    module's functions, so a missing global broke every mutating route
    (`NameError: checkpoint`) while `--help` stayed green and hid it. This
    proxy is a genuine callable in `globals()`: `from saipen import X` yields
    it, function-level calls resolve it through LOAD_GLOBAL, and the first
    call imports the real entrypoint, rebinds the module global to it, and
    forwards. `isinstance`/signature inspection still see a plain object,
    which is all the engine entrypoints ever require.
    """

    __slots__ = ("_name", "_owner")

    def __init__(self, name: str, owner):
        self._name = name
        self._owner = owner

    def __call__(self, *args, **kwargs):
        target = getattr(self._owner(), self._name)
        globals()[self._name] = target
        return target(*args, **kwargs)

    def __repr__(self) -> str:  # pragma: no cover - diagnostic nicety
        return f"<lazy saipen_engine entrypoint {self._name}>"


for _lazy_name in _LAZY_OPERATIONS:
    globals()[_lazy_name] = _LazyOperation(_lazy_name, _load_operations_module)
for _lazy_name in _LAZY_JOURNAL:
    globals()[_lazy_name] = _LazyOperation(_lazy_name, _load_journal_module)
del _lazy_name

AGENT = "saipen-cli"

HOME = resolve_tool_root()
VERSION_FILE = HOME / "VERSION"
# The canonical protocol home this adapter ships from: the shortcut table and
# its Cyrillic-twin normalization are read from here through the ONE shared
# engine resolver -- never re-declared in this file (no Cyrillic literal, no
# second confusable map, no hardcoded twin dictionary may live below).
PROTOCOL_DIR = resolve_protocol_dir(HOME)

# The ONE canonical actor resolver (T-1006): bare CLI INHERITS STATE.agent
# -- the seat CORE.md section 1.4 defines -- and an explicit `--agent <id>`
# names the ACTING actor for this invocation. CORE-001 (SRC-026:R001) resolved
# the long-standing ambiguity in favour of ACTING ACTOR, NOT automatic
# handover:
#
#   * `--agent B` identifies who is running the command. It is recorded as
#     journal provenance (`actor B (seat A)`) on every mutation B performs
#     out of band.
#   * It does NOT by itself steal A's LIVE active execution seat. Active
#     execution ownership transfers only through an explicit authorized path:
#     `saipen claim <T-###> [--explicit]` (adoption/lease refresh) or the
#     authorized handover operation `operations.handover_agent(...,
#     explicit=True)`.
#
# The pre-CORE-001 comment claiming "an explicit --agent is a genuine
# handover request" described a fold (`_ensure_handover`) that is now a
# deliberate no-op: an out-of-band actor recording future Work must not move
# the seat. STATE.agent is never invented by the CLI; only an explicit
# ownership operation replaces the inherited seat.
_AGENT_OVERRIDE: str | None = None

# Adaptive Runtime Wave 1: optional runtime metadata is telemetry for this
# invocation.  It is deliberately separate from `_AGENT_OVERRIDE`, which owns
# the acting seat/handover identity.  The projection is read-only and never
# persists this value into project state.
_RUNTIME_INFO_OVERRIDE: str | None = None

# CORE § 1.10 (Cyrillic-twin incident): when the invoked command resolved
# through the shared shortcut resolver, EVERY payload this adapter emits
# carries `route` -- the canonical Latin key the raw token landed on. The
# agreement property is then mechanical: whatever the resolver declares,
# every branch's output (success or refusal) names its route, so output can
# never silently disagree with resolution. Set once in main(); None when the
# invocation was not a declared shortcut (direct verbs stay untagged).
_ROUTE_ECHO: str | None = None

#: T-1378. The project root whose DIAGNOSTIC answer must also name the entry
#: command when this session was launched with a task it has not started.
#: Measured 2026-09-17: four of nine field sessions opened with `status` or
#: `continue` although BOOT's entry table sends a new actionable task to
#: `start`. `status` answered `next_action: saipen continue`, and `continue`
#: answered IMPROVE_AUDIT_ASSIGNMENT -- a session handed a user task was routed
#: into an improvement audit. The table was right; the runtime's own answer to
#: the question the model actually asked did not agree with it.
_ENTRY_HINT_ROOT: Path | None = None
#: T-1497: set for the turn-entry questions (`continue`/`cc`/`status`); every
#: JSON answer they emit carries the seat's unread SAIMAIL telegram counts.
_TELEGRAM_ROOT: Path | None = None
#: SRC-190: set for the lifecycle writes (`checkpoint`, `transition`, `ticket`)
#: so their answer can say when the write left the project waiting for the
#: operator -- the moment a reply is about to be composed.
_BOUNDARY_ROOT: Path | None = None
#: T-1661: set for the turn-entry questions and for `transition`; their answer
#: names the declared suite's run command while the tree has no record of it.
_SUITE_HINT_ROOT: Path | None = None


def _agent_for(project_root: Path) -> str:
    """The canonical acting actor for this invocation (T-1006, CORE-001).

    An explicit `--agent <id>` override names the ACTING ACTOR (not an
    automatic handover: it never steals A's live active seat -- that transfer
    goes through `saipen claim` or an explicit authorized handover).
    Otherwise the actor is INHERITED from persisted STATE.agent -- a
    returning agent keeps the seat (CORE.md section 1.4, BOOT.md).
    `AGENT` is the fallback only for a project with no persisted agent."""
    if _AGENT_OVERRIDE is not None:
        return _AGENT_OVERRIDE
    state_path = _state_path(project_root)
    if state_path.is_file():
        state, _ = parse_state_or_error(codec.read_doc(state_path))
        if state and state.get("agent"):
            return state["agent"]
    return AGENT


# T-1006 / T-1363: ONE canonical, subcommand-aware effect classifier decides
# whether an invocation writes canonical state (and therefore journals its
# acting actor as provenance). It does NOT trigger any handover: since CORE-001
# (SRC-026:R001) a mutating command under `--agent B` never transfers A's live
# seat -- the mutations fold the acting actor into the journal instead.
#
# The verb taxonomy is `REGISTRY.json.command_effects`, read by
# `saipen_engine.command_effects`; the guard and the host adapters consume the
# same table. This CLI kept a second copy of it, and the copies disagreed:
# `validate` stayed "mutating" here after it became a read-only gate, and
# `attempt`/`stop` were "read-only" here while both journal. A DIAGNOSTIC class
# is the only read-only answer; the confirm/directive arity below is the one
# refinement the table cannot express -- a malformed confirm writes nothing.


def _command_mutates(command: str, rest: list[str]) -> bool:
    """Does this invocation write canonical state? (T-1006 mutation gate.)

    Subcommand-aware and authoritative: the dispatcher routes AFTER this
    verdict, so a read-only projection under `--agent B` never writes
    canonical state, never appends LOG, never updates STATE, and never
    creates recovery operations. Mutating invocations do NOT perform any
    seat transfer (T-1014 fold removed, CORE-001/SRC-026:R001): the acting
    actor is journaled as provenance inside the op's own admissible
    transaction (T-1014: only after the concrete action's syntax/arity
    validation has passed, so a malformed invocation stays zero-write).
    """
    from saipen_engine.command_effects import DIAGNOSTIC, classify_invocation

    sub = rest[0] if rest and not rest[0].startswith("-") else None
    if command in ("cut", "xx"):
        return (
            sub == "confirm"
            and len(rest) == 4
            and bool(rest[1].strip())
            and rest[2] == "--"
            and bool(rest[3].strip())
        )
    if command in ("undo", "zz"):
        return (
            sub == "confirm"
            and len(rest) >= 4
            and rest[2] == "--reason"
            and bool(" ".join(rest[3:]).strip())
        )
    if command in ("build", "vv"):
        return bool(" ".join(rest).strip())
    return classify_invocation(command, rest) != DIAGNOSTIC


#: The commands that GRANT authority rather than consume it. SRC-306:R002
#: (T-1881) measured `ticket add` and `claim` succeeding while an open operator
#: decision -- and a tripped safety valve -- still stood, because the brake was
#: enforced only by continuation entry. A route that creates or takes Work is
#: the exact thing the decision is waiting to authorize, so it stays refused.
#:
#: Ingress is deliberately absent: `start`/`user-request` are how a NEW operator
#: decision arrives, and refusing them would leave the brake with no way to be
#: answered. Recovery is absent for the same reason -- `recover resolve-blocker`
#: IS the brake's documented exit (`admission._BRAKE_ROUTES`).
_AUTHORITY_GRANTING: frozenset[tuple[str, str | None]] = frozenset({
    ("ticket", "add"),
    ("ticket", "unblock"),
    ("claim", None),
    ("handoff", None),
})


def _authority_refusal(project_root: Path, command: str, rest: list[str]) -> dict | None:
    """SRC-306:R002 -- does a binding brake refuse THIS authority-granting route?

    One question, asked of the ONE authoritative brake (`state.binding_brake`),
    the same truth `router.route_next` and the host's `admission` guard already
    consume. Read-only diagnosis stays available everywhere: only the routes in
    `_AUTHORITY_GRANTING` are refused, and only when a brake actually binds.

    `transition` is deliberately NOT in that set, and that is not an oversight.
    D-05 (the same audit) records the opposite bug -- a phase shortcut
    overwriting a tripped valve -- and T-1880 fixed it by keeping the WAIT
    verbatim while letting the phase move. A phase move within the Work that
    already holds the seat manufactures no new authority; creating or taking
    Work does. So the valve refuses `ticket add`/`claim` while `transition`
    still moves and the WAIT survives.

    `rest` carries the subcommand FIRST (`["add", "P1", ...]`), the same shape
    the caller was dispatched with: a caller that has already peeled the
    subcommand off would otherwise hand this function a priority and read the
    route as unknown -- which is exactly how the first version of this gate
    let `ticket add` through while refusing `claim`.
    """
    sub = rest[0] if rest and not rest[0].startswith("-") else None
    if (command, sub) not in _AUTHORITY_GRANTING and (command, None) not in _AUTHORITY_GRANTING:
        return None
    from saipen_engine.board import parse_board
    from saipen_engine.state import binding_brake, parse_state_or_error, parse_wait

    state_path = _state_path(project_root)
    board_path = project_root / ".saipen" / "BOARD.md"
    if not state_path.is_file() or not board_path.is_file():
        return None
    state, state_error = parse_state_or_error(codec.read_doc(state_path))
    if state_error or state is None:
        return None
    # SRC-307 (T-1882): the `init` pause is not an authority stop. INIT ends with
    # `WAIT: init -- provide the first project goal or raw backlog`, and creating
    # that first Work -- `ticket add`, `start`, `goal` -- IS its only documented
    # answer. Refusing it here left a fresh project with no reachable exit, which
    # is what `source_runtime_fixture` measured: a copied runtime could `init`
    # and then could not seed its first ticket. The exemption is by CATEGORY, not
    # by wording, so a rephrased init pause stays answerable too.
    if parse_wait(state.get("next_action")) == "init":
        return None
    try:
        board = parse_board(board_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    empty_todo = not any(
        ticket.get("section") == "## TODO" for ticket in board["tickets"].values()
    )
    brake = binding_brake(state, empty_todo=empty_todo, root=project_root)
    if brake is None:
        return None
    kind, detail = brake
    from saipen_engine.admission import _BRAKE_ROUTES

    route = _BRAKE_ROUTES.get(kind)
    return {
        "ok": False,
        "code": "WAIT_BLOCKED",
        "detail": (
            f"{command}"
            + (f" {sub}" if sub else "")
            + " would grant authority while a hard stop binds: "
            + detail
            + " -- answer the stop first; read-only diagnosis stays available"
        ),
        "brake": kind,
        "canonical_next_command": route,
        "resume_command": route,
    }


def _ensure_handover(
    project_root: Path, as_json: bool, dry_run: bool, allow_dead_home: bool = False
) -> int | None:
    """Deferred handover hook (CORE-003) -- deliberately a NO-OP.

    CORE-001 (SRC-026:R001) made the seat semantics explicit: `--agent B`
    names the acting actor, it does not transfer A's live execution seat.
    An out-of-band actor recording future Work/user intent/checkpoints keeps
    the seat where it is (`operations._actor_provenance` /
    `operations._seat_agent`); the mutations fold the acting actor into the
    journal instead of stealing STATE.agent. The real explicit transfer
    surfaces are `operations.handover_agent(..., explicit=True)` and
    `saipen claim <T-###>`. Retained for call-site stability; performs no
    disk write and delegates no fold (the historical reference to
    `operations._event_line_with_handover` was removed with that fold).
    """
    return None


_TERMINAL_RESULT_RE = re.compile(r"->\s*(PASS|FAIL)\b")


def _validator_terminal_result(txt: str) -> str:
    """The canonical terminal result of a validator RUN event, or UNKNOWN
    (second-wave P2).

    The result token is `-> PASS` / `-> FAIL`, and evidence MAY follow it --
    `validate.py -> PASS conf: high -- 0 FAIL 21 WARN` is the shape agents
    actually write. This used to anchor the token to end of line, which made
    UNKNOWN the answer for every real record and left `saipen status` reporting
    an unknown gate until somebody hand-wrote a bare line (T-1243).

    The property the anchor was defending survives intact, in two parts that
    each carry their own half:

    - the token must sit IMMEDIATELY after the arrow, on a word boundary, so
      `-> BYPASS`, `-> PASSING` and `-> NOT PASS` match nothing at all;
    - a record that claims a PASS and also claims a failure is UNKNOWN, not
      PASS. `_claims_failure` is the repository's existing hostile-tested
      negative-evidence reader, reused rather than reimplemented: it reads
      `PASS but the suite failed on linux` as a claim and `0 FAIL 21 WARN` as
      a count, which is exactly the distinction this needs.

    Nothing is ever promoted to a conformance PASS on a substring.
    """
    m = _TERMINAL_RESULT_RE.search(txt)
    if not m:
        return "UNKNOWN"
    if m.group(1) == "FAIL":
        return "FAIL"

    from saipen_engine.log import _claims_failure

    return "UNKNOWN" if _claims_failure(txt) else "PASS"


def _project_conformance(history_events) -> str | None:
    """The conformance gate `saipen status` reports, or None when unrecorded.

    Two narrownesses, and dropping either one breaks the projection in a
    different direction (T-1243).

    The RESULT is read only from the canonical token, so nothing is promoted to
    a PASS on a substring -- that half lives in `_validator_terminal_result`.

    The SELECTOR is the half this function owns: naming the validator is not
    running it. A checkpoint that discusses `validate.py:3871` is prose about
    the file, and treating it as the newest validator record let it shadow the
    last real run, which is how a green repository reported an unknown gate. So
    the search takes the newest RUN that both names the validator and carries a
    decidable result; a record with no result token contributes no gate
    information and must not hide one that does. If nothing decidable exists at
    all, the answer is UNKNOWN, dated by the newest naming record -- silence and
    "not proven" stay distinguishable.
    """
    fallback: str | None = None
    for ev in reversed(history_events):
        txt = ev.get("text", "")
        if ev.get("taxonomy") != "RUN":
            continue
        if not ("validate.py" in txt or "validate.sh" in txt or "validate.ps1" in txt):
            continue
        stamp = ev.get("date") or ""
        result = _validator_terminal_result(txt)
        rendered = f"{result} ({stamp})" if stamp else result
        if result == "UNKNOWN":
            if fallback is None:
                fallback = rendered
            continue
        return rendered
    return fallback


def _protocol_version() -> str:
    try:
        return VERSION_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return "unknown"


def _same_install_path(a: Path, b: Path) -> bool:
    """Path identity that tolerates Windows case and separator drift."""
    left, right = str(a), str(b)
    if os.name == "nt":
        left, right = left.lower().replace("/", "\\"), right.lower().replace("/", "\\")
    return left == right


def _runtime_drift_payload(project_root: Path, command: str) -> dict | None:
    """T-1159: diagnose stale-installed-runtime drift on an unknown command.

    The observed incident: a project booted against SAIPEN home A was driven
    with an OLDER install B whose adapter lacked `continue`, producing a bare
    ``unknown command`` that invited improvisation. When the project's own
    `saipen_home` names an install other than the executing runtime, the
    unknown command is reported as RUNTIME_DRIFT with both versions and the
    exact safe action -- never silently reinterpreted, never auto-migrated.
    """
    state_path = _state_path(project_root)
    if not state_path.is_file():
        return None
    try:
        head = state_path.read_text(encoding="utf-8-sig", errors="replace")[:4096]
    except OSError:
        return None
    match = re.search(
        r"^saipen_home:\s*\"?([^\"\r\n]+?)\"?\s*$", head, re.MULTILINE | re.IGNORECASE
    )
    if not match:
        return None
    other_raw = match.group(1).strip()
    if not other_raw:
        return None
    mine = HOME.resolve()
    other = Path(other_raw)
    with suppress(OSError):
        other = other.resolve()
    if _same_install_path(other, mine):
        return None

    def _version_at(path: Path) -> str:
        try:
            return (path / "VERSION").read_text(encoding="utf-8-sig").strip()
        except OSError:
            return "unavailable"

    runner = other / "tools" / "saipen.py"
    return {
        "ok": False,
        "code": "RUNTIME_DRIFT",
        "command": command,
        "runtime": {"home": str(mine), "version": _version_at(mine)},
        "project_protocol": {"home": str(other), "version": _version_at(other)},
        "detail": (
            f"command {command!r} is not implemented by this runtime, and this "
            "project's saipen_home points at a DIFFERENT SAIPEN install; this "
            "is runtime drift between the installed skill/runtime and the "
            "project protocol, not a project error (CORE § 1.10)"
        ),
        "action": (
            f"drive this project through {runner} if it exists (the project's "
            f"own protocol home), or from a trusted install run "
            f"`saipen rebind-home {other}`; no silent fallback to different "
            "semantics is performed"
        ),
    }


def _state_path(project_root: Path) -> Path:
    return project_root / ".saipen" / "STATE.md"


def _scan_full(project_root: Path) -> tuple[list[str], list[str], list[dict]]:
    """ONE recovery-manifest traversal for pending ids, conflicts AND the
    structured corrupt records (T-1014). One scan serves all three
    projections, so every command sees exactly one manifest snapshot."""
    from saipen_engine.journal import scan_pending

    pending, conflicts = scan_pending(project_root)
    return (
        [op["op_id"] for op in pending],
        [op["op_id"] for op in conflicts],
        [op for op in pending if op.get("corrupt")],
    )


def _corrupt_refusal(corrupt: list[dict]) -> dict:
    """The ONE shared CORRUPT_JOURNAL refusal payload (P1#6).

    T-2279: the payload states the exact SCOPE of the block -- new canonical
    writes -- and names the one command that works on corrupt evidence, so a
    mutating caller's refusal is somewhere to GO instead of a dead end that
    reads as "the whole protocol is blocked". Read-only surfaces no longer
    use this payload at all: they render with the corrupt facts attached.
    """
    first = corrupt[0]
    first_id = first["op_id"]
    return {
        "ok": False,
        "code": "CORRUPT_JOURNAL",
        "op_ids": [op["op_id"] for op in corrupt],
        "recovery_required": True,
        "operator_decision_available": True,
        "inspect_command": f"saipen recover inspect {first_id}",
        "receipt_path": f".saipen/recovery/ops/{first_id}",
        "corrupt": [
            {"op_id": op["op_id"], "status": op.get("status"), "detail": op.get("detail", "")}
            for op in corrupt
        ],
        "detail": (
            f"corrupt recovery evidence {first_id} "
            f"({first.get('detail', '')}) -- it blocks new canonical writes "
            "until settled (operator decision); read-only commands still work. "
            f"Look with `saipen recover inspect {first_id}`"
        ),
    }


def _negotiate_capability(project_root: Path) -> str:
    """Negotiate the CURRENT-SESSION capability at the public command boundary
    (hostile-regression, P0#4).

    The persisted STATE.mode is ONLY the LAST handshake outcome and MUST NOT
    prove current write authority -- a stale read-only must not suppress a
    newly writable session, nor a stale full publish into a newly read-only
    one. The live session negotiates a fresh capability through the ONE shared
    negotiator and injects it into routing/release/crew; the persisted mode
    stays historical. `project_root` is accepted so the signature stays stable
    for callers, and deliberately UNUSED: reading the project's own STATE here
    is exactly the fail-open this closes."""
    from saipen_engine.capability import negotiate_capability

    return negotiate_capability()


def _invalid_capability_refusal() -> dict | None:
    """The refusal payload for a present-but-invalid live capability, or None.

    Read-only by construction: it inspects the declaration and returns a dict.
    Nothing is journaled, no project root is resolved, no canonical byte is
    touched, so an invalid declaration cannot reach a write path at all --
    which is the property CORE-004's acceptance measures by hashing the tree
    before and after a mutating command.
    """
    from saipen_engine.capability import (
        CAPABILITIES,
        ENV_VAR,
        capability_error,
        negotiate_capability,
    )

    declared = negotiate_capability()
    problem = capability_error(declared)
    if problem is None:
        return None
    return {
        "ok": False,
        "code": "CAPABILITY_DENIED",
        "detail": (
            f"{ENV_VAR}={declared!r} is not one of {'/'.join(CAPABILITIES)}; "
            "an invalid live capability declaration is refused before any "
            "command runs rather than treated as a writable session"
        ),
    }


def _close_finished_receipts(project_root, answer: dict, **narrow) -> None:
    """Close the source receipts whose last gate this command met (T-1666).

    After the command's own write has committed: a receipt that is complete
    and whose Work is all DONE leaves the hot surface instead of being
    re-proved on every validation. Reported only when it did something.
    """
    from saipen_engine import intake as _intake

    outcome = _intake.close_finished(project_root, **narrow)
    if outcome["closed"] or outcome["refused"]:
        answer["source_closed"] = outcome


def _clean_entry_steps(project_root, answer: dict) -> None:
    """Run CLEAN's mechanical steps on entry and report them (T-1640, T-1667).

    The BOARD scrub, the LOG seal and the bounded journal compaction, in the
    order phases/clean.md gives them.
    They run HERE because nothing else may write the paths they touch: an
    agent's write to BOARD, LOG or `.saipen/logs/` is refused by the guard.
    Both ways into the phase call this -- the phase verb and
    `transition CLEAN`, which is the only one of the two a guarded shell admits
    while no Work is active.

    Under its cap a step refuses with `due: False` and there is nothing to
    say. Any other refusal is reported beside the entry into CLEAN, which it
    never undoes: the phase is entered, and re-entering it retries the steps.
    """
    # T-1666: first, so the scrub below can prune the rows a receipt this
    # closes was the last thing to hold.
    _close_finished_receipts(project_root, answer)
    for key, step in (
        ("board_scrub", scrub_board),
        ("log_seal", seal_log),
        ("journal_compaction", compact_journal),
    ):
        outcome = step(project_root, _agent_for(project_root)).to_dict()
        if outcome.get("ok") or outcome.get("due") is not False:
            answer[key] = outcome


def _test_session_refusal(project_root: Path) -> dict | None:
    """Why a test session's child may not write this project, or None (T-1662).

    A test that shells the engine and loses its explicit root binds the
    working directory's project, and the write succeeds against the wrong
    ledger. The session names the repository it runs from; a mutating command
    that resolves to it is refused here, before dispatch, with zero writes.
    """
    from saipen_engine.paths import ENV_FORBID_PROJECT_WRITE, write_forbidden_root

    held = write_forbidden_root(project_root)
    if held is None:
        return None
    return {
        "ok": False,
        # The session's capability does not include this write: the code a
        # read-only session already gets, with the cause in the detail.
        "code": "CAPABILITY_DENIED",
        "interlock": ENV_FORBID_PROJECT_WRITE,
        "detail": (
            f"{ENV_FORBID_PROJECT_WRITE} names {held}: a test session runs from this "
            "repository, and no command it starts may write this project's memory. "
            "Nothing was written. A test binds its fixture twice: pass --project-root "
            "<fixture> BEFORE the command words and run from the fixture as the working "
            "directory"
        ),
    }


def _capability_refusal(as_json: bool) -> int:
    """Emit the read-only capability refusal and return exit 1 (CORE-002).

    Called AFTER the concrete command's syntax/arity validation has passed
    but BEFORE any real write/journal creation, so a malformed
    mutating invocation still gets its specific VALIDATION_FAILED message
    and stays zero-write, while a syntactically valid mutating invocation
    under a read-only session is refused deterministically.
    """
    _emit(
        {
            "ok": False,
            "code": "CAPABILITY_DENIED",
            "detail": "current session capability is read-only; no mutating "
            "command may proceed without --dry-run",
        },
        as_json,
    )
    return 1


def _parked_work(board_tickets: dict, state: dict) -> list[str]:
    """The complete parked-work summary (CORE-006).

    Every `## BLOCKED` ticket, any untriaged `[MARKHUNT]` finding, and a
    live `WAIT:` from STATE. Deduplicated, read-only, zero-write.
    """
    parked: list[str] = []
    seen: set[str] = set()
    for tid, ticket in board_tickets.items():
        if ticket.get("section") == "## BLOCKED":
            blocker = ticket.get("fields", {}).get("blocker", "")
            label = f"{tid} blocked: {blocker}" if blocker else f"{tid} blocked"
            if tid not in seen:
                parked.append(label)
                seen.add(tid)
    # A live STATE WAIT carries a live stuck signal.
    wait = state.get("wait")
    if wait and str(wait).strip():
        key = f"WAIT: {wait}"
        if key not in seen:
            parked.append(key)
            seen.add(key)
    # Untriaged [MARKHUNT] findings: any BLOCKED ticket whose blocker text
    # references an untriaged markhunt finding.
    for tid, ticket in board_tickets.items():
        blocker = ticket.get("fields", {}).get("blocker", "")
        if "[MARKHUNT]" in blocker.upper() and tid not in seen:
            parked.append(f"{tid} untriaged [MARKHUNT]")
            seen.add(tid)
    return parked


#: T-1787: a routing answer is read by a model that must act on `action` and
#: `load_path`; the full parked text (87 records, 28 KB of a 32 KB `cc` answer
#: in this repository) buried both. Routing keeps every id and its blocker
#: class; `status` keeps the full text.
PARKED_DETAIL = "saipen status --json"
PARKED_LABEL_CHARS = 80


def _parked_brief(parked: list[str] | None) -> list[str] | None:
    """`_parked_work` cut to id and blocker class for routing answers."""
    if not parked:
        return None
    brief: list[str] = []
    for original in parked:
        entry = original
        head, separator, blocker = entry.partition(" blocked: ")
        if separator:
            label = blocker.split(" -- ", 1)[0].strip()
            if len(label) > PARKED_LABEL_CHARS:
                label = label[: PARKED_LABEL_CHARS - 3] + "..."
            entry = f"{head} blocked: {label}"
        brief.append(entry)
    return brief


def _permissions(project_root: Path, as_json: bool) -> int:
    """T-1160: read-only effect-authorization diagnostic (P2).

    Explains, per effect: the POLICY in force and where it came from, what
    the HOST enforcement actually is (UNAVAILABLE unless declared), whether
    the combination leaves an ENFORCEMENT_GAP, and the tool/adapter effect
    contracts. Also reports the current dirty worktree through the cheap
    read-only Git delta. It NEVER claims a sandbox it cannot see.
    """
    from saipen_engine.capability import negotiate_capability
    from saipen_engine.effects import (
        TOOL_GUARANTEED_EFFECTS,
        TOOL_POSSIBLE_EFFECTS,
        assess_enforcement_gap,
        load_policy,
        tree_snapshot,
    )

    capability = negotiate_capability()
    loaded = load_policy(project_root, capability=capability)
    gap = assess_enforcement_gap(loaded["policy"])
    tree = tree_snapshot(project_root)
    payload = {
        "ok": True,
        "code": "PERMISSIONS",
        "capability": capability,
        "policy_source": loaded["source"],
        "policy_overrides": loaded["overrides"],
        "policy": loaded["policy"],
        "host_enforcement": gap["host"],
        "strict_effects": gap["policy_strict_effects"],
        "enforcement_gap": gap["gap"],
        "enforcement_verdict": gap["verdict"],
        "tool_contracts": {
            "guaranteed": {k: list(v) for k, v in TOOL_GUARANTEED_EFFECTS.items()},
            "possible": {k: list(v) for k, v in TOOL_POSSIBLE_EFFECTS.items()},
            "note": "possible effects are capability, not observation",
        },
        "worktree_delta": {"status": tree["status"], "paths": list(tree["paths"])},
    }
    if as_json:
        _emit(payload, True)
        return 0
    print(f"session capability : {capability}")
    print(f"policy source      : {payload['policy_source']}")
    if payload["policy_overrides"]:
        for override in payload["policy_overrides"]:
            print(f"  override         : {override}")
    for effect in sorted(payload["policy"]):
        marker = " *" if payload["policy"][effect] != "ALLOW" else ""
        print(f"  {effect:<18} {payload['policy'][effect]}{marker}")
    print(f"host enforcement   : {gap['host']['strength']} ({gap['host']['note']})")
    if gap["gap"]:
        strict = ", ".join(gap["policy_strict_effects"])
        print("ENFORCEMENT_GAP    : policy is stricter than enforced reality")
        print(f"  strict effects   : {strict}")
        print("  indirect execution paths may bypass tool-specific approval")
    print(
        f"worktree delta     : {tree['status']}"
        + (f" ({len(tree['paths'])} changed)" if tree["paths"] else "")
    )
    return 0


def _stats(project_root: Path, args: list[str], as_json: bool) -> int:
    """T-1595: execution-time telemetry (DIAGNOSTIC, READ_ONLY, P2).

    QUALITY-TIME-01: TIME IS OBSERVED. TIME DOES NOT DEFINE TRUTH. Every number
    here is derived from the canonical LOG, which records when a thing was
    stamped, never how long it deserved. Nothing is written, cached or gated, so
    deleting `saipen_engine.telemetry` changes no Work state, no acceptance, no
    PASS and no DONE -- telemetry degrades to "unavailable", never the protocol.
    That is why this is a readout and not a gate: a missing or unreadable LOG is
    a reported TELEMETRY_UNAVAILABLE, not an error.

    `--work T-####` scopes the readout to one ticket; `--days N` widens the day
    rows (default 1). Neither argument can change what is measured.
    """
    from saipen_engine import telemetry

    work_id: str | None = None
    days = 1
    refusal: str | None = None
    cursor = 0
    while cursor < len(args) and refusal is None:
        flag = args[cursor]
        if flag == "--work" and cursor + 1 < len(args):
            work_id = args[cursor + 1]
            cursor += 2
        elif flag == "--days" and cursor + 1 < len(args):
            raw = args[cursor + 1]
            cursor += 2
            try:
                days = int(raw)
            except ValueError:
                refusal = f"stats --days needs an integer, not {raw!r}"
            else:
                if not 1 <= days <= 90:
                    refusal = f"stats --days accepts 1..90, not {days}"
        elif flag in ("--work", "--days"):
            refusal = f"stats {flag} needs a value"
        else:
            refusal = f"stats accepts no argument {flag!r}"

    if refusal is not None:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": refusal,
                "canonical_next_command": "saipen stats",
            },
            as_json,
        )
        return 2

    payload = telemetry.stats(project_root, work_id=work_id, days=days)
    if as_json:
        _emit(payload, True)
        return 0 if payload.get("ok") else 2
    print(telemetry.render(payload))
    return 0 if payload.get("ok") else 2


def _iteration(project_root: Path, args: list[str], as_json: bool) -> int:
    """T-1619: canonical outer-iteration verdict (DIAGNOSTIC, READ_ONLY).

    The ONE machine-facing projection a host iteration controller queries
    after every model turn, so the host never manufactures canonical
    booleans itself. Derives terminality from STATE/BOARD/router/autonomy
    recall/valve via ``iteration_verdict.project_iteration_verdict`` and
    writes nothing.

    Guard-safe grammar only: ``--caps-file PATH``, ``--cap NAME=0/1``
    (repeatable), ``--executor ID``, ``--all-exhausted``. Raw inline JSON
    is deliberately NOT an argument: ``{}"[],$`` are shell-syntax and fall
    outside the canonical argument alphabet, so a host passes runtime
    capabilities as a file (e.g. saved ``saipen runtime --json`` output).
    """
    import json as _json

    caps: dict[str, object] = {}
    caps_file: str | None = None
    executor_id: str | None = None
    all_exhausted = False
    refusal: str | None = None
    cursor = 0
    while cursor < len(args) and refusal is None:
        flag = args[cursor]
        if flag == "--caps-file" and cursor + 1 < len(args):
            caps_file = args[cursor + 1]
            cursor += 2
        elif flag == "--cap" and cursor + 1 < len(args):
            pair = args[cursor + 1]
            cursor += 2
            if "=" not in pair:
                refusal = f"iteration --cap needs NAME=VALUE, not {pair!r}"
            else:
                name, _, value = pair.partition("=")
                name = name.strip()
                if not name:
                    refusal = f"iteration --cap needs NAME=VALUE, not {pair!r}"
                else:
                    caps[name] = value.strip()
        elif flag == "--executor" and cursor + 1 < len(args):
            executor_id = args[cursor + 1]
            cursor += 2
        elif flag == "--all-exhausted":
            all_exhausted = True
            cursor += 1
        elif flag in ("--caps-file", "--cap", "--executor"):
            refusal = f"iteration {flag} needs a value"
        else:
            refusal = (
                "iteration accepts only --caps-file PATH, --cap NAME=VALUE, "
                f"--executor ID and --all-exhausted; surplus: {flag!r}"
            )
    if refusal is not None:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": refusal,
                "canonical_next_command": "saipen iteration",
            },
            as_json,
        )
        return 2
    executor_caps: dict[str, object] | None = dict(caps) if caps else None
    runtime_info_path = None
    if caps_file is not None:
        try:
            blob = Path(caps_file).read_bytes()
            if len(blob) > 65536:
                raise ValueError("caps file exceeds 64 KiB")
            document = _json.loads(blob.decode("utf-8"))
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"iteration --caps-file unreadable: {exc}",
                    "canonical_next_command": "saipen iteration",
                },
                as_json,
            )
            return 2
        if isinstance(document, dict) and isinstance(document.get("capabilities"), dict):
            merged = dict(document["capabilities"])
            merged.update(caps)
            executor_caps = merged
        elif isinstance(document, dict):
            merged = dict(document)
            merged.update(caps)
            executor_caps = merged
        else:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "iteration --caps-file must hold a JSON object",
                    "canonical_next_command": "saipen iteration",
                },
                as_json,
            )
            return 2
    from saipen_engine import iteration_verdict

    verdict = iteration_verdict.project_iteration_verdict(
        project_root,
        executor_caps=executor_caps,
        runtime_info_path=runtime_info_path,
        executor_id=executor_id,
        all_candidates_exhausted=all_exhausted,
    )
    payload = {"ok": True, **verdict}
    if as_json:
        _emit(payload, True)
        return 0
    print(f"{verdict.get('decision')} {verdict.get('next_action')}")
    return 0


def _hex_decode(text: str) -> str | None:
    """Strict even-length hex token -> UTF-8 text, or None.

    Free-form search text travels HEX-ENCODED through the canonical surface
    because the guard's canonical argument alphabet (`_SAIPEN_ARG_CHARS`) and
    its shell-syntax refusal exist on purpose, and a regex like
    `CommitSnapshot|FlushSyncUnderGate` is mostly shell metacharacters. Hex is
    also the reason the transport is shell-agnostic: PowerShell, cmd and bash
    cannot reinterpret `616263` as a pipe, quote or variable.
    """
    if not text or len(text) % 2 != 0:
        return None
    try:
        return bytes.fromhex(text).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None


#: T-1412: a canonical-validator run is bounded like every other internal
#: capture (the debt engine's VALIDATOR_CAPTURE_TIMEOUT), and its output is
#: summarized for the operator, never proxied whole into JSON.
_CANONICAL_VALIDATOR_TIMEOUT_SECONDS = 1800
_VALIDATOR_OUTPUT_TAIL_CHARS = 2000

#: T-2109: the host's continuation boundary is BOUNDED -- the ZAICODE adapter
#: kills `saipen continue --json` at 15 s (SAIPEN_CONTINUE_TIMEOUT_MS) and
#: reports an unavailable launcher when it is still running. `continue` routes;
#: the action it returns is executed by the agent in its own turn. So inline
#: self-repair (the Auto-Doctor's validator/reverify work) must fit inside a
#: budget that leaves the host room for process start, protocol load and the
#: route computation -- or be DEFERRED to the returned action. An unbounded
#: remediation started inside the boundary is what turned `cc` into minutes.
_HOST_CONTINUE_INLINE_BUDGET_SECONDS = 6.0
_DOCTOR_MIN_INLINE_STEP_SECONDS = 2.0
_DOCTOR_VALIDATOR_ESTIMATE_SECONDS = 30.0
_ENV_CONTINUE_INLINE_BUDGET = "SAIPEN_CONTINUE_INLINE_BUDGET_SECONDS"


def _continue_inline_budget_seconds() -> float:
    """The wall-clock budget for self-repair work inside one `continue`.

    Operator-tunable so a host with a different kill window can lower or raise
    it; an unusable value falls back to the product default rather than
    disabling the bound.
    """
    raw = os.environ.get(_ENV_CONTINUE_INLINE_BUDGET, "").strip()
    if raw:
        try:
            value = float(raw)
        except ValueError:
            return _HOST_CONTINUE_INLINE_BUDGET_SECONDS
        # A bound only a non-finite value could lift is not a bound; NaN
        # compares false to every limit and infinity would disable the guard.
        if value > 0 and value == value and value != float("inf"):
            return value
    return _HOST_CONTINUE_INLINE_BUDGET_SECONDS


def _bounded_validator_output(completed) -> str:
    """Tail-bounded validator output. NEVER a PASS/FAIL verdict source."""
    text = completed.stdout or ""
    if completed.stderr:
        text = f"{text}\n{completed.stderr}" if text else completed.stderr
    text = text.strip()
    if len(text) <= _VALIDATOR_OUTPUT_TAIL_CHARS:
        return text
    return text[-_VALIDATOR_OUTPUT_TAIL_CHARS:]


def _canonical_validator_path() -> Path:
    """The canonical validator owned by the RUNNING SAIPEN runtime (T-1412).

    Resolved through the install-ownership primitive
    (`saipen_engine.paths.resolve_tool_path` -> `<install>/tools/validate.py`),
    with the executing adapter's own directory as the source-layout
    equivalent. Deliberately no PATH search and no cwd dependence: a stale
    clone or a project-vendored copy must never answer for this runtime.
    """
    from saipen_engine.paths import resolve_tool_path

    try:
        return resolve_tool_path("validate.py")
    except (FileNotFoundError, ValueError):
        beside = Path(__file__).resolve().parent / "validate.py"
        if beside.is_file():
            return beside
        raise FileNotFoundError(
            "canonical tools/validate.py is missing from the running SAIPEN runtime"
        ) from None


class _ValidatorRun:
    """One bounded canonical-validator execution result (T-1412)."""

    __slots__ = ("error", "exit_code", "launched", "path", "summary")

    def __init__(self, path, launched, exit_code=None, summary="", error=None):
        self.path = path
        self.launched = launched
        self.exit_code = exit_code
        self.summary = summary
        self.error = error


def _run_canonical_validator(
    project_root: Path, timeout: float | None = None
) -> _ValidatorRun:
    """Execute the canonical Core validator through an INTERNAL argv path.

    No shell, no command string, no `shell=True`. The exit code and the receipt
    the validator writes are the only inputs; free-form stdout is summarized
    for the operator and never parsed for a PASS/FAIL verdict (T-1412).

    `timeout` (T-2109) is the INLINE budget the caller has left. The validator
    is read-only, so a run cut at that bound writes nothing and the caller
    reports the deferral; the command's own default stays the full capture
    budget.
    """
    import subprocess

    try:
        validator = _canonical_validator_path()
    except Exception as exc:
        return _ValidatorRun(None, False, error=f"{type(exc).__name__}: {exc}")
    budget = _CANONICAL_VALIDATOR_TIMEOUT_SECONDS
    if timeout is not None:
        budget = max(1.0, min(float(timeout), float(_CANONICAL_VALIDATOR_TIMEOUT_SECONDS)))
    command = [
        sys.executable,
        str(validator),
        "--project-root",
        str(project_root),
        "--gate",
        "core",
    ]
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=budget,
        )
    except Exception as exc:
        return _ValidatorRun(validator, False, error=f"{type(exc).__name__}: {exc}")
    return _ValidatorRun(
        validator,
        True,
        exit_code=completed.returncode,
        summary=_bounded_validator_output(completed),
    )


def _validator_run_block(run: _ValidatorRun) -> dict:
    block = {
        "path": str(run.path) if run.path else None,
        "launched": run.launched,
        "exit_code": run.exit_code,
        "summary": run.summary,
    }
    if run.error:
        block["error"] = run.error
    return block


def _validate(
    project_root: Path, as_json: bool, *, doctor_timeout: float | None = None
) -> int:
    """The canonical Core-conformance front door (T-1412). EVIDENCE-WRITE.

    T-1357 gave a blocked operator a read-only fast-gate report under this verb;
    T-1412 makes it the REAL remediation the router already recommends. Two
    ordered stages:

    1. a cheap structural gate over canonical STATE/BOARD/LOG. A malformed
       document returns the structural failure immediately -- running the whole
       validator over proven corruption would only manufacture a receipt.
    2. if the structural gate passes, the canonical validator of the SAME
       running runtime runs as `validate.py --project-root <root> --gate core`
       through an internal argv path (no shell) and emits its ordinary
       conformance receipt.

    The verdict is NOT the validator's exit code and NOT its stdout: after the
    run `conformance_decision(project_root, gate="core")` is re-read, and ONLY
    CURRENT_PASS returns VALID -- a validator process that exits 0 without a
    durable CURRENT_PASS receipt for the final source is not proof. The receipt
    is the command's ONLY write: product files, BOARD Work, STATE phase, source
    intake and Improve cycles are untouched.

    `doctor_timeout` (T-2109) is set only when the Auto-Doctor runs this inside
    a bounded host continuation: the validator then gets what is left of that
    budget instead of its own full capture timeout.
    """
    from saipen_engine import codec
    from saipen_engine.conformance import (
        CONFORMANCE_REMEDIATION_COMMAND,
        CONFORMANCE_UNAVAILABLE,
        CONFORMANCE_UNHEALTHY,
        conformance_decision,
    )
    from saipen_engine.fast_check import validate_texts

    def _authoritative_block():
        try:
            return conformance_decision(project_root, gate="core")["status_block"]
        except Exception:
            return None

    saipen = project_root / ".saipen"
    missing = [
        f".saipen/{name}"
        for name in ("STATE.md", "BOARD.md", "LOG.md")
        if not (saipen / name).is_file()
    ]
    if missing:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "canonical document(s) missing: " + ", ".join(missing),
                "errors": missing,
                "conformance_status": _authoritative_block(),
            },
            as_json,
        )
        return 1
    # CORE-006: evaluate block-park semantics against the COMPLETE sealed+active
    # history, exactly as validate_project does. Without `sealed_events` the
    # active LOG is parsed raw and a log-compacted structural active-block event
    # arrives at detail_authority_valid() with no detail_integrity key --
    # `planned_detail_events` is empty by design on the live path -- so the
    # block-parked phase -> DONE shape could never prove itself here and this
    # gate refused a project every other reader certified. Reading the history
    # can only ADD evidence: on any failure it degrades to the previous call
    # rather than raising a new failure mode.
    try:
        from saipen_engine.log import read_history_snapshot

        history = read_history_snapshot(project_root)
    except Exception:
        history = None
    try:
        errors = validate_texts(
            codec.read_doc(saipen / "STATE.md"),
            codec.read_doc(saipen / "BOARD.md"),
            codec.read_doc(saipen / "LOG.md"),
            current_agent=_agent_for(project_root),
            sealed_events=history,
        )
    except Exception as exc:
        # A gate that cannot run is not a gate that passed: report the
        # instrument failure as itself rather than as a clean project.
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_UNAVAILABLE",
                "detail": f"the fast gate could not run ({type(exc).__name__}: {exc})",
            },
            as_json,
        )
        return 1
    if errors:
        # Structural failure: refuse before the expensive validator so a
        # malformed canonical document never manufactures a conformance receipt.
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "error_count": len(errors),
                "errors": errors,
                "detail": "; ".join(errors[:8]),
                "conformance_status": _authoritative_block(),
            },
            as_json,
        )
        return 1

    run = _run_canonical_validator(project_root, timeout=doctor_timeout)
    try:
        decision = conformance_decision(project_root, gate="core")
    except Exception as exc:
        _emit(
            {
                "ok": False,
                "code": CONFORMANCE_UNAVAILABLE,
                "detail": (
                    "the canonical validator ran but conformance could not be "
                    f"established afterwards ({type(exc).__name__}: {exc})"
                ),
                "validator": _validator_run_block(run),
            },
            as_json,
        )
        return 1

    healthy = bool(decision["healthy"])
    code = CONFORMANCE_UNHEALTHY
    detail = f"conformance is {decision['status']}: {decision['reason']}".strip()
    # T-4: a verdict is only as trustworthy as the engine that produced it.
    # When the running install is not the one STATE names, this receipt was
    # written by an install no reader can name -- and VERSION cannot separate
    # the two, because divergent trees report the same number. Use the same
    # identity decision as mutation admission and continuation recovery.
    #
    # Reported on its own field rather than folded into `detail`, so it stays
    # visible when some OTHER gate is already failing -- an ambiguous install
    # must never hide behind an unrelated verdict.
    from saipen_engine.install_identity import (
        STATUS_PERSISTED_HOME_UNREADABLE, diagnose_install_mismatch,
    )

    _state_fields, _state_err = parse_state_or_error(codec.read_doc(_state_path(project_root)))
    _identity = diagnose_install_mismatch(
        _state_fields.get("saipen_home") if _state_fields else None
    )
    _home_problem = _identity["detail"] if _identity["is_blocking"] else None
    _install_block = {
        "running_home": _identity["running_home"],
        "persisted_home": _identity["persisted_home"],
        "install_fingerprint": _identity["running_fingerprint"],
        "persisted_fingerprint": _identity["persisted_fingerprint"],
        "status": _identity["status"],
        "mismatch": _home_problem,
    }
    if _home_problem:
        if _identity["status"] == STATUS_PERSISTED_HOME_UNREADABLE:
            # An unusable named home makes every verdict untrustworthy no
            # matter what the validator said: the account cannot read the
            # protocol it is being certified against. Fail closed under the
            # cross-user refusal, which carries no rebind route.
            healthy = False
            code = "CROSS_USER_RUNTIME_UNAVAILABLE"
            detail = _home_problem
        # T-2292 / SRC-471:R001 (F01): a byte-DIVERGENT but USABLE named home
        # is an evidence-attribution fact, not a conformance failure. The
        # old INSTALL_IDENTITY_MISMATCH refusal here blocked every
        # continuation through an alternate projection while its own
        # remediation (`rebind-home --auto`) answers HOME_STABLE for
        # same-generation divergence -- the measured dead loop. The verdict
        # keeps naming both fingerprints (install_identity above), so it
        # stays attributable to the running engine either way.
    if run.error:
        code = CONFORMANCE_UNAVAILABLE
        detail = (
            f"conformance could not be refreshed ({run.error}); the current "
            f"authoritative status is {decision['status']}"
        )
    elif run.exit_code not in (0, None) and healthy:
        # Fail closed: a failing live run and a still-current PASS receipt
        # cannot both be true, and process output is not the authority.
        healthy = False
        code = CONFORMANCE_UNAVAILABLE
        detail = (
            f"the canonical validator exited {run.exit_code} while the stored "
            "receipt still read CURRENT_PASS -- durable evidence and the live "
            "run disagree, so no conformance verdict is claimable"
        )

    payload = {
        "ok": healthy,
        "code": "VALID" if healthy else code,
        "structural_gate": "pass",
        "validator": _validator_run_block(run),
        "conformance_status": decision["status_block"],
        "install_identity": _install_block,
    }
    if healthy:
        payload["detail"] = (
            "canonical STATE/BOARD/LOG pass the structural gate and the "
            "canonical validator minted a CURRENT_PASS conformance receipt"
        )
    else:
        payload["reason"] = decision["reason"]
        payload["detail"] = detail
        if code == CONFORMANCE_UNAVAILABLE:
            payload["canonical_next_command"] = CONFORMANCE_REMEDIATION_COMMAND
        elif code == "CROSS_USER_RUNTIME_UNAVAILABLE":
            payload["canonical_next_command"] = None
            payload["repair_status"] = "ENGINEERING_REQUIRED"
            payload["diagnostic"] = code
            payload["terminal"] = False
        else:
            command = decision["remediation_command"]
            payload["canonical_next_command"] = command
            payload["repair_status"] = decision["repair_status"]
            payload["diagnostic"] = decision["diagnostic"]
            payload["terminal"] = command is None
            if decision.get("remediation_commands"):
                payload["remediation_commands"] = decision["remediation_commands"]
    _emit(payload, as_json)
    return 0 if healthy else 1


def _search(project_root: Path, args: list[str], as_json: bool) -> int:
    """Canonical bounded search transport (T-1320). STRICTLY READ-ONLY.

    This exists because mandatory work had two single points of failure: the
    host's ripgrep-backed Grep tool, and generic shell admission. When the host
    transport broke and the protocol state was invalid, the worker's `grep`
    fallback was correctly refused (`PROTOCOL_STATE_INVALID`) and search died
    exactly where a bound project needed it.

    The `saipen` surface is admitted by the guard as a canonical operation
    *even while protocol state is invalid*, so this verb is reachable in the
    state that broke search. It never shells out and never writes: the search
    primitive itself is pure `pathlib`/`re` (`saipen_engine/search.py`).
    """
    from saipen_engine import search as search_engine

    pattern: str | None = None
    scope: str | None = None
    include: str | None = None
    literal = False
    native_failed = False
    max_matches = search_engine.DEFAULT_MAX_MATCHES
    max_files = search_engine.DEFAULT_MAX_FILES
    error: str | None = None
    positional: list[str] = []

    rest = args[1:]
    i = 0
    while i < len(rest):
        token = rest[i]
        has_eq = "=" in token
        flag = token.split("=", 1)[0] if has_eq else token
        value = token.split("=", 1)[1] if has_eq else (rest[i + 1] if i + 1 < len(rest) else "")
        # Only a VALUE flag may consume the following token; a boolean flag
        # that swallowed its neighbour would silently demote the next argument
        # to a positional pattern (`--native-failed --hex <h>`).
        step = 1 if has_eq else 2

        if flag in ("--hex", "--scope-hex", "--include-hex"):
            decoded = _hex_decode(value)
            if decoded is None:
                error = f"{flag} takes an even-length hex-encoded UTF-8 value"
                break
            if flag == "--hex":
                pattern = decoded
            elif flag == "--scope-hex":
                scope = decoded
            else:
                include = decoded
            i += step
        elif flag == "--scope":
            if not value:
                error = "--scope takes a relative path"
                break
            scope = value
            i += step
        elif flag in ("--max-matches", "--max-files"):
            if not value.isdigit() or int(value) < 1:
                error = f"{flag} takes a positive integer"
                break
            if flag == "--max-matches":
                max_matches = int(value)
            else:
                max_files = int(value)
            i += step
        elif flag == "--literal":
            literal = True
            i += 1
        elif flag == "--native-failed":
            native_failed = True
            i += 1
        elif flag.startswith("--"):
            error = f"search does not accept {flag}"
            break
        else:
            positional.append(token)
            i += 1

    if error is None and pattern is None and positional:
        if len(positional) > 1:
            error = (
                "search takes ONE positional pattern; use --hex for text "
                "containing shell-syntax characters"
            )
        else:
            pattern = positional[0]
    if error is None and pattern is None:
        error = (
            "search needs a pattern: `saipen search <token>` for a plain "
            "token, or `saipen search --hex <hex-encoded-utf8>` for anything "
            "containing shell-syntax characters"
        )
    if error is not None:
        _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": error}, as_json)
        return 2

    if native_failed:
        # Session-scoped degradation memory: one proven-broken host transport
        # must not become fifty identical failing tool calls (T-1320 Q).
        search_engine.record_native_search(project_root, search_engine.DEGRADED)

    payload = search_engine.search(
        project_root,
        pattern or "",
        scope=scope,
        literal=literal,
        include=include,
        max_matches=max_matches,
        max_files=max_files,
    )
    # Runtime capability distinction (T-1320 P): host-transport health is
    # session/runtime diagnostic, never canonical project truth.
    payload["native_search"] = search_engine.native_search_state(project_root)
    if as_json or not payload.get("ok"):
        _emit(payload, as_json)
        return 0 if payload.get("ok") else 2
    # Bounded human view. The shared `_emit` renderer knows the canonical
    # singular keys only, and a search answer that prints NOTHING would be
    # indistinguishable from the host transport's own silent failure.
    print(
        f"engine: {payload['engine']}  status: {payload['status']}"
        f"  native: {payload['native_search']}"
    )
    print(f"root: {payload['root']}")
    print(f"scope: {payload['scope']}  query: {payload['query']}  mode: {payload['mode']}")
    summary = (
        f"matches: {payload['matches_returned']} "
        f"({payload['files_scanned']} file(s) scanned of {payload['files_considered']} considered)"
    )
    if payload["truncated"]:
        summary += "  TRUNCATED: " + ",".join(payload["truncation_reasons"])
    print(summary)
    for match in payload["matches"]:
        print(f"{match['path']}:{match['line']}: {match['excerpt']}")
    return 0


def _runtime(
    project_root: Path,
    as_json: bool,
    task_class: str | None = None,
    helper_reason: str | None = None,
    control_plane: bool = False,
) -> int:
    """Adaptive Runtime read-only identity/capability/strategy projection.

    Wave 1 supplies identity + capabilities; Wave 2 supplies the executable
    strategy decision for a declared work class.  Both are READ-ONLY: nothing
    here is written to STATE, BOARD, LOG, a cache, or a handover, and no
    provider/model identity is ever persisted into canonical Work truth.
    """
    from saipen_engine.runtime import (
        DEFAULT_TASK_CLASS,
        RuntimeInfoError,
        runtime_projection,
        strategy_projection,
    )

    try:
        projection = runtime_projection(
            _agent_for(project_root), explicit_path=_RUNTIME_INFO_OVERRIDE
        )
        strategy = strategy_projection(
            task_class=task_class or DEFAULT_TASK_CLASS,
            helper_reason=helper_reason,
            control_plane=control_plane,
            capabilities=projection["capabilities"],
        )
    except RuntimeInfoError as exc:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": str(exc),
            },
            as_json,
        )
        return 1

    _actor, actor_source = _start_actor(project_root)
    from saipen_engine import runtime_surface as _rs

    _engine_root = Path(__file__).resolve().parent.parent
    _engine_gen = _rs.runtime_generation_identity(_engine_root)
    try:
        _engine_ver = (_engine_root / "VERSION").read_text(encoding="utf-8-sig").strip() or None
    except OSError:
        _engine_ver = None
    payload = {
        "ok": True,
        "code": "RUNTIME",
        "runtime_root": str(_engine_root),
        "runtime_generation": _engine_gen,
        "protocol_version": _engine_ver,
        **projection,
        "actor_source": actor_source,
        "strategy": strategy,
    }
    if as_json:
        _emit(payload, True)
        return 0
    print("SAIPEN runtime (read-only)")
    seat_note = (
        " (inherited from STATE.agent; SAIPEN_AGENT unset)"
        if actor_source == "inherited"
        else f" ({actor_source})"
    )
    print(f"agent seat : {projection['agent']}{seat_note}")
    print(f"metadata   : {projection['runtime_info_source']}")
    for field in ("harness", "provider", "model", "variant", "effort"):
        print(f"{field:<10} : {projection[field] or 'UNKNOWN'}")
    print("capabilities:")
    for name, value in projection["capabilities"].items():
        rendered = "UNKNOWN" if value is None else str(value).lower()
        print(f"  {name:<28} {rendered}")
    print("strategy:")
    print(f"  task class : {strategy['task_class']}")
    print(f"  strategy   : {strategy['strategy']}")
    print(f"  why        : {strategy['why']}")
    print(
        f"  helpers    : max {strategy['helper_ceiling']} "
        f"(depth {strategy['max_subagent_depth']}, "
        f"enforcement {strategy['depth_enforcement']})"
    )
    print(
        f"  context    : {strategy['context_budget_class']} "
        f"({strategy['context_budget_bytes']} bytes, "
        f"child packet <= {strategy['child_packet_ceiling_bytes']})"
    )
    if strategy["unknown_capabilities"]:
        print(f"  unknown    : {', '.join(strategy['unknown_capabilities'])}")
    return 0


def _guard_event(project_root_opt: str | None, args: list[str], as_json: bool) -> int:
    """Structured host-event guard (SRC-030 Part 6), routed BEFORE project-root
    resolution: a host adapter invokes the guard from the SESSION cwd carried in
    the event, and that cwd may legitimately be a detached staging directory.
    The ordinary main gate would refuse such a process before the guard could
    ever speak. The event -- then the optional explicit root -- decides binding.
    """
    from saipen_engine import guard_events

    event_json = None
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--event-json" and i + 1 < len(args):
            event_json = args[i + 1]
            i += 2
        elif arg.startswith("--event-json="):
            event_json = arg.split("=", 1)[1]
            i += 1
        elif arg in ("--json", "--dry-run"):
            i += 1
        else:
            i += 1
    if event_json is None:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "guard event mode requires --event-json PATH|-|INLINE",
            },
            as_json,
        )
        return 2
    try:
        if event_json == "-":
            raw = sys.stdin.read()
        elif "\n" in event_json or event_json.lstrip().startswith("{"):
            raw = event_json
        else:
            raw = Path(event_json).read_text(encoding="utf-8", errors="replace")
        event = guard_events.load_event(raw)
    except (OSError, guard_events.EventError) as exc:
        # A malformed host event is fail-closed material for a blocking
        # adapter: the nonzero exit is the block signal.
        _emit(
            {
                "ok": False,
                "code": "GUARD_EVENT_INVALID",
                "admitted": False,
                "detail": str(exc),
            },
            as_json,
        )
        return 1
    def question_context(root: Path) -> dict:
        # The SAME status owner used by continuation, not a second work/WAIT
        # predicate in a host adapter. This callback runs only for a question
        # in a resolved project; ordinary diagnostics pay nothing for it.
        captured = StringIO()
        with redirect_stdout(captured):
            rc = _status(root, True)
        status = json.loads(captured.getvalue())
        context = {"status": status if rc == 0 else {"ok": False}}
        if rc == 0 and (status.get("automation") or {}).get("operator_action_due") is True:
            from saipen_engine import response_surface

            facts = response_surface.canonical_facts(root, status=status)
            context["operator_action"] = facts.get("operator_action")
            context["canonical_surface"] = response_surface.digest_from_facts(facts)
        return context

    admission_result = guard_events.evaluate_event(
        event, project_root_opt, question_context_provider=question_context,
    )
    _guard_event_probe(event, admission_result)
    _emit(admission_result, as_json)
    return 0 if admission_result.get("admitted") else 1


def _guard_event_probe(event: dict, result: dict) -> None:
    """Append one bounded line per judged event when a probe file is named.

    T-1384: the session identity the adapter carries has never been observed
    arriving, because nothing on the engine side ever wrote it down. A
    measurement that reads the adapter's SOURCE proves the field is sent, not
    that the host fills it -- and the difference is the whole question. This
    is the same shape as `SAIPEN_GUARD_STARTUP_PROBE`, per event instead of
    per process, and like it a probe failure never changes a verdict.
    """
    target = os.environ.get("SAIPEN_GUARD_EVENT_PROBE")
    if not target:
        return
    mapped = result.get("event") if isinstance(result.get("event"), dict) else {}
    line = json.dumps(
        {
            "tool_name": event.get("tool_name"),
            "session_id": mapped.get("session_id"),
            "actor": mapped.get("actor"),
            "action": mapped.get("action"),
            "code": result.get("code"),
            "admitted": result.get("admitted"),
        }
    )
    try:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        # Diagnostic only. A guard that fails to journal still judges.
        pass


def _guard(project_root: Path, args: list[str], as_json: bool) -> int:
    """Read-only admission guard (SRC-028 / T-1317).

    Legacy file-action form: `--file`/`--action`/`--agent` evaluate one
    proposed file action. The structured host-event contract lives in
    `_guard_event`, routed before project-root resolution.
    """
    from saipen_engine.admission import ADAPTER_REGISTRY, effective_strength, evaluate_admission

    target_path = None
    action = "write"
    agent = None
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--file" and i + 1 < len(args):
            target_path = args[i + 1]
            i += 2
        elif arg.startswith("--file="):
            target_path = arg.split("=", 1)[1]
            i += 1
        elif arg == "--action" and i + 1 < len(args):
            action = args[i + 1]
            i += 2
        elif arg.startswith("--action="):
            action = arg.split("=", 1)[1]
            i += 1
        elif arg == "--agent" and i + 1 < len(args):
            agent = args[i + 1]
            i += 2
        elif arg.startswith("--agent="):
            agent = arg.split("=", 1)[1]
            i += 1
        elif not arg.startswith("--") and target_path is None:
            target_path = arg
            i += 1
        else:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"unexpected argument for guard: {arg}",
                },
                as_json,
            )
            return 2

    # No target is the guard's diagnostic status projection, not a request to
    # mutate an unnamed file. Keep it usable while Work is BLOCKED/absent.
    if target_path is None and action == "write":
        action = "read"
    admission_result = evaluate_admission(
        project_root,
        target_path=target_path,
        action=action,
        agent=agent or _agent_for(project_root),
    )

    if target_path is None:
        # Status view: declared capability vs truthful effective enforcement
        # (SRC-030 Part 11). Never aspirational.
        admission_result["adapters"] = {
            name: {
                "declared": entry.get("declared_strength"),
                "effective": effective_strength(name)["effective"],
                "reason": effective_strength(name)["reason"],
                # T-1553 F: the FINAL-RESPONSE claim, reported separately from
                # tool-admission strength. Reading one number as the other is
                # exactly how "the response contract is fail-closed everywhere"
                # gets said about a host that can only be asked politely.
                "response_enforcement": entry.get("response_enforcement"),
                "response_hook": entry.get("response_hook"),
                # PROTOCOL-ADMISSION-01: each enforcement boundary is its own
                # claim. A host strong at the final message can be weak (or
                # unavailable) at admission, and one number must never stand in
                # for the others.
                "pre_output_interception": entry.get("pre_output_interception"),
                "stop_output_interception": entry.get("stop_output_interception"),
                "admission_enforcement": entry.get("admission_enforcement"),
                "style_enforcement": entry.get("style_enforcement"),
            }
            for name, entry in ADAPTER_REGISTRY.items()
        }

    _emit(admission_result, as_json)
    return 0 if admission_result.get("admitted", admission_result.get("ok")) else 1


# T-1319: the cold route must be NAMEABLE without the host's search layer.
# OpenCode's grep/glob run through a ripgrep-backed service, and every failure
# inside that service collapses into one generic string --
# `ripgrep execution failed` -- which the operator sees instead of the real
# defect. A host fault there may not be allowed to stop protocol startup, so
# the exact files the kernel reads are resolved here with pathlib alone.
#
# Bounded by construction: a fixed document-name list inside two known
# directories, plus a `phases/<phase>.md` probe. No directory walk, no
# drive/profile scan, no recursion into unrelated repositories.
_COLD_ROUTE_DOCS = (
    "STYLE.md",
    "BOOT.md",
    "INDEX.md",
    "COMMANDS.md",
    "OPS.md",
    "SOURCES.md",
    "EXECUTION.md",
    "MAINTENANCE.md",
    "CORE.md",
    "RUNTIME.md",
)


def _cold_route(project_root: Path, state: dict | None, state_text: str = "") -> dict:
    """Deterministic cold-route locator (T-1319). Read-only, never searches.

    Names the bound project, the protocol owner, and the exact documents the
    kernel reads, so a skill entry can open them by path rather than asking the
    host to search for them.

    `state` may be None: a MALFORMED checkpoint is precisely when the located
    route matters most (recovery is found from it), so the two fields the
    locator needs are read back from the bounded head of the raw STATE text
    instead of being surrendered to the parse failure. Still no search, still
    no walk -- two anchored regexes over a bounded prefix.
    """
    root = Path(project_root).resolve()
    fields = state or {}
    home_text = str(fields.get("saipen_home") or "").strip()
    phase = str(fields.get("phase") or "").strip()
    if (not home_text or not phase) and state_text:
        head = state_text[:4096]
        if not home_text:
            match = re.search(
                r'^saipen_home:\s*"?([^"\r\n]+?)"?\s*$', head, re.MULTILINE | re.IGNORECASE
            )
            home_text = match.group(1).strip() if match else ""
        if not phase:
            match = re.search(r'^phase:\s*"?([^"\r\n]+?)"?\s*$', head, re.MULTILINE | re.IGNORECASE)
            phase = match.group(1).strip() if match else ""
    home = Path(home_text).expanduser() if home_text else None
    runtime_source = None
    if home is not None:
        from saipen_engine import machine_runtime
        from saipen_engine.state import HOME_INACCESSIBLE, persisted_home_access

        status = persisted_home_access(home_text)[0]
        if status == HOME_INACCESSIBLE:
            # The recorded home is another user's install. The documents this
            # account can open are the machine runtime's, when it is the one
            # running (T-1647); the project's pointer is left as it is.
            machine = machine_runtime.executing()
            if machine is not None:
                home = Path(machine["home"])
                runtime_source = "MACHINE_RUNTIME"
        else:
            # T-2271: a recorded machine-runtime generation is the machine
            # runtime, and `persisted_home_access` already judges it as the
            # CURRENT generation (T-1743). The route projection must apply the
            # same redirect: an upgrade prunes the old directory, and the
            # literal pointer then resolved to no protocol at all -- the
            # operator saw a routed action with `protocol_dir: null`, no boot
            # document and no phase module, which is a dead-looking route.
            current = machine_runtime.current_generation_for(home_text)
            if current is not None and Path(current) != home:
                home = Path(current)
                runtime_source = "MACHINE_RUNTIME_CURRENT_GENERATION"
    protocol_dir = None
    if home is not None:
        try:
            from saipen_engine.paths import resolve_protocol_dir

            protocol_dir = resolve_protocol_dir(home)
        except (OSError, ValueError):
            protocol_dir = None
    documents: dict[str, str] = {}
    if protocol_dir is not None:
        for name in _COLD_ROUTE_DOCS:
            candidate = protocol_dir / name
            if candidate.is_file():
                documents[name] = str(candidate)
    phase_module = None
    if protocol_dir is not None and phase:
        candidate = protocol_dir / "phases" / f"{phase.lower()}.md"
        if candidate.is_file():
            phase_module = str(candidate)
    project_memory: dict[str, str] = {}
    for name in ("STATE.md", "BOARD.md", "LOG.md"):
        candidate = root / ".saipen" / name
        if candidate.is_file():
            project_memory[name] = str(candidate)
    located = {
        "project_root": str(root),
        "saipen_home": str(home) if home is not None else None,
        "protocol_dir": str(protocol_dir) if protocol_dir is not None else None,
        "phase": phase or None,
        "phase_module": phase_module,
        "boot": documents.get("BOOT.md"),
        "style": documents.get("STYLE.md"),
        "documents": documents,
        "project_memory": project_memory,
        # A false here is the contract: the cold route is nameable without the
        # host search layer, so a broken ripgrep cannot stop skill startup.
        "search_required": False,
    }
    if runtime_source:
        located["runtime_source"] = runtime_source
        located["recorded_saipen_home"] = home_text
    # T-1654: the project's own instruction file is the first thing the NEXT
    # cold agent reads. A SAIPEN block of another generation in it is named
    # here, on the command every session runs; absent when nothing is owed.
    from saipen_engine import project_block

    instructions = project_block.projection(root)
    if instructions.get("action"):
        located["instructions"] = instructions
    return located


def _malformed_route(state_text: str, board_text: str, state_error: str) -> dict:
    """The ROUTER's own verdict for a STATE it cannot read whole (CORE-002).

    A wrapper that intercepts the parse failure still owes the caller the same
    classification `route_next` computes: `action: "saipen recover"` plus the
    `state-malformed` reason. A refusal carrying no route is the self-loop
    `recover` exists to break -- the caller reads `action`, finds nothing to
    run, and stops. The verdict is read FROM the router through the same seam
    its callers use, rather than restated here, or it drifts the moment the
    router's wording moves.
    """
    from saipen_engine.router import route_next

    return route_next(state_text, board_text, _state_error=state_error)


def _status(project_root: Path, as_json: bool, view: str | None = None) -> int:
    from saipen_engine.runtime_surface import identity_session

    with identity_session():
        return _status_inner(project_root, as_json, view=view)


def _status_inner(project_root: Path, as_json: bool, view: str | None = None) -> int:
    state_path = _state_path(project_root)
    if not state_path.is_file():
        _emit({"ok": False, "code": "NOT_SAIPEN_PROJECT"}, as_json)
        return 3
    try:
        snap = snapshot.ProjectSnapshot.capture(project_root, lean=True)
    except (OSError, ValueError) as exc:
        _emit(
            {"ok": False, "code": "VALIDATION_FAILED", "detail": f"history-ownership: {exc}"},
            as_json,
        )
        return 1
    state_text = snap.state_text
    board_text = snap.board_text
    state, state_error = parse_state_or_error(state_text)
    if state_error:
        # CORE-002: the router owns this classification, so the refusal carries
        # its route -- not a local copy of "invalid, no action available".
        _refusal = _malformed_route(state_text, board_text, state_error)
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "action": _refusal.get("action"),
                "reason": _refusal.get("reason"),
                "detail": f"state-malformed: {state_error}",
                # A malformed checkpoint must not cost the caller its locator:
                # the route is how the recovery command and the protocol
                # documents are found WITHOUT the host search layer (T-1320 J).
                "cold_route": _cold_route(project_root, state, state_text),
            },
            as_json,
        )
        return 1
    board = parse_board(board_text)
    from saipen_engine.reconcile import checkpoint_ledger_diagnostic

    # T-1671: a lifecycle head no operation produced is not a status to
    # project. Reporting phase DONE and an idle route over a hand-written
    # completion is how the forgery became the project's truth; the refusal
    # carries the same route an invalid checkpoint does.
    from saipen_engine import lifecycle_authority as _lifecycle_authority

    _lifecycle = _lifecycle_authority.assess(project_root, state, board, snap.history_events)
    if _lifecycle["status"] == _lifecycle_authority.UNAUTHORIZED:
        diagnostic = checkpoint_ledger_diagnostic(
            project_root, {"ok": False, "code": _lifecycle_authority.CODE}
        )
        if diagnostic is not None:
            _emit(
                {**diagnostic, "cold_route": _cold_route(project_root, state, state_text)}, as_json
            )
            return 1
        _emit(
            {
                "ok": False,
                "code": _lifecycle_authority.CODE,
                "action": "saipen recover",
                "reason": _lifecycle_authority.CLASS,
                "detail": _lifecycle_authority.refusal_detail(_lifecycle),
                "lifecycle_authority": {
                    "floor": _lifecycle["floor"],
                    "head": _lifecycle["head"][:16],
                    "findings": [
                        {key: value for key, value in finding.items() if key != "detail"}
                        for finding in _lifecycle["findings"]
                    ],
                },
                "cold_route": _cold_route(project_root, state, state_text),
            },
            as_json,
        )
        return 1
    doing = [t for t in board["tickets"].values() if t["section"] == "## DOING"]
    todo = [t for t in board["tickets"].values() if t["section"] == "## TODO"]
    done_tickets = [t for t in board["tickets"].values() if t["section"] == "## DONE"]
    blocked_tickets = [t for t in board["tickets"].values() if t["section"] == "## BLOCKED"]

    top_workable = None
    runnable_work: int | None = 0
    resolved_agent = (
        _AGENT_OVERRIDE if _AGENT_OVERRIDE is not None else (state.get("agent") or AGENT)
    )
    if not board["errors"]:
        eligible = 0
        for ticket in todo:
            if ticket_is_workable(ticket, board["tickets"], agent=resolved_agent):
                eligible += 1
                if top_workable is None:
                    top_workable = ticket["id"]
        runnable_work = eligible
    else:
        # A malformed board proves nothing about eligibility; readiness keeps
        # its own fallback and names the approximation.
        runnable_work = None
    # T-1014: ONE recovery-manifest traversal serves pending/conflicts and
    # the structured corrupt records. T-2279: corrupt records no longer
    # refuse the whole status -- blinding the agent's primary observation
    # surface is exactly the untracked-work failure mode the fail-closed
    # gate exists to prevent. The gate for new mutations lives in
    # `journal.recovery_preflight`; status renders the facts and names the
    # read-only inspection command instead.
    pending, conflicts, _corrupt = _scan_full(project_root)
    _corrupt_ids = [rec["op_id"] for rec in _corrupt]
    from saipen_engine.router import (
        audit_inbox_projection,
        future_gate_projection,
        pending_append_projection,
        queued_source_projection,
        route_next,
        routing_failure_code,
    )

    # Audit VI §5 / PERF-001: capture ONE command-scoped SourceIdentity for this
    # read-only status projection and thread it into routing, conformance,
    # convergence and automation (never process-global cached).
    _source_identity = None
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from freshness import compute_source_identity as _csi_auto

        _source_identity = _csi_auto(project_root)
    except Exception:
        _source_identity = None

    # P0#4: the freshly negotiated current-session capability gates routing --
    # a read-only session routes RESTATE_AND_STOP, never a mutating action.
    # T-1006: routing judges claim truth against the canonical acting seat.
    routed = route_next(
        state_text,
        board_text,
        pending,
        conflicts,
        current_capability=_negotiate_capability(project_root),
        current_agent=resolved_agent,
        snap=snap,
        audit_inbox=audit_inbox_projection(project_root),
        queued_source=queued_source_projection(project_root),
        pending_append=pending_append_projection(project_root),
        future_gate=future_gate_projection(project_root, board_text),
        project_root=project_root,
        corrupt_ops=_corrupt_ids,
        source_identity=_source_identity,
    )
    # SRC-085 M3: `computed_next_action`, `computed_reason` and the automation
    # block must classify the SAME gated route every other surface executes --
    # otherwise status advertises an idle continuation the continuation path
    # provably refuses. One owner: `router.gate_route`.
    from saipen_engine.router import gate_route

    _status_gated = gate_route(
        project_root, routed, agent=resolved_agent, source_identity=_source_identity
    )
    if _status_gated is not None:
        routed = _status_gated
    # T-1751: a reconcile decision the continuation refuses on is the
    # operator's, so it is listed where every human wait is listed.
    _reconcile_wait = (
        routed.get("operator_action") if routed.get("reason") == "reconcile-decision" else None
    )
    diagnostic = checkpoint_ledger_diagnostic(project_root, routed)
    if diagnostic is not None:
        _emit({**diagnostic, "cold_route": _cold_route(project_root, state, state_text)}, as_json)
        return 1
    if not routed.get("ok") and routing_failure_code(routed) == "VALIDATION_FAILED":
        # A malformed/binding failure must NOT project a healthy surface from
        # corrupt input (T-1003): status fails closed with the router's
        # diagnostics while the recovery flags stay truthful.
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "action": routed.get("action"),
                "reason": routed.get("reason"),
                "detail": routed.get("detail", ""),
                "board_errors": board["errors"],
                "recovery_pending": bool(pending),
                "recovery_conflict": bool(conflicts),
                "conflict_ops": conflicts,
                "pending_ops": pending,
            },
            as_json,
        )
        return 1

    # T-1429: operator due-time gates, visible as MACHINE side state on every
    # status projection -- differing from `parked_work` (which lists BLOCKED
    # tickets) by carrying the canonical due instant and the DEFERRED_OPERATOR
    # / DUE_OPERATOR_ACTION classification computed against the live clock.
    from saipen_engine.board import deferred_operator_class, operator_gates

    _operator_gates = operator_gates(board["tickets"])
    waiting_on_you: list[str] = []
    next_act = state.get("next_action") or ""
    if next_act.startswith("WAIT:"):
        waiting_on_you.append(next_act)
    if _reconcile_wait:
        waiting_on_you.append(f"{routed.get('code')}: {_reconcile_wait}")
    for bt in blocked_tickets:
        # Human waits live in the parsed BOARD field map (`fields`), never at
        # the ticket-record level -- `ticket["fields"]["blocker"]` is the
        # canonical home of `| blocker:` (T-1003 hostile findings).
        b_text = bt.get("fields", {}).get("blocker") or ""
        # T-1429: ONE owner decides "does a human own this". The third local
        # copy of the vocabulary lived here and listed only the two WAIT_USER
        # classes, so a genuine BLOCKED_EXTERNAL operator gate never reached
        # `Waiting on you` -- the same hole the recovery package had, pointing
        # the other way: that one over-reported, this one hid real work.
        if deferred_operator_class(b_text) is not None:
            waiting_on_you.append(f"{bt['id']}: {b_text}")

    # A standing ingress obligation is operator-owned: only the human holds the
    # original bytes, or the authority to say the request itself changed. It
    # used to be visible ONLY inside the refusal that enforced it, so a session
    # that hit it had nothing to read and nothing to tell the operator.
    from saipen_engine.pending_ingress import obligation as _ingress_obligation

    _owed = _ingress_obligation(project_root)
    if _owed.get("owed"):
        waiting_on_you.append(
            f"{_owed['code']}: this project owes its last refused ingress"
            + (
                f" ({_owed.get('bytes')} bytes, sha256 {_owed.get('digest')})"
                if _owed.get("digest")
                else ""
            )
            + f" -- carry the ORIGINAL bytes with `{_owed['canonical_next_command']}`,"
            + f" or supersede it with `{_owed['supersede_command']}`"
        )

    # T-1014: the parsed events come from the SAME one-pass ProjectSnapshot
    # that supplied log_hash/log_tail/head -- status never reopens the complete
    # LOG history for evidence after capturing the snapshot once.
    # T-1021: ONE backward pass over the shared history computes the verdict
    # for every DONE ticket (was one independent reverse scan per ticket).
    from saipen_engine.log import bulk_verification_evidence

    history_events = snap.history_events
    # DONE proof: a successful RUN event ASSOCIATED WITH THE TICKET.
    claimed_but_unproven: list[str] = []
    verdicts = bulk_verification_evidence(history_events, [dt["id"] for dt in done_tickets])
    for dt in done_tickets:
        if not verdicts[dt["id"]][0]:
            claimed_but_unproven.append(dt["id"])

    # Second-wave P2: parse ONLY the canonical terminal result of the validator
    # RUN (`-> PASS` / `-> FAIL` as an exact result token). A substring test
    # would promote free event text like `NOT PASS`, `BYPASS`, `PASSING` or
    # mixed failure prose to a conformance PASS although no exact successful
    # result was recorded. Noncanonical text stays UNKNOWN and is never
    # promoted to PASS.
    #
    # T-1243: the selector also has to be narrow. Naming the validator is not
    # running it -- a checkpoint that discusses `validate.py:3871` is prose
    # about the file, and treating it as the newest validator record let it
    # shadow the last real run and report UNKNOWN. So the search takes the
    # newest RUN that both names the validator AND carries a decidable result;
    # a record with no result token contributes no gate information and must
    # not hide one that does. When nothing decidable exists, the gate is
    # UNKNOWN and says so, dated by the newest naming record.
    conformance = _project_conformance(history_events)

    staleness: str | None = None
    updated_str = state.get("updated")
    if updated_str:
        import datetime

        try:
            clean_ts = updated_str.replace("Z", "+00:00")
            dt_updated = datetime.datetime.fromisoformat(clean_ts)
            dt_now = datetime.datetime.now(datetime.timezone.utc)
            delta = dt_now - dt_updated
            total_seconds = int(delta.total_seconds())
            if total_seconds >= 3600:
                hours = total_seconds // 3600
                days = hours // 24
                staleness = f"{days}d ago" if days > 0 else f"{hours}h ago"
        except (ValueError, TypeError):
            pass

    payload = {
        "ok": True,
        "project_identity": snap.project_identity,
        "protocol_version": _protocol_version(),
        "phase": state.get("phase"),
        "task": state.get("task"),
        "next_action": state.get("next_action"),
        "computed_next_action": routed.get("action"),
        "computed_reason": routed.get("reason"),
        "blocker": state.get("blocker"),
        "execution_intent": state.get("execution_intent"),
        **{key: state[key] for key in (
            "continuation_authority", "authority_source", "authority_until", "safety_valve_mode"
        ) if key in state},
        "claimed_ticket": doing[0]["id"] if doing else None,
        "top_workable_ticket": top_workable,
        "log_tail_event": snap.log_tail,
        "head": snap.head,
        "board_errors": board["errors"],
        "recovery_pending": bool(pending),
        "recovery_conflict": bool(conflicts),
        "recovery_corrupt": bool(_corrupt),
        "pending_ops": pending,
        "conflict_ops": conflicts,
        "corrupt_ops": _corrupt,
    }
    # T-2330 / SRC-490 R001-R002: status answers the same machine question
    # `continue` answers -- should the model run now, and if not, what is it
    # awaiting. The route it already computed is the subject; this block never
    # re-routes and never mutates.
    try:
        from saipen_engine import continuation as _continuation
        from saipen_engine.inflight import lane as _inflight_lane

        payload["continuation"] = _continuation.project(
            state,
            routed,
            subject=None,
            lane=_inflight_lane(project_root),
            recovery_pending=bool(pending),
            recovery_conflict=bool(conflicts),
            project_ref=snap.project_identity,
        )
    except Exception:  # a projection never breaks status
        payload["continuation"] = None
    if _corrupt:
        # T-2279: status stays the agent's truthful eyes under corrupt
        # evidence. The banner states the scope of the block (new canonical
        # writes), the working inspection command and the operator decision,
        # so no agent ever reads the state as "the protocol is blocked".
        payload["corrupt_inspect_command"] = f"saipen recover inspect {_corrupt_ids[0]}"
    if not board["errors"]:
        from saipen_engine.board import project_blockers

        payload["blocker_projection"] = project_blockers(board["tickets"])
    # T-2227: access is a fact every identity can check about itself. Reported
    # only when it is NOT clean, so a healthy status keeps its exact shape.
    try:
        from saipen_engine import project_access

        _access = project_access.diagnose(project_root)
        if not _access.get("ok") or _access.get("missing"):
            payload["access"] = _access
    except Exception:  # a diagnosis never fails status
        pass
    if state.get("phase") == "CLEAN":
        payload["clean_execution"] = "PENDING"
    elif state.get("phase") == "DONE" and state.get("transition_from") == "CLEAN":
        completed = False
        # A DONE status can accumulate later checkpoints. Bind the completion
        # marker to the latest CLEAN entry, not to an arbitrary tail length or
        # a marker from an older CLEAN attempt.
        for event in reversed(snap.history_events):
            if event.get("taxonomy") != "RUN":
                continue
            event_text = str(event.get("text") or "")
            if event_text == "transition to CLEAN":
                break
            if event_text.startswith("clean -> done @"):
                completed = True
        payload["clean_execution"] = "COMPLETED" if completed else "UNPROVEN"
    from saipen_engine.goal_authority import describe as describe_goal_authority

    payload["goal_authority"] = describe_goal_authority(
        project_root, state, history_events=snap.history_events
    )
    # Restore Milestones are a separate, optional authority domain.  Status
    # reads bounded metadata only; full payload integrity belongs to create,
    # undo and validate, never the common `sss` hot path.
    from saipen_engine.controls import milestone_status

    payload["milestone"] = milestone_status(project_root)
    # SAIHANDOFF 30.11.26: operational truth keeps historical completeness
    # SEPARATE. An accepted retired boundary never reads as a complete
    # history, and an incomplete history never reads as a broken project.
    # SAIHANDOFF VI F06: the capture ALREADY holds the history snapshot, so
    # the layered truth is derived from CURRENT observed facts -- never from
    # the acceptance records alone, and with no second scan.
    try:
        from saipen_engine.history_retention import status as _history_status

        current_errors: list[str] | None = None
        if snap.history is not None:
            from saipen_engine.log import snapshot_contract_errors

            current_errors = snapshot_contract_errors(snap.history)
        payload["history"] = _history_status(project_root, errors=current_errors)
    except Exception:  # a diagnosis never fails status
        payload["history"] = {"history_status": "UNKNOWN", "history_complete": None}
    # T-1319: name the cold route deterministically so skill startup never has
    # to ask the host search layer where the protocol documents are.
    payload["cold_route"] = _cold_route(project_root, state, state_text)

    # T-1249: an agent that boots an INSTALLED copy of the protocol has no way
    # to know how old it is -- the digest needs the clone to compare against,
    # and a consumer machine may not have one. The install time and source head
    # stand on their own, so a copy last refreshed days ago says so here rather
    # than quietly answering from a protocol that has since moved. That was the
    # real incident: an agent read a pre-W4 CORE.md hunting a shortcut table
    # that had been relocated, and nothing told it the copy was behind.
    try:
        from saipen_engine.paths import resolve_protocol_dir

        _home = Path(state.get("saipen_home") or "").expanduser()
        _protocol_dir = resolve_protocol_dir(_home)
        # Flattened skill layout stamps protocol_dir itself; a source tree
        # stamps the repository root one level above it.
        _stamp_path = _protocol_dir / ".saipen_injected"
        if not _stamp_path.is_file():
            _stamp_path = _protocol_dir.parent / ".saipen_injected"
        if _stamp_path.is_file():
            _raw = _stamp_path.read_text(encoding="utf-8-sig").strip()
            _record = json.loads(_raw) if _raw.startswith("{") else {"digest": _raw}
            if isinstance(_record, dict) and _record.get("digest"):
                _copy = {
                    "digest": _record.get("digest"),
                    "installed_at": _record.get("installed_at"),
                    "source_head": _record.get("source_head"),
                }
                _when = _record.get("installed_at")
                if _when:
                    import datetime as _dt

                    try:
                        _age = _dt.datetime.now(_dt.timezone.utc) - _dt.datetime.fromisoformat(
                            _when.replace("Z", "+00:00")
                        )
                        _hours = int(_age.total_seconds() // 3600)
                        _copy["age_hours"] = _hours
                        # The scheduled injector runs every 15 minutes, so a
                        # copy older than a day means it is not running here.
                        _copy["refresh_running"] = _hours < 24
                    except (ValueError, TypeError):
                        _copy["age_hours"] = None
                payload["protocol_copy"] = _copy
    except Exception:
        # A missing or unreadable stamp is the ordinary case on a source-tree
        # install and must never fail a read-only projection.
        pass

    # T-1234: the operator surface names the inbox in counts, never in prose
    # from an audit body. An absent `audit/` renders nothing at all -- a
    # project with no inbox should not grow a permanent empty section.
    _status_inbox = None
    try:
        from saipen_engine.audit_inbox import status as audit_inbox_status

        _inbox = audit_inbox_status(project_root)
        _status_inbox = _inbox
        _summary = {
            "pending": len(_inbox.get("pending") or []),
            "active_layer": next(
                (
                    item["layer"]
                    for item in _inbox.get("pending") or []
                    if item["state"] == "ACTIVE"
                ),
                None,
            ),
            "bound_receipt": next(
                (
                    item["receipt"]
                    for item in _inbox.get("pending") or []
                    if item["state"] == "ACTIVE"
                ),
                None,
            ),
            "bound_work": next(
                (item["work"] for item in _inbox.get("pending") or [] if item["state"] == "ACTIVE"),
                None,
            ),
            "closed_pending_delete": len(_inbox.get("closed_pending_delete") or []),
            "invalid": len(_inbox.get("invalid") or []),
            "residue": _inbox.get("residue_count", 0),
            "clean": _inbox.get("clean"),
            "last_allocated_id": _inbox.get("last_allocated_id"),
            # SRC-025:R009: an UNSAFE/UNREADABLE inbox is a transport failure
            # and must be visible even with zero discoverable layers, instead
            # of the whole section disappearing and the inbox reading idle.
            "inbox_state": _inbox.get("inbox_state"),
            "error_state": None if _inbox.get("ok") else _inbox.get("code"),
        }
        if (
            _summary["pending"]
            or _summary["residue"]
            or _summary["last_allocated_id"] is not None
            or _summary["error_state"]
        ):
            payload["audit_inbox"] = _summary
    except Exception as exc:
        # The inbox is transport, not terminal truth: a projection failure is
        # reported as a condition, never allowed to hide behind a green status.
        payload["audit_inbox"] = {"error": f"{type(exc).__name__}: {exc}"}
        _status_inbox = None

    # T-1862/SRC-294: the DIMENSIONS THAT OUTLIVE THE EXECUTION PHASE.
    # `phase` above is the lifecycle verdict for the last execution ticket and
    # keeps exactly its original meaning. It is not, and never was, a project
    # completeness claim: a project can be DONE with an unconsumed audit layer
    # and non-terminal source clauses, and until this projection existed no
    # field could say so. Every input is a fact this command already holds plus
    # two read-only aggregates; it writes nothing and grants nothing.
    from saipen_engine import intake as _intake
    from saipen_engine import readiness as _readiness

    _readiness_error = None
    try:
        try:
            _index = _intake._read_index(project_root)
        except (OSError, ValueError):
            # Unreadable is not empty. `None` reaches the derivation as
            # receipts_known: False so the status refuses to claim acceptance;
            # an empty list would read as "no obligation outstanding".
            _index = None
        if _index is None:
            _receipts = None
            _tombstones = {}
        else:
            _active = sorted((_index.get("active") or {}))
            _receipts = []
            for _rid in _active:
                try:
                    _summary = _intake.coverage_summary(project_root, _rid)
                except (OSError, ValueError) as exc:
                    # A malformed ledger is INTEGRITY, never zero coverage:
                    # counting it as nothing outstanding is the false-
                    # completion defect.
                    raise ValueError(f"coverage {_rid}: {type(exc).__name__}") from exc
                _receipts.append(
                    {
                        "receipt": _rid,
                        "requirements": _summary["requirements"],
                        "unresolved": len(_summary["unresolved"]),
                    }
                )
            _tombstones = _index.get("tombstones") or {}
        try:
            _orphans = _intake.recover_orphans(project_root)
        except (OSError, ValueError):
            _orphans = None
        payload["readiness"] = _readiness.derive(
            state=state,
            tickets=board["tickets"],
            top_workable=top_workable,
            runnable_work=runnable_work,
            inbox=_status_inbox,
            receipts=_receipts,
            tombstones=_tombstones,
            orphans=_orphans,
            goal_authority=payload.get("goal_authority"),
        )
    except Exception as exc:
        _readiness_error = f"{type(exc).__name__}: {exc}"
        # A readiness fault may never hide behind a green status, and it may
        # never be reported as acceptance either.
        payload["readiness"] = {
            "schema_version": _readiness.SCHEMA_VERSION,
            "rule_id": _readiness.RULE_ID,
            "status": "UNKNOWN",
            "headline": "readiness projection unavailable",
            "accepted": False,
            "ready": False,
            "reasons": [f"readiness derivation failed: {_readiness_error}"],
            "execution": {
                "phase": state.get("phase"),
                "task": state.get("task"),
                "terminal_phase": str(state.get("phase") or "").upper() in ("DONE", "SHIP"),
            },
            "grants_authority": False,
            "authority_unchanged": True,
        }

    # T-1271: whether an installed agent home runs current SAIPEN was
    # answerable only by opening a log under LOCALAPPDATA. The stamps and the
    # runner's log already held the answer; nothing surfaced it here. This
    # reads both and writes nothing -- it never stamps, never injects and
    # never triggers a run.
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from autoinject import (
            distribution_line,
            distribution_report,
            has_installed_targets,
        )

        # PERF-004: `distribution_report` opens with a full runtime-generation
        # hash, and this projection throws the whole report away when nothing is
        # installed. Ask the registry first -- one `is_dir()` sweep instead of
        # a full-home walk whose only product was a discarded dict.
        _dist = distribution_report() if has_installed_targets() else None
        if _dist and _dist["installed"]:
            _last_run = _dist.get("last_run")
            if _last_run is not None:
                _last_run = {**_last_run, "dirty": _last_run["dirty"][:5]}
            payload["distribution"] = {
                "installed": _dist["installed"],
                "stale": _dist["stale"],
                "unknown": _dist["unknown"],
                "fresh": _dist["fresh"],
                "source_head": _dist["source_head"],
                "newest_installed_head": _dist["newest_installed_head"],
                # T-1371: provenance, not the current verdict. The newest
                # scheduled run may have skipped on a dirty surface; that is
                # history, and `fresh` above is decided by current bytes only.
                "last_run": _last_run,
                # T-1454: the CURRENT blocking condition and the exact command
                # that clears it. Without it a stale home reads as bad luck,
                # and the repairs that cannot reach it read as missing.
                "blocker": _dist.get("blocker"),
                # T-1613: what the publisher holds (`published_head`) and what
                # has not caught up with it (`pending_consumers`) are two
                # facts, and the operator sentence above says both. A pending
                # consumer is retried by the scheduler and never asks for a
                # human, so `requires_human` is reported, not inferred.
                "published_head": _dist.get("published_head"),
                "publication": _dist.get("publication"),
                "consumer_convergence": _dist.get("consumer_convergence"),
                "pending_consumers": _dist.get("pending_consumers"),
                "consumers_converged": _dist.get("consumers_converged"),
                "requires_human": _dist.get("requires_human"),
                "summary": distribution_line(_dist),
            }
    except Exception as exc:
        # Distribution is an observation, not terminal truth: a projection
        # failure is reported as a condition, never allowed to hide behind a
        # green status.
        payload["distribution"] = {"error": f"{type(exc).__name__}: {exc}"}

    parked = _parked_work(board["tickets"], state)
    if parked:
        payload["parked_work"] = parked
    if _operator_gates:
        payload["operator_gates"] = _operator_gates
    if waiting_on_you:
        payload["waiting_on_you"] = waiting_on_you
    if _owed.get("owed"):
        # The machine-readable half: digest, byte count, preview, how long it
        # still stands, and both discharge routes. Discoverable WITHOUT
        # attempting the ingress it would refuse.
        payload["pending_ingress"] = _owed
    # SRC-104 / T-1461: an operational append is mission state, so status shows
    # it -- latest append, active/superseded requirements, anything received
    # but not yet projected, the Work it touched and the exact next action --
    # instead of burying it in LOG. Read-only; a broken ledger is reported,
    # never fatal to status.
    try:
        from saipen_engine.source_append import append_status as _append_status

        _append_missions = _append_status(project_root).get("missions") or []
    except Exception as _append_exc:  # status must survive metadata faults
        payload["appends_error"] = f"{type(_append_exc).__name__}: {_append_exc}"
    else:
        if _append_missions:
            payload["appends"] = _append_missions
    if claimed_but_unproven:
        payload["claimed_but_unproven"] = claimed_but_unproven
    if conformance is not None:
        # audit/18.md IMP-003: this is history, not a verdict. Under the bare
        # name `conformance` it read as a second, PASS-labelled authority next
        # to `conformance_status`, and a consumer keying on the short name got
        # the opposite answer. History is only addressable as history.
        payload["conformance_history"] = conformance
    if staleness is not None:
        payload["staleness"] = staleness

    # PERF-001: reuse the command-scoped `_source_identity` captured once above
    # (right after the checkpoint snapshot) across conformance, convergence and
    # automation so every projection in this invocation observes the same tree.

    # §8 Conformance Closure: the authoritative current-conformance status,
    # derived from the canonical validator receipt, not from prose in the LOG.
    # `conformance_history` (above) is the legacy history-derived hint; this is
    # the load-bearing truth that gates terminal/crew closure. T-1412: it is read
    # through the shared decision owner, the SAME projection `saipen validate`
    # and the router consume.
    try:
        from saipen_engine.conformance import conformance_decision

        # SRC-085 M3: the machine-readable conformance disposition travels with
        # the authoritative status block, so a consumer never has to decide by
        # prose whether CURRENT_FAIL may coexist with a continuation route.
        _conf_decision = conformance_decision(
            project_root, gate="core", source_identity=_source_identity
        )
        payload["conformance_status"] = {
            **_conf_decision["status_block"],
            "disposition": _conf_decision["disposition"],
            "remediation_command": _conf_decision["remediation_command"],
            "repair_status": _conf_decision["repair_status"],
            "diagnostic": _conf_decision["diagnostic"],
        }
    except Exception as exc:
        # Conformance is load-bearing terminal truth.  A projection may never
        # report ok:true while silently omitting it because evidence decoding
        # failed unexpectedly.
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": f"conformance-status: {type(exc).__name__}: {exc}",
            },
            as_json,
        )
        return 1

    # Historical drift is an observation, never a project-wide admission brake.
    from saipen_engine.closed_contracts import inspect as inspect_contracts

    payload["closed_contracts"] = inspect_contracts(project_root, limit=5)
    payload["closed_contracts"].pop("duration_ms", None)

    # T-1734: source-drift advisory. A DONE Work's closure can cite verified
    # bytes; a later tree change drifts away from them silently. Read-only
    # observation only -- it is never a gate, so a projection fault reports a
    # condition and never hides behind a green status.
    try:
        from saipen_engine.source_binding import advisory as _source_binding

        # T-2089: the snapshot already parsed the complete history once; the
        # advisory reuses those events instead of walking the ledger again.
        _done_ids = [
            tid for tid, t in board["tickets"].items() if t.get("section") == "## DONE"
        ]
        _drift = _source_binding(project_root, events=history_events, done_ids=_done_ids)
    except Exception as exc:
        payload["source_drift_error"] = f"{type(exc).__name__}: {exc}"
    else:
        if _drift:
            payload["source_drift"] = _drift

    # SRC-501 F5: surface unclaimed dirty paths in the workspace and direct
    # nested Git product repos during `saipen status`, rather than waiting
    # until SHIP attribution discovers work done outside SAIPEN.
    try:
        from saipen_engine.convergence import unclaimed_dirty_paths as _unclaimed_dirty

        _unclaimed = _unclaimed_dirty(project_root)
    except Exception:
        _unclaimed = []
    if _unclaimed:
        payload["unclaimed_dirty_paths"] = _unclaimed

    # SRC-021 R2: the read-only Run-to-Closure automation block. Classified
    # from the SAME evidence this projection already holds (parsed state and
    # board, the route verdict, history events, the audit inbox status), so
    # it can never contradict the fields beside it. R3: its next_command is
    # machine authority, never the human-printed marker or any prose.
    try:
        from saipen_engine.automation import automation_block, failed_automation_block
        from saipen_engine.audit_inbox import status as _audit_inbox_status

        try:
            _audit_status = (
                _status_inbox if _status_inbox is not None else _audit_inbox_status(project_root)
            )
        except Exception:
            _audit_status = None
        try:
            from saipen_engine.convergence import convergence_verdict

            _convergence = convergence_verdict(project_root, source_id=_source_identity).as_dict()
        except Exception:
            _convergence = None
        payload["automation"] = automation_block(
            project_root,
            state=state,
            board=board,
            routed=routed,
            history_events=history_events,
            audit_status=_audit_status,
            convergence=_convergence,
            source_identity=_source_identity,
            agent=resolved_agent,
        )
    except Exception as exc:
        # R3 fail-closed: a projection that cannot be assembled is INVALID,
        # never a healthy-looking block or a missing field.
        payload["automation"] = failed_automation_block(
            "automation-projection-failed", f"{type(exc).__name__}: {exc}"
        )

    # T-1576: the derived conditional efficiency KPI of the ticket in focus --
    # the active Work, else the last one finished. Assembled LAST from the
    # history already read, so nothing above can depend on it; a fault only
    # withholds it. JSON only: the text status prints no KPI line.
    from saipen_engine.efficiency import MACHINE_NAME as _kpi_name
    from saipen_engine.efficiency import kpi_for_ticket as _kpi_for_ticket

    try:
        _kpi_ticket = str(state.get("task") or "").strip()
        if not re.fullmatch(r"T-\d+", _kpi_ticket):
            _kpi_ticket = next(
                (
                    ev.get("ticket")
                    for ev in reversed(history_events or [])
                    if ev.get("ticket")
                    and str(ev.get("text", "")).startswith("ticket finished via SAIOPS")
                ),
                None,
            )
        payload[_kpi_name] = _kpi_for_ticket(
            list(history_events or []),
            _kpi_ticket,
            validation=(payload.get("conformance_status") or {}).get("status"),
        )
    except Exception as exc:
        payload[_kpi_name] = {
            "percent": None,
            "confidence": "UNKNOWN",
            "withheld": f"kpi derivation failed: {type(exc).__name__}",
        }

    # T-2089: `--view agent` renders the SAME computed payload through the
    # bounded envelope AFTER every gate above has run -- no projection,
    # authority or evidence step is skipped on the agent route.
    if view == "agent":
        _emit(_agent_view_payload(payload), as_json)
        return 0
    _emit(payload, as_json)
    return 0


def _agent_view_payload(payload: dict) -> dict:
    """T-2089 / night-4: the bounded envelope a model turn routes on.

    The full projection stays the only authority-bearing rendering; this view
    is computed AFTER every canonical gate has run, from the same payload --
    no gate is skipped, no verdict re-derived. The envelope is built as a
    fresh bounded structure, never a deep copy of the input:

    * no whole-value serialization of megabyte strings -- every string is
      streamed in bounded chunks, so projection cost stays proportional to
      the OUTPUT budget, not the input size;
    * no truncated-JSON round-trips -- a long root ID can never raise;
    * a hard global UTF-8 budget: keys are charged their exact serialized
      bytes against one shared pool, so nested megabyte values inside
      `distribution`, `convergence`, `receipt` extras or blocker ids cannot
      bypass the bound while `truncated` stays false;
    * authority-critical string fields (`next_action`, `code`, verdicts)
      stay PLAIN strings under any input -- an over-budget one keeps its str
      type as a prefix and logs the dropped-tail digest in
      `authority_text_truncation`, never becoming a marker dict a downstream
      consumer could mistake for an executable value;
    * every cap is explicit: exact total counts, an unambiguous
      length-framed sha256 of the dropped content (newline joins cannot
      collide two different element splits), and the full view named as the
      detail route -- capped content is addressable, never silently gone.
    """

    import hashlib

    view: dict = {
        "view": "agent",
        "detail_ref": "saipen status --json",
    }
    keep = (
        "ok",
        "code",
        "project_identity",
        "protocol_version",
        "phase",
        "task",
        "next_action",
        "computed_next_action",
        "computed_reason",
        "blocker",
        "execution_intent",
        "continuation_authority",
        "authority_source",
        "authority_until",
        "safety_valve_mode",
        "claimed_ticket",
        "top_workable_ticket",
        "log_tail_event",
        "head",
        "board_errors",
        "recovery_pending",
        "recovery_conflict",
        "recovery_corrupt",
        "pending_ops",
        "conflict_ops",
        "corrupt_ops",
        "corrupt_inspect_command",
        "milestone",
        "conformance_status",
        "conformance_history",
        "claimed_but_unproven",
        "staleness",
        "clean_execution",
        "goal_authority",
        "cold_route",
        "protocol_copy",
        "audit_inbox",
        "readiness",
        "operator_gates",
        "waiting_on_you",
        "pending_ingress",
        "appends",
        "appends_error",
        "closed_contracts",
        "source_drift",
        "source_drift_error",
        "convergence",
        "distribution",
        "automation",
        "telegrams",
    )
    # These fields carry the decision a downstream consumer executes. They
    # must stay plain strings even when adversarial input forces a cut.
    plain_string_keys = frozenset({
        "code",
        "project_identity",
        "protocol_version",
        "phase",
        "task",
        "next_action",
        "computed_next_action",
        "computed_reason",
        "blocker",
        "execution_intent",
        "continuation_authority",
        "authority_source",
        "authority_until",
        "safety_valve_mode",
        "claimed_ticket",
        "top_workable_ticket",
        "log_tail_event",
        "head",
        "milestone",
        "staleness",
        "appends_error",
        "source_drift_error",
    })

    CHUNK = 32768
    AUTHORITY_TEXT_BYTES = 512
    DIAGNOSTIC_KEY_BYTES = 8192
    ROOTS_BUDGET = 1024
    HARD_BUDGET_BYTES = 32 * 1024
    ENVELOPE_RESERVE = 3072
    GROUPS_CAP = 10240
    DIGEST_ITEM_CHAR_CAP = 65536
    DIGEST_MAX_ITEMS = 64
    DEPTH_LIMIT = 6
    _cause_reserve = 96

    def max_rows_cap(src_groups) -> int:
        # 16 full rows by default; the row loop's byte charging decides
        # the REAL stop, this only restores the historical row ceiling.
        return 16

    remaining = HARD_BUDGET_BYTES - ENVELOPE_RESERVE
    cut_anywhere = False
    authority_cuts: list = []

    def _feed(h, text: str) -> None:
        for i in range(0, len(text), CHUNK):
            h.update(text[i:i + CHUNK].encode("utf-8"))

    def _digest_items(values, salt: str):
        """Unambiguous length-framed sha256 over the ORIGINAL values.

        Framing: per item, the char count (8-byte big-endian), a one-byte tag
        (S = raw string, J = canonical JSON) and the item bytes -- two
        different element lists can never collide into one byte stream, so
        ["a\\nb", "c"] and ["a", "b\\nc"] hash differently. Digest WORK is
        bounded too: at most DIGEST_MAX_ITEMS items and DIGEST_ITEM_CHAR_CAP
        chars per item feed the hash; `capped` reports an early stop.
        """
        h = hashlib.sha256(salt.encode("utf-8"))
        capped = False
        count = 0
        for v in values:
            if count >= DIGEST_MAX_ITEMS:
                capped = True
                break
            if isinstance(v, str):
                if len(v) > DIGEST_ITEM_CHAR_CAP:
                    v = v[:DIGEST_ITEM_CHAR_CAP]
                    capped = True
                h.update(len(v).to_bytes(8, "big"))
                h.update(b"S")
                _feed(h, v)
            else:
                try:
                    blob = json.dumps(v, ensure_ascii=False, sort_keys=True)
                except (TypeError, ValueError):
                    blob = repr(v)
                if len(blob) > DIGEST_ITEM_CHAR_CAP:
                    blob = blob[:DIGEST_ITEM_CHAR_CAP]
                    capped = True
                h.update(len(blob).to_bytes(8, "big"))
                h.update(b"J")
                _feed(h, blob)
            count += 1
        return h.hexdigest(), capped

    def _bound_string(value: str, budget: int):
        """(prefix_text, marker|None); streams in CHUNKs, never allocates
        more than budget + one chunk regardless of the input length.

        Night-6 P0-A: every dropped byte feeds the tail digest in
        ORIGINAL byte order. The kept prefix ends at a VALID UTF-8
        boundary; bytes past that boundary (a straddled code point) are
        DROPPED bytes and open the tail, so `dropped_tail_sha256` is
        exactly sha256(original_utf8_bytes[kept_utf8_bytes:]).

        The boundary resolves the moment the kept buffer fills (or the
        input ends): the straddle flushes first, the same chunk's tail
        remainder follows, and every later chunk streams straight into
        the hash in order. A held-back chunk therefore never survives
        the iteration that produced it, so the previous
        `later_chunks + first_tail` misordering cannot recur.
        """
        n = len(value)
        if n <= budget and value.isascii():
            return value, None
        kept = bytearray()
        kept_text: str | None = None
        kept_valid = b""
        tail_h = hashlib.sha256()
        tail_bytes = 0
        total = 0
        for i in range(0, n, CHUNK):
            chunk = value[i:i + CHUNK].encode("utf-8")
            total += len(chunk)
            if kept_text is None and len(kept) < budget:
                room = budget - len(kept)
                kept += chunk[:room]
                chunk = chunk[room:]
                if len(kept) >= budget or i + CHUNK >= n:
                    kept_text = bytes(kept).decode("utf-8", "ignore")
                    kept_valid = kept_text.encode("utf-8")
                    straddled = bytes(kept)[len(kept_valid):]
                    if straddled:
                        tail_h.update(straddled)
                        tail_bytes += len(straddled)
            if chunk:
                if kept_text is None:
                    # Degenerate zero budget: nothing resolves the
                    # boundary, so the tail starts with this chunk.
                    kept_text = ""
                    kept_valid = b""
                tail_h.update(chunk)
                tail_bytes += len(chunk)
        if total <= budget:
            return value, None
        text = kept_text if kept_text is not None else ""
        return text, {
            "byte_budget_exceeded": True,
            "original_utf8_bytes": total,
            "kept_utf8_bytes": len(kept_valid),
            "dropped_tail_bytes": tail_bytes,
            "dropped_tail_sha256": tail_h.hexdigest(),
            "full_value_ref": "saipen status --json",
        }

    def _sample_text(value, cap: int = 120) -> str:
        if isinstance(value, str):
            text, _info = _bound_string(value, cap)
            return text if isinstance(text, str) else ""
        if isinstance(value, (dict, list)):
            return f"<{type(value).__name__} len={len(value)}>"
        return str(value)[:cap]

    def _bound_value(value, budget: int, depth: int = 0):
        """Fresh bounded copy; never aliases a mutable input node."""
        if value is None or isinstance(value, (bool, int, float)):
            return value, False
        if isinstance(value, str):
            text, info = _bound_string(value, max(32, budget))
            if info is None:
                return value, False
            return {**info, "text": text}, True
        if isinstance(value, dict):
            if depth >= DEPTH_LIMIT:
                digest, capped = _digest_items([value], "depth")
                return (
                    {
                        "depth_exceeded": True,
                        "value_sha256": digest,
                        "digest_capped": capped,
                        "full_value_ref": "saipen status --json",
                    },
                    True,
                )
            max_items = max(1, budget // 96)
            cut = len(value) > max_items
            out: dict = {}
            items = sorted(value.items(), key=lambda kv: str(kv[0]))[:max_items]
            share = max(32, budget // max(1, len(items)))
            for k, v in items:
                key_text = (
                    k
                    if isinstance(k, str)
                    else json.dumps(k, ensure_ascii=False, sort_keys=True)
                )
                if len(key_text) > 96:
                    key_text, _info = _bound_string(key_text, 96)
                    cut = True
                bounded, c = _bound_value(
                    v, max(32, share - len(key_text) - 8), depth + 1
                )
                out[key_text] = bounded
                cut = cut or c
            if len(value) > max_items:
                digest, capped = _digest_items(
                    [k for k in value][max_items:], "dict-overflow-keys"
                )
                out["__overflow__"] = {
                    "overflow_count": len(value) - max_items,
                    "overflow_sha256": digest,
                    "overflow_digest_capped": capped,
                    "full_value_ref": "saipen status --json",
                }
            return out, cut
        if isinstance(value, list):
            if depth >= DEPTH_LIMIT:
                digest, capped = _digest_items([value], "depth")
                return (
                    {
                        "depth_exceeded": True,
                        "value_sha256": digest,
                        "digest_capped": capped,
                        "full_value_ref": "saipen status --json",
                    },
                    True,
                )
            max_items = max(1, budget // 96)
            cut = len(value) > max_items
            out = []
            share = max(32, budget // max_items)
            for v in value[:max_items]:
                bounded, c = _bound_value(v, share, depth + 1)
                out.append(bounded)
                cut = cut or c
            if len(value) > max_items:
                digest, capped = _digest_items(value[max_items:], "list-overflow")
                out.append(
                    {
                        "overflow_count": len(value) - max_items,
                        "overflow_sha256": digest,
                        "overflow_digest_capped": capped,
                        "overflow_sample_first": [
                            _sample_text(v) for v in value[max_items:max_items + 4]
                        ],
                        "full_value_ref": "saipen status --json",
                    }
                )
            return out, cut
        # Non-JSON engine value: name the type, bind identity by digest,
        # never crash the envelope on it.
        digest, capped = _digest_items([value], "non-json")
        return (
            {
                "non_json_type": type(value).__name__,
                "value_sha256": digest,
                "digest_capped": capped,
                "full_value_ref": "saipen status --json",
            },
            True,
        )

    def _charge(key: str, bounded) -> int:
        return len(key) + 4 + len(json.dumps(bounded, ensure_ascii=False))

    def _emit_waits(waits: list) -> None:
        nonlocal cut_anywhere
        budget = min(3072, max(256, remaining - 256))
        max_rows = max(1, min(12, budget // 96))
        bounded_rows = []
        cut = len(waits) > max_rows
        share = max(32, budget // max_rows)
        for row in waits[:max_rows]:
            if (
                isinstance(row, dict)
                and isinstance(row.get("text"), str)
                and "byte_budget_exceeded" in row
            ):
                # Already-bounded marker row (a prior projection's own
                # output): pass through unchanged. Re-bounding a marker
                # strips its text and buries it under __overflow__.
                bounded_rows.append(row)
                continue
            if isinstance(row, str):
                text, info = _bound_string(row, min(240, share))
                bounded_rows.append(text if info is None else {**info, "text": text})
                if info:
                    cut = True
            else:
                bounded, c = _bound_value(row, share)
                bounded_rows.append(bounded)
                cut = cut or c
        view["waiting_on_you"] = bounded_rows
        if len(waits) > max_rows:
            digest, capped = _digest_items(waits[max_rows:], "waiting_on_you")
            view["waiting_on_you_truncation"] = {
                "overflow_count": len(waits) - max_rows,
                "overflow_sha256": digest,
                "overflow_digest_capped": capped,
                "overflow_sample_first": [
                    _sample_text(r) for r in waits[max_rows:max_rows + 4]
                ],
            }
        cut_anywhere = cut_anywhere or cut

    def _emit_appends(appends: list) -> None:
        nonlocal cut_anywhere
        budget = min(4096, max(256, remaining - 256))
        max_kept = max(1, min(4, budget // 512))
        per_append = min(2048, max(64, budget // max_kept))
        bounded_appends = []
        for append in appends[:max_kept]:
            if isinstance(append, (dict, list, str)):
                bounded, c = _bound_value(append, per_append)
                if c:
                    digest, capped = _digest_items([append], "append")
                    bounded_appends.append(
                        {
                            "append_budget_exceeded": True,
                            "serialized_sha256": digest,
                            "digest_capped": capped,
                            "full_value_ref": "saipen status --json",
                        }
                    )
                else:
                    bounded_appends.append(bounded)
            else:
                bounded_appends.append(append)
        view["appends"] = bounded_appends
        # Night-5 P0-B: `cut` must reflect CONTENT loss, not only the row
        # count -- a single shortened append is still a truncated view.
        cut = False
        for bounded in bounded_appends:
            if isinstance(bounded, dict) and "append_budget_exceeded" in bounded:
                cut = True
                break
        cut = cut or len(appends) > max_kept
        if cut:
            digest, capped = _digest_items(appends[max_kept:], "appends")
            view["appends_truncation"] = {
                "overflow_count": len(appends) - max_kept,
                "overflow_sha256": digest,
                "overflow_digest_capped": capped,
                "overflow_sample_first": [
                    _sample_text(a) for a in appends[max_kept:max_kept + 4]
                ],
            }
        cut_anywhere = cut_anywhere or cut

    def _emit_conformance(conformance: dict) -> None:
        nonlocal cut_anywhere
        budget = min(2048, max(256, remaining - 256))
        out: dict = {}
        cut = False
        receipt = conformance.get("receipt")
        if isinstance(receipt, dict):
            slim_receipt = {
                k: receipt.get(k)
                for k in ("status", "validator", "disposition", "blocking_findings")
                if k in receipt
            }
            blocking = slim_receipt.get("blocking_findings")
            if isinstance(blocking, dict):
                slim_receipt["blocking_findings"] = {
                    "problem_count": blocking.get("problem_count"),
                }
                # Collapsing the full findings to a count is loss-bearing.
                cut = True
            if len(slim_receipt) < len(receipt):
                # Night-5 P0-B: a receipt field dropped by the slim filter
                # must mark the view truncated -- the consumer must not
                # read the slim receipt as the complete one.
                cut = True
                dropped = [
                    k for k in receipt
                    if isinstance(k, str) and k not in slim_receipt
                ]
                digest, capped = _digest_items(dropped, "receipt-fields")
                out["receipt_fields_omitted"] = {
                    "omitted_count": len(receipt) - len(slim_receipt),
                    "keys_sha256": digest,
                    "digest_capped": capped,
                    "keys_sample": sorted(dropped)[:4],
                }
            bounded, c = _bound_value(slim_receipt, max(128, budget // 2))
            out["receipt"] = bounded
            cut = cut or c
        share = max(32, budget // max(1, len(conformance)))
        for k, v in sorted(conformance.items(), key=lambda kv: str(kv[0])):
            if k == "receipt":
                continue
            bounded, c = _bound_value(v, share)
            out[k if isinstance(k, str) else str(k)] = bounded
            cut = cut or c
        view["conformance_status"] = out
        cut_anywhere = cut_anywhere or cut

    present = [key for key in keep if payload.get(key) is not None]
    for idx, key in enumerate(present):
        value = payload.get(key)
        keys_left = max(1, len(present) - idx)
        share = min(DIAGNOSTIC_KEY_BYTES, max(0, remaining) // keys_left)
        if key == "waiting_on_you" and isinstance(value, list):
            _emit_waits(value)
            remaining -= _charge("waiting_on_you", view.get("waiting_on_you_truncation", view.get("waiting_on_you")))
            continue
        if key == "appends" and isinstance(value, list):
            _emit_appends(value)
            remaining -= _charge("appends", view.get("appends_truncation", view.get("appends")))
            continue
        if key == "conformance_status" and isinstance(value, dict):
            _emit_conformance(value)
            remaining -= _charge("conformance_status", view.get("conformance_status"))
            continue
        if not isinstance(value, (dict, list, str)):
            view[key] = value
            remaining -= len(key) + 24
            continue
        if key in plain_string_keys and isinstance(value, str):
            text, info = _bound_string(value, min(AUTHORITY_TEXT_BYTES, max(32, share)))
            view[key] = text
            if info:
                authority_cuts.append(
                    {
                        "key": key,
                        **{f: info[f] for f in info if f != "text"},
                    }
                )
                remaining -= _charge(key, {**info, "text": text})
            else:
                remaining -= _charge(key, text)
            continue
        if share <= 0:
            digest, capped = _digest_items([value], "key-exhausted")
            view[key] = {
                "key_budget_exhausted": True,
                "value_sha256": digest,
                "digest_capped": capped,
                "full_value_ref": "saipen status --json",
            }
            cut_anywhere = True
            remaining -= len(key) + 220
            continue
        bounded, cut = _bound_value(value, share)
        view[key] = bounded
        cut_anywhere = cut_anywhere or cut
        remaining -= _charge(key, bounded)

    if authority_cuts:
        if len(authority_cuts) > 4:
            digest, capped = _digest_items(authority_cuts[4:], "authority-cuts")
            view["authority_text_truncation"] = {
                "cuts": authority_cuts[:4],
                "further_cut_count": len(authority_cuts) - 4,
                "further_cuts_sha256": digest,
            }
        else:
            view["authority_text_truncation"] = {"cuts": authority_cuts}

    projection = payload.get("blocker_projection")
    if isinstance(projection, dict):
        src_groups = projection.get("groups") or ()
        max_full_groups = 4
        groups_floor = 2
        # Night-5 P0-A: blocker groups charge the SAME shared budget as
        # every other key. The build is row-serial and stops (or folds to
        # id-only rows) when the group budget is spent, so 16 saturated
        # groups can never serialize past the global limit.
        groups_budget = max(256, min(GROUPS_CAP, remaining - 256))
        rows: list = []
        cut = False
        row_overhead = 24
        charged = 0
        for i, group in enumerate(src_groups):
            if charged >= groups_budget or len(rows) >= max_rows_cap(src_groups):
                cut = True
                break
            if not isinstance(group, dict):
                digest, capped = _digest_items([group], "group")
                rows.append(
                    {
                        "group_budget_exceeded": True,
                        "value_sha256": digest,
                        "digest_capped": capped,
                        "full_value_ref": "saipen status --json",
                    }
                )
                cut = True
                charged += 220
                continue
            row: dict = {}
            # Every emitted row carries the exact counts (count parity is
            # pinned by the stress suite): the id-only fallback below
            # keeps root_ticket_count/dependent_count even when the group
            # budget is exhausted.
            count = len(group.get("root_tickets") or ())
            deps = len(group.get("dependent_tickets") or ())
            full = i < max_full_groups and (
                charged + row_overhead
                < groups_budget - _cause_reserve
            )
            caps = (
                ("shared_blocker_id", 120),
                ("blocker_class", 96),
                ("cause", 512 if full else 96),
                ("owner", 96),
            )
            row_bytes = row_overhead
            for field, cap in caps:
                v = group.get(field)
                if isinstance(v, str):
                    text, info = _bound_string(v, cap)
                    row[field] = text if info is None else {**info, "text": text}
                    if info:
                        cut = True
                    row_bytes += len(field) + 8 + len(text)
                elif v is not None:
                    row[field] = v
                    row_bytes += len(field) + 24
            if full:
                roots = group.get("root_tickets") or ()
                # Same per-row ceiling the historical build used: a quick
                # (verbatim) root list must stay a genuinely small row.
                quick_ceiling = min(
                    ROOTS_BUDGET, max(64, (groups_budget - 400) // 16)
                )
                quick = (
                    count <= 64
                    and isinstance(roots, (list, tuple))
                    and all(
                        e is None or isinstance(e, (str, bool, int, float))
                        for e in roots
                    )
                    and sum(
                        min(len(e), 256) if isinstance(e, str) else 8 for e in roots
                    )
                    + 16 * count
                    <= quick_ceiling
                )
                if quick:
                    # Strings/numbers are immutable: a new list of the same
                    # elements aliases nothing mutable from the payload.
                    row["root_tickets"] = [e for e in roots]
                    row_bytes += sum(
                        min(len(e), 256) if isinstance(e, str) else 8
                        for e in roots
                    ) + 16 * count
                else:
                    cut = True
                    kept_roots = []
                    root_budget = max(96, min(240, groups_budget - charged - row_bytes))
                    for e in roots[:8]:
                        if isinstance(e, str):
                            text, info = _bound_string(e, min(240, root_budget))
                            kept_roots.append(
                                text if info is None else {**info, "text": text}
                            )
                            if info:
                                cut = True
                        else:
                            bounded, c = _bound_value(e, 240)
                            kept_roots.append(bounded)
                            cut = cut or c
                    if len(roots) > 8:
                        digest, capped = _digest_items(list(roots[8:]), "root-tickets")
                        kept_roots.append(
                            {
                                "overflow_count": len(roots) - 8,
                                "overflow_sha256": digest,
                                "overflow_digest_capped": capped,
                            }
                        )
                    row["root_tickets"] = kept_roots
                    row_bytes += len(json.dumps(kept_roots, ensure_ascii=False))
                # The count is measured on the source list and stays exact
                # for every row -- a bounded or collapsed group still reports
                # its true root count.
                row["root_ticket_count"] = count
                row["dependent_count"] = len(group.get("dependent_tickets") or ())
                row_bytes += 64
                for flag in (
                    "recovery_internally_authorized",
                    "external_input_required",
                    "read_only_work_may_proceed",
                ):
                    v = group.get(flag)
                    if v is not None:
                        row[flag] = v
                        row_bytes += len(flag) + 8
            else:
                # Budget-exhausted row: keep id + exact counts (parity),
                # mark the loss.
                cut = True
                row["root_ticket_count"] = count
                row["dependent_count"] = deps
                row_bytes += 48
            charged += row_bytes
            rows.append(row)
        view["blocker_groups"] = rows
        view["blocker_group_count"] = len(src_groups)
        if len(rows) < len(src_groups):
            # Groups never emitted at all: fold to an explicit overflow
            # marker so the count stays honest and the loss is named.
            cut = True
            digest, capped = _digest_items(
                [
                    g.get("shared_blocker_id") if isinstance(g, dict) else g
                    for g in src_groups[len(rows):]
                ],
                "blocker_group_ids",
            )
            view["blocker_group_truncation"] = {
                "overflow_count": len(src_groups) - len(rows),
                "overflow_sha256": digest,
                "overflow_digest_capped": capped,
                "overflow_sample_first": [
                    _sample_text(
                        g.get("shared_blocker_id") if isinstance(g, dict) else g
                    )
                    for g in src_groups[len(rows):len(rows) + 4]
                ],
            }
        view["blocker_ticket_count"] = len(projection.get("items") or ())
        cut_anywhere = cut_anywhere or cut

    view["truncated"] = bool(cut_anywhere or authority_cuts)
    # Final hard guard: the bounded build must never emit past 32 KiB even
    # if per-key estimates drift (marker overhead, escaping). Collapse the
    # largest diagnostic keys to digest markers until the budget holds.
    # Night-5 P0-A: blocker_groups is collapsible too -- the mandatory
    # numeric/authority fields (counts) are hoisted out first and survive
    # every collapse, so the guard can always drive the view under budget.
    if len(json.dumps(view, ensure_ascii=False).encode("utf-8")) > HARD_BUDGET_BYTES:
        protected = {
            "view",
            "detail_ref",
            "truncated",
            "ok",
        }
        hoisted = {
            k: view[k]
            for k in ("blocker_group_count", "blocker_ticket_count")
            if k in view
        }
        for key in sorted(
            (k for k in view if k not in plain_string_keys),
            key=lambda k: len(json.dumps(view[k], ensure_ascii=False)),
            reverse=True,
        ):
            if key in protected:
                continue
            digest, capped = _digest_items([view[key]], "final-collapse")
            view[key] = {
                "final_budget_collapse": True,
                "value_sha256": digest,
                "digest_capped": capped,
                "full_value_ref": "saipen status --json",
            }
            view.update(hoisted)
            view["truncated"] = True
            if (
                len(json.dumps(view, ensure_ascii=False).encode("utf-8"))
                <= HARD_BUDGET_BYTES
            ):
                break
    return view


def _is_idle_maintain_route(routed: dict, board: dict) -> bool:
    """Is the routed action the genuine idle terminal (nothing actionable)?

    The router emits `action: "saipen continue"` with `reason: "maintain"`
    exactly when no pending recovery, no active DOING ticket, and no
    workable TODO remains.  That verdict -- not a board glance -- is the
    required proof that recovery/queued/follow-up routing is exhausted, so
    the improvement fallback may run.  Every other routed action (a PHASE,
    a WAIT, `saipen recover`, a crew/ship continuation, a failed route)
    means real work or a real stop exists and must outrank discovery.
    """
    if not routed.get("ok"):
        return False
    if routed.get("action") != "saipen continue":
        return False
    return routed.get("reason") == "maintain"


def _continue_improve_fallthrough(
    project_root: Path,
    as_json: bool,
    dry_run: bool,
    routed: dict,
    parked: list,
    pending: list,
    reconciliation: dict | None,
    *,
    chain_trace: list | None = None,
    iterations: int = 0,
) -> int:
    """T-20260830_0842: one bounded fallthrough `continue` -> `improve`.

    Fires only for the idle-maintain route (nothing actionable), runs the
    bare `saipen improve` PREPARE step once, and emits the resulting audit
    assignment (or a clean idle verdict). The anti-loop guarantee is:
      - ONE invocation per `continue` call (this branch runs once);
      - NO recursion back into `continue`;
      - a marker names the prepared cycle, and `improve` itself resumes an
        already-active cycle instead of preparing a duplicate;
      - read-only / dry-run sessions do not write: the fallback projects the
        prepare plan or refuses exactly as `improve` would.

    T-1416: when the bounded executor drove a deterministic chain to this
    terminal boundary, its trace and iteration count ride along on whichever
    outcome is emitted, so the machine-readable answer covers the whole
    invocation.
    """

    def _emit_result(payload: dict) -> None:
        # T-38: every outcome of this fallthrough names the assigned cycle's
        # liveness (age, draft/no-RUN state, submit route), so a stale cycle
        # is visible work rather than a clean idle verdict.
        from saipen_engine.continue_fallback import with_cycle_liveness

        payload = with_cycle_liveness(payload, project_root)
        for key in (
            "work_exhaustion", "work_exhaustion_error", "outcome_truth",
            "outcome_truth_error", "queue_status", "campaign_status", "objective_status",
            "terminal_classification", "stop_reason",
        ):
            if key in routed:
                payload.setdefault(key, routed[key])
        if chain_trace:
            payload = {
                **payload,
                "continue_trace": chain_trace,
                "iterations": iterations,
                "stop_reason": payload.get("stop_reason") or "idle",
            }
        _emit(payload, as_json)

    from saipen_engine.continue_fallback import (
        active_cycle_status,
        read_marker,
        resume_action,
        source_unchanged,
        write_marker,
    )

    marker = read_marker(project_root)
    prior_cycle = marker.get("cycle_id") or ""
    if prior_cycle:
        status = active_cycle_status(project_root, prior_cycle)
        # T-1434 M4: every terminal lifecycle status frees a fresh discovery;
        # only `active` is "in flight".
        if status not in ("", "complete", "archived", "superseded", "blocked_external"):
            # The improvement discovery is already in flight (an active cycle
            # was prepared by a prior `continue`). Resume is `improve`'s own
            # semantics; re-preparing here would duplicate. Emit the resume
            # point rather than a second discovery. T-1775: the point is read
            # from the cycle; bare `saipen improve` admits a new seat whenever
            # every seat has content, so it is never the resume point. The
            # family is the one `improve` allocates seats under: STATE.agent.
            _seat_state, _ = parse_state_or_error(codec.read_doc(_state_path(project_root)))
            _resume, _resume_detail = resume_action(
                project_root, prior_cycle, str((_seat_state or {}).get("agent") or "agent")
            )
            _emit_result(
                {
                    "ok": True,
                    "code": "CONTINUE_IMPROVE_IN_FLIGHT",
                    "cycle_id": prior_cycle,
                    "action": _resume,
                    "reason": "improve-in-flight",
                    "dry_run": bool(dry_run),
                    "detail": _resume_detail,
                }
            )
            return 0

    # SRC-367 (T-1993): Persistent Goal Engine & Self-Replenishing Work Queue
    from saipen_engine.persistent_goal import goal_inventory, list_goals_report
    from saipen_engine.work_exhaustion import INCOMPLETE_DISCOVERY

    try:
        goal_report = list_goals_report(project_root)
        goals = goal_inventory(goal_report)
    except Exception as exc:
        goal_report = {"goals": [], "complete": False,
                       "errors": [f"goal loader raised {type(exc).__name__}: {exc}"]}
        goals = goal_report
    if not goals["complete"]:
        _emit_result({
            "ok": True, "code": INCOMPLETE_DISCOVERY, "quiescent": False,
            "action": "saipen status", "reason": "goal-inventory-incomplete",
            "terminal_classification": INCOMPLETE_DISCOVERY,
            "stop_reason": INCOMPLETE_DISCOVERY, "persistent_goals": goal_report,
            "dry_run": bool(dry_run), "detail": "persistent goal discovery did not complete",
        })
        return 0
    active_goals = [g for g in goals["goals"] if not g.paused]
    if active_goals:
        from saipen_engine.replenishment import replenish_from_goals
        actor = _agent_for(project_root)
        replenish_res = replenish_from_goals(
            project_root, actor, as_json=as_json, dry_run=dry_run
        )
        if replenish_res.get("replenished"):
            _emit_result({
                "ok": True,
                "code": "GOAL_TASK_REPLENISHED",
                "action": replenish_res.get("action", f"PHASE SCOUT {replenish_res.get('admitted_ticket')}"),
                "ticket": replenish_res.get("admitted_ticket"),
                "admitted_ticket": replenish_res.get("admitted_ticket"),
                "reused_work": replenish_res.get("reused_work", False),
                "goal_id": replenish_res.get("goal_id"),
                "candidate": replenish_res.get("candidate"),
                "reason": "goal-task-replenished",
                "detail": replenish_res.get("detail"),
                "dry_run": bool(dry_run),
            })
            return 0
        elif replenish_res.get("status") in (
            "BOARD_INVALID", "RECOVERY_BLOCKED", "ADMISSION_FAILED", "ADMISSION_POLICY_DRIFT",
        ):
            _emit_result({**replenish_res, "ok": False,
                          "code": replenish_res.get("code") or replenish_res["status"]})
            return 1
        elif replenish_res.get("status") == "WAITING_AUTHORITY":
            _emit_result({
                "ok": True,
                "code": "WAITING_AUTHORITY",
                "action": "saipen status",
                "reason": "goal-waiting-authority",
                "detail": replenish_res.get("detail"),
                "selected_candidate": replenish_res.get("selected_candidate"),
                "operator_action": replenish_res.get("operator_action"),
                "canonical_next_command": replenish_res.get("canonical_next_command"),
                "required_scope": replenish_res.get("required_scope"),
                "checkpoint_ticket_limit": replenish_res.get("checkpoint_ticket_limit"),
                "checkpoint_wave_limit": replenish_res.get("checkpoint_wave_limit"),
                # SRC-392 R014: the WAIT's own evidence digest. Unchanged digest
                # = unchanged evidence: do not re-run this diagnostic, do not
                # open another ticket to re-investigate it.
                "blocker_fingerprint": replenish_res.get("blocker_fingerprint"),
                "dry_run": bool(dry_run),
            })
            return 0
        elif replenish_res.get("status") == "ALL_CANDIDATES_BLOCKED":
            _emit_result({
                "ok": True,
                "code": "ALL_CANDIDATES_BLOCKED",
                "action": "saipen status",
                "reason": "goal-all-candidates-blocked",
                "blockers": replenish_res.get("blockers"),
                "detail": replenish_res.get("detail"),
                "dry_run": bool(dry_run),
            })
            return 0
        elif replenish_res.get("status") == "GOAL_GAPS_UNVERIFIED":
            # SAIHANDOFF XIV section 8: an unsatisfied authorized objective with
            # unverified gaps must name an executable successor, never a bare
            # observation the agent has to interpret (and re-run) forever.
            # The bounded analysis dispatch is the one action the evidence
            # layer already proved; without it, `goal eval` is the goal-scoped
            # command that re-derives the gaps from current evidence.
            _dispatch = routed.get("discovery_dispatch") or (
                routed.get("work_exhaustion") or {}
            ).get("discovery_dispatch")
            _successor = (
                _dispatch.get("action")
                if isinstance(_dispatch, dict) and _dispatch.get("action")
                else "saipen goal eval"
            )
            _emit_result({
                "ok": True,
                "code": "GOAL_GAPS_UNVERIFIED",
                "action": _successor,
                "canonical_next_command": _successor,
                "reason": "goal-gaps-unverified",
                "blockers": replenish_res.get("blockers"),
                "goals": replenish_res.get("goals"),
                "discovery_dispatch": _dispatch,
                "detail": replenish_res.get("detail"),
                "dry_run": bool(dry_run),
            })
            return 0
        elif replenish_res.get("status") == "GOAL_SATISFIED":
            _unchanged, _identity_detail = source_unchanged(project_root, marker)
            if _unchanged:
                _emit_result({
                    "ok": True,
                    "code": "GOAL_SATISFIED",
                    "goal_satisfied": True,
                    "action": "saipen status",
                    "reason": "goal-satisfied",
                    "dry_run": bool(dry_run),
                    "goals": replenish_res.get("goals"),
                    "detail": "all declared persistent goals are satisfied; source unchanged",
                })
                return 0

    # The source gate (T-76). A terminal cycle frees a fresh discovery only
    # when the source actually moved: a `git-delta-v1` discovery against an
    # unchanged tree re-derives a verdict already held, and every admitted
    # cycle becomes immutable evidence. An explicit `saipen improve` is never
    # blocked by this -- only the automatic fallthrough is.
    _unchanged, _identity_detail = source_unchanged(project_root, marker)
    if _unchanged:
        from saipen_engine import goal_authority as _ga
        _st, _ = parse_state_or_error(codec.read_doc(_state_path(project_root)))
        from saipen_engine.work_exhaustion import verified_quiescence

        _is_cm = _ga.continuous_maintenance_proven(project_root, _st or {})
        _quiescent = verified_quiescence(routed.get("work_exhaustion"))
        _certificate_status = (routed.get("work_exhaustion") or {}).get("status")
        _emit_result(
            {
                "ok": True,
                "code": "CONTINUE_QUIESCENT_IDLE" if _quiescent else (
                    _certificate_status or INCOMPLETE_DISCOVERY
                ),
                "quiescent": _quiescent,
                "continuous_maintenance": _is_cm,
                "action": "saipen status",
                "reason": "improve-source-unchanged",
                "dry_run": bool(dry_run),
                "cycle_id": prior_cycle,
                "detail": (
                    "no automatic improvement discovery: "
                    f"{_identity_detail}. Run `saipen improve` explicitly to "
                    "audit anyway"
                ),
            }
        )
        return 0

    import contextlib as _ctxlib
    import io as _io

    _buf = _io.StringIO()
    with _ctxlib.redirect_stdout(_buf):
        rc = _public_improve(
            project_root, [], as_json, dry_run, allow_dependency_maintenance=False
        )
    raw = _buf.getvalue()
    prepared: dict = {}
    if as_json and raw.strip():
        try:
            prepared = json.loads(raw.strip())
        except ValueError:
            prepared = {}
    if rc == 0 and prepared and prepared.get("ok"):
        cycle_id = prepared.get("cycle_id") or prior_cycle
        if cycle_id:
            write_marker(project_root, cycle_id, _agent_for(project_root))
        # Replay the captured result unchanged -- the fallback outcome is the
        # improve outcome.
        if as_json and prepared:
            _emit_result(prepared)
        elif raw:
            print(raw, end="")
        return rc
    # A recovery-class improve refusal is a real blocker, not an idle
    # verdict: the fallback must never mask pending/conflict/corrupt
    # recovery as "no worthwhile improvement" (acceptance #14).
    _rec_code = prepared.get("code") or ""
    if _rec_code in (
        "RECOVERY_REQUIRED",
        "RECOVERY_CONFLICT",
        "CORRUPT_JOURNAL",
        "WRITER_BUSY",
    ):
        if as_json and prepared:
            _emit_result(prepared)
        elif raw:
            print(raw, end="")
        return 1
    # W3B.11: only a genuine NO_WORTHWHILE_IMPROVEMENT outcome from the
    # improve prepare step may become CONTINUE_IDLE.  All other non-recovery
    # failures (ambiguity, validation, manifest corruption, ImproveError,
    # permission, corrupt state) are structured refusals that propagate
    # as-is -- never mapped to idle.
    _imp_code = prepared.get("code") if prepared else ""
    if _imp_code == "NO_WORTHWHILE_IMPROVEMENT":
        if as_json:
            _emit_result(
                {
                    "ok": True,
                    "code": "CONTINUE_IDLE",
                    "detail": "no worthwhile improvement discovered",
                }
            )
        else:
            _emit_result({"ok": True, "code": "CONTINUE_IDLE"})
        return 0
    # Non-recovery structured failure: propagate the improve refusal as-is
    # so ambiguity, validation, manifest, permission and corrupt-state
    # failures are surfaced, never masked as idle.
    if as_json and prepared:
        _emit_result(prepared)
    elif raw:
        print(raw, end="")
    return 1


def _route_once(project_root: Path, *, reconciled: dict | None = None) -> dict:
    """ONE read-only route computation, shared by `next` and the chain (T-1416).

    Returns either a terminal `emitted` payload with its exit code, or the
    live snapshot pieces the continuation executor drives from. This is the
    same computation `_next_action` always performed; extracting it is what
    lets the bounded executor re-route on CURRENT bytes after every committed
    operation instead of trusting a stale multi-step plan.
    """
    from saipen_engine.state import parse_state_or_error

    state_path = _state_path(project_root)
    if not state_path.is_file():
        return {"emitted": {"ok": False, "code": "NOT_SAIPEN_PROJECT"}, "rc": 3}
    # T-1014: ONE recovery-manifest traversal (pending + conflicts + corrupt).
    # T-2279: corrupt evidence no longer refuses the read-only route -- the
    # router carries it as `recovery-corrupt` with the working inspection
    # command, exactly like conflicts/pending carry `saipen recover`.
    pending, conflicts, _corrupt = _scan_full(project_root)
    _corrupt_ids = [rec["op_id"] for rec in _corrupt]
    try:
        snap = snapshot.ProjectSnapshot.capture(project_root, lean=True)
    except (OSError, ValueError) as exc:
        return {
            "emitted": {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": f"history-ownership: {exc}",
            },
            "rc": 1,
        }
    state_text = snap.state_text
    board_text = snap.board_text
    state, state_error = parse_state_or_error(state_text)
    if state_error:
        # CORE-002: `continue` routes through the same owner as `status` and
        # `explain-next`, so its refusal carries the same route.
        _refusal = _malformed_route(state_text, board_text, state_error)
        return {
            "emitted": {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "action": _refusal.get("action"),
                "reason": _refusal.get("reason"),
                "detail": f"state-malformed: {state_error}",
            },
            "rc": 1,
        }
    subject = state.get("task")
    board = parse_board(board_text)
    parked = _parked_work(board["tickets"], state)
    from saipen_engine.router import (
        audit_inbox_projection,
        future_gate_projection,
        pending_append_projection,
        queued_source_projection,
        route_next,
        routing_failure_code,
    )
    from saipen_engine import dispatch_admission

    # P0#4: the freshly negotiated current-session capability gates routing.
    # T-1006: routing judges claim truth against the canonical acting seat.
    resolved_agent = (
        _AGENT_OVERRIDE if _AGENT_OVERRIDE is not None else (state.get("agent") or AGENT)
    )
    # SRC-274:R003: the queued receipt is read ONCE and answered for, not only
    # consulted when the seat happens to be free. `dispatch_admission` turns it
    # into the admitted/queued/refused verdict this route answer carries, so a
    # fresh objective is never silently substituted out of view by persisted
    # Work. Read-only: nothing here consumes the receipt.
    # Audit VI §5: capture ONE command-scoped SourceIdentity for this read-only
    # route pass when converge/conformance routing needs it, instead of running
    # 3+ independent captures across crew_blocked_route and gate_route.
    _route_source_id = None
    if (
        (state.get("execution_intent") == "converge" and state.get("converge_target") == "crew")
        or str(state.get("phase") or "").upper() == "DONE"
    ):
        try:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from freshness import compute_source_identity as _csi_route

            _route_source_id = _csi_route(project_root)
        except Exception:
            _route_source_id = None

    _queued = queued_source_projection(project_root)
    routed = route_next(
        state_text,
        board_text,
        pending,
        conflicts,
        current_capability=_negotiate_capability(project_root),
        current_agent=resolved_agent,
        snap=snap,
        audit_inbox=audit_inbox_projection(project_root),
        queued_source=_queued,
        pending_append=pending_append_projection(project_root),
        future_gate=future_gate_projection(project_root, board_text),
        project_root=project_root,
        corrupt_ops=_corrupt_ids,
        source_identity=_route_source_id,
    )
    # T-1412 + T-1403 + SRC-085 M3: the SAME ordered gate chain the Result
    # wrapper applies, so `continue` can never hand out a route another surface
    # provably refuses. One owner: `router.gate_route`.
    from saipen_engine.router import gate_route

    _gated = gate_route(
        project_root,
        routed,
        reconciled=reconciled,
        agent=resolved_agent,
        source_identity=_route_source_id,
    )
    if _gated is not None:
        routed = _gated
    from saipen_engine.reconcile import checkpoint_ledger_diagnostic

    diagnostic = checkpoint_ledger_diagnostic(project_root, routed)
    if diagnostic is not None:
        return {"emitted": diagnostic, "rc": 1}
    route = {
        "emitted": None,
        "rc": 0,
        "subject": subject,
        "state": state,
        "state_text": state_text,
        "board": board,
        "board_text": board_text,
        "parked": parked,
        "pending": pending,
        "conflicts": conflicts,
        "routed": routed,
        "dispatch_admission": dispatch_admission.decision(
            project_root, state=state, board=board, queued_source=_queued
        ),
    }
    if not routed.get("ok"):
        # The router owns the stable failure code: recovery conflicts/pending
        # are RECOVERY_*; malformed/binding failures are VALIDATION_FAILED
        # with recovery_pending strictly false (there is no journal to
        # recover -- T-1003 hostile findings). T-1412: a refusal the router
        # itself classified (e.g. CONFORMANCE_UNHEALTHY) keeps ITS code and
        # route instead of being re-derived here.
        emitted = {
            "ok": False,
            "code": routed.get("code") or routing_failure_code(routed),
            "action": routed.get("action"),
            "reason": routed.get("reason"),
            "detail": routed.get("detail", ""),
            "recovery_pending": bool(pending),
            "recovery_conflict": bool(conflicts),
            "recovery_corrupt": bool(_corrupt_ids),
            "conflict_ops": conflicts,
            "pending_ops": pending,
            "corrupt_ops": _corrupt,
            "parked_work": parked or None,
        }
        if _corrupt_ids:
            emitted["inspect_command"] = f"saipen recover inspect {_corrupt_ids[0]}"
            emitted["operator_decision_available"] = True
        for key in (
            "conformance_status",
            "canonical_next_command",
            "remediation",
            "diagnostic",
            "repair_status",
            "terminal",
        ):
            if key in routed:
                emitted[key] = routed[key]
        route["emitted"] = emitted
        route["rc"] = 1
    return route


def _turn_entry_telegrams(project_root: Path, state: dict) -> dict:
    """The turn-entry telegram read (T-1497); a failure is a state, never a raise."""
    try:
        from saipen_engine.telegrams import turn_entry

        return turn_entry(project_root, state, seat=_start_actor(project_root)[0])
    except Exception as exc:  # the read must never fail `continue`
        return {"state": "ERROR", "detail": f"turn-entry telegram read failed: {exc}"[:300]}


#: Where a source receipt's bytes may live, by canonical relative path. A
#: locator names only paths that exist; it never searches (T-1645).
_SOURCE_LOCATIONS = (
    ("body", ".saipen/intake/active/{rid}.md"),
    ("meta", ".saipen/intake/active/{rid}.meta.json"),
    ("archived_body", ".saipen/archive/source/{rid}.md"),
    ("contract", ".saipen/intake/contracts/{rid}.json"),
    ("coverage", ".saipen/intake/coverage/{rid}.json"),
)
_WORK_RECORD_MAX = 1200


def _current_work(project_root: Path, board_text: str, ticket_id) -> dict | None:
    """The routed ticket's own record and locators (T-1645), or None.

    The router already resolved WHICH Work is current; this hands the agent
    that Work's BOARD record, detail reference and source receipts by exact
    path, so entering the phase never needs a BOARD grep or a `.saipen`
    search. Read-only and bounded: one parse of the BOARD text the route used.
    """
    tid = str(ticket_id or "").strip()
    if not re.fullmatch(r"T-\d+", tid) or not board_text:
        return None
    try:
        from saipen_engine.board import parse_board

        ticket = parse_board(board_text).get("tickets", {}).get(tid)
    except Exception:  # a malformed BOARD is the route's finding, not this one
        return None
    if ticket is None:
        return {"id": tid, "on_board": False}
    root = Path(project_root)
    fields = ticket.get("fields", {})
    sources = []
    for rid in [r.strip() for r in str(fields.get("source_receipts") or "").split(",")]:
        if not re.fullmatch(r"SRC-\d+", rid):
            continue
        located = {"id": rid}
        for key, pattern in _SOURCE_LOCATIONS:
            candidate = root / pattern.format(rid=rid)
            if candidate.is_file():
                located[key] = str(candidate)
        sources.append(located)
    detail = str(fields.get("detail_ref") or "").strip()
    raw = str(ticket.get("raw") or "")
    return {
        "id": tid,
        "on_board": True,
        "section": ticket.get("section"),
        "board": str(root / ".saipen" / "BOARD.md"),
        "board_line": ticket.get("line_no"),
        "record": raw[:_WORK_RECORD_MAX],
        "record_truncated": len(raw) > _WORK_RECORD_MAX,
        "verify": fields.get("verify"),
        "needs": list(ticket.get("needs") or []),
        "blocker": fields.get("blocker"),
        "detail_ref": (
            str(root / detail) if detail and (root / detail).is_file() else (detail or None)
        ),
        "source_receipts": sources,
    }


def _presentation_block() -> dict | None:
    """T-2309: the stable style/language block, cached by its STYLE.md token."""
    from saipen_engine.chat_style import presentation_summary

    return presentation_summary()


def _route_payload(
    project_root: Path,
    route: dict,
    *,
    reconciliation: dict | None,
    dry_run: bool,
    kind: str | None = None,
) -> dict:
    """The public route projection for one computed route."""
    from saipen_engine import goal_authority
    from saipen_engine.router import load_for_action

    routed = route["routed"]
    state = route["state"]
    state_text = route["state_text"]
    subject = route["subject"]
    load = load_for_action(routed.get("action"))
    cold_route = _cold_route(project_root, state, state_text)
    protocol_dir = cold_route.get("protocol_dir")
    load_path = (
        str(Path(protocol_dir) / load.removeprefix("saipen/")) if protocol_dir and load else None
    )
    from saipen_engine.action_envelope import build_action

    ticket = routed.get("ticket") or subject
    payload = {
        "ok": True,
        "action": routed.get("action"),
        "ticket": ticket,
        # SRC-475 R003: the structured machine action beside the readable
        # command. `action` stays diagnostic; this object is the contract a
        # dispatcher consumes without parsing response text.
        "action_envelope": build_action(
            project_root, routed, ticket=ticket, load_path=load_path
        ),
        "reason": routed.get("reason"),
        "detail": routed.get("detail") or None,
        "executable_behavior": routed.get("executable_behavior"),
        # T-1614: a closed, machine-readable action KIND so an agent never has
        # to re-derive the idle ladder from prose. Absent for every route that
        # is not one of the typed kinds.
        "action_kind": routed.get("action_kind"),
        "future_gate": routed.get("future_gate"),
        "load": load,
        "load_path": load_path,
        "work": _current_work(
            project_root, route.get("board_text") or "", routed.get("ticket") or subject
        ),
        "cold_route": cold_route,
        "execution_instruction": (
            "Routing is not completion evidence. Read load_path when present, "
            "then execute action under its owner in this turn; respect WAIT and "
            "actual refusals. If --dry-run was requested, this is a preview only."
        ),
        # T-2309: the first output contract travels with the first action.
        "presentation": _presentation_block(),
        "execution_intent": state.get("execution_intent") or "normal",
        "converge_target": state.get("converge_target"),
        "goal_waves": state.get("goal_waves"),
        "goal_tickets": state.get("goal_tickets"),
        "goal_budget": goal_authority.budget_policy(project_root),
        **{key: state[key] for key in (
            "continuation_authority", "authority_source", "authority_until", "safety_valve_mode"
        ) if key in state},
        "recovery_pending": bool(route["pending"]),
        "recovery_conflict": False,
        "pending_ops": route["pending"],
        "parked_work": _parked_brief(route["parked"]),
        "parked_detail": PARKED_DETAIL if route["parked"] else None,
        "reconciliation": reconciliation,
        "stop_reason": routed.get("stop_reason"),
        "terminal_classification": routed.get("terminal_classification"),
    }
    # SAIHANDOFF 30.11.26: the route answer carries the separate historical
    # truth too, so an agent that only ever lands on `continue`/`next` never
    # has to infer completeness from prose or from `status` it did not call.
    # SAIHANDOFF VI F06: the reconciliation already derived the layered truth
    # from its OWN strict current read; reuse it. Only when it carries none
    # (an ok reconciliation) fall back to the records-only view -- never a
    # second history scan inside a routing projection.
    try:
        from saipen_engine.history_retention import status as _history_status

        observed = (
            reconciliation.get("history")
            if isinstance(reconciliation, dict)
            else None
        )
        payload["history"] = (
            observed
            if isinstance(observed, dict) and observed.get("history_status")
            else _history_status(project_root)
        )
    except Exception:  # a diagnosis never fails routing
        payload["history"] = {"history_status": "UNKNOWN", "history_complete": None}
    # SRC-274:R003: a fresh objective waiting behind this route is a FACT the
    # answer states, not something a reader infers from silence. Absent means
    # no fresh unprojected operator receipt exists at all.
    if route.get("dispatch_admission") is not None:
        payload["dispatch_admission"] = route["dispatch_admission"]
    if routed.get("stop_reason") == "NO_ADMISSIBLE_WORK":
        from saipen_engine.external import classify_blocked_inventory

        payload["blocked_classification"] = classify_blocked_inventory(
            route["board"]["tickets"], project_root
        )["counts"]
    if route.get("doctor"):
        # T-1792: the revalidation that made this route reachable.
        payload["doctor"] = route["doctor"]
    try:
        from saipen_engine import sailearn_consumer as _sc
        _lib_stat = _sc.status()
        if _lib_stat.get("available"):
            _target = str(
                routed.get("ticket") or routed.get("action") or routed.get("detail") or ""
            )
            if _target:
                _ans = _sc.query(_target, limit=2)
                if _ans.get("hits"):
                    payload["librarian_advisory"] = _sc.format_advisory(_ans)
                    _metrics = dict(_ans.get("metrics") or {})
                    _metrics.pop("duration_ms", None)
                    payload["librarian_metrics"] = _metrics
    except Exception:
        pass
    if dry_run and kind is not None:
        from saipen_engine import continue_loop

        if kind == continue_loop.FINISH_AT_SHIP:
            ticket = str((routed.get("ticket") or subject) or "")
            payload["projected_steps"] = [
                {
                    "step": 1,
                    "action": f"saipen ticket done {ticket} --closure-mode own_patch",
                    "condition": "the finish gate stays green on current bytes",
                }
            ]
            payload["projection_ends_at"] = (
                "after that closure, the next route depends on bytes the "
                "execution would create; projection ends there"
            )
        elif kind == continue_loop.PROMOTE_FUTURE_GATE:
            _fg = str(routed.get("future_gate") or "")
            payload["projected_steps"] = [
                {
                    "step": 1,
                    "action": f"saipen future promote {_fg}",
                    "condition": f"{_fg} is still ELIGIBLE on current bytes",
                },
                {
                    "step": 2,
                    "action": "PHASE SCOUT <T-###>",
                    "condition": "the promotion filed exactly one bounded slice",
                },
            ]
            payload["projection_ends_at"] = (
                "the promoted Work's own execution depends on bytes it would create; "
                "projection ends there"
            )
        elif kind == continue_loop.IDLE_MAINTAIN:
            payload["projected_steps"] = [
                {
                    "step": 1,
                    "action": "saipen improve",
                    "condition": "the idle-maintain route is still the route",
                }
            ]
            payload["projection_ends_at"] = (
                "improvement discovery depends on bytes it would create; projection ends there"
            )
    # T-2330 / SRC-490 R001-R002: ONE machine-readable continuation disposition
    # beside the readable action. A phase name alone must not imply that another
    # invocation is required: while a healthy declared-family gate holds the
    # frozen tree, the routed phase step is projected as the successor action
    # and the top-level action is withheld, instead of asking the host to run
    # the same REVIEW/BUILD step again with nothing executable to do.
    try:
        from saipen_engine import continuation as _continuation
        from saipen_engine.inflight import lane as _inflight_lane
        from saipen_engine.paths import project_identity as _project_identity

        _lane = _inflight_lane(project_root)
        _continuation_projection = _continuation.project(
            state,
            routed,
            subject=subject,
            lane=_lane,
            recovery_pending=bool(route.get("pending")),
            recovery_conflict=False,
            project_ref=_project_identity(project_root),
        )
        payload["continuation"] = _continuation_projection
        if _continuation_projection["disposition"] == _continuation.AWAITING_VERIFICATION:
            payload["pending_action"] = payload.get("action")
            payload["action"] = None
            payload["action_envelope"] = None
            payload["execution_instruction"] = (
                "AWAITING_VERIFICATION: awaited_operation names the running gate. "
                "Do not execute another phase step for the routed objective until "
                "its completion event; independent_work lists optional read-only "
                "work that cannot change the frozen tree."
            )
    except Exception:  # a projection never breaks routing
        payload["continuation"] = None
    return payload


def _auto_external_revalidate(
    project_root: Path,
    route: dict,
    reconciliation: dict | None,
    budget: dict,
    *,
    dry_run: bool = False,
    cache: dict | None = None,
) -> tuple[dict, dict | None]:
    """Autonomous cross-repository dependency verification and reconciliation.

    When NO_ADMISSIBLE_WORK is reached during continuation, boundedly inspect
    external dependencies, verify authoritative evidence, and canonically
    reconcile eligible local tickets via ticket resolve-external.
    """
    read_only = not dry_run and _negotiate_capability(project_root) == "read-only"
    if budget.get("left", 0) < 1 or read_only:
        return route, None
    from saipen_engine.external import revalidate_external_dependencies

    agent = _agent_for(project_root)
    budget["left"] = budget.get("left", 0) - 1
    outcome = revalidate_external_dependencies(
        project_root, agent, dry_run=dry_run, cache=cache
    )
    record = {
        "iteration": 0,
        "action": "revalidate-external",
        "kind": "revalidate-external",
        "operation": "revalidate_external",
        "discovered": outcome.get("discovered", 0),
        "inspected": outcome.get("inspected", 0),
        "revalidated": outcome.get("revalidated", 0),
        "resolved": outcome.get("resolved", []),
        "resumed_parents": outcome.get("resumed_parents", []),
        "still_blocked": outcome.get("still_blocked", []),
        "inaccessible": outcome.get("inaccessible", []),
        "ok": bool(outcome.get("ok")),
    }
    if outcome.get("resolved"):
        after_route = _route_once(project_root, reconciled=reconciliation)
        return after_route, record
    return route, record


def _continue_chain(
    project_root: Path,
    as_json: bool,
    first_route: dict,
    *,
    reconciliation: dict | None,
    doctor_budget: dict | None = None,
    external_budget: dict | None = None,
    external_cache: dict | None = None,
    external_trace: list[dict] | None = None,
    deadline: float | None = None,
) -> int:
    """Drive deterministic canonical operations until a real boundary (T-1416).

    Every iteration re-routes from CURRENT bytes after the previous operation
    commits; nothing here trusts a stale plan. Only `continue_loop`'s closed
    action vocabulary may execute, and executing anything at all is bounded by
    a hard iteration budget plus a fixed-point witness. The loop holds no
    authority of its own: each step is the same journaled canonical operation
    the model would have run.

    `deadline` (T-2109) is the host continuation's inline wall-clock bound; the
    chain's own doctor call inherits it so a repair this chain triggers is
    deferred rather than started past the boundary.
    """
    from saipen_engine import continue_loop
    from saipen_engine.operations import apply_claim, finish_ticket

    agent = _agent_for(project_root)
    # T-1792: a revalidation the doctor ran before the chain is its first step.
    trace: list[dict] = [first_route["doctor"]] if first_route.get("doctor") else []
    if external_trace:
        trace.extend(external_trace)
    doctor_budget = doctor_budget if doctor_budget is not None else {"left": 5}
    external_budget = external_budget if external_budget is not None else {"left": 1}
    external_cache = external_cache if external_cache is not None else {}
    iterations = 0
    refinements = 0
    route = first_route
    # The fixed-point witness is (canonical state, routed action): an operation
    # on derived state (a projection rebuild, a refinement) moves routing
    # WITHOUT journaling STATE, and calling that a fixed point would report a
    # defect where the chain made progress.
    def _witness(current: dict) -> tuple[str, str]:
        return (
            continue_loop.state_identity(current["state"], current["board_text"]),
            str(current["routed"].get("action") or ""),
        )

    seen = {_witness(route)}
    while True:
        routed = route["routed"]
        state = route["state"]
        board = route["board"]
        kind = continue_loop.classify_route(routed, state, board)
        if kind in (
            continue_loop.REFRESH_FUTURE_GATE,
            continue_loop.REFINE_FUTURE_GATE,
        ) and _negotiate_capability(project_root) == "read-only":
            # Read-only mode detects and reports; it never mutates derived
            # state. The route still names the mechanical repair truthfully.
            payload = _route_payload(
                project_root, route, reconciliation=reconciliation, dry_run=False, kind=kind
            )
            payload["continue_trace"] = trace
            payload["iterations"] = iterations
            payload["stop_reason"] = "boundary"
            payload["detail"] = (
                "current session capability is read-only: the future gate projection "
                + (
                    f"is {routed.get('detail', 'not current')} and is reported, "
                    "not repaired"
                )
            )
            _emit(payload, as_json)
            return 0
        if kind == continue_loop.REFINE_FUTURE_GATE and refinements >= (
            continue_loop.MAX_REFINEMENTS_PER_CHAIN
        ):
            # Bounded per chain: a 45-record corpus must not consume one
            # autonomous invocation. The verdict is already persisted, so
            # ordinary routing resumes exactly where it would have.
            trace.append(
                {
                    "iteration": iterations + 1,
                    "action": str(routed.get("action") or ""),
                    "kind": kind,
                    "ok": True,
                    "skipped": "REFINEMENT_BUDGET_EXHAUSTED",
                    "detail": (
                        f"refinement budget {continue_loop.MAX_REFINEMENTS_PER_CHAIN} "
                        "per continue chain is spent; the record stays "
                        "NEEDS_REVIEW and ordinary routing continues"
                    ),
                }
            )
            break
        if kind in (
            continue_loop.FINISH_AT_SHIP,
            continue_loop.ADOPT,
            continue_loop.APPLY_APPEND,
            continue_loop.PROMOTE_FUTURE_GATE,
            continue_loop.REFRESH_FUTURE_GATE,
            continue_loop.REFINE_FUTURE_GATE,
            continue_loop.APPLY_AUDIT_INGEST,
            continue_loop.APPLY_REBIND_HOME,
        ):
            before_event = state.get("last_event")
            closure: dict = {}
            if kind == continue_loop.APPLY_REBIND_HOME:
                from saipen_engine.operations import rebind_home_auto

                outcome = rebind_home_auto(project_root, agent, dry_run=False)
                ticket = None
                step_ok = bool(outcome.ok)
                step_code = str(outcome.code or "HOST_BINDING_CONVERGED")
                failure_payload = outcome.to_dict()
                operation_name = "rebind_home_auto"
            elif kind == continue_loop.APPLY_AUDIT_INGEST:
                outcome, _rc = _perform_audit_ingest(project_root, agent, dry_run=False)
                ticket = outcome.get("work") or outcome.get("ticket")
                step_ok = bool(outcome.get("ok"))
                step_code = str(outcome.get("code") or "AUDIT_INGESTED")
                failure_payload = outcome
                operation_name = "audit_ingest"
            elif kind == continue_loop.APPLY_APPEND:
                from saipen_engine.source_append import apply_append

                ticket = routed.get("ticket")
                outcome = apply_append(project_root, str(routed.get("receipt")), actor=agent)
                step_ok, step_code, failure_payload = (
                    bool(outcome.get("ok")),
                    str(outcome.get("code")),
                    outcome,
                )
                operation_name = "apply_append"
            elif kind == continue_loop.REFRESH_FUTURE_GATE:
                # Rebuilding the derived projection is a mechanical repair of
                # derived state: no BOARD line, no ticket, no authority.
                from saipen_engine import future_gate as _chain_gates

                outcome = _chain_gates.refresh_if_needed(project_root)
                ticket = None
                step_ok = True
                step_code = "FUTURE_GATE_REFRESHED"
                failure_payload = outcome
                operation_name = "future_refresh"
            elif kind == continue_loop.REFINE_FUTURE_GATE:
                from saipen_engine import future_gate as _chain_gates

                refinements += 1
                outcome = _chain_gates.refine(
                    project_root,
                    str(routed.get("future_gate") or ""),
                    board_tickets=board["tickets"],
                )
                ticket = None
                step_ok = bool(outcome.get("ok"))
                step_code = str(outcome.get("code"))
                failure_payload = outcome
                operation_name = "future_refine"
            elif kind == continue_loop.PROMOTE_FUTURE_GATE:
                # T-1614: consuming an eligible deferred gate is the same
                # mechanical canonical mutation as an append, so `cc` executes
                # it instead of stopping to hand advice back. The promotion
                # owner re-checks eligibility against CURRENT bytes, so a gate
                # that stopped being eligible in the meantime refuses here
                # rather than filing Work.
                gate_id = str(routed.get("future_gate") or "")
                outcome, _rc = _execute_future_promotion(
                    project_root,
                    gate_id,
                    False,
                    tickets=board["tickets"],
                )
                ticket = outcome.get("ticket")
                step_ok, step_code, failure_payload = (
                    bool(outcome.get("ok")),
                    str(outcome.get("code")),
                    outcome,
                )
                operation_name = "future_promote"
            else:
                doing = next(t for t in board["tickets"].values() if t["section"] == "## DOING")
                ticket = doing["id"]
                if kind == continue_loop.FINISH_AT_SHIP:
                    result = finish_ticket(project_root, ticket, agent)
                    operation_name = "ticket_done"
                    if result.ok:
                        # T-1778: the receipt closure `ticket done` runs
                        # (T-1666), so a Work finished here does not leave
                        # its fully covered Source ACTIVE.
                        _close_finished_receipts(project_root, closure, works=[ticket])
                else:
                    # T-1436: the resumed parent is UNCLAIMED, so the router's own
                    # adoption action is the next mechanical step. It is the same
                    # canonical claim the model would run; the operation re-checks
                    # ownership and refuses a live foreign claim at apply time.
                    result = apply_claim(project_root, ticket, agent, explicit=True)
                    operation_name = "claim"
                step_ok, step_code, failure_payload = (
                    bool(result.ok),
                    result.code,
                    result.to_dict(),
                )
            after_route = (
                _route_once(project_root, reconciled=reconciliation) if step_ok else None
            )
            if after_route is not None and after_route["emitted"] is not None:
                # T-1792: the chain's own write can stale the receipt. The
                # finish plan persists this repair route for restart; only a
                # native host caller carries the hard inline deadline.
                after_route = _auto_doctor(
                    project_root, after_route, reconciliation, doctor_budget,
                    deadline=deadline,
                )
            trace.append(
                {
                    "iteration": iterations + 1,
                    "action": str(routed.get("action") or ""),
                    "kind": kind,
                    "operation": operation_name,
                    "ticket": ticket,
                    "result": step_code,
                    "ok": step_ok,
                    "before_last_event": before_event,
                    "after_last_event": (
                        after_route["state"].get("last_event") if after_route is not None else None
                    ),
                }
            )
            if closure.get("source_closed"):
                trace[-1]["source_closed"] = closure["source_closed"]
            if after_route is not None and after_route.get("doctor"):
                trace.append(after_route["doctor"])
            if not step_ok:
                payload = dict(failure_payload)
                payload.update(
                    {
                        "recovery_pending": bool(route["pending"]),
                        "parked_work": _parked_brief(route["parked"]),
                        "continue_trace": trace,
                        "iterations": iterations,
                        "stop_reason": "refusal",
                    }
                )
                _emit(payload, as_json)
                return 1
            iterations += 1
            if after_route is None:  # unreachable; keeps the bound explicit
                break
            if iterations >= continue_loop.max_iterations():
                payload = {
                    "ok": True,
                    "code": continue_loop.CONTINUE_BUDGET_EXHAUSTED,
                    "iterations": iterations,
                    "last_operation": trace[-1]["operation"],
                    "canonical_next_action": str(after_route["routed"].get("action") or ""),
                    "continue_trace": trace,
                    "stop_reason": "budget",
                    "detail": (
                        f"the deterministic chain reached the hard "
                        f"{continue_loop.max_iterations()}-iteration bound; no silent "
                        "success was claimed"
                    ),
                }
                _emit(payload, as_json)
                return 0
            route = after_route
            identity = _witness(route)
            if identity in seen:
                payload = {
                    "ok": True,
                    "code": continue_loop.CONTINUE_FIXED_POINT,
                    "iterations": iterations,
                    "last_operation": trace[-1]["operation"],
                    "canonical_next_action": str(route["routed"].get("action") or ""),
                    "continue_trace": trace,
                    "stop_reason": "fixed-point",
                    "detail": (
                        "an executed canonical operation left phase, task, last_event "
                        "and BOARD byte-identical and the same action routed again; "
                        "this is a deterministic fixed point / repeated-refusal defect, "
                        "not progress"
                    ),
                }
                _emit(payload, as_json)
                return 0
            seen.add(identity)
            continue
        if (
            routed.get("stop_reason") == "NO_ADMISSIBLE_WORK"
            and external_budget.get("left", 0) > 0
        ):
            after_ext, ext_record = _auto_external_revalidate(
                project_root,
                route,
                reconciliation,
                external_budget,
                dry_run=False,
                cache=external_cache,
            )
            if ext_record:
                ext_record["iteration"] = iterations + 1
                trace.append(ext_record)
            if ext_record and ext_record.get("resolved"):
                route = after_ext
                identity = _witness(route)
                if identity not in seen:
                    seen.add(identity)
                    continue
        if kind == continue_loop.IDLE_MAINTAIN:
            # The single bounded Improve fallthrough keeps its existing owner
            # and semantics; the hold from ROOT B gates it when it must, and
            # the chain trace rides along on its outcome.
            return _continue_improve_fallthrough(
                project_root,
                as_json,
                False,
                routed,
                route["parked"],
                route["pending"],
                reconciliation,
                chain_trace=trace,
                iterations=iterations,
            )
        # A gate may refuse only AFTER preceding deterministic steps finish.
        # Preserve that refusal exactly; the ordinary success projection would
        # otherwise turn the final red boundary into ok:true and exit 0.
        payload = (
            dict(route["emitted"])
            if route["emitted"] is not None
            else _route_payload(
                project_root, route, reconciliation=reconciliation, dry_run=False, kind=kind
            )
        )
        payload["continue_trace"] = trace
        payload["iterations"] = iterations
        payload["stop_reason"] = routed.get("stop_reason") or (
            "refusal" if route["emitted"] is not None else "boundary"
        )
        _emit(payload, as_json)
        return route["rc"]


#: T-1792 (SRC-253), T-1818 (SRC-277): conformance statuses whose canonical cure is re-running
#: the validator -- the evidence aged, is absent, another validator version wrote it, or code
#: changes invalidated an earlier failure. CURRENT_FAIL is a measured failure, INVALID_RECEIPT
#: an integrity question, and fabricated future-dated receipts stop.
_DOCTOR_REVALIDATE = frozenset({"STALE_PASS", "NOT_RUN", "VALIDATOR_VERSION_MISMATCH"})


def _auto_doctor(
    project_root: Path,
    route: dict,
    reconciliation: dict | None,
    budget: dict,
    *,
    dry_run: bool = False,
    deadline: float | None = None,
) -> dict:
    """Self-healing continuation, stage 3 (T-1792, SRC-253, T-1818): ONE revalidation.

    A `cc` whose route the conformance gate refused for stale evidence handed
    the operator `saipen validate` and stopped; they had to leave the cc
    workflow, run it and send cc again (the Wintage STALE_PASS incident). The
    doctor runs that exact canonical command -- its only write is the receipt
    -- re-reads the decision through a fresh route from current bytes, and
    resumes the original continuation. Bounded: one revalidation per cc
    (`budget`); a receipt that is stale again right after it, a validator
    that does not reach CURRENT_PASS, a status outside _DOCTOR_REVALIDATE or
    a read-only session stops with the gate's own refusal and a `doctor`
    record naming why. It writes nothing else: a LOG line after the receipt
    would make the receipt stale again.

    T-2109: when the caller is a HOST continuation (`deadline` set), the
    inline repair is also bounded in wall-clock time. An operation whose own
    budget cannot fit that window -- `saipen work reverify`, whose verification
    command may run for the engine's full capture budget -- is DEFERRED: the
    route's canonical command is returned as the action for this turn instead
    of being executed inside the launcher call the host kills.
    """
    emitted = route.get("emitted") or {}

    def _remaining() -> float | None:
        if deadline is None:
            return None
        return deadline - time.monotonic()

    def _defer(record: dict, canonical_cmd: str, operation: str) -> dict:
        record["stage"] = "DEFERRED"
        record["ok"] = False
        record["operation"] = operation
        record["why_stopped"] = (
            "the host continuation boundary is bounded: "
            f"'{canonical_cmd}' does not fit the inline budget, so it is the "
            "action to execute in this turn, never work inside this routing call"
        )
        deferred = dict(route)
        deferred["emitted"] = {**emitted, "doctor": record}
        return deferred

    status = emitted.get("conformance_status")
    can_revalidate = status in _DOCTOR_REVALIDATE
    if not can_revalidate and status == "STALE_FAIL":
        # T-1823: the safety question is TYPED, never textual. "Does this
        # refusal's sentence avoid a word?" is not a conformance condition: any
        # rewording of `detail` minted revalidation authority, and a genuinely
        # fabricated receipt could buy one by saying something else. The
        # authority to revalidate a measured FAIL therefore comes from
        # re-measuring the receipt through its single owner, whose STALE
        # statuses now carry the closed code of the condition that produced
        # them; only the recoverable codes -- the receipt is a stale VIEW of
        # the current tree -- may be cured by the canonical validator, and only
        # under active authorized work. A fabricated future timestamp, an
        # unavailable identity or any unknown/absent code fails closed, and no
        # revalidation can ever manufacture operator authority: it re-runs the
        # validator and re-reads the gate, nothing else.
        from saipen_engine.conformance import conformance_status, stale_recoverable

        try:
            live = conformance_status(project_root, gate="core")
        except Exception:
            live = {}
        recoverable = stale_recoverable(live)
        ticket_val = route.get("ticket")
        ticket_id = ticket_val.get("id") if isinstance(ticket_val, dict) else ticket_val
        task_val = route.get("task")
        task_active = (task_val not in (None, "", "none")) or (ticket_id not in (None, "", "none"))
        goal_active = route.get("execution_intent") == "goal"
        if not (task_active or goal_active):
            state_file = project_root / ".saipen" / "STATE.md"
            st = parse_state(state_file.read_text(encoding="utf-8")) if state_file.is_file() else {}
            st_task = st.get("task")
            task_active = st_task not in (None, "", "none")
            goal_active = st.get("execution_intent") == "goal"
        if recoverable and (task_active or goal_active):
            can_revalidate = True

    canonical_cmd = str(emitted.get("canonical_next_command") or "").strip()
    is_pure_validate = canonical_cmd == "saipen validate" and can_revalidate
    is_reverify = bool(canonical_cmd and canonical_cmd.startswith("saipen work reverify "))

    if (
        emitted.get("code") != "CONFORMANCE_UNHEALTHY"
        or (not is_pure_validate and not is_reverify)
    ):
        return route
    record = {
        "iteration": 0,
        "action": canonical_cmd,
        "kind": "revalidate-conformance" if is_pure_validate else "remediate-conformance",
        "operation": "validate" if is_pure_validate else "work-reverify",
        "status_before": status,
        "reason_before": str(emitted.get("detail") or "")[:400],
    }
    if dry_run or budget.get("left", 0) < 1 or _negotiate_capability(project_root) == "read-only":
        record["stage"] = "DIAGNOSING" if dry_run else "BLOCKED"
        record["ok"] = False
        record["why_stopped"] = (
            ("dry run: the doctor would revalidate once" if is_pure_validate else f"dry run: the doctor would execute '{canonical_cmd}'") if dry_run
            else "revalidation budget for this cc is spent" if budget.get("left", 0) < 1
            else "session capability is read-only: stale evidence is reported, not repaired"
        )
        route = dict(route)
        route["emitted"] = {**emitted, "doctor": record}
        return route

    # T-2109: a bounded host continuation never starts work it cannot finish.
    # `work reverify` runs the project's own verification command under the
    # engine's full capture budget (VALIDATOR_CAPTURE_TIMEOUT), and a cut-off
    # verification would write an honest FAIL receipt for work that may pass --
    # so it is never truncated, only deferred to the route's action.
    if is_reverify and deadline is not None:
        return _defer(
            record, canonical_cmd, "work-reverify"
        )
    remaining = _remaining()
    if (
        remaining is not None
        and remaining < max(
            _DOCTOR_MIN_INLINE_STEP_SECONDS,
            _DOCTOR_VALIDATOR_ESTIMATE_SECONDS + _DOCTOR_MIN_INLINE_STEP_SECONDS,
        )
    ):
        record["defer_reason"] = "VALIDATOR_ESTIMATE_EXCEEDS_REMAINING_BUDGET"
        record["estimated_seconds"] = _DOCTOR_VALIDATOR_ESTIMATE_SECONDS
        record["remaining_seconds"] = round(remaining, 3)
        return _defer(record, canonical_cmd, "validate")
    budget["left"] = budget.get("left", 0) - 1

    if is_reverify:
        from saipen_engine import debt as _debt_mod
        agent = _agent_for(project_root)
        remedy_commands = emitted.get("remediation_commands") or [canonical_cmd]
        reverify_cmds = [
            c for c in remedy_commands
            if isinstance(c, str) and c.startswith("saipen work reverify ")
        ]
        if not reverify_cmds:
            reverify_cmds = [canonical_cmd]

        try:
            capture = _debt_mod.capture_findings(project_root)
        except Exception:
            capture = None

        reverify_failed = False
        failure_detail = ""
        for rcmd in reverify_cmds:
            tokens = rcmd.split()
            if len(tokens) < 4:
                continue
            work_id = tokens[3]
            try:
                res = _debt_mod.reverify_work(
                    project_root,
                    work_id,
                    agent,
                    derive_default=True,
                    dry_run=False,
                    timeout=_reverify_default_timeout(),
                    capture=capture,
                )
                if not res.get("ok"):
                    reverify_failed = True
                    failure_detail = f"remediation command '{rcmd}' failed ({res.get('code')}: {res.get('detail')})"[:400]
                    break
            except Exception as exc:
                reverify_failed = True
                failure_detail = f"remediation command '{rcmd}' raised ({type(exc).__name__}: {exc})"[:400]
                break

        if reverify_failed:
            record["stage"] = "BLOCKED"
            record["ok"] = False
            record["why_stopped"] = failure_detail
            stopped = dict(route.get("emitted") or {})
            stopped["doctor"] = record
            return {**route, "emitted": stopped, "rc": 1}

    buffer = StringIO()
    with redirect_stdout(buffer):
        if deadline is None:
            rc = _validate(project_root, True)
        else:
            rc = _validate(
                project_root,
                True,
                doctor_timeout=_remaining(),
            )
    try:
        validated = json.loads(buffer.getvalue())
    except ValueError:
        validated = {"ok": False, "code": "VALIDATION_UNAVAILABLE"}
    record["result"] = validated.get("code")
    record["validator_ok"] = bool(validated.get("ok")) and rc == 0
    # A validator cut by the inline budget proves nothing: report the deferral
    # instead of dressing a killed run up as a measured conformance verdict.
    _run_error = str((validated.get("validator") or {}).get("error") or "")
    if (
        deadline is not None
        and not record["validator_ok"]
        and "timed out" in _run_error.lower()
    ):
        return _defer(record, canonical_cmd, "validate")
    after = _route_once(project_root, reconciled=reconciliation)
    # A different next route can stop requiring the crew gate. Its absence
    # must never turn failed validation, or an aged receipt, into CURRENT_PASS.
    from saipen_engine.conformance import conformance_decision

    try:
        decision = conformance_decision(project_root, gate="core")
    except Exception as exc:
        record.update(stage="BLOCKED", ok=False, why_stopped=(
            "conformance could not be established after revalidation "
            f"({type(exc).__name__}: {exc})"
        ))
        stopped = dict(after.get("emitted") or {
            "ok": False,
            "code": "CONFORMANCE_UNAVAILABLE",
            "detail": record["why_stopped"],
        })
        stopped["doctor"] = record
        return {**after, "emitted": stopped, "rc": after.get("rc") or 1}
    record["status_after"] = decision["status"]
    receipt = decision["status_block"].get("receipt") or {}
    record["receipt_after"] = {
        key: receipt.get(key)
        for key in ("receipt_id", "project_identity", "state_hash", "board_hash", "log_hash")
    }
    record["ok"] = record["validator_ok"] and decision["healthy"] and after.get("emitted") is None
    if record["ok"]:
        record["stage"] = "RESUMING"
        after["doctor"] = record
        return after
    stopped = dict(after.get("emitted") or validated)
    if stopped.get("ok"):
        stopped.update(
            ok=False,
            code="CONFORMANCE_UNHEALTHY",
            conformance_status=decision["status"],
            canonical_next_command=decision["remediation_command"],
            detail=decision["reason"],
            repair_status=decision["repair_status"],
            diagnostic=decision["diagnostic"],
            terminal=decision["remediation_command"] is None,
        )
    record["stage"] = "BLOCKED"
    record["why_stopped"] = (
        "the receipt is stale again right after one canonical revalidation: a "
        "concurrent writer or a lifecycle/hashing defect; no second revalidation "
        "in this cc"
        if decision["status"] in _DOCTOR_REVALIDATE or decision["status"] == "STALE_FAIL"
        else str(stopped.get("detail") or (
            f"the canonical validator did not reach CURRENT_PASS ({validated.get('code')})"
        ))
    )
    stopped["doctor"] = record
    after_route = {**after, "emitted": stopped, "rc": after.get("rc") or 1}
    if is_reverify and budget.get("left", 0) > 0:
        next_cmd = str(stopped.get("canonical_next_command") or "").strip()
        if next_cmd.startswith("saipen work reverify "):
            return _auto_doctor(
                project_root, after_route, reconciliation, budget,
                dry_run=dry_run, deadline=deadline,
            )
    return after_route


def _next_action(
    project_root: Path,
    as_json: bool,
    *,
    reconciliation: dict | None = None,
    fallthrough_to_improve: bool = False,
    dry_run: bool = False,
    host_bounded: bool = False,
) -> int:
    # T-2109: the host boundary answers in bounded time. The clock starts
    # BEFORE routing so the projection is charged to the budget too. Direct
    # CLI/in-process callers retain T-1792's unbounded canonical repair.
    deadline = (
        time.monotonic() + _continue_inline_budget_seconds()
        if host_bounded else None
    )
    route = _route_once(project_root, reconciled=reconciliation)
    doctor_budget = {"left": 5}
    if route["emitted"] is not None and fallthrough_to_improve:
        route = _auto_doctor(
            project_root, route, reconciliation, doctor_budget, dry_run=dry_run,
            deadline=deadline,
        )
    if route["emitted"] is not None:
        _emit(route["emitted"], as_json)
        return route["rc"]

    external_budget = {"left": 1}
    external_cache: dict[str, bool] = {}
    external_trace: list[dict] = []
    if (
        fallthrough_to_improve
        and not dry_run
        and route["routed"].get("stop_reason") == "NO_ADMISSIBLE_WORK"
        and external_budget.get("left", 0) > 0
    ):
        route, ext_record = _auto_external_revalidate(
            project_root,
            route,
            reconciliation,
            external_budget,
            dry_run=dry_run,
            cache=external_cache,
        )
        if ext_record:
            external_trace.append(ext_record)

    from saipen_engine import continue_loop

    kind = continue_loop.classify_route(route["routed"], route["state"], route["board"])
    # T-20260830_0842: the `continue` fallthrough. ONLY `saipen continue`
    # (and its aliases) may fall through to the improvement-discovery path or
    # drive the bounded chain. `saipen next` stays a pure projection and never
    # triggers a mutation. A `--dry-run` is purely observational -- the spec
    # forbids the fallthrough from generating work, and observers must see the
    # same idle-maintain verdict the prior release carried.
    if (
        fallthrough_to_improve
        and not dry_run
        and kind
        in (
            continue_loop.FINISH_AT_SHIP,
            continue_loop.ADOPT,
            continue_loop.APPLY_APPEND,
            continue_loop.APPLY_AUDIT_INGEST,
            continue_loop.PROMOTE_FUTURE_GATE,
            continue_loop.REFRESH_FUTURE_GATE,
            continue_loop.REFINE_FUTURE_GATE,
            continue_loop.APPLY_REBIND_HOME,
        )
    ):
        return _continue_chain(
            project_root,
            as_json,
            route,
            reconciliation=reconciliation,
            doctor_budget=doctor_budget,
            external_budget=external_budget,
            external_cache=external_cache,
            external_trace=external_trace,
            deadline=deadline,
        )
    if fallthrough_to_improve and not dry_run and kind == continue_loop.IDLE_MAINTAIN:
        return _continue_improve_fallthrough(
            project_root,
            as_json,
            dry_run,
            route["routed"],
            route["parked"],
            route["pending"],
            reconciliation,
            chain_trace=([route["doctor"]] if route.get("doctor") else []) + external_trace,
        )
    payload = _route_payload(
        project_root, route, reconciliation=reconciliation, dry_run=dry_run, kind=kind
    )
    if external_trace:
        payload["continue_trace"] = external_trace
    _emit(payload, as_json)
    return 0


def _explain_next(project_root: Path, as_json: bool) -> int:
    """T-1161: read-only decision-trace diagnostic (P2).

    Routes the same next action `next`/`cc` would take, then classifies WHO
    owns it via the closed disposition vocabulary. Makes the no-human-courier
    law inspectable: candidates, selected action, authority, and exactly why
    the human is or is not required. Writes nothing.
    """
    from saipen_engine.disposition import classify_carrier

    state_path = _state_path(project_root)
    if not state_path.is_file():
        _emit({"ok": False, "code": "NOT_SAIPEN_PROJECT"}, as_json)
        return 3
    # T-2279: corrupt evidence no longer refuses this read-only diagnostic;
    # the router carries it as `recovery-corrupt` with the working
    # inspection command.
    pending, conflicts, _corrupt = _scan_full(project_root)
    _corrupt_ids = [rec["op_id"] for rec in _corrupt]
    try:
        snap = snapshot.ProjectSnapshot.capture(project_root, lean=True)
    except (OSError, ValueError) as exc:
        _emit(
            {"ok": False, "code": "VALIDATION_FAILED", "detail": f"history-ownership: {exc}"},
            as_json,
        )
        return 1
    state_text = snap.state_text
    board_text = snap.board_text
    from saipen_engine.state import parse_state_or_error

    state, state_error = parse_state_or_error(state_text)
    if state_error:
        # CORE-002: an explanation of a refusal that names no route explains
        # nothing the caller can act on.
        _refusal = _malformed_route(state_text, board_text, state_error)
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "action": _refusal.get("action"),
                "reason": _refusal.get("reason"),
                "detail": f"state-malformed: {state_error}",
            },
            as_json,
        )
        return 1
    from saipen_engine.board import operator_gates, parse_board

    _parsed_board = parse_board(board_text)
    parked = _parked_work(_parsed_board["tickets"], state)
    _gates = operator_gates(_parsed_board["tickets"])
    from saipen_engine.router import (
        audit_inbox_projection,
        future_gate_projection,
        gate_route,
        pending_append_projection,
        queued_source_projection,
        route_next,
        routing_failure_code,
    )

    resolved_agent = (
        _AGENT_OVERRIDE if _AGENT_OVERRIDE is not None else (state.get("agent") or AGENT)
    )
    routed = route_next(
        state_text,
        board_text,
        pending,
        conflicts,
        current_capability=_negotiate_capability(project_root),
        current_agent=resolved_agent,
        snap=snap,
        audit_inbox=audit_inbox_projection(project_root),
        queued_source=queued_source_projection(project_root),
        pending_append=pending_append_projection(project_root),
        future_gate=future_gate_projection(project_root, board_text),
        project_root=project_root,
        corrupt_ops=_corrupt_ids,
    )
    # Explain the executable route, including the same conformance and closure
    # gates used by status/next/continue. A raw route can name a refused action.
    gated = gate_route(project_root, routed, agent=resolved_agent)
    if gated is not None:
        routed = gated
    from saipen_engine.reconcile import checkpoint_ledger_diagnostic

    diagnostic = checkpoint_ledger_diagnostic(project_root, routed)
    if diagnostic is not None:
        routed = diagnostic
    if not routed.get("ok"):
        carrier = {
            **routed,
            "code": routed.get("code") or routing_failure_code(routed),
            "action": routed.get("action"),
            "reason": routed.get("reason"),
            "next_action": routed.get("action"),
            "canonical_next_command": routed.get("canonical_next_command"),
            "recovery_pending": bool(pending),
            "terminal": bool(routed.get("terminal")),
            "diagnostic": routed.get("diagnostic"),
        }
    else:
        carrier = {
            "ok": True,
            "code": "ROUTED",
            "action": routed.get("action"),
            "reason": routed.get("reason"),
            "next_action": routed.get("action"),
            "terminal": False,
            "requires_human": bool(routed.get("requires_human")),
            "execute_in_current_agent": True,
        }
    verdict = classify_carrier(carrier)
    from saipen_engine.goal_authority import describe as describe_goal_authority

    payload = {
        "ok": True,
        "code": "EXPLAIN_NEXT",
        "goal_authority": describe_goal_authority(
            project_root, state, history_events=snap.history_events
        ),
        "state": {
            "phase": state.get("phase"),
            "task": state.get("task"),
            "execution_intent": state.get("execution_intent") or "normal",
            "converge_target": state.get("converge_target"),
        },
        "carrier": carrier if diagnostic is not None else
        {k: v for k, v in carrier.items() if v is not None},
        "disposition": verdict["disposition"],
        "owner": "user" if verdict["requires_human"] else "agent",
        "human_required": verdict["requires_human"],
        "why": verdict["reason"],
        "selected_action": verdict["action"],
        "parked_work": parked or None,
        "operator_gates": _gates or None,
        "note": (
            "internal sequencing alternatives never create a human decision; "
            "WAIT_USER requires human-owned information or authority"
        ),
    }
    # SAIHANDOFF 30.11.26: every resume answers the historical truth in the
    # SAME payload, so an agent that only calls `continue`/`next` never has to
    # guess whether the ledger is complete, partially accepted or unrepaired.
    # SAIHANDOFF VI F06: the capture already holds the history snapshot, so
    # the layered truth is derived from CURRENT observed facts -- no second
    # scan.
    try:
        from saipen_engine.history_retention import status as _history_status

        current_errors: list[str] | None = None
        if snap.history is not None:
            from saipen_engine.log import snapshot_contract_errors

            current_errors = snapshot_contract_errors(snap.history)
        payload["history"] = _history_status(project_root, errors=current_errors)
    except Exception:  # a diagnosis never fails routing
        payload["history"] = {"history_status": "UNKNOWN", "history_complete": None}
    _emit(payload, as_json)
    return 0


def _recover(project_root: Path, args: list[str], as_json: bool, dry_run: bool = False) -> int:
    args = list(args)
    adopt_legacy: list[str] = []
    attest_legacy_done: list[str] = []
    resolve_blocker: str | None = None
    resolve_next_action: str | None = None
    approved_repair_id: str | None = None
    migrate_generation = False
    normalize_log_requested = False
    quarantine_tail_requested = False
    accept_history_loss_requested = False
    standing_policy_requested = False
    standing_scope = "project"
    standing_revoke = False
    history_authority: str | None = None
    history_authority_file: str | None = None
    # T-1382: the OPERATOR'S duplicate-id decision, carried as content-bound
    # record digests. `--resolve-duplicate-id <T-###>` names the duplicated
    # identity; `--keep` / `--reassign` name the two records by their digest.
    # Line numbers are deliberately not an option: they move, and a decision
    # that could be aimed at a different row is worse than no decision.
    duplicate_id_ticket: str | None = None
    keep_record_digest: str | None = None
    reassign_record_digest: str | None = None

    def _refuse(detail: str) -> int:
        _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": detail}, as_json)
        return 2

    # Target B/E/C repair-control plane: `recover` owns the exact-match,
    # bounded-argument forms that stay reachable while ordinary work is blocked.
    # Closed grammar (hostile-regression rule): every token is consumed by a
    # known flag or the invocation is refused -- no shell tails, no surplus
    # tokens, no substring matching. The two flags may be combined so a single
    # idempotent pass can repair a multi-defect braked surface.
    #
    #   --adopt-legacy <T-###[,T-###...]>       Target E (legacy BOARD adoption)
    #   --attest-legacy-done <T-###[,T-###...]> legacy terminal completion
    #   resolve-blocker "<decision>"            Target C (operator-gated blocker)
    #   --resolve-duplicate-id <T-###>
    #       --keep <digest> --reassign <digest> T-1382 (duplicate identity)
    #
    # `--resolve-duplicate-id` carries the OPERATOR'S answer to a duplicated
    # BOARD identity: which of the two records keeps the ticket id, named by the
    # record's own digest. It is a targeted repair and combines with nothing.
    #
    # `--attest-legacy-done` is the operator's answer to a `legacy-done-review`
    # refusal: a `## DONE` record older than this project's closure contract,
    # with no execution evidence in either generation's grammar. It writes ONE
    # NOW-dated DEC recording that the historical completion stands. It
    # fabricates no `closure_mode` for a generation that had none and rewrites
    # no historical LOG line.
    #
    # `resolve-blocker` is NOT a generic unblock: it requires non-empty decision
    # text, owns ONLY an ACTIVE-phase STATE.blocker, records the authority in the
    # LOG, and archives the original bytes. `inspect <op_id>` / `resolve <op_id>`
    # / bare are handled further down.
    rest: list[str] = []
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--adopt-legacy":
            if index + 1 >= len(args):
                return _refuse("usage: recover --adopt-legacy <T-###[,T-###...]> (missing id list)")
            ids = [t.strip() for t in args[index + 1].split(",") if t.strip()]
            if not ids or any(re.fullmatch(r"T-\d+", t) is None for t in ids):
                return _refuse(
                    "recover --adopt-legacy ids must be T-### (digits), "
                    "comma-separated when several"
                )
            adopt_legacy = list(dict.fromkeys(ids))
            index += 2
            continue
        if token == "--attest-legacy-done":
            if index + 1 >= len(args):
                return _refuse(
                    "usage: recover --attest-legacy-done <T-###[,T-###...]> (missing id list)"
                )
            ids = [t.strip() for t in args[index + 1].split(",") if t.strip()]
            if not ids or any(re.fullmatch(r"T-\d+", t) is None for t in ids):
                return _refuse(
                    "recover --attest-legacy-done ids must be T-### (digits), "
                    "comma-separated when several"
                )
            attest_legacy_done = list(dict.fromkeys(ids))
            index += 2
            continue
        if token == "--migrate-generation":
            # T-1352: the exit for a project whose declared protocol major has
            # fallen behind every home that exists. `_candidate_home_errors`
            # refuses each candidate on that comparison, so without this the
            # only escape is editing a protected canonical file by hand.
            # It takes no argument: the generation is READ from the bound
            # home, never supplied, so nobody can name a generation the
            # install does not actually carry.
            migrate_generation = True
            index += 1
            continue
        if token == "normalize-log":
            # T-1356: the exit for a LOG whose line syntax refuses every
            # mutation, including the sanctioned repair that would fix it.
            # It takes no argument: the repairs are READ from the file, never
            # supplied, so nobody can name a line the LOG does not carry.
            normalize_log_requested = True
            index += 1
            continue
        if token == "quarantine-log-tail":
            # The exit for a foreign suffix after the checkpointed tail
            # (29.09.26). No argument: the cut is PROVEN from the LOG and
            # STATE.last_event, never named by the caller.
            quarantine_tail_requested = True
            index += 1
            continue
        if token == "accept-history-loss":
            # SAIHANDOFF 30.11.26: the owner-authorized exit for an explicitly
            # retired historical boundary. It takes the captured authority
            # receipt, never free prose, and no other argument: the edges are
            # READ from the live ledger and the operator decision, not named.
            accept_history_loss_requested = True
            index += 1
            continue
        if token == "standing-policy":
            # T-2280 / SAIHANDOFF VI F01/F04/F05: capture the operator's
            # standing retention policy ONCE so eligible cleanup never repeats
            # the per-gap ceremony. The trusted channel is the CLOSED policy
            # capsule (`saipen authority capture --file <capsule.json>`, then
            # --authority SRC-###, or --authority-file <capsule path>): an
            # unrelated handoff or receipt cannot parse as a grant; the durable
            # identity-bound record survives source receipt archival.
            standing_policy_requested = True
            index += 1
            continue
        if token == "--scope":
            if index + 1 >= len(args):
                return _refuse(
                    "usage: recover standing-policy --scope <project|fleet> "
                    "(missing scope)"
                )
            scope_value = args[index + 1].strip()
            if scope_value not in ("project", "fleet"):
                return _refuse(
                    "recover standing-policy --scope takes 'project' or 'fleet', "
                    f"never {scope_value!r}"
                )
            standing_scope = scope_value
            index += 2
            continue
        if token == "--revoke":
            standing_revoke = True
            index += 1
            continue
        if token == "--authority":
            if index + 1 >= len(args):
                return _refuse(
                    "usage: recover accept-history-loss --authority SRC-### "
                    "(missing captured operator receipt)"
                )
            authority_value = args[index + 1].strip()
            if re.fullmatch(r"SRC-\d+", authority_value) is None:
                return _refuse(
                    "recover accept-history-loss --authority takes a captured "
                    "source receipt id (SRC-###), never free text"
                )
            history_authority = authority_value
            index += 2
            continue
        if token == "--authority-file":
            if index + 1 >= len(args):
                return _refuse(
                    "usage: recover accept-history-loss --authority-file "
                    "<operator SAIHANDOFF path> (missing file)"
                )
            history_authority_file = args[index + 1].strip()
            if not history_authority_file:
                return _refuse(
                    "recover accept-history-loss --authority-file needs the exact "
                    "operator handoff document path"
                )
            index += 2
            continue
        if token == "--resolve-duplicate-id":
            if index + 1 >= len(args):
                return _refuse(
                    "usage: recover --resolve-duplicate-id <T-###> "
                    "--keep <digest> --reassign <digest> (missing ticket id)"
                )
            candidate = args[index + 1].strip()
            if re.fullmatch(r"T-\d+", candidate) is None:
                return _refuse(
                    "recover --resolve-duplicate-id requires the duplicated "
                    "ticket id (T-###), exactly as `saipen recover` printed it"
                )
            duplicate_id_ticket = candidate
            index += 2
            continue
        if token in ("--keep", "--reassign"):
            if index + 1 >= len(args):
                return _refuse(f"usage: recover {token} <64-hex record digest> (missing digest)")
            candidate = args[index + 1].strip().lower()
            if re.fullmatch(r"[0-9a-f]{64}", candidate) is None:
                return _refuse(
                    f"recover {token} takes the 64-hex record digest printed by "
                    "`saipen recover`, not a line number -- a line number moves "
                    "and cannot address a record"
                )
            if token == "--keep":
                keep_record_digest = candidate
            else:
                reassign_record_digest = candidate
            index += 2
            continue
        if token == "--apply-approved-repair":
            if index + 1 >= len(args):
                return _refuse("usage: recover --apply-approved-repair <repair_id> (missing id)")
            candidate = args[index + 1].strip()
            if re.fullmatch(r"[0-9a-f]{64}", candidate) is None:
                return _refuse(
                    "recover --apply-approved-repair requires the 64-hex repair id "
                    "printed by a prior `saipen recover` plan"
                )
            approved_repair_id = candidate
            index += 2
            continue
        if token == "resolve-next-action":
            # T-1358: the operator gate for a `next_action` the router cannot
            # project. Same shape as `resolve-blocker` and for the same reason:
            # tokens up to the next flag, unquoted, because a quote character
            # disqualifies the whole line from the canonical grammar.
            words: list[str] = []
            index += 1
            # A real flag ends the decision; a BARE `--` does not. The
            # canonical WAIT grammar is `WAIT: <category> -- <text>`, so
            # treating the separator as a flag boundary made every legal WAIT
            # value unsuppliable and dropped the rest of the line, `--json`
            # included, into the unknown-argument refusal.
            while index < len(args) and not (args[index].startswith("--") and len(args[index]) > 2):
                words.append(args[index])
                index += 1
            proposed = " ".join(words).strip()
            if not proposed:
                return _refuse(
                    "recover resolve-next-action requires an authority Source; "
                    "usage: saipen [--json] recover resolve-next-action "
                    "<SRC-###>. Capture the original witnessed scoped capsule "
                    "with authority capture; supplied action text grants no authority"
                )
            resolve_next_action = proposed
            continue
        if token == "resolve-blocker":
            # T-1357: the decision is every following token up to the next
            # flag, joined by single spaces -- NOT one quoted argument. The
            # guard's canonical grammar refuses any command containing a quote
            # character, deliberately, because quoting is how a compound
            # expression hides inside one that looks canonical. So the engine's
            # own `saipen recover resolve-blocker "<decision>"` could never
            # classify as a canonical operation: it became an ordinary shell
            # effect and was refused under the very invalid state it was
            # printed to repair. Widening the grammar would reopen that hole;
            # the command fits the grammar instead.
            words: list[str] = []
            index += 1
            # A real flag ends the decision; a BARE `--` does not. The
            # canonical WAIT grammar is `WAIT: <category> -- <text>`, so
            # treating the separator as a flag boundary made every legal WAIT
            # value unsuppliable and dropped the rest of the line, `--json`
            # included, into the unknown-argument refusal.
            while index < len(args) and not (args[index].startswith("--") and len(args[index]) > 2):
                words.append(args[index])
                index += 1
            decision = " ".join(words).strip()
            if not decision:
                return _refuse(
                    "recover resolve-blocker requires non-empty decision receipt; "
                    "usage: recover resolve-blocker <SRC-###>. Capture the original "
                    "witnessed scoped capsule with authority capture; plain "
                    "decision text grants no authority"
                )
            resolve_blocker = decision
            continue
        rest.append(token)
        index += 1
    args = rest
    if args and args[0] not in ("inspect", "resolve"):
        # Closed grammar: no unknown/surplus token is silently treated as a bare
        # `recover`. `inspect` and `resolve` carry their own arity checks below.
        return _refuse(
            f"unknown recover argument(s) {args!r}; usage: recover "
            "[--adopt-legacy <T-###[,T-###...]>] "
            "[--attest-legacy-done <T-###[,T-###...]>] "
            "[--resolve-duplicate-id <T-###> --keep <digest> --reassign <digest>] "
            "[--migrate-generation] "
            "[normalize-log] "
            "[quarantine-log-tail] "
            "[resolve-blocker <SRC-###>] "
            "[resolve-next-action <SRC-###>] "
            "[--apply-approved-repair <repair_id>] "
            "[accept-history-loss --authority SRC-### | --authority-file <path>] "
            "[standing-policy [--scope project|fleet] [--revoke] "
            "--authority SRC-### | --authority-file <path>] "
            "| recover inspect <op_id> | recover resolve <op_id> [--resolution <mode>]"
        )
    if keep_record_digest or reassign_record_digest:
        if duplicate_id_ticket is None:
            return _refuse(
                "--keep/--reassign carry a duplicate-id DECISION and mean nothing "
                "without `--resolve-duplicate-id <T-###>`; the exact command for "
                "each choice is printed as `duplicate_id_decision.choices`"
            )
    if duplicate_id_ticket is not None:
        # T-1382: a targeted repair, not a journal replay, and it combines with
        # nothing -- exactly like `normalize-log` and `--migrate-generation`.
        # It runs BEFORE the plan machinery for the same reason: the operator's
        # decision is about the bytes on disk now, and the plan machinery would
        # need the very duplicate it resolves to be addressable first.
        if (
            keep_record_digest is None
            or reassign_record_digest is None
            or normalize_log_requested
            or quarantine_tail_requested
            or migrate_generation
            or adopt_legacy
            or attest_legacy_done
            or resolve_blocker
            or resolve_next_action
            or approved_repair_id
        ):
            return _refuse(
                "recover --resolve-duplicate-id takes exactly "
                "`--keep <digest> --reassign <digest>` and combines with nothing "
                "else; run the other decisions in their own pass"
            )
        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        _ho = _ensure_handover(project_root, as_json, dry_run)
        if _ho is not None:
            return _ho
        from saipen_engine.reconcile import resolve_duplicate_id

        resolved = resolve_duplicate_id(
            project_root,
            _agent_for(project_root),
            duplicate_id_ticket,
            keep_record_digest,
            reassign_record_digest,
            dry_run=dry_run,
        )
        _emit(resolved, as_json)
        return 0 if resolved.get("ok") else 1
    if accept_history_loss_requested:
        # SAIHANDOFF 30.11.26: bootstrap-independent by design. This branch
        # runs BEFORE every ledger-reading repair and cannot be blocked by the
        # contract it exists to retire: it reads only the tolerant snapshot,
        # proves that the damage is exactly a missing parent edge, requires the
        # captured authority receipt and writes one small atomic record.
        if args or migrate_generation or normalize_log_requested or quarantine_tail_requested:
            return _refuse(
                "recover accept-history-loss combines with nothing else; it reads "
                "the retired edges from the live ledger"
            )
        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        if history_authority and history_authority_file:
            return _refuse(
                "recover accept-history-loss takes ONE authority: either "
                "`--authority SRC-###` or `--authority-file <handoff>`, not both"
            )
        from saipen_engine.history_retention import accept as accept_history_loss

        authority_policy = None
        if not history_authority and not history_authority_file:
            # T-2294 R002: an already-captured standing retention policy is
            # spendable directly; refusing to spend it here deadlocked
            # projects whose only remaining action was accept-history-loss
            # (SAIHANDOFF 03.12.26, _BZDECOMP). Fail closed with the
            # bounded observation when nothing effective is captured.
            from saipen_engine.history_retention import (
                standing_policy,
                standing_policy_observation,
            )

            authority_policy = standing_policy(project_root)
            if authority_policy is None:
                _emit(
                    {
                        "ok": False,
                        "code": "AUTHORITY_REQUIRED",
                        "detail": "no effective standing retention policy is "
                        "captured for this project; capture it once with "
                        "`saipen recover standing-policy --authority-file "
                        "<operator SAIHANDOFF path>`, or pass `--authority "
                        "SRC-###` / `--authority-file <handoff>` explicitly",
                        "standing_policy": standing_policy_observation(project_root),
                    },
                    as_json,
                )
                return 1
        accepted = accept_history_loss(
            project_root,
            _agent_for(project_root),
            authority=history_authority,
            dry_run=dry_run,
            authority_file=history_authority_file,
            authority_policy=authority_policy,
        )
        _emit(accepted.to_dict(), as_json)
        return 0 if accepted.ok else 1
    if standing_policy_requested:
        # T-2280 / SAIHANDOFF VI F01: the ONE place the operator's standing
        # retention policy is captured. Authority is the CLOSED capsule the
        # operator supplied (captured via `saipen authority capture`, spent
        # here through --authority SRC-### or --authority-file <capsule>).
        # The durable identity-bound record under
        # `.saipen/recovery/history-retention/policy.json` (project) or the
        # bound home's (fleet) is what `continue` later spends; it survives
        # restart, source receipt archival and ticket closure, and it can be
        # revoked only through the same capsule authority.
        if args or migrate_generation or normalize_log_requested or quarantine_tail_requested:
            return _refuse(
                "recover standing-policy combines with nothing else; it captures "
                "the operator's standing retention policy"
            )
        if accept_history_loss_requested:
            return _refuse(
                "recover standing-policy and accept-history-loss are separate "
                "decisions; run them one at a time"
            )
        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        from saipen_engine.history_retention import establish_standing_policy

        established = establish_standing_policy(
            project_root,
            _agent_for(project_root),
            authority_file=history_authority_file,
            authority=history_authority,
            scope=standing_scope,
            revoke=standing_revoke,
            dry_run=dry_run,
        )
        _emit(established.to_dict(), as_json)
        return 0 if established.ok else 1
    if history_authority is not None or history_authority_file is not None:
        route = (
            f"--authority {history_authority}"
            if history_authority
            else f'--authority-file "{history_authority_file}"'
        )
        return _refuse(
            "recover --authority/--authority-file mean nothing without "
            f"`accept-history-loss`; run `saipen recover accept-history-loss {route}`"
        )
    if quarantine_tail_requested:
        # A targeted repair like `normalize-log`: it runs before the
        # pending-operation machinery, which reads the ledger this repair
        # exists to make readable, and combines with nothing.
        if args or migrate_generation or normalize_log_requested:
            return _refuse(
                "recover quarantine-log-tail takes no other argument; it proves "
                "the cut from the LOG and STATE.last_event"
            )
        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        _ho = _ensure_handover(project_root, as_json, dry_run)
        if _ho is not None:
            return _ho
        from saipen_engine.operations import quarantine_log_tail

        quarantined = quarantine_log_tail(project_root, _agent_for(project_root), dry_run=dry_run)
        _emit(quarantined.to_dict(), as_json)
        return 0 if quarantined.ok else 1
    if normalize_log_requested:
        # T-1356: a targeted repair, not a journal replay. It runs before the
        # pending-operation machinery for the same reason `--migrate-generation`
        # does -- that machinery reads the LOG this repair exists to make
        # readable -- and combines with nothing.
        if args or migrate_generation:
            return _refuse(
                "recover normalize-log takes no other argument; it reads the "
                "repairs from the LOG itself"
            )
        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        _ho = _ensure_handover(project_root, as_json, dry_run)
        if _ho is not None:
            return _ho
        from saipen_engine.operations import normalize_log

        normalized = normalize_log(project_root, _agent_for(project_root), dry_run=dry_run)
        _emit(normalized.to_dict(), as_json)
        return 0 if normalized.ok else 1
    if migrate_generation:
        # T-1352: a targeted repair, not a journal replay, so it runs before
        # the pending-operation machinery and combines with nothing.
        if args:
            return _refuse(
                "recover --migrate-generation takes no other argument; it reads "
                "the generation from the bound home"
            )
        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        _ho = _ensure_handover(project_root, as_json, dry_run)
        if _ho is not None:
            return _ho
        from saipen_engine.operations import migrate_saipen_generation

        migrated = migrate_saipen_generation(
            project_root, _agent_for(project_root), dry_run=dry_run
        )
        _emit(migrated.to_dict(), as_json)
        return 0 if migrated.ok else 1
    # `saipen recover inspect <op_id>` -- read-only conflict inspection.
    # Closed grammar: exactly one positional <op_id> (hostile-regression, P0#1).
    if args and args[0] == "inspect":
        if len(args) != 2:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "recover inspect requires exactly <op_id>",
                },
                as_json,
            )
            return 2
        from saipen_engine.journal import inspect_op

        result = inspect_op(project_root, args[1])
        _emit(result, as_json)
        return 0 if result.get("ok") else 1
    # `saipen recover resolve <op_id> [--resolution accept_live|replan|reconcile]` --
    # the explicit conflict-resolution lifecycle (NITRO dogfood III, T-594).
    # Closed grammar (hostile-regression, P0#1): exactly `<op_id>` OR
    # `<op_id> --resolution <accept_live|replan|reconcile>`. Unknown/surplus
    # tokens and a
    # missing/unknown --resolution value are refused here; resolve_conflict is
    # NEVER called with a defaulted accept_live from malformed input.
    if args and args[0] == "resolve":
        from saipen_engine.journal import RESOLUTION_CLASSES

        rest = args[1:]
        if len(rest) == 0:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "recover resolve needs <op_id>",
                },
                as_json,
            )
            return 2
        op_id = rest[0]
        extra = rest[1:]
        resolution = "accept_live"
        if extra:
            if extra[0] == "--resolution":
                if len(extra) != 2:
                    _emit(
                        {
                            "ok": False,
                            "code": "VALIDATION_FAILED",
                            "detail": "usage: recover resolve <op_id> "
                            "--resolution <" + "|".join(RESOLUTION_CLASSES) + ">",
                        },
                        as_json,
                    )
                    return 2
                if extra[1] not in RESOLUTION_CLASSES:
                    _emit(
                        {
                            "ok": False,
                            "code": "VALIDATION_FAILED",
                            "detail": "unknown resolution "
                            + repr(extra[1])
                            + "; use "
                            + "|".join(RESOLUTION_CLASSES),
                        },
                        as_json,
                    )
                    return 2
                resolution = extra[1]
            else:
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": f"unexpected token {extra[0]!r}; usage: "
                        "recover resolve <op_id> "
                        "[--resolution <" + "|".join(RESOLUTION_CLASSES) + ">]",
                    },
                    as_json,
                )
                return 2
        from saipen_engine.journal import resolve_conflict

        if dry_run:
            _emit(
                {
                    "ok": False,
                    "code": "DRY_RUN_UNSUPPORTED",
                    "detail": "dry_run not supported for recovery mutations",
                },
                as_json,
            )
            return 1
        if _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        _ho = _ensure_handover(project_root, as_json, dry_run=False)
        if _ho is not None:
            return _ho
        result = resolve_conflict(project_root, op_id, resolution, agent=_agent_for(project_root))
        _emit(result, as_json)
        return 0 if result.get("ok") else 1
    # W2-001/W2-002 (audit fdc73e06): bare recovery is a MUTATION with a
    # closed grammar. Any non-empty argument list that is not exactly
    # `inspect <op_id>` / `resolve <op_id> ...` is VALIDATION_FAILED with
    # zero writes -- a stray token must never silently authorize replay.
    if args and args[0] not in ("inspect", "resolve"):
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "recover takes no arguments (bare recover), or "
                "`inspect <op_id>` / `resolve <op_id> [--resolution "
                "|".join(RESOLUTION_CLASSES)
                + "]`; unexpected: "
                + " ".join(args),
            },
            as_json,
        )
        return 2
    pending, _conflicts, _corrupt = _scan_full(project_root)
    # CORE-003: corrupt recovery evidence checked FIRST, before conflicts
    # (hostile-regression, P1#6): a scan_pending record marked corrupt:true --
    # e.g. a symlinked OPS_DIR or an unreadable entry -- must never be replayed
    # as a normal op_id (which surfaced a generic VALIDATION_FAILED). The
    # STRUCTURED record survives to the refusal via the ONE shared payload every
    # projection uses (already scanned above by `_scan_full`, T-1014).
    if _corrupt:
        _emit(_corrupt_refusal(_corrupt), as_json)
        return 1
    if not pending:
        # CLEAN is a statement about the whole recovery responsibility, not
        # merely the absence of an interrupted journal. Reconcile the
        # machine-owned checkpoint surface before claiming it. This closes
        # the old contract hole where `recover: CLEAN` was immediately
        # followed by `continue: VALIDATION_FAILED`.
        from saipen_engine.reconcile import reconcile_protocol_state

        if _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        reconciliation = reconcile_protocol_state(
            project_root,
            _agent_for(project_root),
            dry_run=dry_run,
            adopt_legacy=adopt_legacy,
            attest_legacy_done=attest_legacy_done,
            resolve_blocker=resolve_blocker,
            resolve_next_action=resolve_next_action,
            approved_repair_id=approved_repair_id,
        )
        _emit(reconciliation, as_json)
        return 0 if reconciliation.get("ok") else 1
    # CORE-002 (audit fdc73e06): a bare `recover --dry-run` is a recovery
    # PLAN, not a refusal. The pending op set has already been gathered; the
    # dry-run path returns the planned replay targets so the caller can
    # inspect what recovery would commit without holding the writer lock or
    # writing canonical bytes. The old `DRY_RUN_UNSUPPORTED` early-return hid
    # the plan and made dry-run observationally different from a real replay.
    if dry_run:
        from saipen_engine.journal import decode_operation_record

        plan_ops = []
        for op_id in pending:
            # decode_operation_record returns a strict dict, never a
            # (record, err) tuple; a 2-tuple unpack here silently read
            # record='ok', err='record' (truthy -> plan always empty) and a
            # refusal dict raised ValueError (T-2294 R004).
            decoded = decode_operation_record(
                project_root, project_root / ".saipen" / "recovery" / "ops" / op_id
            )
            if decoded.get("ok"):
                record = decoded["record"]
                plan_ops.append(
                    {
                        "op_id": op_id,
                        "operation": record.get("operation"),
                        "stage": record.get("status"),
                        "targets": [
                            t.get("path") for t in record.get("targets", []) if isinstance(t, dict)
                        ],
                    }
                )
            else:
                plan_ops.append(
                    {
                        "op_id": op_id,
                        "decode": "REFUSED",
                        "code": decoded.get("code"),
                        "detail": decoded.get("detail"),
                    }
                )
        payload = {
            "ok": True,
            "code": "DRY_RUN_PLAN",
            "action": "recover",
            "pending_ops": pending,
            "plan": plan_ops,
            "conflicts": _conflicts,
            "adopt_legacy": adopt_legacy,
            "attest_legacy_done": attest_legacy_done,
            "resolve_blocker": resolve_blocker,
            "detail": "planned replay targets; no writes",
        }
        if _conflicts:
            payload["conflict_ops"] = _conflicts
            payload["detail"] = (
                "planned replay targets; unresolved conflict(s) block settlement: "
                + ", ".join(_conflicts)
            )
        _emit(payload, as_json)
        return 0
    if _negotiate_capability(project_root) == "read-only":
        return _capability_refusal(as_json)
    _ho = _ensure_handover(project_root, as_json, dry_run=False)
    if _ho is not None:
        return _ho
    result = auto_recover_pending(project_root)
    # T-1318 Phase H: replaying an interrupted operation SETTLES THE JOURNAL, but
    # it does not by itself have to leave the CHECKPOINT valid -- a crash between
    # PREPARE and APPLY leaves the malformed phase exactly where it was, and the
    # replay legitimately reports success. `saipen recover` promises a ONE-SHOT
    # convergence to a valid protocol state, so when the replay succeeded and the
    # checkpoint is still blocked, fall through to the ordinary reconciliation in
    # the same invocation. Bounded: at most one extra reconciliation, and it
    # never runs when the protocol state is already sound.
    if result.get("ok"):
        from saipen_engine.admission import protocol_snapshot
        from saipen_engine.reconcile import reconcile_protocol_state

        snapshot = protocol_snapshot(project_root, _agent_for(project_root))
        block = snapshot.get("block")
        # A checkpoint surface that does not exist has nothing to reconcile and
        # cannot be reconciled: `reconcile` would only re-report the absence. The
        # journal replay is then the terminal answer (a journal-only project has
        # no STATE/BOARD/LOG to repair), so the fallback is gated on the surface
        # actually being present. An operator-supplied repair flag always runs,
        # so an explicit decision against a broken surface still reports truth.
        checkpoint_present = (project_root / ".saipen" / "STATE.md").is_file()
        blocked_checkpoint = block in ("PROTOCOL_STATE_INVALID", "RECOVERY_REQUIRED")
        if (
            adopt_legacy
            or attest_legacy_done
            or resolve_blocker
            or resolve_next_action
            or (approved_repair_id)
            or (blocked_checkpoint and checkpoint_present)
        ):
            reconciliation = reconcile_protocol_state(
                project_root,
                _agent_for(project_root),
                dry_run=dry_run,
                adopt_legacy=adopt_legacy,
                attest_legacy_done=attest_legacy_done,
                resolve_blocker=resolve_blocker,
                resolve_next_action=resolve_next_action,
                approved_repair_id=approved_repair_id,
            )
            merged = dict(result)
            merged["code"] = reconciliation.get("code", result.get("code"))
            merged["ok"] = bool(reconciliation.get("ok"))
            merged["checkpoint"] = {
                "block": block,
                "detail": str(snapshot.get("detail", ""))[:200],
            }
            for key in ("changed", "targets", "detail", "adopted"):
                if reconciliation.get(key) is not None:
                    merged[key] = reconciliation.get(key)
            result = merged
    _emit(result, as_json)
    return 0 if result.get("ok") else 1


def _sub(project_root: Path, args: list[str], as_json: bool, dry_run: bool) -> int:
    """saipen sub list|status|spawn|adopt|pause|resume|sync|clean|collect|
    dispose.

    Strict grammar (SAICREW G): `list`/`sync` take zero positional args;
    `status`/`spawn`/`adopt`/`pause`/`resume`/`clean` take exactly one;
    `collect` takes zero or one; `dispose` takes one name plus an optional
    package id. Unknown or surplus tokens are a structured
    VALIDATION_FAILED with ZERO writes -- ignored garbage is never accepted
    as implied semantics. Every mutator honors --dry-run (same validation,
    same proposed outcome, ZERO writes/LOG/STATE/MANIFEST/journal).
    """
    from saipen_engine.subs import (
        sub_adopt,
        sub_clean,
        sub_collect,
        sub_disposition,
        sub_list,
        sub_pause,
        sub_reconcile,
        sub_resume,
        sub_spawn,
        sub_status,
        sub_sync,
    )

    if not args:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "sub needs an action: list|sync|status|spawn|adopt|"
                "pause|resume|reconcile|clean|collect|dispose",
            },
            as_json,
        )
        return 2
    action = args[0]
    rest = args[1:]
    grammar = {
        "list": (0, 0),
        "sync": (0, 0),
        "status": (1, 1),
        "spawn": (1, 1),
        "adopt": (1, 1),
        "pause": (1, 1),
        "resume": (1, 1),
        "reconcile": (1, 1),
        "clean": (1, 1),
        "collect": (0, 1),
        "dispose": (1, 2),
    }
    if action not in grammar:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": f"unknown sub action {action!r}; use "
                "list|sync|status|spawn|adopt|pause|resume|reconcile|clean|"
                "collect|dispose",
            },
            as_json,
        )
        return 2
    if action == "reconcile":
        # T-1435 M5: the ONE producer-owned terminal reconciliation route.
        # The producer's OWN STATE/LOG are written in one journaled
        # transaction; Core only detects, routes and dispatches -- it never
        # patches a foreign producer's files by hand and never clears open
        # work. The authorizing receipt is mandatory.
        _opts, _pos, _opt_err = _parse_value_options(rest, {"--authority": "authority"})
        if _opt_err:
            _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": _opt_err}, as_json)
            return 2
        if len(_pos) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]+", _pos[0]):
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "sub reconcile takes exactly <role> --authority SRC-###",
                },
                as_json,
            )
            return 2
        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        _ho = _ensure_handover(project_root, as_json, dry_run)
        if _ho is not None:
            return _ho
        result = sub_reconcile(
            project_root,
            _pos[0],
            _agent_for(project_root),
            authority=str(_opts.get("authority") or ""),
            dry_run=dry_run,
        )
        _emit(result.to_dict(), as_json)
        return 0 if result.ok else 1
    minimum, maximum = grammar[action]
    if len(rest) < minimum or len(rest) > maximum:
        wanted = f"exactly {minimum}" if minimum == maximum else f"at most {maximum}"
        # A short invocation is missing arguments, not carrying surplus ones. Reporting it
        # the other way round named the wrong direction and printed an empty tail --
        # `surplus: ` with nothing after it -- so the reminder to pass the argument the
        # command asked for never appeared.
        if len(rest) < minimum:
            how = f"missing {minimum - len(rest)}; got {len(rest)}"
        else:
            how = f"surplus: {' '.join(rest[maximum:])}"
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": f"sub {action} takes {wanted} positional argument(s); {how}",
            },
            as_json,
        )
        return 2
    state = parse_state(codec.read_doc(_state_path(project_root)))
    saipen_home = state.get("saipen_home") or ""
    if action in ("sync", "spawn", "adopt") and not saipen_home:
        _emit(
            {
                "ok": False,
                "code": "HOME_REQUIRED",
                "detail": "STATE.saipen_home is required; project root is "
                "not installation provenance",
            },
            as_json,
        )
        return 1
    # T-1006: sub mutators persist the CANONICAL acting seat (inherited
    # STATE.agent or explicit --agent), never a hardcoded CLI identity.
    actor = _agent_for(project_root)

    # CORE-002: list/status are read-only; all other sub actions mutate and
    # must respect the live read-only capability gate.
    if action not in ("list", "status") and not dry_run:
        if _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        _ho = _ensure_handover(project_root, as_json, dry_run)
        if _ho is not None:
            return _ho

    def _run(thunk):
        """One sub-action execution with the structured CLI boundary
        (T-1013): a residual path-length/host filesystem failure (an ID that
        passes every safe-ID check yet still breaks the host path budget) is
        a zero-write VALIDATION_FAILED refusal, never a traceback.

        T-1014: mutating sub actions previously performed the seat handover
        here, but the acting actor now folds into the op's own admissible
        transaction (W2-001) -- a rejected command writes nothing and no
        sub action moves the active seat.
        list/status are read-only and touch no ownership."""
        try:
            result = thunk()
        except OSError as exc:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"sub {action} failed on the filesystem: {type(exc).__name__}: {exc}",
                },
                as_json,
            )
            return 1
        _emit(result.to_dict(), as_json)
        return 0 if result.ok else 1

    if action == "list":
        return _run(lambda: sub_list(project_root))
    if action == "sync":
        return _run(lambda: sub_sync(project_root, saipen_home, agent=actor, dry_run=dry_run))
    if action == "status":
        return _run(lambda: sub_status(project_root, rest[0]))
    if action == "spawn":
        return _run(
            lambda: sub_spawn(project_root, rest[0], saipen_home, agent=actor, dry_run=dry_run)
        )
    if action == "adopt":
        return _run(
            lambda: sub_adopt(project_root, rest[0], saipen_home, agent=actor, dry_run=dry_run)
        )
    if action in ("pause", "resume"):
        fn = sub_pause if action == "pause" else sub_resume
        return _run(lambda: fn(project_root, rest[0], agent=actor, dry_run=dry_run))
    if action == "clean":
        return _run(lambda: sub_clean(project_root, rest[0], agent=actor, dry_run=dry_run))
    if action == "collect":
        name = rest[0] if rest else None
        return _run(lambda: sub_collect(project_root, name, agent=actor, dry_run=dry_run))
    if action == "dispose":
        package_id = rest[1] if len(rest) > 1 else None
        return _run(
            lambda: sub_disposition(project_root, rest[0], package_id, agent=actor, dry_run=dry_run)
        )
    return 2


def _crew(project_root: Path, args: list[str], as_json: bool, dry_run: bool) -> int:
    """saipen crew -- the serial full-platoon convergence circuit (SAICREW).

    `--dry-run` derives the full circuit, shows per-role health and the first
    unsatisfied stage, and writes NOTHING. Apply persists
    `execution_intent: converge` + `converge_target: crew`, runs the
    mechanical transitions (sub sync + required instances), and hands the
    semantic stage work back to the agent; `saipen crew`/`sc` then resumes
    the same target. The launcher scripts stay an OPTIONAL manual multi-window
    helper -- never `saipen crew` semantics.
    """
    if args and args[0] == "record-run":
        # T-1430: the one canonical producer of a crew_run receipt.
        rest = args[1:]
        packages: list[str] = []
        role_name = None
        index = 0
        while index < len(rest):
            token = rest[index]
            if token == "--package" and index + 1 < len(rest):
                packages.append(rest[index + 1])
                index += 2
                continue
            if token.startswith("-") or role_name is not None:
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": "crew record-run <ROLE> [--package <PACKAGE-ID>]...",
                    },
                    as_json,
                )
                return 2
            role_name = token
            index += 1
        if role_name is None:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "crew record-run <ROLE> [--package <PACKAGE-ID>]...",
                },
                as_json,
            )
            return 2
        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        from saipen_engine.crew import crew_record_run

        result = crew_record_run(
            project_root, _agent_for(project_root), role_name, packages, dry_run=dry_run
        )
        _emit(result.to_dict(), as_json)
        return 0 if result.ok else 1
    if args:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "crew accepts no positional arguments except record-run; surplus: "
                + " ".join(args),
            },
            as_json,
        )
        return 2
    from saipen_engine.crew import crew_apply, crew_plan

    # P0#4: inject the freshly negotiated current-session capability so a
    # read-only session cannot close a crew release. Second-wave P0: the
    # acting identity is the SESSION agent, never persisted STATE.agent.
    capability = _negotiate_capability(project_root)
    try:
        if dry_run:
            plan = crew_plan(
                project_root,
                current_capability=capability,
                current_agent=_agent_for(project_root),
            )
            _emit(
                {
                    "ok": plan.get("ok"),
                    "code": "CREW_PLAN",
                    "crew_complete": plan.get("crew_complete"),
                    "action_required": plan.get("action_required"),
                    "dry_run": True,
                    **plan,
                },
                as_json,
            )
            # Item 21: a valid nonterminal plan (work remains) is NOT a command
            # failure -- ok:true / exit 0. Nonzero exit is reserved for a
            # structurally invalid or refused derivation.
            return 0 if plan.get("ok") else 1
        result = crew_apply(
            project_root,
            current_capability=capability,
            current_agent=_agent_for(project_root),
        )
    except ValueError as exc:
        from userperson import UserpersonError

        if isinstance(exc, UserpersonError):
            _emit(
                {
                    "ok": False,
                    "code": exc.code,
                    "scope": exc.scope,
                    "detail": exc.detail,
                },
                as_json,
            )
            return 1
        raise
    payload = result.to_dict()
    payload.update(_crew_liveness(project_root, result, capability=capability, dry_run=dry_run))
    _emit(payload, as_json)
    return 0 if result.ok else 1


def _crew_liveness(
    project_root: Path, result: object, *, capability: str | None, dry_run: bool
) -> dict:
    """T-1159: cross-invocation liveness for actionable crew carriers.

    An actionable carrier (one that carries `action_fingerprint`: the
    CREW_BLOCKED routing carrier and the RUN_ROLE-style `CREW_ACTION` handback)
    is recorded in a rebuildable `.saipen/cache/` projection. The SAME
    fingerprint twice in a row means the previous actionable answer produced
    NO qualifying state change -- reported as CREW_STALLED instead of being
    silently re-printed forever. Any carrier without a fingerprint is engine
    progress (a mechanical stage executed, or the circuit finished) and clears
    the projection. Read-only sessions and --dry-run never write it.

    T-2358: one CREW_BLOCKED shape is NOT an actionable carrier -- the circuit
    held by closure-blocking tickets. The same state is WAIT_EXTERNAL in the
    automation transport (T-2343), because its resolution needs the named
    external/operator action, not another poll. Calling that repetition an
    "execution/conformance failure" was a false accusation against a correct
    wait, so that shape reports a truthful non-stall boundary instead.
    """
    if dry_run or capability == "read-only":
        return {}
    from saipen_engine.liveness import clear as liveness_clear
    from saipen_engine.liveness import record_actionable

    data = getattr(result, "data", None) or {}
    fingerprint = data.get("action_fingerprint")
    if not fingerprint:
        liveness_clear(project_root)
        return {}
    if (getattr(result, "code", None) or data.get("code")) == "CREW_BLOCKED":
        # ONE owner decides "this block is the external boundary":
        # crew_blocked_wait returns a WAIT only for closure-blocking tickets,
        # never for ordinary workable work or missing convergence evidence.
        from saipen_engine.crew import crew_blocked_wait

        reason = str(data.get("reason") or "")
        problems = [part.strip() for part in reason.split(";") if part.strip()]
        wait = crew_blocked_wait(data.get("plan"), problems)
        if wait:
            liveness_clear(project_root)
            return {
                "liveness": {
                    "stalled": False,
                    "verdict": "CREW_BLOCKED_EXTERNAL",
                    "blocked_by": re.findall(r"T-\d+", wait),
                    "detail": (
                        "the circuit has no executable action; the named "
                        "closure-blocking ticket(s) are an external/operator "
                        "boundary, so repeating this command cannot change the "
                        "state -- do not poll"
                    ),
                }
            }
    verdict = record_actionable(project_root, str(fingerprint))
    if verdict["stalled"]:
        return {
            "liveness": {
                "stalled": True,
                "stall_repeats": verdict["stall_repeats"],
                "verdict": "CREW_STALLED",
                "detail": (
                    "the same actionable crew state was returned again with no "
                    "qualifying state change since the previous identical "
                    "carrier; this is an execution/conformance failure, not a "
                    "user-action requirement -- do not poll"
                ),
            }
        }
    return {}


def _start_actor(project_root: Path) -> tuple[str, str]:
    """(seat, where it came from) for START, never a question to the operator.

    BOOT's order made mechanical: an explicit `--agent`, then the launcher's
    `SAIPEN_AGENT` carrier, then the project's own `STATE.agent`, then the CLI
    default for a genuinely unseated project. A host session id is none of
    these and is never consulted. Ownership contradictions are judged later by
    the canonical claim, which is the only place a seat can be refused.
    """
    if _AGENT_OVERRIDE is not None:
        return _AGENT_OVERRIDE, "explicit"
    carrier = (os.environ.get("SAIPEN_AGENT") or "").strip()
    if carrier:
        return carrier, "explicit"
    inherited = _agent_for(project_root)
    return inherited, ("inherited" if inherited != AGENT else "default")


def _start(project_root: Path, args: list[str], as_json: bool, dry_run: bool) -> int:
    """`saipen start <task>`: the ONE entry command for a new actionable task."""
    from saipen_engine.entry import USAGE, start_work

    # T-1372: the ONE way to say "the request itself changed" out loud. It is a
    # flag and not a heuristic on purpose -- every silent way to supersede a
    # refused request is a way to launder a paraphrase into the operator's seat.
    supersede_ingress = "--supersede-ingress" in args
    args = [token for token in args if token != "--supersede-ingress"]
    opts, positional, option_error = _parse_value_options(
        args,
        {
            "--priority": "priority",
            "--verify": "verify",
            "--hex": "hex",
            "--file": "file",
            "--receipt": "receipt",
        },
    )
    if option_error:
        _emit(
            {"ok": False, "code": "VALIDATION_FAILED", "detail": option_error, "usage": USAGE},
            as_json,
        )
        return 2
    text = " ".join(positional).strip() or None
    if opts.get("hex") is not None:
        decoded = _hex_decode(opts["hex"])
        if decoded is None or text:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "--hex needs even-length UTF-8 hex and no other task text",
                    "usage": USAGE,
                },
                as_json,
            )
            return 2
        text = decoded
    task_file_arg: str | None = None
    task_attachment: dict | None = None
    if opts.get("file") is not None:
        # T-1363 field finding: a long request cannot be transcribed as hex by
        # a weak model -- measured, twice, corrupted both times. A file written
        # with the host's own write tool passes through no shell, so there is
        # no quoting to get wrong and nothing to copy by hand.
        source = Path(opts["file"])
        if not source.is_absolute():
            source = project_root / source
        task_file_arg = str(source)
        try:
            raw_bytes = source.read_bytes()
            text = raw_bytes.decode("utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"--file {opts['file']!r} is not a readable UTF-8 file: {exc}",
                    "usage": USAGE,
                },
                as_json,
            )
            return 2
        # SRC-490 R003: the delivery identity is recorded beside the request,
        # so the exact source bytes stay distinguishable from a model-authored
        # summary and are preserved before any requirement derivation.
        import hashlib as _hashlib

        task_attachment = {
            "delivery": "host_file",
            "path": task_file_arg,
            "sha256": _hashlib.sha256(raw_bytes).hexdigest(),
            "size_bytes": len(raw_bytes),
        }
        if opts.get("hex") is not None or positional:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "--file carries the whole task; give no other task text",
                    "usage": USAGE,
                },
                as_json,
            )
            return 2
    receipt = opts.get("receipt")
    if receipt and text:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "--receipt resumes a captured request; give no new task text",
                "usage": USAGE,
            },
            as_json,
        )
        return 2
    if not text and not receipt:
        _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": USAGE, "usage": USAGE}, as_json)
        return 2
    priority = opts.get("priority") or "P1"
    if not re.fullmatch(r"P[0-9]", priority):
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": f"priority {priority!r} is not P0-P9",
            },
            as_json,
        )
        return 2
    if not dry_run and _negotiate_capability(project_root) == "read-only":
        return _capability_refusal(as_json)
    # T-1425: a new actionable task on a host whose persisted home is dead
    # converges first, so START is a zero-manual entry exactly like `cc`.
    _converged = _converge_home_binding(project_root, as_json, dry_run)
    if _converged is not None:
        return _converged
    actor, actor_source = _start_actor(project_root)
    result = start_work(
        project_root,
        actor,
        actor_source=actor_source,
        text=text,
        receipt=receipt,
        priority=priority,
        verify=opts.get("verify"),
        dry_run=dry_run,
        supersede_ingress=supersede_ingress,
        task_file=task_file_arg,
        attachment=task_attachment,
    )
    if result.get("code") == "STARTED":
        state_path = _state_path(project_root)
        state, _error = parse_state_or_error(codec.read_doc(state_path))
        route = _cold_route(project_root, state)
        # T-1654: START is the first command of a new task, and on a host that
        # delivers no block of its own the project block sends the agent to
        # this answer for the cold-start kernel -- so it names it, as
        # `continue` and `status` always have.
        result["cold_route"] = route
        result["load_path"] = route.get("phase_module")
        result["load"] = (
            f"saipen/phases/{str(result.get('phase') or 'SCOUT').lower()}.md"
            if route.get("phase_module")
            else None
        )
        result["execution_instruction"] = (
            "The task is claimed Work. Read load_path, then execute action now under that "
            "phase; do not run status, continue, source or recover first."
        )
    elif result.get("code") == "USER_REQUEST_RECORDED":
        result["execution_instruction"] = (
            f"Request recorded as {result.get('ticket')} ({result.get('receipt')}), "
            f"but active Work {result.get('active_ticket')} retains the execution seat. "
            f"Do not claim or mutate source for {result.get('ticket')}; "
            f"execute {result.get('action')} for {result.get('active_ticket')}."
        )
    # T-2309: the first output contract travels with the first action, so the
    # normal bootstrap does not cost a separate style call before any work.
    from saipen_engine.chat_style import presentation_summary

    presentation = presentation_summary()
    if presentation:
        result.setdefault("presentation", presentation)
    _emit(result, as_json)
    return 0 if result.get("ok") else 1


def _exact_no_args(command: str, args: list[str], as_json: bool) -> int | None:
    """Fail a closed zero-argument command grammar before its handler runs."""
    if not args:
        return None
    _emit(
        {
            "ok": False,
            "code": "VALIDATION_FAILED",
            "detail": f"{command} accepts no arguments; surplus: {' '.join(args)}",
            # T-1377: the command without the surplus IS the next command.
            "canonical_next_command": f"saipen {command}",
        },
        as_json,
    )
    return 2


def _converge_home_binding(
    project_root: Path, as_json: bool, dry_run: bool, *, allow_divergent: bool = False
) -> int | None:
    """Converge a dead home, or a divergent home during active continuation.

    The zero-manual half of T-1425 REPAIR 1. When `STATE.saipen_home` names a
    previous host/OS and a replacement runtime is already PROVEN (the
    executing engine, a verified installed carrier), the canonical
    `rebind_home_auto` operation journals the pointer here and the caller
    proceeds; when nothing is proven, that operation's own HOME_REQUIRED
    refusal is emitted and returned as the exit code, so the session gets one
    structured diagnostic instead of a guard refusal on its next tool call.

    Returns None when no convergence was needed, the session is read-only, or
    the convergence committed. NEVER guesses a path -- the candidate set is
    `host_bootstrap.replacement_candidates`, and each candidate is proved with
    the same layout/VERSION proof the explicit rebind uses.
    """
    if dry_run:
        return None
    path = _state_path(project_root)
    if not path.is_file():
        return None
    fields, error = parse_state_or_error(codec.read_doc(path))
    if error or not isinstance(fields, dict):
        return None
    from saipen_engine.state import (
        CODE_HOME_INACCESSIBLE, HOME_USABLE, binding_brake, home_refusal, persisted_home_access,
    )

    refused = home_refusal(fields.get("saipen_home"))
    if refused is None:
        return None
    if refused[0] == CODE_HOME_INACCESSIBLE:
        _emit({"ok": False, "code": CODE_HOME_INACCESSIBLE, "detail": refused[1]}, as_json)
        return 1
    home_access, _home_reason = persisted_home_access(fields.get("saipen_home"))
    if home_access == HOME_USABLE:
        # T-2292 / SAIHANDOFF IX Wave A: a USABLE but divergent named home is
        # not dead. Byte divergence between two legitimate installs of the
        # same generation (the dev source and its installed projection) is an
        # evidence-attribution fact, and the executing engine silently taking
        # the binding on alternate invocation is the measured E-25434 /
        # E-25437 / E-25523 oscillation. Only a strictly NEWER running
        # generation upgrades a usable binding; anything else keeps it.
        from saipen_engine.install_identity import (
            diagnose_install_mismatch,
            generation_upgrade,
        )

        if not generation_upgrade(diagnose_install_mismatch(fields.get("saipen_home"))):
            return None
        if (
            not allow_divergent
            or fields.get("execution_intent") not in ("goal", "converge")
            or binding_brake(fields, root=project_root) is not None
        ):
            return None
        from saipen_engine.board import operator_gates

        board = parse_board(codec.read_doc(project_root / ".saipen" / "BOARD.md"))
        if any(gate["state"] == "DUE_OPERATOR_ACTION" for gate in operator_gates(board["tickets"])):
            return None
    if _negotiate_capability(project_root) == "read-only":
        return None
    from saipen_engine.operations import rebind_home_auto

    result = rebind_home_auto(project_root, _agent_for(project_root))
    if result.ok:
        return None
    payload = result.to_dict()
    payload["action"] = "home-convergence"
    _emit(payload, as_json)
    return 1


def _reconciliation_signature(reconciliation: dict) -> tuple:
    """The identity of a refusal for chain-progress detection (F03).

    Two refusals with the same signature name the same condition: repeating
    the same recovery against it cannot advance the state, so the chain must
    stop instead of looping. The signature is the code, the advertised route
    and the decision set -- never timestamps or incidental prose.
    """
    decisions = reconciliation.get("operator_decisions") or []
    return (
        str(reconciliation.get("code") or ""),
        str(reconciliation.get("canonical_next_command") or ""),
        str(reconciliation.get("terminal_disposition") or ""),
        tuple(
            sorted(
                (
                    str(item.get("command") or ""),
                    tuple(sorted(str(t) for t in item.get("tickets") or ())),
                )
                for item in decisions
                if isinstance(item, dict)
            )
        ),
    )


def _retired_range_adoption_decision(reconciliation: dict) -> list[str] | None:
    """The ticket ids of an adoption refusal the ACCEPTED range explains.

    T-2280 / SAIHANDOFF V F02: RECONCILE_REAUTH_REQUIRED carries several
    decision kinds; only the legacy-adoption refusals whose records the
    refusal itself proves fell inside the owner-accepted retired range
    (``retired_range: true``) are historical consequences of an accepted
    loss. Any other decision in the set -- a board repair approval, a
    lifecycle refusal, a counter refusal -- makes the whole refusal genuine:
    partial auto-adoption could only split an operator's plan.
    """
    if str(reconciliation.get("code") or "") != "RECONCILE_REAUTH_REQUIRED":
        return None
    decisions = reconciliation.get("operator_decisions") or []
    refused = reconciliation.get("refused") or []
    if not decisions or not refused:
        return None
    ids: list[str] = []
    for item in refused:
        if not isinstance(item, dict):
            return None
        if str(item.get("kind") or "") != "attest":
            return None  # a non-adoption refusal keeps the refusal genuine
        if item.get("retired_range") is not True:
            return None  # an unproven record stays an operator decision
        tid = str(item.get("ticket") or "")
        if re.fullmatch(r"T-\d+", tid) is None:
            return None
        ids.append(tid)
    advertised: set[str] = set()
    for item in decisions:
        if not isinstance(item, dict):
            return None
        command = str(item.get("command") or "")
        if not command.startswith("saipen recover --adopt-legacy"):
            return None  # a pending decision of another kind stays genuine
        advertised.update(str(t) for t in (item.get("tickets") or ()))
    if not advertised or advertised != set(ids):
        return None  # the advertised plan must answer exactly these records
    return sorted(set(ids))


def _eligible_automatic_recovery(reconciliation: dict, project_root: Path) -> bool:
    """True when the standing policy pre-authorizes this refusal's class."""
    from saipen_engine.history_retention import ACCEPTANCE_ROUTE, policy_permits, standing_policy

    if reconciliation.get("code") == "HISTORY_LEDGER_CORRUPT" and (
        reconciliation.get("canonical_next_command") == ACCEPTANCE_ROUTE
    ):
        try:
            return policy_permits(standing_policy(project_root), "missing-parent-edge")
        except Exception:  # noqa: BLE001 - never invent authority
            return False
    if _retired_range_adoption_decision(reconciliation) is not None:
        try:
            return policy_permits(standing_policy(project_root), "retired-range-adoption")
        except Exception:  # noqa: BLE001 - never invent authority
            return False
    return False


def _successor_advertisement(
    project_root: Path, reconciliation: dict, *, progressed: bool
) -> dict:
    """The automatic-successor fields, or the honest no-progress stop.

    SAIHANDOFF VII Wave B: the durable continuation ledger records how the
    last invocation ended. An eligible remaining refusal advertises the
    deferred successor while progress just happened or the condition is
    fresh; when the SAME refusal ended the PREVIOUS invocation with no
    progress either, a fresh successor would only repeat it, so the payload
    reports `automatic_recovery_status: no-progress` instead -- the host's
    retry loop stops, the scoped route stays executable by hand, and a
    genuine operator decision is never masked (the envelope never reached
    here for one).
    """
    if not _eligible_automatic_recovery(reconciliation, project_root):
        return {}
    from saipen_engine.history_retention import (
        continuation_signature_key,
        read_continuation_progress,
    )

    signature = _reconciliation_signature(reconciliation)
    prior = read_continuation_progress(project_root)
    if (
        prior is not None
        and prior.get("signature") == continuation_signature_key(signature)
        and prior.get("progressed") is False
        and not progressed
    ):
        return {
            "automatic_recovery_status": "no-progress",
            "automatic_recovery_note": (
                "the same eligible refusal ended two successive continuations "
                "without progress; an automatic successor would only repeat "
                "it -- this condition needs operator attention, and the "
                "scoped route below remains executable by hand"
            ),
        }
    return {
        "automatic_recovery_command": "saipen continue",
        "automatic_recovery_note": (
            "the remaining condition is pre-authorized by the "
            "standing operator policy; a fresh `saipen continue` "
            "executes it inline and resumes the objective"
        ),
    }


def _next_automatic_recovery(reconciliation: dict, project_root: Path):
    """Execute the ONE next eligible inline recovery, or None (F03 chain).

    Returns ``(recovery_result_dict_or_None, reconciled_after)``: the second
    element is the reconciliation to judge next (the same refusal when the
    class is not eligible, the post-repair one when a recovery executed);
    the first is None when the recovery verb itself refused -- no progress
    happened and the chain's signature check decides what remains.
    Fail-closed: a refusal outside the two standing-policy classes changes
    nothing, and the recovery verb itself re-proves its own damage class.
    """
    from saipen_engine.history_retention import ACCEPTANCE_ROUTE, policy_permits, standing_policy

    policy = standing_policy(project_root)
    if reconciliation.get("code") == "HISTORY_LEDGER_CORRUPT" and (
        reconciliation.get("canonical_next_command") == ACCEPTANCE_ROUTE
    ):
        if not policy_permits(policy, "missing-parent-edge"):
            return None
        from saipen_engine.history_retention import accept as _accept_history_loss

        accepted = _accept_history_loss(
            project_root,
            _agent_for(project_root),
            authority_policy=policy,
        )
        if not accepted.ok:
            return None, reconciliation
        from saipen_engine.reconcile import reconcile_protocol_state

        reconciled = reconcile_protocol_state(
            project_root, _agent_for(project_root), dry_run=False
        )
        return accepted.to_dict(), reconciled
    adoption_ids = _retired_range_adoption_decision(reconciliation)
    if adoption_ids is not None:
        if not policy_permits(policy, "retired-range-adoption"):
            return None
        from saipen_engine.reconcile import reconcile_protocol_state

        adopted = reconcile_protocol_state(
            project_root,
            _agent_for(project_root),
            dry_run=False,
            adopt_legacy=tuple(adoption_ids),
        )
        if not adopted.get("ok"):
            # The adoption itself refused: no state changed; the (possibly
            # new) refusal is judged by the chain's signature check.
            return None, adopted
        return (
            {
                "code": "LEGACY_ADOPTED",
                "message": (
                    "adopted the retired-range BOARD records under the "
                    f"standing operator policy: {', '.join(adoption_ids)}"
                ),
                "tickets": adoption_ids,
            },
            adopted,
        )
    return None


def _continue(
    project_root: Path,
    args: list[str],
    as_json: bool,
    dry_run: bool,
    *,
    shortcut: bool = False,
    host_bounded: bool = False,
) -> int:
    """Resume the persisted execution intent through the canonical router.

    Goal resumes its existing objective (and reauthorizes only a tripped
    safety valve), converge keeps its durable target, and normal enters the
    plain ``done`` convergence contract. This command deliberately does not
    call the crew executor: crew is only one possible persisted converge
    target and is routed by ``route_next`` when that target actually owns the
    run.
    """
    from saipen_engine.commands import resume_policy

    host_bounded = host_bounded or "--host-bounded" in args
    args = [arg for arg in args if arg != "--host-bounded"]
    if tuple(args) not in resume_policy()["arguments"]:
        detail = (
            "Use: gg <objective>"
            if shortcut
            else "continue accepts no positional arguments; surplus: " + " ".join(args)
        )
        if shortcut and not as_json:
            # CORE section 1.10 owns this exact shortcut response. Do not
            # decorate it with the generic REFUSE envelope.
            print(detail)
        else:
            _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": detail}, as_json)
        return 2

    # Read the state once at the public boundary.  This closes the same
    # intent-race window as the later operation precondition: reconciliation
    # must never publish a repair based on a different persisted intent than
    # the continuation caller observed.
    initial_state = None
    initial_path = _state_path(project_root)
    if initial_path.is_file():
        initial_state, initial_error = parse_state_or_error(codec.read_doc(initial_path))
        if initial_error:
            initial_state = None
        else:
            from saipen_engine.state import parse_frontmatter

            observed_state, observed_error = parse_frontmatter(codec.read_doc(initial_path))
            if (
                observed_error is None
                and observed_state is not None
                and initial_state.get("execution_intent") != observed_state.get("execution_intent")
            ):
                _emit(
                    {
                        "ok": False,
                        "code": "STALE_STATE",
                        "detail": "execution_intent changed before continuation "
                        "reconciliation; no repair committed",
                    },
                    as_json,
                )
                return 1

    pending, conflicts, corrupt = _scan_full(project_root)
    if corrupt:
        _emit(_corrupt_refusal(corrupt), as_json)
        return 1
    if conflicts:
        # T-2294 R003 (SAIHANDOFF 03.12.26, _BZDECOMP): a byte-clean
        # post-verify CONFLICT whose only failure is an unaccepted
        # missing-parent edge is spendable through the captured standing
        # retention policy BEFORE the refusal -- the closed deadlock
        # (continue refuses RECOVERY_CONFLICT, resolve fails NEEDS_REPAIR,
        # accept-history-loss demanded re-supplied authority) had no single
        # exit. Only a genuinely conflicting op still refuses, and now it
        # names the inspect route instead of a null next command.
        from saipen_engine.reconcile import recovery_conflict_guidance

        guidance = recovery_conflict_guidance(project_root, conflicts)
        if guidance.get("spend_standing_policy") and not dry_run:
            from saipen_engine.history_retention import accept as accept_history_loss

            accepted = accept_history_loss(
                project_root,
                _agent_for(project_root),
                authority_policy=guidance.get("policy"),
            )
            if accepted.ok:
                # The acceptance removed the ledger gap that made the op's
                # post-write verify fail. A byte-clean conflict whose only
                # blocker was that gap is now resolvable as ACCEPT_LIVE --
                # complete the escape automatically instead of demanding one
                # more manual `recover resolve` (T-2294 R003). ACCEPT_LIVE
                # never writes canonical bytes; a still-failing verify keeps
                # the conflict and the refusal below names the route.
                from saipen_engine.journal import (
                    RESOLUTION_ACCEPT_LIVE,
                    resolve_conflict,
                )

                for _conflict_op in list(conflicts):
                    resolved = resolve_conflict(
                        project_root,
                        _conflict_op,
                        RESOLUTION_ACCEPT_LIVE,
                        _agent_for(project_root),
                    )
                    if not resolved.get("ok"):
                        break
                pending, conflicts, corrupt = _scan_full(project_root)
                if corrupt:
                    _emit(_corrupt_refusal(corrupt), as_json)
                    return 1
        if conflicts and guidance.get("accepted_history_gap") and not dry_run:
            # T-2294 R006 (F02): the acceptance is ALREADY durable -- a
            # prior process committed it and stopped before settlement, so
            # the original policy-spend eligibility no longer applies. Execute
            # the exact settlement `recover` performs on the byte-clean
            # conflicts instead of refusing with a dead end. A genuinely
            # conflicting op is never byte-clean, and re-detection after
            # settlement keeps the refusal below as the fail-closed answer.
            from saipen_engine.journal import (
                RESOLUTION_ACCEPT_LIVE,
                resolve_conflict,
            )

            for _conflict_op in list(conflicts):
                resolved = resolve_conflict(
                    project_root,
                    _conflict_op,
                    RESOLUTION_ACCEPT_LIVE,
                    _agent_for(project_root),
                )
                if not resolved.get("ok"):
                    break
            pending, conflicts, corrupt = _scan_full(project_root)
            if corrupt:
                _emit(_corrupt_refusal(corrupt), as_json)
                return 1
        if conflicts:
            _emit(
                {
                    "ok": False,
                    "code": "RECOVERY_CONFLICT",
                    "op_ids": conflicts,
                    "detail": "continuation cannot guess through unresolved recovery conflict(s): "
                    + ", ".join(conflicts),
                    "canonical_next_command": guidance.get("next_command")
                    or ("saipen recover inspect " + conflicts[0] if conflicts else None),
                },
                as_json,
            )
            return 1
    if pending:
        if dry_run:
            # CORE-002: `continue --dry-run` PROJECTS recovery instead of
            # refusing. The pending op set is decoded and the planned replay
            # targets are returned so the caller sees what continuation would
            # commit; no journal is settled and no bytes are written. The
            # post-recovery route cannot be truthfully routed from this
            # process (recovery would need to settle first), so the replay
            # plan is the projection, with zero writes.
            from saipen_engine.journal import decode_operation_record

            plan_ops = []
            for op_id in pending:
                # decode_operation_record returns a strict dict, never a
                # (record, err) tuple (T-2294 R004).
                decoded = decode_operation_record(
                    project_root, project_root / ".saipen" / "recovery" / "ops" / op_id
                )
                if decoded.get("ok"):
                    record = decoded["record"]
                    plan_ops.append(
                        {
                            "op_id": op_id,
                            "operation": record.get("operation"),
                            "stage": record.get("status"),
                            "targets": [
                                t.get("path")
                                for t in record.get("targets", [])
                                if isinstance(t, dict)
                            ],
                        }
                    )
                else:
                    plan_ops.append(
                        {
                            "op_id": op_id,
                            "decode": "REFUSED",
                            "code": decoded.get("code"),
                            "detail": decoded.get("detail"),
                        }
                    )
            _emit(
                {
                    "ok": True,
                    "code": "DRY_RUN_PLAN",
                    "action": "continue",
                    "pending_ops": pending,
                    "plan": plan_ops,
                    "detail": "planned recovery replay before routing; no writes",
                },
                as_json,
            )
            return 0
        if _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        recovered = auto_recover_pending(project_root)
        if not recovered.get("ok"):
            _emit(recovered, as_json)
            return 1

    # T-1425: `cc` is the zero-manual convergence entry. A dead persisted home
    # whose replacement runtime is already proven converges here; a dead home
    # with no proven replacement returns the operation's structured
    # HOME_REQUIRED (never a conversational fallback).
    if not dry_run:
        _converged = _converge_home_binding(
            project_root, as_json, dry_run, allow_divergent=True
        )
        if _converged is not None:
            return _converged

    # Continuation is the self-healing entry point. Journal recovery and
    # deterministic checkpoint reconciliation happen before strict routing;
    # semantic ambiguity/corruption still returns a hard classified refusal.
    if not dry_run and _negotiate_capability(project_root) == "read-only":
        # A read-only session may inspect, but cannot promise that it repaired
        # the state it is about to execute.
        from saipen_engine.reconcile import reconcile_protocol_state

        preview = reconcile_protocol_state(project_root, _agent_for(project_root), dry_run=True)
        if preview.get("code") not in ("CLEAN", "WARN"):
            _emit(
                {
                    **preview,
                    "code": "CAPABILITY_UNAVAILABLE",
                    "detail": "continue found repairable protocol drift but mode is read-only; "
                    "run again in a writable session",
                },
                as_json,
            )
            return 1
        # Keep the continuation itself read-only after the preview. A clean
        # projection is safe to route; a REPAIRED preview is not safe to claim
        # as committed by a session that cannot write.
        dry_run = True

    from saipen_engine.reconcile import reconcile_protocol_state

    # A replacement generation must first commit the exact predecessor claim.
    # Return that operation before reconciliation can refresh any ownership.
    from saipen_engine import watchdog
    from saipen_engine.entry import _snapshot

    claim_state, claim_board, _claim_problem = _snapshot(project_root)
    if claim_state is not None and claim_board is not None:
        active = claim_board["tickets"].get(claim_state.get("task"), {})
        if watchdog.can_continue_claim(project_root, active):
            _emit(
                {
                    "ok": True,
                    "action": f"saipen claim {active['id']}",
                    "ticket": active["id"],
                    "reason": "fenced-generation-continuation",
                    "load": "saipen/OPS.md",
                    "dry_run": dry_run,
                },
                as_json,
            )
            return 0

    reconciliation = reconcile_protocol_state(
        project_root, _agent_for(project_root), dry_run=dry_run
    )
    # CORE-001 (audit-all3): a tripped safety valve is an explicit refusal
    # with the reauthorization path as the only clearing. ``cc`` IS that
    # reauthorization, so the refusal must not stop continuation cold --
    # reauthorize and emit the reauth outcome (the rest of the run already
    # sees the cleared STATE).
    #
    # T-1363: route on the refusal's REMEDIATION, never on its code. The same
    # RECONCILE_REAUTH_REQUIRED carries four kinds of operator decision, and
    # sending every one of them here answered "valve has not tripped; no fresh
    # budget is owed" -- measured on five real projects. Only a proven valve
    # is reauthorized; every other decision leaves with its exact command.
    from saipen_engine.reconcile import SAFETY_VALVE_TRIPPED

    if reconciliation.get("code") == "RECONCILE_REAUTH_REQUIRED" and reconciliation.get(
        "safety_valve_tripped"
    ):
        from saipen_engine.operations import reauthorize_valve

        reauth = reauthorize_valve(project_root, _agent_for(project_root), dry_run=dry_run)
        if not reauth.ok:
            _emit(reauth.to_dict(), as_json)
            return 1
        if reconciliation.get("remediation") == SAFETY_VALVE_TRIPPED:
            # Surface the reauthorization as the canonical outcome of this
            # ``cc`` invocation. The post-reauth reconciliation runs
            # downstream of the reauth it just executed; the caller already
            # saw the reason the valve tripped and that it is now cleared.
            reauth_dict = reauth.to_dict()
            reauth_dict["execution_intent"] = "goal"
            reauth_dict["goal_waves"] = 0
            reauth_dict["goal_tickets"] = 0
            reauth_dict["reconciliation"] = reconciliation
            _emit(reauth_dict, as_json)
            return 0
        if dry_run:
            # The valve shares the refusal with a real decision. A preview
            # cannot clear the valve and then observe what remains, so it
            # reports both: the planned reauthorization and the decision.
            _emit({**reconciliation, "planned_valve_reauthorization": reauth.to_dict()}, as_json)
            return 1
        reconciliation = reconcile_protocol_state(
            project_root, _agent_for(project_root), dry_run=dry_run
        )
    if not reconciliation.get("ok"):
        # T-2280 / SRC-461 SS3/SS7 (F05) + SAIHANDOFF V F02/F03: an
        # administrative refusal that the operator's STANDING policy already
        # resolves is not a stop. Continuation executes the eligible recovery
        # inline and resumes the objective:
        # `continue -> diagnose -> recover -> revalidate -> resume`.
        #
        # Eligibility is narrow and fail-closed, per refusal class:
        #   * HISTORY_LEDGER_CORRUPT whose own route names the acceptance
        #     (the pure missing-parent retention gap), under a standing
        #     policy that permits the class;
        #   * RECONCILE_REAUTH_REQUIRED whose every operator decision is a
        #     legacy adoption the refusal itself proves fell inside the
        #     owner-ACCEPTED retired range (`retired_range: true`), under a
        #     standing policy that permits that class -- the measured
        #     AUDAPACK shape: the adoption decisions were the direct
        #     consequence of the accepted loss, not new ambiguities.
        # Never in a read-only or preview session, and the recovery verbs
        # themselves re-prove the damage class. Anything else keeps the
        # refusal with its executable route: a genuine operator decision is
        # still a decision (SS6). A preview that cannot execute the recovery
        # still must not understate what the next mutable `continue` will do
        # (SS7: the recovery is an automatic successor action, never a
        # request for the operator to type it).
        #
        # F03: recovery CHAINS. A successful repair must not stop the
        # continuation when another eligible administrative condition is
        # revealed underneath (history gap -> acceptance -> legacy adoption ->
        # objective). The chain is progress-aware, never an unbounded retry:
        # each step must materially change the state (a written record, new
        # adoption events), an identical refusal after a step ends the chain,
        # and a refusal that names no eligible class ends it. Remaining
        # genuine restrictions stay scoped; independent authorized work
        # stays actionable; no extra manual `cc` is owed for another
        # recoverable administrative condition.
        from saipen_engine.history_retention import (
            ACCEPTANCE_ROUTE,
            policy_permits,
            standing_policy,
        )

        auto_recoveries: list[dict] = []
        planned_automatic = False
        read_only_session = _negotiate_capability(project_root) == "read-only"
        # The refusal signature that ended the previous step: an identical
        # signature proves no progress and stops the chain (no retry loop).
        seen_signatures: set[tuple] = set()
        for _step in range(8):  # bounded: every step must advance or end
            if dry_run or read_only_session:
                if _step == 0 and _eligible_automatic_recovery(
                    reconciliation, project_root
                ):
                    planned_automatic = True
                break
            signature = _reconciliation_signature(reconciliation)
            if signature in seen_signatures:
                break  # an unchanged refusal after a repair is not progress
            seen_signatures.add(signature)
            step = _next_automatic_recovery(reconciliation, project_root)
            if step is None:
                break
            recovered, reconciliation = step
            if recovered is not None:
                auto_recoveries.append(recovered)
        if not reconciliation.get("ok"):
            # F05 (SAIHANDOFF VI §7): the bounded inline envelope is a
            # technical deadline, never an operator-facing ceiling. When the
            # chain ends while the remaining refusal is STILL
            # standing-policy-eligible, the payload names the executable
            # DEFERRED automatic successor -- a fresh `saipen continue` -- so
            # the host resumes across the execution boundary without another
            # manual cc, with no new scheduler: the durable records make the
            # replay idempotent (an accepted boundary is ALREADY_ACCEPTED,
            # never a duplicate transaction).
            #
            # SAIHANDOFF VII Wave B: the advertisement is durable-progress
            # gated. Two consecutive invocations that ended on the SAME
            # eligible refusal without progress mean no step can move the
            # condition; a fresh successor would only repeat what the host
            # already ran, so the payload reports the state honestly instead
            # and the scoped route stays executable by hand.
            successor_fields = _successor_advertisement(
                project_root, reconciliation, progressed=bool(auto_recoveries)
            )
            if successor_fields and not (dry_run or read_only_session):
                from saipen_engine.history_retention import record_continuation_progress

                record_continuation_progress(
                    project_root,
                    signature=_reconciliation_signature(reconciliation),
                    refusal_code=reconciliation.get("code"),
                    progressed=bool(auto_recoveries),
                )
            if auto_recoveries:
                # One or more repairs succeeded yet reconciliation still
                # refuses: report both truths rather than hiding either
                # (never a false CURRENT_PASS and never a silent swallowed
                # repair). The remaining refusal keeps its scoped route and
                # restriction; independent engineering stays available.
                _emit(
                    {
                        **reconciliation,
                        "automatic_history_acceptance": auto_recoveries[0],
                        **(
                            {"automatic_recoveries": auto_recoveries}
                            if len(auto_recoveries) > 1
                            else {}
                        ),
                        **successor_fields,
                    },
                    as_json,
                )
                return 1
            if planned_automatic:
                _emit(
                    {
                        **reconciliation,
                        **successor_fields,
                    },
                    as_json,
                )
                return 1
            _emit({**reconciliation, **successor_fields}, as_json)
            return 1
        # The standing policy cleared every eligible refusal inline; the
        # continuation below routes the original objective from the
        # reconciled state. The durable acceptance/adoption records under
        # .saipen/recovery/history-retention/ and the adoption DEC events are
        # the single journal of that recovery (no duplicate events); the
        # success payload below still reports the resulting history status.
    # A dry-run reports the reconciliation alongside the canonical command
    # plan.  It must not return early as ``REPAIRED``: aliases and explicit
    # continue have one observable route, and callers still need to see what
    # continuation would do after the proposed repair.  No bytes are written
    # because both the reconciliation and the routed operation are dry-run.

    state_path = _state_path(project_root)
    if not state_path.is_file():
        _emit({"ok": False, "code": "NOT_SAIPEN_PROJECT"}, as_json)
        return 3
    state, state_error = parse_state_or_error(codec.read_doc(state_path))
    if state_error:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": f"state-malformed: {state_error}",
            },
            as_json,
        )
        return 1

    execution_intent = state.get("execution_intent") or "normal"
    actor = _agent_for(project_root)
    if execution_intent == "normal":
        from saipen_engine.operations import set_converge_intent

        result = set_converge_intent(
            project_root,
            actor,
            "done",
            dry_run=dry_run,
            required_source_intent="normal",
        )
        if dry_run or not result.ok:
            payload = result.to_dict()
            payload["dry_run"] = dry_run
            if result.ok:
                payload.update(
                    {
                        "execution_intent": "converge",
                        "converge_target": "done",
                    }
                )
            payload["reconciliation"] = reconciliation
            _emit(payload, as_json)
            return 0 if result.ok else 1
        return _next_action(
            project_root,
            as_json,
            reconciliation=reconciliation,
            fallthrough_to_improve=True,
            dry_run=dry_run,
            host_bounded=host_bounded,
        )

    if execution_intent == "goal":
        from saipen_engine.goal_authority import budget_exhausted

        if budget_exhausted(state, project_root):
            from saipen_engine.operations import reauthorize_valve

            result = reauthorize_valve(project_root, actor, dry_run=dry_run)
            if dry_run or not result.ok:
                payload = result.to_dict()
                payload["dry_run"] = dry_run
                if result.ok:
                    payload.update(
                        {
                            "execution_intent": "goal",
                            "goal_waves": 0,
                            "goal_tickets": 0,
                        }
                    )
                payload["reconciliation"] = reconciliation
                _emit(payload, as_json)
                return 0 if result.ok else 1

    # Goal (untripped or freshly reauthorized) and converge both derive the
    # next action from the same STATE/BOARD/complete-LOG snapshot as `next`.
    if not dry_run:
        from saipen_engine import operator_task as _ot

        _ot.consume_continuation_ingress(
            project_root, session_id=_ot.host_session(), consumed_by="continue"
        )
    return _next_action(
        project_root,
        as_json,
        reconciliation=reconciliation,
        fallthrough_to_improve=True,
        dry_run=dry_run,
        host_bounded=host_bounded,
    )


def _audit_enqueue(project_root: Path, rest: list[str], as_json: bool, dry_run: bool) -> int:
    """`saipen audit enqueue` -- the ONE constrained producer writer (T-1230).

    Flags: `--producer NAME --operation-id ID [--item-id ID]` plus exactly one
    body source, `--file PATH` or `--text ...`. The producer never names a
    path and never picks a layer number; `--file` is read, never linked to.
    """
    from saipen_engine import audit_enqueue

    producer = operation_id = item_id = file_path = None
    text_tokens: list[str] = []
    i = 0
    while i < len(rest):
        token = rest[i]
        if token == "--text":
            text_tokens = rest[i + 1 :]
            break
        if token in ("--producer", "--operation-id", "--item-id", "--file"):
            if i + 1 >= len(rest):
                _emit(
                    {"ok": False, "code": "VALIDATION_FAILED", "detail": f"{token} needs a value"},
                    as_json,
                )
                return 2
            value = rest[i + 1]
            if token == "--producer":
                producer = value
            elif token == "--operation-id":
                operation_id = value
            elif token == "--item-id":
                item_id = value
            else:
                file_path = value
            i += 2
            continue
        _emit(
            {"ok": False, "code": "VALIDATION_FAILED", "detail": f"unknown flag {token!r}"},
            as_json,
        )
        return 2

    if not producer or not operation_id:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "audit enqueue needs --producer and --operation-id",
            },
            as_json,
        )
        return 2
    if bool(file_path) == bool(text_tokens):
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "audit enqueue needs exactly one body source: --file or --text",
            },
            as_json,
        )
        return 2
    if file_path:
        try:
            body = Path(file_path).read_bytes()
        except OSError as exc:
            _emit(
                {"ok": False, "code": "VALIDATION_FAILED", "detail": f"cannot read file: {exc}"},
                as_json,
            )
            return 1
    else:
        body = (" ".join(text_tokens) + "\n").encode("utf-8")

    if dry_run:
        # PLAN parity: validate exactly like the real call, name the layer the
        # allocator would hand out, write nothing. The SOLE idempotence
        # authority is the allocator's `producer + operation -> layer` map
        # (REGISTRY.audit_enqueue), the same read the real `enqueue` consults --
        # a plan that says "fresh layer N" where the real call would recover or
        # refuse is exactly the dry-run-certifies-invalid-input defect. A
        # corrupt allocator refuses here precisely as the real path does
        # (`read_allocator_state`, never the tolerant reader).
        doc, allocator_state = audit_enqueue.read_allocator_state(project_root)
        if allocator_state == audit_enqueue.ALLOCATOR_CORRUPT:
            _emit(
                {
                    "ok": False,
                    "code": "ALLOCATOR_CORRUPT",
                    "operation": "audit_enqueue",
                    "detail": (
                        f"{audit_enqueue.ALLOCATOR_REL} exists but cannot be read "
                        "as an allocator document; the real enqueue would refuse"
                    ),
                },
                as_json,
            )
            return 1
        doc = audit_enqueue._reconcile(project_root, doc)
        existing = doc["operations"].get(audit_enqueue._op_key(producer, operation_id))
        if isinstance(existing, dict) and isinstance(existing.get("layer"), int):
            layer = existing["layer"]
            idempotent = True
        else:
            layer = doc["next_id"]
            idempotent = False
        _emit(
            {
                "ok": True,
                "code": "PLAN",
                "operation": "audit_enqueue",
                "producer": producer,
                "producer_operation_id": operation_id,
                "layer": layer,
                "rel": f"audit/{layer}.md",
                "sha256": audit_enqueue.layer_digest(body),
                "idempotent": idempotent,
                "writes": [],
            },
            as_json,
        )
        return 0
    if _negotiate_capability(project_root) == "read-only":
        return _capability_refusal(as_json)

    result = audit_enqueue.enqueue(
        project_root,
        producer=producer,
        body=body,
        producer_operation_id=operation_id,
        producer_item_id=item_id,
    )
    _emit(result, as_json)
    return 0 if result.get("ok") else 1


def _audit_manifest(project_root: Path, rest: list[str], as_json: bool, dry_run: bool) -> int:
    """`saipen audit manifest [--write [--force]]`.

    The protocol declaring its own audit evidence. Read-only by default,
    because a packager must be able to ASK without mutating the project it
    is about to snapshot.
    """
    from saipen_engine import audit_manifest

    write = force = False
    for token in rest:
        if token == "--write":
            write = True
        elif token == "--force":
            force = True
        else:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"unknown flag {token!r}; expected --write [--force]",
                },
                as_json,
            )
            return 2
    if force and not write:
        _emit(
            {"ok": False, "code": "VALIDATION_FAILED", "detail": "--force requires --write"},
            as_json,
        )
        return 2

    if not write:
        result = audit_manifest.status(project_root, protocol_dir=PROTOCOL_DIR)
        result["manifest"] = audit_manifest.build(project_root, protocol_dir=PROTOCOL_DIR)
        # The read-only projection also answers the question a packager asks
        # first: WOULD this project enroll, and if not, why not. Read-only by
        # construction (dry_run) -- asking never mutates the project.
        result["enrollment"] = audit_manifest.ensure(
            project_root, protocol_dir=PROTOCOL_DIR, dry_run=True
        )
        _emit(result, as_json)
        return 0 if result.get("ok") else 1

    if dry_run:
        result = audit_manifest.ensure(project_root, protocol_dir=PROTOCOL_DIR, dry_run=True)
        _emit(result, as_json)
        return 0 if result.get("ok") else 1
    if _negotiate_capability(project_root) == "read-only":
        return _capability_refusal(as_json)
    result = audit_manifest.ensure(project_root, protocol_dir=PROTOCOL_DIR, force=force)
    _emit(result, as_json)
    return 0 if result.get("ok") else 1


def _perform_audit_ingest(
    project_root: Path,
    agent: str,
    *,
    dry_run: bool = False,
) -> tuple[dict, int]:
    """Execute canonical audit inbox ingestion (SRC-257 / T-1797).

    Captures fresh layers, derives umbrella work, cleans up closed layers,
    and returns (payload, exit_code). Reusable by both CLI 'saipen audit ingest'
    and autonomous '_continue_chain'.
    """
    from saipen_engine import audit_inbox

    state = audit_inbox.classify(project_root)
    if not state.get("ok", True):
        return (
            {
                **state,
                "action": "saipen audit status",
                "detail": state.get("detail", "audit inbox binding is unreadable"),
                "layers": None,
                "orphans": None,
                "residue": None,
            },
            1,
        )
    try:
        migrated = audit_inbox.reconcile_bootstrap(project_root, state=state) if not dry_run else []
        observed = (
            audit_inbox.record_named_first_seen(project_root, entries=state["layers"])
            if not dry_run
            else []
        )
    except PermissionError as exc:
        from saipen_engine.lock import writer_busy_payload

        return ({**writer_busy_payload(exc)}, 1)
    except audit_inbox.BindingCorrupt:
        return (audit_inbox.classify(project_root), 1)
    if migrated or observed:
        state = audit_inbox.classify(project_root)
    layers = state["layers"]

    consumed: list[dict] = []
    for item in layers:
        if item["state"] != audit_inbox.CLOSED_PENDING_DELETE:
            continue
        outcome = audit_inbox.consume_layer(project_root, item["rel"], agent, dry_run=dry_run)
        consumed.append(outcome)
        if not outcome.get("ok"):
            return (
                {
                    **outcome,
                    "action": "saipen audit status",
                    "detail": outcome.get("detail", "audit cleanup refused; the file is retained"),
                },
                1,
            )
        break
    if consumed:
        return (
            {
                "ok": True,
                "code": "AUDIT_CONSUME_PLAN" if dry_run else "AUDIT_CONSUMED",
                "dry_run": dry_run,
                "migrated": migrated or None,
                "consumed": consumed,
                "next": audit_inbox.projection(project_root) if not dry_run else None,
            },
            0,
        )

    fresh = next((item for item in layers if item["state"] == audit_inbox.NEW), None)
    if fresh is None:
        fresh = next(
            (
                item
                for item in layers
                if item["state"] == audit_inbox.ACTIVE and not item.get("linked_work")
            ),
            None,
        )
    if fresh is None:
        settled = audit_inbox.status_from_classification(project_root, state)
        return (
            {
                **settled,
                "code": "AUDIT_INBOX_STATUS",
                "migrated": migrated or None,
                "detail": (
                    "no unconsumed audit generation and nothing to settle; "
                    + (
                        "audit/ is clean"
                        if settled.get("clean")
                        else f"audit/ still holds {settled.get('residue_count', 0)} "
                        "entr(y/ies) SAIPEN never captured -- listed under residue, "
                        "never deleted for you"
                    )
                ),
            },
            0,
        )
    if dry_run:
        return (
            {
                "ok": True,
                "code": "DRY_RUN_PLAN",
                "action": "audit ingest",
                "layer": fresh["layer"],
                "path": fresh["rel"],
                "sha256": fresh["sha256"],
                "would_capture_as": "external_audit source receipt",
                "detail": "no capture, no BOARD mutation, no journal, no deletion",
            },
            0,
        )

    captured = audit_inbox.capture_layer(project_root, fresh["rel"])
    if not captured.get("ok"):
        return (captured, 1)
    receipt = captured["receipt"]
    work = captured.get("linked_work")
    if not work:
        from saipen_engine import intake

        status_out = intake.status(project_root, receipt)
        work = status_out.get("linked_work") if status_out.get("ok") else None

    if not work:
        work = _work_for_source_receipt(project_root, receipt)
    if not work:
        from saipen_engine.operations import ticket_add

        added = ticket_add(
            project_root,
            agent,
            "P1",
            f"Execute external audit inbox layer {fresh['rel']} ({receipt}); "
            f"source_receipt={receipt}",
            [],
            (
                f"every actionable clause of {receipt} is terminal with evidence; "
                f"linked Work DONE; source closure succeeds; {fresh['rel']} consumed "
                f"by the journaled audit inbox cleanup; source_receipt={receipt}"
            ),
        )
        if not added.ok:
            return (added.to_dict(), 1)
        work = added.data.get("ticket")

    if work and not captured.get("linked_work"):
        linked = audit_inbox.capture_layer(project_root, fresh["rel"], work=work)
        if not linked.get("ok"):
            return (linked, 1)

    try:
        record = audit_inbox.bind_layer(
            project_root,
            fresh["rel"],
            layer=fresh["layer"],
            generation=fresh["generation"],
            file_sha256=captured["file_sha256"],
            size_bytes=fresh["size_bytes"],
            receipt_id=receipt,
            receipt_sha256=captured.get("source_sha256") or captured["file_sha256"],
            binding=captured.get("binding", "exact"),
            linked_work=work,
            state=audit_inbox.ACTIVE,
            provenance=captured.get("provenance"),
        )
    except PermissionError as exc:
        # T-1827 (SRC-282:R002): `bind_layer` takes the project writer lock, so
        # the refusal is WriterBusy. The previous clause named a class that
        # does not exist (`audit_inbox.BindingBusy`), which would have raised
        # AttributeError instead of answering WRITER_BUSY.
        from saipen_engine.lock import writer_busy_payload

        return ({**writer_busy_payload(exc)}, 1)

    return (
        {
            "ok": True,
            "code": "AUDIT_INGESTED",
            "migrated": migrated or None,
            "layer": fresh["layer"],
            "path": fresh["rel"],
            "receipt": receipt,
            "work": work,
            "binding": record["binding"],
            "file_sha256": record["file_sha256"],
            "source_sha256": record["receipt_sha256"],
            "action": f"PHASE SCOUT {work}" if work else "saipen audit status",
            "detail": (
                "audit captured as durable source authority; normalize its "
                "requirements through `saipen source req` before execution"
            ),
        },
        0,
    )


def _audit(project_root: Path, args: list[str], as_json: bool, dry_run: bool) -> int:
    """Audit Inbox admin surface (SOURCE-AUDIT-INBOX-01).

    Subcommands:
      status            compact read-only projection (default)
      inspect <N>       one layer's transport facts, read-only, no body dump
      trace [N]         audit -> receipt -> Work -> disposition provenance,
                        read-only, survives the consumed file
      ingest            settle proven cleanup, then capture the lowest workable
                        layer and derive its canonical Work (mutating)
      enqueue           place one producer audit as the next canonical layer
                        (mutating; SOURCE-AUDIT-ENQUEUE-01)
      manifest [--write [--force]]
                        the protocol's own audit-evidence contract: what a
                        packager must capture for a snapshot to represent
                        current lifecycle truth. Read-only by default;
                        `--write` enrolls/migrates `.saipen/MANIFEST.json`
                        idempotently (a current manifest is left untouched; a
                        newer contract, or one that is not this contract, is
                        refused unless `--force`). Enrollment also happens on
                        its own: every canonical state transition heals it
                        through `reconcile_protocol_state`.

    Ordinary operation needs NONE of these: `cc` routes through the same
    projection. They exist for inspection and for the executable action the
    router names.
    """
    from saipen_engine import audit_inbox

    action = args[0] if args else "status"
    rest = args[1:]

    if action == "manifest":
        return _audit_manifest(project_root, rest, as_json, dry_run)

    if action == "status":
        _emit(audit_inbox.status(project_root), as_json)
        return 0

    if action == "trace":
        selector = audit_inbox.layer_path(rest[0]) if rest else None
        if len(rest) > 1 or (rest and selector is None):
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "trace takes an optional <N|filename>",
                },
                as_json,
            )
            return 2
        selected = int(rest[0]) if rest and rest[0].isascii() and rest[0].isdigit() else selector
        _emit(audit_inbox.provenance_trace(project_root, selected), as_json)
        return 0

    if action == "inspect":
        rel = audit_inbox.layer_path(rest[0]) if len(rest) == 1 else None
        if rel is None:
            _emit(
                {"ok": False, "code": "VALIDATION_FAILED", "detail": "inspect needs <N|filename>"},
                as_json,
            )
            return 2
        for item in audit_inbox.classify(project_root)["layers"]:
            if item["rel"] == rel:
                _emit({"ok": True, "code": "AUDIT_INBOX_STATUS", "layer": item}, as_json)
                return 0
        _emit({"ok": False, "code": "TICKET_NOT_FOUND", "detail": rel}, as_json)
        return 1

    if action == "enqueue":
        return _audit_enqueue(project_root, rest, as_json, dry_run)

    if action != "ingest":
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": (
                    "audit needs a subcommand: status|inspect|trace|ingest|enqueue|manifest"
                ),
            },
            as_json,
        )
        return 2
    if rest:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": f"audit ingest takes no arguments; surplus: {' '.join(rest)}",
            },
            as_json,
        )
        return 2
    if not dry_run and _negotiate_capability(project_root) == "read-only":
        return _capability_refusal(as_json)

    _ho = _ensure_handover(project_root, as_json, dry_run)
    if _ho is not None:
        return _ho

    agent = _agent_for(project_root)
    payload, rc = _perform_audit_ingest(project_root, agent, dry_run=dry_run)
    _emit(payload, as_json)
    return rc


def _work_for_source_receipt(project_root: Path, receipt: str) -> str | None:
    """The BOARD ticket already created for this Source receipt, or None.

    W2-004: ingestion is three durable writes -- BOARD Work, the Source link,
    the inbox binding -- and a crash between the first two leaves real Work the
    receipt cannot reach. The retry has to find that exact ticket, and it has to
    find it by MACHINE identity: matching on the title text would adopt any
    ticket whose prose happened to mention the receipt, which is the
    narrative-authority failure this repository already has a name for.

    TWO records of one fact, and both are needed because they become durable at
    DIFFERENT points:

    * `source_receipts:` is the canonical board field, and it is written by the
      LINKAGE step -- the write that crashes. It cannot be the discovery key on
      the very path this function exists for, but where it is present it is the
      authority and is checked first.
    * `source_receipt=<SRC-NNN>` rides inside the description, so it commits
      ATOMICALLY with the ticket itself. It is the only marker that survives a
      crash between ticket creation and linkage.

    Both are structured `key=value`/field lookups, not title-text matching:
    adopting a ticket because its prose happened to mention the receipt is the
    narrative-authority failure this repository already has a name for.

    A non-terminal ticket is preferred, but a terminal one still counts: the
    receipt belongs to the Work created for it whatever state that Work
    reached, and making a second ticket because the first was closed would be
    the duplicate dispatch this exists to prevent.
    """
    from saipen_engine.board import parse_board

    try:
        board = parse_board((project_root / ".saipen" / "BOARD.md").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None

    field_matches: list[dict] = []
    token_matches: list[dict] = []
    token = f"source_receipt={receipt}"
    for ticket in (board.get("tickets") or {}).values():
        fields = ticket.get("fields") or {}
        declared = str(fields.get("source_receipts") or "")
        if receipt in [part.strip() for part in declared.replace(",", " ").split()]:
            field_matches.append(ticket)
            continue
        blob = f"{ticket.get('description') or ''} {fields.get('verify') or ''}"
        if token in blob:
            token_matches.append(ticket)

    for candidates in (field_matches, token_matches):
        if candidates:
            candidates.sort(key=lambda t: (t.get("section") == "## DONE", t.get("id") or ""))
            return candidates[0].get("id")
    return None


#: Closure/scope option grammar for the public ticket commands (CORE-003).
#: One table, so `--help`, the parser and the refusal messages cannot drift.
_TICKET_DONE_OPTIONS = {
    "--closure-mode": "closure_mode",
    "--closure-cohort": "closure_cohort",
    "--implementation-source": "implementation_source",
    "--paths": "closure_paths",
    # T-406: the E-### event that disproved this ticket's premise. Paired with
    # `--closure-mode finding_invalidated` and refused with every other mode,
    # so "nothing was wrong" can never ride along on a closure that claims a
    # real implementation.
    "--invalidated-by": "invalidation_evidence",
}
_TICKET_BLOCK_OPTIONS = {"--scope": "scope", "--retry_not_before": "retry_not_before"}
#: T-1540: `ticket reblock` may also REPLACE a stale free-text reason on the
#: same machine class. The option is reblock-only; block/unblock keep their
#: existing grammar and take `--reason` from their positional payload.
_REBLOCK_OPTIONS = {
    "--scope": "scope",
    "--retry_not_before": "retry_not_before",
    "--reason": "reason",
}
#: `ticket retire` grammar. The first three are MANDATORY and each one is a
#: separate refusal: a reason outside the registered set, evidence that does
#: not resolve to a canonical event or an owned artifact, and an authority
#: receipt whose capsule does not grant this Work are three different mistakes
#: and a weak model has to be able to tell them apart. `--discovery-event` and
#: `--note` are optional.
_TICKET_RETIRE_OPTIONS = {
    "--reason": "reason",
    "--evidence": "evidence",
    "--authority": "authority",
    "--discovery-event": "discovery_event",
    "--note": "note",
}
_TICKET_SUPERSEDE_OPTIONS = {
    "--by": "successor",
    "--evidence": "evidence",
    "--authority": "authority",
}


def _parse_value_options(tokens: list[str], spec: dict[str, str]) -> tuple[dict, list[str], str]:
    """Split ``tokens`` into declared ``--opt value`` pairs and positionals.

    Returns ``(values, positionals, error)``. The grammar is deliberately
    strict and its refusals are distinct sentences, because an agent has to be
    able to tell "you typed it twice", "that option does not exist" and "you
    left the value off" apart from each other -- CONTROL B asserts exactly
    those three. Every refusal is zero-write: parsing happens before any
    project read.
    """
    values: dict[str, str] = {}
    positionals: list[str] = []
    idx = 0
    while idx < len(tokens):
        token = tokens[idx]
        if token in spec:
            key = spec[token]
            if key in values:
                return {}, [], "duplicate option " + token
            if idx + 1 >= len(tokens) or tokens[idx + 1] in spec:
                return {}, [], "option " + token + " needs a value"
            values[key] = tokens[idx + 1]
            idx += 2
            continue
        if token.startswith("--"):
            return {}, [], "unknown option " + token
        positionals.append(token)
        idx += 1
    return values, positionals, ""


def _cohort(project_root: Path, args: list[str], as_json: bool, dry_run: bool) -> int:
    """`saipen cohort status|reconcile|ship C-###` -- batch publication (CORE-003).

    A cohort exists because several tickets can legitimately share ONE
    unpublished implementation. Its publication is a single batch through the
    EXISTING release machinery -- there is no second publisher here, only a
    carrier handed to `plan_release`.
    """
    from saipen_engine import closure as _closure

    if len(args) < 2:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "cohort needs an action and an id: cohort status|reconcile|ship C-###",
            },
            as_json,
        )
        return 2
    action, cohort_id = args[0], args[1]
    if action == "reconcile":
        options, positional, error = _parse_value_options(
            args[2:], {"--from": "sources", "--review-work": "review_work"})
        if error or positional:
            _emit({"ok": False, "code": "VALIDATION_FAILED",
                   "detail": error or "surplus cohort reconcile arguments"}, as_json)
            return 2
        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        from saipen_engine.operations import cohort_reconcile

        result = cohort_reconcile(project_root, cohort_id, _agent_for(project_root),
            sources=str(options.get("sources", "")).split(",") if options.get("sources") else [],
            review_work=options.get("review_work", ""), dry_run=dry_run)
        _emit(result.to_dict(), as_json)
        return 0 if result.ok else 1
    if len(args) > 2:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "cohort "
                + action
                + " takes exactly one C-### id; surplus: "
                + " ".join(args[2:]),
            },
            as_json,
        )
        return 2
    if not _closure.COHORT_ID_RE.match(cohort_id):
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "cohort id " + repr(cohort_id) + " is not a C-### identity",
            },
            as_json,
        )
        return 2
    try:
        registry = _closure.read_registry(project_root)
    except (OSError, ValueError) as exc:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "cohort registry is unreadable: " + str(exc),
            },
            as_json,
        )
        return 1
    cohort = (registry.get("cohorts") or {}).get(cohort_id)
    if cohort is None:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "cohort " + cohort_id + " has no durable registry record",
            },
            as_json,
        )
        return 1
    if action == "status":
        readiness = _closure.cohort_readiness(project_root, cohort)
        _emit(
            {
                "ok": True,
                "code": "COHORT_STATUS",
                "cohort": cohort_id,
                "publication_status": cohort.get("publication_status"),
                "members": sorted(cohort.get("members") or {}),
                "scope": sorted(cohort.get("scope") or []),
                "ready": readiness["ready"],
                "problems": readiness["problems"],
                "release_op_id": cohort.get("release_op_id") or "",
                "version": cohort.get("version") or "",
                "tag": cohort.get("tag") or "",
                "commit": cohort.get("commit") or "",
            },
            as_json,
        )
        return 0
    if action != "ship":
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "unknown cohort action " + repr(action) + "; use status|reconcile|ship",
            },
            as_json,
        )
        return 2
    if not dry_run and _negotiate_capability(project_root) == "read-only":
        return _capability_refusal(as_json)
    from saipen_engine.operations import cohort_ship

    result = cohort_ship(
        project_root,
        cohort_id,
        _agent_for(project_root),
        dry_run=dry_run,
        current_capability=_negotiate_capability(project_root),
    )
    payload = result.to_dict()
    if not dry_run:
        # T-1881 / SRC-306:R004 (D-06): a cohort publication is an ATTEMPT at
        # the same boundary as `ship`/`push`, and it records one for the same
        # reason -- the batch's closure records who finished each member, never
        # that a publication was tried. `result.data` may carry the surviving
        # plan identity, so it is read rather than guessed.
        from saipen_engine.release_attempt import record_result

        data = payload.get("data") or {}
        members = data.get("members") or []
        logged = record_result(
            project_root,
            invocation="cohort-ship",
            result=payload,
            # The batch's carrier identity is its lowest member, the same
            # non-arbitrary choice cohort_ship pins the release receipt to.
            ticket=str(members[0]) if members else "",
            mode=str(data.get("mode") or ""),
            op_id=str(data.get("release_op_id") or payload.get("op_id") or ""),
        )
        if not logged.get("ok"):
            payload["attempt_record_error"] = logged.get("error", "unknown")
    _emit(payload, as_json)
    return 0 if result.ok else 1


_SOURCE_APPEND_USAGE = (
    "source append [--to SRC-###] [--class APPEND|SUPERSEDE|CLARIFICATION|CONFLICT] "
    "[--delta implementation|evidence|review|packaging|context] "
    "[--supersedes SRC-###:R###,SRC-###] [--label TEXT] (--file PATH | --hex HEX | -- TEXT) | "
    "source apply-append <SRC-###> | source appends"
)


def _source_append_command(
    project_root: Path, action: str, rest: list[str], as_json: bool, dry_run: bool
) -> int:
    """SRC-104 / T-1461: operational appends are mission input, not prose.

    `append` makes the bytes durable against the controlling mission source,
    `apply-append` projects them into requirements, Work and the minimum
    truthful rewind, and `appends` is the read-only view status shares.
    """
    from saipen_engine import source_append

    if action == "appends":
        _emit(source_append.append_status(project_root), as_json)
        return 0
    if not dry_run and _negotiate_capability(project_root) == "read-only":
        return _capability_refusal(as_json)
    if action == "apply-append":
        if len(rest) != 1 or not re.fullmatch(r"SRC-\d+", rest[0]):
            _emit(
                {"ok": False, "code": "VALIDATION_FAILED", "detail": _SOURCE_APPEND_USAGE}, as_json
            )
            return 2
        if dry_run:
            source, entry = source_append.find_append(project_root, rest[0])
            _emit(
                {
                    "ok": entry is not None,
                    "code": "PLAN" if entry is not None else "APPEND_NOT_FOUND",
                    "dry_run": True,
                    "receipt": rest[0],
                    "source": source,
                    "state": (entry or {}).get("state"),
                },
                as_json,
            )
            return 0 if entry is not None else 1
        result = source_append.apply_append(project_root, rest[0], actor=_agent_for(project_root))
        _emit(result, as_json)
        return 0 if result.get("ok") else 1
    opts = {
        "to": None,
        "class": source_append.APPEND,
        "delta": "implementation",
        "supersedes": "",
        "label": "",
        "file": None,
        "hex": None,
    }
    body_tokens: list[str] = []
    i = 0
    while i < len(rest):
        token = rest[i]
        if token == "--":
            body_tokens.extend(rest[i + 1 :])
            break
        key = token[2:] if token.startswith("--") else None
        if key in opts:
            if i + 1 >= len(rest):
                _emit(
                    {"ok": False, "code": "VALIDATION_FAILED", "detail": f"{token} needs a value"},
                    as_json,
                )
                return 2
            opts[key] = rest[i + 1]
            i += 2
            continue
        if token.startswith("--"):
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"unknown flag {token!r}",
                    "usage": _SOURCE_APPEND_USAGE,
                },
                as_json,
            )
            return 2
        body_tokens.append(token)
        i += 1
    carriers = [bool(opts["file"]), bool(opts["hex"]), bool(body_tokens)]
    if sum(carriers) != 1:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "source append takes exactly one of --file, --hex or -- TEXT",
                "usage": _SOURCE_APPEND_USAGE,
            },
            as_json,
        )
        return 2
    try:
        if opts["file"]:
            body = Path(opts["file"]).read_bytes().decode("utf-8")
        elif opts["hex"]:
            body = bytes.fromhex(opts["hex"]).decode("utf-8")
        else:
            body = " ".join(body_tokens)
    except (OSError, ValueError) as exc:
        _emit(
            {"ok": False, "code": "VALIDATION_FAILED", "detail": f"cannot read append: {exc}"},
            as_json,
        )
        return 1
    supersedes = [part.strip() for part in str(opts["supersedes"]).split(",") if part.strip()]
    if dry_run:
        target = source_append.resolve_controlling_source(project_root, opts["to"])
        _emit(
            {
                "ok": bool(target.get("ok")),
                "code": "PLAN" if target.get("ok") else target.get("code"),
                "dry_run": True,
                "source": target.get("source"),
                "class": opts["class"],
                "delta": opts["delta"],
                "supersedes": supersedes,
                "derived_clauses": len(source_append.derive_normative_clauses(body)),
                "detail": target.get("detail"),
            },
            as_json,
        )
        return 0 if target.get("ok") else 1
    result = source_append.append(
        project_root,
        body,
        to=opts["to"],
        klass=str(opts["class"]).upper(),
        delta=str(opts["delta"]).lower(),
        supersedes=supersedes,
        label=opts["label"],
        actor=_agent_for(project_root),
        task_file=opts["file"],
    )
    _emit(result, as_json)
    return 0 if result.get("ok") else 1


def _source(project_root: Path, args: list[str], as_json: bool, dry_run: bool) -> int:
    """T-1162: lossless source receipts.

    Subcommands:
      capture           capture a large audit/instruction verbatim (mutating)
      status <SRC>      read-only projection (identity, work, coverage)
      show <SRC>        forensic body retrieval (active or archived)
      delta <SRC>       read-only classification of the UNADMITTED worktree delta
                        against this receipt's clauses (SRC-325 §10); reports
                        provenance, never admits, settles or writes
      recover           read-only orphan-receipt crash diagnostic
      req <SRC> <RID> <class> [--when-environment HOST] <text...>
      disp <SRC> <RID> <DISPOSITION> [--work T-x] [--evidence E-y]
           [--environment HOST]
      quarantine <SRC> [--reason CODE]
                        retain exact local authority; exclude body from export
      close <SRC>       close ONLY when coverage is terminal (mutating)
      archive <SRC>     move a CLOSED receipt to cold storage (mutating)
      purge <SRC>       hard purge, tombstone retained (mutating, explicit)
      retire <SRC>      retire a STALE, non-actionable receipt: cold copy of
                        the original bytes, tombstone out of CURRENT gating
                        (mutating; reason classes in SOURCES.md)
      repair-contract <SRC>
                        restore a seed-residue Contract head from the newest
                        surviving immutable revision, rebuilding the coverage
                        skeleton with UNKNOWN dispositions (mutating; refuses
                        every other shape)

    SOURCE BODY IS DATA: captured text is never routed as a command.
    """
    from saipen_engine import intake

    if not args:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "source needs a subcommand: capture|status|show|delta|req|"
                "disp|quarantine|link|close|archive|purge|retire|mark-body-lost|"
                "accept-work-loss|decompose-closed|recover|reconcile|normalize|"
                "repair-contract|append|apply-append|appends",
            },
            as_json,
        )
        return 2
    action = args[0]
    rest = args[1:]
    if action in ("append", "apply-append", "appends"):
        return _source_append_command(project_root, action, rest, as_json, dry_run)
    if action == "retire":
        # T-1434 M3 / SRC-088: receipt-only retirement. Eligibility proves the
        # reason class and that no unresolved actionable requirement is being
        # discarded; the original body bytes are preserved verbatim in cold
        # storage and the tombstone leaves CURRENT gating in ONE journaled
        # transaction.
        _opts, _pos, _opt_err = _parse_value_options(
            rest[1:],
            {"--reason": "reason", "--successor": "successor", "--note": "note"},
        )
        _retire_usage = (
            "source retire needs <SRC-###> --reason EMPTY_STALE_SOURCE|"
            "STALE_CREDENTIAL|SUPERSEDED_SOURCE|ORPHANED_RECEIPT|"
            "MISROUTED_PROJECT_BINDING [--successor SRC-###] [--note TEXT]"
        )
        if not rest or not re.fullmatch(r"SRC-\d+", rest[0], re.IGNORECASE):
            _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": _retire_usage}, as_json)
            return 2
        if _opt_err:
            _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": _opt_err}, as_json)
            return 2
        if _pos:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"source retire takes <SRC-###>; surplus: {' '.join(_pos)}",
                },
                as_json,
            )
            return 2
        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        _ho = _ensure_handover(project_root, as_json, dry_run)
        if _ho is not None:
            return _ho
        from saipen_engine.operations import retire_source as _retire_source

        result = _retire_source(
            project_root,
            rest[0].upper(),
            _agent_for(project_root),
            reason=str(_opts.get("reason") or ""),
            successor=_opts.get("successor") or None,
            note=_opts.get("note") or None,
            dry_run=dry_run,
        )
        _emit(result.to_dict(), as_json)
        return 0 if result.ok else 1
    if action == "mark-body-lost":
        # T-2325: record a provably absent active source body as immutable
        # SOURCE_BODY_LOST with witnessed owner authority, without fabricating
        # body bytes, contract, coverage, or PASS.
        _opts, _pos, _opt_err = _parse_value_options(
            rest[1:],
            {
                "--authority": "authority",
                "--authority-file": "authority_file",
                "--evidence": "evidence",
            },
        )
        _mbl_usage = (
            "source mark-body-lost needs <SRC-###> --evidence <TEXT> "
            "[--authority SRC-### | --authority-file PATH]"
        )
        if not rest or not re.fullmatch(r"SRC-\d+", rest[0], re.IGNORECASE):
            _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": _mbl_usage}, as_json)
            return 2
        if _opt_err:
            _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": _opt_err}, as_json)
            return 2
        if _pos:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"source mark-body-lost takes <SRC-###>; surplus: {' '.join(_pos)}",
                },
                as_json,
            )
            return 2
        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        _ho = _ensure_handover(project_root, as_json, dry_run)
        if _ho is not None:
            return _ho
        from saipen_engine.operations import mark_source_body_lost as _mark_body_lost

        result = _mark_body_lost(
            project_root,
            rest[0].upper(),
            _agent_for(project_root),
            authority=_opts.get("authority") or None,
            authority_file=_opts.get("authority_file") or None,
            evidence=str(_opts.get("evidence") or ""),
            dry_run=dry_run,
        )
        _emit(result.to_dict(), as_json)
        return 0 if result.ok else 1
    if action == "accept-work-loss":
        # F1: record authority-witnessed ROW_LOST Work absence as immutable
        # SOURCE_WORK_LOST, archiving original receipt bytes verbatim, marking
        # open requirements HISTORY_LOST (non-PASS terminal), and never
        # fabricating PASS evidence or a Work row.
        _cov_unrec = False
        _raw_rest = list(rest[1:])
        _filtered_rest: list[str] = []
        _cov_unrec_dup = False
        for _tok in _raw_rest:
            if _tok == "--coverage-unrecoverable":
                if _cov_unrec:
                    _cov_unrec_dup = True
                _cov_unrec = True
            else:
                _filtered_rest.append(_tok)
        _opts, _pos, _opt_err = _parse_value_options(
            _filtered_rest,
            {
                "--work": "work",
                "--authority": "authority",
                "--authority-file": "authority_file",
                "--note": "note",
                "--coverage-loss-authority": "coverage_loss_authority",
                "--coverage-loss-authority-file": "coverage_loss_authority_file",
                "--coverage-loss-evidence": "coverage_loss_evidence",
            },
        )
        _awl_usage = (
            "source accept-work-loss needs <SRC-###> --work <T-###> "
            "(--authority <SRC-###> | --authority-file <PATH>) [--note <TEXT>] "
            "[--coverage-unrecoverable --coverage-loss-authority <SRC-###>|--coverage-loss-authority-file <PATH> "
            "--coverage-loss-evidence <TEXT>]"
        )
        if not rest or not re.fullmatch(r"SRC-\d+", rest[0], re.IGNORECASE):
            _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": _awl_usage}, as_json)
            return 2
        if _cov_unrec_dup:
            _emit(
                {"ok": False, "code": "VALIDATION_FAILED", "detail": "duplicate option --coverage-unrecoverable"},
                as_json,
            )
            return 2
        if _opt_err:
            _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": _opt_err}, as_json)
            return 2
        if _pos or not _opts.get("work"):
            _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": _awl_usage}, as_json)
            return 2
        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        _ho = _ensure_handover(project_root, as_json, dry_run)
        if _ho is not None:
            return _ho
        from saipen_engine.operations import accept_source_work_loss as _accept_work_loss

        result = _accept_work_loss(
            project_root,
            rest[0].upper(),
            str(_opts["work"]).upper(),
            _agent_for(project_root),
            authority=_opts.get("authority") or None,
            authority_file=_opts.get("authority_file") or None,
            note=str(_opts.get("note") or ""),
            coverage_unrecoverable=_cov_unrec,
            coverage_loss_authority=_opts.get("coverage_loss_authority") or None,
            coverage_loss_authority_file=_opts.get("coverage_loss_authority_file") or None,
            coverage_loss_evidence=str(_opts.get("coverage_loss_evidence") or ""),
            dry_run=dry_run,
        )
        _emit(result.to_dict(), as_json)
        return 0 if result.ok else 1
    if action == "decompose-closed":
        # T-2327: post-closure requirement decomposition preserving closed
        # receipt immutability while creating/binding an active successor
        # receipt and Work for unresolved obligations.
        _opts, _pos, _opt_err = _parse_value_options(
            rest[1:],
            {"--clauses-file": "clauses_file", "--work": "work"},
        )
        _dc_usage = (
            "source decompose-closed needs <SRC-###> --clauses-file <JSON-PATH> "
            "[--work T-###]"
        )
        if not rest or not re.fullmatch(r"SRC-\d+", rest[0], re.IGNORECASE):
            _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": _dc_usage}, as_json)
            return 2
        if _opt_err:
            _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": _opt_err}, as_json)
            return 2
        if _pos or not _opts.get("clauses_file"):
            _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": _dc_usage}, as_json)
            return 2
        try:
            _raw_clauses = Path(_opts["clauses_file"]).expanduser().read_text(encoding="utf-8-sig")
            _parsed_clauses = json.loads(_raw_clauses)
            if isinstance(_parsed_clauses, dict) and isinstance(_parsed_clauses.get("clauses"), list):
                _parsed_clauses = _parsed_clauses["clauses"]
            if not isinstance(_parsed_clauses, list):
                raise ValueError("clauses file must contain a JSON list or {\"clauses\": [...]}")
        except (OSError, ValueError) as exc:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"clauses file unreadable: {exc}",
                },
                as_json,
            )
            return 2
        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        _ho = _ensure_handover(project_root, as_json, dry_run)
        if _ho is not None:
            return _ho
        from saipen_engine.operations import decompose_closed_source as _decompose_closed

        result = _decompose_closed(
            project_root,
            rest[0].upper(),
            _agent_for(project_root),
            clauses=_parsed_clauses,
            successor_work=_opts.get("work") or None,
            dry_run=dry_run,
        )
        _emit(result.to_dict(), as_json)
        return 0 if result.ok else 1
    if action == "link":
        # T-1437: canonical multi-work membership. ONE source receipt may
        # legitimately produce several Work items; this adds ONE Work to the
        # durable membership without moving the historical primary.
        _opts, _pos, _opt_err = _parse_value_options(rest[1:], {"--work": "work"})
        _link_usage = (
            "source link needs <SRC-###> --work T-### "
            "(adds one Work to the receipt's durable membership)"
        )
        if not rest or not re.fullmatch(r"SRC-\d+", rest[0], re.IGNORECASE):
            _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": _link_usage}, as_json)
            return 2
        if _opt_err:
            _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": _opt_err}, as_json)
            return 2
        if _pos:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"source link takes <SRC-###>; surplus: {' '.join(_pos)}",
                },
                as_json,
            )
            return 2
        if not str(_opts.get("work") or "").strip():
            _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": _link_usage}, as_json)
            return 2
        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        _ho = _ensure_handover(project_root, as_json, dry_run)
        if _ho is not None:
            return _ho
        from saipen_engine import intake as _intake_mod

        receipt_id = rest[0].upper()
        work_id = str(_opts.get("work") or "").strip()
        if dry_run:
            try:
                plan, outcome = _intake_mod._plan_link_work_to(project_root, receipt_id, work_id)
            except (OSError, PermissionError, ValueError) as exc:
                _emit(_intake_mod._write_refusal(exc), as_json)
                return 1
            if outcome is not None:
                if outcome.get("ok"):
                    _emit(
                        {
                            "ok": True,
                            "code": "DRY_RUN_PLAN",
                            "receipt": receipt_id,
                            "work": work_id,
                            "linked_work": outcome.get("linked_work"),
                            "linked_works": outcome.get("linked_works"),
                            "would_add": False,
                            "targets": [],
                            "writes": 0,
                        },
                        as_json,
                    )
                    return 0
                _emit(outcome, as_json)
                return 2 if outcome.get("code") == "INVALID_ID" else 1
            assert plan is not None
            _emit(
                {
                    "ok": True,
                    "code": "DRY_RUN_PLAN",
                    "op_id": plan.op_id,
                    "operation": plan.operation,
                    "receipt": receipt_id,
                    "work": work_id,
                    "linked_work": plan.expected.get("linked_work"),
                    "linked_works": plan.expected.get("linked_works"),
                    "would_add": True,
                    "targets": [t.path for t in plan.targets],
                    "writes": 0,
                },
                as_json,
            )
            return 0
        resolved = _intake_mod.link_work_to(project_root, receipt_id, work_id)
        _emit(resolved, as_json)
        return 0 if resolved.get("ok") else 1
    if action == "rebind":
        # ZAICODE audit finding C (T-2139): the authorized primary re-point.
        # `source link` (above) stays membership-only; this verb exists for the
        # measured case where the recorded primary row is gone from BOARD and
        # only a re-pointed live owner can carry the receipt's closure work.
        _opts, _pos, _opt_err = _parse_value_options(
            rest[1:],
            {"--work": "work", "--reason": "reason", "--authority": "authority"},
        )
        _rebind_usage = (
            "source rebind needs <SRC-###> --work T-### --reason CODE "
            "--authority SRC-### (re-points the receipt's primary Work)"
        )
        if not rest or not re.fullmatch(r"SRC-\d+", rest[0], re.IGNORECASE):
            _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": _rebind_usage}, as_json)
            return 2
        if _opt_err:
            _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": _opt_err}, as_json)
            return 2
        if _pos:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"source rebind takes <SRC-###>; surplus: {' '.join(_pos)}",
                },
                as_json,
            )
            return 2
        _rebind_work = str(_opts.get("work") or "").strip()
        _rebind_reason = str(_opts.get("reason") or "").strip()
        _rebind_authority = str(_opts.get("authority") or "").strip()
        if not (_rebind_work and _rebind_reason and _rebind_authority):
            _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": _rebind_usage}, as_json)
            return 2
        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        _ho = _ensure_handover(project_root, as_json, dry_run)
        if _ho is not None:
            return _ho
        from saipen_engine import intake as _intake_mod

        if dry_run:
            receipt_id = rest[0].upper()
            try:
                plan, refusal = _intake_mod._plan_rebind_work_to(
                    project_root,
                    receipt_id,
                    _rebind_work,
                    reason=_rebind_reason,
                    authority=_rebind_authority,
                )
            except (OSError, PermissionError, ValueError) as exc:
                _emit(_intake_mod._write_refusal(exc), as_json)
                return 1
            if refusal is not None:
                _emit(refusal, as_json)
                return 2 if refusal.get("code") == "INVALID_ID" else 1
            assert plan is not None
            _emit(
                {
                    "ok": True,
                    "code": "DRY_RUN_PLAN",
                    "op_id": plan.op_id,
                    "operation": plan.operation,
                    "receipt": receipt_id,
                    "work": _rebind_work,
                    "linked_work": plan.expected.get("previous_linked_work"),
                    "linked_works": plan.expected.get("linked_works"),
                    "would_rebind": True,
                    "reason": _rebind_reason,
                    "authority": _rebind_authority,
                    "targets": [t.path for t in plan.targets],
                    "writes": 0,
                },
                as_json,
            )
            return 0
        resolved = _intake_mod.rebind_work_to(
            project_root,
            rest[0].upper(),
            _rebind_work,
            reason=_rebind_reason,
            authority=_rebind_authority,
        )
        _emit(resolved, as_json)
        return 0 if resolved.get("ok") else 1
    # CORE-002 (audit fdc73e06): dry-run is one semantic PLAN path, not a
    # short-circuit. Refusals at parsing/validation stage are returned for
    # invalid input the same way under dry-run; valid requests are PLANned
    # with concrete target paths, zero writes, and the canonical mutator is
    # NOT invoked. The old `SOURCE_DRY_RUN` early-return certified invalid
    # input as successful, which is removed here.
    if action in ("capture", "close", "archive", "purge", "req", "disp", "quarantine"):
        if _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)

    if dry_run and action in ("capture", "close", "archive", "purge", "req", "disp", "quarantine"):
        return _source_dry_run_plan(project_root, action, rest, as_json)

    if action == "capture":
        # Body from --file, stdin (piped), or positional args. Recognized
        # flags are removed wherever they appear; `--` makes all following
        # tokens opaque body data.
        transport_transform = "none"
        kind = "user_instruction"
        work = None
        amends = None
        file_path = None
        body_tokens = []
        opaque = False
        i = 0
        while i < len(rest):
            token = rest[i]
            if opaque:
                body_tokens.append(token)
                i += 1
                continue
            if token == "--":
                opaque = True
                i += 1
                continue
            if token in ("--file", "--kind", "--work", "--amends"):
                if i + 1 >= len(rest):
                    _emit(
                        {
                            "ok": False,
                            "code": "VALIDATION_FAILED",
                            "detail": f"{token} needs a value",
                        },
                        as_json,
                    )
                    return 2
                value = rest[i + 1]
                if token == "--file":
                    file_path = value
                elif token == "--kind":
                    kind = value
                elif token == "--work":
                    work = value
                else:
                    amends = value
                i += 2
                continue
            if token.startswith("--"):
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": f"unknown flag {token!r}",
                    },
                    as_json,
                )
                return 2
            body_tokens.append(token)
            i += 1
        if file_path and body_tokens:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": ("source capture accepts either --file or body text, not both"),
                },
                as_json,
            )
            return 2
        if file_path:
            try:
                body = Path(file_path).read_bytes().decode("utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": f"cannot read file: {exc}",
                    },
                    as_json,
                )
                return 1
        else:
            if not body_tokens and not sys.stdin.isatty():
                try:
                    body = sys.stdin.buffer.read().decode("utf-8")
                except UnicodeDecodeError as exc:
                    _emit(
                        {
                            "ok": False,
                            "code": "VALIDATION_FAILED",
                            "detail": f"stdin is not UTF-8: {exc}",
                        },
                        as_json,
                    )
                    return 1
            elif body_tokens:
                body = " ".join(body_tokens)
                transport_transform = "argv_join_spaces"
            else:
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": ("source capture needs a body (args, --file, or piped stdin)"),
                    },
                    as_json,
                )
                return 2
        from saipen_engine import operator_task

        provenance = operator_task.witness(body, root=project_root)
        if provenance.get("code"):
            _emit({"ok": False, **provenance}, as_json)
            return 1
        result = intake.capture(
            project_root,
            body,
            source_kind=kind,
            work=work,
            amends=amends,
            transport_transform=transport_transform,
            request_provenance=provenance,
        )
        if result.get("ok"):
            operator_task.authority_for_receipt(
                project_root, result["receipt"], existing_only=False,
            )
        _emit(result, as_json)
        return 0 if result.get("ok") else 1

    if action == "status":
        if len(rest) != 1:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "source status needs <SRC-ID>",
                },
                as_json,
            )
            return 2
        result = intake.status(project_root, rest[0])
        _emit(result, as_json)
        return 0 if result.get("ok") else 1

    if action == "reconcile":
        # T-1300 (AUDAPACK T-171): the read-only survey IS the contradiction
        # report; only --confirm performs the one journaled convergence, and
        # a dry-run always degrades to the survey (zero writes).
        confirm = "--confirm" in rest
        rest = [token for token in rest if token != "--confirm"]
        if len(rest) != 1:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "source reconcile needs <SRC-ID> and accepts only [--confirm]",
                },
                as_json,
            )
            return 2
        apply = bool(confirm and not dry_run)
        if apply and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        result = intake.reconcile_receipt(project_root, rest[0], apply=apply)
        _emit(result, as_json)
        return 0 if result.get("ok") else 1

    if action == "normalize":
        if rest:
            _emit(
                {"ok": False, "code": "VALIDATION_FAILED",
                 "detail": "source normalize accepts no arguments"},
                as_json,
            )
            return 2
        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        result = intake.normalize_receipt_ranges(project_root, dry_run=dry_run)
        _emit(result, as_json)
        return 0 if result.get("ok") else 1

    if action == "repair-contract":
        # T-2012/SRC-383: a Contract head reset to the seed residue while its
        # immutable revisions survive leaves every gate answering
        # CONTRACT_DRIFT and retirement refuses under live Work (T-1476), so
        # the ONE deadlock shape gets ONE canonical repair. The verb restores
        # the newest revision's exact bytes; it never invents a clause or a
        # disposition.
        if len(rest) != 1 or not re.fullmatch(r"SRC-\d+", rest[0], re.IGNORECASE):
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "source repair-contract needs exactly <SRC-###>",
                },
                as_json,
            )
            return 2
        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        result = intake.repair_contract_head(project_root, rest[0], dry_run=dry_run)
        _emit(result, as_json)
        return 0 if result.get("ok") else 1

    if action == "recover":
        # T-2050: the survey alone was a dead end for a row an earlier scrub
        # moved while an ACTIVE receipt still names it. `--confirm` performs the
        # one journaled restore of exactly those rows; the plain form stays the
        # read-only report, and a dry-run always degrades to it.
        confirm = "--confirm" in rest
        rest = [token for token in rest if token != "--confirm"]
        if rest:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "source recover accepts only [--confirm]",
                },
                as_json,
            )
            return 2
        if not confirm or dry_run:
            _emit(intake.recover_orphans(project_root), as_json)
            return 0
        if _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        outcome = restore_board_rows(project_root, _agent_for(project_root)).to_dict()
        _emit(outcome, as_json)
        return 0 if outcome.get("ok") else 1

    if action == "reconcile-index":
        # T-2051: the index lost the entries for receipts whose byte-exact
        # bundles never left `.saipen/archive/source/`, so the validator's
        # `BOARD Work T-x references missing source receipt SRC-y` named a
        # break no verb could close. The plan is read-only and names, per id,
        # whether a proven bundle backs it or which carrier is missing;
        # `--confirm` re-registers only the proven ones, transactionally.
        confirm = "--confirm" in rest
        rest = [token for token in rest if token != "--confirm"]
        if any(not re.fullmatch(r"SRC-\d{3,}", token) for token in rest):
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "source reconcile-index takes [SRC-### ...] [--confirm]",
                },
                as_json,
            )
            return 2
        from saipen_engine import source_reindex

        if not confirm or dry_run:
            report = source_reindex.plan(project_root)
            _emit(report, as_json)
            return 0 if report.get("ok") else 1
        if _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        outcome = reconcile_source_index(
            project_root, _agent_for(project_root), rest or None
        ).to_dict()
        _emit(outcome, as_json)
        return 0 if outcome.get("ok") else 1

    if action == "show":
        if len(rest) != 1:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "source show needs <SRC-ID>",
                },
                as_json,
            )
            return 2
        result = intake.read_body(project_root, rest[0])
        if as_json:
            _emit(result, True)
            return 0 if result.get("ok") else 1
        if not result.get("ok"):
            _emit(result, as_json)
            return 1
        if result.get("body_lost"):
            auth = result.get("authority") or {}
            print(
                f"{result.get('receipt')}: SOURCE_BODY_LOST\n"
                f"source_sha256: {result.get('source_sha256')}\n"
                f"missing_body_path: {result.get('missing_body_path')}\n"
                f"linked_work: {result.get('linked_work')}\n"
                f"authority: {auth.get('kind')}:{auth.get('ref')} ({auth.get('sha256')})\n"
                f"recorded_at: {result.get('recorded_at')} ({result.get('event_id')})\n"
                f"search_evidence: {result.get('search_evidence')}"
            )
            return 0
        print(result["body"])
        return 0

    if action == "delta":
        # SRC-325 §10: implementation that happened OUTSIDE the canonical
        # lifecycle is evidence, not history. This reports it and stops -- no
        # Source minted, no LOG event, no Work claimed, nothing marked DONE.
        if len(rest) != 1:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "source delta needs <SRC-ID>",
                },
                as_json,
            )
            return 2
        from saipen_engine.handoff_reconciliation import classify_external_delta

        record = classify_external_delta(project_root, receipt=rest[0])
        result = record.to_dict()
        observable = record.delta_status == "KNOWN"
        result["ok"] = observable
        result["code"] = record.disposition
        _emit(result, as_json)
        return 0 if observable else 1

    if action == "req":
        if len(rest) < 4:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "source req needs <SRC> <RID> <class> <text...>",
                },
                as_json,
            )
            return 2
        receipt_id, rid, clause_class = rest[0], rest[1], rest[2]
        when_environment = None
        text_tokens = rest[3:]
        if text_tokens[:1] == ["--when-environment"]:
            if len(text_tokens) < 3:
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": "--when-environment needs HOST and clause text",
                    },
                    as_json,
                )
                return 2
            when_environment = text_tokens[1]
            text_tokens = text_tokens[2:]
        text = " ".join(text_tokens)
        result = intake.add_requirement(
            project_root,
            receipt_id,
            rid=rid,
            text=text,
            clause_class=clause_class,
            when_environment=when_environment,
        )
        _emit(result, as_json)
        return 0 if result.get("ok") else 1

    if action == "disp":
        if len(rest) < 3:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": (
                        "source disp needs <SRC> <RID> <DISPOSITION> [--work T-x] [--evidence E-y]"
                    ),
                },
                as_json,
            )
            return 2
        receipt_id, rid, disposition = rest[0], rest[1], rest[2]
        work = evidence = verification = environment = None
        i = 3
        while i < len(rest):
            if rest[i] == "--work" and i + 1 < len(rest):
                work = rest[i + 1]
                i += 2
            elif rest[i] == "--evidence" and i + 1 < len(rest):
                evidence = rest[i + 1]
                i += 2
            elif rest[i] == "--verification" and i + 1 < len(rest):
                verification = rest[i + 1]
                i += 2
            elif rest[i] == "--environment" and i + 1 < len(rest):
                environment = rest[i + 1]
                i += 2
            else:
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": f"unknown flag {rest[i]!r}",
                    },
                    as_json,
                )
                return 2
        result = intake.set_disposition(
            project_root,
            receipt_id,
            rid,
            disposition,
            work=work,
            evidence=evidence,
            verification=verification,
            environment=environment,
        )
        if result.get("ok"):
            _close_finished_receipts(project_root, result, receipts=[receipt_id])
        _emit(result, as_json)
        return 0 if result.get("ok") else 1

    if action == "close":
        if len(rest) != 1:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "source close needs <SRC-ID>",
                },
                as_json,
            )
            return 2
        result = intake.close_receipt(project_root, rest[0])
        _emit(result, as_json)
        return 0 if result.get("ok") else 1

    if action == "quarantine":
        reason = "OPERATOR_MARKED"
        if len(rest) == 1:
            receipt_id = rest[0]
        elif len(rest) == 3 and rest[1] == "--reason":
            receipt_id, reason = rest[0], rest[2]
        else:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "source quarantine needs <SRC-ID> [--reason CODE]",
                },
                as_json,
            )
            return 2
        result = intake.quarantine_receipt(project_root, receipt_id, reason=reason)
        _emit(result, as_json)
        return 0 if result.get("ok") else 1

    if action == "archive":
        if len(rest) != 1:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "source archive needs <SRC-ID>",
                },
                as_json,
            )
            return 2
        result = intake.archive_receipt(project_root, rest[0])
        _emit(result, as_json)
        return 0 if result.get("ok") else 1

    if action == "purge":
        if len(rest) != 2 or rest[1] != "--confirm":
            _emit(
                {
                    "ok": False,
                    "code": "CONFIRMATION_REQUIRED",
                    "detail": "source purge needs <SRC-ID> --confirm",
                },
                as_json,
            )
            return 2
        result = intake.purge_receipt(project_root, rest[0])
        _emit(result, as_json)
        return 0 if result.get("ok") else 1

    _emit(
        {
            "ok": False,
            "code": "VALIDATION_FAILED",
            "detail": f"unknown source subcommand {action!r}",
        },
        as_json,
    )
    return 2


def _source_dry_run_plan(project_root: Path, action: str, rest: list[str], as_json: bool) -> int:
    """CORE-002: semantic PLAN for a source mutation under --dry-run.

    Parses and validates the request exactly like the real mutation path
    (same refusal classes), computes the concrete planned target paths from
    the live project state, and returns a structured plan with ZERO writes.
    """
    from saipen_engine import intake

    if action == "req":
        if len(rest) < 4:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "source req needs <SRC> <RID> <class> <text...>",
                },
                as_json,
            )
            return 2
        receipt_id, rid, clause_class = rest[0], rest[1], rest[2]
        when_environment = None
        text_tokens = rest[3:]
        if text_tokens[:1] == ["--when-environment"]:
            if len(text_tokens) < 3:
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": "--when-environment needs HOST and clause text",
                    },
                    as_json,
                )
                return 2
            when_environment = text_tokens[1]
            text_tokens = text_tokens[2:]
        text = " ".join(text_tokens)
        # T-1277: the dry-run planner MUST consume the same grammar authority
        # the apply path (intake.add_requirements) consumes, or a dry-run says
        # yes where apply says no -- the exact defect this fixes (an invalid
        # rid like R-001 certified DRY_RUN_PLAN while apply REFUSEd INVALID_ID).
        normalized, refusal = intake.validate_requirement_clauses(
            receipt_id,
            [
                {
                    "rid": rid,
                    "text": text,
                    "class": clause_class,
                    "when_environment": when_environment,
                }
            ],
        )
        if refusal is not None:
            _emit(refusal, as_json)
            return 1
        assert normalized is not None
        plan_rid = normalized[0][0]
        contract = intake._read_contract(Path(project_root), receipt_id)
        if not contract:
            _emit(
                {"ok": False, "code": "TICKET_NOT_FOUND", "detail": receipt_id},
                as_json,
            )
            return 1
        # T-1531: mirror the apply path's read-only STATE check. add_requirements
        # refuses an already-present rid (intake.py 'requirement {rid} exists');
        # the coverage ledger is read here anyway, so the dry-run refuses it too
        # rather than planning green where apply says no.
        try:
            ledger = intake._read_coverage(Path(project_root), receipt_id)
        except (OSError, ValueError):
            ledger = {"requirements": {}}
        if plan_rid in (ledger.get("requirements") or {}):
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"requirement {plan_rid} exists",
                },
                as_json,
            )
            return 1
        new_revision = int(contract.get("interpretation_revision", 0)) + 1
        _emit(
            {
                "ok": True,
                "code": "DRY_RUN_PLAN",
                "action": "req",
                "receipt": receipt_id,
                "rid": plan_rid,
                "revision": new_revision,
                "when_environment": when_environment,
                "targets": [
                    f".saipen/intake/contracts/{receipt_id}.json",
                    f".saipen/intake/contracts/{receipt_id}.r{new_revision:03d}.json",
                    f".saipen/intake/coverage/{receipt_id}.json",
                ],
                "detail": "planned Contract + immutable revision + coverage commit; no writes",
            },
            as_json,
        )
        return 0
    if action == "disp":
        if len(rest) < 3:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "source disp needs <SRC> <RID> <DISPOSITION>",
                },
                as_json,
            )
            return 2
        receipt_id, rid, disposition = rest[0], rest[1], rest[2]
        work = evidence = verification = environment = None
        i = 3
        while i < len(rest):
            if rest[i] in ("--work", "--evidence", "--verification", "--environment"):
                if i + 1 >= len(rest):
                    _emit(
                        {
                            "ok": False,
                            "code": "VALIDATION_FAILED",
                            "detail": f"{rest[i]} needs a value",
                        },
                        as_json,
                    )
                    return 2
                value = rest[i + 1]
                if rest[i] == "--work":
                    work = value
                elif rest[i] == "--evidence":
                    evidence = value
                elif rest[i] == "--verification":
                    verification = value
                else:
                    environment = value
                i += 2
                continue
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"unknown flag {rest[i]!r}",
                },
                as_json,
            )
            return 2
        # T-1277: same grammar authority as set_disposition (receipt id +
        # disposition), so dry-run cannot certify a disp the apply path refuses.
        normalized_rid, refusal = intake.validate_disposition_request(receipt_id, rid, disposition)
        if refusal is not None:
            _emit(refusal, as_json)
            return 1
        assert normalized_rid is not None
        # T-1531: mirror the apply path's read-only STATE check. set_disposition
        # refuses a rid absent from coverage ('unknown requirement {rid}'); the
        # ledger is read here anyway to plan, so the dry-run refuses it too.
        try:
            _disp_ledger = intake._read_coverage(Path(project_root), receipt_id)
        except (OSError, ValueError):
            _disp_ledger = {"requirements": {}}
        if normalized_rid not in (_disp_ledger.get("requirements") or {}):
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"unknown requirement {normalized_rid}",
                },
                as_json,
            )
            return 1
        if disposition == "UNAVAILABLE_ENVIRONMENT":
            contract = intake._read_contract(Path(project_root), receipt_id) or {}
            clause = (contract.get("clauses") or {}).get(normalized_rid) or {}
            if not environment or clause.get("when_environment") != environment:
                _emit(
                    {
                        "ok": False,
                        "code": "ENVIRONMENT_WAIVER_REFUSED",
                        "detail": (
                            "UNAVAILABLE_ENVIRONMENT requires a matching structured "
                            "when_environment clause and --environment probe"
                        ),
                    },
                    as_json,
                )
                return 1
            probed = intake._probe_environment_absence(environment)
            if not probed.get("ok"):
                _emit(probed, as_json)
                return 1
        _emit(
            {
                "ok": True,
                "code": "DRY_RUN_PLAN",
                "action": "disp",
                "receipt": receipt_id,
                "rid": normalized_rid,
                "disposition": disposition,
                "work": work,
                "evidence": evidence,
                "verification": verification,
                "environment": environment,
                "targets": [f".saipen/intake/coverage/{receipt_id}.json"],
                "detail": "planned coverage ledger update; no writes",
            },
            as_json,
        )
        return 0
    if action == "capture":
        has_body = bool(rest) or (not sys.stdin.isatty())
        if not has_body:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "source capture needs a body (args, --file, or piped stdin)",
                },
                as_json,
            )
            return 2
        _emit(
            {
                "ok": True,
                "code": "DRY_RUN_PLAN",
                "action": "capture",
                "targets": [
                    ".saipen/intake/active/SRC-NNN.md",
                    ".saipen/intake/active/SRC-NNN.meta.json",
                    ".saipen/intake/index.json",
                ],
                "detail": "planned immutable source body + metadata + index; no writes",
            },
            as_json,
        )
        return 0
    if action == "quarantine":
        reason = "OPERATOR_MARKED"
        if len(rest) == 1:
            receipt_id = rest[0]
        elif len(rest) == 3 and rest[1] == "--reason":
            receipt_id, reason = rest[0], rest[2]
        else:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "source quarantine needs <SRC-ID> [--reason CODE]",
                },
                as_json,
            )
            return 2
        if not re.fullmatch(r"SRC-\d+", receipt_id):
            _emit({"ok": False, "code": "INVALID_ID", "detail": receipt_id}, as_json)
            return 1
        if not re.fullmatch(r"[A-Z][A-Z0-9_-]{0,63}", reason):
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "quarantine reason must match [A-Z][A-Z0-9_-]{0,63}",
                },
                as_json,
            )
            return 1
        projection = intake.distribution_status(Path(project_root), receipt_id)
        if not projection.get("ok"):
            _emit(projection, as_json)
            return 1
        _emit(
            {
                "ok": True,
                "code": "DRY_RUN_PLAN",
                "action": "quarantine",
                "receipt": receipt_id,
                "reason": reason,
                "targets": [
                    f".saipen/quarantine/source/{receipt_id}.md",
                    f".saipen/intake/distribution/{receipt_id}.json",
                ],
                "detail": "planned exact-body relocation + distribution record; no writes",
            },
            as_json,
        )
        return 0
    if action == "close":
        if len(rest) != 1:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "source close needs <SRC-ID>",
                },
                as_json,
            )
            return 2
        receipt_id = rest[0]
        meta = intake._read_meta(Path(project_root), receipt_id)
        if not meta:
            _emit(
                {"ok": False, "code": "TICKET_NOT_FOUND", "detail": receipt_id},
                as_json,
            )
            return 1
        _emit(
            {
                "ok": True,
                "code": "DRY_RUN_PLAN",
                "action": "close",
                "receipt": receipt_id,
                "targets": [
                    f".saipen/archive/source/{receipt_id}.md",
                    f".saipen/archive/source/{receipt_id}.meta.json",
                    f".saipen/archive/source/{receipt_id}.coverage.json",
                    f".saipen/archive/source/{receipt_id}.contract.json",
                    f".saipen/intake/tombstones/{receipt_id}.json",
                    ".saipen/intake/index.json",
                ],
                "detail": "planned archive bundle + tombstone + index; no writes",
            },
            as_json,
        )
        return 0
    if action == "archive":
        if len(rest) != 1:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "source archive needs <SRC-ID>",
                },
                as_json,
            )
            return 2
        receipt_id = rest[0]
        _emit(
            {
                "ok": True,
                "code": "DRY_RUN_PLAN",
                "action": "archive",
                "receipt": receipt_id,
                "targets": [
                    f".saipen/archive/source/{receipt_id}.md",
                    f".saipen/archive/source/{receipt_id}.meta.json",
                    f".saipen/archive/source/{receipt_id}.coverage.json",
                    f".saipen/archive/source/{receipt_id}.contract.json",
                    f".saipen/intake/tombstones/{receipt_id}.json",
                    ".saipen/intake/index.json",
                ],
                "detail": "planned archive move + tombstone + index; no writes",
            },
            as_json,
        )
        return 0
    if action == "purge":
        if len(rest) != 2 or rest[1] != "--confirm":
            _emit(
                {
                    "ok": False,
                    "code": "CONFIRMATION_REQUIRED",
                    "detail": "source purge needs <SRC-ID> --confirm",
                },
                as_json,
            )
            return 2
        receipt_id = rest[0]
        index = intake._read_index(Path(project_root))
        tomb = index.get("tombstones", {}).get(receipt_id)
        if not tomb:
            _emit(
                {"ok": False, "code": "TICKET_NOT_FOUND", "detail": receipt_id},
                as_json,
            )
            return 1
        _emit(
            {
                "ok": True,
                "code": "DRY_RUN_PLAN",
                "action": "purge",
                "receipt": receipt_id,
                "targets": [
                    f".saipen/archive/source/{receipt_id}.md",
                    f".saipen/archive/source/{receipt_id}.meta.json",
                    f".saipen/archive/source/{receipt_id}.coverage.json",
                    f".saipen/archive/source/{receipt_id}.contract.json",
                    f".saipen/intake/tombstones/{receipt_id}.json",
                    ".saipen/intake/index.json",
                ],
                "detail": "planned destructive archive purge + tombstone + index; no writes",
            },
            as_json,
        )
        return 0
    _emit(
        {
            "ok": False,
            "code": "VALIDATION_FAILED",
            "detail": f"unknown source subcommand {action!r}",
        },
        as_json,
    )
    return 2


def _context(project_root: Path, args: list[str], as_json: bool, dry_run: bool) -> int:
    """saipen context cold|hot|audit|orient|mission (read-only)."""
    if not args:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "context needs a mode: cold|hot|audit|orient|mission",
            },
            as_json,
        )
        return 2
    mode = args[0]
    handoff_path = None
    surplus = args[1:]
    if mode == "mission":
        from saipen_engine.context import context_mission
        from saipen_engine.log import HistoryOwnershipError

        mission_ticket: str | None = None
        mission_owner: str | None = None
        mission_scopes: list[str] = []
        active_scopes_map: dict[str, list[str]] | None = None
        idx = 0
        while idx < len(surplus):
            tok = surplus[idx]
            if tok == "--ticket" and idx + 1 < len(surplus):
                mission_ticket = surplus[idx + 1]
                idx += 2
            elif tok.startswith("--ticket="):
                mission_ticket = tok.split("=", 1)[1]
                idx += 1
            elif tok == "--owner" and idx + 1 < len(surplus):
                mission_owner = surplus[idx + 1]
                idx += 2
            elif tok.startswith("--owner="):
                mission_owner = tok.split("=", 1)[1]
                idx += 1
            elif tok == "--scope" and idx + 1 < len(surplus):
                mission_scopes.extend(
                    p.strip() for p in surplus[idx + 1].split(",") if p.strip()
                )
                idx += 2
            elif tok.startswith("--scope="):
                mission_scopes.extend(
                    p.strip() for p in tok.split("=", 1)[1].split(",") if p.strip()
                )
                idx += 1
            elif tok == "--active-scopes-json" and idx + 1 < len(surplus):
                raw_scopes_json = surplus[idx + 1]
                idx += 2
                try:
                    parsed_scopes = json.loads(raw_scopes_json)
                    if not isinstance(parsed_scopes, dict):
                        raise ValueError("active scopes must be a JSON object")
                    active_scopes_map = parsed_scopes
                except ValueError as exc:
                    _emit(
                        {
                            "ok": False,
                            "code": "VALIDATION_FAILED",
                            "detail": f"invalid --active-scopes-json: {exc}",
                        },
                        as_json,
                    )
                    return 2
            elif tok.startswith("--active-scopes-json="):
                raw_scopes_json = tok.split("=", 1)[1]
                idx += 1
                try:
                    parsed_scopes = json.loads(raw_scopes_json)
                    if not isinstance(parsed_scopes, dict):
                        raise ValueError("active scopes must be a JSON object")
                    active_scopes_map = parsed_scopes
                except ValueError as exc:
                    _emit(
                        {
                            "ok": False,
                            "code": "VALIDATION_FAILED",
                            "detail": f"invalid --active-scopes-json: {exc}",
                        },
                        as_json,
                    )
                    return 2
            else:
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": f"context mission has unknown argument: {tok}",
                    },
                    as_json,
                )
                return 2
        try:
            payload = context_mission(
                project_root,
                ticket_id=mission_ticket,
                write_paths=mission_scopes or None,
                active_scopes=active_scopes_map,
                owner_id=mission_owner,
                current_agent=_agent_for(project_root),
            )
        except (HistoryOwnershipError, OSError) as exc:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"history-ownership: {type(exc).__name__}: {exc}",
                },
                as_json,
            )
            return 1
        if as_json or not payload.get("ok"):
            _emit(payload, as_json)
        else:
            conv = payload.get("convergence") or {}
            wq = payload.get("work_queue") or {}
            blk = payload.get("blockers") or {}
            print(
                f"mission convergence={conv.get('status')} "
                f"complete={conv.get('project_complete')} "
                f"queue_empty={conv.get('queue_empty')} "
                f"runnable={wq.get('runnable_total')} "
                f"blocked={blk.get('total_blocked')}"
            )
        return 0 if payload.get("ok") else 1
    if mode == "orient" and surplus[:1] == ["--handoff"] and len(surplus) >= 2:
        handoff_path = surplus[1]
        surplus = surplus[2:]
    if surplus:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": f"context {mode} has surplus: {' '.join(surplus)}",
            },
            as_json,
        )
        return 2
    if mode == "orient":
        from saipen_engine.cold_truth import orientation_projection, render_orientation

        result = orientation_projection(project_root, handoff_path=handoff_path)
        if as_json or not result.get("ok"):
            _emit(result, as_json)
        else:
            print(render_orientation(result), end="")
        return 0 if result.get("ok") else 1
    from saipen_engine.context import context_audit, context_cold, context_hot
    from saipen_engine.log import HistoryOwnershipError

    fn = {"cold": context_cold, "hot": context_hot, "audit": context_audit}.get(mode)
    if fn is None:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": f"unknown context mode {mode!r}; use cold|hot|audit|orient|mission",
            },
            as_json,
        )
        return 2
    try:
        # Second-wave P0: the projection routes as the SESSION agent, so
        # `context hot --agent B` reports A's live claim as FOREIGN instead of
        # impersonating A. audit has no routing surface and takes no agent.
        if mode == "audit":
            result = fn(project_root)
        else:
            result = fn(project_root, current_agent=_agent_for(project_root))
    except (HistoryOwnershipError, OSError) as exc:
        # Deterministic read-only failure contract (second-wave P1): a
        # symlinked/unreadable history node or canonical file must surface as
        # structured VALIDATION_FAILED with the reason, never a traceback.
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": f"history-ownership: {type(exc).__name__}: {exc}",
            },
            as_json,
        )
        return 1
    if as_json:
        _emit(result.to_dict(), as_json)
        return 0 if result.ok else 1
    if not result.ok:
        _emit(result.to_dict(), as_json)
        return 1
    if mode == "audit":
        payload = result.to_dict()
        payload.pop("ok", None)
        payload.pop("code", None)
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(result.get("surface", ""), end="")
    return 0


_FUTURE_USAGE = (
    "future needs status | list | refresh | next | promote <FG-####> | "
    "refine <FG-####> [--slice TEXT --evidence PATH[,PATH]] | "
    "add <title> [--body TEXT] [--priority P0-P3] [--evidence PATH[,PATH]]"
)
_FUTURE_READ_ONLY = frozenset({"status", "list", "next"})


def _future(project_root: Path, args: list[str], as_json: bool, dry_run: bool) -> int:
    """FUTURE GATE: deferred authority candidates (T-1614 / FUTURE-GATE-01).

    `status`/`list`/`next` are read-only and never touch the filesystem beyond
    reading the index. `refresh`/`add`/`promote` are canonical mutations and
    take the read-only brake, so a read-only session can look at every gate in
    the project and promote none of them.
    """
    from saipen_engine import future_gate as _gates
    from saipen_engine.board import parse_board
    from saipen_engine.state import parse_state_or_error

    if not args or args[0] not in (
        "status", "list", "refresh", "next", "promote", "add", "refine", "reconcile"
    ):
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": _FUTURE_USAGE,
                "canonical_next_command": "saipen future status",
            },
            as_json,
        )
        return 2
    action, rest = args[0], args[1:]

    board_text = (project_root / ".saipen" / "BOARD.md").read_text(encoding="utf-8-sig")
    board = parse_board(board_text)
    if board["errors"]:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "BOARD is malformed; future gates are not projected over broken state: "
                + "; ".join(board["errors"][:3]),
            },
            as_json,
        )
        return 1
    tickets = board["tickets"]

    if action in ("status", "list", "next"):
        state, _state_error = parse_state_or_error(
            (project_root / ".saipen" / "STATE.md").read_text(encoding="utf-8-sig")
        )
        if action == "next":
            proj = _gates.projection(project_root, tickets)
            if not proj.get("eligible"):
                _emit(
                    {
                        "ok": True,
                        "code": "FUTURE_GATE_NONE",
                        "indexed": bool(proj.get("indexed")),
                        "counts": proj.get("counts") or {},
                        "detail": proj.get(
                            "detail",
                            "no eligible future gate; idle routing falls through to HUNT -> ADD",
                        ),
                        "canonical_next_command": "saipen future status",
                    },
                    as_json,
                )
                return 0
            gate_id = proj["eligible"][0]
            _emit(
                {
                    "ok": True,
                    "code": "FUTURE_GATE_NEXT",
                    "gate": proj.get("gate"),
                    "detail": proj.get("detail"),
                    "canonical_next_command": f"saipen future promote {gate_id}",
                },
                as_json,
            )
            return 0
        report = _gates.status(project_root, tickets)
        if action == "list":
            rows = [
                {
                    "id": g["id"],
                    "state": g["state"],
                    "title": g["title"],
                    "path": g.get("path"),
                    "declared_status": g.get("declared_status"),
                    "reasons": g.get("reasons") or g.get("problems") or [],
                }
                for g in report["gates"]
            ]
            _emit(
                {
                    "ok": True,
                    "code": "FUTURE_GATE_LIST",
                    "indexed": report["indexed"],
                    "gates": rows,
                    "detail": (
                        f"{len(rows)} gate(s); "
                        + ", ".join(
                            f"{n} {state}"
                            for state, n in sorted(report["counts"].items())
                            if n
                        )
                    ),
                },
                as_json,
            )
            return 0 if report["indexed"] else 1
        payload = {
            "ok": True,
            "code": "FUTURE_GATE_STATUS",
            "indexed": report["indexed"],
            "counts": report["counts"],
            "next": report.get("next"),
            "evaluated": report.get("evaluated") or [],
            "execution_intent": (state or {}).get("execution_intent"),
        }
        if report.get("corrupt"):
            payload["ok"] = False
            payload["detail"] = (
                f"future gate index is unreadable ({report['corrupt']}); "
                "an unreadable index is not an empty one"
            )
        _emit(payload, as_json)
        return 0 if payload["ok"] else 1

    if not dry_run and _negotiate_capability(project_root) == "read-only":
        return _capability_refusal(as_json)

    if action == "refresh":
        before = _gates.freshness(project_root)
        # T-1937: derive the closure FIRST and report what moved -- `refresh`
        # itself reconciles, so reporting AFTER it would always name nothing.
        # The rebuild then carries these closures forward because build_index
        # takes each gate's slices from the prior index.
        reconciled = _gates.reconcile_slice_closures(project_root, tickets)
        index, path = _gates.refresh(project_root)
        evaluated = _gates.evaluate(project_root, tickets)
        _emit(
            {
                "ok": True,
                "code": "FUTURE_GATE_REFRESHED",
                "index": path.name,
                "index_state_before": before["state"],
                "index_state_after": _gates.freshness(project_root)["state"],
                "corpus": index["corpus"],
                "counts": evaluated["counts"],
                "next": evaluated.get("next"),
                "slice_closures": reconciled.get("changes") or [],
            },
            as_json,
        )
        return 0

    if action == "reconcile":
        # T-1937: the canonical command that closes a promoted slice whose
        # ticket is DONE. Derived from BOARD truth only -- there is no argument
        # an operator or agent could use to declare a slice finished.
        reconciled = _gates.reconcile_slice_closures(project_root, tickets)
        evaluated = _gates.evaluate(project_root, tickets)
        _emit(
            {
                **reconciled,
                "counts": evaluated["counts"],
                "canonical_next_command": "saipen future status",
            },
            as_json,
        )
        return 0 if reconciled.get("ok") else 1

    if action == "refine":
        gate_id = rest[0].strip() if rest else ""
        slice_text = None
        evidence: tuple[str, ...] = ()
        index = 1
        while index < len(rest):
            token = rest[index]
            if token in ("--slice", "--evidence"):
                if index + 1 >= len(rest):
                    _emit(
                        {
                            "ok": False,
                            "code": "VALIDATION_FAILED",
                            "detail": f"{token} needs a value",
                        },
                        as_json,
                    )
                    return 2
                value = rest[index + 1]
                if token == "--slice":
                    slice_text = value
                else:
                    evidence = tuple(p.strip() for p in value.split(",") if p.strip())
                index += 2
                continue
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"future refine takes one FG-#### id; surplus: {token}",
                },
                as_json,
            )
            return 2
        if not gate_id:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "future refine needs an FG-#### id",
                    "canonical_next_command": "saipen future list",
                },
                as_json,
            )
            return 2
        try:
            outcome = _gates.refine(
                project_root,
                gate_id,
                board_tickets=tickets,
                slice_text=slice_text,
                evidence=evidence,
            )
        except (OSError, ValueError) as exc:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"future refine: {exc}",
                },
                as_json,
            )
            return 1
        recorded = _gates.status(project_root, tickets)
        _emit(
            {
                **outcome,
                "counts": recorded["counts"],
                "canonical_next_command": "saipen continue",
            },
            as_json,
        )
        return 0 if outcome.get("ok") else 1

    if action == "add":
        title = rest[0].strip() if rest else ""
        body = ""
        priority = "P2"
        evidence: tuple[str, ...] = ()
        i = 1
        while i < len(rest):
            token = rest[i]
            if token in ("--body", "--priority", "--evidence"):
                if i + 1 >= len(rest):
                    _emit(
                        {
                            "ok": False,
                            "code": "VALIDATION_FAILED",
                            "detail": f"{token} needs a value",
                        },
                        as_json,
                    )
                    return 2
                value = rest[i + 1]
                if token == "--body":
                    body = value
                elif token == "--priority":
                    priority = value
                else:
                    evidence = tuple(p.strip() for p in value.split(",") if p.strip())
                i += 2
                continue
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"future add takes one title; surplus: {token}",
                },
                as_json,
            )
            return 2
        if not title:
            _emit(
                {"ok": False, "code": "VALIDATION_FAILED", "detail": "future add needs a title"},
                as_json,
            )
            return 2
        try:
            written = _gates.add(project_root, title, body, priority=priority, evidence=evidence)
        except (OSError, ValueError) as exc:
            _emit(
                {"ok": False, "code": "VALIDATION_FAILED", "detail": f"future add: {exc}"},
                as_json,
            )
            return 1
        index, _path = _gates.refresh(project_root)
        recorded = _gates.status(project_root, tickets)
        gate_id = next(
            (
                g["id"]
                for g in index["gates"]
                if g.get("path") == written.relative_to(project_root).as_posix()
            ),
            None,
        )
        _emit(
            {
                "ok": True,
                "code": "FUTURE_GATE_RECORDED",
                "gate": gate_id,
                "path": written.relative_to(project_root).as_posix(),
                "counts": recorded["counts"],
                "detail": (
                    "deferred authority candidate recorded. It is not Work, not a rule source "
                    "and not implementation authority until `saipen future promote`."
                ),
            },
            as_json,
        )
        return 0

    # promote
    gate_id = rest[0].strip() if rest else ""
    surplus = rest[1:]
    if surplus:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": f"future promote takes one gate id; surplus: {' '.join(surplus)}",
            },
            as_json,
        )
        return 2
    if not gate_id:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "future promote needs an FG-#### id",
                "canonical_next_command": "saipen future next",
            },
            as_json,
        )
        return 2
    payload, rc = _execute_future_promotion(project_root, gate_id, dry_run, tickets=tickets)
    _emit(payload, as_json)
    return rc


def _execute_future_promotion(
    project_root: Path,
    gate_id: str,
    dry_run: bool,
    *,
    tickets: dict | None = None,
) -> tuple[dict, int]:
    """Promote ONE bounded slice of an ELIGIBLE gate into ordinary Work.

    ONE owner for both call sites -- the explicit `saipen future promote` and
    the `cc` chain -- so a gate cannot be promoted twice through two answers.

    The ONLY authority allowed to create a ticket is the ordinary Source/Work
    ingress. Promotion therefore routes through `entry.start_work`, which
    captures the receipt, dedupes an identical request, honours the seat and
    reuses the goal valve: a gate can never file Work around any of those.
    """
    from saipen_engine import future_gate as _gates
    from saipen_engine.entry import start_work

    try:
        plan = _gates.promote(project_root, gate_id, board_tickets=tickets)
    except ValueError as exc:
        return {"ok": False, "code": "VALIDATION_FAILED", "detail": f"future promote: {exc}"}, 1
    if not plan["ok"]:
        return plan, 1
    if dry_run:
        return {**plan, "future_gate": gate_id, "dry_run": True}, 0
    started = start_work(
        project_root,
        _agent_for(project_root),
        actor_source="cli",
        text=plan["request_text"],
        priority=plan.get("priority") or "P1",
        verify=(
            f"future gate {gate_id} slice implemented and verified; the Work record names "
            f"{gate_id} and the gate index records the slice closure"
        ),
    )
    if not started.get("ok"):
        return {
            **started,
            "code": started.get("code") or "FUTURE_GATE_PROMOTION_REFUSED",
            "future_gate": gate_id,
        }, 1
    ticket = str(started.get("ticket") or "")
    record = _gates.record_slice(project_root, gate_id, ticket=ticket, digest=plan.get("digest"))
    return (
        {
            **started,
            "code": "FUTURE_GATE_PROMOTED",
            "future_gate": gate_id,
            "slice": plan["slice"],
            "gate_record": record,
            "detail": (
                f"{gate_id} promoted as {ticket} for ONE bounded slice; the residual stays "
                "deferred and the gate closes only when every slice is resolved"
            ),
        },
        0,
    )


def _knowledge(project_root: Path, args: list[str], as_json: bool, dry_run: bool) -> int:
    """Optional structured KNOWLEDGE cards and their deletable projection."""
    from saipen_engine.knowledge import retrieve, validate_knowledge, write_index

    if not args or args[0] not in ("status", "index", "retrieve"):
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "knowledge needs status | index | retrieve <objective>",
            },
            as_json,
        )
        return 2
    action, rest = args[0], args[1:]
    if action in ("status", "index") and rest:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": f"knowledge {action} accepts no arguments; surplus: {' '.join(rest)}",
            },
            as_json,
        )
        return 2
    if action == "retrieve" and not " ".join(rest).strip():
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "knowledge retrieve needs an objective",
            },
            as_json,
        )
        return 2
    if action == "status":
        status = validate_knowledge(project_root)
        payload = {"ok": not status["errors"], "code": "KNOWLEDGE_STATUS", **status}
        _emit(payload, as_json)
        return 0 if payload["ok"] else 1
    if action == "retrieve":
        result = retrieve(project_root, " ".join(rest))
        payload = {
            "ok": not result.get("error"),
            "code": "VALIDATION_FAILED" if result.get("error") else "KNOWLEDGE_RETRIEVED",
            "objective": " ".join(rest),
            **result,
        }
        _emit(payload, as_json)
        return 0 if payload["ok"] else 1
    if not dry_run and _negotiate_capability(project_root) == "read-only":
        return _capability_refusal(as_json)
    _ho = _ensure_handover(project_root, as_json, dry_run)
    if _ho is not None:
        return _ho
    payload = write_index(project_root, dry_run=dry_run)
    _emit(payload, as_json)
    return 0 if payload.get("ok") else 1


def _attempt(project_root: Path, args: list[str], as_json: bool, dry_run: bool) -> int:
    """saipen attempt open|close (T-1148, journaled Work/Attempt lifecycle)."""
    from saipen_engine.attempt import RESULTS, RESULT_STOP_MATRIX, STOP_REASONS

    if not args or args[0] not in ("open", "close"):
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "attempt needs an action: open | close <RESULT> <STOP> "
                "[--evidence E-1,E-2] [--unknown 'text']",
            },
            as_json,
        )
        return 2
    action = args[0]
    rest = args[1:]
    result = stop = None
    evidence: list[str] = []
    unknown: str | None = None
    if action == "close":
        positional: list[str] = []
        i = 0
        while i < len(rest):
            arg = rest[i]
            if arg == "--evidence":
                if i + 1 >= len(rest):
                    _emit(
                        {
                            "ok": False,
                            "code": "VALIDATION_FAILED",
                            "detail": "dangling --evidence option",
                        },
                        as_json,
                    )
                    return 2
                evidence = [e.strip() for e in rest[i + 1].split(",") if e.strip()]
                i += 2
            elif arg == "--unknown":
                if i + 1 >= len(rest):
                    _emit(
                        {
                            "ok": False,
                            "code": "VALIDATION_FAILED",
                            "detail": "dangling --unknown option",
                        },
                        as_json,
                    )
                    return 2
                unknown = rest[i + 1]
                i += 2
            elif arg.startswith("--"):
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": f"unknown option {arg}",
                    },
                    as_json,
                )
                return 2
            else:
                positional.append(arg)
                i += 1
        if len(positional) != 2:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "attempt close takes exactly <RESULT> <STOP> "
                    f"(surplus/missing: {' '.join(positional)})",
                },
                as_json,
            )
            return 2
        result, stop = positional
    elif rest:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": f"attempt open accepts no arguments; surplus: {' '.join(rest)}",
                "canonical_next_command": "saipen attempt open",
            },
            as_json,
        )
        return 2

    # Fail fast on the closed vocabularies BEFORE any capability/mutation work,
    # so a typo'd result never burns an op_id or a DEC.
    if action == "close":
        if result not in RESULTS:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"result {result!r} outside the closed vocabulary "
                    f"{'|'.join(RESULTS)}",
                },
                as_json,
            )
            return 2
        if stop not in STOP_REASONS:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"stop reason {stop!r} outside the closed vocabulary "
                    f"{'|'.join(STOP_REASONS)}",
                },
                as_json,
            )
            return 2
        if stop not in RESULT_STOP_MATRIX[result]:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"result {result} cannot pair with stop {stop}; "
                    f"allowed stops: {'|'.join(RESULT_STOP_MATRIX[result])}",
                },
                as_json,
            )
            return 2

    if not dry_run and _negotiate_capability(project_root) == "read-only":
        return _capability_refusal(as_json)
    _ho = _ensure_handover(project_root, as_json, dry_run)
    if _ho is not None:
        return _ho
    from saipen_engine.operations import attempt_lifecycle

    out = attempt_lifecycle(
        project_root,
        _agent_for(project_root),
        action,
        result=result,
        stop=stop,
        evidence=evidence or None,
        unknown=unknown,
        dry_run=dry_run,
    )
    payload = out.to_dict() if hasattr(out, "to_dict") else dict(out)
    _emit(payload, as_json)
    return 0 if payload.get("ok") else 1


def _outbox_check(project_root: Path, args: list[str], as_json: bool) -> int:
    """`saipen outbox check <role>` -- the write-time OUTBOX bar (T-351).

    A role appends its package by editing `kitchen/OUTBOX.md`, and the only
    strict parse over that file ran at CONSUMPTION, under
    `--gate collect:<role>`. A role nobody collected therefore kept whatever it
    wrote: measured, one OUTBOX written in a single session carried five
    closed-grammar violations and the project still reported conformant, because
    T-568 makes producer findings WARN under `core` on purpose.

    This verb is the same bar the collect gate applies, resolved through the
    same one-path resolver, exposed where the writer can run it. A non-zero exit
    means the package is REFUSED: fix it before leaving the role. READ-ONLY --
    it opens one file and has no write path, so it cannot turn a violation into
    compliance on its own, which is what keeps it a check rather than a repair.
    """
    from saipen_engine.subs import ROLE_REGISTRY, validate_outbox_file

    positional = [a for a in args if a != "--json"]
    if positional[:1] != ["check"] or len(positional) != 2:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "usage: saipen outbox check <role>",
                "roles": sorted(ROLE_REGISTRY),
            },
            as_json,
        )
        return 2
    role = positional[1]
    if role not in ROLE_REGISTRY:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": f"unknown role {role!r}",
                "roles": sorted(ROLE_REGISTRY),
            },
            as_json,
        )
        return 2
    errors = validate_outbox_file(project_root, role)
    if errors:
        _emit(
            {
                "ok": False,
                "code": "OUTBOX_INVALID",
                "role": role,
                "error_count": len(errors),
                "errors": errors,
                "detail": (
                    f"{role} OUTBOX has {len(errors)} closed-grammar violation(s); "
                    f"the package is refused (PROTOCOL.md section 2). Fix them "
                    f"before leaving the role -- run this again until it exits 0."
                ),
            },
            as_json,
        )
        return 1
    _emit(
        {
            "ok": True,
            "code": "OUTBOX_VALID",
            "role": role,
            "detail": f"{role} OUTBOX parses clean under the closed grammar",
        },
        as_json,
    )
    return 0


def _acceptance(project_root: Path, args: list[str], as_json: bool) -> int:
    """`saipen acceptance <T-###>` -- what was promised, what proves it.

    READ-ONLY by construction, not by discipline: it opens BOARD and LOG, and
    there is no write path in this function or in the module it calls. The
    projection rebuilds on every run, so it holds no state that could go stale
    on its own, and it creates no authority -- a criterion reported SATISFIED
    is a statement about the evidence found, never a gate anything passes.
    """
    from saipen_engine.acceptance import reconcile, render
    from saipen_engine.acceptance_contract import resolve
    from saipen_engine.board import parse_board
    from saipen_engine.log import parse_log_line

    positional = [a for a in args if a != "--json"]
    if len(positional) != 1 or not re.fullmatch(r"T-\d+", positional[0]):
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "usage: saipen acceptance <T-###>",
            },
            as_json,
        )
        return 2
    ticket_id = positional[0]

    saipen_dir = project_root / ".saipen"
    board_path = saipen_dir / "BOARD.md"
    if not board_path.is_file():
        _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": "BOARD.md missing"}, as_json)
        return 2

    board = parse_board(board_path.read_text(encoding="utf-8-sig", errors="replace"))
    ticket = board.get("tickets", {}).get(ticket_id)
    if ticket is None:
        _emit(
            {
                "ok": False,
                "code": "TICKET_NOT_FOUND",
                "detail": f"{ticket_id} is not on the board",
                "ticket": ticket_id,
            },
            as_json,
        )
        return 2

    events = []
    segments = (
        sorted((saipen_dir / "logs").glob("LOG-*.md")) if (saipen_dir / "logs").is_dir() else []
    )
    for path in [*segments, saipen_dir / "LOG.md"]:
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            parsed = parse_log_line(line)
            if parsed is not None:
                events.append(parsed)

    try:
        contract = resolve(project_root, ticket_id, ticket.get("fields", {}).get("verify", ""))
        projection = reconcile(ticket_id, contract, events)
    except (ValueError, OSError, TypeError, KeyError) as exc:
        _emit({"ok": False, "code": "VALIDATION_FAILED", "ticket": ticket_id,
               "detail": str(exc)}, as_json)
        return 1
    if as_json:
        _emit({"ok": True, "code": "ACCEPTANCE", **projection}, as_json)
    else:
        print(render(projection))
    return 0


_GPU_USAGE = (
    "saipen gpu [status|on|off|index [--budget SECONDS]|recall <text> [--k N]|triage] [--json]"
)


_LOCK_USAGE = "saipen lock [status] [--json]"


def _lock_command(project_root: Path, args: list[str], as_json: bool) -> int:
    """saipen lock: the read-only holder answer for the project writer lock.

    T-1827 (SRC-282:R002/R010): an exhausted acquisition refuses WRITER_BUSY
    and names the recorded holder only when its sidecar is readable, so the
    diagnostic that reads the same record is part of the refusal's remedy.
    This probe never holds the canonical lock, never creates it, and never
    deletes it -- the OS lock dies with its holder, and the file is permanent.
    """
    from saipen_engine.lock import lock_status

    args = [a for a in args if a != "--json"]
    if args and args != ["status"]:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": f"lock takes only `status`; surplus: {' '.join(args)}",
                "canonical_next_command": _LOCK_USAGE,
            },
            as_json,
        )
        return 2
    payload = lock_status(project_root)
    # The holder answer is only half a stall diagnosis: a writer can also be
    # waiting on an unsettled journal. Both facts are read-only and bound to
    # the SAME project root, so they travel in one answer.
    try:
        from saipen_engine.journal import scan_pending

        pending, conflicts = scan_pending(project_root)
    except (OSError, ValueError):
        pending, conflicts = [], []
    corrupt = [op for op in pending if isinstance(op, dict) and op.get("corrupt")]
    payload["recovery"] = {
        "pending_operations": len(pending),
        "conflict_operations": len(conflicts),
        "corrupt_receipts": len(corrupt),
        "settlement": "clean" if not pending and not conflicts else "needs_recovery",
    }
    if as_json:
        _emit(payload, as_json)
        return 0
    print(f"code: {payload['code']}")
    print(f"lock: {payload['state']} ({payload['path']})")
    print(
        "project: {}  mode: {}  retry_safe: {}".format(
            payload.get("project_root"),
            payload.get("mode"),
            payload.get("retry_safe"),
        )
    )
    if payload.get("detail"):
        print(payload["detail"])
    if payload.get("held_for_seconds") is not None:
        print(f"held_for_seconds: {payload['held_for_seconds']}")
    holder = payload.get("holder") or payload.get("last_holder")
    if isinstance(holder, dict):
        print(
            "holder: pid {}  alive: {}  acquired_at: {}  started_at: {}  reused: {}  command: {}".format(
                holder.get("pid"),
                holder.get("alive"),
                holder.get("acquired_at") or "unknown",
                holder.get("process_started_at") or "unknown",
                bool(holder.get("reused")),
                holder.get("command") or "unknown",
            )
        )
    waiting = payload.get("waiting") or []
    print(f"waiting ({payload.get('waiting_scope')}): {len(waiting)}")
    recovery = payload.get("recovery") or {}
    print(
        "recovery: {}  pending: {}  conflicts: {}  corrupt: {}".format(
            recovery.get("settlement"),
            recovery.get("pending_operations"),
            recovery.get("conflict_operations"),
            recovery.get("corrupt_receipts"),
        )
    )
    return 0


def _gpu(project_root: Path, args: list[str], as_json: bool) -> int:
    """saipen gpu: the idle-GPU recall lane (SAIGPU). Default OFF; advisory only.

    Every write is under .saipen/cache/gpu/ -- a git-ignored runtime cache, never
    canonical state -- which is why the verb is DIAGNOSTIC.
    """
    from saipen_engine import gpu as _gpu_lane

    args = [a for a in args if a != "--json"]
    action = args[0] if args else "status"
    rest = args[1:]

    def refuse(detail: str) -> int:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": detail,
                "canonical_next_command": _GPU_USAGE,
            },
            as_json,
        )
        return 2

    if action == "status" and not rest:
        _gpu_out(_gpu_lane.status(project_root), as_json)
        return 0
    if action in ("on", "off") and not rest:
        config = _gpu_lane.set_enabled(project_root, action == "on")
        payload = _gpu_lane.status(project_root)
        payload.update({"code": "GPU_SWITCH", "config": config})
        if action == "on" and payload["hardware"] != _gpu_lane.READY:
            payload["note"] = (
                f"switch is ON; the lane waits until the hardware answers READY "
                f"(now {payload['hardware']})"
            )
        _gpu_out(payload, as_json)
        return 0
    if action == "index":
        budget = 300.0
        if rest[:1] == ["--budget"] and len(rest) == 2:
            try:
                budget = float(rest[1])
            except ValueError:
                return refuse(f"--budget needs seconds, got {rest[1]!r}")
        elif rest:
            return refuse(f"gpu index: unknown argument(s) {' '.join(rest)}")
        verdict = _gpu_lane.gate(project_root)
        if not verdict["ok"]:
            _emit(
                {
                    "ok": False,
                    "code": "GPU_LANE_UNAVAILABLE",
                    "reason": verdict["reason"],
                    "detail": f"the GPU lane is not usable now: {verdict['reason']}",
                    "canonical_next_command": "saipen gpu status",
                },
                as_json,
            )
            return 1
        result = _gpu_lane.refresh_index(project_root, budget_s=budget)
        _gpu_out({**result, "ok": True, "complete": result["ok"]}, as_json)
        return 0
    if action == "triage" and not rest:
        result = _gpu_lane.triage(project_root)
        if result.get("stop") == _gpu_lane.DISABLED:
            _emit(
                {
                    "ok": False,
                    "code": "GPU_LANE_UNAVAILABLE",
                    "reason": _gpu_lane.DISABLED,
                    "detail": "the GPU lane is not usable now: DISABLED",
                    "canonical_next_command": "saipen gpu on",
                },
                as_json,
            )
            return 1
        _gpu_out({**result, "ok": True, "complete": result["ok"]}, as_json)
        return 0
    if action == "recall":
        k = 5
        if "--k" in rest:
            at = rest.index("--k")
            try:
                k = int(rest[at + 1])
            except (IndexError, ValueError):
                return refuse("--k needs a whole number")
            rest = rest[:at] + rest[at + 2 :]
        text = " ".join(rest).strip()
        if not text:
            return refuse("gpu recall needs <text>")
        answer = _gpu_lane.recall(project_root, text, k=k)
        if not answer["ok"]:
            _emit(
                {
                    **answer,
                    "detail": f"no recall: {answer['reason']}",
                    # T-1482: the route out depends on why there is no answer.
                    "canonical_next_command": {
                        _gpu_lane.DISABLED: "saipen gpu on",
                        "EMPTY_INDEX": "saipen gpu index",
                        "INDEX_MODEL_MISMATCH": "saipen gpu index",
                    }.get(answer["reason"], "saipen gpu status"),
                },
                as_json,
            )
            return 1
        _gpu_out(answer, as_json)
        return 0
    if action == "librarian":
        return _librarian(project_root, rest, as_json)
    return refuse(f"gpu: unknown action {' '.join(args)!r}")


def _gpu_out(payload: dict, as_json: bool) -> None:
    """The gpu verb's own compact human rendering; --json is the full payload."""
    if as_json:
        _emit(payload, as_json)
        return
    print(f"code: {payload.get('code')}")
    if "enabled" in payload:
        print(f"switch: {'ON' if payload['enabled'] else 'OFF'} ({payload.get('switch')})")
        print(f"lane: {payload.get('lane')}  hardware: {payload.get('hardware')}")
        card = payload.get("gpu") or {}
        if card:
            print(
                f"gpu: {card.get('name')}  busy {card.get('utilization_percent')}%  "
                f"free {card.get('memory_free_mib')}/{card.get('memory_total_mib')} MiB"
            )
        backend = payload.get("backend") or {}
        if backend:
            state = "up" if backend.get("up") else "down"
            print(f"backend: {state}  model: {payload.get('embed_model')}")
        index = payload.get("index") or {}
        print(
            f"index: {index.get('items', 0)} items {index.get('by_kind') or {}}  "
            f"updated {index.get('updated_at')}"
        )
        if payload.get("note"):
            print(f"note: {payload['note']}")
    for key in (
        "stop",
        "embedded",
        "pending",
        "indexed",
        "seconds",
        "file",
        "groups",
        "annotated",
        "covered_ids",
    ):
        if key in payload:
            print(f"{key}: {payload[key]}")
    for hit in payload.get("hits") or []:
        print(f"{hit['score']:.3f}  {hit['kind']:<11} {hit['ref']}  {hit['preview'][:100]}")
    if payload.get("advisory"):
        print(payload["advisory"])


def _gpu_echo_advisory(project_root: Path, text: str, new_ticket: str) -> None:
    """ADVISORY on stderr: existing Work that nearly echoes the new ticket.

    Silent unless the GPU lane is ON and indexed; never changes the result,
    the exit code or stdout.
    """
    try:
        from saipen_engine import gpu as _gpu_lane

        hits = _gpu_lane.echo_advisory(project_root, text, exclude=new_ticket or None)
    except Exception:
        return
    for hit in hits:
        print(
            f"{_gpu_lane.ADVISORY}: {new_ticket or 'the new Work'} may echo "
            f"{hit['ref']} (similarity {hit['score']}); if so, supersede one of them",
            file=sys.stderr,
        )


def _librarian(project_root: Path, args: list[str], as_json: bool) -> int:
    """saipen librarian: semantic advisory query over local knowledge index (SRC-256)."""
    from saipen_engine import sailearn_consumer as _sc

    args = [a for a in args if a != "--json"]
    action = args[0] if args else "status"
    rest = args[1:]

    if action == "status" and not rest:
        stat = _sc.status()
        if as_json:
            _emit(stat, as_json)
        else:
            print("code: LIBRARIAN_STATUS")
            print(f"available: {stat.get('available')}")
            print(f"reason: {stat.get('reason')}")
            if stat.get("home"):
                print(f"home: {stat['home']}")
            if stat.get("index"):
                print(f"index: {stat['index']} ({stat.get('index_size_bytes', 0)} bytes)")
            if stat.get("advisory"):
                print(f"advisory: {stat['advisory']}")
        return 0

    if action in ("query", "incidents"):
        limit = 3
        if "--limit" in rest:
            at = rest.index("--limit")
            try:
                limit = int(rest[at + 1])
            except (IndexError, ValueError):
                _emit(
                    {"ok": False, "code": "VALIDATION_FAILED",
                     "detail": "--limit needs an integer"},
                    as_json,
                )
                return 2
            rest = rest[:at] + rest[at + 2 :]
        text = " ".join(rest).strip()
        if not text:
            _emit(
                {"ok": False, "code": "VALIDATION_FAILED",
                 "detail": f"librarian {action} needs <text>"},
                as_json,
            )
            return 2
        res = _sc.query(text, limit=limit, cross_project=(action == "incidents"))
        if as_json:
            _emit(res, as_json)
        else:
            formatted = _sc.format_advisory(res)
            if formatted:
                print(formatted)
            else:
                print(f"No results for {text!r} ({res.get('reason')})")
        return 0

    _emit(
        {
            "ok": False,
            "code": "VALIDATION_FAILED",
            "detail": f"unknown librarian action {action!r}; use status|query|incidents",
            "canonical_next_command": "saipen librarian status",
        },
        as_json,
    )
    return 2


def _admission(project_root: Path, args: list[str], as_json: bool) -> int:
    """T-1797 / SRC-257: Admission Auto-Doctor admin and diagnostic surface."""
    from saipen_engine import admission_doctor
    from saipen_engine.board import parse_board
    from saipen_engine.state import parse_state

    subcmd = args[0] if args else "doctor"
    if subcmd in ("doctor", "status"):
        target_tid = args[1] if len(args) > 1 and not args[1].startswith("-") else None
        board_file = project_root / ".saipen" / "BOARD.md"
        state_file = project_root / ".saipen" / "STATE.md"
        board = (
            parse_board(board_file.read_text(encoding="utf-8"))
            if board_file.exists() else {"tickets": {}}
        )
        state = parse_state(state_file.read_text(encoding="utf-8")) if state_file.exists() else {}

        if target_tid:
            ticket = board["tickets"].get(target_tid)
            if not ticket:
                _emit(
                    {"ok": False, "code": "TICKET_NOT_FOUND",
                     "detail": f"Ticket {target_tid} not found on BOARD"},
                    as_json,
                )
                return 1
            report = admission_doctor.classify_blocked_ticket(ticket, board["tickets"], state)
            _emit({"ok": True, "code": "ADMISSION_DOCTOR_TICKET", **report}, as_json)
            return 0
        else:
            blocked_reports = {}
            for tid, ticket in board["tickets"].items():
                if ticket.get("section") == "## BLOCKED" or ticket.get("blocker") or (
                    ticket.get("section") == "## TODO" and ticket.get("needs")
                ):
                    rep = admission_doctor.classify_blocked_ticket(ticket, board["tickets"], state)
                    blocked_reports[tid] = rep
            _emit({
                "ok": True,
                "code": "ADMISSION_DOCTOR_STATUS",
                "blocked_tickets_count": len(blocked_reports),
                "reports": blocked_reports,
            }, as_json)
            return 0
    elif subcmd == "saituls":
        report = admission_doctor.evaluate_live_case_saituls()
        _emit(report, as_json)
        return 0 if report.get("ok") else 1
    elif subcmd == "src078":
        report = admission_doctor.evaluate_src078_traceability()
        _emit(report, as_json)
        return 0 if report.get("ok") else 1

    _emit({
        "ok": False,
        "code": "VALIDATION_FAILED",
        "detail": f"unknown admission subcommand: {subcmd}; "
        "use: doctor [T-###] | status | saituls | src078",
    }, as_json)
    return 2


def _autonomy_recall(project_root: Path, args: list[str], as_json: bool) -> int:
    """saipen autonomy recall (T-1446): AUTO_RECALL + the turn-entry decision.

    Read-only. The host passes what only the host knows -- host, session,
    provider, model, the previous incarnation and the latest user message
    identity -- as ONE JSON carrier (``--carrier-json`` or, for shells that
    cannot carry it, ``--carrier-hex``). ``--directive`` adds the bounded text
    a host puts in front of every model request.
    """
    from saipen_engine.cold_recovery import auto_recall, render_directive

    carrier: dict = {}
    directive = False
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--json":
            index += 1
            continue
        if token == "--directive":
            directive = True
            index += 1
            continue
        if token in ("--carrier-json", "--carrier-hex") and index + 1 < len(args):
            raw = args[index + 1]
            try:
                text = bytes.fromhex(raw).decode("utf-8") if token == "--carrier-hex" else raw
                parsed = json.loads(text)
            except (ValueError, UnicodeDecodeError) as exc:
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": f"{token} is not one JSON object: {exc}",
                    },
                    as_json,
                )
                return 2
            if not isinstance(parsed, dict):
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": f"{token} must be an object",
                    },
                    as_json,
                )
                return 2
            carrier = parsed
            index += 2
            continue
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": f"autonomy recall: unknown argument {token!r}",
                "canonical_next_command": "saipen autonomy recall --json",
            },
            as_json,
        )
        return 2
    recall = auto_recall(project_root, carrier)
    payload = {"ok": True, "code": "AUTO_RECALL", **recall}
    if directive:
        payload["directive"] = render_directive(recall)
    if as_json:
        _emit(payload, as_json)
    else:
        print(render_directive(recall))
    return 0


def _brief(project_root: Path, as_json: bool) -> int:
    """saipen brief (T-1148): derived cold-handoff projection. Read-only."""
    from saipen_engine.context import brief_projection
    from saipen_engine.log import HistoryOwnershipError

    try:
        result = brief_projection(project_root)
    except (HistoryOwnershipError, OSError) as exc:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": f"history-ownership: {type(exc).__name__}: {exc}",
            },
            as_json,
        )
        return 1
    if not result.ok:
        _emit(result.to_dict(), as_json)
        return 1
    if as_json:
        _emit(result.get("json"), as_json)
    else:
        print(result.get("surface", ""), end="")
    return 0


def _mail_deliver(project_root: Path, args: list[str], as_json: bool, dry_run: bool) -> int:
    """`saipen mail deliver <message_id>`: the pending-directive transport leg.

    The pending envelope owns the exact bytes, project lineage and Work. This
    command only completes that existing delivery; ``--to`` names the current
    path of an already-bound project (relocation) and ``--workspace`` names
    the mailbox carrier when the caller has no bound environment.
    """
    from saipen_engine import mailbox

    message_id = None
    to_path = None
    workspace = None
    surplus: list[str] = []
    items = list(args)
    index = 0
    while index < len(items):
        item = items[index]
        if item in ("--to", "--workspace") and index + 1 < len(items):
            if item == "--to":
                to_path = items[index + 1]
            else:
                workspace = items[index + 1]
            index += 2
        elif item.startswith("--to=") and len(item) > len("--to="):
            to_path = item[len("--to=") :]
            index += 1
        elif item.startswith("--workspace=") and len(item) > len("--workspace="):
            workspace = item[len("--workspace=") :]
            index += 1
        elif message_id is None and not item.startswith("-"):
            message_id = item
            index += 1
        else:
            surplus.append(item)
            index += 1
    usage = "mail deliver needs <message_id> [--to PATH] [--workspace PATH]"
    if message_id is None or surplus:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": usage + (f"; surplus: {' '.join(surplus)}" if surplus else ""),
            },
            as_json,
        )
        return 2
    if workspace is not None and not workspace.strip():
        _emit(
            {"ok": False, "code": "VALIDATION_FAILED", "detail": "--workspace needs a path"},
            as_json,
        )
        return 2
    binding = None if workspace else mailbox.bound_workspace(project_root=project_root)
    carrier = Path(workspace) if workspace else (binding[0] if binding else None)
    if carrier is None:
        _emit(
            {
                "ok": False,
                "code": "MAILBOX_NOT_CONFIGURED",
                "detail": "no mailbox is bound; run saipen mail init",
                "canonical_next_command": "saipen mail init",
            },
            as_json,
        )
        return 1
    if not dry_run and _negotiate_capability(project_root) == "read-only":
        return _capability_refusal(as_json)
    if dry_run:
        _emit(
            {
                "ok": True,
                "code": "MAIL_DELIVER_PLANNED",
                "message_id": message_id,
                "workspace": str(carrier),
                "to": to_path,
                "detail": "nothing delivered; --dry-run",
            },
            as_json,
        )
        return 0
    result = mailbox.deliver_pending(carrier, message_id, project_root=to_path)
    _emit(result, as_json)
    return 0 if result.get("ok") else 1


def _mail(project_root: Path, args: list[str], as_json: bool, dry_run: bool) -> int:
    """`saipen mail`: the per-user SAIMAIL mailbox binding (SRC-136, T-1557).

    `saipen mail` answers where this seat's internal letters live and whether
    the binding is live; `saipen mail init` provisions the per-user default
    mailbox through `saimail-local saipen init` and is the one canonical way
    a new user becomes reachable. Internal letters only -- electronic mail is
    not part of this surface.
    """
    from saipen_engine import mailbox

    import shutil

    options = [item for item in args if item != "--json"]
    if not options:
        binding = mailbox.bound_workspace(project_root=project_root)
        default = mailbox.default_workspace()
        payload = {
            "ok": True,
            "code": "MAIL_STATUS",
            "bound": binding is not None,
            "source": binding[1] if binding else "none",
            "workspace": str(binding[0]) if binding else (str(default) if default else None),
            "default_initialized": mailbox.is_initialized(default),
            "executable": shutil.which(mailbox.EXECUTABLE) is not None,
            "detail": ("internal letters only; electronic mail is not provided"),
        }
        if binding is None:
            payload["canonical_next_command"] = "saipen mail init"
        _emit(payload, as_json)
        return 0
    if options[0] == "deliver":
        return _mail_deliver(project_root, options[1:], as_json, dry_run)
    if options[0] != "init":
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": f"mail takes no subcommand {options[0]!r}; only init",
            },
            as_json,
        )
        return 2
    workspace = None
    surplus: list[str] = []
    items = options[1:]
    index = 0
    while index < len(items):
        item = items[index]
        if item == "--workspace" and index + 1 < len(items):
            workspace = items[index + 1]
            index += 2
        elif item.startswith("--workspace=") and len(item) > len("--workspace="):
            workspace = item[len("--workspace=") :]
            index += 1
        else:
            surplus.append(item)
            index += 1
    if surplus:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": f"mail init accepts only --workspace; surplus: {' '.join(surplus)}",
            },
            as_json,
        )
        return 2
    if workspace is not None and not workspace.strip():
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "--workspace needs a path",
            },
            as_json,
        )
        return 2
    if not dry_run and _negotiate_capability(project_root) == "read-only":
        return _capability_refusal(as_json)
    saipen_home = mailbox.project_saipen_home(project_root)
    if dry_run:
        bound = mailbox.bound_workspace(project_root=project_root)
        if workspace is None and bound is not None:
            _emit(
                {
                    "ok": True,
                    "code": "MAIL_INIT_ALREADY_BOUND",
                    "workspace": str(bound[0]),
                    "source": bound[1],
                    "detail": "nothing written; an initialized mailbox is already bound",
                },
                as_json,
            )
            return 0
        planned = (
            workspace
            or mailbox.durable_workspace(saipen_home)
            or mailbox.default_workspace()
            or "<no per-user home>"
        )
        _emit(
            {
                "ok": True,
                "code": "MAIL_INIT_PLANNED",
                "workspace": str(planned),
                "detail": "nothing written; --dry-run",
            },
            as_json,
        )
        return 0
    prior = mailbox.bound_workspace(project_root=project_root)
    result = mailbox.provision(
        project_root, _agent_for(project_root), workspace=workspace, saipen_home=saipen_home
    )
    after = mailbox.bound_workspace(project_root=project_root)
    if prior and after and prior[0] != after[0]:
        # A durable owner replaced a machine-local binding: copy unique pending
        # directives forward, never overwrite, never delete the source copy.
        result["pending_migration"] = mailbox.migrate_pending(prior[0], after[0])
    result["canonical_next_command"] = "saipen status"
    _emit(result, as_json)
    return 0 if result["ok"] else 1


def _userperson_scope(args: list[str]) -> tuple[str, list[str], str | None]:
    """Extract one USERPERSON scope regardless of flag position."""
    flags = [item for item in args if item in ("--project", "--global", "--effective")]
    unique = set(flags)
    if len(flags) != len(unique) or len(unique) > 1:
        return "", args, "choose exactly one of --project, --global, or --effective"
    scope = flags[0][2:] if flags else "project"
    return scope, [item for item in args if item not in unique], None


def _userperson(project_root: Path | None, args: list[str], as_json: bool, dry_run: bool) -> int:
    """USERPERSON project/global/effective management."""
    if not args:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "userperson needs an action: show|add|remove|reset",
            },
            as_json,
        )
        return 2
    from userperson import (
        UserpersonError,
        effective_profile,
        load_global_profile,
        load_project_profile,
        merge_profile,
        mutate_global_profile,
        profile_fingerprint,
        remove_preference,
        render_profile,
        reset_profile,
        write_profile,
    )

    action = args[0]
    scope, clean_args, scope_error = _userperson_scope(args[1:])
    if scope_error:
        _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": scope_error}, as_json)
        return 2
    args = [action, *clean_args]
    if scope == "effective" and action != "show":
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "--effective is read-only and valid only with userperson show",
            },
            as_json,
        )
        return 2
    if scope in ("project", "effective") and project_root is None:
        _emit(
            {
                "ok": False,
                "code": "NOT_SAIPEN_PROJECT",
                "detail": f"userperson --{scope} requires a bound SAIPEN project",
            },
            as_json,
        )
        return 3

    try:
        if scope == "effective":
            if len(args) != 1:
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": "userperson show --effective accepts no other arguments",
                    },
                    as_json,
                )
                return 2
            effective = effective_profile(project_root)
            payload = {
                "ok": True,
                "code": "SHOW",
                "scope": "effective",
                "active": effective["active"],
                "global": effective["global"],
                "project": effective["project"],
                "effective_fingerprint": effective["effective_fingerprint"],
                "preferences": effective["preferences"],
            }
            if as_json:
                _emit(payload, True)
            else:
                print("USERPERSON scope: effective")
                print(f"active: {str(effective['active']).lower()}")
                print(f"effective_fingerprint: {effective['effective_fingerprint']}")
                for preference in effective["preferences"]:
                    print(
                        f"- [{preference['category']}] {preference['text']} "
                        f"(source: {preference['source']})"
                    )
            return 0
        source = load_global_profile() if scope == "global" else load_project_profile(project_root)
    except UserpersonError as exc:
        _emit(
            {
                "ok": False,
                "code": exc.code,
                "scope": exc.scope,
                "detail": exc.detail,
            },
            as_json,
        )
        return 1
    current_text = source["text"]

    if action == "show":
        if len(args) > 1:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"userperson show accepts no arguments; surplus: {' '.join(args[1:])}",  # noqa: E501
                    "canonical_next_command": "saipen userperson show",
                },
                as_json,
            )
            return 2
        if as_json:
            _emit(
                {
                    "ok": True,
                    "code": "SHOW" if source["present"] else "EMPTY",
                    "scope": scope,
                    "present": source["present"],
                    "fingerprint": source["fingerprint"],
                    "preferences": source["preferences"],
                },
                as_json,
            )
        else:
            print(f"USERPERSON scope: {scope}")
            if current_text:
                from userperson import _redact_credentials

                print(_redact_credentials(current_text), end="")
        return 0

    if action == "reset":
        surplus = [a for a in args[1:] if a != "--confirm"]
        if surplus:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"userperson reset accepts only --confirm; surplus: {' '.join(surplus)}",  # noqa: E501
                },
                as_json,
            )
            return 2
        if not source["present"]:
            _emit(
                {"ok": False, "code": "TICKET_NOT_FOUND", "detail": "no profile to reset"}, as_json
            )
            return 1
        if "--confirm" not in args:
            _emit(
                {
                    "ok": False,
                    "code": "DESTRUCTIVE_CONFIRMATION_REQUIRED",
                    "detail": "userperson reset deletes the profile; pass --confirm to authorize",
                },
                as_json,
            )
            return 1
        if dry_run:
            _emit(
                {"ok": True, "code": "RESET", "scope": scope, "dry_run": True},
                as_json,
            )
            return 0
        if scope == "global":
            result = mutate_global_profile("reset")
            _emit(result, as_json)
            return 0 if result.get("ok") else 1
        if _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        _ho = _ensure_handover(project_root, as_json, dry_run)
        if _ho is not None:
            return _ho
        # CORE says reset DELETES the profile; absence is the canonical OFF
        # state. One journaled delete_file target (real before_hash, empty
        # after_hash) -- NO post-commit unlink, so a crash between COMMIT and
        # unlink can never leave a state recovery cannot complete (T-1003
        # operational integrity). Recovery COMMITTED always means absent.
        result = reset_profile(project_root, _agent_for(project_root))
        if result.get("ok"):
            result["code"] = "RESET"
            result["scope"] = "project"
        _emit(result, as_json)
        return 0 if result.get("ok") else 1
    if action in ("add", "remove"):
        if len(args) < 2:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"userperson {action} needs <text>",
                },
                as_json,
            )
            return 2
        category = "general"
        category_supplied = False
        clean_args = []
        idx = 0
        while idx < len(args):
            if args[idx] == "--category":
                if idx + 1 >= len(args) or args[idx + 1].startswith("--"):
                    _emit(
                        {
                            "ok": False,
                            "code": "VALIDATION_FAILED",
                            "detail": "--category needs a non-option value",
                        },
                        as_json,
                    )
                    return 2
                category = args[idx + 1]
                category_supplied = True
                idx += 2
            elif args[idx].startswith("--"):
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": f"unknown userperson option {args[idx]!r}",
                    },
                    as_json,
                )
                return 2
            else:
                clean_args.append(args[idx])
                idx += 1
        text = " ".join(clean_args[1:])
        from userperson import _redact_credentials

        text = _redact_credentials(text)
        if not text.strip():
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"userperson {action} needs non-empty text",
                },
                as_json,
            )
            return 2
        current = source["preferences"]
        if scope == "global" and action == "remove" and not source["present"]:
            _emit(
                {"ok": True, "code": "UNCHANGED", "scope": "global"},
                as_json,
            )
            return 0
        if action == "add":
            updated = merge_profile(current, [f"- [{category}] {text}"])
        else:
            updated, refusal = remove_preference(
                current, text, category if category_supplied else None
            )
            if refusal:
                _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": refusal}, as_json)
                return 1
        new_text = render_profile(updated)
        if new_text == current_text:
            _emit({"ok": True, "code": "UNCHANGED", "scope": scope}, as_json)
            return 0
        if dry_run:
            _emit(
                {
                    "ok": True,
                    "code": "PREFERENCE_PLAN",
                    "action": action,
                    "text": text,
                    "category": category if action == "add" else None,
                    "scope": scope,
                    "dry_run": True,
                },
                as_json,
            )
            return 0
        if scope == "global":
            result = mutate_global_profile(
                action,
                text=text,
                category=category if action == "add" or category_supplied else None,
            )
            _emit(result, as_json)
            return 0 if result.get("ok") else 1
        if _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        _ho = _ensure_handover(project_root, as_json, dry_run)
        if _ho is not None:
            return _ho
        result = write_profile(project_root, new_text, _agent_for(project_root))
        result["scope"] = "project"
        if result.get("ok"):
            result["fingerprint"] = profile_fingerprint(new_text)
        _emit(result, as_json)
        return 0 if result.get("ok") else 1
    _emit(
        {
            "ok": False,
            "code": "VALIDATION_FAILED",
            "detail": f"unknown userperson action {action!r}",
        },
        as_json,
    )
    return 2


#: T-1363: how much of a refusal's reason the human form prints. JSON stays the
#: authority and carries everything; the human form is the cheap interface a
#: model reads first, so it says why and what next, never a payload dump.
_HUMAN_REASON_CHARS = 300


def _human_refusal_lines(payload: dict) -> list[str]:
    """`reason:` / `next:` / `then:` for a refusal, when the payload has them.

    `REFUSE [CODE]` alone was the whole human answer, while the JSON beside it
    named the exact command that would clear the refusal. A model shown only
    the code grepped the installation and asked the user about "auth".
    """
    lines: list[str] = []
    detail = payload.get("detail") or payload.get("message")
    if isinstance(detail, str) and detail.strip():
        text = " ".join(detail.split())
        if len(text) > _HUMAN_REASON_CHARS:
            text = text[: _HUMAN_REASON_CHARS - 3].rstrip() + "..."
        lines.append(f"reason: {text}")
    # T-1412: a refusal that carries the authoritative conformance block must
    # name the status it is actually refusing on -- the human form is where a
    # model reads it first.
    conformance = payload.get("conformance_status")
    if isinstance(conformance, dict) and conformance.get("status"):
        lines.append(f"conformance: {conformance['status']}")
        receipt = conformance.get("receipt")
        bf = receipt.get("blocking_findings") if isinstance(receipt, dict) else None
        problems = bf.get("problems") if isinstance(bf, dict) else None
        if isinstance(problems, list) and problems:
            lines.append(f"blocking ({len(problems)}):")
            for item in problems[:3]:
                if isinstance(item, dict) and item.get("detail"):
                    lines.append(f"  - {item['detail']}")
            if len(problems) > 3:
                lines.append(f"  - ... and {len(problems) - 3} more")
    command = payload.get("canonical_next_command")
    if not command:
        # T-2279: the corrupt-evidence refusal names the one command that
        # works on corrupt evidence -- the read-only inspection.
        command = payload.get("inspect_command")
    if not command:
        decisions = [
            item.get("command")
            for item in payload.get("operator_decisions") or []
            if isinstance(item, dict) and item.get("command")
        ]
        command = decisions[0] if decisions else None
    if not command:
        next_action = payload.get("next_action")
        if isinstance(next_action, str) and next_action.startswith("saipen "):
            command = next_action
    if isinstance(command, str) and command.strip():
        suffix = " (operator decision)" if payload.get("operator_decision_available") else ""
        lines.append(f"next: {' '.join(command.split())}{suffix}")
    resume = payload.get("resume_command")
    if isinstance(resume, str) and resume.strip():
        lines.append(f"then: {resume}")
    evidence = payload.get("evidence")
    if isinstance(evidence, dict):
        # T-2279: `recover inspect` on corrupt evidence SHOWS the inventory
        # in the human form too -- the operator settles the receipt on these
        # facts, and a JSON-only evidence block hides them from exactly the
        # reader the fail-closed gate names.
        files = evidence.get("files") or []
        if files:
            listing = ", ".join(
                f"{item.get('name')} ({item.get('bytes')} bytes)" for item in files[:8]
            )
            lines.append(f"evidence: {listing}")
        manifest_error = evidence.get("manifest_error")
        if isinstance(manifest_error, str) and manifest_error.strip():
            lines.append(f"manifest: {manifest_error}")
        settlement = evidence.get("settlement")
        if isinstance(settlement, str) and settlement.strip():
            lines.append(f"settle: {settlement}")
    return lines


def _reverify_default_timeout() -> int:
    """T-1332: ONE owner for the default verification-command budget.

    The engine spends VALIDATOR_CAPTURE_TIMEOUT on the strict gate it captures
    before running an operator's own check, so a smaller default for that check
    truncated gates the operation had already budgeted for. Read from the engine
    rather than restated, so the two cannot drift apart again.
    """
    try:
        from saipen_engine.debt import VALIDATOR_CAPTURE_TIMEOUT

        return int(VALIDATOR_CAPTURE_TIMEOUT)
    except Exception:
        return 1800


def _operator_boundary_hint(root: Path) -> dict | None:
    """What to reply with when a lifecycle write left the project waiting.

    A host with no final-response gate has nothing between the model and the
    operator, and the wall of text is composed right after the last write. So
    that write names the one command whose output IS the checkpoint. Reads
    STATE only; never raises; None while there is runnable work.
    """
    try:
        state = parse_state((root / ".saipen" / "STATE.md").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not str(state.get("next_action") or "").startswith("WAIT:"):
        return None
    return {
        "command": f'saipen response digest --project-root "{root}" --reason final --json',
        "instruction": (
            "The project now waits for the operator. To end the turn, reply with the "
            "`text` of that command verbatim and nothing else: the detail is already in "
            "LOG, and a DETAILS line, when there is one, names where."
        ),
    }


def _emit(payload: dict, as_json: bool) -> None:
    # ONE public refusal shape. CLI-side refusals have always carried
    # `detail`; engine `Result` refusals carry `message`, so the same public
    # command answered "why" under two different keys depending on which layer
    # refused, and a caller had to know the internal boundary to read the
    # reason. `detail` is the published key -- fill it from `message` when the
    # engine is the refuser. `message` is preserved, never replaced.
    if not payload.get("ok") and payload.get("message") and not payload.get("detail"):
        payload = {**payload, "detail": payload["message"]}
    if _ENTRY_HINT_ROOT is not None and payload.get("ok") is not False:
        from saipen_engine import operator_task as _operator_task

        _unstarted = _operator_task.unstarted(_ENTRY_HINT_ROOT)
        if _unstarted:
            payload = {
                **payload,
                "unstarted_operator_task": {
                    "digest": _unstarted["digest"],
                    "declared_by": _unstarted["source"],
                },
                "canonical_next_command": payload.get("canonical_next_command")
                or _unstarted["command"],
                "entry_hint": (
                    "this session was launched with a task this project has not taken; "
                    "BOOT's entry table routes a new actionable task to `saipen start`"
                ),
            }
    if _BOUNDARY_ROOT is not None and payload.get("ok") is True:
        _boundary = _operator_boundary_hint(_BOUNDARY_ROOT)
        if _boundary is not None:
            payload = {**payload, "operator_boundary": _boundary}
    if _TELEGRAM_ROOT is not None and as_json and "inflight" not in payload:
        # T-1575: a gate in flight binds the tree it tests. The turn-entry
        # answer names it and the parallel lane, so an agent keeps working
        # instead of idle-waiting or editing the frozen tree.
        from saipen_engine.inflight import lane as _inflight_lane

        _lane = _inflight_lane(_TELEGRAM_ROOT)
        if _lane is not None:
            payload = {**payload, "inflight": _lane}
    if _TELEGRAM_ROOT is not None and as_json and "telegrams" not in payload:
        # T-1497: counts only, and data only -- the answer above was computed
        # before this line and nothing in it depends on the telegrams.
        _state_file = _TELEGRAM_ROOT / ".saipen" / "STATE.md"
        try:
            _telegram_state = parse_state(_state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _telegram_state = {}
        payload = {**payload, "telegrams": _turn_entry_telegrams(_TELEGRAM_ROOT, _telegram_state)}
    if _SUITE_HINT_ROOT is not None and payload.get("ok") is True and "suite" not in payload:
        # T-1661: a project that declares a suite gets its run command named
        # where the next act is chosen, while this tree has no record of it.
        # Absent otherwise, so its presence always means there is a run to do.
        from saipen_engine.suite_record import projection as _suite_projection

        _suite = _suite_projection(_SUITE_HINT_ROOT)
        if _suite is not None:
            payload = {**payload, "suite": _suite}
    if _ROUTE_ECHO is not None:
        # Route echo: the invocation resolved through the shared shortcut
        # resolver, so every emitted payload names its canonical route. This
        # is presentation metadata only -- routing itself already happened.
        payload = {**payload, "route": _ROUTE_ECHO}
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    if not payload.get("ok"):
        print(f"REFUSE [{payload.get('code', 'ERROR')}]")
        for line in _human_refusal_lines(payload):
            print(line)
        if payload.get("decision_request"):
            from saipen_engine.decision_request import format_decision_request
            print(format_decision_request(payload["decision_request"]))
        return
    if payload.get("decision_request"):
        from saipen_engine.decision_request import format_decision_request
        print(format_decision_request(payload["decision_request"]))
    if payload.get("code") == "NOT_SAIPEN_PROJECT":
        return
    if payload.get("code") in ("STOP", "STOPPED") and isinstance(payload.get("delivery"), str):
        print(payload["delivery"])
        return
    for key in (
        "action",
        "ticket",
        # T-1363: the receipt is the durable authority for the COMPLETE
        # request, and a projected BOARD row is a compact reference to it. A
        # human answer that names the ticket and hides the receipt sends a
        # reader to the row that was shortened.
        "receipt",
        "route",
        "load",
        "load_path",
        "execution_instruction",
        "phase",
        "clean_execution",
        "task",
        "next_action",
        "claimed_ticket",
        "top_workable_ticket",
        "log_tail_event",
        "head",
        "pending_ops",
        "code",
    ):
        value = payload.get(key)
        if value is not None and value != []:
            print(f"{key}: {value}")
    _corrupt_records = payload.get("corrupt_ops") or []
    if _corrupt_records:
        # T-2279: the human status keeps its eyes under corrupt evidence.
        # The banner states the exact scope (new canonical writes), the
        # working inspection command and the operator decision -- a reader
        # never has to infer "the protocol is blocked" from a refusal.
        print("Recovery: CORRUPT evidence -- blocks new canonical writes only;"
              " read-only commands still work")
        for _rec in _corrupt_records[:4]:
            print(f"  {_rec.get('op_id')}: {_rec.get('detail', '')}")
        print(f"  inspect: {payload.get('corrupt_inspect_command')}")
        print("  settle: operator decision (OPERATOR_DECISION_REQUIRED)")
    _visible_readiness = payload.get("readiness")
    if isinstance(_visible_readiness, dict) and _visible_readiness.get("status"):
        # T-1862: the human surface must not answer `phase: DONE` alone while
        # the machine surface says AUDIT_OUTSTANDING. Both read this same
        # projection; this block prints it and never recomputes it. Authority
        # is quoted so a reader sees that readiness changed nothing.
        _headline = _visible_readiness.get("headline") or ""
        _line = f"Readiness: {_visible_readiness['status']}"
        if _headline:
            _line += f" -- {_headline}"
        print(_line)
        for _reason in list(_visible_readiness.get("reasons") or [])[:4]:
            print(f"  {_reason}")
        _dimensions = _visible_readiness.get("dimensions") or {}
        _authority = _dimensions.get("authority") or {}
        _quoted = [
            f"{key}={_authority[key]}"
            for key in ("continuation_authority", "safety_valve_mode")
            if _authority.get(key)
        ]
        if _quoted:
            print(f"  authority unchanged: {' '.join(_quoted)}")
    if payload.get("dry_run") is True or (payload.get("data") or {}).get("dry_run") is True:
        # T-1785 (SRC-251 phase 5): a plan printed as `code: <code>` alone read
        # as the committed transition -- `checkpoint --dry-run` answered exactly
        # what the real call answers. The JSON carries the flag; this is its
        # human half.
        print("dry_run: true -- planned only; nothing was written")
    if isinstance(payload.get("suite"), dict) and payload["suite"].get("command"):
        print(f"suite: {payload['suite']['command']}")
    if payload.get("librarian_advisory"):
        print(payload["librarian_advisory"])
    for step, where in (("board_scrub", "evidence_path"), ("log_seal", "segment")):
        # T-1640: CLEAN's entry steps, present only when one ran or refused.
        outcome = payload.get(step)
        if isinstance(outcome, dict):
            said = outcome.get(where) if outcome.get("ok") else outcome.get("message")
            print(f"{step}: {outcome.get('code')} -- {said}")
    if payload.get("actor_source") == "inherited" and payload.get("actor"):
        print(
            f"actor: {payload['actor']} (inherited from STATE.agent; set SAIPEN_AGENT "
            "or pass --agent to name the agent actually working)"
        )
    milestone = payload.get("milestone")
    if isinstance(milestone, dict) and milestone.get("current"):
        print(f"CHECKPOINT: {milestone['current']}  {milestone.get('label') or ''}".rstrip())
        if milestone.get("parent"):
            parent_label = milestone.get("parent_label") or ""
            print(f"PARENT: {milestone['parent']}  {parent_label}".rstrip())
    if payload.get("waiting_on_you"):
        # Night-6: the bounded agent view replaces over-long wait rows
        # with truncation markers ({...digest fields..., "text": ...}).
        # The human surface renders the marker's TEXT (the bounded row
        # the operator can read), never a raw dict that would crash the
        # join; a marker without text degrades to compact JSON.
        _wait_texts = []
        for _row in payload["waiting_on_you"]:
            if isinstance(_row, str):
                _wait_texts.append(_row)
            elif isinstance(_row, dict) and isinstance(_row.get("text"), str):
                _wait_texts.append(_row["text"])
            else:
                _wait_texts.append(
                    json.dumps(_row, ensure_ascii=False, sort_keys=True)
                )
        print(f"Waiting on you: {'; '.join(_wait_texts)}")
    if payload.get("claimed_but_unproven"):
        print(f"Claimed but unproven: {', '.join(payload['claimed_but_unproven'])}")
    # T-1412: the receipt-derived `conformance_status` is the operator's PRIMARY
    # conformance truth; the LOG-derived `conformance_history` projection is
    # history and may never be rendered under the `Conformance:` label.
    _conformance = payload.get("conformance_status")
    if isinstance(_conformance, dict) and _conformance.get("status"):
        from saipen_engine.conformance import STATUS_CURRENT_PASS

        print(f"Conformance: {_conformance['status']}")
        if _conformance["status"] != STATUS_CURRENT_PASS:
            _disp = str(_conformance.get("disposition") or "").strip()
            if _disp:
                print(f"Disposition: {_disp}")
            _reason = str(_conformance.get("reason") or "").strip()
            if _reason:
                print(f"Reason: {_reason}")
            if _conformance.get("retry_blocked"):
                # An unrecoverable staleness: `saipen validate` re-reads the
                # same broken input and returns the identical STALE_FAIL, so
                # recommending it again is the loop itself. Name the repair the
                # evidence carries and the condition's fingerprint instead.
                _detail = str(_conformance.get("blocker_detail") or "").strip()
                if _detail:
                    print(f"Blocked: {_detail}")
                _fp = str(_conformance.get("retry_fingerprint") or "").strip()
                print(
                    "Remediation: none -- re-running 'saipen validate' cannot change this"
                    + (f" (blocker {_fp})" if _fp else "")
                )
            else:
                print("Remediation: saipen validate")
    elif payload.get("conformance_history"):
        print("Conformance: UNKNOWN (authoritative receipt status unavailable)")
    if payload.get("conformance_history"):
        _hist = payload["conformance_history"]
        print(f"Validator history hint: {_hist} (historical; not current authority)")
    if payload.get("staleness"):
        print(f"Staleness: {payload['staleness']}")
    automation = payload.get("automation")
    if isinstance(automation, dict) and automation.get("disposition") == "COMPLETE":
        # SRC-023 (audit/10.md) §7: display-only human line. Machine truth
        # lives in the JSON automation block; consumers must never parse
        # this line -- it carries no disposition authority and prints only
        # when the mechanical eight-condition gate already passed.
        epoch = str(automation.get("audit_epoch") or "")
        fingerprint = str(automation.get("source_fingerprint") or "")
        print(f"SAIPEN_CLOSURE_COMPLETE audit={epoch[:24]} source={fingerprint[:24]}")


def _canonical_proof_levels() -> list[str]:
    """Read SAICRITIC's ordered proof vocabulary from its canonical table."""
    candidates = (HOME / "saipen" / "SAICRITIC.md", HOME / "SAICRITIC.md")
    critic = next((path for path in candidates if path.is_file()), None)
    if critic is None:
        raise ValueError("SAICRITIC.md is missing from the protocol install")
    text = critic.read_text(encoding="utf-8-sig")
    start = text.find("## What it does")
    end = text.find("\n## ", start + 3)
    section = text[start : end if end >= 0 else None]
    levels = re.findall(r"(?m)^\| ([A-Z]+) \|", section)
    if not levels or len(levels) != len(set(levels)):
        raise ValueError("SAICRITIC proof vocabulary is missing or duplicated")
    return levels


def _run_dependency_maintenance(dry_run: bool = False) -> dict | None:
    """The existing improve maintenance owner invokes dependency maintenance.

    A real (non-plan) assignment runs one serialized updater move; the
    updater's own interval cache makes this at most one upstream query per
    day. A dry-run plans nothing on the machine. An unavailable or failed
    dependency move is reported and never blocks the improve assignment.
    """
    if dry_run or os.environ.get("SAIPEN_SKIP_DEPENDENCY_MAINTENANCE") == "1":
        return None
    try:
        from rust_anything_update import apply as _dependency_apply

        dep = _dependency_apply()
        return {
            key: dep.get(key)
            for key in (
                "ok", "code", "current_version", "latest_version",
                "pending_version", "retry_after_utc", "detail",
            )
        }
    except Exception as exc:
        return {
            "ok": False,
            "code": "DEPENDENCY_MAINTENANCE_UNAVAILABLE",
            "detail": type(exc).__name__,
        }


def _runtime_identity() -> str:
    """The runtime identifier supplied by the adapter/environment, else unknown
    (T-992/§5). This is an untrusted input, never mechanically detected model
    identity: it is stripped, bounded, and control-free before use, and a
    value that cannot be made safe becomes the truthful neutral 'unknown'."""
    import re as _re

    value = os.environ.get("SAIPEN_RUNTIME", "") or ""
    value = value.strip()
    if not value or len(value) > 128:
        return "unknown"
    if _re.search(r"[\x00-\x1f\x7f]", value):
        return "unknown"
    return value


def _improve(
    project_root: Path,
    args: list[str],
    as_json: bool,
    dry_run: bool,
    *,
    allow_dependency_maintenance: bool = True,
) -> int:
    """saipen improve -- the meta-control command family (T-554, T-606,
    DOGFOOD V T-615..T-618).

    Bare `improve` PREPARES the bounded audit assignment (cycle, seat, draft
    report, real source identity, proof levels) and never aliases status.
    `status` derives per-seat visible status read-only and refuses to round
    malformed evidence up to a normal lifecycle state. `submit` appends a RUN
    mechanically, `complete` finishes a report through full validation,
    `sweep-queue` enumerates the exact unswept composite findings, `sweep
    <cycle> <RUN-N/IMP-NNN> <DISPOSITION>` commits a validated Core
    disposition (the finding/run/report/ticket must exist BEFORE write;
    `--fixed-by`/`--verification` bind a resolution/successor evidence ref),
    `verify <cycle>` validates the COMPLETE cycle output (delta-only, never a
    new cycle), `cycle-complete <cycle>` runs the full cycle bar and flips
    ACTIVE -> COMPLETE, `abort <cycle>` is the pre-sweep mechanical exit,
    `retire <cycle> <seat> --reason <CODE>` is the bounded exit for one seat
    that can never complete; `--reason STALE_COMPLETE --replacement <seat>`
    binds immutable stale COMPLETE evidence to a fresh same-scope replacement.
    `clean <cycle>` is archive-with-provenance.
    """
    state_path = _state_path(project_root)
    if not state_path.is_file():
        _emit({"ok": False, "code": "NOT_SAIPEN_PROJECT"}, as_json)
        return 3
    state, state_error = parse_state_or_error(codec.read_doc(state_path))
    if state_error:
        _emit(
            {"ok": False, "code": "VALIDATION_FAILED", "detail": f"state-malformed: {state_error}"},
            as_json,
        )
        return 1

    from improve import archive_cycle, complete_cycle, cycle_dir, derive_status, write_sweep_entry
    from improve import submit_project_token as _submit_project_token

    from improve import _sweep_records
    import re as _re

    imp_root = project_root / ".saipen" / "improve"

    def _cycle_statuses() -> list[dict]:
        rows = []
        if not imp_root.is_dir():
            return rows
        from improve import validate_manifest as _vm
        from improve import validate_report as _vr
        from improve import validate_sweep as _vs
        from improve import _report_fresh as _rf
        from improve import _seat_block as _sb
        from improve import _cycle_schema as _cs
        from improve import _field as _imp_field
        from improve import validate_superseded_seat as _validate_superseded
        from improve import protocol_git_status

        for cycle in sorted(imp_root.iterdir()):
            manifest = cycle / "MANIFEST.md"
            if not manifest.is_file():
                continue
            try:
                roster = manifest.read_text(encoding="utf-8-sig")
                sweep = (
                    (cycle / "SWEEP.md").read_text(encoding="utf-8-sig")
                    if (cycle / "SWEEP.md").is_file()
                    else ""
                )
            except (UnicodeDecodeError, LookupError, OSError):
                rows.append(
                    {
                        "cycle": cycle.name,
                        "cycle_status": "INVALID_CYCLE",
                        "seats": [],
                        "invalid": True,
                        "manifest_errors": ["MANIFEST/SWEEP not valid UTF-8"],
                        "sweep_errors": [],
                    }
                )
                continue
            status = "active"
            m = _re.search(r"(?m)^cycle_status:\s*([A-Za-z_]+)", roster)
            if m:
                status = m.group(1)
            # DOGFOOD V (T-616): status never rounds corruption up to a
            # normal lifecycle state -- invalid evidence is reported as
            # INVALID_CYCLE / INVALID_REPORT, never as swept.
            manifest_errors = _vm(roster, expected_cycle_id=cycle.name)
            sweep_errors = _vs(sweep) if sweep else []
            invalid = bool(manifest_errors or sweep_errors)
            strict = _cs(manifest) == "strict"
            seats = []
            for block in roster.splitlines():
                if not block.startswith("seat_id:"):
                    continue
                seat = block.split(":", 1)[1].strip()
                report_path = ""
                roster_role = ""
                in_block = False
                for line in roster.splitlines():
                    if line == block:
                        in_block = True
                        continue
                    if line.startswith("seat_id:") and line != block:
                        in_block = False
                    if in_block and line.startswith("report_path:"):
                        report_path = line.split(":", 1)[1].strip()
                    if in_block and line.startswith("role:"):
                        roster_role = line.split(":", 1)[1].strip()
                if not report_path:
                    seats.append({"seat": seat, "role": roster_role, "visible": "missing"})
                    continue
                report = cycle / seat / report_path
                try:
                    report_text = report.read_text(encoding="utf-8-sig") if report.is_file() else ""
                except (UnicodeDecodeError, LookupError, OSError):
                    seats.append(
                        {
                            "seat": seat,
                            "role": roster_role,
                            "visible": "INVALID_REPORT",
                            "report_status": "",
                            "errors": ["report not valid UTF-8"],
                        }
                    )
                    continue
                if not report_text:
                    seats.append({"seat": seat, "role": roster_role, "visible": "expected"})
                    continue
                seat_block = _sb(roster, seat) or ""
                availability = _imp_field(seat_block, "availability") or "expected"
                if availability == "superseded":
                    resolution_errors = _validate_superseded(
                        cycle,
                        seat,
                        roster_text=roster,
                        sweep_text=sweep,
                    )
                    if resolution_errors:
                        seats.append(
                            {
                                "seat": seat,
                                "role": roster_role,
                                "visible": "INVALID_REPORT",
                                "report_status": _imp_field(report_text, "report_status"),
                                "errors": resolution_errors[:3],
                            }
                        )
                    else:
                        derived = derive_status(
                            report_path, roster, report_text, sweep, seat_id=seat
                        )
                        seats.append({"seat": seat, "role": roster_role, **derived})
                    continue
                # DOGFOOD V (T-620): status applies the SAME report-validation
                # depth the validator applies -- schema AND mechanical source
                # identity (fingerprint format + freshness for strict cycles).
                report_role = _imp_field(report_text, "role")
                report_errors = _vr(report_text, strict=strict)
                if report_role != roster_role:
                    report_errors.append(
                        f"roster/report role mismatch: {roster_role!r} != {report_role!r}"
                    )
                report_errors.extend(_rf(project_root, cycle, report_path, report_text, strict))
                if report_errors:
                    status_m = _re.search(r"(?m)^report_status:\s*(\S+)", report_text)
                    seats.append(
                        {
                            "seat": seat,
                            "role": roster_role,
                            "visible": "INVALID_REPORT",
                            "report_status": status_m.group(1) if status_m else "",
                            "errors": report_errors[:3],
                        }
                    )
                else:
                    derived = derive_status(report_path, roster, report_text, sweep, seat_id=seat)
                    seats.append({"seat": seat, "role": roster_role, **derived})
            bookkeeping = protocol_git_status(project_root, cycle)
            canonical = json.dumps(bookkeeping, sort_keys=True, separators=(",", ":"))
            from saipen_engine.journal import hash_bytes

            digest = hash_bytes(canonical.encode("utf-8"))
            if shared["bookkeeping"] is None:
                shared["bookkeeping"] = bookkeeping
                shared["sha256"] = digest
                bookkeeping_ref = {"$ref": "bookkeeping", "sha256": digest}
            elif digest == shared["sha256"]:
                bookkeeping_ref = {"$ref": "bookkeeping", "sha256": digest}
            else:
                bookkeeping_ref = bookkeeping
            rows.append(
                {
                    "cycle": cycle.name,
                    "cycle_status": status,
                    "seats": seats,
                    "invalid": invalid,
                    "manifest_errors": manifest_errors[:3],
                    "sweep_errors": sweep_errors[:3],
                    "bookkeeping": bookkeeping_ref,
                }
            )
        return rows

    shared = {"bookkeeping": None, "sha256": None}
    action = args[0] if args and not args[0].startswith("--") else None
    # CORE-002 / T-1784: under --dry-run the improve MUTATORS (submit,
    # complete, rebind, cycle-complete, abort, retire) take their real branch
    # and the mutator returns its plan where it would write, after every
    # gate has run: one implementation, so a plan can never promise what the
    # real call refuses (a separate grammar-only planner did, T-1784).
    if action is None:
        # DOGFOOD V (T-617): bare `saipen improve` is the documented
        # meta-control -- it PREPARES the current seat's bounded audit
        # assignment, never an alias for status. It binds the project, finds
        # or mechanically admits the one active cycle, registers this seat,
        # creates the DRAFT report mechanically with the real captured source
        # identity, and returns the exact assignment the current agent must
        # execute. It never changes phase/task/next_action.
        try:
            proof_levels = _canonical_proof_levels()
        except (OSError, ValueError) as exc:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"cannot load canonical SAICRITIC proof vocabulary: {exc}",
                },
                as_json,
            )
            return 1
        # T-2321 / SAIHANDOFF XXII: the existing improve maintenance owner is
        # the production invocation of dependency maintenance. The updater's
        # own 24h cache makes this at most one upstream query per interval; an
        # unavailable or failed dependency move never blocks the improve
        # assignment. Never trigger dependency maintenance from `continue` (cc)
        # fallthrough (SRC-487 §6: no network access on cc).
        dependency_maintenance = (
            _run_dependency_maintenance(dry_run)
            if allow_dependency_maintenance
            else None
        )
        role = "core"
        session_id = None
        explicit_new = False
        rest = list(args)
        while rest:
            if rest[0] == "--role" and len(rest) > 1:
                role, rest = rest[1], rest[2:]
            elif rest[0] == "--session" and len(rest) > 1:
                session_id, rest = rest[1], rest[2:]
            elif rest[0] == "--new-seat":
                explicit_new, rest = True, rest[1:]
            else:
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": f"unknown or incomplete Improve prepare option {rest[0]!r}",
                    },
                    as_json,
                )
                return 2
        if session_id is not None and explicit_new:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "--session and --new-seat are mutually exclusive",
                },
                as_json,
            )
            return 2
        from improve import ImproveError, prepare_audit_seat
        from improve import installed_protocol_fingerprint as _proto_fp

        try:
            runtime = _runtime_identity()
            fingerprint = _proto_fp(HOME)
            prepared = prepare_audit_seat(
                project_root,
                agent_family=state.get("agent") or "agent",
                role=role,
                session_id=session_id,
                project_name="SAIPEN",
                model_or_runtime=runtime,
                protocol_fingerprint=fingerprint,
                context_scope=f"SAIPEN audit, phase {state.get('phase') or '?'}",
                context_available="partial",
                allow_new_seat=explicit_new,
                dry_run=dry_run,
            )
        except ImproveError as exc:
            _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": str(exc)}, as_json)
            return 1
        if not prepared.get("ok"):
            _emit(prepared, as_json)
            return 1
        active_cycle = prepared["cycle_id"]
        seat_id = prepared["seat_id"]
        report_path = Path(prepared["report_path"])
        _emit(
            {
                "ok": True,
                "code": "IMPROVE_AUDIT_ASSIGNMENT",
                "op_id": prepared.get("op_id"),
                "cycle_id": active_cycle,
                "seat_id": seat_id,
                "role": prepared["role"],
                "report_path": report_path.relative_to(project_root).as_posix(),
                "report_created": prepared["report_created"],
                "resumed": prepared["resumed"],
                "dry_run": bool(prepared.get("dry_run")),
                "source": {
                    "source_head": prepared["source_head"],
                    "source_tree_fingerprint": prepared["source_tree_fingerprint"],
                    "discovery_model": prepared["discovery_model"],
                },
                "scope": {"phase": state.get("phase") or "?", "task": state.get("task") or ""},
                "proof_levels": proof_levels,
                "dependency_maintenance": dependency_maintenance,
                "schema": "cycle + seat/report + RUN-N/IMP-NNN composite finding "
                "ref; a submitted RUN body carries NO '## RUN N' heading of its "
                "own and must contain either at least one IMP-<n> finding line "
                "or a line beginning NO_FINDINGS -- an audit that honestly found "
                "nothing is submitted as 'NO_FINDINGS -- <what was audited and "
                "why it was empty>', never as prose; dispositions go to SWEEP.md "
                "via saipen improve sweep; report completion via saipen improve "
                "complete",
                "write_boundary": "RUNs append via saipen improve submit; report "
                "completion via saipen improve complete; no raw "
                "report/MANIFEST/SWEEP editing",
                # T-196: one path-safe project spelling for both advertised
                # routes; the roster's report basename owns the token (the
                # manifest project_identity may be `_ffs`-shaped and refused).
                "next": f"perform the semantic audit, then: saipen improve submit "
                f"{active_cycle} {seat_id} "
                f"{_submit_project_token(report_path)} <findings.json>",
            },
            as_json,
        )
        return 0
    if action == "hold":
        # T-1415: persist the typed no-improve-before-gate hold. This is the
        # operator's temporary policy made canonical data -- the router reads
        # it and never greps prose for "do not improve until ...".
        from saipen_engine.operations import hold_improve

        rest = args[1:]
        if not rest or rest[0].startswith("-"):
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "improve hold needs <T-###> [reason]",
                    "canonical_next_command": "saipen improve hold <T-###>",
                },
                as_json,
            )
            return 2
        result = hold_improve(
            project_root,
            _agent_for(project_root),
            rest[0],
            reason=" ".join(rest[1:]).strip(),
            dry_run=dry_run,
        )
        _emit(result.to_dict(), as_json)
        return 0 if result.ok else 1
    if action == "unhold":
        from saipen_engine.operations import release_improve

        if len(args) > 1:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "improve unhold accepts no arguments; surplus: " + " ".join(args[1:]),
                    "canonical_next_command": "saipen improve unhold",
                },
                as_json,
            )
            return 2
        result = release_improve(project_root, _agent_for(project_root), dry_run=dry_run)
        _emit(result.to_dict(), as_json)
        return 0 if result.ok else 1
    if action == "submit":
        # DOGFOOD V (T-617): structured report submission -- the current agent
        # supplies the semantic RUN text in a JSON file, Python appends the
        # RUN mechanically through append_run (validated, journaled).
        if len(args) < 5:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "improve submit needs <cycle> <seat> <project> <findings.json>",
                },
                as_json,
            )
            return 2
        if len(args) > 5:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"improve submit takes <cycle> <seat> <project> "
                    f"<findings.json>; unsupported surplus argument "
                    f"{args[5]!r}",
                },
                as_json,
            )
            return 2
        from improve import append_run as _append_run
        from improve import resolve_report_path as _resolve_report_path

        cycle = cycle_dir(project_root, args[1])
        payload = Path(args[4])
        if not payload.is_file():
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"findings file not found: {args[4]}",
                },
                as_json,
            )
            return 2
        import json as _json

        try:
            data = _json.loads(payload.read_text(encoding="utf-8-sig"))
        except ValueError as exc:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"findings file is not valid JSON: {exc}",
                },
                as_json,
            )
            return 2
        # Shape-check before any .get(): array/scalar/null payloads would
        # otherwise crash with a raw AttributeError instead of a structured
        # refusal, and a non-string run_text must never reach .strip().
        if not isinstance(data, dict):
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "findings payload must be a JSON object with a run_text field",
                },
                as_json,
            )
            return 2
        run_text = data.get("run_text")
        if not isinstance(run_text, str) or not run_text.strip():
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "findings payload needs a non-empty string run_text field",
                },
                as_json,
            )
            return 2
        report = _resolve_report_path(project_root, args[1], args[2], args[3])
        try:
            result = _append_run(report, run_text, dry_run=dry_run)
            _emit(result, as_json)
            return 0 if result.get("ok") else 1
        except ValueError as exc:
            # SRC-085 M2: a refusal that carries its own stable code (a
            # run_text that smuggles the RUN heading append_run owns) reports
            # that code; every other refusal keeps VALIDATION_FAILED.
            _emit(
                {
                    "ok": False,
                    "code": getattr(exc, "code", None) or "VALIDATION_FAILED",
                    "detail": str(exc),
                },
                as_json,
            )
            return 1
    if action == "complete":
        # DOGFOOD V (T-616): mechanical report completion -- full validation,
        # then draft -> complete, journaled and immutable.
        # W2-004 (audit fdc73e06): closed grammar -- exactly
        # `<cycle> <seat> <project>`; surplus tokens are refused, never
        # silently ignored.
        if len(args) < 4:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "improve complete needs <cycle> <seat> <project>",
                },
                as_json,
            )
            return 2
        if len(args) > 4:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"improve complete takes <cycle> <seat> <project>; "
                    f"unsupported surplus argument {args[4]!r}",
                },
                as_json,
            )
            return 2
        from improve import complete_report as _complete_report
        from improve import resolve_report_path as _resolve_report_path

        report = _resolve_report_path(project_root, args[1], args[2], args[3])
        try:
            result = _complete_report(report, dry_run=dry_run)
            _emit(result, as_json)
            return 0 if result.get("ok") else 1
        except ValueError as exc:
            _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": str(exc)}, as_json)
            return 1
    if action == "rebind":
        # T-6: a protocol-tree edit mid-audit moves the installed fingerprint
        # and makes the draft unsubmittable. Rebind identity instead of
        # discarding the audit. Draft-only, RUN content untouched.
        if len(args) < 4:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "improve rebind needs <cycle> <seat> <project>",
                },
                as_json,
            )
            return 2
        if len(args) > 4:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "improve rebind takes <cycle> <seat> <project>; "
                    f"unsupported surplus argument {args[4]!r}",
                },
                as_json,
            )
            return 2
        from improve import rebind_report_protocol as _rebind_report_protocol
        from improve import resolve_report_path as _resolve_report_path

        report = _resolve_report_path(project_root, args[1], args[2], args[3])
        try:
            result = _rebind_report_protocol(report, dry_run=dry_run)
            _emit(result, as_json)
            return 0 if result.get("ok") else 1
        except ValueError as exc:
            _emit(
                {
                    "ok": False,
                    "code": getattr(exc, "code", None) or "VALIDATION_FAILED",
                    "detail": str(exc),
                },
                as_json,
            )
            return 1
    if action == "sweep-queue":
        # DOGFOOD V (T-617): deterministic enumeration of the unswept finding
        # queue -- read-only; the semantic adjudication stays Core-owned.
        if len(args) < 2:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "improve sweep-queue needs <cycle_id>",
                },
                as_json,
            )
            return 2
        from improve import (
            composite_finding_ref,
            parse_report,
            verify_cycle,
            _report_ledger_keys,
            _seat_blocks,
            _field as _imp_field,
        )

        cycle = cycle_dir(project_root, args[1])
        precheck = verify_cycle(cycle)
        roster = (cycle / "MANIFEST.md").read_text(encoding="utf-8-sig")
        sweep = (
            (cycle / "SWEEP.md").read_text(encoding="utf-8-sig")
            if (cycle / "SWEEP.md").is_file()
            else ""
        )
        disposed = list(_sweep_records(sweep))
        queue = []
        for block in _seat_blocks(roster):
            if _imp_field(block, "availability") in {"unavailable", "superseded"}:
                continue
            seat_id = _imp_field(block, "seat_id")
            report_ident = _imp_field(block, "report_path")
            report_keys = _report_ledger_keys(roster, seat_id, report_ident)
            report = cycle / seat_id / report_ident
            if not report.is_file():
                continue
            for finding in parse_report(report.read_text(encoding="utf-8-sig")).findings:
                if any(
                    record.report in report_keys
                    and record.run() == finding.run
                    and record.imp() == finding.imp
                    for record in disposed
                ):
                    continue
                queue.append(
                    {
                        "finding_ref": composite_finding_ref(
                            cycle.name, seat_id, report_ident, finding.run, finding.imp
                        ),
                        "run": finding.run,
                        "imp": finding.imp,
                        "report": f"{seat_id}/{report_ident}",
                        "severity": finding.severity,
                        "class": finding.cls,
                        "expected": finding.expected,
                        "actual": finding.actual,
                        "evidence": finding.evidence,
                    }
                )
        historical = None
        from improve import _cycle_status, _cycle_schema, TERMINAL_CYCLE_STATUSES

        if (
            _cycle_schema(cycle / "MANIFEST.md") == "strict"
            and _cycle_status(cycle / "MANIFEST.md") in TERMINAL_CYCLE_STATUSES
        ):
            from saipen_engine.improve_retrospective import inspect_archive

            historical = inspect_archive(cycle)
            if historical.get("pending_findings_known"):
                queue = []
                for item in historical["pending_findings"]:
                    run, imp = item["finding_ref"].split("/", 1)
                    queue.append({
                        **item,
                        "finding_ref": f"{cycle.name}/{item['report']}#{item['finding_ref']}",
                        "run": int(run.removeprefix("RUN-")), "imp": imp,
                    })
                precheck = []
            else:
                precheck = [historical.get(
                    "detail", "historical reconciliation evidence unavailable"
                )]
        _emit(
            {
                "ok": True,
                "code": "IMPROVE_SWEEP_QUEUE",
                "cycle": args[1],
                "queue": queue,
                "precheck_errors": precheck[:5],
                **({"retrospective": historical} if historical is not None else {}),
                "note": "semantic adjudication (reproduce/classify/dedupe/"
                "decide) is Core-owned; commit each decision via "
                "saipen improve sweep",
            },
            as_json,
        )
        if not as_json:
            # T-1774 (SRC-248 R008): the human surface of an enumeration shows
            # what it enumerated. `_emit` prints an allow-list of scalars and
            # this verb's content lives in two lists, so its whole human answer
            # was `code: IMPROVE_SWEEP_QUEUE`. The JSON payload is unchanged.
            print(f"cycle: {args[1]}")
            print(f"queue: {len(queue)} unswept finding(s)")
            for item in queue:
                print(f"  {item['finding_ref']} [{item['severity']}] [{item['class']}]")
                for key in ("expected", "actual", "evidence"):
                    print(f"    {key}: {item[key]}")
            print(f"precheck_errors: {len(precheck)}")
            for error in precheck:
                print(f"  - {error}")
        return 0
    if action == "status":
        rows = _cycle_statuses()
        if as_json:
            _emit({
                "ok": True,
                "code": "IMPROVE_STATUS",
                "cycles": rows,
                "bookkeeping": shared["bookkeeping"],
                "bookkeeping_sha256": shared["sha256"],
            }, as_json)
        else:
            for row in rows:
                print(f"{row['cycle']} ({row['cycle_status']})")
                for seat in row["seats"]:
                    print(
                        f"  {seat['seat']}: {seat.get('visible', '?')}"
                        + (
                            f" (report_status {seat.get('report_status')})"
                            if seat.get("report_status")
                            else ""
                        )
                        + (f" missing={seat.get('missing')}" if seat.get("missing") else "")
                    )
        return 0
    if action == "verify":
        if len(args) < 2:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "improve verify needs <cycle_id>",
                },
                as_json,
            )
            return 2
        cycle = cycle_dir(project_root, args[1])
        # DOGFOOD V (T-616): verify validates the COMPLETE cycle output --
        # strict manifest, every expected report full-valid, exact composite
        # sweep coverage -- never whether individual files merely resemble
        # writable intermediate targets. A report that only says
        # `report_status: complete` can never PASS this.
        from improve import verify_cycle

        errors = verify_cycle(cycle)
        if errors:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "; ".join(errors[:5]),
                    "delta_only": True,
                },
                as_json,
            )
            return 1
        _emit(
            {"ok": True, "code": "IMPROVE_VERIFY_PASS", "delta_only": True, "cycle": args[1]},
            as_json,
        )
        return 0
    if action == "sweep":
        if len(args) < 4:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "improve sweep needs <cycle> <finding_ref> "
                    "<disposition> [--ticket T-###] [--report "
                    "<ident>] [--reproduced y|n] [--fixed-by <ref>] "
                    "[--verification <ref>] [--amend] [--retrospective] where finding_ref "
                    "is RUN-N/IMP-NNN (strict) or IMP-NNN (legacy); "
                    "--verification binds a historical SUPERSEDED/"
                    "NOT_REPRODUCED disposition to its successor evidence; "
                    "--amend corrects the live line's reproduced/fixed_by/"
                    "verification in place instead of appending a second "
                    "disposition for a finding_ref already in the ledger",
                },
                as_json,
            )
            return 2
        cycle = cycle_dir(project_root, args[1])
        finding_ref, disposition = args[2], args[3]
        _run = None
        import re as _re

        _fm = _re.fullmatch(r"(?:RUN-(\d+)/)?IMP-(\d+)", finding_ref)
        if not _fm:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"finding_ref {finding_ref!r} is not RUN-N/IMP-NNN or IMP-NNN",
                },
                as_json,
            )
            return 2
        run_raw, imp_id = _fm.group(1), _fm.group(2)
        ticket = "-"
        report = "-"
        reproduced = "-"
        fixed_by = "-"
        verification = "-"
        amend = False
        retrospective = False
        rest = args[4:]
        while rest:
            if rest[0] == "--ticket" and len(rest) > 1:
                ticket, rest = rest[1], rest[2:]
            elif rest[0] == "--report" and len(rest) > 1:
                report, rest = rest[1], rest[2:]
            elif rest[0] == "--reproduced" and len(rest) > 1:
                reproduced, rest = rest[1], rest[2:]
            elif rest[0] == "--fixed-by" and len(rest) > 1:
                fixed_by, rest = rest[1], rest[2:]
            elif rest[0] == "--verification" and len(rest) > 1:
                verification, rest = rest[1], rest[2:]
            elif rest[0] == "--amend":
                amend, rest = True, rest[1:]
            elif rest[0] == "--retrospective":
                retrospective, rest = True, rest[1:]
            else:
                rest = rest[1:]
        if dry_run and not retrospective:
            _emit(
                {
                    "ok": True,
                    "code": "IMPROVE_SWEEP_PLAN",
                    "cycle": args[1],
                    "finding_ref": finding_ref,
                    "disposition": disposition,
                    "amend": amend,
                },
                as_json,
            )
            return 0
        try:
            entry = {
                "imp_id": imp_id,
                "disposition": disposition,
                "ticket": ticket,
                "report": report,
                "reproduced": reproduced,
                "fixed_by": fixed_by,
                "verification": verification,
                "amend": amend,
                "retrospective": retrospective,
                "actor": _agent_for(project_root),
                "dry_run": dry_run,
            }
            if run_raw is not None:
                entry["run"] = f"RUN-{run_raw}"
            result = write_sweep_entry(cycle, entry)
            _emit(result, as_json)
            return 0 if result.get("ok") else 1
        except ValueError as exc:
            _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": str(exc)}, as_json)
            return 1
    if action == "reconcile":
        # T-1434 M4: ONE canonical finite exit for a strict cycle. Classifies
        # every roster seat, executes the lossless transitions the evidence
        # already authorizes (retire EMPTY_DRAFT, supersede STALE_COMPLETE onto
        # a current same-scope replacement), refuses while genuine actionable
        # work remains, and terminalizes with WHY (COMPLETE/SUPERSEDED/
        # BLOCKED_EXTERNAL). Idempotent on a terminal cycle.
        if len(args) < 2:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "improve reconcile needs <cycle_id>",
                },
                as_json,
            )
            return 2
        if len(args) > 2:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"improve reconcile takes <cycle_id>; unsupported "
                    f"surplus argument {args[2]!r}",
                },
                as_json,
            )
            return 2
        from improve import reconcile_cycle as _reconcile_cycle

        cycle = cycle_dir(project_root, args[1])
        try:
            result = _reconcile_cycle(cycle, dry_run=dry_run, actor=_agent_for(project_root))
            _emit(result, as_json)
            return 0 if result.get("ok") else 1
        except ValueError as exc:
            _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": str(exc)}, as_json)
            return 1
    if action == "cycle-complete":
        # DOGFOOD V (T-616): mechanical cycle completion through the public
        # path -- full cycle bar (strict manifest, every report full-valid,
        # exact composite sweep coverage), then ACTIVE -> COMPLETE.
        if len(args) < 2:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "improve cycle-complete needs <cycle_id>",
                },
                as_json,
            )
            return 2
        if len(args) > 2:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"improve cycle-complete takes <cycle_id>; unsupported "
                    f"surplus argument {args[2]!r}",
                },
                as_json,
            )
            return 2
        cycle = cycle_dir(project_root, args[1])
        try:
            result = complete_cycle(cycle, dry_run=dry_run)
            _emit(result, as_json)
            return 0 if result.get("ok") else 1
        except ValueError as exc:
            _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": str(exc)}, as_json)
            return 1
    if action == "abort":
        # DOGFOOD V (T-621): mechanical abort for a stuck draft cycle -- the
        # journaled exit for an active cycle whose report cannot complete.
        if len(args) < 2:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "improve abort needs <cycle_id>",
                },
                as_json,
            )
            return 2
        if len(args) > 2:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"improve abort takes <cycle_id>; unsupported "
                    f"surplus argument {args[2]!r}",
                },
                as_json,
            )
            return 2
        from improve import abort_cycle as _abort_cycle

        cycle = cycle_dir(project_root, args[1])
        try:
            result = _abort_cycle(cycle, dry_run=dry_run)
            _emit(result, as_json)
            return 0 if result.get("ok") else 1
        except ValueError as exc:
            _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": str(exc)}, as_json)
            return 1
    if action == "clean":
        if len(args) < 2:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "improve clean needs <cycle_id>",
                },
                as_json,
            )
            return 2
        cycle = cycle_dir(project_root, args[1])
        # archive-with-provenance: only a COMPLETE (fully swept) cycle may be
        # archived; the sweep ledger + reports are preserved verbatim.
        if dry_run:
            _emit(
                {"ok": True, "code": "IMPROVE_CLEAN_PLAN", "cycle": args[1], "archive_only": True},
                as_json,
            )
            return 0
        try:
            result = archive_cycle(cycle)
            _emit(
                {
                    "ok": result.get("ok", False),
                    "code": "IMPROVE_CLEAN" if result.get("ok") else "VALIDATION_FAILED",
                    "cycle": args[1],
                    "archive_only": True,
                    "detail": result.get("message", ""),
                },
                as_json,
            )
            return 0 if result.get("ok") else 1
        except ValueError as exc:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": str(exc),
                    "archive_only": True,
                },
                as_json,
            )
            return 1
    if action == "retire":
        # T-1406: canonical bounded exit for a seat that can never complete.
        # Marks that ONE roster seat unavailable (journaled) so the cycle bar
        # can be met; the never-completed report and every SWEEP disposition
        # stay byte-identical.
        if len(args) < 5:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "improve retire needs <cycle_id> <seat_id> "
                    "--reason <CODE> [--replacement <fresh-seat>] [--retrospective] "
                    "(pattern [A-Z][A-Z0-9_-]{0,63})",
                },
                as_json,
            )
            return 2
        reason = ""
        replacement = ""
        retrospective = False
        tail = args[3:]
        while tail:
            if tail[0] == "--reason" and len(tail) > 1 and not reason:
                reason, tail = tail[1], tail[2:]
            elif tail[0] == "--replacement" and len(tail) > 1 and not replacement:
                replacement, tail = tail[1], tail[2:]
            elif tail[0] == "--retrospective" and not retrospective:
                retrospective, tail = True, tail[1:]
            else:
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": f"unsupported or duplicate improve retire option {tail[0]!r}",
                    },
                    as_json,
                )
                return 2
        if not reason:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "improve retire needs --reason <CODE>",
                },
                as_json,
            )
            return 2
        if retrospective and (reason == "STALE_COMPLETE" or replacement):
            _emit({
                "ok": False, "code": "VALIDATION_FAILED",
                "detail": "retrospective retirement cannot rewrite an active replacement binding",
            }, as_json)
            return 2
        if reason == "STALE_COMPLETE" and not replacement:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "stale-COMPLETE retire needs --replacement <fresh-seat>",
                },
                as_json,
            )
            return 2
        if replacement and reason != "STALE_COMPLETE":
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "--replacement is valid only with --reason STALE_COMPLETE",
                },
                as_json,
            )
            return 2
        from improve import resolve_stale_complete_seat as _resolve_stale_complete_seat
        from improve import retire_seat as _retire_seat

        cycle = cycle_dir(project_root, args[1])
        try:
            if reason == "STALE_COMPLETE":
                result = _resolve_stale_complete_seat(
                    cycle, args[2], replacement, dry_run=dry_run
                )
            else:
                if retrospective:
                    result = _retire_seat(cycle, args[2], reason, dry_run=dry_run,
                                          retrospective=True, actor=_agent_for(project_root))
                else:
                    result = _retire_seat(cycle, args[2], reason, dry_run=dry_run)
            _emit(result, as_json)
            return 0 if result.get("ok") else 1
        except ValueError as exc:
            _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": str(exc)}, as_json)
            return 1
    _emit(
        {
            "ok": False,
            "code": "UNKNOWN_ACTION",
            "detail": f"unknown saipen improve action {action!r}; use "
            "status|submit|complete|sweep|sweep-queue|"
            "verify|cycle-complete|reconcile|abort|retire|clean",
        },
        as_json,
    )
    return 2


def _public_improve(
    project_root: Path,
    args: list[str],
    as_json: bool,
    dry_run: bool,
    *,
    allow_dependency_maintenance: bool = True,
) -> int:
    """Normalize expected Improve writer contention at the public boundary."""
    # CORE-002: verify/status/sweep-queue are read-only; bare improve and
    # submit/complete/sweep/cycle-complete/abort/clean mutate and must
    # respect the live read-only capability gate.
    if not dry_run and _command_mutates("improve", args):
        if _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        _ho = _ensure_handover(project_root, as_json, dry_run)
        if _ho is not None:
            return _ho
    from improve import ImproveError

    try:
        return _improve(
            project_root,
            args,
            as_json,
            dry_run,
            allow_dependency_maintenance=allow_dependency_maintenance,
        )
    except ImproveError as exc:
        # A rejected Improve mutation must leave through the structured
        # result contract like every other refusal. ImproveError subclasses
        # ValueError and is raised all over the improve route -- including
        # `_validate_safe_id` on the arguments themselves, which sits
        # OUTSIDE any action-local handler -- so without this boundary the
        # exception escaped main() and `--json` wrote nothing at all while
        # Python printed a raw traceback on stderr.
        _emit(
            {
                "ok": False,
                "code": getattr(exc, "code", None) or "VALIDATION_FAILED",
                "detail": str(exc),
            },
            as_json,
        )
        return 1
    except PermissionError as exc:
        if str(exc) == "WRITER_BUSY":
            # T-1827 (SRC-282:R002/R010): carry the recorded holder and the
            # orphan-cleanup remedy through the CLI boundary.
            from saipen_engine.lock import writer_busy_payload

            _emit(writer_busy_payload(exc), as_json)
            return 1
        raise


#: Install-scoped `runtime` flags: they act on the INSTALLED adapter surface,
#: never on project memory, and must therefore run outside a bound project.
_RUNTIME_INSTALL_FLAGS = ("--bootstrap", "--check-freshness", "--check", "--prelaunch")


def _runtime_install_flags(tokens: list[str]) -> bool:
    return any(token in _RUNTIME_INSTALL_FLAGS for token in tokens)


def _runtime_install_command(tokens: list[str], as_json: bool) -> int:
    """`saipen runtime --prelaunch|--bootstrap|--check-freshness [--adapter ID]`.

    ONE stable machine-readable prelaunch operation (TARGET C). Consumer
    contract: exit 0 with `code` in {RUNTIME_CURRENT, RUNTIME_RESYNCED} means
    the installed generation is proven current and a host may now be started;
    any other code means it is NOT, and the caller must not start the host.
    `requires_host_restart` is true exactly when bytes changed under an
    already-running process -- the supported launcher consumes that by starting
    the host after this call, never by hot-replacing a loaded module.
    """
    from saipen_engine.runtime_bootstrap import (
        CanonicalSourceUnproven,
        check_freshness,
        prelaunch,
        run_bootstrap,
    )

    adapter: str | None = None
    mode: str | None = None
    no_resync = False
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in ("--check-freshness", "--check"):
            mode = mode or "freshness"
            index += 1
        elif token == "--bootstrap":
            mode = mode or "bootstrap"
            index += 1
        elif token == "--prelaunch":
            mode = "prelaunch"
            index += 1
        elif token == "--no-resync":
            no_resync = True
            index += 1
        elif token == "--adapter" and index + 1 < len(tokens):
            adapter = tokens[index + 1]
            index += 2
        elif token.startswith("--adapter="):
            adapter = token.split("=", 1)[1]
            index += 1
        else:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": (
                        "runtime install flags are --prelaunch [--adapter ID] [--no-resync], "
                        "--bootstrap and --check-freshness; surplus: " + token
                    ),
                },
                as_json,
            )
            return 2
    if adapter is not None and not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", adapter):
        _emit(
            {"ok": False, "code": "VALIDATION_FAILED", "detail": "invalid --adapter id"},
            as_json,
        )
        return 2
    if adapter is not None and mode != "prelaunch":
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "--adapter applies only to runtime --prelaunch",
            },
            as_json,
        )
        return 2
    if no_resync and mode != "prelaunch":
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "--no-resync applies only to runtime --prelaunch",
            },
            as_json,
        )
        return 2
    try:
        if mode == "prelaunch":
            payload = prelaunch(adapter, resync=not no_resync)
        elif mode == "bootstrap":
            payload = run_bootstrap()
        else:
            payload = check_freshness()
    except CanonicalSourceUnproven as exc:
        _emit(
            {"ok": False, "code": "CANONICAL_RUNTIME_SOURCE_UNPROVEN", "detail": str(exc)},
            as_json,
        )
        return 1
    _emit(payload, as_json)
    return 0 if payload.get("ok", True) else 1


#: T-1424: the host-bootstrap diagnostic verb and its subcommands. `bootstrap`
#: is the whole resolver; `activation` is the narrower contract question.
_HOST_BOOTSTRAP_SUBCOMMANDS = ("bootstrap", "activation")


def _host_command(tokens: list[str], project_root_opt: str | None, as_json: bool) -> int:
    """`saipen host bootstrap|activation [--host ID] [--project-root PATH]`.

    Read-only. Answers whether THIS host can reach a canonical SAIPEN runtime
    for THIS project, and when it cannot, names the exact leg of the chain that
    broke. It never installs, never scans disks and never guesses a path: every
    candidate comes from SAIPEN-controlled state. Exit 0 only on a green
    binding (`HOST_BOOTSTRAP_BOUND` / `ACTIVATION_PRESENT`); every other verdict
    exits 2 so a host branch can gate product work on it.
    """
    from saipen_engine import host_bootstrap

    sub = tokens[0]
    host: str | None = None
    root_opt = project_root_opt
    command: list[str] = []
    # T-1684: an option operand spelled `--` is data, not the transport boundary.
    values = _option_value_positions(tokens)
    cut = next((index for index, token in enumerate(tokens)
                if token == "--" and index not in values), None)
    if sub == "entry" and cut is not None:
        tokens, command = tokens[:cut], tokens[cut + 1 :]
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token == "--host" and index + 1 < len(tokens):
            host = tokens[index + 1]
            index += 2
        elif token.startswith("--host="):
            host = token.split("=", 1)[1]
            index += 1
        elif token == "--project-root" and index + 1 < len(tokens):
            root_opt = tokens[index + 1]
            index += 2
        elif token.startswith("--project-root="):
            root_opt = token.split("=", 1)[1]
            index += 1
        else:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": (
                        "host bootstrap accepts --host ID and --project-root PATH; "
                        "surplus: " + token
                    ),
                },
                as_json,
            )
            return 2
    start = None if root_opt else Path.cwd().resolve()
    if sub == "entry":
        return _host_entry(command, host, root_opt, start, as_json)
    try:
        if sub == "activation":
            resolved = host_bootstrap.resolve_bootstrap(root_opt, host=host, start=start)
            # T-1425 REPAIR 3: the activation contract is asked of the MANAGED
            # PROJECT ROOT (the thing carrying `.saipen/`), never of the
            # resolved install home -- a flattened/installed runtime home has
            # no `.saipen/` of its own and answered NOT_SAIPEN before this.
            # The activation question is answered from the project root
            # whenever one is definite (resolved or explicitly requested), even
            # when the runtime binding itself is unavailable or the host is
            # unsupported; with no project root at all the binding verdict is
            # the truthful answer.
            project_root = resolved.get("project_root") or root_opt
            if project_root:
                payload = host_bootstrap.activation_contract(project_root)
                payload.setdefault("host", resolved.get("host"))
                payload.setdefault("project_root", resolved.get("project_root"))
                payload.setdefault("project_lineage", resolved.get("project_lineage"))
            else:
                payload = resolved
        else:
            payload = host_bootstrap.resolve_bootstrap(root_opt, host=host, start=start)
    except (OSError, ValueError) as exc:  # pragma: no cover - defensive boundary
        _emit(
            {
                "ok": False,
                "code": host_bootstrap.UNAVAILABLE,
                "boundary": host_bootstrap.BOUNDARY_PROJECT,
                "detail": f"{type(exc).__name__}: {exc}",
                "remediation": "re-run from the managed project or pass --project-root",
            },
            as_json,
        )
        return 2
    _emit(payload, as_json)
    return 0 if payload.get("ok") else 2


def _host_entry(
    command: list[str],
    host: str | None,
    root_opt: str | None,
    start: Path | None,
    as_json: bool,
) -> int:
    """`saipen host entry [--host ID] [--project-root PATH] [-- <command>...]`.

    Without a command: the read-only transport resolution (exit 0 only when a
    proven transport is admitted). With one: the thin host runner -- resolve,
    converge a dead `saipen_home` through `rebind-home --auto` when this host
    may mutate, then run `exec_prefix + command` -- the launcher's proven
    interpreter and engine, never a shell that would re-parse the command
    text -- with inherited stdio, and return its exit code. It owns transport
    only; the engine it launches owns every protocol decision, admission
    included.
    """
    import subprocess

    from saipen_engine import entry_resolver as er

    if command[:2] == ["host", "entry"]:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "host entry does not run itself; pass the logical command after --",
            },
            as_json,
        )
        return 2

    def resolve() -> dict:
        return er.resolve_entry(root_opt, host=host, command=command or None, start=start)

    try:
        resolved = resolve()
    except (OSError, ValueError) as exc:  # pragma: no cover - defensive boundary
        _emit(
            {
                "ok": False,
                "code": er.RUNTIME_UNAVAILABLE,
                "detail": f"{type(exc).__name__}: {exc}",
                "next_action": "re-run from the managed project or pass --project-root",
            },
            as_json,
        )
        return 2
    if not command:
        _emit(resolved, as_json)
        return 0 if resolved.get("ok") else 2
    if not resolved.get("exec_prefix") or not resolved.get("command_allowed"):
        if resolved.get("code") == er.HOST_UNSUPPORTED:
            resolved["detail"] = (
                f"{command[0]} is {resolved.get('command_effect')}; this host is not "
                "admitted to mutate, only DIAGNOSTIC commands run here"
            )
        _emit(resolved, as_json)
        return 2

    rebound = None
    if (
        "stale_runtime_binding" in resolved.get("degraded", [])
        and resolved["host_admission"].get("mutation_admitted")
        and command[0] != "rebind-home"
    ):
        proc = subprocess.run(
            [*resolved["exec_prefix"], "rebind-home", "--auto", "--json"],
            cwd=resolved["project_root"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
        )
        try:
            rebound = json.loads(proc.stdout)
        except ValueError:
            rebound = {"ok": False, "code": "REBIND_OUTPUT_INVALID", "detail": proc.stdout[-400:]}
        if rebound.get("ok"):
            resolved = resolve()
            resolved["code"] = er.RUNTIME_REBOUND
            resolved["rebind"] = {k: rebound.get(k) for k in ("code", "event_id", "previous_home")}
        elif rebound.get("code") == "HOME_REQUIRED":
            resolved.update(
                ok=False,
                code=er.HUMAN_REQUIRED,
                rebind={k: rebound.get(k) for k in ("code", "detail")},
                operator_action="name the SAIPEN home: saipen rebind-home <candidate-home-path>",
            )
            _emit(resolved, as_json)
            return 2
        else:
            # Fail open: the proven transport still runs; the refusal is reported.
            resolved["degraded"].append(f"rebind_refused:{rebound.get('code')}")

    summary = {
        key: resolved.get(key)
        for key in ("code", "transport", "argv_prefix", "project_root", "saipen_home", "degraded")
    }
    print("SAIPEN_ENTRY " + json.dumps(summary, ensure_ascii=False), file=sys.stderr, flush=True)
    sys.stdout.flush()
    # Capture and relay instead of handing the child the parent's raw handles:
    # a host that reroutes or replaces the parent's streams (a pipe, a StringIO,
    # a UI console) would otherwise lose every byte the child printed, and its
    # exit code alone would look like a silent success. The relay preserves both
    # streams' bytes and the child's exact exit status.
    child = subprocess.run(
        [*resolved["exec_prefix"], *command], cwd=resolved["project_root"],
        capture_output=True,
    )
    for stream, data in ((sys.stdout, child.stdout), (sys.stderr, child.stderr)):
        if not data:
            continue
        buffer = getattr(stream, "buffer", None)
        if buffer is not None:
            buffer.write(data)
            buffer.flush()
        else:
            stream.write(data.decode("utf-8", "replace"))
            stream.flush()
    return child.returncode


#: T-1327 TARGET D: the exact fields the OpenCode guard requires of EVERY Fleet
#: result before it will read one. A branch that emitted a bare
#: `{ok, code, detail}` -- a grammar refusal, or an unhandled exception that
#: printed nothing at all -- was indistinguishable from a broken runtime, and
#: the guard could only collapse it into FLEET_OUTPUT_INVALID. Every exit from
#: `_fleet_command` now leaves through `_fleet_emit`, so the schema is a
#: property of the command, not of whichever branch happened to be taken.
_FLEET_GUARD_SCHEMA = ("classification", "code", "requires_reissue")


def _fleet_envelope(payload: dict) -> dict:
    """Complete one Fleet record to the guard-required schema without lying."""
    record = dict(payload)
    record.setdefault("ok", False)
    record.setdefault("code", "VALIDATION_FAILED")
    # A record that never classified a project is UNBOUND for the host: it
    # carries no verdict about the project, which is exactly fail-closed.
    record.setdefault("classification", "UNBOUND")
    record.setdefault("requires_reissue", False)
    record.setdefault("recovered", False)
    record.setdefault("recovery_attempts", 0)
    record.setdefault("reason_code", record["code"])
    record.setdefault("reason", record.get("detail") or record["code"])
    return record


def _fleet_emit(payload: dict, as_json: bool) -> None:
    _emit(_fleet_envelope(payload), as_json)


def _init_command(
    args: list[str],
    project_root_opt: str | None,
    agent_opt: str | None,
    as_json: bool,
    dry_run: bool,
) -> int:
    """Canonical INIT: materialize the project this install bootstraps.

    Dispatched before project-root resolution, because INIT runs exactly when
    the root has no `.saipen/` yet. The bytes come from the shipped templates
    through `saipen_engine.init_project`; this wrapper owns only the grammar
    (`--seat`) and the refusal when a project is already there.
    """
    from saipen_engine.init_project import InitRefused, bootstrap_project

    seat = agent_opt or os.environ.get("SAIPEN_AGENT") or "saipen"
    cwd = Path.cwd().resolve()
    if project_root_opt is None:
        from saipen_engine.paths import resolve_project_root

        existing = resolve_project_root(start=cwd)
        if existing.ok and existing.root is not None:
            _emit(
                {
                    "ok": False,
                    "code": "INIT_REFUSED",
                    "detail": (
                        f"a SAIPEN project already governs {cwd}: {existing.root}; "
                        "use that project instead of minting a second .saipen"
                    ),
                },
                as_json,
            )
            return 1
    from saipen_engine.paths import git_worktree_root

    root = (
        Path(project_root_opt).resolve()
        if project_root_opt
        else (git_worktree_root(cwd) or cwd)
    )
    if args:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": (
                    f"init takes no positional arguments; surplus: {' '.join(args)}. "
                    "Name the seat with the global --agent ID."
                ),
            },
            as_json,
        )
        return 2
    if dry_run:
        _emit(
            {
                "ok": True,
                "code": "INIT_PLANNED",
                "project_root": str(root),
                "seat": seat,
                "detail": "nothing written; --dry-run",
            },
            as_json,
        )
        return 0
    try:
        written = bootstrap_project(root, agent=seat)
    except OSError as exc:
        from saipen_engine.host_bootstrap import filesystem_unavailable

        _emit(
            filesystem_unavailable(root, exc, stage="before_admission", operation="init"), as_json
        )
        return 1
    except InitRefused as exc:
        payload = {"ok": False, "code": "INIT_REFUSED", "detail": str(exc)}
        extra = getattr(exc, "payload", {}) or {}
        if extra.get("access"):
            payload["access"] = extra["access"]
            payload["access_code"] = extra.get("code")
            payload["operator_required"] = bool(extra["access"].get("operator_required"))
        _emit(payload, as_json)
        return 1
    payload = {"ok": True, "code": "INIT_COMPLETED", **written}
    payload["route"] = "saipen start '<the first goal>'"
    # SRC-136: a genuinely new user has no mailbox, and nothing else in the
    # first turn would ever create one -- the turn-entry read would just say
    # NOT_CONFIGURED forever. Attach the per-user default when SAIMAIL is
    # installed and no binding exists yet. An attachment, never a dependency:
    # any refusal lands in `mailbox` as data and INIT still succeeds.
    import shutil

    from saipen_engine import mailbox

    if mailbox.bound_workspace() is None and shutil.which(mailbox.EXECUTABLE):
        payload["mailbox"] = mailbox.provision(root, seat)
    else:
        payload["mailbox"] = {
            "ok": False,
            "code": "MAILBOX_ATTACH_SKIPPED",
            "detail": "a mailbox is already bound or SAIMAIL is not installed",
        }
    _emit(payload, as_json)
    return 0


def _fleet_command(
    args: list[str], project_root_opt: str | None, as_json: bool, dry_run: bool
) -> int:
    """Closed Fleet CLI grammar; dispatch before ordinary root resolution.

    Wrapped so that NO failure mode of the engine below can reach the host as
    empty stdout: an unexpected exception is a bounded, schema-complete
    `FLEET_INTERNAL_ERROR` record, which the guard can refuse deliberately
    instead of misreading as an invalid contract.
    """
    try:
        return _fleet_command_inner(args, project_root_opt, as_json, dry_run)
    except Exception as exc:  # the boundary IS the contract: never empty stdout
        _fleet_emit(
            {
                "ok": False,
                "code": "FLEET_INTERNAL_ERROR",
                "detail": f"{type(exc).__name__}: {exc}"[:512],
            },
            as_json,
        )
        return 1


def _fleet_command_inner(
    args: list[str], project_root_opt: str | None, as_json: bool, dry_run: bool
) -> int:
    from saipen_engine.fleet import preflight, prepare, scan

    if len(args) < 2 or args[1] not in ("preflight", "scan", "prepare"):
        _fleet_emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "use fleet preflight|scan|prepare",
            },
            as_json,
        )
        return 2
    verb = args[1]
    options: dict[str, str] = {}
    roots: list[str] = []
    require_binding = False
    index = 2
    while index < len(args):
        key = args[index]
        if key == "--require-binding":
            if require_binding:
                _fleet_emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": "duplicate fleet option: --require-binding",
                    },
                    as_json,
                )
                return 2
            require_binding = True
            index += 1
            continue
        if key not in (
            "--root",
            "--cwd",
            "--host-root",
            "--host-lineage",
            "--attempted-condition",
        ) or index + 1 >= len(args):
            _fleet_emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "unknown or incomplete fleet option: " + key,
                },
                as_json,
            )
            return 2
        value = args[index + 1]
        if value.startswith("--") or not value.strip():
            _fleet_emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "fleet option has no value: " + key,
                },
                as_json,
            )
            return 2
        if key == "--root":
            roots.append(value)
        elif key in options:
            _fleet_emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "duplicate fleet option: " + key,
                },
                as_json,
            )
            return 2
        else:
            options[key] = value
        index += 2
    if verb == "scan":
        if (
            project_root_opt
            or dry_run
            or require_binding
            or any(key != "--root" for key in options)
        ):
            _fleet_emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "fleet scan accepts only repeated --root absolute paths",
                },
                as_json,
            )
            return 2
        result = scan(roots)
        _fleet_emit(result, as_json)
        return 0 if result.get("ok") else 2
    if roots or (verb == "prepare" and dry_run):
        _fleet_emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "fleet preflight/prepare do not accept --root; prepare is not a dry-run",
            },
            as_json,
        )
        return 2
    if verb == "preflight" and "--attempted-condition" in options:
        _fleet_emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "attempted condition applies only to fleet prepare",
            },
            as_json,
        )
        return 2
    kwargs = {
        "explicit_root": project_root_opt,
        "host_root": options.get("--host-root"),
        "host_lineage": options.get("--host-lineage"),
        "require_binding": require_binding,
    }
    start = options.get("--cwd") or Path.cwd()
    result = (
        preflight(start, **kwargs)
        if verb == "preflight"
        else prepare(start, **kwargs, attempted_condition=options.get("--attempted-condition"))
    )
    if verb == "preflight":
        result = {**result, "ok": True, "code": result["classification"], "read_only": True}
    _fleet_emit(result, as_json)
    return 0 if result.get("ok") else 1


def unconsumed_quote_span(tokens: list[str]) -> tuple[int, int] | None:
    """``(first, last)`` argv indexes of one quoted text no shell consumed.

    T-1513. A working shell removes the quotes that group a text and hands
    the program ONE argument. When an extra layer does not honour them --
    measured: Git Bash `cmd //c` with backslash-escaped quotes -- the program
    receives words instead: one opening with an unpaired `"`, a later one
    closing with it. No shell that delivered the text whole produces that
    pair, so it is transport damage, never content.
    """
    for first, token in enumerate(tokens):
        if not token.startswith('"') or token.count('"') % 2 == 0:
            continue
        for last in range(first + 1, len(tokens)):
            if tokens[last].endswith('"') and tokens[last].count('"') % 2 == 1:
                return first, last
    return None


def _run_cli_compound(segments: list[list[str]], *, global_args: list[str], as_json: bool) -> int:
    """Dispatch each decoded argv segment through the same canonical CLI.

    No segment is passed through a shell or reconstructed by splitting text.
    The default CMD-COMPOUND-01 stop policy is reflected in every segment's
    disposition, including later segments that were never run.
    """
    outcomes: list[dict] = []
    final_code = 0
    for index, segment in enumerate(segments):
        command_name = segment[0]
        if final_code:
            outcomes.append({"index": index, "command": command_name, "disposition": "NOT_RUN"})
            if not as_json:
                print(f"NOT_RUN [{index + 1}]: {command_name}")
            continue
        if as_json:
            captured = StringIO()
            with redirect_stdout(captured):
                code = main([*global_args, "--json", *segment])
            raw = captured.getvalue().strip()
            try:
                result = json.loads(raw)
            except json.JSONDecodeError:
                result = {"ok": False, "code": "NON_JSON_SEGMENT_OUTPUT"}
                code = code or 1
            outcomes.append(
                {
                    "index": index,
                    "command": command_name,
                    "disposition": "SUCCEEDED" if code == 0 else "FAILED",
                    "exit_code": code,
                    "result": result,
                }
            )
        else:
            print(f"SEGMENT [{index + 1}]: {command_name}")
            code = main([*global_args, *segment])
            print(f"DISPOSITION [{index + 1}]: {'SUCCEEDED' if code == 0 else 'FAILED'}")
            outcomes.append(
                {
                    "index": index,
                    "command": command_name,
                    "disposition": "SUCCEEDED" if code == 0 else "FAILED",
                    "exit_code": code,
                }
            )
        final_code = code
    if as_json:
        print(
            json.dumps(
                {"ok": final_code == 0, "code": "COMPOUND_RESULT", "segments": outcomes},
                ensure_ascii=False,
            )
        )
    return final_code


#: Canonical EXEC-RESPONSE-01 field name -> the `OperationalBoundary` kwarg.
#: `render` accepts either spelling; see the note at the render branch.
_RENDER_FIELD_ALIASES = {
    "STATUS": "status",
    "RESULT": "result",
    "BLOCKER": "blocker",
    "OPERATOR ACTION": "operator_action",
    "NEXT EXACT ACTION": "next_exact_action",
    "VALIDATION": "validation",
    "EFFICIENCY": "efficiency",
    "DETAILS": "details",
}


def _flag_value(args: list[str], flag: str) -> str | None:
    """The value after `flag`, or None. Raises when the flag has no value."""
    if flag not in args:
        return None
    index = args.index(flag)
    if index + 1 >= len(args):
        raise ValueError(f"{flag} needs a value")
    return args[index + 1]


def _admission_context(args: list[str], project_root_opt: str | None):
    """The session facts a host transport observed, or None without a session.

    The owner infers none of them: session, host, model and the diagnostic
    authority/home roots arrive as flags; the provider is the runtime's own
    environment observation unless a carrier names one.
    """
    from saipen_engine import protocol_admission as pa

    session = _flag_value(args, "--admission-session") or _flag_value(args, "--session")
    if not session:
        return None
    host = _flag_value(args, "--host")
    if not host:
        raise ValueError("--host is required with a session")
    root = None
    if project_root_opt:
        candidate = Path(project_root_opt).resolve()
        root = candidate if (candidate / ".saipen" / "STATE.md").is_file() else None
    authority = _flag_value(args, "--authority-root")
    home = _flag_value(args, "--home")
    # `--event-cwd` is the directory the host session is really in: the binding
    # owner judges project carriers against it. `--runtime` is a diagnostic
    # endpoint for test carriers, like `--home` and `--authority-root`.
    event_cwd = _flag_value(args, "--event-cwd")
    runtime = _flag_value(args, "--runtime")
    return pa.Context(
        project_root=root,
        session_id=session,
        host=host,
        model=_flag_value(args, "--model"),
        provider=_flag_value(args, "--provider") or pa.provider_fingerprint(),
        authority_root=Path(authority) if authority else None,
        home=Path(home) if home else None,
        event_cwd=Path(event_cwd) if event_cwd else None,
        runtime=Path(runtime) if runtime else None,
    )


def _admission_cli(args: list[str], as_json: bool, project_root_opt: str | None) -> int:
    """`saipen admission status|check|establish|invalidate|matrix` (PROTOCOL-ADMISSION-01).

    `status` and `check` are read-only. `establish` and `invalidate` are host
    transport operations: the transport gate lives in the write boundary
    (`saipen_engine.protocol_admission`), so this wrapper enforces nothing of
    its own and a direct Python call is refused by the same authority.
    """
    from saipen_engine import protocol_admission as pa
    from saipen_engine.chat_style import (
        StyleContractError,
        compile_style_contract,
        contract_summary,
    )

    verbs = (
        "status", "check", "establish", "invalidate", "matrix", "table",
        "doctor", "saituls", "src078"
    )
    if len(args) < 2 or args[1] not in verbs:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "use: saipen admission " + "|".join(verbs) + " --session S --host H "
                "[--model M] [--provider P] [--project-root PATH]",
            },
            as_json,
        )
        return 2
    verb = args[1]
    if verb in ("doctor", "saituls", "src078"):
        project_root = (
            Path(project_root_opt).resolve() if project_root_opt else Path.cwd().resolve()
        )
        return _admission(project_root, args[1:], as_json)
    try:
        if verb == "matrix":
            _emit(
                {"ok": True, "code": "ADMISSION_MATRIX", "matrix": pa.capability_matrix()}, as_json
            )
            return 0
        if verb == "table":
            # The decision table as data: every registered failure and what
            # each admission mode does with it (HOST-INTEGRATION-01).
            _emit({"ok": True, "code": "ADMISSION_TABLE", **pa.decision_table()}, as_json)
            return 0
        ctx = _admission_context(args[2:], project_root_opt)
        if ctx is None:
            raise ValueError("--session is required")
        if verb == "invalidate":
            result = pa.invalidate(
                ctx.project_root,
                ctx.session_id,
                _flag_value(args, "--reason") or "",
                host=ctx.host,
                model=ctx.model,
                provider=ctx.provider,
                authority_root=ctx.authority_root,
                home=ctx.home,
                runtime=ctx.runtime,
            )
            if not result.get("ok"):
                _emit(
                    {
                        "ok": False,
                        "code": result.get("code") or pa.CODE_TRANSPORT_REQUIRED,
                        "detail": (
                            "`admission invalidate` writes runtime evidence and is gated by the "
                            "canonical write boundary: "
                            + str(result.get("detail") or "transport capability did not verify")
                        ),
                    },
                    as_json,
                )
                return 1
            _emit(
                {"ok": True, "code": "ADMISSION_INVALIDATED", "removed": result.get("removed")},
                as_json,
            )
            return 0
        verdict = (
            pa.establish(ctx, fresh="--fresh" in args[2:])
            if verb == "establish"
            else pa.evaluate(ctx)
        )
        # The policy the verdict was decided under travels with it, so a
        # transport and a diagnostic never have to guess why a state permits.
        verdict.setdefault("mode", pa.admission_mode(ctx))
        contract_text = None
        if verdict["permitted"] and verdict["applies"]:
            try:
                contract_text = contract_summary(
                    compile_style_contract(pa.read_authority(ctx, "STYLE.md") or "")
                )["context"]
            except StyleContractError:
                contract_text = None
        _emit(
            {
                "ok": verdict["permitted"],
                **{k: v for k, v in verdict.items() if k != "code"},
                "code": verdict["code"] or "ADMISSION_CURRENT",
                "diagnostic": None if verdict["permitted"] else pa.diagnostic(verdict),
                "contract": contract_text,
            },
            as_json,
        )
        return 0 if verdict["permitted"] else 1
    except ValueError as exc:
        _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": str(exc)}, as_json)
        return 2


def _install_surface_writer(args: list[str]) -> str | None:
    """The install-surface WRITER `args` names, as the operator would spell it.

    T-1747: these commands dispatch before a project is resolved, which is
    also before `--dry-run` used to be looked at, so the flag was parsed and
    then dropped. `host repair` answers a dry run with its plan; the writers
    named here have no plan to show and refuse, because a refusal writes
    nothing and a silent run does.
    """
    if len(args) >= 2 and args[0] == "host":
        action = args[2] if len(args) >= 3 and not args[2].startswith("--") else "status"
        if args[1] in ("machine", "launcher") and action != "status":
            return f"host {args[1]} {action}"
    if args and args[0] == "runtime":
        for flag in ("--prelaunch", "--bootstrap"):
            if flag in args[1:]:
                return "runtime " + flag
    return None


def _host_integration_command(tokens: list[str], as_json: bool, dry_run: bool = False) -> int:
    """`saipen host doctor|repair|mode` (HOST-INTEGRATION-01, T-1624).

    The operator surface of host integration, and the only one: `doctor` reads
    every registered host and says in one view what is installed, what is
    healthy and what the next action is; `repair` brings installed hosts back to
    the canonical generation and restores the authority service; `mode` shows
    or sets the admission policy (`strict`, `degraded`, or `default` to remove
    the operator's choice). None of them needs a SAIPEN project, none touches
    one, and ordinary use of a host never needs any of them: the prompt
    boundary recovers by itself and degrades truthfully when it cannot.
    """
    from saipen_engine import host_integration

    sub = tokens[0]
    rest = tokens[1:]
    home = None
    host = None
    profile = None
    positional: list[str] = []
    index = 0
    while index < len(rest):
        token = rest[index]
        if token in ("--home", "--host", "--profile") and index + 1 < len(rest):
            if token == "--home":
                home = Path(rest[index + 1])
            elif token == "--host":
                host = rest[index + 1]
            else:
                profile = Path(rest[index + 1])
            index += 2
        elif token.startswith("--"):
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": (f"host {sub} accepts --host ID, --home PATH and --profile PATH; "
                               f"surplus: {token}"),
                },
                as_json,
            )
            return 2
        else:
            positional.append(token)
            index += 1
    try:
        if profile is not None and (host != "claude" or sub not in ("doctor", "repair")):
            raise ValueError("--profile requires host doctor or repair with --host claude")
        if sub == "doctor":
            report = host_integration.doctor(home=home, only=host, profile=profile)
            _emit_host_report(report, as_json)
            return 0 if report.get("ok") else 1
        if sub == "repair" and dry_run:
            # T-1747: the plan IS the doctor's report -- repair acts on exactly
            # the hosts it lists under `needs_action`. Nothing is installed,
            # stopped or started.
            report = host_integration.doctor(home=home, only=host, profile=profile)
            report = {
                **report,
                "code": "DRY_RUN_PLAN",
                "dry_run": True,
                "would_repair": list(report.get("needs_action") or []),
                "detail": "no install, no authority restart, no machine runtime write",
            }
            _emit_host_report(report, as_json)
            if not as_json:
                print("DRY RUN: " + report["detail"])
            return 0 if report.get("ok") else 1
        if sub == "repair":
            report = host_integration.repair(home=home, only=host, profile=profile)
            _emit_host_report(report, as_json)
            return 0 if report.get("ok") else 1
        if dry_run and positional:
            # Refused here, where the value is known whatever came before it:
            # `host mode --home X strict` names its value third.
            raise ValueError(
                f"--dry-run is not available for `host mode {positional[0]}`: it changes "
                "this machine's admission policy and has no plan-only form. Nothing was "
                "written. The read-only view is host mode without a value"
            )
        report = host_integration.mode(positional[0] if positional else None, home=home)
        _emit(report, as_json)
        return 0 if report.get("ok") else 2
    except (OSError, ValueError) as exc:
        _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": str(exc)}, as_json)
        return 2


def _host_machine_command(tokens: list[str], as_json: bool) -> int:
    """`saipen host machine [status|install|remove]` (T-1647, SRC-188).

    The machine-scoped runtime: one read-only projection of this runtime that
    every account on the machine can execute, for the account that can open a
    managed project and cannot read the operator's own install. `status` is
    read-only and is the readiness an account manager consumes
    (`saipen_runtime_ready`); `install` projects the runtime that is running
    this command and is idempotent; `remove` deletes it. None of them needs a
    project.
    """
    from saipen_engine import machine_runtime

    rest = list(tokens)
    action = rest.pop(0) if rest and not rest[0].startswith("--") else "status"
    target: Path | None = None
    python: str | None = None
    bundle: bool | None = None
    index = 0
    while index < len(rest):
        token = rest[index]
        if token in ("--root", "--python") and index + 1 < len(rest):
            if token == "--root":
                target = Path(rest[index + 1])
            else:
                python = rest[index + 1]
            index += 2
        elif token in ("--bundle-python", "--no-bundle-python"):
            bundle = token == "--bundle-python"
            index += 1
        else:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": (
                        "host machine accepts status|install|remove with --root PATH, "
                        f"--python PATH and --bundle-python|--no-bundle-python; surplus: {token}"
                    ),
                },
                as_json,
            )
            return 2
    source = Path(__file__).resolve().parents[1]
    try:
        if action == "status":
            report = machine_runtime.status(target, canonical=source)
        elif action == "install":
            report = machine_runtime.install(source, target, python=python, bundle_python=bundle)
        elif action == "remove":
            report = machine_runtime.remove(target)
        else:
            report = {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": f"host machine has no action {action!r}; use status, install or remove",
            }
    except (OSError, ValueError) as exc:
        report = {"ok": False, "code": "VALIDATION_FAILED", "detail": str(exc)}
    if not report.get("ok") and not report.get("detail") and report.get("reasons"):
        report = {**report, "detail": "; ".join(str(item) for item in report["reasons"][:4])}
    _emit(report, as_json)
    return 0 if report.get("ok") else 1


def _host_launcher_command(tokens: list[str], as_json: bool) -> int:
    """`saipen host launcher [status|install|remove]` (T-1678, SRC-192).

    The `saipen` a shell finds on PATH, owned: `install` writes both launchers
    for the canonical engine into the first declared per-user directory PATH
    already names and records them; `remove` deletes only launchers still as
    written; `status` is read-only. PATH itself is never edited. None of them
    needs a project; the installer runs `install` and `host repair` refreshes.
    """
    from saipen_engine import host_integration, path_launcher
    from saipen_engine.runtime_bootstrap import CanonicalSourceUnproven, canonical_source_root

    rest = list(tokens)
    action = rest.pop(0) if rest and not rest[0].startswith("--") else "status"
    home: Path | None = None
    python: str | None = None
    index = 0
    while index < len(rest):
        token = rest[index]
        if token in ("--home", "--python") and index + 1 < len(rest):
            if token == "--home":
                home = Path(rest[index + 1])
            else:
                python = rest[index + 1]
            index += 2
        else:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": (
                        "host launcher accepts status|install|remove with --home PATH and "
                        f"--python PATH; surplus: {token}"
                    ),
                },
                as_json,
            )
            return 2
    try:
        canonical = canonical_source_root(host_integration.source_root())
    except CanonicalSourceUnproven:
        canonical = None
    engine = host_integration.launcher_engine(canonical)
    try:
        if action == "status":
            report = path_launcher.status(engine, home)
        elif action == "install" and canonical is None:
            report = {
                "ok": False,
                "code": "CANONICAL_RUNTIME_SOURCE_UNPROVEN",
                "detail": "no proven source engine for a PATH launcher to run",
            }
        elif action == "install":
            report = path_launcher.install(engine, home, python=python)
        elif action == "remove":
            report = path_launcher.remove(home)
        else:
            report = {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": f"host launcher has no action {action!r}; use status, install or remove",
            }
    except (OSError, ValueError) as exc:
        report = {"ok": False, "code": "VALIDATION_FAILED", "detail": str(exc)}
    if not report.get("ok") and not report.get("detail") and report.get("reasons"):
        report = {**report, "detail": "; ".join(str(item) for item in report["reasons"][:4])}
    _emit(report, as_json)
    return 0 if report.get("ok") else 1


def _host_instructions_command(
    tokens: list[str], project_root_opt: str | None, as_json: bool, dry_run: bool
) -> int:
    """`saipen host instructions [status|repair] [--project-root PATH]` (T-1654).

    The SAIPEN block inside the project's OWN instruction file (`AGENTS.md`
    and its siblings). `status` is read-only: it names a block of another
    generation and the one repair. `repair` rewrites only the bytes from
    marker to marker and never creates a block. Neither reads or writes
    project memory, so both answer for a project whose runtime binding is
    broken -- the condition a stale block produces.
    """
    from saipen_engine import project_block

    action = tokens[0] if tokens else "status"
    if action not in ("status", "repair") or len(tokens) > 1:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": (
                    "host instructions accepts status|repair with --project-root PATH; "
                    f"surplus: {' '.join(tokens[1:] if action in ('status', 'repair') else tokens)}"
                ),
            },
            as_json,
        )
        return 2
    resolved = resolve_project_root(
        Path.cwd().resolve(),
        explicit=project_root_opt,
        authority="observe" if action == "status" else "mutation",
    )
    if resolved.root is None:
        _emit(
            {
                "ok": False,
                "code": getattr(resolved, "code", None) or project_block.NOT_SAIPEN,
                "detail": resolved.source,
            },
            as_json,
        )
        return 3
    # The repair writes a file of the project, so a session declared
    # read-only is refused exactly as for every other project mutation.
    if action == "repair" and not dry_run and _negotiate_capability(resolved.root) == "read-only":
        return _capability_refusal(as_json)
    try:
        if action == "status":
            report = project_block.status(resolved.root)
        else:
            report = project_block.repair(resolved.root, dry_run=dry_run)
    except (OSError, ValueError) as exc:
        report = {"ok": False, "code": project_block.CODE_FAILED, "detail": str(exc)}
    _emit(report, as_json)
    return 0 if report.get("ok") else 1


def _emit_host_report(report: dict, as_json: bool) -> None:
    """JSON as data; otherwise the compact view a person reads."""
    if as_json:
        _emit(report, True)
        return
    from saipen_engine import host_integration

    print(host_integration.render(report))


def _overflow_with_home(overflow: dict | None, project_root_opt: str | None) -> dict | None:
    """The overflow diagnostic plus whether its original is already kept."""
    if not isinstance(overflow, dict):
        return None
    preserved = None
    if project_root_opt:
        preserved = (Path(project_root_opt).resolve() / str(overflow.get("detail_ref"))).is_file()
    return {**overflow, "preserved": preserved}


def _response_cli(args: list[str], as_json: bool, project_root_opt: str | None) -> int:
    """Single read-only renderer/checker for host operational handbacks."""
    from saipen_engine.response_surface import (
        DETAIL_MODE_NONE,
        DETAIL_MODES,
        OperationalBoundary,
        detail_mode_for_request,
        render_boundary,
        response_errors,
        canonical_facts,
        digest_from_facts,
        reason_for_request,
        human_response_authority,
    )

    # SRC-190: the checkpoint is Estonian or Russian text, and a pipe on a host
    # whose locale is not UTF-8 refused to carry it -- the one command that
    # produces the operator checkpoint answered RESPONSE_FACT_INVALID there
    # unless `--json` had already switched the stream. Every form writes UTF-8.
    if hasattr(sys.stdout, "reconfigure"):
        with suppress(OSError, ValueError):
            sys.stdout.reconfigure(encoding="utf-8")

    if len(args) >= 2 and args[1] == "preserve":
        # The lossless home of a reply the gate refused: whoever replaces the
        # reply with the compact form stores the original first.
        from saipen_engine.response_surface import preserve_rejected

        if "--stdin" not in args[2:] or not project_root_opt:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "use: saipen response preserve --stdin --project-root ROOT",
                },
                as_json,
            )
            return 2
        _preserve_root = Path(project_root_opt).resolve()
        if _negotiate_capability(_preserve_root) == "read-only":
            return _capability_refusal(as_json)
        _preserve_bytes = getattr(sys.stdin, "buffer", None)
        _preserve_text = (
            _preserve_bytes.read().decode("utf-8-sig", errors="replace")
            if _preserve_bytes is not None
            else sys.stdin.read()
        )
        try:
            _preserved = preserve_rejected(_preserve_root, _preserve_text)
        except (OSError, ValueError) as exc:
            _preserved = {"ok": False, "code": "VALIDATION_FAILED", "detail": str(exc)[:300]}
        _emit(_preserved, as_json)
        return 0 if _preserved.get("ok") else 1

    if len(args) >= 2 and args[1] == "digest":
        if not project_root_opt:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "response digest requires --project-root",
                },
                as_json,
            )
            return 2
        try:
            reason = args[args.index("--reason") + 1] if "--reason" in args else "final"
            if reason not in ("final", "stop", "status", "summary", "safety"):
                raise ValueError("unknown response reason")
            from saipen_engine.chat_style import running_style_contract

            captured = StringIO()
            with redirect_stdout(captured):
                result = _status(Path(project_root_opt).resolve(), True)
            if result:
                raise ValueError("canonical status unavailable")
            facts = canonical_facts(
                Path(project_root_opt).resolve(), status=json.loads(captured.getvalue())
            )
            text = digest_from_facts(
                facts, reason=reason, language=running_style_contract().reply_language or "et"
            )
            if as_json:
                _emit(
                    {
                        "ok": True,
                        "code": "RESPONSE_RENDERED",
                        "text": text,
                        "reason": reason,
                        "emit": bool(text),
                    },
                    True,
                )
            else:
                print(text, end="\n" if text else "")
            return 0
        except (ValueError, OSError, IndexError) as exc:
            _emit({"ok": False, "code": "RESPONSE_FACT_INVALID", "detail": str(exc)[:160]}, as_json)
            return 1

    if len(args) >= 2 and args[1] in {"policy", "intermediate"}:
        from saipen_engine.hush import for_request, intermediate_verdict

        def option(name, default=""):
            if name not in args:
                return default
            pos = args.index(name)
            if pos + 1 >= len(args):
                raise ValueError(f"{name} needs a value")
            return args[pos + 1]

        try:
            request = option("--request")
            if args[1] == "policy":
                result = {"ok": True, "code": "EXECUTION_POLICY", **for_request(request).describe()}
            else:
                if "--stdin" not in args:
                    raise ValueError("response intermediate requires --stdin")
                stream = getattr(sys.stdin, "buffer", None)
                text = stream.read().decode("utf-8-sig") if stream is not None else sys.stdin.read()
                result = intermediate_verdict(
                    text, request=request, kind=option("--kind", "progress")
                )
        except (ValueError, UnicodeError) as exc:
            result = {"ok": False, "code": "VALIDATION_FAILED", "detail": str(exc)}
        _emit(result, as_json)
        return 0 if result.get("ok") else 1

    if len(args) >= 2 and args[1] == "style":
        # T-1558: the chat contract as machine data, generated from the running
        # STYLE.md so a host hook injects the document, not a copy of it.
        from saipen_engine.chat_style import contract_summary, running_style_contract

        _emit(
            {"ok": True, "code": "STYLE_CONTRACT", **contract_summary(running_style_contract())},
            as_json,
        )
        return 0

    if len(args) < 2 or args[1] not in {"render", "check"} or "--stdin" not in args[2:]:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": (
                    "use: saipen response style | saipen response digest --project-root "
                    "ROOT | saipen response preserve --stdin --project-root ROOT | "
                    "saipen response render|check --stdin "
                    "[--eligible-next|--auto-eligibility|--classify] "
                    f"[--detail-mode {'|'.join(DETAIL_MODES)}] [--request <user text>]"
                ),
            },
            as_json,
        )
        return 2
    # T-1558: a host hook writes UTF-8. Decoding the pipe with the locale
    # (cp1251 on the operator's Windows host) turned every Estonian diacritic
    # into a Cyrillic letter and made correct Estonian read as Russian. Text
    # stream stand-ins (no `.buffer`) keep their own decoding.
    _stdin_bytes = getattr(sys.stdin, "buffer", None)
    source = (
        _stdin_bytes.read().decode("utf-8-sig", errors="replace")
        if _stdin_bytes is not None
        else sys.stdin.read()
    )
    try:
        current_validation = None
        current_phase = None
        current_idle_disposition = None
        current_task = None
        current_blocker = None
        operator_due = False
        executable_action_remains = "--eligible-next" in args[2:]
        # T-1556 #1: authorization is transported, never inferred from the text
        # being checked. `--detail-mode` is the explicit machine fact; `--request`
        # carries the HUMAN's ingress and the canonical owner classifies it. With
        # neither, DETAILS is forbidden -- the closed default.
        detail_mode = DETAIL_MODE_NONE
        human_request = ""
        request_authority = None
        if "--detail-mode" in args[2:]:
            index = args[2:].index("--detail-mode")
            if index + 1 >= len(args) - 2:
                raise ValueError("--detail-mode needs a value")
            detail_mode = args[3 + index]
            if detail_mode not in DETAIL_MODES:
                raise ValueError(
                    f"unknown --detail-mode {detail_mode!r}; the closed set is "
                    + ", ".join(DETAIL_MODES)
                )
        elif "--request" in args[2:]:
            index = args[2:].index("--request")
            if index + 1 >= len(args) - 2:
                raise ValueError("--request needs the human's request text")
            human_request = args[3 + index]
            from saipen_engine.operator_task import witness

            witnessed = witness(human_request, root=project_root_opt)
            request_authority = witnessed if not witnessed.get("code") else None
            detail_mode = (
                detail_mode_for_request(human_request)
                if human_response_authority(
                    human_request, request_authority, root=project_root_opt,
                )
                else DETAIL_MODE_NONE
            )
        if project_root_opt:
            root = Path(project_root_opt).resolve()
            if not (root / ".saipen" / "STATE.md").is_file():
                raise ValueError("response checker project root has no canonical STATE")
            captured = StringIO()
            with redirect_stdout(captured):
                status_code = _status(root, True)
            if status_code:
                raise ValueError("canonical status unavailable for response gate")
            status_payload = json.loads(captured.getvalue())
            current_validation = (status_payload.get("conformance_status") or {}).get("status")
            if not isinstance(current_validation, str) or not current_validation:
                raise ValueError("current conformance authority unavailable for response gate")
            current_phase = status_payload.get("phase")
            current_task = status_payload.get("task")
            current_blocker = status_payload.get("blocker")
            automation = status_payload.get("automation") or {}
            current_idle_disposition = automation.get("disposition")
            # T-1553: `OPERATOR_ACTION_DUE` is not one of the six closed
            # dispositions, so comparing against it here was dead code that
            # always read False -- the gate could then never accept an
            # OPERATOR ACTION on an operational turn, and a fresh INIT project
            # (where the human owes the first goal) had no valid handback at
            # all. The automation projection owns the answer; read its field.
            operator_due = bool(automation.get("operator_action_due"))
            if "--auto-eligibility" in args[2:]:
                executable_action_remains = bool(
                    automation.get("disposition") == "CONTINUE" and automation.get("next_command")
                )
        elif "--auto-eligibility" in args[2:]:
            raise ValueError("--auto-eligibility requires --project-root")
        if "--classify" in args[2:]:
            # T-1551: the host final-response gate. ONE classifier in the
            # canonical authority decides whether EXEC-RESPONSE-01 governs
            # the text at all, then delegates every structural rule to
            # `response_errors`. Host adapters transport; they never restate
            # the schema. Only `check` classifies.
            if args[1] != "check":
                raise ValueError("--classify is only valid with `saipen response check`")
            from saipen_engine.cold_recovery import auto_recall
            from saipen_engine import protocol_admission as _pa
            from saipen_engine.chat_style import (
                StyleContractError,
                compile_style_contract,
                contract_summary,
            )
            from saipen_engine.response_surface import (
                CLASS_ADMISSION_BLOCKED,
                CLASS_ORDINARY_CHAT,
                CLASS_VALID_BOUNDARY,
                gate_final_response,
            )

            decision = "ORDINARY"
            if project_root_opt:
                recall = auto_recall(Path(project_root_opt).resolve(), None)
                decision = str((recall.get("turn") or {}).get("decision") or "ORDINARY")
            # PROTOCOL-ADMISSION-01: the chain is binding -> ADMISSION ->
            # EXEC-RESPONSE -> chat style, and the first failing layer decides.
            # Admission is consulted only when the host supplied a session AND
            # its registry claim says it can enforce it; otherwise the layer is
            # reported NOT_CONSULTED / NOT_ENFORCEABLE, never passed as admitted.
            admission_ctx = _admission_context(args[2:], project_root_opt)
            admission_verdict = None
            consulted = False
            skip_reason = "NOT_CONSULTED"
            if admission_ctx is not None:
                if _pa.consulted(admission_ctx):
                    admission_verdict = _pa.evaluate(admission_ctx)
                    consulted = True
                else:
                    skip_reason = "NOT_ENFORCEABLE"
            contract = None
            blocked = consulted and not admission_verdict["permitted"]
            if not blocked:
                # The contract is compiled from the SAME authority admission
                # judged (the running install unless a diagnostic root is named).
                if admission_ctx is not None:
                    style_text = _pa.read_authority(admission_ctx, "STYLE.md")
                else:
                    from saipen_engine.state import running_style_text

                    style_text = running_style_text()
                try:
                    contract = compile_style_contract(style_text or "")
                except StyleContractError as exc:
                    raise ValueError(f"STYLE.md cannot be compiled into a chat contract: {exc}")
            verdict = gate_final_response(
                source,
                admission=admission_verdict,
                admission_consulted=consulted,
                admission_skip_reason=skip_reason,
                operational_turn=decision != "ORDINARY" or "--operational-turn" in args,
                executable_action_remains=(
                    executable_action_remains
                    and not (
                        human_response_authority(
                            human_request, request_authority, root=root,
                        )
                        and reason_for_request(human_request) in ("stop", "summary")
                    )
                ),
                style_contract=contract,
                current_validation=current_validation,
                current_phase=current_phase,
                current_idle_disposition=current_idle_disposition,
                current_task=current_task,
                current_blocker=current_blocker,
                operator_due=operator_due,
                detail_mode=detail_mode,
                human_request=human_request,
                request_authority=request_authority,
                diagnosis_root=root if project_root_opt else None,
                facts=canonical_facts(root, status=status_payload) if project_root_opt else None,
                reason=reason_for_request(human_request),
            )
            klass = verdict["class"]
            class_errors = verdict["errors"]
            ok = verdict["ok"]
            _emit(
                {
                    "ok": ok,
                    "code": (
                        "NON_OPERATIONAL"
                        if klass == CLASS_ORDINARY_CHAT
                        else "RESPONSE_VALID"
                        if klass == CLASS_VALID_BOUNDARY
                        else _pa.CODE_REQUIRED
                        if klass == CLASS_ADMISSION_BLOCKED
                        else "EXEC_RESPONSE_INVALID"
                    ),
                    "class": klass,
                    "layer": verdict["layer"],
                    "layers": verdict["layers"],
                    **({"diagnosis_verification": verdict["diagnosis_verification"],
                        "semantic_review": verdict["semantic_review"]}
                       if "diagnosis_verification" in verdict else {}),
                    "errors": class_errors,
                    "detail_mode": detail_mode,
                    "turn_decision": decision,
                    "detail": "; ".join(class_errors) if class_errors else None,
                    "diagnostic": verdict.get("diagnostic"),
                    "delivery": verdict.get("delivery"),
                    "overflow": _overflow_with_home(
                        verdict.get("overflow"), project_root_opt
                    ),
                    "contract": (
                        contract_summary(contract)["context"]
                        if contract is not None and not ok
                        else None
                    ),
                },
                as_json,
            )
            return 0 if ok else 1
        if args[1] == "render":
            values = json.loads(source)
            if not isinstance(values, dict):
                raise ValueError("response fields must be an object")
            # T-1553: accept the CANONICAL field names as well as the dataclass
            # spellings. The OpenCode binding system message tells the model to
            # "assemble the structured fields with `saipen response render
            # --stdin`", and EXECUTION.md names render as the host API -- but
            # every field it lists there is uppercase (`OPERATOR ACTION`), and
            # feeding those names back raised a raw TypeError surfaced to the
            # model as EXEC_RESPONSE_INVALID. The schema's own field names are
            # the natural input; the lowercase kwargs are an implementation
            # detail and stay accepted.
            values = {
                _RENDER_FIELD_ALIASES.get(str(key).strip().upper(), str(key).strip().lower()): value
                for key, value in values.items()
            }
            # T-1576: `"EFFICIENCY": "auto"` asks the KPI owner for the line of
            # the ticket STATUS names; the renderer never computes history.
            if str(values.get("efficiency", "")).strip().lower() == "auto":
                if not project_root_opt:
                    raise ValueError("EFFICIENCY auto requires --project-root")
                from saipen_engine.efficiency import kpi_for_project, render_line

                _named = re.findall(r"(?<![\w-])T-\d+(?![\w-])", str(values.get("status", "")))
                values["efficiency"] = render_line(
                    kpi_for_project(
                        Path(project_root_opt).resolve(),
                        _named[0] if len(_named) == 1 else None,
                        validation=current_validation,
                    )
                )
            rendered = render_boundary(
                OperationalBoundary(**values),
                current_validation=current_validation,
                detail_mode=detail_mode,
            )
            autonomy_errors = response_errors(
                rendered,
                executable_action_remains=executable_action_remains,
                response_boundary=not executable_action_remains,
                current_phase=current_phase,
                current_idle_disposition=current_idle_disposition,
                current_task=current_task,
                current_blocker=current_blocker,
                operator_due=operator_due,
                detail_mode=detail_mode,
            )
            if autonomy_errors:
                raise ValueError("; ".join(autonomy_errors))
            if as_json:
                _emit({"ok": True, "code": "RESPONSE_RENDERED", "text": rendered}, True)
            else:
                print(rendered)
            return 0
        errors = response_errors(
            source,
            executable_action_remains=executable_action_remains,
            response_boundary=not executable_action_remains,
            current_validation=current_validation,
            current_phase=current_phase,
            current_idle_disposition=current_idle_disposition,
            current_task=current_task,
            current_blocker=current_blocker,
            operator_due=operator_due,
            detail_mode=detail_mode,
        )
        from saipen_engine.response_surface import overflow_diagnostic

        _emit(
            {
                "ok": not errors,
                "code": "RESPONSE_VALID" if not errors else "EXEC_RESPONSE_INVALID",
                "errors": errors,
                "detail_mode": detail_mode,
                "detail": "; ".join(errors) if errors else None,
                "overflow": _overflow_with_home(
                    overflow_diagnostic(
                        source, detail_mode=detail_mode, operator_due=operator_due
                    ),
                    project_root_opt,
                ),
            },
            as_json,
        )
        return 0 if not errors else 1
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        _emit({"ok": False, "code": "EXEC_RESPONSE_INVALID", "detail": str(exc)}, as_json)
        return 1


def _hygiene_run(
    project_root: Path, rest: list[str], as_json: bool, dry_run: bool
) -> int:
    """`saipen hygiene run <class> --producer NAME [-- <command...>]`.

    The canonical producer: allocations go through project_hygiene.new_run (the
    only production call site of artifact_path), the run owns a RUN.json marker
    and lease, and an executed command settles the run as settled/failed. A
    failed run keeps its diagnostics until an explicit review resolves it.
    """
    import subprocess

    from saipen_engine import project_hygiene

    usage = (
        "saipen hygiene run <class> --producer NAME [--run-id ID] [--pin] "
        "[-- <command...>]"
    )
    cls = None
    producer = "saipen"
    run_id = None
    pin = False
    command: list[str] = []
    index = 0
    while index < len(rest):
        token = rest[index]
        if token == "--":
            command = list(rest[index + 1 :])
            break
        if token == "--producer" and index + 1 < len(rest):
            producer = rest[index + 1]
            index += 2
            continue
        if token == "--run-id" and index + 1 < len(rest):
            run_id = rest[index + 1]
            index += 2
            continue
        if token == "--pin":
            pin = True
            index += 1
            continue
        if cls is None and not token.startswith("--"):
            cls = token
            index += 1
            continue
        _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": usage}, as_json)
        return 2
    if cls is None:
        _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": usage}, as_json)
        return 2
    if pin and not command:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "pin is available when the run settles; run a command or settle it later",
                "canonical_next_command": usage,
            },
            as_json,
        )
        return 2
    if dry_run:
        _emit(
            {
                "ok": True,
                "code": "DRY_RUN",
                "operation": "hygiene-run",
                "class": cls,
                "producer": producer,
                "run_id": run_id,
                "command": command,
            },
            as_json,
        )
        return 0
    if _negotiate_capability(project_root) == "read-only":
        return _capability_refusal(as_json)
    try:
        created = project_hygiene.new_run(project_root, cls, producer, run_id=run_id)
    except (OSError, ValueError) as exc:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": f"{type(exc).__name__}: {exc}",
                "canonical_next_command": "saipen hygiene status",
            },
            as_json,
        )
        return 1
    run_dir = Path(created["run"])
    exit_code = None
    if command:
        try:
            child = subprocess.run(
                command, cwd=run_dir, capture_output=True, timeout=24 * 3600
            )
            child_out, child_err, exit_code = child.stdout, child.stderr, child.returncode
        except subprocess.TimeoutExpired as exc:
            child_out = exc.stdout or b""
            child_err = exc.stderr or b""
            exit_code = "TIMEOUT"
        except OSError as exc:
            child_out, child_err, exit_code = b"", str(exc).encode("utf-8"), "UNAVAILABLE"
        if as_json:
            # A machine answer stays ONE parseable object: the child's streams
            # travel as bounded tails, never spliced in front of the JSON.
            created["stdout_tail"] = child_out.decode("utf-8", "replace")[-4096:]
            created["stderr_tail"] = child_err.decode("utf-8", "replace")[-4096:]
        else:
            for stream, data in ((sys.stdout, child_out), (sys.stderr, child_err)):
                if not data:
                    continue
                buffer = getattr(stream, "buffer", None)
                if buffer is not None:
                    buffer.write(data)
                    buffer.flush()
                else:
                    stream.write(data.decode("utf-8", "replace"))
                    stream.flush()
        settled = project_hygiene.settle(
            run_dir,
            state="settled" if exit_code == 0 else "failed",
            detail=None if exit_code == 0 else f"command exited {exit_code}",
            pinned=pin,
        )
        if settled.get("ok"):
            created.update(
                state=settled.get("state"),
                settled_at=settled.get("settled_at"),
                pinned=settled.get("pinned"),
            )
            if settled.get("detail"):
                created["detail"] = settled["detail"]
    created.update(
        code="HYGIENE_RUN",
        exit_code=exit_code,
        command=command,
        next_action=(
            None
            if command
            else f"saipen hygiene settle {created['run']}"
        ),
    )
    _emit(created, as_json)
    return 0 if exit_code in (None, 0) else 1


def _hygiene_settle(
    project_root: Path, rest: list[str], as_json: bool, dry_run: bool
) -> int:
    """`saipen hygiene settle <run-dir> [--failed --note TEXT] [--pin]`."""
    from saipen_engine import project_hygiene

    usage = "saipen hygiene settle <run-dir> [--failed --note TEXT] [--pin]"
    directory = None
    failed = False
    note = None
    pin = False
    index = 0
    while index < len(rest):
        token = rest[index]
        if token == "--failed":
            failed = True
            index += 1
            continue
        if token == "--pin":
            pin = True
            index += 1
            continue
        if token == "--note" and index + 1 < len(rest):
            note = rest[index + 1]
            index += 2
            continue
        if directory is None and not token.startswith("--"):
            directory = token
            index += 1
            continue
        _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": usage}, as_json)
        return 2
    if directory is None or (failed and not (note or "").strip()):
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "settle needs a run directory; --failed also needs --note",
                "canonical_next_command": usage,
            },
            as_json,
        )
        return 2
    if dry_run:
        _emit(
            {
                "ok": True,
                "code": "DRY_RUN",
                "operation": "hygiene-settle",
                "run": directory,
                "state": "failed" if failed else "settled",
            },
            as_json,
        )
        return 0
    if _negotiate_capability(project_root) == "read-only":
        return _capability_refusal(as_json)
    payload = project_hygiene.settle(
        directory, state="failed" if failed else "settled", detail=note, pinned=pin
    )
    _emit(payload, as_json)
    return 0 if payload.get("ok") else 1


def _hygiene_resolve_failure(
    project_root: Path, rest: list[str], as_json: bool, dry_run: bool
) -> int:
    """`saipen hygiene resolve-failure <run-dir> --note TEXT`."""
    from saipen_engine import project_hygiene

    usage = "saipen hygiene resolve-failure <run-dir> --note TEXT"
    directory = None
    note = None
    index = 0
    while index < len(rest):
        token = rest[index]
        if token == "--note" and index + 1 < len(rest):
            note = rest[index + 1]
            index += 2
            continue
        if directory is None and not token.startswith("--"):
            directory = token
            index += 1
            continue
        _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": usage}, as_json)
        return 2
    if directory is None or not (note or "").strip():
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "resolve-failure needs the run directory and a --note",
                "canonical_next_command": usage,
            },
            as_json,
        )
        return 2
    if dry_run:
        _emit(
            {
                "ok": True,
                "code": "DRY_RUN",
                "operation": "hygiene-resolve-failure",
                "run": directory,
            },
            as_json,
        )
        return 0
    if _negotiate_capability(project_root) == "read-only":
        return _capability_refusal(as_json)
    payload = project_hygiene.mark_failure_reviewed(directory, note)
    _emit(payload, as_json)
    return 0 if payload.get("ok") else 1


def _hygiene_command(
    project_root: Path | None, args: list[str], as_json: bool, dry_run: bool
) -> int:
    """Project artifact placement and proven-owned cleanup."""
    from saipen_engine import project_hygiene

    usage = (
        "saipen hygiene status|audit|init|clean [--apply] [--review-failures]|"
        "migrate [--apply]|run <class> --producer NAME [-- <command...>]|"
        "settle <run-dir> [--failed --note TEXT] [--pin]|"
        "resolve-failure <run-dir> --note TEXT"
    )

    def finish(payload, *, syntax=False):
        _emit(payload, as_json)
        return 0 if payload.get("ok") else (2 if syntax else 1)

    if project_root is None:
        _emit({"ok": False, "code": "NOT_SAIPEN_PROJECT", "detail": usage}, as_json)
        return 3
    action = args[0] if args else ""
    if action in {"status", "audit"} and len(args) == 1:
        payload = project_hygiene.status(project_root) if action == "status" else project_hygiene.audit(project_root)
    elif action == "run":
        return _hygiene_run(project_root, args[1:], as_json, dry_run)
    elif action == "settle":
        return _hygiene_settle(project_root, args[1:], as_json, dry_run)
    elif action == "resolve-failure":
        return _hygiene_resolve_failure(project_root, args[1:], as_json, dry_run)
    elif dry_run and action in {"init", "clean", "migrate"}:
        return finish({
            "ok": True,
            "code": "DRY_RUN",
            "operation": f"hygiene-{action}",
            "workspace_root": str(project_hygiene.workspace_root(project_root)),
        })
    elif action == "clean" and set(args[1:]) <= {"--apply", "--review-failures"}:
        if "--apply" in args[1:] and not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        payload = project_hygiene.clean(
            project_root,
            dry_run=dry_run or "--apply" not in args[1:],
            reviewed_failures="--review-failures" in args[1:],
        )
    elif action in {"init", "migrate"} and len(args) <= 2 and (
        len(args) == 1 or args[1] == "--apply"
    ):
        apply = len(args) == 2 or action == "init"
        if apply and not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        if action == "init":
            payload = project_hygiene.initialize(project_root)
        else:
            payload = project_hygiene.migrate(project_root, apply=apply and not dry_run)
            payload["dry_run"] = dry_run or not apply
    else:
        _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": usage}, as_json)
        return 2
    _emit(payload, as_json)
    return 0 if payload.get("ok") else 1


def _storage_command(
    project_root: Path | None, args: list[str], as_json: bool, dry_run: bool
) -> int:
    """Machine storage policy and declared project artifact stores."""
    from saipen_engine.storage import (
        StoragePolicyError,
        classify_path,
        configure_root,
        effective_ephemeral_roots,
        load_policy,
        policy_path,
    )
    from saipen_engine.storage_artifacts import (
        declare_store,
        load_registry,
        load_stores,
        promote_artifact,
        validate_storage,
    )

    usage = (
        "saipen storage status|classify <path> <DURABLE|EPHEMERAL|CACHE|EXTERNAL>|"
        "durable show|set|add|remove <root>|ephemeral show|add|remove <root>|"
        "scratch show|set <root>|unset|store list|declare <name> <class> <path> "
        "<lifetime> <owner> <recovery>|verify|promote <id> <source> <store> "
        "[--sha256 <hash>] [--rebuild-command <command>]|migrate <id> <store>"
    )

    def finish(payload: dict, *, syntax: bool = False) -> int:
        _emit(payload, as_json)
        return 0 if payload.get("ok") else (2 if syntax else 1)

    if not args:
        return finish({"ok": False, "code": "VALIDATION_FAILED", "detail": usage}, syntax=True)
    action = args[0]
    try:
        policy = load_policy()
        if action == "status" and len(args) == 1:
            return finish(
                {
                    "ok": True,
                    "code": "STORAGE_STATUS",
                    "policy_path": str(policy_path()),
                    "durable_roots": policy["durable_roots"],
                    "ephemeral_roots": policy["ephemeral_roots"],
                    "effective_ephemeral_roots": [
                        str(path) for path in effective_ephemeral_roots(policy)
                    ],
                    "scratch_root": policy["scratch_root"],
                }
            )
        if action == "classify":
            # These verbs dispatch with project_root=None on purpose, so a
            # wrong arity must not fall through to the project guard below and
            # blame the project for a malformed command (T-1579).
            if len(args) != 3:
                return finish(
                    {"ok": False, "code": "VALIDATION_FAILED", "detail": usage}, syntax=True
                )
            return finish(classify_path(args[1], args[2].upper(), policy=policy))
        if action in {"durable", "ephemeral", "scratch"}:
            if len(args) == 2 and args[1] == "show":
                key = {
                    "durable": "durable_roots",
                    "ephemeral": "ephemeral_roots",
                    "scratch": "scratch_root",
                }[action]
                return finish({"ok": True, "code": "STORAGE_ROOTS", key: policy[key]})
            valid = (
                (action == "durable" and len(args) == 3 and args[1] in {"set", "add", "remove"})
                or (action == "ephemeral" and len(args) == 3 and args[1] in {"add", "remove"})
                or (
                    action == "scratch"
                    and (
                        (len(args) == 3 and args[1] == "set")
                        or (len(args) == 2 and args[1] == "unset")
                    )
                )
            )
            if not valid:
                return finish(
                    {"ok": False, "code": "VALIDATION_FAILED", "detail": usage}, syntax=True
                )
            if not dry_run and _negotiate_capability(project_root or Path.cwd()) == "read-only":
                return _capability_refusal(as_json)
            op = f"{action}-{args[1]}"
            if dry_run:
                return finish(
                    {
                        "ok": True,
                        "code": "DRY_RUN",
                        "operation": op,
                        "path": args[2] if len(args) > 2 else None,
                    }
                )
            return finish(configure_root(op, args[2] if len(args) > 2 else None))
        if project_root is None:
            return finish(
                {
                    "ok": False,
                    "code": "NOT_SAIPEN_PROJECT",
                    "detail": "store and artifact operations require a SAIPEN project",
                }
            )
        if action == "store" and len(args) == 2 and args[1] == "list":
            return finish(
                {"ok": True, "code": "STORES", "stores": load_stores(project_root)["stores"]}
            )
        if action == "store" and len(args) == 8 and args[1] == "declare":
            if not dry_run and _negotiate_capability(project_root) == "read-only":
                return _capability_refusal(as_json)
            if dry_run:
                return finish({"ok": True, "code": "DRY_RUN", "store": args[2], "path": args[4]})
            return finish(
                declare_store(
                    project_root,
                    args[2],
                    args[3],
                    args[4],
                    lifetime=args[5],
                    owner=args[6],
                    recovery=args[7],
                )
            )
        if action == "verify" and len(args) == 1:
            findings = validate_storage(project_root, policy=policy)
            return finish(
                {
                    "ok": not findings,
                    "code": "STORAGE_VALID" if not findings else "STORAGE_INVALID",
                    "findings": findings,
                    "detail": findings[0]["detail"] if findings else "",
                }
            )
        if action == "promote" and len(args) >= 4:
            extras = args[4:]
            if (
                len(extras) % 2
                or any(
                    extras[i] not in {"--sha256", "--rebuild-command"}
                    for i in range(0, len(extras), 2)
                )
                or len(set(extras[::2])) != len(extras[::2])
            ):
                return finish(
                    {"ok": False, "code": "VALIDATION_FAILED", "detail": usage}, syntax=True
                )
            options = dict(zip(extras[::2], extras[1::2]))
            if not dry_run and _negotiate_capability(project_root) == "read-only":
                return _capability_refusal(as_json)
            if dry_run:
                return finish(
                    {
                        "ok": True,
                        "code": "DRY_RUN",
                        "artifact": args[1],
                        "source": args[2],
                        "store": args[3],
                    }
                )
            return finish(
                promote_artifact(
                    project_root,
                    args[1],
                    args[2],
                    args[3],
                    expected_sha256=options.get("--sha256"),
                    provenance={"rebuild_command": options["--rebuild-command"]}
                    if "--rebuild-command" in options
                    else None,
                )
            )
        if action == "migrate" and len(args) == 3:
            record = load_registry(project_root)["artifacts"].get(args[1])
            if record is None:
                raise StoragePolicyError(
                    "STORAGE_REGISTRY_INVALID", f"artifact {args[1]} is not registered"
                )
            if not dry_run and _negotiate_capability(project_root) == "read-only":
                return _capability_refusal(as_json)
            if dry_run:
                return finish(
                    {
                        "ok": True,
                        "code": "DRY_RUN",
                        "artifact": args[1],
                        "source": record["path"],
                        "store": args[2],
                    }
                )
            return finish(
                promote_artifact(
                    project_root,
                    args[1],
                    record["path"],
                    args[2],
                    expected_sha256=record["sha256"],
                    migration=True,
                )
            )
        return finish({"ok": False, "code": "VALIDATION_FAILED", "detail": usage}, syntax=True)
    except StoragePolicyError as exc:
        return finish({"ok": False, "code": exc.code, "detail": exc.detail})
    except (OSError, ValueError, PermissionError) as exc:
        return finish({"ok": False, "code": "STORAGE_OPERATION_FAILED", "detail": str(exc)})


# Options whose next argv token is data, including a token shaped like a global
# switch. Boolean verb options stay outside this set so real trailing globals
# keep their established spelling and placement.
from saipen_engine.cli_grammar import has_option as _has_cli_option
from saipen_engine.cli_grammar import (
    option_value_positions as _option_value_positions,
)


def _goal_management(
    project_root: Path,
    subcmd: str,
    rest: list[str],
    as_json: bool,
    dry_run: bool,
) -> int:
    """Dispatch `saipen goal <management-verb>` without ever entering a goal pivot (T-2188).

    Read-only verbs (`propose`, `status`, `list`, `eval`) are DIAGNOSTIC and run
    even under `read-only` capability. Mutating verbs (`add`, `pause`, `resume`)
    write only `.saipen/goals/<id>.json` and enforce capability + `--dry-run`.
    `replenish` fails closed with zero mutation so no management verb can fall
    through to `goal_entry`.
    """
    from saipen_engine import discovery_providers, goal_authority, persistent_goal
    from saipen_engine.log import read_history_snapshot
    from saipen_engine.safeid import InvalidIdError, validate_safe_id

    if subcmd == "propose":
        until = "continuous_maintenance"
        idx = 0
        while idx < len(rest):
            arg = rest[idx]
            if arg == "--until" and idx + 1 < len(rest):
                until = rest[idx + 1]
                idx += 2
            elif arg.startswith("--until="):
                until = arg.split("=", 1)[1]
                idx += 1
            else:
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": "Use: saipen goal propose [--until <continuous_maintenance|goal_complete>]",
                    },
                    as_json,
                )
                return 2
        st, st_err = parse_state_or_error(codec.read_doc(project_root / ".saipen" / "STATE.md"))
        if st_err:
            _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": st_err}, as_json)
            return 1
        history = read_history_snapshot(project_root, lean=True).events
        proposal = goal_authority.propose_capsule(project_root, st, history, until=until)
        _emit(proposal, as_json)
        return 0 if proposal.get("ok") else 1

    if subcmd == "status":
        if rest:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "Use: saipen goal status",
                },
                as_json,
            )
            return 2
        st, st_err = parse_state_or_error(codec.read_doc(project_root / ".saipen" / "STATE.md"))
        if st_err:
            _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": st_err}, as_json)
            return 1
        desc = goal_authority.describe(project_root, st)
        goals = persistent_goal.list_goals(project_root)
        _emit(
            {
                "ok": True,
                "code": "GOAL_STATUS",
                "execution_intent": st.get("execution_intent"),
                "authority": desc,
                "persistent_goals": [g.to_dict() for g in goals],
                "goal_count": len(goals),
            },
            as_json,
        )
        return 0

    if subcmd == "list":
        if rest:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "Use: saipen goal list",
                },
                as_json,
            )
            return 2
        goals = persistent_goal.list_goals(project_root)
        _emit(
            {
                "ok": True,
                "code": "GOAL_LIST",
                "goals": [g.to_dict() for g in goals],
                "count": len(goals),
            },
            as_json,
        )
        return 0

    if subcmd == "eval":
        if len(rest) > 1 or (rest and rest[0].startswith("-")):
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "Use: saipen goal eval [<goal_id>]",
                },
                as_json,
            )
            return 2
        if rest:
            target = persistent_goal.get_goal(project_root, rest[0])
            if target is None:
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": f"persistent goal not found: {rest[0]}",
                    },
                    as_json,
                )
                return 1
            targets = [target]
        else:
            targets = persistent_goal.list_goals(project_root)
        evaluations: list[dict] = []
        for g in targets:
            provider = discovery_providers.get_provider(g.evidence_provider)
            if provider is None:
                evaluations.append(
                    {
                        "goal_id": g.goal_id,
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": f"unknown discovery provider: {g.evidence_provider}",
                    }
                )
            else:
                ev = provider.evaluate(project_root, g)
                evaluations.append(
                    {
                        "goal_id": g.goal_id,
                        "ok": True,
                        "paused": g.paused,
                        "evaluation": ev.to_dict(),
                    }
                )
        _emit(
            {
                "ok": True,
                "code": "GOAL_EVAL",
                "evaluations": evaluations,
                "count": len(evaluations),
            },
            as_json,
        )
        return 0

    if subcmd in ("pause", "resume"):
        if len(rest) != 1 or rest[0].startswith("-"):
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"Use: saipen goal {subcmd} <goal_id>",
                },
                as_json,
            )
            return 2
        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        goal_id = rest[0]
        goal = persistent_goal.get_goal(project_root, goal_id)
        if goal is None:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"persistent goal not found: {goal_id}",
                },
                as_json,
            )
            return 1
        goal.paused = subcmd == "pause"
        if not dry_run:
            persistent_goal.save_goal(project_root, goal)
        _emit(
            {
                "ok": True,
                "code": "GOAL_PAUSED" if subcmd == "pause" else "GOAL_RESUMED",
                "goal_id": goal.goal_id,
                "paused": goal.paused,
                "dry_run": dry_run,
            },
            as_json,
        )
        return 0

    if subcmd == "add":
        objective: str | None = None
        scope = persistent_goal.SCOPE_RESEARCH
        provider_name = "evidence_gap_ledger"
        backlog_source = ""
        positional: list[str] = []
        idx = 0
        while idx < len(rest):
            arg = rest[idx]
            if arg == "--objective" and idx + 1 < len(rest):
                objective = rest[idx + 1]
                idx += 2
            elif arg.startswith("--objective="):
                objective = arg.split("=", 1)[1]
                idx += 1
            elif arg == "--scope" and idx + 1 < len(rest):
                scope = rest[idx + 1].strip().upper()
                idx += 2
            elif arg.startswith("--scope="):
                scope = arg.split("=", 1)[1].strip().upper()
                idx += 1
            elif arg == "--provider" and idx + 1 < len(rest):
                provider_name = rest[idx + 1].strip()
                idx += 2
            elif arg.startswith("--provider="):
                provider_name = arg.split("=", 1)[1].strip()
                idx += 1
            elif arg == "--backlog-source" and idx + 1 < len(rest):
                backlog_source = rest[idx + 1].strip()
                idx += 2
            elif arg.startswith("--backlog-source="):
                backlog_source = arg.split("=", 1)[1].strip()
                idx += 1
            elif arg.startswith("-"):
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": f"unknown or incomplete goal add option: {arg}",
                    },
                    as_json,
                )
                return 2
            else:
                positional.append(arg)
                idx += 1
        if len(positional) < 2 or not (objective and objective.strip()):
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": (
                        "Use: saipen goal add <goal_id> <title...> --objective <text> "
                        "[--scope <SCOPE>] [--provider <name>] [--backlog-source <path>]"
                    ),
                },
                as_json,
            )
            return 2
        valid_scopes = {
            persistent_goal.SCOPE_RESEARCH,
            persistent_goal.SCOPE_IMPLEMENTATION,
            persistent_goal.SCOPE_RELEASE,
            persistent_goal.SCOPE_MAINTENANCE,
            persistent_goal.SCOPE_TEST_CAMPAIGN,
            persistent_goal.SCOPE_DESTRUCTIVE,
        }
        if scope not in valid_scopes:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"invalid authorization_scope {scope!r}; expected one of {sorted(valid_scopes)}",
                },
                as_json,
            )
            return 2
        if discovery_providers.get_provider(provider_name) is None:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": (
                        f"unknown discovery provider {provider_name!r}; expected one of "
                        f"{discovery_providers.list_providers()}"
                    ),
                },
                as_json,
            )
            return 2
        goal_id = positional[0]
        title = " ".join(positional[1:]).strip()
        try:
            validate_safe_id(goal_id, kind="goal_id")
        except InvalidIdError as exc:
            _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": str(exc)}, as_json)
            return 2
        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        if persistent_goal.get_goal(project_root, goal_id) is not None:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"goal '{goal_id}' already exists",
                },
                as_json,
            )
            return 1
        goal = persistent_goal.PersistentGoal(
            goal_id=goal_id,
            project_id=project_root.name,
            title=title,
            objective=objective.strip(),
            authorization_scope=scope,
            evidence_provider=provider_name,
            research_or_work_backlog_source=backlog_source,
        )
        if not dry_run:
            try:
                persistent_goal.register_goal(project_root, goal)
            except (persistent_goal.DuplicateGoalError, InvalidIdError, ValueError) as exc:
                _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": str(exc)}, as_json)
                return 1
        _emit(
            {
                "ok": True,
                "code": "GOAL_REGISTERED",
                "goal": goal.to_dict(),
                "dry_run": dry_run,
            },
            as_json,
        )
        return 0

    _emit(
        {
            "ok": False,
            "code": "VALIDATION_FAILED",
            "detail": (
                f"goal {subcmd} is managed through goal evaluation and saipen continue, "
                "never as a goal pivot"
            ),
        },
        as_json,
    )
    return 2


def _main_entry(argv: list[str] | None = None) -> int:
    global _ROUTE_ECHO  # noqa: PLW0603
    # ``main`` is normally one process/one invocation, but tests and embedded
    # callers may invoke it repeatedly. Route evidence belongs to THIS raw
    # command only; never let a previous shortcut label a later direct verb.
    _ROUTE_ECHO = None
    raw_args = list(argv if argv is not None else sys.argv[1:])
    value_positions = _option_value_positions(raw_args)
    # T-1513: judged on the raw words, before anything reads them -- a damaged
    # text can carry a split `--` that would end option parsing below.
    damaged = unconsumed_quote_span(raw_args)
    if damaged is not None:
        first, last = damaged
        _emit(
            {
                "ok": False,
                "code": "ARGV_QUOTES_UNCONSUMED",
                "detail": (
                    f"arguments {first + 1}..{last + 1} ({raw_args[first]!r} .. "
                    f"{raw_args[last]!r}) still carry the double quotes a shell should "
                    "have consumed: an extra shell layer split one quoted text into "
                    "words. Nothing was written. Run the launcher directly from the "
                    "host shell -- bin/saipen (POSIX shells, Git Bash) or "
                    "bin\\saipen.cmd (cmd.exe, PowerShell); `saipen host entry --json` "
                    "names the proven transport."
                ),
            },
            # A damaged text may hold a split `--`, so no boundary is trusted
            # here; only an option operand stays literal.
            any(token == "--json" and index not in value_positions
                for index, token in enumerate(raw_args)),
        )
        return 2
    dd_idx = next((index for index, token in enumerate(raw_args)
                   if token == "--" and index not in value_positions), None)
    if dd_idx is not None:
        before_dashdash = raw_args[:dd_idx]
        after_dashdash = raw_args[dd_idx + 1 :]
    else:
        before_dashdash = raw_args
        after_dashdash = []

    as_json = any(token == "--json" and index not in value_positions
                  for index, token in enumerate(before_dashdash))
    if as_json and hasattr(sys.stdout, "reconfigure"):
        # Windows shells frequently inherit an ANSI code page. JSON is UTF-8;
        # a read-only focus result containing a Unicode filename must not die
        # while printing after all reasoning already succeeded.
        with suppress(OSError, ValueError):
            sys.stdout.reconfigure(encoding="utf-8")

    # CORE-004: an invalid live capability declaration is refused HERE, before
    # any command runs, so the refusal cannot depend on a particular command
    # remembering to ask. An ABSENT declaration is still the documented default
    # writable session; a PRESENT one outside the closed set is a broken host
    # integration, and the typos that reach this branch -- `readonly`,
    # `read only`, `no_publish` -- are all attempts to RESTRICT the session.
    # Failing open on them granted publish authority no one asked for.
    _capability_problem = _invalid_capability_refusal()
    if _capability_problem is not None:
        _emit(_capability_problem, as_json)
        return 2
    dry_run = any(token == "--dry-run" and index not in value_positions
                  for index, token in enumerate(before_dashdash))
    project_root_opt: str | None = None
    runtime_info_opt: str | None = None
    option_error: str | None = None

    clean_before: list[str] = []
    i = 0
    agent_opt: str | None = None
    while i < len(before_dashdash):
        arg = before_dashdash[i]
        if i in value_positions:
            clean_before.append(arg)
            i += 1
        elif arg in ("--json", "--dry-run"):
            i += 1
        elif arg == "--agent" and i + 1 < len(before_dashdash):
            agent_opt = before_dashdash[i + 1]
            i += 2
        elif arg.startswith("--agent="):
            agent_opt = arg.split("=", 1)[1]
            i += 1
        elif arg == "--project-root" and i + 1 < len(before_dashdash):
            project_root_opt = before_dashdash[i + 1]
            i += 2
        elif arg.startswith("--project-root="):
            project_root_opt = arg.split("=", 1)[1]
            i += 1
        elif arg == "--runtime-info":
            if i + 1 >= len(before_dashdash) or before_dashdash[i + 1].startswith("--"):
                option_error = "--runtime-info requires a JSON file path"
                i += 1
            elif runtime_info_opt is not None:
                option_error = "--runtime-info may be supplied only once"
                i += 2
            else:
                runtime_info_opt = before_dashdash[i + 1]
                i += 2
        elif arg.startswith("--runtime-info="):
            if runtime_info_opt is not None:
                option_error = "--runtime-info may be supplied only once"
            else:
                runtime_info_opt = arg.split("=", 1)[1]
                if not runtime_info_opt.strip():
                    option_error = "--runtime-info requires a JSON file path"
            i += 1
        else:
            clean_before.append(arg)
            i += 1

    args = clean_before + (["--", *after_dashdash] if dd_idx is not None else [])

    # T-1006: an explicit `--agent <id>` names the ACTING ACTOR for this
    # invocation (CORE-001, SRC-026:R001): it does not by itself transfer the
    # active seat -- an out-of-band actor's mutations keep STATE.agent bound to
    # the live BOARD claim and record the actor in the journal. Ownership
    # transfers only through the explicit authorized paths: `saipen claim
    # <T-###>` adoption or `operations.handover_agent(..., explicit=True)`.
    global _AGENT_OVERRIDE, _RUNTIME_INFO_OVERRIDE  # noqa: PLW0603
    _AGENT_OVERRIDE = agent_opt.strip() if agent_opt and agent_opt.strip() else None
    _RUNTIME_INFO_OVERRIDE = runtime_info_opt

    if option_error:
        _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": option_error}, as_json)
        return 2

    try:
        compound_segments = split_cli_compound_argv(args)
    except ValueError as exc:
        _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": str(exc)}, as_json)
        return 2
    if len(compound_segments) > 1:
        inherited: list[str] = []
        if dry_run:
            inherited.append("--dry-run")
        if project_root_opt is not None:
            inherited.extend(("--project-root", project_root_opt))
        if agent_opt is not None:
            inherited.extend(("--agent", agent_opt))
        if runtime_info_opt is not None:
            inherited.extend(("--runtime-info", runtime_info_opt))
        return _run_cli_compound(compound_segments, global_args=inherited, as_json=as_json)
    if args and args[0] == "response":
        return _response_cli(args, as_json, project_root_opt)
    if args and args[0] == "policy":
        # The normative schema is only normative if its claims are checked
        # against the runtimes they describe (SRC-274:R005).
        rest = args[1:]
        if rest and rest[0] == "verify":
            from saipen_engine.policy_contract import verify as _verify_policy

            result = _verify_policy(
                resolve_project_root(project_root_opt) if project_root_opt else Path.cwd()
            )
            _emit(result, as_json)
            return 0 if result.get("ok") else 1
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "usage: saipen policy verify [--json]",
            },
            as_json,
        )
        return 2
    if args and args[0] == "admission":
        return _admission_cli(args, as_json, project_root_opt)

    # CORE-004: bare `saipen` (only global options, no command) is the
    # canonical resume family -- equivalent to `continue`/`cc` (CORE § 1.10).
    # Explicit help does NOT resume. T-1363: help is a DIAGNOSTIC that answers
    # and writes nothing wherever it appears before `--` -- `saipen goal --help`
    # once became a goal named "--help" (T-1321) and `saipen user-request
    # --help` a refusal. It exits 0: a usage probe that "fails" teaches a weak
    # model the tool is broken.
    if (args and args[0] == "help") or _has_cli_option(clean_before, {"-h", "--help"}):
        usage_msg = (
            "usage: saipen (init|"
            "start '<task in one line>' [--file PATH] [--hex HEX] "
            "[--receipt SRC-###]|"
            "continue|status|hygiene (status|audit|init|clean|migrate)|storage (status|classify|durable|ephemeral|scratch|"
            "store|verify|promote|migrate)|"
            "response (render|check) --stdin|next|runtime "
            "[--prelaunch [--adapter ID] "
            "[--no-resync]|--bootstrap|--check-freshness]|search [--hex HEX]|"
            "validate|recover"
            " [accept-history-loss --authority SRC-###|"
            "--authority-file <path>] [standing-policy [--scope project|fleet]"
            " [--revoke] --authority SRC-###|--authority-file <path>]"
            "|recover inspect <op_id>|recover resolve <op_id>"
            " [--resolution <mode>]|fleet (preflight|scan)|prepare|collect <producer>|"
            "claim <T-###> [--explicit]|"
            "handoff <T-###> --to <agent> [--authority SRC-###]|"
            "transition <PHASE> [T-###] [text]|checkpoint <DEC|RUN> "
            "[T-###] [text]|goal (<text>|propose|status|list|eval|authorize|pause|resume|add|replenish)|"
            "user-request <text> [--priority P#] "
            "[--verify <text>] [--needs T-X,T-Y]|ticket add <PRIORITY> <text> --verify <proof> "
            "[--needs T-X,T-Y] [--regression required]|ticket "
            "regression <T-###> required|ticket "
            "done <T-###> [--closure-mode "
            "own_patch|inherited_verified|cohort|finding_invalidated] "
            "[--closure-cohort C-###] [--implementation-source "
            "<release:<id>|T-###|SRC-###>] [--invalidated-by <E-###>] "
            "[--paths <p1,p2>]|"
            "ticket bind-cohort <T-###> --cohort <C-###> --paths <p1,p2>|"
            "ticket supersede <T-OLD> --by <T-NEW> --evidence <E-###> "
            "--authority <SRC-###>|ticket resolve-external <T-###> --authority "
            "<lineage-32hex> --implementation <T-###@commit> --reason <CLASS> "
            "--run <command>...|ticket repair-metadata <T-###> --field "
            "source_receipts (--to SRC-### | --legacy-unbound "
            "[--authority SRC-###|lineage-<32hex>])|ticket reasoning <T-###> --recurrence <text> "
            "--weak-model <text>|ticket requires <T-###> <CAP[@PHASE],...|none>|"
            "ticket compact <T-###>|ticket block <T-###> "
            "<reason> [--scope ticket|goal]|ticket reblock <T-###> <CLASS> "
            "[--scope ticket|goal] [--reason <text>]|ticket "
            "block-for <parent T-###> <blocker T-###> <reason> "
            "[--scope ticket|goal]|ticket "
            "unblock <T-###> <decision>|work contracts [T-###] [--limit N] [--offset N]|"
            "work reverify <T-###> "
            "[--verification <cmd>:PASS]... [--run <command>]... "
            "[--timeout SECONDS] [--contract FILE]|source retire <SRC-###> --reason <CLASS> "
            "[--successor SRC-###]|source quarantine <SRC-###> [--reason CODE]|"
            "source recover|source reconcile <SRC-###> [--confirm]|source normalize [--dry-run]|"
            "source rebind <SRC-###> --work T-### --reason CODE --authority SRC-###|"
            "cohort status <C-###>|cohort reconcile <C-###> --from C-###[,C-###] "
            "--review-work T-###|cohort ship "
            "<C-###>|improve|improve hold <T-###> [reason]|improve unhold|improve "
            "status|improve sweep <cycle> <RUN-N/IMP-NNN> <DISPOSITION> "
            "|improve sweep-queue <cycle>|improve submit <cycle> <seat> "
            "<project> <findings.json>|improve complete <cycle> <seat> "
            "<project>|improve verify <cycle>|improve cycle-complete "
            "<cycle>|improve reconcile <cycle>|improve abort <cycle>|improve clean <cycle>|"
            "ship|push|scope <T-###> <path>...|first-publish-confirm "
            "<name> <public|private>|userperson show "
            "[--project|--global|--effective]|userperson (add|remove) <text> "
            "[--category NAME] [--project|--global]|userperson reset "
            "[--project|--global] --confirm|authority capture [--file PATH|--hex HEX]|"
            "sub reconcile <role> --authority <SRC-###>|sub|rebind-home "
            "<candidate-home>|context (cold|hot|audit|orient [--handoff JSON])|"
            "acceptance <T-###>|test suite [status|declare -- <command>|run [T-###]|withdraw]|"
            "attempt open|attempt close <RESULT> "
            "<STOP>|brief|lock [status]|focus [text]|build <directive>|knowledge "
            "(status|index|retrieve <objective>)|future "
            "(status|list|refresh|next|refine <FG-####>|promote <FG-####>|add <title>)|"
            "launch <host> [-- HOST-ARGS]|host (doctor|repair|mode [strict|degraded|default])|"
            "cut <target>|"
            "cut confirm <CUT-ID>|undo|undo confirm <CP-ID> --reason <text>) "
            "[--dry-run] "
            "[--json] [--project-root PATH] [--agent ID] [--runtime-info JSON-FILE]"
        )
        if as_json:
            _emit({"ok": True, "code": "USAGE", "usage": usage_msg}, as_json)
        else:
            print(usage_msg)
        return 0

    # Global USERPERSON belongs to user configuration, not project memory.
    # Dispatch it before project-root resolution so it works from an ordinary
    # directory and never invents/loads STATE, BOARD, LOG, or a project lock.
    if args and args[0] == "userperson" and len(args) >= 2:
        _scope, _clean, _scope_error = _userperson_scope(args[2:])
        if _scope == "global" or _scope_error:
            return _userperson(None, args[1:], as_json, dry_run)

    # Machine storage policy lives in the existing user configuration home,
    # so inspection and root configuration must work outside any project.
    if (
        args
        and args[0] == "storage"
        and args[1:2]
        and args[1] in {"status", "classify", "durable", "ephemeral", "scratch"}
    ):
        return _storage_command(None, args[1:], as_json, dry_run)

    # The structured guard event (SRC-030 Part 6) binds from the SESSION cwd
    # carried in the event, which may be a detached staging directory the
    # ordinary project-root gate would refuse before the guard could speak.
    if args and args[0] == "guard" and any(a.startswith("--event-json") for a in args[1:]):
        return _guard_event(project_root_opt, args[1:], as_json)

    if args and args[0] == "fleet":
        return _fleet_command(args, project_root_opt, as_json, dry_run)

    # T-1553: INIT is the one canonical command whose whole effect is to CREATE
    # the project binding, so it dispatches before project-root resolution --
    # there is nothing to resolve yet, and the root gate would make the
    # canonical bootstrap unreachable from the very host that must run it.
    # `init` is already declared in `saipen/REGISTRY.json` and classified
    # EXECUTION in `saipen/COMMAND_EFFECTS.json`; it simply had no dispatch, so
    # the advertised command could not run.
    if args and args[0] in ("init", "set"):
        return _init_command(args[1:], project_root_opt, agent_opt, as_json, dry_run)

    # T-1424: the host-bootstrap diagnostic answers "can THIS host reach a
    # canonical SAIPEN runtime for THIS project, and if not, which leg of the
    # chain broke". It is read-only and install-scoped like `runtime`: an
    # isolated host that cannot resolve the `saipen` executable or the Python
    # engine is exactly the condition in which no ordinary project operation is
    # reachable, so it must dispatch before project-root resolution and must
    # never require the runtime it is diagnosing. `activation` is the narrower
    # question: is the canonical activation contract loadable for this project.
    # T-1501: `host entry` is the transport half of the same question -- which
    # proven invocation runs a logical command -- so it dispatches here too.
    if (
        args
        and args[0] == "host"
        and len(args) >= 2
        and args[1]
        in (
            "bootstrap",
            "activation",
            "entry",
        )
    ):
        return _host_command(args[1:], project_root_opt, as_json)

    # T-1327 TARGET C: the runtime INSTALL surface is not project state. A
    # stale installed generation is exactly the condition under which no
    # project can be resolved yet (and the launcher runs from the canonical
    # clone, which is not a project at all), so these flags dispatch here --
    # before project-root resolution -- or the freshness operation is
    # unreachable in the only situation that needs it.
    _writer = _install_surface_writer(args) if dry_run else None
    if _writer is not None:
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": (
                    f"--dry-run is not available for `{_writer}`: it changes this machine's "
                    "SAIPEN installation and has no plan-only form. Nothing was written. "
                    "The read-only views are host doctor, host machine status, "
                    "host launcher status and runtime --check-freshness"
                ),
            },
            as_json,
        )
        return 2
    if args and args[0] == "runtime" and _runtime_install_flags(args[1:]):
        return _runtime_install_command(args[1:], as_json)

    # T-1624: host integration is not project state either. A host whose
    # integration is broken is exactly the one that cannot resolve a project,
    # so its diagnosis and its repair dispatch here, before any binding.
    if args and args[0] == "host" and len(args) >= 2 and args[1] in ("doctor", "repair", "mode"):
        return _host_integration_command(args[1:], as_json, dry_run)
    # T-1647: the machine runtime is install state as well, and the account it
    # exists for is the one that cannot bind anything through its own profile.
    if args and args[0] == "host" and len(args) >= 2 and args[1] == "machine":
        return _host_machine_command(args[2:], as_json)
    # T-1678: the per-user PATH launcher is install state of the account.
    if args and args[0] == "host" and len(args) >= 2 and args[1] == "launcher":
        return _host_launcher_command(args[2:], as_json)
    # T-1654: a project's own instruction block is asked of the project's
    # files, never of its memory, so it answers while the binding is broken.
    if args and args[0] == "host" and len(args) >= 2 and args[1] == "instructions":
        return _host_instructions_command(args[2:], project_root_opt, as_json, dry_run)

    # T-1434 M6: the command's own effect class decides the authority mode of
    # the explicit-root binding. A DIAGNOSTIC run observes deliberately and
    # may bind a foreign target under an ambient session that names another
    # project; every mutating run keeps the strict lineage agreement.
    from saipen_engine.command_effects import DIAGNOSTIC as _DIAGNOSTIC, classify_invocation

    _authority = (
        "observe" if args and classify_invocation(args[0], args[1:]) == _DIAGNOSTIC else "mutation"
    )
    project_root_res = resolve_project_root(
        Path.cwd().resolve(), explicit=project_root_opt, authority=_authority
    )
    project_root = project_root_res.root
    root_reason = project_root_res.source
    if project_root is None:
        if getattr(project_root_res, "filesystem_failure", None):
            _emit(project_root_res.filesystem_failure, as_json)
            return 3
        fail_code = getattr(project_root_res, "code", None) or "NOT_SAIPEN_PROJECT"
        _emit({"ok": False, "code": fail_code, "detail": root_reason}, as_json)
        return 3
    # T-2292 / SAIHANDOFF IX Wave D: on Windows the owner keeps implicit
    # attribute rights even under a deny, so the resolver's stats succeed for
    # a project this account may not READ -- the refusal only surfaces at the
    # first canonical memory read, as an unparsed traceback from whichever
    # subcommand touches STATE.md first (T-1647). One read probe at the public
    # boundary answers it as the ONE structured runtime-unavailable refusal
    # (SAIPEN_HOST_RUNTIME_UNAVAILABLE / permission_denied / before_admission)
    # instead of rc=1 noise. An empty or absent STATE.md still reads fine;
    # only a real OS denial is answered here.
    try:
        codec.read_doc(_state_path(project_root))
    except OSError as _state_exc:
        from saipen_engine.host_bootstrap import filesystem_unavailable

        _emit(
            filesystem_unavailable(
                project_root, _state_exc, stage="before_admission", operation="project_memory"
            ),
            as_json,
        )
        return 3
    if _authority == "mutation" and not dry_run:
        _interlock = _test_session_refusal(project_root)
        if _interlock is not None:
            _emit(_interlock, as_json)
            return 1

    # CORE-004: a genuinely bare invocation (no command after global option
    # parsing) resumes through the same `_continue` path as `continue`/`cc`.
    if not args:
        if _RUNTIME_INFO_OVERRIDE is not None:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "--runtime-info requires the read-only runtime command in Wave 1",
                },
                as_json,
            )
            return 2
        return _continue(
            project_root,
            [],
            as_json,
            dry_run,
            shortcut=False,
        )

    command = args[0]

    if command == "storage":
        return _storage_command(project_root, args[1:], as_json, dry_run)

    if command == "gc":
        # T-2049: the collector's read-only verbs surface the plan and the
        # durable counter; the destructive verb is named `run`, needs --confirm
        # AND an executable seat, and a bare `gc run` degrades to the same
        # zero-write plan the plain verbs produce. Nothing here writes the
        # ledger: the engine's own journal and `.saipen/GC_STATE.json` are its
        # whole output surface.
        from saipen_engine import gc as gc_engine

        action = args[1] if len(args) > 1 else ""
        if action in ("", "status"):
            _emit(gc_engine.status(project_root), as_json)
            return 0
        if action == "audit":
            _emit(gc_engine.audit(project_root), as_json)
            return 0
        if action == "assess":
            _emit(gc_engine.assess(project_root), as_json)
            return 0
        if action == "inventory":
            _emit(gc_engine.inventory(project_root), as_json)
            return 0
        if action == "plan":
            report = gc_engine.plan(project_root)
            if dry_run:
                report["dry_run"] = True
                report["refused"] = "an explicit --dry-run filters nothing out of the zero-write plan"
            _emit(report, as_json)
            return 0
        if action == "run" and dry_run:
            report = gc_engine.plan(project_root)
            report["dry_run"] = True
            report["refused"] = "an explicit --dry-run never collects; this is the zero-write plan"
            _emit(report, as_json)
            return 0
        if action == "run":
            confirm = "--confirm" in args[2:]
            if not confirm:
                report = gc_engine.plan(project_root)
                report["dry_run"] = False
                report["refused"] = "a collection runs only with --confirm; this is the zero-write plan"
                _emit(report, as_json)
                return 1
            if _negotiate_capability(project_root) == "read-only":
                return _capability_refusal(as_json)
            outcome = gc_engine.execute(project_root, _agent_for(project_root))
            _emit(outcome, as_json)
            return 0 if outcome.get("ok") else 1
        if action == "maintenance":
            if _negotiate_capability(project_root) == "read-only":
                return _capability_refusal(as_json)
            _emit(gc_engine.maintenance_checkpoint(project_root, _agent_for(project_root)), as_json)
            return 0
        if action == "repair":
            if _negotiate_capability(project_root) == "read-only":
                return _capability_refusal(as_json)
            _emit(gc_engine.repair(project_root, _agent_for(project_root)), as_json)
            return 0
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "gc takes status|audit|assess|inventory|plan|run|--confirm|maintenance|repair",
            },
            as_json,
        )
        return 2


    if _RUNTIME_INFO_OVERRIDE is not None and command != "runtime":
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": "Wave-1 --runtime-info is valid only with the read-only runtime command",
            },
            as_json,
        )
        return 2

    if command == "launch":
        # This optional explicit-envelope command pins one actor before host
        # startup. Routine generic host launches do not use this command; Core
        # applies canonical continuation semantics to their guard events.
        #
        # T-1936: `--list` is a READ-ONLY question about this machine's provider
        # accounts, so it is answered BEFORE the seat requirement. Asking which
        # accounts exist is not acting as one of them, and demanding a seat
        # first is why SRC-184's own documented `saipen launch --list` answered
        # ACTOR_UNBOUND instead of a list.
        if len(args) > 1 and args[1] == "--list":
            from saipen_engine.account_list import discover_accounts

            report = discover_accounts()
            if as_json:
                _emit(report, as_json)
            else:
                for row in report["accounts"]:
                    alias = row["alias"] or "-"
                    where = row["profile"] or "(not installed)"
                    print(
                        f"{alias:<4} {row['provider']:<12} account={row['account'] or '-':<2} "
                        f"installed={str(row['installed']):<5} auth={row['authenticated']:<13} "
                        f"{row['launchability']:<36} {where}"
                    )
            return 0
        if _AGENT_OVERRIDE is None:
            _emit(
                {
                    "ok": False,
                    "code": "ACTOR_UNBOUND",
                    "detail": (
                        "optional explicit host launch requires a SAIPEN seat: "
                        "saipen --agent <seat> launch <host> -- [host args]. "
                        "Starting the host normally needs no seat and no launcher"
                    ),
                },
                as_json,
            )
            return 1
        rest = args[1:]
        if not rest:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "Use: saipen --agent <seat> launch <host> -- [host args]",
                },
                as_json,
            )
            return 2
        host = rest[0]
        if len(rest) > 1 and rest[1] != "--":
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "host arguments must follow the -- separator",
                },
                as_json,
            )
            return 2
        host_args = rest[2:] if len(rest) > 1 else []
        from saipen_engine.host_launch import HostLaunchRefusal, launch_host

        try:
            return launch_host(host, project_root, _AGENT_OVERRIDE, host_args)
        except HostLaunchRefusal as exc:
            _emit({"ok": False, "code": "HOST_LAUNCH_REFUSED", "detail": str(exc)}, as_json)
            return 1

    # CORE § 1.10 (Cyrillic-twin incident): whole-message shortcut resolution
    # is MECHANICAL and happens FIRST -- before any dispatch branch, before
    # any conversational interpretation. The raw token is normalized through
    # the ONE shared engine resolver: Unicode-CODEPOINT substitution, never
    # keyboard-position substitution. Cyrillic double-es normalizes to Latin
    # "cc" (CONTINUE); it can never become Latin "st" (STOP), because "s" is
    # not a fold target and no Cyrillic character maps to it, which is also
    # why the st/sss rows have no Cyrillic twins at all. Dispatch then
    # proceeds exactly as if the Latin row had been typed, and this file
    # deliberately holds no Cyrillic literal, no confusable map and no twin
    # dictionary for the resolver to drift from. A resolver that cannot load
    # REGISTRY.json returns None for everything: every token then fails closed at
    # its own branch or at the unknown-command refusal -- a failed lookup is
    # NEVER guessed into a command.
    _canonical_shortcut = resolve_shortcut(command, table=load_shortcut_table(PROTOCOL_DIR))
    if _canonical_shortcut is not None:
        args = [_canonical_shortcut, *args[1:]]
        command = _canonical_shortcut
        _ROUTE_ECHO = _canonical_shortcut

    # T-1006/T-1014: an explicit --agent override names the acting actor
    # (CORE-001, SRC-026:R001); it is NOT an automatic seat transfer. The
    # no-op `_ensure_handover` calls are retained purely for call-site
    # stability; an admissible mutation journals the acting actor as
    # provenance, and ownership moves only through `saipen claim` or
    # `operations.handover_agent(..., explicit=True)`. Read-only projections
    # route under the resolved actor without touching disk.

    if command in ("status", "cc", "continue"):
        # T-1378: these are the two questions a session asks when it does not
        # know what to do. Their answer must agree with BOOT's entry table.
        global _ENTRY_HINT_ROOT  # noqa: PLW0603
        _ENTRY_HINT_ROOT = project_root
    if command in ("status", "sss", "cc", "ccc", "continue"):
        # T-1497: every turn-entry question, shortcut or long form, carries the
        # same telegram counts -- `sss` is `status` (test_command_routing).
        global _TELEGRAM_ROOT  # noqa: PLW0603
        _TELEGRAM_ROOT = project_root
    if command in ("checkpoint", "transition", "ticket"):
        global _BOUNDARY_ROOT  # noqa: PLW0603
        _BOUNDARY_ROOT = project_root
    global _SUITE_HINT_ROOT  # noqa: PLW0603
    _SUITE_HINT_ROOT = (
        project_root
        if command in ("status", "sss", "cc", "ccc", "continue", "transition")
        else None
    )

    if command == "status":
        # T-2089: `--view agent` opts into the bounded envelope; the default
        # route stays byte-compatible with every existing external consumer.
        view = None
        rest: list[str] = list(args[1:])
        if "--view" in rest:
            view_index = rest.index("--view")
            if view_index + 1 >= len(rest):
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": "--view requires its value: --view agent",
                        "canonical_next_command": "saipen status --view agent --json",
                    },
                    as_json,
                )
                return 2
            view = rest[view_index + 1]
            del rest[view_index : view_index + 2]
        if view is not None and view != "agent":
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"status --view accepts only 'agent'; got: {view}",
                    "canonical_next_command": "saipen status --view agent --json",
                },
                as_json,
            )
            return 2
        if rest:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"status accepts no arguments; surplus: {' '.join(rest)}",
                    "canonical_next_command": "saipen status",
                },
                as_json,
            )
            return 2
        return _status(project_root, as_json, view=view)
    if command == "search":
        return _search(project_root, args, as_json)
    if command == "validate":
        if len(args) > 1:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"validate accepts no arguments; surplus: {' '.join(args[1:])}",
                    "canonical_next_command": "saipen validate",
                },
                as_json,
            )
            return 2
        return _validate(project_root, as_json)
    if command == "runtime":
        task_class = None
        helper_reason = None
        control_plane = False
        bootstrap = False
        check_freshness = False
        runtime_error = None
        runtime_args = args[1:]
        i = 0
        while i < len(runtime_args):
            token = runtime_args[i]
            if token == "--task-class" and i + 1 < len(runtime_args):
                task_class = runtime_args[i + 1]
                i += 2
            elif token.startswith("--task-class="):
                task_class = token.split("=", 1)[1]
                i += 1
            elif token == "--helper-reason" and i + 1 < len(runtime_args):
                helper_reason = runtime_args[i + 1]
                i += 2
            elif token.startswith("--helper-reason="):
                helper_reason = token.split("=", 1)[1]
                i += 1
            elif token == "--control-plane":
                control_plane = True
                i += 1
            elif token == "--bootstrap":
                bootstrap = True
                i += 1
            elif token in ("--check-freshness", "--check"):
                check_freshness = True
                i += 1
            elif token == "--prelaunch":
                bootstrap = True
                i += 1
            elif token == "--no-resync":
                i += 1
            elif token == "--adapter" and i + 1 < len(runtime_args):
                i += 2
            elif token.startswith("--adapter="):
                i += 1
            else:
                runtime_error = (
                    "runtime accepts only --task-class NAME, --helper-reason NAME, "
                    "--control-plane, --bootstrap and --check-freshness; surplus: " + token
                )
                break
        if runtime_error:
            _emit(
                {"ok": False, "code": "VALIDATION_FAILED", "detail": runtime_error},
                as_json,
            )
            return 2
        if bootstrap or check_freshness:
            # Reached only when a project WAS resolvable; the install-scoped
            # dispatch above owns the stale/unbound case. One implementation.
            return _runtime_install_command(args[1:], as_json)
        return _runtime(project_root, as_json, task_class, helper_reason, control_plane)
    if command == "guard":
        return _guard(project_root, args[1:], as_json)
    if command == "permissions":
        if len(args) > 1:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "permissions accepts no arguments; surplus: " + " ".join(args[1:]),
                },
                as_json,
            )
            return 2
        return _permissions(project_root, as_json)
    if command == "stats":
        # QUALITY-TIME-01 (SRC-108): a readout of the canonical LOG, never a
        # gate on it. Reach for it when the question is "how is the time going",
        # never when the question is "is this Work finished" -- the latter is the
        # LOG's stamped transitions and nothing else.
        return _stats(project_root, args[1:], as_json)
    if command == "iteration":
        # T-1619: the canonical outer-iteration verdict. Read-only; the host
        # controller queries this after every model turn instead of inferring
        # terminality itself. "saipen iteration" is the decision owner.
        return _iteration(project_root, args[1:], as_json)
    if command == "explain-next":
        if len(args) > 1:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "explain-next accepts no arguments; surplus: " + " ".join(args[1:]),
                },
                as_json,
            )
            return 2
        return _explain_next(project_root, as_json)
    if command == "sss":
        # CORE § 1.10: `sss` routes to read-only status -- the exact same
        # surface as `status`, reached through the shared normalization above
        # for its Cyrillic twin. Never a write, never a phase change.
        if len(args) > 1:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"sss accepts no arguments; surplus: {' '.join(args[1:])}",
                    "canonical_next_command": "saipen sss",
                },
                as_json,
            )
            return 2
        return _status(project_root, as_json)
    if command == "next":
        if len(args) > 1:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"next accepts no arguments; surplus: {' '.join(args[1:])}",
                    "canonical_next_command": "saipen next",
                },
                as_json,
            )
            return 2
        return _next_action(project_root, as_json)
    if command in ("focus", "ff"):
        from saipen_engine.controls import focus_projection

        result = focus_projection(project_root, " ".join(args[1:]))
        _emit(result.to_dict(), as_json)
        return 0 if result.ok else 1
    if command in ("build", "vv"):
        # T-1287: this verb used to join its arguments verbatim, so an
        # option-shaped invocation was silently INGESTED as the directive
        # itself. `saipen build --file <payload>` became a P0 build whose text
        # was the option string, and that phantom outranked real work until an
        # operator neutralised it. A free-text verb must never swallow an
        # option. `build` therefore takes free text ONLY and names the verbs
        # that own the carriers: `start --file` ingests a request (T-1363) and
        # `saipen checkpoint` records evidence. One owner per behaviour beats a
        # second door that silently does the wrong thing.
        _b_tokens = args[1:]
        _b_option = next((t for t in _b_tokens if t.startswith("--")), None)
        _b_usage = "saipen build <directive>"
        if _b_option is not None:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": (
                        f"{_b_option} is not a build directive -- a build "
                        "directive is free text, never an option. To send a "
                        "request from a file use 'saipen start --file "
                        "<UTF8_FILE>'; to record evidence use 'saipen checkpoint'."
                    ),
                    "usage": _b_usage,
                },
                as_json,
            )
            return 2
        _b_text = " ".join(_b_tokens).strip()
        if not _b_text:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "build needs a free-text directive",
                    "usage": _b_usage,
                },
                as_json,
            )
            return 2
        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        from saipen_engine.controls import directive_entry

        result = directive_entry(
            project_root,
            _agent_for(project_root),
            _b_text,
            kind="build",
            dry_run=dry_run,
        )
        _emit(result.to_dict(), as_json)
        return 0 if result.ok else 1

    if command in ("cut", "xx"):
        from saipen_engine.controls import confirm_cut, cut_preview, decode_agent_plan

        rest = args[1:]
        if not rest:
            _emit(
                {"ok": False, "code": "VALIDATION_FAILED", "detail": "Use: xx <cut target>"},
                as_json,
            )
            return 2
        if rest[0] != "confirm":
            result = cut_preview(project_root, " ".join(rest))
            _emit(result.to_dict(), as_json)
            return 0 if result.ok else 1
        if len(rest) < 2 or not rest[1].startswith("CUT-"):
            _emit(
                {
                    "ok": False,
                    "code": "DESTRUCTIVE_CONFIRMATION_REQUIRED",
                    "detail": "Use: xx confirm <CUT-ID>",
                },
                as_json,
            )
            return 2
        # The user-facing form stays `xx confirm CUT-ID`.  Fuzzy impact
        # analysis belongs to the agent, which transports its exact resolved
        # plan after `--`; preview itself wrote nothing and held no lock.
        if "--" not in rest:
            _emit(
                {
                    "ok": False,
                    "code": "DESTRUCTIVE_CONFIRMATION_REQUIRED",
                    "detail": (
                        "CUT-ID recognized; agent-resolved impact plan is not "
                        "present in this session"
                    ),
                    "cut_id": rest[1],
                },
                as_json,
            )
            return 1
        marker = rest.index("--")
        if marker != 2 or len(rest) != 4 or len(after_dashdash) != 1:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "mechanical cut confirmation needs one encoded plan after --",
                },
                as_json,
            )
            return 2
        try:
            plan = decode_agent_plan(rest[3])
        except ValueError as exc:
            _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": str(exc)}, as_json)
            return 2
        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        result = confirm_cut(
            project_root,
            _agent_for(project_root),
            rest[1],
            plan,
            dry_run=dry_run,
        )
        _emit(result.to_dict(), as_json)
        return 0 if result.ok else 1
    if command in ("undo", "zz"):
        from saipen_engine.controls import undo_confirm, undo_preview

        rest = args[1:]
        if not rest:
            result = undo_preview(project_root)
            _emit(result.to_dict(), as_json)
            return 0 if result.ok else 1
        if rest[0] != "confirm" or len(rest) < 2:
            _emit(
                {
                    "ok": False,
                    "code": "DESTRUCTIVE_CONFIRMATION_REQUIRED",
                    "detail": "Use: zz confirm <CP-ID> --reason <one sentence>",
                },
                as_json,
            )
            return 2
        if "--reason" not in rest[2:]:
            _emit(
                {
                    "ok": False,
                    "code": "DESTRUCTIVE_CONFIRMATION_REQUIRED",
                    "detail": "undo confirmation requires --reason <one sentence>",
                },
                as_json,
            )
            return 2
        reason_at = rest.index("--reason")
        reason = " ".join(rest[reason_at + 1 :]).strip()
        if reason_at != 2 or not reason:
            _emit(
                {
                    "ok": False,
                    "code": "DESTRUCTIVE_CONFIRMATION_REQUIRED",
                    "detail": "undo confirmation requires one bounded reason after --reason",
                },
                as_json,
            )
            return 2
        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        result = undo_confirm(
            project_root,
            _agent_for(project_root),
            rest[1],
            reason,
            dry_run=dry_run,
        )
        _emit(result.to_dict(), as_json)
        return 0 if result.ok else 1
    if command == "recover":
        return _recover(project_root, args[1:], as_json, dry_run)
    if command == "claim":
        # `--explicit` is the operator-reachable form of the override CORE.md
        # PICK-01 already sanctions. Before T-1275 the NOT_TOP_WORKABLE refusal
        # named a flag no CLI surface set, so the only way to claim a finished
        # ticket that was not topmost was to edit BOARD.md by hand -- the exact
        # manual structural edit OPS.md 4a calls FALLBACK ONLY.
        claim_rest = [a for a in args[1:] if a != "--explicit"]
        claim_explicit = len(claim_rest) != len(args) - 1
        if not claim_rest:
            _emit(
                {"ok": False, "code": "VALIDATION_FAILED", "detail": "claim needs <T-###>"}, as_json
            )
            return 2
        if len(claim_rest) > 1:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "claim takes <T-###> [--explicit]; surplus: "
                    + " ".join(claim_rest[1:]),
                },
                as_json,
            )
            return 2
        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        # SRC-306:R002 (T-1881): `claim` takes an execution seat, which is new
        # authority, so a binding brake refuses it here. `claim` has no
        # subcommand, and the pass-through below keeps that explicit.
        if not dry_run:
            _brake = _authority_refusal(project_root, "claim", claim_rest[:1])
            if _brake is not None:
                _emit(_brake, as_json)
                return 1
        _ho = _ensure_handover(project_root, as_json, dry_run)
        if _ho is not None:
            return _ho
        result = (
            plan_claim(
                project_root, claim_rest[0], _agent_for(project_root), explicit=claim_explicit
            )
            if dry_run
            else apply_claim(
                project_root, claim_rest[0], _agent_for(project_root), explicit=claim_explicit
            )
        )
        _emit(result.to_dict(), as_json)
        return 0 if result.ok else 1
    if command == "handoff":
        from saipen_engine.operations import handoff_claim

        opts, positional, option_error = _parse_value_options(
            args[1:], {"--to": "to", "--authority": "authority"}
        )
        if option_error or len(positional) != 1 or not opts.get("to"):
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": option_error
                    or "handoff takes <T-###> --to <agent> [--authority SRC-###]",
                    "canonical_next_command": "saipen handoff <T-###> --to <agent>",
                },
                as_json,
            )
            return 2
        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        actor, actor_source = _start_actor(project_root)
        result = handoff_claim(
            project_root,
            actor,
            positional[0],
            opts["to"],
            actor_source=actor_source,
            authority=opts.get("authority"),
            dry_run=dry_run,
        )
        _emit(result.to_dict(), as_json)
        return 0 if result.ok else 1
    if command == "transition":
        if len(args) < 2:
            _emit(
                {
                    "ok": False,
                    "code": "ILLEGAL_TRANSITION",
                    "detail": "transition needs <PHASE> [T-###] [text]",
                },
                as_json,
            )
            return 2
        ticket = args[2] if len(args) > 2 and args[2].upper().startswith("T-") else None
        text = " ".join(args[3:] if ticket else args[2:])
        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        _ho = _ensure_handover(project_root, as_json, dry_run)
        if _ho is not None:
            return _ho
        result = transition_phase(
            project_root, args[1], _agent_for(project_root), ticket, text, dry_run=dry_run
        )
        transition_result = result.to_dict()
        if result.ok and not dry_run and transition_result.get("phase") == "CLEAN":
            _clean_entry_steps(project_root, transition_result)
        _emit(transition_result, as_json)
        return 0 if result.ok else 1
    if command == "checkpoint":
        if len(args) < 2:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "checkpoint needs <DEC|RUN> [T-###] [text]",
                },
                as_json,
            )
            return 2
        ticket = args[2] if len(args) > 2 and args[2].upper().startswith("T-") else None
        text = " ".join(args[3:] if ticket else args[2:])
        if ticket is None and text:
            _target_match = re.search(r"\[target:\s*(T-\d+)\]", text, re.IGNORECASE)
            if _target_match:
                _candidate = _target_match.group(1).upper()
                try:
                    _st = parse_state(codec.read_doc(project_root / ".saipen" / "STATE.md"))
                except (OSError, ValueError):
                    _st = {}
                if (
                    str(_st.get("phase") or "").upper()
                    in {"SCOUT", "BUILD", "VERIFY", "REVIEW", "SHIP"}
                    and str(_st.get("task") or "").upper() == _candidate
                ):
                    ticket = _candidate
        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        _ho = _ensure_handover(project_root, as_json, dry_run)
        if _ho is not None:
            return _ho
        result = checkpoint(
            project_root, _agent_for(project_root), args[1], ticket, text, dry_run=dry_run
        )
        _emit(result.to_dict(), as_json)
        return 0 if result.ok else 1
    if command == "ticket":
        if len(args) < 2:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "ticket needs an action: "
                    "add|compact|verify|regression|requires|reasoning|done|supersede|retire|resolve-external|"
                    "repair-metadata|bind-cohort|block|block-for|unblock|detach-needs",
                },
                as_json,
            )
            return 2
        action = args[1]
        rest = args[2:]
        # SRC-306:R002 (T-1881): an open operator decision outranks a route that
        # would grant NEW authority. Placed before every per-action branch so a
        # future `ticket` subcommand cannot reopen the hole this closed, and
        # after the arity refusal above so a malformed invocation still reports
        # its own syntax rather than a brake.
        if not dry_run:
            _brake = _authority_refusal(project_root, "ticket", [action, *rest])
            if _brake is not None:
                _emit(_brake, as_json)
                return 1
        if action == "compact":
            if len(rest) != 1 or not re.fullmatch(r"T-\d+", rest[0], re.IGNORECASE):
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": "ticket compact needs exactly <T-###>",
                    },
                    as_json,
                )
                return 2
            if not dry_run and _negotiate_capability(project_root) == "read-only":
                return _capability_refusal(as_json)
            _ho = _ensure_handover(project_root, as_json, dry_run)
            if _ho is not None:
                return _ho
            result = compact_board(
                project_root, rest[0].upper(), _agent_for(project_root), dry_run=dry_run
            )
            _emit(result.to_dict(), as_json)
            return 0 if result.ok else 1
        if action == "verify":
            _opts, _pos, _opt_err = {}, rest, ""
            if any(token in ("--amendment", "--authority") for token in rest):
                _opts, _pos, _opt_err = _parse_value_options(
                    rest, {"--amendment": "amendment", "--authority": "authority"}
                )
            if _opt_err or len(_pos) < 2 or not re.fullmatch(r"T-\d+", _pos[0], re.IGNORECASE):
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": _opt_err or "ticket verify needs <T-###> <text>",
                    },
                    as_json,
                )
                return 2
            if not dry_run and _negotiate_capability(project_root) == "read-only":
                return _capability_refusal(as_json)
            _ho = _ensure_handover(project_root, as_json, dry_run)
            if _ho is not None:
                return _ho
            result = ticket_verify(
                project_root,
                _pos[0].upper(),
                _agent_for(project_root),
                " ".join(_pos[1:]),
                dry_run=dry_run,
                amendment=_opts.get("amendment"),
                authority=_opts.get("authority"),
            )
            _emit(result.to_dict(), as_json)
            return 0 if result.ok else 1
        if action == "regression":
            _opts, _pos, _opt_err = _parse_value_options(rest, {"--evidence": "evidence"})
            if _opt_err or len(_pos) != 2 or not re.fullmatch(r"T-\d+", _pos[0], re.IGNORECASE):
                _emit(
                    {"ok": False, "code": "VALIDATION_FAILED",
                     "detail": "ticket regression needs exactly <T-###> required"},
                    as_json,
                )
                return 2
            if not dry_run and _negotiate_capability(project_root) == "read-only":
                return _capability_refusal(as_json)
            _ho = _ensure_handover(project_root, as_json, dry_run)
            if _ho is not None:
                return _ho
            result = ticket_verify(
                project_root, _pos[0].upper(), _agent_for(project_root), None,
                dry_run=dry_run, regression=_pos[1], evidence_profile=_opts.get("evidence"),
            )
            _emit(result.to_dict(), as_json)
            return 0 if result.ok else 1
        if action == "requires":
            # T-1663: what this ticket's steps need of an executor, read by
            # `saipen iteration`; `none` removes it. One value, the grammar is
            # iteration_verdict's, and nothing but the field moves.
            if len(rest) != 2 or not re.fullmatch(r"T-\d+", rest[0], re.IGNORECASE):
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": "ticket requires needs <T-###> <CAP[@PHASE[+PHASE]],...|none>",
                    },
                    as_json,
                )
                return 2
            if not dry_run and _negotiate_capability(project_root) == "read-only":
                return _capability_refusal(as_json)
            _ho = _ensure_handover(project_root, as_json, dry_run)
            if _ho is not None:
                return _ho
            result = ticket_requires(
                project_root, rest[0].upper(), _agent_for(project_root), rest[1], dry_run=dry_run
            )
            _emit(result.to_dict(), as_json)
            return 0 if result.ok else 1
        if action == "reasoning":
            # T-1434 M4: the canonical writer for the strict-sweep reasoning
            # gates (`recurrence:` + `weak_model:`). The linkage is proven by
            # the ONE Core-sweep grammar; no raw BOARD field edit.
            if len(rest) < 1 or not re.fullmatch(r"T-\d+", rest[0], re.IGNORECASE):
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": "ticket reasoning needs <T-###> "
                        "--recurrence <text> --weak-model <text>",
                    },
                    as_json,
                )
                return 2
            recurrence = ""
            weak_model = ""
            tail = rest[1:]
            while tail:
                if tail[0] == "--recurrence" and len(tail) > 1 and not recurrence:
                    recurrence, tail = tail[1], tail[2:]
                elif tail[0] == "--weak-model" and len(tail) > 1 and not weak_model:
                    weak_model, tail = tail[1], tail[2:]
                else:
                    _emit(
                        {
                            "ok": False,
                            "code": "VALIDATION_FAILED",
                            "detail": "unsupported, duplicate or dangling ticket "
                            f"reasoning option {tail[0]!r}; use "
                            "--recurrence <text> --weak-model <text>",
                        },
                        as_json,
                    )
                    return 2
            if not recurrence or not weak_model:
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": "ticket reasoning needs both --recurrence <text> "
                        "and --weak-model <text>",
                    },
                    as_json,
                )
                return 2
            if not dry_run and _negotiate_capability(project_root) == "read-only":
                return _capability_refusal(as_json)
            _ho = _ensure_handover(project_root, as_json, dry_run)
            if _ho is not None:
                return _ho
            result = ticket_reasoning(
                project_root,
                rest[0].upper(),
                _agent_for(project_root),
                recurrence,
                weak_model,
                dry_run=dry_run,
            )
            _emit(result.to_dict(), as_json)
            return 0 if result.ok else 1
        if action == "add":
            if len(rest) < 2:
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": "ticket add <PRIORITY> <description> "
                        "--verify <proof> [--needs T-X,T-Y] "
                        "[--regression required]",
                        "canonical_next_command": _ticket_add_route(
                            rest[0] if rest else "", " ".join(rest[1:])
                        ),
                    },
                    as_json,
                )
                return 2
            verify_arg = ""
            needs_arg = []
            regression_arg = ""
            has_verify = False
            has_needs = False
            has_regression = False

            # T-1684: `--verify --` carries a literal proof, not the boundary.
            rest_values = _option_value_positions(rest)
            dd_idx = next((index for index, token in enumerate(rest)
                           if token == "--" and index not in rest_values), None)
            if dd_idx is not None:
                pre_dd = rest[:dd_idx]
                post_dd = rest[dd_idx + 1 :]
            else:
                pre_dd = rest
                post_dd = []

            clean_rest = []
            idx = 0
            while idx < len(pre_dd):
                if pre_dd[idx] == "--verify":
                    if has_verify:
                        _emit(
                            {
                                "ok": False,
                                "code": "VALIDATION_FAILED",
                                "detail": "duplicate --verify option",
                            },
                            as_json,
                        )
                        return 2
                    if idx + 1 >= len(pre_dd):
                        _emit(
                            {
                                "ok": False,
                                "code": "VALIDATION_FAILED",
                                "detail": "dangling --verify option",
                            },
                            as_json,
                        )
                        return 2
                    verify_arg = pre_dd[idx + 1]
                    has_verify = True
                    idx += 2
                elif pre_dd[idx] == "--needs":
                    if has_needs:
                        _emit(
                            {
                                "ok": False,
                                "code": "VALIDATION_FAILED",
                                "detail": "duplicate --needs option",
                            },
                            as_json,
                        )
                        return 2
                    if idx + 1 >= len(pre_dd):
                        _emit(
                            {
                                "ok": False,
                                "code": "VALIDATION_FAILED",
                                "detail": "dangling --needs option",
                            },
                            as_json,
                        )
                        return 2
                    needs_arg = [n.strip() for n in pre_dd[idx + 1].split(",") if n.strip()]
                    has_needs = True
                    idx += 2
                elif pre_dd[idx] == "--regression":
                    if has_regression:
                        _emit(
                            {
                                "ok": False,
                                "code": "VALIDATION_FAILED",
                                "detail": "duplicate --regression option",
                            },
                            as_json,
                        )
                        return 2
                    if idx + 1 >= len(pre_dd) or pre_dd[idx + 1].startswith("--"):
                        _emit(
                            {
                                "ok": False,
                                "code": "VALIDATION_FAILED",
                                "detail": "dangling --regression option",
                            },
                            as_json,
                        )
                        return 2
                    regression_arg = pre_dd[idx + 1]
                    has_regression = True
                    idx += 2
                elif pre_dd[idx].startswith("--"):
                    _emit(
                        {
                            "ok": False,
                            "code": "VALIDATION_FAILED",
                            "detail": f"unknown option {pre_dd[idx]}",
                        },
                        as_json,
                    )
                    return 2
                else:
                    clean_rest.append(pre_dd[idx])
                    idx += 1

            clean_rest.extend(post_dd)

            if len(clean_rest) < 2:
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": "ticket add needs <PRIORITY> <description> --verify <proof>",
                        "canonical_next_command": _ticket_add_route(
                            clean_rest[0] if clean_rest else "", "", regression_arg
                        ),
                    },
                    as_json,
                )
                return 2
            if not dry_run and _negotiate_capability(project_root) == "read-only":
                return _capability_refusal(as_json)
            _ho = _ensure_handover(project_root, as_json, dry_run)
            if _ho is not None:
                return _ho
            result = ticket_add(
                project_root,
                _agent_for(project_root),
                clean_rest[0],
                " ".join(clean_rest[1:]),
                needs_arg,
                verify_arg,
                dry_run=dry_run,
                regression=regression_arg,
            )
            _emit(result.to_dict(), as_json)
            if result.ok:
                _gpu_echo_advisory(
                    project_root, " ".join(clean_rest), str(result.data.get("ticket") or "")
                )
            return 0 if result.ok else 1
        if action == "supersede":
            _opts, _pos, _opt_err = _parse_value_options(rest[1:], _TICKET_SUPERSEDE_OPTIONS)
            if not rest or not re.fullmatch(r"T-\d+", rest[0], re.IGNORECASE):
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": "ticket supersede needs <T-OLD> --by <T-NEW> "
                        "--evidence <E-###> --authority <SRC-###>",
                    },
                    as_json,
                )
                return 2
            if _opt_err:
                _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": _opt_err}, as_json)
                return 2
            if _pos:
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": f"ticket supersede takes <T-OLD>; surplus: {' '.join(_pos)}",
                    },
                    as_json,
                )
                return 2
            if not dry_run and _negotiate_capability(project_root) == "read-only":
                return _capability_refusal(as_json)
            _ho = _ensure_handover(project_root, as_json, dry_run)
            if _ho is not None:
                return _ho
            result = supersede_ticket(
                project_root,
                rest[0].upper(),
                str(_opts.get("successor") or "").upper(),
                _agent_for(project_root),
                evidence=str(_opts.get("evidence") or "").upper(),
                authority=str(_opts.get("authority") or "").upper(),
                dry_run=dry_run,
            )
            _emit(result.to_dict(), as_json)
            return 0 if result.ok else 1
        if action == "renew-external":
            if not rest or not re.fullmatch(r"T-\d+", rest[0], re.IGNORECASE):
                _emit({"ok": False, "code": "VALIDATION_FAILED",
                       "detail": "ticket renew-external needs T-###"}, as_json)
                return 2
            options, positional, error = _parse_value_options(rest[1:], {
                "--implementation": "implementation",
                "--verification-contract": "verification_contract",
                "--runtime-inputs": "native_inputs",
                "--external-root": "external_root", "--paths": "implementation_paths"})
            if error or positional:
                _emit({"ok": False, "code": "VALIDATION_FAILED",
                       "detail": error or "surplus external renewal arguments"}, as_json)
                return 2
            if not dry_run and _negotiate_capability(project_root) == "read-only":
                return _capability_refusal(as_json)
            from saipen_engine.operations import renew_external_ticket

            result = renew_external_ticket(project_root, rest[0].upper(), _agent_for(project_root),
                implementation=options.get("implementation", ""),
                verification_contract=options.get("verification_contract", ""),
                implementation_paths=str(options.get("implementation_paths", "")).split(","),
                native_inputs=str(options.get("native_inputs", "")).split(",")
                              if options.get("native_inputs") else [],
                external_root=options.get("external_root"), dry_run=dry_run)
            _emit(result.to_dict(), as_json)
            return 0 if result.ok else 1
        if action == "resolve-external":
            # SRC-088 M2: a locally reported defect that was implemented in an
            # EXTERNAL authority and is observable in the installed dependency
            # closes truthfully -- no fake local commit, no own_patch, no DONE
            # successor, no rewritten report. The local verification contract
            # is EXECUTED; the append-only EX receipt binds the installed
            # engine generation, so a dependency rollback turns the closure
            # non-green instead of silently green.
            _usage = (
                "ticket resolve-external [<T-###>] [--revalidate] | "
                "ticket resolve-external <T-###> --authority lineage-<32hex> "
                "--implementation T-###@<commit> --reason "
                "PROTOCOL_HOME_FIX_VERIFIED|DEPENDENCY_UPGRADE_VERIFIED|"
                "UPSTREAM_FIX_VERIFIED --run <command> [--run <command>]... "
                "[--verification <command>:PASS]... [--contract sha256:...] "
                "[--timeout SECONDS]"
            )
            if rest and "--revalidate" in rest:
                if not dry_run and _negotiate_capability(project_root) == "read-only":
                    return _capability_refusal(as_json)
                from saipen_engine.external import revalidate_external_dependencies

                target = None
                for tok in rest:
                    if re.fullmatch(r"T-\d+", tok, re.IGNORECASE):
                        target = tok.upper()
                        break
                outcome = revalidate_external_dependencies(
                    project_root,
                    _agent_for(project_root),
                    dry_run=dry_run,
                    target_ticket=target,
                )
                _emit(outcome, as_json)
                return 0 if outcome.get("ok") else 1

            if not rest or not re.fullmatch(r"T-\d+", rest[0], re.IGNORECASE):
                _emit(
                    {"ok": False, "code": "VALIDATION_FAILED", "detail": _usage},
                    as_json,
                )
                return 2
            _work_id = rest[0].upper()
            _authority = ""
            _implementation = ""
            _reason = ""
            _contract = ""
            _timeout = _reverify_default_timeout()
            _runs: list[str] = []
            _verification: list[dict] = []
            _err = ""
            _i = 1
            while _i < len(rest):
                _tok = rest[_i]
                _value_options = (
                    "--authority",
                    "--implementation",
                    "--reason",
                    "--contract",
                    "--timeout",
                    "--run",
                    "--verification",
                )
                if _tok in _value_options:
                    if _i + 1 >= len(rest):
                        _err = f"option {_tok} needs a value"
                        break
                    _value = rest[_i + 1]
                    _i += 2
                    if _tok == "--authority":
                        _authority = _value
                    elif _tok == "--implementation":
                        _implementation = _value
                    elif _tok == "--reason":
                        _reason = _value
                    elif _tok == "--contract":
                        _contract = _value
                    elif _tok == "--timeout":
                        try:
                            _timeout = int(_value)
                        except ValueError:
                            _err = f"--timeout needs whole seconds, got {_value!r}"
                            break
                        if _timeout <= 0:
                            _err = "--timeout must be positive"
                            break
                    elif _tok == "--run":
                        _runs.append(_value)
                    else:
                        _cmd, _, _verdict = _value.rpartition(":")
                        _verification.append(
                            {"command": _cmd or _value, "result": _verdict or _value}
                        )
                    continue
                _err = f"unknown ticket resolve-external argument: {_tok}"
                break
            if _err:
                _emit(
                    {"ok": False, "code": "VALIDATION_FAILED", "detail": _err},
                    as_json,
                )
                return 2
            if not dry_run and _negotiate_capability(project_root) == "read-only":
                return _capability_refusal(as_json)
            _ho = _ensure_handover(project_root, as_json, dry_run)
            if _ho is not None:
                return _ho
            result = resolve_external_ticket(
                project_root,
                _work_id,
                _agent_for(project_root),
                authority=_authority,
                implementation=_implementation,
                resolution_reason=_reason,
                runs=_runs or None,
                verification=_verification or None,
                contract=_contract or None,
                timeout=_timeout,
                dry_run=dry_run,
            )
            _emit(result.to_dict(), as_json)
            return 0 if result.ok else 1
        if action == "repair-metadata":
            # T-1435 M3: the ONE canonical migration for malformed machine
            # metadata on a historical DONE row. The implementation is the
            # existing operation/journal/receipt machinery; this branch only
            # parses the closed grammar.
            _usage = (
                "ticket repair-metadata <T-###> --field source_receipts "
                "(--to SRC-### | --legacy-unbound [--authority "
                "SRC-###|lineage-<32hex>])"
            )
            if not rest or not re.fullmatch(r"T-\d+", rest[0], re.IGNORECASE):
                _emit(
                    {"ok": False, "code": "VALIDATION_FAILED", "detail": _usage},
                    as_json,
                )
                return 2
            _work_id = rest[0].upper()
            _field = ""
            _to_target = ""
            _legacy_unbound = False
            _authority = ""
            _err = ""
            _i = 1
            while _i < len(rest):
                _tok = rest[_i]
                if _tok == "--legacy-unbound":
                    if _legacy_unbound:
                        _err = "duplicate option --legacy-unbound"
                        break
                    _legacy_unbound = True
                    _i += 1
                    continue
                if _tok in ("--field", "--to", "--authority"):
                    if _i + 1 >= len(rest):
                        _err = f"option {_tok} needs a value"
                        break
                    _value = rest[_i + 1]
                    _i += 2
                    if _tok == "--field":
                        if _field:
                            _err = "duplicate option --field"
                            break
                        _field = _value
                    elif _tok == "--to":
                        if _to_target:
                            _err = "duplicate option --to"
                            break
                        _to_target = _value
                    else:
                        if _authority:
                            _err = "duplicate option --authority"
                            break
                        _authority = _value
                    continue
                _err = f"unknown ticket repair-metadata argument: {_tok}"
                break
            if _err:
                _emit(
                    {"ok": False, "code": "VALIDATION_FAILED", "detail": _err},
                    as_json,
                )
                return 2
            if not _field or bool(_to_target) == bool(_legacy_unbound):
                _emit(
                    {"ok": False, "code": "VALIDATION_FAILED", "detail": _usage},
                    as_json,
                )
                return 2
            if not dry_run and _negotiate_capability(project_root) == "read-only":
                return _capability_refusal(as_json)
            _ho = _ensure_handover(project_root, as_json, dry_run)
            if _ho is not None:
                return _ho
            result = repair_metadata(
                project_root,
                _work_id,
                _agent_for(project_root),
                field=_field,
                to_target=_to_target or None,
                legacy_unbound=_legacy_unbound,
                authority=_authority,
                dry_run=dry_run,
            )
            _emit(result.to_dict(), as_json)
            return 0 if result.ok else 1
        if action == "retire":
            # CORE: retirement is NOT completion. It is the canonical verdict
            # for Work that was minted into the WRONG PROJECT, and it refuses
            # without a registered reason, resolvable evidence and an operator
            # authority receipt whose own bytes carry a capsule granting this
            # ticket.
            _opts, _pos, _opt_err = _parse_value_options(rest[1:], _TICKET_RETIRE_OPTIONS)
            if not rest or not re.fullmatch(r"T-\d+", rest[0], re.IGNORECASE):
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": "ticket retire needs <T-###> --reason <CODE> "
                        "--evidence <E-###|.saipen/evidence/PATH> --authority SRC-### "
                        "[--discovery-event E-###] [--note TEXT]",
                    },
                    as_json,
                )
                return 2
            if _opt_err:
                _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": _opt_err}, as_json)
                return 2
            if _pos:
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": f"ticket retire takes <T-###>; surplus: {' '.join(_pos)}",
                    },
                    as_json,
                )
                return 2
            if not dry_run and _negotiate_capability(project_root) == "read-only":
                return _capability_refusal(as_json)
            _ho = _ensure_handover(project_root, as_json, dry_run)
            if _ho is not None:
                return _ho
            from saipen_engine.operations import retire_ticket as _retire_ticket

            result = _retire_ticket(
                project_root,
                rest[0].upper(),
                _agent_for(project_root),
                reason=str(_opts.get("reason") or "").strip().upper(),
                evidence=str(_opts.get("evidence") or ""),
                authority=str(_opts.get("authority") or ""),
                discovery_event=(_opts.get("discovery_event") or None),
                note=_opts.get("note"),
                dry_run=dry_run,
            )
            _emit(result.to_dict(), as_json)
            return 0 if result.ok else 1
        if action == "bind-cohort":
            if not rest or not re.fullmatch(r"T-\d+", rest[0], re.IGNORECASE):
                _emit({"ok": False, "code": "VALIDATION_FAILED",
                       "detail": "ticket bind-cohort needs <T-###> --cohort C-### --paths p1,p2"},
                      as_json)
                return 2
            _opts, _pos, _opt_err = _parse_value_options(
                rest[1:], {"--cohort": "cohort", "--paths": "paths"})
            if _opt_err or _pos:
                _emit({"ok": False, "code": "VALIDATION_FAILED",
                       "detail": _opt_err or "surplus bind-cohort arguments"}, as_json)
                return 2
            if not dry_run and _negotiate_capability(project_root) == "read-only":
                return _capability_refusal(as_json)
            result = bind_closed_cohort(project_root, rest[0].upper(), _agent_for(project_root),
                cohort_id=_opts.get("cohort", ""),
                paths=str(_opts.get("paths", "")).replace(",", " ").split(), dry_run=dry_run)
            _emit(result.to_dict(), as_json)
            return 0 if result.ok else 1
        if action == "done":
            if not rest:
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": "ticket done needs <T-###>",
                    },
                    as_json,
                )
                return 2
            # CORE-003: closure provenance is part of the PUBLIC grammar.
            # An engine-only closure mode is unusable -- the FastPrompter
            # failure happened to an agent running `saipen ...`, not to a
            # Python caller.
            _opts, _pos, _opt_err = _parse_value_options(rest[1:], _TICKET_DONE_OPTIONS)
            if _opt_err:
                _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": _opt_err}, as_json)
                return 2
            if _pos:
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": f"ticket done takes <T-###>; surplus: {' '.join(_pos)}",
                    },
                    as_json,
                )
                return 2
            _paths = [
                part.strip()
                for part in str(_opts.get("closure_paths", "")).replace(",", " ").split()
                if part.strip()
            ]
            if not dry_run and _negotiate_capability(project_root) == "read-only":
                return _capability_refusal(as_json)
            _ho = _ensure_handover(project_root, as_json, dry_run)
            if _ho is not None:
                return _ho
            result = finish_ticket(
                project_root,
                rest[0],
                _agent_for(project_root),
                dry_run=dry_run,
                closure_mode=_opts.get("closure_mode"),
                closure_cohort=_opts.get("closure_cohort"),
                implementation_source=_opts.get("implementation_source"),
                closure_paths=_paths,
                invalidation_evidence=_opts.get("invalidation_evidence"),
            )
            answer = result.to_dict()
            if result.ok and not dry_run:
                _close_finished_receipts(project_root, answer, works=[rest[0].upper()])
            _emit(answer, as_json)
            return 0 if result.ok else 1
        if action == "detach-needs":
            if len(rest) < 2:
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": (
                            "ticket detach-needs needs <T-###> <NEED T-###>: the "
                            "proof is read from BOARD and the receipt ledger, never supplied"
                        ),
                    },
                    as_json,
                )
                return 2
            if not dry_run and _negotiate_capability(project_root) == "read-only":
                return _capability_refusal(as_json)
            _ho = _ensure_handover(project_root, as_json, dry_run)
            if _ho is not None:
                return _ho
            result = detach_needs(
                project_root,
                rest[0],
                rest[1],
                _agent_for(project_root),
                dry_run=dry_run,
            )
            _emit(result.to_dict(), as_json)
            return 0 if result.ok else 1
        if action in ("block", "block-for", "unblock", "reblock"):
            if not rest or (action == "block-for" and len(rest) < 2):
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": (
                            "ticket block-for needs <parent T-###> <blocker T-###> <reason>"
                            if action == "block-for"
                            else (
                                "ticket reblock needs <T-###> <CLASS> [--reason <text>]"
                                if action == "reblock"
                                else f"ticket {action} needs <T-###> [reason/decision]"
                            )
                        ),
                    },
                    as_json,
                )
                return 2
            # `--scope ticket|goal` (CORE-003) may appear anywhere after the
            # ticket id; everything else stays the free-text reason/decision.
            option_input = rest[2:] if action == "block-for" else rest[1:]
            _block_options = (
                _REBLOCK_OPTIONS if action == "reblock" else _TICKET_BLOCK_OPTIONS
            )
            _opts, _pos, _opt_err = _parse_value_options(option_input, _block_options)
            if _opt_err:
                _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": _opt_err}, as_json)
                return 2
            if action == "reblock" and _opts.get("retry_not_before"):
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": (
                            "--retry_not_before describes a BLOCK; reblock changes only "
                            "the machine class and takes no due instant"
                        ),
                    },
                    as_json,
                )
                return 2
            if action == "unblock" and (_opts.get("scope") or _opts.get("retry_not_before")):
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": (
                            "--scope and --retry_not_before describe a BLOCK; unblock takes neither"
                        ),
                    },
                    as_json,
                )
                return 2
            if not dry_run and _negotiate_capability(project_root) == "read-only":
                return _capability_refusal(as_json)
            _ho = _ensure_handover(project_root, as_json, dry_run)
            if _ho is not None:
                return _ho
            result = ticket_move(
                project_root,
                action,
                rest[0],
                _agent_for(project_root),
                " ".join(_pos),
                dry_run=dry_run,
                scope=_opts.get("scope"),
                blocked_on=rest[1] if action == "block-for" else None,
                retry_not_before=_opts.get("retry_not_before"),
                reason=_opts.get("reason") if action == "reblock" else None,
            )
            _emit(result.to_dict(), as_json)
            return 0 if result.ok else 1
        _emit(
            {
                "ok": False,
                "code": "VALIDATION_FAILED",
                "detail": f"unknown ticket action {action!r}",
            },
            as_json,
        )
        return 2
    if command == "work":
        if len(args) > 1 and args[1] == "contracts":
            opts, pos, error = _parse_value_options(
                args[2:], {"--limit": "limit", "--offset": "offset"}
            )
            try:
                if error or len(pos) > 1:
                    raise ValueError(error or "contracts takes at most one Work id")
                limit, offset = int(opts.get("limit", "50")), int(opts.get("offset", "0"))
                if not 0 <= limit <= 100 or offset < 0:
                    raise ValueError("limit must be 0..100 and offset nonnegative")
            except ValueError as exc:
                _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": str(exc)}, as_json)
                return 2
            from saipen_engine.closed_contracts import inspect as inspect_contracts

            result = inspect_contracts(project_root, pos[0] if pos else None,
                                       limit=limit, offset=offset)
            _emit(result, as_json)
            return 0 if result["ok"] else 1
        if len(args) > 1 and args[1] == "regression":
            _opts, _pos, _opt_err = _parse_value_options(args[2:], {"--file": "file"})
            if _opt_err or len(_pos) != 1 or not _opts.get("file"):
                _emit({"ok": False, "code": "VALIDATION_FAILED",
                       "detail": "work regression requires one Work id and --file contract"},
                      as_json)
                return 2
            if not dry_run and _negotiate_capability(project_root) == "read-only":
                return _capability_refusal(as_json)
            _ho = _ensure_handover(project_root, as_json, dry_run)
            if _ho is not None:
                return _ho
            from saipen_engine.regression_execution import execute_pair

            result = execute_pair(project_root, _pos[0], _agent_for(project_root),
                                  _opts["file"], dry_run=dry_run)
            _emit(result.to_dict(), as_json)
            return 0 if result.ok else 1
        # T-1434 M1: first-class DONE-Work re-verification. The engine logic
        # existed (debt.reverify_work) but no canonical CLI route reached it,
        # so the validator's own remediation named a move this surface could
        # not execute. `saipen work reverify <T-###>` IS that move: it records
        # ONE immutable RV-NNNNNN receipt against the CURRENT tree, derived
        # from the project's own strict gate unless explicit checks are given.
        # DONE stays DONE; no lifecycle edge, no history rewrite.
        sub = args[1] if len(args) > 1 else ""
        if sub != "reverify":
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "work needs an action: reverify <T-###> "
                    '[--verification "command:PASS"] [--run "command"] [--timeout SECONDS]',
                },
                as_json,
            )
            return 2
        rest = args[2:]
        work_id = ""
        verification: list[dict] = []
        runs: list[str] = []
        closed_contract_path = None
        # T-1332: the CLI default is the engine's own capture budget, not a
        # 300 s guess. A project whose strict gate runs longer than the
        # default made the prescribed single-command remediation record an
        # honest timed_out FAIL that no text ever explained.
        timeout = _reverify_default_timeout()
        i = 0
        while i < len(rest):
            tok = rest[i]
            if tok == "--contract":
                if i + 1 >= len(rest) or closed_contract_path is not None:
                    _emit({"ok": False, "code": "VALIDATION_FAILED",
                           "detail": "--contract needs one evidence path"}, as_json)
                    return 2
                i += 1
                closed_contract_path = rest[i]
            elif tok == "--verification":
                if i + 1 >= len(rest):
                    _emit(
                        {
                            "ok": False,
                            "code": "VALIDATION_FAILED",
                            "detail": "dangling --verification option",
                        },
                        as_json,
                    )
                    return 2
                i += 1
                spec = rest[i]
                cmd, _, verdict = spec.rpartition(":")
                # T-1434 M5.3: an attested entry is TYPED from the moment it
                # enters the engine. It is recorded evidence ("the caller says
                # this check passes"), never executable proof, and closure
                # consumption distinguishes the two classes mechanically.
                verification.append(
                    {
                        "command": cmd or spec,
                        "result": verdict or spec,
                        "executed": False,
                        "kind": "attested",
                    }
                )
            elif tok == "--run":
                if i + 1 >= len(rest):
                    _emit(
                        {
                            "ok": False,
                            "code": "VALIDATION_FAILED",
                            "detail": "dangling --run option",
                        },
                        as_json,
                    )
                    return 2
                i += 1
                runs.append(rest[i])
            elif tok == "--timeout":
                if i + 1 >= len(rest):
                    _emit(
                        {
                            "ok": False,
                            "code": "VALIDATION_FAILED",
                            "detail": "dangling --timeout option",
                        },
                        as_json,
                    )
                    return 2
                i += 1
                try:
                    timeout = int(rest[i])
                except ValueError:
                    _emit(
                        {
                            "ok": False,
                            "code": "VALIDATION_FAILED",
                            "detail": f"--timeout needs whole seconds, got {rest[i]!r}",
                        },
                        as_json,
                    )
                    return 2
                if timeout <= 0:
                    _emit(
                        {
                            "ok": False,
                            "code": "VALIDATION_FAILED",
                            "detail": "--timeout must be positive",
                        },
                        as_json,
                    )
                    return 2
            elif tok.startswith("T-") and not work_id:
                work_id = tok
            else:
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": f"unknown work reverify argument: {tok}",
                    },
                    as_json,
                )
                return 2
            i += 1
        if not work_id:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "work reverify needs a T-### Work id",
                },
                as_json,
            )
            return 2
        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        _ho = _ensure_handover(project_root, as_json, dry_run)
        if _ho is not None:
            return _ho
        from saipen_engine import debt as _debt_mod

        try:
            result = _debt_mod.reverify_work(
                project_root,
                work_id,
                _agent_for(project_root),
                verification=verification or None,
                runs=runs or None,
                timeout=timeout,
                derive_default=not verification and not runs,
                dry_run=dry_run,
                **({"contract_path": closed_contract_path} if closed_contract_path else {}),
            )
        except _debt_mod.DebtRefusal as exc:
            _emit(
                {"ok": False, "code": exc.code, "detail": exc.detail, "work": work_id},
                as_json,
            )
            return 1
        _emit(result, as_json)
        return 0 if result.get("ok") else 1
    if command == "start":
        # T-1363: the one entry command for a new actionable task.
        return _start(project_root, args[1:], as_json, dry_run)
    if command == "user-request":
        # CORE-003: the USER_INTERRUPT ingress. The complete request becomes
        # durable Source authority BEFORE the concise BOARD projection, so a
        # crash can never leave a ticket whose request body was lost.
        _supersede_ingress = "--supersede-ingress" in args[1:]
        _opts, _pos, _opt_err = _parse_value_options(
            [token for token in args[1:] if token != "--supersede-ingress"],
            {"--priority": "priority", "--verify": "verify", "--needs": "needs"},
        )
        if _opt_err:
            _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": _opt_err}, as_json)
            return 2
        if not _pos:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "Use: saipen user-request <request text> "
                    "[--priority P#] [--verify <text>] [--needs T-X,T-Y]",
                },
                as_json,
            )
            return 2
        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        # T-1425: the USER_INTERRUPT ingress converges a dead home first, so a
        # new explicit request never dies on a stale foreign-host pointer when
        # a replacement runtime is already proven.
        _converged = _converge_home_binding(project_root, as_json, dry_run)
        if _converged is not None:
            return _converged
        _ho = _ensure_handover(project_root, as_json, dry_run)
        if _ho is not None:
            return _ho
        from saipen_engine.operations import user_request as _user_request

        _needs = [
            part.strip()
            for part in str(_opts.get("needs", "")).replace(",", " ").split()
            if part.strip()
        ]
        result = _user_request(
            project_root,
            _agent_for(project_root),
            " ".join(_pos),
            priority=_opts.get("priority") or "P1",
            verify=_opts.get("verify"),
            needs=_needs,
            dry_run=dry_run,
            supersede_ingress=_supersede_ingress,
        )
        _emit(result.to_dict(), as_json)
        return 0 if result.ok else 1
    if command == "cohort":
        return _cohort(project_root, args[1:], as_json, dry_run)
    if command in ("goal", "gg"):
        if len(args) > 1 and args[1] == "authorize":
            if len(args) != 4 or args[2] != "--file":
                _emit({"ok": False, "code": "VALIDATION_FAILED",
                       "detail": "Use: saipen goal authorize --file <exact operator capsule>"},
                      as_json)
                return 2
            try:
                capsule_bytes = Path(args[3]).read_bytes()
                if len(capsule_bytes) > 65536:
                    raise ValueError("goal authorization capsule exceeds 65536 bytes")
                capsule = capsule_bytes.decode("utf-8")
            except (OSError, ValueError) as exc:
                _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": str(exc)}, as_json)
                return 1
            if not dry_run and _negotiate_capability(project_root) == "read-only":
                return _capability_refusal(as_json)
            from saipen_engine.operations import authorize_goal_continuation

            result = authorize_goal_continuation(
                project_root, _agent_for(project_root), capsule, dry_run=dry_run
            )
            _emit(result.to_dict(), as_json)
            return 0 if result.ok else 1
        from saipen_engine.cold_recovery import GOAL_MANAGEMENT_VERBS

        if command == "goal" and len(args) > 1 and args[1].lower() in GOAL_MANAGEMENT_VERBS:
            return _goal_management(project_root, args[1].lower(), args[2:], as_json, dry_run)
        if len(args) < 2 or not args[1].strip():
            # CORE-005: bare `goal`/`gg` is zero-write and emits exactly
            # `Use: gg <objective text>` (CORE § 1.10).
            if as_json:
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": "Use: gg <objective text>",
                    },
                    as_json,
                )
            else:
                print("Use: gg <objective text>")
            return 2
        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        _ho = _ensure_handover(project_root, as_json, dry_run)
        if _ho is not None:
            return _ho
        from saipen_engine.operations import goal_entry

        result = goal_entry(
            project_root, _agent_for(project_root), " ".join(args[1:]), dry_run=dry_run
        )
        _emit(result.to_dict(), as_json)
        return 0 if result.ok else 1
    if command == "userperson":
        return _userperson(project_root, args[1:], as_json, dry_run)
    if command == "sub":
        return _sub(project_root, args[1:], as_json, dry_run)
    if command == "rebind-home":
        # T-1425: `--auto` is the canonical automatic convergence path. It
        # adopts only a runtime host bootstrap already PROVED (executing
        # engine or a verified carrier), never a guessed path, and refuses
        # HOME_REQUIRED with the explicit form when nothing is proven.
        if len(args) == 2 and args[1] == "--auto":
            from saipen_engine.operations import rebind_home_auto

            if not dry_run and _negotiate_capability(project_root) == "read-only":
                return _capability_refusal(as_json)
            _ho = _ensure_handover(project_root, as_json, dry_run)
            if _ho is not None:
                return _ho
            result = rebind_home_auto(project_root, _agent_for(project_root), dry_run=dry_run)
            payload = result.to_dict()
            payload["route"] = "rebind-home --auto"
            _emit(payload, as_json)
            return 0 if result.ok else 1
        if len(args) < 2:
            _emit(
                {
                    "ok": False,
                    "code": "HOME_REQUIRED",
                    "detail": (
                        "rebind-home needs <candidate-home-path>, or --auto to "
                        "converge onto an already-proven canonical runtime"
                    ),
                },
                as_json,
            )
            return 2
        if len(args) > 2:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"rebind-home takes <candidate-home-path>; surplus: {' '.join(args[2:])}",  # noqa: E501
                },
                as_json,
            )
            return 2
        from saipen_engine.operations import rebind_saipen_home

        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        _ho = _ensure_handover(project_root, as_json, dry_run)
        if _ho is not None:
            return _ho
        result = rebind_saipen_home(
            project_root, _agent_for(project_root), args[1], dry_run=dry_run
        )
        _emit(result.to_dict(), as_json)
        return 0 if result.ok else 1
    if command == "crew":
        return _crew(project_root, args[1:], as_json, dry_run)
    if command == "context":
        return _context(project_root, args[1:], as_json, dry_run)
    if command == "mail":
        return _mail(project_root, args[1:], as_json, dry_run)
    if command == "knowledge":
        return _knowledge(project_root, args[1:], as_json, dry_run)
    if command == "future":
        return _future(project_root, args[1:], as_json, dry_run)
    if command == "attempt":
        return _attempt(project_root, args[1:], as_json, dry_run)
    if command == "audit":
        try:
            return _audit(project_root, args[1:], as_json, dry_run)
        except (OSError, PermissionError, ValueError) as exc:
            _emit(
                {"ok": False, "code": "VALIDATION_FAILED", "detail": f"audit inbox: {exc}"},
                as_json,
            )
            return 1
    if command == "source":
        try:
            return _source(project_root, args[1:], as_json, dry_run)
        except (OSError, PermissionError, ValueError) as exc:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"source receipt validation: {exc}",
                },
                as_json,
            )
            return 1
    if command == "authority":
        # T-1414: persist ONE operator-authority Source and project NOTHING.
        # The capsule grammar is retirement's own closed parser; this verb is
        # only the byte-exact transport (--file / --hex, never a joined argv).
        from saipen_engine.operations import authority_capture

        rest = args[1:]
        if not rest or rest[0] != "capture":
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "authority needs an action: capture --file <UTF8_FILE> | "
                    "capture --hex <UTF8_HEX>",
                    "canonical_next_command": "saipen authority capture --file <UTF8_FILE>",
                },
                as_json,
            )
            return 2
        file_path = None
        hex_payload = None
        opts = rest[1:]
        index = 0
        while index < len(opts):
            token = opts[index]
            if token not in ("--file", "--hex") or index + 1 >= len(opts):
                detail = (
                    f"{token} needs a value"
                    if token in ("--file", "--hex")
                    else f"unknown argument {token!r}"
                )
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": detail,
                        "canonical_next_command": "saipen authority capture --file <UTF8_FILE>",
                    },
                    as_json,
                )
                return 2
            value = opts[index + 1]
            if file_path is not None or hex_payload is not None:
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": "authority capture takes exactly one carrier: "
                        "--file or --hex, not both",
                    },
                    as_json,
                )
                return 2
            if token == "--file":
                file_path = value
            else:
                hex_payload = value
            index += 2
        if file_path is None and hex_payload is None:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "authority capture needs --file <UTF8_FILE> or --hex <UTF8_HEX>",
                    "canonical_next_command": "saipen authority capture --file <UTF8_FILE>",
                },
                as_json,
            )
            return 2
        try:
            if file_path is not None:
                text = Path(file_path).read_bytes().decode("utf-8")
            else:
                text = bytes.fromhex(hex_payload).decode("utf-8")
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"authority capture needs exact UTF-8 bytes: {exc}",
                },
                as_json,
            )
            return 1
        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        result = authority_capture(project_root, _agent_for(project_root), text, dry_run=dry_run)
        _emit(result.to_dict(), as_json)
        return 0 if result.ok else 1
    if command == "gpu":
        return _gpu(project_root, args[1:], as_json)
    if command == "lock":
        return _lock_command(project_root, args[1:], as_json)
    if command == "librarian":
        return _librarian(project_root, args[1:], as_json)
    if command == "autonomy":
        # T-1446: the read-only autonomy picture a supervisor or a cold worker
        # reads before deciding anything. Writes nothing; `decide` is included
        # because the verdict and the observation that produced it must be one
        # answer, not two reads a caller could take at different moments.
        if args[1:2] == ["recall"]:
            return _autonomy_recall(project_root, args[2:], as_json)
        surplus = [a for a in args[1:] if a not in ("--json", "status")]
        if surplus:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"autonomy accepts no arguments; surplus: {' '.join(surplus)}",
                    "canonical_next_command": "saipen autonomy --json",
                },
                as_json,
            )
            return 2
        from saipen_engine import supervisor as _supervisor

        _verdict = _supervisor.decide(project_root)
        _emit(
            {
                "ok": True,
                "code": "AUTONOMY_STATUS",
                "verdict": _verdict["verdict"],
                "reason": _verdict["reason"],
                "may_mutate": _verdict["may_mutate"],
                "requires_human": _verdict["requires_human"],
                "stop_reason": _verdict["stop_reason"],
                "canonical_next_command": _verdict["next_command"],
                "observation": _verdict["observation"],
            },
            as_json,
        )
        return 0
    if command == "acceptance":
        return _acceptance(project_root, args[1:], as_json)
    if command == "outbox":
        return _outbox_check(project_root, args[1:], as_json)
    if command == "brief":
        surplus = [a for a in args[1:] if a != "--json"]
        if surplus:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"brief accepts no arguments; surplus: {' '.join(surplus)}",
                    "canonical_next_command": "saipen brief",
                },
                as_json,
            )
            return 2
        return _brief(project_root, as_json)
    if command == "hush":
        # EXEC-HUSH-01: the mechanical projection of one activation. It
        # resolves the policy and hands back the task VERBATIM; it deliberately
        # does not execute the task, because the whole contract is that the
        # normal resolver -- not this modifier -- decides the route.
        from saipen_engine import hush as hush_runtime

        # The dispatcher already consumed the modifier token, so rebuild the
        # message the runtime parses. One parser, one place, no second reading
        # of what `hush` means.
        activation = hush_runtime.activate(" ".join([hush_runtime.MODIFIER, *args[1:]]))
        payload = {k: v for k, v in activation.items() if k != "policy"}
        if not payload["ok"]:
            payload["detail"] = "hush needs a task to modify"
        _emit(payload, as_json)
        return 0 if payload["ok"] else 2
    if command == "improve":
        return _public_improve(project_root, args[1:], as_json, dry_run)
    if command == "scope":
        if len(args) < 3:
            _emit(
                {
                    "ok": False,
                    "code": "SOURCE_SCOPE_MISSING",
                    "detail": "scope needs <T-###> <path> [path ...]",
                },
                as_json,
            )
            return 2
        from saipen_engine.operations import record_scope

        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        _ho = _ensure_handover(project_root, as_json, dry_run)
        if _ho is not None:
            return _ho
        result = record_scope(
            project_root, args[1], _agent_for(project_root), args[2:], dry_run=dry_run
        )
        _emit(result.to_dict(), as_json)
        return 0 if result.ok else 1
    if command in ("first-publish-confirm", "fpc"):
        if len(args) != 3:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "first-publish-confirm needs <name> <public|private>",
                },
                as_json,
            )
            return 2
        from saipen_engine.operations import confirm_first_publish

        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        _ho = _ensure_handover(project_root, as_json, dry_run)
        if _ho is not None:
            return _ho
        result = confirm_first_publish(
            project_root, _agent_for(project_root), args[1], args[2], dry_run=dry_run
        )
        _emit(result.to_dict(), as_json)
        return 0 if result.ok else 1
    if command in ("ship", "push"):
        if command == "push" and "--sync" in args[1:]:
            sync_rest = [a for a in args[1:] if a != "--sync"]
            sync_opts, sync_pos, sync_err = _parse_value_options(sync_rest, {"--remote": "remote"})
            if sync_err or len(sync_pos) > 1 or (sync_opts.get("remote") and sync_pos):
                _emit(
                    {
                        "ok": False,
                        "code": "VALIDATION_FAILED",
                        "detail": sync_err
                        or (
                            "push --sync accepts at most one remote name "
                            f"(`saipen push --sync [REMOTE]`); got: {' '.join(args[1:])}"
                        ),
                    },
                    as_json,
                )
                return 2
            sync_remote = str(sync_opts.get("remote") or (sync_pos[0] if sync_pos else "") or "").strip() or None
            from saipen_engine.release import ReleaseRefusal, sync_push
            from saipen_engine.release_attempt import record_result

            def _record_sync_attempt(verdict: dict, *, forbidden_by: str = "") -> None:
                if dry_run:
                    return
                logged = record_result(
                    project_root,
                    invocation="push --sync",
                    result=verdict,
                    mode="sync",
                    forbidden_by=forbidden_by,
                )
                if not logged.get("ok"):
                    verdict["attempt_record_error"] = logged.get("error", "unknown")

            try:
                sync_result = sync_push(
                    project_root,
                    remote=sync_remote,
                    dry_run=dry_run,
                    current_capability=_negotiate_capability(project_root),
                )
            except ReleaseRefusal as exc:
                refusal = {
                    "ok": False,
                    "code": exc.code,
                    "detail": exc.detail,
                    "canonical_next_command": getattr(exc, "next_command", None),
                }
                _record_sync_attempt(
                    refusal,
                    forbidden_by=str(getattr(exc, "forbidden_ticket", "") or ""),
                )
                _emit(refusal, as_json)
                return 1
            except ValueError as exc:
                refusal = {"ok": False, "code": "VALIDATION_FAILED", "detail": str(exc)}
                _record_sync_attempt(refusal)
                _emit(refusal, as_json)
                return 1
            _record_sync_attempt(sync_result)
            _emit(sync_result, as_json)
            return 0 if sync_result.get("ok") else 1

        surplus = [a for a in args[1:] if not a.startswith("--")]
        unknown_flags = [a for a in args[1:] if a.startswith("--")]
        if surplus or unknown_flags:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": (
                        f"{command} accepts no arguments; surplus: "
                        f"{' '.join(surplus + unknown_flags)}"
                    ),
                },
                as_json,
            )
            return 2
        from saipen_engine.release import ReleaseRefusal, execute_release, plan_release
        from saipen_engine.release_attempt import record_result

        # T-1881 / SRC-306:R004 (D-06): the ATTEMPT is recorded here, at the
        # public verb, and separately from ticket lifecycle closure. D-06's
        # measured defect was that a session ran `saipen ship` under an
        # explicit prohibition and NO durable record said a publication had
        # even been tried -- the DONE line answered "is this ticket done?" and
        # carried no attempt at all. Every exit below (refusal, wait, local
        # closure, publication) leaves one row, except `--dry-run`: a preview
        # is not an attempt.
        def _record_attempt(
            verdict: dict,
            *,
            ticket: str = "",
            mode: str = "",
            forbidden_by: str = "",
        ) -> None:
            if dry_run:
                return
            logged = record_result(
                project_root,
                invocation=command,
                result=verdict,
                ticket=ticket,
                mode=mode,
                forbidden_by=forbidden_by,
            )
            if not logged.get("ok"):
                # Never silent: an audit trail that can disappear without
                # saying so is a lie (release_attempt's own contract). The
                # release verdict itself is untouched.
                verdict["attempt_record_error"] = logged.get("error", "unknown")

        try:
            # P0#4: inject the freshly negotiated current-session capability so
            # a read-only session cannot PLAN a release. Second-wave P0: the
            # acting identity is the SESSION agent, never persisted STATE.agent.
            plan = plan_release(
                project_root,
                command,
                dry_run=dry_run,
                current_capability=_negotiate_capability(project_root),
                current_agent=_agent_for(project_root),
            )
        except ReleaseRefusal as exc:
            refusal = {
                "ok": False,
                "code": exc.code,
                "detail": exc.detail,
                "canonical_next_command": getattr(exc, "next_command", None),
            }
            # A prohibition refusal is raised BEFORE a plan exists, so there is
            # no plan identity to read. The builder attaches the ticket it
            # found, and without it D-06's own case -- a forbidden attempt --
            # would leave the least informative row in the ledger.
            _record_attempt(
                refusal,
                ticket=str(getattr(exc, "forbidden_ticket", "") or ""),
                forbidden_by=str(getattr(exc, "forbidden_ticket", "") or ""),
            )
            _emit(refusal, as_json)
            return 1
        except ValueError as exc:
            refusal = {"ok": False, "code": "VALIDATION_FAILED", "detail": str(exc)}
            _record_attempt(refusal)
            _emit(refusal, as_json)
            return 1
        result = execute_release(project_root, plan)
        _record_attempt(result, ticket=str(getattr(plan, "ticket_id", "") or ""), mode=str(getattr(plan, "mode", "") or ""))
        if result.get("ok") and getattr(plan, "ticket_id", None):
            _close_finished_receipts(project_root, result, works=[plan.ticket_id])
        _emit(result, as_json)
        return 0 if result.get("ok") else 1
    # ── Autonomous command closure (SAIPEN intent handlers) ────────
    # qq/ee/qqq/eee are protocol semantic operations, not CLI aliases.

    # AUTO-003: CORE section 1.10 phase-trigger verbs. These MUST be
    # recognized as canonical commands, never rejected as "unknown command"
    # which would cause a weak model to improvise a destructive substitute
    # (e.g. `saipen clean` -> `sub clean saihunt`). Each verb routes to the
    # canonical phase trigger (transition_phase / dedicated semantic).
    _PHASE_VERBS = frozenset({"clean", "hunt", "markhunt", "translate", "validate"})
    # CORE § 1.10 repeated-letter rows routing to phase triggers. They are
    # the SAME transitions as the spelled-out verbs -- identical gates,
    # identical writes -- reached through the shared shortcut normalization.
    _SHORTCUT_PHASE_TRIGGERS = {"hh": "HUNT", "aa": "MARKHUNT"}
    if command in _PHASE_VERBS or command in _SHORTCUT_PHASE_TRIGGERS:
        phase = _SHORTCUT_PHASE_TRIGGERS.get(command) or command.upper()
        surplus = args[1:]
        if surplus:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"{command} accepts no arguments; surplus: {' '.join(surplus)}",
                },
                as_json,
            )
            return 2
        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        _ho = _ensure_handover(project_root, as_json, dry_run)
        if _ho is not None:
            return _ho
        result = transition_phase(
            project_root,
            phase,
            _agent_for(project_root),
            ticket_id=None,
            event_text="",
            dry_run=dry_run,
        )
        phase_result = result.to_dict()
        if command == "clean" and result.ok and not dry_run:
            phase_result["clean_execution"] = "PENDING"
            _clean_entry_steps(project_root, phase_result)
        _emit(phase_result, as_json)
        return 0 if result.ok else 1

    if command in ("plan", "dd"):
        # CORE section 1.10: explicit PLAN trigger; `dd` is the closed shortcut alias.
        # `dd` accepts optional free text exactly like `plan`; destination validates.
        if not dry_run and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        _ho = _ensure_handover(project_root, as_json, dry_run)
        if _ho is not None:
            return _ho
        text = " ".join(args[1:]) if len(args) > 1 else ""
        result = transition_phase(
            project_root,
            "PLAN",
            _agent_for(project_root),
            ticket_id=None,
            event_text=text,
            dry_run=dry_run,
        )
        _emit(result.to_dict(), as_json)
        return 0 if result.ok else 1

    if command == "qq":
        refused = _exact_no_args(command, args[1:], as_json)
        if refused is not None:
            return refused
        from saipen_engine.intent import ensure_producer_ready

        result = ensure_producer_ready(
            project_root,
            "saiwiki",
            dry_run=dry_run,
            current_capability=_negotiate_capability(project_root),
            current_agent=_agent_for(project_root),
        )
        _emit(result, as_json)
        return 0 if result.get("ok") else 1
    if command == "prepare":
        invalid_producer = len(args) == 2 and (not args[1].strip() or args[1].startswith("-"))
        if len(args) > 2 or invalid_producer:
            surplus = args[2:] if len(args) > 2 else args[1:]
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "prepare accepts at most one producer name; invalid/surplus: "
                    + " ".join(surplus),
                },
                as_json,
            )
            return 2
        from saipen_engine.intent import ensure_producer_ready

        result = ensure_producer_ready(
            project_root,
            args[1] if len(args) == 2 else "saiwiki",
            dry_run=dry_run,
            current_capability=_negotiate_capability(project_root),
            current_agent=_agent_for(project_root),
        )
        _emit(result, as_json)
        return 0 if result.get("ok") else 1
    if command == "collect":
        # CMD-ROUTING-01 publishes `saipen collect <producer>` (COMMANDS.md,
        # PROTOCOL.md's targeted complete-package path, REGISTRY.json's qqq/eee
        # expansions). It routed nowhere, so the documented integrate path was
        # a dead end while the shortcuts behind it worked. Same engine call the
        # shortcuts already make; the spelled-out verb must not be a second path.
        invalid_producer = len(args) == 2 and (not args[1].strip() or args[1].startswith("-"))
        if len(args) > 2 or invalid_producer:
            surplus = args[2:] if len(args) > 2 else args[1:]
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": "collect accepts at most one producer name; invalid/surplus: "
                    + " ".join(surplus),
                },
                as_json,
            )
            return 2
        from saipen_engine.intent import collect_and_ship_producer

        result = collect_and_ship_producer(
            project_root,
            args[1] if len(args) == 2 else "saiwiki",
            dry_run=dry_run,
            current_capability=_negotiate_capability(project_root),
            current_agent=_agent_for(project_root),
        )
        _emit(result, as_json)
        return 0 if result.get("ok") else 1
    if command in ("ee", "prepare-translate"):
        refused = _exact_no_args(command, args[1:], as_json)
        if refused is not None:
            return refused
        from saipen_engine.intent import ensure_producer_ready

        result = ensure_producer_ready(
            project_root,
            "saitranslate",
            dry_run=dry_run,
            current_capability=_negotiate_capability(project_root),
            current_agent=_agent_for(project_root),
        )
        _emit(result, as_json)
        return 0 if result.get("ok") else 1
    if command in ("qqq", "ship-wiki"):
        refused = _exact_no_args(command, args[1:], as_json)
        if refused is not None:
            return refused
        from saipen_engine.intent import collect_and_ship_producer

        result = collect_and_ship_producer(
            project_root,
            "saiwiki",
            dry_run=dry_run,
            current_capability=_negotiate_capability(project_root),
            current_agent=_agent_for(project_root),
        )
        _emit(result, as_json)
        return 0 if result.get("ok") else 1
    if command in ("eee", "ship-translate"):
        refused = _exact_no_args(command, args[1:], as_json)
        if refused is not None:
            return refused
        from saipen_engine.intent import collect_and_ship_producer

        result = collect_and_ship_producer(
            project_root,
            "saitranslate",
            dry_run=dry_run,
            current_capability=_negotiate_capability(project_root),
            current_agent=_agent_for(project_root),
        )
        _emit(result, as_json)
        return 0 if result.get("ok") else 1
    if command == "pp":
        # CORE § 1.10: `pp` routes to exactly `saipen sub spawn saipython`.
        # No extra arguments -- the row is a closed route, not a family.
        refused = _exact_no_args(command, args[1:], as_json)
        if refused is not None:
            return refused
        return _sub(project_root, ["spawn", "saipython"], as_json, dry_run)
    if command in ("sc", "autonomous-crew"):
        return _crew(project_root, args[1:], as_json, dry_run)
    if command == "hygiene":
        return _hygiene_command(project_root, args[1:], as_json, dry_run)
    if command in ("cc", "continue"):
        return _continue(
            project_root,
            args[1:],
            as_json,
            dry_run,
            shortcut=command == "cc",
            host_bounded="--host-bounded" in args[1:],
        )
    if command == "ss":
        # SRC-024 (audit/11.md): `ss` is RETIRED. It once routed to STOP and
        # its visual/semantic overlap with `sss` (STATUS) made one accidental
        # repeated letter flip control flow between observation and mutation.
        # The tombstone is fail-closed: it reaches NEITHER the stop nor the
        # status implementation, writes zero bytes, and names the two live
        # tokens so a stale agent gets deterministic migration guidance
        # instead of unpredictable model behavior.
        _emit(
            {
                "ok": False,
                "code": "SHORTCUT_RETIRED",
                "route": "ss",
                "detail": (
                    "shortcut `ss` was retired: `st` is `saipen stop` "
                    "(checkpoint and stop), `sss` is read-only `saipen status`"
                ),
                "use_instead": {"stop": "st", "status": "sss"},
            },
            as_json,
        )
        return 1
    if command in ("stop", "st"):
        # CORE § 1.10: `st` routes to `saipen stop` -- checkpoint, digest,
        # halt. Exact one nonterminal STOP carrier; read-only sessions emit
        # chat lines.
        if len(args) > 1:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"stop accepts no arguments; surplus: {' '.join(args[1:])}",
                    "canonical_next_command": "saipen stop",
                },
                as_json,
            )
            return 2
        from saipen_engine.operations import stop_checkpoint

        capability = _negotiate_capability(project_root)
        projection_only = dry_run or capability == "read-only"
        result = stop_checkpoint(
            project_root,
            _agent_for(project_root),
            dry_run=projection_only,
        )
        payload = result.to_dict()
        payload["dry_run"] = dry_run
        payload["route"] = command
        if capability == "read-only":
            payload["mode"] = "read-only"
        if result.ok:
            payload["operation_code"] = payload.get("code")
            payload["code"] = "STOP"
            payload["stop_lifecycle"] = "STOP_TRANSACTION_COMPLETED"
            payload["handback_semantics"] = "HANDBACK_ONLY"
            payload["mutation_authorized"] = False
            payload["host_enforcement"] = {
                "host_cancellation": "UNAVAILABLE",
                "tool_interception": "ADVISORY_OR_UNAVAILABLE",
                "mechanical_boundary": False,
                "note": (
                    "Host tool-call cancellation and mechanical interception "
                    "are host-owned (ZAICODE). "
                    "SAIPEN enforces protocol-side handback only."
                ),
            }
            payload["detail"] = (
                "read-only stop projection"
                if capability == "read-only"
                else ("dry-run stop projection" if dry_run else "stop checkpoint committed")
            )
        _emit(payload, as_json)
        return 0 if result.ok else 1
    if command in ("test", "tt"):
        # CORE § 1.10: `tt` routes to `saipen test` -- read-only suite report.
        if args[1:2] == ["suite"]:
            # T-1658: the project's own declared suite, run by the engine and
            # kept as a typed record. `declare`, `run` and `withdraw` write; the
            # bare form and `status` only read.
            from saipen_engine import suite_record

            if (
                not dry_run
                and _command_mutates("test", args[1:])
                and _negotiate_capability(project_root) == "read-only"
            ):
                return _capability_refusal(as_json)
            payload, exit_code = suite_record.cli(
                project_root, args[2:], agent=_agent_for(project_root), dry_run=dry_run
            )
            payload["route"] = command
            _emit(payload, as_json)
            return exit_code
        if len(args) > 1:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"test accepts no arguments; surplus: {' '.join(args[1:])}",
                    "canonical_next_command": "saipen test",
                },
                as_json,
            )
            return 2
        from saipen_engine.test_runner import canonical_test_plan, run_canonical_suite

        if dry_run:
            _emit(
                {
                    "ok": True,
                    "code": "TEST_PLAN",
                    "detail": "canonical test families planned; zero suites executed",
                    "families": canonical_test_plan(project_root),
                    "dry_run": True,
                    "route": command,
                },
                as_json,
            )
            return 0
        try:
            report = run_canonical_suite(project_root)
            ok = report["ok"]
            _emit(
                {
                    "ok": ok,
                    "code": "TEST_REPORT",
                    "detail": "canonical test families executed in an isolated copy",
                    "families": report["families"],
                    "route": command,
                },
                as_json,
            )
            return 0 if ok else 1
        except Exception as exc:
            _emit(
                {"ok": False, "code": "TEST_REPORT", "detail": f"test harness error: {exc}"},
                as_json,
            )
            return 1
    if command == "campaign":
        from saipen_engine import campaign as campaign_mod
        # T-1947: the engine may not name a producer, so the deployment picks
        # the backend here. This is the one place in shipped code that knows
        # which analysis backend a campaign drives.
        from producer_backends.saipal_adapter import SaipalAdapter

        sub = args[1] if len(args) > 1 else "status"
        if dry_run and sub != "status":
            _emit({"ok": False, "code": "DRY_RUN_UNSUPPORTED", "dry_run": True,
                   "detail": "Campaign mutation is not executed in dry-run mode"}, as_json)
            return 2
        if sub != "status" and _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        ctrl = campaign_mod.CampaignController(project_root, backend=SaipalAdapter())
        if sub == "status":
            # CORE-005: `load_campaign_state` answers None for BOTH "no campaign"
            # and "unreadable campaign", so a corrupt state.json was reported as
            # `ok: true, campaign: null`. Status now carries the inspection
            # verdict and refuses on corruption, staying read-only throughout.
            inspection = campaign_mod.inspect_campaign_state(project_root)
            state_status = inspection.get("status")
            if state_status == campaign_mod.STATE_VALID:
                _emit(
                    {
                        "ok": True,
                        "campaign": inspection.get("state"),
                        "state_status": state_status,
                        "route": command,
                    },
                    as_json,
                )
                return 0
            if state_status == campaign_mod.STATE_ABSENT:
                _emit(
                    {
                        "ok": True,
                        "campaign": None,
                        "state_status": state_status,
                        "route": command,
                    },
                    as_json,
                )
                return 0
            _emit(
                {
                    "ok": False,
                    "campaign": None,
                    "state_status": state_status,
                    "error": inspection.get("error"),
                    "detail": (
                        "A campaign state exists but is not valid; absence and "
                        "corruption are distinct outcomes and status never "
                        "reports the second as success."
                    ),
                    "route": command,
                },
                as_json,
            )
            return 1
        if sub == "admit":
            cid = None
            horizon = "SHORT"
            grant_ref = None
            scope = None
            force_new = False
            custom_budget = {}
            idx = 2
            while idx < len(args):
                arg = args[idx]
                if arg == "--id" and idx + 1 < len(args):
                    cid = args[idx + 1]
                    idx += 2
                elif arg == "--horizon" and idx + 1 < len(args):
                    horizon = args[idx + 1]
                    idx += 2
                elif (arg == "--grant" or arg == "--authority") and idx + 1 < len(args):
                    grant_ref = args[idx + 1]
                    idx += 2
                elif arg == "--scope" and idx + 1 < len(args):
                    scope = args[idx + 1]
                    idx += 2
                elif arg == "--force-new":
                    force_new = True
                    idx += 1
                elif arg == "--max-wall" and idx + 1 < len(args):
                    try:
                        custom_budget["max_wall_seconds"] = float(args[idx + 1])
                    except ValueError:
                        _emit({"ok": False, "code": "INVALID_RESOURCE_BUDGET",
                               "detail": "--max-wall needs a finite positive number"}, as_json)
                        return 2
                    idx += 2
                elif arg == "--max-cycles" and idx + 1 < len(args):
                    try:
                        custom_budget["max_cycles"] = int(args[idx + 1])
                    except ValueError:
                        _emit({"ok": False, "code": "INVALID_RESOURCE_BUDGET",
                               "detail": "--max-cycles needs a positive integer"}, as_json)
                        return 2
                    idx += 2
                elif arg == "--max-generations" and idx + 1 < len(args):
                    try:
                        custom_budget["max_generations"] = int(args[idx + 1])
                    except ValueError:
                        _emit({"ok": False, "code": "INVALID_RESOURCE_BUDGET",
                               "detail": "--max-generations needs a positive integer"}, as_json)
                        return 2
                    idx += 2
                else:
                    _emit({"ok": False, "code": "VALIDATION_FAILED",
                           "detail": f"Unknown or incomplete campaign argument: {arg}"}, as_json)
                    return 2
            res = ctrl.admit_campaign(
                campaign_id=cid,
                horizon=horizon,
                authority_proof_reference=grant_ref,
                authority_scope=scope,
                resource_budget=custom_budget if custom_budget else None,
                force_new=force_new,
            )
            _emit({**res, "route": command}, as_json)
            return 0 if res.get("ok") else 1
        if sub == "step":
            res = ctrl.step()
            _emit({**res, "route": command}, as_json)
            return 0 if res.get("ok") else 1
        if sub == "run":
            # AUT-006: a bounded driver, not a scheduler. The operator (or a
            # host hook) chooses how many steps one invocation may take and
            # the persisted budget still stops it from inside. No new
            # authority is granted here: every step re-verifies the grant.
            bound = 1
            idx = 2
            while idx < len(args):
                arg = args[idx]
                if arg == "--steps" and idx + 1 < len(args):
                    try:
                        bound = int(args[idx + 1])
                    except ValueError:
                        _emit({"ok": False, "code": "INVALID_STEP_BOUND",
                               "detail": "--steps needs a positive integer"}, as_json)
                        return 2
                    idx += 2
                else:
                    _emit({"ok": False, "code": "VALIDATION_FAILED",
                           "detail": f"Unknown or incomplete campaign run argument: {arg}"},
                          as_json)
                    return 2
            res = ctrl.run(max_steps=bound)
            _emit({**res, "route": command}, as_json)
            return 0 if res.get("ok") else 1
        if sub == "cancel":
            res = ctrl.cancel()
            _emit({**res, "route": command}, as_json)
            return 0 if res.get("ok") else 1
        _emit({"ok": False, "code": "VALIDATION_FAILED", "detail": f"unknown campaign subcommand: {sub}"}, as_json)
        return 2

    if command == "ccc":
        # CORE § 1.10: `ccc` is `saipen continue` with converge_target: ship,
        # then SHIP, then stages J-M. Minimal deterministic entry per Wave 1:
        # validate, checkpoint active work, set converge ship, clear goal counters,
        # write pre-SHIP source marker, return nonterminal carrier.
        if len(args) > 1:
            _emit(
                {
                    "ok": False,
                    "code": "VALIDATION_FAILED",
                    "detail": f"ccc accepts no arguments; surplus: {' '.join(args[1:])}",
                    "canonical_next_command": "saipen ccc",
                },
                as_json,
            )
            return 2
        if _negotiate_capability(project_root) == "read-only":
            return _capability_refusal(as_json)
        from saipen_engine.operations import enter_ship_convergence

        result = enter_ship_convergence(
            project_root,
            _agent_for(project_root),
            dry_run=dry_run,
        )
        payload = result.to_dict()
        payload["dry_run"] = dry_run
        if result.ok:
            payload.update(
                {
                    "execution_intent": "converge",
                    "converge_target": "ship",
                    "route": command,
                }
            )
        _emit(payload, as_json)
        return 0 if result.ok else 1
    # CORE § 1.10 fail-closed floor: a token that IS a declared shortcut but
    # has no deterministic executor in this adapter is REFUSED with its exact
    # canonical route named -- never "unknown command" (which invites a weak
    # model to improvise a substitute, the AUTO-003 defect), and never a
    # guessed partial execution. Cyrillic twins are already folded above, so
    # this refusal is identical for a row and its twin by construction.
    _shortcut_table = load_shortcut_table(PROTOCOL_DIR)
    if command in _shortcut_table:
        _emit(
            {
                "ok": False,
                "code": "SHORTCUT_NOT_EXECUTABLE",
                "detail": f"{command} resolves to `{_shortcut_table[command]}` "
                "(CORE § 1.10); this deterministic adapter implements no "
                "executor for that row -- execute the exact row's semantics "
                "at the agent layer, never a guessed substitute",
            },
            as_json,
        )
        return 1
    # T-1159: an unknown command in a project whose `saipen_home` names a
    # DIFFERENT SAIPEN install than the one executing is runtime drift (the
    # observed stale-installed-skill incident), never a bare project error.
    drift = _runtime_drift_payload(project_root, command)
    if drift is not None:
        _emit(drift, as_json)
        if not as_json:
            print("SAIPEN RUNTIME DRIFT")
            print(
                f"Project protocol: {drift['project_protocol']['home']} "
                f"(v{drift['project_protocol']['version']})"
            )
            print(f"Runtime protocol: {drift['runtime']['home']} (v{drift['runtime']['version']})")
            print(f"Command required by project: {command}")
            print("Runtime cannot execute it safely.")
            print(f"Action: {drift['action']}")
        return 2
    from saipen_engine.command_effects import nested_routes

    # EXACT-NAMESPACE-01 (T-1968): a token owned by a FOREIGN protocol is not a
    # typo and must not be refused like one. The field failure: an agent told to
    # run `/saipen continue` in a `.saipen` project loaded SAIPAL instead, got
    # NO_HOME from it, then moved into the SAIPAL repository. Naming the owner,
    # the route it answers, and the standing NO_HOME rule removes the ambiguity
    # a bare "unknown command" left in place.
    from saipen_engine.commands import foreign_protocol_owner

    foreign = foreign_protocol_owner(command)
    if foreign is not None:
        name = str(foreign.get("name") or "another protocol")
        invocation = " ".join(str(part) for part in args)
        refusal = str(foreign.get("refusal") or "").strip()
        if refusal and not refusal.endswith("."):
            refusal += "."
        foreign_payload = {
            "ok": False,
            "code": "FOREIGN_PROTOCOL_COMMAND",
            "protocol": name,
            "requested_command": invocation,
            "foreign_protocol": foreign,
            "detail": (
                f"`{invocation}` is a {name} command, not a saipen command. "
                f"{refusal} An explicit SAIPEN command is never satisfied by a "
                "different protocol."
            ).strip(),
            "no_home_substitution": (
                f"If {name} answers NO_HOME, that is expected in a .saipen "
                "project: it is never repaired by changing directory, searching "
                "for its home, or creating one."
            ),
            "next_action": (
                "run the saipen command you actually need (for an explicit "
                "`/saipen continue` that is `saipen continue`), or name "
                f"{name} deliberately if that protocol is what you want"
            ),
        }
        if as_json:
            _emit(foreign_payload, as_json)
        else:
            print(foreign_payload["detail"])
            print(foreign_payload["no_home_substitution"])
            print(f"Action: {foreign_payload['next_action']}")
        return 2

    detail = f"unknown command: {command}"
    routes = nested_routes(command)
    if routes:
        # T-1767: name the real spelling; a bare refusal sent executors to
        # report a present capability as missing.
        detail += f"; it is dispatched as {' or '.join(routes)}"
    if as_json:
        payload = {"ok": False, "code": "VALIDATION_FAILED", "detail": detail}
        if routes:
            payload["dispatched_as"] = routes
        _emit(payload, as_json)
    else:
        print(detail)
    return 2


#: Per-invocation globals `_main_entry` writes while parsing one command line.
#: `main` restores them around every call so repeated in-process invocations
#: (tests, embedded hosts) cannot inherit a previous call's actor or roots.
_MAIN_INVOCATION_GLOBALS = (
    "_AGENT_OVERRIDE",
    "_RUNTIME_INFO_OVERRIDE",
    "_ENTRY_HINT_ROOT",
    "_TELEGRAM_ROOT",
    "_BOUNDARY_ROOT",
    "_SUITE_HINT_ROOT",
)


def main(argv: list[str] | None = None) -> int:
    """Re-entrant entry point: per-invocation globals never leak.

    The measured defect (T-2276): an in-process `main(... --agent test-agent)`
    left `_AGENT_OVERRIDE` set, so the NEXT in-process call routed its fixture
    under a foreign actor, skipped its own conformance gate and never reached
    the auto-doctor -- two continuation tests failed only when the suite ran
    them after such a module. A one-shot process never noticed; an embedder
    always does. Save and restore the complete set around every invocation.
    """
    saved = {name: globals().get(name) for name in _MAIN_INVOCATION_GLOBALS}
    try:
        return _main_entry(argv)
    finally:
        for name, value in saved.items():
            globals()[name] = value


if __name__ == "__main__":
    sys.exit(main())
