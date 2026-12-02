"""Synthetic MCP scenarios for the goal-scoped worker assignment slice."""

from __future__ import annotations

import json
from dataclasses import replace

import httpx
from conftest import make_config
from test_aliases import dispatch, payload, rpc

from baton import auth
from baton.app import create_app
from baton.config import Assignments, StaticToken
from baton.database.store import connect


def enabled_host(tmp_path):
    host = make_config(
        tmp_path,
        extra='[assignments]\nenabled = true\nissuer_roles = ["planner"]\n',
    )
    return host


def provision_arguments(**overrides):
    values = {
        "goal_id": "goal-synthetic",
        "member_id": "member-measure",
        "assignment_id": "assignment-measure",
        "objective": "Measure the synthetic handoff.",
        "allowed_actions": ["read_assignment", "checkpoint"],
        "intended_deliverable": "A short measurement report.",
        "acceptance_check": "The report names the fixture and observed count.",
        "reviewer": "planner",
        "contact": "planner",
        "request_id": "provision-1",
    }
    values.update(overrides)
    return values


async def call(client, host, name, arguments=None, role="planner"):
    result = await rpc(client, host, "tools/call", {"name": name, "arguments": arguments or {}}, role=role)
    return payload(result)


async def worker_call(client, host, proof, name, arguments=None):
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": name,
            "arguments": arguments or {},
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientInfo": {"name": "worker-test", "version": "1"},
                "io.modelcontextprotocol/clientCapabilities": {},
            },
        },
    }
    response = await client.post(
        host.config.resource_url,
        headers={
            "Authorization": f"Bearer {proof}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "Mcp-Protocol-Version": "2026-07-28",
            "Mcp-Method": "tools/call",
            "Mcp-Name": name,
        },
        content=json.dumps(body).encode("ascii"),
    )
    return payload(response.json())


def test_assignment_tools_are_absent_by_default(host):
    async def scenario(client):
        listed = await rpc(client, host, "tools/list", {}, role="planner")
        names = {tool["name"] for tool in listed["result"]["tools"]}
        assert not names & {"provision_assignment", "read_my_assignment", "checkpoint_assignment"}
        conn = connect(host.config.db_path)
        try:
            assert not conn.table_exists("worker_goals")
        finally:
            conn.close()

    dispatch(host, scenario)


def test_worker_namespace_is_not_a_static_or_seat_credential(host):
    worker, digest = auth.new_worker_token()
    legacy, _ = auth.new_token()
    assert worker.startswith("baton.worker.v1.") and not worker.startswith("baton_")
    assert legacy.startswith("baton_") and not legacy.startswith("baton.worker.v1.")
    assert auth.static_token(host.config, worker) is None
    colliding = replace(
        host.config,
        tokens=(*host.config.tokens, StaticToken("worker-collision", "planner", digest)),
    )
    assert auth.static_token(colliding, worker) is None


def test_issue_read_checkpoint_and_reconnect_with_the_same_proof(tmp_path):
    host = enabled_host(tmp_path)

    async def scenario(client):
        legacy_digest = auth.token_digest(host.tokens["planner"])
        collision = await call(
            client,
            host,
            "provision_assignment",
            provision_arguments(membership_token_digest=legacy_digest),
        )
        assert collision["error"] == "invalid_request"
        proof, digest = auth.new_worker_token()
        issued = await call(client, host, "provision_assignment", provision_arguments(membership_token_digest=digest))
        assert "membership_proof" not in issued
        conn = connect(host.config.db_path)
        try:
            stored = conn.execute(
                "SELECT proof_digest FROM worker_memberships WHERE member_id = ?", ("member-measure",)
            ).one()[0]
            assert stored != proof and proof not in str(conn.execute("SELECT * FROM worker_operations").fetchall())
        finally:
            conn.close()
        refused = await worker_call(client, host, proof, "whoami")
        assert refused == {"error": "forbidden", "detail": "worker credentials may call only assignment tools"}
        first = await worker_call(client, host, proof, "read_my_assignment")
        assert first["assignment_id"] == "assignment-measure"
        assert first["checkpoint"] is None and first["checkpoint_revision"] == 0
        saved = await worker_call(
            client,
            host,
            proof,
            "checkpoint_assignment",
            {
                "checkpoint": "fixture loaded",
                "expected_checkpoint_revision": 0,
                "request_id": "checkpoint-1",
            },
        )
        assert (saved["checkpoint"], saved["checkpoint_revision"]) == ("fixture loaded", 1)
        recovered = await worker_call(client, host, proof, "read_my_assignment")
        assert recovered["assignment_id"] == saved["assignment_id"]
        assert recovered["checkpoint"] == "fixture loaded"

    dispatch(host, scenario)


def test_membership_proofs_are_goal_member_scoped_and_retries_are_idempotent(tmp_path):
    host = enabled_host(tmp_path)

    async def scenario(client):
        first_proof, first_digest = auth.new_worker_token()
        await call(client, host, "provision_assignment", provision_arguments(membership_token_digest=first_digest))
        second_proof, second_digest = auth.new_worker_token()
        await call(
            client,
            host,
            "provision_assignment",
            provision_arguments(
                goal_id="goal-other",
                member_id="member-other",
                assignment_id="assignment-other",
                request_id="provision-2",
                membership_token_digest=second_digest,
            ),
        )
        replay = await call(
            client, host, "provision_assignment", provision_arguments(membership_token_digest=first_digest)
        )
        assert replay["replayed"] is True
        assert await worker_call(client, host, first_proof, "read_my_assignment") != await worker_call(
            client, host, second_proof, "read_my_assignment"
        )
        first_saved = await worker_call(
            client,
            host,
            first_proof,
            "checkpoint_assignment",
            {"checkpoint": "first", "expected_checkpoint_revision": 0, "request_id": "checkpoint-1"},
        )
        second_saved = await worker_call(
            client,
            host,
            second_proof,
            "checkpoint_assignment",
            {"checkpoint": "second", "expected_checkpoint_revision": 0, "request_id": "checkpoint-1"},
        )
        assert (first_saved["checkpoint"], second_saved["checkpoint"]) == ("first", "second")
        conflict = await call(
            client,
            host,
            "provision_assignment",
            provision_arguments(objective="different", request_id="provision-1", membership_token_digest=first_digest),
        )
        assert conflict["error"] == "idempotency_conflict"

    dispatch(host, scenario)


def test_stale_checkpoint_and_feature_rollback_preserve_state(tmp_path):
    host = enabled_host(tmp_path)

    async def scenario(client):
        proof, digest = auth.new_worker_token()
        await call(client, host, "provision_assignment", provision_arguments(membership_token_digest=digest))
        await worker_call(
            client,
            host,
            proof,
            "checkpoint_assignment",
            {"checkpoint": "one", "expected_checkpoint_revision": 0},
        )
        stale = await worker_call(
            client,
            host,
            proof,
            "checkpoint_assignment",
            {"checkpoint": "lost", "expected_checkpoint_revision": 0},
        )
        assert stale["error"] == "stale_revision"
        offline = replace(host.config, assignments=Assignments(enabled=False, issuer_roles=("planner",)))
        off_app = create_app(offline)
        async with off_app.router.lifespan_context(off_app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(off_app), base_url=offline.public_url
            ) as off_client:
                denied = await off_client.post(
                    offline.resource_url,
                    headers={"Authorization": f"Bearer {proof}", "Content-Type": "application/json"},
                    json={},
                )
                assert denied.status_code == 401
        online = replace(host.config, assignments=Assignments(enabled=True, issuer_roles=("planner",)))
        on_app = create_app(online)
        async with on_app.router.lifespan_context(on_app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(on_app), base_url=online.public_url
            ) as on_client:
                recovered = await worker_call(on_client, host, proof, "read_my_assignment")
        assert recovered["checkpoint"] == "one"

    dispatch(host, scenario)


def test_lost_provision_response_recovers_from_a_worker_generated_digest(tmp_path):
    host = enabled_host(tmp_path)
    raw_token, digest = auth.new_worker_token()

    async def scenario(client):
        issued = await call(
            client,
            host,
            "provision_assignment",
            provision_arguments(membership_token_digest=digest),
        )
        assert "membership_proof" not in issued
        replay = await call(
            client,
            host,
            "provision_assignment",
            provision_arguments(membership_token_digest=digest),
        )
        assert replay["replayed"] is True and "membership_proof" not in replay
        recovered = await worker_call(client, host, raw_token, "read_my_assignment")
        assert recovered["assignment_id"] == "assignment-measure"

    dispatch(host, scenario)


def test_read_only_assignment_rejects_checkpoint(tmp_path):
    host = enabled_host(tmp_path)

    async def scenario(client):
        proof, digest = auth.new_worker_token()
        await call(
            client,
            host,
            "provision_assignment",
            provision_arguments(allowed_actions=["read_assignment"], membership_token_digest=digest),
        )
        refused = await worker_call(
            client,
            host,
            proof,
            "checkpoint_assignment",
            {"checkpoint": "should refuse", "expected_checkpoint_revision": 0},
        )
        assert refused == {"error": "forbidden", "detail": "this assignment does not allow checkpoint"}

    dispatch(host, scenario)


def test_unsupported_assignment_capability_is_rejected(tmp_path):
    host = enabled_host(tmp_path)

    async def scenario(client):
        _, digest = auth.new_worker_token()
        refused = await call(
            client,
            host,
            "provision_assignment",
            provision_arguments(allowed_actions=["read_assignment", "send_message"], membership_token_digest=digest),
        )
        assert refused == {
            "error": "invalid_request",
            "detail": "allowed_actions contains an unsupported worker capability",
        }

    dispatch(host, scenario)


def test_configured_core_role_named_worker_can_issue_but_member_bearer_cannot(tmp_path):
    host = make_config(
        tmp_path,
        extra='[assignments]\nenabled = true\nissuer_roles = ["worker"]\n',
    )

    async def scenario(client):
        proof, digest = auth.new_worker_token()
        await call(
            client, host, "provision_assignment", provision_arguments(membership_token_digest=digest), role="worker"
        )
        refused = await worker_call(
            client,
            host,
            proof,
            "provision_assignment",
            provision_arguments(
                goal_id="other",
                member_id="other",
                assignment_id="other",
                request_id="other",
                membership_token_digest=auth.new_worker_token()[1],
            ),
        )
        assert refused == {"error": "forbidden", "detail": "worker credentials may call only assignment tools"}

    dispatch(host, scenario)
