"""T-2329 / SAIHANDOFF XXV §2–§4: durable mailbox delivery identity.

Behavioral matrix for the mailbox lifecycle. The pending envelope written by
the first attempt is the ONE delivery identity; a retry that changes bytes,
project lineage or Work is refused, and an acknowledgment is trusted only when
it names an intact Source receipt with the same body digest.

Covered:
A. crash before pending persistence leaves nothing and a retry works;
B. crash after pending persistence reuses the original envelope;
C. crash after successful intake, before acknowledgment: no duplicate receipt;
D. crash after acknowledgment, before pending removal: duplicate suppressed;
E. concurrent delivery of one event: one receipt;
F. same message id with changed body: refused, pending preserved;
G. same message id with wrong project lineage: refused, pending preserved;
H. corrupted acknowledgment: never reports success without a real receipt;
I. different raw ids that sanitize to one filename: separate deliveries;
J. legitimate project relocation by stable lineage, not path substitution;
K. legitimate replay: one delivery, one receipt.
P1. portable owner resolution without SAIMAIL_WORKSPACE (host binding,
    durable SAIPEN home, default), provisioning never duplicates a mailbox,
    and pending migration copies unique records only.
"""

from __future__ import annotations

import json
import os
import shutil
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
from test_t1363_zero_manual_entry import _doing, project  # noqa: E402
from saipen_engine import intake, mailbox  # noqa: E402


def setUpModule() -> None:
    isolate_host_session()


def _count_receipts(root: Path) -> list[str]:
    return sorted(p.stem for p in (root / ".saipen" / "intake" / "active").glob("SRC-*.md"))


def _pending_dir(ws: Path) -> Path:
    return ws / "pending"


def _acked_dir(ws: Path) -> Path:
    return ws / "acked"


def _pending_records(ws: Path) -> list[Path]:
    return sorted(_pending_dir(ws).glob("*.json"))


def _write_workspace(ws: Path, *, seat: str = "saipen-cli") -> Path:
    ws.mkdir(parents=True, exist_ok=True)
    (ws / mailbox.MARKER_NAME).write_text(
        json.dumps({"schema": "SAIMAIL_LOCAL_WORKSPACE_1", "seat": seat}),
        encoding="utf-8",
    )
    return ws


class _MailboxCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="saipen-t2329-mailbox-")
        self.base = Path(self.tmp.name)
        self.ws = _write_workspace(self.base / "durable-home" / ".saipen" / "saimail")
        self.proj = project(self, board=_doing("T-9100", "mailbox delivery", "test-agent", -1))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def deliver(
        self,
        message_id: str,
        body: str,
        root: Path | None = None,
        *,
        work: str | None = "T-9100",
        ws: Path | None = None,
    ) -> dict:
        return mailbox.deliver_pending_directive(
            ws or self.ws, message_id, body, root or self.proj, work=work
        )


class IdentityTests(_MailboxCase):
    def test_f_same_id_changed_body_is_refused_and_original_preserved(self) -> None:
        original = "ORIGINAL directive bytes\n"
        with mock.patch(
            "saipen_engine.intake.capture",
            return_value={"ok": False, "code": "CONTROLLED_FAILURE", "detail": "no intake yet"},
        ):
            first = self.deliver("msg-1", original)
        self.assertFalse(first["ok"], first)
        self.assertEqual(first["code"], "DELIVERY_DEFERRED", first)
        pending_before = _pending_records(self.ws)
        self.assertEqual(len(pending_before), 1, pending_before)
        before_bytes = pending_before[0].read_bytes()

        project_b = project(
            self, board=_doing("T-9100", "other project", "test-agent", -1)
        )
        changed = self.deliver("msg-1", "DIFFERENT directive bytes\n", project_b)
        self.assertFalse(changed["ok"], changed)
        self.assertEqual(changed["code"], "MESSAGE_ID_CONTENT_MISMATCH", changed)
        self.assertTrue(changed["pending_preserved"], changed)
        self.assertEqual(_pending_records(self.ws)[0].read_bytes(), before_bytes)
        self.assertEqual(_count_receipts(self.proj), [])
        self.assertEqual(_count_receipts(project_b), [])

        # The ORIGINAL retry still delivers the original bytes to the original
        # project: the changed request never became the delivery.
        delivered = self.deliver("msg-1", original)
        self.assertTrue(delivered["ok"], delivered)
        self.assertEqual(delivered["code"], "DELIVERED_AND_ACKNOWLEDGED", delivered)
        self.assertIn(delivered["receipt"], _count_receipts(self.proj))
        self.assertEqual(_count_receipts(project_b), [])
        self.assertEqual(_pending_records(self.ws), [])
        self.assertEqual(_acked_dir(self.ws).glob("*.json").__next__().exists(), True)

    def test_g_same_id_wrong_project_is_refused(self) -> None:
        body = "directive for project A\n"
        with mock.patch(
            "saipen_engine.intake.capture",
            return_value={"ok": False, "code": "CONTROLLED_FAILURE", "detail": "no intake yet"},
        ):
            self.deliver("msg-2", body)
        project_b = project(
            self, board=_doing("T-9100", "unrelated destination", "test-agent", -1)
        )
        wrong = self.deliver("msg-2", body, project_b)
        self.assertFalse(wrong["ok"], wrong)
        self.assertEqual(wrong["code"], "MESSAGE_ID_DESTINATION_MISMATCH", wrong)
        self.assertEqual(_count_receipts(project_b), [])
        self.assertEqual(len(_pending_records(self.ws)), 1)

        right = self.deliver("msg-2", body)
        self.assertTrue(right["ok"], right)
        self.assertEqual(_count_receipts(project_b), [])

    def test_i_different_raw_ids_that_sanitize_identically_do_not_collide(self) -> None:
        first = self.deliver("a/b", "first body\n")
        second = self.deliver("a:b", "second body\n")
        self.assertTrue(first["ok"], first)
        self.assertTrue(second["ok"], second)
        self.assertNotEqual(first["receipt"], second["receipt"])
        receipts = _count_receipts(self.proj)
        self.assertIn(first["receipt"], receipts)
        self.assertIn(second["receipt"], receipts)
        # Both pending filenames carry distinct raw-id digests, not "ab.json".
        self.assertFalse((_pending_dir(self.ws) / "ab.json").exists())

    def test_i_legacy_colliding_filename_from_another_id_is_not_reused(self) -> None:
        legacy = _pending_dir(self.ws) / "ab.json"
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy.write_text(
            json.dumps(
                {
                    "schema": 1,
                    "message_id": "a/b",
                    "project_root": str(self.proj),
                    "body": "legacy body\n",
                }
            ),
            encoding="utf-8",
        )
        before = legacy.read_bytes()
        refused = self.deliver("a:b", "different body\n")
        self.assertFalse(refused["ok"], refused)
        self.assertEqual(refused["code"], "MESSAGE_ID_COLLISION", refused)
        self.assertEqual(legacy.read_bytes(), before)
        self.assertEqual(_count_receipts(self.proj), [])

    def test_corrupt_pending_is_preserved_and_never_replaced(self) -> None:
        path = _pending_dir(self.ws) / f"delivery-{mailbox._delivery_key('msg-3')}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
        refused = self.deliver("msg-3", "body\n")
        self.assertFalse(refused["ok"], refused)
        self.assertEqual(refused["code"], "PENDING_CORRUPT", refused)
        self.assertEqual(path.read_text(encoding="utf-8"), "{not json")
        self.assertEqual(_count_receipts(self.proj), [])


class CrashAndAckTests(_MailboxCase):
    def test_a_crash_before_pending_persistence_leaves_nothing(self) -> None:
        with mock.patch.object(mailbox, "_publish_exclusive", return_value=False):
            refused = self.deliver("msg-a", "body A\n")
        self.assertFalse(refused["ok"], refused)
        self.assertEqual(refused["code"], "PENDING_WRITE_FAILED", refused)
        self.assertEqual(_pending_records(self.ws), [])
        self.assertEqual(_count_receipts(self.proj), [])
        # A later attempt has no half-state to reconcile.
        ok = self.deliver("msg-a", "body A\n")
        self.assertTrue(ok["ok"], ok)

    def test_b_crash_after_pending_persistence_reuses_the_envelope(self) -> None:
        path = _pending_dir(self.ws) / f"delivery-{mailbox._delivery_key('msg-b')}.json"
        envelope = mailbox._envelope_from(
            "msg-b", "body B\n", self.proj, "T-9100", lineage=mailbox._project_lineage(self.proj)
        )
        self.assertTrue(mailbox._publish_exclusive(path, envelope))
        delivered = self.deliver("msg-b", "body B\n")
        self.assertTrue(delivered["ok"], delivered)
        self.assertEqual(delivered["code"], "DELIVERED_AND_ACKNOWLEDGED", delivered)
        self.assertIn(delivered["receipt"], _count_receipts(self.proj))
        self.assertEqual(_pending_records(self.ws), [])

    def test_c_crash_after_intake_before_ack_recovers_without_duplicate(self) -> None:
        body = "body C\n"
        with mock.patch(
            "saipen_engine.intake.capture",
            return_value={"ok": False, "code": "CONTROLLED_FAILURE", "detail": "no intake yet"},
        ):
            self.deliver("msg-c", body)
        # Crash window: the durable receipt exists, the ack does not.
        captured = intake.capture(self.proj, body, work="T-9100")
        self.assertTrue(captured["ok"], captured)
        recovered = self.deliver("msg-c", body)
        self.assertTrue(recovered["ok"], recovered)
        self.assertEqual(recovered["receipt"], captured["receipt"], recovered)
        self.assertEqual(_count_receipts(self.proj), [captured["receipt"]])
        self.assertEqual(_pending_records(self.ws), [])

    def test_d_crash_after_ack_before_pending_removal_suppresses_duplicate(self) -> None:
        body = "body D\n"
        envelope = mailbox._envelope_from(
            "msg-d", body, self.proj, "T-9100", lineage=mailbox._project_lineage(self.proj)
        )
        pending_path = _pending_dir(self.ws) / f"delivery-{mailbox._delivery_key('msg-d')}.json"
        self.assertTrue(mailbox._publish_exclusive(pending_path, envelope))
        first = self.deliver("msg-d", body)
        self.assertTrue(first["ok"], first)
        # Crash window: ack is durable, the EXACT original pending copy was
        # not retired. Re-publishing the same envelope bytes models that state.
        self.assertTrue(mailbox._publish_exclusive(pending_path, envelope))
        replay = self.deliver("msg-d", body)
        self.assertTrue(replay["ok"], replay)
        self.assertEqual(replay["code"], "DUPLICATE_SUPPRESSED", replay)
        self.assertEqual(replay["receipt"], first["receipt"], replay)
        self.assertEqual(_count_receipts(self.proj), [first["receipt"]])
        self.assertEqual(_pending_records(self.ws), [])

    def test_h_corrupted_ack_never_reports_success_without_a_real_receipt(self) -> None:
        body = "body H\n"
        first = self.deliver("msg-h", body)
        self.assertTrue(first["ok"], first)
        ack_path = next(_acked_dir(self.ws).glob("*.json"))
        ack_path.write_text(json.dumps({"schema": 2, "message_id": "msg-h", "receipt": "SRC-999"}), encoding="utf-8")
        # Pending gone: an invalid ack cannot be repaired into authority.
        orphan = self.deliver("msg-h", body)
        self.assertFalse(orphan["ok"], orphan)
        self.assertEqual(orphan["code"], "ACKNOWLEDGMENT_INVALID", orphan)
        # With the pending bytes present, a single idempotent capture repairs
        # the ack and the result names the REAL receipt.
        envelope = mailbox._envelope_from(
            "msg-h", body, self.proj, "T-9100", lineage=mailbox._project_lineage(self.proj)
        )
        pending_path = _pending_dir(self.ws) / f"delivery-{mailbox._delivery_key('msg-h')}.json"
        self.assertTrue(mailbox._publish_exclusive(pending_path, envelope))
        repaired = self.deliver("msg-h", body)
        self.assertTrue(repaired["ok"], repaired)
        self.assertEqual(repaired["receipt"], first["receipt"], repaired)
        self.assertTrue(repaired["ack_repaired"], repaired)
        self.assertEqual(_count_receipts(self.proj), [first["receipt"]])
        ack = json.loads(ack_path.read_text(encoding="utf-8"))
        self.assertEqual(ack["receipt"], first["receipt"])

    def test_k_legitimate_replay_one_delivery_one_receipt(self) -> None:
        body = "body K\n"
        first = self.deliver("msg-k", body)
        for _ in range(3):
            replay = self.deliver("msg-k", body)
            self.assertTrue(replay["ok"], replay)
            self.assertEqual(replay["code"], "DUPLICATE_SUPPRESSED", replay)
            self.assertEqual(replay["receipt"], first["receipt"], replay)
        self.assertEqual(_count_receipts(self.proj), [first["receipt"]])

    def test_j_project_relocation_uses_stable_lineage(self) -> None:
        body = "body J\n"
        with mock.patch(
            "saipen_engine.intake.capture",
            return_value={"ok": False, "code": "CONTROLLED_FAILURE", "detail": "no intake yet"},
        ):
            self.deliver("msg-j", body)
        moved = self.base / "relocated-project"
        shutil.move(str(self.proj), str(moved))
        self.assertNotEqual(mailbox._project_lineage(moved), None)
        delivered = mailbox.deliver_pending(self.ws, "msg-j", project_root=moved)
        self.assertTrue(delivered["ok"], delivered)
        self.assertEqual(delivered["code"], "DELIVERED_AND_ACKNOWLEDGED", delivered)
        self.assertIn(delivered["receipt"], _count_receipts(moved))
        ack = json.loads(next(_acked_dir(self.ws).glob("*.json")).read_text(encoding="utf-8"))
        self.assertEqual(ack["project_lineage"], mailbox._project_lineage(moved))
        self.assertEqual(Path(ack["project_root"]).resolve(), moved.resolve())

    def test_legacy_schema1_pending_is_upgraded_and_delivered(self) -> None:
        legacy = _pending_dir(self.ws) / "msg-legacy.json"
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy.write_text(
            json.dumps(
                {
                    "schema": 1,
                    "message_id": "msg-legacy",
                    "project_root": str(self.proj),
                    "body": "legacy directive\n",
                }
            ),
            encoding="utf-8",
        )
        delivered = self.deliver("msg-legacy", "legacy directive\n", work=None)
        self.assertTrue(delivered["ok"], delivered)
        self.assertEqual(delivered["code"], "DELIVERED_AND_ACKNOWLEDGED", delivered)
        self.assertFalse(legacy.exists())
        self.assertEqual(_pending_records(self.ws), [])
        self.assertEqual(len(_count_receipts(self.proj)), 1)


class ConcurrencyTests(_MailboxCase):
    def test_e_concurrent_delivery_of_one_event_yields_one_receipt(self) -> None:
        body = "concurrent directive\n"
        script = (
            "import json, sys\n"
            f"sys.path.insert(0, {str(TOOLS)!r})\n"
            "from saipen_engine import mailbox\n"
            f"print(json.dumps(mailbox.deliver_pending_directive("
            f"{str(self.ws)!r}, 'msg-e', {body!r}, {str(self.proj)!r}, work='T-9100')))\n"
        )
        env = hermetic_env()
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", script],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(REPO),
                env=env,
            )
            for _ in range(2)
        ]
        answers = []
        for proc in procs:
            out, err = proc.communicate(timeout=120)
            self.assertEqual(proc.returncode, 0, err.decode("utf-8", errors="replace")[-2000:])
            answers.append(json.loads(out.decode("utf-8")))
        for answer in answers:
            self.assertTrue(answer["ok"], answer)
        self.assertEqual(len({answer["receipt"] for answer in answers}), 1, answers)
        self.assertEqual(_count_receipts(self.proj), [answers[0]["receipt"]])
        self.assertEqual(_pending_records(self.ws), [])
        ack = json.loads(next(_acked_dir(self.ws).glob("*.json")).read_text(encoding="utf-8"))
        self.assertEqual(ack["receipt"], answers[0]["receipt"])


class PortableOwnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="saipen-t2329-owner-")
        self.base = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        os.environ.pop(mailbox.WORKSPACE_ENV, None)
        # Isolate every per-user discovery source: a real machine binding must
        # not leak into a portability test. On managed Windows accounts TEMP
        # itself lives inside %PROGRAMDATA%, so isolate PROGRAMDATA too.
        os.environ["APPDATA"] = str(self.base / "AppData")
        os.environ["LOCALAPPDATA"] = str(self.base / "LocalAppData")
        os.environ["PROGRAMDATA"] = str(self.base / "ProgramData")

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()

    def test_host_binding_and_durable_home_resolve_without_environment(self) -> None:
        durable = _write_workspace(self.base / "durable" / ".saipen" / "saimail")
        appdata = self.base / "AppData"
        config = appdata / "ZAICODE" / "zaicode-launcher.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"saimailWorkspace": str(durable)}), encoding="utf-8")
        os.environ["APPDATA"] = str(appdata)
        self.assertEqual(mailbox.bound_workspace(), (durable, "host_binding"))

        # Explicit environment always wins over a host registration.
        explicit = _write_workspace(self.base / "explicit-ws")
        os.environ[mailbox.WORKSPACE_ENV] = str(explicit)
        self.assertEqual(mailbox.bound_workspace(), (explicit, "environment"))
        os.environ.pop(mailbox.WORKSPACE_ENV)

        # Without a host registration, the project's SAIPEN home owner wins.
        config.unlink()
        home = self.base / "durable-home"
        durable_home = _write_workspace(home / ".saipen" / "saimail")
        self.assertEqual(
            mailbox.bound_workspace(saipen_home=home), (durable_home, "durable_home")
        )
        # Machine-local C: projections are not durable owners.
        self.assertFalse(mailbox.is_durable_home(appdata))
        self.assertTrue(mailbox.is_durable_home(home))

    def test_provision_never_creates_a_second_mailbox_beside_a_binding(self) -> None:
        durable = _write_workspace(self.base / "durable" / ".saipen" / "saimail")
        appdata = self.base / "AppData"
        config = appdata / "ZAICODE" / "zaicode-launcher.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"saimailWorkspace": str(durable)}), encoding="utf-8")
        os.environ["APPDATA"] = str(appdata)
        with mock.patch("subprocess.run") as run:
            result = mailbox.provision(self.base / "project", "saipen-cli")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["code"], "MAILBOX_ALREADY_BOUND", result)
        run.assert_not_called()

    def test_provision_prefers_the_durable_home_and_verifies_the_marker(self) -> None:
        home = self.base / "durable-home"
        expected = home / ".saipen" / "saimail"

        def fake_init(command, **_kwargs):
            workspace = Path(command[command.index("--workspace") + 1])
            _write_workspace(workspace)
            return subprocess.CompletedProcess(
                command, 0, stdout=json.dumps({"ok": True, "status": "INITIALIZED"}).encode(), stderr=b""
            )

        with mock.patch("shutil.which", return_value="saimail-local"), mock.patch(
            "subprocess.run", side_effect=fake_init
        ):
            result = mailbox.provision(home, "saipen-cli", saipen_home=home)
        self.assertTrue(result["ok"], result)
        self.assertEqual(Path(result["workspace"]), expected)
        self.assertTrue(mailbox.is_initialized(expected))


class MigrationTests(_MailboxCase):
    def test_migrate_pending_copies_unique_records_only(self) -> None:
        source = _write_workspace(self.base / "old-ws")
        target = _write_workspace(self.base / "new-ws")
        source_pending = _pending_dir(source)
        source_pending.mkdir(parents=True, exist_ok=True)
        for message_id, body in (
            ("unique-1", "unique body\n"),
            ("duplicate-2", "same body\n"),
            ("conflict-3", "source body\n"),
        ):
            (source_pending / f"{message_id}.json").write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "message_id": message_id,
                        "project_root": str(self.proj),
                        "body": body,
                    }
                ),
                encoding="utf-8",
            )
        target_pending = _pending_dir(target)
        target_pending.mkdir(parents=True, exist_ok=True)
        duplicate = mailbox._envelope_from(
            "duplicate-2", "same body\n", self.proj, None, lineage=mailbox._project_lineage(self.proj)
        )
        conflict = mailbox._envelope_from(
            "conflict-3", "different target body\n", self.proj, None, lineage=mailbox._project_lineage(self.proj)
        )
        mailbox._publish_exclusive(
            target_pending / f"delivery-{mailbox._delivery_key('duplicate-2')}.json", duplicate
        )
        mailbox._publish_exclusive(
            target_pending / f"delivery-{mailbox._delivery_key('conflict-3')}.json", conflict
        )
        before = {p.name: p.read_bytes() for p in source_pending.glob("*.json")}
        result = mailbox.migrate_pending(source, target)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["migrated"], ["unique-1"], result)
        self.assertIn("duplicate-2", result["skipped"], result)
        self.assertEqual([c["message_id"] for c in result["conflicts"]], ["conflict-3"], result)
        # Source is never deleted by migration; the conflicting target is intact.
        self.assertEqual(
            {p.name: p.read_bytes() for p in source_pending.glob("*.json")}, before
        )
        conflicted = json.loads(
            (target_pending / f"delivery-{mailbox._delivery_key('conflict-3')}.json").read_text(encoding="utf-8")
        )
        self.assertEqual(conflicted["body"], "different target body\n")


if __name__ == "__main__":
    unittest.main()
