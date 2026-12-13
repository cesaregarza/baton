"""Host-local observations for ranking experiments. Only a displayed post can acquire feedback."""

from __future__ import annotations

import hashlib
import logging
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable
from itertools import islice
from typing import Any, NamedTuple

from baton.config import Config, ConfigError
from baton.database import Connection, connection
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


# One entry per kind of evidence. No tool arguments or response text are copied.
_ACTIONS = {
    "search": ("search_at", ""),
    "history": ("history_at", ""),
    "get_message": ("opened_at", ", open_via = 'get_message'"),
    "read_history": ("opened_at", ", open_via = 'read_history'"),
    "reply": ("replied_at", ", reply_id = :reply_id"),
}
_MAX_PENDING = 256
_log = logging.getLogger(__name__)


def _write_now(conn: Connection, write: Callable[[Connection], None]) -> None:
    """Try once on the caller's connection. Leave its normal write timeout unchanged."""
    timeout = conn.execute("PRAGMA busy_timeout").one()[0]
    conn.execute("PRAGMA busy_timeout = 0")
    try:
        with conn.transaction():
            write(conn)
    finally:
        conn.execute(f"PRAGMA busy_timeout = {timeout}")


class Recorder:
    """One ordered queue per host. Only a busy writer starts a thread, which exits when caught up."""

    def __init__(self, config: Config) -> None:
        self._path = config.db_path
        self._days = config.for_you.telemetry_days
        self._lock = threading.Lock()
        self._pending: deque[Callable[[Connection], None]] = deque()

    def _submit(self, conn: Connection, write: Callable[[Connection], None]) -> None:
        # Keep the head in the queue through commit. Later offers cannot overtake queued actions.
        with self._lock:
            if not self._pending:
                try:
                    _write_now(conn, write)
                    return
                except sqlite3.Error as exc:
                    if not getattr(exc, "sqlite_errorname", "").startswith("SQLITE_BUSY"):
                        _log.warning("For You telemetry unavailable (%s)", type(exc).__name__)
                        return
            if len(self._pending) >= _MAX_PENDING:
                _log.warning("For You telemetry queue full, dropped one observation")
                return
            self._pending.append(write)
            if len(self._pending) == 1:
                # Finish outstanding work on normal process exit, even if the caller is a daemon thread.
                try:
                    threading.Thread(target=self._drain, name="for-you-signals", daemon=False).start()
                except RuntimeError:
                    self._pending.clear()
                    _log.warning("For You telemetry writer could not start")

    def _drain(self) -> None:
        try:
            with connection(self._path) as conn:
                while True:
                    # Wait on SQLite without holding the queue lock. Keep each write transaction short.
                    with conn.transaction():
                        with self._lock:
                            batch = list(islice(self._pending, 32))
                        for write in batch:
                            write(conn)
                    with self._lock:
                        for _ in batch:
                            self._pending.popleft()
                        if not self._pending:
                            return
        except (OSError, ConfigError, sqlite3.Error) as exc:
            with self._lock:
                _log.warning("For You telemetry lost %d observations (%s)", len(self._pending), type(exc).__name__)
                self._pending.clear()

    def feed(
        self,
        conn: Connection,
        alias_id: str,
        receipt: str,
        shown: list[Impression],
        received: str | None,
        accepted: set[str],
    ) -> None:
        """One row per displayed line. Only hashed receipts and display metadata enter the queue."""
        if not shown and not accepted:
            return
        now = time.time()
        previous = _batch(received) if received and accepted else None
        batch = _batch(receipt)

        def save(db: Connection) -> None:
            db.execute("DELETE FROM for_you_impressions WHERE shown_at < ?", (_cutoff(self._days),))
            if previous:
                db.executemany(
                    "UPDATE for_you_impressions SET acknowledged_at = ?"
                    " WHERE batch = ? AND alias_id = ? AND conversation_id = ? AND acknowledged_at IS NULL",
                    [(now, previous, alias_id, thread) for thread in accepted],
                )
            db.executemany(
                "INSERT INTO for_you_impressions"
                " (alias_id, batch, position, policy, shown_at, conversation_id, message_id, seq, reason,"
                " age_in_posts, first_visit, preview_bytes) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(alias_id, batch, pos, POLICY, now, *row) for pos, row in enumerate(shown, 1)],
            )

        self._submit(conn, save)

    def follow_up(
        self,
        conn: Connection,
        identity: dict[str, Any] | None,
        action: str,
        message_ids: list[str],
        reply_id: str | None = None,
    ) -> None:
        """Credit the first action of this kind on the most recent prior impression for the same guest."""
        if not identity or identity["effective_role"] != "guest" or not message_ids:
            return
        field, extra = _ACTIONS[action]
        targets = {f"m{i}": mid for i, mid in enumerate(message_ids)}
        marks = ", ".join(f":{key}" for key in targets)
        now, reader = time.time(), identity["alias_id"]

        def save(db: Connection) -> None:
            db.execute(
                f"UPDATE for_you_impressions SET {field} = :now{extra}"
                f" WHERE {field} IS NULL AND shown_at >= :cutoff AND id IN ("
                " SELECT MAX(id) FROM for_you_impressions WHERE alias_id = :reader AND shown_at <= :now"
                f" AND message_id IN ({marks}) GROUP BY message_id)",
                dict(now=now, cutoff=_cutoff(self._days), reader=reader, **targets, reply_id=reply_id),
            )

        self._submit(conn, save)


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
