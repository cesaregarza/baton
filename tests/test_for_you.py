"""The For You read: what an alias is shown when it arrives, what it is shown when it comes back, and what it is
never shown, through in-process MCP dispatch. Five things are done below the tool layer and say so where they
are: the one direct write, the calls that overlap another, the posts, reads and rename that land partway through
a call, a post on a host that never made the tables, and a start kept on a database that has no room for it.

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
* an alias that posts in a thread that has no start for it is answered from one first window before that post,
  so a reply to it is served however far the thread moves on, with the posts just before its own and no earlier
  one; that start is an offer of nothing and never a place; a post in a thread it has an offer in keeps nothing
  new, and a second post does not move the start the first one fixed;
* a thread's start is fixed once and saved before the thread is read, so a post or another call that lands partway
  through a call leaves every answer for the thread starting at the same post, and no answer that never arrived
  holds a post the next answer lacks; a thread that turns up while a call is fixing starts waits for the next call;
* a thread the alias met by posting counts as posted in even when a read stops before it reaches that post;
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
* a first visit starts `JOIN_POSTS` posts back from the thread's head; a read fixes a start only in a thread it
  reads in the same call, with whole pages or cut ones, and a thread its bound does not reach has no row until a
  later call reaches it and fixes its start then; the bound counts the unread posts of threads the alias has a
  place in ahead of a thread it has not met, from where a receipt has just put those places;
* one call asks the history read for a bounded number of posts, whatever comes back, so pages cut short by their
  byte cap do not let one call ask for more, on a first visit or after it; a first visit the bound stops partway
  is answered as far as it was read and continued by the next call, with no post passed over;
* a thread the bound leaves no room for is said to be waiting and is left as it was, with no place kept for it, and
  the scan goes on past it to a thread the call fixed a start in;
* the post a call holds back is held for every thread its bound reaches in which the alias has a start and no
  place, so an answer the bound cut is the same answer when it is asked for again with nothing changed; the
  threads the call itself fixed a start in come first, and are read even when a post between its two passes
  brings in another;
* a reply to a post the caller cannot read says so and names nothing;
* a guest alias on a host whose guests do not read the board gets no entry, no count, no place and no offer, and
  an alias enrolled as a role is refused;
* the audit line names a topic as the listing the answer came from resolved it, with its id, and copies nothing
  else a caller sends as `topic`; a start the call fixed stays when the thread has left its listing before it
  is read, and a later call reads the thread from there;
* the tool is offered only with `[for_you] enabled = true`, needs a live binding, and keeps no table while off;
* with the switch on the server instructions give guests one way to arrive, not two.
"""

from __future__ import annotations

import json
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest
import test_per_call_identity as identity_support
from test_aliases import guest_host, rpc  # noqa: F401 -- guest_host is the synthetic credential fixture
from test_guest_posting import board, call, claim
from test_index_writer import lose
from test_topic_audit_and_surface import last_line, topic_ids
from topic_grant_tools_support import play, refused, tool

from baton import cli, conversations, for_you, for_you_signals, messages, topics
from baton import config as config_module
from baton.agents.thread import Thread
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


def offers(host):
    """Each offer as (after_seq, through_seq, receipt, posted)."""
    conn = store.connect(host.config.db_path)
    try:
        return {
            (row["alias_id"], row["conversation_id"]): tuple(
                row[column] for column in ("after_seq", "through_seq", "receipt", "posted")
            )
            for row in conn.execute("SELECT * FROM for_you_offers")
        }
    finally:
        conn.close()


def start(seq, posted=1):
    """A thread's start as a post fixes it, or with `posted=0` a read: an offer that starts after `seq`, covers
    nothing, and has the empty receipt no call can pass."""
    return (seq, seq, "", posted)


def test_listing_work_grows_with_pages_instead_of_threads(host):
    with store.connection(host.config.db_path) as conn:
        created = []
        for count in (10, 100, 210):
            while len(created) < count:
                created.append(
                    conversations.create(
                        conn,
                        host.config,
                        actor="planner",
                        title=f"Project {len(created)}",
                        participants=["planner", "worker"],
                    )
                )
            statements = []
            conn.set_trace_callback(statements.append)
            try:
                listed = for_you._readable(conn, host.config, "guest", None, None)
            finally:
                conn.set_trace_callback(None)
            expected = sorted(created, key=conversations.page_cursor, reverse=True)
            assert [r["conversation_id"] for r in listed] == [r["conversation_id"] for r in expected]
            selects = [sql for sql in statements if sql.lstrip().upper().startswith("SELECT")]
            assert len(selects) <= 1 + count // conversations.MAX_LISTED, (count, len(selects))
        assert conversations.list_readable(conn, host.config, "guest", limit=1)[0]["participants"] == [
            "planner",
            "worker",
        ]


def test_an_alias_that_comes_back_is_served_only_what_is_new_to_it(host, monkeypatch):
    host.config = replace(host.config, search=replace(host.config.search, enabled=True))

    async def scenario(client):
        thread = await board(client, host)
        first, _ = await post(client, host, thread, "Plan for the review.\n\nSecond paragraph   with  spaces.")
        long_seq, long_id = await post(client, host, thread, "word " * 100, role="worker")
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
        opened = await call(
            client, host, "get_message", {"conversation_id": entry["conversation_id"], "seq": seqs(entry)[1]}
        )
        assert opened["message_id"] == long_id and opened["text"] == "word " * 100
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
        with store.connect_read_only(host.config.db_path) as conn:
            assert not conn.table_exists("for_you_impressions")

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
    host.config = replace(host.config, for_you=replace(host.config.for_you, telemetry_days=7))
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
        with store.connect_read_only(host.config.db_path) as conn:
            assert conn.execute("SELECT count(acknowledged_at) FROM for_you_impressions").one()[0] == 0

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
        with store.connect_read_only(host.config.db_path) as conn:
            confirmed = conn.execute("SELECT alias_id FROM for_you_impressions WHERE acknowledged_at IS NOT NULL")
            assert [row[0] for row in confirmed] == [lane_a["alias_id"]]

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
        # thread, and the post keeps a start: one first window, here two posts, before its own seq. The start is
        # an offer of nothing. It is not a place, because the alias has confirmed nothing there.
        unmet = await board(client, host, "notes")
        opening = [(await post(client, host, unmet, f"Opening {n}."))[0] for n in range(3)]
        own, own_id = await post(client, host, unmet, "Who reviews the parser?", "guest", token=token)
        kept = (lane["alias_id"], unmet)
        assert offers(host).get(kept) == start(opening[0]), "a post in an unmet thread kept no start"
        assert kept not in places(host), "a post gave the alias a place it never confirmed"
        # The reply is followed by more posts than a first window holds. It is served all the same. The answer
        # starts two posts before the alias's own, not at the thread's newest two and not one post earlier.
        reply, _ = await post(client, host, unmet, "The worker does.", reply_to=own_id)
        later = [(await post(client, host, unmet, f"Later {n}.", role="worker"))[0] for n in range(3)]
        back = await feed(client, host, token)
        (entry,) = back.get("threads", [])
        assert reply in seqs(entry), "a reply to the alias's own post was passed over"
        assert f"{reply} | planner | answers your {own} | The worker does." in entry["posts"]
        assert (entry["after_seq"], seqs(entry)) == (opening[0], [*opening[1:], reply, *later])
        # The alias has no place in the thread yet, so the answer is marked as a first visit like any other.
        assert entry["first_visit"] is True and back["new"] == 6
        assert await feed(client, host, token) == {"new": 0}

        # The alias has been answered about the thread, so another post of its own keeps nothing more. Nothing
        # else is new there, so the next read offers nothing and moves the place past that post at once.
        written = stored(host)
        again, _ = await post(client, host, unmet, "Thanks.", "guest", token=token)
        assert stored(host) == written, "a post in a thread the alias was answered about wrote something"
        assert await feed(client, host, token) == {"new": 0}
        assert places(host)[lane["alias_id"], unmet] == (again, 1)

        # The alias posts twice in a thread before it reads, with a reply to the first post and a first window of
        # other posts in between. The start stays where the first post put it. Moved to the second post's window,
        # it would lie past that reply.
        twice = await board(client, host, "plans")
        asked, asked_id = await post(client, host, twice, "Who reviews the lexer?", "guest", token=token)
        answered, _ = await post(client, host, twice, "The planner does.", reply_to=asked_id)
        between = [(await post(client, host, twice, f"Between {n}.", role="worker"))[0] for n in range(2)]
        await post(client, host, twice, "Noted.", "guest", token=token)
        assert offers(host)[lane["alias_id"], twice] == start(0), "a second post moved the start the first one kept"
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
    nothing = {"for_you_places": [], "for_you_offers": []}

    async def on(client):
        # The host starts with the read on, which makes the tables. The alias neither reads nor posts yet.
        held["thread"] = await board(client, host)
        held["opening"] = [(await post(client, host, held["thread"], f"Opening {n}."))[0] for n in range(3)]
        held["lane"] = await claim(client, host)

    async def off(client):
        held["sent"] = {"token": held["lane"]["binding_token"], "request_id": messages.new_request_id()}
        held["asked_seq"], held["asked"] = await post(
            client, host, held["thread"], "Who reviews the parser?", "guest", **held["sent"]
        )
        assert stored(host) == nothing, "a post made with the read switched off kept a place"

    async def back_on(client):
        thread, lane = held["thread"], held["lane"]
        token = lane["binding_token"]
        # The same send, replayed now that the read is on, is still that old post and fixes no start either.
        again = {"conversation_id": thread, "text": "Who reviews the parser?", **held["sent"]}
        replayed = await call(client, host, "send_message", again, "guest")
        assert (replayed["message_id"], replayed["created"]) == (held["asked"], False), replayed
        assert stored(host) == nothing, "a replayed send fixed a start"
        reply, _ = await post(client, host, thread, "The worker does.", reply_to=held["asked"])
        # The alias posts again before it has read. That post keeps a start two posts before itself, which is
        # before the reply: a start at the post itself would lie past the reply, and no read would serve it.
        own, _ = await post(client, host, thread, "Thanks.", "guest", token=token)
        assert offers(host) == {(lane["alias_id"], thread): start(own - 3)} and places(host) == {}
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
        # Through MCP, on a host that started with the read on and that table in its way. The post is stored and
        # keeps its start. The send neither reads nor writes the places table, so its shape cannot fail a post.
        posting = {"conversation_id": held["thread"], "text": "Posted.", "token": held["lane"]["binding_token"]}
        sent = await call(client, host, "send_message", posting, "guest")
        assert sent.get("created") is True, f"the post failed: {sent}"
        history = await call(client, host, "read_history", {"conversation_id": held["thread"]}, "planner")
        assert sent["message_id"] in [item["message_id"] for item in history["messages"]], "the post was not stored"
        assert stored(host)["for_you_places"] == []
        assert offers(host) == {(held["lane"]["alias_id"], held["thread"]): start(0)}

    play(host, other_build)


def test_a_start_is_passed_over_only_where_its_table_is_missing_and_any_other_database_failure_is_raised(host):
    """Below the tool layer. The start a post keeps is written directly, on a database with no room for it."""

    held = {}

    async def started(client):  # the host starts with the read on, which makes the tables
        held["thread"] = await board(client, host)

    play(host, started)
    conn = store.connect(host.config.db_path)
    try:
        pages = conn.execute("PRAGMA page_count").fetchone()[0]
        conn.execute(f"PRAGMA max_page_count = {pages}")
        with pytest.raises(OperationalError) as full:
            for_you.start_before_own_post(conn, "a" * 4_000_000, held["thread"], 1)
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


def test_the_audit_line_names_a_topic_only_as_the_listing_resolved_it(host, monkeypatch):
    listing = for_you._readable
    then: list = []

    def listed(conn, config, role, topic, seen):
        found = listing(conn, config, role, topic, seen)
        while then:
            then.pop()()
        return found

    monkeypatch.setattr(for_you, "_readable", listed)

    def moved_away():
        """Below the tool layer: the topic is renamed on its own connection, partway through the call, by a
        planner that this one config lets change topics."""
        planner = replace(host.config.roles["planner"], can_create_topics=True)
        conn = store.connect(host.config.db_path)
        try:
            topics.rename(
                conn,
                replace(host.config, roles={**host.config.roles, "planner": planner}),
                actor="planner",
                path="plans",
                new_path="shelved",
            )
        finally:
            conn.close()

    async def scenario(client):
        thread = await board(client, host, "notes")
        await post(client, host, thread, "Posted under notes.")
        shelved = await board(client, host, "plans")
        only, _ = await post(client, host, shelved, "Posted under plans.")
        lane = await claim(client, host)
        token, alias = lane["binding_token"], lane["alias_id"]

        # A well-formed topic is written with the id of the topic the listing read.
        assert (await ask(client, host, token, topic="notes"))["new"] == 1
        line = last_line(host)
        assert (line["tool"], line["outcome"]) == ("read_for_you", "ok"), line
        assert (line.get("topic"), line.get("topic_id")) == ("notes", topic_ids(host)["notes"]), line
        # A call that meets a thread lists twice: once to fix the start, once to answer. The topic is renamed in
        # between, so the listing the answer comes from finds no topic at that path and no thread. The line names
        # the path and no id: the id the first listing read is not the answer's.
        then.append(moved_away)
        assert await ask(client, host, token, topic="plans") == {"new": 0}
        line = last_line(host)
        assert (line["tool"], line["outcome"], line.get("topic")) == ("read_for_you", "ok", "plans"), line
        assert "topic_id" not in line, "the audit line named a topic the answer's listing did not read"
        # The first listing held the thread, and the call fixed its start before the rename. The answer's listing
        # no longer holds it, so the call did not read it. The start stays, with no place, and a call whose
        # listing holds the thread reads it from there.
        assert offers(host)[alias, shelved] == start(0, posted=0) and (alias, shelved) not in places(host)
        (entry,) = (await ask(client, host, token, topic="shelved"))["threads"]
        assert (entry["conversation_id"], seqs(entry), entry.get("first_visit")) == (shelved, [only], True)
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


def test_a_post_or_a_call_that_lands_partway_through_a_call_leaves_one_start_and_loses_nothing(
    guest_host,  # noqa: F811
    monkeypatch,
):
    """Below the tool layer, for the reason the overlap test gives: in-process dispatch runs one tool call at a
    time. The outer read goes through MCP and is stopped at one of two points, where other work for the same
    alias runs whole, each piece on its own connection. `stage["listed"]` runs when the outer call has listed its
    threads for the first time and has fixed no start yet. `stage["scanned"]` runs when it has read the threads it
    answers and has not yet saved. The work is posts and, in the third part, another whole read, whose save is
    held and lands just after the outer call's, as it would for a call that was slower to write. In the last part
    the post is the alias's own, in a thread the call listed empty."""
    monkeypatch.setattr(for_you, "JOIN_POSTS", 2)
    host = switched_on(guest_host, enabled=False)
    held: dict = {}
    stage: dict = {}
    readable, choose, record = for_you._readable, for_you._choose, for_you._record

    def direct(run):
        conn = store.connect(host.config.db_path)
        try:
            return run(conn)
        finally:
            conn.close()

    def sends(thread, sender, text, identity=None):
        def step():
            direct(
                lambda conn: conversations.send(
                    conn, host.config, sender=sender, conversation_id=thread, text=text, identity=identity
                )
            )

        return step

    def reads_and_saves_late(topic):
        def step():
            stage["hold"] = True
            stage["inner"] = direct(
                lambda conn: for_you.read(conn, host.config, "guest", held["identity"], topic=topic)
            )

        return step

    def listed(conn, config, role, topic, seen):
        found = readable(conn, config, role, topic, seen)
        for step in stage.pop("listed", ()):
            step()
        return found

    def scanned(scans, alias_id, limit):
        for step in stage.pop("scanned", ()):
            step()
        return choose(scans, alias_id, limit)

    def save(conn, moves, offered):
        if stage.pop("hold", False):
            stage["late"] = (moves, offered)
            return
        record(conn, moves, offered)
        if "late" in stage:
            late = stage.pop("late")
            direct(lambda own: record(own, *late))

    monkeypatch.setattr(for_you, "_readable", listed)
    monkeypatch.setattr(for_you, "_choose", scanned)
    monkeypatch.setattr(for_you, "_record", save)

    async def before(client):
        # The alias posts in three threads while the read is switched off, so it has no row in any of them.
        held["lane"] = lane = await claim(client, host)
        held["identity"] = {key: lane[key] for key in ("alias_id", "alias", "code")} | {"effective_role": "guest"}
        for topic in ("reviews", "notes", "plans"):
            thread = await board(client, host, topic)
            asked = await post(client, host, thread, "Who reviews the parser?", "guest", token=lane["binding_token"])
            held[topic] = (thread, *asked)

    async def scenario(client):
        identity, token = held["identity"], held["lane"]["binding_token"]
        alias = held["lane"]["alias_id"]

        async def opened(topic):
            """A reply to the alias's old post, then one more post: the two posts a first window holds."""
            thread, asked, asked_id = held[topic]
            reply, _ = await post(client, host, thread, "The planner does.", reply_to=asked_id)
            newest, _ = await post(client, host, thread, "Noted.", role="worker")
            return thread, asked, reply, newest, f"{reply} | planner | answers your {asked} | The planner does."

        # A post while the answer is on its way. The read has fixed the thread's start and read the thread when
        # someone else posts and then the alias does. The read's answer never arrives. The post found a start and
        # left it, and gave the alias no place, so asking again serves the lost answer whole, reply included, with
        # what came after. This comes out as the read first and then the post.
        thread, asked, reply, newest, line = await opened("reviews")
        saved: dict = {}
        stage["scanned"] = [
            lambda: saved.update(offers(host)),
            sends(thread, "worker", "Meanwhile."),
            sends(thread, "guest", "Thanks.", identity),
        ]
        (lost,) = (await ask(client, host, token, topic="reviews"))["threads"]
        assert saved == {(alias, thread): start(asked, posted=0)}, "the start a read fixed was not an offer of nothing"
        assert (lost["after_seq"], seqs(lost)) == (asked, [reply, newest])
        assert places(host) == {}, "a post gave the alias a place while its first answer was unconfirmed"
        retry = await ask(client, host, token, topic="reviews")
        (again,) = retry["threads"]
        assert line in again["posts"], "a post made while a first answer was on its way put the alias past a reply"
        assert (again["after_seq"], seqs(again)) == (asked, [reply, newest, newest + 1])
        assert again["first_visit"] is True
        assert await ask(client, host, token, topic="reviews", received=retry["receipt"]) == {"new": 0}

        # The same two posts, earlier: the read has listed the thread and has fixed no start. The alias's post
        # fixes it, two posts before itself, and the read finds that start and leaves it. This comes out as the
        # post first and then the read: the answer begins where the post put it, and the reply to the alias's old
        # post, made with the read off, lies before the start and is in no answer. The answer never arrives, and
        # asking again serves the same one. It held no post that the next answer lacks.
        thread, asked, reply, newest, line = await opened("notes")
        stage["listed"] = [sends(thread, "worker", "Meanwhile."), sends(thread, "guest", "Thanks.", identity)]
        (lost,) = (await ask(client, host, token, topic="notes"))["threads"]
        assert offers(host)[alias, thread][0] == reply, "a read moved the start a post had fixed"
        (again,) = (await ask(client, host, token, topic="notes"))["threads"]
        assert set(lost["posts"]) <= set(again["posts"]), "an answer that never arrived held a post the next one lacks"
        assert again == lost and (lost["after_seq"], seqs(lost)) == (reply, [newest, newest + 1])
        assert line not in lost["posts"] and (alias, thread) not in places(host)

        # Two calls. The outer one has listed the thread and fixed no start when someone else posts and a second
        # call runs whole: it fixes the start, two posts back from the head it sees, and answers. The outer call
        # finds that start and leaves it, though the head it listed would have put the start one post earlier. So
        # both answers start at the same post and hold the same posts. The outer answer never arrives. The inner
        # one saves last, arrives, and its receipt comes back: nothing the lost answer held is passed over.
        thread, asked, reply, newest, line = await opened("plans")
        stage["listed"] = [sends(thread, "worker", "Meanwhile."), reads_and_saves_late("plans")]
        (lost,) = (await ask(client, host, token, topic="plans"))["threads"]
        (later,) = stage["inner"]["threads"]
        assert (lost["after_seq"], later["after_seq"]) == (reply, reply), "two calls that overlap started apart"
        assert set(lost["posts"]) <= set(later["posts"]), "an answer that never arrived held a post no other did"
        assert lost == later and seqs(later) == [newest, newest + 1]
        assert await ask(client, host, token, topic="plans", received=stage["inner"]["receipt"]) == {"new": 0}
        assert places(host)[alias, thread] == (newest + 1, 0)

        # A thread gets its first post while a call is fixing starts. The call listed it empty, so it fixed no
        # start for it, and it works none out in passing: the thread waits, the answer says there is more, and
        # the next call fixes its start and serves it.
        known, empty = await board(client, host, "fresh"), await board(client, host, "fresh")
        first, _ = await post(client, host, known, "Already here.")
        stage["listed"] = [sends(empty, "worker", "First post.")]
        answer = await ask(client, host, token, topic="fresh")
        assert [(entry["conversation_id"], seqs(entry)) for entry in answer["threads"]] == [(known, [first])]
        assert answer.get("more") is True and (alias, empty) not in offers(host), "a thread with no start was read"
        rest = await ask(client, host, token, topic="fresh", received=answer["receipt"])
        assert [(entry["conversation_id"], seqs(entry)) for entry in rest["threads"]] == [(empty, [1])]
        assert rest["threads"][0]["first_visit"] is True and "more" not in rest

        # The same again, with the thread that turns up listed last and no room to spare. It has no row, so no
        # post of the bound is held back for it: the thread before it has two posts, every page comes back cut to
        # one, and the three posts that reading them asks for are all this call may ask for.
        late, busy = await board(client, host, "queue"), await board(client, host, "queue")
        both = [(await post(client, host, busy, f"Already here {n}."))[0] for n in range(2)]
        stage["listed"] = [sends(late, "worker", "First post.")]
        with monkeypatch.context() as patch:
            patch.setattr(for_you, "MAX_SCAN", 3)
            patch.setattr(for_you.message_limits, "MAX_PAGE_BYTES", 1)
            answer = await ask(client, host, token, topic="queue")
        assert [(entry["conversation_id"], seqs(entry)) for entry in answer["threads"]] == [(busy, both)]
        assert answer.get("more") is True and (alias, late) not in offers(host), "a post was held for no row"

        # The alias itself posts in a thread the call listed empty, between the call's two passes. One call may
        # ask for two posts here. The first pass reaches the threads on either side of the empty one and fixes a
        # start in each. By the second pass the post has fixed a start in the middle thread too, so the bound now
        # reaches that thread and no longer the last. The two posts held back are still the ones for the threads
        # this call gave a row: both are read, and the thread between them waits as its post left it.
        below, between, above = [await board(client, host, "drafts") for _ in range(3)]
        lone = {name: [(await post(client, host, name, "Only post."))[0]] for name in (above, below)}
        stage["listed"] = [sends(between, "guest", "A post of my own.", identity)]
        with monkeypatch.context() as patch:
            patch.setattr(for_you, "MAX_SCAN", 2)
            answer = await ask(client, host, token, topic="drafts")
        assert {entry["conversation_id"]: seqs(entry) for entry in answer.get("threads", [])} == lone, answer
        assert answer.get("more") is True and offers(host)[alias, between] == start(0)
        assert (alias, between) not in places(host), "a thread the call had no room for was read"

    play(host, before)
    switched_on(host)
    play(host, scenario)


def test_replies_come_before_the_limit_and_everything_else_is_served_or_counted(host):
    host.config = replace(host.config, for_you=replace(host.config.for_you, telemetry_days=7))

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
        # The reply won a slot first, but the earlier aside is printed first. No row for a left-out post.
        with store.connect_read_only(host.config.db_path) as conn:
            displayed = conn.execute(
                "SELECT conversation_id, seq, position, reason FROM for_you_impressions ORDER BY id"
            )
            assert [tuple(row) for row in displayed] == [
                (quiet, 1, 1, "recent"),
                (mine, aside, 1, "participating"),
                (mine, reply, 2, "reply"),
            ]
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


def test_a_first_visit_starts_a_window_back_from_the_head_and_one_call_looks_at_a_bounded_number(host, monkeypatch):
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

        # The bound is over every thread. Another alias meets three threads, the newest last. Its first call may
        # ask for three posts: the newest thread's two and one of the next thread's. It fixes a start in those two
        # and reads them. The oldest thread is past the bound. It is not read, and the host keeps no row for it.
        notes, plans = await board(client, host, "notes"), await board(client, host, "plans")
        other = {
            name: [(await post(client, host, name, f"Other {n}."))[0] for n in range(2)] for name in (notes, plans)
        }
        lane = await claim(client, host, "lane-b")
        newcomer, alias = lane["binding_token"], lane["alias_id"]
        step = await feed(client, host, newcomer)
        assert [(entry["conversation_id"], seqs(entry)) for entry in step["threads"]] == [
            (plans, other[plans]),
            (notes, other[notes][:1]),
        ], step
        assert step["more"] is True and all(entry["first_visit"] is True for entry in step["threads"])
        assert {key[1] for key in offers(host) if key[0] == alias} == {plans, notes}, "an unread thread got a row"
        assert not [key for key in places(host) if key[0] == alias]
        # That thread moves on before a call reaches it. The call that does fixes its start then, two posts back
        # from where the thread now stands, and reads it at once. What came before is history, not news.
        moved_on, _ = await post(client, host, thread, "After the first call.")
        step = await feed(client, host, newcomer)
        assert [(entry["conversation_id"], entry["after_seq"], seqs(entry)) for entry in step["threads"]] == [
            (thread, late[-1] - 1, [late[-1], moved_on]),
            (notes, other[notes][0], other[notes][1:]),
        ], step
        assert "more" not in step and step["threads"][0]["first_visit"] is True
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


def test_a_first_visit_never_asks_past_the_scan_bound_and_one_the_bound_stops_partway_is_continued(host, monkeypatch):
    monkeypatch.setattr(for_you, "JOIN_POSTS", 3)
    asked: list[int] = []
    read_page = Thread.read

    def counted(self, after_seq=0, limit=50, **named):
        asked.append(limit)
        return read_page(self, after_seq, limit, **named)

    async def scenario(client):
        # Three threads, the newest last: one post, then four and four. A first visit starts three posts back
        # from the head, so it asks for three posts when no page is cut short. With every page cut to one post by
        # its byte cap it asks for three, then two, then one.
        short, older, newer = [await board(client, host, topic) for topic in ("plans", "notes", "reviews")]
        posts = {short: [(await post(client, host, short, "Only post."))[0]]}
        for name in (older, newer):
            posts[name] = [(await post(client, host, name, f"Post {n}."))[0] for n in range(4)]
        whole = {name: posts[name][1:] for name in (older, newer)}
        lanes = [await claim(client, host, f"lane-{letter}") for letter in "abcd"]
        monkeypatch.setattr(Thread, "read", counted)

        async def step(lane, bound, cut, lost=False):
            """One call that may ask for `bound` posts: the posts each thread was served, and the whole answer.
            `lost` asks without the receipt of the answer before, as a caller does when that answer never came."""
            asked.clear()
            if lost:
                RECEIPTS.pop(lane["binding_token"], None)
            with monkeypatch.context() as patch:
                patch.setattr(for_you, "MAX_SCAN", bound)
                if cut:
                    patch.setattr(for_you.message_limits, "MAX_PAGE_BYTES", 1)
                answer = await feed(client, host, lane["binding_token"])
            return {entry["conversation_id"]: seqs(entry) for entry in answer.get("threads", [])}, answer

        # Eleven posts may be asked for, and the bound reaches all three threads, so the call fixes a start in each
        # and holds one post back for each until it gets there, as it does for any thread it reaches in which the
        # alias has no place. The newest thread's first visit takes six. Five are left and one of them is held
        # for the last thread: the next thread is asked for three and then for the one that remains to it, never
        # for more. Its first visit stops one post short, and the answer goes that far and says there is more.
        # The last post goes to the one-post thread. Every thread with a row was read.
        alias = lanes[0]["alias_id"]
        served, answer = await step(lanes[0], 11, cut=True)
        assert asked == [3, 2, 1, 3, 1, 1], "a first visit read through cut pages asked past the bound, or not up to it"
        partway = {newer: whole[newer], older: whole[older][:2]}
        assert served == {**partway, short: posts[short]} and answer["more"] is True, answer
        assert {key[1] for key in offers(host) if key[0] == alias} == set(served)
        assert not [key for key in places(host) if key[0] == alias], "a place moved with no receipt"
        # That answer never arrives. Asked for again, it is the same answer, from the same starts and by the same
        # requests: the alias still has no place in any of the three, so a post is held back for each as before.
        again, answer = await step(lanes[0], 11, cut=True, lost=True)
        assert (again, asked) == (served, [3, 2, 1, 3, 1, 1]) and answer["more"] is True
        # With its receipt the next call continues with the post the bound cut off. No post is passed over and
        # none is served twice.
        served, answer = await step(lanes[0], 11, cut=True)
        assert (served, asked) == ({older: whole[older][2:]}, [1]) and "more" not in answer, (served, asked)

        # Twelve: the middle thread is asked for three and then two, and still stops one post short, because the
        # last of the twelve is held for the one-post thread. Twelve posts are asked for, all the call may.
        served, answer = await step(lanes[1], 12, cut=True)
        assert (served, asked) == ({**partway, short: posts[short]}, [3, 2, 1, 3, 2, 1]), (served, asked)
        assert answer["more"] is True
        served, answer = await step(lanes[1], 12, cut=True)
        assert (served, asked) == ({older: whole[older][2:]}, [1]) and "more" not in answer, (served, asked, answer)

        # Thirteen is enough for all three first visits through cut pages, and nothing is left over.
        served, answer = await step(lanes[3], 13, cut=True)
        assert (served, asked) == ({**whole, short: posts[short]}, [3, 2, 1, 3, 2, 1, 1]) and "more" not in answer

        # No page cut short: each first visit asks for its three posts once, and the one-post thread for its one.
        served, answer = await step(lanes[2], 12, cut=False)
        assert asked == [3, 3, 1] and served == {**whole, short: posts[short]} and "more" not in answer

    play(host, scenario)


def test_a_read_gives_a_row_only_to_a_thread_it_reads_and_the_rest_wait_for_a_later_call(host, monkeypatch):
    monkeypatch.setattr(for_you, "JOIN_POSTS", 2)
    monkeypatch.setattr(for_you, "MAX_SCAN", 5)

    async def scenario(client):
        # A thread with no post yet, then five threads of three posts each. The board lists the newest thread
        # first, so the empty one is last. A first window is two posts, and one call may ask for five: it reaches
        # three threads and leaves two.
        quiet = await board(client, host, "plans")
        made = [await board(client, host, topic) for topic in ("plans", "notes", "reviews", "fresh", "fresh")]
        posts = {name: [(await post(client, host, name, f"Post {n}."))[0] for n in range(3)] for name in made}
        window = {name: posts[name][1:] for name in made}
        first, second, third, fourth, fifth = made[::-1]
        lanes = [await claim(client, host, f"lane-{letter}") for letter in "ab"]

        def kept(lane):
            """The threads the host holds a row for, in either table, for this alias."""
            return {key[1] for table in (offers(host), places(host)) for key in table if key[0] == lane["alias_id"]}

        async def visit(lane, cut):
            """Call until nothing is left, passing each receipt: what each call served. After every call the host
            holds a row for exactly the threads a call has read so far, and a thread is marked as a first visit
            in the call that first reads it."""
            read: dict[str, list[int]] = {}
            calls, answer = [], {"more": True}
            with monkeypatch.context() as patch:
                if cut:
                    patch.setattr(for_you.message_limits, "MAX_PAGE_BYTES", 1)
                while "more" in answer:
                    answer = await feed(client, host, lane["binding_token"])
                    served = {entry["conversation_id"]: seqs(entry) for entry in answer.get("threads", [])}
                    met = [entry for entry in answer.get("threads", []) if entry["conversation_id"] not in read]
                    assert all(entry.get("first_visit") is True for entry in met), answer
                    for name, lines in served.items():
                        read.setdefault(name, []).extend(lines)
                    assert kept(lane) == set(read), "the host kept a row for a thread that no call had read"
                    calls.append(served)
            assert read == window, "a post of a first window was passed over or served twice"
            return calls

        # Whole pages. The first call reads two first windows and one post of a third, and gives those three
        # threads a row. The two it did not reach have none. The next call reaches them: they were waiting, not
        # passed over.
        assert await visit(lanes[0], cut=False) == [
            {first: window[first], second: window[second], third: window[third][:1]},
            {third: window[third][1:], fourth: window[fourth], fifth: window[fifth]},
        ]
        # Every page cut to one post. The bound still reaches three threads, but the first takes three of the
        # five posts to read its two. One post is held back for each of the other two, so each is read: no thread
        # is given a row and then left unread because the threads before it cost more than they were counted for.
        assert await visit(lanes[1], cut=True) == [
            {first: window[first], second: window[second][:1], third: window[third][:1]},
            {
                second: window[second][1:],
                third: window[third][1:],
                fourth: window[fourth][:1],
                fifth: window[fifth][:1],
            },
            {fourth: window[fourth][1:], fifth: window[fifth][1:]},
        ]

        # An alias that comes back is counted the same way, from where its receipt has just put its places. The
        # empty thread gets its first post, and it is listed after a thread with five posts the alias has not
        # read. Those five are all the call may ask for, so the thread the alias has not met is not reached: no
        # row, and the answer says there is more.
        opened, _ = await post(client, host, quiet, "A first post.")
        backlog = [(await post(client, host, first, f"Later {n}."))[0] for n in range(5)]
        answer = await feed(client, host, lanes[0]["binding_token"])
        served = {entry["conversation_id"]: seqs(entry) for entry in answer.get("threads", [])}
        assert served == {first: backlog} and answer.get("more") is True, answer
        assert quiet not in kept(lanes[0]), "a thread the bound did not reach got a row"
        # The next call passes the receipt, so the five posts no longer count, and the same call reaches that
        # thread: it fixes the start and reads it.
        answer = await feed(client, host, lanes[0]["binding_token"])
        reached = [
            (entry["conversation_id"], seqs(entry), entry.get("first_visit")) for entry in answer.get("threads", [])
        ]
        assert reached == [(quiet, [opened], True)] and "more" not in answer, answer
        assert await feed(client, host, lanes[0]["binding_token"]) == {"new": 0}

    play(host, scenario)


def test_a_thread_the_bound_leaves_no_room_for_is_left_as_it_was_and_the_scan_goes_on_past_it(host, monkeypatch):
    monkeypatch.setattr(for_you, "JOIN_POSTS", 2)
    monkeypatch.setattr(for_you, "MAX_SCAN", 4)

    def served(answer):
        return {entry["conversation_id"]: seqs(entry) for entry in answer.get("threads", [])}

    async def scenario(client):
        # Three threads. The board lists the newest first, so the one with no post yet is last.
        low, mid, top = [await board(client, host, topic) for topic in ("plans", "notes", "reviews")]
        posts = {name: [(await post(client, host, name, f"Post {n}."))[0] for n in range(2)] for name in (mid, top)}
        back, lane = [await claim(client, host, f"lane-{letter}") for letter in "ab"]
        token, alias = lane["binding_token"], lane["alias_id"]

        # One alias reads both first windows, and that answer never arrives. The newest thread then has four posts
        # past the alias's start, which is all one call may ask for. The call that asks again reads those four and
        # has no room for the other thread. It says there is more and leaves that thread as it was: the offer the
        # lost answer made stands, and no place is kept for a thread the call did not read.
        answer = await feed(client, host, token)
        assert answer["new"] == 4 and "more" not in answer, answer
        RECEIPTS.pop(token)
        posts[top] += [(await post(client, host, top, f"Later {n}."))[0] for n in range(2)]
        held = offers(host)[alias, mid]
        answer = await feed(client, host, token)
        assert served(answer) == {top: posts[top]} and answer.get("more") is True, answer
        assert offers(host)[alias, mid] == held, "a thread the call had no room for had its offer replaced"
        assert not [key for key in places(host) if key[0] == alias], "a thread the call did not read got a place"
        # With that receipt the next call reads the thread that waited, from its start and still as a first visit.
        answer = await feed(client, host, token)
        assert served(answer) == {mid: posts[mid]} and "more" not in answer, answer
        assert answer["threads"][0].get("first_visit") is True, answer
        assert await feed(client, host, token) == {"new": 0}

        # Another alias has a place in both threads. The newest then gets two more posts, the next gets one, and
        # the last gets its first. Every page comes back cut to one post. The bound reaches the last thread, so
        # the call fixes a start there and holds one post back for it. Reading the newest thread's two posts
        # through cut pages takes three of the four. The one left is the one held back, so the middle thread has
        # no room and waits, and the scan goes on to the thread it gave a row and reads it.
        token = back["binding_token"]
        assert (await feed(client, host, token))["new"] == 4 and await feed(client, host, token) == {"new": 0}
        opened, _ = await post(client, host, low, "A first post.")
        two = [(await post(client, host, top, f"More {n}."))[0] for n in range(2)]
        one, _ = await post(client, host, mid, "One more.")
        with monkeypatch.context() as patch:
            patch.setattr(for_you.message_limits, "MAX_PAGE_BYTES", 1)
            answer = await feed(client, host, token)
        assert served(answer) == {top: two, low: [opened]} and answer.get("more") is True, answer
        answer = await feed(client, host, token)
        assert served(answer) == {mid: [one]} and "more" not in answer, answer
        assert await feed(client, host, token) == {"new": 0}

    play(host, scenario)


def test_a_thread_met_by_posting_counts_as_posted_in_before_a_read_reaches_the_post(host, monkeypatch):
    monkeypatch.setattr(for_you, "JOIN_POSTS", 2)
    monkeypatch.setattr(for_you, "MAX_SCAN", 4)

    async def scenario(client):
        quiet, busy = await board(client, host, "notes"), await board(client, host)
        lane = await claim(client, host)
        token = lane["binding_token"]
        early = [(await post(client, host, quiet, f"Early {n}."))[0] for n in range(2)]
        own, _ = await post(client, host, quiet, "Who reviews the parser?", "guest", token=token)
        fresh = [(await post(client, host, busy, f"Fresh {n}."))[0] for n in range(2)]

        # The busier thread's first window takes two of the four posts one call may ask for. The two left reach
        # the posts before the alias's own in the other thread and stop short of that post. The thread still
        # counts as one the alias has posted in, so it comes first, ahead of the thread with later activity.
        answer = await feed(client, host, token)
        assert [(entry["conversation_id"], seqs(entry)) for entry in answer["threads"]] == [
            (quiet, early),
            (busy, fresh),
        ], "a thread the alias met by posting was not ordered as one it has posted in"
        assert answer["more"] is True
        assert await feed(client, host, token) == {"new": 0}
        assert places(host)[lane["alias_id"], quiet] == (own, 1)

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
            {"received": ""},  # the receipt a start is kept under (`NO_RECEIPT`): no call can pass it
            {"received": "r" * (for_you.RECEIPT_CHARS + 1)},
            {"received": 7},
        ):
            assert (await ask(client, host, token, **arguments)).get("error") == "invalid_request", arguments
        assert stored(host) == nothing

    play(host, on)


def test_the_for_you_section_requires_conversations_and_explicit_telemetry_opt_in():
    base = {"host": {"public_url": "https://baton.example.test"}, "roles": {"planner": {}}}
    on = {**base, "conversations": {"enabled": True}}
    assert config_module.parse(base).for_you.enabled is False
    assert config_module.parse({**on, "for_you": {}}).for_you.enabled is False
    assert config_module.parse({**on, "for_you": {"enabled": True}}).for_you.enabled is True
    assert config_module.parse({**on, "for_you": {"enabled": True}}).for_you.telemetry_days == 0
    assert config_module.parse({**on, "for_you": {"enabled": True, "telemetry_days": 7}}).for_you.telemetry_days == 7
    for section, message in (
        ({"enabled": "true"}, "for_you.enabled must be a boolean"),
        ({"enabled": True, "lines": 5}, "for_you.lines is not a setting"),
        ({"telemetry_days": 7}, "for_you.telemetry_days needs"),
        ({"enabled": True, "telemetry_days": True}, "for_you.telemetry_days must be a whole number"),
        ({"enabled": True, "telemetry_days": -1}, "for_you.telemetry_days must be a whole number"),
        ({"enabled": True, "telemetry_days": 366}, "for_you.telemetry_days must be a whole number"),
    ):
        with pytest.raises(ConfigError, match=message):
            config_module.parse({**on, "for_you": section})
    with pytest.raises(ConfigError, match="for_you.enabled needs"):
        config_module.parse({**base, "for_you": {"enabled": True}})


def test_feed_signals_follow_displayed_posts_and_the_bound_reader(host, tmp_path, capsys):
    host.config = replace(
        host.config,
        for_you=replace(host.config.for_you, telemetry_days=7),
        search=replace(host.config.search, enabled=True),
    )
    path = tmp_path / "local.toml"
    path.write_text(
        f'[host]\npublic_url="https://baton.example.test"\ndata_dir="{host.config.data_dir}"\n'
        "[roles.planner]\n[conversations]\nenabled=true\n[for_you]\nenabled=true\ntelemetry_days=7\n"
    )

    def export(*args):
        capsys.readouterr()
        assert cli.main(["--config", str(path), "index", "for-you-signals", *args]) == 0
        return json.loads(capsys.readouterr().out)

    async def scenario(client):
        thread = await board(client, host)
        a, b = await claim(client, host), await claim(client, host, "lane-b")
        proof = a["binding_token"]
        own, own_id = await post(client, host, thread, "my update", "guest", token=proof)
        _, skipped = await post(client, host, thread, "excluded from preview")
        seq, parent = await post(client, host, thread, "private_orchid evidence", reply_to=own_id)
        _, latest = await post(client, host, thread, "unrelated text")
        offer = await ask(client, host, proof, limit=2)
        assert offer["threads"][0]["left_out"] == 1
        assert seqs(offer["threads"][0]) == [seq, seq + 1]
        await call(client, host, "get_message", {"message_id": parent})
        await call(client, host, "get_message", {"message_id": parent, "token": b["binding_token"]})
        await call(client, host, "get_message", {"message_id": skipped, "token": proof})
        await call(client, host, "read_history", {"conversation_id": thread, "token": proof})
        await call(client, host, "search", {"query": "private_orchid", "token": proof})
        await call(client, host, "get_message", {"message_id": "missing", "token": proof})
        rows = export()["impressions"]
        assert [(r["position"], r["message_id"]) for r in rows] == [(1, parent), (2, latest)]
        assert all(r["alias_id"] == a["alias_id"] and r["history_at"] for r in rows)
        assert all(r["opened_at"] is None and r["acknowledged_at"] is None for r in rows)
        assert rows[0]["search_at"] and rows[1]["search_at"] is None
        assert rows[0]["reason"] == "reply" and rows[1]["reason"] == "participating"
        assert [r["age_in_posts"] for r in rows] == [1, 0] and all(r["first_visit"] for r in rows)
        assert rows[0]["preview_bytes"] == len(offer["threads"][0]["posts"][0].encode())
        await call(client, host, "get_message", {"conversation_id": thread, "seq": seq, "token": proof})
        await call(
            client,
            host,
            "read_history",
            {
                "conversation_id": thread,
                "after_seq": seq,
                "through_seq": seq + 1,
                "token": proof,
            },
        )
        _, reply = await post(client, host, thread, "response", "guest", reply_to=parent, token=proof)
        assert await ask(client, host, proof, received=offer["receipt"]) == {"new": 0}
        first = export("--limit", "1")
        second = export("--after", str(first["next_after"]))
        assert second["next_after"] is None
        one, two = first["impressions"] + second["impressions"]
        assert one["open_via"] == "get_message" and two["open_via"] == "read_history"
        assert one["shown_at"] <= one["search_at"] <= one["opened_at"] <= one["replied_at"] <= one["acknowledged_at"]
        assert one["reply_id"] == reply and two["reply_id"] is None
        assert two["opened_at"] <= two["acknowledged_at"]
        assert cli.main(["--config", str(path), "index", "for-you-signals", "--limit", "0"]) == 1
        path.write_text(path.read_text().replace("telemetry_days=7", "telemetry_days=0"))
        assert cli.main(["--config", str(path), "index", "for-you-signals"]) == 1
        for secret in (proof, a["alias"], "private_orchid", "unrelated text", offer["receipt"], skipped, own_id):
            assert secret not in json.dumps([one, two])

    play(host, scenario)


def test_shorter_export_window_keeps_old_impressions_and_late_feedback_across_restarts(host):
    held = {}
    week = replace(
        host.config,
        for_you=replace(host.config.for_you, telemetry_days=7),
        search=replace(host.config.search, enabled=True),
    )

    async def first(client):
        held["thread"] = await board(client, host)
        _, held["old"] = await post(client, host, held["thread"], "first report")
        held["token"] = (await claim(client, host))["binding_token"]
        held["receipt"] = (await ask(client, host, held["token"]))["receipt"]

    async def disabled(client):
        result = await call(client, host, "get_message", {"message_id": held["old"], "token": held["token"]})
        assert result["message_id"] == held["old"]
        with store.connect_read_only(host.config.db_path) as conn:
            assert conn.execute("SELECT opened_at FROM for_you_impressions").one()[0] is None

    async def shorter(client):
        with store.connect_read_only(host.config.db_path) as conn:
            assert not for_you_signals.page(conn, host.config, 0, 10)["impressions"]
            assert for_you_signals.page(conn, week, 0, 10)["impressions"] == [original]
        await call(client, host, "get_message", {"message_id": held["old"], "token": held["token"]})
        _, new = await post(client, host, held["thread"], "second report")
        await ask(client, host, held["token"], received=held["receipt"])
        with store.connect_read_only(host.config.db_path) as conn:
            today = for_you_signals.page(conn, host.config, 0, 10)["impressions"]
            old, recent = for_you_signals.page(conn, week, 0, 10)["impressions"]
            assert today == [recent] and recent["message_id"] == new
            assert old["id"] == original["id"] and old["acknowledged_at"] and old["open_via"] == "get_message"

    host.config = week
    play(host, first)
    with store.connect(host.config.db_path) as conn:
        conn.execute("UPDATE for_you_impressions SET shown_at = shown_at - 2 * 86400")
        (original,) = for_you_signals.page(conn, week, 0, 10)["impressions"]
    host.config = replace(week, for_you=replace(week.for_you, telemetry_days=0))
    play(host, disabled)
    host.config = replace(week, for_you=replace(week.for_you, telemetry_days=1))
    play(host, shorter)


def test_signals_queue_behind_a_writer_without_losing_their_time_or_crediting_a_later_offer(host, monkeypatch, caplog):
    host.config = replace(host.config, for_you=replace(host.config.for_you, telemetry_days=1))
    monkeypatch.setattr(for_you_signals, "_MAX_PENDING", 3)
    recorder = for_you_signals.Recorder(host.config)

    async def scenario(client):
        thread = await board(client, host)
        seq, mid = await post(client, host, thread, "report")
        guest = await claim(client, host)
        await ask(client, host, guest["binding_token"])
        line = for_you_signals.Impression(thread, mid, seq, "recent", 0, True, 10)
        with store.connect(host.config.db_path) as writer, store.connect(host.config.db_path) as reader:
            reader.execute("PRAGMA busy_timeout = 2000")
            with writer.transaction():
                started = time.monotonic()
                recorder.follow_up(reader, guest, "get_message", [mid])
                recorder.feed(reader, guest["alias_id"], "next", [line], None, set())
                recorder.follow_up(reader, guest, "read_history", [mid])
                recorder.follow_up(reader, guest, "search", [mid])
                assert time.monotonic() - started < 1
                assert "queue full" in caplog.text
                assert reader.execute("SELECT opened_at FROM for_you_impressions").one()[0] is None
                release = time.time()
            assert reader.execute("PRAGMA busy_timeout").one()[0] == 2000
            deadline = time.monotonic() + 5
            while True:
                rows = for_you_signals.page(reader, host.config, 0, 10)["impressions"]
                if len(rows) == 2 and rows[1]["opened_at"]:
                    break
                assert time.monotonic() < deadline, rows
                time.sleep(0.01)
            first, second = rows
            assert [first["open_via"], second["open_via"]] == ["get_message", "read_history"]
            assert first["opened_at"] <= second["shown_at"] <= second["opened_at"] <= release
            assert all(row["search_at"] is None for row in rows)

    play(host, scenario)


def test_feed_retry_keeps_the_first_offer_unconfirmed_and_only_attributes_once(host):
    host.config = replace(
        host.config,
        for_you=replace(host.config.for_you, telemetry_days=1),
        search=replace(host.config.search, enabled=True),
    )

    async def scenario(client):
        thread = await board(client, host)
        _, message_id = await post(client, host, thread, "report")
        token = (await claim(client, host))["binding_token"]
        lost = await ask(client, host, token)
        again = await ask(client, host, token, received="invalid")
        newest = await ask(client, host, token, received=lost["receipt"])
        assert lost["threads"] == again["threads"] == newest["threads"]
        assert await ask(client, host, token, received=newest["receipt"]) == {"new": 0}
        opened = {"message_id": message_id, "token": token}
        await call(client, host, "get_message", opened)
        with store.connect(host.config.db_path) as conn:
            rows = conn.execute("SELECT opened_at, acknowledged_at FROM for_you_impressions ORDER BY id").fetchall()
            assert [tuple(r) for r in rows[:2]] == [(None, None), (None, None)]
            assert len(rows) == 3 and all(rows[-1])
            await call(client, host, "get_message", opened)
            assert (
                rows
                == conn.execute("SELECT opened_at, acknowledged_at FROM for_you_impressions ORDER BY id").fetchall()
            )
            conn.execute("UPDATE for_you_impressions SET shown_at=0")
            await post(client, host, thread, "new report")
            await ask(client, host, token)
            assert conn.execute("SELECT count(*) FROM for_you_impressions").one()[0] == 4
            assert len(for_you_signals.page(conn, host.config, 0, 10)["impressions"]) == 1
            conn.execute("DROP TABLE for_you_impressions")
            assert (await call(client, host, "get_message", opened))["message_id"] == message_id
            assert (await ask(client, host, token))["new"] == 1

    play(host, scenario)
