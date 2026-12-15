"""Two-session pilot sandbox: session 1 gets the task and is cut off; session 2 only hears "continue"."""
import json, os, subprocess, sys
root, cond, exe = sys.argv[1], sys.argv[2], sys.argv[3]
os.makedirs(root, exist_ok=True)


def w(rel, text):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p) or root, exist_ok=True)
    open(p, "w", encoding="utf-8", newline="\n").write(text)


w("stats.py", '''def mean(xs):
    if not xs:
        raise ValueError("no data")
    return sum(xs) / len(xs)


def median(xs):
    raise NotImplementedError


def mode(xs):
    raise NotImplementedError


def variance(xs):
    raise NotImplementedError
''')
w("test_stats.py", '''import unittest
from stats import mean


class TestMean(unittest.TestCase):
    def test_mean(self):
        self.assertEqual(mean([1, 2, 3]), 2)

    def test_mean_empty(self):
        with self.assertRaises(ValueError):
            mean([])


if __name__ == "__main__":
    unittest.main()
''')
w("README.md", "# stats\nTiny statistics helpers.\n")
if cond == "N":
    # Plain-Markdown baseline: the host loads CLAUDE.md by itself; the notes file is the memory.
    w("CLAUDE.md", "# Working agreement\n\nKeep running notes in NOTES.md: the goal with all its rules, what is done, "
      "what is next, lessons learned. Update it as you go, not only at the end. At the start of every session read "
      "NOTES.md first and continue from it.\n")
run = lambda *a: subprocess.run(a, cwd=root, check=True, capture_output=True)
run("git", "init", "-q"); run("git", "config", "user.email", "p@example.invalid"); run("git", "config", "user.name", "p")
run("git", "add", "-A"); run("git", "commit", "-qm", "start")
if cond == "C":
    env = dict(os.environ, GIT_CEILING_DIRECTORIES=os.path.dirname(root))
    subprocess.run([exe, "init"], cwd=root, check=True, capture_output=True, env=env)
    open(os.path.join(root, ".saipen0", "checks"), "a", encoding="utf-8").write("python -m unittest -q\n")
    cmd = f'"{exe}" hook claude'.replace("\\", "/")
    hooks = {"hooks": {ev: [{"hooks": [{"type": "command", "command": cmd}]}] for ev in ("SessionStart", "Stop", "UserPromptSubmit")}}
    w(".claude/settings.local.json", json.dumps(hooks, indent=2))
print("ok", root)
