"""Open posts by latest activity, and a resolve or reopen that is conditional on the step its sender saw.

Synthetic and offline, like test_open_posts.py, whose helpers these cases reuse. The swarm seat's lost reply is
in test_swarm.py and the CLI's two paths are in test_remote_cli_threads.py.
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any

import pytest
from test_conversations import count, group_config, refused, say, start
from test_messages import rid
from test_open_posts import LEAD, open_ids, shown, steps

from baton import conversations, events, messages
from baton.config import Config
from baton.database import Connection, StoreBusy
from baton.database.store import connect
from baton.errors import BatonError

DAYS = [f"2026-03-{day:02d}T09:00:00+00:00" for day in range(1, 8)]
STORED = ("posts", "deliveries", "post_resolutions", "message_requests", "events")


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return group_config(tmp_path)


@pytest.fixture
def db(config: Config) -> sqlite3.Connection:
    connection = connect(config.db_path)
    yield connection
    connection.close()


def stamp(db: Any, sent: dict[str, Any], when: str) -> str:
    """Give a stored post a synthetic time, in the post and in the opening step that copies it. Returns its id."""
    with db.transaction():
        db.execute("UPDATE posts SET at = ? WHERE id = ?", (when, sent["message_id"]))
        db.execute(
            "UPDATE post_resolutions SET opened_at = ? WHERE post_id = ? AND step = 1", (when, sent["message_id"])
        )
    return sent["message_id"]


def walk(db: Any, config: Config, role: str, **scope: Any) -> list[dict[str, Any]]:
    """Every page of the open list, following each cursor as it came."""
    pages, cursor = [], None
    while True:
        page = messages.list_open(db, config, role, before=cursor, **scope)
        pages.append(page)
        if page["next_cursor"] is None:
            return pages
        cursor = (page["next_cursor"]["at"], page["next_cursor"]["message_id"])


def listed(pages: list[dict[str, Any]]) -> list[str]:
    return [post["message_id"] for page in pages for post in page["posts"]]


def stored(db: Any) -> tuple[Any, ...]:
    return tuple(count(db, table) for table in STORED), steps(db)


def test_a_reopened_post_surfaces_by_its_latest_visible_step_with_stable_ties_and_paging(db, config) -> None:
    from baton.agents import Agent

    conversation_id = start(db, config)
    old = stamp(db, say(db, config, "orchestrator", conversation_id, "an old question", resolution="open"), DAYS[0])
    new = stamp(db, say(db, config, "orchestrator", conversation_id, "a newer question", resolution="open"), DAYS[1])
    # Until something moves a post, its latest step is its own opening, so both orders agree.
    assert open_ids(db, config, "reviewer") == open_ids(db, config, "reviewer", order="activity") == [new, old]

    answer = {"reply_to": old}
    closed = stamp(
        db, say(db, config, "assistant", conversation_id, "answered", resolution="resolve", **answer), DAYS[2]
    )
    assert open_ids(db, config, "reviewer", order="activity") == [new]
    again = stamp(db, say(db, config, "assistant", conversation_id, "not yet", resolution="reopen", **answer), DAYS[3])
    # The default order still goes by when each post was sent. Activity puts the reopened one first.
    assert open_ids(db, config, "reviewer") == [new, old]
    assert open_ids(db, config, "reviewer", order="activity") == [old, new]
    assert open_ids(db, config, "reviewer", order="activity", conversation_id=conversation_id) == [old, new]

    pages = walk(db, config, "reviewer", limit=1, order="activity")
    assert [listed([page]) for page in pages] == [[old], [new]]
    # The cursor carries the step's time, and the entry keeps the post's own time and names the step.
    assert pages[0]["next_cursor"] == {"at": DAYS[3], "message_id": old}
    [first] = pages[0]["posts"]
    assert (first["at"], first["resolution"]["state"], first["resolution"]["by"]["message_id"]) == (
        DAYS[0],
        "open",
        again,
    )

    # A post whose latest step has the same time as another's is placed by its id, the same way on every read.
    tied = stamp(db, say(db, config, "reviewer", conversation_id, "a third question", resolution="open"), DAYS[3])
    by_activity = [*sorted((old, tied), reverse=True), new]
    assert open_ids(db, config, "reviewer") == [tied, new, old]
    for size in (1, 2, 3):
        pages = walk(db, config, "reviewer", limit=size, order="activity")
        assert listed(pages) == by_activity, size
        assert all(len(page["posts"]) <= size for page in pages)
        assert walk(db, config, "reviewer", limit=size, order="activity") == pages  # unchanged data, unchanged pages

    # The newer post is closed and reopened while the reviewer is away. Those steps are not the reviewer's to read.
    conversations.remove(db, config, conversation_id, "reviewer", actor="orchestrator")
    away = {"reply_to": new}
    hidden = [
        stamp(db, say(db, config, "assistant", conversation_id, text, resolution=action, **away), when)
        for text, action, when in (("closed while away", "resolve", DAYS[4]), ("reopened", "reopen", DAYS[5]))
    ]
    conversations.add(db, config, conversation_id, "reviewer", actor="orchestrator")
    assert open_ids(db, config, "orchestrator", order="activity") == [new, *by_activity[:2]]
    pages = walk(db, config, "reviewer", limit=1, order="activity")
    assert listed(pages) == by_activity and walk(db, config, "reviewer", limit=1, order="activity") == pages
    # Nothing of the hidden steps reaches the reviewer: no sort key, no cursor and no state.
    assert [page["next_cursor"] and page["next_cursor"]["at"] for page in pages] == [DAYS[3], DAYS[3], None]
    assert pages[2]["posts"][0]["resolution"] == {"state": "open"}
    assert all(value not in str(pages) for value in (*hidden, DAYS[4], DAYS[5]))

    # A read at an earlier head keeps the state that head had.
    earlier = Agent(db, config, "orchestrator").thread(conversation_id).read(through_seq=3)
    [fixed] = [message for message in earlier["messages"] if message["message_id"] == old]
    assert (fixed["resolution"]["state"], fixed["resolution"]["by"]["message_id"]) == ("resolved", closed)
    for bad in ("newest", "", None, 1):
        refused("invalid_request", messages.list_open, db, config, "reviewer", order=bad)


def test_a_step_based_on_a_stale_read_is_refused_whole_and_the_current_step_can_be_acted_on(db, config) -> None:
    conversation_id = start(db, config)
    lead = say(db, config, "orchestrator", conversation_id, LEAD, resolution="open")["message_id"]
    # The reviewer reads the opening. Nothing has moved the post, so the step it saw is the post itself.
    assert shown(db, config, "reviewer", conversation_id, lead)["resolution"] == {"state": "open"}
    answer = {"reply_to": lead, "resolution": "resolve"}
    closed = say(db, config, "assistant", conversation_id, "answered", **answer)["message_id"]
    again = say(db, config, "assistant", conversation_id, "not yet", reply_to=lead, resolution="reopen")["message_id"]

    # The post is open again, so an unconditional close would land on the later round. This one names the
    # opening, and so do the ones naming the earlier close and a post that took no step. All store nothing.
    before = stored(db)
    for seen in (lead, closed, "msg_" + "0" * 16):
        stale = {**answer, "resolution_seen": seen, "request_id": rid("stale")}
        detail = refused(
            "invalid_request", say, db, config, "reviewer", conversation_id, "closing what I read", **stale
        )
        assert "resolution_seen" in detail and again not in detail and "assistant" not in detail, seen
        assert stored(db) == before, seen

    # A correction between reading and sending leaves the resolution step unchanged.
    state = shown(db, config, "reviewer", conversation_id, lead)["resolution"]
    assert (state["state"], state["by"]["message_id"]) == ("open", again)
    current = {**answer, "resolution_seen": again, "request_id": rid("current")}
    thread = conversations.Conversation(db, conversation_id)
    request = {"sender": "reviewer", "text": "closing what I read", **current}
    reviewed = conversations.readable_summary(db, config, "reviewer", conversation_id)

    def unavailable(conn: Connection) -> bool:
        raise LookupError("cannot check this request")

    refused("not_a_participant", thread.send, config, sender="outsider", text="closing", before_send=unavailable)
    with connect(config.db_path) as other:
        correction = [{"kind": "correction", "message_id": lead}]
        say(other, config, "assistant", conversation_id, "one correction", references=correction)
        before = stored(db)

        def unchanged(conn: Connection) -> bool:
            assert conn is db
            with pytest.raises(StoreBusy), other.transaction(wait=False):
                pytest.fail("another writer could still change the board")
            return conversations.readable_summary(conn, config, "reviewer", conversation_id) == reviewed

        refused("forbidden", thread.send, config, before_send=unchanged, **request)
        refused("forbidden", thread.send, config, before_send=lambda conn: 1, **request)
        with pytest.raises(LookupError):
            thread.send(config, before_send=unavailable, **request)
        assert stored(db) == before

        # After reviewing the correction, the same request can succeed.
        reviewed = conversations.readable_summary(db, config, "reviewer", conversation_id)
        settled = thread.send(config, before_send=unchanged, **request)
    assert settled["resolution"] == {"action": "resolve", "message_id": lead, "seen": again}
    back = say(
        db,
        config,
        "assistant",
        conversation_id,
        "one more round",
        reply_to=lead,
        resolution="reopen",
        resolution_seen=settled["message_id"],
    )
    assert back["resolution"] == {"action": "reopen", "message_id": lead, "seen": settled["message_id"]}

    # The post has moved on. The same request still replays its first answer and writes nothing.
    recorded = stored(db)
    replay = thread.send(config, before_send=unavailable, **request)
    assert {**replay, "created": True} == settled and replay["created"] is False
    assert say(db, config, "reviewer", conversation_id, "closing what I read", **current) == replay
    # The same request ID under another condition, or under none, is a different request.
    for changed in ({"resolution_seen": lead}, {"resolution_seen": None}):
        refused(
            "idempotency_conflict",
            say,
            db,
            config,
            "reviewer",
            conversation_id,
            "closing what I read",
            **{**current, **changed},
        )
    assert stored(db) == recorded and len(recorded[1]) == 5

    # An unconditional send keeps the digest it had before the condition existed, written out here in full.
    plain = {**answer, "request_id": rid("plain")}
    say(db, config, "orchestrator", conversation_id, "closing", **plain)
    old_digest = events.request_digest(
        "send",
        {
            "sender": "orchestrator",
            "conversation_id": conversation_id,
            "text": "closing",
            "job_id": None,
            "reply_to": lead,
            "resolution": "resolve",
        },
    )
    kept = db.execute("SELECT request_digest FROM message_requests WHERE request_id = ?", (plain["request_id"],))
    assert kept.fetchone()["request_digest"] == old_digest
    conditional = {**plain, "resolution_seen": back["message_id"]}
    refused("idempotency_conflict", say, db, config, "orchestrator", conversation_id, "closing", **conditional)

    # A replay is answered only to a sender who may still send here.
    conversations.remove(db, config, conversation_id, "reviewer", actor="orchestrator")
    refused("not_a_participant", thread.send, config, before_send=unavailable, **request)


def test_a_condition_goes_only_with_a_resolve_or_reopen_and_never_reveals_a_hidden_step(db, config) -> None:
    from baton.agents import Agent

    conversation_id = start(db, config)
    lead = say(db, config, "orchestrator", conversation_id, LEAD, resolution="open")["message_id"]
    before = stored(db)
    answer = {"reply_to": lead, "resolution": "resolve"}
    for bad in (
        {"resolution": "open", "resolution_seen": lead},
        {"reply_to": lead, "resolution_seen": lead},
        {"resolution_seen": lead},
        {**answer, "resolution_seen": ""},
        {**answer, "resolution_seen": 7},
        {**answer, "resolution_seen": False},
    ):
        refused("invalid_request", say, db, config, "reviewer", conversation_id, "x", **bad)
        assert stored(db) == before, bad
    with pytest.raises(BatonError, match="resolution_seen: only a conversation send carries that") as raised:
        Agent(db, config, "reviewer").send("x", to="assistant", resolution_seen=lead)
    assert raised.value.code == "invalid_request" and stored(db) == before

    # The post is resolved while the reviewer is away. The latest step it can read is still the opening, and
    # naming that step moves nothing, with the same words a stale condition gets.
    conversations.remove(db, config, conversation_id, "reviewer", actor="orchestrator")
    hidden = say(db, config, "assistant", conversation_id, "settled while away", **answer)["message_id"]
    conversations.add(db, config, conversation_id, "reviewer", actor="orchestrator")
    assert shown(db, config, "reviewer", conversation_id, lead)["resolution"] == {"state": "open"}
    before = stored(db)
    details = {
        refused(
            "invalid_request",
            say,
            db,
            config,
            "reviewer",
            conversation_id,
            "x",
            reply_to=lead,
            resolution=action,
            resolution_seen=seen,
        )
        for action in ("resolve", "reopen")
        for seen in (lead, "msg_" + "0" * 16)
    }
    assert len(details) == 1 and hidden not in str(details) and "assistant" not in str(details)
    assert stored(db) == before


def test_the_attention_report_pages_past_closed_questions_in_bounded_work_and_lists_each_open_one_once(
    tmp_path, monkeypatch
) -> None:
    """Two open questions with closed ones between them, read a page at a time and counted in SQLite's own steps.

    A page looks at a fixed number of tracked posts, set to 4 here. So a page can come back empty with a cursor,
    and no page costs more when the closed questions grow. One question's rounds are read by the post and its
    opening, so other posts' inspections and its own later rounds add nothing to a page of its first round.
    """
    from test_board_reads import work

    from baton.messages import inspections
    from baton.swarm import attention

    monkeypatch.setattr(inspections, "SCAN", 4)
    config = group_config(tmp_path, max_messages_per_hour=1000)
    db = connect(config.db_path)

    def ask(order: int, words: str) -> str:
        sent = say(db, config, "orchestrator", thread, words, resolution="open")
        return stamp(db, sent, f"2026-03-01T09:{order // 60:02d}:{order % 60:02d}+00:00")

    def settled(order: int) -> None:
        """A closed question the reviewer inspected while it was open."""
        lead = ask(order, f"fictional closed question {order}")
        inspections.inspect(db, config, "reviewer", lead, lead)
        say(db, config, "assistant", thread, "settled", reply_to=lead, resolution="resolve")

    def another_round(of: str) -> str:
        """Close and reopen a question, and have the assistant inspect the new round. Returns the reopening."""
        say(db, config, "assistant", thread, "settled", reply_to=of, resolution="resolve")
        again = say(db, config, "assistant", thread, "not yet", reply_to=of, resolution="reopen")["message_id"]
        inspections.inspect(db, config, "assistant", of, again)
        return again

    def pages(**scope: Any) -> list[tuple[dict[str, Any], int]]:
        """Every page of the report, one round a page, following each cursor as it came, with the page's work."""
        read, cursor = [], None
        while True:
            page = attention.report(db, config, thread, limit=1, cursor=cursor, **scope)
            cost = work(db, lambda at=cursor: attention.report(db, config, thread, limit=1, cursor=at, **scope))
            read.append((page, cost))
            cursor = page["page"]["next_cursor"]
            if cursor is None:
                return read

    def named(read: list[tuple[dict[str, Any], int]], field: str) -> list[list[Any]]:
        return [[found[field] for found in page["rounds"]] for page, _ in read]

    try:
        thread = start(db, config)
        first = ask(0, "the first fictional question")
        inspections.inspect(db, config, "reviewer", first, first)
        reopened = another_round(first)
        for order in range(1, 11):
            settled(order)
        last = ask(3599, "the last fictional question")

        # The first scan ends on closed questions and the second finds only closed ones. Both leave a cursor.
        read = pages()
        assert named(read, "message_id") == [[first], [], [last], []]
        assert [page["page"]["next_cursor"] is None for page, _ in read] == [False, False, False, True]
        current = read[0][0]["rounds"][0]
        assert (current["round"], current["state"], current["inspectors"]) == (reopened, "open", 1)
        ceiling = max(cost for _, cost in read)
        # The first round of the first question, closed, with its one inspector and a cursor to the round after.
        [(opening, opening_cost), *_] = pages(message_id=first)
        [round_one] = opening["rounds"]
        assert (round_one["round"], round_one["state"], round_one["inspectors"]) == (first, "closed", 1)
        assert opening["page"]["next_cursor"] is not None

        # Twenty more inspected closed questions between the two open ones, and three more rounds of the first.
        for order in range(11, 31):
            settled(order)
        later = [another_round(first) for _ in range(3)]
        read = pages()
        assert len(read) > 4 and sum(named(read, "message_id"), []) == [first, last]
        assert read[0][0]["rounds"][0]["round"] == later[-1]
        # The old read walked every closed question for a page, at about 20 steps each.
        assert max(cost for _, cost in read) <= ceiling + 20, ([cost for _, cost in read], ceiling)

        rounds_of_first = pages(message_id=first)
        assert sum(named(rounds_of_first, "round"), []) == [first, reopened, *later]
        assert sum(named(rounds_of_first, "inspectors"), []) == [1] * 5
        # The first round reads as it did, for the work it took then.
        assert rounds_of_first[0][0]["rounds"] == [round_one]
        assert rounds_of_first[0][1] <= opening_cost + 10, (rounds_of_first[0][1], opening_cost)
        assert count(db, "post_inspections") == 35  # reading the report recorded nothing
    finally:
        db.close()


def test_the_attention_report_reads_more_than_fifty_records_as_one_set_and_refuses_one_that_changed(
    tmp_path, monkeypatch
) -> None:
    """Fifty-one synthetic records of one question, built with the launcher's own recorder and no client.

    The last record holds the only receipt of one guest's inspection, and a second seat of it claims the
    observation a seat of the fiftieth record also holds. So the whole set says what no part of it can.
    """
    from baton import aliases
    from baton import config as config_module
    from baton.messages import inspections
    from baton.swarm import attention, receipts

    config = config_module.parse(
        {
            "host": {"public_url": "http://127.0.0.1:8765"},
            "workspace": {"root": "lab", "name": "north"},
            "roles": {
                "orchestrator": {"can_create_conversations": True},
                "reviewer": {},
                "guest": {"can_view_all_conversations": True},
            },
            "conversations": {"enabled": True},
        },
        base=tmp_path,
    )
    db = connect(config.db_path)

    def record(number: int, *seats: tuple[str, list[str]]) -> str:
        """A finished run of completed seats, each an alias ID and the observations it holds a receipt for."""
        run, path = f"{number:08x}", tmp_path / f"record-{number}"
        recorder = receipts.create(path, run=run, workspace="north", provider="codex", model="m", agents=len(seats))
        version = recorder.assign("the prompt")
        for seat, (alias_id, looked) in enumerate(seats, 1):
            recorder.admit(seat)
            assert recorder.identity(seat, f"swarm-{run}-{seat}", aliases.alias_code(alias_id))
            assert recorder.start(seat, version)
            log = receipts.SendLog(recorder.seat_file(seat, alias_id)["record"])
            for observation in looked:
                assert log.inspected({"observation": observation, "message_id": asked, "opening": asked})
            log.close()
            recorder.settle(seat, False)
            assert recorder.outcome(seat, {"outcome": "completed", "seconds": 1.0})
        assert recorder.note("finished")
        recorder.close()
        return str(path)

    def guest(alias_id: str, name: str) -> str:
        """A guest alias as the host holds it, and the observation of its one inspection of the question."""
        db.execute(
            "INSERT INTO aliases (id,name,skeleton,verifier,created_at) VALUES (?,?,?,?,?)",
            (alias_id, name, name, "synthetic-verifier", 0.0),
        )
        identity = {"alias_id": alias_id, "alias": name, "code": aliases.alias_code(alias_id)}
        return inspections.inspect(db, config, "guest", asked, asked, identity=identity)["observation_id"]

    def report(records: list[str], **options: Any) -> dict[str, Any]:
        return attention.report(db, config, thread, records=records, **options)

    def counted(found: dict[str, Any]) -> tuple[int, int, int, dict[str, int]]:
        """A round's inspectors, its responders, its completed turns and why the rest are unknown."""
        quiet, other = found["completed_without_follow_up"]["total"], found["other_or_unknown"]["reasons"]
        return found["inspectors"], found["linked_responders"], quiet, other

    try:
        thread = start(db, config, ["orchestrator", "reviewer"])
        asked, other = (
            say(db, config, "orchestrator", thread, text, resolution="open")["message_id"]
            for text in ("a fictional question", "another fictional question")
        )
        twin, late = "al_0000000000000050", "al_0000000000000051"
        claimed = guest(twin, f"swarm-{50:08x}-1")
        only = guest(late, f"swarm-{51:08x}-1")
        inspections.inspect(db, config, "reviewer", asked, asked)  # an inspector no record speaks of
        records = [record(number, ("al_00000000000000ff", [])) for number in range(1, 50)]
        records.append(record(50, (twin, [claimed])))
        records.append(record(51, (late, [only]), ("al_00000000000000fe", [claimed])))

        # The first fifty alone tie one observation to the fiftieth record's seat and know nothing of the other.
        part = report(records[:50])
        assert counted(part["rounds"][0]) == (3, 0, 1, {"no_inspection_receipt": 2})
        # All of them: the last record's own seat completed, and the claim two records share ties it to neither.
        whole = report(records)
        covered = whole["run_coverage"]["records"]
        assert [one["record"] for one in covered] == list(range(1, 52)) and not any(one["gap"] for one in covered)
        assert [one["inspecting_seats"] for one in covered[-3:]] == [0, 1, 2]
        first, second = whole["rounds"]
        assert (first["message_id"], second["message_id"]) == (asked, other)
        assert counted(first) == (3, 0, 1, {"ambiguous_record": 1, "no_inspection_receipt": 1})
        assert first["run_coverage"] == {"verified": 1, "unverified": 2} and counted(second) == (0, 0, 0, {})
        # The order the records are given in is part of what was asked, and each is named once.
        refused("invalid_request", report, [*records, records[0]])

        # A page at a time over the same set counts as the whole did.
        page = report(records, limit=1)
        following = report(records, limit=1, cursor=page["page"]["next_cursor"])
        assert page["rounds"] == [first] and following["rounds"] == [second]
        assert following["snapshot"] == page["snapshot"] and following["page"]["next_cursor"] is None

        read = receipts.inspect

        def changed(path: str, second: Any, given: list[str], **options: Any) -> str:
            """The refusal of a report whose record at `path` reads as `second()` gives the second time it is read."""
            reads: list[str] = []

            def reading(asked_for: Any) -> dict[str, Any]:
                reads.append(str(asked_for))
                return second() if str(asked_for) == path and reads.count(path) == 2 else read(asked_for)

            with monkeypatch.context() as patched:
                patched.setattr(receipts, "inspect", reading)
                return refused("invalid_request", report, given, **options)

        # A record that held no receipt gains its first one after the snapshot: a second claim on the last
        # record's observation. It is refused, never missed, and so is a page that holds no observation at all.
        def claims() -> dict[str, Any]:
            gained = read(records[48])
            gained["seats"][0]["inspections"] = [
                {"observation": only, "message_id": asked, "opening": asked, "inspector": "0" * 64}
            ]
            return gained

        assert changed(records[48], claims, records) == attention.CHANGED
        resumed = {"limit": 1, "cursor": page["page"]["next_cursor"]}
        assert changed(records[48], claims, records, **resumed) == attention.CHANGED
        # A record that cannot be read either time keeps its gap and proves nothing. One that reads the second
        # time is a change like any other.
        gone = [*records, str(tmp_path / "gone")]
        missing = report(gone)
        assert missing["run_coverage"]["records"][-1] == {
            "record": 52,
            "state": "unreadable",
            "gap": "unreadable_record",
        }
        assert counted(missing["rounds"][0]) == counted(first)
        assert changed(gone[-1], lambda: read(records[0]), gone) == attention.CHANGED
        assert report(records)["rounds"] == whole["rounds"]  # nothing above changed a record

        # The last record gains a line after its first reading. Nothing of either reading is reported.
        def torn() -> dict[str, Any]:
            with (Path(records[-1]) / receipts.RUN_LOG).open("a") as log:
                log.write("not a line of this record\n")
            return read(records[-1])

        assert changed(records[-1], torn, records) == attention.CHANGED
        # The cursor made before the change is refused too, and a fresh read states the gap and counts on.
        stale = refused("invalid_request", report, records, limit=1, cursor=page["page"]["next_cursor"])
        assert stale == attention.RESTART
        fresh = report(records)
        assert fresh["run_coverage"]["records"][-1]["gap"] == "damaged_record"
        reasons = {"ambiguous_record": 1, "damaged_record": 1, "no_inspection_receipt": 1}
        assert counted(fresh["rounds"][0]) == (3, 0, 0, reasons)
        assert str(tmp_path) not in str(fresh) and count(db, "post_inspections") == 3
    finally:
        db.close()


def test_two_decisions_on_the_same_step_leave_exactly_one(db, config) -> None:
    """Both racers read the same opening and each sends a close that is conditional on it."""
    conversation_id = start(db, config)
    lead = say(db, config, "orchestrator", conversation_id, LEAD, resolution="open")["message_id"]
    ready = threading.Barrier(2)
    outcomes: dict[str, Any] = {}

    def settle(role: str) -> None:
        own = connect(config.db_path)
        try:
            ready.wait(timeout=30)
            outcomes[role] = say(
                own,
                config,
                role,
                conversation_id,
                f"{role} settles it",
                reply_to=lead,
                resolution="resolve",
                resolution_seen=lead,
            )
        except BatonError as error:
            outcomes[role] = error
        finally:
            own.close()

    racers = [threading.Thread(target=settle, args=(role,)) for role in ("reviewer", "assistant")]
    for racer in racers:
        racer.start()
    for racer in racers:
        racer.join(timeout=60)
    won = [outcome for outcome in outcomes.values() if isinstance(outcome, dict)]
    lost = [outcome for outcome in outcomes.values() if isinstance(outcome, BatonError)]
    assert len(won) == 1 and len(lost) == 1 and lost[0].code == "invalid_request", outcomes
    assert "resolution_seen" in str(lost[0])
    assert won[0]["resolution"] == {"action": "resolve", "message_id": lead, "seen": lead}
    assert [(step, action) for _, step, action, _ in steps(db)] == [(1, "open"), (2, "resolve")]
    assert count(db, "posts") == 2  # the refused close is not on the board either
    # The loser's read is now stale for a reopen too, and the winner's step is the one to name.
    loser = next(role for role, outcome in outcomes.items() if isinstance(outcome, BatonError))
    reopen = {"reply_to": lead, "resolution": "reopen"}
    refused("invalid_request", say, db, config, loser, conversation_id, "reopening", resolution_seen=lead, **reopen)
    assert say(db, config, loser, conversation_id, "reopening", resolution_seen=won[0]["message_id"], **reopen)[
        "created"
    ]


def test_a_condition_sent_over_mcp_reaches_the_step_check_as_the_string_it_was(tmp_path, host_listener) -> None:
    """A real local host. The SDK reads some strings as the JSON they spell, and "null" would then be no condition.

    The post is opened, closed and reopened. A close that names anything but the reopening is stale, however
    its string could be read, and stores nothing. JSON null and a missing argument stay unconditional.
    """
    from server_support import running_host

    from baton import auth, remote
    from baton import config as config_module

    port = host_listener.getsockname()[1]
    made = {role: auth.new_token() for role in ("orchestrator", "reviewer")}
    config = config_module.parse(
        {
            "host": {"public_url": f"http://127.0.0.1:{port}", "listen_port": port, "data_dir": str(tmp_path / "data")},
            "roles": {"orchestrator": {"can_create_conversations": True}, "reviewer": {}},
            "auth": {"tokens": [{"role": role, "sha256": entry[1]} for role, entry in made.items()]},
            "conversations": {"enabled": True},
        },
        base=tmp_path,
    )

    def call(role: str, tool: str, **arguments: Any) -> Any:
        return remote.call(f"http://127.0.0.1:{port}", made[role][0], tool, arguments)

    def posts() -> int:
        own = connect(config.db_path)
        try:
            return count(own, "posts")
        finally:
            own.close()

    with running_host(config, host_listener, timeout=30):
        thread = call("orchestrator", "create_conversation", title="Open?", participants=["orchestrator", "reviewer"])
        here = {"conversation_id": thread["conversation_id"]}
        lead = call("orchestrator", "send_message", text=LEAD, resolution="open", **here)["message_id"]
        close = {"text": "closing", "reply_to": lead, "resolution": "resolve", **here}
        call("orchestrator", "send_message", **close)
        again = call("orchestrator", "send_message", **{**close, "text": "not yet", "resolution": "reopen"})
        stored_posts = posts()
        assert stored_posts == 3

        # Strings that spell JSON null, a list, a number, a truth value or a quoted ID, and the stale opening.
        spelled = ("null", " null ", "[]", "0", "false", "", f'"{again["message_id"]}"', f" {again['message_id']}")
        for seen in (*spelled, lead):
            with pytest.raises(BatonError) as stale:
                call("reviewer", "send_message", resolution_seen=seen, **close)
            assert stale.value.code == "invalid_request", (seen, str(stale.value))
            assert posts() == stored_posts, seen
        # A value that is no string and no null is refused before any tool runs.
        for other in (7, False, [], {}):
            with pytest.raises(BatonError):
                call("reviewer", "send_message", resolution_seen=other, **close)
            assert posts() == stored_posts, other

        # The step the reviewer can see now is taken, and its receipt repeats the condition as sent.
        taken = call("reviewer", "send_message", resolution_seen=again["message_id"], **close)
        assert taken["resolution"] == {"action": "resolve", "message_id": lead, "seen": again["message_id"]}
        # JSON null is the same as leaving the argument out: an ordinary, unconditional step.
        reopen = {**close, "text": "one more round", "resolution": "reopen"}
        plain = call("orchestrator", "send_message", resolution_seen=None, **reopen)
        assert plain["created"] and plain["resolution"] == {"action": "reopen", "message_id": lead}
        assert posts() == stored_posts + 2


def test_a_supplied_condition_is_part_of_a_seats_proof_on_both_sides_and_only_none_is_omission(tmp_path) -> None:
    """A seat's saved digest against what a host stored, for an older host and for this one.

    The older host takes `resolution`, has never heard of `resolution_seen`, and so stores an unconditional
    step and answers without `seen`. Whatever condition the seat supplied, that step is never proof of its send.
    """
    from baton import config as config_module
    from baton.swarm import receipts, recovery

    config = config_module.parse(
        {
            "host": {"public_url": "http://127.0.0.1:8765"},
            "workspace": {"root": "lab", "name": "north"},
            "roles": {
                "orchestrator": {"can_create_conversations": True},
                "reviewer": {},
                "guest": {"can_view_all_conversations": True},
            },
            "conversations": {"enabled": True},
        },
        base=tmp_path,
    )
    db = connect(config.db_path)
    try:
        alias_id, alias, code = "al_0000000000000001", "swarm-0a1b2c3d-1", "a41c"
        db.execute(
            "INSERT INTO aliases (id,name,skeleton,verifier,created_at) VALUES (?,?,?,?,?)",
            (alias_id, alias, alias, "synthetic-verifier", 0.0),
        )
        seat = {"identity": {"alias_id": alias_id, "alias": alias, "code": code}}
        conversation_id = start(db, config, ["orchestrator", "reviewer"])
        lead = say(db, config, "orchestrator", conversation_id, LEAD, resolution="open")["message_id"]
        close = {"reply_to": lead, "resolution": "resolve", "request_id": rid("0123456789ab")}
        sent = {"conversation_id": conversation_id, "text": "synthetic close", **close}

        def observed(request_id: str, digest: str) -> dict[str, Any]:
            asked = {"workspace": "north", "seat_alias": alias, "seat_code": code}
            return recovery.observe(db, config, "orchestrator", **asked, request_id=request_id, digest=digest)

        # The older host: the condition never reaches the send, and the receipt names no `seen`.
        legacy = say(db, config, "guest", conversation_id, "synthetic close", **close, **seat)
        assert legacy["resolution"] == {"action": "resolve", "message_id": lead}
        unconditional = receipts.send_digest(alias_id, sent)
        # None is the same as leaving the condition out, in the digest, in the receipt and in the host's proof.
        for omitted in (sent, sent | {"resolution_seen": None}):
            assert receipts.send_digest(alias_id, omitted) == unconditional
            assert receipts.verdict(legacy, False, omitted)["status"] == "confirmed"
        assert observed(close["request_id"], unconditional)["status"] == "committed"
        # Every other supplied value is a condition. The legacy step neither confirms it nor reconciles it,
        # though the last of these is the very step a current host would have accepted.
        for supplied in ("", False, 0, [], {}, 0.0, "msg_" + "0" * 16, lead):
            recorded = sent | {"resolution_seen": supplied}
            digest = receipts.send_digest(alias_id, recorded)
            assert digest != unconditional, supplied
            assert receipts.verdict(legacy, False, recorded) == {"status": "unknown"}, supplied
            assert observed(close["request_id"], digest) == {"status": "unknown"}, supplied
            # A malformed condition has no receipt, even from a host that echoes it back.
            echo = legacy | {"resolution": legacy["resolution"] | {"seen": supplied}}
            confirmed = receipts.verdict(echo, False, recorded)["status"] == "confirmed"
            assert confirmed == (isinstance(supplied, str) and supplied.startswith("msg_")), supplied

        # This host: the seat's digest is the one the host keeps, and its own condition is the only proof.
        again = say(db, config, "orchestrator", conversation_id, "not yet", reply_to=lead, resolution="reopen")
        step = {"reply_to": lead, "resolution": "resolve", "resolution_seen": again["message_id"]}
        step["request_id"] = rid("ba9876543210")
        taken = say(db, config, "guest", conversation_id, "synthetic close", **step, **seat)
        recorded = {"conversation_id": conversation_id, "text": "synthetic close", **step}
        digest = receipts.send_digest(alias_id, recorded)
        kept = db.execute("SELECT request_digest FROM message_requests WHERE request_id = ?", (step["request_id"],))
        assert kept.fetchone()["request_digest"] == digest
        assert receipts.verdict(taken, False, recorded) == {"status": "confirmed", "message_id": taken["message_id"]}
        assert observed(step["request_id"], digest)["status"] == "committed"
        for other in (None, "", lead):
            changed = recorded | {"resolution_seen": other}
            assert receipts.verdict(taken, False, changed) == {"status": "unknown"}, other
            assert observed(step["request_id"], receipts.send_digest(alias_id, changed)) == {"status": "unknown"}
    finally:
        db.close()
