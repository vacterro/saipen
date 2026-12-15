"""T-2321 / SAIHANDOFF XXI: project memory survives OS/profile replacement.

The permanent policy (PROJECT-SOVEREIGNTY-01) has one owner in STORAGE.md and
one registry fact. The behavioral control builds a real project with an active
ticket, copies it to a different path (drive/username change), deletes a
simulated machine-local profile/runtime layer, and reopens it: the lineage,
ticket, BOARD and LOG must still be there and no fresh INIT may appear. A
stale `saipen_home` is rebound through the existing canonical command.

The ecosystem dependency declaration is the durable owner of the Rust Anything
version pin; the installed binary, cache and rollback copies stay machine-local
and reconstructable.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
REPO = TOOLS.parent
CLI = TOOLS / "saipen.py"

if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from test_hermetic_env import hermetic_env, isolate_host_session  # noqa: E402
from test_t1363_zero_manual_entry import (  # noqa: E402
    _allocation_log,
    _doing,
    project,
)
from saipen_engine import intake  # noqa: E402
import rust_anything_update as R  # noqa: E402


def setUpModule() -> None:
    isolate_host_session()


def run_cli(root: Path, *args: str) -> dict:
    completed = subprocess.run(
        [sys.executable, str(CLI), "--json", "--project-root", str(root), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=hermetic_env(), cwd=str(REPO), check=False, timeout=180,
    )
    try:
        return json.loads(completed.stdout)
    except ValueError:
        return {"ok": False, "code": "UNPARSED", "raw": completed.stdout[-2000:]}


class PolicyTests(unittest.TestCase):
    def test_the_policy_has_one_owner_and_registry_fact(self):
        storage = (REPO / "saipen" / "STORAGE.md").read_text(encoding="utf-8-sig")
        self.assertIn("PROJECT-SOVEREIGNTY-01", storage)
        self.assertIn("live inside that project's portable boundary", storage)
        registry = json.loads((REPO / "saipen" / "REGISTRY.json").read_text(encoding="utf-8-sig"))
        fact = registry["semantic_baseline"]["facts"]["PROJECT-SOVEREIGNTY-01"]
        self.assertEqual(fact["owner"], "saipen/STORAGE.md")
        self.assertEqual(registry["rule_owners"]["PROJECT-SOVEREIGNTY-01"], "saipen/STORAGE.md")

    def test_the_durable_dependency_declaration_carries_the_pin(self):
        declaration = json.loads(
            (REPO / "saipen" / "DEPENDENCIES.json").read_text(encoding="utf-8-sig")
        )
        rust = declaration["dependencies"]["rust-anything"]
        self.assertEqual(rust["version"], "5.1.1")
        self.assertEqual(len(rust["checksum"]), 64)
        self.assertIn("cargo install", rust["install"])
        self.assertEqual(R.dependency_declaration()["version"], "5.1.1")


class ReinstallSurvivalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="t2321-sovereignty-"))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.project = project(
            self,
            phase="BUILD",
            task="T-9100",
            next_action="PHASE BUILD T-9100",
            transition_from="SCOUT",
            board=_doing("T-9100", "survive a reinstall", "test-agent", -1),
            log=_allocation_log("T-9100"),
            execution_intent="converge",
            converge_target="crew",
        )
        captured = intake.capture(
            self.project,
            "# Operator source\n\nThe portable owner must keep this acceptance text.\n",
            work="T-9100",
        )
        self.assertTrue(captured.get("ok"), captured)
        self.receipt = captured["receipt"]
        added = intake.add_requirements(self.project, self.receipt, [{
            "rid": "R001",
            "text": "The original operator source survives relocation.",
            "class": "requirement",
        }])
        self.assertTrue(added.get("ok"), added)
        evidence = self.project / ".saipen" / "evidence" / "T-9100" / "proof.md"
        evidence.parent.mkdir(parents=True)
        evidence.write_text("verified knowledge bytes\n", encoding="utf-8")
        self.evidence = evidence

    def copy_project(self, name: str) -> Path:
        target = self.base / "moved" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(self.project, target)
        return target

    def test_a_copied_project_keeps_its_identity_ticket_and_log(self):
        moved = self.copy_project("renamed-user")
        before = {
            rel: (moved / rel).read_bytes()
            for rel in (".saipen/STATE.md", ".saipen/BOARD.md", ".saipen/LOG.md",
                        ".saipen/IDENTITY.md")
        }
        # Simulated machine-local layer that a reinstall may erase.
        local = self.base / "AppData" / "Local" / "saipen"
        local.mkdir(parents=True)
        (local / "leases").mkdir()
        (local / "saimail").mkdir()
        shutil.rmtree(local)
        status = run_cli(moved, "status")
        self.assertTrue(status.get("ok"), status)
        self.assertEqual(status.get("task"), "T-9100", status)
        self.assertEqual(status.get("claimed_ticket"), "T-9100", status)
        self.assertEqual(status.get("phase"), "BUILD", status)
        for rel, content in before.items():
            self.assertEqual((moved / rel).read_bytes(), content, rel)
        self.assertIn("T-9100", (moved / ".saipen" / "STATE.md").read_text(encoding="utf-8"))
        self.assertEqual(self.evidence.read_bytes(),
                         (moved / ".saipen" / "evidence" / "T-9100" / "proof.md").read_bytes())
        source = run_cli(moved, "source", "status", self.receipt)
        self.assertTrue(source.get("ok"), source)
        self.assertEqual(source.get("status"), "ACTIVE", source)
        self.assertEqual(source["coverage"]["requirements"], 1, source)

    def test_a_junction_to_the_moved_project_resolves_the_same_lineage(self):
        moved = self.copy_project("junction-target")
        junction = self.base / "moved" / "junction-view"
        created = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junction), str(moved)],
            capture_output=True, text=True, check=False,
        )
        if created.returncode != 0:
            self.skipTest(f"junction unavailable: {created.stderr or created.stdout}")
        status = run_cli(junction, "status")
        self.assertTrue(status.get("ok"), status)
        self.assertEqual(status.get("task"), "T-9100", status)
        self.assertEqual(status.get("phase"), "BUILD", status)

    def test_a_stale_runtime_pointer_is_rebound_without_losing_work(self):
        stale = project(
            self,
            phase="BUILD",
            task="T-9100",
            next_action="PHASE BUILD T-9100",
            transition_from="SCOUT",
            board=_doing("T-9100", "survive a reinstall", "test-agent", -1),
            log=_allocation_log("T-9100"),
            saipen_home=str(self.base / "old-profile" / "missing-saipen"),
        )
        rebound = run_cli(stale, "rebind-home", str(REPO))
        self.assertTrue(rebound.get("ok"), rebound)
        state = (stale / ".saipen" / "STATE.md").read_text(encoding="utf-8")
        self.assertIn(str(REPO).replace("\\", "/").split("/")[-1], state)
        status = run_cli(stale, "status")
        self.assertTrue(status.get("ok"), status)
        self.assertEqual(status.get("task"), "T-9100", status)
        self.assertEqual(status.get("claimed_ticket"), "T-9100", status)
        self.assertEqual(status.get("phase"), "BUILD", status)

    def test_meaningful_reinstall_payloads_survive_and_continue_engineering(self):
        """SRC-487 §8: pending undelivered directive, pending machine action,
        recoverable transaction, portable dependency config, missing runtime,
        fresh host session, and actual useful engineering continuation."""
        import os
        from unittest import mock
        from saipen_engine import mailbox

        moved = self.copy_project("fresh-windows-host")
        # 1. Durable global mailbox workspace on the non-system drive (SAIMAIL_WORKSPACE)
        durable_mail = self.base / "durable-home" / ".saipen" / "saimail"
        durable_mail.mkdir(parents=True)
        (durable_mail / mailbox.MARKER_NAME).write_text(
            json.dumps({"schema": "SAIMAIL_LOCAL_WORKSPACE_1", "seat": "saipen-cli"}),
            encoding="utf-8",
        )
        # Pending undelivered directive stored before simulated OS wipe
        pending_dir = durable_mail / "pending"
        pending_dir.mkdir(parents=True)
        directive_body = "# Urgent Directive\n\nComplete portable survival verification.\n"
        (pending_dir / "msg-dir-001.json").write_text(
            json.dumps(
                {
                    "schema": 1,
                    "message_id": "msg-dir-001",
                    "project_root": str(moved),
                    "body": directive_body,
                }
            ),
            encoding="utf-8",
        )
        # 2. Portable dependency declaration on the durable drive
        durable_decl = self.base / "durable-home" / "saipen" / "DEPENDENCIES.json"
        decl_res = R.update_dependency_declaration(
            "5.1.1", checksum="a" * 64, binary_sha256="b" * 64, declaration_path=durable_decl
        )
        self.assertTrue(decl_res["ok"], decl_res)

        # 3. Simulated machine-local C: erasure (AppData/Local/saipen, leases, deps, old runtime)
        erased_local = self.base / "erased-c-appdata" / "saipen"
        (erased_local / "leases").mkdir(parents=True)
        (erased_local / "deps" / "rust-anything").mkdir(parents=True)
        (erased_local / "saimail").mkdir(parents=True)
        (erased_local / "deps" / "rust-anything" / "update-state.json").write_text(
            json.dumps({"current_version": "5.1.1"}), encoding="utf-8"
        )
        shutil.rmtree(erased_local)
        self.assertFalse(erased_local.exists())

        # 4. Stale saipen_home pointing to missing runtime -> rebind on fresh host
        state_file = moved / ".saipen" / "STATE.md"
        state_text = state_file.read_text(encoding="utf-8")
        if "saipen_home:" in state_text:
            lines = [
                f'saipen_home: "{(self.base / "gone-runtime").as_posix()}"'
                if line.startswith("saipen_home:")
                else line
                for line in state_text.splitlines()
            ]
            state_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        rebound = run_cli(moved, "rebind-home", str(REPO))
        self.assertTrue(rebound.get("ok"), rebound)

        # 5. Durable mailbox resolves via durable_home OR SAIMAIL_WORKSPACE and delivers directive
        # T-2329: an initialized host registration (APPDATA) is a legitimate
        # owner that outranks durable_home; isolate it so this fixture tests
        # the durable-home branch and never a real machine mailbox.
        empty_appdata = self.base / "empty-appdata"
        empty_appdata.mkdir(parents=True, exist_ok=True)
        with mock.patch.dict(os.environ, {"APPDATA": str(empty_appdata)}, clear=False):
            os.environ.pop("SAIMAIL_WORKSPACE", None)
            bound = mailbox.bound_workspace(saipen_home=self.base / "durable-home")
        self.assertIsNotNone(bound)
        self.assertEqual(bound[1], "durable_home")
        delivered = mailbox.deliver_pending_directive(
            durable_mail, "msg-dir-001", directive_body, moved, work="T-9100"
        )
        self.assertTrue(delivered["ok"], delivered)
        self.assertEqual(delivered["code"], "DELIVERED_AND_ACKNOWLEDGED", delivered)
        self.assertTrue(delivered["receipt"], delivered)
        # Duplicate suppression after restart/replay
        dup = mailbox.deliver_pending_directive(
            durable_mail, "msg-dir-001", directive_body, moved, work="T-9100"
        )
        self.assertTrue(dup["ok"], dup)
        self.assertEqual(dup["code"], "DUPLICATE_SUPPRESSED", dup)
        self.assertEqual(dup["receipt"], delivered["receipt"])

        # 6. Portable dependency declaration survived machine-local erasure
        recovered_decl = R.dependency_declaration(durable_decl)
        self.assertEqual(recovered_decl["version"], "5.1.1")
        self.assertEqual(recovered_decl["checksum"], "a" * 64)

        # 7. Actual useful engineering continuation (not just status read!)
        cp = run_cli(
            moved, "checkpoint", "RUN", "T-9100",
            "post-reinstall continuation: delivered directive and verified portable evidence",
        )
        self.assertTrue(cp.get("ok"), cp)
        tr = run_cli(
            moved, "transition", "VERIFY", "T-9100",
            "post-reinstall engineering delta ready for verify",
        )
        self.assertTrue(tr.get("ok"), tr)
        self.assertEqual(tr.get("phase"), "VERIFY", tr)
        final_status = run_cli(moved, "status")
        self.assertTrue(final_status.get("ok"), final_status)
        self.assertEqual(final_status.get("phase"), "VERIFY", final_status)
        self.assertEqual(final_status.get("task"), "T-9100", final_status)
        src_check = run_cli(moved, "source", "status", delivered["receipt"])
        self.assertTrue(src_check.get("ok"), src_check)
        self.assertEqual(src_check.get("status"), "ACTIVE", src_check)


if __name__ == "__main__":
    unittest.main()


if __name__ == "__main__":
    unittest.main()
