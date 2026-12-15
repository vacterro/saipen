"""T-1521: the sweep-link CLASS comes from the exact (run, IMP) finding.

The defect (T-1508): `validate.py` read the finding's bracket class with
`re.search(rf"^{_imp}\\b[^\\n]*?\\[[^\\]]*\\]\\s*\\[([A-Z_]+)\\]", report_text)`
-- anchored to the IMP number but NOT to the run, and returning the FIRST
match in the whole body. `improve.sweep_ticket_linkage` derives the same class
from the exact parsed `(run, imp)` finding, so the two consumers disagreed the
moment one IMP number appeared in two runs.

Reproduction: RUN-1/IMP-001 is a PROTOCOL_VIOLATION and RUN-2/IMP-001 is a
PROJECT_VIOLATION. A truthful CONFIRMED disposition for RUN-2/IMP-001 plus its
ticket were judged as RUN-1's class, so the validator demanded the
META-IMPROVEMENT/ WEAK-MODEL reasoning for a class that never needs it and
refused a ticket the canonical reasoning writer had accepted.

Both controls are two-sided on purpose: RUN-2 must validate, and RUN-1 must
still demand its reasoning -- a fix that simply dropped the class check would
pass the first and fail the second.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import improve  # noqa: E402
from test_fixture_support import CURRENT_STYLE_CONTRACT  # noqa: E402
from test_hermetic_env import force_rmtree  # noqa: E402

VALIDATOR = TOOLS / "validate.py"
TICKET = "T-900"
_CREATED_TMPDIRS: list[Path] = []

REPORT_HEADER = (
    "agent: probe\nrole: core\nmodel_or_runtime: test\n"
    "project: PROJ\nsaipen_version: 7.220.0\n"
    "protocol_fingerprint: deadbeef\nsource_head: abc\n"
    "source_tree_fingerprint: beef\n"
    "context_scope: tools/\ncontext_available: partial\n"
    "report_status: complete\n\n"
)

#: One IMP number in two runs, with DIFFERENT classes -- the shape that made
#: the whole-report regex pick the wrong one.
REPORT_BODY = (
    "## RUN 1\n"
    "IMP-001 [P1] [PROTOCOL_VIOLATION] [reproduced] [ticket]\n"
    "expected: a\nactual: b\nevidence: c\n"
    "## RUN 2\n"
    "IMP-001 [P1] [PROJECT_VIOLATION] [reproduced] [ticket]\n"
    "expected: d\nactual: e\nevidence: f\n"
)


def _project(sweep_ref: str) -> Path:
    """A minimal real project whose only moving part is the sweep ref."""
    root = Path(tempfile.mkdtemp(prefix="saipen-t1521-"))
    _CREATED_TMPDIRS.append(root)
    saipen = root / ".saipen"
    saipen.mkdir()
    (saipen / "LOG.md").write_text(
        "- 09.08.26 00:00 [E-900] [T-none] DEC: base\n", encoding="utf-8"
    )
    (saipen / "BOARD.md").write_text(
        "# Board\n## DOING\n"
        f"- [ ] {TICKET} [P1] swept ticket | verify: probe | "
        "source_reports: imp-t1521/seat1/saipen_improve_A.md#RUN-2/IMP-001\n"
        "## TODO\n## DONE\n## BLOCKED\n",
        encoding="utf-8",
    )
    (saipen / "STATE.md").write_text(
        '---\nphase: DONE\ntask: none\nnext_action: "saipen continue"\n'
        'blocker: ""\ntransition_from: SHIP\nsaipen_version: 7\n'
        "schema_version: 3\nlast_event: 900\nstyle_contract: "
        + CURRENT_STYLE_CONTRACT
        + '\nsaipen_home: "."\nagent: probe\nmode: full\n'
        'updated: 2026-08-09T00:00:00Z\n---\n',
        encoding="utf-8",
    )
    cycle = improve.register_cycle(
        root, "imp-t1521", "# IMPROVE CYCLE ROSTER\ncycle_status: active\n"
    )
    improve.register_seat(cycle, "seat1", "core", "saipen_improve_A.md")
    report = cycle / "seat1" / "saipen_improve_A.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(REPORT_HEADER + REPORT_BODY, encoding="utf-8")
    (cycle / "SWEEP.md").write_text(
        "# SWEEP\n"
        f"- {sweep_ref} [CONFIRMED] {TICKET} "
        "report=seat1/saipen_improve_A.md reproduced=y\n",
        encoding="utf-8",
    )
    return root


def _validate(root: Path) -> tuple[int, str]:
    done = subprocess.run(
        [sys.executable, "-B", str(VALIDATOR), "--project-root", str(root)],
        cwd=str(root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )
    return done.returncode, done.stdout + done.stderr


class SweepLinkClassIsRunScoped(unittest.TestCase):
    def tearDown(self):
        while _CREATED_TMPDIRS:
            force_rmtree(_CREATED_TMPDIRS.pop())

    def test_the_project_scope_run_validates_without_protocol_reasoning(self):
        """RUN-2/IMP-001 is a PROJECT_VIOLATION: no recurrence gate applies."""
        rc, out = _validate(_project("RUN-2/IMP-001"))
        self.assertEqual(rc, 0, out)

    def test_the_protocol_scope_run_still_demands_its_reasoning(self):
        """RUN-1/IMP-001 is a PROTOCOL_VIOLATION: the gate must still fire."""
        rc, out = _validate(_project("RUN-1/IMP-001"))
        self.assertNotEqual(rc, 0, out)
        self.assertIn("without recurrence: and weak_model:", out)

    def test_the_parsed_class_matches_the_run_that_owns_it(self):
        """The authority both consumers read: the parsed composite finding."""
        parsed = improve.parse_report(REPORT_HEADER + REPORT_BODY)
        by_run = {(f.run, f.imp): f.cls for f in parsed.findings}
        self.assertEqual(by_run[(1, "IMP-001")], "PROTOCOL_VIOLATION")
        self.assertEqual(by_run[(2, "IMP-001")], "PROJECT_VIOLATION")


if __name__ == "__main__":
    unittest.main()
