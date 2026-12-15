"""T-1521: one subject-membership authority for the copy AND the fingerprint.

Measured on the FastPrompter project before this rule: the tested subject was
141 798 files / 4.99 GB, of which the source was 1 518 files / 81 MB, while
`build/` held 2.28 GB and the live portable `data/` directory 45 367 files /
1.11 GB. Worse than the cost, the product WRITES `data/` while it runs, so a
focused record answered "tested a different tree" while all 53 tests in it
passed -- a false negative indistinguishable from a real one.

The rule: a fixed, content-independent list of TOP-LEVEL names
(`test_runner.NON_SUBJECT_TOP_LEVEL` plus run-generated prefixes) is left out
of the sandbox copy and out of the attested identity, and both read the SAME
authority so a record can never attest bytes its copy did not carry. A
directory with one of those names deeper in the tree stays ordinary subject
matter.
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import core_unit  # noqa: E402
from saipen_engine.test_runner import (  # noqa: E402
    _ignore_copy,
    non_subject_top_level,
)


class NonSubjectTopLevel(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.mkdtemp(prefix="t1521-")
        self.addCleanup(shutil.rmtree, tmp, True)
        self.root = Path(tmp) / "project"
        (self.root / "tools").mkdir(parents=True)
        (self.root / "tools" / "engine.py").write_text("VALUE = 1\n", encoding="utf-8")
        (self.root / ".saipen").mkdir()
        (self.root / ".saipen" / "STATE.md").write_text("---\nphase: DONE\n---\n", encoding="utf-8")
        for rel, body in (
            ("build/output.bin", "built\n"),
            ("data/local.db-wal", "live\n"),
            (".venv/Scripts/python.exe", "image\n"),
            ("_RECOVERY_T1/old.bin", "recovered\n"),
            (".release-fp-1/snapshot.bin", "snapshot\n"),
            (".claude/session.json", "{}\n"),
            ("_work/probes/run-1/RUN.json", "{}\n"),
        ):
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8")

    # -- the authority itself ------------------------------------------------

    def test_the_declared_names_are_the_non_subject_set(self) -> None:
        names = [
            "build", "data", ".venv", "_RECOVERY_T9", ".release-fp-7",
            "_work", "src", "tests",
        ]
        self.assertEqual(
            non_subject_top_level(names),
            {"build", "data", ".venv", "_RECOVERY_T9", ".release-fp-7", "_work"},
        )

    def test_the_project_scratch_root_is_not_subject(self) -> None:
        # T-2310: `_work/` is the registered agent scratch root. A family log
        # written there after the copy must not move the attested fingerprint.
        before = core_unit.tree_fingerprint(self.root)
        (self.root / "_work" / "probes" / "run-1" / "family.log").write_text(
            "run output\n", encoding="utf-8"
        )
        self.assertEqual(core_unit.tree_fingerprint(self.root), before)
        # Only the TOP level is exempt: a nested `_work` is ordinary subject.
        nested = self.root / "tools" / "_work" / "fixture.txt"
        nested.parent.mkdir(parents=True)
        nested.write_text("subject\n", encoding="utf-8")
        self.assertNotEqual(core_unit.tree_fingerprint(self.root), before)

    # -- the fingerprint -----------------------------------------------------

    def test_live_runtime_data_does_not_move_the_fingerprint(self) -> None:
        before = core_unit.tree_fingerprint(self.root)
        (self.root / "data" / "local.db-wal").write_text("the product wrote this\n",
                                                        encoding="utf-8")
        (self.root / "data" / "local.db").write_text("and this\n", encoding="utf-8")
        self.assertEqual(core_unit.tree_fingerprint(self.root), before)

    def test_a_rebuild_does_not_move_the_fingerprint(self) -> None:
        before = core_unit.tree_fingerprint(self.root)
        (self.root / "build" / "output.bin").write_text("rebuilt\n", encoding="utf-8")
        (self.root / "build" / "new-artifact.exe").write_text("x\n", encoding="utf-8")
        self.assertEqual(core_unit.tree_fingerprint(self.root), before)

    def test_a_source_edit_still_moves_the_fingerprint(self) -> None:
        before = core_unit.tree_fingerprint(self.root)
        (self.root / "tools" / "engine.py").write_text("VALUE = 2\n", encoding="utf-8")
        self.assertNotEqual(core_unit.tree_fingerprint(self.root), before)

    def test_a_nested_directory_with_a_declared_name_is_subject(self) -> None:
        before = core_unit.tree_fingerprint(self.root)
        nested = self.root / "tests" / "data"
        nested.mkdir(parents=True)
        (nested / "fixture.bin").write_text("a declared fixture\n", encoding="utf-8")
        self.assertNotEqual(core_unit.tree_fingerprint(self.root), before)

    # -- the copy, and the parity that makes the record honest ---------------

    def test_cargo_intermediates_do_not_mask_a_changed_release_binary(self):
        shutil.copyfile(TOOLS / "subject_scope.json", self.root / "tools/subject_scope.json")
        crate = Path("rust/saipen-admission-doctor")
        release = crate / "target/release"
        binary = release / "saipen-admission-doctor.exe"
        kept = (binary, crate / "src/main.rs", crate / "Cargo.lock",
                Path("rust/other/target/debug/input"), release / "deps-extra/control")
        ignored = (crate / "target/debug/test.exe", crate / "target/wrong-port/test.exe",
                   release / "deps/object")
        for path in (*kept, *ignored):
            (self.root / path).parent.mkdir(parents=True, exist_ok=True)
            (self.root / path).write_bytes(b"before")
        before = core_unit.tree_fingerprint(self.root)
        for path in ignored:
            (self.root / path).write_bytes(b"after")
        self.assertEqual(core_unit.tree_fingerprint(self.root), before)
        target = self.root.parent / "copy"
        core_unit.copy_tree_consistent(self.root, target, _ignore_copy)
        self.assertEqual(core_unit.tree_fingerprint(target), before)
        for path in ignored:
            self.assertFalse((target / path).exists(), path)
        for path in kept:
            self.assertEqual((target / path).read_bytes(), b"before")
            (target / path).write_bytes(b"after")
            self.assertNotEqual(core_unit.tree_fingerprint(target), before, path)
            (target / path).write_bytes(b"before")

    def test_the_sandbox_copy_holds_no_non_subject_tree_and_matches(self) -> None:
        sandbox = Path(tempfile.mkdtemp(prefix="t1521-sandbox-"))
        self.addCleanup(shutil.rmtree, sandbox, True)
        target = sandbox / "copy"
        core_unit.copy_tree_consistent(self.root, target, _ignore_copy)
        for rel in ("build", "data", ".venv", "_RECOVERY_T1", ".release-fp-1", ".claude"):
            self.assertFalse((target / rel).exists(), rel)
        self.assertTrue((target / "tools" / "engine.py").is_file())
        self.assertTrue((target / ".saipen" / "STATE.md").is_file())
        self.assertEqual(
            core_unit.tree_fingerprint(target), core_unit.tree_fingerprint(self.root))


if __name__ == "__main__":
    unittest.main()
