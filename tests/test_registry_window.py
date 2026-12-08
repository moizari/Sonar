"""Tests for the Registry tab of the Sonar window.
Run from the repo root:  python -m unittest discover tests

Searches and snapshots read the made-up registry of test_regsearch, the
snapshots live in a temp folder, and Registry Editor is never started.
"""

import copy
import os
import shutil
import sys
import tempfile
import time
import unittest
import winreg
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src"))
sys.path.insert(0, HERE)
import regsearch as rs  # noqa: E402
import regsearch_window as rw  # noqa: E402
import test_regsearch as tr  # noqa: E402
import test_window as tw  # noqa: E402

REAL_LIVE, REAL_WRITE = rs.live_search, rs.write_snapshot


class RegistryTabCase(tw.WindowCase):

    def setUp(self):
        super().setUp()
        self.data = tempfile.mkdtemp(prefix="sonar-reg-")
        self.addCleanup(shutil.rmtree, self.data, True)
        self.tree = tr.sample_tree()

        def live(terms, roots, mode="data", binary=False, jobs=8, api=None):
            return REAL_LIVE(terms, roots, mode, binary, jobs=2, api=rs.FakeRegistry(self.tree))

        def write(path, roots, folders, jobs=8, api=None, progress=True):
            return REAL_WRITE(path, roots, [], jobs=2, api=rs.FakeRegistry(self.tree), progress=False)

        for target, name, value in ((rs, "DATA_DIR", self.data), (rs, "live_search", live),
                                    (rs, "write_snapshot", write)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def page(self, dark=None):
        app = self.make(dark=dark)
        app.show_tab("registry")
        return app, app.pages["registry"]

    def search(self, app, p, text):
        p.query.set(text)
        p.key("open")
        self.wait(app, lambda: not p.busy and p.list.state in ("results", "nothing"))


class SearchTests(RegistryTabCase):

    def test_it_starts_ready_to_type(self):
        app, p = self.page()
        self.assertEqual(p.view, "search")
        self.assertEqual(p.list.state, "start")
        self.assertEqual(p.list.title, "Type words, then press Enter.")
        self.assertIn("Case doesn’t matter", p.list.body)

    def test_enter_searches_keys_names_and_data(self):
        app, p = self.page()
        self.search(app, p, "spandrel einops")
        paths = [(m[0], m[1]) for m in p.list.items]
        self.assertIn(("KEY", r"HKCU\Software\Spandrel"), paths)
        self.assertIn(("DATA", r"HKCU\Software\Microsoft\Windows\Run"), paths)
        self.assertEqual(paths, sorted(paths, key=lambda x: x[1].lower()))
        self.assertIn("matches", p.footer.text)
        p.list.paint(680, 420)
        self.assertIn("Open in Registry Editor", tw.texts(p.list))
        self.assertIn("KEY", tw.texts(p.list))

    def test_nothing_found_says_so(self):
        app, p = self.page()
        self.search(app, p, "zzzz")
        self.assertEqual(p.list.state, "nothing")
        self.assertEqual(p.list.title, "No echo for “zzzz”.")

    def test_the_mode_and_where_to_look_change_the_search(self):
        app, p = self.page()
        p.set_mode("keys")
        self.search(app, p, "einops")
        self.assertEqual(p.list.state, "nothing")       # einops is only in data
        p.set_mode("data")
        p.set_roots(1)                                   # HKCU only
        self.search(app, p, "esrgan")
        self.assertTrue(all(m[1].startswith("HKCU") for m in p.list.items), p.list.items)
        p.header.paint(720)
        self.assertIn("In HKCU", tw.texts(p.header))
        self.assertIn("Names and data", tw.texts(p.header))

    def test_enter_on_a_result_opens_registry_editor_there(self):
        app, p = self.page()
        self.search(app, p, "spandrel")
        with mock.patch.object(rw, "open_in_regedit") as opened:
            p.key("open")    # the words have not changed since the search: Enter opens the result
        opened.assert_called_once_with(p.list.selected()[1])
        with mock.patch.object(rw, "open_in_regedit") as opened:
            p.query.set("spandrel x")
            p.key("open")    # new words: Enter searches again
            self.wait(app, lambda: not p.busy)
        opened.assert_not_called()

    def test_copy_takes_the_key_path(self):
        app, p = self.page()
        self.search(app, p, "spandrel")
        p.key("copy")
        self.assertEqual(app.root.clipboard_get(), p.list.selected()[1])


class RegeditTests(unittest.TestCase):

    def test_paths_are_spelled_out_for_registry_editor(self):
        for short, full in ((r"HKCU\Software\X", r"Computer\HKEY_CURRENT_USER\Software\X"),
                            (r"HKLM\SOFTWARE", r"Computer\HKEY_LOCAL_MACHINE\SOFTWARE"),
                            (r"HKU\S-1-5-18", r"Computer\HKEY_USERS\S-1-5-18"),
                            ("HKCR", r"Computer\HKEY_CLASSES_ROOT"),
                            (r"HKCC\System", r"Computer\HKEY_CURRENT_CONFIG\System")):
            self.assertEqual(rw.regedit_path(short), full)

    def test_registry_editor_opens_at_the_key(self):
        key = r"Software\sonar-selftest\Regedit"
        self.addCleanup(lambda: winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key))
        with mock.patch.object(rw, "REGEDIT_KEY", key), mock.patch.object(rw.os, "startfile") as start:
            rw.open_in_regedit(r"HKCU\Software\Python")
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            self.assertEqual(winreg.QueryValueEx(k, "LastKey")[0], r"Computer\HKEY_CURRENT_USER\Software\Python")
        start.assert_called_once_with("regedit.exe", arguments="-m")


class SnapshotTests(RegistryTabCase):

    def snap(self, name, tree):
        REAL_WRITE(os.path.join(self.data, name + ".db"), tr.ROOTS, [], jobs=2, api=rs.FakeRegistry(tree),
                   progress=False)

    def test_snapshots_are_listed_newest_first(self):
        self.snap("before", self.tree)
        time.sleep(0.05)
        self.snap("after", self.tree)
        with open(os.path.join(self.data, "files-C.db"), "w") as f:
            f.write("not a snapshot")
        app, p = self.page()
        p.set_view("snapshots")
        self.assertEqual([r["name"] for r in p.snaps.items], ["after", "before"])
        self.assertIn("13 keys", p.snaps.items[0]["meta"])
        self.assertTrue(p.snaps.items[0]["meta"].startswith("Taken today at "))
        p.snaps.paint(680, 420)
        self.assertIn("Compare with now", tw.texts(p.snaps))
        self.assertIn("Compare with…", tw.texts(p.snaps))

    def test_no_snapshots_yet(self):
        app, p = self.page()
        p.set_view("snapshots")
        self.assertEqual(p.snaps.state, "start")
        self.assertEqual(p.snaps.title, "No snapshots yet.")

    def test_two_snapshots_compared(self):
        self.snap("before", self.tree)
        after = copy.deepcopy(self.tree)
        after["HKCU"]["keys"]["Software"]["keys"]["NewApp"] = tr.node(values={"Dir": ("C:\\NewApp", tr.SZ)})
        del after["HKCU"]["keys"]["Software"]["keys"]["Multi"]
        self.snap("after", after)
        app, p = self.page()
        p.set_view("snapshots")
        p.compare("before", "after")
        self.wait(app, lambda: p.view == "diff" and not p.busy)
        rows = [(r.get("sign", "").strip(), r.get("path")) for r in p.diff.items if not r.get("head")]
        self.assertIn(("+ KEY", r"HKCU\Software\NewApp"), rows)
        self.assertIn(("- KEY", r"HKCU\Software\Multi"), rows)
        heads = [r for r in p.diff.items if r.get("head")]
        self.assertEqual([h["label"] for h in heads], ["REGISTRY", "FILES"])
        self.assertIn("1 key added", heads[0]["sum"])
        p.filter.set("newapp")
        p.apply_filter()
        rows = [r["path"] for r in p.diff.items if not r.get("head") and r.get("path")]
        self.assertEqual(rows, [r"HKCU\Software\NewApp"])
        p.diff.paint(680, 420)
        p.diffhead.paint(680)
        self.assertIn("after", tw.texts(p.diffhead))
        p.key("escape")
        self.assertEqual(p.view, "snapshots")

    def test_compare_with_now_takes_a_snapshot_first(self):
        self.snap("before", self.tree)
        app, p = self.page()
        p.set_view("snapshots")
        p.compare_now("before")
        self.assertEqual(p.snaps.state, "loading")
        self.assertIn("before-now", p.snaps.body)
        self.wait(app, lambda: p.view == "diff" and not p.busy)
        self.assertTrue(os.path.exists(os.path.join(self.data, "before-now.db")))
        heads = [r for r in p.diff.items if r.get("head")]
        self.assertEqual(heads[0]["sum"], "no changes")

    def test_take_a_snapshot_by_name(self):
        app, p = self.page()
        p.set_view("snapshots")
        p.snap_name.set("mine")
        p.take()
        self.wait(app, lambda: not p.busy)
        self.assertEqual([r["name"] for r in p.snaps.items], ["mine"])
        p.snap_name.set("bad/name")
        p.take()
        self.assertFalse(p.busy)
        self.assertIn("can't", p.footer.text)


class DrawingTests(RegistryTabCase):

    def test_every_part_draws_in_both_themes(self):
        for dark in (True, False):
            with self.subTest(dark=dark):
                app, p = self.page(dark=dark)
                p.switch.paint(720)
                self.assertIn("Snapshots", tw.texts(p.switch))
                p.header.paint(720)
                for state in ("start", "loading", "nothing"):
                    p.list.show_state(state, "A title", "A body")
                    p.list.paint(680, 420)
                p.set_view("snapshots")
                p.snapbar.paint(720)
                self.assertIn("Take snapshot", tw.texts(p.snapbar))
                p.footer.paint(720, 40)
                app.close()


if __name__ == "__main__":
    unittest.main()
