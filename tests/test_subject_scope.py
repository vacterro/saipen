"""T-2246: the declared subject scope, proved against the digest and the copy.

The declaration exists for one reason: a project whose tested subject contains
package-manager caches, packaged build output or a nested product repository
made every BUILD-boundary digest read tens of gigabytes. The rule must narrow
ONLY what the project declares, must never hide a genuine test dependency, and
must be the SAME file set the sandbox copy carries -- otherwise a record would
attest bytes its own copy never had (T-1521).

Every case here is a behaviour, not an implementation detail.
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

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine.core_unit import copy_tree_consistent, tree_fingerprint
from saipen_engine.test_runner import (
    SUBJECT_SCOPE_REL,
    SubjectScopeError,
    _ignore_copy,
    _is_reparse_directory,
    load_subject_scope,
)

DECLARATION = {
    "schema": 1,
    "excludeDirectoryNames": ["node_modules"],
    "excludePaths": ["nested/packages/app/dist/", "nested/packages/app/dist-"],
}


class SubjectScopeCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="saipen-subject-scope-")
        self.root = Path(self._tmp.name) / "subject"
        (self.root / "src").mkdir(parents=True)
        (self.root / "src" / "app.py").write_text("source-v1", encoding="utf-8")
        (self.root / "pnpm-lock.yaml").write_text("lock-v1", encoding="utf-8")
        (self.root / "tsconfig.json").write_text("{}", encoding="utf-8")
        # A dependency tree NESTED below the top level: the legacy rule only
        # drops such names at the top, so this is the tree that made the
        # measured subject enormous.
        (self.root / "nested" / "node_modules" / "pkg").mkdir(parents=True)
        (self.root / "nested" / "node_modules" / "pkg" / "index.js").write_text("dep-v1", encoding="utf-8")
        (self.root / "nested" / "packages" / "app" / "dist").mkdir(parents=True)
        (self.root / "nested" / "packages" / "app" / "dist" / "bundle.js").write_text("artifact-v1", encoding="utf-8")
        (self.root / "nested" / "packages" / "app" / "dist-next").mkdir(parents=True)
        (self.root / "nested" / "packages" / "app" / "dist-next" / "bundle.js").write_text("staged-v1", encoding="utf-8")
        (self.root / "nested" / "packages" / "app" / "src").mkdir(parents=True)
        (self.root / "nested" / "packages" / "app" / "src" / "main.ts").write_text("app-v1", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def declare(self, payload=None) -> None:
        directory = self.root / Path(SUBJECT_SCOPE_REL).parent
        directory.mkdir(parents=True, exist_ok=True)
        value = DECLARATION if payload is None else payload
        text = value if isinstance(value, str) else json.dumps(value)
        (self.root / SUBJECT_SCOPE_REL).write_text(text, encoding="utf-8")

    def copied_paths(self) -> list[str]:
        sandbox = Path(self._tmp.name) / "sandbox"
        copy_tree_consistent(self.root, sandbox, _ignore_copy)
        return sorted(path.relative_to(sandbox).as_posix() for path in sandbox.rglob("*") if path.is_file())

    def attested_paths(self) -> list[str]:
        scope = load_subject_scope(self.root)
        attested = []
        for path in self.root.rglob("*"):
            relative = path.relative_to(self.root)
            parts = relative.parts[:-1]
            if not path.is_file():
                continue
            if any(part in {"__pycache__"} for part in parts):
                continue
            if any(scope.excludes(self.root.joinpath(*parts[: index + 1])) for index in range(len(parts))):
                continue
            if any(_is_reparse_directory(self.root.joinpath(*parts[: index + 1])) for index in range(len(parts))):
                continue
            attested.append(relative.as_posix())
        return sorted(attested)

    # --- legacy behaviour -------------------------------------------------

    def test_no_declaration_keeps_the_legacy_file_set(self) -> None:
        scope = load_subject_scope(self.root)
        self.assertIsNone(scope.root)
        self.assertIsNone(scope.sha256)
        first = tree_fingerprint(self.root)
        (self.root / "nested" / "node_modules" / "pkg" / "index.js").write_text("dep-v2", encoding="utf-8")
        self.assertNotEqual(
            tree_fingerprint(self.root),
            first,
            "without a declaration a nested dependency tree is inside the subject",
        )

    def test_missing_declaration_is_not_a_refusal(self) -> None:
        self.assertFalse((self.root / SUBJECT_SCOPE_REL).exists())
        load_subject_scope(self.root)  # must not raise

    # --- declared behaviour ----------------------------------------------

    def test_declaration_excludes_nested_dependency_and_build_trees(self) -> None:
        self.declare()
        first = tree_fingerprint(self.root)
        (self.root / "nested" / "node_modules" / "pkg" / "index.js").write_text("dep-v2", encoding="utf-8")
        (self.root / "nested" / "packages" / "app" / "dist" / "bundle.js").write_text("artifact-v2", encoding="utf-8")
        (self.root / "nested" / "packages" / "app" / "dist-next" / "bundle.js").write_text("staged-v2", encoding="utf-8")
        self.assertEqual(
            tree_fingerprint(self.root),
            first,
            "a dependency or packaged-artifact change must not move the attested subject",
        )

    def test_source_lockfile_and_config_changes_still_move_the_digest(self) -> None:
        self.declare()
        for relative, payload in (
            ("src/app.py", "source-v2"),
            ("nested/packages/app/src/main.ts", "app-v2"),
            ("pnpm-lock.yaml", "lock-v2"),
            ("tsconfig.json", '{"strict": true}'),
        ):
            before = tree_fingerprint(self.root)
            (self.root / relative).write_text(payload, encoding="utf-8")
            self.assertNotEqual(tree_fingerprint(self.root), before, f"{relative} must stay in the subject")

    def test_a_new_source_file_moves_the_digest(self) -> None:
        self.declare()
        before = tree_fingerprint(self.root)
        (self.root / "nested" / "packages" / "app" / "src" / "extra.ts").write_text("new", encoding="utf-8")
        self.assertNotEqual(tree_fingerprint(self.root), before)

    def test_declaration_file_itself_is_part_of_the_subject(self) -> None:
        self.declare()
        before = tree_fingerprint(self.root)
        payload = dict(DECLARATION, excludeDirectoryNames=["node_modules", ".turbo"])
        self.declare(payload)
        self.assertNotEqual(
            tree_fingerprint(self.root),
            before,
            "a scope decision must be able to move the identity it describes",
        )

    def test_copy_carries_exactly_the_attested_file_set(self) -> None:
        self.declare()
        self.assertEqual(self.copied_paths(), self.attested_paths())

    def test_backslash_entries_are_normalised(self) -> None:
        self.declare(dict(DECLARATION, excludePaths=["nested\\packages\\app\\dist\\"]))
        scope = load_subject_scope(self.root)
        self.assertIn("nested/packages/app/dist/", scope.path_entries)
        self.assertTrue(scope.excludes(self.root / "nested" / "packages" / "app" / "dist"))

    def test_case_variant_entry_matches_on_windows(self) -> None:
        self.declare(dict(DECLARATION, excludePaths=["Nested/Packages/App/Dist/"]))
        scope = load_subject_scope(self.root)
        matches = scope.excludes(self.root / "nested" / "packages" / "app" / "dist")
        self.assertEqual(matches, os.name == "nt")

    def test_unknown_declared_name_matches_nothing(self) -> None:
        self.declare(dict(DECLARATION, excludePaths=["no/such/path/"]))
        self.assertGreater(len(self.attested_paths()), 3)

    # --- refusals ---------------------------------------------------------

    def test_unreadable_json_is_refused(self) -> None:
        self.declare("{not json")
        with self.assertRaises(SubjectScopeError):
            load_subject_scope(self.root)

    def test_unsupported_schema_is_refused(self) -> None:
        self.declare(dict(DECLARATION, schema=2))
        with self.assertRaises(SubjectScopeError):
            load_subject_scope(self.root)

    def test_unknown_key_is_refused(self) -> None:
        self.declare(dict(DECLARATION, excludePath=["typo"]))
        with self.assertRaises(SubjectScopeError):
            load_subject_scope(self.root)

    def test_absolute_and_escaping_entries_are_refused(self) -> None:
        for entry in ("/etc", "../outside", "nested/../../outside"):
            with self.subTest(entry=entry):
                self.declare(dict(DECLARATION, excludePaths=[entry]))
                with self.assertRaises(SubjectScopeError):
                    load_subject_scope(self.root)

    def test_directory_name_with_a_separator_is_refused(self) -> None:
        self.declare(dict(DECLARATION, excludeDirectoryNames=["nested/node_modules"]))
        with self.assertRaises(SubjectScopeError):
            load_subject_scope(self.root)

    def test_non_string_entries_are_refused(self) -> None:
        self.declare(dict(DECLARATION, excludeDirectoryNames=[1]))
        with self.assertRaises(SubjectScopeError):
            load_subject_scope(self.root)

    # --- junctions --------------------------------------------------------

    @unittest.skipUnless(os.name == "nt", "junctions are a Windows reparse point")
    def test_junction_is_never_descended(self) -> None:
        outside = Path(self._tmp.name) / "outside"
        outside.mkdir()
        (outside / "big.bin").write_text("x", encoding="utf-8")
        link = self.root / "nested" / "junction"
        made = subprocess.run(
            ["cmd", "/d", "/c", "mklink", "/J", str(link), str(outside)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if made.returncode != 0:
            self.skipTest("mklink /J unavailable in this environment")
        self.declare()
        attested = self.attested_paths()
        self.assertFalse([path for path in attested if path.startswith("nested/junction/")])
        copied = self.copied_paths()
        self.assertFalse([path for path in copied if path.startswith("nested/junction/")])
        shutil.rmtree(link, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
