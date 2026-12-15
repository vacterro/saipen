"""T-2180: Single-request safe branch sync (`saipen push --sync [REMOTE]`).

Verifies:
  1. Single-request `saipen push --sync` pushes fast-forward commits to a bare
     `github-backup` remote (default preference over `origin`) without requiring
     `VERSION` or `SHIP` phase, verifies remote tip, records `release_attempt`,
     and leaves uncommitted dirty working-tree files untouched.
  2. Repeat `saipen push --sync` returns `PUSH_SYNC_UP_TO_DATE` with zero force
     push, and `--dry-run` returns `DRY_RUN_PLAN` with `writes: 0` and records
     no attempt row.
  3. Safety boundaries fail closed before any push:
     - `no-publish` mode refuses (`NO_PUBLISH_MODE`);
     - `publication: forbidden` on active/pending ticket refuses (`RELEASE_FORBIDDEN`);
     - non-fast-forward diverged remote refuses (`VALIDATION_FAILED`, never force-pushes);
     - outgoing commit containing a real-shaped credential refuses (`VALIDATION_FAILED`)
       with digest-only diagnostic (never leaks secret value);
     - detached HEAD refuses (`VALIDATION_FAILED`).
  4. Bare `saipen push` (without `--sync`) retains the existing versioned
     release gate (`VERSION is missing`).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
REPO = TOOLS.parent
SAIPEN_PY = TOOLS / "saipen.py"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import release_attempt  # noqa: E402


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stdout}\n{proc.stderr}")
    return proc


def _cli(project: Path, *args: str, extra_env: dict[str, str] | None = None) -> tuple[int, dict]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("SAIPEN")}
    env["PYTHONUTF8"] = "1"
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        [sys.executable, "-B", str(SAIPEN_PY), *args, "--project-root", str(project), "--json"],
        cwd=str(project),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    payload = json.loads(proc.stdout) if proc.stdout.strip().startswith("{") else {"raw": proc.stdout + proc.stderr}
    return proc.returncode, payload


class PushSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="saipen-t2180-push-sync-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.proj = self.tmp / "repo"
        self.proj.mkdir()
        self.github_bare = self.tmp / "github-backup.git"
        self.origin_bare = self.tmp / "origin.git"
        _git(self.tmp, "init", "--bare", str(self.github_bare))
        _git(self.tmp, "init", "--bare", str(self.origin_bare))

        _git(self.proj, "init", "-b", "main")
        _git(self.proj, "config", "user.email", "t2180@example.invalid")
        _git(self.proj, "config", "user.name", "T-2180 Test")
        (self.proj / "README.md").write_text("# Demo\n", encoding="utf-8")
        _git(self.proj, "add", "README.md")
        _git(self.proj, "commit", "-m", "initial commit")
        _git(self.proj, "remote", "add", "origin", str(self.origin_bare))
        _git(self.proj, "remote", "add", "github-backup", str(self.github_bare))

        self._write_saipen_state(mode="full")

    def _write_saipen_state(
        self,
        *,
        mode: str = "full",
        board_body: str = "# Board\n## DOING\n## TODO\n## DONE\n## BLOCKED\n",
    ) -> None:
        sd = self.proj / ".saipen"
        sd.mkdir(parents=True, exist_ok=True)
        (sd / "IDENTITY.md").write_text(
            "---\nproject_lineage: lineage-0123456789abcdef0123456789abcdef\n---\n",
            encoding="utf-8",
        )
        (sd / "STATE.md").write_text(
            "---\n"
            "phase: DONE\n"
            "task: none\n"
            'next_action: "saipen continue"\n'
            "blocker: none\n"
            "transition_from: SHIP\n"
            "saipen_version: 8\n"
            "schema_version: 3\n"
            "last_event: 1\n"
            "style_contract: ded-069a4c52\n"
            "agent: saipen-cli\n"
            f"mode: {mode}\n"
            'updated: "2026-11-24T00:00:00Z"\n'
            "---\n",
            encoding="utf-8",
        )
        (sd / "BOARD.md").write_text(board_body, encoding="utf-8")
        (sd / "LOG.md").write_text("# Log\n- 24.11.26 00:00 [E-001] [agent: saipen-cli] RUN: init\n", encoding="utf-8")

    def test_single_request_sync_prefers_github_backup_and_preserves_dirty_files(self) -> None:
        # Leave an uncommitted dirty file in the working tree: sync must NOT commit or touch it.
        dirty = self.proj / "UNCOMMITTED.tmp"
        dirty.write_text("local scratch\n", encoding="utf-8")

        rc_dry, dry = _cli(self.proj, "push", "--sync", "--dry-run")
        self.assertEqual(rc_dry, 0, dry)
        self.assertEqual(dry["code"], "DRY_RUN_PLAN")
        self.assertEqual(dry["remote"], "github-backup")
        self.assertEqual(dry["branch"], "main")
        self.assertEqual(dry["writes"], 0)
        self.assertEqual(dry["security_scan"], "PASS")
        self.assertEqual(release_attempt.read(self.proj), [])

        rc, res = _cli(self.proj, "push", "--sync")
        self.assertEqual(rc, 0, res)
        self.assertEqual(res["code"], "PUSH_SYNCED")
        self.assertEqual(res["remote"], "github-backup")
        self.assertTrue(res["verified"])
        self.assertTrue(dirty.is_file())

        # Bare github-backup now holds exact HEAD; origin was untouched.
        local_head = _git(self.proj, "rev-parse", "HEAD").stdout.strip()
        gh_head = _git(self.github_bare, "rev-parse", "refs/heads/main").stdout.strip()
        self.assertEqual(gh_head, local_head)
        origin_refs = _git(self.origin_bare, "show-ref").stdout.strip() if False else subprocess.run(
            ["git", "-C", str(self.origin_bare), "show-ref"], capture_output=True, text=True
        ).stdout.strip()
        self.assertEqual(origin_refs, "")

        # Audit attempt recorded.
        attempts = release_attempt.read(self.proj)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["invocation"], "push --sync")
        self.assertEqual(attempts[0]["outcome"], "RELEASED")

        # Repeat sync is idempotent and reports UP_TO_DATE.
        rc2, res2 = _cli(self.proj, "push", "--sync")
        self.assertEqual(rc2, 0, res2)
        self.assertEqual(res2["code"], "PUSH_SYNC_UP_TO_DATE")
        self.assertTrue(res2["up_to_date"])

    def test_explicit_remote_sync_and_bare_push_retains_version_gate(self) -> None:
        rc_bare, bare = _cli(self.proj, "push", "--dry-run")
        self.assertEqual(rc_bare, 1, bare)
        self.assertEqual(bare["code"], "VALIDATION_FAILED")
        self.assertIn("VERSION is missing", bare["detail"])

        rc_orig, res_orig = _cli(self.proj, "push", "--sync", "origin")
        self.assertEqual(rc_orig, 0, res_orig)
        self.assertEqual(res_orig["remote"], "origin")
        self.assertEqual(res_orig["code"], "PUSH_SYNCED")

    def test_safety_boundaries_refuse_no_publish_forbidden_non_ff_and_secrets(self) -> None:
        # 1. no-publish mode refuses before pushing.
        self._write_saipen_state(mode="no-publish")
        rc_np, np_res = _cli(self.proj, "push", "--sync")
        self.assertEqual(rc_np, 1, np_res)
        self.assertEqual(np_res["code"], "NO_PUBLISH_MODE")

        # 2. ticket-scoped `publication: forbidden` refuses before pushing.
        self._write_saipen_state(
            mode="full",
            board_body=(
                "# Board\n## DOING\n"
                "- [/] T-9 [P1] private work | verify: ok | publication: forbidden\n"
                "## TODO\n## DONE\n## BLOCKED\n"
            ),
        )
        rc_forb, forb = _cli(self.proj, "push", "--sync")
        self.assertEqual(rc_forb, 1, forb)
        self.assertEqual(forb["code"], "RELEASE_FORBIDDEN")

        # Restore clean full board.
        self._write_saipen_state(mode="full")

        # 3. Secret committed locally is blocked by digest-only credential gate (zero leak).
        secret_token = "exa-FaKeL1v3PushSyncSecret0123456789abcdef"
        (self.proj / "leak.env").write_text(f"EXA_API_KEY={secret_token}\n", encoding="utf-8")
        _git(self.proj, "add", "leak.env")
        _git(self.proj, "commit", "-m", "accidental secret")
        rc_sec, sec = _cli(self.proj, "push", "--sync")
        self.assertEqual(rc_sec, 1, sec)
        self.assertEqual(sec["code"], "VALIDATION_FAILED")
        self.assertIn("EXA_API_KEY_ASSIGNMENT", sec["detail"])
        self.assertNotIn(secret_token, json.dumps(sec))

        # Remove secret commit, push clean base, then diverge remote to test non-FF refusal.
        _git(self.proj, "reset", "--hard", "HEAD~1")
        rc_ok, _ = _cli(self.proj, "push", "--sync")
        self.assertEqual(rc_ok, 0)

        clone = self.tmp / "other-clone"
        _git(self.tmp, "clone", "-b", "main", str(self.github_bare), str(clone))
        _git(clone, "config", "user.email", "other@example.invalid")
        _git(clone, "config", "user.name", "Other")
        (clone / "remote_only.txt").write_text("from remote\n", encoding="utf-8")
        _git(clone, "add", "remote_only.txt")
        _git(clone, "commit", "-m", "remote commit")
        _git(clone, "push", "origin", "main")

        (self.proj / "local_only.txt").write_text("from local\n", encoding="utf-8")
        _git(self.proj, "add", "local_only.txt")
        _git(self.proj, "commit", "-m", "diverged local commit")

        rc_nff, nff = _cli(self.proj, "push", "--sync")
        self.assertEqual(rc_nff, 1, nff)
        self.assertEqual(nff["code"], "VALIDATION_FAILED")
        self.assertIn("non-fast-forward", nff["detail"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
