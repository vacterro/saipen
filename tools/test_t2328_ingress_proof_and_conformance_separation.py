"""T-2328 (SRC-488): Host ingress proof predicate diagnostics and sealed-debt conformance separation.

Covers:
1. OperatorOrigins.verify names exact `failed_predicate` (key_generation_mismatch,
   expired, worker_ancestry_mismatch, mac_invalid, revoked) without weakening verification.
2. operator_task.witness classifies expired / prior-broker-key sealed envelopes
   deterministically as STALE_CARRIER_NOT_REUSABLE across all launchers (with or
   without SAIPEN_HOST_SESSION), includes failed_predicate + actionable recovery_action,
   and never consumes the refused envelope.
3. finding_route.resolve prefers primary description/verify debt owners (T-457) over
   incidental blocker-prose mentions on unrelated Work (T-500), eliminating false AMBIGUOUS.
4. conformance_decision emits a narrow typed HISTORICAL_AUTHORITY_DEBT blocker
   (repair_status=OPERATOR_DEBT_BLOCKED, blocks_unrelated_work=False) when CURRENT_FAIL
   consists solely of sealed-LOG provenance debt owned by operator-blocked Work, without
   fabricating Decision B or turning conformance green; active-LOG or unowned findings
   stay hard ENGINEERING_REQUIRED (negative control).
"""

from __future__ import annotations

import copy
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import conformance, finding_route, operator_origin, operator_task  # noqa: E402
from saipen_engine.pending_ingress import ingress_digest  # noqa: E402


class _FakeLedger:
    def __init__(self, instance: str = "broker-live00000000000000000000") -> None:
        self.authority = SimpleNamespace(instance=instance)

    def seal_payload(self, record: dict) -> dict:
        out = copy.deepcopy(record)
        body = json.dumps(out, sort_keys=True, separators=(",", ":")).encode("utf-8")
        mac = hashlib.sha256(self.authority.instance.encode("utf-8") + body).hexdigest()
        out["provenance"] = {
            "alg": "hmac-sha256",
            "kid": self.authority.instance,
            "mac": mac,
        }
        return out

    def verify(self, record: dict) -> tuple[bool, str]:
        if not isinstance(record, dict) or not isinstance(record.get("provenance"), dict):
            return False, "missing provenance"
        prov = record["provenance"]
        if prov.get("kid") != self.authority.instance:
            return False, "wrong key generation"
        raw = {k: v for k, v in record.items() if k != "provenance"}
        body = json.dumps(raw, sort_keys=True, separators=(",", ":")).encode("utf-8")
        expected = hashlib.sha256(self.authority.instance.encode("utf-8") + body).hexdigest()
        return (prov.get("mac") == expected, "ok" if prov.get("mac") == expected else "mac mismatch")


def _make_minimal_project(root: Path) -> Path:
    saipen = root / ".saipen"
    saipen.mkdir(parents=True, exist_ok=True)
    (saipen / "IDENTITY.md").write_text(
        "---\nproject_lineage: lineage-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n---\n",
        encoding="utf-8",
    )
    (saipen / "STATE.md").write_text(
        "---\nphase: DONE\ntask: none\nnext_action: saipen continue\n"
        "blocker: none\nagent: saipen-cli\nsaipen_version: 8\nschema_version: 3\n"
        "mode: full\ntransition_from: SHIP\nlast_event: 1\n"
        "updated: \"2026-12-07T10:00:00Z\"\n---\n\n# State\n",
        encoding="utf-8",
    )
    (saipen / "BOARD.md").write_text(
        "# Board\n## DOING\n## TODO\n## DONE\n## BLOCKED\n",
        encoding="utf-8",
    )
    (saipen / "LOG.md").write_text(
        "# Log\n- 07.12.26 10:00 [E-1] [parent: none] [agent: saipen-cli] DEC: init\n",
        encoding="utf-8",
    )
    return root


class OperatorOriginPredicateTests(unittest.TestCase):
    def _build_origins(self, now_box: list[float]):
        ledger = _FakeLedger("broker-live11111111111111111111")
        host_fact = SimpleNamespace(pid=4000, ppid=1, created=100.0)
        worker_fact = SimpleNamespace(pid=4001, ppid=4000, created=101.0)
        stranger_fact = SimpleNamespace(pid=9999, ppid=1, created=102.0)

        def ancestry(pid, _limit=32):
            if pid == 4000:
                return [host_fact]
            if pid == 4001:
                return [worker_fact, host_fact]
            if pid == 9999:
                return [stranger_fact]
            return []

        origins = operator_origin.OperatorOrigins(
            ledger, clock=lambda: now_box[0], ancestry=ancestry, ttl=900.0
        )
        return origins, ledger

    def test_verify_names_exact_failed_predicates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = _make_minimal_project(Path(tmp) / "proj")
            now_box = [1000.0]
            origins, _ledger = self._build_origins(now_box)
            text = "Fix widget delivery authority"
            issued = origins.issue(
                {"root": str(proj), "session": "sess-1", "host": "zaicode"},
                {"host_pid": 4000},
                text=text,
                event_id="turn-1",
                action="start",
            )
            self.assertTrue(issued["ok"], issued)
            proof = issued["proof"]
            reg = origins.register_worker(proof, {"host_pid": 4000}, 4001)
            self.assertTrue(reg["ok"], reg)
            digest = ingress_digest(text)
            worker_peer = SimpleNamespace(pid=4001)
            stranger_peer = SimpleNamespace(pid=9999)

            # 1. Valid worker verifies cleanly.
            ok_reply = origins.verify(
                {"project": str(proj), "request_digest": digest, "session": "sess-1", "proof": proof},
                worker_peer,
            )
            self.assertTrue(ok_reply["ok"], ok_reply)

            # 2. Unregistered worker -> worker_ancestry_mismatch.
            w_reply = origins.verify(
                {"project": str(proj), "request_digest": digest, "session": "sess-1", "proof": proof},
                stranger_peer,
            )
            self.assertFalse(w_reply["ok"])
            self.assertEqual(w_reply["failed_predicate"], "worker_ancestry_mismatch")

            # 3. Prior broker key generation -> key_generation_mismatch.
            foreign_proof = copy.deepcopy(proof)
            foreign_proof["provenance"]["kid"] = "broker-old00000000000000000000"
            k_reply = origins.verify(
                {"project": str(proj), "request_digest": digest, "session": "sess-1", "proof": foreign_proof},
                worker_peer,
            )
            self.assertFalse(k_reply["ok"])
            self.assertEqual(k_reply["failed_predicate"], "key_generation_mismatch")
            self.assertEqual(k_reply["carrier_kid"], "broker-old00000000000000000000")
            self.assertEqual(k_reply["live_kid"], "broker-live11111111111111111111")

            # 4. Tampered MAC under same kid -> mac_invalid.
            tampered = copy.deepcopy(proof)
            tampered["provenance"]["mac"] = "0" * 64
            m_reply = origins.verify(
                {"project": str(proj), "request_digest": digest, "session": "sess-1", "proof": tampered},
                worker_peer,
            )
            self.assertFalse(m_reply["ok"])
            self.assertEqual(m_reply["failed_predicate"], "mac_invalid")

            # 5. Expired proof -> expired.
            now_box[0] = 2500.0
            e_reply = origins.verify(
                {"project": str(proj), "request_digest": digest, "session": "sess-1", "proof": proof},
                worker_peer,
            )
            self.assertFalse(e_reply["ok"])
            self.assertEqual(e_reply["failed_predicate"], "expired")
            self.assertTrue(e_reply["expired"])

            # 6. Revoked proof -> revoked.
            origins.records[proof["nonce"]]["revoked"] = True
            r_reply = origins.verify(
                {"project": str(proj), "request_digest": digest, "session": "sess-1", "proof": proof},
                worker_peer,
            )
            self.assertFalse(r_reply["ok"])
            self.assertEqual(r_reply["failed_predicate"], "revoked")


class LauncherConsistencyAndRecoveryTests(unittest.TestCase):
    def test_prior_broker_key_classifies_stale_consistently_with_and_without_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = _make_minimal_project(Path(tmp) / "proj")
            text = "Не работает опять виджет, исправь."
            digest = ingress_digest(text)
            ingress_dir = proj / ".saipen" / "cache" / "ingress"
            ingress_dir.mkdir(parents=True, exist_ok=True)
            envelope = {
                "ingress_id": "ing-21006cfb400677c1",
                "message_id": "turn-1",
                "request_text": text,
                "request_digest": digest,
                "file_path": None,
                "file_digest": None,
                "session_id": "sess-audapack",
                "project_lineage": "lineage-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                "destination_op": "start",
                "consumed": False,
                "consumed_by": None,
                "consumed_at": None,
                "created_at": "2026-12-06T20:39:56Z",
                "witness": "operator_carrier",
                "declared_by": "host_ingress",
                "operator_origin": {
                    "schema": 1,
                    "kind": "operator-origin",
                    "action": "continue",
                    "request_digest": digest,
                    "session": "sess-audapack",
                    "issued": 1000.0,
                    "expires": 1900.0,
                    "provenance": {
                        "alg": "hmac-sha256",
                        "kid": "broker-old11111111111111111111",
                        "mac": "a" * 64,
                    },
                },
            }
            env_path = ingress_dir / "ing-21006cfb400677c1.json"
            env_path.write_text(json.dumps(envelope, indent=2), encoding="utf-8")

            fake_diag = {
                "ok": False,
                "failed_predicate": "key_generation_mismatch",
                "detail": "operator origin or delivering OS worker is unverified",
                "carrier_kid": "broker-old11111111111111111111",
                "live_kid": "broker-new22222222222222222222",
                "expired": True,
                "reply": {"ok": False, "code": "HOST_PROVENANCE_UNAVAILABLE"},
            }
            with mock.patch(
                "saipen_engine.host_authority_client.verify_operator_origin_detailed",
                return_value=fake_diag,
            ), mock.patch(
                "saipen_engine.host_authority_client.verify_operator_origin",
                return_value=False,
            ):
                with_sess = operator_task.witness(
                    text, env={"SAIPEN_HOST_SESSION": "sess-audapack"}, root=proj
                )
                without_sess = operator_task.witness(text, env={}, root=proj)

            for label, res in (("with_session", with_sess), ("without_session", without_sess)):
                self.assertEqual(res["code"], "HOST_PROVENANCE_UNAVAILABLE", label)
                self.assertEqual(res["provenance_classification"], "STALE_CARRIER_NOT_REUSABLE", label)
                self.assertEqual(res["failed_predicate"], "key_generation_mismatch", label)
                self.assertEqual(res["carrier_kid"], "broker-old11111111111111111111", label)
                self.assertEqual(res["live_kid"], "broker-new22222222222222222222", label)
                self.assertTrue(res["expired"], label)
                self.assertIn("key_generation_mismatch", res["recovery_action"], label)
                self.assertIn("saipen start --file", res["recovery_action"], label)

            # Envelope MUST remain unconsumed.
            saved = json.loads(env_path.read_text(encoding="utf-8"))
            self.assertFalse(saved["consumed"])

    def test_fresh_worker_ancestry_mismatch_stays_new_unverified_in_same_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = _make_minimal_project(Path(tmp) / "proj")
            text = "Fresh request in live session"
            digest = ingress_digest(text)
            ingress_dir = proj / ".saipen" / "cache" / "ingress"
            ingress_dir.mkdir(parents=True, exist_ok=True)
            envelope = {
                "ingress_id": "ing-fresh0000000001",
                "message_id": "turn-fresh",
                "request_text": text,
                "request_digest": digest,
                "file_path": None,
                "file_digest": None,
                "session_id": "sess-live",
                "project_lineage": "lineage-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                "destination_op": "start",
                "consumed": False,
                "consumed_by": None,
                "consumed_at": None,
                "created_at": "2026-12-07T14:00:00Z",
                "witness": "operator_carrier",
                "declared_by": "host_ingress",
                "operator_origin": {
                    "schema": 1,
                    "kind": "operator-origin",
                    "action": "start",
                    "request_digest": digest,
                    "session": "sess-live",
                    "issued": 9999999999.0,
                    "expires": 9999999999.0 + 900.0,
                    "provenance": {
                        "alg": "hmac-sha256",
                        "kid": "broker-live22222222222222222222",
                        "mac": "b" * 64,
                    },
                },
            }
            (ingress_dir / "ing-fresh0000000001.json").write_text(json.dumps(envelope), encoding="utf-8")

            fake_diag = {
                "ok": False,
                "failed_predicate": "worker_ancestry_mismatch",
                "detail": "operator origin or delivering OS worker is unverified",
                "carrier_kid": "broker-live22222222222222222222",
                "live_kid": "broker-live22222222222222222222",
                "expired": False,
                "reply": {"ok": False, "code": "HOST_PROVENANCE_UNAVAILABLE"},
            }
            with mock.patch(
                "saipen_engine.host_authority_client.verify_operator_origin_detailed",
                return_value=fake_diag,
            ), mock.patch(
                "saipen_engine.host_authority_client.verify_operator_origin",
                return_value=False,
            ):
                res = operator_task.witness(
                    text, env={"SAIPEN_HOST_SESSION": "sess-live"}, root=proj
                )
            self.assertEqual(res["provenance_classification"], "NEW_OPERATOR_EVENT_UNVERIFIED")
            self.assertEqual(res["failed_predicate"], "worker_ancestry_mismatch")
            self.assertIn("worker ancestry", res["recovery_action"])


class ConformanceSeparationTests(unittest.TestCase):
    def test_primary_debt_owner_outranks_incidental_blocker_mention(self) -> None:
        tickets = {
            "T-457": {
                "id": "T-457",
                "section": "## BLOCKED",
                "description": "[P1] log_provenance_marker E-2429",
                "fields": {
                    "verify": "structural-event-missing-op-marker",
                    "blocker": "OPERATOR_REQUIRED: E-2429 accepted legacy debt needs Decision B",
                },
            },
            "T-500": {
                "id": "T-500",
                "section": "## BLOCKED",
                "description": "[P2] # SAIHANDOFF — AUDAPACK widget delivery",
                "fields": {
                    "verify": "widget tests pass",
                    "blocker": "OPERATOR_REQUIRED: publication hold; SAIPEN conformance remains CURRENT_FAIL on E-1277 Decision B",
                },
            },
        }
        finding = {
            "finding_key": "6fde02bd21c6bddb",
            "rule_id": "log_provenance_marker",
            "subject_kind": "event",
            "subject_id": "E-1277",
            "subject_ref": ".saipen/logs/LOG-002.md:1085",
            "detail": "structural-event-missing-op-marker",
        }
        with mock.patch(
            "saipen_engine.finding_route._accepted_debt_scopes",
            return_value=([{"E-1277", "E-2429"}], None),
        ):
            resolved = finding_route.resolve(Path("."), finding, tickets)
        self.assertTrue(resolved["ok"], resolved)
        self.assertEqual(resolved["code"], "ROUTED_TO_OWNER")
        self.assertEqual(resolved["owner"], "T-457")
        self.assertFalse(resolved["owner_claimable"])

    def test_direct_blocker_hold_stays_ambiguous_instead_of_guessing(self) -> None:
        tickets = {
            "T-457": {
                "id": "T-457",
                "section": "## BLOCKED",
                "description": "[P1] log_provenance_marker E-2429",
                "fields": {
                    "verify": "structural-event-missing-op-marker",
                    "blocker": "OPERATOR_REQUIRED: E-2429 accepted legacy debt needs Decision B",
                },
            },
            "T-458": {
                "id": "T-458",
                "section": "## BLOCKED",
                "description": "[P2] dependent release hold",
                "fields": {
                    "verify": "release after E-1277",
                    "blocker": "HELD -- E-1277",
                },
            },
        }
        finding = {
            "finding_key": "6fde02bd21c6bddb",
            "rule_id": "log_provenance_marker",
            "subject_kind": "event",
            "subject_id": "E-1277",
            "subject_ref": ".saipen/logs/LOG-002.md:1085",
            "detail": "structural-event-missing-op-marker",
        }
        with mock.patch(
            "saipen_engine.finding_route._accepted_debt_scopes",
            return_value=([{"E-1277", "E-2429"}], None),
        ):
            resolved = finding_route.resolve(Path("."), finding, tickets)
        self.assertFalse(resolved["ok"], resolved)
        self.assertEqual(resolved["code"], "AMBIGUOUS", resolved)
        self.assertEqual(resolved["live"], ["T-457", "T-458"], resolved)

    def test_sealed_operator_debt_emits_narrow_blocker_while_active_log_stays_engineering_required(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = _make_minimal_project(Path(tmp) / "proj")
            (proj / ".saipen" / "BOARD.md").write_text(
                "# Board\n## DOING\n## TODO\n"
                "- [ ] T-510 [P1] Unrelated verified widget fix | verify: tests pass\n"
                "## DONE\n## BLOCKED\n"
                "- [ ] T-457 [P1] log_provenance_marker E-2429 | verify: structural-event-missing-op-marker "
                "| blocker: OPERATOR_REQUIRED: E-2429 accepted legacy debt needs native Decision B | blocker_scope: ticket\n",
                encoding="utf-8",
            )

            def _fake_status(subject_ref: str) -> dict:
                return {
                    "status": "CURRENT_FAIL",
                    "gate": "core",
                    "stale_reason": None,
                    "reason": "canonical validator reports FAIL for the current checkpoint",
                    "retry_blocked": False,
                    "retry_fingerprint": None,
                    "receipt": {
                        "receipt_id": "receipt-test000001",
                        "remediation_commands": [],
                        "blocking_findings": {
                            "status": "complete",
                            "problem_count": 1,
                            "problems": [
                                {
                                    "finding_key": "6fde02bd21c6bddb",
                                    "rule_id": "log_provenance_marker",
                                    "subject_kind": "event",
                                    "subject_id": "E-1277",
                                    "subject_ref": subject_ref,
                                    "detail": "structural-event-missing-op-marker",
                                    "severity": "problem",
                                }
                            ],
                        },
                    },
                }

            # 1. Sealed historical log owned by operator-blocked T-457 -> narrow typed blocker.
            with mock.patch(
                "saipen_engine.conformance.conformance_status",
                return_value=_fake_status(".saipen/logs/LOG-002.md:1085"),
            ), mock.patch(
                "saipen_engine.finding_route._accepted_debt_scopes",
                return_value=([{"E-1277", "E-2429"}], None),
            ):
                dec = conformance.conformance_decision(proj, gate="core")

            self.assertEqual(dec["status"], "CURRENT_FAIL")
            self.assertFalse(dec["healthy"])
            self.assertTrue(dec["historical_authority_debt_only"])
            self.assertEqual(dec["repair_status"], "OPERATOR_DEBT_BLOCKED")
            self.assertEqual(dec["narrow_blocker"]["class"], "HISTORICAL_AUTHORITY_DEBT")
            self.assertFalse(dec["narrow_blocker"]["blocks_unrelated_work"])
            self.assertEqual(dec["narrow_blocker"]["owners"], ["T-457"])

            # 2. Negative control: same rule in ACTIVE .saipen/LOG.md must stay ENGINEERING_REQUIRED.
            with mock.patch(
                "saipen_engine.conformance.conformance_status",
                return_value=_fake_status(".saipen/LOG.md:42"),
            ), mock.patch(
                "saipen_engine.finding_route._accepted_debt_scopes",
                return_value=([{"E-1277", "E-2429"}], None),
            ):
                dec_active = conformance.conformance_decision(proj, gate="core")

            self.assertFalse(dec_active["historical_authority_debt_only"])
            self.assertEqual(dec_active["repair_status"], "ENGINEERING_REQUIRED")
            self.assertIsNone(dec_active["narrow_blocker"])


if __name__ == "__main__":
    unittest.main()
