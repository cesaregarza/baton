"""The shape of a SQLite file in a transfer, and its search indexes. For transfer.py alone.

A source was made or upgraded by some host, so there only what a copy reads must be right. Its search indexes are
derived, may be stale, and are never read. A file that a transfer makes comes from this Baton alone, so every object
in it must be exactly as this Baton declares it, and its search indexes must match its rows.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from .driver import Connection, memory
from .postgres_schema import SQLITE_SCHEMA_VERSION, TABLES
from .schema import _MESSAGES
from .store import (
    SchemaMismatch,
    _ensure_artifact_index,
    _ensure_schema,
    _ensure_search_index,
    _ensure_wiki_index,
)

# Each search index with its triggers.
_TRIGGERS = {
    "messages_fts": ("messages_fts_insert", "messages_fts_delete"),
    "artifacts_fts": ("artifacts_fts_insert", "artifacts_fts_delete"),
    "wiki_fts": ("wiki_fts_current",),
}
# The tables that FTS5 keeps for them. `messages_fts` reads its text from `posts` and has no content of its own.
_SHADOWS = {f"{index}_{part}" for index in _TRIGGERS for part in ("config", "content", "data", "docsize", "idx")}
_SHADOWS.remove("messages_fts_content")
_KNOWN = {
    ("view", "messages"),
    *(("table", name) for name in (*TABLES, "schema_version", *_TRIGGERS, *_SHADOWS)),
    *(("trigger", name) for triggers in _TRIGGERS.values() for name in triggers),
}
# SQLite stores a declaration from the object's name on, without IF NOT EXISTS.
_VIEW = f"messages: {' '.join(_MESSAGES.replace('IF NOT EXISTS ', '').split())}"
# Whether an index that keeps its own text has exactly the text that a search may find.
_CURRENT = {
    "artifacts_fts": "SELECT (SELECT COUNT(*) FROM artifacts_fts) = (SELECT COUNT(*) FROM artifact_versions)"
    " AND NOT EXISTS (SELECT 1 FROM artifact_versions v LEFT JOIN artifacts_fts f ON f.rowid = v.rowid"
    " WHERE f.version_id IS NOT v.id OR f.body IS NOT v.body)",
    "wiki_fts": "SELECT (SELECT COUNT(*) FROM wiki_fts) = (SELECT COUNT(DISTINCT page_id) FROM wiki_revisions)"
    " AND NOT EXISTS (SELECT 1 FROM wiki_revisions r LEFT JOIN wiki_fts f ON f.rowid = r.page_id"
    " WHERE r.revision = (SELECT MAX(o.revision) FROM wiki_revisions o WHERE o.page_id = r.page_id)"
    " AND f.body IS NOT r.body)",
}


def _objects(conn: Connection) -> dict[tuple[str, str], str]:
    """Each object's table and declaration, by its type and name. FTS5 declares its own tables, so those have none."""
    return {
        (kind, name): "" if name in _SHADOWS else f"{table}: {' '.join((sql or '').split())}"
        for kind, name, table, sql in conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master").fetchall()
    }


def _check_version(conn: Connection, path: Path) -> None:
    held = conn.table_exists("schema_version")
    versions = [row[0] for row in conn.execute("SELECT version FROM schema_version").fetchall()] if held else []
    if versions != [SQLITE_SCHEMA_VERSION]:
        raise SchemaMismatch(
            f"{path}: the schema is version {', '.join(map(str, versions)) or 'unknown'}, and a transfer needs"
            f" version {SQLITE_SCHEMA_VERSION}: start the host once to upgrade its database first"
        )


def check_known(conn: Connection, path: Path) -> None:
    """Refuse another version, an object that is not Baton's, or a `messages` view that would read other rows."""
    _check_version(conn, path)
    found = _objects(conn)
    for kind, name in sorted(found):
        if kind != "index" and (kind, name) not in _KNOWN and not name.startswith("sqlite_"):
            raise SchemaMismatch(f"{path} holds {name}, which is not Baton's and would not be copied")
    if found.get(("view", "messages")) != _VIEW:
        raise SchemaMismatch(f"{path}: view messages is not the one that schema {SQLITE_SCHEMA_VERSION} has")


def check_made(
    conn: Connection, path: Path, counted: Iterable[str], optional: Iterable[str], *, unfinished: bool = False
) -> None:
    """Refuse a file unless its objects are exactly those of a new one, or only some of those if it is `unfinished`.

    `counted` and `optional` are what the transfer declares before and after the schema that every new file gets.
    """
    with memory() as new:
        for statement in counted:
            new.execute(statement)
        _ensure_schema(new)
        new.create_optional_tables(optional)
        expected = _objects(new)
    found = _objects(conn)
    compared = found.keys() if unfinished else found.keys() | expected.keys()
    if differing := sorted(key[1] for key in compared if found.get(key) != expected.get(key)):
        raise SchemaMismatch(f"{path}: {differing[0]} is not as this version of Baton makes it for a transfer")
    if not unfinished or conn.table_exists("schema_version"):
        _check_version(conn, path)


def rebuild_search(conn: Connection) -> None:
    """Make every search index again from the rows, in the caller's transaction."""
    for index, triggers in _TRIGGERS.items():
        for trigger in triggers:
            conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
        conn.execute(f"DROP TABLE IF EXISTS {index}")
    _ensure_search_index(conn)
    _ensure_artifact_index(conn)
    _ensure_wiki_index(conn)


def check_search(conn: Connection, path: Path) -> None:
    """Refuse a search index that does not match its rows. The caller holds the write lock.

    FTS5 takes its own check as an INSERT, which reads the index and changes nothing. SQLite still refuses it on a
    connection that may only read, so that is lifted for the check alone.
    """
    [guarded] = conn.execute("PRAGMA query_only").one()
    conn.execute("PRAGMA query_only = OFF")
    try:
        for index in _TRIGGERS:
            if conn.table_exists(index) and not _matches(conn, index):
                raise SchemaMismatch(f"{path}: the search index {index} does not match its rows")
    finally:
        conn.execute(f"PRAGMA query_only = {guarded}")


def _matches(conn: Connection, index: str) -> bool:
    try:
        # With rank 1 it also compares an index without content of its own with the table that it reads.
        conn.execute(f"INSERT INTO {index} ({index}, rank) VALUES ('integrity-check', 1)")
        return index not in _CURRENT or bool(conn.execute(_CURRENT[index]).one()[0])
    except conn.driver_error:
        return False
