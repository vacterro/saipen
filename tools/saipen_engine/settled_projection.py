"""Bounded segmented projection over the settled receipt namespace.

SRC-025:R010 / PERF-001. The settled projection that predates this module is
O(lifetime) on every read: the monolithic index authenticates every historical
receipt (stat inventory plus manifest/progress re-hash) and
``semantic_receipt_snapshot`` materializes the complete record set before any
operation filter runs. This module replaces the hot read path with a bounded
structure over the EXISTING immutable settled directories:

    immutable sealed segments (fixed SEG_BOUND members)
  + one bounded active tail
  + operation-keyed locators
  + one compact authenticated head

The settled ``operation.json``/``progress.json`` bytes remain the ONLY
evidence authority. Projection files are accelerators: a crash may leave the
authoritative receipt with a stale/missing projection, never the reverse, and
every hot read re-verifies the exact bytes of every receipt it returns. A
zero-match query opens no lifetime receipt at all.

Hot-path cost contract (proven by tests with instrumentation, not timing):
reads scale with the locator + the relevant segment(s) + the active tail +
ONE directory stat for staleness detection -- never with the decoded receipt
population and never with a lifetime namespace enumeration. The namespace
freshness token (``settled_dir_mtime_ns``) is captured before the settlement
move and republished with every head, so a crash between the receipt move and
the projection advance is detected by a single stat instead of an O(N) scan.

SRC-026:R009 / T-1304: production settlement advances this projection, and the
monolithic index it replaces is gone. That index also cached every decoded
record, which is what kept a WHOLE-history snapshot from decoding every receipt
again; settlement paid for it by re-authenticating and rewriting the whole file
(37 MB and 6 s per command at 10829 receipts, measured). The same service is
kept here at bounded cost as a DECODE MEMO beside the segments (`rec/`): one
file per segment, each entry a decoded record under the exact digests of the
bytes it was decoded from. The memo is never authority and never needs to be
fresh -- a reader keys it by the bytes it has just read, so a stale or missing
entry costs one strict decode and can not return a wrong record.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import time
from pathlib import Path

#: Fixed documented bound. Tests use it explicitly; it is never tuned from
#: timing.
SEG_BOUND = 128

#: v3 adds the ``settled_dir_mtime_ns`` namespace freshness token to the head.
#: A v2 head (pre-token generation) is not corruption: it is an older
#: projection protocol, treated exactly like an ABSENT projection (read-only
#: fallback, next settlement rebuilds).
SCHEMA_VERSION = 3

INDEX_DIR_REL = ".saipen/recovery/settled-index"
HEAD_REL = f"{INDEX_DIR_REL}/head.json"
ACTIVE_ID = "active"

#: Names inside recovery/settled that are engine bookkeeping, never receipts.
_SETTLED_SKIP_NAMES = {".cleanup-needed", ".receipt-index.json"}

_ROOT_DOMAIN = b"saipen-settled-projection-v2\0"
_SEGMENT_DOMAIN = b"saipen-settled-segment-v2\0"
_LOCATOR_DOMAIN = b"saipen-settled-locator-v2\0"
_RECORDS_DOMAIN = b"saipen-settled-records-v1\0"

#: The decode memo: one document per segment id, beside the segments.
RECORDS_DIR_REL = f"{INDEX_DIR_REL}/rec"
RECORDS_SCHEMA_VERSION = 1

#: What `state` answers. ABSENT and STALE are honest conditions a reader
#: answers from the receipts themselves; UNTRUSTED is bytes that exist and fail
#: verification, which no reader may scan around.
STATE_ABSENT = "ABSENT"
STATE_CURRENT = "CURRENT"
STATE_STALE = "STALE"
STATE_UNTRUSTED = "UNTRUSTED"


def _canonical(payload) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _content_root(domain: bytes, payload) -> str:
    return hashlib.sha256(domain + _canonical(payload)).hexdigest()


def _locator_key(operation: str) -> str:
    """Safe cryptographic filename for one operation's locator.

    Raw operation names are never path components; the hex digest prefix is
    the only path token and the file carries the exact operation for
    verification.
    """
    return hashlib.sha256(operation.encode("utf-8")).hexdigest()[:16]


def _index_path(root: Path, rel: str) -> Path:
    from .journal import owned_target_path

    return owned_target_path(root, rel, kind="settled projection")


#: Looks a reader takes at a document a settlement is replacing: 5 ms doubling
#: to a 50 ms cap, about 0.4 s in all. What clears the race is the number of
#: looks, not the length of one sleep (KNOWLEDGE card
#: windows-replace-read-sharing-race).
_READ_ATTEMPTS = 12


def _read_contended(path: Path) -> bytes:
    """Read one projection document a settlement may be replacing right now.

    Readers hold no lock, and since SRC-026:R009 a writer replaces these
    documents on every settlement. On Windows a read that meets that replace
    is refused as PermissionError: contention, never damage. A reader that
    believed it at once would report a healthy projection as untrusted, and
    the operation query would refuse over nothing. A missing file is answered
    immediately.
    """
    for attempt in range(1, _READ_ATTEMPTS + 1):
        try:
            return path.read_bytes()
        except PermissionError:
            if attempt == _READ_ATTEMPTS:
                raise
            time.sleep(min(0.005 * 2 ** (attempt - 1), 0.05))
    raise AssertionError("unreachable")


def _read_authenticated(path: Path, payload_keys: tuple[str, ...], domain: bytes):
    """Read one root-authenticated projection document, or return None.

    Malformed, unparseable, or root-mismatched bytes are NOT positive
    evidence. Returns (payload, root) on success or None.
    """
    from .paths import prove_owned_regular

    try:
        prove_owned_regular(path, kind="settled projection")
        document = json.loads(_read_contended(path).decode("utf-8-sig"))
    except (FileNotFoundError, OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(document, dict):
        return None
    root_value = document.get("root")
    if not isinstance(root_value, str):
        return None
    payload = {key: document.get(key) for key in payload_keys}
    if _content_root(domain, payload) != root_value:
        return None
    return payload, root_value


def _member_from_record(name: str, record: dict, manifest_raw: bytes, progress_raw) -> dict:
    return {
        "name": name,
        "operation": record.get("operation"),
        "status": record.get("status"),
        "created_at": record.get("created_at"),
        "manifest_sha256": hashlib.sha256(manifest_raw).hexdigest(),
        "progress_sha256": (
            hashlib.sha256(progress_raw).hexdigest() if progress_raw is not None else None
        ),
    }


def _settled_names(root: Path) -> list[str] | None:
    """Names-only enumeration of the settled namespace (no stat, no reads).

    O(N) by construction, so it belongs ONLY to the deep paths (rebuild,
    deep validation). The hot lookup and the bounded advance use the
    namespace freshness token instead. None means the namespace could not be
    listed.
    """
    settled = root / ".saipen/recovery/settled"
    try:
        return sorted(
            entry.name for entry in settled.iterdir() if entry.name not in _SETTLED_SKIP_NAMES
        )
    except FileNotFoundError:
        return []
    except OSError:
        return None


def _settled_dir_token(root: Path) -> int | None:
    """The namespace freshness token: ONE directory stat, never a listing.

    Any settled-namespace mutation (receipt move in/out, marker create) bumps
    the directory mtime, so a head token captured before the move disagrees
    with the post-move namespace exactly when a crash or out-of-band writer
    intervened. None means the namespace is unreadable (never a clean bill).
    """
    try:
        return (root / ".saipen/recovery/settled").stat().st_mtime_ns
    except FileNotFoundError:
        return 0
    except OSError:
        return None


def namespace_token(root: Path) -> int | None:
    """The freshness token settlement captures BEFORE it moves a receipt."""
    return _settled_dir_token(Path(root))


def state(root: Path) -> str:
    """Whether the bounded path may answer: one head read and one stat.

    CURRENT   the head binds the namespace as it is now;
    STALE     an honestly published head the namespace has moved past (a crash
              between a receipt move and the advance, or maintenance that
              touched the namespace) -- the next settlement rebuilds it;
    ABSENT    no head, or a head of an older projection generation;
    UNTRUSTED head bytes that fail verification, a foreign lineage, or a
              namespace that cannot be read.
    """
    root = Path(root)
    head = _read_head(root)
    if head is None:
        if not _index_path(root, HEAD_REL).exists() or _head_is_legacy_v2(root):
            return STATE_ABSENT
        return STATE_UNTRUSTED
    payload, _ = head
    from .paths import project_lineage_identity

    if payload.get("lineage") != project_lineage_identity(root):
        return STATE_UNTRUSTED
    token = _settled_dir_token(root)
    if token is None:
        return STATE_UNTRUSTED
    return STATE_CURRENT if token == payload.get("settled_dir_mtime_ns") else STATE_STALE


def _memo_entry(member: dict, record: dict) -> dict:
    return {
        "name": member["name"],
        "manifest_sha256": member["manifest_sha256"],
        "progress_sha256": member["progress_sha256"],
        "record": record,
    }


def _write_record_memo(root: Path, segment_id: str, entries: list[dict]) -> None:
    from .paths import safe_atomic_write_bytes

    payload = {
        "schema_version": RECORDS_SCHEMA_VERSION,
        "segment_id": segment_id,
        "entries": sorted(entries, key=lambda entry: entry["name"]),
    }
    document = dict(payload)
    document["root"] = _content_root(_RECORDS_DOMAIN, payload)
    safe_atomic_write_bytes(
        _index_path(root, f"{RECORDS_DIR_REL}/{segment_id}.json"),
        _canonical(document) + b"\n",
        kind="settled projection record memo",
        ownership_root=root,
    )


def _read_record_memo(root: Path, segment_id: str) -> list[dict] | None:
    """One memo document, root-verified, or None."""
    result = _read_authenticated(
        _index_path(root, f"{RECORDS_DIR_REL}/{segment_id}.json"),
        ("schema_version", "segment_id", "entries"),
        _RECORDS_DOMAIN,
    )
    if result is None:
        return None
    payload, _ = result
    entries = payload.get("entries")
    if (
        payload.get("schema_version") != RECORDS_SCHEMA_VERSION
        or payload.get("segment_id") != segment_id
        or not isinstance(entries, list)
    ):
        return None
    if any(
        not isinstance(entry, dict)
        or not isinstance(entry.get("name"), str)
        or not isinstance(entry.get("manifest_sha256"), str)
        or not isinstance(entry.get("record"), dict)
        for entry in entries
    ):
        return None
    return entries


def _publish_record_memo(root: Path, segment_id: str, entries: list[dict]) -> None:
    """Write one memo document; a failure costs decodes later, never truth."""
    with contextlib.suppress(OSError, ValueError, TypeError):
        _write_record_memo(root, segment_id, entries)


def record_memo(root: Path) -> dict[tuple[str, str, str | None], dict]:
    """Every memoized decode, keyed `(name, manifest digest, progress digest)`.

    The caller holds the exact bytes of a settled receipt and asks whether
    THOSE bytes were already decoded. Freshness is therefore irrelevant and
    never checked: an entry for bytes that no longer exist is simply never
    asked for. A memo document that is missing or fails its own root is
    skipped whole, and its receipts are decoded strictly by the caller.
    """
    root = Path(root)
    try:
        base = _index_path(root, RECORDS_DIR_REL)
        names = sorted(entry.name for entry in base.iterdir() if entry.name.endswith(".json"))
    except (OSError, ValueError):
        return {}
    memo: dict[tuple[str, str, str | None], dict] = {}
    for name in names:
        entries = _read_record_memo(root, name[: -len(".json")])
        if entries is None:
            continue
        for entry in entries:
            memo[(entry["name"], entry["manifest_sha256"], entry.get("progress_sha256"))] = entry[
                "record"
            ]
    return memo


def _head_is_legacy_v2(root: Path) -> bool:
    """True when head.json is a pre-token v2 projection (not corruption).

    A v2 head cannot carry the freshness token, so it can never be trusted
    on the bounded path -- but it is an honestly published older protocol
    generation, not tampered bytes. The read-only caller falls back to the
    canonical whole-history scan exactly as it does for an ABSENT
    projection, and the next settlement rebuilds to v3. Anything else that
    fails verification stays UNTRUSTED (fail closed).
    """
    try:
        document = json.loads(_index_path(root, HEAD_REL).read_bytes().decode("utf-8-sig"))
    except (OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    return isinstance(document, dict) and document.get("schema_version") == 2


def _segment_ids(sealed_count: int) -> list[str]:
    return [f"seg-{index:04d}" for index in range(sealed_count)]


def _read_segment(root: Path, segment_id: str):
    """Read one segment document (sealed or active), root-verified.

    Returns (segment_id, members, root) or None.
    """
    rel = f"{INDEX_DIR_REL}/{segment_id}.json"
    result = _read_authenticated(
        _index_path(root, rel),
        ("schema_version", "segment_id", "members"),
        _SEGMENT_DOMAIN,
    )
    if result is None:
        return None
    payload, root_value = result
    if payload.get("schema_version") != SCHEMA_VERSION or payload.get("segment_id") != segment_id:
        return None
    members = payload.get("members")
    if not isinstance(members, list) or len(members) > SEG_BOUND:
        return None
    if any(not isinstance(member, dict) for member in members):
        return None
    return segment_id, members, root_value


_HEAD_PAYLOAD_KEYS = (
    "schema_version",
    "lineage",
    "seg_bound",
    "sealed_count",
    "settled_count",
    "settled_dir_mtime_ns",
    "active_root",
    "latest_sealed_id",
    "latest_sealed_root",
    "prev_root",
)
#: T-2363: current heads also bind the locator key set. The legacy tuple is
#: still tried second so a projection published before the binding stays a
#: readable (authentic) head; its missing set makes the bounded reader fall
#: back to the strict scan and the next settlement rebuild it.
_HEAD_PAYLOAD_KEYS_V4 = (*_HEAD_PAYLOAD_KEYS, "locator_keys")


def _read_head(root: Path):
    """Read the compact authenticated head, or None (absent OR untrusted)."""
    result = None
    for payload_keys in (_HEAD_PAYLOAD_KEYS_V4, _HEAD_PAYLOAD_KEYS):
        result = _read_authenticated(
            _index_path(root, HEAD_REL), payload_keys, _ROOT_DOMAIN
        )
        if result is not None:
            break
    if result is None:
        return None
    payload, head_root = result
    if payload.get("schema_version") != SCHEMA_VERSION or payload.get("seg_bound") != SEG_BOUND:
        return None
    if not isinstance(payload.get("sealed_count"), int) or not isinstance(
        payload.get("settled_count"), int
    ):
        return None
    token = payload.get("settled_dir_mtime_ns")
    if not isinstance(token, int) or isinstance(token, bool):
        return None
    return payload, head_root


def _write_segment(root: Path, segment_id: str, members: list[dict]) -> str:
    from .paths import safe_atomic_write_bytes

    payload = {"schema_version": SCHEMA_VERSION, "segment_id": segment_id, "members": members}
    segment_root = _content_root(_SEGMENT_DOMAIN, payload)
    document = dict(payload)
    document["root"] = segment_root
    safe_atomic_write_bytes(
        _index_path(root, f"{INDEX_DIR_REL}/{segment_id}.json"),
        _canonical(document) + b"\n",
        kind="settled projection segment",
        ownership_root=root,
    )
    return segment_root


def _write_head(
    root: Path,
    *,
    lineage: str,
    sealed_count: int,
    settled_count: int,
    settled_dir_mtime_ns: int,
    active_root: str | None,
    latest_sealed_id: str | None,
    latest_sealed_root: str | None,
    prev_root: str | None,
    locator_keys: list[str],
) -> str:
    from .paths import safe_atomic_write_bytes

    payload = {
        "schema_version": SCHEMA_VERSION,
        "lineage": lineage,
        "seg_bound": SEG_BOUND,
        "sealed_count": sealed_count,
        "settled_count": settled_count,
        "settled_dir_mtime_ns": settled_dir_mtime_ns,
        "active_root": active_root,
        "latest_sealed_id": latest_sealed_id,
        "latest_sealed_root": latest_sealed_root,
        "prev_root": prev_root,
        # T-2363: the exact operation-key set of the locator directory, bound
        # into the authenticated head. Without it a settlement cannot tell a
        # first-ever operation (locator legitimately absent) from a LOST
        # locator, and a fold would overwrite the binding with a partial one.
        "locator_keys": sorted(set(locator_keys)),
    }
    head_root = _content_root(_ROOT_DOMAIN, payload)
    document = dict(payload)
    document["root"] = head_root
    safe_atomic_write_bytes(
        _index_path(root, HEAD_REL),
        _canonical(document) + b"\n",
        kind="settled projection head",
        ownership_root=root,
    )
    return head_root


def _write_locator(root: Path, operation: str, entries: list[dict]) -> None:
    from .paths import safe_atomic_write_bytes

    key = _locator_key(operation)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "operation": operation,
        "key": key,
        "entries": entries,
    }
    document = dict(payload)
    document["root"] = _content_root(_LOCATOR_DOMAIN, payload)
    safe_atomic_write_bytes(
        _index_path(root, f"{INDEX_DIR_REL}/loc/{key}.json"),
        _canonical(document) + b"\n",
        kind="settled projection locator",
        ownership_root=root,
    )


def _locator_path(root: Path, operation: str) -> Path:
    return _index_path(root, f"{INDEX_DIR_REL}/loc/{_locator_key(operation)}.json")


def _read_locator(root: Path, operation: str):
    result = _read_authenticated(
        _locator_path(root, operation),
        ("schema_version", "operation", "key", "entries"),
        _LOCATOR_DOMAIN,
    )
    if result is None:
        return None
    payload, _ = result
    if (
        payload.get("schema_version") != SCHEMA_VERSION
        or payload.get("operation") != operation
        or payload.get("key") != _locator_key(operation)
    ):
        return None
    entries = payload.get("entries")
    if not isinstance(entries, list) or any(
        not isinstance(entry, dict)
        or not isinstance(entry.get("loc"), str)
        or not isinstance(entry.get("names"), list)
        for entry in entries
    ):
        return None
    return entries


def rebuild_projection(root: Path) -> dict:
    """The ONE canonical (mutating) rebuild: one deep O(N) scan.

    Every settled receipt is decoded through the strict decoder exactly once
    and folded into sealed segments plus an active tail. Corrupt settled
    evidence is never silently omitted: any structural or decode failure
    refuses publication and leaves the projection ABSENT (or stale), which
    every hot read treats as no-bounded-trust while the strict whole-history
    scan surfaces the corruption. The caller must hold the project writer
    lock (settlement already does).
    """
    root = Path(root)
    from .journal import (
        SETTLED_DIR,
        SETTLED_INDEX_REL,
        _receipt_namespace_entries,
        decode_operation_record,
    )
    from .paths import project_lineage_identity

    lineage = project_lineage_identity(root)
    # The retired monolithic index (SRC-026:R009) is engine bookkeeping this
    # rebuild supersedes: nothing reads it, and at 10829 receipts it is 37 MB.
    # Removed here, before the freshness token is read, because this is the
    # one writer-side pass that already owns the whole namespace.
    with contextlib.suppress(OSError, ValueError):
        _index_path(root, SETTLED_INDEX_REL).unlink()
    members: list[dict] = []
    decoded_records: dict[str, dict] = {}
    for entry in _receipt_namespace_entries(root / SETTLED_DIR):
        if entry.structural_error is not None or entry.op_dir is None:
            return {
                "ok": False,
                "code": "SETTLED_CORRUPT",
                "detail": f"{entry.name}: {entry.structural_error}",
            }
        decoded = decode_operation_record(
            root,
            entry.op_dir,
            raw=entry.manifest_raw,
            progress_raw=entry.progress_raw,
            progress_captured=True,
        )
        if not decoded["ok"]:
            return {
                "ok": False,
                "code": decoded.get("code", "RECOVERY_CONFLICT"),
                "detail": f"{entry.name}: {decoded.get('detail', 'unparseable receipt')}",
            }
        members.append(
            _member_from_record(
                entry.name, decoded["record"], entry.manifest_raw, entry.progress_raw
            )
        )
        decoded_records[entry.name] = decoded["record"]
    members.sort(key=lambda member: member["name"])

    # Locators from the FINAL membership so a locator never advertises a
    # segment that does not exist yet.
    sealed: list[list[dict]] = [
        members[start : start + SEG_BOUND] for start in range(0, len(members), SEG_BOUND)
    ]
    active_members = sealed.pop() if sealed else []
    # Index by operation over the final loc/tail split.
    locator_entries: dict[str, list[dict]] = {}
    for index, chunk in enumerate(sealed):
        segment_id = f"seg-{index:04d}"
        _collect_locator_entries(locator_entries, segment_id, chunk)
    _collect_locator_entries(locator_entries, ACTIVE_ID, active_members)

    prev_root = None
    head = _read_head(root)
    if head is not None:
        prev_root = head[1]

    latest_sealed_id = None
    latest_sealed_root = None
    for index, chunk in enumerate(sealed):
        segment_id = f"seg-{index:04d}"
        segment_root = _write_segment(root, segment_id, chunk)
        latest_sealed_id, latest_sealed_root = segment_id, segment_root
    active_root = _write_segment(root, ACTIVE_ID, active_members)
    settled_count = len(members)
    # The deep rebuild is the one place the namespace may be enumerated; the
    # head it publishes carries the post-rebuild freshness token so the hot
    # path can detect the next crash-shaped change with a single stat.
    token = _settled_dir_token(root)
    if token is None:
        return {"ok": False, "code": "SETTLED_DIR_UNREADABLE"}
    # The head is the COMMIT POINT: it is what makes a reader trust the
    # segments and locators beside it, so it is written after them. Written
    # first, a rebuild interrupted before its locators left a current head
    # over no locators, and every operation query answered "no such receipt"
    # -- an empty answer, not a refusal. Interrupted now, the old head (or
    # none) is still there, the namespace has moved past it, and readers
    # answer from the receipts until the next settlement rebuilds.
    for operation, entries in locator_entries.items():
        _write_locator(root, operation, entries)
    # A locator whose operation has NO settled membership any more is stale
    # authority: readers trust it for that operation, and its advertised names
    # resolve to no segment, so every query fails closed forever ("locator
    # advertises names the segment does not carry") with no receipt left to
    # blame. Receipt retention can empty an operation after the last rebuild;
    # the one deep rebuild is where the index catches up with the namespace.
    live_locators = {_locator_key(operation) for operation in locator_entries}
    locator_dir = _index_path(root, f"{INDEX_DIR_REL}/loc")
    try:
        stale_locators = list(locator_dir.glob("*.json"))
    except OSError:
        stale_locators = []
    for stale in stale_locators:
        if stale.stem in live_locators:
            continue
        with contextlib.suppress(OSError):
            stale.unlink()
    head_root = _write_head(
        root,
        lineage=lineage,
        sealed_count=len(sealed),
        settled_count=settled_count,
        settled_dir_mtime_ns=token,
        active_root=active_root,
        latest_sealed_id=latest_sealed_id,
        latest_sealed_root=latest_sealed_root,
        prev_root=prev_root,
        locator_keys=sorted(live_locators),
    )
    # The one pass that decodes every receipt also publishes the decode memo,
    # so the whole-history snapshot never has to decode them a second time.
    for index, chunk in enumerate(sealed):
        _publish_record_memo(
            root,
            f"seg-{index:04d}",
            [_memo_entry(member, decoded_records[member["name"]]) for member in chunk],
        )
    _publish_record_memo(
        root,
        ACTIVE_ID,
        [_memo_entry(member, decoded_records[member["name"]]) for member in active_members],
    )
    return {
        "ok": True,
        "code": "SETTLED_PROJECTION_REBUILT",
        "head_root": head_root,
        "sealed_count": len(sealed),
        "settled_count": settled_count,
    }


def _collect_locator_entries(
    locator_entries: dict[str, list[dict]], segment_id: str, members: list[dict]
) -> None:
    for member in members:
        operation = member.get("operation")
        if not isinstance(operation, str) or not operation:
            continue
        bucket = locator_entries.setdefault(operation, [])
        if bucket and bucket[-1]["loc"] == segment_id:
            bucket[-1]["names"].append(member["name"])
        else:
            bucket.append({"loc": segment_id, "names": [member["name"]]})


def advance_after_settlement(
    root: Path,
    moved_names: list[str] | None = None,
    prior_settled_dir_mtime_ns: int | None = None,
) -> dict:
    """Advance (or rebuild) the projection after one settlement move.

    SRC-025:R010 incremental protocol: the caller KNOWS what moved. It
    captures the settled-directory freshness token BEFORE the move and names
    the exact settled directory entries the settlement created, so the fold
    never rediscovers the delta by comparing the complete namespace:

    * head absent/lineage-mismatched, OR no trustworthy pre-move token
      (``prior_settled_dir_mtime_ns`` is None), OR the token disagrees with
      the head -> the canonical deep rebuild re-establishes authority over
      the post-move namespace (the just-moved receipts included). A direct
      caller without a token and a crash-shaped namespace are both refused
      the bounded fold on purpose; neither may guess.
    * token matches -> ONLY the named moved receipts are read (targeted
      reads; sealed history is never reopened, the namespace is never
      enumerated), folded into the active tail, sealed exactly once at the
      bound, and the affected locators are updated incrementally.

    The caller holds the project writer lock.
    """
    root = Path(root)
    from .journal import decode_operation_record
    from .paths import project_lineage_identity

    lineage = project_lineage_identity(root)
    head = _read_head(root)
    if head is None:
        return rebuild_projection(root)
    payload, _ = head
    if payload.get("lineage") != lineage:
        return rebuild_projection(root)
    if (
        prior_settled_dir_mtime_ns is None
        or not isinstance(prior_settled_dir_mtime_ns, int)
        or isinstance(prior_settled_dir_mtime_ns, bool)
        or prior_settled_dir_mtime_ns != payload.get("settled_dir_mtime_ns")
    ):
        # The head does not represent the pre-move namespace state (a direct
        # caller without a token, or a crash/out-of-band change the head
        # never saw). Refuse the bounded fold; the canonical deep rebuild is
        # the only honest authority here.
        return rebuild_projection(root)
    tail = _read_segment(root, ACTIVE_ID)
    if tail is None:
        return rebuild_projection(root)
    _sid, tail_members, tail_root = tail
    if tail_root != payload.get("active_root"):
        return rebuild_projection(root)

    # T-2363: the head's locator key set is the authority that separates "this
    # operation never settled" from "its locator was lost". A head without a
    # valid set (a projection published by an older engine) or a locator
    # directory that disagrees with it cannot be folded incrementally -- the
    # canonical rebuild re-establishes both.
    head_keys = payload.get("locator_keys")
    if (
        not isinstance(head_keys, list)
        or not all(isinstance(key, str) and key for key in head_keys)
        or len(set(head_keys)) != len(head_keys)
    ):
        return rebuild_projection(root)
    head_keys = set(head_keys)
    locator_dir = _index_path(root, f"{INDEX_DIR_REL}/loc")
    try:
        disk_keys = {path.stem for path in locator_dir.glob("*.json")}
    except OSError:
        return rebuild_projection(root)
    if disk_keys != head_keys:
        return rebuild_projection(root)

    # Targeted reads of EXACTLY the named moved receipts; a name the tail
    # already carries was folded by an interrupted earlier advance and is
    # never folded twice.
    projected_tail_names = {member.get("name") for member in tail_members}
    new_members: list[dict] = []
    new_entries: list[dict] = []
    for name in moved_names or []:
        if name in projected_tail_names:
            continue
        op_dir = root / ".saipen/recovery/settled" / name
        try:
            manifest_raw = (op_dir / "operation.json").read_bytes()
        except OSError:
            return rebuild_projection(root)
        progress_path = op_dir / "progress.json"
        progress_raw = None
        if progress_path.is_file():
            try:
                progress_raw = progress_path.read_bytes()
            except OSError:
                return rebuild_projection(root)
        decoded = decode_operation_record(
            root,
            op_dir,
            raw=manifest_raw,
            progress_raw=progress_raw,
            progress_captured=True,
        )
        if not decoded["ok"]:
            return rebuild_projection(root)
        new_members.append(
            _member_from_record(name, decoded["record"], manifest_raw, progress_raw)
        )
        new_entries.append(_memo_entry(new_members[-1], decoded["record"]))

    if not new_members:
        # Idempotent no-op: nothing (left) to fold. Republish the head so the
        # derived counts and the freshness token stay current even after an
        # interrupted advance, without ever re-reading sealed history.
        token = _settled_dir_token(root)
        if token is None:
            return rebuild_projection(root)
        sealed_count = payload.get("sealed_count") or 0
        settled_count = sealed_count * SEG_BOUND + len(tail_members)
        head_root = _write_head(
            root,
            lineage=lineage,
            sealed_count=sealed_count,
            settled_count=settled_count,
            settled_dir_mtime_ns=token,
            active_root=tail_root,
            latest_sealed_id=payload.get("latest_sealed_id"),
            latest_sealed_root=payload.get("latest_sealed_root"),
            prev_root=payload.get("prev_root"),
            locator_keys=sorted(head_keys),
        )
        return {
            "ok": True,
            "code": "SETTLED_PROJECTION_CURRENT",
            "head_root": head_root,
            "settled_count": settled_count,
        }

    sealed_count = payload.get("sealed_count") or 0
    latest_sealed_id = payload.get("latest_sealed_id")
    latest_sealed_root = payload.get("latest_sealed_root")
    if len(tail_members) >= SEG_BOUND:
        # Seal the FULL tail exactly once, then fold the new receipts into a
        # fresh tail so no sealed segment ever exceeds the bound. Only the
        # operations present in the just-sealed tail need their locators
        # relocated -- bounded by SEG_BOUND, never a historical scan.
        # T-2363: sealing rewrites the ACTIVE reference of every operation in
        # this tail; an absent or corrupt locator here would be silently left
        # behind while the new head still claimed a complete set. Prove the
        # bindings before the seal.
        for operation in sorted(
            {
                member.get("operation")
                for member in tail_members
                if isinstance(member.get("operation"), str) and member.get("operation")
            }
        ):
            if _read_locator(root, operation) is None:
                return rebuild_projection(root)
            if _locator_key(operation) not in head_keys:
                return rebuild_projection(root)
        segment_id = f"seg-{sealed_count:04d}"
        latest_sealed_id = segment_id
        latest_sealed_root = _write_segment(root, segment_id, tail_members)
        sealed_count += 1
        _relocate_locators_for_seal(root, segment_id, tail_members)
        # The memo of the tail that was just sealed becomes that segment's.
        _publish_record_memo(root, segment_id, _read_record_memo(root, ACTIVE_ID) or [])
        _publish_record_memo(root, ACTIVE_ID, [])
        tail_members = []
    tail_members.extend(new_members)
    tail_members.sort(key=lambda member: member["name"])
    tail_root = _write_segment(root, ACTIVE_ID, tail_members)
    # Sealed segments are always exactly SEG_BOUND members, so the derived
    # count is exact without ever enumerating the namespace.
    settled_count = sealed_count * SEG_BOUND + len(tail_members)
    token = _settled_dir_token(root)
    if token is None:
        return rebuild_projection(root)
    # Locators first, head last: the head is the commit point (see
    # `rebuild_projection`). T-2363: before touching a locator, prove the
    # operation still has its binding. An unreadable file, an absent file
    # whose key the head names (lost locator), or an orphan file the head does
    # not name is corruption, and the fold must never publish a partial
    # replacement -- the canonical rebuild is the only honest repair. A
    # genuinely first-ever operation (no file, no key) gets its locator
    # created and its key appended to the head's set.
    folded = [name for name in moved_names or [] if name not in projected_tail_names]
    folded_operations = {
        member["name"]: member.get("operation")
        for member in new_members
        if isinstance(member.get("operation"), str)
    }
    new_locator_keys: set[str] = set()
    checked_operations: set[str] = set()
    for name in folded:
        operation = folded_operations.get(name)
        if not isinstance(operation, str) or not operation or operation in checked_operations:
            continue
        checked_operations.add(operation)
        key = _locator_key(operation)
        if _locator_path(root, operation).exists():
            if _read_locator(root, operation) is None or key not in head_keys:
                return rebuild_projection(root)
        elif key in head_keys:
            return rebuild_projection(root)
        else:
            new_locator_keys.add(key)
    for name in folded:
        operation = folded_operations.get(name)
        if isinstance(operation, str) and operation:
            _merge_locator_active(root, name, operation)
    head_root = _write_head(
        root,
        lineage=lineage,
        sealed_count=sealed_count,
        settled_count=settled_count,
        settled_dir_mtime_ns=token,
        active_root=tail_root,
        latest_sealed_id=latest_sealed_id,
        latest_sealed_root=latest_sealed_root,
        prev_root=payload.get("prev_root"),
        locator_keys=sorted(head_keys | new_locator_keys),
    )
    # One bounded document: the tail's memo plus what this advance decoded.
    tail_names = {member.get("name") for member in tail_members}
    carried = {
        entry["name"]: entry
        for entry in _read_record_memo(root, ACTIVE_ID) or []
        if entry["name"] in tail_names
    }
    carried.update({entry["name"]: entry for entry in new_entries})
    _publish_record_memo(root, ACTIVE_ID, list(carried.values()))
    return {
        "ok": True,
        "code": "SETTLED_PROJECTION_ADVANCED",
        "head_root": head_root,
        "settled_count": settled_count,
    }


def _relocate_locators_for_seal(root: Path, segment_id: str, sealed_members: list[dict]) -> None:
    """Relocate ACTIVE locator references after sealing the tail (bounded).

    The operations requiring relocation are exactly those present in the
    just-sealed tail -- bounded by SEG_BOUND. For each: read ITS existing
    locator, replace the ACTIVE reference with the new sealed-segment
    reference (names preserved), keep earlier sealed references, and write
    back exactly that locator. Historical segments are never scanned: the
    locator authority already holds everything the relocation needs.
    """
    operations: list[str] = []
    seen: set[str] = set()
    for member in sealed_members:
        operation = member.get("operation")
        if isinstance(operation, str) and operation and operation not in seen:
            seen.add(operation)
            operations.append(operation)
    for operation in operations:
        entries = _read_locator(root, operation)
        if entries is None:
            # ABSENT (nothing to relocate) or CORRUPT (never rewritten from
            # a scan; the hot lookup fails closed and the deep rebuild
            # re-establishes it).
            continue
        changed = False
        for entry in entries:
            if entry.get("loc") == ACTIVE_ID:
                entry["loc"] = segment_id
                changed = True
        if changed:
            _write_locator(root, operation, entries)


def _merge_locator_active(root: Path, moved_name: str, operation: str) -> None:
    """Fold one newly settled receipt into its operation's locator.

    The operation identity comes from the receipt the fold already decoded;
    the existing locator for that operation is read (exact binding verified
    by _read_locator), the new active-tail location is appended/merged, and
    exactly that locator is written back. A corrupt locator is never patched
    from a namespace scan; the hot lookup already refuses it and the deep
    rebuild re-establishes it.
    """
    entries = _read_locator(root, operation)
    if entries is None:
        if _locator_path(root, operation).exists():
            return
        entries = []
    for entry in reversed(entries):
        if entry.get("loc") == ACTIVE_ID:
            names = entry.get("names")
            if isinstance(names, list):
                entry["names"] = sorted({str(name) for name in names} | {moved_name})
                _write_locator(root, operation, entries)
                return
    entries.append({"loc": ACTIVE_ID, "names": [moved_name]})
    _write_locator(root, operation, entries)


def validate_projection_deep(root: Path) -> tuple[bool, list[str]]:
    """The explicit forensic validation: every settled receipt, every segment.

    The hot lookup deliberately does NOT run this: it opens only the
    relevant segment(s) plus the active tail. This path is what proves the
    WHOLE projection still binds the WHOLE namespace -- segment roots, head
    root, membership completeness, and the exact bytes of every historical
    receipt. A tampered unrelated sealed receipt is exactly its subject.
    """
    root = Path(root)
    from .journal import SETTLED_DIR, _receipt_namespace_entries, decode_operation_record
    from .paths import project_lineage_identity

    errors: list[str] = []
    head = _read_head(root)
    if head is None:
        return False, [f"{HEAD_REL}: absent or untrusted projection head"]
    payload, _ = head
    lineage = project_lineage_identity(root)
    if payload.get("lineage") != lineage:
        errors.append(f"{HEAD_REL}: lineage mismatch")
    names = _settled_names(root)
    if names is None:
        return False, ["settled namespace unreadable"]
    seen: dict[str, dict] = {}
    segment_cache: dict[str, tuple | None] = {}
    segment_count = payload.get("sealed_count") or 0
    for index in range(segment_count):
        segment_id = f"seg-{index:04d}"
        segment = _read_segment(root, segment_id)
        segment_cache[segment_id] = segment
        if segment is None:
            errors.append(f"{segment_id}.json: untrusted segment")
            continue
        for member in segment[1]:
            name = member.get("name")
            if name in seen:
                errors.append(f"{name}: duplicate membership across segments")
            seen[name] = member
    tail = _read_segment(root, ACTIVE_ID)
    segment_cache[ACTIVE_ID] = tail
    if tail is None:
        errors.append(f"{ACTIVE_ID}.json: untrusted active tail")
    else:
        for member in tail[1]:
            name = member.get("name")
            if name in seen:
                errors.append(f"{name}: duplicate membership between tail and segments")
            seen[name] = member
    if sorted(seen) != names:
        missing = sorted(set(names) - set(seen))
        extra = sorted(set(seen) - set(names))
        errors.append(
            f"projection membership diverges from the settled namespace "
            f"(missing {missing[:3]}, extra {extra[:3]})"
        )
    for entry in _receipt_namespace_entries(root / SETTLED_DIR):
        if entry.structural_error is not None or entry.op_dir is None:
            errors.append(f"{entry.name}: CORRUPT_JOURNAL: {entry.structural_error}")
            continue
        decoded = decode_operation_record(
            root,
            entry.op_dir,
            raw=entry.manifest_raw,
            progress_raw=entry.progress_raw,
            progress_captured=True,
        )
        if not decoded["ok"]:
            errors.append(
                f"{entry.name}: {decoded.get('code', 'RECOVERY_CONFLICT')}: "
                f"{decoded.get('detail', 'unparseable receipt')}"
            )
            continue
        member = seen.get(entry.name)
        if member is None:
            continue  # membership divergence already reported
        if hashlib.sha256(entry.manifest_raw).hexdigest() != member.get("manifest_sha256"):
            errors.append(f"{entry.name}: receipt content digest disagrees with the projection")
        progress_digest = (
            hashlib.sha256(entry.progress_raw).hexdigest()
            if entry.progress_raw is not None
            else None
        )
        if progress_digest != member.get("progress_sha256"):
            errors.append(f"{entry.name}: progress digest disagrees with the projection")
    # T-2357: locators are the hot path's ONLY map from an operation to its
    # members. A projection can carry a valid head, valid segments and every
    # receipt byte and still answer wrong: a locator advertising a name no
    # segment carries makes every query for that operation fail closed, and an
    # ABSENT locator for an operation that HAS settled receipts answers a
    # silent zero matches -- false-negative evidence this validator exists to
    # refuse. Prove both directions against the final membership.
    membership: dict[str, set[str]] = {}
    for name, member in seen.items():
        operation = member.get("operation")
        if isinstance(operation, str) and operation:
            membership.setdefault(operation, set()).add(name)
    locator_ops: set[str] = set()
    try:
        locator_files = sorted(_index_path(root, f"{INDEX_DIR_REL}/loc").glob("*.json"))
    except OSError:
        locator_files = []
    for path in locator_files:
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            errors.append(f"loc/{path.name}: unreadable locator")
            continue
        operation = document.get("operation") if isinstance(document, dict) else None
        if not isinstance(operation, str) or not operation:
            errors.append(f"loc/{path.name}: locator names no operation")
            continue
        locator_ops.add(operation)
        entries = _read_locator(root, operation)
        if entries is None:
            errors.append(f"loc/{path.name}: untrusted locator for {operation!r}")
            continue
        advertised: set[str] = set()
        for entry in entries:
            loc = entry["loc"]
            segment = segment_cache.get(loc)
            if segment is None:
                errors.append(f"loc/{path.name}: locator names untrusted segment {loc}")
                continue
            carried = {
                member.get("name")
                for member in segment[1]
                if member.get("operation") == operation
            }
            advertised.update(entry["names"])
            stale = sorted(set(entry["names"]) - carried)
            if stale:
                errors.append(
                    f"loc/{path.name}: locator advertises names the segment "
                    f"does not carry: {stale[:3]}"
                )
        expected = membership.get(operation, set())
        if advertised != expected:
            errors.append(
                f"loc/{path.name}: locator membership diverges "
                f"(missing {sorted(expected - advertised)[:3]}, "
                f"extra {sorted(advertised - expected)[:3]})"
            )
    for operation in sorted(membership):
        if operation not in locator_ops:
            errors.append(
                f"loc/{_locator_key(operation)}.json: locator missing for "
                f"settled operation {operation!r}"
            )
    # T-2363: the head binds the exact locator key set; prove it against the
    # directory in both directions so the head can never claim a locator that
    # is gone or hide one that exists.
    head_keys = payload.get("locator_keys")
    if (
        not isinstance(head_keys, list)
        or not all(isinstance(key, str) and key for key in head_keys)
        or len(set(head_keys)) != len(head_keys)
    ):
        errors.append(f"{HEAD_REL}: locator key set is absent or malformed")
    else:
        disk_keys = {path.stem for path in locator_files}
        missing_keys = sorted(set(head_keys) - disk_keys)
        extra_keys = sorted(disk_keys - set(head_keys))
        if missing_keys or extra_keys:
            errors.append(
                f"{HEAD_REL}: locator key set diverges "
                f"(missing {missing_keys[:3]}, extra {extra_keys[:3]})"
            )
    return not errors, errors


def operation_receipts_bounded(root: Path, operation: str):
    """The bounded hot path behind semantic_receipts_for_operation_safe.

    Returns (records, errors, projection_used):

    * projection ABSENT -> ([], (), False): the caller falls back to the
      canonical whole-history scan (read-only, never mutates).
    * projection present but UNTRUSTED (corrupt head/segment/locator, digest
      mismatch on a relevant receipt, staleness against the namespace) ->
      ([], errors, True): fail closed. Corruption never becomes negative
      evidence, and the caller never silently scans around it.
    * projection trusted -> (records, (), True): only the locator, the
      relevant segment(s), the active tail, and the matched receipts' exact
      bytes were read.
    """
    root = Path(root)
    from .journal import (
        OPS_DIR,
        SETTLED_DIR,
        _receipt_namespace_entries,
        decode_operation_record,
    )
    from .paths import project_lineage_identity

    # ABSENT versus UNTRUSTED are different answers. A missing head means the
    # projection was never established: the caller falls back to the
    # canonical whole-history scan. Bytes that exist but fail verification
    # are corrupt authority: fail closed, never scan around them.
    head_path = _index_path(root, HEAD_REL)
    head = _read_head(root)
    if head is None:
        if head_path.exists():
            if _head_is_legacy_v2(root):
                # An honestly published pre-token v2 projection can never
                # carry the freshness authority: treat it exactly like an
                # ABSENT projection (read-only fallback; the next settlement
                # rebuilds). Tampered bytes do not gain anything here -- the
                # fallback is the strict whole-history scan itself.
                return [], (), False
            return [], (f"{HEAD_REL}: untrusted projection head; refusing bounded trust",), True
        return [], (), False
    payload, _ = head
    lineage = project_lineage_identity(root)
    if payload.get("lineage") != lineage:
        return [], (f"{HEAD_REL}: projection lineage mismatch; refusing bounded trust",), True

    # Staleness: ONE directory stat compares the namespace freshness token.
    # A crash between the receipt move and the advance leaves a directory
    # the head never saw -- detected without listing a single entry and
    # without opening a single receipt.
    token = _settled_dir_token(root)
    if token is None:
        return [], ("settled namespace unreadable; refusing bounded trust",), True
    if token != payload.get("settled_dir_mtime_ns"):
        return [], (
            f"{HEAD_REL}: projection stale (settled namespace token mismatch); "
            f"canonical settlement rebuilds it",
        ), True

    # T-2363: the head binds the exact locator key set. A head published by an
    # older engine carries none: answer from the strict whole-history scan
    # (honest, slower; the next settlement rebuilds). A head whose bound set
    # disagrees with the directory is corruption -- fail closed, never answer
    # a silent subset of the receipts the operation actually has.
    head_keys = payload.get("locator_keys")
    if head_keys is None:
        return [], (), False
    if (
        not isinstance(head_keys, list)
        or not all(isinstance(key, str) and key for key in head_keys)
        or len(set(head_keys)) != len(head_keys)
    ):
        return [], (
            f"{HEAD_REL}: locator key set is malformed; refusing bounded trust",
        ), True
    try:
        disk_keys = {
            path.stem
            for path in _index_path(root, f"{INDEX_DIR_REL}/loc").glob("*.json")
        }
    except OSError:
        return [], ("locator directory unreadable; refusing bounded trust",), True
    if disk_keys != set(head_keys):
        missing = sorted(set(head_keys) - disk_keys)
        extra = sorted(disk_keys - set(head_keys))
        return [], (
            f"{HEAD_REL}: locator key set diverges from the head "
            f"(missing {missing[:3]}, extra {extra[:3]})",
        ), True

    records: list[dict] = []
    errors: list[str] = []
    root_resolved = root.resolve()

    # Active tail: every settlement's most recent members.
    tail = _read_segment(root, ACTIVE_ID)
    if tail is None:
        return [], (f"{ACTIVE_ID}.json: untrusted active tail",), True
    tail_members, tail_root = tail[1], tail[2]
    if tail_root != payload.get("active_root"):
        return [], (f"{ACTIVE_ID}.json: tail root disagrees with head",), True

    locator = _read_locator(root, operation)
    if locator is None:
        # ABSENT locator: this operation never settled (zero matches below).
        # CORRUPT locator: bytes exist but fail verification -- fail closed
        # instead of inventing a zero-match answer.
        if _locator_path(root, operation).exists():
            return [], (
                f"loc/{_locator_key(operation)}.json: untrusted locator for {operation!r}",
            ), True
        locator = []

    referenced = {entry["loc"]: set(entry["names"]) for entry in locator}
    if ACTIVE_ID in referenced:
        tail_hits = [m for m in tail_members if m.get("operation") == operation]
        tail_names = {m.get("name") for m in tail_hits}
        if not referenced[ACTIVE_ID].issubset(tail_names):
            return [], (
                f"{ACTIVE_ID}.json: locator advertises names the tail does not carry",
            ), True
        records.extend(
            _load_members(
                root,
                SETTLED_DIR,
                tail_hits,
                errors,
                decode_operation_record,
                resolved_root=root_resolved,
            )
        )
        referenced.pop(ACTIVE_ID)

    for segment_id, wanted in referenced.items():
        segment = _read_segment(root, segment_id)
        if segment is None:
            return [], (f"{segment_id}.json: untrusted segment",), True
        _sid, members, segment_root = segment
        if payload.get("latest_sealed_id") == segment_id:
            if segment_root != payload.get("latest_sealed_root"):
                return [], (f"{segment_id}.json: root disagrees with head",), True
        hits = [m for m in members if m.get("operation") == operation]
        hit_names = {m.get("name") for m in hits}
        if not wanted.issubset(hit_names):
            return [], (
                f"{segment_id}.json: locator advertises names the segment does not carry",
            ), True
        records.extend(
            _load_members(
                root,
                SETTLED_DIR,
                hits,
                errors,
                decode_operation_record,
                resolved_root=root_resolved,
            )
        )
        if errors:
            return [], errors, True

    # Unresolved (ops) namespace: bounded active tail, unchanged semantics.
    ops_entries = list(_receipt_namespace_entries(root / OPS_DIR))
    for entry in ops_entries:
        if entry.structural_error is not None or entry.op_dir is None:
            errors.append(
                f"{entry.name}: CORRUPT_JOURNAL: "
                f"{entry.structural_error or 'invalid receipt structure'}"
            )
            continue
        decoded = decode_operation_record(
            root,
            entry.op_dir,
            raw=entry.manifest_raw,
            progress_raw=entry.progress_raw,
            progress_captured=True,
            resolved_root=root_resolved,
        )
        if not decoded["ok"]:
            errors.append(
                f"{entry.name}: {decoded.get('code', 'RECOVERY_CONFLICT')}: "
                f"{decoded.get('detail', 'unparseable operation receipt')}"
            )
            continue
        if decoded["record"].get("operation") == operation:
            records.append(decoded["record"])

    if errors:
        return [], errors, True

    from .board import iso_utc_sort_key
    from .journal import SETTLED as _SETTLED_STATUSES, _recovery_identity_binding

    # Live project binding on every returned record (the same gate the
    # whole-history snapshot applies): foreign-lineage receipts are excluded
    # as errors, never silently returned.
    kept: list[dict] = []
    for record in records:
        if record.get("project_lineage") is None and record.get("status") in _SETTLED_STATUSES:
            kept.append(record)
            continue
        binding = _recovery_identity_binding(root, record, live_lineage=lineage)
        if binding["ok"]:
            kept.append(record)
        else:
            errors.append(
                f"foreign-lineage/identity receipt excluded: {record.get('op_id', '')}"
            )
    if errors:
        return [], errors, True

    import datetime as _datetime

    _earliest = iso_utc_sort_key("0001-01-01T00:00:00Z") or _datetime.datetime.min.replace(
        tzinfo=_datetime.timezone.utc
    )
    kept.sort(
        key=lambda r: (iso_utc_sort_key(r.get("created_at", "")) or _earliest, r.get("op_id", ""))
    )
    return kept, (), True


def _load_members(
    root: Path,
    settled_rel: str,
    members,
    errors,
    decode_operation_record,
    *,
    resolved_root: Path | None = None,
):
    """Open, digest-verify, and strictly decode the matched members only."""
    records = []
    for member in members:
        name = member.get("name")
        op_dir = root / settled_rel / str(name)
        try:
            manifest_raw = (op_dir / "operation.json").read_bytes()
        except OSError as exc:
            errors.append(f"{name}: operation.json unreadable ({type(exc).__name__}): {exc}")
            return records
        digest = hashlib.sha256(manifest_raw).hexdigest()
        if digest != member.get("manifest_sha256"):
            errors.append(
                f"{name}: settled receipt content digest mismatch; refusing bounded trust"
            )
            return records
        progress_raw = None
        progress_path = op_dir / "progress.json"
        if progress_path.is_file():
            try:
                progress_raw = progress_path.read_bytes()
            except OSError as exc:
                errors.append(f"{name}: progress.json unreadable ({type(exc).__name__}): {exc}")
                return records
        progress_digest = (
            hashlib.sha256(progress_raw).hexdigest() if progress_raw is not None else None
        )
        if progress_digest != member.get("progress_sha256"):
            errors.append(
                f"{name}: settled progress content digest mismatch; refusing bounded trust"
            )
            return records
        decoded = (
            decode_operation_record(
                root,
                op_dir,
                raw=manifest_raw,
                progress_raw=progress_raw,
                progress_captured=True,
                resolved_root=resolved_root,
            )
            if resolved_root is not None
            else decode_operation_record(
                root,
                op_dir,
                raw=manifest_raw,
                progress_raw=progress_raw,
                progress_captured=True,
            )
        )
        if not decoded["ok"]:
            errors.append(
                f"{name}: {decoded.get('code', 'RECOVERY_CONFLICT')}: "
                f"{decoded.get('detail', 'unparseable receipt')}"
            )
            return records
        records.append(decoded["record"])
    return records
