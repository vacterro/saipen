"""A minimal agent host: a DeepSeek model works on a project on the Windows test machine.

It speaks Claude Code's hook protocol to SAIPEN (`saipen hook claude` with the
same JSON on stdin), so SAIPEN sees an ordinary host session: SessionStart,
UserPromptSubmit, then Stop when the model ends its turn. The model acts only
through PowerShell commands run over SSH in the project directory.

  python dshost.py --project 'C:\\t\\proj' --prompt cc --label s2 [--kill-after 4]

--kill-after N ends the session after N commands with no Stop hook: a killed
process. --yield-every N ends the model's turn after every N commands, as a
model that stops early would: the Stop hook then decides whether the session
goes on. Every session starts empty: no conversation is carried over.
The provider key is read from the key file and never logged.
"""
import argparse
import base64
import json
import os
import pathlib
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

HERE = pathlib.Path(__file__).resolve().parent
HOST = os.environ.get("SAIPEN_TEST_HOST", "")  # user@machine of the Windows test machine (OpenSSH)
SSH_KEY = os.environ.get("SAIPEN_TEST_SSH_KEY", "")  # identity file, optional
LLM_URL = os.environ.get("LLM_URL", "")  # an OpenAI-compatible /v1/chat/completions URL
LLM_MODEL = os.environ.get("LLM_MODEL", "")
LLM_KEY_FILE = os.environ.get("LLM_KEY_FILE", "")  # a file holding the provider key; never logged
# saipen on the test machine, as PowerShell reads it (SAIPEN_TEST_EXE: a build under test)
EXE = os.environ.get("SAIPEN_TEST_EXE") or '"$env:USERPROFILE\\.cargo\\bin\\saipen.exe"'


def read_stream(reply):
    """Joins a server-sent stream; returns (text, finish_reason, usage)."""
    text, finish, usage = [], None, {}
    for raw in reply:
        line = raw.decode("utf-8", "replace").strip()
        if not line.startswith("data:"):
            continue
        line = line[5:].strip()
        if line == "[DONE]":
            return "".join(text), finish or "stop", usage
        data = json.loads(line)
        if data.get("error"):
            raise ValueError(str(data["error"])[:300])
        usage = data.get("usage") or usage
        for choice in data.get("choices") or []:
            text.append((choice.get("delta") or {}).get("content") or "")
            finish = choice.get("finish_reason") or finish
    return "".join(text), finish, usage
# A new terminal's PATH: the SSH service keeps the one from its own start, so
# tools installed since then would be missing (not what a user's shell sees).
PRE = ("[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false);"
       "$OutputEncoding=[Text.UTF8Encoding]::new($false);$ProgressPreference='SilentlyContinue';"
       "$env:PATH=[Environment]::GetEnvironmentVariable('PATH','Machine')+';'+[Environment]::GetEnvironmentVariable('PATH','User');\n")


def remote(host, script, timeout=600):
    """Runs a PowerShell script on the test machine (host `local`: this machine,
    no SSH); returns (exit code, output).

    Windows PowerShell 5.1 writes redirected output in the OEM code page, so
    the output travels back as base64 of UTF-8 and survives any locale."""
    data = base64.b64encode((PRE + script).encode("utf-8")).decode()
    boot = ("$s=[Console]::In.ReadToEnd();$c=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($s));"
            "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false);$global:LASTEXITCODE=0;"
            "$o=try{Invoke-Expression $c 2>&1|ForEach-Object{if($_ -is [Management.Automation.ErrorRecord]){$_.ToString()}else{$_}}"
            "|Out-String -Width 300}catch{$_.ToString()};$e=$global:LASTEXITCODE;"
            "[Console]::Out.Write('B64:'+[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes([string]$o))+':'+$e)")
    cmd = "powershell -NoProfile -NonInteractive -EncodedCommand " + base64.b64encode(boot.encode("utf-16-le")).decode()
    key = ["-i", SSH_KEY] if SSH_KEY else []
    argv = cmd.split() if host == "local" else ["ssh", *key, "-o", "BatchMode=yes", "-o", "ServerAliveInterval=30", host, cmd]
    try:
        r = subprocess.run(argv, input=data.encode(), capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, f"(timed out after {timeout} s)"
    raw = r.stdout.decode("ascii", "replace")
    m = re.search(r"B64:([A-Za-z0-9+/=]*):(-?\d*)", raw)
    if not m:
        return r.returncode or 255, (raw + r.stderr.decode("utf-8", "replace"))[-3000:]
    out = base64.b64decode(m.group(1)).decode("utf-8", "replace").replace("\r\n", "\n")
    return int(m.group(2) or 0), out


# Seconds to keep retrying an overloaded provider (backoff 5-60 s) before the
# session dies of it; the default gives up after about two minutes.
PATIENCE = float(os.environ.get("LLM_PATIENCE", "135"))


def chat(messages):
    body = json.dumps({"model": LLM_MODEL, "messages": messages, "max_tokens": 16000, "temperature": 0.2,
                       "stream": True, "reasoning_effort": "low", "stream_options": {"include_usage": True}}).encode()
    headers = {"Content-Type": "application/json", "User-Agent": "saipen-test-host/1.0",
               "Authorization": "Bearer " + pathlib.Path(LLM_KEY_FILE).read_text(encoding="ascii").strip()}
    reason = ""
    start = time.time()
    for turn in range(10_000):
        if turn:
            if time.time() - start > PATIENCE:
                break
            time.sleep(min(5 * 2 ** (turn - 1), 60))
        try:
            req = urllib.request.Request(LLM_URL, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=240) as reply:
                answer, finish, usage = read_stream(reply)
            if finish and answer.strip():
                return answer, usage
            reason = f"empty or broken answer (finish {finish})"
        except urllib.error.HTTPError as e:
            reason = f"HTTP {e.code}"
            if not (e.code in (408, 409, 425, 429) or e.code >= 500):
                break
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, KeyError, IndexError, TypeError) as e:
            reason = f"{type(e).__name__}: {e}"
    raise RuntimeError(f"provider failed: {reason}")


SYSTEM = """You are an autonomous software engineering agent in a host session on a Windows 11 machine.
You act only through PowerShell. Each reply holds exactly one of:
- one fenced block ```powershell ... ``` : the host runs it in the project directory and shows you its output;
- a line `END_TURN: <one-line summary>` when you stop your turn (the operator may answer).
Python 3 is `python`; Git is `git`. Keep commands small and check their output.
Never write outside the project directory. Your conversation is not saved: what must survive a
restart lives in the project (files, and SAIPEN's memory when the project uses it)."""


def main():
    a = argparse.ArgumentParser()
    a.add_argument("--host", default=HOST)
    a.add_argument("--project", required=True)
    a.add_argument("--saipen", default=EXE, help="saipen on the test machine, as PowerShell reads it")
    a.add_argument("--prompt", default="cc")
    a.add_argument("--label", default="s")
    a.add_argument("--max-steps", type=int, default=40)
    a.add_argument("--kill-after", type=int, default=0)
    a.add_argument("--kill-at-start", action="store_true", help="killed right after the prompt reached the hooks, before any model call")
    a.add_argument("--stop-rounds", type=int, default=4)
    a.add_argument("--yield-every", type=int, default=0, help="end the model's turn after every N commands, as a model that stops early")
    a.add_argument("--fail-provider-after", type=int, default=0, help="simulate the provider dying after N calls")
    a.add_argument("--log", default=str(HERE / "sessions.jsonl"))
    a.add_argument("--model", default="", help="the model for this session (default LLM_MODEL)")
    o = a.parse_args()
    global LLM_MODEL
    LLM_MODEL = o.model or LLM_MODEL
    sid = str(uuid.uuid4())
    proj = o.project
    log = open(o.log, "a", encoding="utf-8")

    def note(kind, **kv):
        log.write(json.dumps({"t": time.strftime("%H:%M:%S"), "label": o.label, "session": sid[:8], "kind": kind, **kv},
                             ensure_ascii=False) + "\n")
        log.flush()

    def hook(event, **extra):
        if not o.saipen:
            return {}
        payload = json.dumps({"session_id": sid, "cwd": proj, "hook_event_name": event, **extra}, ensure_ascii=False)
        code, out = remote(o.host, f"$j = @'\n{payload}\n'@\n$j | & {o.saipen} hook claude")
        note("hook", event=event, code=code, out=out[:4000])
        out = out.strip()
        try:
            return json.loads(out[out.index("{"):]) if "{" in out else {}
        except ValueError:
            return {}

    t0 = time.time()
    start = hook("SessionStart", source="startup")
    context = (start.get("hookSpecificOutput") or {}).get("additionalContext", "")
    system = SYSTEM + (f"\n\nSessionStart hook additional context:\n{context}" if context else "")
    submit = hook("UserPromptSubmit", prompt=o.prompt)
    extra = (submit.get("hookSpecificOutput") or {}).get("additionalContext", "")
    user = o.prompt + (f"\n\n<system-reminder>\nUserPromptSubmit hook additional context:\n{extra}\n</system-reminder>" if extra else "")
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    note("start", prompt=o.prompt, model=LLM_MODEL, context_chars=len(context), submit_chars=len(extra))
    if o.kill_at_start:
        note("killed", why="process killed before the first model call", steps=0)
        note("done", outcome="killed", steps=0, calls=0, stops=0, secs=round(time.time() - t0))
        print(f"{o.label}: killed before the first model call")
        return
    steps = calls = stops = since = 0
    tok_in = tok_out = prose = 0
    last = ""
    outcome = "max-steps"
    while steps < o.max_steps:
        if o.fail_provider_after and calls >= o.fail_provider_after:
            outcome = "provider-failure"
            note("killed", why="simulated provider failure", steps=steps)
            break
        try:
            answer, usage = chat(messages)
        except RuntimeError as e:
            outcome = "provider-failure"
            note("killed", why=str(e), steps=steps)
            break
        calls += 1
        tok_in += usage.get("prompt_tokens") or 0
        tok_out += usage.get("completion_tokens") or 0
        last = answer
        # What the user would read: the reply without its command blocks.
        prose += len(re.sub(r"```.*?```", "", answer, flags=re.S).strip())
        messages.append({"role": "assistant", "content": answer})
        # A fenced block, or the model's own tool-call markup (DeepSeek writes
        # `<｜DSML｜ parameter name="command" ...>...</｜DSML｜ parameter>`).
        m = (re.search(r"```(?:powershell|ps1|pwsh|ps)?\s*\n(.*?)```", answer, re.S)
             or re.search(r'parameter name="command"[^>]*>(.*?)</[^>]*parameter>', answer, re.S))
        if m:
            steps += 1
            cmd = m.group(1).strip()
            # Like Claude Code, the session's commands carry its id.
            code, out = remote(o.host, f"$env:CLAUDE_CODE_SESSION_ID = '{sid}'\nSet-Location -LiteralPath '{proj}'\n{cmd}")
            note("step", n=steps, cmd=cmd[:1500], code=code, out=out[:1500])
            if len(out) > 8000:
                out = out[:4000] + "\n...(cut)...\n" + out[-3000:]
            messages.append({"role": "user", "content": f"exit {code}\n{out}"})
            if o.kill_after and steps >= o.kill_after:
                outcome = "killed"
                note("killed", why=f"process killed after {steps} commands", steps=steps)
                break
            since += 1
            if not (o.yield_every and since >= o.yield_every):
                continue
            note("end_turn", text=f"(host) the turn ends after {since} commands, as a model that stops early", forced=True)
        else:
            end = re.search(r"END_TURN:\s*(.*)", answer)
            note("end_turn", text=(end.group(1) if end else answer)[:600])
        since = 0
        decision = hook("Stop", stop_hook_active=stops > 0)
        if decision.get("decision") == "block" and stops < o.stop_rounds:
            stops += 1
            messages.append({"role": "user", "content": f"Stop hook feedback:\n{decision.get('reason', '')}"})
            continue
        outcome = "ended" + (f" ({decision['systemMessage'][:120]})" if decision.get("systemMessage") else "")
        break
    note("done", outcome=outcome, steps=steps, calls=calls, stops=stops, secs=round(time.time() - t0),
         tokens_in=tok_in, tokens_out=tok_out, prose_chars=prose, last_reply=last[-1500:])
    print(f"{o.label}: {outcome}; {steps} commands, {calls} model calls, {stops} stop rounds, {round(time.time() - t0)} s")


if __name__ == "__main__":
    main()
