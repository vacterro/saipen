"""Hygiene producer integration (SRC-473 WAVE J).

`saipen hygiene run` is the canonical producer: the only production call site
of `artifact_path` -> `new_run`, owning a RUN.json marker and lease. A executed
command settles the run settled/failed; an unreviewed failure keeps its
diagnostics forever, while an explicit `resolve-failure` review makes it
ordinary aged disposable work for `clean --review-failures`.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from test_hermetic_env import hermetic_env, isolate_host_session  # noqa: E402
from test_t1363_zero_manual_entry import project  # noqa: E402


def setUpModule() -> None:
    isolate_host_session()


def cli(root: Path, *argv: str) -> tuple[int, dict]:
    completed = subprocess.run(
        [sys.executable, str(TOOLS / "saipen.py"), "--json", "--project-root", str(root), *argv],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=hermetic_env(),
        timeout=180,
    )
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError:
        raise AssertionError(
            f"non-JSON output (rc={completed.returncode}): {completed.stdout[-600:]}\n"
            f"stderr: {completed.stderr[-600:]}"
        )
    return completed.returncode, payload


class HygieneProducerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = project(self)
        # The owned-cleanup gate fails closed without a proven Git worktree;
        # give the fixture one so the lifecycle under test is reachable.
        if shutil.which("git"):
            subprocess.run(
                ["git", "-C", str(self.root), "init", "-q"],
                capture_output=True, text=True, timeout=60,
            )

    def marker(self, run: str) -> dict:
        return json.loads((Path(run) / "RUN.json").read_text(encoding="utf-8"))

    def test_run_allocates_an_owned_active_run(self) -> None:
        code, payload = cli(
            self.root, "hygiene", "run", "smoke", "--producer", "fixture", "--run-id", "active1"
        )
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["code"], "HYGIENE_RUN", payload)
        run = Path(payload["run"])
        self.assertTrue(run.is_dir(), payload)
        self.assertEqual(run.name, "run-active1")
        self.assertEqual(run.parent.name, "smoke")
        record = self.marker(str(run))
        self.assertEqual(record["state"], "active")
        self.assertEqual(record["producer"], "fixture")
        self.assertTrue(payload.get("next_action", "").startswith("saipen hygiene settle"))

    def test_successful_command_settles_and_zero_retention_cleans(self) -> None:
        code, payload = cli(
            self.root,
            "hygiene", "run", "tmp", "--producer", "fixture", "--run-id", "ok1",
            "--", sys.executable, "-c", "print('CHILD-OK')",
        )
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["exit_code"], 0, payload)
        self.assertEqual(payload["state"], "settled", payload)
        self.assertEqual(self.marker(payload["run"])["state"], "settled")
        code, cleaned = cli(self.root, "hygiene", "clean", "--apply")
        self.assertEqual(code, 0, cleaned)
        self.assertIn("run-ok1", json.dumps(cleaned.get("removed") or []))

    def test_failure_is_preserved_until_reviewed(self) -> None:
        code, payload = cli(
            self.root,
            "hygiene", "run", "smoke", "--producer", "fixture", "--run-id", "fail1",
            "--", sys.executable, "-c", "raise SystemExit(3)",
        )
        self.assertEqual(code, 1, payload)
        self.assertEqual(payload["state"], "failed", payload)
        run = payload["run"]
        self.assertIn("exited 3", self.marker(run).get("detail", ""))
        code, kept = cli(self.root, "hygiene", "clean", "--apply", "--review-failures")
        self.assertEqual(code, 0, kept)
        self.assertTrue(Path(run).is_dir(), "an unreviewed failure keeps its diagnostics")
        code, reviewed = cli(
            self.root, "hygiene", "resolve-failure", run, "--note", "diagnosed in fixture"
        )
        self.assertEqual(code, 0, reviewed)
        self.assertTrue(self.marker(run)["failure_reviewed"], reviewed)
        self.assertEqual(
            self.marker(run)["failure_review_note"], "diagnosed in fixture"
        )
        code, removed = cli(self.root, "hygiene", "clean", "--apply", "--review-failures")
        self.assertEqual(code, 0, removed)
        self.assertFalse(Path(run).is_dir(), "a reviewed aged failure is disposable")

    def test_settle_by_path_and_pin_keeps_the_run(self) -> None:
        code, payload = cli(
            self.root, "hygiene", "run", "logs", "--producer", "fixture", "--run-id", "pinned1"
        )
        self.assertEqual(code, 0, payload)
        run = payload["run"]
        code, settled = cli(self.root, "hygiene", "settle", run, "--pin")
        self.assertEqual(code, 0, settled)
        self.assertEqual(settled["state"], "settled", settled)
        self.assertTrue(settled["pinned"], settled)
        code, kept = cli(self.root, "hygiene", "clean", "--apply")
        self.assertEqual(code, 0, kept)
        self.assertTrue(Path(run).is_dir(), "pinned evidence is never age-swept")

    def test_dry_run_creates_nothing(self) -> None:
        code, payload = cli(
            self.root, "hygiene", "run", "tmp", "--producer", "fixture", "--run-id", "dry1",
            "--dry-run",
        )
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["code"], "DRY_RUN", payload)
        self.assertFalse((self.root / "_work" / "tmp" / "run-dry1").exists())


class RegisteredRunOwnershipTests(unittest.TestCase):
    """SRC-471:R011 -- coverage exclusion needs the marker contract, not a
    bare RUN.json filename (project_hygiene.registered_run)."""

    def setUp(self) -> None:
        self.root = project(self)

    def own(self, run_id: str, cls: str = "probes") -> Path:
        code, payload = cli(
            self.root, "hygiene", "run", cls, "--producer", "fixture", "--run-id", run_id
        )
        self.assertEqual(code, 0, payload)
        return Path(payload["run"])

    def test_a_producer_run_carries_the_ownership_contract(self) -> None:
        from saipen_engine.project_hygiene import registered_run

        run = self.own("owned1")
        record = registered_run(run, self.root)
        self.assertIsNotNone(record)
        self.assertEqual(record["run_id"], "owned1")

    def test_a_bare_run_json_filename_is_not_ownership(self) -> None:
        from saipen_engine.project_hygiene import registered_run

        run = self.root / "_work" / "probes" / "run-fake1"
        run.mkdir(parents=True)
        (run / "RUN.json").write_text("{}", encoding="utf-8")
        self.assertIsNone(registered_run(run, self.root))

    def test_a_marker_naming_another_project_is_not_ownership(self) -> None:
        from saipen_engine.project_hygiene import registered_run

        run = self.own("foreign1")
        record = json.loads((run / "RUN.json").read_text(encoding="utf-8"))
        record["project_identity"] = "c:\\elsewhere"
        record["project_root"] = "C:\\elsewhere"
        (run / "RUN.json").write_text(json.dumps(record), encoding="utf-8")
        self.assertIsNone(registered_run(run, self.root))

    def test_placement_is_part_of_the_contract(self) -> None:
        from saipen_engine.project_hygiene import registered_run

        run = self.own("place1")
        moved = self.root / "_work" / "tmp" / "run-place1"
        moved.parent.mkdir(parents=True)
        shutil.move(str(run), str(moved))
        self.assertIsNone(registered_run(moved, self.root))


if __name__ == "__main__":
    unittest.main()
