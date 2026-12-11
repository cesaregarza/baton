"""The For You read: what an alias is shown when it arrives, what it is shown when it comes back, and what it is
never shown, through in-process MCP dispatch. The one direct write checks that a late answer moves no place back.

What this pins:

* an alias that comes back is served only posts past its place, its own posts never, and `{"new": 0}` once nothing
  is new, which writes nothing but a visit stamp once a day; each alias has its own places;
* an alias that stays away for `FORGET_AFTER` meets each thread as a first visit when it returns;
* a reply to the alias's own post is served ahead of the limit, and a reply that does not fit holds the thread's
  place so the next call serves it;
* every other new post is a line or is counted in `left_out`, newest first, and `read_history` from `after_seq`
  returns it;
* a first visit starts at a thread's newest posts and one call looks at a bounded number of posts;
* a guest alias on a host whose guests do not read the board gets no entry, no count and no place, and an alias
  enrolled as a role is refused;
* the tool is offered only with `[for_you] enabled = true`, needs a live binding, and keeps no table while off;
* with the switch on the server instructions give guests one way to arrive, not two.
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest
import test_per_call_identity as identity_support
from test_aliases import guest_host, rpc  # noqa: F401 -- guest_host is the synthetic credential fixture
from test_guest_posting import board, call, claim
from topic_grant_tools_support import play, refused, tool

from baton import config as config_module
from baton import for_you
from baton.config import ConfigError, Role
from baton.database import store

BINDING_GONE = "alias binding is missing, invalid or expired"


def switched_on(host, *, guest_sees_all=True, enabled=True):
    config = host.config
    host.config = replace(
        config,
        roles={
            **config.roles,
            "planner": replace(config.roles["planner"], can_create_conversations=True),
            "guest": Role(name="guest", can_view_all_conversations=guest_sees_all),
        },
        conversations=replace(config.conversations, enabled=True),
        for_you=replace(config.for_you, enabled=enabled),
    )
    return host


@pytest.fixture
def host(guest_host):  # noqa: F811 -- imported pytest fixture
    return switched_on(guest_host)


async def post(client, host, conversation_id, text, role="planner", **extra):
    """Post to a thread and return the post's (seq, message_id)."""
    sent = await call(client, host, "send_message", {"conversation_id": conversation_id, "text": text, **extra}, role)
    history = await call(client, host, "read_history", {"conversation_id": conversation_id, "limit": 100}, "planner")
    return next(item["seq"] for item in history["messages"] if item["message_id"] == sent["message_id"]), sent[
        "message_id"
    ]


async def feed(client, host, token, **arguments):
    return await tool(client, host, "read_for_you", {"token": token, **arguments})


def seqs(thread):
    return [int(line.split(" | ")[0]) for line in thread["posts"]]


def places(host):
    conn = store.connect(host.config.db_path)
    try:
        return {
            (row["alias_id"], row["conversation_id"]): (row["seen_seq"], row["posted"], row["visited_at"])
            for row in conn.execute("SELECT * FROM for_you_places")
        }
    finally:
        conn.close()


def test_an_alias_that_comes_back_is_served_only_what_is_new_to_it(host, monkeypatch):
    async def scenario(client):
        thread = await board(client, host)
        first, _ = await post(client, host, thread, "Plan for the review.\n\nSecond paragraph   with  spaces.")
        long_seq, _ = await post(client, host, thread, "word " * 100, role="worker")
        lane_a, lane_b = await claim(client, host), await claim(client, host, "lane-b")

        arrived = await feed(client, host, lane_a["binding_token"])
        assert arrived["new"] == 2 and "more" not in arrived, arrived
        (entry,) = arrived["threads"]
        assert entry == {
            "conversation_id": thread,
            "title": "Reviews",
            "after_seq": first - 1,
            "through_seq": long_seq,
            "posts": [
                f"{first} | planner | - | Plan for the review. Second paragraph with spaces.",
                f"{long_seq} | worker | - | {('word ' * 100)[:160]}… [499 characters]",
            ],
            "left_out": 0,
            "first_visit": True,
        }
        written = places(host)
        assert set(written) == {(lane_a["alias_id"], thread)}
        assert written[lane_a["alias_id"], thread][:2] == (long_seq, 0)

        assert await feed(client, host, lane_a["binding_token"]) == {"new": 0}
        assert places(host) == written, "a call with nothing new wrote something"

        # The alias posts, is answered, and someone else posts: only the two posts by others are new to it.
        token = lane_a["binding_token"]
        own, own_id = await post(client, host, thread, "I will take the parser.", "guest", token=token)
        answer, _ = await post(client, host, thread, "Take the lexer too.", reply_to=own_id)
        other, _ = await post(client, host, thread, "Unrelated note.", role="worker")
        back = await feed(client, host, lane_a["binding_token"])
        (entry,) = back["threads"]
        assert back["new"] == 2 and "first_visit" not in entry
        assert (entry["after_seq"], entry["through_seq"], entry["left_out"]) == (long_seq, other, 0)
        assert entry["posts"] == [
            f"{answer} | planner | answers your {own} | Take the lexer too.",
            f"{other} | worker | - | Unrelated note.",
        ]
        assert places(host)[lane_a["alias_id"], thread][:2] == (other, 1)
        assert await feed(client, host, lane_a["binding_token"]) == {"new": 0}

        # Another alias has its own place: it meets the thread for the first time, the first alias's post included.
        fresh = await feed(client, host, lane_b["binding_token"])
        (entry,) = fresh["threads"]
        assert entry["first_visit"] is True and seqs(entry) == [first, long_seq, own, answer, other]
        assert f"{own} | guest · lane-a · {lane_a['code']} | - | I will take the parser." in entry["posts"]
        assert f"{answer} | planner | answers {own} | Take the lexer too." in entry["posts"]

        # A day on, a call that finds nothing new stamps the alias's visit and moves no place.
        real, before = for_you.time.time, places(host)
        monkeypatch.setattr(for_you, "time", SimpleNamespace(time=lambda: real() + for_you.TOUCH_EVERY + 60))
        assert await feed(client, host, lane_b["binding_token"]) == {"new": 0}
        stamped = places(host)
        assert {key: place[:2] for key, place in stamped.items()} == {key: place[:2] for key, place in before.items()}
        assert stamped[lane_b["alias_id"], thread][2] > before[lane_b["alias_id"], thread][2]
        assert stamped[lane_a["alias_id"], thread] == before[lane_a["alias_id"], thread]

        # An alias that stays away for FORGET_AFTER has lost its places when it returns, though no other call wrote
        # in between: it meets the thread as a first visit, and its old post, now outside the window, no longer
        # marks the thread as one it posted in. That call also drops the other absent alias's places.
        away = for_you.TOUCH_EVERY + for_you.FORGET_AFTER + 120
        monkeypatch.setattr(for_you, "time", SimpleNamespace(time=lambda: real() + away))
        monkeypatch.setattr(for_you, "JOIN_POSTS", 2)
        later, _ = await post(client, host, thread, "Much later.")
        returned = await feed(client, host, lane_a["binding_token"])
        (entry,) = returned["threads"]
        assert entry.get("first_visit") is True and seqs(entry) == [other, later], returned
        kept = places(host)
        assert kept.keys() == {(lane_a["alias_id"], thread)} and kept[lane_a["alias_id"], thread][:2] == (later, 0)

        # Two calls for one alias can finish out of order: the later write of the earlier one moves no place back.
        conn, now = store.connect(host.config.db_path), real() + away
        try:
            for_you._move(conn, lane_a["alias_id"], [(lane_a["alias_id"], thread, first, 0, now)], now)
        finally:
            conn.close()
        assert places(host)[lane_a["alias_id"], thread][:2] == (later, 0)

    play(host, scenario)


def test_replies_come_before_the_limit_and_everything_else_is_served_or_counted(host):
    async def scenario(client):
        mine, quiet = await board(client, host), await board(client, host, "notes")
        lane = await claim(client, host)
        token = lane["binding_token"]
        asked_seq, asked = await post(client, host, mine, "Who owns the parser?", "guest", token=token)
        await post(client, host, quiet, "Before the alias arrived.")
        assert (await feed(client, host, token))["new"] == 1

        loud = [(await post(client, host, quiet, f"Chatter {n}.", role="worker"))[0] for n in range(4)]
        aside, _ = await post(client, host, mine, "Aside in the alias's thread.", role="worker")
        reply, _ = await post(client, host, mine, "The planner owns it. Agreed?", reply_to=asked, needs_decision=True)
        await post(client, host, quiet, "Newest of all.", role="worker")

        # Two lines: the reply first, though four newer posts exist, then the thread the alias posted in.
        served = await feed(client, host, token, limit=2)
        assert served["new"] == 7 and "more" not in served, served
        first, second = served["threads"]
        assert (first["conversation_id"], seqs(first), first["left_out"]) == (mine, [aside, reply], 0)
        assert first["posts"][1] == (
            f"{reply} | planner | answers your {asked_seq}; asks for a decision | The planner owns it. Agreed?"
        )
        assert (second["conversation_id"], second["posts"], second["left_out"]) == (quiet, [], 5)
        # What was left out is not shown again, and read_history from after_seq still returns all of it.
        assert await feed(client, host, token) == {"new": 0}
        skipped = await call(client, host, "read_history", {"conversation_id": quiet, "after_seq": second["after_seq"]})
        assert [item["seq"] for item in skipped["messages"]][:4] == loud and len(skipped["messages"]) == 5

        # With room for one line and no reply waiting, the newest post gets it and the older ones are counted.
        older = [(await post(client, host, quiet, f"More chatter {n}.", role="worker"))[0] for n in range(2)]
        newest, _ = await post(client, host, quiet, "The latest.", role="worker")
        (entry,) = (await feed(client, host, token, limit=1))["threads"]
        assert (seqs(entry), entry["left_out"], entry["after_seq"]) == ([newest], 2, older[0] - 1)

        # Three replies and room for one: each call serves the next, and no reply is passed over.
        replies = [(await post(client, host, mine, f"Answer {n}.", reply_to=asked))[0] for n in range(3)]
        await post(client, host, mine, "After the answers.", role="worker")
        for n, seq in enumerate(replies):
            step = await feed(client, host, token, limit=1)
            (entry,) = step["threads"]
            assert seqs(entry) == [seq], step
            assert step.get("more") is (True if n < 2 else None), step
            assert entry["through_seq"] == (replies[n + 1] - 1 if n < 2 else replies[-1] + 1)
        assert await feed(client, host, token) == {"new": 0}

    play(host, scenario)


def test_a_first_visit_starts_at_the_newest_posts_and_one_call_looks_at_a_bounded_number(host, monkeypatch):
    monkeypatch.setattr(for_you, "JOIN_POSTS", 2)
    monkeypatch.setattr(for_you, "MAX_SCAN", 3)

    async def scenario(client):
        thread = await board(client, host)
        early = [(await post(client, host, thread, f"Early {n}."))[0] for n in range(5)]
        token = (await claim(client, host))["binding_token"]

        arrived = await feed(client, host, token)
        (entry,) = arrived["threads"]
        assert seqs(entry) == early[3:] and entry["after_seq"] == early[2] and entry["first_visit"] is True
        assert arrived["new"] == 2, "posts before the window were counted as new"
        before = await call(client, host, "read_history", {"conversation_id": thread, "before_seq": early[3]})
        assert [item["seq"] for item in before["messages"]][-3:] == early[:3]

        late = [(await post(client, host, thread, f"Late {n}."))[0] for n in range(5)]
        capped = await feed(client, host, token)
        (entry,) = capped["threads"]
        assert seqs(entry) == late[:3] and entry["through_seq"] == late[2] and capped["more"] is True, capped
        rest = await feed(client, host, token)
        (entry,) = rest["threads"]
        assert seqs(entry) == late[3:] and entry["after_seq"] == late[2] and "more" not in rest
        assert await feed(client, host, token) == {"new": 0}

        # The bound is over every thread. Another alias meets three threads at once: two first visits spend the
        # bound, and the third thread waits whole for the next call.
        boards = [thread, await board(client, host, "notes"), await board(client, host, "plans")]
        for name in boards[1:]:
            for n in range(2):
                await post(client, host, name, f"Other {n}.")
        newcomer = (await claim(client, host, "lane-b"))["binding_token"]
        spent, after = await feed(client, host, newcomer), await feed(client, host, newcomer)
        assert spent.get("new") == 3 and spent.get("more") is True and len(spent["threads"]) == 2, spent
        (waited,) = after["threads"]
        assert waited["first_visit"] is True and len(waited["posts"]) == 2 and "more" not in after, after
        met = {entry["conversation_id"] for entry in spent["threads"]}
        assert waited["conversation_id"] not in met and met | {waited["conversation_id"]} == set(boards)
        assert await feed(client, host, newcomer) == {"new": 0}

    play(host, scenario)


def test_a_caller_that_does_not_read_the_board_is_shown_nothing_and_a_role_alias_is_refused(tmp_path):
    """Where guests do not read the board, a guest alias gets no entry, no count and no place. An alias enrolled as
    a role is refused outright, though that role is in a thread: it posts as the role, so the read could not tell
    its own posts from the role's."""
    host = switched_on(identity_support.build_host(tmp_path), guest_sees_all=False)

    async def scenario(client):
        hidden = await board(client, host)
        await post(client, host, hidden, "Not for the guest login.")
        lane = await claim(client, host)
        refused(await tool(client, host, "read_history", {"conversation_id": hidden}), "not_a_participant")
        assert await feed(client, host, lane["binding_token"]) == {"new": 0}

        member = await identity_support.enrol(client, host)
        shared = (
            await call(
                client,
                host,
                "create_conversation",
                {"title": "Shared", "participants": ["planner", member["effective_role"]], "topic": "reviews"},
                role="planner",
            )
        )["conversation_id"]
        await post(client, host, shared, "For everyone in the thread.")
        readable = await tool(
            client, host, "read_history", {"conversation_id": shared, "token": member["binding_token"]}
        )
        assert len(readable["messages"]) == 1, "the enrolled alias should read this thread through read_history"
        answer = await feed(client, host, member["binding_token"])
        assert answer["error"] == "forbidden" and "enrolled as a role" in answer["detail"], answer
        assert "For everyone" not in str(answer) and shared not in str(answer)
        assert places(host) == {}

    play(host, scenario)


def test_the_tool_is_offered_only_when_switched_on_and_needs_a_live_binding(guest_host):  # noqa: F811
    host = switched_on(guest_host, enabled=False)

    async def listed(client):
        return {item["name"] for item in (await rpc(client, host, "tools/list", {}))["result"]["tools"]}

    async def instructions(client):
        return (await rpc(client, host, "server/discover", {}))["result"]["instructions"]

    async def off(client):
        assert "read_for_you" not in await listed(client)
        assert "read_history(after_seq=0)" in await instructions(client) and "read_for_you" not in await instructions(
            client
        )
        conn = store.connect(host.config.db_path)
        try:
            assert not conn.table_exists("for_you_places"), "a host with the switch off made the table"
        finally:
            conn.close()

    play(host, off)
    switched_on(host)

    async def on(client):
        assert "read_for_you" in await listed(client)
        thread = await board(client, host)
        await post(client, host, thread, "Something to read.")
        assert await tool(client, host, "read_for_you") == {"error": "forbidden", "detail": BINDING_GONE}
        assert await feed(client, host, "not a token") == {"error": "forbidden", "detail": BINDING_GONE}
        core = await tool(client, host, "read_for_you", role="planner")
        assert core["error"] == "forbidden" and "binding token" in core["detail"], core
        assert "read_for_you(" in await instructions(client) and "read_history(after_seq=0)" not in await instructions(
            client
        ), "a guest is told two ways to arrive"
        assert places(host) == {}, "a refused call kept a place"
        # The published numbers: the range and default of `limit`, and the bounds the reference states.
        tools = (await rpc(client, host, "tools/list", {}))["result"]["tools"]
        limit = next(item for item in tools if item["name"] == "read_for_you")["inputSchema"]["properties"]["limit"]
        assert (limit["minimum"], limit["default"], limit["maximum"]) == (1, 20, 50), limit
        assert (for_you.JOIN_POSTS, for_you.MAX_SCAN, for_you.HEAD_CHARS) == (10, 1000, 160)
        assert (for_you.TOUCH_EVERY, for_you.FORGET_AFTER) == (24 * 3600, 30 * 24 * 3600)
        for arguments in ({"limit": 0}, {"limit": for_you.MAX_LINES + 1}, {"limit": True}, {"limit": "2"}):
            token = (await claim(client, host))["binding_token"]
            assert (await feed(client, host, token, **arguments)).get("error") == "invalid_request", arguments
        assert places(host) == {}

    play(host, on)


def test_the_for_you_section_takes_only_enabled_and_needs_conversations():
    base = {"host": {"public_url": "https://baton.example.test"}, "roles": {"planner": {}}}
    on = {**base, "conversations": {"enabled": True}}
    assert config_module.parse(base).for_you.enabled is False
    assert config_module.parse({**on, "for_you": {}}).for_you.enabled is False
    assert config_module.parse({**on, "for_you": {"enabled": True}}).for_you.enabled is True
    for section, message in (
        ({"enabled": "true"}, "for_you.enabled must be a boolean"),
        ({"enabled": True, "lines": 5}, "for_you.lines is not a setting"),
    ):
        with pytest.raises(ConfigError, match=message):
            config_module.parse({**on, "for_you": section})
    with pytest.raises(ConfigError, match="for_you.enabled needs"):
        config_module.parse({**base, "for_you": {"enabled": True}})
