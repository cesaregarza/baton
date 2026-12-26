"""Copy one stopped workspace whole between SQLite and PostgreSQL. For an operator's own code only.

No configuration, CLI command, MCP tool or route reaches this module. docs/postgres-transfer.md is the runbook.

`export` makes a checkpoint: a private directory with a complete SQLite copy of the source, and a manifest that names
both sides, the rows and digest of every table and the last number each log gave out. `restore` puts exactly that copy
into a target that holds nothing, and `verify` reads both sides and the checkpoint again before an operator switches a
host. The same three calls go either way. Each one locks the side it reads, compares it with the checkpoint, and
raises on any difference.

Nothing here changes a source, replaces a file or a row that was there, selects a store for a host or starts any work.
Search indexes are not copied. A new SQLite file builds its own from the rows, and PostgreSQL has none.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from functools import cache
from itertools import batched
from pathlib import Path
from typing import Any

from sqlalchemy.exc import DBAPIError

from baton import datadir
from baton.config import ROLE_NAME, ConfigError

from .driver import Connection, Row, memory
from .files import open_private
from .postgres import PostgresConnection
from .postgres_schema import POSTGRES_SCHEMA_VERSION, SQLITE_SCHEMA_VERSION, TABLES
from .postgres_workspace import _LOG_META, WorkspaceOwner, _as_owner, _check_name, _owned_schema, _verified_for
from .schema import (
    _SCHEMA,
    FOR_YOU_IMPRESSIONS,
    FOR_YOU_TABLES,
    WORKER_PEER_TABLES,
    WORKER_RESULT_TABLES,
    WORKER_TABLES,
)
from .store import HOST_DATABASE, SchemaMismatch, _refuse_moved, connection, first_open
from .transfer_sqlite import check_known, check_made, check_search, rebuild_search

__all__ = [
    "Checkpoint",
    "Contents",
    "PostgresWorkspace",
    "SqliteWorkspace",
    "TransferError",
    "export",
    "restore",
    "verify",
]

FORMAT = 1  # of the manifest. Raise it when a digest or a key changes meaning.
MANIFEST = "checkpoint.json"
COPY = "workspace.db"
BATCH = 200  # rows held in memory at a time

_OPTIONAL = (*WORKER_TABLES, *WORKER_RESULT_TABLES, *WORKER_PEER_TABLES, *FOR_YOU_TABLES, *FOR_YOU_IMPRESSIONS)
# `posts` and `wiki_pages`, which a host's own SQLite file numbers from their rows alone. PostgreSQL can have given out
# a higher number that no row has, so a file made here declares them to remember it, as the other logs do.
_COUNTED = tuple(
    statement.replace("INTEGER PRIMARY KEY,", "INTEGER PRIMARY KEY AUTOINCREMENT,")
    for statement in _SCHEMA
    if "INTEGER PRIMARY KEY," in statement
)


class TransferError(ConfigError):
    """The transfer was refused. The text names tables, columns and files, and never a stored value."""

    code = "transfer_refused"


@dataclass(frozen=True, kw_only=True)
class SqliteWorkspace:
    """A workspace's own SQLite file. The file does not record a workspace's name, so the operator's word names it.

    Only a path that a host with a named workspace would use, `<root>/workspaces/<name>/baton.db`, or the runbook's
    `baton-return.db` beside it, says more: it is refused under any other name.
    """

    workspace: str
    path: Path

    def __post_init__(self) -> None:
        _check_name(self.workspace)
        path = datadir.canonical(self.path)
        object.__setattr__(self, "path", path)
        home = path.parent
        conventional = home.parent.name == "workspaces" and ROLE_NAME.fullmatch(home.name)
        if conventional and path.name in (HOST_DATABASE, "baton-return.db") and home.name != self.workspace:
            raise ConfigError(f"{path} is in the data directory of workspace {home.name}, not {self.workspace}")


@dataclass(frozen=True, kw_only=True)
class PostgresWorkspace:
    """An installed workspace and its owner's login, which stays with the operator. No host needs this."""

    owner: WorkspaceOwner
    installation_id: str

    @property
    def workspace(self) -> str:
        return self.owner.workspace


type Side = SqliteWorkspace | PostgresWorkspace


@dataclass(frozen=True, kw_only=True)
class Contents:
    """What one workspace holds. Two with equal contents hold the same rows and would number the next ones alike."""

    rows: dict[str, int]
    digests: dict[str, str]
    # The last number given out in each table that the database numbers. A deleted or a rolled-back row leaves it above
    # the last row.
    numbers: dict[str, int]


@dataclass(frozen=True, kw_only=True)
class Checkpoint:
    """A complete checkpoint. `seal` is the digest of its manifest, and approves exactly this copy for its target."""

    workspace: str
    seal: str
    contents: Contents


def export(checkpoint: Path, *, source: Side, target: Side) -> Checkpoint:
    """Copy the source into the directory `checkpoint`, for that target alone. The target is not contacted.

    Each finished table is stored, so repeating the call after an interruption continues from there, and repeating it
    after a success only checks. A source that has changed meanwhile is refused and needs a new directory.
    """
    directory = _place(checkpoint, source, target)
    with _locked(directory, create=True) as dir_fd, _held(source) as held:
        contents = _contents(held)
        manifest = _manifest(source, target, contents)
        found = datadir.read_file(dir_fd, MANIFEST, directory=directory)
        if found is None:
            # An interrupted write of the manifest leaves only its own temporary file.
            if any(not name.startswith(f".{MANIFEST}.") for name in os.listdir(dir_fd)):
                raise TransferError(f"{directory} holds other files: give a checkpoint a directory of its own")
            datadir.replace_file(dir_fd, MANIFEST, manifest)
        elif found[1] != manifest:
            raise TransferError(
                f"{directory} was begun from other rows, for another source or target, or by another version of Baton:"
                " export again into a new directory"
            )
        seal = _seal(manifest)
        _build(directory / COPY, seal, held, contents, lambda: _unchanged(held, contents))
    return Checkpoint(workspace=source.workspace, seal=seal, contents=contents)


def restore(checkpoint: Path, *, source: Side, target: Side, seal: str) -> Checkpoint:
    """Put the approved checkpoint into its target, which must hold nothing yet, while the source is still the same.

    PostgreSQL takes every table in one transaction, and a new SQLite file gets its name only once it is whole. After
    an interruption or an uncertain COMMIT, repeat the call: a target that already holds exactly the checkpoint is
    left alone, and one that holds anything else is refused.
    """
    with (
        _approved(checkpoint, source, target, seal) as (copied, saved),
        _held(source) as held,
        _reading(copied) as copy,
    ):

        def still() -> None:
            _unchanged(held, saved.contents)

        still()
        _same(_contents(copy), saved.contents, "the checkpoint is damaged")
        if isinstance(target, SqliteWorkspace):
            _build(target.path, seal, copy, saved.contents, still)
        else:
            _load(target, copy, saved.contents, still)
    return saved


def verify(checkpoint: Path, *, source: Side, target: Side, seal: str) -> Checkpoint:
    """Read the source, the checkpoint and the target whole, and raise unless all three are equal. It writes nothing.

    This is the last check before a switch. Once a host has written to the target it rightly fails. Nobody else can
    write to either side until it returns.
    """
    with _approved(checkpoint, source, target, seal) as (copied, saved):
        if isinstance(target, SqliteWorkspace):
            _refuse_side_files(target.path)
            _refuse_second_name(target.path)
        with _held(source) as held, _reading(copied) as copy, _held(target) as conn:
            _unchanged(held, saved.contents)
            _same(_contents(copy), saved.contents, "the checkpoint is damaged")
            _same(_contents(conn), saved.contents, "the target differs from the checkpoint")
            if isinstance(target, SqliteWorkspace):
                _check_finished(conn, target.path)
    return saved


# The checkpoint's directory.


def _place(checkpoint: Path, source: Side, target: Side) -> Path:
    if isinstance(source, PostgresWorkspace) == isinstance(target, PostgresWorkspace):
        raise ConfigError("a transfer goes from SQLite to PostgreSQL or from PostgreSQL to SQLite")
    if source.workspace != target.workspace:
        raise ConfigError("a transfer's source and target must be the same workspace")
    directory = datadir.canonical(checkpoint)
    for side in (source, target):
        if isinstance(side, SqliteWorkspace) and directory.is_relative_to(side.path.parent):
            raise ConfigError("keep a checkpoint outside the data directory, which may hold no directories")
    return directory


@contextmanager
def _locked(directory: Path, *, create: bool) -> Generator[int]:
    """The checked private directory, for one transfer at a time."""
    with datadir.opened(directory, create=create) as dir_fd:
        try:
            fcntl.flock(dir_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise TransferError(f"another transfer is using {directory}") from None
        yield dir_fd


def _identity(side: Side) -> dict[str, str]:
    if isinstance(side, SqliteWorkspace):
        return {"kind": "sqlite", "path": str(side.path)}
    target = side.owner.target
    return {
        "kind": "postgres",
        "database": target.database,
        "schema": target.schema,
        "installation_id": side.installation_id,
    }


def _manifest(source: Side, target: Side, contents: Contents) -> bytes:
    """The same bytes for the same sides, rows and versions, so a repeat compares them and need not parse any."""
    record = {
        "format": FORMAT,
        "sqlite_schema": SQLITE_SCHEMA_VERSION,
        "postgres_schema": POSTGRES_SCHEMA_VERSION,
        "workspace": source.workspace,
        "source": _identity(source),
        "target": _identity(target),
        "contents": asdict(contents),
    }
    return json.dumps(record, indent=1, sort_keys=True).encode()


def _seal(manifest: bytes) -> str:
    return hashlib.sha256(manifest).hexdigest()


@contextmanager
def _approved(checkpoint: Path, source: Side, target: Side, seal: str) -> Generator[tuple[Path, Checkpoint]]:
    """The path of the complete copy that `seal` approves, and what its manifest says it holds."""
    directory = _place(checkpoint, source, target)
    with _locked(directory, create=False) as dir_fd:
        found = datadir.read_file(dir_fd, MANIFEST, directory=directory)
        if found is None or not os.path.lexists(directory / COPY):
            raise TransferError(f"{directory} holds no complete checkpoint: repeat its export")
        if _seal(found[1]) != seal:
            raise TransferError(f"{directory} is not the checkpoint that this seal approves")
        contents = Contents(**json.loads(found[1])["contents"])
        if _manifest(source, target, contents) != found[1]:
            raise TransferError(f"{directory} was made for another source or target, or by another version of Baton")
        yield directory / COPY, Checkpoint(workspace=source.workspace, seal=seal, contents=contents)


# The two sides, checked and held.


@contextmanager
def _held(side: Side) -> Generator[Connection]:
    """The side's checked store, which nobody else can write until the block ends.

    On PostgreSQL it takes the owner's lock, which waits for every open host to close, and then locks the tables, so a
    client that knows nothing of Baton's locks waits too. On SQLite it takes the write lock and writes nothing. A
    stopped host is the operator's to ensure: one that is idle holds no lock on SQLite.
    """
    if isinstance(side, PostgresWorkspace):
        with _as_owner(side.owner) as conn:
            _check_postgres(conn, side)
            conn.execute(f"LOCK TABLE {', '.join(TABLES)} IN SHARE ROW EXCLUSIVE MODE")
            conn.execute("SET LOCAL extra_float_digits = 3")  # A role's own setting could round what is read.
            _check_inspections(conn, side)
            yield conn
            _check_postgres(conn, side)  # Again before the commit, now with the rows that a copy may have put there.
        return
    with _fenced(side.path) as conn:
        _check_sqlite(conn, side.path)
        _check_inspections(conn, side)
        yield conn


@contextmanager
def _fenced(path: Path) -> Generator[Connection]:
    """An existing SQLite file that nobody can write until the block ends, this connection included.

    It is not opened as a read-only file. SQLite could then not keep writers out, and beside a file in WAL mode it
    would leave the `-wal` and `-shm` that it makes there. This way they go again with the last connection.
    """
    _refuse_moved(path)
    if not os.path.lexists(path):  # An open to write would create it.
        raise ConfigError(f"there is no database at {path}")
    with open_private(path) as conn:
        try:
            conn.execute("SELECT COUNT(*) FROM sqlite_master").one()
        except conn.driver_error as exc:
            raise TransferError(f"{path} cannot be read as a SQLite database ({type(exc).__name__})") from None
        with conn.transaction(wait=False):
            conn.execute("PRAGMA query_only = ON")
            yield conn


@contextmanager
def _reading(path: Path) -> Generator[Connection]:
    """A checkpoint's finished copy, held as a source is. Its rows are compared by the caller, and its search indexes
    by nobody, since no copy reads them."""
    _refuse_side_files(path)
    _refuse_second_name(path)
    with _fenced(path) as conn:
        _check_sqlite(conn, path)
        check_made(conn, path, _COUNTED, _OPTIONAL)
        yield conn


def _refuse_side_files(path: Path) -> None:
    """A finished file has none, and SQLite would apply another database's to it, or to a new file of this name."""
    for suffix in ("-wal", "-shm", "-journal"):
        if os.path.lexists(f"{path}{suffix}"):
            raise TransferError(
                f"{path}{suffix} was left by another database, or by a host that has this one open: stop the host, or"
                " move the file away first"
            )


def _refuse_second_name(path: Path) -> None:
    """A change under another name of the same file would be one to this file, whatever is checked here."""
    if os.path.lexists(path) and os.lstat(path).st_nlink != 1:
        raise TransferError(f"{path} has a second name: repeat the call that made it, or find and remove the other")


def _check_postgres(conn: PostgresConnection, side: PostgresWorkspace) -> None:
    _owned_schema(conn)
    if _verified_for(conn, side.owner).installation_id != side.installation_id:
        raise SchemaMismatch(f"PostgreSQL schema {conn.schema} is another installation of this workspace")


def _check_inspections(conn: Connection, side: Side) -> None:
    """The one place where rows name their workspace. Each must have exactly this name.

    A host without a named workspace keeps the empty name. A host on PostgreSQL always has a name and reads only its
    own inspections, so it would never see those.
    """
    names = {row[0] for row in conn.execute("SELECT DISTINCT workspace FROM post_inspections")}
    if names - {side.workspace}:
        raise TransferError(f"inspections kept here have no name or belong to another workspace than {side.workspace}")


def _check_sqlite(conn: Connection, path: Path) -> None:
    """Refuse a file that lacks a table, has one that a copy would leave behind or fails SQLite's own check."""
    check_known(conn, path)
    for table in _tables():
        info = conn.execute(f"PRAGMA table_info({table.name})").fetchall()
        if not info and table.optional:
            continue
        if {(row["name"], row["type"]) for row in info} != set(table.columns) or _key(info) != table.key:
            raise SchemaMismatch(f"{path}: table {table.name} is not the one that schema {SQLITE_SCHEMA_VERSION} has")
        if conn.execute(f"PRAGMA integrity_check({table.name})").fetchall()[0][0] != "ok":
            raise TransferError(f"{path}: table {table.name} fails SQLite's integrity check")


def _check_finished(conn: Connection, path: Path) -> None:
    """Refuse a file that a transfer made unless all of it is as Baton makes it, and its search finds its rows."""
    check_made(conn, path, _COUNTED, _OPTIONAL)
    check_search(conn, path)


# What a workspace holds.


@dataclass(frozen=True)
class _Table:
    """One authoritative table, as SQLite's own declarations give it."""

    name: str
    columns: tuple[tuple[str, str], ...]  # name and declared type
    key: tuple[str, ...]
    number: str | None  # the key that the database itself numbers
    optional: bool


def _key(info: list[Row]) -> tuple[str, ...]:
    return tuple(row["name"] for row in sorted(info, key=lambda row: row["pk"]) if row["pk"])


@cache
def _tables() -> tuple[_Table, ...]:
    """Every table to copy, in the order of their foreign keys."""
    with memory() as db:
        for statement in _SCHEMA:
            db.execute(statement)
        required = {row["name"] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        for statement in _OPTIONAL:
            db.execute(statement)
        tables = []
        for name in TABLES:
            info = db.execute(f"PRAGMA table_info({name})").fetchall()
            key, columns = _key(info), {row["name"]: row["type"] for row in info}
            tables.append(
                _Table(
                    name=name,
                    columns=tuple(columns.items()),
                    key=key,
                    number=key[0] if [columns[one] for one in key] == ["INTEGER"] else None,
                    optional=name not in required,
                )
            )
    return tuple(tables)


def _contents(conn: Connection) -> Contents:
    rows, digests, numbers = {}, {}, {}
    for table in _tables():
        rows[table.name], digests[table.name] = _measure(conn, table)
        if table.number:
            numbers[table.name] = _last_number(conn, table)
    return Contents(rows=rows, digests=digests, numbers=numbers)


def _measure(conn: Connection, table: _Table) -> tuple[int, str]:
    """How many rows the table holds, and one digest of them all. It does not depend on their order, and counts equal
    rows of a table without a key as often as they are there."""
    seen = sorted(hashlib.sha256(_canonical(row)).digest() for batch in _read(conn, table) for row in batch)
    whole = hashlib.sha256(json.dumps([table.name, table.columns]).encode())
    for one in seen:
        whole.update(one)
    return len(seen), whole.hexdigest()


def _canonical(row: tuple[Any, ...]) -> bytes:
    """The row as JSON. Each column has one type, which the table's digest names, so no two values read the same."""

    def plain(value: Any) -> Any:
        if isinstance(value, float):
            return (value + 0.0).hex()  # Exact, and without the sign of a zero, which SQLite does not keep.
        return value.hex() if isinstance(value, bytes) else value

    return json.dumps([plain(value) for value in row]).encode()


def _last_number(conn: Connection, table: _Table) -> int:
    """The last number that the table's key has given out, or 0."""
    if table.number is None or not conn.table_exists(table.name):
        return 0
    [held] = conn.execute(f'SELECT COALESCE(MAX("{table.number}"), 0) FROM {table.name}').one()
    if isinstance(conn, PostgresConnection):
        names = {"table": table.name, "column": table.number}
        [sequence] = conn.execute("SELECT pg_get_serial_sequence(:table, :column)", names).one()
        position, used = conn.execute(f"SELECT last_value, is_called FROM {sequence}").one()
        last = position if used else position - 1
        if last < held:
            raise TransferError(f"{table.name} would give a new row a number that is already taken")
        return last
    [declared] = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table.name,)).one()
    if "AUTOINCREMENT" not in declared.upper():
        return held  # This file numbers the next row from the rows alone, whatever `sqlite_sequence` says.
    [last] = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM sqlite_sequence WHERE name = ?", (table.name,)).one()
    return max(last, held)


def _same(found: Contents, expected: Contents, problem: str) -> None:
    """Raise with the names of the tables that differ, in their rows or in the last number they gave out."""
    if found != expected:
        differing = [
            name
            for name, digest in expected.digests.items()
            if found.digests[name] != digest or found.numbers.get(name) != expected.numbers.get(name)
        ]
        raise TransferError(f"{problem}: {', '.join(differing)}")


def _unchanged(held: Connection, contents: Contents) -> None:
    _same(_contents(held), contents, "the source has changed since the checkpoint, so export it again")


# Rows.


_TYPES = {"TEXT": str, "INTEGER": int, "REAL": float, "BLOB": bytes}


def _typed(table: _Table, row: Row) -> tuple[Any, ...]:
    """The row's values, once both databases can hold each. SQLite alone would take any type in any column."""
    for (name, kind), value in zip(table.columns, row, strict=True):
        if value is None:
            sound = name not in table.key
        else:
            sound = type(value) is _TYPES[kind] and value == value and not (kind == "TEXT" and "\0" in value)
        if not sound:
            raise TransferError(f"{table.name}.{name} holds a value that is not {kind} in both databases")
    return tuple(row)


def _read(conn: Connection, table: _Table) -> Iterator[list[tuple[Any, ...]]]:
    """The table's rows in batches, by key. One without a key keeps the order it was written in, as well as its
    database does."""
    if not conn.table_exists(table.name):
        return  # An optional table that this SQLite file never needed is the same as an empty one.
    postgres = isinstance(conn, PostgresConnection)
    order = ", ".join(f'"{name}"' for name in table.key) or ("ctid" if postgres else "rowid")
    query = f"SELECT {_names(table)} FROM {table.name} ORDER BY {order}"
    try:
        for batch in _fetched(conn, table, query) if postgres else batched(conn.execute(query), BATCH):
            yield [_typed(table, row) for row in batch]
    except (DBAPIError, conn.driver_error) as exc:
        # The driver's own text can quote the value it could not read.
        raise TransferError(f"{table.name} could not be read whole ({type(exc).__name__})") from None


def _fetched(conn: Connection, table: _Table, query: str) -> Iterator[list[Row]]:
    """A server-side cursor in the open transaction: psycopg would otherwise hold the whole table in memory."""
    cursor = f"transfer_{table.name}"
    conn.execute(f"DECLARE {cursor} NO SCROLL CURSOR FOR {query}")
    while batch := conn.execute(f"FETCH {BATCH} FROM {cursor}").fetchall():
        yield batch
    conn.execute(f"CLOSE {cursor}")


def _write(conn: Connection, table: _Table, batches: Iterable[list[tuple[Any, ...]]]) -> None:
    given = " OVERRIDING SYSTEM VALUE" if table.number and isinstance(conn, PostgresConnection) else ""
    places = ", ".join("?" for _ in table.columns)
    try:
        for batch in batches:
            conn.executemany(f"INSERT INTO {table.name} ({_names(table)}){given} VALUES ({places})", batch)
    except conn.driver_error as exc:
        # PostgreSQL's own text quotes the key of the row it refused.
        raise TransferError(f"{table.name}: the target refused the copy ({type(exc).__name__})") from None


def _names(table: _Table) -> str:
    return ", ".join(f'"{name}"' for name, _ in table.columns)


# Filling a target.


def _as_seeded(conn: Connection) -> bool:
    """Whether `log_meta` holds the rows that installing the workspace wrote, and nothing written since.

    One transaction wrote them and the workspace's record, and PostgreSQL keeps in `xmin` which one wrote a row. So a
    new epoch or time shows too, though it has the right form. `_check_postgres` has checked the forms.
    """
    query = "SELECT key, value, xmin = (SELECT xmin FROM baton_workspace) AS original FROM log_meta"
    found = conn.execute(query).fetchall()
    values = {row["key"]: row["value"] for row in found}
    return (
        values.keys() == _LOG_META.keys() and values["pruned_through"] == "0" and all(row["original"] for row in found)
    )


def _load(target: PostgresWorkspace, copy: Connection, contents: Contents, still: Callable[[], None]) -> None:
    """Fill the installed, unused workspace in one transaction, or find that it already holds this copy."""
    with _held(target) as conn:
        found = _contents(conn)
        if found == contents:
            return
        installed = {**dict.fromkeys(found.rows, 0), "log_meta": 3}  # the rows of `postgres_workspace._seed`
        if found.rows != installed or any(found.numbers.values()) or not _as_seeded(conn):
            raise TransferError(
                "the target is not a workspace just installed, and nothing in it was changed: install a new one"
            )
        conn.execute("DELETE FROM log_meta")
        for table in _tables():
            _write(conn, table, _read(copy, table))
            if last := _last_number(copy, table):
                # Unlike setval, this is rolled back with the rest.
                conn.execute(f'ALTER TABLE {table.name} ALTER COLUMN "{table.number}" RESTART WITH {last + 1}')
        _same(_contents(conn), contents, "PostgreSQL did not keep what it was given")
        still()


def _build(path: Path, seal: str, source: Connection, contents: Contents, still: Callable[[], None]) -> None:
    """Make `path` a SQLite file with exactly these contents, or find that it already is one.

    It grows under a name of its own beside `path`, one transaction for each table, so an interrupted build continues
    with the first table that is missing. Anybody could guess that name, so a file found there is checked first.
    """
    _refuse_moved(path)  # Before anything is made. `_publish` asks again, since an operator can bind it meanwhile.
    partial = path.with_name(f".{path.name}.{seal[:16]}.partial")
    _refuse_side_files(path)
    if os.path.lexists(path):
        with _fenced(path) as made:
            _check_sqlite(made, path)
            if _contents(made) != contents:
                raise TransferError(f"{path} already holds something else, and nothing is ever overwritten")
            _check_finished(made, path)
        _finish_publishing(partial, path)
        return
    if os.path.lexists(partial):
        _check_partial(partial, contents)
    else:
        _refuse_side_files(partial)
    with open_private(partial) as conn, conn.transaction():
        for statement in _COUNTED:  # First, since creating the schema keeps a table that is already there.
            conn.execute(statement)
    with connection(partial) as conn:
        with conn.transaction():
            conn.create_optional_tables(_OPTIONAL)
        for table in _tables():
            _complete(conn, table, source, contents)
        with conn.transaction():
            for name, last in contents.numbers.items():
                conn.execute("DELETE FROM sqlite_sequence WHERE name = ?", (name,))
                conn.execute("INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)", (name, last))
        _same(_contents(conn), contents, "SQLite did not keep what it was given")
        with conn.transaction():
            rebuild_search(conn)  # An interrupted build may have left one that is stale.
        with conn.transaction():
            _check_sqlite(conn, partial)
            _check_finished(conn, partial)
        if conn.execute("PRAGMA journal_mode = DELETE").one()[0] != "delete":  # The copy must be one file.
            raise TransferError(f"{partial} is in use")
    still()
    _publish(partial, path)


def _check_partial(partial: Path, contents: Contents) -> None:
    """Refuse an unfinished file, and leave it as it is, unless a build of this very checkpoint could have left it.

    Each step of a build is one transaction. So its file has only objects that a finished one has, and each table is
    empty or holds exactly the checkpoint's rows. Only `log_meta` may still have those that a new file starts with.
    """
    _refuse_second_name(partial)
    with _fenced(partial) as conn:
        check_made(conn, partial, _COUNTED, _OPTIONAL, unfinished=True)
        for table in _tables():
            found = _measure(conn, table)
            if not found[0] or found == (contents.rows[table.name], contents.digests[table.name]):
                continue
            if table.name != "log_meta" or not _as_created(conn):
                raise _damaged(table)


def _damaged(table: _Table) -> TransferError:
    # A new export of the same rows has the same seal, so it would lead back to this very file.
    return TransferError(
        f"the unfinished copy is damaged at {table.name}: move its .partial file away and repeat the call"
    )


def _as_created(conn: Connection) -> bool:
    """Whether `log_meta` holds only rows of the form that a new SQLite file starts with."""
    values = {row["key"]: row["value"] for row in conn.execute("SELECT key, value FROM log_meta").fetchall()}
    return (
        values.keys() == _LOG_META.keys()
        and values["pruned_through"] == "0"
        and all(valid(values[key]) for key, valid in _LOG_META.items())
    )


def _complete(conn: Connection, table: _Table, source: Connection, contents: Contents) -> None:
    held, digest = _measure(conn, table)
    if (held, digest) == (contents.rows[table.name], contents.digests[table.name]):
        return
    with conn.transaction():
        if table.name == "log_meta":
            conn.execute("DELETE FROM log_meta")  # the rows that every new SQLite file starts with
        elif held:
            raise _damaged(table)
        _write(conn, table, _read(source, table))


def _publish(partial: Path, path: Path) -> None:
    """Give the closed file its name. A link, unlike a rename, fails if something took the name meanwhile.

    A host's own `baton.db` gets it under the lock that a host's first open and `bind_workspace` take, after looking
    for `postgres.json` again. So a data directory never has both stores. The slow write to disk comes before the lock.
    """
    with datadir.opened(path.parent, create=False) as dir_fd:
        fd = datadir.open_file(dir_fd, partial.name, os.O_RDONLY, directory=path.parent)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    chosen = first_open(path.parent) if path.name == HOST_DATABASE else datadir.opened(path.parent, create=False)
    with chosen as dir_fd:
        _refuse_moved(path)
        try:
            os.link(partial.name, path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd, follow_symlinks=False)
        except FileExistsError:
            raise TransferError(f"{path} was made by something else meanwhile, and is not overwritten") from None
        os.unlink(partial.name, dir_fd=dir_fd)
        os.fsync(dir_fd)


def _finish_publishing(partial: Path, path: Path) -> None:
    """Remove the second name that an interruption inside `_publish` leaves. Any other file of that name stays."""
    with datadir.opened(path.parent, create=False) as dir_fd:
        try:
            left = datadir.stat_file(dir_fd, partial.name, directory=path.parent)
        except FileNotFoundError:
            left = None
        if left is not None and datadir.same_file(path, left):
            os.unlink(partial.name, dir_fd=dir_fd)
            os.fsync(dir_fd)
    _refuse_second_name(path)
