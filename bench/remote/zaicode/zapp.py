"""Drives one session through ZAICODE's app-server (`zcode app-server --stdio`),
the protocol child the desktop runs: the only ZAICODE mode that runs workspace
(project) hooks, so the production layout (`saipen init --claude` writing
.claude/settings.local.json) can be tested only here.

It speaks the ZCode Protocol as the desktop host does, minimally: NDJSON
frames {id, method, params} / {id, result} / {id, error}; v4 createSession
and sendText commands (mode yolo), session/subscribe for the events,
session/close. (The legacy session/send fails input promotion in this build.)
Requests the server makes of the host get fixed answers: runtime preferences
(defaults), permission (allow; the session is yolo anyway); anything else is
refused.

With --trust it first grants workspace-hook trust for the project's current
hook bundle (`zcode hooks trust review/grant`), as an operator would in the
desktop's trust review.

The session's events (the params of every `session/event`) go to --out, one
JSON object a line, in the shape zstream.py reads; every raw frame received
goes to --out.frames, the server's stderr to --out.err. The summary is printed
as JSON. Same sandbox home and provider config as zrun.ps1.
"""
import argparse
import json
import os
import queue
import subprocess
import sys
import threading
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import zstream  # noqa: E402


def environment(a):
    env = dict(os.environ)
    machine = env.get("PATH", "")
    env["PATH"] = a.node + os.pathsep + machine
    env["USERPROFILE"] = os.path.join(a.root, "home")
    env["HOME"] = env["USERPROFILE"]
    env["ZCODE_PERSONAL_PROVIDER_CONFIG_FILE"] = os.path.join(a.root, "provider_config.json")
    env.pop("CLAUDE_CODE_SESSION_ID", None)
    return env


def trust(a, env):
    node = os.path.join(a.node, "node.exe")
    def run(*args):
        p = subprocess.run([node, a.cjs, "hooks", "trust", *args, "--json"], cwd=a.proj, env=env,
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)
        try:
            return json.loads(p.stdout)
        except ValueError:
            return {"exit": p.returncode, "stdout": p.stdout[-500:], "stderr": p.stderr[-500:]}
    review = run("review", "--workspace", a.proj)
    digest = review.get("bundleDigest")
    grant = run("grant", "--workspace", a.proj, "--all-current", "--bundle-digest", digest) if digest else None
    return {"review": {k: review.get(k) for k in ("reasonCode", "bundleDigest", "exit", "stderr") if k in review},
            "hooks_in_review": len(review.get("hooks") or review.get("items") or []),
            "grant": grant}


class Server:
    def __init__(self, a, env):
        self.a = a
        self.frames = open(a.out + ".frames", "w", encoding="utf-8", newline="\n")
        self.events = open(a.out, "w", encoding="utf-8", newline="\n")
        self.err = open(a.out + ".err", "wb")
        self.p = subprocess.Popen([os.path.join(a.node, "node.exe"), a.cjs, "app-server", "--stdio"],
                                  cwd=a.proj, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=self.err)
        self.q = queue.Queue()
        self.next_id = 0
        self.pending = {}
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for raw in self.p.stdout:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("{"):
                continue
            self.frames.write(line + "\n")
            self.frames.flush()
            try:
                self.q.put(json.loads(line))
            except ValueError:
                pass
        self.q.put(None)

    def send(self, frame):
        self.p.stdin.write((json.dumps(frame) + "\n").encode("utf-8"))
        self.p.stdin.flush()

    def request(self, method, params, timeout=300):
        self.next_id += 1
        rid = self.next_id
        self.send({"id": rid, "method": method, "params": params})
        deadline = time.time() + timeout
        while time.time() < deadline:
            msg = self.poll(min(5, max(0.1, deadline - time.time())))
            if msg is None:
                continue
            if msg.get("id") == rid and "method" not in msg:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result")
        raise TimeoutError(method)

    def poll(self, timeout):
        """One frame, after answering it if it is a request of the server; None on silence."""
        try:
            msg = self.q.get(timeout=timeout)
        except queue.Empty:
            return None
        if msg is None:
            raise EOFError("app-server closed its output")
        method = msg.get("method")
        if method and "id" in msg:
            self.answer(msg)
        elif method == "session/event":
            self.events.write(json.dumps(msg.get("params")) + "\n")
            self.events.flush()
        return msg

    def answer(self, msg):
        method = msg["method"]
        if method == "session/requestRuntimePreferences":
            self.send({"id": msg["id"], "result": {"nativeSearchEnhancementsEnabled": False}})
        elif method == "interaction/requestPermission":
            self.send({"id": msg["id"], "result": {"decision": "allow", "reason": "bench host"}})
        else:
            self.send({"id": msg["id"], "error": {"code": -32601, "message": f"bench host does not serve {method}"}})

    def command(self, kind, sid, payload):
        """A v4 command; its ack must be `accepted`."""
        ack = self.request("v4/command", {
            "commandId": str(uuid.uuid4()), "clientId": "saipen-bench", "sessionId": sid,
            "type": kind, "payload": payload, "issuedAt": int(time.time() * 1000)}) or {}
        if ack.get("status") != "accepted":
            raise RuntimeError(f"{kind}: {ack.get('status')} {ack.get('reasonCode')} {ack.get('message')}")
        return ack

    def close(self):
        try:
            self.p.stdin.close()
        except OSError:
            pass
        try:
            self.p.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.p.kill()
            self.p.wait()
        for f in (self.frames, self.events, self.err):
            f.close()
        return self.p.returncode


def session_id(result):
    if isinstance(result, dict):
        for k in ("sessionId", "id"):
            if isinstance(result.get(k), str):
                return result[k]
        for k in ("session", "snapshot", "info"):
            sid = session_id(result.get(k))
            if sid:
                return sid
    return None


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--proj", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--prompt", required=True)
    ap.add_argument("--trust", action="store_true")
    ap.add_argument("--create", choices=["v4", "legacy"], default="v4")
    ap.add_argument("--send", choices=["v4", "legacy"], default="v4")
    ap.add_argument("--cjs", default=r"C:\saipen-test\zaicode\zcode\apps\zcode-cli\packages\cli\dist\zcode.cjs")
    ap.add_argument("--root", default=r"C:\saipen-test\zlive")
    ap.add_argument("--node", default=r"C:\saipen-test\node\node-v24.14.0-win-x64")
    ap.add_argument("--provider", default="relay")
    ap.add_argument("--model", default="deepseek/deepseek-v4.1-flash-1214-free")
    ap.add_argument("--reasoning", default="disabled", help="a level the relay model's registry entry offers")
    ap.add_argument("--quiet", type=float, default=60, help="silence after the last turn that ends the run")
    ap.add_argument("--timeout", type=float, default=1800)
    a = ap.parse_args()
    a.proj = os.path.abspath(a.proj)
    env = environment(a)
    summary = {"project": a.proj}
    if a.trust:
        summary["trust"] = trust(a, env)
    t0 = time.time()
    s = Server(a, env)
    try:
        model = {"providerId": a.provider, "modelId": a.model, "options": {"reasoningLevel": a.reasoning}}
        if a.create == "legacy":
            created = s.request("session/create", {
                "workspace": {"workspacePath": a.proj, "workspaceKey": a.proj},
                "mode": "yolo", "model": model, "persistence": "immediate"})
            sid = session_id(created)
        else:
            # The desktop's create path: a v4 createSession command (a local
            # workspace's id is its path), a draft until the first input.
            ack = s.command("createSession", None, {"workspaceId": a.proj, "config": {
                "provider": a.provider, "model": a.model, "thought": a.reasoning, "mode": "yolo"}})
            sid = session_id(ack.get("result"))
        summary["session"] = sid
        if not sid:
            raise RuntimeError("no session id from create")
        sub = s.request("session/subscribe", {"sessionId": sid, "deliveryKind": "desktop-continuous"})
        for e in (sub or {}).get("events") or []:
            s.events.write(json.dumps(e) + "\n")
        if a.send == "legacy":
            s.request("session/send", {"sessionId": sid, "content": a.prompt, "modelSelection": model})
        else:
            # The desktop's send path: a v4 sendText command.
            s.command("sendText", sid, {"text": a.prompt, "modelSelection": model, "mode": "yolo"})
        started = ended = 0
        last = time.time()
        while time.time() - t0 < a.timeout:
            msg = s.poll(2)
            if msg is not None:
                if msg.get("method") == "session/event":
                    last = time.time()
                    kind = (msg.get("params") or {}).get("type")
                    started += kind == "turn.started"
                    ended += kind in ("turn.completed", "turn.failed")
                continue
            if ended and ended >= started and time.time() - last >= a.quiet:
                break
        else:
            summary["timeout"] = True
        try:
            s.request("session/close", {"sessionId": sid}, timeout=60)
        except Exception as e:  # noqa: BLE001 - reported, the run is over anyway
            summary["close_error"] = str(e)[:300]
    except Exception as e:  # noqa: BLE001 - the summary carries it
        summary["error"] = f"{type(e).__name__}: {str(e)[:500]}"
    finally:
        summary["exit"] = s.close()
        summary["seconds"] = int(time.time() - t0)
    ev = zstream.read(a.out)
    summary.update({k: ev[k] for k in ("hooks", "stops", "turns")})
    summary["event_session"] = ev["session"]
    summary["response"] = ev["response"][:400]
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
