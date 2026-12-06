"""Tests for filesearch. Run from the repo root:  python -m unittest discover tests

Most tests use a small made-up drive: index files are built from fake
file-table records, and the change journal is fed fake records. Two tests use
the real drive without administrator rights (the change journal and a test
key under HKCU\\Software\\sonar-selftest, removed afterwards).
"""

import contextlib
import io
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import winreg
from unittest import mock

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
sys.path.insert(0, SRC)
import cleanroom as cr  # noqa: E402
import filesearch as fs  # noqa: E402

ROOT = 0x0005000000000005
HIGH = 0x8001000000000300          # a file ID with the top bit set (stored signed)
D = fs.ATTR_DIRECTORY


def usn_buffer(records, next_usn=1000):
    out = struct.pack("<q", next_usn)
    for frn, parent, reason, attrs, name in records:
        nb = name.encode("utf-16-le")
        rl = (60 + len(nb) + 7) & ~7
        out += fs.REC.pack(rl, 2, 0, frn, parent, 0, 0, reason, 0, 0, attrs, len(nb), 60) + nb
        out += b"\0" * (rl - 60 - len(nb))
    return out


def layout_buffer(files):
    """files: [(frn, attrs, [(parent, name, flags)])] -> a QUERY_FILE_LAYOUT_OUTPUT buffer."""
    entries = []
    for frn, attrs, names in files:
        blobs = []
        for parent, name, flags in names:
            nb = name.encode("utf-16-le")
            size = (24 + len(nb) + 7) & ~7
            blobs.append((parent, nb, flags, size))
        body = b""
        for i, (parent, nb, flags, size) in enumerate(blobs):
            nxt = size if i < len(blobs) - 1 else 0
            body += fs.LAYOUT_NAME.pack(nxt, flags, parent, len(nb)) + b"\0" * 4 + nb + b"\0" * (size - 24 - len(nb))
        entries.append((frn, attrs, body))
    out = b""
    for i, (frn, attrs, body) in enumerate(entries):
        size = 40 + len(body)
        nxt = size if i < len(entries) - 1 else 0
        out += fs.LAYOUT_FILE.pack(1, nxt, 0, attrs, frn, 40 if body else 0) + b"\0" * 12 + body
    return struct.pack("<IIII", len(entries), 16, 0, 0) + out


# A small drive:  C:\Users\alex\Tools, C:\Users\alex\Ünïcode Dir
TREE = [
    (ROOT, D, [(ROOT, ".", 1)]),
    (100, D, [(ROOT, "Users", 1)]),
    (101, D, [(100, "alex", 1)]),
    (102, D, [(101, "Tools", 1)]),
    (103, D, [(101, "Ünïcode Dir", 1)]),
    (200, 0, [(102, "readme.TXT", 1), (102, "README~1.TXT", 2)]),
    (201, 0, [(102, "model.gguf", 3)]),
    (202, 0, [(103, "notes.txt", 1)]),
    (203, 0, [(102, "linked.dll", 1), (101, "linked.dll", 0), (103, "alias.dll", 0)]),
    (HIGH, 0, [(102, "100%_done.txt", 1)]),
    (204, 0, [(999, "orphan.txt", 1)]),
    (207, 0, [(102, "photo[1].jpg", 1)]),
]


def free_drive_letter():
    """A drive letter nothing is using on this PC."""
    used = cr.kernel32.GetLogicalDrives()
    return next(f"{chr(65 + i)}:" for i in range(25, 2, -1) if not used & (1 << i))


class IndexCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "files-C.db")
        files = list(fs.parse_layout(layout_buffer(TREE)))
        self.count, self.links = fs.build_index_file(self.db, "C:", files, 42, 500, ROOT)
        self.con = fs.open_index("C:", self.db)

    def tearDown(self):
        self.con.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def find(self, *terms, **kw):
        r = fs.search(self.con, "C:", list(terms), **kw)
        return [p for p, _ in r["results"]], r


class ParsingTests(unittest.TestCase):
    def test_usn_records(self):
        buf = usn_buffer([(1, 2, fs.REASON_CREATE, 0, "a.txt"), (3, 4, fs.REASON_DELETE, D, "Ünï dir")], 77)
        recs = list(fs.iter_records(buf))
        self.assertEqual([(r[0], r[1], r[4], r[5], r[6]) for r in recs],
                         [(1, 2, fs.REASON_CREATE, 0, "a.txt"), (3, 4, fs.REASON_DELETE, D, "Ünï dir")])

    def test_layout_names_skip_short_names_and_keep_hard_links(self):
        files = {f: (a, n) for f, a, n in fs.parse_layout(layout_buffer(TREE))}
        self.assertEqual(files[200][1], [(102, "readme.TXT", True)])          # 8.3 name left out
        self.assertEqual(files[201][1], [(102, "model.gguf", True)])          # main + short in one name
        self.assertEqual([n for _, n, _ in files[203][1]], ["linked.dll", "linked.dll", "alias.dll"])
        self.assertEqual(fs.split_names(203, files[203][1]),
                         ((102, "linked.dll"), [(101, "linked.dll"), (103, "alias.dll")]))
        self.assertEqual(fs.split_names(ROOT, files[ROOT][1]), (None, []))  # the root is not its own child

    def test_missing_folder_is_a_message_not_a_traceback(self):
        import contextlib
        import io
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = fs.main(["--in", r"C:\no\such\sonar\folder", "x"])
        self.assertEqual(rc, 2)
        self.assertIn("no such folder", err.getvalue())

    def test_any_file_name_can_be_piped(self):
        """Piped output is in the ANSI code page; a name it can't hold must not end the program."""
        env = dict(os.environ, PYTHONIOENCODING="cp1252")
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import filesearch as fs; "
                "fs.main(['--in', 'C:\\\\no\\\\such', 'x']); "
                "fs.print_results({'results': [('C:\\\\测试\\\\😀.txt', False)], 'total': 1, 'sorted': True, "
                "'orphans': 0, 'seconds': 0, 'meta': {'drive': 'C:', 'built': 0, 'updated': 0}, 'update': None})")
        r = subprocess.run([sys.executable, "-c", code, SRC], env=env, capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
        self.assertIn(b"C:\\??\\?.txt", r.stdout)

    def test_signed_ids(self):
        self.assertLess(fs.s64(HIGH), 0)
        self.assertEqual(fs.u64(fs.s64(HIGH)), HIGH)
        self.assertEqual(fs.s64(200), 200)


class SearchTests(IndexCase):
    def test_counts(self):
        self.assertEqual(self.count, 11)   # every entry except the root itself
        self.assertEqual(self.links, 2)

    def test_substring_any_case(self):
        self.assertEqual(self.find("README")[0], [r"C:\Users\alex\Tools\readme.TXT"])
        self.assertEqual(self.find("readme", "notes")[0],
                         [r"C:\Users\alex\Tools\readme.TXT", r"C:\Users\alex\Ünïcode Dir\notes.txt"])

    def test_all_terms(self):
        self.assertEqual(self.find("read", "txt", all_terms=True)[0], [r"C:\Users\alex\Tools\readme.TXT"])

    def test_wildcards_match_the_whole_name(self):
        self.assertEqual(self.find("*.gguf")[0], [r"C:\Users\alex\Tools\model.gguf"])
        self.assertEqual(self.find("*.gg")[0], [])
        self.assertEqual(self.find("model.????")[0], [r"C:\Users\alex\Tools\model.gguf"])

    def test_brackets_are_plain_characters_as_in_explorer(self):
        photo = r"C:\Users\alex\Tools\photo[1].jpg"
        for kw in ({}, {"fts": False}):
            with self.subTest(**kw):
                self.assertEqual(self.find("*[1].jpg", **kw)[0], [photo])
                self.assertEqual(self.find("photo[1]", **kw)[0], [photo])
                self.assertEqual(self.find("photo?1?.jpg", **kw)[0], [photo])
                self.assertEqual(self.find("photo[0-9].jpg", **kw)[0], [])

    def test_folder_given_as_a_bare_drive_means_its_root(self):
        # Explorer passes "C:\" for a drive, which arrives as C:" .
        for given in ('C:"', "C:", " C: ", '"C:\\"', "c:\\"):
            with self.subTest(given=given):
                self.assertEqual(fs.norm_folder(given).upper(), "C:\\")
        self.assertEqual(fs.norm_folder(r'"C:\Users\alex"'), r"C:\Users\alex")

    def test_percent_and_underscore_are_plain_characters(self):
        self.assertEqual(self.find("%_")[0], [r"C:\Users\alex\Tools\100%_done.txt"])
        self.assertEqual(self.find("0_d")[0], [])

    def test_other_alphabets_ignore_case(self):
        paths, _ = self.find("üNÏCODE")
        self.assertEqual(paths, [r"C:\Users\alex\Ünïcode Dir"])

    def test_every_hard_link_name_is_found(self):
        self.assertEqual(self.find("linked")[0], [r"C:\Users\alex\linked.dll", r"C:\Users\alex\Tools\linked.dll"])
        self.assertEqual(self.find("alias")[0], [r"C:\Users\alex\Ünïcode Dir\alias.dll"])

    def test_inside_one_folder(self):
        real = fs.id_of_path
        fs.id_of_path = lambda p: 103
        try:
            paths, r = self.find("dll", "txt", in_folder=r"C:\Users\alex\Ünïcode Dir")
        finally:
            fs.id_of_path = real
        self.assertEqual(paths, [r"C:\Users\alex\Ünïcode Dir\alias.dll", r"C:\Users\alex\Ünïcode Dir\notes.txt"])
        self.assertEqual(r["total"], 2)

    def test_limit_below_one_shows_everything(self):
        every, _ = self.find("t", limit=0)
        self.assertGreater(len(every), 1)
        self.assertEqual(self.find("t", limit=-1)[0], every)
        self.assertEqual(len(self.find("t", limit=1)[0]), 1)

    def test_in_folder_on_another_drive_than_drive_is_refused(self):
        import contextlib
        import io
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = fs.main(["--in", SRC, "--drive", "Q:", "x"])
        self.assertEqual(rc, 2)
        self.assertIn("is not on Q:", err.getvalue())

    def test_folder_lost_from_index_is_counted_not_guessed(self):
        paths, r = self.find("orphan")
        self.assertEqual((paths, r["orphans"], r["total"]), ([], 1, 1))

    def test_too_many_to_sort(self):
        old = fs.SORT_CAP
        fs.SORT_CAP = 2
        try:
            _, r = self.find("t")
        finally:
            fs.SORT_CAP = old
        self.assertFalse(r["sorted"])
        self.assertGreater(r["total"], 2)
        self.assertEqual(len(r["results"]), 2)


class CommandLineSearchTests(IndexCase):
    """`filesearch TERM...` on the small made-up drive."""

    def setUp(self):
        super().setUp()
        self.saved = fs.db_path, fs.query_journal
        fs.db_path = lambda drive: self.db

    def tearDown(self):
        fs.db_path, fs.query_journal = self.saved
        super().tearDown()

    def main_split(self, argv, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        never_elevate = mock.patch.object(cr, "launch_helper", side_effect=AssertionError("asked for admin rights"))
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.object(sys, "stdin", io.StringIO(stdin)), never_elevate:
            rc = fs.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def main(self, argv, stdin=""):
        rc, out, err = self.main_split(argv, stdin)
        return rc, out + err

    def test_a_journal_that_cannot_be_read_is_a_note_not_a_traceback(self):
        def journal_gone(h):  # what query_journal raises after `fsutil usn deletejournal`
            raise OSError(1179, "this drive has no change journal (it may not be NTFS)")
        fs.query_journal = journal_gone
        rc, out = self.main(["readme"])
        self.assertEqual(rc, 0)
        self.assertIn("C:\\Users\\alex\\Tools\\readme.TXT\n", out)
        self.assertIn("could not read the change journal", out)

    def test_only_results_go_to_stdout_so_they_can_be_piped(self):
        # `filesearch *.gguf > list.txt` and `filesearch x | ForEach-Object` must get paths and nothing else.
        rc, out, err = self.main_split(["readme", "--no-update"])
        self.assertEqual(rc, 0)
        self.assertEqual(out, "C:\\Users\\alex\\Tools\\readme.TXT\n")
        self.assertIn("1 match ", err)
        rc, out, err = self.main_split(["t", "--no-update", "--limit", "1"])
        self.assertEqual(len(out.splitlines()), 1)
        self.assertIn("Showing 1 of", err)

    def test_no_terms_shows_how_to_use_it(self):
        rc, out = self.main([])
        self.assertEqual(rc, 0)
        self.assertIn("filesearch build", out)
        self.assertNotIn("error:", out)

    def test_a_gap_in_the_index_is_named_with_the_fix(self):
        self.con.executemany("INSERT OR REPLACE INTO meta VALUES (?,?)", [("gap_from", 1796500000.0),
                                                                          ("gap_to", 1796503600.0)])
        rc, out, err = self.main_split(["readme", "--no-update"])
        self.assertEqual(out, "C:\\Users\\alex\\Tools\\readme.TXT\n")
        self.assertIn("may be missing", err)
        self.assertIn("filesearch build", err)

    def test_a_drive_that_is_not_there_is_named_before_any_prompt(self):
        free = free_drive_letter()
        rc, out = self.main(["--drive", free, "readme"])
        self.assertEqual(rc, 2)
        self.assertIn(f"no drive {free}", out)
        rc, out = self.main(["build", "--drive", free])   # never_elevate: no admin prompt for a missing drive
        self.assertEqual(rc, 2)
        self.assertIn(f"no drive {free}", out)

    def test_ctrl_c_is_a_message_not_a_traceback(self):
        with mock.patch.object(fs, "search", side_effect=KeyboardInterrupt):
            rc, out = self.main(["readme", "--no-update"])
        self.assertEqual(rc, 130)
        self.assertIn("Stopped", out)

    def test_console_prompt_with_no_answer_closes_quietly(self):
        fs.db_path = lambda drive: os.path.join(self.tmp, "no-index-yet.db")
        rc, _ = self.main(["here", self.tmp, "--console"], stdin="")
        self.assertEqual(rc, 0)

    def test_info_reads_plainly(self):
        log = os.path.join(self.tmp, "catch-up.log")
        t = time.mktime(time.strptime(time.strftime("%Y") + "-12-06 19:10", "%Y-%m-%d %H:%M"))
        with open(log, "w", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) + "  C:  12 changes in 0.20 s  peak 30.1 MB\n")
        with mock.patch.object(fs, "CATCH_UP_LOG", log), \
                mock.patch.object(fs, "keep_current_is_on", return_value=True), \
                mock.patch.object(fs, "shell_installed", return_value=[]), \
                mock.patch.object(fs, "shortcut_installed", return_value=False):
            rc, out, _ = self.main_split(["info"])
        self.assertEqual(rc, 0)
        self.assertNotIn("C::", out)
        self.assertIn(f"Last run {fs.when_text(t)}, 12 changes in 0.20 s.", out)
        self.assertNotIn("peak", out)


class FakeLive:
    """Stands in for the drive: file id -> current path (or an error)."""

    def __init__(self, paths, links=None, dirs=None):
        self.paths, self.links, self.calls = paths, links or {}, []
        self.dirs = {k.lower(): v for k, v in (dirs or {}).items()}

    def path(self, frn):
        self.calls.append(frn)
        v = self.paths.get(frn, (None, 2))
        return v if isinstance(v, tuple) else (v, 0)

    def names(self, path, is_dir):
        return self.links.get(path, [path])

    def parent_id(self, path):
        return self.dirs.get(path.rsplit("\\", 1)[0].lower())


DIRS = {r"C:\Users": 100, r"C:\Users\alex": 101, r"C:\Users\alex\Tools": 102, r"C:\Users\alex\Ünïcode Dir": 103}


class JournalTests(IndexCase):
    def test_creates_renames_deletes_and_links(self):
        self.con.execute("INSERT INTO e VALUES (205, 102, 'locked.txt', 0)")
        live = FakeLive({
            300: r"C:\Users\alex\Tools\new.txt",                 # created
            200: r"C:\Users\alex\readme2.TXT",                    # renamed and moved
            203: r"C:\Users\alex\Tools\linked.dll",               # one hard link removed
            205: (None, 5),                                        # access denied: left as is, counted
            104: r"C:\Users\alex\Tools\Sub",                      # new folder
        }, links={r"C:\Users\alex\Tools\linked.dll": [r"C:\Users\alex\Tools\linked.dll", r"C:\Users\alex\linked.dll"]},
            dirs=DIRS)
        recs = fs.iter_records(usn_buffer([
            (300, 102, fs.REASON_CREATE, 0, ""),
            (200, 102, fs.REASON_RENAME_OLD, 0, ""),               # old-name half of a rename: no name change yet
            (200, 101, fs.REASON_RENAME_NEW, 0, ""),
            (201, 102, fs.REASON_DELETE | 0x80000000, 0, ""),
            (202, 103, 0x1, 0, ""),                                # data written: names don't change
            (203, 999, fs.REASON_HARD_LINK, 0, ""),                # the record's parent is the removed link's
            (206, 102, fs.REASON_CREATE, 0, ""), (206, 102, fs.REASON_DELETE, 0, ""),  # made and gone again
            (205, 102, fs.REASON_RENAME_NEW, 0, ""),
            (104, 102, fs.REASON_CREATE, D, ""),
        ]))
        self.con.execute("BEGIN")
        st = fs.apply_journal(self.con, recs, live)
        self.con.execute("COMMIT")
        self.assertEqual(st, {"updated": 4, "removed": 1, "unresolved": 1})
        self.assertNotIn(202, live.calls)   # untouched names are never looked up
        self.assertNotIn(206, live.calls)   # nor files already gone
        self.assertEqual(self.find("new")[0], [r"C:\Users\alex\Tools\new.txt"])
        self.assertEqual(self.find("readme")[0], [r"C:\Users\alex\readme2.TXT"])
        self.assertEqual(self.find("gguf")[0], [])
        self.assertEqual(self.find("linked")[0], [r"C:\Users\alex\linked.dll", r"C:\Users\alex\Tools\linked.dll"])
        self.assertEqual(self.find("alias")[0], [])
        self.assertEqual(self.find("locked")[0], [r"C:\Users\alex\Tools\locked.txt"])
        self.assertEqual(self.find("Sub")[0], [r"C:\Users\alex\Tools\Sub"])
        self.assertEqual(self.find("notes")[0], [r"C:\Users\alex\Ünïcode Dir\notes.txt"])

    def test_folder_rename_moves_everything_inside(self):
        live = FakeLive({102: r"C:\Users\alex\Gear"}, dirs=DIRS)
        self.con.execute("BEGIN")
        fs.apply_journal(self.con, fs.iter_records(usn_buffer([(102, 101, fs.REASON_RENAME_NEW, D, "")])), live)
        self.con.execute("COMMIT")
        self.assertEqual(self.find("gguf")[0], [r"C:\Users\alex\Gear\model.gguf"])

    def test_file_gone_before_lookup_is_removed(self):
        live = FakeLive({}, dirs=DIRS)  # every lookup: not found
        self.con.execute("BEGIN")
        st = fs.apply_journal(self.con, fs.iter_records(usn_buffer([(202, 103, fs.REASON_RENAME_NEW, 0, "")])), live)
        self.con.execute("COMMIT")
        self.assertEqual(st["removed"], 1)
        self.assertEqual(self.find("notes")[0], [])

    def test_a_new_file_in_folders_the_index_never_saw_gets_those_folders(self):
        # After a gap, a folder made during it has no record of its own, only its newer contents do.
        live = FakeLive({301: r"C:\Users\alex\Tools\New Folder\Deeper\found.txt"},
                        dirs=dict(DIRS, **{r"C:\Users\alex\Tools\New Folder": 105,
                                           r"C:\Users\alex\Tools\New Folder\Deeper": 106}))
        self.con.execute("BEGIN")
        fs.apply_journal(self.con, fs.iter_records(usn_buffer([(301, 106, fs.REASON_CREATE, 0, "")])), live)
        self.con.execute("COMMIT")
        self.assertEqual(self.find("found")[0], [r"C:\Users\alex\Tools\New Folder\Deeper\found.txt"])
        self.assertEqual(self.find("Deeper")[0], [r"C:\Users\alex\Tools\New Folder\Deeper"])
        self.assertTrue(fts_intact(self.con))


def fake_journal(jid, first, nxt, buffers=()):
    """Stands in for the drive's change journal in update(). Returns the
    query_journal and JournalReader to patch in, and the (journal id, start)
    of every read, so a test sees where update() resumed."""
    reads = []

    class Reader:
        def __init__(self, h, journal_id, start):
            reads.append((journal_id, start))
            self.next_usn = start

        def chunks(self):
            yield from buffers
            self.next_usn = nxt

    return (lambda h: (jid, first, nxt)), Reader, reads


class GapTests(IndexCase):
    """The change journal is a ring. When it has moved on past the index's last
    update, the index resumes from the oldest change still in it, and notes the
    gap until a rebuild, instead of never taking another change."""

    def update(self, jid, first, nxt, buffers=(), live=None):
        query, reader, reads = fake_journal(jid, first, nxt, buffers)
        with mock.patch.object(fs, "query_journal", query), mock.patch.object(fs, "JournalReader", reader), \
                mock.patch.object(fs, "LiveFiles", lambda h: live or FakeLive({}, dirs=DIRS)):
            st = fs.update(self.con, "C:")
        return st, reads

    def test_a_journal_that_moved_on_is_read_from_its_oldest_change(self):
        before = float(fs.read_meta(self.con)["updated"])   # built with next_usn 500
        live = FakeLive({300: r"C:\Users\alex\Tools\brand-new.txt"}, dirs=DIRS)
        st, reads = self.update(42, 900, 1000, [usn_buffer([(300, 102, fs.REASON_CREATE, 0, "")])], live)
        self.assertEqual(reads, [(42, 900)])
        self.assertEqual(self.find("brand-new")[0], [r"C:\Users\alex\Tools\brand-new.txt"])
        self.assertIsNotNone(st["gap"])
        meta = fs.read_meta(self.con)
        self.assertEqual(int(meta["next_usn"]), 1000)
        self.assertEqual(fs.index_gap(meta)["from"], before)
        st, reads = self.update(42, 950, 1100)                 # the next catch-up carries on as normal...
        self.assertEqual(reads, [(42, 1000)])
        self.assertIsNotNone(st["gap"])                        # ...and still says what may be missing

    def test_a_journal_made_again_is_read_from_its_start(self):
        st, reads = self.update(43, 10, 20)
        self.assertEqual(reads, [(43, 10)])
        self.assertEqual(str(fs.read_meta(self.con)["journal"]), "43")
        self.assertIsNotNone(st["gap"])

    def test_an_index_in_step_has_no_gap(self):
        st, reads = self.update(42, 100, 600)
        self.assertEqual(reads, [(42, 500)])
        self.assertIsNone(st["gap"])
        self.assertIsNone(fs.index_gap(fs.read_meta(self.con)))


def fts_intact(con):
    """SQLite's own check that the full-text index matches the names in e and x."""
    try:
        con.execute("INSERT INTO fe(fe, rank) VALUES('integrity-check', 1)")
        con.execute("INSERT INTO fx(fx, rank) VALUES('integrity-check', 1)")
        return True
    except Exception:
        return False


class FullTextTests(IndexCase):
    QUERIES = [
        (["README"], {}), (["readme", "notes"], {}), (["read", "txt"], {"all_terms": True}),
        (["*.gguf"], {}), (["*.gg"], {}), (["model.????"], {}), (["0_d"], {}), (["0%_d"], {}),
        (["üNÏCODE"], {}), (["ÜNÏ", "dir"], {"all_terms": True}), (["linked"], {}), (["alias"], {}),
        (["dll", "txt"], {}), (["orphan"], {}), (["nothing-here"], {}), (["eadm", "ead", "adm"], {}),
        (["*[1].jpg"], {}), (["*[1]*"], {}), (["photo[0-9]*"], {}),
    ]

    def test_built_with_full_text_index(self):
        self.assertTrue(fs.has_fts(self.con))
        self.assertTrue(fts_intact(self.con))

    def test_index_and_full_scan_agree(self):
        for terms, kw in self.QUERIES:
            with self.subTest(terms=terms):
                fast_paths, fast = self.find(*terms, **kw)
                slow_paths, slow = self.find(*terms, fts=False, **kw)
                self.assertEqual(fast["method"], "index")
                self.assertEqual(slow["method"], "scan")
                self.assertEqual((fast_paths, fast["total"], fast["orphans"]),
                                 (slow_paths, slow["total"], slow["orphans"]))

    def test_short_terms_fall_back_to_reading_every_name(self):
        self.assertEqual(self.find("t")[1]["method"], "scan")
        self.assertEqual(self.find("%_")[1]["method"], "scan")
        self.assertEqual(self.find("*.?")[1]["method"], "scan")
        self.assertEqual(self.find("readme", "tx")[1]["method"], "scan")                   # any of: all must be long
        self.assertEqual(self.find("readme", "tx", all_terms=True)[1]["method"], "index")  # all of: one long is enough
        self.assertEqual(self.find("readme", "tx", all_terms=True)[0], [r"C:\Users\alex\Tools\readme.TXT"])

    def test_query_pieces(self):
        self.assertEqual(fs.plain_run("*.gguf"), ".gguf")
        self.assertEqual(fs.plain_run("model.????"), "model.")
        self.assertEqual(fs.plain_run("a*long[12]x"), "long[12]x")  # [ is a plain character
        self.assertEqual(fs.plain_run("100%_done"), "100%_done")
        self.assertEqual(fs.trigram_query('ab"cd'), '"""cd" AND "ab""" AND "b""c"')
        self.assertEqual(self.find('ab"cd')[0], [])  # a quote in a term is safe

    def test_journal_changes_keep_it_in_step(self):
        live = FakeLive({300: r"C:\Users\alex\Tools\brand-new.txt", 200: r"C:\Users\alex\Tools\renamed.TXT",
                         203: r"C:\Users\alex\Tools\linked.dll"}, dirs=DIRS)
        self.con.execute("BEGIN")
        fs.apply_journal(self.con, fs.iter_records(usn_buffer([
            (300, 102, fs.REASON_CREATE, 0, ""), (200, 102, fs.REASON_RENAME_NEW, 0, ""),
            (201, 102, fs.REASON_DELETE, 0, ""), (203, 102, fs.REASON_HARD_LINK, 0, "")])), live)
        self.con.execute("COMMIT")
        self.assertTrue(fts_intact(self.con))
        self.assertEqual(self.find("brand-new")[0], [r"C:\Users\alex\Tools\brand-new.txt"])
        self.assertEqual(self.find("readme")[0], [])
        self.assertEqual(self.find("renamed")[0], [r"C:\Users\alex\Tools\renamed.TXT"])
        self.assertEqual(self.find("gguf")[0], [])
        self.assertEqual(self.find("alias")[0], [])
        for terms, kw in self.QUERIES + [(["brand"], {}), (["renamed"], {})]:
            with self.subTest(terms=terms):
                self.assertEqual(self.find(*terms, **kw)[0], self.find(*terms, fts=False, **kw)[0])

    def test_older_index_file_gets_it_once(self):
        for name in ("e_ai", "e_ad", "e_au", "x_ai", "x_ad", "x_au"):
            self.con.execute(f"DROP TRIGGER {name}")
        self.con.execute("DROP TABLE fe")
        self.con.execute("DROP TABLE fx")
        self.assertFalse(fs.has_fts(self.con))
        self.assertEqual(self.find("readme")[1]["method"], "scan")
        self.assertIs(fs.ensure_fts(self.con), True)
        self.assertIs(fs.ensure_fts(self.con), False)
        self.assertTrue(fts_intact(self.con))
        for terms, kw in self.QUERIES:
            with self.subTest(terms=terms):
                self.assertEqual(self.find(*terms, **kw)[0], self.find(*terms, fts=False, **kw)[0])


class RealDriveTests(unittest.TestCase):
    """Uses the real C: drive's change journal, as a normal user."""

    def test_journal_lists_a_new_file_until_it_is_deleted(self):
        try:
            jid, start = fs.journal_position("C:")
        except OSError as e:
            self.skipTest(f"no change journal: {e}")
        t0 = time.time() - 1
        d = tempfile.mkdtemp(prefix="fs-selftest-")
        p = os.path.join(d, "born-in-window.txt")
        with open(p, "w") as f:
            f.write("x")
        born = fs.created_between("C:", jid, start, t0, time.time() + 1)
        self.assertIn(p.lower(), [x.lower() for x in born])
        self.assertIn(d.lower(), [x.lower() for x in born])
        os.remove(p)
        born = fs.created_between("C:", jid, start, t0, time.time() + 1)
        self.assertNotIn(p.lower(), [x.lower() for x in born])
        os.rmdir(d)
        self.assertIsNone(fs.created_between("C:", "1", start, t0, time.time()))  # other journal: no answer

    def test_cleanroom_leftovers_from_the_journal(self):
        temp = os.path.expandvars(r"%TEMP%")
        real = fs.created_between
        fs.created_between = lambda *a: [temp + r"\recorded.txt", temp + r"\stray.txt",
                                         r"C:\Windows\elsewhere.log", cr.rs.DATA_DIR + r"\files-C.db-journal"]
        session = {"started": 100.0, "ended": 110.0, "files": [{"path": temp + r"\recorded.txt"}],
                   "usn": {"C:": ["1", 5]}}
        try:
            near, how = cr.find_leftovers(session)
            far, _ = cr.find_leftovers(session, everywhere=True)
        finally:
            fs.created_between = real
        self.assertEqual(how, "journal")
        self.assertEqual([p for p, _ in near], [temp + r"\stray.txt"])
        self.assertEqual(sorted(p for p, _ in far), sorted([temp + r"\stray.txt", r"C:\Windows\elsewhere.log"]))


TEST_BASE = r"Software\sonar-selftest"


def _delete_tree(root, path):
    try:
        with winreg.OpenKey(root, path) as k:
            subs = []
            i = 0
            while True:
                try:
                    subs.append(winreg.EnumKey(k, i))
                    i += 1
                except OSError:
                    break
        for s in subs:
            _delete_tree(root, path + "\\" + s)
        winreg.DeleteKey(root, path)
    except FileNotFoundError:
        pass


class ShellVerbTests(unittest.TestCase):
    """Writes only under HKCU\\Software\\sonar-selftest, and removes it."""

    def setUp(self):
        self.root = winreg.HKEY_CURRENT_USER
        _delete_tree(self.root, TEST_BASE)
        self.places = [TEST_BASE + r"\Classes\Directory\shell", TEST_BASE + r"\Classes\Drive\shell"]
        self.state = os.path.join(tempfile.mkdtemp(), "shell-verb.json")
        # Something else already has a verb under Directory\shell.
        with winreg.CreateKey(self.root, TEST_BASE + r"\Classes\Directory\shell\Other\command") as k:
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, "other.exe")

    def tearDown(self):
        _delete_tree(self.root, TEST_BASE)
        shutil.rmtree(os.path.dirname(self.state), ignore_errors=True)

    def test_install_then_uninstall_leaves_nothing(self):
        keys = fs.shell_install(self.root, self.places, self.state)
        self.assertEqual(len(keys), 2)
        cmd = fs._read_default(self.root, self.places[1] + "\\" + fs.VERB + "\\command")
        self.assertIn("filesearch.py", cmd)
        self.assertTrue(cmd.endswith('here "%V"'))
        with winreg.OpenKey(self.root, self.places[1] + "\\" + fs.VERB) as k:
            icon = winreg.QueryValueEx(k, "Icon")[0]
        self.assertTrue(os.path.isfile(icon), icon)  # the icon that ships in src/
        self.assertEqual(fs.shell_installed(self.root, self.places), self.places)
        fs.shell_uninstall(self.root, self.places, self.state)
        self.assertEqual(fs.shell_installed(self.root, self.places), [])
        self.assertFalse(fs._exists(self.root, TEST_BASE + r"\Classes\Drive"))       # made by install: gone
        self.assertTrue(fs._exists(self.root, TEST_BASE + r"\Classes\Directory\shell\Other"))  # not ours: kept
        self.assertFalse(os.path.exists(self.state))

    def test_refuses_a_key_that_belongs_to_something_else(self):
        with winreg.CreateKey(self.root, self.places[0] + "\\" + fs.VERB + "\\command") as k:
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, "someone-else.exe %V")
        with self.assertRaises(RuntimeError):
            fs.shell_install(self.root, self.places, self.state)
        self.assertFalse(fs._exists(self.root, self.places[1]))  # nothing written
        fs.shell_uninstall(self.root, self.places, self.state)
        self.assertEqual(fs._read_default(self.root, self.places[0] + "\\" + fs.VERB + "\\command"),
                         "someone-else.exe %V")                     # and not removed either

    def test_shortcut_with_hotkey_then_removed(self):
        lnk = os.path.join(os.path.dirname(self.state), "Programs", "Sonar.lnk")
        self.assertEqual(fs.shortcut_install(lnk), lnk)
        self.assertTrue(fs.shortcut_installed(lnk))
        read = ("$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:LNK); "
                "$s.TargetPath; $s.Arguments; $s.Hotkey; $s.IconLocation")
        out = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", read],
                             env=dict(os.environ, LNK=lnk), capture_output=True, text=True).stdout.splitlines()
        target, args, hotkey, icon = out[:4]
        self.assertEqual(os.path.basename(target).lower(), "pythonw.exe")
        self.assertTrue(args.endswith('filesearch.py" here C:\\'), args)
        self.assertEqual(sorted(hotkey.upper().split("+")), ["ALT", "CTRL", "F"])
        self.assertTrue(icon.lower().startswith(fs.ICON.lower()), icon)
        self.assertEqual(fs.shortcut_uninstall(lnk), lnk)
        self.assertFalse(os.path.exists(lnk))

    def test_shortcut_leaves_someone_elses_alone(self):
        lnk = os.path.join(os.path.dirname(self.state), "Sonar.lnk")
        with open(lnk, "wb") as f:
            f.write(b"not ours")
        with self.assertRaises(RuntimeError):
            fs.shortcut_install(lnk)
        self.assertIsNone(fs.shortcut_uninstall(lnk))
        with open(lnk, "rb") as f:
            self.assertEqual(f.read(), b"not ours")

    def test_right_click_opens_the_window_without_a_console(self):
        cmd = fs.verb_command()
        self.assertIn("pythonw.exe", cmd.lower())
        self.assertTrue(cmd.endswith('filesearch.py" here "%V"'), cmd)


class HighlightTests(unittest.TestCase):
    def test_matched_letters_are_marked_for_highlighting(self):
        import filesearch_window as fw
        self.assertEqual(fw.match_spans("Notepad.exe", ["note", "pad"]), [(0, 7)])
        self.assertEqual(fw.match_spans("readme.TXT", ["txt"]), [(7, 10)])
        self.assertEqual(fw.match_spans("aXbXc", ["x"]), [(1, 2), (3, 4)])
        self.assertEqual(fw.match_spans("model.q4.gguf", ["*.gguf"]), [(8, 13)])
        self.assertEqual(fw.match_spans("abc.txt", ["a?c*"]), [(0, 1), (2, 3)])
        self.assertEqual(fw.match_spans("abc", ["zz"]), [])


class WindowTests(IndexCase):
    """The search-as-you-type window, on the small made-up drive. The window
    is hidden, and the change journal is not read (the fake index has no real
    journal behind it)."""

    def setUp(self):
        super().setUp()
        import filesearch_window as fw
        self.fw = fw
        self.saved = fs.db_path, fs.update
        fs.db_path = lambda drive: self.db
        fs.update = lambda con, drive: {"gap": None, "updated": 0, "removed": 0, "seconds": 0}

    def tearDown(self):
        fs.db_path, fs.update = self.saved
        super().tearDown()

    def test_newest_search_wins(self):
        import queue
        posted, done = queue.Queue(), []
        s = self.fw.Searcher("C:", posted.put, lambda *a, **k: None, lambda seq, r: done.append((seq, r)))
        s.start()
        s.submit(1, ["t"], None, False)          # a slow kind of search (every name read)...
        s.submit(2, ["readme"], None, False)     # ...replaced at once by a newer one
        deadline = time.time() + 10
        while time.time() < deadline and not any(seq == 2 for seq, _ in done):
            try:
                posted.get(timeout=0.1)()
            except queue.Empty:
                pass
        s.stop()
        s.join(5)
        seqs = [seq for seq, _ in done]
        self.assertEqual(seqs[-1], 2)
        self.assertEqual([p for p, _ in done[-1][1]["results"]], [r"C:\Users\alex\Tools\readme.TXT"])
        self.assertEqual(done[-1][1]["method"], "index")

    def test_folder_deleted_while_open_does_not_stop_searching(self):
        import queue
        posted, done = queue.Queue(), []
        s = self.fw.Searcher("C:", posted.put, lambda *a, **k: None, lambda seq, r: done.append((seq, r)))
        s.start()
        s.submit(1, ["readme"], r"C:\no\such\sonar\folder", False)   # id_of_path fails: the folder is gone
        deadline = time.time() + 10
        while time.time() < deadline and len(done) < 1:
            try:
                posted.get(timeout=0.1)()
            except queue.Empty:
                pass
        s.submit(2, ["readme"], None, False)                       # the next search still runs
        while time.time() < deadline and len(done) < 2:
            try:
                posted.get(timeout=0.1)()
            except queue.Empty:
                pass
        s.stop()
        s.join(5)
        self.assertEqual([seq for seq, _ in done], [1, 2])
        self.assertIn("Could not search in", done[0][1]["error"])
        self.assertEqual([p for p, _ in done[1][1]["results"]], [r"C:\Users\alex\Tools\readme.TXT"])

    def test_typing_fills_the_list(self):
        import tkinter as tk
        root = tk.Tk()
        root.withdraw()
        try:
            app = self.fw.App(root, "C:\\", "C:")
            app.start()
            deadline = time.time() + 10
            while not app.ready and time.time() < deadline:
                root.update()
                time.sleep(0.01)
            for text in ("l", "li", "lin", "link"):
                app.query.set(text)
                root.update()
            while (app.shown_seq != app.seq or not app.list.items) and time.time() < deadline:
                root.update()
                time.sleep(0.01)
            self.assertEqual(app.list.items, [(r"C:\Users\alex\linked.dll", False),
                                              (r"C:\Users\alex\Tools\linked.dll", False)])
            self.assertIn("2 matches", app.count.cget("text"))
            app.query.set("")
            root.update()
            root.after(200)
            root.update()
            self.assertEqual(app.list.items, [])
            app.seq += 1  # a search that failed (its folder was deleted) shows why
            app.show(app.seq, {"error": "Could not search in C:\\gone: not found."})
            self.assertEqual(app.list.state, "error")
            self.assertEqual(app.list.title, "Could not search in C:\\gone: not found.")
            app.close()
        except Exception:
            root.destroy()
            raise

    def test_a_gap_in_the_index_shows_a_banner_with_a_rebuild_button(self):
        import tkinter as tk
        fs.update = lambda con, drive: {"gap": {"from": 1796500000.0, "to": 1796503600.0},
                                        "updated": 0, "removed": 0, "seconds": 0}
        root = tk.Tk()
        root.withdraw()
        try:
            app = self.fw.App(root, "C:\\", "C:")
            app.start()
            deadline = time.time() + 10
            while not app.ready and time.time() < deadline:
                root.update()
                time.sleep(0.01)
            self.assertTrue(app.banner.shown)
            self.assertIn("may be missing", app.banner.text)
            self.assertEqual(app.banner.action_label, "Rebuild index")
            with mock.patch.object(self.fw, "_build_then_start") as build:
                app.banner.action()
            build.assert_called_once()
            self.assertFalse(app.banner.shown)
            self.assertIsNone(app.searcher)   # its connection is closed, so the new index can replace the file
            app.close()
        except Exception:
            root.destroy()
            raise

    def test_the_theme_follows_windows_light_or_dark(self):
        import tkinter as tk
        for dark, name in ((True, "Sounding"), (False, "Buoy")):
            with self.subTest(dark=dark), mock.patch.object(self.fw, "windows_dark_mode", return_value=dark):
                root = tk.Tk()
                root.withdraw()
                app = self.fw.App(root, "C:\\", "C:")
                try:
                    self.assertEqual(app.th["name"], name)
                finally:
                    app.close()

    def test_nothing_found_in_a_folder_offers_the_whole_drive(self):
        import tkinter as tk
        empty = {"results": [], "total": 0, "seconds": 0.01, "sorted": True, "orphans": 0, "method": "index"}
        for folder, offer in (("C:\\Windows", "Search all of C:"), ("C:\\", None)):
            with self.subTest(folder=folder):
                root = tk.Tk()
                root.withdraw()
                app = self.fw.App(root, folder, "C:")
                try:
                    app.query.set("notepadd")
                    app.seq += 1
                    app.show(app.seq, dict(empty))
                    self.assertEqual(app.list.state, "nothing")
                    self.assertIn("No echo for", app.list.title)
                    self.assertEqual(app.list.action_label, offer)
                    if offer:
                        app.list.action()
                        self.assertFalse(app.only_here.on)
                finally:
                    app.close()

    def test_every_part_draws_in_both_themes(self):
        # Tk never lays out a hidden window, so draw() alone would draw nothing here: paint() takes the size.
        import tkinter as tk
        states = [("loading", "Catching up on changes since 19:23", "", None),
                  ("start", "Type any part of a name.", "Wildcards work too", None),
                  ("nothing", "No echo for “x”.", "Fewer letters, or the whole drive?", "Search all of C:"),
                  ("error", "Could not search in C:\\gone: not found.", "", None)]
        for dark in (True, False):
            with self.subTest(dark=dark), mock.patch.object(self.fw, "windows_dark_mode", return_value=dark):
                root = tk.Tk()
                root.withdraw()
                app = self.fw.App(root, "C:\\Windows", "C:")
                try:
                    app.header.paint(720)
                    self.assertTrue(app.header.find_withtag("every"))
                    app.footer.set_status("Caught up at 19:23", "ok")
                    app.footer.paint(720, 40)
                    app.banner.show("BLIND SPOT", "Changes made between 5 Dec 20:10 and 06:44 may be missing.",
                                    "A rebuild fills the gap in about 30 s.", "Rebuild index")
                    app.banner.paint(680)
                    self.assertTrue(app.banner.find_withtag("button"))
                    for state, title, body, label in states:
                        app.list.show_state(state, title, body, label, (lambda: None) if label else None)
                        app.list.paint(680, 420)
                        self.assertEqual(bool(app.list.find_withtag("action")), bool(label), state)
                    app.list.set_items([(r"C:\Windows\notepad.exe", False), (r"C:\Windows\System32", True)],
                                       ["note"])
                    app.list.paint(680, 420)
                    texts = [app.list.itemcget(i, "text") for i in app.list.find_all() if app.list.type(i) == "text"]
                    self.assertIn("note", texts)       # the matched letters, drawn on their own
                    self.assertIn("pad.exe", texts)
                    self.assertIn("Show in folder", texts)
                finally:
                    app.close()

    def test_the_waves_fade_out_at_both_ends(self):
        # A decorative line never stops dead: each swell starts and ends in the panel's own colour.
        import tkinter as tk
        th = self.fw.THEMES["light"]

        def gap(a, b):
            return max(abs(int(a[i:i + 2], 16) - int(b[i:i + 2], 16)) for i in (1, 3, 5))

        root = tk.Tk()
        root.withdraw()
        try:
            c = tk.Canvas(root)
            self.fw.draw_waves(c, 100, 0, 0.0, th, 1, False)
            segs = sorted((c.coords(i)[0], c.itemcget(i, "fill")) for i in c.find_all() if c.type(i) == "line")
            self.assertLessEqual(gap(segs[0][1], th["list_bg"]), 12)
            self.assertLessEqual(gap(segs[-1][1], th["list_bg"]), 12)
            self.assertIn(th["wave"], [fill for x, fill in segs])   # full strength in the middle
        finally:
            root.destroy()

    def test_the_search_box_and_start_screen_show_the_sonar_logo(self):
        # The finalized logo from src/sonar.ico, at the frame nearest the size asked for.
        import tkinter as tk
        root = tk.Tk()
        root.withdraw()
        app = self.fw.App(root, "C:\\Windows", "C:")
        try:
            self.assertEqual([self.fw.logo_image(px).width() for px in (24, 30, 47)], [24, 32, 48])
            app.header.paint(720)
            logo = app.header.find_withtag("logo")
            self.assertEqual(len(logo), 1)
            self.assertEqual(app.header.itemcget(logo[0], "image"), str(app.logo_small))
            app.list.show_state("start", "Type any part of a name.", "", None, None)
            app.list.paint(680, 420)
            self.assertIn(str(app.logo_big), [app.list.itemcget(i, "image") for i in app.list.find_all()
                                              if app.list.type(i) == "image"])
        finally:
            app.close()

    def test_bundled_fonts_load_and_missing_ones_fall_back(self):
        import tkinter as tk
        import tkinter.font as tkfont
        self.fw.load_fonts()
        root = tk.Tk()
        root.withdraw()
        try:
            fams = set(tkfont.families(root))
            self.assertIn("JetBrains Mono", fams)
            self.assertIn("Bricolage Grotesque", fams)
            # Space Grotesk and Inter Tight are variable fonts: Windows names each weight as a family of its own.
            for stack in (self.fw.GROTESK[400], self.fw.GROTESK[500], self.fw.GROTESK[600],
                          self.fw.INTER[400], self.fw.INTER[500], self.fw.INTER[600]):
                self.assertEqual(self.fw.pick_family(stack, fams), stack[0])
            self.assertEqual(self.fw.pick_family(["No Such Sonar Font", "Segoe UI"], fams), "Segoe UI")
        finally:
            root.destroy()

    def test_closing_the_window_leaves_no_timers_behind(self):
        # A timer left queued fires into the next window as "invalid command name".
        import tkinter as tk
        root = tk.Tk()
        root.withdraw()
        app = self.fw.App(root, "C:\\", "C:")
        app.query.set("readme")   # queues a search to run when typing pauses
        app.close()
        self.assertEqual(root.tk.splitlist(root.tk.call("after", "info")), ())

    def test_long_names_are_shortened_to_fit(self):
        import tkinter as tk
        import tkinter.font as tkfont
        root = tk.Tk()
        root.withdraw()
        try:
            f = tkfont.Font(root, family="Segoe UI", size=10)
            long_path = "C:\\" + "\\".join(["folder"] * 40)
            short = self.fw.fit(long_path, f, 200)
            self.assertTrue(short.startswith("…") and long_path.endswith(short[1:]))
            self.assertLessEqual(f.measure(short), 200)
            self.assertEqual(self.fw.fit("a.txt", f, 200), "a.txt")
        finally:
            root.destroy()

    def test_rows_get_the_real_windows_icon(self):
        import tkinter as tk
        root = tk.Tk()
        root.withdraw()
        try:
            import queue
            inbox = queue.Queue()   # like the window: the icon thread posts, Tk's thread runs
            icons = self.fw.Icons(32, inbox.put)
            icons.start()
            exe, folder = sys.executable, os.path.dirname(sys.executable)
            self.assertIsNone(icons.get(exe, False))        # not ready yet: the row shows a glyph
            icons.get(folder, True)
            deadline = time.time() + 10
            while time.time() < deadline and not (icons.get(exe, False) and icons.get(folder, True)):
                try:
                    inbox.get(timeout=0.05)()
                except queue.Empty:
                    pass
            img = icons.get(exe, False)
            self.assertIsNotNone(img)
            self.assertGreaterEqual(img.width(), 32)
            self.assertIsNotNone(icons.get(folder, True))
            icons.stop()
            icons.join(5)
        finally:
            root.destroy()

    def test_second_launch_brings_the_open_window_forward(self):
        self.assertFalse(self.fw.bring_forward(r"C:\no such sonar window here"))
        self.assertEqual(self.fw.window_title("C:\\"), "Sonar - C:\\")


class IconTests(unittest.TestCase):
    def test_png_of_a_program_and_a_folder(self):
        import shellicon
        shellicon.init_thread()
        for path in (sys.executable, os.path.dirname(sys.executable)):
            data = shellicon.icon_png(path, 48)
            self.assertTrue(data and data.startswith(b"\x89PNG\r\n\x1a\n"), path)
            w, h = struct.unpack(">II", data[16:24])
            self.assertGreaterEqual(min(w, h), 48)
        self.assertIsNone(shellicon.icon_png(r"C:\no\such\file\anywhere.xyz", 48))

    def test_files_of_one_type_share_an_icon_programs_do_not(self):
        import shellicon
        key = shellicon.cache_key
        self.assertEqual(key(r"C:\a\one.TXT", False), key(r"C:\b\two.txt", False))
        self.assertNotEqual(key(r"C:\a\one.exe", False), key(r"C:\b\two.exe", False))
        self.assertNotEqual(key(r"C:\a\x.lnk", False), key(r"C:\b\y.lnk", False))
        self.assertNotEqual(key(r"C:\a", True), key(r"C:\b", True))

    def test_png_encoder_round_trip(self):
        import shellicon
        import zlib
        rgba = bytes([255, 0, 0, 255, 0, 255, 0, 128])  # 2x1: red, half-clear green
        data = shellicon.png(2, 1, rgba)
        idat = data[data.index(b"IDAT") + 4:data.index(b"IEND") - 8]
        self.assertEqual(zlib.decompress(idat), b"\0" + rgba)
        self.assertEqual(shellicon._unpremultiply(bytes([0, 64, 0, 128])), bytes([0, 127, 0, 128]))


if __name__ == "__main__":
    unittest.main()
