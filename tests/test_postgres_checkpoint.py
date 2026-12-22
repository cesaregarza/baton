"""The SQLite file that a return from PostgreSQL makes: what it must be, whose it is and who may write to it.

No case needs a PostgreSQL service. Another SQLite file stands in for the source, and everything else is real.
test_postgres_transfer.py owns the moves between the two databases.
"""

from __future__ import annotations

import fcntl
import os
import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest

from baton import datadir, messages
from baton.config import ConfigError
from baton.database import connect, connect_read_only, transfer
from baton.database.postgres import PostgresTarget
from baton.database.postgres_workspace import WorkspaceOwner
from baton.database.store import HOST_DATABASE, ROUTE_FILE, first_open
from baton.database.transfer import Checkpoint, PostgresWorkspace, SqliteWorkspace, TransferError
from baton.wiki import pages

# What leaves each search index readable, and wrong.
STALE = {
    "messages_fts": "INSERT INTO messages_fts (messages_fts) VALUES ('delete-all')",
    "artifacts_fts": "DELETE FROM artifacts_fts",
    "wiki_fts": "UPDATE wiki_fts SET body = 'A capybara page.'",  # the text of an earlier revision
}
SEARCHES = {
    "messages_fts": "SELECT p.text FROM messages_fts JOIN posts p ON p.post_key = messages_fts.rowid",
    "artifacts_fts": "SELECT v.id FROM artifacts_fts JOIN artifact_versions v ON v.id = artifacts_fts.version_id",
    "wiki_fts": "SELECT p.path FROM wiki_fts JOIN wiki_pages p ON p.id = wiki_fts.rowid",
}
OTHER_VIEW = "DROP VIEW messages; CREATE VIEW messages AS SELECT * FROM posts"


def alter(path: Path, *statements: str) -> None:
    """Change a file as somebody without Baton would."""
    raw = sqlite3.connect(path)
    raw.executescript(";".join(statements))
    raw.close()


def files(directory: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in directory.iterdir()}


def found(path: Path, word: str) -> dict[str, list[str]]:
    with connect_read_only(path) as db:
        return {
            index: [row[0] for row in db.execute(f"{query} WHERE {index} MATCH ?", (word,))]
            for index, query in SEARCHES.items()
        }


def stops(*_: Any) -> None:
    raise RuntimeError("stopped here")


@dataclass
class Return:
    source: Path
    before: dict[str, bytes]  # the source's directory
    checkpoint: Path
    sides: dict[str, Any]

    @property
    def target(self) -> Path:
        return self.sides["target"].path

    @property
    def partial(self) -> Path:
        return self.target.with_name(f".{self.target.name}.{self.sides['seal'][:16]}.partial")

    def restore(self) -> Checkpoint:
        return transfer.restore(self.checkpoint, **self.sides)

    def verify(self) -> Checkpoint:
        return transfer.verify(self.checkpoint, **self.sides)


@pytest.fixture
def back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Return:
    """An approved checkpoint of a small workspace whose search indexes are all stale."""
    source = SqliteWorkspace(workspace="one", path=tmp_path / "source" / "source.db")
    with connect(source.path) as db:
        for text in ("the narwhal post", "another post"):
            messages.send(db, sender="planner", recipient="worker", text=text)
        for revision, body in enumerate(("A capybara page.", "A narwhal page.")):
            pages.edit(db, actor="planner", path="ops", body=body, expected_revision=revision)
        db.execute(
            "INSERT INTO artifact_versions (id, producer, scope_id, generation, conversation_id, kind, version, body,"
            " citations, covered_through_seq, source_revision, state, batch_id, created_at)"
            " VALUES ('a1', 'planner', 's', 'g', 'c', 'summary', 1, 'a narwhal summary', '[]', 1, 1, 'valid', 'b', 't')"
        )
    alter(source.path, *STALE.values())
    before, held = files(source.path.parent), transfer._held
    monkeypatch.setattr(transfer, "_held", lambda side: held(source if isinstance(side, PostgresWorkspace) else side))
    owner = WorkspaceOwner(
        workspace="one",
        target=PostgresTarget(host="db.example.test", database="example", user="owner", schema="example"),
        runtime_role="runtime",
    )
    sides: dict[str, Any] = {
        "source": PostgresWorkspace(owner=owner, installation_id="install_none"),
        "target": SqliteWorkspace(workspace="one", path=tmp_path / "data" / "baton-return.db"),
    }
    sides["seal"] = transfer.export(tmp_path / "checkpoint", **sides).seal
    return Return(source=source.path, before=before, checkpoint=tmp_path / "checkpoint", sides=sides)


@pytest.fixture
def host(back: Return) -> Return:
    """An approved checkpoint of the same rows for `baton.db`, the name that a host opens, in the same directory."""
    target = SqliteWorkspace(workspace="one", path=back.target.with_name(HOST_DATABASE))
    sides: dict[str, Any] = {"source": back.sides["source"], "target": target}
    checkpoint = back.checkpoint.with_name("host-checkpoint")
    sides["seal"] = transfer.export(checkpoint, **sides).seal
    return replace(back, checkpoint=checkpoint, sides=sides)


def test_a_return_finds_its_rows_though_the_source_and_the_unfinished_file_have_stale_indexes(
    back: Return, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(transfer, "_publish", stops)
        with pytest.raises(RuntimeError, match="stopped here"):
            back.restore()
    alter(back.partial, *STALE.values())
    saved = back.restore()
    whole = files(back.target.parent)
    assert whole.keys() == {back.target.name}
    assert back.verify() == saved
    assert files(back.target.parent) == whole, "a verification wrote something"
    assert files(back.source.parent) == back.before, "the source or the files beside it changed"
    assert found(back.target, "narwhal") == {
        "messages_fts": ["the narwhal post"],
        "artifacts_fts": ["a1"],
        "wiki_fts": ["ops"],
    }
    assert not any(found(back.target, "capybara").values()), "a replaced revision is found"
    assert not any(found(back.source, "narwhal").values()), "the source was not stale"


@pytest.mark.parametrize(
    ("change", "named"),
    (
        ("DROP VIEW messages", "view messages"),
        (OTHER_VIEW, "view messages"),
        ("CREATE TABLE messages_fts_extra (x TEXT)", "messages_fts_extra"),
        ("DROP TRIGGER messages_fts_insert", "messages_fts_insert"),
        ("DROP INDEX posts_by_parent", "posts_by_parent"),
        ("DROP TABLE for_you_offers", "for_you_offers"),
        *((change, f"search index {index}") for index, change in STALE.items()),
    ),
)
def test_a_finished_file_with_every_row_and_a_damaged_view_or_index_is_refused(
    back: Return, change: str, named: str
) -> None:
    back.restore()
    alter(back.target, change)
    damaged = files(back.target.parent)
    for call in (back.verify, back.restore):
        with pytest.raises(ConfigError, match=named):
            call()
    assert files(back.target.parent) == damaged


def test_an_unfinished_file_is_continued_only_if_this_checkpoint_left_it(
    back: Return, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(why: str) -> None:
        there = files(back.target.parent)
        with pytest.raises(ConfigError, match=why):
            back.restore()
        assert files(back.target.parent) == there, "a refused file was changed"

    with monkeypatch.context() as patch:
        patch.setattr(transfer, "_publish", stops)
        with pytest.raises(RuntimeError, match="stopped here"):
            back.restore()
    genuine = back.partial.read_bytes()
    for change, why in (
        ("UPDATE schema_version SET version = 30", "version 30"),  # which an ordinary open would upgrade
        ("CREATE TABLE stray (x TEXT)", "stray"),
        ("ALTER TABLE jobs ADD COLUMN extra TEXT", "jobs"),
        (OTHER_VIEW, "messages"),
        ("INSERT INTO cursors (name, pos) VALUES ('worker', 1)", "damaged at cursors"),
        ("UPDATE log_meta SET value = '7' WHERE key = 'pruned_through'", "damaged at log_meta"),
    ):
        back.partial.write_bytes(genuine)
        alter(back.partial, change)
        refused(why)
    back.partial.write_bytes(b"not a database" * 400)
    refused("cannot be read as a SQLite database")
    back.partial.write_bytes(genuine)
    other = back.partial.with_name("other.db")
    os.link(back.partial, other)
    refused("second name")
    other.unlink()
    back.partial.unlink()
    with connect(back.partial) as db:  # another host's database
        messages.send(db, sender="planner", recipient="worker", text="not this checkpoint's")
    refused("posts")
    back.partial.unlink()
    stray = Path(f"{back.partial}-wal")
    stray.touch(mode=0o600)
    refused("left by another database")
    stray.unlink()

    # Stopped before its first table, and again after its first statements, it is still this checkpoint's own.
    back.partial.touch(mode=0o600)
    with monkeypatch.context() as patch:
        patch.setattr(transfer, "connection", stops)
        with pytest.raises(RuntimeError, match="stopped here"):
            back.restore()
    assert back.partial.stat().st_size
    assert back.restore() == back.verify()
    assert files(back.target.parent).keys() == {back.target.name}


def test_an_interrupted_last_step_is_finished_and_no_other_file_is_replaced_or_removed(
    back: Return, monkeypatch: pytest.MonkeyPatch
) -> None:
    publish = transfer._publish

    def raced(partial: Path, path: Path) -> None:
        path.touch(mode=0o600)
        publish(partial, path)

    with monkeypatch.context() as patch:
        patch.setattr(transfer, "_publish", raced)
        with pytest.raises(TransferError, match="made by something else"):
            back.restore()
    assert back.target.read_bytes() == b"" and back.partial.exists()
    back.target.unlink()
    saved = back.restore()

    os.link(back.target, back.partial)  # as an interruption between the new name and the removal of the old leaves it
    with pytest.raises(TransferError, match="second name"):
        back.verify()
    assert back.restore() == back.verify() == saved
    assert not back.partial.exists()

    back.partial.touch(mode=0o600)
    back.partial.write_bytes(b"unrelated")
    assert back.restore() == saved
    assert back.partial.read_bytes() == b"unrelated"
    os.link(back.target, back.target.with_name("elsewhere.db"))
    for call in (back.verify, back.restore):
        with pytest.raises(TransferError, match="second name"):
            call()


def test_a_directory_bound_to_postgresql_takes_a_return_only_under_another_name(back: Return, host: Return) -> None:
    host.target.parent.mkdir(mode=0o700)
    host.target.with_name(ROUTE_FILE).touch(mode=0o600)
    with pytest.raises(ConfigError, match="this workspace is on PostgreSQL"):
        host.restore()
    assert files(host.target.parent) == {ROUTE_FILE: b""}, "a refused return left something"
    assert back.restore() == back.verify()
    assert files(host.target.parent).keys() == {ROUTE_FILE, back.target.name}


@pytest.mark.parametrize(
    ("winner", "first", "after"),
    (
        ("operator", "this workspace is on PostgreSQL", "this workspace is on PostgreSQL"),
        ("host", "made by something else", "already holds something else"),
    ),
)
def test_a_store_chosen_while_a_return_is_built_stays_the_only_one(
    host: Return, monkeypatch: pytest.MonkeyPatch, winner: str, first: str, after: str
) -> None:
    @contextmanager
    def second(data_dir: Path) -> Generator[int]:
        """The lock, once somebody else has had it and chosen a store."""
        assert host.partial.exists()
        if winner == "operator":
            with first_open(data_dir) as directory:
                datadir.replace_file(directory, ROUTE_FILE, b"{}")  # as `bind_workspace` does
        else:
            connect(host.target).close()
        with first_open(data_dir) as directory:
            yield directory

    with monkeypatch.context() as patch:
        patch.setattr(transfer, "first_open", second)
        with pytest.raises(ConfigError, match=first):
            host.restore()
    chosen = host.target.with_name(ROUTE_FILE) if winner == "operator" else host.target
    there = files(host.target.parent)
    assert there.keys() == {chosen.name, host.partial.name}
    with pytest.raises(ConfigError, match=after):
        host.restore()
    assert files(host.target.parent) == there

    # Once the operator has moved that store away, the same call finishes, and nobody can choose one as it does.
    chosen.unlink()
    link, tried = os.link, []

    def contested(*names: Any, **where: Any) -> None:
        with datadir.opened(host.target.parent, create=False) as directory, pytest.raises(BlockingIOError):
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        tried.append(names)
        link(*names, **where)

    with monkeypatch.context() as patch:
        patch.setattr(os, "link", contested)
        saved = host.restore()
    assert len(tried) == 1
    assert host.verify() == saved
    assert files(host.target.parent).keys() == {HOST_DATABASE}


@pytest.mark.parametrize("wal", (False, True), ids=("rollback-journal", "wal"))
def test_nobody_can_write_to_the_target_while_it_is_verified(
    back: Return, monkeypatch: pytest.MonkeyPatch, wal: bool
) -> None:
    saved, check, tried = back.restore(), transfer._check_finished, []
    if wal:
        connect(back.target).close()  # A host's first open turns the WAL on, where a reader alone stops no writer.

    def contested(conn: Any, path: Path) -> None:
        raw = sqlite3.connect(path, timeout=0)
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            raw.execute("INSERT INTO cursors (name, pos) VALUES ('worker', 1)")
        raw.close()
        tried.append(path)
        check(conn, path)

    monkeypatch.setattr(transfer, "_check_finished", contested)
    assert back.verify() == saved
    assert tried == [back.target]
    assert files(back.target.parent).keys() == {back.target.name}
    with connect(back.target) as host:
        assert host.execute("SELECT COUNT(*) FROM cursors").one()[0] == 0
        with pytest.raises(TransferError, match="host that has this one open"):
            back.verify()
