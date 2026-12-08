"""Tests for the window's console: the screen that reads what a program
writes, and the pseudo console a recorded command runs in.
Run from the repo root:  python -m unittest discover tests
"""

import os
import sys
import time
import unittest

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
sys.path.insert(0, SRC)
import console  # noqa: E402

ESC = "\x1b"


class ScreenTests(unittest.TestCase):

    def test_plain_lines_and_carriage_returns(self):
        s = console.Screen(20, 5)
        s.feed("hello\r\nworld\r\n")
        self.assertEqual(s.lines(), ["hello", "world"])
        s.feed("50%\r100%")
        self.assertEqual(s.lines()[-1], "100%")

    def test_lines_that_scroll_off_the_top_are_kept(self):
        s = console.Screen(10, 3)
        s.feed("\r\n".join(f"line {i}" for i in range(8)))
        self.assertEqual(s.lines(), [f"line {i}" for i in range(8)])
        self.assertEqual(s.cursor(), (7, 6))

    def test_long_lines_wrap(self):
        s = console.Screen(4, 3)
        s.feed("abcdefg")
        self.assertEqual(s.lines(), ["abcd", "efg"])
        s = console.Screen(4, 3)
        s.feed("abcd\r\nx")  # a line exactly as wide as the screen makes no blank line
        self.assertEqual(s.lines(), ["abcd", "x"])

    def test_cursor_moves_and_erases(self):
        s = console.Screen(20, 5)
        s.feed(f"{ESC}[2J{ESC}[H{ESC}[?25lone{ESC}[2;3Htwo{ESC}[1;1Hx{ESC}[K")
        self.assertEqual(s.lines(), ["x", "  two"])
        s.feed(f"{ESC}[2;1H{ESC}[2Pz{ESC}[C!")
        self.assertEqual(s.lines()[1], "zw!")
        s.feed(f"{ESC}[2J{ESC}[H")
        self.assertEqual(s.lines(), [])

    def test_backspace_and_tab(self):
        s = console.Screen(20, 5)
        s.feed("ab\bc\tx")
        self.assertEqual(s.lines(), ["ac      x"])

    def test_colours_and_bold_become_runs(self):
        s = console.Screen(30, 3)
        s.feed(f"ok {ESC}[31mERROR{ESC}[0m: {ESC}[1;92mfine{ESC}[m")
        self.assertEqual(s.runs(0), [("ok ", None), ("ERROR", (1, False, None, False)), (": ", None),
                                     ("fine", (10, True, None, False))])
        s.feed(f"\r\n{ESC}[38;5;3mx{ESC}[38;2;1;2;3my{ESC}[39mz")
        self.assertEqual(s.runs(1), [("x", (3, False, None, False)), ("yz", None)])

    def test_inverse_and_backgrounds_are_kept(self):
        # Installers mark the chosen line of a menu with inverse video or a
        # background colour: without them nobody can see which one is picked.
        s = console.Screen(40, 3)
        s.feed(f"a{ESC}[7mpick{ESC}[27mb{ESC}[41mred{ESC}[49mc{ESC}[104mhi{ESC}[0md")
        self.assertEqual(s.runs(0), [("a", None), ("pick", (None, False, None, True)), ("b", None),
                                     ("red", (None, False, 1, False)), ("c", None),
                                     ("hi", (None, False, 12, False)), ("d", None)])
        s.feed(f"\r\n{ESC}[48;5;2mx{ESC}[48;5;200my{ESC}[48;2;1;2;3mz{ESC}[32;7mw{ESC}[m")
        self.assertEqual(s.runs(1), [("x", (None, False, 2, False)), ("yz", None), ("w", (2, False, None, True))])

    def test_titles_and_unknown_sequences_are_dropped(self):
        s = console.Screen(30, 3)
        s.feed(f"{ESC}]0;C:\\x.exe\x07a{ESC}[?1004hb{ESC}(Bc{ESC}[>4;1md")
        self.assertEqual(s.lines(), ["abcd"])
        self.assertEqual(s.title, "C:\\x.exe")

    def test_sequences_split_across_reads(self):
        s = console.Screen(30, 3)
        for part in ("a", ESC, "[3", "1m", "b", ESC, "]0;t", "\x07", "c"):
            s.feed(part)
        self.assertEqual(s.lines(), ["abc"])
        self.assertEqual(s.runs(0)[1], ("bc", (1, False, None, False)))

    def test_cursor_position_report_is_answered(self):
        s = console.Screen(30, 3)
        s.feed(f"ab{ESC}[6n")
        self.assertEqual(s.take_replies(), f"{ESC}[1;3R")
        self.assertEqual(s.take_replies(), "")

    def test_scrollback_has_a_limit(self):
        s = console.Screen(10, 2, keep=5)
        s.feed("\r\n".join(str(i) for i in range(20)))
        self.assertEqual(s.lines(), [str(i) for i in range(13, 20)])

    def test_keys_become_what_a_console_reads(self):
        self.assertEqual(console.key_bytes("Return", ""), b"\r")
        self.assertEqual(console.key_bytes("BackSpace", "\x08"), b"\x7f")
        self.assertEqual(console.key_bytes("Up", ""), b"\x1b[A")
        self.assertEqual(console.key_bytes("c", "\x03"), b"\x03")
        self.assertEqual(console.key_bytes("y", "y"), b"y")
        self.assertEqual(console.key_bytes("eacute", "\u00e9"), "\u00e9".encode())
        self.assertIsNone(console.key_bytes("Shift_L", ""))


CHILD = ("import sys\n"
         "print('ready', flush=True)\n"
         "name = input('name? ')\n"
         "print('hello ' + name, flush=True)\n"
         "sys.exit(3)\n")


class PseudoConsoleTests(unittest.TestCase):
    """A real program in a real pseudo console: it prints, asks, reads what is
    typed and ends with its own exit code."""

    def test_a_program_that_asks_a_question(self):
        screen = console.Screen(80, 10)
        seen = []
        p = console.PtyProcess([sys.executable, "-c", CHILD], os.getcwd(), 80, 10, on_output=seen.append)
        try:
            p.resume()
            deadline = time.time() + 20
            while "name? " not in "".join(seen) and time.time() < deadline:
                time.sleep(0.05)
            p.write(b"sonar\r")
            self.assertEqual(p.wait(20), 3)
            p.close()
        finally:
            p.kill()
        screen.feed("".join(seen))
        text = "\n".join(screen.lines())
        self.assertIn("ready", text)
        self.assertIn("name? sonar", text)
        self.assertIn("hello sonar", text)
        self.assertEqual(p.poll(), 3)


if __name__ == "__main__":
    unittest.main()
