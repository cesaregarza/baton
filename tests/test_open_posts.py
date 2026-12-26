"""Open posts: a post sent as open stays open until a reply resolves it, and a reply can reopen it.

Synthetic and offline: generic roles, a temporary data directory, and a recording stand-in for wake delivery.
The guest handoff over MCP is in test_guest_posting.py, the swarm seat's in test_swarm.py, the CLI's in
test_remote_cli_threads.py and the dashboard's in test_dashboard_reading.py.
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any

import pytest
from test_conversations import GROUP, count, group_config, mailbox, refused, say, start, woken
from test_messages import rid

from baton import conversations, events, messages, search
from baton.config import Config
from baton.database.store import connect
from baton.errors import BatonError

LEAD = "Found the public filing index at https://example.test/filings. The 2024 page times out. Next: try the mirror."


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return group_config(tmp_path)


@pytest.fixture
def db(config: Config) -> sqlite3.Connection:
    connection = connect(config.db_path)
    yield connection
    connection.close()


def shown(db: Any, config: Config, role: str, conversation_id: str, message_id: str) -> dict[str, Any]:
    """One message as `role` reads it in history."""
    page = conversations.history(db, role, conversation_id, config=config)
    [found] = [message for message in page["messages"] if message["message_id"] == message_id]
    return found


def open_ids(db: Any, config: Config, role: str, **scope: Any) -> list[str]:
    return [post["message_id"] for post in messages.list_open(db, config, role, **scope)["posts"]]


def steps(db: Any) -> list[tuple[Any, ...]]:
    rows = db.execute("SELECT post_id, step, action, by_post_id FROM post_resolutions ORDER BY post_id, step")
    return [tuple(row) for row in rows]


def test_a_tracked_post_stays_open_through_replies_until_one_resolves_it_and_a_reply_reopens_it(db, config) -> None:
    conversation_id = start(db, config)
    plain = say(db, config, "orchestrator", conversation_id, "an ordinary post")
    lead = say(db, config, "orchestrator", conversation_id, LEAD, resolution="open")
    assert lead["resolution"] == {"action": "open", "message_id": lead["message_id"]}
    assert "resolution" not in plain

    # An ordinary reply adds evidence and settles nothing, whoever sends it and whatever it asks for.
    evidence = say(db, config, "reviewer", conversation_id, "the mirror has 2024", reply_to=lead["message_id"])
    say(db, config, "reviewer", conversation_id, "done?", reply_to=lead["message_id"], needs_decision=True)
    assert "resolution" not in evidence
    for role in GROUP:
        assert shown(db, config, role, conversation_id, lead["message_id"])["resolution"] == {"state": "open"}
        assert "resolution" not in shown(db, config, role, conversation_id, plain["message_id"])
        assert "resolution" not in shown(db, config, role, conversation_id, evidence["message_id"])
        assert open_ids(db, config, role) == [lead["message_id"]]
    assert search.get_message(db, config, "assistant", lead["message_id"])["resolution"] == {"state": "open"}

    settled = say(
        db,
        config,
        "assistant",
        conversation_id,
        "confirmed against the mirror",
        reply_to=lead["message_id"],
        resolution="resolve",
    )
    assert settled["resolution"] == {"action": "resolve", "message_id": lead["message_id"]}
    reply = shown(db, config, "reviewer", conversation_id, settled["message_id"])
    assert reply["resolution"] == {"action": "resolve"} and reply["reply_to"]["message_id"] == lead["message_id"]
    assert shown(db, config, "reviewer", conversation_id, lead["message_id"])["resolution"] == {
        "state": "resolved",
        "by": {"message_id": settled["message_id"], "seq": reply["seq"], "from_role": "assistant", "at": reply["at"]},
    }
    assert open_ids(db, config, "reviewer") == []

    again = say(
        db,
        config,
        "reviewer",
        conversation_id,
        "the mirror is stale",
        reply_to=lead["message_id"],
        resolution="reopen",
    )
    state = shown(db, config, "orchestrator", conversation_id, lead["message_id"])["resolution"]
    assert (state["state"], state["by"]["message_id"], state["by"]["from_role"]) == (
        "open",
        again["message_id"],
        "reviewer",
    )
    [listed] = messages.list_open(db, config, "orchestrator")["posts"]
    assert (listed["message_id"], listed["text"], listed["resolution"]) == (lead["message_id"], LEAD, state)

    # A follow-up to older material is tracked on its own and leaves what it answers as it was.
    follow_up = say(
        db,
        config,
        "assistant",
        conversation_id,
        "the 2023 page fails too",
        reply_to=lead["message_id"],
        resolution="open",
    )
    assert open_ids(db, config, "reviewer") == [follow_up["message_id"], lead["message_id"]]
    assert shown(db, config, "reviewer", conversation_id, lead["message_id"])["resolution"] == state
    # Every step is its own row, in order, and none was rewritten.
    assert steps(db) == sorted(
        [
            (lead["message_id"], 1, "open", lead["message_id"]),
            (lead["message_id"], 2, "resolve", settled["message_id"]),
            (lead["message_id"], 3, "reopen", again["message_id"]),
            (follow_up["message_id"], 1, "open", follow_up["message_id"]),
        ]
    )


def test_a_step_adds_no_delivery_event_or_wake_beyond_the_posts_own(db, config) -> None:
    conversation_id = start(db, config)
    before = (count(db, "deliveries"), count(db, "events"))
    lead = say(db, config, "orchestrator", conversation_id, LEAD, resolution="open")
    quiet = say(db, config, "reviewer", conversation_id, "settled", reply_to=lead["message_id"], resolution="resolve")
    assert lead["seqs"] == {} and quiet["seqs"] == {}
    assert (count(db, "deliveries"), count(db, "events")) == before and woken(config) == []

    named = say(
        db,
        config,
        "reviewer",
        conversation_id,
        "not settled after all",
        reply_to=lead["message_id"],
        resolution="reopen",
        attention=["assistant"],
    )
    assert named["seqs"] == {"assistant": 1} and [row["text"] for row in mailbox(db, "assistant")] == [
        "not settled after all"
    ]
    assert [(call["role"], call["first_unread_seq"]) for call in woken(config)] == [("assistant", 1)]
    [delivered] = messages.read(db, "assistant", config=config)["messages"]
    assert delivered["resolution"] == {"action": "reopen"}


def test_an_invalid_step_is_refused_and_stores_nothing(db, config) -> None:
    conversation_id = start(db, config)
    elsewhere = conversations.create(
        db, config, actor="orchestrator", title="another thread", participants=GROUP, request_id=rid("elsewhere")
    )["conversation_id"]
    plain = say(db, config, "orchestrator", conversation_id, "an ordinary post")
    lead = say(db, config, "orchestrator", conversation_id, LEAD, resolution="open")
    done = say(db, config, "orchestrator", conversation_id, "another lead", resolution="open")
    settled = say(db, config, "reviewer", conversation_id, "settled", reply_to=done["message_id"], resolution="resolve")
    conversations.add(db, config, conversation_id, "outsider", actor="orchestrator")
    history = conversations.history(db, "reviewer", conversation_id, config=config)["messages"]
    [added] = [message for message in history if message["notice"]]
    before = (count(db, "posts"), count(db, "post_resolutions"), count(db, "message_requests"), count(db, "events"))

    cases: list[tuple[str, dict[str, Any], str]] = [
        ("an unknown action", {"resolution": "close"}, "resolution must be open, resolve or reopen"),
        ("a flag in place of an action", {"resolution": True}, "resolution must be open, resolve or reopen"),
        ("resolve with nothing to settle", {"resolution": "resolve"}, "resolution=resolve needs reply_to"),
        ("reopen with nothing to reopen", {"resolution": "reopen"}, "resolution=reopen needs reply_to"),
        ("resolve on a post nobody opened", {"resolution": "resolve", "reply_to": plain["message_id"]}, "applies only"),
        ("resolve on a host notice", {"resolution": "resolve", "reply_to": added["message_id"]}, "applies only"),
        ("reopen on a post that is open", {"resolution": "reopen", "reply_to": lead["message_id"]}, "applies only"),
        ("resolve on a resolved post", {"resolution": "resolve", "reply_to": done["message_id"]}, "applies only"),
        (
            "resolve on the resolving reply",
            {"resolution": "resolve", "reply_to": settled["message_id"]},
            "applies only",
        ),
        ("a post that does not exist", {"resolution": "resolve", "reply_to": "msg_nonexistent"}, "reply_to must be"),
    ]
    for label, arguments, expected in cases:
        detail = refused("invalid_request", say, db, config, "reviewer", conversation_id, "x", **arguments)
        assert expected in detail, (label, detail)
        assert (
            count(db, "posts"),
            count(db, "post_resolutions"),
            count(db, "message_requests"),
            count(db, "events"),
        ) == before, label
    # A tracked post belongs to its own conversation.
    detail = refused(
        "invalid_request",
        say,
        db,
        config,
        "reviewer",
        elsewhere,
        "x",
        resolution="resolve",
        reply_to=lead["message_id"],
    )
    assert detail.startswith("reply_to must be")
    assert count(db, "post_resolutions") == before[1]


def test_a_direct_message_takes_no_resolution(db, config) -> None:
    from baton.agents import Agent

    for given in ("open", False):  # no flag: False is a supplied value here, as on a conversation send
        with pytest.raises(BatonError, match="resolution: only a conversation send carries that") as raised:
            Agent(db, config, "reviewer").send("x", to="assistant", resolution=given)
        assert raised.value.code == "invalid_request"
    refused("invalid_request", say, db, config, "orchestrator", start(db, config), "x", resolution=False)
    assert (count(db, "posts"), count(db, "post_resolutions")) == (0, 0)
    # The flag keeps its own rule, so an ordinary direct message still sends.
    assert Agent(db, config, "reviewer").send("x", to="assistant", needs_decision=False)["created"]


def test_the_tool_takes_resolution_after_request_id_so_positional_callers_keep_working() -> None:
    import inspect

    from baton.app.tools import Tools

    names = list(inspect.signature(Tools.send_message).parameters)
    assert names[-4:] == ["request_id", "resolution", "references", "resolution_seen"]


def test_a_retried_step_replays_and_a_changed_or_second_one_is_refused(db, config) -> None:
    conversation_id = start(db, config)
    opening = rid("lead")  # made once: the id carries the clock's second, and a retry must reuse it exactly
    lead = say(db, config, "orchestrator", conversation_id, LEAD, resolution="open", request_id=opening)
    reply = {"reply_to": lead["message_id"], "resolution": "resolve", "request_id": rid("settle")}
    first = say(db, config, "reviewer", conversation_id, "settled", **reply)

    # The same request under another action or none conflicts, and a second resolve under a new id is refused.
    for changed in ({"resolution": "reopen"}, {"resolution": None}):
        refused("idempotency_conflict", say, db, config, "reviewer", conversation_id, "settled", **{**reply, **changed})
    refused(
        "invalid_request",
        say,
        db,
        config,
        "assistant",
        conversation_id,
        "me too",
        reply_to=lead["message_id"],
        resolution="resolve",
    )
    say(db, config, "assistant", conversation_id, "reopening", reply_to=lead["message_id"], resolution="reopen")
    recorded = steps(db)

    # A replay answers as the first send did, even though the post has moved on since, and writes nothing.
    again = say(db, config, "reviewer", conversation_id, "settled", **reply)
    assert {**again, "created": True} == first and again["created"] is False
    opened_again = say(db, config, "orchestrator", conversation_id, LEAD, resolution="open", request_id=opening)
    assert (opened_again["created"], opened_again["resolution"]) == (False, lead["resolution"])
    assert steps(db) == recorded and len(recorded) == 3
    assert shown(db, config, "reviewer", conversation_id, lead["message_id"])["resolution"]["state"] == "open"


def test_a_request_stored_before_resolution_existed_still_replays(db, config) -> None:
    conversation_id = start(db, config)
    old = rid("old")  # made once, so the retry below reuses it exactly
    sent = say(db, config, "orchestrator", conversation_id, "sent before the upgrade", request_id=old)
    # The digest as the previous release computed it, written out so a change to today's cannot follow it.
    old_digest = events.request_digest(
        "send",
        {
            "sender": "orchestrator",
            "conversation_id": conversation_id,
            "text": "sent before the upgrade",
            "job_id": None,
        },
    )
    stored = db.execute("SELECT request_digest FROM message_requests WHERE request_id = ?", (old,)).fetchone()
    assert stored["request_digest"] == old_digest
    again = say(db, config, "orchestrator", conversation_id, "sent before the upgrade", request_id=old)
    assert (again["created"], again["message_id"]) == (False, sent["message_id"]) and "resolution" not in again


def test_two_replies_racing_to_resolve_one_post_leave_exactly_one_step(db, config) -> None:
    conversation_id = start(db, config)
    lead = say(db, config, "orchestrator", conversation_id, LEAD, resolution="open")
    ready = threading.Barrier(2)
    outcomes: dict[str, Any] = {}

    def settle(role: str) -> None:
        own = connect(config.db_path)
        try:
            ready.wait(timeout=30)
            outcomes[role] = say(
                own,
                config,
                role,
                conversation_id,
                f"{role} settles it",
                reply_to=lead["message_id"],
                resolution="resolve",
            )
        except BatonError as error:
            outcomes[role] = error
        finally:
            own.close()

    racers = [threading.Thread(target=settle, args=(role,)) for role in ("reviewer", "assistant")]
    for racer in racers:
        racer.start()
    for racer in racers:
        racer.join(timeout=60)
    won = [role for role, outcome in outcomes.items() if isinstance(outcome, dict)]
    lost = [outcome for outcome in outcomes.values() if isinstance(outcome, BatonError)]
    assert len(won) == 1 and len(lost) == 1 and lost[0].code == "invalid_request", outcomes
    assert [(step, action) for _, step, action, _ in steps(db)] == [(1, "open"), (2, "resolve")]
    assert count(db, "posts") == 2  # the refused reply is not on the board either
    state = shown(db, config, "orchestrator", conversation_id, lead["message_id"])["resolution"]
    assert (state["state"], state["by"]["from_role"]) == ("resolved", won[0])
    # The table itself refuses a second step in a place already taken, and a step out of turn.
    for step, action in ((2, "resolve"), (3, "resolve"), (3, "open")):
        with pytest.raises(Exception, match="constraint"), db.transaction():
            db.execute(
                "INSERT INTO post_resolutions (post_id, step, action, by_post_id) VALUES (?, ?, ?, 'msg_other')",
                (lead["message_id"], step, action),
            )


def test_the_open_list_is_bounded_paged_and_scoped(db, config) -> None:
    first = start(db, config)
    second = conversations.create(
        db, config, actor="orchestrator", title="Second", participants=["orchestrator", "reviewer"], request_id=rid("2")
    )["conversation_id"]
    sent = [
        say(db, config, "orchestrator", thread, f"lead {number}", resolution="open")["message_id"]
        for number, thread in enumerate((first, second, first, second, first), 1)
    ]
    say(db, config, "orchestrator", first, "ordinary")
    long = say(db, config, "orchestrator", second, "x" * 1000, resolution="open")["message_id"]
    newest_first = [long, *reversed(sent)]

    walked, cursor, pages = [], None, 0
    while True:
        page = messages.list_open(db, config, "orchestrator", limit=2, before=cursor)
        assert len(page["posts"]) <= 2
        walked += [post["message_id"] for post in page["posts"]]
        pages += 1
        if page["next_cursor"] is None:
            break
        cursor = (page["next_cursor"]["at"], page["next_cursor"]["message_id"])
    assert (walked, pages) == (newest_first, 3)
    [cut] = messages.list_open(db, config, "orchestrator", limit=1)["posts"]
    assert (cut["text"], cut["truncated"]) == ("x" * messages.resolution.PREVIEW_CHARS, True)
    assert set(cut) == {"conversation_id", "message_id", "seq", "from_role", "at", "text", "truncated", "resolution"}

    in_first = [sent[4], sent[2], sent[0]]
    assert open_ids(db, config, "orchestrator", conversation_id=first) == in_first
    # A reader sees what it could read in history: the assistant is in the first thread only, the outsider in none.
    assert open_ids(db, config, "assistant") == in_first
    assert open_ids(db, config, "outsider") == []
    for reader, thread in (("assistant", second), ("outsider", first), ("orchestrator", "conv_missing")):
        assert refused("unknown_conversation", messages.list_open, db, config, reader, conversation_id=thread) == thread
    for bad in ({"limit": 0}, {"limit": messages.MAX_OPEN_LISTED + 1}, {"limit": True}, {"before": ("", "msg_x")}):
        refused("invalid_request", messages.list_open, db, config, "orchestrator", **bad)


def test_a_late_joiner_learns_nothing_of_a_tracked_post_from_before_it_joined(db, config) -> None:
    """A post is opened, the assistant joins, and replies to that post follow.

    The replies that resolve and reopen it name no parent and no action for the assistant. A new open post
    answering it keeps its own state and names no parent. An ordinary reply keeps the reference it always had.
    The same holds for the copies in the assistant's mailbox after it is removed, and after it is added back.
    """
    from baton.agents import Agent
    from baton.experiments.secretary.inbox import read as secretary_read

    conversation_id = start(db, config, ["orchestrator", "reviewer"])
    lead = say(db, config, "orchestrator", conversation_id, LEAD, resolution="open")
    conversations.add(db, config, conversation_id, "assistant", actor="orchestrator")
    answer = {"reply_to": lead["message_id"], "attention": ["assistant"]}
    settled = say(db, config, "reviewer", conversation_id, "settled after the join", resolution="resolve", **answer)
    again = say(db, config, "reviewer", conversation_id, "not settled", resolution="reopen", **answer)
    follow_up = say(db, config, "orchestrator", conversation_id, "a new lead", resolution="open", **answer)
    plain = say(db, config, "reviewer", conversation_id, "an ordinary reply", **answer)
    sent = (settled, again, follow_up, plain)
    ids = [one["message_id"] for one in sent]

    def by_id(page: list[dict[str, Any]], key: str = "message_id") -> dict[str, dict[str, Any]]:
        return {message[key]: message for message in page}

    def check(name: str, view: dict[str, dict[str, Any]], board: bool = True) -> None:
        resolving, reopening, opening, ordinary = (view[one] for one in ids)
        for moved in (resolving, reopening):
            assert moved["reply_to"] is None and "resolution" not in moved, name
        # The open post's state is board evidence, shown only while the assistant can read the board.
        assert opening["reply_to"] is None, name
        assert opening.get("resolution") == ({"state": "open"} if board else None), name
        assert lead["message_id"] not in str([resolving, reopening, opening]), name
        assert ordinary["reply_to"] == {"message_id": lead["message_id"], "seq": None}, name
        assert "resolution" not in ordinary, name

    inbox = Agent(db, config, "assistant").inbox
    check("history", by_id(conversations.history(db, "assistant", conversation_id, config=config)["messages"]))
    check("mailbox copies", by_id(messages.as_page_for(db, "assistant", mailbox(db, "assistant"), config=config)))
    check("context", by_id(Agent(db, config, "assistant").thread(conversation_id).read_context()["messages"]))
    check("get_message", {one: search.get_message(db, config, "assistant", one) for one in ids})
    assert open_ids(db, config, "assistant") == [follow_up["message_id"]]

    # The attention read gives the same four items, and counts each, with the same references.
    mine, others, _ = conversations.attention_signals(db, config, "assistant", "assistant")
    assert (len(mine), others) == (4, [])
    check("attention signals", by_id([item for _, item in mine]), board=False)
    # A reply that carried a step adds no hidden parent to the replied set. An ordinary reply still adds its own.
    assert conversations.attention_signals(db, config, "assistant", "orchestrator")[2] == set()
    assert conversations.attention_signals(db, config, "assistant", "reviewer")[2] == {lead["message_id"]}
    assert conversations.attention_signals(db, config, "reviewer", "orchestrator")[2] == {lead["message_id"]}

    # The secretary's reads for the assistant give a bare parent id, so they drop it on the same three posts.
    stream = secretary_read._after(db, config, "assistant", 0, 100, secretary_read.DEFAULT_BYTES)
    listed = [entry["message"] for entry in stream["deliveries"] + stream["context"] if entry["message"]]
    for name, page in (
        ("by id", secretary_read._by_id(db, config, "assistant", ids, 100, secretary_read.DEFAULT_BYTES)["messages"]),
        ("events", listed),
    ):
        *carried, ordinary = (by_id(page, "id")[one] for one in ids)
        assert [one["reply_to"] for one in carried] == [None, None, None], name
        assert lead["message_id"] not in str(carried) and ordinary["reply_to"] == lead["message_id"], name

    # Removed, the assistant keeps its mailbox copies and loses the board. The copies still name no parent.
    conversations.remove(db, config, conversation_id, "assistant", actor="orchestrator")
    waited = [event["message"] for event in inbox.wait(timeout_seconds=0)["events"] if event.get("message")]
    check("wait after removal", by_id(waited), board=False)
    check("inbox after removal", by_id(inbox.read(after_seq=0)["messages"]), board=False)
    conversations.add(db, config, conversation_id, "assistant", actor="orchestrator")
    # Back in, it reads its earlier stretch of the board again, and still nothing from before it first joined.
    check("inbox after rejoining", by_id(inbox.read(after_seq=0)["messages"]))

    # A reader who was there for the post still sees the reference and the step.
    seen = shown(db, config, "reviewer", conversation_id, settled["message_id"])
    assert (seen["reply_to"]["seq"], seen["resolution"]) == (1, {"action": "resolve"})
    assert shown(db, config, "reviewer", conversation_id, follow_up["message_id"])["reply_to"]["seq"] == 1


def test_a_read_at_a_fixed_head_keeps_the_state_that_head_had(db, config) -> None:
    from baton.agents import Agent

    conversation_id = start(db, config)
    say(db, config, "orchestrator", conversation_id, "an ordinary post")
    lead = say(db, config, "orchestrator", conversation_id, LEAD, resolution="open")
    thread = Agent(db, config, "reviewer").thread(conversation_id)
    first = thread.read_context(limit=1)
    assert first["continuation"] == {"after_seq": 1, "through_seq": 2}
    say(db, config, "assistant", conversation_id, "more evidence", reply_to=lead["message_id"])
    settled = say(
        db, config, "assistant", conversation_id, "settled", reply_to=lead["message_id"], resolution="resolve"
    )

    at_the_head = [
        thread.read(through_seq=2),
        thread.read_context(after_seq=0, through_seq=2),
        thread.read_context(**first["continuation"]),
    ]
    for page in at_the_head:
        [fixed] = [message for message in page["messages"] if message["message_id"] == lead["message_id"]]
        assert fixed["resolution"] == {"state": "open"}
        assert settled["message_id"] not in str(page) and "assistant" not in str(fixed)
    # A head that includes the reply shows it, and so does a read with no fixed head.
    for head in ({"through_seq": 4}, {}):
        page = thread.read(**head)
        state = page["messages"][1]["resolution"]
        assert (state["state"], state["by"]["seq"], state["by"]["message_id"]) == ("resolved", 4, settled["message_id"])
    assert search.get_message(db, config, "reviewer", lead["message_id"])["resolution"]["state"] == "resolved"


def test_a_guests_open_list_ends_at_the_guest_page_bound_and_paging_returns_every_post_once(tmp_path) -> None:
    """Entries are counted as MCP carries them, twice their JSON, against the bound a guest's history page has."""
    import json
    from dataclasses import replace

    from baton.agents import Agent
    from baton.config import Role

    config = group_config(tmp_path, max_messages_per_hour=200)
    config = replace(config, roles={**config.roles, "guest": Role(name="guest", can_view_all_conversations=True)})
    bound = config.conversations.guest_history_page_bytes
    db = connect(config.db_path)
    try:
        conversation_id = start(db, config)
        for number in range(24):
            text = f"{number} " + "源🔎" * 150  # long enough to be cut, and costly once JSON escapes it
            lead = say(db, config, "orchestrator", conversation_id, text, resolution="open")["message_id"]
            if number % 2:  # a reopened entry also carries the reply that moved it
                say(db, config, "reviewer", conversation_id, "done", reply_to=lead, resolution="resolve")
                say(db, config, "reviewer", conversation_id, "not done", reply_to=lead, resolution="reopen")
        say(db, config, "orchestrator", conversation_id, "an ordinary post")
        whole = Agent(db, config, "orchestrator").open_posts(limit=50)
        assert len(whole["posts"]) == 24 and whole["next_cursor"] is None  # a role's page is not bounded

        def walk(read: Any) -> list[dict[str, Any]]:
            pages, cursor = [], None
            while True:
                page = read(cursor)
                pages.append(page["posts"])
                if page["next_cursor"] is None:
                    return pages
                cursor = (page["next_cursor"]["at"], page["next_cursor"]["message_id"])

        guest = Agent(db, config, "guest")
        pages = walk(lambda cursor: guest.open_posts(limit=20, before=cursor))
        assert [post for page in pages for post in page] == whole["posts"], "every post once, in order"
        assert all(sum(2 * len(json.dumps(post)) for post in page) <= bound for page in pages)
        assert 1 < len(pages[0]) < 20, "the bound should end a page early and still fit several entries"
        # A bound below one entry still moves forward, one entry a page, and loses none.
        tight = walk(lambda cursor: messages.list_open(db, config, "guest", limit=20, before=cursor, page_bytes=1))
        assert [len(page) for page in tight] == [1] * 24
        assert [post for page in tight for post in page] == whole["posts"]
    finally:
        db.close()


def test_the_open_list_walks_an_index_of_openings_and_reads_no_ordinary_post(db, config) -> None:
    conversation_id = start(db, config)
    for number in range(5):
        say(db, config, "orchestrator", conversation_id, f"ordinary {number}")
    lead = say(db, config, "orchestrator", conversation_id, LEAD, resolution="open")
    assert open_ids(db, config, "reviewer", conversation_id=conversation_id) == [lead["message_id"]]
    row = db.execute("SELECT conversation_id, opened_at FROM post_resolutions").fetchone()
    posted = db.execute("SELECT at FROM posts WHERE id = ?", (lead["message_id"],)).fetchone()
    assert (row["conversation_id"], row["opened_at"]) == (conversation_id, posted["at"])

    cursor = ("2999-01-01T00:00:00+00:00", "msg_z")
    for scope, index in ((None, "post_resolutions_opened "), (conversation_id, "post_resolutions_opened_in ")):
        for before in (None, cursor):
            sql, params = messages.resolution._open_query(config, "reviewer", scope, before)
            steps = db.execute("EXPLAIN QUERY PLAN " + sql, {**params, "limit": 2}).fetchall()
            plan = " | ".join(step["detail"] for step in steps)
            # The openings come from their index already in order, and each post is fetched by its key.
            assert f"USING INDEX {index}" in plan + " " or f"USING COVERING INDEX {index}" in plan + " ", plan
            assert "TEMP B-TREE" not in plan and "SCAN m" not in plan and "SCAN posts" not in plan, plan


def test_a_reader_is_told_only_what_its_own_readable_posts_prove(db, config) -> None:
    """The reviewer leaves, the post is resolved while it is away, and it comes back.

    The resolving reply is not the reviewer's to read, so the post stays open for it, with no trace of the reply.
    It cannot move the post either way until a step it can read is the latest one.
    """
    conversation_id = start(db, config)
    lead = say(db, config, "orchestrator", conversation_id, LEAD, resolution="open")
    conversations.remove(db, config, conversation_id, "reviewer", actor="orchestrator")
    hidden = say(
        db,
        config,
        "assistant",
        conversation_id,
        "settled while away",
        reply_to=lead["message_id"],
        resolution="resolve",
    )
    conversations.add(db, config, conversation_id, "reviewer", actor="orchestrator")

    assert shown(db, config, "orchestrator", conversation_id, lead["message_id"])["resolution"]["state"] == "resolved"
    assert shown(db, config, "reviewer", conversation_id, lead["message_id"])["resolution"] == {"state": "open"}
    assert open_ids(db, config, "reviewer") == [lead["message_id"]] and open_ids(db, config, "orchestrator") == []
    before = (count(db, "posts"), count(db, "post_resolutions"))
    for action in ("resolve", "reopen"):
        detail = refused(
            "invalid_request",
            say,
            db,
            config,
            "reviewer",
            conversation_id,
            "x",
            reply_to=lead["message_id"],
            resolution=action,
        )
        assert hidden["message_id"] not in detail and "assistant" not in detail and "settled while away" not in detail
    assert (count(db, "posts"), count(db, "post_resolutions")) == before

    # Once a step the reviewer can read is the latest, it sees that step and may act on it.
    back = say(
        db, config, "orchestrator", conversation_id, "reopened", reply_to=lead["message_id"], resolution="reopen"
    )
    state = shown(db, config, "reviewer", conversation_id, lead["message_id"])["resolution"]
    assert (state["state"], state["by"]["message_id"]) == ("open", back["message_id"])
    assert say(db, config, "reviewer", conversation_id, "done", reply_to=lead["message_id"], resolution="resolve")[
        "created"
    ]
