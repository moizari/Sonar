"""The Clean room tab of the Sonar window: cleanroom, in the window.

Type a command and press Record. Windows asks for admin rights once (for
the shadow copy and the trace), then the command runs in a console inside
this tab, as you, and you can answer its questions there. When it ends the
tab shows what it changed, and from there Undo puts it all back (after
listing every step) or Keep changes deletes the shadow copy.

Every step is cleanroom's own: record(), build_plan(), run_undo(),
run_accept() and verify_session(). This file only shows them.
"""

import ctypes
import os
import subprocess
import threading
import time
import tkinter as tk
import traceback
from tkinter import filedialog, messagebox

import cleanroom as cr
import console
import filesearch as fs
import filesearch_window as fw
import regsearch as rs

LEFTOVER_PLACES = "pip and uv caches, %TEMP%, Python folders"


def split_command(text):
    """A command line split the way Windows programs read theirs."""
    if not text.strip():
        return []
    shell32 = ctypes.WinDLL("shell32")
    shell32.CommandLineToArgvW.restype = ctypes.POINTER(ctypes.c_wchar_p)
    shell32.CommandLineToArgvW.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
    n = ctypes.c_int()
    # The first word is read by the rules for a program's name, which keep
    # backslashes as they are; a placeholder takes that place.
    argv = shell32.CommandLineToArgvW("x " + text, ctypes.byref(n))
    try:
        return [argv[i] for i in range(1, n.value)]
    finally:
        ctypes.windll.kernel32.LocalFree(argv)


def command_text(cmd):
    return subprocess.list2cmdline(cmd)


def chip_of(session):
    """The label on a session, and how it is drawn: warn, done or plain."""
    state, gone = session.get("state"), session.get("shadows_deleted")
    if state in ("recorded", "partly undone") and not gone:
        return "holds a shadow copy", "warn"
    if state == "undone":
        return "undone", "done"
    if state == "accepted":
        return "kept", "plain"
    if state == "partly undone":
        return "partly undone", "warn"
    return "no shadow copy", "plain"


def undoable(session):
    return session.get("state") in ("recorded", "partly undone") and not session.get("shadows_deleted")


def when_text(t):
    """'today 19:40', 'yesterday 22:05' or '3 Dec 18:12'."""
    day = time.strftime("%Y%m%d", time.localtime(t))
    if day == time.strftime("%Y%m%d"):
        return "today " + time.strftime("%H:%M", time.localtime(t))
    if day == time.strftime("%Y%m%d", time.localtime(time.time() - 86400)):
        return "yesterday " + time.strftime("%H:%M", time.localtime(t))
    return time.strftime("%d %b %H:%M", time.localtime(t)).lstrip("0")


def session_meta(s):
    """'Recorded today at 19:40 · finished in 14.2 s, exit code 0 · in C:\\Users\\moiza'."""
    when = when_text(s["started"])
    day, _, clock = when.rpartition(" ")
    parts = [f"Recorded {day} at {clock}"]
    if s.get("aborted"):
        parts.append("cut short when the window closed")
    elif s.get("ended"):
        code = s.get("exit_code")
        ran = s.get("ran")   # older sessions lack it: their start was before the prompt and the shadow copy
        ran = s["ended"] - s["started"] if ran is None else ran
        parts.append(f"ran {ran:.1f} s, exit code {'unknown' if code is None else code}")
    parts.append(f"in {s['cwd']}")
    return " · ".join(parts)


def list_meta(s):
    reg = len(s["registry"])
    return (f"{when_text(s['started'])[0].upper()}{when_text(s['started'])[1:]} · "
            f"{rs.plural(len(s['files']), 'file change')}, "
            f"{rs.plural(reg, 'registry change') if reg else 'no registry changes'}")


def change_items(session):
    """What a session changed, as rows for the list: cleanroom's own rows
    (change_rows), named in words, then what can't be undone."""
    dirs = {c["path"].lower() for c in session["files"] if c.get("dir")}
    out = []
    for sign, path, tail in cr.change_rows(session)[1]:
        if sign in ("+", "-", "~"):
            noun = "folder" if path.lower() in dirs else "file"
            tail = tail.strip().strip("()").strip()
            out.append({"sign": f"{sign} {noun}", "path": path, "tail": tail, "kind": KIND[sign], "file": path})
        else:
            word, noun = sign.split()
            value = tail.strip()
            if value.startswith("->"):
                value = value[2:].strip()
            shown = path + (f"  →  {value}" if value else "")
            out.append({"sign": f"{word} {noun.lower()}", "path": shown, "tail": "", "kind": KIND[word],
                        "key": path})
    for u in session.get("unsupported") or []:
        out.append({"sign": "can’t undo", "path": u["path"], "tail": u["reason"], "kind": "del", "warn": True})
    return out


KIND = {"+": "add", "-": "del", "~": "chg"}


def step_items(steps):
    out = []
    for s in steps:
        verb, what, changed, note = cr.step_parts(s)
        what = what.replace("  ->  ", "  →  ")
        kind = "del" if verb.startswith(("remove", "delete")) else ("add" if verb.startswith("recreate") else "chg")
        out.append({"sign": verb, "path": what, "tail": note or ("changed since" if changed else ""),
                    "kind": kind, "warn": changed or bool(note), "file": s.get("path"), "key": s.get("key")})
    return out


def tallies(session):
    """Two short lines for the chips over the list: files, then registry."""
    files, reg = session["files"], session["registry"]

    def n(change, dirs):
        return len([c for c in files if c["change"] == change and bool(c.get("dir")) == dirs])

    parts = []
    for change, word in (("created", "created"), ("modified", "changed"), ("deleted", "deleted")):
        folders, plain = n(change, True), n(change, False)
        if folders:
            parts.append(f"{rs.plural(folders, 'folder')} {word}")
        if plain:
            parts.append(f"{rs.plural(plain, 'file')} {word}")
    counts = {}
    for c in reg:
        counts[c["change"]] = counts.get(c["change"], 0) + 1
    rparts = []
    for change, k in sorted(counts.items()):
        noun, verb = change.split(" ", 1)
        rparts.append(f"{rs.plural(k, noun)} {verb}")
    return [("Files", ", ".join(parts) or "no changes"), ("Registry", ", ".join(rparts) or "no changes")]


# --------------------------------------------------------------------------
# The lists
# --------------------------------------------------------------------------

def draw_room(c, cx, top, th, s):
    """The empty tab's picture: a door with the undo arrow over it."""
    w, h = 54 * s, 62 * s
    x1, y1 = cx - w / 2, top + 4 * s
    fw.rounded(c, x1, y1, x1 + w, y1 + h, 6 * s, fill="", outline=th["ring"], width=max(1, 2 * s))
    c.create_oval(x1 + w - 16 * s, y1 + h / 2 - 2 * s, x1 + w - 11 * s, y1 + h / 2 + 3 * s, fill=th["accent"],
                  outline="")
    fw.draw_tab_icon(c, "cleanroom", cx - 16 * s, y1 + 14 * s, 1.9 * s, th["accent"])


def draw_tick(c, cx, top, th, s):
    r = 24 * s
    c.create_oval(cx - r, top, cx + r, top + 2 * r, fill=th["accent"], outline="")
    c.create_line(cx - 10 * s, top + r + 1 * s, cx - 3 * s, top + r + 8 * s, cx + 11 * s, top + r - 7 * s,
                  fill=th["button_text"] if th["dark"] else "#FFFFFF", width=max(2, 3.5 * s), capstyle="round",
                  joinstyle="round")


class SessionList(fw.ResultList):
    """Every recorded session, newest first, with what it still holds."""

    def __init__(self, master, page):
        super().__init__(master, page)
        self.page, self.row_h, self.kicker = page, int(60 * page.s), None

    def show_state(self, state, title="", body="", action_label=None, action=None, kicker=None):
        self.kicker = kicker
        super().show_state(state, title, body, action_label, action)

    def _art(self):
        th, s = self.th, self.s
        if self.kicker:
            return 14, lambda cx, top, t, m: self.create_text(cx, top + 7 * s, text=self.kicker,
                                                              font=self.fonts["kicker"], fill=th["kicker"])
        if self.state == "start":
            return 70, lambda cx, top, t, m: draw_room(self, cx, top, th, s)
        return super()._art()

    def draw_row(self, i, y, right, sel):
        th, s, f, rh = self.th, self.s, self.fonts, self.row_h
        item = self.items[i]
        cy, pad = y + rh / 2, th["row_pad"] * s
        end = right - pad
        end -= draw_chip(self, end, cy, item["chip"], item["kind"], th, s, f) + 14 * s
        room = max(10, end - pad)
        self.create_text(pad, cy - 9 * s, anchor="w", text=fw.fit(item["cmd"], f["term"], room, keep_end=False),
                         font=f["term"], fill=th["text_sel"] if sel else th["text"])
        self.create_text(pad, cy + 11 * s, anchor="w", text=fw.fit(item["meta"], f["mono"], room, keep_end=False),
                         font=f["mono"], fill=th["sub_sel"] if sel else th["sub"])


def draw_chip(c, x2, cy, text, kind, th, s, f, tags=()):
    """A session's state as a small pill ending at x2. Returns its width."""
    w, h = f["kbd"].measure(text) + 20 * s, 22 * s
    fg = {"warn": th["warn"], "done": th["button_text"]}.get(kind, th["sub"])
    line = {"warn": th["warn"], "done": th["accent"]}.get(kind, th["kbd_line"])
    fill = th["accent"] if kind == "done" else ""
    if kind == "done" and not th["dark"]:
        fill, line, fg = th["button"], th["button"], th["button_text"]
    fw.rounded(c, x2 - w, cy - h / 2, x2, cy + h / 2, h / 2, fill=fill, outline=line, width=max(1, s), tags=tags)
    c.create_text(x2 - w / 2, cy, text=text, font=f["kbd"], fill=fg, tags=tags)
    return w


class ChangeList(fw.ResultList):
    """What a session changed, or the steps an undo runs: a word for what
    happens, the path, and a note at the end. Also the finished undo."""

    def __init__(self, master, page):
        super().__init__(master, page)
        self.page, self.row_h, self.checks, self.buttons = page, int(30 * page.s), [], []
        self.tag_bind("done-btn", "<Button-1>", self._done_pressed)
        self.tag_bind("done-btn", "<Enter>", lambda e: self.configure(cursor="hand2"))
        self.tag_bind("done-btn", "<Leave>", lambda e: self.configure(cursor=""))

    def show_done(self, title, body, checks, buttons):
        self.checks, self.buttons = checks, buttons
        self.show_state("done", title, body)

    def draw_row(self, i, y, right, sel):
        th, s, f, rh = self.th, self.s, self.fonts, self.row_h
        r = self.items[i]
        cy, x = y + rh / 2, 12 * s
        self.create_text(x, cy, anchor="w", text=r["sign"], font=f["kbd"], fill=th[r["kind"]])
        x += 116 * s
        room = right - 12 * s - x
        tail = r.get("tail") or ""
        tail_w = min(f["path"].measure(tail), room * 0.4) if tail else 0
        if tail_w:
            colour = th["warn"] if r.get("warn") else (th["sub_sel"] if sel else th["sub"])
            self.create_text(right - 12 * s, cy, anchor="e", text=fw.fit(tail, f["path"], tail_w, keep_end=False),
                             font=f["path"], fill=colour)
        self.create_text(x, cy, anchor="w", text=fw.fit(r["path"], f["path"], max(10, room - tail_w - 12 * s)),
                         font=f["path"], fill=th["text_sel"] if sel else th["text"])

    def _draw_state(self, w, h):
        if self.state != "done":
            super()._draw_state(w, h)
            return
        th, s, f = self.th, self.s, self.fonts
        width = max(160 * s, min(460 * s, w - 48 * s))
        x1 = w / 2 - width / 2
        lines = [(f["title"], th["text"], self.title)] + ([(f["body"], th["body"], self.body)] if self.body else [])
        total = 48 * s + 14 * s + sum(fn.metrics("linespace") + 6 * s for fn, _, _ in lines) + \
            len(self.checks) * (f["body"].metrics("linespace") * 2 + 8 * s) + (50 * s if self.buttons else 0)
        y = max(8 * s, (h - total) / 2)
        draw_tick(self, w / 2, y, th, s)
        y += 62 * s
        for font, colour, text in lines:
            item = self.create_text(w / 2, y, anchor="n", text=text, font=font, fill=colour, width=width,
                                    justify="center")
            y = self.bbox(item)[3] + 6 * s
        y += 8 * s
        for text in self.checks:
            self.create_text(x1, y, anchor="nw", text="✓", font=f["ui_on"], fill=th["accent"])
            item = self.create_text(x1 + 20 * s, y, anchor="nw", text=text, font=f["body"], fill=th["body"],
                                    width=width - 20 * s)
            y = self.bbox(item)[3] + 8 * s
        if self.buttons:
            y += 18 * s
            widths = [f["button"].measure(label) + 28 * s for label, _ in self.buttons]
            x = w / 2 - (sum(widths) + 8 * s * (len(widths) - 1)) / 2
            for (label, _fn), bw in zip(self.buttons, widths):
                tag = f"done-{label}"
                fw.draw_button(self, x, y, label, th, s, f["button"], False, ("done-btn", tag))
                x += bw + 8 * s

    def _done_pressed(self, _e):
        tags = self.gettags("current")
        for label, fn in self.buttons:
            if f"done-{label}" in tags:
                fn()
                return


# --------------------------------------------------------------------------
# The console
# --------------------------------------------------------------------------

PASS_KEYS = {"Control-Tab", "Control-Shift-Tab", "Control-Key-1", "Control-Key-2", "Control-Key-3"}


class Console(fw.Sheet):
    """The recorded command's console, drawn from a console.Screen. Keys
    typed here go to the command; Ctrl+V pastes."""

    def __init__(self, master, page):
        th, s = page.th, page.s
        super().__init__(master, bg=th["page"], highlightthickness=0, bd=0, takefocus=1)
        self.page, self.th, self.s, self.font = page, th, s, page.fonts["term"]
        self.cw, self.ch = max(1, self.font.measure("M")), max(1, self.font.metrics("linespace"))
        self.pad = 12 * s
        self.screen, self.lock, self.pty, self.pending, self.back = console.Screen(100, 24), threading.Lock(), \
            None, False, 0
        self.live = False
        self.bind("<Configure>", lambda e: self._resize(e.width, e.height))
        self.bind("<Key>", self._key)
        self.bind("<Control-v>", self._paste)
        self.bind("<Control-V>", self._paste)
        for seq in ("<Control-Tab>", "<Control-Shift-Tab>", "<Control-Key-1>", "<Control-Key-2>", "<Control-Key-3>"):
            self.bind(seq, lambda e: None)   # left to the window: switching tabs
        self.bind("<Button-1>", lambda e: self.focus_set())
        self.bind("<MouseWheel>", self._wheel)
        self.bind("<FocusIn>", lambda e: self.draw())
        self.bind("<FocusOut>", lambda e: self.draw())

    def size(self):
        return self.screen.cols, self.screen.rows

    def reset(self):
        with self.lock:
            cols, rows = self.screen.cols, self.screen.rows
            self.screen, self.back, self.pty = console.Screen(cols, rows), 0, None
        self.draw()

    # from the reader thread
    def feed(self, text):
        with self.lock:
            self.screen.feed(text)
            replies = self.screen.take_replies()
            if replies and self.pty is not None:
                self.pty.write(replies.encode("utf-8"))
            if self.pending:
                return
            self.pending = True
        self.page.app.post(self._redraw)

    def _redraw(self):
        self.pending = False
        self.back = 0
        self.draw()

    def text(self):
        with self.lock:
            return "\n".join(self.screen.lines())

    # keys
    def send(self, keysym, char):
        data = console.key_bytes(keysym, char)
        if data and self.pty is not None and self.live:
            self.pty.write(data)
            if self.back:
                self.back = 0
                self.draw()

    def _key(self, e):
        if e.keysym in ("Control_L", "Control_R", "Shift_L", "Shift_R", "Alt_L", "Alt_R", "Win_L", "Win_R"):
            return "break"
        if e.state & 0x4 and e.keysym in ("1", "2", "3", "Tab"):
            return None   # the window's own keys
        self.send(e.keysym, e.char)
        return "break"

    def _paste(self, e):
        try:
            text = self.clipboard_get()
        except tk.TclError:
            return "break"
        if self.pty is not None and self.live:
            self.pty.write(text.replace("\r\n", "\r").replace("\n", "\r").encode("utf-8"))
        return "break"

    def _wheel(self, e):
        with self.lock:
            most = max(0, len(self.screen.lines()) - self.screen.rows)
        self.back = max(0, min(most, self.back + (3 if e.delta > 0 else -3)))
        self.draw()

    def _resize(self, w, h):
        cols = max(20, int((w - 2 * self.pad) // self.cw))
        rows = max(4, int((h - 2 * self.pad) // self.ch))
        with self.lock:
            if (cols, rows) != (self.screen.cols, self.screen.rows):
                self.screen.resize(cols, rows)
                if self.pty is not None and self.live:
                    self.pty.resize(cols, rows)
        self.draw()

    # drawing
    def draw(self):
        self.paint(self.winfo_width(), self.winfo_height())

    def paint(self, w, h):
        self.delete("all")
        if w <= 1 or h <= 1:
            return
        th, s = self.th, self.s
        fw.rounded(self, 1, 1, w - 1, h - 1, 12 * s, fill=th["term_bg"], outline=th["term_line"], width=max(1, s))
        with self.lock:
            sc = self.screen
            count = len(sc.lines())
            line, col = sc.cursor()
            first = max(0, max(count, line + 1) - sc.rows - self.back)
            runs = [(i, sc.runs(i)) for i in range(first, min(count, first + sc.rows))]
        x0, y0 = self.pad, self.pad
        for i, parts in runs:
            x, y = x0, y0 + (i - first) * self.ch
            for text, style in parts:
                ink, ground = th["term_text"], None
                if style:
                    fg, bold, bg, inverse = style
                    if fg is not None:   # bold shows as the bright colour, as consoles do
                        ink = th["ansi"][fg + 8 if bold and fg < 8 else fg]
                    if bg is not None:
                        ground = th["ansi"][bg]
                    if inverse:   # how installers mark the chosen line of a menu
                        ink, ground = ground or th["term_bg"], ink
                if ground:
                    self.create_rectangle(x, y, x + len(text) * self.cw, y + self.ch, fill=ground, outline="")
                self.create_text(x, y, anchor="nw", text=text, font=self.font, fill=ink)
                x += len(text) * self.cw
        if self.live and not self.back and first <= line < first + sc.rows:
            cx, cy = x0 + col * self.cw, y0 + (line - first) * self.ch
            if self.focus_get() is self:
                self.create_rectangle(cx, cy, cx + self.cw, cy + self.ch, fill=th["accent"], outline="")
            else:
                self.create_rectangle(cx, cy, cx + self.cw, cy + self.ch, outline=th["accent"])


# --------------------------------------------------------------------------
# The parts above and below the lists
# --------------------------------------------------------------------------

class CommandBar(fw.Sheet):
    """The command to record, Record, and where it runs."""

    def __init__(self, page):
        th, s = page.th, page.s
        super().__init__(page, bg=th["page"], height=int(98 * s), highlightthickness=0, bd=0)
        self.page = page
        self.entry = tk.Entry(self, textvariable=page.command, font=page.fonts["entry"], bd=0, relief="flat",
                              highlightthickness=0, bg=th["field"], fg=th["text"], insertbackground=th["cursor"],
                              insertwidth=max(2, round(2 * s)), selectbackground=th["select_bg"],
                              selectforeground=th["select_text"], disabledbackground=th["field"],
                              disabledforeground=th["sub"])
        self.entry_id = self.create_window(0, 0, window=self.entry, anchor="w")
        # The hint sits on the box itself: a canvas's own text is always under it.
        self.hint = tk.Label(self.entry, text="A command to record, like pip install something", bd=0, padx=0,
                             pady=0, font=page.fonts["entry"], fg=th["sub"], bg=th["field"], cursor="xterm")
        self.hint.ground = "field"
        self.hint.bind("<Button-1>", lambda e: self.entry.focus_set())
        self.bind("<Configure>", lambda e: self.draw())
        for tag, fn in (("record", lambda e: page.record()), ("cwd", lambda e: page.pick_cwd()),
                        ("drive", lambda e: page.drive_menu()), ("field", lambda e: self.entry.focus_set())):
            self.tag_bind(tag, "<Button-1>", fn)
            if tag != "field":
                self.tag_bind(tag, "<Enter>", lambda e: self.configure(cursor="" if page.busy else "hand2"))
                self.tag_bind(tag, "<Leave>", lambda e: self.configure(cursor=""))

    def draw(self):
        if self.winfo_width() > 1:
            self.paint(self.winfo_width())

    def paint(self, w):
        self.delete("art")
        p, th, s, f = self.page, self.page.th, self.page.s, self.page.fonts
        dim = p.busy
        P, y1, y2 = 20 * s, 8 * s, 60 * s
        cy = (y1 + y2) / 2
        label = "Record"
        bw = f["button"].measure(label) + 52 * s
        bx = w - P - bw
        fw.rounded(self, bx, y1, w - P, y2, 12 * s, fill=th["track"] if dim else th["button"], outline="",
                   tags=("art", "record"))
        ink = th["sub"] if dim else th["button_text"]
        dot = th["sub"] if dim else th["record_dot"]
        self.create_oval(bx + 20 * s, cy - 5 * s, bx + 30 * s, cy + 5 * s, fill=dot, outline="", tags=("art", "record"))
        self.create_text(bx + 38 * s, cy, anchor="w", text=label, font=f["button"], fill=ink, tags=("art", "record"))
        x2 = bx - 10 * s
        fw.draw_field(self, P, y1, x2, y2, th, s, tags=("art", "field"))
        self.create_text(P + 18 * s, cy, anchor="w", text=">", font=f["entry"], fill=th["accent"] if not dim
                         else th["sub"], tags=("art", "field"))
        ex = P + 18 * s + f["entry"].measure(">") + 12 * s
        self.coords(self.entry_id, ex, cy)
        self.itemconfigure(self.entry_id, width=max(20, int(x2 - 14 * s - ex)),
                           height=f["entry"].metrics("linespace") + int(4 * s))
        self.entry.configure(state="disabled" if dim else "normal")
        if not p.command.get() and not dim:
            self.hint.place(x=int(4 * s), rely=0.5, anchor="w")
        else:
            self.hint.place_forget()
        oy = 82 * s
        x = P
        for tag, lead, value, more in (("cwd", "Runs in ", fw.fit(p.cwd, f["ui_on"], 260 * s), ""),
                                       ("drive", "Shadow copy of ", " and ".join(p.drives), "  + drive")):
            self.create_text(x, oy, anchor="w", text=lead, font=f["ui"], fill=th["sub"], tags=("art", tag))
            x += f["ui"].measure(lead)
            self.create_text(x, oy, anchor="w", text=value, font=f["ui_on"], fill=th["text"], tags=("art", tag))
            x += f["ui_on"].measure(value)
            if more:
                self.create_text(x, oy, anchor="w", text=more, font=f["ui_on"],
                                 fill=th["button"] if not th["dark"] else th["accent"], tags=("art", tag))
                x += f["ui_on"].measure(more)
            x += 22 * s
        note = "Running as administrator" if p.admin else "Windows asks for admin rights"
        nx = w - P - f["ui"].measure(note)
        if nx > x:
            self.create_text(w - P, oy, anchor="e", text=note, font=f["ui"], fill=th["sub"], tags="art")
            shield(self, nx - 16 * s, oy, s, th["sub"])


def shield(c, x, cy, s, colour):
    w = max(1, 1.4 * s)
    c.create_line(x + 5.5 * s, cy - 7 * s, x + 11 * s, cy - 5 * s, x + 11 * s, cy, x + 5.5 * s, cy + 7 * s,
                  x, cy, x, cy - 5 * s, x + 5.5 * s, cy - 7 * s, fill=colour, width=w, joinstyle="round", tags="art")


class RecordHead(fw.Sheet):
    """Over the console: RECORDING, the command, how long it has run, Stop."""

    def __init__(self, page):
        th, s = page.th, page.s
        super().__init__(page, bg=th["page"], height=int(80 * s), highlightthickness=0, bd=0)
        self.page = page
        self.bind("<Configure>", lambda e: self.draw())
        self.tag_bind("stop", "<Button-1>", lambda e: page.stop())
        self.tag_bind("stop", "<Enter>", lambda e: self.configure(cursor="hand2"))
        self.tag_bind("stop", "<Leave>", lambda e: self.configure(cursor=""))

    def draw(self):
        if self.winfo_width() > 1:
            self.paint(self.winfo_width())

    def paint(self, w):
        self.delete("all")
        p, th, s, f = self.page, self.page.th, self.page.s, self.page.fonts
        P = 20 * s
        live = p.rec_state == "running"
        kicker = {"running": "RECORDING", "stopping": "STOPPING", "reading": "WORKING OUT WHAT CHANGED"}.get(
            p.rec_state, "RECORDING")
        if live:
            self.create_oval(P, 18 * s, P + 8 * s, 26 * s, fill="#FF5A5A" if th["dark"] else th["accent"], outline="")
        self.create_text(P + (14 * s if live else 0), 22 * s, anchor="w", text=kicker, font=f["kicker"],
                         fill=th["kicker"])
        end = w - P
        if live:
            end -= fw.draw_button(self, end, 36 * s, "Stop recording", th, s, f["button"], False, ("stop",),
                                  anchor="e") + 16 * s
        secs = int((p.rec_end or time.time()) - p.rec_t0) if p.rec_t0 else 0
        clock = f"{secs // 60}:{secs % 60:02d}"
        self.create_text(end, 36 * s, anchor="e", text=clock, font=f["drive"], fill=th["text"])
        end -= f["drive"].measure(clock) + 16 * s
        cmd = fw.fit(p.rec_cmd, f["line"], max(10, end - P), keep_end=False)
        self.create_text(P, 46 * s, anchor="w", text=cmd, font=f["line"], fill=th["text"])
        note = p.rec_note or ("Type here to answer it. Ctrl+V pastes." if live else "")
        if note:
            self.create_text(P, 66 * s, anchor="w", text=fw.fit(note, f["body"], w - 2 * P, keep_end=False),
                             font=f["body"], fill=th["sub"])


class SessionHead(fw.Sheet):
    """A session's command, when and where it ran, and what it still holds."""

    def __init__(self, page):
        th, s = page.th, page.s
        super().__init__(page, bg=th["page"], height=int(62 * s), highlightthickness=0, bd=0)
        self.page = page
        self.bind("<Configure>", lambda e: self.draw())
        for tag, fn in (("back", lambda e: page.back()), ("output", lambda e: page.show_output())):
            self.tag_bind(tag, "<Button-1>", fn)
            self.tag_bind(tag, "<Enter>", lambda e: self.configure(cursor="hand2"))
            self.tag_bind(tag, "<Leave>", lambda e: self.configure(cursor=""))

    def draw(self):
        if self.winfo_width() > 1:
            self.paint(self.winfo_width())

    def paint(self, w):
        self.delete("all")
        p, th, s, f = self.page, self.page.th, self.page.s, self.page.fonts
        sess = p.session
        if not sess:
            return
        P = 20 * s
        b = 34 * s
        fw.rounded(self, P, 10 * s, P + b, 10 * s + b, 9 * s, fill=th["kbd_bg"] or th["page"],
                   outline=th["kbd_line"], width=max(1, s), tags=("back",))
        ax, ay = P + b / 2, 10 * s + b / 2
        self.create_line(ax + 4 * s, ay - 6 * s, ax - 2 * s, ay, ax + 4 * s, ay + 6 * s, fill=th["text"],
                         width=max(1, 1.8 * s), capstyle="round", joinstyle="round", tags=("back",))
        x = P + b + 14 * s
        end = w - P - draw_chip(self, w - P, 22 * s, p.chip[0], p.chip[1], th, s, f) - 14 * s
        if p.output_path():
            label = "Output"
            lw = f["ui_on"].measure(label)
            self.create_text(end, 22 * s, anchor="e", text=label, font=f["ui_on"],
                             fill=th["accent"] if th["dark"] else th["button"], tags=("output",))
            end -= lw + 18 * s
        self.create_text(x, 21 * s, anchor="w", text=fw.fit(command_text(sess["command"]), f["term"], end - x,
                                                            keep_end=False), font=f["term"], fill=th["text"])
        self.create_text(x, 42 * s, anchor="w", text=fw.fit(session_meta(sess), f["mono"], w - P - x,
                                                            keep_end=False), font=f["mono"], fill=th["sub"])


class TopNote(fw.Sheet):
    """Over the changes: the tallies, or the undo steps' note and the
    warning when some changed after the session."""

    def __init__(self, master, page):
        th, s = page.th, page.s
        super().__init__(master, bg=th["list_bg"], height=int(42 * s), highlightthickness=0, bd=0)
        self.ground = "list_bg"
        self.page = page
        self.bind("<Configure>", lambda e: self.draw())

    def draw(self):
        if self.winfo_width() > 1:
            self.paint(self.winfo_width())

    def paint(self, w):
        self.delete("all")
        p, th, s, f = self.page, self.page.th, self.page.s, self.page.fonts
        x, y = 10 * s, 8 * s
        if p.mode == "record" and p.session:
            for k, v in tallies(p.session):
                kw, vw = f["ui_on"].measure(k), f["ui"].measure(v)
                bw = kw + 6 * s + vw + 20 * s
                if x + bw > w - 10 * s:
                    break
                fw.rounded(self, x, y, x + bw, y + 26 * s, 8 * s, fill=th["track"], outline="")
                self.create_text(x + 10 * s, y + 13 * s, anchor="w", text=k, font=f["ui_on"], fill=th["text"])
                self.create_text(x + 16 * s + kw, y + 13 * s, anchor="w", text=v, font=f["ui"], fill=th["sub"])
                x += bw + 8 * s
            return
        text = p.top_text
        self.create_text(12 * s, 20 * s, anchor="w", text=fw.fit(text, f["body"], w - 24 * s, keep_end=False),
                         font=f["body"], fill=th["body"])

    def height_for(self):
        return int(42 * self.page.s)


class Banner(fw.Sheet):
    """CHANGED SINCE, under the undo steps."""

    def __init__(self, master, page):
        th, s = page.th, page.s
        super().__init__(master, bg=th["list_bg"], height=int(70 * s), highlightthickness=0, bd=0)
        self.ground = "list_bg"
        self.page = page
        self.bind("<Configure>", lambda e: self.draw())

    def draw(self):
        if self.winfo_width() > 1:
            self.paint(self.winfo_width())

    def paint(self, w):
        self.delete("all")
        p, th, s, f = self.page, self.page.th, self.page.s, self.page.fonts
        x1, y1, x2, y2 = 6 * s, 6 * s, w - 6 * s, 64 * s
        fw.rounded(self, x1, y1, x2, y2, 10 * s, fill=th["banner_bg"], outline=th["banner_line"], width=max(1, s))
        self.create_text(x1 + 14 * s, y1 + 16 * s, anchor="w", text="CHANGED SINCE", font=f["kicker"],
                         fill=th["kicker"])
        self.create_text(x1 + 14 * s, y1 + 26 * s, anchor="nw", text=p.banner, font=f["body"], fill=th["body"],
                         width=x2 - x1 - 28 * s)


class ActionBar(fw.Sheet):
    """A note, then the two choices: Keep changes and Undo…, or Cancel and Undo N changes."""

    def __init__(self, page):
        th, s = page.th, page.s
        super().__init__(page, bg=th["page"], height=int(54 * s), highlightthickness=0, bd=0)
        self.page = page
        self.bind("<Configure>", lambda e: self.draw())
        for tag, fn in (("first", lambda e: page.first_action()), ("second", lambda e: page.second_action())):
            self.tag_bind(tag, "<Button-1>", fn)
            self.tag_bind(tag, "<Enter>", lambda e: self.configure(cursor="hand2"))
            self.tag_bind(tag, "<Leave>", lambda e: self.configure(cursor=""))

    def draw(self):
        if self.winfo_width() > 1:
            self.paint(self.winfo_width())

    def paint(self, w):
        self.delete("all")
        p, th, s, f = self.page, self.page.th, self.page.s, self.page.fonts
        P, cy = 20 * s, 31 * s
        end = w - P
        if p.first_button:
            end -= fw.draw_button(self, end, cy, p.first_button, th, s, f["button"], True, ("first",), h=38,
                                  anchor="e") + 8 * s
        if p.second_button:
            end -= fw.draw_button(self, end, cy, p.second_button, th, s, f["button"], False, ("second",), h=38,
                                  anchor="e") + 8 * s
        if p.action_note:
            self.create_text(P, cy, anchor="w", text=fw.fit(p.action_note, f["body"], max(10, end - P - 8 * s),
                                                           keep_end=False), font=f["body"], fill=th["sub"])


# --------------------------------------------------------------------------
# How a recording is told: on the record thread, posted to the window
# --------------------------------------------------------------------------

class WindowReport:
    def __init__(self, page):
        self.page, self.post = page, page.app.post

    def session(self, sd):
        self.page.sd = sd

    def asking(self, already_admin):
        pass

    def cancelled(self, message):
        self.post(self.page.declined)

    def starting(self, drives):
        self.post(lambda: self.page.starting(drives))

    def recording(self, cmd):
        self.post(self.page.recording_started)

    def lingering(self, n):
        text = (f"The command is done, but {rs.plural(n, 'process', 'processes')} it started "
                f"{'is' if n == 1 else 'are'} still running. Recording until {'it ends' if n == 1 else 'they end'}.")
        self.post(lambda: self.page.set_rec_note(text))

    def not_started(self, program, error):
        text = f"Could not start {program}: {error.strerror or error}."
        self.post(lambda: self.page.set_rec_note(text))

    def ended(self, how, rc, seconds):
        self.page.command_ended(how, rc, seconds)

    def failed(self, error, sd):
        self.post(lambda: self.page.record_failed(f"{error}\nDetails are in {os.path.join(sd, 'helper.log')}"))

    def recorded(self, session):
        self.post(lambda: self.page.recorded(session))


# --------------------------------------------------------------------------
# The tab
# --------------------------------------------------------------------------

class CleanPage(fw.Page):
    def __init__(self, app):
        super().__init__(app)
        self.th, self.s, self.fonts, self.root = app.th, app.s, app.fonts, app.root
        self.logo_small, self.logo_big = app.logo_small, app.logo_big
        th, s = self.th, self.s
        self.command = tk.StringVar()
        self.cwd, self.drives, self.admin = os.path.expanduser("~"), ["C:"], cr.is_admin()
        self.view, self.mode, self.busy, self.recording_on = "start", "record", False, False
        self.session, self.sd, self.steps, self.plan, self.chip = None, None, [], None, ("", "plain")
        self.banner, self.top_text, self.checks, self.ended_text = "", "", [], ""
        self.first_button = self.second_button = self.action_note = None
        self.rec_state, self.rec_cmd, self.rec_note, self.rec_t0, self.rec_end, self.tick_id = \
            "running", "", "", None, None, None
        self.stop_flag, self.pty = threading.Event(), None
        self.command.trace_add("write", lambda *a: self.bar.draw())

        self.footer = fw.Footer(self, master=self, keys=((("Ctrl", "Shift", "C"), "copy path"),))
        self.footer.pack(side="bottom", fill="x")
        self.bar = CommandBar(self)
        self.sessions_panel = fw.Panel(self, th, s)
        self.sessions = SessionList(self.sessions_panel, self)
        self.sessions_panel.hold(self.sessions)
        self.rec_head = RecordHead(self)
        self.console = Console(self, self)
        self.head = SessionHead(self)
        self.changes_panel = fw.Panel(self, th, s)
        box = tk.Frame(self.changes_panel, bg=th["list_bg"])
        box.ground = "list_bg"
        self.top_note = TopNote(box, self)
        self.top_note.pack(fill="x")
        self.banner_bar = Banner(box, self)
        self.changes = ChangeList(box, self)
        self.changes.pack(fill="both", expand=True)
        self.changes_panel.hold(box)
        self.actions = ActionBar(self)
        for lst in (self.sessions, self.changes):
            lst.motion = app.list.motion
        self.set_view("start")
        self.load_sessions()

    # --- what is shown ---
    def set_view(self, view):
        for widget in (self.bar, self.sessions_panel, self.rec_head, self.console, self.head, self.changes_panel,
                       self.actions):
            widget.pack_forget()
        self.view = view
        pad = dict(fill="both", expand=True, padx=int(20 * self.s), pady=(int(10 * self.s), 0))
        if view == "start":
            self.bar.pack(fill="x", pady=(int(4 * self.s), 0))
            self.sessions_panel.pack(**pad)
        elif view == "recording":
            self.rec_head.pack(fill="x", pady=(int(6 * self.s), 0))
            self.console.pack(**pad)
        else:
            self.head.pack(fill="x", pady=(int(4 * self.s), 0))
            self.actions.pack(side="bottom", fill="x")
            self.changes_panel.pack(**pad)
        self.shown()

    def shown(self):
        if self.view == "start":
            self.bar.entry.focus_set()
        elif self.view == "recording":
            self.console.focus_set()
        else:
            self.changes.focus_set()

    def load_sessions(self, status=True):
        found = []
        for name, s in cr.list_sessions():
            found.append(dict(s, id=s.get("id", name)))
        found.sort(key=lambda x: -x.get("started", 0))
        items = [{"name": s["id"], "cmd": command_text(s["command"]), "meta": list_meta(s),
                  "chip": chip_of(s)[0], "kind": chip_of(s)[1]} for s in found]
        if items:
            self.sessions.set_items(items)
        else:
            self.sessions.show_state("start", "Nothing recorded yet.",
                                     "Record an install here, and later you can undo exactly what it changed. "
                                     "Nothing else.")
        if status:
            held = len([s for s in found if undoable(s)])
            if held:
                self.footer.set_status(f"{rs.plural(held, 'session')} still "
                                       f"{'holds' if held == 1 else 'hold'} a shadow copy", "warn")
            else:
                where = cr.SESSIONS
                local = os.environ.get("LOCALAPPDATA", "")
                if local and where.lower().startswith(local.lower()):
                    where = "%LOCALAPPDATA%" + where[len(local):]
                self.footer.set_status(f"Sessions are kept in {where}")

    # --- the options ---
    def pick_cwd(self):
        if self.busy:
            return
        folder = filedialog.askdirectory(parent=self.root, initialdir=self.cwd, title="Where the command runs")
        if folder:
            self.cwd = os.path.normpath(folder)
            self.bar.draw()

    def drive_menu(self):
        if self.busy:
            return
        rows = [fw.menu_row("C:", None, on=True, off=True, sub="Always: the registry's copy comes from it")]
        for d in fs.local_drives():
            name = d["drive"].upper()
            if name == "C:":
                continue
            if d["problem"]:
                why = "Locked with BitLocker" if "BitLocker" in d["problem"] else \
                    f"{d['fs']}, only NTFS works" if d["fs"] else "Can't be read right now"
                rows.append(fw.menu_row(name, None, on=False, off=True, sub=why))
            else:
                rows.append(fw.menu_row(name, lambda n=name: self.toggle_drive(n), on=name in self.drives,
                                        sub=d["label"]))
        if len(rows) == 1:
            rows.append(fw.menu_row("No other local drives", None, off=True))
        self.app.drop_down(self.bar, "drive", rows)

    def toggle_drive(self, name):
        self.drives = sorted(set(self.drives) ^ {name}) if name != "C:" else self.drives
        if "C:" not in self.drives:
            self.drives = ["C:"] + self.drives
        self.bar.draw()

    # --- recording ---
    def record(self):
        if self.busy:
            return
        cmd = split_command(self.command.get())
        if not cmd:
            self.footer.set_status("Type the command to record first.", "warn")
            self.bar.entry.focus_set()
            return
        missing = cr.missing_program(cmd, self.cwd)
        if missing:
            self.sessions.show_state("error", f"Can’t find {cmd[0]}.", missing + " Nothing was recorded.")
            self.footer.set_status("Nothing ran", "warn")
            self.bar.entry.focus_set()
            return
        self.busy, self.recording_on, self.sd, self.ended_text = True, True, None, ""
        self.stop_flag.clear()
        self.console.reset()
        self.rec_cmd, self.rec_note, self.rec_state, self.rec_t0, self.rec_end = command_text(cmd), "", "running", \
            None, None
        self.bar.draw()
        prog = os.path.basename(cmd[0])
        if self.admin:
            body = f"This window already runs as administrator, so {prog} does too."
        else:
            body = f"Admin rights are only for the trace and the shadow copy. {prog} itself runs as you."
        self.sessions.show_state("loading", "Approve the Windows prompt" if not self.admin else "Getting ready", body)
        self.footer.set_status("Waiting for Windows")
        report = WindowReport(self)
        drives, cwd = list(self.drives), self.cwd

        def go():
            try:
                cr.record(cmd, drives, False, cwd, report, start=self.start_command, stop=self.stop_flag.is_set)
            except Exception as e:
                fw._log_error(traceback.format_exc())
                self.close_console()
                why = str(e)
                self.app.post(lambda: self.record_failed(why))

        threading.Thread(target=go, daemon=True).start()

    def start_command(self, cmd, sd):
        """cleanroom's start: the command, suspended, in this tab's console."""
        cols, rows = self.console.size()
        pty = console.PtyProcess(cr.resolve_command(cmd, self.cwd), self.cwd, cols, rows, self.console.feed)
        self.pty = self.console.pty = pty
        self.console.live = True
        return pty

    def starting(self, drives):
        self.sessions.show_state("loading", f"Making a shadow copy of {' and '.join(drives)}",
                                 "Then the trace starts. This takes a few seconds.")
        self.footer.set_status("Taking the shadow copy")

    def recording_started(self):
        self.rec_t0 = time.time()
        self.set_view("recording")
        self.footer.set_status(f"Shadow copy of {' and '.join(self.drives)} taken at {time.strftime('%H:%M')}. "
                               "Trace running.", "ok")
        self._tick()

    def _tick(self):
        self.tick_id = None
        if self.view == "recording":
            self.rec_head.draw()
            if self.rec_state == "running":
                self.tick_id = self.root.after(1000, self._tick)

    def set_rec_note(self, text):
        self.rec_note = text
        self.rec_head.draw()

    def stop(self):
        if self.recording_on and self.rec_state == "running":
            self.stop_flag.set()
            self.rec_state = "stopping"
            self.rec_head.draw()
            self.footer.set_status("Stopping the command and everything it started")

    def close_console(self):
        pty, self.pty = self.pty, None
        self.console.live = False
        if pty is not None:
            try:
                pty.close()
            except OSError:
                pass

    def command_ended(self, how, rc, seconds):
        """On the record thread: the command is done. Its last output is read,
        kept as output.txt, and the window says what comes next."""
        self.close_console()
        if self.sd and os.path.isdir(self.sd):
            try:
                with open(os.path.join(self.sd, "output.txt"), "w", encoding="utf-8") as f:
                    f.write(self.console.text() + "\n")
            except OSError:
                pass
        text = cr.end_note(how, rc, seconds)

        def show():
            self.ended_text, self.rec_state, self.rec_end = text, "reading", time.time()
            self.rec_note = text
            self.rec_head.draw()
            self.console.draw()
            self.footer.set_status("Reading the trace")

        self.app.post(show)

    def finish_recording(self):
        self.busy = self.recording_on = False
        if self.tick_id:
            self.root.after_cancel(self.tick_id)
            self.tick_id = None

    def declined(self):
        self.finish_recording()
        self.set_view("start")
        self.load_sessions(status=False)
        self.sessions.show_state("declined", "You said no to the Windows prompt.", "Nothing was recorded or changed.",
                                 "Try again", self.record, kicker="NOTHING RAN")
        self.footer.set_status("Nothing ran", "warn")
        self.bar.draw()

    def record_failed(self, text):
        self.finish_recording()
        self.close_console()
        self.set_view("start")
        self.load_sessions(status=False)
        self.sessions.show_state("error", "The recording failed.", text)
        self.footer.set_status("Recording failed", "warn")
        self.bar.draw()

    def recorded(self, session):
        self.finish_recording()
        self.command.set("")
        self.open_session(session["id"])
        if undoable(self.session):
            self.footer.set_status("The shadow copy uses disk space until you undo or keep.", "warn")

    # --- a session ---
    def open_session(self, name):
        sd = os.path.join(cr.SESSIONS, name)
        self.session = cr.read_json(os.path.join(sd, "session.json"))
        self.session.setdefault("id", name)
        self.sd = sd
        self.chip = chip_of(self.session)
        self.show_record()
        self.set_view("session")
        self.head.draw()

    def show_record(self):
        s = self.session
        self.mode = "record"
        self.banner_bar.pack_forget()
        items = change_items(s)
        if items:
            self.changes.set_items(items)
        else:
            self.changes.show_state("nothing", "This command changed nothing.",
                                    "No file or registry change came from it, so there is nothing to undo.")
            self.changes.stop_anim()
        if undoable(s):
            self.first_button, self.second_button = "Undo…", "Keep changes"
            self.action_note = "Keep deletes the shadow copy. Then this can’t be undone."
        else:
            self.first_button = self.second_button = None
            self.action_note = {"undone": "Undone. Its shadow copy is deleted.",
                                "accepted": "Kept. Its shadow copy is deleted, so it can’t be undone."}.get(
                s.get("state"), "Its shadow copy is gone, so it can’t be undone.")
        self.footer.set_status(f"{rs.plural(len(s['files']), 'file change')}, "
                               f"{rs.plural(len(s['registry']), 'registry change')}")
        self.redraw_session()

    def redraw_session(self):
        for part in (self.head, self.top_note, self.actions):
            part.draw()
        if self.mode == "confirm" and self.banner:
            self.banner_bar.draw()

    def output_path(self):
        if not self.sd:
            return None
        p = os.path.join(self.sd, "output.txt")
        return p if os.path.exists(p) else None

    def show_output(self):
        path = self.output_path()
        if path:
            try:
                os.startfile(path)
            except OSError as e:
                self.footer.set_status(f"Could not open it: {e.strerror or e}", "warn")

    def back(self):
        if self.busy:
            return
        self.session = None
        self.set_view("start")
        self.load_sessions()

    def first_action(self):
        if self.busy:
            return
        if self.mode == "record":
            self.ask_undo()
        elif self.mode == "confirm":
            self.undo()

    def second_action(self):
        if self.busy:
            return
        if self.mode == "record":
            self.keep()
        elif self.mode == "confirm":
            self.show_record()

    def ask_undo(self):
        s = self.session
        if self.busy or not s:
            return
        if not undoable(s):
            self.footer.set_status("Its shadow copy is gone, so the old contents can’t be restored.", "warn")
            return
        self.plan = cr.build_plan(s)
        steps = self.plan["steps"]
        if not steps:
            self.footer.set_status("Nothing to undo: every recorded change is already back as it was.", "info")
            return
        self.mode = "confirm"
        n = len(steps)
        changed = len([x for x in steps if x.get("changed_since")])
        self.top_text = f"These {n} steps run, and nothing else." if n > 1 else "This step runs, and nothing else."
        if changed:
            self.banner = (f"{changed} of these changed after the session. Undoing "
                           f"{'it loses that later change' if changed == 1 else 'them loses those later changes'}. "
                           f"Today’s version goes to the backup folder first.")
            self.banner_bar.pack(fill="x", before=self.changes)
        else:
            self.banner = ""
            self.banner_bar.pack_forget()
        self.changes.set_items(step_items(steps))
        self.first_button = f"Undo {rs.plural(n, 'change')}"
        self.second_button = "Cancel"
        self.action_note = "Anything removed or overwritten is copied to the backup folder first."
        self.footer.set_status("Windows asks for admin rights again to undo.")
        self.redraw_session()

    def undo(self):
        if self.busy or self.mode != "confirm":
            return
        sd, plan = self.sd, self.plan
        n = len(plan["steps"])
        self.busy, self.chip = True, ("undoing", "plain")
        self.first_button = self.second_button = self.action_note = None
        self.banner_bar.pack_forget()
        self.top_text = ""
        self.changes.show_state("loading", "Putting things back",
                                f"{rs.plural(n, 'step')}. Anything removed is copied to the backup folder first.")
        self.footer.set_status("Undoing. Approve the Windows prompt.")
        self.redraw_session()

        def work():
            try:
                res = cr.run_undo(sd, plan)
            except cr.Cancelled:
                return "cancelled", None, None
            if res.get("error"):
                return "error", res, None
            fresh = cr.read_json(os.path.join(sd, "session.json"))
            return "done", res, cr.verify_session(fresh)

        self.run_job(work, self.undone)

    def undone(self, r, err):
        self.busy = False
        if err is not None or r[0] == "error":
            why = str(err) if err is not None else r[1]["error"]
            self.reload()
            self.show_record()
            self.footer.set_status(f"Undo failed: {why}", "warn")
            return
        if r[0] == "cancelled":
            self.reload()
            self.show_record()
            self.footer.set_status("You said no to the Windows prompt, so nothing was undone.", "warn")
            return
        _, res, v = r
        self.reload()
        results = res["results"]
        bad = [x for x in results if not x["ok"]]
        n = len(results)
        if not bad:
            title = "The change is undone." if n == 1 else f"All {n} changes are undone."
            left = self.session.get("unsupported") or []
            body = "" if not left else (f"{len(left)} more can’t be undone and {'was' if len(left) == 1 else 'were'} "
                                        f"left alone: " + "; ".join(u["path"] for u in left[:2])
                                        + (" and others." if len(left) > 2 else "."))
        else:
            title = f"{n - len(bad)} of {n} steps are done."
            body = "Not done: " + "; ".join(f"{x['what']} ({x['error']})" for x in bad[:3])
        checks = []
        problems, leftovers = v["problems"], v["leftovers"]
        checks.append("Every recorded change is back as it was." if not problems else
                      f"{rs.plural(len(problems), 'change')} not back as it was, starting with {problems[0]}.")
        checks.append(f"Nothing new in the usual leftover places ({LEFTOVER_PLACES})." if not leftovers else
                      f"{rs.plural(len(leftovers), 'new thing')} in the usual leftover places came from the "
                      f"session’s time but not from its record. They were left alone.")
        checks.append("The shadow copy is deleted, and its space is free again."
                      if self.session.get("shadows_deleted") else
                      "The shadow copy is kept, so what is left can still be undone.")
        self.checks = checks
        buttons = []
        backup = os.path.join(self.sd, "undo-backup")
        if os.path.isdir(backup):
            buttons.append(("Show the backup folder", lambda: os.startfile(backup)))
        if v["how"] == "journal":
            buttons.append(("Look everywhere on C:", self.look_everywhere))
        self.mode = "done"
        self.changes.show_done(title, body, checks, buttons)
        self.first_button = self.second_button = None
        self.action_note = None
        self.footer.set_status("Shadow copy deleted" if self.session.get("shadows_deleted") else "Undone",
                               "ok" if not bad else "warn")
        self.redraw_session()

    def look_everywhere(self):
        if self.busy:
            return
        s = self.session
        self.changes.show_state("loading", "Looking everywhere on C:", "Everything made on C: while the command ran.")
        self.footer.set_status("Reading the change journal")

        def done(v, err):
            if err is not None:
                self.footer.set_status(f"Could not look: {err}", "warn")
                return
            self.mode = "leftovers"
            items = [{"sign": "+ new", "path": p, "tail": f"+{n:,} inside" if n else "", "kind": "add", "file": p}
                     for p, n in v["leftovers"]]
            self.top_text = ("Made anywhere on C: during the session, by any program. Left alone." if items else
                             "Nothing else was made on C: during the session.")
            if items:
                self.changes.set_items(items)
            else:
                self.changes.show_state("nothing", "Nothing new anywhere on C:.", "")
                self.changes.stop_anim()
            self.footer.set_status(f"{rs.plural(len(items), 'thing')} found", "ok")
            self.redraw_session()

        self.run_job(lambda: cr.verify_session(s, everywhere=True), done)

    def keep(self):
        s = self.session
        if self.busy or not s or not undoable(s):
            return
        if not messagebox.askyesno("Sonar", f"Keep what {command_text(s['command'])} changed and delete its shadow "
                                            "copy? Then this session can’t be undone.", parent=self.root):
            return
        self.busy = True
        self.footer.set_status("Deleting the shadow copy. Approve the Windows prompt.")

        def work():
            try:
                return cr.run_accept(self.sd)
            except cr.Cancelled:
                return None

        def done(res, err):
            self.busy = False
            self.reload()
            self.show_record()
            if err is not None:
                self.footer.set_status(f"Couldn’t delete the shadow copy: {err}", "warn")
            elif res is None:
                self.footer.set_status("You said no to the Windows prompt, so the shadow copy is still there.",
                                       "warn")
            elif not res.get("ok"):
                self.footer.set_status(f"Couldn’t delete the shadow copy: {res.get('error')}", "warn")
            else:
                self.footer.set_status("Shadow copy deleted. The changes stay.", "ok")

        self.run_job(work, done)

    def reload(self):
        try:
            fresh = cr.read_json(os.path.join(self.sd, "session.json"))
            self.session = dict(fresh, id=fresh.get("id", os.path.basename(self.sd)))
        except OSError:
            pass
        self.chip = chip_of(self.session)

    def run_job(self, work, done):
        def go():
            try:
                result, err = work(), None
            except Exception as e:
                result, err = None, e
                fw._log_error(traceback.format_exc())
            self.app.post(lambda: None if self.app.closed else done(result, err))

        threading.Thread(target=go, daemon=True).start()

    # --- acting on the chosen row ---
    def open_selected(self, _run=False):
        if self.view == "start":
            item = self.sessions.selected()
            if item and not self.busy:
                self.open_session(item["name"])
            return
        if self.view != "session":
            return
        row = self.changes.selected()
        if not row:
            return
        if row.get("key"):
            import regsearch_window
            try:
                regsearch_window.open_in_regedit(row["key"])
                self.footer.set_status("Opened Registry Editor at ", "ok", tail=row["key"])
            except OSError as e:
                self.footer.set_status(f"Registry Editor didn't open: {e.strerror or e}.", "warn")
        elif row.get("file"):
            path = row["file"]
            if os.path.exists(path):
                subprocess.Popen(f'explorer /select,"{path}"')
            else:
                self.footer.set_status("It isn't there now: ", "info", tail=path)

    def chosen_path(self):
        if self.view == "start":
            item = self.sessions.selected()
            return os.path.join(cr.SESSIONS, item["name"]) if item else None
        row = self.changes.selected()
        return (row.get("key") or row.get("file")) if row else None

    def copy_path(self, text=None):
        text = text or self.chosen_path()
        if text:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.footer.set_status("Copied ", "ok", tail=text)

    def menu_at(self, e):
        words = ("Open", "Copy the session folder") if self.view == "start" else ("Show it", "Copy path")
        self.app.context([fw.menu_row(words[0], self.open_selected, keys="Enter"),
                          fw.menu_row(words[1], self.copy_path, keys="Ctrl+Shift+C")], e)

    # --- keys ---
    def key(self, name):
        if self.view == "recording":
            return   # typing goes to the command's console
        lst = self.sessions if self.view == "start" else self.changes
        steps = {"down": 1, "up": -1, "pgdn": 8, "pgup": -8}
        if name in steps:
            lst.step(steps[name])
        elif name == "copy":
            self.copy_path()
        elif name in ("open", "run"):
            if self.view == "start":
                if self.root.focus_get() is self.bar.entry and self.command.get().strip():
                    self.record()
                else:
                    self.open_selected()
            elif self.mode == "confirm":
                self.undo()
            else:
                self.open_selected()
        elif name == "escape":
            if self.view == "session":
                if self.busy:
                    return
                if self.mode in ("confirm", "leftovers"):
                    self.show_record()
                else:
                    self.back()
            elif self.command.get() and not self.busy:
                self.command.set("")
            else:
                self.app.ask_close()

    # --- closing ---
    def may_close_quietly(self):
        return not self.recording_on

    def may_close(self):
        if self.may_close_quietly():
            return True
        if not messagebox.askyesno("Sonar", "A recording is running. Close Sonar anyway? The command is stopped, "
                                            "and the record is cut short there.", parent=self.root):
            return False
        self.stop_flag.set()
        pty = self.pty
        if pty is not None:
            try:
                pty.kill()
            except OSError:
                pass
        return True

    def close(self):
        for lst in (self.sessions, self.changes):
            lst.stop_anim()
        if self.tick_id:
            self.root.after_cancel(self.tick_id)
            self.tick_id = None
