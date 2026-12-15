"""T-2292 / SAIHANDOFF IX Wave A: a usable home binding never oscillates.

The measured oscillation (all three legs in one day, E-25434 -> E-25437 ->
E-25523): two legitimate SAIPEN installs of ONE release generation -- the
editable source carrying pending deltas, and its installed skill projection
-- hold different engine bytes, and every CLI invocation whose executing
engine was not the STATE-named home silently converged the binding onto the
executing engine. Alternate invocation flipped the pointer each time, three
times, in both directions.

Pinned here in a controlled fixture:

- generation parsing and the upgrade decision matrix;
- a USABLE, same-generation, byte-divergent named home is refused by
  `rebind-home --auto` under HOME_STABLE instead of converged: the named
  home keeps the binding;
- a strictly NEWER executing generation still upgrades a usable home (the
  stale-generation recovery T-1425 relies on);
- a DEAD home still converges onto the executing engine;
- the operator's explicit `saipen rebind-home <path>` still moves a healthy
  binding deliberately;
- an alternate-install `continue` leaves the recorded binding untouched --
  the exact leg that produced E-25434/E-25437/E-25523.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import test_t1614_future_gate as H  # noqa: E402
from saipen_engine import machine_runtime  # noqa: E402
from saipen_engine.install_identity import (  # noqa: E402
    STATUS_DIVERGENT,
    diagnose_install_mismatch,
    generation_upgrade,
    install_generation,
)
from saipen_engine.state import parse_frontmatter  # noqa: E402
from test_hermetic_env import isolate_host_session  # noqa: E402

ENGINE = TOOLS / "saipen.py"


def setUpModule() -> None:
    isolate_host_session()


def an_install(target: Path, *, version: str = "8.1.3", diverge: bool = False) -> Path:
    """A complete SAIPEN install of its own; optionally byte-divergent.

    The surface is this tree's shipped surface; `diverge` changes one engine
    byte AFTER the copy so two installs of the same VERSION carry different
    fingerprints -- exactly the dev source versus its installed projection.
    """
    target.mkdir(parents=True)
    machine_runtime._project_surface(ROOT, target)
    (target / "VERSION").write_text(version + "\n", encoding="utf-8")
    if diverge:
        marker = target / "tools" / "saipen_engine" / "install_identity.py"
        text = marker.read_text(encoding="utf-8")
        marker.write_text(text + "\n# fixture byte divergence for T-2292\n", encoding="utf-8")
    return target


class _Scratch(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="saipen-t2292-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def project_naming(self, home: Path, *, intent: str = "converge") -> Path:
        base, project = H._project(intent=intent)
        self.addCleanup(shutil.rmtree, base, True)
        state = project / ".saipen" / "STATE.md"
        recorded = 'saipen_home: "' + str(home).replace("\\", "\\\\") + '"'
        lines = []
        for line in state.read_text(encoding="utf-8").splitlines():
            if line.startswith("saipen_home:"):
                lines.append(recorded)
            elif line.startswith("execution_intent: converge"):
                lines.append(line)
                lines.append("converge_target: crew")
            else:
                lines.append(line)
        state.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return project

    def recorded_home(self, project: Path) -> str:
        fields, _error = parse_frontmatter(
            (project / ".saipen" / "STATE.md").read_text(encoding="utf-8")
        )
        return str((fields or {}).get("saipen_home"))

    def ask(self, argv: list, project: Path, cwd: Path | None = None, env: dict | None = None) -> dict:
        run_env = {**os.environ, **env} if env else None
        proc = subprocess.run(
            [*argv, "--json"],
            capture_output=True,
            cwd=str(cwd or project),
            env=run_env,
            timeout=240,
            check=False,
        )
        try:
            return json.loads(proc.stdout.decode("utf-8", "replace"))
        except ValueError:
            return {
                "code": f"UNPARSED rc={proc.returncode}",
                "detail": (proc.stderr or proc.stdout).decode("utf-8", "replace")[-600:],
            }


class GenerationParsingTests(unittest.TestCase):
    def test_a_release_version_parses_into_a_tuple(self):
        self.assertEqual(install_generation_value("8.1.3"), (8, 1, 3))

    def test_garbage_and_missing_versions_do_not_parse(self):
        self.assertIsNone(install_generation_value("not-a-version"))
        self.assertIsNone(install_generation_value(""))
        self.assertIsNone(install_generation_value("8.1.x"))

    def test_a_bare_numeric_version_parses(self):
        self.assertEqual(install_generation_value("8"), (8,))


def install_generation_value(version: str):
    holder = Path(tempfile.mkdtemp(prefix="saipen-t2292-gen-"))
    try:
        (holder / "VERSION").write_text(version + "\n", encoding="utf-8")
        return install_generation(holder)
    finally:
        shutil.rmtree(holder, True)


class UpgradeMatrixTests(_Scratch):
    def test_same_generation_divergent_installs_do_not_upgrade(self):
        named = an_install(self.tmp / "named")
        running = an_install(self.tmp / "running", diverge=True)
        diag = diagnose_install_mismatch(str(named), running_home_path=str(running))
        self.assertEqual(diag["status"], STATUS_DIVERGENT)
        self.assertTrue(diag["is_blocking"])
        self.assertFalse(generation_upgrade(diag))

    def test_a_strictly_newer_running_generation_upgrades_through_a_registered_channel(self):
        named = an_install(self.tmp / "named-old", version="8.1.3")
        running = an_install(self.tmp / "running-new", version="8.1.4", diverge=True)
        root = self.tmp / "ProgramData" / "SAI" / "SAIPEN"
        # SRC-471:R003 (F03): the version tuple ORDERS the upgrade; a
        # REGISTERED ownership channel OWNS it. The running install is the
        # registered machine runtime's source root, so the channel is
        # legitimate -- the stale-generation recovery T-1425 relies on.
        report = machine_runtime.install(running, root, python=sys.executable)
        # The install reports the interpreter-profile boundary on this
        # host; the REGISTRATION is the ownership fact the upgrade decision
        # consumes, and it names the running install as the source root.
        registration = machine_runtime.read_registration(root)
        self.assertEqual(str(registration.get("source_root")), str(running))
        with mock.patch.dict(os.environ, {machine_runtime.ENV_ROOT: str(root)}):
            diag = diagnose_install_mismatch(str(named), running_home_path=str(running))
            self.assertEqual(diag["status"], STATUS_DIVERGENT)
            self.assertTrue(generation_upgrade(diag))

    def test_an_unregistered_newer_install_never_upgrades(self):
        # SRC-471:R003 (F03): a numerically higher VERSION is not
        # installation provenance. With no registered channel owning the
        # running engine, the binding stays where the project put it.
        named = an_install(self.tmp / "named-old2", version="8.1.3")
        running = an_install(self.tmp / "running-new2", version="8.1.4", diverge=True)
        with mock.patch.dict(os.environ, {machine_runtime.ENV_ROOT: ""}):
            diag = diagnose_install_mismatch(str(named), running_home_path=str(running))
            self.assertEqual(diag["status"], STATUS_DIVERGENT)
            self.assertFalse(generation_upgrade(diag))

    def test_an_older_running_generation_never_upgrades(self):
        named = an_install(self.tmp / "named-new", version="8.1.4")
        running = an_install(self.tmp / "running-old", version="8.1.3", diverge=True)
        diag = diagnose_install_mismatch(str(named), running_home_path=str(running))
        self.assertEqual(diag["status"], STATUS_DIVERGENT)
        self.assertFalse(generation_upgrade(diag))

    def test_a_missing_generation_is_treated_as_stable(self):
        named = an_install(self.tmp / "named")
        (named / "VERSION").write_text("garbage\n", encoding="utf-8")
        running = an_install(self.tmp / "running", version="8.1.4", diverge=True)
        diag = diagnose_install_mismatch(str(named), running_home_path=str(running))
        self.assertEqual(diag["status"], STATUS_DIVERGENT)
        self.assertFalse(generation_upgrade(diag))


class UsableHomeIsStableTests(_Scratch):
    """The E-25434/E-25437/E-25523 shape: usable, same generation, divergent."""

    def test_auto_refuses_instead_of_converging_a_healthy_binding(self):
        from saipen_engine.operations import rebind_home_auto

        named = an_install(self.tmp / "named")
        running = an_install(self.tmp / "running", diverge=True)
        project = self.project_naming(named)
        result = rebind_home_auto(project, "tester", engine_root=running)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "HOME_STABLE")
        self.assertEqual(Path(self.recorded_home(project)).resolve(), named.resolve())

    def test_auto_still_upgrades_a_stale_generation_through_a_registered_channel(self):
        from saipen_engine.operations import rebind_home_auto

        named = an_install(self.tmp / "named-old", version="8.1.3")
        running = an_install(self.tmp / "running-new", version="8.1.4", diverge=True)
        # SRC-471:R003 (F03): the upgrade is provenance-aware -- a newer
        # VERSION alone is not authority. The running install must be an
        # owned channel: here the registered machine runtime's source root.
        root = self.tmp / "ProgramData" / "SAI" / "SAIPEN"
        machine_runtime.install(running, root, python=sys.executable)
        registration = machine_runtime.read_registration(root)
        self.assertEqual(str(registration.get("source_root")), str(running))
        project = self.project_naming(named)
        with mock.patch.dict(os.environ, {machine_runtime.ENV_ROOT: str(root)}):
            result = rebind_home_auto(project, "tester", engine_root=running)
        self.assertTrue(result.ok, result.to_dict())
        self.assertNotEqual(result.code, "HOME_STABLE")
        # The binding moved onto a PROVEN candidate (this host may prove a
        # different one than the fixture when real installs are present).
        self.assertNotEqual(
            Path(self.recorded_home(project)).resolve(), named.resolve()
        )

    def test_auto_never_upgrades_through_an_unregistered_newer_install(self):
        from saipen_engine.operations import rebind_home_auto

        named = an_install(self.tmp / "named-old2", version="8.1.3")
        running = an_install(self.tmp / "running-new2", version="8.1.4", diverge=True)
        project = self.project_naming(named)
        with mock.patch.dict(os.environ, {machine_runtime.ENV_ROOT: ""}):
            result = rebind_home_auto(project, "tester", engine_root=running)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "HOME_STABLE")
        self.assertEqual(Path(self.recorded_home(project)).resolve(), named.resolve())

    def test_auto_still_recovers_a_dead_home(self):
        from saipen_engine.operations import rebind_home_auto

        gone = self.tmp / "gone" / "saipen-home"
        running = an_install(self.tmp / "running", diverge=True)
        project = self.project_naming(gone)
        result = rebind_home_auto(project, "tester", engine_root=running)
        self.assertTrue(result.ok, result.to_dict())
        self.assertNotEqual(result.code, "HOME_STABLE")
        self.assertNotEqual(
            Path(self.recorded_home(project)).resolve(), gone.resolve()
        )

    def test_the_operator_override_still_moves_a_healthy_binding(self):
        named = an_install(self.tmp / "named")
        running = an_install(self.tmp / "running", diverge=True)
        project = self.project_naming(named)
        answer = self.ask(
            [sys.executable, "-B", str(ENGINE), "rebind-home", str(running)],
            project,
        )
        self.assertTrue(answer.get("ok"), answer)
        self.assertEqual(
            Path(self.recorded_home(project)).resolve(), running.resolve()
        )


class ContinueDoesNotFlipTheBindingTests(_Scratch):
    """Alternate-install continuation keeps the recorded binding (the leg
    that produced E-25434, E-25437 and E-25523 in live operation).

    SRC-471:R002 (F02) sequence steps 6-8: the SAME actionable objective is
    driven through all three invocation surfaces -- the canonical editable
    source, the alternate install, and the registered machine runtime -- and
    each must ANSWER productively (ok + routed action), leave the canonical
    binding where it was, and be attributable to the engine that actually ran.
    """

    def continue_fixture(self, home: Path) -> Path:
        base, project = H._project(intent="converge")
        self.addCleanup(shutil.rmtree, base, True)
        H._add(project, "the campaign work of the fixture")
        state = project / ".saipen" / "STATE.md"
        recorded = 'saipen_home: "' + str(home).replace("\\", "\\\\") + '"'
        lines = []
        for line in state.read_text(encoding="utf-8").splitlines():
            if line.startswith("saipen_home:"):
                lines.append(recorded)
            elif line.startswith("execution_intent: converge"):
                lines.append(line)
                lines.append("converge_target: crew")
            else:
                lines.append(line)
        state.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return project

    def assert_productive_continue(self, answer: dict, project: Path, named: Path, surface: Path) -> None:
        self.assertTrue(
            answer.get("ok"),
            f"continue refused over a usable divergent home: {json.dumps(answer)[:400]}",
        )
        self.assertNotEqual(answer.get("code"), "HOME_BINDING_CONVERGED")
        self.assertTrue(
            str(answer.get("action") or ""),
            f"continue produced no routed action: {json.dumps(answer)[:400]}",
        )
        rebind = answer.get("rebind") or {}
        self.assertFalse(rebind.get("code") == "HOST_BINDING_CONVERGED")
        self.assertEqual(
            Path(self.recorded_home(project)).resolve(),
            named.resolve(),
            f"continue flipped the binding: {json.dumps(answer)[:400]}",
        )
        # Step 13: produced evidence stays attributable to the engine that
        # actually answered -- the running home is the invocation surface,
        # never the named one it stands in for.
        diag = diagnose_install_mismatch(str(named), running_home_path=surface)
        self.assertEqual(Path(str(diag["running_home"])).resolve(), Path(surface).resolve())
        self.assertEqual(diag["status"], STATUS_DIVERGENT)

    def test_continue_through_another_install_keeps_the_recorded_home(self):
        named = an_install(self.tmp / "named")
        running = an_install(self.tmp / "running", diverge=True)
        project = self.continue_fixture(named)
        answer = self.ask(
            [sys.executable, "-B", str(running / "tools" / "saipen.py"), "continue"],
            project,
        )
        self.assert_productive_continue(answer, project, named, running)

    def test_continue_through_the_canonical_source_keeps_the_recorded_home(self):
        # The named install is the divergent projection; the engine answering
        # is this canonical editable source.
        named = an_install(self.tmp / "named", diverge=True)
        project = self.continue_fixture(named)
        answer = self.ask([sys.executable, "-B", str(ENGINE), "continue"], project)
        self.assert_productive_continue(answer, project, named, ROOT)

    def test_continue_through_the_registered_machine_runtime_keeps_the_recorded_home(self):
        named = an_install(self.tmp / "named")
        running = an_install(self.tmp / "running", diverge=True)
        root = self.tmp / "ProgramData" / "SAI" / "SAIPEN"
        machine_runtime.install(running, root, python=sys.executable)
        registration = machine_runtime.read_registration(root)
        self.assertIsNotNone(registration)
        runtime = machine_runtime.runtime_home(root, registration)
        project = self.continue_fixture(named)
        answer = self.ask(
            [sys.executable, "-B", str(runtime / "tools" / "saipen.py"), "continue"],
            project,
            env={machine_runtime.ENV_ROOT: str(root)},
        )
        self.assert_productive_continue(answer, project, named, runtime)


if __name__ == "__main__":
    unittest.main()
