"""The workspace's other consumers on PostgreSQL: MCP Events, For You telemetry, attention signals, the browser seat.

The scenarios that SQLite already has run again as they are, with the functions that open or inspect the store
replaced. The seat's file lock and its startup are left out: a route to PostgreSQL needs another lock first, as
docs/postgres.md says. Everything here is fictional, and nothing is sent anywhere.
"""

from __future__ import annotations

import inspect
import json
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import test_postgres_search
import test_postgres_workspace
import test_search_foundation as foundation
import test_seat_inbox as inbox
import test_seat_limits as limits
import test_zero_deletion_credentials as credentials
from seat_helpers import conversation, log_in, make_seat_host
from test_postgres_contention import prepared
from test_postgres_messages import Store
from test_postgres_parity import installed
from test_postgres_search import Board
from test_postgres_workspace import Service, wait_for_locks

from baton import conversations, datadir, seat
from baton.database import Connection, store
from baton.database.postgres import connect_postgres
from baton.database.postgres_workspace import open_workspace
from baton.for_you_signals import Impression, Recorder, page
from baton.integrations import openai_mcp_events as integration

service = test_postgres_workspace.service
config = test_postgres_search.config
workspace = test_postgres_search.workspace
board = test_postgres_search.board  # one case on each engine
offline = credentials.offline

Rows = Callable[..., list[tuple[Any, ...]]]
# SQLite's scenarios read these tables in `rowid` order, which PostgreSQL does not have.
OLDEST_FIRST = {"seat_sessions": "created_at", "seat_receipts": "expires_at", "seat_requests": "created_at"}


@pytest.fixture
def rows(service: Service, monkeypatch: pytest.MonkeyPatch) -> Rows:
    """Open one workspace wherever these consumers open `baton.db`, and read its rows. Ask for it before `offline`."""
    runtime = installed(service)

    def opened(_path: Path) -> Connection:
        return open_workspace(runtime)

    def read(sql: str, *args: Any) -> list[tuple[Any, ...]]:
        with open_workspace(runtime) as conn:
            return [tuple(row) for row in conn.execute(sql, args)]

    def reasons(_host: Any, table: str) -> list[str | None]:
        return [row[0] for row in read(f"SELECT end_reason FROM {table} ORDER BY {OLDEST_FIRST[table]}")]

    def mailbox(_host: Any, role: str = "operator") -> tuple[Any, ...]:
        found = read("SELECT last_seq, read_seq FROM mailboxes WHERE recipient = ?", role)
        return found[0] if found else (0, 0)

    def stored_by_seat(_host: Any) -> list[tuple[Any, ...]]:
        return read(
            "SELECT id, conversation_id, text, author_kind FROM posts WHERE sender = 'operator'"
            " ORDER BY conversation_seq"
        )

    for module in (store, seat, integration, inbox, credentials):
        monkeypatch.setattr(module, "connect", opened)
    monkeypatch.setattr(credentials, "table_rows", lambda _path, sql, *args: read(sql, *args))
    monkeypatch.setattr(credentials, "reasons", reasons)
    for module in (inbox, credentials):
        monkeypatch.setattr(module, "mailbox", mailbox)
    for module in (inbox, limits, credentials):
        monkeypatch.setattr(module, "stored_by_seat", stored_by_seat)
    return read


# MCP Events --------------------------------------------------------------------------------------------------------


def test_delivery_receipts_keep_their_window_and_cap_on_postgresql(
    rows: Rows, offline: integration.McpEvents, monkeypatch: pytest.MonkeyPatch
) -> None:
    credentials.test_delivery_receipts_are_kept_past_their_window_and_cap(offline, monkeypatch)
    assert not offline.config.db_path.exists()


def test_a_repeated_import_and_a_later_outcome_replace_nothing(rows: Rows, offline: integration.McpEvents) -> None:
    """A crash between an import's commit and the rewrite of the state file leaves the file to be imported again."""
    settings, at = offline.config, time.time() - 60
    receipt = {"wake_id": "wake_left", "owner": "role:worker", "outcome": "gone"}
    receipts = [{**receipt, "at": at + number, "subscription": f"sub_{number}"} for number in range(2)]
    gone = {"sub_0": "gone", "sub_1": "gone"}

    def leave(occurred: float, destinations: dict[str, str]) -> None:
        outcomes = {"wake_left": {"at": occurred, "destinations": destinations}}
        left = {"subscriptions": {}, "outcomes": outcomes, "receipts": receipts}
        with datadir.opened(settings.data_dir) as dir_fd:
            datadir.replace_file(dir_fd, integration.STATE_FILE, json.dumps(left).encode())

    leave(at, gone)
    first = offline._occurrence("wake_left")  # its state pass imports the file
    assert first == datetime.fromtimestamp(at, UTC).isoformat()
    offline._record("wake_left", {"id": "sub_0", "role": "worker"}, "accepted")
    assert offline._outcomes("wake_left") == gone
    stored = "SELECT at, wake_id, subscription, owner, outcome FROM events_receipts ORDER BY at"
    kept = rows(stored)
    assert [(row[2], row[4]) for row in kept] == [("sub_0", "gone"), ("sub_1", "gone"), ("sub_0", "accepted")]

    # A new process imports the same receipts, beside a time and outcomes that differ from the first ones.
    leave(at + 30, {"sub_0": "accepted", "sub_1": "too_large"})
    fresh = integration.McpEvents(settings, offline.settings)
    assert fresh._occurrence("wake_left") == first
    assert fresh._outcomes("wake_left") == gone
    assert rows(stored) == kept
    assert set(credentials.state_file(settings)) == {"subscriptions"}
    assert not settings.db_path.exists()


# For You telemetry -------------------------------------------------------------------------------------------------


def test_signals_queue_in_order_behind_a_held_store_or_are_dropped(
    service: Service, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    runtime = installed(service)
    made = prepared("postgres", Store(lambda: open_workspace(runtime), runtime.target), tmp_path)
    settings = replace(made.config, for_you=replace(made.config.for_you, telemetry_days=1))
    queued, stranded = Recorder(settings, reopen=made.store.open), Recorder(settings)
    guest, alias_id = made.guest, made.guest["alias_id"]
    with made.store.open() as conn, made.store.open() as holder, connect_postgres(service.admin) as admin:

        def shown() -> list[dict[str, Any]]:
            return page(conn, settings, 0, 10)["impressions"]

        message_id = made.post(conn, "planner", "A report")["message_id"]
        line = Impression(made.thread, message_id, 1, "recent", 0, True, 10)
        queued.feed(conn, alias_id, "first", [line], None, set())
        [before] = shown()
        with holder.transaction():
            queued.follow_up(conn, guest, "get_message", [message_id])
            queued.feed(conn, alias_id, "second", [line], "first", {made.thread})
            queued.follow_up(conn, guest, "read_history", [message_id])
            assert "dropped" not in caplog.text
            stranded.follow_up(conn, guest, "search", [message_id])
            assert "store busy, dropped one observation" in caplog.text
            [writer] = [thread for thread in threading.enumerate() if thread.name == "for-you-signals"]
            wait_for_locks(admin, runtime.target.user, 1)
            assert shown() == [before]
        writer.join(30)
        assert not writer.is_alive()

        first, second = shown()
        assert (first["id"], first["open_via"], second["open_via"]) == (before["id"], "get_message", "read_history")
        assert first["opened_at"] <= second["shown_at"] <= second["opened_at"]
        assert (first["acknowledged_at"], second["acknowledged_at"]) == (second["shown_at"], None)
        assert first["search_at"] is None and second["search_at"] is None

        # The drop leaves nothing queued, so the same recorder writes at once when the store is free.
        stranded.follow_up(conn, guest, "search", [message_id])
        stranded.follow_up(conn, guest, "reply", [message_id], "msg_reply")
        first, second = shown()
        assert first["search_at"] is None and second["search_at"] is not None
        assert (first["reply_id"], second["reply_id"]) == (None, "msg_reply")
    assert not settings.db_path.exists()


# Attention signals -------------------------------------------------------------------------------------------------


def test_attention_signals_keep_to_topic_and_membership_in_one_total_order(board: Board) -> None:
    def ask(topic: str | None, *participants: str, **fields: Any) -> str:
        """The first post of a new thread. All of them have one time, so only the last sort key tells them apart."""
        thread = board.thread(*participants)
        board.conn.execute("UPDATE conversations SET topic = ? WHERE id = ?", (topic, thread))
        message_id = board.say(thread, "Which ferry?", needs_decision=True, **fields)
        foundation.placed(board.conn, message_id, "2026-01-02T03:04:05+00:00")
        return message_id

    def signals(viewer: str, topic: str | None = None, **options: Any) -> tuple[list[str], list[str], set[str]]:
        mine, others, replied = conversations.attention_signals(
            board.conn, board.config, viewer, "reviewer", topic, **options
        )
        return [item["message_id"] for _, item in mine], [item["message_id"] for _, item in others], replied

    asked = {topic: ask(topic, attention=["reviewer"]) for topic in ("ops", "ops/deploys", "ops-notes", None)}
    anyone = [ask("ops"), ask("ops")]
    private = ask("ops", "orchestrator", "reviewer", attention=["reviewer"])

    newest, decisions = [private, *reversed(asked.values())], anyone[::-1]
    under = [private, asked["ops/deploys"], asked["ops"]]
    for viewer in ("reviewer", "viewer"):
        assert signals(viewer) == (newest, decisions, set()), viewer
        assert signals(viewer, "ops") == (under, decisions, set()), viewer
    assert signals("assistant") == (newest[1:], decisions, set())
    assert signals("assistant", "ops") == (under[1:], decisions, set())
    assert signals("assistant", "ops/deploys") == ([asked["ops/deploys"]], [], set())
    assert signals("outsider") == signals("outsider", "ops") == ([], [], set())

    thread = board.conn.execute("SELECT conversation_id FROM posts WHERE id = ?", (private,)).one()[0]
    board.say(thread, "The first one", "reviewer", reply_to=private)
    assert signals("reviewer")[2] == signals("reviewer", "ops")[2] == {private}
    assert signals("assistant")[2] == signals("reviewer", "ops-notes")[2] == set()
    assert signals("reviewer", human_replies_only=True)[2] == set()

    for number in (1, 2, 3, 4):
        (total, mine), (other_total, others), replied = conversations.attention_page(
            board.conn, board.config, "reviewer", "reviewer", "ops", limit=1, page=number, others_page=2
        )
        assert (total, other_total) == (len(under), len(decisions))
        assert [item["message_id"] for _, item in mine] == under[number - 1 : number]
        assert [item["message_id"] for _, item in others] == decisions[1:2]
        assert replied == ({private} if number == 1 else set())


# The browser seat --------------------------------------------------------------------------------------------------

SEAT_SCENARIOS = (
    credentials.test_guard_evicted_seat_rows_are_refused,
    credentials.test_a_session_evicted_at_the_cap_is_kept_and_ended,
    credentials.test_logout_logout_all_and_lapse_keep_the_session,
    credentials.test_login_forms_over_the_live_cap_are_refused,
    credentials.test_a_receipt_evicted_at_the_cap_is_kept,
    inbox.test_a_stale_receipt_is_refused_and_moves_nothing,
    inbox.test_a_receipt_is_bound_to_its_session,
    inbox.test_a_receipt_works_once,
    inbox.test_an_expired_receipt_is_refused,
    inbox.test_messages_from_a_conversation_the_seat_left_are_content_free_and_acknowledged,
    limits.test_the_hourly_quota_holds_when_two_sends_overlap,
)


@pytest.mark.parametrize("scenario", SEAT_SCENARIOS, ids=lambda scenario: scenario.__name__.removeprefix("test_"))
def test_a_sqlite_seat_scenario_holds_on_postgresql(
    rows: Rows, scenario: Callable[..., None], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = make_seat_host(tmp_path)
    room: tuple[Any, ...] = (host, conversation(host))
    if scenario.__module__ != credentials.__name__:  # the others start with a person already logged in
        room += (log_in(host.config, host.seat_token)[1],)
    patches = "monkeypatch" in inspect.signature(scenario).parameters
    scenario(room, *([monkeypatch] if patches else []))
    assert not host.config.db_path.exists()
