"""T-2243 Campaign XXXII: cheap admission before the expensive family.

Measured failure (2026-11-27T05:05:20Z, record
``.saipen/evidence/core-unit/0fecb67814561ab0-20261127T050520283426Z.json``):
a full family ran 1536.7 s to discover an import-time ``NameError`` in
``tools/test_conformance_projection.py``. unittest's discovery had ALREADY
imported every module and reported the loader error at the start of the run;
the family then executed 9257 tests around it.

The contract here is narrower than "never fail":

* a module that fails to import is one ``unittest.loader._FailedTest`` identity;
* an identity present in ``tools/core_unit_baseline.json`` is inherited debt and
  the family runs (the baseline is the explicit evidence, not a guess);
* an identity outside the baseline refuses the family BEFORE any test executes,
  with its own ``ADMISSION_FAILED`` verdict -- never PASS, never a product red,
  never reusable, never triaged as a regression;
* without a readable baseline there is no admission claim at all: inventing an
  empty baseline would refuse every inherited loader on every project.

The sharded family reuses the discovery each shard already performs, so the
check itself is free data. The whole (single-process) family has no such reuse
point and pays exactly one bounded discovery probe instead of a full execution.
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import core_unit  # noqa: E402
from saipen_engine.test_runner import TestFamily  # noqa: E402

DECLARED_SHAPE = (
    sys.executable, "-B", "-m", "unittest", "discover", "-s", "tools", "-p", "test_*.py", "-v",
)

BROKEN_MODULE = "import no_such_module_anywhere  # noqa: F401\n"

#: The exact module shape that failed the 2026-11-27T05:05Z installed-route run:
#: ``def _records(log: Path) -> list[str]`` with no ``Path`` import. CPython 3.11
#: evaluates the annotation at class-definition time and raises NameError;
#: CPython 3.14 (PEP 649) defers it, so the SAME bytes import cleanly. That is
#: why the 3.14 PASS could not prove the 3.11 verification -- and why the cheap
#: admission is run per interpreter before an expensive family.
HISTORICAL_MODULE = """\
import unittest


class LiveProjectionTests(unittest.TestCase):
    @staticmethod
    def _records(log: Path) -> list[str]:
        return []

    def test_whatever(self):
        pass
"""

SYNTAX_MODULE = """\
import unittest


class Broken(unittest.TestCase):
    def test_never_defined(self)
        pass
"""

GOOD_MODULE = """\
import unittest
from pathlib import Path


class Good(unittest.TestCase):
    def test_runs(self):
        Path({marker!r}).write_text("ran", encoding="utf-8")
"""

FINE_MODULE = """\
import unittest


class Fine(unittest.TestCase):
    def test_passes(self):
        pass
"""


class AdmissionTests(unittest.TestCase):
    def setUp(self) -> None:
        base = Path(tempfile.mkdtemp(prefix="saipen-t2243-admission-"))
        self.addCleanup(lambda: shutil.rmtree(base, ignore_errors=True))
        self.project = base / "project"
        self.tools = self.project / "tools"
        self.tools.mkdir(parents=True)
        self.marker = base / "executed.marker"
        self.write("test_good.py", GOOD_MODULE.format(marker=str(self.marker)))
        self.write("test_fine.py", FINE_MODULE)
        family = TestFamily(core_unit.FAMILY_NAME, DECLARED_SHAPE, 120, environment_tools=())
        patcher = mock.patch.object(core_unit, "family", return_value=family)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, name: str, body: str) -> None:
        (self.tools / name).write_text(body, encoding="utf-8")

    def baseline(self, red) -> None:
        (self.tools / "core_unit_baseline.json").write_text(
            json.dumps(
                {
                    "schema": core_unit.SCHEMA_VERSION,
                    "family": core_unit.FAMILY_NAME,
                    "red": list(red),
                }
            ),
            encoding="utf-8",
        )

    def test_a_new_import_failure_is_refused_before_any_test_runs(self):
        self.write("test_broken.py", BROKEN_MODULE)
        self.baseline([])
        run = core_unit.run_family(self.project, jobs=2)
        self.assertEqual(run["status"], core_unit.VERDICT_ADMISSION_FAILED)
        self.assertEqual(run["admission"]["ok"], False, run["admission"])
        self.assertEqual(
            run["admission"]["new_loader_errors"],
            ["unittest.loader._FailedTest.test_broken"],
        )
        self.assertEqual(run["admission"]["discovery_reused"], True)
        # unittest never wrote a summary: no test executed.
        self.assertIsNone(run["ran"])
        self.assertFalse(self.marker.exists(), "a test executed despite admission")
        verdict = core_unit.judge(run, [])
        self.assertEqual(verdict["verdict"], core_unit.VERDICT_ADMISSION_FAILED)
        self.assertEqual(verdict["new_red"], [])

    def test_a_syntax_error_is_the_same_cheap_refusal(self):
        self.write("test_syntax.py", SYNTAX_MODULE)
        self.baseline([])
        run = core_unit.run_family(self.project, jobs=2)
        self.assertEqual(
            run["admission"]["new_loader_errors"],
            ["unittest.loader._FailedTest.test_syntax"],
        )
        self.assertIsNone(run["ran"])
        self.assertFalse(self.marker.exists())

    def test_an_inherited_loader_failure_is_admitted_and_the_family_runs(self):
        self.write("test_broken.py", BROKEN_MODULE)
        loader_id = "unittest.loader._FailedTest.test_broken"
        self.baseline([loader_id])
        run = core_unit.run_family(self.project, jobs=2)
        self.assertEqual(run["admission"]["ok"], True, run["admission"])
        self.assertEqual(run["admission"]["loader_errors"], [loader_id])
        self.assertEqual(run["ran"], 3)
        self.assertEqual(run["red"], [loader_id])
        self.assertTrue(self.marker.exists(), "the inherited-loader run did not execute")
        verdict = core_unit.judge(run, [loader_id])
        self.assertEqual(verdict["verdict"], "PASS", verdict)

    def test_without_a_baseline_there_is_no_admission_claim(self):
        self.write("test_broken.py", BROKEN_MODULE)
        run = core_unit.run_family(self.project, jobs=2)
        self.assertIsNone(run.get("admission"))
        self.assertIsNotNone(run["ran"])
        self.assertTrue(self.marker.exists())
        self.assertEqual(
            core_unit.judge(run, [])["new_red"],
            ["unittest.loader._FailedTest.test_broken"],
        )

    def test_the_whole_run_probes_before_executing(self):
        self.write("test_broken.py", BROKEN_MODULE)
        self.baseline([])
        run = core_unit.run_family(self.project, jobs=1)
        self.assertEqual(run["status"], core_unit.VERDICT_ADMISSION_FAILED)
        self.assertEqual(
            run["admission"]["new_loader_errors"],
            ["unittest.loader._FailedTest.test_broken"],
        )
        self.assertIsNone(run["ran"])
        self.assertFalse(self.marker.exists(), "the whole run executed despite admission")

    def test_pep_649_defers_the_historical_nameerror_only_on_314(self):
        """The measured 3.11-only import failure, as a live interpreter oracle.

        The same bytes that made the 05:05 installed-route run fail imported
        cleanly on the 3.14 project route: function annotations are evaluated
        eagerly before PEP 649. A full family on one interpreter therefore
        cannot stand in for the other, which is the reason admission runs the
        real discovery under each supported interpreter before the family.
        """
        self.write("test_historical.py", HISTORICAL_MODULE)
        self.baseline([])
        run = core_unit.run_family(self.project, jobs=2)
        loader_id = "unittest.loader._FailedTest.test_historical"
        if sys.version_info >= (3, 14):
            self.assertEqual(run["admission"]["ok"], True, run["admission"])
            self.assertEqual(run["ran"], 3)
            self.assertTrue(self.marker.exists())
        else:
            self.assertEqual(run["admission"]["new_loader_errors"], [loader_id])
            self.assertIsNone(run["ran"])
            self.assertFalse(self.marker.exists())

    def test_an_admission_failure_is_never_a_reusable_pass(self):
        self.write("test_broken.py", BROKEN_MODULE)
        self.baseline([])
        run = core_unit.run_family(self.project, jobs=2)
        fingerprint = run["fingerprint"]
        identity = run["verification_identity"]
        written = core_unit.write_record(self.project, run, fingerprint)
        record = written["record"]
        self.assertEqual(record["verdict"], core_unit.VERDICT_ADMISSION_FAILED)
        self.assertEqual(
            record["admission"]["new_loader_errors"],
            run["admission"]["new_loader_errors"],
        )
        self.assertIsNone(
            core_unit.reusable_record(self.project, fingerprint, verification_identity=identity)
        )
        self.assertIsNone(core_unit._current_tree_family_record(self.project))
        report = core_unit.preflight(
            self.project, fingerprint, verification_identity=identity
        )
        self.assertEqual(report["decision"], core_unit.DECISION_ADMISSION_FAILED)


if __name__ == "__main__":
    unittest.main()
