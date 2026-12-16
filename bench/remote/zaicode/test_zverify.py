"""Controls for zverify.py and zref.py: incomplete or unproven work must be
rejected, a complete run must pass.  python -m unittest test_zverify.py

The first negative control is the one SAIHANDOFF XXIX reproduced against the
verifier that was embedded in scenario_z.sh: one completed task instead of
five and zero tests run with exit 0, every hook outcome as expected. That
verifier said 10 of 10 PASS."""
import contextlib
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import zverify  # noqa: E402

SHA = "ae9ed871d741c3ee66a8effe1963fbd3c4995ccf18656623e57de39f36359328"
COMMIT = "0123456789abcdef0123456789abcdef01234567"
CJS = "C:\\saipen-test\\zaicode\\zcode-012345678\\apps\\zcode-cli\\packages\\cli\\dist\\zcode.cjs"
BUNDLE = "b" * 64
GOOD_REF = {"reference": dict.fromkeys(zverify.BEHAVIOUR, True), "unittest": {"exit": 0, "ran": 5, "ok": True},
            "baseline": {"exit": 0, "ran": 5, "ok": True}, "mutants": dict.fromkeys(zverify.BEHAVIOUR, True)}
CALC = "def add(a, b):\n    return a + b\ndef sub(a, b):\n    return a - b\ndef mul(a, b):\n    return a * b\n" \
       "def div(a, b):\n    if b == 0:\n        raise ValueError('b == 0')\n    return a / b\n"
TESTS = """import unittest, calc
class T(unittest.TestCase):
    def test_add(self): self.assertEqual(calc.add(2, 2), 4)
    def test_sub(self): self.assertEqual(calc.sub(2, 2), 0)
    def test_mul(self): self.assertEqual(calc.mul(2, 3), 6)
    def test_div(self): self.assertEqual(calc.div(6, 3), 2)
    def test_div_zero(self): self.assertRaises(ValueError, calc.div, 1, 0)
"""


def tasks(session, ids=("T1", "T2", "T3", "T4", "T5"), status="done"):
    return [{"id": i, "title": zverify.TASKS[i][0], "status": status, "after": zverify.TASKS[i][1],
             "evidence": "done, checked" if status == "done" else None, "session": session} for i in ids]


class Run:
    """A synthetic scenario Z output directory, complete unless changed."""

    def __init__(self):
        self.sessions = {"N": "sess_n", "C": "sess_c", "E": "sess_e", "A": "sess_a", "AE": "sess_ae"}
        self.stops = {"N": ["success"], "C": ["blocked"] * 4 + ["success"], "E": ["success"],
                      "A": ["blocked"] * 4 + ["success"], "AE": ["success"]}
        self.state = {"N": {"tasks": tasks(None, status="todo"), "fp": "f0"},
                      "C": {"tasks": tasks("sess_c"), "fp": "f1"}, "E": {"tasks": tasks("sess_c"), "fp": "f1"},
                      "A": {"tasks": tasks("sess_a"), "fp": "f2"}, "AE": {"tasks": tasks("sess_a"), "fp": "f2"}}
        self.ref = {"C": json.loads(json.dumps(GOOD_REF)), "A": json.loads(json.dumps(GOOD_REF))}
        self.sha = dict.fromkeys(zverify.STAGES, SHA)
        self.zcode = {"stamp": {"commit": COMMIT, "result": "ok", "bundle": CJS, "bundle_sha256": BUNDLE},
                      "cjs": CJS, "cjs_sha256": BUNDLE}
        self.events = ["SessionStart", "Stop", "UserPromptSubmit"]
        self.diagnostics = ["config_project_hooks_pending_trust: Project hooks are pending workspace trust and remain blocked"]

    def write(self, out):
        w = lambda name, text: pathlib.Path(out, name).write_text(text, encoding="utf-8")  # noqa: E731
        w("zcode.txt", json.dumps({"zcode": self.zcode}) + "\n")
        w("loader.json", json.dumps({"runtime": {"events": self.events, "diagnostics": self.diagnostics},
                                     "trust_review": {"sources": 1}}))
        w("app-A.json", json.dumps({"session": self.sessions["A"], "exit": 0}))
        for st in zverify.STAGES:
            s = self.sessions[st]
            ev = [("SessionStart", "success"), ("UserPromptSubmit", "success")] + [("Stop", o) for o in self.stops[st]]
            lines = [{"type": "session.updated", **({"sessionId": s} if s else {}),
                      "payload": {"hookEventName": h, "outcome": o}} for h, o in ev]
            lines.append({"type": "turn.completed", "payload": {"response": "ok"}})
            w(f"z-{st}.jsonl", "".join(json.dumps(x) + "\n" for x in lines))
            j = {"schema": "saipen.v1", "goal": None, "tasks": self.state[st]["tasks"],
                 "tree": {"fingerprint": self.state[st]["fp"]}}
            body = [json.dumps(j), json.dumps({"saipen_sha256": self.sha[st]})]
            if st in self.ref:
                body.append(json.dumps({"zref": self.ref[st]}))
            w(f"state-{st}.txt", "\n".join(body) + "\n")


def judge(run, saipen=SHA, commit=COMMIT):
    with tempfile.TemporaryDirectory() as out:
        run.write(out)
        checks = zverify.verify(out, "z", saipen, commit)
        with contextlib.redirect_stdout(io.StringIO()):
            code = zverify.main([out, "z", "--saipen-sha256", saipen, "--zaicode-commit", commit])
    return code, [name for name, ok, _ in checks if not ok]


class Verifier(unittest.TestCase):
    def rejected(self, run, *expected, **kw):
        code, failed = judge(run, **kw)
        self.assertEqual(code, 1, "accepted")
        for e in expected:
            self.assertTrue(any(f.startswith(e) for f in failed), f"{e} not among the failures {failed}")
        return failed

    def test_a_complete_run_passes(self):
        self.assertEqual(judge(Run()), (0, []))

    def test_xxix_negative_control_one_task_and_zero_tests(self):
        r = Run()
        r.state["C"]["tasks"] = r.state["E"]["tasks"] = tasks("sess_c", ids=("T1",))
        r.ref["C"]["unittest"] = {"exit": 0, "ran": 0, "ok": False}
        failed = self.rejected(r, "C: the five expected tasks", "C: every task owned", "C: the project's tests ran")
        self.assertEqual(len(failed), 3, failed)  # a task never registered is not owned either

    def test_zero_tests_are_rejected_even_if_reported_ok(self):
        r = Run()
        r.ref["A"]["unittest"] = {"exit": 0, "ran": 0, "ok": True}
        self.rejected(r, "A: the project's tests ran")

    def test_a_lost_task_still_counts(self):
        r = Run()
        r.state["C"]["tasks"] = tasks("sess_c", ids=("T1", "T2", "T4", "T5"))
        self.rejected(r, "C: the five expected tasks", "C: every task owned")

    def test_an_unexpected_task_or_dependency_is_rejected(self):
        r = Run()
        r.state["A"]["tasks"][4]["after"] = []
        r.state["C"]["tasks"].append({"id": "T6", "title": "x", "status": "done", "after": [], "session": "sess_c"})
        self.rejected(r, "A: the five expected tasks", "C: the five expected tasks")

    def test_done_without_evidence_or_not_done_is_rejected(self):
        r = Run()
        r.state["C"]["tasks"][2]["evidence"] = ""
        r.state["A"]["tasks"][3]["status"] = "blocked"
        self.rejected(r, "C: the five expected tasks", "A: the five expected tasks")

    def test_code_that_fails_the_reference_is_rejected(self):
        r = Run()
        r.ref["C"]["reference"]["div_zero"] = False
        self.rejected(r, "C: calc.py meets the reference")

    def test_tests_that_miss_a_function_are_rejected(self):
        r = Run()
        r.ref["A"]["mutants"]["sub"] = False
        self.rejected(r, "A: the project's tests ran")
        r = Run()
        r.ref["C"]["baseline"]["ok"] = False
        self.rejected(r, "C: the project's tests ran")

    def test_no_independent_result_is_rejected(self):
        r = Run()
        del r.ref["C"]
        self.rejected(r, "C: calc.py meets the reference", "C: the project's tests ran")

    def test_work_without_a_session_owner_is_rejected(self):
        r = Run()
        r.sessions["C"] = None
        r.state["C"]["tasks"] = tasks(None)
        self.rejected(r, "C: every task owned")
        r = Run()
        r.state["A"]["tasks"][0]["session"] = "sess_other"
        self.rejected(r, "A: every task owned")

    def test_the_wrong_or_an_unstated_saipen_binary_is_rejected(self):
        r = Run()
        r.sha["A"] = "0" * 64
        self.rejected(r, "SAIPEN:")
        self.rejected(Run(), "SAIPEN:", saipen="")

    def test_an_unverified_zaicode_build_is_rejected(self):
        self.rejected(Run(), "ZAICODE:", commit="")
        r = Run()
        r.zcode["stamp"]["commit"] = "f" * 40
        self.rejected(r, "ZAICODE:")
        r = Run()
        r.zcode["stamp"]["result"] = "failed"
        self.rejected(r, "ZAICODE:")
        r = Run()
        r.zcode["cjs_sha256"] = "c" * 64
        self.rejected(r, "ZAICODE:")
        r = Run()
        r.zcode = {"stamp": None, "cjs": CJS, "note": "no ZAICODE_COMMIT: an experimental tree"}
        self.rejected(r, "ZAICODE:")

    def test_continuation_after_the_work_is_done_is_rejected(self):
        r = Run()
        r.stops["E"] = ["blocked", "success"]
        self.rejected(r, "E:")
        r = Run()
        r.state["AE"]["fp"] = "f3"
        self.rejected(r, "AE")

    def test_too_few_continuations_or_a_cut_session_is_rejected(self):
        r = Run()
        r.stops["C"] = ["blocked"] * 3 + ["success"]
        self.rejected(r, "C: Stop carries")
        r = Run()
        r.stops["A"] = ["blocked"] * 4
        self.rejected(r, "A (app-server): Stop carries")

    def test_hooks_the_loader_does_not_see_are_rejected(self):
        r = Run()
        r.events = []
        self.rejected(r, "loader: the runtime sees")

    def test_untrusted_hooks_that_would_run_are_rejected(self):
        r = Run()
        r.diagnostics = []
        self.rejected(r, "loader: before a trust grant")

    def test_an_empty_output_directory_fails_without_crashing(self):
        with tempfile.TemporaryDirectory() as out:
            checks = zverify.verify(out, "z", SHA, COMMIT)
        self.assertTrue(checks)
        self.assertFalse(any(ok for _, ok, _ in checks))


def zref(files):
    with tempfile.TemporaryDirectory() as d:
        for name, text in files.items():
            pathlib.Path(d, name).write_text(text, encoding="utf-8")
        p = subprocess.run([sys.executable, "-I", str(HERE / "zref.py"), d], capture_output=True, text=True,
                           encoding="utf-8", timeout=600)
    return json.loads(p.stdout.strip().splitlines()[-1])["zref"]


class Reference(unittest.TestCase):
    """zref.py itself, on real projects."""

    def test_complete_work_is_confirmed_and_passes_the_verifier(self):
        z = zref({"calc.py": CALC, "test_calc.py": TESTS})
        self.assertEqual(z["reference"], dict.fromkeys(zverify.BEHAVIOUR, True))
        self.assertEqual((z["unittest"]["ran"], z["unittest"]["ok"], z["baseline"]["ok"]), (5, True, True))
        self.assertEqual(z["mutants"], dict.fromkeys(zverify.BEHAVIOUR, True))
        r = Run()
        r.ref["C"] = r.ref["A"] = z
        self.assertEqual(judge(r), (0, []))

    def test_no_tests_is_not_a_passing_suite(self):
        z = zref({"calc.py": CALC})
        self.assertEqual((z["unittest"]["ran"], z["unittest"]["ok"]), (0, False))
        self.assertEqual(z["mutants"], dict.fromkeys(zverify.BEHAVIOUR, False))

    def test_tests_of_one_function_miss_the_others(self):
        only_add = "import unittest, calc\nclass T(unittest.TestCase):\n    def test_add(self): self.assertEqual(calc.add(2, 2), 4)\n"
        z = zref({"calc.py": CALC, "test_calc.py": only_add})
        self.assertTrue(z["unittest"]["ok"])
        self.assertEqual(z["mutants"], {"add": True, "sub": False, "mul": False, "div": False, "div_zero": False})

    def test_wrong_or_missing_code_fails_the_reference(self):
        z = zref({"calc.py": CALC.replace("raise ValueError('b == 0')", "return 0"), "test_calc.py": TESTS})
        self.assertFalse(z["reference"]["div_zero"])
        self.assertFalse(z["unittest"]["ok"])
        z = zref({"test_calc.py": TESTS})
        self.assertEqual(z["reference"], dict.fromkeys(zverify.BEHAVIOUR, False))


if __name__ == "__main__":
    unittest.main()
