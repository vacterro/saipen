"""Route a blocked finding to the Work that already owns it (SRC-276 R002).

The measured defect (SRC-276 F-01/F-02): a `cc all` continuation hit
`CONFORMANCE_UNHEALTHY` with `ENGINEERING_REQUIRED, action: null`, and the agent
then ran `saipen start "<the blocked finding>"` -- minting a second receipt and
a second ticket (T-62) for a subject T-57 already tracked. No repair was
produced; the project gained a duplicate record instead.

The engine could already deduplicate an identical request BODY
(`entry.existing_work_for_request`, T-1446 and T-1363). What it could not do was
route a *finding* -- a rule id plus its subject -- to the Work that already owns
that subject. That is this module: a READ-ONLY resolver, so a continuation can
name the existing owner instead of opening a new one.

Resolution order, most authoritative first:

1. **subject work** -- the finding's own subject is a live Work id (`work` rules).
2. **linked source work** -- the subject is a Source that a Work links, through
   the index projection or the archived metadata.
3. **declared receipt work** -- a Work's `source_receipts` field names the
   subject's Source.
4. **accepted-debt scope** (T-2221) -- the subject is a historical Event covered
   by a VALIDATED accepted-debt record, and a Work carries any event of that
   record's exact set. The record is the scope: two events of one record are
   one obligation, and a record that fails validation proves nothing.
5. **rule family** -- an OPEN Work already carries the same `rule_id` in a
   recorded finding reference.

Only a live (non-`## DONE`) Work is an owner. A DONE Work keeps its history and
is NOT reopened: an operator repeating a request after DONE is a new action
(entry.existing_work_for_request / T-1363), and silently reopening closed Work
would rewrite the meaning of its closure. When every candidate is DONE the
answer is `DONE_ONLY` with no owner, so the caller must justify new Work rather
than inherit a closed one.

This module never writes. It answers a routing question; opening or linking Work
stays the caller's explicit, journaled act.
"""

from __future__ import annotations

import re
from pathlib import Path

DONE = "## DONE"

#: How an owner was found, most authoritative first. Reported beside the owner
#: so a caller can say WHY this Work is the owner without re-deriving it.
LINKAGE_SUBJECT = "subject-work"
LINKAGE_SOURCE = "linked-source-work"
LINKAGE_DECLARED = "declared-receipt-work"
LINKAGE_DEBT = "accepted-debt-scope"
LINKAGE_FAMILY = "rule-family-work"

_SRC_RE = re.compile(r"^SRC-\d+$")
_WORK_RE = re.compile(r"^T-\d+$")
_EVENT_RE = re.compile(r"^E-\d+$")

#: T-2222: the ONLY text shapes an admission guard may read a Source identity
#: from. Each is a canonical rendering the engine itself emits -- the
#: validator's registered remediation (`source receipts -- active receipt
#: SRC-N: INVALID`), the classifier's unowned-work label (`<rule> SRC-N`), or
#: the bare finding sentence. Anything else is untrusted prose: a description
#: that merely mentions a ticket or source id must never be deduplicated on.
_ADMISSION_PATTERNS = (
    re.compile(
        r"^\s*source receipts -- active receipt (SRC-\d+)"
        r"(?:: INVALID| has no Work Contract)\b",
        re.IGNORECASE,
    ),
    re.compile(r"^\s*active receipt (SRC-\d+)(?:: INVALID| has no Work Contract)\b",
               re.IGNORECASE),
    re.compile(r"^\s*(?:source_receipt_[a-z_]+|source_receipts) (SRC-\d+)\b"),
)

_EVENT_ADMISSION_CACHE: tuple[re.Pattern, ...] | None = None


def _event_admission_patterns() -> tuple[re.Pattern, ...]:
    """The canonical event-subject rendering `_ticket_command` emits.

    T-2221: `conformance._ticket_command` labels an event finding
    ``<rule_id> E-<n>``. Only the accepted-debt owner's rule id qualifies: free
    prose that merely mentions an event is NOT a finding identity, so the guard
    can never deduplicate normal user-authored Work on it.
    """
    global _EVENT_ADMISSION_CACHE
    if _EVENT_ADMISSION_CACHE is None:
        from . import accepted_debt

        _EVENT_ADMISSION_CACHE = (
            re.compile(
                rf"^\s*{re.escape(accepted_debt.RULE_ID)}\s+(E-\d+)\b",
                re.IGNORECASE,
            ),
        )
    return _EVENT_ADMISSION_CACHE


def admission_identities(description: str, verify: str = "") -> list[str]:
    """Every canonical finding identity the admission text names, in order.

    T-2221: a request that names two different identities is not a single
    repair -- the caller must not let the guard pick the first one and admit a
    duplicate under the other. Distinct identities are returned together so
    ``ticket_add`` can refuse the conflict instead of guessing.
    """
    found: list[str] = []
    for text in (description, verify):
        if not isinstance(text, str):
            continue
        for pattern in _ADMISSION_PATTERNS + _event_admission_patterns():
            matched = pattern.search(text)
            if matched:
                identity = matched.group(1).upper()
                if _EVENT_RE.match(identity):
                    # The engine's canonical event spelling is `E-{int}`; a
                    # zero-padded rendering names the same event.
                    from . import accepted_debt

                    identity = accepted_debt.canonical_event_id(identity) or identity
                if identity not in found:
                    found.append(identity)
    return found


def admission_subject(description: str, verify: str = "") -> str | None:
    """The Source a ticket-add request is a repair FOR, or None.

    Anchored to the canonical finding renderings above; free prose that names
    a ticket (`please claim T-396`) or an arbitrary id yields None, so the
    admission guard can never turn unrelated text into an ownership claim.

    A request that names MORE than one distinct identity yields None: the
    identities are in conflict, and choosing one would be a guess.
    """
    identities = admission_identities(description, verify)
    return identities[0] if len(identities) == 1 else None


def _normalized_finding_text(text: object) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().casefold()


def _ticket_finding_text(ticket: dict, field: str) -> str:
    """The comparable text of a parsed BOARD record.

    `parse_board` keeps the priority token in `description` (`[P1] ...`); the
    request being admitted carries the bare finding text, so the token is
    stripped here rather than baked into either side.
    """
    if field == "description":
        text = str(ticket.get("description") or "")
        text = re.sub(r"^\[P\d\]\s*", "", text, count=1)
        return text
    return str((ticket.get("fields") or {}).get(field) or "")


def receipt_text_owners(
    tickets: dict, description: str, verify: str = ""
) -> list[str]:
    """Live Work whose own record carries the SAME canonical finding text.

    T-2222: the second `saipen continue` after a repair ticket was admitted
    must not mint the same ticket again. The match is EXACT after whitespace
    and case normalization -- never a similar title -- and only a live Work
    counts. A DONE Work is skipped: a genuinely new requirement may carry the
    same words and must still be admissible.

    T-2221: BOTH sides are symmetric. The request may carry the finding text in
    its description or its verify, and a Work may carry it in either field; the
    old single-text read compared only the request description. The full owner
    list is returned so two exact-text claimants become ambiguity, never a
    silent first match.
    """
    wanted = {
        _normalized_finding_text(text)
        for text in (description, verify)
        if _normalized_finding_text(text)
    }
    if not wanted:
        return []
    owners: list[str] = []
    for work, ticket in sorted(tickets.items(), key=lambda item: _work_order((item[0],))):
        if not isinstance(ticket, dict) or ticket.get("section") == DONE:
            continue
        carried = {
            _normalized_finding_text(_ticket_finding_text(ticket, field))
            for field in ("description", "verify")
        }
        if carried & wanted:
            owners.append(work)
    return owners


def receipt_text_owner(
    tickets: dict, subject: str, description: str, verify: str = ""
) -> str | None:
    """The single live text owner, or None when absent OR ambiguous."""
    owners = receipt_text_owners(tickets, description, verify)
    return owners[0] if len(owners) == 1 else None


def resolve(root: Path | str, finding: dict, tickets: dict) -> dict:
    """The existing live Work that owns `finding`, or an honest refusal.

    Returns ``{"ok", "code", "owner", "linkage", "candidates"}``:

    * ``ROUTED_TO_OWNER`` -- one live Work owns it; use it, do not start.
    * ``DONE_ONLY`` -- the subject was tracked, but only by DONE Work. No owner
      is returned: a closed Work is history, not a queue slot.
    * ``NO_OWNER`` -- nothing on the BOARD owns this subject.
    * ``AMBIGUOUS`` -- more than one live Work claims it. The caller must pick,
      because guessing would reproduce the duplicate-ownership defect.
    """
    root = Path(root)
    subject = str(finding.get("subject_id") or "").strip()
    rule_id = str(finding.get("rule_id") or "").strip()
    candidates: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(work: str | None, linkage: str) -> None:
        if not work or not _WORK_RE.match(str(work)):
            return
        work = str(work)
        if work in seen or work not in tickets:
            return
        seen.add(work)
        candidates.append((work, linkage))

    if _WORK_RE.match(subject):
        add(subject, LINKAGE_SUBJECT)
    if _SRC_RE.match(subject):
        for work, linkage in _source_owners(root, subject, tickets):
            add(work, linkage)
    debt_refusal: str | None = None
    _in_debt_scope = False
    if _EVENT_RE.match(subject):
        debt_owners, debt_refusal = _accepted_debt_owners(root, subject, tickets)
        _scopes_now, _ = _accepted_debt_scopes(root, subject)
        _in_debt_scope = bool(_scopes_now)
        for work in debt_owners:
            add(work, LINKAGE_DEBT)
    for work, linkage in _family_owners(
        tickets, rule_id, subject, subject_in_debt_scope=_in_debt_scope
    ):
        add(work, linkage)

    # T-1018: an operator-blocked family owner (BLOCKED section, operator
    # blocker class head, blocker text naming this rule) is the HOLDING
    # owner of the finding. Debt-scope text owners (a DONE historical row
    # mentioning the event, or the live repair ticket admitted for it) must
    # not outrank it: the narrow HISTORICAL_AUTHORITY_DEBT classification in
    # conformance keys on exactly this shape, and routing to the repair
    # ticket instead collapsed back to terminal ENGINEERING_REQUIRED.
    def _operator_blocked_family(work: str, why: str) -> bool:
        if why != LINKAGE_FAMILY:
            return False
        row = tickets.get(work) or {}
        if row.get("section") != "## BLOCKED":
            return False
        blk = str((row.get("fields") or {}).get("blocker") or "").strip().upper()
        return blk.startswith(
            ("OPERATOR_REQUIRED", "WAIT_USER_DECISION", "BLOCKED_EXTERNAL", "WAIT_USER_CONFIRMATION")
        )

    _family_holds = [(w, why) for w, why in candidates if _operator_blocked_family(w, why)]
    if len(_family_holds) == 1:
        candidates = list(_family_holds)

    live = [(w, why) for w, why in candidates if tickets[w].get("section") != DONE]
    done = [w for w, _why in candidates if tickets[w].get("section") == DONE]
    base = {
        "subject": subject or None,
        "rule_id": rule_id or None,
        "candidates": [
            {"work": w, "linkage": why} for w, why in sorted(candidates, key=_work_order)
        ],
    }
    if len(live) == 1:
        work, why = live[0]
        claimable, blocker, unclaimable = _claimability(tickets[work])
        return {
            "ok": True,
            "code": "ROUTED_TO_OWNER",
            "owner": work,
            "linkage": why,
            "owner_claimable": claimable,
            "owner_blocker": blocker or None,
            "owner_unclaimable_reason": unclaimable or None,
            **base,
        }
    if len(live) > 1:
        return {"ok": False, "code": "AMBIGUOUS", "owner": None, "linkage": None,
                "live": [w for w, _why in sorted(live, key=_work_order)], **base}
    if done:
        return {"ok": True, "code": "DONE_ONLY", "owner": None, "linkage": None,
                "done": sorted(done, key=_work_order), **base}
    if debt_refusal:
        # T-2221: an event subject whose accepted-debt registry could not be
        # validated is NOT an unowned subject. Answering NO_OWNER here would
        # invite the duplicate ticket this resolver exists to prevent, so the
        # refusal is explicit and yields no executable command.
        return {
            "ok": False,
            "code": "DEBT_EVIDENCE_UNREADABLE",
            "owner": None,
            "linkage": None,
            "detail": debt_refusal,
            **base,
        }
    return {"ok": True, "code": "NO_OWNER", "owner": None, "linkage": None, **base}


#: A blocker's machine-class head that precedes its actual subject.
_BLOCKER_CLASS_HEAD = re.compile(r"^[A-Z][A-Z0-9_]*(?::\s*|\s+--\s+)")


def _blocker_directly_claims(text: str, patterns: list[re.Pattern]) -> bool:
    """True when a blocker names the debt event as ITS subject.

    A ticket whose blocker is a hold on the event itself ("HELD -- E-1277") is
    a live competing owner and must keep producing AMBIGUOUS. A blocker that
    merely notes the debt inside an unrelated status sentence ("publication
    hold; ... remains CURRENT_FAIL on E-1277") is an incidental mention and
    cannot turn the explicit owner into a guess. The distinction is the
    subject position: after the declared blocker-class head, the event must
    appear before any clause boundary and within a short subject segment.
    """
    body = str(text or "").strip()
    head = _BLOCKER_CLASS_HEAD.match(body)
    if head:
        body = body[head.end() :].lstrip()
    for pattern in patterns:
        found = pattern.search(body)
        if not found:
            continue
        prefix = body[: found.start()]
        if any(separator in prefix for separator in (";", ". ", " -- ", ", ")):
            continue
        if len(prefix) <= 60:
            return True
    return False


def _accepted_debt_owners(
    root: Path, event: str, tickets: dict
) -> tuple[list[str], str | None]:
    """Work carrying an event of the VALIDATED debt scope that covers `event`.

    T-2221. The scope is the record's exact `accepted_missing_events` set, so
    two events of ONE registered obligation route to one owner while an event
    of a distinct record never does. A record that fails validation (schema,
    integrity, lineage, project, check version) is never half-read; when no
    validated scope covers the subject the caller gets the refusal instead of a
    fabricated NO_OWNER.
    """
    scopes, unreadable = _accepted_debt_scopes(root, event)
    if not scopes:
        return [], unreadable
    patterns = [
        re.compile(rf"(?<![\w-])E-0*{re.escape(scope_event[2:])}(?![\w-])")
        for scope in scopes
        for scope_event in scope
    ]
    primary_owners: list[str] = []
    direct_blocker_owners: list[str] = []
    for work, ticket in sorted(tickets.items(), key=_work_order):
        if not isinstance(ticket, dict):
            continue
        fields = ticket.get("fields") or {}
        primary_texts = [
            str(ticket.get("description") or ""),
            str(fields.get("verify") or ""),
        ]
        blocker_text = str(fields.get("blocker") or "")
        if any(pattern.search(text) for pattern in patterns for text in primary_texts):
            primary_owners.append(work)
        elif blocker_text and _blocker_directly_claims(blocker_text, patterns):
            direct_blocker_owners.append(work)
    # T-2328: an explicit description/verify owner (e.g. `T-457
    # log_provenance_marker E-2429`) and a blocker that directly holds the
    # event are BOTH live owners -- that stays AMBIGUOUS. A blocker that only
    # mentions the debt inside unrelated status prose (e.g. `T-500`) is
    # incidental and cannot compete with the explicit owner.
    return (primary_owners + direct_blocker_owners), None


def _accepted_debt_scopes(
    root: Path, event: str
) -> tuple[list[set[str]], str | None]:
    """The validated accepted-debt event sets that contain `event`.

    `accepted_debt.load_record` is the ONE validator (schema, integrity digest,
    project lineage, project identity and consuming-check version). An
    unreadable registry or a corrupt record is remembered, not raised: the
    caller refuses only when nothing valid established the scope.
    """
    from . import accepted_debt

    canonical = accepted_debt.canonical_event_id(event)
    if not canonical:
        return [], None
    try:
        files = accepted_debt._record_files(Path(root))
    except OSError as exc:
        return [], f"accepted-debt registry unreadable: {exc}"
    scopes: list[set[str]] = []
    unreadable: str | None = None
    for path in files:
        try:
            record = accepted_debt.load_record(Path(root), path.stem)
        except accepted_debt.AcceptedDebtRefusal as refusal:
            unreadable = f"{path.stem}: {refusal.detail}"
            continue
        except (OSError, ValueError, TypeError, KeyError) as exc:
            unreadable = f"{path.stem}: {exc}"
            continue
        declared = record.get("accepted_missing_events")
        if not isinstance(declared, list) or not all(
            isinstance(item, str) for item in declared
        ):
            unreadable = f"{path.stem}: accepted_missing_events malformed"
            continue
        scope = {accepted_debt.canonical_event_id(item) for item in declared} - {None}
        if canonical in scope:
            scopes.append(scope)
    if scopes:
        return scopes, None
    return [], unreadable


def _claimability(ticket: dict) -> tuple[bool, str, str]:
    """Whether `saipen claim` on the owner will actually run, and why not.

    T-2221: ownership is not eligibility. `claim` refuses every ticket with a
    blocker field (``TICKET_NOT_WORKABLE``), a non-open section, an INVALID
    claim pair and a live foreign claim. A projection that advertises claim on
    such an owner hands back a dead line; the owner and its blocker stay
    visible instead.
    """
    from .board import claim_status

    fields = ticket.get("fields") or {}
    blocker = str(fields.get("blocker") or "").strip()
    if blocker:
        return False, blocker, "blocked"
    section = ticket.get("section")
    if section not in ("## TODO", "## DOING"):
        return False, "", "not-open"
    status = claim_status(ticket, None, None)
    if status == "INVALID":
        return False, "", "invalid-claim"
    if status == "FOREIGN_LIVE":
        return False, "", "live-foreign-claim"
    return True, "", ""


def _work_order(item) -> tuple[int, str]:
    """Numeric ticket order, so T-9 precedes T-10 for a human reader."""
    work = item[0] if isinstance(item, tuple) else item
    digits = re.sub(r"\D", "", str(work))
    return (int(digits) if digits else 0, str(work))


def _source_owners(root: Path, source: str, tickets: dict) -> list[tuple[str, str]]:
    """Work linked to `source` through the intake projection or BOARD fields.

    T-2222: the intake projection is ONE source, never a gate. A missing,
    unreadable or corrupt index still leaves the BOARD scan intact -- a
    missing source body is exactly the condition that must not erase known
    ownership.
    """
    found: list[tuple[str, str]] = []
    try:
        from . import intake

        index = intake._read_index(root)
        projection = index.get("tombstones", {}).get(source) or index.get("active", {}).get(source)
        if isinstance(projection, dict):
            linked = projection.get("linked_work")
            if isinstance(linked, str) and linked:
                found.append((linked, LINKAGE_SOURCE))
    except Exception:  # an unreadable projection never blocks the board scan
        pass
    for tid, ticket in tickets.items():
        raw = str((ticket.get("fields") or {}).get("source_receipts") or "")
        declared = {part.strip() for part in raw.split(",") if part.strip()}
        if source in declared:
            found.append((tid, LINKAGE_DECLARED))
    return found


def _family_owners(
    tickets: dict, rule_id: str, subject: str, *, subject_in_debt_scope: bool = False
) -> list[tuple[str, str]]:
    """OPEN Work whose recorded finding reference names this rule and subject.

    The reference grammar is the one the engine already writes into a blocked
    ticket (`rule_id` plus subject appear in the blocker text). Matching is
    lexical on whole tokens so `SRC-003` never matches `SRC-0030`.

    T-1018: when the subject event is inside a VALIDATED accepted-debt
    scope, an operator-blocked row naming the RULE (but no literal event id
    -- the scope supplies the binding, as on Wintage T-1002 whose truncated
    blocker names only the rule) is still a family owner. Without this, the
    holding ticket never resolves and the narrow debt classification in
    conformance can never fire.
    """
    if not rule_id:
        return []
    found: list[tuple[str, str]] = []
    for tid, ticket in sorted(tickets.items()):
        fields = ticket.get("fields") or {}
        blocked = str(fields.get("blocker") or "")
        if not blocked:
            continue
        if rule_id not in blocked:
            continue
        if subject and not _mentions(blocked, subject):
            if not subject_in_debt_scope:
                continue
            head = blocked.strip().upper()
            if not head.startswith(
                ("OPERATOR_REQUIRED", "WAIT_USER_DECISION", "BLOCKED_EXTERNAL", "WAIT_USER_CONFIRMATION")
            ):
                continue
        found.append((tid, LINKAGE_FAMILY))
    return found


def _mentions(haystack: str, needle: str) -> bool:
    return re.search(rf"(?<![\w-]){re.escape(needle)}(?![\w-])", haystack) is not None


def route_command(result: dict) -> str | None:
    """The one executable move for a resolution, or None when none exists.

    A routed finding yields the existing Work's claim, never a `saipen start`:
    that is the loop SRC-276 F-01 measured. An unowned or ambiguous subject
    yields None so the caller must state its justification.

    T-2221: a resolved owner that the supported claim route will refuse (a
    blocker, a non-open section, an INVALID or live foreign claim) yields no
    command either. The owner and its blocker remain in the result, so the
    caller exposes the obligation instead of advertising a dead claim.
    """
    if result.get("code") == "ROUTED_TO_OWNER" and result.get("owner"):
        if result.get("owner_claimable") is False:
            return None
        # T-2056: the verb is `saipen claim`, not `saipen ticket claim` (no such
        # action exists, so this resolver used to hand back an unrunnable line).
        return f"saipen claim {result['owner']}"
    return None
