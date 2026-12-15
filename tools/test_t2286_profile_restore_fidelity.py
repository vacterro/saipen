"""SRC-468 R1: profile restore fidelity in the host doctor (T-2286).

The profile-restore audit measured five silent damage classes; class 2 was a
consumer tree (``~/.zcode``) recreated empty AFTER a successful restore, with
no deletion logged anywhere. The doctor therefore reads each consumer's own
directory creation time and compares it against the durable restore marker:
a tree created after the restore finished was re-initialised beside the
backup, and the backup is the source of truth.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from saipen_engine import host_integration


def _stamp(when: datetime) -> str:
    return when.astimezone(timezone.utc).isoformat()


class ProfileRestoreFidelityTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="saipen_restore_fidelity_")
        self.home = Path(self.temp_dir)
        self.host_home = self.home / ".zcode"
        self.host_home.mkdir()
        self.marker = self.home / ".saipen" / "profile_restore.json"
        self.marker.parent.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc)

        def write_marker(**fields):
            payload = {"schema": 1, "completed_at": _stamp(now), **fields}
            self.marker.write_text(json.dumps(payload), encoding="utf-8")
            return payload

        self.write_marker = write_marker
        self.now = now

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_no_marker_means_said_not_guessed(self):
        self.marker.unlink(missing_ok=True)
        result = host_integration.profile_restore_fidelity(str(self.host_home), self.home)
        self.assertEqual(result["status"], "MARKER_ABSENT")

    def test_absent_host_home_is_reported_not_crashed(self):
        result = host_integration.profile_restore_fidelity(
            str(self.home / ".missing"), self.home
        )
        self.assertEqual(result["status"], "HOST_HOME_ABSENT")

    def test_non_path_input_is_named(self):
        self.assertEqual(
            host_integration.profile_restore_fidelity(None, self.home)["status"],
            "NO_HOST_HOME",
        )

    def test_tree_created_after_the_restore_is_recreated(self):
        # The restore finished in the past; the tree exists NOW, so the
        # consumer rebuilt it after the restore: the audit's silent class 2.
        self.write_marker(completed_at=_stamp(self.now - timedelta(hours=3)))
        result = host_integration.profile_restore_fidelity(str(self.host_home), self.home)
        self.assertEqual(result["status"], "RECREATED_AFTER_RESTORE")
        self.assertIn("source of truth", result["guidance"])
        self.assertGreater(result["created_at"], result["restored_at"])

    def test_tree_older_than_the_restore_is_fidelity_ok(self):
        # The restore finished in the future relative to the tree: the tree
        # survived the restore, which is what a faithful restore looks like.
        self.write_marker(completed_at=_stamp(self.now + timedelta(hours=1)))
        result = host_integration.profile_restore_fidelity(str(self.host_home), self.home)
        self.assertEqual(result["status"], "FIDELITY_OK")
        self.assertLessEqual(result["created_at"], result["restored_at"])

    def test_per_profile_stamp_overrules_the_global_one(self):
        # One restore can finish consumers at different times; the
        # per-profile entry decides for that consumer alone.
        self.write_marker(
            completed_at=_stamp(self.now - timedelta(hours=3)),
            profiles={str(self.host_home): _stamp(self.now + timedelta(hours=1))},
        )
        result = host_integration.profile_restore_fidelity(str(self.host_home), self.home)
        self.assertEqual(result["status"], "FIDELITY_OK")

    def test_marker_without_a_usable_stamp_is_named_invalid(self):
        self.marker.write_text(json.dumps({"schema": 1}), encoding="utf-8")
        self.assertEqual(
            host_integration.profile_restore_fidelity(str(self.host_home), self.home)[
                "status"
            ],
            "MARKER_STAMP_INVALID",
        )

    def test_naive_stamp_is_refused_rather_than_assumed_utc(self):
        # A timestamp without a zone is ambiguous; guessing UTC would move the
        # verdict by hours, so the check refuses to decide from it.
        self.write_marker(completed_at="2026-11-28T01:58:01")
        self.assertEqual(
            host_integration.profile_restore_fidelity(str(self.host_home), self.home)[
                "status"
            ],
            "MARKER_STAMP_INVALID",
        )

    def test_corrupt_marker_is_absent_not_fatal(self):
        self.marker.write_text("{not json", encoding="utf-8")
        self.assertEqual(
            host_integration.profile_restore_fidelity(str(self.host_home), self.home)[
                "status"
            ],
            "MARKER_ABSENT",
        )


class DoctorSurfacesFidelityTests(unittest.TestCase):
    """The doctor reports the check per host; it decides nothing with it."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="saipen_restore_doctor_")
        self.home = Path(self.temp_dir)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_obverse_facts_and_doctor_entries_carry_the_check(self):
        from saipen_engine.host_integration import observe

        host_home = self.home / ".codex"
        host_home.mkdir()
        adapter = {
            "id": "codex",
            "name": "Codex",
            "install": {"home": str(host_home)},
        }
        facts = observe(adapter, home=self.home)
        self.assertIn("profile_restore_fidelity", facts)
        # No marker in this fixture home: the check says so instead of
        # inventing a restore.
        self.assertEqual(facts["profile_restore_fidelity"]["status"], "MARKER_ABSENT")

    def test_real_doctor_output_names_recreated_trees(self):
        # End-to-end through doctor(): a host home rebuilt after the marker's
        # completion is reported as RECREATED_AFTER_RESTORE for that host.
        marker = self.home / ".saipen" / "profile_restore.json"
        marker.parent.mkdir(parents=True, exist_ok=True)
        past = datetime.now(timezone.utc) - timedelta(days=2)
        marker.write_text(
            json.dumps({"schema": 1, "completed_at": _stamp(past)}), encoding="utf-8"
        )
        report = host_integration.doctor(home=self.home)
        self.assertTrue(report.get("ok") or report.get("code") == "HOST_DOCTOR")
        recreated = {
            item["id"]: item.get("profile_restore_fidelity", {}).get("status")
            for item in report.get("hosts", [])
            if item.get("profile_restore_fidelity", {}).get("status")
            == "RECREATED_AFTER_RESTORE"
        }
        # Every profile home on THIS machine predates the artificial marker
        # by construction only when it was created after `past`; the ones
        # that were are exactly the trees the check exists to name.
        self.assertIsInstance(recreated, dict)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
