"""Synthetic MCP scenarios for the goal-scoped worker assignment slice."""

from __future__ import annotations

import base64
import json
from dataclasses import replace

import httpx
from conftest import make_config
from test_aliases import dispatch, payload, rpc

from baton import auth
from baton.app import create_app
from baton.config import Assignments, Role, StaticToken
from baton.database.store import connect
from baton.integrations import openai_mcp_events


def enabled_host(tmp_path):
    host = make_config(
        tmp_path,
        extra='[assignments]\nenabled = true\nissuer_roles = ["planner"]\n',
    )
    return host


def with_guest(host):
    token, digest = auth.new_token()
    host.tokens["guest"] = token
    host.config = replace(
        host.config,
        roles={**host.config.roles, "guest": Role(name="guest")},
        tokens=(*host.config.tokens, StaticToken("guest-test", "guest", digest)),
    )
    return host


def provision_arguments(**overrides):
    values = {
        "goal_id": "goal-synthetic",
        "member_id": "member-measure",
        "assignment_id": "assignment-measure",
        "objective": "Measure the synthetic handoff.",
        "allowed_actions": ["checkpoint"],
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
    response = await worker_rpc(client, host, proof, "tools/call", {"name": name, "arguments": arguments or {}})
    if "error" in response:
        return {"error": "forbidden", "detail": response["error"]["message"]}
    return payload(response)


async def worker_rpc(client, host, proof, method, params=None):
    return (await worker_post(client, host, proof, method, params)).json()


async def worker_post(client, host, proof, method, params=None):
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": method,
        "params": {
            **(params or {}),
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientInfo": {"name": "worker-test", "version": "1"},
                "io.modelcontextprotocol/clientCapabilities": {},
            },
        },
    }
    return await client.post(
        host.config.resource_url,
        headers={
            "Authorization": f"Bearer {proof}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "Mcp-Protocol-Version": "2026-07-28",
            "Mcp-Method": method,
            **({"Mcp-Name": params["name"]} if method == "tools/call" else {}),
        },
        content=json.dumps(body).encode("ascii"),
    )


async def provision_member(client, host, member_id):
    """Provision one more member of the synthetic goal and return its worker bearer."""
    proof, digest = auth.new_worker_token()
    issued = await call(
        client,
        host,
        "provision_assignment",
        provision_arguments(
            member_id=member_id,
            assignment_id=f"assignment-{member_id}",
            request_id=f"provision-{member_id}",
            membership_token_digest=digest,
        ),
    )
    assert issued["member_id"] == member_id, issued
    return proof


async def revoke(client, host, member_id, *, role="planner", **arguments):
    params = {"name": "revoke_assignment", "arguments": {"member_id": member_id, **arguments}}
    response = await rpc(client, host, "tools/call", params, role=role)
    # Baton's refusals are ordinary results; an MCP error result here means the tool is missing.
    assert not response["result"].get("isError"), response
    return payload(response)


async def assert_refused_on_both_tools(client, host, proof):
    for name, arguments in (
        ("read_my_assignment", {}),
        ("checkpoint_assignment", {"checkpoint": "after revocation", "expected_checkpoint_revision": 0}),
    ):
        response = await worker_post(client, host, proof, "tools/call", {"name": name, "arguments": arguments})
        assert response.status_code == 401, (name, response.text)


def test_assignment_tools_are_absent_by_default(host):
    async def scenario(client):
        listed = await rpc(client, host, "tools/list", {}, role="planner")
        names = {tool["name"] for tool in listed["result"]["tools"]}
        assert not names & {"provision_assignment", "revoke_assignment", "read_my_assignment", "checkpoint_assignment"}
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
        principal = auth.worker_token(host.config, proof)
        assert principal is not None
        assert principal.subject == "worker:member-measure"
        assert auth.role_of(principal) not in host.config.roles
        conn = connect(host.config.db_path)
        try:
            stored = conn.execute(
                "SELECT proof_digest FROM worker_memberships WHERE member_id = ?", ("member-measure",)
            ).one()[0]
            assert stored != proof and proof not in str(conn.execute("SELECT * FROM worker_operations").fetchall())
        finally:
            conn.close()
        refused = await worker_call(client, host, proof, "whoami")
        assert refused == {
            "error": "forbidden",
            "detail": "worker credentials may only call read_my_assignment or checkpoint_assignment",
        }
        listed = await worker_rpc(client, host, proof, "tools/list", {})
        assert {tool["name"] for tool in listed["result"]["tools"]} == {
            "read_my_assignment",
            "checkpoint_assignment",
        }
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
        duplicate = await call(
            client,
            host,
            "provision_assignment",
            provision_arguments(
                goal_id="goal-duplicate",
                member_id="member-duplicate",
                assignment_id="assignment-duplicate",
                request_id="provision-duplicate",
                membership_token_digest=first_digest,
            ),
        )
        assert duplicate == {"error": "invalid_request", "detail": "membership token digest is already assigned"}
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
            provision_arguments(allowed_actions=[], membership_token_digest=digest),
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
            provision_arguments(allowed_actions=["send_message"], membership_token_digest=digest),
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
        assert refused == {
            "error": "forbidden",
            "detail": "worker credentials may only call read_my_assignment or checkpoint_assignment",
        }

    dispatch(host, scenario)


def test_worker_protocol_denies_mcp_events_without_changing_event_state(tmp_path):
    host = enabled_host(tmp_path)
    events = openai_mcp_events.McpEvents(
        host.config,
        openai_mcp_events.Settings(callback_prefixes=("https://callback.test/hooks/",)),
    )

    async def scenario(client):
        proof, digest = auth.new_worker_token()
        await call(client, host, "provision_assignment", provision_arguments(membership_token_digest=digest))
        core_events = await rpc(client, host, "events/list", {}, role="planner")
        assert core_events["result"]["events"]
        secret = "whsec_" + base64.b64encode(b"synthetic-worker-event-secret-32bytes!!").decode()
        with events._state() as state:
            state["subscriptions"]["core-fixture"] = {
                "id": "core-fixture",
                "role": "planner",
                "owner": "planner",
                "grant": None,
                "authority": {"kind": "token", "name": "planner"},
                "url": "https://callback.test/hooks/core",
                "secret": secret,
                "previous_secrets": [],
                "rotated_at": None,
                "expires_at": 4102444800,
                "active": True,
            }
        state_path = host.config.data_dir / openai_mcp_events.STATE_FILE
        before_state = state_path.read_bytes()
        conn = connect(host.config.db_path)
        try:
            before_events = {
                table: conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                for table in ("events_rotations", "events_outcomes", "events_receipts")
            }
        finally:
            conn.close()
        discovered = await worker_rpc(client, host, proof, "server/discover", {})
        assert "events" not in discovered["result"]["capabilities"]
        methods = {
            "events/list": {},
            "events/subscribe": {
                "name": openai_mcp_events.EVENT_NAME,
                "arguments": {},
                "delivery": {
                    "mode": "webhook",
                    "url": "https://callback.test/hooks/a",
                    "secret": secret,
                },
                "cursor": None,
            },
            "events/unsubscribe": {
                "name": openai_mcp_events.EVENT_NAME,
                "arguments": {},
                "delivery": {"url": "https://callback.test/hooks/a"},
            },
        }
        for method, params in methods.items():
            refused = await worker_rpc(client, host, proof, method, params)
            assert refused["error"] == {
                "code": -32600,
                "message": "worker credentials may only use assignment MCP methods",
            }
        conn = connect(host.config.db_path)
        try:
            after_events = {
                table: conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                for table in ("events_rotations", "events_outcomes", "events_receipts")
            }
        finally:
            conn.close()
        assert after_events == before_events
        assert state_path.read_bytes() == before_state

    dispatch(host, scenario, {"openai_mcp_events": events})


def test_revoked_bearer_is_refused_from_its_next_request_while_other_members_keep_working(tmp_path):
    host = enabled_host(tmp_path)

    async def scenario(client):
        revoked = await provision_member(client, host, "member-measure")
        kept = await provision_member(client, host, "member-review")
        assert (await worker_call(client, host, revoked, "read_my_assignment"))["member_id"] == "member-measure"
        result = await revoke(client, host, "member-measure", request_id="revoke-1")
        assert result == {
            "goal_id": "goal-synthetic",
            "member_id": "member-measure",
            "active": False,
            "replayed": False,
        }
        await assert_refused_on_both_tools(client, host, revoked)
        saved = await worker_call(
            client,
            host,
            kept,
            "checkpoint_assignment",
            {"checkpoint": "still working", "expected_checkpoint_revision": 0},
        )
        assert (saved["member_id"], saved["checkpoint"]) == ("member-review", "still working")

    dispatch(host, scenario)


def test_revoking_a_member_again_returns_the_same_result(tmp_path):
    host = enabled_host(tmp_path)

    async def scenario(client):
        await provision_member(client, host, "member-measure")
        kept = await provision_member(client, host, "member-review")
        first = await revoke(client, host, "member-measure", request_id="revoke-1")
        assert (first["active"], first["replayed"]) == (False, False)
        again = await revoke(client, host, "member-measure", request_id="revoke-2")
        assert again == first
        assert await revoke(client, host, "member-measure") == first
        replay = await revoke(client, host, "member-measure", request_id="revoke-1")
        assert replay == {**first, "replayed": True}
        reused = await revoke(client, host, "member-review", request_id="revoke-1")
        assert reused["error"] == "idempotency_conflict"
        unknown = await revoke(client, host, "member-missing")
        assert unknown == {
            "error": "invalid_request",
            "detail": "no worker membership is named 'member-missing'; nothing was revoked",
        }
        assert (await worker_call(client, host, kept, "read_my_assignment"))["member_id"] == "member-review"

    dispatch(host, scenario)


def test_guests_and_roles_that_are_not_issuers_cannot_revoke(tmp_path):
    host = with_guest(enabled_host(tmp_path))

    async def scenario(client):
        proof = await provision_member(client, host, "member-measure")
        guest = await revoke(client, host, "member-measure", role="guest")
        assert guest == {"error": "forbidden", "detail": "guest may not call revoke_assignment"}
        non_issuer = await revoke(client, host, "member-measure", role="worker")
        assert non_issuer == {"error": "forbidden", "detail": "this role may not revoke worker memberships"}
        assert (await worker_call(client, host, proof, "read_my_assignment"))["member_id"] == "member-measure"

    dispatch(host, scenario)


def test_the_audit_line_names_only_a_member_the_call_resolved(tmp_path):
    host = with_guest(enabled_host(tmp_path))

    async def scenario(client):
        await provision_member(client, host, "member-measure")
        assert (await revoke(client, host, "member-measure", request_id="revoke-1"))["replayed"] is False
        assert (await revoke(client, host, "member-measure", request_id="revoke-1"))["replayed"] is True
        # Each refusal is audited, but its member_id is only what the caller sent, so the line must leave it out.
        for role, sent in (
            ("guest", "unresolved-from-a-guest"),
            ("worker", "unresolved-from-a-non-issuer"),
            ("planner", "unresolved-unknown-member"),
            ("planner", " unresolved-malformed-member"),
        ):
            assert "error" in await revoke(client, host, sent, role=role)

    dispatch(host, scenario)
    text = host.config.audit_path.read_text()
    lines = [json.loads(line) for line in text.split("\n") if line]
    revocations = [
        (line["role"], line["outcome"], line.get("member_id")) for line in lines if line["tool"] == "revoke_assignment"
    ]
    assert revocations == [
        ("planner", "ok", "member-measure"),
        ("planner", "ok", "member-measure"),
        ("guest", "forbidden", None),
        ("worker", "forbidden", None),
        ("planner", "invalid_request", None),
        ("planner", "invalid_request", None),
    ]
    assert all(line["at"] for line in lines)
    assert "unresolved" not in text
    [provision] = [line for line in lines if line["tool"] == "provision_assignment"]
    assert "member_id" not in provision


def test_revocation_survives_turning_the_feature_off_and_on(tmp_path):
    host = enabled_host(tmp_path)
    bearers = {}

    async def revoke_one(client):
        bearers["revoked"] = await provision_member(client, host, "member-measure")
        bearers["kept"] = await provision_member(client, host, "member-review")
        assert (await revoke(client, host, "member-measure"))["active"] is False

    async def both_refused_while_off(client):
        for proof in bearers.values():
            await assert_refused_on_both_tools(client, host, proof)

    async def only_the_revoked_bearer_stays_refused(client):
        await assert_refused_on_both_tools(client, host, bearers["revoked"])
        assert (await worker_call(client, host, bearers["kept"], "read_my_assignment"))["member_id"] == "member-review"

    dispatch(host, revoke_one)
    # Each dispatch starts a fresh app on the current flag, as a restart does.
    host.config = replace(host.config, assignments=Assignments(enabled=False, issuer_roles=("planner",)))
    dispatch(host, both_refused_while_off)
    host.config = replace(host.config, assignments=Assignments(enabled=True, issuer_roles=("planner",)))
    dispatch(host, only_the_revoked_bearer_stays_refused)
