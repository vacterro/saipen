"""T-2282: a suite receipt must cover the inputs the declared command consumes.

SRC-465 / SAIHANDOFF_SAIPEN_HOME_AUDIT_BZDECOMP_20261113_INPUT_IDENTITY.md
measured the defect on the bound BZDECOMP outer project: the declared command
``pwsh -File vrv/tools/Test-TacticalOrders.ps1`` consumed an ignored nested
``vrv/`` checkout, ``UnitOrders.cpp`` changed materially between two runs,
and both receipts reported the SAME outer subject ``git:21959bbf...`` with
``tree_changed_during_run: false``. The subject authority (tracked and
would-be-tracked files) is faithful about exactly what it covers; what was
missing was any authority over ignored nested inputs the command itself
consumes.

The declaration now carries an explicit input authority (``--inputs``): the
receipt digests those paths in addition to the git subject, refuses to be
authoritative when the command names an ignored path outside the declared
coverage, and detects declared-input changes both between runs and during one.
Unrelated ignored cache never enters the authority, nested ``.git`` metadata is
never traversed, and links are recorded as links, never followed.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import test_t1614_future_gate as H  # noqa: E402
from saipen_engine import suite_record as SR  # noqa: E402
from test_hermetic_env import isolate_host_session  # noqa: E402

MEASURED = "Ran 1 test in 0.01s\n\nOK"


def setUpModule() -> None:
    isolate_host_session()


def _git(project: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=project, stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=120,
    )


class _NestedProject(unittest.TestCase):
    """An outer managed project whose declared suite consumes ``vrv/``.

    The exact audit shape: ``vrv/`` is a nested product repository, ignored
    by the outer ``.gitignore``, and the declared command runs a tool inside
    it that reads the nested source.
    """

    def setUp(self) -> None:
        base, self.project = H._project()
        self.addCleanup(shutil.rmtree, base, True)
        self.base = base
        (self.project / ".gitignore").write_text("/vrv/\n", encoding="utf-8")
        vrv = self.project / "vrv"
        (vrv / "tools").mkdir(parents=True)
        (vrv / "src").mkdir()
        (vrv / "src" / "UnitOrders.cpp").write_text("int order = 1;\n", encoding="utf-8")
        self.tool(vrv / "tools" / "Test-TacticalOrders.py")
        _git(vrv, "init", "-q")
        _git(vrv, "add", "-A")
        _git(vrv, "commit", "-q", "-m", "nested")
        _git(self.project, "init", "-q")
        _git(self.project, "add", "-A")
        _git(self.project, "commit", "-q", "-m", "fixture")
        self.command = [sys.executable, "-B", "vrv/tools/Test-TacticalOrders.py"]

    def tool(self, path: Path, *, mutate: bool = False) -> None:
        body = (
            "import pathlib, sys\n"
            "orders = pathlib.Path(__file__).resolve().parent.parent / 'src' / 'UnitOrders.cpp'\n"
            "text = orders.read_text(encoding='utf-8')\n"
            "assert 'order' in text, 'the nested source is unreadable'\n"
        )
        if mutate:
            body += (
                "orders.write_text(text + 'int bonus = 1;\\n', encoding='utf-8')\n"
            )
        body += f"print({MEASURED!r})\n"
        path.write_text(body, encoding="utf-8")

    def declare(self, inputs=None, exclude=None) -> None:
        SR.declare(self.project, self.command, inputs=inputs, exclude=exclude)

    def record(self) -> dict:
        return SR.write_record(self.project, SR.run(self.project))

    def current(self) -> dict | None:
        return SR.current_record(self.project)


class AuthorityStatusTests(_NestedProject):
    def test_the_audit_shape_is_incomplete_without_declared_inputs(self):
        self.declare()
        written = self.record()
        self.assertEqual(written["record"]["input_authority"], "incomplete")
        self.assertIn("vrv/tools/Test-TacticalOrders.py", written["record"]["inputs"])
        self.assertIsNone(self.current())

    def test_declared_inputs_cover_the_command_reference(self):
        self.declare(inputs=["vrv/"])
        written = self.record()
        self.assertEqual(written["record"]["input_authority"], "complete")
        self.assertIsNotNone(self.current())

    def test_partial_coverage_is_never_authoritative(self):
        self.declare(inputs=["vrv/src/"])
        written = self.record()
        self.assertEqual(written["record"]["input_authority"], "partial")
        self.assertIsNone(self.current())

    def test_status_reports_the_authority_facts(self):
        self.declare()
        payload, code = SR.cli(self.project, ["status"], agent="tester")
        self.assertEqual(code, 0)
        self.assertEqual(payload["input_authority"]["status"], "incomplete")
        self.assertIn("vrv/tools/Test-TacticalOrders.py", payload["input_authority"]["references"])


class StaleReuseTests(_NestedProject):
    def test_nested_change_without_head_movement_invalidates_the_receipt(self):
        self.declare(inputs=["vrv/"])
        self.record()
        self.assertIsNotNone(self.current())
        (self.project / "vrv" / "src" / "UnitOrders.cpp").write_text(
            "int order = 2;\n", encoding="utf-8"
        )
        self.assertIsNone(self.current())

    def test_a_fresh_run_restores_currency(self):
        self.declare(inputs=["vrv/"])
        self.record()
        (self.project / "vrv" / "src" / "UnitOrders.cpp").write_text(
            "int order = 3;\n", encoding="utf-8"
        )
        self.assertIsNone(self.current())
        self.record()
        self.assertIsNotNone(self.current())

    def test_a_nested_commit_alone_does_not_invalidate_the_receipt(self):
        self.declare(inputs=["vrv/"])
        self.record()
        _git(self.project / "vrv", "commit", "-q", "--allow-empty", "-m", "meta only")
        self.assertIsNotNone(self.current())

    def test_unrelated_ignored_cache_does_not_invalidate(self):
        with (self.project / ".gitignore").open("a", encoding="utf-8") as handle:
            handle.write("cache/\n")
        _git(self.project, "add", "-A")
        _git(self.project, "commit", "-q", "-m", "ignore cache")
        self.declare(inputs=["vrv/"])
        self.record()
        cache = self.project / "cache"
        cache.mkdir()
        (cache / "junk.bin").write_bytes(b"\x00" * 32)
        self.assertIsNotNone(self.current())

    def test_independent_nested_repositories_stay_isolated(self):
        other = self.project / "other"
        (other / "src").mkdir(parents=True)
        (other / "src" / "Other.cpp").write_text("int other = 1;\n", encoding="utf-8")
        with (self.project / ".gitignore").open("a", encoding="utf-8") as handle:
            handle.write("/other/\n")
        _git(self.project, "add", "-A")
        _git(self.project, "commit", "-q", "-m", "sibling")
        self.declare(inputs=["vrv/"])
        self.record()
        (other / "src" / "Other.cpp").write_text("int other = 2;\n", encoding="utf-8")
        self.assertIsNotNone(self.current())


class MidRunChangeTests(_NestedProject):
    def test_nested_input_mutation_during_the_run_is_detected(self):
        self.declare(inputs=["vrv/"])
        self.tool(self.project / "vrv" / "tools" / "Test-TacticalOrders.py", mutate=True)
        written = self.record()
        self.assertTrue(written["record"]["inputs_changed_during_run"])
        self.assertEqual(written["record"]["verdict"], "FAIL")
        self.assertIn(
            "the declared input authority changed during the run",
            written["record"]["problems"],
        )
        self.assertIsNone(self.current())


class TruthfulRefusalTests(_NestedProject):
    def test_a_missing_declared_input_refuses_the_run(self):
        self.declare(inputs=["gone/"])
        payload, code = SR.cli(self.project, ["run"], agent="tester")
        self.assertEqual((code, payload["suite"]), (1, "NOT_RUN"))
        self.assertIn("declared input does not exist: gone", payload["detail"])
        records = list((self.project / SR.RECORD_DIR_REL).glob("*.json"))
        self.assertEqual(
            [p.name for p in records], ["declaration.json"], "no record for a run that was not"
        )

    def test_input_paths_are_validated_not_trusted(self):
        for bad in (
            "/abs/path",
            "../escape",
            "back\\slash",
            "",
            "a//b",
            ".saipen/STATE.md",
            # T-2292 / SRC-470:R005 (F09): the three Windows identities a
            # colon can smuggle through a relative-looking grammar --
            # drive-absolute, drive-relative, and an NTFS alternate stream.
            "C:/Windows/win.ini",
            "C:relative",
            "file:stream",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    SR.declare(self.project, self.command, inputs=[bad])

    def test_an_oversized_declaration_is_a_problem_not_a_silent_cut(self):
        big = self.project / "vrv" / "gen"
        big.mkdir()
        for index in range(5):
            (big / f"gen-{index}.cpp").write_text(f"int gen{index};\n", encoding="utf-8")
        with mock.patch.object(SR, "INPUT_FILE_LIMIT", 4):
            self.declare(inputs=["vrv/"])
            payload, code = SR.cli(self.project, ["run"], agent="tester")
            self.assertEqual((code, payload["suite"]), (1, "NOT_RUN"))
            self.assertIn("exceeds 4 files", payload["detail"])


class LinkSafetyTests(_NestedProject):
    def _make_link(self, link: Path, target: Path) -> bool:
        try:
            link.symlink_to(target)
            return True
        except (OSError, NotImplementedError):
            pass
        if os.name != "nt":
            return False
        # A Windows junction needs no privilege; it is the common reparse
        # point on this host, and the walk must treat it exactly like a link.
        made = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=30,
        )
        return made.returncode == 0 and link.exists()

    def test_a_mixed_declared_directory_with_an_uncovered_link_refuses(self):
        # T-2309: the old "all entries are links" gate was satisfied by an
        # ordinary file beside the link, so a MIXED declared directory still
        # claimed complete authority over target bytes the walk never read.
        # Every link boundary is now answered individually.
        target = self.base / "outside-target"
        target.mkdir()
        (target / "payload.txt").write_text("first", encoding="utf-8")
        link = self.project / "vrv" / "linked"
        if not self._make_link(link, target):
            raise unittest.SkipTest("symlinks and junctions unavailable on this host")
        self.declare(inputs=["vrv/"])
        authority = SR.input_authority(self.project, SR.load_declaration(self.project)[0])
        self.assertEqual(authority["status"], "incomplete", authority)
        self.assertTrue(
            any(
                "link marker is not a content receipt" in problem
                for problem in authority["problems"]
            ),
            authority,
        )
        payload, code = SR.cli(self.project, ["run"], agent="tester")
        self.assertEqual((code, payload["suite"]), (1, "NOT_RUN"))
        self.assertIn("link marker is not a content receipt", str(payload["detail"]))
        self.assertIsNone(self.current())

    def test_an_explicitly_irrelevant_link_is_excluded_not_content(self):
        # The declaration may say a link is irrelevant; then the marker stays
        # an observed fact while its target's bytes are honestly outside the
        # authority. Mutation behind the excluded link is not an input change.
        target = self.base / "outside-target"
        target.mkdir()
        (target / "payload.txt").write_text("first", encoding="utf-8")
        link = self.project / "vrv" / "linked"
        if not self._make_link(link, target):
            raise unittest.SkipTest("symlinks and junctions unavailable on this host")
        self.declare(inputs=["vrv/"], exclude=["vrv/linked"])
        written = self.record()
        self.assertEqual(written["record"]["input_authority"], "complete")
        self.assertIsNotNone(self.current())
        (target / "payload.txt").write_text("changed behind an excluded link", encoding="utf-8")
        self.assertIsNotNone(
            self.current(), "an explicitly excluded link target is not input content"
        )

    def test_an_internally_resolved_link_target_is_content_covered_by_the_tree(self):
        # A link that resolves to a REAL path inside the same declared tree is
        # supported: the walk hashes those bytes as ordinary input, so the
        # marker is truthful and a target mutation invalidates the receipt.
        actual = self.project / "vrv" / "actual"
        actual.mkdir()
        (actual / "payload.txt").write_text("first", encoding="utf-8")
        link = self.project / "vrv" / "linked"
        if not self._make_link(link, actual):
            raise unittest.SkipTest("symlinks and junctions unavailable on this host")
        self.declare(inputs=["vrv/"])
        written = self.record()
        self.assertEqual(written["record"]["input_authority"], "complete")
        self.assertIsNotNone(self.current())
        (actual / "payload.txt").write_text("changed in the real target", encoding="utf-8")
        self.assertIsNone(
            self.current(), "the real target is walked and hashed as declared input"
        )

    def test_a_declared_leaf_link_may_be_explicitly_excluded(self):
        target = self.base / "outside-target"
        target.mkdir()
        (target / "payload.txt").write_text("first", encoding="utf-8")
        link = self.project / "linked"
        if not self._make_link(link, target):
            raise unittest.SkipTest("symlinks and junctions unavailable on this host")
        self.declare(inputs=["linked", "vrv/"], exclude=["linked"])
        written = self.record()
        self.assertEqual(written["record"]["input_authority"], "complete")
        self.assertIsNotNone(self.current())

    def test_a_declared_leaf_beneath_a_link_is_a_boundary_not_foreign_content(self):
        # T-2292 / SRC-470:R005 (F07): the LEAF is a plain file, but its
        # ANCESTOR is a link out of the project. Reading through the link
        # would hash another tree's bytes as if they were declared input;
        # the declaration must be answered as a boundary problem instead.
        target = self.base / "outside-target"
        target.mkdir()
        (target / "x.txt").write_text("foreign bytes", encoding="utf-8")
        link = self.project / "linked"
        if not self._make_link(link, target):
            raise unittest.SkipTest("symlinks and junctions unavailable on this host")
        self.declare(inputs=["linked/x.txt"])
        payload, code = SR.cli(self.project, ["run"], agent="tester")
        self.assertEqual((code, payload["suite"]), (1, "NOT_RUN"))
        self.assertIn("crosses a link", str(payload["detail"]))

    def test_a_declared_direct_link_is_not_a_content_receipt(self):
        # T-2292 / SRC-470:R005 (F08): declaring the link ITSELF records the
        # observed link fact, but its target's bytes stay uncovered -- the
        # authority must say so instead of promising complete coverage.
        target = self.base / "outside-target"
        target.mkdir()
        (target / "payload.txt").write_text("first", encoding="utf-8")
        link = self.project / "linked"
        if not self._make_link(link, target):
            raise unittest.SkipTest("symlinks and junctions unavailable on this host")
        self.declare(inputs=["linked"])
        payload, code = SR.cli(self.project, ["run"], agent="tester")
        self.assertEqual((code, payload["suite"]), (1, "NOT_RUN"))
        self.assertIn("link marker is not a content receipt", str(payload["detail"]))

    def test_a_nested_link_only_declared_directory_is_not_a_content_receipt(self):
        # T-2294 R011: the direct-link refusal handled a declared LEAF link,
        # but a declared DIRECTORY whose only contribution was a nested link
        # still claimed `complete` authority over bytes it never read -- an
        # external target-content mutation left the digest and the status
        # untouched. Declared coverage and content coverage are different
        # facts, and this declaration only has the first.
        target = self.base / "outside-only"
        target.mkdir()
        (target / "payload.txt").write_text("first", encoding="utf-8")
        only = self.project / "assets"
        only.mkdir()
        link = only / "linked"
        if not self._make_link(link, target):
            raise unittest.SkipTest("symlinks and junctions unavailable on this host")
        self.declare(inputs=["assets/", "vrv/"])
        payload, code = SR.cli(self.project, ["run"], agent="tester")
        self.assertEqual((code, payload["suite"]), (1, "NOT_RUN"))
        self.assertIn("link marker is not a content receipt", str(payload["detail"]))
        (target / "payload.txt").write_text("mutated behind the link", encoding="utf-8")
        self.assertIsNone(self.current(), "a link's target is not the input's content")

    def test_a_nested_directory_link_is_a_recorded_boundary_not_silence(self):
        # T-2292 / SRC-471:R004 (F04): a linked DIRECTORY inside a declared
        # input used to vanish from the walk entirely -- no entry, no
        # problem, while the authority still claimed complete coverage. The
        # boundary is now an observed fact with the trailing slash, and its
        # target's content never enters the digest.
        target = self.base / "outside-target"
        target.mkdir()
        (target / "a.txt").write_text("first", encoding="utf-8")
        link = self.project / "vrv" / "linked"
        if not self._make_link(link, target):
            raise unittest.SkipTest("symlinks and junctions unavailable on this host")
        entries, problem = SR._declared_entries(self.project, "vrv")
        self.assertIsNone(problem)
        # T-2310: the marker now names the normalized target identity, not the
        # constant word `link`; an external target is named as external and is
        # still never followed.
        self.assertIn(("vrv/linked/", "link:external"), entries, entries)
        # The marker is stable against the target's content: mutation behind
        # the link does not change the declared-input digest. Only retargeting
        # the link (a different selection) changes it.
        (target / "a.txt").write_text("mutated behind the link", encoding="utf-8")
        entries_after, problem_after = SR._declared_entries(self.project, "vrv")
        self.assertIsNone(problem_after)
        self.assertEqual(entries, entries_after)

    def test_an_internal_link_target_declared_separately_is_content_covered(self):
        # T-2293 / SRC-471:R004 (F04 F/I): an internal link whose target tree
        # IS declared by its own project-relative path is content-covered --
        # the marker names the boundary, and the separately declared bytes
        # enter the digest. This is the legitimate shape the audit asks to
        # distinguish from an unauthorized external target: the content
        # authority is real, so a target mutation must invalidate the
        # receipt exactly like any other declared input.
        target = self.project / "assets-src"
        target.mkdir()
        (target / "payload.txt").write_text("first", encoding="utf-8")
        link = self.project / "vrv" / "linked"
        if not self._make_link(link, target):
            raise unittest.SkipTest("symlinks and junctions unavailable on this host")
        self.declare(inputs=["vrv/", "assets-src/"])
        written = self.record()
        self.assertEqual(written["record"]["input_authority"], "complete")
        self.assertIsNotNone(self.current())
        (target / "payload.txt").write_text(
            "mutated in a separately declared target", encoding="utf-8"
        )
        self.assertIsNone(
            self.current(),
            "a separately declared link target is content, not presence",
        )

    def test_an_unenumerable_nested_directory_is_a_problem_not_silence(self):
        # T-2292 / SRC-471:R004 (F05): os.walk's default onerror swallows a
        # directory enumeration failure -- the subtree silently vanished
        # from the declared set while the receipt claimed complete
        # authority. The walk now reports what it could not observe.
        (self.project / "vrv" / "locked").mkdir(parents=True)
        (self.project / "vrv" / "locked" / "x.txt").write_text("x", encoding="utf-8")
        real_scandir = os.scandir

        def scandir(path):
            if str(path).endswith("locked"):
                raise PermissionError(13, "Permission denied")
            return real_scandir(path)

        with mock.patch("os.scandir", scandir):
            entries, problem = SR._declared_entries(self.project, "vrv")
        self.assertEqual(entries, [])
        self.assertIn("could not be fully observed", problem or "")
        self.assertIn("Permission denied", problem or "")


class CompatibilityTests(_NestedProject):
    def test_a_plain_project_keeps_the_old_contract(self):
        """No ignored consumption: empty authority, current record, old records answered."""
        (self.project / "suite.py").write_text(
            "import sys\n" f"print({MEASURED!r})\n", encoding="utf-8"
        )
        _git(self.project, "add", "-A")
        _git(self.project, "commit", "-q", "-m", "plain")
        SR.declare(self.project, [sys.executable, "-B", "suite.py"])
        written = self.record()
        self.assertEqual(written["record"]["input_authority"], "complete")
        self.assertIsNone(written["record"]["inputs_subject"])
        self.assertIsNotNone(self.current())
        # A record from before the fields existed stays the empty authority.
        path = self.project / SR.RECORD_DIR_REL / Path(written["path"]).name
        legacy = json.loads(path.read_text(encoding="utf-8"))
        for key in ("inputs", "input_authority", "inputs_subject", "inputs_changed_during_run"):
            legacy.pop(key, None)
        path.write_text(json.dumps(legacy), encoding="utf-8")
        self.assertIsNotNone(self.current())

    def test_the_subject_stays_git_only(self):
        with (self.project / ".gitignore").open("a", encoding="utf-8") as handle:
            handle.write("cache/\n")
        _git(self.project, "add", "-A")
        _git(self.project, "commit", "-q", "-m", "ignore cache")
        before = SR.subject(self.project)
        cache = self.project / "cache"
        cache.mkdir()
        (cache / "junk.bin").write_bytes(b"\x00" * 16)
        self.assertEqual(before, SR.subject(self.project))


class DeclareCLITests(_NestedProject):
    def test_inputs_parse_as_a_comma_list_and_repeat(self):
        payload, code = SR.cli(
            self.project,
            ["declare", "--inputs", "vrv/,vrv/src", "--inputs", "docs", "--", *self.command],
            agent="tester",
        )
        self.assertEqual(code, 0)
        self.assertEqual(payload["inputs"], ["docs", "vrv", "vrv/src"])
        line = (self.project / ".saipen" / "LOG.md").read_text(encoding="utf-8")
        self.assertIn("inputs:3", line)

    def test_a_bad_inputs_flag_is_a_refusal_with_the_reason(self):
        payload, code = SR.cli(
            self.project,
            ["declare", "--inputs", "../escape", "--", *self.command],
            agent="tester",
        )
        self.assertEqual(code, 2)
        self.assertIn("project-relative", payload["detail"])

    def test_exclude_parses_as_a_comma_list_and_reaches_the_declaration(self):
        payload, code = SR.cli(
            self.project,
            [
                "declare", "--inputs", "vrv/",
                "--exclude", "vrv/hooks,vrv/vendor", "--", *self.command,
            ],
            agent="tester",
        )
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["exclude"], ["vrv/hooks", "vrv/vendor"])
        declaration, error = SR.load_declaration(self.project)
        self.assertIsNone(error)
        self.assertEqual(declaration["exclude"], ["vrv/hooks", "vrv/vendor"])
