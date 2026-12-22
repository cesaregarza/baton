"""Clients that overlap, contest a write or die around a commit, on the published operations of a whole workspace.

The overlapping and contested cases run on SQLite and on PostgreSQL. The lost connections are PostgreSQL's own. No
case asserts how fast anything is: the overlapping one adds a line of counts and durations for each engine to the file
that BATON_TEST_POSTGRES_REPORT names, and CI prints it. Everything here is fictional.
"""

from __future__ import annotations

import json
import os
import select
import socket
import statistics
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from queue import Queue
from threading import Barrier, Event, Thread
from typing import Any

import pytest
import test_postgres_workspace
from test_index_writer import begin, commit, read_all
from test_postgres_messages import Store, contend, counts, send, stored, wait_for_lock
from test_postgres_parity import SEAT, fictional_host, installed
from test_postgres_workspace import Service
from test_reminder_wakes import Clock
from test_wakes import Recorder

from baton import aliases, auth, changes, conversations, messages, topics, wakes
from baton.config import Config
from baton.database import Connection, connect
from baton.database.postgres import PostgresConnection, PostgresTarget, connect_postgres
from baton.database.postgres_workspace import open_workspace
from baton.errors import BatonError
from baton.jobs import Job
from baton.messages import inspections
from baton.swarm import receipts, recovery
from baton.wiki import pages

service = test_postgres_workspace.service

REPORT = "BATON_TEST_POSTGRES_REPORT"
AUTHORS = ("planner", "auditor", "person", "guest")
POSTS = 12  # by each author


@dataclass
class Board:
    """One workspace with a thread that every role is in, and a guest alias that may post to it."""

    engine: str
    store: Store
    config: Config
    principal: Any  # the shared guest login
    guest: dict[str, Any]
    thread: str

    def post(self, conn: Connection, sender: str, text: str, **fields: Any) -> dict[str, Any]:
        identity = self.guest if sender == "guest" else None
        given = {"conversation_id": self.thread, "text": text, "identity": identity, **fields}
        return conversations.send(conn, self.config, sender=sender, **given)


def prepared(engine: str, store: Store, base: Path) -> Board:
    host = fictional_host(base)
    with store.open() as conn:
        principal = auth.static_token(host.config, host.tokens["guest"])
        guest = aliases.claim(conn, host.config, principal, SEAT, "a fictional phrase")
        roles = ["planner", "worker", "auditor", "person"]
        made = conversations.create(conn, host.config, actor="planner", title="Ferry", participants=roles)
    return Board(engine, store, host.config, principal, guest, made["conversation_id"])


@pytest.fixture(params=["sqlite", "postgres"])
def board(request: pytest.FixtureRequest, tmp_path: Path) -> Board:
    if request.param == "postgres":
        runtime = installed(request.getfixturevalue("service"))
        store = Store(lambda: open_workspace(runtime), runtime.target)
    else:
        path = tmp_path / "data" / "baton.db"
        store = Store(lambda: connect(path))
    return prepared(request.param, store, tmp_path)


def report(engine: str, took: list[float], **measured: Any) -> None:
    """Add one line of counts and durations. It holds no text, ID, name, address or login."""
    if path := os.environ.get(REPORT):
        ordered = sorted(1000 * seconds for seconds in took)
        spread = {"median": statistics.median(ordered), "p95": ordered[int(0.95 * len(ordered))], "max": ordered[-1]}
        post_ms = {name: round(value, 1) for name, value in spread.items()}
        with open(path, "a") as lines:
            lines.write(json.dumps({"engine": engine, **measured, "post_ms": post_ms}) + "\n")


def timed(operation: Callable[[], Any], took: list[float]) -> Any:
    began = time.perf_counter()
    answer = operation()
    took.append(time.perf_counter() - began)
    return answer


def test_overlapping_clients_lose_repeat_and_reorder_nothing(board: Board, monkeypatch: pytest.MonkeyPatch) -> None:
    store, config, total = board.store, board.config, POSTS * len(AUTHORS)
    monkeypatch.setattr(wakes, "connect", lambda path: store.open())
    start, finished = Barrier(len(AUTHORS) + 5), Event()
    stored_posts: Queue[tuple[str, dict[str, Any], dict[str, Any]]] = Queue()
    took: list[float] = []

    def publish(author: str) -> list[int]:
        with store.open() as conn:
            start.wait(30)
            places = []
            for number in range(POSTS):
                request = {"text": f"{author} {number}", "attention": ["worker"]}
                request["request_id"] = messages.new_request_id()
                receipt = timed(lambda request=request: board.post(conn, author, **request), took)
                stored_posts.put((author, request, receipt))
                places.append(receipt["seqs"]["worker"])
        return places

    def recover() -> None:
        """Ask again for each stored post, as a client does that never saw its receipt."""
        with store.open() as conn:
            start.wait(30)
            for _ in range(total):
                author, request, receipt = stored_posts.get(timeout=60)
                assert board.post(conn, author, **request) == {**receipt, "created": False}

    def until_all(step: Callable[[Connection], list[Any]]) -> list[Any]:
        found: list[Any] = []
        with store.open() as conn:
            start.wait(30)
            deadline = time.monotonic() + 60
            while len(found) < total:
                assert time.monotonic() < deadline, f"only {len(found)} of {total} arrived"
                found += step(conn)
                time.sleep(0.002)
        return found

    def take(conn: Connection) -> list[int]:
        taken = messages.Inbox(conn, "worker", config).take()
        return [event["message"]["seq"] for event in taken["events"]]

    place: list[str | None] = [None]

    def follow(conn: Connection) -> list[str]:
        page = changes.read(conn, changes.Scope.ALL, cursor=place[0], limit=5)
        place[0] = page["next_cursor"]
        return [entry["message_id"] for entry in page["entries"]]

    def sweep() -> list[str]:
        woken = Recorder()
        sweeper = wakes.Dispatcher(config, woken)
        start.wait(30)
        while not finished.is_set():
            sweeper.pass_once()
            time.sleep(0.002)
        return [call["id"] for call in woken.calls]

    began = time.perf_counter()
    with ThreadPoolExecutor(len(AUTHORS) + 5) as pool:
        published = [pool.submit(publish, author) for author in AUTHORS]
        recovered, taken, followed = pool.submit(recover), pool.submit(until_all, take), pool.submit(until_all, follow)
        sweepers = [pool.submit(sweep) for _ in range(2)]
        try:
            places = [future.result(timeout=90) for future in published]
            recovered.result(timeout=90)
            read, seen = taken.result(timeout=90), followed.result(timeout=90)
        finally:
            finished.set()
        sent = [wake for future in sweepers for wake in future.result(timeout=90)]
    elapsed = time.perf_counter() - began

    # Every number is given out once and in commit order, and each reader meets every post once, in that order.
    whole = list(range(1, total + 1))
    assert sorted(seq for author in places for seq in author) == whole
    assert all(author == sorted(author) for author in places)
    assert read == whole
    assert len(sent) == len(set(sent))
    with store.open() as conn:
        posts = conn.execute("SELECT id, conversation_seq FROM posts ORDER BY conversation_seq").fetchall()
        assert [post["conversation_seq"] for post in posts] == whole
        assert seen == [post["id"] for post in posts]
        events = conn.execute("SELECT seq FROM events WHERE audience = 'worker' ORDER BY pos").fetchall()
        assert [event["seq"] for event in events] == whole
        assert counts(conn)["message_requests"] == total
        assert messages.unread(conn, "worker") == 0
        alone: list[float] = []
        for number in range(10):
            timed(lambda number=number: board.post(conn, "planner", f"alone {number}", attention=["worker"]), alone)
    clients = {"publishers": len(AUTHORS), "recovery": 1, "readers": 2, "sweepers": 2}
    report(board.engine, took, case="overlapping", clients=clients, posts=total, seconds=round(elapsed, 2))
    report(board.engine, alone, case="alone", clients={"publishers": 1}, posts=10, seconds=round(sum(alone), 2))


def race(board: Board, *operations: Callable[[Connection], Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """Run each operation on its own client, all waiting for the write lock at once: the answers and the refusals."""

    def either(operation: Callable[[Connection], Any]) -> Callable[[Connection], Any]:
        def work(conn: Connection) -> Any:
            try:
                return operation(conn)
            except BatonError as refusal:
                return refusal.code

        return work

    outcomes = contend(board.store, *map(either, operations))
    return [one for one in outcomes if isinstance(one, dict)], [one for one in outcomes if isinstance(one, str)]


def test_a_contested_write_has_one_winner_and_a_repeated_one_has_one_effect(board: Board) -> None:
    config, post = board.config, board.post
    with board.store.open() as conn:
        asked = post(conn, "planner", "Which ferry runs?", resolution="open")["message_id"]
        job = Job.create(conn, config.jobs, request_id="count", actor="planner", title="Count ferries")["job_id"]
        topics.create(conn, config, actor="planner", path="ferries", members=["planner", "worker"])

    # Two requests for one place: the loser is told so, and nothing of it is stored.
    settles = {"reply_to": asked, "resolution": "resolve", "resolution_seen": asked}
    won, lost = race(
        board,
        lambda conn: post(conn, "worker", "At nine", **settles),
        lambda conn: post(conn, "auditor", "At ten", **settles),
    )
    assert (len(won), lost) == (1, ["invalid_request"])
    closing = won[0]["message_id"]

    def edits(role: str) -> Callable[[Connection], Any]:
        return lambda conn: pages.edit(conn, actor=role, path="ferry", body=role, expected_revision=0)

    won, lost = race(board, edits("planner"), edits("worker"))
    assert (len(won), lost) == (1, ["stale_revision"])
    author = won[0]["author"]["role"]

    def moves(state: str) -> Callable[[Connection], Any]:
        return lambda conn: Job(conn, job).move(config.jobs, state, actor="worker", expected_revision=1)

    won, lost = race(board, moves("working"), moves("cancelled"))
    assert (len(won), lost) == (1, ["stale_revision"])
    state = won[0]["state"]

    def claims(phrase: str) -> Callable[[Connection], Any]:
        return lambda conn: aliases.claim(conn, config, board.principal, "heron", phrase)

    won, lost = race(board, claims("one phrase"), claims("another phrase"))
    assert (len(won), lost) == (1, ["forbidden"])

    def starts(title: str) -> Callable[[Connection], Any]:
        given = {"actor": "guest", "topic": "ferries", "identity": board.guest}
        return lambda conn: conversations.create(conn, config, title=title, **given)

    won, lost = race(board, starts("One"), starts("Two"))  # the alias may start one thread an hour
    assert (len(won), lost) == (1, ["limit_exceeded"])

    # One request from two clients: both get the same answer, and one of them made it.
    reopening = {"reply_to": asked, "resolution": "reopen", "resolution_seen": closing}
    request = {**reopening, "request_id": messages.new_request_id()}
    won, lost = race(board, *[lambda conn: post(conn, "planner", "Not in winter", **request)] * 2)
    assert lost == [] and sorted(one["created"] for one in won) == [False, True]
    [opening] = {one["message_id"] for one in won}
    won, lost = race(board, *[lambda conn: inspections.inspect(conn, config, "worker", asked, opening)] * 2)
    assert lost == [] and len({one["observation_id"] for one in won}) == 1

    with board.store.open() as conn:
        manifest = begin(conn, config, board.thread)
        read_all(conn, config, manifest)
    won, lost = race(board, *[lambda conn: commit(conn, config, manifest)] * 2)
    assert lost == [] and sorted(one["created"] for one in won) == [False, True]
    assert won[0]["versions"] == won[1]["versions"]

    with board.store.open() as conn:
        steps = conn.execute("SELECT action FROM post_resolutions ORDER BY step").fetchall()
        assert [step["action"] for step in steps] == ["open", "resolve", "reopen"]
        page = pages.read(conn, path="ferry")
        assert (page["current_revision"], page["body"]) == (1, author)
        moved = Job(conn, job).read()
        assert (moved["revision"], moved["state"]) == (2, state)
        for table, number in (
            ("posts", 3),
            ("aliases", 2),
            ("conversations", 2),
            ("job_moves", 1),
            ("post_inspections", 1),
            ("artifact_versions", 1),
        ):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").one()[0] == number, table


def test_a_wake_outlives_a_dead_sweeper_and_a_read_ends_it_in_flight(
    board: Board, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, config, clock, woken = board.store, board.config, Clock(), Recorder()
    monkeypatch.setattr(wakes, "connect", lambda path: store.open())
    monkeypatch.setattr(wakes, "_now", clock)
    with store.open() as conn:
        send(conn, "wake up")

    def dies(*_wake: Any) -> bool:
        raise RuntimeError("the sweeper ended here")

    with pytest.raises(RuntimeError, match="ended here"):
        wakes.Dispatcher(config, dies).pass_once()
    # Its lease is all that is left of it. Nobody sends that wake until the lease has run out.
    assert wakes.Dispatcher(config, woken).pass_once() == 0
    clock.advance(wakes.LEASE_SECONDS)

    def overtaken(*wake: Any) -> bool:
        assert wakes.Dispatcher(config, woken).pass_once() == 0  # another sweeper finds it leased
        with store.open() as conn:
            assert len(messages.read(conn, "worker", config=config)["messages"]) == 1
        return woken(*wake)

    assert wakes.Dispatcher(config, overtaken).pass_once() == 1
    clock.advance(wakes.REMINDER_OFFSETS[-1])
    assert wakes.Dispatcher(config, woken).pass_once() == 0  # what was read is not reminded of
    assert [call["id"] for call in woken.calls] == [wakes.wake_id("worker", "messages:1")]
    with store.open() as conn:
        rows = conn.execute("SELECT key, status, attempts FROM wakes").fetchall()
        assert [tuple(row) for row in rows] == [("messages:1", "superseded", 2)]


class CommitRelay:
    """A TCP relay to the real service that drops the connection around the one statement its client sends after `cut`.

    With `delivers` the server gets that statement and has answered it before the client is cut off. Without it the
    server never sees it. The client is told the same thing either way. The relay reads nothing of what it passes on:
    the client sets `cut` while no other statement is unanswered, so the next bytes are that statement or its answer.
    """

    def __init__(self, target: PostgresTarget, *, delivers: bool) -> None:
        self.target, self.delivers, self.cut, self.dropped = target, delivers, Event(), Event()

    @contextmanager
    def listening(self) -> Iterator[PostgresTarget]:
        with socket.create_server(("127.0.0.1", 0)) as listener:
            Thread(target=self._relay, args=(listener,), daemon=True).start()
            yield replace(self.target, host="127.0.0.1", port=listener.getsockname()[1])

    def _relay(self, listener: socket.socket) -> None:
        client, _ = listener.accept()
        with client, socket.create_connection((self.target.host, self.target.port)) as server:
            while True:
                for ready in select.select([client, server], [], [])[0]:
                    data = ready.recv(65536)
                    if not data:
                        return
                    if self.cut.is_set() and (ready is server or not self.delivers):
                        self.dropped.set()
                        return
                    (server if ready is client else client).sendall(data)


@pytest.mark.parametrize("delivers", [True, False], ids=["committed", "not-committed"])
def test_an_unanswered_commit_is_an_error_and_only_a_question_settles_it(
    service: Service, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delivers: bool
) -> None:
    runtime = installed(service)
    board = prepared("postgres", Store(lambda: open_workspace(runtime), runtime.target), tmp_path)
    request = {"text": "A finding", "request_id": messages.new_request_id()}
    relay = CommitRelay(runtime.target, delivers=delivers)
    delivered: list[str] = []
    deliver, execute = messages.Post.deliver, PostgresConnection.execute

    def noted(post: messages.Post, *args: Any, **kwargs: Any) -> dict[str, int]:
        seqs = deliver(post, *args, **kwargs)
        delivered.append(post.message_id)
        return seqs

    def cutting(conn: PostgresConnection, statement: Any, params: Any = ()) -> Any:
        if delivered and statement == "COMMIT":  # the one that ends the transaction the post was written in
            relay.cut.set()
        return execute(conn, statement, params)

    monkeypatch.setattr(messages.Post, "deliver", noted)
    monkeypatch.setattr(PostgresConnection, "execute", cutting)
    with relay.listening() as target, open_workspace(replace(runtime, target=target)) as conn:
        with pytest.raises(Exception, match="(?i)connection") as unanswered:
            board.post(conn, "guest", **request)
        assert type(unanswered.value).__module__.startswith("psycopg")
        assert relay.dropped.is_set()
        with pytest.raises(RuntimeError, match="was lost"):
            conn.execute("SELECT 1")
    assert len(delivered) == 1  # nothing sent it again on the caller's behalf

    asked = {"workspace": "north", "seat_alias": SEAT, "seat_code": board.guest["code"]}
    asked["request_id"] = request["request_id"]
    sent = {"conversation_id": board.thread, "text": request["text"]}
    asked["digest"] = receipts.send_digest(board.guest["alias_id"], sent)
    with board.store.open() as conn:
        found = recovery.observe(conn, board.config, "planner", **asked)
        assert found["status"] == ("committed" if delivers else "unknown")
        assert counts(conn)["posts"] == int(delivers)
        # The caller's own retry of the same request finds the stored post, or makes the only one.
        again = board.post(conn, "guest", **request)
        assert again["created"] is not delivers
        assert again["message_id"] == delivered[-1] and len(delivered) == (1 if delivers else 2)
        row = conn.execute("SELECT id, conversation_seq FROM posts").one()
        assert tuple(row) == (again["message_id"], 1)


# A client process that holds the store's write lock with an unfinished send, until it is killed.
HOLDER = """
import json, sys, time
from baton import messages
from baton.database.postgres import PostgresTarget
from baton.database.postgres_workspace import WorkspaceRuntime, open_workspace

given = json.load(sys.stdin)
runtime = WorkspaceRuntime(**{**given, "target": PostgresTarget(**given["target"])})
with open_workspace(runtime) as conn, conn.transaction():
    messages.Post(sender="planner", text="never stored").deliver(conn, ["worker"])
    print("holding", flush=True)
    time.sleep(600)
"""


def test_a_killed_client_leaves_neither_its_write_nor_its_lock(service: Service) -> None:
    runtime = installed(service)
    pipes = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "text": True}
    with subprocess.Popen([sys.executable, "-c", HOLDER], **pipes) as holder:
        try:
            holder.stdin.write(json.dumps(asdict(runtime)))
            holder.stdin.close()
            assert holder.stdout.readline() == "holding\n"
            with open_workspace(runtime) as conn, connect_postgres(service.admin) as admin:
                pid = conn.execute("SELECT pg_backend_pid()").one()[0]
                with ThreadPoolExecutor(1) as pool:
                    waiting = pool.submit(send, conn, "after it")
                    wait_for_lock(admin, pid)
                    holder.kill()
                    assert waiting.result(timeout=40)["seq"] == 1
                assert counts(conn) == stored(1)
        finally:
            holder.kill()
