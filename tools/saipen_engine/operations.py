"""Core operations: claim / transition / checkpoint / ticket lifecycle /

goal / stop (NITRO M3-M5, integrity-repaired).


Every operation is PLAN / APPLY separated around an immutable OperationPlan.


PLAN reads the project snapshot, validates the request, computes the intended

exact bytes for every target (encoding already applied by the codec), and

returns the plan -- writing ZERO bytes. `--dry-run` renders the plan and

nothing else.


APPLY consumes THAT plan object under the writer lock: runs Recovery

preflight, re-checks every declared precondition against the live files

(STALE_STATE refusal), journals PREPARED, applies the ordered targets, verifies

the written result, and only then marks VERIFIED + COMMITTED. The plan's op_id

is the applied op_id; the plan's bytes are the committed bytes. A commit

failure always wins over the semantic success metadata.


STATE is mutated ONLY through owned-field patches (state.patch_state): every

operation declares exactly which keys it owns, everything else is preserved.

There is no `_render_state` anymore.

"""


from __future__ import annotations


import dataclasses
from contextvars import ContextVar

import json

import os

import re

import datetime

import hashlib

import uuid

from pathlib import Path


from . import codec, ownership, phases

from .board import (

    BLOCKER_SCOPES,

    CLOSURE_MODES,

    DEFAULT_BLOCKER_SCOPE,

    DEFAULT_CLOSURE_MODE,

    PUBLICATION_RELEASE_ROUTE,

    REGRESSION_REQUIRED,

    MAX_LIVE_RECORD_CHARS,

    USER_EXPLICIT_TRUE,

    assert_live_record,

    assert_single_record,

    claim_status,

    continuation_parent,

    escape_ticket_description,

    iso_utc_sort_key,

    parse_board,

    pick_next_work,

    remove_ticket_field,

    reserved_continuation_child,

    set_ticket_field,

    strict_iso_utc,

    ticket_has_blocker,

    ticket_is_workable,

)

from .codec import redact_credentials

from . import board_scrub

from .board_scrub import SCRUB_EVIDENCE_ROOT

from .board_compaction import (

    CompactionResult,

    foreign_field_ticket_ids,

    oversized_ticket_ids,

    unrecognized_field_ticket,

    prepare_existing,

    prepare_expanded,

    prepare_new,

    resolve_detail,

)

from .fast_check import block_parked_evidence_error, validate_texts

from .goal_authority import budget_exhausted
from .goal_authority import GOAL_TICKET_CAP as GOAL_TICKET_CAP
from .goal_authority import GOAL_WAVE_CAP as GOAL_WAVE_CAP

from .journal import MISSING_FILE_DEPENDENCY, hash_bytes

from .log import (

    VALID_TAXONOMIES,

    ActiveTicketBlockStructure,

    LogEventError,

    active_ticket_block_structure,

    prepare_bounded_event,

)

from .plan import OperationPlan, TargetPlan, apply_plan, build_plan

from .result import Result

from .state import (

    CONVERGE_CONTINUE_WAIT as _CONVERGE_CONTINUE_WAIT,

    CONVERGE_CREW_WAIT as _CONVERGE_CREW_WAIT,

    parse_state,

    patch_state,

    remove_state_fields,

    transition_execution_intent,

    is_legal_wait,

    running_schema_version,

    running_style_token,

    is_absolute_home,

)


#: What the `saipen checkpoint` COMMAND SURFACE accepts. Deliberately narrower

#: than the LOG grammar: an operator typing a checkpoint writes a decision or a

#: run, and the other record types are produced by the operations that own them.

_CHECKPOINT_TAXONOMIES = {"DEC", "RUN"}


def _now() -> str:

    return datetime.datetime.now(datetime.timezone.utc).strftime("%d.%m.%y %H:%M")


def uuid4_hex() -> str:

    return uuid.uuid4().hex


def _utc_iso() -> str:

    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class _operation_clock:

    """ONE frozen UTC instant for one ownership-sensitive operation.


    The wall clock is read exactly ONCE at the start of the operation; claim

    classification, the claim_time written during a transfer/refresh, and the

    LOG display timestamp are all derived from that single instant. Reading

    three independent wall clocks for one ownership decision is what let the

    CORE-001 handover evidence flip verdict between two runs of identical

    committed code: the fixture's LIVE claim classified as live at capture

    time and stale on the later rerun (SRC-026 REVIEW repair).


    A caller that needs to pin the instant (tests, replays) passes it in; the

    derived strings are then deterministic functions of that instant alone.

    """


    __slots__ = ("instant",)


    def __init__(self, instant: datetime.datetime | None = None) -> None:

        self.instant = instant or datetime.datetime.now(datetime.timezone.utc)


    @property

    def utc(self) -> str:

        return self.instant.strftime("%Y-%m-%dT%H:%M:%SZ")


    @property

    def now(self) -> str:

        return self.instant.strftime("%d.%m.%y %H:%M")


def _clock_instant(now: datetime.datetime | _operation_clock | None) -> datetime.datetime | None:

    """Unwrap a frozen operation clock to its instant (identity otherwise).


    `None` means "no fixed instant", which the shared ownership authority

    resolves to its own single read -- never three.

    """

    if isinstance(now, _operation_clock):

        return now.instant

    return now


class StateMalformedError(ValueError):

    """Raised when STATE.md is present but cannot be parsed whole.


    Mutators MUST fail closed with VALIDATION_FAILED/state-malformed and

    zero canonical writes; a corrupt STATE may never silently mutate as if

    it were the empty dict (T-1003 hostile findings).

    """


class CheckpointError(ValueError):

    """The checkpoint is not loadable as canonical SAIPEN state.


    Raised by the canonical checkpoint loader BEFORE any decode/parse when a

    `.saipen/` is missing STATE.md/BOARD.md/LOG.md, or any carries a

    non-canonical encoding (UTF-16/BOM). Surfaces as VALIDATION_FAILED with

    zero canonical writes (T-1003 / P1#3, P1#4).


    ``code`` names the refusal class when it is more precise than the generic

    VALIDATION_FAILED -- e.g. HISTORY_LEDGER_CORRUPT for immutable-ledger

    corruption. It is one of the registered error_codes so the code survives

    the Result closure and reaches the outer Fleet/continue surface.

    """


    def __init__(self, message: str = "", *, code: str = "VALIDATION_FAILED"):

        super().__init__(message)

        self.code = code


class HomeDeadError(ValueError):

    """`STATE.saipen_home` names an absolute path that is not a SAIPEN install.


    The bootloader cannot load the protocol the checkpoint was written against

    (CORE Р вЂ™Р’В§ 1.2), so an ORDINARY mutation must refuse with HOME_REQUIRED and

    zero canonical writes. `saipen rebind-home --auto` is the ONE operation

    allowed to repair the dead pointer when a replacement is already proven;

    the explicit form (`saipen rebind-home <candidate>`) does so only after

    proving an explicitly named candidate (hostile-regression, P0#3).

    """


class HomeInaccessibleError(ValueError):

    """`STATE.saipen_home` is another user's install this account cannot read.


    Not a dead pointer (T-1647): rebinding it would move the project off its

    runtime for every account, so the refusal names no rebind.

    """


# Only a live mutation can spend standing retention authority. Bind it to
# the target root so nested reads cannot repair an unrelated project.
_repair_root = ContextVar("retention_repair_root", default=None)


def _state_guard(fn):

    """Convert a checkpoint/STATE raise into the operation's structured refusal.


    Every PUBLIC mutator must surface VALIDATION_FAILED with zero canonical

    writes when the checkpoint is missing/non-canonical (CheckpointError) or

    STATE.md is present but unparseable (StateMalformedError). One decorator,

    one refusal shape. A DEAD persisted `saipen_home` is a different failure

    with a different repair, so it carries its own code (HOME_REQUIRED) and

    names `saipen rebind-home` (hostile-regression, P0#3).

    """

    import functools


    from inspect import signature
    params = signature(fn)
    mutator = "dry_run" in params.parameters or fn.__name__ == "apply_claim"

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        target = None
        if mutator:
            bound = params.bind(*args, **kwargs).arguments
            if not bound.get("dry_run", False):
                target = Path(bound["project_root"]).resolve()
        token = _repair_root.set(target)
        try:
            try:
                return fn(*args, **kwargs)
            finally:
                _repair_root.reset(token)

        except HomeDeadError as exc:

            return _refuse(

                "HOME_REQUIRED",

                str(exc),

                next_action="saipen rebind-home --auto",

            )

        except HomeInaccessibleError as exc:

            return _refuse("CROSS_USER_RUNTIME_UNAVAILABLE", str(exc))

        except (StateMalformedError, CheckpointError, LogEventError) as exc:

            return _refuse(getattr(exc, "code", "VALIDATION_FAILED"), str(exc))

        except ValueError as exc:

            detail = str(exc)

            for code in ("LOG_EVENT_OVERSIZE", "BOARD_RECORD_OVERSIZE"):

                if detail.startswith(code + ":"):

                    return _refuse(code, detail)

            raise


    return wrapper


#: Damage classes a REPAIR PLANNER is allowed to OBSERVE.

#:

#: Each name is a defect `_read` would otherwise raise on, and each one is a

#: defect some canonical repair already knows how to fix. Raising on it is what

#: makes that repair unreachable -- the reader refuses, so the repair never

#: runs, so the reader keeps refusing -- and that loop has now been measured

#: three times in the field, on three different surfaces, which is why the set

#: is a named constant instead of a third boolean keyword:

#:

#:   `state`             an unparseable reconciliation-owned STATE field

#:                       (`last_event`, a goal counter, the schema/style

#:                       markers). FastPrompter, 13.09.26.

#:   `log`              illegal LOG LINE SYNTAX, the class `normalize_log`

#:                       repairs and could not read. T-1356.

#:   `history_binding`  a `phase: DONE` whose block-parked evidence is not in

#:                       the history at or before `last_event`. SAIPAL,

#:                       16.09.26 -- every verb including `recover` refused.

#:

#: What is NOT on this list is the point of the list. Ledger corruption

#: (duplicate, out-of-order or dangling E-IDs), a dead `saipen_home`, history

#: OWNERSHIP and every protected-path and seat gate stay armed for every

#: caller: those are not damage a planner repairs by looking harder, and

#: relaxing a READ must never become relaxing an AUTHORITY.

REPAIR_OBSERVABLE = ("state", "log", "history_binding")


#: The one ledger-damage class a reader may look past, and never through

#: `REPAIR_OBSERVABLE`. `foreign_tail` is a suffix of the active LOG after the

#: checkpointed `last_event` that `log.foreign_tail_cut` proves no checkpoint

#: ever bound (29.09.26: another project's agent appended `--help` and three of

#: its own events here, and every verb refused as FORENSICALLY_UNRECOVERABLE).

#: Observing it hands the reader the ledger WITHOUT that suffix, so only an

#: operation that also WRITES the LOG without it may ask: `quarantine_log_tail`.

#: A planner that read the cut ledger and appended to the uncut file would

#: validate one ledger and commit another -- which is why reconcile, and every

#: other caller of `REPAIR_OBSERVABLE`, never sees this class.

TAIL_QUARANTINE_OBSERVABLE = ("foreign_tail",)


#: What the quarantine itself reads with (T-1679). A typed head brings two more

#: classes with it: a STATE the same hand left malformed, and the unauthorized

#: marker the cut is about to replace. The quarantine writes the LOG without

#: the suffix and its own event becomes `last_event`; the rows the suffix had

#: closed are named in that event for the reconciliation that follows

#: (`lifecycle_authority.quarantine_note`). `TAIL_QUARANTINE_OBSERVABLE` stays

#: the one class no planner may share.

TYPED_HEAD_QUARANTINE_OBSERVABLE = (*TAIL_QUARANTINE_OBSERVABLE, "state", "lifecycle_authority")


def _read(

    root: Path,

    *,

    allow_dead_home: bool = False,

    observe: tuple[str, ...] = (),

) -> tuple[dict, dict, dict, dict]:

    """Read STATE/BOARD/LOG docs + their parsed forms (normalised view).


    The canonical checkpoint loader: every canonical file MUST exist and be

    plain UTF-8 without a BOM, and STATE must actually parse, BEFORE any

    decode/parse/write. A missing or non-canonical file raises CheckpointError

    (VALIDATION_FAILED, zero canonical writes); an empty or unparseable STATE

    raises the same shape so a corrupt checkpoint can never reach patch_state

    and leak a ValueError traceback through the public CLI (T-1003 / P1#4).


    `observe` names the damage classes a REPAIR PLANNER may look at --

    `REPAIR_OBSERVABLE` above is the closed set and the reason each one is on

    it. The rule it encodes is one sentence: a defect the reader refuses to

    read is a defect no repair can ever reach, because the repair lives behind

    the read. Every class not named stays fully armed, and a caller that names

    a class gets the strict verdict handed back in `docs["_observed"]` rather

    than an exception. Observing is NOT authority: the caller must still PROVE

    its repaired proposal against the same strict validator before a single

    byte is written, and a proposal that cannot pass is refused, never

    committed.

    """

    allow_malformed_state = "state" in observe

    allow_illegal_log = "log" in observe

    allow_unbound_history = "history_binding" in observe

    allow_foreign_tail = "foreign_tail" in observe

    observed: dict[str, str] = {}

    foreign_tail = None

    foreign_tail_refusal = None

    # PERFORMANCE (PERF-003): each canonical checkpoint document is read ONCE.

    # ``read_checkpoint_doc`` folds the old two-step ``checkpoint_preflight``

    # (encoding check) + ``read_document`` (decode) into a single filesystem read,

    # so STATE/BOARD/LOG are no longer opened twice during PLAN. The preflight

    # contract (missing / non-canonical-UTF-8 refusal, zero canonical writes) is

    # preserved exactly by raising ``CheckpointError`` with the same problem text.

    try:

        state_doc = codec.read_checkpoint_doc(root, "STATE.md")

        board_doc = codec.read_checkpoint_doc(root, "BOARD.md")

        log_doc = codec.read_checkpoint_doc(root, "LOG.md")

    except codec.CheckpointLoadError as exc:

        raise CheckpointError(str(exc))

    if not state_doc.text_norm.strip():

        raise CheckpointError(

            "STATE.md is empty -- not a usable checkpoint; a checkpoint needs "

            "a parsed frontmatter fence"

        )

    from .state import parse_state_or_error


    state, state_error = parse_state_or_error(state_doc.text_norm)

    if state_error and not allow_malformed_state:

        raise StateMalformedError(f"state-malformed: {state_error}")

    if state_error:

        observed["state"] = state_error

    if state_error:

        # CORE-002 reconciliation path: fall back to the lenient frontmatter

        # parse so the repair set can be derived at all. `state_error` is the

        # STRICT verdict and travels with the docs -- the caller proves the

        # repaired proposal against it rather than trusting it.

        from .state import parse_frontmatter


        lenient, parse_error = parse_frontmatter(state_doc.text_norm)

        state = lenient if lenient is not None else {}

        if parse_error:

            raise StateMalformedError(f"state-malformed: {parse_error}")

    board = parse_board(board_doc.text_norm)

    from .log import read_history_snapshot_and_logs_digest, snapshot_contract_errors

    from .state import CODE_HOME_INACCESSIBLE, home_refusal, running_home


    # The PERSISTED bootloader pointer is validated as a POINTER, separately

    # from the running install that owns VERSION/schema/STYLE

    # (hostile-regression, P0#3). A dead absolute `saipen_home` means the

    # protocol this checkpoint was written against cannot be loaded here, so

    # every ORDINARY mutation refuses BEFORE journaling; `rebind-home` passes

    # allow_dead_home=True because repairing that pointer is its whole job.

    if not allow_dead_home:

        refused = home_refusal(state.get("saipen_home"))

        if refused is not None and refused[0] == CODE_HOME_INACCESSIBLE:

            raise HomeInaccessibleError(f"home-inaccessible: {refused[1]}")

        home_problem = refused[1] if refused else None

        if home_problem is not None:

            raise HomeDeadError(

                f"home-dead: {home_problem} -- the bootloader cannot load the "

                f"protocol this checkpoint names, so ordinary mutation is "

                f"refused; converge it with `saipen rebind-home --auto` "

                f"(or name the replacement explicitly with `saipen "

                f"rebind-home <candidate-home-path>`)"

            )

    # ONE strict complete-history snapshot before any planning

    # (hostile-regression, P0#2). The SAME pass supplies the immutable-ledger

    # verdict and the E-ID tail, so a mutation is planned against exactly the

    # evidence that was validated -- never a second, possibly different read.

    #

    # A void/forged sealed+active LOG (duplicate E-IDs, a dangling or

    # non-decreasing parent edge, out-of-order events, an illegal line) would

    # otherwise let a mutation PLAN against a trusted record that does not

    # exist. Refuse before journaling, zero canonical writes; `fast_check`

    # applies the same contract so live verification FAILs it too.

    #

    # Scoped to THIS install's OWN project (its `saipen_home` resolves to the

    # running install): that is the immutable ledger the audit defends

    # (LOG-001..013). Sub-instance and foreign-home projects carry their own

    # histories validated by the sub contract (subs.py), and rejecting theirs

    # here would abort legitimate sub collection -- the running install is the

    # only home whose ledger it is the authority for.

    from .log import HistoryOwnershipError


    # Second-wave P1 ownership: a symlinked/junction/reparse/non-regular

    # history node is refused BEFORE reading external bytes. It surfaces as

    # the same structured CheckpointError (VALIDATION_FAILED, zero writes) as

    # any other corrupt checkpoint, never a raw traceback.

    try:

        # PERF-003 (audit ed1f86e8): the mutation reader consumes only the

        # structured events + derived max_ticket_id, never the combined

        # whole-history text (a 1 MB+ string on every mutation load). Skip

        # materializing it; any caller that genuinely needs the raw history

        # text uses retain_text=True explicitly.

        snapshot, _logs_digest = read_history_snapshot_and_logs_digest(root, retain_text=False)

    except HistoryOwnershipError as exc:

        raise CheckpointError(f"history-ownership: {exc}")

    if allow_foreign_tail:

        from .log import foreign_tail_cut, snapshot_contract_errors as _ledger_errors


        if _ledger_errors(snapshot):

            try:

                _bound = int(str(state.get("last_event")).strip())

            except (TypeError, ValueError):

                _bound = None

            from .lifecycle_authority import journal_floor as _journal_floor


            foreign_tail, foreign_tail_refusal = foreign_tail_cut(

                snapshot,

                log_doc.text_norm,

                _bound,

                journal_floor=_journal_floor(root, snapshot.events)[0],

            )

            if foreign_tail is not None:

                observed["foreign_tail"] = "; ".join(_ledger_errors(snapshot)[:4])

                snapshot = foreign_tail.snapshot

        else:

            foreign_tail_refusal = (

                "the complete LOG history already passes the immutable-ledger contract"

            )

    parked_error = block_parked_evidence_error(state, board, snapshot.events)

    if parked_error is not None:

        # The measured deadlock (T-1382, SAIPAL 16.09.26, last_event 951): this

        # raise is unconditional, `reconcile` reads through this same path, and

        # `_state_phase_repairs` -- which already derives the correct pair from

        # the transition chain -- sits on the other side of it. So the project

        # had a repair and no way to run it: status, next, continue, recover,

        # every recover subcommand, transition, claim, checkpoint and start all

        # answered VALIDATION_FAILED and named no command that could help.

        # The planner may now SEE the unbound shape. It still may not commit

        # one: its proposal is proved against this same binding rule by

        # `validate_texts` before any write.

        if not allow_unbound_history:

            raise CheckpointError(f"state-history-binding: {parked_error}")

        observed["history_binding"] = parked_error

    _home = state.get("saipen_home")

    # T-1010: the cross-platform absolute classifier -- a foreign-OS absolute

    # home must not read as legacy-relative on this host and skip the

    # running-install history ownership gate.

    #

    # T-2294 R001 (SAIHANDOFF 03.12.26, _BZDECOMP): the ownership gate is no

    # longer `== running_home()`. A project bound to a dev home and invoked

    # through the PATH machine runtime (or any legitimate install projection

    # of the same fleet) is NOT a foreign home: its LOG.md lives with the

    # project, its immutable-ledger contract is install-independent, and

    # `fast_check`/`route_next` already validate it unconditionally. Gating

    # only this reconcile path made the SAME project surface

    # HISTORY_LEDGER_CORRUPT + the accept-history-loss route through one

    # entrypoint and a bare VALIDATION_FAILED through the other, hiding the

    # recovery route from the very host that was invoked. The check is

    # diagnostic (read-only, never a write), so recognizing a legitimate

    # projection cannot damage foreign sub-project collection -- the sub

    # contract (subs.py) owns those histories, and this reader never runs on

    # their roots.

    if (

        _home

        and str(_home).strip()

        and is_absolute_home(_home)

    ):

        history_problems = snapshot_contract_errors(snapshot)
        if history_problems and _repair_root.get() == root.resolve():
            from .history_retention import self_heal_history
            if self_heal_history(root, history_problems):
                # Keep the exact witnessed events and digest. Only newly
                # accepted edges can change the verdict for this snapshot.
                from .log import _accepted_retention_edges
                snapshot = dataclasses.replace(
                    snapshot, accepted_edges=_accepted_retention_edges(root)
                )
                history_problems = snapshot_contract_errors(snapshot)

        if allow_illegal_log:

            # T-1356: `normalize_log` is the repair for illegal LOG LINES, and

            # it cannot read the state it repairs if line syntax refuses the

            # read -- the deadlock measured live, where every mutation was

            # refused and no canonical route rewrote a line. It sees past that

            # one class and nothing else: duplicate, out-of-order or broken

            # parent edges are ledger damage this operation does not repair and

            # must never plan on top of.

            illegal = set(snapshot.illegal_lines)

            history_problems = [problem for problem in history_problems if problem not in illegal]

        if history_problems:

            raise CheckpointError(

                "history-void: complete LOG history fails the immutable-ledger "

                "contract -- "

                + "; ".join(history_problems[:4])

                + (

                    f" (tail quarantine not provable: {foreign_tail_refusal})"

                    if foreign_tail_refusal

                    else ""

                ),

                code="HISTORY_LEDGER_CORRUPT",

            )

    # T-1671 (SRC-192): canonical lifecycle state must stand on an operation.

    # A STATE whose `last_event` sits above the newest journaled event, or a

    # `## DONE` row vouched for only by events no operation wrote, was typed by

    # an executor that lost the control route -- and every reader used to

    # accept it because the bytes parse. Refusing here is what keeps a later

    # operation from building on that head and burying it under a new floor.

    # Only the reconciliation planner names the class, because it is the one

    # reader that repairs it (`lifecycle_authority.OBSERVABLE`).

    from . import lifecycle_authority as _lifecycle_authority


    lifecycle = _lifecycle_authority.assess(root, state, board, snapshot.events)

    if lifecycle["status"] == _lifecycle_authority.UNAUTHORIZED:

        if _lifecycle_authority.OBSERVABLE not in observe:

            raise CheckpointError(

                _lifecycle_authority.refusal_detail(lifecycle),

                code=_lifecycle_authority.CODE,

            )

        observed[_lifecycle_authority.OBSERVABLE] = lifecycle["detail"]

    from . import goal_authority


    authority_preconditions = {}

    grant_errors = goal_authority.prove(

        root, state, history_events=snapshot.events, dependencies=authority_preconditions,

    )

    if grant_errors:

        raise CheckpointError("goal-authority: " + "; ".join(grant_errors))

    log_tail = snapshot.tail

    # ALWAYS bind the complete sealed history (`.saipen/logs` numeric segments)

    # as a read precondition so APPLY rechecks it under the lock and refuses

    # STALE_STATE the moment a sealed segment is altered between PLAN and APPLY

    # (hostile-regression, P0#2). The `_logs_digest` here is produced by the

    # SAME single pass that built `snapshot` (PERF-003): one read of every

    # sealed segment, framed with the exact `saipen-delete-tree-v1` identity, so

    # APPLY's under-lock recheck compares the same value it always did -- just

    # without a second content read. The miss case is still pinned to the

    # `tree-missing-v1` sentinel (never a conditional hash_tree()/None skip,

    # which is exactly how a fabricated sealed log was once admitted).

    # PERFORMANCE (T-1014): the ONE call-scoped HistorySnapshot is exposed so

    # same-command consumers (transition/finish/ticket_add PLAN paths) reuse

    # the captured events/combined text instead of re-opening the complete

    # LOG history a second time. Nothing is cached across commands, and

    # APPLY/recovery still revalidate LIVE evidence under the lock.

    docs = {

        "state": state_doc,

        "board": board_doc,

        "log": log_doc,

        "_logs_digest": _logs_digest,

        "_history": snapshot,

        # Every damage class the caller ASKED to observe and that was actually

        # present, as the strict verdict text. A caller that named a class and

        # finds nothing here read a surface that is clean on that class.

        "_observed": observed,

        # T-1671: the lifecycle-authority verdict of THIS read, for the planner

        # that asked to observe an unauthorized head and must repair it.

        "_lifecycle": lifecycle,

        # T-1326 P0: the canonical project root travels WITH the documents. Every

        # later `_event_line` therefore externalizes an oversized event

        # losslessly without the caller having to remember a `root=` keyword --

        # lossless construction is a property of the checkpoint, not an

        # accidental caller opt-in.

        "_root": Path(root),

        "_authority_preconditions": authority_preconditions,

    }

    if state_error:

        # Set only on the CORE-002 tolerant path: the STRICT verdict the

        # lenient `state` was read in spite of. Empty means "parsed clean".

        docs["_state_error"] = state_error

    if allow_foreign_tail:

        # The proven cut, or None with the reason it was not provable.

        docs["_foreign_tail"] = foreign_tail

        docs["_foreign_tail_refusal"] = foreign_tail_refusal

    return docs, state, board, log_tail


def _live_before(root: Path, rel: str, doc) -> str:

    """The before-hash of an EXTRA target, in the journal's live convention.


    `codec.read_document` represents a missing file as an empty document, and

    the hash of empty bytes is a real hash. The journal represents a missing

    file as "". Using the document hash for a target that does not exist yet

    therefore declared a precondition nothing could satisfy, and the FIRST

    write of that file was refused as `unexpected live bytes (live '')` --

    reproduced by the first no-publish release in a project with no

    `digest.md`. Extra targets must speak the journal's convention.

    """

    return doc.raw_hash if (root / rel).exists() else ""


def _target(doc, path: str, role: str, new_text: str) -> TargetPlan:

    """One planned write target: exact bytes + before/after hashes computed

    from the read document and the planned content."""

    return TargetPlan(

        path, role, doc.encode(new_text), doc.raw_hash, hash_bytes(doc.encode(new_text))

    )


def _docs_preconditions(docs: dict, *keys: str) -> dict:

    pc = {f".saipen/{key.upper()}.md": docs[key].raw_hash for key in keys}

    # The complete sealed LOG history (hostile-regression, P0#2): bound as a

    # read precondition so APPLY rechecks it under the lock. Never a write

    # target, so it stays a read-only dependency and is rechecked even when no

    # canonical file is written.

    _ld = docs.get("_logs_digest")

    if _ld:

        pc[".saipen/logs"] = _ld

    pc.update(docs.get("_authority_preconditions") or {})

    return pc


def _actor_provenance(state: dict, agent: str, message: str) -> str:

    """Record WHO performed this mutation when it is not the seated agent.


    CORE-001 (SRC-026:R001): event wording is NOT an authorization transition.

    The predecessor of this helper prepended `agent handover old -> new`

    whenever the acting agent differed from persisted `STATE.agent`, and the

    call sites then wrote `STATE.agent = agent` -- so a mutation with nothing

    to do with the active ticket silently moved the execution seat while BOARD

    kept the real owner's claim. The split committed (E-5941) because the fast

    gate had no owner invariant, and the canonical validator refused it later.


    What survives is exactly the useful half: out-of-band actor provenance in

    the journal. Ownership now moves ONLY through `ownership`-mediated claim /

    handover operations, which mutate STATE.agent, BOARD owner and BOARD

    claim_time inside one transaction.

    """

    seated = state.get("agent")

    if seated and seated != agent:

        return f"actor {agent} (seat {seated}); {message}"

    return message


def _seat_agent(state: dict, board_text: str, agent: str) -> str:

    """The `STATE.agent` value a NON-TRANSFERRING mutation may persist.


    THE out-of-band actor rule (CORE-001): a non-transferring operation --

    adding future Work, persisting user intent, capturing an audit source,

    checkpointing unrelated future work -- NEVER moves the execution seat.

    Ownership moves ONLY through claim/handover operations, which mutate

    BOARD ownership in the same transaction and pass their own value, so

    they deliberately do NOT call this.


    Audit/17 CORE-002 (SRC-026:R001 REVIEW reopen): the previous answer

    chose between `actor` and `board owner`, which still conflated the

    actor performing an operation with the persistent seat:

      * an actor filing future Work with NO active ticket silently took the

        seat (`persisted_execution_agent` fell back to `actor`);

      * with an UNCLAIMED active ticket the same fallback fired even though

        nothing was claimed;

      * with a PRE-EXISTING owner/STATE split (STATE.agent=A, BOARD owner=B)

        an unrelated mutation silently "healed" the corruption to B instead

        of exposing it.


    The seat rule is PRESERVATION: validate the BEFORE ownership snapshot,

    refuse when it is already invalid (the caller surfaces the refusal --

    zero STATE/BOARD/LOG mutation for a corrupt ownership state), and

    otherwise return BEFORE STATE.agent unchanged. `agent` is returned only

    under the narrow initialization case where the BEFORE state carries no

    agent at all (existing initialization semantics), never as ordinary

    fallback behavior.

    """

    seated = state.get("agent")

    own = ownership.classify_active_ownership(state, board_text, agent)

    split = ownership.preexisting_split_error(own, seated)

    if split:

        raise OwnershipSplitError(split)

    if seated:

        return seated

    return agent


class OwnershipSplitError(RuntimeError):

    """The BEFORE ownership snapshot is corrupt; refuse, never heal.


    Raised by `_seat_agent` when the active ownership state it is asked to

    preserve is itself invalid: a claimed active ticket whose BOARD owner

    disagrees with STATE.agent, or an INVALID (half owner/claim_time pair or

    non-UTC stamp) claim. Only explicit handover, explicit claim/adoption or

    canonical reconcile/repair may change execution authority through that

    state -- an unrelated future-work mutation must REFUSE with zero

    STATE/BOARD/LOG mutation instead of silently "repairing" the split.

    """


def goal_blocked_now(board_text: str, agent: str | None = None) -> list[str]:

    """The goal-scope blockers that ACTUALLY stop the loop right now.


    Empty means the loop is not goal-blocked, whatever a stale STATE says. The

    condition is deliberately conjunctive: a declared goal blocker AND nothing

    active AND nothing workable. A goal blocker beside a workable ticket is a

    real obstacle to ONE line of work, not a reason to stop the project --

    treating the two as the same thing is what parked the FastPrompter loop

    with independent work still on the board.

    """

    from .board import goal_blocked_tickets, workable_tickets


    tickets = parse_board(board_text)["tickets"]

    if any(ticket.get("section") == "## DOING" for ticket in tickets.values()):

        return []

    if workable_tickets(tickets, agent=agent):

        return []

    return goal_blocked_tickets(tickets)


def _recompute_free_slot_route(

    state_text: str, board_text: str, before: dict, agent: str | None = None,

    *, root: Path | str | None = None

) -> str:

    """Re-derive the persisted `next_action` when Work is added to a FREE slot.


    CORE-003 / SRC-026:R003, reproduced live at E-5975: `audit/16.md` was

    ingested, `SRC-026` was captured, `T-1304` was projected onto BOARD ahead

    of everything else -- and the persisted `next_action` still named T-1303,

    because projecting Work never recomputed the route. `status` then reported

    a `next_action` its own `computed_next_action` disagreed with, and a cold

    agent following the file would have executed the wrong ticket.


    Deliberately narrow: only when nothing is active and no WAIT brake is

    persisted. An active transaction owns its own continuation and a WAIT is a

    hard stop; neither may be walked over merely because a ticket was filed.

    The answer itself comes from the shared router, never from a local rule --

    that is the whole point of having ONE Pick Rule.

    """

    # A stale stop reason is cleared whatever the slot state: adding Work is

    # precisely the event that can make a recorded GOAL_BLOCKED false.

    state_text = _settle_stop_reason(state_text, board_text, agent)

    if str(before.get("next_action") or "").startswith("WAIT:"):

        # T-2261: a converge-conformance WAIT is a projection of a route the

        # gate refused; when the gate accepts it now, this boundary is the one

        # place that can replace the stale stop.

        if root is not None:

            from .router import converge_wait_replacement

            replacement = converge_wait_replacement(root, before.get("next_action"))

            if replacement:

                return patch_state(state_text, {"next_action": replacement})

        return state_text

    if before.get("task") not in (None, "", "none"):

        return state_text

    if any(t.get("section") == "## DOING" for t in parse_board(board_text)["tickets"].values()):

        return state_text

    from .router import route_next


    routed = route_next(state_text, board_text, current_agent=agent)

    if routed.get("ok") and routed.get("action"):

        return patch_state(state_text, {"next_action": routed["action"]})

    return state_text


def _settle_stop_reason(state_text: str, board_text: str, agent: str | None = None) -> str:

    """Persist `stop_reason: GOAL_BLOCKED` only while it is TRUE.


    Set AND cleared by the same predicate, at every boundary that can change

    the answer (block, unblock, ticket add, user request, closure). A stop

    reason that outlives its cause is worse than none: the loop reads it as

    permission to stay stopped with workable Work on the board.

    """

    from .state import parse_state as _parse_state


    blocked = goal_blocked_now(board_text, agent)

    current = _parse_state(state_text).get("stop_reason")

    if blocked:

        return patch_state(state_text, {"stop_reason": "GOAL_BLOCKED"})

    if current == "GOAL_BLOCKED":

        return remove_state_fields(state_text, ["stop_reason"])

    return state_text


def _event_line(

    docs: dict,

    log_tail: int | None,

    taxonomy: str,

    ticket: str | None,

    agent: str,

    message: str,

    now: str,

    op_id: str | None = None,

    root: Path | None = None,

    structure: ActiveTicketBlockStructure | None = None,

) -> tuple[int, str]:

    # T-1361 CL-04: the WRITER asks the LOG grammar, which is the one owner of

    # what a LOG event may be. It used to consult the command surface's own

    # narrower set, so `_plan_first_publish_wait` -- which correctly asks for a

    # `WAIT` event, a taxonomy `log.VALID_TAXONOMIES` has always accepted --

    # raised ValueError out of the CLI. `saipen ship` on a first publish died

    # with rc=1 and no JSON at all, and TEN release-executor checks reported a

    # parse error with an empty detail. Two sets for one fact, and the narrower

    # copy silently killed a whole verb.

    if taxonomy not in VALID_TAXONOMIES:

        raise ValueError(f"taxonomy {taxonomy!r} outside {sorted(VALID_TAXONOMIES)}")

    # T-1326 P0: the project root comes from the CALLER or from the checkpoint

    # itself -- never from a silent raw fallback. A producer that could not name

    # its project could not preserve an oversized event, and the capped builder

    # would raise LOG_EVENT_OVERSIZE on the very DEC a recovery verb exists to

    # write.

    canonical_root = root if root is not None else docs.get("_root")

    if canonical_root is None:

        raise ValueError(

            "LOG event has no canonical project root -- lossless externalization "

            "is a property of the checkpoint, not an optional caller convention"

        )

    # CORE-003: the persistence boundary is the ONE invariant, not an opt-in

    # caller convention. Redaction and the byte cap live in the shared bounded

    # producer, so no caller can forget to scrub a credential before canonical

    # LOG bytes / journal staging are built.

    event, line, targets = prepare_bounded_event(

        canonical_root,

        log_tail,

        taxonomy,

        message,

        ticket=ticket,

        agent=agent,

        now=now,

        op_id=op_id,

        structure=structure,

    )

    if targets:

        docs.setdefault("_log_detail_targets", []).extend(targets)

    return event, line


def _producer_event(

    docs: dict,

    log_tail: int | None,

    taxonomy: str,

    message: str,

    *,

    ticket: str | None,

    agent: str | None,

    now: str,

    op_id: str | None = None,

) -> tuple[int, str]:

    """T-1326 P0: the ONLY bounded producer entry for ancillary LOG events.


    Any canonical writer whose message is NOT a literal -- a release note, a

    remote endpoint, a caller-supplied RUN/WAIT payload -- reaches LOG through

    this shared helper, so variable-length event construction is never an

    accidental caller opt-in and an oversized event externalizes losslessly

    into the same journaled commit instead of refusing the verb.

    """

    return _event_line(docs, log_tail, taxonomy, ticket, agent or "", message, now, op_id)


def _log_targets(docs: dict, new_log: str) -> list:

    """The canonical LOG target set: externalized detail artifacts, then LOG.md.


    T-1326 P0: an oversized event's detail artifacts join the SAME journaled

    commit as LOG/STATE/BOARD. Building that set HERE -- instead of at each of

    the ~30 canonical mutation call sites -- is what makes the guarantee

    structural: no plan can commit a compact `detail_ref` that names bytes the

    transaction never wrote, and a new LOG producer cannot forget the rule.

    """

    return [

        *docs.get("_log_detail_targets", []),

        _target(docs["log"], ".saipen/LOG.md", "log", new_log),

    ]


def _regression_gate(docs: dict, ticket_id: str) -> str | None:

    """Why this ticket's regression pair is inadmissible, or None (CORE-001).


    Returns None -- silently, for every ticket -- unless the BOARD declares

    `regression: required`. That declaration is the machine-owned switch: the

    gate never guesses from a description whether something is a bug fix,

    because a gate that reads prose is the failure this rule exists to close.


    When the switch is on, the pair is decided by the same

    `oracle.regression_pair_verdict` arithmetic the module owns, over the

    anchored `REGRESSION-EVIDENCE` records of the CURRENT VERIFY cycle. Before

    this existed the rule was documentation plus a helper with no production

    caller, so a weakened oracle passed both canonical gates.

    """

    from .board import parse_board, regression_required

    from .log import regression_evidence


    try:

        tickets = parse_board(docs["board"].text_norm)["tickets"]

    except (KeyError, AttributeError, ValueError):

        return None

    ticket = tickets.get(ticket_id)

    if ticket is None or not regression_required(ticket):

        return None

    ok, reason = regression_evidence(ticket_id, docs["_history"].events)

    if ok:

        if ticket.get("fields", {}).get("regression_evidence") == "executed":

            from .regression_execution import evidence_gate


            from .state import parse_state


            error = evidence_gate(docs["_root"], ticket_id, docs,

                                  parse_state(docs["state"].text_norm))

            if error:

                return error

        return None

    return (

        f"ticket {ticket_id} declares `regression: required`, so a green run is "

        f"not enough -- the SAME verifier must be red against the pre-fix "

        f"subject and green against the post-fix one ({reason})"

    )


def _acceptance_gate(docs: dict, ticket_id: str) -> str | None:

    """Use the same declared-outcome admission at REVIEW and atomic finish."""

    from .acceptance_contract import gate


    ticket = parse_board(docs["board"].text_norm)["tickets"].get(ticket_id, {})

    try:

        dependencies = gate(docs["_root"], ticket_id,

                            ticket.get("fields", {}).get("verify", ""), docs["_history"].events)

    except (ValueError, OSError, TypeError, KeyError) as exc:

        return str(exc)

    docs.setdefault("_authority_preconditions", {}).update(dependencies)

    return None


def _refuse(code: str, detail: str = "", **extra) -> Result:

    return Result(ok=False, code=code, message=detail, data=extra)


def _source_refusal_code(diagnostic: dict, default: str) -> str:

    """The closed operation code for one intake diagnostic (SRC-026:R006).


    Intake names its own findings. An operation answers in the closed

    vocabulary of `errors.CODES`, so a diagnostic passes through here: a code

    that vocabulary holds is kept, and one it does not hold -- a diagnostic

    intake grew after this operation was written -- becomes `default`, the

    fail-closed class of the gate that asked. The original diagnostic always

    travels in the refusal's text, so nothing is hidden by the mapping.

    """

    from .errors import CODES


    code = diagnostic.get("code")

    return code if isinstance(code, str) and code in CODES else default


def _iter_operation_records(root: Path):

    """W2-001: Yield every parseable operation.json from both ops and settled.


    Uses the canonical semantic receipt snapshot from journal.py instead

    of scanning only recovery/ops. This ensures committed receipts that

    have been moved to recovery/settled remain visible.

    """

    from .journal import semantic_receipt_snapshot


    snapshot = semantic_receipt_snapshot(root)

    if snapshot.errors:

        return

    yield from snapshot.records


def _strict_created_at(value: object) -> str:

    """Strict ISO-8601 UTC timestamp (Z or +00:00, utcoffset() == 0), or '' when

    invalid. Delegated to the ONE shared strict-UTC parser (P1#5): a non-zero

    offset stamp is NOT UTC and must refuse, never silently pass."""

    from .board import strict_iso_utc


    return strict_iso_utc(value)


def _convergence_event_number(record: dict) -> int:

    """The monotonic LOG event id a convergence receipt committed under."""

    meta = record.get("receipt_metadata") or {}

    match = re.match(r"E-(\d+)", str(meta.get("event_id") or ""))

    return int(match.group(1)) if match else -1


def _latest_convergence_stage(root: Path, stage: str) -> dict | None:

    """The latest COMMITTED convergence_stage receipt for one stage, ordered

    by the monotonic LOG event (same-second receipts must still order)."""

    out = None

    for record in _iter_operation_records(root):

        meta = record.get("receipt_metadata") or {}

        if record.get("operation") != "convergence_stage":

            continue

        if record.get("status") != "COMMITTED":

            continue

        if not _strict_created_at(record.get("created_at")):

            continue

        if meta.get("stage") != stage:

            continue

        if _convergence_event_number(record) < 0:

            continue

        if out is None or _convergence_event_number(record) > _convergence_event_number(out):

            out = record

    return out


# --------------------------------------------------------------------------- claim


#: The host session identity the adapter exports before it runs the tool that

#: carries this command (T-1384). Plain environment, exactly like the PATH the

#: same adapter prepends -- this is a WITNESS of which process is acting, never

#: a credential and never an actor.

HOST_SESSION_ENV = "SAIPEN_HOST_SESSION"


def host_session_binding(root: Path) -> str | None:

    """This process's claim binding for `root`, or None when unprovable."""

    from .board import claim_session_digest

    from .paths import project_lineage_identity


    return claim_session_digest(project_lineage_identity(root), os.environ.get(HOST_SESSION_ENV))


def _claim_fields_in_place(

    board_text: str,

    ticket_id: str,

    fields: dict[str, str],

    *,

    enforce_cap: bool = True,

    session_binding: str | None = None,

    run_witnesses: dict[str, str] | None = None,

) -> str:

    """Surgically set/overwrite owner/claim_time on the EXISTING DOING ticket

    line in place -- no second ticket, no duplicated fields (P0#2 adoption).


    Uses board.set_ticket_field, which replaces an existing field value rather

    than appending a duplicate and refuses (via _reject_duplicate_fields) a

    malformed line that already repeats the field. Every other field on the

    line is preserved byte-for-byte.


    Every caller of this function is a seat being taken or refreshed BY THIS

    PROCESS now, which is exactly when the session binding is knowable, so

    T-1384 writes it here rather than at four call sites that would drift.

    A process that cannot prove its session REMOVES the field instead of

    leaving it: a claim carrying some other window's binding would lock its

    own owner out of the Work it just claimed.

    """

    parsed = parse_board(board_text)

    ticket = parsed["tickets"].get(ticket_id)

    if ticket is None or ticket.get("section") != "## DOING":

        raise ValueError(f"{ticket_id} is not a ## DOING ticket")

    raw = ticket["raw"]

    new = raw

    if run_witnesses is None and session_binding != ticket["fields"].get("claim_session"):

        run_witnesses = {}

    if session_binding:

        new = set_ticket_field(new, "claim_session", session_binding, enforce_cap=enforce_cap)

    else:

        new = remove_ticket_field(new, "claim_session")

    if run_witnesses is not None:

        from .watchdog import CLAIM_WITNESSES


        for key in CLAIM_WITNESSES:

            new = remove_ticket_field(new, key)

        for key, value in run_witnesses.items():

            new = set_ticket_field(new, key, value, enforce_cap=enforce_cap)

    for key, value in fields.items():

        new = set_ticket_field(new, key, value, enforce_cap=enforce_cap)

    if enforce_cap:

        assert_live_record(new)

    lines = board_text.splitlines(keepends=True)

    idx = ticket["line_no"] - 1

    suffix = "\n" if lines[idx].endswith("\n") else ""

    lines[idx] = new + suffix

    return "".join(lines)


def _ticket_fields_in_place(

    board_text: str,

    ticket_id: str,

    fields: dict[str, str],

    remove: tuple[str, ...] = (),

    *,

    enforce_cap: bool = True,

) -> str:

    """Set/remove fields on one existing ticket without changing its section."""

    parsed = parse_board(board_text)

    ticket = parsed["tickets"].get(ticket_id)

    if ticket is None:

        raise ValueError(f"{ticket_id} is not on the board")

    raw = ticket["raw"]

    new = raw

    for key in remove:

        new = remove_ticket_field(new, key)

    for key, value in fields.items():

        new = set_ticket_field(new, key, value, enforce_cap=enforce_cap)

    if enforce_cap:

        assert_live_record(new)

    lines = board_text.splitlines(keepends=True)

    idx = ticket["line_no"] - 1

    suffix = "\n" if lines[idx].endswith("\n") else ""

    lines[idx] = new + suffix

    return "".join(lines)


def _project_board_mutation(

    root: Path,

    board_text: str,

    propose,

    ticket_ids: list[str],

    *,

    op_id: str,

    event_id: str | None,

    reason: str,

) -> CompactionResult:

    """The ONE shared BOARD mutation projector (T-1326 TARGET B).


    Phase 1 compacts any row that was ALREADY oversized, so the caller's

    `propose` step operates on a legal projection. Phase 2 runs the requested

    semantic mutation with the size cap lifted. Phase 3 externalizes any row

    the mutation left oversized, transactionally, in the SAME journaled plan --

    so a normal row that crosses the cap BECAUSE of the requested verify,

    blocker or closure payload completes canonically instead of dying in a

    `BOARD_RECORD_OVERSIZE` dead-end that `ticket compact` cannot repair.


    Raises ValueError (never a partial write: this is PLAN-time only).

    """

    compacted = prepare_existing(

        root, board_text, ticket_ids, op_id=op_id, event_id=event_id, reason=reason

    )

    proposed = propose(compacted.board_text)

    grown = prepare_expanded(

        root, proposed, ticket_ids, op_id=op_id, event_id=event_id, reason=reason

    )

    return CompactionResult(

        grown.board_text,

        (*compacted.targets, *grown.targets),

        grown.detail_ref or compacted.detail_ref,

        grown.original_hash or compacted.original_hash,

        tuple(dict.fromkeys((*compacted.compacted_tickets, *grown.compacted_tickets))),

    )


def _active_claim_refusal(

    state: dict,

    board_text: str,

    agent: str,

    ticket_id: str | None = None,

    now: datetime.datetime | _operation_clock | None = None,

) -> Result | None:

    """The SELF-ownership gate every ACTIVE-ticket mutation must pass

    (second-wave P0). Returns a refusal Result (zero canonical writes) or None.


    ONE shared authority (CORE-001/002): this gate CONSUMES

    `ownership.classify_active_ownership` -- the same structured classifier

    the router, the fast gate and the canonical validator consume -- instead

    of reconstructing the active-seat answer from `claim_status` locally.

    Persisted STATE.agent is HISTORICAL last-writer evidence -- the acting

    identity is the SESSION agent the CLI threaded down. A session B that

    mutates a project A is actively claiming would overwrite STATE.agent=B

    while BOARD keeps A's live claim, which is exactly the binding-mismatch

    impersonation this closes. Mapping (from the shared classifier):

      * SELF (or NO_ACTIVE, unbound) -> mutation allowed;

      * FOREIGN_LIVE claim -> TICKET_NOT_WORKABLE refusal, zero writes;

      * INVALID claim -> VALIDATION_FAILED refusal for repair;

      * UNCLAIMED / FOREIGN_STALE -> TICKET_NOT_WORKABLE: explicit

        `claim T-###` (adoption/takeover) must come first.

    """

    active = state.get("task")

    if not active or active == "none":

        return None

    tickets = parse_board(board_text)["tickets"]

    ticket = tickets.get(active)

    if ticket is None or ticket.get("section") != "## DOING":

        return None

    own = ownership.classify_active_ownership(state, tickets, agent, now=_clock_instant(now))

    if not own.has_active or own.active_ticket != active:

        return None

    if own.status in ("SELF", ownership.NO_ACTIVE):

        return None

    owner = ticket["fields"].get("owner", "")

    if own.status == ownership.FOREIGN_LIVE:

        return _refuse(

            "TICKET_NOT_WORKABLE",

            f"{active} is actively claimed by another agent ({owner}); a live "

            f"foreign claim cannot be mutated by session {agent}",

            ticket=active,

        )

    if own.status == ownership.INVALID:

        return _refuse(

            "VALIDATION_FAILED",

            f"{active} carries an INVALID claim (half owner/claim_time pair "

            f"or non-UTC stamp); repair before mutating",

            ticket=active,

        )

    return _refuse(

        "TICKET_NOT_WORKABLE",

        f"{active} is unclaimed or carries a stale claim (owner {owner or 'none'!r}); "

        f"explicit 'claim {active}' adoption is required before any "

        f"active-ticket mutation by session {agent}",

        ticket=active,

    )


def _refresh_active_claim(

    board_text: str,

    state: dict,

    agent: str,

    utc: str,

    now: datetime.datetime | None = None,

    root: Path | None = None,

) -> tuple[str | None, str | None]:

    """If the active ticket is this agent's own SELF claim, advance its

    claim_time in place on BOARD. Returns (new_board_text | None, ticket_id).


    Used by checkpoint/transition so an actively worked ticket never becomes

    legally stale while its owner checkpoints/transitions (CORE Р вЂ™Р’В§ 1.4). A

    foreign/unclaimed/non-owned DOING is NOT touched -- adoption is a separate

    `claim T` action, not a side effect of unrelated mutations.


    ONE shared authority (CORE-001): only `SELF` may refresh the active lease.

    UNCLAIMED, FOREIGN_STALE, FOREIGN_LIVE and INVALID all refresh nothing, and

    the answer comes from `ownership.classify_active_ownership` rather than a

    local `claim_status` read. `now` is the frozen OPERATION instant, so the

    classification and the `utc` stamp written below are two views of one

    instant -- the refresh never makes a second, later clock read of its own.

    """

    if state.get("phase") not in phases.TICKET_BEARING_PHASES:

        return None, None

    active = state.get("task")

    if not active or active == "none":

        return None, None

    tickets = parse_board(board_text)["tickets"]

    ticket = tickets.get(active)

    if ticket is None or ticket.get("section") != "## DOING":

        return None, None

    own = ownership.classify_active_ownership(state, tickets, agent, now=now)

    if own.status != ownership.SELF:

        return None, None

    return (

        _claim_fields_in_place(

            board_text,

            active,

            {"claim_time": utc},

            session_binding=host_session_binding(root) if root is not None else None,

        ),

        active,

    )


def _audit_route_basis(

    root: Path, tickets: dict, agent: str, now: datetime.datetime, ticket_id: str

) -> str | None:

    """The route that continues with `ticket_id` ahead of the Pick Rule, or None.


    T-1757: the router owns continuation, and its audit-inbox route names Work

    ahead of the BOARD order (SOURCE-AUDIT-INBOX-01). The claim asked only

    `pick_next_work`, so the router's own `PHASE SCOUT <T>` could be followed

    only with `--explicit`, which wrote a DEC saying the Pick Rule was stepped

    over when nothing was. This asks the router's own seam and decision.

    """

    try:

        from .audit_route import audit_route_owns

        from .router import audit_inbox_projection


        projection = audit_inbox_projection(root)

        owns = audit_route_owns(projection, tickets, agent=agent, now=now)

    except Exception:

        return None

    if owns and isinstance(projection, dict) and projection.get("work") == ticket_id:

        return "audit route (SOURCE-AUDIT-INBOX-01)"

    return None


def _plan_claim(

    root: Path,

    ticket_id: str,

    agent: str,

    now: str,

    utc: str,

    instant: datetime.datetime | None = None,

    explicit: bool = False,

    basis: str | None = None,

) -> OperationPlan | Result:

    op_id = "claim-" + uuid4_hex()

    # ONE frozen operation instant: classify and stamp from the same clock.

    if instant is None:

        instant = datetime.datetime.now(datetime.timezone.utc)

    docs, state, board, log_tail = _read(root)

    if board["errors"]:

        return _refuse(

            "VALIDATION_FAILED",

            "BOARD parse error(s): " + "; ".join(board["errors"][:3]),

            ticket=ticket_id,

        )

    tickets = board["tickets"]

    if ticket_id not in tickets:

        return _refuse("TICKET_NOT_FOUND", f"{ticket_id} not on the board", ticket=ticket_id)

    ticket = tickets[ticket_id]

    from .retirement import non_work_event


    if non_work_event(ticket_id, docs["_history"].events):

        return _refuse(

            "TICKET_NOT_WORKABLE",

            f"{ticket_id} is INVALID_INVOCATION; "

            "use canonical retirement, never an accept-empty lifecycle",

            ticket=ticket_id,

        )

    from . import watchdog


    if watchdog.carrier_present() and watchdog.current_carrier(root) is None:

        return _refuse("FENCED_LEASE_GENERATION", "current healthy same-project lease required")

    witnesses = watchdog.claim_witnesses(root)

    continued = watchdog.can_continue_claim(root, ticket)

    # T-1326: readable legacy rows may be oversized.  Compact the historical

    # projection before any normal claim mutation; the detail targets join the

    # same OperationPlan below, so no orphan reference can be accepted.

    try:

        compacted = prepare_existing(

            root,

            docs["board"].text_norm,

            [ticket_id],

            op_id=op_id,

            event_id=None,

            reason="existing oversized BOARD record requires canonical claim update",

        )

    except ValueError as exc:

        return _refuse("VALIDATION_FAILED", str(exc), ticket=ticket_id)

    board_text = compacted.board_text

    compaction_targets = list(compacted.targets)

    if ticket_has_blocker(ticket):

        return _refuse(

            "TICKET_NOT_WORKABLE",

            f"{ticket_id} carries a blocker; explicit priority override does "

            "not override authorization",

            ticket=ticket_id,

        )

    section = ticket["section"]

    # Ticket-local claim primitive (CORE-001 REVIEW repair, TARGET 5): a claim

    # on a NOT-YET-ACTIVE TODO ticket evaluates one ticket's lease directly --

    # this is adoption INTO the seat, not authorization of an active mutation,

    # so `claim_status` stays legal here. For the DOING branch below the

    # classification is the ACTIVE-EXECUTION decision and goes through the

    # shared authority `ownership.classify_active_ownership` at the ONE frozen

    # operation instant -- never a local `claim_status` read (the boundary

    # documented in `operations._seat_agent`: ACTIVE_EXECUTION_AUTHORITY ->

    # shared classifier; TICKET_LOCAL_CLAIM_PRIMITIVE -> claim_status).

    cs = (

        ownership.classify_active_ownership(state, tickets, agent, now=instant, root=root).status

        if section == "## DOING"

        else claim_status(ticket, agent, None)

    )


    if section == "## DOING":

        # Only this journaled claim operation may transfer a predecessor's

        # LIVE binding. The shared seat/admission checks remain strict until

        # the successor's claim has actually committed. A lapsed claim keeps

        # the ordinary takeover route, whichever run or window stamped it.

        from .board import session_locked_out


        if (

            watchdog.carrier_present()

            and not continued

            and session_locked_out(ticket, root, instant)

        ):

            return _refuse(

                "TICKET_NOT_WORKABLE", "no proven same-run fenced predecessor", ticket=ticket_id

            )

        if continued:

            cs = "FOREIGN_STALE"

        # In-place adoption / lease refresh -- never a second ticket or

        # duplicated fields (P0#2 / CORE Р вЂ™Р’В§ 1.4 stale/unclaimed adoption).

        if cs == ownership.FOREIGN_LIVE:

            return _refuse(

                "TICKET_NOT_WORKABLE",

                f"{ticket_id} is actively claimed by another agent "

                f"({ticket['fields'].get('owner', '')}); a live "

                f"foreign claim cannot be taken over. An operator-ordered "

                f"switch is a handoff the owner or an operator receipt grants",

                ticket=ticket_id,

                canonical_next_command=(

                    f"saipen handoff {ticket_id} --to {agent} --authority <SRC-###>"

                ),

            )

        if cs == "INVALID":

            return _refuse(

                "VALIDATION_FAILED",

                f"{ticket_id} carries an INVALID claim (half "

                f"owner/claim_time pair or non-UTC stamp); repair "

                f"before claiming",

                ticket=ticket_id,

            )

        if cs == "SELF":

            # BOARD-only lease refresh: advance claim_time in place. No LOG, no

            # STATE change -- the owner and binding are unchanged.

            new_board = _claim_fields_in_place(

                board_text,

                ticket_id,

                {"claim_time": utc},

                session_binding=host_session_binding(root),

                run_witnesses=witnesses,

            )

            errors = validate_texts(

                docs["state"].text_norm,

                new_board,

                docs["log"].text_norm,

                current_agent=agent,

                sealed_events=docs["_history"],

            )

            if errors:

                return _refuse(

                    "VALIDATION_FAILED",

                    "proposed state fails fast validation: " + "; ".join(errors[:5]),

                )

            targets = [

                *compaction_targets,

                _target(docs["board"], ".saipen/BOARD.md", "board", new_board),

            ]

            return build_plan(

                "claim",

                agent,

                _identity(root),

                {

                    "operation": "claim",

                    "ticket": ticket_id,

                    "agent": agent,

                    "explicit": explicit,

                    "refresh": True,

                },

                _docs_preconditions(docs, "state", "board", "log"),

                targets,

                {

                    "ok": True,

                    "code": "CLAIMED",

                    "ticket": ticket_id,

                    "refresh": True,

                    "detail": "lease refreshed (claim_time advanced)",

                },

                op_id=op_id,

            )

        # UNCLAIMED or FOREIGN_STALE -> adopt / take over in place.

        # FOREIGN_STALE is a TAKEOVER of another agent's lapsed claim, so the

        # DEC payload must record who it was taken from and the staleness that

        # authorized the takeover (hostile-regression, P1#8) -- an ordinary

        # UNCLAIMED adoption records only the new owner. Splitting the payload

        # keeps the ledger's takeover audit distinct from fresh adoption.

        # Attempt/claim interaction (T-1148): adopting or taking over Work

        # while an attempt episode is still open would leave the episode's

        # STATE pointer attached to a ticket changing hands -- torn state.

        # The successor closes the predecessor's dangling attempt FIRST

        # (interrupted / unknown), then claims. The owner's own SELF lease

        # refresh stays legal mid-episode.

        if cs != "SELF" and state.get("attempt"):

            return _refuse(

                "VALIDATION_FAILED",

                f"attempt {state.get('attempt')} is still open on this "

                "Work -- close it (result interrupted, stop unknown after a "

                "crashed predecessor) before claiming",

                ticket=ticket_id,

            )

        if continued:

            _msg = (

                f"claimed via SAIOPS -- continued fenced generation "

                f"{ticket['fields']['claim_generation']} -> "

                f"{witnesses['claim_generation']} in run {witnesses['claim_run']}; "

                f"owner {agent}"

            )

        elif cs == "FOREIGN_STALE":

            _old_owner = (ticket["fields"].get("owner") or "").strip()

            _prior_claim = (ticket["fields"].get("claim_time") or "").strip()

            _msg = (

                f"claimed via SAIOPS -- took over STALE claim from "

                f"{_old_owner} (prior claim_time {_prior_claim}); owner "

                f"{agent}"

            )

        else:

            _msg = f"claimed via SAIOPS -- owner {agent}"

        _msg = _actor_provenance(state, agent, _msg)

        event, line = _event_line(docs, log_tail, "DEC", ticket_id, agent, _msg, now, op_id)

        new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"

        new_board = _claim_fields_in_place(

            board_text,

            ticket_id,

            {"owner": agent, "claim_time": utc},

            session_binding=host_session_binding(root),

            run_witnesses=witnesses,

        )

        resume_in_place = (

            state.get("task") == ticket_id and state.get("phase") in phases.TICKET_BEARING_PHASES

        )

        owned = {

            "task": ticket_id,

            "last_event": event,

            "updated": utc,

            "agent": agent,

        }

        if not resume_in_place:

            owned.update(

                {

                    "phase": "SCOUT",

                    "next_action": f"PHASE SCOUT {ticket_id}",

                    "transition_from": state.get("phase") or "DONE",

                }

            )

        new_state = patch_state(docs["state"].text_norm, owned)

        errors = validate_texts(

            new_state, new_board, new_log, current_agent=agent, sealed_events=docs["_history"]

        )

        if errors:

            return _refuse(

                "VALIDATION_FAILED",

                "proposed state fails fast validation: " + "; ".join(errors[:5]),

            )

        targets = [

            *_log_targets(docs, new_log),

            *compaction_targets,

            _target(docs["board"], ".saipen/BOARD.md", "board", new_board),

            _target(docs["state"], ".saipen/STATE.md", "state", new_state),

        ]

        return build_plan(

            "claim",

            agent,

            _identity(root),

            {

                "operation": "claim",

                "ticket": ticket_id,

                "agent": agent,

                "explicit": explicit,

                "adopt": True,

                "continued_generation": continued,

            },

            _docs_preconditions(docs, "state", "board", "log"),

            targets,

            {

                "ok": True,

                "code": "CLAIMED",

                "ticket": ticket_id,

                "event_id": f"E-{event}",

                "phase": state.get("phase") if resume_in_place else "SCOUT",

                "next_action": (

                    state.get("next_action") if resume_in_place else f"PHASE SCOUT {ticket_id}"

                ),

                "adopted": True,

                "continued_generation": continued,

                "resumed_in_place": resume_in_place,

            },

            op_id=op_id,

        )


    if section != "## TODO":

        return _refuse("TICKET_NOT_WORKABLE", f"{ticket_id} is under {section}", ticket=ticket_id)

    if ticket["checkbox"] not in (" ", ""):

        return _refuse(

            "TICKET_NOT_WORKABLE",

            f"{ticket_id} is [{ticket['checkbox']}] but sits under "

            f"## TODO -- checkbox/section disagreement is malformed "

            f"input and cannot be claimed",

            ticket=ticket_id,

        )

    # A claim (owner/claim_time) on a TODO is INACTIVE history: CORE's claim

    # truth lives in DOING, so a stale pair left by a block/unblock cycle must

    # not make the ticket non-workable (hostile-regression, P1#5). A half/bad

    # (INVALID) pair still fails closed -- only a syntactically VALID foreign

    # claim is treated as inactive outside DOING.

    if cs == "INVALID":

        return _refuse(

            "VALIDATION_FAILED",

            f"{ticket_id} carries an INVALID claim (half owner/claim_time pair or non-UTC stamp)",

            ticket=ticket_id,

        )

    # Attempt/claim interaction (T-1148): a fresh claim while an episode is

    # open would orphan that episode's pointer on a ticket it does not name.

    if state.get("attempt"):

        return _refuse(

            "VALIDATION_FAILED",

            f"attempt {state.get('attempt')} is still open -- close it "

            "before claiming different Work",

            ticket=ticket_id,

        )

    for need in ticket["needs"]:

        if need not in tickets or tickets[need]["section"] != "## DONE":

            return _refuse("TICKET_NOT_WORKABLE", f"unmet needs: {need}", ticket=ticket_id)

    doing = [t for t in tickets.values() if t["section"] == "## DOING"]

    if doing:

        return _refuse("ALREADY_CLAIMED", f"DOING holds {doing[0]['id']}", ticket=ticket_id)

    _valve_wait = _tripped_consumer_valve_wait(root, state, str(state.get("next_action") or ""))

    if _valve_wait is not None:

        return _refuse(

            "WAIT_BLOCKED",

            f"safety valve is exhausted ({_valve_wait[:80]}); renew via operator cc before claiming",

            ticket=ticket_id,

        )


    reserved_child = reserved_continuation_child(tickets, agent=agent, now=instant)

    if reserved_child is not None and reserved_child["id"] != ticket_id:

        return _refuse(

            "CONTINUATION_RESERVED",

            f"{reserved_child['id']} owns the free seat until its blocked parent "

            "can resume; an explicit claim cannot bypass this dependency handoff",

            ticket=ticket_id,

            blocked_on=reserved_child["id"],

        )


    # The Pick Rule's own answer, computed whether or not it is being overridden:

    # a refusal needs it to name the ticket that wins, and an override needs it

    # to name the ticket it stepped over (T-1275). CORE.md PICK-01 already

    # allows the override and bounds it -- "explicit override cannot bypass

    # eligibility or authorization" -- which is why every gate above this point

    # runs first and refuses with the flag present.

    top_workable, _pick_reason = pick_next_work(tickets, agent=agent, now=instant)

    # T-1757: a claim of the Work the router or START prescribes is not an

    # override: START names the request it was handed (`basis`), the router's

    # audit route is asked here.

    if basis is None and top_workable != ticket_id:

        basis = _audit_route_basis(root, tickets, agent, instant, ticket_id)

    if not explicit and basis is None:

        if top_workable is None or top_workable != ticket_id:

            return _refuse(

                "NOT_TOP_WORKABLE",

                f"topmost workable ticket is {top_workable or 'none'}, "

                f"requested {ticket_id}; re-run with --explicit to override the "

                "Pick Rule and record which ticket was stepped over",

                ticket=ticket_id,

                top_workable=top_workable,

            )


    # `--explicit` on a ticket that WAS topmost is a redundant flag, not an

    # override: annotating it would put a false "stepped over" claim in

    # immutable history.

    stepped_over = top_workable if ((explicit or basis) and top_workable != ticket_id) else None

    detail = f"claimed via SAIOPS -- owner {agent}"

    if stepped_over is not None and basis is not None:

        detail += f" -- {basis}, ahead of PICK-01 topmost workable {stepped_over}"

    elif stepped_over is not None:

        detail += f" -- EXPLICIT claim over PICK-01: topmost workable was {stepped_over}"

    event, line = _event_line(docs, log_tail, "DEC", ticket_id, agent, detail, now, op_id)

    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"

    # T-1326 TARGET B for the CLAIM path: claiming APPENDS `owner`/`claim_time`

    # (and the session binding), so a row that was legal can cross the live cap

    # BECAUSE of the claim itself. Asserting the cap on that proposed row made

    # the ticket unclaimable AND unreachable by `ticket compact` (the row was

    # under the cap before the claim, so compact reports ALREADY_APPLIED) -- the

    # exact frozen-seat dead end other lifecycle writers already closed by

    # routing through the ONE shared externalizing projector.

    try:

        projected = _project_board_mutation(

            root,

            docs["board"].text_norm,

            lambda board: _claim_move(

                board,

                ticket_id,

                agent,

                utc,

                session_binding=host_session_binding(root),

                run_witnesses=witnesses,

                enforce_cap=False,

            ),

            [ticket_id],

            op_id=op_id,

            event_id=f"E-{event}",

            reason=("existing/proposed oversized BOARD record requires canonical claim update"),

        )

    except ValueError as exc:

        return _refuse("VALIDATION_FAILED", str(exc), ticket=ticket_id)

    new_board = projected.board_text

    compaction_targets = list(projected.targets)

    owned = {

        "phase": "SCOUT",

        "task": ticket_id,

        "next_action": f"PHASE SCOUT {ticket_id}",

        "transition_from": state.get("phase") or "DONE",

        "last_event": event,

        "updated": utc,

        "agent": agent,

    }

    new_state = patch_state(docs["state"].text_norm, owned)


    errors = validate_texts(

        new_state, new_board, new_log, current_agent=agent, sealed_events=docs["_history"]

    )

    if errors:

        return _refuse(

            "VALIDATION_FAILED", "proposed state fails fast validation: " + "; ".join(errors[:5])

        )


    targets = [

        *_log_targets(docs, new_log),

        *compaction_targets,

        _target(docs["board"], ".saipen/BOARD.md", "board", new_board),

        _target(docs["state"], ".saipen/STATE.md", "state", new_state),

    ]

    return build_plan(

        "claim",

        agent,

        _identity(root),

        {"operation": "claim", "ticket": ticket_id, "agent": agent, "explicit": explicit},

        _docs_preconditions(docs, "state", "board", "log"),

        targets,

        {

            "ok": True,

            "code": "CLAIMED",

            "ticket": ticket_id,

            "event_id": f"E-{event}",

            "phase": "SCOUT",

            "next_action": f"PHASE SCOUT {ticket_id}",

        },

        op_id=op_id,

    )


def _claim_move(

    board_text: str,

    ticket_id: str,

    agent: str,

    utc: str,

    session_binding: str | None = None,

    *,

    enforce_cap: bool = True,

    run_witnesses: dict[str, str] | None = None,

) -> str:

    """Surgical claim move: target ticket TODO -> DOING with [/] owner.


    T-1384: a fresh TODO -> DOING claim is the OTHER place a seat is taken by

    this process, so it binds the host session the same way the in-place

    claim writer does. A TODO line may still carry an old binding from a

    previous DOING episode; it is replaced or removed here for the same

    reason the owner/claim_time pair is -- claim truth lives in DOING, and a

    leftover binding would be a false witness rather than merely stale.

    """

    lines = board_text.splitlines(keepends=True)

    out = []

    ticket_line = None

    doing_idx = None

    for line in lines:

        stripped = line.rstrip("\n")

        if stripped.startswith("- [ ] " + ticket_id + " "):

            ticket_line = stripped

            continue

        if stripped.startswith("## DOING"):

            doing_idx = len(out)

        out.append(line)

    if ticket_line is None or doing_idx is None:

        raise ValueError("cannot locate ticket or DOING section")

    # A claimed-then-blocked/unblocked TODO may still carry a previous

    # owner/claim_time pair (claim truth lives in DOING). Move must STRUCTURALLY

    # REPLACE the existing pair, never append a second one -- a duplicate field

    # is a parse error that rejects the whole board (hostile-regression, P1#5).

    marked = ticket_line.replace("- [ ] ", "- [/] ", 1).rstrip()

    marked = set_ticket_field(marked, "owner", agent, enforce_cap=enforce_cap)

    marked = set_ticket_field(marked, "claim_time", utc, enforce_cap=enforce_cap)

    if session_binding:

        marked = set_ticket_field(marked, "claim_session", session_binding, enforce_cap=enforce_cap)

    else:

        marked = remove_ticket_field(marked, "claim_session")

    from .watchdog import CLAIM_WITNESSES


    for key in CLAIM_WITNESSES:

        marked = remove_ticket_field(marked, key)

    for key, value in (run_witnesses or {}).items():

        marked = set_ticket_field(marked, key, value, enforce_cap=enforce_cap)

    out.insert(doing_idx + 1, marked + "\n")

    return "".join(out)


@_state_guard

def plan_claim(

    project_root: Path | str,

    ticket_id: str,

    agent: str,

    explicit: bool = False,

    basis: str | None = None,

) -> Result:

    # ONE frozen operation instant (CORE-001 REVIEW repair, SRC-026:R001/R002):

    # the ownership classification and the claim_time written to BOARD derive

    # from the same clock -- a second wall-clock read could let the decision

    # flip verdict between classification and write.

    clock = _operation_clock()

    plan = _plan_claim(

        Path(project_root),

        ticket_id,

        agent,

        clock.now,

        clock.utc,

        instant=clock.instant,

        explicit=explicit,

        basis=basis,

    )

    if isinstance(plan, Result):

        return plan

    return _render_plan(plan)


@_state_guard

def apply_claim(

    project_root: Path | str,

    ticket_id: str,

    agent: str,

    explicit: bool = False,

    basis: str | None = None,

) -> Result:

    clock = _operation_clock()

    plan = _plan_claim(

        Path(project_root),

        ticket_id,

        agent,

        clock.now,

        clock.utc,

        instant=clock.instant,

        explicit=explicit,

        basis=basis,

    )

    if isinstance(plan, Result):

        return plan

    return apply_plan(Path(project_root), plan)


# ------------------------------------------------------------ attempt (T-1148)


def _plan_attempt(

    root: Path,

    agent: str,

    action: str,

    result: str | None,

    stop: str | None,

    evidence: list[str] | None,

    unknown: str | None,

    now: str,

    utc: str,

    instant: datetime.datetime | None = None,

) -> OperationPlan | Result | dict:

    """PLAN one Attempt lifecycle step (open|close) over the ACTIVE Work.


    An Attempt is one bounded execution episode of one agent on the claimed

    ticket. The op writes TWO targets in ONE transaction: the machine-owned

    DEC event in LOG.md and the STATE.attempt pointer (set on open, removed

    on close) -- so a crash can never leave Work claiming an episode the LOG

    does not know about, nor an episode the Work disowned.


    ``instant`` is the ONE frozen operation instant: every ownership decision

    in here evaluates against it, never a second wall-clock read.

    """

    from . import attempt as attempt_mod


    op_id = ("attempt-" + action + "-") + uuid4_hex()

    docs, state, board, log_tail = _read(root)

    if action == "open":

        _guard = _active_claim_refusal(state, docs["board"].text_norm, agent, now=instant)

        if _guard is not None:

            return _guard

    else:

        # Closing an episode uses a RELAXED ownership guard: closing a crashed

        # predecessor's dangling attempt is THE recovery step that unblocks

        # adoption (claim refuses while an episode is open), so it must stay

        # reachable for any session when the predecessor's claim is stale or

        # gone. Only a LIVE foreign claim or an INVALID claim still refuses.

        # The decision is classified through the shared ownership authority

        # at the frozen instant -- never a local second classifier.

        _tickets = parse_board(docs["board"].text_norm)["tickets"]

        _task = state.get("task")

        _ticket = _tickets.get(_task) if _task else None

        if _ticket is not None and _ticket.get("section") == "## DOING":

            _cs = ownership.classify_active_ownership(state, _tickets, agent, now=instant).status

            if _cs in (ownership.FOREIGN_LIVE, ownership.INVALID):

                return _refuse(

                    "TICKET_NOT_WORKABLE" if _cs == ownership.FOREIGN_LIVE else "VALIDATION_FAILED",

                    f"{_task} carries a {_cs} claim; that claim's holder closes its own attempt",

                    ticket=_task,

                )


    records, fold_errors = attempt_mod.build_attempts(docs["_history"].events)

    if fold_errors:

        return _refuse(

            "VALIDATION_FAILED",

            "LOG carries malformed attempt history; run tools/validate.py: "

            + "; ".join(fold_errors[:3]),

        )

    open_ids = attempt_mod.active_attempts(records)


    task = state.get("task")


    if action == "open":

        # Replay safety (T-1148): the same session re-running a committed

        # open gets its own live attempt back, never a duplicate episode.

        pointer = state.get("attempt")

        if pointer and pointer in records and records[pointer]["close_event"] is None:

            same_work = records[pointer].get("ticket") == task

            same_seat = (state.get("agent") or "") == agent or records[pointer].get(

                "agent"

            ) == agent

            if same_work and same_seat:

                return {

                    "ok": True,

                    "code": "ATTEMPT_ACTIVE",

                    "idempotent": True,

                    "attempt": pointer,

                    "ticket": task,

                    "detail": f"attempt {pointer} already open for {task}; "

                    "no second episode created",

                }

        if open_ids:

            return _refuse(

                "VALIDATION_FAILED",

                f"attempt {open_ids[0]} is still open -- close it before "

                "opening another; single-writer semantics allow exactly one "

                "active attempt",

            )

        if not task or task == "none":

            return _refuse(

                "ACTIVE_TICKET_MISMATCH",

                "attempt open needs claimed Work -- STATE.task is none",

            )

        tickets = board["tickets"]

        if task not in tickets:

            return _refuse("TICKET_NOT_FOUND", f"{task} is not on the board", ticket=task)

        if tickets[task]["section"] != "## DOING":

            return _refuse(

                "ACTIVE_TICKET_MISMATCH",

                f"{task} is {tickets[task]['section']}, not ## DOING -- "

                "an attempt executes claimed Work",

                ticket=task,

            )


        new_id = attempt_mod.next_attempt_id(docs["_history"].events)

        # CORE-003 (audit ed1f86e8): the `supersedes` predecessor MUST be the

        # previous episode on THIS Work, never the globally latest attempt on

        # any ticket. A closed attempt on T-001 must not become the

        # predecessor of the first attempt on T-002 -- that would cross-link

        # unrelated tickets and corrupt recovery/history lineage while staying

        # validator-green (the old contract checked existence/acyclicity but

        # not predecessor ticket identity).

        same_work = [rec for rec in records.values() if rec.get("ticket") == task]

        latest = max(same_work, key=lambda rec: rec["open_event"], default=None)

        text = f"attempt {new_id} open"

        if latest is not None:

            text += f"; supersedes {latest['id']}"

        # T-1527: an attempt is the unit a benchmark scores, so the executor

        # seat and the host-attested provider/model/effort must be captured

        # WHEN the episode opens, sealed into the LOG event (the same token

        # attempt.parse re-reads) and returned to the caller. A missing or

        # invalid host context is not an error: it is recorded as explicitly

        # unavailable with its reason code, never silently absent.

        from .runtime.provenance import (

            RuntimeProvenanceError,

            capture_runtime_provenance,

            parse_runtime_provenance,

            seal_runtime_provenance,

        )


        try:

            captured = capture_runtime_provenance(agent)

            provenance_token = seal_runtime_provenance(captured)

            # Answer with the ROUND-TRIPPED record, not the captured one: the

            # digest is attached at parse time, so the replayed LOG record and

            # this result must be the same dict rather than two shapes of it.

            provenance = parse_runtime_provenance(provenance_token)

        except RuntimeProvenanceError as exc:

            return _refuse("VALIDATION_FAILED", f"runtime provenance: {exc}")

        text += f"; provenance {provenance_token}"

        event, line = _event_line(docs, log_tail, "DEC", task, agent, text, now, op_id)

        new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"

        owned = {"attempt": new_id, "last_event": event, "updated": utc, "agent": agent}

        new_state = patch_state(docs["state"].text_norm, owned)

        errors = validate_texts(

            new_state,

            docs["board"].text_norm,

            new_log,

            current_agent=agent,

            sealed_events=docs["_history"],

        )

        if errors:

            return _refuse(

                "VALIDATION_FAILED",

                "proposed state fails fast validation: " + "; ".join(errors[:5]),

            )

        targets = [

            *_log_targets(docs, new_log),

            _target(docs["state"], ".saipen/STATE.md", "state", new_state),

        ]

        return build_plan(

            "attempt-open",

            agent,

            _identity(root),

            {

                "operation": "attempt-open",

                "attempt": new_id,

                "ticket": task,

                "agent": agent,

            },

            _docs_preconditions(docs, "state", "log"),

            targets,

            {

                "ok": True,

                "code": "ATTEMPT_OPENED",

                "attempt": new_id,

                "ticket": task,

                "supersedes": latest["id"] if latest is not None else None,

                "event_id": f"E-{event}",

                "runtime_provenance": provenance,

            },

            op_id=op_id,

        )


    # ---- close ----

    pointer = state.get("attempt")

    if not pointer:

        # Replay safety: a committed close re-run finds no pointer. Match the

        # most recently CLOSED attempt against the SAME request and answer

        # idempotent-ok instead of manufacturing a duplicate close event.

        # CORE-005 (audit ed1f86e8): the full close payload must match --

        # result, stop, evidence, unknown, AND close_agent (the actor who

        # actually closed, not the opener). A successor's stale recovery close

        # must be replayable by that same successor. Different evidence/unknown

        # with the same result/stop is NOT an exact replay.

        closed = [

            rec

            for rec in records.values()

            if rec["close_event"] is not None

            and rec.get("result") == result

            and rec.get("stop") == stop

            and rec.get("close_agent") == agent

            and rec.get("evidence") == [e.strip() for e in (evidence or []) if e and e.strip()]

            and rec.get("unknown") == ((unknown or "").strip() or None)

        ]

        if closed:

            latest_closed = max(closed, key=lambda rec: rec["close_event"])

            return {

                "ok": True,

                "code": "ATTEMPT_CLOSED",

                "idempotent": True,

                "attempt": latest_closed["id"],

                "result": result,

                "stop": stop,

                "detail": f"attempt {latest_closed['id']} already closed with "

                "this exact verdict; no duplicate close event written",

            }

        return _refuse(

            "VALIDATION_FAILED",

            "no active attempt to close -- STATE carries no attempt pointer",

        )

    if pointer not in records:

        return _refuse(

            "VALIDATION_FAILED",

            f"STATE.attempt {pointer} has no open event in the LOG -- torn "

            "state; run tools/validate.py",

        )

    rec = records[pointer]

    if rec["close_event"] is not None:

        return _refuse(

            "VALIDATION_FAILED",

            f"attempt {pointer} is already closed (E-{rec['close_event']}) "

            "but the STATE pointer survived -- torn state; run tools/validate.py",

        )


    # W2-002 (audit ed1f86e8): cross-agent stale-attempt recovery is a

    # DIFFERENT operation from an owner closing its own episode. When this

    # close runs over a FOREIGN_STALE claim (a successor recovering a crashed

    # predecessor's dangling attempt before adopting the Work), the successor

    # may only record the recovery verdict (`result interrupted`, `stop

    # unknown` unless a real attributable interruption reason exists), never

    # fabricate terminal meanings like `candidate/completed_execution` for

    # another agent's episode. The close must also end in a validator-green

    # checkpoint and record the explicit ownership handover, so the next step

    # is the canonical claim/adoption -- never PHASE execution under the

    # predecessor's stale BOARD owner.

    _close_is_recovery = False

    _tickets = parse_board(docs["board"].text_norm)["tickets"]

    _cs = ownership.classify_active_ownership(state, _tickets, agent, now=instant).status

    if _cs in (ownership.FOREIGN_STALE, ownership.UNCLAIMED) and rec.get("agent") != agent:

        _close_is_recovery = True

        if result != "interrupted":

            return _refuse(

                "VALIDATION_FAILED",

                f"attempt {pointer} belongs to {rec.get('agent')} whose "

                f"claim is {_cs}; a successor recovers a stale predecessor "

                "episode as `result interrupted`, never a terminal result "

                f"like {result!r}",

                ticket=task,

            )

        if stop not in ("unknown", "agent-crash"):

            return _refuse(

                "VALIDATION_FAILED",

                f"successor recovery of {pointer} may only stop with "

                "'unknown' (or an attributable interruption reason), not "

                f"{stop!r}",

                ticket=task,

            )

    if result not in attempt_mod.RESULTS:

        return _refuse(

            "VALIDATION_FAILED",

            f"attempt result {result!r} outside the closed vocabulary "

            f"{'|'.join(attempt_mod.RESULTS)}",

        )

    allowed_stops = attempt_mod.RESULT_STOP_MATRIX[result]

    if stop not in attempt_mod.STOP_REASONS:

        return _refuse(

            "VALIDATION_FAILED",

            f"attempt stop reason {stop!r} outside the closed vocabulary "

            f"{'|'.join(attempt_mod.STOP_REASONS)}",

        )

    if stop not in allowed_stops:

        return _refuse(

            "VALIDATION_FAILED",

            f"result {result} cannot pair with stop {stop}; allowed stops "

            f"for that result: {'|'.join(allowed_stops)}",

        )

    evidence = [e.strip() for e in (evidence or []) if e and e.strip()]

    if len(evidence) > attempt_mod.MAX_EVIDENCE_REFS:

        return _refuse(

            "VALIDATION_FAILED",

            f"evidence carries {len(evidence)} refs; bound is {attempt_mod.MAX_EVIDENCE_REFS}",

        )

    event_ids = {ev["event"] for ev in docs["_history"].events}

    for ref in evidence:

        if not re.fullmatch(r"E-\d+", ref):

            return _refuse("VALIDATION_FAILED", f"evidence ref {ref!r} is not an E-### id")

        if int(ref[2:]) not in event_ids:

            return _refuse(

                "VALIDATION_FAILED",

                f"evidence {ref} does not exist in the LOG -- dangling "

                "evidence can never prove anything",

            )

    if unknown is not None:

        unknown = unknown.strip() or None

        if unknown and ("\n" in unknown or len(unknown) > attempt_mod.MAX_UNKNOWN_CHARS):

            return _refuse(

                "VALIDATION_FAILED",

                f"unknown clause must be one line of at most {attempt_mod.MAX_UNKNOWN_CHARS} chars",

            )


    text = f"attempt {pointer} close result {result} stop {stop}"

    if evidence:

        text += " -- evidence " + ",".join(evidence)

    if unknown:

        text += f"; unknown: {unknown}"

    event, line = _event_line(docs, log_tail, "DEC", rec.get("ticket"), agent, text, now, op_id)

    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"

    cleaned = remove_state_fields(docs["state"].text_norm, ("attempt",))

    new_state = patch_state(cleaned, {"last_event": event, "updated": utc, "agent": agent})

    new_board = docs["board"].text_norm

    if _close_is_recovery and task and task in _tickets:

        # Validate the complete proposed checkpoint, including release of the

        # predecessor's claim. Recovery closes an episode, not a new claim.

        tick_raw = _tickets[task]["raw"]

        released = tick_raw

        for field in ("owner", "claim_time", "claim_session", "claim_run", "claim_generation"):

            released = remove_ticket_field(released, field)

        new_board = new_board.replace(tick_raw, released, 1)

    errors = validate_texts(

        new_state,

        new_board,

        new_log,

        current_agent=agent,

        sealed_events=docs["_history"],

    )

    if errors:

        return _refuse(

            "VALIDATION_FAILED",

            "proposed state fails fast validation: " + "; ".join(errors[:5]),

        )

    targets = [

        *_log_targets(docs, new_log),

    ]

    if new_board != docs["board"].text_norm:

        targets.append(_target(docs["board"], ".saipen/BOARD.md", "board", new_board))

    targets.append(_target(docs["state"], ".saipen/STATE.md", "state", new_state))

    return build_plan(

        "attempt-close",

        agent,

        _identity(root),

        {

            "operation": "attempt-close",

            "attempt": pointer,

            "result": result,

            "stop": stop,

            "agent": agent,

        },

        _docs_preconditions(docs, "state", "board", "log"),

        targets,

        {

            "ok": True,

            "code": "ATTEMPT_CLOSED",

            "attempt": pointer,

            "ticket": rec.get("ticket"),

            "result": result,

            "stop": stop,

            "event_id": f"E-{event}",

        },

        op_id=op_id,

    )


@_state_guard

def attempt_lifecycle(

    project_root: Path | str,

    agent: str,

    action: str,

    result: str | None = None,

    stop: str | None = None,

    evidence: list[str] | None = None,

    unknown: str | None = None,

    dry_run: bool = False,

):

    """Public Attempt lifecycle entry (`saipen attempt open|close`)."""

    if action not in ("open", "close"):

        return _refuse("VALIDATION_FAILED", f"attempt action {action!r} outside open|close")

    if action == "close":

        if not result or not stop:

            return _refuse(

                "VALIDATION_FAILED",

                "attempt close needs <RESULT> <STOP> from the closed vocabularies",

            )

    else:

        result = stop = None

    clock = _operation_clock()

    planned = _plan_attempt(

        Path(project_root),

        agent,

        action,

        result,

        stop,

        evidence,

        unknown,

        clock.now,

        clock.utc,

        clock.instant,

    )

    if isinstance(planned, Result):

        return planned

    if isinstance(planned, dict):

        return planned

    if dry_run:

        return _render_plan(planned)

    return apply_plan(Path(project_root), planned)


# ------------------------------------------------------------ transition


def _goal_budget_tripped(root: Path, state: dict, *, waves: int, tickets: int) -> bool:

    """The ONE producer-side budget question (T-2271 F01/F02).


    Counters are TELEMETRY while the valve is off; only the canonical,

    project-aware policy may turn a count into an execution boundary. The

    prospective STATE (including the increment this transition just made) is

    what gets judged, so a custom ceiling below or above the historical 3/20

    is enforced exactly where the operator set it.

    """

    from . import goal_authority


    if state.get("execution_intent") != "goal":

        return False

    return goal_authority.budget_exhausted(

        {**state, "goal_waves": waves, "goal_tickets": tickets}, root

    )


def _trip_checkpoint(

    root: Path,

    docs: dict,

    new_log: str,

    state: dict,

    *,

    waves: int,

    tickets: int,

    event: int,

    agent: str,

    now: str,

    utc: str,

    op_id: str,

) -> tuple[str, dict] | None:

    """Clear a tripped goal budget in ONE operation, or say a human must decide.


    T-1864 (SRC-296). Reaching a cap counts WORK, never authority: the grant

    that authorized the first ticket authorizes the twentieth. Writing

    `WAIT: safety valve ...` there turned a mechanical checkpoint into an

    operator obligation, and the engine then cleared the very same counters by

    itself one command later -- so the human was asked to type a command whose

    only effect was to let the engine do what it already knew how to do.


    The budget itself is NOT removed. It still fires, and the marker below

    still records that it fired; only the question "who has to be awake for

    it" changes. `goal_authority.trip_checkpoint` owns that answer and returns

    None exactly when the budget is the run's ONLY authority -- no persisting

    grant, no protocol home -- because auto-renewing a bounded grant would

    fabricate authority the operator never gave.


    Returns (new_log, owned_updates), or None when the caller must write the

    WAIT. `next_action` is deliberately left alone: the transition that

    tripped the budget is mid-flight, and its own destination is the correct

    route (`PHASE REVIEW T-###`), which is strictly better than a generic

    continue.

    """

    from . import goal_authority


    prospective = {**state, "goal_waves": waves, "goal_tickets": tickets}

    # F01/F02: `None` from the authority owner means EXACTLY "a human must
    # decide", never "the counter said so". A producer that asked its own
    # fixed comparison first turned a switched-off budget into a stale
    # safety-valve WAIT. When the effective policy does not exhaust, there is
    # nothing to record and nothing to ask.

    if not goal_authority.budget_exhausted(prospective, root):

        return new_log, {}

    decision = goal_authority.trip_checkpoint(root, prospective)

    if decision is None:

        return None

    marker_event, marker_line = _producer_event(

        docs,

        event,

        "DEC",

        f"goal checkpoint -- goal_waves {waves}->0, goal_tickets {tickets}->0; "

        f"authority_source {decision['source']}; "

        f"budget reached, continuing under the same grant",

        ticket=None,

        agent=agent,

        now=now,

        op_id=op_id,

    )

    return (

        new_log.rstrip("\n") + "\n" + marker_line + "\n",

        {

            "goal_waves": 0,

            "goal_tickets": 0,

            "last_event": marker_event,

            "updated": utc,

        },

    )


def _plan_transition(

    root: Path,

    destination: str,

    agent: str,

    ticket_id: str | None,

    event_text: str,

    now: str,

    utc: str,

) -> OperationPlan | Result:

    destination = destination.upper()

    op_id = "transition-" + uuid4_hex()

    docs, state, board, log_tail = _read(root)

    # SELF-ownership gate (second-wave P0): a transition writes STATE.agent

    # and may mutate the active ticket, so a session may only run it over a

    # claim that is its own (or over a project with no active claim).

    _guard = _active_claim_refusal(state, docs["board"].text_norm, agent)

    if _guard is not None:

        return _guard

    current = state.get("phase")

    from .retirement import non_work_event


    if destination in phases.TICKET_BEARING_PHASES and non_work_event(

        str(state.get("task") or ""), docs["_history"].events

    ):

        return _refuse(

            "TICKET_NOT_WORKABLE",

            "INVALID_INVOCATION cannot enter an implementation phase; use canonical retirement",

            ticket=state.get("task"),

        )

    if destination not in phases.VALID_TRANSITIONS and destination not in phases.ANY_FROM:

        return _refuse(

            "ILLEGAL_TRANSITION",

            f"{current} -> {destination}: destination outside the phase enum",

            phase=destination,

        )

    if not phases.transition_legal(current, destination):

        # T-1377: a refusal that names the rule and not the move is measured as

        # a loop. `already_done` asked SCOUT -> VERIFY, was told the edge is

        # illegal, and asked BUILD -> REVIEW next; neither answer said which

        # edge leaves the phase the project is actually in.

        legal = phases.VALID_TRANSITIONS.get(current) or []

        # T-1380: the subject is the ACTIVE Work, not the operand or STATE.task.

        # Measured: a project with no Work printed `transition SCOUT none`, the

        # STATE.task literal, and the guard refused that line there. Several

        # DOING rows are a board problem no transition answers.

        doing = [t["id"] for t in board["tickets"].values() if t["section"] == "## DOING"]

        return _refuse(

            "ILLEGAL_TRANSITION",

            f"{current} -> {destination} is not a legal edge"

            + (f"; from {current} the legal edges are {', '.join(legal)}" if legal else ""),

            phase=destination,

            legal_destinations=legal,

            canonical_next_command=(

                phases.forward_route(current, doing[0] if doing else None)

                if len(doing) <= 1

                else None

            ),

        )


    subject = None

    if destination in phases.TICKET_BEARING_PHASES:

        doing = [t for t in board["tickets"].values() if t["section"] == "## DOING"]

        active = doing[0]["id"] if doing else None

        state_task = state.get("task")

        if active is None:

            return _refuse(

                "ACTIVE_TICKET_MISMATCH",

                f"{destination} is ticket-bearing but no ticket is DOING",

                phase=destination,

            )

        if state_task and active != state_task:

            return _refuse(

                "ACTIVE_TICKET_MISMATCH",

                f"STATE.task={state_task} but BOARD.DOING={active}",

                phase=destination,

            )

        if ticket_id is not None and ticket_id != active:

            if ticket_id not in board["tickets"]:

                return _refuse(

                    "TICKET_NOT_FOUND", f"{ticket_id} is not on the board", ticket=ticket_id

                )

            return _refuse(

                "ACTIVE_TICKET_MISMATCH",

                f"requested ticket {ticket_id} != active DOING "

                f"{active}; a ticket-bearing transition binds the "

                "exact active DOING ticket",

                ticket=ticket_id,

            )

        subject = active

        if subject not in board["tickets"]:

            return _refuse(

                "TICKET_NOT_FOUND",

                f"active ticket {subject} missing from the board",

                ticket=subject,

            )


    if subject and destination in {"BUILD", "REVIEW", "SHIP"}:

        from .intake import boundary_gate


        source_boundary = boundary_gate(root, subject, destination)

        if not source_boundary.get("ok"):

            return _refuse(

                _source_refusal_code(source_boundary, "SOURCE_CORRUPTION"),

                f"source reread gate at {destination}: {source_boundary}",

                ticket=subject,

                receipt=source_boundary.get("receipt"),

            )


    if subject and destination == "SHIP":

        from .core_unit import evidence_command, ship_gate


        # T-1344/T-1828: current-cycle executed evidence is mandatory. Legacy

        # projects require the full family here; opted-in projects may use

        # focused evidence locally and require the full family at publication.

        core_unit_problem = ship_gate(root, subject, docs["_history"].events)

        if core_unit_problem is not None:

            return _refuse(

                "INCOMPLETE_TICKET",

                f"-> SHIP: {core_unit_problem}",

                phase=destination,

                ticket=subject,

                canonical_next_command=evidence_command(subject),

            )


    if destination == "REVIEW" and current == "VERIFY":

        from .log import verification_evidence


        # T-1014: reuse the snapshot `_read` already captured -- the VERIFY

        # boundary search sees exactly the evidence this plan was validated

        # against, never a second re-read of the complete history.

        history_events = docs["_history"].events

        ok, reason = verification_evidence(subject, history_events)

        if not ok:

            # T-1377: measured -- a session asked twice and got the same

            # sentence twice. The evidence has an exact shape, so the refusal

            # prints the command that writes it.

            return _refuse(

                "INCOMPLETE_TICKET",

                f"VERIFY -> REVIEW requires explicit verification evidence for ticket {subject} (got: {reason})",  # noqa: E501

                phase=destination,

                ticket=subject,

                canonical_next_command=_verification_command(subject),

            )

        regression_problem = _regression_gate(docs, subject)

        if regression_problem is not None:

            return _refuse(

                "INCOMPLETE_TICKET",

                f"VERIFY -> REVIEW: {regression_problem}",

                phase=destination,

                ticket=subject,

            )


        acceptance_problem = _acceptance_gate(docs, subject)

        if acceptance_problem is not None:

            return _refuse("INCOMPLETE_TICKET", f"VERIFY -> REVIEW: {acceptance_problem}",

                           phase=destination, ticket=subject)


    # Machine-owned marker (hostile-regression): the transition text is ALWAYS

    # `transition to {destination}` -- a caller-supplied reason is appended

    # after ` -- `, never replaces the marker. verification_evidence treats

    # the exact marker as the VERIFY boundary, so a replaced marker would

    # silently erase the ticket's verification cycle.

    marker = f"transition to {destination}"

    event_text = marker if not event_text else f"{marker} -- {event_text}"

    # T-2133 (Campaign VII P0-B, SRC-436 measurement): the BUILD boundary

    # carries the machine-measured tree identity -- appended AFTER any

    # caller-supplied reason, END-anchored, so the corridor's oracle can

    # compare the bytes the ticket started from. A declaration rides the

    # reason and stays a claim; a forged token can never occupy the last

    # position because this append happens after composition.

    if destination == "BUILD":

        from .core_unit import tree_fingerprint

        event_text = f"{event_text} tree-identity:{tree_fingerprint(root)[:16]}"

    event, line = _event_line(

        docs, log_tail, "RUN", subject, agent, event_text, now, op_id, root=root

    )

    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"

    if destination in phases.TICKET_BEARING_PHASES:

        na = f"PHASE {destination} {subject}"

    elif destination == "DONE":

        # T-1669: DONE is terminal lifecycle state, and `PHASE DONE` is NOT a

        # route. What follows DONE is the shared router's answer -- the

        # runnable Work CLEAN may have made available, or the ordinary

        # maintenance continuation -- and it is projected below, over the

        # PROPOSED post-transition bytes, exactly as `_plan_finish_ticket`

        # already does. This provisional value is what the router replaces

        # when it has something more specific to say.

        na = "saipen continue"

    else:

        na = f"PHASE {destination}"

    owned = {

        "phase": destination,

        "next_action": na,

        "transition_from": current,

        "last_event": event,

        "updated": utc,

        "agent": agent,

    }

    # T-1884 (E10/E11): a transition is a lifecycle event, so it must not
    # INHERIT a blocker it did not author. Measured before this rule: a project
    # in SHIP carrying `operator_required (continuation_authority) for
    # REVIEW -> SHIP` transitioned to BUILD successfully and kept the blocker,
    # and a project in BLOCKED that moved to SCOUT kept its blocker too.
    # `binding_brake` reads a non-empty blocker as a hard stop in EVERY phase,
    # so the transition meant to move the project forward left every
    # consequential verb refusing -- the deadlock arrived one step after the
    # agent-written prose instead of at it.
    #
    # The rule reuses the ONE classifier `recover` already trusts
    # (`_state_blocker_repairs`) rather than inventing a second opinion, so a
    # transition and a recovery cannot disagree about which blockers are real:
    #
    #   * leaving BLOCKED clears the phase's own blocker. That field belongs to
    #     the phase being exited; `_state_blocker_repairs` returns nothing for
    #     BLOCKED by design (the blocker is consistent there), so this half is
    #     stated here rather than inferred from it.
    #   * a blocker the classifier proves stale in an ACTIVE phase is cleared,
    #     because no canonical verb authored it and `recover` would clear it
    #     anyway -- making the operator run that command first is the
    #     manual-repair round trip this mission forbids.
    #   * a GENUINE gate refuses an ordinary phase move with its own route. A
    #     phase move must never launder a recognised gate class or a causally
    #     related `## BLOCKED` ticket out of existence; that is precisely the
    #     "erase valid security gates" failure the handoff lists.
    #   * moving INTO BLOCKED is the one exception: that phase IS the field's
    #     home, so the blocker travels with it untouched. Refusing here would
    #     strand a gated project with no canonical way to park.
    _blocker_text = str(state.get("blocker") or "").strip()
    if _blocker_text and _blocker_text.lower() != "none":
        if str(current or "").upper() == "BLOCKED":
            owned["blocker"] = "none"
        elif destination != "BLOCKED":
            from .reconcile import _state_blocker_repairs

            blocker_repairs = _state_blocker_repairs(state, board)
            refusing = [r for r in blocker_repairs if r.get("refuse")]
            if refusing:
                return _refuse(
                    "OPERATOR_DECISION_REQUIRED",
                    f"cannot transition to {destination}: STATE.blocker is a "
                    f"live gate, not a stale field -- {refusing[0]['reason']}",
                    phase=destination,
                    ticket=subject,
                    canonical_next_command=refusing[0].get("canonical_next_command"),
                )
            if blocker_repairs:
                owned["blocker"] = "none"

    # SRC-305 DRIFT-05 / SRC-306 D-05 (T-1880): a hard stop outranks a phase
    # move. This plan used to overwrite a tripped safety-valve `WAIT:` with the
    # destination's route, so `hh` at the ticket cap left `PHASE HUNT` in
    # `next_action` while the valve was still tripped -- the phase shortcut
    # promised continuation the brake would refuse. The transition may change
    # the phase; the operator WAIT it did not earn stays verbatim, the same way
    # the park/handback path above already keeps it.
    _prior_action = str(state.get("next_action") or "")
    if _prior_action.startswith("WAIT:"):
        owned["next_action"] = _prior_action

    if destination == "DONE":

        owned["task"] = "none"

    new_state = patch_state(docs["state"].text_norm, owned)


    # Goal-counter mechanics (NITRO dogfood II, T-590): a VERIFY -> REVIEW

    # transition under execution_intent: goal is the contract point where a

    # ticket has passed VERIFY. The OPERATION owns the bookkeeping -- it

    # bumps goal_tickets, emits DEC: goal_tickets N->N+1, updates last_event,

    # and writes the WAIT when the valve trips. The model no longer has to

    # remember deterministic accounting.

    if destination == "REVIEW" and current == "VERIFY" and state.get("execution_intent") == "goal":

        tickets = int(state.get("goal_tickets") or 0)

        new_tickets = tickets + 1

        dec_event, dec_line = _producer_event(

            docs,

            event,

            "DEC",

            f"goal_tickets {tickets}->{new_tickets}",

            ticket=None,

            agent=agent,

            now=now,

            op_id=op_id,

        )

        new_log = new_log.rstrip("\n") + "\n" + dec_line + "\n"

        cap_reached = _goal_budget_tripped(
            root, state, waves=int(state.get("goal_waves") or 0), tickets=new_tickets
        )

        owned["goal_tickets"] = new_tickets

        owned["last_event"] = dec_event

        if cap_reached:

            cleared = _trip_checkpoint(

                root, docs, new_log, state,

                waves=int(state.get("goal_waves") or 0), tickets=new_tickets,

                event=dec_event, agent=agent, now=now, utc=utc, op_id=op_id,

            )

            if cleared is None:

                owned["next_action"] = (

                    f"WAIT: safety valve reached ({state.get('goal_waves') or 0} "

                    f"waves / {new_tickets} tickets) -- run 'cc' to continue"

                )

            else:

                new_log, extra = cleared

                owned.update(extra)

        new_state = patch_state(docs["state"].text_norm, owned)


    # Goal-wave mechanics (NITRO dogfood II, T-590): a HUNT -> ADD transition

    # under execution_intent: goal is the contract point where a

    # HUNT->ADD cycle completes (MAINTENANCE section 2.4). The operation owns

    # the bump: goal_waves N->N+1 with its DEC line, and the valve WAIT.

    elif destination == "ADD" and current == "HUNT" and state.get("execution_intent") == "goal":

        waves = int(state.get("goal_waves") or 0)

        new_waves = waves + 1

        wave_event, wave_line = _producer_event(

            docs,

            event,

            "DEC",

            f"goal_waves {waves}->{new_waves}",

            ticket=None,

            agent=agent,

            now=now,

            op_id=op_id,

        )

        new_log = new_log.rstrip("\n") + "\n" + wave_line + "\n"

        cap_reached = _goal_budget_tripped(
            root, state, waves=new_waves, tickets=int(state.get("goal_tickets") or 0)
        )

        owned["goal_waves"] = new_waves

        owned["last_event"] = wave_event

        if cap_reached:

            cleared = _trip_checkpoint(

                root, docs, new_log, state,

                waves=new_waves, tickets=int(state.get("goal_tickets") or 0),

                event=wave_event, agent=agent, now=now, utc=utc, op_id=op_id,

            )

            if cleared is None:

                owned["next_action"] = (

                    f"WAIT: safety valve reached ({new_waves} waves / "

                    f"{state.get('goal_tickets') or 0} tickets) -- run 'cc' to "

                    "continue"

                )

            else:

                new_log, extra = cleared

                owned.update(extra)

        new_state = patch_state(docs["state"].text_norm, owned)


    # SELF-owned active ticket: refresh its claim lease in place (CORE Р вЂ™Р’В§ 1.4).

    # Target order LOG -> BOARD -> STATE.

    refreshed_board, _active = _refresh_active_claim(

        docs["board"].text_norm, state, agent, utc, root=root

    )

    new_board = refreshed_board if refreshed_board is not None else docs["board"].text_norm


    # T-1669: terminal DONE projects its continuation from the SAME proposed

    # bytes this operation is about to commit. `_plan_finish_ticket` settles

    # the question exactly this way -- ONE pure `route_next` call over the

    # operation's own state/board snapshot, never a second routing authority

    # and never a fresh filesystem walk. A conformant CLEAN that made Work

    # runnable before it left therefore commits `PHASE SCOUT T-###` instead of

    # a route the validator has to reject as producer drift. The provisional

    # `saipen continue` stands when the router has nothing more specific.

    if destination == "DONE":

        _valve_wait = _tripped_consumer_valve_wait(root, state, str(state.get("next_action") or ""))

        if _valve_wait:

            new_state = patch_state(new_state, {"next_action": _valve_wait})

        else:

            from .router import route_next


            routed = route_next(new_state, new_board, current_agent=agent)

            if routed.get("ok") and routed.get("action") != "saipen continue":

                new_state = patch_state(new_state, {"next_action": routed["action"]})


    errors = validate_texts(

        new_state, new_board, new_log, current_agent=agent, sealed_events=docs["_history"]

    )

    if errors:

        return _refuse(

            "VALIDATION_FAILED", "proposed state fails fast validation: " + "; ".join(errors[:5])

        )


    targets = [

        *_log_targets(docs, new_log),

    ]

    if refreshed_board is not None:

        targets.append(_target(docs["board"], ".saipen/BOARD.md", "board", new_board))

    targets.append(_target(docs["state"], ".saipen/STATE.md", "state", new_state))

    expected = {

        "ok": True,

        "code": "TRANSITIONED",

        "phase": destination,

        # T-1669: report the next_action this operation actually COMMITS. `na`

        # is the planned value and later branches re-patch `new_state` (the

        # DONE projection above, the goal-valve WAIT), so echoing the pre-patch

        # value here would let a Result disagree with the bytes on disk.

        "next_action": parse_state(new_state).get("next_action"),

        "event_id": f"E-{event}",

        "ticket": subject,

    }

    if destination == "REVIEW" and current == "VERIFY" and state.get("execution_intent") == "goal":

        # T-1864: report the tickets this operation actually COMMITS. A tripped

        # cap that cleared itself commits 0, not the pre-clear count.

        expected["goal_tickets"] = parse_state(new_state).get("goal_tickets")

    return build_plan(

        "transition",

        agent,

        _identity(root),

        {

            "operation": "transition",

            "destination": destination,

            "from_phase": current,

            "ticket": subject,

            "agent": agent,

        },

        _docs_preconditions(docs, "state", "board", "log"),

        targets,

        expected,

        op_id=op_id,

    )


@_state_guard

def transition_phase(

    project_root: Path | str,

    destination: str,

    agent: str,

    ticket_id: str | None = None,

    event_text: str = "",

    dry_run: bool = False,

) -> Result:

    now, utc = _now(), _utc_iso()

    plan = _plan_transition(Path(project_root), destination, agent, ticket_id, event_text, now, utc)

    if isinstance(plan, Result):

        return plan

    if dry_run:

        # SRC-026:R004 -- the preview path invokes ZERO mutating baseline

        # primitives: the pre-BUILD debt baseline is established only on the

        # real APPLY path, never during planning or dispatch.

        return _render_plan(plan)

    # SRC-026:R004 / W2-001 -- a real SCOUT -> BUILD transition establishes

    # the exact pre-BUILD debt baseline BEFORE BUILD authority is committed.

    # A baseline failure is a deterministic structured refusal: the phase

    # stays SCOUT, no transition event exists and no canonical surface moved.

    _baseline = _establish_pre_build_baseline(Path(project_root), plan, agent)

    if _baseline is not None:

        return _baseline

    applied = apply_plan(Path(project_root), plan)

    if str(destination).upper() == "DONE" and applied.ok:

        subject = ticket_id or plan.semantic_request.get("ticket")

        _t2049_settlement_checkpoint(
            Path(project_root), agent, subject, getattr(plan, "op_id", None)
        )

    return applied


def _t2049_settlement_checkpoint(
    root: Path, agent: str, ticket: str | None, settlement_id: str | None
) -> None:
    """T-2049 / T-2059: the ONE post-commit settlement route, run AFTER the ledger.

    Both public closure routes -- a committed ``ticket done`` and a real
    ``transition DONE`` -- funnel through this and nowhere else, so there is no
    second trigger to drift out of sync. A committed closure is durable, so
    settlement runs as its own step AFTER the journaled commit, never inside
    the mutation that closed the ticket and never rewrites it: the collector's
    own output surface is GC_STATE and `.saipen/gc`, so a corrupt counter, an
    unwritable journal, a seat the policy refuses or an unexpected exception
    becomes DURABLE maintenance debt, never a reason to reopen a committed
    closure.

    Exactly-once accounting: the distinct closure identity is deduplicated by
    the settlement ledger, so an overlapping `ticket done` and `transition
    DONE` for one ticket settles exactly one maintenance run, and no closure is
    counted before its commit is durable. A refused or dry-run closure never
    reaches here, because only an APPLIED plan does.
    """

    try:

        from . import gc as _gc

        subject = ticket or _gc.state_task(root)

        _gc.settle_ticket_completion(root, subject, agent, settlement_id=settlement_id)
        from . import project_hygiene

        project_hygiene.clean(root, dry_run=False)

    except Exception as exc:
        # Silent loss replaced by a durable, visible maintenance-failure
        # report; a failure to record THAT is still swallowed, because it must
        # never be able to rewrite an already committed closure.
        try:

            from . import gc as _gc

            _gc.record_maintenance_failure(root, agent, exc)

        except Exception:

            return


def _establish_pre_build_baseline(root: Path, plan: "OperationPlan", agent: str) -> Result | None:

    """Establish the pre-BUILD debt baseline for a real SCOUT -> BUILD plan.


    Returns None when the plan is not a SCOUT -> BUILD transition (nothing to

    do) or when the baseline was established/reused successfully. Returns a

    structured refusal Result when the baseline could not be established --

    BUILD authority is then never committed (fail-closed).


    Ordering invariant: the baseline is a separate journaled operation that

    commits BEFORE the transition applies. If the process dies between the

    two, recovery replays idempotently: ``ensure_debt_baseline`` reuses the

    committed snapshot for the same Work + checkpoint and the transition

    applies on the retry. The invariant "BUILD without baseline" is

    unreachable: the transition only applies after the baseline is verified.

    """

    from .debt import DebtRefusal, ensure_debt_baseline, load_snapshot


    def _baseline_refuse(code: object, detail: str, *, ticket: str) -> Result:

        # The debt baseline speaks diagnostic codes that may also appear in

        # the registry's broader error vocabulary. Registry membership alone

        # does not make them public transition Result codes. Normalize every

        # baseline diagnostic except the generic public validation code.

        text = str(code)

        if text != "VALIDATION_FAILED":

            return _refuse("VALIDATION_FAILED", f"{text}: {detail}", ticket=ticket)

        return _refuse(text, detail, ticket=ticket)


    request = plan.semantic_request

    if request.get("operation") != "transition":

        return None

    if request.get("destination") != "BUILD" or request.get("from_phase") != "SCOUT":

        return None

    subject = request.get("ticket")

    if not subject:

        return None

    try:

        baseline = ensure_debt_baseline(root, subject, agent, plan.created_at)

    except DebtRefusal as refusal:

        return _baseline_refuse(

            refusal.code,

            f"pre-BUILD baseline establishment failed for {subject}: {refusal.detail}",

            ticket=subject,

        )

    if not baseline.get("ok"):

        return _baseline_refuse(

            baseline.get("code", "VALIDATION_FAILED"),

            "pre-BUILD baseline establishment failed for "

            + str(subject)

            + ": "

            + str(baseline.get("detail") or baseline),

            ticket=subject,

        )

    snapshot_id = baseline.get("snapshot_id")

    if not snapshot_id:

        return _refuse(

            "VALIDATION_FAILED",

            f"pre-BUILD baseline for {subject} returned no snapshot identity",

            ticket=subject,

        )

    # Verify the EXACT committed baseline identity before BUILD authority:

    # the snapshot must load fail-closed and be bound to this Work.

    try:

        record = load_snapshot(root, snapshot_id)

    except DebtRefusal as refusal:

        return _baseline_refuse(

            refusal.code,

            f"pre-BUILD baseline {snapshot_id} failed verification for {subject}: {refusal.detail}",

            ticket=subject,

        )

    if record.get("bound_work") != subject:

        return _baseline_refuse(

            "DEBT_SNAPSHOT_FOREIGN_WORK",

            f"pre-BUILD baseline {snapshot_id} is bound to "

            f"{record.get('bound_work')!r}, not {subject}",

            ticket=subject,

        )

    return None


# ------------------------------------------------------------- checkpoint


def _schema_upgrade_owned(state: dict) -> dict:

    """The schema/style keys a checkpoint must own to bring a legacy or

    missing-revision STATE up to the running current schema (second-wave P1).


    Protocol requires a readable legacy STATE (missing or lower

    `schema_version`) to upgrade at its next checkpoint. Uses the SAME

    authoritative current-schema/style providers as the Core fix

    (`running_schema_version` / `running_style_token`). Returns {} when the

    persisted revision is already current or FUTURE -- a future or invalid

    revision is never downgraded or reforged.

    """

    current = running_schema_version()

    if current is None:

        return {}

    have = state.get("schema_version")

    try:

        have_int = int(have) if have is not None else None

    except (TypeError, ValueError):

        have_int = None

    if have_int is not None and have_int >= current:

        return {}

    owned = {"schema_version": current}

    style = running_style_token()

    if style:

        owned["style_contract"] = style

    return owned


def _stale_work_context_refusal(state: dict, board_text: str, ticket_id: str) -> Result | None:

    """A lifecycle checkpoint may only name the work the project is IN (SRC-274:R002).


    The measured defect (F-03, 2026-10-18): a checkpoint for already-DONE

    T-1745 was accepted while T-1744 owned the active phase, so durable LOG

    history recorded a lifecycle decision for work nobody was in. Existence on

    the board was the whole guard.


    The binding is STATE.task (the project's own statement of what it is

    working on) AND that ticket must still be the one row in `## DOING`.

    Either half missing means there is no current work context to bind, so a

    ticket-bearing checkpoint has no legitimate subject and REFUSES rather

    than minting history for a bystander. Ticket-less session checkpoints are

    unaffected: budget/idle notes carry no ticket by construction.


    A retrospective record is NOT this verb -- it has its own journal event

    class (`improve_retrospective_v1`), so honest after-the-fact evidence never

    needs to masquerade as a live lifecycle decision.

    """

    active = state.get("task")

    if not active or active == "none":

        return _refuse(

            "STALE_WORK_CONTEXT",

            f"checkpoint names {ticket_id} but STATE.task is {active!r}: the project "

            "has no active work context, so a ticket-bearing lifecycle event would "

            "record a decision for work it is not in. Use `saipen claim` to adopt the "

            "ticket first, or record a retrospective finding through its own verb.",

            ticket=ticket_id,

            canonical_next_command=f"saipen claim {ticket_id}",

        )

    if str(active) != str(ticket_id):

        return _refuse(

            "STALE_WORK_CONTEXT",

            f"checkpoint names {ticket_id} but the current work is {active}: a "

            "lifecycle checkpoint binds the ACTIVE work, and a late decision for "

            "another ticket cannot become live history. Finish or hand off the "

            "current work, or claim the ticket when it is actually current.",

            ticket=ticket_id,

            canonical_next_command=f"saipen claim {ticket_id}",

        )

    tickets = parse_board(board_text)["tickets"]

    row = tickets.get(ticket_id)

    if row is not None and row.get("section") != "## DOING":

        return _refuse(

            "STALE_WORK_CONTEXT",

            f"checkpoint names {ticket_id}, but that ticket is in "

            f"{row.get('section')!r}, not `## DOING`: its lifecycle is already "

            "decided, so a new checkpoint could only forge history for it. Use a "

            "retrospective record to describe the earlier work.",

            ticket=ticket_id,

        )

    return None


def _plan_checkpoint(

    root: Path,

    agent: str,

    taxonomy: str,

    ticket_id: str | None,

    description: str,

    now: str,

    utc: str,

) -> OperationPlan | Result:

    op_id = "checkpoint-" + uuid4_hex()

    docs, _state, _board, log_tail = _read(root)

    # SELF-ownership gate (second-wave P0): a checkpoint writes STATE.agent

    # and refreshes the active claim, so it may only run as the SESSION agent

    # on a project whose active DOING claim is its own (or absent).

    _guard = _active_claim_refusal(_state, docs["board"].text_norm, agent)

    if _guard is not None:

        return _guard

    # A ticket-bearing checkpoint names a real ticket. The event is durable

    # LOG identity, so a non-existent / malformed ref would mint a [T-###]

    # that next_ticket_id later reissues and sweep linkage can never resolve

    # (hostile-regression, P1#3). Ticket-LESS session checkpoints stay legal.

    if ticket_id is not None:

        if not re.fullmatch(r"T-\d+", str(ticket_id)):

            # T-1377: measured -- a model passed the whole event text where the

            # ticket goes and got the rule back, not the shape.

            return _refuse(

                "VALIDATION_FAILED",

                f"checkpoint ticket_id {ticket_id!r} is not a valid "

                f"T-### ref (expected T-<digits>): the ticket comes BEFORE the text",

                ticket=ticket_id,

                canonical_next_command='saipen checkpoint RUN <T-###> "<what happened>"',

            )

        if ticket_id not in _board["tickets"]:

            return _refuse(

                "TICKET_NOT_FOUND",

                f"{ticket_id} is not on the board; a checkpoint may only name an existing ticket",

                ticket=ticket_id,

            )

        # SRC-274:R002 (F-03): a lifecycle checkpoint binds the CURRENT work

        # context, not merely an existing row. Measured 2026-10-18: a

        # checkpoint for a ticket that had already finished was accepted while

        # another ticket owned the active phase, minting a durable [T-###]

        # life-event that no phase decision could then honour. Existence was

        # the whole guard, so a late writer could forge lifecycle history for

        # work it did not own. Ticket-LESS session checkpoints stay legal, and

        # a retrospective record uses its own verb, never this one.

        stale = _stale_work_context_refusal(_state, docs["board"].text_norm, ticket_id)

        if stale is not None:

            return stale

    event, line = _event_line(

        docs, log_tail, taxonomy.upper(), ticket_id, agent, description, now, op_id

    )

    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"

    owned = {

        "last_event": event,

        "updated": utc,

        "agent": agent,

    }

    # Second-wave P1: a legacy or missing-revision STATE must upgrade to the

    # running current schema at its next checkpoint -- protocol REQUIRES a

    # readable legacy STATE to upgrade here, and it never does while the

    # checkpoint owns only last_event/updated/agent. Using the same

    # authoritative current-schema/style providers as the Core fix, atomically

    # add the running `schema_version` and the actual `style_contract` when the

    # persisted revision is absent or strictly lower. A future or otherwise

    # invalid revision is NEVER downgraded or reforged.

    owned.update(_schema_upgrade_owned(_state))

    new_state = patch_state(docs["state"].text_norm, owned)


    # SELF-owned active ticket: refresh its claim lease in place (CORE Р вЂ™Р’В§ 1.4)

    # so an actively worked ticket never goes legally stale while its owner

    # checkpoints. Target order LOG -> BOARD -> STATE.

    refreshed_board, _active = _refresh_active_claim(

        docs["board"].text_norm, _state, agent, utc, root=root

    )

    new_board = refreshed_board if refreshed_board is not None else docs["board"].text_norm


    errors = validate_texts(

        new_state, new_board, new_log, current_agent=agent, sealed_events=docs["_history"]

    )

    if errors:

        return _refuse(

            "VALIDATION_FAILED", "proposed state fails fast validation: " + "; ".join(errors[:5])

        )


    targets = [

        *_log_targets(docs, new_log),

    ]

    if refreshed_board is not None:

        targets.append(_target(docs["board"], ".saipen/BOARD.md", "board", new_board))

    targets.append(_target(docs["state"], ".saipen/STATE.md", "state", new_state))

    return build_plan(

        "checkpoint",

        agent,

        _identity(root),

        {

            "operation": "checkpoint",

            "taxonomy": taxonomy.upper(),

            "ticket": ticket_id,

            "description": description,

        },

        _docs_preconditions(docs, "state", "board", "log"),

        targets,

        {"ok": True, "code": "CHECKPOINTED", "event_id": f"E-{event}"},

        op_id=op_id,

    )


@_state_guard

def checkpoint(

    project_root: Path | str,

    agent: str,

    taxonomy: str,

    ticket_id: str | None,

    description: str,

    dry_run: bool = False,

) -> Result:

    if taxonomy.upper() not in _CHECKPOINT_TAXONOMIES:

        return _refuse(

            "VALIDATION_FAILED",

            f"taxonomy {taxonomy!r} outside {sorted(_CHECKPOINT_TAXONOMIES)}",

        )

    now, utc = _now(), _utc_iso()

    plan = _plan_checkpoint(Path(project_root), agent, taxonomy, ticket_id, description, now, utc)

    if isinstance(plan, Result):

        return plan

    if dry_run:

        return _render_plan(plan)

    return apply_plan(Path(project_root), plan)


# ---------------------------------------------------------- ticket numbers


# BOARD canonical ticket-line shape: a list item whose text starts with the

# checkbox and an uppercase T-NNN. Only these lines are ticket IDENTITY --

# prose that merely mentions "T-900000" in a description or verify clause is

# not a ticket record (T-639/Р вЂ™Р’В§9).

_BOARD_TICKET_LINE_RE = re.compile(r"^-\s*\[[ x/]\]\s*T-(\d+)\b")


def next_ticket_id(board_text: str, log_text: str, history_max_ticket_id: int | None = None) -> int:

    """The next canonical production ticket ID, from STRUCTURED records only

    (T-639/Р вЂ™Р’В§9): canonical BOARD ticket lines (`- [ ] T-###`) and the LOG's

    structured `[T-###]` event field. Prose that merely mentions a T-NNN --

    in a ticket description, a verify clause, or LOG message text -- is never

    ticket identity, so a fixture note like "synthetic T-990" or a

    prose-mentioned T-777 cannot poison allocation. The tiny synthetic-id

    exclusion set is gone; structure is what keeps fixtures out.


    `log_text` MUST be the canonical COMPLETE history (sealed segments +

    active LOG.md, `log.read_history`), the same source E-IDs allocate from:

    a sealed segment's [T-###] is durable ticket identity and must never be

    reissued (T-1003).


    PERF-004: when the caller already computed the history-wide max ticket

    ID during its authoritative parse (``HistorySnapshot.max_ticket_id``),

    pass it in and skip the redundant O(history) re-parse. ``log_text`` then

    only needs to be truthy for the historical API shape; the structured

    history IDs come from ``history_max_ticket_id``."""

    ids: set[int] = set()

    for line in board_text.splitlines():

        match = _BOARD_TICKET_LINE_RE.match(line.strip())

        if match:

            ids.add(int(match.group(1)))

    if history_max_ticket_id is not None:

        if history_max_ticket_id > 0:

            ids.add(int(history_max_ticket_id))

        return (max(ids, default=0) + 1) if ids else 1

    from .log import parse_log_line


    for line in log_text.splitlines():

        parsed = parse_log_line(line)

        if parsed is not None and parsed["ticket"]:

            match = re.fullmatch(r"T-(\d+)", parsed["ticket"])

            if match:

                ids.add(int(match.group(1)))

    return (max(ids, default=0) + 1) if ids else 1


def _insert_todo(board_text: str, line: str) -> str:

    assert_live_record(line)

    lines = board_text.splitlines(keepends=True)

    todo_idx = next(i for i, ln in enumerate(lines) if ln.startswith("## TODO"))

    lines.insert(todo_idx + 1, line + "\n")

    return "".join(lines)


def _plan_handback(

    root: Path,

    docs: dict,

    state: dict,

    tickets: dict,

    log_tail: int | None,

    parked: dict,

    agent: str,

    decision: str,

    now: str,

    utc: str,

    op_id: str,

) -> OperationPlan | Result:

    """PLAN the handback of the seat to Work parked on the ACTIVE ticket (T-1473).


    `saipen start` parks the active Work behind a new request with the same

    `block-for` edge a parent takes for its child. When the request's own SCOUT

    finds that its first bounded Work IS the parked Work (a request to continue

    it), nothing could return the seat: `unblock` left the reservation under

    TODO, `block-for` needs a workable TODO blocker and an explicit claim

    refuses a blocked ticket, so the request deadlocked the Work it named.


    The handback is the inverse of that `block-for`, in ONE transaction: the

    holder -- the active DOING ticket of this very seat -- returns to the top of

    TODO unclaimed, and the parked Work returns to DOING at its saved phase

    tuple with the pause edge dropped. The actor hands over only the seat it

    holds now, so a reservation saved for another agent refuses (restore,

    never transfer), as does every other precondition, with zero writes.

    """

    parked_id = parked["id"]

    fields = parked.get("fields", {})

    holder_id = str(fields.get("blocked_on", "")).strip()

    head = str(fields.get("blocker", "")).split(" -- ", 1)[0].strip()

    if head != f"ACTIVE_DEPENDENCY:{holder_id}" or holder_id not in parked.get("needs", []):

        return _refuse(

            "VALIDATION_FAILED",

            f"{parked_id} is reserved on {holder_id} but its blocker/needs do not name "

            "that dependency; the reservation is malformed",

            ticket=parked_id,

        )

    holder = tickets.get(holder_id)

    # T-1533: a holder that reached a TERMINAL section can never again be this

    # seat's active DOING ticket, so the original precondition made the

    # reservation permanently un-releasable: the parked Work was stranded under

    # ## BLOCKED with no lawful command able to lift it (unblock refused here,

    # claim refused the blocker, block refuses a BLOCKED ticket). A terminal

    # holder is therefore a RELEASE condition, not a refusal. The live-DOING arm

    # is unchanged, and the actor still only ever hands over the seat it holds.

    holder_terminal = holder is not None and holder.get("section") in ("## DONE", "## BLOCKED")

    if not holder_terminal and (

        holder is None

        or holder.get("section") != "## DOING"

        or state.get("task") != holder_id

        or state.get("phase") not in phases.TICKET_BEARING_PHASES

        or claim_status(holder, agent) != "SELF"

    ):

        return _refuse(

            "CONTINUATION_RESERVED",

            f"{parked_id} is parked on {holder_id} and resumes when {holder_id} closes; "

            f"unblock hands the seat back while {holder_id} holds this seat, or once "

            f"{holder_id} is terminal (## DONE or ## BLOCKED)",

            ticket=parked_id,

        )

    saved_owner = str(fields.get("owner") or "").strip()

    if saved_owner and saved_owner != agent:

        return _refuse(

            "TICKET_NOT_WORKABLE",

            f"{parked_id} is reserved for seat {saved_owner}; a handback returns only "

            f"the seat {agent} holds (restore, never transfer)",

            ticket=parked_id,

        )

    resume_phase = str(fields.get("resume_phase", "")).strip()

    resume_from = str(fields.get("resume_transition_from", "")).strip()

    if resume_phase not in phases.TICKET_BEARING_PHASES:

        return _refuse(

            "VALIDATION_FAILED",

            f"{parked_id} is parked with resume_phase {resume_phase!r}; restoring it "

            "would fabricate a phase",

            ticket=parked_id,

        )

    other_needs = [need for need in parked.get("needs", []) if need != holder_id]

    unmet = [need for need in other_needs if tickets.get(need, {}).get("section") != "## DONE"]

    if unmet:

        return _refuse(

            "TICKET_NOT_WORKABLE",

            f"{parked_id} still needs {', '.join(unmet)}; the seat would go to Work its "

            "own dependencies block",

            ticket=parked_id,

        )


    holder_section = str((holder or {}).get("section") or "")

    event, holder_line = _event_line(

        docs,

        log_tail,

        "DEC",

        holder_id,

        agent,

        (

            f"ticket checkpointed to TODO via SAIOPS -- handback: {holder_id} returns the seat "

            f"to {parked_id}, which was parked on it"

        )

        if not holder_terminal

        else (

            f"handback: {holder_id} is {holder_section} (terminal) and no longer holds the "

            f"seat; the seat returns to {parked_id}, which was parked on it"

        ),

        now,

        op_id,

        root=root,

    )

    event, parked_line = _event_line(

        docs,

        event,

        "DEC",

        parked_id,

        agent,

        f"ticket unblock via SAIOPS (handback from {holder_id}) -- resumes at "

        f"{resume_phase} -- {redact_credentials(decision)}",

        now,

        op_id,

        root=root,

    )

    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + holder_line + "\n" + parked_line + "\n"

    binding = host_session_binding(root)


    def _propose(board_text: str) -> str:

        if not holder_terminal:

            board_text = _move_ticket(

                board_text, holder_id, "## TODO", "[ ]", "demote", "", enforce_cap=False

            )

            board_text = _ticket_fields_in_place(

                board_text,

                holder_id,

                {},

                remove=("owner", "claim_time", "claim_session", "claim_run", "claim_generation"),

                enforce_cap=False,

            )

        board_text = _move_ticket(

            board_text, parked_id, "## DOING", "[/]", "resume", "", enforce_cap=False

        )

        claim = {"owner": agent, "claim_time": utc}

        from .watchdog import claim_witnesses, CLAIM_WITNESSES


        claim.update(claim_witnesses(root) if binding else {})

        remove = [

            *CLAIM_WITNESSES,

            "blocker",

            "blocker_scope",

            "blocked_on",

            "resume_phase",

            "resume_transition_from",

            "retry_not_before",

        ]

        if binding:

            claim["claim_session"] = binding

        else:

            remove.append("claim_session")

        if other_needs:

            claim["needs"] = ",".join(other_needs)

        else:

            remove.append("needs")

        return _ticket_fields_in_place(

            board_text, parked_id, claim, remove=tuple(remove), enforce_cap=False

        )


    try:

        projected = _project_board_mutation(

            root,

            docs["board"].text_norm,

            _propose,

            [holder_id, parked_id],

            op_id=op_id,

            event_id=f"E-{event}",

            reason="existing/proposed oversized BOARD record requires canonical handback update",

        )

    except ValueError as exc:

        return _refuse("VALIDATION_FAILED", str(exc), ticket=parked_id)

    new_board = projected.board_text

    next_action = str(state.get("next_action") or "")

    new_state = patch_state(

        docs["state"].text_norm,

        {

            "phase": resume_phase,

            "task": parked_id,

            # A hard stop outranks the handback: a WAIT is kept verbatim.

            "next_action": next_action

            if next_action.startswith("WAIT:")

            else f"PHASE {resume_phase} {parked_id}",

            "transition_from": resume_from,

            "last_event": event,

            "updated": utc,

            "agent": agent,

        },

    )

    new_state = _settle_stop_reason(new_state, new_board, agent)

    errors = validate_texts(

        new_state, new_board, new_log, current_agent=agent, sealed_events=docs["_history"]

    )

    if errors:

        return _refuse(

            "VALIDATION_FAILED",

            "proposed handback state fails fast validation: " + "; ".join(errors[:5]),

            ticket=parked_id,

        )

    targets = [

        *_log_targets(docs, new_log),

        *projected.targets,

        _target(docs["board"], ".saipen/BOARD.md", "board", new_board),

        _target(docs["state"], ".saipen/STATE.md", "state", new_state),

    ]

    return build_plan(

        "ticket_move",

        agent,

        _identity(root),

        {"operation": "ticket_move", "action": "unblock", "ticket": parked_id, "holder": holder_id},

        _docs_preconditions(docs, "state", "board", "log"),

        targets,

        {

            "ok": True,

            "code": "HANDBACK",

            "ticket": parked_id,

            "holder": holder_id,

            "phase": resume_phase,

            "event_id": f"E-{event}",

        },

        op_id=op_id,

    )


def _ticket_targets(

    root: Path,

    action: str,

    ticket_id: str,

    agent: str,

    payload: str,

    now: str,

    utc: str,

    scope: str | None = None,

    blocked_on: str | None = None,

    retry_not_before: str | None = None,

    reason: str | None = None,

) -> OperationPlan | Result:

    op_id = "ticket-" + uuid4_hex()

    # T-1429: one canonical machine due instant, written only by a block and

    # always strict-UTC. A malformed or naive stamp is refused HERE (PLAN

    # time, zero writes) -- it never degrades to host-local interpretation.

    _rnb = str(retry_not_before or "").strip()

    if _rnb and action not in ("block", "block-for"):

        return _refuse(

            "VALIDATION_FAILED",

            "retry_not_before may be written only by a block (it is ACTIVE blocked-state data)",

            ticket=ticket_id,

        )

    if _rnb and iso_utc_sort_key(_rnb) is None:

        return _refuse(

            "VALIDATION_FAILED",

            f"retry_not_before {_rnb!r} is not strict UTC "

            "(YYYY-MM-DDTHH:MM:SS[.fff]Z); naive/local/malformed stamps "

            "are refused, never reinterpreted as host time",

            ticket=ticket_id,

        )

    if _rnb:

        # T-1429: the public writer must not be able to author state the

        # projection then refuses to honour. `block-for` always writes an

        # ACTIVE_DEPENDENCY blocker, which is never operator-owned, so it

        # is refused here too -- a dependency is not a person with a clock.

        from .board import _DEFERRED_OPERATOR_BLOCKER_CLASSES, deferred_operator_class


        _candidate = "ACTIVE_DEPENDENCY:" if action == "block-for" else str(payload or "")

        if deferred_operator_class(_candidate) is None:

            _head = _candidate.strip().split(" -- ", 1)[0].strip() or "(empty)"

            return _refuse(

                "VALIDATION_FAILED",

                f"retry_not_before needs an operator-owned deferred blocker "

                f"({'|'.join(sorted(_DEFERRED_OPERATOR_BLOCKER_CLASSES))}); "

                f"blocker {_head!r} is not one, so the due instant would "

                "never be reported operator-actionable",

                ticket=ticket_id,

            )

    # CORE-003: blocker SCOPE is the difference between "this task is stuck"

    # and "nothing can be done at all". The FastPrompter loop stopped because

    # the protocol had only the second meaning, so parking one ticket parked

    # everything. An undeclared scope reads as `ticket`.

    _scope = (scope or DEFAULT_BLOCKER_SCOPE).strip().lower()

    if action in ("block", "block-for") and _scope not in BLOCKER_SCOPES:

        return _refuse(

            "VALIDATION_FAILED",

            f"blocker scope {scope!r} is outside {'|'.join(BLOCKER_SCOPES)}",

            ticket=ticket_id,

        )

    docs, state, board, log_tail = _read(root)

    # SELF-ownership gate (second-wave P0): blocking the active DOING ticket

    # parks A's live claim; a session may only do that over its own claim.

    _guard = _active_claim_refusal(state, docs["board"].text_norm, agent, ticket_id=ticket_id)

    if _guard is not None:

        return _guard

    if board["errors"]:

        return _refuse(

            "VALIDATION_FAILED",

            "BOARD parse error(s): " + "; ".join(board["errors"][:3]),

            ticket=ticket_id,

        )

    tickets = board["tickets"]

    if ticket_id not in tickets:

        return _refuse("TICKET_NOT_FOUND", f"{ticket_id} not on the board", ticket=ticket_id)

    ticket = tickets[ticket_id]


    if action == "done":

        # `done` is the atomic finish operation, never a raw section move

        # (NITRO dogfood III, T-591); the split it used to leave is now a

        # corruption the fast binding rejects.

        return _refuse(

            "ILLEGAL_TICKET_LIFECYCLE",

            "done is the atomic finish operation; use finish_ticket "

            "or `saipen ticket done` (it closes LOG+BOARD+STATE "

            "together)",

            ticket=ticket_id,

        )

    elif action in ("block", "block-for"):

        if not payload or not payload.strip():

            return _refuse(

                "VALIDATION_FAILED",

                "block requires the facts/dead ends that justify the block",

                ticket=ticket_id,

            )

        if ticket["section"] not in ("## DOING", "## TODO"):

            return _refuse(

                "ILLEGAL_TICKET_LIFECYCLE",

                f"{action} accepts DOING or TODO; {ticket_id} is under {ticket['section']}",

                ticket=ticket_id,

            )

        target_section, checkbox = "## BLOCKED", "[ ]"

    elif action == "unblock":

        from .retirement import non_work_event


        if non_work_event(ticket_id, docs["_history"].events):

            return _refuse(

                "TICKET_NOT_WORKABLE",

                f"{ticket_id} is INVALID_INVOCATION; "

                "removing a blocker does not reclassify non-Work",

                ticket=ticket_id,

            )

        if not payload or not payload.strip():

            return _refuse(

                "VALIDATION_FAILED",

                "unblock requires the decision/evidence that lifts the block",

                ticket=ticket_id,

            )

        if ticket["section"] != "## BLOCKED":

            return _refuse(

                "ILLEGAL_TICKET_LIFECYCLE",

                f"unblock accepts only BLOCKED; {ticket_id} is under {ticket['section']}",

                ticket=ticket_id,

            )

        raw_blocker = str(ticket.get("fields", {}).get("blocker", ""))
        current_blocker = raw_blocker.upper()
        unblock_classification = None
        block_events = getattr(docs.get("_history"), "events", None) or []
        if unblock_requires_operator(current_blocker):
            # DRIFT-001/002 + T-461: an operator-owned gate needs VERIFIED
            # operator authority. Payload text is never proof: the old gate
            # also accepted four substrings ("authorized by operator",
            # "operator_approved", "live_receipt", "vendor_session_probe")
            # anywhere in the caller's own words, and no canonical verifier
            # exists for the last two. Only the host-authority broker's
            # operator-origin verdict (through operator_task.witness) counts,
            # and its authenticated action must be the gate decision itself.
            from . import operator_task

            witness = operator_task.witness(payload, root=root)
            origin = witness.get("operator_origin")
            has_operator = witness.get("witness") == "operator_carrier" and (
                isinstance(origin, dict) and origin.get("action") == "resolve-gate"
            )
            if not has_operator:
                head = current_blocker.strip().split(" -- ", 1)[0].strip()
                is_vendor = "VENDOR_ACCEPTANCE" in head or "LIVE_VENDOR" in head
                acting = str(agent or "").strip()
                authored_external = (
                    not is_vendor
                    and "BLOCKED_EXTERNAL" in head
                    and bool(acting)
                    and _newest_block_event_author(block_events, ticket_id) == acting
                )
                if authored_external:
                    # T-2245: the newest block event was written by THIS
                    # session against a measured external dependency, so the
                    # same session may record the re-measurement that ends it.
                    # No operator witness is invented; the ledger names the
                    # author. A human gate or a foreign author keeps the gate.
                    unblock_classification = "EXTERNAL_DEPENDENCY_AUTHOR_WITHDRAWN"
                else:
                    code = "VENDOR_ACCEPTANCE_BLOCKED" if is_vendor else "WAIT_USER_DECISION"
                    detail = (
                        f"{ticket_id} is blocked on {raw_blocker}; "
                        "unblocking requires an authenticated operator decision "
                        "(resolve-gate), not text in this payload"
                    )
                    return _refuse(code, detail, ticket=ticket_id)
        else:
            # T-461: an unrecognized blocker head is not proof that a human
            # owns the gate, and it is also not proof that nobody does. The
            # ticket's own claimholder may lift the blocker it authored; a
            # foreign agent may not, and is handed the canonical reblock route.
            shape = unblock_blocker_shape(current_blocker)
            if shape == "unknown":
                owner = str(ticket.get("fields", {}).get("owner", "")).strip()
                acting = str(agent or "").strip()
                claimholder = bool(owner) and owner == acting
                authored = (
                    not claimholder
                    and bool(acting)
                    and _newest_block_event_author(block_events, ticket_id) == acting
                )
                if not claimholder and not authored:
                    head = current_blocker.strip().split(" -- ", 1)[0].strip()
                    return _refuse(
                        "UNKNOWN_BLOCKER_CLASS",
                        f"{ticket_id} opens with an unrecognized blocker class "
                        f"{head!r}; only the claimholder ({owner or 'none'}) or the "
                        "agent whose own block event wrote the row may assert that "
                        "classification, and this session is "
                        f"{acting or 'unidentified'}. Declare the machine class "
                        f"with `saipen ticket reblock {ticket_id} <CLASS>` or "
                        "obtain an authenticated operator resolve-gate decision",
                        ticket=ticket_id,
                    )
                unblock_classification = (
                    "UNKNOWN_BLOCKER_CLASS_OWNER_ASSERTED"
                    if claimholder
                    else "UNKNOWN_BLOCKER_CLASS_AUTHOR_ASSERTED"
                )

        if str(ticket.get("fields", {}).get("blocked_on", "")).strip():

            # T-1473: parked Work carries a continuation reservation, which is

            # only legal under BLOCKED; lifting it is the handback or nothing.

            return _plan_handback(

                root, docs, state, tickets, log_tail, ticket, agent, payload, now, utc, op_id

            )

        target_section, checkbox = "## TODO", "[ ]"

    elif action == "reblock":
        # T-461: canonical repair of a BLOCKED row's machine class. It owns
        # ONLY the class prefix -- the original blocker bytes are archived,
        # the reason is preserved as the tail, and the row never moves or
        # claims. Tightening an unrecognized or non-operator class into an
        # operator gate is always allowed (fail-closed). Loosening a gate is
        # not a metadata edit: an operator gate is lifted by the authenticated
        # resolve-gate UNBLOCK, and a free-prose class may only be re-declared
        # by the claimholder that authored it.
        if ticket["section"] != "## BLOCKED":
            return _refuse(
                "ILLEGAL_TICKET_LIFECYCLE",
                f"reblock accepts only BLOCKED; {ticket_id} is under {ticket['section']}",
                ticket=ticket_id,
            )
        requested = str(payload or "").strip()
        class_problem = reblock_class_problem(requested)
        if class_problem:
            return _refuse("VALIDATION_FAILED", class_problem, ticket=ticket_id)
        requested = requested.upper()
        original = str(ticket.get("fields", {}).get("blocker", "")).strip()
        if not original:
            return _refuse(
                "VALIDATION_FAILED",
                f"{ticket_id} carries no blocker bytes to preserve",
                ticket=ticket_id,
            )
        replacement = None if reason is None else str(reason).strip()
        if replacement is not None:
            # T-1540: the claimholder that may tighten a class may also replace
            # a stale FREE-TEXT reason on the same class. The machine class is
            # unchanged, the prior bytes are archived below, and the ticket
            # stays BLOCKED. An operator-DECISION gate still owns its own
            # words: its reason IS the authenticated resolve-gate decision, so
            # model text may never rewrite it.
            if not replacement:
                return _refuse(
                    "VALIDATION_FAILED",
                    "reblock --reason requires non-empty replacement text",
                    ticket=ticket_id,
                )
            if "\n" in replacement or "\r" in replacement:
                return _refuse(
                    "VALIDATION_FAILED",
                    "reblock --reason must be one line",
                    ticket=ticket_id,
                )
            leading = original.split(" -- ", 1)[0].strip().upper().split(":", 1)[0].strip()
            if any(
                leading.startswith(token)
                for token in (
                    "WAIT_USER",
                    "OPERATOR_REQUIRED",
                    "VENDOR_ACCEPTANCE",
                    "LIVE_VENDOR",
                )
            ):
                return _refuse(
                    "REBLOCK_AUTHORITY_REQUIRED",
                    f"{ticket_id} opens with operator-decision class {leading!r}; "
                    "its reason is the authenticated resolve-gate decision and "
                    "may not be rewritten by model text. Use `ticket unblock` "
                    "with an authenticated operator decision",
                    ticket=ticket_id,
                )
            owner = str(ticket.get("fields", {}).get("owner", "")).strip()
            acting = str(agent or "").strip()
            block_events = getattr(docs.get("_history"), "events", None) or []
            authored = bool(acting) and (
                _newest_block_event_author(block_events, ticket_id) == acting
            )
            if not (owner and owner == acting) and not authored:
                return _refuse(
                    "REBLOCK_AUTHORITY_REQUIRED",
                    f"{ticket_id} reason replacement needs its claimholder "
                    f"({owner or 'none'}) or the author of its newest block "
                    f"event; this session is {acting or 'unidentified'}",
                    ticket=ticket_id,
                )
            new_blocker = f"{requested} -- {redact_credentials(replacement)}"
            if new_blocker == original:
                return _refuse(
                    "VALIDATION_FAILED",
                    f"{ticket_id} already carries that blocker text",
                    ticket=ticket_id,
                )
        elif original.split(" -- ", 1)[0].strip().upper() == requested:
            return _refuse(
                "VALIDATION_FAILED",
                f"{ticket_id} already opens with class {requested}",
                ticket=ticket_id,
            )
        elif " -- " in original:
            _old_head, _separator, tail = original.partition(" -- ")
            new_blocker = f"{requested} -- {tail.strip()}"
        else:
            new_blocker = f"{requested}: {original}"
        prior_shape = unblock_blocker_shape(original)
        new_is_operator = unblock_requires_operator(requested)
        if prior_shape == "operator" and not new_is_operator:
            return _refuse(
                "REBLOCK_AUTHORITY_REQUIRED",
                f"{ticket_id} opens with operator-owned class "
                f"{original.split(' -- ', 1)[0].strip()!r}; reblocking it to "
                f"{requested} would remove the gate. An operator gate is lifted "
                "only by an authenticated resolve-gate decision through "
                "`ticket unblock`, never by relabelling it",
                ticket=ticket_id,
            )
        if prior_shape == "unknown" and not new_is_operator:
            owner = str(ticket.get("fields", {}).get("owner", "")).strip()
            acting = str(agent or "").strip()
            if not owner or owner != acting:
                return _refuse(
                    "REBLOCK_AUTHORITY_REQUIRED",
                    f"{ticket_id} carries an unrecognized blocker class; only "
                    f"its claimholder ({owner or 'none'}) may declare a "
                    f"non-operator class, and this session is "
                    f"{acting or 'unidentified'}. Tightening it into an operator "
                    "class needs no authority",
                    ticket=ticket_id,
                )
        _scope = (
            str(scope or ticket.get("fields", {}).get("blocker_scope") or DEFAULT_BLOCKER_SCOPE)
            .strip()
            .lower()
        )
        if _scope not in BLOCKER_SCOPES:
            return _refuse(
                "VALIDATION_FAILED",
                f"blocker scope {_scope!r} is outside {'|'.join(BLOCKER_SCOPES)}",
                ticket=ticket_id,
            )
        reblock_archive = original.encode("utf-8")
        reblock_prior_sha = hash_bytes(reblock_archive)
        reblock_target_rel = (
            f".saipen/recovery/blocker-reblock/{ticket_id}/{reblock_prior_sha}.BLOCKER.md"
        )
        target_section, checkbox = "## BLOCKED", "[ ]"

    else:

        return _refuse("VALIDATION_FAILED", f"unknown ticket action {action!r}")


    # Blocking the ACTIVE DOING ticket parks the current work: the ticket

    # leaves ## DOING, so the execution state must not keep naming it in a

    # ticket-bearing phase, and the block MUST NOT become a session-level

    # phase: BLOCKED -- that state is reserved for when no ticket anywhere is

    # workable (CORE.md Р вЂ™Р’В§ 1.11), carries its own STATE.blocker + WAIT, and

    # contradicts a running goal intent. The block therefore neutralizes the

    # execution state to DONE/task none (the same no-active-ticket form

    # finish_ticket uses) and routes the next_action from the RESULTING

    # board. Blocking a merely-TODO ticket leaves execution state untouched.

    # The ACTIVE case must be provable from the LOG alone: the block event

    # carries an explicit (active) marker so the validator's block-park

    # exception can never be satisfied by a TODO-ticket block event.

    # T-1715: block-for IS the active-parent handoff, never a way for an

    # unopened queue item to reserve an ordering. Without this guard the

    # generic TODO-block path below accepted block-for on a merely TODO

    # parent and stored STATE's unrelated active phase tuple as its resume

    # (E-14412/E-14444): a never-built ticket was later resumed in a phase it

    # never reached. The parent MUST be the owned, active DOING ticket; a

    # merely TODO, unclaimed or foreign parent is refused with zero writes.

    if action == "block-for" and not (

        ticket["section"] == "## DOING"

        and state.get("task") == ticket_id

        and state.get("phase") in phases.TICKET_BEARING_PHASES

    ):

        return _refuse(

            "ILLEGAL_TICKET_LIFECYCLE",

            f"block-for is the active-parent handoff: it requires {ticket_id} to be "

            f"the owned active DOING ticket, but it is {ticket['section']} with "

            f"STATE task {state.get('task')!r} in phase {state.get('phase')!r}. A "

            "merely TODO, unclaimed or foreign parent declares its dependency at "

            "ticket creation, never by borrowing the active-parent handoff",

            ticket=ticket_id,

        )

    if action == "block-for":

        child_id = str(blocked_on or "").strip()

        if not re.fullmatch(r"T-\d+", child_id):

            return _refuse(

                "VALIDATION_FAILED",

                "block-for requires one child blocker T-### identity",

                ticket=ticket_id,

            )

        child = tickets.get(child_id)

        if child is None:

            return _refuse("TICKET_NOT_FOUND", f"blocker {child_id} not on the board")

        if child_id == ticket_id:

            return _refuse("VALIDATION_FAILED", "a ticket cannot block on itself", ticket=ticket_id)

        if child.get("section") != "## TODO" or not ticket_is_workable(child, tickets, agent=agent):

            return _refuse(

                "TICKET_NOT_WORKABLE",

                f"blocker {child_id} must be a workable ## TODO ticket",

                ticket=child_id,

            )

        for candidate in tickets.values():

            if str(candidate.get("fields", {}).get("blocked_on", "")).strip() == child_id:

                return _refuse(

                    "CONTINUATION_RESERVED",

                    f"{child_id} already resumes parent {candidate['id']}",

                    ticket=child_id,

                )


    is_active_block = (

        action in ("block", "block-for")

        and state.get("task") == ticket_id

        and ticket["section"] == "## DOING"

        and state.get("phase") in phases.TICKET_BEARING_PHASES

    )

    if action in ("block", "block-for") and ticket["section"] == "## DOING" and not is_active_block:

        return _refuse(

            "ILLEGAL_TICKET_LIFECYCLE",

            f"blocking DOING ticket {ticket_id} requires a "

            f"ticket-bearing source phase "

            f"({', '.join(sorted(phases.TICKET_BEARING_PHASES))}); "

            f"STATE is {state.get('phase')!r} with task "

            f"{state.get('task')!r}",

            ticket=ticket_id,

        )

    _safe_payload = redact_credentials(payload) if payload else ""
    event_detail = _safe_payload
    if action == "reblock":
        event_detail = f"{_safe_payload} (prior blocker sha256 {reblock_prior_sha[:20]})"
        if reason is not None:
            event_detail = (
                f"{_safe_payload} -- reason replaced "
                f"(prior blocker sha256 {reblock_prior_sha[:20]})"
            )

    event_structure = None

    if is_active_block:

        event_structure = active_ticket_block_structure(child_id if action == "block-for" else None)

    event, line = _event_line(

        docs,

        log_tail,

        "DEC",

        ticket_id,

        agent,

        f"ticket {'block' if action == 'block-for' else action} via SAIOPS"

        + (" (active)" if is_active_block else "")

        + (f" -- dependency {child_id}" if action == "block-for" else "")

        + (f" -- {event_detail}" if event_detail else ""),

        now,

        op_id,

        root=root,

        structure=event_structure,

    )

    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"

    # T-1101: redact credentials in the payload before it reaches BOARD

    block_payload = _safe_payload

    if action == "block-for":

        block_payload = f"ACTIVE_DEPENDENCY:{child_id} -- {_safe_payload}"

    elif action == "reblock":

        block_payload = new_blocker


    def _propose_moved(board: str) -> str:

        moved = _move_ticket(

            board,

            ticket_id,

            target_section,

            checkbox,

            "block" if action == "block-for" else action,

            block_payload,

            blocker_scope=_scope if action in ("block", "block-for", "reblock") else None,

            retry_not_before=strict_iso_utc(_rnb) if _rnb else None,

            enforce_cap=False,

        )

        if action == "block-for":

            needs = list(ticket.get("needs", []))

            if child_id not in needs:

                needs.append(child_id)

            moved = _ticket_fields_in_place(

                moved,

                ticket_id,

                {

                    "needs": ",".join(needs),

                    "blocked_on": child_id,

                    "resume_phase": str(state.get("phase")),

                    "resume_transition_from": str(state.get("transition_from")),

                },

                enforce_cap=False,

            )

        return moved


    try:

        projected = _project_board_mutation(

            root,

            docs["board"].text_norm,

            _propose_moved,

            [ticket_id],

            op_id=op_id,

            event_id=f"E-{event}",

            reason=(

                "existing/proposed oversized BOARD record requires canonical ticket "

                f"{action} update"

            ),

        )

    except ValueError as exc:

        return _refuse("VALIDATION_FAILED", str(exc), ticket=ticket_id)

    new_board = projected.board_text

    compaction_targets = list(projected.targets)

    owned = {

        "last_event": event,

        "updated": utc,

        "agent": agent,

    }

    if is_active_block:

        if not state.get("phase"):

            return _refuse(

                "VALIDATION_FAILED",

                "blocking the active ticket needs a real source "

                "phase; STATE carries none, so transition_from "

                "would be fabricated",

                ticket=ticket_id,

            )

        owned["phase"] = "DONE"

        owned["task"] = "none"

        if str(state.get("next_action") or "").startswith("WAIT:"):

            owned["next_action"] = state.get("next_action")

        else:

            owned["next_action"] = "saipen continue"

        owned["transition_from"] = state.get("phase")

    elif action in ("block", "block-for", "unblock") and state.get("phase") == "DONE" and state.get("transition_from") in (

        "SCOUT",

        "BUILD",

        "VERIFY",

        "REVIEW",

        "SHIP",

    ):

        # This ticket move is a later canonical state event. If it follows an

        # active-ticket block, record the actual DONE -> DONE self-transition

        # so an unblock cannot leave STATE claiming the narrow block-parked

        # exception after the ticket has left BOARD.BLOCKED.

        owned["transition_from"] = "DONE"

    new_state = patch_state(docs["state"].text_norm, owned)

    # Routing after a structural move must not walk over a hard stop: a

    # safety-valve or user WAIT is preserved, never replaced by a fresh pick.

    # Unblock also re-routes, because moving a line back into ## TODO changes

    # the topmost-workable order the neutral state's next_action points at.

    from .router import route_next


    if action in ("block", "block-for", "unblock") and not str(

        state.get("next_action") or ""

    ).startswith("WAIT:"):

        _neutral = state.get("task") in (None, "none") and not any(

            t["section"] == "## DOING" for t in parse_board(new_board)["tickets"].values()

        )

        if _neutral or is_active_block:

            # CORE-003: settle the stop reason BEFORE routing, so the router

            # reads the same state that will be persisted and the two cannot

            # disagree about whether the loop is goal-blocked.

            new_state = _settle_stop_reason(new_state, new_board, agent)

            routed = route_next(new_state, new_board, current_agent=agent)

            if routed.get("ok"):

                new_state = patch_state(new_state, {"next_action": routed["action"]})

    else:

        new_state = _settle_stop_reason(new_state, new_board, agent)


    planned_detail_events = (

        {event} if is_active_block and docs.get("_log_detail_targets") else set()

    )

    errors = validate_texts(

        new_state,

        new_board,

        new_log,

        current_agent=agent,

        sealed_events=docs["_history"],

        planned_detail_events=planned_detail_events,

    )

    if errors:

        return _refuse(

            "VALIDATION_FAILED", "proposed state fails fast validation: " + "; ".join(errors[:5])

        )


    # T-461: a reblock keeps the original blocker bytes recoverable. The
    # archive is a first-write target, so a partial or repeated plan can never
    # overwrite one preimage with another.
    reblock_targets = []
    if action == "reblock":
        reblock_targets.append(
            TargetPlan(
                path=reblock_target_rel,
                role="report",
                content=reblock_archive,
                before_hash="",
                after_hash=reblock_prior_sha,
            )
        )

    targets = [

        *_log_targets(docs, new_log),

        *compaction_targets,

        _target(docs["board"], ".saipen/BOARD.md", "board", new_board),

        _target(docs["state"], ".saipen/STATE.md", "state", new_state),

        *reblock_targets,

    ]

    operation_meta = {

        "operation": "ticket_move",

        "action": action,

        "ticket": ticket_id,

        "blocked_on": blocked_on,

    }

    result_data = {

        "ok": True,

        "code": "BLOCKED_FOR" if action == "block-for" else action.upper(),

        "ticket": ticket_id,

        "blocked_on": blocked_on,

        "event_id": f"E-{event}",

    }

    if action == "reblock":

        operation_meta["blocker_class"] = requested

        operation_meta["prior_blocker_sha256"] = reblock_prior_sha

        result_data.update(

            {

                "code": "REBLOCKED",

                "blocker_class": requested,

                "blocker": new_blocker,

                "prior_blocker_sha256": reblock_prior_sha,

                "archive": reblock_target_rel,

            }

        )

    if action == "unblock" and unblock_classification:

        result_data["unblock_classification"] = unblock_classification

    return build_plan(

        "ticket_move",

        agent,

        _identity(root),

        operation_meta,

        _docs_preconditions(docs, "state", "board", "log"),

        targets,

        result_data,

        op_id=op_id,

    )


def _only_request_clauses_await(root: Path, source_gate: dict) -> bool:

    """True when the ONLY thing the coverage gate wants is the request's clause.


    That case is not a coverage problem at all: the request's clause is

    discharged by the Work's own verification evidence, so the honest refusal

    is the missing evidence, with the command that writes it.

    """

    from .intake import (
        REQUEST_KINDS,
        _read_contract,
        canonical_request_clause_text,
        is_compound_request,
        is_request_clause,
        read_body,
    )


    receipt = source_gate.get("receipt")

    if not receipt:

        return False

    unresolved = list((source_gate.get("coverage") or {}).get("unresolved") or [])

    if not unresolved:

        # A receipt whose contract has no clauses at all is the same case ONLY
        # when the body is one request, not a compound objective with several
        # discrete requirements: those need per-clause derivation, so no single
        # Work verification can settle them. Nothing is written to decide this.
        found = read_body(root, receipt)

        meta = found.get("meta") or {}

        contract = _read_contract(root, receipt) or {}

        body = found.get("body") or ""

        return bool(
            found.get("ok")
            and meta.get("source_kind") in REQUEST_KINDS
            and not contract.get("clauses")
            and not is_compound_request(body)
            and canonical_request_clause_text(
                receipt, body, meta.get("source_sha256", "")
            )
        )

    return all(is_request_clause(root, receipt, rid) for rid in unresolved)


def _verification_command(ticket_id: str) -> str:

    """The exact checkpoint that satisfies the verification-evidence gate.


    `log.verification_evidence` accepts a RUN event after the current VERIFY

    boundary carrying the PASS token and `conf: high`. That is a SHAPE, and

    printing the rule instead of the shape is what the field measured as a

    loop -- twice in one session, and twice more in this repository's own work.

    """

    return (

        f'saipen checkpoint RUN {ticket_id} "verify -> PASS [target: {ticket_id}] '

        f'conf: high -- <the command that ran and what it reported>"'

    )


#: The phases whose checkpoints fall after a VERIFY boundary, so a PASS written

#: there can count. Before VERIFY nothing written can.

_EVIDENCE_PHASES = frozenset({"VERIFY", "REVIEW", "SHIP"})


def _evidence_route(ticket_id: str, reason: str, phase: str | None) -> str | None:

    """The move that discharges a missing-verification refusal FROM `phase`.


    T-1380, measured by running the old route: finish from BUILD answered

    `no current-cycle VERIFY boundary` with the PASS checkpoint, the checkpoint

    succeeded, and the refusal came back byte-identical -- evidence counts only

    after the boundary, and BUILD has none. Before the cycle exists the move is

    the phase edge; inside it, the evidence shape.

    """

    from .log import NO_VERIFY_BOUNDARY


    if reason == NO_VERIFY_BOUNDARY and phase not in _EVIDENCE_PHASES:

        return phases.forward_route(phase, ticket_id)

    return _verification_command(ticket_id)


def closure_request_error(

    closure_mode: str | None,

    closure_cohort: str | None,

    implementation_source: str | None,

    closure_paths,

    invalidation_evidence: str | None = None,

) -> str | None:

    """Why this closure request is malformed, or None (CORE-003).


    ONE grammar check, evaluated BEFORE any plan is built so every refusal is

    zero-write. It is separate from the resolver on purpose: "you did not name

    an authority" and "the authority you named is not published" are different

    findings and an agent has to be able to tell them apart.

    """

    mode = (closure_mode or DEFAULT_CLOSURE_MODE).strip()

    if mode not in CLOSURE_MODES:

        return f"closure_mode {closure_mode!r} is outside {'|'.join(CLOSURE_MODES)}"

    if mode == "superseded_verified":

        return (

            "closure_mode superseded_verified is written only by `saipen ticket "

            "supersede T-OLD --by T-NEW --evidence E-### --authority SRC-###`"

        )

    if mode == "external_implementation":

        return (

            "closure_mode external_implementation is written only by `saipen "

            "ticket resolve-external <T-###> --authority lineage-<32hex> "

            "--implementation T-###@<commit> --reason <CLASS> --run <command>`; "

            "`ticket done` can never claim local implementation for externally "

            "implemented work"

        )

    # T-406: the same paired grammar every other authority-bearing mode has.

    # `finding_invalidated` asserts that no delta was owed, which is a claim

    # about the world and needs the event that established it -- a mode that

    # could be closed on a hunch would be the weakest provenance the engine

    # can write.

    #

    # Checked BEFORE the per-mode requirements on purpose. A caller who passed

    # --invalidated-by with the wrong mode made one specific mistake, and

    # answering "you forgot --implementation-source" instead would send them

    # off to satisfy a requirement they never had. Measured: that ordering is

    # what made the first version of this gate refuse `inherited_verified` for

    # the wrong reason.

    invalidation = (invalidation_evidence or "").strip()

    if mode != "finding_invalidated" and invalidation:

        return (

            f"--invalidated-by is only valid with closure_mode finding_invalidated, "

            f"not {mode}; run: saipen ticket done <T-###> --closure-mode {mode}"

        )

    if invalidation and not re.fullmatch(r"E-\d+", invalidation):

        return f"invalidation_evidence {invalidation!r} is not an E-### identity"

    if mode == "finding_invalidated" and not invalidation:

        return (

            "closure_mode finding_invalidated requires --invalidated-by E-###: the "

            "event that disproved this ticket's premise is what closes it, and it "

            "must be named rather than asserted"

        )

    if mode == "inherited_verified" and not (implementation_source or "").strip():

        return (

            "closure_mode inherited_verified requires --implementation-source "

            "<release:<id>|T-###|SRC-###>: a closure that adds no implementation "

            "must name the durable authority that published it"

        )

    if mode != "inherited_verified" and (implementation_source or "").strip():

        return (

            f"--implementation-source is only valid with closure_mode "

            f"inherited_verified, not {mode}"

        )

    if mode == "cohort" and not (closure_cohort or "").strip():

        return (

            "closure_mode cohort requires --closure-cohort C-###: a closure_cohort "

            "authority is what owns the deferred publication"

        )

    if mode != "cohort" and (closure_cohort or "").strip():

        return (

            f"--closure-cohort is only valid with closure_mode cohort, not {mode}; "

            f"run: saipen ticket done <T-###> --closure-mode {mode}"

        )

    if (closure_cohort or "").strip() and not _COHORT_ID_RE.fullmatch(closure_cohort.strip()):

        return f"closure_cohort {closure_cohort!r} is not a C-### identity"

    paths = [str(x).strip() for x in (closure_paths or []) if str(x).strip()]

    if mode == "cohort" and not paths:

        return (

            "closure_mode cohort requires --paths: the shared worktree paths "

            "this member attributes to the batch are the cohort's scope"

        )

    if mode != "cohort" and paths:

        # T-1377: measured twice in the field -- the refusal named the rule and

        # the sessions retried the same line. The corrected command is one

        # deletion away, so it is printed.

        return (

            f"--paths is only valid with closure_mode cohort, not {mode}; "

            f"run: saipen ticket done <T-###> --closure-mode {mode}"

        )

    return None


#: A BUILD record that states plainly it carried no implementation delta.

#: Measured on this repository: `RUN: build -> implementation_delta none: ...`

#: (T-6, E-73) is the established sentence, and a ticket closed as `own_patch`

#: on top of it asserted an implementation patch that does not exist.

_NO_DELTA_BUILD_RE = re.compile(r"implementation_delta\s+none", re.IGNORECASE)


def _closure_publication_state(root: Path, ticket_id: str) -> str:

    """`published` or `pending` for this Work's own delta (T-1866).


    ONE owner for the question -- `closure.publication_state` -- so the DONE

    line and the harvest resolver can never disagree about the same ticket.

    An unreadable answer degrades to `pending`, which is the value that makes

    a reader check before inheriting.

    """

    try:

        from . import closure as _closure_module


        return _closure_module.publication_state(root, ticket_id)

    except (OSError, ValueError, ImportError):

        return "pending"


def no_delta_build_events(ticket_id: str, events) -> list[dict]:

    """This ticket's BUILD records that declared no implementation delta."""

    found = []

    for event in events:

        text = str(event.get("text") or "")

        if (

            event.get("ticket") == ticket_id

            and "build" in text.lower()

            and _NO_DELTA_BUILD_RE.search(text)

        ):

            found.append(event)

    return found


def latest_build_declares_no_delta(ticket_id: str, events) -> bool:

    """Whether this ticket's most recent BUILD record declared no delta (T-1781).


    A BUILD record is an event of the ticket whose text opens with `build`

    (after an optional `RUN:`). Only the latest one describes the patch the

    closure asserts: an earlier no-delta BUILD superseded by a real one is

    history, not the current claim.

    """

    builds = [

        event

        for event in events

        if event.get("ticket") == ticket_id

        and re.match(r"(?:RUN:\s*)?build\b", str(event.get("text") or ""), re.IGNORECASE)

    ]

    return bool(builds) and bool(_NO_DELTA_BUILD_RE.search(str(builds[-1].get("text") or "")))


def _plan_finish_ticket(

    root: Path,

    ticket_id: str,

    agent: str,

    now: str,

    utc: str,

    digest_text: str | None = None,

    digest_done: str | None = None,

    digest_awaiting: str | None = None,

    prefix_run: str | None = None,

    closure_mode: str | None = None,

    closure_cohort: str | None = None,

    implementation_source: str | None = None,

    closure_paths=None,

    invalidation_evidence: str | None = None,

    dry_run: bool = False,

) -> OperationPlan | Result:

    """PLAN the ONE atomic ticket-closure operation (NITRO dogfood III).


    Closing a ticket is a cross-file transaction, not choreography: the split

    `transition state; move board ticket; repair next_action` leaves BOARD

    DONE[x] while STATE still names the ticket in a ticket-bearing phase --

    the exact corruption reproduced in DOGFOOD III. ONE OperationPlan owns:


    LOG:   ticket completion event (and, for a release closure, ONE truthful

           RUN event emitted immediately before it -- `prefix_run`, T-994 /

           Р вЂ™Р’В§ 15 -- so the release evidence is written by the SAME canonical

           LOG machinery, never a second writer, and the journal carries a

           single LOG target recovery can verify)

    BOARD: DOING -> DONE, [/] -> [x]

    STATE: phase -> DONE, task -> none, transition_from -> SHIP (the ACTUAL

           previous phase), last_event -> completion event, updated, agent

    NEXT:  computed from the resulting proposed state by the shared router.


    GATE PRECONDITION (NITRO dogfood IV, T-602): the ordinary ticket

    completion requires the ticket to have actually passed its required

    gates -- STATE.phase MUST be SHIP, STATE.task MUST be the ticket, and

    exactly one BOARD.DOING MUST be the ticket. From SCOUT/BUILD/VERIFY/

    REVIEW the finish REFUSEs ILLEGAL_PHASE with zero canonical bytes

    written. `transition_from` records the ACTUAL previous phase -- never a

    fabricated legal-looking DONE source. The SHIP gate cannot be skipped by

    laundering the phase history into a legal-looking final STATE.


    Required preconditions: exactly one BOARD.DOING, STATE.task == that

    ticket, ticket identity matches. No split-state window exists.

    """

    op_id = "finish-" + uuid4_hex()

    # CORE-003: the closure GRAMMAR is checked before the project is even

    # read, so a malformed request cannot touch the filesystem at all.

    _grammar = closure_request_error(

        closure_mode, closure_cohort, implementation_source, closure_paths,

        invalidation_evidence,

    )

    if _grammar is not None:

        # T-1377: the grammar sentence already knows the corrected command;

        # carrying it in the machine field is what a weak model can act on.

        route = None

        if "; run: " in _grammar:

            route = (

                _grammar.split("; run: ", 1)[1].strip().replace("<T-###>", ticket_id or "<T-###>")

            )

        return _refuse(

            "VALIDATION_FAILED", _grammar, ticket=ticket_id, canonical_next_command=route

        )

    if (root / ".saipen" / "STORES.json").exists() or (

        root / ".saipen" / "STORAGE_REGISTRY.json"

    ).exists():

        from .storage_artifacts import validate_storage


        findings = validate_storage(root)

        if findings:

            return _refuse(findings[0]["code"], findings[0]["detail"], ticket=ticket_id)

    _mode = (closure_mode or DEFAULT_CLOSURE_MODE).strip()

    _cohort_id = (closure_cohort or "").strip()

    _impl_source = (implementation_source or "").strip()

    _invalidation = (invalidation_evidence or "").strip().upper()

    _paths = [str(x).strip().replace("\\", "/") for x in (closure_paths or []) if str(x).strip()]

    docs, state, board, log_tail = _read(root)

    # T-37 (vacterro-saiwebsite improve 20261013-1 IMP-003): an `own_patch`

    # closure asserts THIS ticket's implementation patch. When the ticket's

    # own BUILD recorded `implementation_delta none`, no such patch exists and

    # the closure is a provenance lie -- measured live: a no-delta fixture

    # ticket closed FINISHED under `own_patch` with no refusal of any kind.

    # The BUILD record is machine-grammar and sits in the LOG, so the check

    # reads it rather than trusting the declared mode. The refusal names the

    # two modes that fit a no-delta closure, so a weak model can act on it.

    # T-1781: the LATEST BUILD record decides; a no-delta BUILD that a later

    # BUILD with a real patch superseded no longer refuses own_patch.

    if _mode == "own_patch" and latest_build_declares_no_delta(

        ticket_id, docs["_history"].events

    ):

        return _refuse(

            "VALIDATION_FAILED",

            "closure_mode own_patch asserts this ticket's own implementation "

            "patch, but its BUILD recorded implementation_delta none; close with "

            "saipen ticket done <T-###> --closure-mode inherited_verified "

            "--implementation-source <T-###|SRC-###|release:<id>>, or "

            "saipen ticket done <T-###> --closure-mode cohort --closure-cohort "

            "C-### --paths <p1,p2>",

            ticket=ticket_id,

        )

    # T-1866 / SRC-295 F-03: an `own_patch` DONE used to say nothing about

    # whether its delta was PUBLISHED, so the line read as "shipped" while the

    # implementation files were still modified in the worktree (measured: a

    # ticket closed FINISHED, git status still dirty fifteen minutes later).

    # The truth is derived, never requested -- the same committed release

    # evidence `closure._resolve_work` trusts -- and written onto the DONE line

    # so a reader can tell an inheritable closure from one awaiting release.

    # Deliberately NOT a refusal: publication is blocked here for reasons a

    # ticket does not own (a foreign staged batch in the shared index today),

    # and refusing would turn every closure into an operator obligation.

    _publication_state = (

        _closure_publication_state(root, ticket_id) if _mode == "own_patch" else ""

    )

    # T-1162: a short BOARD title cannot close Work whose authoritative

    # source still has missing, corrupt, or uncovered clauses. This gate

    # rereads the original body and verifies its digest; model memory and a

    # green umbrella ticket are not closure evidence.

    from .retirement import non_work_event


    if non_work_event(ticket_id, docs["_history"].events):

        return _refuse(

            "TICKET_NOT_WORKABLE",

            f"{ticket_id} is INVALID_INVOCATION and cannot claim implementation DONE",

            ticket=ticket_id,

        )

    from .intake import plan_request_clause_closure, work_closure_gate


    _request_closure = None

    source_gate = work_closure_gate(root, ticket_id)

    if not source_gate.get("ok") and source_gate.get("code") == "SOURCE_UNRESOLVED":

        # T-1379 / SAIHANDOFF AGENT_DRIFT: the request's own clause is
        # discharged by the Work's own verification evidence, here, at the one
        # moment both exist -- but as PLAN TARGETS inside this ONE journaled
        # finish transaction. Writing the Source first (the old
        # `discharge_request_clauses` call) seeded contract/coverage bytes even
        # when this finish then refused or was only a dry run.
        from .log import verification_evidence


        proven, reason = verification_evidence(ticket_id, docs["_history"].events)

        if proven:

            _request_closure = plan_request_clause_closure(

                root,

                ticket_id,

                evidence=f"{ticket_id} closed with verification evidence in LOG: {reason[:400]}",

                verification=(

                    f"the Work this request created reached its own verification gate; "

                    f"see the {ticket_id} VERIFY cycle in .saipen/LOG.md"

                ),

            )

            if not _request_closure.get("ok"):

                return _refuse(

                    _source_refusal_code(_request_closure, "SOURCE_UNRESOLVED"),

                    "request clause closure could not be planned: "

                    + str(_request_closure.get("detail") or _request_closure),

                    ticket=ticket_id,

                    receipt=(_request_closure.get("receipt") if isinstance(_request_closure, dict) else None),

                    canonical_next_command=(

                        _request_closure.get("canonical_next_command")

                        if isinstance(_request_closure, dict)

                        else None

                    ),

                )

            source_gate = _request_closure.get("gate") or source_gate

            if not source_gate.get("ok") and closure_mode is not None and not dry_run:

                # Mixed source: the Work's own proof settles the request's OWN
                # clause even though this finish will still refuse for a
                # derived/foreign clause. Settlement is a real effect of the
                # evidence this Work produced, not part of the refusing
                # transaction; the ledger records it before the refusal, and
                # a dry run or a non-own_patch closure never writes it.
                from .intake import discharge_request_clauses

                settled = discharge_request_clauses(

                    root,

                    ticket_id,

                    evidence=f"{ticket_id} closed with verification evidence in LOG: {reason[:400]}",

                    verification=(

                        f"the Work this request created reached its own verification gate; "

                        f"see the {ticket_id} VERIFY cycle in .saipen/LOG.md"

                    ),

                )

                if settled:

                    source_gate = work_closure_gate(root, ticket_id)

                    _request_closure = None

        elif _only_request_clauses_await(root, source_gate):

            # T-1377: name the ROOT cause, not the symptom. The coverage is not

            # what is missing here -- the Work's own verification evidence is,

            # and once it exists this gate settles the request's clause itself.

            # Answering SOURCE_UNRESOLVED sent the model to a ledger it cannot

            # edit instead of to the checkpoint it can write.

            return _refuse(

                "INCOMPLETE_TICKET",

                f"finish requires explicit verification evidence for ticket {ticket_id} "

                f"(got: {reason}); the linked request's own clause is settled from it",

                ticket=ticket_id,

                receipt=source_gate.get("receipt"),

                canonical_next_command=_evidence_route(ticket_id, reason, state.get("phase")),

            )

    if not source_gate.get("ok"):

        # T-1403: a repairable closure refusal must NAME a finite executable

        # route, from current source-clause truth -- never prose and never a

        # hardcoded code->block. The router consults the SAME decision owner

        # (`closure_readiness`) before it emits a finish route, so this refusal

        # and that gate can never disagree.

        try:

            from .closure_readiness import closure_readiness


            _route = closure_readiness(root, ticket_id).get("canonical_next_command")

        except Exception:

            _route = None

        return _refuse(

            _source_refusal_code(source_gate, "SOURCE_UNRESOLVED"),

            f"source coverage gate for {ticket_id}: {source_gate}",

            ticket=ticket_id,

            receipt=source_gate.get("receipt"),

            unresolved=(source_gate.get("coverage") or {}).get("unresolved"),

            canonical_next_command=_route,

        )

    # SELF-ownership gate (second-wave P0): finishing a ticket is THE active

    # mutation -- it closes the DOING claim and rewrites STATE.agent.

    _guard = _active_claim_refusal(state, docs["board"].text_norm, agent, ticket_id=ticket_id)

    if _guard is not None:

        return _guard

    if board["errors"]:

        return _refuse(

            "VALIDATION_FAILED",

            "BOARD parse error(s): " + "; ".join(board["errors"][:3]),

            ticket=ticket_id,

        )

    tickets = board["tickets"]

    if ticket_id not in tickets:

        return _refuse("TICKET_NOT_FOUND", f"{ticket_id} not on the board", ticket=ticket_id)

    ticket = tickets[ticket_id]

    if ticket["section"] != "## DOING" or ticket["checkbox"] != "/":

        return _refuse(

            "ILLEGAL_TICKET_LIFECYCLE",

            f"finish accepts only a ## DOING [/] ticket; "

            f"{ticket_id} is {ticket['section']} "

            f"[{ticket['checkbox']}]",

            ticket=ticket_id,

        )

    doing = [t for t in tickets.values() if t["section"] == "## DOING"]

    if len(doing) != 1:

        return _refuse(

            "ACTIVE_TICKET_MISMATCH",

            f"finish needs exactly one ## DOING ticket, found {len(doing)}",

            ticket=ticket_id,

        )

    if state.get("task") != ticket_id:

        return _refuse(

            "ACTIVE_TICKET_MISMATCH",

            f"STATE.task={state.get('task')} != finished ticket {ticket_id}",

            ticket=ticket_id,

        )


    prev_phase = state.get("phase") or "DONE"


    # GATE: the canonical closure is SHIP -> DONE (CORE section 1.6). A

    # ticket may only be closed after its required gates (SCOUT/BUILD/VERIFY/

    # REVIEW/SHIP) actually ran in a legal path. The DFA makes SHIP reachable

    # only from REVIEW, and every transition is journaled, so requiring

    # phase == SHIP here IS the gate proof. Refusing from any earlier phase

    # with zero canonical bytes written is what makes skipped gates

    # mechanically impossible (NITRO dogfood IV, T-602). This gate runs

    # BEFORE the verification-evidence check: an unfinished phase chain is

    # the primary violation, so ILLEGAL_PHASE wins over INCOMPLETE_TICKET

    # from any phase before SHIP.

    if prev_phase != "SHIP":

        return _refuse(

            "ILLEGAL_PHASE",

            f"finish requires phase SHIP (the canonical closure edge "

            f"SHIP -> DONE); actual phase {prev_phase} cannot close a ticket "

            "without its required REVIEW/SHIP gates. Run the ticket through "

            "REVIEW then SHIP first; the gates cannot be skipped by "

            "laundering the phase history",

            ticket=ticket_id,

            phase=prev_phase,

            # T-1380, measured live: a session in REVIEW ran `ticket done`

            # twice. The sentence says which gates are missing; this says which

            # command supplies the next one -- the DFA's forward edge out of the

            # phase the ticket is actually in, because REVIEW can send Work back

            # to BUILD and `transition REVIEW` is not an edge from there.

            canonical_next_command=phases.forward_route(prev_phase, ticket_id),

        )

    closure_from = prev_phase  # the ACTUAL phase: SHIP.


    # Attempt gate (T-1148): completion authority belongs to the Work's

    # verification chain, not to a live episode. An open attempt must be

    # closed (normally `candidate`) BEFORE the ticket can finish, so the

    # producing episode's claim and the Work's admission stay two separate,

    # ordered facts.

    if state.get("attempt"):

        return _refuse(

            "INCOMPLETE_TICKET",

            f"attempt {state.get('attempt')} is still open on {ticket_id} -- "

            "close it (result candidate, stop completed_execution) before "

            "completion; the producer's live episode must not close the Work",

            ticket=ticket_id,

        )


    # CORE-002 (audit ed1f86e8): writer-side finish must apply the SAME

    # ticket-level admission rule full validation applies. The producing

    # candidate attempt needs a VERIFY boundary AFTER its close; a later

    # non-candidate attempt must not erase that obligation. Without this, the

    # CLI can commit a DONE the validator then rejects, or a later interrupted

    # attempt can make an invalid completion appear conformant.

    try:

        from . import attempt as _attempt_mod


        _hist_events = docs.get("_history").events if docs.get("_history") else ()

        _att_records, _att_errors = _attempt_mod.build_attempts(_hist_events)

        if _att_errors:

            return _refuse(

                "VALIDATION_FAILED",

                "LOG carries malformed attempt history; run tools/validate.py: "

                + "; ".join(_att_errors[:3]),

                ticket=ticket_id,

            )

        _adm_err = _attempt_mod.ticket_admission_error(ticket_id, _att_records, _hist_events)

        if _adm_err:

            return _refuse(

                "INCOMPLETE_TICKET",

                _adm_err,

                ticket=ticket_id,

            )

    except Exception:

        # Attempt admission is a gate, not a substitute for the rest of the

        # closure; a failure to derive it must refuse rather than silently

        # bypass admission authority.

        return _refuse(

            "VALIDATION_FAILED",

            f"cannot derive attempt admission for {ticket_id}; run "

            "tools/validate.py before completing",

            ticket=ticket_id,

        )


    # Verification-evidence gate (T-602, closure-evidence): with the phase

    # chain complete, the ticket still needs explicit verification evidence

    # in the LOG for the current cycle (a VERIFY boundary plus a PASS).

    # T-1014: reuse the snapshot `_read` already captured for the SAME

    # evidence the plan was validated against.

    from .log import verification_evidence


    history_events = docs["_history"].events

    ok, reason = verification_evidence(ticket_id, history_events)

    if not ok:

        return _refuse(

            "INCOMPLETE_TICKET",

            f"finish requires explicit verification evidence for ticket {ticket_id} (got: {reason})",  # noqa: E501

            ticket=ticket_id,

            canonical_next_command=_evidence_route(ticket_id, reason, prev_phase),

        )

    regression_problem = _regression_gate(docs, ticket_id)

    if regression_problem is not None:

        return _refuse(

            "INCOMPLETE_TICKET",

            f"finish: {regression_problem}",

            ticket=ticket_id,

        )


    acceptance_problem = _acceptance_gate(docs, ticket_id)

    if acceptance_problem is not None:

        return _refuse("INCOMPLETE_TICKET", f"finish: {acceptance_problem}", ticket=ticket_id)


    # A parent parked by `ticket block-for` owns the continuation after this

    # child closes. The relation is read from BOARD authority, never inferred

    # from prose or queue order. It is consumed below in the SAME journaled

    # finish transaction, so no unrelated ticket can take the single DOING

    # seat between child completion and parent resumption.

    resume_parent = continuation_parent(tickets, ticket_id, require_done=False)


    # T-1436: DEPENDENCY COMPLETION IS NOT A CLAIM EVENT. A parent resumed by

    # its child's closure may retain a live claim ONLY when the actor closing

    # the child NOW is mechanically proven to be the SAME host session the

    # reservation names -- the saved claim_session binding equals this

    # process's binding. Anything else (a different session, no saved binding,

    # no provable binding) restores the Work WITHOUT any claim: the previous

    # owner stays historical attribution in the resume LOG line, and the seat

    # is adopted explicitly by whoever actually resumes the Work. The old

    # behaviour wrote `owner` + a fresh `claim_time` with no session write,

    # so a dead window's name carried a fresh 15-minute FOREIGN_LIVE window

    # and every other agent got WAIT_FOREIGN_OWNER for a session that never

    # reclaimed the seat (measured E-7715/E-7716).

    resume_claim_mode = None

    resume_previous_owner = None

    finisher_binding = None

    if resume_parent is not None:

        _parent_fields = resume_parent.get("fields", {})

        resume_previous_owner = str(_parent_fields.get("owner") or "").strip() or None

        _saved_binding = str(_parent_fields.get("claim_session") or "").strip() or None

        finisher_binding = host_session_binding(root)

        if _saved_binding and finisher_binding and _saved_binding == finisher_binding:

            resume_claim_mode = "refresh"

        else:

            resume_claim_mode = "clear"


    # One LOG completion event naming the ACTUAL closure phase -- the event

    # is the provenance that the gate chain actually ended at SHIP.

    # T-1866: an own_patch closure also records, in the SAME event, whether its

    # delta is out and -- when it is not -- the one command that publishes it.

    # A state without a route is the dead end this audit's F-03 describes.

    _completion_detail = f"ticket finished via SAIOPS -- completion (from {prev_phase})"

    if isinstance(source_gate, dict) and source_gate.get("accepted_body_loss"):

        _lost_ids = ",".join(
            str(item.get("receipt") or "")
            for item in source_gate["accepted_body_loss"]
            if item.get("receipt")
        )
        if _lost_ids:
            _completion_detail += f"; accepted_body_loss {_lost_ids}"

    if _publication_state:

        _completion_detail += f"; publication_state {_publication_state}"

        if _publication_state == "pending":

            _completion_detail += "; " + PUBLICATION_RELEASE_ROUTE

    if prefix_run:

        # ONE truthful RUN event emitted immediately before the completion

        # event, both through the canonical LOG builder (T-994 / Р вЂ™Р’В§ 15). The

        # journal then carries a SINGLE LOG target whose after-bytes recovery

        # can verify -- a second sequential LOG target would defeat per-target

        # before/after classification.

        run_event, run_line = _producer_event(

            docs,

            log_tail,

            "RUN",

            prefix_run,

            ticket=ticket_id,

            agent=agent,

            now=now,

            op_id=op_id,

        )

        event, line = _producer_event(

            docs,

            run_event,

            "DEC",

            _completion_detail,

            ticket=ticket_id,

            agent=agent,

            now=now,

            op_id=op_id,

        )

        new_log = docs["log"].text_norm.rstrip("\n") + "\n" + run_line + "\n" + line + "\n"

    else:

        event, line = _event_line(

            docs,

            log_tail,

            "DEC",

            ticket_id,

            agent,

            _completion_detail,

            now,

            op_id,

        )

        new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"


    if resume_parent is not None:

        parent_id = resume_parent["id"]

        resume_detail = f"blocked parent resumed after dependency {ticket_id} reached DONE"

        if resume_claim_mode == "clear":

            resume_detail += (

                "; dependency completion is not a claim event -- no live claim restored"

            )

            if resume_previous_owner:

                resume_detail += (

                    f"; previous owner {resume_previous_owner} is historical "

                    "attribution only and the seat must be claimed explicitly"

                )

        event, resume_line = _producer_event(

            docs,

            event,

            "DEC",

            resume_detail,

            ticket=parent_id,

            agent=agent,

            now=now,

            op_id=op_id,

        )

        new_log = new_log.rstrip("\n") + "\n" + resume_line + "\n"


    # CORE-003: closure PROVENANCE. `inherited_verified` is the mode that

    # closes without a personal patch, so its named authority must resolve to

    # an ACTUAL durable publication -- one strict resolver, shared with the

    # validator, that never trusts a bare DONE and refuses cycles.

    _registry_text = None

    if _mode == "inherited_verified":

        from .closure import resolve_implementation_source


        _verdict = resolve_implementation_source(root, _impl_source)

        if not _verdict.ok:

            return _refuse("VALIDATION_FAILED", _verdict.detail, ticket=ticket_id)

    if _mode == "finding_invalidated":

        # T-406 / T-1795: same discipline, cheaper source of truth. The disproof

        # is already in this project's own LOG because the agent had to record it

        # there to do anything else with it -- there is no second place it could

        # have been smuggled into. Semantics enforced: structured disproof required.

        _bad = invalidation_error(

            docs["_history"].events,

            _invalidation,

            ticket_id=ticket_id,

        )

        if _bad is not None:

            code = (

                "PREMISE_NOT_DISPROVEN"

                if _bad.startswith("PREMISE_NOT_DISPROVEN")

                else "VALIDATION_FAILED"

            )

            return _refuse(code, _bad, ticket=ticket_id)

    if _mode == "cohort":

        # Membership is DURABLE authority, not a BOARD adjective: the registry

        # write is a TARGET of this same journaled closure, so a ticket can

        # never claim a cohort the registry has never heard of.

        from . import closure as _closure


        try:

            _registry = _closure.read_registry(root)

        except (OSError, ValueError) as exc:

            return _refuse(

                "VALIDATION_FAILED", f"cohort registry is unreadable: {exc}", ticket=ticket_id

            )

        _existing = (_registry.get("cohorts") or {}).get(_cohort_id) or {}

        if "reconciliation" in _existing or "publication_successor" in _existing:

            return _refuse("VALIDATION_FAILED", "reconciled cohort membership is frozen; "

                           "use a new reviewed batch", ticket=ticket_id)

        if _existing.get("publication_status") == "shipped":

            return _refuse(

                "VALIDATION_FAILED",

                f"cohort {_cohort_id} is already published; a new member cannot "

                f"join a shipped batch -- open a new cohort",

                ticket=ticket_id,

            )

        try:

            _path_hashes = _closure.hash_paths(root, _paths)

        except FileNotFoundError as exc:

            return _refuse(

                "SOURCE_SCOPE_MISSING",

                f"cohort path {exc.args[0]!r} is missing from the worktree; a "

                f"cohort binds the LIVE shared bytes",

                ticket=ticket_id,

            )

        _registry = _closure.upsert_member(

            _registry,

            _cohort_id,

            ticket_id,

            paths=_path_hashes,

            verification=str(ticket["fields"].get("verify", "")),

            closed_at=utc,

            agent=agent,

        )

        try:

            _closure.cohort_scope(_registry["cohorts"][_cohort_id])

        except ValueError as exc:

            return _refuse("VALIDATION_FAILED", str(exc), ticket=ticket_id)

        _registry_text = _closure.render_registry(_registry)


    compaction_ids = [ticket_id]

    if resume_parent is not None:

        compaction_ids.append(resume_parent["id"])


    def _propose_closed(board: str) -> str:

        # BOARD: DOING -> DONE, [/] -> [x], preserve all other fields.

        closed = _move_ticket(board, ticket_id, "## DONE", "[x]", "done", "", enforce_cap=False)

        closed = _set_closure_fields(

            closed,

            ticket_id,

            mode=_mode,

            cohort=_cohort_id,

            implementation_source=_impl_source,

            paths=_paths,

            invalidation=_invalidation,

            publication_state=_publication_state,

            enforce_cap=False,

        )

        if resume_parent is not None:

            parent_tid = resume_parent["id"]

            closed = _move_ticket(

                closed, parent_tid, "## DOING", "[/]", "resume", "", enforce_cap=False

            )

            remove_fields = [

                "blocker",

                "blocker_scope",

                "blocked_on",

                "resume_phase",

                "resume_transition_from",

            ]

            if resume_claim_mode == "refresh":

                # The SAME mechanically-proven live session that the

                # reservation names is closing the child now -- its lease is

                # current, so the seat is retained and re-bound to it.

                claim_fields = {

                    "owner": agent,

                    "claim_time": utc,

                    "claim_session": finisher_binding,

                }

            else:

                # No proven live claim: the parent returns UNCLAIMED. A

                # half-pair (owner or claim_time alone) is INVALID, so all

                # three claim fields leave together; the previous owner is

                # preserved as historical attribution in the resume event.

                claim_fields = {}

                remove_fields += [

                    "owner",

                    "claim_time",

                    "claim_session",

                    "claim_run",

                    "claim_generation",

                ]

            closed = _ticket_fields_in_place(

                closed,

                parent_tid,

                claim_fields,

                remove=tuple(remove_fields),

                enforce_cap=False,

            )

        return closed


    try:

        projected = _project_board_mutation(

            root,

            docs["board"].text_norm,

            _propose_closed,

            compaction_ids,

            op_id=op_id,

            event_id=f"E-{event}",

            reason=(

                "existing/proposed oversized BOARD record requires canonical ticket "

                "completion update"

            ),

        )

    except ValueError as exc:

        return _refuse("VALIDATION_FAILED", str(exc), ticket=ticket_id)

    new_board = projected.board_text

    compaction_targets = list(projected.targets)


    # STATE: phase -> DONE, task -> none, transition_from -> the ACTUAL

    # previous phase (SHIP), and the next_action computed from the RESULTING

    # proposed state.

    _valve_wait = _tripped_consumer_valve_wait(root, state, str(state.get("next_action") or ""))

    if resume_parent is None:

        owned = {

            "phase": "DONE",

            "task": "none",

            "next_action": _valve_wait or "saipen continue",

            "transition_from": closure_from,

            "last_event": event,

            "updated": utc,

            "agent": agent,

        }

    else:

        parent_id = resume_parent["id"]

        parent_fields = resume_parent.get("fields", {})

        resume_phase = str(parent_fields.get("resume_phase", ""))

        resume_from = str(parent_fields.get("resume_transition_from", ""))

        owned = {

            "phase": resume_phase,

            "task": parent_id,

            "next_action": f"PHASE {resume_phase} {parent_id}",

            "transition_from": resume_from,

            "last_event": event,

            "updated": utc,

            "agent": agent,

        }

    new_state = patch_state(docs["state"].text_norm, owned)

    from .router import route_next


    if resume_parent is None:

        routed = route_next(new_state, new_board, current_agent=agent)

        candidate = str(routed.get("action") or "") if routed.get("ok") else ""

        reason = str(routed.get("reason") or "")

        if not candidate or candidate == "saipen continue":

            candidate = "saipen continue"

            reason = "maintain"

            wait = _CONVERGE_CONTINUE_WAIT

        else:

            wait = _CONVERGE_CREW_WAIT if reason == "crew-converge" else _CONVERGE_CONTINUE_WAIT

        # The closure itself changes STATE/BOARD/LOG and invalidates even a
        # CURRENT_PASS receipt. Persist the required refresh in the SAME plan:
        # a host deadline can then defer execution without losing the action.
        # A terminal failure still comes from the gate chain, never validation.
        from .conformance import STATUS_CURRENT_PASS, conformance_status

        receipt_status = conformance_status(root, gate="core")["status"]
        # A closure lands on DONE/none, where the persisted action is a route a

        # host re-dispatches. Store the gate chain's answer, never the raw one

        # (T-2083): a named repair replaces a refused route, and a terminal

        # refusal becomes a typed stop.

        projected = _project_route(

            root,

            {"ok": True, "action": candidate, "reason": reason},

            agent,

            fallback=candidate,

            wait=wait,

        )

        if (
            _mode == "own_patch"
            and receipt_status in (STATUS_CURRENT_PASS, "NOT_RUN", "VALIDATOR_VERSION_MISMATCH")
            and candidate == "saipen crew"
            and projected == "saipen crew"
        ):
            projected = "saipen validate"

        if _valve_wait:

            new_state = patch_state(new_state, {"next_action": _valve_wait})

        elif projected != "saipen continue":

            new_state = patch_state(new_state, {"next_action": projected})


    errors = validate_texts(

        new_state, new_board, new_log, current_agent=agent, sealed_events=docs["_history"]

    )

    if errors:

        return _refuse(

            "VALIDATION_FAILED",

            "proposed finish state fails fast validation: " + "; ".join(errors[:5]),

        )


    targets = [

        *_log_targets(docs, new_log),

        *compaction_targets,

        _target(docs["board"], ".saipen/BOARD.md", "board", new_board),

        _target(docs["state"], ".saipen/STATE.md", "state", new_state),

    ]

    # The cohort registry commits in the SAME journaled transaction as the

    # BOARD line that names it: membership and its claim are one fact.

    if _registry_text is not None:

        registry_doc = codec.read_document(root / ".saipen" / "kitchen" / "cohort_registry.json")

        targets.append(

            TargetPlan(

                ".saipen/kitchen/cohort_registry.json",

                "report",

                registry_doc.encode(_registry_text),

                _live_before(root, ".saipen/kitchen/cohort_registry.json", registry_doc),

                hash_bytes(registry_doc.encode(_registry_text)),

            )

        )

    # T-994 / Р вЂ™Р’В§ 16: the release closure OWNS the human digest. ship.md's

    # digest is a PLAN TARGET of the same journaled closure so a ship can

    # never report RELEASED with a stale/missing digest. Ordinary `ticket

    # done` passes no digest and stays LOG+BOARD+STATE only.

    if digest_text is not None:

        digest_doc = codec.read_document(root / ".saipen" / "kitchen" / "digest.md")

        targets.append(

            TargetPlan(

                ".saipen/kitchen/digest.md",

                "report",

                digest_doc.encode(digest_text),

                _live_before(root, ".saipen/kitchen/digest.md", digest_doc),

                hash_bytes(digest_doc.encode(digest_text)),

            )

        )

    if _request_closure:

        # The Source settlement is part of THIS closure, never a side write.

        targets.extend(_request_closure.get("targets") or [])

    final_state = parse_state(new_state)

    expected = {

        "ok": True,

        "code": "FINISHED",

        "ticket": ticket_id,

        "event_id": f"E-{event}",

        "phase": final_state.get("phase"),

        "task": final_state.get("task"),

        "next_action": final_state.get("next_action"),

        "transition_from": final_state.get("transition_from"),

    }

    if resume_parent is not None:

        expected["resumed_parent"] = resume_parent["id"]

    if digest_text is not None:

        expected["digest"] = str(root / ".saipen" / "kitchen" / "digest.md")

    return build_plan(

        "finish",

        agent,

        _identity(root),

        {"operation": "finish", "ticket": ticket_id},

        {

            **_docs_preconditions(docs, "state", "board", "log"),

            **((_request_closure or {}).get("preconditions") or {}),

        },

        targets,

        expected,

        op_id=op_id,

    )


_PREMISE_DISPROOF_RE = re.compile(

    r"\b("

    r"premise\s+(?:(?:is|was|were)\s+)?(?:therefore\s+)?(?:disproven|disproved|refuted|invalid(?:ated)?)|"

    r"premise-disproof|"

    r"premise\s+disproof|"

    r"disproven\s+premise|"

    r"disproved\s+premise|"

    r"refuted\s+premise|"

    r"invalidated\s+premise|"

    r"finding\s+(?:(?:is|was|were)\s+)?invalidated|"

    r"PREMISE-INVALIDATED|"

    r"INVALIDATION-EVIDENCE|"

    r"PREMISE-DISPROOF"

    r")\b",

    re.IGNORECASE,

)


@_state_guard

def invalidation_error(

    events,

    evidence_ref: str,

    *,

    ticket_id: str,

) -> str | None:

    """Why this premise-disproof cannot close `ticket_id`, or None (T-406 / T-1795).


    The cited event must exist in this project's LOG and belong to `ticket_id`'s

    own LOG chain. Furthermore, per T-1795 / SRC-255 semantic closure integrity:

    - Events recording blockers or waiting states (WAIT, BLOCKED, BLOCKED_EXTERNAL,

      WAIT_USER_DECISION, EXTERNAL_GATE_PENDING) are refused (R004).

    - Lifecycle transitions (transition to ...) are refused.

    - Events lacking a typed premise-disproof record or structured invalidation reason

      (e.g., mere preparation, progress, or unrelated checks) are refused with

      diagnostic code PREMISE_NOT_DISPROVEN (R003, R007).

    - Genuine typed premise disproof is accepted (R008).

    """

    text = str(evidence_ref or "").strip().upper()

    if not re.fullmatch(r"E-\d+", text):

        return f"invalidation evidence {evidence_ref!r} is not an exact canonical E-### event"

    number = int(text[2:])

    for event in events:

        if not isinstance(event, dict) or event.get("event") != number:

            continue

        if event.get("ticket") != ticket_id:

            return (

                f"E-{number} belongs to {event.get('ticket') or 'no ticket'}, not to "

                f"{ticket_id}: a premise disproof closes only the ticket it disproved"

            )

        taxonomy = str(event.get("taxonomy") or "").strip().upper()

        event_text = str(event.get("text") or "").strip()

        if taxonomy in ("WAIT", "BLOCKED") or re.search(

            r"\b(BLOCKED_EXTERNAL|WAIT_USER_DECISION|EXTERNAL_GATE_PENDING)\b",

            event_text,

            re.IGNORECASE,

        ):

            return (

                f"PREMISE_NOT_DISPROVEN: E-{number} records a blocker or waiting state "

                f"({taxonomy}: {event_text}), not a premise disproof; a requirement "

                f"blocked externally must not be closed under finding_invalidated"

            )

        if taxonomy == "RUN" and re.match(r"^transition\s+to\s+", event_text, re.IGNORECASE):

            return (

                f"PREMISE_NOT_DISPROVEN: E-{number} is a lifecycle transition "

                f"({event_text}), not a premise disproof"

            )

        if not _PREMISE_DISPROOF_RE.search(event_text):

            return (

                f"PREMISE_NOT_DISPROVEN: E-{number} ({taxonomy}: {event_text}) does not "

                f"record a structured premise disproof; same-ticket events recording "

                f"preparation, progress, or unrelated checks cannot close a ticket "

                f"under finding_invalidated"

            )

        return None

    return f"invalidation evidence E-{number} does not exist in this project's LOG"


@_state_guard

def finish_ticket(

    project_root: Path | str,

    ticket_id: str,

    agent: str,

    dry_run: bool = False,

    digest_text: str | None = None,

    digest_done: str | None = None,

    digest_awaiting: str | None = None,

    prefix_run: str | None = None,

    closure_mode: str | None = None,

    closure_cohort: str | None = None,

    implementation_source: str | None = None,

    closure_paths=None,

    invalidation_evidence: str | None = None,

) -> Result:

    """Atomically finish a ticket: LOG + BOARD + STATE in ONE journaled plan.

    The public `ticket done` semantics become this operation.


    The release closure passes `digest_text` so the human digest commits in

    the SAME journaled transaction as the ticket closure (T-994 / Р вЂ™Р’В§ 16), and

    `prefix_run` to emit its ONE truthful release RUN event through the same

    canonical LOG builder (Р вЂ™Р’В§ 15). The `digest_done` / `digest_awaiting` hints

    are reserved for the no-publish digest shape.

    """

    root = Path(project_root)

    now, utc = _now(), _utc_iso()

    plan = _plan_finish_ticket(

        root,

        ticket_id,

        agent,

        now,

        utc,

        digest_text=digest_text,

        digest_done=digest_done,

        digest_awaiting=digest_awaiting,

        prefix_run=prefix_run,

        closure_mode=closure_mode,

        closure_cohort=closure_cohort,

        implementation_source=implementation_source,

        closure_paths=closure_paths,

        invalidation_evidence=invalidation_evidence,

        dry_run=dry_run,

    )

    if isinstance(plan, Result):

        return plan

    if dry_run:

        return _render_plan(plan)

    applied = apply_plan(root, plan)

    if applied.ok:

        # T-2059: both public closure routes use one post-commit hook.

        _t2049_settlement_checkpoint(root, agent, ticket_id, plan.op_id)

    return applied


_COHORT_ID_RE = re.compile(r"C-\d+")


def _plan_bind_closed_cohort(root, ticket_id, agent, cohort_id, paths, now, utc):

    """Bind proved unpublished own_patch DONE without replaying its lifecycle."""

    from . import closure

    from .journal import hash_file_dependency, hash_tree_dependency, semantic_receipt_snapshot

    from .log import verification_evidence

    from .safeid import prove_inside


    if not re.fullmatch(r"T-\d+", ticket_id or ""):

        return _refuse("INVALID_ID", f"ticket {ticket_id!r}")

    problem = closure_request_error("cohort", cohort_id, None, paths)

    if problem:

        return _refuse("VALIDATION_FAILED", problem, ticket=ticket_id)

    checked_paths = []

    for raw in paths:

        rel = str(raw).replace("\\", "/")

        if any(ord(ch) < 32 or ord(ch) == 127 for ch in rel):

            return _refuse("VALIDATION_FAILED", "cohort path contains control characters")

        rel = rel.strip()

        parts = rel.split("/")

        if (":" in rel or rel.startswith("/") or any(part in ("", ".", "..") for part in parts)

                or parts[0].lower() in (".git", ".saipen")):

            return _refuse("VALIDATION_FAILED", f"cohort path {rel!r} is not a source path")

        try:

            resolved = prove_inside(root / rel, root, kind="cohort source")

            if resolved.relative_to(root.resolve()).parts[0].lower() in (".git", ".saipen"):

                raise ValueError("cohort source resolves into protocol or Git metadata")

        except (OSError, ValueError) as exc:

            return _refuse("VALIDATION_FAILED", str(exc), ticket=ticket_id)

        checked_paths.append(rel)

    paths = sorted(set(checked_paths))

    read_once = _read(root)

    docs, _state, board, _tail = read_once

    ticket = board["tickets"].get(ticket_id)

    if ticket is None:

        return _refuse("TICKET_NOT_FOUND", f"{ticket_id} not on the board", ticket=ticket_id)

    fields = ticket.get("fields") or {}

    if ticket["section"] != "## DONE" or ticket["checkbox"] != "x":

        return _refuse("ILLEGAL_TICKET_LIFECYCLE", "cohort binding requires DONE [x] Work")

    if fields.get("owner") != agent or not fields.get("claim_time"):

        return _refuse("VALIDATION_FAILED", "cohort binding requires the original canonical owner")

    if fields.get("closure_mode") not in ("own_patch", "cohort"):

        return _refuse("VALIDATION_FAILED", "only proved own_patch DONE may acquire a cohort")

    authority = semantic_receipt_snapshot(root)

    if authority.errors:

        return _refuse("CORRUPT_JOURNAL", "; ".join(authority.errors[:3]))

    finishes = {record["op_id"] for record in authority.records

                if record.get("operation") == "finish" and record.get("status") == "COMMITTED"}

    proof = next((event for event in reversed(docs["_history"].events)

                  if event.get("ticket") == ticket_id and event.get("op_id") in finishes), None)

    proven, reason = verification_evidence(ticket_id, docs["_history"].events)

    if proof is None or not proven:

        return _refuse("INCOMPLETE_TICKET", f"canonical finish and verification required: {reason}")

    from .intake import work_closure_gate


    evidence_preconditions = {

        ".saipen/recovery": authority.digest,

        ".saipen/intake": hash_tree_dependency(root / ".saipen/intake"),

        ".saipen/kitchen/release_receipt.json": hash_file_dependency(

            root / ".saipen/kitchen/release_receipt.json"),

        closure.COHORT_REGISTRY_REL: hash_file_dependency(closure.registry_path(root)),

    }

    source_gate = work_closure_gate(root, ticket_id)

    if not source_gate.get("ok"):

        return _refuse(_source_refusal_code(source_gate, "SOURCE_UNRESOLVED"), str(source_gate))

    if closure.resolve_implementation_source(root, ticket_id).ok:

        return _refuse("VALIDATION_FAILED", "published Work cannot acquire a different closure")

    try:

        registry = closure.read_registry(root)

        hashes = closure.hash_paths(root, paths)

    except FileNotFoundError as exc:

        return _refuse("SOURCE_SCOPE_MISSING", f"cohort source is missing: {exc}")

    except (OSError, ValueError) as exc:

        return _refuse("VALIDATION_FAILED", str(exc))

    existing = (registry.get("cohorts") or {}).get(cohort_id) or {}

    if existing.get("publication_status") == "shipped":

        return _refuse("VALIDATION_FAILED", "published cohort cannot accept a new binding")

    if "reconciliation" in existing or "publication_successor" in existing:

        return _refuse("VALIDATION_FAILED", "reconciled cohort membership is frozen")

    if fields.get("closure_mode") == "cohort":

        member = (existing.get("members") or {}).get(ticket_id) or {}

        if (fields.get("closure_cohort") == cohort_id and member.get("paths") == hashes

                and fields.get("closure_paths") == ", ".join(paths)):

            return Result(True, "ALREADY_APPLIED", data={"ticket": ticket_id, "cohort": cohort_id,

                "idempotent": True}, message="exact unpublished cohort binding already exists")

        return _refuse("VALIDATION_FAILED",

                       "an existing cohort binding cannot be moved or rewritten")

    if any(ticket_id in (cohort.get("members") or {})

           for cohort in registry.get("cohorts", {}).values()):

        return _refuse("VALIDATION_FAILED",

                       "existing registry membership disagrees with own_patch row")

    updated = closure.upsert_member(registry, cohort_id, ticket_id, paths=hashes,

        verification=str(fields.get("verify", "")), closed_at=utc, agent=agent)

    try:

        closure.cohort_scope(updated["cohorts"][cohort_id])

    except ValueError as exc:

        return _refuse("VALIDATION_FAILED", str(exc), ticket=ticket_id)

    op_id = "bind-cohort-" + uuid4_hex()

    evidence_path = f".saipen/recovery/closure-binding/{op_id}/before.json"

    preserved = (json.dumps({"ticket": ticket_id, "original_row": ticket["raw"],

        "original_finish": proof["op_id"], "original_finish_event": proof["event"],

        "cohort": cohort_id, "paths": hashes}, sort_keys=True, indent=2) + "\n").encode("utf-8")

    registry_doc = codec.read_document(closure.registry_path(root))

    registry_bytes = registry_doc.encode(closure.render_registry(updated))

    evidence_preconditions.update(hashes)

    extras = [TargetPlan(evidence_path, "generic", preserved, "", hash_bytes(preserved)),

        _target(docs["board"], ".saipen/BOARD.md", "board", _set_closure_fields(

            docs["board"].text_norm, ticket_id, mode="cohort", cohort=cohort_id,

            implementation_source="", paths=paths)),

        TargetPlan(closure.COHORT_REGISTRY_REL, "report", registry_bytes,

                   _live_before(root, closure.COHORT_REGISTRY_REL, registry_doc),

                   hash_bytes(registry_bytes))]


    def mutate(text, event):

        return patch_state(text, {"last_event": event, "updated": utc, "agent": agent})


    return _state_only_plan(root, "ticket_bind_cohort", agent, mutate,

        f"unpublished DONE {ticket_id} bound to cohort {cohort_id}; "

        f"original finish {proof['op_id']} preserved",

        {"ok": True, "code": "COHORT_BOUND", "ticket": ticket_id, "cohort": cohort_id,

         "original_finish": proof["op_id"], "evidence_path": evidence_path}, now, utc,

        {"last_event", "updated", "agent"}, ticket_id=ticket_id, extra_targets=extras,

        evidence_preconditions=evidence_preconditions, op_id=op_id, read_once=read_once)


@_state_guard

def bind_closed_cohort(project_root, ticket_id, agent, *, cohort_id, paths, dry_run=False):

    """Explicit recovery of default closure; publication and lifecycle stay separate."""

    root = Path(project_root)

    plan = _plan_bind_closed_cohort(root, ticket_id, agent, cohort_id, paths, _now(), _utc_iso())

    if isinstance(plan, Result):

        return plan

    if dry_run:

        return _render_plan(plan)

    return apply_plan(root, plan)


def _set_closure_fields(

    board_text: str,

    ticket_id: str,

    *,

    mode: str,

    cohort: str,

    implementation_source: str,

    paths,

    invalidation: str = "",

    publication_state: str = "",

    enforce_cap: bool = True,

) -> str:

    """Write closure provenance onto the DONE line, surgically (CORE-003).


    Every mode records `closure_mode` -- including the default -- because a

    DONE line that says nothing about its provenance is exactly the ambiguity

    the FastPrompter incident turned into a stall: nobody could tell whether

    the ticket owed a patch. `implementation_delta: none` is written only when

    the closure genuinely added no code, so its presence is information rather

    than boilerplate.

    """

    parsed = parse_board(board_text)

    ticket = parsed["tickets"].get(ticket_id)

    if ticket is None:

        raise ValueError(f"cannot locate closed ticket {ticket_id}")

    raw = ticket["raw"].rstrip("\n")

    new = set_ticket_field(raw, "closure_mode", mode, enforce_cap=enforce_cap)

    if mode == "inherited_verified":

        new = set_ticket_field(new, "implementation_delta", "none", enforce_cap=enforce_cap)

        new = set_ticket_field(

            new,

            "implementation_source",

            escape_ticket_description(implementation_source),

            enforce_cap=enforce_cap,

        )

    if mode == "cohort":

        new = set_ticket_field(new, "closure_cohort", cohort, enforce_cap=enforce_cap)

        new = set_ticket_field(

            new,

            "closure_paths",

            escape_ticket_description(", ".join(paths)),

            enforce_cap=enforce_cap,

        )

    if mode == "finding_invalidated":

        # T-406: `implementation_delta: none` says BUILD produced no code,

        # which is the fact; `invalidation_evidence` says WHICH recorded event

        # established that the ticket owed none. Both are written because a

        # reader of the DONE line has to be able to tell "nothing was wrong"

        # apart from "we changed something" without opening the LOG.

        new = set_ticket_field(new, "implementation_delta", "none", enforce_cap=enforce_cap)

        new = set_ticket_field(new, "invalidation_evidence", invalidation, enforce_cap=enforce_cap)

    if publication_state:

        # T-1866: `own_patch` owns its delta, so the DONE line states whether

        # that delta is out. The value is derived by the caller from release

        # evidence; nothing here trusts a request to supply it.

        new = set_ticket_field(

            new, "publication_state", publication_state, enforce_cap=enforce_cap

        )

    elif mode != "own_patch":

        # Only `own_patch` owns its own delta. A row that migrates to another

        # mode (a proved own_patch DONE later bound into a cohort) must not

        # keep state that describes a delta its new mode says it does not own;

        # this writer preserves fields it does not touch, so clear it here.

        new = remove_ticket_field(new, "publication_state")

    lines = board_text.splitlines(keepends=True)

    idx = ticket["line_no"] - 1

    suffix = "\n" if lines[idx].endswith("\n") else ""

    lines[idx] = new + suffix

    return "".join(lines)


def _move_ticket(

    board_text: str,

    ticket_id: str,

    target_section: str,

    checkbox: str,

    action: str,

    payload: str,

    blocker_scope: str | None = None,

    retry_not_before: str | None = None,

    *,

    enforce_cap: bool = True,

) -> str:

    lines = board_text.splitlines(keepends=True)

    out = []

    ticket_line = None

    heading_idx = {}

    for line in lines:

        stripped = line.rstrip("\n")

        if stripped.startswith("- [/] " + ticket_id + " ") or stripped.startswith(

            "- [ ] " + ticket_id + " "

        ):

            ticket_line = stripped

            continue

        for heading in ("## DOING", "## TODO", "## DONE", "## BLOCKED"):

            if stripped.startswith(heading):

                heading_idx[heading] = len(out)

        out.append(line)

    if ticket_line is None:

        raise ValueError(f"cannot locate ticket {ticket_id}")

    target_idx = heading_idx.get(target_section)

    if target_idx is None:

        raise ValueError(f"cannot locate section {target_section}")

    if action == "done":

        marked = ticket_line.replace("- [/] ", "- [x] ", 1)

    elif action == "supersede":

        # Terminal supersession closes schedulable TODO/BLOCKED Work in one

        # transition; ordinary completion still starts from claimed DOING.

        marked = re.sub(r"^- \[[/ ]\] ", "- [x] ", ticket_line, count=1)

    elif action == "resolve":

        # External implementation resolution closes BLOCKED Work; the ticket

        # was never claimed DOING, so the open checkbox is the normal shape.

        marked = re.sub(r"^- \[[/ ]\] ", "- [x] ", ticket_line, count=1)

    elif action == "block":

        marked = ticket_line.replace("- [/] ", "- [ ] ", 1)

        marked = set_ticket_field(

            marked,

            "blocker",

            escape_ticket_description(payload or "blocked"),

            enforce_cap=enforce_cap,

        )

        marked = set_ticket_field(

            marked,

            "blocker_scope",

            blocker_scope or DEFAULT_BLOCKER_SCOPE,

            enforce_cap=enforce_cap,

        )

        # T-1429: one canonical machine due instant, canonicalized by the

        # caller. Written only on a block; cleared by unblock below.

        if str(retry_not_before or "").strip():

            marked = set_ticket_field(

                marked,

                "retry_not_before",

                str(retry_not_before).strip(),

                enforce_cap=enforce_cap,

            )

    elif action == "reblock":

        # T-461: same BLOCKED row, same checkpoint; only the machine class
        # (and, when the caller supplied --scope, the declared scope) changes.
        marked = ticket_line

        marked = set_ticket_field(

            marked,

            "blocker",

            escape_ticket_description(payload or "blocked"),

            enforce_cap=enforce_cap,

        )

        if blocker_scope:

            marked = set_ticket_field(

                marked,

                "blocker_scope",

                blocker_scope,

                enforce_cap=enforce_cap,

            )

    elif action == "unblock":

        marked = ticket_line.replace("- [/] ", "- [ ] ", 1)

        marked = remove_ticket_field(marked, "blocker")

        # The scope described THAT block; leaving it on an unblocked ticket

        # would be stale advisory data the parser then refuses outside BLOCKED.

        marked = remove_ticket_field(marked, "blocker_scope")

        marked = remove_ticket_field(marked, "verify_attempts")

        # T-1429: the due instant is ACTIVE blocked-state data too -- a resumed

        # ticket must never carry stale timing metadata.

        marked = remove_ticket_field(marked, "retry_not_before")

    elif action == "resume":

        marked = ticket_line.replace("- [ ] ", "- [/] ", 1)

    elif action == "demote":

        # T-1473: the handback holder leaves DOING as plain open Work; its

        # claim fields are removed by the caller, nothing else changes.

        marked = ticket_line.replace("- [/] ", "- [ ] ", 1)

    else:  # pragma: no cover

        marked = ticket_line.replace("- [/] ", "- [ ] ", 1)

    if enforce_cap:

        assert_live_record(marked.rstrip())

    out.insert(target_idx + 1, marked.rstrip() + "\n")

    return "".join(out)


# -------------------------------------------------------- Work supersession


def _plan_supersede_source_settlement(

    root: Path,

    old_ticket: str,

    successor_ticket: str,

    receipts: list[str],

    *,

    evidence: str,

    successor: dict,

) -> tuple[list[TargetPlan], dict[str, str], dict[str, list[str]]] | Result:

    """Settle OLD's attached receipts from the successor's own targeted PASS.


    The defect this ends, measured live on 2026-10-25 (ZAICODE A3 Quick3):

    Work that already owned a Source could neither be superseded (OLD carries

    `source_receipts`) nor have its Source retired (`source_retirement_errors`

    refuses while live Work references it), so a proven duplicate deadlocked

    and asked the operator to inspect protocol internals. Neither protection

    is weakened here -- this route is NARROWER than retirement, not a bypass:


    * Only the receipt's OWN request clause (`intake.is_request_clause`) may be

      discharged, and only from the exact PASS event the operator's capsule

      already names, the successor's verification contract, and current executed

      Work re-verification. An agent-written PASS claim alone cannot settle it.

      A passing

      test proves only what it checks, so no other clause is touched.

    * Every other unresolved requirement stays unresolved and REFUSES, naming

      the exact `saipen source disp` command that settles it on its own

      evidence. Nothing is discarded and nothing is called INVALID.

    * PLAN writes ZERO bytes: the coverage ledger is returned as an exact-byte

      TargetPlan plus its compare-and-swap precondition, so settlement and

      Work terminalization commit in ONE journaled transaction.

    """

    from . import intake as _intake


    verification = str((successor.get("fields") or {}).get("verify") or "").strip()

    targets: list[TargetPlan] = []

    preconditions: dict[str, str] = {}

    settled: dict[str, list[str]] = {}

    proof_id: str | None = None

    for receipt_id in receipts:

        if not _intake._valid_receipt_id(receipt_id):

            return _refuse(

                "SUPERSESSION_SOURCE_MIGRATION_REQUIRED",

                f"{old_ticket} names {receipt_id!r}, which is not a Source receipt id",

                ticket=old_ticket,

            )

        meta = _intake._read_meta(root, receipt_id)

        if not meta:

            return _refuse(

                "SUPERSESSION_SOURCE_MIGRATION_REQUIRED",

                f"{old_ticket} names {receipt_id}, which has no active metadata; "

                "its obligations cannot be proven settled",

                ticket=old_ticket,

            )

        if str(meta.get("status") or "") != _intake.ACTIVE_STATUS:

            # Already terminal (retired, closed or archived): it owes nothing

            # here, and re-opening it would rewrite its historical meaning.

            continue

        integrity = _intake.verify_integrity(root, receipt_id)

        if not integrity.get("ok"):

            return _refuse(

                "SUPERSESSION_SOURCE_MIGRATION_REQUIRED",

                f"{receipt_id} fails its own body-digest identity "

                f"({integrity.get('code')}); settlement may not build on it",

                ticket=old_ticket,

            )

        try:

            summary = _intake.coverage_summary(root, receipt_id)

            ledger = _intake._read_coverage(root, receipt_id)

        except (OSError, ValueError) as exc:

            return _refuse(

                "SUPERSESSION_SOURCE_MIGRATION_REQUIRED",

                f"{receipt_id} coverage is unreadable: {exc}",

                ticket=old_ticket,

            )

        requirements = ledger.get("requirements")

        if not isinstance(requirements, dict):

            return _refuse(

                "SUPERSESSION_SOURCE_MIGRATION_REQUIRED",

                f"{receipt_id} coverage carries no requirement ledger",

                ticket=old_ticket,

            )

        discharged: list[str] = []

        for item in list(summary.get("unresolved") or []):

            key = str(item)

            rid = key.split(":")[-1]

            full = key if key in requirements else f"{receipt_id}:{rid}"

            if not _intake.is_request_clause(root, receipt_id, full):

                return _refuse(

                    "SUPERSESSION_SOURCE_MIGRATION_REQUIRED",

                    f"{receipt_id}:{rid} is an unresolved requirement this route "

                    f"may not settle from {successor_ticket}; settle it on its own "

                    f"evidence with `saipen source disp {receipt_id} {rid} "

                    f"<DISPOSITION> --work {successor_ticket} --evidence <E-###> "

                    "--verification '<command> -> PASS'>`",

                    ticket=old_ticket,

                )

            entry = requirements.get(full)

            if not isinstance(entry, dict):

                return _refuse(

                    "SUPERSESSION_SOURCE_MIGRATION_REQUIRED",

                    f"{receipt_id} coverage is missing the clause {full} it reports "

                    "as unresolved",

                    ticket=old_ticket,

                )

            if not verification:

                return _refuse(

                    "SUPERSESSION_SOURCE_MIGRATION_REQUIRED",

                    f"{successor_ticket} carries no verify contract to bind "

                    f"{full} to; settlement may not invent one",

                    ticket=old_ticket,

                )

            if proof_id is None:

                from . import debt as _debt
                from .journal import hash_source_identity

                try:

                    source_before = hash_source_identity(root)
                    proof = _debt.current_tree_reverify(root, successor_ticket)
                    source_after = hash_source_identity(root)
                    candidate_id = proof.get("receipt_id") if proof else None
                    if (
                        not proof
                        or proof.get("verdict") not in {"PASS", "PASS_WITH_CARRIED_DEBT"}
                        or proof.get("own_problem_keys") != []
                        or proof.get("evidence_class") != "executed"
                        or not isinstance(candidate_id, str)
                        or not _debt.REVERIFY_ID_RE.fullmatch(candidate_id)
                        or source_before != source_after
                    ):
                        raise ValueError("current executed successor proof is absent or stale")
                    proof_rel = f"{_debt.REVERIFY_DIR}/{candidate_id}.json"
                    proof_hash = hash_bytes((root / proof_rel).read_bytes())

                except (OSError, ValueError) as exc:

                    return _refuse(

                        "SUPERSESSION_EVIDENCE_INVALID",

                        f"{successor_ticket} cannot settle {full} from a checkpoint "
                        f"claim alone: {exc}; run current executed Work re-verification",

                        ticket=old_ticket,

                    )

                proof_id = candidate_id
                preconditions["."] = source_after
                preconditions[proof_rel] = proof_hash

            entry["disposition"] = "VERIFIED"

            entry["work"] = successor_ticket

            entry["evidence"] = evidence

            entry["verification"] = (
                f"{verification} -> PASS [target: {old_ticket}; reverify: {proof_id}]"
            )

            discharged.append(full)

        if not discharged:

            continue

        rel = f".saipen/intake/coverage/{receipt_id}.json"

        path = _intake._coverage_path(root, receipt_id)

        before = hash_bytes(path.read_bytes()) if path.is_file() else ""

        content = _intake._json_bytes(ledger)

        targets.append(

            TargetPlan(rel, "coverage", content, before, hash_bytes(content))

        )

        preconditions[rel] = before

        settled[receipt_id] = discharged

    if not targets:

        return [], {}, {}

    return targets, preconditions, settled


def _plan_supersede_ticket(

    root: Path,

    old_ticket: str,

    successor_ticket: str,

    agent: str,

    evidence: str,

    authority: str,

    now: str,

    utc: str,

) -> OperationPlan | Result:

    """Plan one terminal local Work-supersession transaction."""

    from . import supersession as _sup


    old_ticket = str(old_ticket or "").strip().upper()

    successor_ticket = str(successor_ticket or "").strip().upper()

    evidence = str(evidence or "").strip().upper()

    authority = str(authority or "").strip().upper()

    if not re.fullmatch(r"T-\d+", old_ticket):

        return _refuse("INVALID_ID", f"old ticket {old_ticket!r}")

    if not re.fullmatch(r"T-\d+", successor_ticket):

        return _refuse("INVALID_ID", f"successor ticket {successor_ticket!r}")

    if old_ticket == successor_ticket:

        return _refuse(

            "SUPERSESSION_SELF_CYCLE",

            f"{old_ticket} cannot be superseded by itself",

            ticket=old_ticket,

        )

    if not evidence:

        return _refuse(

            "SUPERSESSION_EVIDENCE_REQUIRED",

            "Work supersession requires --evidence E-### targeted at the OLD Work",

            ticket=old_ticket,

        )

    if not authority:

        return _refuse(

            "SUPERSESSION_AUTHORITY_REQUIRED",

            "Work supersession requires --authority SRC-### -- " + _sup.grammar_hint(),

            ticket=old_ticket,

        )


    docs, state, board, log_tail = _read(root)

    if board["errors"]:

        return _refuse(

            "VALIDATION_FAILED",

            "BOARD parse error(s): " + "; ".join(board["errors"][:3]),

            ticket=old_ticket,

        )

    tickets = board["tickets"]

    old = tickets.get(old_ticket)

    if old is None:

        return _refuse("TICKET_NOT_FOUND", f"{old_ticket} not on the board", ticket=old_ticket)


    fields = old.get("fields") or {}

    if old.get("section") == "## DONE":

        if (

            str(fields.get("closure_mode") or "") == "superseded_verified"

            and str(fields.get("superseded_by") or "") == successor_ticket

            and str(fields.get("supersession_evidence") or "") == evidence

            and str(fields.get("supersession_authority") or "") == authority

        ):

            return Result(

                ok=True,

                code="ALREADY_APPLIED",

                message=f"{old_ticket} is already superseded by {successor_ticket}",

                data={

                    "ticket": old_ticket,

                    "successor": successor_ticket,

                    "evidence": evidence,

                    "authority": authority,

                },

            )

        return _refuse(

            "TICKET_ALREADY_DONE",

            f"{old_ticket} is already terminal with a different closure",

            ticket=old_ticket,

        )

    if old.get("section") not in ("## TODO", "## BLOCKED"):

        return _refuse(

            "SUPERSESSION_OLD_NOT_SETTLEABLE",

            f"{old_ticket} sits under {old.get('section')}; only schedulable TODO or "

            "BLOCKED Work may be superseded",

            ticket=old_ticket,

        )

    if old.get("section") == "## TODO" and not ticket_is_workable(old, tickets, agent):

        return _refuse(

            "SUPERSESSION_OLD_NOT_SETTLEABLE",

            f"{old_ticket} is TODO but not schedulable",

            ticket=old_ticket,

        )


    successor = tickets.get(successor_ticket)

    if successor is None:

        return _refuse(

            "SUPERSESSION_SUCCESSOR_NOT_FOUND",

            f"successor {successor_ticket} not on the board",

            ticket=old_ticket,

        )

    if successor.get("section") != "## DONE":

        return _refuse(

            "SUPERSESSION_SUCCESSOR_NOT_DONE",

            f"successor {successor_ticket} sits under {successor.get('section')}; "

            "only DONE Work may settle another Work",

            ticket=old_ticket,

        )

    cycle = _sup.cycle_error(tickets, old_ticket, successor_ticket)

    if cycle:

        return _refuse("SUPERSESSION_CYCLE", cycle, ticket=old_ticket)


    authority_problem, authority_binding = _sup.authority_error(

        root,

        authority,

        old_ticket=old_ticket,

        successor_ticket=successor_ticket,

    )

    if authority_problem:

        return _refuse("SUPERSESSION_AUTHORITY_REQUIRED", authority_problem, ticket=old_ticket)

    evidence_problem, evidence_binding = _sup.evidence_error(

        docs["_history"].events,

        evidence,

        old_ticket=old_ticket,

        successor_ticket=successor_ticket,

    )

    if evidence_problem:

        return _refuse("SUPERSESSION_EVIDENCE_INVALID", evidence_problem, ticket=old_ticket)


    receipts = [

        item.strip().upper()

        for item in str(fields.get("source_receipts") or "").split(",")

        if item.strip()

    ]

    source_targets: list[TargetPlan] = []

    source_settlement: dict[str, list[str]] = {}

    if receipts:

        settled = _plan_supersede_source_settlement(

            root,

            old_ticket,

            successor_ticket,

            receipts,

            evidence=evidence,

            successor=successor,

        )

        if isinstance(settled, Result):

            return settled

        source_targets, source_preconditions, source_settlement = settled

        docs.setdefault("_authority_preconditions", {}).update(source_preconditions)


    from .acceptance_contract import supersession_gate


    try:

        dependencies = supersession_gate(

            root, old_ticket, fields.get("verify", ""), successor_ticket,

            successor.get("fields", {}).get("verify", ""), authority, docs["_history"].events,

        )

    except (ValueError, OSError, TypeError, KeyError) as exc:

        return _refuse("SUPERSESSION_EVIDENCE_INVALID", str(exc), ticket=old_ticket)

    docs.setdefault("_authority_preconditions", {}).update(dependencies)


    try:

        seat = _seat_agent(state, docs["board"].text_norm, agent)

    except OwnershipSplitError as exc:

        return _refuse(

            "VALIDATION_FAILED",

            f"Work supersession refuses a corrupt ownership snapshot: {exc}",

            ticket=old_ticket,

        )


    op_id = "supersede-" + uuid4_hex()

    message = _actor_provenance(

        state,

        agent,

        f"SUPERSEDE {old_ticket} -> {successor_ticket} -- evidence {evidence}; "

        f"authority {authority}; grant {authority_binding['authority_grant']}; "

        f"successor completion {evidence_binding['successor_completion']}; "

        "local lifecycle terminal, publication not asserted",

    )

    event, line = _producer_event(

        docs,

        log_tail,

        "DEC",

        message,

        ticket=old_ticket,

        agent=agent,

        now=now,

        op_id=op_id,

    )

    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"


    def _propose_superseded(board_text: str) -> str:

        closed = _move_ticket(

            board_text,

            old_ticket,

            "## DONE",

            "[x]",

            "supersede",

            "",

            enforce_cap=False,

        )

        return _ticket_fields_in_place(

            closed,

            old_ticket,

            {

                "closure_mode": "superseded_verified",

                "implementation_delta": "none",

                "superseded_by": successor_ticket,

                "supersession_evidence": evidence,

                "supersession_authority": authority,

            },

            remove=("blocker", "blocker_scope", "verify_attempts"),

            enforce_cap=False,

        )


    try:

        projected = _project_board_mutation(

            root,

            docs["board"].text_norm,

            _propose_superseded,

            [old_ticket],

            op_id=op_id,

            event_id=f"E-{event}",

            reason="terminal Work supersession metadata requires canonical projection",

        )

    except ValueError as exc:

        return _refuse("VALIDATION_FAILED", str(exc), ticket=old_ticket)

    new_board = projected.board_text

    new_state = patch_state(

        docs["state"].text_norm,

        {"last_event": event, "updated": utc, "agent": seat},

    )

    new_state = _settle_stop_reason(new_state, new_board, agent)

    if str(parse_state(new_state).get("task") or "none") == "none":

        from .router import route_next


        routed = route_next(new_state, new_board, current_agent=agent)

        if routed.get("ok"):

            new_state = patch_state(new_state, {"next_action": routed["action"]})


    errors = validate_texts(

        new_state, new_board, new_log, current_agent=agent, sealed_events=docs["_history"]

    )

    if errors:

        return _refuse(

            "VALIDATION_FAILED",

            "proposed Work supersession fails fast validation: " + "; ".join(errors[:5]),

            ticket=old_ticket,

        )


    targets = [

        *_log_targets(docs, new_log),

        *projected.targets,

        *source_targets,

        _target(docs["board"], ".saipen/BOARD.md", "board", new_board),

        _target(docs["state"], ".saipen/STATE.md", "state", new_state),

    ]

    return build_plan(

        "ticket_supersede",

        agent,

        _identity(root),

        {

            "operation": "ticket_supersede",

            "ticket": old_ticket,

            "successor": successor_ticket,

            "evidence": evidence,

            "authority": authority,

        },

        _docs_preconditions(docs, "state", "board", "log"),

        targets,

        {

            "ok": True,

            "code": "SUPERSEDED",

            "ticket": old_ticket,

            "successor": successor_ticket,

            "evidence": evidence,

            "authority": authority,

            "event_id": f"E-{event}",

            **({"source_settlement": source_settlement} if source_settlement else {}),

        },

        op_id=op_id,

    )


@_state_guard

def supersede_ticket(

    project_root: Path | str,

    old_ticket: str,

    successor_ticket: str,

    agent: str,

    *,

    evidence: str,

    authority: str,

    dry_run: bool = False,

) -> Result:

    """Terminally settle OLD through verified DONE successor NEW."""

    root = Path(project_root)

    now, utc = _now(), _utc_iso()

    plan = _plan_supersede_ticket(

        root,

        old_ticket,

        successor_ticket,

        agent,

        evidence,

        authority,

        now,

        utc,

    )

    if isinstance(plan, Result):

        return plan

    if dry_run:

        return _render_plan(plan)

    return apply_plan(root, plan)


# ------------------------------------- external implementation resolution


def _plan_resolve_external_ticket(

    root: Path,

    work: str,

    agent: str,

    *,

    authority: str,

    implementation: str,

    resolution_reason: str,

    runs,

    verification,

    contract: str | None,

    timeout: int,

    now: str,

    utc: str,

    plans=None,

    renewal=None,

    read_once=None,

) -> OperationPlan | Result:

    """Plan ONE external-implementation resolution transaction (SRC-088 M2).


    A local ticket represents a defect that was implemented in an EXTERNAL

    authority and is observable in the installed implementation. The local

    verification contract is EXECUTED here against the current tree; a PASS

    writes the append-only EX receipt and terminalizes the BLOCKED Work, a

    FAIL records its own receipt and changes no lifecycle byte. The immutable

    receipt binds the installed engine GENERATION, so a later dependency

    rollback makes the closure non-green instead of silently green.


    Executable checks arrive ONLY as authenticated argv plans (from the sealed

    regression-execution contract the ticket names) or as commands the

    operator typed at the CLI; BOARD verify/external_run prose is never an

    executable authority. A WAIT_USER_DECISION-class row carries the

    operator's own decision and no external implementation lifts it.

    """

    from . import external as _external

    from .debt import _run_verification_command, _verification_contract_digest


    work = str(work or "").strip().upper()

    authority = str(authority or "").strip()

    implementation = str(implementation or "").strip()

    resolution_reason = str(resolution_reason or "").strip()

    runs = [str(item) for item in (runs or []) if str(item).strip()]

    verification = list(verification or [])

    plans = [plan for plan in (plans or []) if isinstance(plan, dict) and plan.get("argv")]


    if not re.fullmatch(r"T-\d+", work):

        return _refuse("INVALID_ID", f"ticket {work!r}")

    problem = _external.authority_error(authority)

    if problem:

        return _refuse("EXTERNAL_AUTHORITY_REQUIRED", problem, ticket=work)

    problem = _external.implementation_error(implementation)

    if problem:

        return _refuse("EXTERNAL_IMPLEMENTATION_REQUIRED", problem, ticket=work)

    problem = _external.reason_error(resolution_reason)

    if problem:

        return _refuse("EXTERNAL_REASON_INVALID", problem, ticket=work)

    for entry in verification:

        if entry.get("result") != "PASS":

            return _refuse(

                "EXTERNAL_VERIFICATION_REFUSED",

                f"attested verification is not PASS: {entry.get('command')}",

                ticket=work,

            )


    docs, state, board, log_tail = read_once if read_once is not None else _read(root)

    if board["errors"]:

        return _refuse(

            "VALIDATION_FAILED",

            "BOARD parse error(s): " + "; ".join(board["errors"][:3]),

            ticket=work,

        )

    tickets = board["tickets"]

    ticket = tickets.get(work)

    if ticket is None:

        return _refuse("TICKET_NOT_FOUND", f"{work} not on the board", ticket=work)

    fields = ticket.get("fields") or {}


    problem = _external.operator_gate_problem(ticket)

    if problem:

        return _refuse("OPERATOR_DECISION_REQUIRED", f"{work}: {problem}", ticket=work)


    if not runs and not plans and not verification:

        contract_plan_result, code, detail = _external.contract_plan(root, fields)

        if contract_plan_result is None:

            return _refuse(code, f"{work}: {detail}", ticket=work)

        plans = [contract_plan_result]


    if not runs and not plans and not verification:

        return _refuse(

            "EXTERNAL_VERIFICATION_REQUIRED",

            "external resolution requires at least one --run <command> so the "

            "local verification is executed evidence, not an assertion",

            ticket=work,

        )


    already_done = False

    if ticket.get("section") == "## DONE":

        same = (

            str(fields.get("closure_mode") or "") == _external.CLOSURE_MODE

            and str(fields.get("external_authority") or "") == authority

            and str(fields.get("external_implementation") or "") == implementation

            and str(fields.get("resolution_reason") or "") == resolution_reason

        )

        if not same and renewal is None:

            return _refuse(

                "TICKET_ALREADY_DONE",

                f"{work} is already terminal with a different closure; external "

                "resolution never rewrites another closure mode",

                ticket=work,

            )

        if renewal is None and not _external.resolution_problems(root, work, ticket):

            return Result(

                ok=True,

                code="ALREADY_APPLIED",

                message=f"{work} is already resolved externally with a current receipt",

                data={

                    "ticket": work,

                    "receipt_id": str(fields.get("external_evidence") or ""),

                    "authority": authority,

                    "implementation": implementation,

                },

            )

        # Same tuple, but the installed generation moved: this is the

        # RE-RESOLUTION path. A new append-only receipt replaces the pointer;

        # the DONE row and all history stay intact.

        already_done = True

    elif ticket.get("section") != "## BLOCKED":

        return _refuse(

            "EXTERNAL_RESOLUTION_REQUIRES_BLOCKED",

            f"{work} sits under {ticket.get('section')}; only externally blocked "

            "Work is resolved through an external implementation",

            ticket=work,

        )


    verify_text = str(fields.get("verify") or "")

    digest = _external.contract_digest(work, verify_text)

    if contract and str(contract).strip() != digest:

        return _refuse(

            "EXTERNAL_CONTRACT_MISMATCH",

            f"--contract {contract} does not match {work}'s own defect contract "

            f"{digest}; a resolution may not answer a different defect",

            ticket=work,

        )


    from .intake import work_closure_gate


    gate = work_closure_gate(root, work)

    if not gate.get("ok"):

        return _refuse(

            gate.get("code") or "SOURCE_UNRESOLVED",

            "external resolution refuses while the Work's Source coverage is "

            f"unresolved: {gate.get('detail')}",

            ticket=work,

        )


    try:

        seat = _seat_agent(state, docs["board"].text_norm, agent)

    except OwnershipSplitError as exc:

        return _refuse(

            "VALIDATION_FAILED",

            f"external resolution refuses a corrupt ownership snapshot: {exc}",

            ticket=work,

        )


    executed = (

        [_external.execution_entry(root, plan) for plan in plans]

        + [_run_verification_command(root, command, timeout) for command in runs]

    )

    entries = verification + executed

    verdict = "PASS" if all(entry.get("result") == "PASS" for entry in entries) else "FAIL"

    if renewal is not None:

        from .external_renewal import snapshot_problem


        problem = snapshot_problem(root, renewal["external_snapshot"])

        if problem:

            return _refuse("VALIDATION_FAILED", problem, ticket=work)

    contract_identity = _verification_contract_digest(entries, "external")

    prior_blocker = str(fields.get("blocker") or "")

    op_id = "resolve-external-" + uuid4_hex()

    receipt_id = _external.next_receipt_id(
        root, events=docs["_history"].events, tickets=tickets.values()
    )

    from .journal import LineageRefusal, ensure_project_lineage


    try:

        # The receipt must bind the DURABLE lineage, and a journaled commit

        # mints the carrier on first mutation anyway; ensure it here so the

        # receipt bytes and the live carrier can never be two different

        # values (the T-1434 M2 fixture caught exactly that race).

        lineage = ensure_project_lineage(root)

    except LineageRefusal as exc:

        return _refuse(

            "VALIDATION_FAILED",

            f"external resolution requires a durable project lineage: {exc}",

            ticket=work,

        )


    record = _external.build_receipt(

        root=root,

        receipt_id=receipt_id,

        work=work,

        project_identity=_identity(root),

        project_lineage=lineage,

        agent=agent,

        created_at=utc,

        authority=authority,

        implementation=implementation,

        resolution_reason=resolution_reason,

        defect_contract_digest=digest,

        defect_contract_text=verify_text,

        prior_blocker_sha256=(hash_bytes(prior_blocker.encode("utf-8")) if prior_blocker else ""),

        verification=entries,

        verification_contract_digest=contract_identity,

        verdict=verdict,

        op_id=op_id,

        predecessor=renewal["predecessor"] if renewal else None,

        external_snapshot=renewal["external_snapshot"] if renewal else None,

    )

    content = json.dumps(record, indent=2, sort_keys=True).encode("utf-8")

    rel = f"{_external.EXTERNAL_DIR}/{receipt_id}.json"

    receipt_target = TargetPlan(

        path=rel,

        role="report",

        content=content,

        before_hash="",

        after_hash=hash_bytes(content),

    )

    if verdict != "PASS":

        # Honest FAIL evidence, zero lifecycle mutation: the BLOCKED Work stays

        # BLOCKED and the receipt says exactly why the claimed fix was not

        # verified locally.

        return build_plan(

            "external_resolve",

            agent,

            _identity(root),

            {

                "operation": "ticket_resolve_external",

                "ticket": work,

                "receipt": receipt_id,

                "verdict": verdict,

            },

            {**_docs_preconditions(docs, "state", "board", "log"),

             **(renewal["preconditions"] if renewal else {}), rel: ""},

            [receipt_target],

            {

                "ok": False,

                "code": "EXTERNAL_VERIFICATION_FAILED",

                "ticket": work,

                "receipt_id": receipt_id,

                "verdict": verdict,

            },

            op_id=op_id,

        )


    message = _actor_provenance(

        state,

        agent,

        f"RESOLVE-EXTERNAL {work} -- authority {authority}; implementation "

        f"{implementation}; reason {resolution_reason}; local verification PASS "

        f"({len(entries)} check(s)); receipt {receipt_id}; prior blocker sha256 "

        f"{(record['prior_blocker_sha256'] or 'none')[:20]}"

        + ("; RE-RESOLVED after installed generation move" if already_done else ""),

    )

    event, line = _producer_event(

        docs,

        log_tail,

        "DEC",

        message,

        ticket=work,

        agent=agent,

        now=now,

        op_id=op_id,

    )

    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"


    resume_parent = continuation_parent(tickets, work, require_done=False)

    if resume_parent is not None:

        parent_id = resume_parent["id"]

        resume_detail = (

            f"blocked parent resumed after dependency {work} reached DONE; "

            "dependency completion is not a claim event -- no live claim restored"

        )

        event, resume_line = _producer_event(

            docs,

            event,

            "DEC",

            resume_detail,

            ticket=parent_id,

            agent=agent,

            now=now,

            op_id=op_id,

        )

        new_log = new_log.rstrip("\n") + "\n" + resume_line + "\n"


    def _propose_resolved(board_text: str) -> str:

        if already_done:

            mutated = board_text

        else:

            mutated = _move_ticket(

                board_text,

                work,

                "## DONE",

                "[x]",

                "resolve",

                "",

                enforce_cap=False,

            )

        mutated = _ticket_fields_in_place(

            mutated,

            work,

            {

                "closure_mode": _external.CLOSURE_MODE,

                "implementation_delta": "none",

                "external_authority": authority,

                "external_implementation": implementation,

                "external_evidence": receipt_id,

                "resolution_reason": resolution_reason,

            },

            remove=("blocker", "blocker_scope", "verify_attempts"),

            enforce_cap=False,

        )

        if resume_parent is not None:

            parent_tid = resume_parent["id"]

            mutated = _move_ticket(

                mutated, parent_tid, "## DOING", "[/]", "resume", "", enforce_cap=False

            )

            remove_fields = [

                "blocker",

                "blocker_scope",

                "blocked_on",

                "resume_phase",

                "resume_transition_from",

            ]

            mutated = _ticket_fields_in_place(

                mutated, parent_tid, {}, remove=remove_fields, enforce_cap=False

            )

        return mutated


    compaction_ids = [work]

    if resume_parent is not None:

        compaction_ids.append(resume_parent["id"])


    try:

        projected = _project_board_mutation(

            root,

            docs["board"].text_norm,

            _propose_resolved,

            compaction_ids,

            op_id=op_id,

            event_id=f"E-{event}",

            reason="external implementation resolution requires canonical projection",

        )

    except ValueError as exc:

        return _refuse("VALIDATION_FAILED", str(exc), ticket=work)

    new_board = projected.board_text

    new_state = patch_state(

        docs["state"].text_norm,

        {"last_event": event, "updated": utc, "agent": seat},

    )

    new_state = _settle_stop_reason(new_state, new_board, agent)

    if resume_parent is not None:

        parent_id = resume_parent["id"]

        resume_phase = str(resume_parent.get("fields", {}).get("resume_phase") or "SCOUT")

        resume_from = str(resume_parent.get("fields", {}).get("resume_transition_from") or "DONE")

        new_state = patch_state(

            new_state,

            {

                "phase": resume_phase,

                "task": parent_id,

                "transition_from": resume_from,

                "next_action": f"PHASE {resume_phase} {parent_id}",

            },

        )

    elif str(parse_state(new_state).get("task") or "none") == "none":

        from .router import route_next


        routed = route_next(new_state, new_board, current_agent=agent)

        if routed.get("ok"):

            new_state = patch_state(new_state, {"next_action": routed["action"]})


    errors = validate_texts(

        new_state, new_board, new_log, current_agent=agent, sealed_events=docs["_history"]

    )

    if errors:

        return _refuse(

            "VALIDATION_FAILED",

            "proposed external resolution fails fast validation: " + "; ".join(errors[:5]),

            ticket=work,

        )


    targets = [

        *_log_targets(docs, new_log),

        *projected.targets,

        _target(docs["board"], ".saipen/BOARD.md", "board", new_board),

        _target(docs["state"], ".saipen/STATE.md", "state", new_state),

        receipt_target,

    ]

    return build_plan(

        "external_resolve",

        agent,

        _identity(root),

        {

            "operation": "ticket_resolve_external",

            "ticket": work,

            "receipt": receipt_id,

            "authority": authority,

            "implementation": implementation,

            "verdict": verdict,

            "resumed_parent": resume_parent["id"] if resume_parent else None,

        },

        {**_docs_preconditions(docs, "state", "board", "log"),

         **(renewal["preconditions"] if renewal else {}), rel: ""},

        targets,

        {

            "ok": True,

            "code": "EXTERNAL_RESOLVED",

            "ticket": work,

            "receipt_id": receipt_id,

            "verdict": verdict,

            "authority": authority,

            "implementation": implementation,

            "event_id": f"E-{event}",

            "resumed_parent": resume_parent["id"] if resume_parent else None,

        },

        op_id=op_id,

    )


@_state_guard

def renew_external_ticket(project_root, work, agent, *, implementation, verification_contract,

                          implementation_paths, external_root=None, native_inputs=(),

                          dry_run=False):

    """Explicit current proof renewal; original receipt and closure remain history."""

    from .external_renewal import plan as renewal_plan


    root = Path(project_root)

    planned = renewal_plan(root, work, agent, implementation, verification_contract,

                           implementation_paths, external_root=external_root,

                           native_inputs=native_inputs, dry_run=dry_run)

    if isinstance(planned, Result):

        return planned

    return _apply_external_resolution(root, planned, work)


@_state_guard

def resolve_external_ticket(

    project_root: Path | str,

    work: str,

    agent: str,

    *,

    authority: str,

    implementation: str,

    resolution_reason: str,

    runs=None,

    verification=None,

    contract: str | None = None,

    timeout: int = 300,

    dry_run: bool = False,

    plans=None,

) -> Result:

    """Resolve locally reported Work through an externally implemented fix.


    Executable evidence arrives either as authentic argv `plans` (the sealed

    regression-execution contract, argv + proven runtime + scrubbed

    environment) or as `runs` the operator typed at the CLI. BOARD prose is

    never accepted as an executable check.

    """

    root = Path(project_root)

    now, utc = _now(), _utc_iso()

    plan = _plan_resolve_external_ticket(

        root,

        work,

        agent,

        authority=authority,

        implementation=implementation,

        resolution_reason=resolution_reason,

        runs=runs,

        verification=verification,

        contract=contract,

        timeout=timeout,

        now=now,

        utc=utc,

        plans=plans,

    )

    if isinstance(plan, Result):

        return plan

    if dry_run:

        return _render_plan(plan)

    return _apply_external_resolution(root, plan, work)


def _apply_external_resolution(root, plan, work):

    """A committed FAIL observation is a failed verification, never success."""

    applied = apply_plan(root, plan)

    if not isinstance(applied, Result) or not applied.ok:

        return applied

    expected = plan.expected if isinstance(plan.expected, dict) else {}

    if expected.get("code") == "EXTERNAL_VERIFICATION_FAILED":

        return Result(

            ok=False,

            code="EXTERNAL_VERIFICATION_FAILED",

            message=(

                f"local verification of the claimed external implementation did "

                f"not pass; FAIL receipt recorded, {work} lifecycle stays unchanged"

            ),

            data={

                "ticket": work,

                "receipt_id": expected.get("receipt_id"),

                "verdict": "FAIL",

                "applied": applied.code,

            },

        )

    return applied


# ------------------------------------- legacy metadata migration (T-1435)


def _plan_repair_metadata(

    root: Path,

    work: str,

    agent: str,

    *,

    field: str,

    to_target: str,

    legacy_unbound: bool,

    authority: str,

    now: str,

    utc: str,

) -> OperationPlan | Result:

    """Plan ONE legacy BOARD metadata migration on a historical DONE row.


    The validator correctly refuses a malformed machine-interpreted field, and

    before this operation no legal canonical move owned the repair: the Work is

    historical DONE, manual BOARD editing is forbidden, and history is

    immutable. Two closed classifications:


      EXACT_CANONICAL_MIGRATION -- the malformed token's exact `SRC-###` exists

      in this project AND that receipt's durable metadata links it to THIS Work.

      The field is replaced with the proven identity; nothing is invented.


      LEGACY_UNBOUND_REFERENCE -- no exact receipt proves the token. The

      malformed prose leaves the machine-interpreted field; the exact original

      bytes survive in the immutable MR receipt; authority is required because

      dropping an unprovable historical reference is a protocol act.


    Refuses non-DONE rows, unproven or foreign targets, a second conflicting

    migration and an ambiguous request -- always zero writes, always through

    the same journaled commit as the LOG/STATE/BOARD bytes.

    """

    from . import metadata_repair as _mr


    work = str(work or "").strip().upper()

    field = str(field or "").strip()

    to_target = str(to_target or "").strip().upper()

    authority = str(authority or "").strip()


    if not re.fullmatch(r"T-\d+", work):

        return _refuse("INVALID_ID", f"ticket {work!r}")

    if field not in _mr.SUPPORTED_FIELDS:

        return _refuse(

            "METADATA_REPAIR_FIELD_UNSUPPORTED",

            f"field {field!r} is outside {'|'.join(_mr.SUPPORTED_FIELDS)}",

            ticket=work,

        )

    if bool(to_target) == bool(legacy_unbound):

        return _refuse(

            "VALIDATION_FAILED",

            "metadata repair needs exactly one of --to <SRC-###> or --legacy-unbound",

            ticket=work,

        )

    problem = _mr.authority_problem(root, authority, required=legacy_unbound)

    if problem:

        return _refuse(

            "METADATA_REPAIR_AUTHORITY_REQUIRED"

            if not authority

            else "METADATA_REPAIR_AUTHORITY_INVALID",

            problem,

            ticket=work,

        )


    docs, state, board, log_tail = _read(root)

    if board["errors"]:

        return _refuse(

            "VALIDATION_FAILED",

            "BOARD parse error(s): " + "; ".join(board["errors"][:3]),

            ticket=work,

        )

    ticket = board["tickets"].get(work)

    if ticket is None:

        return _refuse("TICKET_NOT_FOUND", f"{work} not on the board", ticket=work)

    if ticket.get("section") != "## DONE":

        return _refuse(

            "METADATA_REPAIR_REQUIRES_DONE",

            f"{work} sits under {ticket.get('section')}; legacy metadata is only "

            "migrated on historical DONE rows -- active Work is repaired by "

            "editing its own canonical fields through their normal writers",

            ticket=work,

        )


    fields = ticket.get("fields") or {}

    original_value = str(fields.get(field) or "")

    tokens = _mr.receipt_tokens(original_value)

    desired: str | None = to_target or None


    prior = _mr.latest_receipt_for(root, work, field)

    if prior is not None:

        prior_value = prior.get("repaired_value")

        prior_desired = str(prior_value) if prior_value is not None else None

        if prior_desired != desired:

            return _refuse(

                "METADATA_REPAIR_CONFLICT",

                f"{work} field {field} was already migrated by "

                f"{prior.get('repair_id')} to {prior_value!r}; a different "

                "second migration is never a silent rewrite",

                ticket=work,

                prior_receipt=prior.get("repair_id"),

            )


    current_is_target = tokens == [to_target] if to_target else not tokens

    if current_is_target:

        if prior is None:

            return _refuse(

                "METADATA_REPAIR_NOT_NEEDED",

                f"{work} field {field} already carries the requested canonical state",

                ticket=work,

            )

        return Result(

            ok=True,

            code="ALREADY_APPLIED",

            message=f"{work} was already migrated by {prior.get('repair_id')}",

            data={

                "ticket": work,

                "field": field,

                "receipt_id": prior.get("repair_id"),

                "classification": prior.get("classification"),

            },

        )


    if to_target:

        target_problem = _mr.target_problem(root, work, to_target)

        if target_problem is not None:

            return _refuse(target_problem[0], target_problem[1], ticket=work)

        if tokens and all(

            _mr.is_canonical_token(token) and _mr.receipt_exists(root, token) for token in tokens

        ):

            return _refuse(

                "METADATA_REPAIR_CONFLICT",

                f"{work} field {field} already names live canonical receipts "

                f"({','.join(tokens)}); an exact migration never rewrites live "

                "authority",

                ticket=work,

            )

        classification = "EXACT_CANONICAL_MIGRATION"

        repaired_value: str | None = to_target

        evidence = [

            f"target-receipt:{to_target}",

            f"linkage-work:{work}",

            f"receipt-membership:{','.join(sorted(_mr.work_membership(root, to_target)))}",

        ]

    else:

        live = [token for token in tokens if _mr.receipt_exists(root, token)]

        if live:

            return _refuse(

                "METADATA_REPAIR_CONFLICT",

                f"{work} field {field} names live canonical receipts "

                f"({','.join(live)}); removing them would drop real authority -- "

                "migrate to the proven receipt with --to instead",

                ticket=work,

            )

        if not tokens:

            return _refuse(

                "METADATA_REPAIR_NOT_NEEDED",

                f"{work} field {field} carries no value to remove",

                ticket=work,

            )

        classification = "LEGACY_UNBOUND_REFERENCE"

        repaired_value = None

        evidence = [

            f"original-token-sha256:{hash_bytes(original_value.encode('utf-8'))}",

            "classification:no-exact-canonical-src-provable",

        ]


    receipt_id = _mr.next_receipt_id(root)

    op_id = "metadata-repair-" + uuid4_hex()

    from .journal import LineageRefusal, ensure_project_lineage


    try:

        lineage = ensure_project_lineage(root)

    except LineageRefusal as exc:

        return _refuse(

            "VALIDATION_FAILED",

            f"metadata repair requires a durable project lineage: {exc}",

            ticket=work,

        )

    try:

        seat = _seat_agent(state, docs["board"].text_norm, agent)

    except OwnershipSplitError as exc:

        return _refuse(

            "VALIDATION_FAILED",

            f"metadata repair refuses a corrupt ownership snapshot: {exc}",

            ticket=work,

        )


    message = _actor_provenance(

        state,

        agent,

        f"REPAIR-METADATA {work} -- field {field}; classification "

        f"{classification}; receipt {receipt_id}; original field value "

        f"{original_value!r} preserved by hash; "

        + (f"replaced with {repaired_value}" if repaired_value else "malformed value removed"),

    )

    event, line = _producer_event(

        docs,

        log_tail,

        "DEC",

        message,

        ticket=work,

        agent=agent,

        now=now,

        op_id=op_id,

    )

    from .external import engine_identity as _engine_identity


    record = _mr.build_receipt(

        repair_id=receipt_id,

        work=work,

        field=field,

        classification=classification,

        original_board_record=str(ticket.get("raw") or ""),

        original_value=original_value,

        repaired_value=repaired_value,

        evidence=evidence,

        authority=authority,

        authority_kind_value=_mr.authority_kind(authority) or "NONE",

        engine_generation=_engine_identity(),

        project_identity=_identity(root),

        project_lineage=lineage,

        agent=seat,

        event_id=f"E-{event}",

        created_at=utc,

        op_id=op_id,

    )

    content = json.dumps(record, indent=2, sort_keys=True).encode("utf-8")

    rel = f"{_mr.METADATA_REPAIR_DIR}/{receipt_id}.json"

    receipt_target = TargetPlan(

        path=rel,

        role="report",

        content=content,

        before_hash="",

        after_hash=hash_bytes(content),

    )

    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"


    def _propose_repaired(board_text: str) -> str:

        if repaired_value is None:

            return _ticket_fields_in_place(board_text, work, {}, remove=(field,), enforce_cap=False)

        return _ticket_fields_in_place(board_text, work, {field: repaired_value}, enforce_cap=False)


    try:

        projected = _project_board_mutation(

            root,

            docs["board"].text_norm,

            _propose_repaired,

            [work],

            op_id=op_id,

            event_id=f"E-{event}",

            reason="legacy metadata migration requires canonical projection",

        )

    except ValueError as exc:

        return _refuse("VALIDATION_FAILED", str(exc), ticket=work)

    new_board = projected.board_text

    new_state = patch_state(

        docs["state"].text_norm,

        {"last_event": event, "updated": utc, "agent": seat},

    )

    new_state = _settle_stop_reason(new_state, new_board, agent)

    if str(parse_state(new_state).get("task") or "none") == "none":

        from .router import route_next


        routed = route_next(new_state, new_board, current_agent=agent)

        if routed.get("ok"):

            new_state = patch_state(new_state, {"next_action": routed["action"]})


    errors = validate_texts(

        new_state, new_board, new_log, current_agent=agent, sealed_events=docs["_history"]

    )

    if errors:

        return _refuse(

            "VALIDATION_FAILED",

            "proposed metadata repair fails fast validation: " + "; ".join(errors[:5]),

            ticket=work,

        )


    targets = [

        *_log_targets(docs, new_log),

        *projected.targets,

        _target(docs["board"], ".saipen/BOARD.md", "board", new_board),

        _target(docs["state"], ".saipen/STATE.md", "state", new_state),

        receipt_target,

    ]

    return build_plan(

        "metadata_repair",

        agent,

        _identity(root),

        {

            "operation": "ticket_repair_metadata",

            "ticket": work,

            "field": field,

            "classification": classification,

            "receipt": receipt_id,

        },

        {**_docs_preconditions(docs, "state", "board", "log"), rel: ""},

        targets,

        {

            "ok": True,

            "code": "METADATA_REPAIRED",

            "ticket": work,

            "field": field,

            "classification": classification,

            "receipt_id": receipt_id,

            "original_value": original_value,

            "repaired_value": repaired_value,

            "event_id": f"E-{event}",

        },

        op_id=op_id,

    )


def _plan_detach_needs(
    root: Path,
    ticket_id: str,
    need_id: str,
    agent: str,
    now: str,
    utc: str,
) -> OperationPlan | Result:
    """Plan ONE proven-inverted `needs:` edge detachment (T-1939).

    The proof lives in `needs_detach.prove_inversion`, which reads BOARD and the
    receipt's coverage ledger. Nothing in the request can sway it: the caller
    supplies two identities and the operation decides.
    """
    from . import needs_detach as _nd

    ticket_id = str(ticket_id or "").strip().upper()
    need_id = str(need_id or "").strip().upper()

    if not _nd._TICKET_RE.match(ticket_id):
        return _refuse("INVALID_ID", f"ticket {ticket_id!r}", ticket=ticket_id)
    if not _nd._TICKET_RE.match(need_id):
        return _refuse("INVALID_ID", f"need {need_id!r}", ticket=ticket_id)
    if ticket_id == need_id:
        return _refuse("VALIDATION_FAILED", "a ticket cannot detach itself", ticket=ticket_id)

    docs, state, board, log_tail = _read(root)
    if board["errors"]:
        return _refuse(
            "VALIDATION_FAILED",
            "BOARD parse error(s): " + "; ".join(board["errors"][:3]),
            ticket=ticket_id,
        )

    tickets = board["tickets"]
    proof = _nd.prove_inversion(root, ticket_id, need_id, tickets=tickets)
    if not proof.get("inverted"):
        ticket = tickets.get(ticket_id) or {}
        code = (
            _nd.NEEDS_EDGE_ABSENT
            if need_id not in (ticket.get("needs") or [])
            else _nd.NEEDS_DETACH_NOT_INVERTED
        )
        return _refuse(code, str(proof.get("reason") or "not a proven inversion"), ticket=ticket_id)

    remaining = [n for n in (tickets[ticket_id].get("needs") or []) if n != need_id]
    try:
        new_board = _ticket_fields_in_place(
            docs["board"].text_norm,
            ticket_id,
            {"needs": ",".join(remaining)} if remaining else {},
            remove=() if remaining else ("needs",),
            enforce_cap=False,
        )
    except ValueError as exc:
        return _refuse("VALIDATION_FAILED", str(exc), ticket=ticket_id)

    facts = proof.get("facts") or {}
    op_id = "needs-detach-" + uuid4_hex()
    event, line = _event_line(
        docs,
        log_tail,
        "DEC",
        ticket_id,
        agent,
        (
            f"needs edge detached via SAIOPS -- {ticket_id} no longer needs {need_id}; "
            f"proven inverted: {proof.get('reason')}; "
            f"open clauses "
            + ", ".join(f"{c['receipt']}:{c['clause']}" for c in (facts.get("open_clauses_owned_by_ticket") or []))
        ),
        now,
        op_id,
        root=root,
    )
    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"
    # STATE must move with the journal. A plan that declares the STATE
    # precondition but writes only LOG+BOARD leaves `last_event` one behind the
    # LOG tail, and the recovery verifier then refuses the whole transaction.
    new_state = patch_state(
        docs["state"].text_norm,
        {"last_event": event, "updated": utc, "agent": agent},
    )

    return build_plan(
        "needs_detach",
        agent,
        _identity(root),
        {
            "operation": "ticket_detach_needs",
            "ticket": ticket_id,
            "need": need_id,
            "receipts": list(facts.get("need_receipts") or []),
        },
        _docs_preconditions(docs, "state", "board", "log"),
        [
            *_log_targets(docs, new_log),
            _target(docs["board"], ".saipen/BOARD.md", "board", new_board),
            _target(docs["state"], ".saipen/STATE.md", "state", new_state),
        ],
        {
            "ok": True,
            "code": "NEEDS_EDGE_DETACHED",
            "ticket": ticket_id,
            "need": need_id,
            "remaining_needs": remaining,
            "open_clauses_owned": list(facts.get("open_clauses_owned_by_ticket") or []),
            # The edge was the ordering, not the park. The need is still
            # `## BLOCKED`, so a caller that assumes this command also frees it
            # would stop one canonical step early.
            "need_still_parked": facts.get("blocker_head"),
            "next_step": f"saipen ticket unblock {need_id} <decision>",
            "event_id": f"E-{event}",
        },
        op_id=op_id,
    )


@_state_guard
def detach_needs(
    project_root: Path | str,
    ticket_id: str,
    need_id: str,
    agent: str,
    *,
    dry_run: bool = False,
) -> Result:
    """Detach one mechanically-proven inverted `needs:` edge (T-1939)."""
    root = Path(project_root)
    now, utc = _now(), _utc_iso()
    plan = _plan_detach_needs(root, ticket_id, need_id, agent, now, utc)
    if isinstance(plan, Result):
        return plan
    if dry_run:
        return _render_plan(plan)
    return apply_plan(root, plan)


@_state_guard

def repair_metadata(

    project_root: Path | str,

    work: str,

    agent: str,

    *,

    field: str,

    to_target: str | None = None,

    legacy_unbound: bool = False,

    authority: str = "",

    dry_run: bool = False,

) -> Result:

    """Migrate malformed legacy metadata on historical DONE Work (T-1435)."""

    root = Path(project_root)

    now, utc = _now(), _utc_iso()

    plan = _plan_repair_metadata(

        root,

        work,

        agent,

        field=field,

        to_target=str(to_target or ""),

        legacy_unbound=bool(legacy_unbound),

        authority=authority,

        now=now,

        utc=utc,

    )

    if isinstance(plan, Result):

        return plan

    if dry_run:

        return _render_plan(plan)

    return apply_plan(root, plan)


def _plan_retire_source(

    root: Path,

    receipt_id: str,

    agent: str,

    *,

    reason: str,

    successor: str | None,

    note: str | None,

    now: str,

    utc: str,

) -> OperationPlan | Result:

    """Plan ONE receipt-only source retirement (T-1434 M3 / SRC-088).


    A stale, non-actionable Source is tombstoned out of CURRENT gating while

    every byte it ever held is preserved: cold copy first, hot surface out, the

    original tombstone shape recorded in the same journaled transaction as the

    LOG and STATE. No unresolved actionable requirement may be discarded -- the

    eligibility gate refuses first.

    """

    from . import intake

    from . import retirement as _ret


    receipt_id = str(receipt_id or "").strip().upper()

    reason = str(reason or "").strip().upper()

    successor = str(successor or "").strip().upper() or None

    note = str(note or "").strip() or None

    if not intake._valid_receipt_id(receipt_id):

        return _refuse("INVALID_ID", f"source {receipt_id!r}", receipt=receipt_id)

    if not _ret.valid_source_retirement_reason(reason):

        return _refuse(

            "RETIREMENT_REASON_UNKNOWN",

            f"reason {reason!r} is outside {'|'.join(_ret.SOURCE_RETIREMENT_REASONS)}",

            receipt=receipt_id,

        )


    docs, state, board, log_tail = _read(root)

    if board["errors"]:

        return _refuse(

            "VALIDATION_FAILED",

            "BOARD parse error(s): " + "; ".join(board["errors"][:3]),

            receipt=receipt_id,

        )

    index = intake._read_index(root)

    existing = (index.get("tombstones") or {}).get(receipt_id)

    if existing is not None:

        if _ret.is_retired_tombstone(existing):

            retirement = existing.get("retirement") or {}

            if retirement.get("reason") == reason and str(retirement.get("successor") or "") == str(

                successor or ""

            ):

                return Result(

                    ok=True,

                    code="ALREADY_RETIRED",

                    message=f"{receipt_id} is already retired for {reason}",

                    data={"receipt": receipt_id, "reason": reason},

                )

        return _refuse(

            "ALREADY_RETIRED",

            f"{receipt_id} already carries a tombstone; retirement never rewrites it",

            receipt=receipt_id,

        )


    problems = _ret.source_retirement_errors(

        root, receipt_id, reason=reason, successor=successor, note=note

    )

    if problems:

        first = problems[0]

        route = None

        marker = "requirement(s): "

        if marker in first:

            rid = first.split(marker, 1)[1].split(",", 1)[0].strip()

            # T-1383: a route is typed, not read -- `[...]` is shell glob syntax

            # the guard refuses, and a terminal disposition needs its evidence.

            route = f"saipen source disp {receipt_id} {rid} <DISPOSITION> --evidence <E-###>"

        return _refuse(

            "SOURCE_RETIREMENT_NOT_ELIGIBLE",

            f"{receipt_id} is not retirable for {reason}: " + "; ".join(problems[:3]),

            receipt=receipt_id,

            canonical_next_command=route,

        )


    try:

        seat = _seat_agent(state, docs["board"].text_norm, agent)

    except OwnershipSplitError as exc:

        return _refuse(

            "VALIDATION_FAILED",

            f"source retirement refuses a corrupt ownership snapshot: {exc}",

            receipt=receipt_id,

        )


    op_id = "retire-source-" + uuid4_hex()

    event, line = _producer_event(

        docs,

        log_tail,

        "DEC",

        _actor_provenance(

            state,

            agent,

            f"RETIRE-SOURCE {receipt_id} -- reason {reason}; original bytes preserved "

            f"to {_ret.retired_source_ref(receipt_id)}; successor "

            f"{successor or 'none'}; the receipt leaves CURRENT gating and its "

            "history stays readable",

        ),

        ticket=None,

        agent=agent,

        now=now,

        op_id=op_id,

    )

    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"

    shared = {

        "retired_at": utc,

        "retired_by": agent,

        "retirement_event": f"E-{event}",

        "source_reason": reason,

    }

    try:

        source_targets, tombstone = _ret.source_only_retirement_targets(

            root,

            receipt_id,

            reason=reason,

            successor=successor,

            note=note,

            shared=shared,

        )

        source_targets.append(_ret.index_target(root, {receipt_id: tombstone}))

    except ValueError as exc:

        return _refuse("VALIDATION_FAILED", str(exc), receipt=receipt_id)


    new_state = patch_state(

        docs["state"].text_norm,

        {"last_event": event, "updated": utc, "agent": seat},

    )

    new_state = _settle_stop_reason(new_state, docs["board"].text_norm, agent)

    if str(parse_state(new_state).get("task") or "none") == "none":

        from .router import route_next


        routed = route_next(new_state, docs["board"].text_norm, current_agent=agent)

        if routed.get("ok"):

            new_state = patch_state(new_state, {"next_action": routed["action"]})


    errors = validate_texts(

        new_state,

        docs["board"].text_norm,

        new_log,

        current_agent=agent,

        sealed_events=docs["_history"],

    )

    if errors:

        return _refuse(

            "VALIDATION_FAILED",

            "proposed source retirement fails fast validation: " + "; ".join(errors[:5]),

            receipt=receipt_id,

        )


    targets = [

        *_log_targets(docs, new_log),

        *source_targets,

        _target(docs["state"], ".saipen/STATE.md", "state", new_state),

    ]

    return build_plan(

        "source_retire",

        agent,

        _identity(root),

        {

            "operation": "source_retire",

            "receipt": receipt_id,

            "reason": reason,

            "successor": successor or "",

        },

        _docs_preconditions(docs, "state", "log"),

        targets,

        {

            "ok": True,

            "code": "RETIRED",

            "receipt": receipt_id,

            "reason": reason,

            "successor": successor or "",

            "event_id": f"E-{event}",

            "archive_ref": _ret.retired_source_ref(receipt_id),

        },

        op_id=op_id,

    )


@_state_guard

def retire_source(

    project_root: Path | str,

    receipt_id: str,

    agent: str,

    *,

    reason: str,

    successor: str | None = None,

    note: str | None = None,

    dry_run: bool = False,

) -> Result:

    """Retire ONE stale, non-actionable Source receipt without deleting history."""

    root = Path(project_root)

    now, utc = _now(), _utc_iso()

    plan = _plan_retire_source(

        root,

        receipt_id,

        agent,

        reason=reason,

        successor=successor,

        note=note,

        now=now,

        utc=utc,

    )

    if isinstance(plan, Result):

        return plan

    if dry_run:

        return _render_plan(plan)

    return apply_plan(root, plan)


def _plan_mark_source_body_lost(
    root: Path,
    receipt_id: str,
    agent: str,
    *,
    authority: str | None,
    authority_file: str | None,
    evidence: str,
    now: str,
    utc: str,
) -> OperationPlan | Result:
    """Plan ONE immutable SOURCE_BODY_LOST terminal transition (T-2325).

    Records provable body loss for an active receipt with live Work while
    requiring witnessed owner authority, preserving original metadata and
    digest verbatim, detaching the receipt from the active validation surface,
    and never fabricating body bytes, a Work Contract, coverage, or PASS.
    """
    import hashlib
    import json
    from . import history_retention as _hr
    from . import intake

    receipt_id = str(receipt_id or "").strip().upper()
    evidence = str(evidence or "").strip()
    authority = str(authority or "").strip().upper() or None
    authority_file = str(authority_file or "").strip() or None

    if not intake._valid_receipt_id(receipt_id):
        return _refuse("INVALID_ID", f"source {receipt_id!r}", receipt=receipt_id)
    if not evidence:
        return _refuse(
            "VALIDATION_FAILED",
            f"marking {receipt_id} as SOURCE_BODY_LOST requires non-empty --evidence describing the recovery search",
            receipt=receipt_id,
        )
    if authority and authority_file:
        return _refuse(
            "VALIDATION_FAILED",
            "supply either --authority SRC-### or --authority-file <path>, not both",
            receipt=receipt_id,
        )

    docs, state, board, log_tail = _read(root)
    if board["errors"]:
        return _refuse(
            "VALIDATION_FAILED",
            "BOARD parse error(s): " + "; ".join(board["errors"][:3]),
            receipt=receipt_id,
        )
    index = intake._read_index(root)
    existing_tomb = (index.get("tombstones") or {}).get(receipt_id)
    if existing_tomb is not None:
        if intake.is_body_lost_tombstone(existing_tomb) and not intake.body_lost_tombstone_errors(
            root, receipt_id, existing_tomb
        ):
            return Result(
                ok=True,
                code="ALREADY_BODY_LOST",
                message=f"{receipt_id} is already recorded as SOURCE_BODY_LOST",
                data={
                    "receipt": receipt_id,
                    "status": intake.BODY_LOST_STATUS,
                    "event_id": existing_tomb.get("event_id"),
                    "source_sha256": existing_tomb.get("source_sha256"),
                    "tombstone": existing_tomb,
                },
            )
        return _refuse(
            "SOURCE_ALREADY_TERMINAL",
            f"{receipt_id} already carries a terminal tombstone; SOURCE_BODY_LOST never rewrites it",
            receipt=receipt_id,
        )

    if receipt_id not in (index.get("active") or {}):
        return _refuse("TICKET_NOT_FOUND", f"no active receipt {receipt_id}", receipt=receipt_id)

    active_meta_rel = f".saipen/intake/active/{receipt_id}.meta.json"
    try:
        raw_meta_bytes = intake._read_owned_file(
            root, active_meta_rel, kind="source metadata", max_bytes=intake._META_MAX
        )
        meta = json.loads(raw_meta_bytes.decode("utf-8-sig"))
    except (FileNotFoundError, OSError, ValueError) as exc:
        return _refuse("SOURCE_CORRUPTION", f"{receipt_id} metadata unreadable: {exc}", receipt=receipt_id)
    if not isinstance(meta, dict):
        return _refuse("SOURCE_CORRUPTION", f"{receipt_id} metadata is not an object", receipt=receipt_id)

    source_sha256 = str(meta.get("source_sha256") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", source_sha256):
        return _refuse("SOURCE_CORRUPTION", f"{receipt_id} has invalid source_sha256", receipt=receipt_id)
    original_meta_sha256 = hashlib.sha256(raw_meta_bytes).hexdigest()

    # Body MUST genuinely be absent on disk.
    try:
        missing_body_rel = intake._canonical_body_rel(root, receipt_id, source_sha256, "active")
    except (OSError, ValueError) as exc:
        return _refuse("SOURCE_CORRUPTION", str(exc), receipt=receipt_id)
    if (root / missing_body_rel).exists():
        return _refuse(
            "SOURCE_BODY_PRESENT",
            f"{receipt_id} body is still present at {missing_body_rel}; SOURCE_BODY_LOST applies only when the body is provably absent",
            receipt=receipt_id,
        )

    # Witnessed owner authority check (receipt, operator file, or standing policy).
    auth_binding: dict[str, str]
    if authority:
        if authority == receipt_id:
            return _refuse(
                "AUTHORITY_REQUIRED",
                f"{receipt_id} cannot authorize its own body loss",
                receipt=receipt_id,
            )
        prob = _hr._authority_problem(root, authority)
        if prob:
            return _refuse("AUTHORITY_REQUIRED", prob, receipt=receipt_id)
        auth_entry = (index.get("active") or {}).get(authority) or (index.get("tombstones") or {}).get(authority) or {}
        auth_sha = str(auth_entry.get("source_sha256") or "")
        if not re.fullmatch(r"[0-9a-f]{64}", auth_sha):
            return _refuse(
                "AUTHORITY_REQUIRED",
                f"authority receipt {authority} lacks a valid source_sha256 digest",
                receipt=receipt_id,
            )
        auth_binding = {"kind": "receipt", "ref": authority, "sha256": auth_sha}
    elif authority_file:
        prob, basename, file_sha = _hr._authority_file_proof(authority_file)
        if prob or not basename or not file_sha:
            return _refuse("AUTHORITY_REQUIRED", prob or "invalid authority file", receipt=receipt_id)
        auth_binding = {"kind": "file", "ref": basename, "sha256": file_sha}
    else:
        policy = _hr.standing_policy(root)
        if policy is None or not _hr.policy_permits(policy, "source-body-loss"):
            return _refuse(
                "AUTHORITY_REQUIRED",
                f"marking {receipt_id} as SOURCE_BODY_LOST requires --authority SRC-###, --authority-file <path>, or an active standing policy permitting source-body-loss",
                receipt=receipt_id,
            )
        auth_binding = {
            "kind": "standing_policy",
            "ref": str(policy.get("record_path") or f"{_hr.RETENTION_REL}/{_hr.POLICY_FILE}"),
            "sha256": str(policy["record_sha256"]),
        }

    try:
        seat = _seat_agent(state, docs["board"].text_norm, agent)
    except OwnershipSplitError as exc:
        return _refuse(
            "VALIDATION_FAILED",
            f"SOURCE_BODY_LOST refuses a corrupt ownership snapshot: {exc}",
            receipt=receipt_id,
        )

    # Preserve any existing coverage/contract clauses as explicitly non-terminal
    # (never fabricated as VERIFIED/IMPLEMENTED); fail closed on malformed or
    # drifted coverage/contract rather than silently collapsing to empty dicts.
    loaded_ev = intake.load_active_evidence_for_loss(
        root, receipt_id, meta, require_coverage=False, require_contract=False
    )
    if not loaded_ev.get("ok"):
        return _refuse(
            str(loaded_ev.get("code") or "SOURCE_CORRUPTION"),
            str(loaded_ev.get("detail") or f"{receipt_id} active evidence invalid"),
            receipt=receipt_id,
        )

    dependent_clauses: list[dict] = []
    extra_targets: list[TargetPlan] = []
    archived_cov_sha: str | None = None
    archived_con_sha: str | None = None
    archived_revs_meta: list[dict] = []

    if loaded_ev["coverage_doc"] is not None:
        cov_rel = loaded_ev["coverage_rel"]
        cov_raw = loaded_ev["coverage_raw"]
        reqs = loaded_ev["coverage_doc"].get("requirements") or {}
        for rid, entry in sorted(reqs.items()):
            dependent_clauses.append(
                {
                    "rid": rid,
                    "text": str(entry.get("text") or ""),
                    "disposition": "UNKNOWN",
                    "non_terminal_reason": intake.BODY_LOST_STATUS,
                    "terminal": False,
                }
            )
        cold_cov_rel = f"{intake.BODY_LOST_DIR}/{receipt_id}.coverage.json"
        cold_cov_before = hash_bytes((root / cold_cov_rel).read_bytes()) if (root / cold_cov_rel).is_file() else ""
        archived_cov_sha = hashlib.sha256(cov_raw).hexdigest()
        extra_targets.append(
            TargetPlan(cold_cov_rel, "generic", cov_raw, cold_cov_before, hash_bytes(cov_raw))
        )
        extra_targets.append(
            TargetPlan(cov_rel, "generic", b"", hash_bytes(cov_raw), "", action="delete_file")
        )
    if loaded_ev["contract_doc"] is not None:
        con_rel = loaded_ev["contract_rel"]
        con_raw = loaded_ev["contract_raw"]
        cold_con_rel = f"{intake.BODY_LOST_DIR}/{receipt_id}.contract.json"
        cold_con_before = hash_bytes((root / cold_con_rel).read_bytes()) if (root / cold_con_rel).is_file() else ""
        archived_con_sha = hashlib.sha256(con_raw).hexdigest()
        extra_targets.append(
            TargetPlan(cold_con_rel, "generic", con_raw, cold_con_before, hash_bytes(con_raw))
        )
        extra_targets.append(
            TargetPlan(con_rel, "generic", b"", hash_bytes(con_raw), "", action="delete_file")
        )
    for rev_num, rev_rel, rev_name, rev_raw in loaded_ev["revisions"]:
        cold_rev_rel = f"{intake.BODY_LOST_DIR}/{rev_name}"
        cold_rev_before = hash_bytes((root / cold_rev_rel).read_bytes()) if (root / cold_rev_rel).is_file() else ""
        archived_revs_meta.append(
            {"revision": rev_num, "ref": cold_rev_rel, "sha256": hashlib.sha256(rev_raw).hexdigest()}
        )
        extra_targets.append(
            TargetPlan(cold_rev_rel, "generic", rev_raw, cold_rev_before, hash_bytes(rev_raw))
        )
        extra_targets.append(
            TargetPlan(rev_rel, "generic", b"", hash_bytes(rev_raw), "", action="delete_file")
        )

    op_id = "source-body-lost-" + uuid4_hex()
    linked_work = meta.get("linked_work")
    event, line = _producer_event(
        docs,
        log_tail,
        "DEC",
        _actor_provenance(
            state,
            agent,
            f"SOURCE_BODY_LOST {receipt_id} -- linked_work {linked_work or 'none'}; "
            f"source_sha256 {source_sha256}; missing {missing_body_rel}; "
            f"authority {auth_binding['kind']}:{auth_binding['ref']} sha256:{auth_binding['sha256']}; "
            f"evidence: {evidence}",
        ),
        ticket=linked_work if isinstance(linked_work, str) and re.fullmatch(r"T-\d+", linked_work) else None,
        agent=agent,
        now=now,
        op_id=op_id,
    )
    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"
    event_id = f"E-{event}"

    archive_meta_rel = f"{intake.BODY_LOST_DIR}/{receipt_id}.meta.json"
    archived_meta = json.loads(json.dumps(meta))
    archived_meta["status"] = intake.BODY_LOST_STATUS
    archived_meta["storage_status"] = "BODY_LOST"
    archived_meta["body_loss"] = {
        "missing_body_path": missing_body_rel,
        "search_evidence": evidence,
        "authority": auth_binding,
        "recorded_at": utc,
        "recorded_by": agent,
        "event_id": event_id,
        "original_meta_sha256": original_meta_sha256,
    }
    archived_meta_bytes = intake._json_bytes(archived_meta)
    archived_meta_sha256 = hashlib.sha256(archived_meta_bytes).hexdigest()

    tombstone = {
        "schema_version": intake.SCHEMA_VERSION,
        "receipt_id": receipt_id,
        "status": intake.BODY_LOST_STATUS,
        "source_sha256": source_sha256,
        "original_meta_sha256": original_meta_sha256,
        "archived_meta_sha256": archived_meta_sha256,
        "linked_work": linked_work,
        "missing_body_path": missing_body_rel,
        "search_evidence": evidence,
        "authority": auth_binding,
        "recorded_at": utc,
        "recorded_by": agent,
        "event_id": event_id,
        "archive_ref": archive_meta_rel,
        "archived_coverage_sha256": archived_cov_sha,
        "archived_contract_sha256": archived_con_sha,
        "archived_revisions": archived_revs_meta,
        "dependent_clauses": dependent_clauses,
        "accepted_loss": True,
    }
    tomb_rel = f".saipen/intake/tombstones/{receipt_id}.json"
    tomb_bytes = intake._json_bytes(tombstone)

    new_index = json.loads(json.dumps(index))
    new_index.setdefault("active", {}).pop(receipt_id, None)
    new_index.setdefault("tombstones", {})[receipt_id] = tombstone
    index_rel = ".saipen/intake/index.json"
    index_before = hash_bytes((root / index_rel).read_bytes()) if (root / index_rel).is_file() else ""
    index_bytes = intake._json_bytes(new_index)

    archive_meta_before = hash_bytes((root / archive_meta_rel).read_bytes()) if (root / archive_meta_rel).is_file() else ""
    tomb_before = hash_bytes((root / tomb_rel).read_bytes()) if (root / tomb_rel).is_file() else ""

    source_targets = [
        TargetPlan(archive_meta_rel, "generic", archived_meta_bytes, archive_meta_before, hash_bytes(archived_meta_bytes)),
        TargetPlan(tomb_rel, "generic", tomb_bytes, tomb_before, hash_bytes(tomb_bytes)),
        TargetPlan(index_rel, "generic", index_bytes, index_before, hash_bytes(index_bytes)),
        TargetPlan(active_meta_rel, "generic", b"", hash_bytes(raw_meta_bytes), "", action="delete_file"),
        *extra_targets,
    ]

    new_state = patch_state(
        docs["state"].text_norm,
        {"last_event": event, "updated": utc, "agent": seat},
    )
    errors = validate_texts(
        new_state,
        docs["board"].text_norm,
        new_log,
        current_agent=agent,
        sealed_events=docs["_history"],
    )
    if errors:
        return _refuse(
            "VALIDATION_FAILED",
            "proposed SOURCE_BODY_LOST fails fast validation: " + "; ".join(errors[:5]),
            receipt=receipt_id,
        )

    targets = [
        *_log_targets(docs, new_log),
        *source_targets,
        _target(docs["state"], ".saipen/STATE.md", "state", new_state),
    ]
    return build_plan(
        "source_mark_body_lost",
        agent,
        _identity(root),
        {
            "operation": "source_mark_body_lost",
            "receipt": receipt_id,
            "authority": auth_binding,
            "missing_body_path": missing_body_rel,
        },
        _docs_preconditions(docs, "state", "log"),
        targets,
        {
            "ok": True,
            "code": intake.BODY_LOST_STATUS,
            "receipt": receipt_id,
            "status": intake.BODY_LOST_STATUS,
            "source_sha256": source_sha256,
            "original_meta_sha256": original_meta_sha256,
            "linked_work": linked_work,
            "missing_body_path": missing_body_rel,
            "authority": auth_binding,
            "event_id": event_id,
            "archive_ref": archive_meta_rel,
            "dependent_clauses": dependent_clauses,
        },
        op_id=op_id,
    )


@_state_guard
def mark_source_body_lost(
    project_root: Path | str,
    receipt_id: str,
    agent: str,
    *,
    authority: str | None = None,
    authority_file: str | None = None,
    evidence: str = "",
    dry_run: bool = False,
) -> Result:
    """Record a provably absent active source body as immutable SOURCE_BODY_LOST (T-2325)."""
    root = Path(project_root)
    now, utc = _now(), _utc_iso()
    plan = _plan_mark_source_body_lost(
        root,
        receipt_id,
        agent,
        authority=authority,
        authority_file=authority_file,
        evidence=evidence,
        now=now,
        utc=utc,
    )
    if isinstance(plan, Result):
        return plan
    if dry_run:
        return _render_plan(plan)
    return apply_plan(root, plan)


def _plan_accept_source_work_loss(
    root: Path,
    receipt_id: str,
    work_id: str,
    agent: str,
    *,
    authority: str | None,
    authority_file: str | None,
    note: str,
    coverage_unrecoverable: bool = False,
    coverage_loss_authority: str | None = None,
    coverage_loss_authority_file: str | None = None,
    coverage_loss_evidence: str = "",
    now: str,
    utc: str,
) -> OperationPlan | Result:
    """Plan ONE immutable SOURCE_WORK_LOST accepted-loss transition (F1).

    Closes an active source receipt whose primary Work row is provably absent
    from BOARD.md with NO scrub evidence (`ROW_LOST`, `evidence: null`), without
    fabricating a Work row or PASS evidence:
      - requires witnessed operator authority (--authority SRC-### or --authority-file);
      - validates active contract, revisions, and coverage fail-closed before mutation;
      - preserves original receipt body AND original coverage bytes verbatim in
        .saipen/archive/work-lost/;
      - marks every open requirement HISTORY_LOST (non-PASS terminal class), while
        preserving previously genuine terminal dispositions verbatim;
      - distinguishes legitimately empty inventory from missing mandatory coverage
        (explicitly refusing missing coverage unless separately authorized under
        `coverage_unrecoverable`, never conflating unknown count with zero);
      - binds all archived evidence artifacts to immutable SHA-256 digests in the
        tombstone, archived metadata, and LOG DEC event;
      - never touches BOARD.md and never writes IMPLEMENTED/VERIFIED/PASS.
    """
    import hashlib
    import json
    from . import board_scrub
    from . import history_retention as _hr
    from . import intake

    receipt_id = str(receipt_id or "").strip().upper()
    work_id = str(work_id or "").strip().upper()
    note = str(note or "").strip()
    authority = str(authority or "").strip().upper() or None
    authority_file = str(authority_file or "").strip() or None
    coverage_loss_authority = str(coverage_loss_authority or "").strip().upper() or None
    coverage_loss_authority_file = str(coverage_loss_authority_file or "").strip() or None
    coverage_loss_evidence = str(coverage_loss_evidence or "").strip()

    if not intake._valid_receipt_id(receipt_id):
        return _refuse("INVALID_ID", f"source {receipt_id!r}", receipt=receipt_id)
    if not re.fullmatch(r"T-\d+", work_id):
        return _refuse("INVALID_ID", f"work {work_id!r}", receipt=receipt_id)
    if authority and authority_file:
        return _refuse(
            "VALIDATION_FAILED",
            "supply either --authority SRC-### or --authority-file <path>, not both",
            receipt=receipt_id,
        )
    if coverage_loss_authority and coverage_loss_authority_file:
        return _refuse(
            "VALIDATION_FAILED",
            "supply either --coverage-loss-authority SRC-### or --coverage-loss-authority-file <path>, not both",
            receipt=receipt_id,
        )
    if (coverage_loss_authority or coverage_loss_authority_file or coverage_loss_evidence) and not coverage_unrecoverable:
        return _refuse(
            "VALIDATION_FAILED",
            "coverage-loss recovery options require --coverage-unrecoverable",
            receipt=receipt_id,
        )

    docs, state, board, log_tail = _read(root)
    if board["errors"]:
        return _refuse(
            "VALIDATION_FAILED",
            "BOARD parse error(s): " + "; ".join(board["errors"][:3]),
            receipt=receipt_id,
        )
    index = intake._read_index(root)
    existing_tomb = (index.get("tombstones") or {}).get(receipt_id)
    if existing_tomb is not None:
        if (
            intake.is_work_lost_tombstone(existing_tomb)
            and existing_tomb.get("lost_work") == work_id
            and not intake.work_lost_tombstone_errors(root, receipt_id, existing_tomb)
        ):
            return Result(
                ok=True,
                code="ALREADY_WORK_LOST",
                message=f"{receipt_id} is already recorded as SOURCE_WORK_LOST for {work_id}",
                data={
                    "receipt": receipt_id,
                    "lost_work": work_id,
                    "status": intake.WORK_LOST_STATUS,
                    "event_id": existing_tomb.get("event_id"),
                    "source_sha256": existing_tomb.get("source_sha256"),
                    "coverage_state": existing_tomb.get("coverage_state"),
                    "requirement_count_known": existing_tomb.get("requirement_count_known"),
                    "history_lost_requirements": existing_tomb.get("history_lost_requirements"),
                    "tombstone": existing_tomb,
                },
            )
        return _refuse(
            "SOURCE_ALREADY_TERMINAL",
            f"{receipt_id} already carries a terminal tombstone; SOURCE_WORK_LOST never rewrites it",
            receipt=receipt_id,
        )

    if receipt_id not in (index.get("active") or {}):
        return _refuse("TICKET_NOT_FOUND", f"no active receipt {receipt_id}", receipt=receipt_id)

    active_meta_rel = f".saipen/intake/active/{receipt_id}.meta.json"
    try:
        raw_meta_bytes = intake._read_owned_file(
            root, active_meta_rel, kind="source metadata", max_bytes=intake._META_MAX
        )
        meta = json.loads(raw_meta_bytes.decode("utf-8-sig"))
    except (FileNotFoundError, OSError, ValueError) as exc:
        return _refuse("SOURCE_CORRUPTION", f"{receipt_id} metadata unreadable: {exc}", receipt=receipt_id)
    if not isinstance(meta, dict):
        return _refuse("SOURCE_CORRUPTION", f"{receipt_id} metadata is not an object", receipt=receipt_id)

    linked_work = str(meta.get("linked_work") or "").strip().upper()
    if linked_work != work_id:
        return _refuse(
            "WORK_LINK_MISMATCH",
            f"{receipt_id} is linked to {linked_work or 'none'}, not {work_id}",
            receipt=receipt_id,
        )

    tickets = board.get("tickets") or {}
    if work_id in tickets:
        return _refuse(
            "WORK_ROW_PRESENT",
            f"{work_id} is still present on BOARD.md; accept-work-loss applies only to provably lost Work rows",
            receipt=receipt_id,
        )

    pruned_map = board_scrub.pruned_rows(root, [work_id])
    if work_id in pruned_map:
        return _refuse(
            "WORK_ROW_RECOVERABLE",
            f"{work_id} has scrub recovery evidence ({pruned_map[work_id][1]}); run `saipen source recover --confirm` instead of accept-work-loss",
            receipt=receipt_id,
            canonical_next_command="saipen source recover --confirm",
        )

    source_sha256 = str(meta.get("source_sha256") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", source_sha256):
        return _refuse("SOURCE_CORRUPTION", f"{receipt_id} has invalid source_sha256", receipt=receipt_id)
    original_meta_sha256 = hashlib.sha256(raw_meta_bytes).hexdigest()

    active_body_rel = f".saipen/intake/active/{receipt_id}.md"
    try:
        raw_body_bytes = intake._read_owned_file(
            root, active_body_rel, kind="source body", max_bytes=intake._BODY_MAX
        )
    except FileNotFoundError:
        return _refuse(
            "SOURCE_BODY_MISSING",
            f"{receipt_id} body is missing at {active_body_rel}; use `saipen source mark-body-lost` instead",
            receipt=receipt_id,
        )
    except (OSError, ValueError) as exc:
        return _refuse("SOURCE_CORRUPTION", f"{receipt_id} body unreadable: {exc}", receipt=receipt_id)
    if hashlib.sha256(raw_body_bytes).hexdigest() != source_sha256:
        return _refuse(
            "SOURCE_CORRUPTION",
            f"{receipt_id} body sha256 does not match recorded source_sha256",
            receipt=receipt_id,
        )

    def _resolve_auth(auth_rcpt: str | None, auth_fp: str | None, purpose: str) -> tuple[dict[str, str] | None, Result | None]:
        if auth_rcpt:
            if auth_rcpt == receipt_id:
                return None, _refuse(
                    "AUTHORITY_REQUIRED",
                    f"{receipt_id} cannot authorize its own {purpose}",
                    receipt=receipt_id,
                )
            prob = _hr._authority_problem(root, auth_rcpt)
            if prob:
                return None, _refuse("AUTHORITY_REQUIRED", prob, receipt=receipt_id)
            auth_entry = (index.get("active") or {}).get(auth_rcpt) or (index.get("tombstones") or {}).get(auth_rcpt) or {}
            auth_sha = str(auth_entry.get("source_sha256") or "")
            if not re.fullmatch(r"[0-9a-f]{64}", auth_sha):
                return None, _refuse(
                    "AUTHORITY_REQUIRED",
                    f"authority receipt {auth_rcpt} lacks a valid source_sha256 digest",
                    receipt=receipt_id,
                )
            return {"kind": "receipt", "ref": auth_rcpt, "sha256": auth_sha}, None
        if auth_fp:
            prob, basename, file_sha = _hr._authority_file_proof(auth_fp)
            if prob or not basename or not file_sha:
                return None, _refuse("AUTHORITY_REQUIRED", prob or "invalid authority file", receipt=receipt_id)
            return {"kind": "file", "ref": basename, "sha256": file_sha}, None
        return None, None

    auth_binding, auth_err = _resolve_auth(authority, authority_file, "work-loss acceptance")
    if auth_err is not None:
        return auth_err
    if auth_binding is None:
        return _refuse(
            "AUTHORITY_REQUIRED",
            f"accepting work loss for {receipt_id} ({work_id}) requires --authority SRC-### or --authority-file <path>",
            receipt=receipt_id,
        )

    cov_auth_binding: dict[str, str] | None = None
    if coverage_unrecoverable:
        cov_auth_binding, cov_auth_err = _resolve_auth(
            coverage_loss_authority, coverage_loss_authority_file, "unrecoverable-coverage recovery"
        )
        if cov_auth_err is not None:
            return cov_auth_err
        if cov_auth_binding is None:
            return _refuse(
                "AUTHORITY_REQUIRED",
                f"--coverage-unrecoverable for {receipt_id} requires separate --coverage-loss-authority SRC-### or --coverage-loss-authority-file <path>",
                receipt=receipt_id,
            )
        if not coverage_loss_evidence:
            return _refuse(
                "VALIDATION_FAILED",
                f"--coverage-unrecoverable for {receipt_id} requires non-empty --coverage-loss-evidence",
                receipt=receipt_id,
            )

    try:
        seat = _seat_agent(state, docs["board"].text_norm, agent)
    except OwnershipSplitError as exc:
        return _refuse(
            "VALIDATION_FAILED",
            f"SOURCE_WORK_LOST refuses a corrupt ownership snapshot: {exc}",
            receipt=receipt_id,
        )

    # Validate active contract, revisions, and coverage strictly fail-closed before planning any mutation.
    loaded_ev = intake.load_active_evidence_for_loss(
        root,
        receipt_id,
        meta,
        require_coverage=not coverage_unrecoverable,
        require_contract=not coverage_unrecoverable,
    )
    if not loaded_ev.get("ok"):
        return _refuse(
            str(loaded_ev.get("code") or "SOURCE_CORRUPTION"),
            str(loaded_ev.get("detail") or f"{receipt_id} active evidence invalid"),
            receipt=receipt_id,
        )
    if coverage_unrecoverable and loaded_ev["coverage_doc"] is not None:
        return _refuse(
            "VALIDATION_FAILED",
            f"{receipt_id} active coverage exists at {loaded_ev['coverage_rel']}; do not pass --coverage-unrecoverable when coverage is present",
            receipt=receipt_id,
        )

    op_id = "source-work-lost-" + uuid4_hex()
    next_event_id = f"E-{(log_tail or 0) + 1}"

    coverage_state = str(loaded_ev["coverage_state"])
    requirement_count_known = coverage_state in (
        intake.COVERAGE_STATE_PRESENT,
        intake.COVERAGE_STATE_EMPTY,
    )
    req_records: list[dict] = []
    history_lost_count: int | None = 0 if requirement_count_known else None
    extra_targets: list[TargetPlan] = []

    archive_cov_rel: str | None = None
    archived_cov_sha: str | None = None
    archive_orig_cov_rel: str | None = None
    orig_cov_sha: str | None = None
    archive_con_rel: str | None = None
    archived_con_sha: str | None = None
    archived_revs_meta: list[dict] = []

    if loaded_ev["coverage_doc"] is not None:
        cov_rel = loaded_ev["coverage_rel"]
        cov_raw = loaded_ev["coverage_raw"]
        cov_doc = json.loads(json.dumps(loaded_ev["coverage_doc"]))
        reqs = cov_doc.get("requirements") or {}
        hl_total = 0
        for rid, entry in sorted(reqs.items()):
            prior_disp = str(entry["disposition"]).upper()
            was_open = prior_disp not in intake.TERMINAL_DISPOSITIONS
            if was_open:
                entry["disposition"] = intake.HISTORY_LOST_DISPOSITION
                entry["prior_disposition"] = prior_disp
                entry["non_terminal_reason"] = intake.WORK_LOST_STATUS
                entry["terminal_class"] = "non_pass_accepted_loss"
                entry["evidence"] = next_event_id
                hl_total += 1
            req_records.append(
                {
                    "rid": rid,
                    "text": str(entry["text"]),
                    "disposition": str(entry["disposition"]),
                    "prior_disposition": prior_disp,
                    "was_open": was_open,
                    "terminal_class": "non_pass_accepted_loss" if was_open else "prior_terminal",
                }
            )
        history_lost_count = hl_total
        archived_cov_bytes = intake._json_bytes(cov_doc)
        archive_cov_rel = f"{intake.WORK_LOST_DIR}/{receipt_id}.coverage.json"
        archived_cov_sha = hashlib.sha256(archived_cov_bytes).hexdigest()
        archive_orig_cov_rel = f"{intake.WORK_LOST_DIR}/{receipt_id}.coverage.original.json"
        orig_cov_sha = hashlib.sha256(cov_raw).hexdigest()

        cold_cov_before = hash_bytes((root / archive_cov_rel).read_bytes()) if (root / archive_cov_rel).is_file() else ""
        orig_cov_before = hash_bytes((root / archive_orig_cov_rel).read_bytes()) if (root / archive_orig_cov_rel).is_file() else ""
        extra_targets.append(
            TargetPlan(archive_cov_rel, "generic", archived_cov_bytes, cold_cov_before, hash_bytes(archived_cov_bytes))
        )
        extra_targets.append(
            TargetPlan(archive_orig_cov_rel, "generic", cov_raw, orig_cov_before, hash_bytes(cov_raw))
        )
        extra_targets.append(
            TargetPlan(cov_rel, "generic", b"", hash_bytes(cov_raw), "", action="delete_file")
        )
    elif loaded_ev["contract_doc"] is not None:
        # Coverage genuinely unrecoverable, but contract clauses are preserved honestly as
        # non-PASS accepted-loss with unknown prior disposition (never conflated with 0).
        for rid, clause in sorted((loaded_ev["contract_doc"].get("clauses") or {}).items()):
            req_records.append(
                {
                    "rid": rid,
                    "text": str(clause["text"]),
                    "disposition": intake.HISTORY_LOST_DISPOSITION,
                    "prior_disposition": "UNKNOWN_COVERAGE_LOST",
                    "was_open": True,
                    "terminal_class": "non_pass_coverage_unrecoverable",
                }
            )

    if loaded_ev["contract_doc"] is not None:
        con_rel = loaded_ev["contract_rel"]
        con_raw = loaded_ev["contract_raw"]
        archive_con_rel = f"{intake.WORK_LOST_DIR}/{receipt_id}.contract.json"
        archived_con_sha = hashlib.sha256(con_raw).hexdigest()
        cold_con_before = hash_bytes((root / archive_con_rel).read_bytes()) if (root / archive_con_rel).is_file() else ""
        extra_targets.append(
            TargetPlan(archive_con_rel, "generic", con_raw, cold_con_before, hash_bytes(con_raw))
        )
        extra_targets.append(
            TargetPlan(con_rel, "generic", b"", hash_bytes(con_raw), "", action="delete_file")
        )
    for rev_num, rev_rel, rev_name, rev_raw in loaded_ev["revisions"]:
        cold_rev_rel = f"{intake.WORK_LOST_DIR}/{rev_name}"
        cold_rev_before = hash_bytes((root / cold_rev_rel).read_bytes()) if (root / cold_rev_rel).is_file() else ""
        archived_revs_meta.append(
            {"revision": rev_num, "ref": cold_rev_rel, "sha256": hashlib.sha256(rev_raw).hexdigest()}
        )
        extra_targets.append(
            TargetPlan(cold_rev_rel, "generic", rev_raw, cold_rev_before, hash_bytes(rev_raw))
        )
        extra_targets.append(
            TargetPlan(rev_rel, "generic", b"", hash_bytes(rev_raw), "", action="delete_file")
        )

    hl_label = "unknown" if history_lost_count is None else str(history_lost_count)
    cov_auth_clause = (
        f"; coverage_state={coverage_state}; "
        f"coverage_loss_authority {cov_auth_binding['kind']}:{cov_auth_binding['ref']} sha256:{cov_auth_binding['sha256']}"
        if cov_auth_binding is not None
        else f"; coverage_state={coverage_state}"
    )
    event, line = _producer_event(
        docs,
        log_tail,
        "DEC",
        _actor_provenance(
            state,
            agent,
            f"SOURCE_WORK_LOST {receipt_id} -- lost_work {work_id}; "
            f"source_sha256 {source_sha256}; "
            f"authority {auth_binding['kind']}:{auth_binding['ref']} sha256:{auth_binding['sha256']}; "
            f"requirements_marked_history_lost={hl_label}{cov_auth_clause}; "
            f"non-PASS accepted loss, receipt archived verbatim, no Work row fabricated"
            + (f"; note: {note}" if note else ""),
        ),
        ticket=None,
        agent=agent,
        now=now,
        op_id=op_id,
    )
    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"
    event_id = f"E-{event}"

    archive_body_rel = f"{intake.WORK_LOST_DIR}/{receipt_id}.md"
    archive_meta_rel = f"{intake.WORK_LOST_DIR}/{receipt_id}.meta.json"
    archived_meta = json.loads(json.dumps(meta))
    archived_meta["status"] = intake.WORK_LOST_STATUS
    archived_meta["storage_status"] = "WORK_LOST"
    work_loss_meta: dict[str, object] = {
        "lost_work": work_id,
        "authority": auth_binding,
        "recorded_at": utc,
        "recorded_by": agent,
        "event_id": event_id,
        "original_meta_sha256": original_meta_sha256,
        "coverage_state": coverage_state,
        "note": note or None,
    }
    if cov_auth_binding is not None:
        work_loss_meta["coverage_loss_authority"] = cov_auth_binding
        work_loss_meta["coverage_loss_evidence"] = coverage_loss_evidence
    archived_meta["work_loss"] = work_loss_meta
    archived_meta_bytes = intake._json_bytes(archived_meta)
    archived_meta_sha256 = hashlib.sha256(archived_meta_bytes).hexdigest()

    tombstone: dict[str, object] = {
        "schema_version": intake.SCHEMA_VERSION,
        "receipt_id": receipt_id,
        "status": intake.WORK_LOST_STATUS,
        "source_sha256": source_sha256,
        "original_meta_sha256": original_meta_sha256,
        "archived_meta_sha256": archived_meta_sha256,
        "lost_work": work_id,
        "authority": auth_binding,
        "recorded_at": utc,
        "recorded_by": agent,
        "event_id": event_id,
        "archive_ref": archive_body_rel,
        "archive_meta_ref": archive_meta_rel,
        "archive_coverage_ref": archive_cov_rel,
        "archived_coverage_sha256": archived_cov_sha,
        "archive_original_coverage_ref": archive_orig_cov_rel,
        "original_coverage_sha256": orig_cov_sha,
        "archive_contract_ref": archive_con_rel,
        "archived_contract_sha256": archived_con_sha,
        "archived_revisions": archived_revs_meta,
        "coverage_state": coverage_state,
        "requirement_count_known": requirement_count_known,
        "requirements": req_records,
        "history_lost_requirements": history_lost_count,
        "accepted_loss": True,
    }
    if cov_auth_binding is not None:
        tombstone["coverage_loss_authority"] = cov_auth_binding
        tombstone["coverage_loss_evidence"] = coverage_loss_evidence
    tomb_rel = f".saipen/intake/tombstones/{receipt_id}.json"
    tomb_bytes = intake._json_bytes(tombstone)

    new_index = json.loads(json.dumps(index))
    new_index.setdefault("active", {}).pop(receipt_id, None)
    new_index.setdefault("tombstones", {})[receipt_id] = tombstone
    index_rel = ".saipen/intake/index.json"
    index_before = hash_bytes((root / index_rel).read_bytes()) if (root / index_rel).is_file() else ""
    index_bytes = intake._json_bytes(new_index)

    archive_body_before = hash_bytes((root / archive_body_rel).read_bytes()) if (root / archive_body_rel).is_file() else ""
    archive_meta_before = hash_bytes((root / archive_meta_rel).read_bytes()) if (root / archive_meta_rel).is_file() else ""
    tomb_before = hash_bytes((root / tomb_rel).read_bytes()) if (root / tomb_rel).is_file() else ""

    source_targets = [
        TargetPlan(archive_body_rel, "generic", raw_body_bytes, archive_body_before, hash_bytes(raw_body_bytes)),
        TargetPlan(archive_meta_rel, "generic", archived_meta_bytes, archive_meta_before, hash_bytes(archived_meta_bytes)),
        TargetPlan(tomb_rel, "generic", tomb_bytes, tomb_before, hash_bytes(tomb_bytes)),
        TargetPlan(index_rel, "generic", index_bytes, index_before, hash_bytes(index_bytes)),
        TargetPlan(active_body_rel, "generic", b"", hash_bytes(raw_body_bytes), "", action="delete_file"),
        TargetPlan(active_meta_rel, "generic", b"", hash_bytes(raw_meta_bytes), "", action="delete_file"),
        *extra_targets,
    ]

    new_state = patch_state(
        docs["state"].text_norm,
        {"last_event": event, "updated": utc, "agent": seat},
    )
    errors = validate_texts(
        new_state,
        docs["board"].text_norm,
        new_log,
        current_agent=agent,
        sealed_events=docs["_history"],
    )
    if errors:
        return _refuse(
            "VALIDATION_FAILED",
            "proposed SOURCE_WORK_LOST fails fast validation: " + "; ".join(errors[:5]),
            receipt=receipt_id,
        )

    targets = [
        *_log_targets(docs, new_log),
        *source_targets,
        _target(docs["state"], ".saipen/STATE.md", "state", new_state),
    ]
    expected_payload: dict[str, object] = {
        "ok": True,
        "code": intake.WORK_LOST_STATUS,
        "receipt": receipt_id,
        "lost_work": work_id,
        "status": intake.WORK_LOST_STATUS,
        "source_sha256": source_sha256,
        "original_meta_sha256": original_meta_sha256,
        "archived_meta_sha256": archived_meta_sha256,
        "authority": auth_binding,
        "event_id": event_id,
        "archive_ref": archive_body_rel,
        "archive_meta_ref": archive_meta_rel,
        "archive_coverage_ref": archive_cov_rel,
        "archived_coverage_sha256": archived_cov_sha,
        "archive_original_coverage_ref": archive_orig_cov_rel,
        "original_coverage_sha256": orig_cov_sha,
        "archive_contract_ref": archive_con_rel,
        "archived_contract_sha256": archived_con_sha,
        "archived_revisions": archived_revs_meta,
        "coverage_state": coverage_state,
        "requirement_count_known": requirement_count_known,
        "requirements": req_records,
        "history_lost_requirements": history_lost_count,
        "accepted_loss": True,
    }
    if cov_auth_binding is not None:
        expected_payload["coverage_loss_authority"] = cov_auth_binding
        expected_payload["coverage_loss_evidence"] = coverage_loss_evidence
    return build_plan(
        "source_accept_work_loss",
        agent,
        _identity(root),
        {
            "operation": "source_accept_work_loss",
            "receipt": receipt_id,
            "lost_work": work_id,
            "authority": auth_binding,
            "coverage_state": coverage_state,
        },
        _docs_preconditions(docs, "state", "log"),
        targets,
        expected_payload,
        op_id=op_id,
    )


@_state_guard
def accept_source_work_loss(
    project_root: Path | str,
    receipt_id: str,
    work_id: str,
    agent: str,
    *,
    authority: str | None = None,
    authority_file: str | None = None,
    note: str = "",
    coverage_unrecoverable: bool = False,
    coverage_loss_authority: str | None = None,
    coverage_loss_authority_file: str | None = None,
    coverage_loss_evidence: str = "",
    dry_run: bool = False,
) -> Result:
    """Record authority-witnessed work-row loss as immutable SOURCE_WORK_LOST (F1)."""
    root = Path(project_root)
    now, utc = _now(), _utc_iso()
    plan = _plan_accept_source_work_loss(
        root,
        receipt_id,
        work_id,
        agent,
        authority=authority,
        authority_file=authority_file,
        note=note,
        coverage_unrecoverable=coverage_unrecoverable,
        coverage_loss_authority=coverage_loss_authority,
        coverage_loss_authority_file=coverage_loss_authority_file,
        coverage_loss_evidence=coverage_loss_evidence,
        now=now,
        utc=utc,
    )
    if isinstance(plan, Result):
        return plan
    if dry_run:
        return _render_plan(plan)
    return apply_plan(root, plan)


def _plan_decompose_closed_source(
    root: Path,
    receipt_id: str,
    agent: str,
    *,
    clauses: list[dict],
    successor_work: str | None,
    now: str,
    utc: str,
) -> OperationPlan | Result:
    """Decompose a CLOSED/ARCHIVED source receipt into an active successor carrier (T-2327).

    Leaves the closed receipt's archived body, metadata, contract, coverage,
    revisions and tombstone byte-for-byte immutable while creating or binding
    an active successor receipt + open Work carrying both verified and
    unresolved clauses without fabricating evidence.
    """
    import hashlib
    import json
    from . import intake
    from .board import set_ticket_field

    receipt_id = str(receipt_id or "").strip().upper()
    successor_work = str(successor_work or "").strip().upper() or None
    if not intake._valid_receipt_id(receipt_id):
        return _refuse("INVALID_ID", f"source {receipt_id!r}", receipt=receipt_id)
    if not isinstance(clauses, list) or not clauses:
        return _refuse(
            "VALIDATION_FAILED",
            "post-closure decomposition requires a non-empty list of clauses",
            receipt=receipt_id,
        )

    docs, state, board, log_tail = _read(root)
    if board["errors"]:
        return _refuse(
            "VALIDATION_FAILED",
            "BOARD parse error(s): " + "; ".join(board["errors"][:3]),
            receipt=receipt_id,
        )
    index = intake._read_index(root)
    tomb = (index.get("tombstones") or {}).get(receipt_id)
    if tomb is None or tomb.get("status") != intake.CLOSED_STATUS:
        return _refuse(
            "SOURCE_NOT_CLOSED",
            f"{receipt_id} is not a CLOSED archived receipt (use `saipen source req` before closure)",
            receipt=receipt_id,
        )
    try:
        _closed_meta, closed_contract, _closed_cov, _closed_summary = intake._closed_archive_bundle(
            root, receipt_id, tomb, allow_active_fallback=False
        )
    except (FileNotFoundError, OSError, ValueError) as exc:
        return _refuse(
            "SOURCE_CORRUPTION",
            f"closed receipt {receipt_id} archive bundle is invalid: {exc}",
            receipt=receipt_id,
        )

    historical_digests = {
        "origin_receipt": receipt_id,
        "origin_source_sha256": str(tomb.get("source_sha256") or ""),
        "origin_meta_sha256": hashlib.sha256(
            (root / f".saipen/archive/source/{receipt_id}.meta.json").read_bytes()
        ).hexdigest(),
        "origin_contract_sha256": hashlib.sha256(
            (root / f".saipen/archive/source/{receipt_id}.contract.json").read_bytes()
        ).hexdigest(),
        "origin_coverage_sha256": hashlib.sha256(
            (root / f".saipen/archive/source/{receipt_id}.coverage.json").read_bytes()
        ).hexdigest(),
        "origin_revision": int(closed_contract.get("interpretation_revision", 0)),
    }

    normalized_clauses: list[dict] = []
    seen_origin_refs: set[str] = set()
    for idx_i, raw in enumerate(clauses, 1):
        if not isinstance(raw, dict):
            return _refuse(
                "VALIDATION_FAILED",
                f"clause #{idx_i} must be an object",
                receipt=receipt_id,
            )
        text = str(raw.get("text") or "").strip()
        if not text:
            return _refuse(
                "VALIDATION_FAILED",
                f"clause #{idx_i} requires non-empty text",
                receipt=receipt_id,
            )
        clause_class = str(raw.get("class") or "requirement").strip()
        if clause_class not in intake.CLAUSE_CLASSES:
            return _refuse(
                "VALIDATION_FAILED",
                f"clause #{idx_i} has invalid class {clause_class!r}",
                receipt=receipt_id,
            )
        disposition = str(raw.get("disposition") or "UNKNOWN").strip().upper()
        if disposition not in intake.ALL_DISPOSITIONS:
            return _refuse(
                "VALIDATION_FAILED",
                f"clause #{idx_i} has invalid disposition {disposition!r}",
                receipt=receipt_id,
            )
        ev_val = raw.get("evidence")
        ev_str = str(ev_val).strip() if ev_val is not None and str(ev_val).strip() else None
        ver_val = raw.get("verification")
        ver_str = str(ver_val).strip() if ver_val is not None and str(ver_val).strip() else None
        # Anti-fabrication gate: never mark a clause IMPLEMENTED or VERIFIED
        # without both executed evidence and verification.
        if disposition in ("IMPLEMENTED", "VERIFIED") and (not ev_str or not ver_str):
            return _refuse(
                "VALIDATION_FAILED",
                f"clause #{idx_i} cannot be marked {disposition} without executed evidence and verification",
                receipt=receipt_id,
            )
        origin_ref = str(raw.get("origin_clause") or raw.get("rid") or f"{receipt_id}:R{idx_i:03d}").strip()
        if origin_ref in seen_origin_refs:
            return _refuse(
                "VALIDATION_FAILED",
                f"duplicate clause reference {origin_ref!r}",
                receipt=receipt_id,
            )
        seen_origin_refs.add(origin_ref)
        normalized_clauses.append(
            {
                "origin_clause": origin_ref,
                "class": clause_class,
                "text": text,
                "actionable": clause_class in intake.ACTIONABLE_CLASSES,
                "disposition": disposition,
                "evidence": ev_str,
                "verification": ver_str,
            }
        )

    # Canonical deterministic body (content-addressed idempotency).
    body_lines = [
        f"# Post-Closure Requirement Decomposition of {receipt_id}",
        "",
        f"origin_receipt: {historical_digests['origin_receipt']}",
        f"origin_source_sha256: {historical_digests['origin_source_sha256']}",
        f"origin_meta_sha256: {historical_digests['origin_meta_sha256']}",
        f"origin_contract_sha256: {historical_digests['origin_contract_sha256']}",
        f"origin_coverage_sha256: {historical_digests['origin_coverage_sha256']}",
        f"origin_revision: {historical_digests['origin_revision']}",
        "",
        "## Decomposed Clauses",
    ]
    for idx_i, item in enumerate(normalized_clauses, 1):
        body_lines.append(
            f"{idx_i}. [{item['origin_clause']}] ({item['class']}) {item['text']}"
        )
    body_text = "\n".join(body_lines) + "\n"
    body_bytes = body_text.encode("utf-8")
    successor_sha256 = hashlib.sha256(body_bytes).hexdigest()

    # Idempotent replay: if a successor receipt with this exact decomposition
    # digest already exists, return ALREADY_DECOMPOSED with zero writes.
    for group_name in ("active", "tombstones"):
        for cand_id, cand_entry in (index.get(group_name) or {}).items():
            if isinstance(cand_entry, dict) and cand_entry.get("source_sha256") == successor_sha256:
                return Result(
                    ok=True,
                    code="ALREADY_DECOMPOSED",
                    message=f"{receipt_id} is already decomposed into successor {cand_id}",
                    data={
                        "origin_receipt": receipt_id,
                        "successor_receipt": cand_id,
                        "successor_work": cand_entry.get("linked_work"),
                        "source_sha256": successor_sha256,
                        "historical_digests": historical_digests,
                    },
                )

    try:
        seat = _seat_agent(state, docs["board"].text_norm, agent)
    except OwnershipSplitError as exc:
        return _refuse(
            "VALIDATION_FAILED",
            f"post-closure decomposition refuses a corrupt ownership snapshot: {exc}",
            receipt=receipt_id,
        )

    new_index = json.loads(json.dumps(index))
    new_receipt_id = intake._next_receipt_id(root, new_index)

    # Bind to an existing open Work or allocate a fresh TODO successor Work.
    new_board = docs["board"].text_norm
    if successor_work:
        ticket_obj = board["tickets"].get(successor_work)
        if ticket_obj is None:
            return _refuse(
                "TICKET_NOT_FOUND",
                f"successor work {successor_work} is not on BOARD.md",
                receipt=receipt_id,
                ticket=successor_work,
            )
        if ticket_obj.get("section") == "## DONE":
            return _refuse(
                "VALIDATION_FAILED",
                f"successor work {successor_work} is already DONE; bind an open Work or omit --work to allocate one",
                receipt=receipt_id,
                ticket=successor_work,
            )
        target_work = successor_work
        raw_line = ticket_obj.get("raw") or next(
            (
                ln
                for ln in new_board.splitlines()
                if re.match(rf"^- \[[ x/]\] {re.escape(successor_work)}\b", ln)
            ),
            "",
        )
        if not raw_line:
            return _refuse(
                "TICKET_NOT_FOUND",
                f"successor work {successor_work} line missing from BOARD.md",
                receipt=receipt_id,
                ticket=successor_work,
            )
        existing_links = [
            v.strip()
            for v in str(ticket_obj.get("fields", {}).get("source_receipts") or "").split(",")
            if v.strip()
        ]
        if new_receipt_id not in existing_links:
            existing_links.append(new_receipt_id)
        updated_line = set_ticket_field(raw_line, "source_receipts", ", ".join(existing_links))
        new_board = new_board.replace(raw_line, updated_line, 1)
    else:
        tid = next_ticket_id(
            docs["board"].text_norm,
            docs["_history"].text,
            history_max_ticket_id=getattr(docs["_history"], "max_ticket_id", None),
        )
        target_work = f"T-{tid}"
        open_refs = [
            c["origin_clause"] for c in normalized_clauses if c["disposition"] not in intake.TERMINAL_DISPOSITIONS
        ]
        summary_desc = (
            f"Successor obligations decomposed from closed {receipt_id} "
            f"({len(open_refs)} open / {len(normalized_clauses)} total)"
        )
        verify_desc = (
            f"Every unresolved clause of {new_receipt_id} (from {receipt_id}) is independently "
            "verified with executed evidence"
        )
        todo_line = (
            f"- [ ] {target_work} [P1] {escape_ticket_description(summary_desc)}"
            f" | verify: {escape_ticket_description(verify_desc)}"
            f" | source_receipts: {new_receipt_id}"
        )
        new_board = _insert_todo(new_board, todo_line)

    # Build successor active receipt + contract + r001 + coverage.
    redaction, source_authority = intake._exact_authority_record(successor_sha256)
    clause_map: dict[str, str] = {}
    contract_clauses: dict[str, dict] = {}
    coverage_reqs: dict[str, dict] = {}
    for idx_i, item in enumerate(normalized_clauses, 1):
        new_rid = f"{new_receipt_id}:R{idx_i:03d}"
        clause_map[new_rid] = item["origin_clause"]
        contract_clauses[new_rid] = {
            "class": item["class"],
            "text": item["text"],
            "actionable": item["actionable"],
        }
        coverage_reqs[new_rid] = {
            "class": item["class"],
            "text": item["text"],
            "actionable": item["actionable"],
            "disposition": item["disposition"],
            "work": target_work,
            "evidence": item["evidence"],
            "verification": item["verification"],
        }

    successor_meta = {
        "schema_version": intake.SCHEMA_VERSION,
        "receipt_id": new_receipt_id,
        "source_kind": "user_instruction",
        "received_at": utc,
        "source_sha256": successor_sha256,
        "linked_work": target_work,
        "status": intake.ACTIVE_STATUS,
        "amends": receipt_id,
        "sensitive": False,
        "redaction": redaction,
        "source_authority": source_authority,
        "transport": {
            "source_encoding": "utf-8",
            "newline_normalization": "none",
            "transport_transform": "none",
        },
        "decomposed_from": {
            **historical_digests,
            "decomposed_at": utc,
            "clause_map": clause_map,
        },
    }
    successor_contract = {
        "schema_version": intake.SCHEMA_VERSION,
        "derived_from": new_receipt_id,
        "source_sha256": successor_sha256,
        "derived_at": utc,
        "interpretation_revision": 1,
        "clauses": contract_clauses,
    }
    successor_coverage = {
        "schema_version": intake.SCHEMA_VERSION,
        "receipt_id": new_receipt_id,
        "requirements": coverage_reqs,
    }
    new_index.setdefault("active", {})[new_receipt_id] = {
        "source_sha256": successor_sha256,
        "linked_work": target_work,
        "status": intake.ACTIVE_STATUS,
        "received_at": utc,
    }

    op_id = "source-decompose-" + uuid4_hex()
    open_count = sum(1 for c in normalized_clauses if c["disposition"] not in intake.TERMINAL_DISPOSITIONS)
    event, line = _producer_event(
        docs,
        log_tail,
        "DEC",
        _actor_provenance(
            state,
            agent,
            f"DECOMPOSE-CLOSED {receipt_id} -> {new_receipt_id} (work {target_work}; "
            f"{len(normalized_clauses)} clauses, {open_count} open; "
            f"origin_source_sha256 {historical_digests['origin_source_sha256']}; "
            f"closed archive preserved immutable)",
        ),
        ticket=target_work,
        agent=agent,
        now=now,
        op_id=op_id,
    )
    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"
    new_state = patch_state(
        docs["state"].text_norm,
        {"last_event": event, "updated": utc, "agent": seat},
    )
    errors = validate_texts(
        new_state,
        new_board,
        new_log,
        current_agent=agent,
        sealed_events=docs["_history"],
    )
    if errors:
        return _refuse(
            "VALIDATION_FAILED",
            "proposed post-closure decomposition fails fast validation: " + "; ".join(errors[:5]),
            receipt=receipt_id,
        )

    body_rel = f".saipen/intake/active/{new_receipt_id}.md"
    meta_rel = f".saipen/intake/active/{new_receipt_id}.meta.json"
    con_rel = f".saipen/intake/contracts/{new_receipt_id}.json"
    rev_rel = f".saipen/intake/contracts/{new_receipt_id}.r001.json"
    cov_rel = f".saipen/intake/coverage/{new_receipt_id}.json"
    index_rel = ".saipen/intake/index.json"

    meta_bytes = intake._json_bytes(successor_meta)
    con_bytes = intake._json_bytes(successor_contract)
    cov_bytes = intake._json_bytes(successor_coverage)
    index_bytes = intake._json_bytes(new_index)
    index_before = hash_bytes((root / index_rel).read_bytes()) if (root / index_rel).is_file() else ""

    source_targets = [
        TargetPlan(body_rel, "generic", body_bytes, "", hash_bytes(body_bytes)),
        TargetPlan(meta_rel, "generic", meta_bytes, "", hash_bytes(meta_bytes)),
        TargetPlan(con_rel, "generic", con_bytes, "", hash_bytes(con_bytes)),
        TargetPlan(rev_rel, "generic", con_bytes, "", hash_bytes(con_bytes)),
        TargetPlan(cov_rel, "generic", cov_bytes, "", hash_bytes(cov_bytes)),
        TargetPlan(index_rel, "generic", index_bytes, index_before, hash_bytes(index_bytes)),
    ]
    targets = [
        *_log_targets(docs, new_log),
        _target(docs["board"], ".saipen/BOARD.md", "board", new_board),
        *source_targets,
        _target(docs["state"], ".saipen/STATE.md", "state", new_state),
    ]
    return build_plan(
        "source_decompose_closed",
        agent,
        _identity(root),
        {
            "operation": "source_decompose_closed",
            "origin_receipt": receipt_id,
            "successor_receipt": new_receipt_id,
            "successor_work": target_work,
        },
        _docs_preconditions(docs, "state", "board", "log"),
        targets,
        {
            "ok": True,
            "code": "SOURCE_DECOMPOSED",
            "origin_receipt": receipt_id,
            "successor_receipt": new_receipt_id,
            "successor_work": target_work,
            "source_sha256": successor_sha256,
            "clauses": len(normalized_clauses),
            "open_clauses": open_count,
            "historical_digests": historical_digests,
            "clause_map": clause_map,
            "event_id": f"E-{event}",
        },
        op_id=op_id,
    )


@_state_guard
def decompose_closed_source(
    project_root: Path | str,
    receipt_id: str,
    agent: str,
    *,
    clauses: list[dict],
    successor_work: str | None = None,
    dry_run: bool = False,
) -> Result:
    """Decompose a CLOSED source receipt into an active successor carrier (T-2327)."""
    root = Path(project_root)
    now, utc = _now(), _utc_iso()
    plan = _plan_decompose_closed_source(
        root,
        receipt_id,
        agent,
        clauses=clauses,
        successor_work=successor_work,
        now=now,
        utc=utc,
    )
    if isinstance(plan, Result):
        return plan
    if dry_run:
        return _render_plan(plan)
    return apply_plan(root, plan)


# ----------------------------------------------------------- retirement


def _remove_ticket(board_text: str, ticket_id: str) -> tuple[str, str, str]:

    """Delete one ticket's physical BOARD record.


    Returns (new_board, exact_record, section_heading). BOARD is a scheduling

    projection, not history -- CLEAN already prunes rows once durable evidence

    exists (CORE.md, BOARD.md contract). This helper is the mechanical

    implementation of that rule for retirement, and it HANDS BACK the exact

    bytes it removed so the caller can journal them into the forensic record

    in the same transaction. A prune whose bytes were not preserved first is

    an erasure, and erasure is the one thing retirement must never become.

    """

    lines = board_text.splitlines(keepends=True)

    out: list[str] = []

    record: str | None = None

    section = ""

    seen_section = ""

    openers = (

        "- [/] " + ticket_id + " ",

        "- [ ] " + ticket_id + " ",

        "- [x] " + ticket_id + " ",

    )

    for line in lines:

        stripped = line.rstrip("\n")

        for heading in ("## DOING", "## TODO", "## DONE", "## BLOCKED"):

            if stripped.startswith(heading):

                seen_section = heading

        if stripped.startswith(openers):

            record = stripped

            section = seen_section

            continue

        out.append(line)

    if record is None:

        raise ValueError(f"cannot locate ticket {ticket_id}")

    return "".join(out), record, section


def _retire_targets(

    root: Path,

    ticket_id: str,

    agent: str,

    reason: str,

    evidence: str,

    authority: str,

    now: str,

    utc: str,

    discovery_event: str | None = None,

    note: str | None = None,

) -> OperationPlan | Result:

    """PLAN one canonical retirement. Writes zero bytes.


    Every gate below is a fail-closed refusal evaluated BEFORE any target is

    built, in the order a hostile reader attacks them: grammar, then proof of

    operator authority, then proof of evidence, then proof of identity, then

    lifecycle and seat.

    """

    from . import intake as _intake

    from . import retirement as _ret


    if not re.fullmatch(r"T-\d+", ticket_id):

        return _refuse("INVALID_ID", f"ticket {ticket_id!r}")

    if reason not in _ret.RETIREMENT_REASONS:

        return _refuse(

            "RETIREMENT_REASON_UNKNOWN",

            f"reason {reason!r} is outside the registered set "

            f"{'|'.join(_ret.RETIREMENT_REASONS)}; retirement never accepts a free-text reason",

            ticket=ticket_id,

        )

    if not isinstance(evidence, str) or not evidence.strip():

        return _refuse(

            "VALIDATION_FAILED",

            "retirement requires --evidence: a canonical event E-### or an owned "

            f"artifact under {_ret.EVIDENCE_DIR}/",

            ticket=ticket_id,

        )

    note_problem = _ret.note_error(note)

    if note_problem:

        return _refuse("VALIDATION_FAILED", note_problem, ticket=ticket_id)

    system_correction = reason in _ret.SYSTEM_CORRECTIONS

    if not system_correction and (not authority or not str(authority).strip()):

        return _refuse(

            "RETIREMENT_AUTHORITY_REQUIRED",

            "retirement requires --authority SRC-### naming the operator decision "

            "whose capsule grants this retirement -- " + _ret.grammar_hint(),

            ticket=ticket_id,

        )

    authority = "SYSTEM_CORRECTION" if system_correction else str(authority).strip().upper()

    evidence = evidence.strip()

    note = note.strip() if isinstance(note, str) else None

    if isinstance(discovery_event, str) and discovery_event.strip():

        discovery_event = discovery_event.strip().upper()

    else:

        discovery_event = None


    op_id = "retire-" + uuid4_hex()

    docs, state, board, log_tail = _read(root)

    if board["errors"]:

        return _refuse(

            "VALIDATION_FAILED",

            "BOARD parse error(s): " + "; ".join(board["errors"][:3]),

            ticket=ticket_id,

        )

    tickets = board["tickets"]

    events = {item["event"]: item for item in docs["_history"].events}

    next_event = (log_tail or 0) + 1

    ticket = tickets.get(ticket_id)

    record, record_errors, record_exists = _ret.load_ticket_retirement(root, ticket_id)

    if ticket is None:

        if not record_exists:

            return _refuse("TICKET_NOT_FOUND", f"{ticket_id} not on the board", ticket=ticket_id)

        if record is not None and not record_errors:

            return Result(

                ok=True,

                code="ALREADY_RETIRED",

                message=(

                    f"{ticket_id} was retired at {record.get('retired_at')} "

                    f"({record.get('reason')}), event {record.get('retirement_event')}"

                ),

                data={

                    "ticket": ticket_id,

                    "reason": record.get("reason"),

                    "retirement_event": record.get("retirement_event"),

                    "evidence_bound_event": record.get("evidence_bound_event"),

                    "record": _ret.retired_ticket_ref(ticket_id),

                },

            )

        if (

            isinstance(record, dict)

            and record.get("schema_version") == _ret.LEGACY_SCHEMA_VERSION

            and not _ret.legacy_ticket_record_errors(ticket_id, record)

        ):

            return _bind_legacy_retirement(

                root,

                docs,

                state,

                log_tail,

                events,

                op_id,

                ticket_id=ticket_id,

                record=record,

                agent=agent,

                reason=reason,

                evidence=evidence,

                authority=authority,

                discovery_event=discovery_event,

                note=note,

                now=now,

                utc=utc,

            )

        return _refuse(

            "VALIDATION_FAILED",

            f"{ticket_id} owns a retirement record that fails validation -- the forensic "

            "archive was altered and cannot answer for it: " + "; ".join(record_errors[:3]),

            ticket=ticket_id,

        )

    if record_exists:

        return _refuse(

            "VALIDATION_FAILED",

            f"{ticket_id} already owns a retirement record but is still on BOARD -- "

            "run `saipen recover` before retiring it again",

            ticket=ticket_id,

        )


    # A finished ticket is history. Retirement answers "this never belonged

    # here"; a DONE row already asserts the opposite and carries verification

    # evidence, so rewriting it as misrouted would falsify the ledger in the

    # other direction.

    section = ticket.get("section")

    if section == "## DONE":

        return _refuse(

            "TICKET_ALREADY_DONE",

            f"{ticket_id} is completed Work with closure evidence; retirement "

            "cannot rewrite finished history as misrouted",

            ticket=ticket_id,

        )

    if section not in _ret.RETIRABLE_SECTIONS:

        return _refuse(

            "VALIDATION_FAILED",

            f"{ticket_id} sits under {section!r}, which is not a retirable BOARD section",

            ticket=ticket_id,

        )


    receipts = [

        part.strip().upper()

        for part in str(ticket.get("fields", {}).get("source_receipts") or "").split(",")

        if part.strip()

    ]


    # AUTHORITY. A GRANT, not a mention: the operator's own stored bytes must

    # carry a capsule granting this ticket with exactly the receipts it drags

    # along. A live foreign claim needs no separate gate for the same reason --

    # Work another seat is running is retired only when the operator granted

    # exactly that, in writing.

    if system_correction:

        authority_problem = _ret.system_correction_error(

            root, ticket, docs["_history"].events, reason

        )

        authority_binding = {

            "authority_receipt": None,

            "authority_sha256": None,

            "authority_grant": "system:" + reason,

        }

    else:

        authority_problem, authority_binding = _ret.authority_error(

            root, authority, ticket_id=ticket_id, receipts=receipts

        )

    if authority_problem:

        return _refuse("RETIREMENT_AUTHORITY_REQUIRED", authority_problem, ticket=ticket_id)


    # EVIDENCE. A canonical event that precedes this retirement, or an owned

    # artifact whose digest is bound into every record. Free text is a claim.

    evidence_binding, evidence_problem = _ret.resolve_evidence(

        root, evidence, events, before_event=next_event

    )

    if evidence_problem:

        return _refuse("VALIDATION_FAILED", evidence_problem, ticket=ticket_id)

    discovery_problem = _ret.discovery_error(discovery_event, events, before_event=next_event)

    if discovery_problem:

        return _refuse("VALIDATION_FAILED", discovery_problem, ticket=ticket_id)


    # IDENTITY. Digest and linkage, both directions, fail closed on either.

    index = _intake._read_index(root)

    for receipt_id in receipts:

        if receipt_id not in index.get("active", {}):

            return _refuse(

                "VALIDATION_FAILED",

                f"{ticket_id} names receipt {receipt_id}, which is not on the active "

                "intake surface; retirement refuses an unresolvable linkage",

                ticket=ticket_id,

            )

        integrity = _intake.verify_integrity(root, receipt_id)

        if not integrity["ok"]:

            return _refuse(

                "VALIDATION_FAILED",

                f"receipt {receipt_id}: {integrity['code']} -- retirement refuses to "

                "archive bytes it cannot prove are the ones received",

                ticket=ticket_id,

            )

        meta = _intake._read_meta(root, receipt_id) or {}

        if not _intake.is_linked_to(meta, ticket_id):

            return _refuse(

                "VALIDATION_FAILED",

                f"receipt {receipt_id} is linked to "

                f"{sorted(_intake.linked_works(meta))!r}, not "

                f"{ticket_id}; retirement refuses a crossed ticket/receipt linkage",

                ticket=ticket_id,

            )


    # SEAT. Retirement is a non-transferring mutation (CORE-001): the seat is

    # PRESERVED, and a corrupt ownership snapshot is refused rather than

    # carried forward or silently healed.

    try:

        seat = _seat_agent(state, docs["board"].text_norm, agent)

    except OwnershipSplitError as exc:

        return _refuse(

            "VALIDATION_FAILED",

            f"retirement refuses a corrupt ownership snapshot: {exc}",

            ticket=ticket_id,

        )


    # A parent parked on THIS ticket owns the continuation. Retirement is not

    # "the dependency succeeded" -- the dependency EDGE was invalid, because

    # the child was never this project's Work. The parent therefore returns to

    # the exact phase tuple it saved, inside this same transaction.

    #

    # RESTORE, NEVER TRANSFER. The parent goes back to the seat its own

    # reservation names. Being authorized to retire the child grants nothing

    # over the parent: a foreign actor restores the owner's claim verbatim --

    # including its claim_time, because forging another seat's liveness would

    # be a transfer by other means -- and only the owner itself acting now

    # refreshes the claim. An unowned reservation is restored to the actor,

    # since there is nobody to take it from.

    resume_parent = continuation_parent(tickets, ticket_id, require_done=False)

    parent_id = resume_parent["id"] if resume_parent is not None else None

    restored_owner: str | None = None

    parent_claim = ""

    if parent_id:

        parent_fields = resume_parent.get("fields", {})

        resume_phase = str(parent_fields.get("resume_phase", ""))

        if resume_phase not in phases.TICKET_BEARING_PHASES:

            return _refuse(

                "VALIDATION_FAILED",

                f"{parent_id} is parked on {ticket_id} with resume_phase "

                f"{resume_phase!r}; restoring it would fabricate a phase",

                ticket=ticket_id,

            )

        saved_owner = str(parent_fields.get("owner") or "").strip()

        saved_claim = str(parent_fields.get("claim_time") or "").strip()

        restored_owner = saved_owner or agent

        parent_claim = utc if restored_owner == agent else saved_claim

        if not parent_claim:

            return _refuse(

                "VALIDATION_FAILED",

                f"{parent_id} is reserved for seat {restored_owner} without a claim_time; "

                "restoring it would forge that seat's claim",

                ticket=ticket_id,

            )


    message = _actor_provenance(

        state,

        agent,

        _ret.retirement_message(

            ticket_id=ticket_id,

            reason=reason,

            authority=authority,

            receipts=receipts,

            evidence=evidence_binding,

            discovery_event=discovery_event,

            restored_parent=parent_id,

            restored_parent_owner=restored_owner,

            note=note,

        ),

    )

    oversize = _retirement_event_oversize(docs, log_tail, message, ticket_id, agent, now, op_id)

    if oversize:

        return _refuse("VALIDATION_FAILED", oversize, ticket=ticket_id)

    event, line = _producer_event(

        docs,

        log_tail,

        "DEC",

        message,

        ticket=ticket_id,

        agent=agent,

        now=now,

        op_id=op_id,

    )

    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"

    event_id = f"E-{event}"


    try:

        new_board, record_text, _section = _remove_ticket(docs["board"].text_norm, ticket_id)

    except ValueError as exc:

        return _refuse("VALIDATION_FAILED", str(exc), ticket=ticket_id)

    if parent_id:

        new_board = _move_ticket(

            new_board, parent_id, "## DOING", "[/]", "resume", "", enforce_cap=False

        )

        parent_needs = [n for n in resume_parent.get("needs", []) if n != ticket_id]

        fields = {"owner": restored_owner, "claim_time": parent_claim}

        remove = [

            "blocker",

            "blocker_scope",

            "blocked_on",

            "resume_phase",

            "resume_transition_from",

        ]

        if parent_needs:

            fields["needs"] = ",".join(parent_needs)

        else:

            remove.append("needs")

        new_board = _ticket_fields_in_place(

            new_board, parent_id, fields, remove=tuple(remove), enforce_cap=False

        )


    if parent_id:

        parent_fields = resume_parent.get("fields", {})

        owned = {

            "phase": str(parent_fields.get("resume_phase", "")),

            "task": parent_id,

            "next_action": f"PHASE {parent_fields.get('resume_phase', '')} {parent_id}",

            "transition_from": str(parent_fields.get("resume_transition_from", "")),

            "last_event": event,

            "updated": utc,

            # The restored active ticket's owner IS the seat: STATE and BOARD

            # never commit an execution-owner split (CORE Р вЂ™Р’В§ 1.4).

            "agent": restored_owner,

        }

    else:

        owned = {"last_event": event, "updated": utc, "agent": seat}

        if state.get("task") == ticket_id:

            owned.update(

                {

                    "phase": "DONE",

                    "task": "none",

                    "transition_from": str(state.get("phase") or "DONE"),

                    "next_action": "saipen continue",

                }

            )

    new_state = patch_state(docs["state"].text_norm, owned)

    if parent_id is None:

        new_state = _settle_stop_reason(new_state, new_board, agent)

        if not str(parse_state(new_state).get("next_action") or "").startswith("WAIT:"):

            from .router import route_next


            routed = route_next(new_state, new_board, current_agent=agent)

            if routed.get("ok"):

                new_state = patch_state(new_state, {"next_action": routed["action"]})


    errors = validate_texts(

        new_state, new_board, new_log, current_agent=agent, sealed_events=docs["_history"]

    )

    if errors:

        return _refuse(

            "VALIDATION_FAILED",

            "proposed retirement state fails fast validation: " + "; ".join(errors[:5]),

            ticket=ticket_id,

        )


    shared = _ret.shared_fields(

        reason=reason,

        evidence=evidence_binding,

        evidence_note=note,

        authority=authority_binding,

        retired_at=utc,

        retired_by=agent,

        retirement_event=event_id,

        discovery_event=discovery_event,

        evidence_bound_event=event_id,

    )

    ticket_target, _ticket_record = _ret.ticket_retirement_target(

        root,

        ticket_id,

        board_record=record_text,

        section=section,

        receipts=receipts,

        shared=shared,

        restored_parent=parent_id,

        restored_parent_owner=restored_owner,

    )

    source_targets: list[TargetPlan] = []

    tombstones: dict[str, dict] = {}

    try:

        for receipt_id in receipts:

            planned, tomb = _ret.source_retirement_targets(

                root,

                receipt_id,

                ticket_id=ticket_id,

                board_record=record_text,

                shared=shared,

            )

            source_targets.extend(planned)

            tombstones[receipt_id] = tomb

        if tombstones:

            # ONE index write for every receipt: a write per receipt would be

            # computed from the same before-bytes and the last would erase the

            # tombstones the earlier ones added.

            source_targets.append(_ret.index_target(root, tombstones))

    except ValueError as exc:

        return _refuse("VALIDATION_FAILED", str(exc), ticket=ticket_id)


    targets = [

        *_log_targets(docs, new_log),

        ticket_target,

        *source_targets,

        _target(docs["board"], ".saipen/BOARD.md", "board", new_board),

        _target(docs["state"], ".saipen/STATE.md", "state", new_state),

    ]

    return build_plan(

        "ticket_retire",

        agent,

        _identity(root),

        {

            "operation": "ticket_retire",

            "ticket": ticket_id,

            "reason": reason,

            "authority": authority,

            "receipts": receipts,

        },

        _docs_preconditions(docs, "state", "board", "log"),

        targets,

        {

            "ok": True,

            "code": "RETIRED",

            "ticket": ticket_id,

            "reason": reason,

            "authority": authority,

            "authority_grant": authority_binding["authority_grant"],

            "evidence": evidence_binding,

            "receipts": receipts,

            "restored_parent": parent_id,

            "restored_parent_owner": restored_owner,

            "record": _ret.retired_ticket_ref(ticket_id),

            "event_id": event_id,

        },

        op_id=op_id,

    )


def _retirement_event_oversize(

    docs: dict,

    log_tail: int | None,

    message: str,

    ticket_id: str,

    agent: str,

    now: str,

    op_id: str,

) -> str | None:

    """Refuse an event the LOG would externalize.


    Every other producer may move an oversized event into a `detail_ref`

    artifact. A retirement event may not: the validator proves each forensic

    record against the INLINE text of the event it cites, and a compact

    summary would leave that proof pointing at a second file instead of at

    the append-only ledger.

    """

    from .log import MAX_NEW_EVENT_BYTES, render_event


    rendered = render_event(

        log_tail,

        "DEC",

        redact_credentials(message),

        ticket=ticket_id,

        agent=agent,

        now=now,

        op_id=op_id,

    )

    size = len(rendered.encode("utf-8"))

    if size > MAX_NEW_EVENT_BYTES:

        return (

            f"the retirement event would be {size} bytes (cap {MAX_NEW_EVENT_BYTES}); "

            "shorten --note or --evidence -- the permanent LOG line must carry the whole "

            "binding inline"

        )

    if redact_credentials(message) != message:

        return (

            "the retirement event text would be credential-redacted, so the LOG could "

            "no longer prove the record verbatim; cite evidence that carries no secret"

        )

    return None


def _bind_legacy_retirement(

    root: Path,

    docs: dict,

    state: dict,

    log_tail: int | None,

    events: dict,

    op_id: str,

    *,

    ticket_id: str,

    record: dict,

    agent: str,

    reason: str,

    evidence: str,

    authority: str,

    discovery_event: str | None,

    note: str | None,

    now: str,

    utc: str,

) -> OperationPlan | Result:

    """Re-affirm a schema-1 retirement under the current contract.


    Schema 1 is what the first T-1370 slice wrote: free-text evidence and an

    authority proven by identifier presence. Such a record is not valid

    project state, and it is not rewritten either. This transaction re-runs

    today's gates against the SAME decision -- the capsule must grant the

    retired ticket with exactly its receipts, the evidence must resolve -- and

    records the binding as a NEW event. The historical retirement event, time,

    actor, BOARD row and restored parent stay verbatim; the old free-text

    evidence survives as the note.

    """

    from . import intake as _intake

    from . import retirement as _ret


    if note is not None:

        return _refuse(

            "VALIDATION_FAILED",

            f"{ticket_id} is a legacy retirement: re-affirmation keeps its original "

            "evidence text verbatim as the note and accepts no new --note",

            ticket=ticket_id,

        )

    if reason != record.get("reason"):

        return _refuse(

            "VALIDATION_FAILED",

            f"{ticket_id} was retired as {record.get('reason')}; re-affirmation cannot "

            "change the reason",

            ticket=ticket_id,

        )

    if authority != record.get("authority_receipt"):

        return _refuse(

            "RETIREMENT_AUTHORITY_REQUIRED",

            f"{ticket_id} was retired under {record.get('authority_receipt')}; "

            "re-affirmation must cite that same operator decision",

            ticket=ticket_id,

        )

    receipts = list(record.get("source_receipts") or [])

    authority_problem, authority_binding = _ret.authority_error(

        root, authority, ticket_id=ticket_id, receipts=receipts

    )

    if authority_problem:

        return _refuse("RETIREMENT_AUTHORITY_REQUIRED", authority_problem, ticket=ticket_id)

    evidence_binding, evidence_problem = _ret.resolve_evidence(

        root, evidence, events, before_event=(log_tail or 0) + 1

    )

    if evidence_problem:

        return _refuse("VALIDATION_FAILED", evidence_problem, ticket=ticket_id)

    recorded_discovery = record.get("discovery_event")

    if recorded_discovery is not None and discovery_event not in (None, recorded_discovery):

        return _refuse(

            "VALIDATION_FAILED",

            f"{ticket_id} already records discovery event {recorded_discovery}; "

            "re-affirmation never replaces recorded history",

            ticket=ticket_id,

        )

    discovery = discovery_event or recorded_discovery

    retirement_event = str(record["retirement_event"])

    retired_number = int(retirement_event[2:])

    discovery_problem = _ret.discovery_error(discovery, events, before_event=retired_number)

    if discovery_problem:

        return _refuse("VALIDATION_FAILED", discovery_problem, ticket=ticket_id)


    # The ledger must back the legacy record before anything is bound to it: a

    # hand-written schema-1 file would otherwise be laundered into schema 2.

    historical = events.get(retired_number) or {}

    historical_text = str(historical.get("text") or "")

    if (

        historical.get("taxonomy") != "DEC"

        or historical.get("ticket") != ticket_id

        or historical.get("agent") != record.get("retired_by")

        or not str(historical.get("op_id") or "").startswith("retire-")

        or _ret.retirement_head(ticket_id, reason, authority) not in historical_text

        or f" -- {record.get('evidence')}" not in historical_text

    ):

        return _refuse(

            "VALIDATION_FAILED",

            f"{ticket_id}'s legacy record does not match {retirement_event} in LOG; "

            "re-affirmation refuses to bind evidence to a record the ledger does not back",

            ticket=ticket_id,

        )

    index = _intake._read_index(root)

    for receipt_id in receipts:

        tomb = index.get("tombstones", {}).get(receipt_id)

        if not _ret.is_retired_tombstone(tomb) or tomb.get("linked_work") != ticket_id:

            return _refuse(

                "VALIDATION_FAILED",

                f"{ticket_id}'s legacy record lists {receipt_id}, which is not its retired "

                "tombstone",

                ticket=ticket_id,

            )

        archive_problems = _ret.retired_archive_errors(root, receipt_id, tomb)

        if archive_problems:

            return _refuse(

                "VALIDATION_FAILED",

                f"retired receipt {receipt_id} is not intact: " + "; ".join(archive_problems[:3]),

                ticket=ticket_id,

            )


    message = _actor_provenance(

        state,

        agent,

        _ret.binding_message(

            ticket_id=ticket_id,

            retirement_event=retirement_event,

            authority=authority,

            grant=authority_binding["authority_grant"],

            evidence=evidence_binding,

            discovery_event=discovery,

        ),

    )

    oversize = _retirement_event_oversize(docs, log_tail, message, ticket_id, agent, now, op_id)

    if oversize:

        return _refuse("VALIDATION_FAILED", oversize, ticket=ticket_id)

    event, line = _producer_event(

        docs,

        log_tail,

        "DEC",

        message,

        ticket=ticket_id,

        agent=agent,

        now=now,

        op_id=op_id,

    )

    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"

    event_id = f"E-{event}"

    try:

        seat = _seat_agent(state, docs["board"].text_norm, agent)

    except OwnershipSplitError as exc:

        return _refuse(

            "VALIDATION_FAILED",

            f"re-affirmation refuses a corrupt ownership snapshot: {exc}",

            ticket=ticket_id,

        )

    new_state = patch_state(

        docs["state"].text_norm, {"last_event": event, "updated": utc, "agent": seat}

    )

    errors = validate_texts(

        new_state,

        docs["board"].text_norm,

        new_log,

        current_agent=agent,

        sealed_events=docs["_history"],

    )

    if errors:

        return _refuse(

            "VALIDATION_FAILED",

            "proposed re-affirmation state fails fast validation: " + "; ".join(errors[:5]),

            ticket=ticket_id,

        )

    shared = _ret.shared_fields(

        reason=reason,

        evidence=evidence_binding,

        evidence_note=str(record["evidence"]),

        authority=authority_binding,

        retired_at=str(record["retired_at"]),

        retired_by=str(record["retired_by"]),

        retirement_event=retirement_event,

        discovery_event=discovery,

        evidence_bound_event=event_id,

    )

    try:

        record_targets, _upgraded = _ret.legacy_rebind_targets(

            root, ticket_id, record, shared=shared

        )

    except (OSError, ValueError, KeyError) as exc:

        return _refuse("VALIDATION_FAILED", f"re-affirmation cannot plan: {exc}", ticket=ticket_id)

    targets = [

        *_log_targets(docs, new_log),

        *record_targets,

        _target(docs["state"], ".saipen/STATE.md", "state", new_state),

    ]

    return build_plan(

        "ticket_retire",

        agent,

        _identity(root),

        {

            "operation": "ticket_retire",

            "ticket": ticket_id,

            "reason": reason,

            "authority": authority,

            "receipts": receipts,

            "reaffirm": retirement_event,

        },

        _docs_preconditions(docs, "state", "board", "log"),

        targets,

        {

            "ok": True,

            "code": "RETIREMENT_EVIDENCE_BOUND",

            "ticket": ticket_id,

            "reason": reason,

            "authority": authority,

            "authority_grant": authority_binding["authority_grant"],

            "evidence": evidence_binding,

            "discovery_event": discovery,

            "retirement_event": retirement_event,

            "record": _ret.retired_ticket_ref(ticket_id),

            "event_id": event_id,

        },

        op_id=op_id,

    )


@_state_guard

def retire_ticket(

    project_root: Path | str,

    ticket_id: str,

    agent: str,

    *,

    reason: str,

    evidence: str,

    authority: str | None = None,

    discovery_event: str | None = None,

    note: str | None = None,

    dry_run: bool = False,

) -> Result:

    """Retire misrouted/invalid Work without ever claiming it was done.


    The third verdict the protocol was missing (see `retirement.py`). It is

    NOT `ticket done` and NOT `source close`: nothing reaches DONE, no

    coverage is fabricated, the request bytes survive in forensic cold

    storage, and the BOARD row stops being schedulable Work.

    """

    root = Path(project_root)

    now, utc = _now(), _utc_iso()

    plan = _retire_targets(

        root,

        ticket_id.upper(),

        agent,

        reason,

        evidence,

        authority,

        now,

        utc,

        discovery_event=discovery_event,

        note=note,

    )

    if isinstance(plan, Result):

        return plan

    if dry_run:

        return _render_plan(plan)

    return apply_plan(root, plan)


def _is_placeholder_verify(verify: str) -> bool:

    """A verify value that proves nothing about DONE (NITRO dogfood II).


    Python owns mechanics, not missing semantic content: a ticket's verify

    clause is the model's DONE proof. Refusing a placeholder keeps a weak

    model from creating mechanically perfect tickets whose completion can

    never be proven.

    """

    cleaned = (verify or "").strip().lower()

    return (

        not cleaned

        or cleaned

        in ("tbd", "todo", "verify: tbd", "verify: todo", "tbd -", "todo -", "placeholder")

        or (cleaned.startswith("verify:") and len(cleaned) < 12)

    )


def _ticket_add_route(priority: str, description: str, regression: str = "") -> str:

    """Type the same ticket back once its DONE proof is supplied."""

    priority = str(priority or "").strip().upper()

    if not re.fullmatch(r"P[0-9]", priority):

        priority = "<PRIORITY>"

    text = " ".join(str(description or "").split())

    if not text or "'" in text or len(text) > 200:

        text = "<the ticket, one line>"

    # Keep each printed route whole: a conditional fragment inside the

    # command literal becomes an untyped placeholder to the reachability guard.

    if str(regression or "").strip().lower() == REGRESSION_REQUIRED:

        return (

            f"saipen ticket add {priority} '{text}' --regression {REGRESSION_REQUIRED}"

            f" --verify '<how DONE is proven>'"

        )

    return f"saipen ticket add {priority} '{text}' --verify '<how DONE is proven>'"


def _duplicate_source_admission(
    root: Path,
    tickets: dict,
    description: str,
    verify: str,
) -> Result | None:
    """T-2222: refuse to mint Work for a Source a live Work already owns.

    The guard reads one identity from the canonical finding renderings only
    (``finding_route.admission_subject``) and resolves it through the SAME
    resolver a continuation uses. It runs on the plan's own ``_read`` snapshot;
    the plan preconditions carry the BOARD/LOG/STATE digests, so a board that
    changed between planning and apply refuses the whole operation instead of
    letting a stale admission decision through.

    DONE_ONLY and NO_OWNER still admit: a closed Work is history, and a
    genuinely unowned classified finding is new Work the engine owes. Only a
    live owner -- or an ambiguity the caller must resolve itself -- blocks
    creation.
    """
    from . import finding_route

    identities = finding_route.admission_identities(description, verify)
    if len(identities) > 1:
        # T-2221: one admission cannot repair two identities. Picking the first
        # would silently drop the second and admit a duplicate under it.
        return _refuse(
            "DUPLICATE_WORK_AMBIGUOUS",
            f"the request names more than one finding identity ({', '.join(identities)}); "
            "name the one identity this Work repairs instead of admitting both",
            subjects=identities,
        )
    if not identities:
        return None
    subject = identities[0]
    subject_kind = "event" if subject.startswith("E-") else "source"
    try:
        resolved = finding_route.resolve(
            root,
            {"subject_kind": subject_kind, "subject_id": subject, "rule_id": ""},
            tickets,
        )
    except Exception:  # a broken resolver never blocks admission
        return None
    if resolved.get("code") == "ROUTED_TO_OWNER":
        owner = resolved.get("owner")
        return _refuse(
            "DUPLICATE_WORK_OWNED",
            f"{subject} is already owned by live {owner} "
            f"({resolved.get('linkage')}); claim the existing Work instead of "
            "minting a duplicate",
            subject=subject,
            owner=owner,
            linkage=resolved.get("linkage"),
            owner_blocker=resolved.get("owner_blocker"),
            canonical_next_command=(
                f"saipen claim {owner}" if resolved.get("owner_claimable") is not False else None
            ),
        )
    if resolved.get("code") == "AMBIGUOUS":
        return _refuse(
            "DUPLICATE_WORK_AMBIGUOUS",
            f"{subject} is claimed by more than one live Work; name the owner "
            "explicitly instead of minting another",
            subject=subject,
            live=resolved.get("live") or [],
        )
    if resolved.get("code") == "DEBT_EVIDENCE_UNREADABLE":
        # T-2221: the subject may already be owned; the accepted-debt evidence
        # that would prove it could not be validated. Fail closed instead of
        # minting the duplicate the unreadable record was meant to prevent.
        return _refuse(
            "DUPLICATE_WORK_AMBIGUOUS",
            f"{subject} cannot be admitted while the accepted-debt evidence "
            f"is unreadable ({resolved.get('detail')}); repair the registry "
            "and retry instead of minting Work from an unproved identity",
            subject=subject,
            debt_evidence=resolved.get("detail"),
        )
    text_owners = finding_route.receipt_text_owners(tickets, description, verify)
    if resolved.get("code") in ("NO_OWNER", "DONE_ONLY"):
        if len(text_owners) > 1:
            return _refuse(
                "DUPLICATE_WORK_AMBIGUOUS",
                f"the same finding text is already carried by more than one live "
                f"Work ({', '.join(text_owners)}); name the owner explicitly "
                "instead of minting another",
                subject=subject,
                live=text_owners,
            )
        if text_owners:
            text_owner = text_owners[0]
            return _refuse(
                "DUPLICATE_WORK_OWNED",
                f"the same finding text is already carried by live {text_owner}; "
                "claim it instead of minting the same ticket again",
                subject=subject,
                owner=text_owner,
                linkage="receipt-text-work",
                canonical_next_command=f"saipen claim {text_owner}",
            )
    return None


@_state_guard

def ticket_add(

    project_root: Path | str,

    agent: str,

    priority: str,

    description: str,

    needs: list[str],

    verify: str,

    dry_run: bool = False,

    regression: str = "",

) -> Result:

    root = Path(project_root)

    if not description or not description.strip():

        return _refuse(

            "INCOMPLETE_TICKET",

            "ticket description is required (semantic input)",

            canonical_next_command=_ticket_add_route(priority, "", regression),

        )

    # T-1383: the BOARD grammar is `[P<digit>]`, and cold recovery and entry

    # read nothing else -- `ticket add fix the bug ...` made "fix" a priority

    # and a ticket those readers could not see. Case is mechanics, not intent.

    given = str(priority or "").strip()

    priority = given.upper()

    if not re.fullmatch(r"P[0-9]", priority):

        # Most often the priority was left out and the description's first

        # word took its place, so the route keeps that word in the text.

        return _refuse(

            "VALIDATION_FAILED",

            f"priority {given!r} is not P0-P9; the priority comes first, then the description",

            canonical_next_command=_ticket_add_route("", f"{given} {description}", regression),

        )

    if _is_placeholder_verify(verify):

        # T-1383: the refusal names the move, not only the rule -- the same

        # ticket with the one option it lacked.

        return _refuse(

            "INCOMPLETE_TICKET",

            "verify is required and cannot be a placeholder: pass --verify with "

            "the DONE proof (no TBD/TODO/empty)",

            verify=verify,

            canonical_next_command=_ticket_add_route(priority, description, regression),

        )

    regression = str(regression or "").strip().lower()

    if regression and regression != REGRESSION_REQUIRED:

        return _refuse(

            "VALIDATION_FAILED",

            f"regression must be {REGRESSION_REQUIRED!r} when supplied",

        )

    # CORE-003 / SRC-026:R003, ONE shared record-boundary predicate (not two

    # ad-hoc \\n/\\r tests): a scalar that carries ANY physical record

    # separator could render as two BOARD records, the second an

    # authoritative ticket line no allocator ever issued. Refuse BEFORE any

    # durable write.

    for scalar_name, scalar_value in (

        ("description", description),

        ("verify", verify),

        ("regression", regression),

    ):

        try:

            assert_single_record(scalar_value, scalar_name)

        except ValueError as exc:

            return _refuse("VALIDATION_FAILED", str(exc))

    op_id = "ticket-" + uuid4_hex()

    now, utc = _now(), _utc_iso()

    docs, _state, board, log_tail = _read(root)

    if board["errors"]:

        return _refuse(

            "VALIDATION_FAILED", "BOARD parse error(s): " + "; ".join(board["errors"][:3])

        )

    # Ticket IDs derive from the SAME canonical complete history (sealed

    # segments + active LOG.md) already used for E-ID allocation -- a sealed

    # segment's [T-###] is ticket identity, never reissuable (T-1003).

    # T-1014: the combined text is the snapshot `_read` already captured;

    # re-opening the complete history here would be a second full pass.

    tid = next_ticket_id(

        docs["board"].text_norm,

        docs["_history"].text,

        history_max_ticket_id=getattr(docs["_history"], "max_ticket_id", None),

    )

    for need in needs:

        if need not in board["tickets"]:

            return _refuse("TICKET_NOT_FOUND", f"dangling needs: {need}")

    duplicate = _duplicate_source_admission(
        root, board["tickets"], description, verify
    )

    if duplicate is not None:

        return duplicate

    # T-1326 TARGET D: `semantic_*` is the redacted VALUE; `description`/

    # `verify` below are its BOARD SERIALIZATION. The full serialized record is

    # the externalized byte authority, and the compact projection serializes

    # each semantic scalar exactly once -- escaping the value here and again in

    # the projection double-escaped literal pipe/backslash content.

    semantic_description = redact_credentials(description)

    semantic_verify = redact_credentials(verify)

    description = escape_ticket_description(semantic_description)

    verify = escape_ticket_description(semantic_verify)

    desc = (

        f"- [ ] T-{tid} [{priority}] {description}"

        + (f" | needs: {', '.join(needs)}" if needs else "")

        + (f" | regression: {regression}" if regression else "")

        + f" | verify: {verify}"

    )

    event, line = _event_line(

        docs,

        log_tail,

        "DEC",

        f"T-{tid}",

        agent,

        _actor_provenance(_state, agent, "ticket added via SAIOPS"),

        now,

        op_id,

    )


    new_projection = prepare_new(

        root,

        desc,

        f"T-{tid}",

        priority=priority,

        description=semantic_description,

        needs=needs,

        verify=semantic_verify,

        regression=regression,

        op_id=op_id,

        event_id=f"E-{event}",

    )

    new_board = _insert_todo(docs["board"].text_norm, new_projection.board_text.rstrip("\n"))

    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"

    owned = {

        "last_event": event,

        "updated": utc,

        # CORE-001 CONTROL A: filing FUTURE Work is an out-of-band operation.

        # It must not move the execution seat off the agent that owns the

        # active ticket -- the exact E-5941 split. The acting identity is in

        # the event's actor provenance instead. The seat is PRESERVED from

        # the BEFORE snapshot; a corrupt BEFORE ownership state refuses

        # (OwnershipSplitError) instead of being silently healed.

    }

    try:

        owned["agent"] = _seat_agent(_state, docs["board"].text_norm, agent)

    except OwnershipSplitError as exc:

        return _refuse("VALIDATION_FAILED", str(exc))

    new_state = patch_state(docs["state"].text_norm, owned)

    new_state = _recompute_free_slot_route(new_state, new_board, _state, agent, root=root)


    errors = validate_texts(

        new_state, new_board, new_log, current_agent=agent, sealed_events=docs["_history"]

    )

    if errors:

        return _refuse(

            "VALIDATION_FAILED", "proposed state fails fast validation: " + "; ".join(errors[:5])

        )


    targets = [

        *_log_targets(docs, new_log),

        *new_projection.targets,

        _target(docs["board"], ".saipen/BOARD.md", "board", new_board),

        _target(docs["state"], ".saipen/STATE.md", "state", new_state),

    ]

    operation_data = {

        "operation": "ticket_add",

        "priority": priority,

        "description": description,

        "needs": needs,

    }

    if regression:

        operation_data["regression"] = regression

    plan = build_plan(

        "ticket_add",

        agent,

        _identity(root),

        operation_data,

        _docs_preconditions(docs, "state", "board", "log"),

        targets,

        {"ok": True, "code": "TICKET_ADDED", "ticket": f"T-{tid}", "event_id": f"E-{event}"},

        op_id=op_id,

    )

    if dry_run:

        return _render_plan(plan)

    return apply_plan(root, plan)


def _foreign_field_skew(state: dict) -> str | None:

    """Refuse a foreign-field repair when the project is NEWER than this runtime.


    A field this runtime does not know may belong to a later canonical writer;

    stripping it from the live projection would then be version skew, not a

    repair. A project at or below the running protocol major has no such

    writer, so the field is foreign by construction.

    """

    from .state import running_protocol_major


    running = running_protocol_major()

    try:

        declared = int(str((state or {}).get("saipen_version") or "0").strip())

    except ValueError:

        declared = 0

    if running is not None and declared > running:

        return (

            f"project declares saipen_version {declared}, newer than this runtime "

            f"({running}); a field this runtime does not know may be a newer "

            "writer's, so it is not compacted away here -- run the newer runtime"

        )

    return None


@_state_guard

def compact_board(

    project_root: Path | str,

    ticket_id: str,

    agent: str,

    dry_run: bool = False,

) -> Result:

    """Canonical, lossless projection repair for one legacy BOARD row."""

    root = Path(project_root)

    op_id = "board-compact-" + uuid4_hex()

    now, utc = _now(), _utc_iso()

    docs, state, board, log_tail = _read(root)

    board_text = docs["board"].text_norm

    # Tolerant READ, strict WRITE. T-1326 TARGET C: ONE canonical compaction

    # rewrites EVERY repairable oversized row, so N>1 refused-field rows have a

    # reachable path instead of each naming a command the other row would

    # refuse. A refused unknown field on a row this plan rewrites is

    # repairable (its full physical bytes are journaled first); any other parse

    # fault -- or a refused field on a row this plan does NOT rewrite -- still

    # refuses here, and validate_texts below re-proves strict validity.

    repairable = oversized_ticket_ids(board_text)

    # T-1743: naming a row whose only fault is a field outside the closed

    # grammar IS the repair request for that row. Its full bytes are journaled

    # into the detail authority first, exactly like an oversized row, so the

    # refused field is preserved, never silently dropped.

    foreign: list[str] = []

    tolerated_rows = set(repairable)

    if ticket_id not in repairable and ticket_id in foreign_field_ticket_ids(board_text):

        skew = _foreign_field_skew(state)

        if skew:

            return _refuse("VALIDATION_FAILED", skew, ticket=ticket_id)

        foreign = [ticket_id]

        repairable = [*repairable, ticket_id]

        tolerated_rows = set(repairable) | set(foreign_field_ticket_ids(board_text))

    if board["errors"]:

        allowed = tolerated_rows

        if not allowed or any(

            unrecognized_field_ticket(error) not in allowed for error in board["errors"]

        ):

            return _refuse(

                "VALIDATION_FAILED",

                "BOARD parse error(s): " + "; ".join(board["errors"][:3]),

                ticket=ticket_id,

            )

    ticket = board["tickets"].get(ticket_id)

    if ticket is None:

        return _refuse("TICKET_NOT_FOUND", f"{ticket_id} not on the board", ticket=ticket_id)

    if ticket_id not in repairable:

        if len(str(ticket.get("raw", ""))) <= MAX_LIVE_RECORD_CHARS:

            detail_ref = str(ticket.get("fields", {}).get("detail_ref") or "").strip()

            if detail_ref:

                try:

                    resolve_detail(root, detail_ref, expected_ticket_id=ticket_id)

                except (OSError, ValueError, UnicodeError) as exc:

                    return _refuse(

                        "VALIDATION_FAILED",

                        f"existing BOARD detail reference is not resolvable: {exc}",

                        ticket=ticket_id,

                    )

                return Result(

                    True,

                    "ALREADY_APPLIED",

                    data={"ticket": ticket_id, "detail_ref": detail_ref, "idempotent": True},

                    message="BOARD legacy compaction already committed",

                )

        return _refuse(

            "VALIDATION_FAILED",

            f"{ticket_id} is already within the {MAX_LIVE_RECORD_CHARS}-character BOARD cap. "

            "compact repairs one oversized ticket record and never prunes a section, so an "

            "oversized BOARD section is outside what it can do.",

            ticket=ticket_id,

        )

    # T-1326 TARGET C: ONE DEC event PER compacted row in the SAME journaled

    # plan. The fast gate requires every workable BOARD record to have its own

    # `[T-###]` event in the history; a single-row DEC would leave the other

    # rows it just rewrote "detached" and refuse the very multi-row repair that

    # exists to make them canonical.

    event_lines: list[str] = []

    event_numbers: list[int] = []

    tail = log_tail

    for tid in repairable:

        event, line = _event_line(

            docs,

            tail,

            "DEC",

            tid,

            agent,

            "BOARD record carrying a field outside the closed grammar compacted "

            "losslessly via SAIOPS (original bytes externalized)"

            if tid in foreign

            else "legacy oversized BOARD record compacted losslessly via SAIOPS",

            now,

            op_id,

        )

        tail = event

        event_numbers.append(event)

        event_lines.append(line)

    try:

        compacted = prepare_existing(

            root,

            board_text,

            repairable,

            op_id=op_id,

            # T-1326 P2: one DEC per row above, so each row's detail metadata

            # names ITS OWN event -- never the first row's.

            event_id={tid: f"E-{number}" for tid, number in zip(repairable, event_numbers)},

            reason="explicit canonical legacy BOARD compaction",

            tolerated_ids=tolerated_rows,

            foreign_ids=set(foreign),

        )

    except ValueError as exc:

        return _refuse("VALIDATION_FAILED", str(exc), ticket=ticket_id)

    new_log = (

        docs["log"].text_norm.rstrip("\n") + "\n" + "".join(single + "\n" for single in event_lines)

    )

    new_state = patch_state(

        docs["state"].text_norm,

        {

            "last_event": event_numbers[-1],

            "updated": utc,

            "agent": _seat_agent(state, docs["board"].text_norm, agent),

        },

    )

    # T-1354 RECOVERY LIVENESS. This gate judged the WHOLE proposed board, so a

    # repair scoped to ONE record was refused by unrelated records that were

    # already invalid before anybody touched anything. Measured on three real

    # projects at once: `saipen ticket compact T-195` -- the canonical repair

    # the protocol itself names and Fleet itself dispatches -- answered

    # "BOARD: T-196 has no [T-###] allocation event", so the named route could

    # never run, Fleet reported RECOVERY_FAILED forever, and every consequential

    # tool in those sessions was refused. A repair that cannot be executed from

    # the state that asks for it is not a recovery route.

    #

    # The fix is not a weaker gate: it is a gate that judges the REPAIR instead

    # of the repository's history. An error the proposal INTRODUCES still

    # refuses, exactly as before. An error that was already there, unchanged,

    # is pre-existing residue -- it is carried in the result so nothing is

    # silently legitimized, and it is not this repair's veto.

    before_errors = validate_texts(

        docs["state"].text_norm,

        docs["board"].text_norm,

        docs["log"].text_norm,

        current_agent=agent,

        sealed_events=docs["_history"],

    )

    errors = validate_texts(

        new_state,

        compacted.board_text,

        new_log,

        current_agent=agent,

        sealed_events=docs["_history"],

    )

    inherited = set(before_errors)

    introduced = [error for error in errors if error not in inherited]

    if introduced:

        return _refuse(

            "VALIDATION_FAILED",

            "proposed BOARD compaction fails fast validation: " + "; ".join(introduced[:5]),

            ticket=ticket_id,

        )

    carried_findings = [error for error in errors if error in inherited]

    targets = [

        *compacted.targets,

        *_log_targets(docs, new_log),

        _target(docs["board"], ".saipen/BOARD.md", "board", compacted.board_text),

        _target(docs["state"], ".saipen/STATE.md", "state", new_state),

    ]

    plan = build_plan(

        "board_legacy_compaction",

        agent,

        _identity(root),

        {"operation": "board_legacy_compaction", "ticket": ticket_id},

        _docs_preconditions(docs, "state", "board", "log"),

        targets,

        {

            "ok": True,

            "code": "BOARD_COMPACTED",

            "ticket": ticket_id,

            "event_id": f"E-{event_numbers[0]}",

            "detail_ref": compacted.detail_ref,

            # T-1354: pre-existing findings this repair did not touch travel

            # WITH the success, so a repaired record never reads as a clean

            # board and the legacy records stay visible and unlegitimized.

            "carried_findings": carried_findings[:10],

            "carried_finding_count": len(carried_findings),

        },

        op_id=op_id,

        receipt_metadata={

            "operation": "board_legacy_compaction",

            "status": "COMMITTED",

            "ticket": ticket_id,

            "detail_ref": compacted.detail_ref,

            "original_record_sha256": compacted.original_hash,

            "event_id": f"E-{event_numbers[0]}",

            "reason": "lossless historical BOARD repair",

            # T-1354: the findings this repair INHERITED, declared so the

            # post-write verifier can judge the write instead of the

            # repository's history -- and journaled, so the exemption is

            # auditable and belongs to this one operation.

            "inherited_findings": before_errors[:50],

        },

    )

    if dry_run:

        return _render_plan(plan)

    return apply_plan(root, plan)


@_state_guard

def ticket_verify(

    project_root: Path | str,

    ticket_id: str,

    agent: str,

    verify: str | None,

    dry_run: bool = False,

    *,

    regression: str | None = None,

    evidence_profile: str | None = None,

    amendment: str | None = None,

    authority: str | None = None,

) -> Result:

    """Update verification metadata through its existing journaled writer."""

    root = Path(project_root)

    if evidence_profile is not None and evidence_profile != "executed":

        return _refuse("VALIDATION_FAILED", "evidence profile must be executed", ticket=ticket_id)

    if regression is not None:

        if not isinstance(regression, str) or regression.strip().lower() != REGRESSION_REQUIRED:

            return _refuse(

                "VALIDATION_FAILED", "regression must be required", ticket=ticket_id

            )

        regression = REGRESSION_REQUIRED

    if verify is None and regression is None and evidence_profile is None:

        return _refuse("VALIDATION_FAILED", "verify text is required", ticket=ticket_id)

    if verify is not None:

        if not verify or not verify.strip():

            return _refuse("VALIDATION_FAILED", "verify text is required", ticket=ticket_id)

        try:

            assert_single_record(verify, "verify")

        except ValueError as exc:

            return _refuse("VALIDATION_FAILED", str(exc), ticket=ticket_id)

    op_id = "ticket-verify-" + uuid4_hex()

    now, utc = _now(), _utc_iso()

    docs, state, board, log_tail = _read(root)

    if board["errors"]:

        return _refuse(

            "VALIDATION_FAILED",

            "BOARD parse error(s): " + "; ".join(board["errors"][:3]),

            ticket=ticket_id,

        )

    if ticket_id not in board["tickets"]:

        return _refuse("TICKET_NOT_FOUND", f"{ticket_id} not on the board", ticket=ticket_id)

    from . import acceptance_contract


    prior_contract = (board["tickets"][ticket_id].get("fields") or {}).get("verify", "")

    if verify is not None:

        dependencies = {}

        try:

            prior_contract = acceptance_contract.resolve(root, ticket_id, prior_contract,

                                                         dependencies)

        except (ValueError, OSError, TypeError, KeyError) as exc:

            return _refuse("VALIDATION_FAILED", str(exc), ticket=ticket_id)

        docs.setdefault("_authority_preconditions", {}).update(dependencies)

    typed_contract = verify is not None and (

        acceptance_contract.protected(prior_contract, verify)

        or acceptance_contract._recorded(ticket_id, docs["_history"].events)

    )

    if typed_contract or amendment or authority:

        ownership_problem = _active_claim_refusal(state, docs["board"].text_norm, agent, ticket_id)

        if ownership_problem is not None:

            return ownership_problem

        if board["tickets"][ticket_id]["section"] == "## DONE":

            return _refuse("TICKET_NOT_WORKABLE", "historical DONE cannot amend acceptance",

                           ticket=ticket_id)

        if not typed_contract:

            return _refuse("VALIDATION_FAILED", "amendment requires declared acceptance criteria",

                           ticket=ticket_id)

    if ((regression is not None or evidence_profile is not None)

            and board["tickets"][ticket_id]["section"] == "## DONE"):

        return _refuse(

            "TICKET_NOT_WORKABLE", "historical DONE cannot declare regression", ticket=ticket_id

        )

    fields = {}

    if verify is not None:

        fields["verify"] = escape_ticket_description(redact_credentials(verify))

    if regression is not None:

        fields["regression"] = regression

    if evidence_profile is not None:

        declared = board["tickets"][ticket_id].get("fields", {}).get("regression")

        if regression != "required" and declared != "required":

            return _refuse("VALIDATION_FAILED", "executed profile requires regression: required",

                           ticket=ticket_id)

        fields["regression_evidence"] = evidence_profile

    # T-1616: the verify field is the ticket's FALSIFIABLE acceptance surface,

    # and `_ticket_fields_in_place` below replaces it wholesale -- so the

    # superseded clause used to exist nowhere in the project once this verb

    # returned. Measured: run the mutator once, then grep the whole tree for

    # the first clause and it is absent from every file, LOG included, because

    # this event carried a constant. The LOG is the append-only Event Graph

    # and the only history a finished ticket keeps, so it is where the

    # pre-image belongs. The bounded producer externalizes an oversized clause

    # losslessly into the SAME journaled commit (`_log_targets` already carries

    # the detail artifacts), so preservation does not depend on the clause

    # being short.

    #

    # The separator is deliberately NOT " -- ": that is `_VERDICT_SEPARATOR`,

    # and splitting a DEC event on it would hand a verify clause's prose to the

    # verdict readers in `log.py`. A semicolon keeps the event one clause.

    _prior = (board["tickets"][ticket_id].get("fields") or {}).get("verify") or ""

    _message = (

        "ticket verify updated via SAIOPS" if verify is not None

        else "ticket regression declared via SAIOPS"

    )

    if verify is not None and _prior.strip():

        _message += f"; superseded clause: {_prior}"

    if typed_contract:

        _message += acceptance_contract.MARKER

    if regression is not None:

        _message += f"; regression: {regression}"

    if evidence_profile is not None:

        _message += "; regression_evidence: executed"

    event, line = _event_line(

        docs,

        log_tail,

        "DEC",

        ticket_id,

        agent,

        _message,

        now,

        op_id,

    )

    try:

        projected = _project_board_mutation(

            root,

            docs["board"].text_norm,

            lambda board: _ticket_fields_in_place(

                board, ticket_id, fields, enforce_cap=False

            ),

            [ticket_id],

            op_id=op_id,

            event_id=f"E-{event}",

            reason="existing/proposed oversized BOARD record requires canonical verify update",

        )

    except ValueError as exc:

        return _refuse("VALIDATION_FAILED", str(exc), ticket=ticket_id)

    new_board = projected.board_text

    contract_metadata = None

    if typed_contract:

        # Journal the complete semantic input, before its bounded BOARD

        # projection. Compaction targets preserve the exact full row in the

        # same transaction; the projection is not the acceptance contract.

        replacement = redact_credentials(verify)

        try:

            contract_metadata, dependencies = acceptance_contract.prepare(

                root, ticket_id, prior_contract, replacement, event, docs["_history"].events,

                amendment=amendment, authority=authority,

            )

        except (ValueError, OSError, TypeError, KeyError) as exc:

            return _refuse("VALIDATION_FAILED", str(exc), ticket=ticket_id)

        docs.setdefault("_authority_preconditions", {}).update(dependencies)

    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"

    new_state = patch_state(

        docs["state"].text_norm,

        {

            "last_event": event,

            "updated": utc,

            "agent": _seat_agent(state, docs["board"].text_norm, agent),

        },

    )

    errors = validate_texts(

        new_state, new_board, new_log, current_agent=agent, sealed_events=docs["_history"]

    )

    if errors:

        return _refuse(

            "VALIDATION_FAILED",

            "proposed verify update fails fast validation: " + "; ".join(errors[:5]),

            ticket=ticket_id,

        )

    targets = [

        *_log_targets(docs, new_log),

        *projected.targets,

        _target(docs["board"], ".saipen/BOARD.md", "board", new_board),

        _target(docs["state"], ".saipen/STATE.md", "state", new_state),

    ]

    plan = build_plan(

        "ticket_verify",

        agent,

        _identity(root),

        {"operation": "ticket_verify", "ticket": ticket_id,

         **({"regression": regression} if regression is not None else {}),

         **({"evidence_profile": evidence_profile} if evidence_profile is not None else {}),

         **(contract_metadata or {})},

        _docs_preconditions(docs, "state", "board", "log"),

        targets,

        {"ok": True, "code": "TICKET_VERIFIED", "ticket": ticket_id, "event_id": f"E-{event}"},

        op_id=op_id,

        receipt_metadata=contract_metadata,

    )

    if dry_run:

        return _render_plan(plan)

    return apply_plan(root, plan)


def ticket_requires(

    project_root: Path | str,

    ticket_id: str,

    agent: str,

    value: str,

    dry_run: bool = False,

) -> Result:

    """Canonical writer of one ticket's `requires:` field (T-1663, SRC-189 R018).


    What a ticket's steps need of an executor beyond the phase, in the

    grammar `iteration_verdict.parse_ticket_requires` owns; `none` removes the

    field. The field is the only thing that moves: phase, claim and section

    stay where they are, so the current step finishes on the executor it has

    and the next verdict reads the new requirement. A malformed value refuses

    with zero writes; an identical repeat writes nothing.

    """

    from .iteration_verdict import (

        CAPABILITY_INVENTORY,

        format_ticket_requires,

        parse_ticket_requires,

    )


    root = Path(project_root)

    clear = (value or "").strip().lower() == "none"

    try:

        spec, read_only = parse_ticket_requires("" if clear else value)

    except ValueError as exc:

        return _refuse("VALIDATION_FAILED", str(exc), ticket=ticket_id)

    stored = format_ticket_requires(spec, read_only)

    # Accepted, and shown: a name outside the shared inventory is met only by

    # an executor advertising exactly that word.

    unlisted = sorted(name for name in spec if name not in CAPABILITY_INVENTORY)

    if not clear and not stored:

        return _refuse(

            "VALIDATION_FAILED", "requires needs a capability list or `none`", ticket=ticket_id

        )

    op_id = "ticket-requires-" + uuid4_hex()

    now, utc = _now(), _utc_iso()

    docs, state, board, log_tail = _read(root)

    if board["errors"]:

        return _refuse(

            "VALIDATION_FAILED",

            "BOARD parse error(s): " + "; ".join(board["errors"][:3]),

            ticket=ticket_id,

        )

    if ticket_id not in board["tickets"]:

        return _refuse("TICKET_NOT_FOUND", f"{ticket_id} not on the board", ticket=ticket_id)

    prior = (board["tickets"][ticket_id].get("fields") or {}).get("requires") or ""

    if prior == stored:

        return Result(

            True,

            "ALREADY_SET",

            data={

                "ticket": ticket_id,

                "requires": stored,

                "unlisted": unlisted,

                "idempotent": True,

            },

            message="the ticket already carries exactly this requirement",

        )

    event, line = _event_line(

        docs,

        log_tail,

        "DEC",

        ticket_id,

        agent,

        f"ticket requires set via SAIOPS: {stored or 'none'}"

        + (f"; was {prior}" if prior else ""),

        now,

        op_id,

    )

    try:

        projected = _project_board_mutation(

            root,

            docs["board"].text_norm,

            lambda board: _ticket_fields_in_place(

                board,

                ticket_id,

                {"requires": stored} if stored else {},

                remove=() if stored else ("requires",),

                enforce_cap=False,

            ),

            [ticket_id],

            op_id=op_id,

            event_id=f"E-{event}",

            reason="existing/proposed oversized BOARD record requires canonical requires update",

        )

    except ValueError as exc:

        return _refuse("VALIDATION_FAILED", str(exc), ticket=ticket_id)

    new_board = projected.board_text

    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"

    new_state = patch_state(

        docs["state"].text_norm,

        {

            "last_event": event,

            "updated": utc,

            "agent": _seat_agent(state, docs["board"].text_norm, agent),

        },

    )

    errors = validate_texts(

        new_state, new_board, new_log, current_agent=agent, sealed_events=docs["_history"]

    )

    if errors:

        return _refuse(

            "VALIDATION_FAILED",

            "proposed requires update fails fast validation: " + "; ".join(errors[:5]),

            ticket=ticket_id,

        )

    targets = [

        *_log_targets(docs, new_log),

        *projected.targets,

        _target(docs["board"], ".saipen/BOARD.md", "board", new_board),

        _target(docs["state"], ".saipen/STATE.md", "state", new_state),

    ]

    plan = build_plan(

        "ticket_requires",

        agent,

        _identity(root),

        {"operation": "ticket_requires", "ticket": ticket_id, "requires": stored},

        _docs_preconditions(docs, "state", "board", "log"),

        targets,

        {

            "ok": True,

            "code": "TICKET_REQUIRES_SET",

            "ticket": ticket_id,

            "requires": stored,

            "unlisted": unlisted,

            "event_id": f"E-{event}",

        },

        op_id=op_id,

    )

    if dry_run:

        return _render_plan(plan)

    return apply_plan(root, plan)


USER_REQUEST_VERIFY = (

    "the requested change is present and demonstrated against the user own description of it"

)


def _improve_module():

    """The improve.py owning the Core-sweep grammar, imported path-safely.


    `saipen_engine` loads from any harness that put the engine package on

    sys.path; improve.py is its SIBLING under the same tools/ root and may not

    be importable in every such harness. The fallback adds only that one

    directory -- the module's own home -- never an ambient path.

    """

    import importlib

    import sys


    try:

        return importlib.import_module("improve")

    except ImportError:

        tools_dir = str(Path(__file__).resolve().parent.parent)

        if tools_dir not in sys.path:

            sys.path.insert(0, tools_dir)

        return importlib.import_module("improve")


def _sweep_linkage(root: Path, ticket_id: str) -> dict:

    """The strict Core-sweep links naming `ticket_id` (T-1434 M4)."""

    try:

        improve = _improve_module()

    except ImportError as exc:

        return {"ok": False, "linked": False, "error": str(exc), "links": []}

    return improve.sweep_ticket_linkage(root, ticket_id)


def ticket_reasoning(

    project_root: Path | str,

    ticket_id: str,

    agent: str,

    recurrence: str,

    weak_model: str,

    dry_run: bool = False,

) -> Result:

    """Canonical writer for the Core-sweep reasoning-gate linkage (T-1434 M4).


    `recurrence:` (META-IMPROVEMENT) and `weak_model:` (WEAK-MODEL PRECEDENT)

    are required by the validator on a ticket produced by a STRICT Core sweep

    CONFIRMED PROTOCOL_VIOLATION disposition, and until now no canonical

    writer existed: the only way to satisfy the check was a raw BOARD edit.

    This operation refuses unless that exact linkage resolves through the ONE

    sweep grammar, so reasoning text can never be attached to an arbitrary

    ticket; an identical repeat is idempotent and writes nothing.

    """

    root = Path(project_root)

    for label, value in (("recurrence", recurrence), ("weak_model", weak_model)):

        if not value or not value.strip():

            return _refuse("VALIDATION_FAILED", f"{label} text is required", ticket=ticket_id)

        try:

            assert_single_record(value, label)

        except ValueError as exc:

            return _refuse("VALIDATION_FAILED", str(exc), ticket=ticket_id)

    op_id = "ticket-reasoning-" + uuid4_hex()

    now, utc = _now(), _utc_iso()

    docs, state, board, log_tail = _read(root)

    if board["errors"]:

        return _refuse(

            "VALIDATION_FAILED",

            "BOARD parse error(s): " + "; ".join(board["errors"][:3]),

            ticket=ticket_id,

        )

    if ticket_id not in board["tickets"]:

        return _refuse("TICKET_NOT_FOUND", f"{ticket_id} not on the board", ticket=ticket_id)

    linkage = _sweep_linkage(root, ticket_id)

    if not linkage.get("linked"):

        detail = (

            "no strict Core sweep CONFIRMED PROTOCOL_VIOLATION disposition "

            f"references {ticket_id}; the reasoning gates bind only to a real "

            "sweep linkage -- a ticket that a strict sweep did not produce is "

            "never given reasoning text"

        )

        if linkage.get("error"):

            detail += f" (linkage scan unavailable: {linkage['error']})"

        return _refuse("TICKET_REASONING_NOT_LINKED", detail, ticket=ticket_id)

    recurrence = escape_ticket_description(redact_credentials(recurrence.strip()))

    weak_model = escape_ticket_description(redact_credentials(weak_model.strip()))

    fields = board["tickets"][ticket_id].get("fields", {})

    if fields.get("recurrence") == recurrence and fields.get("weak_model") == weak_model:

        return Result(

            True,

            "ALREADY_LINKED",

            data={

                "ticket": ticket_id,

                "idempotent": True,

                "links": [link["ref"] for link in linkage["links"]],

            },

            message="the exact reasoning linkage is already recorded",

        )

    event, line = _event_line(

        docs,

        log_tail,

        "DEC",

        ticket_id,

        agent,

        "ticket reasoning linkage written via SAIOPS "

        f"({len(linkage['links'])} strict sweep ref(s))",

        now,

        op_id,

    )

    try:

        projected = _project_board_mutation(

            root,

            docs["board"].text_norm,

            lambda board: _ticket_fields_in_place(

                board,

                ticket_id,

                {"recurrence": recurrence, "weak_model": weak_model},

                enforce_cap=False,

            ),

            [ticket_id],

            op_id=op_id,

            event_id=f"E-{event}",

            reason="existing/proposed oversized BOARD record requires canonical reasoning update",

        )

    except ValueError as exc:

        return _refuse("VALIDATION_FAILED", str(exc), ticket=ticket_id)

    new_board = projected.board_text

    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"

    new_state = patch_state(

        docs["state"].text_norm,

        {

            "last_event": event,

            "updated": utc,

            "agent": _seat_agent(state, docs["board"].text_norm, agent),

        },

    )

    errors = validate_texts(

        new_state, new_board, new_log, current_agent=agent, sealed_events=docs["_history"]

    )

    if errors:

        return _refuse(

            "VALIDATION_FAILED",

            "proposed reasoning update fails fast validation: " + "; ".join(errors[:5]),

            ticket=ticket_id,

        )

    targets = [

        *_log_targets(docs, new_log),

        *projected.targets,

        _target(docs["board"], ".saipen/BOARD.md", "board", new_board),

        _target(docs["state"], ".saipen/STATE.md", "state", new_state),

    ]

    plan = build_plan(

        "ticket_reasoning",

        agent,

        _identity(root),

        {"operation": "ticket_reasoning", "ticket": ticket_id},

        _docs_preconditions(docs, "state", "board", "log"),

        targets,

        {

            "ok": True,

            "code": "TICKET_REASONING_WRITTEN",

            "ticket": ticket_id,

            "event_id": f"E-{event}",

            "links": [link["ref"] for link in linkage["links"]],

        },

        op_id=op_id,

    )

    if dry_run:

        return _render_plan(plan)

    return apply_plan(root, plan)


def _user_request_body(

    text: str,

    priority: str,

    verify: str,

    needs: list[str],

    supersedes: str | None = None,

) -> str:

    """The DURABLE request document -- the complete body, never the BOARD title.


    Deterministic on purpose: no timestamp, no nonce. The intake receipt is

    content-addressed, so an identical re-submission resolves to the SAME

    receipt instead of minting a second authority for one request. That is the

    whole idempotency story -- a retry after a crash is safe by construction.


    T-1363: content equality is a TRANSPORT identity, not an ACTION identity.

    "run the nightly cleanup" asked again next week is a new instruction, and

    the old digest answered it with `TICKET_ALREADY_DONE` -- so the only way

    to ask again was to reword the request, which is the user changing their

    words to defeat a hash. `supersedes` records the durable fact that makes

    the two different: THIS request follows a previous identical one that is

    finished. It is derived, never invented, so a retry of the new action

    renders the identical body and still resolves to its own single receipt.

    """

    lines = [

        "# User request",

        "",

        "priority: " + priority,

        "verify: " + verify,

    ]

    if needs:

        lines.append("needs: " + ", ".join(needs))

    if supersedes:

        lines.append("supersedes: " + supersedes)

    lines.extend(["", "## Request", "", text.strip(), ""])

    return "\n".join(lines)


def _request_title(text: str, limit: int = 160) -> str:

    """One BOARD-safe line derived from the request, never a replacement for it.


    BOARD carries a title; `.saipen/intake` carries the authority. The two are

    different artifacts, and this function is the only place that turns the

    second into the first.

    """

    first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")

    first = re.sub(r"\s+", " ", first)

    if len(first) > limit:

        first = first[: limit - 3].rstrip() + "..."

    return first


@_state_guard

def user_request(

    project_root: Path | str,

    agent: str,

    text: str,

    priority: str = "P1",

    verify: str | None = None,

    needs: list[str] | None = None,

    dry_run: bool = False,

    supersedes: str | None = None,

    supersede_ingress: bool = False,

    source_receipt: str | None = None,

) -> Result:

    """Persist an explicit user request as durable authority, THEN project it.


    CORE-003 / SRC-026:R003, and the FastPrompter regression in one sentence:

    a fresh user request arrived while an unrelated ticket was being finished,

    the protocol had nowhere to put it that survived a restart, and it was

    lost. The ordering here is the fix and it is not negotiable:


        1. the COMPLETE request body becomes a durable intake receipt;

        2. a concise `user_explicit` Work line is projected onto BOARD;

        3. the persisted `next_action` is recomputed through the shared Pick

           Rule, so a free START slot routes to the new request immediately.


    A crash between 1 and 2 leaves a recoverable receipt, never a ticket whose

    request body is gone; the retry is idempotent because the receipt is

    content-addressed. A crash before 1 loses nothing durable.


    CORE-001 integration: this is an OUT-OF-BAND operation. Recording user

    intent while another agent owns the active ticket must not move the

    execution seat -- the acting identity is journal provenance; the seat is

    left exactly where it was.

    """

    root = Path(project_root)

    if not isinstance(text, str) or not text.strip():

        return _refuse("INCOMPLETE_TICKET", "user request text is required (semantic input)")

    if not re.fullmatch(r"P[0-9]", priority or ""):

        return _refuse("VALIDATION_FAILED", "priority " + repr(priority) + " is not P0-P9")

    # T-1398: the same rule the start door carries. `user-request 2>&1` is a

    # shell line the shell itself would consume as transport; the operator

    # bytes are not a request under either ingress verb.

    from . import guard_events as _guard_events


    if _guard_events.shell_control_expression(text.strip()):

        return _refuse(

            "INGRESS_SHELL_CONTROL",

            "the user request is shell control syntax, not a request: a shell "

            "would consume it as transport and pass no task at all; name the "

            "task in words",

            canonical_next_command="saipen start '<the task, one line>'",

        )

    needs = list(needs or [])

    # T-1372: the other ingress door. `start` and `user-request` are the two

    # verbs the guard refuses on transport, so closing only one of them would

    # leave the paraphrase a door with a different name on it.

    from . import operator_task, pending_ingress


    obligation = pending_ingress.pending(root)

    owed = pending_ingress.enforce(

        root, text.strip(), supersede=supersede_ingress, commit=not dry_run

    )

    if owed is not None:

        return _refuse(owed.pop("code"), owed.pop("detail"), **owed)

    # T-1376: the same witness the other ingress door asks for.

    provenance = {} if source_receipt else operator_task.witness(

        text.strip(),

        obligation_met=bool(obligation) and not obligation.get("malformed"),

        root=root,

    )

    if "code" in provenance:

        return _refuse(provenance.pop("code"), provenance.pop("detail"), **provenance)

    verify_text = (verify or "").strip() or USER_REQUEST_VERIFY

    if _is_placeholder_verify(verify_text):

        return _refuse(

            "INCOMPLETE_TICKET",

            "verify is a placeholder; an explicit user request still needs a real DONE proof",

            verify=verify_text,

        )

    # CORE-003 / SRC-026:R003, ordering invariant: `verify` is PROJECTED onto

    # BOARD, so it must be single-record-safe BEFORE durable capture. An

    # invalid scalar is a malformed request -- reject it with zero Source

    # receipt, zero BOARD mutation, zero STATE mutation and zero LOG mutation;

    # never capture first and discover the unsafe projection afterwards.

    # (The complete request BODY may stay multiline: intake authority, not a

    # BOARD scalar -- only the projected `title`/`verify` are constrained, and

    # `_request_title` collapses the body to one line by construction.)

    try:

        assert_single_record(verify_text, "verify")

    except ValueError as exc:

        return _refuse("VALIDATION_FAILED", str(exc))

    title = _request_title(text)

    body = _user_request_body(text, priority, verify_text, needs, supersedes)


    from . import intake


    captured_source = None

    if source_receipt:

        # START has already captured and bound the delivery. Its exact Source

        # remains the authority after transport retirement; a new witness would

        # relabel that event as model-supplied and allocate another Source.

        captured_source = intake.read_body(root, source_receipt)

        if (not captured_source.get("ok") or captured_source.get("body") != body

                or captured_source.get("location") != "active"):

            return _refuse("VALIDATION_FAILED", "captured request does not match this exact Source")

        provenance = (captured_source.get("meta") or {}).get("request_provenance") or {}


    # Idempotency BEFORE any write: an identical request already captured and

    # already projected returns the SAME receipt and the SAME Work. Retrying a

    # request must never fork the authority for it.

    existing = (

        {"receipt": source_receipt,

         "linked_work": (captured_source.get("meta") or {}).get("linked_work")}

        if captured_source else intake.find_by_body(root, body, request_provenance=provenance)

    )

    if existing and existing.get("linked_work"):

        board_now = parse_board(codec.read_doc(root / ".saipen" / "BOARD.md"))

        if existing["linked_work"] in board_now["tickets"]:

            return Result(

                True,

                "USER_REQUEST_DUPLICATE",

                message="request already captured as "

                + str(existing["receipt"])

                + " -> "

                + str(existing["linked_work"]),

                data={

                    "receipt": existing["receipt"],

                    "ticket": existing["linked_work"],

                    "duplicate": True,

                },

            )


    from .entry import continuation_work


    _docs, current_state, current_board, _tail = _read(root)

    continued = continuation_work(

        current_state,

        current_board["tickets"],

        text,

        verify=verify_text if verify_text != USER_REQUEST_VERIFY else None,

        needs=needs,

        supersedes=supersedes,

    )

    if dry_run:

        # PLAN purity (CORE-003): a previewed user request writes NOTHING --

        # no receipt, no BOARD line, no STATE. The plan names the exact targets

        # it would write instead of minting half of them first.

        return Result(

            True,

            "PLAN",

            message=(

                "continuation would be captured and bound to current Work"

                if continued

                else "user request would be captured durably, then projected"

            ),

            data={

                "operation": "user_request",

                "dry_run": True,

                "continuation": continued is not None,

                "ticket": continued,

                "title": title,

                "priority": priority,

                "verify": verify_text,

                "needs": needs,

                "targets": [

                    ".saipen/intake (source receipt)",

                    ".saipen/LOG.md",

                    ".saipen/BOARD.md",

                    ".saipen/STATE.md",

                ],

            },

        )


    captured = {"ok": True, "receipt": source_receipt} if captured_source else intake.capture(

        root, body, source_kind="user_instruction", request_provenance=provenance

    )

    if not captured.get("ok"):

        diagnostic = captured if isinstance(captured, dict) else {}

        return _refuse(

            _source_refusal_code(diagnostic, "SOURCE_UNRESOLVED"),

            "user request could not be captured durably: "

            + str(diagnostic.get("detail") or diagnostic),

            # SAIHANDOFF AGENT_DRIFT DRIFT-001: the refusal already knows its
            # canonical recovery command (route_source_refusal attached it).
            # Burying it in prose left the TOP-LEVEL answer with no action, so
            # the agent reverse-engineered the inbox instead of running the
            # one command that resolves it.
            receipt=diagnostic.get("receipt"),

            diagnostic=diagnostic,

            canonical_next_command=diagnostic.get("canonical_next_command"),

        )

    receipt = captured.get("receipt")


    # Capture may have observed a concurrent checkpoint. Re-read the binding;

    # the canonical link writer still checks its own snapshot under the lock.

    _docs, current_state, current_board, _tail = _read(root)

    continued = continuation_work(

        current_state,

        current_board["tickets"],

        text,

        verify=verify_text if verify_text != USER_REQUEST_VERIFY else None,

        needs=needs,

        supersedes=supersedes,

    )

    if continued is not None:

        linked = intake.link_work_to(root, receipt, continued)

        if not linked.get("ok"):

            return _refuse(
                _source_refusal_code(linked, "SOURCE_UNRESOLVED"),
                str(linked),
                receipt=receipt,
                diagnostic=linked,
                canonical_next_command=(
                    linked.get("canonical_next_command")
                    if isinstance(linked, dict)
                    else None
                ),
            )

        return Result(

            True,

            "USER_REQUEST_RECORDED",

            message=f"continuation {receipt} bound to current Work {continued}; no new ticket",

            data={

                "receipt": receipt,

                "ticket": continued,

                "continuation": True,

                "next_action": current_state.get("next_action"),

            },

        )


    # Model-supplied prose may not enter or renew an operator-owned
    # maintenance goal by imitating its entry text. The ONE protected-goal
    # classifier reads the request and existing BLOCKED membership; a hit
    # links to the existing blocker instead of minting duplicate Work
    # (SRC-393 protected identity).
    authority = operator_task.authority_for_receipt(root, receipt, existing_only=False)

    if not authority.get("user_explicit"):

        from .goal_authority import is_protected_goal_request, protected_goal_blocker

        try:

            protected = is_protected_goal_request(root, text)

            existing_blocker = (
                protected_goal_blocker(root, protected, current_board["tickets"])
                if protected
                else None
            )

        except ValueError as exc:

            return _refuse(
                "GOAL_INVENTORY_UNAVAILABLE",
                str(exc),
                receipt=receipt,
                ticket=None,
                next_action=current_state.get("next_action"),
            )

        if protected:

            if existing_blocker is not None:

                linked = intake.link_work_to(root, receipt, existing_blocker)

                if not linked.get("ok"):

                    return _refuse(
                        _source_refusal_code(linked, "SOURCE_UNRESOLVED"),
                        str(linked),
                        receipt=receipt,
                        ticket=None,
                        duplicate=False,
                    )

            return Result(
                False,
                "PROTECTED_OPERATION_BLOCKED",
                message=(
                    f"model_supplied request attempts to enter/authorize protected maintenance goal "
                    f"{protected['goal_id']!r}; "
                    + (f"linked to existing blocker {existing_blocker} " if existing_blocker else "")
                    + "without creating duplicate Work"
                ),
                data={
                    "receipt": receipt,
                    "ticket": existing_blocker,
                    "duplicate": existing_blocker is not None,
                    "protected_goal": protected["goal_id"],
                    "blocker": existing_blocker,
                },
            )


    projected = _project_user_request(root, agent, receipt, title, priority, verify_text, needs)

    if not projected.ok:

        # The receipt survives on purpose: an unroutable receipt is

        # RECOVERABLE (the same request re-run adopts it); a lost request body

        # is not.

        return projected

    ticket_id = projected.data.get("ticket")

    linked = intake.link_work_to(root, receipt, ticket_id)

    if not linked.get("ok"):

        return _refuse(

            linked.get("code", "ORPHAN_RECEIPT"),

            "user request "

            + str(receipt)

            + " was projected as "

            + str(ticket_id)

            + " but could not be linked to it: "

            + str(linked.get("detail") or linked),

            receipt=receipt,

            ticket=ticket_id,

        )

    return Result(

        True,

        "USER_REQUEST_RECORDED",

        message="user request captured as " + str(receipt) + " and projected as " + str(ticket_id),

        data={

            "receipt": receipt,

            "ticket": ticket_id,

            "user_explicit": operator_task.authority_for_receipt(root, receipt)["user_explicit"],

            "next_action": projected.data.get("next_action"),

            "event_id": projected.data.get("event_id"),

        },

    )


def authority_capture(

    project_root: Path | str,

    agent: str,

    text: str,

    *,

    dry_run: bool = False,

) -> Result:

    """Persist ONE operator-authority capsule and project NOTHING (T-1414).


    The retirement contract already demands `--authority SRC-###` whose stored

    bytes carry an operator-authority capsule granting exactly the Work's

    receipts -- and it must not be weakened to trust prose, event text, Work

    titles or command lines. What was missing is the pure persistence half:

    every existing ingress (`start`, `user-request`, `source capture`) either

    also projected Work or accepted arbitrary bodies. This owner captures the

    SAME closed capsule grammar the retirement parser owns, with an explicit

    non-projecting policy, so the operator's decision becomes one Source and

    zero Work/ticket/goal/Improve rows.

    """

    from . import intake as _intake

    from . import retirement as _ret


    root = Path(project_root)

    if not isinstance(text, str) or not text.strip():

        return _refuse(

            "INVALID_AUTHORITY_CAPTURE",

            "authority capture needs the exact UTF-8 capsule bytes from --file or --hex",

        )

    from . import debt_authority, gate_decision, goal_authority, history_retention


    try:

        _gate_capsule = goal_authority.parse_capsule(text)

    except (ValueError, TypeError):

        _gate_capsule = {}

    is_gate = _gate_capsule.get("kind") == gate_decision.KIND

    is_debt = _gate_capsule.get("kind") == debt_authority.KIND

    is_policy = _gate_capsule.get("kind") == history_retention.POLICY_CAPSULE_KIND

    if is_debt:

        try:

            debt_authority.parse(text)

            problem = None

        except (ValueError, TypeError, KeyError) as exc:

            problem = str(exc)

    elif is_policy:

        problem = history_retention.policy_capsule_problem(text)

    else:

        problem = gate_decision.capsule_problem(text) if is_gate else _ret.capsule_problem(text)

    if (

        not is_gate

        and not is_debt

        and not is_policy

        and problem

        and not _ret.authority_grants(text).problems

    ):

        from . import handoff as _handoff


        handed = _handoff.handoff_grants(text)

        if handed.problems:

            problem = "; ".join(handed.problems) + " -- " + _handoff.grammar_hint()

        elif handed.grants:

            problem = None

        else:

            problem += "; or a claim handoff: " + _handoff.grammar_hint()

    if problem:

        return _refuse("INVALID_AUTHORITY_CAPTURE", problem)

    from . import operator_task


    provenance = operator_task.witness(text, root=root)

    if "code" in provenance:

        return _refuse(provenance["code"], provenance["detail"])

    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()

    operation_id = "authority-capture-" + digest[:16]

    if dry_run:

        existing = _intake.find_by_body(root, text, request_provenance=provenance)

        if existing and existing.get("invalid"):

            invalid = existing["invalid"]

            return _refuse(_source_refusal_code(invalid, "SOURCE_UNRESOLVED"), str(invalid))

        return Result(

            True,

            "PLAN",

            message="operator-authority capsule would be captured as its own Source",

            data={

                "operation": "authority_capture",

                "dry_run": True,

                "receipt": (existing or {}).get("receipt"),

                "source_sha256": digest,

                "operation_id": operation_id,

                "projection_policy": _intake.PROJECTION_AUTHORITY_ONLY,

                "targets": [".saipen/intake/active (source receipt)"],

            },

        )

    captured = _intake.capture(

        root,

        text,

        source_kind="user_instruction",

        request_provenance=provenance,

        projection_policy=_intake.PROJECTION_AUTHORITY_ONLY,

    )

    if not captured.get("ok"):

        return _refuse(

            _source_refusal_code(captured, "SOURCE_UNRESOLVED"),

            "operator-authority capsule could not be captured durably: "

            + str(captured.get("detail") or captured),

        )

    operator_task.authority_for_receipt(root, captured["receipt"], existing_only=False)

    duplicate = str(captured.get("code") or "").startswith("SOURCE_DUPLICATE")

    return Result(

        True,

        "AUTHORITY_ALREADY_CAPTURED" if duplicate else "AUTHORITY_CAPTURED",

        message="operator-authority capsule captured as "

        + str(captured.get("receipt"))

        + (" (already present)" if duplicate else "")

            + ("; scoped gate authority, no Work projected" if is_gate or is_debt

           else "; it authorizes retirement and projects no Work"),

        data={

            "receipt": captured.get("receipt"),

            "source_sha256": captured.get("source_sha256") or digest,

            "operation_id": operation_id,

            "projection_policy": _intake.PROJECTION_AUTHORITY_ONLY,

            "source_kind": "user_instruction",

            "duplicate": duplicate,

            "linked_work": None,

        },

    )


def _project_user_request(

    root: Path,

    agent: str,

    receipt: str,

    title: str,

    priority: str,

    verify: str,

    needs: list[str],

) -> Result:

    """ONE journaled transaction: LOG + BOARD Work + recomputed routing."""

    from . import operator_task


    authority = operator_task.authority_for_receipt(root, receipt, existing_only=False)

    priority = operator_task.projection_priority(priority, authority)

    op_id = "userreq-" + uuid4_hex()

    now, utc = _now(), _utc_iso()

    docs, state, board, log_tail = _read(root)

    if board["errors"]:

        return _refuse(

            "VALIDATION_FAILED", "BOARD parse error(s): " + "; ".join(board["errors"][:3])

        )

    for need in needs:

        if need not in board["tickets"]:

            return _refuse("TICKET_NOT_FOUND", "dangling needs: " + need)

    tid = next_ticket_id(

        docs["board"].text_norm,

        docs["_history"].text,

        history_max_ticket_id=getattr(docs["_history"], "max_ticket_id", None),

    )

    ticket_id = "T-" + str(tid)


    def render(title_text: str, verify_text: str) -> str:

        return (

            "- [ ] "

            + ticket_id

            + " ["

            + priority

            + "] "

            + escape_ticket_description(redact_credentials(title_text))

            + (" | needs: " + ", ".join(needs) if needs else "")

            + " | verify: "

            + escape_ticket_description(redact_credentials(verify_text))

            + (" | user_explicit: " + USER_EXPLICIT_TRUE if authority["user_explicit"] else "")

            + " | request_witness: "

            + authority["witness"]

            + " | source_receipts: "

            + receipt

        )


    # A projected Work that cannot be CLAIMED is the same dead end SRC-044

    # was: the receipt is durable, the row exists, and the next canonical step

    # refuses. Claiming appends exactly ` | owner: <agent> | claim_time:

    # <ISO-8601 Z>`, so that much of the cap belongs to the claim, not to the

    # projection, and the shrink below must leave it.

    cap = MAX_LIVE_RECORD_CHARS - len(" | owner: " + agent + " | claim_time: ") - 20


    def shrink(text: str, current: str, other: str, first: bool) -> tuple[str, str]:

        """Trim `text` until the rendered row fits, or until nothing is left.


        Escaping and redaction change lengths, so each step shrinks by the

        MEASURED excess and re-renders; predicting the rendered size is how a

        loop like this stops converging.

        """

        pointer = " ... [full text: " + receipt + "]"

        keep = len(text)

        while keep > 0:

            candidate = text[:keep].rstrip() + pointer

            rendered = render(candidate, other) if first else render(other, candidate)

            if len(rendered) <= cap:

                return candidate, rendered

            keep -= max(1, len(rendered) - cap)

        pointer = "see " + receipt

        return pointer, (render(pointer, other) if first else render(other, pointer))


    line = render(title, verify)

    board_title, board_verify = title, verify

    if len(line) > cap:

        # T-1363 / SRC-044: the request is already durable in `receipt`, the

        # complete verify clause included. Refusing the projection here left

        # that receipt linked to nothing -- measured live -- and a retry of the

        # same request refused the same way, so the user's intent had no Work

        # at all. BOARD carries a compact reference instead, exactly what the

        # cap's own refusal asks for; the receipt stays the authority.

        board_verify, line = shrink(verify, line, title, first=False)

    if len(line) > cap:

        # An enormous TITLE can overflow the row on its own. Shrink it the same

        # way rather than looping on a verify that is already at its floor.

        board_title, line = shrink(title, line, board_verify, first=True)

    if len(line) > cap:

        # Nothing the projection owns is left to trim: `needs` and the ticket

        # identity are the remainder. ONE bounded answer that names the durable

        # receipt and the exact way forward -- never a retry that loops.

        return _refuse(

            "BOARD_RECORD_OVERSIZE",

            f"the request is durable as {receipt}, but even a minimum BOARD row is "

            f"{len(line)} characters against a claimable budget of {cap} because "

            f"`needs` names {len(needs)} ticket(s); resubmit it with fewer `needs`",

            receipt=receipt,

            canonical_next_command=f"saipen start --receipt {receipt}",

            needs=needs,

        )

    verify = board_verify

    title = board_title

    new_board = _insert_todo(docs["board"].text_norm, line)

    event, event_line = _event_line(

        docs,

        log_tail,

        "DEC",

        ticket_id,

        agent,

        _actor_provenance(

            state,

            agent,

            "user request "

            + receipt

            + " projected as "

            + ticket_id

            + " ("

            + ("user_explicit" if authority["user_explicit"] else "local candidate")

            + "; witness "

            + authority["witness"]

            + ")",

        ),

        now,

        op_id,

    )

    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + event_line + "\n"

    owned = {

        "last_event": event,

        "updated": utc,

        # CORE-001 CONTROL B: persisting user intent is OUT-OF-BAND. It never

        # takes the active execution seat from the agent that owns it. The seat

        # is PRESERVED from the BEFORE snapshot; a corrupt BEFORE ownership

        # state refuses instead of being silently healed.

    }

    try:

        owned["agent"] = _seat_agent(state, docs["board"].text_norm, agent)

    except OwnershipSplitError as exc:

        return _refuse("VALIDATION_FAILED", str(exc))

    new_state = patch_state(docs["state"].text_norm, owned)

    # The persisted route is recomputed in the SAME transaction: a free START

    # slot must point at the new explicit request immediately, not whenever a

    # later `continue` happens to run. A legitimate WAIT brake and a live

    # active ticket both keep their own continuation -- same shared rule the

    # ordinary ticket projection uses, so the two cannot diverge.

    new_state = _recompute_free_slot_route(new_state, new_board, state, agent, root=root)

    errors = validate_texts(

        new_state, new_board, new_log, current_agent=agent, sealed_events=docs["_history"]

    )

    if errors:

        return _refuse(

            "VALIDATION_FAILED", "proposed state fails fast validation: " + "; ".join(errors[:5])

        )

    targets = [

        *_log_targets(docs, new_log),

        _target(docs["board"], ".saipen/BOARD.md", "board", new_board),

        _target(docs["state"], ".saipen/STATE.md", "state", new_state),

    ]

    plan = build_plan(

        "user_request",

        agent,

        _identity(root),

        {"operation": "user_request", "receipt": receipt, "ticket": ticket_id},

        _docs_preconditions(docs, "state", "board", "log"),

        targets,

        {

            "ok": True,

            "code": "USER_REQUEST_RECORDED",

            "ticket": ticket_id,

            "receipt": receipt,

            "event_id": "E-" + str(event),

            "next_action": parse_state(new_state).get("next_action"),

        },

        op_id=op_id,

    )

    if isinstance(plan, Result):

        return plan

    return apply_plan(root, plan)


@_state_guard

def cohort_reconcile(project_root, cohort_id, agent, *, sources, review_work, dry_run=False):

    """Preserve old pending membership while adopting its reviewed final batch."""

    from .cohort_reconcile import plan as reconcile_plan


    root = Path(project_root)

    planned = reconcile_plan(root, cohort_id, agent, sources, review_work)

    if isinstance(planned, Result):

        return planned

    return _render_plan(planned) if dry_run else apply_plan(root, planned)


def cohort_status(project_root: Path | str, cohort_id: str) -> Result:

    """Read-only cohort projection: membership, scope, readiness, publication."""

    from . import closure as _closure


    root = Path(project_root)

    try:

        registry = _closure.read_registry(root)

    except (OSError, ValueError) as exc:

        return _refuse("VALIDATION_FAILED", "cohort registry is unreadable: " + str(exc))

    cohort = (registry.get("cohorts") or {}).get(cohort_id)

    if cohort is None:

        return _refuse(

            "VALIDATION_FAILED",

            "cohort " + cohort_id + " has no durable registry record -- BOARD "

            "prose is not cohort authority",

        )

    readiness = _closure.cohort_readiness(root, cohort)

    return Result(

        True,

        "COHORT_STATUS",

        data={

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

    )


@_state_guard

def cohort_ship(

    project_root: Path | str,

    cohort_id: str,

    agent: str,

    dry_run: bool = False,

    current_capability: str | None = None,

) -> Result:

    """Publish ONE cohort batch through the EXISTING release machinery.


    CORE-003 / SRC-026:R003. The members already closed with evidence; what

    remains is the publication obligation the batch owns collectively. This

    function does not publish anything itself -- it derives the frozen batch

    scope (each shared path exactly once, bound to the live bytes every member

    attributed) and hands it to `release.plan_release` as a carrier, so the

    R001-hardened staging, foreign-index protection, ship gate, tag/push and

    recovery are the same code an ordinary release runs.


    Repeating a ship is a deterministic already-published refusal, not a

    second publication.

    """

    from . import closure as _closure

    from .release import ReleaseRefusal, execute_release, plan_release


    root = Path(project_root)

    try:

        registry = _closure.read_registry(root)

    except (OSError, ValueError) as exc:

        return _refuse("VALIDATION_FAILED", "cohort registry is unreadable: " + str(exc))

    cohort = (registry.get("cohorts") or {}).get(cohort_id)

    if cohort is None:

        return _refuse(

            "VALIDATION_FAILED",

            "cohort " + cohort_id + " has no durable registry record -- BOARD "

            "prose is not cohort authority",

        )

    if cohort.get("publication_status") == "shipped":

        return _refuse(

            "VALIDATION_FAILED",

            "cohort "

            + cohort_id

            + " is already published (release "

            + str(cohort.get("release_op_id"))

            + ", version "

            + str(cohort.get("version"))

            + "); a second ship would publish the same batch twice",

            cohort=cohort_id,

        )

    readiness = _closure.cohort_readiness(root, cohort)

    if not readiness["ready"]:

        return _refuse(

            "COHORT_NOT_READY",

            "cohort "

            + cohort_id

            + " is not ready to publish: "

            + "; ".join(readiness["problems"][:3]),

            cohort=cohort_id,

        )

    try:

        scope = _closure.cohort_scope(cohort)

    except ValueError as exc:

        return _refuse("VALIDATION_FAILED", str(exc), cohort=cohort_id)

    if not scope:

        return _refuse(

            "SOURCE_SCOPE_MISSING",

            "cohort " + cohort_id + " has no batch scope to publish",

            cohort=cohort_id,

        )

    members = sorted(cohort.get("members") or {})

    carrier = {

        "cohort_id": cohort_id,

        # The carrier needs ONE Work identity for the release receipt; the

        # batch's own authority is `cohort_id`, and every member is recorded

        # in the registry. The lowest member id is a stable, non-arbitrary

        # choice that survives re-derivation.

        "ticket_id": members[0],

        "scope": scope,

    }

    try:

        plan = plan_release(

            root,

            "cohort-ship",

            dry_run=dry_run,

            cohort_carrier=carrier,

            current_capability=current_capability,

            current_agent=agent,

        )

    except (ReleaseRefusal, ValueError) as exc:

        return _refuse(

            getattr(exc, "code", "VALIDATION_FAILED"),

            getattr(exc, "detail", str(exc)),

            cohort=cohort_id,

        )

    if dry_run:

        # PLAN purity: the carrier is derived and the plan is built, and NOTHING

        # is written -- no registry flip, no release receipt, no Git index touch.

        return Result(

            True,

            "PLAN",

            message="cohort " + cohort_id + " would publish one batch scope",

            data={

                "operation": "cohort_ship",

                "dry_run": True,

                "cohort": cohort_id,

                "members": members,

                "scope": sorted(scope),

                "version": plan.version,

                "tag": plan.tag,

                "mode": plan.mode,

            },

        )

    outcome = execute_release(root, plan)

    if not outcome.get("ok"):

        return _refuse(

            outcome.get("code", "RELEASE_FAILED"),

            str(outcome.get("detail") or outcome.get("message") or "cohort publication failed"),

            cohort=cohort_id,

        )

    return Result(

        True,

        "COHORT_SHIPPED",

        message="cohort " + cohort_id + " published as one batch",

        data={

            "cohort": cohort_id,

            "members": members,

            "scope": sorted(scope),

            "release_op_id": plan.op_id,

            "version": plan.version,

            "tag": plan.tag,

            "mode": plan.mode,

        },

    )


def _newest_block_event_author(events, ticket_id: str) -> str | None:
    """The agent named by the newest `ticket block` event for `ticket_id`.

    T-2245: the unblock gate treated every operator-class head as a human gate,
    so an agent that blocked a row on a measured host dependency could never
    withdraw it when the dependency was later measured PRESENT -- the row was
    permanent unless an operator resolved it. The ledger already records who
    wrote the block; that event, not the row's owner field, is the authorship
    proof. A block written by anyone else (or a human gate) is unchanged.
    """
    for event in reversed(list(events or [])):
        if str(event.get("ticket") or "") != ticket_id:
            continue
        if str(event.get("taxonomy") or "") != "DEC":
            continue
        if not str(event.get("op_id") or "").startswith("ticket-"):
            continue
        if "ticket block via SAIOPS" not in str(event.get("text") or ""):
            continue
        agent = str(event.get("agent") or "").strip()
        return agent or None
    return None


def unblock_requires_operator(blocker: str) -> bool:
    """Whether a blocker OPENS with an operator-gated class token (T-2077/T-461).

    The unblock gate used to scan the WHOLE prose for these tokens, so a
    dependency hold whose explanatory tail mentioned a neighbouring operator
    gate could never be lifted by any canonical route: measured on T-2062,
    whose head is ACTIVE_DEPENDENCY:T-2059 while only the tail names
    WAIT_USER_DECISION, and whose refusal was WAIT_USER_DECISION with zero
    writes. The class is the HEAD, exactly as board.blocker_class documents:
    a substring mention inside free prose is not a class. A blocker that
    genuinely OPENS with one of these tokens stays armed.

    T-461 adds BLOCKED_EXTERNAL: board.deferred_operator_class already names
    it operator-owned, and leaving it out of this gate let a caller lift a
    documented operator acceptance gate with ordinary text.
    """

    head = str(blocker or "").strip().upper().split(" -- ", 1)[0].strip()
    return any(
        token in head
        for token in (
            "WAIT_USER",
            "OPERATOR_REQUIRED",
            "VENDOR_ACCEPTANCE",
            "LIVE_VENDOR",
            "BLOCKED_EXTERNAL",
        )
    )


def unblock_blocker_shape(blocker: str) -> str:
    """Classify a blocker head for the unblock gate: operator|open|unknown.

    `operator` is the closed set that only an authenticated resolve-gate
    decision may lift. `open` is every class the engine already recognizes as
    a protocol hold (dependency reservation, crew role, held/future/warning/
    active, and the duplicate/timeout side-blocks) -- ordinary unblock keeps
    working unchanged. `unknown` is free prose: it proves neither operator
    ownership nor the absence of it, so the gate is fail-closed for a foreign
    agent, while the ticket's own claimholder may still lift the blocker it
    authored. The canonical repair is `ticket reblock`.
    """

    head = str(blocker or "").strip().upper().split(" -- ", 1)[0].strip()
    if not head:
        return "unknown"
    if unblock_requires_operator(head):
        return "operator"
    if head.startswith("ACTIVE_DEPENDENCY"):
        return "open"
    from .board import blocker_class

    if blocker_class(head) is not None:
        return "open"
    if head.startswith(
        (
            "DUPLICATE GOAL INGRESS",
            "DUPLICATE OF",
            "ACCIDENTAL DUPLICATE INGRESS",
            "INVALID_INVOCATION",
        )
    ):
        return "open"
    return "unknown"


#: Classes `ticket reblock` may write. ACTIVE_DEPENDENCY is deliberately
#: absent: a dependency reservation binds a child through `ticket block-for`,
#: and a relabelled hold without that edge would be a claim the board cannot
#: check.
_REBLOCK_CLASSES = frozenset(
    {
        "OPERATOR_REQUIRED",
        "VENDOR_ACCEPTANCE",
        "LIVE_VENDOR",
        "WAIT_USER_CONFIRMATION",
        "WAIT_USER_DECISION",
        "BLOCKED_EXTERNAL",
        "HELD",
        "FUTURE_GATE",
        "PERMANENT_WARNING_OWNER",
        "ACTIVE",
    }
)
_WAIT_ROLE_CLASS_RE = re.compile(r"WAIT_ROLE:[A-Za-z0-9_-]+")


def reblock_class_problem(requested: str) -> str | None:
    """Why `ticket reblock` cannot write this class token, or None."""

    token = str(requested or "").strip()
    if not token:
        return "reblock requires one blocker class token"
    upper = token.upper()
    if upper in _REBLOCK_CLASSES:
        return None
    if _WAIT_ROLE_CLASS_RE.fullmatch(upper):
        return None
    return (
        f"class {token!r} is not writable by reblock; use one of "
        f"{', '.join(sorted(_REBLOCK_CLASSES))} or WAIT_ROLE:<role> "
        "(dependency reservations are written by `ticket block-for`)"
    )


@_state_guard

def ticket_move(

    project_root: Path | str,

    action: str,

    ticket_id: str,

    agent: str,

    payload: str = "",

    dry_run: bool = False,

    scope: str | None = None,

    blocked_on: str | None = None,

    retry_not_before: str | None = None,

    reason: str | None = None,

) -> Result:

    """Move a ticket between BOARD sections.


    `done` is NOT a section move: it is the atomic ticket-closure operation

    (NITRO dogfood III, T-591). A standalone `done` here would leave the split

    (BOARD DONE[x] while STATE still names the ticket in a ticket-bearing

    phase) that the composition audit reproduced. `done` delegates to

    finish_ticket so one public operation, one lifecycle meaning.


    `retry_not_before` (T-1429) is the ONE canonical machine-readable

    deferred-operator due instant, written only on a `block`/`block-for` and

    cleared by `unblock`.

    """

    if action == "done":

        return finish_ticket(project_root, ticket_id, agent, dry_run=dry_run)

    root = Path(project_root)

    now, utc = _now(), _utc_iso()

    plan = _ticket_targets(

        root,

        action,

        ticket_id,

        agent,

        payload,

        now,

        utc,

        scope=scope,

        blocked_on=blocked_on,

        retry_not_before=retry_not_before,

        reason=reason,

    )

    if isinstance(plan, Result):

        return plan

    if dry_run:

        return _render_plan(plan)

    return apply_plan(root, plan)


# ------------------------------------------------------------------ goal


def _state_only_plan(

    root: Path,

    operation: str,

    agent: str,

    mutate,

    event_message: str,

    expected: dict,

    now: str,

    utc: str,

    owned_keys: set,

    ticket_id: str | None = None,

    evidence_preconditions: dict[str, str] | None = None,

    receipt_metadata: dict | None = None,

    extra_targets: list[TargetPlan] | None = None,

    op_id: str | None = None,

    allow_dead_home: bool = False,

    read_once: tuple | None = None,

    log_text: str | None = None,

    repair: bool = False,

) -> OperationPlan | Result:

    # `repair=True` marks an operation whose SUBJECT is damage. Ordinary work

    # must still refuse on a project that fails validation -- that is the write

    # gate doing its job -- but a repair walks in on damage by definition, and

    # several damage classes have separate owners that each need the others'

    # surface to parse. Judging a repair on the whole project is what made that

    # set of repairs mutually unreachable: `normalize-log`, the one owner of a

    # malformed LOG line, refused over a duplicate BOARD id it does not repair

    # and cannot reach (_SAITULS, 17.09.26). A repair is judged on its DELTA;

    # what it inherits is declared, exempted for this one operation, and still

    # reported everywhere else.

    # `log_text` REPLACES the LOG this plan appends its event to. Three callers

    # supply it: `normalize_log` and `quarantine_log_tail`, whose whole point is

    # that the bytes on disk are not a legal ledger, and `seal_log`, which

    # moves those bytes into the sealed history in the same plan. The proposed

    # text still passes `validate_texts` below, so the append-only contract is

    # proved on the result rather than assumed from the input.

    op_id = op_id or (operation + "-" + uuid4_hex())

    # ONE frozen read (second-wave P0): an operation that already read the

    # project for its authorization/derivation decision MUST hand that exact

    # snapshot here, never a second independent `_read`. State can change

    # between reads; two reads would let an authorization proven on snapshot A

    # mutate snapshot B. When no snapshot is supplied this reads once itself --

    # still exactly ONE `_read` per plan. APPLY remains the only later live

    # reread/CAS check.

    if read_once is not None:

        docs, _state, _board, log_tail = read_once

    else:

        docs, _state, _board, log_tail = _read(root, allow_dead_home=allow_dead_home)

    event, line = _event_line(

        docs,

        log_tail,

        "DEC",

        ticket_id,

        agent,

        _actor_provenance(_state, agent, event_message),

        now,

        op_id,

    )

    base_log = docs["log"].text_norm if log_text is None else log_text

    new_log = base_log.rstrip("\n") + "\n" + line + "\n"

    new_state = mutate(docs["state"].text_norm, event)

    # CORE-001: every caller's `mutate` writes `agent: <actor>` into its owned

    # patch. That is correct for the last-writer meaning and WRONG for the

    # execution-seat meaning, and STATE.agent is the second one. This is the

    # ONE choke point every state-only operation passes through, so the seat

    # rule is applied here rather than in each caller's closure. The seat is

    # PRESERVED from the BEFORE snapshot; a corrupt BEFORE ownership state

    # refuses (zero mutation) instead of being silently healed.

    try:

        _seat = _seat_agent(_state, docs["board"].text_norm, agent)

    except OwnershipSplitError as exc:

        return _refuse("VALIDATION_FAILED", str(exc))

    if _seat != agent:

        new_state = patch_state(new_state, {"agent": _seat})

    errors = validate_texts(

        new_state,

        docs["board"].text_norm,

        new_log,

        current_agent=agent,

        sealed_events=docs["_history"],

    )

    if errors and repair:

        from .fast_check import defect_delta, validate_project


        before = validate_texts(

            docs["state"].text_norm,

            docs["board"].text_norm,

            docs["log"].text_norm,

            current_agent=agent,

            sealed_events=docs["_history"],

        )

        errors, _inherited = defect_delta(before, errors)

        inherited_findings = list(validate_project(root) or [])

        if inherited_findings:

            receipt_metadata = {

                **(receipt_metadata or {}),

                "inherited_findings": inherited_findings,

            }

    if errors:

        return _refuse(

            "VALIDATION_FAILED",

            (

                "repair INTRODUCES defects the surface did not have: "

                if repair

                else "proposed state fails fast validation: "

            )

            + "; ".join(errors[:5]),

        )

    targets = [

        *_log_targets(docs, new_log),

        _target(docs["state"], ".saipen/STATE.md", "state", new_state),

    ]

    targets.extend(extra_targets or [])

    expected["event_id"] = f"E-{event}"

    preconditions = _docs_preconditions(docs, "state", "board", "log")

    # Snapshot evidence wins on overlap. If STATE/LOG moved after the domain

    # snapshot but before this generic planner read them, APPLY must refuse

    # the mixed plan rather than authorize against the later bytes.

    preconditions.update(evidence_preconditions or {})

    for target in extra_targets or []:

        # A MISSING extra target's live hash is "" (journal._hash_file), while

        # codec.read_document of a missing file hashes empty BYTES. The plan

        # precondition must use the live convention or a first-time write of

        # an extra target would refuse itself as STALE_STATE.

        # A domain snapshot may already bind this target to older bytes.  Keep

        # that earlier authority so a change between planning and extra-target

        # construction becomes STALE_STATE instead of being laundered into the

        # new plan as its own precondition.

        target_before = target.before_hash if (root / target.path).exists() else ""

        if preconditions.get(target.path) == MISSING_FILE_DEPENDENCY and target_before == "":

            # The domain snapshot represented an absent READ dependency with

            # the safe file token; once that same path becomes a WRITE target,

            # journal CAS represents absence as "". Normalize only this exact

            # equivalent state. If another writer creates the file before

            # APPLY, its nonempty live hash still differs from "" and refuses.

            preconditions[target.path] = ""

        else:

            preconditions.setdefault(target.path, target_before)

    return build_plan(

        operation,

        agent,

        _identity(root),

        {"operation": operation, "agent": agent},

        preconditions,

        targets,

        expected,

        op_id=op_id,

        receipt_metadata=receipt_metadata,

    )


@_state_guard

def set_goal_intent(

    project_root: Path | str, agent: str, objective: str, dry_run: bool = False

) -> Result:

    """Record a decided goal pivot: execution_intent goal, counters from 0.

    Owns ONLY intent/counters/last_event/updated/agent -- never phase, task or

    next_action. Claiming the top ticket is a separate operation.


    This is the STATE-only primitive used by existing callers (valve tests,

    intent resume). The CLI `goal` command uses goal_entry instead.

    """

    root = Path(project_root)

    now, utc = _now(), _utc_iso()


    def mutate(text: str, event: int) -> str:

        transitioned = transition_execution_intent(text, "goal", goal_waves=0, goal_tickets=0)

        return patch_state(

            transitioned,

            {

                "last_event": event,

                "updated": utc,

                "agent": agent,

            },

        )


    # W2-004: the STATE-only primitive also refuses a blank/whitespace/

    # normalized-empty objective with ZERO writes before any LOG/counter write.

    _, goal_err = _validate_goal_objective(objective)

    if goal_err is not None:

        return _refuse("INVALID_GOAL", goal_err, objective=objective)


    plan = _state_only_plan(

        root,

        "goal",

        agent,

        mutate,

        f"goal pivot -- {objective}",

        {"ok": True, "code": "GOAL_SET"},

        now,

        utc,

        {"execution_intent", "goal_waves", "goal_tickets"},

    )

    if isinstance(plan, Result):

        return plan

    if dry_run:

        return _render_plan(plan)

    return apply_plan(root, plan)


@_state_guard

def authorize_goal_continuation(

    project_root: Path | str, agent: str, text: str, dry_run: bool = False

) -> Result:

    """Prospective SRC-112 grant; preserve the original goal and all active Work."""

    from . import goal_authority, intake, operator_task


    root = Path(project_root)

    snapshot = _read(root)

    docs, current, board, _ = snapshot

    if board["errors"]:

        return _refuse(

            "VALIDATION_FAILED", "BOARD parse error(s): " + "; ".join(board["errors"][:3])

        )

    guard = _active_claim_refusal(current, docs["board"].text_norm, agent)

    if guard is not None:

        return guard

    dependencies = {}

    try:

        submitted = goal_authority.parse_capsule(text)

        # T-1875 (SRC-304): the capsule owns the requested scope. Reading it
        # here is what makes `continuous_maintenance` a grant an operator can
        # actually issue -- the previous call hard-wired `goal_complete`, so
        # every capsule demanding a standing campaign was rejected as "not
        # this exact existing goal" no matter who signed it. Only the closed
        # set in `current_binding` decides, and the rest of the capsule must
        # still match byte for byte.
        binding = goal_authority.current_binding(

            root, current, docs["_history"].events, dependencies,

            until=submitted.get("authority_until"),

        )

        if submitted != binding:

            return _refuse(

                "VALIDATION_FAILED", "authorization does not name this exact existing goal"

            )

        if current.get("goal_ingress") not in (None, binding["goal_ingress"]):

            return _refuse("VALIDATION_FAILED", "the existing ingress is not bound to this goal")

        if goal_authority.persistent(current):

            old = goal_authority.transition_grant(

                root, current, docs["_history"].events, dependencies

            )

            if (

                old

                and (old.get("receipt_metadata") or {})

                .get("goal_authority_transition", {})

                .get("authorization_sha256")

                == hashlib.sha256(text.encode("utf-8")).hexdigest()

            ):

                return Result(

                    True,

                    "GOAL_AUTHORITY_ALREADY_SET",

                    op_id=old["op_id"],

                    data={"authority_source": current["authority_source"]},

                )

            # A same-goal UPGRADE from a bounded goal_complete grant to the
            # project's continuous maintenance is the operator's own capsule:
            # the goal, ingress, source and valve family are identical, so this
            # is not "a different persistent grant".
            upgrade = (
                current.get("authority_until") == "goal_complete"
                and binding["authority_until"] == "continuous_maintenance"
                and all(
                    current.get(key) == binding[key]
                    for key in (
                        "continuation_authority",
                        "authority_source",
                        "safety_valve_mode",
                        "goal_ingress",
                    )
                )
            )
            if not upgrade:
                return _refuse("VALIDATION_FAILED", "the goal already has a different persistent grant")

    except (OSError, ValueError, KeyError, TypeError) as exc:

        return _refuse("VALIDATION_FAILED", str(exc))

    provenance = operator_task.witness(text, root=root)

    if provenance.get("code"):

        return _refuse(provenance["code"], provenance.get("detail", "invalid operator carrier"))

    authorized = operator_task.authority_for_provenance(provenance, root=root)["goal_pivot"]

    if not authorized:

        # A refused APPLY may already have retired the transport after binding

        # its Source. Reuse only that Source's independently live scoped proof;

        # a fresh carrier can never promote an older model-supplied record.

        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()

        for receipt, indexed in intake._read_index(root).get("active", {}).items():

            if indexed.get("source_sha256") != digest:

                continue

            found = intake.read_body(root, receipt)

            if not found.get("ok"):

                return _refuse(_source_refusal_code(found, "SOURCE_UNRESOLVED"), str(found))

            if operator_task.authority_for_receipt(

                root, receipt, existing_only=True,

            )["goal_pivot"]:

                provenance = (found.get("meta") or {}).get("request_provenance") or {}

                authorized = True

                break

    if not authorized:

        return _refuse(

            "VALIDATION_FAILED", "a fresh externally witnessed operator authorization is required"

        )

    if dry_run:

        return Result(True, "GOAL_AUTHORITY_PREVIEW", data={"binding": binding})

    captured = intake.capture(

        root,

        text,

        source_kind="user_instruction",

        request_provenance=provenance,

        projection_policy=intake.PROJECTION_AUTHORITY_ONLY,

    )

    if not captured.get("ok"):

        return _refuse(

            captured.get("code", "VALIDATION_FAILED"), captured.get("detail", "capture refused")

        )

    receipt = captured["receipt"]

    try:

        operator_task.authority_for_receipt(root, receipt, existing_only=False)

        source = goal_authority.source_proof(root, receipt, binding, dependencies)

    except (OSError, ValueError, KeyError, TypeError) as exc:

        return _refuse("VALIDATION_FAILED", str(exc))

    # Capture is its own immutable ingress operation. Lifecycle APPLY still

    # uses the original frozen snapshot/CAS; a concurrent writer cannot turn

    # an authorization for that goal into a grant for a later one.

    ingress = binding["goal_ingress"]

    # Committed replay is resolved by the proven original receipt above.

    # An unapplied PREPARED attempt may be ABORTED by Recovery; a later fresh

    # authorization must not reuse that terminal operation identity.

    op_id = "goal-authorize-" + provenance["operator_origin"]["nonce"]

    metadata = {

        "binding": binding,

        "goal_ingress": ingress,

        "authorization_receipt": receipt,

        "authorization_sha256": source["source_sha256"],

        "request_provenance": source["request_provenance"],

    }

    now, utc = _now(), _utc_iso()


    def mutate(raw, event):

        metadata["transition_event"] = event

        return patch_state(

            raw,

            {

                # The scope comes from the proven capsule, never from a
                # default: writing `goal_complete` here would silently narrow
                # a standing campaign the operator just authorized.
                **goal_authority.grant_fields(
                    binding["authority_source"], until=binding["authority_until"]
                ),

                "goal_ingress": ingress,

                "last_event": event,

                "updated": utc,

            },

        )


    plan = _state_only_plan(

        root,

        "goal_authorize",

        agent,

        mutate,

        ("goal authority transition -- bounded->operator_persistent; "

         f"{binding['authority_source']}; {receipt}"),

        {

            "ok": True,

            "code": "GOAL_AUTHORIZED",

            "authority_source": binding["authority_source"],

            "authorization_receipt": receipt,

        },

        now,

        utc,

        {*goal_authority.FIELDS, "goal_ingress"},

        read_once=snapshot,

        op_id=op_id,

        evidence_preconditions=dependencies,

        receipt_metadata={"goal_authority_transition": metadata},

    )

    if isinstance(plan, Result):

        return plan

    from .host_authority_client import prepare_operator_goal


    if not prepare_operator_goal(

        provenance["operator_origin"], project=root, operation=op_id,

        semantic_hash=plan.semantic_payload_hash,

        # The broker reserves the exact grant the operator signed; a default
        # here would reserve `goal_complete` for a campaign capsule.
        grant={
            **goal_authority.grant_fields(
                binding["authority_source"], until=binding["authority_until"]
            ),
            "goal_ingress": ingress,
        },

        authorization=binding,

    ):

        return _refuse("VALIDATION_FAILED", "the existing goal origin reservation was refused")

    return apply_plan(root, plan)


def _validate_goal_objective(objective: str | None) -> tuple[str, str | None]:

    """W2-004: ONE shared goal-pivot objective validator.


    Returns (normalized, error). ``error`` is a closed-code detail string when

    the objective is missing, whitespace-only, or redacts to nothing; callers

    MUST refuse (zero writes) on a non-None error. A valid objective is

    returned redacted + stripped so the CLI and every primitive persist the

    SAME canonical text -- no divergent blank-pivot behaviour across callers.

    """

    if objective is None:

        return "", "objective is required (no pivot text supplied)"

    raw = objective.strip()

    if not raw:

        return "", "objective is required (whitespace-only pivot is not a goal)"

    safe = redact_credentials(raw).strip()

    if not safe:

        return "", "objective is required (redacts to nothing -- supply real goal text)"

    return safe, None


def _goal_plan_steps(objective: str) -> list[str]:

    """Decompose a normalized objective into bounded, deterministic plan steps

    (W2-003). Splits on clause boundaries and keeps EVERY clause: planning is

    not an execution budget. F03: the old `steps[:GOAL_TICKET_CAP]` silently

    dropped requirements 21..N, so a 100-clause objective planned 20 tickets and

    lost the rest. Bounded execution is a checkpoint over the durable backlog,

    never permission to truncate the objective. Falls back to the whole

    objective when no clause yields a non-empty step."""

    import re as _re


    clauses = _re.split(r"[\n;]+|\.\s+|\s+--\s+|\bthen\b", objective)

    steps = [c.strip().strip(".!?").strip() for c in clauses]

    steps = [s for s in steps if s]

    if not steps:

        steps = [objective]

    return steps


def _goal_plan_ticket_ids(

    board_text: str, history_text: str, count: int, history_max_ticket_id: int | None = None

) -> list[str]:

    """Allocate one collision-free monotonic ID block from a frozen snapshot."""

    if count < 0:

        raise ValueError(f"goal plan ticket count {count} must be non-negative")

    first = next_ticket_id(board_text, history_text, history_max_ticket_id=history_max_ticket_id)

    return [f"T-{first + offset}" for offset in range(count)]


@_state_guard

def goal_entry(

    project_root: Path | str, agent: str, objective: str, dry_run: bool = False

) -> Result:

    """T-1100 + second-wave W2-003/W2-004: Durable goal-entry operation.


    The ONE canonical pivot that durably captures a NEW objective and plans it

    into the board. Cross-file transaction owns:


    LOG:   pivot DEC event (redacted objective) plus the countable Entry PLAN

           wave bump required by MAINTENANCE.md section 2.4;

    BOARD: checkpoint active DOING ticket -> TODO (demote, clear claim fields);

           generate the new objective's PLAN tickets ABOVE the existing TODO

           (no deletion); promote the first plan ticket to DOING (SCOUT claim).

    STATE: execution_intent -> goal, goal_waves -> 1 (Entry PLAN, exactly once),

           goal_tickets -> 0 (tickets count only after VERIFY), next_action ->

           first plan ticket.


    W2-004: a missing/whitespace/normalized-empty objective is refused with

    ZERO writes before any handover/LOG/counter/BOARD/journal touch.


    T-1446 duplicate-goal idempotence: a semantic objective whose deterministic

    ingress identity (project + normalized objective) already owns a nonterminal

    goal with no new semantic scope is NOT planned again. The existing goal is

    returned as GOAL_ALREADY_CAPTURED with zero LOG/BOARD/STATE writes, so a

    repeated broad shorthand (`cc all`) can never mint a second goal, demote a

    live mission, or consume another verification run. A materially changed

    objective, a changed project, or a TERMINAL prior goal is a NEW scope and

    plans normally.

    """

    # W2-004: validate the objective BEFORE touching any canonical file.

    safe_objective, goal_err = _validate_goal_objective(objective)

    if goal_err is not None:

        return _refuse("INVALID_GOAL", goal_err, objective=objective)


    # The public /goal door is an ingress authority boundary too. A model

    # cannot bypass start's capability policy by spelling the same bytes as

    # `goal`. Preserve an unwitnessed request through the existing local-Work

    # lane; never demote an active ticket, pivot intent, or reset its budget.

    from . import operator_task


    provenance = operator_task.witness(objective, root=project_root)

    if provenance.get("code"):

        return _refuse(provenance["code"], provenance.get("detail", "invalid goal carrier"))

    authority = operator_task.authority_for_provenance(provenance, root=project_root)

    if not authority["goal_pivot"]:

        from .entry import start_work


        captured = start_work(

            project_root,

            agent,

            actor_source="operations.goal_entry",

            text=objective,

            dry_run=dry_run,

        )

        return Result(

            bool(captured.get("ok")),

            captured.get("code", "VALIDATION_FAILED"),

            message=captured.get("detail", ""),

            data={

                key: value for key, value in captured.items() if key not in ("ok", "code", "detail")

            },

        )


    root = Path(project_root)

    now, utc = _now(), _utc_iso()

    # A native event owns one stable operation, including a crash/recovery retry.

    # A second delivery cannot choose another UUID and spend the same intent.

    op_id = "goal-entry-" + provenance["operator_origin"]["nonce"]


    # ONE frozen read (second-wave P0 discipline).

    docs, state, board, log_tail = _read(root)

    if board["errors"]:

        return _refuse(

            "VALIDATION_FAILED",

            "BOARD parse error(s): " + "; ".join(board["errors"][:3]),

        )


    # --- T-1446 duplicate-goal idempotence (deterministic, no LLM guessing) --

    from .cold_recovery import goal_ingress_identity


    ingress = goal_ingress_identity(safe_objective, _identity(root))

    goal_waves = 0

    if state.get("execution_intent") == "goal" and str(state.get("goal_ingress") or "").strip():

        goal_waves = int(state.get("goal_waves") or 0)

        if str(state.get("goal_ingress")) == ingress and goal_waves > 0:

            return Result(

                True,

                "GOAL_ALREADY_CAPTURED",

                message="duplicate goal ingress: this exact objective is already "

                "the active goal; no second goal is planned and no work is "

                "duplicated",

                data={

                    "goal_ingress": ingress,

                    "objective": safe_objective,

                    "goal_waves": goal_waves,

                    "task": state.get("task"),

                    "next_action": state.get("next_action"),

                },

            )


    active_ticket = None

    doing = [t for t in board["tickets"].values() if t["section"] == "## DOING"]

    if doing:

        active_ticket = doing[0]["id"]

        state_task = state.get("task")

        if state_task and state_task != "none" and state_task != active_ticket:

            return _refuse(

                "ACTIVE_TICKET_MISMATCH",

                f"STATE.task={state_task} but BOARD.DOING={active_ticket}; "

                "repair the split before entering goal-driven execution",

            )


    # --- LOG: pivot event ---

    # The pivot text IS the objective identity: `current_binding` and every
    # capsule derivation read everything after this prefix as the objective.
    # The checkpoint note therefore rides the wave event, never the pivot, so a
    # demoted active ticket cannot corrupt the grant's objective binding.
    pivot_msg = f"goal pivot -- {safe_objective}"

    pivot_event, pivot_line = _event_line(

        docs, log_tail, "DEC", active_ticket, agent, pivot_msg, now, op_id

    )

    wave_msg = "goal_waves 0->1"

    if active_ticket:

        wave_msg += f" (active {active_ticket} checkpointed to TODO)"

    wave_event, wave_line = _event_line(

        docs, pivot_event, "DEC", active_ticket, agent, wave_msg, now, op_id

    )

    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + pivot_line + "\n" + wave_line + "\n"


    # --- BOARD: demote active DOING, then plan the new objective above TODO ---

    new_board_text = docs["board"].text_norm

    if active_ticket:

        ticket = board["tickets"][active_ticket]

        raw = ticket["raw"]

        lines = new_board_text.splitlines(keepends=True)

        doing_line_idx = None

        for idx, line in enumerate(lines):

            stripped = line.rstrip("\n")

            if stripped.startswith("- [/] " + active_ticket + " ") or stripped.startswith(

                "- [ ] " + active_ticket + " "

            ):

                doing_line_idx = idx

                break

        if doing_line_idx is not None:

            demoted = raw

            demoted = remove_ticket_field(demoted, "owner")

            demoted = remove_ticket_field(demoted, "claim_time")

            demoted = demoted.replace("- [/] ", "- [ ] ", 1)

            lines.pop(doing_line_idx)

            todo_idx = next(

                i for i, ln in enumerate(lines) if ln.rstrip("\n").startswith("## TODO")

            )

            lines.insert(todo_idx + 1, demoted.rstrip() + "\n")

            new_board_text = "".join(lines)


    # Generate the objective's PLAN tickets (canonical TODO lines, above old

    # TODO) and capture their ids in board order (top first). No deletion of

    # the existing backlog.

    steps = _goal_plan_steps(safe_objective)

    plan_lines = []

    plan_ids = _goal_plan_ticket_ids(

        new_board_text,

        docs["_history"].text,

        len(steps),

        history_max_ticket_id=getattr(docs["_history"], "max_ticket_id", None),

    )

    if (

        len(plan_ids) != len(steps)

        or len(set(plan_ids)) != len(plan_ids)

        or any(re.fullmatch(r"T-[1-9]\d*", ticket_id) is None for ticket_id in plan_ids)

    ):

        return _refuse(

            "VALIDATION_FAILED",

            "goal plan ticket allocator returned duplicate, malformed, or incomplete IDs",

            plan_tickets=plan_ids,

        )

    for step, ticket_id in zip(steps, plan_ids, strict=True):

        desc = escape_ticket_description(step)

        verify = escape_ticket_description(

            f"{step} is complete and the repository-declared verification harness passes"

        )

        plan_lines.append(f"- [ ] {ticket_id} [P1] {desc} | verify: {verify}")

        # A new BOARD identity needs its own structured allocation evidence,

        # just as ticket_add does. The pivot event names the old active Work

        # and cannot prove allocation of any of these new IDs.

        wave_event, allocation_line = _event_line(

            docs,

            wave_event,

            "DEC",

            ticket_id,

            agent,

            "ticket added via SAIOPS -- goal entry",

            now,

            op_id,

        )

        new_log += allocation_line + "\n"

    if plan_lines:

        blines = new_board_text.splitlines(keepends=True)

        todo_idx = next(i for i, ln in enumerate(blines) if ln.rstrip("\n").startswith("## TODO"))

        # Insert the plan block ABOVE existing TODO; plan_lines order preserved

        # (first step on top) so the new objective outranks the old backlog.

        blines.insert(todo_idx + 1, "".join(line + "\n" for line in plan_lines))

        new_board_text = "".join(blines)


    # Promote the FIRST plan ticket to DOING (SCOUT claim) so the Entry PLAN

    # establishes an actionable first step bound to this agent.

    first_id = plan_ids[0] if plan_ids else None

    if first_id is not None:

        new_board_text = _claim_move(

            new_board_text,

            first_id,

            agent,

            utc,

            session_binding=host_session_binding(root),

        )


    from . import goal_authority


    grant = goal_authority.grant_fields(f"E-{pivot_event}")

    # --- STATE: record Entry PLAN exactly once (wave 1) --------------------

    # CORE-009: when the current phase is a ticket-bearing phase (BUILD,

    # VERIFY, etc.), keep it -- goal_entry only changes the intent/task,

    # not the phase. The SCOUT phase is only set when starting from a

    # non-ticket-bearing phase (DONE, INIT).

    cur_phase = state.get("phase") or "DONE"

    if first_id is not None and cur_phase not in ("DONE", "INIT", "BLOCKED"):

        # Keep the current phase; only change task and next_action

        new_phase = cur_phase

    elif first_id is not None:

        new_phase = "SCOUT"

    else:

        new_phase = cur_phase

    if active_ticket and first_id is None:

        new_phase = "DONE"

    next_action = f"PHASE SCOUT {first_id}" if first_id is not None else "saipen continue"

    transitioned = transition_execution_intent(

        docs["state"].text_norm, "goal", goal_waves=1, goal_tickets=0

    )

    new_state = patch_state(

        transitioned,

        {

            "phase": new_phase,

            "task": first_id if first_id is not None else "none",

            "next_action": next_action,

            "goal_ingress": ingress,

            **grant,

            # CORE-009: only set transition_from when the phase actually changes

            "transition_from": (

                (state.get("phase") or "DONE")

                if new_phase != (state.get("phase") or "DONE")

                else new_phase

            ),

            "last_event": wave_event,

            "updated": utc,

            "agent": agent,

        },

    )


    errors = validate_texts(

        new_state, new_board_text, new_log, current_agent=agent, sealed_events=docs["_history"]

    )

    if errors:

        return _refuse(

            "VALIDATION_FAILED",

            "proposed goal-entry state fails fast validation: " + "; ".join(errors[:5]),

        )


    targets = [

        *_log_targets(docs, new_log),

        _target(docs["board"], ".saipen/BOARD.md", "board", new_board_text),

        _target(docs["state"], ".saipen/STATE.md", "state", new_state),

    ]

    expected = {

        "ok": True,

        "code": "GOAL_SET",

        "event_id": f"E-{wave_event}",

        "objective": safe_objective,

        "demoted": active_ticket,

        "plan_tickets": plan_ids,

        "goal_waves": 1,

        "goal_tickets": 0,

        "goal_ingress": ingress,

        "ingress_authority": authority,

        **grant,

    }

    plan = build_plan(

        "goal_entry",

        agent,

        _identity(root),

        {

            "operation": "goal_entry",

            "objective": safe_objective,

            "agent": agent,

            "plan_tickets": plan_ids,

            "goal_ingress": ingress,

            "request_provenance": provenance,

        },

        _docs_preconditions(docs, "state", "board", "log"),

        targets,

        expected,

        op_id=op_id,

        receipt_metadata={"goal_authority": {

            **grant, "goal_ingress": ingress, "request_provenance": provenance,

        }},

    )

    if isinstance(plan, Result):

        return plan

    if dry_run:

        return _render_plan(plan)

    from .host_authority_client import prepare_operator_goal


    if not prepare_operator_goal(

        provenance["operator_origin"], project=root, operation=op_id,

        semantic_hash=plan.semantic_payload_hash, grant={**grant, "goal_ingress": ingress},

    ):

        return _refuse("VALIDATION_FAILED", "the native goal origin reservation was refused")

    result = apply_plan(root, plan)

    if result.ok and provenance.get("ingress_id"):

        operator_task.consume_host_ingress(root, provenance["ingress_id"], op_id)

    return result


def _tripped_consumer_valve_wait(root: Path, state: dict, prior_action: str) -> str | None:

    """Return canonical WAIT text when a bounded non-persistent goal valve is tripped."""

    from .goal_authority import budget_exhausted, persistent, protocol_home

    from .state import parse_wait, safety_valve_wait_text


    if state.get("execution_intent") != "goal":

        return None

    if persistent(state) or protocol_home(root):

        return None

    prior_wait = (

        prior_action

        if (prior_action.startswith("WAIT:") and parse_wait(prior_action) == "safety valve")

        else None

    )

    if budget_exhausted(state, root):

        return prior_wait or safety_valve_wait_text(state)

    # T-2271: a safety-valve WAIT can only state an EXHAUSTED budget. If the

    # effective policy no longer exhausts (switched off, raised, counters

    # reset), the persisted line is stale text nobody owns -- re-planting it

    # here made switching the cap off look like it did nothing.

    return None


def _project_route(

    root: Path,

    routed: dict,

    agent: str,

    *,

    fallback: str,

    wait: str,

) -> str:

    """The gated form of a persisted DONE/none route (T-2082, T-2083).


    The writer and every read surface must agree on ONE executable action. The

    gate chain is the authority: when it rewrites the route it also names the

    action that route needs (a STALE_FAIL crew route names `saipen validate`),

    so the writer stores that action -- never the command the gate refused.

    A refusal with no executable action is a typed stop under the closed WAIT

    grammar. A route the gates do not rewrite stands unchanged.

    """

    action = str(routed.get("action") or "") if routed.get("ok") else ""

    if not action:

        return fallback

    from .router import gate_route as _gate_route


    rewritten = _gate_route(root, routed, agent=agent)

    if rewritten is None:

        return action

    command = str(rewritten.get("action") or "").strip()

    if rewritten.get("ok"):

        return command or action

    return command or wait


@_state_guard

def set_converge_intent(

    project_root: Path | str,

    agent: str,

    target: str = "done",

    dry_run: bool = False,

    *,

    required_source_intent: str | None = None,

) -> Result:

    """Persist a complete converge-family transition without losing work.


    Active ticket continuation remains exact. With no immediate ticket action,

    crew becomes the outer orchestration action; other converge targets retain

    ordinary continuation semantics.

    """

    root = Path(project_root)

    now, utc = _now(), _utc_iso()


    # ONE frozen snapshot for the whole converge_intent operation (second-wave

    # P0): the authorization/derivation decision and the plan must consume the

    # exact same STATE/BOARD/LOG bytes. No second independent `_read`.

    _docs, before_state, _board, _tail = _read(root)

    source_intent = before_state.get("execution_intent") or "normal"

    if required_source_intent is not None and source_intent != required_source_intent:

        return _refuse(

            "STALE_STATE",

            "execution intent changed before converge entry: "

            f"expected {required_source_intent}, found {source_intent}",

            execution_intent=source_intent,

        )

    entry_ticket = before_state.get("task")

    if entry_ticket in (None, "", "none"):

        entry_ticket = None


    def mutate(text: str, event: int) -> str:

        before = parse_state(text)

        transitioned = transition_execution_intent(text, "converge", target)

        active = (

            before.get("task") not in (None, "", "none")

            and before.get("phase") in phases.TICKET_BEARING_PHASES

        )

        if active:

            next_action = before.get("next_action")

        elif target == "crew":

            next_action = _project_route(

                root,

                {"ok": True, "action": "saipen crew", "reason": "crew-converge"},

                agent,

                fallback="saipen crew",

                wait=_CONVERGE_CREW_WAIT,

            )

        else:

            # CORE-003: entering converge must not DISCARD a valid pick. The

            # literal "saipen continue" that used to be written here erased a

            # freshly persisted route -- an explicit user request projected one

            # command earlier was silently demoted back to "figure it out

            # again later". The shared router owns this answer; converge entry

            # only records the intent.

            next_action = "saipen continue"

            from .router import route_next as _route_next


            _routed = _route_next(transitioned, _docs["board"].text_norm, current_agent=agent)

            next_action = _project_route(

                root,

                _routed,

                agent,

                fallback=next_action,

                wait=_CONVERGE_CONTINUE_WAIT,

            )

        return patch_state(

            transitioned,

            {

                "next_action": next_action,

                "last_event": event,

                "updated": utc,

                "agent": agent,

            },

        )


    extra_targets = None

    epoch_op_id = None

    if target == "crew":

        # T-1003 carrier-loss wave: the crew epoch is DURABLE project proof,

        # never only a gitignored recovery receipt. The converge_intent op

        # writes a tracked `.saipen/kitchen/crew_epoch.json` in the SAME

        # journaled mutation, so deleting settled recovery receipts cannot

        # erase the epoch (RECOVERY SCRATCH != DURABLE PROJECT MEMORY).

        from .paths import project_lineage_identity


        # CORE-004: establish lineage BEFORE planning the epoch record so the

        # durable carrier carries the same lineage APPLY will create. A dry-run

        # must not touch IDENTITY.md; a real mutation finalizes lineage first.

        if not dry_run:

            from .journal import ensure_project_lineage, LineageRefusal

            from .lock import NOT_WRITABLE, project_writer_lock, writer_busy_payload


            try:

                with project_writer_lock(root):

                    ensure_project_lineage(root)

            except LineageRefusal as exc:

                return _refuse(

                    exc.code if hasattr(exc, "code") else "VALIDATION_FAILED",

                    f"cannot establish project lineage for crew epoch: {exc}",

                )

            except PermissionError as exc:

                if "WRITER_BUSY" in str(exc):

                    busy = writer_busy_payload(exc)

                    return _refuse(

                        "WRITER_BUSY",

                        busy["detail"],

                        remediation=busy["remediation"],

                        **({"holder": busy["holder"]} if "holder" in busy else {}),

                    )

                if str(exc).startswith(NOT_WRITABLE):

                    return _refuse("CAPABILITY_READ_ONLY", str(exc).split(": ", 1)[1])

                raise

        epoch_op_id = "converge_intent-" + uuid4_hex()

        try:

            epoch_doc = codec.read_document(root / ".saipen" / "kitchen" / "crew_epoch.json")

        except OSError:

            epoch_doc = None

        lineage = project_lineage_identity(root) or ""

        epoch_record = {

            "schema_version": 1,

            "operation": "crew_epoch",

            "op_id": epoch_op_id,

            "target": "crew",

            "status": "COMMITTED",

            "created_at": utc,

            "project_lineage": lineage,

        }

        if entry_ticket is not None:

            epoch_record["ticket_id"] = entry_ticket

        epoch_content = json.dumps(epoch_record, indent=2, sort_keys=True) + "\n"

        epoch_target = _target(

            epoch_doc, ".saipen/kitchen/crew_epoch.json", "report", epoch_content

        )

        extra_targets = [epoch_target]

    converge_metadata = {

        "operation": "converge_intent",

        "target": target,

        "status": "COMMITTED",

        "project_identity": _identity(root),

    }

    if entry_ticket is not None:

        converge_metadata["ticket_id"] = entry_ticket

    plan = _state_only_plan(

        root,

        "converge_intent",

        agent,

        mutate,

        f"execution intent -> converge/{target}",

        {

            "ok": True,

            "code": "CONVERGE_SET",

            "execution_intent": "converge",

            "converge_target": target,

        },

        now,

        utc,

        {"execution_intent", "converge_target", "goal_waves", "goal_tickets", "next_action"},

        ticket_id=entry_ticket,

        receipt_metadata=converge_metadata,

        extra_targets=extra_targets,

        op_id=epoch_op_id,

        read_once=(_docs, before_state, _board, _tail),

    )

    if isinstance(plan, Result):

        return plan

    if dry_run:

        return _render_plan(plan)

    return apply_plan(root, plan)


@_state_guard

def enter_ship_convergence(

    project_root: Path | str,

    agent: str,

    dry_run: bool = False,

) -> Result:

    """Atomically enter the special ``ccc`` converge/ship route.


    Unlike the generic converge-intent operation, this transition owns the

    recovery evidence that makes the I -> SHIP -> J boundary derivable after a

    crash: the exact pre-SHIP source revision, refreshed active ownership, and

    the converge state are committed in one journal transaction.

    """

    root = Path(project_root)

    now, utc = _now(), _utc_iso()

    docs, state, board, log_tail = _read(root)

    if board["errors"]:

        return _refuse(

            "VALIDATION_FAILED",

            "BOARD parse error(s): " + "; ".join(board["errors"][:3]),

        )

    guard = _active_claim_refusal(state, docs["board"].text_norm, agent)

    if guard is not None:

        return guard


    try:

        from freshness import compute_source_identity


        identity = compute_source_identity(root)

    except Exception as exc:

        return _refuse(

            "VALIDATION_FAILED",

            f"cannot capture pre-SHIP source identity: {exc}",

        )


    op_id = "ccc-entry-" + uuid4_hex()

    event, line = _event_line(

        docs,

        log_tail,

        "DEC",

        state.get("task") if state.get("task") not in (None, "", "none") else None,

        agent,

        f"ccc converge target -> ship @{identity.source_head}",

        now,

        op_id,

    )

    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"

    transitioned = transition_execution_intent(

        docs["state"].text_norm,

        "converge",

        "ship",

    )

    new_state = patch_state(

        transitioned,

        {

            "next_action": state.get("next_action") or "saipen continue",

            "last_event": event,

            "updated": utc,

            "agent": agent,

        },

    )

    refreshed_board, active_ticket = _refresh_active_claim(

        docs["board"].text_norm,

        state,

        agent,

        utc,

        root=root,

    )

    new_board = refreshed_board or docs["board"].text_norm

    errors = validate_texts(

        new_state,

        new_board,

        new_log,

        current_agent=agent,

        sealed_events=docs["_history"],

    )

    if errors:

        return _refuse(

            "VALIDATION_FAILED",

            "proposed ccc entry fails fast validation: " + "; ".join(errors[:5]),

        )


    targets = _log_targets(docs, new_log)

    if refreshed_board is not None:

        targets.append(_target(docs["board"], ".saipen/BOARD.md", "board", new_board))

    targets.append(_target(docs["state"], ".saipen/STATE.md", "state", new_state))


    from .journal import source_identity_dependency


    preconditions = _docs_preconditions(docs, "state", "board", "log")

    preconditions["."] = source_identity_dependency(identity)

    metadata = {

        "operation": "ccc_entry",

        "target": "ship",

        "status": "COMMITTED",

        "source_head": identity.source_head,

        "source_tree_fingerprint": identity.source_tree_fingerprint,

        "project_identity": _identity(root),

        "event_id": f"E-{event}",

    }

    if active_ticket is not None:

        metadata["ticket_id"] = active_ticket

    plan = build_plan(

        "ccc_entry",

        agent,

        _identity(root),

        {

            "operation": "ccc_entry",

            "target": "ship",

            "source_head": identity.source_head,

        },

        preconditions,

        targets,

        {

            "ok": True,

            "code": "CONVERGE_SET",

            "execution_intent": "converge",

            "converge_target": "ship",

            "source_head": identity.source_head,

            "event_id": f"E-{event}",

        },

        op_id=op_id,

        receipt_metadata=metadata,

    )

    if dry_run:

        return _render_plan(plan)

    return apply_plan(root, plan)


@_state_guard

def finalize_converge_intent(

    project_root: Path | str,

    agent: str,

    target: str,

    evidence: str,

    ticket_id: str | None = None,

    dry_run: bool = False,

    evidence_preconditions: dict[str, str] | None = None,

    receipt_metadata: dict | None = None,

    extra_targets: list[TargetPlan] | None = None,

) -> Result:

    """Close one proven converge target through canonical LOG+STATE mutation."""

    root = Path(project_root)

    now, utc = _now(), _utc_iso()

    # ONE frozen snapshot for the whole finalize operation (second-wave P0).

    _docs, state, _board, _tail = _read(root)

    if state.get("execution_intent") != "converge" or state.get("converge_target") != target:

        return _refuse("VALIDATION_FAILED", f"active converge target is not {target!r}")

    if state.get("phase") != "DONE" or state.get("task") not in (None, "", "none"):

        return _refuse(

            "VALIDATION_FAILED",

            "converge finalization requires local Core phase DONE with task none",

        )


    def mutate(text: str, event: int) -> str:

        transitioned = transition_execution_intent(text, "normal")

        # The pre-write state is DONE/none with a normal intent, which the
        # shared router answers as the idle continuation; project that route
        # so a refused continuation is never persisted as a dispatchable
        # command (T-2082).
        next_action = _project_route(

            root,

            {"ok": True, "action": "saipen continue", "reason": "maintain"},

            agent,

            fallback="saipen continue",

            wait=_CONVERGE_CONTINUE_WAIT,

        )

        return patch_state(

            transitioned,

            {

                "phase": "DONE",

                "task": "none",

                "next_action": next_action,

                "blocker": "",

                "last_event": event,

                "updated": utc,

                "agent": agent,

            },

        )


    finalize_metadata = receipt_metadata

    if not finalize_metadata:

        finalize_metadata = {

            "operation": f"finalize_{target}",

            "target": target,

            "status": "COMMITTED",

            "project_identity": _identity(root),

        }

        if ticket_id is not None:

            finalize_metadata["ticket_id"] = ticket_id

    plan = _state_only_plan(

        root,

        f"finalize_{target}",

        agent,

        mutate,

        evidence,

        {"ok": True, "code": "CONVERGE_FINALIZED", "target": target},

        now,

        utc,

        {

            "execution_intent",

            "converge_target",

            "goal_waves",

            "goal_tickets",

            "phase",

            "task",

            "next_action",

            "blocker",

        },

        ticket_id=ticket_id,

        evidence_preconditions=evidence_preconditions,

        receipt_metadata=finalize_metadata,

        extra_targets=extra_targets,

        read_once=(_docs, state, _board, _tail),

    )

    if isinstance(plan, Result):

        return plan

    if dry_run:

        return _render_plan(plan)

    return apply_plan(root, plan)


def _candidate_home_errors(root: Path, state: dict, candidate_home: str) -> list[str]:

    """Closed preconditions for rebinding STATE.saipen_home to a replacement

    SAIPEN install (T-1003 carrier-loss wave).


    Proves BEFORE any write: the candidate is a real directory, its VERSION

    is readable and major-compatible with the project's protocol major, the

    core BOOT layout is present, and the required protocol files exist. No

    disk search, no guessing a home -- the caller names the candidate.

    """

    errors, major = _home_layout_errors(candidate_home)

    if major is not None:

        expected = str(state.get("saipen_version") or 7)

        if major != expected:

            errors.append(

                f"candidate home protocol major {major or 'unreadable'} != "

                f"project saipen_version {expected}; refuse to rebind onto "

                "an incompatible protocol. If the project's declared major is "

                "simply stale -- the home moved generation and the field did "

                "not -- record it first with `saipen recover "

                "--migrate-generation`; a refusal that names no exit strands "

                "the project, because EVERY candidate then fails this same "

                "comparison (T-1352)"

            )

    return errors


def _home_layout_errors(candidate_home: str) -> tuple[list[str], str | None]:

    """Prove a candidate SAIPEN install, WITHOUT judging its generation.


    Returns `(errors, major)`. `major` is None when the layout is so broken

    that no generation could be read from it; otherwise it is the parsed

    major (or `""` when VERSION is present but unreadable), so a caller can

    decide what to do about a generation difference instead of having that

    decision baked in here. `_candidate_home_errors` refuses on a difference;

    `migrate_saipen_generation` is the sanctioned way to record one.

    """

    errors: list[str] = []

    home = Path(candidate_home)

    if not candidate_home or not home.is_dir():

        return [f"candidate home {candidate_home!r} is not a directory"], None

    major: str | None = None

    version_file = home / "VERSION"

    if not version_file.is_file():

        errors.append(f"candidate home {candidate_home!r} has no readable VERSION file")

    else:

        try:

            version_text = version_file.read_text(encoding="utf-8-sig", errors="replace").strip()

        except OSError:

            version_text = ""

        match = re.match(r"v?(\d+)\.", version_text)

        major = match.group(1) if match else ""

    if not ((home / "saipen" / "BOOT.md").is_file() or (home / "BOOT.md").is_file()):

        errors.append(

            f"candidate home {candidate_home!r} has no saipen/BOOT.md (core layout invalid)"

        )

    if not (home / "extensions" / "subs" / "PROTOCOL.md").is_file():

        errors.append(

            f"candidate home {candidate_home!r} lacks "

            "extensions/subs/PROTOCOL.md (required protocol "

            "files)"

        )

    return errors, major


#: Where `normalize_log` preserves the bytes it rewrote.

NORMALIZE_EVIDENCE_ROOT = ".saipen/recovery/log-normalize"


def _normalized_log_lines(log_text: str) -> tuple[list[str], list[str], list[str]]:

    """`(lines, repairs, refusals)` for one active LOG text (T-1356).


    Two bounded repairs, each named, and everything else refuses:


    * a line that parses once a leading ``- `` is restored -- the shape a

      hand-edit or a tool that strips the bullet leaves behind;

    * a line carrying no event id at all -- a free-text note -- which becomes a

      comment, so its bytes survive in place and stop being read as a forged

      event.


    A line that CARRIES an id and still will not parse is not repaired. Its id

    is ledger identity and guessing at the rest would fabricate history, which

    is the one thing a repair for a corrupt ledger must never do.

    """

    from .log import parse_log_line


    lines: list[str] = []

    repairs: list[str] = []

    refusals: list[str] = []

    for lineno, line in enumerate(log_text.splitlines(), 1):

        if not line.strip() or line.lstrip().startswith("#") or parse_log_line(line):

            lines.append(line)

            continue

        bulleted = "- " + line.lstrip()

        if parse_log_line(bulleted):

            lines.append(bulleted)

            repairs.append(f"LOG.md:{lineno} restored the leading bullet")

            continue

        if re.search(r"\[E-\d+\]", line):

            refusals.append(

                f"LOG.md:{lineno} carries an event id and still does not parse; its "

                f"id is ledger identity and the rest cannot be guessed: {line.strip()[:70]!r}"

            )

            lines.append(line)

            continue

        lines.append("# " + line)

        repairs.append(f"LOG.md:{lineno} kept a non-event note as a comment")

    return lines, repairs, refusals


@_state_guard

def normalize_log(project_root: Path | str, agent: str, dry_run: bool = False) -> Result:

    """Make an illegal LOG line legal again, under the writer lock (T-1356).


    Measured live on a bound project: five lines in `.saipen/LOG.md` did not

    match `LOG_RE` -- three had lost their leading ``- `` and two were free-text

    notes -- and from then on `fast_check` put them on every mutation's error

    list, so SAIOPS refused before the journal was ever PREPARED. `saipen

    recover` was admitted and returned a sanctioned plan; applying it failed on

    those same five lines and wrote zero bytes. No canonical verb rewrote a LOG

    line, and a direct edit of `.saipen/LOG.md` is terminally refused by the

    guard, so the ONE sanctioned mutation could never succeed while the LOG was

    malformed. Reads, globs and greps worked; nothing else did, forever.


    This is the exit. It repairs SYNTAX and nothing else: the two shapes above,

    with the original bytes preserved beside the journal as evidence, and a

    refusal that names the line whenever the repair is not provable. A ledger

    defect that is not line syntax -- a duplicate id, an out-of-order event, a

    broken parent edge -- is refused by the ordinary read and stays refused.

    """

    root = Path(project_root)

    now, utc = _now(), _utc_iso()

    read_once = _read(root, observe=("log",))

    docs, state, _board, _tail = read_once

    original = docs["log"].text_norm

    lines, repairs, refusals = _normalized_log_lines(original)

    if refusals:

        return _refuse(

            "CONFLICT",

            "LOG normalization refuses to guess: " + "; ".join(refusals[:4]),

        )

    if not repairs:

        return _refuse(

            "VALIDATION_FAILED",

            "every line in .saipen/LOG.md is already a legal event, a comment or blank",

        )

    normalized = "\n".join(lines).rstrip("\n") + "\n"

    # The repair's own DEC must be allocated above the NORMALIZED tail. A

    # bulletless line is invisible to the parser, so its id does not count

    # toward the pre-repair tail; restoring the bullet brings the id back and a

    # DEC allocated from the old tail collides with it. That refused the repair

    # with `duplicate event id` -- the same deadlock, one line deep.

    docs, state, board, log_tail = read_once

    from .log import parse_log_line as _parse


    revealed = [_parse(line) for line in normalized.splitlines()]

    tail = max([log_tail or 0] + [parsed["event"] for parsed in revealed if parsed])

    read_once = (docs, state, board, tail)

    op_id = "normalize-log-" + uuid4_hex()

    evidence = f"{NORMALIZE_EVIDENCE_ROOT}/{op_id}/LOG.md"

    preserved_bytes = docs["log"].encode(original)

    preserved = TargetPlan(evidence, "generic", preserved_bytes, "", hash_bytes(preserved_bytes))

    task = state.get("task")


    def mutate(text: str, event: int) -> str:

        return patch_state(text, {"last_event": event, "updated": utc, "agent": agent})


    plan = _state_only_plan(

        root,

        "normalize_log",

        agent,

        mutate,

        f"LOG normalized: {len(repairs)} line(s) repaired -- "

        + "; ".join(repairs[:4])

        + f". Original bytes preserved at {evidence}",

        {

            "ok": True,

            "code": "LOG_NORMALIZED",

            "repairs": repairs,

            "evidence_path": evidence,

        },

        now,

        utc,

        {"last_event", "updated", "agent"},

        ticket_id=task if isinstance(task, str) and task.startswith("T-") else None,

        extra_targets=[preserved],

        op_id=op_id,

        read_once=read_once,

        log_text=normalized,

        repair=True,

    )

    if isinstance(plan, Result):

        return plan

    if dry_run:

        return _render_plan(plan)

    return apply_plan(root, plan)


#: Where `quarantine_log_tail` preserves the LOG it cut.

QUARANTINE_EVIDENCE_ROOT = ".saipen/recovery/log-foreign-tail"


@_state_guard

def quarantine_log_tail(project_root: Path | str, agent: str, dry_run: bool = False) -> Result:

    """Cut an un-checkpointed foreign suffix off the active LOG, losslessly.


    The exit for the damage `log.foreign_tail_cut` proves: lines after the

    checkpointed `last_event` that no checkpoint ever bound. It reconstructs

    nothing -- the ledger through `last_event` is kept byte for byte, the

    complete original LOG is preserved beside the journal, and the repair's

    own DEC names the anchor, the cut ids and the evidence digest. Any other

    ledger damage refuses by name and writes nothing.

    """

    root = Path(project_root)

    now, utc = _now(), _utc_iso()

    read_once = _read(root, observe=TYPED_HEAD_QUARANTINE_OBSERVABLE)

    docs, state, _board, _tail = read_once

    cut = docs.get("_foreign_tail")

    if cut is None:

        reason = docs.get("_foreign_tail_refusal") or "no foreign tail was proven"

        return _refuse(

            "VALIDATION_FAILED"

            if reason.startswith("the complete LOG history already passes")

            else "CONFLICT",

            "LOG tail quarantine refuses: " + reason,

        )

    op_id = "quarantine-log-tail-" + uuid4_hex()

    evidence = f"{QUARANTINE_EVIDENCE_ROOT}/{op_id}/LOG.md"

    preserved_bytes = docs["log"].encode(docs["log"].text_norm)

    digest = hashlib.sha256(preserved_bytes).hexdigest()

    preserved = TargetPlan(evidence, "generic", preserved_bytes, "", hash_bytes(preserved_bytes))

    claimed = ", ".join(f"E-{eid}" for eid in cut.claimed_ids[:6]) or "none"

    if len(cut.claimed_ids) > 6:

        claimed += f" (+{len(cut.claimed_ids) - 6})"

    task = state.get("task")

    message = (

        f"LOG foreign tail quarantined: {len(cut.suffix_lines)} line(s) after the "

        f"checkpointed tail at LOG.md:{cut.anchor_line} were never bound by a checkpoint "

        f"(claimed ids {claimed}, all at or below the tail; {cut.non_event_lines} "

        f"non-event line(s)). Original LOG preserved at {evidence} sha256:{digest[:16]}"

    )

    if cut.journal_floor is not None:

        # T-1679: a typed head, cut at the journal floor. Its lines leave the

        # LOG, so the rows they closed are named HERE -- this event is what the

        # reconciliation that follows reads to reopen them. The event carries

        # no ticket tag: STATE.task was typed by the same hand.

        from . import lifecycle_authority as _lifecycle_authority

        from .log import parse_log_line as _parse_cut_line


        cut_events = [

            parsed for parsed in map(_parse_cut_line, cut.suffix_lines) if parsed is not None

        ]

        rows = _lifecycle_authority.typed_rows(

            cut_events, _board, cut.snapshot.events, cut.journal_floor

        )

        message = (

            _lifecycle_authority.quarantine_note(cut.journal_floor, len(cut.suffix_lines), rows)

            + f". Claimed ids {claimed}; {cut.non_event_lines} non-event line(s). "

            f"Original LOG preserved at {evidence} sha256:{digest[:16]}"

        )

        task = None


    def mutate(text: str, event: int) -> str:

        return patch_state(text, {"last_event": event, "updated": utc, "agent": agent})


    plan = _state_only_plan(

        root,

        "quarantine_log_tail",

        agent,

        mutate,

        message,

        {

            "ok": True,

            "code": "LOG_TAIL_QUARANTINED",

            "anchor_line": cut.anchor_line,

            "quarantined_lines": len(cut.suffix_lines),

            "claimed_ids": [f"E-{eid}" for eid in cut.claimed_ids],

            "non_event_lines": cut.non_event_lines,

            "evidence_path": evidence,

            "evidence_sha256": digest,

            "journal_floor": cut.journal_floor,

        },

        now,

        utc,

        {"last_event", "updated", "agent"},

        ticket_id=task if isinstance(task, str) and task.startswith("T-") else None,

        extra_targets=[preserved],

        op_id=op_id,

        read_once=read_once,

        log_text=cut.kept_text,

        repair=True,

    )

    if isinstance(plan, Result):

        return plan

    if dry_run:

        return _render_plan(plan)

    return apply_plan(root, plan)


def _sealed_segment_bindings(root: Path, docs: dict) -> dict[str, str] | None:

    """The plan's `.saipen/logs` tree binding restated as one token per file.


    Every plan binds the sealed history as ONE tree digest, and recovery

    rechecks every read-only dependency before it rolls a partly applied

    operation forward. A seal WRITES into that tree, so its own first target

    would move the digest it was planned against and recovery would refuse to

    finish a seal it had interrupted. Per-file tokens say the same thing about

    every sealed byte that already exists and stay true while the new segment

    lands beside them.


    Returns None when the files read here are not the tree the snapshot was

    validated against: the tokens must describe the history the plan was

    decided on, never a later one.

    """

    from .journal import hash_tree_dependency


    seen: dict[Path, bytes] = {}


    def _read_once(candidate) -> bytes:

        path = Path(candidate)

        if path not in seen:

            seen[path] = path.read_bytes()

        return seen[path]


    if hash_tree_dependency(root / ".saipen" / "logs", read_file=_read_once) != docs.get(

        "_logs_digest"

    ):

        return None

    return {path.relative_to(root).as_posix(): hash_bytes(raw) for path, raw in seen.items()}


@_state_guard

def seal_log(project_root: Path | str, agent: str, dry_run: bool = False) -> Result:

    """Move the active LOG, verbatim, into the next sealed segment (T-1640).


    CORE states a cap for the active LOG and nothing applied it: `.saipen/LOG.md`

    and `.saipen/logs/` are protected canonical namespaces, so the agent the

    validator told to "seal it" was refused by the guard, and no engine verb

    did it instead. The active tail of this repository stood at 6113 lines /

    2 MB against a stated ~300 / ~64 KB, reported on every validator run.


    One journaled operation, three targets, in this order:


      1. the next `.saipen/logs/LOG-NNN.md` -- the active LOG's exact bytes;

      2. `.saipen/LOG.md` -- its own heading and this operation's DEC, whose

         parent is the last sealed event, so the parent chain crosses the

         segment boundary unbroken and the active tail is never eventless;

      3. STATE `last_event`.


    The sealed copy lands FIRST: at no instant does the history exist only as

    staged journal bytes. A crash after it leaves the events in both files,

    and recovery rolls the two remaining targets forward.


    It runs in CLEAN with `## DOING` empty, the moment `phases/clean.md` gives

    it. A seal in the middle of a ticket would take that ticket's own record

    out of the tail a successor reads to resume it. It is ordinary work, not a

    repair: a project that fails the write gate is refused, so sealing cannot

    turn a defect of the active LOG into immutable history.

    """

    from .log import (

        ACTIVE_LOG_MAX_BYTES,

        ACTIVE_LOG_MAX_LINES,

        next_segment_rel,

        parse_log_line,

        seal_due,

        snapshot_contract_errors,

    )


    root = Path(project_root)

    now, utc = _now(), _utc_iso()

    read_once = _read(root)

    docs, state, board, _tail = read_once

    phase = state.get("phase")

    if phase != "CLEAN":

        return _refuse(

            "ILLEGAL_PHASE",

            f"the active LOG is sealed in CLEAN (phases/clean.md step 4); actual phase {phase}",

            phase=phase,

            next_action="saipen transition CLEAN",

        )

    log_doc = docs["log"]

    sealed_bytes = log_doc.bom + log_doc.text.encode(log_doc.encoding)

    lines = log_doc.text_norm.splitlines()

    events = [parsed for parsed in map(parse_log_line, lines) if parsed is not None]

    # "Not due" is answered before every gate below: entering CLEAN reports a

    # refused step, and a project with nothing to seal has no step to refuse.

    if not seal_due(len(lines), len(sealed_bytes)) or not events:

        return _refuse(

            "VALIDATION_FAILED",

            f"the active LOG is {len(lines)} lines / {len(sealed_bytes)} bytes with "

            f"{len(events)} event(s), not past the {ACTIVE_LOG_MAX_LINES} line / "

            f"{ACTIVE_LOG_MAX_BYTES} byte cap; nothing is sealed below it",

            due=False,

            lines=len(lines),

            bytes=len(sealed_bytes),

        )

    doing = [t["id"] for t in board["tickets"].values() if t["section"] == "## DOING"]

    if doing:

        return _refuse(

            "VALIDATION_FAILED",

            f"## DOING holds {', '.join(doing)}; CLEAN is not a ticket-bearing phase and a "

            "seal would take in-flight Work's record out of the active tail",

            phase=phase,

        )

    # Every other operation APPENDS, so a defect of the active LOG is still in

    # the text it proposes and the write gate refuses it there. A seal proposes

    # a LOG those lines have left: the gate would be shown a clean tail, the

    # defect would land in a file nobody may edit, and the post-write verifier

    # would only find it after the bytes moved. So the gate is put to the

    # ledger AS IT STANDS -- the whole of it, which `_read` proves only for a

    # project bound to the running home.

    standing = snapshot_contract_errors(docs["_history"]) + validate_texts(

        docs["state"].text_norm,

        docs["board"].text_norm,

        log_doc.text_norm,

        current_agent=agent,

        sealed_events=docs["_history"],

    )

    if standing:

        return _refuse(

            "VALIDATION_FAILED",

            "the ledger as it stands fails the write gate, and a seal would make that "

            "immutable history: " + "; ".join(standing[:4]),

        )

    if hash_bytes(sealed_bytes) != log_doc.raw_hash:

        return _refuse(

            "VALIDATION_FAILED",

            "the active LOG does not re-encode to the bytes that were read; a seal is a "

            "verbatim move and refuses to write anything else",

        )

    bindings = _sealed_segment_bindings(root, docs)

    if bindings is None:

        return _refuse(

            "STALE_STATE",

            "the sealed history under .saipen/logs changed while the seal was planned",

        )

    segment = next_segment_rel(root)

    if segment in bindings or (root / segment).exists():

        return _refuse("CONFLICT", f"{segment} already exists; a sealed segment is never rewritten")

    heading: list[str] = []

    for line in lines:

        if line.strip() and not line.lstrip().startswith("#"):

            break

        heading.append(line)

    while heading and not heading[-1].strip():

        heading.pop()

    digest = hashlib.sha256(sealed_bytes).hexdigest()

    first, last = events[0]["event"], events[-1]["event"]

    op_id = "seal-log-" + uuid4_hex()


    def mutate(text: str, event: int) -> str:

        return patch_state(text, {"last_event": event, "updated": utc, "agent": agent})


    plan = _state_only_plan(

        root,

        "seal_log",

        agent,

        mutate,

        f"log sealed -- E-{first}..E-{last} ({len(events)} events, {len(lines)} lines, "

        f"{len(sealed_bytes)} bytes) moved verbatim into {segment} sha256:{digest[:16]}; "

        "the active tail continues here",

        {

            "ok": True,

            "code": "LOG_SEALED",

            "segment": segment,

            "sealed_from": f"E-{first}",

            "sealed_to": f"E-{last}",

            "sealed_events": len(events),

            "sealed_lines": len(lines),

            "sealed_bytes": len(sealed_bytes),

            "sealed_sha256": digest,

        },

        now,

        utc,

        {"last_event", "updated", "agent"},

        extra_targets=[TargetPlan(segment, "generic", sealed_bytes, "", hash_bytes(sealed_bytes))],

        op_id=op_id,

        read_once=read_once,

        log_text="\n".join(heading or ["# Log"]),

    )

    if isinstance(plan, Result):

        return plan

    # Two departures from the shared plan shape, both forced by WHERE the extra

    # target lives. Order: the sealed copy must be durable before the active

    # LOG is shortened. Binding: see `_sealed_segment_bindings`.

    preconditions = {k: v for k, v in plan.preconditions.items() if k != ".saipen/logs"}

    preconditions.update(bindings)

    preconditions[segment] = ""

    plan = dataclasses.replace(

        plan,

        targets=(

            *(t for t in plan.targets if t.path == segment),

            *(t for t in plan.targets if t.path != segment),

        ),

        preconditions=preconditions,

    )

    if dry_run:

        return _render_plan(plan)

    return apply_plan(root, plan)


#: How many operation ids one compaction answer lists by name; the counts are whole.

_COMPACTION_ID_SHOWN = 20


def _journal_debt(root: Path) -> dict:

    """What bounded compaction can still act on: terminal or live operations in

    the journal's working directory, queued cleanup markers, and the staged

    bytes both hold. Bounded by those two places, never the settled ledger."""

    from .journal import CLEANUP_QUEUE_DIR, OPS_DIR, SETTLED_DIR


    ops = [p for p in (root / OPS_DIR).iterdir() if p.is_dir()] if (root / OPS_DIR).is_dir() else []

    queue = root / CLEANUP_QUEUE_DIR

    queued = [p.name for p in queue.iterdir() if p.is_file()] if queue.is_dir() else []

    staged = 0

    for entry in [*ops, *((root / SETTLED_DIR / name) for name in queued)]:

        try:

            staged += sum(p.stat().st_size for p in entry.glob("*.staged") if p.is_file())

        except OSError:

            continue

    return {"ops": len(ops), "queued": len(queued), "staged_bytes": staged}


def compact_journal(project_root: Path | str, agent: str, dry_run: bool = False) -> Result:

    """CLEAN step 4: bounded journal compaction, run and reported (T-1667).


    `journal.compact_committed` under the project writer lock: terminal

    operations still in the working directory move to the settled ledger with

    their staged payloads dropped, and queued post-settlement cleanup is

    retried -- after the one sweep per checkout that queues staged bytes older

    than the queue (`journal.enqueue_legacy_staged`). Only COMMITTED/RESOLVED

    operations lose staged bytes; every other status is skipped and keeps all

    of its evidence, and a settled record keeps its tombstone identity,

    status, hashes and time. The answer names what was dropped and what was

    left. Nothing to act on is `due: False`.

    """

    from .journal import LEGACY_SWEEP_MARKER, compact_committed, enqueue_legacy_staged

    from .lock import project_writer_lock


    root = Path(project_root)

    before = _journal_debt(root)

    swept = (root / LEGACY_SWEEP_MARKER).exists()

    if not before["ops"] and not before["queued"] and swept:

        return _refuse(

            "VALIDATION_FAILED",

            "the operation journal holds no unsettled operation and no queued cleanup; "

            "nothing is compacted",

            due=False,

            before=before,

        )

    if dry_run:

        return Result(

            True, "DRY_RUN", data={"due": True, "before": before, "legacy_sweep": not swept}

        )

    try:

        with project_writer_lock(root):

            legacy = enqueue_legacy_staged(root)

            before = _journal_debt(root)

            outcome = compact_committed(root)

            after = _journal_debt(root)

    except PermissionError as exc:

        from .lock import writer_busy_payload


        busy = writer_busy_payload(exc)

        return _refuse(

            "WRITER_BUSY",

            busy["detail"],

            remediation=busy["remediation"],

            **({"holder": busy["holder"]} if "holder" in busy else {}),

        )

    if not outcome.get("ok"):

        return _refuse(

            str(outcome.get("code") or "CORRUPT_JOURNAL"),

            str(outcome.get("detail") or "journal compaction refused"),

            before=before,

        )

    compacted = list(outcome.get("compacted") or [])

    skipped = list(outcome.get("skipped") or [])

    return Result(

        True,

        "JOURNAL_COMPACTED",

        data={

            "due": True,

            "compacted_count": len(compacted),

            "compacted": compacted[:_COMPACTION_ID_SHOWN],

            "skipped_count": len(skipped),

            "skipped": skipped[:_COMPACTION_ID_SHOWN],

            "legacy_queued": legacy[:_COMPACTION_ID_SHOWN],

            "before": before,

            "after": after,

        },

        message=(

            f"compacted {len(compacted)} settled operation(s), dropped "

            f"{before['staged_bytes'] - after['staged_bytes']} staged byte(s); left "

            f"{after['ops']} operation(s) and {after['queued']} queued cleanup(s)"

        ),

    )


@_state_guard

def scrub_board(project_root: Path | str, agent: str, dry_run: bool = False) -> Result:

    """Prune the closed BOARD records nothing pins, keeping their bytes (T-1640).


    The second half of the same defect `seal_log` closes: `phases/clean.md`

    step 1 and the validator's `board-soft-cap` finding both told an agent to

    scrub `## DONE`, the guard refuses an agent's write to the BOARD, and no

    engine verb pruned a record. `board_scrub` owns WHICH records may go; this

    owns the move.


    One journaled plan: the pruned rows land verbatim under

    `SCRUB_EVIDENCE_ROOT` FIRST, then the LOG gains the DEC that names that

    copy and its digest, then the BOARD loses exactly those lines and nothing

    else, then STATE. The receipts the retention rule read are bound as a

    dependency, so a receipt that started naming a pruned record between PLAN

    and APPLY refuses the scrub instead of orphaning itself. The promoted-gate

    ledger is bound the same way (T-2096): a gate that started pinning a row

    during the plan refuses it rather than losing the slice it resolves.

    """

    from .journal import hash_file_dependency, hash_tree_dependency


    root = Path(project_root)

    now, utc = _now(), _utc_iso()

    intake_binding = hash_tree_dependency(root / ".saipen" / "intake")

    gate_binding = hash_file_dependency(root / board_scrub.FUTURE_INDEX)

    docs, state, board, log_tail = _read(root)

    phase = state.get("phase")

    if phase != "CLEAN":

        return _refuse(

            "ILLEGAL_PHASE",

            f"the BOARD is scrubbed in CLEAN (phases/clean.md step 1); actual phase {phase}",

            phase=phase,

            next_action="saipen transition CLEAN",

        )

    if board["errors"]:

        return _refuse(

            "VALIDATION_FAILED", "BOARD parse error(s): " + "; ".join(board["errors"][:3])

        )

    tickets = board["tickets"]

    try:

        scrub_inputs = board_scrub.collect_inputs(root)

    except (OSError, ValueError) as exc:

        return _refuse(

            "VALIDATION_FAILED",

            "the scrub retention inputs cannot be read, so what they pin is unknown: "

            f"{exc}",

        )

    if hash_tree_dependency(root / ".saipen" / "intake") != intake_binding:

        return _refuse("STALE_STATE", "the source intake changed while the scrub was planned")

    if hash_file_dependency(root / board_scrub.FUTURE_INDEX) != gate_binding:

        return _refuse(

            "STALE_STATE", "the future-gate ledger changed while the scrub was planned"

        )

    selection = board_scrub.select(

        tickets,

        docs["_history"].events,

        scrub_inputs.active_receipts,

        scrub_inputs.receipt_works,

        scrub_inputs.gated,

    )

    if not selection.due:

        return _refuse(

            "VALIDATION_FAILED",

            f"{len(selection.pruned)} closed record(s) / {selection.pruned_bytes} bytes are "

            f"prunable, not past the {board_scrub.SCRUB_DUE_BYTES} byte cap; nothing is scrubbed "

            "below it",

            due=False,

            prunable_records=len(selection.pruned),

            prunable_bytes=selection.pruned_bytes,

        )

    doing = [t["id"] for t in tickets.values() if t["section"] == "## DOING"]

    if doing:

        return _refuse(

            "VALIDATION_FAILED",

            f"## DOING holds {', '.join(doing)}; CLEAN is not a ticket-bearing phase",

            phase=phase,

        )

    board_doc = docs["board"]

    if hash_bytes(board_doc.bom + board_doc.text.encode(board_doc.encoding)) != board_doc.raw_hash:

        return _refuse(

            "VALIDATION_FAILED",

            "the BOARD does not re-encode to the bytes that were read; a scrub removes whole "

            "physical lines and refuses to rewrite anything else",

        )

    # Built from the PHYSICAL lines, not from re-rendered records: the new

    # BOARD is the old one minus exactly these lines, byte for byte, and the

    # evidence file is exactly those lines.

    physical = board_doc.text.splitlines(keepends=True)

    drop = {tickets[tid]["line_no"] for tid in selection.pruned}

    pruned_bytes = "".join(physical[n - 1] for n in sorted(drop)).encode(board_doc.encoding)

    new_board_text = "".join(line for n, line in enumerate(physical, 1) if n not in drop)

    new_board_bytes = board_doc.bom + new_board_text.encode(board_doc.encoding)

    new_board_norm = new_board_text.replace("\r\n", "\n").replace("\r", "\n")

    digest = hashlib.sha256(pruned_bytes).hexdigest()

    op_id = "board-scrub-" + uuid4_hex()

    evidence = f"{SCRUB_EVIDENCE_ROOT}/{op_id}/BOARD.md"

    kept_by = selection.kept_by()

    event, line = _event_line(

        docs,

        log_tail,

        "DEC",

        None,

        agent,

        _actor_provenance(

            state,

            agent,

            f"board scrubbed -- {len(selection.pruned)} closed record(s) nothing pins "

            f"({len(pruned_bytes)} bytes) moved verbatim into {evidence} sha256:{digest[:16]}; "

            f"{len(selection.kept)} closed record(s) stay ("

            + (", ".join(f"{guard} {count}" for guard, count in kept_by.items()) or "none")

            + ")",

        ),

        now,

        op_id,

    )

    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"

    new_state = patch_state(

        docs["state"].text_norm,

        {

            "last_event": event,

            "updated": utc,

            "agent": _seat_agent(state, board_doc.text_norm, agent),

        },

    )

    errors = validate_texts(

        new_state,

        new_board_norm,

        new_log,

        current_agent=agent,

        sealed_events=docs["_history"],

    )

    if errors:

        return _refuse(

            "VALIDATION_FAILED",

            "proposed BOARD scrub fails fast validation: " + "; ".join(errors[:5]),

        )

    preconditions = _docs_preconditions(docs, "state", "board", "log")

    preconditions[".saipen/intake"] = intake_binding

    preconditions[board_scrub.FUTURE_INDEX] = gate_binding

    preconditions[evidence] = ""

    plan = build_plan(

        "scrub_board",

        agent,

        _identity(root),

        {"operation": "scrub_board", "agent": agent},

        preconditions,

        [

            TargetPlan(evidence, "generic", pruned_bytes, "", hash_bytes(pruned_bytes)),

            *_log_targets(docs, new_log),

            TargetPlan(

                ".saipen/BOARD.md",

                "board",

                new_board_bytes,

                board_doc.raw_hash,

                hash_bytes(new_board_bytes),

            ),

            _target(docs["state"], ".saipen/STATE.md", "state", new_state),

        ],

        {

            "ok": True,

            "code": "BOARD_SCRUBBED",

            "event_id": f"E-{event}",

            "pruned": list(selection.pruned),

            "pruned_records": len(selection.pruned),

            "pruned_bytes": len(pruned_bytes),

            "kept_closed": len(selection.kept),

            "kept_by": kept_by,

            "board_bytes_before": len(new_board_bytes) + len(pruned_bytes),

            "board_bytes_after": len(new_board_bytes),

            "evidence_path": evidence,

            "evidence_sha256": digest,

        },

        op_id=op_id,

    )

    if dry_run:

        return _render_plan(plan)

    return apply_plan(root, plan)


@_state_guard

def migrate_saipen_generation(

    project_root: Path | str, agent: str, dry_run: bool = False

) -> Result:

    """Record that this project's state belongs to its home's generation.


    T-1352. `saipen_version` is the protocol MAJOR the state was written

    against, and nothing in the engine could ever move it. That was survivable

    while it only produced a validator warning, and it is not a warning: a

    project whose declared major has fallen behind every home that exists can

    never rebind, because `_candidate_home_errors` refuses every candidate on

    that same comparison, and the only escape left is editing a protected

    canonical file by hand -- which the guard correctly forbids. A guard whose

    refusal has no exit is a dead end, so this is the exit.


    It RECORDS, it does not upgrade: no state is rewritten into another

    generation's shape, because the engine has been applying the home's rules

    to this state all along (that is exactly what the warning says). What

    changes is one field and the LOG line that says which generation it left

    and which it joined. The home is PROVEN first -- readable VERSION, core

    BOOT layout, required protocol files -- so the recorded major is never a

    guess, and an equal major refuses rather than writing a no-op.

    """

    root = Path(project_root)

    now, utc = _now(), _utc_iso()

    # Same allowance as `rebind_saipen_home`: the pointer this reads may be

    # exactly what is stale, and proving the home is this operation's job.

    # T-147: `observe=("state",)` for the same reason. A project whose STYLE.md

    # marker moved fails the style_contract check on EVERY read, so the exit

    # that exists to re-record the generation could not read the state whose

    # generation had fallen behind. Observing is not authority -- the proposal

    # is still proved against the same strict validator below (`repair=True`),

    # so a state the exit cannot actually repair is still refused.

    _docs, state, _board, _tail = _read(

        root, allow_dead_home=True, observe=("state",)

    )

    home = str(state.get("saipen_home") or "").strip()

    if not home:

        return _refuse(

            "HOME_REQUIRED",

            "STATE.saipen_home is unset, so there is no proven generation to record",

            next_action="saipen rebind-home --auto",

        )

    errors, major = _home_layout_errors(home)

    if errors or not major:

        return _refuse(

            "HOME_REQUIRED",

            "cannot read a generation from the bound home: "

            + ("; ".join(errors[:4]) if errors else f"VERSION in {home!r} is unreadable"),

            next_action="saipen rebind-home --auto",

        )

    declared = str(state.get("saipen_version") or 7)

    if major == declared:

        return _refuse(

            "VALIDATION_FAILED",

            f"STATE.saipen_version is already {declared} and the bound home is at "

            f"major {major}; nothing to record",

        )

    task = state.get("task")


    # T-147: recording a generation means recording the WHOLE generation.

    # `saipen_version` is only one axis of that identity -- the home's STYLE.md

    # marker is the other, and every strict reader checks it. Writing the

    # version alone left the marker stale, so the exit returned

    # GENERATION_RECORDED and the project was exactly as stuck as before,

    # only with a different refusal message. Only the RUNNING home may forge

    # the contract: a foreign home is judged against its own generation, and

    # inventing a value for it would be a guess dressed as a fact.

    from .state import running_home


    identity: dict[str, object] = {"saipen_version": int(major)}

    if Path(home).resolve() == running_home():

        style = running_style_token()

        if style:

            identity["style_contract"] = style

    identity.update(_schema_upgrade_owned(state))


    def mutate(text: str, event: int) -> str:

        return patch_state(

            text,

            {

                **identity,

                "last_event": event,

                "updated": utc,

                "agent": agent,

            },

        )


    plan = _state_only_plan(

        root,

        "migrate_generation",

        agent,

        mutate,

        f"saipen_version recorded {declared} -> {major} from the proven home {home}",

        {

            "ok": True,

            "code": "GENERATION_RECORDED",

            "saipen_version": int(major),

            "style_contract": str(identity.get("style_contract") or ""),

            "previous_saipen_version": int(declared) if declared.isdigit() else declared,

            "saipen_home": home,

        },

        now,

        utc,

        {"saipen_version", "style_contract", "schema_version", "last_event", "updated", "agent"},

        ticket_id=task if task not in (None, "", "none") else None,

        allow_dead_home=True,

        read_once=(_docs, state, _board, _tail),

        # T-147: the drifted style_contract IS this operation's subject, and the

        # write gate refuses before `mutate` ever runs -- so the exit could not

        # repair the one thing it exists to repair. A repair walks in on damage

        # by definition; what it inherits is exempted here and still judged by

        # every other reader.

        repair=True,

    )

    if isinstance(plan, Result):

        return plan

    if dry_run:

        return _render_plan(plan)

    return apply_plan(root, plan)


def _commit_rebound_home(

    root: Path,

    agent: str,

    resolved_home: str,

    read_once: tuple[dict, dict, dict, dict],

    *,

    code: str,

    detail: str,

    extra: dict | None = None,

    dry_run: bool = False,

) -> Result:

    """Journal ONE STATE-only home-pointer update (the rebind body).


    Shared by the explicit `rebind_saipen_home` and the automatic

    `rebind_home_auto`: both write exactly `saipen_home`, `last_event`,

    `updated` and `agent`, both preserve phase/task/BOARD, and both carry the

    same LOG evidence shape. Only the result code and detail differ, so a

    consumer can tell an operator-directed rebind from an automatic

    convergence without guessing.

    """

    _docs, state, _board, _tail = read_once

    # SRC-274:R004: a rebind is a VERDICT, not a guess that happened to work.
    # Falsely-accepted failovers of the wrong engine are the defect this
    # exists for, so the six facts are proved HERE -- the one choke point
    # every rebind body writes through. A refusal leaves the verdict intact in
    # the answer, which is the read-only diagnosis the same clause keeps
    # available.
    from . import runtime_home

    home_view = runtime_home.verdict(root, resolved_home, state=state, actor=agent)
    home_problem = runtime_home.problem(home_view)
    if home_problem is not None:
        # Refuse BEFORE a plan exists: a refused rebind journals no operation
        # and leaves no recovery half-done, so the same answer doubles as the
        # read-only diagnosis the clause keeps available.
        return _refuse(
            runtime_home.CODE_REFUSED,
            f"the runtime-home verdict refused this rebind: {home_problem} "
            f"({runtime_home.summary(home_view)})",
            runtime_home_verdict=home_view,
        )

    now, utc = _now(), _utc_iso()

    task = state.get("task")


    def mutate(text: str, event: int) -> str:

        return patch_state(

            text,

            {

                "saipen_home": resolved_home,

                "last_event": event,

                "updated": utc,

                "agent": agent,

            },

        )


    payload: dict = {"ok": True, "code": code, "saipen_home": resolved_home}

    if extra:

        payload.update(extra)

    # The verdict rides on every rebind answer, accepted or refused: a reader
    # can see WHICH six facts were proved without asking a second command.
    payload["runtime_home_verdict"] = home_view

    plan = _state_only_plan(

        root,

        "rebind_home",

        agent,

        mutate,

        detail,

        payload,

        now,

        utc,

        {"saipen_home", "last_event", "updated", "agent"},

        ticket_id=task if task not in (None, "", "none") else None,

        allow_dead_home=True,

        read_once=read_once,

    )

    if isinstance(plan, Result):

        return plan

    if dry_run:

        return _render_plan(plan)

    return apply_plan(root, plan)


def rebind_home_auto(

    project_root: Path | str,

    agent: str,

    dry_run: bool = False,

    *,

    engine_root: Path | str | None = None,

) -> Result:

    """Converge a DEAD or DIVERGENT persisted home onto a proven canonical runtime."""

    from . import host_bootstrap

    from .state import (

        CODE_HOME_INACCESSIBLE,

        home_refusal,

    )


    root = Path(project_root)

    read_once = _read(root, allow_dead_home=True)

    _docs, state, _board, _tail = read_once


    current_home = str(state.get("saipen_home") or "").strip()

    refused = home_refusal(state.get("saipen_home"))

    current_problem = refused[1] if refused else None

    if refused is not None and refused[0] == CODE_HOME_INACCESSIBLE:

        # Unreadable is not dead: adopting the engine that happens to be

        # running would move the project onto whatever copy this account

        # holds, for every account (T-1647).

        return _refuse(CODE_HOME_INACCESSIBLE, current_problem)

    try:

        current_posix = Path(current_home).expanduser().resolve().as_posix()

    except Exception:

        current_posix = current_home


    from .install_identity import diagnose_install_mismatch


    diag = diagnose_install_mismatch(state.get("saipen_home"), running_home_path=engine_root)


    if current_home and current_problem is None and not diag["is_blocking"]:

        return Result(

            ok=True,

            code="HOME_ALREADY_BOUND",

            data={

                "saipen_home": current_home,

                "changed": False,

                "detail": (

                    "STATE.saipen_home already resolves to a usable SAIPEN "

                    "install on this host; no convergence was needed"

                ),

            },

        )

    # T-2292 / SAIHANDOFF IX Wave A: `--auto` recovers DEAD, unreadable and
    # stale-generation homes. A USABLE home whose bytes merely diverge from
    # the executing engine is none of those: converging it silently is the
    # measured E-25434 / E-25437 / E-25523 oscillation, where two legitimate
    # installs of one release (the dev source with pending deltas and its
    # installed projection) flip the binding on every alternate invocation.
    # Only a strictly NEWER running generation upgrades a usable binding
    # automatically; anything else needs the operator's explicit
    # `saipen rebind-home <candidate-home-path>`.

    from .install_identity import generation_upgrade

    from .state import HOME_USABLE, persisted_home_access

    if current_home and diag.get("status") == "DIVERGENT":
        home_access, _home_reason = persisted_home_access(current_home)
        if home_access == HOME_USABLE and not generation_upgrade(diag):
            return _refuse(
                "HOME_STABLE",
                f"STATE.saipen_home {current_home!r} is usable and the running "
                "engine is the same or an older generation: a healthy binding "
                "is not converged by --auto (the E-25434/E-25437/E-25523 "
                "oscillation); run saipen through the install STATE names, or "
                "name the replacement explicitly with "
                "saipen rebind-home <candidate-home-path>",
                next_action="saipen rebind-home <candidate-home-path>",
            )

    tried: list[dict] = []

    for candidate in host_bootstrap.replacement_candidates(root, engine_root=engine_root):

        raw = str(candidate.get("path") or "")

        try:

            resolved = Path(raw).expanduser().resolve().as_posix()

        except Exception:  # pragma: no cover - defensive: unrepresentable path

            resolved = raw

        record = {"source": candidate.get("source"), "path": resolved, "ok": False}

        if not raw or resolved == current_posix:

            record["why"] = "candidate is the persisted pointer itself"

            tried.append(record)

            continue

        errors = _candidate_home_errors(root, state, resolved)

        if errors:

            record["why"] = "; ".join(errors[:2])

            tried.append(record)

            continue

        # SRC-274:R004: layout is necessary, not sufficient. Convergence means
        # "onto a PROVEN canonical runtime", so a candidate the verdict refuses
        # is not an abort -- it is simply not canonical, and the next one is
        # tried. The verdict travels on the record either way, so a refusal
        # that names every candidate still says WHICH fact each one failed.
        from . import runtime_home

        candidate_view = runtime_home.verdict(
            root, resolved, state=state, actor=agent, require_identity_match=True,
            running_home_path=engine_root,
        )

        candidate_problem = runtime_home.problem(candidate_view)

        if candidate_problem is not None:

            record["why"] = candidate_problem

            record["runtime_home_verdict"] = candidate_view

            tried.append(record)

            continue

        record["ok"] = True

        record["runtime_home_verdict"] = candidate_view

        tried.append(record)

        return _commit_rebound_home(

            root,

            agent,

            resolved,

            read_once,

            code="HOST_BINDING_CONVERGED",

            detail=(

                f"saipen_home automatically converged to the proven canonical "

                f"runtime {resolved} (source: {candidate.get('source')}); "

                f"previous pointer: {current_home or 'unset'}"

            ),

            extra={

                "auto": True,

                "previous_home": current_home or None,

                "runtime_source": candidate.get("source"),

                "candidates": tried,

            },

            dry_run=dry_run,

        )


    return _refuse(

        "HOME_REQUIRED",

        "no proven canonical replacement is reachable for the dead "

        f"STATE.saipen_home {current_home or '(unset)'!r}; attempted: "

        + "; ".join(f"{row.get('source')}={row.get('why')}" for row in tried)[:400],

        next_action="saipen rebind-home <candidate-home-path>",

    )


def rebind_saipen_home(

    project_root: Path | str, agent: str, candidate_home: str, dry_run: bool = False

) -> Result:

    """Rebind STATE.saipen_home to a VERIFIED replacement SAIPEN install.


    This is the ONE explicit recovery path for a dead bootloader pointer

    (T-1003 carrier-loss wave): the caller names a candidate home, this

    operation proves it (readable VERSION, compatible major, BOOT layout,

    required protocol files), then journals ONE narrowly-owned STATE pointer

    update -- phase/task/board untouched -- with truthful LOG evidence. The

    version guard resumes normally afterwards; sub sync/adopt then handle

    role copies against the new home.

    """

    root = Path(project_root)

    try:

        resolved_home = Path(candidate_home).expanduser().resolve().as_posix()

    except Exception:

        resolved_home = candidate_home

    # The ONE reader allowed to load a checkpoint whose persisted pointer is

    # already dead (P0#3): repairing exactly that pointer is this operation's

    # purpose, and the replacement is proved by `_candidate_home_errors` below.

    # ONE frozen snapshot for the whole rebind operation (second-wave P0).

    read_once = _read(root, allow_dead_home=True)

    _docs, state, _board, _tail = read_once

    from .state import CODE_HOME_INACCESSIBLE, HOME_INACCESSIBLE, persisted_home_access


    access, access_reason = persisted_home_access(state.get("saipen_home"))

    if access == HOME_INACCESSIBLE:

        return _refuse(CODE_HOME_INACCESSIBLE, str(access_reason))

    errors = _candidate_home_errors(root, state, resolved_home)

    if errors:

        return _refuse(

            "HOME_REQUIRED",

            "cannot rebind onto the candidate home: " + "; ".join(errors[:4]),

            next_action="name a valid SAIPEN install path",

        )

    if state.get("saipen_home") == resolved_home:

        return _refuse(

            "VALIDATION_FAILED",

            f"STATE.saipen_home already points at {resolved_home!r}; nothing to rebind",

        )

    return _commit_rebound_home(

        root,

        agent,

        resolved_home,

        read_once,

        code="HOME_REBOUND",

        detail=f"saipen_home rebound to {resolved_home}",

        dry_run=dry_run,

    )


@_state_guard

def handover_agent(

    project_root: Path | str,

    new_agent: str,

    dry_run: bool = False,

    allow_dead_home: bool = False,

    explicit: bool = False,

    now: datetime.datetime | None = None,

    reason: str | None = None,

) -> Result:

    """The ONE explicit agent-handover operation (T-1006).


    CORE.md section 1.4 and BOOT.md: the seat is inherited from STATE.agent,

    and it changes only for a genuinely different actor -- and when it does,

    the agent MUST log a DEC naming the old value and the new one so the

    graph shows a handover rather than an unexplained stranger. This operation

    journals exactly that single DEC plus the STATE.agent owned-field patch

    (LOG first, STATE last), so an explicit `--agent <id>` override can never

    overwrite STATE.agent silently before the handover is recorded.


    Second-wave W2-002: a handover is only ever SAFE when STATE.agent stays

    bound to the live active BOARD claim. If a ## DOING ticket is actively

    claimed, the handover transfers that exact claim to the new seat in the

    SAME LOG->BOARD->STATE transaction (refreshed claim_time + explicit

    handover DEC). A FOREIGN_LIVE or INVALID active claim cannot be silently

    stolen or stranded, so the handover REFUSES (zero writes, byte-identical

    to the pre-command checkpoint) and requires the active ticket to be

    checkpointed/demoted/repaired first. Fail closed: STATE.agent must never

    diverge from the only live active claim.


    A no-op refusal (VALIDATION_FAILED) is returned when the requested agent

    already IS the persisted seat -- nothing to record, no write. `dry_run`

    renders the same plan with ZERO writes.


    `now` pins the ONE frozen operation instant (deterministic evaluation, CORE

    -001 REVIEW repair): the claim classification, the transferred claim_time

    and the LOG event timestamp are all derived from it. Unset means the

    wall clock is read exactly ONCE here -- never again inside the decision.

    """

    root = Path(project_root)

    clock = _operation_clock(now)

    now, utc = clock.now, clock.utc

    # ONE frozen snapshot for the whole handover (second-wave P0 discipline).

    docs, state, board, log_tail = _read(root, allow_dead_home=allow_dead_home)

    old = state.get("agent")

    if old == new_agent:

        # A handover to the CURRENT seat is a no-op, not a write: refuse with

        # the closed OPS.md validation code rather than inventing a new one.

        return _refuse(

            "VALIDATION_FAILED",

            f"agent is already {new_agent!r}; nothing to hand over",

            agent=new_agent,

        )

    old_label = old or "(none)"

    op_id = "handover-" + uuid4_hex()


    # --- W2-002: active-claim awareness -----------------------------------

    # Find the live active DOING claim (if any) and decide transfer vs refuse.

    board_text = docs["board"].text_norm

    tickets = board["tickets"]

    active_id = state.get("task")

    if not active_id or active_id == "none":

        # Fall back to a lone DOING ticket when STATE.task is not set.

        doing = [t["id"] for t in tickets.values() if t["section"] == "## DOING"]

        active_id = doing[0] if doing else None

    active_ticket = tickets.get(active_id) if active_id else None

    new_board_text = board_text

    claim_transferred = None

    if active_ticket is not None and active_ticket.get("section") == "## DOING":

        # CORE-001 CONTROL D: classify through the ONE shared ownership

        # authority relative to the INCOMING seat, which is the identity

        # actually requesting the transfer. Judging against the OUTGOING seat

        # made every live claim read SELF, so a bare `--agent <other>` silently

        # took over another agent's live claim -- the takeover this refusal

        # exists to stop. An operator-authorized transfer says so with

        # `explicit=True` (CONTROL C). The classification and the claim_time

        # written below come from ONE frozen operation instant: a second live

        # clock read here is what let a fixed fixture change verdict between

        # two runs of identical committed code (SRC-026 REVIEW repair).

        own = ownership.classify_active_ownership(state, tickets, new_agent, now=clock.instant)

        cs = own.status

        if cs == ownership.FOREIGN_LIVE and explicit:

            cs = ownership.SELF

        if cs in (ownership.SELF, ownership.UNCLAIMED, ownership.FOREIGN_STALE):

            # The outgoing seat owns the live active ticket (or it is unclaimed /

            # lapsed) -- transfer the EXACT claim to the new seat atomically so

            # STATE.agent and the only live active claim never diverge.

            new_board_text = _claim_fields_in_place(

                board_text,

                active_id,

                {"owner": new_agent, "claim_time": utc},

                session_binding=host_session_binding(root),

            )

            claim_transferred = active_id

        elif cs == ownership.FOREIGN_LIVE:

            return _refuse(

                "ACTIVE_CLAIM_FOREIGN",

                f"active {active_id} is live-claimed by another agent "

                f"({active_ticket['fields'].get('owner', '')!r}); checkpoint/"

                f"demote it before handing the seat over",

                ticket=active_id,

            )

        else:  # INVALID: half owner/claim_time pair or non-UTC stamp

            return _refuse(

                "VALIDATION_FAILED",

                f"active {active_id} carries an INVALID claim (half "

                f"owner/claim_time pair or non-UTC stamp); repair before "

                f"handing the seat over",

                ticket=active_id,

            )


    # --- LOG: handover DEC (names old -> new, records any claim transfer) ---

    pivot_msg = f"agent handover {old_label} -> {new_agent}"

    if claim_transferred:

        pivot_msg += f" (active {claim_transferred} claim transferred)"

    if reason:

        pivot_msg += f" -- {reason}"

    pivot_event, pivot_line = _event_line(

        docs, log_tail, "DEC", claim_transferred, new_agent, pivot_msg, now, op_id

    )

    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + pivot_line + "\n"


    # --- STATE: seat change ONLY (no phase/task/next_action touch) ---------

    new_state = patch_state(

        docs["state"].text_norm,

        {

            "agent": new_agent,

            "last_event": pivot_event,

            "updated": utc,

        },

    )


    # Validate against the NEW board text so the claim transfer is checked,

    # not the stale pre-handover board (a pre-write would otherwise flag a

    # spurious binding-mismatch and refuse a valid handover).

    errors = validate_texts(

        new_state, new_board_text, new_log, current_agent=new_agent, sealed_events=docs["_history"]

    )

    if errors:

        return _refuse(

            "VALIDATION_FAILED",

            "proposed handover fails fast validation: " + "; ".join(errors[:5]),

        )


    targets = [

        *_log_targets(docs, new_log),

        _target(docs["state"], ".saipen/STATE.md", "state", new_state),

    ]

    if claim_transferred:

        targets.append(_target(docs["board"], ".saipen/BOARD.md", "board", new_board_text))

    plan = build_plan(

        "handover",

        new_agent,

        _identity(root),

        {

            "operation": "handover",

            "agent": new_agent,

            "previous_agent": old_label,

            "claim_transferred": claim_transferred,

        },

        _docs_preconditions(docs, "state", "board", "log"),

        targets,

        {

            "ok": True,

            "code": "HANDOVERED",

            "agent": new_agent,

            "previous_agent": old_label,

            "claim_transferred": claim_transferred,

            "event_id": f"E-{pivot_event}",

        },

        op_id=op_id,

    )

    if isinstance(plan, Result):

        return plan

    if dry_run:

        return _render_plan(plan)

    return apply_plan(root, plan)


_SEAT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}")


@_state_guard

def handoff_claim(

    project_root: Path | str,

    actor: str,

    ticket_id: str,

    to_agent: str,

    *,

    actor_source: str = "explicit",

    authority: str | None = None,

    dry_run: bool = False,

) -> Result:

    """`saipen handoff T-### --to AGENT`: move a LIVE claim on purpose (T-1487).


    A plain `claim` never takes a live foreign claim, and that stays. This is

    the deliberate case the lease wait cannot tell apart from a vanished

    owner: the owner hands its own Work on, or the operator switches agents.

    Authority is the owner itself -- under a DECLARED identity (`--agent` or

    the launcher's `SAIPEN_AGENT`), never one inherited from STATE.agent,

    which is exactly how SAIMAIL T-108 was mislabelled -- or an ACTIVE

    operator receipt granting this exact ticket to this exact agent. The

    move itself is `handover_agent(explicit=True)`: same ticket, same phase,

    one LOG->BOARD->STATE transaction whose DEC names the authority.

    """

    from . import handoff as _handoff


    root = Path(project_root)

    ticket_id = str(ticket_id or "").strip().upper()

    to_agent = str(to_agent or "").strip()

    route = f"saipen handoff {ticket_id or '<T-###>'} --to {to_agent or '<agent>'}"

    if not re.fullmatch(r"T-\d+", ticket_id):

        return _refuse(

            "VALIDATION_FAILED",

            f"handoff needs the active ticket as T-###, got {ticket_id!r}",

            canonical_next_command="saipen handoff <T-###> --to <agent>",

        )

    if not _SEAT_ID_RE.fullmatch(to_agent):

        return _refuse(

            "VALIDATION_FAILED",

            "handoff needs --to <agent>: the receiving seat id",

            canonical_next_command=f"saipen handoff {ticket_id} --to <agent>",

        )

    _docs, state, board, _log_tail = _read(root)

    ticket = board["tickets"].get(ticket_id)

    if ticket is None:

        return _refuse("TICKET_NOT_FOUND", f"{ticket_id} is not on the board", ticket=ticket_id)

    if ticket.get("section") != "## DOING" or state.get("task") != ticket_id:

        return _refuse(

            "TICKET_NOT_WORKABLE",

            f"{ticket_id} is not the active DOING Work; a handoff moves the live claim "

            "of the active ticket only",

            ticket=ticket_id,

        )

    owner = str(ticket["fields"].get("owner") or "").strip()

    if owner == to_agent:

        return _refuse(

            "VALIDATION_FAILED",

            f"{ticket_id} is already claimed by {to_agent!r}; nothing to hand off",

            ticket=ticket_id,

        )

    declared = actor_source in ("explicit", "launcher")

    if authority:

        authority = authority.strip().upper()

        problem = _handoff.authority_error(root, authority, ticket=ticket_id, agent=to_agent)

        if problem:

            return _refuse(

                "HANDOFF_AUTHORITY_REQUIRED",

                problem,

                ticket=ticket_id,

                canonical_next_command=f"{route} --authority <SRC-###>",

            )

        basis = f"operator authority {authority}"

    elif owner and actor == owner and declared:

        basis = f"voluntary, by its owner {owner}"

    else:

        who = f"{actor!r} (inherited from STATE.agent)" if not declared else repr(actor)

        return _refuse(

            "HANDOFF_AUTHORITY_REQUIRED",

            f"{ticket_id} is claimed by {owner or 'nobody'!r}; the caller is {who}. Only "

            f"the owner under a declared identity, or an ACTIVE operator receipt that "

            f"grants `{ticket_id} -> {to_agent}`, can hand it on -- " + _handoff.grammar_hint(),

            ticket=ticket_id,

            canonical_next_command=f"{route} --authority <SRC-###>",

        )

    return handover_agent(

        root,

        to_agent,

        dry_run=dry_run,

        explicit=True,

        reason=f"handoff of {ticket_id}, {basis}",

    )


@_state_guard

def reauthorize_valve(

    project_root: Path | str, agent: str, dry_run: bool = False,

    *, operator_authority_source: str | None = None,

) -> Result:

    """Conditional safety-valve reauthorization: reset BOTH counters to 0 only

    when a counter has tripped its cap. Never grants a fresh budget on a run

    that did not trip the valve."""

    root = Path(project_root)

    now, utc = _now(), _utc_iso()

    # ONE frozen snapshot for the whole valve operation (second-wave P0).

    _docs, state, _board, _log_tail = _read(root)

    waves = state.get("goal_waves") or 0

    tickets = state.get("goal_tickets") or 0

    if not budget_exhausted(state, root):

        return _refuse(

            "VALIDATION_FAILED",

            "valve has not tripped; no fresh budget is owed",

            goal_waves=waves,

            goal_tickets=tickets,

        )


    from . import goal_authority

    from .state import binding_brake, parse_wait


    brake = binding_brake(state, root=root)

    other_brake = bool(brake and not (

        brake[0] == "wait" and parse_wait(state.get("next_action")) == "safety valve"

    ))

    authority = goal_authority.reset_authority(root, state, operator_authority_source)

    if authority["mode"] == "checkpoint" and other_brake:

        return _refuse("RECONCILE_REAUTH_REQUIRED", "binding brake remains: " + brake[1])

    if authority["mode"] == "wait":

        wait = (f"WAIT: safety valve reached ({waves} waves / {tickets} tickets) "

                "-- run 'cc' to continue")

        return _refuse(

            "RECONCILE_REAUTH_REQUIRED", authority["detail"] + "; " + wait,

            next_action=wait, operator_action_due=True,

            **{

                key: authority[key]

                for key in (

                    "operator_action",

                    "required_ingress",

                    "canonical_next_command",

                    "host_capability",

                )

                if key in authority

            },

        )


    checkpoint_review = None

    if authority["mode"] == "checkpoint":

        from .reconcile import _derived_goal_counters

        from .state import goal_valve_wait_is_proven


        counts = _derived_goal_counters(_docs["_history"].events)

        if not goal_valve_wait_is_proven(state, counts, root=root):

            return _refuse(

                "VALIDATION_FAILED",

                "checkpoint budget WAIT is not proved by canonical counter history",

            )

        guard = _active_claim_refusal(state, _docs["board"].text_norm, agent)

        if guard is not None:

            return guard

        checkpoint_review = {

            "authority_source": authority["source"],

            "based_on_event": state["last_event"],

            "task": state.get("task"), "phase": state.get("phase"),

            "old_counters": counts,

            "new_counters": {"goal_waves": 0, "goal_tickets": 0},

            "binding_brakes": "passed", "ownership": "passed",

            "counter_history": "verified", "authority": "verified",

        }


    def mutate(text: str, event: int) -> str:

        # The persisted safety-valve WAIT describes the pre-reset

        # authorization state. Keeping it after reauthorization would make

        # route_next bind the stale brake and deadlock the command that just

        # cleared the valve -- but replacing it with a LITERAL "saipen

        # continue" discards a valid pick just as surely (CORE-003): a live

        # DOING ticket and an active audit layer each own the next action, and

        # writing a generic carrier made the audit-route check red, so a legal

        # cc left the repository red. The shared router owns this answer.

        cleared = patch_state(

            text,

            {

                "goal_waves": 0,

                "goal_tickets": 0,

                **({

                    "continuation_authority": "operator_required",

                    "authority_source": f"E-{event}",

                    "authority_until": "budget", "safety_valve_mode": "hard_wait",

                } if authority["mode"] == "reauthorize" else {}),

                "next_action": state.get("next_action") if other_brake else "saipen continue",

                "last_event": event,

                "updated": utc,

                "agent": agent,

            },

        )

        from .router import audit_inbox_projection as _audit_projection

        from .router import route_next as _route_next


        # The audit projection is the caller's job (route_next stays pure and

        # never touches the filesystem); SOURCE-AUDIT-INBOX-01 ranks a fresh

        # audit AFTER active continuation and BEFORE the ordinary board pick,

        # which is exactly the ordering the valve resume has to preserve.

        _routed = _route_next(

            cleared,

            _docs["board"].text_norm,

            current_agent=agent,

            audit_inbox=_audit_projection(root),

        )

        if _routed.get("ok") and _routed.get("action"):

            cleared = patch_state(cleared, {"next_action": _routed["action"]})

        return cleared


    plan = _state_only_plan(

        root,

        "valve",

        agent,

        mutate,

        (f"goal checkpoint -- goal_waves {waves}->0, goal_tickets {tickets}->0; "

         f"authority_source {authority['source']}; safety review: binding brakes preserved"

         if authority["mode"] == "checkpoint" else

         f"goal reauthorized -- goal_waves {waves}->0, goal_tickets {tickets}->0; "

         f"authority_source {authority['source']}"),

        {"ok": True, "code": "VALVE_REAUTHORIZED"},

        now,

        utc,

        {"goal_waves", "goal_tickets", "next_action"},

        read_once=(_docs, state, _board, _log_tail),

        receipt_metadata=({"goal_checkpoint": checkpoint_review} if checkpoint_review else None),

    )

    if isinstance(plan, Result):

        return plan

    if dry_run:

        return _render_plan(plan)

    return apply_plan(root, plan)


@_state_guard

def stop_checkpoint(

    project_root: Path | str, agent: str, reason: str = "", dry_run: bool = False

) -> Result:

    """The brake: checkpoint the exact current execution with a resumable

    next_action. Never resets phase; never changes intent or counters. The

    human digest is a PLAN TARGET (NITRO dogfood II): it commits inside the

    same journaled transaction as LOG/STATE, so a stop can never report

    STOPPED with a missing/stale digest."""

    root = Path(project_root)

    now, utc = _now(), _utc_iso()

    docs, state, board, log_tail = _read(root)

    task = state.get("task")

    phase = state.get("phase")

    # CORE-002: the brake uses the same active-claim authority rules as every

    # other transition/checkpoint. A live FOREIGN BOARD owner must not be

    # split from STATE.agent by a stop that claims to checkpoint this session

    # -- refuse zero writes and let adoption happen explicitly.

    guard = _active_claim_refusal(state, docs["board"].text_norm, agent)

    if guard is not None:

        return guard

    # Preserve an already-legal hard WAIT byte-for-byte (hostile-regression,

    # P1#2): `saipen stop` must never erase a legitimate WAIT (safety valve,

    # user brake, markhunt brake, ...) -- only synthesize a resumable action

    # when no legal WAIT is currently set. When no legal WAIT exists and the

    # goal safety valve is tripped, the resumable action IS the valve's WAIT

    # (MAINTENANCE Р вЂ™Р’В§ 2.4): a routine continuation must never disguise an

    # exhausted goal loop. Counters and intent stay untouched.

    _current_na = state.get("next_action")

    if is_legal_wait(_current_na):

        na = _current_na

    elif budget_exhausted(state, root):

        na = (

            f"WAIT: safety valve reached ({state.get('goal_waves') or 0} waves / "

            f"{state.get('goal_tickets') or 0} tickets) -- run 'cc' to continue"

        )

    else:

        na = f"PHASE {phase} {task}" if task and task != "none" else "saipen continue"


    op_id = "stop-" + uuid4_hex()

    event, line = _event_line(

        docs,

        log_tail,

        "DEC",

        None,

        agent,

        f"stop checkpoint{': ' + reason if reason else ''}",

        now,

        op_id,

    )

    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"

    new_state = patch_state(

        docs["state"].text_norm,

        {

            "next_action": na,

            "last_event": event,

            "updated": utc,

            "agent": agent,

        },

    )

    # CORE-002: a SELF-owned active ticket gets its claim lease refreshed and

    # BOARD joins the journaled mutation so ownership stays coherent with

    # STATE.agent after the stop. Target order LOG -> BOARD -> STATE.

    refreshed_board, _active = _refresh_active_claim(

        docs["board"].text_norm, state, agent, utc, root=root

    )

    new_board = refreshed_board if refreshed_board is not None else docs["board"].text_norm

    errors = validate_texts(

        new_state,

        new_board,

        new_log,

        current_agent=agent,

        sealed_events=docs["_history"],

    )

    if errors:

        return _refuse(

            "VALIDATION_FAILED", "proposed state fails fast validation: " + "; ".join(errors[:5])

        )

    # CORE-002: digest remaining/awaiting derive from the parsed BOARD active

    # ticket (its blocker) and the resumable next action, not a generic task

    # echo that ignores the board value.

    active_ticket = board["tickets"].get(task or "")

    blocker = ""

    if active_ticket is not None:

        blocker = (active_ticket.get("fields", {}).get("blocker") or "").strip()

    remaining = task or blocker or "see BOARD"

    awaiting = na if is_legal_wait(na) else (reason or "nothing")

    digest_content = (

        f"done: stopped via SAIOPS checkpoint\nremaining: {remaining}\nawaiting: {awaiting}\n"

    )

    digest_lines = digest_content.rstrip("\n").splitlines()

    # The journal retains machine history; the delivery route receives ONLY

    # the canonical typed STOP handback. Neither reason prose nor inventories

    # are model-controlled response fields. Commit facts and delivery together.

    from .response_surface import canonical_facts, digest_from_facts, STOP_HANDBACK

    from .chat_style import running_style_contract


    response_facts = canonical_facts(root)

    response_facts.update(parse_state(new_state))

    response_facts["next_action"] = na

    response_facts["response_reason"] = "stop"

    response_facts["operator_due"] = is_legal_wait(na)

    response_facts["operator_action"] = na[5:].strip() if is_legal_wait(na) else "NONE"

    delivery = digest_from_facts(

        response_facts, reason="stop", language=running_style_contract().reply_language or "et"

    )

    response_record = f".saipen/evidence/response/{op_id}.json"

    response_bytes = (

        json.dumps(

            {

                "schema": 1,

                "reason": STOP_HANDBACK,

                "facts": response_facts,

                "delivery": delivery,

                "event": event,

            },

            ensure_ascii=False,

            indent=2,

        )

        + "\n"

    ).encode("utf-8")

    targets = [

        *_log_targets(docs, new_log),

    ]

    if refreshed_board is not None:

        targets.append(_target(docs["board"], ".saipen/BOARD.md", "board", new_board))

    targets.append(_target(docs["state"], ".saipen/STATE.md", "state", new_state))

    digest_doc = codec.read_document(root / ".saipen" / "kitchen" / "digest.md")

    targets.append(

        TargetPlan(

            ".saipen/kitchen/digest.md",

            "report",

            digest_doc.encode(digest_content),

            _live_before(root, ".saipen/kitchen/digest.md", digest_doc),

            hash_bytes(digest_doc.encode(digest_content)),

        )

    )

    response_doc = codec.read_document(root / response_record)

    targets.append(

        TargetPlan(

            response_record,

            "report",

            response_bytes,

            _live_before(root, response_record, response_doc),

            hash_bytes(response_bytes),

        )

    )

    plan = build_plan(

        "stop",

        agent,

        _identity(root),

        {"operation": "stop", "reason": reason},

        _docs_preconditions(docs, "state", "board", "log"),

        targets,

        {

            "ok": True,

            "code": "STOPPED",

            "next_action": na,

            "digest": str(root / ".saipen" / "kitchen" / "digest.md"),

            "digest_lines": digest_lines,

            "delivery": delivery,

            "response_record": response_record,

            "stop_lifecycle": "STOP_TRANSACTION_COMPLETED",

            "handback_semantics": "HANDBACK_ONLY",

            "mutation_authorized": False,

        },

        op_id=op_id,

    )

    if dry_run:

        result = _render_plan(plan)

        result.data["digest"] = str(root / ".saipen" / "kitchen" / "digest.md")

        result.data["digest_lines"] = digest_lines

        return result

    return apply_plan(root, plan)


# ------------------------------------------------------- release scope (T-994)


RELEASE_SCOPE_DIR = ".saipen/kitchen/release_scope"


def release_scope_hash(raw: bytes) -> str:

    """Full content identity for new reviewed scopes; journal tokens stay unchanged."""

    import hashlib


    return hashlib.sha256(raw).hexdigest()


def release_scope_matches(raw: bytes, expected) -> bool:

    """Read v2 exact identities and explicit historical v1 truncated tokens."""

    if not isinstance(expected, str) or not re.fullmatch(

        r"(?:[0-9a-f]{16}|[0-9a-f]{64})", expected

    ):

        return False

    return release_scope_hash(raw)[: len(expected)] == expected


def _plan_record_scope(

    root: Path, ticket_id: str, agent: str, paths: list[str], now: str, utc: str

) -> OperationPlan | Result:

    """PLAN the exact reviewed release scope for a ticket (T-994 / Р вЂ™Р’В§ 2).


    The scope is the model's EXACT reviewed file list -- never inferred from

    dirty files, never `git add .`. It is bound to the ticket, the project

    identity and the source identity (HEAD + per-path content hashes), so the

    release planner can prove the bytes about to ship are the bytes that were

    reviewed. The record lives under `.saipen/kitchen/release_scope/` and is

    journaled through SAIOPS like any other canonical mutation.

    """

    op_id = "scope-" + uuid4_hex()

    docs, state, board, log_tail = _read(root)

    if board["errors"]:

        return _refuse(

            "VALIDATION_FAILED",

            "BOARD parse error(s): " + "; ".join(board["errors"][:3]),

            ticket=ticket_id,

        )

    phase = state.get("phase")

    if phase not in ("REVIEW", "SHIP"):

        return _refuse(

            "ILLEGAL_PHASE",

            f"release scope may be recorded at REVIEW -> SHIP; actual phase "

            f"{phase} cannot name the reviewed scope for a release",

            ticket=ticket_id,

            phase=phase,

        )

    if state.get("task") != ticket_id:

        return _refuse(

            "ACTIVE_TICKET_MISMATCH",

            f"STATE.task={state.get('task')} != scope ticket {ticket_id}",

            ticket=ticket_id,

        )

    tickets = board["tickets"]

    ticket = tickets.get(ticket_id)

    if ticket is None or ticket["section"] != "## DOING":

        return _refuse(

            "TICKET_NOT_FOUND", f"{ticket_id} is not the active ## DOING ticket", ticket=ticket_id

        )

    clean: list[str] = []

    root_resolved = root.resolve()

    for raw in paths:

        candidate = (root / raw).resolve()

        try:

            rel_path = candidate.relative_to(root_resolved)

        except ValueError:

            return _refuse("PATH_ESCAPE", f"scope path escapes project root: {raw}")

        if rel_path.as_posix() == ".":

            return _refuse("PATH_ESCAPE", "scope path cannot be the project root itself")

        clean.append(rel_path.as_posix())

    clean = sorted(set(clean))

    if not clean:

        return _refuse(

            "SOURCE_SCOPE_MISSING",

            "release scope cannot be empty; name the exact reviewed files",

            ticket=ticket_id,

        )

    try:

        from freshness import compute_source_identity


        ident = compute_source_identity(root)

    except Exception as exc:

        return _refuse(

            "VALIDATION_FAILED", f"cannot compute source identity for scope binding: {exc}"

        )

    hashes: dict[str, object] = {}

    for rel in clean:

        fp = root / rel

        if fp.is_file():

            hashes[rel] = release_scope_hash(fp.read_bytes())

        elif not fp.exists():

            # Deletion intent (T-994 / Р вЂ™Р’В§ 2): a reviewed removal is a scope

            # path too -- recorded as JSON null so APPLY stages `git add -u`

            # instead of failing the missing file. Only a TRACKED path can be

            # a legal deletion; an untracked missing path is a mistake.

            import subprocess


            try:

                tracked = subprocess.run(

                    ["git", "-C", str(root), "ls-files", "--error-unmatch", "--", rel],

                    capture_output=True,

                    timeout=15.0,

                    check=False,

                )

            except (OSError, subprocess.SubprocessError) as exc:

                return _refuse(

                    "SOURCE_SCOPE_MISSING",

                    f"cannot verify tracked status of deleted scope path {rel}: {exc}",

                    ticket=ticket_id,

                )

            if tracked.returncode != 0:

                return _refuse(

                    "SOURCE_SCOPE_MISSING",

                    f"scope path {rel} does not exist and is not tracked -- "

                    "a deletion scope must name a tracked file",

                    ticket=ticket_id,

                )

            hashes[rel] = None

        else:

            return _refuse(

                "SOURCE_SCOPE_MISSING", f"scope path {rel} is not a regular file", ticket=ticket_id

            )

    import json

    from .paths import project_lineage_identity


    record = {

        "schema_version": 2,

        "ticket": ticket_id,

        "project_identity": _identity(root),

        "project_lineage": project_lineage_identity(root),

        "source_head": ident.source_head,

        "source_tree_fingerprint": ident.source_tree_fingerprint,

        "paths": hashes,

        "recorded_at": utc,

        "op_id": op_id,

    }

    content = json.dumps(record, indent=2, sort_keys=True) + "\n"


    event, line = _event_line(

        docs,

        log_tail,

        "DEC",

        ticket_id,

        agent,

        f"release scope recorded -- {len(clean)} path(s) bound to {ident.source_head[:12]}",

        now,

        op_id,

    )

    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"

    owned = {"last_event": event, "updated": utc, "agent": agent}

    new_state = patch_state(docs["state"].text_norm, owned)


    errors = validate_texts(

        new_state,

        docs["board"].text_norm,

        new_log,

        current_agent=agent,

        sealed_events=docs["_history"],

    )

    if errors:

        return _refuse(

            "VALIDATION_FAILED",

            "proposed scope state fails fast validation: " + "; ".join(errors[:5]),

        )


    scope_rel = f"{RELEASE_SCOPE_DIR}/{ticket_id}.json"

    scope_doc = codec.read_document(root / scope_rel)

    targets = [

        *_log_targets(docs, new_log),

        _target(docs["state"], ".saipen/STATE.md", "state", new_state),

        TargetPlan(

            scope_rel,

            "report",

            scope_doc.encode(content),

            scope_doc.raw_hash,

            hash_bytes(scope_doc.encode(content)),

        ),

    ]

    from .journal import source_identity_dependency


    preconditions = _docs_preconditions(docs, "state", "board", "log")

    preconditions["."] = source_identity_dependency(ident)

    return build_plan(

        "scope",

        agent,

        _identity(root),

        {"operation": "scope", "ticket": ticket_id, "paths": clean},

        preconditions,

        targets,

        {

            "ok": True,

            "code": "SCOPE_RECORDED",

            "ticket": ticket_id,

            "paths": clean,

            "event_id": f"E-{event}",

            "scope": scope_rel,

        },

        op_id=op_id,

    )


@_state_guard

def record_scope(

    project_root: Path | str, ticket_id: str, agent: str, paths: list[str], dry_run: bool = False

) -> Result:

    """Journal the exact reviewed release scope for a ticket (T-994 / Р вЂ™Р’В§ 2)."""

    root = Path(project_root)

    # CORE-004: a real mutation finalizes lineage BEFORE planning so the

    # persisted scope binds the same lineage APPLY will use -- a first-ever

    # scope on an unmigrated project must stay portable after a move. Dry-run

    # stays zero-write and models the planned lineage through the empty string.

    if not dry_run:

        from .journal import ensure_project_lineage, LineageRefusal

        from .lock import NOT_WRITABLE, project_writer_lock, writer_busy_payload


        try:

            with project_writer_lock(root):

                ensure_project_lineage(root)

        except LineageRefusal as exc:

            return _refuse(

                exc.code if hasattr(exc, "code") else "VALIDATION_FAILED",

                f"cannot establish project lineage for release scope: {exc}",

            )

        except PermissionError as exc:

            if "WRITER_BUSY" in str(exc):

                busy = writer_busy_payload(exc)

                return _refuse(

                    "WRITER_BUSY",

                    busy["detail"],

                    remediation=busy["remediation"],

                    **({"holder": busy["holder"]} if "holder" in busy else {}),

                )

            if str(exc).startswith(NOT_WRITABLE):

                return _refuse("CAPABILITY_READ_ONLY", str(exc).split(": ", 1)[1])

            raise

    now, utc = _now(), _utc_iso()

    plan = _plan_record_scope(root, ticket_id, agent, paths, now, utc)

    if isinstance(plan, Result):

        return plan

    if dry_run:

        return _render_plan(plan)

    return apply_plan(root, plan)


def _improve_gate_plan(

    root: Path,

    agent: str,

    *,

    gate: str | None,

    reason: str,

    dry_run: bool,

) -> Result | OperationPlan:

    """Shared PLAN body for hold (gate set) and unhold (gate None)."""

    docs, state, board, log_tail = _read(root)

    if board["errors"]:

        return _refuse(

            "VALIDATION_FAILED", "BOARD parse error(s): " + "; ".join(board["errors"][:3])

        )

    current = str(state.get("improve_gate") or "").strip()

    if gate is not None and current == gate:

        return Result(

            True,

            "IMPROVE_GATE_ALREADY_SET",

            message=f"automatic improvement discovery is already held until {gate} resolves",

            data={"improve_gate": gate},

        )

    if gate is None and not current:

        return Result(

            True,

            "IMPROVE_GATE_NONE",

            message="no improve hold is set; automatic improvement discovery is not constrained",

        )

    now, utc = _now(), _utc_iso()

    op_id = ("improve-hold-" if gate is not None else "improve-unhold-") + uuid4_hex()

    if gate is not None:

        text = f"improve discovery held until {gate} resolves"

        if reason:

            text += f" -- {reason[:200]}"

        code = "IMPROVE_GATE_SET"

        owned = {"improve_gate": gate, "last_event": None, "updated": utc, "agent": agent}

        ticket = gate

    else:

        text = f"improve hold cleared (was {current})"

        code = "IMPROVE_GATE_CLEARED"

        owned = {"last_event": None, "updated": utc, "agent": agent}

        ticket = current

    event, line = _event_line(docs, log_tail, "DEC", ticket, agent, text, now, op_id)

    owned["last_event"] = event

    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"

    if gate is not None:

        new_state = patch_state(docs["state"].text_norm, owned)

    else:

        stripped = remove_state_fields(docs["state"].text_norm, ["improve_gate"])

        new_state = patch_state(stripped, owned)

    errors = validate_texts(

        new_state,

        docs["board"].text_norm,

        new_log,

        current_agent=agent,

        sealed_events=docs["_history"],

    )

    if errors:

        return _refuse(

            "VALIDATION_FAILED",

            "proposed improve-gate state fails fast validation: " + "; ".join(errors[:5]),

        )

    targets = [

        *_log_targets(docs, new_log),

        _target(docs["state"], ".saipen/STATE.md", "state", new_state),

    ]

    if dry_run:

        return build_plan(

            "improve_hold" if gate is not None else "improve_unhold",

            agent,

            _identity(root),

            {"operation": "improve_hold", "gate": gate},

            _docs_preconditions(docs, "state", "board", "log"),

            [],

            {

                "ok": True,

                "code": "PLAN",

                "operation": "improve_hold",

                "dry_run": True,

                "improve_gate": gate or None,

            },

            op_id=op_id,

        )

    return build_plan(

        "improve_hold" if gate is not None else "improve_unhold",

        agent,

        _identity(root),

        {"operation": "improve_hold", "gate": gate, "reason": reason},

        _docs_preconditions(docs, "state", "board", "log"),

        targets,

        {

            "ok": True,

            "code": code,

            "improve_gate": gate or None,

            "event_id": f"E-{event}",

        },

        op_id=op_id,

    )


@_state_guard

def hold_improve(

    project_root: Path | str,

    agent: str,

    gate_ticket: str,

    *,

    reason: str = "",

    dry_run: bool = False,

) -> Result:

    """Persist the typed no-improve-before-gate constraint (T-1415).


    The operator's temporary policy -- do not start another Improve cycle

    before THIS gate resolves -- becomes `STATE.improve_gate` instead of prose

    a later router greps for. While the field names an unresolved ticket, the

    router surfaces that gate and the automatic `continue -> improve`

    fallthrough cannot fire. Cleared by `release_improve`, or deterministically

    by reconciliation the moment the named ticket resolves.

    """

    root = Path(project_root)

    gate = str(gate_ticket or "").strip().upper()

    if not re.fullmatch(r"T-\d+", gate):

        return _refuse(

            "VALIDATION_FAILED",

            f"improve hold needs a T-### gate ticket, got {gate_ticket!r}",

        )

    _docs, _state, board, _tail = _read(root)

    if not board["errors"]:

        ticket = board["tickets"].get(gate)

        if ticket is None:

            return _refuse(

                "TICKET_NOT_FOUND", f"improve gate {gate} is on no BOARD section", ticket=gate

            )

        if ticket["section"] == "## DONE":

            return _refuse(

                "TICKET_ALREADY_DONE",

                f"improve gate {gate} is already DONE; there is no unresolved gate to hold",

                ticket=gate,

            )

    plan = _improve_gate_plan(root, agent, gate=gate, reason=reason, dry_run=dry_run)

    if isinstance(plan, Result):

        return plan

    if dry_run:

        return _render_plan(plan)

    return apply_plan(root, plan)


@_state_guard

def release_improve(project_root: Path | str, agent: str, dry_run: bool = False) -> Result:

    """Clear the typed no-improve-before-gate constraint (T-1415)."""

    root = Path(project_root)

    plan = _improve_gate_plan(root, agent, gate=None, reason="", dry_run=dry_run)

    if isinstance(plan, Result):

        return plan

    if dry_run:

        return _render_plan(plan)

    return apply_plan(root, plan)


# ------------------------------------------- first-publish wait (T-994 / Р вЂ™Р’В§ 11)


def _sanitize_remote(url: str) -> str:

    """Endpoint identity without credentials, normalized so `file://V:\\x`

    and `file://V:/x` are the same endpoint (T-994 / Р вЂ™Р’В§ 11)."""

    url = url.strip()

    if "://" in url:

        scheme, rest = url.split("://", 1)

        rest = rest.split("@", 1)[-1]

        return f"{scheme}://{rest.replace(chr(92), '/')}"

    if "@" in url:

        return url.split("@", 1)[-1].replace(chr(92), "/")

    return url.replace(chr(92), "/")


def _plan_first_publish_wait(

    root: Path, agent: str, remote_name: str, now: str, utc: str

) -> OperationPlan | Result:

    """PLAN the canonical first-publish WAIT checkpoint.


    ZERO commit/tag/push: the WAIT is a journaled canonical checkpoint that

    parks STATE.next_action on the exact ship.md line so the decision is

    recoverable evidence, not chat memory.

    """

    op_id = "wait-" + uuid4_hex()

    docs, state, _board, log_tail = _read(root)

    # T-1361 CL-04: `none` is the canonical NO-TASK value and it is a string,

    # so passing it straight through rendered the event's ticket slot as

    # `[none]` -- not a legal event line, which fast validation then refused

    # for a reason that has nothing to do with the WAIT. Every other reader of

    # STATE.task in this module already carries this guard; this one did not,

    # so a first publish from a project with no active task could not be

    # parked at all.

    task = state.get("task")

    task = task if task and task != "none" else None

    remote_name = _sanitize_remote(remote_name)

    message = f"first-publish -- confirm repo name '{remote_name}' and public/private before I push"

    event, line = _producer_event(

        docs,

        log_tail,

        "WAIT",

        message,

        ticket=task,

        agent=agent,

        now=now,

        op_id=op_id,

    )

    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"

    na = f"WAIT: {message}"

    owned = {"next_action": na, "last_event": event, "updated": utc, "agent": agent}

    new_state = patch_state(docs["state"].text_norm, owned)

    errors = validate_texts(

        new_state,

        docs["board"].text_norm,

        new_log,

        current_agent=agent,

        sealed_events=docs["_history"],

    )

    if errors:

        return _refuse(

            "VALIDATION_FAILED",

            "proposed first-publish WAIT state fails fast validation: " + "; ".join(errors[:5]),

        )

    targets = [

        *_log_targets(docs, new_log),

        _target(docs["state"], ".saipen/STATE.md", "state", new_state),

    ]

    return build_plan(

        "wait",

        agent,

        _identity(root),

        {"operation": "wait", "remote": remote_name},

        _docs_preconditions(docs, "state", "board", "log"),

        targets,

        {"ok": True, "code": "FIRST_PUBLISH_WAIT", "next_action": na, "event_id": f"E-{event}"},

        op_id=op_id,

    )


@_state_guard

def record_first_publish_wait(

    project_root: Path | str, agent: str, remote_name: str, dry_run: bool = False

) -> Result:

    """Park STATE on the canonical first-publish WAIT (T-994 / Р вЂ™Р’В§ 11)."""

    root = Path(project_root)

    now, utc = _now(), _utc_iso()

    plan = _plan_first_publish_wait(root, agent, remote_name, now, utc)

    if isinstance(plan, Result):

        return plan

    if dry_run:

        return _render_plan(plan)

    return apply_plan(root, plan)


def _first_publish_wait_journaled(docs: dict) -> bool:

    """Has the release engine actually journaled a first-publish WAIT event?


    The prose prefix in STATE.next_action is NOT evidence that the gate fired.

    `next_action` is a free-text field that any writer -- a hand edit, or a

    reconcile op -- can set, and an earlier seat proved the engine has no way to

    tell a real WAIT from prose that borrows the prefix (T-184/T-185). The

    engine's canonical WAIT writer (`_plan_first_publish_wait`) always emits a

    LOG event with taxonomy `WAIT` whose text starts with `first-publish --`,

    and that event is journaled like every other. So confirmation now requires

    BOTH: the pending prose WAIT (the shipped contract, kept so the operator

    still sees why they are being asked) AND a journaled WAIT event proving a

    gate actually fired.


    This does NOT grant publication authority over an established remote:

    `execute_release` recomputes `first_publish_wait` from the live

    RemoteSnapshot classification (release.py:1337) and consults confirmation

    only when that is true. This bound is that a confirmation record can no

    longer be journaled for a gate that never fired.

    """

    from .log import parse_log_line


    for line in docs["_history"].event_lines:

        event = parse_log_line(line)

        if event is None:

            continue

        if event.get("taxonomy") == "WAIT" and str(event.get("text") or "").startswith(

            "first-publish --"

        ):

            return True

    return False


def _plan_first_publish_confirm(

    root: Path, agent: str, remote_name: str, visibility: str, now: str, utc: str

) -> OperationPlan | Result:

    """PLAN the canonical first-publish confirmation record.


    Confirmation is canonical evidence, never chat memory: the confirming

    agent journal-records the repo name + public/private decision into STATE

    bound to the exact remote identity, so a later `saipen ship` can verify

    the publication is authorized for THIS endpoint.


    The precondition is journaled evidence that a first-publish gate actually

    fired, not the STATE prose alone (T-185); see `_first_publish_wait_journaled`.

    """

    op_id = "fpc-" + uuid4_hex()

    docs, state, _board, log_tail = _read(root)

    na = str(state.get("next_action") or "")

    if not na.startswith("WAIT: first-publish"):

        return _refuse(

            "VALIDATION_FAILED",

            "first-publish confirmation requires a pending "

            "first-publish WAIT in STATE.next_action; current "

            f"next_action is {na!r}",

        )

    if not _first_publish_wait_journaled(docs):

        return _refuse(

            "VALIDATION_FAILED",

            "first-publish confirmation requires a journaled first-publish WAIT "

            "event in LOG (taxonomy WAIT, text starting 'first-publish --'); "

            "STATE.next_action alone is not evidence that the gate fired, since "

            "it is a free-text field any writer can set (T-185)",

        )

    if visibility not in ("public", "private"):

        return _refuse("VALIDATION_FAILED", f"visibility {visibility!r} outside public|private")

    remote_name = _sanitize_remote(remote_name)

    task = state.get("task")

    event, line = _event_line(

        docs,

        log_tail,

        "DEC",

        task,

        agent,

        f"first publish confirmed -- repo '{remote_name}' ({visibility})",

        now,

        op_id,

    )

    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"

    owned = {

        "first_publish_confirmation": f"{remote_name} {visibility}",

        "next_action": (f"PHASE SHIP {task}" if task and task != "none" else "saipen continue"),

        "last_event": event,

        "updated": utc,

        "agent": agent,

    }

    new_state = patch_state(docs["state"].text_norm, owned)

    errors = validate_texts(

        new_state,

        docs["board"].text_norm,

        new_log,

        current_agent=agent,

        sealed_events=docs["_history"],

    )

    if errors:

        return _refuse(

            "VALIDATION_FAILED",

            "proposed first-publish confirmation state fails fast "

            "validation: " + "; ".join(errors[:5]),

        )

    targets = [

        *_log_targets(docs, new_log),

        _target(docs["state"], ".saipen/STATE.md", "state", new_state),

    ]

    return build_plan(

        "fpc",

        agent,

        _identity(root),

        {"operation": "fpc", "remote": remote_name, "visibility": visibility},

        _docs_preconditions(docs, "state", "board", "log"),

        targets,

        {

            "ok": True,

            "code": "FIRST_PUBLISH_CONFIRMED",

            "confirmation": f"{remote_name} {visibility}",

            "event_id": f"E-{event}",

        },

        op_id=op_id,

    )


@_state_guard

def confirm_first_publish(

    project_root: Path | str, agent: str, remote_name: str, visibility: str, dry_run: bool = False

) -> Result:

    """Record canonical first-publish confirmation (T-994 / Р вЂ™Р’В§ 11)."""

    root = Path(project_root)

    now, utc = _now(), _utc_iso()

    plan = _plan_first_publish_confirm(root, agent, remote_name, visibility, now, utc)

    if isinstance(plan, Result):

        return plan

    if dry_run:

        return _render_plan(plan)

    return apply_plan(root, plan)


# ------------------------------------------------------------------ helpers

def _identity(root: Path) -> str:

    from .paths import project_identity


    return project_identity(root)


def _plan_crew_closure(

    root: Path,

    agent: str,

    now: str,

    utc: str,

    digest_text: str | None = None,

    prefix_run: str | None = None,

    published: bool = True,

) -> OperationPlan | Result:

    """PLAN the terminal CREW release closure (T-1003 sweep, hostile finding

    3/5/16). The ordinary release executor closes an ordinary ticket through

    _plan_finish_ticket; a terminal crew release has NO ## DOING ticket (every

    ordinary ticket was already crew-deferred), so its closure writes the RUN +

    completion LOG events, the digest, and the STATE last_event/updated/agent

    while leaving phase DONE / task none and the deferred tickets DONE. The

    closure bytes are journaled exactly like any other canonical mutation."""

    op_id = "crew-closure-" + uuid4_hex()

    docs, state, board, log_tail = _read(root)

    if board["errors"]:

        return _refuse(

            "VALIDATION_FAILED", "BOARD parse error(s): " + "; ".join(board["errors"][:3])

        )

    if state.get("phase") != "DONE" or state.get("task") not in (None, "", "none"):

        return _refuse(

            "ILLEGAL_PHASE",

            f"crew terminal closure requires local Core phase DONE / task "

            f"none; live {state.get('phase')}/{state.get('task')}",

        )

    if prefix_run:

        run_event, run_line = _producer_event(

            docs,

            log_tail,

            "RUN",

            prefix_run,

            ticket=None,

            agent=agent,

            now=now,

            op_id=op_id,

        )

        event, line = _producer_event(

            docs,

            run_event,

            "DEC",

            # T-1746: a local closure publishes nothing and says so; "shipped"

            # under a skipped-publish RUN line read as a publication.

            "crew terminal release closure -- all deferred tickets shipped"

            if published

            else "crew terminal closure -- all deferred tickets closed locally, "

            "nothing published",

            ticket=None,

            agent=agent,

            now=now,

            op_id=op_id,

        )

        new_log = docs["log"].text_norm.rstrip("\n") + "\n" + run_line + "\n" + line + "\n"

    else:

        event, line = _event_line(

            docs, log_tail, "DEC", None, agent, "crew terminal release closure", now, op_id

        )

        new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"

    owned = {

        "last_event": event,

        "updated": utc,

        "agent": agent,

    }

    new_state = patch_state(docs["state"].text_norm, owned)

    from .router import route_next


    new_board = docs["board"].text_norm

    routed = route_next(new_state, new_board, current_agent=agent)

    if routed.get("ok") and routed.get("action") != "saipen continue":

        new_state = patch_state(new_state, {"next_action": routed["action"]})

    errors = validate_texts(

        new_state, new_board, new_log, current_agent=agent, sealed_events=docs["_history"]

    )

    if errors:

        return _refuse(

            "VALIDATION_FAILED",

            "proposed crew closure state fails fast validation: " + "; ".join(errors[:5]),

        )

    targets = [

        *_log_targets(docs, new_log),

        _target(docs["state"], ".saipen/STATE.md", "state", new_state),

    ]

    if digest_text is not None:

        digest_doc = codec.read_document(root / ".saipen" / "kitchen" / "digest.md")

        targets.append(

            TargetPlan(

                ".saipen/kitchen/digest.md",

                "report",

                digest_doc.encode(digest_text),

                _live_before(root, ".saipen/kitchen/digest.md", digest_doc),

                hash_bytes(digest_doc.encode(digest_text)),

            )

        )

    expected = {

        "ok": True,

        "code": "CREW_RELEASED",

        "event_id": f"E-{event}",

        "phase": "DONE",

        "task": "none",

        "next_action": routed.get("action"),

    }

    if digest_text is not None:

        expected["digest"] = str(root / ".saipen" / "kitchen" / "digest.md")

    return build_plan(

        "release_crew_closure",

        agent,

        _identity(root),

        {"operation": "release_crew_closure"},

        _docs_preconditions(docs, "state", "board", "log"),

        targets,

        expected,

        op_id=op_id,

    )


def _is_converge_intent_epoch(value: object) -> bool:

    """True only for the exact op-id shape minted by set_converge_intent."""

    return (

        isinstance(value, str) and re.fullmatch(r"converge_intent-[0-9a-f]{32}", value) is not None

    )


def _plan_defer_for_crew(

    root: Path, ticket_id: str, agent: str, crew_epoch: str, now: str, utc: str

) -> OperationPlan | Result:

    """PLAN the crew-deferred closure of an ordinary ticket (T-1003 sweep,

    hostile finding 3/4).


    Under an active `converge_target: crew`, an ordinary ticket that reaches

    SHIP after VERIFY+REVIEW does NOT publish. This plan closes it LOCALLY

    (SHIP -> DONE, task none) and records a committed STRUCTURED defer receipt

    carrying crew_epoch, ticket_id, the exact reviewed release-scope identity

    and per-path hashes, and the source identity -- zero git commit, zero

    version bump, zero tag, zero push. The terminal crew release (SC-11) is

    later DERIVED from these receipts and fed to the ordinary release executor.


    Gate (mirrors _plan_finish_ticket): phase SHIP + task == ticket + exactly

    one ## DOING ticket + a recorded release scope bound to this project and

    source identity. DEFER is publication-free, but it is still a CLOSURE, so

    the SHIP gate cannot be skipped any more than a real ship can.

    """

    import json as _json


    op_id = "crew-defer-" + uuid4_hex()

    docs, state, board, log_tail = _read(root)

    # SELF-ownership gate (second-wave P0): a crew defer closes the active

    # DOING ticket locally, so it may only run over the session's own claim.

    _guard = _active_claim_refusal(state, docs["board"].text_norm, agent, ticket_id=ticket_id)

    if _guard is not None:

        return _guard

    if board["errors"]:

        return _refuse(

            "VALIDATION_FAILED",

            "BOARD parse error(s): " + "; ".join(board["errors"][:3]),

            ticket=ticket_id,

        )

    tickets = board["tickets"]

    if ticket_id not in tickets:

        return _refuse("TICKET_NOT_FOUND", f"{ticket_id} not on the board", ticket=ticket_id)

    ticket = tickets[ticket_id]

    if ticket["section"] != "## DOING" or ticket["checkbox"] != "/":

        return _refuse(

            "ILLEGAL_TICKET_LIFECYCLE",

            f"crew defer accepts only a ## DOING [/] ticket; "

            f"{ticket_id} is {ticket['section']} "

            f"[{ticket['checkbox']}]",

            ticket=ticket_id,

        )

    doing = [t for t in tickets.values() if t["section"] == "## DOING"]

    if len(doing) != 1:

        return _refuse(

            "ACTIVE_TICKET_MISMATCH",

            f"crew defer needs exactly one ## DOING ticket, found {len(doing)}",

            ticket=ticket_id,

        )

    if state.get("task") != ticket_id:

        return _refuse(

            "ACTIVE_TICKET_MISMATCH",

            f"STATE.task={state.get('task')} != deferred ticket {ticket_id}",

            ticket=ticket_id,

        )

    prev_phase = state.get("phase") or "DONE"

    if prev_phase != "SHIP":

        return _refuse(

            "ILLEGAL_PHASE",

            f"crew defer requires phase SHIP (the canonical closure edge "

            f"SHIP -> DONE); actual phase {prev_phase} cannot defer a ticket "

            "without its required REVIEW/SHIP gates",

            ticket=ticket_id,

            phase=prev_phase,

        )

    # ``set_converge_intent`` is the sole epoch producer and persists

    # ``converge_intent-`` plus ``uuid4().hex`` (32 lowercase hex chars).

    # Accept that exact identity instead of the old generic uuid8 shape,

    # which rejected every real crew epoch while accepting unrelated op IDs.

    if not _is_converge_intent_epoch(crew_epoch):

        return _refuse(

            "VALIDATION_FAILED",

            f"crew_epoch {crew_epoch!r} is not a structured converge_intent op identity",

            ticket=ticket_id,

        )


    # The exact reviewed release scope must already exist and bind THIS

    # project and the reviewed source identity (item 5: derived, never a new

    # manual list; the defer receipt copies the reviewed path hashes).

    scope_rel = f"{RELEASE_SCOPE_DIR}/{ticket_id}.json"

    scope_path = root / scope_rel

    if not scope_path.is_file():

        return _refuse(

            "SOURCE_SCOPE_MISSING",

            f"no release scope recorded for {ticket_id} -- the exact reviewed "

            "files must be recorded (`saipen scope`) before the crew defer",

            ticket=ticket_id,

        )

    try:

        scope_doc = codec.read_document(scope_path)

        scope_record = _json.loads(scope_doc.text_norm)

    except (OSError, _json.JSONDecodeError) as exc:

        return _refuse("RECOVERY_CONFLICT", f"release scope record {scope_path} is corrupt: {exc}")

    if scope_record.get("schema_version") not in (1, 2) or scope_record.get("ticket") != ticket_id:

        return _refuse(

            "RECOVERY_CONFLICT",

            f"release scope record {scope_path} does not bind ticket {ticket_id}",

        )

    record_lineage = scope_record.get("project_lineage")

    if record_lineage:

        from .paths import project_lineage_identity


        live_lineage = project_lineage_identity(root)

        if not live_lineage or live_lineage != record_lineage:

            return _refuse(

                "PATH_ESCAPE",

                "release scope record belongs to a different project lineage; "

                "refuse cross-project defer",

            )

    elif scope_record.get("project_identity") != _identity(root):

        return _refuse(

            "PATH_ESCAPE",

            "legacy release scope record was created for a different runtime project; "

            "refuse cross-project defer",

        )

    paths = scope_record.get("paths") or {}

    if not paths:

        return _refuse(

            "SOURCE_SCOPE_MISSING", f"release scope record {scope_path} carries no paths"

        )

    try:

        from freshness import compute_source_identity


        ident = compute_source_identity(root)

    except Exception as exc:

        return _refuse("VALIDATION_FAILED", f"cannot compute source identity for defer: {exc}")

    if ident.source_head != scope_record.get(

        "source_head"

    ) or ident.source_tree_fingerprint != scope_record.get("source_tree_fingerprint"):

        return _refuse(

            "STALE_PLAN",

            f"reviewed scope source identity differs from the live tree; "

            f"re-record the scope before deferring {ticket_id}",

        )


    # CORE-002 parity (TEST-29-F1): DEFER is a closure, so it carries the

    # SAME admission rule `_plan_finish_ticket` applies -- a DONE whose

    # producing candidate attempt closed after the last VERIFY boundary is

    # a producer claim admitted without independent verification. The

    # fast checker forces exactly that close before task:none, so without

    # this gate every fully-prescribed crew defer lands in CURRENT_FAIL.

    try:

        from . import attempt as _attempt_mod

        _att_records, _att_errors = _attempt_mod.build_attempts(docs["_history"].events)

        if _att_errors:

            return _refuse(

                "VALIDATION_FAILED",

                "LOG carries malformed attempt history; run tools/validate.py: "

                + "; ".join(_att_errors[:3]),

                ticket=ticket_id,

            )

        _adm_err = _attempt_mod.ticket_admission_error(

            ticket_id, _att_records, docs["_history"].events

        )

        if _adm_err:

            return _refuse("INCOMPLETE_TICKET", _adm_err, ticket=ticket_id)

    except Exception:

        return _refuse(

            "VALIDATION_FAILED",

            f"cannot derive attempt admission for {ticket_id}; run "

            "tools/validate.py before deferring",

            ticket=ticket_id,

        )


    # T-1379 parity (TEST-29-F1 source half): the request's own clause is

    # discharged by the Work's own verification evidence at the one moment

    # both exist -- the same rule `_plan_finish_ticket` applies. Without it

    # a one-clause request receipt the ordinary finish settles automatically

    # stays UNKNOWN on a DONE Work and the validator answers

    # source_receipt_unresolved_work for the defer the engine itself wrote.

    from .intake import discharge_request_clauses, work_closure_gate

    _source_gate = work_closure_gate(root, ticket_id)

    if not _source_gate.get("ok") and _source_gate.get("code") == "SOURCE_UNRESOLVED":

        from .log import verification_evidence

        _proven, _reason = verification_evidence(ticket_id, docs["_history"].events)

        if _proven:

            discharge_request_clauses(

                root,

                ticket_id,

                evidence=f"{ticket_id} deferred with verification evidence in LOG: {_reason[:400]}",

                verification=(

                    f"the Work this request created reached its own verification gate; "

                    f"see the {ticket_id} VERIFY cycle in .saipen/LOG.md"

                ),

            )

            _source_gate = work_closure_gate(root, ticket_id)

    if not _source_gate.get("ok") and _source_gate.get("code") == "SOURCE_UNRESOLVED":

        return _refuse(

            _source_refusal_code(_source_gate, "SOURCE_UNRESOLVED"),

            str(_source_gate),

            ticket=ticket_id,

        )


    # Closure targets (same cross-file transaction as a real ship closure).

    # T-1015: the PLAN CAS token is derived from the ALREADY-SAMPLED

    # SourceIdentity (`ident`) -- the semantic sample and the CAS token

    # describe exactly one PLAN snapshot, never two Git discoveries that

    # could disagree. APPLY still revalidates the live tree independently

    # (run_mutation recomputes hash_source_identity under the lock), so any

    # post-PLAN change still fails STALE_STATE with zero writes.

    from .journal import source_identity_dependency


    run_event, run_line = _producer_event(

        docs,

        log_tail,

        "RUN",

        f"deferred {ticket_id} to crew epoch {crew_epoch} "

        "(no publication; SC-11 owns terminal release)",

        ticket=ticket_id,

        agent=agent,

        now=now,

        op_id=op_id,

    )

    event, line = _producer_event(

        docs,

        run_event,

        "DEC",

        "ticket deferred via SAIOPS -- completion (from SHIP), deferred to crew",

        ticket=ticket_id,

        agent=agent,

        now=now,

        op_id=op_id,

    )

    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + run_line + "\n" + line + "\n"

    new_board = _move_ticket(docs["board"].text_norm, ticket_id, "## DONE", "[x]", "done", "")

    owned = {

        "phase": "DONE",

        "task": "none",

        "next_action": "saipen continue",

        "transition_from": prev_phase,

        "last_event": event,

        "updated": utc,

        "agent": agent,

    }

    new_state = patch_state(docs["state"].text_norm, owned)

    from .router import route_next


    routed = route_next(new_state, new_board, current_agent=agent)

    if routed.get("ok") and routed.get("action") != "saipen continue":

        new_state = patch_state(new_state, {"next_action": routed["action"]})


    errors = validate_texts(

        new_state, new_board, new_log, current_agent=agent, sealed_events=docs["_history"]

    )

    if errors:

        return _refuse(

            "VALIDATION_FAILED",

            "proposed defer state fails fast validation: " + "; ".join(errors[:5]),

        )


    targets = [

        *_log_targets(docs, new_log),

        _target(docs["board"], ".saipen/BOARD.md", "board", new_board),

        _target(docs["state"], ".saipen/STATE.md", "state", new_state),

    ]

    preconditions = _docs_preconditions(docs, "state", "board", "log")

    preconditions[scope_rel] = scope_doc.raw_hash

    preconditions["."] = source_identity_dependency(ident)

    receipt_metadata = {

        "operation": "crew_defer",

        "status": "COMMITTED",

        "crew_epoch": crew_epoch,

        "ticket_id": ticket_id,

        "release_scope_path": scope_rel,

        "release_scope_identity": hash_bytes(scope_doc.text_norm.encode("utf-8")),

        "paths": dict(paths),

        "source_head": scope_record.get("source_head"),

        "source_tree_fingerprint": scope_record.get("source_tree_fingerprint"),

        "project_identity": _identity(root),

        "project_lineage": scope_record.get("project_lineage"),

        "event_id": f"E-{event}",

        "op_id": op_id,

    }

    return build_plan(

        "crew_defer",

        agent,

        _identity(root),

        {"operation": "crew_defer", "ticket": ticket_id, "crew_epoch": crew_epoch},

        preconditions,

        targets,

        {

            "ok": True,

            "code": "DEFERRED",

            "ticket": ticket_id,

            "crew_epoch": crew_epoch,

            "event_id": f"E-{event}",

            "phase": "DONE",

            "task": "none",

            "next_action": routed.get("action"),

        },

        op_id=op_id,

        receipt_metadata=receipt_metadata,

    )


@_state_guard

def defer_for_crew(

    project_root: Path | str, ticket_id: str, agent: str, crew_epoch: str, dry_run: bool = False

) -> Result:

    """Close an ordinary SHIP ticket as crew-deferred (public DEFER_FOR_CREW).


    Structured defer receipt committed through the journal (operation

    `crew_defer`); zero git write, zero version bump, zero tag, zero push.

    Core returns to the crew planner for the terminal SC-11 release.

    """

    root = Path(project_root)

    now, utc = _now(), _utc_iso()

    plan = _plan_defer_for_crew(root, ticket_id, agent, crew_epoch, now, utc)

    if isinstance(plan, Result):

        return plan

    if dry_run:

        return _render_plan(plan)

    return apply_plan(root, plan)


def _plan_clear_wait_role(

    root: Path, ticket_id: str, agent: str, now: str, utc: str

) -> OperationPlan | Result:

    """PLAN the mechanical disposition of a WAIT_ROLE:<role> blocker whose

    owning crew role produced real evidence (T-1003 finding 10). The ticket

    is moved ## BLOCKED -> ## DONE with the blocker removed -- the resolution

    IS the role's evidence, never prose, never a human courier. Core state

    stays DONE/task none; a crew-owned blocker is work for SC, not a

    terminal human stop."""

    docs, state, board, log_tail = _read(root)

    if board["errors"]:

        return _refuse(

            "VALIDATION_FAILED", "BOARD parse error(s): " + "; ".join(board["errors"][:3])

        )

    tickets = board["tickets"]

    if ticket_id not in tickets:

        return _refuse("TICKET_NOT_FOUND", f"{ticket_id} not on the board", ticket=ticket_id)

    ticket = tickets[ticket_id]

    if ticket["section"] != "## BLOCKED":

        return _refuse(

            "ILLEGAL_TICKET_LIFECYCLE",

            f"clear-wait-role accepts only a ## BLOCKED ticket; {ticket_id} is {ticket['section']}",

            ticket=ticket_id,

        )

    from .board import blocker_class


    blocker = ticket.get("fields", {}).get("blocker", "")

    if blocker_class(blocker) != "WAIT_ROLE":

        return _refuse(

            "ILLEGAL_TICKET_LIFECYCLE",

            f"{ticket_id} blocker is not a WAIT_ROLE class",

            ticket=ticket_id,

        )

    op_id = "clear-wait-role-" + uuid4_hex()

    event, line = _event_line(

        docs,

        log_tail,

        "DEC",

        ticket_id,

        agent,

        "WAIT_ROLE blocker cleared -- owning role evidence received; ticket resolved",

        now,

        op_id,

    )

    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"

    new_board = _move_ticket(docs["board"].text_norm, ticket_id, "## DONE", "[x]", "done", "")

    owned = {"last_event": event, "updated": utc, "agent": agent}

    if state.get("phase") == "DONE" and state.get("transition_from") in (

        "SCOUT",

        "BUILD",

        "VERIFY",

        "REVIEW",

        "SHIP",

    ):

        owned["transition_from"] = "DONE"

    new_state = patch_state(docs["state"].text_norm, owned)

    errors = validate_texts(

        new_state, new_board, new_log, current_agent=agent, sealed_events=docs["_history"]

    )

    if errors:

        return _refuse(

            "VALIDATION_FAILED",

            "proposed clear-wait-role state fails fast validation: " + "; ".join(errors[:5]),

        )

    targets = [

        *_log_targets(docs, new_log),

        _target(docs["board"], ".saipen/BOARD.md", "board", new_board),

        _target(docs["state"], ".saipen/STATE.md", "state", new_state),

    ]

    return build_plan(

        "clear_wait_role",

        agent,

        _identity(root),

        {"operation": "clear_wait_role", "ticket": ticket_id},

        _docs_preconditions(docs, "state", "board", "log"),

        targets,

        {"ok": True, "code": "WAIT_ROLE_CLEARED", "ticket": ticket_id, "event_id": f"E-{event}"},

        op_id=op_id,

    )


@_state_guard

def clear_wait_role(

    project_root: Path | str, ticket_id: str, agent: str, dry_run: bool = False

) -> Result:

    """Public disposition of a crew-owned WAIT_ROLE blocker (item 10)."""

    root = Path(project_root)

    now, utc = _now(), _utc_iso()

    plan = _plan_clear_wait_role(root, ticket_id, agent, now, utc)

    if isinstance(plan, Result):

        return plan

    if dry_run:

        return _render_plan(plan)

    return apply_plan(root, plan)


def _plan_crew_run(

    root: Path,

    agent: str,

    *,

    crew_epoch: str,

    role: str,

    source_head: str,

    source_tree_fingerprint: str,

    role_revision: str,

    package_identities: list[str],

    now: str,

    utc: str,

) -> OperationPlan | Result:

    """PLAN a structured crew-run receipt (T-1003 finding 7): structured

    proof a role actually RAN in this epoch and bound its package identities

    to epoch + role + exact source identity + role_revision. Package evidence

    produced before the current epoch may stay valid history -- it does not

    certify the new SC stage. CURRENT != FRESH FOR THIS CREW EPOCH."""

    op_id = "crew-run-" + uuid4_hex()

    docs, _state, _board, log_tail = _read(root)

    # T-1430: the actor who records the run is the agent; the role is what

    # ran, and it is named in the text and the receipt.

    event, line = _event_line(

        docs,

        log_tail,

        "DEC",

        None,

        agent,

        f"crew run -- epoch {crew_epoch} role {role} ({len(package_identities)} package(s))",

        now,

        op_id,

    )

    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"

    new_state = patch_state(

        docs["state"].text_norm,

        {

            "last_event": event,

            "updated": utc,

            "agent": agent,

        },

    )

    errors = validate_texts(

        new_state,

        docs["board"].text_norm,

        new_log,

        current_agent=agent,

        sealed_events=docs["_history"],

    )

    if errors:

        return _refuse(

            "VALIDATION_FAILED",

            "proposed crew-run state fails fast validation: " + "; ".join(errors[:5]),

        )

    targets = [

        *_log_targets(docs, new_log),

        _target(docs["state"], ".saipen/STATE.md", "state", new_state),

    ]

    receipt_metadata = {

        "operation": "crew_run",

        "status": "COMMITTED",

        "crew_epoch": crew_epoch,

        "role": role,

        "source_head": source_head,

        "source_tree_fingerprint": source_tree_fingerprint,

        "role_revision": role_revision,

        "package_identities": list(package_identities),

        "project_identity": _identity(root),

        "event_id": f"E-{event}",

    }

    return build_plan(

        "crew_run",

        agent,

        _identity(root),

        {"operation": "crew_run", "role": role, "crew_epoch": crew_epoch},

        _docs_preconditions(docs, "state", "board", "log"),

        targets,

        {

            "ok": True,

            "code": "CREW_RUN_RECORDED",

            "role": role,

            "crew_epoch": crew_epoch,

            "event_id": f"E-{event}",

        },

        op_id=op_id,

        receipt_metadata=receipt_metadata,

    )


@_state_guard

def record_crew_run(

    project_root: Path | str,

    agent: str,

    *,

    crew_epoch: str,

    role: str,

    source_head: str,

    source_tree_fingerprint: str,

    role_revision: str,

    package_identities: list[str],

    dry_run: bool = False,

) -> Result:

    """Commit a structured crew-run receipt (item 7)."""

    root = Path(project_root)

    now, utc = _now(), _utc_iso()

    plan = _plan_crew_run(

        root,

        agent,

        crew_epoch=crew_epoch,

        role=role,

        source_head=source_head,

        source_tree_fingerprint=source_tree_fingerprint,

        role_revision=role_revision,

        package_identities=package_identities,

        now=now,

        utc=utc,

    )

    if isinstance(plan, Result):

        return plan

    if dry_run:

        return _render_plan(plan)

    return apply_plan(root, plan)


def _plan_producer_integration(

    root: Path,

    agent: str,

    *,

    crew_epoch: str,

    producer: str,

    package_identity: str,

    input_source: str,

    input_source_fingerprint: str,

    resulting_source: str,

    resulting_source_fingerprint: str,

    core_ticket: str | None = None,

    now: str = "",

    utc: str = "",

) -> OperationPlan | Result:

    """PLAN a structured producer INTEGRATION EDGE (T-1003 findings 11/12).


    The package was prepared against S0 (input_source) and its payload was

    APPLIED, making the source S1 (resulting_source). The package truthfully

    stays bound to S0 -- it is never rewritten to claim S1. SC-8/9 consume

    this edge; the edge is the integration proof, and the natural staleness of

    the S0 package against later sources is exactly what detects whether a

    rerun is required."""

    op_id = "producer-integration-" + uuid4_hex()

    docs, _state, _board, log_tail = _read(root)

    event, line = _event_line(

        docs,

        log_tail,

        "DEC",

        core_ticket,

        producer,

        f"producer integration -- {producer} {input_source[:12]} -> {resulting_source[:12]}",

        now,

        op_id,

    )

    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"

    new_state = patch_state(

        docs["state"].text_norm,

        {

            "last_event": event,

            "updated": utc,

            "agent": agent,

        },

    )

    errors = validate_texts(

        new_state,

        docs["board"].text_norm,

        new_log,

        current_agent=agent,

        sealed_events=docs["_history"],

    )

    if errors:

        return _refuse(

            "VALIDATION_FAILED",

            "proposed integration state fails fast validation: " + "; ".join(errors[:5]),

        )

    targets = [

        *_log_targets(docs, new_log),

        _target(docs["state"], ".saipen/STATE.md", "state", new_state),

    ]

    receipt_metadata = {

        "operation": "producer_integration",

        "status": "COMMITTED",

        "crew_epoch": crew_epoch,

        "producer": producer,

        "package_identity": package_identity,

        "input_source": input_source,

        "input_source_fingerprint": input_source_fingerprint,

        "resulting_source": resulting_source,

        "resulting_source_fingerprint": resulting_source_fingerprint,

        "core_ticket": core_ticket,

        "project_identity": _identity(root),

        "event_id": f"E-{event}",

    }

    return build_plan(

        "producer_integration",

        agent,

        _identity(root),

        {"operation": "producer_integration", "producer": producer},

        _docs_preconditions(docs, "state", "board", "log"),

        targets,

        {

            "ok": True,

            "code": "INTEGRATION_RECORDED",

            "producer": producer,

            "crew_epoch": crew_epoch,

            "event_id": f"E-{event}",

        },

        op_id=op_id,

        receipt_metadata=receipt_metadata,

    )


@_state_guard

def record_producer_integration(

    project_root: Path | str,

    agent: str,

    *,

    crew_epoch: str,

    producer: str,

    package_identity: str,

    input_source: str,

    input_source_fingerprint: str,

    resulting_source: str,

    resulting_source_fingerprint: str,

    core_ticket: str | None = None,

    dry_run: bool = False,

) -> Result:

    """Commit a structured producer integration edge (item 11)."""

    root = Path(project_root)

    now, utc = _now(), _utc_iso()

    plan = _plan_producer_integration(

        root,

        agent,

        crew_epoch=crew_epoch,

        producer=producer,

        package_identity=package_identity,

        input_source=input_source,

        input_source_fingerprint=input_source_fingerprint,

        resulting_source=resulting_source,

        resulting_source_fingerprint=resulting_source_fingerprint,

        core_ticket=core_ticket,

        now=now,

        utc=utc,

    )

    if isinstance(plan, Result):

        return plan

    if dry_run:

        return _render_plan(plan)

    return apply_plan(root, plan)


def _plan_convergence_stage(

    root: Path,

    agent: str,

    *,

    stage: str,

    verdict: str,

    detail: str = "",

    now: str = "",

    utc: str = "",

) -> OperationPlan | Result:

    """PLAN a structured canonical convergence-stage receipt (T-1003 Wave 2

    items 1/14). CONVERGE.md owns the E-I sequence; this receipt is the

    mechanical proof that one stage ran and bound the LIVE source identity at

    its execution time. Only a COMMITTED terminal chain E,F,G,H,I -- ordered,

    identity-consistent, ending at the CURRENT source -- satisfies the

    convergence verdict consumed by SC-7 and the crew gate.


    The op computes and binds the source identity itself (no caller-supplied

    identity can be fabricated); stage G (CLEAN) additionally derives its

    INPUT identity from the latest committed F receipt, so CLEAN is proven to

    run on the source the test gate and forced HUNT proved.

    """

    from .convergence import CONVERGENCE_STAGES, STAGE_NAMES, STAGE_VERDICTS


    if stage not in CONVERGENCE_STAGES:

        return _refuse(

            "VALIDATION_FAILED",

            f"convergence stage {stage!r} outside the closed E-I set {list(CONVERGENCE_STAGES)}",

        )

    allowed = STAGE_VERDICTS[stage]

    if verdict not in allowed:

        return _refuse(

            "VALIDATION_FAILED",

            f"stage {stage} verdict {verdict!r} is not a closed "

            f"{STAGE_NAMES[stage]} outcome ({', '.join(allowed)}) -- "

            "arbitrary prose is never convergence evidence",

        )

    try:

        from freshness import compute_source_identity


        ident = compute_source_identity(root)

    except Exception as exc:

        return _refuse(

            "VALIDATION_FAILED", f"cannot bind convergence stage to a source identity: {exc}"

        )

    # Р вЂ™Р’В§3/Р вЂ™Р’В§5 Conformance Closure: the canonical test gates (E/H) and the CLEAN

    # exit (G) MUST be backed by a REAL, CURRENT conformance receipt. Prose

    # `verdict: PASS` or a caller-supplied PASS is never convergence evidence,

    # so the gate helper derives satisfaction from the canonical receipt only.

    from .conformance import clean_exit_allowed, convergence_stage_satisfied


    if stage in ("E", "H"):

        ok, why = convergence_stage_satisfied(root, stage, ident)

        if not ok:

            # PERF-005: use canonical VALIDATION_FAILED code from the closed set

            return _refuse("VALIDATION_FAILED", f"convergence stage {stage}: {why}")

    if stage == "G":

        ok, why = clean_exit_allowed(root)

        if not ok:

            # PERF-005: use canonical VALIDATION_FAILED code from the closed set

            return _refuse("VALIDATION_FAILED", f"clean exit gate: {why}")

    op_id = "convergence-" + uuid4_hex()

    docs, _state, _board, log_tail = _read(root)

    meta = {

        "operation": "convergence_stage",

        "status": "COMMITTED",

        "stage": stage,

        "verdict": verdict,

        "source_head": ident.source_head,

        "source_tree_fingerprint": ident.source_tree_fingerprint,

        "detail": detail,

        "project_identity": _identity(root),

    }

    # Record-time ordered evidence (items 1/19): a stage may be recorded only

    # after its canonical predecessor exists, so the chain cannot be written

    # out of order even by an agent that ignores the sequence. E restarts are

    # legal (CONVERGE.md's F -> E loop when HUNT finds work).

    predecessor = {"F": "E", "G": "F", "H": "G", "I": "H"}

    predecessor_receipt = None

    if stage in predecessor:

        predecessor_receipt = _latest_convergence_stage(root, predecessor[stage])

        if predecessor_receipt is None:

            return _refuse(

                "VALIDATION_FAILED",

                f"stage {stage} requires a committed "

                f"{predecessor[stage]} receipt first -- the canonical "

                "sequence is E,F,G,H,I in order",

            )

    if stage == "G":

        # CLEAN input identity comes from the latest committed F receipt; the

        # resulting identity is the LIVE tree after the CLEAN mutation.

        latest_f = predecessor_receipt

        if latest_f is None:

            return _refuse(

                "VALIDATION_FAILED",

                "CLEAN requires a committed forced HUNT (F) receipt first -- "

                "CLEAN must run on the source the test gate and forced HUNT "

                "proved",

            )

        meta["input_source_head"] = (latest_f.get("receipt_metadata") or {}).get("source_head", "")

        meta["input_source_tree_fingerprint"] = (latest_f.get("receipt_metadata") or {}).get(

            "source_tree_fingerprint", ""

        )

        meta["resulting_source_head"] = ident.source_head

        meta["resulting_source_tree_fingerprint"] = ident.source_tree_fingerprint

    event, line = _event_line(

        docs,

        log_tail,

        "DEC",

        None,

        agent,

        f"convergence stage {stage} ({STAGE_NAMES[stage]}) -- {verdict}"

        + (f": {detail}" if detail else ""),

        now,

        op_id,

    )

    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"

    new_state = patch_state(

        docs["state"].text_norm,

        {

            "last_event": event,

            "updated": utc,

            "agent": agent,

        },

    )

    errors = validate_texts(

        new_state,

        docs["board"].text_norm,

        new_log,

        current_agent=agent,

        sealed_events=docs["_history"],

    )

    if errors:

        return _refuse(

            "VALIDATION_FAILED",

            "proposed convergence state fails fast validation: " + "; ".join(errors[:5]),

        )

    meta["event_id"] = f"E-{event}"

    targets = [

        *_log_targets(docs, new_log),

        _target(docs["state"], ".saipen/STATE.md", "state", new_state),

    ]

    from .journal import source_identity_dependency


    preconditions = _docs_preconditions(docs, "state", "board", "log")

    preconditions["."] = source_identity_dependency(ident)

    return build_plan(

        "convergence_stage",

        agent,

        _identity(root),

        {"operation": "convergence_stage", "stage": stage, "verdict": verdict},

        preconditions,

        targets,

        {

            "ok": True,

            "code": "CONVERGENCE_RECORDED",

            "stage": stage,

            "verdict": verdict,

            "event_id": f"E-{event}",

        },

        op_id=op_id,

        receipt_metadata=meta,

    )


@_state_guard

def record_convergence(

    project_root: Path | str,

    agent: str,

    *,

    stage: str,

    verdict: str,

    detail: str = "",

    dry_run: bool = False,

) -> Result:

    """Commit one structured canonical convergence-stage receipt.


    PUBLIC convergence operation (Wave 2 item 1): the canonical E-I sequence

    records each executed stage through THIS operation, and the read-only

    verdict in saipen_engine.convergence proves the chain is current. E2E

    acceptance must use this operation -- never direct receipt fabrication.

    """

    root = Path(project_root)

    now, utc = _now(), _utc_iso()

    plan = _plan_convergence_stage(

        root, agent, stage=stage, verdict=verdict, detail=detail, now=now, utc=utc

    )

    if isinstance(plan, Result):

        return plan

    if dry_run:

        return _render_plan(plan)

    return apply_plan(root, plan)


def _render_plan(plan: OperationPlan) -> Result:

    """Render an OperationPlan as the dry-run result. Reads nothing live,

    writes nothing."""

    expected = dict(plan.expected)

    expected["op_id"] = plan.op_id

    expected["dry_run"] = True

    expected["changed_files"] = plan.changed_files

    return Result(

        ok=True,

        code=expected.get("code", "PLANNED"),

        data=expected,

        op_id=plan.op_id,

        changed_files=plan.changed_files,

    )

@_state_guard
def restore_board_rows(project_root: Path | str, agent: str, dry_run: bool = False) -> Result:
    """Put back the pruned closed records an ACTIVE receipt still names (T-2050).

    The validator FAILed `active receipt SRC-x references missing Work T-y` on
    rows an earlier scrub moved, and nothing could act on it: the row was gone
    from the BOARD, `source recover` reported the receipts as clean, and no verb
    could re-add a record. A scrub moves whole physical lines into
    `SCRUB_EVIDENCE_ROOT`, so the row an ACTIVE receipt still pins is recoverable
    by identity -- this re-inserts exactly those lines and nothing else.

    Eligibility is not a judgement call: a row comes back only when a receipt
    that is ACTIVE right now names its ticket, or a PROMOTED future gate still
    resolves it as a slice (T-2071). A row nothing pins stays pruned, which
    keeps this a repair of a broken link rather than a reversal of the scrub. No receipt is retired, no body is edited and no field is
    reconstructed: the bytes are the ones the BOARD held.
    """
    from .intake import dangling_linked_work
    from .journal import hash_tree_dependency

    root = Path(project_root)
    now, utc = _now(), _utc_iso()
    intake_binding = hash_tree_dependency(root / ".saipen" / "intake")
    docs, state, board, log_tail = _read(root)
    if board["errors"]:
        return _refuse(
            "VALIDATION_FAILED",
            "BOARD parse error(s): " + "; ".join(board["errors"][:3]),
        )
    try:
        dangling = dangling_linked_work(root)
    except (OSError, ValueError) as exc:
        return _refuse(
            "VALIDATION_FAILED",
            f"the source receipts cannot be read, so what they pin is unknown: {exc}",
        )
    # T-2071: a PROMOTED future gate resolves its slice tickets on the BOARD,
    # so a row the gate still names is pinned exactly like a receipt's Work.
    # Without this half the retention guard could keep such a row and a row
    # already pruned before the guard existed stayed unrecoverable.
    gated = board_scrub.gated_tickets(root)
    gated_missing = sorted(gated - set(board["tickets"]))
    missing = sorted(set(dangling.values()) | set(gated_missing))
    if not missing:
        return Result(
            ok=True,
            code="NOTHING_TO_RESTORE",
            data={
                "ok": True,
                "code": "NOTHING_TO_RESTORE",
                "detail": "every record an ACTIVE source receipt or a PROMOTED future gate "
                "names is on the BOARD",
                "restored": [],
            },
        )
    try:
        recoverable = board_scrub.pruned_rows(root, missing)
    except (OSError, ValueError) as exc:
        return _refuse("VALIDATION_FAILED", f"the scrub evidence cannot be read: {exc}")
    unrecoverable = [tid for tid in missing if tid not in recoverable]
    missing = [tid for tid in missing if tid in recoverable]
    if not missing:
        return _refuse(
            "ROWS_UNRECOVERABLE",
            f"none of the {len(unrecoverable)} pinned record(s) has a pruned copy to restore: "
            + ", ".join(unrecoverable[:8])
            + (" ..." if len(unrecoverable) > 8 else ""),
            missing=unrecoverable,
        )
    board_doc = docs["board"]
    if hash_bytes(board_doc.bom + board_doc.text.encode(board_doc.encoding)) != board_doc.raw_hash:
        return _refuse(
            "VALIDATION_FAILED",
            "the BOARD does not re-encode to the bytes that were read; a restore inserts whole "
            "physical lines and refuses to rewrite anything else",
        )
    try:
        new_board_text = board_scrub.restored_board_text(
            board_doc.text, [recoverable[tid][0] for tid in missing]
        )
    except ValueError as exc:
        return _refuse("VALIDATION_FAILED", str(exc))
    # A restored record keeps its own edges: the BOARD validator resolves
    # `needs:` and the scalar reference fields on the rows that stay, so every
    # record a restored row still names has to come back with it or the restore
    # would re-create the orphan it exists to fix. The closure is the same one
    # the retention rule follows, read off the parsed rows that will exist.
    from .board import parse_board

    selected = list(missing)
    settled = False
    for _ in range(12):
        parsed = parse_board(
            board_scrub.restored_board_text(
                board_doc.text, [recoverable[tid][0] for tid in selected]
            )
        )
        named = {
            ref
            for ticket in (parsed.get("tickets") or {}).values()
            for ref in board_scrub._references(ticket, {})
            if ref not in (parsed.get("tickets") or {})
        }
        fresh = sorted(ref for ref in named if ref not in selected)
        if not fresh:
            settled = True
            break
        recoverable.update(board_scrub.pruned_rows(root, fresh))
        added = [ref for ref in fresh if ref in recoverable]
        unrecoverable.extend(
            ref for ref in fresh if ref not in recoverable and ref not in unrecoverable
        )
        if not added:
            settled = True
            break
        selected.extend(added)
    if not settled:
        return _refuse(
            "VALIDATION_FAILED",
            "the reference closure of the restored records did not settle; nothing is restored",
        )
    missing = sorted(selected)
    rows = [recoverable[tid][0] for tid in missing]
    evidence_paths = sorted({recoverable[tid][1] for tid in missing})
    new_board_text = board_scrub.restored_board_text(board_doc.text, rows)
    new_board_bytes = board_doc.bom + new_board_text.encode(board_doc.encoding)
    new_board_norm = new_board_text.replace("\r\n", "\n").replace("\r", "\n")
    restored_bytes = len(new_board_bytes) - len(
        board_doc.bom + board_doc.text.encode(board_doc.encoding)
    )
    op_id = "board-restore-" + uuid4_hex()
    event, line = _event_line(
        docs,
        log_tail,
        "DEC",
        None,
        agent,
        _actor_provenance(
            state,
            agent,
            f"BOARD rows restored -- {len(missing)} pruned closed record(s) still named by "
            f"an ACTIVE source receipt or a PROMOTED future gate re-inserted verbatim "
            f"({restored_bytes} bytes) from "
            + ", ".join(evidence_paths[:3])
            + (" ..." if len(evidence_paths) > 3 else ""),
        ),
        now,
        op_id,
    )
    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"
    new_state = patch_state(
        docs["state"].text_norm,
        {
            "last_event": event,
            "updated": utc,
            "agent": _seat_agent(state, board_doc.text_norm, agent),
        },
    )
    errors = validate_texts(
        new_state,
        new_board_norm,
        new_log,
        current_agent=agent,
        sealed_events=docs["_history"],
    )
    if errors:
        return _refuse(
            "VALIDATION_FAILED",
            "proposed BOARD restore fails fast validation: " + "; ".join(errors[:5]),
        )
    preconditions = _docs_preconditions(docs, "state", "board", "log")
    preconditions[".saipen/intake"] = intake_binding
    if gated:
        # The promotion ledger is now one of the inputs that admitted these
        # rows; a plan must never apply against a different gate set.
        preconditions[board_scrub.FUTURE_INDEX] = hash_bytes(
            (root / board_scrub.FUTURE_INDEX).read_bytes()
        )
    for path in evidence_paths:
        preconditions[path] = hash_bytes((root / path).read_bytes())
    plan = build_plan(
        "restore_board_rows",
        agent,
        _identity(root),
        {"operation": "restore_board_rows", "agent": agent},
        preconditions,
        [
            *_log_targets(docs, new_log),
            TargetPlan(
                ".saipen/BOARD.md",
                "board",
                new_board_bytes,
                board_doc.raw_hash,
                hash_bytes(new_board_bytes),
            ),
            _target(docs["state"], ".saipen/STATE.md", "state", new_state),
        ],
        {
            "ok": True,
            "code": "BOARD_ROWS_RESTORED",
            "event_id": f"E-{event}",
            "restored": list(missing),
            "restored_records": len(missing),
            "unrecoverable": unrecoverable,
            "restored_bytes": restored_bytes,
            "evidence_paths": evidence_paths,
            "board_bytes_before": len(new_board_bytes) - restored_bytes,
            "board_bytes_after": len(new_board_bytes),
        },
        op_id=op_id,
    )
    if dry_run:
        return _render_plan(plan)
    return apply_plan(root, plan)
def reconcile_source_index(project_root: Path | str, agent: str, receipt_ids=None, dry_run: bool = False) -> Result:
    """Re-register intake-index authority from archived bundles on disk (T-2051).

    The validator FAILed `BOARD Work T-x references missing source receipt
    SRC-y` for receipts whose complete bundle still sat in
    `.saipen/archive/source/`. The index had lost the entry; the evidence had
    not. `source recover` cannot help (no row moved), a retirement cannot help
    (the receipt is not retired, it is archived and closed), and the finding
    therefore sat at ENGINEERING_REQUIRED forever.

    Eligibility is proof, not judgement: an id is re-registered only when the
    canonical reader can verify the whole bundle and derive the tombstone from
    it. Ids without a proven bundle stay unresolved and are reported with the
    exact missing carrier, which is the terminal blocker the evidence deserves.
    """
    import json as _json

    from . import source_reindex
    from .journal import hash_tree_dependency

    root = Path(project_root)
    now, utc = _now(), _utc_iso()
    intake_binding = hash_tree_dependency(root / ".saipen" / "intake")
    docs, state, board, log_tail = _read(root)
    if board["errors"]:
        return _refuse(
            "VALIDATION_FAILED",
            "BOARD parse error(s): " + "; ".join(board["errors"][:3]),
        )
    report = source_reindex.plan(root)
    if not report.get("ok"):
        return _refuse("VALIDATION_FAILED", report.get("detail") or "the plan is unreadable")
    _writable_states = (
        source_reindex.RECOVERABLE_STATES
        + source_reindex.ALLOCATOR_REPAIR_STATES
        + (source_reindex.SEED_HEAD_ARCHIVED,)
    )
    recoverable = {
        entry["receipt_id"]: entry
        for entry in report.get("entries") or ()
        if entry.get("state") in _writable_states
    }
    no_evidence = {
        entry["receipt_id"]: entry
        for entry in report.get("entries") or ()
        if entry.get("state") not in _writable_states
    }
    if receipt_ids:
        requested_ids = sorted({str(item) for item in receipt_ids})
        rejected = [item for item in requested_ids if item not in recoverable]
        if rejected:
            return _refuse(
                "SOURCE_INDEX_UNRECOVERABLE",
                "no proven archived bundle for "
                + ", ".join(rejected[:6])
                + (" ..." if len(rejected) > 6 else "")
                + ": "
                + "; ".join(
                    f"{item}: {no_evidence[item]['missing_proof']}"
                    for item in rejected[:3]
                    if item in no_evidence
                ),
                unrecoverable=rejected,
            )
    else:
        requested_ids = sorted(recoverable)
    if not requested_ids and not (report.get("allocator") or {}).get("lagging"):
        return Result(
            ok=True,
            code="NOTHING_TO_RECONCILE",
            data={
                "ok": True,
                "code": "NOTHING_TO_RECONCILE",
                "detail": "every BOARD-named receipt is already resolvable from the index",
                "reconciled": [],
                "no_evidence": {
                    item: entry["missing_proof"] for item, entry in no_evidence.items()
                },
            },
        )
    index_rel = ".saipen/intake/index.json"
    try:
        current = (root / index_rel).read_bytes()
        index = _json.loads(current.decode("utf-8-sig"))
    except (OSError, ValueError) as exc:
        return _refuse("VALIDATION_FAILED", f"the intake index cannot be read: {exc}")
    canonical = (
        _json.dumps(index, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    ).encode("utf-8")
    if canonical != current:
        return _refuse(
            "VALIDATION_FAILED",
            "the intake index does not round-trip to the bytes on disk, so adding a record "
            "would rewrite unrelated ones; nothing is written",
        )
    tombstones = index.get("tombstones")
    if not isinstance(tombstones, dict):
        return _refuse("VALIDATION_FAILED", "the intake index has no tombstone surface")
    active = index.get("active") or {}
    if not isinstance(active, dict):
        return _refuse("VALIDATION_FAILED", "the intake index has no active surface")
    # T-1610: an ACTIVE entry whose proven terminal record is a retirement
    # (ACTIVE_RETIRED) or a seed-regressed head over a proven closed bundle
    # (SEED_HEAD_ARCHIVED) is consumed by the same journaled move; every
    # other ACTIVE id stays the refusal it always was.
    consumed_active: list[str] = []
    resumed: list[str] = []
    for receipt_id in requested_ids:
        entry_state = recoverable[receipt_id].get("state")
        if entry_state in (
            source_reindex.ACTIVE_RETIRED,
            source_reindex.SEED_HEAD_ARCHIVED,
        ):
            if receipt_id in active:
                consumed_active.append(receipt_id)
            tombstones[receipt_id] = recoverable[receipt_id]["tombstone"]
            continue
        if receipt_id in active:
            return _refuse(
                "VALIDATION_FAILED",
                f"{receipt_id} is ACTIVE, not an index gap; nothing is written",
            )
        if receipt_id in tombstones:
            # Resumable: a previous run registered the projection but not its
            # carrier, so the same bundle finishes the pair instead of the run
            # refusing a state it produced itself. Drift is the other half-state:
            # the carrier survived close-time and the projection did not, and the
            # planner only marks that when the carrier itself was verified.
            if tombstones[receipt_id] != recoverable[receipt_id]["tombstone"]:
                if not recoverable[receipt_id].get("carrier_present"):
                    return _refuse(
                        "VALIDATION_FAILED",
                        f"{receipt_id} is already registered and disagrees with its archived "
                        "bundle; nothing is written",
                    )
                resumed.append(receipt_id)
                tombstones[receipt_id] = recoverable[receipt_id]["tombstone"]
                continue
            resumed.append(receipt_id)
            continue
        tombstones[receipt_id] = recoverable[receipt_id]["tombstone"]
    for receipt_id in consumed_active:
        active.pop(receipt_id, None)
    # T-1610: registering ids past a lagging allocator without raising it
    # would leave the index refusing every subsequent read -- the exact
    # trap the SRC-161 close fell into. Raise next_id above every id this
    # transaction registers, in the same journaled index write.
    allocator_before = source_reindex.allocator_lag(index)
    highest_written = allocator_before["highest_registered"]
    for receipt_id in requested_ids:
        try:
            highest_written = max(highest_written, int(str(receipt_id).split("-", 1)[1]))
        except (IndexError, ValueError):
            continue
    allocator_after = allocator_before["next_id"]
    if not isinstance(allocator_after, int) or isinstance(allocator_after, bool):
        allocator_after = 1
    allocator_after = max(allocator_after, highest_written + 1)
    index["next_id"] = allocator_after
    new_bytes = (
        _json.dumps(index, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    ).encode("utf-8")
    op_id = "source-reindex-" + uuid4_hex()
    event, line = _event_line(
        docs,
        log_tail,
        "DEC",
        None,
        agent,
        _actor_provenance(
            state,
            agent,
            f"source index reconciled -- {len(requested_ids)} bundle(s) re-registered "
            f"from bytes on disk ({', '.join(requested_ids[:6])}"
            + (" ..." if len(requested_ids) > 6 else "")
            + f") after the index lost them; allocator next_id "
            f"{allocator_before['next_id']} -> {allocator_after}; "
            f"consumed active projections: {', '.join(consumed_active) or 'none'}",
        ),
        now,
        op_id,
    )
    new_log = docs["log"].text_norm.rstrip("\n") + "\n" + line + "\n"
    new_state = patch_state(
        docs["state"].text_norm,
        {
            "last_event": event,
            "updated": utc,
            "agent": _seat_agent(state, docs["board"].text_norm, agent),
        },
    )
    errors = validate_texts(
        new_state,
        docs["board"].text_norm,
        new_log,
        current_agent=agent,
        sealed_events=docs["_history"],
    )
    if errors:
        return _refuse(
            "VALIDATION_FAILED",
            "proposed index reconciliation fails fast validation: " + "; ".join(errors[:5]),
        )
    preconditions = _docs_preconditions(docs, "state", "board", "log")
    preconditions[index_rel] = hash_bytes(current)
    preconditions[".saipen/intake"] = intake_binding
    # The index projection is not the record: each tombstone also has a carrier
    # file, and the validator refuses a projection whose carrier disagrees with
    # it. Both are written in the same plan so a crash cannot leave the pair
    # half-registered.
    tombstone_targets: list[TargetPlan] = []
    for receipt_id in requested_ids:
        entry = recoverable[receipt_id]
        # Retire-first bundles prove themselves under archive/retired/, never
        # archive/source/; bind whichever carrier actually proved the record.
        meta_rel = (
            f".saipen/archive/retired/{receipt_id}.meta.json"
            if entry.get("state") in source_reindex.ALLOCATOR_REPAIR_STATES
            else f".saipen/archive/source/{receipt_id}.meta.json"
        )
        meta_path = root / meta_rel
        if meta_path.is_file():
            preconditions[meta_rel] = hash_bytes(meta_path.read_bytes())
        tomb_rel = f".saipen/intake/tombstones/{receipt_id}.json"
        tomb_bytes = (
            _json.dumps(
                entry["tombstone"], indent=2, sort_keys=True, ensure_ascii=False
            )
            + "\n"
        ).encode("utf-8")
        if (root / tomb_rel).exists():
            if (root / tomb_rel).read_bytes() != tomb_bytes:
                return _refuse(
                    "VALIDATION_FAILED",
                    f"{tomb_rel} already exists and differs from the derived record; nothing is written",
                )
            continue
        preconditions[tomb_rel] = MISSING_FILE_DEPENDENCY
        tombstone_targets.append(
            TargetPlan(tomb_rel, "generic", tomb_bytes, "", hash_bytes(tomb_bytes))
        )
    plan = build_plan(
        "reconcile_source_index",
        agent,
        _identity(root),
        {"operation": "reconcile_source_index", "agent": agent, "receipts": list(requested_ids)},
        preconditions,
        [
            *_log_targets(docs, new_log),
            *(
                [
                    TargetPlan(
                        index_rel,
                        "generic",
                        new_bytes,
                        hash_bytes(current),
                        hash_bytes(new_bytes),
                    )
                ]
                if new_bytes != current
                else []
            ),
            *tombstone_targets,
            _target(docs["state"], ".saipen/STATE.md", "state", new_state),
        ],
        {
            "ok": True,
            "code": "SOURCE_INDEX_RECONCILED",
            "event_id": f"E-{event}",
            "reconciled": list(requested_ids),
            "reconciled_count": len(requested_ids),
            "resumed": resumed,
            "consumed_active": consumed_active,
            "allocator_before": allocator_before,
            "next_id_after": allocator_after,
            "carriers_written": [target.path for target in tombstone_targets],
            "no_evidence": {
                item: entry["missing_proof"] for item, entry in no_evidence.items()
            },
            "index_bytes_before": len(current),
            "index_bytes_after": len(new_bytes),
        },
        op_id=op_id,
    )
    if dry_run:
        return _render_plan(plan)
    return apply_plan(root, plan)
