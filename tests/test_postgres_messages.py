"""One direct-message contract on SQLite and on a disposable PostgreSQL service, through the same production send.

The PostgreSQL cases run when BATON_TEST_POSTGRES_HOST names a service (see tests/README.md). Each creates its own
randomly named schema and drops only that one.
"""

from __future__ import annotations

import os
import time
import traceback
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Event
from typing import Any

import pytest

from baton import events, messages
from baton.config import ConfigError
from baton.database import Connection, connect, snapshot, transaction
from baton.database.postgres import PostgresTarget, connect_postgres, create_message_store
from baton.errors import IdempotencyConflict, InvalidRequest

ENV = "BATON_TEST_POSTGRES_"


@dataclass
class Store:
    open: Callable[[], Connection]
    target: PostgresTarget | None = None  # None on SQLite


@pytest.fixture
def postgres() -> Iterator[Store]:
    if not os.environ.get(f"{ENV}HOST"):
        pytest.skip(f"set {ENV}HOST to a disposable PostgreSQL service")
    # From here on nothing skips: a missing driver or an unreachable service is a failure.
    target = PostgresTarget(
        host=os.environ[f"{ENV}HOST"],
        port=int(os.environ.get(f"{ENV}PORT", "5432")),
        database=os.environ[f"{ENV}DATABASE"],
        user=os.environ[f"{ENV}USER"],
        password=os.environ.get(f"{ENV}PASSWORD"),
        schema=f"baton_test_{uuid.uuid4().hex}",
    )
    with connect_postgres(target) as conn:
        create_message_store(conn)
    try:
        yield Store(lambda: connect_postgres(target), target)
    finally:
        with connect_postgres(target) as conn:
            conn.execute(f"DROP SCHEMA {target.schema} CASCADE")


@pytest.fixture(params=["sqlite", "postgres"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Store:
    if request.param == "postgres":
        return request.getfixturevalue("postgres")
    return Store(lambda: connect(tmp_path / "baton.db"))


def send(conn: Connection, text: str, request_id: str | None = None, sender: str = "planner") -> dict[str, Any]:
    return messages.send(conn, sender=sender, recipient="worker", text=text, request_id=request_id)


def counts(conn: Connection) -> dict[str, int]:
    tables = ("posts", "deliveries", "events", "message_requests")
    return {table: conn.execute(f"SELECT COUNT(*) FROM {table}").one()[0] for table in tables}


def stored(number: int) -> dict[str, int]:
    return dict.fromkeys(("posts", "deliveries", "events", "message_requests"), number)


def contend(store: Store, *sends: Callable[[Connection], Any]) -> list[Any]:
    """Give each send its own client, and hold the store's write lock until they are all asking for it."""
    with ExitStack() as opened:
        clients = [opened.enter_context(store.open()) for _ in sends]
        holder = opened.enter_context(store.open())
        pids = [client.execute("SELECT pg_backend_pid()").one()[0] for client in clients] if store.target else []
        begun = [] if store.target else [write_begun(client) for client in clients]
        with ThreadPoolExecutor(len(sends)) as pool:
            with transaction(holder):
                futures = [pool.submit(work, client) for work, client in zip(sends, clients, strict=True)]
                for pid in pids:
                    wait_for_lock(holder, pid)
                for event in begun:
                    # The bound only ends a broken run: a client that asks for the lock sets its event first.
                    assert event.wait(20), "the client never asked for the store's write lock"
            return [future.result(timeout=40) for future in futures]


def write_begun(conn: Connection) -> Event:
    """Set once this SQLite client starts a BEGIN IMMEDIATE, which it cannot finish while another holds the lock."""
    begun = Event()

    def trace(sql: str) -> None:
        if sql == "BEGIN IMMEDIATE":
            begun.set()

    conn.set_trace_callback(trace)
    return begun


def wait_for_lock(conn: Connection, pid: int) -> None:
    deadline = time.monotonic() + 20
    waiting = "SELECT COUNT(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted AND pid = :pid"
    while not conn.execute(waiting, {"pid": pid}).one()[0]:
        assert time.monotonic() < deadline, "the client never waited for the store's lock"
        time.sleep(0.01)


def test_a_send_survives_reconnection_and_a_failed_send_leaves_nothing(store: Store, monkeypatch) -> None:
    request_id, failed_id = messages.new_request_id(), messages.new_request_id()
    text = "100% ready: see :name, 'quotes' and ünïcode"
    with store.open() as conn:
        first = send(conn, text, request_id)
        assert (first["created"], first["seq"]) == (True, 1)

    with store.open() as conn:
        assert send(conn, text, request_id) == {**first, "created": False}
        with pytest.raises(IdempotencyConflict):
            send(conn, "another body", request_id)
        assert not conn.in_transaction
        assert counts(conn) == stored(1)
        post = conn.execute("SELECT id, sender, text, job_id FROM posts").one()
        assert (post["id"], post[1], post["text"], post["job_id"]) == (first["message_id"], "planner", text, None)
        assert post.keys() == ("id", "sender", "text", "job_id")
        event = conn.execute("SELECT * FROM events WHERE audience = :role", {"role": "worker"}).one()
        assert events.as_dict(event)["data"] == {"message_id": first["message_id"], "seq": 1}

        # The database refuses the receipt, which is the send's last write, after its post, position and event.
        with monkeypatch.context() as broken:
            broken.setattr(events, "request_digest", lambda *args: None)
            with pytest.raises(Exception, match="(?i)not.null"):
                send(conn, "second", failed_id)
        assert not conn.in_transaction
        assert counts(conn) == stored(1)
        assert messages.unread(conn, "worker") == 1

    with store.open() as conn:
        second = send(conn, "second", failed_id)
        assert (second["created"], second["seq"]) == (True, 2)
        assert counts(conn) == stored(2)
        assert (messages.unread(conn, "worker"), messages.read_seq(conn, "worker")) == (2, 0)


def test_contending_clients_neither_lose_nor_repeat_a_send(store: Store) -> None:
    request_id = messages.new_request_id()

    def same(conn: Connection) -> dict[str, Any]:
        return send(conn, "once", request_id)

    receipts = contend(store, same, same)
    assert sorted(receipt["created"] for receipt in receipts) == [False, True]
    assert {(receipt["message_id"], receipt["seq"]) for receipt in receipts} == {(receipts[0]["message_id"], 1)}

    def several(sender: str) -> Callable[[Connection], list[dict[str, Any]]]:
        return lambda conn: [send(conn, f"{sender} {number}", sender=sender) for number in range(5)]

    planner, reviewer = contend(store, several("planner"), several("reviewer"))
    assert sorted(receipt["seq"] for receipt in planner + reviewer) == list(range(2, 12))
    with store.open() as conn:
        assert counts(conn) == stored(11)
        assert messages.unread(conn, "worker") == 11
        # Event order is commit order, so a cursor that has passed one event has missed none before it.
        assert [row["seq"] for row in conn.execute("SELECT seq FROM events ORDER BY pos")] == list(range(1, 12))

    def exported(conn: Connection) -> int:
        with transaction(conn) as same:
            assert same is conn
            return messages.Post(sender="planner", text="exported").deliver(conn, ["worker"])["worker"]

    assert sorted(contend(store, exported, exported)) == [12, 13]
    with store.open() as conn:
        assert counts(conn) == {**stored(13), "message_requests": 11}


def own_snapshot(conn: Connection) -> AbstractContextManager[None]:
    return conn.snapshot()


@pytest.mark.parametrize(("outer", "inner"), [(own_snapshot, snapshot), (snapshot, own_snapshot)])
def test_a_snapshot_keeps_its_first_view_while_another_client_sends(
    store: Store,
    outer: Callable[[Connection], AbstractContextManager[None]],
    inner: Callable[[Connection], AbstractContextManager[None]],
) -> None:
    with store.open() as reader, store.open() as writer:
        send(writer, "before")
        with outer(reader):
            assert (messages.unread(reader, "worker"), counts(reader)) == (1, stored(1))
            send(writer, "during")
            with inner(reader):  # borrows the open one
                assert (messages.unread(reader, "worker"), counts(reader)) == (1, stored(1))
        assert (messages.unread(reader, "worker"), counts(reader)) == (2, stored(2))


def test_postgres_failure_states_never_report_a_lost_write_as_stored(postgres: Store) -> None:
    with postgres.open() as conn, postgres.open() as other:
        # PostgreSQL would answer this block's COMMIT with a rollback and no error.
        with pytest.raises(RuntimeError, match="rolled back"):
            with conn.transaction():
                messages.Post(sender="planner", text="lost").deliver(conn, ["worker"])
                with pytest.raises(Exception, match="does not exist"):
                    conn.execute("SELECT 1 FROM no_such_table")
                assert conn.in_transaction
        assert not conn.in_transaction

        # Version 1 has no tables for jobs or conversations, so the server refuses both and nothing is kept.
        with pytest.raises(conn.driver_error, match='relation "jobs" does not exist') as refused:
            messages.send(conn, sender="planner", recipient="worker", text="about a job", job_id="job_example")
        assert getattr(refused.value, "sqlstate", None) == "42P01"  # undefined_table
        assert not conn.in_transaction
        assert counts(conn) == stored(0)
        with pytest.raises(Exception, match="check constraint"):
            with conn.transaction():
                messages.Post(sender="planner", text="board").deliver(
                    conn, [], conversation_id="conv_example", conversation_seq=1
                )
        with pytest.raises(Exception, match="already exists"):
            create_message_store(conn)
        with pytest.raises(Exception, match="read-only"):
            with conn.snapshot():
                messages.Post(sender="planner", text="in a read").deliver(conn, ["worker"])
        assert counts(conn) == stored(0)

        # A connection lost inside a write keeps the server's own error, and the write is gone.
        with pytest.raises(Exception, match="terminating connection|server closed the connection"):
            with conn.transaction():
                messages.Post(sender="planner", text="cut off").deliver(conn, ["worker"])
                pid = conn.execute("SELECT pg_backend_pid()").one()[0]
                other.execute("SELECT pg_terminate_backend(:pid, 5000)", {"pid": pid}).one()
                conn.execute("SELECT 1")
        assert not conn.in_transaction
        assert counts(other) == stored(0)
        assert send(other, "after the loss")["seq"] == 1

        # Version 1 has no wakes for a read to retire, so a read on its own must not keep its position either.
        with pytest.raises(other.driver_error, match='relation "wakes" does not exist'):
            messages.mark_read(other, "worker", 1)
        assert not other.in_transaction
    with postgres.open() as conn:
        assert (messages.unread(conn, "worker"), messages.read_seq(conn, "worker")) == (1, 0)


def test_quoted_marks_stay_text_and_bound_values_stay_values(store: Store) -> None:
    hostile = "it's \"100%\"? :name %s'); DROP TABLE mailboxes --"
    with store.open() as conn:
        quoted = "SELECT '?', 'it''s 100% %s?'"
        assert tuple(conn.execute(quoted).one()) == ("?", "it's 100% %s?")
        row = conn.execute(f'{quoted}, ? AS "what?"', (hostile,)).one()
        assert (tuple(row), row["what?"]) == (("?", "it's 100% %s?", hostile), hostile)
        assert tuple(conn.execute(f"{quoted}, :text", {"text": hostile}).one()) == ("?", "it's 100% %s?", hostile)

        # Python's True is the number 1, and the largest 64-bit integer is kept whole. Rows that can be read only once
        # are all stored.
        rows = iter([(hostile, 2**63 - 1), ("positional", True)])
        conn.executemany("INSERT INTO mailboxes (recipient, last_seq, read_seq) VALUES (?, ?, 0)", rows)
        conn.executemany(
            "INSERT INTO mailboxes (recipient, last_seq, read_seq) VALUES (:recipient, :last, 0)",
            iter([{"recipient": "named?", "last": 2}, {"recipient": "named too", "last": 3}]),
        )
        conn.executemany(
            "UPDATE mailboxes SET read_seq = ? WHERE recipient = ? AND recipient NOT LIKE '%?'",
            [(1, hostile), (1, "positional"), (1, "named?")],
        )
        found = conn.execute("SELECT recipient, last_seq, read_seq FROM mailboxes ORDER BY last_seq")
        assert [tuple(row) for row in found] == [
            ("positional", 1, 1),
            ("named?", 2, 0),
            ("named too", 3, 0),
            (hostile, 2**63 - 1, 1),
        ]


def test_postgres_refuses_a_bad_binding_before_the_server_sees_it(postgres: Store) -> None:
    positional = "INSERT INTO mailboxes (recipient, last_seq, read_seq) VALUES (?, ?, 0)"
    named = "INSERT INTO mailboxes (recipient, last_seq, read_seq) VALUES (:recipient, :last, 0)"
    good, good_named = ("fine", 1), {"recipient": "fine", "last": 1}
    cases: list[tuple[str, Any, Any, type[Exception], str]] = [
        (positional, good, (), TypeError, "positional parameters"),
        (positional, good, ("worker",), TypeError, "positional parameters"),
        (positional, good, ("worker", 1, 2), TypeError, "positional parameters"),
        (positional, good, ("wor\0ker", 1), InvalidRequest, "NUL"),
        (positional, good, ("worker", 2**63), OverflowError, "too large"),
        (positional, good, ("worker", -(2**63) - 1), OverflowError, "too large"),
        (named, good_named, {"recipient": "wor\0ker", "last": 1}, InvalidRequest, "NUL"),
        (named, good_named, {"recipient": "worker", "last": 2**63}, OverflowError, "too large"),
    ]
    with postgres.open() as conn:
        # A statement that failed on the server would make this block raise when it ends.
        with conn.transaction():
            for statement, fine, bad, error, reason in cases:
                with pytest.raises(error, match=reason):
                    conn.execute(statement, bad)
                for batch in ([fine, bad], iter([fine, bad])):  # A good row before it is not written either.
                    with pytest.raises(error, match=reason):
                        conn.executemany(statement, batch)
            with pytest.raises(TypeError, match="positional parameters"):
                conn.execute("SELECT '?'", ("worker",))  # The quoted mark is not a place for a value.
            for mixed in ([good, good_named], iter([good, good_named])):
                with pytest.raises(TypeError, match="all named or all positional"):
                    conn.executemany(positional, mixed)
        assert conn.execute("SELECT COUNT(*) FROM mailboxes").one()[0] == 0


def test_an_unreachable_postgres_is_an_error_without_its_password(postgres: Store) -> None:
    assert postgres.target is not None
    # Port 1 is reserved and has no listener on a disposable service's host.
    target = replace(postgres.target, port=1, password="hunter-hunter-hunter")
    with pytest.raises(Exception, match="connection") as refused:
        connect_postgres(target)
    assert type(refused.value).__module__.startswith("psycopg")
    shown = "".join(traceback.format_exception(refused.value)) + repr(target)
    assert "hunter-hunter" not in shown


def test_a_postgres_schema_name_cannot_carry_sql() -> None:
    for name in ("", "Upper", "1st", "a; DROP SCHEMA b", "a,public", "a" * 64, "a\n"):
        with pytest.raises(ConfigError):
            PostgresTarget(host="db.example.test", database="example", user="example", schema=name)
