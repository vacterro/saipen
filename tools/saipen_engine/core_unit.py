"""The declared core-unit family as SHIP evidence (T-1344).

``test_runner`` declares one core-unit family -- ``python -m unittest discover
-s tools -p test_*.py`` -- and closures kept recording green from narrower
invocations (named modules imported dotted, never the whole discovery in its
own order). Waves closed green while the declared family was red, because
nothing tied the evidence a SHIP cites to the family the repository declares.

This module is that tie, in three parts:

* **Baseline.** ``tools/core_unit_baseline.json`` records the family's inherited
  red set by test id. A NEW red is a test id outside it; the inherited ones stay
  visible without blocking unrelated Work.
* **Record.** A run of the declared family, in a disposable copy of the working
  tree, is written as a JSON record under ``.saipen/evidence/core-unit/`` with
  the content fingerprint of the copy it tested. A LOG record anchored on
  ``CORE-UNIT-EVIDENCE`` cites it by path and digest. The record is produced by
  running the family; prose about a run is not a run.
* **Gate.** ``ship_gate`` refuses a transition into SHIP when the project
  declares the family and the ticket's current VERIFY cycle cites no admissible
  record: none, a digest that does not match, a run with a new red, a run that
  did not complete, or a fingerprint that is not the tree being shipped.
  A repository may explicitly opt into focused ticket evidence; then the full
  family gates publication of the final batch instead (``focused_unit``).
"""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from pathlib import Path

FAMILY_NAME = "unit"

#: T-391. Sandbox temp must never land on the system drive. An isolated
#: Windows account can carry `TEMP=C:\Temp` in its USER hive, overriding a
#: roomy MACHINE `TEMP` on V:. `tempfile.gettempdir()` then answers C: and
#: every core-unit shard copies the working tree there. One resolver owns the
#: choice; creation, sweeping and shard env all go through it.
SANDBOX_TEMP_ENV = "SAIPEN_SANDBOX_TEMP"
PREFERRED_TEMP_ROOTS = (r"V:\__STORE_V\_AI_STUFF\_LOCALGRAVITY\temp", r"V:\_TEMP_")


def _writable_dir(path: Path) -> bool:
    if not path or not path.is_dir():
        return False
    probe = path / f"saipen-temp-probe-{os.getpid()}"
    try:
        probe.write_bytes(b"")
        probe.unlink()
        return True
    except OSError:
        return False


def sandbox_temp_root() -> Path:
    """Writable temp root for sandboxes, preferring a non-system drive.

    Precedence: explicit override, then an existing writable non-C: TEMP/TMP,
    then known V: roots, then any writable non-C: tempfile answer. A C: answer
    is accepted only when nothing else can be found: refusing to run at all
    would be worse than one bounded fallback, but it is never chosen while a
    roomy non-system volume is available (T-391).
    """
    explicit = os.environ.get(SANDBOX_TEMP_ENV)
    # An explicit override is a PIN, not a licence to write on C:. If it
    # names the system drive while a roomy non-system root exists, keep it as
    # a candidate but let the non-C: policy win (T-391).
    candidates = [Path(explicit)] if explicit else []
    for var in ("TEMP", "TMP", "TMPDIR"):
        value = os.environ.get(var)
        if value:
            candidates.append(Path(value))
    candidates.extend(Path(value) for value in PREFERRED_TEMP_ROOTS)
    if os.name == "nt":
        # PowerShell reads the USER/MACHINE hives before Python starts, so a
        # process launched under an isolated account can see neither of these
        # in os.environ. Query them only on Windows, read-only.
        import subprocess
        for scope in ("Machine", "User"):
            try:
                result = subprocess.run(
                    ["powershell", "-NoProfile", "-Command",
                     f"[Environment]::GetEnvironmentVariable('TEMP','{scope}')"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
                )
                value = (result.stdout or "").strip()
                if result.returncode == 0 and value:
                    candidates.append(Path(value))
            except (OSError, subprocess.SubprocessError):
                pass
    candidates.append(Path(tempfile.gettempdir()))
    first_writable = None
    for candidate in candidates:
        try:
            resolved = candidate.expanduser().resolve()
        except OSError:
            continue
        if not _writable_dir(resolved):
            continue
        if first_writable is None:
            first_writable = resolved
        if os.name != "nt" or resolved.drive.rstrip(":").upper() != "C":
            return resolved
    if first_writable is not None:
        return first_writable
    raise RuntimeError("no writable temp directory for SAIPEN sandboxes")


def apply_sandbox_temp_env() -> Path:
    """Pin every temp variable to the chosen root so child processes follow."""
    root = sandbox_temp_root()
    for var in ("TEMP", "TMP", "TMPDIR", SANDBOX_TEMP_ENV):
        os.environ[var] = str(root)
    tempfile.tempdir = str(root)
    return root

#: The project declares the family by carrying the runner that declares it.
DECLARATION_REL = "tools/saipen_engine/test_runner.py"
BASELINE_REL = "tools/core_unit_baseline.json"
RECORD_DIR_REL = ".saipen/evidence/core-unit"
#: T-1481. The red sections of a fresh run, kept beside nothing that decides:
#: a runtime cache for advisory triage (SAIGPU), never part of a record.
RED_SECTIONS_REL = ".saipen/cache/core-unit"
#: One red section is cut to this many characters; the tail holds the error.
RED_SECTION_CHARS = 4000
MARKER = "CORE-UNIT-EVIDENCE"
SCHEMA_VERSION = 1
#: T-2243: a run whose installed generation moved mid-flight is infrastructure
#: invalidation, not product regression. Distinct from PASS and FAIL by design.
VERDICT_INFRA_INVALIDATED = "INFRA_INVALIDATED"
#: T-2243 Campaign XXXII: a module that cannot import at discovery time is a
#: cheap admission defect. The shards already pay for that discovery, so the
#: family refuses BEFORE executing any test -- never a product red, never a
#: reusable PASS, and its record is witness only.
VERDICT_ADMISSION_FAILED = "ADMISSION_FAILED"
#: The subject is everything the sandbox copy holds except canonical state.
#: The family reads far more than tools/ and saipen/ -- tests/ fixtures,
#: bootstrap/, extensions/, VERSION and the root file set through validate.py
#: -- so a narrower digest let a PASS be reused for a tree it never tested.
#: `.saipen/` is left out on purpose: every checkpoint rewrites it, so
#: fingerprinting it would make any record stale the moment its own LOG line
#: lands. `.git/` is history, not the tree under test.
FINGERPRINT_EXCLUDED = (".git", ".saipen")

#: T-1779: top-level operator INPUT, not tested subject. The audit inbox takes
#: handoff drops at any moment; inside the family it moved the fingerprint
#: mid-run (a full re-snapshot) and could move a validator verdict in the
#: sandbox. It is left out of the copy AND the fingerprint, so a record still
#: describes exactly the bytes that ran. Only the top level: a directory named
#: `audit` anywhere below it stays subject.
FAMILY_INPUT_EXCLUDED = ("audit",)

#: T-1530: how many times `evidence` re-snapshots when the live tree drifts
#: away from the copy that ran during the run window (a concurrent editor in a
#: busy multi-session tree). Each retry is a fresh family run against a fresh
#: copy, so the bound is small: a transient edit clears in one, and persistent
#: drift is a real mismatch that should fail rather than loop.
EVIDENCE_DRIFT_RETRIES = 3

#: One red test in the unittest summary. ``-v`` prints a docstring in place of
#: the id on the progress line, so ids come from these headers only. A subTest
#: header appends ``[message]`` and/or ``(params)``; they are dropped, so every
#: red subtest of one test is that test's single id.
_RED_RE = re.compile(r"^(FAIL|ERROR|UNEXPECTED SUCCESS): (\S+) \(([^()\s]+)\)(?: .*)?$")
#: unittest's error list writes this separator directly above every header, so
#: a line that merely LOOKS like a header (a test printing `FAIL: ...`) is not one.
_SEPARATOR = "=" * 70
_HEADER_PREFIXES = ("FAIL: ", "ERROR: ", "UNEXPECTED SUCCESS: ")
_RAN_RE = re.compile(r"^Ran (\d+) tests? in ", re.MULTILINE)
_TALLY_RE = re.compile(r"^(OK|FAILED)\b(?: \((.*)\))?\s*$", re.MULTILINE)
_TALLY_FIELD_RE = re.compile(r"\b(?:failures|errors|unexpected successes)=(\d+)")
_EVIDENCE_RE = re.compile(
    r"^" + MARKER + r" (?P<verdict>PASS|FAIL)\b.*?"
    r"\brecord:(?P<record>\S+) sha256:(?P<sha>[0-9a-f]{64})\b"
)


def declared(root: Path | str) -> bool:
    """True when this project declares the core-unit family."""
    return (Path(root) / DECLARATION_REL).is_file()


def family():
    """The declared family, from the ONE registry `saipen test` also runs."""
    from .test_runner import _families

    for item in _families():
        if item.name == FAMILY_NAME:
            return item
    raise LookupError(f"test_runner declares no {FAMILY_NAME!r} family")


def parse_output(text: str) -> dict:
    """The red ids of a complete unittest run, with the counts that audit them.

    ``text`` is the runner's stream (stderr): a test's own stdout can print
    anything. ``headers`` counts red headers, ``unparsed`` the ones the id
    grammar missed, and ``tallied`` is the red total unittest printed on its
    final ``OK``/``FAILED (...)`` line (None when there is none).
    """
    body = (text or "").replace("\r\n", "\n")
    lines = body.split("\n")
    red = set()
    headers = parsed = 0
    for above, line in zip(lines, lines[1:]):
        if above != _SEPARATOR or not line.startswith(_HEADER_PREFIXES):
            continue
        headers += 1
        match = _RED_RE.match(line)
        if match is None:
            continue
        parsed += 1
        _kind, name, where = match.groups()
        red.add(where if where.endswith("." + name) else f"{where}.{name}")
    ran = _RAN_RE.findall(body)
    tally = _TALLY_RE.findall(body)
    tallied = None
    if tally:
        tallied = sum(int(count) for count in _TALLY_FIELD_RE.findall(tally[-1][1]))
    return {
        "ran": int(ran[-1]) if ran else None,
        "red": sorted(red),
        "headers": headers,
        "unparsed": headers - parsed,
        "tallied": tallied,
    }


def red_sections(text: str) -> dict:
    """``{test id: its section of the unittest error list}`` (T-1481).

    The same anchoring as ``parse_output``: a section starts at a separator
    line directly above a red header and ends at the next separator or dash
    rule that closes the error list. Long sections keep their tail, where the
    exception is.
    """
    lines = (text or "").replace("\r\n", "\n").split("\n")
    sections: dict = {}
    for index, (above, line) in enumerate(zip(lines, lines[1:])):
        if above != _SEPARATOR or not line.startswith(_HEADER_PREFIXES):
            continue
        match = _RED_RE.match(line)
        if match is None:
            continue
        _kind, name, where = match.groups()
        test_id = where if where.endswith("." + name) else f"{where}.{name}"
        body = []
        for follow in lines[index + 2 :]:
            if follow == _SEPARATOR or (follow.startswith("-" * 70) and body and body[-1] == ""):
                break
            body.append(follow)
        section = "\n".join([line, *body]).strip()
        if len(section) > RED_SECTION_CHARS:
            section = line + "\n...\n" + section[-RED_SECTION_CHARS:]
        sections.setdefault(test_id, section)
    return sections


def keep_red_sections(root: Path | str, record_path: str, sections: dict) -> str | None:
    """Cache a fresh run's red sections next to nothing canonical (T-1481)."""
    if not sections:
        return None
    directory = Path(root) / RED_SECTIONS_REL
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (Path(record_path).stem + ".red.json")
    payload = {"record": record_path, "sections": sections}
    path.write_text(json.dumps(payload, indent=1, ensure_ascii=False), encoding="utf-8")
    return path.relative_to(Path(root)).as_posix()


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def tree_fingerprint(root: Path | str, *, exclude_top=None) -> str:
    """Content digest of the tested subject, tracked or not.

    The file set is the one ``run_family`` copies into its sandbox -- the same
    ignore rule and the SAME top-level membership authority
    (`test_runner.non_subject_top_level`, T-1521) -- minus
    ``FINGERPRINT_EXCLUDED`` at the top level, so the digest of the real tree
    and of the copy agree exactly when the bytes do.
    """
    from .test_runner import _ignore_copy, load_subject_scope, non_subject_top_level

    base = Path(root)
    # T-2246: the project may declare trees that are not tested subject (a
    # nested product repo's build output, a package manager cache). The same
    # declaration reaches the sandbox copy, so a record can never attest a
    # file set its own copy never carried.
    declared = load_subject_scope(base)
    excluded = (FINGERPRINT_EXCLUDED + FAMILY_INPUT_EXCLUDED
                if exclude_top is None else tuple(exclude_top))
    files = []
    for directory, dirnames, filenames in os.walk(base):
        here = Path(directory)
        # T-2246: `_ignore_copy` may be any caller's callable (the regression
        # harness injects a (directory, names) wrapper), so the declared scope
        # is applied HERE, exactly as copy_tree_consistent does -- never as a
        # keyword only the real function accepts.
        ignored = _ignore_copy(directory, [*dirnames, *filenames])
        if declared.root is not None:
            here_scoped = here if directory else base
            ignored |= {
                name for name in [*dirnames, *filenames]
                if declared.excludes(here_scoped / name)
            }
        if here == base:
            ignored |= set(excluded)
            ignored |= non_subject_top_level([*dirnames, *filenames])
        dirnames[:] = sorted(name for name in dirnames if name not in ignored)
        files.extend(here / name for name in filenames if name not in ignored)
    sorted_files = sorted(files, key=lambda item: item.relative_to(base).as_posix())

    def _hash_one(path: Path) -> tuple[bytes, bytes] | None:
        if not path.is_file():
            return None
        rel = path.relative_to(base).as_posix().encode("utf-8") + b"\0"
        # A file this process may not read still names a slot in the tree:
        # contribute a fixed marker (oracle_digest's rule) instead of
        # aborting the whole fingerprint with PermissionError.
        try:
            return rel, hashlib.sha256(path.read_bytes()).digest()
        except OSError:
            return rel, b"unreadable-file-v1"

    digest = hashlib.sha256()
    if len(sorted_files) > 32:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=8) as pool:
            hashed = list(pool.map(_hash_one, sorted_files))
    else:
        hashed = [_hash_one(p) for p in sorted_files]
    for item in hashed:
        if item is None:
            continue
        digest.update(item[0])
        digest.update(item[1])
    return digest.hexdigest()


def load_baseline(root: Path | str) -> tuple[dict | None, str | None]:
    """``(baseline, error)``; exactly one is None."""
    path = Path(root) / BASELINE_REL
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, f"{BASELINE_REL} is missing"
    except (OSError, ValueError) as exc:
        return None, f"{BASELINE_REL} is unreadable: {exc}"
    red = data.get("red") if isinstance(data, dict) else None
    if (
        not isinstance(data, dict)
        or data.get("schema") != SCHEMA_VERSION
        or data.get("family") != FAMILY_NAME
        or not isinstance(red, list)
        or not all(isinstance(item, str) for item in red)
    ):
        return None, f"{BASELINE_REL} is not a schema {SCHEMA_VERSION} {FAMILY_NAME!r} baseline"
    return data, None


def baseline_digest(root: Path | str) -> str:
    return _sha256_file(Path(root) / BASELINE_REL)


#: The four files one checkpoint writes together. A copy that straddles a
#: checkpoint holds a STATE ahead of its LOG (T-1479).
CHECKPOINT_FILES = ("STATE.md", "LOG.md", "BOARD.md", "MANIFEST.json")
#: Attempts to copy `.saipen` between two checkpoints before giving up.
CONSISTENT_COPY_ATTEMPTS = 20


def _checkpoint_stamp(saipen_dir: Path) -> tuple:
    stamp = []
    for name in CHECKPOINT_FILES:
        try:
            st = (saipen_dir / name).stat()
        except FileNotFoundError:
            stamp.append(None)
            continue
        stamp.append((st.st_size, st.st_mtime_ns))
    return tuple(stamp)


def _without_locks(ignore):
    """Lock files are this process's runtime, not state: a held one cannot even
    be read on Windows, and a sandbox creates its own on demand."""

    def wrapped(directory: str, names: list[str]) -> set[str]:
        ignored = set(ignore(directory, names))
        if Path(directory).name == "locks":
            ignored.update(name for name in names if name.endswith(".lock"))
        return ignored

    return wrapped


def _fast_copy_saipen_dir(canonical: Path, target: Path, counts: dict | None,
                          *, evidence_keep=None) -> bool:
    """Copy a large `.saipen/` tree on Windows via multi-threaded `robocopy`.

    Uses the exact same exclusions as `_without_locks(_ignore_copy)` (skips
    `__pycache__`, `*.pyc`, session-local caches, and `locks/*.lock`) while
    keeping every canonical file and memory subtree intact. Falls back cleanly
    to `False` (triggering `shutil.copytree`) on any non-Windows platform,
    missing binary, or error (`rc >= 8`).
    """
    if os.name != "nt":
        return False
    robo = shutil.which("robocopy")
    if not robo:
        return False
    locks_dir = canonical / "locks"
    cmd = [
        robo,
        str(canonical),
        str(target),
        "/E",
        "/SL",
        "/MT:8",
        "/XD",
        "__pycache__",
        ".workbuddy-ai",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
    ]
    if locks_dir.is_dir():
        cmd.append(str(locks_dir))
    if evidence_keep is not None and (canonical / "evidence").is_dir():
        # T-2377: the archive is copied selectively below, never in bulk.
        cmd.extend(["/XD", str(canonical / "evidence")])
    cmd.extend([
        "/XF",
        "*.pyc",
        "/NFL",
        "/NDL",
        "/NJH",
        "/NJS",
        "/NC",
        "/NS",
        "/NP",
        "/R:2",
        "/W:1",
    ])
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_ROBOCOPY_TIMEOUT_S,
            check=False,
        )
        if not (0 <= proc.returncode < 8 and target.is_dir()):
            if target.exists():
                reclaim(target)
            return False
        if locks_dir.is_dir():
            dst_locks = target / "locks"
            dst_locks.mkdir(parents=True, exist_ok=True)
            with os.scandir(locks_dir) as it:
                for entry in it:
                    if entry.name.endswith(".lock") or entry.name.endswith(".pyc"):
                        continue
                    if entry.name == "__pycache__":
                        continue
                    dst = dst_locks / entry.name
                    if entry.is_dir(follow_symlinks=False):
                        shutil.copytree(entry.path, dst, symlinks=True)
                    elif entry.is_file(follow_symlinks=False):
                        shutil.copy2(entry.path, dst)
        if evidence_keep is not None:
            kept = canonical / "evidence"
            if kept.is_dir():
                destination = target / "evidence"
                destination.mkdir(parents=True, exist_ok=True)
                ignored = shutil.ignore_patterns("__pycache__", "*.pyc")
                for name in sorted(evidence_keep):
                    source_entry = kept / name
                    if not source_entry.exists():
                        continue
                    target_entry = destination / name
                    if target_entry.exists():
                        continue
                    if source_entry.is_dir():
                        shutil.copytree(source_entry, target_entry, symlinks=True,
                                        ignore=ignored)
                    elif source_entry.is_file():
                        shutil.copy2(source_entry, target_entry)
        if counts is not None:
            stack = [str(target)]
            files = 0
            total_bytes = 0
            while stack:
                cur = stack.pop()
                with os.scandir(cur) as it:
                    for entry in it:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            files += 1
                            with contextlib.suppress(OSError):
                                total_bytes += entry.stat(follow_symlinks=False).st_size
            counts["files"] += files
            counts["bytes"] += total_bytes
        return True
    except (OSError, subprocess.SubprocessError):
        if target.exists():
            reclaim(target)
        return False


def _copy_saipen_once(source: Path, target: Path, ignore, *, lock: bool,
                      allowed=None, evidence_keep=None,
                      counts: dict | None = None) -> bool:
    """Copy ``source/.saipen`` to ``target``; True when no checkpoint landed meanwhile.

    The checkpoint files are compared before and after, so an optimistic copy
    that straddled a checkpoint is detected. With ``lock`` the canonical writer
    lock is also taken when it is free, so no writer can start a checkpoint
    mid-copy. Copying `.saipen` takes tens of seconds and a held lock refuses
    every canonical writer WRITER_BUSY meanwhile, so the lock is for a retry
    only, never the first attempt.

    ``allowed`` (T-1889) names the `.saipen` child directories the subject
    declared it reads; ``None`` copies every one of them. The canonical top
    level FILES are copied either way, so the stamp compared below covers the
    same four files whether the copy was narrowed or not.
    """
    from .lock import WriterLock

    held = False
    # timeout=0: this is a probe, not a wait. A held lock must not stall the
    # family run for the bounded writer budget; the retry path handles it.
    writer = WriterLock(source, timeout=0)
    if lock:
        try:
            held = writer.acquire()
        except PermissionError:
            held = False
    try:
        canonical = source / ".saipen"
        inner = ignore
        if allowed is not None or evidence_keep is not None:
            inner = _only_saipen_subtrees(canonical, allowed, ignore,
                                          evidence_keep=evidence_keep)
        before = _checkpoint_stamp(canonical)
        from . import test_runner as _tr

        used_fast = False
        if (
            os.name == "nt"
            and allowed is None
            and ignore is _tr._ignore_copy
            and (canonical / "evidence").is_dir()
        ):
            used_fast = _fast_copy_saipen_dir(canonical, target, counts,
                                              evidence_keep=evidence_keep)
        if not used_fast:
            def counting(target_counts=counts):
                def copy_function(source_file, destination_file):
                    with contextlib.suppress(OSError):
                        target_counts["bytes"] += os.path.getsize(source_file)
                    target_counts["files"] += 1
                    shutil.copy2(source_file, destination_file)

                return copy_function if target_counts is not None else shutil.copy2

            shutil.copytree(canonical, target, symlinks=True, ignore=_without_locks(inner),
                            copy_function=counting())
        return held or _checkpoint_stamp(canonical) == before
    finally:
        if held:
            writer.release()


def _only_saipen_subtrees(canonical: Path, allowed, ignore, *, evidence_keep=None):
    """Keep only the DECLARED child DIRECTORIES of `.saipen`; files always stay.

    T-1889. The top-level canonical files are never filtered: project
    resolution reads `.saipen/`, and a sandbox carrying a `.saipen` it cannot
    parse would test a different subject than the one the record names. Only
    the heavy subtree (evidence, recovery, kitchen, ...) is optional, and only
    when the manifest entry names it.

    ``allowed=None`` keeps every top-level child. ``evidence_keep`` (T-2377)
    narrows INSIDE `.saipen/evidence`: only the named files/directories are
    copied, because the immutable archive is history rather than family input.
    """
    allowed = None if allowed is None else frozenset(allowed)
    evidence_dir = canonical / "evidence"
    children = {entry.name for entry in canonical.iterdir() if entry.is_dir()}

    def wrapped(directory: str, names: list[str]) -> set[str]:
        ignored = set(ignore(directory, names))
        here = Path(directory)
        if here == canonical and allowed is not None:
            ignored.update(name for name in names
                           if name in children and name not in allowed)
        if evidence_keep is not None and here == evidence_dir:
            ignored.update(name for name in names if name not in evidence_keep)
        return ignored

    return wrapped


def copy_tree_consistent(source: Path, sandbox: Path, ignore, *, scope=None,
                         evidence_keep=None) -> dict:
    """``shutil.copytree`` whose ``.saipen`` part is ONE checkpoint (T-1479).

    A checkpoint written while the tree is being copied left the sandbox with
    STATE.last_event ahead of the LOG tail; every state-reading test in it then
    answered VALIDATION_FAILED, and the evidence verdict described the copy
    race, not the subject.

    ``scope`` is a resolved decision from ``sandbox_scope``; ``None`` (or a
    FULL decision) copies everything, which is the only behaviour this function
    had before T-1889. A DECLARED decision copies the source tree and `.saipen`
    exactly as always, and adds only the heavy trees the subject declared:
    `.git` when named, and only the named `.saipen` child directories. The
    canonical `.saipen` FILES are always copied -- project resolution reads
    them, and a sandbox that could not resolve its own project would test a
    different subject than the record describes.
    """
    from .sandbox_scope import FULL, copy_plan
    from .test_runner import load_subject_scope, non_subject_top_level

    if scope is not None and scope.get("mode") == FULL:
        scope = None
    extra_top = None
    saipen_children = None
    if scope is not None:
        trees, saipen_children = copy_plan(scope)
        extra_top = frozenset() if trees is None else trees
    # T-2377: the evidence policy is a FAMILY-shard decision, passed by its
    # call site; every other copier keeps the legacy whole-archive behaviour.

    # T-2246: one declaration for the digest and the copy. `ignore` may be any
    # caller's callable, so the scope is applied here rather than inside it.
    declared_scope = load_subject_scope(source)

    def ignore_top_saipen(directory: str, names: list[str]) -> set[str]:
        ignored = set(ignore(directory, names))
        if declared_scope.root is not None:
            here = Path(directory) if directory else source
            ignored |= {name for name in names if declared_scope.excludes(here / name)}
        if Path(directory) == source:
            if ".saipen" in names:
                ignored.add(".saipen")
            if extra_top is not None:
                # `.git` is a choice, not part of the tested subject: the
                # fingerprint never covered it, so a subject that does not read
                # it must not pay 345 MiB to carry it.
                ignored |= {name for name in names
                            if name in FINGERPRINT_EXCLUDED and name not in extra_top}
            ignored |= set(FAMILY_INPUT_EXCLUDED) & set(names)
            # T-1521: the SAME membership authority the fingerprint uses, so
            # the copy can never contain bytes the record refuses to attest,
            # nor attest bytes the copy never carried.
            ignored |= non_subject_top_level(names)
        return ignored

    began = time.monotonic()
    subject_counts = {"files": 0, "bytes": 0}

    def counted_copy(source_file, target_file):
        with contextlib.suppress(OSError):
            subject_counts["bytes"] += os.path.getsize(source_file)
        subject_counts["files"] += 1
        shutil.copy2(source_file, target_file)

    from .test_runner import _SESSION_LOCAL, _ignore_copy as _canonical_ignore_copy

    used_fast_subject = False
    _scope_robocopy_ok = (
        declared_scope.root is None
        or all(entry.endswith("/") for entry in declared_scope.path_entries)
    )
    if (
        os.name == "nt"
        and ignore is _canonical_ignore_copy
        and _scope_robocopy_ok
    ):
        robo = shutil.which("robocopy")
        if robo:
            try:
                top_entries = list(source.iterdir())
                top_names = [entry.name for entry in top_entries]
                top_ignored = {".saipen"} | (set(FAMILY_INPUT_EXCLUDED) & set(top_names))
                top_ignored |= non_subject_top_level(top_names)
                if extra_top is not None:
                    top_ignored |= {
                        name
                        for name in top_names
                        if name in FINGERPRINT_EXCLUDED and name not in extra_top
                    }
                xd_args = [
                    "__pycache__",
                    *sorted(_SESSION_LOCAL),
                    *sorted(declared_scope.directory_names),
                ]
                for rel_dir in declared_scope.path_entries:
                    xd_args.append(str(source / rel_dir.rstrip("/")))
                xf_args = ["*.pyc"]
                for entry in top_entries:
                    if entry.name in top_ignored:
                        if entry.is_dir():
                            xd_args.append(str(entry))
                        else:
                            xf_args.append(str(entry))
                cmd = [
                    robo,
                    str(source),
                    str(sandbox),
                    "/E",
                    "/SL",
                    "/XJ",
                    "/MT:16",
                    "/XD",
                    *xd_args,
                    "/XF",
                    *xf_args,
                    "/NFL",
                    "/NDL",
                    "/NJH",
                    "/NJS",
                    "/NC",
                    "/NS",
                    "/NP",
                    "/R:2",
                    "/W:1",
                ]
                proc = subprocess.run(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=_ROBOCOPY_TIMEOUT_S,
                    check=False,
                )
                if 0 <= proc.returncode < 8 and sandbox.is_dir():
                    stack = [str(sandbox)]
                    f_cnt = 0
                    b_cnt = 0
                    while stack:
                        cur = stack.pop()
                        try:
                            with os.scandir(cur) as it:
                                for ent in it:
                                    if ent.is_dir(follow_symlinks=False):
                                        stack.append(ent.path)
                                    elif ent.is_file(follow_symlinks=False):
                                        f_cnt += 1
                                        with contextlib.suppress(OSError):
                                            b_cnt += ent.stat(follow_symlinks=False).st_size
                        except OSError:
                            pass
                    subject_counts["files"] = f_cnt
                    subject_counts["bytes"] = b_cnt
                    used_fast_subject = True
                elif sandbox.exists():
                    reclaim(sandbox)
            except (OSError, subprocess.SubprocessError):
                if sandbox.exists():
                    reclaim(sandbox)

    if not used_fast_subject:
        shutil.copytree(source, sandbox, symlinks=True, ignore=ignore_top_saipen,
                        copy_function=counted_copy)
    observed = {"subject_copy_s": round(time.monotonic() - began, 6),
                "canonical_copy_s": 0.0, "canonical_copy_attempts": 0,
                "trees": None if scope is None else sorted(scope["trees"]),
                # T-2377: what inside `.saipen/evidence` the copy kept; None
                # means the whole archive was copied (a DECLARED evidence scope).
                "evidence_keep": (sorted(evidence_keep)
                                  if evidence_keep is not None else None),
                # T-2163 (Campaign XIII, Wave E): the resource bill of the
                # copy itself -- what a zero-test preparation spent, measured
                # per stage, so the next caller can reason about the
                # preparation cost instead of re-paying it blindly.
                "subject_files": subject_counts["files"],
                "subject_bytes": subject_counts["bytes"],
                "canonical_files": 0, "canonical_bytes": 0}
    if not (source / ".saipen").is_dir():
        return observed
    for attempt in range(CONSISTENT_COPY_ATTEMPTS):
        # Each attempt gets a fresh directory BESIDE the sandbox, never inside
        # it: a torn copy is abandoned, not deleted. `.saipen` holds read-only
        # git objects (the saiwiki kitchen clone) that rmtree cannot remove on
        # Windows, and a half-deleted copy made the next attempt fail with
        # FileExistsError. The enclosing temporary directory reclaims them.
        staging = sandbox.parent / f"saipen-copy-{attempt}"
        began = time.monotonic()
        counts = {"files": 0, "bytes": 0}
        consistent = _copy_saipen_once(source, staging, ignore, lock=attempt > 0,
                                       allowed=saipen_children,
                                       evidence_keep=evidence_keep,
                                       counts=counts)
        observed["canonical_copy_s"] += time.monotonic() - began
        observed["canonical_copy_attempts"] += 1
        # A torn attempt's bytes were still written: the cost was paid.
        observed["canonical_files"] += counts["files"]
        observed["canonical_bytes"] += counts["bytes"]
        if consistent:
            os.replace(staging, sandbox / ".saipen")
            observed["canonical_copy_s"] = round(observed["canonical_copy_s"], 6)
            return observed
        time.sleep(min(0.25 * (attempt + 1), 2.0))
    raise RuntimeError(
        f"CORE_UNIT_COPY_TORN: .saipen changed during each of {CONSISTENT_COPY_ATTEMPTS} copies"
    )


#: T-1472. The family is ONE discovery; run as concurrent shards of it, each in
#: its own copy of the same subject, it proves the same thing in a fraction of
#: the wall time (2254 s sequential at af93fd56). One job is the declared
#: command itself, unchanged.
DEFAULT_JOBS = max(1, min(6, (os.cpu_count() or 2) // 2))
#: T-2192: reserve working TEMP headroom so concurrent shard sandboxes never
#: drive the host temp volume to ENOSPC mid-run (e.g. a 4.4 GB `.saipen` copy
#: cloned 6 times on a 30 GB disk plus in-test `.saipen` copies).
MIN_TEMP_HEADROOM_BYTES = 4 * 1024**3
_PER_FILE_CLUSTER_SLACK_BYTES = 2048


def _host_sample(temp: Path) -> dict:
    """Best-effort native counters. A missing measurement is never a zero."""
    sample = {}
    with contextlib.suppress(OSError):
        sample["disk_free"] = shutil.disk_usage(temp).free
    if os.name == "nt":
        import ctypes as c

        class Performance(c.Structure):
            _fields_ = [("cb", c.c_uint32)] + [
                (name, c.c_size_t) for name in (
                    "commit", "limit", "peak", "total", "available", "cache",
                    "kernel", "paged", "nonpaged", "page_size")
            ] + [(name, c.c_uint32) for name in ("handles", "processes", "threads")]

        with contextlib.suppress(OSError, AttributeError):
            info = Performance()
            if c.windll.psapi.GetPerformanceInfo(c.byref(info), c.sizeof(info)):
                sample.update({k: getattr(info, k) * info.page_size for k in (
                    "total", "available", "paged", "nonpaged", "limit", "commit")})
            idle, kernel, user = c.c_uint64(), c.c_uint64(), c.c_uint64()
            if c.windll.kernel32.GetSystemTimes(c.byref(idle), c.byref(kernel), c.byref(user)):
                sample["cpu"] = (idle.value, kernel.value + user.value)
    elif os.path.exists("/proc/meminfo"):
        with contextlib.suppress(OSError, ValueError, IndexError):
            for line in Path("/proc/meminfo").read_text().splitlines():
                key, value = line.split(":", 1)
                if key in ("MemTotal", "MemAvailable"):
                    name = "total" if key == "MemTotal" else "available"
                    sample[name] = int(value.split()[0]) * 1024
            with open("/proc/stat") as stream:
                ticks = [int(x) for x in stream.readline().split()[1:9]]
            sample["cpu"] = (ticks[3], sum(ticks))
    return sample


def _resource_slots(now: dict, previous: dict, jobs: int, active: int, progress: bool) -> int:
    """Throttle parallelism, keeping the partition and verdict unchanged."""
    slots = jobs
    for total, free in ((now.get("total"), now.get("available")),
                        (now.get("limit"), now.get("limit", 0) - now.get("commit", 0))):
        if total and free is not None:
            if free < total * .03:
                return 0
            if free < total * .10:
                slots = min(slots, max(1, int(jobs * (free / total - .03) / .07)))
    if now.get("disk_free", MIN_TEMP_HEADROOM_BYTES) < MIN_TEMP_HEADROOM_BYTES:
        slots = 1
    # A growing pool is a warning, not a diagnosis of a driver leak.
    if "paged" in previous and "paged" in now:
        growth = sum(now[k] - previous[k] for k in ("paged", "nonpaged"))
        if growth > now["total"] * .005:
            slots = min(slots, max(1, active // 2))
    if "cpu" in previous and "cpu" in now and active > 1 and not progress:
        idle = now["cpu"][0] - previous["cpu"][0]
        elapsed = now["cpu"][1] - previous["cpu"][1]
        if elapsed > 0 and 0 <= idle < elapsed * .02:
            slots = min(slots, max(1, active // 2))
    return slots


def _run_adaptive_shards(pool, execute, roots, metrics, timeout):
    """Back off at safe test boundaries, retaining live processes and spools."""
    from concurrent.futures import FIRST_COMPLETED, wait

    pending = {}
    results = [None] * len(roots)
    paused = set()
    previous = metrics["before"]
    output = {}
    launched = 0
    deadline = time.monotonic() + timeout
    try:
        while pending or launched < len(roots):
            sample = _host_sample(roots[0])
            sizes = {}
            for index in pending.values():
                with contextlib.suppress(OSError):
                    sizes[index] = (roots[index] / "spool" / "stderr").stat().st_size
            active = sorted(pending.values())
            sample["readers"] = sum(
                bool((_owner_stamp(roots[i])[1] or {}).get("reader")) for i in active
            )
            sample["progress"] = sizes != output
            slots = _resource_slots(sample, previous, len(roots), sample["readers"],
                                    sample["progress"])
            output, previous = sizes, sample
            metrics["samples"] += 1
            if sample["readers"] >= metrics.get("during", {}).get("readers", 0):
                metrics["during"] = sample
            if slots < metrics["min_slots"]:
                metrics.update(min_slots=slots, pressure=sample)
            hold = set(active[slots:])
            for index in hold - paused:
                # Exclusive creation avoids following a planted sandbox link.
                (roots[index] / "pause").touch(exist_ok=False)
                paused.add(index)
            for index in paused - hold:
                (roots[index] / "pause").unlink(missing_ok=True)
                paused.remove(index)
            while launched < len(roots) and len(pending) < slots:
                pending[pool.submit(execute, launched)] = launched
                launched += 1
            if not pending:
                if time.monotonic() >= deadline:
                    # Preserve every completed result. Explicitly missing
                    # partitions cannot satisfy membership or cleanup proof.
                    for index in range(launched, len(roots)):
                        results[index] = {"status": "TIMEOUT", "membership_required": True,
                                          "stderr": "CORE_UNIT_RESOURCE_PRESSURE: never started"}
                    break
                time.sleep(2)
                continue
            done, _ = wait(pending, timeout=2, return_when=FIRST_COMPLETED)
            for future in done:
                results[pending.pop(future)] = future.result()
    finally:
        for index in paused:
            (roots[index] / "pause").unlink(missing_ok=True)
    return results


def _measured_shard_disk_bytes(root: Path) -> int | None:
    """Estimated on-disk bytes for ONE full sandbox copy from recent `copy_metrics`."""
    record_dir = Path(root) / RECORD_DIR_REL
    if not record_dir.is_dir():
        return None
    try:
        candidates = sorted(
            record_dir.glob("*.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return None
    for path in candidates[:5]:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        cm = doc.get("copy_metrics") if isinstance(doc, dict) else None
        if not isinstance(cm, dict):
            continue
        logical = int(cm.get("subject_bytes") or 0) + int(cm.get("canonical_bytes") or 0)
        files = int(cm.get("subject_files") or 0) + int(cm.get("canonical_files") or 0)
        if logical > 0:
            return logical + max(0, files) * _PER_FILE_CLUSTER_SLACK_BYTES
    return None


def jobs_for_temp_space(
    root: Path | str,
    requested: int,
    *,
    temp_dir: Path | str | None = None,
    shard_bytes: int | None = None,
    min_free_bytes: int = MIN_TEMP_HEADROOM_BYTES,
) -> int:
    """Bound default shard concurrency to available TEMP disk headroom (T-2192).

    Reads the last measured `copy_metrics` record in O(1) time (never walks the
    tree). Reserves at least `max(min_free_bytes, 2 * per_shard)` bytes for
    in-test temp copies and OS stability. Returns `requested` unchanged when no
    measurement exists or the temp volume cannot be queried.
    """
    req = max(1, int(requested))
    if req <= 1:
        return 1
    target = Path(temp_dir) if temp_dir is not None else sandbox_temp_root()
    try:
        free = shutil.disk_usage(target).free
    except OSError:
        return req
    per_shard = shard_bytes if shard_bytes is not None else _measured_shard_disk_bytes(Path(root))
    if not per_shard or int(per_shard) <= 0:
        return req
    per_shard_i = int(per_shard)
    headroom = max(int(min_free_bytes), 2 * per_shard_i)
    available = free - headroom
    if available <= 0:
        return 1
    fit = max(1, int(available // per_shard_i))
    return max(1, min(req, fit))
#: The stdlib-only shard runner. Like this module it is the harness, not the
#: subject: it runs from the engine, so any project declaring the family shards.
SHARD_RUNNER = Path(__file__).resolve().with_name("core_unit_shard.py")
#: Each module's measured time, kept to balance the next run's shards. A cache
#: beside the red sections: it decides only which shard runs a module.
DURATIONS_REL = ".saipen/cache/core-unit/durations.json"


def shardable(command) -> tuple[str, str] | None:
    """``(start, pattern)`` when ``command`` is exactly the declared discovery
    shape the shard runner reproduces, else None (the family then runs whole)."""
    tail = list(command)[1:]
    if len(tail) != 9 or tail[:4] != ["-B", "-m", "unittest", "discover"]:
        return None
    if tail[4] != "-s" or tail[6] != "-p" or tail[8] != "-v":
        return None
    return tail[5], tail[7]


def plan_shards(modules, weights: dict, jobs: int) -> list[list[str]]:
    """Longest-first onto the least-loaded shard; deterministic for equal input.

    A module with no measured weight is costed at the mean of the measured
    ones, so a new module neither starves nor swamps a shard.

    A shard that drew no module is dropped rather than returned empty. An
    empty shard runs no test, and `unittest` has exited 5 for "no tests ran"
    since CPython 3.12 -- so keeping one turned every run with fewer modules
    than jobs into a red family on a newer interpreter and a green one on an
    older one, over a shard that was never going to assert anything.
    """
    modules = sorted(set(modules))
    known = [float(weights[name]) for name in modules if name in weights]
    default = sum(known) / len(known) if known else 1.0
    cost = {name: float(weights.get(name, default)) for name in modules}
    shards: list[list[str]] = [[] for _ in range(max(1, int(jobs)))]
    loads = [0.0] * len(shards)
    for name in sorted(modules, key=lambda item: (-cost[item], item)):
        index = min(range(len(shards)), key=lambda item: (loads[item], item))
        shards[index].append(name)
        loads[index] += cost[name]
    return [shard for shard in shards if shard]


def load_durations(root: Path | str) -> dict:
    try:
        data = json.loads((Path(root) / DURATIONS_REL).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    modules = data.get("modules") if isinstance(data, dict) else None
    if not isinstance(modules, dict):
        return {}
    return {
        str(name): float(seconds)
        for name, seconds in modules.items()
        if isinstance(seconds, (int, float)) and seconds >= 0
    }


def keep_durations(root: Path | str, measured: dict) -> None:
    """Merge a run's per-module times into the balancing cache."""
    if not measured:
        return
    merged = {**load_durations(root), **measured}
    path = Path(root) / DURATIONS_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"schema": 1, "modules": dict(sorted(merged.items()))}
    path.write_text(json.dumps(payload, indent=1) + "\n", encoding="utf-8")


def _modules(sandbox: Path, start: str, pattern: str) -> list[str]:
    """The top-level test modules discovery will import, by file name. A module
    this misses is still run: the catch-all shard takes every unnamed one."""
    import fnmatch

    return sorted(
        path.stem
        for path in (sandbox / start).iterdir()
        if path.is_file()
        and path.suffix == ".py"
        and fnmatch.fnmatch(path.name, pattern)
        and path.stem.isidentifier()
    )


def _run_whole(sandbox: Path, declared_family, spool: Path) -> dict:
    from .test_runner import _run_family

    report = _run_family(
        sandbox, declared_family, spool=spool, owner=sandbox.parent / SANDBOX_OWNER
    )
    # unittest's runner writes to stderr; stdout is the tests' own output.
    text = (spool / "stderr").read_bytes().decode("utf-8", errors="replace")
    return {
        "status": report["status"],
        "exit_code": report.get("exit_code"),
        "processes_leaked": report.get("processes_leaked") or [],
        "processes_observed_at_close": report.get("processes_observed_at_close") or [],
        "process_cleanup_measured": report.get("process_cleanup_measured") is True,
        "process_cleanup_clean": report.get("process_cleanup_clean") is True,
        "process_cleanup_verified": report.get("process_cleanup_verified") is True,
        "duration_s": report.get("duration_s"),
        "process_create_s": report.get("process_create_s"),
        **parse_output(text),
        "sections": red_sections(text),
        "stdout": report.get("stdout") or "",
        "stderr": report.get("stderr") or "",
    }


def _run_shard(sandbox: Path, declared_family, shape: tuple, spec: dict, work: Path) -> dict:
    from .test_runner import TestFamily, _run_family

    spool = work / "spool"
    spool.mkdir()
    spec_path = work / "spec.json"
    spec_path.write_text(json.dumps({**spec, "adaptive": True}), encoding="utf-8")
    manifest_path = work / "manifest.json"
    command = (
        declared_family.command[0],
        "-B",
        str(SHARD_RUNNER),
        *shape,
        str(spec_path),
        str(manifest_path),
    )
    began = time.monotonic()
    report = _run_family(
        sandbox,
        TestFamily(declared_family.name, command, declared_family.timeout),
        spool=spool,
        owner=work / SANDBOX_OWNER,
    )
    text = (spool / "stderr").read_bytes().decode("utf-8", errors="replace")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        manifest = None
    return {
        "status": report["status"],
        "exit_code": report.get("exit_code"),
        "processes_leaked": report.get("processes_leaked") or [],
        "processes_observed_at_close": report.get("processes_observed_at_close") or [],
        "process_cleanup_measured": report.get("process_cleanup_measured") is True,
        "process_cleanup_clean": report.get("process_cleanup_clean") is True,
        "process_cleanup_verified": report.get("process_cleanup_verified") is True,
        **parse_output(text),
        "sections": red_sections(text),
        "stdout": report.get("stdout") or "",
        "stderr": report.get("stderr") or "",
        "manifest": manifest if isinstance(manifest, dict) else None,
        "membership_required": True,
        "duration_s": round(time.monotonic() - began, 1),
    }


def _admission_probe(
    sandbox: Path, declared_family, shape: tuple, baseline_red, work: Path
) -> dict | None:
    """Discovery-only admission for the whole (single-process) run.

    The sharded path reuses each shard's own discovery, so it pays nothing
    extra. A whole run has no such reuse point: it would discover and execute
    in one process, which is exactly how a 1536 s run once ended on an import
    error. This one bounded probe buys the same early refusal at the cost of
    one discovery -- never a second full family.
    """
    if shape is None or baseline_red is None:
        return None
    work.mkdir(parents=True, exist_ok=True)
    spec = {
        "exclude": [],
        "admission": {"baseline_red": list(baseline_red)},
        "admission_only": True,
    }
    probe = _run_shard(sandbox, declared_family, shape, spec, work)
    admission = (probe.get("manifest") or {}).get("admission")
    if isinstance(admission, dict):
        return admission
    return {"checked": False, "ok": True,
            "detail": "admission probe produced no manifest; the run itself is unchanged"}


def _empty_partition_member(shard: dict, proof) -> bool:
    """A discovered worker may own no occurrences, never the whole family.

    Imported cases are attributed to their defining module. A planned alias
    module (or a helper with no tests) can therefore have an empty partition.
    CPython 3.12 reports that worker with exit 5, while 3.11 reports exit 0.
    Only the exact nonempty full-inventory partition proof may justify it.
    """
    if (not isinstance(proof, dict) or type(proof.get("occurrences")) is not int
            or proof["occurrences"] < 1
            or not isinstance(proof.get("inventory_sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", proof["inventory_sha256"])):
        return False
    manifest = shard.get("manifest")
    manifest = manifest if isinstance(manifest, dict) else shard
    return (type(shard.get("ran")) is int and shard["ran"] == 0
            and type(manifest.get("selected")) is int and manifest["selected"] == 0
            and manifest.get("selected_indices") == []
            and manifest.get("inventory_sha256") == proof["inventory_sha256"]
            and type(manifest.get("discovered")) is int
            and manifest.get("discovered") == proof["occurrences"]
            and (shard.get("status"), shard.get("exit_code")) in {("PASS", 0), ("FAIL", 5)}
            and not shard.get("red") and shard.get("headers") == 0
            and shard.get("unparsed") == 0 and shard.get("tallied") in (None, 0))


def merge_shards(shards: list[dict]) -> dict:
    """Merge verdicts and prove every canonical test occurrence exactly once.

    Current runners bind the ordered inventory digest and selected positions;
    arithmetic alone is retained only for readable legacy records.
    """
    rans = [shard.get("ran") for shard in shards]
    tallies = [shard.get("tallied") for shard in shards]
    manifests = [shard.get("manifest") or {} for shard in shards]
    sections: dict = {}
    durations: dict = {}
    for shard, manifest in zip(shards, manifests):
        sections.update(shard.get("sections") or {})
        for name, seconds in (manifest.get("modules") or {}).items():
            durations[name] = round(durations.get(name, 0.0) + float(seconds), 1)
    discovered = {manifest.get("discovered") for manifest in manifests}
    selected = [manifest.get("selected") for manifest in manifests]
    partition_error = None
    if None in discovered or None in selected:
        silent = [index for index, item in enumerate(selected) if item is None]
        partition_error = f"shard(s) {silent} never reported their discovery"
    elif len(discovered) != 1:
        partition_error = f"shards discovered different families: {sorted(discovered)}"
    elif sum(selected) != min(discovered):
        partition_error = f"shards kept {sum(selected)} of {min(discovered)} discovered tests"
    membership_required = any(
        shard.get("membership_required") or "inventory_sha256" in manifest
        for shard, manifest in zip(shards, manifests)
    )
    membership_proof = None
    if membership_required and partition_error is None:
        digests = [manifest.get("inventory_sha256") for manifest in manifests]
        indices = [manifest.get("selected_indices") for manifest in manifests]
        if any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
               for value in digests) or len(set(digests)) != 1:
            partition_error = "shards do not prove the same exact test inventory"
        elif any(not isinstance(value, list) or len(value) != count
                 for value, count in zip(indices, selected)):
            partition_error = "shards did not report their selected test occurrences"
        else:
            positions = [position for values in indices for position in values]
            size = min(discovered)
            if (any(type(position) is not int for position in positions)
                    or len(positions) != size or sorted(positions) != list(range(size))):
                partition_error = "shards duplicate, omit or misidentify required test occurrences"
            else:
                membership_proof = {"inventory_sha256": digests[0], "occurrences": size}
    # SRC-471:R007: "Ran N" smaller than the discovered family is a fact to
    # name, not to infer. A shard that reports its execution accounting must
    # prove executed + unexecuted == selected, and the merged record carries
    # the exact ids the runner never started (class-level SkipTest is the
    # known cause). A shard without the accounting is a legacy record: its
    # arithmetic stays as it was, and it never borrows another shard's ids.
    unexecuted_occurrences: list[str] = []
    accounted = [
        isinstance(manifest.get("unexecuted"), list) and type(manifest.get("executed")) is int
        for manifest in manifests
    ]
    if any(accounted):
        if not all(accounted):
            if partition_error is None:
                partition_error = "shards disagree about their execution accounting"
        else:
            for index, (shard, manifest) in enumerate(zip(shards, manifests)):
                unexecuted = manifest["unexecuted"]
                executed = manifest["executed"]
                if any(not isinstance(item, str) or not item for item in unexecuted):
                    partition_error = (
                        f"shard {index} did not report its unexecuted occurrences readably"
                    )
                    break
                if shard.get("ran") != executed:
                    partition_error = (
                        f"shard {index} accounts {executed} executed occurrences but "
                        f"its runner counted {shard.get('ran')!r}"
                    )
                    break
                if manifest.get("selected") != executed + len(unexecuted):
                    partition_error = (
                        f"shard {index} accounts {executed} executed + "
                        f"{len(unexecuted)} unexecuted against "
                        f"{manifest.get('selected')!r} selected occurrences"
                    )
                    break
                unexecuted_occurrences.extend(unexecuted)
            if partition_error is None and membership_proof is not None:
                membership_proof = {
                    **membership_proof, "unexecuted": unexecuted_occurrences,
                }
    empty = [index for index, shard in enumerate(shards)
             if _empty_partition_member(shard, membership_proof)]
    # Keep each worker's raw status/exit/count below. Only a proved empty
    # partition is neutral in the complete family's aggregate verdict.
    statuses = ["PASS" if index in empty else shard["status"]
                for index, shard in enumerate(shards)]
    status = "TIMEOUT" if "TIMEOUT" in statuses else (
        "PASS" if all(item == "PASS" for item in statuses) else "FAIL"
    )
    exits = [0 if index in empty else shard.get("exit_code")
             for index, shard in enumerate(shards)]
    exit_code = None if status == "TIMEOUT" or None in exits else next(
        (code for code in exits if code != 0), 0
    )
    # T-2243 Campaign XXXII: each shard imported every module during its own
    # discovery already. The admission verdict is therefore free data, not a
    # second discovery: a loader identity outside the baseline refuses the
    # family before any test executes.
    admissions = [manifest.get("admission") for manifest in manifests
                  if isinstance(manifest.get("admission"), dict)]
    admission = None
    if admissions:
        new_errors = sorted({item for entry in admissions
                             for item in entry.get("new_loader_errors") or []})
        admission = {
            "checked": True,
            "ok": not new_errors,
            "new_loader_errors": new_errors,
            "loader_errors": sorted({item for entry in admissions
                                     for item in entry.get("loader_errors") or []}),
            "checked_shards": len(admissions),
            "discovery_reused": True,
            "overhead_s": round(sum(float(entry.get("checked_s") or 0)
                                    for entry in admissions), 6),
        }
        if new_errors:
            # The aggregate status names the refusal, not a product failure:
            # the shards stopped at discovery and executed nothing.
            status = VERDICT_ADMISSION_FAILED
    return {
        "status": status,
        "exit_code": exit_code,
        "ran": sum(rans) if None not in rans else None,
        "red": sorted({test for shard in shards for test in shard.get("red") or []}),
        "headers": sum(int(shard.get("headers") or 0) for shard in shards),
        "unparsed": sum(int(shard.get("unparsed") or 0) for shard in shards),
        "tallied": sum(tallies) if None not in tallies else None,
        "sections": sections,
        "admission": admission,
        "stdout": "\n".join(shard.get("stdout") or "" for shard in shards)[-8000:],
        "stderr": "\n".join(shard.get("stderr") or "" for shard in shards)[-8000:],
        "processes_leaked": sorted({pid for shard in shards
                                    for pid in shard.get("processes_leaked") or []}),
        "processes_observed_at_close": sorted({
            pid for shard in shards
            for pid in shard.get("processes_observed_at_close") or []
        }),
        "process_cleanup_measured": all(
            shard.get("process_cleanup_measured") is True for shard in shards
        ),
        "process_cleanup_clean": all(
            shard.get("process_cleanup_clean") is True for shard in shards
        ),
        "process_cleanup_verified": all(
            shard.get("process_cleanup_verified") is True for shard in shards
        ),
        "discovered": next(iter(discovered)) if len(discovered) == 1 else None,
        "partition_error": partition_error,
        "membership_required": membership_required,
        "membership_proof": membership_proof,
        "execution_accounted": bool(accounted) and all(accounted) and partition_error is None,
        "unexecuted": (
            unexecuted_occurrences
            if bool(accounted) and all(accounted) and partition_error is None
            else None
        ),
        "empty_shards": empty,
        "discovery_process_s": (
            round(sum(float(manifest["discovery_s"]) for manifest in manifests), 6)
            if all(isinstance(manifest.get("discovery_s"), (int, float))
                   for manifest in manifests) else None
        ),
        "shards": [
            {
                "status": shard["status"],
                "exit_code": shard.get("exit_code"),
                "ran": shard.get("ran"),
                "selected": manifest.get("selected"),
                "discovered": manifest.get("discovered"),
                "red": shard.get("red") or [],
                "headers": shard.get("headers"),
                "unparsed": shard.get("unparsed"),
                "tallied": shard.get("tallied"),
                "duration_s": shard.get("duration_s"),
                "inventory_sha256": manifest.get("inventory_sha256"),
                "selected_indices": manifest.get("selected_indices"),
                "executed": manifest.get("executed"),
                "unexecuted": manifest.get("unexecuted"),
                "discovery_s": manifest.get("discovery_s"),
                "paused_s": manifest.get("paused_s", 0),
                "processes_leaked": shard.get("processes_leaked") or [],
                "processes_observed_at_close": shard.get("processes_observed_at_close") or [],
                "process_cleanup_measured": shard.get("process_cleanup_measured") is True,
                "process_cleanup_clean": shard.get("process_cleanup_clean") is True,
                "process_cleanup_verified": shard.get("process_cleanup_verified") is True,
            }
            for shard, manifest in zip(shards, manifests)
        ],
        "module_durations_s": dict(sorted(durations.items())),
    }


#: T-1505. A run's sandboxes are stamped with their owner, reclaimed in its own
#: `finally`, and swept by a later run when the owner died first. Measured
#: 2026-09-24: 24 `saipen-core-unit-*` directories (4 runs x 6 shards, about
#: 40 MB each, every one a full copy of `.saipen`) had accumulated in %TEMP%;
#: what survived in each was the read-only object store of the copied saiwiki
#: kitchen clone, which a plain `shutil.rmtree` cannot remove on Windows.
SANDBOX_PREFIX = "saipen-core-unit-"
SANDBOX_OWNER = "owner.json"
#: A sandbox without an owner stamp predates T-1505; reclaim it only this old.
LEGACY_SANDBOX_AGE_S = 12 * 3600
#: A just-exited shard can hold a handle for a moment on Windows.
RECLAIM_ATTEMPTS = 5


def pid_alive(pid: int) -> bool:
    """Whether a process with this id is running (never raises)."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not handle:
            return kernel32.GetLastError() == 5  # ACCESS_DENIED: exists, not ours
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _unlink_writable(target: Path) -> None:
    try:
        os.unlink(target)
    except PermissionError:
        os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
        os.unlink(target)


def reclaim(path: Path) -> bool:
    """Remove one sandbox tree, read-only files included; True when it is gone.

    `shutil.rmtree` stops at the first read-only file on Windows (WinError 5),
    which is exactly what a copied git object store contains, and a handle a
    lingering process holds (WinError 32) cannot be removed at all until that
    process exits. Read-only entries are made writable and retried; a held
    tree gets a few short retries and is then reported. The owner stamp goes
    last and is put back if the directory itself cannot be removed, so a
    later `sweep_stale_sandboxes` still recognises the tree as a sandbox.
    """
    path = Path(path)
    stamp = path / SANDBOX_OWNER

    def writable_retry(func, target, _exc):
        try:
            os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
            func(target)
        except FileNotFoundError:
            pass

    # The stamp as THIS cleanup found it. A foreign writer may clobber the
    # stamp while the tree is held; restoring what a later iteration happened
    # to re-read would hand the tree to whatever execution the foreign bytes
    # named (T-2092). One read up front, and only those bytes go back.
    try:
        saved = stamp.read_bytes() if stamp.is_file() else None
    except OSError:
        saved = None
    for attempt in range(RECLAIM_ATTEMPTS):
        if not path.exists():
            return True
        with contextlib.suppress(OSError):
            for child in list(path.iterdir()):
                if child.name == SANDBOX_OWNER:
                    continue
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child, onerror=writable_retry)
                else:
                    _unlink_writable(child)
            if saved is not None:
                _unlink_writable(stamp)
            try:
                path.rmdir()
            except OSError:
                if saved is not None and not stamp.exists():
                    stamp.write_bytes(saved)
                raise
        if not path.exists():
            return True
        time.sleep(0.2 * (attempt + 1))
    return not path.exists()


def reclaim_all(paths) -> list[str]:
    """Reclaim every sandbox concurrently; return the ones that survived.

    T-1876: the sandboxes of one run are disjoint trees, so removing them is
    the one part of the family run that was both serial and purely I/O. At 12
    shards the loop-per-tree cost 286 s of a 2066 s run against 116 s at 6
    shards, paying back most of what the shard split saved. Concurrency keeps
    the per-tree contract exactly: `reclaim` owns one path and reports it.
    """
    items = list(paths)
    if not items:
        return []
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=len(items)) as pool:
        gone = list(pool.map(reclaim, items))
    return [str(item) for item, ok in zip(items, gone) if not ok]


def new_sandbox_root(project: Path | str | None = None) -> Path:
    """One owner-stamped `saipen-core-unit-*` directory under the temp root.

    The stamp names the project the sandbox belongs to when the caller knows
    it: the temp root is shared by every project on the machine, and a run in
    another tree has no business reclaiming this one's sandboxes (T-1823).
    """
    root = Path(tempfile.mkdtemp(prefix=SANDBOX_PREFIX, dir=sandbox_temp_root())).resolve()
    stamp = {"pid": os.getpid(), "created": time.time(), "spawn_phase": "COPYING"}
    if project is not None:
        stamp["project"] = str(Path(project).resolve())
    (root / SANDBOX_OWNER).write_text(json.dumps(stamp), encoding="utf-8")
    from .verification_cache import register_sandbox

    register_sandbox(root)
    return root


def _stamp_pid(value) -> int | None:
    """A process id the ownership grammar can hold, or None.

    bool is an int subclass that parses as pid 0/1, so it is rejected by
    type, not by range. A field the grammar cannot hold says nothing about
    the tree: treating it as "no process" would delete a live run's working
    copy on evidence the stamp never carried (T-2093).
    """
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _owner_stamp(candidate: Path) -> tuple[str, dict | None]:
    """Classify one sandbox's ownership stamp: ``(state, stamp)``.

    Three states, and they are not interchangeable (T-2094):

    * ``absent``  -- no ``owner.json`` at all: a sandbox that predates
      T-1505. It carries no project identity, so only the global legacy age
      policy may touch it.
    * ``damaged`` -- a PRESENT file the grammar cannot hold: unreadable,
      invalid JSON, JSON ``null``, a list, a scalar. Treating JSON ``null`` as
      "no stamp" routed a damaged record into the legacy delete path.
    * ``stamped`` -- a JSON object; its project/process fields are judged by
      the ownership grammar, never by the legacy path.
    """
    try:
        raw = (candidate / SANDBOX_OWNER).read_text(encoding="utf-8")
    except FileNotFoundError:
        return "absent", None
    except (OSError, UnicodeDecodeError):
        return "damaged", None
    try:
        stamp = json.loads(raw)
    except ValueError:
        return "damaged", None
    if not isinstance(stamp, dict):
        return "damaged", None
    return "stamped", stamp


def _owner_pids(owner: dict) -> list:
    """Every process a stamp names as reading the tree: the process that
    created the sandbox, and the family child it handed the tree to.

    The two are different processes by construction -- the family always runs
    as a child of the run that copies the tree -- so a stamp that named only
    the creator could not tell a sweep that the tree was in use. Measured
    2026-10-19 (T-1823): a sandbox was emptied under a live family child while
    the run that created it was itself still alive to write the record.
    """
    return [owner.get("pid"), owner.get("reader")]


def sweep_stale_sandboxes(
    temp_root: Path | None = None,
    now: float | None = None,
    project: Path | str | None = None,
) -> list[str]:
    """Reclaim sandboxes whose owning run is gone; returns the names reclaimed.

    Only direct children of the temp root named `saipen-core-unit-*` are
    considered. A stamped one is stale when NO process its stamp names is
    running; an unstamped one (pre-T-1505) only when it holds a `project/`
    sandbox and is older than LEGACY_SANDBOX_AGE_S. Nothing outside those
    trees is touched.

    ``project`` is the tree the caller is running; a sandbox stamped with a
    DIFFERENT project is never reclaimed, whatever its stamp says about
    liveness. A pid is only meaningful inside one process space, so the
    liveness of a foreign stamp says nothing about the tree, and reclaiming on
    it deletes a live run's working copy (T-1823).

    Ownership is fail-closed (T-2093, T-2094): under an explicit ``project``
    filter, a stamp whose project field is missing or not a string is UNKNOWN
    ownership and is never reclaimed, whatever its pids say. A malformed
    process field likewise licenses no delete -- the stamp must name a valid
    creator pid, and every reader field it does carry must be valid too,
    before the tree may be judged dead. UNKNOWN is kept, not cleaned.

    A sandbox with NO stamp and one with a PRESENT but damaged stamp are
    different states (T-2094). Under a ``project`` filter the unstamped
    legacy tree is kept too: it names no project, so the sweep has no proof
    it is ours, and age alone is not ownership. The legacy age policy still
    runs for a genuinely unstamped tree when the caller asks for a global
    sweep (no ``project``), which is exactly the pre-T-1505 behaviour.
    """
    base = (Path(temp_root).resolve() if temp_root is not None
            else sandbox_temp_root())
    mine = str(Path(project).resolve()) if project is not None else None
    now = time.time() if now is None else now
    reclaimed: list[str] = []
    try:
        candidates = sorted(base.glob(SANDBOX_PREFIX + "*"))
    except OSError:
        return reclaimed
    for candidate in candidates:
        if not candidate.is_dir() or candidate.is_symlink():
            continue
        stale = False
        state, owner = _owner_stamp(candidate)
        if state == "damaged":
            # A present stamp the grammar cannot hold is UNKNOWN ownership.
            # It must never fall through to the legacy delete path, and JSON
            # null is a damaged stamp, not an absent one (T-2094).
            continue
        if state == "stamped":
            recorded = owner.get("project")
            if mine is not None and recorded != mine:
                # Under an explicit project filter, missing or non-string
                # project is UNKNOWN: not "foreign", and not "mine" either.
                continue
            # V4 (T-2092): a stamp that names no usable process is UNKNOWN
            # ownership, not "no live owner". A pid the grammar cannot hold
            # (missing, non-int, bool) says nothing about the tree, and
            # deleting on it reclaims a live run's working copy.
            creator = _stamp_pid(owner.get("pid"))
            if creator is None:
                continue
            reader = _stamp_pid(owner.get("reader"))
            if "reader" in owner and reader is None:
                # A reader field that exists but cannot be held is UNKNOWN:
                # the documented spawn phases (COPYING -> STARTING ->
                # STARTED) either omit the reader or carry a valid pid, so a
                # malformed one is a damaged stamp, not a phase to skip over.
                continue
            pids = [creator] if reader is None else [creator, reader]
            stale = not any(pid_alive(pid) for pid in pids)
        else:
            # Genuinely unstamped (pre-T-1505). It names no project, so a
            # project-scoped sweep cannot prove it belongs to the caller:
            # age alone is not ownership (T-2094). The compatible global
            # policy stays available when no project filter is passed.
            if mine is not None:
                continue
            try:
                age = now - candidate.stat().st_mtime
            except OSError:
                continue
            stale = (candidate / "project").is_dir() and age > LEGACY_SANDBOX_AGE_S
        if stale and reclaim(candidate):
            reclaimed.append(candidate.name)
    return reclaimed


#: Minimum file count before Windows shard cloning uses native multi-threaded
#: `robocopy /MT` instead of Python `shutil.copytree` (avoids process startup
#: overhead on tiny fixtures while delivering ~4.5x speedup on large trees).
_ROBOCOPY_MIN_FILES = 500
_ROBOCOPY_TIMEOUT_S = 600


def _copy_shard_tree(source: Path, target: Path, *, total_files: int = 0) -> None:
    """Clone an already-filtered snapshot directory to a sibling shard sandbox.

    On Windows with large trees, `robocopy /E /SL /MT:8` copies without the
    Python GIL / per-file `copystat` bottleneck (~4.5x measured speedup). Any
    non-success status (`rc >= 8`), timeout, or missing binary cleans the
    partial destination and falls back to `shutil.copytree(..., symlinks=True)`.
    The caller still verifies every shard cryptographically via
    `tree_fingerprint(target) == tested`.
    """
    if os.name == "nt" and total_files >= _ROBOCOPY_MIN_FILES:
        robo = shutil.which("robocopy")
        if robo:
            try:
                proc = subprocess.run(
                    [
                        robo,
                        str(source),
                        str(target),
                        "/E",
                        "/SL",
                        "/MT:8",
                        "/NFL",
                        "/NDL",
                        "/NJH",
                        "/NJS",
                        "/NC",
                        "/NS",
                        "/NP",
                        "/R:2",
                        "/W:1",
                    ],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=_ROBOCOPY_TIMEOUT_S,
                    check=False,
                )
                if 0 <= proc.returncode < 8 and target.is_dir():
                    return
            except (OSError, subprocess.SubprocessError):
                pass
            if target.exists():
                reclaim(target)
    shutil.copytree(source, target, symlinks=True)


def run_family(root: Path | str, *, timeout: int | None = None, jobs: int = 1) -> dict:
    """Run the declared family in a disposable copy; parse the COMPLETE output.

    With ``jobs`` > 1 and a declared command of the discovery shape, the same
    discovery runs as that many concurrent shards, each in its own copy of the
    one consistent snapshot, and every copy must carry the tested fingerprint.
    """
    started = time.monotonic()
    from concurrent.futures import ThreadPoolExecutor

    from .test_runner import _ignore_copy

    # T-2213 residual: this function must NOT rewrite the process environment.
    # TEMP/TMP normalization for children belongs to ONE owner,
    # `test_runner.family_environment`, which resolves the values in its own
    # copy; `verification_cache.capture()` reads that same env, so the recorded
    # identity already depends on the canonical spelling. Sandbox placement
    # resolves its own candidates in `sandbox_temp_root()`. A parent rewrite
    # therefore bought nothing and changed what every later in-process temp
    # consumer saw (and what a separate-process evaluator computed).
    source = Path(root).resolve()
    declared_family = family()
    if timeout is not None:
        declared_family = type(declared_family)(
            declared_family.name, declared_family.command, timeout,
            environment_tools=declared_family.environment_tools,
        )
    shape = shardable(declared_family.command)
    # T-2243 Campaign XXXII: the baseline is the explicit inherited-loader
    # evidence. A module that failed to import in the baseline stays a red the
    # family tolerates; the same failure outside it is an admission defect and
    # must never cost a full execution to discover. No baseline, no admission
    # claim: inventing an empty baseline would refuse every inherited loader.
    baseline_data, baseline_error = load_baseline(source)
    admission_baseline = (
        list(baseline_data.get("red") or ())
        if baseline_error is None and isinstance(baseline_data, dict)
        else None
    )
    from .verification_cache import capture

    mark = time.monotonic()
    verification_identity = capture(source, verification_configuration(timeout=timeout, jobs=jobs))
    identity_wall_s = time.monotonic() - mark
    # No sandbox past the module count: `plan_shards` drops a shard that drew
    # no module, and a sandbox with no shard to run is a copy of the tree
    # paid for nothing.
    count = max(1, min(int(jobs), len(_modules(source, *shape)))) if shape and int(jobs) > 1 else 1
    timings = {"shard_copy_wall_s": 0.0,
               "environment_identity_wall_s": round(identity_wall_s, 6)}
    mark = time.monotonic()
    swept = sweep_stale_sandboxes(project=source)
    timings["sweep_wall_s"] = round(time.monotonic() - mark, 6)
    tmps: list[Path] = []
    temp = sandbox_temp_root()
    resources = {"before": _host_sample(temp), "samples": 0, "min_slots": count}
    initial = resources["before"]
    slots = _resource_slots(initial, {}, count, 0, True)
    while not slots:
        resources.update(min_slots=0, pressure=initial)
        if time.monotonic() - started >= declared_family.timeout:
            raise OSError("CORE_UNIT_RESOURCE_PRESSURE: insufficient memory to start verification")
        time.sleep(2)
        initial = _host_sample(temp)
        slots = _resource_slots(initial, {}, count, 0, True)
    resources["min_slots"] = min(resources["min_slots"], slots)
    try:
        # Each shard lives where the sequential run lives -- its own
        # `saipen-core-unit-*/project` -- so no test sees a longer path.
        tmps = [new_sandbox_root(source) for _ in range(count)]
        sandboxes = [tmp / "project" for tmp in tmps]
        mark = time.monotonic()
        # T-2377: a family shard copies only the declared evidence entries. The
        # manifest is data (tools/sandbox_scope.json), read inside the copy so
        # an unreadable policy refuses the run instead of silently widening it.
        from .sandbox_scope import family_evidence_keep

        copy_metrics = copy_tree_consistent(
            source, sandboxes[0], _ignore_copy,
            evidence_keep=family_evidence_keep(source))
        timings["copy_wall_s"] = round(time.monotonic() - mark, 6)
        # The subject is what was copied, fingerprinted where it was tested:
        # a write to the real tree after this line changes nothing here.
        mark = time.monotonic()
        tested = tree_fingerprint(sandboxes[0])
        timings["hash_wall_s"] = round(time.monotonic() - mark, 6)
        if count == 1:
            admission = _admission_probe(
                sandboxes[0], declared_family, shape, admission_baseline, tmps[0],
            )
            if isinstance(admission, dict) and admission.get("ok") is False:
                # No test was executed: the discovery that would have run the
                # family already found the import defect. The record this
                # produces is a witness, never a product verdict.
                run = {
                    "status": VERDICT_ADMISSION_FAILED,
                    "exit_code": 3,
                    "ran": None,
                    "red": [],
                    "headers": 0,
                    "unparsed": 0,
                    "tallied": None,
                    "sections": {},
                    "stdout": "",
                    "stderr": "",
                    "admission": admission,
                }
            else:
                spool = tmps[0] / "whole-spool"
                spool.mkdir()
                mark = time.monotonic()
                run = _run_whole(sandboxes[0], declared_family, spool)
                timings["execution_wall_s"] = round(time.monotonic() - mark, 6)
                if isinstance(admission, dict):
                    run["admission"] = admission
        else:
            mark = time.monotonic()
            total_files = int(copy_metrics.get("subject_files") or 0) + int(
                copy_metrics.get("canonical_files") or 0
            )
            with ThreadPoolExecutor(max_workers=slots) as pool:
                list(
                    pool.map(
                        lambda target: _copy_shard_tree(
                            sandboxes[0], target, total_files=total_files
                        ),
                        sandboxes[1:],
                    )
                )
                copies = list(pool.map(tree_fingerprint, sandboxes[1:]))
            timings["shard_copy_wall_s"] = round(time.monotonic() - mark, 6)
            if any(item != tested for item in copies):
                raise RuntimeError("CORE_UNIT_SHARD_COPY: a shard copy is not the tested subject")
            plan = plan_shards(_modules(sandboxes[0], *shape), load_durations(source), count)
            # Shard 0 is the catch-all: every module no other shard names.
            named = sorted({name for shard in plan[1:] for name in shard})
            admission_spec = (
                {"admission": {"baseline_red": list(admission_baseline)}}
                if admission_baseline is not None else {}
            )
            specs = [
                {"exclude": named, **admission_spec},
                *({"include": shard, **admission_spec} for shard in plan[1:]),
            ]
            mark = time.monotonic()
            with ThreadPoolExecutor(max_workers=len(specs)) as pool:
                shards = _run_adaptive_shards(
                    pool,
                    lambda index: _run_shard(
                        sandboxes[index], declared_family, shape, specs[index], tmps[index]
                    ),
                    tmps[:len(specs)], resources, declared_family.timeout,
                )
            run = merge_shards(shards)
            timings["execution_wall_s"] = round(time.monotonic() - mark, 6)
    finally:
        mark = time.monotonic()
        leaked = reclaim_all(tmps)
        timings["cleanup_wall_s"] = round(time.monotonic() - mark, 6)
        resources["after"] = _host_sample(temp)
    return {
        **run,
        "sandboxes_swept": swept,
        "sandboxes_leaked": leaked,
        "fingerprint": tested,
        "jobs": count,
        "timings_s": timings,
        "host_resources": resources,
        "copy_metrics": copy_metrics,
        "verification_identity": verification_identity,
        "duration_s": round(time.monotonic() - started, 1),
        "timeout_s": declared_family.timeout,
        "command": ["python", *declared_family.command[1:]],
    }


def _consistency(run: dict) -> list[str]:
    """What makes a run -- or one shard of it -- not a complete run."""
    red = run.get("red") or []
    problems = []
    if run.get("status") == "TIMEOUT":
        problems.append(f"the family did not finish inside {run.get('timeout_s')} s")
    if not run.get("ran"):
        problems.append("no 'Ran N tests' line: the family did not run to its summary")
    if run.get("exit_code") not in (0, None) and not red:
        problems.append(f"exit code {run.get('exit_code')} with no parsed red test")
    if run.get("exit_code") == 0 and red:
        problems.append("exit code 0 contradicts the parsed red tests")
    if run.get("unparsed"):
        problems.append(f"{run['unparsed']} red header(s) outside the id grammar")
    if run.get("tallied") is not None and run.get("tallied") != run.get("headers"):
        problems.append(
            f"unittest tallied {run['tallied']} red but {run.get('headers')} header(s) were read"
        )
    return problems


def judge(run: dict, baseline_red) -> dict:
    """The verdict of one run against the baseline; the arithmetic lives here only."""
    red = set(run.get("red") or [])
    inherited = set(baseline_red or [])
    new_red = sorted(red - inherited)
    fixed = sorted(inherited - red)
    admission = run.get("admission")
    if isinstance(admission, dict) and admission.get("checked") and admission.get("ok") is False:
        # T-2243 Campaign XXXII: the discovery refused BEFORE execution, so no
        # test ran and no product red exists. Typed separately from FAIL: an
        # admission defect must not be triaged as a regression nor reused.
        refused = list(admission.get("new_loader_errors") or [])
        return {
            "verdict": VERDICT_ADMISSION_FAILED,
            "new_red": [],
            "fixed": [],
            "problems": [
                "cheap admission refused the family before execution: "
                + f"{len(refused)} test module(s) failed to import outside the baseline: "
                + ", ".join(refused)
            ],
            "admission": admission,
        }
    infrastructure = run.get("infrastructure")
    if isinstance(infrastructure, dict) and infrastructure.get("invalidated"):
        # T-2243: the installed generation moved while this family ran, so its
        # red set measures the machine, not the tree. Typed as infrastructure:
        # never PASS, never reusable, and the product-shaped red is preserved
        # only as untrusted evidence so a genuine regression is not erased.
        return {
            "verdict": VERDICT_INFRA_INVALIDATED,
            "new_red": [],
            "fixed": [],
            "problems": [],
            "untrusted_red": new_red,
            "infrastructure": infrastructure,
        }
    problems = _consistency(run)
    for index, shard in enumerate(run.get("shards") or []):
        if (run.get("ran") and not run.get("partition_error")
                and _empty_partition_member(shard, run.get("membership_proof"))):
            continue
        shard_run = {**shard, "timeout_s": run.get("timeout_s")}
        problems.extend(f"shard {index}: {problem}" for problem in _consistency(shard_run))
    if run.get("partition_error"):
        problems.append(str(run["partition_error"]))
    if run.get("membership_required") and not run.get("membership_proof"):
        problems.append("the run has no exact shard membership proof")
    if new_red:
        problems.append(f"{len(new_red)} new red outside the baseline")
    return {
        "verdict": "FAIL" if problems else "PASS",
        "new_red": new_red,
        "fixed": fixed,
        "problems": problems,
    }


def _git_head(root: Path) -> str | None:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=root,
            # No shared stdin and a bound: this one call sat for two hours
            # behind an orphaned test child that was reading the stdin both
            # had inherited (T-1624), so the record was never written.
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True, encoding="utf-8",
            check=False,
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    return out.stdout.strip() or None


def full_scope_problem(record: dict) -> str | None:
    """A scoped executor/configuration cannot be relabelled as full evidence."""
    if (record.get("scope_kind") == "impact-subset"
            or record.get("verification_tier") not in (None, "FULL")):
        return "narrow verification scope cannot authorize a full core-unit family"
    identity = record.get("verification_identity")
    configuration = identity.get("configuration") if isinstance(identity, dict) else None
    if isinstance(configuration, dict) and configuration.get("family") != FAMILY_NAME:
        return "full core-unit evidence uses a scoped verification configuration"
    return None


def write_record(root: Path | str, run: dict, fingerprint: str) -> dict:
    """Judge ``run`` against the current baseline and persist the record."""
    if issue := full_scope_problem(run):
        raise ValueError(issue)
    base = Path(root)
    baseline, error = load_baseline(base)
    if error:
        raise ValueError(error)
    verdict = judge(run, baseline["red"])
    now = datetime.datetime.now(datetime.timezone.utc)
    from .verification_cache import capture

    verification_identity = run.get("verification_identity")
    if verification_identity is None:
        verification_identity = capture(base, verification_configuration())
    record = {
        "schema": SCHEMA_VERSION,
        "family": FAMILY_NAME,
        "command": run["command"],
        "fingerprint": fingerprint,
        "verification_identity": verification_identity,
        "fingerprint_excludes": list(FINGERPRINT_EXCLUDED + FAMILY_INPUT_EXCLUDED),
        "baseline_sha256": baseline_digest(base),
        "head": _git_head(base),
        "finished_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "status": run["status"],
        "exit_code": run["exit_code"],
        "ran": run["ran"],
        "duration_s": run["duration_s"],
        "timeout_s": run.get("timeout_s"),
        "headers": run.get("headers"),
        "unparsed": run.get("unparsed"),
        "tallied": run.get("tallied"),
        "red": run["red"],
        "red_sections": run.get("sections") or {},
        "processes_leaked": run.get("processes_leaked") or [],
        "processes_observed_at_close": run.get("processes_observed_at_close") or [],
        "process_cleanup_measured": run.get("process_cleanup_measured") is True,
        "process_cleanup_clean": run.get("process_cleanup_clean") is True,
        # T-1472: how the one discovery was executed, and the proof that its
        # shards covered it. Absent for a whole (single-process) run.
        **{
            key: run[key]
            for key in ("jobs", "discovered", "partition_error", "shards", "module_durations_s",
                        "timings_s", "copy_metrics", "host_resources",
                        "membership_required", "membership_proof",
                        "execution_accounted", "unexecuted",
                        "discovery_process_s", "admission", "runtime_pinning")
            if run.get(key) is not None
        },
        **verdict,
    }
    directory = base / RECORD_DIR_REL
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{fingerprint[:16]}-{now.strftime('%Y%m%dT%H%M%S%fZ')}.json"
    path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return {
        "record": record,
        "path": path.relative_to(base).as_posix(),
        "sha256": _sha256_file(path),
    }


def verification_configuration(*, timeout=None, jobs=None) -> dict:
    declared_family = family()
    return {"family": FAMILY_NAME, "command": list(declared_family.command),
            "timeout": timeout if timeout is not None else declared_family.timeout,
            "jobs": DEFAULT_JOBS if jobs is None else int(jobs),
            "environment_tools": (list(declared_family.environment_tools)
                                  if declared_family.environment_tools is not None else None)}


def reusable_record(
    root: Path | str, fingerprint: str, *, verification_identity=None
) -> dict | None:
    """The newest PASS record of exactly this tree and baseline, or None.

    The family's subject is the fingerprinted content, so a Work that changed
    none of it (state, knowledge, a doc outside the trees) is proven by the run
    that already tested those bytes; rerunning would measure the same subject.
    """
    base = Path(root)
    baseline, error = load_baseline(base)
    if error:
        return None
    from .verification_cache import capture

    from .verification_cache import replay_supported

    expected = verification_identity or capture(base, verification_configuration())
    if not replay_supported(expected):
        return None
    digest = baseline_digest(base)
    for path in sorted((base / RECORD_DIR_REL).glob(f"{fingerprint[:16]}-*.json"), reverse=True):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(record, dict):
            return None
        if (
            record.get("fingerprint") == fingerprint
            and record.get("baseline_sha256") == digest
            and record.get("verification_identity") == expected
        ):
            # Latest compatible outcome wins. A new red must not resurrect
            # an older PASS of the same generation/environment/configuration.
            if full_scope_problem(record) or judge(record, baseline["red"])["verdict"] != "PASS":
                return None
            return {
                "record": record,
                "path": path.relative_to(base).as_posix(),
                "sha256": _sha256_file(path),
            }
    return None


#: T-2163 Campaign XII: the pre-run answers to "must this family run again?".
#: Derived from the records the evidence store already owns; never a second
#: source of truth, and never a permission: the decision categories explain a
#: refusal, ``reusable_record`` stays the single reuse owner.
DECISION_REUSABLE = "REUSABLE_EXACT_RECORD"
DECISION_NEW_SOURCE = "NEW_SOURCE_VERIFICATION_REQUIRED"
DECISION_NEW_BASELINE = "NEW_BASELINE_VERIFICATION_REQUIRED"
DECISION_NEW_ENVIRONMENT = "NEW_ENVIRONMENT_VERIFICATION_REQUIRED"
DECISION_TRIAGE = "PREVIOUS_FAILURE_REQUIRES_TRIAGE"
DECISION_INFRASTRUCTURE_INVALIDATED = "INFRASTRUCTURE_INVALIDATED_VERIFICATION"
DECISION_ADMISSION_FAILED = "ADMISSION_FAILED_REQUIRES_FIX"
DECISION_EVALUATOR_MISMATCH = "EVALUATOR_ENVIRONMENT_MISMATCH"
DECISION_INVALID = "INVALID_OR_CORRUPT_RECORD"


def preflight(
    root: Path | str,
    fingerprint: str | None = None,
    *,
    verification_identity: dict | None = None,
) -> dict:
    """Read-only: does an expensive family run have to run, and why.

    One identity capture (the caller's when ``verification_identity`` holds
    it), the records already on disk for THIS tree fingerprint, newest first,
    and a decision category with dimension-level reasons. Nothing is written,
    no record is rewritten, and a mismatching record is reported, never
    resuscitated: an unusable PASS answers EVALUATOR_ENVIRONMENT_MISMATCH or
    NEW_ENVIRONMENT_VERIFICATION_REQUIRED instead of silent reuse.
    """
    base = Path(root)
    fingerprint = fingerprint or tree_fingerprint(base)
    from .verification_cache import dimension_mismatches

    report: dict = {
        "ok": True,
        "decision": None,
        "fingerprint": fingerprint,
        "baseline_sha256": None,
        "evaluator": {},
        "records": [],
        "reusable_record": None,
        "reasons": [],
    }
    baseline, error = load_baseline(base)
    if error or not isinstance(baseline, dict):
        report["ok"] = False
        report["reasons"] = [str(error)]
        return report
    report["baseline_sha256"] = baseline_digest(base)
    from .verification_cache import capture

    expected = verification_identity or capture(base, verification_configuration())
    verifiers = expected.get("verifiers") if isinstance(expected, dict) else {}
    engine_file = (verifiers or {}).get("core_unit.py") or {}
    report["evaluator"] = {
        "identity_rule": expected.get("identity_rule") if isinstance(expected, dict) else None,
        "verifiers_root": str(Path(str(engine_file.get("path", ""))).parent),
    }
    reusable = reusable_record(base, fingerprint, verification_identity=expected)
    if reusable is not None:
        report["reusable_record"] = reusable
        report["decision"] = DECISION_REUSABLE
        report["reasons"] = [
            "a PASS record of this exact tree, baseline and verification "
            "identity already exists -- reuse it; do not re-run the family"
        ]
        return report
    for path in sorted(
        (base / RECORD_DIR_REL).glob(f"{fingerprint[:16]}-*.json"), reverse=True
    ):
        entry: dict = {"path": path.relative_to(base).as_posix()}
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            entry["problem"] = "record is not readable JSON"
            report["records"].append(entry)
            continue
        if not isinstance(record, dict):
            entry["problem"] = "record is not a mapping"
            report["records"].append(entry)
            continue
        verdict = judge(record, baseline.get("red") or [])
        entry["verdict"] = verdict["verdict"]
        entry["new_red"] = verdict["new_red"]
        entry["problems"] = verdict["problems"]
        entry["baseline_match"] = record.get("baseline_sha256") == report["baseline_sha256"]
        if issue := full_scope_problem(record):
            entry["scope_problem"] = issue
        identity = record.get("verification_identity")
        if not isinstance(identity, dict):
            entry["identity_compatible"] = False
            entry["invalid_identity"] = True
            entry["reasons"] = ["record carries no verification environment identity"]
        else:
            entry["identity_compatible"] = identity == expected
            if not entry["identity_compatible"]:
                entry["reasons"] = dimension_mismatches(expected, identity)
        report["records"].append(entry)
    if not report["records"]:
        report["decision"] = DECISION_NEW_SOURCE
        report["reasons"] = [
            "no core-unit record exists for this tree fingerprint -- a full "
            "family run at this boundary is new source verification"
        ]
        return report
    newest = report["records"][0]
    if newest.get("problem") or newest.get("invalid_identity"):
        report["decision"] = DECISION_INVALID
        report["reasons"] = [
            newest.get("problem")
            or "record carries no verification environment identity"
        ]
        return report
    if newest.get("identity_compatible") is False:
        reasons = list(newest.get("reasons") or [])
        report["reasons"] = reasons
        report["decision"] = (
            DECISION_EVALUATOR_MISMATCH
            if reasons and all("verifier route differs" in item for item in reasons)
            else DECISION_NEW_ENVIRONMENT
        )
        return report
    if not newest.get("baseline_match"):
        report["decision"] = DECISION_NEW_BASELINE
        report["reasons"] = [
            "the current baseline differs from the one this record was judged "
            "against -- fresh verification against the current baseline"
        ]
        return report
    if newest.get("verdict") == VERDICT_INFRA_INVALIDATED:
        # T-2243: this run measured an installed-generation swap, not the
        # tree. Sending it to product triage would send an agent to debug
        # files that were never at fault; a fresh run against a settled
        # generation is the only honest next step.
        report["decision"] = DECISION_INFRASTRUCTURE_INVALIDATED
        report["reasons"] = [
            "the newest record is an infrastructure invalidation (the installed "
            "generation moved during the run); re-run the family on a settled "
            "generation instead of triaging its untrusted red set"
        ]
        return report
    if newest.get("verdict") == VERDICT_ADMISSION_FAILED:
        # T-2243 Campaign XXXII: no test executed. The defect is a module that
        # cannot import; triaging a red set would be triaging nothing.
        report["decision"] = DECISION_ADMISSION_FAILED
        report["reasons"] = [
            "the newest record refused at cheap admission: one or more test "
            "modules failed to import before execution; fix the import or add "
            "the inherited loader identity to the baseline explicitly"
        ]
        return report
    if newest.get("verdict") != "PASS":
        report["decision"] = DECISION_TRIAGE
        report["reasons"] = [
            "the newest record for this tree failed: triage the named new red "
            "with a focused run before repeating the whole family"
        ]
        return report
    report["decision"] = DECISION_NEW_SOURCE
    report["reasons"] = [
        "no admissible record answers this tree, baseline and environment yet"
    ]
    return report


def evidence_line(written: dict) -> str:
    """The anchored LOG text that cites one record."""
    record = written["record"]
    return (
        f"{MARKER} {record['verdict']} family:{FAMILY_NAME} ran:{record['ran']} "
        f"red:{len(record['red'])} new_red:{len(record['new_red'])} "
        f"fixed:{len(record['fixed'])} fingerprint:{record['fingerprint'][:16]} "
        f"record:{written['path']} sha256:{written['sha256']}"
    )


def parse_evidence(text: str) -> dict | None:
    """The anchored citation in one LOG text, or None for anything else."""
    match = _EVIDENCE_RE.match((text or "").strip())
    return match.groupdict() if match else None


def _current_cycle(ticket_id: str, events: list[dict]) -> list[dict] | None:
    from .log import _is_verify_boundary

    for index in range(len(events) - 1, -1, -1):
        event = events[index]
        if (
            event.get("ticket") == ticket_id
            and event.get("taxonomy") == "RUN"
            and _is_verify_boundary(event)
        ):
            return events[index:]
    return None


def evidence_command(ticket_id: str) -> str:
    return f"python tools/core_unit.py evidence {ticket_id}"


_DELTA_CLASS_RE = re.compile(r"\bdelta-class:\s*(none|source)\b")


def _current_cycle_delta_class(ticket_id: str, events: list[dict]) -> str | None:
    """The ticket's CURRENT VERIFY cycle delta-class declaration, or None.

    W-A (SRC-436 INV-8; SRC-437 IV): the focused corridor exists for
    delta-free Work; a ticket that carries a source delta remains owned by
    the declared family. The declaration rides the machine-owned VERIFY
    boundary reason -- `saipen transition VERIFY <T-###> delta-class: source`
    (or `none`) -- because `_is_verify_boundary` already owns that grammar
    (T-1577's hostile-regression marker rule), so no hand-written prose and
    no foreign event can reach this branch. An undeclared cycle keeps the
    corridor's pre-W-A behavior, which is why T-2115's measured closure
    (`ae206267c`, focused-only with 109 inherited family reds) names the
    exact defect class this enforcement eliminates.
    """
    cycle = _current_cycle(ticket_id, events)
    if not cycle:
        return None
    match = re.match(
        r"^transition to VERIFY(?:\s+--\s+(.*))?$", str(cycle[0].get("text") or "")
    )
    if not match or not match.group(1):
        return None
    declared = _DELTA_CLASS_RE.search(match.group(1))
    return declared.group(1) if declared else None


# T-2133 (Campaign VII P0-B, SRC-436 measurement): the machine-minted
# BUILD-boundary identity. ``_plan_transition`` appends the token AFTER the
# composed reason text, so the token is the only text that can anchor the
# line END -- caller prose can reach the reason but never the last position.
# A cycle whose BUILD boundary predates the minting answers None and keeps
# the declared-class rule: the honest activation bound, never a silent
# "unchanged" verdict.
_TREE_IDENTITY_RE = re.compile(r"\s+tree-identity:([0-9a-f]{16})$")


def _cycle_boundary_identity(ticket_id: str, phase: str, events: list[dict]) -> str | None:
    """The ticket's measured tree identity at its latest ``phase`` entry.

    Scans backward for the ticket's latest ``transition to {phase}`` event and
    reads the END-anchored machine token off it. A boundary without a token
    answers None, so a legacy construction stays honestly unmeasured instead
    of being misread as an unchanged tree; a foreign ticket's boundary and
    mid-line prose never match this ticket's measurement.
    """
    prefix = f"transition to {phase}"
    for event in reversed(events):
        text = str(event.get("text") or "")
        if (
            event.get("ticket") != ticket_id
            or event.get("taxonomy") != "RUN"
            or not text.startswith(prefix)
        ):
            continue
        match = _TREE_IDENTITY_RE.search(text)
        return match.group(1) if match else None
    return None


def _current_tree_family_record(root: Path | str) -> str | None:
    """The independent no-delta proof for a legacy cycle, or None.

    Campaign VIII P0 (T-2133 activation): a full-family record whose
    fingerprint IS the current tree's and whose baseline IS the current
    baseline proves the whole declared family already ran on EXACTLY these
    bytes -- so a legacy BUILD cycle without a minted identity still has an
    honest answer to the source-delta question. Anything else (a stale
    record of an older tree, a broken shard, other baselines) is not a
    proof, and a missing measurement must never authorize the corridor.
    """
    base = Path(root)
    fingerprint = tree_fingerprint(base)
    for path in sorted(
        (base / RECORD_DIR_REL).glob(f"{fingerprint[:16]}-*.json"), reverse=True
    ):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (
            record.get("schema") == SCHEMA_VERSION
            and record.get("family") == FAMILY_NAME
            and record.get("fingerprint") == fingerprint
            and record.get("baseline_sha256") == baseline_digest(base)
            and record.get("verdict") not in (VERDICT_INFRA_INVALIDATED,
                                              VERDICT_ADMISSION_FAILED)
            and full_scope_problem(record) is None
        ):
            return path.name
    return None


def ship_gate(root: Path | str, ticket_id: str, events: list[dict]) -> str | None:
    """Why ``ticket_id`` may not enter SHIP, or None.

    Silent for a project that does not declare the family. Otherwise the
    ticket's CURRENT VERIFY cycle must cite intact executed evidence for the
    current tree. A focused-policy project may use focused evidence locally;
    otherwise the full family and current baseline are mandatory here.
    A cycle that declares `delta-class: source` (W-A, SRC-436 INV-8) carries
    a source delta, so focused evidence cannot substitute for the family.
    T-2133 (Campaign VII P0-B) closes the declaration's blind side: the
    machine-minted BUILD-boundary identity is compared with the current
    tree, and a measured delta takes the family corridor NO MATTER what the
    cycle declared -- the declaration stays advisory, the bytes decide.
    Campaign VIII P0 (T-2133 activation) closes the legacy side too: a
    BUILD boundary WITHOUT the minted identity no longer falls back to the
    declaration; the focused corridor opens only with an independent
    no-delta proof (``_current_tree_family_record``), so across new and
    legacy work the same invariant holds -- unmeasured trees never ship
    focused-only.
    """
    base = Path(root)
    if not declared(base):
        return None
    from . import focused_unit

    focused, policy_error = focused_unit.policy(base)
    if policy_error:
        return policy_error
    delta_class = _current_cycle_delta_class(ticket_id, events)
    cycle = _current_cycle(ticket_id, events)
    build_identity = None
    measured_identity = None
    if cycle is not None:
        build_identity = _cycle_boundary_identity(
            ticket_id, "BUILD", events[: len(events) - len(cycle)]
        )
        if build_identity is not None:
            measured_identity = tree_fingerprint(base)[:16]
    measured_delta = (
        build_identity is not None and measured_identity != build_identity
    )
    if focused and delta_class != "source" and not measured_delta:
        if build_identity is None and _current_tree_family_record(base) is None:
            return (
                f"{ticket_id} may not take the focused corridor: its BUILD "
                "boundary carries no measured tree identity (legacy cycle) "
                "and no independent no-delta proof exists -- no full-family "
                "record of the current tree and baseline; a missing "
                "measurement never authorizes focused-only publication "
                "(Campaign VIII, T-2133). Re-enter BUILD to mint the "
                "identity, or run the declared family."
            )
        cited, problem = focused_unit.ship_gate(base, ticket_id, events)
        if cited:
            return problem
    baseline, error = load_baseline(base)
    if error:
        return f"the declared core-unit family has no usable baseline: {error}"
    cycle = _current_cycle(ticket_id, events)
    if cycle is None:
        return f"{ticket_id} has no current VERIFY cycle to carry core-unit evidence"
    cited = None
    for event in reversed(cycle):
        if event.get("ticket") != ticket_id or event.get("taxonomy") != "RUN":
            continue
        cited = parse_evidence(event.get("text", ""))
        if cited is not None:
            break
    if cited is None:
        why = (
            f"the current VERIFY cycle of {ticket_id} names no run of the declared "
            f"core-unit family ({' '.join(family().command[1:])})"
        )
        if delta_class == "source":
            why += (
                "; this cycle declares a source delta (W-A, SRC-436 INV-8), so "
                "focused evidence cannot substitute for the family"
            )
        elif measured_delta:
            why += (
                f"; the tree identity measured at this cycle's BUILD boundary "
                f"({build_identity}) differs from the current tree "
                f"({measured_identity}) -- T-2133 (Campaign VII P0-B): a "
                "delta-class declaration is a claim and the bytes decide, so "
                "focused evidence cannot substitute for the family"
            )
        return why
    path = base / cited["record"]
    try:
        if not path.resolve().is_relative_to((base / RECORD_DIR_REL).resolve()):
            return f"cited record {cited['record']} is outside {RECORD_DIR_REL}"
        if _sha256_file(path) != cited["sha"]:
            return f"cited record {cited['record']} does not match its sha256"
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return f"cited record {cited['record']} is unreadable: {exc}"
    if record.get("family") != FAMILY_NAME or record.get("schema") != SCHEMA_VERSION:
        return f"cited record {cited['record']} is not a {FAMILY_NAME!r} family record"
    if issue := full_scope_problem(record):
        return issue
    verdict = judge(record, baseline["red"])
    if verdict["verdict"] != "PASS":
        return f"cited core-unit run is not admissible: {'; '.join(verdict['problems'])}"
    if record.get("baseline_sha256") != baseline_digest(base):
        return "cited core-unit run was judged against a different baseline"
    if record.get("fingerprint") != tree_fingerprint(base):
        return (
            "cited core-unit run tested a different tree: the working tree "
            f"(outside {', '.join(FINGERPRINT_EXCLUDED)}) changed after it ran"
        )
    from .verification_cache import compatible, incompatibility, replay_supported
    from .verification_cache import incompatibility_detail

    if not compatible(base, record.get("verification_identity")):
        reason = incompatibility(record.get("verification_identity"))
        if reason is None:
            reason = incompatibility_detail(base, record.get("verification_identity"))
        message = ("cited core-unit run has missing or incompatible "
                   "verification environment identity")
        return message + (f" ({reason})" if reason else "")
    if not replay_supported(record["verification_identity"]):
        return "cited core-unit run has unresolved verification runtime dependencies"
    return None


def main(argv: list[str] | None = None) -> int:
    """CLI; run as ``python tools/core_unit.py`` (the package uses relative imports)."""
    import argparse

    parser = argparse.ArgumentParser(prog="core_unit.py", description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    evidence = sub.add_parser("evidence", help="run the family and cite it in the ticket's LOG")
    evidence.add_argument("ticket")
    evidence.add_argument("--project-root", default=".")
    evidence.add_argument("--agent")
    evidence.add_argument("--timeout", type=int)
    evidence.add_argument(
        "--jobs",
        type=int,
        default=None,
        help="discovery shards (default bounded by TEMP space, adaptive concurrency, 1 = whole)",
    )
    evidence.add_argument(
        "--fresh", action="store_true", help="run even when a PASS record of this tree exists"
    )
    focused = sub.add_parser(
        "focused", help="bounded ticket checks; full evidence is still required to publish"
    )
    preflight_parser = sub.add_parser(
        "preflight",
        help="read-only: must this family run, and if an existing record is refused, why",
    )
    preflight_parser.add_argument("--project-root", default=".")
    preflight_parser.add_argument("--fingerprint")
    focused.add_argument("ticket")
    focused.add_argument("--project-root", default=".")
    focused.add_argument("--agent")
    focused.add_argument(
        "--pattern", action="append", required=True,
        help="test filename/glob in tools/; repeat for direct consumers",
    )
    focused.add_argument(
        "--timeout", type=int, default=300, help="total local test budget, 1..300 seconds"
    )
    focused.add_argument("--fresh", action="store_true")
    impact = sub.add_parser("impact", help="conservative impact plan or scoped execution")
    impact.add_argument("ticket")
    impact.add_argument("--project-root", default=".")
    impact.add_argument("--agent")
    impact.add_argument("--changed", action="append",
                        help="explicit changed path; default: Git delta")
    impact.add_argument("--plan", action="store_true",
                        help="read-only; never executes or cites a check")
    impact.add_argument("--timeout", type=int, default=300)
    impact.add_argument("--fresh", action="store_true")
    baseline = sub.add_parser("baseline", help="record the family's current red set")
    baseline.add_argument("--project-root", default=".")
    baseline.add_argument("--from-record", help="a record path to take the red set from")
    baseline.add_argument(
        "--grow",
        metavar="REASON",
        help="required when the new baseline adds red ids the old one lacks",
    )
    baseline.add_argument("--timeout", type=int)
    baseline.add_argument("--jobs", type=int, default=None)
    args = parser.parse_args(argv)
    root = Path(args.project_root).resolve()

    if args.command == "impact":
        from .verification_impact import command

        return command(root, args)
    if args.command == "preflight":
        report = preflight(root, getattr(args, "fingerprint", None))
        _emit(report)
        return 0 if report.get("ok") else 1
    if args.command == "baseline":
        return _baseline(root, args)
    if args.command == "focused":
        from .focused_unit import evidence as focused_evidence

        return focused_evidence(root, args)
    return _evidence(root, args)


def _emit(payload: dict) -> int:
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0 if payload["ok"] else 1


def _baseline(root: Path, args) -> int:
    if args.from_record:
        record = json.loads((root / args.from_record).read_text(encoding="utf-8"))
        run = {key: record.get(key) for key in ("status", "exit_code", "ran", "red", "command")}
    else:
        from .inflight import holding
        from .publication_lease import verification_lease

        with verification_lease(
            root, command="core_unit baseline", timeout_s=args.timeout
        ) as lease:
            with holding(root, "", "core_unit baseline"):
                effective_jobs = (
                    int(args.jobs)
                    if args.jobs is not None
                    else jobs_for_temp_space(root, DEFAULT_JOBS)
                )
                with lease.pinning_context():
                    run = run_family(root, timeout=args.timeout, jobs=effective_jobs)
                    invalidation = lease.effective_invalidation()
                run["runtime_pinning"] = lease.pinning_evidence()
            if invalidation is not None:
                return _emit(
                    {
                        "ok": False,
                        "verdict": VERDICT_INFRA_INVALIDATED,
                        "code": invalidation.get("code"),
                        "infrastructure": invalidation,
                        "runtime_pinning": run.get("runtime_pinning"),
                        "detail": (
                            "the installed generation moved during the baseline run; "
                            "the measured red set describes the machine, not the tree, "
                            "and is not recorded as a baseline"
                        ),
                    }
                )
        keep_durations(root, run.get("module_durations_s") or {})
    if run["status"] not in ("PASS", "FAIL") or not run["ran"]:
        return _emit({"ok": False, "detail": "the family did not complete", "run": run})
    old, _error = load_baseline(root)
    grown = sorted(set(run["red"]) - set((old or {}).get("red") or []))
    if old is not None and grown and not args.grow:
        return _emit(
            {"ok": False, "detail": "baseline would grow; pass --grow REASON", "grown": grown}
        )
    data = {
        "schema": SCHEMA_VERSION,
        "family": FAMILY_NAME,
        "command": run["command"],
        "recorded_at": _git_head(root),
        "ran": run["ran"],
        "grown_because": args.grow if grown else None,
        "red": sorted(run["red"]),
    }
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    (root / BASELINE_REL).write_text(text, encoding="utf-8")
    return _emit({"ok": True, "red": len(data["red"]), "grown": grown})


class _EvidenceIncomplete(ValueError):
    def __init__(self, payload):
        super().__init__(payload["detail"])
        self.payload = payload


def _produce_evidence(
    root: Path,
    args,
    fingerprint: str,
    expected: dict,
    *,
    jobs: int | None = None,
    lease=None,
) -> dict:
    from .inflight import holding

    effective_jobs = (
        int(jobs)
        if jobs is not None
        else (int(args.jobs) if args.jobs is not None else jobs_for_temp_space(root, DEFAULT_JOBS))
    )
    # T-2243: the caller already holds the verification lease across the
    # identity capture, single-flight queueing and this execution. `holding`
    # freezes source edits; the lease is what the publisher reads and what
    # types an installed-generation move at the end of each attempt.
    with holding(root, args.ticket, "core_unit evidence"):
        for attempts in range(1, EVIDENCE_DRIFT_RETRIES + 1):
            if lease is not None:
                with lease.pinning_context():
                    run = run_family(root, timeout=args.timeout, jobs=effective_jobs)
                    invalidation = lease.effective_invalidation()
                run["runtime_pinning"] = lease.pinning_evidence()
            else:
                run = run_family(root, timeout=args.timeout, jobs=effective_jobs)
                invalidation = None
            run.setdefault("verification_identity", expected)
            # One snapshot per attempt: a moved installed generation is
            # stamped on the run so `judge` can type it honestly.
            if invalidation is not None:
                run["infrastructure"] = invalidation
            keep_durations(root, run.get("module_durations_s") or {})
            written = write_record(root, run, run.get("fingerprint") or fingerprint)
            keep_red_sections(root, written["path"], run.get("sections") or {})
            written["sandboxes_leaked"] = run.get("sandboxes_leaked") or []
            if invalidation is not None:
                return written
            if tree_fingerprint(root) == written["record"]["fingerprint"]:
                return written
        raise _EvidenceIncomplete({
            "ok": False,
            "detail": (
                "the working tree changed after the family's copy was taken, "
                f"and kept changing across {attempts} snapshots; the record describes "
                "the copy that ran and is not cited. Remove the drift and request "
                "evidence of the stable generation."
            ),
            "verdict": written["record"]["verdict"], "record": written["path"],
            "attempts": attempts,
        })


def _evidence(root: Path, args) -> int:
    request_started = time.monotonic()
    request_started_ns = time.time_ns()
    from . import operations
    from .state import parse_state
    from .verification_cache import capture, compatible, single_flight

    _baseline_data, error = load_baseline(root)
    if error:
        return _emit({"ok": False, "detail": error})
    state = parse_state((root / ".saipen/STATE.md").read_text(encoding="utf-8"))
    agent = args.agent or state.get("agent") or "unknown"
    board = (root / ".saipen/BOARD.md").read_text(encoding="utf-8")
    refusal = operations._active_claim_refusal(state, board, agent)
    if refusal is not None:
        return _emit(refusal.to_dict())
    fingerprint = tree_fingerprint(root)
    effective_jobs = (
        int(args.jobs) if args.jobs is not None else jobs_for_temp_space(root, DEFAULT_JOBS)
    )
    try:
        from .publication_lease import verification_lease

        # T-2243: the identity is captured INSIDE the admission section that
        # writes the verifier lease, so a publication can no longer move a
        # hashed surface between the identity capture and the execution. The
        # lease then covers single-flight queueing, the run and the citation.
        configuration = verification_configuration(timeout=args.timeout, jobs=effective_jobs)
        with verification_lease(
            root,
            ticket=args.ticket,
            command="core_unit evidence",
            fingerprint=fingerprint,
            timeout_s=args.timeout,
            wait_for_publication=0,
            admit=lambda: capture(root, configuration),
        ) as lease:
            expected = lease.admitted
            written = None if args.fresh else reusable_record(
                root, fingerprint, verification_identity=expected
            )
            identity = {"family": FAMILY_NAME, "fingerprint": fingerprint,
                        "verification_identity": expected}
            with single_flight(root, identity, fresh=args.fresh, available=written,
                               request_started_ns=request_started_ns,
                               request_started_monotonic=request_started,
                               consumer=args.ticket) as flight:
                if flight.written is None:
                    if tree_fingerprint(root) != fingerprint:
                        raise ValueError("source generation changed while waiting for verification")
                    flight.publish(
                        _produce_evidence(
                            root, args, fingerprint, expected, jobs=effective_jobs, lease=lease
                        )
                    )
                written = flight.written
                reused, joined = flight.reused, flight.joined
                if written["record"].get("verdict") == VERDICT_INFRA_INVALIDATED:
                    # T-2243: no citation, no triage, no reuse -- the run measured
                    # a machine that changed under it. The record is kept verbatim
                    # as the witness; the typed code says what to do next.
                    infrastructure = written["record"].get("infrastructure") or {}
                    return _emit(
                        {
                            "ok": False,
                            "verdict": VERDICT_INFRA_INVALIDATED,
                            "code": infrastructure.get("code"),
                            "detail": (
                                "the installed generation moved during verification; "
                                "this record is infrastructure invalidation, not product "
                                "regression -- re-run on a settled generation (the next "
                                "scheduled publication defers while it runs)"
                            ),
                            "infrastructure": infrastructure,
                            "ran": written["record"].get("ran"),
                            "untrusted_red": written["record"].get("untrusted_red") or [],
                            "record": written["path"],
                            "request_wall_s": round(time.monotonic() - request_started, 6),
                        }
                    )
                if written["record"].get("verdict") == VERDICT_ADMISSION_FAILED:
                    # T-2243 Campaign XXXII: the record is the witness that the
                    # family refused BEFORE any test ran. It is never cited as
                    # ticket evidence and never reused as a PASS.
                    admission = written["record"].get("admission") or {}
                    return _emit(
                        {
                            "ok": False,
                            "verdict": VERDICT_ADMISSION_FAILED,
                            "detail": (
                                "cheap admission refused the family before "
                                "execution: "
                                + ", ".join(admission.get("new_loader_errors") or [])
                            ),
                            "admission": admission,
                            "record": written["path"],
                            "request_wall_s": round(time.monotonic() - request_started, 6),
                        }
                    )
                if not compatible(root, written["record"].get("verification_identity")):
                    raise ValueError("verification environment changed before citation")
                result = cite_evidence(root, agent, args.ticket, evidence_line(written))
    except _EvidenceIncomplete as exc:
        return _emit(exc.payload)
    except (OSError, ValueError, TimeoutError) as exc:
        return _emit({"ok": False, "detail": str(exc)})
    record = written["record"]
    return _emit(
        {
            "ok": result.ok and record["verdict"] == "PASS",
            "verdict": record["verdict"],
            "ran": record["ran"],
            "red": len(record["red"]),
            "new_red": record["new_red"],
            "fixed": record["fixed"],
            "problems": record["problems"],
            "record": written["path"],
            "reused": reused,
            "shared": joined,
            "request_wall_s": round(time.monotonic() - request_started, 6),
            "checkpoint": result.code,
            "checkpoint_detail": result.message or None,
            # T-1505: a sandbox a process still held; a later run sweeps it.
            "sandboxes_leaked": written.get("sandboxes_leaked") or [],
        }
    )


def cite_evidence(root: Path, agent: str, ticket: str, line: str):
    """Replan only a stale canonical citation; never rerun its tested subject."""
    from . import operations

    for _attempt in range(3):
        result = operations.checkpoint(root, agent, "RUN", ticket, line)
        if result.code != "STALE_STATE":
            break
    return result
