"""The colours of the Sonar window: seven dark sets and seven light ones, and
which of them is chosen.

A set is written as the few colours that make it what it is. Every surface,
edge and quieter text is mixed from those, so all sets are built alike and
only the colours differ. The choice is kept in window.json in Sonar's data
folder: the set for dark, the set for light, and whether to follow Windows
or stay with one of the two."""

from __future__ import annotations

import json
import os

import regsearch as rs

PATH = os.path.join(rs.DATA_DIR, "window.json")
MODES = [("system", "System"), ("light", "Light"), ("dark", "Dark")]
DEFAULT = {"dark": "squid-ink", "light": "lagoon"}


def mix(a, b, t):
    """The colour t of the way from a to b. Tk has no see-through colours, so
    a fade is mixed with the colour underneath."""
    t = min(1.0, max(0.0, t))
    return "#" + "".join(f"{round(int(a[i:i + 2], 16) * (1 - t) + int(b[i:i + 2], 16) * t):02X}" for i in (1, 3, 5))


def _dark(name, page, text, line, accent, warn, glyph, buoy, ink, dot="#C4221A"):
    """line: the brightest tone of the water, which every edge and surface is
    mixed from. ink: what is written on the accent colour. dot: the light on
    the Record button."""
    def sea(t):
        return mix(page, line, t)

    def say(t):
        return mix(page, text, t)

    bright = mix(text, "#FFFFFF", 0.5)
    return {
        "name": name, "dark": True,
        "page": page, "text": text, "sub": say(.62), "body": say(.70), "accent": accent,
        "field": sea(.22), "field_line": sea(.75), "field_line_w": 1, "field_shadow": None,
        "mark_dot": accent, "mark_arcs": accent, "idle_arcs": sea(.75),
        "cursor": accent, "select_bg": sea(.62), "select_text": bright,
        "track": sea(.12), "track_line": sea(.42), "pill": sea(.42), "pill_shadow": None,
        "toggle_bg": page, "toggle_line": sea(.42), "toggle_h": 36,
        "box_line": mix(line, text, .25), "box_on": accent, "box_check": ink,
        "list_bg": page, "list_line": None, "list_pad": 0, "row_h": 50, "row_pad": 12, "row_r": 10,
        "sel": sea(.40), "hover": sea(.15), "text_sel": bright, "sub_sel": say(.74), "hint": say(.86),
        "hit": accent, "hit_mark": None, "glyph": glyph,
        "kbd_text": say(.86), "kbd_line": sea(.62), "kbd_bg": None,
        "footer_line": sea(.32), "dot_ok": accent, "dot_info": say(.62), "dot_warn": warn,
        "button": accent, "button_text": ink, "record_dot": dot, "warn": warn, "warn_button": "outline",
        "banner_bg": page, "banner_line": mix(page, warn, .42), "kicker": warn,
        "bar": sea(.62), "ring": sea(.75), "ring_inner": sea(.42), "wave": sea(.75),
        "buoy": buoy, "buoy_white": text, "buoy_edge": page, "buoy_sea": glyph,
        "buoy_lamp": accent, "buoy_lamp_off": mix(page, accent, .35), "ripple": sea(.75), "ripple_far": sea(.42),
        "caption": page, "caption_text": say(.86), "border": sea(.42),
        "add": accent, "del": warn, "chg": glyph, "rule": sea(.32),
        "tab_line": sea(.32), "tab_text": say(.62), "tab_text_on": text, "tab_icon": say(.42), "tab_icon_on": accent,
        "menu_bg": sea(.17), "menu_line": sea(.62), "menu_shadow": mix(page, "#000000", .6),
        "term_bg": sea(.12), "term_line": sea(.42), "term_text": say(.86),
        "ansi": [say(.30), "#FF7A7A", "#45E0A0", "#FFD27A", "#7FC4E0", "#D3A6FF", "#6FE3E3", say(.86),
                 say(.45), "#FF9A9A", "#7DF0BE", "#FFE29A", "#A6D8EE", "#E2C4FF", "#9AF0F0", bright],
    }


def _light(name, page, ink, accent, button, mark, sea_tone):
    """button: the accent, deep enough for white text on it. mark: the stroke
    under matched letters. sea_tone: what edges and tracks are mixed from."""
    def sea(t):
        return mix(page, sea_tone, t)

    def say(t):
        return mix(page, ink, t)

    white = "#FFFFFF"
    return {
        "name": name, "dark": False,
        "page": page, "text": ink, "sub": say(.72), "body": say(.72), "accent": accent,
        "field": white, "field_line": accent, "field_line_w": 2, "field_shadow": sea(.16),
        "mark_dot": accent, "mark_arcs": ink, "idle_arcs": sea(.36),
        "cursor": ink, "select_bg": mark, "select_text": ink,
        "track": sea(.18), "track_line": None, "pill": white, "pill_shadow": sea(.42),
        "toggle_bg": white, "toggle_line": sea(.36), "toggle_h": 34,
        "box_line": say(.52), "box_on": button, "box_check": white,
        "list_bg": white, "list_line": sea(.28), "list_pad": 6, "row_h": 48, "row_pad": 10, "row_r": 9,
        "sel": mix(white, mark, .26), "hover": page, "text_sel": ink, "sub_sel": say(.72), "hint": ink,
        "hit": ink, "hit_mark": mark, "glyph": say(.72),
        "kbd_text": ink, "kbd_line": sea(.36), "kbd_bg": white,
        "footer_line": None, "dot_ok": ink, "dot_info": say(.52), "dot_warn": accent,
        "button": button, "button_text": white, "record_dot": white, "warn": button, "warn_button": "chunky",
        "banner_bg": mix(white, mark, .22), "banner_line": mix(mark, accent, .2), "kicker": mix(button, ink, .2),
        "bar": sea(.36), "ring": sea(.36), "ring_inner": sea(.22), "wave": sea(.65),
        "buoy": accent, "buoy_white": white, "buoy_edge": ink, "buoy_sea": ink,
        "buoy_lamp": accent, "buoy_lamp_off": mark, "ripple": sea(.85), "ripple_far": sea(.36),
        "caption": page, "caption_text": ink, "border": sea(.45),
        "add": ink, "del": button, "chg": say(.72), "rule": sea(.18),
        "tab_line": None, "tab_text": say(.72), "tab_text_on": ink, "tab_icon": say(.52), "tab_icon_on": accent,
        "menu_bg": white, "menu_line": sea(.36), "menu_shadow": sea(.42),
        "term_bg": white, "term_line": sea(.28), "term_text": ink,
        "ansi": [ink, "#C0392B", "#1E7B52", "#8A5A00", "#1F5F8B", "#7B3FA0", "#13777A", say(.72),
                 say(.52), "#C2410C", "#23935F", "#A3360A", "#2A6FA0", "#8E4DB8", "#178A8E", ink],
    }


SETS = {
    "dark": {
        "lighthouse": _dark("Lighthouse", "#0E1118", "#F1EDE2", "#3A4256", "#FFCF4A", "#FF8B73", "#A9B8D6", "#F0503C",
                            "#1C1400"),
        "trench": _dark("Trench", "#000000", "#EAF3F6", "#34444D", "#3FDCFF", "#FFB454", "#8DB4C4", "#FF6B3D",
                        "#001419"),
        "red-watch": _dark("Red watch", "#150807", "#F6E4DF", "#5E2722", "#FF6A5A", "#FFBE55", "#D9A093", "#FF6A5A",
                           "#1C0402", dot="#1C0402"),
        "kelp": _dark("Kelp", "#0E140C", "#EAF0DF", "#3B4D2B", "#B8E24C", "#FFAA60", "#8CC7A2", "#FF8A3D", "#121A02"),
        "abyss": _dark("Abyss", "#0A1033", "#E8ECFF", "#33428F", "#8FB0FF", "#FFB86B", "#9FD3F5", "#FF7E5A",
                       "#060B26"),
        "driftwood": _dark("Driftwood", "#18120C", "#F4EADB", "#54422E", "#F2A65A", "#FF8A70", "#CDB48C", "#D9603A",
                           "#1F1003"),
        "squid-ink": _dark("Squid ink", "#121314", "#EDEDEB", "#4C5054", "#F5F5F2", "#FF9466", "#A9AFB4", "#FF7340",
                           "#121314"),
    },
    "light": {
        "buoy": _light("Buoy", "#F4F8FB", "#0E2A3B", "#FF5A1F", "#C2410C", "#FFC4A8", "#7FA3B8"),
        "lighthouse": _light("Lighthouse", "#FBF6F2", "#2B1715", "#E2362B", "#C0261C", "#FFC2B8", "#C2A79C"),
        "lagoon": _light("Lagoon", "#EEF8F6", "#0A322F", "#12A594", "#0A7468", "#A6EBDD", "#7DB5AC"),
        "sandbar": _light("Sandbar", "#FAF3E6", "#38280F", "#E0921F", "#935406", "#FFDC94", "#CDB587"),
        "seagrass": _light("Seagrass", "#F3F8EC", "#1D3013", "#62A52F", "#3C7016", "#CFEDA6", "#9DB585"),
        "harbour": _light("Harbour", "#F0F4FC", "#0F1E49", "#2F5EF0", "#2148C9", "#C0D2FF", "#8FA5D6"),
        "sea-urchin": _light("Sea urchin", "#FBF3F7", "#38112E", "#CB3A86", "#A3226A", "#FBC2DE", "#CBA0B8"),
    },
}


class Choice:
    """The colours picked, read from path and kept there."""

    def __init__(self, path=None):
        self.path = path or PATH
        try:
            with open(self.path, encoding="utf-8") as f:
                saved = json.load(f)
        except (OSError, ValueError):
            saved = None
        saved = saved if isinstance(saved, dict) else {}
        self.mode = saved.get("mode") if saved.get("mode") in dict(MODES) else "system"
        self.dark, self.light = (saved.get(side) if isinstance(saved.get(side), str) and saved.get(side) in SETS[side]
                                 else DEFAULT[side] for side in ("dark", "light"))

    def save(self):
        """Keep the choice. A folder that can't be written only means it is asked for again."""
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(self.path + ".tmp", "w", encoding="utf-8") as f:
                json.dump({"mode": self.mode, "dark": self.dark, "light": self.light}, f, indent=1)
            os.replace(self.path + ".tmp", self.path)
        except OSError:
            pass

    def side(self, windows_dark):
        """dark or light, given what Windows is set to."""
        return self.mode if self.mode != "system" else "dark" if windows_dark else "light"

    def look(self, side):
        return SETS[side][getattr(self, side)]
