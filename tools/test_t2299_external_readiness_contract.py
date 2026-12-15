"""T-2299: the SAI Accounts external closure re-proves its own contract.

T-1653 was closed `external_implementation` against SAI Accounts
(``lineage-ded945ae8243480ab1bfee73baeb29c6``) at ``T-289@d93b212f``. The
EX-000073 receipt lived under the per-machine, un-shipped
``.saipen/recovery/conformance/external/`` and was lost with that directory,
so the DONE row cited provenance no longer present on this machine.

The repair is a RE-RESOLUTION, and a re-resolution needs an executed local
check of the external implementation -- never an assertion that the receipt
"used to exist". This module is that check: it reads the pinned commit out of
the external project's own git history and proves the readiness-separation
contract that T-1653 records:

    SAI Accounts reports SAIPEN-runtime readiness separately from provider
    and project readiness, and a managed account is not READY while
    `saipen host machine status --json` is not MACHINE_RUNTIME_READY.

`SaipenReadinessHere` probes through the machine launcher; `CmdSaipenReadiness`
reads exactly ``machine.json.saipen_runtime_ready``, marks the runtime fact
READY only on a literal true, STALE on a STALE code and UNAVAILABLE otherwise,
and refuses the account's READY verdict with RUNTIME_UNAVAILABLE/RUNTIME_STALE.

The external repository is located by ``SAIPEN_SAITULS_HOME`` or the default
machine layout; a machine that does not carry it skips -- no verdict is
claimed about an implementation the run could not read. The negative control
weakens the source in memory and requires the same checker to refuse it, so
green means the assertions are connected, not that the file merely exists.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import unittest
from pathlib import Path

EXTERNAL_AUTHORITY = "lineage-ded945ae8243480ab1bfee73baeb29c6"
EXTERNAL_IMPLEMENTATION = "d93b212f2c27763a62b00fc2641755a43a6f4004"
EXTERNAL_WORK = "T-289"
SOURCE_PATH = "Scripts/accounts/SaiAccounts.cs"

DEFAULT_ROOTS = (
    Path("V:/___VAC/__K/__CODE/__SAITULS"),
    Path(__file__).resolve().parents[3] / "__SAITULS",
)


def external_root() -> Path | None:
    """The SAI Accounts checkout this machine carries, or None."""
    candidate = os.environ.get("SAIPEN_SAITULS_HOME", "").strip()
    roots = ([Path(candidate)] if candidate else []) + list(DEFAULT_ROOTS)
    for root in roots:
        if (root / ".git").exists() and (root / SOURCE_PATH).is_file():
            return root
    return None


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(
        ["git", "-C", str(root), "-c", f"safe.directory={root}", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=120,
    )


def pinned_source(root: Path) -> str:
    show = _git(root, "show", f"{EXTERNAL_IMPLEMENTATION}:{SOURCE_PATH}")
    if show.returncode != 0:
        raise AssertionError(
            f"{EXTERNAL_IMPLEMENTATION} does not carry {SOURCE_PATH}: "
            f"{(show.stderr or '').strip()[:300]}"
        )
    return show.stdout


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text)


#: Each anchor is one clause of T-1653's contract, quoted from the pinned
#: source. Whitespace is normalised before matching so a reflow cannot make
#: the check lie about behaviour it cannot see.
CONTRACT_ANCHORS = (
    # 1. The probe runs the machine runtime through the agent's launcher.
    'Set(o, "machine", SaipenJson(launcher, "host machine status --json", workdir));',
    # 2. The exact readiness field is consumed -- not a proxy, not exit code.
    'bool ready = object.Equals(Dig(probe, "machine", "json", "saipen_runtime_ready"), true);',
    # 3. READY is the literal-true branch and nothing else.
    'if (ready) runtimeState = "READY";',
    # 4. A non-ready runtime is a separate, named fact.
    'Set(facts, "saipen_runtime", Pairs("state", runtimeState));',
    # 5. Provider authentication is its own fact.
    'Set(facts, "credentials", Pairs("present", present));',
    # 6. Project access is its own fact.
    'Set(facts, "project_access", Pairs("status", ast,',
    # 7. An unreachable runtime refuses the account's READY verdict.
    'if (runtimeState == "UNAVAILABLE" && verdict == null) verdict = "RUNTIME_UNAVAILABLE";',
    # 8. A stale runtime refuses it too, under its own name.
    'if (runtimeState == "STALE" && verdict == null) verdict = "RUNTIME_STALE";',
)


def contract_problems(source: str) -> list[str]:
    """Absent anchors for the T-1653 readiness-separation contract."""
    flat = _flat(source)
    return [anchor for anchor in CONTRACT_ANCHORS if _flat(anchor) not in flat]


class ExternalReadinessContractTests(unittest.TestCase):
    def setUp(self):
        root = external_root()
        if root is None:
            self.skipTest(
                "SAI Accounts checkout not present; no claim about "
                f"{EXTERNAL_IMPLEMENTATION} is made on this machine"
            )
        self.root = root
        self.source = pinned_source(root)

    def test_pinned_implementation_carries_the_readiness_separation(self):
        problems = contract_problems(self.source)
        self.assertEqual(
            problems,
            [],
            "the pinned SAI Accounts implementation no longer carries "
            "T-1653's readiness-separation contract; missing anchors: "
            + "; ".join(problems),
        )

    def test_pinned_commit_is_ancestry_proven(self):
        # The external resolver proves ancestry too; this keeps a direct run
        # from claiming a commit the repository merely contains.
        ancestry = _git(
            self.root, "merge-base", "--is-ancestor", EXTERNAL_IMPLEMENTATION, "HEAD"
        )
        self.assertEqual(
            ancestry.returncode,
            0,
            f"{EXTERNAL_IMPLEMENTATION} is not an ancestor of the checkout HEAD: "
            f"{(ancestry.stderr or '').strip()[:300]}",
        )

    def test_negative_control_flags_a_weakened_source(self):
        # EXECUTION-DELIBERATE-RED: drop the one line that reads the machine
        # runtime's readiness. The contract must stop holding -- otherwise the
        # anchors above prove presence, not the behaviour T-1653 records.
        weakened = self.source.replace(
            'bool ready = object.Equals(Dig(probe, "machine", "json", "saipen_runtime_ready"), true);',
            'bool ready = true;',
            1,
        )
        self.assertNotEqual(weakened, self.source, "red control did not alter the source")
        self.assertNotEqual(
            contract_problems(weakened),
            [],
            "the checker accepted a source that no longer reads "
            "saipen_runtime_ready",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
