"""Per-call identity on a shared guest login: an enrolled alias's proof makes a call run as its mapped role.

Everything goes through in-process MCP dispatch or `baton.cli.main`, with synthetic roles and tokens.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace

import pytest
from conftest import make_config
from test_aliases import dispatch, payload, rpc
from test_messages import rid

from baton import auth, cli, topics
from baton.app import AUDITED_IDS, guard
from baton.app.tool_policy import BY_NAME
from baton.config.models import Workspace
from baton.database import store

SECRET = "synthetic enrol secret"
OTHER = "synthetic other secret"
ROLES = """
[roles.hilary]
description = "Designs"
job_authority = false
[roles.guest]
description = "Shared login"
can_view_all_conversations = true
[roles.person]
description = "A person"
human = true
[aliases]
max_claims_per_alias_per_hour = 100
"""


def build_host(tmp_path):
    """A host with an agent role to enrol (hilary, no job authority), a shared guest login and a person."""
    made = {role: auth.new_token() for role in ("hilary", "guest", "person")}
    entries = "".join(
        f'[[auth.tokens]]\nname = "{role}-token"\nrole = "{role}"\nsha256 = "{digest}"\n'
        for role, (_, digest) in made.items()
    )
    built = make_config(tmp_path, extra=ROLES + entries)
    built.tokens.update({role: token for role, (token, _) in made.items()})
    built.config_path = tmp_path / "baton.toml"
    return built


@pytest.fixture
def host(tmp_path):
    return build_host(tmp_path)


def owner(host, *argv):
    """Run an owner command; argparse's own exit (an unknown command) counts as its exit code."""
    try:
        return cli.main(["--config", str(host.config_path), *argv])
    except SystemExit as error:
        return error.code


async def call(client, host, name, arguments=None, role="guest"):
    return payload(await rpc(client, host, "tools/call", {"name": name, "arguments": arguments or {}}, role=role))


async def claim(client, host, name="hilary", passphrase=SECRET, role="guest"):
    return await call(client, host, "claim_alias", {"name": name, "passphrase": passphrase}, role=role)


async def enrol(client, host, role="hilary"):
    assert owner(host, "alias", "arm-enrol", role) == 0
    enrolled = await claim(client, host, role, role=role)
    assert enrolled.get("effective_role") == role, enrolled
    return enrolled


def db(host):
    conn = sqlite3.connect(host.config.db_path)
    conn.row_factory = sqlite3.Row
    return conn


def audit(host):
    return [json.loads(line) for line in host.config.audit_path.read_text().splitlines()]


def test_schema_adds_the_enrolment_and_arm_tables(host):
    store.connect(host.config.db_path).close()
    with db(host) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {"alias_arms", "core_enrolment"} <= tables
        assert conn.execute("SELECT version FROM schema_version").fetchone()[0] == store.SCHEMA_VERSION


def test_a_fixed_role_enrols_once_with_an_owner_arm(host):
    async def scenario(client):
        refused = await claim(client, host, role="hilary")
        assert refused.get("error") == "forbidden", "a fixed role can't enrol without an arm"
        enrolled = await enrol(client, host)
        assert enrolled["alias"] == "hilary" and enrolled["binding_token"]
        retried = await claim(client, host, role="hilary")
        assert retried.get("effective_role") == "hilary", "the same passphrase again is a renewal"
        with db(host) as conn:
            verifier = conn.execute("SELECT verifier FROM aliases WHERE name = 'hilary'").fetchone()[0]
        changed = await claim(client, host, passphrase=OTHER, role="hilary")
        assert changed.get("error") == "forbidden"
        with db(host) as conn:
            assert conn.execute("SELECT verifier FROM aliases WHERE name = 'hilary'").fetchone()[0] == verifier
            assert [tuple(row) for row in conn.execute("SELECT role FROM core_enrolment")] == [("hilary",)]
        assert owner(host, "alias", "arm-enrol", "hilary") == 1, "a role enrols once"

    dispatch(host, scenario)


def test_enrolment_names_only_the_credentials_own_role_and_the_arm_is_single_use(host):
    async def scenario(client):
        assert owner(host, "alias", "arm-enrol", "hilary") == 0
        other = await claim(client, host, "planner", role="hilary")
        assert other.get("error") == "forbidden", "an arm for hilary never enrols another name"
        guest = await claim(client, host, "hilary", role="guest")
        assert guest.get("error") == "forbidden", "a guest can't use a role's enrol arm"
        assert (await claim(client, host, role="hilary")).get("effective_role") == "hilary"
        with db(host) as conn:
            assert conn.execute("SELECT COUNT(*) FROM alias_arms").fetchone()[0] == 0

    dispatch(host, scenario)


def test_an_expired_enrol_arm_is_refused(host):
    async def scenario(client):
        assert owner(host, "alias", "arm-enrol", "hilary") == 0
        with db(host) as conn:
            conn.execute("UPDATE alias_arms SET expires_at = expires_at - 901")
        assert (await claim(client, host, role="hilary")).get("error") == "forbidden"

    dispatch(host, scenario)


def test_arm_enrol_refuses_human_guest_and_unknown_roles(host):
    store.connect(host.config.db_path).close()
    for role in ("person", "guest", "nobody"):
        assert owner(host, "alias", "arm-enrol", role) == 1, f"{role}: refused by baton itself, not by argparse"
        with db(host) as conn:
            assert conn.execute("SELECT COUNT(*) FROM alias_arms").fetchone()[0] == 0, role


def test_a_guest_renews_an_enrolled_alias_without_an_arm_and_acts_as_its_role(host):
    async def scenario(client):
        await enrol(client, host)
        renewed = await claim(client, host)
        assert renewed.get("effective_role") == "hilary", "the reserved name renews; it isn't created"
        proof = renewed["binding_token"]
        me = await call(client, host, "whoami", {"token": proof})
        assert (me["role"], me["credential_role"], me["effective_role"]) == ("hilary", "guest", "hilary")
        assert me["agent_kind"] == "persistent"
        assert (me["alias"], me["code"]) == ("hilary", renewed["code"])
        assert "suggested_alias" not in me
        sent = await call(client, host, "send_message", {"to": "hilary", "text": "for hilary"}, role="planner")
        assert sent.get("created") is True
        read = await call(client, host, "read_messages", {"token": proof})
        assert [m["text"] for m in read["messages"]] == ["for hilary"], "the mapped role's own mailbox"
        reply = await call(client, host, "send_message", {"to": "planner", "text": "from hilary", "token": proof})
        assert reply.get("created") is True
        got = await call(client, host, "read_messages", {}, role="planner")
        assert got["messages"][-1]["from_role"] == "hilary"
        assert "alias_id" not in got["messages"][-1] or got["messages"][-1]["alias_id"] is None
        job = await call(client, host, "create_job", {"title": "nope", "token": proof})
        assert job.get("error") == "forbidden", "mapped hilary keeps hilary's job authority, which is false"

    dispatch(host, scenario)


def test_an_unmapped_proof_still_posts_as_a_guest_and_cannot_use_core_tools(host):
    async def scenario(client):
        first = await call(client, host, "whoami")
        suggestion = first["suggested_alias"]
        assert first["alias"] is None and first["code"] is None
        assert (await call(client, host, "alias_exists", {"name": suggestion})) == {"exists": False}
        assert first["agent_kind"] == "ephemeral"
        planner = await call(client, host, "whoami", role="planner")
        assert planner["agent_kind"] == "persistent" and "suggested_alias" not in planner
        assert (await call(client, host, "whoami", role="person"))["agent_kind"] is None
        alias = await claim(client, host, suggestion)
        assert alias.get("effective_role") == "guest"
        me = await call(client, host, "whoami", {"token": alias["binding_token"]})
        assert (me["role"], me["effective_role"], me["alias"]) == ("guest", "guest", suggestion)
        assert me["agent_kind"] == "ephemeral"
        assert "suggested_alias" not in me
        assert alias["binding_token"] not in str(me)
        # The same login can serve an unbound guest between calls by the original guest.
        other = await call(client, host, "whoami")
        assert other["alias"] is None and "suggested_alias" in other
        assert await call(client, host, "whoami", {"token": alias["binding_token"]}) == me
        refused = await call(client, host, "read_messages", {"token": alias["binding_token"]})
        assert refused.get("error") == "forbidden"

    dispatch(host, scenario)


def test_a_bad_token_is_refused_on_every_tool(host):
    async def scenario(client):
        for tool, arguments in (("whoami", {}), ("alias_exists", {"name": "x"}), ("read_messages", {})):
            for proof in ("", "not ascii é", "x" * 257, "unknown-proof"):
                refused = await call(client, host, tool, {**arguments, "token": proof})
                assert refused.get("error") == "forbidden", (tool, proof[:12], refused)
                if proof:
                    assert proof not in host.config.audit_path.read_text(), (tool, proof[:12])

    dispatch(host, scenario)


def test_an_expired_or_replaced_proof_is_refused_even_on_read_only_tools(host):
    async def scenario(client):
        await enrol(client, host)
        proof = (await claim(client, host))["binding_token"]
        with db(host) as conn:
            conn.execute("UPDATE alias_bindings SET expires_at = 1")
        assert (await call(client, host, "whoami", {"token": proof})).get("error") == "forbidden"

    dispatch(host, scenario)


def test_an_explicit_null_token_is_the_same_as_none(host):
    async def scenario(client):
        me = await call(client, host, "whoami", {"token": None})
        assert (me.get("role"), me.get("effective_role"), me.get("alias")) == ("guest", "guest", None)

    dispatch(host, scenario)


@pytest.mark.parametrize("tool,arguments", [("whoami", {}), ("send_message", {"to": "worker", "text": "x"})])
def test_a_token_on_a_fixed_role_credential_is_refused(host, tool, arguments):
    async def scenario(client):
        await enrol(client, host)
        proof = (await claim(client, host))["binding_token"]
        refused = await call(client, host, tool, {**arguments, "token": proof}, role="planner")
        assert refused.get("error") == "forbidden", refused

    dispatch(host, scenario)


def test_tools_take_token_centrally_except_claim_alias(host):
    async def scenario(client):
        listed = (await rpc(client, host, "tools/list", {}))["result"]["tools"]
        schemas = {tool["name"]: tool for tool in listed}
        assert "token" not in schemas["claim_alias"]["inputSchema"]["properties"]
        for name, tool in schemas.items():
            if name != "claim_alias":
                assert "token" in tool["inputSchema"]["properties"], name
                assert "token" not in tool["inputSchema"].get("required", []), name
        assert "core proof" in schemas["read_messages"]["description"]
        assert "core proof" not in schemas["whoami"]["description"]

    dispatch(host, scenario)


def test_audit_lines_carry_both_identities_and_never_the_proof(host):
    async def scenario(client):
        await enrol(client, host)
        renewed = await claim(client, host)
        await call(client, host, "whoami", {"token": renewed["binding_token"]})
        line = audit(host)[-1]
        assert (line["tool"], line["role"], line["credential_role"]) == ("whoami", "hilary", "guest")
        assert line["credential_id"] == "guest-token"
        assert (line["alias_id"], line["alias_code"]) == (renewed["alias_id"], renewed["code"])
        assert renewed["binding_token"] not in host.config.audit_path.read_text()
        assert SECRET not in host.config.audit_path.read_text()

    dispatch(host, scenario)


def test_mapped_calls_use_the_effective_roles_hourly_budget(host, monkeypatch):
    monkeypatch.setattr(guard, "HOURLY_LIMITS", {auth.SCOPE_READ: 3, auth.SCOPE_WRITE: 300})

    async def scenario(client):
        await enrol(client, host)
        proof = (await claim(client, host))["binding_token"]
        for _ in range(2):
            assert "error" not in await call(client, host, "read_messages", {}, role="hilary")
        assert "error" not in await call(client, host, "read_messages", {"token": proof})
        limited = await call(client, host, "read_messages", {"token": proof})
        assert limited.get("error") == "rate_limited", "hilary's own calls and mapped calls share one budget"

    dispatch(host, scenario)


def test_replay_keys_on_the_effective_role_and_rechecks_authorization(host):
    async def scenario(client):
        await enrol(client, host)
        proof = (await claim(client, host))["binding_token"]
        request_id = rid("once")
        body = {"to": "worker", "text": "once", "request_id": request_id}
        first = await call(client, host, "send_message", {**body, "token": proof})
        again = await call(client, host, "send_message", {**body, "token": proof})
        assert first["message_id"] == again["message_id"] and again.get("created") is False
        other = await call(client, host, "send_message", body, role="planner")
        assert other.get("error") == "idempotency_conflict", "another role can't replay hilary's request"
        assert owner(host, "alias", "arm-rekey", "hilary") == 0
        await claim(client, host, passphrase=OTHER)
        stale = await call(client, host, "send_message", {**body, "token": proof})
        assert stale.get("error") == "forbidden", "a stale proof is refused before any cached result"

    dispatch(host, scenario)


def test_a_replayed_conversation_post_rechecks_membership_first(host):
    config = host.config
    planner = replace(config.roles["planner"], can_create_conversations=True, can_manage_participants=True)
    host.config = replace(
        config, conversations=replace(config.conversations, enabled=True), roles={**config.roles, "planner": planner}
    )

    async def scenario(client):
        await enrol(client, host)
        proof = (await claim(client, host))["binding_token"]
        conv = (
            await call(
                client,
                host,
                "create_conversation",
                {"title": "Design", "participants": ["planner", "hilary", "worker"]},
                role="planner",
            )
        )["conversation_id"]
        body = {"conversation_id": conv, "text": "posted", "request_id": rid("member"), "token": proof}
        assert (await call(client, host, "send_message", body)).get("created") is True
        removed = await call(
            client, host, "remove_participant", {"conversation_id": conv, "participant": "hilary"}, role="planner"
        )
        assert "error" not in removed, removed
        replayed = await call(client, host, "send_message", body)
        assert replayed.get("error") == "not_a_participant", "a cached result goes only to a current participant"

    dispatch(host, scenario)


def test_an_inspection_counts_a_mapped_proof_as_its_role_and_rechecks_the_mapping_when_it_writes(host, monkeypatch):
    from baton import conversations

    config = host.config
    planner = replace(config.roles["planner"], can_create_conversations=True)
    host.config = replace(
        config, conversations=replace(config.conversations, enabled=True), roles={**config.roles, "planner": planner}
    )

    def kept():
        with db(host) as conn:
            return [tuple(row) for row in conn.execute("SELECT kind, inspector FROM post_inspections")]

    async def scenario(client):
        await enrol(client, host)
        proof = (await claim(client, host))["binding_token"]
        board = {"title": "Design", "participants": ["planner", "hilary", "worker"]}
        made = await call(client, host, "create_conversation", board, role="planner")
        lead = {"conversation_id": made["conversation_id"], "text": "Which mirror?", "resolution": "open"}
        opened = (await call(client, host, "send_message", lead, role="planner"))["message_id"]
        chosen = {"message_id": opened, "resolution_seen": opened}
        with monkeypatch.context() as patch:
            # The tool body asks this after the guard has resolved the binding and before it opens the database.
            patch.setattr(conversations, "require_enabled", lambda config: owner(host, "alias", "unmap", "hilary"))
            unmapped = await call(client, host, "inspect_open_post", {**chosen, "token": proof})
        assert unmapped.get("error") == "forbidden" and kept() == [], unmapped
        assert owner(host, "alias", "map", "hilary", "hilary") == 0
        proof = (await claim(client, host))["binding_token"]
        mapped = await call(client, host, "inspect_open_post", {**chosen, "token": proof})
        assert mapped["post"]["message_id"] == opened, mapped
        own = await call(client, host, "inspect_open_post", chosen, role="hilary")
        assert own["observation_id"] == mapped["observation_id"], "the mapped alias and the role are one inspector"
        assert kept() == [("role", "hilary")]

    dispatch(host, scenario)


def test_reserved_names_are_still_refused_to_new_guest_aliases(host):
    async def scenario(client):
        assert (await claim(client, host, "hilary")).get("error") == "forbidden"
        assert (await claim(client, host, "p1anner")).get("error") == "forbidden"

    dispatch(host, scenario)


def test_unmap_ends_mapped_proofs_and_the_alias_renews_as_a_guest(host):
    async def scenario(client):
        await enrol(client, host)
        proof = (await claim(client, host))["binding_token"]
        assert owner(host, "alias", "unmap", "hilary") == 0
        assert (await call(client, host, "whoami", {"token": proof})).get("error") == "forbidden"
        renewed = await claim(client, host)
        assert renewed.get("effective_role") == "guest", "after unmap the reserved alias renews as guest continuity"
        with db(host) as conn:
            assert conn.execute("SELECT COUNT(*) FROM alias_roles").fetchone()[0] == 0
            assert conn.execute("SELECT unmapped_at FROM core_enrolment WHERE role = 'hilary'").fetchone()[0]

    dispatch(host, scenario)


def test_a_binding_cannot_follow_a_role_reconfigured_for_a_person(host):
    proof = None

    async def before(client):
        nonlocal proof
        proof = (await enrol(client, host))["binding_token"]

    async def resume(client):
        assert (await call(client, host, "whoami", {"token": proof}))["error"] == "forbidden"
        assert (await claim(client, host))["error"] == "forbidden"
        assert (await call(client, host, "whoami", role="hilary"))["agent_kind"] is None

    dispatch(host, before)
    human = replace(host.config.roles["hilary"], human=True)
    host.config = replace(host.config, roles={**host.config.roles, "hilary": human})
    dispatch(host, resume)


def test_map_restores_an_enrolled_role_and_remapping_ends_every_affected_proof(host):
    async def scenario(client):
        await enrol(client, host)
        assert owner(host, "alias", "unmap", "hilary") == 0
        guest_proof = (await claim(client, host))["binding_token"]
        assert owner(host, "alias", "map", "hilary", "hilary") == 0
        assert (await call(client, host, "whoami", {"token": guest_proof})).get("error") == "forbidden", (
            "an old guest proof is never silently upgraded"
        )
        mapped = (await claim(client, host))["binding_token"]
        other = await claim(client, host, "lane-m")
        assert owner(host, "alias", "map", "lane-m", "hilary") == 0
        for stale in (mapped, other["binding_token"]):
            assert (await call(client, host, "whoami", {"token": stale})).get("error") == "forbidden"
        for name, role, kind in (("lane-m", "hilary", "persistent"), ("hilary", "guest", "ephemeral")):
            renewed = await claim(client, host, name)
            assert renewed["effective_role"] == role
            me = await call(client, host, "whoami", {"token": renewed["binding_token"]})
            assert (me["alias"], me["effective_role"], me["agent_kind"]) == (name, role, kind)

    dispatch(host, scenario)


@pytest.mark.parametrize("role", ["planner", "person", "nobody"])
def test_map_works_only_for_an_enrolled_role(host, role):
    async def scenario(client):
        await claim(client, host, "lane-n")
        assert owner(host, "alias", "map", "lane-n", role) == 1
        with db(host) as conn:
            assert conn.execute("SELECT COUNT(*) FROM alias_roles").fetchone()[0] == 0

    dispatch(host, scenario)


def test_mapped_posts_use_the_roles_budget_not_the_guest_post_caps(host):
    config = host.config
    host.config = replace(
        config, aliases=replace(config.aliases, max_posts_per_alias_per_hour=1, max_posts_per_credential_per_hour=1)
    )

    async def scenario(client):
        await enrol(client, host)
        proof = (await claim(client, host))["binding_token"]
        for text in ("one", "two"):
            sent = await call(client, host, "send_message", {"to": "worker", "text": text, "token": proof})
            assert sent.get("created") is True, sent
        with db(host) as conn:
            assert conn.execute("SELECT COUNT(*) FROM alias_posts").fetchone()[0] == 0

    dispatch(host, scenario)


def test_a_token_on_claim_alias_is_refused_and_redacted(host):
    async def scenario(client):
        proof = "synthetic-claim-token-value"
        refused = await rpc(
            client,
            host,
            "tools/call",
            {"name": "claim_alias", "arguments": {"name": "lane-t", "passphrase": SECRET, "token": proof}},
        )
        assert payload(refused).get("error") == "invalid_request", refused
        assert proof not in json.dumps(refused) and SECRET not in json.dumps(refused)
        assert proof not in host.config.audit_path.read_text()
        with db(host) as conn:
            assert conn.execute("SELECT COUNT(*) FROM aliases").fetchone()[0] == 0
        assert (await call(client, host, "claim_alias", {"name": "lane-t", "passphrase": SECRET, "token": None})).get(
            "effective_role"
        ) == "guest", "null is the same as omitted"

    dispatch(host, scenario)


def test_a_refused_author_field_never_writes_the_token_to_audit(host):
    async def scenario(client):
        proof = (await claim(client, host, "lane-a"))["binding_token"]
        refused = await rpc(
            client,
            host,
            "tools/call",
            {"name": "read_messages", "arguments": {"token": proof, "from_role": "synthetic", "request_id": proof}},
        )
        assert payload(refused).get("error") == "forbidden_field"
        assert proof not in host.config.audit_path.read_text()

    dispatch(host, scenario)


def every_tool(host):
    """Turn on every switch that registers a tool, so tools/list is the whole public surface."""
    config = host.config
    workspace = Workspace("home", config.data_dir.parent)
    host.config = replace(
        config,
        workspace=workspace,
        data_dir=workspace.data_dir,
        roles={**config.roles, "planner": replace(config.roles["planner"], can_create_workspaces=True)},
        conversations=replace(config.conversations, enabled=True),
        search=replace(config.search, enabled=True),
        wiki=replace(config.wiki, enabled=True),
        for_you=replace(config.for_you, enabled=True),
        assignments=replace(config.assignments, enabled=True, result_review=True, peer_questions=True),
    )


def test_a_token_in_an_audited_id_is_never_written_when_token_is_omitted(host):
    """Nothing marks the secret when `token` is left out, so the line writes an id only in its own grammar.

    An author field's refusal audits the arguments as sent, before any schema, so it reaches every audited argument
    of every tool. The calls after those pass the schema and are audited by the guard, refused or not.
    """
    every_tool(host)
    job, sent = "job_0123456789abcdef", rid("kept")

    async def scenario(client):
        proof = (await claim(client, host, "lane-a"))["binding_token"]
        listed = (await rpc(client, host, "tools/list", {}))["result"]["tools"]
        assert {tool["name"] for tool in listed} == set(BY_NAME), "a public tool this host does not register"
        calls = [
            (tool["name"], field, {"from_role": "synthetic"})
            for tool in listed
            for field in tool["inputSchema"]["properties"]
            if field in AUDITED_IDS
        ]
        assert {field for _, field, _ in calls} == set(AUDITED_IDS), "an audited id no listed tool takes"
        # Assignments, results, peer questions and the For You read included: every group has such a tool.
        assert {BY_NAME[name].group for name, _, _ in calls} == {policy.group for policy in BY_NAME.values()}
        calls += [
            ("send_message", "to", {"text": "x", "request_id": sent}),
            ("send_message", "request_id", {"to": "worker", "text": "x"}),
            ("create_job", "request_id", {"title": "t"}),
            ("get_job", "job_id", {}),
            ("move_job", "to_state", {"job_id": job, "expected_revision": 1}),
        ]
        for role in ("guest", "planner"):
            for name, field, rest in calls:
                before = len(audit(host))
                await call(client, host, name, {**rest, field: proof}, role=role)
                assert proof not in host.config.audit_path.read_text(), (role, name, field)
                written = audit(host)[before:]
                assert [line["tool"] for line in written] == [name], (role, name, field, written)
                # The guard names no id for a guest's send or a refused inspection, and a topic tool's own topic is
                # written by the topic rule, which leaves a malformed path out. Every other id is marked.
                unnamed = (
                    (name == "send_message" and role == "guest")
                    or name == "inspect_open_post"
                    or (field == "topic" and name in topics.AUDIT_TOOLS)
                )
                named = written[0].get(field, "left out")
                assert named == ("left out" if unnamed else "<invalid>"), (role, name, field, written)
        # Well-formed ids beside the refused one are written as they always were.
        kept = [line for line in audit(host) if line["role"] == "planner" and line["outcome"] != "forbidden_field"]
        assert [line["request_id"] for line in kept if line.get("to") == "<invalid>"] == [sent]
        moved = next(line for line in kept if line.get("to_state") == "<invalid>")
        assert (moved["job_id"], moved["expected_revision"]) == (job, 1)

    dispatch(host, scenario)


def test_an_audit_line_names_an_id_only_in_the_grammar_of_its_field_and_tool(host):
    """Each value is sent beside an author field, so the line is written from the arguments as sent.

    A request id is written by its tool's grammar: the id a bridge makes for a reconciliation, the timestamped form
    for a send or a move, and that form or a short printable label for the tools that take any text. A label, or a
    timestamped id's suffix, holds no run longer than a UUID's, so a token is never written: alone, behind a prefix
    or as a suffix. Any other id is written in its own form.
    """
    every_tool(host)
    secret = "Zx9" * 14 + "Q"  # synthetic, never issued: 43 characters, as long as a binding token
    grant = "tgk_" + secret  # synthetic: 47 characters, the shape of a grant key
    uuid, longest = "123e4567-e89b-42d3-a456-426614174000", "ab." * 21 + "a"  # 36 characters, and 64
    stamped, made = rid("kept-1"), rid("0123456789ab")
    kept = [
        ("ask_assignment_peer", "request_id", "alpha-ask"),
        ("submit_assignment_result", "request_id", "audit-submit"),
        ("edit_wiki", "request_id", "req-0a1b2c3d"),
        ("edit_reference", "request_id", "null"),
        ("edit_reference", "request_id", '{"a": 1}'),
        *(("create_job", "request_id", good) for good in (uuid, "caf\u00e9", "x" * 36, longest)),
        *(("create_topic", "request_id", good) for good in (stamped, rid(uuid))),
        *(("send_message", "request_id", good) for good in (stamped, rid(uuid))),
        ("move_job", "request_id", rid("s" * 36)),
        ("reconcile_send", "request_id", made),
        ("send_message", "to", "worker"),
        ("create_workspace", "workspace", "research-2"),
        ("send_message", "reply_to", "msg_0123456789abcdef"),
        ("read_history", "conversation_id", "conv_0123456789abcdef"),
        ("add_participant", "participant", "worker"),
        ("get_job", "job_id", "job_0123456789abcdef"),
        ("move_job", "to_state", "working"),
        ("move_job", "expected_revision", 3),
        ("edit_wiki", "expected_revision", 0),
        ("search", "topic", "baton/dev"),
        ("read_graph", "snapshot_id", "art_0123456789abcdef"),
        ("read_graph_strand", "strand_id", "S1"),
        ("read_graph_statement", "statement_id", "1-2"),
    ]
    marked = [
        *(("create_job", "request_id", bad) for bad in (secret, grant, "label-" + secret, "label:" + grant)),
        *(("create_job", "request_id", bad) for bad in (rid(secret), rid(grant), rid("x." + secret))),
        *(("send_message", "request_id", bad) for bad in (rid(secret), rid(grant), rid("x." + secret))),
        *(("create_job", "request_id", bad) for bad in ("x" * 37, longest + "b")),
        ("move_job", "request_id", rid("s" * 37)),
        *(("send_message", "request_id", bad) for bad in ("alpha-ask", uuid)),
        ("move_job", "request_id", "alpha-ask"),
        *(("reconcile_send", "request_id", bad) for bad in (stamped, uuid, rid(uuid))),
        *(("create_job", "request_id", bad) for bad in ("", " padded", "padded ", "line\nbreak")),
        *(("create_job", "request_id", bad) for bad in ("\ud800", "caf\u00e9\u202e")),
        *(("create_job", "request_id", bad) for bad in (7, True, ["alpha-ask"], {"a": 1})),
        ("send_message", "to", "Not A Role"),
        ("create_workspace", "workspace", "../other"),
        ("send_message", "reply_to", "msg_0123456789ABCDEF"),
        ("read_history", "conversation_id", "conv_1"),
        ("add_participant", "participant", ["worker"]),
        ("get_job", "job_id", "job_" + "g" * 16),
        ("move_job", "to_state", "nope"),
        *(("move_job", "expected_revision", bad) for bad in (-1, "1", True)),
        ("search", "topic", "Not/A/Topic"),
        ("read_graph", "snapshot_id", "art_1"),
        ("read_graph_strand", "strand_id", "S0"),
        ("read_graph_statement", "statement_id", "1-0"),
    ]

    async def scenario(client):
        await call(client, host, "whoami", role="planner")  # the first call makes the audit log
        cases = [(*case, case[2]) for case in kept] + [(*case, "<invalid>") for case in marked]
        for name, field, value, written in cases:
            before = len(audit(host))
            await call(client, host, name, {"from_role": "synthetic", field: value}, role="planner")
            lines = audit(host)[before:]
            assert [(line["tool"], line["outcome"]) for line in lines] == [(name, "forbidden_field")], (name, lines)
            assert field in lines[0] and lines[0][field] == written, (name, field, value, lines)
            assert type(lines[0][field]) is type(written), (name, field, value, lines)
        assert secret not in host.config.audit_path.read_text()

    dispatch(host, scenario)


def test_bind_events_rechecks_the_mapping_inside_its_transaction(host):

    from baton import aliases
    from baton.errors import Forbidden

    async def scenario(client):
        await enrol(client, host)
        proof = (await claim(client, host))["binding_token"]
        with db(host) as conn:
            resolved = aliases.resolve_binding(conn, proof)
        assert resolved["effective_role"] == "hilary"
        assert owner(host, "alias", "unmap", "hilary") == 0
        conn = store.connect(host.config.db_path)
        try:
            with pytest.raises(Forbidden):
                aliases.bind_events(conn, {"kind": "oauth", "grant": "synthetic-grant"}, resolved)
            assert conn.execute("SELECT COUNT(*) FROM events_targets").fetchone()[0] == 0
        finally:
            conn.close()

    dispatch(host, scenario)


class Interleaved:
    """A connection that runs `between` right after the first query that reads alias_bindings, its rows already
    read. Resolution must answer from one consistent read, so a change landing there can't mix two states."""

    def __init__(self, conn, between):
        self._conn, self._between = conn, between

    def execute(self, sql, *args):
        cursor = self._conn.execute(sql, *args)
        if "alias_bindings" not in sql or self._between is None:
            return cursor
        rows = Rows(cursor.fetchall())
        between, self._between = self._between, None
        between()
        return rows


class Rows(list):
    def fetchone(self):
        return self[0] if self else None


def resolve_while(host, proof, between):

    from baton import aliases

    conn = store.connect(host.config.db_path)
    try:
        return aliases.resolve_binding(Interleaved(conn, between), proof)
    finally:
        conn.close()


def test_a_map_landing_mid_resolution_never_upgrades_a_guest_proof(host):
    async def scenario(client):
        await enrol(client, host)
        guest = (await claim(client, host, "lane-m"))["binding_token"]
        resolved = resolve_while(host, guest, lambda: owner(host, "alias", "map", "lane-m", "hilary"))
        assert resolved["effective_role"] == "guest", "resolved from the state in which the proof was live"

    dispatch(host, scenario)


def test_an_unmap_landing_mid_resolution_never_downgrades_a_mapped_proof(host):
    async def scenario(client):
        await enrol(client, host)
        mapped = (await claim(client, host))["binding_token"]
        resolved = resolve_while(host, mapped, lambda: owner(host, "alias", "unmap", "hilary"))
        assert resolved["effective_role"] == "hilary", "resolved from the state in which the proof was live"

    dispatch(host, scenario)


def test_each_guard_phase_closes_its_own_connection_even_on_database_failure(host, monkeypatch):
    from sqlalchemy.exc import ResourceClosedError

    from baton import aliases

    opened = []
    connect = store.connect

    def track(path):
        conn = connect(path)
        opened.append(conn)
        return conn

    def fail(conn, *_):
        assert conn is opened[-1]
        raise sqlite3.OperationalError("synthetic failure")

    monkeypatch.setattr(store, "connect", track)
    monkeypatch.setattr(aliases, "resolve_binding", fail)
    monkeypatch.setattr(aliases, "admit_post", fail)
    check = guard.Guard(host.config)
    context = {"credential_role": "guest", "identity": {"alias_id": "synthetic"}}
    for count, phase in enumerate(
        (lambda: check._resolve(context, SECRET), lambda: check._admit_post(None, context)), 1
    ):
        with pytest.raises(sqlite3.OperationalError, match="synthetic failure"):
            phase()
        assert len(opened) == count
        with pytest.raises(ResourceClosedError, match="closed"):
            opened[-1].execute("SELECT 1")
