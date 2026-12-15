"""Context compiler -- saipen context cold/hot/audit (NITRO M9 + IV, T-600).

Consumes the NOW-TRUSTWORTHY mechanical layer: the engine's parsers
(saipen_engine.state/board/log), ProjectSnapshot, and the phase DFA. It emits
BOUNDED compact surfaces a cold/hot agent consumes instead of re-reading raw
canonical files. All read-only: zero bytes written.

- `context cold`: the minimal cold-start surface (STATE fields + exact next
  ticket + BOARD orientation map + LOG tail + phase-doc routing) as a compact
  deterministic artifact.
- `context hot`: the current-work surface (status + next + active ticket +
  recent LOG events + recovery state).
- `context audit`: a bounded bytes/tokens accounting per source, with an
  HONEST projection metric (projection_reduction_bytes = raw canonical bytes
  minus cold-surface bytes -- never a claim about "unchanged" revisions).

PROJECTION INTEGRITY (NITRO dogfood IV, T-600):

- STRUCTURAL BUDGETING, never global string chopping. Mandatory sections are
  emitted in FULL and are never truncated away; only the optional orientation
  (BOARD MAP) and bounded evidence (LOG tail) shrink, in that priority order.
  Priority: recovery/conflict > computed next action > exact full active/next
  ticket > STATE essentials > required routed phase doc > exact needs/verify >
  bounded LOG evidence > optional BOARD orientation.
- The exact routed/active ticket lives in a protected `## NEXT TICKET`
  section OUTSIDE any orientation truncation; the BOARD MAP is a bounded
  orientation that at most shows N non-protected entries and then a truthful
  `... +K more`.
- METRICS DESCRIBE THE EMITTED SURFACE. bytes == len(surface.encode('utf-8')),
  characters == len(surface), tokens are estimated from the exact surface.
  pre_bound_bytes / truncation_bytes are reported SEPARATELY as projection
  economics, never labeled as model-visible bytes.

The compiler NEVER re-parses: every field is derived through the shared
parsers/snapshot, so it cannot drift from what the engine sees.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from .board import parse_board
from .log import HistoryOwnershipError
from .result import Result
from .work_exhaustion import discovery_evidence

_TAIL_EVENTS = 12
_BOARD_CAP = 8


def _tokens(text: str) -> int:
    """Rough deterministic token estimate: words + punctuation clusters."""
    words = len(re.findall(r"\b\w+\b", text))
    symbols = len(re.findall(r"[^\w\s]", text))
    return words + symbols


def _bytes(text: str) -> int:
    """REAL UTF-8 byte count -- len(str) counts characters, not bytes, and
    this protocol is multilingual (NITRO dogfood II)."""
    return len(text.encode("utf-8"))


def _state_fields(state: dict) -> str:
    """The CLOSED operational-essentials projection (T-1003 carrier-loss
    wave). A cold projection may omit detail, NEVER a fact that changes
    authorization or routing. Every field the router/release/crew/
    capability/version-guard branches on is either emitted here or replaced
    by its mechanically-derived decision (`saipen_home_present`).
    """
    lines = []
    for key in (
        "phase",
        "task",
        "next_action",
        "blocker",
        "agent",
        "mode",
        "saipen_version",
        "saipen_home",
        "execution_intent",
        "converge_target",
        "requires",
        "goal_waves",
        "goal_tickets",
        "continuation_authority",
        "authority_source",
        "authority_until",
        "safety_valve_mode",
        "goal_ingress",
        "last_event",
        "updated",
    ):
        if key in state:
            value = state[key]
            if isinstance(value, (list, tuple)):
                value = ", ".join(str(v) for v in value)
            lines.append(f"{key}: {value}")
    return "\n".join(lines)


def _home_present(state: dict) -> str:
    """The mechanically-derived effective home-availability decision: the
    version guard/boot layer branches on whether the pointed-to SAIPEN home
    is actually present, so the cold surface must expose that decision, not
    only the raw pointer (T-1003 carrier-loss wave)."""
    home = state.get("saipen_home")
    if not home:
        return "none"
    try:
        return "true" if Path(str(home)).is_dir() else "false"
    except (OSError, ValueError):
        return "false"


def _userperson_section(effective: dict) -> str:
    """Compact mandatory activation signal; never embeds preference text."""
    if not effective.get("active"):
        return ""
    return "\n".join(
        [
            "## USERPERSON",
            "active: true",
            f"global_present: {str(effective['global']['present']).lower()}",
            f"project_present: {str(effective['project']['present']).lower()}",
            f"effective_fingerprint: {effective['effective_fingerprint']}",
            "load: saipen userperson show --effective --json",
        ]
    )


def _source_receipts_section(receipts: list[dict]) -> str:
    """Compact activation signal; original bodies remain targeted/JIT."""
    if not receipts:
        return ""
    shown = receipts[:8]
    lines = ["## SOURCE RECEIPTS", f"active: {len(receipts)}"]
    for item in shown:
        lines.append(
            f"- {item['receipt']} work={item.get('linked_work') or 'none'} "
            f"coverage={item.get('terminal', 0)}/{item.get('requirements', 0)} "
            f"unresolved={item.get('unresolved', 0)}"
        )
    if len(receipts) > len(shown):
        lines.append(f"... +{len(receipts) - len(shown)} more")
    lines.append("load: saipen source show <SRC-ID> --json")
    return "\n".join(lines)


def _xpatch_section(summary: dict) -> str:
    """ONE line of foreign-patch reality, or nothing (T-1256).

    Minimal UI, maximal proof: a cold agent needs to know that attributed
    foreign changes exist before it reads the tree, not a dashboard. The
    receipt itself carries who/why/which bytes, and is opened on demand.
    """
    if not summary:
        return ""
    if not (summary["unreviewed"] or summary["verified"] or summary["conflicting"]):
        return ""
    return summary["line"] + "\nload: .saipen/exchange/xpatch/<XP-ID>/intent.json"


def _board_map(
    buckets: dict[str, list[dict]], full_ticket: str | None = None, cap: int = _BOARD_CAP
) -> str:
    """Board ORIENTATION projection, TRUTHFULLY bounded (NITRO dogfood IV,
    T-600).

    At most `cap` NON-protected entries are emitted per section, followed by
    a truthful `... +K more` naming the exact number omitted. The exact
    routed/active ticket is a protected exception: it is ALWAYS emitted in
    full (raw line, needs + verify + description intact) and never counts
    against the cap. The old projection printed every ticket AND then
    '+N more' -- logically false; this one prints N, then names the real K.
    """
    lines = []
    for section in ("## DOING", "## TODO", "## BLOCKED", "## DONE"):
        tickets = buckets.get(section, [])
        lines.append(f"{section} ({len(tickets)})")
        emitted = 0
        skipped = 0
        for ticket in tickets:
            if full_ticket and ticket["id"] == full_ticket:
                lines.append(f"  - {ticket['raw'].strip()}")
                continue
            if emitted >= cap:
                skipped += 1
                continue
            desc = (ticket["description"] or "").replace(" | ", " / ")
            lines.append(f"  - {ticket['id']} [{ticket['checkbox']}] {desc[:80]}")
            emitted += 1
        if skipped:
            lines.append(f"  ... +{skipped} more")
    return "\n".join(lines)


def _next_ticket_section(board: dict, ticket_id: str | None) -> str:
    """The PROTECTED exact-ticket section (NITRO dogfood IV, T-600).

    The complete canonical ticket line -- ID, priority, description, needs,
    verify, blocker -- emitted in full and OUTSIDE any orientation
    truncation. The next ticket can never disappear because DONE history was
    long."""
    if not ticket_id or ticket_id not in board["tickets"]:
        return "no routed ticket"
    return board["tickets"][ticket_id]["raw"].strip()


def _log_tail(event_lines, count: int = _TAIL_EVENTS) -> str:
    """Project the bounded LOG tail from ONE pre-parsed pass (T-1014).

    `event_lines` is the call-scoped tuple of raw event lines, filtered once
    by the caller; slicing per budget costs zero re-parsing, so the complete
    LOG is parsed exactly once per command instead of once per budget probe.
    `event_lines[-0:]` is the ENTIRE list (Python: -0 == 0), so a `count` of
    0 must be branched explicitly to emit ZERO events -- never the full
    history. A shrinking budget reaching count=0 collapses to the empty
    surface, so LOG bytes never increase as the limit descends
    (hostile-regression, P1#6)."""
    if not event_lines:
        return "(no events)"
    if count <= 0:
        return ""
    return "\n".join(event_lines[-count:])


def _load_context_inputs(root: Path) -> dict:
    """ONE call-scoped capture of the canonical context world.

    Reads STATE/BOARD docs, one pending-scan, and one complete LOG snapshot
    exactly once per call. cold/hot/audit renderers reuse this single
    captured world when called through audit; the public APIs still load
    fresh when called alone. Nothing is retained globally or across calls.

    W2-005: the snapshot's exact STATE/BOARD bytes are the coherent generation
    for rendering/routing/validation; no second independent read of those files
    is performed, so a commit between reads cannot mix generations.
    """
    from .snapshot import ProjectSnapshot
    from .state import parse_state_or_error
    from .journal import scan_pending
    from .intake import active_receipts
    from userperson import effective_profile

    snap = ProjectSnapshot.capture(root)
    state_text = snap.state_text
    board_text = snap.board_text
    log_snap = snap.history
    state, state_error = parse_state_or_error(state_text)
    board = parse_board(board_text)
    # T-2040: ONE owner observation of publication and source identity, captured
    # beside STATE/BOARD rather than re-derived by each renderer. Both carriers
    # are threaded to discovery and the router unchanged; a second read here is
    # exactly how two consumers disagree about one tree.
    from freshness import compute_source_identity
    from .outcome_truth import read_publication_evidence

    try:
        source_identity = compute_source_identity(root)
    except Exception:
        source_identity = None
    publication_evidence = read_publication_evidence(
        root, tickets=board["tickets"], history=log_snap,
    )
    _pending, _conflicts = scan_pending(root)
    # T-1014: the raw event lines are captured EXACTLY ONCE by
    # `read_history_snapshot` (in the same pass that builds `events`) and
    # reused verbatim here -- cold/hot/audit projections and every `_fit`
    # budget probe slice this same tuple instead of re-parsing the complete
    # LOG text a second time. Nothing is retained globally or across calls.
    log_event_lines = log_snap.event_lines
    userperson = effective_profile(root)
    source_receipts = active_receipts(root)
    return {
        "root": root,
        "state_text": state_text,
        "board_text": board_text,
        "log_text": log_snap.text,
        "log_tail": log_snap.tail,
        "log_event_lines": log_event_lines,
        "state": state,
        "state_error": state_error,
        "board": board,
        "pending": [op["op_id"] for op in _pending],
        "conflicts": [op["op_id"] for op in _conflicts],
        "corrupt": [op for op in _pending if op.get("corrupt")],
        "snap": snap,
        "userperson": userperson,
        "source_receipts": source_receipts,
        "xpatch": _xpatch_summary(root),
        "source_identity": source_identity,
        "publication_evidence": publication_evidence,
    }


def _xpatch_summary(root: Path) -> dict:
    """Foreign-patch counts for the cold surface; never fatal.

    A broken exchange namespace must not take down the cold start -- the
    receipts are ADDITIONAL evidence, and their own problems already surface
    through convergence attribution.
    """
    try:
        from .xpatch import summary as xpatch_summary

        return xpatch_summary(root)
    except Exception:
        return {}


def _load_inputs_checked(root: Path) -> Result | dict:
    """ONE call-scoped capture, converted to the deterministic read-only
    failure contract (second-wave P1).

    A symlinked/junction/reparse or non-regular history node raises
    `HistoryOwnershipError` (external bytes must never enter the digest or the
    ledger); an unreadable canonical file raises OSError. Both MUST surface as
    the same structured `VALIDATION_FAILED` result other read-only commands
    return -- never a raw traceback, and never a partial surface built from
    what could be read before the refusal.

    A CORRUPT recovery receipt is NOT a render-blocker (T-2279): rendering
    reads STATE/BOARD/LOG, none of which depend on the refused receipt's
    bytes, and a blinded agent is exactly the untracked-work failure mode the
    refusal was trying to prevent. Corrupt receipts travel as observation
    facts (`inputs["corrupt"]`) into every RECOVERY section, which states the
    exact scope of the block (new canonical writes) and the read-only
    inspection command; the fail-closed gate for new mutations lives in
    `journal.recovery_preflight`, where it stays."""
    try:
        return _load_context_inputs(root)
    except HistoryOwnershipError as exc:
        return Result(
            ok=False,
            code="VALIDATION_FAILED",
            op_id="",
            message=f"history-ownership: {exc}",
            data={},
        )
    except (OSError, ValueError) as exc:
        from userperson import UserpersonError

        if isinstance(exc, UserpersonError):
            return Result(
                ok=False,
                code="VALIDATION_FAILED",
                op_id="",
                message=exc.detail,
                data={"scope": exc.scope, "userperson_code": exc.code},
            )
        return Result(
            ok=False,
            code="VALIDATION_FAILED",
            op_id="",
            message=f"history-ownership: {type(exc).__name__}: {exc}",
            data={},
        )


def _fit(
    fixed: str,
    limit: int,
    board_fn,
    log_fn,
    board_header: str = "## BOARD MAP",
    log_header: str = "## LOG TAIL",
) -> tuple[str, str]:
    """STRUCTURAL budgeting (NITRO dogfood IV, T-600).

    `fixed` is the concatenated mandatory prefix -- recovery/conflict, computed
    next action, exact next ticket, STATE essentials, routed phase doc,
    needs/verify -- and is NEVER truncated. The BOARD orientation is the most
    optional section, so it shrinks FIRST (down to its protected-exception
    form); only when it is gone does the bounded LOG evidence shrink. If the
    mandatory prefix alone exceeds the limit, it is still emitted in full: the
    budget is a projection target, never a license to cut the instruction
    required to execute the task. Returns (board_text, log_text).

    Every fit decision is made on the EXACT final surface -- including the
    section wrapper headers and the joining newline -- measured in REAL UTF-8
    bytes via `_bytes`, never character counts: a multilingual or
    boundary-sized surface must not exceed its declared byte budget while
    optional sections could still shrink (T-1003). The one documented
    exception is preserved: mandatory content alone exceeding the limit stays
    untruncated and measurable.
    """

    def surface_bytes(board_text: str, log_text: str) -> int:
        body = (
            fixed
            + "\n"
            + log_header
            + "\n"
            + log_text
            + "\n"
            + board_header
            + "\n"
            + board_text
            + "\n"
        )
        return _bytes(body)

    _b_memo = {}

    def _b(c):
        if c not in _b_memo:
            _b_memo[c] = board_fn(c)
        return _b_memo[c]

    _l_memo = {}

    def _l(c):
        if c not in _l_memo:
            _l_memo[c] = log_fn(c)
        return _l_memo[c]

    for board_cap in (8, 6, 4, 2, 0):
        board_text = _b(board_cap)
        log_full = _l(12)
        if surface_bytes(board_text, log_full) <= limit:
            return board_text, log_full
    for log_count in (12, 10, 8, 6, 4, 2, 0):
        log_text = _l(log_count)
        if surface_bytes(_b(0), log_text) <= limit:
            return _b(0), log_text
    return _b(0), _l(0)


def context_cold(
    project_root: Path | str,
    limit: int = 4000,
    _inputs: dict | None = None,
    current_agent: str | None = None,
    _routed: dict | None = None,
) -> Result:
    """Minimal cold-start surface with STRUCTURAL budgeting.

    Uses the SHARED router (NITRO dogfood II), so it cannot echo a stale
    next_action. Metrics describe the FINAL emitted surface: bytes ==
    len(surface.encode('utf-8')), characters == len(surface) (NITRO dogfood
    IV, T-600). `_inputs` is the call-scoped capture from
    `_load_context_inputs` (audit reuses one world); when None the public
    API loads a fresh world itself."""
    root = Path(project_root)
    inputs = _inputs if _inputs is not None else _load_inputs_checked(root)
    if isinstance(inputs, Result):
        return inputs
    state_text = inputs["state_text"]
    board_text = inputs["board_text"]
    log_event_lines = inputs["log_event_lines"]
    state = inputs["state"]
    state_error = inputs["state_error"]
    if state_error:
        return Result(
            ok=False,
            code="VALIDATION_FAILED",
            op_id="",
            message=f"state-malformed: {state_error}",
            data={},
        )
    board = inputs["board"]
    pending = inputs["pending"]
    conflicts = inputs["conflicts"]
    corrupt = inputs["corrupt"]
    corrupt_ids = [op.get("op_id") for op in corrupt if op.get("op_id")]
    from .router import load_for_action, route_next, routing_failure_code

    # P0#4: the cold-start projection routes under the CURRENT-SESSION
    # capability, never the persisted STATE.mode -- a read-only session is
    # handed an inspect-only action even when the last handshake was full.
    # Second-wave P0: claim truth is judged relative to the SESSION identity,
    # never to persisted STATE.agent.
    from .capability import negotiate_capability
    from .router import pending_append_projection, queued_source_projection

    routed = (
        _routed
        if _routed is not None
        else route_next(
            state_text,
            board_text,
            pending,
            conflicts,
            current_capability=negotiate_capability(),
            current_agent=current_agent,
            snap=inputs["snap"],
            queued_source=queued_source_projection(root),
            pending_append=pending_append_projection(root),
            project_root=root,
            corrupt_ops=corrupt_ids,
            publication_evidence=inputs["publication_evidence"],
            **discovery_evidence(
                root, state=state, tickets=board["tickets"],
                pending_ops=pending, conflict_ops=conflicts,
                publication_evidence=inputs["publication_evidence"],
                source_identity=inputs["source_identity"],
                history=inputs["snap"].history,
            ),
        )
    )
    if not routed.get("ok") and routing_failure_code(routed) == "VALIDATION_FAILED":
        # A malformed surface must not project a healthy cold start: the
        # router's diagnostics propagate instead, recovery flags stay
        # truthful (T-1003 hostile findings).
        return Result(
            ok=False,
            code="VALIDATION_FAILED",
            op_id="",
            message=f"{routed.get('reason')}: " + str(routed.get("detail", "")),
            data={
                "recovery_pending": bool(pending),
                "recovery_conflict": bool(conflicts),
                "conflict_ops": conflicts,
                "pending_ops": pending,
            },
        )
    next_ticket = routed.get("ticket")
    # phase_doc derives from the ROUTED action, never from the persisted
    # STATE.phase -- action and instructions can never disagree.
    phase_doc = load_for_action(routed.get("action"))

    # SRC-020: KNOWLEDGE is targeted decision context, never cold-start bulk.
    # Exact source reads prove index freshness; only selected bodies reach
    # model context. Missing/stale projections fall back read-only. A match adds
    # card claim/Why/evidence to the protected decision surface.
    from .knowledge import render_retrieval, retrieve

    objective = _next_ticket_section(board, next_ticket)
    knowledge_result = retrieve(root, objective)
    knowledge_section = render_retrieval(knowledge_result)

    # MANDATORY prefix (never truncated): recovery/conflict, computed next
    # action, the exact full next ticket (needs + verify included), STATE
    # essentials, routed phase doc.
    mandatory = [
        "## RECOVERY",
        f"recovery_pending: {bool(pending)}",
        f"recovery_conflict: {bool(conflicts)}",
        f"recovery_corrupt: {bool(corrupt)}",
        f"conflict_ops: {', '.join(conflicts) or 'none'}",
        f"corrupt_ops: {', '.join(corrupt_ids) or 'none'}",
    ]
    if corrupt:
        # T-2279: the corrupt banner states the exact scope of the block --
        # new canonical writes -- so a read-only agent keeps working instead
        # of declaring the whole protocol dead. The inspection command is
        # the one that WORKS on corrupt evidence.
        first = corrupt[0]
        mandatory.extend([
            (
                "corrupt evidence blocks new canonical writes only; "
                "read-only commands still work"
            ),
            f"inspect: saipen recover inspect {first.get('op_id', '?')}",
            "settle: operator decision (OPERATOR_DECISION_REQUIRED)",
        ])
    mandatory.extend([
        "",
        "## ROUTED NEXT",
        f"action: {routed.get('action')}",
        f"reason: {routed.get('reason')}",
        f"ticket: {next_ticket or 'none'}",
        "",
        "## NEXT TICKET",
        _next_ticket_section(board, next_ticket),
        "",
        "## STATE",
        _state_fields(state),
        f"saipen_home_present: {_home_present(state)}",
    ])
    from .project_hygiene import discover_layout

    hygiene = discover_layout(root)
    mandatory.extend([
        "",
        "## PROJECT HYGIENE",
        f"workspace_root: {hygiene['workspace_root']}",
        f"source_roots: {', '.join(hygiene['source_roots']) or 'project-native'}",
        f"test_roots: {', '.join(hygiene['test_roots']) or 'project-native'}",
        f"input_roots: {', '.join(hygiene['input_roots'])}",
        f"output_roots: {', '.join(hygiene['output_roots'])}",
        "Temporary artifacts use _work/<class>/run-<id>/ with RUN.json ownership.",
        "Preserve unknown files, active runs, inputs, outputs and durable evidence.",
    ])
    userperson_section = _userperson_section(inputs["userperson"])
    if userperson_section:
        mandatory.extend(["", userperson_section])
    source_section = _source_receipts_section(inputs["source_receipts"])
    if source_section:
        mandatory.extend(["", source_section])
    xpatch_section = _xpatch_section(inputs.get("xpatch") or {})
    if xpatch_section:
        mandatory.extend(["", xpatch_section])
    if knowledge_section:
        mandatory.extend(["", knowledge_section])
    mandatory.extend(["", "## ROUTING", f"phase_doc: {phase_doc}"])
    fixed = "\n".join(mandatory) + "\n"

    # Bucket tickets exactly once
    buckets = {s: [] for s in ("## DOING", "## TODO", "## BLOCKED", "## DONE")}
    for t in board.get("tickets", {}).values():
        if t["section"] in buckets:
            buckets[t["section"]].append(t)

    # FULL unbounded body, for the honest pre-bound economics.
    full_body = (
        fixed
        + "\n"
        + (
            "## LOG TAIL\n" + _log_tail(log_event_lines) + "\n"
            "## BOARD MAP\n" + _board_map(buckets, full_ticket=next_ticket) + "\n"
        )
    )

    # STRUCTURAL fit: BOARD orientation shrinks before LOG evidence.
    board_part, log_part = _fit(
        fixed,
        limit,
        lambda cap: _board_map(buckets, full_ticket=next_ticket, cap=cap),
        lambda count: _log_tail(log_event_lines, count),
    )
    body = fixed + "\n" + ("## LOG TAIL\n" + log_part + "\n## BOARD MAP\n" + board_part + "\n")
    pre_bound = len(full_body.encode("utf-8"))
    emitted = len(body.encode("utf-8"))
    return Result(
        ok=True,
        code="CONTEXT_COLD",
        data={
            "surface": body,
            "bytes": emitted,
            "characters": len(body),
            "tokens": _tokens(body),
            "pre_bound_bytes": pre_bound,
            "truncation_bytes": max(0, pre_bound - emitted),
            "knowledge": {
                "index": knowledge_result.get("index"),
                "retrieved": len(knowledge_result.get("retrieved") or []),
                "loaded_paths": knowledge_result.get("loaded_paths") or [],
                "metadata_scanned": knowledge_result.get("metadata_scanned", 0),
            },
        },
    )


def context_hot(
    project_root: Path | str,
    limit: int = 3000,
    _inputs: dict | None = None,
    current_agent: str | None = None,
    _routed: dict | None = None,
) -> Result:
    """Current-work surface: STATE + computed next + active ticket + recent
    LOG + recovery state. Shares the router (NITRO dogfood II); metrics
    describe the emitted surface (NITRO dogfood IV, T-600). `_inputs` is the
    call-scoped capture from `_load_context_inputs` (audit reuses one world);
    when None the public API loads a fresh world itself."""
    root = Path(project_root)
    inputs = _inputs if _inputs is not None else _load_inputs_checked(root)
    if isinstance(inputs, Result):
        return inputs
    state_text = inputs["state_text"]
    board_text = inputs["board_text"]
    log_event_lines = inputs["log_event_lines"]
    state = inputs["state"]
    state_error = inputs["state_error"]
    if state_error:
        return Result(
            ok=False,
            code="VALIDATION_FAILED",
            op_id="",
            message=f"state-malformed: {state_error}",
            data={},
        )
    board = inputs["board"]
    doing = [t for t in board["tickets"].values() if t["section"] == "## DOING"]
    pending = inputs["pending"]
    conflicts = inputs["conflicts"]
    corrupt = inputs["corrupt"]
    corrupt_ids = [op.get("op_id") for op in corrupt if op.get("op_id")]
    from .router import (
        pending_append_projection,
        queued_source_projection,
        route_next,
        routing_failure_code,
    )

    # P0#4: same current-session capability authority as the cold-start
    # projection above. Second-wave P0: same session-agent claim truth.
    from .capability import negotiate_capability

    routed = (
        _routed
        if _routed is not None
        else route_next(
            state_text,
            board_text,
            pending,
            conflicts,
            current_capability=negotiate_capability(),
            current_agent=current_agent,
            snap=inputs["snap"],
            queued_source=queued_source_projection(root),
            pending_append=pending_append_projection(root),
            project_root=root,
            corrupt_ops=corrupt_ids,
            publication_evidence=inputs["publication_evidence"],
            **discovery_evidence(
                root, state=state, tickets=board["tickets"],
                pending_ops=pending, conflict_ops=conflicts,
                publication_evidence=inputs["publication_evidence"],
                source_identity=inputs["source_identity"],
                history=inputs["snap"].history,
            ),
        )
    )
    if not routed.get("ok") and routing_failure_code(routed) == "VALIDATION_FAILED":
        return Result(
            ok=False,
            code="VALIDATION_FAILED",
            op_id="",
            message=f"{routed.get('reason')}: " + str(routed.get("detail", "")),
            data={
                "recovery_pending": bool(pending),
                "recovery_conflict": bool(conflicts),
                "conflict_ops": conflicts,
                "pending_ops": pending,
            },
        )

    fixed_lines = [
                "## NOW",
                _state_fields(state),
                f"claimed_ticket: {doing[0]['id'] if doing else None}",
                "",
                "## COMPUTED NEXT",
                f"action: {routed.get('action')}",
                f"reason: {routed.get('reason')}",
                f"ticket: {routed.get('ticket') or 'none'}",
                "",
                "## MACHINE",
                f"recovery_pending: {bool(pending)}",
                f"recovery_conflict: {bool(conflicts)}",
                f"recovery_corrupt: {bool(corrupt)}",
                f"pending_ops: {', '.join(pending) or 'none'}",
                f"corrupt_ops: {', '.join(corrupt_ids) or 'none'}",
                f"log_tail_event: {inputs['log_tail']}",
    ]
    if corrupt:
        first = corrupt[0]
        fixed_lines.extend([
            (
                "corrupt evidence blocks new canonical writes only; "
                "read-only commands still work"
            ),
            f"inspect: saipen recover inspect {first.get('op_id', '?')}",
            "settle: operator decision (OPERATOR_DECISION_REQUIRED)",
        ])
    userperson_section = _userperson_section(inputs["userperson"])
    if userperson_section:
        fixed_lines.extend(["", userperson_section])
    source_section = _source_receipts_section(inputs["source_receipts"])
    if source_section:
        fixed_lines.extend(["", source_section])
    fixed = "\n".join(fixed_lines) + "\n"
    full_body = fixed + "\n## RECENT LOG\n" + _log_tail(log_event_lines) + "\n"
    log_part = _log_tail(log_event_lines)
    # STRUCTURAL fit: RECENT LOG is the only optional section in hot. The
    # decision is made on the EXACT final surface (wrapper header + joining
    # newline included) in REAL UTF-8 bytes -- character counts would let a
    # multilingual surface exceed its declared budget (T-1003).
    for count in (12, 10, 8, 6, 4, 2, 0):
        log_part = _log_tail(log_event_lines, count)
        candidate = fixed + "\n## RECENT LOG\n" + log_part + "\n"
        if _bytes(candidate) <= limit:
            break
    body = fixed + "\n## RECENT LOG\n" + log_part + "\n"
    pre_bound = len(full_body.encode("utf-8"))
    emitted = len(body.encode("utf-8"))
    return Result(
        ok=True,
        code="CONTEXT_HOT",
        data={
            "surface": body,
            "bytes": emitted,
            "characters": len(body),
            "tokens": _tokens(body),
            "pre_bound_bytes": pre_bound,
            "truncation_bytes": max(0, pre_bound - emitted),
        },
    )


def context_audit(project_root: Path | str) -> Result:
    """Bytes/tokens accounting per source with an HONEST projection metric.

    `projection_reduction_bytes` = raw canonical bytes minus cold-surface
    bytes: it measures what the projection omits, NOT what is "unchanged"
    across revisions (NITRO dogfood II renames the old dishonest
    repeated_unchanged_bytes)."""
    root = Path(project_root)
    # ONE call-scoped capture: STATE/BOARD docs, one pending scan and one
    # complete LOG snapshot feed the source accounting AND both projections,
    # so audit never rescans/rerereads the same canonical world (T-1003, NITRO
    # perf pass). LOG evidence covers the SAME complete sealed+active history
    # the snapshot measures: an empty active LOG with sealed events must never
    # read as "(no events)" next to a non-empty log_tail.
    inputs = _load_inputs_checked(root)
    if isinstance(inputs, Result):
        return inputs
    sources = {
        "STATE.md": inputs["state_text"],
        "BOARD.md": inputs["board_text"],
        "LOG history (sealed + active)": inputs["log_text"],
    }
    source_byte_counts: dict[str, int] = {}
    effective = inputs["userperson"]
    for scope, label in (("global", "global USERPERSON"), ("project", "project USERPERSON")):
        source = effective["sources"][scope]
        if source["present"]:
            sources[label] = source["text"]
            source_byte_counts[label] = source["bytes"]
    # Active source bodies are authoritative current-task context economics,
    # but are captured only for audit accounting and never embedded in the
    # cold/hot surface. Archived bodies are intentionally not scanned.
    from .intake import _read_owned_file

    for item in inputs["source_receipts"]:
        label = f"source receipt {item['receipt']}"
        try:
            raw = _read_owned_file(
                root,
                f".saipen/intake/active/{item['receipt']}.md",
                kind="source body",
                max_bytes=64 * 1024 * 1024,
            )
        except (OSError, ValueError):
            continue
        text = raw.decode("utf-8")
        sources[label] = text
        source_byte_counts[label] = len(raw)
    pending = len(inputs["pending"])
    rows = []
    for name, text in sources.items():
        rows.append(
            {
                "source": name,
                "bytes": source_byte_counts.get(name, _bytes(text)),
                "characters": len(text),
                "tokens": _tokens(text),
            }
        )
    total_bytes = sum(r["bytes"] for r in rows)
    # PERF-004: compute the routed next action ONCE from the shared inputs and
    # reuse it for both projections -- cold and hot previously each re-ran the
    # full router (validation + routing) over the same world.
    from .capability import negotiate_capability
    from .router import pending_append_projection, queued_source_projection, route_next

    routed = route_next(
        inputs["state_text"],
        inputs["board_text"],
        inputs["pending"],
        inputs["conflicts"],
        current_capability=negotiate_capability(),
        current_agent=None,
        snap=inputs["snap"],
        queued_source=queued_source_projection(root),
        pending_append=pending_append_projection(root),
        project_root=root,
        corrupt_ops=[op.get("op_id") for op in inputs["corrupt"] if op.get("op_id")],
        publication_evidence=inputs["publication_evidence"],
        **discovery_evidence(
            root, state=inputs["state"], tickets=inputs["board"]["tickets"],
            pending_ops=inputs["pending"], conflict_ops=inputs["conflicts"],
            publication_evidence=inputs["publication_evidence"],
            source_identity=inputs["source_identity"],
            history=inputs["snap"].history,
        ),
    )
    cold = context_cold(root, _inputs=inputs, _routed=routed)
    if not cold.ok:
        return cold
    hot = context_hot(root, _inputs=inputs, _routed=routed)
    if not hot.ok:
        return hot
    audit = {
        "sources": rows,
        "total_bytes": total_bytes,
        "cold_surface": {"bytes": cold.get("bytes"), "tokens": cold.get("tokens")},
        "hot_surface": {"bytes": hot.get("bytes"), "tokens": hot.get("tokens")},
        "projection_reduction_bytes": total_bytes - cold.get("bytes", 0),
        "note": (
            "projection_reduction_bytes = raw canonical bytes minus "
            "cold-surface bytes; it measures what the projection omits, "
            "never 'unchanged across revisions' (no historical comparison "
            "is made)"
        ),
        "log_tail_event": inputs["log_tail"],
        "recovery_pending": pending,
        "recovery_corrupt": len(inputs["corrupt"]),
        "corrupt_ops": inputs["corrupt"],
    }
    from .cold_truth import generated_handoff_provenance

    audit["provenance"] = generated_handoff_provenance(root, inputs["state"])
    return Result(ok=True, code="CONTEXT_AUDIT", data=audit)


def brief_projection(project_root: Path | str) -> Result:
    """The cold-handoff projection (T-1148): Work, attempt, stop reason,
    evidence, unknowns, next action -- synthesized from canonical state.

    A DERIVED projection and nothing more: it writes NOTHING, so deleting
    its output loses no information, and it can always be rebuilt from the
    authoritative files. It never executes `next_action`; printing a command
    is not running it.
    """
    root = Path(project_root)
    inputs = _load_inputs_checked(root)
    if isinstance(inputs, Result):
        return inputs
    # CORE-006 (audit ed1f86e8): fail closed before projection when STATE is
    # unparseable. brief_projection previously dereferenced state.get(...)
    # without checking state_error, so a torn STATE fence produced a raw
    # AttributeError instead of a controlled failure, and a malformed
    # STATE.task/attempt cross-link laundered into apparently healthy
    # machine-readable handoff JSON the validator rejects.
    state_error = inputs["state_error"]
    if state_error:
        return Result(
            ok=False,
            code="VALIDATION_FAILED",
            op_id="",
            message=f"state-malformed: {state_error}",
            data={},
        )
    state = inputs["state"]
    board = inputs["board"]
    if board.get("errors"):
        return Result(
            ok=False,
            code="VALIDATION_FAILED",
            op_id="",
            message="BOARD parse error(s): " + "; ".join(board["errors"][:3]),
            data={},
        )

    from . import attempt as attempt_mod

    records, fold_errors = attempt_mod.build_attempts(inputs["snap"].history.events)
    if fold_errors:
        return Result(
            ok=False,
            code="VALIDATION_FAILED",
            op_id="",
            message="LOG carries malformed attempt history: " + "; ".join(fold_errors[:3]),
            data={},
        )

    task = state.get("task")
    work_id = task if task and task != "none" else None
    objective = None
    if work_id and work_id in board["tickets"]:
        objective = board["tickets"][work_id].get("description") or None

    ordered = sorted(records.values(), key=lambda rec: rec["open_event"])
    current = None
    if work_id:
        open_here = [
            rec for rec in ordered if rec["close_event"] is None and rec["ticket"] == work_id
        ]
        if open_here:
            current = open_here[-1]
    pointer = state.get("attempt")
    if pointer is not None and (
        pointer not in records or records[pointer]["close_event"] is not None
    ):
        # A torn attempt pointer means the checkpoint does not describe a
        # real episode; projecting a healthy handoff from it would launder
        # the corruption into the next agent's context (hostile hunt H28).
        return Result(
            ok=False,
            code="VALIDATION_FAILED",
            op_id="",
            message=(
                f"STATE.attempt {pointer} names no open episode in the LOG -- "
                "torn attempt state; run tools/validate.py"
            ),
            data={},
        )
    if pointer is not None and records[pointer]["close_event"] is None:
        # CORE-006 (audit ed1f86e8): an open attempt pointer that belongs to a
        # DIFFERENT Work than STATE.task is incoherent and must be refused --
        # the checkpoint cannot project a handoff whose active episode is for
        # another ticket (the full validator rejects this STATE/attempt split).
        if work_id is not None and records[pointer].get("ticket") != work_id:
            return Result(
                ok=False,
                code="VALIDATION_FAILED",
                op_id="",
                message=(
                    f"STATE.attempt {pointer} belongs to "
                    f"{records[pointer].get('ticket')} but STATE.task is "
                    f"{work_id} -- attempt/Work split; run tools/validate.py"
                ),
                data={},
            )
        current = records[pointer]

    # CORE-004/CORE-006 (audit ed1f86e8): the pointer invariant is
    # bidirectional in the cold-handoff projection too. An open attempt on the
    # active Work with no matching STATE.attempt pointer is torn state: brief
    # must refuse it rather than project a healthy handoff that the full
    # validator rejects (close would say 'no active attempt', open would say
    # 'still open').
    if work_id is not None:
        open_work = [
            rec
            for rec in ordered
            if rec["close_event"] is None and rec["ticket"] == work_id
        ]
        if open_work:
            if len(open_work) > 1:
                return Result(
                    ok=False,
                    code="VALIDATION_FAILED",
                    op_id="",
                    message=(
                        f"{len(open_work)} open attempts exist for {work_id} "
                        "but STATE.attempt is a single pointer -- impossible, "
                        "run tools/validate.py"
                    ),
                    data={},
                )
            if pointer is None or pointer != open_work[0]["id"]:
                return Result(
                    ok=False,
                    code="VALIDATION_FAILED",
                    op_id="",
                    message=(
                        f"attempt {open_work[0]['id']} is open in the LOG for "
                        f"{work_id} but STATE carries no matching attempt "
                        "pointer -- torn attempt state; run tools/validate.py"
                    ),
                    data={},
                )

    previous = None
    closed = [rec for rec in ordered if rec["close_event"] is not None]
    if closed:
        prev_candidates = (
            [rec for rec in closed if rec["ticket"] == work_id] if work_id else []
        )
        previous = (prev_candidates or closed)[-1]

    def _attempt_view(rec):
        if rec is None:
            return None
        view = {"id": rec["id"], "result": rec["result"] or "active"}
        view["executor_identity"] = rec.get("agent")
        provenance = rec.get("runtime_provenance")
        if provenance is None:
            provenance = {
                "schema_version": 1,
                "executor_identity": rec.get("agent"),
                "runtime_provider": None,
                "runtime_model": None,
                "runtime_effort": None,
                "provenance_source": "unavailable",
                "provenance_status": "unavailable",
                "benchmark_evidence": "incomplete",
                "reason_code": "legacy_attempt_without_provenance",
                "missing_fields": [
                    "runtime_provider",
                    "runtime_model",
                    "runtime_effort",
                ],
                "integrity_digest": None,
            }
        view["runtime_provenance"] = provenance
        if rec["close_event"] is not None:
            view["stop_reason"] = rec["stop"]
        else:
            view["stop_reason"] = None
        return view

    blockers_all: list[str] = []
    state_blocker = str(state.get("blocker") or "").strip()
    if state_blocker and state_blocker.lower() not in ("none", ""):
        blockers_all.append(f"STATE: {state_blocker}")
    for ticket in board["tickets"].values():
        if ticket["section"] == "## BLOCKED":
            b = ticket["fields"].get("blocker") or ""
            blockers_all.append(f"{ticket['id']}: {b}".strip())
    blockers = [item[:200] for item in blockers_all[:8]]
    blockers_omitted = max(0, len(blockers_all) - len(blockers))

    unknowns_all: list[str] = []
    for rec in reversed(ordered):
        if work_id and rec["ticket"] != work_id:
            continue
        if rec.get("unknown"):
            unknowns_all.append(f"{rec['id']}: {rec['unknown']}")
    unknowns = [item[:200] for item in unknowns_all[:8]]
    unknowns_omitted = max(0, len(unknowns_all) - len(unknowns))

    tail = inputs["log_tail"]
    context_refs = [".saipen/STATE.md", ".saipen/BOARD.md"]
    if work_id:
        context_refs.append(f"BOARD:{work_id}")
    context_refs.append(f"LOG tail E-{tail}" if tail is not None else "LOG tail (empty)")
    effective = inputs["userperson"]
    userperson_meta = None
    if effective["active"]:
        userperson_meta = {
            "active": True,
            "global_present": effective["global"]["present"],
            "project_present": effective["project"]["present"],
            "effective_fingerprint": effective["effective_fingerprint"],
            "load": "saipen userperson show --effective --json",
        }
        context_refs.append("USERPERSON effective profile (explicit load required)")
    source_receipts = inputs["source_receipts"]
    source_meta = None
    if source_receipts:
        source_meta = {
            "active": len(source_receipts),
            "receipts": source_receipts[:8],
            "omitted": max(0, len(source_receipts) - 8),
            "load": "saipen source show <SRC-ID> --json",
        }
        context_refs.append("active SOURCE RECEIPTS (original reread required)")

    from .paths import project_lineage_identity
    from .cold_truth import generated_handoff_provenance

    project_lineage = project_lineage_identity(root)

    handoff_provenance = generated_handoff_provenance(root, state)

    # T-1446: the cold recovery carrier rides the brief so a zero-context
    # worker gets Work, owner/liveness, lease health and the exact next command
    # from ONE read-only surface. Watchdog observation is read-only by design.
    from . import board as _board_mod
    from . import watchdog as _watchdog_mod
    from .cold_recovery import build_recovery_package

    watchdog_status = _watchdog_mod.observe(root).as_dict()
    claim_liveness = ""
    if work_id and work_id in board["tickets"]:
        claim_liveness = _board_mod.claim_status(
            board["tickets"][work_id], agent=state.get("agent")
        )
    recovery = build_recovery_package(
        inputs["state_text"],
        inputs["board_text"],
        inputs["log_text"],
        runtime_state={
            "canonical_root": str(root),
            "project_identity": handoff_provenance["project_identity"],
            "project_lineage": project_lineage,
            "watchdog": watchdog_status,
            "claim_liveness": claim_liveness,
        },
    )

    payload = {
        "project": root.name,
        "project_identity": handoff_provenance["project_identity"],
        "project_lineage": project_lineage,
        "phase": state.get("phase"),
        "work_id": work_id or "none",
        "objective": objective,
        "attempt": _attempt_view(current),
        "previous_attempt": _attempt_view(previous),
        "previous_stop": previous["stop"] if previous else None,
        "blockers": blockers,
        "blockers_omitted": blockers_omitted,
        "context": context_refs,
        "unknowns": unknowns,
        "unknowns_omitted": unknowns_omitted,
        "next_action": state.get("next_action"),
        "userperson": userperson_meta,
        "source_receipts": source_meta,
        "last_event": state.get("last_event"),
        "state_updated": state.get("updated"),
        "based_on_event": handoff_provenance["based_on_event"],
        "generated_at": handoff_provenance["generated_at"],
        "runtime_generation": handoff_provenance["runtime_generation"],
        "implementation_checkpoint": handoff_provenance["implementation_checkpoint"],
        "provenance": handoff_provenance,
        "recovery": recovery,
        "corrupt_evidence": inputs["corrupt"],
    }

    def _or_none(value):
        return value if value not in (None, "", "none") else "none"

    lines = [
        f"PROJECT: {payload['project']}",
        f"LINEAGE: {_or_none(payload['project_lineage'])}",
        f"PHASE: {_or_none(payload['phase'])}",
        f"WORK: {payload['work_id']}",
        f"OBJECTIVE: {_or_none(payload['objective'])}",
    ]
    if current is not None:
        lines.append(
            f"ATTEMPT: {current['id']} "
            f"{current['result'] or 'active'}"
            + (f" (stop: {current['stop']})" if current["stop"] else "")
        )
    elif previous is not None:
        lines.append(
            f"ATTEMPT: {previous['id']} {previous['result']} (stop: {previous['stop']})"
        )
    else:
        lines.append("ATTEMPT: none recorded")
    lines.append(
        f"PREVIOUS_STOP: {payload['previous_stop'] or 'none'}"
    )
    blocker_line = "; ".join(blockers) if blockers else "none"
    if blockers_omitted:
        blocker_line += f"; +{blockers_omitted} more"
    lines.append(f"BLOCKERS: {blocker_line}")
    if userperson_meta is not None:
        lines.append(
            "USERPERSON: active "
            f"({userperson_meta['effective_fingerprint']}; "
            "load: saipen userperson show --effective --json)"
        )
    if source_meta is not None:
        lines.append(
            "SOURCE_RECEIPTS: active "
            + ", ".join(item["receipt"] for item in source_meta["receipts"])
            + (f", +{source_meta['omitted']} more" if source_meta["omitted"] else "")
            + " (load: saipen source show <SRC-ID> --json)"
        )
    lines.append("")
    lines.append("RELEVANT CONTEXT:")
    for ref in context_refs:
        lines.append(f"- {ref}")
    lines.append("")
    lines.append("KNOWN UNCERTAINTY:")
    if unknowns:
        for item in unknowns:
            lines.append(f"- {item}")
        if unknowns_omitted:
            lines.append(f"- +{unknowns_omitted} more")
    else:
        lines.append("- none recorded")
    lines.append("")
    lines.append("NEXT ACTION:")
    lines.append(str(payload["next_action"]))
    lines.append("")
    lines.append("RECOVERY (derived):")
    lines.append(f"- ACTIVE_WORK: {recovery['ACTIVE_WORK'] or 'none'}")
    lines.append(
        f"- OWNER: {recovery['OWNER'] or 'unclaimed'}"
        f" ({recovery['CLAIM_LIVENESS'] or 'unclassified'})"
    )
    lines.append(
        f"- LEASE: {recovery['MUTATION_LEASE'].get('state', 'UNKNOWN')}"
        f" gen={recovery['MUTATION_LEASE'].get('lease_generation', 'none')}"
    )
    corrupt = inputs["corrupt"]
    if corrupt:
        # T-2279: the brief is the zero-context worker's ONE read-only
        # surface; under corrupt evidence it must carry the scoped truth
        # instead of refusing, or the worker disengages from the protocol.
        first = corrupt[0]
        lines.append(
            "- CORRUPT_EVIDENCE: "
            + ", ".join(op.get("op_id", "?") for op in corrupt)
            + " -- blocks new canonical writes only; read-only commands still work"
        )
        lines.append(f"- INSPECT: saipen recover inspect {first.get('op_id', '?')}")
        lines.append("- SETTLE: operator decision (OPERATOR_DECISION_REQUIRED)")
    lines.append(f"- NEXT_COMMAND: {recovery['NEXT_COMMAND']}")
    if recovery["DEFERRED"]:
        lines.append("- DEFERRED: " + ", ".join(d["id"] for d in recovery["DEFERRED"]))
    if recovery["DO_NOT_REPEAT"]:
        lines.append(f"- DO_NOT_REPEAT: {len(recovery['DO_NOT_REPEAT'])} recorded")
    surface = "\n".join(lines) + "\n"
    return Result(
        ok=True,
        code="BRIEF",
        data={"surface": surface, "json": payload},
    )


# ---------------------------------------------------------------------------
# Selective Chara capabilities integrated into the existing context owner
# (SRC-487 §11): task-specific guidance selection, resource-level exclusive
# write-ownership conflict detection, proportionate completion proof,
# toolchain preflight, and bounded director mission cards.
# No competing updater, no review-round ceiling, no all-skills context dump.
# ---------------------------------------------------------------------------

_TASK_GUIDANCE_CATALOG: tuple[dict[str, object], ...] = (
    {
        "id": "rust-engineering",
        "owner": "saipen/MAINTENANCE.md#RUST-FIRST-01",
        "signals": ("rust", "cargo", "crate", "clippy", ".rs", "rust-anything", "semver"),
        "tools": ("cargo", "rustc"),
        "guidance": (
            "RUST-FIRST-01: keep parity-proven Rust crates cohesive; run cargo "
            "fmt/clippy/test; measure integrated Python vs Rust latency before "
            "making a single-call subprocess the default."
        ),
    },
    {
        "id": "windows-runtime-acl",
        "owner": "tools/saipen_engine/machine_runtime.py",
        "signals": (
            "junction",
            "reparse",
            "icacls",
            "acl",
            "programdata",
            "managed-account",
            "machine_runtime",
            "saituls",
        ),
        "tools": ("python", "git"),
        "guidance": (
            "Check reparse-point and resolved containment (never follow junctions "
            "into user profiles); enforce least-privilege BUILTIN\\Users RX; "
            "verify under real managed-account tokens."
        ),
    },
    {
        "id": "atomic-updater-recovery",
        "owner": "tools/rust_anything_update.py",
        "signals": (
            "updater",
            "rollback",
            "activation",
            "pending_activation",
            "staging",
            "dependencies.json",
            "refresh_host",
        ),
        "tools": ("python",),
        "guidance": (
            "Hold owner lock across apply/rollback; preserve unresolved recovery "
            "markers; verify backup SHA-256 before restore; persist failed "
            "integration refreshes separately; sync durable declarations."
        ),
    },
    {
        "id": "project-sovereignty",
        "owner": "saipen/STORAGE.md#PROJECT-SOVEREIGNTY-01",
        "signals": (
            "sovereignty",
            "portability",
            "reinstall",
            "mailbox",
            "saimail",
            "storage_policy",
            "migration",
        ),
        "tools": ("python",),
        "guidance": (
            "PROJECT-SOVEREIGNTY-01: project memory lives inside <project>/.saipen; "
            "verify SHA-256 on copy before retiring external copies; keep "
            "unacknowledged directives durable until target intake."
        ),
    },
    {
        "id": "security-authority",
        "owner": "saipen/CORE.md",
        "signals": (
            "sandbox",
            "authority",
            "ingress",
            "provenance",
            "hard_wait",
            "antigravity",
            "safe.directory",
        ),
        "tools": ("python", "git"),
        "guidance": (
            "Fail closed on unverified authority; never disable host sandbox "
            "globally or set global git safe.directory=*; separate terminal "
            "sandbox restrictions from filesystem ACLs."
        ),
    },
    {
        "id": "verification-discipline",
        "owner": "saipen/phases/verify.md",
        "signals": ("verify", "regression", "parity", "test", "benchmark", "evidence", "family"),
        "tools": ("python",),
        "guidance": (
            "Red control before green; match proof depth to change risk; cite real "
            "commands and outputs, never fabricate or count unexecuted controls as passes."
        ),
    },
)


def select_task_guidance(
    objective: str,
    paths: list[str] | tuple[str, ...] | None = None,
    *,
    max_items: int = 3,
) -> dict[str, object]:
    """Select only the smallest relevant engineering guidance items for one task.

    Avoids injecting every skill/guide into every model turn; returns both the
    selected compact items and honest byte-reduction economics against the full
    catalog.
    """
    haystack = (str(objective or "") + " " + " ".join(str(p) for p in (paths or ()))).lower()
    scored: list[tuple[int, dict[str, object]]] = []
    for entry in _TASK_GUIDANCE_CATALOG:
        hits = sum(1 for sig in entry["signals"] if sig in haystack)
        if hits > 0:
            scored.append((hits, entry))
    scored.sort(key=lambda pair: (-pair[0], str(pair[1]["id"])))
    selected = [
        {
            "id": item["id"],
            "owner": item["owner"],
            "guidance": item["guidance"],
            "matched_signals": count,
        }
        for count, item in scored[: max(1, int(max_items))]
    ]
    if not selected:
        fallback = _TASK_GUIDANCE_CATALOG[-1]
        selected = [
            {
                "id": fallback["id"],
                "owner": fallback["owner"],
                "guidance": fallback["guidance"],
                "matched_signals": 0,
            }
        ]
    selected_bytes = sum(_bytes(str(item["guidance"])) for item in selected)
    catalog_bytes = sum(_bytes(str(item["guidance"])) for item in _TASK_GUIDANCE_CATALOG)
    return {
        "selected": selected,
        "selected_count": len(selected),
        "catalog_count": len(_TASK_GUIDANCE_CATALOG),
        "selected_bytes": selected_bytes,
        "catalog_bytes": catalog_bytes,
        "bytes_saved": max(0, catalog_bytes - selected_bytes),
    }


def _canonical_scope_path(raw: object) -> str | None:
    """Canonical project-relative resource identity, or None when non-canonical.

    SAIHANDOFF XXV §8 measured `detect_scope_conflicts("T-2",
    ["src/../Cargo.lock"], {"T-1": ["Cargo.lock"]})` answering exclusive with
    zero conflicts: the same mutable resource under two spellings. Identity is
    therefore derived, not compared as text:

    - non-string, empty, control-character, or wildcard/glob spellings (`*`,
      `?`, `[`, `]`) are refused as ambiguous/invalid resource identities;
    - separators normalize to `/`; repeated separators collapse;
    - `.` segments drop and `..` resolves lexically; a path that ESCAPES the
      project root is refused rather than silently re-spelled;
    - absolute paths (POSIX root, Windows drive, UNC) are refused: a scope is
      project-relative by contract, and treating an absolute alias as a second
      resource would hide a collision;
    - Windows identity is case-insensitive (case aliases are one resource);
      every other platform keeps case;
    - trailing separators drop.
    """
    if not isinstance(raw, str):
        return None
    text = raw.strip().replace("\\", "/")
    if not text:
        return None
    if any(ch in text for ch in ("\x00", "\r", "\n", "*", "?", "[", "]")):
        return None
    if text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        return None
    parts: list[str] = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                return None
            parts.pop()
            continue
        parts.append(part)
    if not parts:
        return None
    canonical = "/".join(parts)
    return canonical.casefold() if os.name == "nt" else canonical


def _norm_scope_path(raw: str) -> str:
    return _canonical_scope_path(raw) or ""


def _paths_overlap(a: str, b: str) -> bool:
    na, nb = _canonical_scope_path(a), _canonical_scope_path(b)
    if not na or not nb:
        return False
    return na == nb or na.startswith(nb + "/") or nb.startswith(na + "/")


def detect_scope_conflicts(
    ticket_id: str,
    write_paths: list[str] | tuple[str, ...] | None,
    active_scopes: dict[str, list[str] | tuple[str, ...] | None],
    *,
    owner_id: str | None = None,
    read_only: bool = False,
    tree_frozen: bool = False,
) -> dict[str, object]:
    """Resource-level exclusive write-ownership conflict check across active workers.

    A global project metadata lock protects STATE/BOARD/LOG commits, not
    concurrent file-level edits across workers. This detects exact file and
    ancestor/descendant directory overlaps before two workers touch the same
    resource.

    Canonical safety contract (SAIHANDOFF VIII §2):
    - ``owner_id`` names THIS worker's distinct lease identity (default: the
      ticket id). Actual worker identity, not merely ticket identity, controls
      ownership: two workers of the same ticket compete unless they carry the
      exact same owner identity.
    - Unknown write scope (empty ``write_paths``) is EXCLUSIVE unless a
      separately proven ``read_only=True`` contract applies. Absence of
      declared paths NEVER implies read-only concurrency.
    - An active worker with unknown write scope (empty or None scope list in
      ``active_scopes``) conflicts with every other write worker.
    - Non-canonical, invalid, or ambiguous paths (absolute, parent-escaping,
      glob/wildcard, empty, wrong container type) are REFUSED (``exclusive``
      is False and offending spellings are named in ``rejected_paths``).
    - When ``tree_frozen`` is True, write admission is never exclusive.
    """
    me = str(owner_id or ticket_id)
    rejected: list[str] = []
    if write_paths is None:
        my_paths: list[str] = []
    elif isinstance(write_paths, (list, tuple)):
        my_paths = list(write_paths)
    else:
        my_paths = []
        rejected.append(repr(write_paths))
    for p in my_paths:
        if _canonical_scope_path(p) is None:
            rejected.append(str(p))

    my_unknown = len(my_paths) == 0
    if read_only and not my_unknown:
        rejected.append("read_only_with_write_paths")
    proven_read_only = bool(read_only) and my_unknown and not rejected

    conflicts: list[dict[str, str]] = []
    if not isinstance(active_scopes, dict):
        rejected.append("<invalid_active_scopes>")
        other_entries: list[tuple[object, object]] = []
    else:
        other_entries = sorted(active_scopes.items(), key=lambda kv: str(kv[0]))

    for other_owner_raw, raw_other_paths in other_entries:
        other_owner = str(other_owner_raw)
        if raw_other_paths is None:
            other_paths: list[str] = []
            other_unknown = True
        elif isinstance(raw_other_paths, (list, tuple)):
            other_paths = list(raw_other_paths)
            other_unknown = len(other_paths) == 0
            for p in other_paths:
                if _canonical_scope_path(p) is None:
                    rejected.append(str(p))
        else:
            rejected.append(f"{other_owner}:{raw_other_paths!r}")
            other_paths = []
            other_unknown = True

        if other_owner == me:
            continue
        if proven_read_only:
            continue

        if other_unknown:
            conflicts.append(
                {
                    "ticket": ticket_id,
                    "owner": me,
                    "conflicting_ticket": other_owner,
                    "conflicting_owner": other_owner,
                    "requested_path": str(my_paths[0]) if my_paths else "<unknown>",
                    "owned_path": "<unknown>",
                    "reason": "active_unknown_write_scope",
                }
            )
            continue
        if my_unknown:
            conflicts.append(
                {
                    "ticket": ticket_id,
                    "owner": me,
                    "conflicting_ticket": other_owner,
                    "conflicting_owner": other_owner,
                    "requested_path": "<unknown>",
                    "owned_path": str(other_paths[0]),
                    "reason": "unknown_write_scope",
                }
            )
            continue
        for mine in my_paths:
            for theirs in other_paths:
                if _paths_overlap(mine, theirs):
                    conflicts.append(
                        {
                            "ticket": ticket_id,
                            "owner": me,
                            "conflicting_ticket": other_owner,
                            "conflicting_owner": other_owner,
                            "requested_path": str(mine),
                            "owned_path": str(theirs),
                            "reason": "path_overlap",
                        }
                    )

    if tree_frozen and not proven_read_only:
        conflicts.append(
            {
                "ticket": ticket_id,
                "owner": me,
                "conflicting_ticket": "<tree_frozen>",
                "conflicting_owner": "<tree_frozen>",
                "requested_path": str(my_paths[0]) if my_paths else "<unknown>",
                "owned_path": "<workspace>",
                "reason": "tree_frozen",
            }
        )

    return {
        "exclusive": not conflicts and not rejected,
        "conflict_count": len(conflicts),
        "conflicts": conflicts,
        "owner_id": me,
        "unknown_scope": my_unknown,
        "read_only": proven_read_only,
        "tree_frozen": bool(tree_frozen),
        "rejected_paths": sorted(set(rejected)),
    }


def proportionate_proof_tier(
    write_paths: list[str] | tuple[str, ...] | None = None,
    objective: str = "",
) -> dict[str, object]:
    """Derive proportionate completion proof from actual edit surface and risk."""
    norm = [_norm_scope_path(p) for p in (write_paths or ())]
    text = (str(objective or "") + " " + " ".join(norm)).lower()
    is_rust = any(
        p.startswith("rust/") or p.endswith(".rs") or p.endswith("cargo.toml") for p in norm
    ) or ("rust" in text and ("crate" in text or "cargo" in text or "port" in text))
    high_risk_prefixes = (
        "tools/saipen_engine/",
        "bootstrap/",
        "extensions/adapters/",
        "saipen/core.md",
    )
    high_risk_files = (
        "tools/saipen.py",
        "tools/rust_anything_update.py",
        "tools/validate.py",
        "tools/freshness.py",
    )
    high_risk_tokens = ("p0", "security", "acl", "rollback", "machine_runtime", "authority")
    is_high_risk = any(
        p.startswith(high_risk_prefixes) or p in high_risk_files for p in norm
    ) or any(tok in text for tok in high_risk_tokens)
    if is_high_risk and is_rust:
        tier = "FULL_FAMILY_PARITY_AND_LIVE_HOST"
        checks = [
            "focused unit & red-control regression",
            "cargo fmt --check + cargo clippy -- -D warnings + cargo test",
            "differential parity + measured latency benchmark",
            "validate.py + ruff + full core-unit family",
        ]
    elif is_high_risk:
        tier = "FULL_FAMILY_AND_LIVE_HOST"
        checks = [
            "focused unit & red-control regression",
            "real host/runtime verification (no mock-only claim)",
            "validate.py + ruff + full core-unit family",
        ]
    elif is_rust:
        tier = "PARITY_AND_BENCHMARK"
        checks = [
            "cargo fmt --check + cargo clippy -- -D warnings + cargo test",
            "differential parity + negative control + measured benchmark",
            "focused unit test module",
        ]
    else:
        tier = "FOCUSED_UNIT"
        checks = [
            "focused unit test module",
            "validate.py + ruff on touched scope",
        ]
    return {"tier": tier, "required_checks": checks}


def toolchain_preflight(
    required_tools: list[str] | tuple[str, ...] | None = None,
    *,
    which=None,
) -> dict[str, object]:
    """Read-only toolchain availability check scoped to the mission's actual needs."""
    import shutil

    resolver = shutil.which if which is None else which
    tools = list(dict.fromkeys(required_tools or ("python", "git")))
    found: dict[str, str | None] = {}
    missing: list[str] = []
    for name in tools:
        located = resolver(name)
        found[name] = located
        if not located:
            missing.append(name)
    return {
        "ready": not missing,
        "tools": found,
        "missing": missing,
    }


def _ticket_scope_paths(
    project_root: Path, ticket: dict[str, object] | None, ticket_id: str | None = None
) -> list[str]:
    """Extract canonical write-scope paths from a parsed or flat BOARD ticket."""
    out: list[str] = []
    if isinstance(ticket, dict):
        fields = ticket.get("fields") if isinstance(ticket.get("fields"), dict) else {}
        raw_scope = fields.get("scope") or ticket.get("scope") or ""
        if not raw_scope and isinstance(ticket.get("raw"), str):
            m = re.search(r"\|\s*scope\s*:\s*([^|\r\n]+)", ticket["raw"])
            if m:
                raw_scope = m.group(1)
        items = raw_scope if isinstance(raw_scope, (list, tuple)) else str(raw_scope).split(",")
        for item in items:
            cleaned = str(item).strip()
            if cleaned and cleaned not in out:
                out.append(cleaned)
    tid = str(ticket_id or (ticket.get("id") if isinstance(ticket, dict) else "") or "").strip()
    if tid and tid.lower() not in ("none", "unknown"):
        import json as _json

        sdir = project_root / ".saipen"
        for rel in (
            sdir / "kitchen" / "release_scope" / f"{tid}.json",
            sdir / "scopes" / f"{tid}.json",
        ):
            if rel.is_file():
                try:
                    doc = _json.loads(rel.read_text(encoding="utf-8-sig"))
                except (OSError, ValueError):
                    continue
                if not isinstance(doc, dict):
                    continue
                candidates = list(doc.get("paths") or [])
                if isinstance(doc.get("files"), dict):
                    candidates.extend(doc["files"].keys())
                for item in candidates:
                    cleaned = str(item).strip()
                    if cleaned and cleaned not in out:
                        out.append(cleaned)
    return out


def _ticket_source_receipts(ticket: dict[str, object] | None) -> list[str]:
    if not isinstance(ticket, dict):
        return []
    fields = ticket.get("fields") if isinstance(ticket.get("fields"), dict) else {}
    raw = ticket.get("source_receipts")
    if raw is None:
        raw = fields.get("source_receipts")
    if isinstance(raw, (list, tuple)):
        return [str(item).strip() for item in raw if str(item).strip()]
    if isinstance(raw, str):
        return [item.strip() for item in raw.split(",") if item.strip()]
    return []


def build_mission_card(
    project_root: Path | str,
    ticket: dict[str, object],
    state: dict[str, object] | None = None,
    *,
    write_paths: list[str] | tuple[str, ...] | None = None,
    active_scopes: dict[str, list[str] | tuple[str, ...] | None] | None = None,
    owner_id: str | None = None,
    tree_frozen: bool = False,
    max_guidance_items: int = 3,
    which=None,
) -> dict[str, object]:
    """Compile a bounded director mission card from an existing BOARD ticket.

    Extends the existing BOARD/context owner (never replaces it) with scoped
    task guidance, resource-level write-ownership checks, proportionate
    completion proof, and domain-scoped toolchain preflight. Accepts both flat
    ticket dicts and raw `board.parse_board()` ticket objects.
    """
    root = Path(project_root)
    fields = ticket.get("fields") if isinstance(ticket.get("fields"), dict) else {}
    tid = str(ticket.get("id") or "unknown")
    objective = str(
        ticket.get("title")
        or ticket.get("description")
        or ticket.get("text")
        or ticket.get("summary")
        or ""
    )
    verify = str(ticket.get("verify") or fields.get("verify") or "")
    owned_paths = list(write_paths) if write_paths else _ticket_scope_paths(root, ticket, tid)
    guidance = select_task_guidance(
        f"{objective} {verify}", owned_paths, max_items=max_guidance_items
    )
    selected_ids = {item["id"] for item in guidance["selected"]}
    req_tools: list[str] = ["python", "git"]
    for entry in _TASK_GUIDANCE_CATALOG:
        if entry["id"] in selected_ids:
            for tool in entry["tools"]:
                if tool not in req_tools:
                    req_tools.append(str(tool))
    ownership = detect_scope_conflicts(
        tid,
        owned_paths,
        active_scopes or {},
        owner_id=owner_id,
        tree_frozen=tree_frozen,
    )
    proof = proportionate_proof_tier(owned_paths, f"{objective} {verify}")
    preflight = toolchain_preflight(req_tools, which=which)
    return {
        "schema": 1,
        "project_root": str(root),
        "ticket_id": tid,
        "phase": str((state or {}).get("phase") or ticket.get("phase") or "SCOUT"),
        "objective": objective,
        "verify": verify,
        "source_receipts": _ticket_source_receipts(ticket),
        "write_scope": owned_paths,
        "write_ownership": ownership,
        "scope_conflicts": ownership,
        "guidance": guidance,
        "completion_proof": proof,
        "toolchain_preflight": preflight,
    }


def context_mission(
    project_root: Path | str,
    *,
    ticket_id: str | None = None,
    write_paths: list[str] | tuple[str, ...] | None = None,
    active_scopes: dict[str, list[str] | tuple[str, ...]] | None = None,
    owner_id: str | None = None,
    max_guidance_items: int = 3,
    max_runnable: int = 16,
    max_blockers: int = 24,
    current_agent: str | None = None,
    which=None,
) -> dict[str, object]:
    """Canonical bounded Director mission contract (`saipen context mission --json`).

    Reuses ONE `ProjectSnapshot` and existing canonical owners (`board`,
    `readiness`, `continuation`, `audit_inbox`, `conformance`, `journal`,
    `runtime_surface`, `freshness`, `acceptance`, `evidence_fitness`) so an
    external orchestrator (such as ZAICODE Director) never has to parse full
    BOARD.md or LOG.md or run a fragile inline bridge script. Read-only.
    """
    from freshness import compute_source_identity

    from . import (
        acceptance,
        audit_inbox,
        board as _board,
        conformance,
        continuation,
        evidence_fitness,
        inflight,
        intake,
        journal,
        paths as _paths,
        readiness,
        router,
        runtime_surface,
    )
    from .snapshot import ProjectSnapshot
    from .state import parse_state_or_error

    root = Path(project_root)
    snap = ProjectSnapshot.capture(root, lean=True)
    state, state_error = parse_state_or_error(snap.state_text)
    if state_error or not isinstance(state, dict):
        return {
            "ok": False,
            "code": "VALIDATION_FAILED",
            "detail": f"STATE.md error: {state_error}",
        }
    parsed_board = parse_board(snap.board_text)
    tickets = parsed_board.get("tickets") or {}
    board_errors = list(parsed_board.get("errors") or [])

    try:
        source_identity = compute_source_identity(root)
    except Exception:
        source_identity = None
    try:
        proj_id = _paths.project_identity(root)
    except Exception:
        proj_id = None

    engine_root = Path(__file__).resolve().parents[2]
    runtime_gen = runtime_surface.runtime_generation_identity(engine_root)
    try:
        protocol_ver = (engine_root / "VERSION").read_text(encoding="utf-8-sig").strip() or None
    except OSError:
        protocol_ver = None

    inbox_state = audit_inbox.status(root)
    try:
        intake_index = intake._read_index(root)
    except (OSError, ValueError):
        intake_index = None
    if intake_index is None:
        receipt_rows = None
        tombstones = {}
    else:
        receipt_rows = []
        for rid in sorted((intake_index.get("active") or {})):
            try:
                cov = intake.coverage_summary(root, rid)
                receipt_rows.append(
                    {
                        "receipt": rid,
                        "requirements": cov["requirements"],
                        "unresolved": len(cov["unresolved"]),
                    }
                )
            except (OSError, ValueError):
                receipt_rows = None
                break
        tombstones = intake_index.get("tombstones") or {}
    try:
        orphans = intake.recover_orphans(root)
    except (OSError, ValueError):
        orphans = None
    pending_ops, conflict_ops = journal.scan_pending(root)
    corrupt_ops = [op["op_id"] for op in pending_ops if op.get("corrupt")]
    pending_ids = [op["op_id"] for op in pending_ops]
    conflict_ids = [op["op_id"] for op in conflict_ops]

    conformance_dec = conformance.conformance_decision(
        root,
        gate="core",
        source_identity=source_identity,
    )
    conformance_receipt = conformance_dec.get("receipt") or {}
    blocking_block = conformance_receipt.get("blocking_findings") or {}

    routed = router.route_next(
        snap.state_text,
        snap.board_text,
        pending_ids,
        conflict_ids,
        current_agent=current_agent,
        snap=snap,
        audit_inbox=inbox_state,
        corrupt_ops=corrupt_ops,
        _state=state,
        _board=parsed_board,
        project_root=root,
        source_identity=source_identity,
    )
    lane = inflight.lane(root)
    cont = continuation.project(
        state,
        routed,
        lane=lane,
        recovery_pending=bool(pending_ids),
        recovery_conflict=bool(conflict_ids),
        project_ref=proj_id,
    )

    doing_tickets = [
        t for t in tickets.values() if t.get("section") == "## DOING"
    ]
    runnable_tickets = [
        t
        for t in tickets.values()
        if t.get("section") == "## TODO"
        and _board.ticket_is_workable(t, tickets, agent=current_agent)
    ]
    top_workable = runnable_tickets[0]["id"] if runnable_tickets else None

    ready_view = readiness.derive(
        state=state,
        tickets=tickets,
        top_workable=top_workable,
        runnable_work=len(runnable_tickets),
        inbox=inbox_state,
        receipts=receipt_rows,
        tombstones=tombstones,
        orphans=orphans,
    )
    idle_view = _board.classify_idle_work(
        tickets,
        audit_inbox=inbox_state,
        state=state,
        current_agent=current_agent,
    )

    # Active scopes map (caller-provided plus currently DOING ticket scopes).
    # Actual worker identity (owner field when present) controls ownership, and
    # unknown write scope (`[]`) is ALWAYS preserved conservatively rather than
    # silently dropped from active ownership projection.
    effective_active_scopes: dict[str, list[str] | None] = {}
    caller_active_keys: set[str] = set()
    for k, v in (active_scopes or {}).items():
        key = str(k)
        caller_active_keys.add(key)
        if isinstance(v, (list, tuple)):
            effective_active_scopes[key] = [str(p) for p in v]
        elif v is None:
            effective_active_scopes[key] = []
        else:
            # Preserve invalid value so detect_scope_conflicts fails closed.
            effective_active_scopes[key] = v  # type: ignore[assignment]
    for dt in doing_tickets:
        dt_id = str(dt.get("id") or "").strip()
        if not dt_id:
            continue
        dt_fields = dt.get("fields") if isinstance(dt.get("fields"), dict) else {}
        dt_owner = str(dt_fields.get("owner") or "").strip()
        owner_key = dt_owner or dt_id
        dt_scope = _ticket_scope_paths(root, dt, dt_id)
        if owner_key in effective_active_scopes:
            existing = effective_active_scopes[owner_key]
            if isinstance(existing, list):
                if owner_key in caller_active_keys:
                    # Caller supplied explicit scope for this worker: union when
                    # both are known; keep unknown (`[]`) if caller passed `[]`.
                    if existing and dt_scope:
                        merged = list(existing)
                        for p in dt_scope:
                            if p not in merged:
                                merged.append(p)
                        effective_active_scopes[owner_key] = merged
                else:
                    if not existing or not dt_scope:
                        effective_active_scopes[owner_key] = []
                    else:
                        merged = list(existing)
                        for p in dt_scope:
                            if p not in merged:
                                merged.append(p)
                        effective_active_scopes[owner_key] = merged
        else:
            effective_active_scopes[owner_key] = list(dt_scope)

    tree_frozen = lane is not None
    reopened_ids: list[str] = []
    for t in tickets.values():
        if t.get("section") == "## DONE":
            continue
        raw_line = str(t.get("raw") or "")
        flds = t.get("fields") or {}
        if (
            flds.get("reopened")
            or flds.get("rewind")
            or "reopened" in raw_line.lower()
            or "reopen" in str(flds.get("origin") or "").lower()
        ):
            reopened_ids.append(str(t["id"]))

    def _summarize_ticket(t: dict, *, is_active: bool = False) -> dict[str, object]:
        tid = str(t["id"])
        flds = t.get("fields") or {}
        scope = _ticket_scope_paths(root, t, tid)
        if is_active:
            dt_owner = str(flds.get("owner") or "").strip()
            eff_owner = owner_id or dt_owner or tid
        else:
            # Runnable TODO tickets represent candidate parallel workers distinct
            # from already-active workers, so an active worker's owner_id never
            # falsely masks a conflict in safe_parallel_with_active.
            eff_owner = f"candidate:{tid}"
        own = detect_scope_conflicts(
            tid,
            scope,
            effective_active_scopes,
            owner_id=eff_owner,
            tree_frozen=tree_frozen,
        )
        needs = [n.strip() for n in str(flds.get("needs") or "").split(",") if n.strip()]
        return {
            "id": tid,
            "priority": t.get("priority"),
            "section": t.get("section"),
            "description": str(t.get("description") or "")[:200],
            "needs": needs,
            "scope": scope,
            "unknown_scope": bool(own.get("unknown_scope")),
            "source_receipts": _ticket_source_receipts(t),
            "reopened": tid in reopened_ids,
            "safe_parallel_with_active": bool(own.get("exclusive")),
        }

    runnable_summaries = [_summarize_ticket(t, is_active=False) for t in runnable_tickets[:max_runnable]]
    # Greedy conflict-free parallel batch over runnable summaries.
    # Every admitted ticket — including one with unknown write scope (`[]`) —
    # is recorded in `batch_scopes` under its candidate worker identity so no
    # subsequent ticket can be admitted alongside an unknown-scope exclusive ticket.
    parallel_batch: list[str] = []
    batch_scopes: dict[str, list[str] | None] = dict(effective_active_scopes)
    if not tree_frozen:
        for item in runnable_summaries:
            tid = str(item["id"])
            scope = list(item["scope"])
            candidate_owner = f"candidate:{tid}"
            check = detect_scope_conflicts(
                tid,
                scope,
                batch_scopes,
                owner_id=candidate_owner,
                tree_frozen=tree_frozen,
            )
            if check.get("exclusive"):
                parallel_batch.append(tid)
                batch_scopes[candidate_owner] = scope

    blocker_proj = _board.project_blockers(tickets)
    op_gates = _board.operator_gates(tickets)
    blocker_groups: list[dict[str, object]] = []
    all_wake_events: set[str] = set()
    for grp in (blocker_proj.get("groups") or [])[:max_blockers]:
        roots = list(grp.get("root_tickets") or [])
        wake = grp.get("resumption_preconditions") or []
        wake_evs = list(grp.get("wake_events") or [])
        all_wake_events.update(wake_evs)
        blocker_groups.append(
            {
                "shared_blocker_id": grp.get("shared_blocker_id"),
                "blocker_class": grp.get("blocker_class"),
                "cause": grp.get("cause"),
                "root_tickets": roots,
                "dependent_count": int(
                    grp.get("dependent_count")
                    if grp.get("dependent_count") is not None
                    else len(grp.get("dependent_tickets") or ())
                ),
                "external_input_required": bool(grp.get("external_input_required")),
                "recovery_internally_authorized": bool(
                    grp.get("recovery_internally_authorized")
                ),
                "recovery_operation": grp.get("recovery_operation"),
                "wake_conditions": list(wake),
                "wake_events": wake_evs,
            }
        )
    for grp in (blocker_proj.get("groups") or [])[max_blockers:]:
        all_wake_events.update(grp.get("wake_events") or ())

    # Select focus ticket for mission_card.
    focus_id = (
        str(ticket_id).strip()
        if isinstance(ticket_id, str) and ticket_id.strip()
        else (
            str(doing_tickets[0]["id"])
            if doing_tickets
            else (top_workable or (str(state.get("task") or "").strip() or None))
        )
    )
    if focus_id and focus_id.lower() in ("none", "null"):
        focus_id = None
    focus_ticket = tickets.get(focus_id) if focus_id else None
    mission_card: dict[str, object] | None = None
    if isinstance(focus_ticket, dict):
        focus_fields = (
            focus_ticket.get("fields") if isinstance(focus_ticket.get("fields"), dict) else {}
        )
        if owner_id is not None:
            card_owner_id: str | None = owner_id
        elif focus_ticket.get("section") == "## DOING":
            focus_doing_owner = str(focus_fields.get("owner") or "").strip()
            if focus_doing_owner and current_agent and current_agent == focus_doing_owner:
                card_owner_id = focus_doing_owner
            else:
                card_owner_id = focus_id
        else:
            card_owner_id = (
                f"candidate:{focus_id}"
                if focus_id and focus_id in effective_active_scopes
                else focus_id
            )
        card = build_mission_card(
            root,
            focus_ticket,
            state,
            write_paths=write_paths,
            active_scopes=effective_active_scopes,
            owner_id=card_owner_id,
            tree_frozen=tree_frozen,
            max_guidance_items=max_guidance_items,
            which=which,
        )
        verify_text = str(card.get("verify") or "")
        ac_specs = acceptance.parse_criterion_specs(verify_text) if verify_text else []
        req_cls = evidence_fitness.extract_required_evidence_class(verify_text) if verify_text else None
        card["acceptance_criteria"] = ac_specs
        card["required_evidence_class"] = req_cls
        mission_card = card

    recovery_routes: list[str] = []
    if pending_ids or conflict_ids or corrupt_ops:
        recovery_routes.append("saipen recover inspect --json")
    if conformance_dec.get("remediation_command"):
        recovery_routes.append(str(conformance_dec["remediation_command"]))
    if not recovery_routes and routed.get("action"):
        recovery_routes.append(str(routed["action"]))

    queue_empty = (len(doing_tickets) == 0) and (len(runnable_tickets) == 0)
    project_complete = bool(
        ready_view.get("accepted")
        and bool(idle_view.get("all_requirements_complete"))
        and not pending_ids
        and not conflict_ids
        and not corrupt_ops
        and not board_errors
    )

    return {
        "ok": True,
        "schema": 2,
        "code": "CONTEXT_MISSION",
        "provenance": {
            "project_identity": proj_id,
            "project_root": str(root),
            "based_on_event": state.get("last_event"),
            "source_head": getattr(source_identity, "source_head", None),
            "source_tree_fingerprint": getattr(source_identity, "source_tree_fingerprint", None),
            "runtime_generation": runtime_gen,
            "protocol_version": protocol_ver,
            "conformance": {
                "status": conformance_dec.get("status"),
                "disposition": conformance_dec.get("disposition"),
                "receipt_id": conformance_receipt.get("receipt_id"),
                "problem_count": int(blocking_block.get("problem_count") or 0),
            },
        },
        "convergence": {
            "status": ready_view.get("status"),
            "accepted": bool(ready_view.get("accepted")),
            "ready": bool(ready_view.get("ready")),
            "project_complete": project_complete,
            "queue_empty": queue_empty,
            "idle_disposition": idle_view.get("disposition"),
            "idle_stop_reason": idle_view.get("stop_reason"),
            "all_requirements_complete": bool(idle_view.get("all_requirements_complete")),
            "reasons": list(ready_view.get("reasons") or []),
            "continuation": {
                "disposition": cont.get("disposition"),
                "action": cont.get("action"),
                "awaited_operation": cont.get("awaited_operation"),
                "resume_on": cont.get("resume_on"),
                "requires_operator": bool(cont.get("requires_operator")),
                "reason": cont.get("reason"),
            },
        },
        "work_queue": {
            "active": [_summarize_ticket(t, is_active=True) for t in doing_tickets],
            "runnable": runnable_summaries,
            "runnable_total": len(runnable_tickets),
            "safe_parallel_batch": parallel_batch,
            "tree_frozen": tree_frozen,
            "admission_authority": "atomic_claim",
            "independent_read_only": cont.get("independent_work") or {"available": False, "items": []},
            "reopened": reopened_ids[:max_runnable],
            "reopened_total": len(reopened_ids),
        },
        "blockers": {
            "total_blocked": sum(1 for t in tickets.values() if t.get("section") == "## BLOCKED"),
            "group_count": len(blocker_proj.get("groups") or []),
            "groups": blocker_groups,
            "wake_events": sorted(all_wake_events),
            "operator_gates": op_gates[:max_blockers],
        },
        "recovery": {
            "recovery_pending": bool(pending_ids),
            "recovery_conflict": bool(conflict_ids),
            "recovery_corrupt": bool(corrupt_ops),
            "pending_ops": pending_ids,
            "conflict_ops": conflict_ids,
            "corrupt_ops": corrupt_ops,
            "board_errors": board_errors,
            "routes": recovery_routes,
        },
        "audit": {
            "inbox": {
                "clean": bool(inbox_state.get("clean")),
                "pending": (
                    len(inbox_state.get("pending"))
                    if isinstance(inbox_state.get("pending"), (list, tuple, set))
                    else int(inbox_state.get("pending") or 0)
                ),
                "residue": (
                    len(inbox_state.get("residue"))
                    if isinstance(inbox_state.get("residue"), (list, tuple, set))
                    else int(inbox_state.get("residue") or 0)
                ),
                "active_layer": inbox_state.get("active_layer"),
                "bound_work": inbox_state.get("bound_work"),
                "bound_receipt": inbox_state.get("bound_receipt"),
            },
            "conformance_blocking_count": int(blocking_block.get("problem_count") or 0),
            "conformance_blocking_sample": list(blocking_block.get("problems") or [])[:8],
        },
        "mission_card": mission_card,
    }
