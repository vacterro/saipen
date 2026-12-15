"""Operator-requested folder icon: .saipen carries the highlighted tile.

SAIHANDOFF 30.11.26 (SRC-459): the operator picked the highlighted tile in the
Windows "Change Icon" dialog and asked that `saipen init` brand the `.saipen`
folder with it. Explorer only honours a folder icon through `desktop.ini`
inside a system folder, so the owned installer:

* writes the managed `desktop.ini` with the selected SHELL32 tile,
* marks the file hidden+system and the folder system,
* is idempotent,
* never repaints a custom icon the project already declared,
* and never touches project source.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from saipen_engine import project_hygiene  # noqa: E402

HIDDEN = 0x2
SYSTEM = 0x4


def fixture(base: Path) -> Path:
    root = base / "project"
    (root / ".saipen").mkdir(parents=True)
    (root / ".saipen" / "STATE.md").write_text("x\n", encoding="utf-8")
    return root


@unittest.skipUnless(os.name == "nt", "desktop.ini folder icons are Windows-only")
class FolderIconTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="icon-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name).resolve()

    def desktop(self, root: Path) -> Path:
        return root / ".saipen" / "desktop.ini"

    def test_init_installs_the_operator_tile(self) -> None:
        root = fixture(self.base)
        result = project_hygiene.initialize(root)
        self.assertTrue(result["ok"], result)
        icon = result["folder_icon"]
        self.assertEqual(icon["code"], "FOLDER_ICON_INSTALLED", icon)
        body = self.desktop(root).read_text(encoding="utf-8")
        self.assertIn(project_hygiene.FOLDER_ICON_MARKER, body)
        self.assertIn("[.ShellClassInfo]", body)
        self.assertIn(
            f"SHELL32.dll,{project_hygiene.FOLDER_ICON_TILE}", body
        )
        attributes = os.stat(self.desktop(root)).st_file_attributes
        self.assertTrue(attributes & HIDDEN, attributes)
        self.assertTrue(attributes & SYSTEM, attributes)
        self.assertTrue(os.stat(root / ".saipen").st_file_attributes & SYSTEM)
        # No source surface was created or touched: inside the memory folder
        # the installer added exactly desktop.ini beside the fixture STATE.
        self.assertEqual(
            sorted(p.name for p in (root / ".saipen").iterdir()),
            ["STATE.md", "desktop.ini"],
        )

    def test_init_is_idempotent(self) -> None:
        root = fixture(self.base)
        self.assertEqual(project_hygiene.initialize(root)["folder_icon"]["code"],
                         "FOLDER_ICON_INSTALLED")
        before = self.desktop(root).read_bytes()
        again = project_hygiene.initialize(root)
        self.assertEqual(again["folder_icon"]["code"], "FOLDER_ICON_CURRENT", again)
        self.assertEqual(self.desktop(root).read_bytes(), before)

    def test_custom_icon_is_preserved(self) -> None:
        root = fixture(self.base)
        custom = "[.ShellClassInfo]\nIconResource=%SystemRoot%\\System32\\imageres.dll,3\n"
        self.desktop(root).write_text(custom, encoding="utf-8")
        result = project_hygiene.initialize(root)
        self.assertEqual(result["folder_icon"]["code"], "FOLDER_ICON_PRESERVED", result)
        self.assertEqual(self.desktop(root).read_text(encoding="utf-8"), custom)

    def test_managed_tile_change_is_rewritten(self) -> None:
        root = fixture(self.base)
        stale = (
            f"{project_hygiene.FOLDER_ICON_MARKER}\n[.ShellClassInfo]\n"
            "IconResource=C:\\Windows\\System32\\SHELL32.dll,44\n"
        )
        self.desktop(root).write_text(stale, encoding="utf-8")
        result = project_hygiene.initialize(root)
        self.assertEqual(result["folder_icon"]["code"], "FOLDER_ICON_INSTALLED", result)
        self.assertIn(
            f"SHELL32.dll,{project_hygiene.FOLDER_ICON_TILE}",
            self.desktop(root).read_text(encoding="utf-8"),
        )


class FolderIconContractTests(unittest.TestCase):
    def test_managed_body_names_an_existing_shell_tile(self) -> None:
        body = project_hygiene.folder_icon_text()
        self.assertIn("SHELL32.dll", body)
        self.assertTrue(0 <= project_hygiene.FOLDER_ICON_TILE <= 400)
        self.assertTrue(body.startswith(project_hygiene.FOLDER_ICON_MARKER))


if __name__ == "__main__":
    unittest.main()
