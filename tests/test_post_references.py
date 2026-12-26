"""Explicit references: a post names the posts it reviews or corrects, and each is found from its target.

Synthetic and offline: generic roles, a temporary data directory, and a recording stand-in for wake delivery.
The guest's read over MCP is in test_guest_posting.py, the swarm seat's tools in test_swarm.py and the CLI's
in test_remote_cli_threads.py. The upgrade is in test_migration_matrix.py.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from test_conversations import GROUP, count, group_config, mailbox, refused, say, start, woken
from test_messages import rid

from baton import conversations, events, messages, search
from baton.agents import Agent
from baton.config import Config, Role
from baton.database.store import connect
from baton.experiments.secretary.inbox import read as secretary_read

TABLES = ("posts", "post_references", "post_resolutions", "message_requests", "events", "deliveries")


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return group_config(tmp_path)


@pytest.fixture
def db(config: Config) -> sqlite3.Connection:
    connection = connect(config.db_path)
    yield connection
    connection.close()


def review(post: dict[str, Any]) -> dict[str, str]:
    return {"kind": "review", "message_id": post["message_id"]}


def correction(post: dict[str, Any]) -> dict[str, str]:
    return {"kind": "correction", "message_id": post["message_id"]}


def shown(db: Any, config: Config, role: str, conversation_id: str, post: dict[str, Any]) -> dict[str, Any]:
    """One message as `role` reads it in history."""
    page = conversations.history(db, role, conversation_id, config=config)
    [found] = [message for message in page["messages"] if message["message_id"] == post["message_id"]]
    return found


def sources(db: Any, config: Config, role: str, target: dict[str, Any], **page: Any) -> list[tuple[str, str]]:
    """The (kind, source id) pairs `role` finds from `target`."""
    listed = messages.list_references(db, config, role, target["message_id"], **page)
    return [(found["kind"], found["message_id"]) for found in listed["references"]]


def test_a_reply_to_one_post_reviews_two_others_and_each_is_found_from_its_target(db, config) -> None:
    conversation_id = start(db, config)
    a = say(db, config, "orchestrator", conversation_id, "A: which filing year do we need?")
    b = say(db, config, "assistant", conversation_id, "B: the 2024 total is 41")
    c = say(db, config, "assistant", conversation_id, "C: the 2023 total is 38")
    lead = say(db, config, "assistant", conversation_id, "the mirror still needs a check", resolution="open")
    before = (count(db, "deliveries"), count(db, "events"))

    answer = say(
        db,
        config,
        "reviewer",
        conversation_id,
        "2024. B checks out against the index. C should read 39.",
        reply_to=a["message_id"],
        references=[review(b), correction(c)],
    )
    assert answer["references"] == [review(b), correction(c)]
    # The links add no delivery, event or wake, and the post reaches a mailbox only through attention.
    assert answer["seqs"] == {} and (count(db, "deliveries"), count(db, "events")) == before and woken(config) == []

    for role in GROUP:
        seen = shown(db, config, role, conversation_id, answer)
        assert seen["reply_to"]["message_id"] == a["message_id"], role
        assert seen["references"] == [{**review(b), "seq": 2}, {**correction(c), "seq": 3}], role
        assert search.get_message(db, config, role, answer["message_id"])["references"] == seen["references"]
        # A target reads as it always has, and so does a post that only sits under the reply's parent.
        for plain in (a, b, c):
            assert "references" not in shown(db, config, role, conversation_id, plain), role
        # Each target leads to the reply, though neither has a reply of its own. The parent leads nowhere:
        # answering a post is no review of it.
        assert sources(db, config, role, b) == [("review", answer["message_id"])], role
        assert sources(db, config, role, c) == [("correction", answer["message_id"])], role
        assert sources(db, config, role, a) == [], role

    # A history read at a fixed head carries the links of the posts up to that head, and nothing of a later one.
    at = shown(db, config, "assistant", conversation_id, answer)["seq"]
    thread = Agent(db, config, "assistant").thread(conversation_id)
    head = thread.read(through_seq=at)["messages"]
    assert head[-1]["references"] == [{**review(b), "seq": 2}, {**correction(c), "seq": 3}]
    earlier = thread.read(through_seq=at - 1)
    assert answer["message_id"] not in str(earlier) and not any("references" in one for one in earlier["messages"])

    found = messages.list_references(db, config, "assistant", c["message_id"])
    assert (found["message_id"], found["conversation_id"], found["seq"]) == (c["message_id"], conversation_id, 3)
    assert found["next_seq"] is None
    [entry] = found["references"]
    source = shown(db, config, "assistant", conversation_id, answer)
    assert entry == {
        "kind": "correction",
        "message_id": answer["message_id"],
        "seq": source["seq"],
        "from_role": "reviewer",
        "at": source["at"],
    }

    # A direct review has no parent, and joins the list of its target in board order.
    direct = say(db, config, "orchestrator", conversation_id, "B also matches the mirror", references=[review(b)])
    assert shown(db, config, "assistant", conversation_id, direct)["reply_to"] is None
    assert sources(db, config, "assistant", b) == [("review", answer["message_id"]), ("review", direct["message_id"])]

    # A reference moves no tracked post, and a step carries references without either changing the other.
    say(db, config, "reviewer", conversation_id, "reviewed, not settled", references=[review(lead)])
    assert shown(db, config, "reviewer", conversation_id, lead)["resolution"] == {"state": "open"}
    settled = say(
        db,
        config,
        "reviewer",
        conversation_id,
        "settled, and C is corrected above",
        reply_to=lead["message_id"],
        resolution="resolve",
        references=[correction(c)],
    )
    assert settled["resolution"] == {"action": "resolve", "message_id": lead["message_id"]}
    seen = shown(db, config, "assistant", conversation_id, settled)
    assert (seen["resolution"], seen["references"]) == ({"action": "resolve"}, [{**correction(c), "seq": 3}])
    assert shown(db, config, "assistant", conversation_id, lead)["resolution"]["state"] == "resolved"
    assert "resolution" not in shown(db, config, "assistant", conversation_id, c)

    # Naming a reader in attention is still the only thing that delivers, and the copy carries the links.
    say(db, config, "reviewer", conversation_id, "please look", references=[review(b)], attention=["assistant"])
    assert [(call["role"], call["first_unread_seq"]) for call in woken(config)] == [("assistant", 1)]
    [delivered] = messages.read(db, "assistant", config=config)["messages"]
    assert delivered["references"] == [{**review(b), "seq": 2}]


def test_an_invalid_reference_is_refused_and_stores_nothing(db, config) -> None:
    conversation_id = start(db, config, ["orchestrator", "reviewer"])
    elsewhere = start(db, config)
    early = say(db, config, "orchestrator", conversation_id, "posted before the assistant joined")
    conversations.add(db, config, conversation_id, "assistant", actor="orchestrator")
    seen = say(db, config, "orchestrator", conversation_id, "posted after the assistant joined")
    foreign = say(db, config, "orchestrator", elsewhere, "a post of another thread")
    direct = messages.send(db, sender="orchestrator", recipient="assistant", text="just for you")
    good = review(seen)
    before = [count(db, table) for table in TABLES]

    not_seen = "must be a message in"
    cases: list[tuple[str, Any, str]] = [
        ("a bare id", seen["message_id"], "must be a list of 1-8"),
        ("an empty list", [], "must be a list of 1-8"),
        ("too many", [{"kind": "review", "message_id": f"msg_{n}"} for n in range(9)], "must be a list of 1-8"),
        ("a bare id in the list", [seen["message_id"]], "exactly kind and message_id"),
        ("no kind", [{"message_id": seen["message_id"]}], "exactly kind and message_id"),
        ("an extra field", [{**good, "note": "looks right"}], "exactly kind and message_id"),
        ("an unknown kind", [{**good, "kind": "approval"}], "kind must be one of review, correction"),
        ("a kind that is no string", [{**good, "kind": ["review"]}], "kind must be one of review, correction"),
        ("an id that is no string", [{"kind": "review", "message_id": 7}], "must be the message_id of a post"),
        ("an empty id", [{"kind": "review", "message_id": ""}], "must be the message_id of a post"),
        ("an oversized id", [{"kind": "review", "message_id": "m" * 101}], "must be the message_id of a post"),
        ("the same post twice", [good, good], "more than once"),
        ("the same post under both kinds", [good, correction(seen)], "more than once"),
        ("a post that does not exist", [{"kind": "review", "message_id": "msg_nonexistent"}], not_seen),
        ("a post from before the sender joined", [review(early)], not_seen),
        ("a direct message the sender received", [review(direct)], not_seen),
        ("a post of another conversation", [review(foreign)], not_seen),
        ("one bad target after a good one", [good, correction(early)], not_seen),
    ]
    details = {}
    for label, given, expected in cases:
        detail = refused("invalid_request", say, db, config, "assistant", conversation_id, "x", references=given)
        assert expected in detail, (label, detail)
        assert [count(db, table) for table in TABLES] == before, label
        details[label] = detail
    # A missing post, a hidden one, a direct message and a foreign one are told apart by nothing.
    assert len({details[label] for label, _, expected in cases if expected == not_seen}) == 1
    for hidden in (early, direct, foreign):
        assert hidden["message_id"] not in str(details)

    # A direct message carries no references, and a link that fails to store takes the whole post with it.
    with pytest.raises(Exception, match="references: only a conversation send carries that"):
        Agent(db, config, "orchestrator").send("x", to="assistant", references=[good])
    db.execute(
        "CREATE TEMP TRIGGER fail_second AFTER INSERT ON post_references WHEN NEW.position = 1"
        " BEGIN SELECT RAISE(ABORT, 'second link failed'); END"
    )
    request_id = rid("late-failure")
    reference_free = say(db, config, "assistant", conversation_id, "an ordinary post still sends")
    both = {"references": [good, correction(reference_free)], "request_id": request_id, "attention": ["reviewer"]}
    before = [count(db, table) for table in TABLES]
    with pytest.raises(sqlite3.IntegrityError, match="second link failed"):
        say(db, config, "assistant", conversation_id, "retry me", **both)
    assert [count(db, table) for table in TABLES] == before
    db.execute("DROP TRIGGER fail_second")
    sent = say(db, config, "assistant", conversation_id, "retry me", **both)
    assert sent["created"] and sent["references"] == both["references"] and "references" not in reference_free


def test_a_retried_send_replays_its_references_and_a_changed_one_conflicts(db, config) -> None:
    conversation_id = start(db, config)
    b = say(db, config, "assistant", conversation_id, "B")
    c = say(db, config, "assistant", conversation_id, "C")
    request = {"references": [review(b), correction(c)], "reply_to": b["message_id"], "request_id": rid("review")}
    first = say(db, config, "reviewer", conversation_id, "checked", **request)
    stored = [count(db, table) for table in TABLES]

    again = say(db, config, "reviewer", conversation_id, "checked", **request)
    assert {**again, "created": True} == first and again["created"] is False
    changes: list[Any] = [
        None,
        [review(b)],
        [review(b), review(c)],
        [correction(c), review(b)],
    ]
    for changed in changes:
        refused(
            "idempotency_conflict",
            say,
            db,
            config,
            "reviewer",
            conversation_id,
            "checked",
            **{**request, "references": changed},
        )
    assert [count(db, table) for table in TABLES] == stored

    # A send without references keeps the digest it had before the field existed, so its stored retry replays.
    old = rid("old")
    plain = say(db, config, "orchestrator", conversation_id, "tracked", resolution="open", request_id=old)
    digest = events.request_digest(
        "send",
        {
            "sender": "orchestrator",
            "conversation_id": conversation_id,
            "text": "tracked",
            "job_id": None,
            "resolution": "open",
        },
    )
    row = db.execute("SELECT request_digest FROM message_requests WHERE request_id = ?", (old,)).fetchone()
    assert row["request_digest"] == digest and "references" not in plain
    replayed = say(db, config, "orchestrator", conversation_id, "tracked", resolution="open", request_id=old)
    assert (replayed["created"], replayed["message_id"]) == (False, plain["message_id"])
    assert "references" not in replayed


def test_a_reader_sees_a_link_only_while_it_can_read_both_ends(db, config) -> None:
    """The assistant joins after B, leaves, and comes back. It is shown the links whose two posts fall inside
    its own stretches of the board, in history, in its mailbox copies and from the target."""
    conversation_id = start(db, config, ["orchestrator", "reviewer"])
    b = say(db, config, "orchestrator", conversation_id, "B, from before the assistant joined")
    conversations.add(db, config, conversation_id, "assistant", actor="orchestrator")
    c = say(db, config, "orchestrator", conversation_id, "C, from after it joined")
    look = {"attention": ["assistant"]}
    both = say(db, config, "reviewer", conversation_id, "on B and C", references=[review(b), correction(c)], **look)
    hidden_only = say(db, config, "reviewer", conversation_id, "on B alone", references=[correction(b)], **look)
    inbox = Agent(db, config, "assistant").inbox

    def by_id(page: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        return {message["message_id"]: message for message in page}

    def check(name: str, view: dict[str, dict[str, Any]], board: bool = True) -> None:
        mixed, lone = view[both["message_id"]], view[hidden_only["message_id"]]
        assert mixed.get("references") == ([{**correction(c), "seq": 3}] if board else None), name
        assert "references" not in lone, name
        assert b["message_id"] not in str([mixed, lone]), name

    check("history", by_id(conversations.history(db, "assistant", conversation_id, config=config)["messages"]))
    check("mailbox copies", by_id(messages.as_page_for(db, "assistant", mailbox(db, "assistant"), config=config)))
    check("context", by_id(Agent(db, config, "assistant").thread(conversation_id).read_context()["messages"]))
    # A read given no config still shows a current member the links of its own stretch.
    check("history without config", by_id(conversations.history(db, "assistant", conversation_id)["messages"]))
    ids = (both["message_id"], hidden_only["message_id"])
    check("get_message", {one: search.get_message(db, config, "assistant", one) for one in ids})
    assert sources(db, config, "assistant", c) == [("correction", both["message_id"])]
    # A target from before it joined answers exactly as a post that does not exist, and so for a stranger.
    absent = refused("unknown_message", messages.list_references, db, config, "assistant", "msg_nonexistent")
    hidden = refused("unknown_message", messages.list_references, db, config, "assistant", b["message_id"])
    assert hidden == absent.replace("msg_nonexistent", b["message_id"])
    refused("unknown_message", messages.list_references, db, config, "outsider", c["message_id"])
    # A reader who was there for both ends sees every link, and finds both sources from B.
    full = shown(db, config, "orchestrator", conversation_id, both)["references"]
    assert full == [{**review(b), "seq": 1}, {**correction(c), "seq": 3}]
    assert sources(db, config, "orchestrator", b) == [
        ("review", both["message_id"]),
        ("correction", hidden_only["message_id"]),
    ]

    # Removed, the assistant keeps its mailbox copies and loses the board, so the copies show no link at all.
    conversations.remove(db, config, conversation_id, "assistant", actor="orchestrator")
    waited = [event["message"] for event in inbox.wait(timeout_seconds=0)["events"] if event.get("message")]
    check("wait after removal", by_id(waited), board=False)
    check("inbox after removal", by_id(inbox.read(after_seq=0)["messages"]), board=False)
    # The same holds for a read given no config, which cannot know the role's flags and so needs membership.
    configless = by_id(messages.read(db, "assistant", after_seq=0)["messages"])
    check("inbox without config after removal", configless, board=False)
    assert c["message_id"] not in str(configless[both["message_id"]])
    gone = refused("unknown_message", messages.list_references, db, config, "assistant", c["message_id"])
    assert gone == absent.replace("msg_nonexistent", c["message_id"])
    away = say(db, config, "reviewer", conversation_id, "on C, while it was away", references=[review(c)])

    # Back in, it reads its earlier stretch again. The source posted while it was away stays hidden, and the
    # list from C neither counts it nor offers a page for it.
    conversations.add(db, config, conversation_id, "assistant", actor="orchestrator")
    check("inbox after rejoining", by_id(inbox.read(after_seq=0)["messages"]))
    check("inbox without config after rejoining", by_id(messages.read(db, "assistant", after_seq=0)["messages"]))
    first = messages.list_references(db, config, "assistant", c["message_id"], limit=1)
    assert [found["message_id"] for found in first["references"]] == [both["message_id"]]
    assert first["next_seq"] is None and away["message_id"] not in str(first)
    later = say(db, config, "reviewer", conversation_id, "on C again", references=[review(c)])
    first = messages.list_references(db, config, "assistant", c["message_id"], limit=1)
    second = messages.list_references(db, config, "assistant", c["message_id"], limit=1, after_seq=first["next_seq"])
    assert first["next_seq"] == first["references"][0]["seq"]
    assert [found["message_id"] for found in second["references"]] == [later["message_id"]]
    assert second["next_seq"] is None and away["message_id"] not in str([first, second])
    assert [found for _, found in sources(db, config, "reviewer", c)] == [
        both["message_id"],
        away["message_id"],
        later["message_id"],
    ]


def test_a_post_that_references_its_own_hidden_parent_names_no_parent(db, config) -> None:
    """X is posted before the assistant joins. A reply to X that also reviews X names no parent for the
    assistant in any read, so the hidden target's id does not come back as a parent. A reply to X that reviews
    nothing, or only another post, keeps the parent reference an ordinary reply has always had."""
    conversation_id = start(db, config, ["orchestrator", "reviewer"])
    x = say(db, config, "orchestrator", conversation_id, "X, from before the assistant joined")
    conversations.add(db, config, conversation_id, "assistant", actor="orchestrator")
    y = say(db, config, "orchestrator", conversation_id, "Y, from after it joined")
    answer = {"reply_to": x["message_id"], "attention": ["assistant"]}
    overlap = say(db, config, "orchestrator", conversation_id, "on X itself", references=[review(x)], **answer)
    split = say(db, config, "reviewer", conversation_id, "to X, on Y", references=[review(y)], **answer)
    plain = say(db, config, "reviewer", conversation_id, "an ordinary reply", **answer)
    ids = [one["message_id"] for one in (overlap, split, plain)]
    hidden_parent = {"message_id": x["message_id"], "seq": None}

    def by_id(page: list[dict[str, Any]], key: str = "message_id") -> dict[str, dict[str, Any]]:
        return {message[key]: message for message in page}

    def check(name: str, view: dict[str, dict[str, Any]], board: bool = True) -> None:
        both, other, ordinary = (view[one] for one in ids)
        assert both["reply_to"] is None and "references" not in both, name
        assert x["message_id"] not in str(both), name
        assert other["reply_to"] == hidden_parent and ordinary["reply_to"] == hidden_parent, name
        assert other.get("references") == ([{**review(y), "seq": y_seq}] if board else None), name

    y_seq = shown(db, config, "reviewer", conversation_id, y)["seq"]
    seqs = [shown(db, config, "reviewer", conversation_id, one)["seq"] for one in (overlap, split, plain)]
    inbox = Agent(db, config, "assistant").inbox
    check("history", by_id(conversations.history(db, "assistant", conversation_id, config=config)["messages"]))
    check("context", by_id(Agent(db, config, "assistant").thread(conversation_id).read_context()["messages"]))
    check("get_message", {one: search.get_message(db, config, "assistant", one) for one in ids})
    by_seq = [search.get_message(db, config, "assistant", conversation_id=conversation_id, seq=seq) for seq in seqs]
    check("get_message by seq", by_id(by_seq))

    # The attention read shapes the same three, and the overlapping reply adds no hidden parent to the replied set.
    mine, _, _ = conversations.attention_signals(db, config, "assistant", "assistant")
    check("attention signals", by_id([item for _, item in mine]), board=False)
    assert conversations.attention_signals(db, config, "assistant", "orchestrator")[2] == set()
    assert conversations.attention_signals(db, config, "assistant", "reviewer")[2] == {x["message_id"]}
    # The secretary's read gives a bare parent id, so it drops it on the overlapping reply alone.
    listed = secretary_read._by_id(db, config, "assistant", ids, 100, secretary_read.DEFAULT_BYTES)["messages"]
    assert [by_id(listed, "id")[one]["reply_to"] for one in ids] == [None, x["message_id"], x["message_id"]]

    conversations.remove(db, config, conversation_id, "assistant", actor="orchestrator")
    waited = [event["message"] for event in inbox.wait(timeout_seconds=0)["events"] if event.get("message")]
    check("wait after removal", by_id(waited), board=False)
    check("inbox after removal", by_id(inbox.read(after_seq=0)["messages"]), board=False)
    check("inbox without config after removal", by_id(messages.read(db, "assistant", after_seq=0)["messages"]), False)

    # A reader who was there for X sees the parent and the link.
    seen = shown(db, config, "reviewer", conversation_id, overlap)
    assert (seen["reply_to"]["seq"], seen["references"]) == (1, [{**review(x), "seq": 1}])


def test_a_target_the_reader_is_not_shown_is_not_named_as_the_parent_either(db, config) -> None:
    """The assistant holds mailbox copies of X and of Y, which answers X and reviews it. Removed from the
    thread, it is shown no link, so Y names no parent, though the copy of X would still give one a seq. Later X
    is no longer stored, and Y names no parent to anyone. A reply to X that reviews nothing, and one that
    reviews another post, keep the parent an ordinary reply has always had."""
    conversation_id = start(db, config)
    look = {"attention": ["assistant"]}
    x = say(db, config, "orchestrator", conversation_id, "X", **look)
    v = say(db, config, "orchestrator", conversation_id, "V", **look)
    answer = {"reply_to": x["message_id"], **look}
    y = say(db, config, "orchestrator", conversation_id, "Y, on X itself", references=[review(x)], **answer)
    other = say(db, config, "reviewer", conversation_id, "to X, on V", references=[review(v)], **answer)
    plain = say(db, config, "reviewer", conversation_id, "an ordinary reply", **answer)
    ids = [one["message_id"] for one in (y, other, plain)]

    def parents(page: list[dict[str, Any]], key: str = "message_id") -> list[Any]:
        """What each of the three names as its parent: an id, or None."""
        view = {message[key]: message["reply_to"] for message in page}
        return [view[one]["message_id"] if isinstance(view[one], dict) else view[one] for one in ids]

    kept = [None, x["message_id"], x["message_id"]]
    conversations.remove(db, config, conversation_id, "assistant", actor="orchestrator")
    without_config = messages.Inbox(connection=db, role="assistant")
    waited = [event["message"] for event in without_config.wait(timeout_seconds=0)["events"] if event.get("message")]
    read = messages.read(db, "assistant", after_seq=0)["messages"]
    configured = Agent(db, config, "assistant").inbox.read(after_seq=0)["messages"]
    for name, page in (("wait without config", waited), ("read without config", read), ("configured", configured)):
        assert parents(page)[0] is None, name
        [copy] = [message for message in page if message["message_id"] == y["message_id"]]
        assert "references" not in copy and x["message_id"] not in str(copy), name
    # The copy of X still gives the two other replies a parent in a read without a config, as it always has.
    assert parents(waited) == kept and parents(read) == kept

    # X is no longer stored. The reviewer was there for all of it, and Y names no parent to it now.
    db.execute("DELETE FROM posts WHERE id = ?", (x["message_id"],))
    history = conversations.history(db, "reviewer", conversation_id, config=config)["messages"]
    fetched = [search.get_message(db, config, "reviewer", one) for one in ids]
    for name, page in (("history", history), ("get_message", fetched)):
        assert parents(page) == kept, name
        [seen] = [message for message in page if message["message_id"] == y["message_id"]]
        assert "references" not in seen and x["message_id"] not in str(seen), name
        [split] = [message for message in page if message["message_id"] == other["message_id"]]
        assert split["reply_to"] == {"message_id": x["message_id"], "seq": None}, name
        assert [link["message_id"] for link in split["references"]] == [v["message_id"]], name
    listed = secretary_read._by_id(db, config, "reviewer", ids, 100, secretary_read.DEFAULT_BYTES)["messages"]
    assert parents(listed, "id") == kept
    # Y adds no parent to its author's replied set, and the reviewer's two replies still add theirs.
    assert conversations.attention_signals(db, config, "reviewer", "orchestrator")[2] == set()
    assert conversations.attention_signals(db, config, "orchestrator", "reviewer")[2] == {x["message_id"]}


def test_a_retry_is_refused_once_its_sender_can_no_longer_read_a_target(db, config) -> None:
    """The assistant may read every conversation when it reviews a post from before it joined, then loses that.
    Its retry gets the refusal a new send would, with no receipt naming the post, and stores nothing."""
    wide = replace(
        config, roles={**config.roles, "assistant": replace(config.roles["assistant"], can_view_all_conversations=True)}
    )
    conversation_id = start(db, config, ["orchestrator", "reviewer"])
    early = say(db, config, "orchestrator", conversation_id, "posted before the assistant joined")
    conversations.add(db, config, conversation_id, "assistant", actor="orchestrator")
    request = {"references": [review(early)], "request_id": rid("early"), "resolution": "open"}
    first = say(db, wide, "assistant", conversation_id, "reviewed", **request)
    stored = [count(db, table) for table in TABLES]

    detail = refused("invalid_request", say, db, config, "assistant", conversation_id, "reviewed", **request)
    assert "must be a message in" in detail and early["message_id"] not in detail
    refused("unknown_message", search.get_message, db, config, "assistant", early["message_id"])
    assert [count(db, table) for table in TABLES] == stored
    # With the access back the same retry replays, and the tracked post is as the first send left it.
    again = say(db, wide, "assistant", conversation_id, "reviewed", **request)
    assert {**again, "created": True} == first and again["created"] is False
    assert [count(db, table) for table in TABLES] == stored
    assert shown(db, wide, "assistant", conversation_id, first)["resolution"] == {"state": "open"}


def test_the_list_from_a_target_is_bounded_paged_and_read_from_its_index(db, config) -> None:
    conversation_id = start(db, config)
    target = say(db, config, "orchestrator", conversation_id, "the claim under review")
    for number in range(4):
        say(db, config, "assistant", conversation_id, f"ordinary {number}")
    sent = [
        say(db, config, "reviewer", conversation_id, f"review {number}", references=[review(target)])["message_id"]
        for number in range(5)
    ]

    pages, after = [], 0
    while after is not None:
        page = messages.list_references(db, config, "assistant", target["message_id"], limit=2, after_seq=after)
        pages.append([found["message_id"] for found in page["references"]])
        after = page["next_seq"]
    assert pages == [sent[0:2], sent[2:4], sent[4:]]
    past = messages.list_references(db, config, "assistant", target["message_id"], after_seq=2**63 - 1)
    assert (past["references"], past["next_seq"]) == ([], None)
    bad_pages: list[dict[str, Any]] = [
        {"limit": 0},
        {"limit": 51},
        {"limit": True},
        {"after_seq": -1},
        {"after_seq": "2"},
        {"after_seq": 2**63},  # past what the database can hold
    ]
    for bad in bad_pages:
        refused("invalid_request", messages.list_references, db, config, "assistant", target["message_id"], **bad)

    # A guest's page ends at the host's guest page bound, counted as a history page is, and paging loses none.
    guests = replace(config, roles={**config.roles, "guest": Role(name="guest", can_view_all_conversations=True)})
    entry = messages.list_references(db, guests, "guest", target["message_id"], limit=1)["references"][0]
    two = 2 * 2 * len(json.dumps(entry))
    guests = replace(guests, conversations=replace(guests.conversations, guest_history_page_bytes=two))
    pages, after = [], 0
    while after is not None:
        page = Agent(db, guests, "guest").references(target["message_id"], limit=50, after_seq=after)
        pages.append([found["message_id"] for found in page["references"]])
        after = page["next_seq"]
    assert pages == [sent[0:2], sent[2:4], sent[4:]]
    assert len(Agent(db, guests, "reviewer").references(target["message_id"], limit=50)["references"]) == 5
    tight = messages.list_references(db, guests, "guest", target["message_id"], page_bytes=1)
    assert ([found["message_id"] for found in tight["references"]], tight["next_seq"]) == ([sent[0]], entry["seq"])
    for bad_id in (None, "", 7, "m" * 101):
        refused("invalid_request", messages.list_references, db, config, "assistant", bad_id)

    # The sources come from the target's key in board order, and no post is scanned to find them.
    # This is the statement the list runs, for a restricted reader and for one that reads every conversation.
    for reader_config, reader in ((config, "assistant"), (guests, "guest")):
        sql, params = messages.references._sources_query(reader_config, reader)
        bound = {**params, "target": target["message_id"], "after_seq": 0, "limit": 3}
        assert len(db.execute(sql, bound).fetchall()) == 3
        plan = " | ".join(step["detail"] for step in db.execute("EXPLAIN QUERY PLAN " + sql, bound))
        assert "SEARCH r USING PRIMARY KEY (target_post_id=? AND source_seq>?)" in plan, plan
        assert "TEMP B-TREE" not in plan and "SCAN r" not in plan and "SCAN m" not in plan, plan
