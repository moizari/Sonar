"""regsearch: fast registry search, snapshot and diff for Windows. Part of Sonar.

Read-only towards the registry. Every key is opened with query and enumerate
rights only, and the only registry calls in this file are OpenKeyEx,
QueryInfoKey, EnumKey, EnumValue and CloseKey. Nothing is ever written,
deleted or changed in the registry.

Standard library only. Run `python regsearch.py --help`.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import functools
import hashlib
import json
import os
import queue
import re
import sqlite3
import sys
import threading
import time

import words as wd

try:
    import winreg as _wr
except ImportError:  # lets the tests import this module off Windows
    _wr = None

VERSION = 1

# Registry value types (same numbers as winreg, kept here so tests run anywhere)
REG_NONE, REG_SZ, REG_EXPAND_SZ, REG_BINARY, REG_DWORD = 0, 1, 2, 3, 4
REG_MULTI_SZ, REG_QWORD = 7, 11
STRING_TYPES = (REG_SZ, REG_EXPAND_SZ, REG_MULTI_SZ)

HIVE_ALIASES = {
    "HKLM": "HKLM", "HKEY_LOCAL_MACHINE": "HKLM",
    "HKCU": "HKCU", "HKEY_CURRENT_USER": "HKCU",
    "HKU": "HKU", "HKEY_USERS": "HKU",
    "HKCR": "HKCR", "HKEY_CLASSES_ROOT": "HKCR",
    "HKCC": "HKCC", "HKEY_CURRENT_CONFIG": "HKCC",
}
DEFAULT_ROOTS = ["HKCU", r"HKLM\SOFTWARE"]
DEFAULT_FOLDERS = [
    "%LOCALAPPDATA%", "%APPDATA%", "%TEMP%", r"%USERPROFILE%\.cache",
    "%ProgramData%", "%ProgramFiles%", "%ProgramFiles(x86)%",
]
# The Windows image that Windows Sandbox and containers use, under %ProgramData%.
# Windows' own driver for it (wcifs.sys) never lets go of a folder opened in
# there, by any program and by path or by ID: 4 KB of kernel memory each, until
# the PC restarts. It can hold 160,000 folders, so nothing here goes in.
LAYERS = r"\Microsoft\Windows\Containers\Layers"
DATA_DIR = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "Sonar")
INDEX_NAME = "index"
# On a 6-core, 12-thread CPU, 6 processes beat 4, 8 and 12.
DEFAULT_JOBS = max(2, min(8, (os.cpu_count() or 4) // 2))


# --------------------------------------------------------------------------
# Registry access. Two backends with the same shape: the real one (winreg)
# and a fake one built from a dict, used by the tests.
# --------------------------------------------------------------------------

class WinRegistry:
    """Read-only winreg backend."""

    def __init__(self):
        self.ACCESS = _wr.KEY_QUERY_VALUE | _wr.KEY_ENUMERATE_SUB_KEYS | _wr.KEY_WOW64_64KEY
        self._hives = {
            "HKLM": _wr.HKEY_LOCAL_MACHINE, "HKCU": _wr.HKEY_CURRENT_USER,
            "HKU": _wr.HKEY_USERS, "HKCR": _wr.HKEY_CLASSES_ROOT,
            "HKCC": _wr.HKEY_CURRENT_CONFIG,
        }
        self.info = _wr.QueryInfoKey
        self.enum_key = _wr.EnumKey
        self.enum_value = _wr.EnumValue
        self.close = _wr.CloseKey

    def hive(self, short):
        return self._hives[short]

    def open(self, parent, sub):
        return _wr.OpenKeyEx(parent, sub, 0, self.ACCESS)


class FakeRegistry:
    """Dict-backed stand-in for tests.

    A node is {"keys": {name: node}, "values": {name: (data, type)},
    "mtime": int, "deny": bool}. Missing fields default to empty.
    """

    def __init__(self, hives):
        self.hives = hives

    def hive(self, short):
        return self.hives[short]

    def open(self, parent, sub):
        node = parent
        for part in [p for p in sub.split("\\") if p]:
            kids = node.get("keys", {})
            match = next((v for k, v in kids.items() if k.lower() == part.lower()), None)
            if match is None:
                raise FileNotFoundError(sub)
            node = match
        if node.get("deny"):
            raise PermissionError(sub)
        return node

    def info(self, h):
        return (len(h.get("keys", {})), len(h.get("values", {})), h.get("mtime", 0))

    def enum_key(self, h, i):
        return list(h.get("keys", {}))[i]

    def enum_value(self, h, i):
        name, (data, typ) = list(h.get("values", {}).items())[i]
        return (name, data, typ)

    def close(self, h):
        pass


def parse_root(spec):
    """'HKLM\\SOFTWARE\\X' or 'HKEY_LOCAL_MACHINE/SOFTWARE' -> ('HKLM', 'SOFTWARE\\X')."""
    s = spec.strip().replace("/", "\\").strip("\\")
    hive, _, sub = s.partition("\\")
    short = HIVE_ALIASES.get(hive.upper())
    if not short:
        raise ValueError(f"unknown hive in {spec!r} (use HKLM, HKCU, HKU, HKCR or HKCC)")
    sub = "\\".join(p for p in sub.split("\\") if p)
    return short, sub


def root_path(short, sub):
    return short + ("\\" + sub if sub else "")


def under(path, root):
    """True if registry or file path `path` is `root` or inside it (case-insensitive)."""
    p, r = path.lower(), root.lower().rstrip("\\")
    return p == r or p.startswith(r + "\\")


def check_roots(api, roots):
    """The roots that can't be walked, as [(root, "missing" or "denied")]."""
    problems = []
    for short, sub in roots:
        try:
            api.close(api.open(api.hive(short), sub))
        except FileNotFoundError:
            problems.append(((short, sub), "missing"))
        except PermissionError:
            problems.append(((short, sub), "denied"))
    return problems


# --------------------------------------------------------------------------
# Words shared by the three tools
# --------------------------------------------------------------------------

def plural(n, word, many=None):
    """'1 key', '2 keys', '1,200 values'; give `many` when adding s is wrong."""
    return f"{n:,} {word if n == 1 else (many or word + 's')}"


def note(text):
    """Progress and summary lines go to stderr, so stdout holds only results.
    stdout is flushed first, so the two stay in order when both go to one file.
    Under pythonw (the search window) both are None, and nothing is printed."""
    if sys.stdout:
        sys.stdout.flush()
    print(text, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------
# Matching
# --------------------------------------------------------------------------

class Matcher:
    """Case-insensitive substring match of many terms in one pass."""

    def __init__(self, terms):
        if not terms:
            raise ValueError("give at least one search term")
        self.terms = list(dict.fromkeys(terms))
        # A term with a space in it is a phrase: see words.py for what the space may match.
        self._low = [(t, t.lower(), phrase(t)) for t in self.terms]

    def hits(self, s):
        if not s:
            return ()
        ls = s.lower()
        return tuple(t for t, lt, rx in self._low if (rx.search(ls) if rx else lt in ls))


def phrase(term):
    """The pattern for a term with spaces in it, or None for a plain one."""
    parts = term.lower().split()
    if len(parts) < 2 or getattr(term, "exact", False):
        return None
    return re.compile(wd.GAP.join(re.escape(p) for p in parts))


def data_text(data, typ, binary=False):
    """The searchable text of a value's data, or None if it has none."""
    if typ in (REG_SZ, REG_EXPAND_SZ):
        return data if isinstance(data, str) else None
    if typ == REG_MULTI_SZ:
        return "\n".join(data) if isinstance(data, list) else None
    if binary and isinstance(data, (bytes, bytearray)) and len(data) >= 4:
        # Paths inside binary blobs (MRU lists and so on) are usually UTF-16.
        return data.decode("utf-16-le", "ignore") + "\n" + data.decode("latin-1")
    return None


def value_hash(data):
    if data is None:
        b = b""
    elif isinstance(data, (bytes, bytearray)):
        b = bytes(data)
    elif isinstance(data, str):
        b = data.encode("utf-8", "surrogatepass")
    elif isinstance(data, list):
        b = "\0".join(data).encode("utf-8", "surrogatepass")
    else:
        b = repr(data).encode()
    return int.from_bytes(hashlib.blake2b(b, digest_size=8).digest(), "little", signed=True)


def key_digest(rows):
    """Digest of a key's values from (name, type, hash) rows, order-independent."""
    if not rows:
        return 0
    h = hashlib.blake2b(digest_size=8)
    for name, typ, vh in sorted(rows):
        h.update(name.encode("utf-8", "surrogatepass") + b"\0" + str(typ).encode() + b"\0" + str(vh).encode() + b"\1")
    return int.from_bytes(h.digest(), "little", signed=True)


def path_hash(path):
    """64-bit id of a registry or file path (case-insensitive, never 0).
    Snapshots store each key and file under this id plus its parent's id and
    its own name, not the full path: half the size, and diffs join on integers."""
    h = int.from_bytes(hashlib.blake2b(path.lower().encode("utf-8", "surrogatepass"),
                                       digest_size=8).digest(), "little", signed=True)
    return h or 1


class PathResolver:
    """Turns a path id back into the full path by following parent links."""

    def __init__(self, con, table):
        self.con, self.table, self.cache = con, table, {}

    def __call__(self, ph):
        chain, prefix, cur = [], "", ph
        while cur:
            known = self.cache.get(cur)
            if known is not None:
                prefix = known
                break
            row = self.con.execute(f"SELECT parent, name FROM {self.table} WHERE ph = ?", (cur,)).fetchone()
            if row is None:
                break
            chain.append((cur, row[1]))
            cur = row[0]
        path = prefix
        for h, name in reversed(chain):
            path = path + "\\" + name if path else name
            self.cache[h] = path
        return path


def marks(text, terms):
    """Where the terms are in some registry text. * and \\ are plain characters here."""
    return wd.match_spans(text, [wd.Exact(t) if "*" in t or "?" in t else t for t in terms], paths=False)


def snippet(text, terms, width=150):
    """A one-line piece of `text` around the first hit."""
    flat = text.replace("\r", " ").replace("\n", " | ").replace("\0", " ")
    if len(flat) <= width:
        return flat
    pos = min((a for a, _ in marks(flat, terms)), default=0)
    start = max(0, pos - width // 3)
    piece = flat[start:start + width]
    return ("..." if start else "") + piece + ("..." if start + width < len(flat) else "")


# --------------------------------------------------------------------------
# Parallel walker
#
# Each worker walks a subtree depth-first. Whenever fewer tasks are waiting
# than there are workers, it hands child subtrees to the shared queue instead
# of walking them itself, so no worker sits idle while one big subtree
# (HKLM\SOFTWARE\Classes, say) is still being walked.
#
# The real registry is walked by worker PROCESSES, not threads. Measured on
# a 6-core CPU: one thread walks HKLM\SOFTWARE in 11.7 s, 12 threads take 18 s,
# because every registry call is tiny and threads spend their time fighting
# over Python's GIL. Separate processes have no shared GIL and scale.
# --------------------------------------------------------------------------

class Stats:
    def __init__(self):
        self.keys = self.values = self.skipped = 0
        self.lock = threading.Lock()

    def add(self, keys, values, skipped):
        with self.lock:
            self.keys += keys
            self.values += values
            self.skipped += skipped


def run_tasks(api, get, put, done, hungry, sink, want_values=True):
    """The worker loop shared by the thread and process runners.

    Tasks are (hive_short, subpath); None means stop. A sink gets
    sink.key(path, leaf, mtime, values) for every key, where values is a list
    of (name, data, type), empty when want_values is False.
    Returns (keys, values, skipped).

    The walk is depth-first with an explicit stack of frames
    [handle, subpath, child_names, next_index]. When other workers are
    hungry, the child handed out is taken from the SHALLOWEST frame that
    still has unvisited children, so what leaves is a big subtree, not a leaf.
    """
    n_keys = n_vals = n_skip = 0
    info, enum_key, enum_value, close, open_ = api.info, api.enum_key, api.enum_value, api.close, api.open
    key = sink.key

    def visit(h, short, prefix, sub):
        """Report one key; return its frame, or None if it cannot be read."""
        nonlocal n_keys, n_vals, n_skip
        try:
            nsub, nval, mtime = info(h)
        except OSError:
            n_skip += 1
            return None
        vals = []
        if want_values and nval:
            for i in range(nval):
                try:
                    vals.append(enum_value(h, i))
                except OSError:
                    continue
        n_keys += 1
        n_vals += len(vals)
        key(prefix + sub if sub else short, sub.rpartition("\\")[2], mtime, vals)
        names = []
        for i in range(nsub):
            try:
                names.append(enum_key(h, i))
            except OSError:
                continue
        return [h, sub, names, 0]

    def walk(h, short, sub):
        nonlocal n_skip
        prefix = short + "\\"
        frame = visit(h, short, prefix, sub)
        if frame is None:
            return
        frames = [frame]
        try:
            while frames:
                top = frames[-1]
                names = top[2]
                if top[3] >= len(names):
                    frames.pop()
                    if frames:  # the bottom frame's handle belongs to the caller
                        close(top[0])
                    continue
                if hungry():
                    for f in frames:
                        if f[3] < len(f[2]):
                            nm = f[2][f[3]]
                            f[3] += 1
                            put((short, f[1] + "\\" + nm if f[1] else nm))
                            break
                    continue
                name = names[top[3]]
                top[3] += 1
                csub = top[1] + "\\" + name if top[1] else name
                try:
                    ch = open_(top[0], name)
                except OSError:
                    n_skip += 1
                    continue
                child = visit(ch, short, prefix, csub)
                if child is None:
                    close(ch)
                else:
                    frames.append(child)
        finally:
            for f in frames[1:]:
                close(f[0])

    while True:
        item = get()
        if item is None:
            done()
            break
        short, sub = item
        try:
            try:
                h = open_(api.hive(short), sub)
            except OSError:
                n_skip += 1
                continue
            try:
                walk(h, short, sub)
            finally:
                close(h)
        finally:
            done()
    if hasattr(sink, "finish"):
        sink.finish()
    return n_keys, n_vals, n_skip


def walk_registry(api, roots, make_sink, threads=4, want_values=True):
    """Walk every root on threads in this process. Returns (sinks, Stats).
    Used with FakeRegistry in the tests; the CLI uses walk_registry_procs."""
    if threads < 1:
        raise ValueError("need at least one worker thread")  # with none, the walk would wait forever
    q = queue.Queue()
    stats = Stats()
    sinks = []
    sink_lock = threading.Lock()
    for short, sub in roots:
        api.hive(short)  # KeyError early for a bad hive
        q.put((short, sub))

    def worker():
        sink = make_sink()
        with sink_lock:
            sinks.append(sink)
        stats.add(*run_tasks(api, q.get, q.put, q.task_done,
                             lambda: q.qsize() < threads, sink, want_values))

    sys.setrecursionlimit(max(sys.getrecursionlimit(), 4000))
    pool = [threading.Thread(target=worker, daemon=True) for _ in range(threads)]
    for t in pool:
        t.start()
    q.join()
    for _ in pool:
        q.put(None)
    for t in pool:
        t.join()
    return sinks, stats


def _proc_worker(n, spec, q, pending, idle, lock, out_q, jobs, want_values):
    """Entry point of one worker process (must be top level for spawn). Any
    error is sent back as the result, so the parent never waits for a result
    that will not come."""
    try:
        _proc_work(n, spec, q, pending, idle, lock, out_q, want_values)
    except BaseException:
        import traceback
        out_q.put(("error", traceback.format_exc()))


def _proc_work(n, spec, q, pending, idle, lock, out_q, want_values):
    sys.setrecursionlimit(max(sys.getrecursionlimit(), 4000))
    api = WinRegistry()
    kind = spec[0]
    if kind == "search":
        _, terms, mode, binary = spec
        sink = SearchSink(Matcher(terms), mode, binary)
    else:
        sink = SnapSink(part_writer(spec[1][n]))

    debug = {"tasks": 0, "wait": 0.0, "start": time.perf_counter()}

    def get():
        t = time.perf_counter()
        with lock:
            idle.value += 1
        item = q.get()
        with lock:
            idle.value -= 1
            if item is not None:
                pending.value -= 1
        debug["wait"] += time.perf_counter() - t
        if item is not None:
            debug["tasks"] += 1
        return item

    def put(task):
        with lock:
            pending.value += 1
        q.put(task)

    def hungry():
        # Hand work out only when a worker is waiting and nothing is queued
        # for it. Every hand-off costs a pickle and wakes the queue's feeder
        # thread, so needless hand-offs slow the walk down.
        return idle.value > pending.value

    counts = run_tasks(api, get, put, q.task_done, hungry, sink, want_values)
    if os.environ.get("REGSEARCH_DEBUG"):
        total = time.perf_counter() - debug["start"]
        print(f"  [worker {n}] {counts[0]:,} keys, {debug['tasks']} tasks, "
              f"waited {debug['wait']:.1f} of {total:.1f} s", file=sys.stderr, flush=True)
    out_q.put((counts, sink.out if kind == "search" else None))


class Stopped(Exception):
    """The scan was told to stop."""


def walk_registry_procs(roots, spec, jobs=8, want_values=True, stop=None):
    """Walk the real registry on `jobs` worker processes, until stop is set.
    Returns (list of per-process results, Stats)."""
    if jobs < 1:
        raise ValueError("need at least one worker process")  # with none, the walk would wait forever
    import multiprocessing as mp
    ctx = mp.get_context("spawn")
    q = ctx.JoinableQueue()
    pending = ctx.RawValue("i", 0)
    idle = ctx.RawValue("i", 0)
    lock = ctx.Lock()
    out_q = ctx.Queue()
    for short, sub in roots:
        pending.value += 1
        q.put((short, sub))
    procs = [ctx.Process(target=_proc_worker, args=(n, spec, q, pending, idle, lock, out_q, jobs, want_values),
                         daemon=True) for n in range(jobs)]
    for p in procs:
        p.start()
    # Wait for the walk to finish. A worker leaves only after the walk, when
    # it is told to stop, so one that has already ended has failed, and the
    # tasks it held would never be marked done: stop instead of waiting.
    joiner = threading.Thread(target=q.join, daemon=True)
    joiner.start()
    while joiner.is_alive():
        joiner.join(0.05)
        if stop is not None and stop.is_set():
            for p in procs:
                p.terminate()
            for p in procs:
                p.join()
            raise Stopped
        if joiner.is_alive() and any(p.exitcode is not None for p in procs):
            errors = []
            try:
                while True:
                    counts, payload = out_q.get(timeout=2)
                    if counts == "error":
                        errors.append(payload)
            except queue.Empty:
                pass
            for p in procs:
                p.terminate()
            raise RuntimeError("a worker process failed:\n" + (errors[0] if errors else "it ended without a result"))
    for _ in procs:
        q.put(None)
    stats = Stats()
    results, errors = [], []
    for _ in procs:  # read results before joining, so big results cannot block
        counts, payload = out_q.get()
        if counts == "error":
            errors.append(payload)
            continue
        stats.add(*counts)
        results.append(payload)
    for p in procs:
        p.join()
    if errors:
        raise RuntimeError("a worker process failed:\n" + errors[0])
    return results, stats


# --------------------------------------------------------------------------
# Search
# --------------------------------------------------------------------------

class SearchSink:
    def __init__(self, matcher, mode, binary):
        self.m = matcher.hits
        self.mode = mode  # "keys", "names" or "data"
        self.binary = binary
        self.out = []

    def key(self, path, leaf, mtime, vals):
        m, out = self.m, self.out
        if leaf:
            hit = m(leaf)
            if hit:
                out.append(("KEY", path, None, None, hit))
        if self.mode == "keys":
            return
        data_mode = self.mode == "data"
        for name, data, typ in vals:
            if name:
                hit = m(name)
                if hit:
                    out.append(("NAME", path, name, data_text(data, typ), hit))
            if data_mode:
                text = data_text(data, typ, self.binary)
                if text:
                    hit = m(text)
                    if hit:
                        out.append(("DATA", path, name, text, hit))


def live_search(terms, roots, mode="data", binary=False, jobs=8, api=None, stop=None):
    """Scan now. With api=None the real registry is walked on `jobs` processes,
    until stop (a threading.Event) is set, which ends it with Stopped; with a
    FakeRegistry it is walked on threads in this process."""
    matcher = Matcher(terms)
    t0 = time.perf_counter()
    want_values = mode != "keys"
    if api is None:
        results, stats = walk_registry_procs(roots, ("search", matcher.terms, mode, binary), jobs, want_values, stop)
        matches = [m for r in results for m in r]
    else:
        sinks, stats = walk_registry(api, roots, lambda: SearchSink(matcher, mode, binary),
                                     threads=jobs, want_values=want_values)
        matches = [m for s in sinks for m in s.out]
    return matches, stats, time.perf_counter() - t0


def index_search(db_path, terms, roots, mode="data"):
    """Search a snapshot database. Returns (matches, meta, seconds)."""
    matcher = Matcher(terms)
    t0 = time.perf_counter()
    con = sqlite3.connect(_ro_uri(db_path), uri=True)
    try:
        meta = read_meta(con)
        if all(t.isascii() for t in matcher.terms):
            # SQLite LIKE is case-insensitive for ASCII, and runs in C.
            def cond(col):
                return "(" + " OR ".join(f"{col} LIKE ? ESCAPE '\\'" for _ in matcher.terms) + ")"
            params = ["%" + "%".join(p.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                                     for p in (t.split() if phrase(t) else [t])) + "%" for t in matcher.terms]
        else:
            con.create_function("hit", 1, lambda s: 1 if matcher.hits(s) else 0, deterministic=True)

            def cond(col):
                return f"hit({col})"
            params = []
        out = []
        res = PathResolver(con, "keys")
        for ph, parent, name in con.execute(f"SELECT ph, parent, name FROM keys WHERE {cond('name')}", params):
            if not parent:  # a root holds its full path: its name is the last part, and a whole hive has none
                name = name.rpartition("\\")[2] if "\\" in name else ""
            hit = matcher.hits(name)
            if hit:
                out.append(("KEY", res(ph), None, None, hit))
        if mode != "keys":
            for kid, name, text in con.execute(
                    f"SELECT key_id, name, text FROM vals WHERE {cond('name')}", params):
                hit = matcher.hits(name)
                if hit:
                    out.append(("NAME", res(kid), name, text, hit))
        if mode == "data":
            for kid, name, text in con.execute(
                    f"SELECT key_id, name, text FROM vals WHERE text IS NOT NULL AND {cond('text')}", params):
                hit = matcher.hits(text)
                if hit:
                    out.append(("DATA", res(kid), name, text, hit))
    finally:
        con.close()
    wanted = [root_path(*r) for r in roots]
    out = [m for m in out if any(under(m[1], w) for w in wanted)]
    return out, meta, time.perf_counter() - t0


def index_covers(meta, roots):
    have = meta.get("roots", [])
    return all(any(under(root_path(*r), h) for h in have) for r in roots)


# Lists Windows keeps for itself, where a name turns up again and again.
CLUTTER = re.compile(
    r"\\(?:installer\\(?:userdata|folders|components|features)|appmodel|packagerepository|muicache|bagmru|bags"
    r"|recentdocs|featureusage|tileproperties|userassist|appcompatflags|applicationassociationtoasts|tracing|sidebyside"
    r"|component based servicing|notifications\\data)(?:\\|$)", re.IGNORECASE)
CONTROL_SET = re.compile(r"HKLM\\SYSTEM\\ControlSet\d+(?=\\|$)", re.IGNORECASE)
KIND_ORDER = {"KEY": 0, "NAME": 1, "DATA": 2}


@functools.lru_cache(maxsize=1)
def own_sid():
    """This account's ID, the name of its hive under HKU ("" when Windows won't say)."""
    import ctypes
    import ctypes.wintypes as wt
    try:
        advapi, kernel = ctypes.WinDLL("advapi32"), ctypes.WinDLL("kernel32")
        kernel.GetCurrentProcess.restype = wt.HANDLE
        advapi.OpenProcessToken.argtypes = [wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE)]
        advapi.GetTokenInformation.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD,
                                               ctypes.POINTER(wt.DWORD)]
        advapi.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.LPWSTR)]
        kernel.CloseHandle.argtypes, kernel.LocalFree.argtypes = [wt.HANDLE], [ctypes.c_void_p]
        token, buf, n, text = wt.HANDLE(), ctypes.create_string_buffer(256), wt.DWORD(), wt.LPWSTR()
        if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 8, ctypes.byref(token)):   # TOKEN_QUERY
            return ""
        try:
            if not advapi.GetTokenInformation(token, 1, buf, len(buf), ctypes.byref(n)) or \
                    not advapi.ConvertSidToStringSidW(ctypes.c_void_p.from_buffer(buf).value, ctypes.byref(text)):
                return ""
        finally:
            kernel.CloseHandle(token)
        sid = text.value
        kernel.LocalFree(text)
        return sid
    except (AttributeError, OSError):
        return ""


def usual_path(path):
    """The name a key usually goes by, when path is another way to it: HKCU
    is also under HKU by account, and CurrentControlSet is one of the
    numbered sets."""
    hive, _, rest = path.partition("\\")
    owner, _, rest = rest.partition("\\")
    if hive.upper() == "HKU" and own_sid():
        for name, usual in ((own_sid(), "HKCU"), (own_sid() + "_Classes", "HKCU\\Software\\Classes")):
            if owner.lower() == name.lower():
                return usual + ("\\" + rest if rest else "")
    m = CONTROL_SET.match(path)
    return "HKLM\\SYSTEM\\CurrentControlSet" + path[m.end():] if m else path


def tidy(matches, terms, sort="best"):
    """Matches ready to show. A value whose name and data both match is one
    match, a key reached two ways is listed once, and matches in one key stay
    together, the key itself first. sort "best" puts the keys with the best
    match first (the very name, then its start, then part of it), "path"
    lists them alphabetically."""
    merged = {}
    for m in matches:
        kind, path, name, text, hit = m
        spot = (path.lower(), None if kind == "KEY" else (name or "").lower())
        old = merged.get(spot)
        if old:
            both = tuple(t for t in terms if t in old[4] or t in hit)
            merged[spot] = ("NAME" if "NAME" in (kind, old[0]) else kind, path, name,
                            text if kind == "DATA" else old[3], both)
        else:
            merged[spot] = m
    for path, name in [s for s in merged if s[0].startswith(("hku\\", "hklm\\system\\controlset"))]:
        usual = usual_path(path).lower()
        if usual != path and (usual, name) in merged:
            del merged[path, name]
    groups = {}

    def rank(m):
        kind, path, name, text, hit = m
        where = path.rpartition("\\")[2] if kind == "KEY" else name if kind == "NAME" else text
        low = where.lower()
        known = [c for c in map(wd.compiled, hit) if c.folder is None and not c.wild]
        fits = [wd.fit_of(where, low, c) for c in known]
        fit = sum(fits) / len(fits) if fits else wd.WORD
        if kind != "DATA":
            fit += wd.spare(where, max(map(len, hit)))
        return fit + {"KEY": 0, "NAME": 15, "DATA": 40}[kind] - 1000 * (len(hit) - 1)

    for m in merged.values():
        groups.setdefault(m[1].lower(), []).append((rank(m), m) if sort == "best" else (0, m))
    out = []
    for path, group in groups.items():
        best = min(r for r, _ in group) + (200 if sort == "best" and CLUTTER.search(path) else 0)
        group.sort(key=lambda rm: (KIND_ORDER[rm[1][0]], rm[0], (rm[1][2] or "").lower()))
        out.append((best, path.count("\\") if sort == "best" else 0, path.replace("\\", "\0"), [m for _, m in group]))
    out.sort(key=lambda g: g[:3])
    return [m for g in out for m in g[3]]


def leave_out(matches, words):
    """The matches that hold none of these words, in the key's path, the
    value's name or what it holds."""
    if not words:
        return matches
    m = Matcher(words)
    return [x for x in matches if not (m.hits(x[1]) or m.hits(x[2]) or m.hits(x[3]))]


def print_matches(matches, terms, limit):
    for kind, path, name, text, hit in matches[:limit]:
        tag = "[" + ", ".join(hit) + "]" if len(terms) > 1 else ""
        if kind == "KEY":
            print(f"KEY   {path}   {tag}".rstrip())
        elif kind == "NAME":
            extra = f" = {snippet(text, terms, 80)}" if text else ""
            print(f"NAME  {path}  ->  \"{name}\"{extra}   {tag}".rstrip())
        else:
            label = f"\"{name}\"" if name else "(Default)"
            print(f"DATA  {path}  ->  {label} = {snippet(text, terms)}   {tag}".rstrip())
    if len(matches) > limit:
        note(f"... and {len(matches) - limit:,} more. --limit 0 shows them all.")


def per_term(matches, terms):
    counts = {t: 0 for t in terms}
    for m in matches:
        for t in m[4]:
            counts[t] = counts.get(t, 0) + 1
    return counts


# --------------------------------------------------------------------------
# Snapshots
# --------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS keys(ph INTEGER PRIMARY KEY, parent INTEGER, name TEXT, mtime INTEGER, digest INTEGER);
CREATE TABLE IF NOT EXISTS vals(key_id INTEGER NOT NULL, name TEXT NOT NULL, type INTEGER, hash INTEGER, text TEXT,
                  PRIMARY KEY(key_id, name)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS files(ph INTEGER PRIMARY KEY, parent INTEGER, name TEXT, size INTEGER, mtime INTEGER,
                  kind INTEGER);
"""
# Staging tables (no keys, so inserts in any order are cheap). Rows are moved
# to the real tables sorted by id at the end, which packs the pages tightly.
STAGE = """
CREATE TABLE IF NOT EXISTS s_keys(ph INTEGER, parent INTEGER, name TEXT, mtime INTEGER, digest INTEGER);
CREATE TABLE IF NOT EXISTS s_vals(key_id INTEGER, name TEXT, type INTEGER, hash INTEGER, text TEXT);
CREATE TABLE IF NOT EXISTS s_files(ph INTEGER, parent INTEGER, name TEXT, size INTEGER, mtime INTEGER, kind INTEGER);
"""
INS_KEYS = "INSERT INTO s_keys VALUES (?,?,?,?,?)"
INS_VALS = "INSERT INTO s_vals VALUES (?,?,?,?,?)"
INS_FILES = "INSERT INTO s_files VALUES (?,?,?,?,?,?)"


class SnapSink:
    BATCH = 4000

    def __init__(self, emit):
        self.emit = emit  # emit(key_rows, value_rows)
        self.krows = []
        self.vrows = []

    def key(self, path, leaf, mtime, vals):
        ph = path_hash(path)
        parent = path_hash(path.rpartition("\\")[0]) if leaf else 0
        rows = []
        for name, data, typ in vals:
            vh = value_hash(data)
            rows.append((name, typ, vh))
            self.vrows.append((ph, name, typ, vh, data_text(data, typ)))
        self.krows.append((ph, parent, leaf or path, mtime, key_digest(rows)))
        if len(self.krows) >= self.BATCH or len(self.vrows) >= self.BATCH * 4:
            self.flush()

    def flush(self):
        if self.krows or self.vrows:
            self.emit(self.krows, self.vrows)
            self.krows, self.vrows = [], []

    def finish(self):
        self.flush()
        if hasattr(self.emit, "close"):
            self.emit.close()


class part_writer:
    """Writes one worker process's rows to its own SQLite file."""

    def __init__(self, path):
        if os.path.exists(path):
            os.remove(path)
        self.con = sqlite3.connect(path)
        self.con.executescript("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;" + STAGE)

    def __call__(self, krows, vrows):
        self.con.executemany(INS_KEYS, krows)
        self.con.executemany(INS_VALS, vrows)

    def close(self):
        self.con.commit()
        self.con.close()


def expand_folders(folders, exclude=()):
    """Expand %VARS%, drop missing ones and ones inside another listed folder."""
    out = []
    for f in folders:
        p = os.path.expandvars(f)
        if "%" in p or not os.path.isdir(p):
            continue
        out.append(os.path.normpath(os.path.abspath(p)))
    out = sorted(set(out), key=lambda p: p.lower())
    kept = []
    for p in out:
        if not any(under(p, k) for k in kept):
            kept.append(p)
    return kept


JUNCTION_TAG = 0xA0000003  # IO_REPARSE_TAG_MOUNT_POINT


def _is_link(entry):
    """A symlink or a junction. DirEntry.is_junction only exists from Python 3.12."""
    if entry.is_symlink():
        return True
    if hasattr(entry, "is_junction"):
        return entry.is_junction()
    return getattr(entry.stat(follow_symlinks=False), "st_reparse_tag", 0) == JUNCTION_TAG


def is_layers(path):
    """Is this the folder that holds the container image (see LAYERS)?"""
    return path.lower().endswith(LAYERS.lower())


def walk_files(folders, exclude=(), threads=4):
    """List every file and folder under `folders`, not following links or
    junctions and not entering LAYERS. Yields batches of (ph, parent, name,
    size, mtime_ns, kind) rows, kind 0 = file, 1 = folder, 2 = link or junction.
    4 threads list the default folders in about half the time one thread takes."""
    ex = [e.lower().rstrip("\\") for e in exclude]
    q = queue.Queue()
    out = queue.Queue(maxsize=64)
    for f in folders:
        q.put(f)

    def worker():
        batch = []
        while True:
            d = q.get()
            if d is None:
                q.task_done()
                break
            try:
                stack = [d]
                while stack:
                    cur = stack.pop()
                    try:
                        it = os.scandir(cur)
                    except OSError:
                        continue
                    parent = path_hash(cur)
                    with it:
                        for e in it:
                            try:
                                p = e.path
                                if ex:
                                    pl = p.lower()
                                    if any(pl == x or pl.startswith(x + "\\") for x in ex):
                                        continue
                                if _is_link(e):
                                    st = e.stat(follow_symlinks=False)
                                    batch.append((path_hash(p), parent, e.name, 0, st.st_mtime_ns, 2))
                                elif e.is_dir(follow_symlinks=False):
                                    batch.append((path_hash(p), parent, e.name, 0, 0, 1))
                                    if is_layers(p):
                                        continue
                                    if q.qsize() < threads:
                                        q.put(p)
                                    else:
                                        stack.append(p)
                                else:
                                    st = e.stat(follow_symlinks=False)
                                    batch.append((path_hash(p), parent, e.name, st.st_size, st.st_mtime_ns, 0))
                            except OSError:
                                continue
                            if len(batch) >= 5000:
                                out.put(batch)
                                batch = []
            finally:
                q.task_done()
        if batch:
            out.put(batch)

    pool = [threading.Thread(target=worker, daemon=True) for _ in range(threads)]
    for t in pool:
        t.start()

    def closer():
        q.join()
        for _ in pool:
            q.put(None)
        for t in pool:
            t.join()
        out.put(None)

    threading.Thread(target=closer, daemon=True).start()
    yield [(path_hash(f), 0, f, 0, 0, 1) for f in folders]
    while True:
        b = out.get()
        if b is None:
            return
        yield b


def write_snapshot(path, roots, folders, jobs=8, api=None, progress=True):
    """Build a snapshot database at `path` (written to a temp file, then renamed).
    With api=None the real registry is walked on worker processes, each into
    its own part file, while this process lists the folders; then the parts
    are merged. With a FakeRegistry everything runs in this process."""
    path = os.path.abspath(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".partial"
    if os.path.exists(tmp):
        os.remove(tmp)
    stage = path + ".stage"
    parts = [f"{path}.part{n}" for n in range(jobs)] if api is None else []
    for f in [tmp, stage] + parts:
        if os.path.exists(f):
            os.remove(f)
    con = sqlite3.connect(tmp)
    con.executescript("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF; PRAGMA cache_size=-262144;" + SCHEMA)
    # Staging lives in its own file next to the snapshot (not SQLite's temp
    # files in %TEMP%, which is one of the folders being listed).
    con.execute("ATTACH DATABASE ? AS st", (stage,))
    con.executescript("PRAGMA st.journal_mode=OFF; PRAGMA st.synchronous=OFF;"
                      + STAGE.replace("TABLE IF NOT EXISTS ", "TABLE IF NOT EXISTS st."))
    t0 = time.perf_counter()
    result = {}

    def run():
        try:
            if api is None:
                # Each process n writes to parts[n] (see _proc_worker: spec ("snap", part_path)).
                result["r"] = _walk_snap_procs(roots, parts, jobs)
            else:
                rows = []
                _, stats = walk_registry(api, roots, lambda: SnapSink(lambda k, v: rows.append((k, v))),
                                         threads=jobs)
                result["rows"] = rows
                result["r"] = stats
        except BaseException as e:  # surfaced in the main thread below
            result["e"] = e
        finally:
            result["t"] = time.perf_counter() - t0

    reg_thread = threading.Thread(target=run, daemon=True)
    reg_thread.start()

    # Files, listed here while the registry workers run.
    t1 = time.perf_counter()
    n_files = 0
    exclude = [DATA_DIR, path, tmp, stage] + parts
    for batch in walk_files(folders, exclude=exclude):
        con.executemany(INS_FILES, batch)
        n_files += len(batch)
    t_files = time.perf_counter() - t1
    if progress and folders:
        print(f"  files: {n_files:,} entries in {t_files:.1f} s", flush=True)

    reg_thread.join()
    if "e" in result:
        con.close()
        for p in parts + [tmp, stage]:
            if os.path.exists(p):
                os.remove(p)
        raise result["e"]
    stats = result["r"]
    t_reg = result["t"]
    if progress:
        print(f"  registry: {stats.keys:,} keys, {stats.values:,} values in {t_reg:.1f} s", flush=True)

    t2 = time.perf_counter()
    for krows, vrows in result.get("rows", []):
        con.executemany(INS_KEYS, krows)
        con.executemany(INS_VALS, vrows)
    for p in parts:
        con.execute("ATTACH DATABASE ? AS p", (p,))
        con.execute("INSERT INTO st.s_keys SELECT * FROM p.s_keys")
        con.execute("INSERT INTO st.s_vals SELECT * FROM p.s_vals")
        con.commit()
        con.execute("DETACH DATABASE p")
        os.remove(p)
    # OR IGNORE: a key seen twice (or, astronomically rarely, a hash clash) is kept once.
    con.execute("INSERT OR IGNORE INTO main.keys SELECT * FROM st.s_keys ORDER BY ph")
    con.execute("INSERT OR IGNORE INTO main.vals SELECT * FROM st.s_vals ORDER BY key_id, name")
    con.execute("INSERT OR IGNORE INTO main.files SELECT * FROM st.s_files ORDER BY ph")
    for r in roots:  # a root's parent is outside the snapshot, so store its full path as its name
        rp = root_path(*r)
        con.execute("UPDATE main.keys SET parent = 0, name = ? WHERE ph = ?", (rp, path_hash(rp)))
    con.commit()
    con.execute("DETACH DATABASE st")
    os.remove(stage)
    now = time.time()
    meta = {
        "version": VERSION,
        "created": now,
        "created_text": _dt.datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M:%S"),
        "computer": os.environ.get("COMPUTERNAME", ""),
        "roots": [root_path(*r) for r in roots],
        "folders": folders,
        "keys": stats.keys, "values": stats.values, "skipped": stats.skipped,
        "files": n_files,
        "seconds_registry": round(t_reg, 2), "seconds_files": round(t_files, 2),
    }
    con.executemany("INSERT INTO meta VALUES (?,?)", [(k, json.dumps(v)) for k, v in meta.items()])
    con.commit()
    con.close()
    if progress:
        print(f"  merged and indexed in {time.perf_counter() - t2:.1f} s", flush=True)
    os.replace(tmp, path)
    return meta


def _walk_snap_procs(roots, parts, jobs):
    """Like walk_registry_procs, but worker n writes to parts[n]."""
    _, stats = walk_registry_procs(roots, ("snap", parts), jobs, want_values=True)
    return stats


def read_meta(con):
    return {k: json.loads(v) for k, v in con.execute("SELECT k, v FROM meta")}


def snap_path(name):
    """A bare name like 'before' lives in the data folder as before.db.
    Anything with a folder in it is used as given. A dot in a bare name is
    part of it ('python 3.14'); one saved before that was so has no .db."""
    if os.path.dirname(name):
        return os.path.abspath(name if os.path.splitext(name)[1] else name + ".db")
    path = os.path.join(DATA_DIR, name)
    if name.lower().endswith(".db") or ("." in name and os.path.isfile(path)):
        return path
    return path + ".db"


def is_file_index(path):
    """Whether this is where filesearch keeps its index of a drive."""
    return re.fullmatch(r"files-[a-z]\.db", os.path.basename(path).lower()) is not None \
        and os.path.normcase(os.path.dirname(path)) == os.path.normcase(os.path.abspath(DATA_DIR))


def age_text(created):
    s = max(0, int(time.time() - created))
    if s < 60:
        return "less than a minute"
    if s < 3600:
        return f"{s // 60} min"
    if s < 86400:
        return f"{s // 3600} h {s % 3600 // 60} min"
    days, hours = s // 86400, s % 86400 // 3600
    return plural(days, "day") + (f" {hours} h" if hours else "")


# --------------------------------------------------------------------------
# Diff
# --------------------------------------------------------------------------

def _ro_uri(path):
    """A read-only SQLite URI for a Windows path (handles spaces, # and ?, and
    network paths). Built by hand: on Python 3.14 pathname2url turns
    \\\\server\\share into file://server/share, which SQLite refuses ("invalid
    uri authority"); file:////server/share is the form it accepts."""
    from urllib.parse import quote
    p = os.path.abspath(path).replace("\\", "/")
    if not p.startswith("/"):
        p = "/" + p  # C:/x -> /C:/x
    return "file://" + quote(p, safe="/:") + "?mode=ro"


def _pathkey(p):
    return p.lower().split("\\")


def collapse(paths):
    """Fold paths that sit inside another listed path. Returns [(path, n_inside)]."""
    out = []
    top = None
    for p in sorted(paths, key=_pathkey):
        if top is not None and p.lower().startswith(top + "\\"):
            out[-1][1] += 1
            continue
        out.append([p, 0])
        top = p.lower()
    return [(p, n) for p, n in out]


def diff_snapshots(old_path, new_path):
    """Compare two snapshot files. Returns a dict of plain lists."""
    con = sqlite3.connect(":memory:", uri=True)
    con.execute("ATTACH DATABASE ? AS a", (_ro_uri(old_path),))
    con.execute("ATTACH DATABASE ? AS b", (_ro_uri(new_path),))
    try:
        meta_a = {k: json.loads(v) for k, v in con.execute("SELECT k, v FROM a.meta")}
        meta_b = {k: json.loads(v) for k, v in con.execute("SELECT k, v FROM b.meta")}
        ra, rb = PathResolver(con, "a.keys"), PathResolver(con, "b.keys")
        fa, fb = PathResolver(con, "a.files"), PathResolver(con, "b.files")
        keys_added = [(rb(ph), n) for ph, n in con.execute(
            "SELECT bk.ph, (SELECT count(*) FROM b.vals v WHERE v.key_id = bk.ph) FROM b.keys bk "
            "WHERE NOT EXISTS (SELECT 1 FROM a.keys ak WHERE ak.ph = bk.ph)").fetchall()]
        keys_removed = [(ra(ph), n) for ph, n in con.execute(
            "SELECT ak.ph, (SELECT count(*) FROM a.vals v WHERE v.key_id = ak.ph) FROM a.keys ak "
            "WHERE NOT EXISTS (SELECT 1 FROM b.keys bk WHERE bk.ph = ak.ph)").fetchall()]
        changed = con.execute(
            "SELECT bk.ph FROM b.keys bk JOIN a.keys ak ON ak.ph = bk.ph "
            "WHERE ak.digest IS NOT bk.digest").fetchall()
        vals_added, vals_removed, vals_changed = [], [], []
        for (ph,) in changed:
            path = rb(ph)
            va = {r[0]: r[1:] for r in con.execute("SELECT name, type, hash, text FROM a.vals WHERE key_id=?", (ph,))}
            vb = {r[0]: r[1:] for r in con.execute("SELECT name, type, hash, text FROM b.vals WHERE key_id=?", (ph,))}
            for name in vb.keys() - va.keys():
                vals_added.append((path, name, vb[name][2]))
            for name in va.keys() - vb.keys():
                vals_removed.append((path, name, va[name][2]))
            for name in va.keys() & vb.keys():
                if va[name][:2] != vb[name][:2]:
                    vals_changed.append((path, name, va[name][2], vb[name][2]))
        files_added = [(fb(ph), size, kind) for ph, size, kind in con.execute(
            "SELECT ph, size, kind FROM b.files bf "
            "WHERE NOT EXISTS (SELECT 1 FROM a.files af WHERE af.ph = bf.ph)").fetchall()]
        files_removed = [(fa(ph), size, kind) for ph, size, kind in con.execute(
            "SELECT ph, size, kind FROM a.files af "
            "WHERE NOT EXISTS (SELECT 1 FROM b.files bf WHERE bf.ph = af.ph)").fetchall()]
        files_changed = [(fb(ph), old, new) for ph, old, new in con.execute(
            "SELECT bf.ph, af.size, bf.size FROM b.files bf JOIN a.files af ON af.ph = bf.ph "
            "WHERE bf.kind = 0 AND af.kind = 0 AND (af.size != bf.size OR af.mtime != bf.mtime)").fetchall()]
    finally:
        con.close()
    # Snapshots saved inside a listed folder show up in each other: leave the two files out.
    own = {os.path.normcase(os.path.abspath(p)) for p in (old_path, new_path)}

    # And one taken by an older Sonar lists what is in LAYERS, which newer ones leave out.
    inside = LAYERS.lower() + "\\"

    def not_own(rows):
        return [r for r in rows if os.path.normcase(r[0]) not in own and inside not in r[0].lower()]

    return {
        "meta_old": meta_a, "meta_new": meta_b,
        "keys_added": keys_added, "keys_removed": keys_removed,
        "vals_added": vals_added, "vals_removed": vals_removed, "vals_changed": vals_changed,
        "files_added": not_own(files_added), "files_removed": not_own(files_removed),
        "files_changed": not_own(files_changed),
    }


def filter_diff(d, grep=(), ignore=()):
    """Keep entries that mention any --grep term and none of the --ignore terms."""
    g = [t.lower() for t in grep]
    ig = [t.lower() for t in ignore]

    def keep(*fields):
        blob = "\n".join(str(f) for f in fields if f is not None).lower()
        if ig and any(t in blob for t in ig):
            return False
        return not g or any(t in blob for t in g)

    out = dict(d)
    for k in ("keys_added", "keys_removed", "vals_added", "vals_removed", "vals_changed",
              "files_added", "files_removed", "files_changed"):
        out[k] = [row for row in d[k] if keep(*row)]
    return out


def _area(path, depth):
    return "\\".join(path.split("\\")[:depth])


def _size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def diff_lines(d):
    """The lines a diff shows, as (sign, path, tail), registry and files apart,
    each in path order: what print_diff prints and the window lists."""
    lines = []
    for p, n in collapse([p for p, _ in d["keys_added"]]):
        lines.append(("+ KEY  ", p, f"   (+{n} subkeys inside)" if n else ""))
    for p, n in collapse([p for p, _ in d["keys_removed"]]):
        lines.append(("- KEY  ", p, f"   (+{n} subkeys inside)" if n else ""))
    for p, name, text in d["vals_added"]:
        lines.append(("+ VALUE", p, f"  ->  \"{name}\"" + (f" = {snippet(text, [], 100)}" if text else "")))
    for p, name, text in d["vals_removed"]:
        lines.append(("- VALUE", p, f"  ->  \"{name}\"" + (f" = {snippet(text, [], 100)}" if text else "")))
    for p, name, old, new in d["vals_changed"]:
        if old is None and new is None:
            tail = "  (data changed)"
        else:  # one side may have no text, when the value changed type (a string that became a number)
            tail = (f"  {snippet(old, [], 60) if old is not None else '(not text)'}  =>  "
                    f"{snippet(new, [], 60) if new is not None else '(not text)'}")
        lines.append(("~ VALUE", p, f"  ->  \"{name}\"" + tail))
    lines.sort(key=lambda x: (_pathkey(x[1]), x[0]))

    sizes_a = {p: (s, isdir) for p, s, isdir in d["files_added"]}
    sizes_r = {p: (s, isdir) for p, s, isdir in d["files_removed"]}
    flines = []
    for p, n in collapse([p for p, _, _ in d["files_added"]]):
        s, isdir = sizes_a[p]
        what = "DIR " if isdir == 1 else ("LINK" if isdir == 2 else "FILE")
        flines.append((f"+ {what}", p, f"   (+{n} inside)" if n else ("" if isdir else f"   {_size(s)}")))
    for p, n in collapse([p for p, _, _ in d["files_removed"]]):
        s, isdir = sizes_r[p]
        what = "DIR " if isdir == 1 else ("LINK" if isdir == 2 else "FILE")
        flines.append((f"- {what}", p, f"   (+{n} inside)" if n else ""))
    for p, old, new in d["files_changed"]:
        flines.append(("~ FILE", p, f"   {_size(old)} => {_size(new)}"))
    flines.sort(key=lambda x: (_pathkey(x[1]), x[0]))
    return lines, flines


def print_diff(d, limit=300):
    mo, mn = d["meta_old"], d["meta_new"]
    print(f"Before: {mo.get('created_text')}   After: {mn.get('created_text')}")
    if mo.get("roots") != mn.get("roots") or mo.get("folders") != mn.get("folders"):
        print("Note: these snapshots cover different keys or folders, so some lines only reflect that.")
    show = limit if limit and limit > 0 else 10 ** 9
    lines, flines = diff_lines(d)

    nva = sum(n for _, n in d["keys_added"])
    nvr = sum(n for _, n in d["keys_removed"])
    print()
    print(f"REGISTRY   keys added {len(d['keys_added'])}, removed {len(d['keys_removed'])}   |   "
          f"values added {len(d['vals_added'])}, removed {len(d['vals_removed'])}, changed {len(d['vals_changed'])}"
          f"   (plus {nva} values inside added keys, {nvr} inside removed keys)")
    areas = {}
    for p, _ in d["keys_added"] + d["keys_removed"]:
        areas[_area(p, 4)] = areas.get(_area(p, 4), 0) + 1
    for row in d["vals_added"] + d["vals_removed"] + d["vals_changed"]:
        areas[_area(row[0], 4)] = areas.get(_area(row[0], 4), 0) + 1
    if areas:
        print("  Where:")
        for a, n in sorted(areas.items(), key=lambda x: -x[1])[:12]:
            print(f"    {n:>6}  {a}")
    for sign, p, tail in lines[:show]:
        print(f"  {sign} {p}{tail}")
    if len(lines) > show:
        print(f"  ... and {len(lines) - show:,} more registry lines. --limit 0 shows them all.")

    print()
    print(f"FILES   added {len(d['files_added'])}, removed {len(d['files_removed'])}, changed {len(d['files_changed'])}")
    fareas = {}
    for p, *_ in d["files_added"] + d["files_removed"] + d["files_changed"]:
        fareas[_area(p, 5)] = fareas.get(_area(p, 5), 0) + 1
    if fareas:
        print("  Where:")
        for a, n in sorted(fareas.items(), key=lambda x: -x[1])[:12]:
            print(f"    {n:>6}  {a}")
    for sign, p, tail in flines[:show]:
        print(f"  {sign} {p}{tail}")
    if len(flines) > show:
        print(f"  ... and {len(flines) - show:,} more file lines. --limit 0 shows them all.")


def list_snapshots():
    """Every snapshot in the data folder, by name: [(name, path, meta)].
    filesearch's indexes (files-C.db) share the folder and are left out, as is
    anything that is not a snapshot."""
    out = []
    try:
        names = sorted(os.listdir(DATA_DIR), key=str.lower)
    except OSError:
        return out
    for n in names:
        base, ext = os.path.splitext(n)
        path = os.path.join(DATA_DIR, n)
        if ext.lower() != ".db":   # see snap_path
            if ext.lower() in (".log", ".json", ".tmp") or not ext or not os.path.isfile(path):
                continue
            base = n
        elif is_file_index(path):
            continue
        try:
            meta = _read_snapshot_meta(path)
        except sqlite3.Error:
            continue
        if "created" in meta:
            out.append((base, path, meta))
    return out


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------

COMMANDS = ("search", "snap", "diff", "index", "info")


def worker_count(text):
    """--jobs: a whole number, at least 1."""
    try:
        n = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a whole number: {text!r}") from None
    if n < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return n


EXAMPLES = r"""
examples:
  regsearch spandrel esrgan            keys, value names and data holding either word
  regsearch --root HKCU\Software x     look under one key only
  regsearch --index spandrel           search the saved index, in under a second
  regsearch snap before                save a snapshot, then install or uninstall something
  regsearch diff before                see what changed since that snapshot

Snapshots and the index are kept in %LOCALAPPDATA%\Sonar.
"""


def build_parser():
    p = argparse.ArgumentParser(
        prog="regsearch", epilog=EXAMPLES, formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Search the Windows registry fast, and see what an install or uninstall changed.\n"
                    "regsearch only reads the registry, it never writes to it.\n"
                    "`regsearch WORD...` is short for `regsearch search WORD...`.")
    sub = p.add_subparsers(dest="cmd", title="commands", metavar="COMMAND")
    jobs = DEFAULT_JOBS

    s = sub.add_parser("search", help="find keys, value names and data holding any of the words",
                       description="Find keys, value names and value data that hold any of the words. "
                                   "Case doesn't matter. Exit code 0 when something matched, 1 when nothing did.")
    s.add_argument("terms", nargs="+", metavar="WORD", help="a word or part of a name to look for")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--keys-only", action="store_true", help="look in key names only (fastest)")
    g.add_argument("--names", action="store_true", help="look in key and value names, not in data")
    s.add_argument("--binary", action="store_true", help="also look inside binary data (live scans only)")
    s.add_argument("--root", action="append", metavar="KEY",
                   help=r"where to look, such as HKLM\SOFTWARE\Python; repeat for more "
                        r"(default HKCU and HKLM\SOFTWARE)")
    s.add_argument("--index", action="store_true",
                   help="search the saved index instead: instant, but only as fresh as `regsearch index`")
    s.add_argument("--live", action="store_true", help=argparse.SUPPRESS)  # still accepted; live is the default
    s.add_argument("--jobs", type=worker_count, default=jobs, metavar="N",
                   help=f"worker processes (default {jobs})")
    s.add_argument("--not", dest="without", action="append", default=[], metavar="WORD",
                   help="leave out matches that also hold this; repeat for more")
    s.add_argument("--sort", choices=("best", "path"), default="best",
                   help="keys with the best match first (the default), or in order of path")
    s.add_argument("--limit", type=int, default=500, metavar="N", help="most matches to show (default 500, 0 for all)")

    for name, helptext in (("snap", "save a snapshot of the registry and the usual install folders"),
                           ("index", "save the snapshot that `search --index` reads")):
        x = sub.add_parser(name, help=helptext, description=helptext[0].upper() + helptext[1:] + ".")
        if name == "snap":
            x.add_argument("file", metavar="NAME",
                           help=r"a name like 'before' (kept in %%LOCALAPPDATA%%\Sonar) or a file path")
        x.add_argument("--root", action="append", metavar="KEY",
                       help=r"registry keys to save; repeat for more (default HKCU and HKLM\SOFTWARE)")
        x.add_argument("--folder", action="append", metavar="FOLDER", help="another folder to list; repeat for more")
        x.add_argument("--no-files", action="store_true", help="save the registry only, no folder listing")
        x.add_argument("--jobs", type=worker_count, default=jobs, metavar="N",
                       help=f"worker processes (default {jobs})")

    d = sub.add_parser("diff", help="show what changed between two snapshots, or since one",
                       description="Show the keys, values, files and folders that were added, removed or changed.")
    d.add_argument("old", metavar="BEFORE", help="the earlier snapshot")
    d.add_argument("new", nargs="?", metavar="AFTER",
                   help="the later snapshot; leave it out to take one now (saved as BEFORE-now)")
    d.add_argument("--grep", action="append", default=[], metavar="WORD",
                   help="only lines that mention this; repeat for more")
    d.add_argument("--ignore", action="append", default=[], metavar="WORD",
                   help="hide lines that mention this; repeat for more")
    d.add_argument("--limit", type=int, default=300, metavar="N", help="most lines per section (default 300, 0 for all)")
    d.add_argument("--jobs", type=worker_count, default=jobs, metavar="N", help=f"worker processes (default {jobs})")

    i = sub.add_parser("info", help="show what a snapshot holds", description="Show what a snapshot holds.")
    i.add_argument("file", nargs="?", default=INDEX_NAME, metavar="NAME", help="a snapshot (default: the index)")
    return p


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] not in COMMANDS and argv[0] not in ("-h", "--help"):
        argv.insert(0, "search")
    args = build_parser().parse_args(argv)
    if not args.cmd:
        build_parser().print_help()
        return 0
    try:
        return {"search": cmd_search, "snap": cmd_snap, "index": cmd_snap,
                "diff": cmd_diff, "info": cmd_info}[args.cmd](args)
    except KeyboardInterrupt:
        print("\nStopped.")
        return 130
    except ValueError as e:
        print(f"regsearch: {e}", file=sys.stderr)
        return 2
    except RuntimeError as e:
        print(f"regsearch: {e}", file=sys.stderr)
        return 1


def _roots(args):
    return [parse_root(r) for r in (args.root or DEFAULT_ROOTS)]


MODE_WORDS = {"keys": "key names", "names": "key and value names", "data": "names and data"}


def _read_snapshot_meta(path):
    con = sqlite3.connect(_ro_uri(path), uri=True)
    try:
        return read_meta(con)
    finally:
        con.close()


def cmd_search(args):
    args.terms = [t for t in args.terms if t.strip()]
    if not args.terms:   # an empty word is in every key
        raise SystemExit("regsearch: that word is empty. Type part of a name or of a value.")
    roots = _roots(args)
    mode = "keys" if args.keys_only else "names" if args.names else "data"
    idx = snap_path(INDEX_NAME)
    limit = args.limit if args.limit > 0 else 10 ** 9
    use_index = args.index and not args.live
    if use_index and args.binary:
        note("The index holds no binary data, so this is a live scan.")
        use_index = False
    if use_index and not os.path.exists(idx):
        note("No index yet, so this is a live scan. `regsearch index` makes one.")
        use_index = False
    if use_index and not index_covers(_read_snapshot_meta(idx), roots):
        note("The index doesn't cover that part of the registry, so this is a live scan.")
        use_index = False
    if use_index:
        matches, meta, secs = index_search(idx, args.terms, roots, mode)
        matches = tidy(leave_out(matches, args.without), args.terms, args.sort)
        print_matches(matches, args.terms, limit)
        note(f"Searched the index from {meta['created_text']} ({age_text(meta['created'])} old) in {secs:.2f} s. "
             "Leave out --index for a live scan, or run `regsearch index` to refresh it.")
    else:
        problems = check_roots(WinRegistry(), roots)
        for root, why in problems:
            note(f"regsearch: {'no such key' if why == 'missing' else 'no access to'}: {root_path(*root)}")
        bad = {root for root, _ in problems}
        roots = [r for r in roots if r not in bad]
        if not roots:
            return 2
        note(f"Searching {', '.join(root_path(*r) for r in roots)} ({MODE_WORDS[mode]})...")
        matches, stats, secs = live_search(args.terms, roots, mode, args.binary, args.jobs)
        matches = tidy(leave_out(matches, args.without), args.terms, args.sort)
        print_matches(matches, args.terms, limit)
        skipped = f" {plural(stats.skipped, 'key')} skipped (no access)." if stats.skipped else ""
        note(f"Searched {plural(stats.keys, 'key')} and {plural(stats.values, 'value')} in {secs:.1f} s.{skipped}")
    note(match_summary(matches, args.terms))
    return 0 if matches else 1


def match_summary(matches, terms):
    """'No matches.', '12 matches.', or '12 matches: python 9, esrgan 3.' for several terms."""
    if not matches:
        return "No matches."
    head = plural(len(matches), "match", "matches")
    if len(terms) < 2:
        return head + "."
    return head + ": " + ", ".join(f"{t} {n:,}" for t, n in per_term(matches, terms).items()) + "."


def _no_snapshot(name, path):
    if name == INDEX_NAME:
        return ValueError("there is no index yet. `regsearch index` makes one.")
    return ValueError(f"there is no snapshot called {name} ({path}). `regsearch snap {name}` makes one.")


def cmd_snap(args):
    roots = _roots(args)
    folders = [] if args.no_files else expand_folders(DEFAULT_FOLDERS + (args.folder or []))
    path = snap_path(INDEX_NAME if args.cmd == "index" else args.file)
    if is_file_index(path):
        raise SystemExit(f"regsearch: filesearch keeps its index in {path}. Pick another name.")
    print(f"Saving {path}")
    print(f"  registry: {', '.join(root_path(*r) for r in roots)}")
    if folders:
        print(f"  folders: {'; '.join(folders)}")
    t0 = time.perf_counter()
    meta = write_snapshot(path, roots, folders, jobs=args.jobs)
    skipped = f" {plural(meta['skipped'], 'key')} skipped (no access)." if meta["skipped"] else ""
    print(f"Done in {time.perf_counter() - t0:.1f} s, {_size(os.path.getsize(path))}.{skipped}")
    return 0


def cmd_diff(args):
    old = snap_path(args.old)
    if not os.path.exists(old):
        raise _no_snapshot(args.old, old)
    if args.new:
        new = snap_path(args.new)
        if not os.path.exists(new):
            raise _no_snapshot(args.new, new)
    else:
        meta = _read_snapshot_meta(old)
        base, ext = os.path.splitext(old)
        # In the data folder a dot is part of the name (see snap_path); elsewhere the file keeps its type.
        ours = os.path.dirname(old) == DATA_DIR and ext.lower() != ".db"
        new = old + "-now.db" if ours else base + "-now" + ext
        print(f"Taking a new snapshot to compare with: {new}")
        write_snapshot(new, [parse_root(r) for r in meta["roots"]], meta.get("folders", []), jobs=args.jobs)
    t0 = time.perf_counter()
    d = filter_diff(diff_snapshots(old, new), args.grep, args.ignore)
    print_diff(d, args.limit)
    print(f"\nCompared in {time.perf_counter() - t0:.1f} s.")
    return 0


def cmd_info(args):
    path = snap_path(args.file)
    if not os.path.exists(path):
        raise _no_snapshot(args.file, path)
    meta = _read_snapshot_meta(path)
    print(path)
    print(f"  taken {meta['created_text']} ({age_text(meta['created'])} ago), {_size(os.path.getsize(path))}")
    print(f"  registry: {', '.join(meta['roots'])}")
    print(f"  folders: {'; '.join(meta.get('folders', [])) or 'none'}")
    print(f"  {plural(meta['keys'], 'key')}, {plural(meta['values'], 'value')}, "
          f"{plural(meta['files'], 'file and folder', 'files and folders')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
