"""Serve one workspace's reef to its operator, on loopback and behind a private link."""

from __future__ import annotations

import json
import re
import secrets
import sys
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from baton.config import ConfigError
from baton.dashboard import HEADERS, READS, DashboardHandler, Response
from baton.errors import BatonError
from baton.experiments.reef import demo, facts, page

_HOST = "127.0.0.1"
_TEXT = {**HEADERS, "Content-Type": "text/plain; charset=utf-8"}
_JSON = {**HEADERS, "Content-Type": "application/json"}
_POLICY = HEADERS["Content-Security-Policy"] + "; script-src 'self'; connect-src 'self'"
_POST = re.compile(r"post/([0-9]{1,18})\.json")


class Server(ThreadingHTTPServer):
    """The URL never names a folder. Without one, the server shows the made-up swarm."""

    daemon_threads = True

    def __init__(self, data_dir: Path | None, port: int = 0) -> None:
        self.data_dir = data_dir
        self.prefix = f"/{secrets.token_urlsafe(24)}/"
        super().__init__((_HOST, port), _Handler)
        self.host = f"{_HOST}:{self.server_port}"
        self.url = f"http://{self.host}{self.prefix}"

    def batch(self, after: str) -> facts.Batch:
        if self.data_dir is not None:
            return facts.read(self.data_dir, facts.Cursor.parse(after))
        return demo.batch() if after == str(facts.START) else {**demo.batch(), "agents": [], "visits": [], "posts": []}

    def words(self, post: int) -> dict[str, Any] | None:
        return facts.words(self.data_dir, post) if self.data_dir is not None else None


class _Handler(DashboardHandler):
    timeout = 10

    def response(self) -> Response:
        server = self.server
        assert isinstance(server, Server)
        if self.headers.get_all("Host") != [server.host]:
            return Response(421, b"Wrong address\n", _TEXT)
        if self.command not in READS:
            return Response(405, b"Read only\n", {**_TEXT, "Allow": "GET, HEAD"})
        target = urlsplit(self.path)
        if not target.path.startswith(server.prefix):
            return Response(404, b"Not found\n", _TEXT)
        try:
            return _answer(server, target.path.removeprefix(server.prefix) or "index.html", target.query)
        except (BatonError, ConfigError, OSError):
            return Response(503, b"Cannot read the workspace. Check it locally, then reload.\n", _TEXT)


def _answer(server: Server, name: str, query: str) -> Response:
    if name in page.TYPES:
        headers = {**HEADERS, "Content-Security-Policy": _POLICY, "Content-Type": page.TYPES[name]}
        return Response(200, page.source(name).encode(), headers)
    if name == "facts.json":
        after = parse_qs(query).get("after", [str(facts.START)])[0]
        return Response(200, json.dumps(server.batch(after), separators=(",", ":")).encode(), _JSON)
    if (post := _POST.fullmatch(name)) and (found := server.words(int(post[1]))):
        return Response(200, json.dumps(found).encode(), _JSON)
    return Response(404, b"Not found\n", _TEXT)


def serve(data_dir: Path | None, port: int) -> None:
    try:
        server = Server(data_dir, port)
    except OSError:
        raise ConfigError("cannot bind the page on loopback. Try another port.") from None
    with server:
        server.batch(str(facts.START))  # Check the workspace before announcing a URL.
        print(f"Open {server.url}\nKeep this link private. Press Ctrl+C to stop.", file=sys.stderr, flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
