"""T-2377: a family shard copies the record stores, not the evidence archive.

Every family shard takes its own copy of the source subject. Before this ticket
that copy included the whole immutable `.saipen/evidence` archive (~1.7 GiB in
this project), although the suite reads only a few paths in it. The policy is
declared as data in `tools/sandbox_scope.json` (`family_evidence`): the copy
keeps those entries and drops the rest.

Run: python -B -m unittest tools.test_t2377_family_evidence_copy
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import core_unit  # noqa: E402
from saipen_engine import sandbox_scope  # noqa: E402
from saipen_engine import test_runner as tr  # noqa: E402

ROOT = TOOLS.parent
EVIDENCE_SCOPE = {"mode": "DECLARED", "trees": [".saipen/evidence"]}
#: The measured policy this project declares; assertions below pin it.
KEEP = sandbox_scope.family_evidence_keep(ROOT)


class FamilyEvidenceCopyTests(unittest.TestCase):
    def source(self) -> tuple[Path, Path]:
        base = Path(tempfile.mkdtemp(prefix="saipen-t2377-"))
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        src = base / "src"
        (src / ".saipen" / "evidence" / "suite").mkdir(parents=True)
        (src / ".saipen" / "evidence" / "core-unit").mkdir(parents=True)
        (src / ".saipen" / "evidence" / "T-OLD").mkdir(parents=True)
        (src / ".saipen" / "STATE.md").write_text("state\n", encoding="utf-8")
        (src / ".saipen" / "evidence" / "suite" / "declaration.json").write_text(
            "{}", encoding="utf-8"
        )
        (src / ".saipen" / "evidence" / "core-unit" / "rec.json").write_text(
            "{}", encoding="utf-8"
        )
        (src / ".saipen" / "evidence" / "T-OLD" / "big.bin").write_bytes(b"x" * 10_000)
        (src / "file.txt").write_text("subject\n", encoding="utf-8")
        return src, base

    def test_the_declared_policy_names_the_required_and_measured_entries(self):
        self.assertIsNotNone(KEEP)
        self.assertIn("suite", KEEP)
        self.assertIn("core-unit", KEEP)
        # Survey-measured readers: dropping one turns a passing family module
        # into FileNotFoundError, so every one is required.
        for name in (
            "T-1434-limisaw-problem-20260920",
            "T-1553-host-enforcement-matrix",
            "T-1816-audapack-provenance-inventory.md",
            "T-1817-diagnosis-delivery.md",
            "T-1817-zaicode-host-handoff.md",
            "T-1829-cost-collapse",
            "T-1914-installed-runtime-parity",
            "T-1924",
        ):
            self.assertIn(name, KEEP)

    def test_an_absent_policy_keeps_the_legacy_whole_archive(self):
        base = Path(tempfile.mkdtemp(prefix="saipen-t2377-policy-"))
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        self.assertIsNone(sandbox_scope.family_evidence_keep(base))

    def test_the_policy_refuses_a_path_instead_of_a_child_name(self):
        base = Path(tempfile.mkdtemp(prefix="saipen-t2377-policy-"))
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        (base / "tools").mkdir()
        (base / "tools" / "sandbox_scope.json").write_text(
            json.dumps({"schema": 1, "modules": {}, "family_evidence": ["../escape"]}),
            encoding="utf-8",
        )
        with self.assertRaises(sandbox_scope.ScopeError):
            sandbox_scope.family_evidence_keep(base)

    def test_family_copy_keeps_the_policy_and_drops_the_archive(self):
        src, base = self.source()
        sandbox = base / "sandbox"
        metrics = core_unit.copy_tree_consistent(
            src, sandbox, tr._ignore_copy, evidence_keep=KEEP
        )
        self.assertTrue(
            (sandbox / ".saipen" / "evidence" / "suite" / "declaration.json").is_file()
        )
        self.assertTrue(
            (sandbox / ".saipen" / "evidence" / "core-unit" / "rec.json").is_file()
        )
        self.assertFalse((sandbox / ".saipen" / "evidence" / "T-OLD").exists())
        # Project resolution still reads the canonical top-level files.
        self.assertTrue((sandbox / ".saipen" / "STATE.md").is_file())
        self.assertEqual(metrics["evidence_keep"], sorted(KEEP))

    def test_a_declared_evidence_scope_still_copies_the_whole_archive(self):
        # The focused scope mechanism predates this policy and is unchanged: a
        # subject that DECLARES it reads `.saipen/evidence` gets all of it. The
        # family policy is a call-site decision, never a copier default, so a
        # fixture copy of its own tree keeps every byte.
        src, base = self.source()
        sandbox = base / "sandbox"
        metrics = core_unit.copy_tree_consistent(
            src, sandbox, tr._ignore_copy, scope=EVIDENCE_SCOPE
        )
        self.assertTrue(
            (sandbox / ".saipen" / "evidence" / "T-OLD" / "big.bin").is_file()
        )
        self.assertIsNone(metrics["evidence_keep"])

    def test_the_filtered_copy_is_smaller_than_the_full_archive(self):
        src, base = self.source()
        filtered = base / "filtered"
        full = base / "full"
        filtered_metrics = core_unit.copy_tree_consistent(
            src, filtered, tr._ignore_copy, evidence_keep=KEEP
        )
        full_metrics = core_unit.copy_tree_consistent(
            src, full, tr._ignore_copy, scope=EVIDENCE_SCOPE
        )
        self.assertLess(
            filtered_metrics["canonical_bytes"], full_metrics["canonical_bytes"]
        )


if __name__ == "__main__":
    unittest.main()
