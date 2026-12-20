"""Open posts by latest activity, and a resolve or reopen that is conditional on the step its sender saw.

Synthetic and offline, like test_open_posts.py, whose helpers these cases reuse. The swarm seat's lost reply is
in test_swarm.py and the CLI's two paths are in test_remote_cli_threads.py.
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any

import pytest
from test_conversations import count, group_config, refused, say, start
from test_messages import rid
from test_open_posts import LEAD, open_ids, shown, steps

from baton import conversations, events, messages
from baton.config import Config
from baton.database.store import connect
from baton.errors import BatonError

DAYS = [f"2026-03-{day:02d}T09:00:00+00:00" for day in range(1, 8)]
STORED = ("posts", "deliveries", "post_resolutions", "message_requests", "events")


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return group_config(tmp_path)


@pytest.fixture
def db(config: Config) -> sqlite3.Connection:
    connection = connect(config.db_path)
    yield connection
    connection.close()


def stamp(db: Any, sent: dict[str, Any], when: str) -> str:
    """Give a stored post a synthetic time, in the post and in the opening step that copies it. Returns its id."""
    with db.transaction():
        db.execute("UPDATE posts SET at = ? WHERE id = ?", (when, sent["message_id"]))
        db.execute(
            "UPDATE post_resolutions SET opened_at = ? WHERE post_id = ? AND step = 1", (when, sent["message_id"])
        )
    return sent["message_id"]


def walk(db: Any, config: Config, role: str, **scope: Any) -> list[dict[str, Any]]:
    """Every page of the open list, following each cursor as it came."""
    pages, cursor = [], None
    while True:
        page = messages.list_open(db, config, role, before=cursor, **scope)
        pages.append(page)
        if page["next_cursor"] is None:
            return pages
        cursor = (page["next_cursor"]["at"], page["next_cursor"]["message_id"])


def listed(pages: list[dict[str, Any]]) -> list[str]:
    return [post["message_id"] for page in pages for post in page["posts"]]


def stored(db: Any) -> tuple[Any, ...]:
    return tuple(count(db, table) for table in STORED), steps(db)


def test_a_reopened_post_surfaces_by_its_latest_visible_step_with_stable_ties_and_paging(db, config) -> None:
    from baton.agents import Agent

    conversation_id = start(db, config)
    old = stamp(db, say(db, config, "orchestrator", conversation_id, "an old question", resolution="open"), DAYS[0])
    new = stamp(db, say(db, config, "orchestrator", conversation_id, "a newer question", resolution="open"), DAYS[1])
    # Until something moves a post, its latest step is its own opening, so both orders agree.
    assert open_ids(db, config, "reviewer") == open_ids(db, config, "reviewer", order="activity") == [new, old]

    answer = {"reply_to": old}
    closed = stamp(
        db, say(db, config, "assistant", conversation_id, "answered", resolution="resolve", **answer), DAYS[2]
    )
    assert open_ids(db, config, "reviewer", order="activity") == [new]
    again = stamp(db, say(db, config, "assistant", conversation_id, "not yet", resolution="reopen", **answer), DAYS[3])
    # The default order still goes by when each post was sent. Activity puts the reopened one first.
    assert open_ids(db, config, "reviewer") == [new, old]
    assert open_ids(db, config, "reviewer", order="activity") == [old, new]
    assert open_ids(db, config, "reviewer", order="activity", conversation_id=conversation_id) == [old, new]

    pages = walk(db, config, "reviewer", limit=1, order="activity")
    assert [listed([page]) for page in pages] == [[old], [new]]
    # The cursor carries the step's time, and the entry keeps the post's own time and names the step.
    assert pages[0]["next_cursor"] == {"at": DAYS[3], "message_id": old}
    [first] = pages[0]["posts"]
    assert (first["at"], first["resolution"]["state"], first["resolution"]["by"]["message_id"]) == (
        DAYS[0],
        "open",
        again,
    )

    # A post whose latest step has the same time as another's is placed by its id, the same way on every read.
    tied = stamp(db, say(db, config, "reviewer", conversation_id, "a third question", resolution="open"), DAYS[3])
    by_activity = [*sorted((old, tied), reverse=True), new]
    assert open_ids(db, config, "reviewer") == [tied, new, old]
    for size in (1, 2, 3):
        pages = walk(db, config, "reviewer", limit=size, order="activity")
        assert listed(pages) == by_activity, size
        assert all(len(page["posts"]) <= size for page in pages)
        assert walk(db, config, "reviewer", limit=size, order="activity") == pages  # unchanged data, unchanged pages

    # The newer post is closed and reopened while the reviewer is away. Those steps are not the reviewer's to read.
    conversations.remove(db, config, conversation_id, "reviewer", actor="orchestrator")
    away = {"reply_to": new}
    hidden = [
        stamp(db, say(db, config, "assistant", conversation_id, text, resolution=action, **away), when)
        for text, action, when in (("closed while away", "resolve", DAYS[4]), ("reopened", "reopen", DAYS[5]))
    ]
    conversations.add(db, config, conversation_id, "reviewer", actor="orchestrator")
    assert open_ids(db, config, "orchestrator", order="activity") == [new, *by_activity[:2]]
    pages = walk(db, config, "reviewer", limit=1, order="activity")
    assert listed(pages) == by_activity and walk(db, config, "reviewer", limit=1, order="activity") == pages
    # Nothing of the hidden steps reaches the reviewer: no sort key, no cursor and no state.
    assert [page["next_cursor"] and page["next_cursor"]["at"] for page in pages] == [DAYS[3], DAYS[3], None]
    assert pages[2]["posts"][0]["resolution"] == {"state": "open"}
    assert all(value not in str(pages) for value in (*hidden, DAYS[4], DAYS[5]))

    # A read at an earlier head keeps the state that head had.
    earlier = Agent(db, config, "orchestrator").thread(conversation_id).read(through_seq=3)
    [fixed] = [message for message in earlier["messages"] if message["message_id"] == old]
    assert (fixed["resolution"]["state"], fixed["resolution"]["by"]["message_id"]) == ("resolved", closed)
    for bad in ("newest", "", None, 1):
        refused("invalid_request", messages.list_open, db, config, "reviewer", order=bad)


def test_a_step_based_on_a_stale_read_is_refused_whole_and_the_current_step_can_be_acted_on(db, config) -> None:
    conversation_id = start(db, config)
    lead = say(db, config, "orchestrator", conversation_id, LEAD, resolution="open")["message_id"]
    # The reviewer reads the opening. Nothing has moved the post, so the step it saw is the post itself.
    assert shown(db, config, "reviewer", conversation_id, lead)["resolution"] == {"state": "open"}
    answer = {"reply_to": lead, "resolution": "resolve"}
    closed = say(db, config, "assistant", conversation_id, "answered", **answer)["message_id"]
    again = say(db, config, "assistant", conversation_id, "not yet", reply_to=lead, resolution="reopen")["message_id"]

    # The post is open again, so an unconditional close would land on the later round. This one names the
    # opening, and so do the ones naming the earlier close and a post that took no step. All store nothing.
    before = stored(db)
    for seen in (lead, closed, "msg_" + "0" * 16):
        stale = {**answer, "resolution_seen": seen, "request_id": rid("stale")}
        detail = refused(
            "invalid_request", say, db, config, "reviewer", conversation_id, "closing what I read", **stale
        )
        assert "resolution_seen" in detail and again not in detail and "assistant" not in detail, seen
        assert stored(db) == before, seen

    # After reading again, the reviewer names the step it now sees and the close is taken.
    state = shown(db, config, "reviewer", conversation_id, lead)["resolution"]
    assert (state["state"], state["by"]["message_id"]) == ("open", again)
    current = {**answer, "resolution_seen": again, "request_id": rid("current")}
    settled = say(db, config, "reviewer", conversation_id, "closing what I read", **current)
    assert settled["resolution"] == {"action": "resolve", "message_id": lead, "seen": again}
    back = say(
        db,
        config,
        "assistant",
        conversation_id,
        "one more round",
        reply_to=lead,
        resolution="reopen",
        resolution_seen=settled["message_id"],
    )
    assert back["resolution"] == {"action": "reopen", "message_id": lead, "seen": settled["message_id"]}

    # The post has moved on. The same request still replays its first answer and writes nothing.
    recorded = stored(db)
    replay = say(db, config, "reviewer", conversation_id, "closing what I read", **current)
    assert {**replay, "created": True} == settled and replay["created"] is False
    # The same request ID under another condition, or under none, is a different request.
    for changed in ({"resolution_seen": lead}, {"resolution_seen": None}):
        refused(
            "idempotency_conflict",
            say,
            db,
            config,
            "reviewer",
            conversation_id,
            "closing what I read",
            **{**current, **changed},
        )
    assert stored(db) == recorded and len(recorded[1]) == 5

    # An unconditional send keeps the digest it had before the condition existed, written out here in full.
    plain = {**answer, "request_id": rid("plain")}
    say(db, config, "orchestrator", conversation_id, "closing", **plain)
    old_digest = events.request_digest(
        "send",
        {
            "sender": "orchestrator",
            "conversation_id": conversation_id,
            "text": "closing",
            "job_id": None,
            "reply_to": lead,
            "resolution": "resolve",
        },
    )
    kept = db.execute("SELECT request_digest FROM message_requests WHERE request_id = ?", (plain["request_id"],))
    assert kept.fetchone()["request_digest"] == old_digest
    conditional = {**plain, "resolution_seen": back["message_id"]}
    refused("idempotency_conflict", say, db, config, "orchestrator", conversation_id, "closing", **conditional)

    # A replay is answered only to a sender who may still send here.
    conversations.remove(db, config, conversation_id, "reviewer", actor="orchestrator")
    refused("not_a_participant", say, db, config, "reviewer", conversation_id, "closing what I read", **current)


def test_a_condition_goes_only_with_a_resolve_or_reopen_and_never_reveals_a_hidden_step(db, config) -> None:
    from baton.agents import Agent

    conversation_id = start(db, config)
    lead = say(db, config, "orchestrator", conversation_id, LEAD, resolution="open")["message_id"]
    before = stored(db)
    answer = {"reply_to": lead, "resolution": "resolve"}
    for bad in (
        {"resolution": "open", "resolution_seen": lead},
        {"reply_to": lead, "resolution_seen": lead},
        {"resolution_seen": lead},
        {**answer, "resolution_seen": ""},
        {**answer, "resolution_seen": 7},
        {**answer, "resolution_seen": False},
    ):
        refused("invalid_request", say, db, config, "reviewer", conversation_id, "x", **bad)
        assert stored(db) == before, bad
    with pytest.raises(BatonError, match="resolution_seen: only a conversation send carries that") as raised:
        Agent(db, config, "reviewer").send("x", to="assistant", resolution_seen=lead)
    assert raised.value.code == "invalid_request" and stored(db) == before

    # The post is resolved while the reviewer is away. The latest step it can read is still the opening, and
    # naming that step moves nothing, with the same words a stale condition gets.
    conversations.remove(db, config, conversation_id, "reviewer", actor="orchestrator")
    hidden = say(db, config, "assistant", conversation_id, "settled while away", **answer)["message_id"]
    conversations.add(db, config, conversation_id, "reviewer", actor="orchestrator")
    assert shown(db, config, "reviewer", conversation_id, lead)["resolution"] == {"state": "open"}
    before = stored(db)
    details = {
        refused(
            "invalid_request",
            say,
            db,
            config,
            "reviewer",
            conversation_id,
            "x",
            reply_to=lead,
            resolution=action,
            resolution_seen=seen,
        )
        for action in ("resolve", "reopen")
        for seen in (lead, "msg_" + "0" * 16)
    }
    assert len(details) == 1 and hidden not in str(details) and "assistant" not in str(details)
    assert stored(db) == before


def test_two_decisions_on_the_same_step_leave_exactly_one(db, config) -> None:
    """Both racers read the same opening and each sends a close that is conditional on it."""
    conversation_id = start(db, config)
    lead = say(db, config, "orchestrator", conversation_id, LEAD, resolution="open")["message_id"]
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
                reply_to=lead,
                resolution="resolve",
                resolution_seen=lead,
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
    won = [outcome for outcome in outcomes.values() if isinstance(outcome, dict)]
    lost = [outcome for outcome in outcomes.values() if isinstance(outcome, BatonError)]
    assert len(won) == 1 and len(lost) == 1 and lost[0].code == "invalid_request", outcomes
    assert "resolution_seen" in str(lost[0])
    assert won[0]["resolution"] == {"action": "resolve", "message_id": lead, "seen": lead}
    assert [(step, action) for _, step, action, _ in steps(db)] == [(1, "open"), (2, "resolve")]
    assert count(db, "posts") == 2  # the refused close is not on the board either
    # The loser's read is now stale for a reopen too, and the winner's step is the one to name.
    loser = next(role for role, outcome in outcomes.items() if isinstance(outcome, BatonError))
    reopen = {"reply_to": lead, "resolution": "reopen"}
    refused("invalid_request", say, db, config, loser, conversation_id, "reopening", resolution_seen=lead, **reopen)
    assert say(db, config, loser, conversation_id, "reopening", resolution_seen=won[0]["message_id"], **reopen)[
        "created"
    ]
