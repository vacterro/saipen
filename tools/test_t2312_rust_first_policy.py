"""T-2312 / SAIHANDOFF XIX: one canonical Rust-first policy and its projection.

This is an inheritance guard, not a migration acceptance test: it proves the
policy has ONE authoritative owner, a compact projection that reaches every
managed agent, and that the projection does not smuggle the full policy into
every document (or exceed the declared protocol budgets). Behavioral migration
acceptance lives with the follow-up campaign tickets.
"""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
import shutil
import tempfile
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import project_block  # noqa: E402

POLICY = ROOT / "saipen" / "MAINTENANCE.md"
PROJECTION = ROOT / "saipen" / "ACTIVATION_BLOCK.md"
REGISTRY = ROOT / "saipen" / "REGISTRY.json"


class RustFirstPolicyTests(unittest.TestCase):
    def test_the_policy_has_one_registered_owner(self):
        registry = json.loads(REGISTRY.read_text(encoding="utf-8-sig"))
        fact = registry["semantic_baseline"]["facts"]["RUST-FIRST-01"]
        self.assertEqual(fact["owner"], "saipen/MAINTENANCE.md")
        self.assertEqual(fact["test"], "tools/test_t2312_rust_first_policy.py")
        self.assertEqual(registry["rule_owners"]["RUST-FIRST-01"], "saipen/MAINTENANCE.md")
        text = POLICY.read_text(encoding="utf-8-sig")
        self.assertIn("<!-- RULE-OWNER: RUST-FIRST-01 -->", text)

    def test_the_authoritative_policy_keeps_the_operator_boundary(self):
        text = POLICY.read_text(encoding="utf-8-sig")
        for phrase in (
            "prefer Rust for new standalone",
            "RUST FIRST is not RUST ONLY",
            "Rust Anything",
            "verified behavioral parity",
            "continue existing user objectives first",
            "analyze -> record -> port -> compare -> verify -> activate",
            "supplements\nSAIPEN verification",
            "Explicit Stop, pause, read-only scope",
        ):
            self.assertIn(" ".join(phrase.split()), " ".join(text.split()), phrase)

    def test_the_compact_projection_reaches_managed_agents(self):
        text = PROJECTION.read_text(encoding="utf-8-sig")
        self.assertIn("RUST-FIRST-01", text)
        self.assertIn("prefer Rust for new standalone", " ".join(text.split()))
        self.assertIn("MAINTENANCE.md §2.2a", text)
        # Projection, not a second policy: the full workflow stays in the owner.
        self.assertNotIn("analyze -> record -> port", text)
        self.assertLess(len(text.encode("utf-8")), 4500)

    def test_a_new_project_block_inherits_the_preference(self):
        block = project_block.current_block().decode("ascii")
        self.assertIn("RUST-FIRST-01", block)
        self.assertIn("prefer Rust for new standalone", " ".join(block.split()))
        self.assertIn("RUST FIRST is not RUST ONLY", block)

    def test_an_old_project_block_is_repaired_in_place(self):
        base = Path(tempfile.mkdtemp(prefix="t2312-block-"))
        self.addCleanup(shutil.rmtree, base, True)
        (base / ".saipen").mkdir()
        old = project_block.current_block().replace(
            b"(project block 2)", b"(project block 1)"
        )
        target = base / "AGENTS.md"
        target.write_bytes(b"prefix\n" + old + b"\nsuffix\n")
        result = project_block.repair(base)
        self.assertTrue(result.get("ok"), result)
        text = target.read_text(encoding="utf-8")
        self.assertIn("RUST-FIRST-01", text)
        self.assertTrue(text.startswith("prefix\n"), text[:40])
        self.assertTrue(text.endswith("suffix\n"), text[-40:])

    def test_the_declared_protocol_budgets_still_pass(self):
        completed = subprocess.run(
            [sys.executable, str(TOOLS / "protocol_budget.py"), "--summary"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(ROOT),
            check=False,
            timeout=300,
        )
        rows = {}
        for line in completed.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 4 and parts[1].isdigit() and parts[3].isdigit():
                rows[parts[0]] = (int(parts[1]), int(parts[3]), parts[4])
        self.assertEqual(rows.get("cold", (0, 0, "FAIL"))[2], "PASS", completed.stdout)
        self.assertEqual(
            rows.get("ordinary_continue", (0, 0, "FAIL"))[2], "PASS", completed.stdout
        )
        self.assertEqual(
            rows.get("ordinary_phase", (0, 0, "FAIL"))[2], "PASS", completed.stdout
        )


if __name__ == "__main__":
    unittest.main()
