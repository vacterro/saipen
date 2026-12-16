#!/usr/bin/env python3
"""Local OpenAI-compatible relay for the test machine.

The test machine runs a real host (ZAICODE) against `http://127.0.0.1:<port>/v1`
through an ssh reverse tunnel; this relay, on the dev machine, adds the real
API key and forwards to the upstream endpoint. The key never leaves this
machine: not in the host's config, not in a log, not on the test machine.

    python llmproxy.py --port 18080 --upstream https://api.tokenrouter.com/v1 \
        --key-file ~/.claude/secrets/tokenrouter.key --log proxy.log
    ssh -N -R 18080:127.0.0.1:18080 user@test-machine

Every request is logged as one line: time, method, path, model, status,
bytes, seconds. Bodies and headers are never logged.
"""
import argparse
import http.client
import json
import ssl
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOP = {"connection", "keep-alive", "transfer-encoding", "content-length", "host",
       "authorization", "proxy-authorization", "te", "trailer", "upgrade"}


def make_handler(upstream, key, log):
    base = urllib.parse.urlsplit(upstream.rstrip("/"))
    lock = threading.Lock()

    def note(line):
        with lock:
            log.write(line + "\n")
            log.flush()

    class Relay(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def relay(self):
            t0 = time.time()
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n else None
            model = ""
            if body:
                try:
                    model = json.loads(body).get("model", "")
                except Exception:
                    model = "?"
            path = self.path
            if not path.startswith("/v1"):
                self.send_error(404)
                return
            target = base.path + path[len("/v1"):]
            headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
            headers["Authorization"] = "Bearer " + key
            headers["Host"] = base.netloc
            if body is not None:
                headers["Content-Length"] = str(len(body))
            status, sent = 0, 0
            try:
                conn = http.client.HTTPSConnection(base.netloc, timeout=600,
                                                   context=ssl.create_default_context())
                conn.request(self.command, target, body=body, headers=headers)
                resp = conn.getresponse()
                status = resp.status
                self.send_response(resp.status, resp.reason)
                for k, v in resp.getheaders():
                    if k.lower() not in HOP:
                        self.send_header(k, v)
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("Connection", "close")
                self.end_headers()
                while True:
                    chunk = resp.read1(65536)
                    if not chunk:
                        break
                    sent += len(chunk)
                    self.wfile.write(b"%x\r\n" % len(chunk) + chunk + b"\r\n")
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
                conn.close()
            except Exception as e:  # upstream or client failure: one line, no secrets
                note(f"{time.strftime('%H:%M:%S')} {self.command} {path} {model} ERROR {type(e).__name__}")
                if not status:
                    try:
                        self.send_error(502)
                    except Exception:
                        pass
                return
            note(f"{time.strftime('%H:%M:%S')} {self.command} {path} {model} {status} {sent}B {time.time() - t0:.1f}s")

        do_POST = relay
        do_GET = relay

    return Relay


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=18080)
    ap.add_argument("--upstream", required=True)
    ap.add_argument("--key-file", required=True)
    ap.add_argument("--log", required=True)
    a = ap.parse_args()
    with open(a.key_file, encoding="utf-8") as f:
        key = f.read().strip()
    if not key:
        sys.exit("empty key file")
    log = open(a.log, "a", encoding="utf-8")
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), make_handler(a.upstream, key, log))
    print(f"relay on 127.0.0.1:{a.port} -> {a.upstream}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
