"""Impact selection must prefer explicit full escalation to omitted coverage."""

import copy
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from saipen_engine import core_unit, focused_unit, verification_impact as impact
from test_core_unit_gate import CoreUnitFixture, _run
from test_hermetic_env import isolate_host_session

PURE = "def add(value):\n    return value + 1\n"
LEAF_TEST = ("import unittest\nfrom pure import add\n"
             "class Leaf(unittest.TestCase):\n"
             "    def test_add(self):\n        self.assertEqual(add(1),2)\n")
OTHER_TEST = ("import unittest\nclass Other(unittest.TestCase):\n"
              "    def test_other(self):\n        self.assertTrue(True)\n")


def setUpModule():
    isolate_host_session()


def write(root, name, text):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def seed(root):
    write(root, "tools/pure.py", PURE)
    write(root, "tools/test_leaf.py", LEAF_TEST)
    write(root, "tools/test_other.py", OTHER_TEST)


def install_runner(root):
    """Include the real verifier pair in canonical unittest discovery."""
    for name in ("test_runner.py", "saipen_engine/__init__.py", "saipen_engine/test_runner.py"):
        target = root / "tools" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((Path(__file__).parent / name).read_bytes())


class ImpactPlans(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="t1836-impact-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        seed(self.root)

    def plan(self, *paths):
        return impact.plan(self.root, list(paths or ("tools/pure.py",)))

    def test_known_static_subset_has_source_inventory_and_reasons(self):
        plan = self.plan()
        self.assertEqual(plan["tier"], "IMPACT", plan["unknown_coverage"])
        self.assertEqual(plan["selected_tests"], ["test_leaf"])
        self.assertEqual(plan["selector_modules"], ["pure", "test_leaf"])
        self.assertEqual(plan["focused_tests"], ["test_leaf"])
        self.assertFalse(plan["executed"])
        self.assertEqual(len(plan["source_inventory_sha256"]), 64)
        self.assertIn("tools/pure.py", plan["selection_reasons"]["test_leaf"][0])

    def test_transitive_consumers_are_required_integrations(self):
        write(self.root, "tools/middle.py",
              "from pure import add\ndef twice(x): return add(add(x))\n")
        write(self.root, "tools/test_middle.py", LEAF_TEST.replace("from pure import add",
              "from middle import twice as add").replace("add(1),2", "add(1),3"))
        plan = self.plan()
        self.assertIn("test_middle", plan["selected_tests"])
        self.assertIn("test_middle", plan["integration_tests"])
        self.assertIn("middle", plan["selector_modules"])

    def test_runner_is_discovery_only_until_a_test_imports_it(self):
        install_runner(self.root)
        plan = self.plan()
        self.assertEqual(plan["tier"], "IMPACT", plan["unknown_coverage"])
        self.assertEqual(plan["discovery_only_modules"],
                         ["saipen_engine.test_runner", "test_runner"])
        self.assertEqual(plan["selected_tests"], ["test_leaf"])
        for source in ("from saipen_engine.test_runner import main",
                       "import test_runner", "from saipen_engine import test_runner",
                       "import saipen_engine as e\nx = e.test_runner"):
            with self.subTest(source=source):
                write(self.root, "tools/test_other.py", source + "\n" + OTHER_TEST)
                self.assertEqual(self.plan()["tier"], "FULL")

    def test_mutated_runner_shadow_or_package_effect_cannot_escape_analysis(self):
        for path, source in (
                ("test_runner.py", "x=open('hidden').read()"),
                ("saipen_engine/test_runner.py", "def load_tests(*args): return args[0]"),
                ("saipen_engine/__init__.py", "x=__import__('pure')"),
                ("subprocess.py", "x=__import__('pure')")):
            with self.subTest(path=path):
                install_runner(self.root)
                write(self.root, "tools/" + path, source + "\n")
                self.assertEqual(self.plan()["tier"], "FULL")

    def test_shadowed_script_guard_cannot_hide_a_consumer(self):
        for source in (
            "def call(__name__):\n    if __name__ == '__main__':\n        from pure import add\n"
            "        return add(1)\ncall('__main__')\n",
            "from alias import value as __name__\nif __name__ == '__main__':\n"
            "    from pure import add\n    add(1)\n",
        ):
            with self.subTest(source=source):
                write(self.root, "tools/alias.py", "value = '__main__'\n")
                write(self.root, "tools/test_hidden.py", source + OTHER_TEST)
                self.assertIn("test_hidden", self.plan()["selected_tests"])

    def test_same_name_package_and_file_cannot_certify_discovery(self):
        write(self.root, "tools/test_other/__init__.py", OTHER_TEST)
        self.assertEqual(self.plan()["tier"], "FULL")

    def test_cli_files_alone_do_not_make_a_full_selection_narrower(self):
        install_runner(self.root)
        (self.root / "tools/test_other.py").unlink()
        self.assertEqual(self.plan()["tier"], "FULL")

    def _run_selected(self, selected):
        return subprocess.run(
            [sys.executable, "-B", "-m", "unittest", *selected],
            cwd=self.root / "tools",
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    def _assert_executable_mutation_control(
        self,
        *,
        module_name,
        source,
        expected_tier,
        expected_unknown,
        expected_failure_token,
        broken_pure="def add(value):\n    return value + 1 if value == 1 else 99\n",
    ):
        """Executable red control: green -> mutate -> execute selected -> fail -> restore -> green."""
        write(self.root, f"tools/{module_name}.py", source)
        baseline_full = subprocess.run(
            [sys.executable, "-B", "-m", "unittest", "discover", "-s", ".", "-p", "test_*.py"],
            cwd=self.root / "tools",
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(baseline_full.returncode, 0, baseline_full.stderr)
        green_plan = self.plan()
        self.assertEqual(green_plan["tier"], expected_tier, green_plan["unknown_coverage"])
        self.assertIn(module_name, green_plan["selected_tests"])
        if expected_unknown:
            self.assertTrue(green_plan["unknown_coverage"])
        else:
            self.assertEqual(green_plan["unknown_coverage"], [])
        green_selected = self._run_selected(green_plan["selected_tests"])
        self.assertEqual(green_selected.returncode, 0, green_selected.stderr)
        try:
            write(self.root, "tools/pure.py", broken_pure)
            mutated_plan = self.plan()
            self.assertEqual(mutated_plan["tier"], expected_tier, mutated_plan["unknown_coverage"])
            self.assertIn(module_name, mutated_plan["selected_tests"])
            if expected_unknown:
                self.assertTrue(mutated_plan["unknown_coverage"])
            mutated_selected = self._run_selected(mutated_plan["selected_tests"])
            self.assertNotEqual(
                mutated_selected.returncode,
                0,
                "selected execution failed to detect the injected regression:\n"
                + mutated_selected.stderr,
            )
            self.assertIn(expected_failure_token, mutated_selected.stderr)
        finally:
            write(self.root, "tools/pure.py", PURE)
        restored_plan = self.plan()
        restored_selected = self._run_selected(restored_plan["selected_tests"])
        self.assertEqual(restored_selected.returncode, 0, restored_selected.stderr)

    def test_subprocess_consumer_escalates_full_and_detects_injected_regression(self):
        # Audit V P0 Reproduction A: a child Python process can consume pure.py
        # without any static Python import edge. Subprocess execution is an
        # unproved effect domain and must escalate FULL so selected execution
        # genuinely detects the mutation in add(2).
        source = (
            "import unittest\nimport subprocess\nimport sys\n\n"
            "class Consumer(unittest.TestCase):\n"
            "    def test_child(self):\n"
            "        subprocess.check_call([\n"
            "            sys.executable,\n"
            "            '-c',\n"
            "            'from pure import add; assert add(2) == 3',\n"
            "        ])\n"
        )
        self._assert_executable_mutation_control(
            module_name="test_process_consumer",
            source=source,
            expected_tier="FULL",
            expected_unknown=True,
            expected_failure_token="test_process_consumer",
        )

    def test_filesystem_consumer_escalates_full_and_detects_injected_regression(self):
        # Audit V P0 Reproduction B: reading pure.py through pathlib.Path
        # creates a real behavioral dependency without a Python import edge.
        # Filesystem access without proven dependency edges must escalate FULL
        # so selected execution detects the source mutation.
        source = (
            "import unittest\nfrom pathlib import Path\n\n"
            "FILE = Path(__file__).parent / 'pure.py'\n\n"
            "class Consumer(unittest.TestCase):\n"
            "    def test_source(self):\n"
            "        self.assertIn('return value + 1\\n', FILE.read_text(encoding='utf-8'))\n"
        )
        self._assert_executable_mutation_control(
            module_name="test_file_consumer",
            source=source,
            expected_tier="FULL",
            expected_unknown=True,
            expected_failure_token="test_file_consumer",
        )

    def test_pure_static_consumer_certifies_impact_and_detects_injected_regression(self):
        # Positive + executable negative control for the closed pure domain:
        # a consumer using only audited _PURE_STDLIB APIs certifies IMPACT,
        # excludes unrelated test_other, and detects the mutated add(2) branch.
        source = (
            "import json\nimport math\nimport unittest\nfrom pure import add\n\n"
            "class PureConsumer(unittest.TestCase):\n"
            "    def test_add_two(self):\n"
            "        payload = json.dumps({'v': add(2)})\n"
            "        self.assertEqual(math.floor(json.loads(payload)['v']), 3)\n"
        )
        self._assert_executable_mutation_control(
            module_name="test_pure_consumer",
            source=source,
            expected_tier="IMPACT",
            expected_unknown=False,
            expected_failure_token="test_pure_consumer",
        )
        plan = self.plan()
        self.assertNotIn("test_other", plan["selected_tests"])

    def test_unproved_stdlib_effect_domains_never_receive_closed_trust(self):
        # Audit V P0: resolving a stdlib module is NOT proving it effect-free.
        # Every reviewed effectful/non-pure stdlib domain must escalate FULL.
        cases = (
            "import subprocess\nimport unittest\nfrom pure import add\n"
            "class C(unittest.TestCase):\n    def test_x(self):\n        self.assertEqual(add(1), 2)\n",
            "import sys\nimport unittest\nfrom pure import add\n"
            "class C(unittest.TestCase):\n    def test_x(self):\n        self.assertEqual(add(1), 2)\n",
            "import shutil\nimport unittest\nfrom pure import add\n"
            "class C(unittest.TestCase):\n    def test_x(self):\n        self.assertEqual(add(1), 2)\n",
            "from pathlib import Path\nimport unittest\nfrom pure import add\n"
            "class C(unittest.TestCase):\n    def test_x(self):\n        self.assertEqual(add(1), 2)\n",
            "import tempfile\nimport unittest\nfrom pure import add\n"
            "class C(unittest.TestCase):\n    def test_x(self):\n        self.assertEqual(add(1), 2)\n",
            "import ast\nimport unittest\nfrom pure import add\n"
            "class C(unittest.TestCase):\n    def test_x(self):\n        self.assertEqual(add(1), 2)\n",
            "import contextlib\nimport unittest\nfrom pure import add\n"
            "class C(unittest.TestCase):\n    def test_x(self):\n        self.assertEqual(add(1), 2)\n",
            "import os.path\nimport unittest\nfrom pure import add\n"
            "class C(unittest.TestCase):\n    def test_x(self):\n        self.assertEqual(add(1), 2)\n",
            "import unittest\nfrom pure import add\n"
            "class C(unittest.TestCase):\n    def test_x(self):\n"
            "        here = __file__\n        self.assertEqual(add(1), 2)\n",
        )
        for source in cases:
            with self.subTest(source=source.splitlines()[0]):
                write(self.root, "tools/test_effectful.py", source)
                plan = self.plan()
                self.assertEqual(plan["tier"], "FULL")
                self.assertIn("test_effectful", plan["selected_tests"])
                self.assertTrue(plan["unknown_coverage"])

    def test_dynamic_consumer_cannot_be_omitted_from_impact(self):
        # Audit IV & V P0 executable regression witness (SRC-494:R25): a test
        # that reaches the changed module only dynamically is still a consumer.
        # The planner must escalate FULL and actual selected execution must
        # detect the injected mutation in add(2).
        source = (
            "import unittest\nimport importlib\n"
            "class Dyn(unittest.TestCase):\n"
            "    def test_dyn(self):\n"
            "        m = importlib.import_module('pure')\n"
            "        self.assertEqual(m.add(2), 3)\n"
        )
        self._assert_executable_mutation_control(
            module_name="test_dynamic",
            source=source,
            expected_tier="FULL",
            expected_unknown=True,
            expected_failure_token="test_dynamic",
        )

    def test_full_plan_reports_non_certifying_diagnostic_focused_candidates(self):
        # Section 4: when FULL escalation is required, fast diagnostic hints
        # may still name direct/transitive static consumers without weakening
        # FULL selection or claiming complete impacted-test coverage.
        write(self.root, "tools/test_effectful.py",
              "import subprocess\nimport unittest\n"
              "class E(unittest.TestCase):\n    def test_e(self): self.assertTrue(True)\n")
        plan = self.plan()
        self.assertEqual(plan["tier"], "FULL")
        self.assertEqual(plan["selected_tests"], plan["test_inventory"])
        self.assertEqual(plan["diagnostic_focused_candidates"], ["test_leaf"])
        self.assertFalse(plan["diagnostic_focused_certifies"])
        self.assertIn("never certifies", plan["diagnostic_focused_notice"])

    def test_new_unrelated_test_is_selected_when_in_change_inventory(self):
        write(self.root, "tools/test_added.py", OTHER_TEST)
        plan = self.plan("tools/pure.py", "tools/test_added.py")
        self.assertIn("test_added", plan["selected_tests"])
        self.assertIn("test_added", plan["test_inventory"])

    def test_relative_import_and_package_initializer_are_dependencies(self):
        write(self.root, "tools/pkg/__init__.py", "from .leaf import add\n")
        write(self.root, "tools/pkg/leaf.py", PURE)
        write(self.root, "tools/test_pkg.py",
              LEAF_TEST.replace("from pure import add", "from pkg import add"))
        plan = self.plan("tools/pkg/leaf.py")
        self.assertEqual(plan["tier"], "IMPACT", plan["unknown_coverage"])
        self.assertIn("test_pkg", plan["selected_tests"])
        self.assertIn("pkg.leaf", plan["selector_modules"])

    def test_standard_library_shadowing_does_not_hide_local_dependencies(self):
        write(self.root, "tools/math.py", "from pure import add\n")
        write(self.root, "tools/test_shadow.py", "import math\n")
        plan = self.plan()
        self.assertEqual(plan["tier"], "FULL")
        self.assertTrue(any("collision" in issue for issue in plan["unknown_coverage"]))

    def test_protocol_markdown_fixture_adapter_and_validator_require_full(self):
        for name in ("saipen/CORE.md", "tests/fixtures/sample.json", "extensions/adapter.py",
                     "tools/validate.py", "tools/test_fixture_shared.py"):
            with self.subTest(name=name):
                write(self.root, name, "# contract\n")
                plan = self.plan(name)
                self.assertEqual(plan["tier"], "FULL")
                self.assertEqual(plan["selected_tests"], plan["test_inventory"])
                self.assertTrue(all(plan["selection_reasons"][test]
                                    for test in plan["selected_tests"]))

    def test_shared_fixture_hooks_are_not_treated_as_a_leaf(self):
        write(self.root, "tools/support.py", "def setUpModule():\n    pass\n")
        self.assertEqual(self.plan("tools/support.py")["tier"], "FULL")

    def test_unresolved_dynamic_file_and_reflection_dependencies_escalate(self):
        for source in ("import missing_external\n", "x=__import__('pure')\n",
                       "x=open('hidden.md').read()\n", "x=getattr(object,'__dict__')\n",
                       "import unittest\nx=unittest.os.environ\n"):
            with self.subTest(source=source):
                write(self.root, "tools/test_unknown.py", source)
                plan = self.plan()
                self.assertEqual(plan["tier"], "FULL")
                self.assertTrue(plan["unknown_coverage"])

    def test_alias_escape_callback_and_builtin_shadowing_are_unknown(self):
        for source in ("import unittest\nu=unittest\nlen=u.os.open\n",
                       "def invoke(callback): return callback('hidden.py')\n",
                       "from operator import attrgetter\n",
                       "import unittest\nclass Foreign(unittest.TestCase):\n"
                       "    __module__='another_module'\n",
                       "def invoke(len): return len('hidden.py')\n"):
            with self.subTest(source=source):
                write(self.root, "tools/test_unknown.py", source)
                self.assertEqual(self.plan()["tier"], "FULL")

    def test_syntax_error_load_tests_and_no_consumer_escalate(self):
        for name, text in (("tools/broken.py", "def broken(\n"),
                           ("tools/test_loader.py", "def load_tests(*args): return args[0]\n"),
                           ("tools/uncovered.py", "VALUE = 1\n")):
            with self.subTest(name=name):
                path = write(self.root, name, text)
                self.assertEqual(self.plan(name)["tier"], "FULL")
                path.unlink()

    def test_deletion_and_unknown_nonpython_path_do_not_look_unaffected(self):
        self.assertEqual(self.plan("tools/deleted.py")["tier"], "FULL")
        write(self.root, "tools/data.txt", "data")
        self.assertEqual(self.plan("tools/data.txt")["tier"], "FULL")

    def test_stale_or_modified_plan_is_rejected(self):
        selection = self.plan()
        self.assertIsNone(impact.problem(self.root, selection))
        forged = copy.deepcopy(selection)
        forged["selected_tests"] = []
        self.assertIsNotNone(impact.problem(self.root, forged))
        write(self.root, "tools/test_new.py", OTHER_TEST)
        self.assertIsNotNone(impact.problem(self.root, selection))

    def test_no_changes_is_a_nonexecuted_static_plan_and_paths_are_confined(self):
        plan = impact.plan(self.root, [".saipen/STATE.md"])
        self.assertEqual(plan["tier"], "STATIC")
        self.assertFalse(plan["executed"])
        for bad in ("../outside.py", "/outside.py", "C:/outside.py", ""):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                impact.plan(self.root, [bad])

    def test_real_git_inventory_includes_added_tests_and_preserves_spaces(self):
        for args in (("init", "-q"), ("add", "."),
                     ("-c", "user.name=fixture", "-c", "user.email=fixture@invalid",
                      "commit", "-qm", "fixture")):
            result = subprocess.run(["git", "-C", str(self.root), *args],
                                    stdin=subprocess.DEVNULL, capture_output=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
        write(self.root, "tools/test_added.py", OTHER_TEST)
        write(self.root, "tools/has space.py", "VALUE=1\n")
        changes = impact.git_changes(self.root)
        self.assertIn("tools/test_added.py", changes)
        self.assertIn("tools/has space.py", changes)

    def test_missing_git_is_an_explicit_scope_diagnostic(self):
        with mock.patch("subprocess.run", side_effect=FileNotFoundError("git")), \
                self.assertRaisesRegex(ValueError, "explicit --changed"):
            impact.git_changes(self.root)


class ImpactExecution(CoreUnitFixture):
    def setUp(self):
        super().setUp()
        seed(self.project)
        write(self.project, "tools/verification_policy.json", json.dumps(focused_unit.POLICY))
        self.assertTrue(self.to("VERIFY").ok)

    def run_impact(self):
        selection = impact.plan(self.project, ["tools/pure.py"])
        self.assertEqual(selection["tier"], "IMPACT", selection["unknown_coverage"])
        return focused_unit.run_focused(self.project, ["test_*.py"], timeout=30,
                                        selection=selection)

    def test_real_selected_run_keeps_family_scope_and_does_not_run_unrelated_red(self):
        write(self.project, "tools/test_other.py", OTHER_TEST.replace(
            "self.assertTrue(True)", "self.fail('outside changed scope')"))
        record = self.run_impact()
        self.assertEqual(record["verdict"], "PASS", record.get("problem"))
        self.assertEqual(record["family"], "focused-unit")
        self.assertEqual(record["verification_tier"], "IMPACT")
        self.assertEqual(record["ran"], 1)
        self.assertIsNone(focused_unit.record_problem(self.project, record))
        self.assertIsNotNone(focused_unit.publication_gate(self.project))

    def test_real_runner_discovery_catches_indirect_regression(self):
        install_runner(self.project)
        write(self.project, "tools/middle.py", "from pure import add\n")
        write(self.project, "tools/test_leaf.py", LEAF_TEST.replace("from pure", "from middle"))
        write(self.project, "tools/pure.py", PURE.replace("+ 1", "+ 2"))
        record = self.run_impact()
        self.assertEqual(record["impact_selection"]["integration_tests"], ["test_leaf"])
        self.assertEqual(record["ran"], 1)
        self.assertEqual(record["verdict"], "FAIL", record.get("problem"))
        self.assertIn("test_leaf.Leaf.test_add", record["runs"][0]["red"])

    def test_unrelated_import_error_cannot_disappear_in_a_filtered_run(self):
        write(self.project, "tools/test_import.py",
              "raise RuntimeError('unexpected import error')\n")
        record = self.run_impact()
        self.assertEqual(record["verdict"], "FAIL")
        self.assertTrue(any("test_import" in name for name in record["runs"][0]["red"]))
        self.assertNotIn("origin mismatch", record["problem"])

    def test_imported_testcase_occurrences_and_fixture_order_are_preserved(self):
        support = (
            "import unittest\nfrom pure import add\nPHASE=0\nCOUNT=0\n"
            "def setUpModule():\n    global PHASE,COUNT\n    PHASE=1\n    COUNT=0\n"
            "def tearDownModule():\n    global PHASE\n"
            "    if COUNT!=2: raise AssertionError('canonical multiplicity lost')\n"
            "    PHASE=3\nclass Shared(unittest.TestCase):\n"
            "    def test_add(self):\n        global COUNT\n"
            "        self.assertEqual(PHASE,1)\n        COUNT+=1\n"
            "        self.assertEqual(add(1),2)\n"
        )
        write(self.project, "tools/support.py", support)
        write(self.project, "tools/test_alias.py", "from support import Shared\n")
        write(self.project, "tools/test_alias_two.py", "from support import Shared\n")
        write(self.project, "tools/test_leaf.py", "import support\n" + LEAF_TEST.replace(
            "self.assertEqual(add(1),2)",
            "self.assertEqual(support.PHASE,3)\n        self.assertEqual(add(1),2)"))
        record = self.run_impact()
        self.assertEqual(record["verdict"], "PASS", record.get("problem"))
        self.assertEqual(record["ran"], 3)
        self.assertIn("support", record["impact_selection"]["selector_modules"])
        manifest = record["runs"][0]["manifest"]
        self.assertEqual(sum(item[0] == "support.Shared.test_add"
                             for item in manifest["inventory"]), 2)
        tampered = copy.deepcopy(record)
        tampered["runs"][0]["manifest"]["selected_indices"] = [
            manifest["selected_indices"][0]] * 2
        self.assertIn("omits or duplicates", focused_unit.record_problem(self.project, tampered))

    def test_nested_canonical_modules_use_the_same_discovery_root(self):
        write(self.project, "tools/pkg/__init__.py", "")
        write(self.project, "tools/pkg/leaf.py", PURE)
        write(self.project, "tools/pkg/test_nested.py", LEAF_TEST.replace(
            "from pure import add", "from pkg.leaf import add"))
        selection = impact.plan(self.project, ["tools/pkg/leaf.py"])
        self.assertEqual(selection["tier"], "IMPACT", selection["unknown_coverage"])
        record = focused_unit.run_focused(self.project, ["test_*.py"], timeout=30,
                                          selection=selection)
        self.assertEqual(record["verdict"], "PASS", record.get("problem"))
        self.assertEqual(record["ran"], 1)

    def test_runtime_preload_cannot_replace_an_analyzed_module(self):
        original = core_unit.SHARD_RUNNER
        wrapper = self.project.parent / "preload_driver.py"
        wrapper.write_text(
            "import sys,types,runpy\nmodule=types.ModuleType('pure')\n"
            "module.__file__='/foreign/pure.py'\nmodule.add=lambda value:value+1\n"
            "sys.modules['pure']=module\n"
            f"runpy.run_path({str(original)!r},run_name='__main__')\n", encoding="utf-8")
        with mock.patch.object(core_unit, "SHARD_RUNNER", wrapper):
            record = self.run_impact()
        self.assertEqual(record["verdict"], "FAIL")
        self.assertIn("origin mismatch", record["problem"])

    def test_full_or_static_plan_does_not_execute_or_create_citation(self):
        before = {name: (self.project / ".saipen" / name).read_bytes()
                  for name in ("STATE.md", "BOARD.md", "LOG.md")}
        output = io.StringIO()
        with redirect_stdout(output):
            rc = core_unit.main(["impact", "T-7", "--project-root", str(self.project),
                                 "--changed", "saipen/CORE.md"])
        self.assertEqual(rc, 1)
        self.assertFalse(json.loads(output.getvalue())["executed"])
        self.assertEqual(before, {name: (self.project / ".saipen" / name).read_bytes()
                                  for name in before})

    def test_cli_plan_is_read_only_and_real_impact_producer_cites_scoped_record(self):
        base = ["impact", "T-7", "--agent", "tester", "--project-root", str(self.project),
                "--changed", "tools/pure.py", "--timeout", "30"]
        before = (self.project / ".saipen/LOG.md").read_bytes()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(core_unit.main([*base, "--plan"]), 0)
        self.assertEqual(before, (self.project / ".saipen/LOG.md").read_bytes())
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(core_unit.main(base), 0)
        result = json.loads(output.getvalue())
        record = json.loads((self.project / result["record"]).read_text())
        self.assertEqual(record["verification_tier"], "IMPACT")
        from verification_metrics import collect

        economics = collect(self.project)
        self.assertEqual(economics["impact"]["records"], 1)
        self.assertEqual(economics["focused"]["records"], 0)
        self.assertGreater(economics["impact"]["measured_wall_s"], 0)
        self.assertIn("FOCUSED-UNIT-EVIDENCE", (self.project / ".saipen/LOG.md").read_text())
        self.assertIsNotNone(focused_unit.publication_gate(self.project))

    def test_explicit_cli_scope_still_includes_git_added_tests(self):
        for args in (("init", "-q"), ("add", "."),
                     ("-c", "user.name=fixture", "-c", "user.email=fixture@invalid",
                      "commit", "-qm", "fixture")):
            result = subprocess.run(["git", "-C", str(self.project), *args],
                                    stdin=subprocess.DEVNULL, capture_output=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
        write(self.project, "tools/test_added.py", OTHER_TEST)
        output = io.StringIO()
        with redirect_stdout(output):
            rc = core_unit.main(["impact", "T-7", "--agent", "tester", "--project-root",
                                 str(self.project), "--changed", "tools/pure.py",
                                 "--timeout", "30"])
        self.assertEqual(rc, 0, output.getvalue())
        record = json.loads((self.project / json.loads(output.getvalue())["record"]).read_text())
        self.assertIn("test_added", record["impact_selection"]["selected_tests"])
        self.assertEqual(record["ran"], 2)

    def test_forged_full_label_and_scope_configuration_are_rejected(self):
        record = self.run_impact()
        self.assertEqual(record["verdict"], "PASS", record.get("problem"))
        self.assertIsNone(focused_unit.record_problem(self.project, record))
        record["verification_tier"] = "FULL"
        self.assertIn("contract", focused_unit.record_problem(self.project, record))
        with self.assertRaisesRegex(ValueError, "scope"):
            core_unit.write_record(self.project, record["runs"][0], record["fingerprint"])
        selection = impact.plan(self.project, ["tools/pure.py"])
        self.assertNotEqual(focused_unit.configuration(["test_*.py"], 30),
                            focused_unit.configuration(["test_*.py"], 30, selection))

    def test_relabelled_unit_record_cannot_keep_an_impact_configuration(self):
        impact_record = self.run_impact()
        written = core_unit.write_record(self.project, _run([], ran=1),
                                         impact_record["fingerprint"])
        data = written["record"]
        data["verification_identity"] = impact_record["verification_identity"]
        (self.project / written["path"]).write_text(json.dumps(data), encoding="utf-8")
        self.assertIsNotNone(focused_unit.publication_gate(self.project))
