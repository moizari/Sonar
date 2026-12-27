"""Tests for which files a search finds, in what order, and what it leaves out.
Run from the repo root:  python -m unittest discover tests

The drive is made up. Where a test needs to know what is still on the disk,
the answer is made up too.
"""

import contextlib
import io
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src"))
sys.path.insert(0, HERE)
import filesearch as fs  # noqa: E402
import test_filesearch as tf  # noqa: E402
import words as wd  # noqa: E402

PATHS = [
    r"C:\Program Files\App\notepad.exe", r"C:\Windows\notepad.exe", r"C:\Windows\WinSxS\amd64_x\notepad.exe",
    r"C:\Program Files\App\Assets\NotepadLogo.png", r"C:\Users\alex\Documents\Notepad tips.docx",
    r"C:\Users\alex\Documents\my notepad.txt", r"C:\$Recycle.Bin\S-1\notepad.txt",
    r"C:\Users\alex\node_modules\notepad\index.js",
    r"C:\Users\alex\Documents\DMS Date Sheet.xlsx", r"C:\Users\alex\Documents\update.txt",
    r"C:\Users\alex\Documents\sheet.txt", r"C:\Users\alex\Documents\date_sheet old.pdf",
    r"C:\Users\alex\Pictures\file10.jpg", r"C:\Users\alex\Pictures\file2.jpg", r"C:\Users\alex\Pictures Old\file1.jpg",
]


def make_index(folder, paths):
    """An index of a made-up drive holding these files, and their folders."""
    ids, files = {"C:": tf.ROOT}, [(tf.ROOT, tf.D, [(tf.ROOT, ".", True)])]
    for path in paths:
        parts = path.split("\\")
        for i in range(2, len(parts) + 1):
            p = "\\".join(parts[:i])
            if p not in ids:
                ids[p] = 100 + len(ids)
                files.append((ids[p], tf.D if i < len(parts) else 0, [(ids["\\".join(parts[:i - 1])], parts[i - 1], True)]))
    files.append((9999, 0, [(8888, "notepad lost.txt", True)]))     # its folder is not in the index
    db = os.path.join(folder, "files-C.db")
    fs.build_index_file(db, "C:", files, 42, 500, tf.ROOT)
    return db, ids


class OrderCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.db, self.ids = make_index(self.tmp, PATHS)
        self.con = fs.open_index("C:", self.db)
        self.addCleanup(self.con.close)

    def find(self, *terms, **kw):
        r = fs.search(self.con, "C:", list(terms), **kw)
        return [p for p, _ in r["results"]], r


class RelevanceTests(OrderCase):
    def test_the_program_comes_first_and_clutter_last(self):
        got, _ = self.find("notepad")
        self.assertEqual(got[:2], [r"C:\Program Files\App\notepad.exe", r"C:\Windows\notepad.exe"])
        clutter = [i for i, p in enumerate(got) if "WinSxS" in p or "Recycle" in p or "node_modules" in p]
        self.assertEqual(clutter, list(range(len(got) - len(clutter), len(got))))

    def test_a_program_starting_with_the_word_beats_odd_files_named_so(self):
        # note: Notepad, not some NOTE.CFG deep inside another program.
        db, _ = make_index(tempfile.mkdtemp(dir=self.tmp), [
            r"C:\Program Files\Office\root\FORMS\NOTE.CFG", r"C:\Windows\notepad.exe",
            r"C:\Users\alex\AppData\Roaming\x\note.json", r"C:\Users\alex\Documents\note.txt"])
        con = fs.open_index("C:", db)
        self.addCleanup(con.close)
        got = [os.path.basename(p) for p, _ in fs.search(con, "C:", ["note"])["results"]]
        self.assertEqual(got[:2], ["note.txt", "notepad.exe"])

    def index_of(self, paths):
        db, _ = make_index(tempfile.mkdtemp(dir=self.tmp), paths)
        con = fs.open_index("C:", db)
        self.addCleanup(con.close)
        return con

    def test_the_kinds_people_look_for_come_first_and_in_order(self):
        me = "C:" + os.path.expanduser("~")[2:] + "\\Documents\\"
        wanted = ["epic one.jpg", "epic one.pdf", "epic one.exe", "epic one.docx", "epic one.mp4", "epic one.mp3"]
        con = self.index_of([me + n for n in ["epic one.dll", "epic one.json"] + wanted[::-1]])
        got = [os.path.basename(p) for p, _ in fs.search(con, "C:", ["epic"])["results"]]
        self.assertEqual(got[:6], wanted)
        self.assertEqual(sorted(got[6:]), ["epic one.dll", "epic one.json"])

    def test_epic_is_the_launcher_not_a_file_picker(self):
        start = r"C:\ProgramData\Microsoft\Windows\Start Menu\Programs\Epic Games Launcher.lnk"
        con = self.index_of([
            start, r"C:\Windows\SystemApps\Microsoft.Windows.FilePicker_cw5n1h2txyewy\FilePicker.exe",
            r"C:\Windows\SystemApps\Microsoft.Windows.CapturePicker_10.0.19580.1000_neutral__cw5n1h2txyewy\x.png",
            r"C:\Users\alex\AppData\Local\app\epic.json", r"C:\Users\alex\Pictures\depiction.png",
            r"C:\ProgramData\Epic\x.dat", r"C:\Program Files\Hub\icons\epic.png",      # other programs' insides
            r"C:\Users\alex\AppData\Local\Packages\Gaming\LocalState\epic\y.dat"])
        got = [p for p, _ in fs.search(con, "C:", ["epic"])["results"]]
        self.assertEqual(got[0], start)
        self.assertIn("Picker", got[-1])
        self.assertIn("Picker", got[-2])

    def test_a_start_menu_or_cache_folder_is_not_the_thing_itself(self):
        menu = r"C:\ProgramData\Microsoft\Windows\Start Menu\Programs\Steam"
        con = self.index_of([menu + r"\Steam.lnk", r"C:\Program Files (x86)\Steam\steam.exe",
                             r"C:\Users\alex\Steam Cache\1.bin", r"C:\Users\alex\a\my steam.dll"])
        got = [p for p, _ in fs.search(con, "C:", ["steam"])["results"]]
        self.assertEqual({os.path.basename(p).lower() for p in got[:2]}, {"steam.exe", "steam.lnk"})
        self.assertEqual(got[-1], r"C:\Users\alex\Steam Cache")

    def test_a_full_name_finds_that_file_whatever_kind_it_is(self):
        con = self.index_of([r"C:\Users\alex\a\epic.dll", r"C:\Users\alex\a\epic.dll.png"])
        self.assertTrue(fs.search(con, "C:", ["epic.dll"])["results"][0][0].endswith("epic.dll"))

    def test_your_own_folder_comes_before_another_accounts(self):
        me, other = os.path.expanduser("~")[2:], r"\Users\Default"
        db, _ = make_index(tempfile.mkdtemp(dir=self.tmp), [
            f"C:{other}\\Downloads\\x.txt", f"C:{me}\\Links\\Downloads.lnk", f"C:{me}\\Downloads\\y.txt"])
        con = fs.open_index("C:", db)
        self.addCleanup(con.close)
        self.assertEqual(fs.search(con, "C:", ["downloads"])["results"][0], (f"C:{me}\\Downloads", True))

    def test_a_phrase_finds_the_file_named_so(self):
        got, r = self.find("date sheet")
        self.assertEqual(sorted(got), [r"C:\Users\alex\Documents\DMS Date Sheet.xlsx",
                                       r"C:\Users\alex\Documents\date_sheet old.pdf"])
        self.assertEqual(r["method"], "index")
        self.assertEqual(self.find(wd.Exact("date sheet"))[0], [r"C:\Users\alex\Documents\DMS Date Sheet.xlsx"])

    def test_with_any_word_the_names_holding_both_lead(self):
        got, _ = self.find("date", "sheet")
        self.assertEqual({os.path.basename(p) for p in got[:2]}, {"DMS Date Sheet.xlsx", "date_sheet old.pdf"})

    def test_the_index_and_a_full_scan_agree(self):
        for terms, kw in ((["date sheet"], {}), ([wd.Exact("date sheet")], {}), ([r"alex\documents\my"], {}),
                          (["notepad"], {"exclude": ["winsxs"]}), (["note", "date sheet"], {}),
                          (["notepad"], {"exts": ["exe"]}), (["note", "pad"], {"all_terms": True})):
            with self.subTest(terms=terms, **kw):
                fast, slow = self.find(*terms, **kw), self.find(*terms, fts=False, **kw)
                self.assertTrue(fast[0])
                self.assertEqual((fast[0], fast[1]["total"]), (slow[0], slow[1]["total"]))

    def test_other_orders(self):
        self.assertEqual([os.path.basename(p) for p in self.find("file", kind="pictures", sort="name")[0]],
                         ["file1.jpg", "file2.jpg", "file10.jpg"])       # 2 before 10, as in Explorer
        got, _ = self.find("file", kind="pictures", sort="path")
        self.assertEqual(got, [r"C:\Users\alex\Pictures\file2.jpg", r"C:\Users\alex\Pictures\file10.jpg",
                               r"C:\Users\alex\Pictures Old\file1.jpg"])  # a folder's files stay together
        info = {"file1.jpg": (5, 300.0), "file2.jpg": (900, 100.0), "file10.jpg": (40, 200.0)}
        with mock.patch.object(fs, "look", lambda paths: [info[os.path.basename(p)] for p in paths]):
            self.assertEqual([os.path.basename(p) for p in self.find("file", kind="pictures", sort="date")[0]],
                             ["file1.jpg", "file10.jpg", "file2.jpg"])
            got, r = self.find("file", kind="pictures", sort="size")
        self.assertEqual([os.path.basename(p) for p in got], ["file2.jpg", "file10.jpg", "file1.jpg"])
        self.assertEqual(r["info"][got[0]], (900, 100.0))


class CompleteTests(OrderCase):
    def test_every_match_is_there_past_the_cap(self):
        every, _ = self.find("e", limit=0)
        with mock.patch.object(fs, "RANK_CAP", 3):
            got, r = self.find("e", limit=0)
            self.assertEqual(sorted(got), sorted(every))
            few, r2 = self.find("e", limit=2)
        self.assertEqual(few, every[:2])
        self.assertGreater(r2["total"], 3)

    def test_a_file_whose_folder_is_gone_is_not_counted(self):
        got, r = self.find("notepad", limit=0)
        self.assertEqual((r["total"], r["orphans"]), (len(got), 1))

    def test_one_path_is_listed_once(self):
        # A file replaced while the index had a hole in it is there under its old ID and its new one.
        self.con.execute("INSERT INTO e VALUES (7777, ?, 'notepad.exe', 0)", (self.ids[r"C:\Windows"],))
        got, r = self.find("notepad", limit=0)
        self.assertEqual(got.count(r"C:\Windows\notepad.exe"), 1)
        self.assertEqual(r["total"], len(got))

    def test_a_deleted_file_is_not_shown_or_counted(self):
        gone = r"C:\Windows\notepad.exe"
        everything = self.find("notepad")[1]["total"]
        with mock.patch.object(fs, "look", lambda paths: [None if p == gone else (1, 2.0) for p in paths]):
            got, r = self.find("notepad", check=True)
            self.assertNotIn(gone, got)
            self.assertEqual((r["total"], r["gone"]), (everything - 1, 1))
            got, r = self.find("notepad", check=True, limit=2)
        self.assertEqual(len(got), 2)         # another one takes its place

    def test_look_tells_gone_from_not_allowed(self):
        here = os.path.abspath(__file__)
        deep = os.path.join(self.tmp, *["d" * 60] * 5)
        os.makedirs("\\\\?\\" + deep)          # longer than 260 letters: still there
        size, when = fs.look([here])[0]
        self.assertEqual(size, os.path.getsize(here))
        self.assertAlmostEqual(when, os.path.getmtime(here), 3)
        self.assertEqual([x is None for x in fs.look([here, here + ".gone", deep, self.tmp + r"\no\such"])],
                         [False, True, False, True])
        with mock.patch.object(fs.os, "lstat", side_effect=PermissionError(13, "no", "x", 5)):
            self.assertEqual(fs.look([here]), [(None, None)])

    def test_a_stopped_search_says_so(self):
        with self.assertRaises(fs.Cancelled):
            self.find("e", cancel=lambda: True)


class NarrowingTests(OrderCase):
    def test_a_path_finds_the_file(self):
        self.assertEqual(self.find(r"C:\Windows\notepad.exe")[0], [r"C:\Windows\notepad.exe"])
        self.assertEqual(self.find("windows/notepad.exe")[0], [r"C:\Windows\notepad.exe"])
        self.assertEqual(self.find("C:\\Windows\\")[0], [r"C:\Windows"])
        self.assertEqual(self.find(r"Windows\*.exe")[0], [r"C:\Windows\notepad.exe"])
        self.assertEqual(self.find(r"System32\notepad.exe")[0], [])

    def test_words_left_out_count_in_the_folder_too(self):
        got, _ = self.find("notepad", exclude=["winsxs", "logo"])
        self.assertFalse([p for p in got if "WinSxS" in p or "Logo" in p])
        self.assertIn(r"C:\Windows\notepad.exe", got)

    def test_a_word_left_out_does_not_empty_the_folder_searched(self):
        with mock.patch.object(fs, "id_of_path", lambda p: self.ids[r"C:\Windows"]):
            got, _ = self.find("notepad", in_folder=r"C:\Windows", exclude=["windows"])
        self.assertIn(r"C:\Windows\notepad.exe", got)

    def test_one_kind_of_thing(self):
        for kind, want in (("folders", ["notepad"]), ("pictures", ["NotepadLogo.png"]), ("documents",
                           ["Notepad tips.docx", "my notepad.txt", "notepad.txt"])):
            with self.subTest(kind=kind):
                self.assertEqual([os.path.basename(p) for p in self.find("notepad", kind=kind)[0]], want)
        self.assertTrue(all(p.endswith(".exe") for p in self.find("notepad", kind="programs")[0]))
        self.assertEqual([os.path.basename(p) for p in self.find("notepad", exts=["docx"])[0]], ["Notepad tips.docx"])


class ClosestTests(OrderCase):
    """What the window shows when nothing holds what was typed."""

    def close(self, text, how="phrase"):
        r = fs.find(self.con, "C:", wd.read_query(text, how))
        return [os.path.basename(p) for p, _ in r["results"]], r.get("closest")

    def test_a_real_match_is_left_alone(self):
        names, closest = self.close("date sheet")
        self.assertIsNone(closest)
        self.assertEqual(len(names), 2)

    def test_the_words_in_another_order_then_any_of_them(self):
        names, closest = self.close("sheet dms")
        self.assertEqual((names, closest), (["DMS Date Sheet.xlsx"], ["sheet", "dms"]))
        names, closest = self.close("sheet zzzz")
        self.assertIn("sheet.txt", names)

    def test_a_slip_of_the_finger(self):
        names, closest = self.close("notepda")
        self.assertEqual(names[0], "notepad.exe")
        self.assertTrue(closest)

    def test_the_start_of_the_word(self):
        names, closest = self.close("notepadlogistics")
        self.assertEqual((names, closest), (["NotepadLogo.png"], ["notepadlog"]))

    def test_nothing_like_it(self):
        self.assertEqual(self.close("zzqqzzqq"), ([], None))

    def test_two_or_three_letters_in_common_are_not_a_guess(self):
        self.assertEqual(self.close("notzzqq"), ([], None))
        self.assertEqual(self.close("she%"), ([], None))

    def test_the_wrong_kind_is_said_not_guessed_around(self):
        """notepad is there, only not as a video, so near misses are no help."""
        r = fs.find(self.con, "C:", wd.read_query("notepad", "phrase"), kind="video")
        self.assertEqual((r["results"], r.get("closest"), r["elsewhere"]), ([], None, True))
        r = fs.find(self.con, "C:", wd.read_query("zzqqzzqq", "phrase"), kind="video")
        self.assertFalse(r.get("elsewhere"))

    def test_typescript_is_not_video(self):
        self.assertNotIn("ts", fs.KINDS["video"])


class CommandTests(OrderCase):
    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(fs, "db_path", lambda drive: self.db), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            rc = fs.main([*argv, "--no-update"])
        return rc, out.getvalue().splitlines(), err.getvalue()

    def test_the_options(self):
        self.assertEqual(self.run_main("notepad", "--kind", "pictures")[1],
                         [r"C:\Program Files\App\Assets\NotepadLogo.png"])
        self.assertEqual(self.run_main("notepad", "--ext", "docx")[1], [r"C:\Users\alex\Documents\Notepad tips.docx"])
        self.assertNotIn(r"C:\Windows\notepad.exe", self.run_main("notepad", "--not", "windows")[1])
        paths = self.run_main("notepad", "--sort", "path")[1]
        self.assertEqual(paths, sorted(paths, key=lambda p: p.lower().replace("\\", "\0")))

    def test_an_index_with_a_hole_in_it_is_checked_against_the_disk(self):
        with mock.patch.object(fs, "look", lambda paths: [None] * len(paths)):
            self.assertEqual(len(self.run_main("tips")[1]), 1)        # a whole index is taken at its word
            fs.set_gap(self.con) if hasattr(fs, "set_gap") else self.con.executemany(
                "INSERT OR REPLACE INTO meta VALUES (?,?)", [("gap_from", "1796500000"), ("gap_to", "1796503600")])
            self.con.commit()
            rc, out, err = self.run_main("tips")
        self.assertEqual((rc, out), (1, []))
        self.assertIn("1 match no longer on the disk", err)

    def test_a_script_never_gets_a_guess(self):
        rc, out, _ = self.run_main("notepda")
        self.assertEqual((rc, out), (1, []))


if __name__ == "__main__":
    unittest.main()
