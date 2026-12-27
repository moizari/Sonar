"""Tests for filling a gap in the file index without administrator rights.

Most use the made-up drive from test_filesearch and a stand-in for the disk.
RealFolderTests read a temporary folder on the real drive.
"""

import _winapi
import contextlib
import io
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_filesearch as tf  # noqa: E402
import filerepair as fr  # noqa: E402

fs = tf.fs
ROOT, HIGH, D = tf.ROOT, tf.HIGH, tf.D
GAP = (1796500000.0, 1796503600.0)
BEFORE, AFTER = GAP[0] - 86400, GAP[0] + 60
HOME, TOOLS = r"C:\Users\alex", r"C:\Users\alex\Tools"


class FakeDisk:
    """The made-up drive as it is now. tree: folder id -> (path, change time,
    {id: (name, is_dir)}). Files have the path their folder gives them."""

    def __init__(self, tree, shut=(), hidden=()):
        self.tree, self.shut, self.hidden, self.listed, self.asked = tree, set(shut), set(hidden), [], []

    def changed_at(self, frn):
        self.asked.append(frn)
        if frn in self.shut:
            return None, 5
        return (self.tree[frn][1], 0) if frn in self.tree else (None, 87)

    def listing(self, frn):
        self.listed.append(frn)
        if frn not in self.tree:
            return None, 87
        return [(f, n, d) for f, (n, d) in self.tree[frn][2].items()], 0

    def _paths(self, frn):
        return [p.rstrip("\\") + "\\" + inside[frn][0] for p, _t, inside in self.tree.values() if frn in inside]

    def path(self, frn):
        if frn in self.hidden:
            return None, 5
        if frn in self.tree:
            return self.tree[frn][0], 0
        found = self._paths(frn)
        return (found[0], 0) if found else (None, 87)

    def names(self, path, is_dir):
        return [path] if is_dir else next((ps for f in self._files() if path in (ps := self._paths(f))), [path])

    def _files(self):
        return {f for _p, _t, inside in self.tree.values() for f in inside}

    def parent_id(self, path):
        folder = path.rsplit("\\", 1)[0].lower()
        return next((f for f, (p, _t, _i) in self.tree.items() if p.rstrip("\\").lower() == folder), None)


def same_as_index():
    """The drive exactly as tf.TREE indexed it, with nothing changed since."""
    return {
        ROOT: ("C:\\", BEFORE, {100: ("Users", True)}),
        100: (r"C:\Users", BEFORE, {101: ("alex", True)}),
        101: (HOME, BEFORE, {102: ("Tools", True), 103: ("Ünïcode Dir", True), 203: ("linked.dll", False)}),
        102: (TOOLS, BEFORE, {200: ("readme.TXT", False), 201: ("model.gguf", False), 203: ("linked.dll", False),
                              HIGH: ("100%_done.txt", False), 207: ("photo[1].jpg", False)}),
        103: (HOME + "\\Ünïcode Dir", BEFORE, {202: ("notes.txt", False), 203: ("alias.dll", False)}),
    }


def touch(tree, frn, **new):
    """Change what folder frn holds, during the gap. new: id=(name, is_dir), or None to take it out."""
    path, _t, inside = tree[frn]
    inside = dict(inside)
    for k, v in new.items():
        k = int(k.lstrip("_"))
        if v is None:
            del inside[k]
        else:
            inside[k] = v
    tree[frn] = (path, AFTER, inside)


class RepairCase(tf.IndexCase):
    def setUp(self):
        super().setUp()
        self.set_gap(*GAP)

    def set_gap(self, a, b):
        self.con.executemany("INSERT OR REPLACE INTO meta VALUES (?,?)", [("gap_from", a), ("gap_to", b)])

    def gap(self):
        return fs.index_gap(fs.read_meta(self.con))

    def repair(self, tree, **kw):
        self.disk = FakeDisk(tree, **kw)
        return fr.repair(self.con, "C:", self.disk)


class RepairTests(RepairCase):
    def test_an_index_with_no_gap_is_left_alone(self):
        self.con.execute("DELETE FROM meta WHERE k IN ('gap_from', 'gap_to')")
        self.assertIsNone(self.repair({}))

    def test_only_folders_changed_since_the_gap_are_read(self):
        tree = same_as_index()
        touch(tree, 103)
        st = self.repair(tree)
        self.assertEqual(self.disk.listed, [103])
        self.assertEqual((st["updated"], st["removed"], st["closed"]), (0, 0, 0))
        self.assertIsNone(self.gap())

    def test_files_made_deleted_renamed_and_moved_in_the_gap(self):
        tree = same_as_index()
        touch(tree, 102, _300=("made.txt", False), _201=None, _200=("renamed.TXT", False), _207=None)
        touch(tree, 103, _207=("photo[1].jpg", False))
        self.repair(tree)
        self.assertEqual(self.find("made")[0], [TOOLS + r"\made.txt"])
        self.assertEqual(self.find("gguf")[0], [])
        self.assertEqual(self.find("readme")[0], [])
        self.assertEqual(self.find("renamed")[0], [TOOLS + r"\renamed.TXT"])
        self.assertEqual(self.find("photo")[0], [HOME + "\\Ünïcode Dir\\photo[1].jpg"])
        self.assertEqual(self.find("100%")[0], [TOOLS + r"\100%_done.txt"])   # a file ID stored signed
        self.assertTrue(tf.fts_intact(self.con))

    def test_a_whole_new_tree_is_found(self):
        tree = same_as_index()
        touch(tree, 101, _110=("New", True))
        tree[110] = (HOME + r"\New", BEFORE, {111: ("Deeper", True)})   # unpacked with old times: still read
        tree[111] = (HOME + r"\New\Deeper", BEFORE, {310: ("found.txt", False)})
        self.repair(tree)
        self.assertEqual(self.find("found")[0], [HOME + r"\New\Deeper\found.txt"])
        self.assertEqual(self.find("Deeper")[0], [HOME + r"\New\Deeper"])

    def test_a_deleted_tree_goes_with_everything_in_it(self):
        tree = same_as_index()
        touch(tree, 101, _103=None)
        del tree[103]
        self.repair(tree)
        self.assertEqual(self.find("notes")[0], [])
        self.assertEqual(self.find("alias")[0], [])
        self.assertEqual(len(self.find("linked")[0]), 2)   # its other two names are still there
        self.assertEqual(self.con.execute("SELECT count(*) FROM e WHERE frn IN (103, 202)").fetchone()[0], 0)

    def test_a_hard_link_made_and_one_removed(self):
        tree = same_as_index()
        touch(tree, 103, _203=None, _200=("second name.txt", False))
        self.repair(tree)
        self.assertEqual(self.find("alias")[0], [])
        self.assertEqual(sorted(self.find("linked")[0]), [TOOLS + r"\linked.dll", HOME + r"\linked.dll"])
        self.assertEqual(self.find("second name")[0], [HOME + "\\Ünïcode Dir\\second name.txt"])
        self.assertEqual(self.find("readme")[0], [TOOLS + r"\readme.TXT"])

    def test_a_file_that_cannot_be_opened_is_added_as_its_folder_lists_it(self):
        tree = same_as_index()
        touch(tree, 102, _301=("locked.sys", False))
        self.repair(tree, hidden=[301])
        self.assertEqual(self.find("locked.sys")[0], [TOOLS + r"\locked.sys"])

    def test_folders_windows_keeps_closed_are_counted_and_kept(self):
        tree = same_as_index()
        st = self.repair(tree, shut=[103])
        self.assertEqual(st["closed"], 1)
        self.assertEqual(self.find("notes")[0], [HOME + "\\Ünïcode Dir\\notes.txt"])
        meta = fs.read_meta(self.con)
        self.assertIsNone(fs.index_gap(meta))
        self.assertEqual(int(meta["closed"]), 1)

    def test_a_gap_that_opens_during_the_repair_is_kept(self):
        tree = same_as_index()
        t0 = time.time()
        with mock.patch.object(FakeDisk, "listing", autospec=True,
                               side_effect=lambda d, f: (self.set_gap(GAP[0], t0 + 50), ([], 0))[1]):
            touch(tree, 103)
            self.repair(tree)
        self.assertGreaterEqual(self.gap()["from"], t0)   # what was before the repair is filled, what came after is not
        self.assertEqual(self.gap()["to"], t0 + 50)

    def test_a_repair_that_stops_halfway_leaves_the_gap_named(self):
        tree = same_as_index()
        touch(tree, 102, _300=("made.txt", False))
        with mock.patch.object(fs, "apply_journal", side_effect=OSError("stopped")), self.assertRaises(OSError):
            self.repair(tree)
        self.assertFalse(self.con.in_transaction)
        self.assertEqual(self.gap(), {"from": GAP[0], "to": GAP[1]})


LAYERS = r"C:\ProgramData\Microsoft\Windows\Containers\Layers"


class LayerTests(RepairCase):
    """The Windows image that Windows Sandbox and containers use. Windows never
    lets go of a folder opened in there, so the repair must not go in."""

    def setUp(self):
        super().setUp()
        self.above = [(400, ROOT, "ProgramData"), (401, 400, "Microsoft"), (402, 401, "Windows"),
                      (403, 402, "Containers"), (404, 403, "Layers")]
        self.layer = [(405, 404, "abc"), (406, 405, "Files"), (407, 406, "Windows")]

    def index(self, folders):
        self.con.executemany("INSERT INTO e VALUES (?,?,?,1)", folders)

    def with_layers(self):
        self.index(self.above + self.layer)
        self.con.execute("INSERT INTO e VALUES (408, 407, 'kernel99.dll', 0)")
        return self.on_disk()

    def on_disk(self):
        tree = same_as_index()
        touch(tree, ROOT, _400=("ProgramData", True))
        path = "C:"
        steps = self.above + self.layer
        for (frn, _p, name), below in zip(steps, steps[1:] + [None]):
            path += "\\" + name
            tree[frn] = (path, AFTER, {below[0]: (below[2], True)} if below else {408: ("kernel99.dll", False)})
        return tree

    def test_folders_inside_a_layer_are_never_opened(self):
        self.repair(self.with_layers())
        self.assertFalse({406, 407} & set(self.disk.asked + self.disk.listed))
        self.assertEqual(self.find("kernel99")[0], [LAYERS + r"\abc\Files\Windows\kernel99.dll"])   # still found
        self.assertIsNone(self.gap())

    def test_a_layer_made_in_the_gap_is_added_but_not_entered(self):
        tree = self.with_layers()
        tree[404] = (LAYERS, AFTER, {405: ("abc", True), 410: ("newlayer", True)})
        tree[410] = (LAYERS + r"\newlayer", AFTER, {411: ("Files", True)})
        tree[411] = (LAYERS + r"\newlayer\Files", AFTER, {})
        self.repair(tree)
        self.assertEqual(self.find("newlayer")[0], [LAYERS + r"\newlayer"])
        self.assertFalse({410, 411} & set(self.disk.asked + self.disk.listed))

    def test_layers_that_are_all_new_are_not_entered(self):
        self.repair(self.on_disk())   # Windows Sandbox was turned on in the gap
        self.assertEqual(self.find("Containers")[0], [LAYERS.rpartition("\\")[0]])
        self.assertEqual(self.find("abc")[0], [LAYERS + r"\abc"])
        self.assertFalse({405, 406, 407} & set(self.disk.asked + self.disk.listed))

    def test_a_layer_deleted_in_the_gap_goes_with_everything_in_it(self):
        tree = self.with_layers()
        for frn in (405, 406, 407):
            del tree[frn]
        tree[404] = (LAYERS, AFTER, {})
        self.repair(tree)
        self.assertEqual(self.con.execute("SELECT count(*) FROM e WHERE frn BETWEEN 405 AND 408").fetchone()[0], 0)

    def test_other_folders_called_layers_are_read(self):
        self.index([(420, 101, "Layers"), (421, 420, "art")])
        tree = same_as_index()
        touch(tree, 101, _420=("Layers", True))
        tree[420] = (HOME + r"\Layers", AFTER, {421: ("art", True)})
        tree[421] = (HOME + r"\Layers\art", AFTER, {422: ("sky99.psd", False)})
        self.repair(tree)
        self.assertEqual(self.find("sky99")[0], [HOME + r"\Layers\art\sky99.psd"])


class RealFolderTests(unittest.TestCase):
    """What the repair asks of Windows, on a temporary folder."""

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        if fs.drive_problem(self.tmp[:2]):
            self.skipTest("the temporary folder is not on NTFS")
        self.root = fs.open_root(self.tmp[:2])
        self.addCleanup(fs.kernel32.CloseHandle, self.root)
        self.disk = fr.Disk(self.root)

    def test_a_listing_gives_every_name_with_its_file_id(self):
        for i in range(700):   # more than one buffer's worth
            open(os.path.join(self.tmp, f"file number {i:04} with a longish näme.txt"), "w").close()
        os.mkdir(os.path.join(self.tmp, "sub"))
        rows, err = self.disk.listing(fs.id_of_path(self.tmp))
        self.assertEqual(err, 0)
        self.assertEqual({n for _f, n, _d in rows}, set(os.listdir(self.tmp)))
        for f, n, d in rows[::50] + rows[-1:]:
            self.assertEqual(f, fs.id_of_path(os.path.join(self.tmp, n)))
            self.assertEqual(d, n == "sub")

    def test_a_folder_change_shows_even_when_its_date_is_set_back(self):
        frn = fs.id_of_path(self.tmp)
        before = self.disk.changed_at(frn)[0]
        time.sleep(0.05)
        open(os.path.join(self.tmp, "new.txt"), "w").close()
        os.utime(self.tmp, (1e9, 1e9))
        self.assertGreater(self.disk.changed_at(frn)[0], before)

    def test_a_link_to_a_folder_is_a_name_of_its_own_and_never_followed(self):
        target, link = os.path.join(self.tmp, "target"), os.path.join(self.tmp, "link")
        os.mkdir(target)
        open(os.path.join(target, "inside.txt"), "w").close()
        _winapi.CreateJunction(target, link)
        self.addCleanup(os.rmdir, link)
        rows, _ = self.disk.listing(fs.id_of_path(self.tmp))
        frn = next(f for f, n, _d in rows if n == "link")
        self.assertEqual(self.disk.path(frn), (link, 0))
        self.assertEqual(self.disk.listing(frn), ([], 0))

    def test_a_folder_that_is_gone(self):
        sub = os.path.join(self.tmp, "sub")
        os.mkdir(sub)
        frn = fs.id_of_path(sub)
        os.rmdir(sub)
        self.assertIn(self.disk.changed_at(frn)[1], fs.GONE_ERRORS)
        self.assertIn(self.disk.listing(frn)[1], fs.GONE_ERRORS)


class CatchUpTests(tf.IndexCase):
    """`filesearch catch-up`, which the scheduled task and the window both run."""

    def setUp(self):
        super().setUp()
        self.log = os.path.join(self.tmp, "catch-up.log")
        for name, value in (("db_path", lambda drive: self.db), ("CATCH_UP_LOG", self.log)):
            p = mock.patch.object(fs, name, value)
            p.start()
            self.addCleanup(p.stop)

    def catch_up(self, gaps, repair, rc=0):
        """gaps: what each journal replay in turn says is missing."""
        replies = iter(gaps)
        with mock.patch.object(fs, "update", lambda con, d: {"gap": next(replies), "updated": 2, "removed": 1,
                                                             "seconds": 0.1}), \
                mock.patch.object(fr, "repair", side_effect=repair) as r, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(fs.cmd_catch_up("C:"), rc)
        with open(self.log, encoding="utf-8") as f:
            return f.read(), r.call_count

    GAP = {"from": GAP[0], "to": GAP[1]}
    FIXED = {"updated": 5, "removed": 1, "closed": 7, "folders": 9, "seconds": 3.0}

    def test_no_gap_no_repair(self):
        text, calls = self.catch_up([None], [])
        self.assertEqual(calls, 0)
        self.assertIn("3 changes in 0.10 s", text)
        self.assertNotIn("gap", text)

    def test_a_gap_is_filled_and_the_journal_read_once_more(self):
        text, calls = self.catch_up([self.GAP, None], [self.FIXED])
        self.assertEqual(calls, 1)
        self.assertIn("filled the gap from", text)
        self.assertIn("6 changes in 3 s", text)

    def test_a_gap_that_opens_meanwhile_is_filled_too_but_not_for_ever(self):
        text, calls = self.catch_up([self.GAP] * 9, [self.FIXED] * 9)
        self.assertEqual(calls, fs.REPAIR_TRIES)
        self.assertIn("(gap from", text)

    def test_a_repair_that_fails_is_logged(self):
        text, _ = self.catch_up([self.GAP], [OSError("no luck")], rc=1)
        self.assertIn("failed: no luck", text)


class OnlyOneTests(unittest.TestCase):
    def test_a_second_one_waits_for_the_first(self):
        drive = "sonar test"
        inside, leave, order = threading.Event(), threading.Event(), []

        def first():
            with fs.only_one(drive, 5) as mine:
                order.append(("first", mine))
                inside.set()
                leave.wait(5)

        t = threading.Thread(target=first)
        t.start()
        with contextlib.ExitStack() as stack:
            stack.callback(t.join)
            stack.callback(leave.set)
            self.assertTrue(inside.wait(5))
            with fs.only_one(drive, 0.05) as mine:
                order.append(("second", mine))
        with fs.only_one(drive, 5) as mine:
            order.append(("third", mine))
        self.assertEqual(order, [("first", True), ("second", False), ("third", True)])


if __name__ == "__main__":
    unittest.main()
