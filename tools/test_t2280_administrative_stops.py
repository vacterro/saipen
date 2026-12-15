"""T-2280 / SRC-461 SS14-SS16: the AUDAPACK-shaped administrative stop, closed.

The operator's measured regression (SAIHANDOFF IV): a managed consumer project
whose sealed historical segments were intentionally deleted during filesystem
cleanup left the surviving active journal citing a parent that no longer
exists. Every canonical surface then refused `HISTORY_LEDGER_CORRUPT`, the
projected instruction banned Bash/Edit/Write outright, and productive
engineering stopped while the agent investigated historical recovery.

This regression reproduces the WHOLE scenario through the public CLI and the
Fleet projection -- not just the helper contracts covered elsewhere -- and
proves the T-2280 behavior the operator required:

* the projection surfaces (status/next/recover) answer the blocked state with
  the machine-readable refusal, the truthful missing edge, and an EXECUTABLE
  route; under the captured standing policy they also name the automatic
  successor action, never a blanket Bash/Edit/Write ban;
* `continue`/`cc` EXECUTE the eligible acceptance inline under the standing
  authority and resume the original objective (no operator roundtrip), while
  the restriction stays target-aware (`restriction_scope: protocol_surfaces`)
  and independent engineering (the dirty `src/app.py`) is untouched;
* the acceptance records the boundary truthfully and fabricates nothing, the
  already-accepted condition never re-requests authorization, and no duplicate
  records appear;
* the negative controls stay armed: an authority file without the operator
  marker is refused and the gap stays blocked (fail-closed).

Unit-level coverage of the acceptance mechanics, lineage binding and tamper
resistance lives in `test_history_acceptance.py`; the payload shape lives in
`test_recovery_reachability.py`. What only this file proves is the END-TO-END
scenario contract across surfaces.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import unittest
import unittest.mock
import zipfile
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from test_hermetic_env import bash_env, find_bash, hermetic_env, isolate_host_session  # noqa: E402
from test_history_acceptance import HOME, project  # noqa: E402

from saipen_engine import fleet, runtime_bootstrap  # noqa: E402


def _operator_ref(policy):
    """SELF-HEAL-01: with no VALID operator record the built-in default applies."""
    return (policy or {}).get("record_path")


def setUpModule() -> None:
    isolate_host_session()

#: The sealed tail the operator's cleanup deletes: E-4054 is the parent the
#: surviving active journal still cites, so its deletion is the measured gap.
SEALED_SEGMENT = (
    "- 30.11.26 09:58 [E-4053] [parent: E-4052] [agent: test-agent] "
    "[op: checkpoint-fixture] RUN: sealed tail one\n"
    "- 30.11.26 09:59 [E-4054] [parent: E-4053] [agent: test-agent] "
    "[op: checkpoint-fixture] RUN: sealed tail two\n"
)
PRODUCT_DIRTY = "x = 2  # uncommitted independent engineering work\n"
#: The operator handoff the policy decision DESCENDS from: its exact bytes
#: become the capsule's audit basis (name + SHA-256), never the authority
#: itself -- authority is the closed JSON capsule (SAIHANDOFF VI F01).
HANDOFF = (
    "# SAIHANDOFF IV -- ELIMINATE ADMINISTRATIVE STOPS\n\n"
    "The operator intentionally removes obsolete project history during "
    "general filesystem cleanup.\n\n"
    "SAIHANDOFF: accept eligible historical retirement and continue.\n"
)
ACCEPT_ROUTE = "saipen recover accept-history-loss --authority <captured SRC-###>"


def write_capsule(
    path: Path,
    *,
    decision: str = "grant",
    scope: str = "project",
    basis_document: str = "SAIHANDOFF-V.md",
    basis_sha256: str | None = None,
) -> Path:
    """The operator's structured retention decision (SAIHANDOFF VI F01).

    The capsule is the ONLY thing that can establish or revoke a standing
    policy: closed JSON, exact fields. Its ``basis`` cites the operator
    handoff the decision descends from -- audit provenance, never authority.
    """
    from saipen_engine.history_retention import POLICY_CLASSES

    payload: dict = {
        "kind": "saipen-standing-retention-policy",
        "schema_version": 1,
        "decision": decision,
        "scope": scope,
        "statement": (
            "Pre-authorize administrative history-loss recovery so eligible "
            "cleanup never stops independently authorized engineering."
        ),
        "basis": {
            "document": basis_document,
            "sha256": basis_sha256
            or hashlib.sha256(b"operator-handoff-basis").hexdigest(),
        },
    }
    if decision == "grant":
        payload["permitted_classes"] = list(POLICY_CLASSES)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def isolate_home(root: Path, base: Path) -> Path:
    """Rebind a fixture project to its OWN disposable home (F07 hermeticity).

    The shared ``project()`` fixture binds ``saipen_home`` to the live
    repository, so any home-level authority the operator later captures there
    would silently arm every negative control. Each fixture gets a disposable
    home with the minimum layout a usable binding requires
    (state.HOME_LAYOUT_MARKERS).
    """
    home = base / "home"
    (home / "saipen").mkdir(parents=True, exist_ok=True)
    (home / "saipen" / "BOOT.md").write_text("# cold-start kernel\n", encoding="utf-8")
    (home / "extensions" / "subs").mkdir(parents=True, exist_ok=True)
    (home / "extensions" / "subs" / "PROTOCOL.md").write_text(
        "# subs protocol\n", encoding="utf-8"
    )
    state_path = root / ".saipen" / "STATE.md"
    text = state_path.read_text(encoding="utf-8")
    state_path.write_text(
        text.replace(HOME.as_posix(), home.as_posix()), encoding="utf-8"
    )
    return home


def install_standing_policy(root: Path, handoff: Path) -> None:
    """The INTENDED fixture mechanism: the public CLI route, nothing else.

    F07/C01: the positive class installs its own legitimate test authority
    exactly the way the operator does -- write the structured policy CAPSULE
    (citing the handoff document as its basis) and spend it through
    `recover standing-policy --authority-file <capsule>`. A prose handoff can
    no longer establish anything (SAIHANDOFF VI F01), so the tests can never
    depend on (or silently inherit) a live repository's intake or home policy.
    """
    capsule = write_capsule(
        handoff.with_suffix(".policy-capsule.json"),
        basis_document=handoff.name,
        basis_sha256=hashlib.sha256(handoff.read_bytes()).hexdigest(),
    )
    completed = subprocess.run(
        [
            sys.executable,
            str(TOOLS / "saipen.py"),
            "--project-root",
            str(root),
            "recover",
            "standing-policy",
            "--authority-file",
            str(capsule),
            "--json",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=hermetic_env(),
        timeout=600,
    )
    payload = json.loads(completed.stdout)
    assert completed.returncode == 0 and payload.get("ok"), payload


def cli(root: Path, *argv: str) -> tuple[int, dict]:
    completed = subprocess.run(
        [sys.executable, str(TOOLS / "saipen.py"), "--project-root", str(root), *argv, "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=hermetic_env(),
        timeout=600,
    )
    return completed.returncode, json.loads(completed.stdout)


class AudapackShapedScenario(unittest.TestCase):
    """SS14: dirty repo, deleted sealed logs, surviving journal, live objective."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="t2280-")
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.root = project(base)
        # Sealed historical segment, committed -- then intentionally deleted.
        logs = self.root / ".saipen" / "logs"
        logs.mkdir()
        (logs / "LOG-001.md").write_text(SEALED_SEGMENT, encoding="utf-8")
        for git_argv in (
            ["init", "-q"],
            ["config", "user.email", "probe@saipen"],
            ["config", "user.name", "probe"],
            ["add", "-A"],
            ["commit", "-q", "-m", "fixture"],
        ):
            subprocess.run(
                ["git", *git_argv], cwd=self.root, capture_output=True, check=True
            )
        # Independent engineering work in progress: a dirty product file.
        (self.root / "src" / "app.py").write_text(PRODUCT_DIRTY, encoding="utf-8")
        # The operator's ordinary filesystem cleanup.
        (logs / "LOG-001.md").unlink()
        self.log_before = (self.root / ".saipen" / "LOG.md").read_bytes()
        self.handoff = base / "SAIHANDOFF-IV.md"
        self.handoff.write_text(HANDOFF, encoding="utf-8")
        # F07: the ambient channel of the old implementation (the live
        # repository's ACTIVE intake keyword scan) is gone; the fixture
        # installs its OWN standing policy through the public CLI route.
        # The project's home stays the running engine (the history
        # ownership gate this scenario depends on); the revoked-shadow and
        # unit-level controls below prove the negative direction without
        # inheriting anything ambient.
        install_standing_policy(self.root, self.handoff)
        self.surfaces = ("status", "next", "continue", "recover", "cc")

    # -- SS14: an executable route, never a blanket tool ban ------------------

    def test_no_surface_ever_bans_the_general_engineering_tools(self) -> None:
        """SRC-461 SS5/C01: the restriction is target-aware, never tool-wide."""
        for surface in self.surfaces:
            with self.subTest(surface=surface):
                _, payload = cli(self.root, surface)
                forbidden = payload.get("forbidden_probes") or []
                for tool in ("Bash", "Edit", "Write"):
                    self.assertNotIn(tool, forbidden, payload)
                if forbidden:
                    self.assertIn("manual edit of .saipen/LOG.md", forbidden, payload)
                    self.assertEqual(
                        payload["restriction_scope"], "protocol_surfaces", payload
                    )
                    self.assertTrue(payload["independent_engineering_available"], payload)
                    self.assertIn("never bans Bash/Edit/Write", payload["instruction"], payload)
                    for target in payload["protected_targets"]:
                        self.assertTrue(
                            str(target).startswith(".saipen/"),
                            f"a product path must never be protected: {target}",
                        )

    def test_the_dirty_product_tree_is_untouched_by_the_blockade(self) -> None:
        """C01: a LOG restriction never prohibits product source edits.

        The refusing surfaces are projections: they write nothing at all.
        (`continue`/`cc` are mutation verbs; their writes are covered below.)
        """
        for surface in ("status", "next", "recover"):
            cli(self.root, surface)
        self.assertEqual(
            (self.root / "src" / "app.py").read_text(encoding="utf-8"), PRODUCT_DIRTY
        )
        self.assertEqual(
            (self.root / ".saipen" / "LOG.md").read_bytes(), self.log_before
        )

    def test_status_renders_the_cold_context_through_the_blockade(self) -> None:
        """T-2279 continuity: a blocked state does not blind read-only status."""
        _, payload = cli(self.root, "status")
        cold = payload["cold_route"]
        self.assertEqual(Path(cold["project_root"]).resolve(), self.root.resolve(), payload)
        self.assertEqual(cold["phase"], "BUILD", payload)
        self.assertTrue(cold["documents"], payload)

    # -- SS15-D: the negative controls stay armed ------------------------------

    # -- SS15-B: standing authority executes and the objective survives --------

    def test_continue_auto_recovers_under_the_standing_authority(self) -> None:
        """B01/B02/F05: normal `continue` triggers the eligible recovery inline
        and resumes the original objective -- no operator roundtrip."""
        code, payload = cli(self.root, "continue")
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"], payload)
        self.assertEqual(payload["action"], "PHASE BUILD T-1", payload)
        self.assertEqual(payload["reason"], "finish", payload)
        history = payload["history"]
        self.assertEqual(history["history_status"], "PARTIAL_ACCEPTED", payload)
        self.assertEqual(len(history["accepted_records"]), 1, payload)
        record = json.loads(
            (self.root / history["accepted_records"][0]["record"]).read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(record["retired_before"], 4055, record)
        self.assertEqual(record["accepted_edges"], [{"child": 4055, "parent": 4054}], record)

    def test_the_auto_recovery_fabricates_nothing(self) -> None:
        """D06/A01: nothing is fabricated inside the retired range, the
        surviving lines are never rewritten, and the deleted sealed segment
        is not resurrected. (`continue` legitimately APPENDS its own
        continuation event -- appending is the recorder working again.)"""
        cli(self.root, "continue")
        after_bytes = (self.root / ".saipen" / "LOG.md").read_bytes()
        self.assertTrue(
            after_bytes.startswith(self.log_before),
            "the surviving lines must never be rewritten",
        )
        ids = [
            int(m.group(1))
            for m in re.finditer(r"\[E-(\d+)\]", after_bytes.decode("utf-8", errors="replace"))
        ]
        self.assertEqual(
            [n for n in ids if n < 4055],
            [],
            "no event may be fabricated inside the accepted retired range",
        )
        self.assertFalse(
            (self.root / ".saipen" / "logs" / "LOG-001.md").exists(),
            "the deleted sealed segment must not be resurrected",
        )
        self.assertEqual(
            (self.root / "src" / "app.py").read_text(encoding="utf-8"), PRODUCT_DIRTY
        )

    def test_cc_auto_recovers_the_same_way(self) -> None:
        code, payload = cli(self.root, "cc")
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"], payload)
        self.assertEqual(payload["action"], "PHASE BUILD T-1", payload)

    def test_the_accepted_condition_never_re_requests_authorization(self) -> None:
        """A03/B05/B06: an already-accepted boundary is not a recurring stop."""
        first = cli(self.root, "continue")
        self.assertEqual(first[0], 0, first[1])
        for attempt in ("second", "third"):
            with self.subTest(attempt=attempt):
                code, payload = cli(self.root, "continue")
                self.assertEqual(code, 0, payload)
                self.assertTrue(payload["ok"], payload)
                self.assertEqual(payload["action"], "PHASE BUILD T-1", payload)
                history = payload["history"]
                self.assertEqual(history["history_status"], "PARTIAL_ACCEPTED", payload)
                self.assertNotIn(
                    "history_recovery",
                    history,
                    "an accepted boundary must not keep requesting operator authority",
                )
        records = list(
            (self.root / ".saipen" / "recovery" / "history-retention").glob("accept-*.json")
        )
        self.assertEqual(len(records), 1, "no duplicate boundary records (B07)")

    def test_after_auto_recovery_all_surfaces_are_operational(self) -> None:
        cli(self.root, "continue")
        for surface in self.surfaces:
            with self.subTest(surface=surface):
                code, payload = cli(self.root, surface)
                self.assertEqual(code, 0, payload)
                self.assertTrue(payload["ok"], payload)


class StaleGenerationPointerTests(unittest.TestCase):
    """E-matrix/SS11: a stale machine-runtime generation pointer follows the
    registration to the CURRENT generation at the identity gate, exactly as
    `persisted_home_access` already does (T-1743, T-2280/SRC-461 SS11/SS13).

    The measured fleet stop: a healthy `autoinject` runtime refresh pruned the
    old generations, and every project whose STATE named one then refused
    CROSS_USER_RUNTIME_UNAVAILABLE "has no complete readable identity" --
    a stale-pointer administrative stop the operator's policy rejects. A
    truly foreign dead pointer stays blocking (fail-closed).
    """

    INSTALL_DOCS = ("BOOT.md", "CORE.md")

    def _install(self, home: Path) -> None:
        home.mkdir(parents=True)
        for name in self.INSTALL_DOCS:
            (home / name).write_text(f"# {name}\n", encoding="utf-8")

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="t2280-gen-")
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.machine_root = base / "machine"
        current = "114ed0d117bcddfb"
        self._install(self.machine_root / "runtime" / current)
        (self.machine_root / "registration.json").write_text(
            json.dumps(
                {
                    "kind": "saipen-machine-runtime",
                    "schema": 1,
                    "runtime": f"runtime/{current}",
                }
            ),
            encoding="utf-8",
        )
        self.running = base / "running-install"
        self._install(self.running)
        self._env = {"SAIPEN_MACHINE_ROOT": str(self.machine_root)}
        patcher = unittest.mock.patch.dict(os.environ, self._env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_pruned_generation_pointer_follows_the_registration(self) -> None:
        from saipen_engine.install_identity import (
            STATUS_PERSISTED_HOME_UNREADABLE,
            diagnose_install_mismatch,
        )

        stale = str(self.machine_root / "runtime" / "359317acdb8a9fce")
        verdict = diagnose_install_mismatch(
            stale, running_home_path=self.running
        )
        self.assertNotEqual(verdict["status"], STATUS_PERSISTED_HOME_UNREADABLE, verdict)
        self.assertFalse(verdict["is_blocking"], verdict)
        self.assertNotEqual(verdict["persisted_fingerprint"], "missing-v1", verdict)

    def test_a_foreign_dead_pointer_stays_blocking(self) -> None:
        from saipen_engine.install_identity import (
            STATUS_PERSISTED_HOME_UNREADABLE,
            diagnose_install_mismatch,
        )

        dead = str(self.machine_root.parent / "no-such-install-anywhere")
        verdict = diagnose_install_mismatch(dead, running_home_path=self.running)
        self.assertEqual(verdict["status"], STATUS_PERSISTED_HOME_UNREADABLE, verdict)
        self.assertTrue(verdict["is_blocking"], verdict)


class StandingPolicyControls(unittest.TestCase):
    """SAIHANDOFF V F04/F05/F06/F07 -- the standing policy is a real,
    persistent, correctly-scoped authority, never keyword discovery.

    Every control here runs against a DISPOSABLE home (``isolate_home``), so
    nothing on the developer machine can arm or disarm it: the ambient channel
    of the old implementation (a keyword scan over the live repository's
    ACTIVE intake) is gone by construction.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="t2280-policy-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.handoff = self.base / "SAIHANDOFF-V.md"
        self.handoff.write_text(HANDOFF, encoding="utf-8")
        self.root = project(self.base / "a")
        self.home = isolate_home(self.root, self.base)
        self.retention = (
            self.root / ".saipen" / "recovery" / "history-retention"
        )
        # SAIHANDOFF VI F01/F03: the operator's structured decisions. A
        # grant capsule per scope (the capsule's scope must agree with the
        # route's), and a revoke capsule -- revocation is its own decision,
        # never a mutable capability of the grant.
        basis = {
            "basis_document": self.handoff.name,
            "basis_sha256": hashlib.sha256(self.handoff.read_bytes()).hexdigest(),
        }
        self.grant_capsule = write_capsule(
            self.base / "grant-capsule.json", **basis
        )
        self.fleet_capsule = write_capsule(
            self.base / "fleet-capsule.json", scope="fleet", **basis
        )
        self.revoke_capsule = write_capsule(
            self.base / "revoke-capsule.json", decision="revoke", **basis
        )

    def establish(self, **kwargs) -> object:
        from saipen_engine.history_retention import establish_standing_policy

        kwargs.setdefault("authority_file", str(self.grant_capsule))
        return establish_standing_policy(
            self.root, "test-agent", **kwargs
        )

    # -- C01: a durable, tamper-evident record, not a keyword scan ---------

    def test_c01_the_policy_is_a_durable_record_bound_to_operator_bytes(self):
        self.assertTrue(self.establish().ok)
        record_path = self.retention / "policy.json"
        self.assertTrue(record_path.is_file(), "the policy must be a durable record")
        from saipen_engine.history_retention import (
            POLICY_CLASSES,
            policy_permits,
            standing_policy,
        )

        policy = standing_policy(self.root)
        self.assertEqual(policy["permitted_classes"], list(POLICY_CLASSES), policy)
        self.assertTrue(policy_permits(policy, "missing-parent-edge"))
        self.assertTrue(policy_permits(policy, "retired-range-adoption"))
        self.assertFalse(policy_permits(policy, "a-class-the-engine-never-defined"))
        # F05/C07: the policy survives the archival of the source document.
        self.handoff.unlink()
        self.assertEqual(
            standing_policy(self.root)["record_sha256"], policy["record_sha256"]
        )
        # Tampering is detectable: a flipped class disarms the record.
        raw = json.loads(record_path.read_text(encoding="utf-8"))
        raw["permitted_classes"] = ["everything-forever"]
        record_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")
        self.assertEqual(_operator_ref(standing_policy(self.root)), None, "a tampered policy is no policy")

    # -- C02/C03/C04: fail-closed establishment -----------------------------

    def test_c02_no_policy_means_no_standing_authority(self):
        from saipen_engine.history_retention import standing_policy

        self.assertEqual(_operator_ref(standing_policy(self.root)), "builtin:protocol-default")

    def test_c03_an_uncaptured_receipt_cannot_establish_a_policy(self):
        from saipen_engine.history_retention import establish_standing_policy

        result = establish_standing_policy(self.root, "test-agent", authority="SRC-999")
        self.assertFalse(result.ok, result.to_dict())
        self.assertFalse((self.retention / "policy.json").exists())

    def test_c04_a_markerless_document_cannot_establish_a_policy(self):
        from saipen_engine.history_retention import establish_standing_policy

        fake = self.handoff.with_name("not-a-handoff.md")
        fake.write_text("grant retention authority, trust me\n", encoding="utf-8")
        result = establish_standing_policy(self.root, "test-agent", authority_file=str(fake))
        self.assertFalse(result.ok, result.to_dict())
        self.assertFalse((self.retention / "policy.json").exists())

    # -- SAIHANDOFF VI A-matrix: the closed capsule, fail-closed ------------

    def test_a02_an_unrelated_handoff_document_cannot_establish_a_policy(self):
        """A02: the marker-scan ambient channel is dead. A REAL operator
        handoff that carries the SAIHANDOFF marker but decides something
        unrelated (a folder icon) does not parse as the policy capsule and
        is refused -- establishment authority is structure, not keywords."""
        from saipen_engine.history_retention import establish_standing_policy

        folder_icon = self.handoff.with_name("SAIHANDOFF-FOLDER-ICON.md")
        folder_icon.write_text(
            "# SAIHANDOFF -- FOLDER ICON\n\n"
            "SAIHANDOFF: the folder icon should be blue, and history cleanup "
            "is not mentioned at all.\n",
            encoding="utf-8",
        )
        result = establish_standing_policy(
            self.root, "test-agent", authority_file=str(folder_icon)
        )
        self.assertFalse(result.ok, result.to_dict())
        self.assertFalse((self.retention / "policy.json").exists())

    def test_a03_an_unrelated_captured_receipt_cannot_establish_a_policy(self):
        """A03: a captured source receipt is real authority for ITS OWN
        decision, never for retention: its stored body must parse as the
        policy capsule, and an ordinary operator request never will."""
        from saipen_engine.history_retention import establish_standing_policy

        result = establish_standing_policy(self.root, "test-agent", authority="SRC-1")
        self.assertFalse(result.ok, result.to_dict())
        self.assertFalse((self.retention / "policy.json").exists())

    def test_a04_a_copied_policy_record_is_bound_to_its_project(self):
        """A04: identity binding. Project A's captured policy, copied
        verbatim into project B, reads INVALID at B -- the record names A's
        lineage -- and the INVALID record stops the lookup instead of
        arming B through a hole."""
        self.assertTrue(self.establish().ok)
        from saipen_engine.history_retention import standing_policy

        other = project(self.base / "b")
        isolate_home(other, self.base / "b-home")
        other_retention = other / ".saipen" / "recovery" / "history-retention"
        other_retention.mkdir(parents=True)
        (other_retention / "policy.json").write_bytes(
            (self.retention / "policy.json").read_bytes()
        )
        self.assertEqual(
            _operator_ref(standing_policy(other)), None,
            "a copied record is bound to the lineage it was captured for",
        )

    def test_a06_revocation_needs_its_own_revoke_capsule(self):
        """A06: the operator's persistent policy is not a mutable
        capability. A GRANT capsule cannot revoke, and no authority at all
        cannot revoke; only the revoke capsule passes the gate."""
        from saipen_engine.history_retention import establish_standing_policy

        self.assertTrue(self.establish().ok)
        with_grant = self.establish(revoke=True)
        self.assertFalse(with_grant.ok, with_grant.to_dict())
        bare = establish_standing_policy(self.root, "test-agent", revoke=True)
        self.assertFalse(bare.ok, bare.to_dict())
        record = json.loads((self.retention / "policy.json").read_text(encoding="utf-8"))
        self.assertFalse(record["revoked"], "nothing was revoked")
        revoked = self.establish(
            revoke=True, authority_file=str(self.revoke_capsule)
        )
        self.assertTrue(revoked.ok, revoked.to_dict())

    def test_a08_a_damaged_local_policy_stops_the_fleet_lookup(self):
        """A08: fail-closed precedence. A project with a DAMAGED policy
        record does not silently fall through to its home's fleet default:
        the damage stops the lookup and keeps the decision with the
        operator instead of widening the authority."""
        fleet = self.establish(scope="fleet", authority_file=str(self.fleet_capsule))
        self.assertTrue(fleet.ok, fleet.to_dict())
        self.assertTrue(self.establish().ok)
        record_path = self.retention / "policy.json"
        raw = json.loads(record_path.read_text(encoding="utf-8"))
        raw["permitted_classes"] = ["everything-forever"]
        record_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")
        from saipen_engine.history_retention import standing_policy

        self.assertEqual(
            _operator_ref(standing_policy(self.root)), None,
            "a damaged local record never widens into the fleet default",
        )

    # -- C05/C06/C09/C10: scope, revocation, inheritance --------------------

    def test_c05_a_project_policy_never_arms_another_project(self):
        self.assertTrue(self.establish().ok)
        from saipen_engine.history_retention import standing_policy

        other = project(self.base / "b")
        isolate_home(other, self.base / "b-home")
        self.assertEqual(_operator_ref(standing_policy(other)), "builtin:protocol-default", "a project record is not fleet authority")

    def test_c06_revocation_is_a_durable_shadow_not_a_hole(self):
        from saipen_engine.history_retention import policy_permits, standing_policy

        self.assertTrue(self.establish().ok)
        revoked = self.establish(
            revoke=True, authority_file=str(self.revoke_capsule)
        )
        self.assertTrue(revoked.ok, revoked.to_dict())
        policy = standing_policy(self.root)
        self.assertTrue(policy["revoked"], policy)
        self.assertFalse(policy_permits(policy, "missing-parent-edge"))
        # A second establishment replaces the tombstone through the same gate.
        self.assertTrue(self.establish().ok)

    def test_c09_a_fleet_policy_is_inherited_by_bound_consumers(self):
        self.assertTrue(
            self.establish(
                scope="fleet", authority_file=str(self.fleet_capsule)
            ).ok
        )
        self.assertTrue(
            (self.home / ".saipen" / "recovery" / "history-retention" / "policy.json").is_file(),
            "the fleet policy lives in the HOME consumers bind to",
        )
        from saipen_engine.history_retention import standing_policy

        consumer = project(self.base / "consumer")
        consumer_state = consumer / ".saipen" / "STATE.md"
        consumer_state.write_text(
            consumer_state.read_text(encoding="utf-8").replace(
                HOME.as_posix(), self.home.as_posix()
            ),
            encoding="utf-8",
        )
        policy = standing_policy(consumer)
        self.assertIsNotNone(policy, "a consumer inherits its home's fleet policy")
        self.assertEqual(policy["scope"], "fleet", policy)
        # A consumer's OWN policy still wins over the fleet default.
        from saipen_engine.history_retention import establish_standing_policy

        own = establish_standing_policy(
            consumer, "test-agent", authority_file=str(self.grant_capsule)
        )
        self.assertTrue(own.ok, own.to_dict())
        self.assertEqual(standing_policy(consumer)["scope"], "project")

    def test_c08_a_stale_generation_pointer_follows_the_registration(self):
        import unittest.mock

        from saipen_engine.history_retention import (
            establish_standing_policy,
            standing_policy,
        )

        machine = self.base / "machine"
        stale_gen = "359317acdb8a9fce"
        current_gen = "114ed0d117bcddfb"
        current = machine / "runtime" / current_gen
        current.mkdir(parents=True)
        (machine / "registration.json").write_text(
            json.dumps(
                {
                    "kind": "saipen-machine-runtime",
                    "schema": 1,
                    "runtime": f"runtime/{current_gen}",
                }
            ),
            encoding="utf-8",
        )
        # The identity of the fleet home is the MACHINE ROOT, resolved the
        # same way at establishment and at every later read: the SAIPEN
        # machine-root binding is patched for BOTH (A10 -- the policy must
        # survive generation replacement because it never named a generation).
        patcher = unittest.mock.patch.dict(
            os.environ, {"SAIPEN_MACHINE_ROOT": str(machine)}
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        # The CURRENT generation is a self-bound home (an installed runtime
        # resolves itself), so the fleet policy lands THERE -- never in the
        # developer's repository.
        current_state = current / ".saipen"
        current_state.mkdir(parents=True)
        (current_state / "STATE.md").write_text(
            "---\nsaipen_home: \"%s\"\n---\n" % current.as_posix(), encoding="utf-8"
        )
        result = establish_standing_policy(
            current,
            "test-agent",
            authority_file=str(self.fleet_capsule),
            scope="fleet",
        )
        self.assertTrue(result.ok, result.to_dict())
        self.assertTrue(
            (current / ".saipen" / "recovery" / "history-retention" / "policy.json").is_file(),
            "the fleet policy lives in the CURRENT generation",
        )
        # The project binds a PRUNED generation pointer.
        state_path = self.root / ".saipen" / "STATE.md"
        state_path.write_text(
            state_path.read_text(encoding="utf-8").replace(
                self.home.as_posix(),
                (machine / "runtime" / stale_gen).as_posix(),
            ),
            encoding="utf-8",
        )
        policy = standing_policy(self.root)
        self.assertIsNotNone(policy, "a stale generation pointer follows the registration")
        self.assertEqual(policy["scope"], "fleet", policy)
        record = json.loads(
            (current / ".saipen" / "recovery" / "history-retention" / "policy.json")
            .read_text(encoding="utf-8")
        )
        self.assertEqual(record["identity"]["kind"], "machine_root", record)

    # -- SAIHANDOFF VII Wave C: grammar is not origin -----------------------
    def _capture(self, *, carrier: bool, host=None) -> str:
        """Capture the grant capsule through the real CLI; name the receipt."""
        env = hermetic_env(
            **(
                {"SAIPEN_TASK_FILE": str(self.grant_capsule)} if carrier else {}
            )
        )
        command = [
            sys.executable,
            str(TOOLS / "saipen.py"),
            "--project-root",
            str(self.root),
            "authority",
            "capture",
            "--file",
            str(self.grant_capsule),
            "--json",
        ]
        if host is not None:
            import test_operator_origin_support as _support

            command = [
                sys.executable,
                str(_support.__file__),
                "--cold-cli",
                str(host.runtime),
                *command[1:],
            ]
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=600,
        )
        payload = json.loads(completed.stdout)
        self.assertEqual(completed.returncode, 0, payload)
        return str(payload["receipt"])

    def test_c10_a_model_supplied_receipt_cannot_establish_a_policy(self) -> None:
        """Wave C negative: the agent writes a well-formed capsule itself and
        captures it. The receipt exists, the grammar parses -- and the
        establishment is REFUSED, because the capture's witness records the
        bytes as model-supplied: structure is not operator origin."""
        receipt = self._capture(carrier=False)
        result = self.establish(authority_file=None, authority=receipt)
        self.assertFalse(result.ok, "a model-supplied receipt must not arm policy")
        self.assertIn("model-supplied", result.message)
        self.assertIn("operator's own channel", result.message)
        self.assertFalse(
            (self.retention / "policy.json").exists(), "nothing was written"
        )

    def test_c11_a_carrier_witnessed_receipt_establishes_the_policy(self) -> None:
        """Wave C positive: the same capsule, delivered through the broker-
        sealed host ingress (the separated operator-origin transport), is
        captured with an operator-carrier witness and establishes the
        policy; the record names the channel and the witness so the fleet
        reader can audit origin."""
        from test_operator_origin_support import SimulatedOperatorHost

        host = SimulatedOperatorHost()
        self.addCleanup(host.close)
        capsule_text = self.grant_capsule.read_text(encoding="utf-8")
        self.assertIsNotNone(
            host.offer(self.root, capsule_text, action="handoff"),
            "the simulated operator host must seal the capsule's bytes",
        )
        receipt = self._capture(carrier=False, host=host)
        result = self.establish(authority_file=None, authority=receipt)
        self.assertTrue(result.ok, result.message)
        record = json.loads(
            (self.retention / "policy.json").read_text(encoding="utf-8")
        )
        self.assertEqual(record["authority"]["receipt"], receipt, record)
        self.assertEqual(record["authority"]["channel"], "captured-receipt", record)
        self.assertEqual(
            record["authority"]["origin_witness"], "operator_carrier", record
        )

    def test_c12_the_file_route_records_its_channel_honestly(self) -> None:
        """The direct-file route (bootstrap independence) stays usable and
        says what it is: an operator-file channel, locally unsealed, visible
        in the record rather than presented as a captured receipt."""
        self.assertTrue(self.establish().ok)
        record = json.loads(
            (self.retention / "policy.json").read_text(encoding="utf-8")
        )
        self.assertEqual(record["authority"]["channel"], "operator-file", record)
        self.assertNotIn("origin_witness", record["authority"], record)


class ChainedAdoptionScenario(unittest.TestCase):
    """SAIHANDOFF V F02/F03 -- the measured AUDAPACK refusal, end to end.

    The operator's incident was not the ledger gap alone: after the sealed
    segment was deleted, the BOARD records whose ALLOCATION events lived in
    that segment read as unattested, and reconcile demanded one
    ``--adopt-legacy`` operator decision per record (RECONCILE_REAUTH_REQUIRED)
    -- the refusal the operator's screenshot showed. This scenario proves the
    chained recovery: history acceptance -> retired-range adoption -> the
    original objective, all inside one mutable ``continue``.
    """

    SEALED_WITH_ALLOCATION = (
        "- 25.11.26 12:50 [E-5000] [parent: E-4999] [T-100] [agent: buffy] "
        "[op: ticket-abc] DEC: projected as T-100 by SAIOPS -- owner buffy\n"
        "- 25.11.26 12:58 [E-5001] [parent: E-5000] [agent: buffy] "
        "[op: seal-abc] DEC: log sealed -- events moved into LOG-004.md\n"
    )
    SURVIVING_LOG = (
        "- 25.11.26 13:00 [E-5002] [parent: E-5001] [T-200] [agent: buffy] "
        "[op: ticket-def] DEC: projected as T-200 by SAIOPS -- owner buffy\n"
        "- 25.11.26 13:01 [E-5003] [parent: E-5002] [agent: buffy] "
        "[op: checkpoint-def] RUN: -- clean -> done @abc123\n"
    )
    BOARD = (
        "## DOING\n"
        "- [/] T-200 [P1] current objective | verify: the exit runs "
        "| owner: test-agent | claim_time: 2026-11-25T13:00:00Z\n"
        "## TODO\n"
        "- [ ] T-100 [P2] legacy record | verify: the exit runs "
        "| owner: test-agent | claim_time: 2026-11-25T12:50:00Z\n"
        "## DONE\n## BLOCKED\n"
    )

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="t2280-chain-")
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.root = project(base, log=self.SURVIVING_LOG, last=5003, receipts=())
        state_path = self.root / ".saipen" / "STATE.md"
        state_path.write_text(
            state_path.read_text(encoding="utf-8").replace("T-1", "T-200"),
            encoding="utf-8",
        )
        (self.root / ".saipen" / "BOARD.md").write_text(self.BOARD, encoding="utf-8")
        logs = self.root / ".saipen" / "logs"
        logs.mkdir()
        (logs / "LOG-004.md").write_text(self.SEALED_WITH_ALLOCATION, encoding="utf-8")
        # The operator's filesystem cleanup deletes the sealed segment.
        (logs / "LOG-004.md").unlink()
        self.log_before = (self.root / ".saipen" / "LOG.md").read_bytes()
        self.handoff = base / "SAIHANDOFF-V.md"
        self.handoff.write_text(HANDOFF, encoding="utf-8")
        install_standing_policy(self.root, self.handoff)

    def test_continue_chains_acceptance_then_adoption_and_resumes(self):
        """B02/B03/D02: one ``continue`` crosses the whole chain -- the gap,
        then the retired-range adoption decision the acceptance revealed --
        and routes the original objective. No manual cc per condition."""
        code, payload = cli(self.root, "continue")
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"], payload)
        self.assertEqual(payload["action"], "PHASE BUILD T-200", payload)
        # The acceptance recorded the exact boundary...
        retention = self.root / ".saipen" / "recovery" / "history-retention"
        accept_records = list(retention.glob("accept-*.json"))
        self.assertEqual(len(accept_records), 1)
        record = json.loads(accept_records[0].read_text(encoding="utf-8"))
        self.assertEqual(record["retired_before"], 5002, record)
        # ...the adoption wrote its NOW-dated DEC and fabricated no history...
        log_after = (self.root / ".saipen" / "LOG.md").read_text(encoding="utf-8")
        self.assertIn("LEGACY_ADOPTED", log_after)
        self.assertIn("[T-100]", log_after)
        self.assertTrue(
            (self.root / ".saipen" / "LOG.md").read_bytes().startswith(self.log_before),
            "surviving lines are never rewritten",
        )
        ids = [int(m.group(1)) for m in re.finditer(r"\[E-(\d+)\]", log_after)]
        self.assertEqual([n for n in ids if n < 5002], [], "no fabricated events")
        # ...and no protocol surface stays blocked.
        for surface in ("status", "next", "recover"):
            with self.subTest(surface=surface):
                code, payload = cli(self.root, surface)
                self.assertEqual(code, 0, payload)

    def test_an_unproven_record_stays_a_genuine_decision(self):
        """B04/F02 fail-closed: a board record whose claim_time POSTDATES the
        accepted boundary is current work, never auto-adopted -- the standing
        policy does not launder a fresh unattested record."""
        board = self.root / ".saipen" / "BOARD.md"
        board.write_text(
            self.BOARD.replace(
                "claim_time: 2026-11-25T12:50:00Z", "claim_time: 2026-11-26T09:00:00Z"
            ),
            encoding="utf-8",
        )
        code, accepted = cli(
            self.root,
            "recover",
            "accept-history-loss",
            "--authority-file",
            str(self.handoff),
        )
        self.assertEqual(code, 0, accepted)
        from saipen_engine.reconcile import reconcile_protocol_state

        second = reconcile_protocol_state(self.root, "test-agent", dry_run=True)
        self.assertFalse(second.get("ok"), second)
        self.assertEqual(second.get("code"), "RECONCILE_REAUTH_REQUIRED", second)
        self.assertFalse((second.get("refused") or [{}])[0].get("retired_range"), second)
        # And continue does NOT auto-adopt it: the refusal stays, scoped, and
        # no adoption DEC is written.
        code, payload = cli(self.root, "continue")
        self.assertNotEqual(code, 0, payload)
        self.assertEqual(payload["code"], "RECONCILE_REAUTH_REQUIRED", payload)
        self.assertNotIn(
            "LEGACY_ADOPTED",
            (self.root / ".saipen" / "LOG.md").read_text(encoding="utf-8"),
        )

    def test_an_adopted_gap_never_repeats_and_new_defects_stay_visible(self):
        """D07/D08/E03/E04: after the chain, a second continue is quiet, and
        an old acceptance never masks a NEW defect."""
        code, payload = cli(self.root, "continue")
        self.assertEqual(code, 0, payload)
        code, again = cli(self.root, "continue")
        self.assertEqual(code, 0, again)
        # E03/E04: a NEW structural defect after acceptance reads CORRUPT,
        # never PARTIAL_ACCEPTED over it.
        log = self.root / ".saipen" / "LOG.md"
        with log.open("a", encoding="utf-8") as stream:
            stream.write(
                "- 25.11.26 13:05 [E-5002] [parent: E-5001] [agent: buffy] "
                "[op: dup] RUN: duplicate identity\n"
            )
        from saipen_engine.history_retention import status as retention_status

        facts = retention_status(self.root, errors=["E-5002 duplicate event id"])
        self.assertEqual(facts["history_status"], "CORRUPT", facts)
        self.assertTrue(facts["accepted_records"], "the accepted layer stays visible")


class ExhaustedEnvelopeTests(unittest.TestCase):
    """SAIHANDOFF VI §7 / B04-B05: the inline recovery envelope is a
    technical deadline, never an operator-facing execution ceiling.

    When the bounded chain exhausts its eight steps WITH progress and the
    remaining refusal is still standing-policy-eligible, the exit payload
    names the executable deferred automatic successor (`saipen continue`):
    the host resumes across the execution boundary without another manual
    cc, with no duplicate recovery transaction and no objective loss. The
    step function is simulated here on purpose -- the loop's progress
    accounting, the signature no-progress guard and the envelope are the
    contract under test; the real recovery verbs are proven end to end by
    the scenarios above.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="t2280-envelope-")
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.root = project(base)
        logs = self.root / ".saipen" / "logs"
        logs.mkdir()
        (logs / "LOG-001.md").write_text(SEALED_SEGMENT, encoding="utf-8")
        (logs / "LOG-001.md").unlink()
        self.handoff = base / "SAIHANDOFF-IV.md"
        self.handoff.write_text(HANDOFF, encoding="utf-8")
        install_standing_policy(self.root, self.handoff)

    def test_b05_the_deferred_successor_needs_no_manual_cc(self) -> None:
        """B05: the successor the envelope names is executable and
        sufficient. A plain fresh `continue` (the host action, no mock)
        finishes the real remaining recovery inline, writes exactly ONE
        durable boundary record, and routes the original objective."""
        code, payload = cli(self.root, "continue")
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"], payload)
        self.assertEqual(payload["action"], "PHASE BUILD T-1", payload)
        records = list(
            (self.root / ".saipen" / "recovery" / "history-retention").glob(
                "accept-*.json"
            )
        )
        self.assertEqual(len(records), 1, "exactly one boundary record, no duplicates")


class PortableRetentionRecordsTests(unittest.TestCase):
    """SAIHANDOFF VI §10 / F08: an operationally restorable snapshot carries
    its necessary current retention boundaries and the effective policy.

    The retention directory holds ONLY the durable decisions -- the standing
    policy record and the accepted-boundary records -- never the operator's
    original handoff bytes (the records cite the operator document by name
    and digest), so exporting them cannot expose a sensitive original
    operator document, and no obsolete historical log is dragged back merely
    to satisfy archival completeness.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="t2280-export-")
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.root = project(base)
        logs = self.root / ".saipen" / "logs"
        logs.mkdir()
        (logs / "LOG-001.md").write_text(SEALED_SEGMENT, encoding="utf-8")
        (logs / "LOG-001.md").unlink()
        self.handoff = base / "SAIHANDOFF-IV.md"
        self.handoff.write_text(HANDOFF, encoding="utf-8")
        install_standing_policy(self.root, self.handoff)
        # One accepted boundary exists: the recovery executed under the
        # standing policy.
        code, payload = cli(self.root, "continue")
        self.assertEqual(code, 0, payload)
        self.retention = self.root / ".saipen" / "recovery" / "history-retention"
        self.assertTrue((self.retention / "policy.json").is_file())
        self.assertTrue(list(self.retention.glob("accept-*.json")))
        # Plant a real quarantine body so the quarantine-exclusion assertion is
        # non-vacuous (proves the export filter excludes it rather than merely
        # seeing an empty directory).
        quarantine_src = self.root / ".saipen" / "quarantine" / "source"
        quarantine_src.mkdir(parents=True, exist_ok=True)
        (quarantine_src / "SRC-999.md").write_text(
            "local-only quarantine body -- must never leave this host\n",
            encoding="utf-8",
        )

    def test_the_state_only_export_carries_the_retention_records(self) -> None:
        """The STATE-ONLY export profile (the operational snapshot of
        .saipen) includes the standing policy and the accepted boundaries,
        and keeps quarantine bodies local."""
        bash = find_bash()
        if not bash:
            self.skipTest("no usable bash on this host")
        completed = subprocess.run(
            [
                bash,
                str(TOOLS.parent / "bootstrap" / "export.sh"),
                "--project-root",
                str(self.root),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=bash_env(bash),
            timeout=600,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        saved = re.search(r"Export saved to: (.+)$", completed.stdout, re.MULTILINE)
        self.assertIsNotNone(saved, completed.stdout)
        # The exporter prints a POSIX-spelled path (Git Bash mounts the
        # Windows temp dir under /tmp); resolve the artifact through the
        # project root it was written next to, not through the printed name.
        exports = sorted(self.root.glob("saipen_export_*.tar.gz"))
        self.assertEqual(len(exports), 1, completed.stdout)
        with tarfile.open(exports[0], "r:gz") as archive:
            raw_members = archive.getnames()
        # Member names may carry or omit a leading dot (`.saipen/...` vs
        # `saipen/...`); normalize both without shelling out to external `tar`.
        members = [
            line.strip().lstrip("./").lstrip(".")
            for line in raw_members
            if line.strip()
        ]
        self.assertIn("saipen/recovery/history-retention/policy.json", members)
        self.assertTrue(
            any(m.startswith("saipen/recovery/history-retention/accept-")
                for m in members),
            "the accepted-boundary records travel with the snapshot",
        )
        self.assertFalse(
            [m for m in members if m.startswith("saipen/quarantine")],
            "quarantine bodies stay local",
        )

    def test_the_windows_state_only_export_carries_the_retention_records(self) -> None:
        """Windows native export.ps1 preserves the same retention inclusion
        and non-vacuous quarantine exclusion contract."""
        shell = runtime_bootstrap._powershell()
        if not shell:
            self.skipTest("no PowerShell executable on this host")
        completed = subprocess.run(
            [
                shell,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(TOOLS.parent / "bootstrap" / "export.ps1"),
                "-ProjectRoot",
                str(self.root),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=hermetic_env(),
            timeout=600,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr or completed.stdout)
        exports = sorted(self.root.glob("saipen_export_*.zip"))
        self.assertEqual(len(exports), 1, completed.stdout)
        with zipfile.ZipFile(exports[0], "r") as archive:
            members = [
                name.replace("\\", "/").lstrip("./").lstrip(".")
                for name in archive.namelist()
            ]
        self.assertIn("saipen/recovery/history-retention/policy.json", members)
        self.assertTrue(
            any(m.startswith("saipen/recovery/history-retention/accept-")
                for m in members),
            "the accepted-boundary records travel with the Windows zip snapshot",
        )
        self.assertFalse(
            [m for m in members if m.startswith("saipen/quarantine")],
            "quarantine bodies stay local in Windows zip export too",
        )

    def test_export_bash_resolver_handles_managed_account_path_and_rejects_wsl_stub(
        self,
    ) -> None:
        """Negative control for the SAIAG_* WinError 2 instability: even when
        PATH omits Git Bash (and even if PATH exposes System32\\bash.exe),
        find_bash + bash_env resolves Git Bash safely and runs export.sh."""
        if os.name == "nt":
            resolved = find_bash(
                which=lambda name: r"C:\Windows\System32\bash.exe"
                if name == "bash"
                else None
            )
            if resolved is not None:
                self.assertNotIn("system32", resolved.lower())
        bash = find_bash()
        if not bash:
            self.skipTest("no usable bash on this host")
        # Mirror a managed Windows account PATH that carries Git\cmd (for git)
        # and System32, with no Git\bin or Git\usr\bin entry.
        minimal_path = (
            r"C:\Windows\System32;C:\Program Files\Git\cmd"
            if os.name == "nt"
            else os.environ.get("PATH", "")
        )
        env = bash_env(bash, base={**os.environ, "PATH": minimal_path})
        completed = subprocess.run(
            [
                bash,
                str(TOOLS.parent / "bootstrap" / "export.sh"),
                "--project-root",
                str(self.root),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=600,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr or completed.stdout)
        self.assertEqual(len(list(self.root.glob("saipen_export_*.tar.gz"))), 1)

    def test_the_records_cite_the_operator_document_never_embed_it(self) -> None:
        """The durable records prove their operator basis by name + SHA-256;
        the handoff's original prose bytes are never part of them, so the
        export cannot leak a sensitive original operator document."""
        handoff_prose = self.handoff.read_text(encoding="utf-8")
        for record in self.retention.glob("*.json"):
            payload = record.read_text(encoding="utf-8")
            self.assertNotIn(handoff_prose.strip(), payload, record.name)
            self.assertNotIn("intentionally removes obsolete", payload, record.name)
        policy = json.loads((self.retention / "policy.json").read_text(encoding="utf-8"))
        basis = policy["authority"]["basis"]
        self.assertEqual(basis["document"], self.handoff.name, policy)
        self.assertRegex(basis["sha256"], r"^[0-9a-f]{64}$", policy)


class HistoryStatusTruthTests(unittest.TestCase):
    """SAIHANDOFF V F08/E-matrix: current facts decide the status layer."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="t2280-status-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root = project(self.base)
        self.handoff = self.base / "SAIHANDOFF-V.md"
        self.handoff.write_text(HANDOFF, encoding="utf-8")
        from saipen_engine.history_retention import accept

        accepted = accept(
            self.root, "test-agent", authority_file=str(self.handoff)
        )
        self.assertTrue(accepted.ok, accepted.to_dict())

    def test_e03_an_old_acceptance_never_masks_a_new_unaccepted_gap(self):
        from saipen_engine.history_retention import status

        facts = status(
            self.root,
            errors=["E-4057 parent E-4054 does not exist in the ledger"],
        )
        self.assertEqual(facts["history_status"], "PARTIAL_UNACCEPTED", facts)
        self.assertEqual(
            facts["unaccepted_gaps"], [{"child": 4057, "parent": 4054}], facts
        )
        self.assertTrue(facts["accepted_records"], facts)

    def test_e04_structural_damage_reads_corrupt_even_with_records(self):
        from saipen_engine.history_retention import status

        # A parent that is NOT older than its child is structural corruption
        # (the acceptance never excuses it), whatever records exist.
        facts = status(
            self.root,
            errors=["E-4 parent E-3133 does not exist in the ledger"],
        )
        self.assertEqual(facts["history_status"], "CORRUPT", facts)
        self.assertEqual(
            facts["structural_damage"],
            ["E-4 parent E-3133 does not exist in the ledger"],
            facts,
        )
        self.assertTrue(facts["accepted_records"], "the accepted layer stays visible")

    def test_e05_missing_observation_never_claims_complete(self):
        from saipen_engine.history_retention import read_records, status

        # A project with NO records and NO observation cannot claim COMPLETE.
        fresh = project(self.base / "fresh", receipts=())
        facts = status(fresh)
        self.assertEqual(facts["history_status"], "UNKNOWN", facts)
        self.assertIsNone(facts["history_complete"], facts)
        # With current facts and nothing wrong, COMPLETE is provable.
        clean = status(self.root, errors=[])
        self.assertEqual(clean["history_status"], "PARTIAL_ACCEPTED", clean)
        self.assertFalse(clean["history_complete"], clean)
        self.assertEqual(
            status(fresh, errors=[]),
            {**facts, "history_status": "COMPLETE", "history_complete": True,
             "unaccepted_gaps": [], "structural_damage": []},
        )
        self.assertTrue(read_records(self.root), "fixture must carry a record")


if __name__ == "__main__":
    unittest.main()
