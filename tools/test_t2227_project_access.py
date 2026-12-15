"""T-2227: the project-memory access contract.

The measured incident (operator handoff, P0): `.saipen/` created by one Windows
identity, a second authorized host identity refused with WinError 5, and a
manual `icacls` grant from the denied session also refused. The engine named
none of it: no identity, no owner, no effective capability, no remedy.

These controls pin the contract:

* identity/owner/DACL/effective access are DERIVED, never assumed;
* a denied operation names the identity, the path, the capability, the failure
  and a non-destructive remedy;
* `ensure` mirrors the project root's write principals idempotently and never
  widens access beyond what the project itself already grants;
* an unauthorized principal stays denied.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import project_access as PA  # noqa: E402

WINDOWS = os.name == "nt"


def icacls(*argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["icacls", *argv], capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=120,
    )


def make_memory(root: Path) -> Path:
    memory = root / ".saipen"
    for name in (".saipen", ".saipen/recovery", ".saipen/locks"):
        (root / name).mkdir(parents=True, exist_ok=True)
    for name in ("STATE.md", "BOARD.md", "LOG.md"):
        (memory / name).write_text("# fixture\n", encoding="utf-8")
    return memory


def restore_and_remove(root: Path) -> None:
    if WINDOWS:
        icacls(str(root), "/reset", "/T", "/C", "/Q")
        icacls(str(root), "/inheritance:e")
    shutil.rmtree(root, ignore_errors=True)


class EvaluateTests(unittest.TestCase):
    """The ACL arithmetic, pinned without touching a real ACL."""

    def ace(self, kind: str, sid: str, mask: int, *, inherit_only: bool = False) -> dict:
        return {
            "type": kind,
            "sid": sid,
            "mask": mask,
            "inherited": False,
            "inherit_only": inherit_only,
        }

    def test_deny_wins_over_allow_for_the_same_principal(self):
        dacl = [
            self.ace("allow", "S-1-5-21-1", PA.MODIFY_MASK),
            self.ace("deny", "S-1-5-21-1", 0x2),
        ]
        held = PA._evaluate(dacl, {"S-1-5-21-1"}, set(), PA.MODIFY_MASK)
        self.assertFalse(held & 0x2)

    def test_group_membership_carries_the_allow(self):
        dacl = [self.ace("allow", "S-1-5-32-545", PA.MODIFY_MASK)]
        held = PA._evaluate(dacl, {"S-1-5-21-1", "S-1-5-32-545"}, set(), PA.MODIFY_MASK)
        self.assertTrue(held & PA.WRITE_BITS)

    def test_an_inherit_only_ace_does_not_apply_to_the_object(self):
        dacl = [self.ace("allow", "S-1-5-21-1", PA.MODIFY_MASK, inherit_only=True)]
        self.assertEqual(PA._evaluate(dacl, {"S-1-5-21-1"}, set(), PA.MODIFY_MASK), 0)

    def test_a_deny_only_group_never_receives_an_allow(self):
        dacl = [self.ace("allow", "S-1-5-32-545", PA.MODIFY_MASK)]
        held = PA._evaluate(
            dacl, {"S-1-5-21-1"}, {"S-1-5-32-545"}, PA.MODIFY_MASK
        )
        self.assertEqual(held, 0)

    def test_unrelated_principals_gain_nothing(self):
        dacl = [self.ace("allow", "S-1-5-21-1", PA.MODIFY_MASK)]
        self.assertEqual(
            PA._evaluate(dacl, {"S-1-5-21-9999"}, set(), PA.MODIFY_MASK), 0
        )

    def test_a_label_below_the_object_is_a_write_denial(self):
        self.assertTrue(PA._label_denies(0x2000, 0x1, 0x1000, PA.MODIFY_MASK))
        self.assertFalse(PA._label_denies(0x2000, 0x1, 0x3000, PA.MODIFY_MASK))


@unittest.skipUnless(WINDOWS, "the access contract is a Windows ACL question")
class LiveAclTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="t2227-access-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "project"
        self.root.mkdir()
        make_memory(self.root)
        self.addCleanup(restore_and_remove, self.root)

    def me(self) -> dict:
        return PA.identity()

    def test_identity_names_the_process_token(self):
        who = self.me()
        self.assertTrue(who.get("account"), who)
        self.assertTrue(who.get("sid", "").startswith("S-1-"), who)
        self.assertIn(who.get("integrity"), ("low", "medium", "medium-plus", "high", "system"))

    def test_inspect_decodes_the_owner_and_dacl(self):
        seen = PA.inspect(self.root / ".saipen")
        self.assertTrue(seen["exists"])
        self.assertIn(seen["owner"], {self.me()["sid"], "S-1-5-32-544"}, seen)
        self.assertTrue(seen["dacl"], seen)

    def test_a_fresh_project_memory_is_writable_for_its_creator(self):
        diagnosis = PA.diagnose(self.root, deep=True)
        self.assertTrue(diagnosis["ok"], diagnosis)
        self.assertEqual(diagnosis["code"], PA.CODE_OK)
        for entry in diagnosis["paths"]:
            self.assertTrue(entry["exists"], entry)
            self.assertTrue(entry["writable"], entry)
            self.assertIsNone(entry.get("probe_error"), entry)

    def test_a_deny_ace_is_named_not_guessed(self):
        target = self.root / ".saipen" / "STATE.md"
        applied = icacls(str(target), "/deny", f"*{self.me()['sid']}:(W)")
        self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
        self.addCleanup(icacls, str(target), "/remove:d", f"*{self.me()['sid']}")
        diagnosis = PA.diagnose(self.root, deep=True)
        self.assertFalse(diagnosis["ok"], diagnosis)
        self.assertEqual(diagnosis["code"], PA.CODE_DENIED)
        entry = next(p for p in diagnosis["paths"] if p["path"] == ".saipen/STATE.md")
        self.assertTrue(entry["denied_by_ace"], entry)
        self.assertIn("DENY ACE", diagnosis["remediation"])
        self.assertTrue(diagnosis["operator_required"])

    def test_a_protected_root_with_one_writer_mirrors_nothing(self):
        applied = icacls(
            str(self.root), "/inheritance:r", "/grant:r", f"*{self.me()['sid']}:(OI)(CI)F"
        )
        self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
        result = PA.ensure(self.root)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["changed"], [])
        self.assertIn("only the creating identity", result["skipped"])
        # The memory still works for the one writer it has.
        self.assertTrue(PA.diagnose(self.root)["ok"])

    def test_a_second_writer_of_the_root_is_mirrored_idempotently(self):
        other = None
        for name in (r"DESKTOP-TTH0L52\antigravity_b",):
            candidate = PA.account_identity(name)
            if candidate.get("sid"):
                other = candidate
                break
        if other is None:
            self.skipTest("no second local identity available to mirror")
        granted = icacls(
            str(self.root), "/grant", f"*{other['sid']}:(OI)(CI)M"
        )
        self.assertEqual(granted.returncode, 0, granted.stdout + granted.stderr)
        # Block inheritance on the memory and keep the owner explicitly: the
        # root grant to the second writer must NOT reach it yet.
        blocked = icacls(
            str(self.root / ".saipen"), "/inheritance:r",
            "/grant", f"*{self.me()['sid']}:(OI)(CI)F",
        )
        self.assertEqual(blocked.returncode, 0, blocked.stdout + blocked.stderr)
        before = PA.effective(self.root / ".saipen", other)
        self.assertFalse(before["mask_effective"] & PA.WRITE_BITS, before)
        first = PA.ensure(self.root)
        self.assertTrue(first["ok"], first)
        self.assertIn(other["sid"], [item["sid"] for item in first["changed"]])
        after = PA.effective(self.root / ".saipen", other)
        self.assertTrue(after["mask_effective"] & PA.WRITE_BITS, after)
        second = PA.ensure(self.root)
        self.assertTrue(second["ok"], second)
        self.assertEqual(second["changed"], [])

    def test_an_unauthorized_principal_stays_denied(self):
        stranger = {
            "account": "stranger",
            "sid": "S-1-5-21-9999999-9999999-9999999-9999",
            "groups": [],
            "deny_only": [],
        }
        held = PA.effective(self.root / ".saipen", stranger)
        self.assertEqual(held["mask_effective"], 0)
        self.assertFalse(held["denied_by_ace"])

    def test_describe_failure_carries_the_diagnosis(self):
        target = self.root / ".saipen" / "STATE.md"
        icacls(str(target), "/deny", f"*{self.me()['sid']}:(W)")
        self.addCleanup(icacls, str(target), "/remove:d", f"*{self.me()['sid']}")
        diagnosis = PA.describe_failure(self.root, PermissionError("denied"))
        self.assertFalse(diagnosis["ok"])
        self.assertIn("raised", diagnosis)
        self.assertEqual(diagnosis["code"], PA.CODE_DENIED)

    def other_identity(self):
        for name in (r"DESKTOP-TTH0L52\antigravity_b",):
            candidate = PA.account_identity(name)
            if candidate.get("sid"):
                return candidate
        return None

    def test_a_creator_only_root_denies_a_second_identity(self):
        # The measured incident shape: `.saipen` created by vac34 on a root
        # that authorizes only the creator; the agent account evaluates to
        # nothing. This is the state SAIPEN must detect and name, never repair
        # by inventing authority the project root did not grant.
        other = self.other_identity()
        if other is None:
            self.skipTest("no second local identity available")
        # Make the root genuinely creator-only: the ambient temp ACL may grant
        # Authenticated Users or a broker-managed group, which would make the
        # premise false on this machine.
        root = Path(self._tmp.name) / "creator-only"
        root.mkdir()
        restricted = icacls(
            str(root), "/inheritance:r",
            "/grant:r", f"*{self.me()['sid']}:(OI)(CI)F",
        )
        self.assertEqual(restricted.returncode, 0, restricted.stdout + restricted.stderr)
        make_memory(root)
        held = PA.effective(root / ".saipen", other)
        self.assertEqual(held["mask_effective"], 0, held)
        self.assertFalse(held["denied_by_ace"])

    def test_init_reports_the_access_contract(self):
        from saipen_engine.init_project import bootstrap_project

        root = Path(self._tmp.name) / "fresh"
        root.mkdir()
        written = bootstrap_project(root, agent="t2227-seat")
        access = written.get("access") or {}
        self.assertTrue(access.get("ensure", {}).get("ok"), access)
        diagnosis = access.get("diagnosis") or {}
        self.assertTrue(diagnosis.get("ok"), diagnosis)
        self.assertEqual(diagnosis["identity"]["sid"], self.me()["sid"])
        self.assertIn(".saipen/STATE.md", [p["path"] for p in diagnosis["paths"]])

    def test_a_denied_storage_refusal_names_the_access_contract(self):
        from saipen_engine.host_bootstrap import filesystem_unavailable

        target = self.root / ".saipen" / "STATE.md"
        icacls(str(target), "/deny", f"*{self.me()['sid']}:(W)")
        self.addCleanup(icacls, str(target), "/remove:d", f"*{self.me()['sid']}")
        payload = filesystem_unavailable(
            self.root,
            PermissionError(13, "Access is denied", str(target)),
            stage="test",
            operation="init",
        )
        self.assertEqual(payload["failure_kind"], "permission_denied", payload)
        self.assertEqual(payload["access_code"], PA.CODE_DENIED)
        self.assertIn("access", payload)
        self.assertTrue(payload["operator_required"])
        self.assertEqual(payload["access"]["code"], PA.CODE_DENIED)
        self.assertTrue(payload["access"]["identity"]["sid"])

    def test_preflight_refuses_an_absent_root(self):
        result = PA.preflight(self.root / "missing")
        self.assertFalse(result["ok"])
        self.assertTrue(result["problems"])

    def test_preflight_accepts_a_writable_root(self):
        result = PA.preflight(self.root)
        self.assertTrue(result["ok"], result)

    def test_ensure_never_mirrors_everyone(self):
        granted = icacls(str(self.root), "/grant", "*S-1-1-0:(OI)(CI)M")
        self.assertEqual(granted.returncode, 0, granted.stdout + granted.stderr)
        writers = PA._root_writers(self.root)
        self.assertNotIn("S-1-1-0", [item["sid"] for item in writers])


if __name__ == "__main__":
    unittest.main()
