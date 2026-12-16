"""Reads one `zcode --output-format stream-json` run: the session id, every hook
run with its outcome, the completed turns and the last response.

A hook outcome `blocked` on Stop is SAIPEN's `decision: block` (carry on) when
the hook ran; a workspace hook that was never admitted is reported as
`blocked` too, on every event, so read Stop together with SessionStart.
"""
import json
import sys


def read(path):
    with open(path, "rb") as f:
        raw = f.read()
    text = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8", "replace")
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass
    hooks = [(p["hookEventName"], p["outcome"])
             for p in (r.get("payload") or {} for r in rows if r.get("type") == "session.updated")
             if p.get("hookEventName") and "outcome" in p]
    turns = [r for r in rows if r.get("type") == "turn.completed"]
    return {
        "session": next((r["sessionId"] for r in rows if r.get("sessionId")), None),
        "hooks": hooks,
        "stops": [o for e, o in hooks if e == "Stop"],
        "turns": len(turns),
        "response": (turns[-1]["payload"].get("response") or "") if turns else "",
    }


if __name__ == "__main__":
    for p in sys.argv[1:]:
        s = read(p)
        print(f"{p}: session {s['session']} | hooks {' '.join(e + ':' + o for e, o in s['hooks'])} | turns {s['turns']}")
        print("  response:", s["response"][:300].replace("\n", " "))
