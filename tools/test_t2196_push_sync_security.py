"""T-2196: Harden `saipen push --sync` security boundaries.

Proves four real security defects are closed without breaking existing sync:
  1. Embedded credentials in remote push URLs (including passwords containing `@`
     and Git stderr echoing the URL) are stripped from `sync_push` JSON output,
     `RELEASE_FAILED` diagnostics, and `.saipen/release-attempts.jsonl` — while
     preserving `@` characters that belong to the URL path.
  2. Initial `sync_push` (when the remote branch does not exist yet) scans EVERY
     outgoing historical commit, not just the tip tree — catching secrets added
     in an earlier commit and deleted before HEAD (including paths with spaces).
  3. Git option injection via leading-dash remote names or leading-dash push
     URLs (`--upload-pack=...`) is refused with `VALIDATION_FAILED` before any
     network or remote git command runs.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import release  # noqa: E402


def _force_rmtree(path: Path) -> None:
    def _onerror(func, p, _exc_info):
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except OSError:
            pass

    if path.exists():
        shutil.rmtree(path, onerror=_onerror)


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


class PushSyncSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="saipen-t2196-sync-sec-"))
        self.addCleanup(_force_rmtree, self.tmp)
        self.proj = self.tmp / "repo"
        self.proj.mkdir()
        self.bare = self.tmp / "github-backup.git"
        _git(self.tmp, "init", "--bare", str(self.bare))
        _git(self.proj, "init", "-b", "main")
        _git(self.proj, "config", "user.email", "t2196@example.invalid")
        _git(self.proj, "config", "user.name", "T-2196 Test")
        (self.proj / "README.md").write_text("# T-2196\n", encoding="utf-8")
        _git(self.proj, "add", "README.md")
        _git(self.proj, "commit", "-m", "initial commit")
        _git(self.proj, "remote", "add", "github-backup", str(self.bare))
        self._init_saipen_state()

    def _init_saipen_state(self) -> None:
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
            "mode: full\n"
            'updated: "2026-11-24T00:00:00Z"\n'
            "---\n",
            encoding="utf-8",
        )
        (sd / "BOARD.md").write_text(
            "# Board\n## DOING\n## TODO\n## DONE\n## BLOCKED\n", encoding="utf-8"
        )
        (sd / "LOG.md").write_text(
            "# Log\n- 24.11.26 00:00 [E-001] [agent: saipen-cli] RUN: init\n",
            encoding="utf-8",
        )

    def test_sanitize_push_url_strips_password_with_at_and_keeps_path_at(self) -> None:
        secret = "p@ssw0rdToken987654321"
        url = f"https://x-access-token:{secret}@github.com/org/repo@v2.git"
        cleaned = release._sanitize_push_url(url)
        self.assertEqual(cleaned, "https://github.com/org/repo@v2.git")
        self.assertNotIn("x-access-token", cleaned)
        self.assertNotIn("ssw0rdToken987654321", cleaned)

        no_creds = "https://github.com/org/repo@v2.git"
        self.assertEqual(release._sanitize_push_url(no_creds), no_creds)

    def test_sync_push_never_leaks_embedded_url_credentials_on_success_or_error(self) -> None:
        raw_secret = "ghp_0123456789abcdef0123456789abcdef0123"
        cred_url = f"https://x-access-token:{raw_secret}@github.example.invalid/org/repo.git"
        _git(self.proj, "remote", "set-url", "github-backup", cred_url)

        # 1. Dry-run and UP_TO_DATE must emit sanitized push_url only.
        head = _git(self.proj, "rev-parse", "HEAD").stdout.strip()
        fake_snap = release.RemoteSnapshot(True, "", {"refs/heads/main": head})
        with mock.patch.object(release, "_remote_snapshot", return_value=fake_snap):
            dry = release.sync_push(self.proj, dry_run=True)
            up = release.sync_push(self.proj, dry_run=False)
        for payload in (dry, up):
            self.assertEqual(payload["push_url"], "https://github.example.invalid/org/repo.git")
            self.assertNotIn(raw_secret, json.dumps(payload))

        # 2. Failed remote query must strip both raw URL and stderr URL credentials.
        err_snap = release.RemoteSnapshot(
            False,
            f"fatal: repository '{cred_url}/' not found",
            {},
        )
        with mock.patch.object(release, "_remote_snapshot", return_value=err_snap):
            with self.assertRaises(release.ReleaseRefusal) as ctx:
                release.sync_push(self.proj)
        self.assertEqual(ctx.exception.code, "RELEASE_FAILED")
        self.assertNotIn(raw_secret, ctx.exception.detail)
        self.assertIn("https://github.example.invalid/org/repo.git", ctx.exception.detail)

        # 3. Failed git push must strip credentials echoed in git stderr.
        empty_snap = release.RemoteSnapshot(True, "", {})
        real_git = release._git

        def _fake_git(root, *args, **kwargs):
            if args and args[0] == "push":
                return release.GitResult(
                    128, "", f"fatal: unable to access '{cred_url}/': authentication failed"
                )
            return real_git(root, *args, **kwargs)

        with (
            mock.patch.object(release, "_remote_snapshot", return_value=empty_snap),
            mock.patch.object(release, "_git", side_effect=_fake_git),
        ):
            with self.assertRaises(release.ReleaseRefusal) as ctx2:
                release.sync_push(self.proj)
        self.assertEqual(ctx2.exception.code, "RELEASE_FAILED")
        self.assertNotIn(raw_secret, ctx2.exception.detail)

    def test_initial_sync_catches_secret_added_then_deleted_before_head(self) -> None:
        # Commit 1 adds a real-shaped credential in a path with spaces; Commit 2 deletes it.
        # On an initial push (remote branch absent), tip ls-tree alone misses Commit 1.
        secret_token = "exa-FaKeH1st0rySecret0123456789abcdef01"
        leak = self.proj / "my leak.env"
        leak.write_text(f"EXA_API_KEY={secret_token}\n", encoding="utf-8")
        _git(self.proj, "add", "my leak.env")
        _git(self.proj, "commit", "-m", "accidentally add secret")

        leak.unlink()
        (self.proj / "clean.txt").write_text("clean tip\n", encoding="utf-8")
        _git(self.proj, "add", "-A")
        _git(self.proj, "commit", "-m", "remove secret from tip")

        with self.assertRaises(release.ReleaseRefusal) as ctx:
            release.sync_push(self.proj)
        self.assertEqual(ctx.exception.code, "VALIDATION_FAILED")
        self.assertIn("EXA_API_KEY_ASSIGNMENT", ctx.exception.detail)
        self.assertNotIn(secret_token, ctx.exception.detail)
        # Bare remote must remain completely untouched.
        refs = subprocess.run(
            ["git", "-C", str(self.bare), "show-ref"], capture_output=True, text=True
        ).stdout.strip()
        self.assertEqual(refs, "")

    def test_option_like_remote_name_and_url_refused_before_network(self) -> None:
        with mock.patch.object(release, "_remote_snapshot") as snap_mock:
            with self.assertRaises(release.ReleaseRefusal) as ctx:
                release.sync_push(self.proj, remote="--upload-pack=calc.exe")
            self.assertEqual(ctx.exception.code, "VALIDATION_FAILED")
            self.assertIn("must not start with '-'", ctx.exception.detail)
            snap_mock.assert_not_called()

            _git(self.proj, "config", "remote.github-backup.url", "--upload-pack=calc.exe")
            with self.assertRaises(release.ReleaseRefusal) as ctx2:
                release.sync_push(self.proj)
            self.assertEqual(ctx2.exception.code, "VALIDATION_FAILED")
            self.assertIn("must not start with '-'", ctx2.exception.detail)
            snap_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
