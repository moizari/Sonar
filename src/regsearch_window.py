"""The Registry tab of the Sonar window: regsearch, in the window.

Search reads the registry live on worker processes (or the saved index, when
"Use the index" is on) and lists keys, value names and data that hold any of
the words. Enter on a result opens Registry Editor at that key. Snapshots
lists what is saved in the data folder, takes new ones and compares two, or
one with now.

Nothing here writes to the registry, apart from Registry Editor's own note
of the key to open at (its LastKey setting), set just before it starts.
"""

import os
import re
import subprocess
import threading
import time
import tkinter as tk
import traceback
import winreg
from tkinter import messagebox

import filesearch_window as fw
import regsearch as rs
import words as wd

REGEDIT_KEY = r"Software\Microsoft\Windows\CurrentVersion\Applets\Regedit"
HIVES = {"HKCU": "HKEY_CURRENT_USER", "HKLM": "HKEY_LOCAL_MACHINE", "HKU": "HKEY_USERS",
         "HKCR": "HKEY_CLASSES_ROOT", "HKCC": "HKEY_CURRENT_CONFIG"}
FOLD = 5         # values shown of a key with many: the rest are behind a row that opens them
ROOT_CHOICES = [("HKCU and HKLM\\SOFTWARE", ["HKCU", r"HKLM\SOFTWARE"]), ("HKCU", ["HKCU"]), ("HKLM", ["HKLM"]),
                ("HKCU, HKLM and HKU", ["HKCU", "HKLM", "HKU"])]
MODES = [("data", "Names and data"), ("names", "Names"), ("keys", "Key names")]
WHERE = {"data": "in key names, value names and data", "names": "in key and value names", "keys": "in key names"}
START = "Type words, then press Enter."
BAD_NAME = re.compile(r'[\\/:*?"<>|]')


# --------------------------------------------------------------------------
# Registry Editor and words
# --------------------------------------------------------------------------

def regedit_path(path):
    """HKCU\\Software\\X as Registry Editor's address bar spells it."""
    hive, _, rest = path.partition("\\")
    return "Computer\\" + HIVES.get(hive.upper(), hive) + ("\\" + rest if rest else "")


def open_in_regedit(path):
    """Open Registry Editor at a key. It opens where it was last, so that is
    set first; -m opens a new window even when one is already open."""
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, REGEDIT_KEY) as k:
        winreg.SetValueEx(k, "LastKey", 0, winreg.REG_SZ, regedit_path(path))
    os.startfile("regedit.exe", arguments="-m")


def hit_text(m, terms):
    """What a match shows on its first line: the key's own name, or a value
    and what it holds."""
    kind, path, name, text, _ = m
    if kind == "KEY":
        return path.rsplit("\\", 1)[-1]
    if kind == "NAME":
        return name + (f" = {rs.snippet(text, terms, 80)}" if text else "")
    return f"{name or '(Default)'} = {rs.snippet(text, terms)}"


def hit_rows(matches):
    """The list's rows for tidied matches: each key once, then its values. A
    key that did not match itself gets a row of kind "" to head them, and
    values past the first FOLD wait in a row of kind MORE."""
    rows, i = [], 0
    while i < len(matches):
        path, j = matches[i][1], i
        while j < len(matches) and matches[j][1] == path:
            j += 1
        group = matches[i:j]
        head = group.pop(0) if group[0][0] == "KEY" else ("", path, None, None, ())
        rows.append(head)
        fold = FOLD if len(group) > FOLD + 1 else len(group)
        rows += group[:fold]
        if group[fold:]:
            rows.append(("MORE", path, None, group[fold:], ()))
        i = j
    return rows


def millions(n, word):
    return f"{n / 1e6:.1f} M {word}s" if n >= 1_000_000 else rs.plural(n, word)


def snapshot_text(name, path, meta):
    """'Taken today at 19:23, 1 h 42 min ago · 1.3 M keys, 412,906 files · 286 MB'."""
    created = meta["created"]
    if time.strftime("%Y%m%d", time.localtime(created)) == time.strftime("%Y%m%d"):
        when = f"Taken today at {time.strftime('%H:%M', time.localtime(created))}, {rs.age_text(created)} ago"
    else:
        when = f"Taken {fw.clock(created)}"
    what = f"{millions(meta.get('keys', 0), 'key')}, " + \
        (rs.plural(meta["files"], "file") if meta.get("files") else "no files")
    if name == rs.INDEX_NAME:
        return f"What “Use the index” searches · {when[0].lower() + when[1:]} · {what}"
    try:
        size = rs._size(os.path.getsize(path))
    except OSError:
        return f"{when} · {what}"
    return f"{when} · {what} · {size}"


def summary(parts, none="no changes"):
    return ", ".join(p for p in parts if p) or none


def diff_rows(d, words=()):
    """The diff view's rows: a heading for the registry and one for files,
    each followed by its lines (or a note when it has none)."""
    lines, flines = rs.diff_lines(d)

    def count(key, word, verb):
        n = len(d[key])
        return f"{rs.plural(n, word)} {verb}" if n else ""

    reg = summary([count("keys_added", "key", "added"), count("keys_removed", "key", "removed"),
                   count("vals_added", "value", "added"), count("vals_removed", "value", "removed"),
                   count("vals_changed", "value", "changed")], "" if words else "no changes")
    files = summary([f"{len(d[k]):,} {verb}" if d[k] else "" for k, verb in
                     (("files_added", "added"), ("files_removed", "removed"), ("files_changed", "changed"))],
                    "" if words else "no changes")
    none = f"Nothing here mentions “{' '.join(words)}”." if words else "Nothing changed here."
    rows = []
    mo, mn = d.get("meta_old", {}), d.get("meta_new", {})
    if mo.get("roots") != mn.get("roots") or mo.get("folders") != mn.get("folders"):
        rows.append({"note": "These snapshots cover different keys or folders, so some lines only reflect that."})
    for label, total, part, area in (("REGISTRY", reg, lines, "reg"), ("FILES", files, flines, "files")):
        rows.append({"head": True, "label": label, "sum": total})
        for sign, path, tail in part:
            tail = tail.strip().replace("->", "→").replace("=>", "→")
            rows.append({"sign": sign, "path": path, "tail": tail, "area": area,
                         "kind": {"+": "add", "-": "del"}.get(sign[0], "chg")})
        if not part:
            rows.append({"note": none})
    return rows


# --------------------------------------------------------------------------
# The lists
# --------------------------------------------------------------------------

class HitList(fw.ResultList):
    """Registry matches by key: the key's name and where it is, then the
    values in it that match, with the words marked."""

    def __init__(self, master, page):
        super().__init__(master, page)
        self.row_h, self.opened_at = int(34 * page.s), 0.0

    def spans(self, name):
        return rs.marks(name, self.terms)

    def open_fold(self):
        """Swap the chosen MORE row for the values it stands for."""
        self.items[self.sel:self.sel + 1] = self.items[self.sel][3]
        self.opened_at = time.monotonic()
        self.draw()

    def _press(self, e):
        super()._press(e)
        m = self.selected()
        if m and m[0] == "MORE" and not self.drag and self._index_at(e.y) == self.sel:
            self.open_fold()

    def _double(self, e):
        if time.monotonic() - self.opened_at > 0.6:   # else its first click opened a fold
            super()._double(e)

    def draw_row(self, i, y, right, sel):
        th, s, f, rh = self.th, self.s, self.fonts, self.row_h
        kind, path, _name, held, _hit = m = self.items[i]
        cy, pad = y + rh / 2, th["row_pad"] * s
        ink, sub = (th["text_sel"], th["sub_sel"]) if sel else (th["text"], th["sub"])
        head = kind in ("", "KEY")
        text_x = pad + (6 if head else 28) * s
        if head and i and th["rule"]:
            self.create_line(pad, y, right - pad, y, fill=th["rule"])
        label = "Show them" if kind == "MORE" else "Open in Registry Editor"
        end = self._hint(right - pad, cy, text_x, label) if sel else right - pad
        room = max(10, end - text_x)
        if kind == "MORE":
            self.create_text(text_x, cy, anchor="w", text=f"{rs.plural(len(held), 'more value')} in this key",
                             font=f["path"], fill=sub)
            return
        if not head:
            self._draw_name(text_x, cy, hit_text(m, self.terms), room, ink, small=True)
            return
        where, _, own = path.rpartition("\\")
        used = self._draw_name(text_x, cy, own, room * (0.6 if where else 1), ink, marked=kind == "KEY")
        if where and room - used > 60 * s:
            self.create_text(text_x + used + 10 * s, cy + s, anchor="w", font=f["path"], fill=sub,
                             text=fw.fit("in " + where, f["path"], room - used - 10 * s))


def draw_camera(c, x, cy, s, colour):
    w = max(1, 1.6 * s)
    fw.rounded(c, x + 3 * s, cy - 6 * s, x + 19 * s, cy + 7 * s, 2.5 * s, fill="", outline=colour, width=w)
    c.create_line(x + 8 * s, cy - 6 * s, x + 9.5 * s, cy - 8 * s, x + 12.5 * s, cy - 8 * s, x + 14 * s, cy - 6 * s,
                  fill=colour, width=w, joinstyle="round")
    c.create_oval(x + 7.8 * s, cy - 2.7 * s, x + 14.2 * s, cy + 3.7 * s, outline=colour, width=w)


class SnapList(fw.ResultList):
    """Saved snapshots, newest first. The chosen one carries its two buttons."""

    def __init__(self, master, page):
        super().__init__(master, page)
        self.page, self.row_h = page, int(62 * page.s)
        for tag, fn in (("cmp-now", lambda e: page.compare_now(self.selected()["name"])),
                        ("cmp-with", lambda e: page.compare_menu(e))):
            self.tag_bind(tag, "<Button-1>", fn)
            self.tag_bind(tag, "<Enter>", lambda e: self.configure(cursor="hand2"))
            self.tag_bind(tag, "<Leave>", lambda e: self.configure(cursor=""))

    def draw_row(self, i, y, right, sel):
        th, s, f, rh = self.th, self.s, self.fonts, self.row_h
        item = self.items[i]
        cy, pad = y + rh / 2, th["row_pad"] * s
        draw_camera(self, pad + 2 * s, cy, s, th["accent"] if sel else th["sub"])
        text_x, end = pad + 36 * s, right - pad
        if sel:
            now = fw.draw_button(self, end, cy, "Compare with now", th, s, f["button"], True, ("cmp-now",), anchor="e")
            more = fw.draw_button(self, end - now - 8 * s, cy, "Compare with…", th, s, f["button"], False,
                                  ("cmp-with",), anchor="e")
            end -= now + more + 20 * s
        room = max(10, end - text_x)
        self.create_text(text_x, cy - 9 * s, anchor="w", text=fw.fit(item["name"], f["hit"], room, keep_end=False),
                         font=f["hit"], fill=th["text_sel"] if sel else th["text"])
        self.create_text(text_x, cy + 10 * s, anchor="w", text=fw.fit(item["meta"], f["path"], room, keep_end=False),
                         font=f["path"], fill=th["sub_sel"] if sel else th["sub"])


class DiffList(fw.ResultList):
    """What changed: a heading per part, then a line per change, signed and coloured."""

    def __init__(self, master, page):
        super().__init__(master, page)
        self.row_h = int(30 * page.s)

    def selectable(self, i):
        return 0 <= i < len(self.items) and "sign" in self.items[i]

    def set_items(self, items, terms=()):
        super().set_items(items, terms)
        self.sel = next((i for i in range(len(items)) if self.selectable(i)), -1)
        self.draw()

    def step(self, delta):
        i, way = self.sel, (1 if delta > 0 else -1)
        for _ in range(abs(delta)):
            j = i + way
            while 0 <= j < len(self.items) and not self.selectable(j):
                j += way
            if not self.selectable(j):
                break
            i = j
        if i != self.sel and i >= 0:
            self.sel = i
            super().step(0)

    def draw_row(self, i, y, right, sel):
        th, s, f, rh = self.th, self.s, self.fonts, self.row_h
        r = self.items[i]
        cy, x = y + rh / 2, 12 * s
        if r.get("head"):
            if i > 0 and th["rule"]:
                self.create_line(0, y + 1, right, y + 1, fill=th["rule"])
            self.create_text(x, cy + 2 * s, anchor="w", text=r["label"], font=f["kicker"], fill=th["kicker"])
            self.create_text(x + f["kicker"].measure(r["label"]) + 10 * s, cy + 2 * s, anchor="w", text=r["sum"],
                             font=f["mono"], fill=th["sub"])
            return
        if "note" in r:
            self.create_text(x, cy, anchor="w", text=fw.fit(r["note"], f["body"], right - 2 * x, keep_end=False),
                             font=f["body"], fill=th["sub"])
            return
        self.create_text(x, cy, anchor="w", text=r["sign"].strip(), font=f["kbd"], fill=th[r["kind"]])
        x += 72 * s
        room = right - 12 * s - x
        tail_w = min(f["path"].measure(r["tail"]), room * 0.45) if r["tail"] else 0
        if tail_w:
            self.create_text(right - 12 * s, cy, anchor="e", text=fw.fit(r["tail"], f["path"], tail_w, keep_end=False),
                             font=f["path"], fill=th["sub_sel"] if sel else th["sub"])
        self.create_text(x, cy, anchor="w", text=fw.fit(r["path"], f["path"], max(10, room - tail_w - 12 * s)),
                         font=f["path"], fill=th["text_sel"] if sel else th["text"])


# --------------------------------------------------------------------------
# The parts above the lists
# --------------------------------------------------------------------------

class Switch(tk.Canvas):
    """[Search] [Snapshots], and a line on what the part does."""

    def __init__(self, page):
        super().__init__(page, bg=page.th["page"], height=int(44 * page.s), highlightthickness=0, bd=0)
        self.page = page
        self.bind("<Configure>", lambda e: self.draw())
        for tag, view in (("v-search", "search"), ("v-snaps", "snapshots")):
            self.tag_bind(tag, "<Button-1>", lambda e, v=view: page.set_view(v))
            self.tag_bind(tag, "<Enter>", lambda e: self.configure(cursor="hand2"))
            self.tag_bind(tag, "<Leave>", lambda e: self.configure(cursor=""))

    def draw(self):
        if self.winfo_width() > 1:
            self.paint(self.winfo_width())

    def paint(self, w):
        self.delete("all")
        p, th, s = self.page, self.page.th, self.page.s
        search = p.view == "search"
        fw.draw_segments(self, 20 * s, 24 * s, [("v-search", "Search", search), ("v-snaps", "Snapshots", not search)],
                         th, s, p.fonts, h=26)
        note = "Searching only reads the registry." if search else "What changed between two moments"
        self.create_text(w - 20 * s, 24 * s, anchor="e", text=note, font=p.fonts["count"], fill=th["sub"])


class SearchHeader(tk.Canvas):
    """The words to find, then how and where to look."""

    def __init__(self, page):
        th, s = page.th, page.s
        super().__init__(page, bg=th["page"], height=int(118 * s), highlightthickness=0, bd=0)
        self.page = page
        self.entry = tk.Entry(self, textvariable=page.query, font=page.fonts["entry"], bd=0, relief="flat",
                              highlightthickness=0, bg=th["field"], fg=th["text"], insertbackground=th["cursor"],
                              insertwidth=max(2, round(2 * s)), selectbackground=th["select_bg"],
                              selectforeground=th["select_text"])
        self.entry_id = self.create_window(0, 0, window=self.entry, anchor="w")
        self.bind("<Configure>", lambda e: self.draw())
        binds = [("roots", page.roots_menu), ("how", page.how_menu), ("index", lambda e: page.toggle_index()),
                 ("field", lambda e: self.entry.focus_set())]
        binds += [(f"m-{mode}", lambda e, m=mode: page.set_mode(m)) for mode, _ in MODES]
        for tag, fn in binds:
            self.tag_bind(tag, "<Button-1>", fn)
            if tag != "field":
                self.tag_bind(tag, "<Enter>", lambda e: self.configure(cursor="hand2"))
                self.tag_bind(tag, "<Leave>", lambda e: self.configure(cursor=""))

    def draw(self):
        if self.winfo_width() > 1:
            self.paint(self.winfo_width())

    def paint(self, w):
        self.delete("art")
        p, th, s, f = self.page, self.page.th, self.page.s, self.page.fonts
        P, y1, y2 = 20 * s, 8 * s, 60 * s
        cy = (y1 + y2) / 2
        fw.draw_field(self, P, y1, w - P, y2, th, s, tags=("art", "field"))
        if p.logo_small:
            self.create_image(P + 27 * s, cy, image=p.logo_small, tags=("art", "field"))
        kw = fw.keycap(self, w - P - 14 * s, cy, "Enter", f["kbd"], th, s, th["field"], anchor="e",
                       tags=("art", "field"))
        label_x = w - P - 14 * s - kw - 6 * s
        self.create_text(label_x, cy, anchor="e", text="search", font=f["count"], fill=th["sub"], tags=("art", "field"))
        x1, x2 = P + 50 * s, label_x - f["count"].measure("search") - 16 * s
        self.coords(self.entry_id, x1, cy)
        self.itemconfigure(self.entry_id, width=max(20, int(x2 - x1)),
                           height=f["entry"].metrics("linespace") + int(4 * s))
        # What to search, where, and how the words are read: on one line when they fit, else on two.
        oy, ui = 90 * s, f["ui"]
        x = fw.draw_segments(self, P, oy, [(f"m-{m}", label, m == p.mode) for m, label in MODES], th, s, f,
                             tags=("art",)) + 8 * s
        x = fw.draw_chip(self, x, oy, "In " + ROOT_CHOICES[p.roots_i][0], th, s, ui, p.roots_i != 0, "registry",
                         ("art", "roots")) + 6 * s
        how, check = dict(fw.CHOICES["how"])[p.how], "Use the index"
        check_w = 46 * s + ui.measure(check)
        if x + fw.chip_width(how, th, s, ui) + 12 * s + check_w > w - P:
            x, oy = P, 130 * s
        fw.draw_chip(self, x, oy, how, th, s, ui, p.how != "phrase", tags=("art", "how"))
        fw.draw_check(self, w - P - check_w, oy, check, p.use_index, th, s, ui, tags=("art", "index"))
        height = int(oy + 28 * s)
        if int(self.cget("height")) != height:
            self.configure(height=height)


class SnapBar(tk.Canvas):
    """A name and Take snapshot, then what a snapshot holds."""

    def __init__(self, page):
        th, s = page.th, page.s
        super().__init__(page, bg=th["page"], height=int(96 * s), highlightthickness=0, bd=0)
        self.page = page
        self.entry = tk.Entry(self, textvariable=page.snap_name, font=page.fonts["entry"], bd=0, relief="flat",
                              highlightthickness=0, bg=th["field"], fg=th["text"], insertbackground=th["cursor"],
                              insertwidth=max(2, round(2 * s)), selectbackground=th["select_bg"],
                              selectforeground=th["select_text"])
        self.entry_id = self.create_window(0, 0, window=self.entry, anchor="w")
        self.bind("<Configure>", lambda e: self.draw())
        self.tag_bind("take", "<Button-1>", lambda e: page.take())
        self.tag_bind("take", "<Enter>", lambda e: self.configure(cursor="hand2"))
        self.tag_bind("take", "<Leave>", lambda e: self.configure(cursor=""))
        self.tag_bind("field", "<Button-1>", lambda e: self.entry.focus_set())

    def draw(self):
        if self.winfo_width() > 1:
            self.paint(self.winfo_width())

    def paint(self, w):
        self.delete("art")
        th, s, f = self.page.th, self.page.s, self.page.fonts
        P, y1, y2 = 20 * s, 8 * s, 60 * s
        cy = (y1 + y2) / 2
        bw = f["button"].measure("Take snapshot") + 40 * s
        fw.rounded(self, w - P - bw, y1, w - P, y2, 12 * s, fill=th["button"], outline="", tags=("art", "take"))
        self.create_text(w - P - bw / 2, cy, text="Take snapshot", font=f["button"], fill=th["button_text"],
                         tags=("art", "take"))
        x2 = w - P - bw - 10 * s
        fw.draw_field(self, P, y1, x2, y2, th, s, tags=("art", "field"))
        self.create_text(P + 16 * s, cy, anchor="w", text="Name", font=f["count"], fill=th["sub"], tags=("art", "field"))
        ex = P + 16 * s + f["count"].measure("Name") + 12 * s
        self.coords(self.entry_id, ex, cy)
        self.itemconfigure(self.entry_id, width=max(20, int(x2 - 14 * s - ex)),
                           height=f["entry"].metrics("linespace") + int(4 * s))
        self.create_text(P, 80 * s, anchor="w", text="Saves HKCU, HKLM\\SOFTWARE and the usual install folders, in "
                         "about 20 s. Take one before an install, then compare.", font=f["body"], fill=th["body"],
                         width=w - 2 * P, tags="art")


class DiffHead(tk.Canvas):
    """Which two moments, and a box that keeps only the lines with some words."""

    def __init__(self, master, page):
        th, s = page.th, page.s
        super().__init__(master, bg=th["list_bg"], height=int(48 * s), highlightthickness=0, bd=0)
        self.page = page
        self.entry = tk.Entry(self, textvariable=page.filter, font=page.fonts["ui"], bd=0, relief="flat",
                              highlightthickness=0, bg=th["list_bg"], fg=th["text"], insertbackground=th["cursor"],
                              selectbackground=th["select_bg"], selectforeground=th["select_text"])
        self.entry_id = self.create_window(0, 0, window=self.entry, anchor="w")
        self.bind("<Configure>", lambda e: self.draw())
        self.tag_bind("filter", "<Button-1>", lambda e: self.entry.focus_set())

    def draw(self):
        if self.winfo_width() > 1:
            self.paint(self.winfo_width())

    def paint(self, w):
        self.delete("art")
        p, th, s, f = self.page, self.page.th, self.page.s, self.page.fonts
        old, new, when = p.diff_names
        cy, x = 22 * s, 12 * s
        self.create_text(x, cy, anchor="w", text=old, font=f["title"], fill=th["text"], tags="art")
        x += f["title"].measure(old) + 10 * s
        self.create_line(x, cy, x + 15 * s, cy, fill=th["accent"], width=max(1, 1.6 * s), capstyle="round", tags="art")
        self.create_line(x + 11 * s, cy - 4 * s, x + 15 * s, cy, x + 11 * s, cy + 4 * s, fill=th["accent"],
                         width=max(1, 1.6 * s), capstyle="round", joinstyle="round", tags="art")
        x += 25 * s
        self.create_text(x, cy, anchor="w", text=new, font=f["title"], fill=th["text"], tags="art")
        x += f["title"].measure(new) + 12 * s
        bw, bh = 240 * s, 32 * s
        bx = w - 12 * s - bw
        if bx > x + f["count"].measure(when) + 12 * s:
            self.create_text(x, cy, anchor="w", text=when, font=f["count"], fill=th["sub"], tags="art")
        fw.rounded(self, bx, cy - bh / 2, bx + bw, cy + bh / 2, 9 * s, fill=th["list_bg"], outline=th["kbd_line"],
                   tags=("art", "filter"))
        fx = bx + 10 * s
        self.create_line(fx, cy - 4 * s, fx + 9 * s, cy - 4 * s, fx + 5.5 * s, cy, fx + 5.5 * s, cy + 4 * s,
                         fx + 3.5 * s, cy + 3 * s, fx + 3.5 * s, cy, fx, cy - 4 * s, fill=th["sub"],
                         width=max(1, 1.3 * s), joinstyle="round", tags=("art", "filter"))
        label = "Only lines with"
        self.create_text(fx + 16 * s, cy, anchor="w", text=label, font=f["ui"], fill=th["sub"], tags=("art", "filter"))
        ex = fx + 16 * s + f["ui"].measure(label) + 8 * s
        self.coords(self.entry_id, ex, cy)
        self.itemconfigure(self.entry_id, width=max(20, int(bx + bw - 10 * s - ex)),
                           height=f["ui"].metrics("linespace") + int(2 * s))


# --------------------------------------------------------------------------
# The tab
# --------------------------------------------------------------------------

class RegistryPage(fw.Page):
    def __init__(self, app):
        super().__init__(app)
        self.th, self.s, self.fonts, self.root = app.th, app.s, app.fonts, app.root
        self.logo_small, self.logo_big = app.logo_small, app.logo_big
        th, s = self.th, self.s
        self.view, self.mode, self.roots_i, self.use_index, self.busy = "search", "data", 0, False, False
        self.how, self.stop, self.again = "phrase", None, False   # stop: set to end the scan under way; again: then search anew
        self.searched, self.diff_data, self.diff_names, self.filter_id = None, None, ("", "", ""), None
        self.query, self.snap_name, self.filter = tk.StringVar(), tk.StringVar(), tk.StringVar()
        self.filter.trace_add("write", lambda *a: self._filter_soon())
        self.bind("<Destroy>", lambda e: self.close() if e.widget is self else None, add="+")

        self.switch = Switch(self)
        self.switch.pack(fill="x", pady=(int(4 * s), 0))
        self.footer = fw.Footer(self, master=self, keys=((("Ctrl", "Shift", "C"), "copy path"),))
        self.footer.pack(side="bottom", fill="x")
        self.header = SearchHeader(self)
        self.hits_panel = fw.Panel(self, th, s)
        self.list = HitList(self.hits_panel, self)
        self.hits_panel.hold(self.list)
        self.snapbar = SnapBar(self)
        self.snaps_panel = fw.Panel(self, th, s)
        self.snaps = SnapList(self.snaps_panel, self)
        self.snaps_panel.hold(self.snaps)
        self.diff_panel = fw.Panel(self, th, s)
        box = tk.Frame(self.diff_panel, bg=th["list_bg"])
        self.diffhead = DiffHead(box, self)
        self.diffhead.pack(fill="x")
        self.diff = DiffList(box, self)
        self.diff.pack(fill="both", expand=True)
        self.diff_panel.hold(box)
        for lst in (self.list, self.snaps, self.diff):
            lst.motion = app.list.motion
        self.menu = tk.Menu(self.root, tearoff=0)
        self.set_view("search")
        self.list.show_state("start", START, self.start_body())
        self.ready_status()

    # --- what is shown ---
    def set_view(self, view):
        if view == self.view and self.header.winfo_manager() + self.snapbar.winfo_manager() + \
                self.diff_panel.winfo_manager():
            return
        for widget in (self.header, self.hits_panel, self.snapbar, self.snaps_panel, self.diff_panel):
            widget.pack_forget()
        self.view = view
        pad = dict(fill="both", expand=True, padx=int(20 * self.s))
        if view == "search":
            self.header.pack(fill="x")
            self.hits_panel.pack(**pad)
            self.ready_status()
        elif view == "snapshots":
            self.snapbar.pack(fill="x")
            self.snaps_panel.pack(**pad, pady=(int(4 * self.s), 0))
            if not self.busy:
                self.load_snaps()
        else:
            self.diff_panel.pack(**pad, pady=(int(8 * self.s), 0))
        self.switch.draw()
        self.shown()

    def shown(self):
        {"search": self.header.entry, "snapshots": self.snapbar.entry, "diff": self.diffhead.entry}[self.view].focus_set()

    def start_body(self):
        return f"Finds them {WHERE[self.mode]}. Case doesn’t matter."

    def ready_status(self):
        idx = rs.snap_path(rs.INDEX_NAME)
        try:
            when = fw.clock(rs._read_snapshot_meta(idx)["created"]) if os.path.exists(idx) else None
        except Exception:
            when = None
        if self.use_index:
            self.footer.set_status(f"Searching the index from {when}." if when else
                                   "No index yet, so searches are live. Take a snapshot named index to make one.")
        else:
            self.footer.set_status(f"Live scan. The index is from {when}." if when else "Live scan.")

    # --- the options ---
    def set_mode(self, mode):
        self.mode = mode
        self.option_changed()

    def set_roots(self, i):
        self.roots_i = i
        self.option_changed()

    def set_how(self, how):
        self.how = how
        self.option_changed()

    def toggle_index(self):
        self.use_index = not self.use_index
        self.ready_status()
        self.option_changed()

    def option_changed(self):
        """What is listed was found the old way: search again, if there was a search."""
        self.header.draw()
        if self.list.state == "start":
            self.list.show_state("start", START, self.start_body())
        elif self.asked() != self.searched and self.asked()[0]:
            self.search()

    def choices(self, e, items, chosen, pick):
        self.menu.delete(0, "end")
        for value, label in items:
            self.menu.add_command(label=("✓  " if value == chosen else "     ") + label,
                                  command=lambda v=value: pick(v))
        self.popup(e)

    def roots_menu(self, e):
        self.choices(e, [(i, label) for i, (label, _) in enumerate(ROOT_CHOICES)], self.roots_i, self.set_roots)

    def how_menu(self, e):
        self.choices(e, fw.CHOICES["how"], self.how, self.set_how)

    def popup(self, e):
        try:
            self.menu.tk_popup(e.x_root, e.y_root)
        finally:
            self.menu.grab_release()

    # --- work on a thread ---
    def run_job(self, work, done):
        self.busy = True

        def go():
            try:
                result, err = work(), None
            except Exception as e:
                result, err = None, e
                if not isinstance(e, rs.Stopped):
                    fw._log_error(traceback.format_exc())
            self.app.post(lambda: self._finish(done, result, err))

        threading.Thread(target=go, daemon=True).start()

    def _finish(self, done, result, err):
        self.busy = False
        if not self.app.closed:
            done(result, err)

    # --- searching ---
    def asked(self):
        return self.query.get().strip(), self.how, self.mode, self.roots_i, self.use_index

    def stop_scan(self):
        if self.stop is not None:
            self.stop.set()

    def search(self):
        q = wd.read_query(self.query.get(), self.how, exts=False)
        if not q.terms:
            self.list.show_state("start", START, self.start_body())
            return
        if self.stop is not None:       # a scan is under way for something else: end it, then do this
            self.again = True
            self.stop.set()
            return
        if self.busy:
            self.footer.set_status("Wait for this one to finish.", "info")
            return
        self.searched = self.asked()
        roots = [rs.parse_root(r) for r in ROOT_CHOICES[self.roots_i][1]]
        mode, idx = self.mode, rs.snap_path(rs.INDEX_NAME)
        use_index = self.use_index and os.path.exists(idx) and rs.index_covers(rs._read_snapshot_meta(idx), roots)

        def ready(matches):
            """In the order to show them, on the working thread."""
            matches = rs.tidy(rs.leave_out(matches, q.without), q.terms)
            if q.every and len(q.terms) > 1:
                matches = [m for m in matches if len(m[4]) == len(q.terms)]
            return matches, hit_rows(matches)

        if use_index:
            self.list.show_state("loading", "Searching the index", "")
            self.footer.set_status("Reading the index")

            def work():
                matches, meta, secs = rs.index_search(idx, q.terms, roots, mode)
                return "index", *ready(matches), meta, secs
        else:
            stop = self.stop = threading.Event()
            self.list.show_state("loading", "Scanning " + ROOT_CHOICES[self.roots_i][0],
                                 "Every key and value in one pass, a few seconds.", "Stop", self.stop_scan)
            self.footer.set_status(f"Scanning on {rs.DEFAULT_JOBS} workers")

            def work():
                problems = rs.check_roots(rs.WinRegistry(), roots)
                ok = [r for r in roots if r not in {root for root, _ in problems}]
                if not ok:
                    return "none", [], [], None, 0.0
                matches, stats, secs = rs.live_search(q.terms, ok, mode, False, rs.DEFAULT_JOBS, stop=stop)
                return "live", *ready(matches), stats, secs

        self.header.draw()
        self.run_job(work, lambda r, err: self.searched_done(q, r, err))

    def searched_done(self, q, r, err):
        self.stop = None
        if self.again:
            self.again = False
            self.search()
            return
        if err is not None:
            self.searched = None        # Enter tries again
            if isinstance(err, rs.Stopped):
                self.list.show_state("start", "Stopped.", "Press Enter to search again.")
                self.ready_status()
                return
            self.list.show_state("error", "The search stopped with an error.", str(err))
            self.footer.set_status("Search stopped", "warn")
            return
        how, matches, rows, info, secs = r
        if how == "live":
            took = f"Searched {millions(info.keys, 'key')} in {secs:.1f} s"
        elif how == "index":
            took = f"Searched the index from {fw.clock(info['created'])} in {secs:.2f} s"
        else:
            took = "Nothing to search there"
        if not matches:
            self.list.show_state("nothing", f"No echo for “{self.searched[0]}”.", *self.nothing_hint(q))
            self.footer.set_status(took)
            return
        self.list.set_items(rows, q.terms)
        text = rs.plural(len(matches), "match", "matches")
        if len(q.terms) > 1 and not q.every:
            text += ": " + ", ".join(f"{t} {n:,}" for t, n in rs.per_term(matches, q.terms).items())
        self.footer.set_status(f"{text} · {secs:.1f} s", "ok")

    def nothing_hint(self, q):
        """What to try when nothing matched, and the button that does it."""
        if self.how != "any" and (len(q.terms) > 1 or " " in q.terms[0]):
            return "Not together, that is. Any one of the words?", "Match any word", lambda: self.set_how("any")
        if self.mode != "data":
            return f"You are looking {WHERE[self.mode]} only.", "Look in names and data", lambda: self.set_mode("data")
        if self.roots_i != len(ROOT_CHOICES) - 1:
            return "Try fewer letters, or look in more of the registry.", "Look in HKU too", \
                lambda: self.set_roots(len(ROOT_CHOICES) - 1)
        return "Try fewer letters, or check the spelling.", None, None

    # --- snapshots ---
    def load_snaps(self, select=None):
        snaps = sorted(rs.list_snapshots(), key=lambda x: -x[2]["created"])
        items = [{"name": n, "path": p, "info": m, "meta": snapshot_text(n, p, m)} for n, p, m in snaps]
        if items:
            self.snaps.set_items(items)
            names = [i["name"] for i in items]
            if select in names:
                self.snaps.sel = names.index(select)
                self.snaps.draw()
        else:
            self.snaps.show_state("start", "No snapshots yet.", "Take one before an install, then compare it with now.")
        where = rs.DATA_DIR
        local = os.environ.get("LOCALAPPDATA", "")
        if local and where.lower().startswith(local.lower()):
            where = "%LOCALAPPDATA%" + where[len(local):]
        self.footer.set_status(f"{rs.plural(len(items), 'snapshot')} in {where}")

    def snapshot(self, name):
        for n, p, m in rs.list_snapshots():
            if n == name:
                return p, m
        return None, None

    def take(self, name=None):
        name = (name if name is not None else self.snap_name.get()).strip()
        if not name:
            self.footer.set_status("Give the snapshot a name first.", "warn")
            return
        if BAD_NAME.search(name):
            self.footer.set_status('A snapshot name can\'t hold \\ / : * ? " < > |', "warn")
            return
        if self.busy:
            self.footer.set_status("Wait for this one to finish.", "info")
            return
        path = rs.snap_path(name)
        if os.path.exists(path) and not messagebox.askyesno("Sonar", f"Take the snapshot {name} again? The one "
                                                                     "saved now is replaced.", parent=self.root):
            return
        roots = [rs.parse_root(r) for r in rs.DEFAULT_ROOTS]
        folders = rs.expand_folders(rs.DEFAULT_FOLDERS)
        self.snaps.show_state("loading", f"Taking the snapshot {name}", "About 20 s.")
        self.footer.set_status("Taking a snapshot")
        t0 = time.time()

        def done(r, err):
            if err is not None:
                self.snaps.show_state("error", "The snapshot stopped with an error.", str(err))
                self.footer.set_status("Snapshot stopped", "warn")
                return
            self.snap_name.set("")
            self.load_snaps(select=name)
            self.footer.set_status(f"Saved {name} in {time.time() - t0:.0f} s", "ok")

        self.run_job(lambda: rs.write_snapshot(path, roots, folders, jobs=rs.DEFAULT_JOBS, progress=False), done)

    def compare(self, a, b):
        """Compare two saved snapshots, the older one first."""
        if self.busy:
            return
        (pa, ma), (pb, mb) = self.snapshot(a), self.snapshot(b)
        if pa is None or pb is None:
            return
        if ma["created"] > mb["created"]:
            (a, pa, ma), (b, pb, mb) = (b, pb, mb), (a, pa, ma)
        self.snaps.show_state("loading", f"Comparing {a} and {b}", "")
        self.footer.set_status("Comparing")
        t0 = time.time()
        self.run_job(lambda: rs.diff_snapshots(pa, pb),
                     lambda d, err: self.show_diff(a, b, ma, mb, d, err, time.time() - t0))

    def compare_now(self, name):
        """Take a new snapshot (kept as NAME-now) and compare NAME with it."""
        if self.busy:
            return
        path, meta = self.snapshot(name)
        if path is None:
            return
        now = name + "-now"
        new = rs.snap_path(now)
        roots = [rs.parse_root(r) for r in meta["roots"]]
        folders = meta.get("folders", [])
        self.snaps.show_state("loading", "Taking a snapshot to compare with", f"About 20 s. It is kept as {now}.")
        self.footer.set_status("Taking a snapshot")
        t0 = time.time()

        def work():
            rs.write_snapshot(new, roots, folders, jobs=rs.DEFAULT_JOBS, progress=False)
            return rs.diff_snapshots(path, new), rs._read_snapshot_meta(new)

        def done(r, err):
            d, mn = r if r else (None, None)
            self.show_diff(name, "now", meta, mn, d, err, time.time() - t0)

        self.run_job(work, done)

    def compare_menu(self, e):
        chosen = self.snaps.selected()
        if not chosen:
            return
        self.menu.delete(0, "end")
        others = [i["name"] for i in self.snaps.items if i["name"] != chosen["name"]]
        if not others:
            self.menu.add_command(label="No other snapshot yet", state="disabled")
        for name in others:
            self.menu.add_command(label=name, command=lambda n=name: self.compare(chosen["name"], n))
        self.popup(e)

    def show_diff(self, old, new, mo, mn, d, err, seconds):
        if err is not None:
            self.load_snaps()
            self.snaps.show_state("error", "The comparison stopped with an error.", str(err))
            self.footer.set_status("Comparison stopped", "warn")
            return
        self.diff_data = d
        self.diff_names = (old, new, f"{fw.clock(mo['created'])} to {fw.clock(mn['created'])}")
        self.set_view("diff")
        self.filter.set("")
        self.apply_filter()
        self.diffhead.draw()
        self.footer.set_status(f"Compared in {seconds:.1f} s", "ok")

    def _filter_soon(self):
        if self.filter_id:
            self.root.after_cancel(self.filter_id)
        self.filter_id = self.root.after(150, self.apply_filter)

    def apply_filter(self):
        if self.filter_id:
            self.root.after_cancel(self.filter_id)
        self.filter_id = None
        if self.diff_data is None:
            return
        words = self.filter.get().split()
        d = rs.filter_diff(self.diff_data, words) if words else self.diff_data
        self.diff.set_items(diff_rows(d, words))

    # --- acting on the chosen row ---
    def open_selected(self, _run=False):
        if self.view == "snapshots":
            item = self.snaps.selected()
            if item:
                self.compare_now(item["name"])
            return
        if self.view == "diff":
            row = self.diff.selected()
            if not row or "sign" not in row:
                return
            if row["area"] == "files":
                try:
                    subprocess.Popen(f'explorer /select,"{row["path"]}"')
                except OSError as e:
                    self.footer.set_status(f"Could not show it: {e.strerror or e}", "warn")
                return
            path = row["path"]
        else:
            m = self.list.selected()
            if not m:
                return
            if m[0] == "MORE":
                self.list.open_fold()
                return
            path = m[1]
        try:
            open_in_regedit(path)
            self.footer.set_status("Opened Registry Editor at ", "ok", tail=path)
        except OSError as e:
            why = "the Windows prompt was declined" if getattr(e, "winerror", None) == 1223 else (e.strerror or str(e))
            self.footer.set_status(f"Registry Editor didn't open: {why}.", "warn")

    def chosen_path(self):
        if self.view == "search":
            m = self.list.selected()
            return m[1] if m else None
        if self.view == "diff":
            row = self.diff.selected()
            return row.get("path") if row else None
        item = self.snaps.selected()
        return item["path"] if item else None

    def copy_path(self, text=None):
        text = text or self.chosen_path()
        if text:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.footer.set_status("Copied ", "ok", tail=text)

    def menu_at(self, e):
        self.menu.delete(0, "end")
        if self.view == "search":
            m = self.list.selected()
            self.menu.add_command(label="Open in Registry Editor", accelerator="Enter", command=self.open_selected)
            self.menu.add_command(label="Copy key path", accelerator="Ctrl+Shift+C", command=self.copy_path)
            if m and m[0] in ("NAME", "DATA") and m[3]:
                self.menu.add_command(label="Copy value", command=lambda: self.copy_path(m[3]))
        elif self.view == "snapshots":
            item = self.snaps.selected()
            self.menu.add_command(label="Compare with now", accelerator="Enter",
                                  command=lambda: self.compare_now(item["name"]))
            self.menu.add_command(label="Take it again", command=lambda: self.take(item["name"]))
        else:
            self.menu.add_command(label="Open", accelerator="Enter", command=self.open_selected)
            self.menu.add_command(label="Copy path", accelerator="Ctrl+Shift+C", command=self.copy_path)
        self.popup(e)

    # --- keys ---
    def key(self, name):
        lst = {"search": self.list, "snapshots": self.snaps, "diff": self.diff}[self.view]
        steps = {"down": 1, "up": -1, "pgdn": lst.page(), "pgup": -lst.page(), "top": -len(lst.items),
                 "bottom": len(lst.items)}
        if name in steps:
            lst.step(steps[name])
        elif name == "copy":
            self.copy_path()
        elif name in ("open", "run"):
            if self.view == "search" and (self.asked() != self.searched or not self.list.items):
                self.search()
            elif self.view == "snapshots" and self.root.focus_get() is self.snapbar.entry and \
                    self.snap_name.get().strip():
                self.take()
            else:
                self.open_selected()
        elif name == "escape":
            if self.view == "diff":
                self.set_view("snapshots")
            elif self.view == "search" and self.stop is not None:
                self.stop_scan()
            elif self.view == "search" and self.query.get():
                self.query.set("")
            elif self.view == "snapshots" and self.snap_name.get():
                self.snap_name.set("")
            else:
                self.app.ask_close()

    def close(self):
        self.stop_scan()
        for lst in (self.list, self.snaps, self.diff):
            lst.stop_anim()
        if self.filter_id:
            self.root.after_cancel(self.filter_id)
            self.filter_id = None
