"""Serve one operator's selected records on a separate, ephemeral loopback origin."""

import json
import secrets
import sys
from collections.abc import Callable
from http.server import ThreadingHTTPServer
from importlib.resources import files

from baton.config import ConfigError
from baton.dashboard import HEADERS, READS, DashboardHandler, Response
from baton.errors import BatonError
from baton.swarm.dashboard import Report
from baton.swarm.dashboard.view import page

_HOST = "127.0.0.1"
_STYLE = files(__package__).joinpath("style.css").read_bytes()
_TEXT = {**HEADERS, "Content-Type": "text/plain; charset=utf-8"}


class Server(ThreadingHTTPServer):
    """The URL never selects a file. Only the local caller supplies the reader."""

    def __init__(self, read: Callable[[], Report], port: int = 0) -> None:
        self.read = read
        self.prefix = f"/{secrets.token_urlsafe(24)}/"
        super().__init__((_HOST, port), _Handler)
        self.host = f"{_HOST}:{self.server_port}"
        self.url = f"http://{self.host}{self.prefix}"


class _Handler(DashboardHandler):
    timeout = 10

    def response(self) -> Response:
        server = self.server
        assert isinstance(server, Server)
        if self.headers.get_all("Host") != [server.host]:
            return Response(421, b"Wrong address\n", _TEXT)
        if self.command not in READS:
            return Response(405, b"Read only\n", {**_TEXT, "Allow": "GET, HEAD"})
        if self.path == server.prefix + "style.css":
            return Response(200, _STYLE, {**HEADERS, "Content-Type": "text/css; charset=utf-8"})
        if self.path not in (server.prefix, server.prefix + "watch", server.prefix + "report.json"):
            return Response(404, b"Not found\n", _TEXT)
        try:
            report = server.read()
        except (BatonError, ConfigError, OSError):
            return Response(503, b"Cannot read the selected records. Check them locally, then reload.\n", _TEXT)
        if self.path.endswith("report.json"):
            data = json.dumps(report, indent=2).encode()
            return Response(200, data, {**HEADERS, "Content-Type": "application/json"})
        html = page(report, watch=self.path.endswith("watch"))
        return Response(200, html.encode(), {**HEADERS, "Content-Type": "text/html; charset=utf-8"})


def serve(read: Callable[[], Report], port: int) -> None:
    read()  # Check the operator's choices before announcing a URL.
    try:
        server = Server(read, port)
    except OSError:
        raise ConfigError("cannot bind the swarm dashboard on loopback. Try another port.") from None
    with server:
        print(f"Open {server.url}\nKeep this link private. Press Ctrl+C to stop.", file=sys.stderr, flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
