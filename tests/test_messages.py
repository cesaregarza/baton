from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from baton import messages
from baton.errors import BatonError, IdempotencyConflict, InvalidRequest, RequestTooOld
from baton.messages import inbox


def rid(suffix: str, at: datetime | None = None) -> str:
    return f"{(at or datetime.now(UTC)):%Y%m%dT%H%M%SZ}-{suffix}"


def test_each_recipient_gets_a_gap_free_sequence(conn) -> None:
    for text in ("one", "two"):
        messages.send(conn, sender="planner", recipient="worker", text=text)
    messages.send(conn, sender="worker", recipient="planner", text="reply")

    page = messages.read(conn, "worker")
    assert [(m["seq"], m["text"]) for m in page["messages"]] == [(1, "one"), (2, "two")]
    assert (page["next_seq"], page["unread"], page["truncated"]) == (2, 0, False)
    assert [m["seq"] for m in messages.read(conn, "planner")["messages"]] == [1]


def test_a_read_without_a_cursor_returns_only_undelivered_messages(conn) -> None:
    messages.send(conn, sender="planner", recipient="worker", text="first")
    messages.read(conn, "worker")
    messages.send(conn, sender="planner", recipient="worker", text="second")

    assert [m["text"] for m in messages.read(conn, "worker")["messages"]] == ["second"]
    assert [m["text"] for m in messages.read(conn, "worker", after_seq=0)["messages"]] == ["first", "second"]


def test_paging_by_limit_continues_from_next_seq(conn) -> None:
    for index in range(5):
        messages.send(conn, sender="planner", recipient="worker", text=f"m{index}")
    first = messages.read(conn, "worker", after_seq=0, limit=2)
    second = messages.read(conn, "worker", after_seq=first["next_seq"], limit=2)
    assert [m["text"] for m in first["messages"] + second["messages"]] == ["m0", "m1", "m2", "m3"]
    assert second["unread"] == 1


def test_a_retry_replays_and_a_changed_retry_conflicts(conn) -> None:
    request_id = rid("retry")
    first = messages.send(conn, sender="planner", recipient="worker", text="once", request_id=request_id)
    again = messages.send(conn, sender="planner", recipient="worker", text="once", request_id=request_id)
    assert (first["created"], again["created"], again["seq"]) == (True, False, first["seq"])
    with pytest.raises(IdempotencyConflict):
        messages.send(conn, sender="planner", recipient="worker", text="different", request_id=request_id)
    assert len(messages.read(conn, "worker")["messages"]) == 1


def test_malformed_future_and_old_request_ids_are_refused_without_a_write(conn) -> None:
    # Built at run time: a dated id in a parametrize would change between collections.
    now = datetime.now(UTC)
    refusals = [
        ("no-time", InvalidRequest),
        ("20261399T000000Z-x", InvalidRequest),
        (rid("future", now + timedelta(hours=1)), InvalidRequest),
        (rid("old", now - timedelta(days=31)), RequestTooOld),
    ]
    for request_id, error in refusals:
        try:
            messages.send(conn, sender="planner", recipient="worker", text="x", request_id=request_id)
        except BatonError as refused:
            assert type(refused) is error, (request_id, refused)
        else:
            pytest.fail(f"{request_id} was accepted")
        assert messages.read(conn, "worker", after_seq=0)["messages"] == [], request_id


def test_oversized_messages_are_refused(conn) -> None:
    with pytest.raises(InvalidRequest):
        messages.send(conn, sender="planner", recipient="worker", text="x" * (messages.MAX_MESSAGE_BYTES + 1))
    # Non-ASCII text is measured escaped, so it hits the cap sooner.
    with pytest.raises(InvalidRequest):
        messages.send(conn, sender="planner", recipient="worker", text="é" * (messages.MAX_MESSAGE_BYTES // 6 + 1))


def test_a_backlog_does_not_block_a_dm_or_advance_delivery(conn) -> None:
    with conn.transaction():
        for i in range(500):
            messages.Post(sender="planner", text=str(i)).deliver(conn, ["worker"])
    sent = messages.send(conn, sender="planner", recipient="worker", text="latest")
    assert sent["seq"] == messages.unread(conn, "worker") == 501
    for remaining in (401, 301, 201, 101, 1, 0):
        page = messages.read(conn, "worker", limit=100)
        assert page["unread"] == remaining
    assert [m["message_id"] for m in page["messages"]] == [sent["message_id"]]


def test_a_message_missing_from_the_mailbox_reports_truncation(conn) -> None:
    messages.send(conn, sender="planner", recipient="worker", text="old")
    messages.send(conn, sender="planner", recipient="worker", text="new")
    messages.read(conn, "worker", limit=1)
    conn.execute("DELETE FROM deliveries WHERE seq = 1")  # a copy missing for some reason other than expiry

    page = messages.read(conn, "worker", after_seq=0)
    assert [m["text"] for m in page["messages"]] == ["new"]
    assert page["truncated"] is True
    # The event log never held the text.
    assert conn.execute("SELECT COUNT(*) FROM events WHERE data LIKE '%old%'").fetchone()[0] == 0


def test_truncated_does_not_flag_a_gap_between_kept_messages(conn) -> None:
    # The check sees only the message after the cursor being missing, so a hole between kept ones is not reported.
    for text in ("one", "two", "three"):
        messages.send(conn, sender="planner", recipient="worker", text=text)
    conn.execute("DELETE FROM deliveries WHERE recipient = 'worker' AND seq = 2")  # removed outside Baton

    page = messages.read(conn, "worker", after_seq=0)
    assert [m["seq"] for m in page["messages"]] == [1, 3]
    assert page["truncated"] is False


def test_wait_returns_messages_once_and_skips_ones_already_read(conn) -> None:
    messages.send(conn, sender="planner", recipient="worker", text="read elsewhere")
    messages.read(conn, "worker")
    messages.send(conn, sender="planner", recipient="worker", text="for wait")

    taken = inbox.wait(conn, "worker", timeout_seconds=0)
    assert [e["message"]["text"] for e in taken["events"]] == ["for wait"]
    assert inbox.wait(conn, "worker", timeout_seconds=0)["events"] == []
    assert messages.read(conn, "worker")["messages"] == []


def test_wait_times_out_empty(conn) -> None:
    assert inbox.wait(conn, "planner", timeout_seconds=0.1, poll_seconds=0.02) == {"events": [], "more": False}
