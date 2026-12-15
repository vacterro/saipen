"""SAIHANDOFF VIII §2 (P0-01) red controls for parallel-batch safety,
unknown write-scope exclusivity, worker-identity ownership, and atomic
claim/admission enforcement.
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
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import context as C  # noqa: E402
from saipen_engine import inflight  # noqa: E402
from saipen_engine import operations as O  # noqa: E402
from test_hermetic_env import hermetic_env, isolate_host_session  # noqa: E402


def setUpModule() -> None:
    isolate_host_session()


def _init_project(base: Path) -> Path:
    root = base / "proj"
    root.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(TOOLS / "saipen.py"),
            "--project-root",
            str(root),
            "init",
            "--json",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=hermetic_env(),
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return root


def _write_board(root: Path, text: str) -> None:
    (root / ".saipen" / "BOARD.md").write_text(text, encoding="utf-8")


class ParallelBatchAndScopeAdmissionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sai8-p001-")
        self.addCleanup(self._tmp.cleanup)
        self.root = _init_project(Path(self._tmp.name))

    def test_01_unknown_first_scoped_second_never_shares_parallel_batch(self) -> None:
        """Audit VIII repro: T-1 scope=[] followed by T-2 scope=['src/a.py'] must NOT
        admit both into safe_parallel_batch."""
        _write_board(
            self.root,
            "## DOING\n"
            "## TODO\n"
            "- [ ] T-1 [P1] Unscoped work | verify: unit passes\n"
            "- [ ] T-2 [P1] Scoped work | verify: unit passes | scope: src/a.py\n"
            "## DONE\n"
            "## BLOCKED\n",
        )
        doc = C.context_mission(self.root)
        self.assertTrue(doc["ok"], doc)
        self.assertEqual(doc["work_queue"]["safe_parallel_batch"], ["T-1"])
        # Mission card exposes canonical scope_conflicts aligned with write_ownership.
        card = doc["mission_card"]
        self.assertIsNotNone(card)
        self.assertIn("scope_conflicts", card)
        self.assertEqual(card["scope_conflicts"], card["write_ownership"])
        self.assertTrue(card["scope_conflicts"]["unknown_scope"])

    def test_02_scoped_first_unknown_second_excludes_unknown_but_keeps_disjoint_scoped(
        self,
    ) -> None:
        _write_board(
            self.root,
            "## DOING\n"
            "## TODO\n"
            "- [ ] T-1 [P1] Scoped alpha | verify: ok | scope: src/a.py\n"
            "- [ ] T-2 [P1] Unscoped work | verify: ok\n"
            "- [ ] T-3 [P1] Scoped beta | verify: ok | scope: src/b.py\n"
            "## DONE\n"
            "## BLOCKED\n",
        )
        doc = C.context_mission(self.root)
        self.assertTrue(doc["ok"], doc)
        self.assertEqual(doc["work_queue"]["safe_parallel_batch"], ["T-1", "T-3"])

    def test_03_unknown_active_worker_blocks_new_scoped_worker_and_stays_projected(
        self,
    ) -> None:
        """Active DOING ticket with unknown scope must NOT disappear from active ownership."""
        _write_board(
            self.root,
            "## DOING\n"
            "- [ ] T-0 [P1] Active unscoped | verify: ok | owner: worker-0 | claim_time: 2026-12-13T20:00:00Z\n"
            "## TODO\n"
            "- [ ] T-1 [P1] Scoped alpha | verify: ok | scope: src/a.py\n"
            "## DONE\n"
            "## BLOCKED\n",
        )
        doc = C.context_mission(self.root, ticket_id="T-1")
        self.assertTrue(doc["ok"], doc)
        self.assertEqual(doc["work_queue"]["safe_parallel_batch"], [])
        runnable = {item["id"]: item for item in doc["work_queue"]["runnable"]}
        self.assertFalse(runnable["T-1"]["safe_parallel_with_active"])
        card = doc["mission_card"]
        self.assertFalse(card["scope_conflicts"]["exclusive"])
        self.assertFalse(card["write_ownership"]["exclusive"])

        # Same check via explicit active_scopes={"worker-0": []}
        direct = C.detect_scope_conflicts("T-1", ["src/a.py"], {"worker-0": []})
        self.assertFalse(direct["exclusive"], direct)
        self.assertGreaterEqual(direct["conflict_count"], 1)

    def test_04_multiple_unknown_tickets_only_admit_one_exclusive_ticket(self) -> None:
        _write_board(
            self.root,
            "## DOING\n"
            "## TODO\n"
            "- [ ] T-1 [P1] Unscoped one | verify: ok\n"
            "- [ ] T-2 [P1] Unscoped two | verify: ok\n"
            "- [ ] T-3 [P1] Unscoped three | verify: ok\n"
            "## DONE\n"
            "## BLOCKED\n",
        )
        doc = C.context_mission(self.root)
        self.assertEqual(doc["work_queue"]["safe_parallel_batch"], ["T-1"])

    def test_05_same_ticket_distinct_worker_owners_controlled_by_worker_identity(
        self,
    ) -> None:
        _write_board(
            self.root,
            "## DOING\n"
            "- [ ] T-5 [P1] Shared ticket | verify: ok | scope: src/shared.py | owner: worker-a | claim_time: 2026-12-13T20:00:00Z\n"
            "## TODO\n"
            "- [ ] T-6 [P1] Overlapping todo | verify: ok | scope: src/shared.py\n"
            "## DONE\n"
            "## BLOCKED\n",
        )
        # Different worker requesting T-5 -> conflict with worker-a
        doc_other = C.context_mission(self.root, ticket_id="T-5", owner_id="worker-b")
        self.assertFalse(doc_other["mission_card"]["scope_conflicts"]["exclusive"])

        # Same worker requesting T-5 -> exclusive (self)
        doc_same = C.context_mission(self.root, ticket_id="T-5", owner_id="worker-a")
        self.assertTrue(doc_same["mission_card"]["scope_conflicts"]["exclusive"])
        # Even when owner_id=worker-a is passed, runnable TODO T-6 is a separate parallel
        # worker and must NOT contradict safe_parallel_batch!
        runnable = {item["id"]: item for item in doc_same["work_queue"]["runnable"]}
        self.assertFalse(runnable["T-6"]["safe_parallel_with_active"])
        self.assertEqual(doc_same["work_queue"]["safe_parallel_batch"], [])

    def test_06_ancestor_descendant_and_case_and_non_canonical_paths(self) -> None:
        # Ancestor / descendant
        _write_board(
            self.root,
            "## DOING\n"
            "## TODO\n"
            "- [ ] T-1 [P1] Parent dir | verify: ok | scope: src/pkg\n"
            "- [ ] T-2 [P1] Child file | verify: ok | scope: src/pkg/mod.py\n"
            "- [ ] T-3 [P1] Sibling file | verify: ok | scope: src/other.py\n"
            "## DONE\n"
            "## BLOCKED\n",
        )
        doc_ad = C.context_mission(self.root)
        self.assertEqual(doc_ad["work_queue"]["safe_parallel_batch"], ["T-1", "T-3"])

        # Windows case aliases
        _write_board(
            self.root,
            "## DOING\n"
            "## TODO\n"
            "- [ ] T-1 [P1] Upper | verify: ok | scope: Src/Alpha.py\n"
            "- [ ] T-2 [P1] Lower | verify: ok | scope: src/alpha.py\n"
            "## DONE\n"
            "## BLOCKED\n",
        )
        doc_case = C.context_mission(self.root)
        expected_case = ["T-1"] if os.name == "nt" else ["T-1", "T-2"]
        self.assertEqual(doc_case["work_queue"]["safe_parallel_batch"], expected_case)

        # Non-canonical & ambiguous paths handled conservatively
        _write_board(
            self.root,
            "## DOING\n"
            "## TODO\n"
            "- [ ] T-1 [P1] Escape | verify: ok | scope: ../outside.py\n"
            "- [ ] T-2 [P1] Glob | verify: ok | scope: src/*.py\n"
            "- [ ] T-3 [P1] Absolute | verify: ok | scope: /etc/passwd\n"
            "- [ ] T-4 [P1] Traversal alias | verify: ok | scope: src/sub/../a.py\n"
            "- [ ] T-5 [P1] Direct alias | verify: ok | scope: src/a.py\n"
            "- [ ] T-6 [P1] Clean disjoint | verify: ok | scope: src/b.py\n"
            "## DONE\n"
            "## BLOCKED\n",
        )
        doc_nc = C.context_mission(self.root)
        self.assertEqual(doc_nc["work_queue"]["safe_parallel_batch"], ["T-4", "T-6"])
        runnable = {item["id"]: item for item in doc_nc["work_queue"]["runnable"]}
        self.assertFalse(runnable["T-1"]["safe_parallel_with_active"])
        self.assertFalse(runnable["T-2"]["safe_parallel_with_active"])
        self.assertFalse(runnable["T-3"]["safe_parallel_with_active"])

        # Invalid active_scopes value type fails closed
        bad_active = C.detect_scope_conflicts("T-6", ["src/b.py"], {"worker-x": "src/b.py"})  # type: ignore[dict-item]
        self.assertFalse(bad_active["exclusive"], bad_active)

    def test_07_conflict_free_disjoint_scopes_remain_parallelizable(self) -> None:
        _write_board(
            self.root,
            "## DOING\n"
            "## TODO\n"
            "- [ ] T-1 [P1] A | verify: ok | scope: src/a.py\n"
            "- [ ] T-2 [P1] B | verify: ok | scope: src/b.py\n"
            "- [ ] T-3 [P1] C | verify: ok | scope: docs/c.md\n"
            "- [ ] T-4 [P1] D | verify: ok | scope: tests/d.py\n"
            "## DONE\n"
            "## BLOCKED\n",
        )
        doc = C.context_mission(self.root)
        self.assertEqual(doc["work_queue"]["safe_parallel_batch"], ["T-1", "T-2", "T-3", "T-4"])

    def test_08_tree_freeze_blocks_parallel_batch_and_agrees_with_mission_card(self) -> None:
        _write_board(
            self.root,
            "## DOING\n"
            "## TODO\n"
            "- [ ] T-1 [P1] A | verify: ok | scope: src/a.py\n"
            "- [ ] T-2 [P1] B | verify: ok | scope: src/b.py\n"
            "## DONE\n"
            "## BLOCKED\n",
        )
        with inflight.holding(self.root, "T-0", "core_unit evidence"):
            doc = C.context_mission(self.root, ticket_id="T-1")
            self.assertTrue(doc["work_queue"]["tree_frozen"])
            self.assertEqual(doc["work_queue"]["safe_parallel_batch"], [])
            for item in doc["work_queue"]["runnable"]:
                self.assertFalse(item["safe_parallel_with_active"])
            self.assertFalse(doc["mission_card"]["scope_conflicts"]["exclusive"])
            self.assertTrue(doc["mission_card"]["scope_conflicts"]["tree_frozen"])

    def test_09_read_only_concurrency_requires_proven_contract_not_empty_scope(self) -> None:
        # Empty scope without read_only=True is NOT read-only; conflicts with active worker.
        unscoped_write = C.detect_scope_conflicts("T-2", [], {"worker-1": ["src/a.py"]})
        self.assertFalse(unscoped_write["exclusive"])
        self.assertFalse(unscoped_write["read_only"])

        # Contradictory read_only=True with write paths fails closed.
        contradictory = C.detect_scope_conflicts(
            "T-2", ["src/a.py"], {}, read_only=True
        )
        self.assertFalse(contradictory["exclusive"])

        # Explicitly proven read_only=True with empty write_paths does not claim write scope.
        proven_ro = C.detect_scope_conflicts(
            "T-RO", [], {"worker-1": ["src/a.py"]}, read_only=True
        )
        self.assertTrue(proven_ro["exclusive"])
        self.assertTrue(proven_ro["read_only"])

    def test_10_stale_mission_snapshot_cannot_bypass_atomic_claim_admission(self) -> None:
        """Mission-card recommendations are advisory; concurrent claim wins atomically."""
        for desc in ("Build alpha", "Build beta"):
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(TOOLS / "saipen.py"),
                    "--project-root",
                    str(self.root),
                    "ticket",
                    "add",
                    "P1",
                    desc,
                    "--verify",
                    "unit test passes",
                    "--json",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=hermetic_env(),
                timeout=120,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        scopes_dir = self.root / ".saipen" / "scopes"
        scopes_dir.mkdir(parents=True, exist_ok=True)
        (scopes_dir / "T-1.json").write_text(json.dumps({"paths": ["src/a.py"]}), encoding="utf-8")
        (scopes_dir / "T-2.json").write_text(json.dumps({"paths": ["src/b.py"]}), encoding="utf-8")

        stale_mission = C.context_mission(self.root)
        batch = stale_mission["work_queue"]["safe_parallel_batch"]
        self.assertEqual(set(batch), {"T-1", "T-2"})
        first_id, second_id = batch[0], batch[1]

        # Worker B claims the top ticket atomically first.
        res_b = O.apply_claim(self.root, first_id, "worker-b")
        self.assertTrue(res_b.ok, res_b)

        # Worker A acts on the stale mission snapshot and tries to claim first_id -> REFUSED!
        res_a_first = O.apply_claim(self.root, first_id, "worker-a")
        self.assertFalse(res_a_first.ok, res_a_first)
        self.assertEqual(res_a_first.code, "TICKET_NOT_WORKABLE")

        # Worker A tries to claim second_id while first_id is DOING -> atomically refused (ALREADY_CLAIMED)!
        res_a_second = O.apply_claim(self.root, second_id, "worker-a", explicit=True)
        self.assertFalse(res_a_second.ok, res_a_second)
        self.assertEqual(res_a_second.code, "ALREADY_CLAIMED")

    def test_11_cli_active_scopes_json_unknown_scope_blocks_parallel_batch(self) -> None:
        _write_board(
            self.root,
            "## DOING\n"
            "## TODO\n"
            "- [ ] T-1 [P1] A | verify: ok | scope: src/a.py\n"
            "- [ ] T-2 [P1] B | verify: ok | scope: src/b.py\n"
            "## DONE\n"
            "## BLOCKED\n",
        )
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(TOOLS / "saipen.py"),
                "--project-root",
                str(self.root),
                "context",
                "mission",
                "--active-scopes-json",
                json.dumps({"worker-0": []}),
                "--json",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=hermetic_env(),
            timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["work_queue"]["safe_parallel_batch"], [])
        self.assertFalse(doc["mission_card"]["scope_conflicts"]["exclusive"])
        for item in doc["work_queue"]["runnable"]:
            self.assertFalse(item["safe_parallel_with_active"])


if __name__ == "__main__":
    unittest.main()
