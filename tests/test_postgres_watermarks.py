"""What a transfer must not lose or let pass: numbers that no row shows, foreign inspections and a used target's log.

test_postgres_transfer.py owns the rest of a move.
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import test_postgres_workspace
from test_postgres_workspace import Service

from baton.config import ConfigError
from baton.config.models import Workspace
from baton.database import Connection, connect, connect_read_only, transfer
from baton.database.postgres import PostgresTarget, connect_postgres, create_message_store
from baton.database.postgres_workspace import WorkspaceOwner, install_workspace, open_workspace, upgrade_workspace
from baton.database.store import HOST_DATABASE
from baton.database.transfer import PostgresWorkspace, Side, SqliteWorkspace, TransferError

service = test_postgres_workspace.service

NEW = object()  # stands for text that no other row has
# A row for each table whose key the database numbers.
ROWS: dict[str, dict[str, Any]] = {
    "posts": {"id": NEW, "text": "fictional", "at": "t"},
    "post_inspections": {
        "id": NEW,
        "workspace": "one",
        "post_id": NEW,
        "opening": "o",
        "kind": "role",
        "inspector": "worker",
        "through_seq": 1,
        "at": "t",
    },
    "topic_grant_events": {"grant_id": "g", "event": "e", "actor": "a", "at": "t"},
    "wiki_pages": {"path": NEW, "created_at": "t"},
    "change_log": {"conversation_id": "c", "revision": 1, "kind": "message", "at": "t"},
    "events": {"seq": 1, "at": "t", "actor": "a", "kind": "k", "summary": "s", "data": "{}"},
    "secretary_summaries": {
        "secretary_id": "s",
        "principal": "p",
        "decision_id": NEW,
        "result": "{}",
        "created_at": "t",
    },
    "for_you_impressions": {
        "alias_id": "a",
        "batch": "b",
        "conversation_id": "c",
        "message_id": "m",
        "seq": 1,
        "position": 1,
        "policy": "p",
        "reason": "r",
        "age_in_posts": 0,
        "first_visit": 0,
        "preview_bytes": 0,
        "shown_at": 1.5,
    },
}
KEYS = {table.name: table.number for table in transfer._tables() if table.number}


def add(conn: Connection, table: str, **changed: Any) -> int:
    """Store a row and return the number that the database gave it."""
    row = {name: uuid.uuid4().hex if value is NEW else value for name, value in {**ROWS[table], **changed}.items()}
    names, places = ", ".join(row), ", ".join("?" for _ in row)
    insert = f"INSERT INTO {table} ({names}) VALUES ({places}) RETURNING {KEYS[table]}"
    return conn.execute(insert, tuple(row.values())).one()[0]


def burn(conn: Connection, table: str) -> int:
    """Let a write take a number and roll it back."""
    with pytest.raises(RuntimeError, match="undone"):
        with conn.transaction():
            number = add(conn, table)
            raise RuntimeError("undone")
    return number


def move(checkpoint: Path, source: Side, target: Side) -> transfer.Checkpoint:
    sides: dict[str, Any] = {"source": source, "target": target}
    sides["seal"] = transfer.export(checkpoint, **sides).seal
    transfer.restore(checkpoint, **sides)
    return transfer.verify(checkpoint, **sides)


def test_no_number_is_given_out_again_after_any_move(service: Service, tmp_path: Path) -> None:
    assert ROWS.keys() == KEYS.keys() and len(KEYS) == 8
    here = SqliteWorkspace(workspace="one", path=tmp_path / "data" / "baton.db")
    with connect(here.path) as conn:
        add(conn, "posts")
    first, second = service.workspace("one"), replace(service.workspace("two"), workspace="one")
    installed = install_workspace(first)
    there = PostgresWorkspace(owner=first, installation_id=installed.installation_id)
    assert move(tmp_path / "there", here, there).contents.numbers == {**dict.fromkeys(KEYS, 0), "posts": 1}

    with open_workspace(service.runtime(first, installed)) as conn:
        for table in KEYS:
            if table != "wiki_pages":  # which stays empty, with numbers used all the same
                add(conn, table)
        last = {table: max(burn(conn, table), burn(conn, table)) for table in KEYS}
    assert (last["posts"], last["wiki_pages"], last["events"]) == (4, 2, 3)

    # A number used since the export is a change of the source, though no row differs.
    back = SqliteWorkspace(workspace="one", path=tmp_path / "back" / "baton.db")
    for table in ("posts", "wiki_pages"):
        checkpoint = tmp_path / f"stale-{table}"
        seal = transfer.export(checkpoint, source=there, target=back).seal
        with open_workspace(service.runtime(first, installed)) as conn:
            last[table] = burn(conn, table)
        with pytest.raises(TransferError, match=f"source has changed.*: {table}$"):
            transfer.restore(checkpoint, source=there, target=back, seal=seal)
        assert not back.path.exists()

    returned = move(tmp_path / "return", there, back)
    assert returned.contents.numbers == last
    with open_workspace(service.runtime(first, installed)) as conn:
        burn(conn, "wiki_pages")
    with pytest.raises(TransferError, match="source has changed.*: wiki_pages$"):
        transfer.verify(tmp_path / "return", source=there, target=back, seal=returned.seal)

    again = PostgresWorkspace(owner=second, installation_id=install_workspace(second).installation_id)
    assert move(tmp_path / "again", back, again).contents.numbers == last
    with connect(back.path) as sqlite, connect_postgres(second.target) as postgres:
        for conn in (sqlite, postgres):
            assert {table: add(conn, table) for table in KEYS} == {table: last[table] + 1 for table in KEYS}


def test_a_log_row_written_since_the_installation_makes_a_target_used(service: Service, tmp_path: Path) -> None:
    here, owner = SqliteWorkspace(workspace="one", path=tmp_path / "data" / "baton.db"), service.workspace("one")
    connect(here.path).close()

    def log_rows() -> list[tuple[Any, ...]]:
        with connect_postgres(owner.target) as conn:
            return [tuple(row) for row in conn.execute("SELECT key, value, xmin FROM log_meta ORDER BY key")]

    for number, (key, value) in enumerate(
        (
            ("pruned_through", "42"),
            ("pruned_through", "0"),  # the value it had, but written since
            ("log_epoch", "f" * 32),
            ("inspections_since", "2026-01-02T03:04:05+00:00"),
        )
    ):
        there = PostgresWorkspace(owner=owner, installation_id=install_workspace(owner).installation_id)
        with connect_postgres(owner.target) as conn:
            conn.execute("UPDATE log_meta SET value = ? WHERE key = ?", (value, key))
        before = log_rows()
        with pytest.raises(TransferError, match="install a new one"):
            move(tmp_path / f"refused-{number}", here, there)
        assert log_rows() == before
        with connect_postgres(owner.target) as conn:
            conn.execute(f"DROP SCHEMA {owner.target.schema} CASCADE")

    # An empty version 1 store that was upgraded has its rows from the upgrade, and is as unused as a new one.
    with connect_postgres(owner.target) as conn:
        create_message_store(conn)
    there = PostgresWorkspace(owner=owner, installation_id=upgrade_workspace(owner).installation_id)
    move(tmp_path / "accepted", here, there)
    with connect(here.path) as conn:
        assert [row[:2] for row in log_rows()] == [
            tuple(row) for row in conn.execute("SELECT key, value FROM log_meta ORDER BY key")
        ]


def nowhere(workspace: str) -> PostgresWorkspace:
    """A target that does not exist. An export never contacts its target."""
    target = PostgresTarget(host="db.example.test", database="example", user="owner", schema="example")
    owner = WorkspaceOwner(workspace=workspace, target=target, runtime_role="runtime")
    return PostgresWorkspace(owner=owner, installation_id="install_none")


def test_an_export_remembers_numbers_in_its_copy_alone_and_refuses_any_foreign_inspection(tmp_path: Path) -> None:
    here = SqliteWorkspace(workspace="one", path=tmp_path / "data" / "baton.db")

    def counted(path: Path) -> set[str]:
        with connect_read_only(path) as conn:
            declared = conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table'").fetchall()
        return {row["name"] for row in declared if "AUTOINCREMENT" in row["sql"]}

    def names(path: Path) -> list[str]:
        with connect_read_only(path) as conn:
            return [row[0] for row in conn.execute("SELECT workspace FROM post_inspections ORDER BY seq")]

    with connect(here.path) as conn:
        for _ in range(2):
            add(conn, "post_inspections", workspace="one")
    before = counted(here.path)
    transfer.export(tmp_path / "accepted", source=here, target=nowhere("one"))
    assert counted(tmp_path / "accepted" / transfer.COPY) == KEYS.keys()
    assert names(tmp_path / "accepted" / transfer.COPY) == ["one", "one"]
    assert counted(here.path) == before and not before & {"posts", "wiki_pages"}

    # A host without a named workspace leaves the name empty, and no host on PostgreSQL would read such a row.
    for number, kept in enumerate((("",), ("", "one"), ("one", "two"), ("", "two"), ("two",), ("", "one", "two"))):
        with connect(here.path) as conn:
            conn.execute("DELETE FROM post_inspections")
            for workspace in kept:
                add(conn, "post_inspections", workspace=workspace)
        checkpoint = tmp_path / f"refused-{number}"
        with pytest.raises(TransferError, match="another workspace than one"):
            transfer.export(checkpoint, source=here, target=nowhere("one"))
        assert not list(checkpoint.iterdir())
        assert names(here.path) == list(kept)  # Nothing is given another name.


def test_a_file_in_a_named_data_directory_is_no_other_workspace_even_without_an_inspection(tmp_path: Path) -> None:
    path = Workspace("south", tmp_path / "lab").data_dir / HOST_DATABASE
    assert path == tmp_path / "lab" / "workspaces" / "south" / "baton.db"
    connect(path).close()
    for file in (path, path.with_name("baton-return.db")):
        with pytest.raises(ConfigError, match="data directory of workspace south, not north"):
            SqliteWorkspace(workspace="north", path=file)
    south = SqliteWorkspace(workspace="south", path=path)
    with pytest.raises(ConfigError, match="data directory of workspace south, not north"):
        replace(south, workspace="north")
    assert transfer.export(tmp_path / "south", source=south, target=nowhere("south")).workspace == "south"

    # Any other private path names no workspace, so there the operator's word stands.
    for custom in (
        path.with_name("north-copy.db"),
        tmp_path / "south" / "baton.db",
        tmp_path / "workspaces" / "2026-01-02" / "baton.db",  # which no workspace can be called
        tmp_path / "workspaces" / "south" / "old" / "baton.db",
    ):
        assert SqliteWorkspace(workspace="north", path=custom).path == custom
