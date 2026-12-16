"""Several agent processes share one store at once.

usage: python stress.py <saipen.exe> <scratch dir (recreated)> [workers] [iterations]

Each worker runs checkpoint, remember, recall, brief and json in a loop. Checks:
no command fails, every memory entry exists, no temp file is left, and the
retained Done list (a rolling window of 12) holds, per worker, an unbroken
suffix of that worker's steps: a lost read-modify-write would punch a hole.
"""
import concurrent.futures as cf, json, os, re, shutil, subprocess, sys, time, collections

exe, root = sys.argv[1], sys.argv[2]
W = int(sys.argv[3]) if len(sys.argv) > 3 else 8
N = int(sys.argv[4]) if len(sys.argv) > 4 else 15
shutil.rmtree(root, ignore_errors=True)
os.makedirs(root)
env = dict(os.environ, GIT_CEILING_DIRECTORIES=os.path.dirname(os.path.abspath(root)))


def run(*a):
    p = subprocess.run([exe, *a], cwd=root, env=env, capture_output=True)
    return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")


assert run("init")[0] == 0
assert run("goal", "set", "stress: agents share one store", "--accept", "nothing lost")[0] == 0


def worker(i):
    errs = []
    for j in range(N):
        for args in (("checkpoint", "--done", f"w{i}-s{j}", "--next", f"w{i} next {j}"),
                     ("remember", f"finding w{i} n{j}", "--body", f"body of w{i} n{j}", "--kind", "fact"),
                     ("recall", f"w{i}"), ("brief",), ("json",)):
            rc, _, err = run(*args)
            if rc != 0:
                errs.append((args[0], rc, err.strip()[:120]))
    return errs


t = time.time()
with cf.ThreadPoolExecutor(W) as ex:
    errs = [e for r in ex.map(worker, range(W)) for e in r]
wall = time.time() - t
store = os.path.join(root, ".saipen" if os.path.isfile(os.path.join(root, ".saipen", "format")) else ".saipen0")
state = open(os.path.join(store, "state.md"), encoding="utf-8").read()
per = collections.defaultdict(list)
for w, s in re.findall(r"w(\d+)-s(\d+)", state.split("## Done", 1)[1]):
    per[int(w)].append(int(s))
holes = {w: v for w, v in per.items() if sorted(v) != list(range(min(v), N))}
mem = len(os.listdir(os.path.join(store, "memory")))
tmp = [f for f in os.listdir(store) if f.endswith(".tmp")]
res = {"workers": W, "iterations": N, "commands": W * N * 5, "wall_s": round(wall, 1), "failed_commands": len(errs),
       "first_failures": errs[:3], "memory_entries": mem, "expected_entries": W * N, "leftover_tmp": tmp,
       "done_retained": sum(map(len, per.values())), "done_holes": holes}
print(json.dumps(res))
sys.exit(0 if not errs and mem == W * N and not tmp and not holes else 1)
