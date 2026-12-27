"""Deliberate inspections of open posts, and the host owner's report of what followed each one.

The first scenarios run the tool's own body on a small board with the For You read off. The last runs real
recorded launches against a local host, with the supported `adapter` and `client` arguments. Every question,
alias and record is synthetic.
"""

from __future__ import annotations

import json
import secrets
import shutil
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import anyio
import pytest
import test_swarm
from test_board_reads import hidden_board, with_guest
from test_board_reads import work as steps_taken
from test_conversations import count, group_config, refused, say, start
from test_search_foundation import config_file, files_digest, run
from test_swarm import ASKED, NEW, RecordedHost, as_role, assignments_file, board_thread, started_run
from test_swarm_adapter import PROBE, Probe

from baton import conversations, monotonic
from baton.app.tools import Tools
from baton.database import connection
from baton.database.store import connect
from baton.errors import BatonError, InvalidRequest
from baton.messages import inspections
from baton.swarm import adapter, assignments, attention, bridge, launcher, policy, receipts
from baton.swarm.adapter import LaunchAdapter, Seat, SeatPlan
from baton.swarm.policy import Policy
from baton.swarm.providers import Turn
from baton.swarm.readings import Readings
from baton.swarm.results import ResultForm

workspace = test_swarm.workspace
isolate_queue = test_swarm.isolate_queue

TESTS = Path(__file__).parent
BOARD = ("posts", "message_requests", "deliveries", "events", "post_resolutions", "post_references")
NOTHING = {"total": 0, "silent": 0, "abstained": 0, "contested": 0}
CLOCK = "c" * 64  # a synthetic clock's name, as `monotonic.now` gives one


def fake_clock(monkeypatch: Any, ticks: int = 100) -> dict[str, Any]:
    """Stand a settable reading in for the machine's clock, for the host and the launcher of this process alike."""
    at: dict[str, Any] = {"read": (CLOCK, ticks)}
    monkeypatch.setattr(monotonic, "now", lambda: at["read"])
    return at


def passes(found: dict[str, Any]) -> tuple[int, ...]:
    """A round's possible passes, its turns that ended after it closed, and those whose order is unknown."""
    return tuple(found[name] for name in attention.PASSES[:3])


def routes(found: dict[str, Any]) -> tuple[int, ...]:
    """A round's silent choice turns with no proven way to answer, those proven to have none, and the eligible."""
    return (*(found[name] for name in attention.PASSES[3:]), found[attention.ELIGIBLE])


def board_rows(db: Any) -> dict[str, list]:
    """Everything an inspection must leave alone."""
    return {table: [tuple(row) for row in db.execute(f"SELECT * FROM {table}")] for table in BOARD}


def inspect(config: Any, role: str, post: str, seen: str, **more: Any) -> dict[str, Any]:
    """One `inspect_open_post` call as the tool's own body answers it, before the guard and MCP wrap it."""
    return Tools(config).inspect_open_post(role, message_id=post, resolution_seen=seen, **more)


def groups(found: dict[str, Any]) -> tuple[int, int, int, int]:
    """A round's inspectors, then its three groups."""
    quiet, other = found["completed_without_follow_up"]["total"], found["other_or_unknown"]["total"]
    return found["inspectors"], found["linked_responders"], quiet, other


def split(inspectors: int, linked: int = 0, quiet: int = 0, other: int = 0) -> dict[str, int]:
    """One line of a breakdown by selection or by model."""
    return {
        "inspectors": inspectors,
        "linked_responders": linked,
        "completed_without_follow_up": quiet,
        "other_or_unknown": other,
    }


def weighed(*counts: int, passes: int = 0, eligible: int = 0, **named: int) -> dict[str, int]:
    """One model's line: the groups as `split` gives them, its possible passes and what they are out of."""
    return split(*counts, **named) | {"possible_passes": passes, "eligible_choice_turns": eligible}


# The host's own record ------------------------------------------------------------------------------------


def test_the_comparable_clock_names_itself_and_is_nothing_where_the_machine_has_none(monkeypatch, tmp_path) -> None:
    boot, space = tmp_path / "boot_id", tmp_path / "time"
    boot.write_text("synthetic-boot\n")
    space.symlink_to("time:[1]")
    monkeypatch.setattr(monotonic, "BOOT", boot)
    monkeypatch.setattr(monotonic, "SPACE", str(space))
    monkeypatch.setattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC, raising=False)
    first, second = monotonic.now(), monotonic.now()
    # One boot and one time namespace are one clock, which never goes back. Its name quotes neither.
    assert first[0] == second[0] and first[1] <= second[1]
    assert receipts.FIELDS["clock"](first[0]) and receipts.FIELDS["ticks"](first[1])
    assert receipts.FIELDS["ticks"](0) and not receipts.FIELDS["ticks"](-1) and not receipts.FIELDS["ticks"](1.0)
    # Another time namespace or another boot is another clock.
    space.unlink()
    space.symlink_to("time:[2]")
    elsewhere = monotonic.now()
    boot.write_text("synthetic-reboot\n")
    assert len({first[0], elsewhere[0], monotonic.now()[0]}) == 3
    # With no boot to name, no namespace to name or no such clock, there is no reading at all.
    boot.write_text("\n")
    assert monotonic.now() is None
    boot.unlink()
    assert monotonic.now() is None
    boot.write_text("synthetic-boot\n")
    space.unlink()
    assert monotonic.now() is None
    space.symlink_to("time:[1]")
    monkeypatch.delattr(time, "CLOCK_BOOTTIME")
    assert monotonic.now() is None


def test_only_a_chosen_inspection_of_the_current_opening_is_counted_and_nothing_else_changes(
    monkeypatch, tmp_path
) -> None:
    config = group_config(tmp_path)  # no For You read on this host
    clock = fake_clock(monkeypatch)
    db = connect(config.db_path)
    try:
        thread = start(db, config)
        asked, sibling = (
            say(db, config, "orchestrator", thread, text, resolution="open")["message_id"]
            for text in ("Which ferry runs on Sunday?", "Which bus meets it?")
        )
        plain = say(db, config, "orchestrator", thread, "An unrelated note")["message_id"]
        tools = Tools(config)
        # Browsing, history, the open list and exact reads serve the same post and record nothing.
        tools.read_history("reviewer", conversation_id=thread)
        tools.list_open_posts("reviewer", conversation_id=thread)
        tools.list_references("reviewer", message_id=asked)
        assert tools.get_message("reviewer", message_id=asked)["text"] == "Which ferry runs on Sunday?"
        assert count(db, "post_inspections") == 0
        assert "The inspection is recorded" in Tools.inspect_open_post.__doc__

        before = board_rows(db)
        first = inspect(config, "reviewer", asked, asked)
        assert first.keys() == {"observation_id", "message_id", "resolution_seen", "post"}
        assert receipts.OBSERVATION.fullmatch(first["observation_id"])
        assert (first["message_id"], first["resolution_seen"]) == (asked, asked)
        # One call gives the exact question and where its resolution stands.
        assert (first["post"]["message_id"], first["post"]["text"]) == (asked, "Which ferry runs on Sunday?")
        assert first["post"]["resolution"]["state"] == "open"
        # A repeat, a retry and a call naming the conversation find the same observation.
        again = inspect(config, "reviewer", asked, asked, conversation_id=thread)
        assert again["observation_id"] == first["observation_id"]
        other = inspect(config, "assistant", asked, asked)
        assert other["observation_id"] != first["observation_id"] and count(db, "post_inspections") == 2
        # It changes no post, step, delivery, event or stored request.
        assert board_rows(db) == before
        stored = db.execute("SELECT post_id, opening, kind, inspector FROM post_inspections ORDER BY seq")
        kept = [tuple(row) for row in stored]
        assert kept == [(asked, asked, "role", "reviewer"), (asked, asked, "role", "assistant")]
        columns = {row["name"] for row in db.execute("PRAGMA table_info(post_inspections)")}
        assert columns == {"seq", "id", "workspace", "post_id", "opening", "kind", "inspector", "through_seq", "at"}

        # A post the caller cannot read and one that does not exist are refused alike, as an exact read is.
        missing = "msg_" + "0" * 16
        hidden = refused("unknown_message", inspect, config, "outsider", asked, asked)
        absent = refused("unknown_message", inspect, config, "outsider", missing, missing)
        assert hidden.replace(asked, "") == absent.replace(missing, "")
        elsewhere = start(db, config)
        refused("unknown_message", inspect, config, "reviewer", asked, asked, conversation_id=elsewhere)
        # An untracked post and a step that is not the one that leaves the post open get one refusal.
        for post, seen in ((plain, plain), (asked, sibling), (asked, plain), (asked, missing)):
            assert refused("invalid_request", inspect, config, "reviewer", post, seen) == inspections.NOT_OPEN
        for bad in ("", None, 7, [asked]):
            refused("invalid_request", inspect, config, "reviewer", asked, bad)
            refused("invalid_request", inspect, config, "reviewer", bad, asked)
        refused("forbidden", inspect, config, "nobody", asked, asked)
        refused("forbidden", inspect, config, "guest", asked, asked)  # a guest with no binding is nobody
        assert count(db, "post_inspections") == 2

        # Resolved, the post takes no inspection at any step. Reopened, it starts a new round.
        closing = say(db, config, "reviewer", thread, "It runs at nine", reply_to=asked, resolution="resolve")
        for seen in (asked, closing["message_id"]):
            assert refused("invalid_request", inspect, config, "reviewer", asked, seen) == inspections.NOT_OPEN
        # The resolve kept one reading of the host's clock for the round, since someone had inspected it.
        marked = [tuple(row) for row in db.execute("SELECT * FROM post_closes")]
        assert marked == [(asked, asked, closing["message_id"], CLOCK, 100)]
        reopened = say(db, config, "orchestrator", thread, "Not in winter", reply_to=asked, resolution="reopen")
        reopened = reopened["message_id"]
        # A preview from the first round is stale now, and counts in neither round.
        assert refused("invalid_request", inspect, config, "reviewer", asked, asked) == inspections.NOT_OPEN
        assert count(db, "post_inspections") == 2
        fresh = inspect(config, "reviewer", asked, reopened)
        assert fresh["observation_id"] not in (first["observation_id"], other["observation_id"])
        assert fresh["post"]["resolution"]["by"]["message_id"] == reopened

        # A reader whose access ended is refused like any other who cannot read, and what it did before stays.
        conversations.remove(db, config, thread, "assistant", actor="orchestrator")
        refused("unknown_message", inspect, config, "assistant", asked, reopened)
        assert count(db, "post_inspections") == 3

        # The report keeps the first round as it was and counts the new one from zero.
        first_round, second_round = attention.report(db, config, thread, message_id=asked)["rounds"]
        assert (first_round["round"], first_round["state"], first_round["inspectors"]) == (asked, "closed", 2)
        assert (second_round["round"], second_round["state"], second_round["inspectors"]) == (reopened, "open", 1)
        assert first_round["closed_seq"] and second_round["closed_seq"] is None
        # The reviewer replied to the exact question after inspecting. The assistant did not.
        assert groups(first_round) == (2, 1, 0, 1)
        assert first_round["other_or_unknown"]["reasons"] == {"no_run_record": 1}
        assert first_round["first_inspected_at"] <= first_round["latest_inspected_at"]
        listed = {one["message_id"]: one for one in attention.report(db, config, thread)["rounds"]}
        assert listed.keys() == {asked, sibling}
        # The sibling was only ever seen in previews.
        assert groups(listed[sibling]) == (0, 0, 0, 0) and listed[sibling]["first_inspected_at"] is None
        assert listed[sibling]["completed_without_follow_up"] == NOTHING

        # A reopen keeps no reading. Neither does the close of a round nobody inspected, nor any close on a
        # host with no comparable clock. Each of them is taken as it always was.
        unseen = say(db, config, "orchestrator", thread, "Is the kiosk open?", resolution="open")["message_id"]
        say(db, config, "reviewer", thread, "It is", reply_to=unseen, resolution="resolve")
        clock["read"] = None
        inspect(config, "reviewer", sibling, sibling)
        say(db, config, "reviewer", thread, "The 40 does", reply_to=sibling, resolution="resolve")
        assert [one["round"] for one in attention.report(db, config, thread)["rounds"]] == [reopened]
        assert count(db, "post_closes") == 1
    finally:
        db.close()


def test_a_step_its_reader_cannot_see_is_refused_in_the_words_of_any_other_and_names_nothing(tmp_path) -> None:
    board = hidden_board(group_config(tmp_path))
    config = board.config
    # The assistant can read the target. A reply it missed resolved it, and the refusal says nothing of that.
    told = refused("invalid_request", inspect, config, "assistant", board.target, board.target)
    assert told == inspections.NOT_OPEN and not [one for one in board.hidden if one in told]
    for unseen in board.hidden:
        refused("unknown_message", inspect, config, "assistant", unseen, unseen)
        assert refused("invalid_request", inspect, config, "assistant", board.target, unseen) == inspections.NOT_OPEN
    db = connect(config.db_path)
    try:
        batch = attention.rounds(db, config, board.thread, [board.target, board.claim])
        single = attention.report(db, config, board.thread, message_id=board.target)
        assert batch["rounds"] == {board.target: single["rounds"]}
        assert all(mid not in json.dumps(batch) for mid in board.hidden)
        assert count(db, "post_inspections") == 0
    finally:
        db.close()


def test_an_inspector_is_an_alias_or_a_role_and_never_a_name_and_repeats_add_no_weight(tmp_path) -> None:
    config = with_guest(group_config(tmp_path), sees_all=True)
    db = connect(config.db_path)
    try:
        thread = start(db, config)
        asked = say(db, config, "orchestrator", thread, "Which ferry runs on Sunday?", resolution="open")
        asked = asked["message_id"]
        since = inspections.since(db)

        def as_guest(alias_id: str, name: str = "wren") -> str:
            identity = {"alias_id": alias_id, "alias": name, "code": "a41c"}
            return inspections.inspect(db, config, "guest", asked, asked, identity=identity)["observation_id"]

        # Two guests who show the same name are two inspectors. One guest under a new name is still one.
        one, two = as_guest("alias-one"), as_guest("alias-two")
        assert one != two and as_guest("alias-one", "heron") == one
        # A role and an alias are told apart even when the alias's ID spells the role's name.
        named = as_guest("reviewer")
        assert inspect(config, "reviewer", asked, asked)["observation_id"] not in (one, two, named)
        assert count(db, "post_inspections") == 4

        # Many calls at once, from the same readers, add nothing.
        def call(number: int) -> tuple[str, str]:
            role = ("reviewer", "assistant", "orchestrator")[number % 3]
            return (role, inspect(config, role, asked, asked)["observation_id"])

        with ThreadPoolExecutor(8) as pool:
            served = set(pool.map(call, range(24)))
        assert len(served) == 3 and count(db, "post_inspections") == 6
    finally:
        db.close()
    # A restart keeps each observation and the time this database began to observe.
    db = connect(config.db_path)
    try:
        assert as_guest("alias-two") == two and count(db, "post_inspections") == 6
        assert inspections.since(db) == since
        [found] = attention.report(db, config, thread)["rounds"]
        assert groups(found) == (6, 0, 0, 6) and not found["opened_before_window"]
        # The report names no inspector.
        assert not any(word in json.dumps(found) for word in ("alias-one", "alias-two", "wren", "heron", "obs_"))
    finally:
        db.close()


@pytest.mark.parametrize("store", ["fresh", "upgraded"])
def test_the_report_pages_stably_reads_only_and_does_bounded_work_beside_unrelated_history(
    tmp_path, capsys, store
) -> None:
    config = group_config(tmp_path, max_messages_per_hour=1000)
    config.data_dir.mkdir(mode=0o700)
    if store == "upgraded":
        raw = sqlite3.connect(config.db_path)
        raw.executescript((TESTS / "fixtures" / "schema_v29.sql").read_text())
        raw.close()
        config.db_path.chmod(0o600)
    db = connect(config.db_path)
    try:
        thread = start(db, config)
        questions = [
            say(db, config, "orchestrator", thread, f"Synthetic question {number}", resolution="open")["message_id"]
            for number in range(5)
        ]
        inspect(config, "reviewer", questions[1], questions[1])
        say(db, config, "reviewer", thread, "An answer", reply_to=questions[1])
        inspect(config, "assistant", questions[3], questions[3])

        def page(**options: Any) -> dict[str, Any]:
            return attention.report(db, config, thread, limit=2, **options)

        first = page()
        head = db.execute("SELECT last_seq FROM conversations WHERE id = ?", (thread,)).fetchone()[0]
        assert first["snapshot"] == {"through_seq": head, "observations_through": 2}
        assert first["observation_window"]["since"] == inspections.since(db)
        assert first["scope"]["zero"] == attention.ZERO and first["run_coverage"] == {"records": []}
        assert [one["message_id"] for one in first["rounds"]] == questions[:2]
        # What happens after the first page is not in the pages that follow it.
        inspect(config, "assistant", questions[2], questions[2])
        later = say(db, config, "orchestrator", thread, "A later question", resolution="open")["message_id"]
        say(db, config, "reviewer", thread, "Settled", reply_to=questions[4], resolution="resolve")
        second = page(cursor=first["page"]["next_cursor"])
        third = page(cursor=second["page"]["next_cursor"])
        assert second["snapshot"] == third["snapshot"] == first["snapshot"]
        walked = [*first["rounds"], *second["rounds"], *third["rounds"]]
        assert [one["message_id"] for one in walked] == questions and third["page"]["next_cursor"] is None
        assert [groups(one) for one in walked] == [(0, 0, 0, 0), (1, 1, 0, 0), (0, 0, 0, 0), (1, 0, 0, 1), (0, 0, 0, 0)]
        assert all(one["state"] == "open" for one in walked)
        # A fresh read is at the new head: the later question is in, the settled one is out.
        fresh = attention.report(db, config, thread)
        assert [one["message_id"] for one in fresh["rounds"]] == [*questions[:4], later]
        assert groups(fresh["rounds"][2]) == (1, 0, 0, 1)
        # A cursor is good only for the question it was made for, and a changed one is refused in fixed words.
        cursor = first["page"]["next_cursor"]
        at, kept, place, seal = cursor.split(".")
        for bad in (
            "",
            "0",
            cursor + ".1",
            f"{int(at) + 99}.{kept}.{place}.{seal}",
            f"{at}.{int(kept) + 99}.{place}.{seal}",
            f"{at}.{kept}.{place}.{'0' * 64}",
            f"{at}.{kept}.{questions[0]}.{seal}",
            f"{at}.{kept}.7.{seal}",
        ):
            assert refused("invalid_request", page, cursor=bad) == attention.RESTART
        assert refused("invalid_request", page, cursor=cursor, message_id=questions[0]) == attention.RESTART
        assert refused("invalid_request", page, cursor=cursor, records=[str(tmp_path / "gone")]) == attention.RESTART
        for bad in (0, 51, True, "2"):
            refused("invalid_request", attention.report, db, config, thread, limit=bad)
        refused("invalid_request", attention.report, db, config, thread, records=["/a", "/a"])
        refused("invalid_request", attention.report, db, config, "the first thread")
        refused("unknown_conversation", attention.report, db, config, "conv_" + "0" * 16)
        plain = say(db, config, "orchestrator", thread, "Untracked")["message_id"]
        refused("unknown_message", attention.report, db, config, thread, message_id=plain)
        # A record that cannot be read is a stated gap by its place in the list, and its path is not printed.
        gone = attention.report(db, config, thread, records=[str(tmp_path / "gone")])
        assert gone["run_coverage"]["records"] == [{"record": 1, "state": "unreadable", "gap": "unreadable_record"}]
        assert str(tmp_path) not in json.dumps(gone)

        # Unrelated history adds no work to a page, on a fresh store and on an upgraded one.
        def read() -> Any:
            return attention.report(db, config, thread, limit=2)

        steps = steps_taken(db, read)
        busy = start(db, config)
        for number in range(60):
            say(db, config, "reviewer", busy, f"unrelated {number}")
            say(db, config, "reviewer", thread, f"chatter {number}")
        assert steps_taken(db, read) - steps <= 40

        # The owner's command gives the same report and writes nothing, the WAL included.
        observed, expected = count(db, "post_inspections"), read()["rounds"]
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        path = config_file(config, tmp_path)
        before = files_digest(config.data_dir)
        command = ("--config", str(path), "index", "open-post-attention", "--conversation", thread)
        code, printed = run(capsys, *command, "--limit", "2")
        assert code == 0 and printed["rounds"] == expected
        code, following = run(capsys, *command, "--limit", "2", "--cursor", printed["page"]["next_cursor"])
        assert code == 0 and [one["message_id"] for one in following["rounds"]] == questions[2:4]
        code, looked = run(capsys, *command, "--message-id", questions[4])
        assert code == 0 and [one["state"] for one in looked["rounds"]] == ["closed"]
        assert run(capsys, *command, "--cursor", "stale")[0] == 1
        assert files_digest(config.data_dir) == before and count(db, "post_inspections") == observed
    finally:
        db.close()


def test_a_page_that_finds_no_open_question_still_says_to_go_on_and_the_walk_meets_each_one_once(
    tmp_path, monkeypatch
) -> None:
    config = group_config(tmp_path, max_messages_per_hour=1000)
    db = connect(config.db_path)
    try:
        thread = start(db, config)
        questions = [
            say(db, config, "orchestrator", thread, f"Synthetic question {number}", resolution="open")["message_id"]
            for number in range(7)
        ]
        for settled in questions[:4]:
            say(db, config, "reviewer", thread, "Settled", reply_to=settled, resolution="resolve")
        inspect(config, "reviewer", questions[5], questions[5])
        # One page looks at a bounded run of tracked posts, open or closed. Here that is two.
        monkeypatch.setattr(inspections, "SCAN", 2)
        pages = [attention.report(db, config, thread, limit=5)]
        while pages[-1]["page"]["next_cursor"] is not None:
            assert len(pages) < 10
            if len(pages) == 2:  # a question opened during the walk is in no page of this snapshot
                say(db, config, "orchestrator", thread, "A later question", resolution="open")
            pages.append(attention.report(db, config, thread, limit=5, cursor=pages[-1]["page"]["next_cursor"]))
        # The first two pages hold only resolved posts. An empty page with a cursor is not the end.
        assert [len(one["rounds"]) for one in pages] == [0, 0, 2, 1]
        walked = [one for each in pages for one in each["rounds"]]
        assert [one["message_id"] for one in walked] == questions[4:]
        assert [one["inspectors"] for one in walked] == [0, 1, 0]
        assert all(one["snapshot"] == pages[0]["snapshot"] for one in pages)

        # Only the first page that exists gives the caller a snapshot to check, even if that page is empty.
        original = inspections.page
        seen = []

        def observed(*args, **kwargs):
            result = original(*args, **kwargs)
            seen.append(kwargs.get("message_id"))
            return result

        monkeypatch.setattr(inspections, "page", observed)
        missing = "msg_" + "0" * 16
        unknown = attention.rounds(db, config, thread, [missing], verify_snapshot=seen.append)
        assert unknown["run_coverage"] is None and seen == []
        first, second = questions[:2]
        batch = attention.rounds(db, config, thread, [missing, first, second], verify_snapshot=seen.append)
        assert seen == [first, batch["snapshot"], second]
        seen.clear()
        empty = attention.rounds(db, config, thread, [], verify_snapshot=seen.append)
        assert seen == [None, empty["snapshot"]]

        # The question added during the walk made its snapshot stale. Stop before judging or reading further.
        def verify(snapshot):
            if snapshot != pages[0]["snapshot"]:
                raise ValueError("attention snapshot changed")

        seen.clear()
        with monkeypatch.context() as checking:
            checking.setattr(attention, "_round", lambda *_: pytest.fail("judged a stale round"))
            with pytest.raises(ValueError, match="attention snapshot changed"):
                attention.rounds(db, config, thread, [missing, first, second], verify_snapshot=verify)
        assert seen == [first]

        # Reading the host cannot mix a newly readable run into an existing decision.
        gone = tmp_path / "gone"
        shared = Readings()
        batch = attention.rounds(db, config, thread, [], records=[gone], readings=shared)
        assert batch["rounds"] == {} and batch["run_coverage"]["records"][0]["gap"] == "unreadable_record"

        def changed(*args, **kwargs):
            if not gone.exists():
                recorder, log = started_run(gone)
                log.close()
                recorder.close()
            return original(*args, **kwargs)

        monkeypatch.setattr(inspections, "page", changed)
        with pytest.raises(InvalidRequest, match="a record changed"):
            attention.rounds(db, config, thread, questions, records=[gone], readings=shared)
        with pytest.raises(InvalidRequest, match="a record changed"):
            attention.rounds(db, config, thread, questions, records=[gone], readings=shared)
    finally:
        db.close()


# The seat's bridge and its record ---------------------------------------------------------------------------


def receipt(arguments: dict) -> dict:
    """The host's answer to a recorded inspection, with the question as it stands open at its first opening."""
    post = {"message_id": arguments["message_id"], "conversation_id": "conv_" + "a" * 16, "seq": 4}
    post |= {"text": "synthetic question", "resolution": {"state": "open"}}
    return {
        "observation_id": "obs_" + "5" * 32,
        "message_id": arguments["message_id"],
        "resolution_seen": arguments["resolution_seen"],
        "post": post,
    }


def test_a_bridge_passes_on_only_the_hosts_receipt_and_an_ordinary_read_never_stands_in_for_one(
    monkeypatch, tmp_path
) -> None:
    fake_clock(monkeypatch)
    recorder, log = started_run(tmp_path / "run")
    asked = {"message_id": ASKED, "resolution_seen": ASKED, "token": "the-binding"}

    def call(host: RecordedHost, recorded: Any = log) -> Any:
        return anyio.run(bridge.inspect, host, recorded, asked, ("the-binding",))

    # An older host, or anything between, that serves the post without a receipt is no inspection.
    substitutes = (
        lambda arguments: {"message_id": ASKED, "text": "synthetic question"},
        lambda arguments: {**receipt(arguments), "extra": 1},
        lambda arguments: {**receipt(arguments), "observation_id": "obs_1"},
        lambda arguments: {**receipt(arguments), "message_id": NEW, "post": {"message_id": NEW}},
        lambda arguments: {**receipt(arguments), "resolution_seen": NEW},
        lambda arguments: {**receipt(arguments), "post": "synthetic question"},
        lambda arguments: {**receipt(arguments), "post": {"message_id": ASKED, "text": "synthetic question"}},
        lambda arguments: {
            **receipt(arguments),
            "post": receipt(arguments)["post"] | {"resolution": {"state": "resolved"}},
        },
        lambda arguments: {**receipt(arguments), "post": receipt(arguments)["post"] | {"conversation_id": None}},
        lambda arguments: {"error": "invalid_request", "post": {"message_id": ASKED}},
        lambda arguments: [receipt(arguments)],
    )
    for answer in substitutes:
        told = call(RecordedHost(answer))
        assert told.is_error and told.content[0].text == bridge.NOT_RECORDED
    assert call(RecordedHost(receipt, is_error=True)).content[0].text == bridge.NOT_RECORDED
    # A lost reply may have left an observation, and the seat is told so in fixed words with no credential.
    lost = call(RecordedHost())
    assert lost.is_error and lost.content[0].text == bridge.INSPECTION_LOST
    # The host's own refusal is passed on as given.
    refusal = {"error": "invalid_request", "detail": inspections.NOT_OPEN}
    assert call(RecordedHost(lambda arguments: refusal)).structured_content == {"result": refusal}
    assert "inspections" not in receipts.inspect(tmp_path / "run")["seats"][0]

    # The receipt is passed on whole and saved once for its observation, with nothing of the post.
    for _ in range(2):
        served = call(RecordedHost(receipt))
        assert not served.is_error and served.structured_content["result"]["post"]["text"] == "synthetic question"
    assert not call(RecordedHost(receipt), None).is_error  # an unrecorded run passes it on the same
    # A write the bridge itself refused is one line that holds nothing of the call. A refused read is none.
    bridge.note_blocked(log, "send_message")
    bridge.note_blocked(log, "submit_result")
    bridge.note_blocked(log, "get_message")
    bridge.note_blocked(None, "send_message")
    log.close()
    for seat in (1, 2):
        recorder.settle(seat, False)
        assert recorder.outcome(seat, {"outcome": "completed", "seconds": 1.0})
    assert recorder.note("finished")
    recorder.close()
    saved = receipts.inspect(tmp_path / "run")
    one, two = saved["seats"]
    assert (saved["run"]["state"], one["send_log"], one["sends"]) == ("finished", "complete", [])
    # Beside the receipt is a digest of the alias the launcher gave this seat, and never the alias ID itself.
    kept_as = {"observation": "obs_" + "5" * 32, "message_id": ASKED, "opening": ASKED}
    kept_as["inspector"] = receipts.inspector_digest("synthetic-alias-id")
    assert one["inspections"] == [kept_as]
    assert one["blocked_writes"] == 2 and not {"inspections", "blocked_writes", "settled"} & two.keys()
    # Only the log that holds an inspection is closed with the launcher's clock reading. The other closes as before.
    assert one["settled"] == {"clock": CLOCK, "ticks": 100}
    closing = [json.loads((tmp_path / "run" / f"sends-{seat}.jsonl").read_text().splitlines()[-1]) for seat in (1, 2)]
    assert [sorted(line.keys() - {"at", "run"}) for line in closing] == [
        ["clock", "event", "notes", "seat", "sends", "ticks"],
        ["event", "seat", "sends"],
    ]
    kept = b"".join(path.read_bytes() for path in (tmp_path / "run").iterdir())
    assert not [word for word in (b"synthetic question", b"the-binding", b"synthetic-alias-id") if word in kept]


def test_a_selection_is_the_supervisors_own_word_and_is_sealed_apart_from_a_policy_revision(tmp_path) -> None:
    bound = {"seat": 1, "assignment_id": "pick", "assignment_version": 1, "targets": []}
    # A policy revision spelled like a selection is still a policy revision, in the line and in its digest.
    digests = {
        receipts.binding_digest(one)
        for one in (
            bound,
            {**bound, "selection": "choice"},
            {**bound, "selection": "assigned"},
            {**bound, "policy_revision": "choice"},
            {**bound, "policy_revision": "choice", "selection": "choice"},
            {**bound, "policy_revision": "assigned", "selection": "choice"},
        )
    }
    assert len(digests) == 6
    plain = {name: value for name, value in bound.items() if name != "seat"}
    work = [{**plain, "policy_revision": "choice"}, {**plain, "selection": "assigned"}, dict(plain)]
    recorder = receipts.create(tmp_path / "run", agents=3, work=work, **test_swarm.PLAN)
    recorder.close()
    first, second, third = receipts.inspect(tmp_path / "run")["seats"]
    assert (first["policy_revision"], "selection" in first) == ("choice", False)
    assert (second["selection"], "policy_revision" in second) == ("assigned", False)
    assert not {"selection", "policy_revision"} & third.keys()
    assert [seat.get("selection") for seat in receipts.summary(tmp_path / "run")["seats"]] == [None, "assigned", None]
    # A line whose selection was changed afterwards no longer has its seat's digest, and proves nothing.
    log = tmp_path / "run" / receipts.RUN_LOG
    log.write_text(log.read_text().replace('"selection":"assigned"', '"selection":"choice"'))
    damaged = receipts.inspect(tmp_path / "run")
    assert damaged["run"]["state"] == "damaged" and "selection" not in damaged["seats"][1]
    assert not receipts.FIELDS["selection"]("unknown") and not receipts.FIELDS["selection"](True)

    # Only the launch adapter declares it, and only in one of the two words.
    task = (assignments.Assignment("pick", 1, "synthetic task", ()),)
    for word in ("choice", "assigned", None):
        [made] = adapter.seats(Gives({"pick": Seat(selection=word)}), "0a1b2c3d", "north", task)
        assert made.identity() == ({} if word is None else {"selection": word})
    for bad in ("unknown", "Choice", "", 1, ("choice",)):
        with pytest.raises(InvalidRequest):
            adapter.seats(Gives({"pick": Seat(selection=bad)}), "0a1b2c3d", "north", task)

    # A policy offers the recorded tool only by name, and then holds it to its conversation and posts.
    thread = "conv_" + "a" * 16
    assert not Policy("rules-open").offers(policy.INSPECT) and Policy("rules-open").offers("get_message")
    assert not Policy("rules-1", tools=["get_message", "send_message"]).offers(policy.INSPECT)
    named = Policy("rules-2", tools=[policy.INSPECT], conversation=thread, messages=[ASKED])
    text = {"type": "string"}
    hosted = {
        "type": "object",
        "properties": dict.fromkeys(("message_id", "resolution_seen", "conversation_id", "token"), text),
        "required": ["message_id", "resolution_seen"],
    }
    shown = named.schema(policy.INSPECT, hosted)
    assert shown["properties"].keys() == {"message_id", "resolution_seen", "conversation_id"}
    assert shown["properties"]["message_id"]["enum"] == [ASKED]
    assert shown["properties"]["conversation_id"]["enum"] == [thread]
    assert shown["required"] == ["message_id", "resolution_seen"]
    asked = {"message_id": ASKED, "resolution_seen": ASKED}
    assert named.call(policy.INSPECT, asked, hosted) == {**asked, "conversation_id": thread}
    for outside in (
        {**asked, "message_id": NEW},
        {**asked, "conversation_id": "conv_" + "b" * 16},
        {**asked, "token": "a guess"},
        {"message_id": ASKED},
        None,
    ):
        with pytest.raises(policy.Refused):
            named.call(policy.INSPECT, outside, hosted)
    with pytest.raises(policy.Refused):
        Policy("rules-open").call(policy.INSPECT, asked, hosted)


# Recorded launches ------------------------------------------------------------------------------------------


class Gives(LaunchAdapter):
    """A supervisor that gives each assignment the seat it planned for it."""

    def __init__(self, seats: dict[str, Seat]) -> None:
        self.seats = seats

    def seat(self, plan: SeatPlan) -> Seat:
        return self.seats[plan.assignment.id]


class Lingers(Probe):
    """The same client, which makes its calls and then never returns."""

    def turn(self, prepared: str, model: str, prompt: str, mcp_server: list[str]) -> Turn:
        made = super().turn(prepared, model, prompt, mcp_server)
        script = PROBE.replace('print("ok")', "import time\ntime.sleep(3600)")
        return Turn([*made.argv[:2], script, *made.argv[3:]], made.env, made.stdin)


def test_four_inspectors_of_one_question_are_a_responder_two_quiet_turns_and_an_unknown(
    workspace, monkeypatch, tmp_path
) -> None:
    clock = fake_clock(monkeypatch)  # every seat's turn here is over at 100
    north = workspace("north", max_claims_per_credential_per_hour=40)  # room for every seat of this scenario
    thread = board_thread(north)
    other = as_role(north, "planner", "create_conversation", title="Elsewhere", participants=["planner", "worker"])
    other = other["conversation_id"]

    def planner(text: str, **fields: Any) -> str:
        return as_role(north, "planner", "send_message", conversation_id=thread, text=text, **fields)["message_id"]

    asked, second, sibling = (
        planner(text, resolution="open")
        for text in ("Which ferry runs on Sunday?", "Which bus meets it?", "Is the kiosk open?")
    )

    def report(*records: Path, **options: Any) -> dict[str, Any]:
        with connection(north.config.db_path, read_only=True) as db:
            return attention.report(db, north.config, thread, records=[str(one) for one in records], **options)

    def rounds(*records: Path, **options: Any) -> dict[str, dict[str, Any]]:
        return {one["message_id"]: one for one in report(*records, **options)["rounds"]}

    def compare_batch(paths, questions, submission=None):
        expected = {mid: report(*paths, message_id=mid, submission=submission) for mid in questions}
        original = receipts.inspect
        read = []

        def counted(path):
            read.append(path)
            return original(path)

        with connection(north.config.db_path, read_only=True) as db, monkeypatch.context() as patch:
            patch.setattr(receipts, "inspect", counted)
            shared = Readings()
            batch = attention.rounds(
                db, north.config, thread, questions, records=paths, readings=shared, submission=submission
            )
            assert read == list(paths)  # one parse per distinct record for the entire walk
            for mid, single in expected.items():
                assert batch["rounds"][mid] == single["rounds"]
                assert batch["run_coverage"] == single["run_coverage"]
                assert batch["snapshot"] == single["snapshot"]
                assert batch.get("eligibility") == single.get("eligibility")

    def observed() -> int:
        with connection(north.config.db_path, read_only=True) as db:
            return db.execute("SELECT COUNT(*) FROM post_inspections").fetchone()[0]

    # A browses first. Lists, history, search, the feed and exact reads count nothing, for any question.
    reader = as_role(north, "guest", "claim_alias", name="reader-a", passphrase=secrets.token_urlsafe(32))

    def as_reader(tool: str, **arguments: Any) -> Any:
        return as_role(north, "guest", tool, token=reader["binding_token"], **arguments)

    previews = as_role(north, "guest", "list_open_posts", conversation_id=thread)["posts"]
    assert {one["message_id"] for one in previews} == {asked, second, sibling}
    as_role(north, "guest", "read_history", conversation_id=thread)
    as_role(north, "guest", "search", query="ferry")
    as_reader("read_for_you")
    for question in (asked, second, sibling):
        as_role(north, "guest", "get_message", message_id=question)
    assert observed() == 0 and [groups(one) for one in rounds().values()] == [(0, 0, 0, 0)] * 3

    # A inspects twice and replies twice. An unbound guest, and a login without a binding, inspect nothing.
    with pytest.raises(BatonError) as unbound:
        as_role(north, "guest", "inspect_open_post", message_id=asked, resolution_seen=asked)
    assert unbound.value.code == "forbidden" and observed() == 0
    first = as_reader("inspect_open_post", message_id=asked, resolution_seen=asked)
    assert first["post"]["text"] == "Which ferry runs on Sunday?"
    again = as_reader("inspect_open_post", message_id=asked, resolution_seen=asked)
    assert again["observation_id"] == first["observation_id"]
    for text in ("It ran last Sunday", "And the one before"):
        as_reader("send_message", conversation_id=thread, text=text, reply_to=asked)
    assert observed() == 1

    def launch(
        name: str, seats: dict[str, Seat], calls: dict[str, dict], work: list[dict], client: Any = Probe, **more
    ):
        probe, record = client(tmp_path / f"notes-{name}", calls), tmp_path / f"record-{name}"
        made = launcher.launch(
            north.base,
            north.tokens["guest"],
            workspace="north",
            provider="probe",
            client=probe,
            model=f"model-{name}",
            assignments=assignments_file(tmp_path / f"{name}.json", "north", *work),
            goal="synthetic goal",
            record=str(record),
            adapter=Gives(seats),
            **more,
        )
        return made, probe, record

    def looks(question: str, **more: Any) -> tuple[str, dict]:
        return "inspect_open_post", {"message_id": question, "resolution_seen": question, **more}

    def submits(kind: str) -> tuple[str, dict]:
        return "submit_result", {"result": json.dumps({"version": 1, "kind": kind, "reason": "synthetic reason"})}

    choosing = ["whoami", "list_open_posts", "inspect_open_post", "send_message"]
    picks = Policy("pick-1", tools=choosing, conversation=thread)

    # B has its choice of the open questions, inspects one and finishes without a word.
    chose, chosen, record_b = launch(
        "b",
        {"pick": Seat(policy=picks, selection="choice")},
        {"1": {"browse": ("list_open_posts", {}), "look": looks(asked)}},
        [{"id": "pick", "version": 1, "task": "Pick an open question"}],
    )
    [seat_b] = chose["seats"]
    assert (seat_b["outcome"], seat_b["selection"]) == ("completed", "choice")
    note = chosen.note(seat_b["alias"])
    # The seat is shown the recorded tool held to its thread, and gets the question with its receipt.
    assert note["tools"]["inspect_open_post"]["properties"].keys() == {
        "conversation_id",
        "message_id",
        "resolution_seen",
    }
    assert note["tools"]["inspect_open_post"]["properties"]["conversation_id"]["enum"] == [thread]
    assert note["answers"]["look"]["post"]["text"] == "Which ferry runs on Sunday?"

    # D was given the question. E, F, G and H look at the second one. E is refused two writes by its own
    # bridge, F and G each submit their form's explicit result, and H has no declared selection.
    form = ResultForm("ferry-note", 1, {"runs": {"type": "boolean"}})
    reads = ["whoami", "get_message", "inspect_open_post"]
    formed = Policy("form-1", tools=reads, conversation=thread, messages=[second])
    seats = {
        "given": Seat(
            policy=Policy("given-1", tools=choosing, conversation=thread, messages=[asked]), selection="assigned"
        ),
        "blocked": Seat(
            policy=Policy("pick-2", tools=choosing, conversation=thread, parents=[second]), selection="choice"
        ),
        "none": Seat(policy=formed, form=form, selection="assigned"),
        "contested": Seat(policy=formed, form=form, selection="choice"),
        "free": Seat(),
    }
    outside = {"conversation_id": other, "text": "synthetic outside post", "reply_to": second}
    calls = {
        "1": {"look": looks(asked)},
        "2": {
            "look": looks(second),
            "elsewhere": ("send_message", outside),
            "hidden tool": ("create_conversation", {"title": "From a seat", "topic": "restaurants"}),
        },
        "3": {"look": looks(second), "result": submits("none")},
        "4": {"look": looks(second), "result": submits("contested")},
        "5": {"look": looks(second, conversation_id=thread)},
    }
    work = [{"id": name, "version": 1, "task": f"Synthetic task {name}"} for name in seats]
    work[0]["targets"] = [asked]
    work[2]["targets"] = work[3]["targets"] = [second]
    rest, probed, record_rest = launch("rest", seats, calls, work)
    assert rest["completed"] == 5 and rest["record"]["saved"]
    assert [seat.get("selection") for seat in rest["seats"]] == ["assigned", "choice", "assigned", "choice", None]
    notes = [probed.note(seat["alias"]) for seat in rest["seats"]]
    assert all("observation_id" in one["answers"]["look"] for one in notes)
    assert "is_error" in notes[1]["answers"]["elsewhere"] and "is_error" in notes[1]["answers"]["hidden tool"]
    assert notes[2]["answers"]["result"]["created"] and notes[3]["answers"]["result"]["created"]
    # A seat with no policy is offered the tool because the host offers it. No formed seat gained a writer.
    assert "inspect_open_post" in notes[4]["tools"] and set(notes[2]["tools"]) == {*reads, "submit_result"}
    saved = receipts.inspect(record_rest)["seats"]
    assert [len(seat.get("inspections", ())) for seat in saved] == [1, 1, 1, 1, 1]
    assert [seat.get("blocked_writes") for seat in saved] == [None, 2, None, None, None]
    assert saved[0]["inspections"][0]["observation"] == notes[0]["answers"]["look"]["observation_id"]

    # C inspects and then outlives its deadline, scaled generously from B's whole turn so its one call lands.
    late, _, record_c = launch(
        "c",
        {"late": Seat(policy=picks, selection="choice")},
        {"1": {"look": looks(asked)}},
        [{"id": "late", "version": 1, "task": "Pick an open question"}],
        client=Lingers,
        timeout=3 * seat_b["seconds"] + 5,
    )
    assert late["seats"][0]["outcome"] == "timed_out"
    assert len(receipts.inspect(record_c)["seats"][0].get("inspections", ())) == 1

    records = (record_b, record_rest, record_c)
    count_before = observed()
    assert count_before == 8  # A, B, the five seats of the second launch and C
    whole = report(*records)
    found = {one["message_id"]: one for one in whole["rounds"]}
    assert list(found) == [asked, second, sibling]
    one, two, three = found[asked], found[second], found[sibling]
    # Of four inspectors, A replied, B and D completed without a follow-up, and C's timeout proves nothing.
    assert groups(one) == (4, 1, 2, 1)
    assert one["completed_without_follow_up"] == {**NOTHING, "total": 2, "silent": 2}
    assert one["other_or_unknown"] == {"total": 1, "reasons": {"timed_out": 1}}
    # Only B, who chose and then completed in silence, is a possible pass.
    assert one["possible_passes"] == 1 and one["run_coverage"] == {"verified": 3, "unverified": 1}
    # The round is open, so no order is in question, and B's record holds the launcher's reading for later.
    assert passes(one) == (1, 0, 0) and passes(two) == (0, 0, 0)
    assert receipts.inspect(record_b)["seats"][0]["settled"] == {"clock": CLOCK, "ticks": 100}
    # B's bridge saved that a reply to this question was open to it, from the tools and targets it really held.
    assert receipts.inspect(record_b)["seats"][0]["inspections"][0]["reply_path"] == "allowed"
    assert routes(one) == (0, 0, 1)  # so B is the one eligible turn, and the one possible pass is out of it
    assert one["by_selection"] == {
        "choice": split(2, quiet=1, other=1),
        "assigned": split(1, quiet=1),
        "unknown": split(1, 1),
    }
    # B chose and D was assigned, on two models. Both completed in silence. Only B's model has a possible pass.
    assert one["by_model"] == {
        "model-b": weighed(1, quiet=1, passes=1, eligible=1),
        "model-c": weighed(1, other=1),
        "model-rest": weighed(1, quiet=1),
    }
    # A is tied to no record, so no model is named for it, whatever a model may be called. Its reply is
    # credited all the same, and is in no count of eligible turns.
    assert one["model_unverified"] == weighed(1, 1) and two["model_unverified"] == weighed(0)
    assert one["first_inspected_at"] < one["latest_inspected_at"] and not one["opened_before_window"]
    # On the second question an abstention and a contest are told from silence, and a seat whose own bridge
    # refused it a write is no evidence that it chose to say nothing.
    assert groups(two) == (4, 0, 3, 1)
    assert two["completed_without_follow_up"] == {"total": 3, "silent": 1, "abstained": 1, "contested": 1}
    assert two["other_or_unknown"] == {"total": 1, "reasons": {"write_refused": 1}}
    # Its one silent turn had no declared selection, so nothing there is a possible pass.
    assert two["possible_passes"] == 0 and sum(two[name] for name in attention.PASSES) == 0
    # G chose, and when it inspected its form could still post a result about this question, its one target.
    # Its bridge saved that. So its explicit result is the one eligible turn here, and it is no possible pass.
    assert saved[3]["inspections"][0]["reply_path"] == "allowed"
    assert routes(two) == (0, 0, 1)
    assert two["by_model"] == {"model-rest": weighed(4, quiet=3, other=1, eligible=1)}
    assert two["by_selection"] == {
        "choice": split(2, quiet=1, other=1),
        "assigned": split(1, quiet=1),
        "unknown": split(1, quiet=1),
    }
    # The sibling was seen only in previews.
    assert groups(three) == (0, 0, 0, 0) and three["possible_passes"] == 0
    assert (three["by_model"], three["model_unverified"]) == ({}, weighed(0))
    assert whole["workspace"] == "north" and whole["page"]["next_cursor"] is None
    covered = whole["run_coverage"]["records"]
    assert [(run["state"], run["inspecting_seats"], run["gap"]) for run in covered] == [
        ("finished", 1, None),
        ("finished", 5, None),
        ("finished", 1, None),
    ]

    # Without B's record its inspection still counts, and nothing is left to call a possible pass.
    without = rounds(record_rest, record_c)[asked]
    assert groups(without) == (4, 1, 1, 2) and without["possible_passes"] == 0
    assert without["other_or_unknown"]["reasons"] == {"no_inspection_receipt": 1, "timed_out": 1}
    bare = rounds()[asked]
    assert groups(bare) == (4, 1, 0, 3) and bare["other_or_unknown"]["reasons"] == {"no_run_record": 3}
    assert (bare["by_model"], bare["model_unverified"]) == ({}, weighed(4, 1, other=3))
    # A record from before the bridge saved a route still proves B's completed, silent turn. It proves no way
    # to answer, so the turn is counted apart and is no possible pass.
    legacy = Path(shutil.copytree(record_b, tmp_path / "legacy"))
    lines = [json.loads(line) for line in (legacy / "sends-1.jsonl").read_text().splitlines()]
    assert [line.pop("reply_path", None) for line in lines if line["event"] == "inspected"] == ["allowed"]
    (legacy / "sends-1.jsonl").write_text("".join(json.dumps(line, separators=(",", ":")) + "\n" for line in lines))
    assert "reply_path" not in receipts.inspect(legacy)["seats"][0]["inspections"][0]
    unproven = rounds(legacy, record_rest, record_c)[asked]
    assert groups(unproven) == (4, 1, 2, 1) and unproven["completed_without_follow_up"]["silent"] == 2
    assert (passes(unproven), routes(unproven)) == ((0, 0, 0), (1, 0, 0))
    assert unproven["by_model"]["model-b"] == weighed(1, quiet=1)
    # Two records that both claim one observation tie it to neither.
    copied = Path(shutil.copytree(record_b, tmp_path / "copied"))
    twice = rounds(record_b, copied, record_rest, record_c)[asked]
    assert twice["possible_passes"] == 0 and twice["other_or_unknown"]["reasons"] == {
        "ambiguous_record": 1,
        "timed_out": 1,
    }
    # A damaged record is a stated gap, and what it holds is no negative evidence.
    torn = Path(shutil.copytree(record_b, tmp_path / "torn"))
    with (torn / receipts.RUN_LOG).open("a") as log:
        log.write("not a line of this record\n")
    damaged = report(torn, record_rest, record_c)
    assert damaged["run_coverage"]["records"][0]["gap"] == "damaged_record"
    [hurt] = [one for one in damaged["rounds"] if one["message_id"] == asked]
    assert hurt["possible_passes"] == 0 and hurt["other_or_unknown"]["reasons"] == {"damaged_record": 1, "timed_out": 1}
    # A record of another workspace proves nothing about this one.
    foreign = Path(shutil.copytree(record_b, tmp_path / "foreign"))
    plan = (foreign / receipts.RUN_LOG).read_text().replace('"workspace":"north"', '"workspace":"south"', 1)
    (foreign / receipts.RUN_LOG).write_text(plan)
    elsewhere = report(foreign, record_rest, record_c)
    assert elsewhere["run_coverage"]["records"][0]["gap"] == "another_workspace"
    assert rounds(foreign, record_rest, record_c)[asked]["possible_passes"] == 0
    for paths in (records, (record_b, copied, record_rest), (foreign, record_rest), (torn, tmp_path / "missing")):
        compare_batch(paths, [asked, second, sibling], submission={})

    # The report names no inspector, alias, text or path, and reading it observed nothing.
    printed = json.dumps([whole, without, damaged, elsewhere])
    private = [reader["alias_id"], "reader-a", "swarm-", "ferry", "synthetic reason", str(tmp_path), "obs_"]
    assert not [word for word in private if word in printed]
    assert observed() == count_before
    # Ordinary board reads say nothing of who inspected.
    shown = [
        as_role(north, "planner", "get_message", message_id=asked),
        as_role(north, "guest", "list_open_posts", conversation_id=thread),
        as_role(north, "planner", "read_history", conversation_id=thread),
    ]
    assert "obs_" not in json.dumps(shown) and "inspector" not in json.dumps(shown)

    # A coordinator looks for questions to revisit by reading the groups. Nothing here sets a threshold.
    untouched = [one["message_id"] for one in whole["rounds"] if not one["inspectors"]]
    unanswered = [one["message_id"] for one in whole["rounds"] if one["inspectors"] and not one["linked_responders"]]
    assert (untouched, unanswered) == ([sibling], [second])

    # Resolved, the question leaves the list and its round is still found by its ID, counted as it was.
    # The planner closes it at 50 on the same clock, so while B's turn, over at 100, was still running.
    clock["read"] = (CLOCK, 50)
    planner("It runs at nine", reply_to=asked, resolution="resolve")
    assert asked not in rounds(*records)

    def closed_round(*read: Any) -> dict[str, Any]:
        """The first round, after the host's reading of its close is set to `read`. `None` removes the reading."""
        db = sqlite3.connect(north.config.db_path)
        with db:
            if read == (None,):
                db.execute("DELETE FROM post_closes WHERE post_id = ? AND opening = ?", (asked, asked))
            elif read:
                db.execute(
                    "UPDATE post_closes SET clock = ?, ticks = ? WHERE post_id = ? AND opening = ?",
                    (*read, asked, asked),
                )
        db.close()
        return report(*records, message_id=asked)["rounds"][0]

    closed = closed_round()
    assert (closed["state"], closed["round"], groups(closed)) == ("closed", asked, (4, 1, 2, 1))
    # B's one inspection and its completed, silent turn are still counted. It is only no possible pass now:
    # the question was settled before its turn was over.
    assert closed["completed_without_follow_up"] == {**NOTHING, "total": 2, "silent": 2}
    assert closed["by_selection"]["choice"] == split(2, quiet=1, other=1)
    assert passes(closed) == (0, 1, 0)
    # The other order: B's turn was over at 100 and the round closed later. A possible pass, and no more.
    later = closed_round(CLOCK, 150)
    assert passes(later) == (1, 0, 0) and groups(later) == (4, 1, 2, 1)
    # Equal readings and a reading of some other clock give no order, so nothing is inferred either way.
    assert passes(closed_round(CLOCK, 100)) == (0, 0, 1)
    assert passes(closed_round("d" * 64, 150)) == (0, 0, 1)
    # Without B's record there is no silent turn to order at all.
    assert passes(rounds(record_rest, record_c, message_id=asked)[asked]) == (0, 0, 0)
    assert passes(closed_round(CLOCK, 150)) == (1, 0, 0)

    # Reopened, the new round starts at zero. A preview from the first round is refused, and A selects the new one.
    reopened = planner("Not in winter", reply_to=asked, resolution="reopen")
    current = rounds(*records)[asked]
    assert (current["round"], groups(current), passes(current)) == (reopened, (0, 0, 0, 0), (0, 0, 0))
    # The first round keeps its own close and its own order.
    assert passes(closed_round()) == (1, 0, 0)
    with pytest.raises(BatonError) as stale:
        as_reader("inspect_open_post", message_id=asked, resolution_seen=asked)
    assert stale.value.code == "invalid_request" and observed() == count_before
    renewed = as_reader("inspect_open_post", message_id=asked, resolution_seen=reopened)
    assert renewed["observation_id"] != first["observation_id"]
    assert renewed["post"]["resolution"]["by"]["message_id"] == reopened

    # Both rounds, one to a page. The second page counts as the first did, whatever happened between them.
    page = report(*records, message_id=asked, limit=1)
    assert [(one["round"], groups(one)) for one in page["rounds"]] == [(asked, (4, 1, 2, 1))]
    as_role(north, "planner", "inspect_open_post", message_id=asked, resolution_seen=reopened)  # a role inspects too
    following = report(*records, message_id=asked, limit=1, cursor=page["page"]["next_cursor"])
    assert [(one["round"], one["inspectors"]) for one in following["rounds"]] == [(reopened, 1)]
    assert following["page"]["next_cursor"] is None and following["snapshot"] == page["snapshot"]
    assert rounds(*records)[asked]["inspectors"] == 2
    # The same cursor with another set of records is refused, and the caller starts again.
    with pytest.raises(InvalidRequest, match="Start again"):
        report(record_b, message_id=asked, limit=1, cursor=page["page"]["next_cursor"])

    # A record with no reading, as a launcher on a machine with no such clock leaves it, reads whole and
    # proves no order. Neither does a close with no reading.
    older = Path(shutil.copytree(record_b, tmp_path / "older"))
    stamped = f',"clock":"{CLOCK}","ticks":100'
    kept = (older / "sends-1.jsonl").read_text()
    assert kept.count(stamped) == 1
    (older / "sends-1.jsonl").write_text(kept.replace(stamped, ""))
    assert "settled" not in receipts.inspect(older)["seats"][0]
    unread = report(older, record_rest, record_c, message_id=asked)["rounds"][0]
    assert (groups(unread), passes(unread)) == ((4, 1, 2, 1), (0, 0, 1))
    assert passes(closed_round(None)) == (0, 0, 1)
    compare_batch((older, record_rest, record_c), [asked, second])

    # Four seats choose the open sibling. One holds only reads, one may reply only to another post and name no
    # post in `references`, one may reply to it, looks twice and says nothing, and one replies to it. Each is
    # one inspection and one completed turn. Two had a way to answer, and the one that kept silent is the one
    # possible pass out of those two.
    reading = Policy("look-1", tools=["whoami", "list_open_posts", "inspect_open_post"], conversation=thread)
    aside = Policy("pick-3", tools=choosing, conversation=thread, parents=[second], send_fields=["reply_to"])
    ways = {
        "readonly": Seat(policy=reading, selection="choice"),
        "aside": Seat(policy=aside, selection="choice"),
        "able": Seat(policy=picks, selection="choice"),
        "replies": Seat(policy=picks, selection="choice"),
    }
    calls = {str(number): {"look": looks(sibling)} for number in range(1, 5)}
    calls["3"]["again"] = looks(sibling)
    calls["4"]["reply"] = ("send_message", {"conversation_id": thread, "text": "synthetic reply", "reply_to": sibling})
    tasks = [{"id": name, "version": 1, "task": f"Synthetic task {name}"} for name in ways]
    went, answered, record_ways = launch("ways", ways, calls, tasks)
    assert went["completed"] == 4 and went["record"]["saved"]
    assert answered.note(went["seats"][3]["alias"])["answers"]["reply"]["created"]
    held = [seat["inspections"] for seat in receipts.inspect(record_ways)["seats"]]
    assert [len(one) for one in held] == [1, 1, 1, 1]  # the retry found the same observation
    assert [one[0].get("reply_path") for one in held] == ["unavailable", "unavailable", "allowed", "allowed"]
    looked = rounds(*records, record_ways)[sibling]
    assert groups(looked) == (4, 1, 3, 0)
    assert looked["completed_without_follow_up"] == {**NOTHING, "total": 3, "silent": 3}
    assert (passes(looked), routes(looked)) == ((1, 0, 0), (0, 2, 2))
    assert sum(looked[name] for name in attention.PASSES) == 3  # every silent turn of a choice seat, once
    assert looked["by_selection"]["choice"] == split(4, 1, quiet=3)
    assert looked["by_model"] == {"model-ways": weighed(4, 1, quiet=3, passes=1, eligible=2)}
    assert looked["model_unverified"] == weighed(0)

    # The stricter count is asked for by name and stands beside the report, which stays exactly what it was.
    # No record so far orders attempts, so nothing in them is eligible and every inspector has its reason.
    every = (*records, record_ways)
    nothing = {"eligible": 0, "clean_silent": 0, "rate": None}
    plain, beside = report(*every), report(*every, submission={})
    assert beside.pop("eligibility") == {"version": "pass-eligibility/v1", "evidence": 0}
    earlier = {one["message_id"]: one.pop("eligibility") for one in beside["rounds"]}
    assert beside == plain
    assert earlier[sibling] == {
        **nothing,
        "responded": 0,
        "explicit": 0,
        "excluded": {"attempts_unrecorded": 4},
        "by_model": {"model-ways": nothing},
    }
    assert earlier[second]["excluded"] == {"attempts_unrecorded": 1, "not_choice": 2, "write_refused": 1}

    # Eight seats of a run that orders attempts choose a new question. Three are silent with a working way to
    # answer and one replies. One posts elsewhere, one inspects two questions, one holds only reads and one
    # has its only result turned away. A ninth closes another question with its reply, and a tenth closes a
    # third and then posts once more. The client of one more run dies after its reply is stored.
    texts = ("Is the pier lit?", "Is the gate locked?", "Is the bell rung?")
    fourth, fifth, sixth = (planner(text, resolution="open") for text in texts)
    chooses = Seat(policy=picks, selection="choice")
    turned = Policy("form-2", tools=reads, conversation=thread, messages=[fourth])
    strict = dict.fromkeys(("clean", "unsaid", "failed", "answers", "aside", "both", "closer"), chooses)
    strict["looks"] = Seat(policy=reading, selection="choice")
    strict["turned"] = Seat(policy=turned, form=form, selection="choice")
    strict["tardy"] = chooses
    post = {"conversation_id": thread, "text": "synthetic reply"}
    calls = {
        "1": {"look": looks(fourth)},
        "2": {"look": looks(fourth)},
        "3": {"look": looks(fourth)},
        "4": {"look": looks(fourth), "reply": ("send_message", post | {"reply_to": fourth})},
        "5": {"look": looks(fourth), "elsewhere": ("send_message", post | {"reply_to": second})},
        "6": {"look": looks(fourth), "also": looks(sibling)},
        "7": {"look": looks(fifth), "close": ("send_message", post | {"reply_to": fifth, "resolution": "resolve"})},
        "8": {"look": looks(fourth)},
        "9": {"look": looks(fourth), "result": ("submit_result", {"result": "not a result"})},
        "10": {
            "look": looks(sixth),
            "close": ("send_message", post | {"reply_to": sixth, "resolution": "resolve"}),
            "late": ("send_message", post | {"reply_to": sixth}),  # after the close, and no part of the round
        },
    }
    tasks = [{"id": name, "version": 1, "task": f"Synthetic task {name}"} for name in strict]
    tasks[8]["targets"] = [fourth]
    # This run also keeps where each rejection fell (`receipts.DIAGNOSTICS`), and every count below is what it
    # was under `receipts.ATTEMPTS`, which the run after it still asks for.
    went, answered, record_strict = launch("strict", strict, calls, tasks, record_schema=receipts.DIAGNOSTICS)
    assert went["completed"] == 10 and went["record"]["saved"]
    said = [answered.note(seat["alias"])["answers"] for seat in went["seats"]]
    assert said[3]["reply"]["created"] and said[6]["close"]["created"] and "is_error" in said[8]["result"]
    assert said[9]["close"]["created"] and said[9]["late"]["created"]
    gone, _, record_gone = launch(
        "gone",
        {"gone": chooses},
        {"1": {"look": looks(fourth), "reply": ("send_message", post | {"reply_to": fourth})}},
        [{"id": "gone", "version": 1, "task": "Pick an open question"}],
        client=Lingers,
        timeout=3 * seat_b["seconds"] + 5,
        record_schema=receipts.ATTEMPTS,
    )
    assert gone["seats"][0]["outcome"] == "timed_out"

    def witnessed(record: Path, client: Any, plan: dict[str, dict]) -> dict[int, dict[str, Any]]:
        """What the supervisor that ran these seats holds of each turn, as one evidence entry for each seat.

        It reads the record it kept for what the entry is about, and its client's own notes for the rest: the
        tools the client was really offered and its answer to every call it made. This client asks for no
        approval, so one that failed would show as a call with no answer. It writes its notes only after its
        session with the bridge closed without an error, having had an answer from the host through it for each
        call, so notes that hold them all show the path worked to the end. The form here has no check, and the
        host's limits at the time are this supervisor's own configuration. What it did not see it calls unknown.
        """
        saved, entries = receipts.inspect(record), {}
        for seat in saved["seats"]:
            note, made = client.note(seat["alias"]), [tool for tool, _ in plan[str(seat["seat"])].values()]
            route = "submit_result" if "result_type" in seat else "send_message"
            first, sends, whole = seat["inspections"][0], seat["sends"], len(note["answers"]) == len(made)
            entries[seat["seat"]] = {
                "workspace": saved["run"]["workspace"],
                "run": saved["run"]["id"],
                "seat": seat["seat"],
                **{name: first[name] for name in ("observation", "message_id", "opening")},
                "route": route,
                "until": {"send": sends[0]["send"]} if sends else seat.get("settled"),
                "writes": sum(tool in bridge.WRITES for tool in made),
                "client": "permitted" if route in note["tools"] else "withheld",
                "approvals": "none_failed" if whole else "unknown",
                "path": "working" if whole else "unknown",
                "checker": "viable",
                "allowance": "held" if len(made) < north.config.aliases.max_posts_per_alias_per_hour else "unknown",
            }
        return entries

    # The supervisor gives what it saw. It saw an approval fail for the third seat, and its only entry for the
    # second names another workspace's run of the same ID and seat, which is no entry for this one.
    every = (*every, record_strict, record_gone)
    seen = witnessed(record_strict, answered, calls)
    assert seen[1].keys() == attention.EVIDENCE and seen[1]["until"] == {"clock": CLOCK, "ticks": 50}
    seen[3]["approvals"], seen[2]["workspace"] = "failed", "south"
    told = {"evidence": list(seen.values())}
    whole = report(*every, submission=told)
    compare_batch(every, [asked, second, fourth, fifth], submission=told)
    assert whole["eligibility"] == {"version": "pass-eligibility/v1", "evidence": 10}
    four = {one["message_id"]: one for one in whole["rounds"]}[fourth]
    # The report beside it counts as it always did: both replies are linked, the dead client's too, and every
    # silent turn with a route is still a possible pass.
    assert groups(four) == (9, 2, 6, 1) and (four["possible_passes"], four[attention.ELIGIBLE]) == (5, 6)
    assert four["eligibility"] == {
        "eligible": 2,
        "clean_silent": 1,
        "rate": 0.5,
        "responded": 1,
        "explicit": 0,
        "excluded": {
            "evidence_missing": 1,
            "evidence_unmatched": 1,
            "multiple_inspections": 1,
            "other_write": 1,
            "reply_route_unavailable": 1,
            "result_rejected": 1,
            "timed_out": 1,
        },
        "by_model": {"model-gone": nothing, "model-strict": {"eligible": 2, "clean_silent": 1, "rate": 0.5}},
    }
    assert str(tmp_path) not in json.dumps(whole)

    def strictly(question: str, given: Any = None) -> dict[str, Any]:
        """Every round of one question is its first here, judged with the evidence above unless another is given."""
        return report(*every, message_id=question, submission=told if given is None else given)["rounds"][0]

    # The reply that closed the other question settles at that send, though no clock orders its turn and its
    # close. A seat that posted again after its close stored a post that is no part of the round.
    five = strictly(fifth)
    assert (five["state"], groups(five), five[attention.ELIGIBLE]) == ("closed", (1, 1, 0, 0), 0)
    assert five["eligibility"] == {
        "eligible": 1,
        "clean_silent": 0,
        "rate": 0.0,
        "responded": 1,
        "explicit": 0,
        "excluded": {},
        "by_model": {"model-strict": {"eligible": 1, "clean_silent": 0, "rate": 0.0}},
    }
    six = strictly(sixth)
    assert (groups(six), six["eligibility"]["excluded"]) == ((1, 1, 0, 0), {"other_write": 1})
    # A stored reply proves its send and nothing before it. With no evidence it keeps its linked credit in the
    # report and is not eligible, and neither is any silence.
    bare = strictly(fifth, {})
    assert groups(bare) == (1, 1, 0, 0) and bare["eligibility"]["excluded"] == {"evidence_missing": 1}
    assert bare["eligibility"]["rate"] is None
    assert strictly(fourth, {})["eligibility"]["excluded"]["evidence_missing"] == 4
    # An entry that differs from what the report finds counts against its turn: a write the record does not
    # hold, as a tool with no log leaves, another window, route or opening, and any word that is not the one.
    # A truth value is no count and a fraction is no reading, though Python calls each equal to the number.
    amiss: tuple[dict[str, Any], ...] = (
        {"writes": 1},
        {"writes": False},
        {"until": {"clock": CLOCK, "ticks": 51}},
        {"until": {"clock": CLOCK, "ticks": 50.0}},
        {"until": seen[4]["until"]},
        {"route": "submit_result"},
        {"opening": fifth},
        {"checker": "executable"},
        {"allowance": "unknown"},
        {"client": "withheld"},
        {"path": "unknown"},  # a bridge that died after the inspection, or one nobody watched
    )
    others = [entry for number, entry in seen.items() if number != 1]
    for change in amiss:
        found_now = strictly(fourth, {"evidence": [seen[1] | change, *others]})["eligibility"]
        assert (found_now["clean_silent"], found_now["excluded"]["evidence_unmatched"]) == (0, 2), change
    # An entry for seat `True` is an entry for no seat, so the first seat has none.
    untyped = strictly(fourth, {"evidence": [seen[1] | {"seat": True}, *others]})["eligibility"]
    assert (untyped["clean_silent"], untyped["excluded"]["evidence_missing"]) == (0, 2)
    # A record whose launcher kept no reading of the turn's end settles no silence, in a round that is still
    # open and with an entry that says the same nothing. The report beside it counts the turn as it did.
    readless = Path(shutil.copytree(record_strict, tmp_path / "readless"))
    stamp, closing = f',"clock":"{CLOCK}","ticks":50', (readless / "sends-1.jsonl").read_text()
    assert closing.count(stamp) == 1
    (readless / "sends-1.jsonl").write_text(closing.replace(stamp, ""))
    assert "settled" not in receipts.inspect(readless)["seats"][0]
    blank = {"evidence": [seen[1] | {"until": None}, *others]}
    unsettled = report(*every[:-2], readless, record_gone, message_id=fourth, submission=blank)["rounds"][0]
    assert (unsettled["state"], unsettled["possible_passes"]) == ("open", 5)
    gap = unsettled["eligibility"]
    assert (gap["clean_silent"], gap["excluded"]["settlement_unread"]) == (0, 1)

    # A walk is given the same evidence on every page and counts as one page does. A cursor of this count is
    # no cursor of the plain report or of other evidence, and anything of another shape is refused.
    first = report(*every, limit=2, submission=told)
    rest = report(*every, limit=2, submission=told, cursor=first["page"]["next_cursor"])
    assert [one["message_id"] for one in first["rounds"] + rest["rounds"]] == [asked, second, sibling, fourth]
    assert rest["rounds"][1] == four and rest["eligibility"] == whole["eligibility"]
    assert rest["page"]["next_cursor"] is None and rest["snapshot"] == first["snapshot"]
    for less in (None, {}, {"evidence": [seen[1]]}):
        with pytest.raises(InvalidRequest, match="Start again"):
            report(*every, limit=2, submission=less, cursor=first["page"]["next_cursor"])
    short = {name: value for name, value in seen[1].items() if name != "allowance"}
    shapes: tuple[Any, ...] = (
        [],
        {"proof": []},
        {"evidence": {}},
        {"evidence": [short]},
        {"evidence": [seen[1], seen[1]]},
        {"evidence": [seen[1] | {"model_said": "permitted"}]},
    )
    for bad in shapes:
        with pytest.raises(InvalidRequest, match="submission is"):
            report(*every, submission=bad)

    # Once the question is closed, a silence is clean only where the turn is proven to have ended first.
    clock["read"] = (CLOCK, 40)  # the turns above were over at 50
    planner("It is lit", reply_to=fourth, resolution="resolve")

    def closed_at(*read: Any) -> dict[str, Any]:
        db = sqlite3.connect(north.config.db_path)
        with db:
            db.execute("UPDATE post_closes SET clock = ?, ticks = ? WHERE post_id = ?", (*read, fourth))
        db.close()
        return strictly(fourth)["eligibility"]

    before = strictly(fourth)["eligibility"]
    assert (before["eligible"], before["clean_silent"], before["rate"]) == (1, 0, 0.0)
    assert before["excluded"]["closed_before_completion"] == 3 and before["responded"] == 1
    unordered = closed_at("d" * 64, 60)
    assert (unordered["eligible"], unordered["excluded"]["pass_order_unknown"]) == (1, 3)
    assert closed_at(CLOCK, 60) == four["eligibility"]

    # The host served the clean seat a second inspection whose receipt never reached its log. The host's own
    # rows at the snapshot show two, so the seat chose no one question and its silence is no longer clean.
    with connection(north.config.db_path) as db:
        owner = db.execute("SELECT id FROM aliases WHERE name = ?", (went["seats"][0]["alias"],)).one()
        inspections.inspect(db, north.config, "guest", sibling, sibling, identity={"alias_id": owner["id"]})
    assert len(receipts.inspect(record_strict)["seats"][0]["inspections"]) == 1
    lost = strictly(fourth)["eligibility"]
    assert (lost["clean_silent"], lost["excluded"]["multiple_inspections"]) == (0, 2)
