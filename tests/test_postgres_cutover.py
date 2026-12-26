"""One fictional workspace goes from SQLite to PostgreSQL and back, as docs/postgres.md has an operator move it.

The refusals and recovery of each part belong to test_postgres_routing.py and test_postgres_transfer.py. This case joins
the parts: the operator's own TOML file, the offline copy, the binding and what an MCP client reads after each step.
Nothing here replaces a store, a driver or the function that opens one.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import test_postgres_routing
from conftest import Host
from test_aliases import dispatch
from test_postgres_routing import operator_file, routed_store, secret, settings, table
from test_postgres_transfer import move
from test_postgres_workspace import Service
from test_wakes import Recorder
from test_worker_assignments import call

from baton import auth, messages, wakes
from baton import config as config_module
from baton.app import create_app
from baton.database import transfer
from baton.database.postgres_workspace import WorkspaceRuntime, open_workspace
from baton.database.route import StoreUnavailable, bind_workspace
from baton.database.store import ROUTE_FILE

service = test_postgres_routing.service
runtime = test_postgres_routing.runtime

type Scenario = Callable[[Any, Host], Awaitable[None]]


def edited(host: Host, base: Path, text: str) -> Host:
    """The same host after its operator has edited its file and nothing else. Its credentials stay the same."""
    path = base / "baton.toml"
    path.write_text(text)
    return replace(host, config=config_module.load(path))


def served(host: Host, scenario: Scenario) -> list[str]:
    """Run the host once and stop it. Its local files still count, and the wakes that it then sends are returned."""
    before = host.config.audit_path.read_bytes()
    assert before

    async def run(client: Any) -> None:
        bearer = {"Authorization": f"Bearer {host.tokens['guest']}"}
        ended = await client.post(host.config.resource_url, headers=bearer, json={})
        assert ended.status_code == 401, "a revoked token works again"
        await scenario(client, host)

    dispatch(host, run)
    assert host.config.audit_path.read_bytes().startswith(before)
    recorder = Recorder()
    wakes.Dispatcher(host.config, recorder).pass_once()
    return [f"{wake['role']}:{wake['first_unread_seq']}" for wake in recorder.calls]


def test_a_host_aborts_a_move_then_serves_from_postgresql_and_returns_with_its_new_writes(
    service: Service, runtime: WorkspaceRuntime, tmp_path: Path
) -> None:
    kept: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = []  # each request, its receipt and its post

    async def send(client: Any, host: Host, text: str) -> None:
        request = {"to": "worker", "text": text, "request_id": messages.new_request_id()}
        receipt = await call(client, host, "send_message", request)
        assert (receipt["created"], receipt["seq"]) == (True, len(kept) + 1)
        post = await call(client, host, "get_message", {"message_id": receipt["message_id"]}, role="worker")
        assert (post["message_id"], post["text"]) == (receipt["message_id"], text)
        kept.append((request, receipt, post))

    async def unchanged(client: Any, host: Host) -> None:
        """Each post reads exactly as when it was sent, and its request answers with the first receipt."""
        for request, receipt, post in kept:
            wanted = {"message_id": receipt["message_id"]}
            assert await call(client, host, "get_message", wanted, role="worker") == post
            assert await call(client, host, "send_message", request) == {**receipt, "created": False}

    async def unread(client: Any, host: Host) -> list[str]:
        page = await call(client, host, "read_messages", role="worker")
        return [message["message_id"] for message in page["messages"]]

    # A host with a past: a post, a wake already delivered, a revoked token and an audit log.
    host = operator_file(tmp_path)
    plain, database = (tmp_path / "baton.toml").read_text(), host.config.db_path

    async def begin(client: Any) -> None:
        assert (await call(client, host, "whoami", role="guest"))["role"] == "guest"
        await send(client, host, "Written on SQLite")

    dispatch(host, begin)
    assert wakes.Dispatcher(host.config, Recorder()).pass_once() == 1
    auth.revoke_token(host.config, "guest")

    # Abort before the switch: the old host serves on, and the finished copy is still exact.
    sqlite = transfer.SqliteWorkspace(workspace="one", path=database)
    postgres = transfer.PostgresWorkspace(owner=service.workspace("one"), installation_id=runtime.installation_id)
    forward = move(tmp_path / "forward", sqlite, postgres)
    assert forward.contents.rows["posts"] == 1
    assert served(host, unchanged) == []
    assert transfer.verify(tmp_path / "forward", source=sqlite, target=postgres, seal=forward.seal) == forward

    # Switch: retire the SQLite files, name the installation and bind the directory. Only then does a host start.
    backup = tmp_path / "backup"
    backup.mkdir(mode=0o700)
    for path in list(database.parent.glob(f"{database.name}*")):
        path.rename(backup / path.name)
    assert runtime.target.password is not None
    given = settings(runtime, secret(tmp_path, runtime.target.password))
    routed = edited(host, tmp_path, plain + table("workspace.postgres", given))
    with pytest.raises(StoreUnavailable, match="not bound"):
        create_app(routed.config, {})
    bind_workspace(routed_store(routed))

    async def carry_on(client: Any, host: Host) -> None:
        await unchanged(client, host)
        await send(client, host, "Written on PostgreSQL")
        assert await unread(client, host) == [receipt["message_id"] for _, receipt, _ in kept]

    assert served(routed, carry_on) == []

    # Return with that write: a new copy goes the other way, into a new file. The backup stays where it is.
    returned = transfer.SqliteWorkspace(workspace="one", path=tmp_path / "returned" / database.name)
    assert move(tmp_path / "back", postgres, returned).contents.rows["posts"] == 2
    returned.path.rename(database)
    (database.parent / ROUTE_FILE).unlink()
    home = edited(routed, tmp_path, plain)

    async def finish(client: Any, host: Host) -> None:
        await unchanged(client, host)
        assert await unread(client, host) == [], "a post that was read is delivered again"
        await send(client, host, "Written after the return")

    assert served(home, finish) == ["worker:3"]  # the new post alone
    with open_workspace(runtime) as conn:
        assert conn.execute("SELECT COUNT(*) FROM posts").one()[0] == 2, "the returned host still writes to PostgreSQL"
