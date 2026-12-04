"""What changed in a wiki page's text from one revision to another, as one replaced run of lines or a full read.

A line runs up to and including a "\\n", and a text's last line may have none. Lines split on "\\n" alone, so "\\r\\n",
a lone "\\r" and every other character stay inside their line, and a change rebuilds the new text exactly. The lines
both texts share at their start and at their end are kept, and what lies between is one span. The old text's
`removed_lines` lines from `start_line`, counted from 1, give way to `text`. Two edits far apart become one span that
holds the lines between them. That costs bytes but is never wrong, and it is found in one pass over each text.

A change is sent only when the whole answer is worth it. `answer` measures the complete dictionary the read returns,
page and revision fields included, as compact JSON in UTF-8. It must be at most MAX_DELTA_BYTES and fewer bytes than
the ordinary full read of the same revision, measured the same way. Otherwise the answer is `full_read_required`.
"""

from __future__ import annotations

import json
from typing import Any

MAX_DELTA_BYTES = 8192


def _lines(text: str) -> list[str]:
    """`text` split after each "\\n", every line keeping its own. Joined again, they are `text`."""
    pieces = text.split("\n")
    lines = [piece + "\n" for piece in pieces[:-1]]
    if pieces[-1]:
        lines.append(pieces[-1])
    return lines


def size(reply: dict[str, Any]) -> int:
    """The bytes of `reply` as compact JSON in UTF-8, with no spaces and no escaping beyond what JSON requires."""
    return len(json.dumps(reply, ensure_ascii=False, separators=(",", ":")).encode())


def between(old: str, new: str) -> dict[str, Any]:
    """The change from `old` to `new`: unchanged, or the one replaced run of lines that rebuilds `new`."""
    if old == new:
        return {"delta": "unchanged"}
    before, after = _lines(old), _lines(new)
    shortest = min(len(before), len(after))
    head = 0
    while head < shortest and before[head] == after[head]:
        head += 1
    tail = 0
    while tail < shortest - head and before[-1 - tail] == after[-1 - tail]:
        tail += 1
    return {
        "delta": "replace",
        "start_line": head + 1,
        "removed_lines": len(before) - head - tail,
        "text": "".join(after[head : len(after) - tail]),
    }


def answer(described: dict[str, Any], old: str, full: dict[str, Any]) -> dict[str, Any]:
    """The answer to a read since the revision whose text is `old`.

    `described` is every field of the answer but the change, and `full` is the ordinary read of the same revision,
    its `body` the new text. The answer is `described` with the change, or with `full_read_required` when that whole
    answer would be over MAX_DELTA_BYTES or no smaller than `full`. An unchanged answer is always small.
    """
    change = between(old, full["body"])
    reply = {**described, **change}
    if change["delta"] == "replace" and (size(reply) > MAX_DELTA_BYTES or size(reply) >= size(full)):
        return {**described, "delta": "full_read_required"}
    return reply
