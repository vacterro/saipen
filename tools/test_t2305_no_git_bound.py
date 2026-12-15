"""T-2305: the no-Git source identity is bounded, not a silent 13-minute hang.

Measured live on a 38 GB non-Git project (C4D repack, 2026-12-05): every
identity call walked and content-hashed the whole tree twice, stalling status,
claim and ticket-done preflights. The fallback now carries a hard ceiling and
fails closed in bounded time with the measured size and the supported routes;
an accepted tree keeps its exact identity and change detection.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import freshness  # noqa: E402


def a_project(body: dict[str, bytes]) -> Path:
    root = Path(tempfile.mkdtemp(prefix="t2305-"))
    for name, data in body.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return root


class CeilingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = a_project({"a.txt": b"x" * 4096, "sub/b.txt": b"y" * 10})
        self.addCleanup(lambda: __import__("shutil").rmtree(self.root, True))

    def test_an_oversized_tree_fails_before_reading_the_content(self):
        with mock.patch.object(
            freshness, "_read_regular_info", side_effect=AssertionError("content read")
        ):
            with self.assertRaises(freshness.FreshnessError) as caught:
                freshness._iter_no_git(self.root, full=False, max_entries=10, max_bytes=100)
        message = str(caught.exception)
        self.assertIn("above the", message)
        self.assertIn("ceiling", message)
        self.assertIn("Git repository", message)
        # The measured value is named, not guessed.
        self.assertIn("4096", message)

    def test_the_entry_ceiling_also_fails_closed(self):
        with self.assertRaises(freshness.FreshnessError) as caught:
            freshness._iter_no_git(self.root, full=False, max_entries=1, max_bytes=10**9)
        self.assertIn("entries", str(caught.exception))

    def test_the_same_fixture_is_accepted_under_a_larger_ceiling(self):
        evidence = freshness._iter_no_git(
            self.root, full=False, max_entries=10, max_bytes=1_000_000
        )
        self.assertEqual(len([item for item in evidence if item.kind == b"F"]), 2)

    def test_the_defaults_bound_the_huge_tree_class(self):
        self.assertLessEqual(freshness.NO_GIT_MAX_ENTRIES, 1_000_000)
        self.assertLessEqual(freshness.NO_GIT_MAX_BYTES, 4 * 1024**3)


class IdentityTests(unittest.TestCase):
    def test_an_accepted_no_git_tree_keeps_its_identity_and_detects_change(self):
        root = a_project({"a.txt": b"one", "sub/b.txt": b"two"})
        self.addCleanup(lambda: __import__("shutil").rmtree(root, True))
        first = freshness.compute_source_identity(root)
        self.assertEqual(first.discovery_model, "no-git-tree-v1")
        again = freshness.compute_source_identity(root)
        self.assertEqual(first.source_tree_fingerprint, again.source_tree_fingerprint)
        (root / "a.txt").write_bytes(b"ONE")
        changed = freshness.compute_source_identity(root)
        self.assertNotEqual(first.source_tree_fingerprint, changed.source_tree_fingerprint)

    @unittest.skipUnless(
        __import__("shutil").which("git"), "Git is required for the git-rooted control"
    )
    def test_a_git_rooted_tree_is_not_subject_to_the_no_git_ceiling(self):
        import subprocess

        root = a_project({"a.txt": b"one"})
        self.addCleanup(lambda: __import__("shutil").rmtree(root, True))
        for command in (
            ["git", "-C", str(root), "init", "-q"],
            ["git", "-C", str(root), "add", "a.txt"],
            ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-q", "-m", "snapshot"],
        ):
            subprocess.run(command, capture_output=True, check=True, timeout=120)
        identity = freshness.compute_source_identity(root)
        self.assertEqual(identity.discovery_model, "git-delta-v1")

    def test_the_normal_mode_in_the_identity_is_untouched(self):
        # The mode is part of the public identity contract; the ceiling may
        # only refuse, never relabel an accepted tree.
        root = a_project({"a.txt": b"one"})
        self.addCleanup(lambda: __import__("shutil").rmtree(root, True))
        identity = freshness.compute_source_identity(root)
        self.assertTrue(identity.source_tree_fingerprint.startswith("no-git-tree-v1:"))


class SubjectScopeTests(unittest.TestCase):
    """T-2309: a declared subject scope is the supported bounded route."""

    def _declare(self, root: Path, payload) -> None:
        (root / "tools").mkdir(exist_ok=True)
        text = payload if isinstance(payload, str) else json.dumps(payload)
        (root / "tools" / "subject_scope.json").write_text(text, encoding="utf-8")

    def test_declared_scope_excludes_build_output_before_the_ceiling(self):
        root = a_project(
            {"src/a.py": b"x" * 100, "dist-next/blob.bin": b"y" * 5000}
        )
        self.addCleanup(lambda: __import__("shutil").rmtree(root, True))
        self._declare(root, {"schema": 1, "excludePaths": ["dist-"], "reason": "build output"})
        from saipen_engine.test_runner import load_subject_scope

        evidence = freshness._iter_no_git(
            root, full=False, max_entries=20, max_bytes=200, scope=load_subject_scope(root)
        )
        names = [item.path for item in evidence if item.kind == b"F"]
        self.assertFalse(any(b"dist-next" in name for name in names), names)
        self.assertTrue(any(name.endswith(b"src/a.py") for name in names), names)

    def test_identity_honours_the_scope_and_still_detects_source_change(self):
        root = a_project(
            {"src/a.py": b"one", "dist-next/blob.bin": b"y" * 4096}
        )
        self.addCleanup(lambda: __import__("shutil").rmtree(root, True))
        self._declare(root, {"schema": 1, "excludePaths": ["dist-"]})
        with mock.patch.object(freshness, "NO_GIT_MAX_BYTES", 400):
            first = freshness.compute_source_identity(root)
            (root / "dist-next" / "blob.bin").write_bytes(b"z" * 4096)
            again = freshness.compute_source_identity(root)
            self.assertEqual(
                first.source_tree_fingerprint, again.source_tree_fingerprint,
                "build output outside the declared subject is not source input",
            )
            (root / "src" / "a.py").write_bytes(b"ONE")
            changed = freshness.compute_source_identity(root)
        self.assertNotEqual(first.source_tree_fingerprint, changed.source_tree_fingerprint)

    def test_a_malformed_declaration_refuses_instead_of_hashing_everything(self):
        root = a_project({"a.txt": b"one"})
        self.addCleanup(lambda: __import__("shutil").rmtree(root, True))
        self._declare(root, "{not json")
        with self.assertRaises(freshness.FreshnessError) as caught:
            freshness.compute_source_identity(root)
        self.assertIn("subject_scope.json", str(caught.exception))

    def test_excluded_directory_names_work_at_any_depth(self):
        root = a_project({"src/a.py": b"one", "vendor/lib/cache.bin": b"y" * 4096})
        self.addCleanup(lambda: __import__("shutil").rmtree(root, True))
        self._declare(root, {"schema": 1, "excludeDirectoryNames": ["vendor"]})
        with mock.patch.object(freshness, "NO_GIT_MAX_BYTES", 100):
            identity = freshness.compute_source_identity(root)
        self.assertTrue(identity.source_tree_fingerprint.startswith("no-git-tree-v1:"))


if __name__ == "__main__":
    unittest.main()
