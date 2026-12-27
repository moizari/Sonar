"""Tests for regsearch. Run from the repo root:  python -m unittest discover tests

Most tests use FakeRegistry (a dict), so they never touch the real registry.
The last class reads (never writes) a small part of the real registry.
"""

import contextlib
import copy
import io
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
sys.path.insert(0, SRC)
import regsearch as rs  # noqa: E402

SZ, EXPAND, BIN, DWORD, MULTI = rs.REG_SZ, rs.REG_EXPAND_SZ, rs.REG_BINARY, rs.REG_DWORD, rs.REG_MULTI_SZ


def node(keys=None, values=None, mtime=0, deny=False):
    return {"keys": keys or {}, "values": values or {}, "mtime": mtime, "deny": deny}


def sample_tree():
    """A small HKCU and HKLM with things to find."""
    hkcu = node(keys={
        "Software": node(keys={
            "Spandrel": node(values={"Version": ("0.4.1", SZ)}, keys={
                "Models": node(values={"RealESRGAN_x4": ("C:\\models\\x4.pth", SZ)}),
            }),
            "Microsoft": node(keys={
                "Windows": node(keys={
                    "Run": node(values={
                        "Updater": ("C:\\Tools\\EinOps\\update.exe --quiet", EXPAND),
                        "Plain": (1, DWORD),
                    }),
                }),
            }),
            "MRU": node(values={"0": ("C:\\x\\esrgan.png".encode("utf-16-le"), BIN)}),
            "Locked": node(deny=True, keys={"Spandrel": node()}),
            "Multi": node(values={"Paths": (["C:\\a", "D:\\Einops\\lib"], MULTI)}),
        }),
    })
    hklm = node(keys={
        "SOFTWARE": node(keys={
            "WOW6432Node": node(keys={"esrgan-ncnn": node(values={"": ("default text", SZ)})}),
            "Unrelated": node(values={"Name": ("nothing here", SZ)}),
        }),
        "SYSTEM": node(keys={"Spandrel": node()}),  # outside the default roots
    })
    return {"HKCU": hkcu, "HKLM": hklm}


def big_tree(width=6, depth=4):
    """A wider tree so several threads really share work."""
    def make(d, prefix):
        if d == 0:
            return node(values={"v": (prefix + " leaf", SZ)})
        return node(keys={f"k{i}": make(d - 1, f"{prefix}/{i}") for i in range(width)},
                    values={"name_" + prefix[-3:]: ("data", SZ)})
    return {"HKCU": make(depth, "root"), "HKLM": node()}


ROOTS = [rs.parse_root(r) for r in rs.DEFAULT_ROOTS]


def as_set(matches):
    return {(k, p, n, tuple(h)) for k, p, n, _t, h in matches}


def finishes(fn, seconds=10):
    """Run fn on a daemon thread. Returns ("done", result), ("raised", error) or
    ("hung", None), so a test of something that used to hang fails instead."""
    out = []

    def run():
        try:
            out.append(("done", fn()))
        except BaseException as e:
            out.append(("raised", e))

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(seconds)
    return out[0] if out else ("hung", None)


class MatchingTests(unittest.TestCase):
    def test_case_insensitive_and_which_terms(self):
        m = rs.Matcher(["Spandrel", "esrgan"])
        self.assertEqual(m.hits("C:\\SPANDREL\\RealESRGAN"), ("Spandrel", "esrgan"))
        self.assertEqual(m.hits("nothing"), ())
        self.assertEqual(m.hits(""), ())
        self.assertEqual(m.hits(None), ())

    def test_duplicate_terms_kept_once(self):
        self.assertEqual(rs.Matcher(["a", "a", "b"]).terms, ["a", "b"])

    def test_no_terms_is_an_error(self):
        with self.assertRaises(ValueError):
            rs.Matcher([])

    def test_data_text(self):
        self.assertEqual(rs.data_text("x", SZ), "x")
        self.assertEqual(rs.data_text("x", EXPAND), "x")
        self.assertEqual(rs.data_text(["a", "b"], MULTI), "a\nb")
        self.assertIsNone(rs.data_text(5, DWORD))
        blob = "C:\\esrgan".encode("utf-16-le")
        self.assertIsNone(rs.data_text(blob, BIN))
        self.assertIn("C:\\esrgan", rs.data_text(blob, BIN, binary=True))

    def test_parse_root(self):
        self.assertEqual(rs.parse_root(r"HKLM\SOFTWARE"), ("HKLM", "SOFTWARE"))
        self.assertEqual(rs.parse_root("hkey_current_user/Software//X\\"), ("HKCU", "Software\\X"))
        self.assertEqual(rs.parse_root("HKCU"), ("HKCU", ""))
        with self.assertRaises(ValueError):
            rs.parse_root(r"HKXX\Foo")

    def test_under(self):
        self.assertTrue(rs.under(r"HKLM\SOFTWARE\X", r"hklm\software"))
        self.assertTrue(rs.under(r"HKLM\SOFTWARE", r"HKLM\SOFTWARE"))
        self.assertFalse(rs.under(r"HKLM\SOFTWAREX", r"HKLM\SOFTWARE"))

    def test_collapse_folds_children_only(self):
        paths = [r"A\B", r"A\B\C", r"A\B\C\D", r"A B", r"A\B2", r"A\BB\C"]
        self.assertEqual(rs.collapse(paths), [(r"A\B", 2), (r"A\B2", 0), (r"A\BB\C", 0), ("A B", 0)])

    def test_path_hash_ignores_case(self):
        self.assertEqual(rs.path_hash(r"HKCU\Software"), rs.path_hash(r"hkcu\SOFTWARE"))
        self.assertNotEqual(rs.path_hash(r"HKCU\Software"), rs.path_hash(r"HKCU\Softwar"))

    def test_key_digest_ignores_value_order(self):
        a = [("x", 1, 10), ("y", 4, 20)]
        self.assertEqual(rs.key_digest(a), rs.key_digest(list(reversed(a))))
        self.assertNotEqual(rs.key_digest(a), rs.key_digest([("x", 1, 10), ("y", 4, 21)]))


class LiveSearchTests(unittest.TestCase):
    def search(self, terms, mode="data", binary=False, roots=ROOTS, jobs=3, tree=None):
        api = rs.FakeRegistry(tree or sample_tree())
        return rs.live_search(terms, roots, mode, binary, jobs=jobs, api=api)

    def test_finds_keys_names_and_data_in_one_pass(self):
        matches, stats, _ = self.search(["spandrel", "ESRGAN", "einops"])
        self.assertEqual(as_set(matches), {
            ("KEY", r"HKCU\Software\Spandrel", None, ("spandrel",)),
            ("NAME", r"HKCU\Software\Spandrel\Models", "RealESRGAN_x4", ("ESRGAN",)),
            ("DATA", r"HKCU\Software\Microsoft\Windows\Run", "Updater", ("einops",)),
            ("DATA", r"HKCU\Software\Multi", "Paths", ("einops",)),
            ("KEY", r"HKLM\SOFTWARE\WOW6432Node\esrgan-ncnn", None, ("ESRGAN",)),
        })
        # The denied key is skipped and counted, and nothing under it is reported.
        self.assertEqual(stats.skipped, 1)
        self.assertEqual(rs.per_term(matches, ["spandrel", "ESRGAN", "einops"]),
                         {"spandrel": 1, "ESRGAN": 2, "einops": 2})

    def test_keys_only_and_names_modes(self):
        keys, stats, _ = self.search(["spandrel", "esrgan", "einops"], mode="keys")
        self.assertEqual({m[0] for m in keys}, {"KEY"})
        self.assertEqual(stats.values, 0)  # values were never read
        names, _, _ = self.search(["spandrel", "esrgan", "einops"], mode="names")
        self.assertEqual({m[0] for m in names}, {"KEY", "NAME"})

    def test_binary_only_when_asked(self):
        plain, _, _ = self.search(["esrgan.png"])
        self.assertEqual(plain, [])
        withbin, _, _ = self.search(["esrgan.png"], binary=True)
        self.assertEqual([(m[0], m[1]) for m in withbin], [("DATA", r"HKCU\Software\MRU")])

    def test_root_limits_scope(self):
        matches, _, _ = self.search(["spandrel"], roots=[("HKLM", "")])
        self.assertEqual([m[1] for m in matches], [r"HKLM\SYSTEM\Spandrel"])
        missing, stats, _ = self.search(["x"], roots=[("HKCU", "Software\\NoSuchKey")])
        self.assertEqual((missing, stats.keys, stats.skipped), ([], 0, 1))

    def test_thread_count_does_not_change_results(self):
        tree = big_tree()
        one, s1, _ = self.search(["leaf", "name_"], tree=tree, jobs=1)
        many, s8, _ = self.search(["leaf", "name_"], tree=tree, jobs=8)
        self.assertEqual(as_set(one), as_set(many))
        self.assertEqual((s1.keys, s1.values), (s8.keys, s8.values))
        # The whole HKCU tree; HKLM\SOFTWARE does not exist in this fake, so it is skipped.
        self.assertEqual((s1.keys, s1.skipped), (1 + 6 + 36 + 216 + 1296, 1))


class JobCountTests(unittest.TestCase):
    def test_fewer_than_one_job_is_a_usage_error(self):
        # --jobs 0 used to start no workers and then wait for them forever.
        for argv in (["search", "x", "--jobs", "0"], ["snap", "before", "--jobs", "-1"],
                     ["index", "--jobs", "0"], ["diff", "before", "--jobs", "0"]):
            err = io.StringIO()
            with self.subTest(argv=argv), contextlib.redirect_stderr(err):
                with self.assertRaises(SystemExit) as ctx:
                    rs.build_parser().parse_args(argv)
                self.assertEqual(ctx.exception.code, 2)
                self.assertIn("--jobs", err.getvalue())

    def test_walkers_refuse_zero_workers_instead_of_waiting_forever(self):
        def sink():
            return rs.SearchSink(rs.Matcher(["x"]), "data", False)
        calls = {
            "threads": lambda: rs.walk_registry(rs.FakeRegistry(sample_tree()), ROOTS, sink, threads=0),
            "processes": lambda: rs.walk_registry_procs(ROOTS, ("search", ["x"], "data", False), jobs=0),
        }
        for name, call in calls.items():
            with self.subTest(name):
                how, what = finishes(call)
                self.assertEqual(how, "raised", name)
                self.assertIsInstance(what, ValueError)


class WordingTests(unittest.TestCase):
    def test_counts_read_as_plain_english(self):
        self.assertEqual(rs.plural(1, "key"), "1 key")
        self.assertEqual(rs.plural(2, "key"), "2 keys")
        self.assertEqual(rs.plural(0, "match", "matches"), "0 matches")
        self.assertEqual(rs.plural(1, "match", "matches"), "1 match")
        self.assertEqual(rs.plural(12000, "value"), "12,000 values")

    def test_ages_read_as_plain_english(self):
        now = time.time()
        self.assertEqual(rs.age_text(now - 20), "less than a minute")
        self.assertEqual(rs.age_text(now - 3 * 60 - 5), "3 min")
        self.assertEqual(rs.age_text(now - 3600 - 5 * 60), "1 h 5 min")
        self.assertEqual(rs.age_text(now - 86400 - 2 * 3600 - 5), "1 day 2 h")
        self.assertEqual(rs.age_text(now - 3 * 86400 - 5), "3 days")

    def test_notes_work_without_a_console(self):
        # The search window runs under pythonw, where sys.stdout and sys.stderr are None.
        saved = sys.stdout, sys.stderr
        sys.stdout = sys.stderr = None
        try:
            rs.note("Catching up...")
        finally:
            sys.stdout, sys.stderr = saved


class RootTests(unittest.TestCase):
    def test_roots_that_are_missing_or_locked_are_told_apart(self):
        api = rs.FakeRegistry(sample_tree())
        roots = [("HKCU", "Software"), ("HKCU", "Software\\Nope"), ("HKCU", "Software\\Locked")]
        self.assertEqual(rs.check_roots(api, roots), [(("HKCU", "Software\\Nope"), "missing"),
                                                      (("HKCU", "Software\\Locked"), "denied")])

    def test_a_root_that_does_not_exist_is_named_not_counted_as_no_access(self):
        # Reads the real registry (nothing is written): the key below must not exist.
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = rs.main(["--root", r"HKCU\Software\sonar-selftest-no-such-key", "x"])
        self.assertEqual(rc, 2)
        self.assertIn(r"no such key: HKCU\Software\sonar-selftest-no-such-key", err.getvalue())
        self.assertNotIn("no access", out.getvalue() + err.getvalue())


class SearchOutputTests(unittest.TestCase):
    def setUp(self):
        self.saved = rs.DATA_DIR
        rs.DATA_DIR = tempfile.mkdtemp(prefix="regsearch-out-")
        rs.write_snapshot(os.path.join(rs.DATA_DIR, "index.db"), ROOTS, [], jobs=2,
                          api=rs.FakeRegistry(sample_tree()), progress=False)

    def tearDown(self):
        shutil.rmtree(rs.DATA_DIR, ignore_errors=True)
        rs.DATA_DIR = self.saved

    def run_main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = rs.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_only_matches_go_to_stdout(self):
        # `regsearch spandrel > found.txt` keeps the matches and nothing else.
        rc, out, err = self.run_main(["--index", "spandrel"])
        self.assertEqual(rc, 0)
        lines = out.splitlines()
        self.assertTrue(lines and all(line.startswith(("KEY ", "NAME ", "DATA ")) for line in lines), lines)
        self.assertIn("Searched the index", err)

    def test_info_without_an_index_says_how_to_make_one(self):
        os.remove(os.path.join(rs.DATA_DIR, "index.db"))
        rc, out, err = self.run_main(["info"])
        self.assertEqual(rc, 2)
        self.assertIn("regsearch index", err)


class SnapshotDiffTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="regsearch-test-")
        self.files = os.path.join(self.dir, "files")
        os.makedirs(os.path.join(self.files, "app", "cache"))
        self.write("app\\config.ini", "a=1")
        self.write("app\\cache\\blob.bin", "x" * 100)
        self.write("keep.txt", "same")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def write(self, rel, text):
        with open(os.path.join(self.files, rel), "w") as f:
            f.write(text)

    def snap(self, name, tree, folders=None):
        path = os.path.join(self.dir, name + ".db")
        rs.write_snapshot(path, ROOTS, [self.files] if folders is None else folders,
                          jobs=3, api=rs.FakeRegistry(tree), progress=False)
        return path

    def test_identical_snapshots_have_no_differences(self):
        a = self.snap("a", sample_tree())
        b = self.snap("b", sample_tree())
        d = rs.diff_snapshots(a, b)
        for k in ("keys_added", "keys_removed", "vals_added", "vals_removed", "vals_changed",
                  "files_added", "files_removed", "files_changed"):
            self.assertEqual(d[k], [], k)

    def test_diff_finds_every_kind_of_change(self):
        before = sample_tree()
        a = self.snap("a", before)

        after = copy.deepcopy(before)
        sw = after["HKCU"]["keys"]["Software"]["keys"]
        # a new key with a subkey and values (what an install leaves)
        sw["NewApp"] = node(values={"InstallDir": ("C:\\NewApp", SZ)},
                            keys={"Settings": node(values={"x": (1, DWORD)})})
        # a whole subtree removed
        del sw["Spandrel"]
        run = sw["Microsoft"]["keys"]["Windows"]["keys"]["Run"]["values"]
        run["Updater"] = ("C:\\Tools\\EinOps\\update.exe --silent", EXPAND)  # data changed
        run["Plain"] = ("1", SZ)  # type changed
        run["Added"] = ("C:\\added.exe", SZ)  # value added
        del sw["Multi"]["values"]["Paths"]  # value removed
        # files: one added, one folder removed, one changed
        self.write("new.log", "hello")
        shutil.rmtree(os.path.join(self.files, "app", "cache"))
        self.write("app\\config.ini", "a=12345")
        b = self.snap("b", after)

        d = rs.diff_snapshots(a, b)
        run_path = r"HKCU\Software\Microsoft\Windows\Run"
        self.assertEqual(sorted(d["keys_added"]), [(r"HKCU\Software\NewApp", 1),
                                                   (r"HKCU\Software\NewApp\Settings", 1)])
        self.assertEqual(sorted(d["keys_removed"]), [(r"HKCU\Software\Spandrel", 1),
                                                     (r"HKCU\Software\Spandrel\Models", 1)])
        self.assertEqual(rs.collapse([p for p, _ in d["keys_added"]]), [(r"HKCU\Software\NewApp", 1)])
        self.assertEqual(d["vals_added"], [(run_path, "Added", "C:\\added.exe")])
        self.assertEqual(d["vals_removed"], [(r"HKCU\Software\Multi", "Paths", "C:\\a\nD:\\Einops\\lib")])
        self.assertEqual(sorted(d["vals_changed"]), [
            (run_path, "Plain", None, "1"),
            (run_path, "Updater", "C:\\Tools\\EinOps\\update.exe --quiet",
             "C:\\Tools\\EinOps\\update.exe --silent"),
        ])
        f = self.files
        self.assertEqual(d["files_added"], [(os.path.join(f, "new.log"), 5, 0)])
        self.assertEqual(sorted(d["files_removed"]), [(os.path.join(f, "app", "cache"), 0, 1),
                                                      (os.path.join(f, "app", "cache", "blob.bin"), 100, 0)])
        self.assertEqual(d["files_changed"], [(os.path.join(f, "app", "config.ini"), 3, 7)])

        only = rs.filter_diff(d, grep=["einops"])
        self.assertEqual(len(only["vals_changed"]), 1)
        self.assertEqual(only["vals_removed"], d["vals_removed"])
        self.assertEqual(only["files_added"], [])
        hidden = rs.filter_diff(d, ignore=["NewApp"])
        self.assertEqual(hidden["keys_added"], [])

    def test_value_that_changed_type_prints(self):
        # A string that became a number has text on one side only.
        d = {"meta_old": {}, "meta_new": {}, "keys_added": [], "keys_removed": [], "vals_added": [],
             "vals_removed": [], "files_added": [], "files_removed": [], "files_changed": [],
             "vals_changed": [(r"HKCU\Software\X", "a", None, "now text"), (r"HKCU\Software\X", "b", "was text", None),
                              (r"HKCU\Software\X", "c", None, None)]}
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rs.print_diff(d)
        text = out.getvalue()
        self.assertIn('"a"  (not text)  =>  now text', text)
        self.assertIn('"b"  was text  =>  (not text)', text)
        self.assertIn('"c"  (data changed)', text)

    def test_diff_lines_are_what_print_diff_prints(self):
        # The window lists the same lines the command prints, sign, path and tail apart.
        d = {"meta_old": {}, "meta_new": {}, "keys_removed": [], "vals_removed": [], "files_removed": [],
             "keys_added": [(r"HKCU\Software\New", 0), (r"HKCU\Software\New\Sub", 0)],
             "vals_added": [(r"HKCU\Software\Run", "Go", "C:\\go.exe")],
             "vals_changed": [(r"HKCU\Software\X", "a", None, "now text")],
             "files_added": [("C:\\T\\dir", 0, 1), ("C:\\T\\dir\\f.txt", 5, 0), ("C:\\T\\big.bin", 2048, 0)],
             "files_changed": [("C:\\T\\c.ini", 3, 7)]}
        reg, files = rs.diff_lines(d)
        self.assertEqual(reg, [("+ KEY  ", r"HKCU\Software\New", "   (+1 subkeys inside)"),
                               ("+ VALUE", r"HKCU\Software\Run", '  ->  "Go" = C:\\go.exe'),
                               ("~ VALUE", r"HKCU\Software\X", '  ->  "a"  (not text)  =>  now text')])
        self.assertEqual(files, [("+ FILE", "C:\\T\\big.bin", "   2.0 KB"), ("~ FILE", "C:\\T\\c.ini", "   3 B => 7 B"),
                                 ("+ DIR ", "C:\\T\\dir", "   (+1 inside)")])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rs.print_diff(d)
        for sign, path, tail in reg + files:
            self.assertIn(f"  {sign} {path}{tail}\n", out.getvalue())

    def test_snapshots_are_listed_by_name_and_file_indexes_left_out(self):
        saved = rs.DATA_DIR
        rs.DATA_DIR = self.dir
        try:
            self.snap("before", sample_tree(), folders=[])
            self.snap("index", sample_tree(), folders=[])
            with open(os.path.join(self.dir, "files-C.db"), "wb") as f:   # filesearch's index lives here too
                f.write(b"")
            with open(os.path.join(self.dir, "broken.db"), "wb") as f:
                f.write(b"not a database")
            snaps = rs.list_snapshots()
            self.assertEqual([name for name, _, _ in snaps], ["before", "index"])
            name, path, meta = snaps[0]
            self.assertEqual(path, os.path.join(self.dir, "before.db"))
            self.assertEqual(meta["keys"], 13)
        finally:
            rs.DATA_DIR = saved

    def test_a_dot_in_a_name_is_part_of_the_name(self):
        with mock.patch.object(rs, "DATA_DIR", self.dir):
            self.assertEqual(rs.snap_path("python 3.14"), os.path.join(self.dir, "python 3.14.db"))
            self.assertEqual(rs.snap_path("x.DB"), os.path.join(self.dir, "x.DB"))
            self.assertEqual(rs.snap_path(r"C:\a\b.sqlite"), r"C:\a\b.sqlite")
            self.snap("python 3.14", sample_tree(), folders=[])
            self.assertEqual([n for n, _, _ in rs.list_snapshots()], ["python 3.14"])
            # Older versions saved it with no .db: still listed, still found under its name.
            os.rename(os.path.join(self.dir, "python 3.14.db"), os.path.join(self.dir, "python 3.14"))
            self.assertEqual([n for n, _, _ in rs.list_snapshots()], ["python 3.14"])
            self.assertEqual(rs.snap_path("python 3.14"), os.path.join(self.dir, "python 3.14"))

    def test_a_snapshot_never_replaces_the_file_index(self):
        with mock.patch.object(rs, "DATA_DIR", self.dir), mock.patch.object(rs, "write_snapshot") as write:
            for name in ("files-c", "FILES-D.db", os.path.join(self.dir, "files-c.db")):
                with self.assertRaises(SystemExit), contextlib.redirect_stdout(io.StringIO()):
                    rs.main(["snap", name])
            write.assert_not_called()

    def test_an_empty_word_does_not_list_the_whole_registry(self):
        with self.assertRaises(SystemExit) as e:
            rs.main(["search", ""])
        self.assertIn("empty", str(e.exception))

    def test_snapshot_on_a_network_path_opens(self):
        import sqlite3
        a = self.snap("a", sample_tree())
        unc = "\\\\127.0.0.1\\" + a[0] + "$" + a[2:]  # the same file through the admin share
        self.assertTrue(rs._ro_uri(unc).startswith("file:////127.0.0.1/"))
        self.assertTrue(rs._ro_uri(a).startswith("file:///" + a[0] + ":/"))
        self.assertIn("%23", rs._ro_uri("C:\\x#y\\s.db"))
        if not os.path.exists(unc):
            self.skipTest("the admin share is not reachable here")
        con = sqlite3.connect(rs._ro_uri(unc), uri=True)
        try:
            self.assertEqual(rs.read_meta(con)["roots"], [rs.root_path(*r) for r in ROOTS])
        finally:
            con.close()

    def test_snapshot_does_not_list_itself(self):
        path = os.path.join(self.files, "inside.db")
        rs.write_snapshot(path, ROOTS, [self.files], jobs=2, api=rs.FakeRegistry(sample_tree()), progress=False)
        import sqlite3
        con = sqlite3.connect(path)
        names = {n for (n,) in con.execute("SELECT name FROM files")}
        con.close()
        self.assertIn("keep.txt", names)
        self.assertFalse([n for n in names if n.startswith("inside.db")], names)

    def test_diff_leaves_out_the_two_snapshot_files(self):
        # Both saved inside a listed folder, so the newer one lists the older one.
        a = os.path.join(self.files, "before.db")
        b = os.path.join(self.files, "after.db")
        for path in (a, b):
            rs.write_snapshot(path, ROOTS, [self.files], jobs=2, api=rs.FakeRegistry(sample_tree()), progress=False)
        d = rs.diff_snapshots(a, b)
        self.assertEqual((d["files_added"], d["files_removed"], d["files_changed"]), ([], [], []))

    def test_the_windows_container_image_is_not_entered(self):
        # Windows never lets go of a folder opened in there (see LAYERS).
        layers = os.path.join(self.files, "Microsoft", "Windows", "Containers", "Layers")
        os.makedirs(os.path.join(layers, "abc", "Files"))
        opened, real = [], os.scandir
        with mock.patch.object(os, "scandir", lambda p: (opened.append(p), real(p))[1]):
            rows = [r for batch in rs.walk_files([self.files]) for r in batch]
        self.assertIn(os.path.dirname(layers), opened)
        self.assertEqual([p for p in opened if p.startswith(layers)], [])
        self.assertIn("Layers", [r[2] for r in rows])
        self.assertNotIn("abc", [r[2] for r in rows])

    def test_a_snapshot_from_before_layers_were_left_out_compares_cleanly(self):
        os.makedirs(os.path.join(self.files, "Microsoft", "Windows", "Containers", "Layers", "abc"))
        with mock.patch.object(rs, "LAYERS", "\\no such folder"):
            a = self.snap("a", sample_tree())
        d = rs.diff_snapshots(a, self.snap("b", sample_tree()))
        self.assertEqual((d["files_added"], d["files_removed"], d["files_changed"]), ([], [], []))

    def test_index_search_finds_no_key_named_after_a_whole_hive(self):
        # A live scan gives a whole hive (the root HKCU) no name of its own to match.
        tree = sample_tree()
        db = self.snap("index", tree, folders=[])
        live, _, _ = rs.live_search(["hkcu"], ROOTS, api=rs.FakeRegistry(tree), jobs=2)
        idx, _, _ = rs.index_search(db, ["hkcu"], ROOTS)
        self.assertEqual((live, idx), ([], []))

    def test_index_search_matches_live_search(self):
        tree = sample_tree()
        db = self.snap("index", tree, folders=[])
        for mode in ("data", "names", "keys"):
            live, _, _ = rs.live_search(["spandrel", "esrgan", "einops"], ROOTS, mode,
                                        api=rs.FakeRegistry(tree), jobs=2)
            idx, meta, _ = rs.index_search(db, ["spandrel", "esrgan", "einops"], ROOTS, mode)
            self.assertEqual(as_set(idx), as_set(live), mode)
        # narrower root, and a term that is not plain ASCII (goes the slow path)
        idx, _, _ = rs.index_search(db, ["spandrel"], [("HKCU", "Software\\Spandrel")])
        self.assertEqual({m[1] for m in idx}, {r"HKCU\Software\Spandrel"})
        tree["HKCU"]["keys"]["Software"]["keys"]["Ünïcode"] = node(values={"n": ("CAFÉ", SZ)})
        db2 = self.snap("index2", tree, folders=[])
        idx, _, _ = rs.index_search(db2, ["café"], ROOTS)
        self.assertEqual([(m[0], m[1]) for m in idx], [("DATA", r"HKCU\Software\Ünïcode")])
        self.assertTrue(rs.index_covers(meta, [("HKLM", "SOFTWARE\\X")]))
        self.assertFalse(rs.index_covers(meta, [("HKLM", "SYSTEM")]))


class ReadOnlyTests(unittest.TestCase):
    def test_only_read_calls_are_used(self):
        """The tool must never write the registry: the only winreg names the
        source touches are reads, hive handles and read-access flags."""
        with open(os.path.join(SRC, "regsearch.py"),
                  encoding="utf-8") as f:
            src = f.read()
        used = set(re.findall(r"_wr\.(\w+)", src))
        allowed = {"OpenKeyEx", "QueryInfoKey", "EnumKey", "EnumValue", "CloseKey",
                   "KEY_QUERY_VALUE", "KEY_ENUMERATE_SUB_KEYS", "KEY_WOW64_64KEY",
                   "HKEY_LOCAL_MACHINE", "HKEY_CURRENT_USER", "HKEY_USERS",
                   "HKEY_CLASSES_ROOT", "HKEY_CURRENT_CONFIG"}
        self.assertTrue(used, "expected some winreg use")
        self.assertLessEqual(used, allowed)
        self.assertNotRegex(src, r"\bimport winreg\b(?! as _wr)")
        self.assertNotRegex(src, r"\bwinreg\.(?!\w*Error)")


@unittest.skipUnless(sys.platform == "win32", "needs Windows")
class RealRegistryTests(unittest.TestCase):
    """Read-only checks on the real registry."""

    def test_processes_and_threads_agree(self):
        roots = [("HKCU", "Software\\Microsoft\\Windows NT")]
        procs, ps, _ = rs.live_search(["windows", "font"], roots, "names", jobs=3)
        threads, ts, _ = rs.live_search(["windows", "font"], roots, "names", jobs=3, api=rs.WinRegistry())
        self.assertEqual(as_set(procs), as_set(threads))
        self.assertEqual(ps.keys, ts.keys)
        self.assertGreater(ps.keys, 0)

    def test_a_failing_worker_process_is_reported_not_waited_for(self):
        # Each worker writes its part of a snapshot here; a folder that does
        # not exist makes every worker fail at once. This used to hang.
        bad = os.path.join(tempfile.gettempdir(), "no-such-sonar-folder", "x", "part")
        roots = [("HKCU", "Software\\Microsoft\\Windows NT")]
        with self.assertRaises(RuntimeError) as ctx:
            rs.walk_registry_procs(roots, ("snap", [bad + "0", bad + "1"]), jobs=2)
        self.assertIn("a worker process failed", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
