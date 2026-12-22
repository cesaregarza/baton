"""What guarded calls leave behind on each engine, and what a restarted host still refuses.

tests/test_postgres_parity.py compares the answers and refusals of whole surfaces. This holds one short trace to its
exact audit, its stored proof digests, and the access its callers lose while their proofs are still live.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import test_postgres_workspace
from test_postgres_parity import Caller, Scene, installed, route
from test_worker_assignments import provision_arguments, worker_post

from baton import auth, messages
from baton.config import Role

service = test_postgres_workspace.service

MEMBER = "worker:member-measure"  # the role the audit gives the bearer of `provision_arguments`


@pytest.mark.parametrize("engine", ["sqlite", "postgres"])
def test_a_restarted_host_ends_access_and_keeps_secrets_out_of_its_audit_and_store(
    engine: str, request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if engine == "postgres":
        route(monkeypatch, installed(request.getfixturevalue("service")))
    scene = Scene(tmp_path, monkeypatch)
    host, passphrase = scene.host, "synthetic alias secret"
    host.tokens[MEMBER], digest = auth.new_worker_token()
    bound: dict[str, Any] = {}
    post: dict[str, Any] = {"text": "guest evidence", "request_id": messages.new_request_id()}

    async def before(call: Caller) -> None:
        made = await call("planner", "create_conversation", title="Shared", participants=["planner", "worker"])
        bound.update(await call("guest", "claim_alias", name="lane-a", passphrase=passphrase))
        post.update(conversation_id=made["conversation_id"], token=bound["binding_token"])
        await call.refused("forbidden", "worker", "send_message", **post)  # a guest's proof on another login
        assert (await call("guest", "send_message", **post))["created"] is True
        await call("planner", "provision_assignment", **provision_arguments(membership_token_digest=digest))
        await call(MEMBER, "checkpoint_assignment", checkpoint="fixture loaded", expected_checkpoint_revision=0)

    async def after(call: Caller) -> None:
        # The binding is still live, but this host's guests may no longer read the board: not even a retry answers.
        assert (await call("guest", "list_conversations"))["conversations"] == []
        history = {"conversation_id": post["conversation_id"], "token": post["token"]}
        await call.refused("not_a_participant", "guest", "read_history", **history)
        await call.refused("forbidden", "guest", "send_message", **post)

        kept = await call(MEMBER, "read_my_assignment")
        assert (kept["checkpoint"], kept["checkpoint_revision"]) == ("fixture loaded", 1)
        await call.refused("forbidden", "worker", "revoke_assignment", member_id="member-measure")
        await call("planner", "revoke_assignment", member_id="member-measure")
        auth.revoke_token(host.config, "worker")
        for who, tool in ((MEMBER, "read_my_assignment"), ("worker", "read_messages")):
            params = {"name": tool, "arguments": {}}
            ended = await worker_post(call.client, host, host.tokens[who], "tools/call", params)
            assert ended.status_code == 401, (who, ended.text)

    scene.serve(before)
    host.config = replace(host.config, roles={**host.config.roles, "guest": Role(name="guest")})
    scene.serve(after)

    # The audit names every call that reached the guard, in order, and no secret or text.
    audit = host.config.audit_path.read_text()
    lines = [json.loads(line) for line in audit.splitlines()]
    assert [(f"{line['role']} {line['tool']}", line["outcome"]) for line in lines] == [
        ("planner create_conversation", "ok"),
        ("guest claim_alias", "ok"),
        ("worker send_message", "forbidden"),
        ("guest send_message", "ok"),
        ("planner provision_assignment", "ok"),
        (f"{MEMBER} checkpoint_assignment", "ok"),
        ("guest list_conversations", "ok"),
        ("guest read_history", "not_a_participant"),
        ("guest send_message", "forbidden"),
        (f"{MEMBER} read_my_assignment", "ok"),
        ("worker revoke_assignment", "forbidden"),
        ("planner revoke_assignment", "ok"),
    ]
    assert {line["alias_id"] for line in lines if "alias_id" in line} == {bound["alias_id"]}
    for secret in (*host.tokens.values(), bound["binding_token"], passphrase, post["text"]):
        assert secret not in audit

    with scene.connection() as conn:
        [stored] = conn.execute("SELECT sender, alias_id, text FROM posts").fetchall()
        assert tuple(stored) == ("guest", bound["alias_id"], "guest evidence")
        [binding] = conn.execute("SELECT alias_id, digest FROM alias_bindings").fetchall()
        assert tuple(binding) == (bound["alias_id"], auth.token_digest(bound["binding_token"]))
        [membership] = conn.execute("SELECT active, proof_digest FROM worker_memberships").fetchall()
        assert tuple(membership) == (0, digest)
    assert host.config.db_path.exists() == (engine == "sqlite")  # the PostgreSQL host never fell back to a file
