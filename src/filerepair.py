"""Fills a gap in the file index without administrator rights.

When the change journal has moved on past the index, the changes in between
are lost, but each one left a mark: Windows stamps a folder with the time
whenever a name in it is made, renamed or deleted. So the repair asks every
folder in the index for that stamp, lists the ones changed since the gap
began, and looks up each file whose name the index has wrong. `filesearch
catch-up` runs it when a catch-up finds a gap.

The Windows image that Windows Sandbox and containers use is left out: every
folder opened in there costs memory until the PC restarts (see
regsearch.LAYERS). Its layers are still noticed when they come and go.

The stamp is the folder's change time, not its modified date: programs that
unpack files set the modified date back, and nothing sets the change time.
"""

import ctypes
import ctypes.wintypes as wt
import struct
import time

import filesearch as fs

FILE_LIST_DIRECTORY = 1
FILE_BASIC_INFO, FILE_ID_BOTH_DIR_INFO = 0, 10
ERROR_NO_MORE_FILES = 18
MARGIN = 60.0       # seconds read before the gap too: the stamps and the index's own times are taken apart
FOLDERS = 20_000    # changed folders compared at a time, which bounds the memory a long gap takes
FILES = 5_000       # files written in one transaction, so a search never waits long for the index

kernel32 = fs.kernel32
kernel32.GetFileInformationByHandleEx.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]


class Disk(fs.LiveFiles):
    """The real drive, as a normal user sees it."""

    def __init__(self, hroot):
        super().__init__(hroot)
        self.basic = ctypes.create_string_buffer(40)
        self.entries = ctypes.create_string_buffer(1 << 16)

    def changed_at(self, frn):
        """(when a name in this folder last changed, 0), or (None, error code)."""
        h, err = fs.open_id(self.hroot, frn)
        if err:
            return None, err
        try:
            if not kernel32.GetFileInformationByHandleEx(h, FILE_BASIC_INFO, self.basic, 40):
                return None, ctypes.get_last_error()
        finally:
            kernel32.CloseHandle(h)
        return fs.filetime_to_unix(struct.unpack_from("<q", self.basic, 24)[0]), 0

    def listing(self, frn):
        """([(file id, name, is it a folder)], 0) for what a folder holds, or (None, error code)."""
        h, err = fs.open_id(self.hroot, frn, FILE_LIST_DIRECTORY)
        if err:
            return None, err
        out, buf = [], self.entries
        try:
            while kernel32.GetFileInformationByHandleEx(h, FILE_ID_BOTH_DIR_INFO, buf, len(buf)):
                at = 0
                while True:
                    step, = struct.unpack_from("<I", buf, at)
                    attrs, size = struct.unpack_from("<II", buf, at + 56)
                    file_id, = struct.unpack_from("<Q", buf, at + 96)
                    name = ctypes.string_at(ctypes.addressof(buf) + at + 104, size).decode("utf-16-le", "surrogatepass")
                    if name not in (".", ".."):
                        out.append((file_id, name, bool(attrs & fs.ATTR_DIRECTORY)))
                    if not step:
                        break
                    at += step
            err = ctypes.get_last_error()
        finally:
            kernel32.CloseHandle(h)
        return (out, 0) if err == ERROR_NO_MORE_FILES else (None, err)


class _Listed:
    """The disk, where a file that can't be opened still has the name its folder lists."""

    def __init__(self, disk):
        self.disk, self.places = disk, {}
        self.names, self.parent_id = disk.names, disk.parent_id

    def path(self, frn):
        path, err = self.disk.path(frn)
        if path or err in fs.GONE_ERRORS or frn not in self.places:
            return path, err
        folder, name = self.places[frn]
        above, err = self.disk.path(folder)
        return (above.rstrip("\\") + "\\" + name, 0) if above else (None, err)


def _known(con, folders):
    """{folder: {(file, name)}} as the index has it, and which of those files are folders."""
    con.execute("CREATE TEMP TABLE IF NOT EXISTS looked (id INTEGER PRIMARY KEY)")
    con.execute("DELETE FROM looked")
    con.executemany("INSERT OR IGNORE INTO looked VALUES (?)", [(fs.s64(f),) for f in folders])
    names, dirs = {}, set()
    for frn, parent, name, is_dir in con.execute(
            "SELECT frn, parent, name, dir FROM e WHERE parent IN (SELECT id FROM looked) "
            "UNION ALL SELECT frn, parent, name, 0 FROM x WHERE parent IN (SELECT id FROM looked)"):
        frn = fs.u64(frn)
        names.setdefault(fs.u64(parent), set()).add((frn, name))
        if is_dir:
            dirs.add(frn)
    return names, dirs


def _layers(con, root):
    """The folders that hold the container image, and each layer in them."""
    paths = fs.Paths(con, "", root)
    tops = [f for f, in con.execute("SELECT frn FROM e WHERE dir = 1 AND name = 'Layers' COLLATE NOCASE").fetchall()
            if fs.rs.is_layers(paths.folder(f) or "")]
    marks = ",".join("?" * len(tops))
    layers = con.execute(f"SELECT frn FROM e WHERE dir = 1 AND parent IN ({marks})", tops).fetchall()
    return {fs.u64(f) for f in tops}, {fs.u64(f) for f, in layers}


def _below(con, frns):
    """Every folder inside these, as the index has it."""
    marks = ",".join("(?)" for _ in frns)
    return {fs.u64(f) for f, in con.execute(
        f"WITH RECURSIVE inside(f) AS (VALUES {marks} UNION SELECT e.frn FROM e JOIN inside ON e.parent = inside.f "
        "WHERE e.dir = 1) SELECT f FROM inside", [fs.s64(f) for f in frns])} - set(frns) if frns else set()


def _apply(con, wrong, dirs, live):
    """Look up each file in wrong and put it in the index as it is now, or take it out."""
    updated = removed = 0
    wrong = list(wrong)
    for i in range(0, len(wrong), FILES):
        records = [(f, 0, 0, 0, fs.REASON_CREATE, fs.ATTR_DIRECTORY if f in dirs else 0, "") for f in wrong[i:i + FILES]]
        con.execute("BEGIN IMMEDIATE")
        try:
            st = fs.apply_journal(con, records, live)
            con.execute("COMMIT")
        except BaseException:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise
        updated, removed = updated + st["updated"], removed + st["removed"]
    return updated, removed


def _close_gap(con, gap, began, closed):
    """The gap is filled up to when the repair began. If the journal ran past
    the index again meanwhile, what came after that is still to be filled."""
    con.execute("BEGIN IMMEDIATE")
    try:
        if fs.index_gap(fs.read_meta(con)) == gap:
            con.execute("DELETE FROM meta WHERE k IN ('gap_from', 'gap_to')")
        else:
            con.execute("INSERT OR REPLACE INTO meta VALUES ('gap_from', ?)", (began,))
        con.executemany("INSERT OR REPLACE INTO meta VALUES (?,?)", [("repaired", began), ("closed", closed)])
        con.execute("COMMIT")
    except BaseException:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise


def repair(con, drive, disk=None):
    """Fill the gap in the index of drive. Returns None when it has none, else
    a dict: updated and removed (files), folders (read), closed (folders this
    user can't open, which only a build reads) and seconds. If it stops
    halfway the gap stays named, and the next repair starts again."""
    meta = fs.read_meta(con)
    gap = fs.index_gap(meta)
    if gap is None:
        return None
    if disk is not None:
        return _repair(con, gap, int(meta["root"]), disk)
    hroot = fs.open_root(drive)
    try:
        return _repair(con, gap, int(meta["root"]), Disk(hroot))
    finally:
        kernel32.CloseHandle(hroot)


def _repair(con, gap, root, disk):
    t0, began = time.monotonic(), time.time()
    folders = {fs.u64(r[0]) for r in con.execute("SELECT frn FROM e WHERE dir = 1").fetchall()} | {fs.u64(root)}
    tops, layers = _layers(con, fs.s64(root))
    changed, gone, closed = [], [], 0
    for frn in folders - _below(con, layers):
        at, err = disk.changed_at(frn)
        if err in fs.GONE_ERRORS:
            gone.append(frn)
        elif err:
            closed += 1
        elif at >= gap["from"] - MARGIN:
            changed.append(frn)
    gone += _below(con, layers.intersection(gone))   # nothing asked these: they went with their layer
    changed = [f for f in changed if f not in layers]
    live, gone, updated, removed, read = _Listed(disk), set(gone), 0, 0, 0
    todo = changed + list(gone)
    for i in range(0, len(todo), FOLDERS):
        batch = todo[i:i + FOLDERS]
        known, dirs = _known(con, batch)
        wrong = {f for f in batch if f in gone}
        live.places.clear()
        while batch:
            frn = batch.pop()
            rows, err = ([], 0) if frn in gone else disk.listing(frn)
            if err in fs.GONE_ERRORS:   # deleted since its stamp was read
                rows = []
            elif err:
                closed += 1
                continue
            read += 1
            now, had = {(f, n) for f, n, _d in rows}, known.get(frn, set())
            wrong.update(f for f, _n in now ^ had)
            for f, n, is_dir in rows:
                if (f, n) in had:
                    continue
                live.places[f] = frn, n
                if is_dir:
                    dirs.add(f)
                    if f not in folders and frn not in tops:   # new to the index, and so is everything in it
                        folders.add(f)
                        batch.append(f)
                        if n.lower() == "layers" and fs.rs.is_layers(live.path(f)[0] or ""):
                            tops.add(f)
        done = _apply(con, wrong, dirs, live)
        updated, removed = updated + done[0], removed + done[1]
    _close_gap(con, gap, began, closed)
    return {"updated": updated, "removed": removed, "folders": read, "closed": closed,
            "seconds": time.monotonic() - t0}
