"""Canonical, non-recursive test orchestration for ``saipen test``.

Every family runs against one disposable copy of the current working tree.
This keeps the public ``tt`` command read-only even when a validator or
scenario deliberately emits recovery/conformance evidence as part of its
test.  The family list is explicit: discovery can add tests inside a family,
but can never accidentally make the orchestrator discover and invoke itself.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import re
import signal
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import nullcontext, suppress
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class TestFamily:
    """One independently reported canonical test family."""

    name: str
    command: tuple[str, ...]
    timeout: int
    # None is conservative: all declared runtime tools. A repository-owned
    # hermetic fixture may explicitly declare that its probe uses Python only.
    environment_tools: tuple[str, ...] | None = None


def _python(*args: str) -> tuple[str, ...]:
    return (sys.executable, "-B", *args)


def _portable_floor() -> tuple[str, ...] | None:
    if os.name == "nt":
        shell = shutil.which("pwsh") or shutil.which("powershell")
        if shell:
            return (
                shell,
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                "tests/validate.ps1",
            )
        return None
    shell = shutil.which("bash")
    return (shell, "tests/validate.sh") if shell else None


def _families() -> tuple[TestFamily, ...]:
    portable = _portable_floor()
    families = [
        TestFamily(
            "unit",
            _python(
                "-m",
                "unittest",
                "discover",
                "-s",
                "tools",
                "-p",
                "test_*.py",
                "-v",
            ),
            # T-1344: measured 2254 s for 3475 tests on the operator host; the
            # old 600 s bound made every run of the family a TIMEOUT verdict.
            # T-1826: measured again at 6925 tests in single-process mode --
            # 6879.7 s clean and 7458.0 s under host load -- so 5400 s answered
            # TIMEOUT on a green suite. This bound is the recorded worst case
            # plus ~45% headroom; raise it from a new measurement, never from
            # how long a run is expected to take.
            10800,
        ),
        TestFamily(
            "consumer-unit",
            _python(
                "-m",
                "unittest",
                "discover",
                "-s",
                "tests",
                "-p",
                "test_*.py",
                "-v",
            ),
            600,
        ),
        TestFamily("validator", _python("tools/validate.py"), 600),
        TestFamily("audit-checks", _python("tools/audit_checks.py"), 900),
        TestFamily("scenarios", _python("tools/run_scenarios.py"), 1800),
        TestFamily("audit-floor", _python("tools/audit_floor.py"), 600),
        TestFamily("audit-parity", _python("tools/audit_parity.py"), 1200),
        TestFamily("audit-order", _python("tools/audit_order.py"), 300),
        TestFamily("audit-tags", _python("tools/audit_tags.py"), 300),
        TestFamily(
            "ruff",
            _python("-m", "ruff", "check", "tools/", "tests/"),
            300,
        ),
    ]
    if portable is not None:
        families.append(TestFamily("portable-floor", portable, 300))
    else:
        families.append(TestFamily("portable-floor", (), 0))
    return tuple(families)


def canonical_test_plan(_project_root: Path | str) -> list[dict]:
    """Return the stable family plan without running or writing anything."""
    return [
        {
            "name": family.name,
            "command": list(family.command),
            "timeout": family.timeout,
            "available": bool(family.command),
        }
        for family in _families()
    ]


#: Session-local metadata: editor/CI/sync bookkeeping that changes while the
#: tree is static and has no bearing on the declared test surface. Measured
#: 30.11.26: FreeFileSync is actively mirroring this folder, so its lock file
#: appeared and disappeared DURING verification, moving the fingerprint of
#: unchanged source and failing "tested a different tree". The lock is not
#: subject matter; excluding it keeps a lock-free tree's identity byte-exact.
_SESSION_LOCAL = frozenset(
    {
        ".workbuddy-ai",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".sync.ffs_lock",
        ".ffs_lock",
        "sync.ffs_lock",
        "sync.ffs_db",
    }
)

#: Top-level trees that are NOT the tested subject (T-1521). They are
#: reproducible build output, live runtime data, an interpreter image or
#: agent/CI scratch -- never source -- and this tuple is the ONE authority:
#: `_ignore_copy`'s callers (`core_unit.copy_tree_consistent` for the sandbox
#: copy and `core_unit.tree_fingerprint` for the attested identity) both read
#: it, because two lists would let a record attest bytes its own copy never
#: carried.
#:
#: Measured on the FastPrompter project before this rule: the subject was
#: 141 798 files / 4.99 GB, of which the source was 1 518 files / 81 MB,
#: `build/` 2.28 GB, and the live portable `data/` directory 45 367 files /
#: 1.11 GB. The product WRITES `data/` while it runs, so hashing it made a
#: focused record answer "tested a different tree" while all 53 tests in it
#: passed -- a false negative that no reviewer could distinguish from a real
#: one. A virtualenv is an interpreter image and is identified separately by
#: the verification identity; scratch and recovery archives are historical
#: copies of the same source.
#:
#: TOP LEVEL ONLY: a directory with one of these names deeper in the tree is
#: ordinary subject matter (a fixture named `data/` inside `tests/` is copied
#: and hashed exactly as before). `_RECOVERY_*` and `.release-fp-*` are
#: prefixes because each run mints a fresh name.
NON_SUBJECT_TOP_LEVEL = frozenset({
    "build", "dist", "data", ".venv", "venv", "env", "node_modules",
    ".claude", "_tmp_inspect",
    # T-2310: the project's own registered workspace root (AGENTS.md hygiene,
    # `_work/<class>/run-<id>/`). It is agent scratch, never source; leaving it
    # in the subject let every family log written under it move the attested
    # fingerprint after the copy, which is the false "tested a different tree"
    # the tuple exists to prevent.
    "_work",
})
NON_SUBJECT_TOP_LEVEL_PREFIXES = ("_RECOVERY_", ".release-fp-")


def non_subject_top_level(names) -> set[str]:
    """The names among `names` that are top-level non-subject trees.

    Applied ONLY to the top level of the subject by both callers; see
    `NON_SUBJECT_TOP_LEVEL` for why the list exists and what was measured.
    A name is excluded when it is declared outright or carries a
    run-generated prefix.
    """
    return {
        name
        for name in names
        if name in NON_SUBJECT_TOP_LEVEL
        or name.startswith(NON_SUBJECT_TOP_LEVEL_PREFIXES)
    }


#: T-2246: the project's own declaration of trees that are NOT tested subject.
#: Sibling of `sandbox_scope.json` and the same philosophy: a manifest, never an
#: inference. A MISSING file is the legacy state (no declaration, behaviour
#: unchanged); an unreadable or invalid one is a refusal, because a typo that
#: silently degraded one way or the other would hide the operator's intent.
SUBJECT_SCOPE_REL = "tools/subject_scope.json"
SUBJECT_SCOPE_SCHEMA = 1


class SubjectScopeError(ValueError):
    """A subject-scope declaration that cannot be trusted."""


@dataclass(frozen=True)
class SubjectScope:
    """Excluded trees declared by the project, resolved against its root.

    `root` is None when nothing is declared, and then `excludes` is always
    False: the legacy file set, byte for byte.
    """

    root: Path | None = None
    directory_names: frozenset[str] = frozenset()
    #: POSIX relative paths. An entry ending in `/` names exactly that
    #: directory; an entry without it is a literal prefix of the path (that is
    #: how `dist-` covers `dist-next`, `dist-incident-20261204`, ...).
    path_entries: tuple[str, ...] = ()
    sha256: str | None = None

    def excludes(self, path: Path) -> bool:
        if self.root is None:
            return False
        # A declaration is written on one platform and may be applied on
        # another: NTFS is case-insensitive and an operator types `\\`. Both
        # are folded here instead of letting a mis-cased or backslash entry
        # silently match nothing.
        fold = (lambda value: value.lower()) if os.name == "nt" else (lambda value: value)
        if fold(path.name) in {fold(name) for name in self.directory_names}:
            return True
        try:
            relative = fold(path.relative_to(self.root).as_posix())
        except ValueError:
            return False
        for entry in self.path_entries:
            folded = fold(entry)
            if folded.endswith("/"):
                # Directory entry: the directory itself AND everything under
                # it. The walkers prune at the directory, but a direct
                # excludes(file) probe must answer the same way (REC-005:
                # the Rust intermediates declaration names directories).
                if relative == folded[:-1] or relative.startswith(folded):
                    return True
            elif relative.startswith(folded):
                return True
        return False


def load_subject_scope(root: Path | str) -> SubjectScope:
    """Read `tools/subject_scope.json`. Refuses a declaration it cannot trust."""
    base = Path(root)
    path = base / SUBJECT_SCOPE_REL
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return SubjectScope(root=None)
    except OSError as exc:
        raise SubjectScopeError(f"{SUBJECT_SCOPE_REL} is unreadable: {exc}") from exc
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise SubjectScopeError(f"{SUBJECT_SCOPE_REL} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise SubjectScopeError(f"{SUBJECT_SCOPE_REL} must be a JSON object")
    unknown = set(data) - {"schema", "excludeDirectoryNames", "excludePaths", "reason"}
    if unknown:
        raise SubjectScopeError(f"{SUBJECT_SCOPE_REL} has unknown keys: {sorted(unknown)}")
    if data.get("schema") != SUBJECT_SCOPE_SCHEMA:
        raise SubjectScopeError(
            f"{SUBJECT_SCOPE_REL} schema must be {SUBJECT_SCOPE_SCHEMA}, got {data.get('schema')!r}"
        )
    names = data.get("excludeDirectoryNames", [])
    entries = data.get("excludePaths", [])
    for label, values in (("excludeDirectoryNames", names), ("excludePaths", entries)):
        if not isinstance(values, list) or any(not isinstance(item, str) or not item.strip() for item in values):
            raise SubjectScopeError(f"{SUBJECT_SCOPE_REL}.{label} must be a list of non-empty strings")
    # A Windows operator writes `zcode\\dist`; the comparison is POSIX. The
    # entry is normalised rather than refused, and the normalised form is what
    # gets stored, so a declaration means the same thing on both platforms.
    entries = [entry.replace("\\", "/") for entry in entries]
    for entry in entries:
        parts = entry.rstrip("/").split("/")
        if entry.startswith("/") or ".." in parts or "" in parts:
            raise SubjectScopeError(
                f"{SUBJECT_SCOPE_REL}.excludePaths entry {entry!r} must be a relative path inside the project"
            )
    for name in names:
        if "/" in name or name in {".", ".."}:
            raise SubjectScopeError(
                f"{SUBJECT_SCOPE_REL}.excludeDirectoryNames entry {name!r} must be one directory name"
            )
    return SubjectScope(
        root=base,
        directory_names=frozenset(names),
        path_entries=tuple(entries),
        sha256=hashlib.sha256(raw).hexdigest(),
    )


def _is_reparse_directory(path: Path) -> bool:
    """A junction/mount point: a directory that points at another tree.

    It is never descended. A junction can make an innocuous subject reach an
    entire volume, and a digest that walks through it attests bytes the copy
    (which keeps the link) never carried.
    """
    if os.name != "nt":
        return False
    try:
        attributes = getattr(os.lstat(path), "st_file_attributes", 0)
    except OSError:
        return False
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(attributes & reparse)


def _ignore_copy(_directory: str, names: list[str], *, scope: SubjectScope | None = None) -> set[str]:
    ignored = {name for name in names if name == "__pycache__" or name.endswith(".pyc")}
    if _directory:
        here = Path(_directory)
        ignored |= {name for name in names if _is_reparse_directory(here / name)}
    if scope is not None and scope.root is not None:
        here = Path(_directory) if _directory else scope.root
        ignored |= {name for name in names if scope.excludes(here / name)}
    # These are editor/session-local and have no bearing on the declared test
    # surface. Everything else, including .git and canonical .saipen state, is
    # copied so the sandbox sees the same current working-tree generation.
    # Lint caches too (T-1483): REVIEW runs ruff after VERIFY's family run,
    # and a cache inside the tested subject made that run cite nothing.
    ignored.update(name for name in names if name in _SESSION_LOCAL)
    if os.name == "nt":
        reserved = {"CON", "PRN", "AUX", "NUL"}
        reserved.update(f"COM{index}" for index in range(1, 10))
        reserved.update(f"LPT{index}" for index in range(1, 10))
        ignored.update(
            name
            for name in names
            if name.rstrip(" .").split(".", 1)[0].upper() in reserved
        )
    return ignored


def _tail(text: str, limit: int = 8000) -> str:
    return text if len(text) <= limit else text[-limit:]


_FAILURE_HEADER = re.compile(r"^(?:FAIL|ERROR): ([A-Za-z0-9_]+)")

def _read_failure_roster_from_path(path: Path, limit: int = 400) -> list[str]:
    """Every failing test id in a child run, scanned but never retained whole.

    ``_read_tail_from_path`` bounds what the REPORT carries, which is right for
    a verdict and wrong for a diagnosis: a run that fails 21 tests prints its
    headers long before the tail, and a truncated log leaves CI showing a count
    with no names. This walks the spooled file line by line and keeps only the
    de-duplicated ids, so the roster survives any truncation of the log.

    ``unittest`` writes its ``FAIL:``/``ERROR:`` headers -- and the whole
    failure report -- to STDERR, not stdout, so the caller scans both spools.
    """
    roster: list[str] = []
    seen: set[str] = set()
    try:
        with open(path, "rb") as handle:
            for raw in handle:
                line = raw.decode("utf-8", errors="replace").strip()
                if not line.startswith(("FAIL:", "ERROR:")):
                    continue
                match = _FAILURE_HEADER.match(line)
                if match is None:
                    continue
                name = match.group(1)
                if name in seen:
                    continue
                seen.add(name)
                roster.append(name)
                if len(roster) >= limit:
                    break
    except OSError:
        return roster
    return roster


_BLOCK_END = re.compile(r"^-{20,}$")
_RULE = re.compile(r"^[-=~]{20,}$")

def _read_failure_causes_from_path(path: Path, limit: int = 400) -> dict[str, str]:
    """The one line each failure ends on, keyed by test id.

    A name alone is a count, not a diagnosis: twenty-one names and no cause
    is the same dead end as a bare total. unittest prints each failure report
    between a header and a closing rule, and the last non-blank line of that
    block is the exception -- the `AssertionError` or `RuntimeError` that says
    what actually broke. That line is short, so every cause fits where the
    tracebacks cannot.
    """
    causes: dict[str, str] = {}
    name = ""
    candidate = ""
    try:
        with open(path, "rb") as handle:
            for raw in handle:
                line = raw.decode("utf-8", errors="replace").rstrip()
                header = _FAILURE_HEADER.match(line)
                if header is not None:
                    if name and candidate and name not in causes:
                        causes[name] = candidate
                    name, candidate = header.group(1), ""
                    continue
                if name and _BLOCK_END.match(line.strip()) and line.strip():
                    # unittest underlines the header with a rule of its own
                    # before the body starts; only a rule that CLOSES a body
                    # we have seen ends the block.
                    if candidate:
                        if name not in causes and len(causes) < limit:
                            causes[name] = candidate
                        name, candidate = "", ""
                    continue
                if name and line.strip() and not _RULE.match(line.strip()):
                    candidate = line.strip()
    except OSError:
        pass
    if name and candidate and name not in causes and len(causes) < limit:
        causes[name] = candidate
    return causes


def _read_tail_from_path(path: Path, limit: int = 8000) -> str:
    """Read the bounded suffix of a temp-file child output without retaining
    the full file in memory."""
    try:
        size = path.stat().st_size
    except OSError:
        return ""
    with open(path, "rb") as handle:
        handle.seek(max(0, size - (limit * 4 + 4)))
        data = handle.read()
    return _tail(data.decode("utf-8", errors="replace"), limit)


def _install_quiet_child_site(spool_dir: Path, env: dict[str, str]) -> None:
    """Prevent Windows subprocesses launched by tests from opening windows.

    Family stdout and stderr already go to spool files. This temporary
    ``sitecustomize`` carries the no-window policy into Python test children,
    whose own subprocess calls could otherwise create fresh console windows.
    """
    if os.name != "nt":
        return
    hook = spool_dir / "sitecustomize.py"
    hook.write_text(
        "import os\n"
        "import subprocess\n"
        "\n"
        "if os.name == 'nt' and os.environ.get('SAIPEN_CANONICAL_TEST_CHILD') == '1':\n"
        "    try:\n"
        "        import tempfile, pathlib, sys\n"
        "        for _var in ('TEMP', 'TMP'):\n"
        "            if os.environ.get(_var):\n"
        "                os.environ[_var] = str(pathlib.Path(os.environ[_var]).resolve())\n"
        "        tempfile.tempdir = str(pathlib.Path(tempfile.gettempdir()).resolve())\n"
        "        _py_dir = str(pathlib.Path(sys.executable).parent)\n"
        "        if _py_dir and _py_dir not in os.environ.get('PATH', ''):\n"
        "            os.environ['PATH'] = _py_dir + os.pathsep + os.environ.get('PATH', '')\n"
        "    except Exception:\n"
        "        pass\n"
        "    _original_init = subprocess.Popen.__init__\n"
        "    def _quiet_init(self, *args, **kwargs):\n"
        "        flags = int(kwargs.get('creationflags', 0))\n"
        "        flags &= ~getattr(subprocess, 'CREATE_NEW_CONSOLE', 0)\n"
        "        kwargs['creationflags'] = flags | getattr(subprocess, 'CREATE_NO_WINDOW', 0)\n"
        "        startup = kwargs.get('startupinfo') or subprocess.STARTUPINFO()\n"
        "        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW\n"
        "        startup.wShowWindow = subprocess.SW_HIDE\n"
        "        kwargs['startupinfo'] = startup\n"
        "        return _original_init(self, *args, **kwargs)\n"
        "    subprocess.Popen.__init__ = _quiet_init\n",
        encoding="utf-8",
    )
    inherited = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(spool_dir), inherited) if part
    )


KILL_TREE_TIMEOUT_S = 15.0


def _terminate_process_tree(process: subprocess.Popen) -> None:
    """Terminate the owned family process and all descendants."""
    if os.name == "nt":
        with suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                capture_output=True,
                timeout=KILL_TREE_TIMEOUT_S,
                check=False,
            )
        with suppress(OSError):
            process.kill()
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except (ProcessLookupError, OSError):
        with suppress(ProcessLookupError, OSError):
            process.terminate()
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        with suppress(ProcessLookupError, OSError):
            os.killpg(process.pid, signal.SIGKILL)
        with suppress(ProcessLookupError, OSError):
            process.kill()


def _note_live_reader(owner: Path, pid: int) -> bool:
    """Add the running family's own pid to the caller's sandbox stamp.

    The tree is read by THIS child, not by the process that created the
    sandbox, so a stamp that names only the creator cannot tell a sweep that
    the tree is in use. Best effort: a stamp that cannot be read or written
    leaves the caller with what it had.
    """
    try:
        data = json.loads(Path(owner).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    data["reader"] = int(pid)
    data["spawn_phase"] = "STARTED"
    from .inflight import _process_created

    data["reader_created"] = _process_created(pid)
    try:
        from .paths import safe_atomic_write_bytes

        safe_atomic_write_bytes(owner, json.dumps(data).encode("utf-8"),
                                kind="verification reader", ownership_root=owner.parent)
    except (OSError, ValueError):
        return False
    return True


def _note_spawn_start(owner: Path | None):
    if owner is None:
        return
    try:
        data = json.loads(owner.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return
        data["spawn_phase"] = "STARTING"
        data["spawn_guard"] = "windows-job-v1" if os.name == "nt" else "posix-pipe-v1"
        from .paths import safe_atomic_write_bytes

        safe_atomic_write_bytes(owner, json.dumps(data).encode("utf-8"),
                                kind="verification reader", ownership_root=owner.parent)
    except (OSError, ValueError):
        return


VERIFIER_DIAGNOSTIC_ENV = frozenset(
    {
        "CODEX_TOOL_CALL_ID",
        "PROMPT",
        # T-1865: Antigravity stamps every tool call with a step index here, so
        # the same unchanged tree produced a different identity per call and
        # every focused record was refused at SHIP as "missing or incompatible
        # verification environment identity". Same class as T-1834's carriers:
        # it names the CALL, not the subject under verification.
        "ANTIGRAVITY_SOURCE_METADATA",
    }
)

#: T-1856: names a SHELL keeps for its own bookkeeping, never for the child's
#: behaviour. Bash maintains `_` as the last argument of the previous command,
#: so it names the interpreter spelling that happened to launch this process --
#: `.../python` through a plain `python`, `.../python.EXE` through the `saipen`
#: shim, which execs `python.EXE`. Inherited into the canonical child it made
#: `verification_cache.capture` hash the INVOCATION, so one unchanged tree
#: produced two environment identities and evidence executed by one spelling
#: was refused as "missing or incompatible verification environment identity"
#: by the other (measured 2026-10-22 on T-1815: the two captures differed on
#: `_` alone and their digests matched once it was removed). Same class as
#: T-1834's per-tool-call carriers: identity follows the subject, not the shell.
SHELL_BOOKKEEPING_ENV = frozenset({"_"})

#: T-1865: names that describe HOW the engine was invoked, not what it is
#: verifying. Unlike `SHELL_BOOKKEEPING_ENV` these stay in the child -- a
#: grandchild may legitimately consult `$SHELL` -- but they must never decide
#: verification identity, because a canonical family is spawned with an
#: explicit argv and never through `$SHELL`, so the value cannot change a byte
#: of what the family observes.
#:
#: Measured 2026-10-23 on T-1862: the `saipen` shim is a `#!/bin/sh` script
#: that execs `python.EXE`, so the shell it runs under exports
#: `SHELL=C:\Program Files\Git\usr\bin\bash.exe`, while the same command typed
#: directly exports `SHELL=C:\Program Files\Git\bin\bash.exe` (the MSYS stub in
#: `bin/`, distinct bytes from the real shell in `usr/bin/`). `capture` hashed
#: the whole environment, so `saipen transition SHIP T-1862` refused the very
#: focused record its own engine had just written, while
#: `python tools/saipen.py transition SHIP T-1862` accepted it on identical
#: bytes. A verification gate that depends on which launcher asked is a gate
#: on the wrong subject.
# T-1865's narrow launcher list stays EXACTLY SHELL (pinned by
# test_t1865_launcher_identity.NarrowListTests): a grandchild may consult
# $SHELL, so the name stays in the child but not in the digest.
LAUNCHER_ONLY_ENV = frozenset({"SHELL"})

#: T-2165: per-invocation launcher and shell BOOKKEEPING values describe HOW
#: this process was started, never what the family verifies. They change on
#: every agent turn even on an unchanged host, so a PASS from one turn could
#: not be cited by the next. Separate from LAUNCHER_ONLY_ENV to preserve that
#: contract: these names are absent from the digest, not from the child.
IDENTITY_PER_INVOCATION_ENV = frozenset({
    "CODEBUFF_LAUNCHER_PID",
    "SHLVL",
    "OLDPWD",
    "_",
})

#: T-2165 residual (2026-12-01, Vibe host): the harness injects per-CALL
#: tracing carriers and a per-SESSION UUID into every child process. They
#: describe HOW the process was started, never what the family verifies --
#: with them inside the digest a PASS from one turn could not be cited by a
#: later turn on the same unchanged host (measured: identical trees refused
#: only on ``environment_sha256`` while every other identity leaf matched).
#: The prefix rule covers the harness's per-call tracing namespace as a
#: whole; a name that genuinely defines the environment never starts with it.
HOST_CALL_INSTRUMENTATION_PREFIXES = ("SUBPROCESS_",)
HOST_SESSION_INSTRUMENTATION_ENV = frozenset({"VIBE_SESSION"})

#: RE-1 (HUNT-060 / TEST-54, 2026-12-09): the host APPLICATION's own state is
#: not the subject under verification. The ZAICODE desktop rewrites these
#: carriers whenever it is rebuilt or restarted, so a PASS written minutes
#: earlier at an unchanged tree was refused while every other identity leaf
#: matched. The canonical family is spawned with an explicit argv and consults
#: none of them. Same contract as the T-2165 carriers: identity follows the
#: tree, not the application that launched the agent. They are also kept out
#: of the canonical child (T-2174's invariant): a carrier that cannot change
#: the verdict must not be able to change the observed run either.
HOST_APPLICATION_STATE_ENV = frozenset({
    "ZAICODE_PARITY_STATUS",
    "ZAICODE_PARITY_DETAILS",
    "ZCODE_PROCESS_LABEL",
    "ZCODE_CUA_PERMISSION_BROKER_UNAVAILABLE",
    "ZCODE_ZAICODE_IDENTITY",
    "ZCODE_ZAICODE_MODE",
})

#: Namespaces installed by unrelated desktop applications (Total Commander,
#: Everything, Red Giant tools, V-Ray) that leak into every child they spawn.
#: They name the launching application's installation, never the tree under
#: verification; no project module reads them.
HOST_APPLICATION_RESIDUE_PREFIXES = ("COMMANDER_", "EFC_", "RG_", "VRAY_")

#: The launch SHAPE names a shell reads for its own command resolution. Like
#: T-1865's `SHELL` they stay in the child -- a grandchild may resolve through
#: them -- but they never decide identity: the canonical family is spawned
#: with an explicit argv, and `PATHEXT` / `PSMODULEPATH` drift between
#: indistinguishable launches of the same engine (measured HUNT-060).
LAUNCHER_SHAPE_ENV = frozenset({"PATHEXT", "PSMODULEPATH"})


def family_environment(family: TestFamily) -> dict:
    """The inherited child environment; evidence identity uses this same owner."""
    from .paths import unbound_environment

    env = unbound_environment(os.environ.copy(), SAIPEN_AGENT=None)
    for key in ("SAIMAIL_WORKSPACE", "ZAICODE_HOME", "CLAUDE_CONFIG_DIR", "PYTHONPATH",
                *VERIFIER_DIAGNOSTIC_ENV, *SHELL_BOOKKEEPING_ENV,
                *IDENTITY_PER_INVOCATION_ENV, *HOST_APPLICATION_STATE_ENV):
        env.pop(key, None)
    for key in [name for name in env if name.startswith(HOST_APPLICATION_RESIDUE_PREFIXES)]:
        env.pop(key, None)
    py_dirs = [str(Path(sys.executable).parent)]
    if family.command:
        py_dirs.append(str(Path(family.command[0]).parent))
    for directory in py_dirs:
        if directory and directory not in env.get("PATH", ""):
            env["PATH"] = f"{directory}{os.pathsep}{env.get('PATH', '')}"
    if getattr(family, "name", None) == "identity":
        # Per-invocation runtime-pinning carriers bind child execution after
        # identity capture and are attested separately in `runtime_pinning`;
        # stripping them from the synthetic `identity` environment ensures
        # capture() before and inside `pinning_context()` produce one identity.
        for pin_key in (
            "SAIPEN_PINNED_RUNTIME_ROOT",
            "SAIPEN_PINNED_GENERATION",
            "SAIPEN_PINNED_LAUNCHER_DIR",
        ):
            env.pop(pin_key, None)
    else:
        pinned_bin = str(os.environ.get("SAIPEN_PINNED_LAUNCHER_DIR") or "").strip()
        if pinned_bin and Path(pinned_bin).is_dir():
            env["PATH"] = f"{pinned_bin}{os.pathsep}{env.get('PATH', '')}"
    if os.name == "nt":
        for key in ("TEMP", "TMP"):
            if env.get(key):
                with suppress(OSError):
                    env[key] = str(Path(env[key]).resolve())
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["SAIPEN_CANONICAL_TEST_CHILD"] = "1"
    return env


def identity_environment(env: dict) -> dict:
    """The part of a child environment that can change what a family verifies.

    `LAUNCHER_ONLY_ENV` names stay in the child -- a grandchild may consult
    them -- but are removed here, because the canonical family is spawned with
    an explicit argv and never through `$SHELL`. Keeping them out of the digest
    is what makes two launch paths of the same engine agree about the same tree
    (T-1865); every other name still decides compatibility, so a real
    environment change keeps invalidating evidence (T-1856's red control).
    The harness-instrumentation exclusions above follow the same contract:
    per-call tracing and the session UUID never reach the digest either.
    `HOST_APPLICATION_STATE_ENV` and `HOST_APPLICATION_RESIDUE_PREFIXES`
    (RE-1) remove the launching application's own state: a desktop rebuild or
    restart must not change what the tree verifies. `LAUNCHER_SHAPE_ENV`
    (RE-1) removes the two names a shell uses to resolve commands; like
    `SHELL` they stay in the child and never reach this digest.
    """
    excluded = (
        LAUNCHER_ONLY_ENV
        | IDENTITY_PER_INVOCATION_ENV
        | LAUNCHER_SHAPE_ENV
        | HOST_APPLICATION_STATE_ENV
    )
    return {
        key: value
        for key, value in env.items()
        if key not in excluded
        and key not in HOST_SESSION_INSTRUMENTATION_ENV
        and not key.startswith(HOST_CALL_INSTRUMENTATION_PREFIXES)
        and not key.startswith(HOST_APPLICATION_RESIDUE_PREFIXES)
    }


def _run_family(
    root: Path,
    family: TestFamily,
    *,
    spool: Path | None = None,
    owner: Path | None = None,
) -> dict:
    """Run one family; its report keeps only the bounded output tails.

    ``spool`` names a caller-owned directory that receives the COMPLETE
    ``stdout``/``stderr`` files, for a caller that must parse the whole run
    (the core-unit evidence reads every failure header, not the tail).
    ``owner`` names a sandbox stamp to mark with this family's pid while it
    runs, so a concurrent sweep can see the tree is still being read.
    """
    started = time.monotonic()
    if not family.command:
        return {
            "name": family.name,
            "status": "NOT_AVAILABLE",
            "exit_code": None,
            "detail": "required platform shell is unavailable",
        }
    # T-1442: a family run is evidence about the tree, never about the session
    # that launched it. The operator's project binding, host session and seat
    # (the engine's one carrier list, plus SAIPEN_AGENT) are not inherited, so
    # a module that forgot `isolate_host_session` cannot bind the live project
    # or read as that session's claim, and the verdict does not follow whoever
    # holds the seat.
    env = family_environment(family)
    creation = {"start_new_session": True} if os.name != "nt" else {
        "creationflags": (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        ),
    }
    if os.name == "nt":
        hidden_startup = subprocess.STARTUPINFO()
        hidden_startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        hidden_startup.wShowWindow = subprocess.SW_HIDE
        creation["startupinfo"] = hidden_startup
    from .process_tree import ProcessTree

    def bind_reader(process):
        if owner is not None and not _note_live_reader(Path(owner), process.pid):
            raise OSError("verification reader ownership could not be recorded")

    spool_context = (
        nullcontext(str(spool))
        if spool is not None
        else tempfile.TemporaryDirectory(prefix="saipen-family-")
    )
    with spool_context as spool_name, ProcessTree() as tree:
        spool_dir = Path(spool_name)
        stdout_path = spool_dir / "stdout"
        stderr_path = spool_dir / "stderr"
        process: subprocess.Popen | None = None
        timed_out = False
        try:
            try:
                _install_quiet_child_site(spool_dir, env)
                with open(stdout_path, "wb") as out, open(stderr_path, "wb") as err:
                    launch_started = time.monotonic()
                    _note_spawn_start(owner)
                    process = tree.start(
                        family.command,
                        cwd=root,
                        env=env,
                        # T-1624: a family is handed NO stdin. It used to
                        # inherit its launcher's, and so did every descendant:
                        # one real host child that reads stdin (a blocking read
                        # on a pipe nobody writes or closes) then held that
                        # shared handle, and on Windows every later child that
                        # inherited it hung in its own startup until the reader
                        # died. Measured: an orphaned `opencode run` froze the
                        # family for its whole 5400 s budget, and killing that
                        # one process released the stuck children at once.
                        stdin=subprocess.DEVNULL,
                        stdout=out,
                        stderr=err,
                        **creation,
                        on_started=bind_reader,
                    )
                    process_create_s = time.monotonic() - launch_started
            except OSError as exc:
                return {
                    "name": family.name,
                    "status": "FAIL",
                    "exit_code": None,
                    "stdout": "",
                    "stderr": f"test family launch failed: {exc}",
                }
            try:
                process.wait(timeout=family.timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                tree.terminate()
                process.wait(timeout=10)
            if timed_out and process.stdout is not None:
                with suppress(OSError):
                    process.stdout.close()
            if timed_out and process.stderr is not None:
                with suppress(OSError):
                    process.stderr.close()
            stdout_text = _read_tail_from_path(stdout_path)
            stderr_text = _read_tail_from_path(stderr_path)
            # unittest reports on stderr; a family whose command writes its own
            # verdict to stdout still gets named. stderr first, so the order is
            # the order a reader expects.
            seen_names: set[str] = set()
            roster = []
            causes: dict[str, str] = {}
            for spool in (stderr_path, stdout_path):
                for name in _read_failure_roster_from_path(spool):
                    if name in seen_names:
                        continue
                    seen_names.add(name)
                    roster.append(name)
                for name, cause in _read_failure_causes_from_path(spool).items():
                    causes.setdefault(name, cause)
            report = {
                "name": family.name,
                "status": (
                    "TIMEOUT"
                    if timed_out
                    else ("PASS" if process.returncode == 0 else "FAIL")
                ),
                "exit_code": None if timed_out else process.returncode,
                "duration_s": round(time.monotonic() - started, 6),
                "process_create_s": round(process_create_s, 6),
                # T-2243: the PRE-cleanup observation (the historical T-1633
                # name). It is renamed after the tree closes and the post-
                # cleanup truth replaces `processes_leaked`.
                "processes_leaked": [pid for pid in tree.pids() if pid != process.pid],
                "failures": roster,
                "causes": causes,
                "stdout": stdout_text,
                "stderr": stderr_text,
            }
        finally:
            # W2-003: every abnormal exit from this frame (KeyboardInterrupt,
            # SystemExit, BaseException) must still terminate the owned
            # process tree. The TimeoutExpired branch owns the timeout path;
            # this finally owns the rest. Reaping is idempotent.
            if (
                process is not None
                and process.poll() is None
            ):
                tree.terminate()
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=5)

    # T-2243: `ProcessTree.close()` has now terminated the owned group and
    # re-observed every pid it saw. The report carries BOTH facts under names
    # that cannot be confused: what was observed before cleanup, and what
    # actually SURVIVED it (normally nothing). A sandbox leak count must never
    # imply zero process leaks without this second measurement.
    report["processes_observed_at_close"] = report.pop("processes_leaked")
    report["processes_leaked"] = list(tree.survivors)
    report["process_cleanup_measured"] = bool(getattr(tree, "cleanup_measured", False))
    report["process_cleanup_clean"] = bool(getattr(tree, "cleanup_clean", False))
    report["process_cleanup_verified"] = report["process_cleanup_clean"]
    return report


def _unit_family_report(source: Path, *, jobs: int) -> dict:
    """The existing full engine, with CI's strict zero-red acceptance.

    Running this interface never cites or creates lifecycle evidence. The
    inherited-red allowance belongs to the separate evidence interface.
    """
    from . import core_unit

    try:
        run = core_unit.run_family(source, jobs=jobs)
        problems = core_unit.judge(run, [])["problems"]
        if issue := core_unit.full_scope_problem(run):
            problems.append(issue)
        if run.get("status") != "PASS" or run.get("exit_code") != 0:
            problems.append(
                f"full unit execution ended {run.get('status')} (exit {run.get('exit_code')})"
            )
        if run.get("sandboxes_leaked"):
            problems.append(f"sandboxes_leaked: {run['sandboxes_leaked']}")
        # T-2243: `processes_observed_at_close` is the historical pre-close
        # observation; `processes_leaked` is now the MEASURED post-cleanup
        # survivor list (normally empty) and `process_cleanup_clean` is its
        # verdict. The observation is diagnostic, never a leak count.
        failures = sorted(run.get("red") or [])
        causes = {}
        for name, section in (run.get("sections") or {}).items():
            lines = [line.strip() for line in section.splitlines()
                     if line.strip() and not _RULE.match(line.strip())]
            if len(lines) > 1:
                causes[name] = lines[-1]
        status = "TIMEOUT" if run.get("status") == "TIMEOUT" else "FAIL" if problems else "PASS"
        detail = _tail("\n".join([*problems, run.get("stderr") or ""])) if problems else None
        return {**run, "name": "unit", "status": status, "detail": detail,
                "failures": failures, "causes": causes}
    except (OSError, RuntimeError, ValueError, LookupError) as exc:
        return {"name": "unit", "status": "FAIL", "detail": f"{type(exc).__name__}: {exc}"}


def _run_declared_family(source: Path, family: TestFamily, *, jobs: int) -> dict:
    if family.name == "unit":
        return _unit_family_report(source, jobs=jobs)
    return _run_family(source, family)


def run_canonical_suite(project_root: Path | str, *, jobs: int = 1) -> dict:
    """Run every declared family in a disposable working-tree copy."""
    if type(jobs) is not int or jobs < 1:
        raise ValueError("jobs must be a positive integer")
    source = Path(project_root).resolve()
    if not source.is_dir():
        return {
            "ok": False,
            "families": [
                {
                    "name": "bootstrap",
                    "status": "FAIL",
                    "detail": f"project root does not exist: {source}",
                }
            ],
        }
    from .publication_lease import verification_lease

    # T-2243: a CI/canonical suite reads the same installed surfaces as an
    # evidence run, so it holds the same lease. A moved generation is typed,
    # never reported as a product failure.
    with verification_lease(source, command="canonical suite") as lease:
        with lease.pinning_context():
            with tempfile.TemporaryDirectory(prefix="saipen-test-") as tmp:
                sandbox = Path(tmp) / "project"
                # T-2246: the canonical suite reads the same subject the record
                # attests, so the copy uses the project's declared scope too.
                declared = load_subject_scope(source)

                def ignore_declared(directory, names, _scope=declared):
                    return _ignore_copy(directory, names, scope=_scope)

                shutil.copytree(source, sandbox, symlinks=True, ignore=ignore_declared)
                reports = [_run_declared_family(sandbox, family, jobs=jobs) for family in _families()]
            invalidation = lease.effective_invalidation()
        pinning_info = lease.pinning_evidence()
    report = {
        "ok": all(item["status"] == "PASS" for item in reports),
        "families": reports,
        "runtime_pinning": pinning_info,
    }
    if invalidation is not None:
        report["ok"] = False
        report["code"] = "INFRA_INVALIDATED"
        report["infrastructure"] = invalidation
    return report


def main(argv: list[str] | None = None) -> int:
    """CI entry point; ``--family`` uses the same explicit family registry."""
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--project-root", default=".")
    parser.add_argument("--family")
    parser.add_argument("--jobs", type=int, default=1,
                        help="unit-family workers; default 1, other families remain sequential")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.jobs < 1:
        parser.error("--jobs must be a positive integer")
    source = Path(args.project_root).resolve()
    selected = [family for family in _families() if family.name == args.family]
    if args.family and not selected:
        report = {
            "ok": False,
            "families": [
                {
                    "name": args.family,
                    "status": "FAIL",
                    "detail": "unknown family",
                }
            ],
        }
    elif args.family == "unit":
        from .publication_lease import verification_lease

        with verification_lease(source, command="canonical suite") as lease:
            with lease.pinning_context():
                reports = [_run_declared_family(source, family, jobs=args.jobs) for family in selected]
                invalidation = lease.effective_invalidation()
            pinning_info = lease.pinning_evidence()
        report = {
            "ok": all(item["status"] == "PASS" for item in reports),
            "families": reports,
            "runtime_pinning": pinning_info,
        }
        if invalidation is not None:
            report["ok"] = False
            report["code"] = "INFRA_INVALIDATED"
            report["infrastructure"] = invalidation
    elif args.family:
        with tempfile.TemporaryDirectory(prefix="saipen-test-") as tmp:
            sandbox = Path(tmp) / "project"
            declared = load_subject_scope(source)

            def ignore_declared_family(directory, names, _scope=declared):
                return _ignore_copy(directory, names, scope=_scope)

            shutil.copytree(source, sandbox, symlinks=True, ignore=ignore_declared_family)
            reports = [_run_family(sandbox, family) for family in selected]
        report = {
            "ok": all(item["status"] == "PASS" for item in reports),
            "families": reports,
        }
    else:
        report = run_canonical_suite(source, jobs=args.jobs)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        for item in report["families"]:
            print(f"{item['name']}: {item['status']}")
            if item["status"] != "PASS":
                detail = item.get("detail") or item.get("stderr") or item.get("stdout")
                if detail:
                    print(detail)
                # The roster goes LAST so it survives a truncated CI log, and it
                # names every failing test rather than the four the log tail
                # happened to keep -- each with the one line that says why.
                causes = item.get("causes") or {}
                roster = item.get("failures") or []
                if roster:
                    print(f"failing tests ({len(roster)}):")
                    for name in roster:
                        cause = causes.get(name)
                        print(f"  FAIL {name}" + (f"\n       {cause}" if cause else ""))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
