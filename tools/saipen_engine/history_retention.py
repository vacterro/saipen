"""Owner-authorized history retirement: accept a proven gap, keep operating.

The measured deadlock (SAIHANDOFF 30.11.26, operator decision): the operator
intentionally retired obsolete historical artifacts. The active LOG then began
at E-24928 whose parent E-24927 lived in a sealed segment that no longer
exists, and *every* canonical mutation refused HISTORY_LEDGER_CORRUPT -- the
project could not record the very work that repairs the recorder. A missing
historical administrative record is not a product defect, a security failure
or an authorization change; it is an explicit, owner-accepted retention
boundary, and the protocol must be able to say so truthfully.

This module owns that boundary and nothing else:

* It never fabricates an event, never rewrites a surviving line and never
  reopens history for rewriting. The surviving ledger stays byte-identical.
* Acceptance is a compact durable RECORD under
  ``.saipen/recovery/history-retention/`` bound to the project lineage, the
  exact accepted edges (child E-ID -> missing parent E-ID), the observed
  ledger damage, the operator authority receipt and the acceptance time.
* Only the exact accepted parent edges are excused. Duplicate E-IDs,
  out-of-order events, illegal lines, non-decreasing parents and every class
  this module did not name stay fully armed -- acceptance is not a ledger
  amnesty.
* Acceptance is idempotent: a second run over the same gap answers
  ALREADY_ACCEPTED and writes nothing. A record that is malformed, tampered
  with, bound to another lineage, or names an edge the ledger does not
  actually have is ignored (fail-closed).
* The record write is atomic (single temp-file rename) and needs no journal,
  no writer lock and no complete-ledger read: the repair path must not depend
  on the machinery it exists to repair (bootstrap independence).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

from .result import Result


import threading as _threading
import time as _time

_FENCE_THREAD_LOCKS: dict[str, _threading.Lock] = {}
_FENCE_THREAD_GUARD = _threading.Lock()
#: A fence hold is one record write (milliseconds). The cross-process wait
#: is bounded like every SAIPEN lock: contention outliving the budget is a
#: loud refusal, never an unbounded hang on the repair path.
_FENCE_WAIT_BUDGET_S = 10.0


class _PolicyFenceBusy(PermissionError):
    """The policy fence stayed held past its bounded wait."""


class _PolicyFence:
    """One home's policy fence: in-process thread lock + OS file lock.

    ``FileWriterLock`` refuses at once when the same process already holds
    the reservation (waiting cannot free a same-process holder), so threads
    serialize on a plain threading lock first; distinct processes poll the
    non-blocking OS lock within one bounded deadline, mirroring
    ``WriterLock._os_lock_bounded``.
    """

    def __init__(self, home: Path | str) -> None:
        self._home = Path(home)
        key = os.path.normcase(str(self._home.resolve()))
        with _FENCE_THREAD_GUARD:
            self._thread_lock = _FENCE_THREAD_LOCKS.setdefault(key, _threading.Lock())
        self._file_lock = None

    def __enter__(self) -> "_PolicyFence":
        from .lock import FileLockBusy, FileWriterLock

        self._thread_lock.acquire()
        try:
            deadline = _time.monotonic() + _FENCE_WAIT_BUDGET_S
            while True:
                try:
                    lock = FileWriterLock(
                        self._home / RETENTION_REL / POLICY_LOCK_FILE,
                        self._home,
                        blocking=False,
                    )
                    lock.acquire()
                    self._file_lock = lock
                    return self
                except FileLockBusy:
                    remaining = deadline - _time.monotonic()
                    if remaining <= 0:
                        raise _PolicyFenceBusy(
                            f"retention policy fence busy for {self._home}"
                        ) from None
                    _time.sleep(min(0.02, remaining))
        except BaseException:
            self._thread_lock.release()
            raise

    def __exit__(self, *exc) -> None:
        try:
            if self._file_lock is not None:
                self._file_lock.release()
                self._file_lock = None
        finally:
            self._thread_lock.release()


def _policy_fence(home: Path | str) -> _PolicyFence:
    """The one lock serializing policy reads-that-spend and policy writes.

    The project home's fence covers project-scope records; the bound home's
    fence covers fleet records. ``accept`` holds the fences of every home
    ``standing_policy`` consults, deepest first (the order the lookup reads
    them is not a lock order; a fixed deepest-first order cannot deadlock
    against the single-fence writer ``establish_standing_policy``). This is
    a leaf file lock -- it never takes the project writer lock, so the
    bootstrap-independence invariant above still holds.
    """
    return _PolicyFence(home)


def _effective_homes(root: Path | str) -> list[Path]:
    """Homes in LOCK order (deepest first): bound home, then the project."""
    homes = _policy_homes(root)
    return list(reversed(homes))

RETENTION_REL = ".saipen/recovery/history-retention"
SCHEMA_VERSION = 1
KIND = "history-retention-acceptance"
POLICY_KIND = "history-retention-standing-policy"
#: One durable policy document per home; writing a new one supersedes the old
#: (correct precedence and revocation without a second platform).
POLICY_FILE = "policy.json"
#: The closed capsule kind the operator's standing-policy decision travels
#: as through `saipen authority capture` (SAIHANDOFF VI F01: a STRUCTURED
#: trusted binding, never a natural-language marker scan over prose).
POLICY_CAPSULE_KIND = "saipen-standing-retention-policy"
#: The read states of one home's policy document (SAIHANDOFF VI F04):
#: ABSENT (no document: the lookup continues), VALID (a digest- and
#: identity-sound grant or revocation tombstone), INVALID (damaged,
#: tampered, misplaced or unbound: the lookup STOPS -- a damaged local
#: configuration must never silently expose the broader fleet default).
POLICY_ABSENT = "absent"
POLICY_VALID = "valid"
POLICY_INVALID = "invalid"
_POLICY_FIELDS = {
    "schema_version", "kind", "scope", "revoked", "established_at",
    "established_by", "permitted_classes", "identity", "authority",
    "note", "supersedes", "record_sha256",
}

#: The exact ledger error this module may excuse. Everything else is left to
#: the reader that produced it.
MISSING_PARENT_RE = re.compile(r"^E-(\d+) parent E-(\d+) does not exist in the ledger$")

#: Authority is a captured operator receipt, never free prose.
RECEIPT_RE = re.compile(r"^SRC-\d+$")

ACCEPTED_CODE = "HISTORY_LOSS_ACCEPTED"
ALREADY_CODE = "ALREADY_ACCEPTED"
#: The fence that makes authorization and its spend atomic: every writer of
#: the effective policy (establish/revoke) and every spender of it (accept)
#: serializes on this one lock, so a revocation can never land between the
#: spender's check and its write (REC-001).
POLICY_LOCK_FILE = "policy.lock"
NO_GAP_CODE = "NO_HISTORY_GAP"
REFUSED_CODE = "HISTORY_NOT_ACCEPTABLE"
AUTHORITY_CODE = "AUTHORITY_REQUIRED"
IDENTITY_CODE = "PROJECT_IDENTITY_MISSING"

#: The canonical advertised route for the operator's acceptance decision.
#: One owner: reconcile prints it, the router gates on it, continuation
#: matches its own refusal against it (T-2280 / SRC-461).
ACCEPTANCE_ROUTE = "saipen recover accept-history-loss --authority <captured SRC-###>"

#: The class identifiers a standing policy may permit. ``missing-parent-edge``
#: is the pure retired parent gap; ``retired-range-adoption`` is the direct
#: consequence of an accepted retired range -- a BOARD record whose provenance
#: was lost with the range (T-2280 / SAIHANDOFF V F02: the observed AUDAPACK
#: RECONCILE_REAUTH_REQUIRED was exactly this class, not the ledger gap).
POLICY_CLASSES = ("missing-parent-edge", "retired-range-adoption", "source-body-loss")

#: SELF-HEAL-01 (SRC-494, operator decision 2026-12-11): lost administrative
#: history is never an operator obligation. With no VALID operator record the
#: protocol's own default applies and permits every retention class above, so
#: a pure gap is retired automatically, recorded once, and work continues.
#: An operator who wants the old ceremony writes a project/fleet REVOCATION
#: (`saipen recover standing-policy ... revoke`): an explicit decision still
#: wins. Retention never excuses duplicate/out-of-order/illegal events, and it
#: is not a security or authorization gate.
PROTOCOL_DEFAULT_REF = "builtin:protocol-default"


def protocol_default_policy() -> dict:
    """The built-in self-healing retention policy (SELF-HEAL-01)."""
    record = {
        "schema_version": SCHEMA_VERSION,
        "kind": POLICY_KIND,
        "scope": "protocol",
        "revoked": False,
        "permitted_classes": list(POLICY_CLASSES),
        "established_by": "saipen-protocol",
        "note": (
            "SELF-HEAL-01: lost administrative history is retired automatically; "
            "surviving history is never rewritten and no event is fabricated"
        ),
    }
    record["record_sha256"] = _record_digest(record)
    record["record_path"] = PROTOCOL_DEFAULT_REF
    return record


def parse_policy_capsule(text: str) -> dict:
    """The operator's standing-policy decision as ONE closed JSON grammar.

    SAIHANDOFF VI F01: establishment authority is this capsule -- exact JSON
    with a closed field set, not a keyword scan over prose. A handoff about a
    folder icon, an unrelated receipt or free text cannot parse as a grant.

    Fields:
      kind                exactly POLICY_CAPSULE_KIND
      schema_version      exactly 1
      decision            "grant" or "revoke"
      scope               "project" or "fleet"
      permitted_classes   non-empty subset of POLICY_CLASSES (grant only;
                          a revoke carries none)
      statement           the operator's own words, non-empty, bounded
      basis               {"document": <name>, "sha256": <64-hex>} -- the
                          operator document the decision descends from, kept
                          as audit provenance (never re-parsed for authority)
    """
    from .goal_authority import parse_capsule

    value = parse_capsule(text)
    if (
        set(value)
        - {"kind", "schema_version", "decision", "scope",
           "permitted_classes", "statement", "basis"}
        or value.get("kind") != POLICY_CAPSULE_KIND
        or value.get("schema_version") != 1
        or value.get("decision") not in ("grant", "revoke")
        or value.get("scope") not in ("project", "fleet")
        or not isinstance(value.get("statement"), str)
        or not value["statement"].strip()
        or len(value["statement"]) > 65536
    ):
        raise ValueError("not a standing retention policy capsule")
    classes = value.get("permitted_classes")
    if value["decision"] == "grant":
        if (
            not isinstance(classes, list)
            or not classes
            or any(str(item) not in POLICY_CLASSES for item in classes)
            or len(set(classes)) != len(classes)
        ):
            raise ValueError("a policy grant names its permitted classes exactly")
    elif classes:
        raise ValueError("a policy revocation names no permitted classes")
    basis = value.get("basis")
    if (
        not isinstance(basis, dict)
        or set(basis) != {"document", "sha256"}
        or not isinstance(basis["document"], str)
        or not basis["document"].strip()
        or len(basis["document"]) > 512
        or re.fullmatch(r"[0-9a-f]{64}", str(basis["sha256"])) is None
    ):
        raise ValueError("a policy decision carries its operator document basis")
    return value


def policy_capsule_problem(text: str) -> str | None:
    try:
        parse_policy_capsule(text)
    except (ValueError, TypeError) as exc:
        return str(exc)
    return None


def _home_identity(home: Path) -> dict | None:
    """The STABLE identity of one home (SAIHANDOFF VI F02).

    Existing identity machinery only, never a parallel system: the home's own
    project lineage when it carries IDENTITY.md; else the machine-runtime
    registration root when the home is one of its generations (stable across
    generation replacement -- A10); else the resolved path (a disposable home
    in a hermetic test). `None` only when the path cannot be resolved at all.
    """
    try:
        resolved = Path(home).resolve()
    except (OSError, ValueError):
        return None
    lineage = _lineage(resolved)
    if lineage:
        return {"kind": "home_lineage", "value": lineage}
    try:
        from .machine_runtime import default_root, read_registration, runtime_home

        root = default_root()
        registration = read_registration(root)
        if root is not None and registration is not None:
            current = runtime_home(root, registration)
            if current is not None and current.resolve() == resolved:
                return {"kind": "machine_root", "value": str(Path(root).resolve())}
    except (OSError, ValueError, ImportError):
        pass
    return {"kind": "home_path", "value": str(resolved)}


def _persisted_home(root: Path) -> Path | None:
    """The home THIS project is bound to (STATE.saipen_home), or None.

    The pointer follows the machine-runtime registration exactly like the
    identity gate (T-1743 / T-2280 SS11): a stale generation pointer resolves
    to the CURRENT generation instead of dying with the pruned one.
    """
    try:
        text = (root / ".saipen" / "STATE.md").read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None
    match = re.search(r'^saipen_home:\s*"?([^"\n]+)"?\s*$', text, re.MULTILINE)
    if match is None:
        return None
    value = match.group(1).strip()
    if not value:
        return None
    try:
        from .state import is_absolute_home

        if not is_absolute_home(value):
            return None
        from .machine_runtime import current_generation_for

        return current_generation_for(value) or Path(value)
    except (OSError, ValueError, ImportError):
        return Path(value)


def _policy_homes(root: Path) -> list[Path]:
    """The standing-policy lookup order for one project (T-2280 / SRC-461).

    1. The project's own retention directory (a specific operator policy
       beats the fleet default, and a project-scope REVOCATION shadows the
       fleet grant -- revocation is a decision, not a hole).
    2. The home the project is BOUND to (STATE.saipen_home, generation
       pointer followed): that is where a consumer finds the operator's
       fleet policy -- the protocol home for a repo-bound consumer, the
       installed machine runtime for an installed one (SS13 / SAIHANDOFF V
       F06: never the protocol repository's private intake).
    3. Only a project with NO home binding falls back to the running
       engine's own tree.
    """
    from .state import running_home

    project = Path(root)
    homes = [project]
    bound = _persisted_home(project)
    if bound is not None:
        try:
            bound = bound.resolve()
        except (OSError, ValueError):
            pass
        homes.append(bound)
    else:
        try:
            homes.append(Path(running_home()).resolve())
        except (OSError, TypeError):
            pass
    unique: list[Path] = []
    for home in homes:
        try:
            resolved = Path(home).resolve()
        except (OSError, ValueError):
            continue
        if resolved not in unique:
            unique.append(resolved)
    return unique


def _policy_is_valid(record: object) -> bool:
    """The STRUCTURAL validity of one policy record: closed fields, digest,
    classes, authority shape. Identity is judged by the reader (it binds the
    reading project/home), never by the stored bytes alone."""
    if not isinstance(record, dict):
        return False
    if set(record) - _POLICY_FIELDS or record.get("kind") != POLICY_KIND:
        return False
    if record.get("schema_version") != SCHEMA_VERSION:
        return False
    if str(record.get("record_sha256") or "") != _record_digest(record):
        return False
    identity = record.get("identity")
    if not isinstance(identity, dict) or set(identity) != {"kind", "value"}:
        return False
    if identity.get("kind") not in (
        "project_lineage", "home_lineage", "machine_root", "home_path",
    ):
        return False
    if not isinstance(identity.get("value"), str) or not identity["value"].strip():
        return False
    authority = record.get("authority")
    if (
        not isinstance(authority, dict)
        or not {"capsule_sha256", "basis"} <= set(authority)
        or re.fullmatch(r"[0-9a-f]{64}", str(authority.get("capsule_sha256") or "")) is None
        or not isinstance(authority.get("basis"), dict)
        or set(authority["basis"]) != {"document", "sha256"}
        or re.fullmatch(r"[0-9a-f]{64}", str(authority["basis"].get("sha256") or "")) is None
        or "receipt" in authority
        and (RECEIPT_RE.match(str(authority["receipt"])) is None)
    ):
        return False
    if record.get("revoked") is True:
        return True  # a sound tombstone: readable, but authorizes nothing
    classes = record.get("permitted_classes")
    if not isinstance(classes, list) or not classes:
        return False
    if any(str(item) not in POLICY_CLASSES for item in classes):
        return False
    return True


def read_policy(
    home: Path | str, *, project_lineage: str | None = None
) -> tuple[str, dict | None]:
    """One home's policy document as ``(state, record)`` (SAIHANDOFF VI F04).

    ``project_lineage`` is supplied ONLY by the project-directory lookup; the
    home lookup passes ``None`` and judges fleet records against the home's
    own stable identity. A record is VALID when structurally sound AND its
    identity binding matches the reading context -- so a policy copied to an
    unrelated project (A04), a misplaced scope or a foreign lineage reads
    INVALID, and INVALID stops the lookup chain: a damaged local
    configuration can never silently expose the broader fleet default.
    """
    path = Path(home) / RETENTION_REL / POLICY_FILE
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return POLICY_ABSENT, None
    except (OSError, ValueError):
        return POLICY_INVALID, None
    try:
        record = json.loads(raw)
    except ValueError:
        return POLICY_INVALID, None
    if not _policy_is_valid(record):
        return POLICY_INVALID, None
    scope = record.get("scope")
    identity = record.get("identity") or {}
    if scope == "project":
        if project_lineage is None or identity.get("kind") != "project_lineage":
            return POLICY_INVALID, None
        if identity.get("value") != project_lineage:
            return POLICY_INVALID, None
    elif scope == "fleet":
        home_identity = _home_identity(Path(home))
        if home_identity is None or identity != home_identity:
            return POLICY_INVALID, None
    else:
        return POLICY_INVALID, None
    record["record_path"] = (Path(RETENTION_REL) / POLICY_FILE).as_posix()
    return POLICY_VALID, record


def standing_policy(root: Path | str) -> dict | None:
    """The effective standing retention policy for THIS project.

    Precedence: the project's own VALID record (grant or revocation
    tombstone), then the bound home's fleet record, then the protocol's
    built-in default (SELF-HEAL-01), which applies only when NO operator
    record exists anywhere. An INVALID operator record fails closed (None): a
    damaged explicit operator decision -- e.g. a revocation -- is never read
    as permission.
    """
    project = Path(root)
    lineage = _lineage(project)
    for home in _policy_homes(project):
        state, record = read_policy(home, project_lineage=lineage)
        if state == POLICY_VALID:
            return record
        if state == POLICY_INVALID:
            return None
    return protocol_default_policy()


def self_heal_history(project_root: Path | str, errors: list[str], agent: str = "saipen-self-heal") -> bool:
    """Retire a PURE missing-parent gap inline; True when the ledger is excused.

    SELF-HEAL-01: the write gate calls this before refusing. Only when every
    error is a real retired parent edge and the effective policy permits the
    class does it write the one atomic retention record; any other damage, a
    revocation, or a failed write returns False and the caller refuses as
    before. No archaeology: the gap is recorded, never reconstructed.
    """
    edges, other = classify_errors(list(errors))
    if other or not edges:
        return False
    try:
        policy = standing_policy(project_root)
        if not policy_permits(policy, "missing-parent-edge"):
            return False
        return bool(accept(project_root, agent, authority_policy=policy).ok)
    except Exception:  # noqa: BLE001 - self-heal never turns a refusal into a crash
        return False


def standing_policy_observation(root: Path | str) -> dict:
    """The bounded diagnostic a refusal names when no policy is effective."""
    project = Path(root)
    lineage = _lineage(project)
    levels = []
    for home in _policy_homes(project):
        state, record = read_policy(home, project_lineage=lineage)
        levels.append(
            {
                "home": str(home),
                "state": state,
                **(
                    {"scope": record.get("scope"), "revoked": record.get("revoked")}
                    if record is not None
                    else {}
                ),
            }
        )
        if state != POLICY_ABSENT:
            break
    return {"levels": levels, "effective": standing_policy(project) is not None}


def policy_permits(policy: dict | None, *classes: str) -> bool:
    """True when the effective policy explicitly permits every named class."""
    if not isinstance(policy, dict) or policy.get("revoked") is True:
        return False
    permitted = policy.get("permitted_classes")
    if not isinstance(permitted, list):
        return False
    return all(str(item) in permitted for item in classes)


def _policy_authority_capsule(
    root: Path, authority_file: str | None, authority: str | None
) -> tuple[str | None, dict, str | None]:
    """The establishment authority: a parsed policy capsule, or a refusal.

    SAIHANDOFF VI F01: `--authority-file` names the capsule document; the
    `--authority SRC-###` route reads the CAPTURED receipt's stored body. Both
    must parse as the closed capsule grammar -- a marker-bearing handoff about
    anything else is refused, and so is a captured-but-unrelated receipt
    (A02/A03).
    """
    capsule_text: str | None = None
    receipt: str | None = None
    witness_kind: str | None = None
    if authority_file:
        try:
            raw = Path(authority_file).expanduser().read_bytes()
        except OSError as exc:
            return None, {}, f"authority capsule file is unreadable: {exc}"
        if not raw or len(raw) > 1024 * 1024:
            return None, {}, "authority capsule file is empty or larger than 1 MiB"
        try:
            capsule_text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None, {}, "authority capsule must be exact UTF-8 bytes"
    elif authority:
        problem = _authority_problem(root, authority)
        if problem is not None:
            return None, {}, problem
        from . import intake
        from . import operator_task

        found = intake.read_body(root, authority)
        if not isinstance(found, dict) or not found.get("ok"):
            return None, {}, f"{authority} has no readable original body"
        capsule_text = found.get("body")
        receipt = authority
        # SAIHANDOFF VII Wave C: a captured receipt proves the bytes EXIST,
        # not who carried them. The capture's own witness is the origin
        # record: a receipt whose text arrived as the agent's own words
        # (model-supplied) is exactly the structurally-valid-but-unauthorized
        # capsule the review names, and it must not arm a standing policy.
        # The operator's channels -- a launcher-declared carrier, a met
        # transport obligation, or a broker-sealed host ingress -- stay good.
        try:
            meta = json.loads(
                (root / ".saipen" / "intake" / "active" / f"{authority}.meta.json").read_text(
                    encoding="utf-8"
                )
            )
        except (OSError, ValueError):
            return None, {}, (
                f"{authority}'s capture record is unreadable, so its origin cannot be proved"
            )
        provenance = meta.get("request_provenance") or {}
        witness_kind = str(provenance.get("witness") or "")
        if witness_kind in ("", operator_task.WITNESS_MODEL):
            return None, {}, (
                f"{authority} was captured as model-supplied text: a standing "
                "retention policy needs the operator's own channel (a "
                "launcher-declared task carrier or a broker-sealed host "
                "ingress), never the agent's words in the operator's grammar"
            )
    else:
        return None, {}, (
            "a standing policy needs the operator's structured decision: "
            "capture the policy capsule (`saipen authority capture --file "
            "<capsule.json>`) and pass it with `--authority-file <capsule>` "
            "or `--authority SRC-###`"
        )
    problem = policy_capsule_problem(capsule_text)
    if problem is not None:
        return None, {}, (
            "the authority does not parse as a standing retention policy "
            f"capsule: {problem} -- an unrelated handoff or receipt cannot "
            "establish retention authority"
        )
    channel = "captured-receipt" if receipt else "operator-file"
    return capsule_text, {
        "receipt": receipt,
        "channel": channel,
        "origin_witness": witness_kind,
    }, None


def establish_standing_policy(
    root: Path | str,
    agent: str,
    *,
    authority_file: str | None = None,
    authority: str | None = None,
    scope: str = "project",
    revoke: bool = False,
    dry_run: bool = False,
) -> Result:
    """Capture the operator's standing retention policy ONCE, durably.

    The trusted channel is the CLOSED policy capsule (SAIHANDOFF VI F01):
    exact JSON the operator supplied, captured through the existing authority
    machinery, never a keyword scan. The record written here is what
    ``standing_policy`` later reads -- so the policy survives restart,
    intake archival and ticket closure (F05), is bound to the identity of
    the project (lineage) or the fleet home (stable installation identity,
    generation-proof -- F02/A10), and can only be replaced or revoked
    through the SAME capsule authority (F03/A06).

    ``scope="fleet"`` writes the HOME's policy -- the home the project is
    BOUND to (STATE.saipen_home), the home every consumer of that install
    resolves through ``standing_policy``; when no binding exists, the
    running engine's own tree. ``scope="project"`` writes the project's
    own, which shadows the fleet default. ``revoke`` requires a revoke
    capsule: a general mutable capability is not authority to alter the
    operator's persistent policy. A revoke may replace a DAMAGED record
    (fail-safe: the tombstone authorizes nothing); a grant over a damaged
    record is refused until the operator revokes it -- tampering stays
    loud instead of silently superseded.
    """
    home = Path(root)
    target = home
    if scope == "fleet":
        bound = _persisted_home(home)
        if bound is None:
            from .state import running_home

            bound = Path(running_home()).resolve()
        target = bound
    elif scope != "project":
        return Result(
            ok=False,
            code=AUTHORITY_CODE,
            message=f"scope must be 'project' or 'fleet', never {scope!r}",
        )

    capsule_text, extra_authority, problem = _policy_authority_capsule(
        home, authority_file, authority
    )
    if problem is not None:
        return Result(ok=False, code=AUTHORITY_CODE, message=problem)
    capsule = parse_policy_capsule(capsule_text)
    if revoke and capsule.get("decision") != "revoke":
        return Result(
            ok=False,
            code=AUTHORITY_CODE,
            message="revocation needs a revoke capsule; a grant cannot revoke",
        )
    if not revoke and capsule.get("decision") != "grant":
        return Result(
            ok=False,
            code=AUTHORITY_CODE,
            message="establishment needs a grant capsule; a revoke grants nothing",
        )
    if capsule.get("scope") != scope:
        return Result(
            ok=False,
            code=AUTHORITY_CODE,
            message=(
                f"the capsule authorizes scope {capsule.get('scope')!r}, not "
                f"{scope!r}; the decision's scope and the target must agree"
            ),
        )

    identity: dict
    if scope == "project":
        lineage = _lineage(home)
        if not lineage:
            return Result(
                ok=False,
                code=IDENTITY_CODE,
                message=(
                    "the project has no readable canonical lineage; a project "
                    "policy must be bound to an identity, never to a path"
                ),
            )
        identity = {"kind": "project_lineage", "value": lineage}
    else:
        home_identity = _home_identity(target)
        if home_identity is None:
            return Result(
                ok=False,
                code=IDENTITY_CODE,
                message="the fleet home has no resolvable stable identity",
            )
        identity = home_identity

    state, existing = read_policy(
        target, project_lineage=_lineage(home) if scope == "project" else None
    )
    if (
        not revoke
        and state == POLICY_VALID
        and existing is not None
        and not existing.get("revoked")
    ):
        return Result(
            ok=False,
            code="POLICY_ALREADY_ESTABLISHED",
            message=(
                "this home already carries an effective standing policy "
                f"({existing.get('record_path')}); revoke it first to replace it"
            ),
            data={"existing_policy": existing.get("record_path")},
        )
    if not revoke and state == POLICY_INVALID:
        return Result(
            ok=False,
            code="POLICY_INVALID",
            message=(
                "this home carries a DAMAGED policy record; a damaged record "
                "is not silently superseded -- revoke it first with a revoke "
                "capsule, then establish the new policy"
            ),
        )

    record = {
        "schema_version": SCHEMA_VERSION,
        "kind": POLICY_KIND,
        "scope": scope,
        "revoked": bool(revoke),
        "established_at": _utc_now(),
        "established_by": agent,
        "permitted_classes": [] if revoke else list(capsule["permitted_classes"]),
        "identity": identity,
        "authority": {
            "capsule_sha256": hashlib.sha256(capsule_text.encode("utf-8")).hexdigest(),
            "basis": capsule["basis"],
            **({"receipt": extra_authority["receipt"]} if extra_authority.get("receipt") else {}),
            "channel": extra_authority.get("channel") or "operator-file",
            **(
                {"origin_witness": extra_authority["origin_witness"]}
                if extra_authority.get("origin_witness")
                else {}
            ),
        },
        "note": (
            "operator standing policy: the named administrative recovery "
            "classes are pre-authorized; per-gap acceptance still records "
            "its exact boundary and fabricates nothing"
            if not revoke
            else "operator revocation: the standing policy authorizes nothing "
            "from this point; per-gap operator decisions apply again"
        ),
    }
    if existing is not None:
        record["supersedes"] = existing.get("record_sha256")
    record["record_sha256"] = _record_digest(record)
    payload = _record_bytes(record)
    path = target / RETENTION_REL / POLICY_FILE

    if dry_run:
        return Result(
            ok=True,
            code="POLICY_PLANNED",
            message=f"would write {path}; nothing was written",
            data={
                "planned_record": str(path),
                "record_sha256": record["record_sha256"],
            },
        )
    # REC-001 fence: the policy write serializes with every spend in
    # accept(), so a revocation can never interleave between a spender's
    # authorization check and its retention-record write. The record above
    # was built from the state read before this fence; re-reading that state
    # inside it would need the whole establishment rebuilt, so instead the
    # write itself is fenced and accept() re-reads the effective policy
    # inside the same fence before spending -- the ordering is atomic.
    try:
        with _policy_fence(target):
            _atomic_write(path, payload)
    except OSError as exc:
        return Result(
            ok=False,
            code="RETENTION_WRITE_FAILED",
            message=f"cannot write the standing policy record: {exc}",
        )
    return Result(
        ok=True,
        code="POLICY_REVOKED" if revoke else "STANDING_POLICY_ESTABLISHED",
        message=(
            f"revoked the standing retention policy of this {scope}"
            if revoke
            else (
                "captured the operator's standing retention policy for this "
                f"{scope}: {', '.join(record['permitted_classes'])} are "
                "pre-authorized recovery classes"
            )
        ),
        data={
            "record": (Path(RETENTION_REL) / POLICY_FILE).as_posix(),
            "record_sha256": record["record_sha256"],
            "scope": scope,
            "permitted_classes": record["permitted_classes"],
        },
    )


def _record_bytes(record: dict) -> bytes:
    return (json.dumps(record, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _record_digest(record: dict) -> str:
    """Digest over every PERSISTED field except the digest itself.

    `record_path` is a read-side annotation added after validation (the file
    the record was loaded from); it is never on disk, so it must never enter
    the digest or a loaded record could not reproduce its own identity."""
    body = {
        key: value
        for key, value in record.items()
        if key not in ("record_sha256", "record_path")
    }
    return hashlib.sha256(_record_bytes(body)).hexdigest()


def _edges_from_record(record: dict) -> frozenset[tuple[int, int]]:
    edges: set[tuple[int, int]] = set()
    for item in record.get("accepted_edges") or ():
        try:
            edges.add((int(item["child"]), int(item["parent"])))
        except (KeyError, TypeError, ValueError):
            return frozenset()
    return frozenset(edges)


def _lineage(root: Path) -> str | None:
    from .paths import project_lineage_identity

    try:
        return project_lineage_identity(root)
    except (OSError, ValueError):
        return None


def _record_is_valid(root: Path, record: object) -> bool:
    """A record proves acceptance only when every binding holds."""
    if not isinstance(record, dict):
        return False
    if record.get("schema_version") != SCHEMA_VERSION or record.get("kind") != KIND:
        return False
    lineage = _lineage(root)
    if not lineage or record.get("project_lineage") != lineage:
        return False
    if str(record.get("record_sha256") or "") != _record_digest(record):
        return False
    if not _edges_from_record(record) and not isinstance(record.get("retired_before"), int):
        # A record must prove SOMETHING: exact retired edges, or at least the
        # retired range boundary (a boundary-only re-anchor leaves no edge).
        return False
    authority = record.get("authority")
    file_name = record.get("authority_file")
    file_sha = record.get("authority_sha256")
    receipt_ok = isinstance(authority, str) and bool(RECEIPT_RE.match(authority))
    file_ok = (
        isinstance(file_name, str)
        and bool(file_name.strip())
        and isinstance(file_sha, str)
        and re.fullmatch(r"[0-9a-f]{64}", file_sha) is not None
    )
    # T-2280 / SAIHANDOFF V F04: the third authority form -- the operator's
    # standing policy record, bound by its own digest. The acceptance pins the
    # policy identity that authorized it; a later revocation is prospective
    # and never reopens an acceptance that was legitimate when made.
    policy_sha = record.get("authority_policy")
    policy_ok = (
        isinstance(policy_sha, str)
        and re.fullmatch(r"[0-9a-f]{64}", policy_sha) is not None
    )
    if not (receipt_ok or file_ok or policy_ok):
        return False
    return True


def read_records(root: Path | str) -> list[dict]:
    """Every VALID acceptance record for this project, newest last.

    Unreadable, malformed, tampered or foreign-lineage records are skipped:
    an unprovable claim is not an acceptance and the ledger gap stays armed.
    """
    base = Path(root) / RETENTION_REL
    try:
        names = sorted(p.name for p in base.iterdir() if p.suffix == ".json")
    except (FileNotFoundError, NotADirectoryError, OSError):
        return []
    records: list[dict] = []
    for name in names:
        path = base / name
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if _record_is_valid(Path(root), record):
            record["record_path"] = (Path(RETENTION_REL) / name).as_posix()
            records.append(record)
    return records


def accepted_edges(root: Path | str) -> frozenset[tuple[int, int]]:
    """The exact child->missing-parent edges this project has accepted."""
    edges: set[tuple[int, int]] = set()
    for record in read_records(root):
        edges |= _edges_from_record(record)
    return frozenset(edges)


def retired_before(root: Path | str) -> int | None:
    """The newest accepted retention boundary: every id BELOW it may be gone.

    A retention record states the smallest surviving event at acceptance time,
    so anything below it is inside the owner-accepted retired range. Records
    are operator-authorized, so the union is the max boundary; a project with
    no record has no retired range at all.
    """
    bounds = [
        record.get("retired_before")
        for record in read_records(root)
        if isinstance(record.get("retired_before"), int)
    ]
    return max(bounds) if bounds else None


def is_retired_event(root: Path | str, event_id: int | None) -> bool:
    """True when ``event_id`` falls inside an accepted retired range."""
    if event_id is None:
        return False
    boundary = retired_before(root)
    return boundary is not None and int(event_id) < int(boundary)


def cycle_predates_acceptance(root: Path | str, cycle_id: str | None) -> bool:
    """True when a dated Improve cycle PROVABLY predates the retention decision.

    SAIHANDOFF 30.11.26: legacy SWEEP records keep their citations verbatim by
    design (`improve clean` is archive-with-provenance), but their canonical
    tickets may live entirely in the retired history. A cycle whose own date is
    strictly BEFORE the acceptance date cannot have its links verified any
    more; a cycle created AFTER the boundary can, and stays a hard finding.

    T-2280 / SAIHANDOFF V F09: cycles carry NO causal event identity (their
    MANIFEST records status and role, never an event id or a timestamp), so
    the trustworthy ordering available is the calendar date at day
    resolution. A cycle that shares the acceptance date is therefore NOT
    provably historical -- a same-day cycle created after the acceptance is
    current work, and classifying it as retired history would let an old
    acceptance record suppress a new current defect. Uncertainty fails toward
    verification: same-day stays a hard finding unless its citation is proven
    retired another way.

    Cycle ids carry their date as `...-YYYYMMDD-N`. An unparseable id proves
    nothing and returns False (fail-closed).
    """
    if not cycle_id:
        return False
    match = re.search(r"-(20\d{2})(\d{2})(\d{2})-", str(cycle_id))
    if match is None:
        return False
    cycle_date = f"{match.group(1)}-{match.group(2)}-{match.group(3)}"
    dates = [
        str(record.get("accepted_at") or "")[:10]
        for record in read_records(root)
        if re.fullmatch(r"20\d{2}-\d{2}-\d{2}", str(record.get("accepted_at") or "")[:10])
    ]
    if not dates:
        return False
    return cycle_date < max(dates)


def status(root: Path | str, errors: list[str] | None = None) -> dict:
    """Operational truth, not a health claim: historical completeness is
    reported separately from current operation.

    T-2280 / SAIHANDOFF V F08: the status separates the layers that the old
    single-field derivation conflated:

    * ``accepted_records`` -- previously accepted gaps (the durable layer).
    * ``unaccepted_gaps`` -- newly observed missing-parent edges the current
      diagnostic facts name but no record covers yet.
    * ``structural_damage`` -- current corruption the acceptance can never
      excuse.
    * ``history_status`` -- the CURRENT combined verdict.

    ``errors`` are the CURRENT diagnostic facts when the caller already holds
    them (the strict reader's verdict) -- passing them must never trigger a
    new scan. With facts: structural damage -> CORRUPT, unaccepted gaps ->
    PARTIAL_UNACCEPTED, else the records decide (PARTIAL_ACCEPTED/COMPLETE).
    Without facts there was NO observation: records -> PARTIAL_ACCEPTED, no
    records -> UNKNOWN -- a call that did not look at the ledger cannot claim
    completeness (E05), and an old acceptance record must never suppress a
    new current defect (E03/E04).
    """
    records = read_records(root)
    unaccepted: list[tuple[int, int]] = []
    structural: list[str] = []
    if errors is None:
        history_status = "PARTIAL_ACCEPTED" if records else "UNKNOWN"
        history_complete = False if records else None
    else:
        unaccepted, structural = classify_errors(errors)
        if structural:
            history_status = "CORRUPT"
            history_complete = False
        elif unaccepted:
            history_status = "PARTIAL_UNACCEPTED"
            history_complete = False
        elif records:
            history_status = "PARTIAL_ACCEPTED"
            history_complete = False
        else:
            history_status = "COMPLETE"
            history_complete = True
    return {
        "history_status": history_status,
        "history_complete": history_complete,
        "unaccepted_gaps": [
            {"child": child, "parent": parent} for child, parent in sorted(unaccepted)
        ],
        "structural_damage": structural[:10],
        "accepted_records": [
            {
                "record": record["record_path"],
                "accepted_at": record.get("accepted_at"),
                "authority": record.get("authority"),
                "authority_file": record.get("authority_file"),
                "authority_sha256": record.get("authority_sha256"),
                "authority_policy": record.get("authority_policy"),
                "retired_before": record.get("retired_before"),
                "accepted_edges": [
                    {"child": child, "parent": parent}
                    for child, parent in sorted(_edges_from_record(record))
                ],
            }
            for record in records
        ],
    }


def _parse_iso_minute(value: str) -> tuple[int, int, int, int, int] | None:
    """(Y, M, D, h, m) of an ISO-8601 UTC timestamp, or None."""
    match = re.fullmatch(
        r"(20\d{2})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::\d{2})?(?:\.\d+)?Z?", str(value).strip()
    )
    if match is None:
        return None
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def _parse_ledger_minute(value: object) -> tuple[int, int, int, int, int] | None:
    """(Y, M, D, h, m) of a LOG line date (``DD.MM.YY HH:MM``), or None."""
    match = re.fullmatch(r"(\d{2})[./](\d{2})[./](\d{2}) (\d{2}):(\d{2})", str(value or "").strip())
    if match is None:
        return None
    day, month, year, hour, minute = (int(part) for part in match.groups())
    return (2000 + year, month, day, hour, minute)


def retired_range_adoption_ids(
    root: Path | str, history, tickets: dict
) -> frozenset[str]:
    """Ticket ids whose BOARD provenance PROVABLY fell inside the retired range.

    T-2280 / SAIHANDOFF V F02: the observed AUDAPACK refusal was not the
    ledger gap -- it was the direct CONSEQUENCE of accepting that gap. BOARD
    records whose allocation events lived in the deleted sealed segment read
    as "unattested" the moment the segment is gone, and reconcile demands one
    ``--adopt-legacy`` operator decision per record. When the loss those
    decisions descend from is already owner-accepted, they are historical and
    pre-authorized by the standing policy -- not new decisions.

    The proof uses the append-only ledger invariant, never prose: the
    acceptance record names ``retired_before`` = the first SURVIVING event,
    journaled at date D. Every event journaled before D carries an id below
    the boundary and is inside the owner-accepted retired range. A ticket
    whose ``claim_time`` is older than D was allocated at or before its claim,
    so its allocation event is below the boundary and gone WITH the accepted
    range. Everything else proves nothing and stays a genuine operator
    decision (fail-closed): a record with no readable claim_time, a claim at
    or after the boundary, an id above the surviving allocation frontier
    (identity the surviving history never extended), a missing boundary event
    or no accepted record at all can never be laundered by this pass.
    """
    boundary = retired_before(root)
    if boundary is None:
        return frozenset()
    events = getattr(history, "events", history)
    boundary_date = None
    frontier = 0
    for event in events or ():
        if not isinstance(event, dict):
            continue
        if boundary_date is None and event.get("event") == int(boundary):
            boundary_date = _parse_ledger_minute(event.get("date"))
        ticket_id = event.get("ticket")
        match = re.fullmatch(r"T-(\d+)", str(ticket_id or ""))
        if match and int(match.group(1)) > frontier:
            frontier = int(match.group(1))
    if boundary_date is None:
        return frozenset()
    proven: set[str] = set()
    for tid, ticket in (tickets or {}).items():
        match = re.fullmatch(r"T-(\d+)", str(tid))
        if match is None or int(match.group(1)) > frontier:
            continue
        if not isinstance(ticket, dict):
            continue
        claim = _parse_iso_minute(str((ticket.get("fields") or {}).get("claim_time") or ""))
        if claim is None or claim >= boundary_date:
            continue
        proven.add(str(tid))
    return frozenset(proven)


def classify_errors(errors: list[str]) -> tuple[list[tuple[int, int]], list[str]]:
    """Split a strict ledger verdict into excusable gaps and everything else.

    Only a REAL historical parent (parent < child, absent from the ledger) is
    an owner-retirable gap. A missing parent that is NOT older -- the fixture
    shape `E-4 parent E-3133` -- is structural corruption, not retired
    history; treating it as excusable would let acceptance bless a future
    parent edge.
    """
    edges: list[tuple[int, int]] = []
    other: list[str] = []
    for error in errors:
        match = MISSING_PARENT_RE.match(str(error).strip())
        if match:
            child, parent = int(match.group(1)), int(match.group(2))
            if parent >= child:
                other.append(str(error))
            else:
                edges.append((child, parent))
        else:
            other.append(str(error))
    return edges, other


def _authority_problem(root: Path, authority: str) -> str | None:
    """The authority receipt must be a REAL captured operator source."""
    if not RECEIPT_RE.match(authority):
        return "authority must be a captured receipt id (SRC-###)"
    try:
        index = json.loads((root / ".saipen" / "intake" / "index.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return f"intake index is unreadable, so {authority} cannot be proved"
    active = index.get("active") or {}
    tombstones = index.get("tombstones") or {}
    if authority not in active and authority not in tombstones:
        return f"{authority} is not a captured source receipt of this project"
    if authority in active:
        body = root / ".saipen" / "intake" / "active" / f"{authority}.md"
        if not body.is_file():
            return f"{authority} has no readable original body"
    return None


def _authority_file_proof(authority_file: str) -> tuple[str | None, str | None, str | None]:
    """The operator's own handoff document, bound by exact bytes.

    Bootstrap independence (SAIHANDOFF II В§7): when the project's intake is
    itself blocked by the gap being repaired, the operator's directive file is
    the trusted channel. The record stores the document's basename and SHA-256
    so the authorization is exact and auditable; a file without the operator
    handoff marker is refused, never accepted as authority."""
    path = Path(authority_file).expanduser()
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return f"authority file is unreadable: {exc}", None, None
    if not raw or len(raw) > 1024 * 1024:
        return "authority file is empty or larger than 1 MiB", None, None
    text = raw.decode("utf-8", errors="replace")
    if "SAIHANDOFF" not in text.upper() and "OPERATOR DIRECTIVE" not in text.upper():
        return (
            "authority file does not carry the operator handoff marker "
            "(SAIHANDOFF / OPERATOR DIRECTIVE)",
            None,
            None,
        )
    return None, path.name, hashlib.sha256(raw).hexdigest()


def _last_event(root: Path) -> int | None:
    try:
        text = (root / ".saipen" / "STATE.md").read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None
    match = re.search(r"^last_event:\s*(\d+)\s*$", text, re.MULTILINE)
    return int(match.group(1)) if match else None


def _atomic_write(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        mode="wb", dir=path.parent, prefix=".accept-", suffix=".tmp", delete=False
    )
    try:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
        handle.close()
        os.replace(handle.name, path)
    except BaseException:
        try:
            handle.close()
        finally:
            try:
                os.unlink(handle.name)
            except OSError:
                pass
        raise


def _acceptance_key(lineage, boundary, edges) -> tuple:
    """The SEMANTIC identity of one acceptance boundary (SAIHANDOFF VI F07).

    The boundary content only -- lineage, retired-before id, the exact
    accepted edges -- never the acceptance timestamp or the authority that
    carried it: two accepts of the same gap are the same transaction even
    when two racing processes performed them.
    """
    try:
        normalized = tuple(sorted((int(child), int(parent)) for child, parent in (edges or ())))
    except (TypeError, ValueError):
        normalized = ()
    try:
        bound = None if boundary is None else int(boundary)
    except (TypeError, ValueError):
        bound = None
    return (str(lineage or ""), bound, normalized)


def _acceptance_name(lineage, boundary, edges) -> str:
    """The durable, content-derived filename of one acceptance boundary.

    Atomic individual file publication does not independently establish
    concurrency-safe semantic acceptance (SAIHANDOFF VI В§9): a name derived
    from the acceptance timestamp let two racing accepts of the same gap
    write two records for one boundary. The name is therefore derived from
    the boundary content, so racing writers CONVERGE on one file and the
    semantic duplicate check below reports ALREADY_ACCEPTED instead.
    """
    key = {
        "kind": KIND,
        "schema_version": SCHEMA_VERSION,
        "project_lineage": str(lineage or ""),
        "retired_before": None if boundary is None else int(boundary),
        "accepted_edges": [
            {"child": int(child), "parent": int(parent)}
            for child, parent in sorted(edges or ())
        ],
    }
    digest = hashlib.sha256(_record_bytes(key)).hexdigest()[:12]
    return f"accept-{digest}.json"


def _accept_unfenced(
    project_root: Path | str,
    agent: str,
    authority: str | None = None,
    dry_run: bool = False,
    authority_file: str | None = None,
    authority_policy: dict | None = None,
) -> Result:
    """Accept the operator-authorized historical loss for THIS project.

    Bootstrap independent by construction: it reads the ledger with the
    ordinary tolerant reader (an illegal line or a missing parent does not
    raise), proves that ONLY missing parent edges are damaged, requires a
    captured authority receipt and the project lineage, and writes one small
    atomic record. It never writes STATE/BOARD/LOG -- so it cannot fabricate
    an event and cannot be blocked by the write gate it repairs.

    ``authority_policy`` is the operator's STANDING policy record
    (``standing_policy``): when it explicitly permits the
    ``missing-parent-edge`` class, the acceptance spends it and pins the
    policy's digest, so no per-gap operator roundtrip is owed (T-2280 /
    SAIHANDOFF V F04: one standing policy, not repeated ceremonies).
    """
    root = Path(project_root)
    try:
        from .log import read_history_snapshot, snapshot_contract_errors

        snapshot = read_history_snapshot(root)
    except Exception as exc:  # noqa: BLE001 - a recovery command reports, never tracebacks
        return Result(
            ok=False,
            code="HISTORY_UNREADABLE",
            message=f"the live ledger cannot be read at all: {type(exc).__name__}: {exc}",
        )

    errors = snapshot_contract_errors(snapshot)
    edges, other = classify_errors(errors)
    if edges and authority_policy is not None:
        # A hand-written line inside the surviving active range may be a
        # forged tail. Standing authority cannot bless it as retired history.
        try:
            active = (root / ".saipen" / "LOG.md").read_text(encoding="utf-8")
            floor = min(int(n) for n in re.findall(r"\[E-(\d+)\]", active))
        except (OSError, ValueError):
            floor = None
        unbacked = {ev["event"] for ev in snapshot.events if not ev.get("op_id")}
        if any(child in unbacked and (floor is None or parent >= floor)
               for child, parent in edges):
            other.append("unverified parent gap inside active history")
    if other:
        return Result(
            ok=False,
            code=REFUSED_CODE,
            message=(
                "the ledger carries damage this acceptance does not excuse "
                "(only a missing parent edge can be retired): " + "; ".join(other[:5])
            ),
            data={"remaining_damage": other[:10]},
        )
    if not edges:
        # No unaccepted edge. There can still be a reason to write: a project
        # that accepted its boundary BEFORE the boundary field existed (or one
        # whose surviving range moved) needs the range recorded so historical
        # citations can be distinguished from current damage. The re-anchor is
        # idempotent by range, never by wall-clock.
        boundary = _smallest_event(snapshot)
        if boundary is None or any(
            record.get("retired_before") == boundary for record in read_records(root)
        ):
            return Result(
                ok=True,
                code=NO_GAP_CODE,
                message="the complete live ledger has no unaccepted missing parent edge",
                data={"accepted_edges": [], "history": status(root)},
            )
        upgrade = True
    else:
        upgrade = False
        boundary = _smallest_event(snapshot)

    if not authority and not authority_file and authority_policy is None:
        listed = ",".join(sorted({f"{child}:{parent}" for child, parent in edges})) or (
            f"retired_before={boundary}"
        )
        return Result(
            ok=False,
            code=AUTHORITY_CODE,
            message=(
                "history retirement requires the captured operator authority: run "
                "`saipen recover accept-history-loss --authority SRC-###` with the "
                "receipt that authorizes accepting "
                f"{listed}, `--authority-file <operator SAIHANDOFF path>` when "
                "the project's intake is itself blocked, or capture the standing "
                "policy once with `saipen recover standing-policy --authority-file "
                "<operator SAIHANDOFF path>`"
            ),
        )
    authority_file_name = None
    authority_file_sha = None
    policy_digest = None
    if authority_policy is not None:
        if not isinstance(authority_policy, dict) or not policy_permits(
            authority_policy, "missing-parent-edge"
        ):
            return Result(
                ok=False,
                code=AUTHORITY_CODE,
                message=(
                    "the standing policy does not permit the missing-parent-edge "
                    "retirement class (revoked, absent or narrower than this gap)"
                ),
            )
        policy_digest = authority_policy.get("record_sha256")
        if not isinstance(policy_digest, str) or not re.fullmatch(
            r"[0-9a-f]{64}", policy_digest
        ):
            return Result(
                ok=False,
                code=AUTHORITY_CODE,
                message="the standing policy record carries no valid identity digest",
            )
    if authority_file:
        problem, authority_file_name, authority_file_sha = _authority_file_proof(authority_file)
        if problem is not None:
            return Result(ok=False, code=AUTHORITY_CODE, message=problem)
    elif authority:
        problem = _authority_problem(root, authority)
        if problem is not None:
            return Result(ok=False, code=AUTHORITY_CODE, message=problem)

    lineage = _lineage(root)
    if not lineage:
        return Result(
            ok=False,
            code=IDENTITY_CODE,
            message=(
                "the project has no readable canonical lineage; a retention "
                "boundary must be bound to an identity, never to a path"
            ),
        )

    accepted = sorted(edges)
    record = {
        "schema_version": SCHEMA_VERSION,
        "kind": KIND,
        "project_lineage": lineage,
        "accepted_at": _utc_now(),
        "authority": authority,
        **({"authority_file": authority_file_name,
            "authority_sha256": authority_file_sha}
           if authority_file_name and authority_file_sha else {}),
        **({"authority_policy": policy_digest} if policy_digest else {}),
        "last_event_at_acceptance": _last_event(root),
        # The smallest surviving event: every id BELOW it is inside the
        # accepted retired range, which is what lets historical citations to
        # those ids be reported as accepted rather than as current corruption.
        "retired_before": boundary,
        "accepted_edges": [
            {"child": child, "parent": parent} for child, parent in accepted
        ],
        "observed_errors": [
            f"E-{child} parent E-{parent} does not exist in the ledger"
            for child, parent in accepted
        ],
        "history_complete": False,
        "note": (
            "owner-authorized retention boundary: the missing events predate "
            "this record and are accepted as retired; surviving history is "
            "never rewritten and no event is fabricated"
        ),
    }
    record["record_sha256"] = _record_digest(record)
    payload = _record_bytes(record)
    # F07 (SAIHANDOFF VI В§9): the file's NAME is derived from the boundary
    # content, so two racing accepts of the same gap converge on ONE file
    # instead of writing timestamp-named duplicates of one transaction.
    name = _acceptance_name(lineage, boundary, accepted)

    if dry_run:
        return Result(
            ok=True,
            code="HISTORY_ACCEPTANCE_PLANNED",
            message=(
                (
                    f"would record retired_before={boundary} under "
                    f"{RETENTION_REL}/{name}; nothing was written"
                )
                if upgrade
                else (
                    f"would accept {len(accepted)} missing parent edge(s) under "
                    f"{RETENTION_REL}/{name}; nothing was written"
                )
            ),
            data={
                "planned_record": f"{RETENTION_REL}/{name}",
                "accepted_edges": record["accepted_edges"],
                "retired_before": boundary,
                "record_sha256": record["record_sha256"],
                "history": status(root),
            },
        )

    # F07: semantic idempotence. The duplicate check compares the BOUNDARY
    # (lineage + retired range + exact edges), never the record digest that
    # also covers the acceptance timestamp -- so a repeated or interrupted
    # acceptance resumes as ALREADY_ACCEPTED with no duplicate transaction,
    # and a racing writer that already passed this check converges on the
    # same content-derived file above.
    existing = {
        _acceptance_key(
            item.get("project_lineage"),
            item.get("retired_before"),
            _edges_from_record(item),
        ): item
        for item in read_records(root)
    }
    duplicate = existing.get(_acceptance_key(lineage, boundary, frozenset(accepted)))
    if duplicate is not None:
        return Result(
            ok=True,
            code=ALREADY_CODE,
            message="this exact retention boundary is already accepted; nothing changed",
            data={
                "record": duplicate["record_path"],
                "accepted_edges": record["accepted_edges"],
                "history": status(root),
            },
        )

    # Defence in depth (the fence above is the atomicity): a caller-held
    # policy observed before an operator revocation must not be spendable.
    if authority_policy is not None and standing_policy(root) != authority_policy:
        return Result(
            ok=False,
            code=AUTHORITY_CODE,
            message="standing retention authority changed before acceptance",
        )

    path = root / RETENTION_REL / name
    try:
        _atomic_write(path, payload)
    except OSError as exc:
        return Result(
            ok=False,
            code="RETENTION_WRITE_FAILED",
            message=f"cannot write the retention record: {exc}",
        )
    return Result(
        ok=True,
        code="HISTORY_BOUNDARY_RECORDED" if upgrade else ACCEPTED_CODE,
        message=(
            (
                f"recorded the accepted retired range below E-{boundary}; the "
                "surviving ledger is unchanged"
            )
            if upgrade
            else (
                f"accepted {len(accepted)} retired history edge(s); the surviving "
                "ledger is unchanged and ordinary mutations may resume"
            )
        ),
        data={
            "record": f"{RETENTION_REL}/{name}",
            "record_sha256": record["record_sha256"],
            "accepted_edges": record["accepted_edges"],
            "retired_before": boundary,
            "history": status(root),
        },
    )


def accept(
    project_root: Path | str,
    agent: str,
    authority: str | None = None,
    dry_run: bool = False,
    authority_file: str | None = None,
    authority_policy: dict | None = None,
) -> Result:
    """Fenced public entry: authorization and its spend are atomic (REC-001).

    A standing-policy spend re-reads the effective policy INSIDE the fence
    and spends only that fresh record -- a policy observed before an
    operator revocation can never be spent after it, because
    ``establish_standing_policy`` writes under the same fence. For
    receipt/file authority the fence serializes the semantic duplicate
    check with the write, so racing accepts converge on one record.
    """
    root = Path(project_root)
    try:
        import contextlib

        with contextlib.ExitStack() as stack:
            for home in _effective_homes(root):
                stack.enter_context(_policy_fence(home))
            if authority_policy is not None and not dry_run:
                fresh = standing_policy(root)
                if fresh != authority_policy:
                    return Result(
                        ok=False,
                        code=AUTHORITY_CODE,
                        message="standing retention authority changed before acceptance",
                    )
                authority_policy = fresh
            return _accept_unfenced(
                root,
                agent,
                authority=authority,
                dry_run=dry_run,
                authority_file=authority_file,
                authority_policy=authority_policy,
            )
    except _PolicyFenceBusy as exc:
        return Result(ok=False, code=AUTHORITY_CODE, message=str(exc))
    except PermissionError as exc:
        return Result(
            ok=False,
            code=AUTHORITY_CODE,
            message=f"the retention fence cannot be taken: {exc}",
        )



def _smallest_event(snapshot) -> int | None:
    try:
        return min(int(ev["event"]) for ev in snapshot.events)
    except (KeyError, TypeError, ValueError):
        return None


def _utc_now() -> str:
    import datetime

    return (
        datetime.datetime.now(datetime.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


# ---------------------------------------------------------------- continuation
# SAIHANDOFF VII Wave B (T-2282 follow-on): the automatic-successor envelope
# needs a durable cross-invocation progress identity. The inline chain's
# per-invocation signature check already ends one `continue` that repeats a
# refusal, but a FRESH invocation started with an empty observation and
# advertised the same successor again -- a host that dispatches it would
# loop forever on an eligible condition no step can move. One observation
# document records how the last invocation ended; two consecutive
# no-progress ends of the SAME refusal suppress the next advertisement.

CONTINUATION_PROGRESS_KIND = "history-retention-continuation-progress"
CONTINUATION_PROGRESS_FILE = "continuation-progress.json"


def continuation_signature_key(signature: object) -> str:
    """A stable string form of one refusal signature."""
    return json.dumps(signature, ensure_ascii=False, sort_keys=True, default=str)


def read_continuation_progress(root: Path | str) -> dict | None:
    """The last recorded cross-invocation observation, or None.

    A damaged, unreadable or foreign-identity document reads as None: an
    observation that cannot be proven ours suppresses nothing, so the
    envelope fails open to ONE advertisement -- and rewrites the ledger.
    """
    path = Path(root) / RETENTION_REL / CONTINUATION_PROGRESS_FILE
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("kind") != CONTINUATION_PROGRESS_KIND:
        return None
    if not isinstance(record.get("signature"), str):
        return None
    identity = _home_identity(Path(root)) or {}
    if record.get("identity") != identity:
        return None
    return record


def record_continuation_progress(
    root: Path | str, *, signature: object, refusal_code: object, progressed: bool
) -> None:
    """Write how this invocation ended; advisory, never a hard dependency.

    An unreadable ledger directory is absorbed: the envelope's honesty lives
    in the payload, and a home that cannot record progress is a home whose
    operator will see the repeated payload and the underlying refusal.
    """
    base = Path(root)
    record = {
        "schema_version": SCHEMA_VERSION,
        "kind": CONTINUATION_PROGRESS_KIND,
        "signature": continuation_signature_key(signature),
        "refusal_code": str(refusal_code or ""),
        "progressed": bool(progressed),
        "recorded_at": _utc_now(),
        "identity": _home_identity(base) or {},
    }
    try:
        directory = base / RETENTION_REL
        directory.mkdir(parents=True, exist_ok=True)
        (directory / CONTINUATION_PROGRESS_FILE).write_text(
            json.dumps(record, indent=1, sort_keys=True) + "\n", encoding="utf-8"
        )
    except OSError:
        pass
