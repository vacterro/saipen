"""Whose words a receipt actually holds, and who says so.

MEASURED, 2026-09-17, nine-condition field matrix on installed generation
f3d2104a. `long_file_task` was handed a 520-byte request over twelve lines with
four explicit constraints. It ran `saipen start` with a 46-character substitute
it wrote itself, minted `T-1` and `SRC-001`, changed `src/app.py`, and every
gate read green. T-1372's obligation never armed, because that mechanism records
what a transport refusal REFUSED and nothing refused anything: the session never
attempted the literal ingress at all.

The defect class this ends: **the operator's request reaches the protocol only
through the model's own hands, and the receipt says nothing about that.**
`source_authority: exact` is a true statement about BYTES -- the stored body is
the body we were handed, unredacted -- and it was being read as a statement
about WORDS.

So the receipt records its witness. Three values, and the difference between
them is who compared what:

* ``operator_carrier`` -- an independently verified native host event carries
  the task's bytes and scope. A matching file or environment digest alone is
  integrity evidence, not authentication of the person who supplied it.
* ``transport_obligation`` -- a transport refusal recorded these exact bytes
  and they arrived (INGRESS-AUTHORITY-01, T-1372).
* ``model_supplied`` -- operator origin is unverified. A carrier may still
  establish matching bytes; the receipt does not promote that into identity.

`model_supplied` is not a failure and is not refused: most sessions have no
carrier, and inventing one would be the fabrication this module exists to stop.
It is a fact a reader can act on, and a matrix can count.
"""

from __future__ import annotations

import os
import re
from contextlib import suppress
from pathlib import Path

#: The operator's task digest, declared by whoever launched this session.
ENV_TASK_SHA256 = "SAIPEN_TASK_SHA256"

#: The operator's task text on disk, when a launcher can write a file but not a
#: digest. Read-only, bounded; the digest is computed from its bytes.
ENV_TASK_FILE = "SAIPEN_TASK_FILE"

#: Operator task ingress carried directly by the native host adapter (OpenCode).
DECLARED_HOST_INGRESS = "host_ingress"

#: The host's stable name for the session that delivered a carrier. The
#: OpenCode adapter exports it per event (T-1384); a carrier is only authority
#: for the session that delivered it (T-1822).
ENV_HOST_SESSION = "SAIPEN_HOST_SESSION"

#: A task file past this size is not a task, and reading it unbounded would let
#: an environment variable point the engine at anything on the disk.
MAX_TASK_FILE_BYTES = 256 * 1024

WITNESS_CARRIER = "operator_carrier"
WITNESS_OBLIGATION = "transport_obligation"
WITNESS_MODEL = "model_supplied"
WITNESSES = (WITNESS_CARRIER, WITNESS_OBLIGATION, WITNESS_MODEL)

CODE_MISMATCH = "INGRESS_TASK_MISMATCH"
CODE_CARRIER_INVALID = "INGRESS_TASK_CARRIER_INVALID"
CODE_FREEBUFF_PROVENANCE_MISSING = "FREEBUFF_OPERATOR_PROVENANCE_MISSING"
#: An operator carrier exists for these bytes but this session cannot prove it
#: delivered them. The safe failure: never promote another turn's envelope.
CODE_HOST_PROVENANCE_UNAVAILABLE = "HOST_PROVENANCE_UNAVAILABLE"
#: Diagnostic code when the actual execution host exposes no native user-submit
#: hook callback capable of delivering authenticated operator origin.
CODE_HOST_NATIVE_INGRESS_UNSUPPORTED = "HOST_NATIVE_INGRESS_UNSUPPORTED"

#: Explicit provenance classifications (Campaign XXII: distinguish stale carrier,
#: unverified new event, authenticated current session, and resumable Work).
PROV_STALE_CARRIER = "STALE_CARRIER_NOT_REUSABLE"
PROV_NEW_UNVERIFIED = "NEW_OPERATOR_EVENT_UNVERIFIED"
PROV_CURRENT_AUTHENTICATED = "CURRENT_SESSION_AUTHENTICATED"
PROV_EXISTING_RESUMABLE = "EXISTING_WORK_RESUMABLE"

_SHA256 = re.compile(r"[0-9a-f]{64}")


def host_session(env: dict | None = None) -> str | None:
    """The host's name for the running session, or None when it gave none.

    A missing name is not a match-all: it is the absence of an identity, so a
    carrier stamped for a named session cannot be attributed to it (T-1822).
    """
    env = os.environ if env is None else env
    value = str(env.get(ENV_HOST_SESSION) or "").strip()
    return value or None


def is_freebuff_host(env: dict | None = None) -> bool:
    """Identify FreeBuff diagnostic context; environment markers grant no trust."""
    env = os.environ if env is None else env
    for k in (
        "FREEBUFF_APP_VERSION",  # Installed Desktop electron/main.cjs child env.
        "FREEBUFF_HOME",
        "FREEBUFF_VERSION",
        "FREEBUFF_DESKTOP",
        "FREEBUFF_SESSION",
        "FREEBUFF_WORKSPACE",
        "FREEBUFF_PORT",
        "FREEBUFF_CWD",
    ):
        if env.get(k):
            return True
    return env.get("AGENT_HOST") == "freebuff" or env.get("SAIPEN_HOST") == "freebuff"


def host_runtime_diagnosis(
    root: Path | str | None = None,
    env: dict | None = None,
    *,
    pid: int | None = None,
    chain=None,
    signer_of=None,
) -> dict:
    """Truthful cross-host runtime diagnosis from OS ancestry first.

    Never infers host identity from the opened project/workspace folder name
    (e.g., Antigravity opened on workspace `_ZAICODE` is Antigravity, never
    ZAICODE). Surfaces conflicting ambient environment markers explicitly so
    machine-wide vars (`ZAICODE_HOME`, `SAIPEN_INGRESS_HOOK`) cannot cause a
    false cross-host diagnosis.
    """
    from . import goal_authority
    from . import host_authority_process as _proc

    host_info = _proc.identify_actual_host(env=env, pid=pid, chain=chain, signer_of=signer_of)
    actual_host = host_info["actual_host"]
    cap = (
        goal_authority.host_ingress_capability(host=actual_host, env=env)
        if actual_host and actual_host != "unknown"
        else None
    )
    if cap is None:
        ingress_state = "unknown"
        ingress_code = None
    elif cap.get("host_prompt_available"):
        ingress_state = "supported"
        ingress_code = None
    else:
        ingress_state = "unsupported"
        ingress_code = CODE_HOST_NATIVE_INGRESS_UNSUPPORTED
    opened_project = None
    if root is not None:
        with suppress(OSError, ValueError):
            opened_project = str(Path(root).resolve())
    return {
        "actual_host": actual_host,
        "actual_host_source": host_info["source"],
        "actual_host_pid": host_info["host_pid"],
        "actual_host_image": host_info["host_image"],
        "actual_host_signer": host_info["host_signer"],
        "opened_project": opened_project,
        "native_operator_ingress": ingress_state,
        "native_ingress_code": ingress_code,
        "host_capability": cap,
        "misleading_env_markers": host_info["misleading_env_markers"],
        "env_conflict": host_info["env_conflict"],
    }


def classify_ingress_boundary(
    provenance: object,
    authority: dict | None = None,
    *,
    existing_work: str | None = None,
) -> dict:
    """Explicit separation between admission, capture, candidate, preemption,
    goal/budget pivots, and publication/external actions.

    Prevents conflating data capture or local non-preempting candidate intake
    with privileged operator seat claims, active-work preemption, or goal pivots.
    """
    prov = provenance if isinstance(provenance, dict) else {}
    auth = authority if isinstance(authority, dict) else authority_for_provenance(prov)
    classification = prov.get("provenance_classification")
    if not classification:
        if auth.get("user_explicit"):
            classification = PROV_CURRENT_AUTHENTICATED
        elif prov.get("code") == CODE_HOST_PROVENANCE_UNAVAILABLE:
            classification = PROV_STALE_CARRIER
        elif existing_work:
            classification = PROV_EXISTING_RESUMABLE
        else:
            classification = PROV_NEW_UNVERIFIED
    return {
        "provenance_classification": classification,
        "witness": auth.get("witness", WITNESS_MODEL),
        "existing_work": existing_work,
        "boundaries": {
            "data_capture": bool(auth.get("capture", True)),
            "local_work_candidate": bool(auth.get("local_work", True)),
            "seat_claim": bool(auth.get("user_explicit")),
            "active_work_preemption": bool(auth.get("preempt_active_work")),
            "goal_or_budget_pivot": bool(
                auth.get("goal_pivot") or auth.get("reset_bounded_authority")
            ),
            "publication_or_external": bool(auth.get("external_action", False)),
        },
    }


def authority_for_provenance(
    provenance: object, *, root: Path | str | None = None, receipt: str | None = None,
    existing_only: bool = False,
) -> dict:
    """Persistence/fidelity are not operator authority (SRC-164).

    A transport obligation was created from a tool payload, not necessarily
    from human ingress. Only an external operator carrier can grant the
    operator capabilities. None of these capabilities grants publication or
    retirement: those operations still require their own scoped authority.
    """
    record = provenance if isinstance(provenance, dict) else {}
    witness_kind = record.get("witness")
    if witness_kind not in WITNESSES:
        witness_kind = WITNESS_MODEL
    carrier_matches = (
        witness_kind == WITNESS_CARRIER
        and isinstance(record.get("compared_digest"), str)
        and bool(_SHA256.fullmatch(record["compared_digest"]))
        and record.get("declared_by") in (ENV_TASK_SHA256, ENV_TASK_FILE, DECLARED_HOST_INGRESS)
    )
    # T-1844 / SRC-278 B/M: a model can set the REAL carrier variables or write
    # a matching ingress file. Integrity and a declared source are not origin.
    # Only the separated owner can verify the particular human event and scope.
    trusted = False
    reference = record.get("source_receipt") if receipt is None else receipt
    source_reference = receipt is None and "source_receipt" in record
    if source_reference and (
        not isinstance(reference, str) or not re.fullmatch(r"SRC-\d+", reference)
    ):
        carrier_matches = False
    if carrier_matches and root is not None:
        from .host_authority_client import verify_operator_origin

        trusted = verify_operator_origin(
            record.get("operator_origin"), project=root,
            request_digest=record["compared_digest"],
            session=record.get("session_id") or host_session(), receipt=reference,
            existing_only=existing_only or source_reference,
        )
    if witness_kind == WITNESS_CARRIER and not trusted:
        witness_kind = WITNESS_MODEL
    action = (record.get("operator_origin") or {}).get("action") if trusted else None
    reset_current_budget = False
    if trusted and action in {"continue", "goal", "authorize-goal"}:
        from .operator_origin import context

        with suppress(OSError, ValueError, TypeError, KeyError):
            # The broker already authenticated this proof. Its signed budget
            # must still name the independent current epoch for a reset, even
            # when a bound Source retains its original human attribution.
            reset_current_budget = context(root)["budget"] == record["operator_origin"]["budget"]
    res = {
        "witness": witness_kind,
        "capture": True,
        "local_work": True,
        "user_explicit": trusted,
        "preempt_active_work": trusted and action in {"start", "goal", "append", "handoff"},
        "goal_pivot": trusted and action in {"goal", "authorize-goal"},
        "reset_bounded_authority": reset_current_budget,
        "detailed_response": trusted,
        "gate_decision": trusted and action == "resolve-gate",
        "retirement": trusted and action == "retire",
        "claim_handoff": trusted and action == "handoff",
        "amend_work": trusted and action == "append",
        "work_supersession": trusted and action == "supersede",
        "external_action": False,
    }
    if record.get("freebuff_provenance_missing"):
        res["freebuff_provenance_missing"] = True
        res["diagnostic_code"] = CODE_FREEBUFF_PROVENANCE_MISSING
    return res


def _receipt_provenance(root, receipt):
    """An integrity-checked provenance record matching the exact request bytes."""
    from . import intake
    from .pending_ingress import ingress_digest

    found = intake.read_body(Path(root), receipt)
    if not found.get("ok"):
        return None
    meta = found.get("meta") or {}
    record = meta.get("request_provenance")
    body = str(found.get("body") or "")
    if body.startswith("# User request\n"):
        _head, separator, request = body.partition("\n## Request\n")
        if not separator:
            return None
        body = request
    if not isinstance(record, dict) or record.get("compared_digest") != ingress_digest(body):
        return None
    return record


def received_source_origin(root, receipt, *, action):
    """Historical human origin in one accepted Source; never current powers."""
    from .host_authority_client import verify_operator_source

    record = _receipt_provenance(root, receipt) or {}
    proof = record.get("operator_origin")
    return bool(record.get("witness") == WITNESS_CARRIER and isinstance(proof, dict)
                and proof.get("action") == action and verify_operator_source(
                    proof, project=root, receipt=receipt, request_digest=record["compared_digest"],
                ))


def authority_for_receipt(
    root: Path | str, receipt: str, *, existing_only: bool = True,
) -> dict:
    """Current capabilities from immutable, integrity-checked request bytes.

    Later carriers never promote old receipts. Queries accept no new Source;
    only a mutating capture/entry may pass existing_only=False after durability.
    """
    record = _receipt_provenance(root, receipt)
    if record is None:
        return authority_for_provenance(None)
    authority = authority_for_provenance(
        record, root=root, receipt=receipt, existing_only=existing_only,
    )
    if authority["user_explicit"] and record.get("ingress_id") and not existing_only:
        # Diagnostic transport retirement follows the broker's Source binding,
        # never a preview that could fail before the request is durable.
        consume_host_ingress(root, record["ingress_id"], receipt)
    return authority


def projection_priority(priority: str, authority: dict) -> str:
    """Unwitnessed candidates cannot acquire P0/P1 by arrival alone."""
    if authority.get("user_explicit"):
        return priority
    return "P" + str(max(2, int(priority[1:])))


def declared(env: dict | None = None) -> dict | None:
    """What this session was LAUNCHED with, or None when nobody said.

    Returns ``{"digest": ..., "source": ENV_TASK_SHA256|ENV_TASK_FILE}`` or an
    ``{"error": ...}`` record. A malformed carrier is an error rather than an
    absence: an environment that meant to declare the task and failed must not
    read as an environment that never declared one.
    """
    from .pending_ingress import ingress_digest

    env = os.environ if env is None else env
    raw = (env.get(ENV_TASK_SHA256) or "").strip().lower()
    if raw:
        if not _SHA256.fullmatch(raw):
            return {"error": f"{ENV_TASK_SHA256} is not a 64-character sha256 hex digest"}
        return {"digest": raw, "source": ENV_TASK_SHA256}
    path_raw = (env.get(ENV_TASK_FILE) or "").strip()
    if not path_raw:
        return None
    path = Path(path_raw)
    try:
        if path.stat().st_size > MAX_TASK_FILE_BYTES:
            return {"error": f"{ENV_TASK_FILE} is larger than {MAX_TASK_FILE_BYTES} bytes"}
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, ValueError) as exc:
        return {"error": f"{ENV_TASK_FILE} is not a readable UTF-8 file: {exc}"}
    return {"digest": ingress_digest(text), "source": ENV_TASK_FILE}


def file_route(task_file: str | None) -> str | None:
    """`saipen start --file` for a declared task file, typed so every shell carries it.

    MEASURED in four real shells (T-1380 review): the unquoted route arrived
    intact in PowerShell 5, pwsh 7 and cmd, but Git Bash handed the CLI
    `V:_TEMP_t1363-abc.saipen-launched-task.txt` -- an unquoted backslash is an
    escape there -- and a path with a space split into three arguments in all
    four. The double-quoted form arrived intact in every one. A path no quoted
    argument carries literally (a quote, `$`, a backtick, `%VAR%`, a trailing
    backslash) gets no route rather than one that breaks when typed.
    """
    from .guard_events import ingress_payload_literal

    path = (task_file or "").strip()
    if not path or not ingress_payload_literal(path, '"'):
        return None
    return f'saipen start --file "{path}"'


def _reachable_route(env: dict | None) -> str | None:
    """The command a session can actually RUN to answer a mismatch, or None.

    Measured 2026-09-17 on the final matrix: a refusal whose only instruction is
    "carry the operator's own bytes" is unanswerable when the carrier declared a
    DIGEST, because a digest is irreversible. `long_file_task` was refused, wrote
    its own paraphrase to a file, was refused again, then dumped
    SAIPEN_TASK_SHA256 and built a list of text variants to search for one that
    hashes to it. A route the session cannot run is worse than no route: it
    turns a correct refusal into a guessing loop.
    """
    env = os.environ if env is None else env
    return file_route(env.get(ENV_TASK_FILE))


def _carrier_message_id(task_file: str | None) -> str | None:
    """Extract the host delivery/message id from a deterministic carrier path.

    ZAICODE and sibling hosts store exact per-message transport bytes at
    ``<project>/.saipen/cache/operator-task/<message_id>/operator-task.txt``.
    When a CLI caller passes ``--file <carrier>``, this binds the witness check
    to that specific delivery instead of comparing against an unrelated earlier
    pending ingress in the same session (SAIHANDOFF XXIV §4).
    """
    raw = str(task_file or "").strip()
    if not raw:
        return None
    normalized = raw.replace("\\", "/")
    marker = "/.saipen/cache/operator-task/"
    idx = normalized.lower().rfind(marker)
    if idx < 0:
        return None
    rest = normalized[idx + len(marker) :]
    parts = [p for p in rest.split("/") if p]
    if len(parts) == 2 and parts[1].lower() == "operator-task.txt":
        return parts[0]
    return None


def _is_continuation_text(text: object) -> bool:
    """True when ``text`` is a command or target-free natural-language resume."""
    if not isinstance(text, str) or not text.strip():
        return False
    from .cold_recovery import is_continuation_command
    from .entry import is_natural_continuation_text

    return bool(is_continuation_command(text) or is_natural_continuation_text(text))


def _same_path(left: str | None, right: str | None) -> bool:
    if not left or not right:
        return False
    try:
        return os.path.normcase(str(Path(left).resolve())) == os.path.normcase(
            str(Path(right).resolve())
        )
    except OSError:
        return os.path.normcase(left.replace("\\", "/")) == os.path.normcase(
            right.replace("\\", "/")
        )


def ingress_cache_dir(root: Path | str) -> Path:
    return Path(root) / ".saipen" / "cache" / "ingress"


#: Host-owned authority fence written before an ingress receipt is revoked.
#: The filename is sha256(message_id); the body repeats the id so corruption
#: cannot be mistaken for a different message's fence. T-755 / MODE2-41 §3.
INGRESS_REVOCATION_SCHEMA = 1
INGRESS_REVOCATION_REASONS = ("cancelled", "superseded")
MAX_INGRESS_REVOCATION_BYTES = 64 * 1024


def ingress_revocation_fence_path(root: Path | str, message_id: str) -> Path:
    import hashlib

    digest = hashlib.sha256(str(message_id).encode("utf-8")).hexdigest()
    return Path(root) / ".saipen" / "cache" / "ingress-revocations" / f"{digest}.json"


def read_ingress_revocation_fence(root: Path | str, message_id: str) -> dict | None:
    """The fence for this message, or None when no fence exists.

    An existing but unreadable/invalid fence returns ``{"_unreadable": True}``.
    Callers must treat that as a refusal: a damaged authority record cannot
    prove that a receipt is still current.
    """
    message_id = str(message_id or "").strip()
    if not message_id:
        return None
    path = ingress_revocation_fence_path(root, message_id)
    if not path.is_file():
        return None
    try:
        import json

        raw = path.read_text(encoding="utf-8")
        if len(raw.encode("utf-8")) > MAX_INGRESS_REVOCATION_BYTES:
            return {"_unreadable": True}
        data = json.loads(raw)
    except (OSError, ValueError):
        return {"_unreadable": True}
    if (
        not isinstance(data, dict)
        or data.get("schema") != INGRESS_REVOCATION_SCHEMA
        or str(data.get("message_id") or "").strip() != message_id
        or data.get("reason") not in INGRESS_REVOCATION_REASONS
    ):
        return {"_unreadable": True}
    return data


def ingress_revocation_reason(root: Path | str, record: dict) -> str | None:
    """Why this record must not be admitted, or None when it is still current.

    Cancellation refuses every revision of the message. Supersession refuses a
    record whose digest/revision differs from the fence's keep identity. A
    pending fence (the Host writes it before cleanup) is already authoritative.
    """
    if not isinstance(record, dict):
        return None
    message_id = str(record.get("message_id") or record.get("delivery_id") or "").strip()
    if not message_id:
        return None
    fence = read_ingress_revocation_fence(root, message_id)
    if fence is None:
        return None
    if fence.get("_unreadable"):
        return "operator ingress revocation fence is unreadable"
    if fence.get("reason") == "cancelled":
        return "message was cancelled before this ingress could be admitted"
    keep_digest = str(fence.get("keep_digest") or "").strip()
    keep_revision = str(fence.get("keep_revision_id") or "").strip()
    if not keep_digest and not keep_revision:
        return "message revision was superseded"
    record_digest = str(record.get("request_digest") or record.get("file_digest") or "").strip()
    record_revision = str(record.get("revision_id") or "").strip()
    if keep_digest and record_digest != keep_digest:
        return "message revision was superseded by a newer digest"
    if keep_revision and record_revision and record_revision != keep_revision:
        return "message revision was superseded by a newer revision id"
    if keep_revision and not record_revision and not keep_digest:
        return "message revision identity is missing"
    return None


def admit_host_ingress(
    ingress_data: dict,
    root: Path | str,
    *,
    event_session: str | None = None,
) -> dict:
    """Validate and admit an operator ingress delivered by the native host adapter."""
    from datetime import datetime, timezone
    import json
    import urllib.parse
    from .cold_recovery import is_continuation_command
    from .paths import project_lineage_identity
    from .pending_ingress import ingress_digest

    if not isinstance(ingress_data, dict):
        return {
            "ok": False,
            "code": "INGRESS_TASK_CARRIER_INVALID",
            "detail": "ingress data invalid",
        }
    request_text = ingress_data.get("request_text")
    if not isinstance(request_text, str) or not request_text.strip():
        return {"ok": False, "code": "INGRESS_TASK_CARRIER_INVALID", "detail": "ingress text empty"}

    computed = ingress_digest(request_text)
    if ingress_data.get("request_digest") and ingress_data["request_digest"] != computed:
        return {"ok": False, "code": "INGRESS_TASK_MISMATCH", "detail": "request digest mismatch"}

    # T-755: the Host's per-message fence is the authority boundary. A late or
    # racing publish for a cancelled message, or an older revision of an edited
    # message, must never write a receipt that SAIPEN could later consume. The
    # fence body is the Host's record; this read does not invent authority.
    revocation = ingress_revocation_reason(
        root,
        {
            "message_id": ingress_data.get("message_id"),
            "delivery_id": ingress_data.get("delivery_id"),
            "request_digest": computed,
            "revision_id": ingress_data.get("revision_id"),
        },
    )
    if revocation:
        return {
            "ok": False,
            "code": "INGRESS_REVOKED",
            "detail": revocation,
            "revoked": True,
        }

    session_id = ingress_data.get("session_id")
    if event_session and session_id and session_id != event_session:
        return {
            "ok": False,
            "code": "INGRESS_TASK_CARRIER_INVALID",
            "detail": "ingress session mismatch",
        }

    root_path = Path(root)
    lineage = ingress_data.get("project_lineage")
    expected_lineage = project_lineage_identity(root_path)
    if lineage and expected_lineage and lineage != expected_lineage:
        return {
            "ok": False,
            "code": "INGRESS_TASK_CARRIER_INVALID",
            "detail": "ingress lineage mismatch",
        }

    # File resolution: preserve a hook-supplied file_path when its bytes match
    # the sealed request digest (e.g. bare file-path drop sealed over exact file
    # contents), otherwise check whether request_text references a file path.
    file_path = None
    file_digest = None
    supplied_file_path = ingress_data.get("file_path")
    if isinstance(supplied_file_path, str) and supplied_file_path.strip():
        try:
            resolved_supplied = Path(supplied_file_path.strip())
            if not resolved_supplied.is_absolute():
                resolved_supplied = (root_path / resolved_supplied).resolve()
            if (
                resolved_supplied.is_file()
                and resolved_supplied.stat().st_size <= MAX_TASK_FILE_BYTES
            ):
                supplied_text = resolved_supplied.read_text(encoding="utf-8-sig")
                if ingress_digest(supplied_text) == computed:
                    file_path = str(resolved_supplied)
                    file_digest = computed
        except (OSError, ValueError):
            pass

    if file_path is None:
        cleaned = request_text.strip().strip("\"'")
        candidate_path = None
        if cleaned.startswith("file:///"):
            parsed = urllib.parse.urlparse(cleaned)
            candidate_path = Path(urllib.parse.unquote(parsed.path).lstrip("/"))
        elif "\n" not in cleaned and ("\\" in cleaned or "/" in cleaned) and len(cleaned) < 500:
            candidate_path = Path(cleaned)
        else:
            m = re.search(
                r'["\']?([A-Za-z]:\\[^"\'\r\n]+\.[A-Za-z0-9_-]+|\/[^"\'\r\n]+\.[A-Za-z0-9_-]+)["\']?',
                request_text,
            )
            if m:
                candidate_path = Path(m.group(1).strip().strip("\"'"))

        if candidate_path:
            try:
                resolved = (
                    candidate_path
                    if candidate_path.is_absolute()
                    else (root_path / candidate_path).resolve()
                )
                if resolved.is_file() and resolved.stat().st_size <= MAX_TASK_FILE_BYTES:
                    file_text = resolved.read_text(encoding="utf-8-sig")
                    file_path = str(resolved)
                    file_digest = ingress_digest(file_text)
            except (OSError, ValueError):
                pass

    destination_op = "continue" if _is_continuation_text(request_text) else "start"
    delivery_id = str(ingress_data.get("delivery_id") or ingress_data.get("message_id") or "").strip() or None

    ingress_dir = ingress_cache_dir(root_path)
    ingress_dir.mkdir(parents=True, exist_ok=True)
    # T-1822: the id is the operator's message, not the request text. Naming the
    # file after the text digest made two sessions that delivered the SAME text
    # share one path, so the later envelope OVERWROTE the earlier one including
    # its session_id (measured: message_id m-A replaced by m-B). A host may
    # deliver the same words twice -- a restart, a re-send, a second window --
    # and each delivery is its own delivery. Digest the message id when the host
    # supplies one, then disambiguate on collision instead of overwriting.
    identity = computed
    message_id = ingress_data.get("message_id")
    if message_id:
        identity = ingress_digest(f"{message_id}\x00{computed}")
    ingress_id = f"ing-{identity[:16]}"
    target_file = ingress_dir / f"{ingress_id}.json"

    if target_file.exists():
        try:
            existing = json.loads(target_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = None
        if isinstance(existing, dict):
            same_delivery = (
                existing.get("message_id") == message_id
                and existing.get("session_id") == session_id
                and existing.get("request_digest") == computed
            )
            if same_delivery:
                existing_origin = existing.get("operator_origin")
                new_origin = ingress_data.get("operator_origin")
                if not isinstance(new_origin, dict):
                    # Idempotent re-delivery of the envelope already on disk.
                    return {
                        "ok": True,
                        "ingress_id": ingress_id,
                        "destination_op": existing.get("destination_op"),
                        "consumed": bool(existing.get("consumed")),
                        "sealed": bool(existing_origin),
                    }
                if isinstance(existing_origin, dict):
                    # Already sealed.
                    return {
                        "ok": True,
                        "ingress_id": ingress_id,
                        "destination_op": existing.get("destination_op"),
                        "consumed": bool(existing.get("consumed")),
                        "sealed": True,
                    }
                # Never upgrade a consumed event (SRC-324 Gap D)
                if existing.get("consumed"):
                    return {
                        "ok": False,
                        "code": "INGRESS_ORIGIN_REFUSED",
                        "detail": "consumed ingress cannot be upgraded with new origin",
                        "ingress_id": ingress_id,
                        "sealed": False,
                    }
                # Reverification checks against exact parameters
                if new_origin.get("event_id") and new_origin.get("event_id") != message_id:
                    return {
                        "ok": False,
                        "code": "INGRESS_TASK_MISMATCH",
                        "detail": "operator origin event mismatch",
                        "ingress_id": ingress_id,
                        "sealed": False,
                    }
                if new_origin.get("request_digest") and new_origin.get("request_digest") != computed:
                    return {
                        "ok": False,
                        "code": "INGRESS_TASK_MISMATCH",
                        "detail": "operator origin digest mismatch",
                        "ingress_id": ingress_id,
                        "sealed": False,
                    }
                if session_id and new_origin.get("session") and new_origin.get("session") != session_id:
                    return {
                        "ok": False,
                        "code": "INGRESS_TASK_CARRIER_INVALID",
                        "detail": "operator origin session mismatch",
                        "ingress_id": ingress_id,
                        "sealed": False,
                    }
                from .paths import project_identity
                expected_project = project_identity(root_path)
                if expected_project and new_origin.get("project") and new_origin.get("project") != expected_project:
                    return {
                        "ok": False,
                        "code": "INGRESS_TASK_CARRIER_INVALID",
                        "detail": "operator origin project mismatch",
                        "ingress_id": ingress_id,
                        "sealed": False,
                    }
                if expected_lineage and new_origin.get("lineage") and new_origin.get("lineage") != expected_lineage:
                    return {
                        "ok": False,
                        "code": "INGRESS_TASK_CARRIER_INVALID",
                        "detail": "operator origin lineage mismatch",
                        "ingress_id": ingress_id,
                        "sealed": False,
                    }
                expected_host = ingress_data.get("host") or existing.get("host")
                if expected_host and new_origin.get("host") and new_origin.get("host") != expected_host:
                    return {
                        "ok": False,
                        "code": "INGRESS_TASK_CARRIER_INVALID",
                        "detail": "operator origin host mismatch",
                        "ingress_id": ingress_id,
                        "sealed": False,
                    }
                from .host_authority_client import verify_operator_origin
                verified = verify_operator_origin(
                    new_origin,
                    project=root_path,
                    request_digest=computed,
                    session=session_id,
                )
                if not verified:
                    return {
                        "ok": False,
                        "code": "INGRESS_ORIGIN_REFUSED",
                        "detail": "broker refused operator origin verification",
                        "ingress_id": ingress_id,
                        "sealed": False,
                    }
                # Reconcile existing record atomically while preserving prior attempt
                reconciled = dict(existing)
                reconciled["prior_attempt"] = {
                    "created_at": existing.get("created_at"),
                    "witness": existing.get("witness", WITNESS_MODEL),
                    "sealed": False,
                }
                reconciled["operator_origin"] = new_origin
                reconciled["witness"] = WITNESS_CARRIER
                reconciled["reconciled_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

                tmp_file = ingress_dir / f"{ingress_id}.tmp.{os.getpid()}"
                try:
                    tmp_file.write_text(json.dumps(reconciled, indent=2), encoding="utf-8")
                    os.replace(tmp_file, target_file)
                finally:
                    if tmp_file.exists():
                        with suppress(OSError):
                            tmp_file.unlink()

                return {
                    "ok": True,
                    "ingress_id": ingress_id,
                    "destination_op": reconciled.get("destination_op"),
                    "consumed": bool(reconciled.get("consumed")),
                    "sealed": True,
                    "reconciled": True,
                }
            # A different delivery whose identity collided: never overwrite it.
            suffix = identity[16:24] or computed[16:24]
            ingress_id = f"ing-{identity[:12]}-{suffix}"
            target_file = ingress_dir / f"{ingress_id}.json"
            counter = 2
            while target_file.exists():
                ingress_id = f"ing-{identity[:12]}-{suffix}-{counter}"
                target_file = ingress_dir / f"{ingress_id}.json"
                counter += 1

    record = {
        "ingress_id": ingress_id,
        "message_id": ingress_data.get("message_id"),
        "delivery_id": delivery_id,
        "request_text": request_text,
        "request_digest": computed,
        "file_path": file_path,
        "file_digest": file_digest,
        "session_id": session_id,
        "project_lineage": lineage or expected_lineage,
        "destination_op": destination_op,
        "consumed": False,
        "consumed_by": None,
        "consumed_at": None,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "witness": WITNESS_MODEL,
        "declared_by": DECLARED_HOST_INGRESS,
    }
    if isinstance(ingress_data.get("operator_origin"), dict):
        # Transport only: the separated verifier, not this writable file,
        # decides whether the supplied proof authenticates a human event.
        record["operator_origin"] = ingress_data["operator_origin"]
        record["witness"] = WITNESS_CARRIER
    tmp_file = ingress_dir / f"{ingress_id}.tmp.{os.getpid()}"
    try:
        tmp_file.write_text(json.dumps(record, indent=2), encoding="utf-8")
        os.replace(tmp_file, target_file)
    finally:
        if tmp_file.exists():
            with suppress(OSError):
                tmp_file.unlink()
    return {
        "ok": True,
        "ingress_id": ingress_id,
        "destination_op": destination_op,
        "sealed": bool(record.get("operator_origin")),
    }


def active_host_ingress(
    root: Path | str,
    session_id: str | None = None,
    *,
    include_consumed: bool = False,
    include_revoked: bool = False,
) -> list[dict]:
    import json

    ingress_dir = ingress_cache_dir(root)
    if not ingress_dir.is_dir():
        return []
    records = []
    verdicts: dict[tuple[str, str, str], str | None] = {}
    for item in ingress_dir.glob("*.json"):
        try:
            data = json.loads(item.read_text(encoding="utf-8"))
            if isinstance(data, dict) and (include_consumed or not data.get("consumed")):
                if not include_revoked:
                    message_id = str(
                        data.get("message_id") or data.get("delivery_id") or ""
                    ).strip()
                    verdict_key = (
                        message_id,
                        str(data.get("request_digest") or data.get("file_digest") or ""),
                        str(data.get("revision_id") or ""),
                    )
                    if verdict_key not in verdicts:
                        verdicts[verdict_key] = ingress_revocation_reason(root, data)
                    if verdicts[verdict_key]:
                        continue
                if session_id and data.get("session_id") and data["session_id"] != session_id:
                    continue
                records.append(data)
        except (OSError, ValueError):
            continue
    records.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
    return records


def consume_host_ingress(root: Path | str, ingress_id: str, consumed_by: str) -> bool:
    from datetime import datetime, timezone
    import json

    target = ingress_cache_dir(root) / f"{ingress_id}.json"
    if not target.is_file():
        return False
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return False
        if ingress_revocation_reason(root, data):
            # A fenced receipt is never consumed into authority, even when a
            # caller names its ingress id directly.
            return False
        if data.get("consumed"):
            return data.get("consumed_by") == consumed_by
        data["consumed"] = True
        data["consumed_by"] = consumed_by
        data["consumed_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        target.write_text(json.dumps(data, indent=2), encoding="utf-8")
        return True
    except (OSError, ValueError):
        return False


def consume_continuation_ingress(
    root: Path | str,
    *,
    session_id: str | None = None,
    consumed_by: str = "continue",
) -> list[str]:
    """Complete the lifecycle of unconsumed continuation ingresses for a session.

    Ordinary continuations (including natural-language forms such as "Продолжи")
    must not stay unconsumed and interfere with subsequent mid-turn directives
    (SAIHANDOFF XXIV §6).
    """
    target_session = (session_id or "").strip() or None
    consumed_ids: list[str] = []
    for rec in active_host_ingress(root):
        rec_session = str(rec.get("session_id") or "").strip() or None
        if target_session is not None:
            if rec_session not in (None, target_session):
                continue
        elif rec_session is not None:
            continue
        if rec.get("destination_op") == "continue" or _is_continuation_text(rec.get("request_text")):
            iid = str(rec.get("ingress_id") or "").strip()
            if iid and consume_host_ingress(root, iid, consumed_by):
                consumed_ids.append(iid)
    return consumed_ids


def is_runtime_generated_goal_continuation(text: object) -> bool:
    """True when the text is the host runtime's OWN goal continuation reminder.

    Measured live (T-2329): ZAICODE sealed the reminder
    "Continue working toward the active session goal" as an
    ``operator_carrier`` envelope in ``.saipen/cache/ingress/``. A runtime
    reminder is never an operator submission; spending that carrier would
    fabricate operator authority for text no human wrote. The shape is the
    reminder block itself, not the words inside a human request.
    """
    body = str(text or "")
    if not body.strip():
        return False
    head = body.lstrip()[:400]
    return head.startswith("<system-reminder>") and (
        "Continue working toward the active session goal" in body[:4000]
        or "The objective below is user-provided data" in body[:4000]
    )


def witness(
    text: str,
    *,
    obligation_met: bool = False,
    env: dict | None = None,
    root: Path | str | None = None,
    message_id: str | None = None,
    task_file: str | None = None,
) -> dict:
    """How this request's fidelity was established, or why it is refused.

    ``{"witness": ..., "compared_digest": ...}`` when the ingress may proceed;
    ``{"code": ..., "detail": ...}`` when an operator carrier contradicts the
    text that arrived.
    """
    from .pending_ingress import ingress_digest

    if is_runtime_generated_goal_continuation(text):
        # A sealed carrier for the runtime's own reminder can never spend
        # operator origin: ``authority_for_provenance`` maps the unknown
        # witness kind to model-level, so no operator capability follows.
        return {
            "witness": "runtime_generated",
            "note": "runtime goal continuation; not an operator submission",
        }

    supplied = ingress_digest(text)
    record = declared(env)
    raw_carrier = None
    if record and record.get("error"):
        return {
            "code": CODE_CARRIER_INVALID,
            "detail": (
                str(record["error"])
                + ". The session declares an operator task it cannot prove, so this "
                "ingress is refused rather than recorded as unwitnessed. Fix the "
                "carrier or unset it"
            ),
            "canonical_next_command": _reachable_route(env),
        }
    if record:
        if record["digest"] != supplied:
            route = _reachable_route(env)
            reach = (
                "The operator's own bytes are on disk at the declared task file; run "
                "the command in canonical_next_command, which needs no shell quoting."
                if route
                else (
                    "This session cannot reach the operator's text: the carrier declared "
                    "a DIGEST, and a digest is irreversible -- do not try to reconstruct "
                    "the text from it. Ask the operator to restate the request, or have "
                    "the launcher declare " + ENV_TASK_FILE + " so the bytes are readable."
                )
            )
            return {
                "code": CODE_MISMATCH,
                "detail": (
                    "this session was launched with a task whose sha256 is "
                    + record["digest"]
                    + " (declared by "
                    + record["source"]
                    + ") and the text supplied to the ingress has digest "
                    + supplied
                    + ". A receipt built from it would carry the session's words under "
                    "the operator's authority. " + reach
                ),
                "declared_digest": record["digest"],
                "supplied_digest": supplied,
                "canonical_next_command": route,
                "operator_text_reachable": bool(route),
            }
        raw_carrier = {
            "witness": WITNESS_MODEL,
            "compared_digest": supplied,
            "declared_by": record["source"],
            "carrier_integrity": "MATCHED",
            "note": "matching carrier bytes are not authenticated operator origin",
        }
        if is_freebuff_host(env):
            raw_carrier.update(host_identity="freebuff", freebuff_provenance_missing=True,
                               diagnostic_code=CODE_FREEBUFF_PROVENANCE_MISSING)
    effective_root = root or os.environ.get("SAIPEN_PROJECT_ROOT")
    if effective_root is not None:
        # T-1822: the write path refuses a session mismatch, and that check is
        # useless if the READ path ignores the same field. Measured: an
        # envelope stamped session_id=session-A was consumed when session-B
        # supplied the same text, and the witness reported operator_carrier
        # with user_explicit true -- a replayed carrier earning the operator's
        # authority. Bind every matching envelope to the delivering session.
        delivering_session = host_session(env)
        env_map = os.environ if env is None else env
        explicit_delivery_id = (
            str(message_id or "").strip()
            or str(env_map.get("SAIPEN_MESSAGE_ID") or "").strip()
            or str(env_map.get("SAIPEN_DELIVERY_ID") or "").strip()
            or _carrier_message_id(task_file)
            or None
        )
        active_records = active_host_ingress(effective_root)

        def _matches_delivery(rec: dict) -> bool:
            if explicit_delivery_id:
                rec_ids = {
                    str(rec.get("message_id") or "").strip(),
                    str(rec.get("delivery_id") or "").strip(),
                }
                rec_ids.discard("")
                if explicit_delivery_id in rec_ids:
                    return True
            if task_file and rec.get("file_path") and _same_path(task_file, str(rec.get("file_path"))):
                return True
            return False

        # SAIHANDOFF XXIV §4: when a specific delivery identity or host-owned
        # carrier path is supplied, correlate to THAT delivery first.
        # - If an ingress exists for that delivery with different bytes, refuse
        #   with INGRESS_TASK_MISMATCH (modified operator-task bytes).
        # - If NO ingress exists for that delivery, NEVER bind it to or compare
        #   it against an unrelated earlier pending ingress in the same session.
        delivery_records: list[dict] = []
        if explicit_delivery_id or (task_file and _carrier_message_id(task_file)):
            delivery_records = [
                rec
                for rec in active_records
                if _matches_delivery(rec)
                and (str(rec.get("session_id") or "").strip() or None)
                in (None, delivering_session)
            ]
            if delivery_records:
                digest_matched = [
                    rec
                    for rec in delivery_records
                    if rec.get("request_digest") == supplied or rec.get("file_digest") == supplied
                ]
                if not digest_matched:
                    expected_rec = delivery_records[0]
                    expected_digest = (
                        expected_rec.get("file_digest") or expected_rec["request_digest"]
                    )
                    route = file_route(expected_rec.get("file_path"))
                    return {
                        "code": CODE_MISMATCH,
                        "detail": (
                            f"delivery {explicit_delivery_id or expected_rec.get('message_id')} "
                            f"registered sha256 {expected_digest} (declared by {DECLARED_HOST_INGRESS}) "
                            f"but supplied bytes have digest {supplied}; operator-task bytes do not match "
                            "the registered ingress."
                        ),
                        "declared_digest": expected_digest,
                        "supplied_digest": supplied,
                        "ingress_id": expected_rec.get("ingress_id"),
                        "message_id": expected_rec.get("message_id"),
                        "canonical_next_command": route,
                        "operator_text_reachable": bool(route or expected_rec.get("file_path")),
                    }
                candidates = digest_matched
            else:
                # Check if another session owns this exact delivery id (wrong-session replay).
                foreign_delivery = [rec for rec in active_records if _matches_delivery(rec)]
                if foreign_delivery:
                    first = foreign_delivery[0]
                    return {
                        "code": CODE_HOST_PROVENANCE_UNAVAILABLE,
                        "reason": "delivery_session_mismatch",
                        "detail": (
                            f"delivery {explicit_delivery_id} belongs to session "
                            f"{first.get('session_id') or 'unnamed'} and cannot be bound by "
                            f"session {delivering_session or 'unnamed'}"
                        ),
                        "ingress_id": first.get("ingress_id"),
                        "message_id": explicit_delivery_id,
                        "carrier_session": first.get("session_id"),
                        "delivering_session": delivering_session,
                        "supplied_digest": supplied,
                        "provenance_classification": PROV_STALE_CARRIER,
                        "host_diagnosis": host_runtime_diagnosis(effective_root, env),
                    }
                return {
                    "code": CODE_HOST_PROVENANCE_UNAVAILABLE,
                    "reason": "missing_ingress_for_delivery",
                    "missing_ingress": True,
                    "detail": (
                        f"no host ingress record exists for delivery {explicit_delivery_id} "
                        f"(sha256 {supplied}); refusing to attach it to any earlier message's authority. "
                        "Original operator-task bytes remain preserved on disk."
                    ),
                    "message_id": explicit_delivery_id,
                    "carrier_path": task_file,
                    "delivering_session": delivering_session,
                    "supplied_digest": supplied,
                    "canonical_next_command": None,
                    "operator_text_reachable": bool(task_file and Path(task_file).is_file()),
                    "provenance_classification": PROV_NEW_UNVERIFIED,
                    "host_diagnosis": host_runtime_diagnosis(effective_root, env),
                }
        else:
            candidates = [
                rec
                for rec in active_records
                if rec.get("request_digest") == supplied or rec.get("file_digest") == supplied
            ]

        def _candidate_for(rec: dict) -> dict:
            cand = {
                "witness": WITNESS_CARRIER,
                "compared_digest": supplied,
                "declared_by": DECLARED_HOST_INGRESS,
                "ingress_id": rec["ingress_id"],
                "message_id": rec.get("message_id"),
                "session_id": rec.get("session_id"),
            }
            if isinstance(rec.get("operator_origin"), dict):
                cand["operator_origin"] = rec["operator_origin"]
            return cand

        session_matches = [
            rec
            for rec in candidates
            if (str(rec.get("session_id") or "").strip() or None) in (None, delivering_session)
        ]

        # Try ALL broker-sealed candidates that match this session (or all sealed
        # candidates when delivering_session is None and the broker's OS worker
        # ancestry decides ownership). Stopping at only the first sealed record
        # let a stale sealed envelope from an earlier session poison a genuine
        # verified sealed envelope for the same text in the current session.
        sealed_pool = [
            rec for rec in session_matches if isinstance(rec.get("operator_origin"), dict)
        ]
        if not sealed_pool and candidates and delivering_session is None:
            sealed_pool = [
                rec for rec in candidates if isinstance(rec.get("operator_origin"), dict)
            ]

        from .host_authority_client import verify_operator_origin_detailed

        last_diag: dict | None = None
        for rec in sealed_pool:
            cand = _candidate_for(rec)
            if authority_for_provenance(cand, root=effective_root)["user_explicit"]:
                cand["provenance_classification"] = PROV_CURRENT_AUTHENTICATED
                return cand
            if last_diag is None:
                last_diag = verify_operator_origin_detailed(
                    cand.get("operator_origin"),
                    project=effective_root,
                    request_digest=cand["compared_digest"],
                    session=cand.get("session_id") or delivering_session,
                )

        if sealed_pool:
            # One or more sealed candidates existed, and NONE verified against
            # the live broker/worker. Never consume them and never silently
            # downgrade them into unsealed matches or cross-session replays.
            # T-2328: classify deterministically from the broker's exact failed
            # predicate rather than `delivering_session == carrier_sess` alone,
            # so every launcher agrees on STALE_CARRIER_NOT_REUSABLE for
            # expired or prior-broker-generation envelopes and names the
            # truthful recovery route.
            first = sealed_pool[0]
            carrier_sess = str(first.get("session_id") or "").strip() or None
            diag = last_diag or {}
            failed_predicate = str(diag.get("failed_predicate") or "broker_refused")
            expired = bool(diag.get("expired"))
            stale_predicates = {
                "expired",
                "key_generation_mismatch",
                "revoked",
                "scope_mismatch",
                "session_mismatch",
                "reserved_campaign",
                "reserved_goal",
                "already_bound",
            }
            is_stale = failed_predicate in stale_predicates or expired
            if is_stale:
                classification = PROV_STALE_CARRIER
            elif delivering_session is not None and carrier_sess == delivering_session:
                classification = PROV_NEW_UNVERIFIED
            else:
                classification = PROV_STALE_CARRIER

            file_path_rec = first.get("file_path")
            fallback_file_route = (
                file_route(file_path_rec)
                if isinstance(file_path_rec, str) and file_path_rec and Path(file_path_rec).is_file()
                else None
            )
            if classification == PROV_STALE_CARRIER:
                recovery_action = (
                    f"carrier {first['ingress_id']} failed '{failed_predicate}' and cannot be replayed; "
                    "ask the operator to re-send the message in the active host session to mint a fresh carrier"
                    + (
                        f", or admit via '{fallback_file_route}'"
                        if fallback_file_route
                        else ", or admit an explicit operator handoff file via 'saipen start --file <handoff_path>'"
                    )
                )
            else:
                recovery_action = (
                    f"carrier {first['ingress_id']} failed '{failed_predicate}' in the current session; "
                    "verify the live authority broker and host worker ancestry, or re-send the message in a fresh turn"
                )
            return {
                "code": CODE_HOST_PROVENANCE_UNAVAILABLE,
                "detail": (
                    f"the native operator-event proof could not be verified "
                    f"(failed_predicate={failed_predicate}); the envelope was not consumed"
                ),
                "failed_predicate": failed_predicate,
                "broker_detail": diag.get("detail"),
                "carrier_kid": diag.get("carrier_kid"),
                "live_kid": diag.get("live_kid"),
                "expired": expired,
                "recovery_action": recovery_action,
                "canonical_next_command": fallback_file_route,
                "ingress_id": first["ingress_id"],
                "carrier_session": carrier_sess,
                "delivering_session": delivering_session,
                "supplied_digest": supplied,
                "provenance_classification": classification,
                "host_diagnosis": host_runtime_diagnosis(effective_root, env),
            }

        unsealed_match = next(
            (rec for rec in session_matches if not isinstance(rec.get("operator_origin"), dict)),
            None,
        )
        if unsealed_match is None and candidates:
            # The bytes match an envelope this session cannot prove it
            # delivered. Accepting it is the replay hole; choosing silently
            # between "stale" and "wrong session" would hide which happened.
            first = candidates[0]
            return {
                "code": CODE_HOST_PROVENANCE_UNAVAILABLE,
                "detail": (
                    "this project holds an operator ingress for these exact bytes, but "
                    "it was delivered by "
                    + (
                        "session " + str(first.get("session_id"))
                        if first.get("session_id")
                        else "no named session"
                    )
                    + " and this session is "
                    + (
                        "session " + delivering_session
                        if delivering_session
                        else "not identified by " + ENV_HOST_SESSION
                    )
                    + ". A carrier proves operator authority only for the turn that "
                    "delivered it; replaying another session's envelope would hand this "
                    "session words it never received. Ask the operator to send the "
                    "request again from this session."
                ),
                "ingress_id": first.get("ingress_id"),
                "carrier_session": first.get("session_id"),
                "delivering_session": delivering_session,
                "supplied_digest": supplied,
                "provenance_classification": PROV_STALE_CARRIER,
                "host_diagnosis": host_runtime_diagnosis(effective_root, env),
            }
        if unsealed_match is not None:
            candidate = _candidate_for(unsealed_match)
            candidate["witness"] = WITNESS_MODEL
            candidate["carrier_integrity"] = "MATCHED"
            candidate["provenance_classification"] = PROV_NEW_UNVERIFIED
            if is_freebuff_host(env):
                candidate.update(
                    host_identity="freebuff",
                    freebuff_provenance_missing=True,
                    diagnostic_code=CODE_FREEBUFF_PROVENANCE_MISSING,
                )
            consume_host_ingress(effective_root, unsealed_match["ingress_id"], "witness")
            return candidate
        start_pending = next(
            (
                r
                for r in active_records
                if r.get("destination_op") == "start"
                and not _is_continuation_text(r.get("request_text"))
                and (
                    str(r.get("session_id") or "").strip() == delivering_session
                    if delivering_session
                    else not str(r.get("session_id") or "").strip()
                )
            ),
            None,
        )
        if start_pending:
            expected_digest = start_pending.get("file_digest") or start_pending["request_digest"]
            route = file_route(start_pending.get("file_path"))
            reach = (
                "The operator's own bytes are on disk at the declared task file; run "
                "the command in canonical_next_command, which needs no shell quoting."
                if route
                else (
                    "Carry the operator's own bytes without rewording. "
                    "Run saipen start with the exact text or use a file."
                )
            )
            return {
                "code": CODE_MISMATCH,
                "detail": (
                    "this session received a host ingress whose sha256 is "
                    + expected_digest
                    + " (declared by "
                    + DECLARED_HOST_INGRESS
                    + ") and the text supplied to the ingress has digest "
                    + supplied
                    + ". A receipt built from it would carry the session's words under "
                    "the operator's authority. " + reach
                ),
                "declared_digest": expected_digest,
                "supplied_digest": supplied,
                "canonical_next_command": route
                or ("saipen start --file <path>" if start_pending.get("file_path") else None),
                "operator_text_reachable": bool(route or start_pending.get("file_path")),
            }
    if effective_root is not None and delivering_session:
        # An accepted Source is a continuation reference, never another fresh
        # delivery. Cache fields only locate it: the live owner must already
        # bind this exact Source to this worker, event, content and current scope.
        for prior in active_host_ingress(effective_root, include_consumed=True):
            if (not prior.get("consumed") or prior.get("session_id") != delivering_session
                    or supplied not in (prior.get("request_digest"), prior.get("file_digest"))
                    or not isinstance(prior.get("operator_origin"), dict)
                    or not re.fullmatch(r"SRC-\d+", str(prior.get("consumed_by") or ""))):
                continue
            candidate = {
                "witness": WITNESS_CARRIER, "compared_digest": supplied,
                "declared_by": DECLARED_HOST_INGRESS, "session_id": delivering_session,
                "operator_origin": prior["operator_origin"],
                "source_receipt": prior["consumed_by"],
            }
            if authority_for_provenance(candidate, root=effective_root)["user_explicit"]:
                candidate["provenance_classification"] = PROV_CURRENT_AUTHENTICATED
                return candidate
    if raw_carrier is not None:
        return raw_carrier
    if obligation_met:
        return {"witness": WITNESS_OBLIGATION, "compared_digest": supplied}
    rec = {
        "witness": WITNESS_MODEL,
        "compared_digest": supplied,
        "note": (
            "no operator carrier and no transport obligation: the stored bytes are "
            "what this session supplied, and nothing compared them with what the "
            "operator wrote"
        ),
    }
    if is_freebuff_host(env):
        rec["host_identity"] = "freebuff"
        rec["freebuff_provenance_missing"] = True
        rec["diagnostic_code"] = CODE_FREEBUFF_PROVENANCE_MISSING
    return rec


def unstarted(root: Path | str, env: dict | None = None) -> dict | None:
    """The task this session was launched with that this project has not taken.

    Returns ``{"digest", "source", "command"}`` when a carrier declares a task
    and NO receipt here already holds those bytes; None otherwise (including
    when nothing was declared, which is most sessions).

    Measured 2026-09-17: four of nine field sessions opened with `saipen status`
    or `saipen continue` although BOOT's entry table says a new actionable task
    goes to `saipen start`. `status` answered `next_action: saipen continue`,
    and `continue` answered IMPROVE_AUDIT_ASSIGNMENT -- it sent a session that
    was handed a user task into an improvement audit. The table was right and
    the runtime's own answer did not agree with it, which is a protocol defect
    rather than a model one: the session asked the project what to do and the
    project did not say "start the task you were given".
    """
    import json as _json

    record = declared(env)
    root = Path(root)
    index = root / ".saipen" / "intake" / "index.json"
    active: dict = {}
    try:
        active = (_json.loads(index.read_text(encoding="utf-8")) or {}).get("active") or {}
    except (OSError, ValueError):
        active = {}

    if record and not record.get("error"):
        for receipt_id in active:
            meta_path = root / ".saipen" / "intake" / "active" / f"{receipt_id}.meta.json"
            try:
                meta = _json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            provenance = meta.get("request_provenance")
            if (
                isinstance(provenance, dict)
                and provenance.get("compared_digest") == record["digest"]
            ):
                return None
        env = os.environ if env is None else env
        command = file_route(env.get(ENV_TASK_FILE)) or (
            "saipen start '<the task you were given, one line>'"
        )
        return {"digest": record["digest"], "source": record["source"], "command": command}

    # Check unconsumed host ingress
    delivering_session = host_session(env) or (
        (env.get("SAIPEN_SESSION_ID") or "") if env is not None else (os.environ.get("SAIPEN_SESSION_ID") or "")
    ).strip()
    active_starts = [
        r
        for r in active_host_ingress(root)
        if r.get("destination_op") == "start"
        and not _is_continuation_text(r.get("request_text"))
        and (
            str(r.get("session_id") or "").strip() == delivering_session
            if delivering_session
            else not str(r.get("session_id") or "").strip()
        )
    ]
    for host_rec in active_starts:
        rec_digest = host_rec.get("file_digest") or host_rec["request_digest"]
        taken = False
        for receipt_id in active:
            meta_path = root / ".saipen" / "intake" / "active" / f"{receipt_id}.meta.json"
            try:
                meta = _json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            provenance = meta.get("request_provenance")
            if isinstance(provenance, dict) and provenance.get("compared_digest") == rec_digest:
                taken = True
                break
        if not taken:
            fpath = host_rec.get("file_path")
            command = file_route(fpath) or (
                f'saipen start --file "{fpath}"'
                if fpath
                else (
                    f'saipen start "{host_rec["request_text"]}"'
                    if len(host_rec["request_text"]) < 120 and "\n" not in host_rec["request_text"]
                    else "saipen start '<the task you were given, one line>'"
                )
            )
            return {"digest": rec_digest, "source": DECLARED_HOST_INGRESS, "command": command}

    return None


__all__ = [
    "CODE_CARRIER_INVALID",
    "CODE_HOST_NATIVE_INGRESS_UNSUPPORTED",
    "CODE_HOST_PROVENANCE_UNAVAILABLE",
    "CODE_MISMATCH",
    "DECLARED_HOST_INGRESS",
    "ENV_TASK_FILE",
    "ENV_TASK_SHA256",
    "MAX_TASK_FILE_BYTES",
    "PROV_CURRENT_AUTHENTICATED",
    "PROV_EXISTING_RESUMABLE",
    "PROV_NEW_UNVERIFIED",
    "PROV_STALE_CARRIER",
    "WITNESSES",
    "WITNESS_CARRIER",
    "WITNESS_MODEL",
    "WITNESS_OBLIGATION",
    "active_host_ingress",
    "admit_host_ingress",
    "authority_for_provenance",
    "authority_for_receipt",
    "classify_ingress_boundary",
    "consume_continuation_ingress",
    "consume_host_ingress",
    "declared",
    "host_runtime_diagnosis",
    "projection_priority",
    "unstarted",
    "witness",
]
