"""What is typed in a search box, and how well a name matches it.

read_query() turns the text into terms. A term is a str: part of a name, in
any case. Text with spaces in it is one phrase, and a space in a phrase also
matches the _ - . or nothing that names use in its place, so "date sheet"
finds Date_Sheet.xlsx and DateSheet.pdf. Exact terms (typed in quotes) are
taken letter for letter, and Near terms allow one wrong letter.

Used by filesearch, regsearch and both tabs of the window.
"""

import fnmatch
import functools
import re

GAP = r"[\s_.\-]*"      # what may stand where a phrase has a space
HOW = ("phrase", "all", "any")


class Exact(str):
    """A term taken letter for letter: no wildcards, and a space is a space."""
    exact = True


class Near(str):
    """A term with one letter missing, extra, wrong or swapped with the next."""
    near = True


class Query:
    """What to look for: terms (every one of them, or any), words that rule a
    result out, and file extensions to keep."""

    def __init__(self, terms=(), every=True, without=(), exts=()):
        self.terms, self.every, self.without, self.exts = list(terms), every, list(without), list(exts)

    def __eq__(self, other):
        return isinstance(other, Query) and self.key() == other.key()

    def key(self):
        return ([(str(t), getattr(t, "exact", False)) for t in self.terms], self.every,
                [(str(t), getattr(t, "exact", False)) for t in self.without], self.exts)


def read_query(text, how="phrase", exts=True):
    """The text of a search box as a Query. how: "phrase" (the words as one
    piece), "all" (every word, in any order) or "any". Text in "quotes" is
    exact, -word leaves results out, and ext:pdf,docx keeps those files."""
    plain, quoted, without, dashed, kinds = [], [], [], [], []
    for dash, inside, bare in re.findall(r'(-?)"([^"]*)(?:"|$)|(\S+)', text):
        if bare:
            if exts and bare.lower().startswith("ext:"):
                kinds += [e for e in (x.strip(". ").lower() for x in bare[4:].split(",")) if e]
            elif len(bare) > 1 and bare[0] == "-":
                without.append(bare[1:])
                dashed.append(bare)
            else:
                plain.append(bare)
        elif inside.strip():
            (without if dash else quoted).append(Exact(inside.strip()))
    if dashed and not plain and not quoted and not kinds:   # nothing to leave them out of: they are the search
        plain, without = dashed, [w for w in without if getattr(w, "exact", False)]
    terms = quoted + ([" ".join(plain)] if how == "phrase" and plain else plain)
    if kinds and not terms:
        return Query([f"*.{e}" for e in kinds], False, without)
    return Query(terms, how != "any", without, kinds)


# --------------------------------------------------------------------------
# One term against one name
# --------------------------------------------------------------------------

def near_pattern(word):
    """Matches word with at most one letter wrong, anywhere in a name."""
    e, n = [re.escape(ch) for ch in word], len(word)
    ways = ["".join(e[:i]) + ".?" + "".join(e[i + 1:]) for i in range(n)]
    ways += ["".join(e[:i]) + "." + "".join(e[i:]) for i in range(1, n)]
    ways += ["".join(e[:i]) + e[i + 1] + e[i] + "".join(e[i + 2:]) for i in range(n - 1)]
    return re.compile("|".join(ways), re.IGNORECASE | re.DOTALL)


class Compiled:
    """A term made ready to test many names. For a term with a \\ in it, the
    last part is the name's start and the rest must end the folder's path."""

    def __init__(self, text, exact, near):
        self.folder, self.whole = None, False
        path = text.replace("/", "\\")
        if "\\" in path and path.strip("\\"):
            self.whole = path.endswith("\\")     # C:\Windows\ is that folder, not Windows.old
            self.folder, _, text = path.rstrip("\\").rpartition("\\")
            self.folder = self.folder.casefold()
        self.name = text
        self.low = text.casefold()
        self.wild = not exact and ("*" in text or "?" in text)
        self.rx = self.mark = None
        parts = text.split()
        if near:
            self.rx = self.mark = near_pattern(text)
        elif not exact and not self.wild and len(parts) > 1:
            self.rx = re.compile(GAP.join(re.escape(p.casefold()) for p in parts))
            self.mark = re.compile(GAP.join(re.escape(p) for p in parts), re.IGNORECASE)
        elif self.wild:   # * and ? only, as in Explorer: [ is a plain character
            self.glob = re.compile(fnmatch.translate(self.low.replace("[", "[[]")))
        # Pieces every matching name holds, for the full-text index: any one group is enough.
        if near:
            h = len(text) // 2
            swapped = text[:h - 1] + text[h] + text[h - 1] + text[h + 1:] if h else text
            self.pieces = [[text[:h]], [text[h:]], [swapped]]
        elif self.wild:
            self.pieces = [[max(text.replace("?", "*").split("*"), key=len)]]
        else:
            self.pieces = [parts if self.rx else [text]]

    def has(self, name):
        low = name.casefold()
        if self.wild:
            return self.glob.match(low) is not None
        if self.folder is not None:
            if self.whole:
                return low == self.low
            return self.rx.match(low) is not None if self.rx else low.startswith(self.low)
        return self.rx.search(low) is not None if self.rx else self.low in low

    def in_folder(self, folder):
        """Whether the folder part of the term fits (True when it has none)."""
        if not self.folder:
            return True
        low = folder.casefold()
        if "*" in self.folder or "?" in self.folder:
            return fnmatch.fnmatchcase(low, "*" + self.folder.replace("[", "[[]"))
        return low.endswith(self.folder)

    def places(self, low):
        """Where the term is in a casefolded name, as (start, end) pairs."""
        if self.rx:
            for m in self.rx.finditer(low):
                yield m.span()
            return
        i, n = low.find(self.low), len(self.low)
        while i >= 0 and n:
            yield i, i + n
            i = low.find(self.low, i + n)


@functools.lru_cache(maxsize=256)
def _compiled(text, exact, near):
    return Compiled(text, exact, near)


def compiled(term):
    return _compiled(str(term), getattr(term, "exact", False), getattr(term, "near", False))


def has(name, term):
    return compiled(term).has(name)


def match_spans(name, terms, paths=True):
    """Where the terms match in name, as (start, end) pairs in order, touching
    ones joined, so the window can mark them. A wildcard term matches the
    whole name, and marks the letters it spells out. paths=False takes a \\ as
    a plain character, for text that is not a file name."""
    spans = []
    for term in terms:
        c = compiled(term)
        if not paths and c.folder is not None:
            spans += [m.span() for m in re.finditer(re.escape(str(term)), name, re.IGNORECASE)]
        elif c.wild:
            if c.name.count("*") > 2:  # too many ways to match to try them all for a highlight
                continue
            parts = [p for p in re.split(r"([*?])", c.name) if p]
            pattern = "".join(".*" if p == "*" else "." if p == "?" else f"({re.escape(p)})" for p in parts)
            m = re.fullmatch(pattern, name, re.IGNORECASE | re.DOTALL)
            if m:
                spans += [m.span(g) for g in range(1, m.re.groups + 1)]
        elif c.name:
            mark = c.mark or re.compile(re.escape(c.name), re.IGNORECASE)
            if c.folder is not None:
                m = mark.match(name)
                spans += [m.span()] if m else []
            else:
                spans += [m.span() for m in mark.finditer(name)]
    joined = []
    for a, b in sorted(spans):
        if joined and a <= joined[-1][1]:
            joined[-1] = (joined[-1][0], max(b, joined[-1][1]))
        elif b > a:
            joined.append((a, b))
    return joined


# --------------------------------------------------------------------------
# How good a match is
# --------------------------------------------------------------------------

WHOLE, FIRST_WORD, START, WORD, WORD_START, INSIDE, ACROSS = 0, 10, 20, 30, 40, 50, 100


def fit_of(name, low, c):
    """How well one term fits a name, lower is better: the whole name (with or
    without its extension), its first word, its start, a word in it, the start
    of a word in it, letters inside a word, or letters where two words only
    happen to meet (epic in CapturePicker)."""
    if c.wild:
        return START
    best, end, same = ACROSS, len(low), len(low) == len(name)
    dot = low.rfind(".")
    for i, j in c.places(low):
        if best <= WORD and i:   # nothing further along can do better
            break
        closed = j == end or not low[j].isalnum()
        if i == 0:
            if j == end or j == dot:
                return WHOLE
            best = min(best, FIRST_WORD if closed else START)
        elif not low[i - 1].isalnum():
            best = min(best, WORD if closed else WORD_START)
        elif same and name[i].isupper() and name[i - 1].islower():   # Notes in GoodNotes
            best = min(best, WORD_START)
        elif not same or not any(name[k].isupper() and name[k - 1].islower() for k in range(i + 1, j)):
            best = min(best, INSIDE)
    return best


def spare(name, wanted):
    """What a name's other letters cost it, 0 to 9: of two alike, the one with
    less besides what was typed is more likely it."""
    dot = name.rfind(".")
    return min(max((dot if dot > 0 else len(name)) - wanted, 0), 90) / 10


def name_rank(name, terms):
    """(rank, best fit) of a name for compiled terms. Lower ranks come first,
    and a name with more of the terms always beats one with fewer."""
    low = name.casefold()
    if len(terms) == 1:
        fit = fit_of(name, low, terms[0])
        return (fit + spare(name, len(terms[0].name)) if fit else 0), fit
    fits = [fit_of(name, low, c) for c in terms if c.has(name)]
    if not fits:
        return 0, INSIDE
    return sum(fits) / len(fits) + spare(name, sum(len(c.name) for c in terms)) - 1000 * (len(fits) - 1), min(fits)


def natural(text):
    """A sort key that puts file2 before file10, and a folder's own files
    before those of a folder whose name only starts the same."""
    return re.sub(r"\d+", lambda m: m.group().lstrip("0").rjust(12, "0"), text.lower().replace("\\", "\0"))
