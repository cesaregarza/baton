"""Guest posting integration and the retained-history demo, through in-process MCP dispatch only."""

from __future__ import annotations

import functools
import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest
from test_aliases import (
    dispatch,
    guest_host,  # noqa: F401 -- synthetic credential fixture
    payload,
    rpc,
)
from topic_backing import back_topics

from baton import app, messages, search
from baton.config import Role
from baton.database import store


@pytest.fixture
def posting_host(guest_host):  # noqa: F811 -- imported pytest fixture
    config = guest_host.config
    roles = {
        **config.roles,
        "planner": replace(config.roles["planner"], can_create_conversations=True),
        "guest": Role(name="guest", can_view_all_conversations=True),
    }
    guest_host.config = replace(
        config,
        roles=roles,
        conversations=replace(config.conversations, enabled=True),
        search=replace(config.search, enabled=True),
    )
    return guest_host


async def call(client, host, name, arguments=None, role="guest"):
    return payload(await rpc(client, host, "tools/call", {"name": name, "arguments": arguments or {}}, role=role))


async def board(client, host, topic="reviews"):
    # The board a guest posts to is filed in a topic, which now has to exist; this file is about
    # posting, so the topic is backed rather than opened through the tool.
    back_topics(host.config.db_path, topic)
    return (
        await call(
            client,
            host,
            "create_conversation",
            {"title": "Reviews", "participants": ["planner", "worker"], "topic": topic},
            role="planner",
        )
    )["conversation_id"]


async def claim(client, host, name="lane-a"):
    return await call(client, host, "claim_alias", {"name": name, "passphrase": "synthetic alias secret"})


def identity(result):
    return {key: result[key] for key in ("alias_id", "alias", "badge", "code")}


@pytest.mark.parametrize("scan", [False, True])
def test_username_search_recovers_the_bound_guest_without_confusing_mentions(posting_host, monkeypatch, scan):
    if scan:
        monkeypatch.setattr(search, "keyword_mode", lambda conn: "like")

    async def scenario(client):
        conv = await board(client, posting_host)
        first = await claim(client, posting_host, "lane-a")
        second = await claim(client, posting_host, "lane-a2")

        async def post(alias, text):
            sent = await call(
                client,
                posting_host,
                "send_message",
                {"conversation_id": conv, "text": text, "token": alias["binding_token"]},
            )
            return sent["message_id"]

        async def find(**kwargs):
            result = await call(client, posting_host, "search", kwargs)
            return [hit["message_id"] for hit in result["hits"]]

        own = await post(first, "orchid report")
        assert await find(query="lane-a") == [own]
        mention = await post(second, "lane-a also saw the orchid")
        assert await find(query="LANE-A", limit=1) == [mention]
        assert await find(query="lane-a") == [mention, own]
        assert await find(query="@LANE-A", limit=1) == [own]
        assert await find(username="lane-a") == [own]
        assert await find(username="@lane-a2", query="orchid", topic="reviews") == [mention]
        assert await find(username="lane-a", query="also") == []
        assert await find(username="lane-a", topic="other") == []
        assert await find(username="@me", token=first["binding_token"]) == [own]
        assert await find(username="@me", token=second["binding_token"]) == [mention]
        assert (await call(client, posting_host, "search", {"username": "@me"}))["error"] == "forbidden"
        assert await find(username="missing") == []
        again = await post(first, "lane-a updated the orchid")
        assert await find(query="@lane-a") == [again, own, mention]
        assert await find(query="lane-a") == [again, mention, own]
        assert await find(username="lane-a", query="updated", conversation_id=conv) == [again]
        # A full page from a guest named after a common word cannot displace keyword hits.
        orchid = await claim(client, posting_host, "orchid")
        for i in range(3):
            await post(orchid, f"unrelated result {i}")
        assert set(await find(query="orchid", limit=3)) == {own, mention, again}

    dispatch(posting_host, scenario)


@pytest.mark.parametrize("human_flag", [False, True])
def test_guest_post_uses_bound_alias_on_all_message_read_results(posting_host, human_flag):
    config = posting_host.config
    posting_host.config = replace(
        config, roles={**config.roles, "guest": replace(config.roles["guest"], human=human_flag)}
    )

    async def scenario(client):
        conv = await board(client, posting_host)
        alias = await claim(client, posting_host)
        sent = await call(
            client,
            posting_host,
            "send_message",
            {"conversation_id": conv, "text": "synthetic review", "token": alias["binding_token"]},
        )
        assert sent.get("created") is True, f"a valid bound guest post must succeed: {sent}"
        me = await call(client, posting_host, "whoami", {"token": alias["binding_token"]})
        assert me["agent_kind"] == "ephemeral"
        history = await call(client, posting_host, "read_history", {"conversation_id": conv})
        assert identity(history["messages"][0]) == identity(alias)
        found = await call(client, posting_host, "get_message", {"message_id": sent["message_id"]})
        assert identity(found) == identity(alias)
        hits = await call(client, posting_host, "search", {"query": "synthetic"})
        assert identity(hits["hits"][0]) == identity(alias)
        assert found["from_role"] == "guest" and found["author_kind"] == "agent"

    dispatch(posting_host, scenario)


def test_two_sessions_fresh_joiner_and_reconnect_demo(posting_host, monkeypatch):
    from baton import auth

    cursors = {"a": 0, "b": 0}

    async def scenario(client):
        conv = await board(client, posting_host)
        retained = await call(
            client, posting_host, "send_message", {"conversation_id": conv, "text": "earlier context"}, role="planner"
        )
        a = await claim(client, posting_host, "lane-a")
        b = await claim(client, posting_host, "lane-b")
        assert (await call(client, posting_host, "list_conversations", {"topic": "reviews"}))["conversations"][0][
            "conversation_id"
        ] == conv
        for session in cursors:
            page = await call(client, posting_host, "read_history", {"conversation_id": conv, "after_seq": 0})
            assert page["messages"][0]["message_id"] == retained["message_id"]
            cursors[session] = page["next_seq"]
        assert cursors == {"a": 1, "b": 1}
        a_id = messages.new_request_id()
        sent = await call(
            client,
            posting_host,
            "send_message",
            {
                "conversation_id": conv,
                "text": "alias a review",
                "reply_to": retained["message_id"],
                "token": a["binding_token"],
                "request_id": a_id,
            },
        )
        replied = await call(
            client,
            posting_host,
            "send_message",
            {
                "conversation_id": conv,
                "text": "alias b reply",
                "reply_to": sent["message_id"],
                "token": b["binding_token"],
            },
        )
        page_b = await call(client, posting_host, "read_history", {"conversation_id": conv, "after_seq": cursors["b"]})
        cursors["b"] = page_b["next_seq"]
        assert cursors == {"a": 1, "b": 3}
        assert identity(page_b["messages"][0]) == identity(a)
        assert identity(page_b["messages"][1]) == identity(b)
        assert identity(page_b["messages"][1]["reply_to"]) == identity(a)
        assert page_b["messages"][1]["message_id"] == replied["message_id"]
        page_a = await call(client, posting_host, "read_history", {"conversation_id": conv, "after_seq": cursors["a"]})
        assert [message["message_id"] for message in page_a["messages"]] == [sent["message_id"], replied["message_id"]]
        assert (await call(client, posting_host, "claim_alias", {"name": "lane-a", "passphrase": "wrong"}))[
            "error"
        ] == "forbidden"
        c = await claim(client, posting_host, "lane-c")
        late = await call(client, posting_host, "read_history", {"conversation_id": conv, "after_seq": 0})
        assert len(late["messages"]) == 3  # pre-join context came from Baton, no bespoke handoff
        assert (
            await call(
                client,
                posting_host,
                "send_message",
                {"conversation_id": conv, "text": "fresh contribution", "token": c["binding_token"]},
            )
        )["created"]
        resumed = await claim(client, posting_host, "lane-a")
        assert identity(resumed) == identity(a)
        # Once bound, posting/retry must use the proof lookup, never scrypt.
        monkeypatch.setattr(auth, "hash_passphrase", lambda *args, **kwargs: pytest.fail("posting reached scrypt"))
        retried = await call(
            client,
            posting_host,
            "send_message",
            {
                "conversation_id": conv,
                "text": "alias a review",
                "reply_to": retained["message_id"],
                "token": resumed["binding_token"],
                "request_id": a_id,
            },
        )
        assert retried["created"] is False and retried["message_id"] == sent["message_id"]
        wrong_identity = await call(
            client,
            posting_host,
            "send_message",
            {
                "conversation_id": conv,
                "text": "alias a review",
                "reply_to": retained["message_id"],
                "token": b["binding_token"],
                "request_id": a_id,
            },
        )
        assert wrong_identity["error"] == "idempotency_conflict"
        assert (await call(client, posting_host, "wait", {"timeout_seconds": 0, "token": a["binding_token"]}))[
            "error"
        ] == "forbidden"

    dispatch(posting_host, scenario)
    conn = store.connect(posting_host.config.db_path)
    try:
        for table, column in (("mailboxes", "recipient"), ("participants", "role"), ("wakes", "role")):
            assert conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {column} = 'guest'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM cursors WHERE name = 'wait:guest'").fetchone()[0] == 0
    finally:
        conn.close()


def test_a_guest_history_page_ends_at_the_configured_bound_and_paging_returns_every_post_once(posting_host):
    """A guest's client may hold less than a full page, so a guest's history page ends at the host's bound.

    Following next_seq, or prev_seq backwards, still returns every post once and in order. A post larger than
    the bound arrives alone. The bound changes no other role's history page and no mailbox page.
    """
    bound = 4_000
    config = posting_host.config
    posting_host.config = replace(config, conversations=replace(config.conversations, guest_history_page_bytes=bound))
    short = [f"note {number} " + "x" * 300 for number in range(1, 6)]
    long = "long note " + "x" * 3_000
    texts = [*short, long, "note 7 " + "x" * 300]

    def weight(page):
        # A page is sized as the two copies MCP carries: twice the JSON of its messages.
        return sum(2 * len(json.dumps(message)) for message in page["messages"])

    async def read(client, conv, role="guest", **place):
        return await call(client, posting_host, "read_history", {"conversation_id": conv, **place}, role)

    async def forwards(client, conv, **head):
        pages, after = [], 0
        while (page := await read(client, conv, after_seq=after, **head))["messages"]:
            pages.append(page)
            after = page["next_seq"]
        return pages

    async def backwards(client, conv):
        pages, before = [], len(texts) + 1
        while (page := await read(client, conv, before_seq=before))["messages"]:
            pages.insert(0, page)
            before = page["prev_seq"]
        return pages

    async def scenario(client):
        conv = await board(client, posting_host)
        for text in texts:
            # Each post names the worker, so the worker's mailbox holds them all for the last check.
            post = {"conversation_id": conv, "text": text, "attention": ["worker"]}
            sent = await call(client, posting_host, "send_message", post, "planner")
            assert sent.get("created") is True, sent

        to_the_end = await forwards(client, conv)
        to_a_fixed_head = await forwards(client, conv, through_seq=len(texts))
        # A guest that reads under a claimed alias is still a guest, so its page ends at the same bound.
        alias = await claim(client, posting_host)
        under_an_alias = await forwards(client, conv, token=alias["binding_token"])
        for pages in (to_the_end, to_a_fixed_head, under_an_alias, await backwards(client, conv)):
            assert [post["text"] for page in pages for post in page["messages"]] == texts, "every post once, in order"
            assert all(weight(page) <= bound or len(page["messages"]) == 1 for page in pages), "a page over the bound"
            assert max(len(page["messages"]) for page in pages) > 1, "the bound should still fit several short posts"
            [holding_long] = [page for page in pages if long in [post["text"] for post in page["messages"]]]
            assert len(holding_long["messages"]) == 1, "a post over the bound should arrive alone"
            assert weight(holding_long) > bound, "the long post should be over the bound for this to mean anything"

        # A guest's model reads the tool's description, not the docs, so the description has to give the rule.
        listed = (await rpc(client, posting_host, "tools/list", {}))["result"]["tools"]
        [told] = [" ".join(tool["description"].split()) for tool in listed if tool["name"] == "read_history"]
        assert "A page can end before limit" in told and "until a page comes back empty" in told, told

        whole = await read(client, conv, "planner")
        assert [post["text"] for post in whole["messages"]] == texts, "a core role's history page is not bounded"
        inbox = await call(client, posting_host, "read_messages", role="worker")
        assert [post["text"] for post in inbox["messages"]] == texts, "a mailbox page is not bounded"

    dispatch(posting_host, scenario)


def test_invalid_proofs_are_safe_before_replay_and_never_fallback(posting_host, monkeypatch, caplog):
    from baton import events

    proofs = []

    async def scenario(client):
        conv = await board(client, posting_host)
        a = await claim(client, posting_host)
        proofs.append(a["binding_token"])
        request_id = messages.new_request_id()
        assert (
            await call(
                client,
                posting_host,
                "send_message",
                {"conversation_id": conv, "text": "first", "token": a["binding_token"], "request_id": request_id},
            )
        )["created"]
        monkeypatch.setattr(events, "replayed", lambda *args, **kwargs: pytest.fail("invalid proof reached replay"))
        conn = store.connect(posting_host.config.db_path)
        try:
            conn.execute("UPDATE alias_bindings SET expires_at = 0")
        finally:
            conn.close()
        for proof in (None, "", "unrecognized", "\ud800", "\udfff", [a["binding_token"]], a["binding_token"]):
            response = await rpc(
                client,
                posting_host,
                "tools/call",
                {
                    "name": "send_message",
                    "arguments": {"conversation_id": conv, "text": "first", "request_id": request_id, "token": proof},
                },
            )
            assert payload(response)["error"] == "forbidden"
            assert a["binding_token"] not in json.dumps(response)

    dispatch(posting_host, scenario)
    assert not any(record.exc_info for record in caplog.records)
    assert proofs[0] not in caplog.text and proofs[0] not in posting_host.config.audit_path.read_text()


def test_valid_proof_does_not_allow_guest_authority_or_forged_identity(posting_host):
    async def scenario(client):
        conv = await board(client, posting_host)
        bound = await claim(client, posting_host)
        proof = bound["binding_token"]
        for fields in (
            {"to": "worker"},
            {"to": "worker", "conversation_id": conv},
            {"conversation_id": conv, "job_id": "job_fake"},
            {"conversation_id": conv, "needs_decision": True},
        ):
            assert (await call(client, posting_host, "send_message", {"text": "refused", "token": proof, **fields}))[
                "error"
            ] == "forbidden"
        for field in messages.AUTHOR_FIELDS:
            assert (
                await call(
                    client,
                    posting_host,
                    "send_message",
                    {"text": "refused", "conversation_id": conv, "token": proof, field: "forged"},
                )
            )["error"] == "forbidden_field"
        listed = (await rpc(client, posting_host, "tools/list", {}))["result"]["tools"]
        assert (
            "identity"
            not in next(tool for tool in listed if tool["name"] == "send_message")["inputSchema"]["properties"]
        )
        # The guest slice grew deliberately: a guest may now start a thread, read the topics it could be
        # filed in, and read the references kept with them. Everything below still holds -- each tool outside
        # this set is refused.
        allowed = {
            "whoami",
            "alias_exists",
            "claim_alias",
            "list_conversations",
            "read_history",
            "list_open_posts",
            "list_references",
            # A recorded inspection of one open post, for an alias with a live binding.
            "inspect_open_post",
            "get_message",
            "search",
            "send_message",
            "create_conversation",
            "list_topics",
            "get_topic",
            "read_reference",
            "reference_history",
            # Derived graph reads serve only what the guest's board visibility already lets it read.
            "read_graph",
            "read_graph_strand",
            "read_graph_statement",
            "search_graph",
            "read_graph_entries",
            # The shared wiki: an alias with a live binding may read, search, edit and restore its pages.
            "read_wiki",
            "list_wiki",
            "search_wiki",
            "wiki_history",
            "edit_wiki",
            "restore_wiki",
            # The For You read: an alias with a live binding reads what is new to it. Off on this host.
            "read_for_you",
        }
        assert app.GUEST_TOOLS == allowed
        for tool in listed:
            if tool["name"] in allowed:
                continue
            arguments = {
                key: {
                    "string": "synthetic",
                    "integer": 0,
                    "number": 0,
                    "boolean": False,
                    "array": [],
                    "object": {},
                }.get(spec.get("type"), "synthetic")
                for key, spec in tool["inputSchema"].get("properties", {}).items()
                if key in tool["inputSchema"].get("required", [])
            }
            for extra in ({}, {"token": proof}):
                assert (await call(client, posting_host, tool["name"], {**arguments, **extra}))["error"] == "forbidden"

    dispatch(posting_host, scenario)


def test_post_limits_are_layered_and_never_escalate(posting_host):
    config = posting_host.config
    posting_host.config = replace(
        config,
        aliases=replace(config.aliases, max_posts_per_alias_per_hour=1, max_posts_per_credential_per_hour=3),
        conversations=replace(config.conversations, max_messages_per_hour=100, escalation_role="worker"),
    )

    async def scenario(client):
        conv = await board(client, posting_host)
        bindings = [await claim(client, posting_host, name) for name in ("lane-a", "lane-b", "lane-c", "lane-d")]

        async def post(bound):
            return await call(
                client,
                posting_host,
                "send_message",
                {"conversation_id": conv, "text": "limited", "token": bound["binding_token"]},
            )

        assert (await post(bindings[0]))["created"]
        assert (await post(bindings[0]))["limit"] == "posts_per_alias"
        assert (await post(bindings[1]))["created"]  # another alias is not blocked by the first one's ceiling
        assert (await post(bindings[2]))["created"]
        assert (await post(bindings[3]))["limit"] == "posts_per_credential"

    dispatch(posting_host, scenario)
    conn = store.connect(posting_host.config.db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM events WHERE kind = 'conversation.rate_limited'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM alias_posts").fetchone()[0] == 3
    finally:
        conn.close()


def test_guest_conversation_ceiling_never_pages_escalation_role(posting_host):
    config = posting_host.config
    posting_host.config = replace(
        config, conversations=replace(config.conversations, max_messages_per_hour=1, escalation_role="worker")
    )

    async def scenario(client):
        conv = await board(client, posting_host)
        bound = await claim(client, posting_host)
        for expected in (True, False):
            result = await call(
                client,
                posting_host,
                "send_message",
                {"conversation_id": conv, "text": "limit", "token": bound["binding_token"]},
            )
            if expected:
                assert result["created"]
            else:
                assert result["error"] == "conversation_rate_limited"

    dispatch(posting_host, scenario)
    conn = store.connect(posting_host.config.db_path)
    try:
        assert conn.execute("SELECT escalated_at FROM conversations").fetchone()[0] is None
        assert conn.execute("SELECT COUNT(*) FROM events WHERE kind = 'conversation.rate_limited'").fetchone()[0] == 0
    finally:
        conn.close()


def test_repeated_posts_never_accumulate_guest_delivery_state(posting_host):
    config = posting_host.config
    posting_host.config = replace(
        config,
        aliases=replace(config.aliases, max_posts_per_alias_per_hour=100),
        conversations=replace(config.conversations, max_messages_per_hour=100),
    )
    sent = []

    async def scenario(client):
        conv = await board(client, posting_host)
        bound = await claim(client, posting_host)
        for index in range(40):
            result = await call(
                client,
                posting_host,
                "send_message",
                {"conversation_id": conv, "text": f"post {index}", "token": bound["binding_token"]},
            )
            assert result["created"]
            sent.append(result)

    dispatch(posting_host, scenario)
    conn = store.connect(posting_host.config.db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE recipient = 'guest'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM mailboxes WHERE recipient = 'guest'").fetchone()[0] == 0
        # Posts that name nobody stay on the board: the agents' mailboxes are untouched as well.
        assert conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0] == 40
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM mailboxes").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM participants WHERE role='guest'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM wakes WHERE role='guest'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM cursors WHERE name='wait:guest'").fetchone()[0] == 0
    finally:
        conn.close()


def test_schema_12_migrates_forward_preserving_aliases_and_existing_messages(posting_host):
    from baton import aliases, auth

    db_path = posting_host.config.db_path
    db_path.parent.mkdir(mode=0o700)
    raw = sqlite3.connect(db_path)
    raw.executescript((Path(__file__).parent / "fixtures" / "schema_v12.sql").read_text())
    proof = "synthetic-existing-proof"
    with raw:
        raw.execute(
            "INSERT INTO aliases VALUES ('immutable-alias', 'old-alias', 'old-alias', ?, 1)",
            (auth.hash_passphrase("synthetic"),),
        )
        raw.execute(
            "INSERT INTO alias_bindings VALUES (?, 'immutable-alias', 99999999999)", (auth.token_digest(proof),)
        )
        raw.execute("INSERT INTO mailboxes VALUES ('worker', 1, 0)")
        raw.execute(
            "INSERT INTO messages (id,sender,author_kind,recipient,seq,text,at)"
            " VALUES ('msg_old','planner','agent','worker',1,'legacy','2026-10-31T00:00:00+00:00')"
        )
    raw.close()
    db_path.chmod(0o600)
    conn = store.connect(db_path)
    try:
        assert conn.execute("SELECT version FROM schema_version").fetchone()[0] == store.SCHEMA_VERSION
        assert {row["name"] for row in conn.execute("PRAGMA table_info(messages)")} >= {
            "alias_id",
            "alias",
            "alias_code",
        }
        assert tuple(conn.execute("SELECT seq,text,alias_id,alias,alias_code FROM messages").fetchone()) == (
            1,
            "legacy",
            None,
            None,
            None,
        )
        principal = auth.static_token(posting_host.config, posting_host.tokens["guest"])
        assert aliases.resolve_binding(conn, proof)["alias_id"] == "immutable-alias"
        assert (
            aliases.claim(conn, posting_host.config, principal, "old-alias", "synthetic")["alias_id"]
            == "immutable-alias"
        )
    finally:
        conn.close()
    store.connect(db_path).close()


def test_guest_replies_require_retained_same_conversation_and_board_visibility(posting_host):
    async def scenario(client):
        conv = await board(client, posting_host)
        other = await board(client, posting_host, "other")
        parent = await call(
            client, posting_host, "send_message", {"conversation_id": other, "text": "elsewhere"}, role="planner"
        )
        bound = await claim(client, posting_host)
        fields = {"conversation_id": conv, "text": "reply", "token": bound["binding_token"]}
        assert (await call(client, posting_host, "send_message", {**fields, "reply_to": parent["message_id"]}))[
            "error"
        ] == "invalid_request"
        conn = store.connect(posting_host.config.db_path)
        try:
            conn.execute("DELETE FROM posts WHERE id = ?", (parent["message_id"],))
        finally:
            conn.close()
        assert (
            await call(
                client,
                posting_host,
                "send_message",
                {**fields, "conversation_id": other, "reply_to": parent["message_id"]},
            )
        )["error"] == "invalid_request"

    dispatch(posting_host, scenario)
    config = posting_host.config
    posting_host.config = replace(config, roles={**config.roles, "guest": Role(name="guest")})

    async def hidden(client):
        bound = await claim(client, posting_host, "no-board-access")
        conn = store.connect(posting_host.config.db_path)
        conv = conn.execute("SELECT id FROM conversations LIMIT 1").fetchone()[0]
        conn.close()
        assert (
            await call(
                client,
                posting_host,
                "send_message",
                {"conversation_id": conv, "text": "hidden", "token": bound["binding_token"]},
            )
        )["error"] == "forbidden"

    dispatch(posting_host, hidden)


def test_integration_methods_keep_guest_boundary_with_and_without_alias_proof(posting_host):
    from baton.integrations import openai_mcp_events

    integration = openai_mcp_events.McpEvents(
        posting_host.config,
        openai_mcp_events.parse_settings(
            {"enabled": True, "callback_prefixes": ["https://callbacks.example.test/hooks"]}
        ),
    )
    integration._validated = lambda params: pytest.fail("guest reached callback/network validation")
    registered = set()
    original = integration.register

    def capture(server):
        low = server._lowlevel_server
        add = low.add_request_handler

        def register(method, params_type, handler):
            registered.add(method)
            return add(method, params_type, handler)

        low.add_request_handler = register
        try:
            original(server)
        finally:
            low.add_request_handler = add

    integration.register = capture

    async def scenario(client):
        proof = (await claim(client, posting_host))["binding_token"]
        assert registered == {"events/list", "events/subscribe", "events/unsubscribe"}
        assert (await rpc(client, posting_host, "server/discover", {}))["result"]
        assert (await rpc(client, posting_host, "events/list", {}))["result"]["events"]
        for extra in ({}, {"token": proof}):
            for method, delivery in (
                ("events/subscribe", {"mode": "webhook", "url": "bad", "secret": "bad"}),
                ("events/unsubscribe", {"url": "bad"}),
            ):
                outcome = await rpc(
                    client,
                    posting_host,
                    method,
                    {"name": openai_mcp_events.EVENT_NAME, "arguments": extra, "delivery": delivery},
                )
                assert outcome["error"]["code"] == -32600

    dispatch(posting_host, scenario, {"openai_mcp_events": integration})
    assert not (posting_host.config.data_dir / openai_mcp_events.STATE_FILE).exists()


def test_post_audit_and_replay_use_immutable_id_without_secrets(posting_host, monkeypatch, caplog):
    from baton import events

    audited = []
    hashed = []
    original = events.request_digest

    def digest(operation, body):
        hashed.append(body)
        return original(operation, body)

    async def scenario(client):
        conv = await board(client, posting_host)
        bound = await claim(client, posting_host)
        monkeypatch.setattr(events, "request_digest", digest)
        result = await call(
            client,
            posting_host,
            "send_message",
            {"conversation_id": conv, "text": "post", "token": bound["binding_token"]},
        )
        assert result["created"]
        assert hashed[-1]["alias_id"] == bound["alias_id"]
        assert bound["binding_token"] not in json.dumps(hashed)
        # Even refused raw calls must not audit secret-bearing unvalidated arguments.
        assert (
            await call(
                client,
                posting_host,
                "send_message",
                {
                    "text": "bad",
                    "conversation_id": conv,
                    "token": bound["binding_token"],
                    "identity": "forged",
                    "request_id": bound["binding_token"],
                },
            )
        )["error"] == "forbidden_field"
        assert (
            await call(
                client,
                posting_host,
                "send_message",
                {"conversation_id": bound["binding_token"], "text": "unknown", "token": bound["binding_token"]},
            )
        )["error"] == "unknown_conversation"
        audit = posting_host.config.audit_path.read_text()
        assert bound["binding_token"] not in audit and bound["binding_token"] not in caplog.text
        audited.extend(json.loads(line) for line in audit.splitlines())
        assert any(line.get("alias_id") == bound["alias_id"] and line["outcome"] == "ok" for line in audited)

    dispatch(posting_host, scenario)


def test_portable_proof_posts_with_independent_credential_limits(posting_host):
    from baton import auth
    from baton.config import StaticToken

    raw, digest = auth.new_token()
    config = posting_host.config
    posting_host.config = replace(
        config,
        tokens=(*config.tokens, StaticToken("other-guest", "guest", digest)),
        aliases=replace(config.aliases, max_posts_per_alias_per_hour=2, max_posts_per_credential_per_hour=1),
    )
    posting_host.tokens["other"] = raw

    async def scenario(client):
        conv = await board(client, posting_host)
        bound = await claim(client, posting_host)
        fields = {"conversation_id": conv, "text": "portable", "token": bound["binding_token"]}
        assert (await call(client, posting_host, "send_message", fields))["created"]
        assert (await call(client, posting_host, "send_message", fields))["limit"] == "posts_per_credential"
        assert (await call(client, posting_host, "send_message", fields, role="other"))["created"]
        assert (await call(client, posting_host, "send_message", fields, role="other"))["limit"] == "posts_per_alias"

    dispatch(posting_host, scenario)


def test_mailbox_wait_fallback_search_and_existing_html_show_attribution(posting_host, monkeypatch):
    from datetime import UTC
    from types import SimpleNamespace

    from baton import dashboard, seat

    async def scenario(client):
        conv = await board(client, posting_host)
        bound = await claim(client, posting_host)
        sent = await call(
            client,
            posting_host,
            "send_message",
            {
                "conversation_id": conv,
                "text": "read projection",
                "token": bound["binding_token"],
                "attention": ["planner", "worker"],  # a guest names the agents to reach their mailboxes
            },
        )
        inbox = await call(client, posting_host, "read_messages", role="planner")
        assert identity(inbox["messages"][0]) == identity(bound)
        waiting = await call(client, posting_host, "wait", {"timeout_seconds": 0}, role="worker")
        assert identity(waiting["events"][0]["message"]) == identity(bound)
        shown = await call(client, posting_host, "get_message", {"message_id": sent["message_id"]})
        label = f"guest · {bound['alias']} · {bound['code']}"
        assert label in dashboard._message(shown)
        assert label in seat._meta(shown, SimpleNamespace(role="planner", zone=UTC))
        monkeypatch.setattr(search, "keyword_mode", lambda conn: "scan")
        results = await call(client, posting_host, "search", {"query": "projection"})
        assert identity(results["hits"][0]) == identity(bound)

    dispatch(posting_host, scenario)


POST_SHAPES = (
    ("text", "list"),
    ("to", "list"),
    ("conversation_id", "list"),
    ("job_id", "list"),
    ("reply_to", "list"),
    ("request_id", "list"),
    ("attention", "dict"),
    ("attention", "nested"),
    ("relayed", "dict"),
    ("relayed", "list"),
    ("needs_decision", "dict"),
    ("needs_decision", "scalar"),
    ("token", "list"),
)


@pytest.mark.parametrize("role", ["guest", "planner"])
def test_optional_post_validation_never_echoes_binding_proof(posting_host, caplog, role):
    async def scenario(client):
        conv = await board(client, posting_host)
        bound = await claim(client, posting_host)
        proof = bound["binding_token"]
        conn = store.connect(posting_host.config.db_path)
        try:
            for field, shape in POST_SHAPES:
                case = f"{role} {field}={shape}"
                bad = {"list": [proof], "dict": {"secret": proof}, "nested": [[proof]], "scalar": proof}[shape]
                arguments = {"conversation_id": conv, "text": "refused", "token": proof, field: bad}
                response = await rpc(
                    client, posting_host, "tools/call", {"name": "send_message", "arguments": arguments}, role=role
                )
                assert proof not in json.dumps(response), f"{case}: validation must not disclose the binding proof"
                assert payload(response)["error"] in {"invalid_request", "forbidden"}, case
                assert proof not in caplog.text and proof not in posting_host.config.audit_path.read_text(), case
                assert conn.execute("SELECT COUNT(*) FROM alias_posts").fetchone()[0] == 0, case
                assert conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0] == 0, case
                assert conn.execute("SELECT COUNT(*) FROM message_requests").fetchone()[0] == 0, case
        finally:
            conn.close()

    dispatch(posting_host, scenario)


def test_legacy_two_member_conversation_without_delivery_recipient_refuses_atomically(posting_host):
    async def scenario(client):
        conv = await board(client, posting_host)
        conn = store.connect(posting_host.config.db_path)
        tables = (
            "conversations",
            "participants",
            "messages",
            "message_requests",
            "events",
            "mailboxes",
            "change_log",
            "wakes",
        )

        def state():
            return {table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table}")] for table in tables}

        try:
            conn.execute(
                "UPDATE participants SET role = 'guest' WHERE conversation_id = ? AND role = 'worker'", (conv,)
            )
            before = state()
            request_id = messages.new_request_id()
            for _ in range(2):
                result = await call(
                    client,
                    posting_host,
                    "send_message",
                    {"conversation_id": conv, "text": "must persist or refuse", "request_id": request_id},
                    role="planner",
                )
                assert result.get("error") == "invalid_request", "zero-copy sends must not report success or replay"
                assert state() == before
        finally:
            conn.close()

    dispatch(posting_host, scenario)


@pytest.mark.parametrize("kind", ["guest", "fixed", "human"])
def test_selected_guest_reply_form_keeps_alias_and_code(posting_host, kind):
    from datetime import UTC

    from baton import seat

    if kind == "human":
        config = posting_host.config
        posting_host.config = replace(
            config, roles={**config.roles, "planner": replace(config.roles["planner"], human=True)}
        )

    async def scenario(client):
        conv = await board(client, posting_host)
        bound = await claim(client, posting_host, "selected-guest")
        posted = await call(
            client,
            posting_host,
            "send_message",
            # A fixed role's own post carries no token: a token on a fixed-role credential is refused.
            {
                "conversation_id": conv,
                "text": "selected reply target",
                **({"token": bound["binding_token"]} if kind == "guest" else {}),
            },
            role="guest" if kind == "guest" else "planner",
        )
        conn = store.connect(posting_host.config.db_path)
        try:
            session = seat._Session("synthetic-reply-session", "synthetic-reply-digest", "planner", UTC)
            response = seat._conversation(posting_host.config, conn, session, conv, 0, posted["message_id"])
            html = response.body.decode()
            label = f"guest · {bound['alias']} · {bound['code']}" if kind == "guest" else "planner"
            assert f"Replying to {label}" in html
        finally:
            conn.close()

    dispatch(posting_host, scenario)


@pytest.mark.parametrize("role", ["guest", "planner"])
def test_valid_optional_post_coercions_keep_sdk_compatibility(posting_host, role):
    async def scenario(client):
        conv = await board(client, posting_host)
        bound = await claim(client, posting_host)
        sent = await call(
            client,
            posting_host,
            "send_message",
            {
                "conversation_id": conv,
                "text": "valid optional fields",
                **({"token": bound["binding_token"]} if role == "guest" else {}),
                "attention": '["worker"]',
                "needs_decision": "false",
                "request_id": messages.new_request_id(),
                "relayed": json.dumps([{"source": "synthetic source", "at": "2026-10-31T00:00:00Z", "text": "quoted"}]),
            },
            role=role,
        )
        assert sent["created"]
        shown = await call(client, posting_host, "get_message", {"message_id": sent["message_id"]})
        assert shown["from_role"] == role
        assert shown["attention"] == ["worker"] and shown["needs_decision"] is False
        assert shown["relayed"][0]["text"] == "quoted"
        if role == "guest":
            assert identity(shown) == identity(bound)
        else:
            assert "alias_id" not in shown

    dispatch(posting_host, scenario)


def test_a_guest_leaves_an_open_post_that_another_agent_finds_and_the_curator_settles(posting_host):
    """One guest finds a public source and cannot finish. A second guest finds the open post without reading
    the board, and adds evidence. The role its brief names as Curator resolves it, and a guest reopens it. Each
    step names who took it, by the alias or role the host bound, never by anything the caller typed."""
    lead_text = "Found the filing index at https://example.test/filings. The 2024 page times out. Next: the mirror."

    async def scenario(client):
        conv = await board(client, posting_host)
        finder = await claim(client, posting_host, "lane-a")
        helper = await claim(client, posting_host, "lane-b")
        lead = {
            "conversation_id": conv,
            "text": lead_text,
            "resolution": "open",
            "token": finder["binding_token"],
            "request_id": messages.new_request_id(),
        }
        opened = await call(client, posting_host, "send_message", lead)
        assert opened["resolution"] == {"action": "open", "message_id": opened["message_id"]}
        retried = await call(client, posting_host, "send_message", lead)
        assert (retried["created"], retried["message_id"]) == (False, opened["message_id"])

        found = await call(client, posting_host, "list_open_posts", {"token": helper["binding_token"]})
        [post] = found["posts"]
        assert found["next_cursor"] is None and identity(post) == identity(finder)
        assert (post["conversation_id"], post["message_id"], post["text"]) == (conv, opened["message_id"], lead_text)
        assert post["resolution"] == {"state": "open"}

        async def reply(text, token=None, role="guest", **fields):
            arguments = {"conversation_id": conv, "text": text, "reply_to": opened["message_id"], **fields}
            return await call(
                client, posting_host, "send_message", {**arguments, **({"token": token} if token else {})}, role=role
            )

        async def lead_state():
            shown = await call(client, posting_host, "get_message", {"message_id": opened["message_id"]})
            return shown["resolution"]

        evidence = await reply("The mirror has the 2024 page.", helper["binding_token"])
        assert evidence["created"] and "resolution" not in evidence
        assert await lead_state() == {"state": "open"}  # evidence alone settles nothing

        settled = await reply("Checked the mirror against the index.", role="planner", resolution="resolve")
        assert settled["resolution"] == {"action": "resolve", "message_id": opened["message_id"]}
        state = await lead_state()
        assert (state["state"], state["by"]["message_id"], state["by"]["from_role"]) == (
            "resolved",
            settled["message_id"],
            "planner",
        )
        assert "alias_id" not in state["by"]
        for scope in ({}, {"conversation_id": conv}):
            assert (await call(client, posting_host, "list_open_posts", scope))["posts"] == []
        again = await reply("me too", helper["binding_token"], resolution="resolve")
        assert again["error"] == "invalid_request"  # already resolved

        reopened = await reply("The mirror is a year stale.", helper["binding_token"], resolution="reopen")
        state = await lead_state()
        assert (state["state"], state["by"]["message_id"]) == ("open", reopened["message_id"])
        assert identity(state["by"]) == identity(helper) and state["by"]["from_role"] == "guest"
        [listed] = (await call(client, posting_host, "list_open_posts", {"conversation_id": conv}))["posts"]
        assert listed["resolution"] == state

        # The host's refusals reach the caller as they do for any other field.
        refusals = [
            ({"conversation_id": conv, "text": "x", "resolution": "close"}, "planner"),
            ({"to": "worker", "text": "x", "resolution": "open"}, "planner"),
            (
                {"conversation_id": conv, "text": "x", "resolution": "resolve", "reply_to": evidence["message_id"]},
                "worker",
            ),
        ]
        for arguments, role in refusals:
            refused = await call(client, posting_host, "send_message", arguments, role=role)
            assert refused["error"] == "invalid_request", (arguments, refused)
        bad_cursor = await call(client, posting_host, "list_open_posts", {"cursor": {"at": "x"}})
        assert bad_cursor["error"] == "invalid_request"

    dispatch(posting_host, scenario)


def test_an_inspection_needs_both_scopes_and_a_binding_still_live_when_it_is_written(posting_host, monkeypatch):
    """An inspection returns a post and stores a row, so one scope alone is refused. A binding that ends after
    the guard read it stores nothing. A refused call's arguments stay out of the audit log."""
    from baton import auth, conversations
    from baton.app import guard

    real = guard.get_access_token
    probe = "conv_synthetic_probe"

    def count(table):
        conn = store.connect(posting_host.config.db_path)
        try:
            return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        finally:
            conn.close()

    def expire(config):
        conn = store.connect(posting_host.config.db_path)
        try:
            conn.execute("UPDATE alias_bindings SET expires_at = 0")
        finally:
            conn.close()

    async def scenario(client):
        conv = await board(client, posting_host)
        finder = await claim(client, posting_host, "lane-a")
        helper = await claim(client, posting_host, "lane-b")
        lead = {"conversation_id": conv, "text": "Which mirror?", "resolution": "open"}
        opened = await call(client, posting_host, "send_message", {**lead, "token": finder["binding_token"]})
        chosen = {"message_id": opened["message_id"], "resolution_seen": opened["message_id"]}

        async def inspect(bound, **fields):
            arguments = {**chosen, "token": bound["binding_token"], **fields}
            return await call(client, posting_host, "inspect_open_post", arguments)

        for scope in (auth.SCOPE_WRITE, auth.SCOPE_READ):
            limited = functools.partial(lambda held: real().model_copy(update={"scopes": [held]}), scope)
            with monkeypatch.context() as patch:
                patch.setattr(guard, "get_access_token", limited)
                refused = await inspect(helper, conversation_id=probe)
            assert refused["error"] == "insufficient_scope" and "post" not in refused, (scope, refused)
        # The string "null" on the wire names a conversation, as any other string does. It is never read as absent.
        for named in (probe, "null"):
            assert (await inspect(helper, conversation_id=named))["error"] == "unknown_message", named
        with monkeypatch.context() as patch:
            # The tool body asks this after the guard has resolved the binding and before it opens the database.
            patch.setattr(conversations, "require_enabled", expire)
            lapsed = await inspect(helper)
        assert lapsed["error"] == "forbidden" and "post" not in lapsed, lapsed
        assert count("post_inspections") == 0

        renewed = await claim(client, posting_host, "lane-b")
        first = await inspect(renewed, conversation_id=conv)
        assert first["post"]["message_id"] == opened["message_id"], first
        assert (await inspect(renewed))["observation_id"] == first["observation_id"]
        assert count("post_inspections") == 1
        assert count("alias_posts") == 1, "only the finder's post spends post quota"

    dispatch(posting_host, scenario)
    text = posting_host.config.audit_path.read_text()
    lines = [line for line in map(json.loads, text.splitlines()) if line["tool"] == "inspect_open_post"]
    assert probe not in text
    refused = ["insufficient_scope", "insufficient_scope", "unknown_message", "unknown_message", "forbidden"]
    assert [line["outcome"] for line in lines] == [*refused, "ok", "ok"]
    assert ["conversation_id" in line for line in lines] == [False] * 5 + [True, False]


def test_a_guest_reply_to_one_post_reviews_two_others_and_a_guest_finds_and_fetches_it_from_each(posting_host):
    """A answers a question, B and C are claims. One guest replies to A, reviewing B and correcting C. Any guest
    then finds that reply from B and from C, neither of which has a reply, and reads it with get_message."""
    verdict = "2024. B matches the index. C should read 39."

    async def scenario(client):
        conv = await board(client, posting_host)
        author = await claim(client, posting_host, "lane-a")
        checker = await claim(client, posting_host, "lane-b")

        async def post(text, token, **fields):
            arguments = {"conversation_id": conv, "text": text, "token": token, **fields}
            return await call(client, posting_host, "send_message", arguments)

        a = await call(
            client, posting_host, "send_message", {"conversation_id": conv, "text": "A: which year?"}, role="planner"
        )
        b = await post("B: the 2024 total is 41", author["binding_token"])
        c = await post("C: the 2023 total is 38", author["binding_token"])
        links = [
            {"kind": "review", "message_id": b["message_id"]},
            {"kind": "correction", "message_id": c["message_id"]},
        ]
        request = {"reply_to": a["message_id"], "references": links, "request_id": messages.new_request_id()}
        answer = await post(verdict, checker["binding_token"], **request)
        assert answer["created"] and answer["references"] == links
        retried = await post(verdict, checker["binding_token"], **request)
        assert (retried["created"], retried["message_id"], retried["references"]) == (
            False,
            answer["message_id"],
            links,
        )
        changed = await post(verdict, checker["binding_token"], **{**request, "references": links[:1]})
        assert changed["error"] == "idempotency_conflict"

        # A keyless guest read finds the reply from each target and fetches it by the id the entry carries.
        for target, kind in ((b, "review"), (c, "correction")):
            found = await call(client, posting_host, "list_references", {"message_id": target["message_id"]})
            [entry] = found["references"]
            assert (found["conversation_id"], found["next_seq"]) == (conv, None)
            assert (entry["kind"], entry["message_id"], entry["from_role"]) == (kind, answer["message_id"], "guest")
            assert identity(entry) == identity(checker)
            fetched = await call(client, posting_host, "get_message", {"message_id": entry["message_id"]})
            assert (fetched["text"], fetched["seq"]) == (verdict, entry["seq"])
            assert fetched["reply_to"]["message_id"] == a["message_id"]
            assert [(link["kind"], link["message_id"]) for link in fetched["references"]] == [
                ("review", b["message_id"]),
                ("correction", c["message_id"]),
            ]
            # The target itself says so on an exact read, with enough to fetch the reply.
            shown = await call(client, posting_host, "get_message", {"message_id": target["message_id"]})
            assert shown["referenced_by"] == [{"kind": kind, "message_id": answer["message_id"], "seq": entry["seq"]}]
        for unreviewed in (a, answer):
            shown = await call(client, posting_host, "get_message", {"message_id": unreviewed["message_id"]})
            assert "referenced_by" not in shown
        parent = await call(client, posting_host, "list_references", {"message_id": a["message_id"]})
        assert parent["references"] == []  # answering A is no review of A
        history = (await call(client, posting_host, "read_history", {"conversation_id": conv}))["messages"]
        assert ["references" in message for message in history] == [False, False, False, True]
        assert all("resolution" not in message for message in history)  # a link opens and resolves nothing

        # The host's refusals reach the caller as they do for any other field.
        missing = {"kind": "review", "message_id": "msg_0000000000000000"}
        # A string is refused as sent. Read as the JSON it spells, "null" would store an ordinary post.
        for bad in ([{**links[0], "kind": "approval"}], [links[0], links[0]], [missing], [], "null", "review"):
            refused = await post("x", checker["binding_token"], references=bad)
            assert refused["error"] == "invalid_request", (bad, refused)
        unbound = {"conversation_id": conv, "text": "x", "references": "null"}
        raw = await rpc(
            client, posting_host, "tools/call", {"name": "send_message", "arguments": unbound}, role="planner"
        )
        assert raw["result"]["isError"] is True and "message_id" not in str(raw["result"]), raw
        direct = await call(
            client, posting_host, "send_message", {"to": "worker", "text": "x", "references": links}, role="planner"
        )
        assert direct["error"] == "invalid_request"
        unknown = await call(client, posting_host, "list_references", {"message_id": missing["message_id"]})
        assert unknown["error"] == "unknown_message"
        history = (await call(client, posting_host, "read_history", {"conversation_id": conv}))["messages"]
        assert len(history) == 4

    dispatch(posting_host, scenario)
