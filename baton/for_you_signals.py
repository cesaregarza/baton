"""Host-local observations for ranking experiments. Only a displayed post can acquire feedback."""

from __future__ import annotations

import hashlib
import logging
import sqlite3
import time
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any, NamedTuple

from baton.config import Config
from baton.database import Connection
from baton.database.schema import FOR_YOU_IMPRESSIONS
from baton.errors import Forbidden, InvalidRequest

POLICY = "reply-activity-v1"


class Impression(NamedTuple):
    conversation_id: str
    message_id: str
    seq: int
    reason: str
    age_in_posts: int
    first_visit: bool
    preview_bytes: int


def _cutoff(days: int) -> float:
    return time.time() - days * 86400


def ensure_schema(conn: Connection, days: int) -> None:
    with conn.transaction():
        for statement in FOR_YOU_IMPRESSIONS:
            conn.execute(statement)
        conn.execute("DELETE FROM for_you_impressions WHERE shown_at < ?", (_cutoff(days),))


def _batch(receipt: str) -> str:
    # A stable grouping key cannot be passed back as a valid feed receipt.
    return hashlib.sha256(receipt.encode()).hexdigest()[:32]


@contextmanager
def _optional_write() -> Generator[None, None, None]:
    # The underlying operation succeeded already. Never prompt a retry of a committed send.
    try:
        yield
    except sqlite3.Error as exc:
        logging.getLogger(__name__).warning("For You telemetry unavailable (%s)", type(exc).__name__)


def feed(
    conn: Connection,
    days: int,
    alias_id: str,
    receipt: str,
    shown: list[Impression],
    received: str | None,
    accepted: set[str],
) -> None:
    """One row per displayed line, in response order. Confirm only offers the reader actually accepted."""
    if not shown and not accepted:
        return
    with _optional_write(), conn.transaction():
        now = time.time()
        conn.execute("DELETE FROM for_you_impressions WHERE shown_at < ?", (_cutoff(days),))
        if received and accepted:
            batch = _batch(received)
            conn.executemany(
                "UPDATE for_you_impressions SET acknowledged_at = ?"
                " WHERE batch = ? AND alias_id = ? AND conversation_id = ? AND acknowledged_at IS NULL",
                [(now, batch, alias_id, thread) for thread in accepted],
            )
        batch = _batch(receipt)
        conn.executemany(
            "INSERT INTO for_you_impressions"
            " (alias_id, batch, position, policy, shown_at, conversation_id, message_id, seq, reason,"
            " age_in_posts, first_visit, preview_bytes) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(alias_id, batch, pos, POLICY, now, *row) for pos, row in enumerate(shown, 1)],
        )


# One entry per kind of evidence. No tool arguments or response text are copied.
_ACTIONS = {
    "search": ("search_at", ""),
    "history": ("history_at", ""),
    "get_message": ("opened_at", ", open_via = 'get_message'"),
    "read_history": ("opened_at", ", open_via = 'read_history'"),
    "reply": ("replied_at", ", reply_id = :reply_id"),
}


def follow_up(
    conn: Connection,
    config: Config,
    identity: dict[str, Any] | None,
    action: str,
    message_ids: list[str],
    reply_id: str | None = None,
) -> None:
    """Credit the first action of this kind on the most recent impression for this alias and post only."""
    days = config.for_you.telemetry_days
    if (
        not days
        or not config.for_you.enabled
        or not identity
        or identity["effective_role"] != "guest"
        or not message_ids
    ):
        return
    field, extra = _ACTIONS[action]
    targets = {f"m{i}": mid for i, mid in enumerate(message_ids)}
    marks = ", ".join(f":{key}" for key in targets)
    with _optional_write():
        conn.execute(
            f"UPDATE for_you_impressions SET {field} = :now{extra}"
            f" WHERE {field} IS NULL AND shown_at >= :cutoff AND id IN ("
            " SELECT MAX(id) FROM for_you_impressions WHERE alias_id = :reader"
            f" AND message_id IN ({marks}) GROUP BY message_id)",
            dict(
                now=time.time(),
                cutoff=_cutoff(days),
                reader=identity["alias_id"],
                **targets,
                reply_id=reply_id,
            ),
        )


def page(conn: Connection, config: Config, after: int, limit: int) -> dict[str, Any]:
    """A page of current outcomes. Start over at zero to include new actions on older impressions."""
    days = config.for_you.telemetry_days
    if not config.for_you.enabled or not days:
        raise Forbidden("set [for_you] telemetry_days to enable local signals")
    if not 0 <= after < 2**63 or not 1 <= limit <= 1000:
        raise InvalidRequest("after must be a nonnegative impression ID and limit must be 1-1000")
    rows = (
        conn.execute(
            "SELECT * FROM for_you_impressions WHERE id > ? AND shown_at >= ? ORDER BY id LIMIT ?",
            (after, _cutoff(days), limit + 1),
        ).fetchall()
        if conn.table_exists("for_you_impressions")
        else []
    )
    return {
        "impressions": [dict(row) for row in rows[:limit]],
        "next_after": rows[limit - 1]["id"] if len(rows) > limit else None,
    }
