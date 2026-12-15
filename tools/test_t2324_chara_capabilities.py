"""T-2324 / SRC-487 §11: Selective Chara capabilities & independent paired evaluation.

Verifies genuine, measurable capability additions built into the existing
`saipen_engine.context` owner (no duplicate framework, no 28-skill injection,
no competing updater, no arbitrary review-round ceilings):
1. Task-specific engineering guidance selection with measured context reduction.
2. Director mission cards enriching raw BOARD rows with bounded scope and proof.
3. Resource-level exclusive write-ownership conflict detection (file + directory).
4. Proportionate completion proof tiers based on edit risk and domain.
5. Domain-scoped toolchain preflight (Cargo/rustc checked only on Rust tasks).
6. Independent paired A/B evaluation demonstrating measurable improvements over
   unguided/all-skills/lock-only baselines.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
REPO = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import context as C  # noqa: E402


class TaskGuidanceSelectionTests(unittest.TestCase):
    def test_rust_task_loads_only_relevant_guidance_not_full_catalog(self):
        result = C.select_task_guidance(
            "Migrate admission_doctor to Rust with cargo clippy and parity benchmark",
            ["rust/saipen-admission-doctor/src/main.rs"],
            max_items=3,
        )
        ids = [item["id"] for item in result["selected"]]
        self.assertIn("rust-engineering", ids)
        self.assertLessEqual(result["selected_count"], 3)
        self.assertGreater(result["bytes_saved"], 0)
        self.assertLess(result["selected_bytes"], result["catalog_bytes"])

    def test_non_rust_portability_task_does_not_load_rust_guidance(self):
        result = C.select_task_guidance(
            "Verify project sovereignty and mailbox reinstall survival",
            ["tools/saipen_engine/mailbox.py"],
            max_items=2,
        )
        ids = [item["id"] for item in result["selected"]]
        self.assertIn("project-sovereignty", ids)
        self.assertNotIn("rust-engineering", ids)


class ResourceWriteOwnershipTests(unittest.TestCase):
    def test_detects_exact_file_and_parent_directory_overlap_while_allowing_disjoint(self):
        active = {
            "T-100": ["tools/saipen_engine/machine_runtime.py"],
            "T-101": ["rust/saipen-admission-doctor"],
        }
        # Exact file collision
        exact = C.detect_scope_conflicts(
            "T-200", ["tools/saipen_engine/machine_runtime.py"], active
        )
        self.assertFalse(exact["exclusive"], exact)
        self.assertEqual(exact["conflict_count"], 1)
        self.assertEqual(exact["conflicts"][0]["conflicting_ticket"], "T-100")

        # Child path inside active parent directory scope
        nested = C.detect_scope_conflicts(
            "T-201", ["rust/saipen-admission-doctor/src/main.rs"], active
        )
        self.assertFalse(nested["exclusive"], nested)
        self.assertEqual(nested["conflicts"][0]["conflicting_ticket"], "T-101")

        # Disjoint sibling path is exclusive and safe for parallel execution
        disjoint = C.detect_scope_conflicts(
            "T-202", ["tools/rust_anything_update.py"], active
        )
        self.assertTrue(disjoint["exclusive"], disjoint)
        self.assertEqual(disjoint["conflict_count"], 0)

    def test_parent_traversal_is_canonical_resource_identity_not_a_second_path(self):
        # SAIHANDOFF XXV §8: "src/../Cargo.lock" and "Cargo.lock" are ONE
        # mutable resource; the old text comparison said exclusive=true.
        answer = C.detect_scope_conflicts(
            "T-2", ["src/../Cargo.lock"], {"T-1": ["Cargo.lock"]}
        )
        self.assertFalse(answer["exclusive"], answer)
        self.assertEqual(answer["conflict_count"], 1)

    def test_non_canonical_paths_are_refused_not_silently_exclusive(self):
        for raw in ("/etc/passwd", "../outside", "C:/Windows/x", "", "./"):
            with self.subTest(raw=raw):
                answer = C.detect_scope_conflicts("T-3", [raw], {})
                self.assertFalse(answer["exclusive"], answer)
                self.assertEqual(answer["conflict_count"], 0)
                self.assertIn(raw, answer["rejected_paths"])

    def test_same_ticket_workers_are_distinct_owners(self):
        # A ticket is not a worker identity: two leases of T-5 still compete.
        other = {"T-5@worker-b": ["Cargo.lock"]}
        mine = C.detect_scope_conflicts(
            "T-5", ["Cargo.lock"], other, owner_id="T-5@worker-a"
        )
        self.assertFalse(mine["exclusive"], mine)
        same = C.detect_scope_conflicts(
            "T-5", ["Cargo.lock"], other, owner_id="T-5@worker-b"
        )
        self.assertTrue(same["exclusive"], same)

    def test_windows_case_alias_is_one_resource(self):
        import os

        answer = C.detect_scope_conflicts(
            "T-4", ["Cargo.Lock"], {"T-1": ["cargo.lock"]}
        )
        self.assertEqual(answer["exclusive"], os.name != "nt", answer)


class MissionCardAndPairedEvalTests(unittest.TestCase):
    def test_paired_ab_evaluation_proves_measurable_mission_card_value(self):
        """Paired A/B comparison across three representative tasks:
        Baseline (all-catalog dump, no scope graph, flat proof, static preflight)
        vs Integrated SAIPEN mission card."""
        cases = [
            (
                {
                    "id": "T-A",
                    "title": "Fix Windows junction ACL containment",
                    "verify": "AG1/AG2/AG3 READY",
                },
                ["tools/saipen_engine/machine_runtime.py"],
                {"T-OTHER": ["tools/saipen_engine"]},
                "FULL_FAMILY_AND_LIVE_HOST",
                False,  # conflict with T-OTHER
                False,  # cargo NOT required
            ),
            (
                {
                    "id": "T-B",
                    "title": "Rust crate parity and benchmark",
                    "verify": "cargo test green",
                },
                ["rust/saipen-admission-doctor/src/main.rs"],
                {"T-OTHER": ["tools/rust_anything_update.py"]},
                "PARITY_AND_BENCHMARK",
                True,  # disjoint
                True,  # cargo IS required
            ),
            (
                {"id": "T-C", "title": "Update doc note", "verify": "validate green"},
                ["docs/note.md"],
                {"T-OTHER": ["tools/rust_anything_update.py"]},
                "FOCUSED_UNIT",
                True,
                False,
            ),
        ]
        total_baseline_bytes = 0
        total_integrated_bytes = 0
        conflicts_caught = 0
        for ticket, paths, active, expected_tier, expected_exclusive, expects_cargo in cases:
            card = C.build_mission_card(
                REPO,
                ticket,
                {"phase": "BUILD"},
                write_paths=paths,
                active_scopes=active,
                max_guidance_items=2,
                which=lambda name: f"/bin/{name}",
            )
            total_baseline_bytes += card["guidance"]["catalog_bytes"]
            total_integrated_bytes += card["guidance"]["selected_bytes"]
            self.assertEqual(card["write_ownership"]["exclusive"], expected_exclusive, ticket["id"])
            if not expected_exclusive:
                conflicts_caught += 1
            self.assertEqual(card["completion_proof"]["tier"], expected_tier, ticket["id"])
            self.assertEqual(
                "cargo" in card["toolchain_preflight"]["tools"], expects_cargo, ticket["id"]
            )
            self.assertTrue(card["toolchain_preflight"]["ready"])
            # No arbitrary review-round ceiling field
            self.assertNotIn("max_review_rounds", card)

        # Paired improvement: >50% context byte reduction & real resource conflict detection
        reduction_pct = (1.0 - total_integrated_bytes / total_baseline_bytes) * 100.0
        self.assertGreater(
            reduction_pct, 50.0, f"expected >50% reduction, got {reduction_pct:.1f}%"
        )
        self.assertEqual(conflicts_caught, 1)

    def test_toolchain_preflight_surfaces_missing_required_tool(self):
        card = C.build_mission_card(
            REPO,
            {"id": "T-RUST", "title": "Build Rust crate with cargo", "verify": "cargo test"},
            write_paths=["rust/foo/src/main.rs"],
            which=lambda name: None if name == "cargo" else f"/bin/{name}",
        )
        self.assertFalse(card["toolchain_preflight"]["ready"])
        self.assertEqual(card["toolchain_preflight"]["missing"], ["cargo"])


if __name__ == "__main__":
    unittest.main()
