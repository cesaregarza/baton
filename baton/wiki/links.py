"""Links between wiki pages, and the rule that a page links only where every one of its readers may read.

A link is `[[path]]` or `[[layer:path]]`. The layer is `general`, `operator`, `workspace` (the workspace of the page
holding the link) or `workspace@name`. Without a layer the link stays in the layer of the page holding it, so a path
that exists in several layers is never looked for in another one. Anything else between double brackets is plain text,
and so is a link inside a fenced block or a code span on one line: an example stays an example. Fences and spans
pair as CommonMark pairs them, so a stray or mismatched backtick hides no link that follows it.

The rule compares audiences as the layers define them, never the author's own access or who is enrolled today, and it
never looks the target up. A refusal therefore says the same for a page that exists and one that does not.

* general links to general.
* workspace links to general and to its own workspace.
* operator links to general and operator. Its readers span every workspace under the root, so none of them is
  guaranteed to read one workspace's pages.
* a host without a named workspace has only its own wiki to link to.
"""

from __future__ import annotations

import re

from baton.errors import InvalidRequest
from baton.wiki import pages

LINK = re.compile(r"\[\[(?:(general|operator|workspace)(?:@([a-z][a-z0-9_-]{0,31}))?:)?([a-z0-9/-]+)\]\]")
# A fence opens with three or more of one character, and a backtick fence's line holds no later backtick. It closes
# on a line of the same character alone, at least as many, so a tilde fence can show a backtick fence inside it.
_FENCE = re.compile(r" {0,3}(`{3,}(?=[^`]*$)|~{3,})")
_TICKS = re.compile(r"`+")
_RULES = {
    "general": "a general page links only to general pages",
    "workspace": "a workspace page links only to general pages and its own workspace's pages",
    "operator": "an operator page links only to general and operator pages",
}
_STANDALONE = "a page on a host without a named workspace links only within its own wiki"


def _without_code(line: str) -> str:
    """`line` with each code span blanked, not cut, so later columns still count from the line's start.

    A span runs from a run of backticks to the next run of exactly as many. A run with no such partner is plain text
    and hides nothing after it.
    """
    runs = [match.span() for match in _TICKS.finditer(line)]
    at = 0
    while at < len(runs):
        start, end = runs[at]
        close = next((n for n in range(at + 1, len(runs)) if runs[n][1] - runs[n][0] == end - start), None)
        if close is not None:
            line = line[:start] + " " * (runs[close][1] - start) + line[runs[close][1] :]
            at = close
        at += 1
    return line


def found(body: str) -> list[tuple[int, int, str | None, str | None, str]]:
    """Every link in `body`: its line and column from 1, its layer and workspace name if written, and its path."""
    links = []
    fence = ""
    for number, line in enumerate(body.split("\n"), 1):
        opened = _FENCE.match(line)
        if fence:
            if opened and opened[1].startswith(fence) and not line[opened.end() :].strip():
                fence = ""
            continue
        if opened:
            fence = opened[1]
            continue
        for match in LINK.finditer(_without_code(line)):
            layer, name, path = match.groups()
            if (name is None or layer == "workspace") and pages.is_path(path):
                links.append((number, match.start() + 1, layer, name, path))
    return links


def check(body: str, layer: str, workspace: str | None) -> None:
    """Refuse `body`, about to be written to `layer` on the host of `workspace`, at its first link out of bounds."""
    for line, column, target, name, _ in found(body):
        target = target or layer
        if target == "workspace":
            allowed = layer == "workspace" and name in (None, workspace)
        elif target == "general":
            allowed = workspace is not None
        else:
            allowed = layer == "operator"
        if not allowed:
            rule = _RULES[layer] if workspace is not None else _STANDALONE
            raise InvalidRequest(f"wiki link at line {line}, column {column}: {rule}")
