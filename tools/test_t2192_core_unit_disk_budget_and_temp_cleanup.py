"""T-2192: `core_unit.jobs_for_temp_space` prevents mid-run TEMP ENOSPC & `test_campaign_matrix` cleans temp dirs.

Measured live on 2026-11-24: default `core_unit` (`--jobs 6`) cloned a 4.4 GB
working tree + `.saipen` (229k files) 6 times into `C:\Temp` on a volume with
30.6 GiB free, leaving no headroom for in-test `.saipen` copies and failing
shard 0/3 with `[Errno 28] No space left on device`. Meanwhile
`test_campaign_matrix._make_project` leaked every `saipen-camp-mat-*` temp dir
it created into `C:\Temp`.
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from collections import namedtuple
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import core_unit  # noqa: E402

_DiskUsage = namedtuple("_DiskUsage", ("total", "used", "free"))


class CoreUnitDiskBudgetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="t2192-disk-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _write_record(self, subject_bytes: int, canonical_bytes: int, subject_files: int, canonical_files: int) -> None:
        rec_dir = self.tmp / core_unit.RECORD_DIR_REL
        rec_dir.mkdir(parents=True, exist_ok=True)
        (rec_dir / "abcdef0123456789-20261124T100000000000Z.json").write_text(
            json.dumps(
                {
                    "schema": 1,
                    "copy_metrics": {
                        "subject_bytes": subject_bytes,
                        "canonical_bytes": canonical_bytes,
                        "subject_files": subject_files,
                        "canonical_files": canonical_files,
                    },
                }
            ),
            encoding="utf-8",
        )

    def test_clamps_default_six_shards_to_four_on_measured_30gib_disk(self) -> None:
        # Exact measured numbers from the 2026-11-24 ENOSPC incident
        self._write_record(
            subject_bytes=549_531_314,
            canonical_bytes=3_856_448_398,
            subject_files=44_930,
            canonical_files=184_531,
        )
        free_30_6_gib = 32_934_309_888
        with mock.patch.object(
            core_unit.shutil, "disk_usage", return_value=_DiskUsage(317_476_302_848, 284_541_992_960, free_30_6_gib)
        ):
            self.assertEqual(core_unit.jobs_for_temp_space(self.tmp, 6, temp_dir=self.tmp), 4)

    def test_keeps_full_concurrency_when_temp_volume_has_room(self) -> None:
        self._write_record(
            subject_bytes=549_531_314,
            canonical_bytes=3_856_448_398,
            subject_files=44_930,
            canonical_files=184_531,
        )
        free_120_gib = 120 * 1024**3
        with mock.patch.object(
            core_unit.shutil, "disk_usage", return_value=_DiskUsage(500 * 1024**3, 380 * 1024**3, free_120_gib)
        ):
            self.assertEqual(core_unit.jobs_for_temp_space(self.tmp, 6, temp_dir=self.tmp), 6)

    def test_clamps_to_single_shard_when_space_is_tight(self) -> None:
        self._write_record(
            subject_bytes=500_000_000,
            canonical_bytes=4_000_000_000,
            subject_files=40_000,
            canonical_files=180_000,
        )
        free_8_gib = 8 * 1024**3
        with mock.patch.object(
            core_unit.shutil, "disk_usage", return_value=_DiskUsage(100 * 1024**3, 92 * 1024**3, free_8_gib)
        ):
            self.assertEqual(core_unit.jobs_for_temp_space(self.tmp, 6, temp_dir=self.tmp), 1)

    def test_preserves_requested_when_no_prior_copy_metrics_exist_or_requested_is_one(self) -> None:
        self.assertEqual(core_unit.jobs_for_temp_space(self.tmp, 6, temp_dir=self.tmp), 6)
        self.assertEqual(core_unit.jobs_for_temp_space(self.tmp, 1, temp_dir=self.tmp), 1)


class CampaignMatrixTempCleanupTests(unittest.TestCase):
    def test_campaign_matrix_teardown_removes_created_temp_projects(self) -> None:
        import test_campaign_matrix

        case = test_campaign_matrix.TestCampaignMatrix("test_c05_model_final_response_dispatches_next_turn")
        case.setUp()
        created = test_campaign_matrix._make_project()
        self.assertTrue(created.is_dir())
        case.tearDown()
        self.assertFalse(created.exists(), f"leaked temp project directory: {created}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
