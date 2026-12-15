"""ONE closure-readiness decision, shared by the router and the finish gate.

T-1403. The measured defect: `saipen continue` returned a `PHASE finish` action
for a DOING ticket whose linked receipt carried non-terminal actionable
clauses, and when the agent obeyed it, `saipen ticket done` refused
`SOURCE_UNRESOLVED` with NO canonical route. The router emitted an action its
own closure gate could already prove would refuse, and the refusal named no way
forward.

The repair is one decision both consumers read:

* the router must not EMIT a finish route a not-ready closure gate will refuse;
* the finish gate must not REFUSE with a route-less sentence when a finite
  executable remediation exists.

Only the second half needs the filesystem, so this module is deliberately not
part of the pure router: a gate that needs the project reads it here, exactly
as `conformance_crew_gate` reads the conformance receipt. ONE classifier, TWO
consumers (`router.closure_finish_gate` for the route, `operations.finish_ticket`
for the refusal), so a route one surface refuses can never be handed out by
the other.

The remediation is chosen from CURRENT SOURCE-CLAUSE TRUTH, never a hardcoded
`SOURCE_UNRESOLVED -> block`:

* the request's own clause (or an empty contract) is discharged by the Work's
  own verification evidence -- the route is the evidence checkpoint;
* a derived actionable clause that is not terminal is dispositioned by its own
  receipt's `source disp` command, naming the exact receipt and clause;
* a linkage/integrity problem is repaired from the receipt's own status;
* anything else the classifier cannot turn into a finite executable route falls
  back to an honest ticket block, which is itself a canonical, reachable move.

`ready: False` always carries a canonical, non-prose `canonical_next_command`.
"""

from __future__ import annotations

from pathlib import Path

RULE_ID = "T-1403"

#: Refusal code the router attaches when closure is not ready.
NOT_READY = "CLOSURE_NOT_READY"


def closure_readiness(root: Path | str, ticket_id: str) -> dict:
    """Is this Work ready to close, and if not, what is the finite route out?

    Returns a mapping:

    * ``ready`` -- True when the closure gate passes (or when the finish
      operation's own discharge step would make it pass); False with a
      remediation otherwise.
    * ``code`` -- the SOURCE_* code from the gate when not ready.
    * ``ticket`` / ``receipt`` / ``unresolved`` -- the exact truth the decision
      was made from.
    * ``canonical_next_command`` -- the ONE finite executable route out. Never
      prose, never empty when ``ready`` is False.

    READ-ONLY. It must not discharge anything -- that write belongs to the
    finish operation. It PREDICTS the discharge exactly as `finish_ticket`
    performs it, so the router never emits a finish the gate would refuse and
    never suppresses a finish that would in fact succeed.
    """
    from .intake import plan_request_clause_closure, work_closure_gate

    root = Path(root)
    gate = work_closure_gate(root, ticket_id)
    if gate.get("ok"):
        return _ready(ticket_id, gate.get("code", "SOURCE_COVERAGE_COMPLETE"), gate.get("receipt"))
    if gate.get("code") == "SOURCE_UNRESOLVED":
        from .log import verification_evidence

        proven, reason = verification_evidence(ticket_id, _events(root))
        if proven:
            proposed = plan_request_clause_closure(
                root, ticket_id,
                evidence=f"{ticket_id} closed with verification evidence in LOG: {reason[:400]}",
                verification=(
                    "the Work this request created reached its own verification gate; "
                    f"see the {ticket_id} VERIFY cycle in .saipen/LOG.md"
                ),
            )
            gate = proposed["gate"] if proposed.get("ok") else proposed
            if gate.get("ok"):
                return _ready(ticket_id, "SOURCE_UNRESOLVED_SETTLED_BY_EVIDENCE", gate.get("receipt"))
        else:
            from .operations import _only_request_clauses_await

            receipt = gate.get("receipt")
            unresolved = list(
                (gate.get("coverage") or {}).get("unresolved")
                or gate.get("unresolved")
                or []
            )
            if not _foreign_owners(root, ticket_id, receipt, unresolved) and _only_request_clauses_await(root, gate):
                return _not_ready(ticket_id, receipt, unresolved, "INCOMPLETE_TICKET", _evidence_route(ticket_id))
    code = str(gate.get("code") or "SOURCE_UNRESOLVED")
    receipt = gate.get("receipt")
    unresolved = list(
        (gate.get("coverage") or {}).get("unresolved") or gate.get("unresolved") or []
    )
    if code == "SOURCE_UNRESOLVED" and receipt and unresolved:
        from .intake import _read_meta, is_request_clause

        # The request's OWN clause is settled by the Work that owns the
        # receipt, so it is not a foreign obligation and never inflates the
        # ownership count another Work sees. A request clause owned by an
        # UNRELATED Work is still that owner's to settle and must be counted.
        meta = _read_meta(root, receipt) or {}
        receipt_owner = str(meta.get("linked_work") or "")
        clause_owners = _clause_owners(root, receipt, unresolved)
        non_request = [
            rid for rid in unresolved
            if not (
                is_request_clause(root, receipt, rid)
                and clause_owners.get(rid) in (None, "", ticket_id, receipt_owner)
            )
        ]
        if non_request:
            owners = _foreign_owners(root, ticket_id, receipt, non_request)
            if owners:
                count = len(non_request)
                clauses = " ".join(non_request[:3])
                if count > 3:
                    clauses += f" +{count - 3} more"
                owner = owners[0]
                if len(owners) > 1:
                    owner += f" (+{len(owners) - 1} other owners)"
                return _not_ready(
                    ticket_id,
                    receipt,
                    unresolved,
                    code,
                    f'saipen ticket block {ticket_id} "ACTIVE_DEPENDENCY:{owners[0]} -- '
                    f'{receipt}: {count} open clause{"s" if count != 1 else ""} '
                    f'({clauses}) owner: {owner}"',
                )
            own = _own_clauses(root, ticket_id, receipt, non_request)
            return _not_ready(
                ticket_id,
                receipt,
                unresolved,
                code,
                f"saipen source disp {receipt} {own[0]} <STATUS> --evidence <REF>",
            )
    return _not_ready(
        ticket_id, receipt, unresolved, code, _remediation(root, ticket_id, gate, unresolved)
    )


def _clause_owners(root: Path, receipt: str, clauses: list) -> dict:
    """Clause -> the Work its coverage row names (empty when unrecorded)."""
    from .intake import _read_coverage

    try:
        rows = _read_coverage(root, str(receipt)).get("requirements") or {}
    except (OSError, ValueError):
        return {rid: "" for rid in clauses}
    return {rid: str((rows.get(rid) or {}).get("work") or "").strip() for rid in clauses}


def _foreign_owners(root: Path, ticket_id: str, receipt: str, clauses: list) -> list:
    """The other Work owning EVERY open clause, or [] when this Work owns one."""
    owners = _clause_owners(root, receipt, clauses)
    if not owners or any(owner in ("", ticket_id) for owner in owners.values()):
        return []
    return sorted(set(owners.values()))


def _own_clauses(root: Path, ticket_id: str, receipt: str, clauses: list) -> list:
    """Open clauses this Work owns or nobody owns, in order; never empty."""
    owners = _clause_owners(root, receipt, clauses)
    own = [rid for rid in clauses if owners.get(rid) in ("", ticket_id)]
    return own or list(clauses)


def _events(root: Path) -> list:
    from .log import read_history_snapshot

    return list(read_history_snapshot(root, lean=True).events)


def _evidence_route(ticket_id: str) -> str:
    from .operations import _evidence_route as route

    return route(ticket_id, "", None)


def _ready(ticket_id: str, code: str, receipt: object) -> dict:
    return {
        "ready": True,
        "code": code,
        "ticket": ticket_id,
        "receipt": receipt,
        "unresolved": [],
        "canonical_next_command": None,
    }


def _not_ready(ticket_id: str, receipt, unresolved: list, code: str, route: str) -> dict:
    return {
        "ready": False,
        "code": code,
        "ticket": ticket_id,
        "receipt": receipt,
        "unresolved": unresolved,
        "canonical_next_command": route or _block_route(ticket_id, code),
    }


def _remediation(root: Path, ticket_id: str, gate: dict, unresolved: list) -> str:
    """The ONE finite executable route out of this exact not-ready state."""
    from .operations import _only_request_clauses_await

    receipt = gate.get("receipt")
    code = str(gate.get("code") or "")
    # A linkage/integrity gap is repaired from the receipt's own status, not by
    # touching the ledger: the receipt still owns what its bytes are.
    if code in ("SOURCE_LINKAGE_MISSING", "SOURCE_LINKAGE_DRIFT"):
        return f"saipen source status {receipt}"
    if code in ("SOURCE_RECEIPT_MISSING", "SOURCE_CORRUPTION", "INVALID"):
        from .intake import recover_reports

        # T-1476: the read-only diagnostic is a route only when it reports this
        # receipt; otherwise it changes nothing and the route repeats forever.
        if recover_reports(root, receipt):
            return "saipen source recover"
        return _block_route(ticket_id, code)
    if code == "EVIDENCE_MULTIPART_UNPROVEN":
        # The clause names separate work the proof never named, so the generic
        # LOG citation cannot settle it. The one finite route is the dispense
        # that proves each named reference, or an explicit block.
        return str(gate.get("canonical_next_command") or _block_route(ticket_id, code))
    if code == "SOURCE_UNRESOLVED" and receipt:
        if _only_request_clauses_await(root, gate) and not _foreign_owners(root, ticket_id, receipt, unresolved):
            return _evidence_route(ticket_id) or _block_route(ticket_id)
        if not unresolved:
            return str(gate.get("canonical_next_command") or _block_route(ticket_id, code))
        if unresolved:
            # A derived actionable clause is settled by its own receipt's
            # dispense command, naming the exact receipt and clause. The
            # disposition is the agent's semantic decision; the ROUTE is exact.
            clause = unresolved[0]
            return (
                f"saipen source disp {receipt} {clause} <STATUS> --evidence <REF>"
            )
    # Nothing above could name a source-side repair: the honest, finite move is
    # to block the Work with the exact reason, which is itself canonical.
    return _block_route(ticket_id, gate.get("code"))


def _block_route(ticket_id: str, reason: object = None) -> str:
    text = f"source closure not ready ({reason})" if reason else "source closure not ready"
    return f'saipen ticket block {ticket_id} "{text}"'
