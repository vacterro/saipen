"""Campaign XXII regression & security suite: Cross-Host Operator Authority Repair.

Evidence classes are strictly separated (Campaign XXII §11):
- SYNTHETIC / SOURCE-LEVEL:
  * CmdShellIdentityProofTests       -- strict cmd /s /c unwrapper & negative controls
  * CrossHostDiagnosisTests          -- OS ancestry beats workspace name & ambient env
  * StaleIngressAndBoundaryTests     -- stale sealed poisoning, 12 negative controls, §9 boundaries
  * AntigravityAdapterContractTests  -- shipped hook, installer, self-test, file-drop digest, PreToolUse parser
- REAL-HOST NATIVE E2E (separate class, never conflated with synthetic tests):
  * RealAntigravityHostE2ETests      -- Google-signed agy.exe + live broker + disposable SAIPEN project
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
REPO = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import install_host_guard  # noqa: E402
from saipen_engine import (  # noqa: E402
    admission_doctor,
    goal_authority,
    host_authority_broker as HB,
    host_authority_client as HC,
    host_authority_identity as HI,
    host_authority_process as HP,
    operator_origin as OO,
    operator_task as OT,
)
from saipen_engine.pending_ingress import ingress_digest  # noqa: E402
from test_hermetic_env import isolate_host_session  # noqa: E402

AG_HOOK = REPO / "extensions" / "adapters" / "antigravity" / "saipen-guard.py"


def setUpModule() -> None:
    isolate_host_session()


def _load_ag_hook():
    spec = importlib.util.spec_from_file_location("antigravity_saipen_guard_c22", AG_HOOK)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _make_project(base: Path, *, phase: str = "SCOUT", task: str = "T-1") -> Path:
    root = base / "proj"
    (root / ".saipen").mkdir(parents=True, exist_ok=True)
    lineage_hex = hashlib.sha256(str(root.resolve()).encode("utf-8")).hexdigest()[:32]
    (root / ".saipen" / "IDENTITY.md").write_text(
        f"---\nproject_lineage: lineage-{lineage_hex}\n---\n",
        encoding="utf-8",
    )
    (root / ".saipen" / "STATE.md").write_text(
        f"---\nphase: {phase}\ntask: {task}\n"
        f'next_action: "PHASE {phase} {task}"\nblocker: none\n'
        "transition_from: PLAN\nsaipen_version: 8\nschema_version: 3\n"
        'style_contract: ded-069a4c52\nlast_event: 1\nagent: saipen-cli\nmode: full\n'
        'updated: "2026-11-23T00:00:00Z"\n'
        "---\n",
        encoding="utf-8",
    )
    (root / ".saipen" / "BOARD.md").write_text(
        "# BOARD\n\n## DOING\n\n- T-1: [P1] Active work\n\n## TODO\n\n## DONE\n",
        encoding="utf-8",
    )
    (root / ".saipen" / "LOG.md").write_text("# LOG\n\n[E-1] 2026-11-23 | INIT | init\n", encoding="utf-8")
    return root


class _Peer:
    def __init__(self, pid: int, kind: str = "pipe") -> None:
        self.pid = pid
        self.kind = kind


# =====================================================================
# 1. SYNTHETIC / SOURCE-LEVEL: cmd /s /c identity proof & policy
# =====================================================================


class CmdShellIdentityProofTests(unittest.TestCase):
    EVIDENCE_CLASS = "SYNTHETIC_SOURCE_LEVEL"

    def _antigravity_policy(self, hook_path: str) -> HI.IdentityPolicy:
        cfg = HB.settings(host="antigravity")
        return HI.IdentityPolicy(
            host="antigravity",
            host_images=tuple(cfg["host_images"]),
            hook_artifacts=(hook_path,),
            host_signers=tuple(cfg["host_signers"]),
            shells=tuple(cfg["hook_shells"]),
            max_shells=HB.int_setting(cfg, "max_shells"),
            max_bridges=HB.int_setting(cfg, "max_bridges"),
        )

    def _valid_hook_chain(self, hook_path: str, saipen_root: str) -> list[HP.ProcessFact]:
        py = r"C:\Python312\python.exe"
        hook_argv = (
            py,
            "-c",
            HI.HOOK_BOOTSTRAP,
            hook_path,
            "--host",
            "antigravity",
            "--saipen-root",
            saipen_root,
        )
        inner = subprocess.list2cmdline(list(hook_argv))
        cmd_line = f'cmd /s /c "{inner}"'
        return [
            HP.ProcessFact(
                pid=300,
                ppid=200,
                image="c:/python312/python.exe",
                name="python.exe",
                argv=hook_argv,
                created=300,
                cmdline=inner,
            ),
            HP.ProcessFact(
                pid=200,
                ppid=100,
                image="c:/windows/system32/cmd.exe",
                name="cmd.exe",
                argv=tuple(HP.split_windows_command_line(cmd_line)),
                created=200,
                cmdline=cmd_line,
            ),
            HP.ProcessFact(
                pid=100,
                ppid=10,
                image="c:/programdata/sai/accounts/bin/agy.exe",
                name="agy.exe",
                argv=("C:\\ProgramData\\SAI\\Accounts\\bin\\agy.exe",),
                created=100,
            ),
        ]

    def test_registry_declares_strict_antigravity_broker_policy(self) -> None:
        cfg = HB.settings(host="antigravity")
        self.assertIn("agy.exe", cfg["host_images"])
        self.assertEqual(cfg["host_signers"], ["Google LLC"])
        self.assertEqual(HB.int_setting(cfg, "max_shells"), 1)
        self.assertEqual(HB.int_setting(cfg, "max_bridges"), 0)
        self.assertIn("cmd.exe", cfg["hook_shells"])
        self.assertNotIn("pwsh.exe", cfg["hook_shells"])
        self.assertNotIn("powershell.exe", cfg["hook_shells"])

    def test_genuine_agy_cmd_s_c_hook_chain_proves_ok(self) -> None:
        hook_path = r"C:\Users\vac34\.gemini\hooks\antigravity-saipen-guard.py"
        saipen_root = str(REPO)
        policy = self._antigravity_policy(hook_path)
        chain = self._valid_hook_chain(hook_path, saipen_root)
        proof = HI.prove_hook_invocation(
            chain,
            policy,
            signer_of=lambda _img: "Google LLC",
            artifact_current=lambda _script: True,
        )
        self.assertTrue(proof.ok, proof.as_dict())
        self.assertEqual(proof.host_pid, 100)
        self.assertEqual(proof.hook_pid, 300)
        self.assertEqual(proof.host_signer, "Google LLC")
        self.assertEqual(proof.shells, 1)

    def test_cmd_c_injection_metacharacters_are_refused(self) -> None:
        hook_path = r"C:\Users\vac34\.gemini\hooks\antigravity-saipen-guard.py"
        saipen_root = str(REPO)
        policy = self._antigravity_policy(hook_path)
        base = self._valid_hook_chain(hook_path, saipen_root)
        inner = base[0].cmdline
        assert inner is not None
        hostile_cmds = [
            f'cmd /s /c "{inner} & whoami"',
            f'cmd /s /c "{inner} && echo hi"',
            f'cmd /s /c "{inner} | more"',
            f'cmd /s /c "{inner} || echo fail"',
            f'cmd /s /c "{inner} > out.txt"',
            f'cmd /s /c "{inner} < in.txt"',
            f'cmd /s /c "{inner} %TEMP%"',
            f'cmd /s /c "{inner}^"',
            f'cmd /s /c "{inner}\necho hi"',
            f'cmd /k "{inner}"',
            f'cmd /v:on /c "{inner}"',
        ]
        for hostile in hostile_cmds:
            with self.subTest(cmdline=hostile):
                bad_shell = HP.ProcessFact(
                    pid=200,
                    ppid=100,
                    image="c:/windows/system32/cmd.exe",
                    name="cmd.exe",
                    argv=tuple(HP.split_windows_command_line(hostile)),
                    created=200,
                    cmdline=hostile,
                )
                proof = HI.prove_hook_invocation(
                    [base[0], bad_shell, base[2]],
                    policy,
                    signer_of=lambda _img: "Google LLC",
                    artifact_current=lambda _script: True,
                )
                self.assertFalse(proof.ok, f"hostile cmdline unexpectedly passed: {hostile}")
                self.assertEqual(proof.reason, HI.REASON_HOOK_CHAIN_UNRECOGNIZED)

    def test_pwsh_model_shell_and_double_shell_and_unsigned_host_refused(self) -> None:
        hook_path = r"C:\Users\vac34\.gemini\hooks\antigravity-saipen-guard.py"
        saipen_root = str(REPO)
        policy = self._antigravity_policy(hook_path)
        base = self._valid_hook_chain(hook_path, saipen_root)

        # Model run_command uses pwsh.exe -- MUST be refused.
        pwsh = HP.ProcessFact(
            pid=201,
            ppid=100,
            image="c:/program files/powershell/7/pwsh.exe",
            name="pwsh.exe",
            argv=("pwsh.exe", "-Command", base[0].cmdline or ""),
            created=201,
            cmdline=f'pwsh.exe -Command "{base[0].cmdline}"',
        )
        p_pwsh = HI.prove_hook_invocation(
            [base[0], pwsh, base[2]],
            policy,
            signer_of=lambda _img: "Google LLC",
            artifact_current=lambda _script: True,
        )
        self.assertFalse(p_pwsh.ok)
        self.assertEqual(p_pwsh.reason, HI.REASON_HOOK_CHAIN_UNRECOGNIZED)

        # Nested cmd.exe (2 shells > max_shells=1) -- MUST be refused.
        shell2 = HP.ProcessFact(
            pid=202,
            ppid=200,
            image="c:/windows/system32/cmd.exe",
            name="cmd.exe",
            argv=base[1].argv,
            created=202,
            cmdline=base[1].cmdline,
        )
        p_nested = HI.prove_hook_invocation(
            [base[0], shell2, base[1], base[2]],
            policy,
            signer_of=lambda _img: "Google LLC",
            artifact_current=lambda _script: True,
        )
        self.assertFalse(p_nested.ok)
        self.assertEqual(p_nested.reason, HI.REASON_HOOK_CHAIN_UNRECOGNIZED)

        # Unsigned or wrong-signer binary named agy.exe -- MUST be refused.
        for bad_signer in (None, "Python Software Foundation", "Anthropic, PBC"):
            with self.subTest(signer=bad_signer):
                p_sig = HI.prove_hook_invocation(
                    base,
                    policy,
                    signer_of=lambda _img, s=bad_signer: s,
                    artifact_current=lambda _script: True,
                )
                self.assertFalse(p_sig.ok)
                self.assertEqual(p_sig.reason, HI.REASON_HOST_IMAGE_UNVERIFIED)

        # Tampered hook artifact bytes -- MUST be refused.
        p_art = HI.prove_hook_invocation(
            base,
            policy,
            signer_of=lambda _img: "Google LLC",
            artifact_current=lambda _script: False,
        )
        self.assertFalse(p_art.ok)
        self.assertEqual(p_art.reason, HI.REASON_HOOK_ARTIFACT_MISMATCH)


# =====================================================================
# 2. SYNTHETIC / SOURCE-LEVEL: Cross-host diagnosis (Campaign XXII §7)
# =====================================================================


class CrossHostDiagnosisTests(unittest.TestCase):
    EVIDENCE_CLASS = "SYNTHETIC_SOURCE_LEVEL"

    def test_agy_opened_on_zaicode_workspace_with_ambient_env_diagnosed_as_antigravity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            zaicode_proj = Path(td) / "_ZAICODE"
            zaicode_proj.mkdir()
            chain = [
                HP.ProcessFact(pid=400, ppid=300, image="c:/python/python.exe", name="python.exe"),
                HP.ProcessFact(pid=300, ppid=200, image="c:/pwsh/pwsh.exe", name="pwsh.exe"),
                HP.ProcessFact(
                    pid=200,
                    ppid=100,
                    image="c:/programdata/sai/accounts/bin/agy.exe",
                    name="agy.exe",
                ),
            ]
            polluted_env = {
                "ZAICODE_HOME": r"V:\___VAC\__K\__CODE\_AI_STUFF_AGENTIC\_ZAICODE\.zaicode\home",
                "SAIPEN_INGRESS_HOOK": r"C:\Users\vac34\.zcode\hooks\saipen-guard.py",
                "FREEBUFF_HOME": r"C:\Users\vac34\.freebuff",
            }
            diag = OT.host_runtime_diagnosis(
                zaicode_proj,
                polluted_env,
                chain=chain,
                signer_of=lambda _img: "Google LLC",
            )
            self.assertEqual(diag["actual_host"], "antigravity")
            self.assertEqual(diag["actual_host_source"], "os_ancestry")
            self.assertEqual(diag["actual_host_signer"], "Google LLC")
            self.assertEqual(diag["native_operator_ingress"], "supported")
            self.assertIsNone(diag["native_ingress_code"])
            self.assertTrue(diag["env_conflict"])
            vars_flagged = {item["var"] for item in diag["misleading_env_markers"]}
            self.assertIn("ZAICODE_HOME", vars_flagged)
            self.assertIn("SAIPEN_INGRESS_HOOK", vars_flagged)
            self.assertIn("FREEBUFF_HOME", vars_flagged)
            self.assertTrue(str(diag["opened_project"]).endswith("_ZAICODE"))

    def test_freebuff_desktop_reports_host_native_ingress_unsupported(self) -> None:
        chain = [
            HP.ProcessFact(pid=400, ppid=200, image="c:/python/python.exe", name="python.exe"),
            HP.ProcessFact(pid=200, ppid=100, image="c:/apps/freebuff/freebuff.exe", name="freebuff.exe"),
        ]
        diag = OT.host_runtime_diagnosis(
            None,
            {"FREEBUFF_APP_VERSION": "0.0.182"},
            chain=chain,
            signer_of=lambda _img: "James Grugett",
        )
        self.assertEqual(diag["actual_host"], "freebuff")
        self.assertEqual(diag["native_operator_ingress"], "unsupported")
        self.assertEqual(diag["native_ingress_code"], OT.CODE_HOST_NATIVE_INGRESS_UNSUPPORTED)

    def test_admission_doctor_does_not_hardcode_freebuff_blaming(self) -> None:
        ticket = {"id": "T-613", "request_witness": "model_supplied"}
        state = {
            "phase": "SCOUT",
            "task": "T-613",
            "authority_source": "E-1",
            "continuation_authority": "operator_required",
            "safety_valve_mode": "hard_wait",
        }
        report = admission_doctor.classify_blocked_ticket(ticket, {"T-613": ticket}, state)
        msg = report["decision_request"]["missing_authorization"]
        self.assertNotIn("e.g. FreeBuff", msg)
        self.assertIn("actual execution host", msg)


# =====================================================================
# 3. SYNTHETIC / SOURCE-LEVEL: Stale ingress poisoning + 12 Negative Controls + §9
# =====================================================================


class StaleIngressAndSecurityControlsTests(unittest.TestCase):
    EVIDENCE_CLASS = "SYNTHETIC_SOURCE_LEVEL"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="saipen-c22-sec-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.project = _make_project(self.tmp)
        self.now = [1000.0]
        self.ancestry_map: dict[int, list[HP.ProcessFact]] = {}
        self.authority = HB.Authority(ttl_seconds=300, clock=lambda: self.now[0])
        self.ledger = HB.Ledger(self.authority)
        self.origins = OO.OperatorOrigins(
            self.ledger,
            clock=lambda: self.now[0],
            ancestry=lambda pid, _lim=32: list(self.ancestry_map.get(pid, [])),
            ttl=300,
        )
        # Host PID 100 (born 10), worker A PID 200 (born 20), child A PID 201 (born 21),
        # worker B PID 300 (born 30), child B PID 301 (born 31), rogue sibling PID 400 (born 40).
        host_f = HP.ProcessFact(pid=100, ppid=1, image="c:/bin/agy.exe", name="agy.exe", created=10)
        w_a = HP.ProcessFact(pid=200, ppid=100, image="c:/py/python.exe", name="python.exe", created=20)
        c_a = HP.ProcessFact(pid=201, ppid=200, image="c:/py/python.exe", name="python.exe", created=21)
        w_b = HP.ProcessFact(pid=300, ppid=100, image="c:/py/python.exe", name="python.exe", created=30)
        c_b = HP.ProcessFact(pid=301, ppid=300, image="c:/py/python.exe", name="python.exe", created=31)
        rogue = HP.ProcessFact(pid=400, ppid=100, image="c:/pwsh/pwsh.exe", name="pwsh.exe", created=40)
        self.ancestry_map = {
            100: [host_f],
            200: [w_a, host_f],
            201: [c_a, w_a, host_f],
            300: [w_b, host_f],
            301: [c_b, w_b, host_f],
            400: [rogue, host_f],
        }

    def _issue_and_register(
        self,
        *,
        project: Path,
        session: str,
        text: str,
        event_id: str,
        action: str = "start",
        worker_pid: int = 200,
    ) -> dict:
        scope = {"root": project, "session": session, "host": "antigravity"}
        res = self.origins.issue(scope, {"host_pid": 100}, text=text, event_id=event_id, action=action)
        self.assertTrue(res.get("ok"), res)
        reg = self.origins.register_worker(res["proof"], {"host_pid": 100}, worker_pid)
        self.assertTrue(reg.get("ok"), reg)
        return res["proof"]

    def test_stale_sealed_envelope_does_not_poison_fresh_verified_session(self) -> None:
        """Two sessions send the same text; stale sealed session-A must NOT poison fresh session-B."""
        text = "Fix cross-host authority"
        proof_a = self._issue_and_register(
            project=self.project, session="sess-A", text=text, event_id="ev-A", worker_pid=200
        )
        proof_b = self._issue_and_register(
            project=self.project, session="sess-B", text=text, event_id="ev-B", worker_pid=300
        )
        OT.admit_host_ingress(
            {
                "request_text": text,
                "request_digest": ingress_digest(text),
                "message_id": "ev-A",
                "session_id": "sess-A",
                "operator_origin": proof_a,
            },
            self.project,
            event_session="sess-A",
        )
        OT.admit_host_ingress(
            {
                "request_text": text,
                "request_digest": ingress_digest(text),
                "message_id": "ev-B",
                "session_id": "sess-B",
                "operator_origin": proof_b,
            },
            self.project,
            event_session="sess-B",
        )

        # Peer is child of worker B (PID 301) with NO SAIPEN_HOST_SESSION in env
        # (and session-A envelope may sort before or after session-B).
        def _verify(proof, *, project, request_digest, session=None, receipt=None, existing_only=False):
            verdict = self.origins.verify(
                {
                    "proof": proof,
                    "project": str(project),
                    "request_digest": request_digest,
                    "session": session,
                    "receipt": receipt,
                    "existing_only": existing_only,
                },
                _Peer(301),
            )
            return bool(verdict.get("ok"))

        with mock.patch.object(HC, "verify_operator_origin", side_effect=_verify):
            # Force session-A to appear FIRST in active_host_ingress to prove iteration over ALL sealed records.
            real_active = OT.active_host_ingress(self.project)
            ordered = sorted(real_active, key=lambda r: 0 if r.get("session_id") == "sess-A" else 1)
            with mock.patch.object(OT, "active_host_ingress", return_value=ordered):
                w = OT.witness(text, env={}, root=self.project)
            self.assertEqual(w.get("witness"), OT.WITNESS_CARRIER, w)
            self.assertEqual(w.get("session_id"), "sess-B")
            self.assertEqual(w.get("provenance_classification"), OT.PROV_CURRENT_AUTHENTICATED)

    def test_twelve_security_negative_controls(self) -> None:
        text = "Authorized operator task"
        digest = ingress_digest(text)
        proof_a = self._issue_and_register(
            project=self.project, session="sess-A", text=text, event_id="ev-1", worker_pid=200
        )

        # 1. Fake SAIPEN_HOST_SESSION in env with another session's envelope -> refused
        OT.admit_host_ingress(
            {
                "request_text": text,
                "request_digest": digest,
                "message_id": "ev-1",
                "session_id": "sess-A",
                "operator_origin": proof_a,
            },
            self.project,
            event_session="sess-A",
        )
        with mock.patch.object(HC, "verify_operator_origin", return_value=False):
            r1 = OT.witness(text, env={"SAIPEN_HOST_SESSION": "sess-FAKE"}, root=self.project)
            self.assertEqual(r1.get("code"), OT.CODE_HOST_PROVENANCE_UNAVAILABLE)
            self.assertEqual(r1.get("provenance_classification"), OT.PROV_STALE_CARRIER)

        # 2. Fake ingress JSON written directly by model -> never user_explicit
        proj2 = _make_project(self.tmp / "p2")
        OT.admit_host_ingress(
            {"request_text": "forged", "request_digest": ingress_digest("forged"), "message_id": "m1"},
            proj2,
        )
        w2 = OT.witness("forged", env={}, root=proj2)
        self.assertEqual(w2.get("witness"), OT.WITNESS_MODEL)
        self.assertFalse(OT.authority_for_provenance(w2, root=proj2)["user_explicit"])

        # 3. Replayed event_id with different text -> broker refuses
        r3 = self.origins.issue(
            {"root": self.project, "session": "sess-A", "host": "antigravity"},
            {"host_pid": 100},
            text="DIFFERENT TEXT",
            event_id="ev-1",
            action="start",
        )
        self.assertFalse(r3.get("ok"))

        # 4. Wrong session -> broker refuses
        v4 = self.origins.verify(
            {"proof": proof_a, "project": str(self.project), "request_digest": digest, "session": "sess-B"},
            _Peer(201),
        )
        self.assertFalse(v4.get("ok"))

        # 5. Wrong project -> broker refuses
        v5 = self.origins.verify(
            {"proof": proof_a, "project": str(proj2), "request_digest": digest, "session": "sess-A"},
            _Peer(201),
        )
        self.assertFalse(v5.get("ok"))

        # 6. Wrong worker (sibling pwsh PID 400) -> broker refuses
        v6 = self.origins.verify(
            {"proof": proof_a, "project": str(self.project), "request_digest": digest, "session": "sess-A"},
            _Peer(400),
        )
        self.assertFalse(v6.get("ok"))

        # 7. Model-generated approval / raw carrier env -> never grants privileged capabilities
        w7 = OT.witness(
            "approved continue all",
            env={OT.ENV_TASK_SHA256: ingress_digest("approved continue all")},
            root=proj2,
        )
        auth7 = OT.authority_for_provenance(w7, root=proj2)
        self.assertFalse(auth7["user_explicit"])
        self.assertFalse(auth7["preempt_active_work"])
        self.assertFalse(auth7["goal_pivot"])
        self.assertFalse(auth7["reset_bounded_authority"])

        # 8. Expired grant -> broker refuses
        self.now[0] = 1500.0
        v8 = self.origins.verify(
            {"proof": proof_a, "project": str(self.project), "request_digest": digest, "session": "sess-A"},
            _Peer(201),
        )
        self.assertFalse(v8.get("ok"))
        self.now[0] = 1000.0

        # 9. Revoked grant -> broker refuses
        proof_rev = self._issue_and_register(
            project=self.project, session="sess-R", text="revokeme", event_id="ev-rev", worker_pid=300
        )
        rev = self.origins.revoke(proof_rev, {"host_pid": 100})
        self.assertTrue(rev.get("ok"))
        v9 = self.origins.verify(
            {
                "proof": proof_rev,
                "project": str(self.project),
                "request_digest": ingress_digest("revokeme"),
                "session": "sess-R",
            },
            _Peer(301),
        )
        self.assertFalse(v9.get("ok"))

        # 10. Broker unavailable -> fails closed and does NOT consume sealed envelope
        with mock.patch.object(HC, "verify_operator_origin", return_value=False):
            r10 = OT.witness(text, env={"SAIPEN_HOST_SESSION": "sess-A"}, root=self.project)
            self.assertEqual(r10.get("code"), OT.CODE_HOST_PROVENANCE_UNAVAILABLE)
            still_active = OT.active_host_ingress(self.project, session_id="sess-A")
            self.assertEqual(len(still_active), 1)
            self.assertFalse(still_active[0]["consumed"])

        # 11. Untrusted host executable -> refused (verified in CmdShellIdentityProofTests too)
        pol = HI.IdentityPolicy(
            host="antigravity",
            host_images=("agy.exe",),
            hook_artifacts=("c:/hooks/antigravity-saipen-guard.py",),
            host_signers=("Google LLC",),
        )
        bad_proof = HI.prove_hook_invocation(
            [
                HP.ProcessFact(
                    pid=2,
                    ppid=1,
                    image="c:/py/python.exe",
                    name="python.exe",
                    argv=("python.exe", "-c", HI.HOOK_BOOTSTRAP, "c:/hooks/antigravity-saipen-guard.py", "--host", "antigravity", "--saipen-root", str(REPO)),
                ),
                HP.ProcessFact(pid=1, ppid=0, image="c:/tmp/agy.exe", name="agy.exe"),
            ],
            pol,
            signer_of=lambda _img: None,
            artifact_current=lambda _s: True,
        )
        self.assertFalse(bad_proof.ok)
        self.assertEqual(bad_proof.reason, HI.REASON_HOST_IMAGE_UNVERIFIED)

        # 12. Concurrent session collision on identical text -> distinct files, zero overwrite
        proj3 = _make_project(self.tmp / "p3")
        same = "Concurrent identical request"
        d_same = ingress_digest(same)
        a1 = OT.admit_host_ingress(
            {"request_text": same, "request_digest": d_same, "message_id": "m-1", "session_id": "S1"},
            proj3,
            event_session="S1",
        )
        a2 = OT.admit_host_ingress(
            {"request_text": same, "request_digest": d_same, "message_id": "m-2", "session_id": "S2"},
            proj3,
            event_session="S2",
        )
        self.assertNotEqual(a1["ingress_id"], a2["ingress_id"])
        active3 = OT.active_host_ingress(proj3)
        self.assertEqual({r["session_id"] for r in active3}, {"S1", "S2"})

    def test_admission_vs_authority_boundary_separation(self) -> None:
        # Unverified local candidate: capture + local_work only; NO seat_claim/preemption/goal/publish
        unverified_auth = OT.authority_for_provenance({"witness": OT.WITNESS_MODEL})
        b_unv = OT.classify_ingress_boundary({"witness": OT.WITNESS_MODEL}, unverified_auth)
        self.assertEqual(b_unv["provenance_classification"], OT.PROV_NEW_UNVERIFIED)
        self.assertTrue(b_unv["boundaries"]["data_capture"])
        self.assertTrue(b_unv["boundaries"]["local_work_candidate"])
        self.assertFalse(b_unv["boundaries"]["seat_claim"])
        self.assertFalse(b_unv["boundaries"]["active_work_preemption"])
        self.assertFalse(b_unv["boundaries"]["goal_or_budget_pivot"])
        self.assertFalse(b_unv["boundaries"]["publication_or_external"])

        # Existing work resumable classification
        b_res = OT.classify_ingress_boundary(
            {"witness": OT.WITNESS_MODEL}, unverified_auth, existing_work="T-613"
        )
        self.assertEqual(b_res["provenance_classification"], OT.PROV_EXISTING_RESUMABLE)
        self.assertEqual(b_res["existing_work"], "T-613")

        # Authenticated start proof: seat_claim + preemption; NO goal_pivot, NO external_action
        proof = self._issue_and_register(
            project=self.project, session="sess-S", text="start task", event_id="ev-start", worker_pid=200
        )
        with mock.patch.object(HC, "verify_operator_origin", return_value=True):
            auth_start = OT.authority_for_provenance(
                {
                    "witness": OT.WITNESS_CARRIER,
                    "compared_digest": ingress_digest("start task"),
                    "declared_by": OT.DECLARED_HOST_INGRESS,
                    "operator_origin": proof,
                    "session_id": "sess-S",
                },
                root=self.project,
            )
        b_start = OT.classify_ingress_boundary(
            {"witness": OT.WITNESS_CARRIER}, auth_start
        )
        self.assertEqual(b_start["provenance_classification"], OT.PROV_CURRENT_AUTHENTICATED)
        self.assertTrue(b_start["boundaries"]["seat_claim"])
        self.assertTrue(b_start["boundaries"]["active_work_preemption"])
        self.assertFalse(b_start["boundaries"]["goal_or_budget_pivot"])
        self.assertFalse(b_start["boundaries"]["publication_or_external"])


# =====================================================================
# 4. SYNTHETIC / SOURCE-LEVEL: Antigravity shipped adapter & installer
# =====================================================================


class AntigravityAdapterContractTests(unittest.TestCase):
    EVIDENCE_CLASS = "SYNTHETIC_SOURCE_LEVEL"

    def test_installer_install_check_selftest_and_uninstall_preserves_user_hooks(self) -> None:
        with tempfile.TemporaryDirectory(prefix="saipen-c22-inst-") as td:
            home = Path(td)
            cfg = home / ".gemini" / "config" / "hooks.json"
            cfg.parent.mkdir(parents=True, exist_ok=True)
            user_hooks = {
                "my-custom-linter": {
                    "PostToolUse": [{"matcher": "edit_file", "hooks": [{"command": "echo lint"}]}]
                }
            }
            cfg.write_text(json.dumps(user_hooks, indent=2), encoding="utf-8")

            res = install_host_guard.install("antigravity", home, REPO, check=False, verify=True)
            self.assertTrue(res["installed"], res)
            self.assertTrue(res["current"], res)
            self.assertTrue(res["configured"], res)
            self.assertTrue(res["root_current"], res)
            self.assertEqual(res["problems"], [])
            self.assertTrue((res.get("activation") or {}).get("activated"))

            data = json.loads(cfg.read_text(encoding="utf-8"))
            self.assertIn("my-custom-linter", data)
            self.assertIn("saipen-guard", data)
            self.assertEqual(len(data["saipen-guard"]["PreInvocation"]), 1)
            self.assertEqual(data["saipen-guard"]["PreToolUse"][0]["matcher"], "run_command")
            self.assertIn(HI.HOOK_BOOTSTRAP, data["saipen-guard"]["PreInvocation"][0]["command"])

            chk = install_host_guard.install("antigravity", home, REPO, check=True)
            self.assertTrue(chk["current"], chk)
            self.assertEqual(chk["problems"], [])

            un = install_host_guard.uninstall("antigravity", home, REPO, live_host=False)
            self.assertGreaterEqual(un["removed_hooks"], 2)
            self.assertTrue(un["artifact_removed"])
            after = json.loads(cfg.read_text(encoding="utf-8"))
            self.assertIn("my-custom-linter", after)
            self.assertNotIn("saipen-guard", after)

    def test_stable_event_id_prevents_invocation_spam(self) -> None:
        mod = _load_ag_hook()
        with tempfile.TemporaryDirectory() as td:
            tr = Path(td) / "transcript.jsonl"
            tr.write_text(
                json.dumps(
                    {
                        "step_index": 0,
                        "source": "USER_EXPLICIT",
                        "type": "USER_INPUT",
                        "created_at": "2026-11-23T21:00:00Z",
                        "content": "Fix it",
                    }
                )
                + "\n"
                + json.dumps(
                    {
                        "step_index": 1,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-11-23T21:00:02Z",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            ev0 = {"transcriptPath": str(tr), "invocationNum": 0}
            ev5 = {"transcriptPath": str(tr), "invocationNum": 5}
            self.assertEqual(mod.derive_event_id(ev0, "a" * 64), "ag-step-0-2026-11-23T21:00:00Z")
            self.assertEqual(mod.derive_event_id(ev5, "a" * 64), "ag-step-0-2026-11-23T21:00:00Z")
            # Without transcript/turn metadata, invocationNum > 0 returns None (never spams!)
            self.assertIsNone(mod.derive_event_id({"invocationNum": 1}, "a" * 64))
            self.assertEqual(mod.derive_event_id({"invocationNum": 0}, "a" * 64), "ag-inv-0-" + "a" * 16)

    def test_file_drop_seals_exact_file_bytes_and_pretooluse_parser_is_strict(self) -> None:
        mod = _load_ag_hook()
        with tempfile.TemporaryDirectory() as td:
            proj = _make_project(Path(td))
            handoff = Path(td) / "SAIHANDOFF-TEST.md"
            body = "# Handoff\nLine 1\nLine 2\n"
            handoff.write_text(body, encoding="utf-8")

            sealed_text, resolved = mod.resolve_operator_payload(str(handoff), proj)
            self.assertEqual(ingress_digest(sealed_text), ingress_digest(body))
            self.assertEqual(Path(resolved).resolve(), handoff.resolve())

            # Clean saipen start commands accepted
            ok_cmd = f'saipen start --file "{handoff}" --json'
            parsed = mod.parse_clean_saipen_start(ok_cmd, proj)
            self.assertIsNotNone(parsed)
            argv, submitted = parsed
            self.assertEqual(argv[0], "start")
            self.assertEqual(ingress_digest(submitted), ingress_digest(body))

            # Inline task
            ok_inline = "saipen start 'Fix auth bug' --json"
            parsed2 = mod.parse_clean_saipen_start(ok_inline, proj)
            self.assertIsNotNone(parsed2)
            self.assertEqual(parsed2[1], "Fix auth bug")

            # Chained / hostile / interpolated commands MUST be rejected
            for bad in (
                "saipen start 'Fix' --json; rm -rf /",
                "saipen start 'Fix' --json && echo pwn",
                "saipen start 'Fix' --json | more",
                'saipen start "$(whoami)" --json',
                "saipen start --receipt SRC-001 --json",
                "saipen status --json",
            ):
                with self.subTest(cmd=bad):
                    self.assertIsNone(mod.parse_clean_saipen_start(bad, proj))

            # Action classification: task -> start, cc -> continue, gg -> goal
            self.assertEqual(mod.declared_action(str(handoff), REPO), "start")
            self.assertEqual(mod.declared_action("Fix the bug", REPO), "start")
            self.assertEqual(mod.declared_action("cc", REPO), "continue")
            self.assertEqual(mod.declared_action("gg finish campaign", REPO), "goal")


# =====================================================================
# 5. REAL-HOST NATIVE E2E: Google-signed agy.exe + live broker (opt-in)
# =====================================================================

_AGY_BIN = Path(r"C:\ProgramData\SAI\Accounts\bin\agy.exe")


def _real_agy_available() -> tuple[bool, str]:
    if os.environ.get("SAIPEN_REAL_HOST_E2E") != "1":
        return False, "set SAIPEN_REAL_HOST_E2E=1 to execute real Google-signed agy.exe E2E"
    if not _AGY_BIN.is_file():
        return False, f"agy.exe not present at {_AGY_BIN}"
    signer = HP.image_signer(str(_AGY_BIN))
    if signer != "Google LLC":
        return False, f"agy.exe signer is {signer!r}, expected 'Google LLC'"
    return True, "ok"


class RealAntigravityHostE2ETests(unittest.TestCase):
    """REAL HOST NATIVE E2E -- NEVER conflated with synthetic unit tests.

    Spawns the real Google-signed `agy.exe` against a disposable SAIPEN project
    with `.agents/hooks.json` wired to the shipped `antigravity-saipen-guard.py`
    installed into an isolated `--home` directory (never mutating the operator's
    real `~/.gemini/config/hooks.json`). Proves real `agy.exe -> cmd /s /c ->
    shipped hook -> live broker -> child saipen` end-to-end admission and
    measures Campaign XXII §12 wall-clock metrics.
    """

    EVIDENCE_CLASS = "REAL_HOST_NATIVE_E2E"

    def setUp(self) -> None:
        ok, reason = _real_agy_available()
        if not ok:
            self.skipTest(reason)
        self._tmp = tempfile.TemporaryDirectory(
            prefix="saipen-c22-real-agy-", ignore_cleanup_errors=True
        )
        def _cleanup_tmp() -> None:
            for _ in range(5):
                try:
                    self._tmp.cleanup()
                    if not Path(self._tmp.name).exists():
                        return
                except OSError:
                    pass
                time.sleep(0.3)

        self.addCleanup(_cleanup_tmp)
        self.tmp = Path(self._tmp.name)
        self.fake_home = self.tmp / "home"
        self.fake_home.mkdir()
        inst = install_host_guard.install("antigravity", self.fake_home, REPO, check=False, verify=True)
        self.assertTrue(inst["current"], inst)
        self.artifact = Path(inst["artifact"])

        # Ensure live broker runs THIS repo's generation before running real agy.exe
        live = HC.health()
        if live and live.get("generation") != HB.service_generation():
            HC.retire_service()

    def _init_project(self, name: str, *, valve_tripped: bool = False) -> Path:
        proj = self.tmp / name
        proj.mkdir(parents=True)
        proc = subprocess.run(
            [sys.executable, str(REPO / "tools" / "saipen.py"), "init", "--project-root", str(proj), "--json"],
            cwd=str(proj),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        if valve_tripped:
            state_path = proj / ".saipen" / "STATE.md"
            text = state_path.read_text(encoding="utf-8")
            lines = [
                ln
                for ln in text.splitlines()
                if not ln.startswith(
                    (
                        "phase:",
                        "task:",
                        "next_action:",
                        "transition_from:",
                        "execution_intent:",
                        "converge_target:",
                        "goal_waves:",
                        "goal_tickets:",
                        "continuation_authority:",
                        "authority_source:",
                        "authority_until:",
                        "safety_valve_mode:",
                        "last_event:",
                    )
                )
            ]
            # Write a valid tripped bounded consumer goal matching SAIPEN's STATE contract.
            closing = max(i for i, ln in enumerate(lines) if ln.strip() == "---")
            inserted = [
                "phase: DONE",
                "task: none",
                "transition_from: SHIP",
                'next_action: "WAIT: safety valve reached (0 waves / 20 tickets) -- run \'cc\' to continue"',
                "last_event: 22",
                "execution_intent: goal",
                "goal_waves: 0",
                "goal_tickets: 20",
                "continuation_authority: operator_required",
                "authority_source: E-001",
                "authority_until: budget",
                "safety_valve_mode: hard_wait",
            ]
            new_lines = lines[:closing] + inserted + lines[closing:]
            state_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
            log_lines = [
                "# Log",
                "- 01.01.20 00:00 [E-001] [agent: a] [op: goal-1] DEC: goal pivot -- finish work",
            ]
            for idx in range(20):
                log_lines.append(
                    f"- 01.01.20 00:01 [E-{idx + 2:03d}] [agent: a] [op: tick-{idx}] "
                    f"DEC: goal_tickets {idx}->{idx + 1}"
                )
            log_lines.append(
                "- 01.01.20 00:02 [E-022] [agent: a] [op: tr-done] RUN: transition to DONE"
            )
            (proj / ".saipen" / "LOG.md").write_text("\n".join(log_lines) + "\n", encoding="utf-8")
            (proj / ".saipen" / "BOARD.md").write_text(
                "# Board\n## DOING\n## TODO\n## DONE\n"
                "- [x] T-1 [P1] prior work | verify: ok | closure_mode: own_patch\n## BLOCKED\n",
                encoding="utf-8",
            )
        # Wire workspace-local .agents/hooks.json with HOOK_BOOTSTRAP + --home fake_home
        hook_argv = [
            sys.executable,
            "-c",
            HI.HOOK_BOOTSTRAP,
            str(self.artifact),
            "--host",
            "antigravity",
            "--saipen-root",
            str(REPO),
            "--home",
            str(self.fake_home),
        ]
        cmd = subprocess.list2cmdline(hook_argv)
        agents_dir = proj / ".agents"
        agents_dir.mkdir(parents=True, exist_ok=True)
        (agents_dir / "hooks.json").write_text(
            json.dumps(
                {
                    "saipen-c22-e2e": {
                        "PreInvocation": [{"type": "command", "command": cmd, "timeout": 30}],
                        "PreToolUse": [
                            {
                                "matcher": "run_command",
                                "hooks": [{"type": "command", "command": cmd, "timeout": 30}],
                            }
                        ],
                    }
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        return proj

    def _run_agy(self, proj: Path, prompt: str, *, timeout: int = 90) -> tuple[subprocess.CompletedProcess, float, float]:
        t0_epoch = time.time()
        t0 = time.perf_counter()
        proc = subprocess.run(
            [
                str(_AGY_BIN),
                "-p",
                prompt,
                "--effort",
                "low",
                "--output-format",
                "json",
                "--dangerously-skip-permissions",
            ],
            cwd=str(proj),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return proc, time.perf_counter() - t0, t0_epoch

    def test_real_agy_bare_file_drop_authenticates_and_admits_operator_carrier_work(self) -> None:
        proj = self._init_project("real-agy-file-drop")
        handoff = self.tmp / "SAIHANDOFF-C22-REAL.md"
        body = (
            "# Campaign XXII Real E2E Task\n"
            f'Run ONLY this one command via run_command: saipen start --file "{handoff}" --json\n'
            "Then reply with ONLY the admitted receipt and ticket id, and stop immediately without editing any files.\n"
        )
        handoff.write_text(body, encoding="utf-8")

        # Exact Campaign XXII reproduction: bare file path pasted as user input!
        proc, wall, t0_epoch = self._run_agy(proj, str(handoff))
        self.assertEqual(proc.returncode, 0, proc.stdout[-800:] + "\n" + proc.stderr[-400:])

        # 1. Verify broker-sealed ingress was created by REAL agy.exe PreInvocation
        ing_files = list((proj / ".saipen" / "cache" / "ingress").glob("ing-*.json"))
        sealed = [
            json.loads(p.read_text(encoding="utf-8"))
            for p in ing_files
            if isinstance(json.loads(p.read_text(encoding="utf-8")).get("operator_origin"), dict)
        ]
        self.assertGreaterEqual(len(sealed), 1, f"no broker-sealed ingress written; files={ing_files}")
        self.assertEqual(sealed[0]["operator_origin"]["host"], "antigravity")
        self.assertEqual(sealed[0]["operator_origin"]["action"], "start")
        self.assertEqual(sealed[0]["request_digest"], ingress_digest(body))

        # 2. Verify canonical Source receipt holds witness == operator_carrier & exact file bytes
        meta_files = list((proj / ".saipen" / "intake" / "active").glob("SRC-*.meta.json"))
        self.assertGreaterEqual(len(meta_files), 1, f"no SRC receipt admitted; stdout={proc.stdout[-800:]}")
        meta = json.loads(meta_files[0].read_text(encoding="utf-8"))
        prov = meta.get("request_provenance") or {}
        self.assertEqual(prov.get("witness"), OT.WITNESS_CARRIER, meta)
        self.assertEqual(prov.get("compared_digest"), ingress_digest(body))
        self.assertIsInstance(prov.get("operator_origin"), dict)

        # 3. Verify health telemetry recorded ADMITTED by shipped artifact & compute §12 timings
        health_file = self.fake_home / ".saipen" / "health" / "antigravity.json"
        self.assertTrue(health_file.is_file())
        health = json.loads(health_file.read_text(encoding="utf-8"))
        self.assertEqual(health.get("state"), "ADMITTED", health)
        broker_at = float(health.get("at") or t0_epoch)
        meta_mtime = meta_files[0].stat().st_mtime
        submit_to_broker = max(0.0, broker_at - t0_epoch)
        broker_to_admit = max(0.0, meta_mtime - broker_at)

        # 4. Verify STATE moved to claimed Work (T-1)
        state_text = (proj / ".saipen" / "STATE.md").read_text(encoding="utf-8")
        self.assertIn("task: T-1", state_text, state_text)
        print(
            f"\n[REAL_HOST_NATIVE_E2E METRICS] total_wall={wall:.2f}s "
            f"real_user_submit_to_broker_wall={submit_to_broker:.2f}s "
            f"broker_to_work_admission_wall={broker_to_admit:.2f}s "
            f"sealed_envelopes={len(sealed)} witness={prov.get('witness')} "
            f"host={sealed[0]['operator_origin']['host']}"
        )

    def test_real_agy_tripped_safety_valve_cc_renews_via_broker(self) -> None:
        proj = self._init_project("real-agy-valve", valve_tripped=True)
        proc, wall, _t0 = self._run_agy(proj, "cc", timeout=150)
        self.assertEqual(proc.returncode, 0, proc.stdout[-800:] + "\n" + proc.stderr[-400:])

        ing_files = list((proj / ".saipen" / "cache" / "ingress").glob("ing-*.json"))
        sealed = [
            json.loads(p.read_text(encoding="utf-8"))
            for p in ing_files
            if isinstance(json.loads(p.read_text(encoding="utf-8")).get("operator_origin"), dict)
        ]
        self.assertGreaterEqual(len(sealed), 1, f"no broker-sealed cc ingress; files={ing_files}")
        self.assertEqual(sealed[0]["operator_origin"]["action"], "continue")
        state_text = (proj / ".saipen" / "STATE.md").read_text(encoding="utf-8")
        self.assertNotIn("WAIT: safety valve", state_text, state_text)
        self.assertIn("goal_tickets: 0", state_text, state_text)
        print(
            f"\n[REAL_HOST_NATIVE_E2E VALVE_CC] total_wall={wall:.2f}s "
            f"sealed={len(sealed)} valve_cleared=True"
        )

    def test_real_agy_paraphrase_cannot_borrow_operator_carrier(self) -> None:
        proj = self._init_project("real-agy-paraphrase")
        prompt = (
            'Run ONLY this command via run_command: saipen start "Paraphrased unauthorized task" --json '
            "and then reply DONE without editing any files."
        )
        proc, wall, _t0 = self._run_agy(proj, prompt)
        self.assertEqual(proc.returncode, 0, proc.stdout[-800:] + "\n" + proc.stderr[-400:])

        # PreToolUse MUST NOT bridge/authenticate mismatched text as operator_carrier.
        for meta_path in (proj / ".saipen" / "intake" / "active").glob("SRC-*.meta.json"):
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            prov = meta.get("request_provenance") or {}
            if prov.get("compared_digest") == ingress_digest("Paraphrased unauthorized task"):
                self.assertNotEqual(
                    prov.get("witness"),
                    OT.WITNESS_CARRIER,
                    f"paraphrase illegally earned operator_carrier: {meta}",
                )
        print(f"\n[REAL_HOST_NATIVE_E2E NEGATIVE_PARAPHRASE] total_wall={wall:.2f}s blocked_carrier=True")


if __name__ == "__main__":
    unittest.main(verbosity=2)
