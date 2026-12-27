"""filesearch: find any file or folder on a drive by name, in well under a second. Part of Sonar.

    filesearch build                  index C: from the drive's own file table (asks for admin once)
    filesearch spandrel esrgan        names containing any of these words, anywhere on C:
    filesearch *.gguf                 * and ? match the whole name, like in Explorer
    filesearch --in "C:\\Tools" foo   only inside one folder
    filesearch here "C:\\Tools"       the window the right-click menu opens
    filesearch shell-install          add "Fast search here" to the right-click menu and a Start menu
                                      entry "Sonar" with the shortcut Ctrl+Alt+F (your account only)
    filesearch shell-uninstall        remove both again
    filesearch keep-current on|off    catch up every 5 minutes, and fill any gap (a scheduled task)
    filesearch info

How it stays current without running in the background: NTFS keeps a change
journal of every create, delete and rename on the drive. Each search first
reads the journal from where the last search stopped and applies those
changes to the index, so results always match the drive as it is now. Reading
the journal needs no administrator rights, but Windows leaves the names out
of what it gives a normal user, so each changed file is opened by its ID to
learn its current name. When the journal no longer reaches back far enough,
`filesearch catch-up` fills the gap from the folders that changed since (see
filerepair). Only the first build (reading the whole file table) needs
administrator rights.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import ctypes.wintypes as wt
import datetime as _dt
import math
import os
import re
import shutil
import sqlite3
import stat
import struct
import subprocess
import sys
import time
import traceback
import winreg

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import regsearch as rs  # noqa: E402
import words as wd  # noqa: E402

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.CreateFileW.restype = wt.HANDLE
kernel32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.DWORD, wt.HANDLE]
kernel32.DeviceIoControl.argtypes = [wt.HANDLE, wt.DWORD, ctypes.c_void_p, wt.DWORD, ctypes.c_void_p, wt.DWORD,
                                     ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
kernel32.OpenFileById.restype = wt.HANDLE
kernel32.OpenFileById.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD]
kernel32.GetFinalPathNameByHandleW.restype = wt.DWORD
kernel32.GetFinalPathNameByHandleW.argtypes = [wt.HANDLE, wt.LPWSTR, wt.DWORD, wt.DWORD]
kernel32.GetFileInformationByHandle.argtypes = [wt.HANDLE, ctypes.c_void_p]
kernel32.CloseHandle.argtypes = [wt.HANDLE]

GENERIC_READ = 0x80000000
SHARE_ALL = 7
OPEN_EXISTING = 3
BACKUP_SEMANTICS = 0x02000000
OPEN_REPARSE_POINT = 0x00200000
INVALID_HANDLE = wt.HANDLE(-1).value
FSCTL_QUERY_USN_JOURNAL = 0x000900F4
FSCTL_QUERY_FILE_LAYOUT = 0x00090277
FSCTL_GET_NTFS_VOLUME_DATA = 0x00090064
FSCTL_ENUM_USN_DATA = 0x000900B3
FSCTL_READ_UNPRIVILEGED_USN_JOURNAL = 0x000903AB
LAYOUT_RESTART, LAYOUT_INCLUDE_NAMES = 0x1, 0x2
NAME_MAIN, NAME_DOS_ONLY = 0x1, 0x2
LAYOUT_FILE = struct.Struct("<IIIIQI")   # version, next offset, flags, attributes, file id, first name offset
LAYOUT_NAME = struct.Struct("<IIQI")     # next offset, flags, parent id, name length (name at +24)
ERROR_HANDLE_EOF = 38
ERROR_NOT_SUPPORTED = 50
ERROR_JOURNAL_ENTRY_DELETED = 1181
GONE_ERRORS = {2, 3, 87, 1168}  # not found, path not found, invalid parameter (no such id), element not found

REASON_CREATE = 0x100
REASON_DELETE = 0x200
REASON_RENAME_OLD = 0x1000
REASON_RENAME_NEW = 0x2000
REASON_HARD_LINK = 0x10000
NAME_REASONS = REASON_CREATE | REASON_DELETE | REASON_RENAME_NEW | REASON_HARD_LINK
ATTR_DIRECTORY = 0x10
FILETIME_UNIX = 11644473600

# USN_RECORD_V2: length, major, minor, file id, parent id, usn, time, reason,
# source info, security id, attributes, name length, name offset
REC = struct.Struct("<IHHQQqqIIIIHH")

RANK_CAP = 50_000    # rows that get a path and a full rank when a search has a limit
STAT_CAP = 20_000     # rows looked up on the disk to put them in order of date or size
VERB = "Sonar.FastSearchHere"
VERB_PLACES = [r"Software\Classes\Directory\shell", r"Software\Classes\Directory\Background\shell",
               r"Software\Classes\Drive\shell"]
ICON = os.path.join(HERE, "sonar.ico")


# --------------------------------------------------------------------------
# Talking to NTFS
# --------------------------------------------------------------------------

def s64(n):
    """File IDs are unsigned 64-bit; SQLite stores signed."""
    return n - (1 << 64) if n >= (1 << 63) else n


def u64(n):
    return n + (1 << 64) if n < 0 else n


def _open(path, access, flags=0):
    h = kernel32.CreateFileW(path, access, SHARE_ALL, None, OPEN_EXISTING, flags, None)
    if h in (None, INVALID_HANDLE):
        raise ctypes.WinError(ctypes.get_last_error())
    return h


def open_root(drive):
    """A handle on the drive's root folder. Needs no administrator rights."""
    return _open(drive + "\\", 0, BACKUP_SEMANTICS)


def open_volume(drive):
    """A handle on the whole volume, for reading the file table. Administrator only."""
    return _open("\\\\.\\" + drive, GENERIC_READ)


def mft_records(hvol):
    """How many records the file table has room for, in use or free: a
    ceiling on what a build reads, for its progress bar. 0 if unknown."""
    out = ctypes.create_string_buffer(128)
    n, err = _ioctl(hvol, FSCTL_GET_NTFS_VOLUME_DATA, None, out)
    if err or n < 64:
        return 0
    per, = struct.unpack_from("<I", out.raw, 48)    # BytesPerFileRecordSegment
    valid, = struct.unpack_from("<q", out.raw, 56)  # MftValidDataLength
    return valid // per if per else 0


def _ioctl(h, code, inbuf, out):
    n = wt.DWORD()
    ib = ctypes.create_string_buffer(inbuf, len(inbuf)) if inbuf else None
    ok = kernel32.DeviceIoControl(h, code, ib, len(inbuf) if inbuf else 0, out, len(out), ctypes.byref(n), None)
    return (n.value, 0) if ok else (0, ctypes.get_last_error())


def query_journal(h):
    """(journal id, first usn still in the journal, next usn)."""
    out = ctypes.create_string_buffer(96)
    n, err = _ioctl(h, FSCTL_QUERY_USN_JOURNAL, None, out)
    if err:
        raise OSError(err, "this drive has no change journal (it may not be NTFS)")
    jid, first, nxt = struct.unpack_from("<Qqq", out.raw)
    return jid, first, nxt


def iter_records(data):
    """USN_RECORD_V2 records in a buffer from the drive (after its 8-byte header).
    Yields (file id, parent id, usn, timestamp, reason, attributes, name)."""
    off, n, unpack = 8, len(data), REC.unpack_from
    while off + 60 <= n:
        rl, major, _mi, frn, parent, usn, ts, reason, _s, _sec, attrs, nl, no = unpack(data, off)
        if rl == 0:
            break
        if major == 2:
            yield frn, parent, usn, ts, reason, attrs, data[off + no:off + no + nl].decode("utf-16-le", "surrogatepass")
        off += rl


def layout_files(hvol):
    """Every file and folder in the volume's file table with all its names
    (FSCTL_QUERY_FILE_LAYOUT). Yields (file id, attributes, [(parent id, name, is_main)]).
    Unlike FSCTL_ENUM_USN_DATA this gives every hard link, not one name per
    file, and it was just as fast here (1.5 million files in 11 s). Old 8.3
    short names are left out."""
    out = ctypes.create_string_buffer(1 << 20)
    flags = LAYOUT_RESTART | LAYOUT_INCLUDE_NAMES
    while True:
        n, err = _ioctl(hvol, FSCTL_QUERY_FILE_LAYOUT, struct.pack("<IIII16x", 0, flags, 0, 0), out)
        flags = LAYOUT_INCLUDE_NAMES
        if err == ERROR_HANDLE_EOF:
            return
        if err:
            raise ctypes.WinError(err)
        yield from parse_layout(ctypes.string_at(out, n))


def usn_files(hvol, high_usn):
    """Every file and folder in the file table, one name each
    (FSCTL_ENUM_USN_DATA), in the shape layout_files gives. Names a file has
    through its other hard links are missing."""
    out = ctypes.create_string_buffer(1 << 20)
    start = 0
    while True:
        n, err = _ioctl(hvol, FSCTL_ENUM_USN_DATA, struct.pack("<Qqq", start, 0, high_usn), out)
        if err == ERROR_HANDLE_EOF:
            return
        if err:
            raise ctypes.WinError(err)
        data = ctypes.string_at(out, n)
        for frn, parent, _usn, _ts, _reason, attrs, name in iter_records(data):
            yield frn, attrs, [(parent, name, True)]
        nxt = struct.unpack_from("<Q", data)[0]
        if n <= 8 or nxt == start:
            return
        start = nxt


def table_files(hvol, high_usn):
    """layout_files, or usn_files when the drive turns the layout request
    down. On 8 Dec 2026 C: answered FSCTL_QUERY_FILE_LAYOUT with error 50
    (not supported) on its first call, while FSCTL_ENUM_USN_DATA on the same
    handle read all 2 million records. Twenty minutes later the layout request
    worked again, so the cause is unknown (a filter driver such as bindflt or
    wcifs is one guess). Without this the whole build fails."""
    files = layout_files(hvol)
    try:
        first = next(files)
    except StopIteration:
        return
    except OSError as e:
        if getattr(e, "winerror", None) != ERROR_NOT_SUPPORTED:
            raise
        yield from usn_files(hvol, high_usn)
        return
    yield first
    yield from files


def parse_layout(data):
    """One QUERY_FILE_LAYOUT_OUTPUT buffer -> (file id, attributes, [(parent, name, is_main)])."""
    unpack_file, unpack_name = LAYOUT_FILE.unpack_from, LAYOUT_NAME.unpack_from
    count, off = struct.unpack_from("<II", data)
    for _ in range(count):
        _ver, nxt, _fl, attrs, frn, first_name = unpack_file(data, off)
        names, no = [], off + first_name if first_name else 0
        while no:
            nn, nflags, parent, nl = unpack_name(data, no)
            if nflags != NAME_DOS_ONLY:
                names.append((parent, data[no + 24:no + 24 + nl].decode("utf-16-le", "surrogatepass"),
                              bool(nflags & NAME_MAIN)))
            no = no + nn if nn else 0
        yield frn, attrs, names
        if not nxt:
            break
        off += nxt


class JournalReader:
    """Reads the change journal from a given point, as a normal user (no names)."""

    def __init__(self, hroot, journal_id, start):
        self.h, self.jid, self.next_usn = hroot, journal_id, start

    def chunks(self):
        out = ctypes.create_string_buffer(1 << 18)
        while True:
            inb = struct.pack("<qIIQQQHH4x", self.next_usn, 0xFFFFFFFF, 0, 0, 0, self.jid, 2, 2)
            n, err = _ioctl(self.h, FSCTL_READ_UNPRIVILEGED_USN_JOURNAL, inb, out)
            if err:
                raise OSError(err, f"could not read the change journal (error {err})")
            data = ctypes.string_at(out, n)
            nxt = struct.unpack_from("<q", data)[0]
            if n <= 8 or nxt == self.next_usn:
                self.next_usn = nxt
                return
            self.next_usn = nxt
            yield data


def file_id(h):
    buf = ctypes.create_string_buffer(52)
    if not kernel32.GetFileInformationByHandle(h, buf):
        raise ctypes.WinError(ctypes.get_last_error())
    hi, lo = struct.unpack_from("<II", buf.raw, 44)
    return (hi << 32) | lo


def id_of_path(path):
    h = _open(path, 0, BACKUP_SEMANTICS)
    try:
        return file_id(h)
    finally:
        kernel32.CloseHandle(h)


def open_id(hroot, frn, access=0):
    """(handle, 0) on the file with this ID, or (None, error code). A link to
    another folder or file is opened itself, never followed: Windows refuses
    to follow one from an ID, with the same error as for a file that is gone."""
    desc = ctypes.create_string_buffer(struct.pack("<IIq8x", 24, 0, s64(frn)), 24)
    h = kernel32.OpenFileById(hroot, desc, access, SHARE_ALL, None, BACKUP_SEMANTICS | OPEN_REPARSE_POINT)
    return (None, ctypes.get_last_error()) if h in (None, INVALID_HANDLE) else (h, 0)


def path_of_id(hroot, frn):
    """Current full path of a file ID, or (None, error code) if it can't be opened."""
    h, err = open_id(hroot, frn)
    if err:
        return None, err
    try:
        size = 1024
        while True:
            buf = ctypes.create_unicode_buffer(size)
            n = kernel32.GetFinalPathNameByHandleW(h, buf, size, 0)
            if n == 0:
                return None, ctypes.get_last_error()
            if n < size:
                p = buf.value
                return (p[4:] if p.startswith("\\\\?\\") else p), 0
            size = n + 1
    finally:
        kernel32.CloseHandle(h)


def filetime_to_unix(ft):
    return ft / 1e7 - FILETIME_UNIX


# --------------------------------------------------------------------------
# The index: one SQLite file per drive
# --------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS e (frn INTEGER PRIMARY KEY, parent INTEGER NOT NULL, name TEXT NOT NULL, dir INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS x (frn INTEGER NOT NULL, parent INTEGER NOT NULL, name TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS x_frn ON x (frn);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v);
"""
# e: every file and folder under its main name. x: the other names of files
# that have more than one (hard links; Windows' own files in WinSxS are also
# linked into System32 and Program Files, and uv links packages from its cache).

FTS_TABLES = [
    "CREATE VIRTUAL TABLE fe USING fts5(name, content='e', content_rowid='frn', tokenize='trigram', detail='none')",
    "CREATE VIRTUAL TABLE fx USING fts5(name, content='x', content_rowid='rowid', tokenize='trigram', detail='none')",
]
FTS_TRIGGERS = [
    "CREATE TRIGGER e_ai AFTER INSERT ON e BEGIN INSERT INTO fe(rowid, name) VALUES (new.frn, new.name); END",
    "CREATE TRIGGER e_ad AFTER DELETE ON e BEGIN INSERT INTO fe(fe, rowid, name) VALUES ('delete', old.frn, old.name); END",
    "CREATE TRIGGER e_au AFTER UPDATE ON e BEGIN INSERT INTO fe(fe, rowid, name) VALUES ('delete', old.frn, old.name); "
    "INSERT INTO fe(rowid, name) VALUES (new.frn, new.name); END",
    "CREATE TRIGGER x_ai AFTER INSERT ON x BEGIN INSERT INTO fx(rowid, name) VALUES (new.rowid, new.name); END",
    "CREATE TRIGGER x_ad AFTER DELETE ON x BEGIN INSERT INTO fx(fx, rowid, name) VALUES ('delete', old.rowid, old.name); END",
    "CREATE TRIGGER x_au AFTER UPDATE ON x BEGIN INSERT INTO fx(fx, rowid, name) VALUES ('delete', old.rowid, old.name); "
    "INSERT INTO fx(rowid, name) VALUES (new.rowid, new.name); END",
]
# fe and fx: a full-text index of every 3-letter piece of every name (SQLite's
# trigram index), so a search reads a few index pages instead of all 1.5
# million names. They hold no names of their own, only pointers into e and x,
# and the triggers keep them in step with every insert and delete. Never
# VACUUM this file: x has no key column of its own, and VACUUM may renumber
# its rows, which would leave fx pointing at the wrong names.


def has_fts(con):
    return con.execute("SELECT 1 FROM sqlite_master WHERE name='fe'").fetchone() is not None


def add_fts(con):
    """Create the full-text index from what e and x hold now. Call inside a
    transaction, so the tables and their triggers appear together or not at all."""
    for sql in FTS_TABLES:
        con.execute(sql)
    con.execute("INSERT INTO fe(fe) VALUES('rebuild')")
    con.execute("INSERT INTO fx(fx) VALUES('rebuild')")
    for sql in FTS_TRIGGERS:
        con.execute(sql)


def ensure_fts(con):
    """Adds the full-text index to an index file made before it existed (about
    10 s, once). True if it was added now, False if it was already there, None
    if this SQLite cannot make one (searches then scan every name, as before)."""
    if has_fts(con):
        return False
    con.execute("BEGIN IMMEDIATE")
    try:
        if has_fts(con):  # another process added it while we waited
            con.execute("ROLLBACK")
            return False
        add_fts(con)
        con.execute("COMMIT")
        return True
    except sqlite3.OperationalError:
        con.execute("ROLLBACK")
        return None
    except BaseException:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise


def norm_folder(folder):
    """A folder from the command line or from Explorer, made absolute.
    Explorer passes a drive's root as "C:\\", and Windows' argument rules read
    the backslash there as escaping the quote, so it arrives as C:" . Stray
    quotes are dropped, and a bare C: means the root of C:, not the current
    folder on that drive (which is what os.path.abspath would give)."""
    f = folder.strip().strip('"').strip()
    if len(f) == 2 and f[1] == ":":
        f += "\\"
    return os.path.abspath(f)


def norm_drive(d):
    d = (d or "C:").strip().rstrip("\\/")
    if len(d) != 2 or d[1] != ":" or not d[0].isalpha():
        raise ValueError(f"not a drive: {d!r}")
    return d[0].upper() + ":"


def db_path(drive):
    return os.path.join(rs.DATA_DIR, f"files-{drive[0]}.db")


def open_index(drive, path=None):
    path = path or db_path(drive)
    if not os.path.exists(path):
        return None
    con = sqlite3.connect(path, timeout=30, isolation_level=None)
    con.execute("PRAGMA busy_timeout=30000")
    con.executescript(SCHEMA)  # adds anything an older index file lacks
    return con


def read_meta(con):
    return dict(con.execute("SELECT k, v FROM meta"))


def split_names(frn, names):
    """(main (parent, name) or None, [other (parent, name)]) for one file."""
    names = [(p, n, m) for p, n, m in names if p != frn]  # the root folder is its own parent
    if not names:
        return None, []
    i = next((k for k, x in enumerate(names) if x[2]), 0)
    return (names[i][0], names[i][1]), [(p, n) for k, (p, n, _m) in enumerate(names) if k != i]


def build_index_file(path, drive, files, journal_id, next_usn, root, progress=None):
    """files: iterable of (frn, attributes, [(parent, name, is_main)]).
    progress(step, done) hears ("reading", files so far) every 10,000 files,
    then ("indexing", files) when the full-text index is being made."""
    if os.path.exists(path):
        os.remove(path)
    con = sqlite3.connect(path, isolation_level=None)
    con.executescript("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;" + SCHEMA)
    con.execute("BEGIN")
    rows, extra, count, links = [], [], 0, 0
    for frn, attrs, names in files:
        main, others = split_names(frn, names)
        if main is None:
            continue
        sf = s64(frn)
        rows.append((sf, s64(main[0]), main[1], 1 if attrs & ATTR_DIRECTORY else 0))
        if progress and len(rows) % 10000 == 0:
            progress("reading", count + len(rows))
        extra.extend((sf, s64(p), n) for p, n in others)
        if len(rows) >= 50000:
            con.executemany("INSERT OR REPLACE INTO e VALUES (?,?,?,?)", rows)
            count += len(rows)
            rows.clear()
        if len(extra) >= 50000:
            con.executemany("INSERT INTO x VALUES (?,?,?)", extra)
            links += len(extra)
            extra.clear()
    con.executemany("INSERT OR REPLACE INTO e VALUES (?,?,?,?)", rows)
    con.executemany("INSERT INTO x VALUES (?,?,?)", extra)
    count, links = count + len(rows), links + len(extra)
    now = time.time()
    con.executemany("INSERT OR REPLACE INTO meta VALUES (?,?)", [
        ("drive", drive), ("journal", str(journal_id)), ("next_usn", next_usn), ("root", s64(root)),
        ("built", now), ("updated", now), ("count", count), ("links", links)])
    if progress:
        progress("indexing", count)
    con.execute("SAVEPOINT fts")
    try:
        add_fts(con)  # after the bulk load, so the triggers don't slow it down
        con.execute("RELEASE fts")
    except sqlite3.OperationalError:  # no trigram support: the index still works, by scanning
        con.execute("ROLLBACK TO fts")
        con.execute("RELEASE fts")
    con.execute("COMMIT")
    con.close()
    return count, links


kernel32.FindFirstFileNameW.restype = wt.HANDLE
kernel32.FindFirstFileNameW.argtypes = [wt.LPCWSTR, wt.DWORD, ctypes.POINTER(wt.DWORD), wt.LPWSTR]
kernel32.FindNextFileNameW.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD), wt.LPWSTR]
kernel32.FindClose.argtypes = [wt.HANDLE]


def all_names(path):
    """Every full path of a file (more than one for hard links)."""
    drive = path[:2]
    buf = ctypes.create_unicode_buffer(32768)
    n = wt.DWORD(32768)
    h = kernel32.FindFirstFileNameW(path, 0, ctypes.byref(n), buf)
    if h in (None, INVALID_HANDLE):
        return [path]
    out = [drive + buf.value]
    try:
        while True:
            n.value = 32768
            if not kernel32.FindNextFileNameW(h, ctypes.byref(n), buf):
                break
            out.append(drive + buf.value)
    finally:
        kernel32.FindClose(h)
    return out


class LiveFiles:
    """What apply_journal needs from the real drive."""

    def __init__(self, hroot):
        self.hroot = hroot
        self.dir_ids = {}

    def path(self, frn):
        return path_of_id(self.hroot, frn)

    def names(self, path, is_dir):
        return [path] if is_dir else all_names(path)

    def parent_id(self, path):
        folder = path.rsplit("\\", 1)[0]
        if len(folder) == 2:
            folder += "\\"
        key = folder.lower()
        if key not in self.dir_ids:
            try:
                self.dir_ids[key] = id_of_path(folder)
            except OSError:
                self.dir_ids[key] = None
        return self.dir_ids[key]


def _add_missing_folders(con, named, live, root):
    """Puts in any folder above a changed file that the index has never seen,
    so the file's path can be rebuilt. Only needed after a gap: a folder made
    while the index was not following the journal has no record of its own,
    only its newer contents do. Returns how many folders were added."""
    added, have = 0, set()
    for folder_id, path in named:
        folder = path.rstrip("\\").rsplit("\\", 1)[0]
        for _ in range(256):  # a folder chain is never deeper than this; stops a loop on a bad link
            if folder_id is None or folder_id == root or folder_id in have:
                break
            if con.execute("SELECT 1 FROM e WHERE frn=?", (s64(folder_id),)).fetchone():
                have.add(folder_id)
                break
            parent_id, name = live.parent_id(folder), folder.rsplit("\\", 1)[-1]
            if parent_id is None or not name or name.endswith(":"):
                break
            con.execute("INSERT INTO e VALUES (?,?,?,1)", (s64(folder_id), s64(parent_id), name))
            have.add(folder_id)
            added += 1
            folder_id, folder = parent_id, folder.rsplit("\\", 1)[0]
    return added


def apply_journal(con, records, live):
    """Apply change-journal records to the index. records: iterable of
    (frn, parent, usn, ts, reason, attrs, name). Names and parent folders are
    taken from the file as it is now (live.path, live.names, live.parent_id),
    never from the record, which may describe an old name. Returns counts."""
    touched, deleted = {}, set()
    for frn, _parent, _usn, _ts, reason, attrs, _name in records:
        if not reason & NAME_REASONS:
            continue
        if reason & REASON_DELETE:
            deleted.add(frn)  # a file ID is never reused: NTFS bumps its sequence number
        else:
            touched[frn] = attrs
    rows, extra, unresolved, places = [], [], 0, []
    for frn, attrs in touched.items():
        if frn in deleted:
            continue
        path, err = live.path(frn)
        if not path:
            if err in GONE_ERRORS:
                deleted.add(frn)
            else:
                unresolved += 1
            continue
        is_dir = bool(attrs & ATTR_DIRECTORY)
        named = []
        for p in live.names(path, is_dir):
            parent, name = live.parent_id(p), p.rstrip("\\").rsplit("\\", 1)[-1]
            if parent is not None and name and not name.endswith(":"):
                named.append((parent, name))
                places.append((parent, p))
        if not named:
            unresolved += 1
            continue
        sf = s64(frn)
        rows.append((sf, s64(named[0][0]), named[0][1], 1 if is_dir else 0))
        extra.extend((sf, s64(p), n) for p, n in named[1:])
    # Delete, then insert: INSERT OR REPLACE would not fire the delete trigger,
    # and the full-text index would keep the old name.
    con.executemany("DELETE FROM x WHERE frn=?", [(r[0],) for r in rows])
    con.executemany("DELETE FROM e WHERE frn=?", [(r[0],) for r in rows])
    con.executemany("INSERT INTO e VALUES (?,?,?,?)", rows)
    con.executemany("INSERT INTO x VALUES (?,?,?)", extra)
    gone = [(s64(f),) for f in deleted]
    removed = max(con.executemany("DELETE FROM e WHERE frn=?", gone).rowcount, 0)  # not counting trigger rows
    con.executemany("DELETE FROM x WHERE frn=?", gone)
    root = con.execute("SELECT v FROM meta WHERE k='root'").fetchone()
    folders = _add_missing_folders(con, places, live, u64(int(root[0])) if root else None)
    return {"updated": len(rows) + folders, "removed": removed, "unresolved": unresolved}


def index_gap(meta):
    """{'from': t, 'to': t} when the index may be missing changes made between
    those times (unix seconds), else None. A repair or a build clears it."""
    if meta.get("gap_from") is None:
        return None
    return {"from": float(meta["gap_from"]), "to": float(meta.get("gap_to") or meta["gap_from"])}


def update(con, drive):
    """Bring the index up to date from the change journal. Returns a stats
    dict; stats['gap'] is index_gap() of the index afterwards.

    The journal is a ring of fixed size. When it has moved on past the last
    update (a busy hour, or a PC asleep while the catch-up task should have
    run), or was deleted and made again, the changes in between are gone. The
    index then carries on from the oldest change the journal still holds, so
    everything from there on is found, and it notes the gap until a repair
    (see filerepair) or a build fills it."""
    t0 = time.time()
    hroot = open_root(drive)
    try:
        for attempt in range(3):
            con.execute("BEGIN IMMEDIATE")
            try:
                meta = read_meta(con)
                jid, first, _nxt = query_journal(hroot)
                start, gap_found = int(meta["next_usn"]), False
                if str(jid) != str(meta["journal"]) or start < first:
                    start, gap_found = first, True
                reader = JournalReader(hroot, jid, start)
                oldest = []  # time of the first change read: after a gap, where the index picks up again

                def records():
                    for chunk in reader.chunks():
                        for r in iter_records(chunk):
                            if not oldest:
                                oldest.append(filetime_to_unix(r[3]))
                            yield r
                try:
                    stats = apply_journal(con, records(), LiveFiles(hroot))
                except OSError as e:
                    if e.errno != ERROR_JOURNAL_ENTRY_DELETED or attempt == 2:
                        raise
                    con.execute("ROLLBACK")  # the journal moved on while it was being read: start again
                    continue
                now = time.time()
                rows = [("next_usn", reader.next_usn), ("updated", now), ("journal", str(jid))]
                if gap_found:
                    old = index_gap(meta)
                    since = old["from"] if old else float(meta["updated"])
                    until = oldest[0] if oldest and since <= oldest[0] <= now else now
                    rows += [("gap_from", since), ("gap_to", until)]
                con.executemany("INSERT OR REPLACE INTO meta VALUES (?,?)", rows)
                con.execute("COMMIT")
                break
            except BaseException:
                if con.in_transaction:
                    con.execute("ROLLBACK")
                raise
    finally:
        kernel32.CloseHandle(hroot)
    stats["gap"] = index_gap(read_meta(con))
    stats["seconds"] = time.time() - t0
    return stats


def try_update(con, drive):
    """update(), where a change journal that cannot be read is a note in the
    stats (stats['error']), and the index is searched as it is."""
    try:
        return update(con, drive)
    except OSError as e:
        return {"gap": index_gap(read_meta(con)), "error": e.strerror or str(e)}


def gap_text(gap, fix="`filesearch catch-up` fills the gap."):
    """What a gap in the index means, and the fix, in one line."""
    a, b = (_dt.datetime.fromtimestamp(gap[k]) for k in ("from", "to"))
    until = f"{b:%H:%M}" if b.date() == a.date() else when_text(gap["to"])
    return f"Changes made between {when_text(gap['from'])} and {until} may be missing. {fix}"


# --------------------------------------------------------------------------
# Searching
# --------------------------------------------------------------------------

class Paths:
    """Rebuilds full paths from parent links, remembering every folder it has seen."""

    def __init__(self, con, drive, root):
        self.con, self.root = con, root
        self.cache = {root: drive}
        self.under_cache = {}
        self.rows = {}

    def load(self, frns):
        """Read these folders and all they are inside, hundreds per query:
        several times faster than one by one for a search with many matches."""
        want = {f for f in frns if f not in self.rows and f != self.root}
        while want:
            now = list(want)
            for i in range(0, len(now), 500):
                part = now[i:i + 500]
                marks = ",".join("?" * len(part))
                self.rows.update({f: None for f in part})   # one the index does not have stays None
                self.rows.update((f, (parent, name)) for f, parent, name in self.con.execute(
                    f"SELECT frn, parent, name FROM e WHERE frn IN ({marks})", part))
            want = {self.rows[f][0] for f in now if self.rows[f]} - self.rows.keys() - {self.root}

    def _row(self, frn):
        if frn not in self.rows:
            self.rows[frn] = self.con.execute("SELECT parent, name FROM e WHERE frn=?", (frn,)).fetchone()
        return self.rows[frn]

    def folder(self, frn):
        chain, f = [], frn
        while f not in self.cache:
            row = self._row(f)
            if row is None or len(chain) > 256:
                for g, _ in chain:
                    self.cache[g] = None
                self.cache[f] = None
                return None
            chain.append((f, row[1]))
            f = row[0]
        base = self.cache[f]
        for g, name in reversed(chain):
            base = None if base is None else base + "\\" + name
            self.cache[g] = base
        return base

    def under(self, frn, target):
        """Is folder frn the target folder or inside it?"""
        chain, f, found = [], frn, None
        while found is None:
            if f == target:
                found = True
            elif f in self.under_cache:
                found = self.under_cache[f]
            elif f == self.root:
                found = False
            else:
                row = self._row(f)
                if row is None or len(chain) > 256:
                    found = False
                else:
                    chain.append(f)
                    f = row[0]
        for g in chain:
            self.under_cache[g] = found
        return found


def plain_run(term):
    """The longest stretch of a term with no wildcards in it."""
    return max(term.replace("?", "*").split("*"), key=len)


def trigram_query(run):
    """A full-text query for names holding every 3-letter piece of run. It can
    find a few names that hold the pieces in another order; the exact check in
    Python throws those out."""
    pieces = sorted({run[i:i + 3] for i in range(len(run) - 2)})
    return " AND ".join('"' + p.replace('"', '""') + '"' for p in pieces)


def fts_query(term):
    """The full-text query for a compiled term, or None when it has no 3
    plain letters in a row to look up."""
    groups = [[p for p in group if len(p) >= 3] for group in term.pieces]
    if not all(groups):
        return None
    return " OR ".join("(" + " AND ".join(trigram_query(p) for p in group) + ")" for group in groups)


def _fts_rows(con, q):
    for frn, parent, name, is_dir in con.execute(
            "SELECT e.frn, e.parent, e.name, e.dir FROM fe JOIN e ON e.frn = fe.rowid WHERE fe MATCH ?", (q,)):
        yield ("e", frn), frn, parent, name, is_dir
    for rid, frn, parent, name in con.execute(
            "SELECT x.rowid, x.frn, x.parent, x.name FROM fx JOIN x ON x.rowid = fx.rowid WHERE fx MATCH ?", (q,)):
        yield ("x", rid), frn, parent, name, 0


def _fts_candidates(con, terms, all_terms):
    """Rows matching the compiled terms, found through the full-text index and
    then checked exactly. None when a term is too short for it (under 3
    letters without wildcards) and every name has to be scanned instead."""
    queries = [(t, fts_query(t)) for t in terms]
    usable = [(t, q) for t, q in queries if q]
    if not usable or (not all_terms and len(usable) < len(terms)):
        return None
    if all_terms:
        _, lead = max(usable, key=lambda tq: max(len(p) for p in tq[0].pieces[0]))
        return ((frn, parent, name, d) for _k, frn, parent, name, d in _fts_rows(con, lead)
                if all(t.has(name) for t in terms))
    return _fts_union(con, usable)


def _fts_union(con, queries):
    seen = set()
    for t, q in queries:
        for key, frn, parent, name, d in _fts_rows(con, q):
            if key not in seen and t.has(name):
                seen.add(key)
                yield frn, parent, name, d


def _scan_rows(con, terms, all_terms):
    """Every name read and tested: for terms too short for the full-text index."""
    conds, params = [], []
    for i, t in enumerate(terms):
        if t.low.isascii() and not t.wild and not t.rx and t.folder is None:
            conds.append("name LIKE ? ESCAPE '\\'")
            params.append("%" + t.name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
        else:
            # Tested in Python: SQLite's LIKE ignores case for English letters
            # only, and knows nothing of phrases (slower, still a second or two).
            conds.append("fs_has(name, ?)")
            params.append(i)
    con.create_function("fs_has", 2, lambda n, i: 1 if terms[i].has(n) else 0, deterministic=True)
    where = (" AND " if all_terms else " OR ").join(conds)
    sql = (f"SELECT frn, parent, name, dir FROM e WHERE {where} "
           f"UNION ALL SELECT frn, parent, name, 0 FROM x WHERE {where}")
    return con.execute(sql, params + params)


# --- what is worth showing first ---

KINDS = {   # what --kind and the window's menu offer, by extension (folders aside)
    "folders": frozenset(),
    "programs": frozenset("exe lnk msi msix appx bat cmd com ps1 url appref-ms".split()),
    "documents": frozenset("pdf doc docx docm rtf odt txt md tex xls xlsx xlsm xlsb csv ods ppt pptx pps ppsx odp "
                           "epub one".split()),
    "pictures": frozenset("jpg jpeg jfif png gif bmp webp svg ico tif tiff heic heif avif raw cr2 cr3 nef arw dng "
                          "psd ai".split()),
    "video": frozenset("mp4 mkv mov avi wmv webm m4v mpg mpeg flv m2ts 3gp".split()),   # not ts: nearly always TypeScript
    "audio": frozenset("mp3 wav flac m4a aac ogg opus wma aiff mid".split()),
}
SORTS = ("best", "name", "path", "date", "size")

# Copies, caches and Windows' own stores: found, but listed after everything else.
CLUTTER = re.compile(
    r"\\(?:winsxs|servicing|softwaredistribution|\$recycle\.bin|\$windows\.~\w+|windows\.old|installer"
    r"|system volume information|containers\\layers|node_modules|site-packages|__pycache__|\.git|temp|\.?tmp"
    r"|[\w .]*cache(?:s|2|d\w+)?)\\", re.IGNORECASE)
START_PLACES = re.compile(r"\\(?:start menu|desktop)\\", re.IGNORECASE)
IN_THE_BACK = re.compile(
    r"^.:\\(?:windows|programdata|program files(?: \(x86\))?|users\\(?:default|public|all users))\\"
    r"|\\(?:appdata|\.[^\\]+)\\", re.IGNORECASE)
PROGRAM_HOMES = re.compile(r"^.:\\program files(?: \(x86\))?\\(?!windowsapps\\)|\\appdata\\local\\programs\\",
                           re.IGNORECASE)
HOME = os.path.expanduser("~").lower() + "\\"


def place_rank(folder):
    """(for a file, for a program): how far down things in this folder belong.
    Your own files and the places programs live come first, the insides of
    programs and Windows after them, and clutter past everything else. A
    shorter path wins a near tie."""
    f = folder + "\\"
    deep = min(folder.count("\\"), 12) / 2
    if CLUTTER.search(f):
        return 100 + deep, 100 + deep
    if START_PLACES.search(f):
        return (deep + 15 if "\\start menu\\" in f.lower() else deep - 3), 0
    if PROGRAM_HOMES.search(f):
        return deep + 30, deep - 3
    if IN_THE_BACK.search(f):
        return deep + 30, deep + 4
    if f.lower().startswith(HOME):
        deep -= 3
    return deep, deep


def extension(name):
    return name.rpartition(".")[2].lower() if "." in name else ""


def is_program(name):
    return name[-4:].lower() in (".exe", ".lnk")


# What people look for, in this order, before any other kind of file.
KIND_COST = {ext: cost for cost, exts in (
    (4, KINDS["audio"]), (3.5, KINDS["video"]), (3, KINDS["documents"]),
    (2, "exe lnk msi msix appx url appref-ms".split()), (1, ["pdf"]), (0, KINDS["pictures"])) for ext in exts}
FOLDER_COST, OTHER_COST = 2.5, 40


def kind_rank(name, is_dir, fit, typed_ext=""):
    """How far down this kind of thing belongs. typed_ext: the extension
    given in the search itself, which makes that kind the one wanted."""
    if is_dir:
        return FOLDER_COST - (8 if fit == wd.WHOLE else 0)
    ext = extension(name)
    return 0 if typed_ext and ext == typed_ext else KIND_COST.get(ext, OTHER_COST)


class Cancelled(Exception):
    """The search was told to stop: a newer one is waiting."""


_pool = None


def _look(path):
    try:
        st = os.lstat("\\\\?\\" + path)     # this form also takes paths over 260 letters
    except OSError as e:
        return None if getattr(e, "winerror", None) in (2, 3) else (None, None)
    except ValueError:
        return None, None
    return (None if stat.S_ISDIR(st.st_mode) else st.st_size), st.st_mtime


def look(paths):
    """What is on the disk now, for each path: (size, time changed), None when
    it is gone, or (None, None) when Windows won't say. A folder's size is
    None. Eight at a time: about 20 µs each, a tenth of one by one."""
    global _pool
    if len(paths) < 16:
        return [_look(p) for p in paths]
    if _pool is None:
        from concurrent.futures import ThreadPoolExecutor
        _pool = ThreadPoolExecutor(8)
    pieces = [paths[i:i + 50] for i in range(0, len(paths), 50)]
    return [x for piece in _pool.map(lambda ps: [_look(p) for p in ps], pieces) for x in piece]


def take_page(r, n, check):
    """Move the next n rows (None: all) from r["rest"] to r["results"]. With
    check, each is looked up on the disk first, and one that is gone is left
    out and off the count. Returns the rows added."""
    rows, rest = [], r["rest"]
    pos = 0
    while pos < len(rest) and (n is None or len(rows) < n):
        part = rest[pos:pos + (n - len(rows))] if n is not None else rest[pos:]
        pos += len(part)
        if check:
            new = [p for p, _ in part if p not in r["info"]]
            r["info"].update(zip(new, look(new)))
            kept = [row for row in part if r["info"][row[0]] is not None]
            r["gone"] += len(part) - len(kept)
            r["total"] -= len(part) - len(kept)
            part = kept
        rows += part
    r["rest"] = rest[pos:]
    r["results"] += rows
    return rows


def search(con, drive, terms, in_folder=None, all_terms=False, limit=500, fts=None, exclude=(), exts=(), kind=None,
           sort="best", check=False, cancel=None):
    """Finds names holding any of the terms (all_terms: every one). Returns a
    dict: results [(path, is_dir)], best match first unless sort says
    otherwise, info {path: (size, time changed)} for those looked up, rest
    (the rows after limit, for take_page), total, sorted (False when only the
    best STAT_CAP were put in order of date or size), orphans, gone, seconds,
    and method ('index' when the full-text index answered, 'scan' when every
    name was read). exclude: words that must not be in the name or its
    folder. exts, kind: keep these files only. check: leave out what is no
    longer on the disk. fts=False forces the scan. cancel() is asked now and
    then, and True stops the search with Cancelled."""
    t0 = time.time()
    limit = max(limit or 0, 0) or None  # 0 (or less) means no limit
    root = int(read_meta(con)["root"])
    ready = [wd.compiled(t) for t in terms]
    without = [wd.compiled(t) for t in exclude]
    rows = _fts_candidates(con, ready, all_terms) if fts is not False and has_fts(con) else None
    method = "index" if rows is not None else "scan"
    if rows is None:
        rows = _scan_rows(con, ready, all_terms)
    paths = Paths(con, drive, root)
    target, inside = None, ""
    if in_folder:
        folder = norm_folder(in_folder)
        if len(folder.rstrip("\\")) > 2:
            target, inside = s64(id_of_path(folder)), folder.rstrip("\\")
    exts, of_kind = frozenset(exts), KINDS[kind] if kind else None
    typed_ext = extension(terms[0]) if len(terms) == 1 else ""
    by_path = any(t.folder is not None for t in ready)
    # Every row gets a rank from its name alone. When there are far more than
    # anyone will look at, only the best of them go on to get a path.
    may_cut = limit is not None and not by_path and not without
    kept, total, worst = [], 0, float("inf")
    for _frn, parent, name, is_dir in rows:
        if of_kind is not None and (not is_dir if kind == "folders" else is_dir or extension(name) not in of_kind):
            continue
        if exts and (is_dir or extension(name) not in exts):
            continue
        if target is not None and not paths.under(parent, target):
            continue
        total += 1
        rank, fit = wd.name_rank(name, ready)
        rank += kind_rank(name, is_dir, fit, typed_ext)
        if rank <= worst:
            kept.append((rank, len(name), parent, name, is_dir, fit))
        if not total % 2048:
            if cancel and cancel():
                raise Cancelled
            if may_cut and len(kept) >= 2 * RANK_CAP:
                kept.sort()
                del kept[RANK_CAP:]
                worst = kept[-1][0]   # nothing ranked further down can still get in
    if may_cut and len(kept) > RANK_CAP:
        kept.sort()
        del kept[RANK_CAP:]
    if cancel and cancel():
        raise Cancelled
    found, orphans, places, seen = [], 0, {}, set()
    paths.load({row[2] for row in kept})
    for i, (rank, length, parent, name, is_dir, fit) in enumerate(kept):
        if cancel and not i % 2048 and cancel():
            raise Cancelled
        base = paths.folder(parent)
        if base is None:
            orphans += 1
            total -= 1
            continue
        if by_path:
            fits = (t.has(name) and t.in_folder(base) for t in ready)
            if not (all(fits) if all_terms else any(fits)):
                total -= 1
                continue
        path = base + "\\" + name
        if without and any(t.low in path[len(inside):].casefold() or t.has(name) for t in without):
            total -= 1
            continue
        if path in seen:   # listed under an old ID and a new one
            total -= 1
            continue
        seen.add(path)
        if parent not in places:
            places[parent] = place_rank(base) + (bool(START_PLACES.search(base + "\\")),)
        for_file, for_program, for_links = places[parent]
        program = not is_dir and is_program(name)
        if program and not for_links and name[-4:].lower() == ".lnk":   # a shortcut in Recent or Links is just a file
            rank, program = rank + 20, False
        elif is_dir and fit != wd.WHOLE and CLUTTER.search("\\" + name + "\\"):
            rank += 100
        found.append(((rank + (for_program if program else for_file), length, path.lower()), path, bool(is_dir)))
    del kept
    r = {"results": [], "info": {}, "total": total, "sorted": True, "orphans": orphans, "gone": 0, "method": method}
    if sort == "name":
        found.sort(key=lambda f: (wd.natural(f[1].rpartition("\\")[2]), wd.natural(f[1])))
    elif sort == "path":
        found.sort(key=lambda f: wd.natural(f[1]))
    else:
        found.sort()
    r["rest"] = [(path, is_dir) for _, path, is_dir in found]
    if sort in ("date", "size"):
        best = [p for p, _ in r["rest"][:STAT_CAP]]
        for i in range(0, len(best), 2000):
            if cancel and cancel():
                raise Cancelled
            r["info"].update(zip(best[i:i + 2000], look(best[i:i + 2000])))
        r["sorted"] = total <= STAT_CAP
        col = 1 if sort == "date" else 0

        def newest(row):
            v = (r["info"].get(row[0]) or (None, None))[col]
            return -1 if v is None else v

        r["rest"] = sorted(r["rest"][:STAT_CAP], key=newest, reverse=True) + r["rest"][STAT_CAP:]
    take_page(r, limit, check or sort in ("date", "size"))
    r["seconds"] = time.time() - t0
    return r


def find(con, drive, q, guess=True, **kw):
    """search() for a words.Query. When nothing at all holds what was typed
    (and guess is on), the closest there is, with r["closest"] saying what was looked for
    instead: the same words in any order, one wrong letter, any one of the
    words, then the start of the word (at least 4 letters and 60% of
    it: fewer are in some name by chance). When the names are there but not as
    the kind or type asked for, there is no guess, and r["elsewhere"] is True."""
    r = search(con, drive, q.terms, all_terms=q.every, exclude=q.without, exts=q.exts, **kw)
    if r["results"] or not guess or any(getattr(t, "exact", False) or wd.compiled(t).wild or wd.compiled(t).folder is not None
                           for t in q.terms):
        return r
    if kw.get("kind") or q.exts:
        wider = dict(kw, kind=None, limit=1)
        if search(con, drive, q.terms, all_terms=q.every, exclude=q.without, **wider)["results"]:
            r["elsewhere"] = True
            return r
    parts = [w for t in q.terms for w in t.split()]
    tries = []
    if len(parts) > 1:
        tries = [(parts, True), (parts, False)]
    elif parts:
        word = parts[0]
        if len(word) >= 6:
            tries.append(([wd.Near(word)], True))
        tries += [([word[:n]], True) for n in range(len(word) - 1, max(4, math.ceil(len(word) * 0.6)) - 1, -1)]
    for terms, every in tries:
        close = search(con, drive, terms, all_terms=every, exclude=q.without, exts=q.exts, **kw)
        if close["results"]:
            close["closest"] = terms
            close["seconds"] += r["seconds"]
            return close
    return r


# --------------------------------------------------------------------------
# Building (administrator helper) and keeping current
# --------------------------------------------------------------------------

def helper_build(workdir):
    import cleanroom as cr
    cfg = cr.read_json(os.path.join(workdir, "config.json"))
    drive = cfg["drive"]
    t0 = time.time()
    try:
        hvol = open_volume(drive)
        try:
            # The last index's count says how many files to expect. A first
            # build has none, so it takes the file table's size: an overcount
            # (it holds free records too), shown as rough.
            total, rough = int(cfg.get("expect") or 0), False
            if not total:
                total, rough = mft_records(hvol), True

            def progress(step, done):
                try:
                    cr.write_json(os.path.join(workdir, "progress.json"),
                                  {"step": step, "done": done, "total": total, "rough": rough})
                except OSError:  # the window reading it at that moment: the next one gets through
                    pass

            progress("reading", 0)
            jid, _first, nxt = query_journal(hvol)
            root = id_of_path(drive + "\\")
            count, links = build_index_file(os.path.join(workdir, "index.db"), drive, table_files(hvol, nxt),
                                            jid, nxt, root, progress)
        finally:
            kernel32.CloseHandle(hvol)
        cr.write_json(os.path.join(workdir, "result.json"),
                      {"ok": True, "count": count, "links": links, "seconds": round(time.time() - t0, 1),
                       "peak_mb": cr.peak_memory_mb()})
    except Exception:
        cr.write_json(os.path.join(workdir, "result.json"), {"ok": False, "error": traceback.format_exc()})


kernel32.GetVolumeInformationW.argtypes = [wt.LPCWSTR, wt.LPWSTR, wt.DWORD, ctypes.c_void_p, ctypes.c_void_p,
                                           ctypes.c_void_p, wt.LPWSTR, wt.DWORD]


def drive_problem(drive):
    """Why a drive can't have an index, or None. Checked before any prompt,
    so nobody approves administrator rights for a build that can't work."""
    if not os.path.exists(drive + "\\"):
        return f"there is no drive {drive}"
    name = ctypes.create_unicode_buffer(64)
    if kernel32.GetVolumeInformationW(drive + "\\", None, 0, None, None, None, name, 64) and name.value != "NTFS":
        return f"{drive} uses {name.value}, and filesearch needs NTFS"
    return None


kernel32.GetWindowsDirectoryW.argtypes = [wt.LPWSTR, wt.UINT]
kernel32.GetDriveTypeW.argtypes = [wt.LPCWSTR]
DRIVE_FIXED = 3


def system_drive():
    """The drive Windows is on, as 'C:': %SystemDrive%, or where Windows'
    own folder is when that is not set."""
    d = os.environ.get("SystemDrive", "").strip()
    if len(d) >= 2 and d[1] == ":" and d[0].isalpha():
        return d[0].upper() + ":"
    buf = ctypes.create_unicode_buffer(260)
    kernel32.GetWindowsDirectoryW(buf, 260)
    return (buf.value[:2] or "C:").upper()


def local_drives():
    """The PC's own fixed drives, in letter order, each a dict of drive,
    label, fs (file system, "" if unknown), problem (why filesearch can't
    search it, or None) and indexed (whether it has an index yet)."""
    out = []
    mask = kernel32.GetLogicalDrives()
    for i in range(26):
        if not mask & (1 << i):
            continue
        drive = chr(65 + i) + ":"
        if kernel32.GetDriveTypeW(drive + "\\") != DRIVE_FIXED:
            continue
        label, name, err = ctypes.create_unicode_buffer(261), ctypes.create_unicode_buffer(64), 0
        if not kernel32.GetVolumeInformationW(drive + "\\", label, 261, None, None, None, name, 64):
            label.value, name.value, err = "", "", ctypes.get_last_error()
        out.append({"drive": drive, "label": label.value, "fs": name.value,
                    "problem": volume_problem(drive, name.value, err), "indexed": os.path.exists(db_path(drive))})
    return out


FVE_E_LOCKED_VOLUME = 0x80310000


def volume_problem(drive, fs_name, err):
    """Why filesearch can't search a drive, in a sentence, or None."""
    if fs_name == "NTFS":
        return None
    if fs_name:
        return f"{drive} uses {fs_name}, and filesearch needs NTFS"
    if err & 0xFFFFFFFF == FVE_E_LOCKED_VOLUME:
        return f"{drive} is locked with BitLocker. Unlock it to search it."
    return f"{drive} can't be read right now."


def failure_text(error, drive):
    """One sentence for the window from a build helper's traceback."""
    lines = (error or "").strip().splitlines()
    last = lines[-1].strip() if lines else "unknown error"
    m = re.match(r"(?:OSError|PermissionError|FileNotFoundError): \[WinError \d+\] (.*)", last)
    if m:
        return f"Windows couldn't read the file table of {drive} ({m.group(1).rstrip('.')})."
    return f"The build stopped: {last}"


def index_count(drive):
    """How many files the current index holds, or 0 when there is none."""
    path = db_path(drive)
    if not os.path.exists(path):
        return 0
    try:
        con = sqlite3.connect(path, timeout=5)
        try:
            row = con.execute("SELECT v FROM meta WHERE k = 'count'").fetchone()
        finally:
            con.close()
        return int(row[0]) if row else 0
    except (sqlite3.Error, ValueError):
        return 0


def cmd_build(drive, progress=None):
    """progress(step, done=0, total=0, rough=False) hears how the build goes,
    for the window's progress bar: approve (the Windows prompt is up), reading
    (done of total files), indexing, catching_up, then done (done files). A
    build that fails reports ("failed", why=a sentence saying what went wrong)."""
    import cleanroom as cr
    report = progress or (lambda *a, **k: None)
    problem = drive_problem(drive)
    if problem:
        print(f"filesearch: {problem}", file=sys.stderr)
        report("failed", why=problem[0].upper() + problem[1:].rstrip(".") + ".")
        return 2
    workdir = os.path.join(rs.DATA_DIR, f"files-build-{drive[0]}")
    shutil.rmtree(workdir, ignore_errors=True)
    os.makedirs(workdir)
    cr.write_json(os.path.join(workdir, "config.json"), {"drive": drive, "expect": index_count(drive)})
    t0 = time.time()
    print(f"Windows will ask for administrator rights, to read the file table of {drive}.", flush=True)
    report("approve")
    try:
        helper = cr.launch_helper("_build", workdir, script="filesearch.py")
    except cr.Cancelled as e:
        shutil.rmtree(workdir, ignore_errors=True)
        print(e)
        report("failed", why=str(e))
        return 1
    print("Reading the file table...", flush=True)
    last = [None]

    def tick():
        try:
            p = cr.read_json(os.path.join(workdir, "progress.json"))
        except (OSError, ValueError):  # not written yet, or being replaced
            return
        key = (p.get("step"), p.get("done"))
        if key != last[0]:
            last[0] = key
            report(p.get("step", "reading"), p.get("done", 0), p.get("total", 0), p.get("rough", False))

    cr.wait_for_file(os.path.join(workdir, "result.json"), helper, "reading the file table", timeout=3600,
                     tick=tick)
    kernel32.CloseHandle(helper)
    r = cr.read_json(os.path.join(workdir, "result.json"))
    if not r.get("ok"):
        print("The build failed:\n" + r.get("error", "unknown error"))
        report("failed", why=failure_text(r.get("error"), drive))
        return 1
    try:
        with only_one(drive, 120):   # a catch-up under way has the old index open
            os.replace(os.path.join(workdir, "index.db"), db_path(drive))
    except PermissionError:
        shutil.rmtree(workdir, ignore_errors=True)
        print(f"The new index could not replace {db_path(drive)}: another program has it open. "
              "Close the Sonar window, then run the build again.")
        report("failed", why="Another program has the index open, so the new one couldn't take its place.")
        return 1
    shutil.rmtree(workdir, ignore_errors=True)
    report("catching_up", r["count"])
    con = open_index(drive)
    try:
        st = try_update(con, drive)
    finally:
        con.close()
    size = os.path.getsize(db_path(drive)) / 1048576
    print(f"Indexed {rs.plural(r['count'], 'file and folder', 'files and folders')} on {drive} "
          f"in {time.time() - t0:.0f} s. The index is {size:.0f} MB, in {rs.DATA_DIR}.")
    if st.get("error"):
        print(f"Changes made during the build may be missing: could not read the change journal ({st['error']}).")
    report("done", r["count"])
    return 0


# --------------------------------------------------------------------------
# Output and the command line
# --------------------------------------------------------------------------

def age_text(t):
    s = time.time() - t
    if s < 90:
        return f"{s:.0f} s"
    if s < 5400:
        return f"{s / 60:.0f} min"
    if s < 2 * 86400:
        return f"{s / 3600:.1f} h"
    return f"{s / 86400:.0f} days"


def when_text(t):
    d = _dt.datetime.fromtimestamp(t)
    return f"{d.day} {d:%b %H:%M}" if d.year == _dt.datetime.now().year else f"{d.day} {d:%b %Y %H:%M}"


def peak_mb():
    import cleanroom as cr
    return cr.peak_memory_mb()


def no_index_text(drive):
    return f"No index of {drive} yet. `filesearch build` makes one (it asks for administrator rights once)."


def run_search(drive, terms, in_folder=None, all_terms=False, limit=500, do_update=True, out=rs.note, **kw):
    con = open_index(drive)
    if con is None:
        out(no_index_text(drive))
        return None
    try:
        if not has_fts(con):
            out("Adding the full-text index to the file index (once, about 10 s)...")
            ensure_fts(con)
        st = try_update(con, drive) if do_update else None
        # Only an index with a hole in it can list what is no longer there.
        check = bool(index_gap(read_meta(con)) or (st or {}).get("error"))
        r = search(con, drive, terms, in_folder, all_terms, limit, check=check, **kw)
        r["update"] = st
        r["meta"] = read_meta(con)
        return r
    finally:
        con.close()


def print_results(r, out=print, say=rs.note, numbered=False, stats=False):
    """Paths go to out (stdout), one per line, folders ending in a backslash;
    the summary goes to say (stderr), so the paths can be piped or saved."""
    for i, (p, is_dir) in enumerate(r["results"], 1):
        line = p + ("\\" if is_dir else "")
        out(f"{i:>4}  {line}" if numbered else line)
    shown, total = len(r["results"]), r["total"]
    if total > shown:
        order = "" if r["sorted"] else f" Only the best {STAT_CAP:,} were looked up and put in order."
        say(f"Showing {shown:,} of {total:,}.{order} Narrow the search, or use --limit 0.")
    line = f"{rs.plural(total, 'match', 'matches')} in {r['seconds']:.2f} s."
    if r.get("method") == "scan":
        line += " Short words read every name: a word of 3 or more letters is instant."
    say(line)
    if r["orphans"]:
        say(f"Left out {rs.plural(r['orphans'], 'match', 'matches')} in folders the index no longer has.")
    if r.get("gone"):
        say(f"Left out {rs.plural(r['gone'], 'match', 'matches')} no longer on the disk.")
    meta, st = r["meta"], r["update"] or {}
    gap = index_gap(meta)
    if st.get("error"):
        say(f"Changes since {when_text(float(meta['updated']))} may be missing: "
            f"could not read the change journal ({st['error']}).")
    if gap:
        say(gap_text(gap))
    if stats:
        caught = (f"caught up first: {rs.plural(st['updated'] + st['removed'], 'change')} in {st['seconds']:.2f} s"
                  if "seconds" in st else f"not caught up, last caught up {age_text(float(meta['updated']))} ago")
        say(f"Index of {meta['drive']} built {when_text(float(meta['built']))}, {caught}. "
            f"Peak memory {peak_mb()} MB.")


def _pause_and_fail():
    try:
        input("Press Enter to close.")
    except (EOFError, KeyboardInterrupt):
        pass
    return 1


def cmd_here(folder):
    folder = norm_folder(folder)
    drive = norm_drive(folder[:2])
    print(f"Fast search in {folder}")
    if open_index(drive) is None:
        try:
            ans = input(f"There is no index of {drive} yet. Build it now? It asks for administrator rights once. "
                        "[y/n] ")
        except (EOFError, KeyboardInterrupt):
            return 0
        if ans.strip().lower() not in ("y", "yes"):
            return 0
        if cmd_build(drive):
            return _pause_and_fail()
    last = []
    while True:
        try:
            q = input("\nSearch (a number opens that result in Explorer, empty line closes): ").strip()
        except (EOFError, KeyboardInterrupt):
            return 0
        if not q:
            return 0
        if q.isdigit() and last and 1 <= int(q) <= len(last):
            subprocess.Popen(f'explorer /select,"{last[int(q) - 1][0]}"')
            continue
        try:
            asked = wd.read_query(q)
            if not asked.terms:
                continue
            r = run_search(drive, asked.terms, folder, asked.every, 200, exclude=asked.without, exts=asked.exts)
        except Exception as e:  # keep the window open so the message can be read
            print(f"Search failed: {e}")
            return _pause_and_fail()
        if r is None:
            return _pause_and_fail()
        last = r["results"]
        print_results(r, numbered=True)


def _python_exe():
    exe = sys.executable
    if os.path.basename(exe).lower() == "pythonw.exe":
        exe = os.path.join(os.path.dirname(exe), "python.exe")
    return exe


def verb_command():
    # pythonw: the window opens without a console window behind it
    return subprocess.list2cmdline([_pythonw(), os.path.join(HERE, "filesearch.py"), "here"]) + ' "%V"'


def _read_default(root, path):
    try:
        with winreg.OpenKey(root, path) as k:
            return winreg.QueryValueEx(k, "")[0]
    except FileNotFoundError:
        return None


SHELL_STATE = os.path.join(rs.DATA_DIR, "shell-verb.json")


def _exists(root, path):
    try:
        winreg.OpenKey(root, path).Close()
        return True
    except FileNotFoundError:
        return False


def shell_install(root=winreg.HKEY_CURRENT_USER, places=VERB_PLACES, state=None):
    """Adds the right-click entry for folders, folder backgrounds and drives,
    under the current user's own Classes key only. Notes any parent key it
    had to create, so uninstall can remove that too."""
    import json
    state = state or SHELL_STATE
    cmd = verb_command()
    for place in places:
        existing = _read_default(root, place + "\\" + VERB + "\\command")
        if existing is not None and "filesearch.py" not in existing:
            raise RuntimeError(f"{place}\\{VERB} exists and belongs to something else; left alone")
    created = []
    if os.path.exists(state):
        with open(state, encoding="utf-8") as f:
            created = json.load(f).get("created", [])
    for place in places:
        parts = place.split("\\")
        for i in range(3, len(parts) + 1):  # below Software\Classes
            sub = "\\".join(parts[:i])
            if not _exists(root, sub) and sub not in created:
                created.append(sub)
    os.makedirs(os.path.dirname(state), exist_ok=True)
    with open(state, "w", encoding="utf-8") as f:
        json.dump({"created": created}, f, indent=1)
    for place in places:
        with winreg.CreateKeyEx(root, place + "\\" + VERB, 0, winreg.KEY_WRITE) as k:
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, "Fast search here")
            winreg.SetValueEx(k, "Icon", 0, winreg.REG_SZ, ICON)
        with winreg.CreateKeyEx(root, place + "\\" + VERB + "\\command", 0, winreg.KEY_WRITE) as k:
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, cmd)
    return [place + "\\" + VERB for place in places]


def shell_uninstall(root=winreg.HKEY_CURRENT_USER, places=VERB_PLACES, state=None):
    """Removes exactly the keys shell_install made, and only if they are ours.
    A parent key install had to create is removed too, if nothing else has
    been put in it since."""
    import json
    state = state or SHELL_STATE
    removed = _remove_verbs(root, places)
    if os.path.exists(state):
        with open(state, encoding="utf-8") as f:
            created = json.load(f).get("created", [])
        for sub in sorted(created, key=lambda s: -s.count("\\")):  # deepest first
            try:
                with winreg.OpenKey(root, sub) as k:
                    nsub, nval, _ = winreg.QueryInfoKey(k)
                if nsub == 0 and nval == 0:
                    winreg.DeleteKey(root, sub)
                    removed.append(sub)
            except OSError:
                pass
        os.remove(state)
    return removed


def _remove_verbs(root, places):
    removed = []
    for place in places:
        key = place + "\\" + VERB
        cmd = _read_default(root, key + "\\command")
        if cmd is None:
            try:
                winreg.OpenKey(root, key).Close()
            except FileNotFoundError:
                continue
        elif "filesearch.py" not in cmd:
            continue
        for sub in (key + "\\command", key):
            try:
                winreg.DeleteKey(root, sub)
            except FileNotFoundError:
                pass
        removed.append(key)
    return removed


def shell_installed(root=winreg.HKEY_CURRENT_USER, places=VERB_PLACES):
    return [p for p in places if (_read_default(root, p + "\\" + VERB + "\\command") or "").find("filesearch.py") >= 0]


# The keyboard shortcut. A Start menu shortcut with a hotkey is watched by
# Explorer itself, so nothing of Sonar's has to run in the background for the
# key to work.
START_MENU_LNK = os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs\Sonar.lnk")
HOTKEY = "Ctrl+Alt+F"


def _lnk_is_ours(lnk):
    with open(lnk, "rb") as f:
        return "filesearch.py".encode("utf-16-le") in f.read()


def shortcut_install(lnk=START_MENU_LNK, hotkey=HOTKEY, folder=None):
    """Start menu entry "Sonar" that opens the window for the whole system
    drive, with a keyboard shortcut. Refuses to replace a Sonar.lnk it did
    not make."""
    folder = folder or system_drive() + "\\"
    if os.path.exists(lnk) and not _lnk_is_ours(lnk):
        raise RuntimeError(f"{lnk} exists and belongs to something else; left alone")
    os.makedirs(os.path.dirname(lnk), exist_ok=True)
    env = dict(os.environ, SONAR_LNK=lnk, SONAR_EXE=_pythonw(), SONAR_DIR=HERE, SONAR_ICON=ICON + ",0",
               SONAR_KEY=hotkey.upper(),
               SONAR_ARGS=subprocess.list2cmdline([os.path.join(HERE, "filesearch.py"), "here", folder]))
    # WScript.Shell is the plain way to write a .lnk; values go in through the
    # environment so no path ever has to be quoted into the script.
    script = ("$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:SONAR_LNK); "
              "$s.TargetPath = $env:SONAR_EXE; $s.Arguments = $env:SONAR_ARGS; "
              "$s.WorkingDirectory = $env:SONAR_DIR; $s.IconLocation = $env:SONAR_ICON; "
              "$s.Hotkey = $env:SONAR_KEY; $s.Description = 'Find any file or folder by name'; $s.Save()")
    r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script], env=env,
                       capture_output=True, text=True, creationflags=0x08000000)  # CREATE_NO_WINDOW
    if r.returncode or not os.path.exists(lnk):
        raise RuntimeError("could not write the Start menu shortcut: " + (r.stderr or r.stdout).strip())
    return lnk


def shortcut_uninstall(lnk=START_MENU_LNK):
    if os.path.exists(lnk) and _lnk_is_ours(lnk):
        os.remove(lnk)
        return lnk
    return None


def shortcut_installed(lnk=START_MENU_LNK):
    return os.path.exists(lnk) and _lnk_is_ours(lnk)


TASK_NAME = "Sonar file index catch-up"
CATCH_UP_LOG = os.path.join(rs.DATA_DIR, "files-catch-up.log")
LOG_LINES = 2000     # about a week of catch-ups
KEEP_MINUTES = 5     # a busy system drive's journal has been seen to reach back only 8
REPAIR_TRIES = 3     # a gap can open again while one is being filled; the next catch-up takes it from there


kernel32.CreateMutexW.restype = wt.HANDLE
kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.LPCWSTR]
kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
kernel32.ReleaseMutex.argtypes = [wt.HANDLE]
WAIT_OBJECT_0, WAIT_ABANDONED = 0, 0x80   # abandoned: whoever held it was ended, and it is ours now


@contextlib.contextmanager
def only_one(drive, seconds):
    """One catch-up, or one new index taking its place, at a time. Waits for
    its turn up to that many seconds; gives False if it never came. Windows
    lets go of it for a program that is ended."""
    h = kernel32.CreateMutexW(None, False, f"Local\\Sonar file index {drive.rstrip(':')}")
    mine = bool(h) and kernel32.WaitForSingleObject(h, int(seconds * 1000)) in (WAIT_OBJECT_0, WAIT_ABANDONED)
    try:
        yield mine
    finally:
        if mine:
            kernel32.ReleaseMutex(h)
        if h:
            kernel32.CloseHandle(h)


def _gap_span(gap):
    return f"from {when_text(gap['from'])} to {when_text(gap['to'])}"


def catch_up(con, drive):
    """Replay the journal and, when it no longer reaches the index's last
    update, fill the gap. Returns what happened, in a line for the log."""
    st = update(con, drive)
    parts = [f"{rs.plural(st['updated'] + st['removed'], 'change')} in {st['seconds']:.2f} s"]
    for _ in range(REPAIR_TRIES):
        if not st["gap"]:
            break
        import filerepair
        gap, fixed = st["gap"], filerepair.repair(con, drive)
        if fixed:
            parts.append(f"filled the gap {_gap_span(gap)}: "
                         f"{rs.plural(fixed['updated'] + fixed['removed'], 'change')} in {fixed['seconds']:.0f} s")
        st = update(con, drive)   # what changed while it was being filled
    return ", ".join(parts) + (f" (gap {_gap_span(st['gap'])})" if st["gap"] else "")


def cmd_catch_up(drive):
    """Bring the index up to date, fill any gap in it, and exit. Run by the
    scheduled task and by the window when it finds a gap, both with no
    console, so what happened also goes in the log."""
    t0, rc, said = time.time(), 1, None
    with only_one(drive, 600) as mine:
        con = open_index(drive) if mine else None   # opened only now: a new index can't replace an open file
        if con is None:
            line = "no index" if mine else "skipped: another catch-up is still running"
            said = no_index_text(drive) if mine else "Another catch-up is still running."
        else:
            try:
                line, rc = catch_up(con, drive), 0
                said = f"{drive} is up to date: {line}."
            except Exception as e:
                line = f"failed: {e}"
                said = f"The catch-up of {drive} failed: {e}"
            finally:
                con.close()
    lines = []
    if os.path.exists(CATCH_UP_LOG):
        with open(CATCH_UP_LOG, encoding="utf-8") as f:
            lines = f.read().splitlines()[-(LOG_LINES - 1):]
    lines.append(f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(t0))}  {drive}  {line}  peak {peak_mb()} MB")
    with open(CATCH_UP_LOG, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    out = sys.stderr if rc else sys.stdout
    if out:   # None under pythonw
        print(said, file=out)
    return rc


def start_catch_up(drive):
    """`filesearch catch-up` as a program of its own with no window, so the
    Sonar window stays quick while a gap is filled, and closing it does not
    stop the filling."""
    return subprocess.Popen([_pythonw(), os.path.join(HERE, "filesearch.py"), "catch-up", "--drive", drive],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS)


def last_catch_up():
    """The newest catch-up log line as '6 Dec 19:10, 12 changes in 0.20 s', or ''."""
    if not os.path.exists(CATCH_UP_LOG):
        return ""
    with open(CATCH_UP_LOG, encoding="utf-8") as f:
        lines = f.read().splitlines()
    if not lines:
        return ""
    parts = lines[-1].split("  ")  # when, drive, what happened, peak memory
    try:
        when = when_text(time.mktime(time.strptime(parts[0], "%Y-%m-%d %H:%M")))
    except ValueError:
        return lines[-1]
    return f"{when}, {parts[2]}" if len(parts) > 2 else when


def _pythonw():
    w = os.path.join(os.path.dirname(_python_exe()), "pythonw.exe")
    return w if os.path.exists(w) else _python_exe()


def keep_current(action, minutes=KEEP_MINUTES):
    """on: a scheduled task, as you, every N minutes while you are signed in.
    No administrator rights, no window, nothing running between runs."""
    if action == "on":
        tr = subprocess.list2cmdline([_pythonw(), os.path.join(HERE, "filesearch.py"), "catch-up"])
        r = subprocess.run(["schtasks", "/Create", "/TN", TASK_NAME, "/SC", "MINUTE", "/MO", str(minutes),
                            "/TR", tr, "/F"], capture_output=True, text=True)
    elif action == "off":
        r = subprocess.run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"], capture_output=True, text=True)
    else:
        r = subprocess.run(["schtasks", "/Query", "/TN", TASK_NAME, "/FO", "LIST"], capture_output=True, text=True)
    return r.returncode, (r.stdout + r.stderr).strip()


def keep_current_every():
    """How many minutes apart the scheduled task runs, or None when there is
    none. One made by an older Sonar keeps its 30 until it is turned on again."""
    r = subprocess.run(["schtasks", "/Query", "/TN", TASK_NAME, "/XML"], capture_output=True, text=True,
                       errors="replace")
    if r.returncode:
        return None
    m = re.search(r"<Interval>PT(?:(\d+)H)?(?:(\d+)M)?</Interval>", r.stdout)
    return (int(m.group(1) or 0) * 60 + int(m.group(2) or 0) if m else 0) or KEEP_MINUTES


def cmd_info(drive):
    con = open_index(drive)
    if con is None:
        print(no_index_text(drive))
    else:
        meta = read_meta(con)
        n = con.execute("SELECT count(*) FROM e").fetchone()[0]
        links = con.execute("SELECT count(*) FROM x").fetchone()[0]
        con.close()
        print(f"Index of {drive} is {os.path.getsize(db_path(drive)) / 1048576:,.0f} MB, in {db_path(drive)}")
        print(f"  {rs.plural(n, 'file and folder', 'files and folders')}, "
              f"plus {rs.plural(links, 'extra name')} of hard-linked files")
        print(f"  built {when_text(float(meta['built']))}, last caught up {when_text(float(meta['updated']))}")
        gap = index_gap(meta)
        if gap:
            print("  " + gap_text(gap))
        if meta.get("repaired"):
            closed = int(meta.get("closed") or 0)
            print(f"  last gap filled {when_text(float(meta['repaired']))}"
                  + (f", except in {rs.plural(closed, 'folder')} only an administrator can open "
                     "(`filesearch build` reads those too)" if closed else ""))
    places, every = shell_installed(), keep_current_every()
    if every:
        last = last_catch_up()
        print(f"Keep current: on, every {every} minutes. " + (f"Last run {last}." if last else "It hasn't run yet."))
        if every > KEEP_MINUTES:
            print(f"  `filesearch keep-current on` makes it every {KEEP_MINUTES}, which misses less.")
    else:
        print(f"Keep current: off. `filesearch keep-current on` catches up every {KEEP_MINUTES} minutes.")
    names = {VERB_PLACES[0]: "folders", VERB_PLACES[1]: "the inside of folders", VERB_PLACES[2]: "drives"}
    where = [names.get(p, p) for p in places]
    print("Right-click entry: " + ("on for " + ", ".join(where[:-1]) + (" and " if len(where) > 1 else "") + where[-1]
                                   if where else "off. `filesearch shell-install` adds it."))
    print(f"Keyboard shortcut: {HOTKEY}, from the Start menu entry \"Sonar\"" if shortcut_installed()
          else "Keyboard shortcut: off. `filesearch shell-install` adds it.")
    return 0


# --------------------------------------------------------------------------
# For cleanroom: files born during a session, straight from the journal
# --------------------------------------------------------------------------

def journal_position(drive):
    """(journal id, next usn) right now. Needs no administrator rights."""
    h = open_root(drive)
    try:
        jid, _first, nxt = query_journal(h)
        return str(jid), nxt
    finally:
        kernel32.CloseHandle(h)


def created_between(drive, journal_id, start_usn, t_from, t_to):
    """Paths of files and folders created between two times (unix seconds),
    read from the change journal from start_usn on, that still exist.
    Returns None when the journal no longer covers that span."""
    h = open_root(drive)
    try:
        jid, first, _nxt = query_journal(h)
        if str(jid) != str(journal_id) or start_usn < first:
            return None
        made, gone = set(), set()
        reader = JournalReader(h, jid, start_usn)
        for chunk in reader.chunks():
            for frn, _p, _usn, ts, reason, _a, _n in iter_records(chunk):
                t = filetime_to_unix(ts)
                if reason & REASON_CREATE and t_from <= t <= t_to:
                    made.add(frn)
                if reason & REASON_DELETE:
                    gone.add(frn)
        paths = []
        for frn in made - gone:
            p, _err = path_of_id(h, frn)
            if p:
                paths.append(p)
        return sorted(paths, key=str.lower)
    finally:
        kernel32.CloseHandle(h)


def main(argv=None):
    try:
        return _main(argv)
    except KeyboardInterrupt:
        print("\nStopped.")
        return 130


def _main(argv=None):
    # Results are often piped or saved, where Python writes in the ANSI code
    # page and any other character in a file name would end the program.
    if getattr(sys.stdout, "reconfigure", None):
        sys.stdout.reconfigure(errors="replace")
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) == 2 and argv[0] == "_build":
        helper_build(argv[1])
        return 0
    commands = {"build", "info", "here", "shell-install", "shell-uninstall", "catch-up", "keep-current"}
    if argv and argv[0] in commands:
        p = argparse.ArgumentParser(prog="filesearch " + argv[0], description=COMMAND_HELP.get(argv[0]))
        if argv[0] == "here":
            p.add_argument("folder", metavar="FOLDER", help="where to start; the window can widen to the whole drive")
            p.add_argument("--console", action="store_true", help="a text prompt in the console instead of the window")
        elif argv[0] in ("build", "info", "catch-up"):
            p.add_argument("--drive", default="C:", help="the drive (default C:)")
        elif argv[0] == "keep-current":
            p.add_argument("action", choices=["on", "off", "status"])
        a = p.parse_args(argv[1:])
        if argv[0] == "catch-up":
            return cmd_catch_up(norm_drive(a.drive))
        if argv[0] == "keep-current":
            rc, text = keep_current(a.action)
            if a.action == "status":
                print("on" if rc == 0 else "off")
            elif rc:
                print(text)
            elif a.action == "on":
                print(f"Keep current is on. The index of C: catches up every {KEEP_MINUTES} minutes while you are signed in.")
            else:
                print("Keep current is off.")
            return 0 if (rc == 0 or a.action == "status") else 1
        if argv[0] == "build":
            return cmd_build(norm_drive(a.drive))
        if argv[0] == "info":
            return cmd_info(norm_drive(a.drive))
        if argv[0] == "here":
            if a.console:
                return cmd_here(a.folder)
            import filesearch_window
            return filesearch_window.run(a.folder)
        if argv[0] == "shell-install":
            for k in shell_install():
                print("added    HKCU\\" + k)
            print("added    " + shortcut_install())
            print(f"Press {HOTKEY} anywhere to search the whole drive.")
            print("Or right-click a folder or a drive and choose \"Fast search here\" "
                  "(on Windows 11 it is under \"Show more options\").")
            return 0
        removed = shell_uninstall()
        for k in removed:
            print("removed  HKCU\\" + k)
        lnk = shortcut_uninstall()
        if lnk:
            removed.append(lnk)
            print("removed  " + lnk)
        print("Nothing to remove." if not removed else "The right-click entry and the shortcut are gone.")
        return 0
    p = argparse.ArgumentParser(prog="filesearch", usage="filesearch [options] WORD...\n       filesearch COMMAND",
                                description="Find any file or folder on a drive by name, in about 0.01 s.",
                                epilog=EXAMPLES, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("terms", nargs="*", metavar="WORD",
                   help="part of a name, any case; * and ? match the whole name, as in Explorer")
    p.add_argument("--in", dest="in_folder", metavar="FOLDER", help="only inside this folder")
    p.add_argument("--drive", metavar="D:", help="the drive to search (default: the --in folder's drive, or C:)")
    p.add_argument("--all", action="store_true", help="names must hold every word, not just one")
    p.add_argument("--not", dest="without", action="append", default=[], metavar="WORD",
                   help="leave out names and folders holding this; repeat for more")
    p.add_argument("--ext", action="append", default=[], metavar="EXT", help="only files of this type, such as pdf")
    p.add_argument("--kind", choices=list(KINDS), help="only one kind of thing")
    p.add_argument("--sort", choices=SORTS, default="best",
                   help="best match first (the default), or by name, path, date (newest first) or size (largest first)")
    p.add_argument("--limit", type=int, default=500, metavar="N", help="most results to show (default 500, 0 for all)")
    p.add_argument("--no-update", action="store_true", help="search the index as it is, without catching up first")
    p.add_argument("--stats", action="store_true", help="also show the catch-up time and peak memory")
    a = p.parse_args(argv)
    if not a.terms:
        p.print_help()
        return 0
    a.terms = [t for t in a.terms if t.strip()]
    if not a.terms:   # an empty word is in every name on the drive
        print("filesearch: that word is empty. Type part of a name, or * for everything.", file=sys.stderr)
        return 2
    if a.in_folder:
        a.in_folder = norm_folder(a.in_folder)
        if not os.path.isdir(a.in_folder):
            print(f"filesearch: no such folder: {a.in_folder}", file=sys.stderr)
            return 2
    try:
        drive = norm_drive(a.drive or (a.in_folder[:2] if a.in_folder else "C:"))
        if a.in_folder and norm_drive(a.in_folder[:2]) != drive:
            raise ValueError(f"--in {a.in_folder} is not on {drive} (leave out --drive, or pick its drive)")
        problem = drive_problem(drive)
        if problem:
            raise ValueError(problem)
    except ValueError as e:
        print(f"filesearch: {e}", file=sys.stderr)
        return 2
    exts = [e.strip(". ").lower() for given in a.ext for e in given.split(",") if e.strip(". ")]
    r = run_search(drive, a.terms, a.in_folder, a.all, a.limit, not a.no_update, exclude=a.without, exts=exts,
                   kind=a.kind, sort=a.sort)
    if r is None:
        return 2
    print_results(r, stats=a.stats)
    return 0 if r["total"] else 1


EXAMPLES = r"""
examples:
  filesearch notepad.exe             names holding these letters, anywhere on C:
  filesearch spandrel esrgan         names holding either word
  filesearch "date sheet"            in quotes, words are one phrase (also finds Date_Sheet, DateSheet)
  filesearch --all real esrgan       names holding both
  filesearch *.gguf                  * and ? match the whole name, as in Explorer
  filesearch --in C:\Tools x         only inside one folder
  filesearch System32\notepad.exe    a \ looks at the folder too
  filesearch report --ext pdf --sort date

commands:
  filesearch build             make the index of C: (once; asks for administrator rights)
  filesearch here FOLDER       open the search-as-you-type window
  filesearch info              the index's size and age, and what is switched on
  filesearch shell-install     add Ctrl+Alt+F and "Fast search here" to the right-click menu
  filesearch shell-uninstall   remove both again
  filesearch keep-current on   catch up every 5 minutes (also off, status)
  filesearch catch-up          catch up now, and fill any gap in the index

Paths go to stdout and the summary to stderr, so results can be piped or saved.
"""

COMMAND_HELP = {
    "build": "Make the index of a drive from its file table. Windows asks for administrator rights once.",
    "here": "Open the search-as-you-type window for a folder.",
    "info": "Show the index's size and age, and whether the shortcut, the right-click entry "
            "and keep-current are on.",
    "shell-install": "Add the Ctrl+Alt+F shortcut and \"Fast search here\" to the right-click menu, "
                     "for your account only.",
    "shell-uninstall": "Remove the shortcut and the right-click entry.",
    "catch-up": "Apply the change journal to the index, fill any gap in it, and exit (what keep-current runs).",
    "keep-current": "Catch the index up every 5 minutes while you are signed in, with a scheduled task.",
}


if __name__ == "__main__":
    sys.exit(main())
