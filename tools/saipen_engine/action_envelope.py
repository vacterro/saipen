"""The typed machine action for a routed continuation (SRC-475 R003 / T-2309).

The agent-facing route payload used to carry one free-form `action` string.
A machine dispatcher then had to parse that string, reconstruct long commands
and guess whether the text was a command, a refusal or an observation -- the
SAIHANDOFF XIII incident. This module is the ONE producer of the structured
sibling: a closed `kind`, an EXACT registered `operation`, structured
`arguments`, the bound `project_ref`, the resolved `authority_ref` (when the
route spends one) and the `continuation_ref` naming the objective the action
continues.

T-2309 closed the missing half of the contract. `kind` says what family the
action belongs to; it never said which operation. `saipen recover inspect
op-3` and `saipen recover resolve op-3` both classified as `recovery` with
`{"operation_ids": ["op-3"]}`, and `saipen status`/`saipen next` were one
`observe` with empty arguments -- a dispatcher could only tell them apart by
parsing `diagnostic_command`, which is exactly what the machine interface must
never require. Every executable action therefore carries an `operation` id
from `OPERATIONS`, its own closed argument vocabulary, an explicit
`semantics` (observation / mutation / agent-execution) and its
`authority_required` token. An unregistered command stays `diagnostic-only`.

The free-form command stays beside it as `diagnostic_command`: readable, never
the machine interface, and never executed by scanning response text. A
diagnostic string is not an authorization grant. `dispatch_action` consumes
only the typed fields, revalidates the project reference and the operation's
current applicability before any effect, and never treats a standing-policy
reference as blanket authorization.

SAIHANDOFF XVIII closed the gap between that claim and the bytes: the
dispatcher now validates the supported schema, the family/semantics/authority
tokens against the registry, each argument against its exact grammar, and the
two cross-field identities (the operation-set digest and singular/plural id
agreement) BEFORE any effect. A mutation must also be applicable per the
canonical owner: a resolve settles only an operation the journal reports as
CONFLICT, and only with a resolution class that owner published as safe. The
long `--adopt-legacy` command from the original incident is registered as its
own exact operation; it stays operator-owned (`operator-decision`) and is
never an automatic successor, because adoption fabricates an allocation event
that the operator alone may create. The canonical recovery owner
(`reconcile_protocol_state(..., adopt_legacy=...)`) remains its executor.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

#: The envelope schema this module produces and the only one a dispatcher
#: accepts. A value outside it is a typed refusal before any effect: a future
#: producer's new field semantics are never guessed by an older executor.
SCHEMA_VERSION = 2

#: The closed action vocabulary. A route outside it reports `unclassified` and
#: keeps its command diagnostic-only -- an unknown shape is never promoted to
#: a machine action by guessing.
KINDS = frozenset({
    "continue_work",
    "recovery",
    "audit_ingest",
    "ticket_lifecycle",
    "improve",
    "observe",
    "future_gate",
    "stop",
    "unclassified",
})

#: Explicit semantics, never inferred at dispatch time. `observation` reads;
#: `mutation` may write canonical state; `agent-execution` is a phase
#: instruction the acting agent performs (the host starts/continues a turn).
SEMANTICS = frozenset({"observation", "mutation", "agent-execution"})

#: Closed authority vocabulary. `none` means the operation needs no separate
#: grant beyond project access; every other token names the ONE authority the
#: dispatcher must re-establish before effects. `captured-policy` is not a
#: blanket pass: it says the operation consumes an existing captured policy,
#: and `authority_ref` only NAMES it.
AUTHORITIES = frozenset({
    "none",
    "work-claim",
    "operator-decision",
    "receipt-authority",
    "captured-policy",
})

_OP_ID = r"[A-Za-z0-9][A-Za-z0-9._-]*"
_RESOLUTION = r"[a-z_]+"

#: The registry. Order matters only where one pattern is a prefix of another;
#: every pattern is `fullmatch`ed, so prefixes cannot silently win. Each entry
#: declares the exact operation id, its family, semantics, arguments, and the
#: authority the dispatcher revalidates. Adding a route without adding an entry
#: keeps it diagnostic-only on purpose.
OPERATIONS: dict[str, dict] = {
    "continue.phase": {
        "kind": "continue_work",
        "semantics": "agent-execution",
        "pattern": r"PHASE (?P<phase>SCOUT|BUILD|VERIFY|REVIEW|SHIP) (?P<ticket>T-\d+)",
        "args": frozenset({"ticket", "phase", "load_path"}),
        "required": frozenset({"ticket", "phase"}),
        "authority": "work-claim",
    },
    "continue.route": {
        "kind": "continue_work",
        "semantics": "agent-execution",
        "pattern": r"saipen continue",
        "args": frozenset(),
        "required": frozenset(),
        "authority": "work-claim",
    },
    "crew.run": {
        "kind": "continue_work",
        "semantics": "agent-execution",
        "pattern": r"saipen crew",
        "args": frozenset(),
        "required": frozenset(),
        "authority": "none",
    },
    "markhunt.run": {
        "kind": "continue_work",
        "semantics": "agent-execution",
        "pattern": r"saipen markhunt",
        "args": frozenset(),
        "required": frozenset(),
        "authority": "none",
    },
    "recover.inspect": {
        "kind": "recovery",
        "semantics": "observation",
        "pattern": rf"saipen recover inspect (?P<operation_id>{_OP_ID})",
        "args": frozenset({"operation_ids", "operation_id", "operation_set_sha256"}),
        "required": frozenset({"operation_id"}),
        "authority": "none",
    },
    "recover.resolve": {
        "kind": "recovery",
        "semantics": "mutation",
        "pattern": (
            rf"saipen recover resolve (?P<operation_id>{_OP_ID})"
            rf"(?: --resolution (?P<resolution>{_RESOLUTION}))?"
        ),
        "args": frozenset(
            {"operation_ids", "operation_id", "operation_set_sha256", "resolution"}
        ),
        "required": frozenset({"operation_id"}),
        "authority": "operator-decision",
    },
    "recover.run": {
        "kind": "recovery",
        "semantics": "mutation",
        "pattern": r"saipen recover",
        "args": frozenset({"operation_ids", "operation_set_sha256"}),
        "required": frozenset(),
        "authority": "none",
    },
    # SAIHANDOFF XVIII: the long recovery command from the original incident
    # (`saipen recover --adopt-legacy T-1,T-2,...`) now has an EXACT typed
    # shape. It stays operator-owned on purpose: adoption fabricates an
    # allocation event that never existed, so it is surfaced by the recovery
    # owner as a decision the operator makes, never an automatic successor.
    # Registering it keeps the diagnostic string out of the machine interface
    # while preserving the human boundary; the canonical recovery owner
    # (`reconcile_protocol_state(..., adopt_legacy=...)`) remains the executor.
    "recover.adopt_legacy": {
        "kind": "recovery",
        "semantics": "mutation",
        "pattern": r"saipen recover --adopt-legacy (?P<tickets>T-\d+(?:,T-\d+)*)",
        "args": frozenset({"operation_ids", "operation_set_sha256"}),
        "required": frozenset({"operation_ids"}),
        "authority": "operator-decision",
    },
    "audit.ingest": {
        "kind": "audit_ingest",
        "semantics": "mutation",
        "pattern": r"saipen audit ingest",
        "args": frozenset({"receipt"}),
        "required": frozenset(),
        "authority": "receipt-authority",
    },
    "audit.status": {
        "kind": "observe",
        "semantics": "observation",
        "pattern": r"saipen audit status",
        "args": frozenset(),
        "required": frozenset(),
        "authority": "none",
    },
    "ticket.claim": {
        "kind": "ticket_lifecycle",
        "semantics": "mutation",
        "pattern": r"saipen claim (?P<ticket>T-\d+)",
        "args": frozenset({"ticket"}),
        "required": frozenset({"ticket"}),
        "authority": "operator-decision",
    },
    "work.start_receipt": {
        "kind": "ticket_lifecycle",
        "semantics": "mutation",
        "pattern": r"saipen start --receipt (?P<receipt>SRC-\d+)",
        "args": frozenset({"receipt"}),
        "required": frozenset({"receipt"}),
        "authority": "receipt-authority",
    },
    "source.status": {
        "kind": "observe",
        "semantics": "observation",
        "pattern": r"saipen source status",
        "args": frozenset(),
        "required": frozenset(),
        "authority": "none",
    },
    "source.appends": {
        "kind": "observe",
        "semantics": "observation",
        "pattern": r"saipen source appends",
        "args": frozenset(),
        "required": frozenset(),
        "authority": "none",
    },
    "source.apply_append": {
        "kind": "ticket_lifecycle",
        "semantics": "mutation",
        "pattern": r"saipen source apply-append (?P<receipt>SRC-\d+)",
        "args": frozenset({"receipt"}),
        "required": frozenset({"receipt"}),
        "authority": "receipt-authority",
    },
    "improve.run": {
        "kind": "improve",
        "semantics": "mutation",
        "pattern": r"saipen improve",
        "args": frozenset(),
        "required": frozenset(),
        "authority": "none",
    },
    "future.refresh": {
        "kind": "future_gate",
        "semantics": "mutation",
        "pattern": r"saipen future refresh",
        "args": frozenset(),
        "required": frozenset(),
        "authority": "none",
    },
    "future.status": {
        "kind": "future_gate",
        "semantics": "observation",
        "pattern": r"saipen future status",
        "args": frozenset(),
        "required": frozenset(),
        "authority": "none",
    },
    "future.refine": {
        "kind": "future_gate",
        "semantics": "mutation",
        "pattern": r"saipen future refine (?P<gate_id>FG-\d+)",
        "args": frozenset({"gate_id"}),
        "required": frozenset({"gate_id"}),
        "authority": "none",
    },
    "future.promote": {
        "kind": "future_gate",
        "semantics": "mutation",
        "pattern": r"saipen future promote (?P<gate_id>FG-\d+)",
        "args": frozenset({"gate_id"}),
        "required": frozenset({"gate_id"}),
        "authority": "operator-decision",
    },
    "validate.run": {
        "kind": "observe",
        "semantics": "observation",
        "pattern": r"saipen validate",
        "args": frozenset(),
        "required": frozenset(),
        "authority": "none",
    },
    "status.read": {
        "kind": "observe",
        "semantics": "observation",
        "pattern": r"saipen status",
        "args": frozenset(),
        "required": frozenset(),
        "authority": "none",
    },
    "next.read": {
        "kind": "observe",
        "semantics": "observation",
        "pattern": r"saipen next",
        "args": frozenset(),
        "required": frozenset(),
        "authority": "none",
    },
    "brief.read": {
        "kind": "observe",
        "semantics": "observation",
        "pattern": r"saipen brief",
        "args": frozenset(),
        "required": frozenset(),
        "authority": "none",
    },
    "stop": {
        "kind": "stop",
        "semantics": "observation",
        "pattern": r"",
        "args": frozenset(),
        "required": frozenset(),
        "authority": "none",
    },
}

_FUTURE_KIND_OPERATIONS = {
    "FUTURE_GATE_REFRESH": "future.refresh",
    # The router publishes the long form; the short form is kept so an older
    # or hand-built route cannot fall to `unclassified` on a spelling.
    "FUTURE_GATE_REFINEMENT": "future.refine",
    "FUTURE_GATE_REFINE": "future.refine",
    "FUTURE_GATE_PROMOTION": "future.promote",
    "FUTURE_GATE_PROMOTE": "future.promote",
}

#: Engine-owned operations `dispatch_action` can actually execute. Everything
#: else is validated and handed to its real owner (a host turn, an agent phase),
#: never guessed at here.
EXECUTABLE = frozenset({"recover.inspect", "recover.resolve"})

_COMPILED = {
    operation: re.compile(spec["pattern"])
    for operation, spec in OPERATIONS.items()
    if spec["pattern"]
}

#: The closed grammar of every argument value. An argument whose bytes do not
#: match its declared shape is not "roughly the same command" -- it is a
#: different action, and a dispatcher that guessed would execute it as one.
_ARGUMENT_PATTERN = {
    "operation_id": re.compile(_OP_ID),
    "ticket": re.compile(r"T-\d+"),
    "phase": re.compile(r"SCOUT|BUILD|VERIFY|REVIEW|SHIP"),
    "receipt": re.compile(r"SRC-\d+"),
    "gate_id": re.compile(r"FG-\d+"),
    "resolution": re.compile(r"accept_live|replan|reconcile"),
    "operation_set_sha256": re.compile(r"ops:[0-9a-f]{64}"),
}
_OP_SET_DIGEST_ARG = "operation_set_sha256"
_OP_IDS_ARG = "operation_ids"
_OP_ID_ARG = "operation_id"


def _argument_problems(arguments: dict, spec: dict, operation: str) -> list[str]:
    """Every declared argument against its exact grammar, plus the two
    cross-field identities a single-field check cannot see:

    - a supplied operation-set digest must be the digest of the supplied ids;
    - the singular `operation_id` and the plural `operation_ids` must name the
      same single operation, or the action is not two operations but one
      ambiguous one (never executable).
    """
    problems: list[str] = []
    for key, value in arguments.items():
        if key == _OP_IDS_ARG:
            if not isinstance(value, list) or not value:
                problems.append("argument 'operation_ids' must be a non-empty list of strings")
                continue
            if not all(isinstance(item, str) for item in value):
                problems.append("argument 'operation_ids' must be a list of strings")
                continue
            operation_pattern = _ARGUMENT_PATTERN["operation_id"]
            bad = [item for item in value if not operation_pattern.fullmatch(item)]
            if bad:
                problems.append(
                    "argument 'operation_ids' carries a non-operation id: "
                    + ", ".join(sorted(bad))
                )
            if len(set(value)) != len(value):
                problems.append("argument 'operation_ids' carries a duplicate id")
            continue
        if not isinstance(value, str):
            problems.append(f"argument {key!r} must be a string")
            continue
        pattern = _ARGUMENT_PATTERN.get(key)
        if pattern is not None and not pattern.fullmatch(value):
            problems.append(f"argument {key!r} is outside its exact grammar: {value!r}")
        if key == "load_path" and any(ch in value for ch in ("\x00", "\n", "\r")):
            problems.append("argument 'load_path' must name one path, not a command line")
    ids = arguments.get(_OP_IDS_ARG)
    if isinstance(ids, list):
        digest = arguments.get(_OP_SET_DIGEST_ARG)
        expected = _operation_set_digest([str(item) for item in ids])
        if digest is None:
            problems.append(
                "argument 'operation_ids' must be bound by operation_set_sha256"
            )
        elif digest != expected:
            problems.append(
                "argument 'operation_set_sha256' does not bind the supplied operation ids"
            )
        single = arguments.get(_OP_ID_ARG)
        if single is not None and [single] != [str(item) for item in ids]:
            problems.append(
                "operation_id and operation_ids name different operations"
            )
    elif _OP_SET_DIGEST_ARG in arguments:
        problems.append(
            "argument 'operation_set_sha256' is present without operation_ids"
        )
    return problems


def resolve_operation(routed: dict) -> tuple[str | None, dict]:
    """The exact registered operation for this route, or (None, {}).

    The explicit `action_kind` is consulted only where it names an exact
    operation (the future-gate family). A bare family name is not an operation:
    `recovery` alone cannot tell inspect from resolve, which is the defect this
    function exists to end.
    """
    explicit = str(routed.get("action_kind") or "").strip()
    if explicit in _FUTURE_KIND_OPERATIONS:
        return _FUTURE_KIND_OPERATIONS[explicit], {}
    action = " ".join(str(routed.get("action") or "").split())
    if not action:
        return ("stop", {}) if not explicit or explicit == "stop" else (None, {})
    for operation, pattern in _COMPILED.items():
        match = pattern.fullmatch(action)
        if match is not None:
            return operation, match.groupdict()
    return None, {}


def _operation_set_digest(operation_ids: list[str]) -> str:
    digest = hashlib.sha256()
    for item in sorted(operation_ids):
        digest.update(item.encode("utf-8", "surrogateescape") + b"\n")
    return "ops:" + digest.hexdigest()


def _project_ref(root: Path | str) -> str | None:
    from .paths import project_identity

    try:
        return str(project_identity(Path(root)))
    except Exception:  # a reference never invents identity
        return None


def _authority_ref(root: Path | str) -> str | None:
    """The effective standing policy the route may spend, if one is captured.

    Only an EXISTING captured policy is named; nothing here grants authority
    or invents a record. When no policy is effective the field is None and the
    route's own refusal carries the missing decision. T-2309: this is a
    REFERENCE. `authority_required` on the envelope names what the operation
    needs; the presence of this value never satisfies that requirement.
    """
    from .history_retention import standing_policy

    try:
        policy = standing_policy(Path(root))
    except Exception:  # a reference never raises
        return None
    if not isinstance(policy, dict):
        return None
    capsule = policy.get("authority", {}).get("capsule_sha256")
    if capsule:
        return f"standing-policy:{capsule}"
    return None


def _ambiguous_operation(operation: str, spec: dict, parsed: dict, routed: dict, ticket) -> bool:
    """True when the typed fields disagree about which operation this is.

    A route that names one op id in its action and a different/oversized set in
    `op_ids` is not two operations -- it is one ambiguous action. It never
    reaches a machine executor; the diagnostic command stays readable.
    """
    if operation in {"recover.inspect", "recover.resolve"}:
        expected = [str(parsed.get("operation_id") or "")]
    elif operation == "recover.adopt_legacy":
        expected = [
            item for item in str(parsed.get("tickets") or "").split(",") if item
        ]
    else:
        return False
    declared = routed.get("op_ids")
    if declared is None:
        return False
    if not isinstance(declared, list):
        return True
    return [str(item) for item in declared] != expected


def build_action(
    project_root: Path | str,
    routed: dict,
    *,
    ticket: str | None = None,
    load_path: str | None = None,
) -> dict:
    """The structured action for one routed continuation.

    `arguments` carries only what the named operation declares: the exact
    operation id, continuation ticket/phase, the protocol module to read, the
    receipt, or the operation ids a recovery route names. A large recovery set
    is bound by `operation_set_sha256` rather than a retyped count. When the
    typed fields disagree, the whole action degrades to `unclassified` +
    `diagnostic-only`: ambiguity is never resolved by guessing.
    """
    root = Path(project_root)
    operation, parsed = resolve_operation(routed)
    ambiguous = operation is not None and _ambiguous_operation(
        operation, OPERATIONS[operation], parsed, routed, ticket
    )
    if ambiguous:
        operation, parsed = None, {}
    spec = OPERATIONS.get(operation or "")
    kind = spec["kind"] if spec else "unclassified"
    if operation is None:
        explicit = str(routed.get("action_kind") or "").strip()
        kind = explicit if explicit in KINDS else "unclassified"
    action = str(routed.get("action") or "") or None
    arguments: dict = {}
    if spec is not None:
        allowed = spec["args"]
        for key, value in parsed.items():
            if key in allowed and value is not None:
                arguments[key] = str(value)
        if "ticket" in allowed and ticket:
            arguments.setdefault("ticket", str(ticket))
        if "load_path" in allowed and load_path:
            arguments["load_path"] = str(load_path)
        receipt = routed.get("receipt")
        if "receipt" in allowed and receipt:
            arguments.setdefault("receipt", str(receipt))
        op_ids = routed.get("op_ids")
        if isinstance(op_ids, list) and op_ids and "operation_ids" in allowed:
            ids = [str(item) for item in op_ids]
            arguments["operation_ids"] = ids
            arguments["operation_set_sha256"] = _operation_set_digest(ids)
        if operation == "recover.adopt_legacy":
            # The route spells the ids as one comma-joined operand. The typed
            # field is the exact id list, and the digest binds it so a machine
            # never retypes or truncates the long original command.
            ids = [item for item in str(parsed.get("tickets") or "").split(",") if item]
            if ids:
                arguments["operation_ids"] = ids
                arguments["operation_set_sha256"] = _operation_set_digest(ids)
    envelope = {
        "schema": SCHEMA_VERSION,
        "kind": kind,
        "operation": operation,
        "semantics": spec["semantics"] if spec else None,
        "arguments": arguments,
        "authority_required": spec["authority"] if spec else None,
        "project_ref": _project_ref(root),
        "authority_ref": _authority_ref(root),
        "continuation_ref": str(ticket) if ticket else None,
        # Readable, never the machine interface.
        "diagnostic_command": action,
        "execution": "canonical-operation" if operation else "diagnostic-only",
    }
    return envelope


def _validate_arguments(envelope: dict, spec: dict, operation: str) -> list[str]:
    arguments = envelope.get("arguments")
    if not isinstance(arguments, dict):
        return ["arguments must be an object"]
    unexpected = set(arguments) - set(spec["args"])
    if unexpected:
        return [f"unexpected argument(s): {', '.join(sorted(unexpected))}"]
    missing = set(spec["required"]) - set(arguments)
    if missing:
        return [f"missing required argument(s): {', '.join(sorted(missing))}"]
    return _argument_problems(arguments, spec, operation)


def _envelope_problems(envelope: dict, operation: str, spec: dict) -> list[str]:
    """Every envelope-level field that must agree with the registry.

    These are the fields a dispatcher would otherwise trust because the
    producer wrote them: the schema, the family, the semantics, and the
    authority token. A mismatch is not a cosmetic difference -- it means the
    envelope describes an action the registry does not contain.
    """
    problems: list[str] = []
    if envelope.get("schema") != SCHEMA_VERSION:
        problems.append(
            f"schema {envelope.get('schema')!r} is not the supported schema {SCHEMA_VERSION}"
        )
    if envelope.get("kind") != spec["kind"]:
        problems.append(
            f"kind {envelope.get('kind')!r} disagrees with operation {operation!r}"
        )
    if envelope.get("semantics") != spec["semantics"]:
        problems.append(
            f"semantics {envelope.get('semantics')!r} disagrees with operation {operation!r}"
        )
    if envelope.get("authority_required") != spec["authority"]:
        problems.append(
            f"authority_required {envelope.get('authority_required')!r} disagrees "
            f"with operation {operation!r}"
        )
    continuation = envelope.get("continuation_ref")
    if continuation is not None and (
        not isinstance(continuation, str) or not re.fullmatch(r"T-\d+", continuation)
    ):
        problems.append("continuation_ref must be a ticket id or None")
    return problems


def dispatch_action(project_root: Path | str, envelope: dict, *, agent: str = "saipen") -> dict:
    """Validate and dispatch ONE typed action without reading its diagnostic text.

    The envelope is the only input. A dispatcher that had to parse
    `diagnostic_command` would recreate the defect this contract removes, so
    that field is never consulted -- tampering with it cannot change what
    executes (T-2309 regression).

    Revalidated before any effect:

    - the schema and the exact registered operation;
    - `project_ref` against the live project identity (a stale or wrong-project
      envelope refuses before touching anything);
    - the operation's own argument vocabulary and required keys;
    - current applicability: a resolve action on an op that is already RESOLVED
      replays idempotently, and any other status is left to the canonical
      operation's own refusal.

    Authority is never assumed: the result carries `authority_required`, and
    the canonical owner performs its own applicable checks. A captured
    `authority_ref` is a reference, not a grant for every operation.
    """
    root = Path(project_root)
    if not isinstance(envelope, dict):
        return {
            "ok": False,
            "code": "INVALID_ACTION",
            "detail": "action envelope must be an object",
        }
    if envelope.get("schema") != SCHEMA_VERSION:
        return {
            "ok": False,
            "code": "ACTION_SCHEMA_UNSUPPORTED",
            "detail": (
                f"the envelope schema {envelope.get('schema')!r} is not the supported "
                f"schema {SCHEMA_VERSION}; refusing before any effect"
            ),
            "schema": envelope.get("schema"),
        }
    operation = envelope.get("operation")
    if not isinstance(operation, str) or operation not in OPERATIONS:
        return {
            "ok": False,
            "code": "UNKNOWN_OPERATION",
            "detail": "the envelope names no registered operation; it is diagnostic-only",
            "operation": operation,
        }
    spec = OPERATIONS[operation]
    if envelope.get("execution") != "canonical-operation":
        return {
            "ok": False,
            "code": "DIAGNOSTIC_ONLY",
            "detail": "the envelope is not an executable canonical operation",
            "operation": operation,
        }
    expected_project = _project_ref(root)
    if not expected_project or str(envelope.get("project_ref") or "") != expected_project:
        return {
            "ok": False,
            "code": "ACTION_WRONG_PROJECT",
            "detail": "the action was resolved for another project; refusing to execute it here",
            "operation": operation,
        }
    envelope_problems = _envelope_problems(envelope, operation, spec)
    if envelope_problems:
        return {
            "ok": False,
            "code": "INVALID_ACTION",
            "operation": operation,
            "problems": envelope_problems,
        }
    # `authority_ref` is a REFERENCE, never a grant: a supplied value must name
    # the live captured policy exactly. A forged or stale reference is refused
    # before effects instead of being echoed back as if it authorized anything.
    supplied_authority = envelope.get("authority_ref")
    if supplied_authority is not None and str(supplied_authority) != str(_authority_ref(root)):
        return {
            "ok": False,
            "code": "ACTION_AUTHORITY_REFERENCE_UNKNOWN",
            "detail": (
                "the envelope names an authority reference this project does not "
                "hold; a reference is not an authorization grant"
            ),
            "operation": operation,
        }
    problems = _validate_arguments(envelope, spec, operation)
    if problems:
        return {
            "ok": False,
            "code": "INVALID_ACTION_ARGUMENTS",
            "operation": operation,
            "problems": problems,
        }
    arguments = dict(envelope["arguments"])
    base = {
        "operation": operation,
        "semantics": spec["semantics"],
        "authority_required": spec["authority"],
    }
    if operation not in EXECUTABLE:
        # Validated and typed; the host/agent owns the effect. This is not a
        # successful execution and never reports one.
        return {
            **base,
            "ok": True,
            "code": "HOST_DISPATCH_REQUIRED",
            "dispatched": False,
            "arguments": arguments,
        }
    from . import journal

    op_id = arguments["operation_id"]
    if operation == "recover.inspect":
        result = journal.inspect_op(root, op_id)
        return {
            **base,
            "ok": bool(result.get("ok")),
            "code": result.get("code") or "OBSERVED",
            "dispatched": True,
            "result": result,
        }
    # A resolve is a MUTATION. Its applicability and every safe resolution
    # class are decided by the canonical journal owner BEFORE this dispatcher
    # asks it to settle anything: a non-CONFLICT operation has no eligible
    # effect, and a resolution the owner did not publish as safe is refused.
    inspected = journal.inspect_op(root, op_id)
    if not inspected.get("ok"):
        return {
            **base,
            "ok": False,
            "code": inspected.get("code") or "TICKET_NOT_FOUND",
            "dispatched": True,
            "result": inspected,
        }
    if inspected.get("status") == "RESOLVED":
        return {
            **base,
            "ok": True,
            "code": "ALREADY_APPLIED",
            "dispatched": True,
            "result": inspected,
        }
    if inspected.get("status") != "CONFLICT":
        return {
            **base,
            "ok": False,
            "code": "ACTION_NOT_APPLICABLE",
            "detail": "the operation is not in a state this action may settle",
            "operation_status": inspected.get("status"),
            "dispatched": True,
            "result": inspected,
        }
    safe_classes = inspected.get("safe_resolution_classes") or []
    resolution = arguments.get("resolution") or journal.RESOLUTION_ACCEPT_LIVE
    if resolution not in safe_classes:
        return {
            **base,
            "ok": False,
            "code": "ACTION_RESOLUTION_NOT_APPLICABLE",
            "detail": (
                f"resolution {resolution!r} is not one the canonical owner "
                f"published as safe for this conflict"
            ),
            "safe_resolution_classes": list(safe_classes),
            "dispatched": True,
            "result": inspected,
        }
    result = journal.resolve_conflict(root, op_id, resolution, agent)
    return {
        **base,
        "ok": bool(result.get("ok")),
        "code": result.get("code") or ("RESOLVED" if result.get("ok") else "REFUSED"),
        # The applicable authority for routine conflict settlement IS the
        # canonical conflict state the journal owner just reported; the
        # envelope never supplies it.
        "authority_basis": "canonical-conflict-applicability",
        "dispatched": True,
        "result": result,
    }
