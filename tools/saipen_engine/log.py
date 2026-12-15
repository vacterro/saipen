"""LOG event parsing -- the shared primitive."""

from __future__ import annotations

import re

import hashlib
import json
import os
import stat
from dataclasses import dataclass
from collections import deque
from pathlib import Path
from typing import Iterable

LOG_RE = re.compile(
    r"^- (\d{2}[./]\d{2}[./]\d{2} \d{2}:\d{2} )?"
    r"\[E-(\d+)\]"
    r"(?: \[parent: E-(\d+)\])?"
    r"(?: \[(T-[^\]]*)\])?"
    r"(?: \[agent: ([^\]]+)\])?"
    r"(?: \[op: ([^\]]+)\])?"
    r" ([A-Z]+): (.*)$"
)


#: An id a line CLAIMS, even when the line is otherwise illegal.
#:
#: The history is append-only, so an id that appears anywhere in it is spent --
#: the same rule this module already applies to ticket ids ("its ID reserved
#: forever"). A malformed line does not give its id back. Measured on _SAITULS,
#: 17.09.26: three checkpoint lines had lost their leading `- `, so the parser
#: filed them as illegal and the tail was computed from the parsable events
#: alone. The next allocation therefore handed out E-1300 a SECOND time, and
#: `recover`'s own repair proposal was refused FLOOR duplicate event id -- the
#: repair could name itself but could never apply. Reserving what a damaged
#: line claims costs a gap in the numbering; reusing it costs the ledger.
_DECLARED_EVENT_RE = re.compile(r"\[E-(\d+)\]")


def declared_event_id(line: str) -> int | None:
    match = _DECLARED_EVENT_RE.search(line)
    return int(match.group(1)) if match else None


def parse_log_line(line: str) -> dict | None:
    """Parse one LOG line into {date, event, parent, ticket, agent, op_id,
    taxonomy, text} or None. The optional RFC Р’В§ 1.2 date is captured (not
    discarded) so consumers can report the event's own timestamp."""
    m = LOG_RE.match(line)
    if not m:
        return None
    return {
        "date": m.group(1).rstrip() if m.group(1) else None,
        "event": int(m.group(2)),
        "parent": int(m.group(3)) if m.group(3) else None,
        "ticket": m.group(4),
        "agent": m.group(5),
        "op_id": m.group(6),
        "taxonomy": m.group(7),
        "text": m.group(8),
    }


class LogEventError(ValueError):
    """A proposed event cannot form one legal LOG line; no file was written."""


def _event_input_error(*, message, ticket, agent, now, op_id) -> str:
    """Name the input fault without echoing arbitrary message/identity content."""
    separators = "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"
    for field, value in (("ticket", ticket), ("agent", agent), ("op_id", op_id),
                         ("now", now), ("message", message)):
        if value is None:
            continue
        for offset, character in enumerate(str(value)):
            delimiter = field in ("ticket", "agent", "op_id") and character == "]"
            if character in separators or delimiter:
                return (
                    f"proposed LOG event {field} contains illegal character {character!a} "
                    f"(U+{ord(character):04X}) at character {offset + 1}; no event was written"
                )
    if now is not None and not re.fullmatch(r"\d{2}[./]\d{2}[./]\d{2} \d{2}:\d{2}", str(now)):
        return (
            "proposed LOG event now must have DD.MM.YY HH:MM or DD/MM/YY HH:MM format; "
            "no event was written"
        )
    if ticket and not str(ticket).startswith("T-"):
        return "proposed LOG event ticket must begin with T-; no event was written"
    return "proposed LOG event metadata does not match the LOG grammar; no event was written"


def _segment_number(path: Path | str) -> int:
    name = Path(path).name
    m = re.match(r"^LOG-(\d+)\.md$", name)
    return int(m.group(1)) if m else -1


def _is_reparse(info) -> bool:
    """Windows reparse point (junction/symlink/symlinked-dir) probe."""
    return bool(getattr(info, "st_file_attributes", 0) & 0x400)


class HistoryOwnershipError(ValueError):
    """A canonical history node is a symlink/junction/reparse or a non-regular
    file, or its container is (second-wave P1).

    History identity is ownership-safe: `is_dir()/is_file()/read_bytes()` all
    FOLLOW symlink/reparse nodes, which would let a history consume evidence
    outside the project. Refusing before reading keeps external bytes out of
    the digest and the ledger."""

    pass


def history_paths(project_root: Path | str) -> list[Path]:
    """All canonical LOG paths in strict numeric order: sealed LOG-N + active LOG.md."""
    root = Path(project_root)
    logs_dir = root / ".saipen" / "logs"
    sealed = []
    if logs_dir.is_dir():
        for p in logs_dir.iterdir():
            if p.is_file() and _segment_number(p) >= 0:
                sealed.append(p)
        sealed.sort(key=_segment_number)
    active = root / ".saipen" / "LOG.md"
    return [*sealed, active]


#: CORE "LOG.md": the cap of the ACTIVE segment. Crossing either bound makes
#: the active LOG due for sealing. The validator's `log-soft-cap` finding and
#: the operation that clears it (`operations.seal_log`) both read the two
#: numbers from here (T-1640): while the validator held its own copy, the cap
#: was a sentence one module printed and no module could act on.
ACTIVE_LOG_MAX_LINES = 300
ACTIVE_LOG_MAX_BYTES = 64 * 1024


def seal_due(line_count: int, byte_count: int) -> bool:
    """Whether an active LOG of this size has crossed its cap."""
    return line_count > ACTIVE_LOG_MAX_LINES or byte_count > ACTIVE_LOG_MAX_BYTES


def next_segment_rel(project_root: Path | str) -> str:
    """The project-relative path of the next monotonic sealed segment."""
    newest = max((_segment_number(p) for p in history_paths(project_root)), default=0)
    return f".saipen/logs/LOG-{max(newest, 0) + 1:03d}.md"


def _validate_history_ownership(root: Path, logs_dir: Path) -> list[Path]:
    """lstat every canonical history node and reject symlink/junction/reparse
    or non-regular files BEFORE any bytes are read (second-wave P1).

    Returns the validated immutable list of paths in numeric order to avoid
    duplicate stat/enumeration.
    """
    try:
        logs_info = logs_dir.lstat()
    except FileNotFoundError:
        logs_info = None  # genuinely absent logs dir -> no sealed container
    except OSError as exc:
        raise HistoryOwnershipError(
            f"logs container .saipen/logs unreadable ({type(exc).__name__}): {exc}"
        )
    if logs_info is not None:
        if os.path.islink(logs_dir) or _is_reparse(logs_info):
            raise HistoryOwnershipError(
                "logs container .saipen/logs is a symlink/junction/reparse "
                "point; refusing to read history from outside the project"
            )
        if not stat.S_ISDIR(logs_info.st_mode):
            raise HistoryOwnershipError(
                ".saipen/logs exists but is not a directory; refusing to read history through it"
            )

    sealed = []
    if logs_info is not None:
        for p in logs_dir.iterdir():
            if _segment_number(p) >= 0:
                sealed.append(p)
        sealed.sort(key=_segment_number)

    active = root / ".saipen" / "LOG.md"
    paths = [*sealed, active]

    for p in paths:
        try:
            info = p.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise HistoryOwnershipError(
                f"history node {p.name} unreadable ({type(exc).__name__}): {exc}"
            )
        if os.path.islink(p) or _is_reparse(info) or not stat.S_ISREG(info.st_mode):
            raise HistoryOwnershipError(
                f"history node {p.name} is a symlink/junction/reparse or "
                f"non-regular file; refusing to read external bytes"
            )
    return paths


def _require_canonical_active_log(path: Path, raw: bytes) -> None:
    """Apply checkpoint encoding law only to the active LOG segment."""
    if path.name != "LOG.md":
        return
    from . import codec

    if not codec.is_canonical_encoding(raw):
        raise HistoryOwnershipError("active LOG.md is not canonical UTF-8 without a BOM")


@dataclass(frozen=True)
class HistorySnapshot:
    """ONE non-persistent pass over the complete LOG history.

    Holds the exact raw-byte hash, the combined LF-normalised text, the
    global max E-ID, the parsed events and the `file:line` of every line that
    is NEITHER blank, a heading, nor a legal event -- all derived from a single
    read of every numeric sealed segment + active LOG. Consumers request
    one snapshot per command and reuse it; nothing is cached across
    commands, so append/seal changes are immediately visible.

    `illegal_lines` exists because a snapshot that only collects what PARSES
    cannot tell "no events here" from "a forged line the parser refused": the
    immutable-ledger contract (P0#2) needs both halves out of the same pass.
    """

    hash: str
    text: str
    tail: int | None
    events: tuple[dict, ...]
    illegal_lines: tuple[str, ...] = ()
    # The EXACT raw event lines, retained from the SAME single parse pass
    # (T-1014): every line `parse_log_line` accepted, in file order. Context
    # projections reuse these verbatim instead of re-parsing `text` a second
    # time, so the complete history is parsed exactly once per capture.
    event_lines: tuple[str, ...] = ()
    # PERF-004: the highest ticket ID referenced anywhere in the complete
    # history (sealed + active), computed during the same single parse pass.
    # Ticket IDs that exist ONLY in sealed history remain permanently
    # reserved, so allocation must never consult only the active LOG/BOARD.
    max_ticket_id: int = 0
    # SAIHANDOFF 30.11.26: the exact child->missing-parent edges this project
    # has owner-accepted as a retired historical boundary (history_retention).
    # The contract check excuses ONLY these pairs; every other ledger damage
    # class stays fully armed. Empty for a project with no acceptance record.
    accepted_edges: frozenset = frozenset()


def _accepted_retention_edges(project_root: Path | str) -> frozenset:
    """The exact retired parent edges this project accepted, fail-closed."""
    from .history_retention import accepted_edges

    try:
        return frozenset(accepted_edges(project_root))
    except (OSError, ValueError):
        return frozenset()


#: How many events a routing summary keeps verbatim. Routing asks what the
#: newest events say, not what every sealed event ever said; the bound is what
#: makes the summary O(1) in lifetime event count.
ROUTING_TAIL_EVENTS = 16
#: The same bound on each diagnostic list. A hostile or damaged ledger must not
#: be able to trade one linear structure for another.
ROUTING_DIAGNOSTIC_CAP = 32


@dataclass(frozen=True)
class HistoryRoutingSummary:
    """The routing facts of the complete LOG history, retained in O(1) events.

    PERF-005. `read_history_snapshot(..., lean=True)` dropped the combined
    `text` and the `event_lines` renderings but still appended one parsed dict
    per LIFETIME event and returned `tuple(events)`, so both time and peak
    memory stayed linear in the project's whole history (measured through the
    production reader: 50 000 events -> 0.25 s, 42.96 MB peak, 34.2 MB of it
    RETAINED). This summary is the same single pass with no per-event
    retention: it keeps the framed `hash`, `tail`, `illegal_lines`,
    `max_ticket_id`, the event count, the duplicate/parent/ordering evidence,
    and the newest `ROUTING_TAIL_EVENTS` events.

    What is still linear, deliberately: the SEEN-ID SET the duplicate and
    parent checks consume (plain ints, no dicts, no strings -- ~2.6 MB at 50k
    events against the 18.6 MB of per-event dicts it replaces) and
    `illegal_lines`, which is already unbounded in the full snapshot and must
    stay identical to it. Every diagnostic list is capped at
    `ROUTING_DIAGNOSTIC_CAP` so a damaged ledger cannot trade one linear
    structure for another.

    It is a ROUTING view, not an audit one: a caller that renders history,
    plans a mutation or forensically inspects an event must use
    `read_history_snapshot`, which is unchanged.
    """

    hash: str
    tail: int | None
    illegal_lines: tuple[str, ...]
    max_ticket_id: int
    event_count: int
    #: E-IDs the complete history records more than once. The immutable-ledger
    #: contract forbids reuse, so this is evidence, not a diagnostic detail.
    duplicate_event_ids: tuple[int, ...]
    #: `parent: E-n` that names a later event, an event already passed, or an
    #: E-ID this history never recorded.
    ordering_errors: tuple[str, ...]
    #: The newest `ROUTING_TAIL_EVENTS` parsed events, oldest first.
    routing_events: tuple[dict, ...] = ()


def _normalised_doc_text(raw: bytes) -> str:
    """Decode exactly as `codec.read_doc` would (LF-normalised text)."""
    from . import codec

    text, _encoding, _bom = codec._decode(raw)
    return text.replace("\r\n", "\n").replace("\r", "\n")


ACTIVE_TICKET_BLOCK_MARKER = "ticket block via SAIOPS (active)"
STRUCTURAL_DETAIL_TAG = "structural_event: ticket-block-active"


@dataclass(frozen=True)
class ActiveTicketBlockStructure:
    """Machine-owned identity for the narrow active-ticket block exception."""

    dependency_ticket: str | None = None


def active_ticket_block_structure(
    dependency_ticket: str | None = None,
) -> ActiveTicketBlockStructure:
    """Build active-block structure without accepting caller prose."""
    if dependency_ticket is not None and re.fullmatch(r"T-\d+", dependency_ticket) is None:
        raise ValueError(
            "active ticket block dependency must be a canonical T-### identity"
        )
    return ActiveTicketBlockStructure(dependency_ticket)


def structural_event_prefix(structure: ActiveTicketBlockStructure) -> str:
    """Render the canonical semantic marker preserved by compaction."""
    structure = active_ticket_block_structure(structure.dependency_ticket)
    prefix = ACTIVE_TICKET_BLOCK_MARKER
    if structure.dependency_ticket is not None:
        prefix += f" -- dependency {structure.dependency_ticket}"
    return prefix


def structural_event_record(structure: ActiveTicketBlockStructure) -> dict:
    """Metadata binding for one machine-owned compact event structure."""
    structure = active_ticket_block_structure(structure.dependency_ticket)
    return {
        "kind": "ticket_block",
        "active": True,
        "dependency_ticket": structure.dependency_ticket,
    }


def _structure_from_record(record) -> ActiveTicketBlockStructure | None:
    if not isinstance(record, dict):
        return None
    if set(record) != {"kind", "active", "dependency_ticket"}:
        return None
    if record.get("kind") != "ticket_block" or record.get("active") is not True:
        return None
    try:
        return active_ticket_block_structure(record.get("dependency_ticket"))
    except ValueError:
        return None


_STRUCTURAL_DETAIL_MESSAGE = re.compile(
    rf"^(?P<prefix>{re.escape(ACTIVE_TICKET_BLOCK_MARKER)}"
    rf"(?: -- dependency (?P<dependency>T-\d+))?) -- "
    rf"{re.escape(STRUCTURAL_DETAIL_TAG)} -- detail_ref:\s*(?P<reference>\S+)$"
)
_PLAIN_DETAIL_MESSAGE = re.compile(r"^detail_ref:\s*(?P<reference>\S+)$")


def compact_detail_reference(
    text: str,
) -> tuple[str, ActiveTicketBlockStructure | None] | None:
    """Parse only canonical compact-detail messages, never arbitrary prose."""
    if not text or "detail_ref:" not in text:
        return None
    text = text.strip()
    structural = _STRUCTURAL_DETAIL_MESSAGE.fullmatch(text)
    if structural is not None:
        structure = active_ticket_block_structure(structural.group("dependency"))
        if structural.group("prefix") != structural_event_prefix(structure):
            return None
        return structural.group("reference"), structure
    plain = _PLAIN_DETAIL_MESSAGE.fullmatch(text)
    if plain is None:
        return None
    return plain.group("reference"), None


#: Where `log_compaction` is allowed to have put those bytes, and nowhere else.
_DETAIL_ROOT = ".saipen/recovery/log-detail/"
#: Last resolution telemetry kept for compatibility with existing diagnostics.
#: Entries are never reused as authority: every validation pass re-reads bytes,
#: so same-process tampering cannot hide behind a previously valid resolution.
_DETAIL_CACHE: dict[str, str | None] = {}


def _restored_detail_text(
    root: Path,
    parsed: dict,
    *,
    binding: tuple[str | None, str] | None = None,
    root_identity: str | None = None,
) -> tuple[str | None, str | None]:
    """Return ``(reference, original message)`` for a proved compact event.

    `log_compaction` replaces any event over `MAX_NEW_EVENT_BYTES` with one
    bounded detail-reference line and calls that lossless -- which it is on
    disk, and was not for any reader. `verification_evidence`,
    `regression_evidence` and `structural_marker_events` all classify on event
    TEXT, so a verdict long enough to be compacted carried no PASS token, no
    `conf: high` and no evidence marker, and the ticket read as unproven. The
    more a pass recorded, the less it counted.

    Decoding is proof, not trust: the reference must sit inside the compaction
    directory, the bytes must hash to the digest the metadata recorded, and the
    restored line must be the SAME event id. Anything else leaves the compacted
    text standing, so a missing or tampered detail file can never invent a
    verdict -- it only fails the way it already failed.

    T-2090 (night-4 W1c): `root_identity` is the caller's pre-resolved
    `root.resolve().as_posix()` -- one resolve per HISTORY PASS, not one per
    compacted event (795 per pass on this tree, each a full ntpath
    realpath). The identity is still COMPUTED fresh per call when not
    supplied, so standalone callers keep identical behavior.
    """
    compact = compact_detail_reference(str(parsed.get("text") or ""))
    if compact is None:
        return None, None
    reference, structure = compact
    # The key is the RESOLVED root: two projects reached by the same spelling
    # -- `read_history_events(".")` from two working directories in one process
    # -- would otherwise share entries, and the digest is checked when the file
    # is read, not when the cache is hit, so a collision would serve another
    # project's verdict rather than refuse it.
    if root_identity is None:
        try:
            root_identity = root.resolve().as_posix()
        except OSError:
            return reference, None
    cache_key = f"{root_identity}|{reference}|{parsed.get('event')}"
    restored = _read_detail_text(root, reference, parsed, structure, binding=binding)
    _DETAIL_CACHE[cache_key] = restored
    return reference, restored


def _owned_detail_bytes(root: Path, reference: str) -> bytes | None:
    """One detail node's bytes, under the rule every history node already obeys.

    Containment and the digest bound what the path may SAY and what it must
    CONTAIN; neither says where the node resolves to. `_validate_history_ownership`
    lstats each LOG segment and refuses a symlink, junction, reparse point or
    non-regular file before reading a byte, exactly so history cannot consume
    evidence from outside the project, and a detail file is history.
    """
    normalized = reference.replace("\\", "/").lstrip("/")
    if ".." in normalized.split("/") or not normalized.startswith(_DETAIL_ROOT):
        return None
    node = root / normalized
    try:
        info = node.lstat()
        if os.path.islink(node) or _is_reparse(info) or not stat.S_ISREG(info.st_mode):
            return None
        return node.read_bytes()
    except OSError:
        return None


def _read_detail_text(
    root: Path,
    reference: str,
    parsed: dict,
    structure: ActiveTicketBlockStructure | None,
    *,
    binding: tuple[str | None, str] | None = None,
) -> str | None:
    metadata_raw = _owned_detail_bytes(root, reference)
    if metadata_raw is None:
        return None
    try:
        metadata = json.loads(metadata_raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(metadata, dict):
        return None
    from .paths import history_bound_here

    expected = {
        "schema_version": 1,
        "operation": "log_event_externalization",
        "status": "COMMITTED",
        "event_id": f"E-{parsed.get('event')}",
        "ticket_id": parsed.get("ticket"),
        "source": ".saipen/LOG.md",
        "metadata_path": reference,
        "lossless": True,
    }
    if not {*expected, "project_identity", "project_lineage"}.issubset(metadata) or any(
        metadata.get(key) != value for key, value in expected.items()
    ):
        return None
    # T-1514: the lineage binds history, never the checkout path.
    # T-1904: pass proven binding down to avoid re-proving per compacted event.
    if not history_bound_here(
        metadata.get("project_identity"),
        metadata.get("project_lineage"),
        root,
        binding=binding,
    ):
        return None
    externalization = metadata.get("externalization_event")
    if not isinstance(externalization, dict) or externalization.get(
        "operation_id"
    ) != parsed.get("op_id"):
        return None
    if structure is None:
        if "structural_event" in metadata:
            return None
    else:
        recorded_structure = _structure_from_record(metadata.get("structural_event"))
        if recorded_structure != structure:
            return None
    raw = _owned_detail_bytes(root, str(metadata.get("original_event_path") or ""))
    if raw is None:
        return None
    if metadata.get("original_event_bytes") != len(raw):
        return None
    if hashlib.sha256(raw).hexdigest() != metadata.get("original_event_sha256"):
        return None
    lines = _normalised_doc_text(raw).splitlines()
    if len(lines) != 1:
        return None
    line = lines[0]
    full = parse_log_line(line)
    if full is None:
        return None
    for key in ("date", "event", "parent", "ticket", "agent", "op_id", "taxonomy"):
        if full.get(key) != parsed.get(key):
            return None
    if structure is not None and not str(full.get("text") or "").startswith(
        structural_event_prefix(structure) + " -- "
    ):
        return None
    return full.get("text")


def read_history_snapshot(
    project_root: Path | str, *, lean: bool = False
) -> HistorySnapshot:
    """One pass over the complete LOG history (sealed + active).

    Each segment file is opened exactly once; the exact raw bytes feed the
    hash and the decoded text feeds parsing and the combined text. Event
    ordering and parser semantics are identical to the historical
    per-consumer readers.

    Second-wave P1 ownership: every canonical history node is lstat-checked
    first and symlink/junction/reparse/non-regular nodes are refused before
    any bytes are read (HistoryOwnershipError), so history can never consume
    evidence from outside the project. The digest is FRAMED per node --
    canonical relative path + raw length + raw bytes -- so different segment
    layouts with identical concatenation, a resegment, or an added empty
    numeric segment all change the hash.

    PERF-005: `lean=True` omits the O(history-text) `text` and `event_lines`
    renderings that read-only routing commands never consume, while keeping
    hash, tail, parsed events, illegal-line diagnostics and max_ticket_id.
    The hash framing, read count and parse pass are byte-identical either way.
    """
    root = Path(project_root)
    from .paths import history_project_binding

    binding = history_project_binding(root)
    logs_dir = root / ".saipen" / "logs"
    valid_paths = _validate_history_ownership(root, logs_dir)
    h = hashlib.sha256()
    chunks: list[str] = []
    events: list[dict] = []
    tail = None
    event_lines: list[str] = []
    illegal: list[str] = []
    max_ticket_id = 0
    # T-2090 (night-4 W1c): resolve the project identity once per pass and
    # hand it to every compacted-event restoration instead of letting each
    # re-walk ntpath realpath.
    try:
        _root_identity = root.resolve().as_posix()
    except OSError:
        _root_identity = None
    for p in valid_paths:
        try:
            raw = p.read_bytes()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise HistoryOwnershipError(
                f"history node {p.name} unreadable ({type(exc).__name__}): {exc}"
            )
        _require_canonical_active_log(p, raw)
        rel = p.relative_to(root).as_posix()
        # FRAMED digest identity (second-wave P1): canonical relative path,
        # then raw length, then raw bytes -- so resegmenting, renaming, or
        # adding an empty numeric segment all change the hash, and two
        # different segment layouts cannot collide on concatenation alone.
        h.update(rel.encode("utf-8"))
        h.update(str(len(raw)).encode("ascii"))
        h.update(raw)
        text = _normalised_doc_text(raw)
        if not lean:
            chunks.append(text)
        for idx, line in enumerate(text.splitlines()):
            parsed = parse_log_line(line)
            if parsed is not None:
                reference, restored = _restored_detail_text(
                    root, parsed, binding=binding, root_identity=_root_identity
                )
                if reference is not None:
                    parsed["detail_ref"] = reference
                    parsed["detail_integrity"] = (
                        "valid" if restored is not None else "invalid"
                    )
                if restored is not None:
                    parsed["text"] = restored
                events.append(parsed)
                if tail is None or parsed["event"] > tail:
                    tail = parsed["event"]
                # Retain the ORIGINAL legal raw line in the same pass (T-1014)
                # so context projections reuse it verbatim -- no second parse.
                if not lean:
                    event_lines.append(line)
                # PERF-004: derive the history-wide max ticket ID during the
                # authoritative parse. A ticket ref in old sealed history keeps
                # its ID reserved forever.
                t = parsed.get("ticket")
                if t:
                    m = re.match(r"T-(\d+)$", t)
                    if m:
                        tid = int(m.group(1))
                        if tid > max_ticket_id:
                            max_ticket_id = tid
                continue
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            illegal.append(f"{p.name}:{idx + 1}: not a legal LOG event: {stripped[:80]!r}")
    for problem in illegal:
        claimed = declared_event_id(problem)
        if claimed is not None and (tail is None or claimed > tail):
            tail = claimed
    snapshot = HistorySnapshot(
        hash=h.hexdigest()[:16],
        text="" if lean else "\n".join(chunks),
        tail=tail,
        events=tuple(events),
        illegal_lines=tuple(illegal),
        event_lines=() if lean else tuple(event_lines),
        max_ticket_id=max_ticket_id,
        accepted_edges=_accepted_retention_edges(root),
    )
    return snapshot


def read_history_routing_summary(project_root: Path | str) -> HistoryRoutingSummary:
    """ONE pass over the complete LOG history, retaining O(1) events (PERF-005).

    Same framing, same parse, same ownership refusal as
    `read_history_snapshot`: every canonical history node is lstat-checked
    first (`HistoryOwnershipError`), each segment is opened exactly once, and
    `hash` is FRAMED per node so a resegment still changes it. What differs is
    only what the pass KEEPS -- nothing per lifetime event except the newest
    `ROUTING_TAIL_EVENTS`, so memory is flat in history size.

    `tail` is derived by the same rule the snapshot uses, including the
    `_SAITULS` 17.09.26 case: an id a damaged line still CLAIMS is spent, so
    the illegal-line pass can raise the tail above the highest parsable event.
    """
    root = Path(project_root)
    from .paths import history_project_binding

    binding = history_project_binding(root)
    logs_dir = root / ".saipen" / "logs"
    valid_paths = _validate_history_ownership(root, logs_dir)
    h = hashlib.sha256()
    illegal: list[str] = []
    routing: deque[dict] = deque(maxlen=ROUTING_TAIL_EVENTS)
    duplicates: list[int] = []
    ordering: list[str] = []
    max_ticket_id = 0
    event_count = 0
    highest = 0
    seen_ids: set[int] = set()
    # T-2090 (night-4 W1c): one resolve per pass, shared by every
    # compacted-event restoration below.
    try:
        _root_identity = root.resolve().as_posix()
    except OSError:
        _root_identity = None
    for p in valid_paths:
        try:
            raw = p.read_bytes()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise HistoryOwnershipError(
                f"history node {p.name} unreadable ({type(exc).__name__}): {exc}"
            )
        _require_canonical_active_log(p, raw)
        rel = p.relative_to(root).as_posix()
        # FRAMED digest identity, byte-for-byte what `read_history_snapshot`
        # computes: canonical relative path, raw length, raw bytes.
        h.update(rel.encode("utf-8"))
        h.update(str(len(raw)).encode("ascii"))
        h.update(raw)
        text = _normalised_doc_text(raw)
        for idx, line in enumerate(text.splitlines()):
            parsed = parse_log_line(line)
            if parsed is not None:
                number = parsed["event"]
                event_count += 1
                if number in seen_ids:
                    if len(duplicates) < ROUTING_DIAGNOSTIC_CAP:
                        duplicates.append(number)
                else:
                    seen_ids.add(number)
                if number > highest:
                    highest = number
                parent = parsed.get("parent")
                if (
                    isinstance(parent, int)
                    and not isinstance(parent, bool)
                    and parent >= number
                ):
                    # A `parent:` is a link BACKWARD. `parent >= number` is a
                    # forward or self link, which no append-only ledger can
                    # justify; a well-formed log always names an EARLIER
                    # event, so nothing ordinary is reported here.
                    if len(ordering) < ROUTING_DIAGNOSTIC_CAP:
                        ordering.append(
                            f"{p.name}:{idx + 1}: E-{number} declares parent "
                            f"E-{parent}, which is not an earlier event"
                        )
                t = parsed.get("ticket")
                if t:
                    m = re.match(r"T-(\d+)$", t)
                    if m:
                        tid = int(m.group(1))
                        if tid > max_ticket_id:
                            max_ticket_id = tid
                reference, restored = _restored_detail_text(
                    root, parsed, binding=binding, root_identity=_root_identity
                )
                if reference is not None:
                    parsed["detail_ref"] = reference
                    parsed["detail_integrity"] = "valid" if restored is not None else "invalid"
                if restored is not None:
                    parsed["text"] = restored
                routing.append(parsed)
                continue
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            illegal.append(f"{p.name}:{idx + 1}: not a legal LOG event: {stripped[:80]!r}")
    tail: int | None = highest or None
    for problem in illegal:
        claimed = declared_event_id(problem)
        if claimed is not None and (tail is None or claimed > tail):
            tail = claimed
    return HistoryRoutingSummary(
        hash=h.hexdigest()[:16],
        tail=tail,
        illegal_lines=tuple(illegal),
        max_ticket_id=max_ticket_id,
        event_count=event_count,
        duplicate_event_ids=tuple(sorted(set(duplicates))),
        ordering_errors=tuple(ordering),
        routing_events=tuple(routing),
    )


def read_history_snapshot_and_logs_digest(
    project_root: Path | str,
    retain_text: bool = True,
) -> tuple[HistorySnapshot, str]:
    """ONE pass over the complete LOG history (sealed + active) that ALSO computes
    the sealed-LOG dependency digest -- the two reads a mutation PLAN used to do
    separately (``read_history_snapshot`` + ``hash_tree_dependency``) collapsed into
    a single content read of every segment (PERF-003).

    Each segment file is opened exactly ONCE. Its raw bytes feed BOTH:
      * the framed history hash (identical framing to ``read_history_snapshot``), and
      * the framed ``saipen-delete-tree-v1`` digest over ``.saipen/logs`` (identical
        framing and sentinels to ``hash_tree_dependency``), via a ``read_file``
        resolver so no second content read happens.

    Returns ``(snapshot, logs_digest)`` where ``logs_digest`` is byte-for-byte what
    ``hash_tree_dependency(root / ".saipen" / "logs")`` returns -- so APPLY's
    under-lock STALE_STATE recheck still compares the same value, it is simply
    computed once. Second-wave P1 ownership is enforced first
    (``HistoryOwnershipError``) and the digest contract is unchanged, so no
    Core/Second-Wave invariant weakens.

    The framed history hash and the ``event_lines`` are identical to
    ``read_history_snapshot``, so context/status projections that reuse the snapshot
    are unaffected.
    """
    root = Path(project_root)
    from .paths import history_project_binding

    binding = history_project_binding(root)
    logs_dir = root / ".saipen" / "logs"
    valid_paths = _validate_history_ownership(root, logs_dir)
    h = hashlib.sha256()
    chunks: list[str] = []
    events: list[dict] = []
    tail = None
    event_lines: list[str] = []
    illegal: list[str] = []
    max_ticket_id = 0
    # PERF-001: cache raw bytes ONLY for paths inside `logs_dir` so the
    # subsequent `hash_tree_dependency(logs_dir, ...)` call -- which walks
    # exactly that directory -- is fed from memory instead of re-reading
    # every sealed segment a second time. The active LOG.md lives outside
    # `logs_dir` and is never visited by the delete-tree walker, so it is
    # deliberately not cached (it is consumed only by the snapshot above).
    sealed_cache: dict[Path, bytes] = {}
    # T-2090 (night-4 W1c): one resolve per pass, shared by every
    # compacted-event restoration below.
    try:
        _root_identity = root.resolve().as_posix()
    except OSError:
        _root_identity = None
    for p in valid_paths:
        try:
            raw = p.read_bytes()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise HistoryOwnershipError(
                f"history node {p.name} unreadable ({type(exc).__name__}): {exc}"
            ) from exc
        _require_canonical_active_log(p, raw)
        rel = p.relative_to(root).as_posix()
        h.update(rel.encode("utf-8"))
        h.update(str(len(raw)).encode("ascii"))
        h.update(raw)
        text = _normalised_doc_text(raw)
        if retain_text:
            chunks.append(text)
        for idx, line in enumerate(text.splitlines()):
            parsed = parse_log_line(line)
            if parsed is not None:
                reference, restored = _restored_detail_text(
                    root, parsed, binding=binding, root_identity=_root_identity
                )
                if reference is not None:
                    parsed["detail_ref"] = reference
                    parsed["detail_integrity"] = (
                        "valid" if restored is not None else "invalid"
                    )
                if restored is not None:
                    parsed["text"] = restored
                events.append(parsed)
                if tail is None or parsed["event"] > tail:
                    tail = parsed["event"]
                for candidate in re.findall(r"\[T-(\d+)\]", line):
                    tid = int(candidate)
                    if tid > max_ticket_id:
                        max_ticket_id = tid
                event_lines.append(line)
                continue
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            illegal.append(f"{p.name}:{idx + 1}: not a legal LOG event: {stripped[:80]!r}")
        if p.is_relative_to(logs_dir):
            sealed_cache[p] = raw
        del raw
    for problem in illegal:
        claimed = declared_event_id(problem)
        if claimed is not None and (tail is None or claimed > tail):
            tail = claimed
    snapshot = HistorySnapshot(
        hash=h.hexdigest()[:16],
        text="\n".join(chunks) if retain_text else "",
        tail=tail,
        events=tuple(events),
        illegal_lines=tuple(illegal),
        event_lines=tuple(event_lines),
        max_ticket_id=max_ticket_id,
        accepted_edges=_accepted_retention_edges(root),
    )
    from .journal import hash_tree_dependency

    def _read_sealed(candidate: Path) -> bytes:
        cached = sealed_cache.get(Path(candidate))
        if cached is not None:
            return cached
        return Path(candidate).read_bytes()

    logs_digest = hash_tree_dependency(logs_dir, read_file=_read_sealed)
    return snapshot, logs_digest


def read_history(project_root: Path | str) -> str:
    """The complete combined LOG text across sealed segments and active LOG.md."""
    return read_history_snapshot(project_root).text


def read_history_events(project_root: Path | str) -> list[dict]:
    """All parsed events across the complete LOG history."""
    return list(read_history_snapshot(project_root).events)


def snapshot_contract_errors(snapshot: "HistorySnapshot") -> list[str]:
    """The immutable-ledger contract, proved from an EXISTING snapshot.

    THE immutable-ledger contract (P0#2). A planner takes ONE snapshot and
    derives the ledger verdict, the syntax report and the E-ID tail from it, so
    the evidence a mutation is planned against and the evidence it was validated
    against are literally the same bytes -- never a second, possibly different
    read.

    Proves, over the complete sealed + active history:
      * legal syntax -- no forged/broken line masquerading as an event;
      * uniqueness -- each E-ID appears exactly once in the whole ledger;
      * order -- E-IDs strictly increase (a replayed event is caught);
      * parentage -- every parent E-ID exists and is strictly older.

    SAIHANDOFF 30.11.26: an owner-accepted retention boundary excuses ONLY the
    exact `(child, parent)` pairs named by a valid acceptance record. Those
    pairs travel on the snapshot (`accepted_edges`) so the verdict is derived
    from the same bytes as everything else; a tampered, malformed or
    foreign-lineage record is ignored by the loader and the edge stays armed.
    """
    accepted = getattr(snapshot, "accepted_edges", frozenset())
    errors: list[str] = list(snapshot.illegal_lines[:4])
    seen = {ev["event"] for ev in snapshot.events}
    if len(seen) != len(snapshot.events):
        from collections import Counter

        counts = Counter(ev["event"] for ev in snapshot.events)
        dupes = sorted(e for e, count in counts.items() if count > 1)
        errors.append(
            "duplicate E-ID(s) in complete history: " + ", ".join(f"E-{e}" for e in dupes[:10])
        )
    # An id a DAMAGED line claims still exists in this ledger: the line is
    # broken, the slot is taken. Parentage is an EXISTENCE question, so it is
    # answered from what the history contains rather than from what this parser
    # could decode. Without this, the repair's own DEC -- whose parent is the
    # newest event, damaged or not -- was rejected as a fabricated parent edge,
    # so the only write that could fix the malformed lines was refused BY the
    # malformed lines (_SAITULS, 17.09.26). The line itself stays reported as
    # illegal; nothing here legitimizes it.
    claimed = {
        cid
        for cid in (declared_event_id(problem) for problem in snapshot.illegal_lines)
        if cid is not None
    }
    prev: int | None = None
    for ev in snapshot.events:
        eid = ev["event"]
        parent = ev["parent"]
        if parent is not None:
            if parent not in seen and parent not in claimed:
                # Acceptance excuses a REAL retired parent only: a missing
                # parent that is not older than its child is structural.
                if (eid, parent) not in accepted or parent >= eid:
                    errors.append(f"E-{eid} parent E-{parent} does not exist in the ledger")
            elif parent >= eid:
                errors.append(f"E-{eid} parent E-{parent} is not older than E-{eid}")
        if prev is not None and eid <= prev:
            errors.append(f"E-{eid} is not greater than preceding E-{prev} (out of order)")
        prev = eid
    return errors


def history_contract_errors(project_root: Path | str) -> list[str]:
    """Validate the COMPLETE LOG history as one immutable ledger, before any
    planning (hostile-regression, P0#2).

    Every event across the sealed segments + active LOG.md is checked for:
      * legal syntax -- it parses under the shared LOG_RE (no forged/broken
        line masquerading as an event);
      * uniqueness -- each E-ID appears exactly once across the whole ledger;
      * order -- the ledger is strictly monotonically increasing (a replayed
        or mis-ordered event is caught);
      * parent existence + ordering -- every parent E-ID resolves inside the
        ledger and is strictly older than its child (a broken or fabricated
        parent edge is caught).

    A void ledger would otherwise let a mutation PLAN against a trusted record
    that does not exist, so the planner must refuse before any canonical
    write. Syntax errors are reported with their file:line so the corruption is
    exactly located.

    ONE implementation: this is `snapshot_contract_errors` over a fresh
    snapshot, which is the same call the planner makes -- the validator and the
    planner can never disagree about what a valid ledger is."""
    return snapshot_contract_errors(read_history_snapshot(project_root))


def read_history_snapshot_strict(project_root: Path | str) -> tuple[HistorySnapshot, list[str]]:
    """One snapshot pass plus the full ledger contract, from that ONE pass.

    Consumers that PLAN call this once and reuse the snapshot for tail/evidence
    instead of re-reading the history piecemeal (hostile-regression, P0#2)."""
    snapshot = read_history_snapshot(project_root)
    return snapshot, snapshot_contract_errors(snapshot)


_ACTIVE_ILLEGAL_RE = re.compile(r"^LOG\.md:(\d+):")


@dataclass(frozen=True)
class ForeignTail:
    """The active-LOG lines after the checkpointed tail, and the ledger without them.

    `snapshot` is the history exactly as it would read with the suffix removed:
    the raw-byte `hash` still describes the bytes on disk, everything parsed
    from the suffix is gone.
    """

    anchor_line: int
    kept_text: str
    suffix_lines: tuple[str, ...]
    claimed_ids: tuple[int, ...]
    non_event_lines: int
    snapshot: HistorySnapshot
    #: Set when the cut is bound by the journal floor instead of
    #: `STATE.last_event` (T-1679): the suffix is a typed head, not a stray tail.
    journal_floor: int | None = None


def foreign_tail_cut(
    snapshot: HistorySnapshot,
    active_text: str,
    last_event: int | None,
    journal_floor: int | None = None,
) -> tuple[ForeignTail | None, str | None]:
    """Prove that the ledger damage is confined to lines STATE never bound.

    Measured live on 29.09.26: an agent working in another project ran the
    raw line appender from this project's root. `--help` became a LOG line and
    three of its own events (E-2602..E-2604, ids this ledger spent months
    earlier) followed it. Every verb then refused HISTORY_LEDGER_CORRUPT as
    FORENSICALLY_UNRECOVERABLE, although nothing was missing: the ledger
    through the checkpointed `last_event` was intact, and the damage was a
    suffix no checkpoint had ever recorded.

    The suffix is foreign -- and removing it reconstructs nothing -- only when
    every one of these holds, and each refusal names the one that failed:

    * `last_event` is a legal event line in the active LOG -- its first
      occurrence is the boundary the checkpoint bound;
    * the suffix holds something other than blanks and comments;
    * no suffix line claims an id above `last_event`. Such a line could be a
      genuine event whose checkpoint never landed, and that belongs to the
      journal's recovery, never to a cut;
    * the ledger WITHOUT the suffix passes the complete immutable-ledger
      contract. Damage anywhere else is not a tail problem.

    THE JOURNAL BOUND (T-1679). `last_event` is only a boundary while an
    operation wrote it. An executor that types its own lifecycle moves that
    marker onto its own lines, and when it also breaks the parent chain the
    proof above refuses twice over: the typed lines sit at or below the
    marker, so nothing is "suffix", and the ledger is void. `journal_floor`
    is the newest event a journal record stands behind
    (`lifecycle_authority.journal_floor`), supplied by the caller that owns
    the journal. When it lies below `last_event` it is the boundary, and the
    third condition does not apply: an event above the floor cannot be "a
    genuine event whose checkpoint never landed", because a genuine event has
    an operation record and the floor is by definition the newest one that
    does.
    """
    journal = journal_floor is not None and (last_event is None or journal_floor < last_event)
    if journal:
        last_event = journal_floor
    if last_event is None:
        return None, "STATE.last_event is unset, so there is no checkpointed boundary to cut at"
    lines = active_text.splitlines()
    # The FIRST legal line carrying `last_event` is the one the checkpoint
    # bound. The engine allocates tail + 1 at write time, so any earlier line
    # claiming that id would have made it allocate higher; a later copy is
    # itself suffix, and is cut like any other id at or below the tail.
    anchor = next(
        (
            index
            for index, line in enumerate(lines)
            if (parsed := parse_log_line(line)) is not None and parsed["event"] == last_event
        ),
        None,
    )
    if anchor is None:
        return None, (
            f"STATE.last_event E-{last_event} is not a legal event line in the active "
            "LOG.md, so the checkpointed boundary is not provable"
        )
    suffix = tuple(lines[anchor + 1 :])
    foreign = [
        line for line in suffix if line.strip() and not line.strip().startswith("#")
    ]
    if not foreign:
        return None, (
            f"nothing but blanks and comments follows the checkpointed E-{last_event}; "
            "the ledger damage is not a tail"
        )
    claimed: list[int] = []
    suffix_events = 0
    for offset, line in enumerate(suffix, anchor + 2):
        if not line.strip() or line.strip().startswith("#"):
            # The snapshot reads neither, so neither claims an id.
            continue
        declared = declared_event_id(line)
        if declared is None:
            continue
        if declared > last_event and not journal:
            return None, (
                f"LOG.md:{offset} claims E-{declared}, above the checkpointed E-{last_event}; "
                "it may be a genuine event whose checkpoint never landed, so the tail is "
                "not provably foreign"
            )
        claimed.append(declared)
        if parse_log_line(line) is not None:
            suffix_events += 1
    events = snapshot.events
    if suffix_events:
        dropped = [ev["event"] for ev in events[-suffix_events:]]
        expected = [parse_log_line(line)["event"] for line in suffix if parse_log_line(line)]
        if dropped != expected:
            return None, "the active LOG does not end the parsed history; refusing to cut"
        events = events[:-suffix_events]
    illegal = tuple(
        problem
        for problem in snapshot.illegal_lines
        if not (
            (match := _ACTIVE_ILLEGAL_RE.match(problem))
            and int(match.group(1)) > anchor + 1
        )
    )
    tail = None
    for ev in events:
        if tail is None or ev["event"] > tail:
            tail = ev["event"]
    for problem in illegal:
        declared = declared_event_id(problem)
        if declared is not None and (tail is None or declared > tail):
            tail = declared
    max_ticket_id = snapshot.max_ticket_id
    if suffix_events:
        max_ticket_id = 0
        for ev in events:
            for candidate in re.findall(r"T-(\d+)", f"[{ev.get('ticket') or ''}] {ev['text']}"):
                max_ticket_id = max(max_ticket_id, int(candidate))
    kept_text = "\n".join(lines[: anchor + 1]) + "\n"
    text = snapshot.text
    if text:
        if not text.endswith(active_text):
            return None, "the combined history does not end with the active LOG; refusing to cut"
        text = text[: len(text) - len(active_text)] + kept_text
    from dataclasses import replace

    clean = replace(
        snapshot,
        text=text,
        tail=tail,
        events=events,
        illegal_lines=illegal,
        event_lines=(
            snapshot.event_lines[:-suffix_events]
            if suffix_events and snapshot.event_lines
            else snapshot.event_lines
        ),
        max_ticket_id=max_ticket_id,
    )
    remaining = snapshot_contract_errors(clean)
    if remaining:
        return None, (
            "the ledger is damaged before the checkpointed tail too, so a cut cannot "
            "repair it: " + "; ".join(remaining[:3])
        )
    return (
        ForeignTail(
            anchor_line=anchor + 1,
            kept_text=kept_text,
            suffix_lines=suffix,
            claimed_ids=tuple(claimed),
            non_event_lines=len(foreign) - len(claimed),
            snapshot=clean,
            journal_floor=journal_floor if journal else None,
        ),
        None,
    )


def history_hash(project_root: Path | str) -> str:
    """Deterministic hash over all history files (sealed + active).

    PERF-005: this answers one 16-character question. The summary pass is the
    same read, the same framing and the same bytes -- it just does not build
    the per-event dict graph to throw it away afterwards.
    """
    return read_history_routing_summary(project_root).hash


def history_log_tail(project_root: Path | str) -> int | None:
    """The global max E-ID across all sealed segments and active LOG.md."""
    return read_history_routing_summary(project_root).tail


def log_tail_event(text: str) -> int | None:
    """The actual maximum E-### across the LOG text (sealed + active as one).

    Order-independent by contract: allocation correctness never depends on
    line or file ordering, so E-100 followed by E-9 is still 100 (red control).
    """
    highest = None
    for line in text.splitlines():
        parsed = parse_log_line(line)
        if parsed is not None:
            event = parsed["event"]
            if highest is None or event > highest:
                highest = event
    return highest


VALID_TAXONOMIES = frozenset(
    {
        "DEC",
        "RUN",
        "WAIT",
        "REVERT",
        "NOTE",
        "OPS",
    }
)

# Applies to events created after this contract.  Historical oversized events
# remain readable and append-only.  Detail must move to a durable evidence
# artifact; the writer refuses rather than silently cutting proof.
MAX_NEW_EVENT_BYTES = 1024


def build_event(
    tail: int | None,
    taxonomy: str,
    message: str,
    ticket: str | None = None,
    agent: str | None = None,
    now: str | None = None,
    op_id: str | None = None,
) -> tuple[int, str]:
    """The ONE mechanical LOG event builder (NITRO integrity).

    Given the current LOG tail E-N, allocates E-(N+1) with parent E-N, renders
    the full line skeleton (date, E-ID, parent, optional ticket/agent/op_id,
    taxonomy, payload), and returns (event_id, line) WITHOUT the trailing
    newline. Every operation uses this; no caller hand-concatenates LOG
    structure.

    `op_id` is the SAIOPS operation provenance marker: structural mutations
    carry `[op: <op_id>]` so post-migration validator/audit can detect a
    manual structural edit that bypassed the engine.

    `now` is a "dd.MM.yy HH:mm" timestamp; the caller supplies it so PLAN and
    APPLY of one operation share one frozen clock.
    """
    line = render_event(
        tail,
        taxonomy,
        message,
        ticket=ticket,
        agent=agent,
        now=now,
        op_id=op_id,
    )
    size = len(line.encode("utf-8"))
    if size > MAX_NEW_EVENT_BYTES:
        raise ValueError(
            f"LOG_EVENT_OVERSIZE: new event is {size} bytes, cap is "
            f"{MAX_NEW_EVENT_BYTES}; retain full detail as a durable evidence "
            "artifact and write a compact summary with detail_ref -- no bytes "
            "were truncated"
        )
    return (tail or 0) + 1, line


def prepare_bounded_event(
    root: Path | str,
    tail: int | None,
    taxonomy: str,
    message: str,
    *,
    ticket: str | None = None,
    agent: str | None = None,
    now: str | None = None,
    op_id: str | None = None,
    structure: ActiveTicketBlockStructure | None = None,
) -> tuple[int, str, tuple]:
    """The ONE bounded LOG producer every canonical writer uses.

    T-1326 P0: lossless construction is a property of the checkpoint writer, NOT
    an opt-in caller convention. Redaction and the byte cap are both applied
    here, and an event above `MAX_NEW_EVENT_BYTES` is preserved byte-for-byte as
    journaled detail artifacts instead of raising `LOG_EVENT_OVERSIZE` -- which
    used to make a lawful verb crash on the very DEC it exists to write.

    Returns `(event, line, targets)`; the caller MUST include `targets` in the
    SAME journaled commit as LOG/STATE/BOARD. A provably bounded message (a
    literal or an integer interpolation) still yields no targets at all.
    """
    from . import codec
    from .log_compaction import prepare_event

    prepared = prepare_event(
        Path(root).resolve(),
        tail,
        taxonomy,
        codec.redact_credentials(message),
        ticket=ticket,
        agent=agent,
        now=now,
        op_id=op_id,
        structure=structure,
    )
    # Diagnose the proposed line before a planner assigns it a physical LOG
    # location. Oversized multiline detail remains legal when its compact
    # carrier is one valid event; persisted-history diagnostics are unchanged.
    if len(prepared.line.splitlines()) != 1 or parse_log_line(prepared.line) is None:
        raise LogEventError(_event_input_error(
            message=message, ticket=ticket, agent=agent, now=now, op_id=op_id,
        ))
    return prepared.event, prepared.line, prepared.targets


def render_event(
    tail: int | None,
    taxonomy: str,
    message: str,
    ticket: str | None = None,
    agent: str | None = None,
    now: str | None = None,
    op_id: str | None = None,
) -> str:
    """Render one complete event without applying the new-event byte cap."""
    if taxonomy not in VALID_TAXONOMIES:
        raise ValueError(f"taxonomy {taxonomy!r} outside {sorted(VALID_TAXONOMIES)}")
    if now is None:
        import datetime

        now = datetime.datetime.now(datetime.timezone.utc).strftime("%d.%m.%y %H:%M")
    event = (tail or 0) + 1
    parts = [f"- {now} [E-{event}]"]
    if tail:
        parts.append(f"[parent: E-{tail}]")
    if ticket:
        parts.append(f"[{ticket}]")
    if agent:
        parts.append(f"[agent: {agent}]")
    if op_id:
        parts.append(f"[op: {op_id}]")
    parts.append(f"{taxonomy}: {message}")
    return " ".join(parts)


_VERIFY_BOUNDARY_RE = re.compile(r"^transition to VERIFY(?: -- .*)?$")
_VERIFY_BOUNDARY_PREFIX = "transition to VERIFY -- "
#: The evidence verdict for a ticket that never entered its VERIFY cycle. A
#: named value, because it asks for a different move than a cycle that ran and
#: proved nothing: no checkpoint can count before the boundary exists, so a
#: refusal routes this one to the phase edge instead (T-1380).
NO_VERIFY_BOUNDARY = "no current-cycle VERIFY boundary"
_NEGATION_RE = re.compile(r"\bNOT\s+(?:PASS|MANUAL-VERIFY)\b", re.IGNORECASE)
_PASS_TOKEN_RE = re.compile(r"\bPASS\b")

# CORE-003: a manual verification RESULT, not the appearance of the words.
#
# This used to be `\bMANUAL-VERIFY\b` searched anywhere in the body, so the
# procedural instruction `phases/verify.md` REQUIRES an agent to record --
# "MANUAL-VERIFY STEPS + EXPECTED", written precisely because a human has not
# verified anything yet -- satisfied the gate. So did any sentence that merely
# mentioned the token: `some prose that merely mentions MANUAL-VERIFY in
# passing` classified as successful verification. Human confirmation had become
# a magic substring.
#
# `structural_marker_events` in this same module already names that class --
# Narrative Authority Leakage -- and already prescribes the cure: authority
# belongs to a marker that BEGINS the event text, not one contained in it. The
# rule existed; the verification grammar had simply never been held to it.
#
# So the marker is anchored and it carries an explicit verdict. Steps, requests
# and prose are none of these and classify as nothing at all.
_MANUAL_RESULT_RE = re.compile(r"^MANUAL-VERIFY RESULT:\s*(PASS|FAIL)\b")
MANUAL_RESULT_PREFIX = "MANUAL-VERIFY RESULT: "

# T-1241: a FAILURE CLAIM, not the mere appearance of the letters. The old
# test was `"FAIL" in txt`, so the canonical zero-failure summary every gate in
# this repository prints -- `validate.py --gate core 0 FAIL` -- read as
# negative evidence, and VERIFY could not reach REVIEW until someone wrote a
# second, weaker event that avoided the word. The grammar must keep
# negative-evidence-wins (a real failure can never be talked past) while
# recognising that a count of zero in front of the token is the OPPOSITE of a
# failure. Anything not provably zero stays a failure.
#: T-1445: a token that is itself a field's KEY (`failed=0`, `failed: 3`) owns
#: the number after it, never the one before it -- that one belongs to the
#: previous field. Read as a count, `passed=0 failed=3` was a zero failure and
#: a real failure was talked past, while `passed=52 failed=0` vetoed a green
#: line. The field itself is read by `_FAIL_FIELD_RE`/`_ZERO_FIELD_RE`.
_NOT_A_FIELD_KEY = r"(?!\s*[=:]\s*\d)"
_ZERO_FAIL_RE = re.compile(
    r"\b(?:0|no|zero)\s+FAIL(?:S|ED|URE|URES)?\b" + _NOT_A_FIELD_KEY, re.IGNORECASE
)
_FAIL_TOKEN_RE = re.compile(r"\bFAIL(?:S|ED|URE|URES)?\b", re.IGNORECASE)

#: The VERDICT SEGMENT: an event's text up to its first ` -- `. Everything
#: after that separator is the detail an author writes for a human -- what ran,
#: what it repaired, why a control moved -- and that is where ordinary English
#: lives. The verdict itself is in front of it, which is exactly how every
#: canonical line in this repository is already written:
#:
#:     PASS -- 1078 tests green; the pre-fix FAIL is re-established -- conf: high
#:     ^^^^    ^ verdict                    ^ narrative
_VERDICT_SEPARATOR = " -- "

#: Unambiguous MACHINE shapes, honoured anywhere in the text because no prose
#: produces them by accident: a nonzero count before the token (`2 FAIL`,
#: `3 failures`) and a nonzero field of the FAIL family (`failures=2`, the shape
#: unittest prints; `failed=3` and `failed: 3`, the shapes other runners print).
#:
#: T-1632: the count is BARE. Digits that end an identifier are a citation: an
#: event, ticket or receipt id keeps its number behind a letter and a hyphen
#: (`E-12503`), an identity token or a file:line behind its colon
#: (`subject:5004164`, `log.py:1278`). The word boundary alone admitted both,
#: because a hyphen and a colon are boundaries, so `E-12503 FAIL / E-12504
#: PASS` -- the red half of a regression pair, cited -- read as 12503 failures
#: and refused a green cycle. `tests: 3 failed` keeps its space and still counts.
_NOT_AN_IDENTIFIER_TAIL = r"(?<![A-Za-z]-)(?<![A-Za-z0-9_]:)"
_FAIL_COUNTED_RE = re.compile(
    r"\b"
    + _NOT_AN_IDENTIFIER_TAIL
    + r"(?!0+\b)\d+\s+FAIL(?:S|ED|URE|URES)?\b"
    + _NOT_A_FIELD_KEY,
    re.IGNORECASE,
)
_FAIL_FIELD_RE = re.compile(r"\bFAIL(?:S|ED|URE|URES)?\s*[=:]\s*(?!0+\b)\d+", re.IGNORECASE)
#: Their zero twins, which exempt a token instead of claiming one.
_ZERO_FIELD_RE = re.compile(r"\bFAIL(?:S|ED|URE|URES)?\s*[=:]\s*0+\b", re.IGNORECASE)

# T-5: an N/N ratio before a FAIL-family token is a proportion, not a count.
# ZAICODER E-86 narrated its red control as "3/3 failure classes fire on the
# known-bad fixture"; the bare second digit read as three failures and vetoed
# a green cycle. Same family as T-1632's identifier citations: a ratio is
# evidence data, removed before the counted scan. Only the RATIO shape is
# exempt -- a bare nonzero count, a nonzero field and a real FAIL verdict are
# untouched and still claim from anywhere, so a real failure cannot be talked
# past. The shape is the slash, not equality.
_RATIO_FAIL_RE = re.compile(
    r"\b\d+\s*/\s*\d+\s+FAIL(?:S|ED|URE|URES)?\b", re.IGNORECASE
)

# T-1444: a count ATTRIBUTED to a foreign scope is not this ticket's claim.
#
# The classifier had no scope. Measured live on SAIMAIL T-99: verify
# checkpoints honestly reported the SAIPEN core gate's INHERITED failures
# ("SAIPEN core 4 FAIL / 22 WARN (inherited)") next to the ticket's own green
# suite; the foreign count vetoed the ticket's PASS, VERIFY -> REVIEW refused,
# and the session misread the echoed text as a requirement to reproduce the
# previous experiment's evidence vocabulary -- a scope leak with no vocabulary
# requirement anywhere in the engine. The claim belongs to the ACTIVE ticket's
# own acceptance surface. The marker vocabulary is CLOSED and the attribution
# must be adjacent to the count, so an unattributed `2 FAIL` still claims from
# anywhere and a real failure cannot be talked past.
_FOREIGN_SCOPE = r"(?:inherited|unrelated|pre-existing|carried|foreign)"
_FOREIGN_FAIL_RE = re.compile(
    r"\b" + _FOREIGN_SCOPE + r"\s+\d+\s+FAIL(?:S|ED|URE|URES)?\b"
    r"|\b\d+\s+" + _FOREIGN_SCOPE + r"\s+FAIL(?:S|ED|URE|URES)?\b"
    r"|\b\d+\s+FAIL(?:S|ED|URE|URES)?\b"
    r"(?:\s*/?\s*\d*\s*WARN(?:ING|INGS)?\b)?\s*"
    r"(?:\(\s*" + _FOREIGN_SCOPE + r"\s*\)|\b" + _FOREIGN_SCOPE + r"\b)",
    re.IGNORECASE,
)

# T-1620: a count ATTRIBUTED to a previous run is narrative about history,
# not this checkpoint's claim. Measured on a verify checkpoint that honestly
# reported "previous run: 5 failed / 23 passed" next to its clean current
# run: the historical count vetoed the PASS and the green cycle could not
# close. The current verdict takes precedence over historical narration.
#
# The attribution vocabulary is CLOSED and the count must sit adjacent to it
# -- `previous run: 5 failed`, `5 failed in the previous run` -- so an
# unattributed count (`2 failed now`, `the last 5 failed attempts`) still
# claims from anywhere and a real failure cannot be talked past. Bare tokens
# and `failures=N` fields are untouched: only the counted shape carries an
# attribution worth honouring, and ambiguity stays fail-safe.
_HISTORICAL_SCOPE = r"(?:previous|prior|last|earlier)"
_HISTORICAL_RUN = r"(?:runs?|results?|attempts?)"
_HIST_FAIL_RE = re.compile(
    r"\b" + _HISTORICAL_SCOPE + r"\s+" + _HISTORICAL_RUN + r"\s*[:;,]?\s*"
    r"(?:had|showed|with|of\s+)?\s*\b\d+\s+FAIL(?:S|ED|URE|URES)?\b"
    r"|\b\d+\s+FAIL(?:S|ED|URE|URES)?\b\s+(?:in|on|during|for)\s+the\s+"
    + _HISTORICAL_SCOPE + r"\s+" + _HISTORICAL_RUN + r"\b",
    re.IGNORECASE,
)

# vacterro-saiwebsite T-39 (improve 20261013-1 IMP-004): a count ATTRIBUTED to
# a measured red control is evidence data, not this checkpoint's claim. The
# verify vocabulary REQUIRES a control: `verify -> PASS [target: T-33] conf:
# high -- pre-fix 4 failed (red control), post-fix 0 failed` is the honest
# record of a measured pair, and the counted shape vetoed it -- the same
# narrative-authority leak T-1444 (foreign scope) and T-1620 (previous run)
# each cured, at a third polarity. Same cure, same discipline: CLOSED
# vocabulary, ADJACENT attribution, and only the counted shape is honoured, so
# an unattributed `2 FAIL`, a `failures=2` field, a bare `FAIL` verdict and a
# current nonzero count beside the control still claim and a real failure
# cannot be talked past. Landed here as T-1762 (SRC-248) with one narrowing:
# the scope word keeps its separator, because `prefix` is an ordinary word
# and a current count beside it is nobody's red control.
_CONTROL_SCOPE = r"(?:red[- ]?controls?|pre[- ]fix)"
_CONTROL_RUN = r"(?:runs?|measures?|measurements?|baselines?|states?)"
_CONTROL_FAIL_RE = re.compile(
    r"\b" + _CONTROL_SCOPE + r"(?:\s+" + _CONTROL_RUN + r")?\s*[:;,]?\s*"
    r"(?:had|showed|with|of\s+)?\s*\b\d+\s+FAIL(?:S|ED|URE|URES)?\b"
    r"|\b\d+\s+FAIL(?:S|ED|URE|URES)?\b"
    r"(?:\s*/?\s*\d*\s*WARN(?:ING|INGS)?\b)?\s*"
    r"(?:\(\s*" + _CONTROL_SCOPE
    + r"(?:\s*[,;][^()]{0,40})?\s*\)|\b" + _CONTROL_SCOPE + r"\b)",
    re.IGNORECASE,
)

# T-1770 (SRC-248 R005): the red half of a measured pair, in the stage words
# `saipen work regression` records (`stage`, `exit_code`, `ran`, `failed`), is
# evidence data, not this checkpoint's claim. The line the operator's mission
# cites (_sairelay T-8, its E-112) transcribes its receipt as `before exit 1
# (28 ran, 7 failed) / after exit 0 (28 passed)`; T-1762's vocabulary (red
# control, pre-fix) does not cover it, and the count vetoed the green cycle.
# `before` is an ordinary word, so the WORD is not the scope: the scope is the
# whole red half -- `before exit 1` and its count, nothing else -- and only
# when its green twin `after exit 0` follows it. A count outside that half,
# a red half with no green twin, and the twin's own counts are left in place
# and still claim.
_PAIR_OTHER_COUNT = r"\d+\s+(?:ran|passed|skipped)"
_PAIR_EXIT = r"\s*:?\s*exit\s*(?:code\s*)?[:=]?\s*"
_PAIR_RED_HALF_RE = re.compile(
    r"\bbefore" + _PAIR_EXIT + r"1\b\s*"
    r"(?:\(\s*(?:" + _PAIR_OTHER_COUNT + r"\s*,\s*)*\d+\s+FAIL(?:S|ED|URE|URES)?\b"
    r"(?:\s*,\s*" + _PAIR_OTHER_COUNT + r")*\s*\)"
    r"|,\s*(?:" + _PAIR_OTHER_COUNT + r"\s*,\s*)*\d+\s+FAIL(?:S|ED|URE|URES)?\b)"
    r"(?=\s*[/;,]?\s*(?:and\s+|then\s+)?after" + _PAIR_EXIT + r"0\b)",
    re.IGNORECASE,
)



def _claims_failure(text: str) -> bool:
    """Does this event text CLAIM a failure? (T-1241, narrowed by T-1281)

    Guessing toward failure is deliberate and stays: a real failure can never
    be talked past. What changed is SCOPE. The rule used to count every
    `FAIL`-family token anywhere in the body and veto unless each one carried
    an adjacent zero, so ordinary English vetoed a green cycle -- reproduced
    four times in one session on this repository alone:

        PASS -- the pre-fix FAIL is re-established
        PASS -- a failed atomic write leaves no orphan
        PASS -- zero anchored failures        (the zero is not adjacent)
        PASS -- CORE-004 was a fail-open condition   (the hyphen is a boundary)

    Same tree, same commit, same measurements; only prose moved. And the cost
    was not merely a blocked close: the release path had already created and
    PUSHED its closure commit before the refusal, so the veto published commits
    whose subject says DONE over a board that says DOING (T-1278).

    `structural_marker_events` in this module already names the class --
    Narrative Authority Leakage, a validator searching free text for a magic
    phrase -- and already prescribes the cure. This is that same defect at the
    opposite polarity, and the same cure: authority belongs to a VERDICT SHAPE,
    not to a word a sentence happens to contain.

    T-1241's counting rule is kept EXACTLY -- every token accounted for, a
    count rather than "contains a zero form somewhere", so `0 FAIL on core,
    3 FAIL on ship` is still a failure. It is only SCOPED to the verdict
    segment. And the two machine shapes that no prose produces by accident, a
    nonzero count and a nonzero `failures=` field, still claim from anywhere,
    so a narrative that names a real count cannot hide behind the separator.

    What this gives up, deliberately: a bare lowercase `failed` in the detail
    of a line whose verdict says PASS. That is the trade the four
    reproductions above are worth, and a real failure still has three ways to
    say so.

    T-1444 scopes the machine shapes: a count explicitly attributed to a
    foreign scope (`inherited 4 FAIL`, `4 FAIL / 22 WARN (inherited)`,
    `4 FAIL 22 WARN inherited`) reports ANOTHER acceptance surface and is
    removed before the scan. An unattributed count is untouched.

    T-1620 scopes them once more: a count explicitly attributed to a previous
    run (`previous run: 5 failed`, `5 failed in the previous run`) reports
    history, and the current verdict takes precedence over it. A current
    nonzero count beside the history still claims, and an unattributed count
    stays fail-safe.

    vacterro-saiwebsite T-39 scopes them a third time: a count explicitly
    attributed to a measured red control (`red control: 4 failed`,
    `4 failed (red control)`, `pre-fix 3 failures`) is the REQUIRED red half of
    a control pair -- the very thing the verify grammar asks an agent to
    measure and record -- and reports another state, not this checkpoint's
    claim. The `verify -> PASS`/`verify -> FAIL` verdict token keeps owning
    the current-state claim exactly as before.

    T-1770 scopes them a fourth time: the red half of a measured pair in the
    stage words of a regression receipt (`before exit 1 (28 ran, 7 failed)`),
    when its green twin `after exit 0` follows it. The word `before` alone
    attributes nothing.
    """
    if _NEGATION_RE.search(text):
        return True
    body = text or ""
    # T-1444: counts explicitly attributed to a foreign/inherited scope are
    # narrative about another acceptance surface, never this ticket's claim.
    scoped = _FOREIGN_FAIL_RE.sub(" ", body)
    # T-1620: counts explicitly attributed to a previous run are narrative
    # about history, never the current checkpoint's claim.
    scoped = _HIST_FAIL_RE.sub(" ", scoped)
    # vacterro-saiwebsite T-39: a count attributed to a measured red control
    # is evidence data, never this checkpoint's claim.
    scoped = _CONTROL_FAIL_RE.sub(" ", scoped)
    # T-1770: the red half of a measured pair, written in the receipt's own
    # stage words and followed by its green twin, is evidence data too.
    scoped = _PAIR_RED_HALF_RE.sub(" ", scoped)
    # Machine shapes: unambiguous wherever they appear.
    # T-5: remove N/N ratios before the counted scan; a ratio is evidence
    # data, not a failure count (ZAICODER E-86, "3/3 failure classes fire").
    counted = _RATIO_FAIL_RE.sub(" ", scoped)
    if _FAIL_COUNTED_RE.search(counted) or _FAIL_FIELD_RE.search(counted):
        return True
    verdict = scoped.split(_VERDICT_SEPARATOR, 1)[0]
    total = len(_FAIL_TOKEN_RE.findall(verdict))
    if not total:
        return False
    exempt = len(_ZERO_FAIL_RE.findall(verdict)) + len(_ZERO_FIELD_RE.findall(verdict))
    return total > exempt


# CORE-001: the regression channel is NOT the ordinary verification channel.
# A `REGRESSION-EVIDENCE FAIL ...` record is the REQUIRED red half of a pair --
# an agent recording it is complying, not reporting that the cycle failed --
# but `_claims_failure` sees the word and vetoes. The two classifiers answer
# different questions over the same LOG, so the ordinary one steps over the
# other one's records rather than guessing about them. `regression_evidence`
# reads exactly these, and nothing else reads them at all.
def _is_regression_evidence(text: str) -> bool:
    from .oracle import parse_evidence

    return parse_evidence(text) is not None


def _is_verify_boundary(ev: dict) -> bool:
    """True iff `ev` is the EXACT machine-owned VERIFY entry marker.

    The boundary text is owned by the engine (`_plan_transition` always
    writes `transition to VERIFY`, optionally followed by ` -- <reason>`).
    A transition whose marker was replaced by caller-supplied prose is NOT
    a boundary: the engine can no longer tell where verification started,
    so the ticket is unproven (hostile-regression, machine-owned grammar).
    """
    txt = ev.get("text", "")
    return txt == "transition to VERIFY" or txt.startswith(_VERIFY_BOUNDARY_PREFIX)


def _hand_authored(event: dict) -> bool:
    """True when this event's `[op: ...]` tag was typed, not emitted (T-1577).

    The evidence classifiers decide on `text` and `taxonomy` and never read
    `op_id`, so until now a hand-authored `transition to VERIFY` opened a
    cycle and a hand-authored `PASS conf: high` closed one. Provenance is the
    first question a tag answers, so it is asked here, once, before anything
    reads the words. IGNORED is the rule, not refused: such a line may neither
    pass a cycle nor block one. `absent` (no tag at all) is T-110's separate
    question and is deliberately left alone -- a missing tag is not an
    accusation.
    """
    from .journal import op_id_provenance

    return op_id_provenance(event.get("op_id")) == "hand_authored"


def regression_evidence(ticket_id: str, events: list[dict]) -> tuple[bool, str]:
    """`(admissible, reason)` for a ticket that owes a regression PAIR.

    CORE-001. `verification_evidence` above answers "did something green happen
    in this cycle" and cannot answer "did the IMPLEMENTATION cause it" -- it
    reads free-form text and never compares an oracle to a subject. A ticket
    declaring `regression: required` needs both answers, so this is the second
    half, scoped exactly the same way: the current VERIFY cycle only, bounded
    by the latest machine-owned boundary, taxonomy RUN, ticket-scoped.

    Reuses `oracle.regression_pair_verdict` rather than re-deciding: one
    arithmetic, one place, so the gate and the module cannot drift.
    """
    from .oracle import parse_evidence, regression_evidence_verdict

    if not ticket_id:
        return False, "no ticket id provided"
    boundary = None
    for i in range(len(events) - 1, -1, -1):
        ev = events[i]
        if (
            ev.get("ticket") == ticket_id
            and ev.get("taxonomy") == "RUN"
            and not _hand_authored(ev)
            and _is_verify_boundary(ev)
        ):
            boundary = i
            break
    if boundary is None:
        return False, NO_VERIFY_BOUNDARY

    from .attempt import build_attempts

    attempts, errors = build_attempts(events)
    if errors:
        return False, "NOT_A_REGRESSION_PAIR: invalid producing Attempt history"
    own = [item for item in attempts.values() if item.get("ticket") == ticket_id]
    latest_open = max((item["open_event"] for item in own), default=0)
    records = []
    for ev in events[boundary:]:
        if ev.get("ticket") != ticket_id or ev.get("taxonomy") != "RUN":
            continue
        if _hand_authored(ev) or ev.get("event", 0) < latest_open:
            continue
        record = parse_evidence(ev.get("text", ""))
        if record is not None:
            producing = [item["id"] for item in own
                         if item["open_event"] <= ev["event"]
                         and (item["close_event"] is None or ev["event"] <= item["close_event"])]
            record["attempt"] = producing[0] if len(producing) == 1 else None
            records.append(record)
    before = next((item for item in reversed(records) if item["result"] == "FAIL"), None)
    after = next((item for item in reversed(records) if item["result"] == "PASS"), None)
    if before is not None and after is not None and before["attempt"] != after["attempt"]:
        return False, "NOT_A_REGRESSION_PAIR: different producing Attempts"
    verdict = regression_evidence_verdict(records)
    return bool(verdict.get("admissible")), f"{verdict['code']}: {verdict['reason']}"


def structural_marker_events(
    events,
    marker: str,
    taxonomies=("RUN",),
    *,
    after_event: int = 0,
) -> list[int]:
    """Event ids where `marker` is ACTUAL AUTHORITY, not prose that mentions it.

    Narrative Authority Leakage is this repository's most expensive recurring
    defect: a validator searches free text for a magic phrase, and any line that
    merely DISCUSSES the phrase silently acquires the power the phrase carries.
    Two instances have cost real work.

    The timestamp-inversion amnesty was one boolean over the whole corpus --
    "does any segment anywhere contain this sentence" -- so three sealed DEC
    lines from July 2026 disarmed the inversion check for every line written
    afterwards, and it reported nothing for five weeks. Repairing it, the SCOUT
    checkpoint that quoted the marker while diagnosing it disarmed the check
    again, one level up.

    The clean-HUNT marker was the same shape and still live when this was
    written: 28 LOG lines contain `hunt -> clean @` and only 24 are the
    canonical record. The other four are prose -- a note and two checkpoints
    discussing it -- and each of them alone activated the converge prohibition
    without a HUNT having run.

    Three conditions, and dropping any one reopens the class:

    * TAXONOMY -- authority belongs to the record type that carries it. A `RUN`
      reporting an action is not a `DEC` deciding one, and prose about either
      is neither.
    * ANCHORING -- the marker must BEGIN the event text. A sentence containing
      it is describing it. This is the same rule `_is_verify_boundary` already
      applies to the VERIFY boundary, generalized rather than re-invented.
    * BOUNDING -- `after_event` scopes the authority to events at or after a
      named point, so an exception cannot cover work that had not happened when
      it was granted. A suppressor whose scope is "the file" cannot expire.

    Returns the event ids, so a caller can bound its own decision against them
    rather than collapsing the answer to a boolean it cannot scope.
    """
    if not marker:
        return []
    allowed = tuple(taxonomies)
    found: list[int] = []
    for ev in events:
        if ev.get("taxonomy") not in allowed:
            continue
        event_id = ev.get("event")
        if not isinstance(event_id, int) or event_id < after_event:
            continue
        if (ev.get("text") or "").startswith(marker):
            found.append(event_id)
    return found


def _closes_the_cycle(ev: dict, ticket_id: str) -> bool:
    """Is this the canonical finish of `ticket_id`, the end of its cycle? (T-1758)

    A note logged after a ticket finished -- a continuation boundary, a later
    diagnosis that names it -- is history about the closure, never evidence
    for or against it. Read as part of the cycle, the post-finish checkpoint
    E-14046 outranked T-1695's review PASS and turned this repository's own
    validation red. A ticket re-verified after a reopen opens a new cycle at
    its new VERIFY boundary, which this never reaches past.
    """
    return (
        ev.get("ticket") == ticket_id
        and ev.get("taxonomy") == "DEC"
        and str(ev.get("op_id") or "").startswith("finish-")
        and str(ev.get("text") or "").startswith("ticket finished via SAIOPS")
        and not _hand_authored(ev)
    )


def verification_evidence(ticket_id: str, events: list[dict]) -> tuple[bool, str]:
    """Classify verification evidence for a ticket (hostile-regression).

    Machine-owned grammar. Searches backwards from the end of the history:

    - the boundary is the LATEST exact VERIFY entry marker
      (`transition to VERIFY` or `transition to VERIFY -- <reason>`) for
      this ticket; a replaced/forged marker is not a boundary;
    - only RUN events for the ticket AFTER that boundary count (the
      current verification cycle);
    - negative evidence wins: a FAILURE CLAIM (`_claims_failure`), `NOT PASS`
      or `NOT MANUAL-VERIFY` fails immediately. A zero count in front of the
      token (`0 FAIL`, `no failures`) is not a claim (T-1241);
    - PASS evidence is the exact `PASS` token (word-boundary, so e.g.
      COMPASS never matches) with the exact `conf: high` marker; an
      explicit `conf: low`/`conf: med` disqualifies;
    - MANUAL-VERIFY evidence is the exact `MANUAL-VERIFY` token not
      negated;
    - no boundary or no evidence after it -> unproven/failed;
    - the cycle ends with the ticket's canonical finish: what was logged
      after it is not evidence (`_closes_the_cycle`, T-1758).
    """
    if not ticket_id:
        return False, "no ticket id provided"

    verify_start_idx = None
    for i in range(len(events) - 1, -1, -1):
        ev = events[i]
        if ev.get("ticket") == ticket_id and ev.get("taxonomy") == "RUN":
            if not _hand_authored(ev) and _is_verify_boundary(ev):
                verify_start_idx = i
                break
    if verify_start_idx is None:
        return False, NO_VERIFY_BOUNDARY

    cycle_end = len(events) - 1
    for i in range(verify_start_idx, len(events)):
        if _closes_the_cycle(events[i], ticket_id):
            cycle_end = i
            break
    for i in range(cycle_end, verify_start_idx - 1, -1):
        ev = events[i]
        if ev.get("ticket") != ticket_id or ev.get("taxonomy") != "RUN":
            continue
        if _hand_authored(ev):
            continue
        txt = ev.get("text", "")
        if _is_regression_evidence(txt):
            continue
        if _claims_failure(txt):
            return False, txt
        manual = _MANUAL_RESULT_RE.match(txt.strip())
        if manual is not None:
            # An explicit human verdict, either way. A recorded FAIL is
            # negative evidence, not "keep looking for something greener".
            return manual.group(1) == "PASS", txt
        if _PASS_TOKEN_RE.search(txt):
            if "conf: low" in txt or "conf: med" in txt:
                return False, txt
            if "conf: high" in txt:
                return True, txt

    return False, "unproven/failed"


def bulk_verification_evidence(
    events: list[dict], ticket_ids: Iterable[str]
) -> dict[str, tuple[bool, str]]:
    """ONE backward pass computing the verdict for EVERY requested ticket
    (perf wave T-1021).

    `verification_evidence` reverse-scans the full shared history once per
    ticket, so a status with many DONE tickets costs O(tickets * events).
    This helper walks the SAME event list backward exactly once and applies
    the IDENTICAL grammar per ticket:

    - the boundary for a ticket is its latest exact VERIFY marker; events
      older than it are out of the current cycle;
    - while walking newest-first, the first decisive RUN event after the
      boundary decides (negative evidence wins, then MANUAL-VERIFY, then
      PASS with exact `conf: high`);
    - the boundary event itself is scanned for decisive tokens exactly as
      the single-ticket helper does (its scan is inclusive of the boundary);
    - no boundary or no decisive evidence after it -> unproven/failed with
      the same reason strings.

    Returns {ticket_id: (ok, reason)} for every requested id, byte-for-byte
    the same (ok, reason) the single-ticket helper would return.

    The pass is single-sweep: while walking newest-first, the first decisive
    RUN event per ticket is tentatively stored as pending evidence; the
    verdict is finalized when the ticket's NEWEST VERIFY boundary is reached
    (evidence older than the boundary is out of cycle, and a ticket with no
    boundary is unproven regardless of pending evidence -- exactly the
    single-ticket early return).
    """
    wanted = set(ticket_ids)
    verdicts: dict[str, tuple[bool, str]] = {}
    boundary_seen: set[str] = set()
    pending: dict[str, tuple[bool, str]] = {}
    for ev in reversed(events):
        tid = ev.get("ticket")
        if tid in wanted and tid not in verdicts and tid not in boundary_seen:
            if _closes_the_cycle(ev, tid):
                # T-1758: everything newer was logged after the ticket
                # finished; the cycle is judged from here back.
                pending.pop(tid, None)
                continue
        if ev.get("taxonomy") != "RUN":
            continue
        if tid not in wanted or tid in verdicts:
            continue
        if tid in boundary_seen:
            continue  # older than the newest VERIFY boundary: out of cycle
        if _hand_authored(ev):
            continue  # T-1577: same IGNORED rule the single-ticket path applies
        txt = ev.get("text", "")
        if _is_regression_evidence(txt):
            continue
        decisive = None
        if _claims_failure(txt):
            decisive = (False, txt)
        elif _MANUAL_RESULT_RE.match(txt.strip()):
            decisive = (_MANUAL_RESULT_RE.match(txt.strip()).group(1) == "PASS", txt)
        elif _PASS_TOKEN_RE.search(txt):
            if "conf: low" in txt or "conf: med" in txt:
                decisive = (False, txt)
            elif "conf: high" in txt:
                decisive = (True, txt)
        if _is_verify_boundary(ev):
            # The NEWEST boundary closes the cycle; the boundary event itself
            # is inside the scan (single-ticket scans it inclusively), so it
            # may still be the decisive evidence when nothing newer is.
            boundary_seen.add(tid)
            if decisive is not None and tid not in pending:
                pending[tid] = decisive
            verdicts[tid] = pending.get(tid) or (False, "unproven/failed")
            continue
        if decisive is not None and tid not in pending:
            pending[tid] = decisive
    for tid in wanted:
        if tid not in verdicts:
            verdicts[tid] = (
                False,
                NO_VERIFY_BOUNDARY
                if tid not in boundary_seen
                else "unproven/failed",
            )
    return verdicts


# ---------------------------------------------------------------------------
# Pre-closure-contract (LEGACY generation) completion evidence.
#
# `bulk_verification_evidence` above encodes the MODERN closure contract: a
# ticket is proven only by a VERIFY boundary event plus a decisive `conf: high`
# PASS after it. That grammar is younger than the projects it is now asked to
# judge. A record completed before the VERIFY-boundary/confidence grammar
# existed carries real execution evidence in a shape that predates it -- a
# ticket-scoped `RUN: BUILD ...` / `RUN: SHIP ...` narrating the work and its
# proof -- and reading its absence of a FUTURE field as proof of fabrication is
# how a recovery engine proposes to destroy valid history.
#
# This classifier answers a DIFFERENT question from the modern one, and is used
# ONLY for records the caller has already classified as legacy-generation:
# "did this ticket ever execute, under the grammar that existed then?"
# ---------------------------------------------------------------------------

#: The execution markers the pre-closure-contract generation actually wrote.
#: Deliberately narrow: an allocation/claim `DEC` is bookkeeping, never
#: execution, and only `RUN` taxonomy is consulted at all.
_LEGACY_EXECUTION_RE = re.compile(r"\b(BUILD|SHIP|VERIFY|PASS)\b")

#: An explicit operator attestation of a legacy completion (`saipen recover
#: --attest-legacy-done`). It fabricates no historical closure_mode and
#: rewrites no historical LOG; it records a NOW-dated decision that the
#: historical completion stands.
LEGACY_DONE_ATTESTATION = "legacy completion attested"

#: The DEC text prefix `saipen recover --adopt-legacy` writes for a record that
#: had no allocation event. Like an attestation it is a NOW-dated operator
#: classification of a LEGACY record, never closure-generation evidence.
LEGACY_ADOPTION = "LEGACY_ADOPTED"


def legacy_done_attestation_text(ticket_id: str) -> str:
    """The exact DEC text one legacy-completion attestation writes."""
    return (
        f"{LEGACY_DONE_ATTESTATION} for {ticket_id} -- operator decision; the "
        "historical completion stands as recorded. No closure_mode is "
        "fabricated for a generation that had none and no historical LOG line "
        "is rewritten."
    )


def bulk_legacy_completion_evidence(
    events: list[dict], ticket_ids: Iterable[str], *, generation_end: int | None = None
) -> dict[str, tuple[bool, str]]:
    """ONE backward pass: did each legacy-generation ticket actually execute?

    Grammar, newest-first, first decisive event per ticket wins:

    - an explicit operator attestation (`LEGACY_DONE_ATTESTATION`) proves it;
    - a FAILURE CLAIM (`_claims_failure`) is negative evidence and wins over an
      older success exactly as in the modern classifier;
    - a ticket-scoped `RUN` carrying a legacy execution marker
      (`BUILD`/`SHIP`/`VERIFY`/`PASS`) proves it;
    - regression-describing prose is skipped, not read as a verdict.

    No VERIFY boundary is required and no `conf:` token is required: neither
    existed when these records were written. Absence of decisive evidence is
    reported as ambiguity for an operator, never as proof of fabrication.

    T-150: only evidence from the ticket's OWN generation may decide. A RUN
    line written after the legacy generation closed is bookkeeping about the
    present -- it carries the old ticket's id, but it says nothing about what
    that ticket did in the grammar it was executed under. Scanning newest-first
    across the whole history let an unrelated progress note decide the question
    in either direction: one without a marker reported `unproven` and raised an
    operator decision over a settled closure, and one that happened to contain
    the token VERIFY reported `proven` -- so the verdict tracked the vocabulary
    of the most recent sentence, not the history. `generation_end` (the highest
    ticket number of the legacy generation) bounds the RUN scan. An attestation
    is exempt: it is a deliberate operator decision recorded now, and it must
    keep working after the boundary.
    """
    wanted = set(ticket_ids)
    events = list(events or ())
    cutoff = len(events)
    if generation_end is not None:
        # The legacy generation closes where the newer one starts EXECUTING:
        # the FIRST `RUN` of a ticket allocated above `generation_end`.
        # Allocating newer Work closes nothing -- tickets are added to a board
        # while older ones still run, and the AUDAPACK production shape records
        # T-113's BUILD after T-190..T-900 were added (T-1643). Keying the
        # boundary on the ticket being judged instead would be exactly the bug
        # -- a later RUN carries the old ticket's own id and would push the
        # boundary out to itself.
        for pos, ev in enumerate(events):
            tid_text = str(ev.get("ticket") or "")
            if (
                ev.get("taxonomy") == "RUN"
                and tid_text.startswith("T-")
                and tid_text[2:].isdigit()
                and int(tid_text[2:]) > generation_end
            ):
                cutoff = pos
                break
    verdicts: dict[str, tuple[bool, str]] = {}
    for pos in range(len(events) - 1, -1, -1):
        ev = events[pos]
        tid = ev.get("ticket")
        if tid not in wanted or tid in verdicts:
            continue
        txt = ev.get("text", "")
        if LEGACY_DONE_ATTESTATION in txt:
            verdicts[tid] = (True, txt)
            continue
        if pos >= cutoff:
            continue
        if ev.get("taxonomy") != "RUN":
            continue
        if _is_regression_evidence(txt):
            continue
        if _claims_failure(txt):
            verdicts[tid] = (False, txt)
        elif _LEGACY_EXECUTION_RE.search(txt):
            verdicts[tid] = (True, txt)
    for tid in wanted:
        verdicts.setdefault(
            tid,
            (
                False,
                "no historical execution evidence in the complete history",
            ),
        )
    return verdicts
