"""Markdown tables from run.py's results.jsonl: python summarize.py results.jsonl"""
import json
import statistics
import sys

rows = [json.loads(l) for l in open(sys.argv[1], encoding="utf-8") if l.strip()]
# The fixture's own tests: 2 visible + 6 hidden (feature), 2 + 7 (fix); more passed = the model added tests.
BASE = {"feature": 8, "fix": 9}
for r in rows:
    r["tests_added"] = r["passed"] - BASE[r["fixture"]]
COLS = [("tokens_in", "in tok"), ("tokens_out", "out tok"), ("total", "total tok"), ("wall_s", "wall s"),
        ("commands", "cmds"), ("src_added", "src +"), ("src_removed", "src -"),
        ("src_test_lines", "of src +: tests"), ("tests_added", "tests added"),
        ("prose_chars", "prose chars"), ("last_reply_chars", "last reply chars")]


def table(sel, title):
    print(f"\n{title}\n")
    print("| fixture | arm | n | hidden+visible tests | " + " | ".join(c[1] for c in COLS) + " |")
    print("|---|---|---|---|" + "---|" * len(COLS))
    for fx in sorted({r["fixture"] for r in sel}):
        for arm in "ABCD":
            g = [r for r in sel if r["fixture"] == fx and r["arm"] == arm]
            if not g:
                continue
            for r in g:
                r["total"] = r["tokens_in"] + r["tokens_out"]
            cells = []
            for k, _ in COLS:
                v = [r[k] for r in g]
                cells.append(f"{statistics.median(v):.0f}" if len(v) > 1 else str(v[0]))
            ok = sum(r["tests_pass"] for r in g)
            print(f"| {fx} | {arm} | {len(g)} | {ok}/{len(g)} PASS | " + " | ".join(cells) + " |")


table([r for r in rows if not r["recovery"]], "Fresh session, prompt `cc <task>` (median of n):")
table([r for r in rows if r["recovery"]], "Recovery: session killed after 2 commands, then an empty session with bare `cc` (both summed):")
print("\nRaw rows:\n")
print("| trial | outcome | tests | passed/failed | in | out | wall s | cmds | src +/- | visible tests file changed | prose | last reply |")
print("|---|---|---|---|---|---|---|---|---|---|---|---|")
for r in sorted(rows, key=lambda r: r["trial"]):
    print(f"| {r['trial']} | {r['outcome'][:40]} | {'PASS' if r['tests_pass'] else 'FAIL'} | {r['passed']}/{r['failed']} | "
          f"{r['tokens_in']} | {r['tokens_out']} | {r['wall_s']} | {r['commands']} | +{r['src_added']}/-{r['src_removed']} | "
          f"{'yes' if r['visible_edited'] else 'no'} | {r['prose_chars']} | {r['last_reply_chars']} |")
