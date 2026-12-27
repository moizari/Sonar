"""Tests for the one Sonar window: its tabs, and the Files tab's drives.
Run from the repo root:  python -m unittest discover tests

The window is hidden, the index is the small made-up drive of
test_filesearch, and the drive list is made up too.
"""

import inspect
import os
import sys
import time
import tkinter as tk
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src"))
sys.path.insert(0, HERE)
import filesearch as fs  # noqa: E402
import filesearch_window as fw  # noqa: E402
import test_filesearch as tf  # noqa: E402

DRIVES = [
    {"drive": "C:", "label": "Windows", "fs": "NTFS", "problem": None, "indexed": True},
    {"drive": "D:", "label": "Data", "fs": "NTFS", "problem": None, "indexed": False},
    {"drive": "E:", "label": "Backup", "fs": "exFAT", "problem": "E: uses exFAT, and filesearch needs NTFS",
     "indexed": False},
    {"drive": "F:", "label": "", "fs": "", "problem": "F: is locked with BitLocker. Unlock it to search it.",
     "indexed": False},
]


class WindowCase(tf.IndexCase):
    """A hidden window on the made-up index, with made-up drives."""

    def setUp(self):
        super().setUp()
        self.dark, real = None, fw.windows_dark_mode   # what Windows is set to: its real setting when None
        patch = mock.patch.object(fw, "windows_dark_mode", lambda: real() if self.dark is None else self.dark)
        patch.start()
        self.addCleanup(patch.stop)
        for name, value in (("db_path", lambda drive: self.db),
                            ("update", lambda con, drive: {"gap": None, "updated": 0, "removed": 0, "seconds": 0}),
                            ("look", lambda paths: [(1, 1.0)] * len(paths)),
                            ("local_drives", lambda: [dict(d) for d in DRIVES])):
            patch = mock.patch.object(fs, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def make(self, folder="C:\\", dark=None):
        root = tk.Tk()
        root.withdraw()
        self.dark = dark
        app = fw.App(root, folder, folder[:2])
        self.addCleanup(lambda: app.closed or app.close())
        return app

    def wait(self, app, until, seconds=10):
        deadline = time.time() + seconds
        while not until() and time.time() < deadline:
            app.root.update()
            time.sleep(0.01)
        self.assertTrue(until(), "timed out")


def texts(canvas):
    return [canvas.itemcget(i, "text") for i in canvas.find_all() if canvas.type(i) == "text"]


def picture(canvas):
    """All that is drawn, in order: what each item is, where, and its options."""
    return [(canvas.type(i), [round(x, 1) for x in canvas.coords(i)],
             {k: canvas.itemcget(i, k) for k in ("fill", "outline", "width", "start", "extent", "text", "image")
              if k in canvas.itemconfigure(i)}) for i in canvas.find_all()]


class MemoryTests(WindowCase):
    """The window can stay open for days. Tk keeps a little memory for every
    canvas item ever made, and Windows a handle for every icon."""

    def fresh(self, canvas, *size):
        """What the canvas looks like drawn from nothing."""
        for item, _key, _options in canvas._drawn:
            tk.Canvas.delete(canvas, item)
        canvas._drawn = ()
        canvas.paint(*size)
        return picture(canvas)

    def test_every_drawn_part_can_redraw_without_making_new_items(self):
        for dark in (True, False):
            app = self.make(dark=dark)
            app.show_tab("registry")
            app.show_tab("cleanroom")
            app.banner.start_build(True)
            parts, todo = [], [app.root]
            while todo:
                w = todo.pop()
                todo += w.winfo_children()
                if isinstance(w, tk.Canvas) and hasattr(w, "paint"):
                    parts.append(w)
            self.assertGreater(len(parts), 12)
            for w in parts:
                size = (820, 500)[:len(inspect.signature(w.paint).parameters)]
                with self.subTest(dark=dark, part=type(w).__name__), \
                        mock.patch.object(fw.time, "monotonic", return_value=100.0):
                    try:
                        w.paint(*size)
                    except (AttributeError, TypeError, KeyError):
                        continue   # a part with nothing to show yet
                    items, first = set(w.find_all()), picture(w)
                    w.paint(*size)
                    self.assertEqual(set(w.find_all()), items)
                    self.assertEqual(picture(w), first)
            app.close()

    def test_a_moving_picture_is_the_one_a_new_drawing_gives(self):
        for dark in (True, False):
            app = self.make(dark=dark)
            lst = app.list
            for state in ("loading", "nothing", "building"):
                with self.subTest(dark=dark, state=state), mock.patch.object(fw.time, "monotonic") as clock:
                    clock.return_value = lst.t0 = 100.0
                    lst.show_state(state, "Title", "Some more words")
                    lst.paint(800, 500)
                    items = lst.find_all()
                    for i in range(1, 30):
                        clock.return_value = 100 + i * 0.13
                        lst.paint(800, 500)
                        if state != "building":   # the radar's lights come and go
                            self.assertEqual(lst.find_all(), items)
                        self.assertEqual(picture(lst), self.fresh(lst, 800, 500))
                        items = lst.find_all()
            app.close()

    def test_rows_look_the_same_however_they_were_reached(self):
        for dark in (True, False):
            app = self.make(dark=dark)
            lst = app.list
            lst.icons = None
            rows = [(rf"C:\some folder {i % 7}\read me {i} {'old readme ' * (i % 3)}.txt", i % 4 == 0) for i in range(60)]
            lst.set_items(rows, ["read"], {p: (i * 1000, 1.7e9) for i, (p, _d) in enumerate(rows)})
            for sel, hover, top in ((0, -1, 0), (0, 3, 0), (3, 3, 0), (5, 2, 90), (5, -1, 700), (59, 58, 2400), (0, 1, 0)):
                with self.subTest(dark=dark, sel=sel, hover=hover, top=top):
                    lst.sel, lst.hover, lst.top = sel, hover, top
                    lst.paint(800, 500)
                    self.assertEqual(picture(lst), self.fresh(lst, 800, 500))
            app.close()

    def test_moving_the_mouse_over_the_rows_makes_no_items(self):
        app = self.make()
        lst = app.list
        lst.icons = None
        lst.set_items([(rf"C:\folder\readme {i}.txt", False) for i in range(60)], ["read"])
        lst.hover = 1
        lst.paint(800, 500)
        items = set(lst.find_all())
        for lst.hover in range(2, 9):
            lst.paint(800, 500)
            self.assertEqual(set(lst.find_all()), items)

    def test_a_drawing_that_fails_halfway_leaves_nothing_behind(self):
        app = self.make()
        lst = app.list
        lst.icons = None
        lst.set_items([(rf"C:\folder\readme {i}.txt", False) for i in range(60)], ["read"])
        lst.paint(800, 500)
        for part in ("coords", "itemconfigure"):
            real, calls = getattr(lst, part), []

            def fails(*a, **kw):
                calls.append(a)
                if len(calls) == 3:
                    raise tk.TclError("stopped")
                return real(*a, **kw)
            lst.sel += 1   # so something needs changing
            with mock.patch.object(lst, part, fails), self.assertRaises(tk.TclError):
                lst.paint(800, 500)
            lst.paint(800, 500)
            self.assertEqual(picture(lst), self.fresh(lst, 800, 500))

    def test_only_the_icons_used_last_are_kept(self):
        app = self.make()
        icons, png = fw.Icons(16, app.post), fw.shellicon.png(1, 1, b"\1\2\3\xff")
        folders = [rf"C:\folder {i}" for i in range(icons.KEEP + 50)]
        for f in folders:
            self.assertIsNone(icons.get(f, True))
            icons._store(f, png)
            self.assertIsNotNone(icons.get(folders[0], True))   # on screen all along
        self.assertEqual(len(icons.images), icons.KEEP)
        self.assertIsNotNone(icons.get(folders[-1], True))
        while not icons.jobs.empty():
            icons.jobs.get()
        self.assertIsNone(icons.get(folders[1], True))          # let go of, so it is asked for again
        self.assertEqual(icons.jobs.get_nowait(), (folders[1], folders[1]))


class TabTests(WindowCase):

    def test_tabs_along_the_top_switch_what_is_shown(self):
        app = self.make()
        self.assertEqual([name for name, _ in fw.TABS], ["files", "registry", "cleanroom"])
        self.assertEqual(app.tab, "files")
        self.assertEqual(app.files.winfo_manager(), "pack")
        app.show_tab("registry")
        self.assertEqual(app.tab, "registry")
        self.assertEqual(app.files.winfo_manager(), "")
        self.assertEqual(app.pages["registry"].winfo_manager(), "pack")
        app.show_tab("cleanroom")
        self.assertEqual(app.pages["registry"].winfo_manager(), "")
        self.assertEqual(app.pages["cleanroom"].winfo_manager(), "pack")
        app.show_tab("files")
        self.assertEqual(app.files.winfo_manager(), "pack")

    def test_ctrl_and_a_number_picks_a_tab(self):
        app = self.make()
        for n, name in ((2, "registry"), (3, "cleanroom"), (1, "files")):
            self.assertTrue(app.root.bind(f"<Control-Key-{n}>"))
            app.on_key(f"tab{n}")
            self.assertEqual(app.tab, name)

    def test_the_tab_bar_draws_in_both_themes(self):
        for dark in (True, False):
            with self.subTest(dark=dark):
                app = self.make(dark=dark)
                app.tabs.paint(820)
                self.assertEqual([t for t in texts(app.tabs) if t], ["Files", "Registry", "Clean room", "Squid ink" if dark else "Lagoon"])
                for name, _ in fw.TABS:
                    self.assertTrue(app.tabs.find_withtag("tab-" + name))
                app.close()

    def test_keys_go_to_the_tab_that_is_shown(self):
        app = self.make()
        app.show_tab("registry")
        with mock.patch.object(app, "open_selected") as files_open:
            app.on_key("open")
        files_open.assert_not_called()


class ClickCase(WindowCase):
    """A window on the screen, pressed with real mouse events: calling a
    handler straight away would miss a click that reaches the wrong button."""

    def show(self, folder="C:\\", dark=None):
        app = self.make(folder, dark)
        app.list.motion = False
        app.root.geometry("900x560+0+0")
        app.root.deiconify()
        app.begin()
        self.wait(app, lambda: app.ready and app.header.winfo_width() > 600)
        return app

    def click(self, canvas, tag, button=1):
        x1, y1, x2, y2 = canvas.bbox(tag)
        self.click_at(canvas, (x1 + x2) // 2, (y1 + y2) // 2, button)

    def click_at(self, canvas, x, y, button=1):
        canvas.event_generate("<Motion>", x=x, y=y)
        canvas.event_generate(f"<ButtonPress-{button}>", x=x, y=y)
        canvas.update_idletasks()
        canvas.event_generate(f"<ButtonRelease-{button}>", x=x, y=y)
        canvas.update()

    def pick(self, app, label):
        m = app.popup
        i = next(i for i, r in enumerate(m.rows) if r.get("label", r.get("drive")) == label)
        self.click_at(m, 40, int(m.pad + (i - m.first + 0.5) * m.row_h))


class MenuTests(ClickCase):
    def labels(self, app):
        return [r.get("label", r.get("drive")) for r in app.popup.rows] if app.popup else None

    ORDER = [label for _, label in fw.CHOICES["sort"]]

    def test_each_button_opens_its_own_menu_and_only_that(self):
        app = self.show()
        self.click(app.header, "sort")
        self.assertEqual(self.labels(app), self.ORDER)
        self.click(app.header, "kind")          # one click goes from one menu to the next
        self.assertEqual(self.labels(app), [label for _, label in fw.CHOICES["kind"]])
        self.click(app.header, "whole")
        self.assertEqual(self.labels(app), ["C:", "D:", "E:", "F:"])
        self.click(app.header, "how")
        self.assertEqual(self.labels(app), [label for _, label in fw.CHOICES["how"]])
        menus = [w for w in app.root.winfo_children() if isinstance(w, fw.Popup)]
        self.assertEqual(len(menus), 1)

    def test_the_arrow_of_all_of_c_opens_the_drives_and_closes_them(self):
        app = self.show()
        self.click(app.header, "drives")
        self.assertEqual(self.labels(app), ["C:", "D:", "E:", "F:"])
        self.click(app.header, "drives")
        self.assertIsNone(app.popup)

    def test_a_button_pressed_again_closes_its_menu(self):
        app = self.show()
        self.click(app.header, "sort")
        self.click(app.header, "sort")
        self.assertIsNone(app.popup)

    def test_the_options_leave_the_folder_chosen(self):
        app = self.show("C:\\Windows")
        self.assertTrue(app.only_here.on)
        self.click(app.header, "sort")
        self.pick(app, "By name")
        self.assertTrue(app.only_here.on)
        self.assertEqual(app.sort, "name")
        self.click(app.header, "whole")          # from the folder, the first press widens the search...
        self.assertFalse(app.only_here.on)
        self.assertIsNone(app.popup)
        self.click(app.header, "whole")          # ...and the next one offers the other drives
        self.assertEqual(self.labels(app), ["C:", "D:", "E:", "F:"])

    def test_the_search_box_opens_nothing_and_a_click_elsewhere_closes(self):
        app = self.show()
        self.click_at(app.header, 30, 30)
        self.assertIsNone(app.popup)
        self.click(app.header, "sort")
        self.click_at(app.footer, 5, 5)
        self.assertIsNone(app.popup)

    def test_picking_ticks_the_choice_and_closes(self):
        app = self.show()
        self.click(app.header, "sort")
        self.assertEqual([r["label"] for r in app.popup.rows if r["on"]], ["Best match first"])
        self.pick(app, "Newest first")
        self.assertIsNone(app.popup)
        self.assertEqual(app.sort, "date")
        self.assertIn("Newest first", texts(app.header))
        self.click(app.header, "sort")
        self.assertEqual([r["label"] for r in app.popup.rows if r["on"]], ["Newest first"])

    def test_the_keys_work_a_menu(self):
        app = self.show()
        self.click(app.header, "sort")
        app.on_key("down")
        app.on_key("open")
        self.assertEqual((app.sort, app.popup), ("name", None))
        app.query.set("readme")
        self.click(app.header, "sort")
        app.on_key("escape")
        self.assertIsNone(app.popup)
        self.assertEqual(app.query.get(), "readme")     # Esc closed the menu, and nothing more

    def test_typing_another_tab_or_another_program_closes_a_menu(self):
        app = self.show()
        for away in (lambda: app.query.set("rea"), lambda: app.show_tab("registry"), app.left):
            app.show_tab("files")
            app.root.update()
            self.click(app.header, "sort")
            self.assertIsNotNone(app.popup)
            with mock.patch.object(app.root, "focus_displayof", return_value=None):
                away()
                app.root.update()
            self.assertIsNone(app.popup)

    def test_a_menu_stays_inside_the_window(self):
        app = self.show()
        rows = [fw.menu_row(f"snapshot {i}", lambda: None) for i in range(60)]
        app.context(rows, mock.Mock(x_root=app.root.winfo_rootx() + 890, y_root=app.root.winfo_rooty() + 550))
        app.root.update()
        m = app.popup
        self.assertGreaterEqual(m.winfo_x(), 0)
        self.assertGreaterEqual(m.winfo_y(), 0)
        self.assertLessEqual(m.winfo_x() + m.winfo_width(), app.root.winfo_width())
        self.assertLessEqual(m.winfo_y() + m.winfo_height(), app.root.winfo_height())
        for _ in range(59):                       # what does not fit is reached by scrolling
            app.on_key("down")
        self.assertEqual(m.hover, m.first + m.shown_rows() - 1)
        self.assertIn(m.rows[m.hover]["label"], texts(m))

    def test_a_row_that_cannot_be_picked_is_passed_over(self):
        app, picked = self.show(), []
        rows = [fw.menu_row("Off", lambda: picked.append("off"), off=True), fw.menu_row("On", lambda: picked.append("on"))]
        app.context(rows, mock.Mock(x_root=app.root.winfo_rootx() + 50, y_root=app.root.winfo_rooty() + 50))
        app.root.update()
        self.pick(app, "Off")
        self.assertIsNotNone(app.popup)
        app.on_key("down")
        app.on_key("open")
        self.assertEqual(picked, ["on"])

    def test_the_button_under_the_pointer_and_the_open_one_look_it(self):
        app = self.show(dark=True)
        plain = app.header.itemcget(app.header.find_withtag("sort")[0], "fill")
        x1, y1, x2, y2 = app.header.bbox("sort")
        app.header.event_generate("<Motion>", x=(x1 + x2) // 2, y=(y1 + y2) // 2)
        self.assertNotEqual(app.header.itemcget(app.header.find_withtag("sort")[0], "fill"), plain)
        self.assertEqual(app.header.cget("cursor"), "hand2")
        app.header.event_generate("<Leave>")
        self.assertEqual(app.header.itemcget(app.header.find_withtag("sort")[0], "fill"), plain)

    def test_menus_draw_in_both_themes(self):
        for dark in (True, False):
            with self.subTest(dark=dark):
                app = self.make(dark=dark)
                app.context([fw.menu_row("Copy path", lambda: None, keys="Ctrl+Shift+C"),
                             fw.menu_row("D:", lambda: None, on=True, sub="Data"),
                             fw.menu_row("E:", lambda: None, off=True)], mock.Mock(x_root=9, y_root=9))
                app.popup.paint(300)
                self.assertTrue({"Copy path", "Shift", "D:", "Data", "E:"} <= set(texts(app.popup)))
                app.close()

    def test_no_menu_is_a_plain_windows_one(self):
        for name in ("filesearch_window.py", "regsearch_window.py", "cleanroom_window.py"):
            with open(os.path.join(os.path.dirname(fw.__file__), name), encoding="utf-8") as f:
                self.assertNotIn("tk.Menu(", f.read(), name)

    def test_the_registry_tab_uses_the_same_menus(self):
        app = self.show()
        app.show_tab("registry")
        app.root.update()
        page = app.pages["registry"]
        self.click(page.header, "how")
        self.assertEqual(self.labels(app), [label for _, label in fw.CHOICES["how"]])
        self.pick(app, "Every word")
        self.assertEqual(page.how, "all")
        self.click(page.header, "roots")
        self.assertTrue(app.popup.rows[0]["on"])
        self.assertTrue({r["label"] for r in app.popup.rows} <= set(texts(app.popup)))   # none cut short
        page.snaps.set_items([])
        app.close_popup()

    def test_the_clean_room_drives_use_the_same_menu(self):
        app = self.show()
        app.show_tab("cleanroom")
        app.root.update()
        page = app.pages["cleanroom"]
        self.click(page.bar, "drive")
        self.assertEqual([(r["label"], r["on"], r["off"]) for r in app.popup.rows],
                         [("C:", True, True), ("D:", False, False), ("E:", False, True), ("F:", False, True)])
        self.pick(app, "D:")
        self.assertEqual(page.drives, ["C:", "D:"])


class DriveTests(WindowCase):

    def test_the_scope_offers_the_drives_from_a_folder_and_from_a_drive(self):
        for folder, here in (("C:\\Windows", True), ("C:\\", False)):
            with self.subTest(folder=folder):
                app = self.make(folder)
                app.header.paint(720)
                self.assertTrue(app.header.find_withtag("drives"))   # the menu opens from "All of C:"
                self.assertEqual(bool(app.header.find_withtag("here")), here)
                self.assertIn("All of C:", texts(app.header))
                app.close()

    def test_the_drive_menu_lists_every_local_drive(self):
        app = self.make("C:\\Windows")
        app.open_drives()
        rows = app.popup.rows
        self.assertEqual([r["drive"] for r in rows], ["C:", "D:", "E:", "F:"])
        self.assertEqual([r["end"] for r in rows], ["Searching", "Build index", "", ""])
        self.assertEqual([r["off"] for r in rows], [False, False, True, True])
        self.assertEqual(rows[0]["name"], "Windows")
        self.assertEqual(rows[3]["name"], "Local disk")
        self.assertEqual(rows[1]["sub"], "NTFS · no index yet")
        self.assertEqual(rows[2]["sub"], "exFAT · Sonar searches NTFS drives only")
        self.assertEqual(rows[3]["sub"], "Locked with BitLocker")
        self.assertTrue(rows[0]["sub"].startswith("NTFS · "))
        for dark in (True, False):
            app.set_mode("dark" if dark else "light")
            app.popup.paint(400)
            self.assertIn("Build index", texts(app.popup))
        app.close_popup()
        self.assertIsNone(app.popup)

    def test_a_drive_without_an_index_offers_to_build_one(self):
        app = self.make("C:\\Windows")
        with mock.patch.object(fw, "_build_then_start") as build:
            app.switch_drive("D:")
            self.assertEqual(app.drive, "D:")
            self.assertFalse(app.only_here.on)
            self.assertEqual(app.list.state, "noindex")
            self.assertEqual(app.list.title, "No index of D: yet")
            self.assertIn("about 30 s", app.list.body)
            self.assertEqual(app.list.action_label, "Build the index of D:")
            app.list.action()
            build.assert_called_once_with(app, "D:")
        self.assertEqual(app.footer.text, "D: has no index yet")
        app.header.paint(720)
        self.assertFalse(app.header.find_withtag("here"))   # the folder is on C:, not D:
        self.assertIn("All of D:", texts(app.header))

    def test_a_drive_sonar_cannot_search_says_so(self):
        app = self.make()
        app.switch_drive("E:")
        self.assertEqual(app.list.state, "blocked")
        self.assertEqual(app.list.title, "Sonar can't search E:")
        self.assertEqual(app.list.body, "E: is exFAT. Sonar reads the NTFS file table, so it searches NTFS drives "
                                        "only.")
        self.assertIsNone(app.list.action_label)
        self.assertEqual(app.footer.text, "E: is not NTFS")
        app.switch_drive("F:")
        self.assertEqual(app.list.body, "F: is locked with BitLocker. Unlock it to search it.")
        self.assertEqual(app.footer.text, "F: is locked")
        for dark in (True, False):
            app.set_mode("dark" if dark else "light")
            app.list.paint(680, 420)
            self.assertIn("Sonar can't search F:", texts(app.list))

    def test_switching_back_searches_that_drive_again(self):
        app = self.make("C:\\Windows")
        app.start()
        self.wait(app, lambda: app.ready)
        with mock.patch.object(fw, "_build_then_start"):
            app.switch_drive("D:")
        self.assertFalse(app.ready)
        self.assertIsNone(app.searcher)
        app.switch_drive("C:")
        self.wait(app, lambda: app.ready)
        app.query.set("readme")
        self.wait(app, lambda: app.shown_seq == app.seq and app.list.items)
        self.assertEqual(app.list.items, [(r"C:\Users\alex\Tools\readme.TXT", False)])
        app.header.paint(720)
        self.assertTrue(app.header.find_withtag("here"))    # back on the folder's drive: "Only" is there again
        self.assertFalse(app.only_here.on)

    def test_a_stale_searcher_cannot_touch_the_new_drive(self):
        app = self.make()
        app.start()
        old = app.searcher
        with mock.patch.object(fw, "_build_then_start"):
            app.switch_drive("D:")
        app.root.update()
        old.join(5)
        for _ in range(20):   # whatever the old searcher posted is run now, and must change nothing
            app.root.update()
            time.sleep(0.01)
        self.assertEqual(app.list.state, "noindex")
        self.assertFalse(app.ready)

    def test_the_window_opens_on_a_drive_with_no_index(self):
        app = self.make("D:\\")
        app.begin()
        self.assertEqual(app.list.state, "noindex")

    def test_with_no_folder_the_window_opens_the_system_drive(self):
        with mock.patch.object(fs, "system_drive", return_value="E:"):
            self.assertEqual(fw.default_folder(), "E:\\")


if __name__ == "__main__":
    unittest.main()
