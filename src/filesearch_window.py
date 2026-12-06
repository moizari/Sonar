"""The search-as-you-type window for filesearch (Sonar), opened by Ctrl+Alt+F,
by `filesearch here`, and by the right-click entry "Fast search here".

Results change as you type. The search runs on its own thread with its own
connection to the index, so typing never waits for it; when you type again
before a search ends, that search is stopped and only the newest one counts.

The window follows Windows' light or dark setting. Dark is "Sounding": deep
water and a green ping. Light is "Buoy": a pale sea and an orange and white
buoy. It is drawn on Tk canvases in the fonts in src/fonts (loaded for this
process only, never installed), with Windows' own fonts standing in for any
that are missing. The moving states stand still when Windows' "Animation
effects" setting is off.

Keys: Enter shows the selected result in its folder, Ctrl+Enter opens it,
Up and Down move through results, Ctrl+Shift+C copies the path, Esc clears
the box (or closes the window when it is already empty). Right-click a
result for the same choices.
"""

from __future__ import annotations

import base64
import ctypes
import math
import os
import queue
import re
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

SHOW_MAX = 500          # results drawn in the list (the count above it is exact)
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
SOUNDING_FONTS = {
    "entry": (GROTESK[500], 20), "name": (GROTESK[500], 15), "hit": (GROTESK[700], 15),
    "path": (MONO, 12), "ui": (GROTESK[500], 13), "ui_on": (GROTESK[600], 13),
    "count": (MONO, 12), "status": (MONO, 12), "kbd": (MONO, 11), "hint": (MONO, 12),
    "title": (GROTESK[600], 15), "line": (GROTESK[500], 14), "body": (GROTESK[400], 13),
    "kicker": (GROTESK[700], 11), "button": (GROTESK[600], 13), "glyph": (GLYPHS, 15),
}
BUOY_FONTS = {
    "entry": (BRICOLAGE[400], 20), "name": (BRICOLAGE[400], 15), "hit": (BRICOLAGE[700], 15),
    "path": (INTER[400], 12), "ui": (INTER[500], 13), "ui_on": (INTER[600], 13),
    "count": (INTER[500], 12), "status": (INTER[400], 12), "kbd": (INTER[600], 11), "hint": (INTER[500], 12),
    "title": (BRICOLAGE[700], 16), "line": (BRICOLAGE[400], 14), "body": (INTER[400], 13),
    "kicker": (INTER[700], 11), "button": (INTER[600], 13), "glyph": (GLYPHS, 15),
}

THEMES = {
    "dark": {  # Sounding: deep water, a green ping
        "name": "Sounding", "dark": True, "fonts": SOUNDING_FONTS,
        "page": "#07141C", "text": "#E4EEF2", "sub": "#8FA9B5", "body": "#9DB6C1", "accent": "#45E0A0",
        "field": "#0F2532", "field_line": "#2A5568", "field_line_w": 1, "field_shadow": None,
        "mark_dot": "#45E0A0", "mark_arcs": "#45E0A0", "idle_arcs": "#2A5568",
        "cursor": "#45E0A0", "select_bg": "#1D4A5E", "select_text": "#F2F8FA",
        "track": "#0B1C26", "track_line": "#1C3A4A", "pill": "#17394A", "pill_shadow": None,
        "toggle_bg": "#07141C", "toggle_line": "#1C3A4A", "toggle_h": 36,
        "box_line": "#4E7A8E", "box_on": "#45E0A0", "box_check": "#04140D",
        "list_bg": "#07141C", "list_line": None, "list_pad": 0, "row_h": 50, "row_pad": 12, "row_r": 10,
        "sel": "#133242", "hover": "#0B1D28", "text_sel": "#F2F8FA", "sub_sel": "#9DB6C1", "hint": "#C9D6DC",
        "hit": "#45E0A0", "hit_mark": None, "glyph": "#7FC4E0",
        "kbd_text": "#C9D6DC", "kbd_line": "#2A4A5A", "kbd_bg": None,
        "footer_line": "#16303D", "dot_ok": "#45E0A0", "dot_info": "#8FA9B5", "dot_warn": "#FFB27A",
        "button": "#45E0A0", "button_text": "#04140D", "warn": "#FFB27A", "warn_button": "outline",
        "banner_bg": "#07141C", "banner_line": "#6B4A2E", "kicker": "#FFB27A",
        "bar": "#2A4A5A", "ring": "#2A5568", "ring_inner": "#1C3A4A",
        "caption": "#07141C", "caption_text": "#C9D6DC", "border": "#1C3A4A",
    },
    "light": {  # Buoy: a pale sea, an orange and white buoy
        "name": "Buoy", "dark": False, "fonts": BUOY_FONTS,
        "page": "#F4F8FB", "text": "#0E2A3B", "sub": "#4E6676", "body": "#4E6676", "accent": "#FF5A1F",
        "field": "#FFFFFF", "field_line": "#FF5A1F", "field_line_w": 2, "field_shadow": "#E2E8EC",
        "mark_dot": "#FF5A1F", "mark_arcs": "#0E2A3B", "idle_arcs": "#C9D8E2",
        "cursor": "#0E2A3B", "select_bg": "#FFC4A8", "select_text": "#0E2A3B",
        "track": "#E3ECF2", "track_line": None, "pill": "#FFFFFF", "pill_shadow": "#C3CFD7",
        "toggle_bg": "#FFFFFF", "toggle_line": "#C9D8E2", "toggle_h": 34,
        "box_line": "#7C95A6", "box_on": "#FF5A1F", "box_check": "#0E2A3B",
        "list_bg": "#FFFFFF", "list_line": "#D3DFE7", "list_pad": 6, "row_h": 48, "row_pad": 10, "row_r": 9,
        "sel": "#FFF0E8", "hover": "#F4F8FB", "text_sel": "#0E2A3B", "sub_sel": "#4E6676", "hint": "#0E2A3B",
        "hit": "#0E2A3B", "hit_mark": "#FFC4A8", "glyph": "#4E6676",
        "kbd_text": "#0E2A3B", "kbd_line": "#C9D8E2", "kbd_bg": "#FFFFFF",
        "footer_line": None, "dot_ok": "#0E2A3B", "dot_info": "#7C95A6", "dot_warn": "#FF5A1F",
        "button": "#C2410C", "button_text": "#FFFFFF", "warn": "#C2410C", "warn_button": "chunky",
        "banner_bg": "#FFF3EC", "banner_line": "#F2B393", "kicker": "#A3360A",
        "bar": "#C9D8E2", "ripple": "#7FA7C0", "ripple_far": "#C7DAE6", "wave": "#9DBBCD",
        "caption": "#F4F8FB", "caption_text": "#1B2B36", "border": "#BCCCD8",
    },
}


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


def make_fonts(root, th, s):
    families = set(tkfont.families(root))
    fonts = {}
    for role, (stack, px) in th["fonts"].items():
        face = pick_family(stack, families)
        family, weight = (face, "normal") if isinstance(face, str) else face
        fonts[role] = tkfont.Font(root, family=family, size=-max(1, round(px * s)), weight=weight)
    return fonts


def mix(a, b, t):
    """The colour t of the way from a to b. Tk has no see-through colours, so
    a fade is mixed with the colour underneath."""
    t = min(1.0, max(0.0, t))
    return "#" + "".join(f"{round(int(a[i:i + 2], 16) * (1 - t) + int(b[i:i + 2], 16) * t):02X}" for i in (1, 3, 5))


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


def match_spans(name, terms):
    """Where the search words match in name, as (start, end) pairs in order,
    touching ones joined, so the window can mark them. A plain word marks
    every place it occurs, in any case. A word with * or ? matches the whole
    name, as it does in the search, and marks the letters it spells out."""
    spans = []
    for term in terms:
        if "*" in term or "?" in term:
            if term.count("*") > 2:  # too many ways to match to try them all for a highlight
                continue
            parts = [p for p in re.split(r"([*?])", term) if p]
            pattern = "".join(".*" if p == "*" else "." if p == "?" else f"({re.escape(p)})" for p in parts)
            m = re.fullmatch(pattern, name, re.IGNORECASE | re.DOTALL)
            if m:
                spans += [m.span(g) for g in range(1, m.re.groups + 1)]
        else:
            spans += [m.span() for m in re.finditer(re.escape(term), name, re.IGNORECASE)]
    joined = []
    for a, b in sorted(spans):
        if joined and a <= joined[-1][1]:
            joined[-1] = (joined[-1][0], max(b, joined[-1][1]))
        elif b > a:
            joined.append((a, b))
    return joined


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


def draw_ping(c, cx, cy, t, th, s, moving):
    """Sounding, getting ready: rings spread from a dot, like a sonar ping."""
    for i in range(3):
        e = ease(((t - i * 0.8) % 2.4) / 2.4) if moving else (i + 1) / 4
        r = 7 * s * (1 + 6 * e)
        c.create_oval(cx - r, cy - r, cx + r, cy + r, width=max(1, 2 * s),
                      outline=mix(th["list_bg"], th["accent"], 0.9 * (1 - e)))
    c.create_oval(cx - 5 * s, cy - 5 * s, cx + 5 * s, cy + 5 * s, fill=th["accent"], outline="")


def draw_sweep(c, cx, cy, t, th, s, moving):
    """Sounding, nothing found: a radar sweep turning over empty water."""
    big, n, span = 32 * s, 12, 100.0
    lead = 90 - (t / 3.2 % 1) * 360 if moving else 60.0
    for k in range(n):
        c.create_arc(cx - big, cy - big, cx + big, cy + big, start=lead + k * span / n, extent=span / n + 1,
                     style="pieslice", outline="", fill=mix(th["list_bg"], th["accent"], 0.45 * (1 - k / n)))
    c.create_oval(cx - big, cy - big, cx + big, cy + big, outline=th["ring"])
    c.create_oval(cx - big / 2, cy - big / 2, cx + big / 2, cy + big / 2, outline=th["ring_inner"])


def draw_buoy(c, cx, top, t, th, s, moving):
    """Buoy, getting ready: the buoy bobs on its waterline and its light
    blinks. Drawn in the 200 x 118 box of the approved still."""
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

    navy, orange = th["text"], th["accent"]
    for rx, ry, colour, grow in ((30, 6, th["ripple"], 2), (50, 10, th["ripple_far"], 3)):
        rx += grow * math.sin(w) if moving else 0
        c.create_oval(ox + (100 - rx) * s, oy + (87 - ry) * s, ox + (100 + rx) * s, oy + (87 + ry) * s,
                      outline=colour, width=max(1, 1.5 * s))
    c.create_line(*pts(100, 30, 100, 17), fill=navy, width=2.5 * s, capstyle="round")
    lx, ly = pts(100, 13)
    glow = (1 + math.sin(2 * math.pi * t / 1.6)) / 2 if moving else 0.0
    c.create_oval(lx - 4 * s, ly - 4 * s, lx + 4 * s, ly + 4 * s, fill=mix(th["hit_mark"], orange, glow),
                  outline=navy, width=2 * s)
    for band, fill in (((90, 52, 94, 32, 106, 32, 110, 52), orange),
                       ((86, 66, 90, 52, 110, 52, 114, 66), "#FFFFFF"),
                       ((82, 84, 86, 66, 114, 66, 118, 84), orange)):
        c.create_polygon(*pts(*band), fill=fill, outline=navy, width=2.5 * s, joinstyle="round")
    wave = []
    for x in range(40, 161, 3):
        wave += [ox + x * s, oy + (88 - 2 * math.sin(2 * math.pi * (x - 40) / 30 - w)) * s]
    c.create_line(*wave, fill=navy, width=2.5 * s, capstyle="round", smooth=True)


def draw_waves(c, cx, top, t, th, s, moving):
    """Buoy, nothing found: two swells rolling past an empty sea. Each one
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
    window's thread. on_status hears how getting ready goes: "setup" (adding
    the name index, once), "catching_up" with when the index last caught up,
    "ready" with the note from the catch-up, and "error" with what went wrong."""

    def __init__(self, drive, post, on_status, on_done):
        super().__init__(daemon=True)
        self.drive, self.post, self.on_status, self.on_done = drive, post, on_status, on_done
        self.jobs = queue.Queue()
        self.latest = 0
        self.con = None
        self.searching = False
        self.last_update = 0.0
        self.update_note = None   # after each catch-up: {"gap": ..., "error": ..., "at": when it caught up}

    def submit(self, seq, terms, folder, all_terms):
        self.latest = seq
        self.jobs.put((seq, terms, folder, all_terms))
        if self.searching and self.con is not None:
            self.con.interrupt()

    def stop(self):
        self.jobs.put(None)
        if self.searching and self.con is not None:
            self.con.interrupt()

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
                job = self.jobs.get()
                while not self.jobs.empty():   # only the newest search matters
                    job = self.jobs.get_nowait()
                if job is None:
                    break
                seq, terms, folder, all_terms = job
                if seq != self.latest:
                    continue
                if time.time() - self.last_update > UPDATE_EVERY:
                    self._catch_up()
                try:
                    self.searching = True
                    if seq != self.latest:
                        continue
                    r = fs.search(self.con, self.drive, terms, folder, all_terms, limit=SHOW_MAX)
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
                r["note"] = self.update_note
                self.post(lambda seq=seq, r=r: self.on_done(seq, r))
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
    programs, shortcuts and folders each get their own (see shellicon)."""

    def __init__(self, size, post):
        super().__init__(daemon=True)
        self.size, self.post = size, post
        self.images = {}        # key -> PhotoImage, or None when the shell had nothing
        self.asked = set()
        self.jobs = queue.LifoQueue()   # newest first: the rows on screen now
        self.fresh = False

    def get(self, path, is_dir):
        """The icon if it is ready; otherwise asks for it once and returns None."""
        key = shellicon.cache_key(path, is_dir)
        if key in self.images:
            return self.images[key]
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
        self.fresh = True


# --------------------------------------------------------------------------
# The result list
# --------------------------------------------------------------------------

class ResultList(tk.Canvas):
    """The results, drawn by hand: only the rows on screen are drawn, each
    with the icon Windows shows for the file, its name with the matched
    letters marked, and its folder under it. With no rows to show it shows a
    state instead (getting ready, start typing, nothing found, an error);
    the getting-ready and nothing-found states move."""

    def __init__(self, master, app, icons=None):
        th, s = app.th, app.s
        super().__init__(master, bg=th["list_bg"], highlightthickness=0, bd=0, takefocus=0)
        self.app, self.th, self.fonts, self.s, self.icons = app, th, app.fonts, s, icons
        self.items, self.terms, self.sel, self.hover, self.top = [], [], -1, -1, 0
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
    def set_items(self, items, terms=()):
        self.items, self.terms = items, list(terms)
        self.state, self.title, self.body, self.action_label, self.action = "results", "", "", None, None
        self.sel, self.hover, self.top = (0 if items else -1), -1, 0
        self._restart()

    def show_state(self, state, title="", body="", action_label=None, action=None):
        """state is loading, start, nothing or error; action_label and action make a button."""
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
        if self.motion and self.state in ("loading", "nothing"):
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
        self.draw()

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
        th, s, f, rh = self.th, self.s, self.fonts, self.row_h
        over = self._total() > h
        right = w - (12 * s if over else 0)
        pad = th["row_pad"] * s
        icon_x, text_x = pad + 12 * s, pad + 36 * s
        for i in range(max(0, self.top // rh), min(len(self.items), (self.top + h) // rh + 1)):
            path, is_dir = self.items[i]
            y = i * rh - self.top
            cy, sel = y + rh / 2, i == self.sel
            if sel or i == self.hover:
                rounded(self, 0, y + 1, right, y + rh - 1, th["row_r"] * s,
                        fill=th["sel"] if sel else th["hover"], outline="")
            img = self.icons.get(path, is_dir) if self.icons else None
            if img:
                self.create_image(icon_x, cy, image=img)
            else:  # until Windows hands over the real icon, or if it has none
                self.create_text(icon_x, cy, text="\ue8b7" if is_dir else "\ue8a5", font=f["glyph"],
                                 fill=th["glyph"])
            folder, name = path.rsplit("\\", 1)
            end = self._hint(right - pad, cy, text_x) if sel else right - pad
            room = max(10, end - text_x)
            self._draw_name(text_x, cy - 8.5 * s, name, room, th["text_sel"] if sel else th["text"])
            self.create_text(text_x, cy + 10 * s, anchor="w", text=fit(folder + "\\", f["path"], room),
                             font=f["path"], fill=th["sub_sel"] if sel else th["sub"])
        if over:
            y, size = self._bar(h)
            rounded(self, w - 6 * s, y + 2 * s, w - 2 * s, y + size - 2 * s, 2 * s, fill=th["bar"], outline="")

    def _hint(self, end, cy, text_x):
        """'Show in folder' and the Enter key at the right of the selected row,
        when there is room for them. Returns where the name must stop."""
        th, s, f = self.th, self.s, self.fonts
        label = "Show in folder"
        width = f["hint"].measure(label) + 6 * s + key_width(f["kbd"], "Enter", s)
        if end - width - text_x < 200 * s:
            return end
        kw = keycap(self, end, cy, "Enter", f["kbd"], th, s, th["sel"], anchor="e")
        self.create_text(end - kw - 6 * s, cy, anchor="e", text=label, font=f["hint"], fill=th["hint"])
        return end - width - 16 * s

    def _draw_name(self, x, y, name, room, colour):
        """The name, with the letters the search matched marked: green in the
        dark theme, bold over a highlighter stroke in the light one."""
        th, plain, bold = self.th, self.fonts["name"], self.fonts["hit"]
        shown = fit(name, bold, room, keep_end=False)
        cut = len(shown) - 1 if shown != name else len(shown)
        pieces, pos = [], 0
        for a, b in match_spans(name, self.terms):
            if a >= cut:
                break
            pieces += [(shown[pos:a], False), (shown[a:min(b, cut)], True)]
            pos = min(b, cut)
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

    def _art(self):
        """(height, draw) for the picture over a state's words, or None."""
        th, s, dark = self.th, self.s, self.th["dark"]
        if self.state == "loading":
            if dark:
                return 100, lambda cx, top, t, m: draw_ping(self, cx, top + 50 * s, t, th, s, m)
            return 96, lambda cx, top, t, m: draw_buoy(self, cx, top, t, th, s, m)
        if self.state == "nothing":
            if dark:
                return 66, lambda cx, top, t, m: draw_sweep(self, cx, top + 33 * s, t, th, s, m)
            return 32, lambda cx, top, t, m: draw_waves(self, cx, top, t, th, s, m)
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
        self.bind("<Configure>", self._layout)

    def hold(self, widget):
        self.inner = self.create_window(0, 0, window=widget, anchor="nw")

    def _layout(self, e):
        th, pad = self.th, self.th["list_pad"] * self.s
        self.delete("bg")
        if th["list_line"]:
            self.tag_lower(rounded(self, 1, 1, e.width - 1, e.height - 1, 12 * self.s, fill=th["list_bg"],
                                   outline=th["list_line"], tags="bg"))
        if self.inner is not None:
            self.coords(self.inner, pad, pad)
            self.itemconfigure(self.inner, width=max(1, int(e.width - 2 * pad)),
                               height=max(1, int(e.height - 2 * pad)))


# --------------------------------------------------------------------------
# The parts around the list
# --------------------------------------------------------------------------

class Header(tk.Canvas):
    """The search field and the options under it, drawn on one canvas."""

    def __init__(self, app):
        th, s = app.th, app.s
        super().__init__(app.root, bg=th["page"], height=int(120 * s), highlightthickness=0, bd=0)
        self.app, self.counts, self.options_end, self.width = app, ("", ""), 0, 0
        self.entry = tk.Entry(self, textvariable=app.query, font=app.fonts["entry"], bd=0, relief="flat",
                              highlightthickness=0, bg=th["field"], fg=th["text"], insertbackground=th["cursor"],
                              insertwidth=max(2, round(2 * s)), selectbackground=th["select_bg"],
                              selectforeground=th["select_text"])
        self.entry_id = self.create_window(0, 0, window=self.entry, anchor="w")
        self.count = tk.Label(self, font=app.fonts["count"], bg=th["page"], fg=th["sub"], bd=0, padx=0, pady=0)
        self.count_id = self.create_window(0, 0, window=self.count, anchor="e")
        self.bind("<Configure>", lambda e: self.draw())
        for tag, fn in (("all", lambda: app.set_scope(False)), ("here", lambda: app.set_scope(True)),
                        ("every", app.toggle_all_words), ("field", self.entry.focus_set)):
            self.tag_bind(tag, "<Button-1>", lambda e, fn=fn: fn())
            if tag != "field":
                self.tag_bind(tag, "<Enter>", lambda e: self.configure(cursor="hand2"))
                self.tag_bind(tag, "<Leave>", lambda e: self.configure(cursor=""))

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
        cy, line, field = (y1 + y2) / 2, th["field_line_w"] * s, ("art", "field")
        if th["field_shadow"]:
            rounded(self, P, y1 + 2 * s, w - P, y2 + 2 * s, 12 * s, fill=th["field_shadow"], outline="", tags="art")
        rounded(self, P, y1, w - P, y2, 12 * s, fill=th["field_line"], outline="", tags=field)
        rounded(self, P + line, y1 + line, w - P - line, y2 - line, 12 * s - line, fill=th["field"], outline="",
                tags=field)
        if app.logo_small:
            self.create_image(P + 27 * s, cy, image=app.logo_small, tags=field + ("logo",))
        else:
            sonar_mark(self, P + 16 * s, cy - 11 * s, 22 * s, th["mark_dot"], th["mark_arcs"], tags=field)
        esc = keycap(self, w - P - 14 * s, cy, "Esc", app.fonts["kbd"], th, s, th["field"], anchor="e", tags=field)
        x1, x2 = P + 50 * s, w - P - 26 * s - esc
        self.coords(self.entry_id, x1, cy)
        self.itemconfigure(self.entry_id, width=max(20, int(x2 - x1)),
                           height=app.fonts["entry"].metrics("linespace") + int(4 * s))
        x = self._scope(P, 90 * s) + 8 * s if app.scope_shown else P
        self.options_end = self._every(x, 90 * s)
        self.coords(self.count_id, w - P, 90 * s)
        self._fit_count()

    def _scope(self, x, cy):
        """Where to search: [All of C:] [Only C:\\Windows]. Returns where it ends."""
        app, th, s = self.app, self.app.th, self.app.s
        on_font, off_font = app.fonts["ui_on"], app.fonts["ui"]
        segments = [("all", f"All of {app.drive}", not app.only_here.on),
                    ("here", "Only " + fit(app.folder, on_font, 260 * s), app.only_here.on)]
        widths = [on_font.measure(text) + 24 * s for _, text, _ in segments]  # the same width on or off
        h, pad = 28 * s, 3 * s
        end = x + 2 * pad + sum(widths) + 2 * s
        rounded(self, x, cy - h / 2 - pad, end, cy + h / 2 + pad, 10 * s, fill=th["track"],
                outline=th["track_line"] or "", tags="art")
        bx = x + pad
        for (tag, text, on), bw in zip(segments, widths):
            tags = ("art", tag)
            if on:
                if th["pill_shadow"]:
                    rounded(self, bx, cy - h / 2 + s, bx + bw, cy + h / 2 + s, 7 * s, fill=th["pill_shadow"],
                            outline="", tags=tags)
                rounded(self, bx, cy - h / 2, bx + bw, cy + h / 2, 7 * s, fill=th["pill"], outline="", tags=tags)
            else:  # filled, so a click anywhere on it counts
                self.create_rectangle(bx, cy - h / 2, bx + bw, cy + h / 2, fill=th["track"], outline="", tags=tags)
            self.create_text(bx + bw / 2, cy, text=text, font=on_font if on else off_font,
                             fill=th["text"] if on else th["sub"], tags=tags)
            bx += bw + 2 * s
        return end

    def _every(self, x, cy):
        """The "Every word must match" box. Returns where it ends."""
        app, th, s = self.app, self.app.th, self.app.s
        on, font = app.all_words.on, app.fonts["ui"]
        text, h, box, tags = "Every word must match", th["toggle_h"] * s, 14 * s, ("art", "every")
        end = x + 12 * s + box + 8 * s + font.measure(text) + 12 * s
        rounded(self, x, cy - h / 2, end, cy + h / 2, 10 * s, fill=th["toggle_bg"], outline=th["toggle_line"],
                tags=tags)
        bx = x + 12 * s
        if on:
            rounded(self, bx, cy - box / 2, bx + box, cy + box / 2, 3 * s, fill=th["box_on"], outline="", tags=tags)
            self.create_line(bx + 3.5 * s, cy + 0.5 * s, bx + 6 * s, cy + 3 * s, bx + 10.5 * s, cy - 2.5 * s,
                             fill=th["box_check"], width=max(1, 2 * s), capstyle="round", joinstyle="round",
                             tags=tags)
        else:
            rounded(self, bx, cy - box / 2, bx + box, cy + box / 2, 3 * s, fill=th["toggle_bg"],
                    outline=th["box_line"], width=max(1, round(1.5 * s)), tags=tags)
        self.create_text(bx + box + 8 * s, cy, anchor="w", text=text, font=font,
                         fill=th["text"] if on else th["sub"], tags=tags)
        return end


class Banner(tk.Canvas):
    """The strip over the results when recent changes may be missing from the
    index, with the one thing that fixes it: a rebuild."""

    def __init__(self, app):
        super().__init__(app.root, bg=app.th["page"], height=1, highlightthickness=0, bd=0)
        self.app, self.shown, self.pressed = app, False, False
        self.kicker, self.text, self.sub, self.action_label = "", "", "", None
        self.bind("<Configure>", lambda e: self.draw())
        self.tag_bind("button", "<ButtonPress-1>", self._press)
        self.tag_bind("button", "<ButtonRelease-1>", self._release)
        self.tag_bind("button", "<Enter>", lambda e: self.configure(cursor="hand2"))
        self.tag_bind("button", "<Leave>", lambda e: self.configure(cursor=""))

    def show(self, kicker, text, sub, action_label):
        self.kicker, self.text, self.sub, self.action_label = kicker, text, sub, action_label
        if not self.shown:
            self.shown = True
            s = self.app.s
            self.pack(fill="x", padx=int(20 * s), pady=(0, int(12 * s)), before=self.app.listwrap)
        self.draw()

    def hide(self):
        if self.shown:
            self.shown, self.pressed = False, False
            self.pack_forget()

    def action(self):
        self.app.rebuild()

    def _press(self, e):
        self.pressed = True
        self.draw()

    def _release(self, e):
        if self.pressed:
            self.pressed = False
            self.configure(cursor="")
            self.action()

    def draw(self):
        w = self.winfo_width()
        self.paint(w if w > 1 else max(300, self.app.root.winfo_width() - int(40 * self.app.s)))

    def paint(self, w):
        """Draw at w pixels wide: draw() passes the canvas's own width."""
        self.delete("all")
        if not self.shown:
            return
        th, s, f = self.app.th, self.app.s, self.app.fonts
        pad, bf = 16 * s, f["button"]
        bw, bh = bf.measure(self.action_label) + 28 * s, 36 * s
        room = max(120 * s, w - 2 * pad - bw - 24 * s)
        y = 14 * s
        self.create_text(pad, y, anchor="nw", text=self.kicker, font=f["kicker"], fill=th["kicker"])
        y += f["kicker"].metrics("linespace") + 4 * s
        line = self.create_text(pad, y, anchor="nw", text=self.text, font=f["line"], fill=th["text"], width=room)
        y = self.bbox(line)[3] + 2 * s
        sub = self.create_text(pad, y, anchor="nw", text=self.sub, font=f["body"], fill=th["body"], width=room)
        height = self.bbox(sub)[3] + 14 * s
        self.tag_lower(rounded(self, 1, 1, w - 1, height - 1, 12 * s, fill=th["banner_bg"],
                               outline=th["banner_line"]))
        x1, x2, cy, tags = w - pad - bw, w - pad, height / 2, ("button",)
        if th["warn_button"] == "chunky":  # white with an ink edge, on a solid ink shadow it presses down onto
            drop = 3 * s if self.pressed else 0
            rounded(self, x1, cy - bh / 2 + 3 * s, x2, cy + bh / 2 + 3 * s, 9 * s, fill=th["text"], outline="",
                    tags=tags)
            rounded(self, x1, cy - bh / 2 + drop, x2, cy + bh / 2 + drop, 9 * s, fill="#FFFFFF",
                    outline=th["text"], width=2 * s, tags=tags)
            self.create_text((x1 + x2) / 2, cy + drop, text=self.action_label, font=bf, fill=th["text"], tags=tags)
        else:  # an outline in the warning colour, filled a little while pressed
            rounded(self, x1, cy - bh / 2, x2, cy + bh / 2, 9 * s, outline=th["warn"],
                    fill=mix(th["banner_bg"], th["warn"], 0.18 if self.pressed else 0), tags=tags)
            self.create_text((x1 + x2) / 2, cy, text=self.action_label, font=bf, fill=th["warn"], tags=tags)
        if int(float(self["height"])) != int(height):
            self.configure(height=int(height))


class Footer(tk.Canvas):
    """The line under the results: how current the index is, then the keys."""

    KEYS = ((("Ctrl", "Shift", "C"), "copy path"), (("Ctrl", "Enter"), "open"))

    def __init__(self, app):
        super().__init__(app.root, bg=app.th["page"], height=int(40 * app.s), highlightthickness=0, bd=0)
        self.app, self.text, self.kind, self.tail = app, "", "info", ""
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
        self.th = th = THEMES["dark" if windows_dark_mode() else "light"]
        self.s = s = root.winfo_fpixels("1i") / 96.0
        root.title(window_title(folder))
        root.configure(bg=th["page"])
        root.geometry(f"{int(820 * s)}x{int(580 * s)}")
        root.minsize(int(600 * s), int(420 * s))
        root.update_idletasks()
        style_title_bar(root, th)
        self.fonts = make_fonts(root, th, s)
        self.logo_small, self.logo_big = logo_image(round(24 * s), root), logo_image(round(48 * s), root)
        whole_disk = len(folder.rstrip("\\")) <= 2
        self.scope_shown = not whole_disk
        self.only_here, self.all_words = Setting(not whole_disk), Setting(False)
        self.query = tk.StringVar()
        self.seq, self.shown_seq, self.after_id, self.ready = 0, 0, None, False
        self.inbox, self.closed, self.note, self.searcher = queue.Queue(), False, None, None

        self.header = Header(self)
        self.header.pack(fill="x")
        self.entry, self.count = self.header.entry, self.header.count
        self.footer = Footer(self)
        self.footer.pack(side="bottom", fill="x")
        self.listwrap = Panel(root, th, s)
        self.listwrap.pack(fill="both", expand=True, padx=int(20 * s))
        self.banner = Banner(self)
        self.icons = Icons(round(24 * s), self.post)
        self.icons.start()
        self.list = ResultList(self.listwrap, self, self.icons)
        self.list.motion = windows_animations_on()
        self.listwrap.hold(self.list)

        self.menu = tk.Menu(root, tearoff=0)
        self.menu.add_command(label="Show in folder", accelerator="Enter", command=lambda: self.open_selected(False))
        self.menu.add_command(label="Open", accelerator="Ctrl+Enter", command=lambda: self.open_selected(True))
        self.menu.add_command(label="Copy path", accelerator="Ctrl+Shift+C", command=self.copy_path)

        self.poll_id = root.after(25, self._poll)
        self.query.trace_add("write", lambda *a: self.changed())
        for key, fn in [("<Down>", lambda e: self.list.step(1)), ("<Up>", lambda e: self.list.step(-1)),
                        ("<Next>", lambda e: self.list.step(8)), ("<Prior>", lambda e: self.list.step(-8)),
                        ("<Return>", lambda e: self.open_selected(False)),
                        ("<Control-Return>", lambda e: self.open_selected(True)),
                        ("<Control-Shift-C>", lambda e: self.copy_path()),
                        ("<Control-Shift-c>", lambda e: self.copy_path()),
                        ("<Escape>", self.escape)]:
            root.bind(key, lambda e, fn=fn: (fn(e), "break")[1])
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.list.show_state("loading", "Opening the index")
        self.footer.set_status("Getting ready")
        self.entry.focus_set()

    # --- getting ready ---
    def start(self):
        self.ready = False
        self.searcher = Searcher(self.drive, self.post, self.set_status, self.show)
        self.searcher.start()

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
        """Show a blind spot in the index, when the last catch-up found one."""
        note = self.note or {}
        if note.get("gap"):
            self.banner.show("BLIND SPOT", fs.gap_text(note["gap"], fix="").strip(),
                             "A rebuild fills the gap in about 30 s.", "Rebuild index")
        elif note.get("error"):
            self.banner.show("BLIND SPOT", "Recent changes may be missing: the change journal could not be read "
                                           f"({note['error'].rstrip('.')}).",
                             "A rebuild reads the whole drive again in about 30 s.", "Rebuild index")
        else:
            self.banner.hide()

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
        self.banner.hide()
        old, self.searcher, self.ready = self.searcher, None, False
        if old:
            old.stop()
        _build_then_start(self, self.drive, wait_for=old)

    def build_failed(self):
        why = "The Windows prompt was declined, or the build stopped."
        if os.path.exists(fs.db_path(self.drive)):  # a rebuild that did not happen: the old index is still there
            self.list.show_state("error", "The index wasn't rebuilt.", why, "Search the old index", self.start)
        else:
            self.list.show_state("error", "The index wasn't built.", why, "Try again",
                                 lambda: _build_then_start(self, self.drive))
        self.footer.set_status("Build stopped", "warn")

    # --- searching ---
    def changed(self):
        if self.after_id:
            self.root.after_cancel(self.after_id)
        self.after_id = self.root.after(WAIT_MS, self.search_now)

    def search_now(self):
        self.after_id = None
        if not self.ready:
            return
        terms = self.query.get().split()
        self.seq += 1
        if not terms:
            self.shown_seq = self.seq
            self.searcher.latest = self.seq
            self.header.set_count("")
            self.list.show_state("start", "Type any part of a name.", "Wildcards work too, like *.mp4 or report?.docx")
            self.show_index_state()
            return
        self.searcher.submit(self.seq, terms, self.folder if self.only_here.on else None, self.all_words.on)

    def show(self, seq, r):
        if seq != self.seq:
            return  # an older search finished after a newer one was asked for
        self.shown_seq = seq
        if r.get("error"):
            self.header.set_count("")
            self.list.show_state("error", r["error"], "", *self.widen())
            return
        if r.get("note"):
            self.note = r["note"]
            self.apply_note()
        terms = self.query.get().split()
        if r["results"]:
            self.list.set_items(r["results"], terms)
        else:
            self.list.show_state("nothing", f"No echo for “{' '.join(terms)}”.", *self.nothing_hint())
        self.header.set_count(*self.count_text(r))
        if r.get("method") == "scan":
            self.footer.set_status("1 or 2 letters read every name. 3 or more is instant.")
        elif r.get("orphans"):
            self.footer.set_status(f"Skipped {fs.rs.plural(r['orphans'], 'result')} whose folder left the index.")
        else:
            self.show_index_state()

    def widen(self):
        """The button that searches the whole drive, when the search is in a folder."""
        if self.only_here.on:
            return f"Search all of {self.drive}", lambda: self.set_scope(False)
        return None, None

    def nothing_hint(self):
        """What to try when nothing matched, and a button that does it."""
        if self.only_here.on:
            return ("Fewer letters, or the whole drive?",) + self.widen()
        if self.all_words.on and len(self.query.get().split()) > 1:
            return "Fewer letters, or any one of the words?", "Match any word", self.toggle_all_words
        return "Try fewer letters, or check the spelling.", None, None

    def count_text(self, r):
        """'18 matches · 0.01 s' (in the light theme '18 matches in 0.01 s'), and
        just '18 matches' for when the window is too narrow for that."""
        n, shown = r["total"], len(r["results"])
        short = fs.rs.plural(n, "match", "matches")
        if self.th["dark"]:
            full, sep = f"{short} · {r['seconds']:.2f} s", " · "
        else:
            full, sep = f"{short} in {r['seconds']:.2f} s", ", "
        if n > shown:
            full += f"{sep}first {shown:,} shown" + ("" if r.get("sorted", True) else ", unsorted")
        return full, short

    def set_scope(self, here):
        if self.only_here.on != here:
            self.only_here.on = here
            self.header.draw()
            self.changed()

    def toggle_all_words(self):
        self.all_words.on = not self.all_words.on
        self.header.draw()
        self.changed()

    # --- actions ---
    def open_selected(self, open_it):
        item = self.list.selected()
        if not item:
            return
        path = item[0]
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
        try:
            self.menu.tk_popup(e.x_root, e.y_root)
        finally:
            self.menu.grab_release()

    def escape(self, _e):
        if self.query.get():
            self.query.set("")
        else:
            self.close()

    def close(self):
        self.closed = True
        for job in (self.poll_id, self.after_id):
            if job:
                self.root.after_cancel(job)
        self.list.stop_anim()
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


def _build_then_start(app, drive, wait_for=None):
    """Build the index of drive on a thread (Windows asks for administrator
    rights), then start searching. wait_for is a searcher being replaced: its
    connection must be closed before the new index can take the file's place."""
    app.list.show_state("loading", f"Building the index of {drive}", "Approve the Windows prompt. It takes about 30 s.")
    app.footer.set_status("Building the index")
    app.header.set_count("")

    def work():
        if wait_for is not None:
            wait_for.join(30)
        try:
            code = fs.cmd_build(drive)
        except Exception:
            code = 1
            _log_error(traceback.format_exc())
        app.post(app.start if code == 0 else app.build_failed)

    threading.Thread(target=work, daemon=True).start()


def window_title(folder):
    return f"Sonar - {folder}"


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
        if not os.path.exists(fs.db_path(drive)):
            app.list.show_state("loading", f"No index of {drive} yet")
            if messagebox.askyesno("Sonar", f"There is no index of {drive} yet.\n\nBuild it now? Windows will "
                                   "ask for administrator rights once, to read the drive's file table.", parent=root):
                _build_then_start(app, drive)
            else:
                app.close()
                return 0
        else:
            app.start()
        root.mainloop()
        return 0
    except Exception:
        err = traceback.format_exc()
        _log_error(err)
        messagebox.showerror("Sonar", "Something went wrong:\n\n" + err.splitlines()[-1])
        return 1


if __name__ == "__main__":
    sys.exit(run(sys.argv[1] if len(sys.argv) > 1 else os.getcwd()))
