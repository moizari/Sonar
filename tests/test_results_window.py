"""Tests for how the Files tab lists what it finds: the order, the dates and
sizes, the options above the list, and what the keys and the mouse act on.
Run from the repo root:  python -m unittest discover tests
"""

import os
import sys
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src"))
sys.path.insert(0, HERE)
import filesearch as fs  # noqa: E402
import filesearch_window as fw  # noqa: E402
import test_window as tw  # noqa: E402
import words as wd  # noqa: E402


def answer(names, **more):
    rows = [(f"C:\\x\\{n}", False) for n in names]
    r = {"results": rows, "info": {p: (2048, 1.0) for p, _ in rows}, "rest": [], "total": len(rows), "sorted": True,
         "orphans": 0, "gone": 0, "seconds": 0.01, "method": "index"}
    return {**r, **more}


class ResultsCase(tw.WindowCase):
    """The window with a stand-in for the search, so each test says what it finds."""

    def setUp(self):
        super().setUp()
        self.asked, self.names, self.wait_for = [], lambda q: [f"{q.terms[0]}-{i}.txt" for i in range(60)], 0

        def find(con, drive, q, **kw):
            self.asked.append((q, kw))
            time.sleep(self.wait_for)
            return answer(self.names(q))

        patch = mock.patch.object(fs, "find", find)
        patch.start()
        self.addCleanup(patch.stop)

    def ready(self, folder="C:\\", dark=None):
        app = self.make(folder, dark)
        app.start()
        self.wait(app, lambda: app.ready)
        return app

    def type(self, app, text):
        app.query.set(text)
        self.wait(app, lambda: app.after_id is None and app.shown_seq == app.seq)


class KeyTests(ResultsCase):
    def test_enter_right_after_typing_opens_the_new_result(self):
        app = self.ready()
        self.type(app, "old")
        self.wait_for = 0.1
        with mock.patch.object(fw.subprocess, "Popen") as popen:
            app.query.set("new")
            app.on_key("open")
            popen.assert_not_called()            # what is on screen is still the old search
            self.wait(app, lambda: popen.called)
        popen.assert_called_once_with('explorer /select,"C:\\x\\new-0.txt"')

    def test_typing_on_after_enter_opens_nothing(self):
        app = self.ready()
        self.wait_for = 0.05
        with mock.patch.object(fw.subprocess, "Popen") as popen:
            app.query.set("ne")
            app.on_key("open")
            self.type(app, "new")
        popen.assert_not_called()

    def test_a_result_deleted_since_is_not_opened(self):
        app = self.ready()
        self.type(app, "old")
        with mock.patch.object(fw.subprocess, "Popen") as popen, mock.patch.object(fs, "look", lambda ps: [None]):
            app.on_key("open")
        popen.assert_not_called()
        self.assertIn("no longer there", app.footer.text)

    def test_page_keys_move_by_what_is_on_screen(self):
        app = self.ready()
        self.type(app, "x")
        with mock.patch.object(app.list, "winfo_height", return_value=app.list.row_h * 12):
            app.on_key("pgdn")
            self.assertEqual(app.list.sel, 11)
            app.on_key("bottom")
            self.assertEqual(app.list.sel, 59)
            app.on_key("top")
            self.assertEqual(app.list.sel, 0)

    def test_the_row_under_a_still_mouse_lights_up_after_scrolling(self):
        app = self.ready()
        self.type(app, "x")
        lst = app.list
        with mock.patch.object(lst, "winfo_height", return_value=300), \
                mock.patch.object(lst, "winfo_width", return_value=600):
            lst._motion(mock.Mock(x=50, y=lst.row_h // 2))
            self.assertEqual(lst.hover, 0)
            lst._wheel(mock.Mock(delta=-120))
            self.assertEqual(lst.hover, 2)


class OptionTests(ResultsCase):
    def test_words_are_a_phrase_until_told_otherwise(self):
        app = self.ready()
        self.type(app, "date sheet")
        self.assertEqual(self.asked[-1][0].terms, ["date sheet"])
        app.choose("how", "any")
        self.wait(app, lambda: app.after_id is None and app.shown_seq == app.seq)
        self.assertEqual((self.asked[-1][0].terms, self.asked[-1][0].every), (["date", "sheet"], False))

    def test_kind_and_order_are_asked_for(self):
        app = self.ready()
        self.type(app, "x")
        app.choose("kind", "pictures")
        app.choose("sort", "date")
        self.wait(app, lambda: app.after_id is None and app.shown_seq == app.seq)
        kw = self.asked[-1][1]
        self.assertEqual((kw["kind"], kw["sort"], kw["check"]), ("pictures", "date", True))

    def test_the_options_say_what_is_chosen(self):
        for dark in (True, False):
            app = self.make(dark=dark)
            app.header.paint(780)
            for text in ("As one phrase", "Everything", "Best match first"):
                self.assertIn(text, tw.texts(app.header))
            app.choose("sort", "size")
            app.header.paint(780)
            self.assertIn("Largest first", tw.texts(app.header))
            app.close()

    def test_the_options_never_run_under_each_other(self):
        app = self.make("C:\\Windows\\System32\\drivers")
        for px in (620, 700, 820, 1200):
            w = int(px * app.s)
            app.header.paint(w)
            boxes = [app.header.bbox(t) for t in ("here", "how", "kind", "sort")]
            for i, a in enumerate(boxes):
                self.assertLessEqual(a[2], w, px)
                for b in boxes[i + 1:]:
                    self.assertTrue(a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1], (px, a, b))

    def test_a_guess_is_called_a_guess(self):
        app = self.ready()
        self.names = lambda q: ["notepad.exe"]
        with mock.patch.object(fs, "find", lambda *a, **k: answer(["notepad.exe"], closest=[wd.Near("notepda")])):
            self.type(app, "notepda")
        self.assertIn("closest", app.footer.text)
        self.assertIn("notepda", app.footer.text)

    def test_inside_a_folder_it_offers_the_drive_and_does_not_guess(self):
        app = self.ready("C:\\Windows")
        self.names = lambda q: []
        self.type(app, "notepda")
        self.assertIs(self.asked[-1][1]["guess"], False)
        self.assertEqual(app.list.action_label, "Search all of C:")

    def test_nothing_of_that_kind_offers_everything(self):
        app = self.ready()
        self.names = lambda q: []
        app.choose("kind", "audio")
        self.type(app, "x")
        self.assertEqual(app.list.action_label, "Look at everything")
        app.list.action()
        self.assertIsNone(app.kind)

    def test_a_name_that_is_there_as_another_kind_is_not_called_missing(self):
        app = self.ready()
        app.choose("kind", "video")
        with mock.patch.object(fs, "find", lambda *a, **k: dict(answer([]), elsewhere=True)):
            self.type(app, "readme")
        self.assertEqual(app.list.title, "No video called “readme”.")
        self.assertEqual(app.list.action_label, "Look at everything")


class ListTests(ResultsCase):
    def test_scrolling_down_brings_the_rest(self):
        app = self.ready()
        names = [f"n{i}.txt" for i in range(1000)]
        rows = [(f"C:\\x\\{n}", False) for n in names]

        def find(con, drive, q, limit=None, **kw):
            r = answer([], rest=rows, total=1000)
            fs.take_page(r, limit, False)
            return r

        with mock.patch.object(fs, "find", find):
            self.type(app, "n")
            self.assertEqual(len(app.list.items), fw.PAGE)
            self.assertIn("1,000 matches", app.header.counts[0])
            app.on_key("bottom")
            self.wait(app, lambda: len(app.list.items) == 2 * fw.PAGE)
            for _ in range(10):
                app.on_key("bottom")
                self.wait(app, lambda: not app.more_asked)
        self.assertEqual(app.list.items, rows)

    def test_coming_back_to_the_window_looks_again_and_keeps_the_place(self):
        app = self.ready()
        self.type(app, "x")
        app.list.step(5)
        chosen, n = app.list.selected(), len(self.asked)
        app.came_back()
        self.assertEqual(len(self.asked), n)       # it was only just searched
        app.asked_at -= 60
        app.came_back()
        self.wait(app, lambda: len(self.asked) > n and app.shown_seq == app.seq)
        self.assertEqual(app.list.selected(), chosen)

    def test_rows_show_size_and_date(self):
        for dark in (True, False):
            app = self.make(dark=dark)
            when = time.mktime((2024, 3, 9, 12, 0, 0, 0, 0, -1))
            app.list.set_items([("C:\\a.txt", False), ("C:\\dir", True)], ["a"],
                               info={"C:\\a.txt": (5 * 1024 * 1024, when), "C:\\dir": (None, when)})
            app.list.paint(780, 400)
            self.assertIn("5.0 MB", tw.texts(app.list))
            self.assertEqual(tw.texts(app.list).count("9 Mar 2024"), 2)
            app.close()

    def test_what_matched_is_always_in_sight(self):
        app = self.make()
        name = "a very long recording name that goes on and on for quite a while before it ends in holiday.mp4"
        app.list.set_items([(f"C:\\{name}", False)], ["holiday"])
        app.list.paint(int(480 * app.s), 200)
        self.assertIn("holiday", tw.texts(app.list))
        app.list.set_items([(f"C:\\{name}", False)], ["very"])
        app.list.paint(int(480 * app.s), 200)
        self.assertIn("a ", tw.texts(app.list))      # the start is kept when the match is there


if __name__ == "__main__":
    unittest.main()
