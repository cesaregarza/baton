"""Serve one workspace's reef to its operator, on loopback and behind a private link."""

from __future__ import annotations

import re
import secrets
import sys
from functools import cached_property
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from baton.config import ConfigError
from baton.dashboard import HEADERS, READS, DashboardHandler, Response
from baton.errors import BatonError
from baton.experiments.reef import demo, facts, page

_HOST = "127.0.0.1"
_TEXT = {**HEADERS, "Content-Type": "text/plain; charset=utf-8"}
_JSON = {**HEADERS, "Content-Type": "application/json"}
_POLICY = HEADERS["Content-Security-Policy"] + "; script-src 'self'; connect-src 'self'"
_POSTS = re.compile(r"posts=([0-9]{1,18}(?:,[0-9]{1,18}){0,299})")


class Server(ThreadingHTTPServer):
    """The URL never names a folder. Without one, the server shows the made-up swarm."""

    daemon_threads = True

    def __init__(self, data_dir: Path | None, port: int = 0) -> None:
        self.data_dir = data_dir
        self.fault: str | None = None
        self.prefix = f"/{secrets.token_urlsafe(24)}/"
        super().__init__((_HOST, port), _Handler)
        self.host = f"{_HOST}:{self.server_port}"
        self.url = f"http://{self.host}{self.prefix}"

    @cached_property
    def opening(self) -> facts.Batch:
        """The board as first read. A page that opens later starts here too, and then asks for what came after."""
        return facts.read(self.data_dir) if self.data_dir is not None else demo.batch()

    def batch(self, after: str | None) -> facts.Batch:
        if after is None:
            return self.opening
        if self.data_dir is not None:
            return facts.read(self.data_dir, facts.Cursor.parse(after))
        return {**self.opening, "agents": [], "visits": [], "posts": []}

    def report(self, fault: str | None) -> None:
        """Say in the terminal why the workspace cannot be read, once for as long as it lasts."""
        if fault is not None and fault != self.fault:
            print(f"reef: {fault}", file=sys.stderr, flush=True)
        self.fault = fault

    def words(self, posts: str) -> facts.Words:
        return facts.words(self.data_dir, map(int, posts.split(","))) if self.data_dir is not None else {}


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
            answer = _answer(server, target.path.removeprefix(server.prefix) or "index.html", target.query)
            server.report(None)
            return answer
        except (BatonError, ConfigError, OSError) as error:
            server.report(str(error))
            return Response(503, b"Cannot read the workspace. Check it locally, then reload.\n", _TEXT)


def _answer(server: Server, name: str, query: str) -> Response:
    if name in page.TYPES:
        headers = {**HEADERS, "Content-Security-Policy": _POLICY, "Content-Type": page.TYPES[name]}
        return Response(200, page.source(name).encode(), headers)
    if name == "facts.json":
        after = parse_qs(query).get("after", [None])[0]
        return Response(200, page.compact(server.batch(after)).encode(), _JSON)
    if name == "words.json" and (asked := _POSTS.fullmatch(query)):
        return Response(200, page.compact(server.words(asked[1])).encode(), _JSON)
    return Response(404, b"Not found\n", _TEXT)


def serve(data_dir: Path | None, port: int) -> None:
    try:
        server = Server(data_dir, port)
    except OSError:
        raise ConfigError("cannot bind the page on loopback. Try another port.") from None
    with server:
        server.batch(None)  # Read the workspace before announcing a URL.
        shows = (
            "a made-up swarm" if data_dir is None else "every board thread, including those limited to certain roles"
        )
        print(
            f"Open {server.url}\nThis page shows {shows}. Keep the link private. Press Ctrl+C to stop.",
            file=sys.stderr,
            flush=True,
        )
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
