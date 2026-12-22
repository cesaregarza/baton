"""One seeded trace through MCP dispatch and the guard, with the same decisions, state and audit on both engines.

The PostgreSQL case runs the host as the workspace's runtime role (see tests/README.md for the service). Every call
goes through a real credential, and each expected refusal is as much a part of the trace as the successes.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import test_guest_posting
import test_postgres_workspace
from test_aliases import dispatch, payload, rpc
from test_worker_assignments import provision_arguments, worker_post

from baton import app, auth, messages
from baton.app import guard
from baton.config import Assignments, Role
from baton.database import Connection, store
from baton.database.postgres import PostgresConnection
from baton.database.postgres_workspace import install_workspace, open_workspace

guest_host = test_guest_posting.guest_host
posting_host = test_guest_posting.posting_host
service = test_postgres_workspace.service


@pytest.fixture(params=["sqlite", "postgres"])
def reopen(request: pytest.FixtureRequest, posting_host: Any, monkeypatch) -> Callable[[], Connection]:
    """Put the host's authoritative store on one engine, and return how a fresh client opens that store.

    Nothing in Baton selects PostgreSQL, so the test replaces the functions that open `baton.db`. A path this misses
    would create that file, which the test checks for.
    """
    db_path = posting_host.config.db_path
    if request.param == "sqlite":
        return lambda: store.connect(db_path)
    postgres = request.getfixturevalue("service")
    owner = postgres.workspace("one")
    runtime = postgres.runtime(owner, install_workspace(owner))

    def connect(path: Path) -> Connection:
        assert path == db_path, f"{path} is not the workspace's own store"
        return open_workspace(runtime)

    # `store.connection` looks both up when it is called. The other two modules imported `connect` by name.
    for module, name in ((store, "connect"), (store, "connect_read_only"), (app, "connect"), (guard, "connect")):
        monkeypatch.setattr(module, name, connect)
    return lambda: open_workspace(runtime)


def test_the_guard_decides_stores_and_audits_a_seeded_trace_alike(posting_host, reopen) -> None:
    host = posting_host
    host.config = replace(
        host.config,
        roles={**host.config.roles, "reviewer": Role(name="reviewer")},
        assignments=Assignments(enabled=True, issuer_roles=("planner",)),
    )
    host.tokens["member"], digest = auth.new_worker_token()
    passphrase = "synthetic alias secret"
    post = {"text": "guest evidence", "attention": ["worker"], "request_id": messages.new_request_id()}
    bound: dict[str, Any] = {}
    trace: list[tuple[str, str, str]] = []  # What the audit must hold: tool, role and outcome of each guarded call.

    async def ask(client, credential: str, tool: str, arguments: dict[str, Any], refused: str | None = None) -> Any:
        params = {"name": tool, "arguments": arguments}
        answer = payload(await rpc(client, host, "tools/call", params, role=credential))
        assert answer.get("error") == refused, (credential, tool, answer)
        trace.append((tool, "worker:member-measure" if credential == "member" else credential, refused or "ok"))
        return answer

    async def seed(client) -> None:
        async def thread(title: str, other: str) -> str:
            arguments = {"title": title, "participants": ["planner", other]}
            return (await ask(client, "planner", "create_conversation", arguments))["conversation_id"]

        board, private = await thread("Shared", "worker"), await thread("Private", "reviewer")
        post["conversation_id"] = board
        note = await ask(client, "planner", "send_message", {"conversation_id": private, "text": "private note"})

        # The worker is outside the private thread, and no surface shows or accepts anything of it.
        await ask(client, "worker", "read_history", {"conversation_id": private}, "not_a_participant")
        await ask(client, "worker", "get_message", {"message_id": note["message_id"]}, "unknown_message")
        await ask(client, "worker", "send_message", {"conversation_id": private, "text": "hello"}, "not_a_participant")
        listed = await ask(client, "worker", "list_conversations", {})
        assert [found["conversation_id"] for found in listed["conversations"]] == [board]

        # A guest posts only with its own live binding, on a guest credential, and never to a mailbox directly.
        claim = {"name": "lane-a", "passphrase": passphrase}
        bound.update(await ask(client, "guest", "claim_alias", claim))
        await ask(client, "guest", "claim_alias", {**claim, "passphrase": "synthetic wrong secret"}, "forbidden")
        proven = {**post, "token": bound["binding_token"]}
        await ask(client, "guest", "send_message", post, "forbidden")
        await ask(client, "guest", "send_message", {**post, "token": "unrecognized"}, "forbidden")
        await ask(client, "worker", "send_message", proven, "forbidden")
        direct = {"to": "worker", "text": "direct", "token": bound["binding_token"]}
        await ask(client, "guest", "send_message", direct, "forbidden")
        sent = await ask(client, "guest", "send_message", proven)
        again = await ask(client, "guest", "send_message", proven)
        assert (sent["created"], again["created"], again["message_id"]) == (True, False, sent["message_id"])
        [received] = (await ask(client, "worker", "read_messages", {}))["messages"]
        assert (received["message_id"], received["seq"], received["sender"]) == (sent["message_id"], 1, "guest")
        assert (received["alias_id"], received["code"]) == (bound["alias_id"], bound["code"])

        # Only an issuer makes a worker membership, and its bearer reaches its own assignment and nothing else.
        assignment = provision_arguments(membership_token_digest=digest)
        await ask(client, "worker", "provision_assignment", assignment, "forbidden")
        await ask(client, "planner", "provision_assignment", assignment)
        checkpoint = {"checkpoint": "fixture loaded", "expected_checkpoint_revision": 0}
        await ask(client, "member", "checkpoint_assignment", checkpoint)
        await ask(client, "member", "checkpoint_assignment", {**checkpoint, "checkpoint": "late"}, "stale_revision")
        # The protocol layer refuses this one before the guard, so it leaves no audit line.
        params = {"name": "read_history", "arguments": {"conversation_id": board}}
        outside = await rpc(client, host, "tools/call", params, role="member")
        assert "worker credentials may only call" in outside["error"]["message"]

    async def after_restart(client) -> None:
        # The binding is still live, but this host's guests may no longer read the board: not even a retry answers.
        proven = {**post, "token": bound["binding_token"]}
        assert (await ask(client, "guest", "list_conversations", {}))["conversations"] == []
        history = {"conversation_id": post["conversation_id"], "token": bound["binding_token"]}
        await ask(client, "guest", "read_history", history, "not_a_participant")
        await ask(client, "guest", "send_message", proven, "forbidden")

        kept = await ask(client, "member", "read_my_assignment", {})
        assert (kept["checkpoint"], kept["checkpoint_revision"]) == ("fixture loaded", 1)
        await ask(client, "worker", "revoke_assignment", {"member_id": "member-measure"}, "forbidden")
        await ask(client, "planner", "revoke_assignment", {"member_id": "member-measure"})
        auth.revoke_token(host.config, "worker-token")
        for credential, tool in (("member", "read_my_assignment"), ("worker", "read_messages")):
            params = {"name": tool, "arguments": {}}
            ended = await worker_post(client, host, host.tokens[credential], "tools/call", params)
            assert ended.status_code == 401, (credential, ended.text)

    dispatch(host, seed)
    host.config = replace(host.config, roles={**host.config.roles, "guest": Role(name="guest")})
    dispatch(host, after_restart)

    # The audit is a local file on either engine. It names every guarded call in order, and no secret or text.
    audit = host.config.audit_path.read_text()
    lines = [json.loads(line) for line in audit.splitlines()]
    assert [(line["tool"], line["role"], line["outcome"]) for line in lines] == trace
    assert {line["alias_id"] for line in lines if "alias_id" in line} == {bound["alias_id"]}
    for secret in (*host.tokens.values(), bound["binding_token"], passphrase, "guest evidence", "private note"):
        assert secret not in audit

    with reopen() as conn:
        # A PostgreSQL host never made a SQLite store, so nothing authoritative went there unnoticed.
        assert host.config.db_path.exists() != isinstance(conn, PostgresConnection)

        def rows(query: str) -> list[tuple[Any, ...]]:
            return [tuple(row) for row in conn.execute(query)]

        assert rows("SELECT sender, alias_id, text FROM posts ORDER BY post_key") == [
            ("planner", None, "private note"),
            ("guest", bound["alias_id"], "guest evidence"),
        ]
        assert rows("SELECT recipient, seq FROM deliveries") == [("worker", 1)]
        members = rows(
            "SELECT c.title, p.role FROM participants p JOIN conversations c ON c.id = p.conversation_id"
            " ORDER BY c.title, p.role"
        )
        assert members == [("Private", "planner"), ("Private", "reviewer"), ("Shared", "planner"), ("Shared", "worker")]
        [binding] = rows("SELECT alias_id, digest FROM alias_bindings")
        assert binding == (bound["alias_id"], auth.token_digest(bound["binding_token"]))
        [membership] = rows(
            "SELECT m.active, m.proof_digest, a.checkpoint, a.checkpoint_revision FROM worker_memberships m"
            " JOIN worker_assignments a ON a.member_id = m.member_id"
        )
        assert membership == (0, digest, "fixture loaded", 1)
