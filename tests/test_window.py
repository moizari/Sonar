"""Tests for the one Sonar window: its tabs, and the Files tab's drives.
Run from the repo root:  python -m unittest discover tests

The window is hidden, the index is the small made-up drive of
test_filesearch, and the drive list is made up too.
"""

import os
import sys
import time
import tkinter as tk
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src"))
sys.path.insert(0, HERE)
import filesearch as fs  # noqa: E402
import filesearch_window as fw  # noqa: E402
import test_filesearch as tf  # noqa: E402

DRIVES = [
    {"drive": "C:", "label": "Windows", "fs": "NTFS", "problem": None, "indexed": True},
    {"drive": "D:", "label": "Data", "fs": "NTFS", "problem": None, "indexed": False},
    {"drive": "E:", "label": "Backup", "fs": "exFAT", "problem": "E: uses exFAT, and filesearch needs NTFS",
     "indexed": False},
    {"drive": "F:", "label": "", "fs": "", "problem": "F: is locked with BitLocker. Unlock it to search it.",
     "indexed": False},
]


class WindowCase(tf.IndexCase):
    """A hidden window on the made-up index, with made-up drives."""

    def setUp(self):
        super().setUp()
        for name, value in (("db_path", lambda drive: self.db),
                            ("update", lambda con, drive: {"gap": None, "updated": 0, "removed": 0, "seconds": 0}),
                            ("look", lambda paths: [(1, 1.0)] * len(paths)),
                            ("local_drives", lambda: [dict(d) for d in DRIVES])):
            patch = mock.patch.object(fs, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def make(self, folder="C:\\", dark=None):
        root = tk.Tk()
        root.withdraw()
        if dark is None:
            app = fw.App(root, folder, folder[:2])
        else:
            with mock.patch.object(fw, "windows_dark_mode", return_value=dark):
                app = fw.App(root, folder, folder[:2])
        self.addCleanup(lambda: app.closed or app.close())
        return app

    def wait(self, app, until, seconds=10):
        deadline = time.time() + seconds
        while not until() and time.time() < deadline:
            app.root.update()
            time.sleep(0.01)
        self.assertTrue(until(), "timed out")


def texts(canvas):
    return [canvas.itemcget(i, "text") for i in canvas.find_all() if canvas.type(i) == "text"]


class TabTests(WindowCase):

    def test_tabs_along_the_top_switch_what_is_shown(self):
        app = self.make()
        self.assertEqual([name for name, _ in fw.TABS], ["files", "registry", "cleanroom"])
        self.assertEqual(app.tab, "files")
        self.assertEqual(app.files.winfo_manager(), "pack")
        app.show_tab("registry")
        self.assertEqual(app.tab, "registry")
        self.assertEqual(app.files.winfo_manager(), "")
        self.assertEqual(app.pages["registry"].winfo_manager(), "pack")
        app.show_tab("cleanroom")
        self.assertEqual(app.pages["registry"].winfo_manager(), "")
        self.assertEqual(app.pages["cleanroom"].winfo_manager(), "pack")
        app.show_tab("files")
        self.assertEqual(app.files.winfo_manager(), "pack")

    def test_ctrl_and_a_number_picks_a_tab(self):
        app = self.make()
        for n, name in ((2, "registry"), (3, "cleanroom"), (1, "files")):
            self.assertTrue(app.root.bind(f"<Control-Key-{n}>"))
            app.on_key(f"tab{n}")
            self.assertEqual(app.tab, name)

    def test_the_tab_bar_draws_in_both_themes(self):
        for dark in (True, False):
            with self.subTest(dark=dark):
                app = self.make(dark=dark)
                app.tabs.paint(820)
                self.assertEqual([t for t in texts(app.tabs) if t], ["Files", "Registry", "Clean room"])
                for name, _ in fw.TABS:
                    self.assertTrue(app.tabs.find_withtag("tab-" + name))
                app.close()

    def test_keys_go_to_the_tab_that_is_shown(self):
        app = self.make()
        app.show_tab("registry")
        with mock.patch.object(app, "open_selected") as files_open:
            app.on_key("open")
        files_open.assert_not_called()


class DriveTests(WindowCase):

    def test_the_scope_offers_the_drives_from_a_folder_and_from_a_drive(self):
        for folder, here in (("C:\\Windows", True), ("C:\\", False)):
            with self.subTest(folder=folder):
                app = self.make(folder)
                app.header.paint(720)
                self.assertTrue(app.header.find_withtag("drives"))   # the menu opens from "All of C:"
                self.assertEqual(bool(app.header.find_withtag("here")), here)
                self.assertIn("All of C:", texts(app.header))
                app.close()

    def test_the_drive_menu_lists_every_local_drive(self):
        app = self.make("C:\\Windows")
        app.open_drives()
        rows = app.drive_menu.rows
        self.assertEqual([r["drive"] for r in rows], ["C:", "D:", "E:", "F:"])
        self.assertEqual([r["end"] for r in rows], ["Searching", "Build index", "", ""])
        self.assertEqual([r["off"] for r in rows], [False, False, True, True])
        self.assertEqual(rows[0]["name"], "Windows")
        self.assertEqual(rows[3]["name"], "Local disk")
        self.assertEqual(rows[1]["sub"], "NTFS · no index yet")
        self.assertEqual(rows[2]["sub"], "exFAT · Sonar searches NTFS drives only")
        self.assertEqual(rows[3]["sub"], "Locked with BitLocker")
        self.assertTrue(rows[0]["sub"].startswith("NTFS · "))
        for dark in (True, False):
            app.th = fw.THEMES["dark" if dark else "light"]
            app.drive_menu.paint(400)
            self.assertIn("Build index", texts(app.drive_menu))
        app.close_drives()
        self.assertIsNone(app.drive_menu)

    def test_a_drive_without_an_index_offers_to_build_one(self):
        app = self.make("C:\\Windows")
        with mock.patch.object(fw, "_build_then_start") as build:
            app.switch_drive("D:")
            self.assertEqual(app.drive, "D:")
            self.assertFalse(app.only_here.on)
            self.assertEqual(app.list.state, "noindex")
            self.assertEqual(app.list.title, "No index of D: yet")
            self.assertIn("about 30 s", app.list.body)
            self.assertEqual(app.list.action_label, "Build the index of D:")
            app.list.action()
            build.assert_called_once_with(app, "D:")
        self.assertEqual(app.footer.text, "D: has no index yet")
        app.header.paint(720)
        self.assertFalse(app.header.find_withtag("here"))   # the folder is on C:, not D:
        self.assertIn("All of D:", texts(app.header))

    def test_a_drive_sonar_cannot_search_says_so(self):
        app = self.make()
        app.switch_drive("E:")
        self.assertEqual(app.list.state, "blocked")
        self.assertEqual(app.list.title, "Sonar can't search E:")
        self.assertEqual(app.list.body, "E: is exFAT. Sonar reads the NTFS file table, so it searches NTFS drives "
                                        "only.")
        self.assertIsNone(app.list.action_label)
        self.assertEqual(app.footer.text, "E: is not NTFS")
        app.switch_drive("F:")
        self.assertEqual(app.list.body, "F: is locked with BitLocker. Unlock it to search it.")
        self.assertEqual(app.footer.text, "F: is locked")
        for dark in (True, False):
            app.list.th = fw.THEMES["dark" if dark else "light"]
            app.list.paint(680, 420)
            self.assertIn("Sonar can't search F:", texts(app.list))

    def test_switching_back_searches_that_drive_again(self):
        app = self.make("C:\\Windows")
        app.start()
        self.wait(app, lambda: app.ready)
        with mock.patch.object(fw, "_build_then_start"):
            app.switch_drive("D:")
        self.assertFalse(app.ready)
        self.assertIsNone(app.searcher)
        app.switch_drive("C:")
        self.wait(app, lambda: app.ready)
        app.query.set("readme")
        self.wait(app, lambda: app.shown_seq == app.seq and app.list.items)
        self.assertEqual(app.list.items, [(r"C:\Users\alex\Tools\readme.TXT", False)])
        app.header.paint(720)
        self.assertTrue(app.header.find_withtag("here"))    # back on the folder's drive: "Only" is there again
        self.assertFalse(app.only_here.on)

    def test_a_stale_searcher_cannot_touch_the_new_drive(self):
        app = self.make()
        app.start()
        old = app.searcher
        with mock.patch.object(fw, "_build_then_start"):
            app.switch_drive("D:")
        app.root.update()
        old.join(5)
        for _ in range(20):   # whatever the old searcher posted is run now, and must change nothing
            app.root.update()
            time.sleep(0.01)
        self.assertEqual(app.list.state, "noindex")
        self.assertFalse(app.ready)

    def test_the_window_opens_on_a_drive_with_no_index(self):
        app = self.make("D:\\")
        app.begin()
        self.assertEqual(app.list.state, "noindex")

    def test_with_no_folder_the_window_opens_the_system_drive(self):
        with mock.patch.object(fs, "system_drive", return_value="E:"):
            self.assertEqual(fw.default_folder(), "E:\\")


if __name__ == "__main__":
    unittest.main()
