"""Keyword matching inside PostgreSQL, for message, artifact and wiki search. docs/postgres-search.md is the guide.

A workspace has no search index, and its runtime role cannot add one. So the server folds each text that the caller's
other conditions leave into plain words, and looks for each term among them as an ordinary string. A term is never
parsed: PostgreSQL's own text search is not used, because it would read parts of a text as hosts, paths or operators,
and refuses a text with too many words.
"""

from __future__ import annotations

import re
import sys
import unicodedata
from functools import cache
from typing import Any

# The accents that a base letter can carry, for PostgreSQL's regular expressions and Python's alike.
_ACCENTS = r"[\u0300-\u036F]+"
# One word as it is written: letters and digits, with any accents that are characters of their own.
_WORD = re.compile(rf"[^\W_]+(?:{_ACCENTS}[^\W_]*)*")
# As many words as SQLite's snippets hold, and how many of them come before the first match.
_EXCERPT_WORDS = 12
_WORDS_BEFORE = 3


@cache
def _separators() -> str:
    r"""A PostgreSQL pattern for what stands between words: exactly what Python's `\w` leaves out, and `_`.

    `search.query_terms` splits a query by `\w`. PostgreSQL's own classes differ from it and between collations, so a
    term could hold a character that no word of a text has.
    """
    every = "".join(map(chr, range(sys.maxunicode + 1)))
    spans = (found.span() for found in re.finditer(r"[\W_]+", every))
    # From 1, since a PostgreSQL text cannot hold NUL.
    return "[" + "".join(rf"\U{max(start, 1):08X}-\U{end - 1:08X}" for start, end in spans) + "]+"


def _folded(text: str) -> str:
    """SQL for the words of `text`, in lower case and without accents, each with a space on both sides.

    So ` deploy ` is found only as a whole word, and each occurrence has spaces of its own to be counted by.
    """
    bare = f"regexp_replace(normalize(lower({text} COLLATE pg_c_utf8), NFD), '{_ACCENTS}', '', 'g')"
    words = f"regexp_replace(normalize({bare}, NFC), CAST(:separators AS TEXT), '  ', 'g')"
    return f"' ' || btrim({words}) || ' '"


def matching(terms: list[str], column: str, values: dict[str, Any]) -> tuple[str, str, str]:
    """What to join, the condition that `column` holds every term, and the rank, where lower is better.

    The rank is the share of the text that its matches fill, below zero. It reads no other row, so it tells a caller
    nothing about texts it may not see. The parameters go into `values`.
    """
    # SQLite's index drops a term of underscores alone, and finds nothing for a query with no other.
    terms = [term for term in terms if term.strip("_")]
    if not terms:
        return "", "1 = 0", "0"
    values["separators"] = _separators()
    values.update({f"term{index}": term for index, term in enumerate(terms)})
    # Each is a query of its own, so it runs once and not for every row. OFFSET keeps the planner from copying the
    # folding of a text into every place that uses it.
    folded = [f"(SELECT {_folded(f'CAST(:term{index} AS TEXT)')})" for index in range(len(terms))]
    joined = f" CROSS JOIN LATERAL (SELECT {_folded(column)} AS words OFFSET 0) w"
    match = " AND ".join(f"strpos(w.words, {term}) > 0" for term in folded)
    filled = " + ".join(f"length(w.words) - length(replace(w.words, {term}, ''))" for term in folded)
    return joined, match, f"-({filled}) / CAST(length(w.words) AS DOUBLE PRECISION)"


def _fold(word: str) -> str:
    if word.isascii():
        return word.lower()
    bare = re.sub(_ACCENTS, "", unicodedata.normalize("NFD", word.lower()))
    return unicodedata.normalize("NFC", bare)


def excerpt(text: str, terms: list[str]) -> str:
    """The words around the first match, with each match in brackets, in the form of SQLite's snippets.

    The server has already decided that `text` matches. Should Python fold a rare letter differently, only the place
    of the excerpt suffers.
    """
    words = list(_WORD.finditer(text))
    folded = [_fold(word[0]) for word in words]
    phrases = [phrase for term in terms if (phrase := [_fold(word) for word in _WORD.findall(term)])]
    firsts = {phrase[0] for phrase in phrases}

    def matched(at: int) -> int:
        """How many words the longest match that starts here has."""
        if folded[at] not in firsts:
            return 0
        return max((len(phrase) for phrase in phrases if folded[at : at + len(phrase)] == phrase), default=0)

    first = next((at for at in range(len(words)) if matched(at)), 0)
    at = start = max(0, min(first - _WORDS_BEFORE, len(words) - _EXCERPT_WORDS))
    place = words[start].start() if start else 0
    shown = ["…"] if start else []
    while at < min(start + _EXCERPT_WORDS, len(words)):
        size = matched(at)
        if size:
            opened, closed = words[at].start(), words[at + size - 1].end()
            shown += [text[place:opened], "[", text[opened:closed], "]"]
            place = closed
        at += max(size, 1)
    if at < len(words):
        shown += [text[place : words[at - 1].end()], "…"]
    else:
        shown.append(text[place:])
    return "".join(shown)
