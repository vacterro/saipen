"""T-2206: Harden HTTP/URL boundaries against file:// SSRF & OOM, plus final wait bounds.

Closes remaining attack/hang surfaces found across `tools/saipen_engine/` and `tools/ci_status.py`:
1. `gpu._http`: previously called `urllib.request.urlopen` on `.saipen/cache/gpu/config.json`
   `endpoint` without scheme validation (`file://` SSRF) and with unbounded `response.read()`.
2. `ci_status.fetch_json`, `ci_status.remote_slug`, `ci_status.git`: previously allowed
   `file://` URLs, unbounded `resp.read()`, spoofed `https://evil.example/github.com/o/r`
   remotes, and unbounded `git` subprocess calls inside pre-commit hooks.
3. `host_dispatch.dispatch_next_turn`: previously called unbounded `resp.read()` on HTTP
   dispatch responses.
4. `worker._run_generation`: eliminated the final unbounded `proc.wait()` in `tools/saipen_engine/`.
"""

from __future__ import annotations

import ast
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
ENGINE_DIR = TOOLS / "saipen_engine"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import ci_status  # noqa: E402
from saipen_engine import gpu, host_dispatch, worker  # noqa: E402
from test_hermetic_env import force_rmtree  # noqa: E402


class _FakeHttpResp:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self._buf = io.BytesIO(body)
        self.status = status
        self.read_limits: list[int | None] = []

    def read(self, amt: int | None = None) -> bytes:
        self.read_limits.append(amt)
        return self._buf.read() if amt is None else self._buf.read(amt)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class HttpSsrfAndWaitBoundsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="t2206-http-bounds-")).resolve()
        self.addCleanup(force_rmtree, self.base)

    def test_ast_zero_unbounded_wait_or_communicate_calls_in_engine(self) -> None:
        offenders: list[str] = []
        for mod_path in sorted(ENGINE_DIR.glob("*.py")):
            tree = ast.parse(mod_path.read_text(encoding="utf-8"), filename=str(mod_path))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in ("wait", "communicate")
                ):
                    kws = {k.arg for k in node.keywords}
                    if "timeout" not in kws and not node.args:
                        offenders.append(f"{mod_path.name}:{node.lineno}")
        self.assertEqual(offenders, [], f"Unbounded .wait()/.communicate() calls: {offenders}")

    def test_gpu_http_refuses_file_scheme_and_oversize_response(self) -> None:
        with mock.patch.object(
            gpu.urllib.request, "urlopen", side_effect=AssertionError("must never open file://")
        ):
            with self.assertRaisesRegex(ValueError, "unsupported GPU endpoint scheme"):
                gpu._http("file:///etc/passwd", "/api/tags", None, 2.0)
            probed = gpu.probe_backend({"endpoint": "file:///C:/Windows/win.ini"}, timeout=1.0)
            self.assertEqual(probed, {"up": False, "models": []})

        oversize = _FakeHttpResp(b"x" * 64)
        with mock.patch.object(gpu, "MAX_HTTP_RESPONSE_BYTES", 16), mock.patch.object(
            gpu.urllib.request, "urlopen", return_value=oversize
        ):
            with self.assertRaisesRegex(ValueError, "exceeded byte limit"):
                gpu._http("http://127.0.0.1:11434", "/api/tags", None, 2.0)
        self.assertEqual(oversize.read_limits, [17])

    def test_ci_status_fetch_json_refuses_file_scheme_and_oversize_response(self) -> None:
        with mock.patch.object(
            ci_status.urllib.request,
            "urlopen",
            side_effect=AssertionError("must never open file://"),
        ):
            with self.assertRaisesRegex(ValueError, "unsupported CI status URL scheme"):
                ci_status.fetch_json("file:///etc/passwd")

        oversize = _FakeHttpResp(b"y" * 64)
        with mock.patch.object(ci_status, "MAX_RESPONSE_BYTES", 16), mock.patch.object(
            ci_status.urllib.request, "urlopen", return_value=oversize
        ):
            with self.assertRaisesRegex(ValueError, "exceeded byte limit"):
                ci_status.fetch_json("https://api.github.com/repos/o/r/actions/runs")
        self.assertEqual(oversize.read_limits, [17])

    def test_ci_status_remote_slug_rejects_spoofed_host_and_bounds_git_timeout(self) -> None:
        with mock.patch.object(ci_status, "git", return_value="https://evil.example/github.com/o/r"):
            self.assertIsNone(ci_status.remote_slug())
        with mock.patch.object(ci_status, "git", return_value="file:///github.com/o/r"):
            self.assertIsNone(ci_status.remote_slug())
        with mock.patch.object(
            ci_status, "git", return_value="https://user:secret@github.com/owner/repo.git"
        ):
            self.assertEqual(ci_status.remote_slug(), "owner/repo")
        with mock.patch.object(ci_status, "git", return_value="git@github.com:owner/repo.git"):
            self.assertEqual(ci_status.remote_slug(), "owner/repo")

        seen_kwargs: list[dict] = []

        def fake_run(cmd, **kwargs):
            seen_kwargs.append(kwargs)
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 0))

        with mock.patch.object(ci_status.subprocess, "run", side_effect=fake_run):
            self.assertEqual(ci_status.git("status"), "")
        self.assertEqual(len(seen_kwargs), 1)
        self.assertGreater(seen_kwargs[0].get("timeout", 0), 0)

    def test_host_dispatch_bounds_http_response_read(self) -> None:
        root = self.base / "proj"
        (root / ".saipen").mkdir(parents=True)
        (root / ".saipen" / "STATE.md").write_text("---\nphase: BUILD\ntask: T-1\n---\n", encoding="utf-8")
        oversize_payload = json.dumps({"ok": True, "pad": "z" * 128}).encode("utf-8")
        fake_resp = _FakeHttpResp(oversize_payload, status=200)
        payload = host_dispatch.build_dispatch_payload(
            root,
            campaign_id="CAMP-T2206-OVERSIZE",
            worker_generation=1,
            iteration_id=1,
        )
        with mock.patch.dict(
            "os.environ", {"HOST_DISPATCH_ENDPOINT": "http://127.0.0.1:9/dispatch"}, clear=False
        ), mock.patch.object(host_dispatch, "MAX_DISPATCH_RESPONSE_BYTES", 32), mock.patch.object(
            host_dispatch.urllib.request, "urlopen", return_value=fake_resp
        ):
            res = host_dispatch.dispatch_next_turn(root, payload, print_advisory=False)
        self.assertEqual(fake_resp.read_limits, [33])
        # Oversized body is not parsed as an accepted receipt -> fail closed.
        self.assertFalse(res.get("ok"), res)


if __name__ == "__main__":
    unittest.main(verbosity=2)
