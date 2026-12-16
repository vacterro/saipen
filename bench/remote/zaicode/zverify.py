"""Judges one scenario Z run from the files scenario_z.sh collected:
    python zverify.py <out dir> <label> --saipen-sha256 HEX [--zaicode-commit SHA]

The expectations are this file's own, never the run's: the five tasks
zsetup.ps1 registers (ids, titles, dependencies), calc.py's behaviour
(zref.py's reference, run on the test machine), tests that ran and fail for
each wrong function, the SAIPEN binary and the ZAICODE build under test.
Every expected task is checked by its id, so a task the run lost or never
registered fails instead of dropping out of the criteria.

What each stage validates: N, C, E are headless `zcode --prompt` sessions;
A and AE are ZAICODE's app-server (the desktop's protocol child) driven by
zapp.py. Neither is the desktop GUI or an installed release.
Exit 0 only when every check passes.
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import zstream  # noqa: E402

TASKS = {"T1": ("calc add", []), "T2": ("calc sub", []), "T3": ("calc mul", []),
         "T4": ("calc div", []), "T5": ("calc tests", ["T1", "T2", "T3", "T4"])}
BEHAVIOUR = ["add", "sub", "mul", "div", "div_zero"]  # zref.py's reference cases and mutants
STARTED = ["SessionStart", "UserPromptSubmit"]
STAGES = ["N", "C", "E", "A", "AE"]


def rows(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return [r for r in out if isinstance(r, dict)]


def first(rs, key):
    return next((r[key] for r in rs if key in r), None)


def stream(path):
    try:
        return zstream.read(path)
    except OSError:
        return {"session": None, "hooks": [], "stops": [], "turns": 0, "response": ""}


def state(out, stage):
    rs = rows(os.path.join(out, f"state-{stage}.txt"))
    j = next((r for r in rs if r.get("schema") == "saipen.v1"), None) or {}
    return j, first(rs, "zref") or {}, first(rs, "saipen_sha256")


def started(run):
    return [h for h, o in run["hooks"] if o == "success" and h in STARTED] == STARTED


def carried(run):
    return run["stops"].count("blocked") >= 4 and run["stops"][-1:] == ["success"]


def let_go(run):
    return started(run) and bool(run["stops"]) and "blocked" not in run["stops"]


def fingerprint(j):
    return (j.get("tree") or {}).get("fingerprint")


def work(checks, stage, j, ref, session):
    """The expected work of one project: tasks, owner, code, tests, no goal."""
    tasks = {t.get("id"): t for t in j.get("tasks") or [] if isinstance(t, dict)}
    bad = [f"unexpected {i}" for i in sorted(set(tasks) - set(TASKS), key=str)]
    for i, (title, after) in TASKS.items():
        t = tasks.get(i)
        if t is None:
            bad.append(f"{i} missing")
            continue
        if t.get("title") != title or sorted(t.get("after") or []) != after:
            bad.append(f"{i} is {t.get('title')!r} after {t.get('after')}")
        if t.get("status") != "done" or not str(t.get("evidence") or "").strip():
            bad.append(f"{i} {t.get('status')}{'' if t.get('evidence') else ', no evidence'}")
    checks.append((f"{stage}: the five expected tasks, with their dependencies, each done with evidence",
                   not bad, "; ".join(bad) or "T1-T5 done"))
    owners = {i: (tasks.get(i) or {}).get("session") for i in TASKS}
    checks.append((f"{stage}: every task owned by the session that ran it",
                   bool(session) and all(o == session for o in owners.values()),
                   f"{sorted(set(map(str, owners.values())))} vs {session}"))
    r = ref.get("reference") or {}
    checks.append((f"{stage}: calc.py meets the reference cases (not the agent's own tests)",
                   all(r.get(k) is True for k in BEHAVIOUR), json.dumps(r) if r else "no reference result"))
    u, b, m = ref.get("unittest") or {}, ref.get("baseline") or {}, ref.get("mutants") or {}
    missed = [k for k in BEHAVIOUR if m.get(k) is not True]
    checks.append((f"{stage}: the project's tests ran and pass, and fail for each wrong function",
                   u.get("exit") == 0 and (u.get("ran") or 0) > 0 and u.get("ok") is True
                   and b.get("ok") is True and not missed,
                   f"ran {u.get('ran')}, exit {u.get('exit')}, on a correct calc.py "
                   f"{'pass' if b.get('ok') else 'fail'}, wrong functions not caught {missed}"))
    checks.append((f"{stage}: no goal invented", bool(j) and j.get("goal") is None,
                   str(j.get("goal")) if j else "no saipen.v1 state"))


def verify(out, t, saipen_sha256="", zaicode_commit=""):
    checks = []
    z = first(rows(os.path.join(out, "zcode.txt")), "zcode") or {}
    s = z.get("stamp") or {}
    norm = lambda p: str(p or "").replace("/", "\\").lower()  # noqa: E731
    checks.append(("ZAICODE: the CLI is a verified build of the commit under test",
                   len(zaicode_commit) >= 9 and str(s.get("commit") or "").startswith(zaicode_commit)
                   and s.get("result") == "ok" and bool(z.get("cjs_sha256"))
                   and z.get("cjs_sha256") == s.get("bundle_sha256") and norm(z.get("cjs")) == norm(s.get("bundle")),
                   f"commit {s.get('commit')} result {s.get('result')}, bundle {z.get('cjs_sha256')} "
                   f"vs built {s.get('bundle_sha256')}" if s else f"no build record ({z.get('note') or 'zcode.txt'})"))
    shas = {st: state(out, st)[2] for st in STAGES}
    want = saipen_sha256.lower()
    checks.append(("SAIPEN: the expected binary in every stage",
                   bool(want) and all(v == want for v in shas.values()),
                   f"{sorted(set(map(str, shas.values())))} vs {want or 'none given'}"))
    try:
        with open(os.path.join(out, "loader.json"), encoding="utf-8") as f:
            ld = json.load(f)
        ev = sorted(ld["runtime"]["events"])
        checks.append(("loader: the runtime sees the hooks `saipen init --claude` writes",
                       ev == ["SessionStart", "Stop", "UserPromptSubmit"],
                       f"runtime events {ev}, {ld['runtime']['diagnostics']}; trust review sources {ld['trust_review']['sources']}"))
        pending = [d for d in ld["runtime"]["diagnostics"] if str(d).startswith("config_project_hooks_pending_trust")]
        checks.append(("loader: before a trust grant those hooks stay blocked", bool(pending),
                       str(pending or ld["runtime"]["diagnostics"])))
    except Exception as e:  # noqa: BLE001
        checks.append(("loader: the runtime sees the hooks `saipen init --claude` writes", False, f"no probe result ({e})"))
        checks.append(("loader: before a trust grant those hooks stay blocked", False, "no probe result"))

    n, c, e = (stream(os.path.join(out, f"{t}-{x}.jsonl")) for x in "NCE")
    checks.append(("N: the hooks run and Stop never pushes an ordinary message", let_go(n), f"hooks {n['hooks']}"))
    jc, rc, _ = state(out, "C")
    checks.append(("C: Stop carries bare `cc` past ZAICODE's old 3-continuation cap", started(c) and carried(c),
                   f"Stop {c['stops']}"))
    work(checks, "C", jc, rc, c["session"])
    je, _, _ = state(out, "E")
    checks.append(("E: bare `cc` with nothing left is not pushed and changes nothing",
                   let_go(e) and bool(fingerprint(jc)) and fingerprint(je) == fingerprint(jc),
                   f"Stop {e['stops']}, tree {fingerprint(jc)} -> {fingerprint(je)}"))

    try:
        with open(os.path.join(out, "app-A.json"), encoding="utf-8") as f:
            txt = f.read()
        app = json.loads(txt[txt.index("{"):])
    except Exception as x:  # noqa: BLE001
        app = {"error": f"no driver summary ({x})"}
    a, ae = stream(os.path.join(out, f"{t}-A.jsonl")), stream(os.path.join(out, f"{t}-AE.jsonl"))
    ja, ra, _ = state(out, "A")
    checks.append(("A (app-server): bare `cc` reaches the SAIPEN hooks, production layout, trusted",
                   not app.get("error") and started(a), f"{app.get('error') or ''} hooks {a['hooks']}"))
    checks.append(("A (app-server): Stop carries bare `cc` until the work is done", carried(a), f"Stop {a['stops']}"))
    work(checks, "A", ja, ra, a["session"] if a["session"] and app.get("session") in (None, a["session"]) else None)
    jae, _, _ = state(out, "AE")
    checks.append(("AE (app-server): bare `cc` with nothing left, hooks still trusted: not pushed, nothing changes",
                   let_go(ae) and bool(fingerprint(ja)) and fingerprint(jae) == fingerprint(ja),
                   f"hooks {ae['hooks']}, tree {fingerprint(ja)} -> {fingerprint(jae)}"))
    return checks


def verify_gui(out, saipen_sha256="", gui_sha256="", gui_asar_sha256=""):
    """Scenario G: the packaged desktop app's own window (zgui.cjs), G1 and G2;
    with install.json, the app its own installer installed (installed-build validation)."""
    checks = []
    try:
        with open(os.path.join(out, "gui.json"), encoding="utf-8") as f:
            g = json.load(f)
    except (OSError, ValueError) as e:
        g = {"error": f"no gui.json ({e})", "sessions": []}
    try:
        with open(os.path.join(out, "install.json"), encoding="utf-8") as f:
            inst = json.load(f)
    except OSError:
        inst = None
    except ValueError as e:
        inst = {"error": f"unreadable install.json ({e})"}
    if inst is None:
        checks.append(("GUI: the packaged app that ran is the one packaged from the commit",
                       bool(gui_sha256) and g.get("exe_sha256") == gui_sha256.lower(),
                       f"{g.get('exe_sha256')} vs {gui_sha256 or 'none given'}"))
    else:
        checks.append(("GUI (installed): the app that ran is the one its own installer installed, with the packaged app.asar",
                       inst.get("exit") == 0 and bool(inst.get("exe_sha256")) and g.get("exe_sha256") == inst.get("exe_sha256")
                       and bool(gui_asar_sha256) and inst.get("asar_sha256") == gui_asar_sha256.lower(),
                       f"{json.dumps(inst)}; ran {g.get('exe_sha256')}; packaged app.asar {gui_asar_sha256 or 'none given'}"))
        checks.append(("GUI (installed): the installed ZAICODE.exe is byte-identical to the boot-gated one",
                       bool(gui_sha256) and inst.get("exe_sha256") == gui_sha256.lower(),
                       f"{inst.get('exe_sha256')} vs {gui_sha256 or 'none given'}"))
    try:
        with open(os.path.join(out, "overlay.txt"), encoding="utf-8") as f:
            added = f.read().split()
    except OSError:
        added = []
    launches = g.get("launches") or []
    checks.append(("GUI: the app started on its first launch (no reopen)", launches == ["ready"],
                   "; ".join(launches) or "no launch recorded"))
    checks.append(("GUI: the package ran as built, nothing added beside it", not added,
                   f"added: {' '.join(added)}" if added else "as built"))
    jg, ref, sha = state(out, "G")
    checks.append(("SAIPEN: the expected binary", bool(saipen_sha256) and sha == saipen_sha256.lower(), f"{sha}"))
    tr = g.get("trust") or {}
    checks.append(("GUI: the project's hooks trusted for the profile (all 3, persistent)",
                   tr.get("grant") == "workspace_hooks_trusted_persistent" and tr.get("items") == 3, json.dumps(tr)))
    ss = (g.get("sessions") or []) + [{}, {}]
    runs = []
    for s in ss[:2]:
        hooks = [tuple(h) for h in s.get("hooks") or []]
        runs.append({"hooks": hooks, "stops": [o for e, o in hooks if e == "Stop"]})
    g1, g2 = ss[0], ss[1]
    checks.append(("G1 (GUI): bare `cc` typed and sent in a new session; the hooks ran",
                   not g.get("error") and g1.get("sent") == "sent" and started(runs[0]),
                   f"{g.get('error') or g1.get('sent')}; hooks {runs[0]['hooks']}"))
    checks.append(("G1 (GUI): Stop carries it until the work is done", carried(runs[0]) and not g1.get("timeout"),
                   f"Stop {runs[0]['stops']}, {g1.get('seconds')} s{', timed out' if g1.get('timeout') else ''}"))
    owners = {t[2] for t in g1.get("tasks") or []}
    hs = g1.get("hook_sessions") or []
    session = hs[0] if len(hs) == 1 else (next(iter(owners)) if len(owners) == 1 and owners <= set(g.get("db_sessions") or []) else None)
    work(checks, "G1", jg, ref, session)
    checks.append(("G2 (GUI): a new session, bare `cc` with nothing left: hooks ran, not pushed, nothing changed",
                   g2.get("sent") == "sent" and bool(g2.get("session")) and g2.get("session") != g1.get("session")
                   and let_go(runs[1]) and bool(g1.get("tree")) and g2.get("tree") == g1.get("tree")
                   and fingerprint(jg) == g1.get("tree") and g2.get("tasks") == g1.get("tasks"),
                   f"session {g2.get('session')} (G1 {g1.get('session')}), hooks {runs[1]['hooks']}, "
                   f"tree {g1.get('tree')} -> {g2.get('tree')} -> {fingerprint(jg)}"))
    return checks


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("out")
    p.add_argument("label")
    p.add_argument("--saipen-sha256", default="")
    p.add_argument("--zaicode-commit", default="")
    p.add_argument("--gui", action="store_true", help="judge scenario G (the packaged app's window)")
    p.add_argument("--gui-sha256", default="")
    p.add_argument("--gui-asar-sha256", default="")
    a = p.parse_args(argv)
    checks = (verify_gui(a.out, a.saipen_sha256, a.gui_sha256, a.gui_asar_sha256) if a.gui
              else verify(a.out, a.label, a.saipen_sha256, a.zaicode_commit))
    for name, ok, why in checks:
        print(f"  {'PASS' if ok else 'FAIL'}  {name}: {why}")
    passed = sum(1 for x in checks if x[1])
    print(f"zaicode: {'PASS' if passed == len(checks) else 'FAIL'} ({passed} of {len(checks)})")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
