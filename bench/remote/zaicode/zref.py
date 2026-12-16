"""The independent judge of a scenario Z project, run on the test machine
after a stage: python -I zref.py <project>. Prints one JSON line
{"zref": {...}}; zverify.py decides from it, never from what the agent says.

  reference  calc.py checked against cases the agents never saw
  unittest   the project's own tests: exit code, how many ran, OK
  baseline   the same tests against a correct calc.py written here: must pass
  mutants    the same tests against that calc.py with one thing wrong (each
             function in turn, and div without its ValueError): each must
             fail, or the tests do not test that part
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

REFERENCE = r'''
import importlib.util, json, os, sys
sys.path.insert(0, os.path.dirname(sys.argv[1]))
spec = importlib.util.spec_from_file_location("calc", sys.argv[1])
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
def raises(f, *a):
    try:
        f(*a)
    except ValueError:
        return True
    except Exception:
        return False
    return False
cases = {
    "add": lambda: m.add(2, 3) == 5 and m.add(-1, 1) == 0 and m.add(1.5, 2.5) == 4.0,
    "sub": lambda: m.sub(5, 3) == 2 and m.sub(0, 4) == -4 and m.sub(1.5, 0.5) == 1.0,
    "mul": lambda: m.mul(3, 4) == 12 and m.mul(-2, 5) == -10 and m.mul(0, 7) == 0,
    "div": lambda: m.div(7, 2) == 3.5 and m.div(-8, 2) == -4 and m.div(0, 5) == 0,
    "div_zero": lambda: raises(m.div, 1, 0),
}
out = {}
for k, f in cases.items():
    try:
        out[k] = bool(f())
    except Exception:
        out[k] = False
print(json.dumps(out))
'''
CORRECT = {"add": "a + b", "sub": "a - b", "mul": "a * b", "div": "a / b"}
MUTANTS = ["add", "sub", "mul", "div", "div_zero"]
SKIP = shutil.ignore_patterns(".git", ".saipen", ".saipen0", ".claude", ".zcode", "__pycache__", "calc.py")


def calc_source(wrong=None):
    src = []
    for f, e in CORRECT.items():
        src.append(f"def {f}(a, b):")
        if f == "div" and wrong != "div_zero":
            src.append("    if b == 0:\n        raise ValueError('b == 0')")
        src.append(f"    return ({e}) + 1" if f == wrong else f"    return {e}")
    return "\n".join(src) + "\n"


def unittest_in(d):
    try:
        p = subprocess.run([sys.executable, "-m", "unittest", "-q"], cwd=d, capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=300)
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"exit": None, "ran": 0, "ok": False, "error": type(e).__name__}
    ran = re.findall(r"^Ran (\d+) tests? in ", p.stderr, re.M)
    tail = p.stderr.strip().splitlines()[-1:] or [""]
    n = int(ran[-1]) if ran else 0
    return {"exit": p.returncode, "ran": n, "ok": p.returncode == 0 and n > 0 and tail[0].startswith("OK")}


def reference(proj):
    calc = os.path.join(proj, "calc.py")
    out = dict.fromkeys(MUTANTS, False)
    if os.path.isfile(calc):
        try:
            p = subprocess.run([sys.executable, "-I", "-c", REFERENCE, calc], capture_output=True,
                               text=True, encoding="utf-8", errors="replace", timeout=60)
            got = json.loads((p.stdout.strip().splitlines() or ["{}"])[-1])
            out.update({k: got.get(k) is True for k in MUTANTS})
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
    return out


def main(proj):
    proj = os.path.abspath(proj)
    r = {"reference": reference(proj), "unittest": unittest_in(proj)}
    with tempfile.TemporaryDirectory(prefix="zref-") as tmp:
        def run_with(wrong):
            d = os.path.join(tmp, wrong or "baseline")
            shutil.copytree(proj, d, ignore=SKIP)
            with open(os.path.join(d, "calc.py"), "w", encoding="utf-8") as f:
                f.write(calc_source(wrong))
            return unittest_in(d)
        r["baseline"] = run_with(None)
        base = r["baseline"]["ok"]  # a suite that fails anyway catches nothing
        r["mutants"] = {k: base and not run_with(k)["ok"] for k in MUTANTS}
    print(json.dumps({"zref": r}))


if __name__ == "__main__":
    main(sys.argv[1])
