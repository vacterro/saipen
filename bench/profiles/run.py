"""Behavior profiles A/B/C/D on real tasks: what each costs and what it changes.

Each trial copies a fixture (a small Rust crate with a stub or a bug and the
visible tests the model sees) into a fresh project with SAIPEN, writes the
arm's .saipen0/style.md, and lets ../remote/dshost.py run a model session on
this machine (`--host local`) with the prompt `cc <task>`. The brief that
carries the profile reaches the model through the hooks, as in Claude Code.
Afterwards the fixture's hidden tests (never shown to the model) are added and
`cargo test` judges the result.

  python bench/profiles/run.py --out DIR [--reps 3] [--arms ABCD] [--fixtures feature,fix] [--recovery]

--recovery adds one pair of sessions per arm and fixture: the first is killed
after 2 commands, the second starts empty with a bare `cc`.
Provider: LLM_URL, LLM_MODEL, LLM_KEY_FILE as for dshost.py. The user's own
style.md is not read: SAIPEN0_HOME points at an empty directory per trial.
"""
import argparse
import concurrent.futures
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
DSHOST = HERE.parent / "remote" / "dshost.py"
SAIPEN = os.environ.get("SAIPEN_EXE") or str(pathlib.Path.home() / ".saipen0" / "bin" / "saipen.exe")

ARMS = {
    "A": "",  # no profile: the public default
    "B": "implementation: minimal\n",
    "C": "communication: full\n",
    "D": "implementation: minimal\ncommunication: full\n",
}
TASKS = {
    "feature": "Implement `parse_principles` in src/lib.rs as its doc comment says. "
               "An unknown name is an error that names each unknown one in backticks. `cargo test` must pass.",
    "fix": "Bug report: a style file saved with Windows line endings (CRLF) loses its frontmatter: "
           "`Doc::parse` finds no keys. Fix it. `cargo test` must pass.",
}


def run(argv, cwd, env=None, timeout=900):
    r = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=timeout)
    return r.returncode, r.stdout + r.stderr


def setup(fixture, arm, dest):
    src = HERE / fixture
    shutil.copytree(src, dest, ignore=shutil.ignore_patterns("target", "hidden.rs"))
    run(["git", "init", "-q"], dest)
    (dest / ".gitignore").write_text("/target\n", encoding="utf-8")
    code, out = run([SAIPEN, "init"], dest)
    assert code == 0, out
    if ARMS[arm]:
        (dest / ".saipen0" / "style.md").write_text(f"---\n{ARMS[arm]}---\n", encoding="utf-8")
    run(["git", "add", "-A"], dest)
    run(["git", "-c", "user.name=bench", "-c", "user.email=bench@localhost", "commit", "-qm", "start"], dest)


def session(dest, home, label, prompt, log, kill_after=0):
    env = dict(os.environ, SAIPEN0_HOME=str(home))
    argv = [sys.executable, str(DSHOST), "--host", "local", "--project", str(dest),
            "--saipen", f"'{SAIPEN}'", "--prompt", prompt, "--label", label, "--log", str(log)]
    if kill_after:
        argv += ["--kill-after", str(kill_after)]
    code, out = run(argv, HERE, env=env, timeout=3600)
    done = [json.loads(l) for l in log.read_text(encoding="utf-8").splitlines()
            if f'"label": "{label}"' in l and '"kind": "done"' in l]
    return done[-1] if done else {"outcome": f"host failed: {out[-300:]}"}


def judge(fixture, dest):
    visible = (HERE / fixture / "tests" / "visible.rs").read_text(encoding="utf-8")
    edited = (dest / "tests" / "visible.rs").read_text(encoding="utf-8") != visible
    shutil.copy(HERE / fixture / "hidden.rs", dest / "tests" / "hidden.rs")
    code, out = run(["cargo", "test", "--offline", "-q"], dest)
    passed = sum(int(x) for x in __import__("re").findall(r"(\d+) passed", out))
    failed = sum(int(x) for x in __import__("re").findall(r"(\d+) failed", out))
    # Against the start commit: a model may commit its own change.
    _, root = run(["git", "rev-list", "--max-parents=0", "HEAD"], dest)
    _, numstat = run(["git", "diff", "--numstat", root.split()[0], "--", "src"], dest)
    add = sum(int(l.split()[0]) for l in numstat.splitlines() if l.split()[0].isdigit())
    rem = sum(int(l.split()[1]) for l in numstat.splitlines() if l.split()[1].isdigit())
    lib = (dest / "src" / "lib.rs").read_text(encoding="utf-8")
    at = lib.find("#[cfg(test)]")
    return {"tests_pass": code == 0, "passed": passed, "failed": failed, "visible_edited": edited,
            "src_added": add, "src_removed": rem, "src_test_lines": 0 if at < 0 else lib[at:].count("\n")}


def trial(out, fixture, arm, rep, recovery):
    name = f"{fixture}-{arm}-{'r' if recovery else ''}{rep}"
    dest, home = out / name, out / (name + ".home")
    home.mkdir(parents=True)
    setup(fixture, arm, dest)
    log = out / f"{name}.jsonl"
    t0 = time.time()
    task = "cc " + TASKS[fixture]
    if recovery:
        s1 = session(dest, home, name + "/1", task, log, kill_after=2)
        s2 = session(dest, home, name + "/2", "cc", log)
        ss = [s1, s2]
    else:
        ss = [session(dest, home, name, task, log)]
    row = {"trial": name, "fixture": fixture, "arm": arm, "recovery": recovery,
           "outcome": ss[-1].get("outcome"), "wall_s": round(time.time() - t0),
           "tokens_in": sum(s.get("tokens_in", 0) for s in ss),
           "tokens_out": sum(s.get("tokens_out", 0) for s in ss),
           "calls": sum(s.get("calls", 0) for s in ss), "commands": sum(s.get("steps", 0) for s in ss),
           "prose_chars": sum(s.get("prose_chars", 0) for s in ss),
           "last_reply_chars": len(ss[-1].get("last_reply", "")),
           "last_reply": ss[-1].get("last_reply", "")[-600:]}
    row.update(judge(fixture, dest))
    with open(out / "results.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"{name}: {row['outcome']}; tests {'PASS' if row['tests_pass'] else 'FAIL'}; "
          f"{row['tokens_in']}+{row['tokens_out']} tok; {row['wall_s']} s", flush=True)
    return row


def main():
    a = argparse.ArgumentParser()
    a.add_argument("--out", required=True)
    a.add_argument("--reps", type=int, default=3)
    a.add_argument("--arms", default="ABCD")
    a.add_argument("--fixtures", default="feature,fix")
    a.add_argument("--recovery", action="store_true")
    a.add_argument("--jobs", type=int, default=4)
    o = a.parse_args()
    out = pathlib.Path(o.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    jobs = [(f, arm, rep, False) for rep in range(1, o.reps + 1) for f in o.fixtures.split(",") for arm in o.arms]
    if o.recovery:
        jobs += [(f, arm, 1, True) for f in o.fixtures.split(",") for arm in o.arms]
    with concurrent.futures.ThreadPoolExecutor(o.jobs) as ex:
        for fut in [ex.submit(trial, out, *j) for j in jobs]:
            try:
                fut.result()
            except Exception as e:  # one broken trial must not hide the others
                print(f"trial failed: {e!r}", flush=True)


if __name__ == "__main__":
    main()
