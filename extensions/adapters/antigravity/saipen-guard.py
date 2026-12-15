"""Antigravity (agy.exe) native hook transport for authenticated operator ingress.

This artifact is the host's own hook: it mints nothing itself. When Antigravity
fires `PreInvocation` or `PreToolUse`, this hook asks the separated SAIPEN
host-authority broker to seal an `operator_origin` (proven from the OS process
chain: Google-signed `agy.exe` -> single strict `cmd /c` -> shipped hook),
binds that origin to the delivered ingress envelope, and executes authenticated
operator actions (`continue` on tripped safety valve, `goal`, `authorize-goal`,
and exact-digest-matched `saipen start`) directly below its registered worker
PID so the broker verifies real OS ancestry without ever trusting model prose
or ambient environment variables.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import urllib.parse
from contextlib import suppress
from pathlib import Path

MAX_BYTES = 256 * 1024
RENEWAL_TIMEOUT = 20.0
HOOK_WORK_BUDGET = 27.0

_GOAL_ROUTE = "saipen goal"
_GOAL_SHORTCUTS = frozenset({"gg"})
_CAPSULE_KIND = "saipen-goal-continuation"
_HOST_WRAPPERS = ("saipen", "goal")
_GOAL_MANAGEMENT_VERBS = frozenset(
    {"propose", "status", "list", "eval", "replenish", "pause", "resume", "add"}
)

_FAULT_CLASS = {
    "absent": ("unavailable", "no broker service is listening on the endpoint"),
    "timeout": ("unavailable", "the broker did not answer inside the hook budget"),
    "io": ("unavailable", "the broker endpoint closed during the exchange"),
    "frame": ("unavailable", "the broker answered outside the frame contract"),
    "bind": ("conflict", "another process holds the broker endpoint"),
    "impostor": ("untrusted", "the endpoint failed server identity verification"),
}


def seal_diagnostic(origin, fault, worker_result, worker_fault, sealed: bool) -> dict:
    """Typed, non-secret answer for the broker sealing stage."""
    if sealed:
        return {
            "ok": True,
            "stage": "sealed",
            "code": "SEALED",
            "category": "authenticated",
            "detail": "broker-sealed origin bound to a registered worker",
        }

    def refusal(stage: str, reply, transport_fault: str | None) -> dict:
        prefix = "ORIGIN" if stage == "issue-origin" else "WORKER"
        category, detail = _FAULT_CLASS.get(
            str(transport_fault or ""), ("refused", "the broker refused this request")
        )
        recovery = reply.get("recovery") if isinstance(reply, dict) else None
        if isinstance(reply, dict) and reply.get("code") and transport_fault != "impostor":
            code = str(reply["code"])
            category = (
                "refused"
                if isinstance(recovery, dict) and recovery.get("state") == "not_a_host_client"
                else category
            )
            if isinstance(reply.get("detail"), str):
                detail = reply["detail"]
            elif isinstance(recovery, dict) and isinstance(recovery.get("detail"), str):
                detail = recovery["detail"]
        elif transport_fault in ("absent", "timeout", "io", "frame"):
            code = f"{prefix}_SERVICE_UNAVAILABLE"
        elif transport_fault == "bind":
            code = f"{prefix}_ENDPOINT_CONFLICT"
        elif transport_fault == "impostor":
            code = f"{prefix}_ENDPOINT_UNTRUSTED"
        elif transport_fault:
            code = f"{prefix}_TRANSPORT_{str(transport_fault).upper()}"
        elif isinstance(reply, dict) and reply.get("code"):
            code = str(reply["code"])
            category = "refused"
        else:
            code = f"{prefix}_UNREACHABLE"
            category = "unavailable"
        answer = {"ok": False, "stage": stage, "code": code, "category": category, "detail": detail}
        if isinstance(recovery, dict):
            answer["recovery"] = recovery
        return answer

    if not (isinstance(origin, dict) and origin.get("ok") is True):
        return refusal("issue-origin", origin, fault)
    if not (isinstance(worker_result, dict) and worker_result.get("ok") is True):
        return refusal("register-worker", worker_result, worker_fault)
    return {
        "ok": False,
        "stage": "envelope",
        "code": "ENVELOPE_NOT_SEALED",
        "category": "refused",
        "detail": "proof authenticated but was not bound to the delivered envelope",
    }


def _find_project_root(path_value: object) -> Path | None:
    if not isinstance(path_value, str) or not path_value.strip():
        return None
    try:
        start = Path(path_value).resolve()
    except OSError:
        return None
    for node in (start, *start.parents):
        if (node / ".saipen" / "STATE.md").is_file():
            return node
    return None


def project_root(event: dict) -> Path | None:
    found = _find_project_root(event.get("cwd"))
    if found is not None:
        return found
    workspaces = event.get("workspacePaths")
    if isinstance(workspaces, list):
        for item in workspaces:
            found = _find_project_root(item)
            if found is not None:
                return found
    return None


def _ensure_tools_path(root: Path | None) -> None:
    if root is not None:
        tools = root / "tools"
        if tools.is_dir() and str(tools) not in sys.path:
            sys.path.insert(0, str(tools))


def _latest_user_step_id(transcript_path: object) -> str | None:
    """Derive a stable per-user-turn event_id from Antigravity's transcript JSONL.

    Antigravity fires `PreInvocation` on EVERY model step of a turn (invocationNum
    0, 1, 2, ...) with the same `lastUserInput`. Using `invocationNum` created 20
    duplicate ingress files per turn and risked auto-replaying consumed prompts.
    The latest `USER_INPUT` / `USER_EXPLICIT` entry in `transcriptPath` changes
    ONLY when the user actually submits a new message, and is identical across
    `PreInvocation` and `PreToolUse` in the same turn.
    """
    if not isinstance(transcript_path, str) or not transcript_path.strip():
        return None
    path = Path(transcript_path)
    try:
        if not path.is_file():
            return None
        size = path.stat().st_size
        # Read a bounded tail (2 MiB) so long sessions stay fast and bounded.
        tail_limit = 2 * 1024 * 1024
        with path.open("rb") as fh:
            if size > tail_limit:
                fh.seek(size - tail_limit)
                fh.readline()  # align to next full line
            raw = fh.read()
    except OSError:
        return None
    latest = None
    for line in raw.decode("utf-8", errors="replace").splitlines():
        if '"USER_INPUT"' not in line and '"USER_EXPLICIT"' not in line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("type") == "USER_INPUT" or obj.get("source") == "USER_EXPLICIT":
            step_idx = obj.get("step_index")
            created_at = str(obj.get("created_at") or "").strip()
            if step_idx is not None:
                latest = f"ag-step-{step_idx}-{created_at}" if created_at else f"ag-step-{step_idx}"
    return latest


def derive_event_id(event: dict, digest: str) -> str | None:
    """Stable event identity for one Antigravity operator turn, or None to skip."""
    step_id = _latest_user_step_id(event.get("transcriptPath"))
    if step_id:
        return step_id[:160]
    for key in ("turnId", "turn_id", "traceId", "trace_id", "message_id", "messageId"):
        value = event.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:160]
    inv = event.get("invocationNum")
    if isinstance(inv, int) and not isinstance(inv, bool):
        # Without transcript/turn metadata, never manufacture fresh identities
        # on later model steps (invocationNum > 0) of the same turn.
        if inv > 0:
            return None
        return f"ag-inv-0-{digest[:16]}"
    return f"ag-msg-{digest[:16]}"


def resolve_operator_payload(raw_prompt: str, project: Path) -> tuple[str, str | None]:
    """Resolve bare file drops or explicit `saipen start ...` commands to exact task bytes.

    1. When an operator types an explicit `saipen start '<task>'` or
       `saipen start --file <path>` command directly in chat, unwrap the
       exact task/file bytes so sealing matches `saipen start`'s witness check.
    2. When an operator pastes or drops a bare file path (e.g. a SAIHANDOFF
       markdown file), read and seal the exact file bytes at submit time so
       both `saipen start --file` matches AND any post-submit file tamper fails
       closed against the broker's sealed `request_digest`.
    """
    cleaned = raw_prompt.strip()
    if not cleaned:
        return raw_prompt, None
    parsed_start = parse_clean_saipen_start(cleaned, project)
    if parsed_start is not None:
        saipen_argv, submitted = parsed_start
        resolved_fp = None
        for idx, tok in enumerate(saipen_argv):
            if tok == "--file" and idx + 1 < len(saipen_argv):
                fp = Path(saipen_argv[idx + 1])
                resolved_fp = str(fp if fp.is_absolute() else (project / fp).resolve())
                break
            if tok.startswith("--file="):
                fp = Path(tok.split("=", 1)[1])
                resolved_fp = str(fp if fp.is_absolute() else (project / fp).resolve())
                break
        return submitted, resolved_fp
    if "\n" in cleaned or "\r" in cleaned or len(cleaned) >= 500:
        return raw_prompt, None
    unquoted = cleaned
    if len(unquoted) >= 2 and unquoted[0] == unquoted[-1] and unquoted[0] in ("'", '"'):
        unquoted = unquoted[1:-1].strip()
    candidate = None
    if unquoted.startswith("file:///"):
        parsed = urllib.parse.urlparse(unquoted)
        candidate = Path(urllib.parse.unquote(parsed.path).lstrip("/"))
    elif "\\" in unquoted or "/" in unquoted:
        candidate = Path(unquoted)
    if candidate is None:
        return raw_prompt, None
    try:
        resolved = candidate if candidate.is_absolute() else (project / candidate).resolve()
        if resolved.is_file() and resolved.stat().st_size <= MAX_BYTES:
            file_text = resolved.read_text(encoding="utf-8-sig")
            if file_text.strip():
                return file_text, str(resolved)
    except (OSError, ValueError):
        pass
    return raw_prompt, None


def _goal_shortcut(token: str, root: Path | None) -> bool:
    _ensure_tools_path(root)
    try:
        from saipen_engine.commands import load_shortcut_table, resolve_shortcut

        table = load_shortcut_table()
        key = resolve_shortcut(token, table=table)
        return key is not None and table.get(key) == _GOAL_ROUTE
    except Exception:
        return token.strip().lower() in _GOAL_SHORTCUTS


def _goal_objective_local(text: str, root: Path | None = None) -> str | None:
    raw = str(text or "")
    if len([line for line in raw.splitlines() if line.strip()]) > 1:
        return None
    compact = " ".join(raw.split())
    if not compact:
        return None
    aliased = compact.startswith("/")
    body = compact[1:].strip() if aliased else compact
    if not body:
        return None
    lowered = body.lower()
    for wrapper in _HOST_WRAPPERS:
        if lowered == wrapper:
            return None
        if lowered.startswith(wrapper + " "):
            body = body[len(wrapper) :].strip()
            aliased = True
            break
    if not body:
        return None
    tokens = body.split()
    canonical = False
    if tokens[0].lower() == "saipen":
        tokens = tokens[1:]
        canonical = True
        if not tokens:
            return None
    head, rest = tokens[0], tokens[1:]
    if not rest:
        return None
    if head.lower() == "goal" and (canonical or aliased):
        if rest[0].lower() in (_GOAL_MANAGEMENT_VERBS | {"authorize"}):
            return None
        return " ".join(rest)
    if _goal_shortcut(head, root):
        return " ".join(rest)
    return None


def _goal_objective(text: str, root: Path | None = None) -> str | None:
    _ensure_tools_path(root)
    registry = (root / "saipen") if root is not None else None
    try:
        from saipen_engine.cold_recovery import goal_objective_text

        return goal_objective_text(
            text,
            protocol_dir=registry if registry and (registry / "REGISTRY.json").is_file() else None,
        )
    except Exception:
        return _goal_objective_local(text, root)


def _goal_management_command(text: str, root: Path | None = None) -> str | None:
    """Canonical management command string for `saipen goal <verb> ...`, or None."""
    _ensure_tools_path(root)
    try:
        from saipen_engine.cold_recovery import goal_management_command

        return goal_management_command(text)
    except Exception:
        pass
    raw = str(text or "")
    if len([line for line in raw.splitlines() if line.strip()]) > 1:
        return None
    compact = " ".join(raw.split())
    if not compact:
        return None
    aliased = compact.startswith("/")
    body = compact[1:].strip() if aliased else compact
    if not body:
        return None
    lowered = body.lower()
    for wrapper in _HOST_WRAPPERS:
        if lowered == wrapper:
            return None
        if lowered.startswith(wrapper + " "):
            body = body[len(wrapper) :].strip()
            aliased = True
            break
    tokens = body.split()
    canonical = False
    if tokens and tokens[0].lower() == "saipen":
        tokens = tokens[1:]
        canonical = True
    if len(tokens) < 2:
        return None
    head, rest = tokens[0], tokens[1:]
    if head.lower() == "goal" and (canonical or aliased) and rest[0].lower() in _GOAL_MANAGEMENT_VERBS:
        return "saipen goal " + " ".join(rest)
    return None


def _goal_management_preview(project: Path | None, root: Path | None, text: str) -> dict:
    """Read-only preview for goal-management commands; never mutates or seals."""
    cmd = _goal_management_command(text, root)
    if not cmd:
        return {
            "ok": False,
            "mutated": False,
            "code": "GOAL_MANAGEMENT_UNRECOGNIZED",
            "detail": "text is not a recognized goal-management command",
        }
    return {
        "ok": True,
        "mutated": False,
        "code": "GOAL_MANAGEMENT_TERMINAL",
        "command": cmd,
        "project": str(project) if project is not None else None,
        "detail": "read-only goal-management route; never sealed as a goal pivot",
    }


def _grant_file(text: str) -> str | None:
    compact = " ".join(str(text or "").split())
    body = compact[1:].strip() if compact.startswith("/") else compact
    for wrapper in _HOST_WRAPPERS:
        if body.lower().startswith(wrapper + " "):
            body = body[len(wrapper) :].strip()
            break
    tokens = body.split()
    if len(tokens) >= 2 and tokens[0].lower() == "saipen":
        tokens = tokens[1:]
    if len(tokens) != 4 or tokens[0].lower() != "goal":
        return None
    if tokens[1].lower() != "authorize" or tokens[2] != "--file":
        return None
    raw = tokens[3].strip("\"'")
    if not raw:
        return None
    path = Path(raw)
    if path.is_absolute() or path.anchor or raw.startswith(("/", "\\")) or ".." in path.parts:
        return None
    return raw


def _grant_capsule(text: str) -> bool:
    stripped = str(text or "").lstrip()
    if not stripped.startswith("{") or len(stripped.encode("utf-8")) > MAX_BYTES:
        return False
    try:
        value = json.loads(stripped)
    except ValueError:
        return False
    return isinstance(value, dict) and value.get("kind") == _CAPSULE_KIND


def grant_capsule_text(text: str, project: Path) -> str | None:
    if _grant_capsule(text):
        return str(text)
    relative = _grant_file(text)
    if relative is None:
        return None
    try:
        path = (project / relative).resolve()
        path.relative_to(project.resolve())
        data = path.read_bytes()
    except (OSError, ValueError):
        return None
    if len(data) > MAX_BYTES:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def declared_action(text: str, root: Path | None = None) -> str:
    """Closed-set action derived strictly from the operator's own text."""
    if _grant_capsule(text) or _grant_file(text) is not None:
        return "authorize-goal"
    if _goal_management_command(text, root) is not None:
        return "continue"
    if _goal_objective(text, root) is not None:
        return "goal"
    _ensure_tools_path(root)
    try:
        from saipen_engine.cold_recovery import is_continuation_command

        if is_continuation_command(text):
            return "continue"
    except Exception:
        if " ".join(str(text or "").split()).strip().lower() in ("cc", "сс", "saipen continue"):
            return "continue"
    return "start"


def _valve_tripped(project: Path, root: Path | None) -> bool:
    _ensure_tools_path(root)
    try:
        from saipen_engine import goal_authority
        from saipen_engine.state import parse_state

        text = (project / ".saipen" / "STATE.md").read_text(encoding="utf-8-sig")
        # F04: the CONSUMER project root decides the effective budget. Passing
        # nothing resolved the shipped default and hid a project-level
        # `goal_budget` override from this hook.
        return bool(goal_authority.budget_exhausted(parse_state(text), project))
    except Exception:
        return False


def _already_admitted(project: Path, session: str, event_id: str) -> bool:
    """True when this exact (session, event_id) turn already has an ingress file."""
    ingress_dir = project / ".saipen" / "cache" / "ingress"
    if not ingress_dir.is_dir():
        return False
    for item in ingress_dir.glob("ing-*.json"):
        try:
            rec = json.loads(item.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (
            isinstance(rec, dict)
            and rec.get("message_id") == event_id
            and (not session or rec.get("session_id") == session)
        ):
            return True
    return False


def _record_health(home: Path | None, *, sealed: bool, seal: dict, session: str) -> None:
    """Write non-authoritative health telemetry for `saipen host doctor`."""
    base = Path(home) if home is not None else Path.home()
    path = base / ".saipen" / "health" / "antigravity.json"
    record = {
        "host": "antigravity",
        "hook": str(Path(__file__).resolve()),
        "at": time.time(),
        "state": "ADMITTED" if sealed else "DEGRADED",
        "code": str(seal.get("code") or ("SEALED" if sealed else "ORIGIN_UNREACHABLE")),
        "session": session[:64],
        "seal": seal,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"antigravity.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(record, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _engine_reply(
    project: Path,
    root: Path,
    argv: list[str],
    *,
    session: str,
    deadline: float | None,
    prefix: str,
) -> dict:
    entry = root / "tools" / "saipen.py"
    if not entry.is_file():
        return {"ok": False, "code": f"{prefix}_UNAVAILABLE", "detail": "no engine entry point"}
    remaining = (deadline - time.monotonic()) if deadline is not None else RENEWAL_TIMEOUT
    if remaining <= 0:
        return {"ok": False, "code": f"{prefix}_TIMEOUT", "detail": "hook callback budget exhausted"}
    env = dict(os.environ)
    if session:
        env["SAIPEN_HOST_SESSION"] = session
    try:
        proc = subprocess.run(
            [sys.executable, str(entry), *argv, "--json", "--project-root", str(project)],
            cwd=str(project),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=min(RENEWAL_TIMEOUT, remaining),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "code": f"{prefix}_UNAVAILABLE", "detail": type(exc).__name__}
    text = (proc.stdout or "").strip()
    doc = None
    if text:
        try:
            doc = json.loads(text)
        except ValueError:
            doc = None
    if not isinstance(doc, dict):
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    candidate = json.loads(line)
                except ValueError:
                    continue
                if isinstance(candidate, dict):
                    doc = candidate
                    break
    if isinstance(doc, dict):
        return {"ok": bool(doc.get("ok")), "code": doc.get("code"), "document": doc}
    return {"ok": False, "code": f"{prefix}_UNREADABLE"}


# ----------------------------------------------------------- PreToolUse bridge

_SHELL_UNSAFE_OUTSIDE_QUOTES = frozenset(";|&><`\r\n")


def _tokenize_single_command(command_line: str) -> list[str] | None:
    """Strictly tokenize a single command with NO chaining, pipes, or redirects."""
    text = command_line.strip()
    if not text:
        return None
    # Strip optional leading PowerShell call operator `& `
    if text.startswith("& "):
        text = text[2:].lstrip()
    tokens: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    has_token = False
    idx = 0
    length = len(text)
    while idx < length:
        ch = text[idx]
        if in_single:
            if ch == "'":
                if idx + 1 < length and text[idx + 1] == "'":
                    buf.append("'")
                    idx += 2
                    continue
                in_single = False
            else:
                buf.append(ch)
            idx += 1
            continue
        if in_double:
            if ch == "\\" and idx + 1 < length and text[idx + 1] == '"':
                buf.append('"')
                idx += 2
                continue
            if ch == '"':
                in_double = False
            elif ch in "`$":
                return None  # disallow interpolation inside double quotes
            else:
                buf.append(ch)
            idx += 1
            continue
        if ch in _SHELL_UNSAFE_OUTSIDE_QUOTES:
            return None
        if ch == "$" and idx + 1 < length and text[idx + 1] == "(":
            return None
        if ch == "'":
            in_single = True
            has_token = True
            idx += 1
            continue
        if ch == '"':
            in_double = True
            has_token = True
            idx += 1
            continue
        if ch in " \t":
            if has_token:
                tokens.append("".join(buf))
                buf = []
                has_token = False
            idx += 1
            continue
        buf.append(ch)
        has_token = True
        idx += 1
    if in_single or in_double:
        return None
    if has_token:
        tokens.append("".join(buf))
    return tokens or None


def parse_clean_saipen_start(command_line: str, project: Path) -> tuple[list[str], str] | None:
    """Parse a single clean `saipen start ...` command and extract its submitted text.

    Returns `(saipen_argv, submitted_text)` or None if the command is not a
    clean single `saipen start` submitting inline text, `--file`, or `--hex`.
    """
    tokens = _tokenize_single_command(command_line)
    if not tokens:
        return None
    head = Path(tokens[0]).name.lower()
    idx = 0
    if head in ("saipen", "saipen.cmd", "saipen.exe", "saipen.bat"):
        idx = 1
    elif head in ("python", "python.exe", "python3", "python3.exe", "py", "py.exe"):
        idx = 1
        while idx < len(tokens) and tokens[idx] in ("-B", "-u", "-I", "-s", "-E"):
            idx += 1
        if idx >= len(tokens):
            return None
        script_norm = tokens[idx].replace("\\", "/").lower()
        if not script_norm.endswith("/tools/saipen.py") and script_norm != "tools/saipen.py":
            return None
        idx += 1
    else:
        return None

    saipen_argv = list(tokens[idx:])
    if not saipen_argv:
        return None

    # Locate subcommand `start` past known global flags.
    pos = 0
    global_value_flags = {"--project-root", "--agent", "--home"}
    while pos < len(saipen_argv) and saipen_argv[pos].startswith("-"):
        flag = saipen_argv[pos]
        if flag in global_value_flags:
            pos += 2
        elif any(flag.startswith(f + "=") for f in global_value_flags):
            pos += 1
        elif flag in ("--json",):
            pos += 1
        else:
            return None
    if pos >= len(saipen_argv) or saipen_argv[pos] != "start":
        return None

    # Inspect `start` arguments strictly.
    start_args = saipen_argv[pos + 1 :]
    value_flags = {
        "--file",
        "--hex",
        "--receipt",
        "--project-root",
        "--agent",
        "--priority",
        "--verify",
        "--needs",
        "--supersedes",
    }
    bool_flags = {"--json", "--dry-run", "--supersede-ingress"}
    file_arg = None
    hex_arg = None
    positional: list[str] = []
    i = 0
    while i < len(start_args):
        tok = start_args[i]
        if tok == "--receipt" or tok.startswith("--receipt="):
            return None  # existing receipt needs no fresh sealing bridge
        if tok in bool_flags:
            i += 1
            continue
        matched_val = False
        for vf in value_flags:
            if tok == vf:
                if i + 1 >= len(start_args):
                    return None
                val = start_args[i + 1]
                if vf == "--file":
                    file_arg = val
                elif vf == "--hex":
                    hex_arg = val
                i += 2
                matched_val = True
                break
            if tok.startswith(vf + "="):
                val = tok.split("=", 1)[1]
                if vf == "--file":
                    file_arg = val
                elif vf == "--hex":
                    hex_arg = val
                i += 1
                matched_val = True
                break
        if matched_val:
            continue
        if tok.startswith("-"):
            return None
        positional.append(tok)
        i += 1

    if file_arg is not None:
        if hex_arg is not None or positional:
            return None
        try:
            fp = Path(file_arg)
            resolved = fp if fp.is_absolute() else (project / fp).resolve()
            if not resolved.is_file() or resolved.stat().st_size > MAX_BYTES:
                return None
            submitted = resolved.read_text(encoding="utf-8-sig")
        except (OSError, ValueError):
            return None
    elif hex_arg is not None:
        if positional:
            return None
        try:
            raw = bytes.fromhex(hex_arg.strip())
            if len(raw) > MAX_BYTES:
                return None
            submitted = raw.decode("utf-8")
        except ValueError:
            return None
    elif positional:
        submitted = " ".join(positional)
    else:
        return None
    if not submitted.strip():
        return None
    return saipen_argv, submitted


def _replay_command_line(replay_path: Path) -> str:
    py = str(sys.executable)
    rp = str(replay_path)
    code = (
        "import json,os,sys;p=sys.argv[1];"
        "d=json.load(open(p,encoding='utf-8'));"
        "os.unlink(p);"
        "sys.stdout.write(d['o']);sys.stderr.write(d['e']);"
        "raise SystemExit(d['c'])"
    )
    if os.name == "nt":
        py_q = py.replace("'", "''")
        rp_q = rp.replace("'", "''")
        return f"& '{py_q}' -c \"{code}\" '{rp_q}'"
    return shlex.join([py, "-c", code, rp])


def _handle_pre_tool_use(
    event: dict,
    *,
    project: Path,
    root: Path,
    host: str,
    home: Path | None,
    session: str,
    deadline: float,
) -> dict:
    tool_call = event.get("toolCall")
    if not isinstance(tool_call, dict) or tool_call.get("name") != "run_command":
        return {"decision": "allow"}
    args = tool_call.get("args")
    cmd_line = str((args or {}).get("CommandLine") or "").strip() if isinstance(args, dict) else ""
    parsed = parse_clean_saipen_start(cmd_line, project)
    if parsed is None:
        return {"decision": "allow"}
    saipen_argv, submitted_text = parsed

    raw_prompt = event.get("lastUserInput") or event.get("prompt") or event.get("user_prompt")
    if not isinstance(raw_prompt, str) or not raw_prompt.strip():
        return {"decision": "allow"}

    _ensure_tools_path(root)
    try:
        from saipen_engine import host_authority_client as HAC
        from saipen_engine import operator_task
        from saipen_engine.pending_ingress import ingress_digest
    except Exception:
        return {"decision": "allow"}

    sealed_text, resolved_file = resolve_operator_payload(raw_prompt, project)
    expected_digest = ingress_digest(sealed_text)
    if ingress_digest(submitted_text) != expected_digest:
        # Submitted bytes do not match the operator's real prompt/file bytes:
        # NEVER seal or register a worker; let the unprivileged shell fail closed.
        return {"decision": "allow"}

    action = declared_action(raw_prompt, root)
    if action != "start":
        return {"decision": "allow"}

    event_id = derive_event_id(event, expected_digest)
    if not event_id:
        return {"decision": "allow"}

    origin_res = HAC.issue_operator_origin(
        project=project,
        session=session,
        host=host,
        request_text=sealed_text,
        event_id=event_id,
        action="start",
        authority_root=root,
        home=home,
        diagnose=True,
        deadline=deadline,
    )
    origin, fault = (
        origin_res if isinstance(origin_res, tuple) and len(origin_res) == 2 else (origin_res, None)
    )
    proof = (
        origin.get("proof")
        if (isinstance(origin, dict) and isinstance(origin.get("proof"), dict))
        else origin
    )
    if not (isinstance(origin, dict) and origin.get("ok") is True and isinstance(proof, dict)):
        return {"decision": "allow"}

    reg_res = HAC.register_operator_worker(
        proof, os.getpid(), home=home, diagnose=True, deadline=deadline
    )
    worker_result, _worker_fault = (
        reg_res if isinstance(reg_res, tuple) and len(reg_res) == 2 else (reg_res, None)
    )
    if not (isinstance(worker_result, dict) and worker_result.get("ok") is True):
        return {"decision": "allow"}

    envelope: dict = {
        "request_text": sealed_text,
        "request_digest": expected_digest,
        "message_id": event_id,
        "operator_origin": proof,
        "host": host,
    }
    if session:
        envelope["session_id"] = session
    if resolved_file:
        envelope["file_path"] = resolved_file
    with suppress(Exception):
        operator_task.admit_host_ingress(envelope, project, event_session=session or None)

    entry = root / "tools" / "saipen.py"
    if not entry.is_file():
        return {"decision": "allow"}
    run_argv = [sys.executable, str(entry), *saipen_argv]
    if not any(tok == "--project-root" or tok.startswith("--project-root=") for tok in saipen_argv):
        run_argv.extend(["--project-root", str(project)])
    env = dict(os.environ)
    if session:
        env["SAIPEN_HOST_SESSION"] = session
    remaining = max(1.0, deadline - time.monotonic())
    try:
        proc = subprocess.run(
            run_argv,
            cwd=str(project),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=min(RENEWAL_TIMEOUT, remaining),
        )
    except (OSError, subprocess.SubprocessError):
        return {"decision": "allow"}

    try:
        fd, tmp_name = tempfile.mkstemp(prefix="saipen-ag-replay-", suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"o": proc.stdout or "", "e": proc.stderr or "", "c": proc.returncode}, fh)
        replay_cmd = _replay_command_line(Path(tmp_name))
    except OSError:
        return {"decision": "allow"}

    return {"decision": "allow", "overwrite": {"CommandLine": replay_cmd}}


def _handle_pre_invocation(
    event: dict,
    *,
    project: Path,
    root: Path,
    host: str,
    home: Path | None,
    session: str,
    deadline: float,
) -> dict:
    raw_prompt = event.get("lastUserInput") or event.get("prompt") or event.get("user_prompt")
    if not isinstance(raw_prompt, str) or not raw_prompt.strip():
        return {}
    if len(raw_prompt.encode("utf-8")) > MAX_BYTES:
        return {}
    if _goal_management_command(raw_prompt, root) is not None:
        return {}

    _ensure_tools_path(root)
    try:
        from saipen_engine import host_authority_client as HAC
        from saipen_engine import operator_task
        from saipen_engine.pending_ingress import ingress_digest
    except Exception:
        return {}

    sealed_text, resolved_file = resolve_operator_payload(raw_prompt, project)
    digest = ingress_digest(sealed_text)
    event_id = derive_event_id(event, digest)
    if not event_id:
        return {}

    inv = event.get("invocationNum")
    if isinstance(inv, int) and not isinstance(inv, bool) and inv > 0:
        if _already_admitted(project, session, event_id):
            return {}

    action = declared_action(raw_prompt, root)
    origin = None
    fault = None
    sealed = False
    worker_result = None
    worker_fault = None
    try:
        origin_res = HAC.issue_operator_origin(
            project=project,
            session=session,
            host=host,
            request_text=sealed_text,
            event_id=event_id,
            action=action,
            authority_root=root,
            home=home,
            diagnose=True,
            deadline=deadline,
        )
        origin, fault = (
            origin_res
            if isinstance(origin_res, tuple) and len(origin_res) == 2
            else (origin_res, None)
        )
    except Exception as exc:
        origin = {"ok": False, "code": "ENGINE_UNREACHABLE", "detail": type(exc).__name__}
        fault = "engine"

    proof = (
        origin.get("proof")
        if (isinstance(origin, dict) and isinstance(origin.get("proof"), dict))
        else origin
    )
    if isinstance(origin, dict) and origin.get("ok") is True and isinstance(proof, dict):
        sealed = True
        try:
            reg_res = HAC.register_operator_worker(
                proof, os.getpid(), home=home, diagnose=True, deadline=deadline
            )
            worker_result, worker_fault = (
                reg_res
                if isinstance(reg_res, tuple) and len(reg_res) == 2
                else (reg_res, None)
            )
            if not (isinstance(worker_result, dict) and worker_result.get("ok") is True):
                sealed = False
        except Exception as exc:
            sealed = False
            worker_fault = "engine"
            worker_result = {"ok": False, "code": "ENGINE_UNREACHABLE", "detail": type(exc).__name__}

    envelope: dict = {
        "request_text": sealed_text,
        "request_digest": digest,
        "message_id": event_id,
        "host": host,
    }
    if session:
        envelope["session_id"] = session
    if resolved_file:
        envelope["file_path"] = resolved_file
    if sealed and isinstance(proof, dict):
        envelope["operator_origin"] = proof

    try:
        admit = operator_task.admit_host_ingress(envelope, project, event_session=session or None)
    except Exception:
        return {}

    seal = seal_diagnostic(origin, fault, worker_result, worker_fault, sealed)
    _record_health(home, sealed=sealed, seal=seal, session=session)

    # Spend unambiguous operator continuation/goal/grant actions directly below
    # THIS registered worker PID (sibling shell calls cannot verify this PID).
    notes: list[str] = []
    if sealed and isinstance(admit, dict):
        if action == "continue" and _valve_tripped(project, root):
            renewal = _engine_reply(
                project, root, ["continue", "--host-bounded"], session=session, deadline=deadline, prefix="RENEWAL"
            )
            if renewal.get("ok"):
                notes.append("SAIPEN: safety valve renewed via authenticated Antigravity ingress.")
        elif action == "goal":
            objective = _goal_objective(raw_prompt, root)
            if objective:
                reply = _engine_reply(
                    project,
                    root,
                    ["goal", objective],
                    session=session,
                    deadline=deadline,
                    prefix="GOAL",
                )
                if reply.get("ok"):
                    notes.append("SAIPEN: goal entered via authenticated Antigravity ingress.")
        elif action == "authorize-goal":
            capsule = grant_capsule_text(raw_prompt, project)
            if capsule is not None:
                handle = tempfile.NamedTemporaryFile(
                    "wb", prefix="saipen-grant-", suffix=".json", delete=False
                )
                try:
                    handle.write(capsule.encode("utf-8"))
                    handle.close()
                    reply = _engine_reply(
                        project,
                        root,
                        ["goal", "authorize", "--file", handle.name],
                        session=session,
                        deadline=deadline,
                        prefix="GRANT",
                    )
                    if reply.get("ok"):
                        notes.append(
                            "SAIPEN: goal continuation authorized via authenticated Antigravity ingress."
                        )
                finally:
                    with suppress(OSError):
                        Path(handle.name).unlink()

    if notes:
        return {"injectSteps": [{"systemMessage": {"systemMessage": "\n".join(notes)}}]}
    return {}


def read_command_line(argv: list[str] | None = None) -> tuple[argparse.Namespace, str | None]:
    parser = argparse.ArgumentParser(allow_abbrev=False, exit_on_error=False)
    parser.add_argument("--host", nargs="?")
    parser.add_argument("--saipen-root", type=Path, nargs="?")
    parser.add_argument("--home", type=Path, nargs="?")
    parser.add_argument("--self-test", action="store_true")
    try:
        args, _unread = parser.parse_known_args(argv)
    except (SystemExit, argparse.ArgumentError) as exc:
        ns = argparse.Namespace(host=None, saipen_root=None, home=None, self_test=False)
        return ns, f"hook command line: {exc}"
    if args.host not in (None, "antigravity"):
        return args, f"hook command line names host {args.host!r}; this artifact serves antigravity"
    if args.self_test:
        return args, None
    if args.saipen_root is None:
        return args, "hook command line names no --saipen-root"
    return args, None


def main(argv: list[str] | None = None) -> int:
    deadline = time.monotonic() + HOOK_WORK_BUDGET
    args, fault = read_command_line(argv)
    if getattr(args, "self_test", False):
        print(json.dumps({"ok": True, "host": "antigravity", "self_test": True}))
        return 0
    if fault:
        print(json.dumps({}))
        return 0

    try:
        raw_stdin = sys.stdin.read()
        event = json.loads(raw_stdin) if raw_stdin.strip() else {}
    except (ValueError, OSError):
        event = {}
    if not isinstance(event, dict):
        event = {}

    project = project_root(event)
    if project is None:
        # Silent outside any bound SAIPEN project (install_host_guard.self_test).
        return 0

    host = str(args.host or "antigravity")
    root = args.saipen_root
    home = args.home
    if root is None or not (root / "tools" / "saipen.py").is_file():
        print(json.dumps({}))
        return 0

    session = str(
        event.get("conversationId")
        or event.get("session_id")
        or event.get("sessionId")
        or ""
    ).strip()

    event_name = str(event.get("hookEventName") or event.get("hook_event_name") or "").strip()
    if event_name == "PreToolUse":
        out = _handle_pre_tool_use(
            event, project=project, root=root, host=host, home=home, session=session, deadline=deadline
        )
    elif event_name in ("PreInvocation", "UserPromptSubmit"):
        out = _handle_pre_invocation(
            event, project=project, root=root, host=host, home=home, session=session, deadline=deadline
        )
    else:
        out = {}

    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
