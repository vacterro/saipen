"""RE-1 (HUNT-060 / TEST-54): host application state must not decide identity.

RED (pre-fix): a PASS record on an unchanged tree was refused after the
ZAICODE desktop restarted because ``identity_environment`` hashed the app's
own state carriers (parity status/details, process label, CUA broker status)
and the launch shell's shape (``PATHEXT``, ``PSMODULEPATH``). Every other
identity leaf matched; only ``environment_sha256`` moved.

GREEN: those carriers can change in any combination without moving the
verification identity, the canonical child never observes the app-state
residue (T-2174's invariant: excluded from the digest means excluded from the
child), a launch-shape name stays in the child but out of the digest (T-1865's
contract for `SHELL`), a genuine environment change still invalidates
compatibility (T-1856's red control), identity-relevant host-surface paths
stay in the digest (the exclusion is not a namespace-wide blanket), and a
record captured under the previous rule refuses with the legible rule
sentence rather than a phantom host change.
"""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from unittest.mock import patch

from saipen_engine import verification_cache as cache
from saipen_engine.test_runner import (
    HOST_APPLICATION_RESIDUE_PREFIXES,
    HOST_APPLICATION_STATE_ENV,
    LAUNCHER_SHAPE_ENV,
    TestFamily,
    family_environment,
    identity_environment,
)

CONFIGURATION = {"environment_tools": []}
RESIDUE_SAMPLES = {
    "COMMANDER_INSTANCE": "9",
    "EFC_2052_1262719628": "0",
    "RG_GPU_FRAMEWORK_ENGINE_RESOURCEDIR": "C:/other",
    "VRAY_SEND_ANONYMOUS_FEEDBACK": "0",
}


class HostApplicationIdentityTests(unittest.TestCase):
    def test_app_state_carriers_do_not_decide_identity(self):
        baseline = {"PATH": "/usr/bin", "SAIPEN_TEST_MODE": "stable"}
        reference = cache.digest(identity_environment(baseline))
        mutants = {name: "carrier-value" for name in sorted(HOST_APPLICATION_STATE_ENV)}
        mutants.update(RESIDUE_SAMPLES)
        self.assertEqual(
            cache.digest(identity_environment({**baseline, **mutants})), reference
        )
        for name in HOST_APPLICATION_STATE_ENV:
            self.assertNotIn(name, identity_environment({**baseline, name: "x"}))
        for name in RESIDUE_SAMPLES:
            self.assertNotIn(name, identity_environment({**baseline, name: "x"}))

    def test_empty_carrier_is_the_same_identity_as_absent(self):
        """TEST-54 S6: a host that clears a variable must not split identity."""
        baseline = {"PATH": "/usr/bin"}
        reference = cache.digest(identity_environment(baseline))
        self.assertEqual(
            cache.digest(identity_environment({**baseline, "ZAICODE_PARITY_STATUS": ""})),
            reference,
        )

    def test_launcher_shape_stays_in_child_but_not_in_identity(self):
        env = {
            "PATH": "/usr/bin",
            "PATHEXT": ".EXE;.CPL",
            "PSMODULEPATH": "C:/Modules",
        }
        projected = identity_environment(env)
        for name in LAUNCHER_SHAPE_ENV:
            self.assertNotIn(name, projected)
        with patch.dict(os.environ, env, clear=True):
            child = family_environment(TestFamily("identity", ("python",), 1))
        self.assertEqual(child.get("PATHEXT"), ".EXE;.CPL")
        self.assertEqual(child.get("PSMODULEPATH"), "C:/Modules")

    def test_app_state_never_reaches_the_canonical_child(self):
        env = {
            "PATH": "/usr/bin",
            **{name: "x" for name in HOST_APPLICATION_STATE_ENV},
            **RESIDUE_SAMPLES,
        }
        with patch.dict(os.environ, env, clear=True):
            child = family_environment(TestFamily("identity", ("python",), 1))
        leaked = [
            name
            for name in child
            if name in HOST_APPLICATION_STATE_ENV
            or name.startswith(HOST_APPLICATION_RESIDUE_PREFIXES)
        ]
        self.assertEqual(leaked, [])

    def test_a_genuine_environment_change_still_invalidates(self):
        reference = cache.digest(identity_environment({"PATH": "/usr/bin"}))
        self.assertNotEqual(
            cache.digest(identity_environment({"PATH": "/opt/bin"})), reference
        )
        self.assertNotEqual(
            cache.digest(
                identity_environment({"PATH": "/usr/bin", "SAIPEN_TEST_MODE": "DIFFERENT"})
            ),
            reference,
        )

    def test_identity_relevant_host_surface_names_stay_in_identity(self):
        """The exclusion is the launching app's state, not a namespace blanket.

        `ZCODE_WINDOWS_APP_INSTALL_DIR` names the install under verification
        (test_t2310 resolves the real bundle through it), so it must keep
        deciding compatibility.
        """
        env = {
            "PATH": "/usr/bin",
            "ZCODE_WINDOWS_APP_INSTALL_DIR": "C:/zcode",
            "ZAICODE_INSTALL_ROOT": "C:/zaicode",
        }
        projected = identity_environment(env)
        self.assertEqual(projected.get("ZCODE_WINDOWS_APP_INSTALL_DIR"), "C:/zcode")
        self.assertEqual(projected.get("ZAICODE_INSTALL_ROOT"), "C:/zaicode")

    def test_a_pre_rule_record_refuses_with_the_rule_sentence(self):
        record = cache.capture(Path(__file__).resolve().parent.parent, CONFIGURATION)
        record = {**record, "identity_rule": "canonical-child-3"}
        reason = cache.incompatibility(record)
        self.assertIsNotNone(reason)
        self.assertIn("canonical-child-3", reason)
        self.assertIn(cache.IDENTITY_RULE, reason)
        self.assertIn("re-run", reason)


if __name__ == "__main__":
    unittest.main()
