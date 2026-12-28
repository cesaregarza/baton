"""Two scripted clients exercise the real launcher, bridge, post receipts and dashboard without a model."""

from __future__ import annotations

import logging
import os
import shlex
import socket
import sys
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from baton import auth, config, send_proof
from baton.cli.setup import _handoff
from baton.config import ConfigError
from baton.database.store import connection
from baton.errors import SwarmIncomplete, SwarmUnrecorded
from baton.swarm import launcher
from baton.swarm.providers import ENVIRONMENT, Turn


class Scripted:
    def prepare(self, model: str, scratch: Path) -> None:
        pass

    def turn(self, prepared: Any, model: str, prompt: str, mcp_server: list[str]) -> Turn:
        env = {key: os.environ[key] for key in ENVIRONMENT if key in os.environ}
        return Turn([sys.executable, "-m", "baton.cli.rehearsal", mcp_server[-1]], env, b"")

    def failure(self, returncode: int | None, stdout: bytes) -> str | None:
        return None if returncode == 0 else "client_exit_status"


async def _worker(credentials: str) -> None:
    from mcp import Client, StdioServerParameters, stdio_client

    server = StdioServerParameters(command=sys.executable, args=["-m", "baton.swarm.bridge", credentials])
    async with Client(stdio_client(server)) as client:

        async def call(name: str, **args: Any) -> Any:
            result = await client.call_tool(name, args)
            if result.is_error:
                raise RuntimeError(f"Rehearsal failed at {name}")
            return send_proof.answer_of(result)

        threads = await call("list_conversations", topic="release")
        cid = (threads["conversations"] if isinstance(threads, dict) else threads)[0]["conversation_id"]
        posts = (await call("read_history", conversation_id=cid))["messages"]
        if "calendar says Friday" not in posts[0]["text"]:
            raise RuntimeError("No calendar evidence")
        answer = (
            "Use Friday, according to the calendar."
            if len(posts) == 1
            else "Reviewed the proposed day. Friday is correct."
        )
        sent = {"conversation_id": cid, "reply_to": posts[-1]["message_id"], "text": answer}
        result = await client.call_tool("send_message", sent)
        proof = send_proof.verdict(send_proof.answer_of(result), result.is_error, sent)
        if proof["status"] != "confirmed":
            raise RuntimeError("Missing post receipt")


@contextmanager
def _host(home: Path) -> Generator[tuple[str, str]]:
    import uvicorn

    from baton.app import create_app

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        host = f"http://127.0.0.1:{port}"
        bearer, digest = auth.new_token()
        settings = config.parse(
            {
                "host": {"public_url": host, "listen_port": port},
                "workspace": {"root": str(home), "name": "rehearsal"},
                "roles": {
                    "planner": {"can_create_conversations": True, "can_create_topics": True},
                    "worker": {},
                    "guest": {"can_view_all_conversations": True},
                },
                "conversations": {"enabled": True},
                "auth": {"tokens": [{"role": "guest", "sha256": digest}]},
            }
        )
        with connection(settings.db_path) as conn:
            _handoff(conn, settings, True)
        server = uvicorn.Server(uvicorn.Config(create_app(settings), host="127.0.0.1", port=port, log_level="warning"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 15
            while not server.started:
                if not thread.is_alive() or time.monotonic() >= deadline:
                    raise ConfigError("The temporary rehearsal host could not start")
                thread.join(0.02)
            yield host, bearer
        finally:
            server.should_exit = True
            thread.join(10)
            if thread.is_alive():
                raise ConfigError("The temporary rehearsal host could not stop")


def run(record: str) -> dict[str, Any]:
    """Use only the temporary host. No configured user, guest credential or provider login is needed."""
    logging.basicConfig(level=logging.WARNING)
    try:
        with TemporaryDirectory(prefix="baton-rehearsal-") as home, _host(Path(home).resolve()) as (host, bearer):
            report = launcher.launch(
                host,
                bearer,
                workspace="rehearsal",
                provider="scripted",
                client=Scripted(),
                model="calendar",
                agents=2,
                concurrency=1,
                timeout=60,
                goal="Check the release day against the calendar.",
                record=record,
            )
    except OSError:
        raise ConfigError("Rehearsal needs private temporary storage and an available loopback socket") from None
    if report["completed"] != 2:
        raise SwarmIncomplete(report)
    if not report["record"]["saved"]:
        raise SwarmUnrecorded(report)
    return {**report, "rehearsal": True, "next": f"baton swarm dashboard {shlex.quote(record)}"}


if __name__ == "__main__":
    import anyio

    anyio.run(_worker, sys.argv[1])
