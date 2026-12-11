"""The For You read: what an alias is shown when it arrives, what it is shown when it comes back, and what it is
never shown, through in-process MCP dispatch. Four things are done below the tool layer and say so where they
are: the one direct write, the calls that overlap another, a post on a host that never made the tables, and a
place kept on a database that has no room for it.

What this pins:

* an alias that comes back is served only posts past its place, its own posts never, and `{"new": 0}` once nothing
  is new, which writes nothing; each alias has its own places;
* a place moves only when the receipt of the answer comes back: an answer that never arrived is served again, a
  first visit from the same post on, and a receipt that is unknown, repeated, replaced or another alias's changes
  nothing;
* an offer and a receipt both outlast a restart;
* `topic` narrows the answer, and a receipt counts for every thread its answer held, whatever the topic of the call
  that passes it;
* a thread the caller can no longer read is not served again, and a receipt writes nothing about it;
* an alias that posts in a thread the read has not shown it has a place one first window before that post from
  then on, so a reply to it is served however far the thread moves on, with the posts just before its own and no
  earlier one; a post in a thread it has an offer or a place in keeps nothing new, and a second post does not move
  the place the first one kept;
* a post made with the switch off keeps nothing, though the tables are there, and neither does its replay with
  the switch on; a reply to it is still served when the alias posts again before it reads;
* a post does not fail where the tables were never made or are another build's, and a database failure of any
  other kind is raised;
* a first visit held back by a reply that does not fit `limit` still serves that reply after the thread moves on;
* two calls for one alias at the same moment lose nothing and move no place back;
* a place is kept and still counts however long its alias stays away, and no row is removed;
* a reply to the alias's own post is served ahead of the limit, and a reply that does not fit holds the thread's
  place so the next call serves it;
* every other new post is a line or is counted in `left_out`, newest first, and `read_history` from `after_seq`
  returns it;
* a first visit starts at a thread's newest posts and one call looks at a bounded number of posts, counted as the
  posts it asks for, so pages cut short by their byte cap do not let one call load more;
* a thread is met for the first time only when its whole first window fits the scan, so a reply inside that window
  is never passed over, and a page cut short by its byte cap does not make the window smaller;
* a reply to a post the caller cannot read says so and names nothing;
* a guest alias on a host whose guests do not read the board gets no entry, no count, no place and no offer, and
  an alias enrolled as a role is refused;
* the audit line names a topic as the listing resolved it, with its id, and copies nothing else a caller sends as
  `topic`;
* the tool is offered only with `[for_you] enabled = true`, needs a live binding, and keeps no table while off;
* with the switch on the server instructions give guests one way to arrive, not two.
"""

from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
import test_per_call_identity as identity_support
from test_aliases import guest_host, rpc  # noqa: F401 -- guest_host is the synthetic credential fixture
from test_guest_posting import board, call, claim
from test_index_writer import lose
from test_topic_audit_and_surface import last_line, topic_ids
from topic_grant_tools_support import play, refused, tool

from baton import config as config_module
from baton import conversations, for_you, messages
from baton.config import ConfigError, Role
from baton.database import OperationalError, store

BINDING_GONE = "alias binding is missing, invalid or expired"
LAST = object()  # in the overlap test: pass the receipt of the inner answer just before
RECEIPTS: dict[str, str] = {}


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


async def ask(client, host, token, **arguments):
    """One call with exactly these arguments: a receipt is passed only where the test passes it."""
    return await tool(client, host, "read_for_you", {"token": token, **arguments})


async def feed(client, host, token, **arguments):
    """Read the way the tool tells a guest to: pass the receipt of this token's last answer, and keep the next."""
    held = RECEIPTS.pop(token, None)
    answer = await ask(client, host, token, **({"received": held} if held else {}), **arguments)
    if "receipt" in answer:
        RECEIPTS[token] = answer["receipt"]
    return answer


def seqs(thread):
    return [int(line.split(" | ")[0]) for line in thread["posts"]]


def stored(host):
    """Every row of both tables, whole. Equal before and after a call means the call wrote nothing."""
    conn = store.connect(host.config.db_path)
    try:
        return {
            table: sorted(tuple(row) for row in conn.execute(f"SELECT * FROM {table}"))
            for table in ("for_you_places", "for_you_offers")
        }
    finally:
        conn.close()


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
        assert places(host) == {}, "a place moved before the receipt of its answer came back"

        assert await feed(client, host, lane_a["binding_token"]) == {"new": 0}
        assert places(host) == {(lane_a["alias_id"], thread): (long_seq, 0)}
        written = stored(host)
        assert await feed(client, host, lane_a["binding_token"]) == {"new": 0}
        assert stored(host) == written, "a call with nothing new wrote something"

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
        assert await feed(client, host, lane_a["binding_token"]) == {"new": 0}
        assert places(host)[lane_a["alias_id"], thread] == (other, 1)

        # Another alias has its own place: it meets the thread for the first time, the first alias's post included.
        fresh = await feed(client, host, lane_b["binding_token"])
        (entry,) = fresh["threads"]
        assert entry["first_visit"] is True and seqs(entry) == [first, long_seq, own, answer, other]
        assert f"{own} | guest · lane-a · {lane_a['code']} | - | I will take the parser." in entry["posts"]
        assert f"{answer} | planner | answers {own} | Take the lexer too." in entry["posts"]
        assert await feed(client, host, lane_b["binding_token"]) == {"new": 0}

        # A place is kept however long its alias stays away. A year on, the alias is served only what came after
        # its place, not a first visit, and no row of either alias has gone.
        real, before = for_you.time.time, places(host)
        assert set(before) == {(lane_a["alias_id"], thread), (lane_b["alias_id"], thread)}
        monkeypatch.setattr(for_you, "time", SimpleNamespace(time=lambda: real() + 365 * 24 * 3600))
        later, _ = await post(client, host, thread, "Much later.")
        returned = await feed(client, host, lane_a["binding_token"])
        (entry,) = returned["threads"]
        assert "first_visit" not in entry and (entry["after_seq"], seqs(entry)) == (other, [later]), returned
        assert await feed(client, host, lane_a["binding_token"]) == {"new": 0}
        assert places(host) == {**before, (lane_a["alias_id"], thread): (later, 1)}

        # Two calls for one alias can finish out of order. Written directly, below the tool layer: the later write
        # of the earlier call changes no row when it has nothing newer, and moves no place back when it has.
        written = stored(host)
        conn = store.connect(host.config.db_path)
        try:
            for_you._record(conn, [(lane_a["alias_id"], thread, first, 0, real())], [])
            assert stored(host) == written, "a write with nothing newer changed a row"
            for_you._record(conn, [(lane_b["alias_id"], thread, first, 1, real())], [])
        finally:
            conn.close()
        assert places(host) == {(lane_a["alias_id"], thread): (later, 1), (lane_b["alias_id"], thread): (other, 1)}

    play(host, scenario)


def test_an_answer_that_never_arrived_is_served_again_until_its_receipt_comes_back(host, monkeypatch):
    monkeypatch.setattr(for_you, "JOIN_POSTS", 2)

    async def scenario(client):
        thread = await board(client, host)
        early = [(await post(client, host, thread, f"Early {n}."))[0] for n in range(3)]
        lane, other = await claim(client, host), await claim(client, host, "lane-b")
        token, place = lane["binding_token"], (lane["alias_id"], thread)

        # The first answer is lost on its way. The caller never held its receipt, so it asks again with none.
        lost = await ask(client, host, token)
        assert seqs(lost["threads"][0]) == early[1:] and lost["new"] == 2, lost
        again = await ask(client, host, token)
        assert again["new"] == 2 and again["threads"] == lost["threads"], "the lost answer was not served again"
        assert again["receipt"] != lost["receipt"] and places(host) == {}, "a place moved with no receipt"

        # The thread moves on. The first window is not worked out again from the new head, which would drop the
        # posts the lost answer held: the answer starts where the lost one did.
        late = [(await post(client, host, thread, f"Late {n}."))[0] for n in range(2)]
        latest = await ask(client, host, token)
        (entry,) = latest["threads"]
        assert (entry["after_seq"], seqs(entry), entry.get("first_visit")) == (early[0], early[1:] + late, True)

        # Receipts that change nothing, none of them an error: two that a later answer replaced, one never issued,
        # and this alias's current one passed by another alias.
        for stale in (lost["receipt"], again["receipt"], "never-issued"):
            latest = await ask(client, host, token, received=stale)
            assert places(host) == {} and latest.get("threads") == [entry], stale
        theirs = await ask(client, host, other["binding_token"], received=latest["receipt"])
        assert places(host) == {}, "one alias's receipt moved a place"
        assert [seqs(item) for item in theirs.get("threads", [])] == [late], "another alias's receipt changed an answer"

        # The receipt of the latest answer moves the place past everything that answer held, once.
        assert await ask(client, host, token, received=latest["receipt"]) == {"new": 0}
        assert places(host) == {place: (late[-1], 0)}
        written = stored(host)
        assert await ask(client, host, token, received=latest["receipt"]) == {"new": 0}
        assert stored(host) == written, "a receipt passed a second time wrote something"

        # The same on a return visit: a lost answer is served again from the confirmed place, not past it.
        newer, _ = await post(client, host, thread, "Newer.")
        lost = await ask(client, host, token)
        again = await ask(client, host, token)
        (entry,) = again["threads"]
        assert again["threads"] == lost["threads"] and (entry["after_seq"], seqs(entry)) == (late[-1], [newer])
        assert "first_visit" not in entry and places(host) == {place: (late[-1], 0)}
        assert await ask(client, host, token, received=again["receipt"]) == {"new": 0}
        assert places(host) == {place: (newer, 0)}

    play(host, scenario)


def test_an_offer_and_a_receipt_both_outlast_a_restart(host):
    held = {}

    async def before(client):
        held["thread"] = await board(client, host)
        held["posts"] = [(await post(client, host, held["thread"], f"Post {n}."))[0] for n in range(2)]
        held["lanes"] = [await claim(client, host), await claim(client, host, "lane-b")]
        held["answers"] = [await ask(client, host, lane["binding_token"]) for lane in held["lanes"]]
        assert places(host) == {}, "a place moved with no receipt"
        assert [answer["new"] for answer in held["answers"]] == [2, 2]

    async def after(client):
        (lane_a, lane_b), (answer_a, answer_b) = held["lanes"], held["answers"]
        # lane-a's answer arrived before the restart: its receipt still moves the place.
        assert await ask(client, host, lane_a["binding_token"], received=answer_a["receipt"]) == {"new": 0}
        assert places(host) == {(lane_a["alias_id"], held["thread"]): (held["posts"][-1], 0)}
        # lane-b's answer was lost with the restart: asked for again, it is served whole.
        again = await ask(client, host, lane_b["binding_token"])
        assert again["threads"] == answer_b["threads"] and again["threads"][0]["first_visit"] is True

    play(host, before)
    play(host, after)  # a second dispatch over the same data directory: the host after a restart


def test_a_thread_the_caller_can_no_longer_read_is_not_served_again(host):
    held = {}

    async def readable(client):
        held["thread"] = await board(client, host)
        held["seq"], _ = await post(client, host, held["thread"], "Posted while guests read the board.")
        held["lanes"] = [await claim(client, host), await claim(client, host, "lane-b")]
        held["answers"] = [await ask(client, host, lane["binding_token"]) for lane in held["lanes"]]
        assert places(host) == {}, "a place moved with no receipt"
        assert [answer["new"] for answer in held["answers"]] == [1, 1]

    async def revoked(client):
        (lane_a, lane_b), (answer_a, _) = held["lanes"], held["answers"]
        refused(await tool(client, host, "read_history", {"conversation_id": held["thread"]}), "not_a_participant")
        # lane-b's answer never arrived. Asked for again, it is not served: the thread is not the caller's to read.
        # lane-a's answer did arrive, and its receipt serves nothing either. Neither call writes anything.
        written = stored(host)
        assert await ask(client, host, lane_b["binding_token"]) == {"new": 0}
        assert await ask(client, host, lane_a["binding_token"], received=answer_a["receipt"]) == {"new": 0}
        assert stored(host) == written and places(host) == {}, "a call wrote about a thread its caller cannot read"

    async def restored(client):
        (lane_a, lane_b), (answer_a, _) = held["lanes"], held["answers"]
        newer, _ = await post(client, host, held["thread"], "Posted after access came back.")
        # With the thread readable again, lane-a's receipt counts: it is served only the newer post.
        (entry,) = (await ask(client, host, lane_a["binding_token"], received=answer_a["receipt"]))["threads"]
        assert seqs(entry) == [newer] and "first_visit" not in entry, "a confirmed post was served again"
        assert places(host) == {(lane_a["alias_id"], held["thread"]): (held["seq"], 0)}
        # lane-b never had a receipt: its first answer comes again, whole, with what followed.
        (entry,) = (await ask(client, host, lane_b["binding_token"]))["threads"]
        assert seqs(entry) == [held["seq"], newer] and entry["first_visit"] is True, "the lost answer was dropped"

    play(host, readable)
    switched_on(host, guest_sees_all=False)
    play(host, revoked)
    switched_on(host)
    play(host, restored)


def test_an_alias_that_posts_in_a_thread_the_read_has_not_shown_it_is_served_the_replies_to_that_post(
    host, monkeypatch
):
    monkeypatch.setattr(for_you, "JOIN_POSTS", 2)

    async def scenario(client):
        seen = await board(client, host)
        await post(client, host, seen, "Before the alias arrived.")
        lane, other = await claim(client, host), await claim(client, host, "lane-b")
        token = lane["binding_token"]
        assert (await feed(client, host, token))["new"] == 1 and await feed(client, host, token) == {"new": 0}

        # A thread made after the alias's last read. The alias posts in it before any read has shown it the
        # thread, and the post keeps a place: one first window, here two posts, before its own seq.
        unmet = await board(client, host, "notes")
        opening = [(await post(client, host, unmet, f"Opening {n}."))[0] for n in range(3)]
        own, own_id = await post(client, host, unmet, "Who reviews the parser?", "guest", token=token)
        assert places(host).get((lane["alias_id"], unmet)) == (opening[0], 1), "a post in an unmet thread kept no place"
        # The reply is followed by more posts than a first window holds. It is served all the same. The answer
        # starts two posts before the alias's own, not at the thread's newest two and not one post earlier.
        reply, _ = await post(client, host, unmet, "The worker does.", reply_to=own_id)
        later = [(await post(client, host, unmet, f"Later {n}.", role="worker"))[0] for n in range(3)]
        back = await feed(client, host, token)
        (entry,) = back.get("threads", [])
        assert reply in seqs(entry), "a reply to the alias's own post was passed over"
        assert f"{reply} | planner | answers your {own} | The worker does." in entry["posts"]
        assert (entry["after_seq"], seqs(entry)) == (opening[0], [*opening[1:], reply, *later])
        assert "first_visit" not in entry and back["new"] == 6
        assert await feed(client, host, token) == {"new": 0}

        # With a place in the thread, another post of its own keeps nothing more. Nothing else is new there, so
        # the next read offers nothing and moves the place past that post at once.
        written = stored(host)
        again, _ = await post(client, host, unmet, "Thanks.", "guest", token=token)
        assert stored(host) == written, "a post in a thread the alias has a place in wrote something"
        assert await feed(client, host, token) == {"new": 0}
        assert places(host)[lane["alias_id"], unmet] == (again, 1)

        # The alias posts twice in a thread before it reads, with a reply to the first post and a first window of
        # other posts in between. The place stays where the first post put it. Moved to the second post's window,
        # it would lie past that reply.
        twice = await board(client, host, "plans")
        asked, asked_id = await post(client, host, twice, "Who reviews the lexer?", "guest", token=token)
        answered, _ = await post(client, host, twice, "The planner does.", reply_to=asked_id)
        between = [(await post(client, host, twice, f"Between {n}.", role="worker"))[0] for n in range(2)]
        await post(client, host, twice, "Noted.", "guest", token=token)
        assert places(host)[lane["alias_id"], twice] == (0, 1), "a second post moved the place the first one kept"
        (entry,) = (await feed(client, host, token))["threads"]
        assert entry["posts"][0] == f"{answered} | planner | answers your {asked} | The planner does."
        assert (entry["after_seq"], seqs(entry)) == (0, [answered, *between])
        assert await feed(client, host, token) == {"new": 0}

        # Another alias was answered about the thread and has not passed the receipt back. Its post keeps
        # nothing: the offer already starts before the post, and asking again serves the same first window with
        # the reply in it.
        offered = await ask(client, host, other["binding_token"], topic="notes")
        (first,) = offered["threads"]
        written = stored(host)
        mine, mine_id = await post(client, host, unmet, "I can review too.", "guest", token=other["binding_token"])
        assert stored(host) == written, "a post in a thread the alias has an offer in wrote something"
        answer, _ = await post(client, host, unmet, "Then take the lexer.", reply_to=mine_id)
        for n in range(3):
            await post(client, host, unmet, f"Later still {n}.", role="worker")
        (entry,) = (await ask(client, host, other["binding_token"], topic="notes"))["threads"]
        assert (entry["after_seq"], entry.get("first_visit")) == (first["after_seq"], True)
        assert f"{answer} | planner | answers your {mine} | Then take the lexer." in entry["posts"]

    play(host, scenario)


def test_a_post_made_with_the_switch_off_keeps_nothing_and_a_later_post_still_reaches_its_reply(
    guest_host,  # noqa: F811
    monkeypatch,
):
    monkeypatch.setattr(for_you, "JOIN_POSTS", 2)
    host = switched_on(guest_host)
    held = {}

    async def on(client):
        # The host starts with the read on, which makes the tables. The alias neither reads nor posts yet.
        held["thread"] = await board(client, host)
        held["opening"] = [(await post(client, host, held["thread"], f"Opening {n}."))[0] for n in range(3)]
        held["lane"] = await claim(client, host)

    async def off(client):
        token = held["lane"]["binding_token"]
        held["asked_seq"], held["asked"] = await post(
            client, host, held["thread"], "Who reviews the parser?", "guest", token=token
        )
        nothing = {"for_you_places": [], "for_you_offers": []}
        assert stored(host) == nothing, "a post made with the read switched off kept a place"

    async def back_on(client):
        thread, lane = held["thread"], held["lane"]
        token = lane["binding_token"]
        reply, _ = await post(client, host, thread, "The worker does.", reply_to=held["asked"])
        # The alias posts again before it has read. That post keeps a place two posts before itself, which is
        # before the reply: a place at the post itself would lie past the reply, and no read would serve it.
        own, _ = await post(client, host, thread, "Thanks.", "guest", token=token)
        assert places(host) == {(lane["alias_id"], thread): (own - 3, 1)}
        later = [(await post(client, host, thread, f"Later {n}.", role="worker"))[0] for n in range(3)]
        (entry,) = (await feed(client, host, token)).get("threads", [])
        assert entry["posts"][0] == f"{reply} | planner | answers your {held['asked_seq']} | The worker does."
        assert (entry["after_seq"], seqs(entry)) == (own - 3, [reply, *later])

    play(host, on)
    switched_on(host, enabled=False)
    play(host, off)
    switched_on(host)
    play(host, back_on)


def test_a_post_does_not_fail_where_the_tables_were_never_made_or_are_another_builds(guest_host):  # noqa: F811
    host = switched_on(guest_host, enabled=False)
    held = {}

    async def off(client):
        held["thread"] = await board(client, host)
        held["lane"] = await claim(client, host)

    play(host, off)
    switched_on(host)
    # Below the tool layer. A host makes the tables when it starts with the read on, so a post through MCP always
    # finds them. This is a post on a connection whose config has the switch on and whose host never started.
    identity = {key: held["lane"][key] for key in ("alias_id", "alias", "code")} | {"effective_role": "guest"}
    conn = store.connect(host.config.db_path)
    try:
        sent, failure = None, None
        try:
            sent = conversations.send(
                conn,
                host.config,
                sender="guest",
                conversation_id=held["thread"],
                text="Posted with no table to keep a place in.",
                identity=identity,
            )
        except Exception as error:  # any failure of the post is the defect
            failure = error
        assert failure is None and sent is not None and sent["created"] is True, f"the post failed: {failure!r}"
        assert not [name for name in ("for_you_places", "for_you_offers") if conn.table_exists(name)]
        # A places table as an earlier build of the read made it: `visited_at` where this build has `moved_at`.
        with conn.transaction():
            conn.execute(
                "CREATE TABLE for_you_places (alias_id TEXT NOT NULL, conversation_id TEXT NOT NULL,"
                " seen_seq INTEGER NOT NULL, posted INTEGER NOT NULL, visited_at REAL NOT NULL,"
                " PRIMARY KEY (alias_id, conversation_id))"
            )
    finally:
        conn.close()

    async def other_build(client):
        # Through MCP, on a host that started with the read on and that table in its way. The post is stored,
        # and nothing is kept in a table this build does not know.
        posting = {"conversation_id": held["thread"], "text": "Posted.", "token": held["lane"]["binding_token"]}
        sent = await call(client, host, "send_message", posting, "guest")
        assert sent.get("created") is True, f"the post failed: {sent}"
        history = await call(client, host, "read_history", {"conversation_id": held["thread"]}, "planner")
        assert sent["message_id"] in [item["message_id"] for item in history["messages"]], "the post was not stored"
        assert stored(host)["for_you_places"] == []

    play(host, other_build)


def test_a_place_is_passed_over_only_for_its_tables_and_any_other_database_failure_is_raised(host):
    """Below the tool layer. The place a post keeps is written directly, on a database with no room for it."""

    held = {}

    async def started(client):  # the host starts with the read on, which makes the tables
        held["thread"] = await board(client, host)

    play(host, started)
    conn = store.connect(host.config.db_path)
    try:
        pages = conn.execute("PRAGMA page_count").fetchone()[0]
        conn.execute(f"PRAGMA max_page_count = {pages}")
        with pytest.raises(OperationalError) as full:
            for_you.place_before_own_post(conn, "a" * 4_000_000, held["thread"], 1)
        assert full.value.sqlite_errorname == "SQLITE_FULL", full.value
    finally:
        conn.close()


def test_a_topic_narrows_the_answer_and_a_receipt_counts_for_every_thread_its_answer_held(host):
    async def scenario(client):
        reviews, notes = await board(client, host), await board(client, host, "notes")
        in_reviews, _ = await post(client, host, reviews, "Posted under reviews.")
        in_notes, _ = await post(client, host, notes, "Posted under notes.")
        lane = await claim(client, host)
        token = lane["binding_token"]

        # Narrowed to one topic, the answer holds only that topic's thread, and nothing is kept for the other.
        narrowed = await ask(client, host, token, topic="notes")
        assert [entry["conversation_id"] for entry in narrowed.get("threads", [])] == [notes], narrowed
        assert [row[:2] for row in stored(host)["for_you_offers"]] == [(lane["alias_id"], notes)]
        # An answer over both threads, then its receipt on a call narrowed to one: both places move.
        both = await ask(client, host, token)
        assert {entry["conversation_id"] for entry in both["threads"]} == {reviews, notes}
        assert await ask(client, host, token, topic="notes", received=both["receipt"]) == {"new": 0}
        assert places(host) == {(lane["alias_id"], reviews): (in_reviews, 0), (lane["alias_id"], notes): (in_notes, 0)}

    play(host, scenario)


def test_the_audit_line_names_a_topic_only_as_the_listing_resolved_it(host):
    async def scenario(client):
        thread = await board(client, host, "notes")
        await post(client, host, thread, "Posted under notes.")
        token = (await claim(client, host))["binding_token"]

        # A well-formed topic is written with the id of the topic the listing read.
        assert (await ask(client, host, token, topic="notes"))["new"] == 1
        line = last_line(host)
        assert (line["tool"], line["outcome"]) == ("read_for_you", "ok"), line
        assert (line.get("topic"), line.get("topic_id")) == ("notes", topic_ids(host)["notes"]), line
        # Anything else sent as `topic` is not copied into the line. This is not a topic path, and not a secret
        # the line would drop for another reason.
        mistaken = await ask(client, host, token, topic="Not A Topic!")
        line = last_line(host)
        assert "error" in mistaken and (line["tool"], line["outcome"] == "ok") == ("read_for_you", False), line
        assert "Not A Topic" not in json.dumps(line) and "topic" not in line, "the audit line copied a raw topic"

    play(host, scenario)


def test_two_calls_for_one_alias_at_the_same_moment_lose_nothing_and_move_no_place_back(host, monkeypatch):
    """In-process dispatch runs one tool call at a time, so the overlap is made here: while the outer call, sent
    through MCP, is choosing its lines, other calls for the same alias run whole, one after another, each on its
    own connection below the tool layer. The outer call has read its places and offers by then and has not yet
    written. `inner["armed"]` lists what each inner call passes as `received`; LAST is the receipt of the inner
    answer before it."""
    inner: dict = {}
    choose = for_you._choose

    def overlapped(scans, alias_id, limit):
        for received in inner.pop("armed", ()):
            conn = store.connect(host.config.db_path)
            try:
                inner["answer"] = for_you.read(
                    conn,
                    host.config,
                    "guest",
                    inner["identity"],
                    received=inner["answer"]["receipt"] if received is LAST else received,
                )
            finally:
                conn.close()
        return choose(scans, alias_id, limit)

    monkeypatch.setattr(for_you, "_choose", overlapped)

    async def scenario(client):
        thread = await board(client, host)
        first = [(await post(client, host, thread, f"First {n}."))[0] for n in range(2)]
        lane = await claim(client, host)
        token, place = lane["binding_token"], (lane["alias_id"], thread)
        inner["identity"] = {key: lane[key] for key in ("alias_id", "alias", "code")} | {"effective_role": "guest"}

        # Two reads overlap. Both answer with the same posts; the outer call's offer is the one that stands.
        inner["armed"] = [None]
        outer = await ask(client, host, token)
        assert inner["answer"]["threads"] == outer["threads"] and seqs(outer["threads"][0]) == first
        assert await ask(client, host, token, received=outer["receipt"]) == {"new": 0}
        assert places(host) == {place: (first[-1], 0)}

        # A read overlaps a call that passes a receipt. The read ran before the receipt was saved, so it answers
        # from the old place and replaces the offer the outer call is confirming. The receipt still counts.
        second, _ = await post(client, host, thread, "Second.")
        offered = await ask(client, host, token)
        third, _ = await post(client, host, thread, "Third.")
        inner["armed"] = [None]
        outer = await ask(client, host, token, received=offered["receipt"])
        assert seqs(inner["answer"]["threads"][0]) == [second, third] and seqs(outer["threads"][0]) == [third]
        assert places(host) == {place: (second, 0)}

        # The other way round: the inner call passes the receipt, after the outer call has read its places. The
        # outer call serves the post again, which is a repeat and not a loss, and its receipt moves nothing back.
        inner["armed"] = [outer["receipt"]]
        outer = await ask(client, host, token)
        assert inner["answer"] == {"new": 0} and seqs(outer["threads"][0]) == [third]
        assert places(host) == {place: (third, 0)}
        assert await ask(client, host, token, received=outer["receipt"]) == {"new": 0}
        assert places(host) == {place: (third, 0)}

        # A write that would move a place back. The outer call confirms an answer that ended at the fourth post.
        # Before it saves, two calls run whole: a read that is answered through the fifth post, and the call that
        # confirms that read. The place is at the fifth post when the outer call saves the fourth, and stays there.
        fourth, _ = await post(client, host, thread, "Fourth.")
        offered = await ask(client, host, token)
        fifth, _ = await post(client, host, thread, "Fifth.")
        inner["armed"] = [None, LAST]
        outer = await ask(client, host, token, received=offered["receipt"])
        assert inner["answer"] == {"new": 0} and seqs(outer["threads"][0]) == [fifth]
        assert places(host) == {place: (fifth, 0)}, "a call that finished late moved a place back"
        assert await ask(client, host, token, received=outer["receipt"]) == {"new": 0}
        assert places(host) == {place: (fifth, 0)}

    play(host, scenario)


def test_replies_come_before_the_limit_and_everything_else_is_served_or_counted(host):
    async def scenario(client):
        mine, quiet = await board(client, host), await board(client, host, "notes")
        lane = await claim(client, host)
        token = lane["binding_token"]
        asked_seq, asked = await post(client, host, mine, "Who owns the parser?", "guest", token=token)
        await post(client, host, quiet, "Before the alias arrived.")
        assert (await feed(client, host, token))["new"] == 1
        # The alias met that thread by posting in it. Nothing by anyone else is in it yet, so the read offered
        # nothing there and moved the place its post had kept to that post.
        assert places(host) == {(lane["alias_id"], mine): (asked_seq, 1)}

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
            assert len(step.get("threads", [])) == 1, "one call met more than one whole first window, or none"
            (entry,) = step["threads"]
            assert entry["first_visit"] is True and len(entry["posts"]) == 2 and step["new"] == 2, step
            assert step.get("more") is (True if n < 2 else None), step
            met.append(entry["conversation_id"])
        assert set(met) == set(boards)
        assert await feed(client, host, newcomer) == {"new": 0}

    play(host, scenario)


def test_the_scan_bound_counts_the_posts_a_call_asks_for_not_the_posts_that_come_back(host, monkeypatch):
    monkeypatch.setattr(for_you, "JOIN_POSTS", 2)
    monkeypatch.setattr(for_you, "MAX_SCAN", 4)

    async def scenario(client):
        thread, quiet = await board(client, host), await board(client, host, "notes")
        for name in (thread, quiet):
            await post(client, host, name, "First.")
        token = (await claim(client, host))["binding_token"]
        assert (await feed(client, host, token))["new"] == 2 and await feed(client, host, token) == {"new": 0}

        # A thread is asked for no more posts than it has past its place. Each of the two has one, so each takes
        # one from the bound of four, not a page of it, and one call answers both.
        one_each = {name: [(await post(client, host, name, "One more."))[0]] for name in (thread, quiet)}
        step = await feed(client, host, token)
        assert {entry["conversation_id"]: seqs(entry) for entry in step.get("threads", [])} == one_each, step
        assert "more" not in step and await feed(client, host, token) == {"new": 0}
        late = [(await post(client, host, thread, f"Late {n}."))[0] for n in range(6)]

        # Every page of history now comes back cut to one post. The call asks for four posts, which is all it
        # may, and gets one. It stops there instead of asking three more times.
        monkeypatch.setattr(for_you.message_limits, "MAX_PAGE_BYTES", 1)
        step = await feed(client, host, token)
        assert [seqs(entry) for entry in step.get("threads", [])] == [late[:1]], "one call read past its bound"
        assert step.get("more") is True, step
        # Following `more` still serves every post, once and in order.
        served = late[:1]
        for _ in range(len(late)):
            if not step.get("more"):
                break
            step = await feed(client, host, token)
            served += seqs(step["threads"][0])
        assert served == late and "more" not in step, (served, step)
        assert await feed(client, host, token) == {"new": 0}

    play(host, scenario)


def test_a_thread_is_met_for_the_first_time_only_when_its_whole_window_fits_the_scan(guest_host, monkeypatch):  # noqa: F811
    monkeypatch.setattr(for_you, "JOIN_POSTS", 3)
    monkeypatch.setattr(for_you, "MAX_SCAN", 4)
    host = switched_on(guest_host, enabled=False)
    held = {}

    async def before(client):
        # The alias posts while the read is switched off, so the post keeps it no place in the thread.
        held["old"] = await board(client, host, "notes")
        held["lane"] = await claim(client, host)
        held["sent"] = {"token": held["lane"]["binding_token"], "request_id": messages.new_request_id()}
        held["asked_seq"], held["asked"] = await post(
            client, host, held["old"], "Who reviews the parser?", "guest", **held["sent"]
        )

    async def scenario(client):
        old, lane, asked_seq, asked = held["old"], held["lane"], held["asked_seq"], held["asked"]
        token = lane["binding_token"]
        # The same send, replayed now that the read is on, is still that old post and keeps no place either.
        again = {"conversation_id": old, "text": "Who reviews the parser?", **held["sent"]}
        replayed = await call(client, host, "send_message", again, "guest")
        assert (replayed["message_id"], replayed["created"]) == (asked, False), replayed
        assert stored(host) == {"for_you_places": [], "for_you_offers": []}, "a replayed send kept a place"
        reply, _ = await post(client, host, old, "The worker does.", reply_to=asked)
        newest, _ = await post(client, host, old, "Newest in the old thread.", role="worker")
        new = await board(client, host)
        fresh = [(await post(client, host, new, f"Fresh {n}."))[0] for n in range(3)]

        # The newer thread's first window takes three of the four posts one call may look at. One is left, which
        # is not room for the older thread's window: that thread waits, with no place, no offer and no entry.
        first = await feed(client, host, token)
        assert [entry["conversation_id"] for entry in first["threads"]] == [new] and first["more"] is True, first
        assert seqs(first["threads"][0]) == fresh and places(host) == {}
        assert [row[:2] for row in stored(host)["for_you_offers"]] == [(lane["alias_id"], new)]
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
        assert [(entry["conversation_id"], seqs(entry)) for entry in cut["threads"]] == [(new, fresh)], cut
        assert cut["more"] is True

    play(host, before)
    switched_on(host)
    play(host, scenario)


def test_a_first_visit_held_back_by_a_reply_that_does_not_fit_still_serves_that_reply(guest_host, monkeypatch):  # noqa: F811
    monkeypatch.setattr(for_you, "JOIN_POSTS", 1)
    host = switched_on(guest_host, enabled=False)
    made = {}

    async def before(client):
        # The alias posts in both threads while the read is switched off, so it has no place in either.
        made["old"], made["new"] = await board(client, host, "notes"), await board(client, host)
        made["lane"] = await claim(client, host)
        token = made["lane"]["binding_token"]
        _, made["asked_old"] = await post(client, host, made["old"], "Who reviews the parser?", "guest", token=token)
        _, made["asked_new"] = await post(client, host, made["new"], "Who reviews the lexer?", "guest", token=token)

    async def scenario(client):
        old, new, lane, asked_old, asked_new = (made[key] for key in ("old", "new", "lane", "asked_old", "asked_new"))
        token = lane["binding_token"]
        held, _ = await post(client, host, old, "The worker does.", reply_to=asked_old)
        served, _ = await post(client, host, new, "The planner does.", reply_to=asked_new)

        # Room for one line, and each thread's first window is a reply to the alias. The newer thread's reply gets
        # the line. The older thread is held just before its reply: a place there, and nothing offered.
        first = await feed(client, host, token, limit=1)
        assert [seqs(entry) for entry in first["threads"]] == [[served]] and first["more"] is True, first
        assert places(host) == {(lane["alias_id"], old): (held - 1, 0)}
        # The older thread moves on. Its first window is not worked out again, which would pass the reply over.
        after, _ = await post(client, host, old, "A later post.", role="worker")
        second = await feed(client, host, token, limit=1)
        (entry,) = second["threads"]
        assert (entry["conversation_id"], seqs(entry), entry["left_out"]) == (old, [held], 1), second
        assert entry["after_seq"] == held - 1 and entry["through_seq"] == after
        # The thread has a place by now, so this answer is not marked as a first visit.
        assert "first_visit" not in entry

    play(host, before)
    switched_on(host)
    play(host, scenario)


def test_a_reply_to_a_post_the_caller_cannot_read_says_so_and_names_nothing(host):
    async def scenario(client):
        thread = await board(client, host)
        _, parent = await post(client, host, thread, "A post that goes missing.")
        reply, _ = await post(client, host, thread, "An answer to it.", role="worker", reply_to=parent)
        conn = store.connect(host.config.db_path)
        try:
            lose(conn, parent)
        finally:
            conn.close()
        answer = await ask(client, host, (await claim(client, host))["binding_token"])
        (entry,) = answer["threads"]
        assert entry["posts"] == [f"{reply} | worker | answers a post you cannot read | An answer to it."]
        assert parent not in str(answer) and "goes missing" not in str(answer)

    play(host, scenario)


def test_a_caller_that_does_not_read_the_board_is_shown_nothing_and_a_role_alias_is_refused(tmp_path):
    """Where guests do not read the board, a guest alias gets no entry, no count, no place and no offer. An alias
    enrolled as a role is refused outright, though that role is in a thread: it posts as the role, so the read
    could not tell its own posts from the role's."""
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
        assert answer.get("error") == "forbidden" and "enrolled as a role" in answer["detail"], answer
        assert "For everyone" not in str(answer) and shared not in str(answer)
        assert stored(host) == {"for_you_places": [], "for_you_offers": []}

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
        # A guest alias posts with the switch off. The post is stored, and it makes no table either.
        token = (await claim(client, host, "lane-b"))["binding_token"]
        posted, _ = await post(client, host, await board(client, host, "notes"), "Posted.", "guest", token=token)
        assert posted >= 1
        conn = store.connect(host.config.db_path)
        try:
            made = [name for name in ("for_you_places", "for_you_offers") if conn.table_exists(name)]
            assert not made, "a host with the switch off made a table"
        finally:
            conn.close()

    play(host, off)
    switched_on(host)

    async def on(client):
        assert "read_for_you" in await listed(client)
        thread = await board(client, host)
        await post(client, host, thread, "Something to read.")
        assert await tool(client, host, "read_for_you") == {"error": "forbidden", "detail": BINDING_GONE}
        assert await ask(client, host, "not a token") == {"error": "forbidden", "detail": BINDING_GONE}
        core = await tool(client, host, "read_for_you", role="planner")
        assert core["error"] == "forbidden" and "binding token" in core["detail"], core
        told = await instructions(client)
        assert "read_for_you(" in told and "read_history(after_seq=0)" not in told, "a guest is told two ways to arrive"
        assert "`received`" in told, "a guest is not told to pass the receipt back"
        nothing = {"for_you_places": [], "for_you_offers": []}
        assert stored(host) == nothing, "a refused call kept a place or an offer"
        # The published numbers: the range and default of `limit`, and the bounds the reference states.
        tools = (await rpc(client, host, "tools/list", {}))["result"]["tools"]
        published = next(item for item in tools if item["name"] == "read_for_you")
        limit = published["inputSchema"]["properties"]["limit"]
        assert (limit["minimum"], limit["default"], limit["maximum"]) == (1, 20, 50), limit
        assert "received" in published["inputSchema"]["properties"] and "`received`" in published["description"]
        assert (for_you.JOIN_POSTS, for_you.MAX_SCAN, for_you.HEAD_CHARS) == (10, 1000, 160)
        token = (await claim(client, host))["binding_token"]
        for arguments in (
            {"limit": 0},
            {"limit": for_you.MAX_LINES + 1},
            {"limit": True},
            {"limit": "2"},
            {"received": ""},
            {"received": "r" * (for_you.RECEIPT_CHARS + 1)},
            {"received": 7},
        ):
            assert (await ask(client, host, token, **arguments)).get("error") == "invalid_request", arguments
        assert stored(host) == nothing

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
