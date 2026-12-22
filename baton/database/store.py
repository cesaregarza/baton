"""SQLite database lifecycle: connections, transactions, and migrations.

The database is the host's source of truth. transaction() starts a
`BEGIN IMMEDIATE` write transaction, so concurrent writers (MCP tool calls, the local
CLI and the wake dispatcher) queue on SQLite's write lock instead of racing
between a read and the write that depends on it.

schema.py owns the base table and index declarations. migrations.py owns historical
schema upgrades. This module owns connection lifecycle and current schema initialization,
including optional search indexes.
"""

from __future__ import annotations

import fcntl
import os
import secrets
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from baton.database.files import open_private

from baton import datadir
from baton.config import ConfigError, PostgresStore

from . import migrations as _migrations
from .driver import Connection, OperationalError
from .driver import snapshot as snapshot
from .driver import transaction as transaction
from .schema import _BINDINGS_BY_ISSUE, _MESSAGES, _SCHEMA
from .schema import _MESSAGE_REQUESTS as _MESSAGE_REQUESTS

# Keep the historical store-level names used by existing callers and tests.
SCHEMA_VERSION = _migrations.SCHEMA_VERSION
MIGRATES_FROM = _migrations.MIGRATES_FROM
_REBUILT = _migrations._REBUILT
_ADDED_COLUMNS = _migrations._ADDED_COLUMNS
_BACKFILL = _migrations._BACKFILL
_ADDED_TABLES = _migrations._ADDED_TABLES
_discover_topics = _migrations._discover_topics
new_topic_id = _migrations.new_topic_id
_give_topic_ids = _migrations._give_topic_ids
_number_bindings = _migrations._number_bindings
_PROCEDURES = _migrations._PROCEDURES
_STEPS = _migrations._STEPS


class SchemaMismatch(ConfigError):
    code = "schema_mismatch"


# A host's own SQLite database, and the file beside it that says its rows are on PostgreSQL instead: see route.py.
HOST_DATABASE = "baton.db"
ROUTE_FILE = "postgres.json"


def _refuse_moved(path: Path) -> None:
    """Refuse `baton.db` where PostgreSQL has been the store. A new, empty one would hide what is there."""
    if path.name == HOST_DATABASE and os.path.lexists(path.parent / ROUTE_FILE):
        raise ConfigError(
            f"{path.parent / ROUTE_FILE} says that this workspace is on PostgreSQL, so {HOST_DATABASE} is not opened "
            "here. Restore [workspace.postgres], or follow docs/postgres-routing.md to return to SQLite"
        )


@contextmanager
def first_open(data_dir: Path) -> Generator[int]:
    """Hold the checked data directory while its one store is chosen, and yield its descriptor.

    Creating `baton.db` and writing `postgres.json` each happen in here, after looking for the other, so two first
    opens cannot both win. The lock is on the directory, so it adds no file and touches none of SQLite's own locks.
    Hold it for local file work only, never while waiting for a server.
    """
    with datadir.opened(data_dir) as directory:
        try:
            fcntl.flock(directory, fcntl.LOCK_EX)
        except OSError as error:
            raise ConfigError(f"{data_dir} cannot be locked to choose its store: {error.strerror}") from None
        try:
            yield directory
        finally:
            fcntl.flock(directory, fcntl.LOCK_UN)  # Not left to the close: a child being started may hold a copy.


def _open_file(path: Path) -> Connection:
    """Open the database file. Only creating a host's own needs the lock, since route.py refuses an existing one."""
    if path.name != HOST_DATABASE or os.path.lexists(path):
        _refuse_moved(path)
        return open_private(path)
    with first_open(path.parent):
        _refuse_moved(path)
        return open_private(path)


def connect(path: Path | PostgresStore) -> Connection:
    """Open the database in a checked data directory, creating the schema on first use.

    A host passes its `Config.store`. For one on PostgreSQL that is no path, and route.py opens it or raises.

    The file is created 0600 before SQLite opens it, and SQLite gives its WAL
    and shared-memory files the database's permissions. The connection uses
    autocommit between explicit transaction blocks. A current schema opens without a write
    transaction; only a new or older database runs initialization and migration.
    """
    if isinstance(path, PostgresStore):
        from .route import open_store  # which imports this module

        return open_store(path)
    conn = _open_file(path)
    try:
        version = _refuse_other_schema(conn)
        if conn.execute("PRAGMA journal_mode").one()[0] != "wal":
            conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA foreign_keys = ON")
        if version != SCHEMA_VERSION:
            _ensure_schema(conn)
        else:
            _ensure_optional_search_indexes(conn)
    except BaseException:
        conn.close()
        raise
    return conn


@contextmanager
def connection(path: Path | PostgresStore, *, read_only: bool = False) -> Generator[Connection]:
    """Own a connection's lifetime; domain operations still own their transactions."""
    conn = connect_read_only(path) if read_only else connect(path)
    try:
        yield conn
    finally:
        conn.close()


def _refuse_other_schema(conn: Connection) -> int | None:
    """Return the version, refusing unsupported schemas before even the journal mode changes."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_version'").fetchone():
        row = conn.execute("SELECT version FROM schema_version").fetchone()
        if row is not None and row["version"] != SCHEMA_VERSION and row["version"] not in MIGRATES_FROM:
            raise SchemaMismatch(
                f"the database's schema is version {row['version']}, and this baton needs "
                f"version {SCHEMA_VERSION}. baton migrates only from "
                f"{_listed(MIGRATES_FROM)}: move the old database aside to start fresh."
            )
        return row["version"] if row is not None else None
    return None


def _listed(versions: tuple[int, ...]) -> str:
    names = [str(version) for version in versions]
    joined = names[0] if len(names) == 1 else ", ".join(names[:-1]) + f" and {names[-1]}"
    return ("version " if len(names) == 1 else "versions ") + joined


def _ensure_schema(conn: Connection) -> None:
    """Create the schema, or upgrade an older database, in one transaction: a crash leaves the old one intact."""
    with transaction(conn):
        version = _create_or_upgrade_tables(conn)
        conn.execute(_MESSAGES)
        conn.execute(_BINDINGS_BY_ISSUE)
        # A random epoch no client can already hold, written once: at creation, or at the upgrade adding the log.
        conn.execute(
            "INSERT OR IGNORE INTO log_meta (key, value) VALUES ('log_epoch', ?), ('pruned_through', '0')",
            (secrets.token_hex(16),),
        )
        # When this database began to keep inspections of open posts: its creation, or the upgrade that added
        # the table. Written once, so a report can say that nothing before it was observed.
        conn.execute(
            "INSERT OR IGNORE INTO log_meta (key, value) VALUES ('inspections_since', ?)",
            (datetime.now(UTC).isoformat(),),
        )
        _ensure_search_index(conn)
        _ensure_artifact_index(conn)
        _ensure_wiki_index(conn)
        _update_schema_version(conn, version)


def _ensure_optional_search_indexes(conn: Connection) -> None:
    """Add optional indexes to a current database if SQLite now supports FTS5."""
    existing = {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE name IN ('messages_fts', 'artifacts_fts', 'wiki_fts')"
        )
    }
    if existing == {"messages_fts", "artifacts_fts", "wiki_fts"} or not fts5_available(conn):
        return
    with transaction(conn):
        _ensure_search_index(conn)
        _ensure_artifact_index(conn)
        _ensure_wiki_index(conn)


def _create_or_upgrade_tables(conn: Connection) -> int | None:
    conn.execute(_SCHEMA[0])
    row = conn.execute("SELECT version FROM schema_version").fetchone()
    version = row["version"] if row is not None else None
    if version is not None and version != SCHEMA_VERSION and version not in MIGRATES_FROM:
        raise SchemaMismatch(f"schema version {version}, expected {SCHEMA_VERSION}")  # a second line of defence
    rebuilding = version == 2
    _create_schema_tables(conn, rebuilding)
    _apply_schema_steps(conn, version)
    return version


def _update_schema_version(conn: Connection, version: int | None) -> None:
    if version is None:
        conn.execute("INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,))
    elif version != SCHEMA_VERSION:
        conn.execute("UPDATE schema_version SET version = ?", (SCHEMA_VERSION,))


def _create_schema_tables(conn: Connection, rebuilding: bool) -> None:
    # Version 3 changed the identity constraint on message_requests.
    if rebuilding:
        for table in _REBUILT:
            conn.execute(f"ALTER TABLE {table} RENAME TO {table}_v2")
    for statement in _SCHEMA[1:]:
        conn.execute(statement)
    if rebuilding:
        for table, columns in _REBUILT.items():
            conn.execute(f"INSERT INTO {table} ({columns}) SELECT {columns} FROM {table}_v2")
            conn.execute(f"DROP TABLE {table}_v2")


def _apply_schema_steps(conn: Connection, version: int | None) -> None:
    # Fresh schemas already include every step; otherwise run unapplied steps in order.
    for step in _STEPS:
        if version is None or version >= step:
            continue
        _apply_added_columns(conn, step)
        for statement in _BACKFILL.get(step, ()):
            conn.execute(statement)
        for procedure in _PROCEDURES.get(step, ()):
            procedure(conn)


def _apply_added_columns(conn: Connection, step: int) -> None:
    for table, columns in _ADDED_COLUMNS.get(step, {}).items():
        # Newly created or rebuilt tables may already have these columns; inspect before altering.
        present = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        for column in columns:
            if column.split()[0] not in present:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column}")


def fts5_available(conn: Connection) -> bool:
    """Whether this SQLite has FTS5. Without it, search falls back to a bounded LIKE scan (baton.search)."""
    try:
        conn.execute("CREATE VIRTUAL TABLE temp.fts5_probe USING fts5(x)")
    except OperationalError:
        return False
    conn.execute("DROP TABLE temp.fts5_probe")
    return True


def _ensure_search_index(conn: Connection) -> None:
    """FTS indexes the canonical text in place. The integer key survives VACUUM."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'messages_fts'").fetchone() or not fts5_available(conn):
        return
    conn.execute(
        "CREATE VIRTUAL TABLE messages_fts USING fts5(text, content='posts', content_rowid='post_key',"
        " tokenize = 'unicode61 remove_diacritics 2')"
    )
    conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
    conn.execute(
        "CREATE TRIGGER messages_fts_insert AFTER INSERT ON posts BEGIN"
        " INSERT INTO messages_fts (rowid, text) VALUES (new.post_key, new.text); END"
    )
    conn.execute(
        "CREATE TRIGGER messages_fts_delete AFTER DELETE ON posts BEGIN"
        " INSERT INTO messages_fts (messages_fts, rowid, text) VALUES ('delete', old.post_key, old.text); END"
    )


def _ensure_artifact_index(conn: Connection) -> None:
    """The keyword index over artifact bodies, kept by triggers as the messages' is. Nothing reads it yet."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'artifacts_fts'").fetchone() or not fts5_available(conn):
        return
    conn.execute(
        "CREATE VIRTUAL TABLE artifacts_fts USING fts5(body, version_id UNINDEXED,"
        " tokenize = 'unicode61 remove_diacritics 2')"
    )
    conn.execute("INSERT INTO artifacts_fts (rowid, body, version_id) SELECT rowid, body, id FROM artifact_versions")
    conn.execute(
        "CREATE TRIGGER artifacts_fts_insert AFTER INSERT ON artifact_versions BEGIN"
        " INSERT INTO artifacts_fts (rowid, body, version_id) VALUES (new.rowid, new.body, new.id); END"
    )
    conn.execute(
        "CREATE TRIGGER artifacts_fts_delete AFTER DELETE ON artifact_versions BEGIN"
        " DELETE FROM artifacts_fts WHERE rowid = old.rowid AND version_id = old.id; END"
    )


def _ensure_wiki_index(conn: Connection) -> None:
    """The keyword index over each wiki page's current text, one row per page, keyed by the page's id.

    Unlike the other two it is never appended to: the trigger replaces a page's row with the text of each revision
    written, in the write's own transaction, so an older revision's words are never found. Revisions are only ever
    appended, each the page's highest, so no other trigger is needed.
    """
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'wiki_fts'").fetchone() or not fts5_available(conn):
        return
    conn.execute("CREATE VIRTUAL TABLE wiki_fts USING fts5(body, tokenize = 'unicode61 remove_diacritics 2')")
    conn.execute(
        "INSERT INTO wiki_fts (rowid, body) SELECT r.page_id, r.body FROM wiki_revisions r"
        " WHERE r.revision = (SELECT MAX(o.revision) FROM wiki_revisions o WHERE o.page_id = r.page_id)"
    )
    conn.execute(
        "CREATE TRIGGER wiki_fts_current AFTER INSERT ON wiki_revisions BEGIN"
        " DELETE FROM wiki_fts WHERE rowid = new.page_id;"
        " INSERT INTO wiki_fts (rowid, body) VALUES (new.page_id, new.body); END"
    )


def connect_read_only(path: Path | PostgresStore) -> Connection:
    """Open the database for reading only, as the local `baton index` commands do.

    Read-only twice over: the file is opened `mode=ro`, and `PRAGMA query_only` refuses any write the
    connection is asked for. It never creates or upgrades the schema, so a database another version made is
    refused: start the host once to migrate it. On PostgreSQL the server refuses the writes.
    """
    if isinstance(path, PostgresStore):
        from .route import open_store  # which imports this module

        return open_store(path, read_only=True)
    _refuse_moved(path)
    directory = datadir.canonical(path.parent)
    path = directory / path.name
    with datadir.opened(directory):
        if not path.exists():
            raise ConfigError(f"no database at {path} yet; start the host once to create it")
    conn = open_private(path, read_only=True)
    try:
        conn.execute("PRAGMA query_only = ON")
        row = conn.execute("SELECT version FROM schema_version").fetchone()
        if row is None or row["version"] != SCHEMA_VERSION:
            raise SchemaMismatch(
                f"the database's schema is version {row['version'] if row else 'unknown'}, and this "
                f"baton reads version {SCHEMA_VERSION}: start the host once to migrate it first"
            )
    except BaseException:
        conn.close()
        raise
    return conn
