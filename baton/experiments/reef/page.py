"""The page's files, served one by one or saved as a single file."""

from __future__ import annotations

import base64
import gzip
import json
from importlib.resources import files
from typing import Any

from baton.experiments.reef.facts import Batch, Words

_FOLDER = files(__package__).joinpath("web")
SCRIPTS = ("model.js", "scene.js", "app.js")
TYPES = {
    "index.html": "text/html; charset=utf-8",
    "style.css": "text/css; charset=utf-8",
    **dict.fromkeys(SCRIPTS, "text/javascript; charset=utf-8"),
}


def source(name: str) -> str:
    return _FOLDER.joinpath(name).read_text(encoding="utf-8")


def compact(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"))


def standalone(batch: Batch, words: Words | None = None) -> str:
    """One HTML file that needs no server. It holds the batch, the words if given, and nothing else of the workspace."""
    data = compact(batch).replace("<", "\\u003c")
    kept = f'<script type="application/json" id="saved">{data}</script>\n'
    if words is not None:
        packed = base64.b64encode(gzip.compress(compact(words).encode(), mtime=0)).decode()
        kept += f'<script type="text/plain" id="words">{packed}</script>\n'
    html = _put(
        source("index.html"), '<link rel="stylesheet" href="style.css">', f"<style>\n{source('style.css')}</style>"
    )
    html = _put(html, '<link rel="alternate" type="application/json" href="facts.json">\n', "")
    for name in SCRIPTS:
        script = f"<script>\n{source(name)}</script>"
        if name == SCRIPTS[0]:
            script = kept + script
        html = _put(html, f'<script src="{name}"></script>', script)
    return html


def _put(html: str, tag: str, replacement: str) -> str:
    before, found, after = html.partition(tag)
    assert found, f"the page has no {tag}"
    return before + replacement + after
