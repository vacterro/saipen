"""Measure the SAIPEN 0.0.1 release binary and its hooks, apart from any model.

usage: python bench.py <saipen.exe> <work dir> <legacy project root> <out.json> [<mid git tree> <large git tree>]

Windows only (peak working set via psapi). The small tree is this repository;
all trees are cloned locally into the work dir and the originals are only read.
"""
import ctypes, ctypes.wintypes as wt, json, os, re, shutil, statistics, subprocess, sys, time
from pathlib import Path

EXE, WORK, LEGACY, OUT = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), Path(sys.argv[4])
REPO = Path(__file__).resolve().parent.parent
EXTRA = [Path(a) for a in sys.argv[5:7]]


class PMC(ctypes.Structure):
    _fields_ = [("cb", wt.DWORD), ("PageFaultCount", wt.DWORD), ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t), ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t), ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t)]


def peak_ws(handle):
    pmc = PMC(); pmc.cb = ctypes.sizeof(PMC)
    ok = ctypes.windll.psapi.GetProcessMemoryInfo(int(handle), ctypes.byref(pmc), pmc.cb)
    return pmc.PeakWorkingSetSize if ok else -1


def run(argv, cwd, stdin=b"", env=None):
    t = time.perf_counter()
    p = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    out, err = p.communicate(stdin)
    ms = (time.perf_counter() - t) * 1000
    return ms, out, err, p.returncode, peak_ws(p._handle)


def series(argv, cwd, n, stdin=b"", env=None, before=None):
    times, sizes, peaks, rc = [], [], [], None
    for _ in range(n):
        if before: before()
        ms, out, err, rc, pk = run(argv, cwd, stdin, env)
        times.append(ms); sizes.append(len(out)); peaks.append(pk)
    times.sort()
    return {"n": n, "median_ms": round(statistics.median(times), 1), "p90_ms": round(times[int(0.9 * (n - 1))], 1),
            "min_ms": round(times[0], 1), "out_bytes": max(sizes), "peak_ws_kb": max(peaks) // 1024, "rc": rc}


def git(cwd, *a):
    subprocess.run(["git", "-C", str(cwd), *a], check=True, capture_output=True)


ENV = dict(os.environ, SAIPEN0_HOME=str(WORK / "home"))
ENV.pop("SAIPEN_HOME", None)
S = [str(EXE)]


def sections(text):
    """Split a knowledge file into (title, body) sections at ## headings."""
    parts = re.split(r"(?m)^## +", text)
    out = []
    for i, part in enumerate(parts):
        lines = part.strip().splitlines()
        if not lines: continue
        title = lines[0].lstrip("# ").strip()[:90]
        body = "\n".join(lines[1:]).strip()
        if len(title) >= 8 and len(body) >= 40:
            out.append((title, body[:1500]))
    return out


def corpus():
    """Real project knowledge: the 8.x KNOWLEDGE cards of the SAIPEN repo, split at headings."""
    items = []
    for f in sorted((LEGACY / ".saipen" / "KNOWLEDGE").rglob("*.md")):
        try: items += sections(f.read_text(encoding="utf-8", errors="replace"))
        except OSError: pass
    return items


def store(proj):
    """The project's store: canonical .saipen/ (marked) or an older .saipen0/."""
    return proj / (".saipen" if (proj / ".saipen" / "format").is_file() else ".saipen0")


def fill_memory(proj, items, n):
    mem = store(proj) / "memory"
    shutil.rmtree(mem, ignore_errors=True); mem.mkdir(parents=True)
    for i in range(n):
        title, body = items[i % len(items)]
        if i >= len(items): title = f"{title} (variant {i // len(items)})"
        slug = f"m{i:05d}"
        kind = ("fact", "decision", "trap", "convention")[i % 4]
        mem.joinpath(slug + ".md").write_text(
            f"---\nstatus: {'hypothesis' if i % 7 == 0 else 'fact'}\nkind: {kind}\ntags: bench\n"
            f"created: 2026-12-15T10:00:00Z\nupdated: 2026-12-15T10:00:00Z\n---\n# {title}\n\n{body}\n",
            encoding="utf-8", newline="\n")


def make_project(name, source=None):
    proj = WORK / name
    if proj.exists():
        def unlock(fn, path, _):
            os.chmod(path, 0o666); fn(path)
        shutil.rmtree(proj, onexc=unlock)
    if source:
        subprocess.run(["git", "clone", "-q", "--local", str(source), str(proj)], check=True, capture_output=True)
    else:
        proj.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(proj)], check=True)
    git(proj, "config", "user.email", "bench@example.invalid"); git(proj, "config", "user.name", "bench")
    subprocess.run(S + ["init"], cwd=proj, check=True, capture_output=True, env=ENV)
    return proj


def hook(event, extra=None):
    d = {"hook_event_name": event, "session_id": "bench", "cwd": "."}
    d.update(extra or {})
    return json.dumps(d).encode()


def main():
    WORK.mkdir(parents=True, exist_ok=True)
    res = {"exe": str(EXE), "exe_bytes": EXE.stat().st_size}
    items = corpus()
    res["corpus_sections"] = len(items)

    # 1. Startup floor.
    small = make_project("small", REPO)
    res["version"] = series(S + ["version"], small, 30, env=ENV)

    # 2. Goal + memory scale: brief, SessionStart hook, recall.
    goal = (REPO / "README.md").read_text(encoding="utf-8")[:3000]
    subprocess.run(S + ["goal", "set", "-", "--accept", "cargo test passes", "--constraint", "no new deps"],
                   cwd=small, input=goal.encode(), check=True, capture_output=True, env=ENV)
    res["memory"] = {}
    for n in (0, len(items), 1000, 5000):
        fill_memory(small, items, n)
        r = {"brief": series(S + ["brief"], small, 15, env=ENV),
             "session_start_hook": series(S + ["hook", "claude"], small, 15, stdin=hook("SessionStart", {"source": "startup"}), env=ENV),
             "recall": series(S + ["recall", "windows file lock access denied"], small, 15, env=ENV),
             "recall_json_all": series(S + ["recall", "git", "--all", "--json"], small, 5, env=ENV)}
        res["memory"][str(n)] = r
    fill_memory(small, items, len(items))

    # 3. Checkpoint overhead (each run rewrites state.md under the lock).
    res["checkpoint"] = series(S + ["checkpoint", "--next", "run the suite", "--done", "patched check.rs", "--note", "bench"], small, 20, env=ENV)

    # 4. Prompt hook: ordinary prompt (no-op) and cc.
    res["prompt_hook_plain"] = series(S + ["hook", "claude"], small, 20, stdin=hook("UserPromptSubmit", {"prompt": "fix the parser"}), env=ENV)
    res["prompt_hook_cc"] = series(S + ["hook", "claude"], small, 10, stdin=hook("UserPromptSubmit", {"prompt": "cc"}), env=ENV)

    # 5. Stop hook: fingerprint cost on small / mid / large real trees, clean and dirty.
    res["stop"] = {}
    trees = [("small", small)] + [(n, make_project(n, t)) for n, t in zip(("mid", "large"), EXTRA)]
    for name, proj in trees:
        subprocess.run(S + ["goal", "set", "bench goal: keep going"], cwd=proj, check=True, capture_output=True, env=ENV)
        tracked = subprocess.run(["git", "-C", str(proj), "ls-files"], capture_output=True, text=True).stdout.split()
        guard = store(proj) / ".stop-guard"
        clean = series(S + ["hook", "claude"], proj, 8, stdin=hook("Stop", {"stop_hook_active": False}), env=ENV,
                       before=lambda: guard.unlink(missing_ok=True))
        # dirty: 20 modified tracked files, 5 new untracked files
        for f in tracked[:20]:
            p = proj / f
            if p.is_file():
                with open(p, "ab") as fh: fh.write(b"\n")
        for i in range(5): (proj / f"bench_untracked_{i}.txt").write_text("x" * 4000)
        dirty = series(S + ["hook", "claude"], proj, 8, stdin=hook("Stop", {"stop_hook_active": False}), env=ENV,
                       before=lambda: guard.unlink(missing_ok=True))
        fp = series(S + ["json"], proj, 5, env=ENV)
        res["stop"][name] = {"tracked_files": len(tracked), "clean": clean, "dirty": dirty, "json_snapshot": fp}

    # Legacy 8.x hooks are not re-run here: they write session state into the live
    # legacy project. Their numbers come from the earlier read-only measurement.
    OUT.write_text(json.dumps(res, indent=1), encoding="utf-8")
    print(json.dumps(res, indent=1))


main()
