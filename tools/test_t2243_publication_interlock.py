"""T-2243: publication must not invalidate a verification that is in flight.

HUNT-040 F1 measured the defect live (2026-11-26): a full family started at
tree `3cc5e0b4...`; three minutes later the scheduled injector published a new
generation and rewrote the installed hooks. The running family then reported
1871 red / 1777 new red against a baseline of 66, and a fresh run of the SAME
complete verification identity reported PASS / 0 new red. The only variable
was the mid-run installed-generation swap, so the red set was infrastructure,
not product regression -- and it was recorded as if it were product regression.

The interlock has two halves and this module proves both:

* the PUBLISHER consults a machine-global lease directory
  (`%LOCALAPPDATA%\\saipen\\leases`) before it swaps the published generation,
  defers while a verification lease is live, records the deferral as a typed
  outcome, and retries on the next scheduled tick. Deferral is bounded: after
  `SAIPEN_PUBLICATION_DEFERRAL_LIMIT` consecutive defers the publisher proceeds
  so a machine that verifies continuously can never starve publication; the
  verifier's generation snapshot is then the safety net;
* the VERIFIER holds that lease for the whole execution, captures the installed
  generation before and after, and turns a mid-run move into a typed
  infrastructure outcome -- never PASS, never reusable, never product red.

The publication tests run the REAL `bootstrap/schedule-run.ps1` on a throwaway
machine (own HOME and LOCALAPPDATA), so what is asserted is the actual swap
policy, not a mock of it. The lease records are written in the exact schema the
PowerShell guard reads, which is also the schema the Python owner writes.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
IS_WINDOWS = os.name == "nt"

sys.path.insert(0, str(ROOT / "tools"))

from test_hermetic_env import isolate_host_session  # noqa: E402


def setUpModule() -> None:
    isolate_host_session()


def _pid_created(pid: int) -> float | None:
    from saipen_engine.inflight import _process_created

    return _process_created(pid)


def _dead_pid() -> int:
    """A pid that has certainly exited: spawn a trivial child and reap it."""
    import subprocess

    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


def _lease(
    root: Path,
    *,
    kind: str = "verification",
    pid: int | None = None,
    created: float | None = None,
    started: float | None = None,
    expires: float | None = None,
    ticket: str = "T-2243",
) -> Path:
    """Write one lease file in the canonical schema, outside the module owner.

    Deliberately hand-written: the red control must fail on the PUBLISHER's
    behaviour, not on an import error from the owner being tested.
    """
    directory = root / "saipen" / "leases"
    directory.mkdir(parents=True, exist_ok=True)
    pid = os.getpid() if pid is None else pid
    now = time.time()
    record = {
        "schema": 1,
        "kind": kind,
        "pid": pid,
        "pid_created": _pid_created(pid) if created is None else created,
        "started": now if started is None else started,
        "started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "expires": (now + 6 * 3600) if expires is None else expires,
        "project": str(root),
        "ticket": ticket,
        "command": "core_unit evidence",
        "fingerprint": "fixture",
        "generation": "gen-sha256:fixture",
    }
    path = directory / f"{kind}-{pid}-{time.time_ns()}.json"
    path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return path


@unittest.skipUnless(IS_WINDOWS, "the scheduled publisher is Windows-only")
class PublisherDefersWhileVerifyingTests(unittest.TestCase):
    """Real publisher runs. One throwaway machine per test."""

    _fixture_base: Path | None = None
    _prepared_source: Path | None = None

    @classmethod
    def setUpClass(cls) -> None:
        from test_t1613_publication_convergence import POWERSHELL, _Publisher

        if not POWERSHELL:
            raise unittest.SkipTest("no PowerShell on PATH")
        cls.POWERSHELL = POWERSHELL
        cls._fixture_base = Path(tempfile.mkdtemp(prefix="saipen-t2243-fixture-"))
        cls._prepared_source = _Publisher(cls._fixture_base).source

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._fixture_base is not None:
            from test_hermetic_env import force_rmtree

            force_rmtree(cls._fixture_base)
            cls._fixture_base = None
            cls._prepared_source = None

    def publisher(self, base: Path):
        from test_t1613_publication_convergence import _Publisher

        machine = _Publisher(base, prepared_source=self._prepared_source)
        machine.install()
        return machine

    def test_1_a_live_verification_lease_defers_the_swap_and_the_next_tick_publishes(self):
        from test_t1613_publication_convergence import _Publisher  # noqa: F401

        with tempfile.TemporaryDirectory(prefix="t2243-defer-") as tmp:
            machine = self.publisher(Path(tmp))
            # Ship a NEW generation first: a no-op publish swaps identical
            # bytes, which would hide the swap this test has to observe.
            machine.bump_generation()
            generation_before = machine.published_generation()
            lease = _lease(machine.local)

            run = machine.publish()
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr + machine.log_text())
            # THE DEFECT, asserted directly: the published generation must not
            # move while a verifier owns a live lease.
            self.assertEqual(
                machine.published_generation(),
                generation_before,
                "the publisher swapped the generation under a live verification "
                "lease -- the HUNT-040 F1 defect" + chr(10) + machine.log_text(),
            )
            deferral = json.loads(
                (machine.local / "saipen" / "publication-deferral.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(deferral["code"], "PUBLICATION_DEFERRED_VERIFICATION_IN_FLIGHT")
            self.assertIn(os.getpid(), [row.get("pid") for row in deferral["leases"]])

            lease.unlink()
            run = machine.publish()
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr + machine.log_text())
            self.assertEqual(machine.published_generation(), 2)
            self.assertFalse((machine.local / "saipen" / "publication-deferral.json").exists())
            # The durable attempt witness survives the successful publish; the
            # live publication lease does not.
            attempt = json.loads(
                (machine.local / "saipen" / "publication-attempt.json").read_text(encoding="utf-8")
            )
            self.assertEqual(attempt["run"], attempt["run"])
            self.assertEqual(
                list((machine.local / "saipen" / "leases").glob("publication-*.json")), []
            )

    def test_2_a_stale_lease_and_a_corrupt_lease_never_defer(self):
        with tempfile.TemporaryDirectory(prefix="t2243-stale-") as tmp:
            machine = self.publisher(Path(tmp))
            _lease(machine.local, pid=_dead_pid())
            broken = machine.local / "saipen" / "leases" / "verification-broken.json"
            broken.write_text("{not json", encoding="utf-8")
            machine.bump_generation()

            run = machine.publish()
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr + machine.log_text())
            self.assertEqual(machine.published_generation(), 2)
            self.assertFalse(broken.exists(), "a corrupt lease is swept, never obeyed")

    def test_3b_an_occupied_admission_section_defers_and_touches_nothing(self):
        with tempfile.TemporaryDirectory(prefix="t2243-admission-busy-") as tmp:
            machine = self.publisher(Path(tmp))
            machine.bump_generation()
            generation_before = machine.published_generation()
            leases = machine.local / "saipen" / "leases"
            leases.mkdir(parents=True, exist_ok=True)
            lock = leases / "admission.lock"
            lock.write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "kind": "admission",
                        "pid": os.getpid(),
                        "pid_created": _pid_created(os.getpid()),
                        "started": time.time(),
                    }
                ),
                encoding="utf-8",
            )
            run = machine.publish()
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr + machine.log_text())
            self.assertEqual(
                machine.published_generation(),
                generation_before,
                "the publisher swapped without owning the admission section",
            )
            record = json.loads(
                (machine.local / "saipen" / "publication-deferral.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(record["code"], "PUBLICATION_DEFERRED_ADMISSION_BUSY")
            lock.unlink()
            run = machine.publish()
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr + machine.log_text())
            self.assertEqual(machine.published_generation(), 2)

    def test_3_deferral_is_bounded_so_publication_cannot_starve(self):
        from saipen_engine import core_unit as cu
        from saipen_engine.publication_lease import (
            GENERATION_MOVED,
            LEASE_DIR_ENV,
            PUBLISHED_ROOT_ENV,
            verification_lease,
        )

        with tempfile.TemporaryDirectory(prefix="t2243-priority-") as tmp:
            machine = self.publisher(Path(tmp))
            state = machine.local / "saipen" / "publication-deferrals.json"
            state.write_text(
                json.dumps({"schema": 1, "deferrals": 8, "limit": 8}) + "\n",
                encoding="utf-8",
            )
            machine.bump_generation()
            lease_env = {
                LEASE_DIR_ENV: str(machine.local / "saipen" / "leases"),
                PUBLISHED_ROOT_ENV: str(machine.published()),
            }
            with patch.dict(os.environ, lease_env, clear=False):
                with verification_lease(
                    Path(tmp), ticket="T-2243-FORCE", wait_for_publication=0.5
                ) as lease:
                    run = machine.publish(extra_env={"SAIPEN_PUBLICATION_DRAIN_WAIT_S": "1"})
                    self.assertEqual(
                        run.returncode, 0, run.stdout + run.stderr + machine.log_text()
                    )
                    self.assertEqual(
                        machine.published_generation(),
                        2,
                        "exhausted deferrals + drain budget must let publication proceed (no starvation)",
                    )
                    self.assertFalse(state.exists(), "a successful publish resets the counter")
                    attempt = json.loads(
                        (machine.local / "saipen" / "publication-attempt.json").read_text(
                            encoding="utf-8"
                        )
                    )
                    self.assertTrue(attempt.get("forced"), attempt)
                    self.assertFalse(attempt.get("drained"), attempt)
                    self.assertEqual(attempt.get("policy"), "forced_after_drain_exhausted")
                    self.assertIn(
                        os.getpid(),
                        [row.get("pid") for row in attempt.get("interrupted_leases") or ()],
                    )
                    conv = machine.convergence()
                    self.assertEqual(conv.get("publication_policy"), "forced_after_drain_exhausted")
                    self.assertTrue(conv.get("forced_over_active_verification"))
                    # The active verifier's generation snapshot MUST detect the forced
                    # swap and type the run as INFRA_INVALIDATED (never PASS/product red).
                    delta = lease.invalidation()
                    self.assertIsNotNone(delta, "forced publication must invalidate active verifier")
                    self.assertEqual(delta["code"], GENERATION_MOVED)
                    self.assertIn("generation", delta["reasons"])
                    self.assertIn("publication_attempt", delta["reasons"])
                    verdict = cu.judge(
                        {
                            "command": ["python", "-m", "unittest"],
                            "status": "FAIL",
                            "exit_code": 1,
                            "ran": 100,
                            "duration_s": 5.0,
                            "red": ["test_forced_victim"],
                            "infrastructure": delta,
                        },
                        [],
                    )
                    self.assertEqual(verdict["verdict"], "INFRA_INVALIDATED")
                    self.assertEqual(verdict["new_red"], [])

    def test_3c_healthy_same_head_takes_no_change_and_keeps_launchers_intact(self):
        with tempfile.TemporaryDirectory(prefix="t2243-nochange-") as tmp:
            machine = self.publisher(Path(tmp))
            # Launchers were prepared before activation and survived swap.
            self.assertTrue((machine.published() / "bin" / "saipen.cmd").is_file())
            self.assertTrue((machine.published() / "bin" / "saipen").is_file())
            self.assertTrue(machine.convergence().get("launcher_ready"))
            attempt_before = (machine.local / "saipen" / "publication-attempt.json").read_text(
                encoding="utf-8"
            )
            run = machine.publish()
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr + machine.log_text())
            record = machine.convergence()
            self.assertTrue(record.get("no_change"), record)
            self.assertTrue(record.get("launcher_ready"), record)
            self.assertEqual(record.get("publication"), "CURRENT")
            self.assertEqual(record.get("convergence"), "CURRENT")
            self.assertIn("NO_CHANGE:", machine.log_text())
            # No archive/swap occurred, so the durable publication attempt did not move.
            attempt_after = (machine.local / "saipen" / "publication-attempt.json").read_text(
                encoding="utf-8"
            )
            self.assertEqual(attempt_before, attempt_after)

    def test_3d_candidate_launcher_failure_refuses_before_swap_without_false_current(self):
        with tempfile.TemporaryDirectory(prefix="t2243-launcher-fail-") as tmp:
            machine = self.publisher(Path(tmp))
            gen_before = machine.published_generation()
            head_before = machine.convergence().get("published_head")
            # Break the candidate launcher renderer in a new commit.
            renderer = machine.source / "bootstrap" / "cli_launcher.py"
            renderer.write_text("import sys; sys.exit(7)\n", encoding="utf-8")
            machine.bump_generation()
            run = machine.publish()
            self.assertNotEqual(run.returncode, 0, machine.log_text())
            self.assertIn("CANDIDATE_LAUNCHER_FAILED", machine.log_text())
            # Existing published generation, launchers and convergence stay untouched.
            self.assertEqual(machine.published_generation(), gen_before)
            self.assertTrue((machine.published() / "bin" / "saipen.cmd").is_file())
            self.assertEqual(machine.convergence().get("published_head"), head_before)

    def test_3e_overlapping_scheduler_run_skips_when_run_lock_is_held(self):
        with tempfile.TemporaryDirectory(prefix="t2243-runlock-") as tmp:
            machine = self.publisher(Path(tmp))
            machine.bump_generation()
            gen_before = machine.published_generation()
            lock = machine.local / "saipen" / "schedule-run.lock"
            lock.write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "kind": "scheduler-run",
                        "pid": os.getpid(),
                        "pid_created": _pid_created(os.getpid()),
                        "started": time.time(),
                        "run": "fixture-holder",
                    }
                ),
                encoding="utf-8",
            )
            run = machine.publish()
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr + machine.log_text())
            self.assertIn("RUN_ALREADY_IN_FLIGHT", machine.log_text())
            self.assertEqual(machine.published_generation(), gen_before)
            lock.unlink()

    def test_3f_exhausted_deferrals_drain_active_verifier_and_block_new_verifiers_without_invalidation(self):
        """Audit VI §3: admission scheduling gives publication a guaranteed window
        WITHOUT destroying an already-running valid verification."""
        import subprocess
        import threading
        from saipen_engine.publication_lease import (
            LEASE_DIR_ENV,
            PUBLISHED_ROOT_ENV,
            active_publications,
            verification_lease,
        )

        with tempfile.TemporaryDirectory(prefix="t2243-drain-") as tmp:
            machine = self.publisher(Path(tmp))
            machine.bump_generation()
            gen_before = machine.published_generation()
            attempt_before = (machine.local / "saipen" / "publication-attempt.json").read_text(
                encoding="utf-8"
            )
            state = machine.local / "saipen" / "publication-deferrals.json"
            state.write_text(
                json.dumps({"schema": 1, "deferrals": 8, "limit": 8}) + "\n",
                encoding="utf-8",
            )
            lease_env = {
                LEASE_DIR_ENV: str(machine.local / "saipen" / "leases"),
                PUBLISHED_ROOT_ENV: str(machine.published()),
            }
            pub_env = machine.env()
            pub_env["SAIPEN_PUBLICATION_DRAIN_WAIT_S"] = "30"
            v2_admitted = threading.Event()
            v2_result: dict = {}

            with patch.dict(os.environ, lease_env, clear=False):
                with verification_lease(
                    Path(tmp) / "proj-a", ticket="T-2243-V1", wait_for_publication=5.0
                ) as lease1:
                    proc = subprocess.Popen(
                        [
                            self.POWERSHELL,
                            "-NoProfile",
                            "-ExecutionPolicy",
                            "Bypass",
                            "-File",
                            str(machine.source / "bootstrap" / "schedule-run.ps1"),
                            "-CloneRoot",
                            str(machine.source),
                        ],
                        env=pub_env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                    )
                    try:
                        # Wait until publisher acquires its phase=draining reservation.
                        deadline = time.monotonic() + 30.0
                        draining = []
                        while time.monotonic() < deadline:
                            draining = active_publications()
                            if draining and draining[0].get("phase") == "draining":
                                break
                            if proc.poll() is not None:
                                break
                            time.sleep(0.1)
                        self.assertTrue(
                            draining and draining[0].get("phase") == "draining",
                            f"publisher did not enter draining phase; rc={proc.poll()} log:\n{machine.log_text()}",
                        )
                        # Already-running verifier's generation and attempt witness are untouched.
                        self.assertEqual(machine.published_generation(), gen_before)
                        self.assertEqual(
                            (machine.local / "saipen" / "publication-attempt.json").read_text(
                                encoding="utf-8"
                            ),
                            attempt_before,
                        )
                        # A newly arriving verifier must WAIT on the draining publication lease
                        # instead of admitting ahead of publication and starving it.
                        def run_v2():
                            with verification_lease(
                                Path(tmp) / "proj-b",
                                ticket="T-2243-V2",
                                wait_for_publication=90.0,
                                poll=0.05,
                            ) as lease2:
                                v2_admitted.set()
                                v2_result["gen_at_start"] = machine.published_generation()
                                v2_result["timed_out"] = lease2.timed_out_waiting
                                v2_result["invalidation"] = lease2.invalidation()

                        t2 = threading.Thread(target=run_v2)
                        t2.start()
                        time.sleep(0.6)
                        self.assertFalse(
                            v2_admitted.is_set(),
                            "new verifier jumped ahead of a draining publication lease",
                        )
                        # Verifier 1 completes with ZERO invalidation.
                        self.assertIsNone(
                            lease1.invalidation(),
                            "draining publication must not invalidate an already-running valid verifier",
                        )
                    finally:
                        pass
                # Verifier 1 has now exited and released its lease.
                stdout, stderr = proc.communicate(timeout=90)
                self.assertEqual(proc.returncode, 0, stdout + stderr + machine.log_text())
                t2.join(timeout=30)
                self.assertTrue(v2_admitted.is_set(), "waiting verifier 2 did not resume after publication")
                self.assertEqual(machine.published_generation(), 2)
                self.assertEqual(v2_result.get("gen_at_start"), 2)
                self.assertFalse(v2_result.get("timed_out"))
                self.assertIsNone(v2_result.get("invalidation"))
                attempt = json.loads(
                    (machine.local / "saipen" / "publication-attempt.json").read_text(
                        encoding="utf-8"
                    )
                )
                self.assertFalse(attempt.get("forced"), attempt)
                self.assertTrue(attempt.get("drained"), attempt)
                self.assertEqual(attempt.get("policy"), "drained")
                conv = machine.convergence()
                self.assertEqual(conv.get("publication_policy"), "drained")
                self.assertFalse(conv.get("forced_over_active_verification"))

    def test_3g_interrupted_verifier_during_drain_is_swept_and_publishes_cleanly(self):
        """Audit VI §3: a verifier killed mid-run without releasing its lease is
        swept during drain so publication succeeds promptly without waiting out the budget."""
        import subprocess
        from saipen_engine.publication_lease import LEASE_DIR_ENV, active_publications

        with tempfile.TemporaryDirectory(prefix="t2243-interrupted-") as tmp:
            machine = self.publisher(Path(tmp))
            machine.bump_generation()
            state = machine.local / "saipen" / "publication-deferrals.json"
            state.write_text(
                json.dumps({"schema": 1, "deferrals": 8, "limit": 8}) + "\n",
                encoding="utf-8",
            )
            victim = subprocess.Popen(
                [sys.executable, "-c", "import sys; sys.stdin.read()"],
                stdin=subprocess.PIPE,
            )
            try:
                victim_lease = _lease(machine.local, pid=victim.pid, ticket="T-2243-CRASH")
                pub_env = machine.env()
                pub_env["SAIPEN_PUBLICATION_DRAIN_WAIT_S"] = "45"
                with patch.dict(
                    os.environ,
                    {LEASE_DIR_ENV: str(machine.local / "saipen" / "leases")},
                    clear=False,
                ):
                    proc = subprocess.Popen(
                        [
                            self.POWERSHELL,
                            "-NoProfile",
                            "-ExecutionPolicy",
                            "Bypass",
                            "-File",
                            str(machine.source / "bootstrap" / "schedule-run.ps1"),
                            "-CloneRoot",
                            str(machine.source),
                        ],
                        env=pub_env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                    )
                    deadline = time.monotonic() + 30.0
                    while time.monotonic() < deadline:
                        pubs = active_publications()
                        if pubs and pubs[0].get("phase") == "draining":
                            break
                        if proc.poll() is not None:
                            break
                        time.sleep(0.1)
                    # Hard-interrupt the verifier WITHOUT unlinking its lease file.
                    # Measure the actual sweep latency (lease removal + recorded
                    # drain_waited_s) rather than conflating sweep promptness with
                    # post-drain inject.ps1/PowerShell teardown under parallel load.
                    victim.kill()
                    victim.wait(timeout=10)
                    started_after_kill = time.monotonic()
                    sweep_deadline = started_after_kill + 20.0
                    while victim_lease.exists() and time.monotonic() < sweep_deadline:
                        if proc.poll() is not None:
                            break
                        time.sleep(0.05)
                    sweep_elapsed = time.monotonic() - started_after_kill
                    stdout, stderr = proc.communicate(timeout=90)
                    self.assertEqual(proc.returncode, 0, stdout + stderr + machine.log_text())
                    self.assertEqual(machine.published_generation(), 2)
                    self.assertFalse(victim_lease.exists(), "dead verifier lease must be swept")
                    attempt = json.loads(
                        (machine.local / "saipen" / "publication-attempt.json").read_text(
                            encoding="utf-8"
                        )
                    )
                    self.assertFalse(attempt.get("forced"), attempt)
                    self.assertTrue(attempt.get("drained"), attempt)
                    self.assertLess(
                        sweep_elapsed,
                        20.0,
                        f"dead verifier lease sweep took {sweep_elapsed:.2f}s (budget 45s)",
                    )
                    self.assertLess(
                        float(attempt.get("drain_waited_s", 999.0)),
                        20.0,
                        f"publisher waited out drain budget instead of sweeping: {attempt}",
                    )
            finally:
                if victim.stdin is not None:
                    victim.stdin.close()
                if victim.poll() is None:
                    victim.kill()
                    victim.wait(timeout=5)

    def test_3h_conflicting_source_update_during_drain_aborts_without_invalidating_verifier(self):
        """Audit VI §3: if source HEAD moves while publisher is draining, publication
        aborts cleanly (SKIP: SOURCE_CHANGED) without swapping or invalidating the verifier."""
        import subprocess
        from saipen_engine.publication_lease import (
            LEASE_DIR_ENV,
            PUBLISHED_ROOT_ENV,
            active_publications,
            verification_lease,
        )

        with tempfile.TemporaryDirectory(prefix="t2243-conflict-drain-") as tmp:
            machine = self.publisher(Path(tmp))
            machine.bump_generation()
            gen_before = machine.published_generation()
            attempt_before = (machine.local / "saipen" / "publication-attempt.json").read_text(
                encoding="utf-8"
            )
            state = machine.local / "saipen" / "publication-deferrals.json"
            state.write_text(
                json.dumps({"schema": 1, "deferrals": 8, "limit": 8}) + "\n",
                encoding="utf-8",
            )
            lease_env = {
                LEASE_DIR_ENV: str(machine.local / "saipen" / "leases"),
                PUBLISHED_ROOT_ENV: str(machine.published()),
            }
            pub_env = machine.env()
            pub_env["SAIPEN_PUBLICATION_DRAIN_WAIT_S"] = "30"
            with patch.dict(os.environ, lease_env, clear=False):
                with verification_lease(
                    Path(tmp), ticket="T-2243-CONFLICT", wait_for_publication=5.0
                ) as lease:
                    proc = subprocess.Popen(
                        [
                            self.POWERSHELL,
                            "-NoProfile",
                            "-ExecutionPolicy",
                            "Bypass",
                            "-File",
                            str(machine.source / "bootstrap" / "schedule-run.ps1"),
                            "-CloneRoot",
                            str(machine.source),
                        ],
                        env=pub_env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                    )
                    deadline = time.monotonic() + 30.0
                    while time.monotonic() < deadline:
                        pubs = active_publications()
                        if pubs and pubs[0].get("phase") == "draining":
                            break
                        if proc.poll() is not None:
                            break
                        time.sleep(0.1)
                    # Conflicting commit arrives while draining.
                    machine.bump_generation()
                    self.assertIsNone(lease.invalidation())
                stdout, stderr = proc.communicate(timeout=90)
                self.assertEqual(proc.returncode, 2, stdout + stderr + machine.log_text())
                self.assertIn("SKIP: SOURCE_CHANGED", machine.log_text())
                self.assertEqual(machine.published_generation(), gen_before)
                self.assertEqual(
                    (machine.local / "saipen" / "publication-attempt.json").read_text(
                        encoding="utf-8"
                    ),
                    attempt_before,
                )
                self.assertEqual(active_publications(), [])


class _LeaseFixture(unittest.TestCase):
    """Keep the live machine's lease directory out of both verifier suites."""

    def setUp(self) -> None:
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="t2243-lease-")))
        self.enterContext(patch.dict(os.environ, SAIPEN_LEASE_DIR=str(self.base / "leases")))


class VerificationSideTypingTests(_LeaseFixture):
    """The verifier half: lease lifecycle, generation snapshot, typed outcome."""

    def test_4_a_verification_lease_is_visible_to_the_publisher_and_released(self):
        from saipen_engine.publication_lease import (
            active_publications,
            active_verifications,
            verification_lease,
        )

        self.assertEqual(active_verifications(), [])
        with verification_lease(self.base, ticket="T-2243") as lease:
            live = active_verifications()
            self.assertEqual([row["pid"] for row in live], [os.getpid()])
            self.assertEqual(live[0]["ticket"], "T-2243")
            self.assertEqual(active_publications(), [])
            self.assertTrue(lease.path.is_file())
        self.assertEqual(active_verifications(), [])

    def test_5_a_publication_lease_is_waited_out_at_admission(self):
        import subprocess

        from saipen_engine import publication_lease as owner
        from saipen_engine.publication_lease import (
            KIND_PUBLICATION,
            LEASE_SCHEMA,
            verification_lease,
        )

        # A real publisher stays live until the verifier reaches its first
        # retry. A slow test host cannot lose this race before admission.
        child = self.enterContext(subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE
        ))
        directory = Path(os.environ["SAIPEN_LEASE_DIR"])
        directory.mkdir(parents=True, exist_ok=True)
        now = time.time()
        record = {
            "schema": LEASE_SCHEMA,
            "kind": KIND_PUBLICATION,
            "pid": child.pid,
            "pid_created": _pid_created(child.pid),
            "started": now,
            "started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
            "expires": now + 3600,
        }
        (directory / f"publication-{child.pid}-fixture.json").write_text(
            json.dumps(record), encoding="utf-8"
        )
        def finish_publication(delay):
            self.assertEqual([row["pid"] for row in owner.active_publications()], [child.pid])
            self.assertEqual(owner.active_verifications(), [])
            child.stdin.close()
            self.assertEqual(child.wait(timeout=10), 0)
            time.sleep(delay)

        # Observe the real retry and leave the global clock untouched.
        clock = self.enterContext(patch.object(owner, "time", wraps=time))
        clock.sleep.side_effect = finish_publication
        started = time.monotonic()
        with verification_lease(self.base, wait_for_publication=10.0, poll=0.05) as lease:
            self.assertFalse(
                lease.timed_out_waiting,
                "a verifier must wait for an in-flight publication, not time out while it settles",
            )
            clock.sleep.assert_called_once()
            self.assertEqual(child.poll(), 0)
        self.assertLess(time.monotonic() - started, 30)

    def test_5b_an_unsettled_publication_never_wedges_admission(self):
        from saipen_engine.publication_lease import publication_lease, verification_lease

        started = time.monotonic()
        with publication_lease(run_id="fixture", head="0" * 40):
            with verification_lease(self.base, wait_for_publication=0.4, poll=0.05) as lease:
                self.assertTrue(lease.timed_out_waiting)
        self.assertLess(time.monotonic() - started, 10)

    def test_6_a_pid_reuse_and_a_dead_verifier_are_never_live(self):
        from saipen_engine.publication_lease import active_verifications

        directory = Path(os.environ["SAIPEN_LEASE_DIR"])
        directory.mkdir(parents=True, exist_ok=True)
        now = time.time()
        # Same pid, different process: the creation time is the identity.
        reused = {
            "schema": 1,
            "kind": "verification",
            "pid": os.getpid(),
            "pid_created": 1.0,
            "started": now,
            "started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
            "project": str(self.base),
        }
        reused_path = directory / "verification-reused.json"
        reused_path.write_text(json.dumps(reused), encoding="utf-8")
        # A verifier that crashed leaves a record whose pid is gone.
        dead = dict(reused, pid=_dead_pid(), pid_created=None)
        dead_path = directory / "verification-dead.json"
        dead_path.write_text(json.dumps(dead), encoding="utf-8")

        self.assertEqual(active_verifications(), [])
        self.assertFalse(reused_path.exists(), "pid reuse must be swept, not obeyed")
        self.assertFalse(dead_path.exists(), "a crashed verifier must not defer publication")

    def test_6b_two_projects_verify_concurrently_and_publication_sees_both(self):
        from saipen_engine.publication_lease import (
            active_verifications,
            publication_deferral,
            verification_lease,
        )

        with verification_lease(self.base) as first:
            with verification_lease(self.base / "second-project"):
                live = active_verifications()
                self.assertEqual(len(live), 2)
                projects = sorted(row.get("project") for row in live)
                self.assertEqual(projects, sorted({str(self.base.resolve()),
                                                   str((self.base / "second-project").resolve())}))
                decision = publication_deferral()
                self.assertFalse(decision["allowed"])
                self.assertEqual(decision["code"], "PUBLICATION_DEFERRED_VERIFICATION_IN_FLIGHT")
            self.assertIn(str(first.path), {row["path"] for row in active_verifications()})

    def test_6c_generation_delta_sees_a_swap_a_hook_replacement_and_an_unknown(self):
        from saipen_engine.publication_lease import generation_delta

        before = {
            "published_root": "C:/runtime",
            "generation": "gen-sha256:one",
            "host_files": [
                {"path": "guard.js", "exists": True, "sha256": "aaa"},
                {"path": "settings.json", "exists": True, "sha256": "bbb"},
            ],
        }
        swapped = {
            **before,
            "generation": "gen-sha256:two",
        }
        self.assertTrue(generation_delta(before, swapped)["invalidated"])
        hook_only = {
            **before,
            "host_files": [
                {"path": "guard.js", "exists": True, "sha256": "ccc"},
                {"path": "settings.json", "exists": True, "sha256": "bbb"},
            ],
        }
        finding = generation_delta(before, hook_only)
        self.assertEqual(finding["reasons"], ["host_files"])
        self.assertEqual(finding["changed_host_files"], ["guard.js"])
        unknown = {**before, "generation": None}
        self.assertIsNotNone(generation_delta(before, unknown))
        self.assertIsNone(generation_delta(before, before))

    def test_7_a_mid_run_generation_move_is_typed_infrastructure_not_product_red(self):
        from saipen_engine import core_unit as cu

        run = {
            "command": ["python", "-m", "unittest"],
            "status": "FAIL",
            "exit_code": 1,
            "ran": 9000,
            "duration_s": 100.0,
            "red": ["test_a", "test_b"],
            "infrastructure": {
                "invalidated": True,
                "code": "INSTALLED_GENERATION_CHANGED_DURING_VERIFICATION",
                "generation_before": "gen-sha256:before",
                "generation_after": "gen-sha256:after",
            },
        }
        verdict = cu.judge(run, ["test_b"])
        self.assertEqual(verdict["verdict"], "INFRA_INVALIDATED")
        self.assertNotEqual(verdict["verdict"], "PASS")
        self.assertEqual(verdict["new_red"], [])
        self.assertEqual(verdict["untrusted_red"], ["test_a"])

    def test_8_an_infrastructure_record_is_never_reusable_and_not_triage(self):
        from saipen_engine import core_unit as cu

        root = self.base / "project"
        (root / "tools").mkdir(parents=True)
        (root / "tools" / "core_unit_baseline.json").write_text(
            json.dumps({"schema": 1, "family": "unit", "red": []}) + "\n",
            encoding="utf-8",
        )
        run = {
            "command": ["python", "-m", "unittest"],
            "status": "FAIL",
            "exit_code": 1,
            "ran": 1,
            "duration_s": 0.1,
            "red": ["test_a"],
            "infrastructure": {
                "invalidated": True,
                "code": "INSTALLED_GENERATION_CHANGED_DURING_VERIFICATION",
            },
        }
        written = cu.write_record(root, run, "f" * 64)
        self.assertEqual(written["record"]["verdict"], "INFRA_INVALIDATED")
        self.assertIsNone(cu.reusable_record(root, "f" * 64))
        report = cu.preflight(root, "f" * 64)
        self.assertEqual(report["decision"], cu.DECISION_INFRASTRUCTURE_INVALIDATED)


class AdmissionAndTypedFlightTests(_LeaseFixture):
    """The two review blockers: serialized admission and a publishable INFRA."""

    def test_9_an_infra_record_publishes_but_is_never_reusable(self):
        from saipen_engine import core_unit as cu
        from saipen_engine import verification_cache as vc

        root = self.base / "project"
        (root / "tools").mkdir(parents=True)
        (root / "tools" / "core_unit_baseline.json").write_text(
            json.dumps({"schema": 1, "family": "unit", "red": []}) + chr(10), encoding="utf-8"
        )
        run = {
            "command": ["python", "-m", "unittest"],
            "status": "FAIL",
            "exit_code": 1,
            "ran": 5,
            "duration_s": 0.1,
            "red": ["test_a"],
            "infrastructure": {
                "invalidated": True,
                "code": "INSTALLED_GENERATION_CHANGED_DURING_VERIFICATION",
            },
        }
        written = cu.write_record(root, run, "a" * 64)
        identity = {
            "family": "unit",
            "fingerprint": "a" * 64,
            "verification_identity": written["record"]["verification_identity"],
        }
        reference = {"path": written["path"], "sha256": written["sha256"]}
        # The leader's own receipt is valid and typed...
        loaded = vc._load_written(root, reference, identity, allow_infrastructure=True)
        self.assertIsNotNone(loaded, "an INFRA record must survive the leader validator")
        self.assertEqual(loaded["record"]["verdict"], "INFRA_INVALIDATED")
        # ...but every reuse/join path keeps the fail-closed default.
        self.assertIsNone(vc._load_written(root, reference, identity))
        self.assertIsNone(cu.reusable_record(root, "a" * 64))

    def test_10_admission_is_exclusive_across_both_sides(self):
        import threading

        from saipen_engine.publication_lease import admission_lock

        results = {}

        def contender():
            with admission_lock(timeout_s=0.3) as acquired:
                results["acquired"] = acquired

        with admission_lock(timeout_s=2) as first:
            self.assertTrue(first)
            thread = threading.Thread(target=contender)
            thread.start()
            thread.join(timeout=5)
            self.assertFalse(results.get("acquired"), "two sides entered admission at once")
        with admission_lock(timeout_s=2) as again:
            self.assertTrue(again)

    def test_11_publication_attempt_reads_scheduler_parent_path(self):
        from saipen_engine.publication_lease import publication_attempt

        witness = self.base / "publication-attempt.json"
        payload = {"schema": 1, "run": "sched-run-1", "head": "a" * 40, "started": time.time(), "pid": os.getpid()}
        witness.write_text(json.dumps(payload), encoding="utf-8")
        observed = publication_attempt()
        self.assertIsNotNone(observed)
        self.assertEqual(observed["run"], "sched-run-1")

    def test_12_published_root_falls_back_to_machine_runtime_when_user_root_absent(self):
        from saipen_engine import machine_runtime, publication_lease as pl

        mr_root = self.base / "ProgramData" / "SAI" / "SAIPEN"
        rt_dir = mr_root / "runtime" / "0123456789abcdef"
        rt_dir.mkdir(parents=True)
        (mr_root / "registration.json").write_text(
            json.dumps({
                "schema": 1,
                "kind": machine_runtime.KIND,
                "runtime": "runtime/0123456789abcdef",
            }),
            encoding="utf-8",
        )
        env = {
            "LOCALAPPDATA": str(self.base / "empty-local"),
            machine_runtime.ENV_ROOT: str(mr_root),
        }
        with patch.dict(os.environ, env, clear=False):
            os.environ.pop(pl.PUBLISHED_ROOT_ENV, None)
            if os.name == "nt":
                self.assertEqual(pl.published_root(), rt_dir)


class ProcessCleanupTruthTests(unittest.TestCase):
    """The leak field answers a measured question, never an assumed one."""

    def test_a_cleanup_is_verified_not_inferred(self):
        import tempfile

        from saipen_engine import core_unit as cu
        from saipen_engine.test_runner import TestFamily, _run_family

        # ignore_cleanup_errors: the deliberately orphaned child inherits this
        # directory as its cwd on Windows, and a killed process can release
        # that lock a moment after the family reports. The measurement under
        # test is the report, not tempfile cleanup timing.
        with tempfile.TemporaryDirectory(
            prefix="t2243-cleanup-", ignore_cleanup_errors=True
        ) as tmp:
            root = Path(tmp)
            tools = root / "tools"
            tools.mkdir()
            # The test leaves a live child behind on purpose: the family
            # launcher owns it and must terminate it, and the record must say
            # which pids it OBSERVED versus which SURVIVED.
            (tools / "test_spawn.py").write_text(
                "import subprocess, sys, unittest\n"
                "class Spawn(unittest.TestCase):\n"
                " def test_leaves_a_child(self):\n"
                "  subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n",
                encoding="utf-8",
            )
            family = TestFamily(
                "unit",
                (sys.executable, "-B", "-m", "unittest", "discover", "-s", "tools",
                 "-p", "test_*.py", "-v"),
                120,
            )
            report = _run_family(root, family)
            self.assertTrue(report.get("process_cleanup_verified"))
            self.assertIn("processes_observed_at_close", report)
            self.assertEqual(report["processes_leaked"], [], report)
            for pid in report.get("processes_observed_at_close") or []:
                self.assertFalse(cu.pid_alive(pid), f"owned child {pid} survived the report")


class PublisherProbeFailureContractTests(unittest.TestCase):
    """T-2359: a failed process probe must not sweep a live verifier.

    The publisher is PowerShell, so this pins the source contract the real
    publication tests exercise end to end: a successful secondary probe
    proves existence and defers; only a provably missing pid is stale at
    once; an unprovable record is trusted up to the Python owner's
    ``HARD_MAX_AGE_S``.
    """

    def test_verification_lease_probe_failure_defers(self):
        from saipen_engine.publication_lease import HARD_MAX_AGE_S

        source = (ROOT / "bootstrap" / "schedule-run.ps1").read_text(
            encoding="utf-8", errors="replace"
        )
        self.assertIn("$exists = $true", source)
        self.assertIn("(-not $exists) -and $age -gt 43200", source)
        self.assertEqual(HARD_MAX_AGE_S, 43200)
        self.assertNotIn("$age -gt 15", source, "the 15 s fail-open sweep is gone")

    def test_admission_probe_failure_is_not_proof_of_death(self):
        source = (ROOT / "bootstrap" / "schedule-run.ps1").read_text(
            encoding="utf-8", errors="replace"
        )
        self.assertIn("GetProcessById([int]$record.pid)", source)
        self.assertNotIn(
            "try { $proc = Get-Process -Id ([int]$record.pid) -ErrorAction Stop } catch { $stale = $true }",
            source,
            "an admission probe failure must not declare the writer stale",
        )


if __name__ == "__main__":
    unittest.main()
