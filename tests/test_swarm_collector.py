"""Crediting a thread's visible posts to a saved run's seats, on a real host and on scripted answers.

Every post, alias, record and answer here is synthetic.
"""

from __future__ import annotations

import json
from datetime import timedelta

import anyio
import pytest
from conftest import free_port
from mcp import types
from test_swarm import (
    NEW,
    PLAN,
    LosesReply,
    RecordedHost,
    as_role,
    board_rows,
    bridge_send,
    identities,
    saved_bytes,
    started_run,
    stored,
    workspace,  # noqa: F401 -- the real host fixture
)

from baton import remote
from baton.agents import Agent
from baton.cli.main import main
from baton.conversations import delivery
from baton.database import connection
from baton.errors import InvalidRequest
from baton.swarm import collector, receipts

BODY = "synthetic post body"


class Answers:
    """The real host behind a seat's bridge. It stores each send and the answer reaches the bridge."""

    def __init__(self, host, binding: str) -> None:
        self.host, self.binding = host, binding

    async def call_tool(self, name: str, arguments: dict) -> types.CallToolResult:
        sent = {**arguments, "token": self.binding}
        answer = await anyio.to_thread.run_sync(lambda: as_role(self.host, "guest", name, **sent))
        return types.CallToolResult(content=[], structured_content={"result": answer}, is_error=False)


def credited(report: dict) -> dict[int, list[str]]:
    return {seat["seat"]: [post["evidence"] for post in seat["posts"]] for seat in report["seats"]}


def test_posts_in_a_fixed_stretch_are_credited_to_the_seats_that_wrote_them_and_to_nobody_else(
    workspace,  # noqa: F811
    tmp_path,
    monkeypatch,
    capsys,
):
    north = workspace("north")
    made = as_role(north, "planner", "create_conversation", title="Open?", participants=["planner", "worker"])
    thread = made["conversation_id"]
    made = as_role(north, "planner", "create_conversation", title="Else", participants=["planner", "auditor"])
    other = made["conversation_id"]
    monkeypatch.setattr(delivery, "RATE_WINDOW", timedelta(0))  # the thread's hourly limit is not the subject
    # A long history from before the run, longer than any one page. No read below may reach into it.
    with connection(north.config.db_path) as db:
        for number in range(110):
            Agent(db, north.config, "planner").thread(thread).send(f"earlier {number}")
        anchor = db.execute(
            "SELECT id, conversation_seq AS seq FROM posts WHERE conversation_id = ? ORDER BY seq DESC LIMIT 1",
            (thread,),
        ).fetchone()
        anchor_seq, anchor_id = anchor["seq"], anchor["id"]
    assert anchor_seq >= 110

    record = tmp_path / "run"
    work = identities([{"id": f"part-{number}", "version": number} for number in (1, 2, 3)])
    recorder = receipts.create(record, agents=3, work=work, **PLAN)
    versions = [receipts.prompt_digest(f"the prompt of seat {number}") for number in (1, 2, 3)]
    recorder.assign("the prompt", versions)
    seats = {}
    for number in (1, 2, 3):
        bound = as_role(north, "guest", "claim_alias", name=f"swarm-0a1b2c3d-{number}", passphrase="synthetic words")
        recorder.admit(number)
        assert recorder.identity(number, bound["alias"], bound["code"]) and recorder.start(number, versions[number - 1])
        log = receipts.SendLog(recorder.seat_file(number, bound["alias_id"])["record"])
        seats[number] = (bound, log)
    outsider = as_role(north, "guest", "claim_alias", name="lane-a", passphrase="synthetic words")
    post = {"conversation_id": thread, "text": BODY}

    def outside_writes() -> None:
        as_role(north, "guest", "send_message", **post, token=outsider["binding_token"])
        as_role(north, "planner", "send_message", **post)

    # Seat 1 posts three times and loses one reply. Seat 2 stays quiet. Seat 3 posts and is then timed out.
    bound, log = seats[1]
    heard, lost = Answers(north, bound["binding_token"]), LosesReply(north, bound["binding_token"])
    assert not bridge_send(heard, log, post).is_error
    outside_writes()
    assert bridge_send(lost, log, post).is_error and not bridge_send(heard, log, post).is_error
    assert not bridge_send(heard, log, post | {"conversation_id": other}).is_error
    assert not bridge_send(Answers(north, seats[3][0]["binding_token"]), seats[3][1], post).is_error
    end = as_role(north, "planner", "read_history", conversation_id=thread, before_seq=10**6, limit=1)["next_seq"]
    # Appended after the fixed end, by a seat and by others.
    assert not bridge_send(heard, log, post).is_error
    outside_writes()
    recorder.settle(1, True)
    recorder.outcome(1, {"outcome": "completed", "seconds": 1.0})
    recorder.settle(2, False)
    recorder.outcome(2, {"outcome": "completed", "seconds": 1.0})
    recorder.settle(3, True)
    recorder.outcome(3, {"outcome": "timed_out", "seconds": 1.0})
    recorder.close()
    stored_rows, saved_files = board_rows(north), saved_bytes(record)

    calls: list[tuple[str, dict]] = []
    returned: list[int] = []

    def as_(role: str, base: str = north.base):
        def call(tool: str, arguments: dict):
            calls.append((tool, arguments))
            answer = remote.call(base, north.tokens[role], tool, arguments)
            if tool == "read_history":
                returned.extend(found["seq"] for found in answer["messages"])
            return answer

        return call

    fixed = dict(workspace="north", conversation_id=thread, anchor_seq=anchor_seq, anchor_id=anchor_id, through_seq=end)

    def pages(call, limit: int = 2, **changed) -> list[dict]:
        read, after = [], None
        while not read or after is not None:
            read.append(collector.collect(record, call, **(fixed | changed), after_seq=after, limit=limit))
            after = read[-1]["page"]["next_after_seq"]
            assert read[-1]["coverage"]["status"] != "failed"
        return read

    read = pages(as_("planner"))
    assert [page["coverage"]["status"] for page in read] == ["incomplete", "incomplete", "complete"]
    account = collector.total(read)
    assert account["coverage"] == {
        "status": "verified",
        "reasons": [],
        "gaps": [],
        "read_through_seq": end,
        "before_anchor": "not_read",
    }
    one, two, three = account["seats"]
    # Each seat's posts count once, with the proof each has. The lost reply's post is seat 1's by identity only.
    assert (one["posts"], one["evidence"]) == (3, {"committed_id": 2, "identity": 1})
    assert (one["sends"]["unknown"], one["committed_ids"], one["not_seen"]) == (1, 4, 2)  # the other thread, the append
    assert (two["posts"], two["outcome"], two["send_log"]) == (0, "completed", "complete")
    assert (three["posts"], three["outcome"], three["evidence"]["committed_id"]) == (1, "timed_out", 1)
    assert [seat["assignment_id"] for seat in account["seats"]] == ["part-1", "part-2", "part-3"]
    assert account["uncredited"] == {"other_writers": 2, "mismatched_seat": 0}
    assert end - anchor_seq == 6 > sum(seat["posts"] for seat in account["seats"])  # the delta overstates the run
    listed = [post["message_id"] for page in read for seat in page["seats"] for post in seat["posts"]]
    assert len(listed) == len(set(listed)) == 4
    assert collector.total([*read, read[-1]])["coverage"]["reasons"] == ["pages_out_of_order"]
    assert collector.total(read[:-1])["coverage"]["reasons"] == ["incomplete_pages"]

    # Every read stayed inside the stretch: three bounded calls a page, the anchor by its exact seq, no text.
    assert [tool for tool, _ in calls] == ["whoami", "read_history", "get_message"] * len(read)
    histories = [asked for tool, asked in calls if tool == "read_history"]
    assert all(asked["after_seq"] >= anchor_seq and asked["through_seq"] == end for asked in histories)
    lookups = [asked for tool, asked in calls if tool == "get_message"]
    assert lookups == [{"conversation_id": thread, "seq": anchor_seq}] * len(read)
    assert returned == sorted(set(returned)) and anchor_seq < returned[0] and returned[-1] == end
    assert BODY not in json.dumps([read, account]) and "earlier" not in json.dumps([read, account])

    # The command prints the same page.
    monkeypatch.setenv(remote.TOKEN_ENV, north.tokens["planner"])
    command = ["swarm", "collect", str(record), "--workspace", "north", "--conversation", thread]
    command += ["--anchor-seq", str(anchor_seq), "--through-seq", str(end), "--limit", "2"]
    assert main(["--host", north.base, *command, "--anchor-id", anchor_id]) == 0
    assert json.loads(capsys.readouterr().out) == read[0]
    assert main(["--host", north.base, *command, "--anchor-id", NEW]) == 1
    refused = json.loads(capsys.readouterr().out)
    assert (refused["error"], refused["coverage"]["reason"]) == ("swarm_uncollected", "anchor_changed")
    assert credited(refused) == {1: [], 2: [], 3: []}

    def failed(call, **changed) -> tuple[str, int]:
        before = len(calls)
        page = collector.collect(record, call, **(fixed | changed))
        assert page["coverage"]["status"] == "failed" and credited(page) == {1: [], 2: [], 3: []}
        assert page["page"]["next_after_seq"] == page["page"]["after_seq"] and page["uncredited"]["other_writers"] == 0
        return page["coverage"]["reason"], len(calls) - before

    # Each way of not knowing has its own word, and none of them reads as an empty stretch.
    assert failed(as_("planner"), workspace="south") == ("workspace_mismatch", 0)
    assert failed(as_("guest")) == ("not_persistent", 1)
    assert failed(as_("auditor")) == ("permission", 2)  # a persistent agent that is not in the thread
    assert failed(as_("planner"), anchor_id=NEW) == ("anchor_changed", 3)
    head = end + 3
    assert failed(as_("planner"), through_seq=head + 5, after_seq=head)[0] == "end_unavailable"
    assert failed(as_("planner", f"http://127.0.0.1:{free_port()}")) == ("host_unreachable", 1)
    # Nothing was written anywhere by any of it.
    assert (board_rows(north), saved_bytes(record)) == (stored_rows, saved_files)

    # A participant reads the same account until it is removed from the thread.
    assert collector.total(pages(as_("worker"), limit=100))["seats"] == account["seats"]
    with connection(north.config.db_path) as db:
        db.execute("DELETE FROM participants WHERE conversation_id = ? AND role = 'worker'", (thread,))
    assert failed(as_("worker")) == ("permission", 2)

    # A post that is no longer kept leaves a named gap, and the account is no longer a verified one.
    gone = read[0]["seats"][0]["posts"][0]
    with connection(north.config.db_path) as db:
        db.execute("DELETE FROM posts WHERE id = ?", (gone["message_id"],))
    gapped = collector.total(pages(as_("planner"), limit=100))
    assert gapped["coverage"]["gaps"] == [{"from_seq": gone["seq"], "to_seq": gone["seq"]}]
    assert (gapped["coverage"]["status"], gapped["coverage"]["reasons"]) == ("unverified", ["retention_gap"])
    assert gapped["seats"][0]["posts"] == 2
    with connection(north.config.db_path) as db:
        db.execute("DELETE FROM posts WHERE id = ?", (anchor_id,))
    assert failed(as_("planner")) == ("anchor_unavailable", 3)


def test_a_mismatched_seat_a_damaged_record_and_an_answer_that_is_not_whole_credit_nothing_they_cannot_show(
    tmp_path, monkeypatch
):
    record = tmp_path / "run"
    recorder, log = started_run(record)
    assert not bridge_send(RecordedHost(stored), log).is_error  # seat 1's log holds the host's ID for this post
    recorder.close()
    thread = "conv_" + "12" * 8
    fixed = dict(workspace="north", conversation_id=thread, anchor_seq=5, anchor_id="msg_" + "01" * 8, through_seq=9)

    def post(seq: int, seat: int | None, code: str = "a41c", message_id: str | None = None) -> dict:
        author = {"alias": f"swarm-0a1b2c3d-{seat}", "code": code, "alias_id": "synthetic"} if seat else {}
        found = {"seq": seq, "message_id": message_id or f"msg_{seq:016x}", "conversation_id": thread}
        return {**found, **author, "sender": "guest" if seat else "planner", "text": "synthetic"}

    def host(posts, me=None, anchor=None):
        def call(tool: str, arguments: dict):
            if tool == "whoami":
                return {"workspace": "north", "agent_kind": "persistent"} if me is None else me
            if tool == "get_message":
                return {"conversation_id": thread, "seq": 5, "message_id": fixed["anchor_id"]} | (anchor or {})
            if isinstance(posts, Exception):
                raise posts
            if not isinstance(posts, list):
                return posts
            return {"messages": posts, "next_seq": posts[-1]["seq"] if posts else 9, "retention_gaps": []}

        return call

    # Seat 1's alias under another code, and seat 1's committed ID under seat 2's name, are nobody's.
    shown = [post(6, 1, code="ffff"), post(7, 2, message_id=NEW), post(8, 2), post(9, None)]
    page = collector.collect(record, host(shown), **fixed)
    assert credited(page) == {1: [], 2: ["identity"]}
    assert page["uncredited"] == {
        "other_writers": 1,
        "mismatched_seat": [{"seq": 6, "message_id": shown[0]["message_id"]}, {"seq": 7, "message_id": NEW}],
    }
    assert collector.total([page])["coverage"]["reasons"] == ["mismatched_seat"]
    assert credited(collector.collect(record, host([post(6, 1, message_id=NEW)]), **fixed))[1] == ["committed_id"]
    quiet = collector.total([collector.collect(record, host([]), **fixed)])
    assert quiet["coverage"]["status"] == "verified" and [seat["posts"] for seat in quiet["seats"]] == [0, 0]

    def reason(*args, **kwargs) -> str:
        failed = collector.collect(record, host(*args, **kwargs), **fixed)
        assert failed["coverage"]["status"] == "failed" and credited(failed) == {1: [], 2: []}
        return failed["coverage"]["reason"]

    later, twice = [post(8, 2), post(10, 2)], [post(7, 2), post(8, 2, message_id=post(7, 2)["message_id"])]
    elsewhere = [post(8, 2) | {"conversation_id": "conv_" + "34" * 8}]
    for broken in (later, twice, elsewhere, [post(5, 2)], [post(8, 2), post(7, 2)], None, {"messages": [post(8, 2)]}):
        assert reason(broken) == "malformed_answer", broken
    assert reason([post(8, 2)], anchor={"seq": 6}) == "malformed_answer"
    assert reason(remote.RemoteRefusal("host_unreachable", "the-secret")) == "host_unreachable"  # a lost response
    assert reason(remote.RemoteRefusal("not_a_participant", "the-secret")) == "permission"
    assert reason(remote.RemoteRefusal("anything_else", "the-secret")) == "host_error"
    assert reason([post(8, 2)], me={"workspace": "south", "agent_kind": "persistent"}) == "workspace_mismatch"
    # A client that fails on what the host sent ends the page with a word, never with its own error.
    assert reason(json.JSONDecodeError("not JSON", "the-secret", 0)) == "malformed_answer"
    assert reason(KeyError("result")) == "malformed_answer" and reason(OSError("the-secret")) == "host_error"
    for field in ("alias", "code", "sender"):
        assert reason([post(8, 2) | {field: ["swarm-0a1b2c3d-2"]}]) == "malformed_answer", field

    # An ID that two seats' logs hold, and an alias that two seats share, are nobody's proof.
    twin = tmp_path / "twin"
    recorder, log = started_run(twin)
    second = receipts.SendLog(recorder.seat_file(2, "synthetic-alias-id")["record"])
    for one in (log, second):
        assert not bridge_send(RecordedHost(stored), one).is_error
    recorder.close()
    page = collector.collect(twin, host([post(8, 2, message_id=NEW), post(9, 2)]), **fixed)
    assert (credited(page), page["uncredited"]["mismatched_seat"]) == (
        {1: [], 2: ["identity"]},
        [{"seq": 8, "message_id": NEW}],
    )
    shared = receipts.inspect(record)
    shared["seats"][1] |= {name: shared["seats"][0][name] for name in ("alias", "code")}
    with monkeypatch.context() as patch:
        patch.setattr(receipts, "inspect", lambda value: shared)
        page = collector.collect(record, host([post(8, 1), post(9, 2)]), **fixed)
    assert (credited(page), page["uncredited"]) == (
        {1: [], 2: []},
        {"other_writers": 1, "mismatched_seat": [{"seq": 8, "message_id": post(8, 1)["message_id"]}]},
    )

    # Pages fold one at a time, and only pages that all read the same undamaged record are verified.
    early = collector.collect(record, host([post(6, 2)]), **fixed)
    late = collector.collect(record, host([post(9, 2)]), **fixed, after_seq=6)
    whole = collector.total(iter([early, late]))
    assert (whole["coverage"]["status"], [seat["posts"] for seat in whole["seats"]]) == ("verified", [0, 2])

    def reasons(*pages: dict) -> list[str]:
        account = collector.total(page for page in pages)
        assert account["coverage"]["status"] == "unverified"
        return account["coverage"]["reasons"]

    def changed(page: dict, edit) -> dict:
        copy = json.loads(json.dumps(page))
        edit(copy)
        return copy

    torn = changed(early, lambda page: page["run"].update(state="damaged", damaged_records=1))
    assert reasons(torn, late) == ["damaged_record", "record_changed"]  # damaged first, clean afterwards
    assert reasons(early, changed(late, lambda page: page["run"].update(state="damaged", damaged_records=1))) == [
        "record_changed",
        "damaged_record",
    ]
    assert reasons(early, changed(late, lambda page: page["seats"][1].update(code="ffff"))) == ["record_changed"]
    assert reasons(early, changed(late, lambda page: page["seats"][0]["sends"].update(unknown=1))) == ["record_changed"]
    again = changed(late, lambda page: page["seats"][1]["posts"][0].update(message_id=post(6, 2)["message_id"]))
    counted = collector.total([early, again])
    assert (counted["coverage"]["reasons"], counted["seats"][1]["posts"]) == (["duplicate_id"], 1)
    for broken in ({}, None, changed(late, lambda page: page["seats"][1].pop("posts")), late | {"page": 7}):
        assert reasons(early, broken) == ["malformed_page"], broken
        with pytest.raises(InvalidRequest):
            collector.total([broken, late])
    with pytest.raises(InvalidRequest):
        collector.total([])

    def stops_early():
        yield early
        yield early  # out of order, so nothing after it is asked for
        pytest.fail("a page was read past the one that ended the account")

    assert collector.total(stops_early())["coverage"]["reasons"] == ["pages_out_of_order"]

    # A host's page is held to its own bounds before any post is credited.
    def answered(posts: list[dict], *gaps: tuple[int, int]) -> dict:
        ranges = [{"from_seq": first, "to_seq": last} for first, last in gaps]
        return {"messages": posts, "next_seq": posts[-1]["seq"], "retention_gaps": ranges}

    assert reason(answered([post(8, 2)], (7, 6))) == "malformed_answer"  # a range that runs backwards
    assert reason(answered([post(8, 2)], (8, 8))) == "malformed_answer"  # a post both shown and not kept
    honest = collector.collect(record, host(answered([post(7, 2)], (6, 6), (8, 9))), **fixed)
    assert (honest["coverage"]["status"], honest["page"]["next_after_seq"], credited(honest)[2]) == (
        "incomplete",
        7,
        ["identity"],
    )
    assert honest["coverage"]["gaps"] == [{"from_seq": 6, "to_seq": 6}, {"from_seq": 8, "to_seq": 9}]
    crowded = collector.collect(record, host([post(6, 2), post(7, 2)]), **fixed, limit=1)
    assert (crowded["coverage"]["reason"], credited(crowded)) == ("malformed_answer", {1: [], 2: []})
    truthy = collector.collect(record, host([post(8, 2)], anchor={"seq": True}), **(fixed | {"anchor_seq": 1}))
    assert (truthy["coverage"]["reason"], credited(truthy)) == ("malformed_answer", {1: [], 2: []})

    # A page whose cursor, limit, gaps or counts disagree with themselves is not folded.
    edits = (
        lambda page: page["page"].update(read_through_seq=8),  # complete, short of the end
        lambda page: page["page"].update(next_after_seq=9),  # complete, and names a next page
        lambda page: page["page"].update(limit=0),
        lambda page: page["page"].update(after_seq=True),
        lambda page: page["coverage"].update(gaps=[{"from_seq": 9, "to_seq": 8}]),
        lambda page: page["coverage"].update(gaps=[{"from_seq": 9, "to_seq": 9}]),  # over a credited post
        lambda page: page["seats"][0]["posts"].append(page["seats"][1]["posts"][0] | {"message_id": NEW}),
        lambda page: page["uncredited"].update(other_writers=3),  # more posts than the stretch has room for
        lambda page: page["run"].pop("record_digest"),
    )
    for number, edit in enumerate(edits):
        assert reasons(early, changed(late, edit)) == ["malformed_page"], number
    for edit in (lambda page: page["coverage"].update(status="complete"), lambda page: page["page"].update(limit=0)):
        with pytest.raises(InvalidRequest):  # the reviewer's page: complete at 6 of 9, with a next page named
            collector.total([changed(early, edit)])

    # A started seat's send log that is damaged or gone leaves the run's line clean, and is still not verified.
    logs = tmp_path / "logs"
    started_run(logs)[0].close()
    with (logs / "sends-1.jsonl").open("a") as lines:
        lines.write("not a record line\n")
    (logs / "sends-2.jsonl").unlink()
    unlogged = collector.collect(logs, host([]), **fixed)
    assert unlogged["run"]["damaged_records"] == 0 and unlogged["coverage"]["status"] == "complete"
    assert [seat["send_log"] for seat in unlogged["seats"]] == ["damaged", "missing"]
    assert reasons(unlogged) == ["send_log_unverified"]

    # Two records that differ only in which ID a seat committed are told apart, and no ID is printed for it.
    other_id = "msg_" + "cd" * 8
    swapped = tmp_path / "swapped"
    recorder, log = started_run(swapped)
    assert not bridge_send(RecordedHost(lambda sent: stored(sent) | {"message_id": other_id}), log).is_error
    recorder.close()
    before = collector.collect(record, host([post(6, 1, message_id=NEW)]), **fixed)
    after = collector.collect(swapped, host([post(9, 1, message_id=other_id)]), **fixed, after_seq=6)
    assert [credited(page)[1] for page in (before, after)] == [["committed_id"], ["committed_id"]]
    same = [{name: held for name, held in page["seats"][0].items() if name != "posts"} for page in (before, after)]
    assert same[0] == same[1] and same[0]["committed_ids"] == 1  # every printed count agrees
    assert before["run"]["record_digest"] != after["run"]["record_digest"]
    assert reasons(before, after) == ["record_changed", "inconsistent_total"]
    assert collector.total([before, after])["seats"][0]["evidence"]["committed_id"] == 2
    unseen = json.dumps(collector.collect(record, host([]), **fixed))
    assert NEW not in unseen and "committed_id" in unseen  # the digest stands in for the IDs it covers

    def never(tool: str, arguments: dict):
        pytest.fail("a refused request reached for the host")

    wrong = ({"anchor_seq": 0}, {"through_seq": 4}, {"after_seq": 10}, {"limit": 101}, {"anchor_id": "msg_1"})
    for changed in (*wrong, {"conversation_id": "conv_1"}, {"anchor_seq": True}):
        with pytest.raises(InvalidRequest):
            collector.collect(record, never, **(fixed | changed))
    with pytest.raises(receipts.Unavailable):
        collector.collect(tmp_path / "missing", never, **fixed)

    # A damaged record is still read as far as it goes, and says so.
    with (record / "run.jsonl").open("a") as lines:
        lines.write("not a record line\n")
    damaged = collector.collect(record, host([post(9, 2)]), **fixed)
    assert (damaged["run"]["state"], credited(damaged)[2]) == ("damaged", ["identity"])
    assert collector.total([damaged])["coverage"]["reasons"] == ["damaged_record"]
