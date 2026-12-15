"""Canonical Install Identity & Divergence Doctor (SRC-258 / T-1798).

Eliminates divergence and ambiguous execution across multiple SAIPEN installs
(such as installed skills ~/.agents/skills/saipen vs source repositories).
Implements:
- Cryptographic install content fingerprinting (install_fingerprint) invariant across
  source repo layout (saipen/*.md) and flat installed skill layout (*.md).
- Precise divergence classification (MATCH, COPIES_IDENTICAL, DIVERGENT).
- Blocking mutating operations when running under an install that diverges from STATE.saipen_home.
- Non-destructive auto-convergence onto the proven running runtime.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

STATUS_MATCH = "MATCH"
STATUS_COPIES_IDENTICAL = "COPIES_IDENTICAL"
STATUS_DIVERGENT = "DIVERGENT"
STATUS_PERSISTED_HOME_UNREADABLE = "PERSISTED_HOME_UNREADABLE"
STATUS_PROTOCOL_ONLY = "PROTOCOL_ONLY"


def normalize_install_frames(root_path: Path | str) -> list[tuple[str, bytes]]:
    """Collect canonical framed records for an install, normalized across layouts.

    Supports:
    1. Repository clone layout (protocol docs under root/saipen/)
    2. Flat installed skill layout (protocol docs directly under root/)

    Ignores host-local metadata dotfiles (.saipen_runtime.json, .saipen_install.json),
    temporary files, and cache directories.
    """
    root = Path(root_path)
    try:
        if not root.exists() or not root.is_dir():
            return []
    except OSError:
        return []

    frames: list[tuple[str, bytes]] = []

    # 1. VERSION
    try:
        vp = root / "VERSION"
        if vp.is_file():
            frames.append(("VERSION", vp.read_bytes()))
    except OSError:
        return []

    # 2. Protocol documents & schemas (*.md, *.json, phases/*.md)
    try:
        has_saipen_dir = (root / "saipen").is_dir()
    except OSError:
        return []
    proto_root = root / "saipen" if has_saipen_dir else root

    for pattern in ("*.md", "*.json", "phases/*.md"):
        try:
            candidates = sorted(proto_root.glob(pattern))
        except OSError:
            return []
        for p in candidates:
            try:
                if not p.is_file() or p.name.startswith("."):
                    continue
                # Normalize to canonical 'saipen/<rel>' relative identifier
                rel = "saipen/" + p.relative_to(proto_root).as_posix()
                frames.append((rel, p.read_bytes()))
            except OSError:
                return []

    # 3. Engine tools (**/*.py)
    try:
        tools_root = root / "tools"
        if tools_root.is_dir():
            for p in sorted(tools_root.glob("**/*.py")):
                try:
                    if not p.is_file() or p.name.startswith(".") or "__pycache__" in p.parts:
                        continue
                    rel = p.relative_to(root).as_posix()
                    frames.append((rel, p.read_bytes()))
                except OSError:
                    return []
    except OSError:
        return []

    frames.sort(key=lambda x: x[0])
    return frames


def _fingerprint_frames(frames: list[tuple[str, bytes]]) -> str:
    if not frames:
        return "missing-v1"
    digest = hashlib.sha256()
    for rel, blob in frames:
        digest.update(rel.encode("utf-8") + b"\0" + str(len(blob)).encode("ascii") + b"\0" + blob)
    return "install-v1:" + digest.hexdigest()


def install_fingerprint(home: Path | str | None = None) -> str:
    """Generate cryptographic content fingerprint for an install.

    Returns 'install-v1:<sha256>' or 'missing-v1' if unreadable.
    """
    if home is None:
        from .state import running_home

        root = running_home()
    else:
        root = Path(home)

    frames = normalize_install_frames(root)
    return _fingerprint_frames(frames)


def diagnose_install_mismatch(
    persisted_home: object,
    running_home_path: Path | str | None = None,
) -> dict[str, Any]:
    """Classify install divergence between persisted STATE.saipen_home and running engine."""
    from .state import is_absolute_home, running_home

    running = (
        Path(running_home_path).resolve()
        if running_home_path is not None
        else running_home().resolve()
    )
    running_frames = normalize_install_frames(running)
    running_fp = _fingerprint_frames(running_frames)

    if persisted_home is None or not str(persisted_home).strip():
        return {
            "status": STATUS_MATCH,
            "running_home": str(running),
            "persisted_home": None,
            "running_fingerprint": running_fp,
            "persisted_fingerprint": None,
            "is_blocking": False,
            "detail": None,
        }

    raw_text = str(persisted_home).strip()
    if not is_absolute_home(raw_text):
        return {
            "status": STATUS_MATCH,
            "running_home": str(running),
            "persisted_home": raw_text,
            "running_fingerprint": running_fp,
            "persisted_fingerprint": None,
            "is_blocking": False,
            "detail": None,
        }

    try:
        named = Path(raw_text).expanduser().resolve()
    except OSError:
        return {
            "status": STATUS_PERSISTED_HOME_UNREADABLE,
            "running_home": str(running),
            "persisted_home": raw_text,
            "running_fingerprint": running_fp,
            "persisted_fingerprint": "missing-v1",
            "is_blocking": True,
            "detail": f"STATE.saipen_home path {raw_text!r} cannot be resolved",
            "remediation_command": None,
        }

    # T-1743, extended to the identity gate (T-2280/SRC-461 SS11): a recorded
    # machine-runtime generation IS the machine runtime, never a pruned
    # directory. A project whose STATE names an older generation follows the
    # registration to the CURRENT one, exactly like `persisted_home_access`;
    # otherwise a healthy runtime refresh leaves the whole fleet blocked on a
    # pointer that no longer exists -- the stale-installed-runtime
    # administrative stop the operator rejected.
    try:
        from . import machine_runtime

        named = machine_runtime.current_generation_for(raw_text) or named
    except Exception:  # noqa: BLE001 - identity diagnosis never raises
        pass

    if named == running:
        return {
            "status": STATUS_MATCH,
            "running_home": str(running),
            "persisted_home": str(named),
            "running_fingerprint": running_fp,
            "persisted_fingerprint": running_fp,
            "is_blocking": False,
            "detail": None,
        }

    from . import machine_runtime

    try:
        reg = machine_runtime.executing()
        if reg is not None and machine_runtime.projects(reg, named):
            return {
                "status": STATUS_MATCH,
                "running_home": str(running),
                "persisted_home": str(named),
                "running_fingerprint": running_fp,
                "persisted_fingerprint": running_fp,
                "is_blocking": False,
                "detail": None,
            }
    except Exception:
        pass

    named_frames = normalize_install_frames(named)
    named_fp = _fingerprint_frames(named_frames)

    if named_fp == "missing-v1":
        from .state import HOME_DEAD, persisted_home_access

        access, access_reason = persisted_home_access(named)
        return {
            "status": STATUS_PERSISTED_HOME_UNREADABLE,
            "running_home": str(running),
            "persisted_home": str(named),
            "running_fingerprint": running_fp,
            "persisted_fingerprint": named_fp,
            "is_blocking": True,
            "detail": access_reason
            or f"STATE.saipen_home {named} has no complete readable identity",
            "remediation_command": "saipen rebind-home --auto" if access == HOME_DEAD else None,
        }

    if running_fp == named_fp:
        return {
            "status": STATUS_COPIES_IDENTICAL,
            "running_home": str(running),
            "persisted_home": str(named),
            "running_fingerprint": running_fp,
            "persisted_fingerprint": named_fp,
            "is_blocking": False,
            "detail": (
                f"the RUNNING install is {running} but STATE.saipen_home names {named} -- "
                f"both paths carry identical content fingerprint ({running_fp}). "
                f"Safe to converge with `saipen rebind-home --auto`."
            ),
            "remediation_command": "saipen rebind-home --auto",
        }

    # Protocol-only homes and transport shims do not carry a second engine.
    # Keep their distinct fingerprints visible without inventing an equality
    # or deriving execution authority from text inside a script.
    named_has_engine = any(rel.startswith("tools/saipen_engine/") for rel, _ in named_frames)
    if not named_has_engine:
        return {
            "status": STATUS_PROTOCOL_ONLY,
            "running_home": str(running),
            "persisted_home": str(named),
            "running_fingerprint": running_fp,
            "persisted_fingerprint": named_fp,
            "is_blocking": False,
            "detail": (
                f"STATE.saipen_home {named} carries protocol documents or transport, "
                "without an independent engine"
            ),
        }

    return {
        "status": STATUS_DIVERGENT,
        "running_home": str(running),
        "persisted_home": str(named),
        "running_fingerprint": running_fp,
        "persisted_fingerprint": named_fp,
        "is_blocking": True,
        "running_generation": install_generation(running),
        "named_generation": install_generation(named),
        "detail": (
            f"the RUNNING install is {running} (fingerprint: {running_fp}) but "
            f"STATE.saipen_home names {named} (fingerprint: {named_fp}) -- "
            f"the installs carry different protocol or engine bytes. "
            f"Evidence produced now is attributable to the running engine, not the named one. "
            "Run saipen through the install STATE names, "
            "or converge with `saipen rebind-home --auto`."
        ),
        "remediation_command": "saipen rebind-home --auto",
    }


def install_generation(path: Path | str) -> tuple[int, ...] | None:
    """The VERSION tuple of an install, or None when absent or unparseable.

    T-2292 / SAIHANDOFF IX Wave A: two installs of the SAME generation are
    compatible projections of one release (a dev checkout with pending deltas
    and the installed skill projection of the same VERSION are the measured
    case); their byte divergence is a fact about evidence attribution, never
    a claim that the binding is dead. Only a strictly NEWER running
    generation makes the executing engine the legitimate upgrade of a usable
    named home.
    """
    try:
        raw = (Path(path) / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    parts: list[int] = []
    for token in raw.split("."):
        digits = "".join(ch for ch in token if ch.isdigit())
        if not digits:
            return None
        parts.append(int(digits))
    return tuple(parts) or None


def _upgrade_channel_is_legitimate(diagnosis: dict) -> bool:
    """T-2292 / SRC-471:R003 (F03): a strictly newer VERSION alone is not
    installation provenance. The running engine may upgrade a usable named
    home only through an EXISTING ownership channel -- never a second
    registry, and never the number by itself:

    * the running engine is the registered machine runtime standing for the
      named home (its projection, or the runtime itself);
    * the running engine is the registered source root the machine runtime
      was installed from (the authoritative editable source).

    A numerically newer but unrelated install never moves a binding
    automatically; convergence stays the gated act it is (intent, brake,
    operator gates) and unrelated trees stay distinguishable.
    """
    from . import machine_runtime

    try:
        running = Path(str(diagnosis.get("running_home") or "")).resolve()
    except OSError:
        return False
    if not running:
        return False
    named = str(diagnosis.get("persisted_home") or "")
    executing = machine_runtime.executing()
    if executing is not None:
        if named and machine_runtime.projects(executing, named):
            return True
        try:
            if running == Path(str(executing.get("home") or "")).resolve():
                return True
        except OSError:
            pass
    registration = machine_runtime.read_registration(machine_runtime.default_root())
    if registration:
        source = str(registration.get("source_root") or "")
        if source:
            try:
                if running == Path(source).resolve():
                    return True
            except OSError:
                pass
    return False


def generation_upgrade(diagnosis: dict) -> bool:
    """True only when the RUNNING engine is a strictly newer generation.

    The single convergence decision for a USABLE but DIVERGENT named home
    (T-2292): an equal or older running generation never moves a healthy
    binding, an unparseable generation is treated as equal (stability bias --
    a missing fact never authorizes a mutation), and only a proven newer
    release upgrades it. Dead, unreadable and identical-byte homes are other
    statuses and never consult this function.

    SRC-471:R003 (F03): "newer" is provenance-aware -- the version tuple is
    the ORDERING fact, and `_upgrade_channel_is_legitimate` is the
    OWNERSHIP fact. Both must hold.
    """
    if not isinstance(diagnosis, dict) or diagnosis.get("status") != STATUS_DIVERGENT:
        return False
    running = diagnosis.get("running_generation")
    named = diagnosis.get("named_generation")
    return (
        isinstance(running, tuple)
        and isinstance(named, tuple)
        and bool(running)
        and bool(named)
        and running > named
        and _upgrade_channel_is_legitimate(diagnosis)
    )


def is_install_divergent(
    persisted_home: object,
    running_home_path: Path | str | None = None,
) -> bool:
    """True if persisted home is divergent in content fingerprint from the running engine."""
    diag = diagnose_install_mismatch(persisted_home, running_home_path)
    return diag["status"] == STATUS_DIVERGENT
