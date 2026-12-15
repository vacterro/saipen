"""SELF-HEAL-01/02: obstacles become permitted actions, never operator duties.

SELF-HEAL-01 (SRC-494): a LOG whose only damage is retired history (a child
event citing a parent that no longer exists, parent older than child) never
blocks work. The first authorized mutation records the retention boundary
once under the effective policy -- the protocol's built-in default when the
operator wrote none -- and the write proceeds. Surviving bytes are never
rewritten, no event is fabricated, every OTHER ledger damage still refuses,
and an explicit operator revocation is still honored.

SELF-HEAL-02: a stale host-hook generation never blocks the operator's own
prompt in any admission mode; conflicts (forged/replayed capabilities) still do.
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))
from test_hermetic_env import isolate_host_session  # noqa: E402
from test_history_acceptance import GAP_LOG, checkpoint, project, records  # noqa: E402


def setUpModule() -> None:
    isolate_host_session()


def _log(root: Path) -> str:
    return (root / ".saipen" / "LOG.md").read_text(encoding="utf-8")


def _revoke(root: Path, base: Path) -> None:
    """The operator's explicit opt-out: a project-scope revocation record."""
    from saipen_engine.history_retention import establish_standing_policy

    capsule = base / "revoke.json"
    capsule.write_text(
        json.dumps(
            {
                "kind": "saipen-standing-retention-policy",
                "schema_version": 1,
                "decision": "revoke",
                "scope": "project",
                "statement": "operator wants every history gap reviewed by hand",
                "basis": {
                    "document": "operator.md",
                    "sha256": hashlib.sha256(b"operator").hexdigest(),
                },
            }
        ),
        encoding="utf-8",
    )
    result = establish_standing_policy(
        root, "test-agent", authority_file=str(capsule), revoke=True
    )
    assert result.ok, result.to_dict()


class RetiredHistorySelfHeal(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="selfheal-")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()

    def test_observation_leaves_gap_for_authorized_checkpoint(self) -> None:
        from saipen_engine.log import read_history_snapshot, snapshot_contract_errors
        from saipen_engine.operations import checkpoint as write
        from test_history_acceptance import cli

        root = project(self.base)

        def tree():
            return {p.relative_to(root): (p.read_bytes(), p.stat().st_mtime_ns)
                    if p.is_file() else None for p in root.rglob("*")}

        before = tree()
        self.assertTrue(snapshot_contract_errors(read_history_snapshot(root, lean=True)))
        self.assertFalse(write(root, "test-agent", "RUN", "T-1", "preview", True).ok)
        self.assertEqual(tree(), before)
        status = cli(root, "status")
        self.assertEqual(status["history"]["history_status"], "PARTIAL_UNACCEPTED")
        self.assertEqual(tree(), before)
        cli(root, "next")
        self.assertEqual(tree(), before)
        result = cli(root, "checkpoint", "RUN", "resume work")
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(len(records(root)), 1)

    def test_pure_gap_heals_and_work_continues(self) -> None:
        root = project(self.base)
        before = _log(root)
        result = checkpoint(root, "work over a retired gap")
        self.assertTrue(result.get("ok"), result)
        after = _log(root)
        self.assertTrue(after.startswith(before), "surviving history is never rewritten")
        self.assertNotIn("[E-4054] [parent", after, "no event is fabricated")
        self.assertIn("[E-4057] [parent: E-4056]", after.splitlines()[-1])
        found = records(root)
        self.assertEqual(len(found), 1, found)
        from saipen_engine.history_retention import protocol_default_policy

        record = json.loads(found[0].read_text(encoding="utf-8"))
        self.assertEqual(record["accepted_edges"], [{"child": 4055, "parent": 4054}])
        self.assertEqual(
            record["authority_policy"], protocol_default_policy()["record_sha256"]
        )

    def test_heal_is_recorded_once(self) -> None:
        root = project(self.base)
        self.assertTrue(checkpoint(root, "one").get("ok"))
        self.assertTrue(checkpoint(root, "two").get("ok"))
        self.assertEqual(len(records(root)), 1)

    def test_duplicate_event_still_refuses_and_writes_nothing(self) -> None:
        dup = GAP_LOG + GAP_LOG.splitlines(keepends=True)[1]
        root = project(self.base, log=dup)
        result = checkpoint(root)
        self.assertFalse(result.get("ok"), result)
        self.assertEqual(result.get("code"), "HISTORY_LEDGER_CORRUPT", result)
        self.assertEqual(records(root), [])

    def test_future_parent_is_structural_damage_not_history(self) -> None:
        log = GAP_LOG.replace("[parent: E-4054]", "[parent: E-9999]")
        root = project(self.base, log=log)
        result = checkpoint(root)
        self.assertEqual(result.get("code"), "HISTORY_LEDGER_CORRUPT", result)
        self.assertEqual(records(root), [])

    def test_gap_under_a_hand_typed_line_is_not_history(self) -> None:
        # A typed (no op id) active-LOG line naming a lost parent inside the
        # surviving range is a forged head (T-1679), never retired history.
        typed = (
            "- 30.11.26 10:03 [E-4058] [parent: E-4057] [agent: test-agent] "
            "RUN: typed by hand\n"
        )
        root = project(self.base, log=GAP_LOG + typed, last=4058)
        result = checkpoint(root)
        self.assertFalse(result.get("ok"), result)
        self.assertEqual(records(root), [])

    def test_tampered_record_is_ignored_and_rehealed(self) -> None:
        root = project(self.base)
        self.assertTrue(checkpoint(root).get("ok"))
        path = records(root)[0]
        record = json.loads(path.read_text(encoding="utf-8"))
        record["accepted_edges"] = [{"child": 4056, "parent": 4055}]
        path.write_text(json.dumps(record), encoding="utf-8")
        from saipen_engine.history_retention import read_records

        self.assertEqual(read_records(root), [], "a tampered record proves nothing")
        self.assertTrue(checkpoint(root, "after tamper").get("ok"))
        self.assertEqual(len(read_records(root)), 1)

    def test_operator_revocation_is_honored(self) -> None:
        root = project(self.base)
        _revoke(root, self.base)
        result = checkpoint(root)
        self.assertEqual(result.get("code"), "HISTORY_LEDGER_CORRUPT", result)
        self.assertEqual([p for p in records(root) if p.name != "policy.json"], [])

    def test_policy_observed_before_revocation_is_not_spendable(self):
        from saipen_engine.history_retention import accept, standing_policy

        root = project(self.base)
        stale = standing_policy(root)
        _revoke(root, self.base)
        before = records(root)
        result = accept(root, "test-agent", authority_policy=stale)
        self.assertFalse(result.ok, result.to_dict())
        self.assertEqual(records(root), before)

    def test_concurrent_auto_repairs_only_retire_one_boundary(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        from saipen_engine.history_retention import self_heal_history
        from saipen_engine.log import history_contract_errors

        root = project(self.base)
        before = _log(root)
        errors = history_contract_errors(root)
        start = Barrier(2, timeout=30)

        def repair():
            start.wait()
            return self_heal_history(root, errors)

        with ThreadPoolExecutor(max_workers=2) as pool:
            requests = [pool.submit(repair) for _ in range(2)]
            self.assertTrue(all(request.result() for request in requests))
        self.assertEqual(len(records(root)), 1)
        self.assertEqual(history_contract_errors(root), [])
        self.assertEqual(_log(root), before)
        self.assertTrue(checkpoint(root).get("ok"))

    def test_two_processes_revocation_wins_over_a_racing_spend(self):
        # REC-001 adversarial control across the OS fence (not just threads):
        # a child process spends a policy it observed BEFORE a revocation
        # while this process revokes concurrently. Exactly one ordering is
        # legal: the child either spends entirely before the revocation
        # lands (one record, then the tombstone), or it is refused and
        # writes nothing. A record written AFTER the tombstone is the bug.
        import subprocess

        from saipen_engine.history_retention import standing_policy

        root = project(self.base)
        stale = standing_policy(root)
        script = (
            "import sys,json,time\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from saipen_engine.history_retention import accept\n"
            "stale=json.loads(sys.argv[3])\n"
            "time.sleep(0.6)\n"
            "r=accept(sys.argv[2], 'test-agent', authority_policy=stale)\n"
            "print(json.dumps({'ok':r.ok,'code':r.code}))\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-B", "-c", script, str(TOOLS), str(root),
             json.dumps(stale)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        _revoke(root, self.base)
        out, err = proc.communicate(timeout=120)
        self.assertEqual(proc.returncode, 0, err)
        verdict = json.loads(out.strip().splitlines()[-1])
        written = [p for p in records(root) if p.name != "policy.json"]
        policy = json.loads(
            (root / ".saipen/recovery/history-retention/policy.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertTrue(policy.get("revoked"), policy)
        if verdict["ok"]:
            # The spend linearized before the revocation: one record, and
            # it must have been written before the tombstone existed.
            self.assertEqual(len(written), 1, written)
        else:
            self.assertEqual(verdict["code"], "AUTHORITY_REQUIRED", verdict)
            self.assertEqual(written, [], "revoked spend wrote a retention record")

    def test_explicit_dry_run_acceptance_writes_nothing(self) -> None:
        from saipen_engine.history_retention import accept

        root = project(self.base)
        planned = accept(root, "test-agent", authority="SRC-1", dry_run=True)
        self.assertEqual(planned.code, "HISTORY_ACCEPTANCE_PLANNED", planned.to_dict())
        self.assertEqual(records(root), [])

    def test_damaged_operator_record_fails_closed(self) -> None:
        from saipen_engine.history_retention import standing_policy

        root = project(self.base)
        policy = root / ".saipen" / "recovery" / "history-retention" / "policy.json"
        policy.parent.mkdir(parents=True, exist_ok=True)
        policy.write_text("{ damaged", encoding="utf-8")
        self.assertIsNone(standing_policy(root))
        self.assertFalse(checkpoint(root).get("ok"))

    def test_default_policy_permits_every_retention_class(self) -> None:
        from saipen_engine.history_retention import (
            POLICY_CLASSES,
            policy_permits,
            standing_policy,
        )

        root = project(self.base)
        self.assertTrue(policy_permits(standing_policy(root), *POLICY_CLASSES))


class HookFreshnessNeverBlocks(unittest.TestCase):
    def _decide(self, mode: str, code: str) -> str:
        from saipen_engine import host_taxonomy as taxonomy

        return taxonomy.decide(mode, [taxonomy.problem("host", code, code)])

    def test_stale_generation_degrades_even_under_strict(self) -> None:
        from saipen_engine import host_taxonomy as taxonomy

        for code in ("HOOK_STALE", "RUNTIME_STALE", "ACTIVATION_BLOCK_STALE"):
            self.assertEqual(
                self._decide(taxonomy.MODE_STRICT, code), taxonomy.DECISION_ALLOW_DEGRADED
            )

    def test_conflicts_still_block_in_every_mode(self) -> None:
        from saipen_engine import host_taxonomy as taxonomy

        for mode in (taxonomy.MODE_STRICT, taxonomy.MODE_DEGRADED):
            self.assertEqual(
                self._decide(mode, "CAPABILITY_FORGED"), taxonomy.DECISION_BLOCK
            )

    def test_strict_still_blocks_non_freshness_failures(self) -> None:
        from saipen_engine import host_taxonomy as taxonomy

        self.assertEqual(
            self._decide(taxonomy.MODE_STRICT, "AUTHORITY_UNREACHABLE"),
            taxonomy.DECISION_BLOCK,
        )

    def test_injected_contexts_never_spawn_a_repair(self) -> None:
        from saipen_engine import host_taxonomy as taxonomy
        from saipen_engine.protocol_admission import Context, _spawn_freshness_repair

        ctx = Context(project_root=None, session_id="s", host="claude", home=Path("."))
        problem = taxonomy.problem("host", "HOOK_STALE", "stale")
        self.assertFalse(_spawn_freshness_repair(ctx, [problem]))


class BareRepairConverges(unittest.TestCase):
    """SELF-HEAL-02: one bare `host repair` converges every profile of the
    operator's own home and starts the shared authority from a CURRENT copy."""

    def _report(self, home: Path, runtimes: dict[str, str], running: bool = False,
                live: bool = True) -> dict:
        from saipen_engine import host_integration as hi

        hosts = []
        for name, runtime in runtimes.items():
            path = home / name
            hosts.append({
                "id": "claude", "profile": str(path), "state": hi.STATE_STALE_RUNTIME
                if runtime == "stale" else "INSTALLED_UNVERIFIED",
                "host_present": True, "runtime": runtime, "reasons": [], "action": "repair",
                "last_health": {"event": "UserPromptSubmit"} if live else None,
                "contract": {"separated_authority": True},
                "facts": {"hook": {"delegated_root": str(path / "skills" / "saipen")},
                          "runtime": {"path": str(path / "skills" / "saipen")}},
            })
        return {"ok": True, "hosts": hosts, "authority": {"running": running}}

    def test_bare_repair_installs_every_home_profile_but_no_foreign_one(self) -> None:
        import subprocess
        from unittest import mock
        from saipen_engine import host_integration as hi, runtime_bootstrap

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            for name in (".claude", ".claude-account2", ".claude-backup"):
                (home / name).mkdir()
            report = self._report(home, {".claude": "stale", ".claude-account2": "stale"})
            report["hosts"].append(dict(report["hosts"][0], profile=str(home / "elsewhere" / ".claude")))
            # a copy no host ever ran from is observed, never overwritten
            report["hosts"].append(dict(report["hosts"][0], profile=str(home / ".claude-backup"),
                                        last_health=None))
            done = subprocess.CompletedProcess([], 0, stdout="", stderr="")
            with mock.patch.object(hi, "doctor", return_value=report), \
                    mock.patch.object(runtime_bootstrap, "canonical_source_root", return_value=TOOLS.parent), \
                    mock.patch.object(runtime_bootstrap, "_invoke_installer", return_value=done) as invoke, \
                    mock.patch.object(hi, "_start_authority", return_value={"ok": True}):
                hi.repair(home=home, only="claude")
            installed = sorted(Path(call.kwargs["profile"]).name for call in invoke.call_args_list)
            self.assertEqual(installed, [".claude", ".claude-account2"])

    def test_authority_never_starts_from_a_stale_copy(self) -> None:
        from unittest import mock
        from saipen_engine import host_integration as hi, runtime_bootstrap

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            report = self._report(home, {".claude": "stale", ".claude-account2": "current"})
            with mock.patch.object(hi, "doctor", return_value=report), \
                    mock.patch.object(runtime_bootstrap, "canonical_source_root", return_value=TOOLS.parent), \
                    mock.patch.object(runtime_bootstrap, "_invoke_installer", return_value=None), \
                    mock.patch.object(hi, "refresh_machine_runtime", return_value=None), \
                    mock.patch.object(hi, "refresh_path_launcher", return_value=None), \
                    mock.patch.object(hi, "_start_authority", return_value={"ok": True}) as start:
                hi.repair(home=home, only="claude")
            start.assert_called_once_with(home / ".claude-account2" / "skills" / "saipen")


    def test_a_stale_copy_still_starts_the_authority_when_no_current_one_exists(self) -> None:
        from unittest import mock
        from saipen_engine import host_integration as hi, runtime_bootstrap

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            report = self._report(home, {".claude": "stale"})
            with mock.patch.object(hi, "doctor", return_value=report), \
                    mock.patch.object(runtime_bootstrap, "canonical_source_root", return_value=TOOLS.parent), \
                    mock.patch.object(runtime_bootstrap, "_invoke_installer", return_value=None), \
                    mock.patch.object(hi, "refresh_machine_runtime", return_value=None), \
                    mock.patch.object(hi, "refresh_path_launcher", return_value=None), \
                    mock.patch.object(hi, "_start_authority", return_value={"ok": True}) as start:
                hi.repair(home=home, only="claude")
            start.assert_called_once_with(home / ".claude" / "skills" / "saipen")

    def test_a_failed_start_tries_the_next_current_copy(self) -> None:
        from unittest import mock
        from saipen_engine import host_integration as hi, runtime_bootstrap

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            report = self._report(home, {".claude": "current", ".claude-account2": "current"})
            with mock.patch.object(hi, "doctor", return_value=report), \
                    mock.patch.object(runtime_bootstrap, "canonical_source_root", return_value=TOOLS.parent), \
                    mock.patch.object(hi, "refresh_machine_runtime", return_value=None), \
                    mock.patch.object(hi, "refresh_path_launcher", return_value=None), \
                    mock.patch.object(hi, "_start_authority",
                                      side_effect=[{"ok": False}, {"ok": True}]) as start:
                hi.repair(home=home, only="claude")
            self.assertEqual(start.call_count, 2)

if __name__ == "__main__":
    unittest.main()
