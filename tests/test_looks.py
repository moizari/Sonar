"""The window's colours: the sets, the saved choice, and changing them live."""

import json
import os
import shutil
import sys
import tempfile
import tkinter as tk
import unittest

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
sys.path.insert(0, SRC)
import filesearch_window as fw  # noqa: E402
import looks  # noqa: E402
import regsearch as rs  # noqa: E402

try:
    from tests import test_window as tw
except ImportError:
    import test_window as tw


def contrast(a, b):
    def light(colour):
        parts = [int(colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        r, g, b = (v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in parts)
        return 0.2126 * r + 0.7152 * g + 0.0722 * b
    hi, lo = sorted((light(a), light(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


READ_ON = [("text", "page"), ("text", "field"), ("text", "menu_bg"), ("text_sel", "sel"), ("sub", "page"),
           ("sub", "list_bg"), ("sub", "menu_bg"), ("sub", "field"), ("sub_sel", "sel"), ("body", "list_bg"),
           ("hint", "sel"), ("hit", "list_bg"), ("hit", "sel"), ("button_text", "button"), ("warn", "page"),
           ("kicker", "banner_bg"), ("text", "banner_bg"), ("tab_text", "track"), ("tab_text_on", "page"),
           ("term_text", "term_bg"), ("select_text", "select_bg"), ("caption_text", "caption"), ("add", "list_bg"),
           ("del", "list_bg"), ("chg", "list_bg")]


class SetTests(unittest.TestCase):
    def test_the_sets_and_the_ones_used_until_another_is_picked(self):
        self.assertEqual([look["name"] for look in looks.SETS["dark"].values()],
                         ["Lighthouse", "Trench", "Red watch", "Kelp", "Abyss", "Driftwood", "Squid ink"])
        self.assertEqual([look["name"] for look in looks.SETS["light"].values()],
                         ["Buoy", "Lighthouse", "Lagoon", "Sandbar", "Seagrass", "Harbour", "Sea urchin"])
        nowhere = os.path.join(tempfile.gettempdir(), "no such folder", "window.json")   # not the user's own choice
        self.assertEqual(looks.Choice(nowhere).look("dark")["name"], "Squid ink")
        self.assertEqual(looks.Choice(nowhere).look("light")["name"], "Lagoon")

    def test_every_set_has_every_colour(self):
        every = {key for side in looks.SETS.values() for look in side.values() for key in look}
        for side, sets in looks.SETS.items():
            for key, look in sets.items():
                self.assertEqual(set(look), every, (side, key))
                self.assertEqual(look["dark"], side == "dark")
                self.assertEqual(len(look["ansi"]), 16)

    def test_all_text_can_be_read(self):
        for side, sets in looks.SETS.items():
            for key, look in sets.items():
                for ink, ground in READ_ON:
                    self.assertGreaterEqual(round(contrast(look[ink], look[ground]), 2), 4.5, (side, key, ink, ground))

    def test_the_light_on_the_record_button_can_be_seen(self):
        for side, sets in looks.SETS.items():
            for key, look in sets.items():
                self.assertGreaterEqual(contrast(look["record_dot"], look["button"]), 2.5, (side, key))


class ChoiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = os.path.join(self.tmp, "Sonar", "window.json")

    def test_the_choice_lives_with_sonars_own_data(self):
        self.assertEqual(looks.PATH, os.path.join(rs.DATA_DIR, "window.json"))

    def test_it_is_kept(self):
        c = looks.Choice(self.path)
        c.mode, c.dark, c.light = "dark", "kelp", "harbour"
        c.save()
        again = looks.Choice(self.path)
        self.assertEqual((again.mode, again.dark, again.light), ("dark", "kelp", "harbour"))

    def test_a_file_that_makes_no_sense_gives_the_usual_colours(self):
        os.makedirs(os.path.dirname(self.path))
        for text in ("", "[]", "{", json.dumps({"mode": "pink", "dark": "lagoon", "light": 7}), "\x00\xff"):
            with open(self.path, "w", encoding="latin-1") as f:
                f.write(text)
            c = looks.Choice(self.path)
            self.assertEqual((c.mode, c.dark, c.light), ("system", "squid-ink", "lagoon"), text)

    def test_a_folder_that_cannot_be_written_is_no_error(self):
        with open(os.path.join(self.tmp, "Sonar"), "w"):   # a file where the folder should be
            pass
        looks.Choice(self.path).save()

    def test_which_side_is_on_show(self):
        c = looks.Choice(self.path)
        self.assertEqual((c.side(True), c.side(False)), ("dark", "light"))
        c.mode = "light"
        self.assertEqual((c.side(True), c.side(False)), ("light", "light"))


class LookWindowTests(tw.ClickCase):
    def widgets(self, w):
        yield w
        for child in w.winfo_children():
            yield from self.widgets(child)

    def drawn(self, app):
        """Everything on show: each widget's own colours and every shape on every canvas."""
        out = []
        for w in self.widgets(app.root):
            if not w.winfo_ismapped():
                continue
            own = [str(w.cget("background"))]
            if isinstance(w, (tk.Entry, tk.Label)):
                own.append(str(w.cget("foreground")))
            if isinstance(w, tk.Entry):
                own += [str(w.cget(o)) for o in ("insertbackground", "selectbackground", "selectforeground")]
            if isinstance(w, tk.Canvas):
                own += [(w.type(i), [round(v) for v in w.coords(i)],
                         w.itemcget(i, "fill") if w.type(i) != "window" else "") for i in w.find_all()
                        if w.type(i) not in ("arc", "image")]
            out.append((type(w).__name__, own))
        return out

    def settle(self, app):
        for _ in range(5):
            app.root.update()

    def test_changing_colours_is_the_same_as_starting_with_them(self):
        """Every tab, both ways between dark and light, against a window opened in those colours."""
        for mode in ("dark", "light"):
            for tab in ("files", "registry", "cleanroom"):
                with self.subTest(mode=mode, tab=tab):
                    seen = []
                    for start in ("light" if mode == "dark" else "dark", mode):
                        app = self.show(dark=start == "dark")
                        app.list.motion = False
                        app.stop_searching()   # or the index has its own say, sooner in one than in the other
                        self.settle(app)
                        app.show_tab(tab)
                        app.list.show_state("start", "Type any part of a name.")
                        app.set_mode(mode)
                        app.root.focus_force()
                        self.settle(app)
                        app.footer.set_status("Ready")   # after the index's own word on how fresh it is
                        seen.append(self.drawn(app))
                        app.close()
                    self.assertEqual(seen[0], seen[1])

    def menu(self, dark=True):
        app = self.show(dark=dark)
        self.click(app.tabs, "colours")
        self.assertIsInstance(app.popup, fw.ColourMenu)
        return app

    def pick(self, app, side, key):
        menu = app.popup
        i = next(i for i, r in enumerate(menu.rows) if (r["side"], r["key"]) == (side, key))
        x1, y1, x2, y2 = menu.box(i, menu.winfo_width())
        x, y = int((x1 + x2) / 2), int((y1 + y2) / 2)
        menu.event_generate("<Motion>", x=x, y=y)
        menu.event_generate("<ButtonPress-1>", x=x, y=y)
        menu.event_generate("<ButtonRelease-1>", x=x, y=y)
        self.settle(app)

    def test_a_click_changes_the_colours_and_keeps_the_menu_open(self):
        app = self.menu(dark=True)
        self.assertEqual(app.th["name"], "Squid ink")
        self.pick(app, "dark", "kelp")
        self.assertEqual(app.th["name"], "Kelp")
        self.assertIsInstance(app.popup, fw.ColourMenu)
        self.assertEqual(str(app.root.cget("background")).upper(), looks.SETS["dark"]["kelp"]["page"])
        self.assertEqual(looks.Choice(app.look.path).dark, "kelp")

    def sets(self, app):
        """The sets the open menu offers, and what it says over them."""
        for r in app.popup.rows[len(looks.MODES):]:
            self.assertIn(r["label"], tw.texts(app.popup))
        self.assertEqual(len(tw.texts(app.popup)), len(app.popup.rows) + 1)   # and nothing else but the heading
        return [r["label"] for r in app.popup.rows[len(looks.MODES):]], tw.texts(app.popup)[0]

    def test_the_menu_offers_only_the_sets_of_the_mode_picked(self):
        light, dark = ([look["name"] for look in looks.SETS[side].values()] for side in ("light", "dark"))
        for windows_dark in (True, False):
            with self.subTest(windows_dark=windows_dark):
                app = self.menu(dark=windows_dark)
                now = (dark, "WINDOWS IS DARK NOW") if windows_dark else (light, "WINDOWS IS LIGHT NOW")
                self.assertEqual(self.sets(app), now)   # System, until another is picked
                self.pick(app, "mode", "light")
                self.assertEqual(self.sets(app), (light, "LIGHT"))
                self.pick(app, "mode", "dark")
                self.assertEqual(self.sets(app), (dark, "DARK"))
                self.pick(app, "mode", "system")
                self.assertEqual(self.sets(app), now)
                app.close()

    def test_each_mode_keeps_its_own_set(self):
        app = self.menu(dark=True)
        self.pick(app, "dark", "abyss")
        self.pick(app, "mode", "light")
        self.pick(app, "light", "sandbar")
        self.assertEqual((app.th["name"], app.look.mode), ("Sandbar", "light"))
        self.pick(app, "mode", "system")
        self.assertEqual((app.th["name"], app.look.mode), ("Abyss", "system"))

    def test_an_open_menu_follows_windows(self):
        app = self.menu(dark=True)
        self.dark = False   # Windows is switched to light, and the window is used again
        app.came_back()
        self.assertEqual(app.th["name"], "Lagoon")
        self.assertEqual(self.sets(app)[1], "WINDOWS IS LIGHT NOW")
        self.pick(app, "light", "harbour")
        self.assertEqual((app.th["name"], app.look.mode), ("Harbour", "system"))

    def test_the_keys_reach_every_choice(self):
        app = self.show(dark=True)
        app.on_key("colours")
        menu = app.popup
        seen = set()
        for _ in menu.rows:
            app.on_key("down")
            seen.add(menu.hover)
        self.assertEqual(seen, set(range(len(menu.rows))))
        menu.hover = next(i for i, r in enumerate(menu.rows) if r["key"] == "abyss")
        app.on_key("open")
        self.assertEqual(app.th["name"], "Abyss")
        app.on_key("escape")
        self.assertIsNone(app.popup)

    def test_what_was_typed_and_found_stays(self):
        app = self.show(dark=True)
        app.query.set("notepad")
        items = [(r"C:\Windows\notepad.exe", False)]
        app.list.set_items(items, ["notepad"])
        app.last = {"total": 1, "seconds": 0.01}
        app.header.set_count(*app.count_text(app.last))
        app.set_mode("light")
        self.assertEqual(app.header.counts[0], "1 match in 0.01 s")
        self.assertEqual((app.query.get(), app.list.state, len(app.list.items)), ("notepad", "results", 1))

    def test_the_menu_fits_the_smallest_window(self):
        app = self.show(dark=True)
        app.root.geometry(f"{int(620 * app.s)}x{int(460 * app.s)}")
        self.settle(app)
        app.open_colours()
        self.settle(app)
        menu = app.popup
        app.root.after(150, lambda: None)
        self.wait(app, lambda: menu.anim_id is None)
        self.assertLessEqual(menu.winfo_y() + menu.height(), app.root.winfo_height())
        self.assertLessEqual(menu.winfo_x() + menu.winfo_width(), app.root.winfo_width())


if __name__ == "__main__":
    unittest.main()
