"""Tests for the order registry matches come in, and for one match being
listed once.
Run from the repo root:  python -m unittest discover tests
"""

import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src"))
sys.path.insert(0, HERE)
import regsearch as rs  # noqa: E402
import test_regsearch as tr  # noqa: E402
import words as wd  # noqa: E402

SID = "S-1-5-21-1-2-3-1001"


def tidy(*matches, terms=("app",), sort="best"):
    return [m[:3] for m in rs.tidy(list(matches), list(terms), sort)]


class TidyTests(unittest.TestCase):
    def test_a_key_comes_before_its_own_values(self):
        got = tidy(("DATA", r"HKCU\Software\App", "Dir", r"C:\App", ("app",)),
                   ("NAME", r"HKCU\Software\App", "AppId", "1", ("app",)),
                   ("KEY", r"HKCU\Software\App", None, None, ("app",)))
        self.assertEqual([k for k, _, _ in got], ["KEY", "NAME", "DATA"])

    def test_the_best_match_leads_whichever_hive_it_is_in(self):
        got = tidy(("DATA", r"HKCU\Software\Aaa", "x", r"C:\some\happy\file", ("app",)),
                   ("KEY", r"HKCU\Software\Happy", None, None, ("app",)),
                   ("KEY", r"HKLM\SOFTWARE\App", None, None, ("app",)))
        self.assertEqual([p for _, p, _ in got], [r"HKLM\SOFTWARE\App", r"HKCU\Software\Happy", r"HKCU\Software\Aaa"])

    def test_letters_that_only_happen_to_meet_come_last(self):
        got = tidy(("KEY", r"HKCU\Software\CapturePicker", None, None, ("epic",)),
                   ("DATA", r"HKCU\Software\Aaa", "Name", "FilePicker", ("epic",)),
                   ("DATA", r"HKLM\SOFTWARE\Run", "Start", r"C:\Program Files\Epic Games\Launcher.exe", ("epic",)),
                   ("KEY", r"HKLM\SOFTWARE\Epic Games", None, None, ("epic",)), terms=("epic",))
        self.assertEqual([p.rpartition("\\")[2] for _, p, _ in got], ["Epic Games", "Run", "CapturePicker", "Aaa"])

    def test_windows_own_lists_come_last(self):
        junk = r"HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Installer\UserData\S-1-5-18\Components\0A"
        got = tidy(("NAME", junk, "app", "1", ("app",)), ("DATA", r"HKCU\Software\X", "p", "happy", ("app",)))
        self.assertEqual(got[-1][1], junk)

    def test_one_value_is_one_match(self):
        got = rs.tidy([("NAME", r"HKCU\X", "app", "the app and tool", ("app",)),
                       ("DATA", r"HKCU\X", "app", "the app and tool", ("app", "tool"))], ["app", "tool"])
        self.assertEqual(got, [("NAME", r"HKCU\X", "app", "the app and tool", ("app", "tool"))])

    def test_a_key_seen_twice_is_one_match(self):
        same = [("KEY", r"HKCU\Software\App", None, None, ("app",)),
                ("KEY", rf"HKU\{SID}\Software\App", None, None, ("app",)),
                ("KEY", r"HKCU\Software\Classes\App", None, None, ("app",)),
                ("KEY", rf"HKU\{SID}_Classes\App", None, None, ("app",)),
                ("KEY", r"HKLM\SYSTEM\CurrentControlSet\Services\App", None, None, ("app",)),
                ("KEY", r"HKLM\SYSTEM\ControlSet001\Services\App", None, None, ("app",))]
        with mock.patch.object(rs, "own_sid", return_value=SID):
            got = tidy(*same)
        self.assertEqual(sorted(p for _, p, _ in got),
                         [r"HKCU\Software\App", r"HKCU\Software\Classes\App",
                          r"HKLM\SYSTEM\CurrentControlSet\Services\App"])

    def test_another_accounts_key_is_its_own_match(self):
        with mock.patch.object(rs, "own_sid", return_value=SID):
            got = tidy(("KEY", r"HKCU\Software\App", None, None, ("app",)),
                       ("KEY", r"HKU\S-1-5-21-1-2-3-1002\Software\App", None, None, ("app",)))
        self.assertEqual(len(got), 2)

    def test_this_accounts_hive_is_known(self):
        import winreg
        winreg.CloseKey(winreg.OpenKey(winreg.HKEY_USERS, rs.own_sid()))   # it is loaded, so it is right
        self.assertTrue(rs.own_sid().startswith("S-1-5-"))

    def test_words_can_be_left_out(self):
        found = [("KEY", r"HKCU\Old\App", None, None, ("app",)), ("DATA", r"HKCU\X", "a", "app old", ("app",)),
                 ("KEY", r"HKCU\App", None, None, ("app",))]
        self.assertEqual(rs.leave_out(found, ["old"]), found[2:])
        self.assertEqual(rs.leave_out(found, []), found)

    def test_path_order_is_still_there(self):
        got = tidy(("KEY", r"HKLM\B\App", None, None, ("app",)), ("KEY", r"HKCU\A\Happy", None, None, ("app",)),
                   sort="path")
        self.assertEqual([p for _, p, _ in got], [r"HKCU\A\Happy", r"HKLM\B\App"])


class PhraseTests(unittest.TestCase):
    TREE = {"HKCU": tr.node(keys={"Software": tr.node(keys={
        "VisualStudio": tr.node(), "Visual Studio Setup": tr.node(), "Studio Visual": tr.node(),
        "Paths": tr.node(values={"a": (r"C:\Visual_Studio\x", tr.SZ)})})})}

    def test_a_phrase_matches_live_and_in_the_index(self):
        api, roots = rs.FakeRegistry(self.TREE), [("HKCU", "Software")]
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "s.db")
            rs.write_snapshot(db, roots, [], jobs=2, api=api, progress=False)
            for term, want in (("visual studio", ["Paths", "Visual Studio Setup", "VisualStudio"]),
                               (wd.Exact("visual studio"), ["Visual Studio Setup"])):
                with self.subTest(term=term):
                    live, _, _ = rs.live_search([term], roots, api=api, jobs=2)
                    idx, _, _ = rs.index_search(db, [term], roots)
                    self.assertEqual(sorted(m[1].rsplit("\\", 1)[-1] for m in live), want)
                    self.assertEqual(sorted(map(repr, live)), sorted(map(repr, idx)))

    def test_the_piece_shown_holds_the_phrase(self):
        text = "x" * 400 + r"\Visual_Studio\bin" + "y" * 400
        self.assertIn("Visual_Studio", rs.snippet(text, ["visual studio"]))


class StopTests(unittest.TestCase):
    def test_a_scan_of_the_real_registry_can_be_stopped(self):
        stop = threading.Event()
        threading.Timer(0.6, stop.set).start()
        t = time.time()
        with self.assertRaises(rs.Stopped):
            rs.live_search(["zzzz-not-there"], [("HKLM", "SOFTWARE"), ("HKLM", "SYSTEM")], jobs=2, stop=stop)
        self.assertLess(time.time() - t, 4)


if __name__ == "__main__":
    unittest.main()
