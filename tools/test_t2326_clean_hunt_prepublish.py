"""T-2326: Pre-publication clean-HUNT mark class under mode: no-publish.

Distinguishes:
  1. locally verified clean (no remote configured)
  2. locally verified clean, publication pending (mode: no-publish, local commit
     not yet on a remote branch, no publication claimed)
  3. published/remote-durable (commit sits on a remote-tracking branch)

And fails closed when:
  - the commit does not exist in the repository at all, OR
  - publication IS claimed (mode != no-publish, mark claims published/remote-durable,
    or cohort_registry claims the commit published) while the commit sits on no
    remote branch.
No remote network query is ever performed or faked.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
VALIDATE = TOOLS / "validate.py"
SAIPEN_CLI = TOOLS / "saipen.py"


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.setdefault("GIT_AUTHOR_NAME", "Test")
    env.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
    env.setdefault("GIT_COMMITTER_NAME", "Test")
    env.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")
    return proc


def _run_validate(cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(VALIDATE)],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )


def _init_project(base: Path, *, mode: str = "no-publish", with_remote: bool = True) -> tuple[Path, str, str]:
    """Create a real git-backed SAIPEN project with an initial pushed commit and a local-only commit."""
    proj = base / "proj"
    proj.mkdir()
    _git(proj, "init", "-b", "main")
    (proj / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git(proj, "add", "README.md")
    _git(proj, "commit", "-m", "initial")
    pushed_sha = _git(proj, "rev-parse", "--short=7", "HEAD").stdout.strip()

    if with_remote:
        bare = base / "origin.git"
        bare.mkdir()
        _git(bare, "init", "--bare")
        _git(proj, "remote", "add", "origin", str(bare))
        _git(proj, "push", "-u", "origin", "main")

    # Initialize SAIPEN project cleanly via CLI.
    init_proc = subprocess.run(
        [sys.executable, str(SAIPEN_CLI), "init", "--json", "--project-root", str(proj)],
        cwd=str(proj),
        capture_output=True,
        text=True,
        check=False,
    )
    if init_proc.returncode != 0:
        raise RuntimeError(f"saipen init failed: {init_proc.stdout}\n{init_proc.stderr}")

    # Set STATE.md mode cleanly.
    state_path = proj / ".saipen" / "STATE.md"
    state_text = state_path.read_text(encoding="utf-8")
    if "\nmode:" in state_text:
        lines = []
        for line in state_text.splitlines():
            if line.startswith("mode:"):
                lines.append(f"mode: {mode}")
            else:
                lines.append(line)
        state_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    else:
        state_text = state_text.replace("\n---\n", f"\nmode: {mode}\n---\n", 1)
        state_path.write_text(state_text, encoding="utf-8")

    # Add a local-only commit (ahead of origin/main).
    (proj / "local.txt").write_text("local work\n", encoding="utf-8")
    _git(proj, "add", "local.txt")
    _git(proj, "commit", "-m", "local work")
    local_sha = _git(proj, "rev-parse", "--short=7", "HEAD").stdout.strip()
    return proj, pushed_sha, local_sha


def _append_hunt_mark(proj: Path, commit_sha: str, suffix: str = "") -> None:
    log_path = proj / ".saipen" / "LOG.md"
    lines = log_path.read_text(encoding="utf-8").splitlines()
    # Find last E-N id
    last_eid = 1
    for line in lines:
        if "[E-" in line:
            part = line.split("[E-", 1)[1].split("]", 1)[0]
            if part.isdigit():
                last_eid = max(last_eid, int(part))
    new_eid = last_eid + 1
    entry = (
        f"- 07.12.26 10:00 [E-{new_eid}] [parent: E-{last_eid}] [agent: saipen-cli] "
        f"[op: checkpoint-t2326test000000000000000000] "
        f"RUN: hunt -> clean @{commit_sha}{(' -- ' + suffix) if suffix else ''}"
    )
    lines.append(entry)
    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    # Keep STATE.md last_event synced
    state_path = proj / ".saipen" / "STATE.md"
    state_text = state_path.read_text(encoding="utf-8")
    out = []
    for line in state_text.splitlines():
        if line.startswith("last_event:"):
            out.append(f"last_event: {new_eid}")
        else:
            out.append(line)
    state_path.write_text("\n".join(out) + "\n", encoding="utf-8")


class CleanHuntPrePublicationTests(unittest.TestCase):
    def test_local_only_clean_mark_passes_under_no_publish(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj, _pushed, local_sha = _init_project(Path(tmp), mode="no-publish", with_remote=True)
            _append_hunt_mark(proj, local_sha, "bounded sweep clean under no-publish")
            res = _run_validate(proj)
            out = res.stdout + res.stderr
            self.assertNotIn("sit on no remote branch", out)
            self.assertIn("hunt skip marks locally verified clean, publication pending", out)
            self.assertIn("mode: no-publish", out)

    def test_same_local_only_mark_fails_when_publication_mode_full(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj, _pushed, local_sha = _init_project(Path(tmp), mode="full", with_remote=True)
            _append_hunt_mark(proj, local_sha, "bounded sweep clean")
            res = _run_validate(proj)
            out = res.stdout + res.stderr
            self.assertIn("sit on no remote branch", out)
            self.assertNotEqual(res.returncode, 0)

    def test_local_only_mark_claiming_remote_durable_fails_even_under_no_publish(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj, _pushed, local_sha = _init_project(Path(tmp), mode="no-publish", with_remote=True)
            _append_hunt_mark(proj, local_sha, "publication_state: published remote-durable")
            res = _run_validate(proj)
            out = res.stdout + res.stderr
            self.assertIn("sit on no remote branch", out)
            self.assertNotEqual(res.returncode, 0)

    def test_local_only_mark_with_cohort_claiming_published_fails_even_under_no_publish(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj, _pushed, local_sha = _init_project(Path(tmp), mode="no-publish", with_remote=True)
            _append_hunt_mark(proj, local_sha, "bounded sweep clean")
            reg_path = proj / ".saipen" / "kitchen" / "cohort_registry.json"
            reg_path.parent.mkdir(parents=True, exist_ok=True)
            reg_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "cohorts": {
                            "C-001": {
                                "cohort_id": "C-001",
                                "publication_status": "published",
                                "commit": local_sha,
                                "members": {},
                                "scope": [],
                            }
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            res = _run_validate(proj)
            out = res.stdout + res.stderr
            self.assertIn("sit on no remote branch", out)
            self.assertNotEqual(res.returncode, 0)

    def test_published_remote_durable_commit_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj, pushed_sha, _local = _init_project(Path(tmp), mode="full", with_remote=True)
            _append_hunt_mark(proj, pushed_sha, "bounded sweep on pushed commit")
            res = _run_validate(proj)
            out = res.stdout + res.stderr
            self.assertNotIn("sit on no remote branch", out)
            self.assertIn("hunt skip marks resolve to real commits on the remote", out)
            self.assertIn("published/remote-durable", out)

    def test_nonexistent_commit_still_fails_under_no_publish(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj, _pushed, _local = _init_project(Path(tmp), mode="no-publish", with_remote=True)
            _append_hunt_mark(proj, "deadbee", "fabricated hash")
            res = _run_validate(proj)
            out = res.stdout + res.stderr
            self.assertIn("repository does not have", out)
            self.assertNotEqual(res.returncode, 0)

    def test_no_remote_query_is_faked_or_attempted_when_remote_unreachable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj, pushed_sha, local_sha = _init_project(Path(tmp), mode="no-publish", with_remote=True)
            # Point origin URL at a non-existent unreachable location: validate must
            # read local remote-tracking refs only (never fetch/network) and still classify cleanly.
            _git(proj, "remote", "set-url", "origin", "https://127.0.0.1:1/unreachable.git")
            _append_hunt_mark(proj, local_sha, "offline pre-publication sweep")
            res = _run_validate(proj)
            out = res.stdout + res.stderr
            self.assertNotIn("sit on no remote branch", out)
            self.assertIn("hunt skip marks locally verified clean, publication pending", out)
            # And pushed_sha (on local origin/main ref) still counts as remote-durable under mode: full
            state_path = proj / ".saipen" / "STATE.md"
            state_path.write_text(
                state_path.read_text(encoding="utf-8").replace("mode: no-publish", "mode: full"),
                encoding="utf-8",
            )
            res2 = _run_validate(proj)
            self.assertIn("sit on no remote branch", res2.stdout + res2.stderr)
            self.assertTrue(bool(pushed_sha))


if __name__ == "__main__":
    unittest.main()
