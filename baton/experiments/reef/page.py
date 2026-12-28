"""The page's files, served one by one or saved as a single file."""

from __future__ import annotations

import json
from importlib.resources import files

from baton.experiments.reef.facts import Batch

_FOLDER = files(__package__).joinpath("web")
SCRIPTS = ("model.js", "scene.js", "app.js")
TYPES = {
    "index.html": "text/html; charset=utf-8",
    "style.css": "text/css; charset=utf-8",
    **dict.fromkeys(SCRIPTS, "text/javascript; charset=utf-8"),
}


def source(name: str) -> str:
    return _FOLDER.joinpath(name).read_text(encoding="utf-8")


def standalone(batch: Batch) -> str:
    """One HTML file that needs no server. It holds the batch and nothing else about the workspace."""
    data = json.dumps(batch, separators=(",", ":")).replace("<", "\\u003c")
    html = _put(
        source("index.html"), '<link rel="stylesheet" href="style.css">', f"<style>\n{source('style.css')}</style>"
    )
    html = _put(html, '<link rel="alternate" type="application/json" href="facts.json">\n', "")
    for name in SCRIPTS:
        script = f"<script>\n{source(name)}</script>"
        if name == SCRIPTS[0]:
            script = f'<script type="application/json" id="saved">{data}</script>\n{script}'
        html = _put(html, f'<script src="{name}"></script>', script)
    return html


def _put(html: str, tag: str, replacement: str) -> str:
    before, found, after = html.partition(tag)
    assert found, f"the page has no {tag}"
    return before + replacement + after
