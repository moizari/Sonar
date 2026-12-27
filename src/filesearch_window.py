"""The Sonar window, opened by Ctrl+Alt+F, by `filesearch here`, and by the
right-click entry "Fast search here". Tabs along the top hold the three
tools: Files (filesearch, this module), Registry (regsearch_window) and
Clean room (cleanroom_window). Ctrl+1, Ctrl+2 and Ctrl+3 pick a tab.

In Files, results change as you type. The search runs on its own thread with its own
connection to the index, so typing never waits for it; when you type again
before a search ends, that search is stopped and only the newest one counts.

The window follows Windows' light or dark setting, or stays with one, in a
set of colours picked for each (see looks.py). It is drawn on Tk canvases in the fonts in src/fonts (loaded for this
process only, never installed), with Windows' own fonts standing in for any
that are missing. The moving states stand still when Windows' "Animation
effects" setting is off.

Keys: Enter shows the selected result in its folder, Ctrl+Enter opens it,
Up and Down move through results, Ctrl+Shift+C copies the path, Esc clears
the box (or closes the window when it is already empty). Right-click a
result for the same choices. "All of C:" opens a menu of the PC's drives
(Alt+Down does too): any NTFS drive can be searched, once it has an index.
"""

from __future__ import annotations

import base64
import collections
import ctypes
import functools
import math
import os
import queue
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
import traceback
import winreg
from tkinter import messagebox

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import filesearch as fs  # noqa: E402
import shellicon  # noqa: E402
import words as wd  # noqa: E402
import looks  # noqa: E402
from looks import mix  # noqa: E402

PAGE = 200              # results fetched at a time: the next ones as the list is scrolled
LOOK_AGAIN = 5.0        # seconds after which coming back to the window searches again
CHOICES = {             # the three options over the list, the first of each the usual one
    "how": [("phrase", "As one phrase"), ("all", "Every word"), ("any", "Any word")],
    "kind": [(None, "Everything"), ("folders", "Folders"), ("programs", "Programs"), ("documents", "Documents"),
             ("pictures", "Pictures"), ("video", "Video"), ("audio", "Audio")],
    "sort": [("best", "Best match first"), ("name", "By name"), ("path", "By folder"), ("date", "Newest first"),
             ("size", "Largest first")],
}
ONE_OF_KIND = {"folders": "folder", "programs": "program", "documents": "document", "pictures": "picture",
               "video": "video", "audio": "audio file"}
WAIT_MS = 60            # pause after a key before searching
UPDATE_EVERY = 2.0      # seconds between change-journal catch-ups while typing
FRAME_MS = 33           # one frame of the moving states, about 30 a second
FONT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")
FR_PRIVATE = 0x10       # AddFontResourceEx: for this process only

# --------------------------------------------------------------------------
# Fonts. Each role lists the faces to try in order, as "Family" or
# ("Family", "bold"). Windows names each weight of a variable font as a
# family of its own ("Bahnschrift SemiBold"), cut to 31 letters.
# --------------------------------------------------------------------------

MONO = ["JetBrains Mono", "Cascadia Mono", "Consolas"]
GROTESK = {  # Space Grotesk, with Bahnschrift standing in when it is not in src/fonts.
    400: ["Space Grotesk", "Bahnschrift", "Segoe UI"],     # It has no SemiBold, so 600 takes its Bold.
    500: ["Space Grotesk Medium", "Space Grotesk", "Bahnschrift", "Segoe UI"],
    600: [("Space Grotesk", "bold"), "Bahnschrift SemiBold", "Segoe UI Semibold"],
    700: [("Space Grotesk", "bold"), ("Bahnschrift", "bold"), ("Segoe UI", "bold")],
}
BRICOLAGE = {
    400: ["Bricolage Grotesque", "Segoe UI Variable Display", "Segoe UI"],
    700: [("Bricolage Grotesque", "bold"), ("Segoe UI Variable Display", "bold"), ("Segoe UI", "bold")],
}
INTER = {  # Inter Tight, with Segoe UI Variable standing in when it is not in src/fonts
    400: ["Inter Tight", "Segoe UI Variable Text", "Segoe UI"],
    500: ["Inter Tight Medium", "Inter Tight", "Segoe UI Variable Text", "Segoe UI"],
    600: ["Inter Tight SemiBold", ("Inter Tight", "bold"), "Segoe UI Variable Text Semibold", "Segoe UI Semibold"],
    700: [("Inter Tight", "bold"), ("Segoe UI Variable Text", "bold"), ("Segoe UI", "bold")],
}
GLYPHS = ["Segoe Fluent Icons", "Segoe MDL2 Assets"]  # stand-in icons until Windows hands over the real one

# role: (faces, size in pixels at 100 % scaling)
NIGHT_FONTS = {
    "entry": (GROTESK[500], 20), "name": (GROTESK[500], 15), "hit": (GROTESK[700], 15),
    "path": (MONO, 12), "ui": (GROTESK[500], 13), "ui_on": (GROTESK[600], 13),
    "count": (MONO, 12), "status": (MONO, 12), "kbd": (MONO, 11), "hint": (MONO, 12),
    "title": (GROTESK[600], 15), "line": (GROTESK[500], 14), "body": (GROTESK[400], 13),
    "kicker": (GROTESK[700], 11), "button": (GROTESK[600], 13), "glyph": (GLYPHS, 15),
    "tab": (GROTESK[500], 14), "tab_on": (GROTESK[500], 14), "drive": (GROTESK[700], 16),
    "term": (MONO, 13), "mono": (MONO, 12),
}
DAY_FONTS = {
    "entry": (BRICOLAGE[400], 20), "name": (BRICOLAGE[400], 15), "hit": (BRICOLAGE[700], 15),
    "path": (INTER[400], 12), "ui": (INTER[500], 13), "ui_on": (INTER[600], 13),
    "count": (INTER[500], 12), "status": (INTER[400], 12), "kbd": (INTER[600], 11), "hint": (INTER[500], 12),
    "title": (BRICOLAGE[700], 16), "line": (BRICOLAGE[400], 14), "body": (INTER[400], 13),
    "kicker": (INTER[700], 11), "button": (INTER[600], 13), "glyph": (GLYPHS, 15),
    "tab": (INTER[500], 13), "tab_on": (INTER[600], 13), "drive": (BRICOLAGE[700], 16),
    "term": (MONO, 13), "mono": (INTER[400], 12),
}

FONTS = {True: NIGHT_FONTS, False: DAY_FONTS}   # by the set's "dark"


# --------------------------------------------------------------------------
# Windows settings, fonts and colours
# --------------------------------------------------------------------------

def windows_dark_mode():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
            return winreg.QueryValueEx(k, "AppsUseLightTheme")[0] == 0
    except OSError:
        return False


def windows_animations_on():
    """False when Settings > Accessibility > Visual effects > Animation effects is off."""
    on = ctypes.c_int(1)
    try:
        ctypes.windll.user32.SystemParametersInfoW(0x1042, 0, ctypes.byref(on), 0)  # SPI_GETCLIENTAREAANIMATION
    except Exception:
        return True
    return bool(on.value)


def make_dpi_aware():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def colorref(colour):
    """'#RRGGBB' as the 0x00BBGGRR number Windows wants."""
    r, g, b = (int(colour[i:i + 2], 16) for i in (1, 3, 5))
    return r | g << 8 | b << 16


def style_title_bar(root, th):
    """The title bar in the window's own colours: dark or light to match, and
    on Windows 11 the caption, its text and the border in the theme's colours
    (older Windows ignores what it does not know)."""
    try:
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id())
        for attr, value in ((20, int(th["dark"])),                 # DWMWA_USE_IMMERSIVE_DARK_MODE
                            (34, colorref(th["border"])),          # DWMWA_BORDER_COLOR
                            (35, colorref(th["caption"])),         # DWMWA_CAPTION_COLOR
                            (36, colorref(th["caption_text"]))):   # DWMWA_TEXT_COLOR
            v = ctypes.c_int(value)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(v), ctypes.sizeof(v))
    except Exception:
        pass


def load_fonts():
    """Make the fonts in src/fonts usable by this process only: nothing is
    installed, and they are gone when the window closes. Returns the files
    loaded."""
    try:
        names = sorted(os.listdir(FONT_DIR))
    except OSError:
        return []
    add = ctypes.windll.gdi32.AddFontResourceExW
    return [n for n in names if n.lower().endswith((".ttf", ".otf"))
            and add(os.path.join(FONT_DIR, n), FR_PRIVATE, 0)]


def pick_family(stack, families):
    """The first face in stack that this PC has, as written there ("Family" or
    ("Family", weight)); the last one when it has none of them."""
    for face in stack:
        if (face if isinstance(face, str) else face[0]) in families:
            return face
    return stack[-1]


def make_fonts(root, th, s, fonts=None):
    """The fonts for a set, by role. Given the fonts made before, those are
    changed in place, and with them everything written in them."""
    families, fonts = set(tkfont.families(root)), fonts or {}
    for role, (stack, px) in FONTS[th["dark"]].items():
        face = pick_family(stack, families)
        family, weight = (face, "normal") if isinstance(face, str) else face
        how = {"family": family, "size": -max(1, round(px * s)), "weight": weight}
        if role in fonts:
            fonts[role].configure(**how)
        else:
            fonts[role] = tkfont.Font(root, **how)
    return fonts


def dress(w, th):
    """Give a widget the colours of a set. Its ground says which colour it
    lies on: the page unless it says otherwise, or the field for an entry."""
    kind = w.winfo_class()
    ground = th[getattr(w, "ground", "field" if kind == "Entry" else "page")]
    w.configure(bg=ground)
    if kind == "Entry":
        w.configure(fg=th["text"], insertbackground=th["cursor"], selectbackground=th["select_bg"],
                    selectforeground=th["select_text"], disabledbackground=ground, disabledforeground=th["sub"])
    elif kind == "Label":
        w.configure(fg=th["sub"])


def ease(p):
    """CSS cubic-bezier(.2, .8, .2, 1) at p: quick to start, slow to settle."""
    lo, hi = 0.0, 1.0
    for _ in range(20):
        u = (lo + hi) / 2
        if 0.6 * (1 - u) ** 2 * u + 0.6 * (1 - u) * u * u + u ** 3 < p:
            lo = u
        else:
            hi = u
    u = (lo + hi) / 2
    return 2.4 * (1 - u) ** 2 * u + 3 * (1 - u) * u * u + u ** 3


def clock(t):
    """'19:23' for a time today, '5 Dec 19:23' for an earlier day."""
    if time.strftime("%Y%m%d", time.localtime(t)) == time.strftime("%Y%m%d"):
        return time.strftime("%H:%M", time.localtime(t))
    return fs.when_text(t)


# --------------------------------------------------------------------------
# Drawing helpers
# --------------------------------------------------------------------------

class Sheet(tk.Canvas):
    """A canvas whose paint() draws everything on it anew, without making it
    anew. Tk never gives back all the memory of an item it deletes: the mouse
    crossing the results cost 15 KB a row, and a moving picture 130 MB an hour.
    So paint() clears and draws as on any canvas, and what it draws moves and
    recolours the items of last time. Only what is left over is deleted."""

    _drawn = ()       # [item, key, options] of every item paint() drew, in order
    _spare = None     # while painting: {key: those of last time not used yet}

    def __init_subclass__(cls, **kw):
        super().__init_subclass__(**kw)
        if "paint" in cls.__dict__:
            cls.paint = cls._reusing(cls.paint)

    @staticmethod
    def _reusing(paint):
        @functools.wraps(paint)
        def painted(self, *a, **kw):
            if self._spare is not None:   # called by a paint() of its own
                return paint(self, *a, **kw)
            before, self._drawn, self._spare, self._in_order = self._drawn, [], {}, True
            for one in before:
                self._spare.setdefault(one[1], collections.deque()).append(one)
            self._before = before
            left = before
            try:
                done = paint(self, *a, **kw)
                left = [one for ones in self._spare.values() for one in ones]
                return done
            except BaseException:   # which items are half changed is anyone's guess: start anew next time
                left, self._drawn = before + self._drawn, []
                raise
            finally:
                self._spare, self._before = None, ()
                for one in left:
                    super(Sheet, self).delete(one[0])
        return painted

    def delete(self, *tags):
        if self._spare is None or tags not in (("all",), ("art",)):   # else paint() is clearing first: see _reusing
            super().delete(*tags)

    def _item(self, make, xy, options):
        if self._spare is None:
            return make(self, *xy, **options)
        # The tags are in the key because Tk tells an item its mouse has come or gone by the tags it has then.
        key = make, frozenset(options), options.get("tags", ())
        ones = self._spare.get(key)
        if ones:
            one = ones.popleft()
            item, _key, old = one
            self.coords(item, *xy)
            new = {k: v for k, v in options.items() if v != old[k]}
            if new:
                self.itemconfigure(item, **new)
            one[2] = options
            at = len(self._drawn)
            self._in_order = self._in_order and self._before[at] is one
            if not self._in_order:   # keep what is drawn later on top
                self.tag_raise(item)
        else:
            item, self._in_order = make(self, *xy, **options), False
            one = [item, key, options]
        self._drawn.append(one)
        return item

    def create_arc(self, *xy, **options):
        return self._item(tk.Canvas.create_arc, xy, options)

    def create_image(self, *xy, **options):
        return self._item(tk.Canvas.create_image, xy, options)

    def create_line(self, *xy, **options):
        return self._item(tk.Canvas.create_line, xy, options)

    def create_oval(self, *xy, **options):
        return self._item(tk.Canvas.create_oval, xy, options)

    def create_polygon(self, *xy, **options):
        return self._item(tk.Canvas.create_polygon, xy, options)

    def create_rectangle(self, *xy, **options):
        return self._item(tk.Canvas.create_rectangle, xy, options)

    def create_text(self, *xy, **options):
        return self._item(tk.Canvas.create_text, xy, options)


def rounded(canvas, x1, y1, x2, y2, r, **kw):
    r = max(0, min(r, (x2 - x1) / 2, (y2 - y1) / 2))
    pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2,
           x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
    return canvas.create_polygon(pts, smooth=True, **kw)


def fit(text, font, width, keep_end=True):
    """Shorten text with an ellipsis so it fits in width pixels."""
    if font.measure(text) <= width:
        return text

    def cut(n):
        return ("…" + text[len(text) - n:]) if keep_end else (text[:n] + "…")

    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if font.measure(cut(mid)) <= width:
            lo = mid
        else:
            hi = mid - 1
    return cut(lo)


match_spans = wd.match_spans


def fit_match(text, font, width, spans):
    """Shorten text to fit, keeping the first match in sight: the end is cut,
    or both ends when the match would be cut with it. Returns the text to
    draw and the spans as they are in it."""
    shown = fit(text, font, width, keep_end=False)
    cut = len(shown) - 1 if shown != text else len(text)
    if spans and spans[0][1] > cut:
        a, b = spans[0]
        start = a
        while start > 0 and font.measure("…" + text[start - 1:b] + "…") <= width * 0.7:
            start -= 1
        shown = "…" + fit(text[start:], font, max(1, width - font.measure("…")), keep_end=False)
        spans = [(x - start + 1, y - start + 1) for x, y in spans if x >= start]
        cut = len(shown) - 1 if shown[1:] != text[start:] else len(shown)
    return shown, [(x, min(y, cut)) for x, y in spans if x < cut]


def day_text(t):
    """When a file last changed: '14:05' today, '3 Dec' this year, else '3 Dec 2024'."""
    if t is None:
        return ""
    try:
        then, now = time.localtime(t), time.localtime()
    except (OSError, OverflowError, ValueError):   # a date Windows can't have meant
        return ""
    if then[:3] == now[:3]:
        return time.strftime("%H:%M", then)
    return f"{then.tm_mday} {time.strftime('%b' if then.tm_year == now.tm_year else '%b %Y', then)}"


def key_width(font, text, s):
    return font.measure(text) + 10 * s + 2 * max(1, round(s))


def keycap(c, x, cy, text, font, th, s, bg, anchor="w", tags=()):
    """A key as it looks on the keyboard (Esc, Enter, Ctrl), its bottom edge
    thicker. bg is what it sits on. Returns its width."""
    b = max(1, round(s))
    w, h = key_width(font, text, s), font.metrics("linespace") + 2 * s + 3 * b
    x1 = x - w if anchor == "e" else x
    y1, y2 = cy - h / 2, cy + h / 2
    rounded(c, x1, y1, x1 + w, y2, 5 * s, fill=th["kbd_line"], outline="", tags=tags)
    rounded(c, x1 + b, y1 + b, x1 + w - b, y2 - 2 * b, 4 * s, fill=th["kbd_bg"] or bg, outline="", tags=tags)
    c.create_text(x1 + w / 2, cy - b / 2, text=text, font=font, fill=th["kbd_text"], tags=tags)
    return w


def draw_field(c, x1, y1, x2, y2, th, s, tags=()):
    """A search field's box: the light theme's has an orange edge and a
    shadow, the dark one's a thin line."""
    line = th["field_line_w"] * s
    if th["field_shadow"]:
        rounded(c, x1, y1 + 2 * s, x2, y2 + 2 * s, 12 * s, fill=th["field_shadow"], outline="", tags=tags)
    rounded(c, x1, y1, x2, y2, 12 * s, fill=th["field_line"], outline="", tags=tags)
    rounded(c, x1 + line, y1 + line, x2 - line, y2 - line, 12 * s - line, fill=th["field"], outline="", tags=tags)


def draw_segments(c, x, cy, items, th, s, fonts, h=28, tags=()):
    """A row of choices in a track, the chosen one raised: items are (tag,
    text, on). Each part is tagged with its own tag. Returns where it ends."""
    on_font, off_font = fonts["ui_on"], fonts["ui"]
    h, pad = h * s, 3 * s
    widths = [on_font.measure(text) + 24 * s for _, text, _ in items]   # the same width on or off
    end = x + 2 * pad + sum(widths) + 2 * s * (len(items) - 1)
    rounded(c, x, cy - h / 2 - pad, end, cy + h / 2 + pad, 10 * s, fill=th["track"],
            outline=th["track_line"] or "", tags=tags)
    bx = x + pad
    for (tag, text, on), bw in zip(items, widths):
        t = tuple(tags) + (tag,)
        if on:
            if th["pill_shadow"]:
                rounded(c, bx, cy - h / 2 + s, bx + bw, cy + h / 2 + s, 7 * s, fill=th["pill_shadow"], outline="",
                        tags=t)
            rounded(c, bx, cy - h / 2, bx + bw, cy + h / 2, 7 * s, fill=th["pill"], outline="", tags=t)
        else:  # filled, so a click anywhere on it counts
            c.create_rectangle(bx, cy - h / 2, bx + bw, cy + h / 2, fill=th["track"], outline="", tags=t)
        c.create_text(bx + bw / 2, cy, text=text, font=on_font if on else off_font,
                      fill=th["text"] if on else th["sub"], tags=t)
        bx += bw + 2 * s
    return end


def chip_width(text, th, s, font, icon=None):
    return 12 * s + (22 * s if icon else 0) + font.measure(text) + 26 * s


def draw_arrow(c, x, cy, s, colour, is_open=False, tags=()):
    """The arrow on whatever opens a menu: down, or up while the menu is open."""
    d = -1.5 * s if is_open else 1.5 * s
    c.create_line(x + 2 * s, cy - d, x + 5 * s, cy + d, x + 8 * s, cy - d, fill=colour, width=max(1, 1.5 * s),
                  capstyle="round", joinstyle="round", tags=tags)


def draw_chip(c, x, cy, text, th, s, font, on=False, icon=None, tags=(), hot=False, is_open=False):
    """A choice that opens a menu: its words, then an arrow. on: something
    other than the usual is chosen. hot: the pointer is on it. Returns where
    it ends."""
    h, end = th["toggle_h"] * s, x + chip_width(text, th, s, font, icon)
    ink = th["text"] if on or hot or is_open else th["sub"]
    fill = th["pill"] if on else th["toggle_bg"]
    rounded(c, x, cy - h / 2, end, cy + h / 2, 10 * s, fill=mix(fill, th["sel"], 0.7) if hot or is_open else fill,
            outline=th["field_line"] if is_open else th["toggle_line"], tags=tags)
    if icon:
        draw_tab_icon(c, icon, x + 11 * s, cy - 7 * s, 0.9 * s, th["sub"], tags)
    c.create_text(x + 12 * s + (22 * s if icon else 0), cy, anchor="w", text=text, font=font, fill=ink, tags=tags)
    draw_arrow(c, end - 21 * s, cy, s, ink, is_open, tags)
    return end


def draw_check(c, x, cy, text, on, th, s, font, tags=()):
    """An on/off box with its words, in a rounded outline. Returns where it ends."""
    h, box = th["toggle_h"] * s, 14 * s
    end = x + 12 * s + box + 8 * s + font.measure(text) + 12 * s
    rounded(c, x, cy - h / 2, end, cy + h / 2, 10 * s, fill=th["toggle_bg"], outline=th["toggle_line"], tags=tags)
    bx = x + 12 * s
    if on:
        rounded(c, bx, cy - box / 2, bx + box, cy + box / 2, 3 * s, fill=th["box_on"], outline="", tags=tags)
        c.create_line(bx + 3.5 * s, cy + 0.5 * s, bx + 6 * s, cy + 3 * s, bx + 10.5 * s, cy - 2.5 * s,
                      fill=th["box_check"], width=max(1, 2 * s), capstyle="round", joinstyle="round", tags=tags)
    else:
        rounded(c, bx, cy - box / 2, bx + box, cy + box / 2, 3 * s, fill=th["toggle_bg"], outline=th["box_line"],
                width=max(1, round(1.5 * s)), tags=tags)
    c.create_text(bx + box + 8 * s, cy, anchor="w", text=text, font=font, fill=th["text"] if on else th["sub"],
                  tags=tags)
    return end


def draw_button(c, x1, cy, label, th, s, font, filled=True, tags=(), h=34, anchor="w"):
    """A button: filled in the main colour, or outlined. Returns its width."""
    w, h = font.measure(label) + 28 * s, h * s
    if anchor == "e":
        x1 -= w
    if filled:
        rounded(c, x1, cy - h / 2, x1 + w, cy + h / 2, 9 * s, fill=th["button"], outline="", tags=tags)
        c.create_text(x1 + w / 2, cy, text=label, font=font, fill=th["button_text"], tags=tags)
    else:
        rounded(c, x1, cy - h / 2, x1 + w, cy + h / 2, 9 * s, fill=th["kbd_bg"] or th["list_bg"],
                outline=th["kbd_line"], width=max(1, s), tags=tags)
        c.create_text(x1 + w / 2, cy, text=label, font=font, fill=th["text"], tags=tags)
    return w


def sonar_mark(c, x, y, size, dot, arcs, tags=()):
    """Sonar's mark, a dot sending out two arcs, in the size x size box at (x, y)."""
    k = size / 22
    cx, cy = x + 5 * k, y + 17 * k
    c.create_oval(cx - 2.5 * k, cy - 2.5 * k, cx + 2.5 * k, cy + 2.5 * k, fill=dot, outline="", tags=tags)
    for r in (7, 13):
        c.create_arc(cx - r * k, cy - r * k, cx + r * k, cy + r * k, start=0, extent=90, style="arc",
                     outline=arcs, width=max(1, 2 * k), tags=tags)


def logo_image(px, master=None):
    """Sonar's logo about px pixels across: the frame of src/sonar.ico nearest
    that size. Each frame is a PNG, which Tk reads as it is. None when the
    file is missing or unreadable, and the window draws sonar_mark instead."""
    try:
        with open(fs.ICON, "rb") as f:
            data = f.read()
        frames = []
        for i in range(struct.unpack_from("<H", data, 4)[0]):
            width, _, _, _, _, _, size, offset = struct.unpack_from("<BBBBHHII", data, 6 + 16 * i)
            if data[offset:offset + 4] == b"\x89PNG":
                frames.append((abs((width or 256) - px), data[offset:offset + size]))
        best = min(frames, key=lambda frame: frame[0])[1]
    except (OSError, struct.error, ValueError):
        return None
    return tk.PhotoImage(master=master, data=base64.b64encode(best).decode("ascii"))


def draw_sweep(c, cx, cy, t, th, s, moving, big=32):
    """Dark, nothing found: a radar sweep turning over empty water.
    Returns where the front of the sweep points, in degrees."""
    big, n, span = big * s, 12, 100.0
    lead = 90 - (t / 3.2 % 1) * 360 if moving else 60.0
    for k in range(n):
        c.create_arc(cx - big, cy - big, cx + big, cy + big, start=lead + k * span / n, extent=span / n + 1,
                     style="pieslice", outline="", fill=mix(th["list_bg"], th["accent"], 0.45 * (1 - k / n)))
    c.create_oval(cx - big, cy - big, cx + big, cy + big, outline=th["ring"])
    c.create_oval(cx - big / 2, cy - big / 2, cx + big / 2, cy + big / 2, outline=th["ring_inner"])
    return lead


BLIPS = ((62, 0.72), (20, 0.42), (-28, 0.80), (-95, 0.55), (-150, 0.30), (-172, 0.84), (128, 0.60))   # angle, distance


def draw_radar(c, cx, cy, t, th, s, moving):
    """An index being built, in both themes: the radar turns, and what it
    passes over lights up and fades until it comes round again."""
    lead = draw_sweep(c, cx, cy, t, th, s, moving, big=44)
    for angle, out in BLIPS:
        glow = 1 - ((angle - lead) % 360) / 360 * 1.15   # 1 as the sweep passes, gone just before the next
        if glow > 0.05:
            x, y = cx + 44 * s * out * math.cos(math.radians(angle)), cy - 44 * s * out * math.sin(math.radians(angle))
            r = (1.8 + 1.4 * glow) * s
            c.create_oval(x - r, y - r, x + r, y + r, fill=mix(th["list_bg"], th["accent"], glow), outline="")


def draw_buoy(c, cx, top, t, th, s, moving):
    """Getting ready, in both themes: the buoy bobs on its waterline and its
    light blinks, green at night. Drawn in the 200 x 118 box of the approved
    still. In the dark its edge is the water's own colour, so its bands stand
    apart with no outline, and its mast is as light as the sea line."""
    w = 2 * math.pi * t / 2.4 if moving else 0.0
    bob = 2.5 * math.sin(w) if moving else 0.0
    tilt = math.radians(3 * math.sin(w + 0.9)) if moving else 0.0
    ox, oy = cx - 100 * s, top - 6 * s
    cos, sin = math.cos(tilt), math.sin(tilt)

    def pts(*xy):  # points of the buoy, bobbed and tilted about the middle of its waterline (100, 84)
        out = []
        for x, y in zip(xy[::2], xy[1::2]):
            dx, dy = x - 100, y - 84
            out += [ox + (100 + dx * cos - dy * sin) * s, oy + (84 + dx * sin + dy * cos + bob) * s]
        return out

    edge, sea, band_c = th["buoy_edge"], th["buoy_sea"], th["buoy"]
    lamp_edge = sea if th["dark"] else edge
    keel = 4 if th["dark"] else 0   # with no outline to close the gap, the base sits deeper in the water
    for rx, ry, colour, grow in ((30, 6, th["ripple"], 2), (50, 10, th["ripple_far"], 3)):
        rx += grow * math.sin(w) if moving else 0
        c.create_oval(ox + (100 - rx) * s, oy + (87 - ry) * s, ox + (100 + rx) * s, oy + (87 + ry) * s,
                      outline=colour, width=max(1, 1.5 * s))
    c.create_line(*pts(100, 30, 100, 17), fill=lamp_edge, width=2.5 * s, capstyle="round")
    lx, ly = pts(100, 13)
    glow = (1 + math.sin(2 * math.pi * t / 1.6)) / 2 if moving else 0.0
    c.create_oval(lx - 4 * s, ly - 4 * s, lx + 4 * s, ly + 4 * s, outline=lamp_edge, width=2 * s,
                  fill=mix(th["buoy_lamp_off"], th["buoy_lamp"], glow))
    for band, fill in (((90, 52, 94, 32, 106, 32, 110, 52), band_c),
                       ((86, 66, 90, 52, 110, 52, 114, 66), th["buoy_white"]),
                       ((82 - keel / 4, 84 + keel, 86, 66, 114, 66, 118 + keel / 4, 84 + keel), band_c)):
        c.create_polygon(*pts(*band), fill=fill, outline=edge, width=2.5 * s, joinstyle="round")
    wave = []
    for x in range(40, 161, 3):
        wave += [ox + x * s, oy + (88 - 2 * math.sin(2 * math.pi * (x - 40) / 30 - w)) * s]
    c.create_line(*wave, fill=sea, width=2.5 * s, capstyle="round", smooth=True)


def draw_drive(c, cx, top, th, s, dot):
    """A drive, for a drive with no index (its light in the accent colour)
    or one Sonar can't search (its light out). Drawn in an 84 x 60 box."""
    ox = cx - 42 * s
    rounded(c, ox + 6 * s, top + 14 * s, ox + 78 * s, top + 48 * s, 7 * s, fill="", outline=th["ring"],
            width=2 * s)
    c.create_line(ox + 16 * s, top + 38 * s, ox + 44 * s, top + 38 * s, fill=th["ring"], width=2 * s,
                  capstyle="round")
    c.create_oval(ox + 60.5 * s, top + 34.5 * s, ox + 67.5 * s, top + 41.5 * s, fill=dot, outline="")


def draw_waves(c, cx, top, t, th, s, moving):
    """Light, nothing found: two swells rolling past an empty sea. Each one
    fades in and out of the panel's colour, so neither stops dead."""
    ox = cx - 100 * s
    for y, x0, x1, amp, colour, speed in ((10, 10, 190, 2.5, th["wave"], 1.0),
                                          (24, 30, 174, 2.0, th["ripple_far"], -0.7)):
        phase = 2 * math.pi * t * speed / 3 if moving else 0.0
        pts = [(ox + x * s, top + (y - amp * math.sin(2 * math.pi * (x - x0) / 36 + phase)) * s)
               for x in range(x0, x1 + 1, 3)]
        for i, ((xa, ya), (xb, yb)) in enumerate(zip(pts, pts[1:])):
            u = (i + 0.5) / (len(pts) - 1)   # how far along the swell, 0 to 1
            c.create_line(xa, ya, xb, yb, width=2 * s, capstyle="round",
                          fill=mix(th["list_bg"], colour, min(1.0, u / 0.25, (1 - u) / 0.25)))


# --------------------------------------------------------------------------
# The search thread
# --------------------------------------------------------------------------

class Searcher(threading.Thread):
    """Owns its own connection to the index. submit() replaces whatever is
    waiting and stops a search still running; results go to on_done on the
    window's thread. more() fetches the next page of the last search, for
    on_more. on_status hears how getting ready goes: "setup" (adding
    the name index, once), "catching_up" with when the index last caught up,
    "ready" with the note from the catch-up, and "error" with what went wrong."""

    def __init__(self, drive, post, on_status, on_done, on_more=None):
        super().__init__(daemon=True)
        self.drive, self.post, self.on_status, self.on_done = drive, post, on_status, on_done
        self.on_more, self.last = on_more, None   # last: (seq, what search returned), its rest still to be shown
        self.jobs = queue.Queue()
        self.latest = 0
        self.con = None
        self.searching = False
        self.last_update = 0.0
        self.update_note = None   # after each catch-up: {"gap": ..., "error": ..., "at": when it caught up}

    def submit(self, seq, q, folder=None, kind=None, sort="best"):
        """Search for q, a words.Query."""
        self.latest = seq
        self.jobs.put((seq, q, folder, kind, sort))
        if self.searching and self.con is not None:
            self.con.interrupt()

    def more(self, seq):
        self.jobs.put(seq)

    def stop(self):
        self.latest = None
        self.jobs.put(None)
        if self.searching and self.con is not None:
            self.con.interrupt()

    def _next_job(self):
        """The newest search waiting, else a page asked for, else (None) the end."""
        jobs = [self.jobs.get()]
        while not self.jobs.empty():
            jobs.append(self.jobs.get_nowait())
        if None in jobs:
            return None
        return ([j for j in jobs if isinstance(j, tuple)] or jobs)[-1]

    def _more(self, seq):
        if not self.last or self.last[0] != seq:
            return
        r = self.last[1]
        rows = fs.take_page(r, PAGE, True)
        self.post(lambda total=r["total"], left=bool(r["rest"]): self.on_more(seq, rows, total, left))

    def _catch_up(self):
        try:
            st = fs.update(self.con, self.drive)
        except sqlite3.OperationalError:
            return  # interrupted or busy: try again next time
        except OSError as e:  # the journal could not be read: search the index as it is
            self.last_update = time.time()
            self.update_note = {"gap": None, "error": str(e.strerror or e), "at": None}
            return
        self.last_update = time.time()
        self.update_note = {"gap": st.get("gap"), "error": None, "at": self.last_update}

    def run(self):
        try:
            self.con = fs.open_index(self.drive)
            if not fs.has_fts(self.con):
                self.post(lambda: self.on_status("setup"))
                fs.ensure_fts(self.con)
            since = fs.read_meta(self.con).get("updated")
            self.post(lambda: self.on_status("catching_up", float(since) if since else None))
            self._catch_up()
            note = self.update_note
            self.post(lambda: self.on_status("ready", note))
            while True:
                job = self._next_job()
                if job is None:
                    break
                if not isinstance(job, tuple):
                    self._more(job)
                    continue
                seq, q, folder, kind, sort = job
                if seq != self.latest:
                    continue
                if time.time() - self.last_update > UPDATE_EVERY:
                    self._catch_up()
                try:
                    self.searching = True
                    if seq != self.latest:
                        continue
                    r = fs.find(self.con, self.drive, q, guess=folder is None, in_folder=folder, kind=kind, sort=sort,
                                limit=PAGE, check=True, cancel=lambda seq=seq: seq != self.latest)
                except fs.Cancelled:
                    continue
                except sqlite3.OperationalError as e:
                    if "interrupt" in str(e).lower():
                        continue
                    raise
                except OSError as e:  # the folder was deleted or renamed while the window was open
                    msg = f"Could not search in {folder}: {str(e.strerror or e).rstrip('.')}."
                    self.post(lambda seq=seq, msg=msg: self.on_done(seq, {"error": msg}))
                    continue
                finally:
                    self.searching = False
                self.last = seq, r
                shown = dict(r, results=list(r["results"]), rest=None, more=bool(r["rest"]), note=self.update_note)
                self.post(lambda seq=seq, r=shown: self.on_done(seq, r))
        except Exception:
            err = traceback.format_exc()
            self.post(lambda: self.on_status("error", err.strip().splitlines()[-1]))
            _log_error(err)
        finally:
            if self.con is not None:
                self.con.close()


# --------------------------------------------------------------------------
# Real Windows icons, fetched off the window's thread
# --------------------------------------------------------------------------

class Icons(threading.Thread):
    """Fetches the icon Windows shows for each result on its own thread, so
    typing never waits for the shell. Files of one type share one icon;
    programs, shortcuts and folders each get their own (see shellicon), so
    only the KEEP used last are kept: each one holds a Windows graphics handle,
    and a program can have 10,000."""

    KEEP = 500      # many more than there are rows on any screen

    def __init__(self, size, post):
        super().__init__(daemon=True)
        self.size, self.post = size, post
        self.images = {}        # key -> PhotoImage, or None when the shell had nothing; the one used last is last
        self.asked = set()
        self.jobs = queue.LifoQueue()   # newest first: the rows on screen now
        self.fresh = False

    def get(self, path, is_dir):
        """The icon if it is ready; otherwise asks for it once and returns None."""
        key = shellicon.cache_key(path, is_dir)
        if key in self.images:
            img = self.images[key] = self.images.pop(key)
            return img
        if key not in self.asked:
            self.asked.add(key)
            self.jobs.put((key, path))
        return None

    def stop(self):
        self.jobs.put(None)

    def run(self):
        shellicon.init_thread()
        while True:
            job = self.jobs.get()
            if job is None:
                return
            key, path = job
            try:
                data = shellicon.icon_png(path, self.size)
            except Exception:
                data = None
            self.post(lambda key=key, data=data: self._store(key, data))

    def _store(self, key, data):
        # On the window's thread (Tk images may only be made there).
        try:
            self.images[key] = tk.PhotoImage(data=base64.b64encode(data).decode("ascii")) if data else None
        except tk.TclError:
            self.images[key] = None
        while len(self.images) > self.KEEP:
            old = next(iter(self.images))
            del self.images[old]
            self.asked.discard(old)   # asked for again if its row comes back
        self.fresh = True


# --------------------------------------------------------------------------
# The result list
# --------------------------------------------------------------------------

class ResultList(Sheet):
    """The results, drawn by hand: only the rows on screen are drawn, each
    with the icon Windows shows for the file, its name with the matched
    letters marked, and its folder under it. With no rows to show it shows a
    state instead (getting ready, start typing, nothing found, an error);
    the getting-ready and nothing-found states move."""

    def __init__(self, master, app, icons=None):
        th, s = app.th, app.s
        super().__init__(master, bg=th["list_bg"], highlightthickness=0, bd=0, takefocus=0)
        self.ground = "list_bg"   # see dress
        self.app, self.th, self.fonts, self.s, self.icons = app, th, app.fonts, s, icons
        self.items, self.terms, self.sel, self.hover, self.top = [], [], -1, -1, 0
        self.info, self.mouse_y, self.on_end = {}, 0, None   # on_end: called as the last rows come near
        self.row_h = int(th["row_h"] * s)
        self.state, self.title, self.body, self.action_label, self.action = "start", "", "", None, None
        self.motion, self.anim_id, self.t0, self.drag = True, None, time.monotonic(), None
        self.bind("<Configure>", lambda e: self.draw())
        self.bind("<MouseWheel>", self._wheel)
        self.bind("<Button-1>", self._press)
        self.bind("<B1-Motion>", self._drag)
        self.bind("<ButtonRelease-1>", lambda e: setattr(self, "drag", None))
        self.bind("<Double-Button-1>", self._double)
        self.bind("<Button-3>", self._right)
        self.bind("<Motion>", self._motion)
        self.bind("<Leave>", lambda e: self._set_hover(-1))
        self.tag_bind("action", "<Button-1>", lambda e: self.action and self.action())
        self.tag_bind("action", "<Enter>", lambda e: self.configure(cursor="hand2"))
        self.tag_bind("action", "<Leave>", lambda e: self.configure(cursor=""))

    # what is shown
    def set_items(self, items, terms=(), info=None, keep=False):
        """info: {path: (size, time changed)} for the rows that have it. keep:
        the same search again, so stay on the chosen row and where the list was."""
        chosen, top = self.selected(), self.top
        self.items, self.terms, self.info = items, list(terms), info or {}
        self.state, self.title, self.body, self.action_label, self.action = "results", "", "", None, None
        self.sel, self.hover, self.top = (0 if items else -1), -1, 0
        if keep and chosen in items:
            self.sel, self.top = items.index(chosen), min(top, self._max_top())
        self._restart()

    def add_items(self, items):
        self.items = self.items + items
        self.draw()

    def show_state(self, state, title="", body="", action_label=None, action=None):
        """state is loading, building (an index), start, nothing, error, noindex (a drive with no
        index yet) or blocked (a drive Sonar can't search); action_label and
        action make a button."""
        if state != self.state:
            self.t0 = time.monotonic()
        self.items, self.sel, self.hover, self.top = [], -1, -1, 0
        self.state, self.title, self.body, self.action_label, self.action = state, title, body, action_label, action
        self._restart()

    def selected(self):
        return self.items[self.sel] if 0 <= self.sel < len(self.items) else None

    # moving states
    def _restart(self):
        self.stop_anim()
        self.configure(cursor="")
        self.draw()
        if self.motion and self.state in ("loading", "building", "nothing"):
            self.anim_id = self.after(FRAME_MS, self._frame)

    def _frame(self):
        self.anim_id = None
        if self.app.root.state() != "iconic":  # minimised: there is nothing to see
            self.draw()
        self.anim_id = self.after(FRAME_MS, self._frame)

    def stop_anim(self):
        if self.anim_id:
            self.after_cancel(self.anim_id)
            self.anim_id = None

    # scrolling and the mouse
    def _total(self):
        return len(self.items) * self.row_h

    def _max_top(self):
        return max(0, self._total() - self.winfo_height())

    def scroll_to(self, top):
        self.top = int(min(max(0, top), self._max_top()))
        if self.hover >= 0:   # the mouse is still, the rows are not
            self.hover = self._index_at(self.mouse_y)
        self.draw()
        if self.on_end and self.top + 3 * self.winfo_height() >= self._total():
            self.on_end()

    def _wheel(self, e):
        self.scroll_to(self.top - (e.delta / 120) * self.row_h * 2)

    def step(self, delta):
        """Move the selection delta rows (not move(): that is Tk's, for moving drawn items)."""
        if not self.items:
            return
        self.sel = min(max(0, self.sel + delta), len(self.items) - 1)
        y, h = self.sel * self.row_h, self.winfo_height()
        if y < self.top:
            self.top = y
        elif y + self.row_h > self.top + h:
            self.top = y + self.row_h - h
        self.scroll_to(self.top)

    def page(self):
        """How many rows a Page Down moves: what is on screen, less one to keep the place."""
        return max(1, self.winfo_height() // self.row_h - 1)

    def _index_at(self, y):
        i = int((y + self.top) // self.row_h)
        return i if 0 <= i < len(self.items) else -1

    def _on_bar(self, x):
        return self._total() > self.winfo_height() and x >= self.winfo_width() - 14 * self.s

    def _bar(self, h):
        """The scrollbar's top and length."""
        total = self._total()
        size = max(28 * self.s, h * h / total)
        return (h - size) * self.top / max(1, total - h), size

    def _press(self, e):
        self.drag = None
        if self.state != "results":
            return
        if self._on_bar(e.x):
            h = self.winfo_height()
            y, size = self._bar(h)
            if not y <= e.y <= y + size:  # beside the bar: jump there
                self.scroll_to((e.y - size / 2) / max(1, h - size) * self._max_top())
            self.drag = (e.y, self.top)
            return
        i = self._index_at(e.y)
        if i >= 0:
            self.sel = i
            self.draw()

    def _drag(self, e):
        if self.drag:
            h = self.winfo_height()
            y0, top0 = self.drag
            self.scroll_to(top0 + (e.y - y0) * self._max_top() / max(1, h - self._bar(h)[1]))

    def _double(self, e):
        if self.state == "results" and not self._on_bar(e.x) and self._index_at(e.y) >= 0:
            self.app.open_selected(False)

    def _right(self, e):
        if self.state == "results" and not self._on_bar(e.x):
            self._press(e)
            if self.selected():
                self.app.menu_at(e)

    def _motion(self, e):
        self.mouse_y = e.y
        self._set_hover(-1 if self._on_bar(e.x) else self._index_at(e.y))

    def _set_hover(self, i):
        if i != self.hover:
            self.hover = i
            if self.state == "results":
                self.draw()

    # drawing
    def draw(self):
        self.paint(self.winfo_width(), self.winfo_height())

    def paint(self, w, h):
        """Draw at w x h pixels: draw() passes the canvas's own size."""
        self.delete("all")
        if w <= 1 or h <= 1:
            return
        if self.state != "results":
            self._draw_state(w, h)
            return
        th, s, rh = self.th, self.s, self.row_h
        over = self._total() > h
        right = w - (12 * s if over else 0)
        for i in range(max(0, self.top // rh), min(len(self.items), (self.top + h) // rh + 1)):
            y = i * rh - self.top
            sel = i == self.sel
            if (sel or i == self.hover) and self.selectable(i):
                rounded(self, 0, y + 1, right, y + rh - 1, th["row_r"] * s,
                        fill=th["sel"] if sel else th["hover"], outline="")
            self.draw_row(i, y, right, sel)
        if over:
            y, size = self._bar(h)
            rounded(self, w - 6 * s, y + 2 * s, w - 2 * s, y + size - 2 * s, 2 * s, fill=th["bar"], outline="")

    def selectable(self, i):
        """Whether row i lights up when chosen or under the mouse."""
        return True

    def draw_row(self, i, y, right, sel):
        """Row i, its top at y, up to right: a file's icon, its name and its folder."""
        th, s, f, rh = self.th, self.s, self.fonts, self.row_h
        pad = th["row_pad"] * s
        icon_x, text_x = pad + 12 * s, pad + 36 * s
        path, is_dir = self.items[i]
        cy = y + rh / 2
        img = self.icons.get(path, is_dir) if self.icons else None
        if img:
            self.create_image(icon_x, cy, image=img)
        else:  # until Windows hands over the real icon, or if it has none
            self.create_text(icon_x, cy, text="\ue8b7" if is_dir else "\ue8a5", font=f["glyph"], fill=th["glyph"])
        folder, name = path.rsplit("\\", 1)
        end = self._facts(path, right - pad, cy, text_x, sel)
        if sel:
            end = self._hint(end, cy, text_x)
        room = max(10, end - text_x)
        self._draw_name(text_x, cy - 8.5 * s, name, room, th["text_sel"] if sel else th["text"])
        self.create_text(text_x, cy + 10 * s, anchor="w", text=fit(folder + "\\", f["path"], room),
                         font=f["path"], fill=th["sub_sel"] if sel else th["sub"])

    def _facts(self, path, end, cy, text_x, sel):
        """The file's size and when it last changed, in two columns at the
        right when there is room. Returns where the rest of the row must stop."""
        size, when = self.info.get(path) or (None, None)
        s, f, ink = self.s, self.fonts["path"], self.th["sub_sel" if sel else "sub"]
        if not self.info or end - text_x < 440 * s:
            return end
        self.create_text(end, cy, anchor="e", text=day_text(when), font=f, fill=ink)
        self.create_text(end - 96 * s, cy, anchor="e", text="" if size is None else fs.rs._size(size), font=f, fill=ink)
        return end - 176 * s

    def _hint(self, end, cy, text_x, label="Show in folder"):
        """The label and the Enter key at the right of the selected row, when
        there is room for them. Returns where the name must stop."""
        th, s, f = self.th, self.s, self.fonts
        width = f["hint"].measure(label) + 6 * s + key_width(f["kbd"], "Enter", s)
        if end - width - text_x < 200 * s:
            return end
        kw = keycap(self, end, cy, "Enter", f["kbd"], th, s, th["sel"], anchor="e")
        self.create_text(end - kw - 6 * s, cy, anchor="e", text=label, font=f["hint"], fill=th["hint"])
        return end - width - 16 * s

    def spans(self, name):
        return wd.match_spans(name, self.terms)

    def _draw_name(self, x, y, name, room, colour, marked=True, small=False):
        """The name, with the letters the search matched marked: green in the
        dark theme, bold over a highlighter stroke in the light one. small:
        in the size of the other lines. Returns how wide it is."""
        th, plain, bold = self.th, self.fonts["name"], self.fonts["hit"]
        if small:
            plain, bold = self.fonts["ui"], self.fonts["ui_on"]
        shown, spans = fit_match(name, bold, room, self.spans(name) if marked else [])
        pieces, pos, start = [], 0, x
        for a, b in spans:
            pieces += [(shown[pos:a], False), (shown[a:b], True)]
            pos = b
        pieces.append((shown[pos:], False))
        line = bold.metrics("linespace")
        for text, hit in pieces:
            if not text:
                continue
            font = bold if hit else plain
            width = font.measure(text)
            if hit and th["hit_mark"]:
                self.create_rectangle(x, y - line / 2 + line * 0.56, x + width, y + line / 2,
                                      fill=th["hit_mark"], outline="")
            self.create_text(x, y, anchor="w", text=text, font=font, fill=th["hit"] if hit else colour)
            x += width
        return x - start

    def _art(self):
        """(height, draw) for the picture over a state's words, or None."""
        th, s, dark = self.th, self.s, self.th["dark"]
        if self.state == "loading":
            return 96, lambda cx, top, t, m: draw_buoy(self, cx, top, t, th, s, m)
        if self.state == "building":
            return 92, lambda cx, top, t, m: draw_radar(self, cx, top + 46 * s, t, th, s, m)
        if self.state == "nothing":
            if dark:
                return 66, lambda cx, top, t, m: draw_sweep(self, cx, top + 33 * s, t, th, s, m)
            return 32, lambda cx, top, t, m: draw_waves(self, cx, top, t, th, s, m)
        if self.state in ("noindex", "blocked"):
            dot = th["accent"] if self.state == "noindex" else th["ring"]
            return 60, lambda cx, top, t, m: draw_drive(self, cx, top, th, s, dot)
        if self.state == "start":
            logo = self.app.logo_big
            if logo:
                return 48, lambda cx, top, t, m: self.create_image(cx, top + 24 * s, image=logo)
            return 44, lambda cx, top, t, m: sonar_mark(self, cx - 22 * s, top, 44 * s, th["mark_dot"],
                                                        th["idle_arcs"])
        return None

    def _draw_state(self, w, h):
        th, s, f = self.th, self.s, self.fonts

        def tall(item):
            box = self.bbox(item)
            return box[3] - box[1] if box else 0

        width = max(120 * s, min(460 * s, w - 48 * s))
        title = self.create_text(w / 2, 0, anchor="n", text=self.title, font=f["title"], fill=th["text"],
                                 width=width, justify="center")
        body = self.create_text(w / 2, 0, anchor="n", text=self.body, font=f["body"], fill=th["body"],
                                width=width, justify="center") if self.body else None
        art = self._art()
        art_h = art[0] * s if art else 0
        button_w = f["button"].measure(self.action_label) + 28 * s if self.action_label else 0
        button_h = 36 * s
        total = ((art_h + 16 * s) if art else 0) + tall(title) + ((6 * s + tall(body)) if body else 0) \
            + ((20 * s + button_h) if button_w else 0)
        y = max(8 * s, (h - total) / 2 - 8 * s)
        if art:
            art[1](w / 2, y, time.monotonic() - self.t0, self.motion)
            y += art_h + 16 * s
        self.move(title, 0, y)
        y += tall(title)
        if body:
            self.move(body, 0, y + 6 * s)
            y += 6 * s + tall(body)
        if button_w:
            y += 20 * s
            x1 = w / 2 - button_w / 2
            rounded(self, x1, y, x1 + button_w, y + button_h, 9 * s, fill=th["button"], outline="", tags=("action",))
            self.create_text(w / 2, y + button_h / 2, text=self.action_label, font=f["button"],
                             fill=th["button_text"], tags=("action",))


class Panel(tk.Canvas):
    """Holds the result list: a white rounded panel in the light theme; in the
    dark theme the rows sit straight on the page."""

    def __init__(self, master, th, s):
        super().__init__(master, bg=th["page"], highlightthickness=0, bd=0)
        self.th, self.s, self.inner = th, s, None
        self.bind("<Configure>", lambda e: self.draw())

    def hold(self, widget):
        self.inner = self.create_window(0, 0, window=widget, anchor="nw")

    def draw(self):
        th, pad, w, h = self.th, self.th["list_pad"] * self.s, self.winfo_width(), self.winfo_height()
        if w <= 1:
            return
        self.delete("bg")
        if th["list_line"]:
            self.tag_lower(rounded(self, 1, 1, w - 1, h - 1, 12 * self.s, fill=th["list_bg"],
                                   outline=th["list_line"], tags="bg"))
        if self.inner is not None:
            self.coords(self.inner, pad, pad)
            self.itemconfigure(self.inner, width=max(1, int(w - 2 * pad)),
                               height=max(1, int(h - 2 * pad)))


# --------------------------------------------------------------------------
# The parts around the list
# --------------------------------------------------------------------------

class Buttons:
    """For a canvas with drawn buttons: what each tag does when pressed, and
    which one the pointer is on (self.hot), so that one can look it. A tag
    must never be called "all": to Tk that means every item on the canvas."""

    hot = None

    def buttons(self, app, actions):
        assert "all" not in actions
        self.menus = app
        for tag, fn in actions.items():
            self.tag_bind(tag, "<Button-1>", lambda e, fn=fn: fn())
        self.bind("<Motion>", lambda e: self._point(self._button_at(e, actions)))
        self.bind("<Leave>", lambda e: self._point(None))

    def _button_at(self, e, actions):
        for item in reversed(self.find_overlapping(e.x, e.y, e.x, e.y)):
            for tag in self.gettags(item):
                if tag in actions and tag != "field":
                    return tag
        return None

    def _point(self, tag):
        if tag != self.hot:
            self.hot = tag
            self.configure(cursor="hand2" if tag else "")
            self.draw()

    def look(self, tag):
        """How to draw a button just now: draw_chip's hot and is_open."""
        return {"hot": self.hot == tag, "is_open": self.menus.popup_from == (self, tag)}


class Header(Buttons, Sheet):
    """The search field and the options under it, drawn on one canvas."""

    def __init__(self, app):
        th, s = app.th, app.s
        tk.Canvas.__init__(self, app.files, bg=th["page"], height=int(120 * s), highlightthickness=0, bd=0)
        self.app, self.counts, self.options_end, self.width = app, ("", ""), 0, 0
        self.entry = tk.Entry(self, textvariable=app.query, font=app.fonts["entry"], bd=0, relief="flat",
                              highlightthickness=0, bg=th["field"], fg=th["text"], insertbackground=th["cursor"],
                              insertwidth=max(2, round(2 * s)), selectbackground=th["select_bg"],
                              selectforeground=th["select_text"])
        self.entry_id = self.create_window(0, 0, window=self.entry, anchor="w")
        self.count = tk.Label(self, font=app.fonts["count"], bg=th["page"], fg=th["sub"], bd=0, padx=0, pady=0)
        self.count_id = self.create_window(0, 0, window=self.count, anchor="e")
        self.bind("<Configure>", lambda e: self.draw())
        actions = {"whole": app.whole_pressed, "drives": app.open_drives, "here": lambda: app.set_scope(True),
                   "field": self.entry.focus_set}
        actions.update((name, lambda name=name: app.choice_menu(name)) for name in CHOICES)
        self.buttons(app, actions)

    def set_count(self, full, short=""):
        """The count at the right of the options; short is used when full does not fit."""
        self.counts = (full, short)
        self.count.configure(text=full)
        self._fit_count()

    def _fit_count(self):
        if self.width <= 1:
            return
        full, short = self.counts
        f, room = self.app.fonts["count"], self.width - 36 * self.app.s - self.options_end
        self.count.configure(text=full if f.measure(full) <= room else short if f.measure(short) <= room else "")

    def draw(self):
        if self.winfo_width() > 1:
            self.paint(self.winfo_width())

    def paint(self, w):
        """Draw at w pixels wide: draw() passes the canvas's own width."""
        self.width = w
        self.delete("art")
        app, th, s = self.app, self.app.th, self.app.s
        P = 20 * s
        y1, y2 = 8 * s, 60 * s
        cy, field = (y1 + y2) / 2, ("art", "field")
        draw_field(self, P, y1, w - P, y2, th, s, tags=field)
        if app.logo_small:
            self.create_image(P + 27 * s, cy, image=app.logo_small, tags=field + ("logo",))
        else:
            sonar_mark(self, P + 16 * s, cy - 11 * s, 22 * s, th["mark_dot"], th["mark_arcs"], tags=field)
        esc = keycap(self, w - P - 14 * s, cy, "Esc", app.fonts["kbd"], th, s, th["field"], anchor="e", tags=field)
        x1, x2 = P + 50 * s, w - P - 26 * s - esc
        self.coords(self.entry_id, x1, cy)
        self.itemconfigure(self.entry_id, width=max(20, int(x2 - x1)),
                           height=app.fonts["entry"].metrics("linespace") + int(4 * s))
        # Where to look, then how: on one line when the count fits there too, else on two.
        x, oy = self._scope(P, 90 * s) + 8 * s, 90 * s
        font = app.fonts["ui"]
        chips = [(name, dict(CHOICES[name])[getattr(app, name)], getattr(app, name) != CHOICES[name][0][0])
                 for name in CHOICES]
        need = sum(chip_width(text, th, s, font) + 6 * s for _, text, _ in chips)
        if x + need + app.fonts["count"].measure("100,000 matches") + 16 * s > w - P:
            x, oy = P, 130 * s
        for name, text, on in chips:
            x = draw_chip(self, x, oy, text, th, s, font, on, tags=("art", name), **self.look(name)) + 6 * s
        self.options_end = x
        height = int(oy + 30 * s)
        if int(self.cget("height")) != height:
            self.configure(height=height)
        self.coords(self.count_id, w - P, oy)
        self._fit_count()

    def _scope(self, x, cy):
        """Where to search: [All of C: v] [Only C:\\Windows]. The first opens
        the drive menu from its arrow (or when it is already chosen); the
        second is there when the window was opened on a folder of this drive.
        Returns where it ends."""
        app, th, s = self.app, self.app.th, self.app.s
        on_font, off_font = app.fonts["ui_on"], app.fonts["ui"]
        segments = [("whole", f"All of {app.drive}", not app.only_here.on)]
        if app.here_shown():
            segments.append(("here", "Only " + fit(app.folder, on_font, 260 * s), app.only_here.on))
        icon, arrow = 14 * s + 7 * s, 7 * s + 10 * s   # the drive in front of "All of", the arrow after it
        widths = [on_font.measure(text) + 24 * s + (icon + arrow if tag == "whole" else 0) for tag, text, _ in segments]
        h, pad = 28 * s, 3 * s
        end = x + 2 * pad + sum(widths) + 2 * s * (len(segments) - 1)
        rounded(self, x, cy - h / 2 - pad, end, cy + h / 2 + pad, 10 * s, fill=th["track"],
                outline=th["track_line"] or "", tags="art")
        bx, is_open = x + pad, app.popup_from == (self, "whole")
        for (tag, text, on), bw in zip(segments, widths):
            tags = ("art", tag)
            hot = self.hot == tag or (tag == "whole" and (self.hot == "drives" or is_open))
            if on:
                if th["pill_shadow"]:
                    rounded(self, bx, cy - h / 2 + s, bx + bw, cy + h / 2 + s, 7 * s, fill=th["pill_shadow"],
                            outline="", tags=tags)
            fill = mix(th["pill"] if on else th["track"], th["sel"] if on else th["pill"], 0.7 if hot else 0)
            rounded(self, bx, cy - h / 2, bx + bw, cy + h / 2, 7 * s, fill=fill, outline="", tags=tags)
            colour = th["text"] if on or hot else th["sub"]
            if tag == "whole":
                ix = bx + 12 * s   # a small drive: a rounded box with its light
                rounded(self, ix + 1.5 * s, cy - 4 * s, ix + 14.5 * s, cy + 4 * s, 2 * s, fill="", outline=colour,
                        width=max(1, 1.5 * s), tags=tags)
                self.create_oval(ix + 10.5 * s, cy - s, ix + 12.5 * s, cy + s, fill=colour, outline="", tags=tags)
                self.create_text(ix + icon, cy, anchor="w", text=text, font=on_font if on else off_font,
                                 fill=colour, tags=tags)
                ax = bx + bw - 10 * s - 10 * s   # the arrow, its own target: it always opens the menu
                self.create_rectangle(ax - 4 * s, cy - h / 2 + 2 * s, ax + 14 * s, cy + h / 2 - 2 * s, fill=fill,
                                      outline="", tags=("art", "drives"))
                draw_arrow(self, ax, cy, s, colour, is_open, ("art", "drives"))
            else:
                self.create_text(bx + bw / 2, cy, text=text, font=on_font if on else off_font,
                                 fill=colour, tags=tags)
            bx += bw + 2 * s
        return end


# Where each step of a build sits on the progress bar. Reading the file table
# fills most of it, counted file by file. Making the names searchable and
# catching up report no count, so the bar creeps toward their end instead.
BUILD_STEPS = {"approve": (0.0, 0.0), "reading": (0.02, 0.70), "indexing": (0.70, 0.95),
               "catching_up": (0.95, 0.99), "done": (1.0, 1.0)}


def build_fraction(step, done, total, seconds):
    """How full the bar is: step and its count, seconds since the step began."""
    lo, hi = BUILD_STEPS.get(step, (0.0, 0.0))
    if step == "reading":
        return lo + (hi - lo) * (min(1.0, done / total) if total else 0.0)
    if step in ("indexing", "catching_up"):
        return lo + (hi - lo) * (1 - math.exp(-seconds / (6 if step == "indexing" else 2)))
    return lo


class Banner(Sheet):
    """The strip over the results when recent changes may be missing from the
    index. While the gap is being filled it only says so (action_label None);
    when that failed it has a button to rebuild the index. While it builds
    the button becomes a bar that fills as the build goes, then says Done."""

    def __init__(self, app):
        super().__init__(app.files, bg=app.th["page"], height=1, highlightthickness=0, bd=0)
        self.app, self.shown, self.pressed, self.hover = app, False, False, False
        self.kicker, self.text, self.sub, self.action_label = "", "", "", None
        self.mode = "note"  # note (a button), busy (a filling bar) or done
        self.step, self.done_n, self.total, self.rough, self.step_t0, self.t0 = "approve", 0, 0, False, 0.0, 0.0
        self.frac, self.anim_id, self.hide_id, self.rebuilding = 0.0, None, None, True
        self.button_box = None  # (x1, y1, x2, y2) of the button while there is one to press
        self.bind("<Configure>", lambda e: self.draw())
        # Bound on the canvas, not on the button's shapes: pressing redraws
        # the button, and Tk sends the release to the shape the press went to,
        # which by then is gone. So the pointer is tested against the box.
        self.bind("<ButtonPress-1>", self._press)
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<Motion>", lambda e: self._set_hover(self._on_button(e)))
        self.bind("<Leave>", lambda e: self._set_hover(False))

    def show(self, kicker, text, sub, action_label):
        self._cancel()
        self.mode, self.pressed = "note", False
        self.kicker, self.text, self.sub, self.action_label = kicker, text, sub, action_label
        self._pack()
        self.draw()

    def start_build(self, rebuilding=True):
        """The build has begun: from here the button is a progress bar."""
        self._cancel()
        self.mode, self.pressed, self.hover, self.rebuilding = "busy", False, False, rebuilding
        self.frac, self.t0 = 0.0, time.monotonic()
        self.configure(cursor="")
        self._pack()
        self.set_step("approve")

    def set_step(self, step, done=0, total=0, rough=False):
        """How the build goes, from cmd_build's progress (see fs.cmd_build)."""
        if self.mode == "note":
            return  # the build was given up on, or the banner moved on
        if step != self.step:
            self.step_t0 = time.monotonic()
        self.step, self.done_n, self.total, self.rough = step, done, total or self.total, rough
        if step == "done":
            self.mode = "done"
        self._words()
        self.draw()
        self._animate()

    def target(self):
        return build_fraction(self.step, self.done_n, self.total, time.monotonic() - self.step_t0)

    def _words(self):
        drive, n = self.app.drive, f"{self.done_n:,}"
        self.kicker = "REBUILDING" if self.rebuilding else "BUILDING"
        self.sub = ""
        if self.step == "approve":
            self.text = "Approve the Windows prompt to start."
            self.sub = f"Sonar needs to read the file table of {drive}."
        elif self.step == "reading":
            self.text = f"Reading the file table of {drive}"
            if self.total and not self.rough and self.done_n <= self.total:
                self.sub = f"{n} of about {self.total:,} files and folders"
            else:
                self.sub = f"{n} files and folders so far"
        elif self.step == "indexing":
            self.text = "Making every name searchable"
            self.sub = f"{n} files and folders read"
        elif self.step == "catching_up":
            self.text = "Catching up on changes made meanwhile"
            self.sub = "Search is back in a moment."
        elif self.step == "done":
            self.kicker = "REBUILT" if self.rebuilding else "BUILT"
            self.text = "The index is whole again." if self.rebuilding else "The index is ready."
            self.sub = f"{n} files and folders in {time.monotonic() - self.t0:.0f} s."

    def hide(self):
        """A finished build stays on show for a moment, so the full bar is seen."""
        if self.mode == "done" and self.shown:
            if not self.hide_id:
                self.hide_id = self.after(2500, self._hide_now)
            return
        self._hide_now()

    def _hide_now(self):
        self._cancel()
        self.mode, self.pressed, self.hover = "note", False, False
        if self.shown:
            self.shown = False
            self.pack_forget()

    def _pack(self):
        if not self.shown:
            self.shown = True
            s = self.app.s
            self.pack(fill="x", padx=int(20 * s), pady=(0, int(12 * s)), before=self.app.listwrap)

    def _cancel(self):
        for job in (self.anim_id, self.hide_id):
            if job:
                self.after_cancel(job)
        self.anim_id = self.hide_id = None

    # motion: the bar eases toward where the build is, about 30 frames a second
    def _animate(self):
        if not self.app.list.motion:
            self.frac = self.target()
            self.draw()
        elif not self.anim_id:
            self.anim_id = self.after(FRAME_MS, self._frame)

    def _frame(self):
        self.anim_id = None
        if self.mode == "note" or not self.shown:
            return
        goal = self.target()
        self.frac += (goal - self.frac) * 0.12
        if abs(goal - self.frac) < 0.001:
            self.frac = goal
        if self.app.root.state() != "iconic":
            self.draw()
        if self.mode == "busy" or self.frac < 1.0:
            self.anim_id = self.after(FRAME_MS, self._frame)

    def action(self):
        self.app.rebuild()

    def _on_button(self, e):
        b = self.button_box
        return bool(b and self.mode == "note" and b[0] <= e.x <= b[2] and b[1] <= e.y <= b[3])

    def _set_hover(self, on):
        on = on and self.mode == "note"
        self.configure(cursor="hand2" if on else "")
        if on != self.hover:
            self.hover = on
            self.draw()

    def _press(self, e):
        if self._on_button(e):
            self.pressed = True
            self.draw()

    def _release(self, e):
        """Let go over the button to act; anywhere else takes the press back."""
        if self.pressed:
            self.pressed = False
            if self._on_button(e):
                self.configure(cursor="")
                self.action()
            else:
                self._set_hover(False)
                self.draw()

    def draw(self):
        w = self.winfo_width()
        self.paint(w if w > 1 else max(300, self.app.root.winfo_width() - int(40 * self.app.s)))

    def bar_label(self):
        if self.mode == "done":
            return "Done"
        if self.step == "approve":
            return "Waiting"
        return f"{min(99, int(self.frac * 100))}%"

    def paint(self, w):
        """Draw at w pixels wide: draw() passes the canvas's own width."""
        self.delete("all")
        if not self.shown:
            return
        th, s, f = self.app.th, self.app.s, self.app.fonts
        pad, bf = 16 * s, f["button"]
        bw, bh = max(bf.measure("Rebuild index"), bf.measure(self.action_label or "")) + 28 * s, 36 * s
        plain = self.mode == "note" and not self.action_label   # words only, no button
        room = max(120 * s, w - 2 * pad - (0 if plain else bw + 24 * s))
        y = 14 * s
        self.create_text(pad, y, anchor="nw", text=self.kicker, font=f["kicker"], fill=th["kicker"])
        y += f["kicker"].metrics("linespace") + 4 * s
        line = self.create_text(pad, y, anchor="nw", text=self.text, font=f["line"], fill=th["text"], width=room)
        y = self.bbox(line)[3] + 2 * s
        sub = self.create_text(pad, y, anchor="nw", text=self.sub or " ", font=f["body"], fill=th["body"],
                               width=room)
        height = self.bbox(sub)[3] + 14 * s
        self.tag_lower(rounded(self, 1, 1, w - 1, height - 1, 12 * s, fill=th["banner_bg"],
                               outline=th["banner_line"]))
        x1, x2, cy = w - pad - bw, w - pad, height / 2
        if plain:
            self.button_box = None
        elif self.mode == "note":
            self._button(x1, x2, cy, bh)
            self.button_box = (x1, cy - bh / 2, x2, cy + bh / 2 + 3 * s)
        else:
            self._bar(x1, x2, cy, bh)
            self.button_box = None
        if int(float(self["height"])) != int(height):
            self.configure(height=int(height))

    def _button(self, x1, x2, cy, bh):
        th, s, bf, tags = self.app.th, self.app.s, self.app.fonts["button"], ("button",)
        if th["warn_button"] == "chunky":  # white with an ink edge, on a solid ink shadow it presses down onto
            drop = 3 * s if self.pressed else (1 * s if self.hover else 0)
            rounded(self, x1, cy - bh / 2 + 3 * s, x2, cy + bh / 2 + 3 * s, 9 * s, fill=th["text"], outline="",
                    tags=tags)
            rounded(self, x1, cy - bh / 2 + drop, x2, cy + bh / 2 + drop, 9 * s,
                    fill=mix("#FFFFFF", th["hit_mark"] or th["warn"], 0.6) if self.hover and not self.pressed
                    else "#FFFFFF",
                    outline=th["text"], width=2 * s, tags=tags)
            self.create_text((x1 + x2) / 2, cy + drop, text=self.action_label, font=bf, fill=th["text"], tags=tags)
        else:  # an outline in the warning colour, filled a little on hover and more while pressed
            fill = 0.28 if self.pressed else (0.10 if self.hover else 0)
            rounded(self, x1, cy - bh / 2, x2, cy + bh / 2, 9 * s, outline=th["warn"],
                    width=2 * s if self.hover or self.pressed else 1,
                    fill=mix(th["banner_bg"], th["warn"], fill), tags=tags)
            self.create_text((x1 + x2) / 2, cy, text=self.action_label, font=bf, fill=th["warn"], tags=tags)

    def _bar(self, x1, x2, cy, bh):
        """The button, pressed in and filling from the left. Tk can't clip, so
        the filled part is its own rounded shape, drawn under the outline."""
        th, s, bf = self.app.th, self.app.s, self.app.fonts["button"]
        r = 9 * s
        if th["warn_button"] == "chunky":  # stays pressed down onto its shadow until the build ends
            drop = 3 * s
            rounded(self, x1, cy - bh / 2 + 3 * s, x2, cy + bh / 2 + 3 * s, r, fill=th["text"], outline="")
            top, bottom, ground, fillc, edge, width = (cy - bh / 2 + drop, cy + bh / 2 + drop, "#FFFFFF",
                                                       th["hit_mark"] or "#FFC4A8", th["text"], 2 * s)
            label_y, label_c = cy + drop, th["text"]
        else:
            top, bottom, ground, fillc, edge, width = (cy - bh / 2, cy + bh / 2, th["banner_bg"],
                                                       mix(th["banner_bg"], th["warn"], 0.38), th["warn"], 1)
            label_y, label_c = cy, th["text"]
        rounded(self, x1, top, x2, bottom, r, fill=ground, outline="")
        inset = width / 2
        if self.step == "approve" and self.mode == "busy":
            if self.app.list.motion:  # nothing to count yet: a short piece sweeps to and fro
                seg = (x2 - x1) * 0.32
                p = (math.sin((time.monotonic() - self.t0) * 2.6 - math.pi / 2) + 1) / 2
                a = x1 + inset + p * (x2 - x1 - 2 * inset - seg)
                rounded(self, a, top + inset, a + seg, bottom - inset, r, fill=fillc, outline="")
        elif self.frac > 0:
            fw = (x2 - x1 - 2 * inset) * min(1.0, self.frac)
            rounded(self, x1 + inset, top + inset, x1 + inset + fw, bottom - inset, r, fill=fillc, outline="")
        rounded(self, x1, top, x2, bottom, r, fill="", outline=edge, width=width)
        self.create_text((x1 + x2) / 2, label_y, text=self.bar_label(), font=bf, fill=label_c)


class Footer(Sheet):
    """The line under the results: how current the index is, then the keys."""

    KEYS = ((("Ctrl", "Shift", "C"), "copy path"), (("Ctrl", "Enter"), "open"))

    def __init__(self, app, master=None, keys=None):
        super().__init__(master or app.files, bg=app.th["page"], height=int(40 * app.s), highlightthickness=0, bd=0)
        self.app, self.text, self.kind, self.tail = app, "", "info", ""
        if keys is not None:
            self.KEYS = keys
        self.bind("<Configure>", lambda e: self.draw())

    def set_status(self, text, kind="info", tail=""):
        """kind colours the dot: ok, info or warn. tail (a path) is shortened from the front to fit."""
        self.text, self.kind, self.tail = text, kind, tail
        self.draw()

    def _keys(self, right, cy, draw=True):
        """The key hints, laid out right to left from right. Returns where they start."""
        th, s, f = self.app.th, self.app.s, self.app.fonts
        x = right
        for keys, label in self.KEYS:
            x -= f["status"].measure(label)
            if draw:
                self.create_text(x, cy, anchor="w", text=label, font=f["status"], fill=th["sub"])
            for key in reversed(keys):
                x -= 6 * s + key_width(f["kbd"], key, s)
                if draw:
                    keycap(self, x, cy, key, f["kbd"], th, s, th["page"])
            x -= 14 * s
        return x + 14 * s

    def draw(self):
        if self.winfo_width() > 1:
            self.paint(self.winfo_width(), self.winfo_height())

    def paint(self, w, h):
        """Draw at w x h pixels: draw() passes the canvas's own size."""
        self.delete("all")
        th, s, f = self.app.th, self.app.s, self.app.fonts
        if th["footer_line"]:
            self.create_line(0, 0, w, 0, fill=th["footer_line"])
        P, cy = 20 * s, h / 2
        left, right = P + 14 * s, w - P
        if right - self._keys(right, cy, draw=False) < w - 2 * P - 260 * s:  # room for the keys and the status
            right = self._keys(right, cy) - 20 * s
        self.create_oval(P, cy - 3.5 * s, P + 7 * s, cy + 3.5 * s, outline="", fill=th["dot_" + self.kind])
        font = f["status"]
        text = fit(self.text, font, right - left, keep_end=False)
        if self.tail:
            text += fit(self.tail, font, right - left - font.measure(text))
        self.create_text(left, cy, anchor="w", text=text, font=font, fill=th["sub"])


TABS = [("files", "Files"), ("registry", "Registry"), ("cleanroom", "Clean room")]

# Each tab's icon, drawn in a 16 x 16 box: lines through points, boxes, and
# the right half of a circle.
TAB_ICONS = {
    "files": [("line", (2, 4.5, 6.2, 4.5, 7.8, 6.2, 14, 6.2, 14, 12.8, 2, 12.8, 2, 4.5))],
    "registry": [("line", (4.5, 2.5, 4.5, 13.5)), ("line", (4.5, 5.5, 9.5, 5.5)), ("line", (4.5, 11, 9.5, 11)),
                 ("box", (11, 4, 14, 7)), ("box", (11, 9.5, 14, 12.5))],
    "cleanroom": [("line", (5.5, 3.5, 3, 6, 5.5, 8.5)), ("line", (3, 6, 10, 6)), ("half", (6.5, 6, 13.5, 13)),
                  ("line", (10, 13, 6, 13))],
}


def draw_tab_icon(c, name, x, y, s, colour, tags=()):
    width = max(1, 1.6 * s)
    for kind, pts in TAB_ICONS[name]:
        xy = [(x if i % 2 == 0 else y) + v * s for i, v in enumerate(pts)]
        if kind == "line":
            c.create_line(*xy, fill=colour, width=width, capstyle="round", joinstyle="round", tags=tags)
        elif kind == "box":
            c.create_rectangle(*xy, outline=colour, width=width, tags=tags)
        else:
            c.create_arc(*xy, start=-90, extent=180, style="arc", outline=colour, width=width, tags=tags)


class TabBar(Buttons, Sheet):
    """The tools along the top, underlined when it is dark and a white pill
    in a pale track when it is light, and the colours button at the end."""

    def __init__(self, app):
        th, s = app.th, app.s
        tk.Canvas.__init__(self, app.root, bg=th["page"], height=int(44 * s), highlightthickness=0, bd=0)
        self.app = app
        self.bind("<Configure>", lambda e: self.draw())
        actions = {"tab-" + name: lambda n=name: app.show_tab(n) for name, _ in TABS}
        self.buttons(app, dict(actions, colours=app.open_colours))

    def draw(self):
        if self.winfo_width() > 1:
            self.paint(self.winfo_width())

    def paint(self, w):
        """Draw at w pixels wide: draw() passes the canvas's own width."""
        self.delete("all")
        app, th, s, f = self.app, self.app.th, self.app.s, self.app.fonts
        h = 44 * s
        if th["dark"]:
            if th["tab_line"]:
                self.create_line(0, h - 1, w, h - 1, fill=th["tab_line"])
            x = 20 * s
            for name, label in TABS:
                on, tags = name == app.tab, ("tab-" + name,)
                font = f["tab_on"] if on else f["tab"]
                tw = 2 * s + 16 * s + 8 * s + font.measure(label) + 2 * s
                self.create_rectangle(x, 0, x + tw, h - 2 * s, fill=th["page"], outline="", tags=tags)   # above the line
                draw_tab_icon(self, name, x + 2 * s, h / 2 - 7 * s, s, th["tab_icon_on" if on else "tab_icon"], tags)
                self.create_text(x + 26 * s, h / 2 + s, anchor="w", text=label, font=font,
                                 fill=th["tab_text_on" if on else "tab_text"], tags=tags)
                if on:
                    self.create_rectangle(x, h - 2 * s, x + tw, h, fill=th["accent"], outline="", tags=tags)
                x += tw + 26 * s
            self.colours(w - 20 * s, h / 2 - 2 * s)
            return
        widths = [14 * s + 16 * s + 8 * s + f["tab_on" if n == app.tab else "tab"].measure(label) + 14 * s
                  for n, label in TABS]
        pad, bh = 3 * s, 30 * s
        y1, y2 = h - bh - 2 * pad, h
        x = 20 * s
        rounded(self, x, y1, x + 2 * pad + sum(widths) + 2 * s * (len(TABS) - 1), y2, 11 * s, fill=th["track"],
                outline="")
        x += pad
        for (name, label), tw in zip(TABS, widths):
            on, tags = name == app.tab, ("tab-" + name,)
            top = y1 + pad
            if on:
                rounded(self, x, top + s, x + tw, top + bh + s, 8 * s, fill=th["pill_shadow"], outline="", tags=tags)
                rounded(self, x, top, x + tw, top + bh, 8 * s, fill=th["pill"], outline="", tags=tags)
            else:
                self.create_rectangle(x, top, x + tw, top + bh, fill=th["track"], outline="", tags=tags)
            draw_tab_icon(self, name, x + 14 * s, top + bh / 2 - 8 * s, s, th["tab_icon_on" if on else "tab_icon"],
                          tags)
            self.create_text(x + 38 * s, top + bh / 2, anchor="w", text=label, font=f["tab_on" if on else "tab"],
                             fill=th["tab_text_on" if on else "tab_text"], tags=tags)
            x += tw + 2 * s
        self.colours(w - 20 * s, y1 + pad + bh / 2)

    def colours(self, end, cy):
        """The button for the colours: a swatch of the set on show and its name."""
        th, s, f, how = self.app.th, self.app.s, self.app.fonts["ui"], self.look("colours")
        ink = th["text"] if how["hot"] or how["is_open"] else th["sub"]
        x, tag = end - f.measure(th["name"]) - 52 * s, ("colours",)
        rounded(self, x, cy - 15 * s, end, cy + 15 * s, 9 * s, tags=tag, outline="",
                fill=th["sel"] if how["hot"] or how["is_open"] else th["page"])
        draw_swatch(self, x + 17 * s, cy, 7 * s, th, th["sub"], tag)
        self.create_text(x + 31 * s, cy, anchor="w", text=th["name"], font=f, fill=ink, tags=tag)
        draw_arrow(self, end - 16 * s, cy, s, ink, how["is_open"], tag)


def draw_swatch(c, cx, cy, r, look, ring, tags=()):
    """A set in small: its page and its accent, half each, in a ring."""
    c.create_oval(cx - r, cy - r, cx + r, cy + r, fill=look["page"], outline="", tags=tags)
    c.create_arc(cx - r, cy - r, cx + r, cy + r, start=-45, extent=180, style="chord", fill=look["accent"], outline="",
                 tags=tags)
    c.create_oval(cx - r, cy - r, cx + r, cy + r, fill="", outline=ring, width=max(1, c.winfo_fpixels("1i") / 96),
                  tags=tags)


def drive_rows(drives, current, note=None):
    """The drive menu's rows: each drive with its name, what it is (file
    system and how current its index is) and what picking it does."""
    rows = []
    for d in drives:
        drive, problem = d["drive"], d["problem"]
        row = {"drive": drive, "name": d["label"] or "Local disk", "end": "", "off": bool(problem)}
        if problem:
            if d["fs"]:
                row["sub"] = f"{d['fs']} · Sonar searches NTFS drives only"
            elif "BitLocker" in problem:
                row["sub"] = "Locked with BitLocker"
            else:
                row["sub"] = "Can't be read right now"
        elif not d["indexed"]:
            row["sub"], row["end"] = "NTFS · no index yet", "Build index"
        else:
            if drive == current and note and note.get("at"):
                row["sub"] = f"NTFS · caught up at {clock(note['at'])}"
            else:
                try:
                    row["sub"] = f"NTFS · indexed {clock(os.path.getmtime(fs.db_path(drive)))}"
                except OSError:
                    row["sub"] = "NTFS"
            if drive == current:
                row["end"] = "Searching"
        rows.append(row)
    return rows


def menu_row(label, run, on=None, off=False, keys="", sub=""):
    """One line of a RowMenu. run: what picking it does. on: ticked or not,
    in a menu of choices. off: shown but can't be picked. keys: the shortcut
    that does the same, and sub: a word about it, both at the right."""
    return {"label": label, "run": run, "on": on, "off": off, "keys": keys, "sub": sub}


class Popup(Sheet):
    """A menu drawn in the window's own look: Windows' own menus stay white in
    the dark theme and swallow the click that closes them. App.open_popup
    shows it. Up and Down move, Enter or a click picks, and Esc or a click
    anywhere else closes. Rows that don't fit are reached by scrolling."""

    ROW, REVEAL = 34, 5   # a row's height at 100 %, and how many frames the menu takes to unroll

    def __init__(self, app, rows):
        super().__init__(app.root, bg=app.th["page"], highlightthickness=0, bd=0)
        self.app, self.rows, self.first, self.hover, self.anim_id = app, rows, 0, -1, None
        self.row_h, self.pad, self.room = int(self.ROW * app.s), int(6 * app.s), len(rows)
        self.bind("<Configure>", lambda e: self.draw())
        self.bind("<Motion>", self._motion)
        self.bind("<Leave>", lambda e: self._point(-1))
        # Picked as the button comes up: a menu that closed on the way down
        # would leave the release to whatever is under it.
        self.pressed = -1
        self.bind("<ButtonPress-1>", self._press)
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<MouseWheel>", lambda e: self.scroll(-1 if e.delta > 0 else 1))

    # what each kind of menu says for itself
    def width(self):
        return int(300 * self.app.s)

    def can_pick(self, i):
        return not self.rows[i]["off"]

    def pick(self, i):
        raise NotImplementedError

    def draw_row(self, r, i, y, w):
        raise NotImplementedError

    def shown_rows(self):
        return min(self.room, len(self.rows))

    def height(self):
        return self.shown_rows() * self.row_h + 2 * self.pad + int(4 * self.app.s)

    def fit_in(self, height):
        """Show no more rows than fit in this height."""
        self.room = max(1, int((height - 2 * self.pad - 4 * self.app.s) // self.row_h))
        self._show_hover()

    def unroll(self, x, y, width):
        """Put the menu on the window, opening downwards."""
        full, step = self.height(), [0]

        def frame():
            step[0] += 1
            self.anim_id = None if step[0] >= self.REVEAL else self.after(16, frame)
            self.place(x=x, y=y, width=width, height=int(full * (0.35 + 0.65 * ease(step[0] / self.REVEAL))))

        if self.app.list.motion:
            frame()
        else:
            self.place(x=x, y=y, width=width, height=full)

    def destroy(self):
        if self.anim_id:
            self.after_cancel(self.anim_id)
            self.anim_id = None
        super().destroy()

    def _index_at(self, x, y):
        i = int((y - self.pad) // self.row_h)
        return self.first + i if 0 <= i < self.shown_rows() else -1

    def _point(self, i):
        if i != self.hover:
            self.hover = i
            self.draw()

    def _motion(self, e):
        i = self._index_at(e.x, e.y)
        self._point(i if i >= 0 and self.can_pick(i) else -1)
        self.configure(cursor="hand2" if self.hover >= 0 else "")

    def _press(self, e):
        self.pressed = self._index_at(e.x, e.y)

    def _release(self, e):
        i, pressed = self._index_at(e.x, e.y), self.pressed
        self.pressed = -1
        if i >= 0 and i == pressed and self.can_pick(i):
            self.pick(i)

    def _show_hover(self):
        """Scroll as far as it takes to have the row chosen with the keys on show."""
        n = self.shown_rows()
        if self.hover >= 0:
            self.first = max(self.hover - n + 1, min(self.first, self.hover))
        self.first = max(0, min(self.first, len(self.rows) - n))

    def scroll(self, by):
        first = max(0, min(self.first + by, len(self.rows) - self.shown_rows()))
        if first != self.first:
            self.first, self.hover = first, -1
            self.draw()

    def key(self, name):
        if name == "escape":
            self.app.close_popup()
        elif name in ("down", "up"):
            by, i = (1, self.hover) if name == "down" else (-1, self.hover if self.hover >= 0 else 0)
            for _ in self.rows:
                i = (i + by) % len(self.rows)
                if self.can_pick(i):
                    self.hover = i
                    self._show_hover()
                    self.draw()
                    return
        elif name == "open" and self.hover >= 0:
            self.pick(self.hover)

    def draw(self):
        if self.winfo_width() > 1:
            self.paint(self.winfo_width())

    def paint(self, w):
        """Draw at w pixels wide: draw() passes the canvas's own width."""
        self.delete("all")
        th, s, h, n = self.app.th, self.app.s, self.height(), self.shown_rows()
        drop = 3 * s if not th["dark"] else 4 * s
        rounded(self, 0, drop, w - 1, h - 1, 12 * s, fill=th["menu_shadow"], outline="")
        rounded(self, 0, 0, w - 1, h - 1 - drop, 12 * s, fill=th["menu_bg"], outline=th["menu_line"])
        for i in range(self.first, self.first + n):
            self.draw_row(self.rows[i], i, self.pad + (i - self.first) * self.row_h, w)
        if n < len(self.rows):   # how far down the list this is
            track = n * self.row_h
            y = self.pad + track * self.first / len(self.rows)
            rounded(self, w - 5 * s, y, w - 2 * s, y + max(16 * s, track * n / len(self.rows)), 1.5 * s,
                    fill=th["bar"], outline="")

    def row_box(self, y, w, fill):
        s = self.app.s
        rounded(self, self.pad, y, w - self.pad, y + self.row_h - 2 * s, 8 * s, fill=fill, outline="")


class RowMenu(Popup):
    """A menu of plain lines (see menu_row): choices with a tick, or things to do."""

    def __init__(self, app, rows):
        super().__init__(app, rows)
        self.ticks = any(r["on"] is not None for r in rows)
        self.hover = next((i for i, r in enumerate(rows) if r["on"] and not r["off"]), -1)

    def _parts(self, r):
        f, s = self.app.fonts, self.app.s
        keys = [k for k in r["keys"].split("+") if k]
        right = sum(key_width(f["kbd"], k, s) + 4 * s for k in keys) if keys else f["mono"].measure(r["sub"])
        return keys, right

    def width(self):
        f, s = self.app.fonts, self.app.s
        rows = [max(f["ui"].measure(r["label"]), f["ui_on"].measure(r["label"])) + self._parts(r)[1]
                + (24 * s if self._parts(r)[1] else 0) for r in self.rows]
        return int(max(170 * s, 2 * self.pad + 24 * s + (22 * s if self.ticks else 0) + max(rows)))

    def pick(self, i):
        run = self.rows[i]["run"]
        self.app.close_popup()   # first: what it does may open something of its own
        run()

    def draw_row(self, r, i, y, w):
        th, s, f, bg = self.app.th, self.app.s, self.app.fonts, self.app.th["menu_bg"]
        if i == self.hover:
            bg = th["sel"]
            self.row_box(y, w, bg)
        cy, x = y + (self.row_h - 2 * s) / 2, self.pad + 12 * s
        faded = 0.45 if r["off"] else 0
        if self.ticks:
            if r["on"]:
                self.create_line(x, cy + 0.5 * s, x + 3.5 * s, cy + 4 * s, x + 10.5 * s, cy - 4 * s,
                                 fill=mix(th["accent"], bg, faded), width=max(1, 2 * s), capstyle="round",
                                 joinstyle="round", tags="tick")
            x += 22 * s
        keys, right = self._parts(r)
        end = w - self.pad - 12 * s
        font = f["ui_on" if r["on"] else "ui"]
        room = end - x - (right + 8 * s if right else 0) + 1   # and the part of a pixel its width was rounded by
        self.create_text(x, cy, anchor="w", text=fit(r["label"], font, room, keep_end=False), font=font,
                         fill=mix(th["text"], bg, faded))
        for k in reversed(keys):
            end -= keycap(self, end, cy, k, f["kbd"], th, s, bg, anchor="e") + 4 * s
        if r["sub"] and not keys:
            self.create_text(end, cy, anchor="e", text=r["sub"], font=f["mono"], fill=mix(th["sub"], bg, faded))


class ColourMenu(Popup):
    """The window's colours: follow Windows or stay light or dark, then the
    sets for that one: with System, for what Windows is now. It stays open
    after a pick, to try one after another."""

    ROW, HEAD, WIDE = 34, 28, 232   # sizes at 100 %

    def __init__(self, app):
        super().__init__(app, self.choices(app))

    @staticmethod
    def choices(app):
        side = app.look.side(app.windows_dark)
        rows = [{"side": "mode", "key": key, "label": label} for key, label in looks.MODES]
        rows += [{"side": side, "key": key, "label": look["name"], "look": look}
                 for key, look in looks.SETS[side].items()]
        return [dict(r, off=False) for r in rows]

    def draw(self):
        self.rows = self.choices(self.app)   # a mode was picked, or Windows changed
        super().draw()

    def width(self):
        return int(self.WIDE * self.app.s + 2 * self.pad)

    def height(self):
        most = max(len(sets) for sets in looks.SETS.values())
        return int((most + 1) * self.row_h + self.HEAD * self.app.s + 2 * self.pad + 4 * self.app.s)

    def fit_in(self, height):
        """It fits the smallest window as it is."""

    def scroll(self, by):
        pass

    def box(self, i, w):
        """Where a choice is drawn, in a menu w pixels wide."""
        r, wide, s = self.rows[i], w - 2 * self.pad, self.app.s
        if r["side"] == "mode":
            x = self.pad + wide * i / len(looks.MODES)
            return x, self.pad, x + wide / len(looks.MODES), self.pad + self.row_h - 2 * s
        y = self.pad + self.row_h + self.HEAD * s + (i - len(looks.MODES)) * self.row_h
        return self.pad, y, self.pad + wide, y + self.row_h - 2 * s

    def _index_at(self, x, y):
        for i in range(len(self.rows)):
            x1, y1, x2, y2 = self.box(i, self.winfo_width())
            if x1 <= x < x2 and y1 <= y < y2:
                return i
        return -1

    def _show_hover(self):
        pass

    def pick(self, i):
        r = self.rows[i]
        if r["side"] == "mode":
            self.app.set_mode(r["key"])
        else:
            self.app.set_look(r["side"], r["key"])

    def paint(self, w):
        self.delete("all")
        app, th, s, f, h = self.app, self.app.th, self.app.s, self.app.fonts, self.height()
        drop = 3 * s if not th["dark"] else 4 * s
        rounded(self, 0, drop, w - 1, h - 1, 12 * s, fill=th["menu_shadow"], outline="")
        rounded(self, 0, 0, w - 1, h - 1 - drop, 12 * s, fill=th["menu_bg"], outline=th["menu_line"])
        side = app.look.side(app.windows_dark).upper()
        self.create_text(self.pad + 12 * s, self.pad + self.row_h + self.HEAD * s / 2, anchor="w", font=f["kicker"],
                         text=f"WINDOWS IS {side} NOW" if app.look.mode == "system" else side, fill=th["text"])
        for i, r in enumerate(self.rows):
            x1, y1, x2, y2 = self.box(i, w)
            cy = (y1 + y2) / 2
            on = r["key"] == getattr(app.look, r["side"])
            if i == self.hover or (on and r["side"] == "mode"):
                rounded(self, x1 + s, y1, x2 - s, y2, 8 * s, fill=th["sel"], outline="")
            font, ink = f["ui_on" if on else "ui"], th["text"] if on or i == self.hover else th["sub"]
            if r["side"] == "mode":
                self.create_text((x1 + x2) / 2, cy, text=r["label"], font=font, fill=ink)
                continue
            draw_swatch(self, x1 + 20 * s, cy, 8 * s, r["look"], th["sub"])
            self.create_text(x1 + 38 * s, cy, anchor="w", text=r["label"], font=font, fill=ink)
            if on:
                x = x2 - 26 * s
                self.create_line(x, cy + 0.5 * s, x + 3.5 * s, cy + 4 * s, x + 10.5 * s, cy - 4 * s, fill=th["accent"],
                                 width=max(1, 2 * s), capstyle="round", joinstyle="round", tags="tick")


class DriveMenu(Popup):
    """The PC's drives, opened from "All of C:". One that can't be searched
    can still be picked: the window then says why."""

    ROW = 50

    def __init__(self, app, rows):
        super().__init__(app, rows)
        self.hover = next((i for i, r in enumerate(rows) if r["drive"] == app.drive), 0)

    def width(self):
        s = self.app.s
        return int(min(420 * s, max(300 * s, self.app.root.winfo_width() - 40 * s)))

    def can_pick(self, i):
        return True

    def pick(self, i):
        self.app.switch_drive(self.rows[i]["drive"])

    def draw_row(self, r, i, y, w):
        app, th, s, f, bg = self.app, self.app.th, self.app.s, self.app.fonts, self.app.th["menu_bg"]
        current = r["drive"] == app.drive
        if current or i == self.hover:
            self.row_box(y, w, th["sel"] if i == self.hover else mix(bg, th["sel"], 0.55))

        def ink(colour):
            return mix(colour, bg, 0.45) if r["off"] else colour

        cy, x = y + (self.row_h - 2 * s) / 2, self.pad + 10 * s
        self.create_text(x, cy, anchor="w", text=r["drive"], font=f["drive"], fill=ink(th["text"]))
        x += 44 * s
        end_w = f["ui_on"].measure(r["end"]) if r["end"] else 0
        room = w - x - self.pad - 14 * s - end_w - 12 * s
        self.create_text(x, cy - 8.5 * s, anchor="w", text=fit(r["name"], f["ui_on"], room, keep_end=False),
                         font=f["ui_on"], fill=ink(th["text"]))
        self.create_text(x, cy + 9 * s, anchor="w", text=fit(r["sub"], f["mono"], room, keep_end=False),
                         font=f["mono"], fill=ink(th["sub"]))
        if r["end"]:
            colour = th["warn"] if r["end"] == "Build index" else th["accent"] if th["dark"] else th["kicker"]
            self.create_text(w - self.pad - 12 * s, cy, anchor="e", text=r["end"], font=f["ui_on"], fill=colour)


class Page(tk.Frame):
    """A tab other than Files. The window calls shown() when it comes to the
    front, key(name) for each of KEYS while it is in front, may_close() before
    the window closes (False keeps it open) and close() as it does."""

    def __init__(self, app):
        super().__init__(app.root, bg=app.th["page"])
        self.app = app

    def shown(self):
        pass

    def key(self, name):
        if name == "escape":
            self.app.ask_close()

    def may_close(self):
        return True

    def close(self):
        pass


class Setting:
    """An on/off choice in the options row."""

    def __init__(self, on):
        self.on = on


# --------------------------------------------------------------------------
# The window
# --------------------------------------------------------------------------

class App:
    def __init__(self, root, folder, drive):
        self.root, self.folder, self.drive = root, folder, drive
        self.look, self.windows_dark = looks.Choice(), windows_dark_mode()
        self.th = th = dict(self.look.look(self.look.side(self.windows_dark)))   # shared by every part: see recolour
        self.s = s = root.winfo_fpixels("1i") / 96.0
        root.title(window_title(folder))
        root.configure(bg=th["page"])
        root.geometry(f"{int(820 * s)}x{int(600 * s)}")
        root.minsize(int(620 * s), int(460 * s))
        root.update_idletasks()
        style_title_bar(root, th)
        self.fonts = make_fonts(root, th, s)
        self.logo_small, self.logo_big = logo_image(round(24 * s), root), logo_image(round(48 * s), root)
        whole_disk = len(folder.rstrip("\\")) <= 2
        self.home, self.from_folder = drive, not whole_disk   # the drive the window was opened on
        self.only_here = Setting(not whole_disk)
        self.how, self.kind, self.sort = (CHOICES[name][0][0] for name in ("how", "kind", "sort"))
        self.pending, self.asked_at, self.keep_seq = None, 0.0, None   # pending: Enter came before the results did
        self.more_left = self.more_asked = False
        self.last = None   # what the search on show returned
        self.query = tk.StringVar()
        self.seq, self.shown_seq, self.after_id, self.ready, self.gen = 0, 0, None, False, 0
        self.inbox, self.closed, self.note, self.searcher = queue.Queue(), False, None, None
        self.filling, self.not_filled = set(), set()   # drives whose gap is being filled, and where that failed
        self.tab, self.pages = "files", {}
        self.popup, self.popup_from, self.popup_new, self.popup_size = None, None, False, None   # see open_popup
        self.idle = {}   # what is to run once Tk has nothing else to do: name -> id

        self.tabs = TabBar(self)
        self.tabs.pack(fill="x")
        self.files = tk.Frame(root, bg=th["page"])
        self.files.pack(fill="both", expand=True)
        self.header = Header(self)
        self.header.pack(fill="x", pady=(int(4 * s), 0))
        self.entry, self.count = self.header.entry, self.header.count
        self.footer = Footer(self)
        self.footer.pack(side="bottom", fill="x")
        self.listwrap = Panel(self.files, th, s)
        self.listwrap.pack(fill="both", expand=True, padx=int(20 * s))
        self.banner = Banner(self)
        self.icons = Icons(round(24 * s), self.post)
        self.icons.start()
        self.list = ResultList(self.listwrap, self, self.icons)
        self.list.motion = windows_animations_on()
        self.list.on_end = self.want_more
        self.listwrap.hold(self.list)

        self.poll_id = root.after(25, self._poll)
        root.bind("<FocusIn>", lambda e: self.came_back(), add="+")
        self.query.trace_add("write", lambda *a: self.changed())
        for key, name in KEYS:
            root.bind(key, lambda e, name=name: (self.on_key(name, e), "break")[1])
        root.bind("<Button-1>", self._click_anywhere, add="+")
        root.bind("<Button-3>", self._click_anywhere, add="+")
        root.bind("<FocusOut>", lambda e: self.when_idle("left", self.left), add="+")
        root.bind("<Configure>", self._resized, add="+")
        root.protocol("WM_DELETE_WINDOW", self.ask_close)
        self.list.show_state("loading", "Opening the index")
        self.footer.set_status("Getting ready")
        self.entry.focus_set()

    # --- tabs and keys ---
    def show_tab(self, name):
        """Show one tool. Each tab other than Files is made the first time it is shown."""
        if name == self.tab:
            return
        self.close_popup()
        old = self.files if self.tab == "files" else self.pages[self.tab]
        old.pack_forget()
        if name != "files" and name not in self.pages:
            self.pages[name] = make_page(name, self)
        new = self.files if name == "files" else self.pages[name]
        new.pack(fill="both", expand=True)
        self.tab = name
        self.tabs.draw()
        if name == "files":
            self.entry.focus_set()
        else:
            new.shown()

    def on_key(self, name, e=None):
        """A key from KEYS, for the open menu, or else for the tab on show."""
        if self.popup is not None and name in ("down", "up", "open", "escape"):
            self.popup.key(name)
            return
        if name.startswith("tab") and name[3:].isdigit():
            self.show_tab(TABS[int(name[3:]) - 1][0])
            return
        if name == "colours":
            self.open_colours()
            return
        if name in ("next_tab", "prev_tab"):
            names = [n for n, _ in TABS]
            self.show_tab(names[(names.index(self.tab) + (1 if name == "next_tab" else -1)) % len(names)])
            return
        if self.tab != "files":
            self.pages[self.tab].key(name)
            return
        fn = {"down": lambda: self.list.step(1), "up": lambda: self.list.step(-1),
              "pgdn": lambda: self.list.step(self.list.page()), "pgup": lambda: self.list.step(-self.list.page()),
              "top": lambda: self.list.step(-len(self.list.items)), "bottom": lambda: self.list.step(len(self.list.items)),
              "open": lambda: self.open_selected(False), "run": lambda: self.open_selected(True),
              "copy": self.copy_path, "escape": lambda: self.escape(e), "drives": self.open_drives}.get(name)
        if fn:
            fn()

    # --- colours ---
    def open_colours(self):
        self.drop_down(self.tabs, "colours", None, lambda app, rows: ColourMenu(app))

    def set_mode(self, mode):
        """Follow Windows (system), or stay light or dark."""
        self.look.mode = mode
        self.look.save()
        self.recolour()

    def set_look(self, side, key):
        """Use a set for dark or for light: the menu offers those of the one on show."""
        setattr(self.look, side, key)
        self.look.save()
        self.recolour()

    def recolour(self):
        """Put the chosen colours on everything there is, and leave the rest as it is."""
        look = self.look.look(self.look.side(self.windows_dark))
        if look != self.th:
            self.th.clear()
            self.th.update(look)
            make_fonts(self.root, self.th, self.s, self.fonts)
            style_title_bar(self.root, self.th)
            self.list.row_h = int(self.th["row_h"] * self.s)
            if self.last is not None and self.header.counts[0]:
                self.header.set_count(*self.count_text(self.last))   # each side words it its own way
            self._dress_all(self.root)
        if self.popup is not None:
            self.popup.draw()

    def _dress_all(self, w):
        dress(w, self.th)
        if hasattr(w, "draw"):
            w.draw()
        for child in w.winfo_children():
            self._dress_all(child)

    # --- drives ---
    def here_shown(self):
        """Whether "Only <folder>" is offered: the window was opened on a folder, on the drive shown."""
        return self.from_folder and self.drive == self.home

    def whole_pressed(self):
        if self.only_here.on:
            self.set_scope(False)
        else:
            self.open_drives()

    def open_drives(self):
        self.drop_down(self.header, "whole", drive_rows(fs.local_drives(), self.drive, self.note), DriveMenu,
                       int(3 * self.s))   # the track around the button

    # --- menus: one at a time, on any tab ---
    def drop_down(self, canvas, tag, rows, kind=RowMenu, edge=0):
        """The menu under a drawn button, or no menu if that one was open.
        edge: how far what surrounds the button reaches past it."""
        opener = canvas, tag
        if self.popup_from == opener:
            self.close_popup()
            return
        x1, y1, _, y2 = canvas.bbox(tag) or (int(20 * self.s), 0, 0, int(104 * self.s))
        left, top = canvas.winfo_rootx() - self.root.winfo_rootx(), canvas.winfo_rooty() - self.root.winfo_rooty()
        gap = int(5 * self.s)
        self.open_popup(kind(self, rows), left + x1 - edge, top + y2 + edge + gap, top + y1 - edge - gap, opener)

    def context(self, rows, e):
        """The menu at the pointer, for a right-click."""
        y = e.y_root - self.root.winfo_rooty()
        self.open_popup(RowMenu(self, rows), e.x_root - self.root.winfo_rootx(), y, y)

    def open_popup(self, menu, x, y, above, opener=None):
        """Show menu with its corner at x, y in the window. One that doesn't
        fit there ends at above instead, on the side with more room."""
        self.close_popup()
        edge = int(8 * self.s)
        w, h = max(self.root.winfo_width(), edge * 4), max(self.root.winfo_height(), edge * 4)
        width = min(menu.width(), w - 2 * edge)
        x = max(edge, min(x, w - width - edge))
        below, over = h - edge - y, above - edge
        if menu.height() > max(below, 0) and over > below:
            menu.fit_in(over)
            y = above - menu.height()
        else:
            menu.fit_in(below)
        self.popup, self.popup_from, self.popup_new, self.popup_size = menu, opener, True, (w, h)
        self.when_idle("settled", self._popup_settled)
        menu.unroll(int(x), int(y), int(width))
        self.root.tk.call("raise", menu._w)   # over the tab's widgets (a Canvas's own lift() moves drawn items)
        menu.paint(width)
        if opener:
            opener[0].draw()

    def close_popup(self):
        if self.popup is None:
            return
        opener = self.popup_from
        self.popup.destroy()
        self.popup = self.popup_from = None
        if opener and not self.closed:
            opener[0].draw()

    def when_idle(self, name, fn):
        """Run fn once this event is over, unless the window closes first."""
        def go():
            self.idle.pop(name, None)
            fn()

        if name not in self.idle and not self.closed:
            self.idle[name] = self.root.after_idle(go)

    def _popup_settled(self):
        self.popup_new = False

    def _click_anywhere(self, e):
        """Any click outside the menu closes it. The click that opened it ends up here too."""
        if self.popup_new:
            self.popup_new = False
        elif self.popup is not None and e.widget is not self.popup:
            self.close_popup()

    def left(self):
        """The keyboard went somewhere. To another program: close the menu, as Windows' own would."""
        if self.popup is not None and self.root.focus_displayof() is None:
            self.close_popup()

    def _resized(self, e):
        if self.popup is not None and e.widget is self.root and (e.width, e.height) != self.popup_size:
            self.close_popup()

    def drive_info(self, drive):
        for d in fs.local_drives():
            if d["drive"] == drive:
                return d
        return {"drive": drive, "label": "", "fs": "", "problem": fs.drive_problem(drive),
                "indexed": os.path.exists(fs.db_path(drive))}

    def switch_drive(self, drive):
        """Search another drive: picked in the drive menu."""
        self.close_popup()
        if drive == self.drive and self.searcher is not None:
            return
        self.stop_searching()
        self.drive, self.note = drive, None
        self.banner.hide()
        if not self.here_shown():
            self.only_here.on = False
        self.header.set_count("")
        self.header.draw()
        self.entry.focus_set()
        self.use(self.drive_info(drive))

    def begin(self):
        """Start on the window's own drive: search it, or say why not yet."""
        self.use(self.drive_info(self.drive))

    def use(self, info):
        d = info["drive"]
        if info["problem"]:
            if info["fs"]:
                body, foot = (f"{d} is {info['fs']}. Sonar reads the NTFS file table, so it searches NTFS drives "
                              "only."), f"{d} is not NTFS"
            else:
                body, foot = info["problem"], f"{d} is locked" if "BitLocker" in info["problem"] else \
                    f"{d} can't be read"
            self.list.show_state("blocked", f"Sonar can't search {d}", body)
            self.footer.set_status(foot, "info")
        elif not info["indexed"]:
            self.list.show_state("noindex", f"No index of {d} yet",
                                 f"Building it reads {d}’s file table once. Windows asks for admin rights, and it "
                                 "takes about 30 s.", f"Build the index of {d}", lambda: _build_then_start(self, d))
            self.footer.set_status(f"{d} has no index yet", "warn")
        else:
            self.start()

    # --- getting ready ---
    def start(self):
        self.ready = False
        gen = self.gen = self.gen + 1   # what an older searcher still posts is dropped

        def status(*a):
            if gen == self.gen:
                self.set_status(*a)

        def done(seq, r):
            if gen == self.gen:
                self.show(seq, r)

        def more(*a):
            if gen == self.gen:
                self.add_more(*a)

        self.searcher = Searcher(self.drive, self.post, status, done, more)
        self.searcher.start()

    def stop_searching(self):
        """Stop the searcher and drop anything it still posts. Returns it, so
        a rebuild can wait for its connection to close."""
        old, self.searcher, self.ready = self.searcher, None, False
        self.gen += 1
        self.seq += 1
        if old:
            old.stop()
        return old

    def post(self, fn):
        """Called from the search thread: Tk may only be touched from the
        window's own thread, so the work waits in a queue that _poll empties."""
        self.inbox.put(fn)

    def _poll(self):
        while True:
            try:
                fn = self.inbox.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception:  # one failed update must not stop the window taking any more
                _log_error(traceback.format_exc())
        if self.closed:
            return
        if self.icons.fresh:  # icons arrived: redraw once for the whole batch
            self.icons.fresh = False
            if self.list.state == "results":
                self.list.draw()
        self.poll_id = self.root.after(25, self._poll)

    def set_status(self, kind, info=None):
        """How getting ready goes, from the search thread (see Searcher)."""
        if kind == "setup":
            self.list.show_state("loading", "Setting up instant search", "This happens once and takes about 10 s.")
        elif kind == "catching_up":
            self.list.show_state("loading", "Catching up on changes" + (f" since {clock(info)}" if info else ""))
            self.footer.set_status("Catching up")
        elif kind == "ready":
            self.ready, self.note = True, info
            self.apply_note()
            self.show_index_state()
            self.changed()
        elif kind == "error":
            self.ready = False
            self.list.show_state("error", "Search stopped with an error.", info, "Rebuild index", self.rebuild)
            self.footer.set_status("Search stopped", "warn")

    def apply_note(self):
        """Show a blind spot in the index, when the last catch-up found one, and have it filled."""
        note = self.note or {}
        if note.get("gap"):
            text = fs.gap_text(note["gap"], fix="").strip()
            if self.drive in self.not_filled:
                self.banner.show("BLIND SPOT", text, "A rebuild fills the gap in about 30 s.", "Rebuild index")
            else:
                self.banner.show("FILLING A BLIND SPOT", text,
                                 "Sonar is finding them now, usually in under a minute. You can search meanwhile.", None)
                self.fill_gap()
        elif note.get("error"):
            self.banner.show("BLIND SPOT", "Recent changes may be missing: the change journal could not be read "
                                           f"({note['error'].rstrip('.')}).",
                             "A rebuild reads the whole drive again in about 30 s.", "Rebuild index")
        else:
            self.not_filled.discard(self.drive)
            self.banner.hide()

    def fill_gap(self):
        """Fill the blind spot of the drive on show, in a program of its own."""
        drive = self.drive
        if drive in self.filling:
            return
        self.filling.add(drive)

        def work():
            try:
                fs.start_catch_up(drive).wait()
                con = fs.open_index(drive)
                try:
                    gap = fs.index_gap(fs.read_meta(con))
                finally:
                    con.close()
            except Exception:
                _log_error(traceback.format_exc())
                gap = True   # not filled, whatever stopped it
            self.post(lambda: self.gap_filled(drive, not gap))

        threading.Thread(target=work, daemon=True).start()

    def gap_filled(self, drive, whole):
        self.filling.discard(drive)
        if not whole:
            self.not_filled.add(drive)
        if drive != self.drive or self.searcher is None:   # another drive was picked, or a rebuild has begun
            return
        if whole:
            self.searcher.last_update = 0.0   # the next search reads the index's state again
            self.note = {"gap": None, "error": None, "at": time.time()}
        self.apply_note()
        self.show_index_state()
        if whole and self.ready and self.list.state in ("results", "nothing") and self.after_id is None:
            self.search_now(keep=True)

    def show_index_state(self):
        note = self.note or {}
        if note.get("error"):
            self.footer.set_status("Recent changes not read", "warn")
        elif note.get("at"):
            self.footer.set_status(f"Caught up at {clock(note['at'])}", "warn" if note.get("gap") else "ok")
        else:
            self.footer.set_status("Not caught up yet")

    def rebuild(self):
        """Build the index again, to fill a blind spot. The searcher goes
        first: its connection holds the index file open."""
        _build_then_start(self, self.drive, wait_for=self.stop_searching())

    def build_failed(self, why=None):
        """why: what went wrong, in cmd_build's words."""
        self.banner.mode = "note"  # no Done to linger on
        self.banner.hide()
        why = why or "The Windows prompt was declined, or the build stopped."
        if os.path.exists(fs.db_path(self.drive)):  # a rebuild that did not happen: the old index is still there
            self.list.show_state("error", "The index wasn't rebuilt.", why, "Search the old index", self.start)
        else:
            self.list.show_state("error", "The index wasn't built.", why, "Try again",
                                 lambda: _build_then_start(self, self.drive))
        self.footer.set_status("Build stopped", "warn")

    # --- searching ---
    def changed(self):
        self.close_popup()   # typing goes on behind an open menu
        self.pending = None
        if self.after_id:
            self.root.after_cancel(self.after_id)
        self.after_id = self.root.after(WAIT_MS, self.search_now)

    def asked_for(self):
        return wd.read_query(self.query.get(), self.how)

    def search_now(self, keep=False):
        self.after_id = None
        if not self.ready:
            return
        q = self.asked_for()
        self.seq += 1
        self.asked_at, self.keep_seq = time.time(), self.seq if keep else None
        self.more_left = self.more_asked = False
        if not q.terms:
            self.shown_seq = self.searcher.latest = self.seq
            self.header.set_count("")
            self.list.show_state("start", "Type any part of a name.",
                                 "Also: *.mp4, “exact words”, ext:pdf, or -word to leave a word out")
            self.show_index_state()
            return
        self.searcher.submit(self.seq, q, self.folder if self.only_here.on else None, self.kind, self.sort)

    def came_back(self):
        """The window has the keyboard again: files may have changed meanwhile,
        or Windows gone from light to dark."""
        dark = windows_dark_mode()
        if dark != self.windows_dark:
            self.windows_dark = dark
            self.recolour()
        if self.ready and self.tab == "files" and self.list.state == "results" and self.after_id is None and \
                self.shown_seq == self.seq and len(self.list.items) <= PAGE and time.time() - self.asked_at > LOOK_AGAIN:
            self.search_now(keep=True)

    def show(self, seq, r):
        if seq != self.seq:
            return  # an older search finished after a newer one was asked for
        self.shown_seq = seq
        pending, self.pending = self.pending, None
        if r.get("error"):
            self.header.set_count("")
            self.list.show_state("error", r["error"], "", *self.widen())
            return
        if r.get("note"):
            self.note = r["note"]
            self.apply_note()
        typed = self.query.get().strip()
        self.more_left, self.more_asked, self.last = r.get("more", False), False, r
        if r["results"]:
            self.list.set_items(r["results"], r.get("closest") or self.asked_for().terms, r.get("info"),
                                keep=seq == self.keep_seq)
        else:
            title = f"No echo for “{typed}”."
            if r.get("elsewhere") and self.kind:
                title = f"No {ONE_OF_KIND[self.kind]} called “{typed}”."
            self.list.show_state("nothing", title, *self.nothing_hint(r.get("elsewhere")))
        self.header.set_count(*self.count_text(r))
        if r.get("closest"):
            self.footer.set_status(f"No “{typed}”, only the closest.", "warn")
        elif r.get("method") == "scan":
            self.footer.set_status("1 or 2 letters read every name. 3 or more is instant.")
        elif r.get("orphans"):
            self.footer.set_status(f"Left out {fs.rs.plural(r['orphans'], 'result')} whose folder left the index.")
        else:
            self.show_index_state()
        if pending is not None and r["results"]:
            self.open_selected(pending)

    def want_more(self):
        """The list is near its end: fetch the next page, if there is one."""
        if self.more_left and not self.more_asked and self.shown_seq == self.seq and self.searcher:
            self.more_asked = True
            self.searcher.more(self.seq)

    def add_more(self, seq, rows, total, left):
        if seq != self.seq:
            return
        self.more_left, self.more_asked = left, False
        self.last["total"] = total
        self.list.add_items(rows)
        self.header.set_count(*self.count_text(self.last))

    def widen(self):
        """The button that searches the whole drive, when the search is in a folder."""
        if self.only_here.on:
            return f"Search all of {self.drive}", lambda: self.set_scope(False)
        return None, None

    def nothing_hint(self, elsewhere=False):
        """What to try when nothing matched, and a button that does it.
        elsewhere: the name is there, only not as the kind or type asked for."""
        if self.only_here.on:
            return ("Fewer letters, or the whole drive?",) + self.widen()
        if self.kind:
            only = f"You are looking at {dict(CHOICES['kind'])[self.kind].lower()} only."
            return "Other kinds of file have that name." if elsewhere else only, "Look at everything", \
                lambda: self.choose("kind", None)
        if elsewhere:
            return "Other types of file have that name. Leave out ext: to see them.", None, None
        return "Try fewer letters, or check the spelling.", None, None

    def count_text(self, r):
        """'18 matches · 0.01 s' (in the light theme '18 matches in 0.01 s'), and
        just '18 matches' for when the window is too narrow for that."""
        n = r["total"]
        short = fs.rs.plural(n, "match", "matches")
        if self.th["dark"]:
            full, sep = f"{short} · {r['seconds']:.2f} s", " · "
        else:
            full, sep = f"{short} in {r['seconds']:.2f} s", ", "
        if not r.get("sorted", True):
            full += f"{sep}best {fs.STAT_CAP:,} in order"
        elif n > fs.RANK_CAP:
            full += f"{sep}best {fs.RANK_CAP:,} listed"
        return full, short

    def set_scope(self, here):
        if self.only_here.on != here:
            self.only_here.on = here
            self.header.draw()
            self.changed()

    def choose(self, name, value):
        """Set one of CHOICES: how words are read, what kind of thing, in what order."""
        if getattr(self, name) != value:
            setattr(self, name, value)
            self.header.draw()
            self.changed()

    def choice_menu(self, name):
        """The menu under one of the options."""
        self.drop_down(self.header, name, [
            menu_row(label, lambda v=value: self.choose(name, v), on=value == getattr(self, name))
            for value, label in CHOICES[name]])

    # --- actions ---
    def open_selected(self, open_it):
        if self.ready and self.query.get().strip() and (self.after_id is not None or self.shown_seq != self.seq):
            self.pending = open_it   # what is listed is not what was typed: wait for that
            return
        item = self.list.selected()
        if not item:
            return
        path = item[0]
        if fs.look([path])[0] is None:
            self.footer.set_status(f"{os.path.basename(path)} is no longer there.", "warn")
            return
        try:
            if open_it:
                os.startfile(path)
            else:
                subprocess.Popen(f'explorer /select,"{path}"')
        except OSError as e:
            self.footer.set_status(f"Could not open {os.path.basename(path)}: {e.strerror or e}", "warn")

    def copy_path(self):
        item = self.list.selected()
        if item:
            self.root.clipboard_clear()
            self.root.clipboard_append(item[0])
            self.footer.set_status("Copied ", "ok", tail=item[0])

    def menu_at(self, e):
        self.context([menu_row("Show in folder", lambda: self.open_selected(False), keys="Enter"),
                      menu_row("Open", lambda: self.open_selected(True), keys="Ctrl+Enter"),
                      menu_row("Copy path", self.copy_path, keys="Ctrl+Shift+C")], e)

    def escape(self, _e):
        if self.query.get():
            self.query.set("")
        else:
            self.ask_close()

    def ask_close(self):
        """The window's close button, and Esc: a tab busy with something that
        must not be cut short (a recording) asks first."""
        for page in self.pages.values():
            if not page.may_close():
                return
        self.close()

    def close(self):
        self.closed = True
        for job in (self.poll_id, self.after_id, *self.idle.values()):
            if job:
                self.root.after_cancel(job)
        self.idle.clear()
        self.list.stop_anim()
        self.banner._cancel()
        self.close_popup()
        for page in self.pages.values():
            page.close()
        if self.searcher:
            self.searcher.stop()
        self.icons.stop()
        self.root.destroy()


def _log_error(text):
    try:
        os.makedirs(fs.rs.DATA_DIR, exist_ok=True)
        with open(os.path.join(fs.rs.DATA_DIR, "files-window-error.log"), "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + text + "\n")
    except OSError:
        pass


KEYS = [("<Down>", "down"), ("<Up>", "up"), ("<Next>", "pgdn"), ("<Prior>", "pgup"), ("<Return>", "open"),
        ("<Control-Return>", "run"), ("<Control-Shift-C>", "copy"), ("<Control-Shift-c>", "copy"),
        ("<Control-Home>", "top"), ("<Control-End>", "bottom"),
        ("<Escape>", "escape"), ("<Alt-Down>", "drives"), ("<Control-comma>", "colours"), ("<Control-Key-1>", "tab1"), ("<Control-Key-2>", "tab2"),
        ("<Control-Key-3>", "tab3"), ("<Control-Tab>", "next_tab"), ("<Control-Shift-Tab>", "prev_tab")]


def make_page(name, app):
    """The Registry or Clean room tab, made the first time it is shown."""
    if name == "registry":
        import regsearch_window
        return regsearch_window.RegistryPage(app)
    import cleanroom_window
    return cleanroom_window.CleanPage(app)


def _build_then_start(app, drive, wait_for=None):
    """Build the index of drive on a thread (Windows asks for administrator
    rights), then start searching. wait_for is a searcher being replaced: its
    connection must be closed before the new index can take the file's place."""
    rebuilding = os.path.exists(fs.db_path(drive))
    app.list.show_state("building", f"{'Rebuilding' if rebuilding else 'Building'} the index of {drive}",
                        "Approve the Windows prompt. It takes about 30 s.")
    app.footer.set_status("Rebuilding the index" if rebuilding else "Building the index")
    app.header.set_count("")
    app.banner.start_build(rebuilding)

    failure = [None]   # why the build failed, in cmd_build's words

    def report(step, done=0, total=0, rough=False, why=None):
        if step == "failed":
            failure[0] = why
            return

        def show():
            if app.drive != drive:   # another drive was picked: its banner is not this build's
                return
            app.banner.set_step(step, done, total, rough)
            if step == "reading" and done == 0:  # the prompt was approved
                app.list.show_state("building", app.list.title, "Search is back when it's done.")
        app.post(show)

    def work():
        if wait_for is not None:
            wait_for.join(30)
        try:
            code = fs.cmd_build(drive, progress=report)
        except Exception as e:   # the helper stopped, or timed out: its own words say which
            code, failure[0] = 1, f"The build stopped: {e}"
            _log_error(traceback.format_exc())

        def then():
            if app.drive == drive:   # still on that drive: another may have been picked meanwhile
                app.start() if code == 0 else app.build_failed(failure[0])

        app.post(then)

    threading.Thread(target=work, daemon=True).start()


def window_title(folder):
    return f"Sonar - {folder}"


def default_folder():
    """Where the window opens with no folder given: the whole system drive."""
    return fs.system_drive() + "\\"


def bring_forward(folder):
    """If a Sonar window for this folder is already open, restore it, bring it
    to the front and return True, so a second press of the shortcut (or a
    second right-click) never opens a second copy."""
    user32 = ctypes.windll.user32
    user32.FindWindowW.restype = ctypes.c_void_p
    hwnd = user32.FindWindowW("TkTopLevel", window_title(folder))
    if not hwnd:
        return False
    hwnd = ctypes.c_void_p(hwnd)
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    user32.SetForegroundWindow(hwnd)
    return True


def run(folder):
    folder = fs.norm_folder(folder)
    make_dpi_aware()
    try:
        drive = fs.norm_drive(folder[:2])
    except ValueError:  # a network folder (\\server\share): there is no file table to read
        messagebox.showinfo("Sonar", f"Sonar searches local NTFS drives, so it can't search\n{folder}")
        return 1
    if bring_forward(folder):
        return 0
    # Its own taskbar identity, so the taskbar shows Sonar's icon rather than python's.
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Sonar.FileSearch")
    load_fonts()
    root = tk.Tk()
    root.iconbitmap(default=fs.ICON)
    try:
        app = App(root, folder, drive)
        app.begin()
        root.mainloop()
        return 0
    except Exception:
        err = traceback.format_exc()
        _log_error(err)
        messagebox.showerror("Sonar", "Something went wrong:\n\n" + err.splitlines()[-1])
        return 1


if __name__ == "__main__":
    sys.exit(run(sys.argv[1] if len(sys.argv) > 1 else default_folder()))
