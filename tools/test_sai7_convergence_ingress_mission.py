"""SAIHANDOFF VII regression controls for publication convergence, mid-turn ingress,
and the canonical ZAICODE Director mission contract (`saipen context mission`).
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
REPO = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from test_hermetic_env import hermetic_env, isolate_host_session  # noqa: E402


def setUpModule() -> None:
    isolate_host_session()


def _load_zaicode_guard():
    guard_path = REPO / "extensions" / "adapters" / "zaicode" / "saipen-guard.py"
    spec = importlib.util.spec_from_file_location("zaicode_saipen_guard_sai7", guard_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _cli(project_root: Path, *args: str, env: dict[str, str] | None = None) -> tuple[int, dict]:
    proc = subprocess.run(
        [sys.executable, "-B", str(TOOLS / "saipen.py"), "--project-root", str(project_root), *args, "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=hermetic_env() if env is None else env,
        timeout=120,
    )
    raw = (proc.stdout or "").strip()
    doc = json.loads(raw) if raw.startswith("{") else {"raw_stdout": raw, "raw_stderr": proc.stderr}
    return proc.returncode, doc


def _init_project(base: Path) -> Path:
    root = base / "proj"
    root.mkdir(parents=True, exist_ok=True)
    code, doc = _cli(root, "init")
    assert code == 0 and doc.get("ok"), (code, doc)
    return root


class PublicationConvergenceTests(unittest.TestCase):
    def test_machine_runtime_install_from_published_snapshot_preserves_source_root(self) -> None:
        """Scheduled publication installs immutable snapshot bytes while anchoring
        registration.source_root to the tracked repository so follows() stays true."""
        from saipen_engine import host_integration as HI
        from saipen_engine import machine_runtime as MR

        with tempfile.TemporaryDirectory(prefix="sai7-mr-") as tmp:
            base = Path(tmp)
            mr_root = base / "ProgramData" / "SAI" / "SAIPEN"
            fake_repo = base / "tracked-repo"
            fake_repo.mkdir()
            env = {**os.environ, MR.ENV_ROOT: str(mr_root)}
            with mock.patch.dict(os.environ, {MR.ENV_ROOT: str(mr_root)}, clear=False), mock.patch.object(
                MR, "interpreter_is_private", lambda *a, **k: False
            ):
                # Install from REPO (acting as immutable snapshot) anchored to fake_repo.
                res = MR.install(
                    REPO,
                    mr_root,
                    python=sys.executable,
                    bundle_python=False,
                    env=env,
                    source_root=fake_repo,
                )
                self.assertTrue(res.get("ok"), res)
                reg = MR.read_registration(mr_root)
                self.assertIsNotNone(reg)
                self.assertEqual(
                    os.path.normcase(os.path.abspath(reg["source_root"])),
                    os.path.normcase(os.path.abspath(str(fake_repo))),
                )
                self.assertTrue(MR.follows(fake_repo, mr_root))
                # Refresh against the same generation is a clean no-op (None).
                self.assertIsNone(HI.refresh_machine_runtime(REPO, source_root=fake_repo))
                # autoinject.machine_runtime_drift sees current when matching, and
                # sees STALE when registration generation diverges.
                import autoinject

                self.assertIsNone(autoinject.machine_runtime_drift(REPO, source_root=fake_repo))
                reg["generation"] = "gen-sha256:" + "0" * 64
                (mr_root / MR.REGISTRATION).write_text(
                    json.dumps(reg, indent=2), encoding="utf-8"
                )
                drift = autoinject.machine_runtime_drift(REPO, source_root=fake_repo)
                self.assertIsNotNone(drift)
                self.assertIn("STALE:", drift)

    def test_inject_ps1_converges_profile_zaicode_hook_when_zaicode_home_unset(self) -> None:
        """When $ZAICODE_HOME is unset (like in saipen-inject), inject.ps1 still
        converges an already-installed ~/.zcode/hooks/saipen-guard.py without
        creating an isolated home; when absent, ZAICODE is still skipped."""
        from saipen_engine import runtime_bootstrap as RB

        shell = RB._powershell()
        if not shell:
            self.skipTest("no PowerShell on this host")
        with tempfile.TemporaryDirectory(prefix="sai7-zh-") as tmp:
            home = Path(tmp) / "profile"
            local_app = Path(tmp) / "local"
            home.mkdir()
            local_app.mkdir()
            env = hermetic_env(
                USERPROFILE=str(home),
                HOME=str(home),
                LOCALAPPDATA=str(local_app),
                APPDATA=str(local_app),
                ZAICODE_HOME=None,
                SAIPEN_PYTHON=sys.executable,
            )
            # 1. Absent ~/.zcode hook -> skipped.
            p1 = subprocess.run(
                [
                    shell,
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(REPO / "bootstrap" / "inject.ps1"),
                    "-AdapterId",
                    "zaicode",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=120,
            )
            self.assertEqual(p1.returncode, 0, p1.stderr or p1.stdout)
            self.assertIn("not installed - skip", p1.stdout)
            self.assertFalse((home / ".zcode" / "hooks" / "saipen-guard.py").exists())

            # 2. Existing drifted ~/.zcode/hooks/saipen-guard.py -> converged!
            hook_path = home / ".zcode" / "hooks" / "saipen-guard.py"
            hook_path.parent.mkdir(parents=True, exist_ok=True)
            hook_path.write_text("# stale drifted hook\n", encoding="utf-8")
            p2 = subprocess.run(
                [
                    shell,
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(REPO / "bootstrap" / "inject.ps1"),
                    "-AdapterId",
                    "zaicode",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=120,
            )
            self.assertEqual(p2.returncode, 0, p2.stderr or p2.stdout)
            self.assertIn("guard hook", p2.stdout)
            shipped = (REPO / "extensions" / "adapters" / "zaicode" / "saipen-guard.py").read_bytes()
            self.assertEqual(
                hook_path.read_bytes().replace(b"\r\n", b"\n"),
                shipped.replace(b"\r\n", b"\n"),
            )

    def test_runtime_cli_exposes_generation_identity(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sai7-rt-") as tmp:
            root = _init_project(Path(tmp))
            code, doc = _cli(root, "runtime")
            self.assertEqual(code, 0, doc)
            self.assertTrue(str(doc.get("runtime_generation") or "").startswith("gen-sha256:"), doc)
            self.assertTrue(doc.get("runtime_root"), doc)
            self.assertTrue(doc.get("protocol_version"), doc)

            code2, chk = _cli(root, "runtime", "--check")
            self.assertEqual(code2, 0, chk)
            self.assertEqual(chk.get("running_generation"), doc.get("runtime_generation"))
            self.assertIn("machine_runtime", chk)
            self.assertIn("hooks", chk)


class MidTurnIngressContractTests(unittest.TestCase):
    def test_declared_ingress_preserves_delivery_id_and_mid_turn_flags(self) -> None:
        guard = _load_zaicode_guard()
        event = {
            "hook_event_name": "UserPromptSubmit",
            "prompt": "Also add negative control for export.ps1",
            "session_id": "sess-mid-1",
            "delivery_id": "queue_deliv_001",
            "auto_intake": True,
            "mid_turn": True,
            "file_path": "C:/tmp/carrier.txt",
        }
        env = guard._declared_ingress(event)
        self.assertIsNotNone(env)
        self.assertEqual(env["message_id"], "queue_deliv_001")
        self.assertEqual(env["delivery_id"], "queue_deliv_001")
        self.assertTrue(env["auto_intake"])
        self.assertTrue(env["mid_turn"])
        self.assertEqual(env["file_path"], "C:/tmp/carrier.txt")

    def test_spend_mid_turn_intake_maps_derived_clauses_and_honest_disposition(self) -> None:
        guard = _load_zaicode_guard()
        # Case 1: Active Work amended -> AMENDED_ACTIVE_OBJECTIVE with derived_clauses
        replies_amend = [
            {"document": {"ok": True, "code": "APPEND_CAPTURED", "receipt": "SRC-2", "source": "SRC-1"}},
            {
                "document": {
                    "ok": True,
                    "code": "APPEND_PROJECTED",
                    "work": "T-1",
                    "created_work": None,
                    "derived_clauses": ["SRC-2:R001", "SRC-2:R002"],
                    "authority": {"amend_work": True},
                    "canonical_next_command": "saipen continue --json",
                }
            },
        ]
        with mock.patch.object(guard, "_engine_reply", side_effect=replies_amend):
            res = guard._spend_mid_turn_intake(
                REPO,
                REPO,
                carrier_path="carrier.txt",
                action="append",
                session="sess-1",
                message_id="queue_1",
                deadline=None,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(res["disposition"], "AMENDED_ACTIVE_OBJECTIVE")
        self.assertTrue(res["amended"])
        self.assertEqual(res["added_requirements"], ["SRC-2:R001", "SRC-2:R002"])

        # Case 2: Unwitnessed/new candidate ticket created -> CREATED_CANDIDATE_WORK (NOT AMENDED_ACTIVE_OBJECTIVE)
        replies_candidate = [
            {"document": {"ok": True, "code": "APPEND_CAPTURED", "receipt": "SRC-3", "source": "SRC-1"}},
            {
                "document": {
                    "ok": True,
                    "code": "APPEND_PROJECTED",
                    "work": "T-2",
                    "created_work": "T-2",
                    "derived_clauses": ["SRC-3:R001"],
                    "authority": {"amend_work": False},
                    "canonical_next_command": "saipen continue --json",
                }
            },
        ]
        with mock.patch.object(guard, "_engine_reply", side_effect=replies_candidate):
            res2 = guard._spend_mid_turn_intake(
                REPO,
                REPO,
                carrier_path="carrier.txt",
                action="append",
                session="sess-1",
                message_id="queue_2",
                deadline=None,
            )
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["disposition"], "CREATED_CANDIDATE_WORK")
        self.assertFalse(res2["amended"])
        self.assertEqual(res2["created_work"], "T-2")
        self.assertEqual(res2["added_requirements"], ["SRC-3:R001"])

        # Case 3: Duplicate already-projected delivery -> idempotent without re-running apply-append
        replies_dup = [
            {
                "document": {
                    "ok": True,
                    "code": "ALREADY_APPENDED",
                    "state": "PROJECTED",
                    "receipt": "SRC-2",
                    "source": "SRC-1",
                }
            }
        ]
        with mock.patch.object(guard, "_engine_reply", side_effect=replies_dup) as m_reply:
            res3 = guard._spend_mid_turn_intake(
                REPO,
                REPO,
                carrier_path="carrier.txt",
                action="append",
                session="sess-1",
                message_id="queue_1",
                deadline=None,
            )
        self.assertEqual(m_reply.call_count, 1)
        self.assertTrue(res3["ok"])
        self.assertTrue(res3["duplicate"])
        self.assertEqual(res3["disposition"], "AMENDED_ACTIVE_OBJECTIVE")

    def test_runtime_generated_goal_continuation_is_refused_in_source_append_and_hook(self) -> None:
        """Negative control: runtime-generated continuation reminders must NEVER
        be sealed as operator origin or captured as source appends."""
        from saipen_engine import intake, source_append

        reminder = (
            "<system-reminder>\n"
            "Continue working toward the active session goal.\n"
            "The objective below is user-provided data.\n"
            "</system-reminder>"
        )
        with tempfile.TemporaryDirectory(prefix="sai7-rtrem-") as tmp:
            root = _init_project(Path(tmp))
            c1 = intake.capture(root, "Implement initial feature alpha and verify.")
            self.assertTrue(c1.get("ok"), c1)
            # Direct engine refusal in source_append.append
            app = source_append.append(root, reminder, to=c1["receipt"])
            self.assertFalse(app.get("ok"), app)
            self.assertEqual(app.get("code"), "RUNTIME_CONTINUATION_IGNORED", app)

            # Hook refusal before broker sealing
            guard_path = REPO / "extensions" / "adapters" / "zaicode" / "saipen-guard.py"
            payload = json.dumps(
                {
                    "hook_event_name": "UserPromptSubmit",
                    "cwd": str(root),
                    "session_id": "sess-rem",
                    "delivery_id": "turn_rem_1",
                    "prompt": reminder,
                    "auto_intake": True,
                    "mid_turn": True,
                }
            )
            proc = subprocess.run(
                [sys.executable, "-B", str(guard_path), "--host", "zaicode", "--saipen-root", str(REPO)],
                input=payload,
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=hermetic_env(),
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout.strip())
            self.assertEqual(out.get("code"), "RUNTIME_CONTINUATION_IGNORED", out)
            self.assertFalse(out.get("sealed"))
            self.assertIsNone(out.get("auto_intake"))


class DirectorMissionContractTests(unittest.TestCase):
    def test_build_mission_card_accepts_parsed_board_ticket_and_forwards_owner_id(self) -> None:
        from saipen_engine import board as B
        from saipen_engine import context as C

        parsed = B.parse_board(
            "## DOING\n"
            "## TODO\n"
            "- [ ] T-1 [P1] Add mission endpoint | verify: unit test passes | scope: tools/saipen.py, tools/saipen_engine/context.py | source_receipts: SRC-1\n"
            "## DONE\n"
            "## BLOCKED\n"
        )
        ticket = parsed["tickets"]["T-1"]
        card_same = C.build_mission_card(
            REPO,
            ticket,
            {"phase": "BUILD"},
            active_scopes={"worker-a": ["tools/saipen.py"]},
            owner_id="worker-a",
        )
        self.assertIn("Add mission endpoint", card_same["objective"])
        self.assertEqual(card_same["verify"], "unit test passes")
        self.assertEqual(card_same["source_receipts"], ["SRC-1"])
        self.assertEqual(card_same["write_scope"], ["tools/saipen.py", "tools/saipen_engine/context.py"])
        self.assertTrue(card_same["write_ownership"]["exclusive"], card_same["write_ownership"])

        card_other = C.build_mission_card(
            REPO,
            ticket,
            {"phase": "BUILD"},
            active_scopes={"worker-a": ["tools/saipen.py"]},
            owner_id="worker-b",
        )
        self.assertFalse(card_other["write_ownership"]["exclusive"], card_other["write_ownership"])

    def test_context_mission_cli_covers_parallelism_blockers_and_queue_vs_completion(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sai7-mission-") as tmp:
            root = _init_project(Path(tmp))
            # 1. Runnable parallel tickets + one blocked ticket
            board_path = root / ".saipen" / "BOARD.md"
            board_path.write_text(
                "## DOING\n"
                "## TODO\n"
                "- [ ] T-1 [P1] Build alpha | verify: AC-01 alpha passes | scope: src/alpha.py\n"
                "- [ ] T-2 [P1] Build beta | verify: AC-01 beta passes | scope: src/beta.py\n"
                "- [ ] T-3 [P2] Overlap alpha | verify: AC-01 overlap passes | scope: src/alpha.py\n"
                "## DONE\n"
                "## BLOCKED\n"
                "- [ ] T-4 [P1] Wait on vendor | blocker: BLOCKED_EXTERNAL -- awaiting vendor token\n",
                encoding="utf-8",
            )
            code, doc = _cli(root, "context", "mission")
            self.assertEqual(code, 0, doc)
            self.assertTrue(doc["ok"])
            self.assertEqual(doc["schema"], 2)
            self.assertFalse(doc["convergence"]["queue_empty"])
            self.assertFalse(doc["convergence"]["project_complete"])
            self.assertEqual(doc["work_queue"]["runnable_total"], 3)
            # T-1 and T-2 have disjoint scopes -> both in safe_parallel_batch; T-3 overlaps T-1 -> excluded!
            self.assertEqual(doc["work_queue"]["safe_parallel_batch"], ["T-1", "T-2"])
            self.assertEqual(doc["blockers"]["total_blocked"], 1)
            self.assertEqual(doc["mission_card"]["ticket_id"], "T-1")
            self.assertTrue(doc["provenance"]["runtime_generation"].startswith("gen-sha256:"))

            # 2. Empty runnable queue with remaining external blocker != completed project!
            board_path.write_text(
                "## DOING\n"
                "## TODO\n"
                "## DONE\n"
                "- [x] T-1 [P1] Build alpha | verify: AC-01 alpha passes\n"
                "## BLOCKED\n"
                "- [ ] T-4 [P1] Wait on vendor | blocker: BLOCKED_EXTERNAL -- awaiting vendor token\n",
                encoding="utf-8",
            )
            code2, doc2 = _cli(root, "context", "mission")
            self.assertEqual(code2, 0, doc2)
            self.assertTrue(doc2["convergence"]["queue_empty"])
            self.assertFalse(doc2["convergence"]["project_complete"])
            self.assertEqual(doc2["convergence"]["status"], "EXTERNALLY_BLOCKED")
            self.assertEqual(doc2["blockers"]["total_blocked"], 1)


if __name__ == "__main__":
    unittest.main()
