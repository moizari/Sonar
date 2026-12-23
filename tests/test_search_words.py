"""Tests for what is typed in the search box: phrases, quotes, words to leave
out, and how well a name matches.
Run from the repo root:  python -m unittest discover tests
"""

import os
import pickle
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src"))
import words as wd  # noqa: E402


def spans(name, *terms):
    return [name[a:b] for a, b in wd.match_spans(name, terms)]


class ReadingTests(unittest.TestCase):
    def test_words_with_a_space_are_one_phrase(self):
        q = wd.read_query("date sheet")
        self.assertEqual((q.terms, q.every), (["date sheet"], True))

    def test_the_other_two_ways_to_read_several_words(self):
        q = wd.read_query("date sheet", "all")
        self.assertEqual((q.terms, q.every), (["date", "sheet"], True))
        q = wd.read_query("date sheet", "any")
        self.assertEqual((q.terms, q.every), (["date", "sheet"], False))

    def test_quotes_are_taken_letter_for_letter(self):
        q = wd.read_query('"date sheet" dms')
        self.assertEqual(q.terms, ["date sheet", "dms"])
        self.assertTrue(q.terms[0].exact)
        self.assertFalse(getattr(q.terms[1], "exact", False))
        self.assertEqual(wd.read_query('"date sh').terms, ["date sh"])     # still being typed

    def test_a_dash_leaves_a_word_out(self):
        q = wd.read_query('chrome -cache -"old stuff"')
        self.assertEqual((q.terms, q.without), (["chrome"], ["cache", "old stuff"]))
        self.assertEqual(wd.read_query("artist - song").terms, ["artist - song"])   # a dash on its own is a dash
        self.assertEqual(wd.read_query("x86-64").terms, ["x86-64"])
        self.assertEqual(wd.read_query("-cache").terms, ["-cache"])                 # nothing to leave it out of

    def test_ext_keeps_one_kind_of_file(self):
        q = wd.read_query("report ext:pdf,.DOCX")
        self.assertEqual((q.terms, q.exts), (["report"], ["pdf", "docx"]))
        q = wd.read_query("ext:gguf,bin")                                  # on its own it is a search
        self.assertEqual((q.terms, q.every), (["*.gguf", "*.bin"], False))
        self.assertEqual(wd.read_query("ext:").terms, [])                  # still being typed
        self.assertEqual(wd.read_query("ext:pdf", exts=False).terms, ["ext:pdf"])

    def test_nothing_typed(self):
        for text in ("", "   ", '""'):
            self.assertEqual(wd.read_query(text).terms, [])


class MatchingTests(unittest.TestCase):
    def test_part_of_a_word_matches(self):
        self.assertTrue(wd.has("Notepad.exe", "note"))
        self.assertFalse(wd.has("Notepad.exe", "notes"))

    def test_the_space_in_a_phrase_matches_what_names_use_instead(self):
        for name in ("Date Sheet.xlsx", "date_sheet.pdf", "date-sheet", "DateSheet.txt", "date.sheet", "my date  sheet"):
            self.assertTrue(wd.has(name, "date sheet"), name)
        for name in ("update.txt", "sheet date", "date of sheet"):
            self.assertFalse(wd.has(name, "date sheet"), name)

    def test_quotes_want_the_space(self):
        self.assertTrue(wd.has("Date Sheet.xlsx", wd.Exact("date sheet")))
        self.assertFalse(wd.has("date_sheet.xlsx", wd.Exact("date sheet")))
        self.assertFalse(wd.has("notes.txt", wd.Exact("note*")))   # a star in quotes is a plain character

    def test_a_quoted_phrase_survives_the_trip_to_a_worker_process(self):
        t = pickle.loads(pickle.dumps(wd.Exact("a b")))
        self.assertTrue(t.exact)
        self.assertEqual(t, "a b")

    def test_what_matched_is_marked(self):
        self.assertEqual(spans("DMS Date_Sheet.xlsx", "date sheet"), ["Date_Sheet"])
        self.assertEqual(spans("Date_Sheet", wd.Exact("date sheet")), [])
        self.assertEqual(spans("notepad.exe", r"System32\note"), ["note"])


class NearTests(unittest.TestCase):
    def test_one_letter_wrong_is_near(self):
        near = wd.near_pattern("notepad")
        for name in ("notepad.exe", "notpad.exe", "notepda", "nottepad", "nutepad.txt"):
            self.assertTrue(near.search(name), name)
        for name in ("note.txt", "nodepat"):
            self.assertFalse(near.search(name), name)


class RankTests(unittest.TestCase):
    def order(self, names, *terms):
        return sorted(names, key=lambda n: wd.name_rank(n, [wd.compiled(t) for t in terms])[0])

    def test_best_matches_come_first(self):
        want = ["note.txt", "note to self.txt", "notepad.exe", "my note.txt", "GoodNotes.exe", "keynote.txt"]
        self.assertEqual(self.order(reversed(want), "note"), want)

    def test_names_with_more_of_the_words_come_first(self):
        self.assertEqual(self.order(["date.txt", "sheet.txt", "old date of the sheet.txt"], "date", "sheet")[0],
                         "old date of the sheet.txt")

    def test_a_later_better_match_in_the_name_counts(self):
        self.assertEqual(wd.name_rank("keynote note.txt", [wd.compiled("note")])[1],
                         wd.name_rank("my note.txt", [wd.compiled("note")])[1])


class AccidentTests(unittest.TestCase):
    def order(self, term, names):
        c = [wd.compiled(term)]
        return sorted(names, key=lambda n: wd.name_rank(n, c)[0])

    def test_letters_from_two_words_that_happen_to_meet_come_last(self):
        # CapturePicker is Capture and Picker: nobody means it by epic.
        names = ["CapturePicker.exe", "depict.txt", "My Epic Trip.jpg", "Epic Games Launcher.lnk", "epic.pdf"]
        self.assertEqual(self.order("epic", names), names[::-1])

    def test_of_two_alike_the_shorter_name_is_first(self):
        long = "epic_" + "0123456789abcdef" * 6 + ".jpg"
        self.assertEqual(self.order("epic", [long, "epic trip.jpg"]), ["epic trip.jpg", long])


if __name__ == "__main__":
    unittest.main()
