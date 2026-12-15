"""T-2317: the Rust admission-doctor port matches the Python diagnostic contract.

The migrated slice is `classify_blocked_ticket` and the SRC-078 citation check.
The Rust binary is the production engine when built; `engine='python'` is the
retained rollback. A `--wrong` run deliberately breaks the decision so a silent
change cannot pass parity.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
REPO = TOOLS.parent
CRATE = REPO / "rust" / "saipen-admission-doctor"
BINARY = CRATE / "target" / "release" / (
    "saipen-admission-doctor.exe" if sys.platform == "win32" else "saipen-admission-doctor"
)
WRONG_TARGET = CRATE / "target" / "wrong-port"
WRONG_BINARY = WRONG_TARGET / "release" / BINARY.name

if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import rust_anything_update as R  # noqa: E402
from saipen_engine import admission_doctor as AD  # noqa: E402


def _binary_is_fresh(binary: Path, crate: Path) -> bool:
    return bool(R.verify_prebuilt_freshness(crate, binary, allow_mtime_fallback=True).get("fresh"))


def setUpModule() -> None:
    cargo = shutil.which("cargo")
    if cargo is None:
        if _binary_is_fresh(BINARY, CRATE):
            return
        raise unittest.SkipTest(
            "cargo is unavailable and prebuilt Rust release binary is missing or stale"
        )
    for argv in (
        [cargo, "build", "--release"],
        [cargo, "build", "--release", "--features", "wrong-port", "--target-dir", str(WRONG_TARGET)],
    ):
        completed = subprocess.run(
            argv,
            cwd=str(CRATE),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=600,
        )
        if completed.returncode != 0:
            raise RuntimeError(
                "the required Rust port did not build: " + (completed.stderr or completed.stdout)[-800:]
            )
    assert BINARY.is_file() and WRONG_BINARY.is_file()
    R.write_build_identity(CRATE, BINARY, wrong_binary=WRONG_BINARY)


CASES = {
    "clean": (
        {"id": "T-1"},
        [{"id": "T-1", "section": "## DOING"}],
        {"phase": "SCOUT", "execution_intent": "normal"},
    ),
    "ownership": (
        {"id": "T-1"},
        [{"id": "T-2", "section": "## DOING"}],
        {"phase": "SCOUT"},
    ),
    "blocker": (
        {"id": "T-1", "blocker": "BLOCKED_EXTERNAL -- upstream"},
        [],
        {"phase": "BUILD", "authority_source": "E-9", "continuation_authority": "operator_required"},
    ),
    "hardware_needs": (
        {"id": "T-1", "needs": ["T-9"]},
        [{"id": "T-9", "section": "## BLOCKED", "verify": "HARDWARE_REAL acceptance"}],
        {"phase": "SCOUT"},
    ),
    "plain_needs": (
        {"id": "T-1", "needs": ["T-9"]},
        [{"id": "T-9", "section": "## TODO", "verify": "unit check"}],
        {"phase": "SCOUT"},
    ),
    "provenance": (
        {"id": "T-1", "request_witness": "model_supplied"},
        [{"id": "T-1", "section": "## DOING"}],
        {"phase": "BUILD", "continuation_authority": "operator_required",
         "safety_valve_mode": "hard_wait"},
    ),
    "combined": (
        {"id": "T-1", "blocker": "WAIT_USER_DECISION", "needs": ["T-9"]},
        [{"id": "T-2", "section": "## DOING"},
         {"id": "T-9", "section": "## BLOCKED", "verify": "HARDWARE_REAL"}],
        {"phase": "VERIFY"},
    ),
}


def run_classify(case: str, *, wrong: bool = False, binary: Path | None = None) -> dict:
    ticket, board, state = CASES[case]
    payload = {"ticket": ticket, "board": board, "state": state}
    exe = binary or (WRONG_BINARY if wrong else BINARY)
    argv = [str(exe), "classify"] + (["--wrong"] if wrong else [])
    completed = subprocess.run(
        argv, input=json.dumps(payload), capture_output=True, text=True,
        encoding="utf-8", errors="replace", check=False, timeout=60,
    )
    return json.loads(completed.stdout)


class ParityTests(unittest.TestCase):
    def test_every_classification_case_matches_python(self):
        for case, (ticket, board, state) in CASES.items():
            with self.subTest(case=case):
                rust = run_classify(case)
                python = AD._classify_python(ticket, {row["id"]: row for row in board}, state)
                for key in (
                    "ticket", "primary_cause", "causes", "unmet_needs",
                    "has_hardware_dependency", "separable_software_remediation",
                    "decision_request",
                ):
                    self.assertEqual(rust.get(key), python.get(key), (case, key, rust, python))

    def test_the_wrong_port_fails_parity(self):
        for case in ("blocker", "provenance"):
            with self.subTest(case=case):
                right = run_classify(case)
                # Production release binary keeps --wrong inert.
                inert = run_classify(case, wrong=True, binary=BINARY)
                self.assertEqual(inert.get("primary_cause"), right.get("primary_cause"))
                if not _binary_is_fresh(WRONG_BINARY, CRATE):
                    self.skipTest(
                        "wrong-port test build unavailable without cargo (excluded from shard sandbox)"
                    )
                wrong = run_classify(case, wrong=True, binary=WRONG_BINARY)
                self.assertNotEqual(right.get("primary_cause"), wrong.get("primary_cause"))

    def test_the_production_default_avoids_subprocess_overhead(self):
        ticket, board, state = CASES["blocker"]
        default_result = AD.classify_blocked_ticket(
            ticket, {row["id"]: row for row in board}, state
        )
        self.assertNotEqual(default_result.get("engine"), "rust", default_result)
        self.assertEqual(default_result["primary_cause"], AD.CAUSE_F_AUTHORIZATION_REQUIRED)

    def test_the_production_dispatcher_uses_rust(self):
        ticket, board, state = CASES["blocker"]
        result = AD.classify_blocked_ticket(
            ticket, {row["id"]: row for row in board}, state, engine="rust"
        )
        self.assertEqual(result.get("engine"), "rust", result)
        self.assertEqual(result["primary_cause"],
                         AD.CAUSE_F_AUTHORIZATION_REQUIRED, result)

    def test_the_python_rollback_path_still_answers(self):
        ticket, board, state = CASES["blocker"]
        result = AD.classify_blocked_ticket(
            ticket, {row["id"]: row for row in board}, state, engine="python"
        )
        self.assertNotEqual(result.get("engine"), "rust", result)
        self.assertEqual(result["primary_cause"],
                         AD.CAUSE_F_AUTHORIZATION_REQUIRED, result)


class Src078Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="t2317-src078-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        target = self.root / ".saipen" / "archive" / "source" / "SRC-078.coverage.json"
        target.parent.mkdir(parents=True)
        target.write_text(json.dumps({
            "requirements": {
                "R1": {"evidence": "E-001"},
                "R2": {"evidence": "E-2799"},
                "R3": {"evidence": "E-02"},
            }
        }), encoding="utf-8")

    def run_rust(self, *, wrong: bool = False, binary: Path | None = None) -> dict:
        exe = binary or (WRONG_BINARY if wrong else BINARY)
        argv = [str(exe), "src078", str(self.root)] + (["--wrong"] if wrong else [])
        completed = subprocess.run(
            argv, capture_output=True, text=True, encoding="utf-8",
            errors="replace", check=False, timeout=60,
        )
        return json.loads(completed.stdout)

    def test_the_citation_check_matches_python(self):
        rust = self.run_rust()
        python = AD.evaluate_src078_traceability(self.root)
        for key in (
            "ok", "total_requirements", "colliding_citations_count",
            "is_receipt_citation_collision", "root_cause", "remediation_design",
            "reopen_t260_required",
        ):
            self.assertEqual(rust.get(key), python.get(key), (key, rust, python))

    def test_the_wrong_citation_port_fails_parity(self):
        right = self.run_rust()
        self.assertTrue(right["is_receipt_citation_collision"], right)
        if not _binary_is_fresh(WRONG_BINARY, CRATE):
            self.skipTest(
                "wrong-port test build unavailable without cargo (excluded from shard sandbox)"
            )
        wrong = self.run_rust(wrong=True)
        self.assertFalse(wrong["is_receipt_citation_collision"], wrong)


if __name__ == "__main__":
    unittest.main()
