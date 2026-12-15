"""The project-memory access contract: identity, DACL and capability.

Measured incident (operator handoff, P0): a project's `.saipen/` was created by
one Windows identity and a SECOND authorized host identity (a `SAIAG_*` agent
account or `antigravity_b`) was refused with WinError 5 while opening STATE and
`recovery/`. A manual `icacls` grant from inside the denied session also
failed, because Modify does not include WRITE_DAC. Nothing in the engine ever
named the identity, the owner, the effective capability or the remedy -- the
agent saw a raw `PermissionError` and stopped product work.

This module is the ONE owner of that question. It is read-only by default:

* `identity()` -- the process token: account name/SID, integrity level,
  elevation. No subprocess, no localization.
* `inspect(path)` -- owner SID, label and the raw DACL, decoded.
* `effective(path, requester)` -- the DACL bits a requester actually holds,
  applying deny-first semantics, deny-only group rules and the mandatory label.
* `diagnose(root)` -- the structured answer for every critical project path:
  who am I, what do I hold, what is missing, who owns it, what is the remedy,
  and whether that remedy needs the owner/an administrator.
* `ensure(root)` -- the idempotent reconciliation: the project ROOT's write
  principals are mirrored onto `.saipen/` with an explicit Modify ACE. It never
  removes an ACE, never changes the owner, never grants Everyone/Guests and
  never touches a byte of memory. If the current token cannot write the DACL,
  it refuses with the exact command the owner must run.

The contract is deliberately scoped to the project: an identity that can write
the project's source can already change everything the project verifies, so
letting it write the project's memory is not a privilege escalation. On a root
that only its creator can write, `ensure` adds nothing and the diagnosis says
so.
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import stat
import sys
from ctypes import wintypes as wt
from pathlib import Path

CODE_OK = "PROJECT_ACCESS_OK"
CODE_ABSENT = "PROJECT_MEMORY_ABSENT"
CODE_DENIED = "PROJECT_MEMORY_INACCESSIBLE"
CODE_REPAIRABLE = "PROJECT_ACCESS_REPAIR_REQUIRED"
CODE_AUTHORITY = "PROJECT_ACCESS_AUTHORITY_REQUIRED"
CODE_UNSUPPORTED = "PROJECT_ACCESS_UNSUPPORTED"

CRITICAL = (
    ".saipen",
    ".saipen/recovery",
    ".saipen/locks",
    ".saipen/STATE.md",
    ".saipen/BOARD.md",
    ".saipen/LOG.md",
)

#: FILE_GENERIC_READ | FILE_GENERIC_WRITE | FILE_GENERIC_EXECUTE | DELETE --
#: exactly the Modify mask `icacls` renders as `(M)`, and the least privilege an
#: agent needs to checkpoint STATE/BOARD/LOG and to create/rename lock files.
MODIFY_MASK = 0x001301BF
READ_MASK = 0x00120089
WRITE_BITS = (
    0x00000002 | 0x00000004 | 0x00000010 | 0x00000040 | 0x00000100
    | 0x00010000 | 0x00040000 | 0x00080000 | 0x10000000 | 0x40000000
)
#: The bits a writer needs to CHANGE a file: data, append, EA and attributes.
#: DELETE is excluded deliberately -- a checkpoint replaces content, while the
#: directory's Modify carries the rename/create half. A deny on GENERIC_WRITE
#: removes this whole surface and is therefore a real write denial even though
#: DELETE survives in the mask.
WRITE_SURFACE = 0x00000116

#: Principals that are never mirrored onto project memory by `ensure`: they
#: either have no business writing this project or they are not a stable user.
_NEVER_GRANT = frozenset(
    {
        "S-1-1-0",       # Everyone
        "S-1-5-7",       # Anonymous
        "S-1-5-32-546",  # Guests
        "S-1-5-32-549",  # Server Operators
        "S-1-5-32-550",  # Print Operators
        "S-1-5-32-551",  # Backup Operators
        "S-1-5-32-552",  # Replicator
        "S-1-5-18",      # SYSTEM
        "S-1-5-32-544",  # Administrators
    }
)

_WINDOWS = os.name == "nt"

# -- Win32 ------------------------------------------------------------------

if _WINDOWS:
    _advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _netapi = ctypes.WinDLL("netapi32", use_last_error=True)
    _ole = ctypes.WinDLL("ole32", use_last_error=True)

    class SID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wt.DWORD)]

    class TOKEN_GROUPS(ctypes.Structure):
        _fields_ = [("GroupCount", wt.DWORD), ("Groups", SID_AND_ATTRIBUTES * 1)]

    class TRUSTEE_W(ctypes.Structure):
        _fields_ = [
            ("pMultipleTrustee", ctypes.c_void_p),
            ("MultipleTrusteeOperation", ctypes.c_int),
            ("TrusteeForm", ctypes.c_int),
            ("TrusteeType", ctypes.c_int),
            ("ptstrName", ctypes.c_void_p),
        ]

    class LOCALGROUP_USERS_INFO_0(ctypes.Structure):
        _fields_ = [("lgrpi0_name", wt.LPWSTR)]

    class GROUP_USERS_INFO_0(ctypes.Structure):
        _fields_ = [("grui0_name", wt.LPWSTR), ("grui0_attr", wt.DWORD)]

    class EXPLICIT_ACCESS_W(ctypes.Structure):
        _fields_ = [
            ("grfAccessPermissions", wt.DWORD),
            ("grfAccessMode", ctypes.c_int),
            ("grfInheritance", wt.DWORD),
            ("Trustee", TRUSTEE_W),
        ]

    _advapi.OpenProcessToken.argtypes = [wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE)]
    _advapi.OpenProcessToken.restype = wt.BOOL
    _advapi.GetTokenInformation.argtypes = [
        wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD)
    ]
    _advapi.GetTokenInformation.restype = wt.BOOL
    _advapi.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.LPWSTR)]
    _advapi.ConvertSidToStringSidW.restype = wt.BOOL
    _advapi.LookupAccountSidW.argtypes = [
        wt.LPCWSTR, ctypes.c_void_p, wt.LPWSTR, ctypes.POINTER(wt.DWORD),
        wt.LPWSTR, ctypes.POINTER(wt.DWORD), ctypes.POINTER(ctypes.c_int),
    ]
    _advapi.LookupAccountSidW.restype = wt.BOOL
    _advapi.LookupAccountNameW.argtypes = [
        wt.LPCWSTR, wt.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(wt.DWORD),
        wt.LPWSTR, ctypes.POINTER(wt.DWORD), ctypes.POINTER(ctypes.c_int),
    ]
    _advapi.LookupAccountNameW.restype = wt.BOOL
    _advapi.GetNamedSecurityInfoW.argtypes = [
        wt.LPWSTR, ctypes.c_int, wt.DWORD,
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _advapi.GetNamedSecurityInfoW.restype = wt.DWORD
    _advapi.SetNamedSecurityInfoW.argtypes = [
        wt.LPWSTR, ctypes.c_int, wt.DWORD,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
    ]
    _advapi.SetNamedSecurityInfoW.restype = wt.DWORD
    _advapi.SetEntriesInAclW.argtypes = [
        wt.ULONG, ctypes.POINTER(EXPLICIT_ACCESS_W), ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _advapi.SetEntriesInAclW.restype = wt.DWORD
    _advapi.AccessCheck.argtypes = [
        ctypes.c_void_p, wt.HANDLE, wt.DWORD, ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wt.DWORD),
        ctypes.POINTER(wt.DWORD), ctypes.POINTER(ctypes.c_void_p),
    ]
    _advapi.AccessCheck.restype = wt.DWORD
    _kernel.GetCurrentProcess.restype = wt.HANDLE
    _kernel.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel.LocalFree.restype = ctypes.c_void_p
    _kernel.CloseHandle.argtypes = [wt.HANDLE]
    _netapi.NetUserGetLocalGroups.argtypes = [
        wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, wt.DWORD,
        ctypes.POINTER(ctypes.c_void_p), wt.DWORD, ctypes.POINTER(wt.DWORD),
        ctypes.POINTER(wt.DWORD),
    ]
    _netapi.NetUserGetLocalGroups.restype = wt.DWORD
    _netapi.NetUserGetGroups.argtypes = [
        wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.POINTER(ctypes.c_void_p),
        wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.POINTER(wt.DWORD),
    ]
    _netapi.NetUserGetGroups.restype = wt.DWORD
    _netapi.NetApiBufferFree.argtypes = [ctypes.c_void_p]


TOKEN_QUERY = 0x0008
TokenUser = 1
TokenGroups = 2
TokenIntegrityLevel = 25
TokenElevation = 20

SE_FILE_OBJECT = 1
OWNER_SECURITY_INFORMATION = 0x0001
DACL_SECURITY_INFORMATION = 0x0004
LABEL_SECURITY_INFORMATION = 0x0010
PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000

ACCESS_ALLOWED_ACE_TYPE = 0x00
ACCESS_DENIED_ACE_TYPE = 0x01
SYSTEM_MANDATORY_LABEL_ACE_TYPE = 0x11
INHERIT_ONLY_ACE = 0x08
CONTAINER_INHERIT_ACE = 0x02
OBJECT_INHERIT_ACE = 0x01
SE_GROUP_USE_FOR_DENY_ONLY = 0x10

GRANT_ACCESS = 1
NO_INHERITANCE = 0x0

SECURITY_MANDATORY_UNTRUSTED_RID = 0x0000
SECURITY_MANDATORY_LOW_RID = 0x1000
SECURITY_MANDATORY_MEDIUM_RID = 0x2000
SECURITY_MANDATORY_HIGH_RID = 0x3000
SECURITY_MANDATORY_SYSTEM_RID = 0x4000
SECURITY_MANDATORY_PROTECTED_PROCESS_RID = 0x5000
SYSTEM_MANDATORY_LABEL_NO_WRITE_UP = 0x1
SYSTEM_MANDATORY_LABEL_NO_READ_UP = 0x2
SYSTEM_MANDATORY_LABEL_NO_EXECUTE_UP = 0x4

_LABEL_NAMES = {
    SECURITY_MANDATORY_UNTRUSTED_RID: "untrusted",
    SECURITY_MANDATORY_LOW_RID: "low",
    SECURITY_MANDATORY_MEDIUM_RID: "medium",
    0x2100: "medium-plus",
    SECURITY_MANDATORY_HIGH_RID: "high",
    SECURITY_MANDATORY_SYSTEM_RID: "system",
    SECURITY_MANDATORY_PROTECTED_PROCESS_RID: "protected",
}

# -- helpers ----------------------------------------------------------------


def _sid_size(raw: bytes) -> int:
    return 8 + 4 * raw[1]


def _sid_bytes(pointer) -> bytes | None:
    if not pointer:
        return None
    head = ctypes.string_at(pointer, 8)
    return ctypes.string_at(pointer, _sid_size(head))


def _sid_string(pointer) -> str | None:
    if not pointer:
        return None
    text = wt.LPWSTR()
    if not _advapi.ConvertSidToStringSidW(pointer, ctypes.byref(text)):
        return None
    try:
        return text.value
    finally:
        _kernel.LocalFree(ctypes.cast(text, ctypes.c_void_p))


def _sid_string_of(raw: bytes) -> str | None:
    buffer = ctypes.create_string_buffer(raw, len(raw))
    return _sid_string(ctypes.cast(buffer, ctypes.c_void_p))


def _sid_name(raw: bytes) -> str | None:
    if not _WINDOWS or not raw:
        return None
    buffer = ctypes.create_string_buffer(raw, len(raw))
    name = ctypes.create_unicode_buffer(256)
    name_len = wt.DWORD(256)
    domain = ctypes.create_unicode_buffer(256)
    domain_len = wt.DWORD(256)
    use = ctypes.c_int()
    if not _advapi.LookupAccountSidW(
        None, ctypes.cast(buffer, ctypes.c_void_p), name, ctypes.byref(name_len),
        domain, ctypes.byref(domain_len), ctypes.byref(use),
    ):
        return None
    return f"{domain.value}\\{name.value}" if domain.value else name.value


def _sid_of_name(account: str) -> bytes | None:
    if not _WINDOWS or not str(account or "").strip():
        return None
    sid_size = wt.DWORD(0)
    domain_size = wt.DWORD(0)
    use = ctypes.c_int()
    _advapi.LookupAccountNameW(
        None, str(account), None, ctypes.byref(sid_size), None,
        ctypes.byref(domain_size), ctypes.byref(use),
    )
    if ctypes.get_last_error() != 122:  # ERROR_INSUFFICIENT_BUFFER
        return None
    if not sid_size.value:
        return None
    buffer = ctypes.create_string_buffer(sid_size.value)
    domain_name = ctypes.create_unicode_buffer(max(domain_size.value, 1))
    if not _advapi.LookupAccountNameW(
        None, str(account), buffer, ctypes.byref(sid_size), domain_name,
        ctypes.byref(domain_size), ctypes.byref(use),
    ):
        return None
    return bytes(buffer.raw[: sid_size.value])


def _token_groups(token) -> tuple[list[str], list[str], bool]:
    """(all group SIDs, deny-only group SIDs, complete)."""
    needed = wt.DWORD(0)
    _advapi.GetTokenInformation(token, TokenGroups, None, 0, ctypes.byref(needed))
    if not needed.value:
        return [], [], False
    buffer = ctypes.create_string_buffer(needed.value)
    if not _advapi.GetTokenInformation(
        token, TokenGroups, buffer, needed, ctypes.byref(needed)
    ):
        return [], [], False
    count = ctypes.cast(buffer, ctypes.POINTER(wt.DWORD)).contents.value
    raw = ctypes.cast(
        ctypes.byref(buffer, 8), ctypes.POINTER(SID_AND_ATTRIBUTES * count)
    ).contents
    allowed: list[str] = []
    deny_only: list[str] = []
    for index in range(count):
        item = raw[index]
        sid = _sid_string(item.Sid)
        if not sid:
            continue
        if item.Attributes & SE_GROUP_USE_FOR_DENY_ONLY:
            deny_only.append(sid)
        else:
            allowed.append(sid)
    return allowed, deny_only, True


def identity() -> dict:
    """The process token, in the vocabulary a diagnosis needs."""
    result = {
        "platform": "windows" if _WINDOWS else sys.platform,
        "account": None,
        "sid": None,
        "integrity": None,
        "integrity_rid": None,
        "elevated": None,
        "groups_complete": False,
        "deny_only": [],
    }
    if not _WINDOWS:
        try:
            import pwd

            entry = pwd.getpwuid(os.getuid())
            result.update(account=entry.pw_name, sid=str(os.getuid()))
        except Exception:
            pass
        return result
    token = wt.HANDLE()
    if not _advapi.OpenProcessToken(
        _kernel.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)
    ):
        result["error"] = f"OpenProcessToken failed ({ctypes.get_last_error()})"
        return result
    try:
        needed = wt.DWORD(0)
        _advapi.GetTokenInformation(token, TokenUser, None, 0, ctypes.byref(needed))
        buffer = ctypes.create_string_buffer(needed.value)
        if _advapi.GetTokenInformation(token, TokenUser, buffer, needed, ctypes.byref(needed)):
            sid_ptr = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p)).contents
            raw = _sid_bytes(sid_ptr)
            result["sid"] = _sid_string(sid_ptr)
            result["account"] = _sid_name(raw) if raw else None
        allowed, deny_only, complete = _token_groups(token)
        result["groups"] = allowed
        result["groups_complete"] = complete
        result["deny_only"] = deny_only
        # Integrity level: SID RID is the level.
        _advapi.GetTokenInformation(
            token, TokenIntegrityLevel, None, 0, ctypes.byref(needed)
        )
        level_buffer = ctypes.create_string_buffer(needed.value)
        if _advapi.GetTokenInformation(
            token, TokenIntegrityLevel, level_buffer, needed, ctypes.byref(needed)
        ):
            # TOKEN_MANDATORY_LABEL { SID_AND_ATTRIBUTES Label; }
            sid_ptr = ctypes.cast(level_buffer, ctypes.POINTER(ctypes.c_void_p)).contents
            raw = _sid_bytes(sid_ptr)
            if raw and len(raw) >= 12:
                rid = int.from_bytes(raw[-4:], "little")
                result["integrity_rid"] = rid
                result["integrity"] = _LABEL_NAMES.get(
                    rid, f"0x{rid:x}"
                )
        elevation = wt.DWORD(0)
        if _advapi.GetTokenInformation(
            token, TokenElevation, ctypes.byref(elevation), ctypes.sizeof(elevation),
            ctypes.byref(needed),
        ):
            result["elevated"] = bool(elevation.value)
    finally:
        _kernel.CloseHandle(token)
    return result


def _read_security(path: Path) -> dict:
    """Owner SID, label and decoded DACL of one object; never raises."""
    result = {
        "path": str(path),
        "exists": False,
        "owner": None,
        "owner_name": None,
        "label_rid": None,
        "label_policy": 0,
        "dacl": [],
        "protected": False,
        "error": None,
    }
    if not _WINDOWS:
        try:
            info = path.stat()
            result.update(
                exists=True,
                owner=str(info.st_uid),
                dacl=[{"type": "allow", "sid": f"uid:{info.st_uid}", "mask": MODIFY_MASK,
                       "inherited": False, "inherit_only": False}],
            )
        except OSError as exc:
            result["error"] = str(exc)
        return result
    try:
        path.stat()
    except FileNotFoundError:
        return result
    except PermissionError as exc:
        result["exists"] = True
        result["error"] = f"metadata denied: {exc}"
        return result
    result["exists"] = True
    owner = ctypes.c_void_p()
    dacl = ctypes.c_void_p()
    sacl = ctypes.c_void_p()
    descriptor = ctypes.c_void_p()
    info = (
        OWNER_SECURITY_INFORMATION
        | DACL_SECURITY_INFORMATION
        | LABEL_SECURITY_INFORMATION
    )
    status = _advapi.GetNamedSecurityInfoW(
        str(path), SE_FILE_OBJECT, info,
        ctypes.byref(owner), None, ctypes.byref(dacl), ctypes.byref(sacl),
        ctypes.byref(descriptor),
    )
    if status != 0:
        result["error"] = f"GetNamedSecurityInfo error {status}"
        return result
    try:
        raw_owner = _sid_bytes(owner)
        if raw_owner:
            result["owner"] = _sid_string_of(raw_owner)
            result["owner_name"] = _sid_name(raw_owner)
        if sacl:
            result.update(_label_of(sacl))
        if dacl:
            result["dacl"] = [
                {
                    "type": {
                        ACCESS_ALLOWED_ACE_TYPE: "allow",
                        ACCESS_DENIED_ACE_TYPE: "deny",
                        SYSTEM_MANDATORY_LABEL_ACE_TYPE: "label",
                    }.get(ace_type, f"type-{ace_type}"),
                    "sid": _sid_string_of(sid) if sid else None,
                    "mask": mask,
                    "inherited": bool(flags & 0x10),
                    "inherit_only": bool(flags & INHERIT_ONLY_ACE),
                    "container_inherit": bool(flags & CONTAINER_INHERIT_ACE),
                    "object_inherit": bool(flags & OBJECT_INHERIT_ACE),
                }
                for ace_type, flags, mask, sid in _aces(dacl)
            ]
            # Protected-ness (inheritance blocked) lives in the descriptor's
            # control word, not in the ACL body.
            result["protected"] = bool(_descriptor_control(descriptor) & 0x1000)
    finally:
        if descriptor:
            _kernel.LocalFree(descriptor)
    return result


def _descriptor_control(descriptor) -> int:
    if not descriptor:
        return 0
    # SECURITY_DESCRIPTOR: Revision(1) Sbz1(1) Control(2) Owner(4) Group(4)
    raw = ctypes.string_at(descriptor, 4)
    return int.from_bytes(raw[2:4], "little")


def _label_of(sacl_pointer) -> dict:
    """The mandatory label ACE (type 0x11) inside a SACL, if present."""
    out = {"label_rid": None, "label_policy": 0}
    ace = _first_ace(sacl_pointer)
    while ace:
        ace_type, ace_flags, _mask, sid, _size = ace
        if ace_type == SYSTEM_MANDATORY_LABEL_ACE_TYPE and sid and len(sid) >= 12:
            out["label_policy"] = _mask
            out["label_rid"] = int.from_bytes(sid[-4:], "little")
            break
        ace = _next_ace(sacl_pointer, ace)
    return out


def _aces(acl_pointer) -> list[tuple]:
    """Every ACE of one ACL, decoded from the buffer the API returned."""
    if not acl_pointer:
        return []
    header = ctypes.string_at(acl_pointer, 8)
    if len(header) < 8:
        return []
    size = int.from_bytes(header[2:4], "little")
    count = int.from_bytes(header[4:6], "little")
    body = ctypes.string_at(acl_pointer, max(size, 8))
    out: list[tuple] = []
    offset = 8
    for _ in range(count):
        if offset + 8 > len(body):
            break
        ace_type = body[offset]
        flags = body[offset + 1]
        ace_size = int.from_bytes(body[offset + 2 : offset + 4], "little")
        if ace_size < 8 or offset + ace_size > len(body):
            break
        mask = int.from_bytes(body[offset + 4 : offset + 8], "little")
        sid = body[offset + 8 : offset + ace_size]
        out.append((ace_type, flags, mask, sid))
        offset += ace_size
    return out


def _label_of(sacl_pointer) -> dict:
    """The mandatory label ACE (type 0x11) inside a SACL, if present."""
    out = {"label_rid": None, "label_policy": 0}
    for ace_type, _flags, mask, sid in _aces(sacl_pointer):
        if ace_type == SYSTEM_MANDATORY_LABEL_ACE_TYPE and len(sid) >= 12:
            out["label_policy"] = mask
            out["label_rid"] = int.from_bytes(sid[-4:], "little")
            break
    return out


def inspect(path: Path | str) -> dict:
    return _read_security(Path(path))


OWNER_RIGHTS_SID = "S-1-3-4"
CREATOR_OWNER_SID = "S-1-3-0"


def _evaluate(
    dacl: list[dict],
    sids: set[str],
    deny_only: set[str],
    mask: int,
    owner: str | None = None,
) -> int:
    """Effective mask for a requester: deny first, then allow (Windows order).

    OWNER RIGHTS (S-1-3-4) applies to the object's owner, which is how a
    default-created directory grants its creator Modify without naming the
    account. CREATOR OWNER (S-1-3-0) applies to CHILDREN at creation time, never
    to the object carrying it, so it is deliberately not evaluated here.
    """
    owned = {OWNER_RIGHTS_SID} if owner and owner in sids else set()
    denied = 0
    allowed = 0
    for ace in dacl:
        sid = ace.get("sid")
        if not sid:
            continue
        if ace["inherit_only"]:
            continue
        matches = sid in sids or sid in deny_only or sid in owned
        if ace["type"] == "deny" and matches:
            denied |= ace["mask"]
        elif ace["type"] == "allow" and sid in (sids | owned) and sid not in deny_only:
            allowed |= ace["mask"]
    return allowed & ~denied & mask


def _label_denies(label_rid: int | None, policy: int, process_rid: int | None, mask: int) -> bool:
    if label_rid is None or process_rid is None:
        return False
    if process_rid >= label_rid:
        return False
    if policy & SYSTEM_MANDATORY_LABEL_NO_WRITE_UP and mask & WRITE_BITS:
        return True
    if policy & SYSTEM_MANDATORY_LABEL_NO_READ_UP and mask & READ_MASK:
        return True
    return False


def _local_group_sids(account: str) -> list[str]:
    """Local + global group SIDs of one account, resolved by the NetAPI.

    Read-only and offline. Every count is bounded and every buffer freed once;
    a failure yields an empty list rather than a partial guess.
    """
    if not _WINDOWS:
        return []
    found: list[str] = []
    LG_INCLUDE_INDIRECT = 0x1
    plans = (
        (
            "local",
            LOCALGROUP_USERS_INFO_0,
            lambda buffer, read, total: _netapi.NetUserGetLocalGroups(
                None, str(account), 0, LG_INCLUDE_INDIRECT, ctypes.byref(buffer),
                0xFFFFFFFF, ctypes.byref(read), ctypes.byref(total),
            ),
        ),
        (
            "global",
            GROUP_USERS_INFO_0,
            lambda buffer, read, total: _netapi.NetUserGetGroups(
                None, str(account), 0, ctypes.byref(buffer), 0xFFFFFFFF,
                ctypes.byref(read), ctypes.byref(total),
            ),
        ),
    )
    for _kind, struct_type, call in plans:
        buffer = ctypes.c_void_p()
        read = wt.DWORD(0)
        total = wt.DWORD(0)
        status = call(buffer, read, total)
        if status != 0 or not buffer.value:
            continue
        try:
            count = min(int(read.value), 1024)
            if count <= 0:
                continue
            entries = (struct_type * count).from_address(buffer.value)
            for index in range(count):
                name = (
                    entries[index].lgrpi0_name
                    if struct_type is LOCALGROUP_USERS_INFO_0
                    else entries[index].grui0_name
                )
                if not name:
                    continue
                raw = _sid_of_name(name)
                sid = _sid_string_of(raw) if raw else None
                if sid and sid not in found:
                    found.append(sid)
        finally:
            _netapi.NetApiBufferFree(buffer)
    return found


def account_identity(account: str) -> dict:
    """A named local account as a requester: SID, groups, name.

    This is how a SECOND identity's access is proven without running as it:
    the DACL is evaluated against the account's real group SIDs.
    """
    raw = _sid_of_name(account)
    if not raw:
        return {"account": account, "sid": None, "groups": [], "groups_complete": False}
    return {
        "account": _sid_name(raw) or account,
        "sid": _sid_string_of(raw),
        "groups": _local_group_sids(account),
        "deny_only": [],
        "groups_complete": True,
    }


def effective(path: Path | str, who: dict | None = None, mask: int = MODIFY_MASK) -> dict:
    """What a requester actually holds on one object, and why.

    `who` is an `identity()`-shaped dict; the current token when omitted.
    A requester may carry `groups` (SIDs it is a member of); the process token
    already does.
    """
    who = who or identity()
    security = inspect(path)
    out = {
        "path": str(path),
        "exists": security["exists"],
        "mask_requested": mask,
        "mask_effective": 0,
        "denied_by_ace": False,
        "denied_by_label": False,
        "owner_is_requester": False,
        "protected": security["protected"],
        "owner": security["owner"],
        "owner_name": security["owner_name"],
        "label_rid": security["label_rid"],
        "label_policy": security["label_policy"],
        "error": security["error"],
        "dacl": security["dacl"],
    }
    if not security["exists"] or security["error"]:
        return out
    sids = {who.get("sid")} if who.get("sid") else set()
    sids.update(who.get("groups") or [])
    sids.discard(None)
    deny_only = {sid for sid in (who.get("deny_only") or []) if sid}
    out["mask_effective"] = _evaluate(
        security["dacl"], sids, deny_only, mask, security["owner"]
    )
    # A deny ACE that matched is visible in the raw bits: recompute without deny
    # to name it as the cause.
    without_deny = [a for a in security["dacl"] if a["type"] != "deny"]
    out["denied_by_ace"] = (
        _evaluate(security["dacl"], sids, deny_only, mask, security["owner"])
        != _evaluate(without_deny, sids, deny_only, mask, security["owner"])
    )
    out["owner_is_requester"] = bool(who.get("sid") and who["sid"] == security["owner"])
    out["denied_by_label"] = _label_denies(
        security["label_rid"], security["label_policy"], who.get("integrity_rid"), mask
    )
    return out


def _root_writers(root: Path) -> list[dict]:
    """Principals the project ROOT lets write, as inheritance sources."""
    security = inspect(root)
    writers: list[dict] = []
    seen: set[str] = set()
    for ace in security["dacl"]:
        sid = ace.get("sid")
        if not sid or ace["type"] != "allow":
            continue
        if sid in seen or sid in _NEVER_GRANT or sid.startswith("S-1-15-"):
            continue
        if sid in (OWNER_RIGHTS_SID, CREATOR_OWNER_SID):
            continue
        if not ace["mask"] & WRITE_BITS:
            continue
        if not (ace.get("container_inherit") or not ace["inherited"]):
            # A non-inheritable allow on the root's own object does not reach
            # `.saipen`; a root owner's Modify without (OI)(CI) is not a grant
            # to children.
            continue
        seen.add(sid)
        writers.append({"sid": sid, "name": _sid_name(_sid_bytes_from_string(sid)), "root_mask": ace["mask"]})
    return writers


def _sid_bytes_from_string(text: str) -> bytes | None:
    if not _WINDOWS:
        return None
    parts = str(text or "").split("-")
    if len(parts) < 4 or parts[0] != "S":
        return None
    try:
        revision = int(parts[1])
        authority = int(parts[2])
        subs = [int(p) for p in parts[3:]]
    except ValueError:
        return None
    count = len(subs)
    raw = bytearray(8 + 4 * count)
    raw[0] = revision
    raw[1] = count
    raw[2:8] = authority.to_bytes(6, "big")
    for index, value in enumerate(subs):
        raw[8 + 4 * index : 12 + 4 * index] = value.to_bytes(4, "little")
    return bytes(raw)


def _grant(path: Path, sid: str, mask: int = MODIFY_MASK) -> None:
    raw = _sid_bytes_from_string(sid)
    if raw is None:
        raise ValueError(f"not a SID: {sid!r}")
    buffer = ctypes.create_string_buffer(raw, len(raw))
    old_dacl = ctypes.c_void_p()
    descriptor = ctypes.c_void_p()
    status = _advapi.GetNamedSecurityInfoW(
        str(path), SE_FILE_OBJECT, DACL_SECURITY_INFORMATION,
        None, None, ctypes.byref(old_dacl), None, ctypes.byref(descriptor),
    )
    if status != 0:
        raise PermissionError(f"cannot read the DACL of {path} (error {status})")
    try:
        entry = EXPLICIT_ACCESS_W()
        entry.grfAccessPermissions = mask
        entry.grfAccessMode = GRANT_ACCESS
        entry.grfInheritance = OBJECT_INHERIT_ACE | CONTAINER_INHERIT_ACE
        entry.Trustee.pMultipleTrustee = None
        entry.Trustee.MultipleTrusteeOperation = 0
        entry.Trustee.TrusteeForm = 0  # TRUSTEE_IS_SID
        entry.Trustee.TrusteeType = 0
        entry.Trustee.ptstrName = ctypes.cast(buffer, ctypes.c_void_p)
        new_dacl = ctypes.c_void_p()
        status = _advapi.SetEntriesInAclW(
            1, ctypes.byref(entry), old_dacl, ctypes.byref(new_dacl)
        )
        if status != 0:
            raise PermissionError(f"SetEntriesInAcl failed for {path} (error {status})")
        try:
            status = _advapi.SetNamedSecurityInfoW(
                str(path), SE_FILE_OBJECT, DACL_SECURITY_INFORMATION,
                None, None, new_dacl, None,
            )
            if status != 0:
                raise PermissionError(
                    f"SetNamedSecurityInfo failed for {path} (error {status})"
                )
        finally:
            if new_dacl:
                _kernel.LocalFree(new_dacl)
    finally:
        if descriptor:
            _kernel.LocalFree(descriptor)


def _apply_authority(path: Path, who: dict) -> bool:
    """Can this token rewrite `path`'s DACL? Owner or WRITE_DAC."""
    security = inspect(path)
    if not security["exists"]:
        return False
    if who.get("sid") and who["sid"] == security["owner"]:
        return True
    rights = effective(path, who, mask=0x00040000)  # WRITE_DAC
    return bool(rights["mask_effective"] & 0x00040000)


def preflight(root: Path | str) -> dict:
    """Before INIT writes anything: can this identity own a usable project?

    Refuses only facts that make the result unusable in THIS session:
    the parent must exist and accept a file, and the current token must not be
    an integrity level that cannot write its own new files.
    """
    root = Path(root)
    who = identity()
    problems: list[str] = []
    if not root.exists():
        problems.append(f"project root {root} does not exist")
    elif not root.is_dir():
        problems.append(f"project root {root} is not a directory")
    else:
        try:
            with write_probe(root, ".saipen-preflight-"):
                pass
        except OSError as exc:
            problems.append(f"project root {root} is not writable: {exc}")
    if _WINDOWS and who.get("integrity_rid") is not None:
        lowest = SECURITY_MANDATORY_LOW_RID
        if who["integrity_rid"] < lowest:
            problems.append(
                f"the process token is {who.get('integrity')} integrity; a "
                "sandboxed token cannot write a normal project"
            )
    return {
        "ok": not problems,
        "code": CODE_OK if not problems else CODE_DENIED,
        "identity": who,
        "problems": problems,
        "operator_required": any("integrity" in p for p in problems),
    }


@contextlib.contextmanager
def write_probe(directory: Path, prefix: str):
    """Create and delete ONE file: the ONLY write this module performs.

    A single bounded `os.open(..., O_CREAT|O_EXCL)` attempt, never
    `tempfile.NamedTemporaryFile`: on Windows that helper treats a
    PermissionError as a name collision and retries up to TMP_MAX times when
    `os.access(dir, W_OK)` says the directory is writable, which on a
    read-only ACL burns a minute and hangs the caller (measured: a read-only
    project's `saipen continue` did not answer inside 240 s). The probe is a
    capability question, so ONE refusal is the answer.
    """
    import uuid

    path = Path(directory) / f"{prefix}{os.getpid()}-{uuid.uuid4().hex}.tmp"
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    handle = os.open(path, flags, 0o600)
    try:
        os.write(handle, b"probe\n")
    finally:
        os.close(handle)
    try:
        yield path
    finally:
        try:
            path.unlink()
        except OSError:
            pass


def diagnose(root: Path | str, *, deep: bool = False) -> dict:
    """The structured access answer for one project."""
    root = Path(root)
    who = identity()
    memory = root / ".saipen"
    result = {
        "ok": False,
        "code": CODE_OK,
        "project_root": str(root),
        "identity": who,
        "paths": [],
        "failure": None,
        "remediation": None,
        "operator_required": False,
        "can_repair": False,
    }
    if not memory.exists():
        result.update(code=CODE_ABSENT, ok=False, failure=".saipen does not exist")
        return result
    missing: list[str] = []
    inaccessible: list[str] = []
    for relative in CRITICAL:
        path = root / relative
        check = effective(path, who, MODIFY_MASK)
        entry = {
            "path": relative,
            "exists": check["exists"],
            "owner": check["owner"],
            "owner_name": check["owner_name"],
            "effective_mask": check["mask_effective"],
            "writable": (
                (check["mask_effective"] & WRITE_SURFACE) == WRITE_SURFACE
                and not check["denied_by_label"]
            ),
            "denied_by_ace": check["denied_by_ace"],
            "denied_by_label": check["denied_by_label"],
            "label": _LABEL_NAMES.get(check["label_rid"], check["label_rid"]),
            "protected": check["protected"],
            "error": check["error"],
        }
        if deep and entry["exists"] and path.is_dir():
            try:
                with write_probe(path, ".access-probe-"):
                    pass
            except OSError as exc:
                entry["probe_error"] = f"{type(exc).__name__}: {exc}"
        elif deep and entry["exists"] and path.is_file():
            try:
                with path.open("rb") as handle:
                    handle.read(1)
            except OSError as exc:
                entry["probe_error"] = f"{type(exc).__name__}: {exc}"
        if entry.get("probe_error"):
            entry["writable"] = False
        result["paths"].append(entry)
        if not entry["exists"]:
            missing.append(relative)
        elif not entry["writable"] or entry.get("probe_error"):
            inaccessible.append(relative)
    if inaccessible:
        result["code"] = CODE_DENIED
        result["failure"] = (
            "this identity cannot write project memory: " + ", ".join(inaccessible)
        )
        entry = next(p for p in result["paths"] if p["path"] in inaccessible)
        if entry["denied_by_label"]:
            result["remediation"] = (
                "the process token's integrity level is below the object's "
                "mandatory label; run the host at the object's level (or "
                "unsandboxed). No ACL change can lift a mandatory label"
            )
            result["operator_required"] = True
        elif entry["denied_by_ace"]:
            result["remediation"] = (
                f"a DENY ACE names this identity on {entry['path']}; only the "
                f"object's owner ({entry['owner_name'] or entry['owner']}) or an "
                "administrator can remove it"
            )
            result["operator_required"] = True
        else:
            result["can_repair"] = _apply_authority(memory, who)
            result["remediation"] = (
                f"grant {who.get('account') or who.get('sid')} Modify on {memory} "
                "as its owner or an administrator: "
                f'icacls "{memory}" /grant *{who.get("sid")}:(OI)(CI)M'
            )
            result["operator_required"] = not result["can_repair"]
            if result["can_repair"]:
                result["code"] = CODE_REPAIRABLE
    elif missing:
        # A missing critical path is created on demand by the phase that needs
        # it; at INIT it is absence, not an access refusal. Reported, not failed.
        result["ok"] = True
        result["code"] = CODE_OK
        result["missing"] = missing
    else:
        result["ok"] = True
        result["code"] = CODE_OK
    return result


def ensure(root: Path | str, *, dry_run: bool = False) -> dict:
    """Mirror the root's write principals onto `.saipen`; idempotent.

    Returns `{"ok","code","changed","problems","remediation"}`. The only
    mutation is an explicit `(OI)(CI)M` allow ACE for a principal that can
    already write the project root. Nothing is removed, no owner changes.
    """
    root = Path(root)
    memory = root / ".saipen"
    who = identity()
    result = {
        "ok": True,
        "code": CODE_OK,
        "changed": [],
        "unchanged": [],
        "problems": [],
        "remediation": None,
        "skipped": None,
    }
    if not _WINDOWS:
        result["skipped"] = "the access contract is a Windows ACL question"
        return result
    if not memory.exists():
        result.update(ok=False, code=CODE_ABSENT, problems=[f"{memory} does not exist"])
        return result
    writers = _root_writers(root)
    if not writers:
        result["skipped"] = (
            "the project root grants write to no principal beyond its creator; "
            "nothing to mirror"
        )
    elif all(item["sid"] == who.get("sid") for item in writers):
        result["skipped"] = (
            "only the creating identity can write the project root; nothing to mirror"
        )
    authority = _apply_authority(memory, who)
    targets = [where for where in [memory, memory / "recovery", memory / "locks"] if where.is_dir()]
    for writer in writers:
        if writer["sid"] == who.get("sid"):
            continue
        needs = False
        for target in targets:
            current = inspect(target)
            held = _evaluate(
                current["dacl"], {writer["sid"]}, set(), MODIFY_MASK,
                current["owner"],
            )
            if not held & WRITE_BITS:
                needs = True
                break
        if not needs:
            result["unchanged"].append({"sid": writer["sid"], "name": writer["name"]})
            continue
        if dry_run:
            result["changed"].append(
                {"sid": writer["sid"], "name": writer["name"], "dry_run": True}
            )
            continue
        if not authority:
            result["problems"].append(
                f"{writer['name'] or writer['sid']} can write the project root but "
                f"not {memory}, and this token cannot change that DACL"
            )
            continue
        try:
            for target in targets:
                _grant(target, writer["sid"], MODIFY_MASK)
            result["changed"].append({"sid": writer["sid"], "name": writer["name"]})
        except OSError as exc:
            result["problems"].append(f"{writer['sid']}: {exc}")
    if result["problems"]:
        result["ok"] = False
        result["code"] = CODE_AUTHORITY if not authority else CODE_DENIED
        result["remediation"] = (
            "run `ensure` as the owner of the project memory (or an "
            "administrator), or grant each named principal: "
            + "; ".join(
                f'icacls "{memory}" /grant *{w["sid"]}:(OI)(CI)M'
                for w in writers
                if w["sid"] != who.get("sid")
            )
        )
        result["operator_required"] = result["code"] == CODE_AUTHORITY
    return result


def describe_failure(root: Path | str, exc: BaseException) -> dict:
    """Turn one PermissionError raised by an operation into the diagnosis."""
    diagnosis = diagnose(root, deep=True)
    diagnosis["raised"] = f"{type(exc).__name__}: {exc}"
    diagnosis["ok"] = False
    if diagnosis["code"] == CODE_OK:
        # The DACL says yes but the OS said no: usually a share/ACL on a parent
        # or an open handle. Keep the honest raw answer and name the gap.
        diagnosis["code"] = CODE_DENIED
        diagnosis["failure"] = (
            "the operation was refused although every critical path evaluates "
            "writable for this token; the refusal is outside the object DACL "
            f"({diagnosis['raised']})"
        )
        diagnosis["operator_required"] = False
    return diagnosis


__all__ = [
    "CODE_OK",
    "CODE_ABSENT",
    "CODE_DENIED",
    "CODE_REPAIRABLE",
    "CODE_AUTHORITY",
    "CODE_UNSUPPORTED",
    "CRITICAL",
    "MODIFY_MASK",
    "diagnose",
    "effective",
    "ensure",
    "identity",
    "inspect",
    "preflight",
    "describe_failure",
]
