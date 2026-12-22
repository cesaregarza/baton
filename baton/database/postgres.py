"""Opt-in PostgreSQL connection, and version 1 of its schema: direct messages outside any job.

It needs the `postgres` extra, and SQLite remains the default. `connect_postgres` takes a `PostgresTarget` and checks
nothing about the schema it reaches; `postgres_workspace.py` installs, upgrades and opens a complete workspace, and
`route.py` opens the one that a host's configuration names.

Baton's domain modules give this connection the SQL they give SQLite, so that SQL must be valid on both. Only the
placeholder differs: a `?` is handed to the driver as its own. Nothing else in a statement is changed, so one that is
SQLite's alone fails on the server. What cannot be written once for both is a method of `Connection`, overridden here.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Generator, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, Engine
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool

from baton.config import ConfigError
from baton.errors import InvalidRequest

from .driver import Connection, StoreBusy, _Result
from .store import SchemaMismatch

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

    It takes separate fields, not a URL. Without a password, libpq uses its own sources, such as `~/.pgpass`. The two
    TLS settings are libpq's own, which also chooses them when they are None.
    """

    host: str
    database: str
    user: str
    schema: str
    port: int = 5432
    password: str | None = field(default=None, repr=False)
    sslmode: str | None = None
    sslrootcert: str | None = None

    def __post_init__(self) -> None:
        if not _SCHEMA_NAME.fullmatch(self.schema):
            raise ConfigError("a PostgreSQL schema is 1-63 lowercase letters, digits or underscores, no digit first")


def lock_key(purpose: str, name: str) -> int:
    """One advisory lock per purpose and schema or role. Such locks are per database, so the name is enough."""
    digest = hashlib.sha256(f"baton {purpose} {name}".encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


# A quoted literal or name, a placeholder, or a percent sign, which the driver would read as the start of its own.
_MARKS = re.compile(r"""'[^']*'|"[^"]*"|\?|%""")


@lru_cache(maxsize=512)
def _placed(statement: str) -> tuple[str, int]:
    """The statement with the driver's `%s` for each `?` outside quotes, and how many there are.

    It sees no values, and changes nothing but the placeholder and the escaping of a percent sign. Baton's SQL has
    no comments, dollar quotes or operators that could hold a `?`.
    """
    places = 0

    def mark(found: re.Match[str]) -> str:
        nonlocal places
        if found[0] == "?":
            places += 1
            return "%s"
        return found[0].replace("%", "%%")

    return _MARKS.sub(mark, statement), places


def _positional(statement: str, given: int) -> str:
    sql, places = _placed(statement)
    if places != given:
        raise TypeError(f"this statement has {places} positional parameters and was given {given}")
    return sql


def _value(value: Any) -> Any:
    """A value as SQLite's driver would bind it. A truth value is 0 or 1, since no column of Baton's is BOOLEAN, and
    an integer beyond 64 bits is an error. Text with a NUL, which only PostgreSQL cannot hold, is refused by name."""
    if isinstance(value, int):
        if not -(2**63) <= value < 2**63:
            raise OverflowError("Python int too large to convert to PostgreSQL BIGINT")
        return int(value)
    if isinstance(value, str) and "\0" in value:
        raise InvalidRequest("text may not contain a NUL character on this host")
    return value


def _named(params: Mapping[str, Any]) -> dict[str, Any]:
    return {name: _value(value) for name, value in params.items()}


class PostgresConnection(Connection):
    """A connection to one PostgreSQL schema, with the transaction and snapshot contract of `Connection`.

    The driver is in autocommit, and each block sends its own BEGIN. `set_trace_callback` is SQLite's alone and fails
    on this connection.

    It is one server session for life. What a caller checked and the locks it holds end with that session, so once it
    is lost every use raises, where SQLAlchemy alone would connect again after a rollback.
    """

    __slots__ = ("schema", "_store_key", "_access")

    def __init__(self, engine: Engine, schema: str) -> None:
        super().__init__(engine, dispose_engine_on_close=True)
        self.schema = schema
        self._store_key = lock_key("store", schema)
        self._access = "READ WRITE"

    def refuse_writes(self) -> None:
        """Only read from now on, as SQLite's `query_only` does. The server refuses a write, in any block or in none."""
        self.execute("SET default_transaction_read_only = on")
        self._access = "READ ONLY"

    def execute(self, statement: Any, params: Sequence[Any] | Mapping[str, Any] = ()) -> _Result:
        if not isinstance(statement, str):
            return super().execute(statement, params)
        if isinstance(params, Mapping):
            return super().execute(text(statement), _named(params))
        sql = _positional(statement, len(params))
        if not params:
            return super().execute(text(statement))
        return super().execute(sql, tuple(_value(value) for value in params))

    def executemany(self, statement: str, params: Iterable[tuple[Any, ...] | Mapping[str, Any]]) -> _Result:
        """Run one statement for each row, bound as `execute` binds it. An empty batch does no work.

        Every row is read, once, and checked before the first is sent."""
        named: list[dict[str, Any]] = []
        rows: list[tuple[Any, ...]] = []
        for row in params:
            if isinstance(row, Mapping):
                named.append(_named(row))
            else:
                rows.append(tuple(_value(value) for value in row))
        if named and rows:
            raise TypeError("the rows of one batch are all named or all positional")
        if named:
            return _Result(self._call(self._connection.execute, text(statement), named))
        for width in {len(row) for row in rows}:
            _positional(statement, width)
        return super().executemany(_placed(statement)[0], rows)

    @property
    def max_parameters(self) -> int:
        self._refuse_lost()
        return 65535  # The protocol counts them in 16 bits.

    def table_exists(self, name: str) -> bool:
        found = self.execute(
            "SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
            " WHERE n.nspname = :schema AND c.relname = :name AND c.relkind = 'r'",
            {"schema": self.schema, "name": name},
        )
        return found.fetchone() is not None

    def create_optional_tables(self, statements: Iterable[str]) -> None:
        """Refuse. A workspace is installed with every table, and one more would make a version 1 store unknown to
        its upgrade."""
        raise SchemaMismatch(
            f"PostgreSQL schema {self.schema} lacks this feature's tables, which only installing or upgrading the"
            " workspace adds"
        )

    @property
    def driver_error(self) -> type[Exception]:
        return self._engine.dialect.loaded_dbapi.Error

    @staticmethod
    def utf8_size(column: str) -> str:
        return f"octet_length(convert_to({column}, 'UTF8'))"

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

    def transaction(self, *, wait: bool = True) -> AbstractContextManager[Connection]:
        return _transaction(self, wait=wait)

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
def _transaction(conn: PostgresConnection, *, wait: bool) -> Generator[Connection]:
    """Run one write transaction, alone in its store from its first read to its commit.

    READ COMMITTED is named because each statement must take a new snapshot. Under a stricter level the wait for the
    lock would fix the snapshot, and a retry would miss the row that the winner had just committed.
    """
    if conn.in_transaction:
        raise RuntimeError("nested write transactions are not supported")
    with _block(conn, f"BEGIN ISOLATION LEVEL READ COMMITTED {conn._access}"):
        store = {"store": conn._store_key}
        if wait:
            conn.execute("SELECT pg_advisory_xact_lock(:store)", store).one()
        elif not conn.execute("SELECT pg_try_advisory_xact_lock(:store)", store).one()[0]:
            raise StoreBusy(f"another writer holds PostgreSQL schema {conn.schema}")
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
    tls = {"sslmode": target.sslmode, "sslrootcert": target.sslrootcert}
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
                **{name: value for name, value in tls.items() if value is not None},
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
