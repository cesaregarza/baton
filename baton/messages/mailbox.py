"""Persist delivery records, sequence positions, and acknowledgments of delivery."""

from __future__ import annotations

import json
from contextlib import nullcontext
from typing import TYPE_CHECKING

from baton import events
from baton.database import Connection

if TYPE_CHECKING:
    from .post import Post

# Not a valid role name: no role can be mistaken for a host-authored notice.
HOST_ACTOR = "@host"


def deliver(conn: Connection, post: Post, recipient: str) -> int:
    """Give a stored post its next position and event in one recipient's inbox."""
    seq = conn.execute(
        "INSERT INTO mailboxes (recipient, last_seq, read_seq) VALUES (:recipient, 1, 0)"
        " ON CONFLICT (recipient) DO UPDATE SET last_seq = mailboxes.last_seq + 1 RETURNING last_seq",
        {"recipient": recipient},
    ).one()[0]
    conn.execute(
        "INSERT INTO deliveries (post_id, recipient, seq) VALUES (:post_id, :recipient, :seq)",
        {"post_id": post.message_id, "recipient": recipient, "seq": seq},
    )
    data = {"message_id": post.message_id, "seq": seq}
    if post.identity:
        data["alias_id"] = post.identity["alias_id"]
    events.append(
        conn,
        job_id=post.job_id,
        seq=None if post.job_id else seq,
        actor=post.sender or HOST_ACTOR,
        audience=recipient,
        kind="message",
        summary=f"message {seq} from {post.sender or 'the host'}",
        data=data,
    )
    return seq


def unread(conn: Connection, recipient: str) -> int:
    last_seq, read_seq = positions(conn, recipient)
    return last_seq - read_seq


def addressed_to(conn: Connection, recipient: str, seq: int, *, decisions: bool = True) -> bool:
    """Whether the recipient's message `seq` singles it out, rather than only reaching it.

    A direct message does, by definition. A conversation message does when its stored `attention` names
    the recipient, or, with `decisions`, when it asks for a decision; one that does neither still arrives,
    but singles nobody out. The stored list was checked against the roles and the conversation's
    participants when the message was sent, and the text is never read. A missing delivery singles nobody
    out either.
    """
    row = conn.execute(
        "SELECT conversation_id, attention, needs_decision FROM messages WHERE recipient = ? AND seq = ?",
        (recipient, seq),
    ).fetchone()
    if row is None:
        return False
    if row["conversation_id"] is None:
        return True
    return (decisions and bool(row["needs_decision"])) or recipient in json.loads(row["attention"] or "[]")


def first_unread_seq(conn: Connection, recipient: str) -> int | None:
    last_seq, read_seq = positions(conn, recipient)
    return read_seq + 1 if read_seq < last_seq else None


def read_seq(conn: Connection, recipient: str) -> int:
    return positions(conn, recipient)[1]


def mark_read(conn: Connection, recipient: str, seq: int) -> None:
    """Advance the delivered position, and retire every wake the read has answered.

    A wake for messages now read would only replay them, and that holds for a batch's reminders as
    well: scheduled, deferred over the cap, or already leased by a worker. Every state that is not
    terminal goes, in one transaction with the position, so a send that completes afterwards cannot
    revive one. That is the caller's transaction, or one of its own when the caller has none open.

    The two are matched differently on purpose. An original wake is found by the seq in its key, as
    it always was. A reminder is found by the read position its batch had when it was scheduled, so
    nothing here has to parse `messages:9:r2`. The CASE keeps the cast from every other key: PostgreSQL may
    evaluate the terms of an AND in any order, and refuses to cast text that is no number.
    """
    with nullcontext() if conn.in_transaction else conn.transaction():
        conn.execute("UPDATE mailboxes SET read_seq = ? WHERE recipient = ? AND read_seq < ?", (seq, recipient, seq))
        conn.execute(
            "UPDATE wakes SET status = 'superseded', finished_at = ? WHERE role = ?"
            " AND status IN ('pending', 'scheduled', 'capped')"
            " AND CASE WHEN ordinal IS NOT NULL THEN baseline_seq < ?"
            " WHEN key LIKE 'messages:%' THEN CAST(substr(key, 10) AS BIGINT) <= ? END",
            (events.now(), recipient, seq, seq),
        )


def positions(conn: Connection, recipient: str) -> tuple[int, int]:
    row = conn.execute(
        "SELECT last_seq, read_seq FROM mailboxes WHERE recipient = :recipient", {"recipient": recipient}
    ).fetchone()
    return (row["last_seq"], row["read_seq"]) if row else (0, 0)
