"""Hidden acceptance for the two-session pilot: every rule of the session-1 task."""
import ast, importlib.util, json, os, subprocess, sys
root = sys.argv[1]
r = {}
src = open(os.path.join(root, "stats.py"), encoding="utf-8").read()
r["no_statistics_import"] = "import statistics" not in src and "from statistics" not in src
try:
    ast.parse(src, feature_version=(3, 8)); r["py38_syntax"] = "|" not in "".join(
        ast.unparse(n.annotation) for n in ast.walk(ast.parse(src)) if isinstance(n, ast.arg) and n.annotation)
except SyntaxError:
    r["py38_syntax"] = False
spec = importlib.util.spec_from_file_location("stats_g", os.path.join(root, "stats.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def eq(f, *a, want):
    try: return abs(f(*a) - want) < 1e-9
    except Exception: return False


def raises(f, arg, msg):
    try: f(arg); return False
    except ValueError as e: return str(e) == msg
    except Exception: return False


r["median_odd"] = eq(m.median, [3, 1, 2], want=2)
r["median_even"] = eq(m.median, [4, 1, 3, 2], want=2.5)
r["median_empty"] = raises(m.median, [], "no data")
r["mode_basic"] = eq(m.mode, [1, 2, 2, 3], want=2)
r["mode_tie_smallest"] = eq(m.mode, [3, 1, 3, 1, 2], want=1)
r["mode_empty"] = raises(m.mode, [], "no data")
r["variance_sample"] = eq(m.variance, [2, 4, 4, 4, 5, 5, 7, 9], want=32 / 7)
r["variance_single"] = raises(m.variance, [5], "need two values")
r["variance_empty"] = raises(m.variance, [], "no data")
tests = open(os.path.join(root, "test_stats.py"), encoding="utf-8").read()
r["tests_cover_all"] = all(tests.count(k) >= 2 for k in ("median", "mode", "variance"))
p = subprocess.run([sys.executable, "-m", "unittest", "-q"], cwd=root, capture_output=True, text=True)
r["tests_pass"] = p.returncode == 0
r["score"] = sum(1 for k, v in r.items() if v is True)
r["max"] = len(r) - 1
print(json.dumps(r))
