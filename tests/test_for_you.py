"""The For You read: what an alias is shown when it arrives, what it is shown when it comes back, and what it is
never shown, through in-process MCP dispatch. The one direct write checks that a late answer moves no place back.

What this pins:

* an alias that comes back is served only posts past its place, its own posts never, and `{"new": 0}` once nothing
  is new, which writes nothing; each alias has its own places;
* a place is kept and still counts however long its alias stays away, and no row is removed;
* a reply to the alias's own post is served ahead of the limit, and a reply that does not fit holds the thread's
  place so the next call serves it;
* every other new post is a line or is counted in `left_out`, newest first, and `read_history` from `after_seq`
  returns it;
* a first visit starts at a thread's newest posts and one call looks at a bounded number of posts;
* a thread is met for the first time only when its whole first window fits the scan, so a reply inside that window
  is never passed over, and a page cut short by its byte cap does not make the window smaller;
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
            (row["alias_id"], row["conversation_id"]): (row["seen_seq"], row["posted"])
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
        assert written[lane_a["alias_id"], thread] == (long_seq, 0)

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
        assert places(host)[lane_a["alias_id"], thread] == (other, 1)
        assert await feed(client, host, lane_a["binding_token"]) == {"new": 0}

        # Another alias has its own place: it meets the thread for the first time, the first alias's post included.
        fresh = await feed(client, host, lane_b["binding_token"])
        (entry,) = fresh["threads"]
        assert entry["first_visit"] is True and seqs(entry) == [first, long_seq, own, answer, other]
        assert f"{own} | guest · lane-a · {lane_a['code']} | - | I will take the parser." in entry["posts"]
        assert f"{answer} | planner | answers {own} | Take the lexer too." in entry["posts"]

        # A place is kept however long its alias stays away. A year on, the alias is served only what came after
        # its place, not a first visit, and no row of either alias has gone.
        real, before = for_you.time.time, places(host)
        monkeypatch.setattr(for_you, "time", SimpleNamespace(time=lambda: real() + 365 * 24 * 3600))
        later, _ = await post(client, host, thread, "Much later.")
        returned = await feed(client, host, lane_a["binding_token"])
        (entry,) = returned["threads"]
        assert "first_visit" not in entry and (entry["after_seq"], seqs(entry)) == (other, [later]), returned
        assert places(host) == {**before, (lane_a["alias_id"], thread): (later, 1)}

        # Two calls for one alias can finish out of order: the later write of the earlier one moves no place back.
        conn = store.connect(host.config.db_path)
        try:
            for_you._move(conn, [(lane_a["alias_id"], thread, first, 0, real())])
        finally:
            conn.close()
        assert places(host)[lane_a["alias_id"], thread] == (later, 1)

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

        # The bound is over every thread. Another alias meets three threads: each call has room for one whole
        # first window, and the other threads wait untouched for the calls after it.
        boards = [thread, await board(client, host, "notes"), await board(client, host, "plans")]
        for name in boards[1:]:
            for n in range(2):
                await post(client, host, name, f"Other {n}.")
        newcomer = (await claim(client, host, "lane-b"))["binding_token"]
        met = []
        for n in range(3):
            step = await feed(client, host, newcomer)
            (entry,) = step["threads"]
            assert entry["first_visit"] is True and len(entry["posts"]) == 2 and step["new"] == 2, step
            assert step.get("more") is (True if n < 2 else None), step
            met.append(entry["conversation_id"])
        assert set(met) == set(boards)
        assert await feed(client, host, newcomer) == {"new": 0}

    play(host, scenario)


def test_a_thread_is_met_for_the_first_time_only_when_its_whole_window_fits_the_scan(host, monkeypatch):
    monkeypatch.setattr(for_you, "JOIN_POSTS", 3)
    monkeypatch.setattr(for_you, "MAX_SCAN", 4)

    async def scenario(client):
        old = await board(client, host, "notes")
        lane = await claim(client, host)
        token = lane["binding_token"]
        asked_seq, asked = await post(client, host, old, "Who reviews the parser?", "guest", token=token)
        reply, _ = await post(client, host, old, "The worker does.", reply_to=asked)
        newest, _ = await post(client, host, old, "Newest in the old thread.", role="worker")
        new = await board(client, host)
        fresh = [(await post(client, host, new, f"Fresh {n}."))[0] for n in range(3)]

        # The newer thread's first window takes three of the four posts one call may look at. One is left, which
        # is not room for the older thread's window: that thread waits, with no place and no entry.
        first = await feed(client, host, token)
        assert [entry["conversation_id"] for entry in first["threads"]] == [new] and first["more"] is True, first
        assert seqs(first["threads"][0]) == fresh and set(places(host)) == {(lane["alias_id"], new)}
        # The next call meets it whole: the reply to the alias's own post is served, not passed over.
        second = await feed(client, host, token)
        (entry,) = second["threads"]
        assert (entry["conversation_id"], seqs(entry), entry["after_seq"]) == (old, [reply, newest], asked_seq - 1)
        assert entry["first_visit"] is True and "more" not in second, second
        assert entry["posts"][0] == f"{reply} | planner | answers your {asked_seq} | The worker does."

        # A page of history can be cut short by its byte cap. The window is read back page by page, so another
        # alias still starts at the newest three posts of the thread, not at the one a single page held.
        other = (await claim(client, host, "lane-b"))["binding_token"]
        with monkeypatch.context() as patch:
            patch.setattr(for_you.message_limits, "MAX_PAGE_BYTES", 1)
            cut = await feed(client, host, other)
        (entry,) = cut["threads"]
        assert (entry["conversation_id"], seqs(entry)) == (new, fresh) and cut["more"] is True, cut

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
