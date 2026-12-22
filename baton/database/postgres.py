"""Experimental, opt-in PostgreSQL connection, and version 1 of its schema: direct messages outside any job.

Nothing in Baton selects this module: a developer imports it and passes a `PostgresTarget`. It needs the
`postgres` extra. SQLite remains the backend for every workspace. `connect_postgres` checks nothing about the schema
it reaches; `postgres_workspace.py` installs, upgrades and opens a complete workspace.

Only SQL with named parameters runs here. Statements written for SQLite's `?` are refused, never translated, so an
operation that has not been ported fails before it writes.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Generator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, Engine
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool

from baton.config import ConfigError

from .driver import Connection, _Result

__all__ = ["PostgresConnection", "PostgresTarget", "connect_postgres", "create_message_store", "lock_key"]

# Lowercase and unquoted, so the name is the same in SQL text, in `search_path` and in the lock key.
_SCHEMA_NAME = re.compile(r"[a-z_][a-z0-9_]{0,62}")

# How long a statement waits for any lock, as long as SQLite's connections wait.
_LOCK_TIMEOUT = "30s"

# Version 1, which is what `DirectMessage.send` reads and writes, and no more. Columns that belong to jobs,
# conversations and aliases exist because the shared INSERT names them; their CHECKs refuse a value, since the tables
# behind them are not here. `postgres_workspace.upgrade_workspace` recognizes a store by exactly these statements, so
# they never change.
_MESSAGE_TABLES = (
    """CREATE TABLE message_requests (
        request_id TEXT PRIMARY KEY,
        request_digest TEXT NOT NULL,
        message_id TEXT NOT NULL,
        seq BIGINT,
        seqs TEXT,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE posts (
        post_key BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        id TEXT NOT NULL UNIQUE,
        job_id TEXT CHECK (job_id IS NULL),
        conversation_id TEXT CHECK (conversation_id IS NULL),
        conversation_seq BIGINT CHECK (conversation_seq IS NULL),
        sender TEXT,
        author_kind TEXT,
        alias_id TEXT CHECK (alias_id IS NULL),
        alias TEXT,
        alias_code TEXT,
        text TEXT NOT NULL,
        relayed TEXT,
        notice TEXT,
        reply_to TEXT,
        attention TEXT,
        needs_decision INTEGER NOT NULL DEFAULT 0,
        at TEXT NOT NULL
    )""",
    """CREATE TABLE deliveries (
        post_id TEXT NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
        recipient TEXT NOT NULL,
        seq BIGINT NOT NULL,
        delivered_at TEXT,
        PRIMARY KEY (recipient, seq),
        UNIQUE (post_id, recipient)
    )""",
    """CREATE TABLE mailboxes (
        recipient TEXT PRIMARY KEY,
        last_seq BIGINT NOT NULL,
        read_seq BIGINT NOT NULL
    )""",
    # A rolled-back send can leave a gap in `pos`. The store lock keeps `pos` in commit order, so a reader that has
    # seen one position never finds a lower one appearing later.
    """CREATE TABLE events (
        pos BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        job_id TEXT CHECK (job_id IS NULL),
        seq BIGINT NOT NULL,
        at TEXT NOT NULL,
        actor TEXT NOT NULL,
        audience TEXT,
        kind TEXT NOT NULL,
        summary TEXT NOT NULL,
        data TEXT NOT NULL
    )""",
    "CREATE INDEX events_by_audience ON events (audience, pos)",
)


@dataclass(frozen=True, kw_only=True)
class PostgresTarget:
    """Where one store lives, given by trusted host-side code and never by a tool caller.

    It takes separate fields, not a URL. Without a password, libpq uses its own sources, such as `~/.pgpass`.
    """

    host: str
    database: str
    user: str
    schema: str
    port: int = 5432
    password: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not _SCHEMA_NAME.fullmatch(self.schema):
            raise ConfigError("a PostgreSQL schema is 1-63 lowercase letters, digits or underscores, no digit first")


def lock_key(purpose: str, name: str) -> int:
    """One advisory lock per purpose and schema or role. Such locks are per database, so the name is enough."""
    digest = hashlib.sha256(f"baton {purpose} {name}".encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


class PostgresConnection(Connection):
    """A connection to one PostgreSQL schema, with the transaction and snapshot contract of `Connection`.

    The driver is in autocommit, and each block sends its own BEGIN. Methods not overridden here are SQLite's and
    fail on this connection.

    It is one server session for life. What a caller checked and the locks it holds end with that session, so once it
    is lost every use raises, where SQLAlchemy alone would connect again after a rollback.
    """

    __slots__ = ("schema", "_store_key")

    def __init__(self, engine: Engine, schema: str) -> None:
        super().__init__(engine, dispose_engine_on_close=True)
        self.schema = schema
        self._store_key = lock_key("store", schema)

    def execute(self, statement: Any, params: Sequence[Any] | Mapping[str, Any] = ()) -> _Result:
        if isinstance(statement, str):
            if not isinstance(params, Mapping) and len(params):
                raise TypeError("this statement has positional parameters and is not ported to PostgreSQL")
            statement = text(statement)
        return super().execute(statement, params)

    @property
    def _lost(self) -> bool:
        return self._connection.invalidated and not self._connection.closed

    def _refuse_lost(self) -> None:
        if self._lost:
            raise RuntimeError("this PostgreSQL connection was lost and cannot be used again: open a new one")

    # Every use of the session goes through one of these two, and either could make SQLAlchemy reconnect.
    def _call(self, function: Any, *args: Any) -> Any:
        self._refuse_lost()
        return super()._call(function, *args)

    def _driver_connection(self) -> Any:
        self._refuse_lost()
        return super()._driver_connection()

    def rollback(self) -> None:
        if not self._lost:  # The server has already rolled back what a lost session left.
            super().rollback()

    @staticmethod
    def _translate_error(exc: DBAPIError) -> None:
        if exc.orig is None:
            raise exc
        raise exc.orig from exc

    @property
    def _status(self) -> str:
        """libpq's transaction status: IDLE, INTRANS, INERROR after a failed statement, UNKNOWN once lost."""
        if self._connection.closed or self._connection.invalidated:
            return "UNKNOWN"
        return self._driver_connection().info.transaction_status.name

    @property
    def in_transaction(self) -> bool:
        # A lost connection is in none: the server has rolled back, and a ROLLBACK would hide the first error.
        return self._status in ("INTRANS", "INERROR")

    def commit(self) -> None:
        self._refuse_failed()
        super().commit()

    def _refuse_failed(self) -> None:
        """Roll back and raise if a statement has failed: PostgreSQL answers its COMMIT with a silent rollback."""
        if self._status == "INERROR":
            self.execute("ROLLBACK")
            raise RuntimeError("a statement failed inside this PostgreSQL transaction, so it was rolled back")

    def transaction(self) -> AbstractContextManager[Connection]:
        return _transaction(self)

    def snapshot(self) -> AbstractContextManager[None]:
        return _snapshot(self)


@contextmanager
def _block(conn: PostgresConnection, begin: str) -> Generator[None]:
    conn.execute(begin)
    try:
        yield
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    conn._refuse_failed()  # The block may have caught a statement's error; its work must not look stored.
    if not conn.in_transaction:
        raise RuntimeError("this PostgreSQL transaction ended before its block did")
    conn.execute("COMMIT")


@contextmanager
def _transaction(conn: PostgresConnection) -> Generator[Connection]:
    """Run one write transaction, alone in its store from its first read to its commit.

    READ COMMITTED is named because each statement must take a new snapshot. Under a stricter level the wait for the
    lock would fix the snapshot, and a retry would miss the row that the winner had just committed.
    """
    if conn.in_transaction:
        raise RuntimeError("nested write transactions are not supported")
    with _block(conn, "BEGIN ISOLATION LEVEL READ COMMITTED READ WRITE"):
        conn.execute("SELECT pg_advisory_xact_lock(:store)", {"store": conn._store_key}).one()
        yield conn


@contextmanager
def _snapshot(conn: PostgresConnection) -> Generator[None]:
    """Use an existing transaction, or own one read snapshot, which its first query fixes as in SQLite."""
    if conn.in_transaction:
        yield
        return
    with _block(conn, "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY"):
        yield


def connect_postgres(target: PostgresTarget) -> PostgresConnection:
    """Open the target or raise the driver's error. It creates nothing and never falls back to SQLite."""
    url = URL.create(
        "postgresql+psycopg",
        username=target.user,
        password=target.password,
        host=target.host,
        port=target.port,
        database=target.database,
    )
    try:
        # Each connection owns its engine, so no password stays in the driver's engine cache.
        engine = create_engine(
            url,
            isolation_level="AUTOCOMMIT",
            poolclass=NullPool,
            hide_parameters=True,
            connect_args={
                "connect_timeout": 30,
                "client_encoding": "utf8",
                # Only the store's own schema, never `public`.
                "options": f"-c search_path={target.schema} -c lock_timeout={_LOCK_TIMEOUT}",
            },
        )
    except ImportError as exc:
        raise ConfigError("PostgreSQL needs Baton's optional driver: install baton[postgres]") from exc
    return PostgresConnection(engine, target.schema)


def create_message_store(conn: PostgresConnection) -> None:
    """Create a version 1 store, refusing a schema that already exists. New work installs a workspace instead."""
    with conn.transaction():
        conn.execute(f"CREATE SCHEMA {conn.schema}")
        for statement in _MESSAGE_TABLES:
            conn.execute(statement)
