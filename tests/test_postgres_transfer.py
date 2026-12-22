"""Moving one fictional workspace between SQLite and PostgreSQL: what survives, what is refused and what continues.

The cases with the `service` fixture need the disposable service of tests/README.md. The others only export from
SQLite, which never contacts the target, so they run everywhere. No case touches a workspace it did not make.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import traceback
from collections.abc import Callable, Iterable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import test_postgres_workspace
from baton.database.postgres_schema import TABLES
from test_aliases import dispatch, payload, rpc
from test_conversations import group_config
from test_messages import rid
from test_migration_matrix import old_database
from test_postgres_messages import counts, send, stored
from test_postgres_parity import Scene, background, board, documents, guests, route, workers
from test_postgres_workspace import Service, cut_off, whole_sqlite
from test_wakes import Recorder

from baton import messages, wakes
from baton.config import Config, ConfigError
from baton.database import Connection, StoreBusy, connect, connect_read_only, postgres, transfer
from baton.database.postgres import PostgresConnection, PostgresTarget
from baton.database.postgres_workspace import WorkspaceOwner, inspect_workspace, install_workspace, open_workspace
from baton.database.transfer import (
    Checkpoint,
    PostgresWorkspace,
    Side,
    SqliteWorkspace,
    TransferError,
    export,
    restore,
    verify,
)

service = test_postgres_workspace.service

# A target that no export may contact.
NOWHERE = PostgresWorkspace(
    owner=WorkspaceOwner(
        workspace="one",
        target=PostgresTarget(host="db.example.test", database="example", user="owner", schema="example"),
        runtime_role="runtime",
    ),
    installation_id="install_none",
)


@pytest.fixture
def used(tmp_path: Path) -> SqliteWorkspace:
    """A small workspace that a host has used and closed."""
    side = SqliteWorkspace(workspace="one", path=tmp_path / "data" / "baton.db")
    with connect(side.path) as conn:
        for number in range(3):
            send(conn, f"fictional {number}")
    return side


def fresh(service: Service, name: str = "one") -> PostgresWorkspace:
    owner = service.workspace(name)
    return PostgresWorkspace(owner=owner, installation_id=install_workspace(owner).installation_id)


def opened(service: Service, side: PostgresWorkspace) -> PostgresConnection:
    """The workspace as a host opens it: as its runtime role, without the owner's login."""
    installed = inspect_workspace(side.owner).installation
    assert installed is not None
    return open_workspace(service.runtime(side.owner, installed))


def move(checkpoint: Path, source: Side, target: Side) -> Checkpoint:
    saved = export(checkpoint, source=source, target=target)
    sides: dict[str, Any] = {"source": source, "target": target, "seal": saved.seal}
    assert restore(checkpoint, **sides) == verify(checkpoint, **sides) == saved
    assert restore(checkpoint, **sides) == saved  # Asked again, as after an uncertain COMMIT, it only checks.
    return saved


def every_row(conn: Connection) -> dict[str, list[Any]]:
    """Every table's rows, read without any code of the transfer. An optional table may be missing on SQLite."""
    return {
        table: sorted((sorted(dict(row).items()) for row in conn.execute(f"SELECT * FROM {table}")), key=repr)
        if conn.table_exists(table)
        else []
        for table in TABLES
    }


# What survives ------------------------------------------------------------------------------------------------

# Where a CHECK allows only some values.
FIXED: dict[str, Any] = {
    "alias_arms.kind": "enrol",
    "post_resolutions.step": 1,
    "post_resolutions.action": "open",
    "post_inspections.workspace": "one",
    "post_inspections.kind": "alias",
    "post_references.kind": "review",
    "wiki_revisions.restored_from": None,
    "worker_memberships.active": 1,
    "worker_result_verdicts.verdict": "accepted",
    "for_you_places.posted": 1,
    "for_you_offers.posted": 1,
}
KEYLESS = ("alias_claims", "alias_rekeys", "alias_posts", "events_rotations", "topic_changes", "artifact_inputs")


def fictional(db: Connection, table: str, column: str, number: int) -> Any:
    """A value for that row that every constraint takes: a foreign key gets its parent's value for the same row."""
    if f"{table}.{column}" in FIXED:
        return FIXED[f"{table}.{column}"]
    if column == "base_revision":
        return number - 1
    if (table, column) == ("post_resolutions", "by_post_id"):
        column = "post_id"
    if column == "peer_assignment_id":
        number = 3 - number  # the other of the two
    for key in db.execute(f"PRAGMA foreign_key_list({table})").fetchall():
        if key["from"] == column:
            return fictional(db, key["table"], key["to"], number)
    kinds = {row["name"]: row["type"] for row in db.execute(f"PRAGMA table_info({table})")}
    values = {
        "TEXT": f"{table}.{column} {number}: 100% 'quoted' ? :name ünïcode",
        "INTEGER": number,
        "REAL": number + 0.1,
        "BLOB": bytes([0, number, 255]),
    }
    return values[kinds[column]]


def fill(db: Connection) -> None:
    """Two rows in every table, and the first of them twice where no key forbids it."""
    for table in TABLES:
        if table == "log_meta":  # A new file has its rows.
            continue
        columns = [row["name"] for row in db.execute(f"PRAGMA table_info({table})")]
        names, places = ", ".join(f'"{name}"' for name in columns), ", ".join("?" for _ in columns)
        for number in (1, 1, 2) if table in KEYLESS else (1, 2):
            row = tuple(fictional(db, table, column, number) for column in columns)
            db.execute(f"INSERT INTO {table} ({names}) VALUES ({places})", row)


NUMBERED = "INSERT INTO topic_grant_events (grant_id, event, actor, at) VALUES ('g', 'e', 'a', 't') RETURNING seq"
PAGE = "INSERT INTO wiki_pages (path, created_at) VALUES (?, 't') RETURNING id"


def test_every_table_value_and_number_survives_there_and_back(service: Service, tmp_path: Path) -> None:
    here = SqliteWorkspace(workspace="one", path=tmp_path / "data" / "baton.db")
    with whole_sqlite(here.path.parent) as db:
        fill(db)
        assert all(every_row(db).values()), "a table has no row to prove"
        db.execute("UPDATE mailboxes SET last_seq = ? WHERE read_seq = 1", (2**63 - 1,))
        # The last numbers of both logs were given out, though no row has them now.
        db.execute("DELETE FROM events WHERE pos = 2")
        db.execute("DELETE FROM topic_grant_events")
        before = every_row(db)

    there = fresh(service)
    saved = move(tmp_path / "there", here, there)
    assert saved.contents.rows == {table: len(rows) for table, rows in before.items()}
    assert (saved.contents.rows["alias_posts"], saved.contents.rows["topic_grant_events"]) == (3, 0)
    assert (saved.contents.numbers["events"], saved.contents.numbers["topic_grant_events"]) == (2, 2)
    with opened(service, there) as conn:
        assert every_row(conn) == before
        assert conn.execute(NUMBERED).one()[0] == 3
        with pytest.raises(RuntimeError, match="undone"):
            with conn.transaction():
                assert conn.execute(NUMBERED).one()[0] == 4
                raise RuntimeError("undone")
        assert conn.execute(PAGE, ("made on PostgreSQL",)).one()[0] == 3
        after = every_row(conn)

    back = SqliteWorkspace(workspace="one", path=here.path.with_name("baton-return.db"))
    saved = move(tmp_path / "back", there, back)
    assert saved.contents.numbers["topic_grant_events"] == 4  # which no row on PostgreSQL has
    with connect(back.path) as db:
        assert every_row(db) == after
        assert db.execute(NUMBERED).one()[0] == 5
        assert db.execute(PAGE, ("made after the return",)).one()[0] == 4
        # The new file made its own search indexes from the rows.
        for index, word in (("messages_fts", "posts"), ("artifacts_fts", "versions"), ("wiki_fts", "revisions")):
            found = db.execute(f"SELECT COUNT(*) FROM {index} WHERE {index} MATCH ?", (word,)).one()[0]
            assert found == 2, index
    with connect_read_only(here.path) as db:
        assert every_row(db) == before


def answers(scene: Scene) -> dict[str, Any]:
    """What the host's own MCP tools tell each role of all it may read, with every ID and time as it is stored."""
    told: dict[str, Any] = {}

    async def steps(client: Any) -> None:
        async def ask(who: str, tool: str, **arguments: Any) -> Any:
            call = {"name": tool, "arguments": arguments}
            answer = payload(await rpc(client, scene.host, "tools/call", call, role=who))
            told[f"{who} {tool} {json.dumps(arguments)}"] = answer
            return answer

        for who in ("planner", "worker", "auditor"):
            for thread in (await ask(who, "list_conversations"))["conversations"]:
                here = {"conversation_id": thread["conversation_id"]}
                for message in (await ask(who, "read_history", **here))["messages"]:
                    await ask(who, "list_references", message_id=message["message_id"])
                await ask(who, "read_context", **here)
                await ask(who, "read_artifacts", **here)
            await ask(who, "list_open_posts")
            for topic in (await ask(who, "list_topics"))["topics"]:
                await ask(who, "read_reference", topic=topic["path"])
            for page in (await ask(who, "list_wiki"))["pages"]:
                await ask(who, "read_wiki", path=page["path"])
                await ask(who, "wiki_history", path=page["path"])

    dispatch(scene.host, steps)
    return told


def beside(config: Config) -> dict[str, bytes]:
    """The host's other files, such as its audit log, which stay where they are."""
    return {path.name: path.read_bytes() for path in config.data_dir.iterdir() if not path.name.startswith("baton")}


@pytest.mark.parametrize("trace", (board, guests, documents, workers, background), ids=lambda trace: trace.__name__)
def test_a_rehearsed_move_answers_the_same_and_returns_with_what_was_written_since(
    trace: Callable[[Scene], None], service: Service, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base, offline = tmp_path / "host", tmp_path / "offline"
    for directory in (base, offline):
        directory.mkdir(mode=0o700)
    scene = Scene(base, monkeypatch)
    trace(scene)
    config, request_id = scene.host.config, messages.new_request_id()
    with scene.connection() as conn:
        sent = send(conn, "sent before the move", request_id)
    told = answers(scene)
    assert any("read_" in question for question in told) or trace is workers
    while wakes.Dispatcher(config, Recorder()).pass_once():  # The host finishes its wakes, then stops.
        pass

    owner = replace(service.workspace("one"), workspace="north")
    there = PostgresWorkspace(owner=owner, installation_id=install_workspace(owner).installation_id)
    here = SqliteWorkspace(workspace="north", path=config.db_path)
    kept = beside(config)
    assert "audit.jsonl" in kept
    move(tmp_path / "there", here, there)
    assert beside(config) == kept

    # The switch. From here on the SQLite file is only a backup.
    here.path.rename(offline / "baton.db")
    installed = inspect_workspace(owner).installation
    assert installed is not None
    with monkeypatch.context() as patch:
        route(patch, service.runtime(owner, installed))
        woken = Recorder()
        assert (wakes.Dispatcher(config, woken).pass_once(), woken.calls) == (0, [])  # Nothing is started again.
        assert answers(scene) == told
        with scene.connection() as conn:
            assert send(conn, "sent before the move", request_id) == {**sent, "created": False}
            later = send(conn, "sent after the move")
            assert later["seq"] == sent["seq"] + 1
        told = answers(scene)
    assert not here.path.exists()

    back = SqliteWorkspace(workspace="north", path=config.db_path.with_name("baton-return.db"))
    kept = beside(config)
    move(tmp_path / "back", there, back)
    assert beside(config) == kept  # and no unfinished file is left among them
    back.path.rename(config.db_path)
    assert answers(scene) == told
    with scene.connection() as conn:
        assert send(conn, "sent before the move", request_id) == {**sent, "created": False}
        assert send(conn, "sent after the return")["seq"] == later["seq"] + 1


# What is refused, and what continues ----------------------------------------------------------------------------


def test_only_the_approved_checkpoint_of_an_unchanged_source_enters_an_unused_workspace(
    service: Service, used: SqliteWorkspace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(postgres, "_LOCK_TIMEOUT", "3s")  # Longer than the server takes to stop an autovacuum.
    one, two = fresh(service, "one"), fresh(service, "two")
    with opened(service, one) as conn:
        installed = every_row(conn)

    def untouched() -> bool:
        with opened(service, one) as conn:
            return every_row(conn) == installed

    first = tmp_path / "first"
    sides: dict[str, Any] = {"source": used, "target": one}
    sides["seal"] = export(first, **sides).seal
    for change, why in (
        ({"seal": "0" * 64}, "not the checkpoint that this seal approves"),
        ({"target": replace(one, installation_id=two.installation_id)}, "another source or target"),
        ({"source": replace(used, path=used.path.with_name("other.db"))}, "another source or target"),
        ({"target": two}, "the same workspace"),
    ):
        for operation in (restore, verify):
            with pytest.raises(ConfigError, match=why):
                operation(first, **{**sides, **change})
    mistaken: dict[str, Any] = {"source": used, "target": replace(one, installation_id="install_other")}
    seal = export(tmp_path / "mistaken", **mistaken).seal
    with pytest.raises(ConfigError, match="another installation"):
        restore(tmp_path / "mistaken", **mistaken, seal=seal)
    with opened(service, one):  # a host that was not stopped
        with pytest.raises(ConfigError, match="in use"):
            restore(first, **sides)
    with connect(used.path) as conn:
        send(conn, "the host went on")
    with pytest.raises(TransferError, match="source has changed.*posts"):
        restore(first, **sides)
    assert untouched()

    # Cut off after some of its tables, a load leaves nothing, not even a used number, and can be repeated.
    second, write = tmp_path / "second", transfer._write
    saved = export(second, source=used, target=one)
    sides["seal"] = saved.seal

    def cut(conn: Connection, table: Any, batches: Iterable[Any]) -> None:
        write(conn, table, batches)
        if table.name == "deliveries" and isinstance(conn, PostgresConnection):
            cut_off(service, conn)

    with monkeypatch.context() as patch:
        patch.setattr(transfer, "_write", cut)
        with pytest.raises(TransferError, match="mailboxes: the target refused the copy"):
            restore(second, **sides)
    assert untouched()
    with pytest.raises(TransferError, match="the target differs"):
        verify(second, **sides)
    assert restore(second, **sides) == verify(second, **sides) == saved

    # Given up before the switch, the SQLite host goes on. The copy is then stale, and stays as it was made.
    with connect(used.path) as conn:
        assert send(conn, "after giving up")["seq"] == 5
    with pytest.raises(TransferError, match="source has changed"):
        verify(second, **sides)
    third = tmp_path / "third"
    sides["seal"] = export(third, source=used, target=one).seal
    with pytest.raises(TransferError, match="install a new one"):
        restore(third, **sides)
    with opened(service, one) as conn:
        assert counts(conn) == stored(4)

    # A row that somebody added, or a number that somebody used, makes a target no longer new.
    named_two = replace(used, workspace="two")
    seal = export(tmp_path / "two", source=named_two, target=two).seal
    for change, undo in (
        ("INSERT INTO cursors (name, pos) VALUES ('worker', 1)", "DELETE FROM cursors"),
        (NUMBERED, "DELETE FROM topic_grant_events"),
    ):
        with opened(service, two) as conn:
            conn.execute(change)
        with pytest.raises(TransferError, match="install a new one"):
            restore(tmp_path / "two", source=named_two, target=two, seal=seal)
        with opened(service, two) as conn:
            conn.execute(undo)
    with pytest.raises(TransferError, match="install a new one"):
        restore(tmp_path / "two", source=named_two, target=two, seal=seal)


def test_a_return_continues_after_an_interruption_and_replaces_no_file(
    service: Service, used: SqliteWorkspace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    there = fresh(service)
    move(tmp_path / "there", used, there)
    with opened(service, there) as conn:
        send(conn, "written on PostgreSQL")
    back = replace(used, path=used.path.with_name("baton-return.db"))
    checkpoint = tmp_path / "back"
    saved = export(checkpoint, source=there, target=back)
    sides: dict[str, Any] = {"source": there, "target": back, "seal": saved.seal}
    partial = back.path.with_name(f".{back.path.name}.{saved.seal[:16]}.partial")

    stale = back.path.with_name("baton-return.db-wal")
    stale.touch(mode=0o600)
    with pytest.raises(TransferError, match="left by another database"):
        restore(checkpoint, **sides)
    stale.unlink()

    def stops(*_: Any) -> None:
        raise RuntimeError("stopped here")

    with monkeypatch.context() as patch:
        patch.setattr(transfer, "_publish", stops)
        with pytest.raises(RuntimeError, match="stopped here"):
            restore(checkpoint, **sides)
    assert partial.exists() and not back.path.exists()
    with monkeypatch.context() as patch:
        patch.setattr(transfer, "_write", stops)  # Every table is there already, so none is written again.
        assert restore(checkpoint, **sides) == saved
    os.link(back.path, partial)  # as an interruption between the new name and the removal of the old one leaves it
    assert restore(checkpoint, **sides) == verify(checkpoint, **sides) == saved
    assert not partial.exists()

    with connect(back.path) as db:
        assert send(db, "after the return")["seq"] == 5
        kept = every_row(db)
    with pytest.raises(TransferError, match="nothing is ever overwritten"):
        restore(checkpoint, **sides)
    with pytest.raises(TransferError, match="the target differs.*posts"):
        verify(checkpoint, **sides)
    with connect_read_only(back.path) as db:
        assert every_row(db) == kept


def test_an_export_continues_where_it_stopped_and_refuses_changed_or_damaged_copies(
    used: SqliteWorkspace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sides: dict[str, Any] = {"source": used, "target": NOWHERE}
    write, written = transfer._write, []

    def begin(checkpoint: Path) -> None:
        def stops(conn: Connection, table: Any, batches: Iterable[Any]) -> None:
            if table.name == "deliveries":
                raise RuntimeError("stopped here")
            write(conn, table, batches)

        with monkeypatch.context() as patch:
            patch.setattr(transfer, "_write", stops)
            with pytest.raises(RuntimeError, match="stopped here"):
                export(checkpoint, **sides)

    def noted(conn: Connection, table: Any, batches: Iterable[Any]) -> None:
        written.append(table.name)
        write(conn, table, batches)

    whole, stale, damaged = tmp_path / "whole", tmp_path / "stale", tmp_path / "damaged"
    for checkpoint in (whole, stale, damaged):
        begin(checkpoint)
    with pytest.raises(TransferError, match="no complete checkpoint"):
        restore(whole, **sides, seal="0" * 64)
    monkeypatch.setattr(transfer, "_write", noted)
    saved = export(whole, **sides)
    assert written == ["deliveries", "mailboxes", "log_meta", "events"]  # The two before them were kept.
    assert export(whole, **sides) == saved and len(written) == 4
    assert {path.name for path in whole.iterdir()} == {transfer.MANIFEST, transfer.COPY}
    with connect_read_only(used.path) as source, connect_read_only(whole / transfer.COPY) as copy:
        assert every_row(copy) == every_row(source)
    with transfer._locked(whole, create=False), pytest.raises(TransferError, match="another transfer"):
        export(whole, **sides)

    [partial] = damaged.glob(".*.partial")
    alter(partial, "DELETE FROM posts WHERE post_key = 1")
    with pytest.raises(TransferError, match="damaged at posts"):
        export(damaged, **sides)
    alter(whole / transfer.COPY, "UPDATE posts SET text = 'altered' WHERE post_key = 1")
    with pytest.raises(TransferError, match="checkpoint is damaged: posts"):
        restore(whole, **sides, seal=saved.seal)
    with pytest.raises(TransferError, match="something else"):
        export(whole, **sides)
    manifest = whole / transfer.MANIFEST
    manifest.write_bytes(manifest.read_bytes().replace(b'"posts": 3', b'"posts": 2'))
    with pytest.raises(TransferError, match="not the checkpoint"):
        restore(whole, **sides, seal=saved.seal)

    # Rows that a host left in the WAL are the source's too, and a host that is writing is refused.
    with connect(used.path) as host:
        send(host, "still in the WAL")
        assert used.path.with_name("baton.db-wal").stat().st_size
        with pytest.raises(TransferError, match="begun from other rows"):
            export(stale, **sides)
        with host.transaction(), pytest.raises(StoreBusy):
            export(tmp_path / "later", **sides)
        assert export(tmp_path / "later", **sides).contents.rows["posts"] == 4


def alter(path: Path, statement: str) -> None:
    """Change a file as somebody without Baton would: no foreign keys, no checks of its own."""
    raw = sqlite3.connect(path)
    raw.execute(statement)
    raw.commit()
    raw.close()


OTHERS = (
    "INSERT INTO post_inspections (id, workspace, post_id, opening, kind, inspector, through_seq, at)"
    " VALUES ('o', 'another', 'p', 'p', 'role', 'worker', 1, 't')"
)


@pytest.mark.parametrize(
    ("change", "named"),
    (
        ("UPDATE schema_version SET version = 30", "version 30"),
        ("CREATE TABLE stray (x TEXT)", "stray"),
        ("CREATE TRIGGER stray AFTER INSERT ON jobs BEGIN DELETE FROM jobs; END", "stray"),
        ("DROP TABLE cursors", "cursors"),
        ("ALTER TABLE jobs ADD COLUMN extra TEXT", "jobs"),
        ("INSERT INTO cursors (name, pos) VALUES (NULL, 1)", "cursors.name"),
        ("UPDATE mailboxes SET read_seq = 'private words'", "mailboxes"),
        ("UPDATE posts SET text = x'70726976617465'", "posts"),
        ("UPDATE posts SET text = 'private words' || char(0)", "posts.text"),
        ("UPDATE posts SET text = CAST(x'ff7072697661746520776f726473' AS TEXT)", "posts could not be read whole"),
        ("DELETE FROM posts WHERE post_key = 1", "deliveries: the target refused"),
        (OTHERS, "another workspace"),
    ),
)
def test_a_source_that_is_foreign_damaged_or_wrongly_typed_is_refused_without_its_words(
    used: SqliteWorkspace, tmp_path: Path, change: str, named: str
) -> None:
    alter(used.path, change)
    with pytest.raises(ConfigError, match=named) as refused:
        export(tmp_path / "there", source=used, target=NOWHERE)
    assert "private" not in "".join(traceback.format_exception(refused.value))
    assert not (tmp_path / "there" / transfer.COPY).exists()


def test_a_transfer_needs_two_kinds_of_store_one_workspace_and_a_directory_of_its_own(
    used: SqliteWorkspace, tmp_path: Path
) -> None:
    shutil.copy2(used.path, used.path.with_name("other.db"))
    for checkpoint, target, why in (
        (tmp_path / "there", replace(used, path=used.path.with_name("other.db")), "from SQLite to PostgreSQL"),
        (tmp_path / "there", replace(NOWHERE, owner=replace(NOWHERE.owner, workspace="two")), "the same workspace"),
        (used.path.parent, NOWHERE, "outside the data directory"),
        (used.path.parent / "there", NOWHERE, "outside the data directory"),
    ):
        with pytest.raises(ConfigError, match=why):
            export(checkpoint, source=used, target=target)
    assert not (tmp_path / "there").exists()
    crowded = tmp_path / "crowded"
    crowded.mkdir(mode=0o700)
    (crowded / "notes").touch(mode=0o600)
    with pytest.raises(TransferError, match="holds other files"):
        export(crowded, source=used, target=NOWHERE)
    with pytest.raises(ConfigError, match="no database"):
        export(tmp_path / "there", source=replace(used, path=used.path.with_name("absent.db")), target=NOWHERE)
    assert not used.path.with_name("absent.db").exists()


@pytest.mark.parametrize("version", (2, 8, 19, 26))
def test_a_database_that_an_older_baton_made_is_copied_once_a_host_has_upgraded_it(
    tmp_path: Path, version: int
) -> None:
    """Upgrades add columns in another order and with weaker constraints than a new file has."""
    config = group_config(tmp_path)
    old_database(config, version, rid(f"from-v{version}"))
    source = SqliteWorkspace(workspace="one", path=config.db_path)
    with pytest.raises(ConfigError, match=f"version {version}"):
        export(tmp_path / "there", source=source, target=NOWHERE)
    connect(config.db_path).close()
    export(tmp_path / "there", source=source, target=NOWHERE)
    with connect_read_only(config.db_path) as old, connect_read_only(tmp_path / "there" / transfer.COPY) as copy:
        assert every_row(copy) == every_row(old)
