"""T-2210 Wave 3: fail-closed outgoing scans and AUDAPACK containment.

Every case here is an invariant about COMPLETE inspection. A scanner that
silently skips an object and still certifies PASS is the defect class; the
tests use synthetic credentials only and never print their values.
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

from saipen_engine import distribution, export_security, release  # noqa: E402

SECRET = "exa-FaKeL1v3Wave3Secret0123456789abcdef"


def _force_rmtree(path: Path) -> None:
    def _onerror(func, target, _exc_info):
        try:
            os.chmod(target, stat.S_IWRITE)
            func(target)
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


class OutgoingScanCompletenessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="saipen-t2210-outgoing-"))
        self.addCleanup(_force_rmtree, self.tmp)
        self.proj = self.tmp / "repo"
        self.proj.mkdir()
        self.bare = self.tmp / "github-backup.git"
        _git(self.tmp, "init", "--bare", str(self.bare))
        _git(self.proj, "init", "-b", "main")
        _git(self.proj, "config", "user.email", "t2210@example.invalid")
        _git(self.proj, "config", "user.name", "T-2210 Test")
        (self.proj / "README.md").write_text("# T-2210\n", encoding="utf-8")
        _git(self.proj, "add", "README.md")
        _git(self.proj, "commit", "-m", "initial commit")
        _git(self.proj, "remote", "add", "github-backup", str(self.bare))
        sd = self.proj / ".saipen"
        sd.mkdir()
        (sd / "IDENTITY.md").write_text(
            "---\nproject_lineage: lineage-0123456789abcdef0123456789abcdef\n---\n",
            encoding="utf-8",
        )
        (sd / "STATE.md").write_text(
            "---\nphase: DONE\ntask: none\nnext_action: \"saipen continue\"\n"
            "blocker: none\ntransition_from: SHIP\nsaipen_version: 8\n"
            "schema_version: 3\nlast_event: 1\nstyle_contract: ded-069a4c52\n"
            "agent: saipen-cli\nmode: full\nupdated: \"2026-11-25T00:00:00Z\"\n---\n",
            encoding="utf-8",
        )
        (sd / "BOARD.md").write_text(
            "# Board\n## DOING\n## TODO\n## DONE\n## BLOCKED\n", encoding="utf-8"
        )
        (sd / "LOG.md").write_text(
            "# Log\n- 25.11.26 00:00 [E-001] [agent: saipen-cli] RUN: init\n", encoding="utf-8"
        )

    def _refs(self) -> str:
        return subprocess.run(
            ["git", "-C", str(self.bare), "show-ref"], capture_output=True, text=True
        ).stdout.strip()

    def test_oversized_blob_with_trailing_secret_refuses(self) -> None:
        payload = b"x" * (2 * 1024 * 1024 + 128) + f"\nEXA_API_KEY={SECRET}\n".encode()
        (self.proj / "large.bin").write_bytes(payload)
        _git(self.proj, "add", "large.bin")
        _git(self.proj, "commit", "-m", "oversized payload")
        with self.assertRaises(release.ReleaseRefusal) as ctx:
            release.sync_push(self.proj)
        self.assertEqual(ctx.exception.code, "VALIDATION_FAILED")
        self.assertIn("scan", ctx.exception.detail.lower())
        self.assertNotIn(SECRET, ctx.exception.detail)
        self.assertEqual(self._refs(), "")

    def test_unreadable_blob_size_refuses(self) -> None:
        (self.proj / "clean.txt").write_text("clean\n", encoding="utf-8")
        _git(self.proj, "add", "clean.txt")
        _git(self.proj, "commit", "-m", "clean commit")
        real_git = release._git

        def fake_git(root, *args, **kwargs):
            if args and args[0] == "cat-file" and len(args) > 1 and args[1] == "-s":
                return release.GitResult(128, "", "corrupt object metadata")
            return real_git(root, *args, **kwargs)

        with mock.patch.object(release, "_git", side_effect=fake_git):
            with self.assertRaises(release.ReleaseRefusal) as ctx:
                release.sync_push(self.proj)
        self.assertEqual(ctx.exception.code, "VALIDATION_FAILED")
        self.assertEqual(self._refs(), "")

    def test_corrupt_blob_size_output_refuses(self) -> None:
        (self.proj / "clean.txt").write_text("clean\n", encoding="utf-8")
        _git(self.proj, "add", "clean.txt")
        _git(self.proj, "commit", "-m", "clean commit")
        real_git = release._git

        def fake_git(root, *args, **kwargs):
            if args and args[0] == "cat-file" and len(args) > 1 and args[1] == "-s":
                return release.GitResult(0, "not-an-integer")
            return real_git(root, *args, **kwargs)

        with mock.patch.object(release, "_git", side_effect=fake_git):
            with self.assertRaises(release.ReleaseRefusal) as ctx:
                release.sync_push(self.proj)
        self.assertEqual(ctx.exception.code, "VALIDATION_FAILED")
        self.assertEqual(self._refs(), "")

    def test_changed_remote_tip_refuses_before_push(self) -> None:
        (self.proj / "clean.txt").write_text("clean\n", encoding="utf-8")
        _git(self.proj, "add", "clean.txt")
        _git(self.proj, "commit", "-m", "clean commit")
        head = _git(self.proj, "rev-parse", "HEAD").stdout.strip()
        snap_old = release.RemoteSnapshot(True, "", {})
        snap_changed = release.RemoteSnapshot(
            True, "", {"refs/heads/main": "0123456789abcdef0123456789abcdef01234567"}
        )
        with mock.patch.object(
            release, "_remote_snapshot", side_effect=[snap_old, snap_changed]
        ):
            with self.assertRaises(release.ReleaseRefusal) as ctx:
                release.sync_push(self.proj)
        self.assertEqual(ctx.exception.code, "VALIDATION_FAILED")
        self.assertIn("changed", ctx.exception.detail.lower())
        self.assertEqual(self._refs(), "")
        self.assertEqual(_git(self.proj, "rev-parse", "HEAD").stdout.strip(), head)

    def test_clean_commit_still_pushes(self) -> None:
        (self.proj / "clean.txt").write_text("clean\n", encoding="utf-8")
        _git(self.proj, "add", "clean.txt")
        _git(self.proj, "commit", "-m", "clean commit")
        result = release.sync_push(self.proj)
        self.assertEqual(result["code"], "PUSH_SYNCED")
        self.assertEqual(result["security_scan"], "PASS")
        self.assertEqual(
            _git(self.bare, "rev-parse", "refs/heads/main").stdout.strip(),
            _git(self.proj, "rev-parse", "HEAD").stdout.strip(),
        )


class InstallerSurfaceCostTests(unittest.TestCase):
    """O(depth) shipped-surface membership, identical boundary semantics."""

    def setUp(self) -> None:
        sys.path.insert(0, str(TOOLS.parent / "bootstrap"))
        import install_ownership

        self.module = install_ownership

    def test_shipped_surface_membership_preserves_prefix_boundary(self) -> None:
        helper = self.module._shipped_surface_checker(
            ["bin", "saipen/skills", "saipen/skills/zaicode"]
        )
        for rel in (
            "bin",
            "bin/launcher.cmd",
            "saipen/skills",
            "saipen/skills/zaicode",
            "saipen/skills/zaicode/SKILL.md",
        ):
            with self.subTest(rel=rel):
                self.assertTrue(helper(rel))
        for rel in (
            "binaries",
            "bin_other/launcher.cmd",
            "saipen/skillsx",
            ".saipen",
        ):
            with self.subTest(rel=rel):
                self.assertFalse(helper(rel))

    def test_shipped_surface_lookup_is_linear_in_path_depth(self) -> None:
        import time

        shipped = [f"tree{i}" for i in range(800)]
        helper = self.module._shipped_surface_checker(shipped)
        lookups = [f"tree799/child{index}/leaf" for index in range(400)] * 10

        began = time.monotonic()
        for relative in lookups:
            helper(relative)
        elapsed = time.monotonic() - began
        self.assertLess(elapsed, 0.2, f"shipped-surface lookup too slow: {elapsed:.2f}s")


class ExportContainmentTests(unittest.TestCase):
    def test_nested_kitchen_env_dumps_are_non_exportable(self) -> None:
        for rel in (
            ".saipen/kitchen/sub/bg.env",
            ".saipen/kitchen/sub/family.json",
            ".saipen/kitchen/deep/nested/fgfamily.json",
            ".saipen/kitchen/sub/env.json",
            ".saipen/kitchen/deep/env_probe_1.txt",
        ):
            with self.subTest(rel=rel):
                self.assertTrue(distribution.is_non_exportable_path(rel))

    def test_self_scan_exemption_is_exact_not_substring(self) -> None:
        body = f"EXA_API_KEY={SECRET}\n".encode()
        self.assertEqual(
            export_security.scan_bytes("docs/export_security.py.bak", body)[0].pattern,
            "EXA_API_KEY_ASSIGNMENT",
        )
        self.assertEqual(
            export_security.scan_bytes("tools/content_scan.py.copy", body)[0].pattern,
            "EXA_API_KEY_ASSIGNMENT",
        )
        self.assertEqual(
            export_security.scan_bytes("tools/saipen_engine/export_security.py", body), []
        )

    def test_directory_members_are_left_to_the_containment_gate(self) -> None:
        with tempfile.TemporaryDirectory(prefix="saipen-t2210-exportdir-") as name:
            root = Path(name)
            nested = root / "vendor" / "embedded"
            nested.mkdir(parents=True)
            (nested / "thing.txt").write_text("inner\n", encoding="utf-8")
            self.assertEqual(
                export_security.scan_export_members(root, ["vendor/embedded"]), []
            )

    def test_unreadable_export_member_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="saipen-t2210-export-") as name:
            root = Path(name)
            (root / "leak.env").write_bytes(f"EXA_API_KEY={SECRET}\n".encode())
            real_read = Path.read_bytes

            def fake_read(self, *args, **kwargs):
                if self.name == "leak.env":
                    raise OSError("simulated unreadable member")
                return real_read(self, *args, **kwargs)

            with mock.patch.object(Path, "read_bytes", fake_read):
                with self.assertRaises(export_security.ScanIncomplete):
                    export_security.scan_export_members(root, ["leak.env"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
