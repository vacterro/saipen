"""T-2310: a link's SELECTED target is part of the declared input identity.

The reproduced defect: a declared ignored directory contained ``link -> a``
and two ordinary covered files ``a`` and ``b``. Retargeting ``link`` from
``a`` to ``b`` (without touching either target's bytes) changed what the
declared command consumed while ``input_authority`` kept returning the same
``complete`` receipt digest: the link entry was the constant marker ``link``.

These controls hold each boundary the correction must preserve:

A. an internal link to a covered file keeps complete authority;
B. retargeting between two covered files invalidates the previous digest;
C. an internal directory link retargets the same way;
D. mutating the selected target content still invalidates the receipt;
E. an external target stays unfinished, never followed;
F. a dangling target inside the declared tree is NOT proven content merely
   because its lexical path is covered;
G. an explicitly irrelevant link is excluded, and the exclusion is scoped;
H. an actual written receipt stops being current after a retarget.
"""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import suite_record as SR  # noqa: E402
from test_t2282_suite_input_identity import _NestedProject  # noqa: E402


def _link(link: Path, target: Path) -> bool:
    """A symlink, or a Windows junction when the host refuses symlinks."""
    try:
        link.symlink_to(target)
        return True
    except (OSError, NotImplementedError):
        pass
    if os.name != "nt":
        return False
    made = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=30,
    )
    return made.returncode == 0 and link.exists()


def _retarget(link: Path, target: Path) -> None:
    if link.is_symlink() or os.path.islink(link):
        link.unlink()
    else:
        link.rmdir()
    if not _link(link, target):
        raise unittest.SkipTest("symlinks and junctions unavailable on this host")


class LinkIdentityTests(_NestedProject):
    def setUp(self) -> None:
        super().setUp()
        vrv = self.project / "vrv"
        (vrv / "a").write_text("selected A\n", encoding="utf-8")
        (vrv / "b").write_text("selected B\n", encoding="utf-8")
        self.link = vrv / "link"
        if not _link(self.link, vrv / "a"):
            raise unittest.SkipTest("symlinks and junctions unavailable on this host")
        self.declare(inputs=["vrv/"])

    def authority(self) -> dict:
        declaration, error = SR.load_declaration(self.project)
        self.assertIsNone(error, error)
        return SR.input_authority(self.project, declaration)

    def test_a_an_internal_link_to_a_covered_file_is_complete(self):
        first = self.authority()
        second = self.authority()
        self.assertEqual(first["status"], "complete", first)
        self.assertEqual(first["problems"], [])
        self.assertIsNotNone(first["digest"])
        self.assertEqual(first["digest"], second["digest"], "an unchanged tree is stable")

    def test_b_retargeting_between_covered_files_invalidates_the_digest(self):
        before = self.authority()
        _retarget(self.link, self.project / "vrv" / "b")
        after = self.authority()
        self.assertEqual(after["status"], "complete", after)
        self.assertNotEqual(before["digest"], after["digest"], after)
        # Neither target's bytes changed: only the SELECTION changed.
        self.assertEqual(
            (self.project / "vrv" / "a").read_text(encoding="utf-8"), "selected A\n"
        )
        self.assertEqual(
            (self.project / "vrv" / "b").read_text(encoding="utf-8"), "selected B\n"
        )

    def test_c_an_internal_directory_link_carries_its_target_identity(self):
        vrv = self.project / "vrv"
        for name in ("d1", "d2"):
            (vrv / name).mkdir()
            (vrv / name / "payload.txt").write_text(name + "\n", encoding="utf-8")
        dlink = vrv / "dlink"
        if not _link(dlink, vrv / "d1"):
            raise unittest.SkipTest("symlinks and junctions unavailable on this host")
        before = self.authority()
        _retarget(dlink, vrv / "d2")
        after = self.authority()
        self.assertEqual(before["status"], "complete", before)
        self.assertEqual(after["status"], "complete", after)
        self.assertNotEqual(before["digest"], after["digest"], after)

    def test_d_target_content_mutation_still_invalidates_the_receipt(self):
        before = self.authority()
        (self.project / "vrv" / "a").write_text("mutated A\n", encoding="utf-8")
        after = self.authority()
        self.assertEqual(after["status"], "complete", after)
        self.assertNotEqual(before["digest"], after["digest"], after)

    def test_e_an_external_target_is_unfinished_and_never_followed(self):
        outside = self.base / "outside-target"
        outside.mkdir()
        (outside / "payload.txt").write_text("foreign bytes\n", encoding="utf-8")
        _retarget(self.link, outside)
        after = self.authority()
        self.assertEqual(after["status"], "incomplete", after)
        self.assertIsNone(after["digest"])
        self.assertTrue(
            any("link marker is not a content receipt" in p for p in after["problems"]),
            after,
        )
        # No outside byte reached the receipt: there is no digest at all.
        self.assertEqual(after["inputs"], ["vrv"])

    def test_f_a_dangling_target_inside_the_declared_tree_is_not_content(self):
        # `vrv/missing` is lexically inside the declared `vrv/`, but it does
        # not exist -- exactly the shape that must not be called proven.
        _retarget(self.link, self.project / "vrv" / "missing")
        after = self.authority()
        self.assertEqual(after["status"], "incomplete", after)
        self.assertIsNone(after["digest"])
        self.assertTrue(
            any("do not" in p or "does not exist" in p for p in after["problems"]),
            after,
        )

    def test_g_an_explicitly_excluded_link_is_not_content_and_exclusions_are_scoped(self):
        outside = self.base / "outside-target"
        outside.mkdir()
        (outside / "payload.txt").write_text("foreign bytes\n", encoding="utf-8")
        _retarget(self.link, outside)
        self.declare(inputs=["vrv/"], exclude=["vrv/link"])
        allowed = self.authority()
        self.assertEqual(allowed["status"], "complete", allowed)
        self.assertIsNotNone(allowed["digest"])
        # A different exclusion does not cover this link.
        self.declare(inputs=["vrv/"], exclude=["vrv/other"])
        scoped = self.authority()
        self.assertEqual(scoped["status"], "incomplete", scoped)
        self.assertIsNone(scoped["digest"])

    def test_h_a_written_receipt_stops_being_current_after_a_retarget(self):
        written = self.record()
        self.assertEqual(written["record"]["input_authority"], "complete", written)
        self.assertIsNotNone(self.current())
        _retarget(self.link, self.project / "vrv" / "b")
        self.assertIsNone(
            self.current(), "the old receipt names a different selected target"
        )
        rewritten = self.record()
        self.assertEqual(rewritten["record"]["input_authority"], "complete", rewritten)
        self.assertIsNotNone(self.current())


if __name__ == "__main__":
    unittest.main()
