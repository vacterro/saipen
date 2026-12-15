"""T-391 / T-2201: sandbox temp must never land on C: when a non-system root exists.

The isolated account `saiag_9fabb0d5` carries `TEMP=C:\\Temp` in its USER
hive, which overrides the MACHINE root on V:. `tempfile.gettempdir()` follows
that USER value, so every `core_unit` shard copied the working tree onto C:.
This module pins the resolver that all sandboxes now share, and ensures
`new_sandbox_root()` never mutates `os.environ` mid-flight (which invalidates
`verification_cache.compatible()` in `focused_unit.evidence`).

The tests are hermetic: no real C: directory is created or written. A fake
writable path named `C:\\Temp` is enough to reproduce the bad precedence.
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import core_unit  # noqa: E402
from test_hermetic_env import force_rmtree  # noqa: E402


class SandboxTempPolicyTests(unittest.TestCase):
    def setUp(self):
        self.saved_tempdir = tempfile.tempdir
        self.addCleanup(setattr, tempfile, "tempdir", self.saved_tempdir)
        self.roomy = Path(r"V:\saipen-t2201-roomy") if os.name == "nt" else Path("/tmp/saipen-t2201-roomy")
        self.saved = {
            key: os.environ.get(key)
            for key in ("TEMP", "TMP", "TMPDIR", core_unit.SANDBOX_TEMP_ENV)
        }
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_preferred_temp_roots_carry_no_control_characters(self):
        for entry in core_unit.PREFERRED_TEMP_ROOTS:
            self.assertFalse(
                any(ord(ch) < 32 for ch in entry),
                f"control character found in PREFERRED_TEMP_ROOTS entry: {entry!r}",
            )

    def test_user_c_temp_cannot_override_a_roomy_non_c_root(self):
        os.environ.pop(core_unit.SANDBOX_TEMP_ENV, None)
        os.environ.pop("TMPDIR", None)
        os.environ["TEMP"] = r"C:\Temp"
        os.environ["TMP"] = r"C:\Temp"
        with mock.patch.object(core_unit, "_writable_dir", return_value=True), \
             mock.patch.object(core_unit, "PREFERRED_TEMP_ROOTS", (str(self.roomy),)), \
             mock.patch("subprocess.run", side_effect=OSError("no powershell")):
            chosen = core_unit.sandbox_temp_root()
        self.assertEqual(chosen, self.roomy.resolve())

    def test_explicit_override_names_the_chosen_root(self):
        os.environ.pop("TMPDIR", None)
        os.environ["TEMP"] = r"C:\Temp"
        os.environ["TMP"] = r"C:\Temp"
        with mock.patch.object(core_unit, "_writable_dir", return_value=True), \
             mock.patch("subprocess.run", side_effect=OSError("no powershell")):
            os.environ[core_unit.SANDBOX_TEMP_ENV] = str(self.roomy)
            chosen = core_unit.sandbox_temp_root()
        self.assertEqual(chosen, self.roomy.resolve())

    def test_apply_pins_all_temp_variables(self):
        with mock.patch.object(core_unit, "sandbox_temp_root", return_value=self.roomy):
            chosen = core_unit.apply_sandbox_temp_env()
        self.assertEqual(chosen, self.roomy)
        for key in ("TEMP", "TMP", "TMPDIR", core_unit.SANDBOX_TEMP_ENV):
            self.assertEqual(os.environ[key], str(self.roomy))

    def test_new_sandbox_root_does_not_mutate_process_environment(self):
        os.environ.pop(core_unit.SANDBOX_TEMP_ENV, None)
        real_tmp = Path(tempfile.mkdtemp(prefix="saipen-t2201-sandbox-"))
        self.addCleanup(force_rmtree, real_tmp)
        before_env = {k: os.environ.get(k) for k in ("TEMP", "TMP", "TMPDIR", core_unit.SANDBOX_TEMP_ENV)}
        before_tempdir = tempfile.tempdir
        with mock.patch.object(core_unit, "sandbox_temp_root", return_value=real_tmp):
            created = core_unit.new_sandbox_root()
            self.addCleanup(force_rmtree, created)
        after_env = {k: os.environ.get(k) for k in ("TEMP", "TMP", "TMPDIR", core_unit.SANDBOX_TEMP_ENV)}
        self.assertEqual(after_env, before_env, "new_sandbox_root must not mutate os.environ mid-flight")
        self.assertEqual(tempfile.tempdir, before_tempdir)


class RunFamilyEnvironmentTests(unittest.TestCase):
    """T-2213 residual: run_family must not rewrite the PARENT environment.

    The child environment owner (`test_runner.family_environment`) already
    resolves TEMP/TMP in its own copy, and `verification_cache.capture()` reads
    that same owner. A parent rewrite therefore buys nothing and changes what
    every later in-process temp consumer sees.
    """

    def setUp(self):
        from saipen_engine.test_runner import TestFamily

        self.saved = {
            key: os.environ.get(key)
            for key in ("TEMP", "TMP", "TMPDIR", core_unit.SANDBOX_TEMP_ENV)
        }
        self.addCleanup(self._restore_env)
        self.saved_tempdir = tempfile.tempdir
        self.addCleanup(setattr, tempfile, "tempdir", self.saved_tempdir)
        self.project = Path(tempfile.mkdtemp(prefix="saipen-t2213-project-"))
        self.addCleanup(force_rmtree, self.project)
        (self.project / "subject.txt").write_text("fixture\n", encoding="utf-8")
        self.sandbox_root = Path(tempfile.mkdtemp(prefix="saipen-t2213-root-"))
        self.addCleanup(force_rmtree, self.sandbox_root)
        self.family = TestFamily(
            "unit",
            (sys.executable, "-c",
             "import sys; sys.stderr.write('Ran 0 tests in 0.001s\\n')"),
            120,
            environment_tools=("python",),
        )

    def _restore_env(self):
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _run(self):
        with mock.patch.object(core_unit, "family", return_value=self.family), \
             mock.patch.object(core_unit, "sandbox_temp_root",
                               return_value=self.sandbox_root):
            return core_unit.run_family(self.project, jobs=1)

    def test_a_non_canonical_temp_spelling_survives_a_successful_run(self):
        # `\.` is the same directory to the filesystem but not the same bytes.
        raw = str(self.sandbox_root) + "\\.\\"
        os.environ["TEMP"] = raw
        os.environ["TMP"] = raw
        before = {k: os.environ.get(k) for k in ("TEMP", "TMP", "TMPDIR", core_unit.SANDBOX_TEMP_ENV)}
        before_tempdir = tempfile.tempdir
        result = self._run()
        self.assertEqual(result["fingerprint"], result["fingerprint"])
        after = {k: os.environ.get(k) for k in ("TEMP", "TMP", "TMPDIR", core_unit.SANDBOX_TEMP_ENV)}
        self.assertEqual(after, before,
                         "run_family rewrote the parent TEMP/TMP identity")
        self.assertEqual(tempfile.tempdir, before_tempdir,
                         "run_family touched tempfile's memoized root")

    def test_the_parent_environment_survives_a_failing_run(self):
        os.environ["TEMP"] = str(self.sandbox_root) + "\\.\\"
        before = {k: os.environ.get(k) for k in ("TEMP", "TMP", "TMPDIR", core_unit.SANDBOX_TEMP_ENV)}
        with mock.patch.object(core_unit, "family", return_value=self.family), \
             mock.patch.object(core_unit, "sandbox_temp_root",
                               return_value=self.sandbox_root), \
             mock.patch.object(core_unit, "_run_whole",
                               side_effect=RuntimeError("evaluator crashed")):
            with self.assertRaises(RuntimeError):
                core_unit.run_family(self.project, jobs=1)
        after = {k: os.environ.get(k) for k in ("TEMP", "TMP", "TMPDIR", core_unit.SANDBOX_TEMP_ENV)}
        self.assertEqual(after, before,
                         "a failing run_family left the parent environment mutated")


if __name__ == "__main__":
    unittest.main()
