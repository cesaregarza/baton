"""The `seat-evidence/v1` view of a saved run: every planned seat, with execution apart from what it posted.

The mixed run goes through `launcher.launch` on a real local host and is read back through `receipts.inspect`.
Reports and pages come from `recovery.reconcile` and `collector.collect`. Everything here is synthetic.
"""

from __future__ import annotations

import hashlib
import json
import sys
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest
import test_swarm
from test_swarm import (
    ASKED,
    NEW,
    PLAN,
    POST,
    SEEN,
    LosesReply,
    RecordedHost,
    as_role,
    assigned_to,
    assignments_file,
    board_rows,
    board_thread,
    bridge_send,
    identities,
    saved_bytes,
    started_run,
    stored,
)
from test_swarm_adapter import FOUND, PROBE, SENDER, Probe, load_example, note_form, submitted
from test_swarm_send_proof import TWICE, Replies, replied

from baton import remote
from baton.cli.main import main
from baton.errors import InvalidRequest
from baton.swarm import bridge, collector, evidence, launcher, receipts, recovery, results
from baton.swarm.policy import Policy
from baton.swarm.providers import Turn
from baton.swarm.results import AssignedForm

workspace = test_swarm.workspace  # the fixture that starts a real host for one named workspace
isolate_queue = test_swarm.isolate_queue

THREAD, ANCHOR, OTHER = "conv_" + "12" * 8, "msg_" + "01" * 8, "msg_" + "cd" * 8
CHOSEN = POST | {"request_id": "20261220T000000Z-0123456789ab"}  # a send under the model's own request ID
UNREAD = {"coverage": None}


class Mixed(Probe):
    """`Probe`, whose first seat's client fails once its calls are made, and whose fourth hangs."""

    def turn(self, prepared: str, model: str, prompt: str, mcp_server: list[str]) -> Turn:
        made = super().turn(prepared, model, prompt, mcp_server)
        seat = json.loads(Path(mcp_server[-1]).read_text())["record"]["seat"]
        ending = {1: "\nsys.exit(3)\n", 4: "\nimport time\n\ntime.sleep(600)\n"}.get(seat, "")
        argv = [PROBE + ending if part == PROBE else part for part in made.argv]
        return Turn(argv, made.env, made.stdin)


def reconciled(record: Path, **found) -> dict:
    """What `swarm reconcile` reports when the host answers each question with `found`, or a bare unknown."""

    @asynccontextmanager
    async def connect():
        async def ask(asked: dict) -> dict:
            return {"status": "committed", **asked, **found} if found else {"status": "unknown"}

        yield ask

    return recovery.reconcile(record, connect)


def shown(seq: int, message_id: str, code: str = "a41c") -> dict:
    """A guest post as the host shows it, under seat 1's alias."""
    author = {"sender": "guest", "alias": "swarm-0a1b2c3d-1", "code": code}
    return {"seq": seq, "message_id": message_id, "conversation_id": THREAD, **author}


def collected(record: Path, *posts: dict, gaps: tuple = (), me: str = "north") -> dict:
    """The page `swarm collect` reads of seqs 6 to 9 of one thread, when the host shows `posts` there."""

    def call(tool: str, arguments: dict) -> dict:
        if tool == "whoami":
            return {"workspace": me, "agent_kind": "persistent"}
        if tool == "get_message":
            return {"conversation_id": THREAD, "seq": 5, "message_id": ANCHOR}
        reached = posts[-1]["seq"] if posts else 9
        return {"messages": list(posts), "next_seq": reached, "retention_gaps": list(gaps)}

    stretch = dict(conversation_id=THREAD, anchor_seq=5, anchor_id=ANCHOR, through_seq=9)
    return collector.collect(record, call, workspace="north", **stretch)


def changed(given: dict, edit) -> dict:
    """A copy of a report or page with one thing in it altered."""
    copy = json.loads(json.dumps(given))
    edit(copy)
    return copy


def first(report: dict) -> dict:
    """The first send a reconcile report lists."""
    return report["seats"][0]["sends"][0]


def test_a_mixed_run_keeps_each_seats_execution_apart_from_its_posts_before_and_after_host_proof(
    workspace, tmp_path, monkeypatch, capsys
):
    north = workspace("north")
    thread = board_thread(north)
    as_role(north, "planner", "send_message", conversation_id=thread, text="When is the bakery open?")
    anchor = as_role(north, "planner", "read_history", conversation_id=thread)["messages"][-1]
    asked = anchor["message_id"]
    work = [
        {"id": "answer", "version": 3, "task": "Answer the open question", "targets": [asked]},
        {"id": "idle", "version": 1, "task": "Wait for news"},
        {"id": "hours", "version": 4, "task": "Recheck the bakery hours", "targets": [asked]},
        {"id": "visit", "version": 2, "task": "Say how the visit went"},
    ]
    late = {"version": 2, "kind": "finding", "subject": asked}
    late["fields"] = {"day": "weekday", "opens": 7, "closes": 6}
    post = {"conversation_id": thread, "text": "synthetic finding"}
    calls = {
        "1": {"reply": ("send_message", post | {"reply_to": asked})},  # stored, and then the client fails
        "2": {},
        "3": {"checked": ("submit_result", {"result": json.dumps(late)})},  # the check turns it away
        "4": {"plain": ("send_message", post)},
    }
    lost: list[str] = []

    def lose_a_reply(seat_file: Path) -> None:
        """Before seat 4's client runs, its bridge sends one post whose reply never comes back."""
        seat = json.loads(seat_file.read_text())
        if seat["record"]["seat"] == 4:
            log = receipts.SendLog(seat["record"])
            lossy = LosesReply(north, seat["binding"])
            unheard, secrets = post | {"text": "synthetic lost post"}, (seat["bearer"], seat["binding"])
            assert anyio.run(bridge.recorded_send, lossy, log, unheard, secrets).is_error
            log.close()
            lost.append(lossy.answers[0]["message_id"])

    probe, record = Mixed(tmp_path / "notes", calls, lose_a_reply), tmp_path / "record"
    stop = threading.Event()

    def interrupt() -> None:
        """Stop the launch once the last seat's client has made its calls and hangs."""
        deadline = time.monotonic() + 120
        while len(list(probe.notes.glob("*.json"))) < 4 and time.monotonic() < deadline:
            if stop.wait(0.02):
                return
        stop.set()

    watcher = threading.Thread(target=interrupt)
    watcher.start()
    try:
        report = launcher.launch(
            north.base,
            north.tokens["guest"],
            workspace="north",
            provider="probe",
            client=probe,
            model="m",
            assignments=assignments_file(tmp_path / "tasks.json", "north", *work),
            goal="synthetic goal",
            concurrency=1,
            stop=stop,
            record=str(record),
            adapter=load_example("checked_results.py").CheckedResults(thread),
        )
    finally:
        stop.set()
        watcher.join()
    ended = [("failed", "turn_failed"), ("completed", None), ("completed", None), ("interrupted", None)]
    assert [(seat["outcome"], seat.get("reason")) for seat in report["seats"]] == ended
    answered = probe.note(report["seats"][0]["alias"])["answers"]["reply"]["message_id"]
    plain = probe.note(report["seats"][3]["alias"])["answers"]["plain"]["message_id"]
    board, files = board_rows(north), saved_bytes(record)

    # Read from the record alone, every planned seat is there with the work, alias and rules it was bound to.
    before = evidence.view(record)
    assert (before["view"], before["run"]["state"], before["released"]) == ("seat-evidence/v1", "finished", 0)
    assert before["provenance"] == {"record": "swarm_inspect", "reconciled": [], "collected": []}
    one, two, three, four = before["seats"]
    assert assigned_to(before["seats"]) == identities(work)
    assert [seat["alias"] for seat in before["seats"]] == [seat["alias"] for seat in report["seats"]]
    forms = [None, None, {"type": "opening-hours", "version": 2}, None]
    assert [seat["form"] for seat in before["seats"]] == forms
    assert (one["policy_revision"], three["policy_revision"]) == (None, "checked-results-1")
    endings = [(seat["execution"]["outcome"], seat["execution"]["reason"]) for seat in before["seats"]]
    assert endings == ended
    assert all(seat["coverage"] == "complete" and seat["gaps"] == [] for seat in before["seats"])
    # The post that was committed before the client failed is still that seat's post.
    assert [(held["message_id"], held["sources"]) for held in one["posts"]] == [(answered, ["local_receipt"])]
    assert one["uncertain"] == [] and one["posts"][0]["parent"] is None
    assert "parent" in before["unavailable"]
    # A clean turn that sent nothing holds empty lists. A result the check turned away is no send and no post.
    assert (two["intents"], two["posts"], two["uncertain"], two["rejected"]) == ([], [], [], None)
    assert (three["rejected"], three["intents"], three["posts"]) == (["failed_check"], [], [])
    # An unknown send and a confirmed one stand side by side under the interrupted seat.
    uncertain, sibling = four["intents"]
    assert (uncertain["local"], uncertain["stage"]) == ("unknown", "no_reply")
    assert (sibling["local"], sibling["stage"]) == ("confirmed", "answered")
    ordered = [uncertain["send"], sibling["send"]]
    assert four["attempts"] == {"ordered": ordered, "pre_validation": "unavailable"}
    assert [held["message_id"] for held in four["posts"]] == [plain]
    assert four["uncertain"] == [{"send": uncertain["send"], "stage": "no_reply", "host": None}]

    # The supervisor asks the host about the unknown send and reads the thread, and the view joins both.
    monkeypatch.setenv(remote.TOKEN_ENV, north.tokens["planner"])
    assert main(["--host", north.base, "swarm", "reconcile", str(record)]) == 0
    proof = json.loads(capsys.readouterr().out)
    history = as_role(north, "planner", "read_history", conversation_id=thread)["messages"]
    page = collector.collect(
        record,
        lambda tool, arguments: remote.call(north.base, north.tokens["planner"], tool, arguments),
        workspace="north",
        conversation_id=thread,
        anchor_seq=anchor["seq"],
        anchor_id=asked,
        through_seq=history[-1]["seq"],
    )
    assert page["coverage"]["status"] == "complete"
    after = evidence.view(record, reconciled=[proof, proof], collected=[page])
    whole = {"use": "joined", "coverage": "complete"}
    assert after["provenance"]["reconciled"] == [whole, whole]
    assert after["provenance"]["collected"] == [whole | {"gaps": [], "mismatched_seat": 0, "record_changed": False}]
    # Nothing about how any client ended has changed, and the local unknown is kept beside the host's proof.
    assert [seat["execution"] for seat in after["seats"]] == [seat["execution"] for seat in before["seats"]]
    found = after["seats"][3]
    assert (found["intents"][0]["local"], found["intents"][0]["host"]["message_id"]) == ("unknown", lost[0])
    assert (found["uncertain"], found["alias_only"], found["conflicts"]) == ([], [], [])
    assert [(held["message_id"], held["sources"]) for held in found["posts"]] == [
        (lost[0], ["host_reconcile", "collected_page"]),
        (plain, ["local_receipt", "collected_page"]),
    ]
    # Each message is listed once, at the place the board gives it, and nothing was written to get there.
    posts = [held for seat in after["seats"] for held in seat["posts"]]
    placed = {held["message_id"]: (held["conversation_id"], held["seq"]) for held in posts}
    places = {each["message_id"]: (thread, each["seq"]) for each in history}
    assert placed == {name: places[name] for name in (answered, lost[0], plain)} and len(posts) == 3
    assert all(seat["gaps"] == [] for seat in after["seats"])
    assert (board_rows(north), saved_bytes(record)) == (board, files)
    assert evidence.view(record, reconciled=[proof, proof], collected=[page]) == after
    assert evidence.view(record) == before
    printed = json.dumps([before, after])
    for private in (*north.tokens.values(), north.base, "synthetic", "bakery", "closes", "request_id"):
        assert private not in printed, private


def test_host_proof_settles_only_the_send_it_was_asked_about_and_every_gap_is_named(tmp_path):
    record = tmp_path / "run"
    recorder, log = started_run(record)  # a launch with no assignments, whose launcher saved no outcome
    for host, post in ((RecordedHost(), POST), (RecordedHost(), CHOSEN), (RecordedHost(stored), POST)):
        bridge_send(host, log, post)
    recorder.close()
    plain = evidence.view(record)
    one, two = plain["seats"]
    lost, chosen, kept = one["intents"]
    assert [sent["local"] for sent in one["intents"]] == ["unknown", "unknown", "confirmed"]
    # No assignment, policy, form or selection is made up for a launch that had none, and no outcome either.
    unbound = ("assignment_id", "assignment_version", "targets", "policy_revision", "form", "selection")
    assert all(seat[name] is None for seat in plain["seats"] for name in unbound)
    assert (one["workspace"], one["run"]) == ("north", "0a1b2c3d")
    assert (one["alias"], one["code"]) == ("swarm-0a1b2c3d-1", "a41c")
    ran = {"state": "may_have_started", "start": receipts.prompt_digest("the prompt"), "outcome": None}
    assert one["execution"] == ran | {"reason": None, "seconds": None, "settled": None}
    assert one["gaps"] == two["gaps"] == ["execution_uncertain", "send_log_incomplete"]
    assert (two["intents"], two["rejected"], two["blocked_writes"], two["inspections"]) == ([], None, None, [])
    assert [post["message_id"] for post in one["posts"]] == [NEW]
    unsettled = [{"send": sent["send"], "stage": "no_reply", "host": None} for sent in (lost, chosen)]
    assert (one["uncertain"], one["alias_only"], one["conflicts"]) == (unsettled, [], [])
    unasked = unsettled[1] | {"host": "explicit_request_id"}  # the host is never asked about a chosen request ID

    def read(*reports) -> tuple[dict, list]:
        seen = evidence.view(record, reconciled=reports)
        return seen["seats"][0], seen["provenance"]["reconciled"]

    # Exact proof, with the request ID the bridge made, settles its one send however often it is repeated.
    place = {"message_id": OTHER, "conversation_id": THREAD, "seq": 7}
    proof = reconciled(record, **place)
    committed = {"status": "committed", **place}
    assert first(proof)["request_id"] and first(proof)["host"] == committed
    whole = {"use": "joined", "coverage": "complete"}
    seat, used = read(proof, proof)
    assert (used, seat["uncertain"], seat["gaps"]) == ([whole, whole], [unasked], one["gaps"])
    assert seat["execution"] == one["execution"]
    assert (seat["intents"][0]["local"], seat["intents"][0]["host"]) == ("unknown", committed)
    assert [(post["message_id"], post["sends"], post["seq"]) for post in seat["posts"]] == [
        (OTHER, [lost["send"]], 7),
        (NEW, [kept["send"]], None),
    ]
    assert first(proof)["request_id"] not in json.dumps(seat)
    # A report that covers only part of the run's unknown sends is still joined, and says so.
    partial = changed(proof, lambda made: made["page"].update(next_offset=1))
    assert read(partial)[1] == [whole | {"coverage": "incomplete"}]

    # Proof of another workspace or run is not read at all.
    south = changed(proof, lambda made: made["run"].update(workspace="south"))
    another = changed(proof, lambda made: made["run"].update(id="ffffffff"))
    outside = [UNREAD | {"use": "workspace_mismatch"}, UNREAD | {"use": "run_mismatch"}]
    assert read(south, another) == (one, outside)
    # Proof under another seat, alias, code, key, hash, request ID or digest settles nothing.
    apart = [
        lambda made: first(made).update(digest="0" * 64),
        lambda made: first(made).update(request="0" * 64),
        lambda made: first(made).update(send="0" * 16),
        lambda made: first(made).update(request_id="20261220T000000Z-000000000000"),
        lambda made: first(made).update(request_id=None),
        lambda made: made["seats"][0].update(alias="swarm-0a1b2c3d-2"),
        lambda made: made["seats"][0].update(code="ffff"),
        lambda made: made["seats"][0].update(seat=2),
        lambda made: made["seats"][0].update(seat=9),
    ]
    for number, edit in enumerate(apart):
        seat, used = read(changed(proof, edit))
        assert (used[0]["use"], seat["posts"]) == ("unmatched", one["posts"]), number
        assert seat["uncertain"][0] == unsettled[0], number
    assert read(changed(proof, apart[0]))[0]["gaps"][-1] == "proof_unmatched"
    # Nor does proof for a request ID the model chose, and the sound entry beside it is still joined.
    forged = changed(proof, lambda made: made["seats"][0]["sends"][1].update(host=committed))
    seat, used = read(forged)
    assert (used[0]["use"], seat["gaps"][-1]) == ("unmatched", "proof_unmatched")
    assert seat["uncertain"] == [unsettled[1]] and len(seat["posts"]) == 2

    # Only the host's whole proof counts. One entry that is not whole is a gap, and its siblings are kept.
    extra = [{"reason": "not_proven"}, {"error": "forbidden"}, {"digest": lost["digest"]}]
    wrong = [{"seq": 0}, {"seq": 2**63}, {"seq": True}, {"message_id": "msg_1"}, {"status": "stored"}]
    for number, more in enumerate(extra + wrong):
        seat, used = read(changed(proof, lambda made, more=more: first(made)["host"].update(more)))
        assert (used[0]["use"], seat["gaps"][-1]) == ("malformed_entry", "proof_malformed"), number
        assert (seat["uncertain"], seat["posts"]) == ([unsettled[0], unasked], one["posts"]), number
    seat, used = read(changed(proof, lambda made: made["seats"][0]["sends"].append(7)))
    assert (used[0]["use"], seat["uncertain"]) == ("malformed_entry", [unasked])
    # A report whose own header is not whole is not read at all.
    headers = [
        lambda made: made.update(schema=2),
        lambda made: made.update(seats={}),
        lambda made: made.pop("page"),
        lambda made: made["host"].pop("failure"),
    ]
    for number, edit in enumerate(headers):
        assert read(changed(proof, edit)) == (one, [UNREAD | {"use": "malformed"}]), number
    assert read(None) == (one, [UNREAD | {"use": "malformed"}])

    # A host's unknown settles nothing whatever its reason, and a later one never takes a proof back.
    unproven = reconciled(record)
    seat, _ = read(unproven)
    assert [sent["host"] for sent in seat["uncertain"]] == ["not_proven", "explicit_request_id"]
    assert seat["posts"] == one["posts"]
    odd = changed(unproven, lambda made: first(made)["host"].update(reason="the-secret"))
    assert read(odd)[0]["uncertain"][0]["host"] == "host_error"
    assert read(unproven, proof, unproven)[0]["uncertain"] == [unasked]
    # Two answers that place one send differently prove neither, and the confirmed sibling is still listed.
    seat, _ = read(proof, reconciled(record, **(place | {"seq": 8})))
    assert (seat["intents"][0]["host"], seat["uncertain"][0]["host"]) == ({"status": "conflict"}, "conflict")
    assert (seat["gaps"][-1], seat["posts"]) == ("proof_conflict", one["posts"])

    # A seat whose launcher saved that no client ran settles nothing, whatever a report says of its send.
    idle = tmp_path / "idle"
    recorder, log = started_run(idle, seats=1)
    assert bridge_send(RecordedHost(), log).is_error
    assert recorder.outcome(1, {"outcome": "failed", "reason": "client_not_started"})
    recorder.close()
    unusable = reconciled(idle, **place)
    assert first(unusable)["host"] == {"status": "unknown", "reason": "unusable_record"}
    seen = evidence.view(idle, reconciled=[changed(unusable, lambda made: first(made).update(host=committed))])
    assert seen["provenance"]["reconciled"][0]["use"] == "unmatched"
    assert (seen["seats"][0]["posts"], len(seen["seats"][0]["uncertain"])) == ([], 1)

    def pages(*given, proofs=()) -> tuple[dict, list]:
        seen = evidence.view(record, reconciled=proofs, collected=given)
        return seen["seats"][0], seen["provenance"]["collected"]

    # A post that is the seat's by alias and code alone is listed once, apart, and settles no request.
    read_whole = whole | {"gaps": [], "mismatched_seat": 0, "record_changed": False}
    there = {"message_id": OTHER, "conversation_id": THREAD, "seq": 9}
    visible = collected(record, shown(9, OTHER))
    seat, used = pages(visible, visible)
    assert (used, seat["alias_only"]) == ([read_whole, read_whole], [there])
    assert (seat["posts"], seat["uncertain"]) == (one["posts"], one["uncertain"])
    # A partial page with a retention gap says so. Two places for one message leave it nowhere, in either order.
    gap = {"from_seq": 9, "to_seq": 9}
    moved = collected(record, shown(8, OTHER), gaps=(gap,))
    for given in ((visible, moved), (moved, visible)):
        seat, used = pages(*given)
        assert seat["alias_only"] == [there | {"conversation_id": None, "seq": None}], given
        assert seat["gaps"][-1] == "proof_conflict", given
    assert used == [read_whole | {"coverage": "incomplete", "gaps": [gap]}, read_whole]
    # Of a gap only its two numbers are kept, whatever else the page holds beside them.
    noted = changed(moved, lambda made: made["coverage"]["gaps"][0].update(note="canary-secret"))
    told = pages(noted)
    assert told[1][0]["gaps"] == [gap] and "canary-secret" not in json.dumps(told)
    # Beside exact proof a page gives the post its place. A page that gives another leaves the post unplaced.
    both = collected(record, shown(7, OTHER), shown(9, NEW))
    seat, _ = pages(both, proofs=[proof])
    assert seat["alias_only"] == []
    assert [(post["seq"], post["sources"]) for post in seat["posts"]] == [
        (7, ["host_reconcile", "collected_page"]),
        (9, ["local_receipt", "collected_page"]),
    ]
    seat, _ = pages(visible, proofs=[proof])
    assert (seat["gaps"][-1], seat["posts"][0]["seq"], len(seat["posts"])) == ("proof_conflict", None, 2)
    # A page that read another state of the record, failed its check or is not this run's says which.
    assert pages(collected(idle, shown(9, OTHER)))[1] == [read_whole | {"record_changed": True}]
    failed = collected(record, shown(9, OTHER), me="south")
    assert pages(failed) == (one, [read_whole | {"use": "failed_page", "coverage": "failed"}])
    south = changed(visible, lambda made: made["run"].update(workspace="south"))
    broken = changed(visible, lambda made: made.update(page=7))
    assert pages(south, broken) == (one, [UNREAD | {"use": "workspace_mismatch"}, UNREAD | {"use": "malformed"}])
    # One post that fits nothing, or is not whole, is a gap of its own and its sibling keeps its place.
    claimed = changed(visible, lambda made: made["seats"][0]["posts"][0].update(evidence="committed_id"))
    seat, used = pages(claimed)
    assert (used[0]["use"], seat["gaps"][-1], seat["alias_only"]) == ("unmatched", "proof_unmatched", [])
    torn = changed(both, lambda made: made["seats"][0]["posts"][0].update(message_id="msg_1"))
    seat, used = pages(torn)
    assert (used[0]["use"], seat["gaps"][-1]) == ("malformed_entry", "proof_malformed")
    assert (seat["alias_only"], seat["posts"][0]["seq"]) == ([], 9)
    # A message the board shows under another author, or that two seats hold, is nobody's post.
    # One that no seat holds is counted on its page and named nowhere, so the page does not read as an empty one.
    told = pages(collected(record, shown(9, OTHER, code="ffff")))
    assert told == (one, [read_whole | {"mismatched_seat": 1}]) and OTHER not in json.dumps(told)
    seat, used = pages(collected(record, shown(9, NEW, code="ffff")))
    assert (seat["posts"], seat["gaps"][-1], used[0]["mismatched_seat"]) == ([], "proof_conflict", 1)
    assert [(held["message_id"], held["sources"]) for held in seat["conflicts"]] == [(NEW, ["local_receipt"])]
    twin = tmp_path / "twin"
    recorder, log = started_run(twin)
    for each in (log, receipts.SendLog(recorder.seat_file(2, "synthetic-alias-id")["record"])):
        assert not bridge_send(RecordedHost(stored), each).is_error
    recorder.close()
    for seat in evidence.view(twin)["seats"]:
        assert (seat["posts"], seat["gaps"][-1]) == ([], "proof_conflict")
        assert [held["message_id"] for held in seat["conflicts"]] == [NEW]

    # A result that passed its form is not a post until something proves the commit.
    formed = tmp_path / "formed"
    recorder, log = started_run(formed, seats=1)
    assert submitted(RecordedHost(), log, note_form(), FOUND) is not None
    log.close()
    recorder.close()
    [seat] = evidence.view(formed)["seats"]
    [sent] = seat["intents"]
    assert (sent["form"], sent["local"], seat["posts"], len(seat["uncertain"])) == ("validated", "unknown", [], 1)
    assert (lost["form"], kept["form"]) == (None, None)

    # A log from before `saved` lines and stages reads as it did, with what it never held left null.
    old = tmp_path / "old"
    recorder, log = started_run(old, seats=1)
    assert not bridge_send(RecordedHost(stored), log).is_error and bridge_send(RecordedHost(), log).is_error
    recorder.close()
    path = old / "sends-1.jsonl"
    lines = [line for line in path.read_bytes().splitlines(keepends=True) if b'"event":"saved"' not in line]
    path.write_bytes(b"".join(lines).replace(b',"saves":true', b"").replace(b',"stage":"no_reply"', b""))
    [seat] = evidence.view(old)["seats"]
    stages = [("confirmed", "answered"), ("unknown", "unestablished")]
    assert [(sent["local"], sent["stage"]) for sent in seat["intents"]] == stages
    assert (seat["inspections"], seat["blocked_writes"], seat["execution"]["settled"]) == ([], None, None)

    # A damaged send log and a missing one are named for their own seats, and the proven post beside them stays.
    logs = tmp_path / "logs"
    recorder, log = started_run(logs)
    assert not bridge_send(RecordedHost(stored), log).is_error
    recorder.close()
    with (logs / "sends-1.jsonl").open("a") as added:
        added.write("not a record line\n")
    (logs / "sends-2.jsonl").unlink()
    torn, gone = evidence.view(logs)["seats"]
    assert (torn["coverage"], torn["gaps"]) == ("damaged", ["execution_uncertain", "send_log_damaged"])
    assert (gone["coverage"], gone["gaps"]) == ("missing", ["execution_uncertain", "send_log_missing"])
    assert [post["message_id"] for post in torn["posts"]] == [NEW]
    with (logs / "run.jsonl").open("a") as added:
        added.write("not a record line\n")
    damaged = evidence.view(logs)
    assert damaged["run"]["state"] == "damaged"
    assert all(seat["gaps"][0] == "record_damaged" for seat in damaged["seats"])
    with pytest.raises(receipts.Unavailable):
        evidence.view(tmp_path / "missing")

    # An assigned run that lost one seat's binding gives that seat no assignment and no start, and says so.
    part = tmp_path / "part"
    work = identities([{"id": "part-1", "version": 1}, {"id": "part-2", "version": 3, "targets": [SEEN]}])
    receipts.create(part, agents=2, work=work, **PLAN).close()
    planned, _, second = (part / "run.jsonl").read_bytes().splitlines(keepends=True)
    (part / "run.jsonl").write_bytes(planned + second)
    unnamed, named = evidence.view(part)["seats"]
    assert (unnamed["assignment_id"], unnamed["targets"]) == (None, None)
    assert assigned_to([named]) == work[1:]
    assert unnamed["gaps"] == ["record_damaged", "assignment_missing", "execution_uncertain"]
    assert (named["execution"]["start"], named["coverage"], named["alias"]) == (None, "no_log", None)


def test_inspections_selection_and_blocked_writes_are_kept_with_the_inspector_each_was_saved_under(tmp_path):
    record = tmp_path / "run"
    work = identities([{"id": "part-1", "version": 1}, {"id": "part-2", "version": 2}])
    work = [one | {"selection": word} for one, word in zip(work, ("choice", "assigned"), strict=True)]
    recorder = receipts.create(record, agents=2, work=work, **PLAN)
    own = [receipts.prompt_digest(f"the prompt of seat {number}") for number in (1, 2)]
    recorder.assign("the prompt", own)
    question = {"message_id": ASKED, "resolution_seen": SEEN}
    post = {"message_id": ASKED, "conversation_id": "conv_1", "seq": 4, "text": "private words"}
    post["resolution"] = {"state": "open", "by": {"message_id": SEEN, "seq": 6}}
    receipt = {"observation_id": "obs_" + "0a" * 16, **question, "post": post}
    host, secrets = Replies(lambda sent: replied(receipt)), ("the-binding",)
    for number in (1, 2):
        recorder.admit(number)
        assert recorder.identity(number, f"swarm-0a1b2c3d-{number}", "a41c")
        assert recorder.start(number, own[number - 1])
        log = receipts.SendLog(recorder.seat_file(number, f"synthetic-alias-{number}")["record"])
        # Both seats inspect the same open question through their bridges, and the host gives one observation.
        asked = question | {"conversation_id": "conv_1"}
        assert not anyio.run(bridge.inspect, host, log, asked, secrets).is_error
        if number == 1:  # and the first then tries a write that its bridge refuses
            unreadable = POST | {"references": TWICE}
            told = anyio.run(bridge.recorded_send, host, log, unreadable, secrets, None, log)
            assert told.content[0].text == bridge.UNREADABLE
        log.close()
        recorder.settle(number, False)
        assert recorder.outcome(number, {"outcome": "completed"})
    assert recorder.note("finished")
    recorder.close()

    seen = evidence.view(record)
    one, two = seen["seats"]
    assert seen["run"]["state"] == "finished"
    assert [seat["selection"] for seat in seen["seats"]] == ["choice", "assigned"]
    assert (one["blocked_writes"], two["blocked_writes"]) == (1, None)
    kept = {"observation": receipt["observation_id"], "message_id": ASKED, "opening": SEEN, "reply_path": None}
    for number, seat in enumerate(seen["seats"], 1):
        inspector = receipts.inspector_digest(f"synthetic-alias-{number}")
        assert seat["inspections"] == [kept | {"inspector": inspector}]
        assert (seat["intents"], seat["posts"], seat["coverage"]) == ([], [], "complete")
        # One observation under two inspectors is told apart and marked, for both seats.
        assert seat["gaps"] == ["inspection_conflict"]
    assert "private words" not in json.dumps(seen) and "synthetic-alias" not in json.dumps(seen)


# What a schema-2 record binds each seat to in these scenarios: `note_form`'s own assignment, policy and form.
BOUND = {"assignment_id": "visit-1", "assignment_version": 4, "targets": [SEEN], "policy_revision": "r"}
BOUND |= {"result_type": "visit-note", "result_version": 3}
CUT_OFF = json.dumps(FOUND)[:-1]  # a result that is not whole


def limits_of(form: AssignedForm | None) -> dict:
    """The policy and form a seat's private file holds for `form`, as the launcher writes and seals them."""
    if form is None:
        return {}
    reads = Policy(form.revision, tools=["whoami"], conversation=form.conversation)
    return {"policy": reads.seat_file(), "form": form.seat_file()}


def bridge_of(recorder: receipts.Recorder, form: AssignedForm | None, seat: int = 1) -> receipts.SendLog:
    """The seat's bridge as it starts with `form` in its private file, whatever the record sealed."""
    return receipts.SendLog(recorder.seat_file(seat, "synthetic-alias-id")["record"], limits_of(form))


def ordered_run(
    path: Path, form: AssignedForm, seats: int = 1, schema: int = receipts.ATTEMPTS
) -> tuple[receipts.Recorder, receipts.SendLog]:
    """A record that orders attempts and seals `form` for every seat, all bound and started, and seat 1's bridge."""
    work = [BOUND | {"limits": receipts.limits_digest(limits_of(form))}] * seats
    recorder = receipts.create(path, agents=seats, work=work, schema=schema, **PLAN)
    own = [receipts.prompt_digest(f"the prompt of seat {number}") for number in range(1, seats + 1)]
    recorder.assign("the prompt", own)
    for number, digest in enumerate(own, 1):
        recorder.admit(number)
        assert recorder.identity(number, f"swarm-0a1b2c3d-{number}", "a41c") and recorder.start(number, digest)
    return recorder, bridge_of(recorder, form)


def events(record: Path) -> list[str]:
    return [line["event"] for line in lines(record)]


def lines(record: Path, seat: int = 1) -> list[dict]:
    return [json.loads(line) for line in (record / f"sends-{seat}.jsonl").read_text().splitlines()]


def rewrite(record: Path, kept: list[dict]) -> None:
    """Leave seat 1's send log holding exactly these lines, as a death or a hand on the file would."""
    text = "".join(json.dumps(line, separators=(",", ":")) + "\n" for line in kept)
    (record / "sends-1.jsonl").write_text(text)


def seat_of(record: Path, number: int = 1) -> dict:
    return receipts.inspect(record)["seats"][number - 1]


def ends(record: Path) -> list[str]:
    return [one["outcome"] for one in seat_of(record)["attempts"]]


def test_an_ordered_record_saves_each_attempt_before_it_is_validated_and_no_gap_reads_as_silence(tmp_path, monkeypatch):
    form, once = note_form(), note_form(corrections=1)

    # A rejection with no inspection beside it: the attempt is on disk before the result is read, and the close
    # counts both lines.
    record = tmp_path / "rejected"
    recorder, log = ordered_run(record, form)
    host, accept, on_disk = RecordedHost(stored), AssignedForm.accept, []

    def watched(self, given):
        on_disk.append(events(record))
        return accept(self, given)

    with monkeypatch.context() as patch:
        patch.setattr(AssignedForm, "accept", watched)
        assert json.loads(submitted(host, log, form, CUT_OFF))["problem"] == "unreadable"
    log.close()
    recorder.settle(1, False)
    assert recorder.outcome(1, {"outcome": "completed"}) and recorder.note("finished")
    recorder.close()
    whole = lines(record)
    assert on_disk == [["opened", "attempt"]] and host.calls == []
    assert events(record) == ["opened", "attempt", "rejected", "closed"]
    counts = {"sends": 0, "notes": 1, "attempts": 1, "log": receipts.log_digest(whole[:-1])}
    assert {name: whole[-1][name] for name in counts} == counts
    saved = receipts.inspect(record)
    [tried] = saved["seats"][0]["attempts"]
    assert (saved["run"]["record_schema"], saved["seats"][0]["send_log"]) == (receipts.ATTEMPTS, "complete")
    seen = evidence.view(record)
    [seat] = seen["seats"]
    entry = {"attempt": 1, "at": tried["at"], "outcome": "rejected", "problem": "unreadable", "send": None}
    assert seat["attempts"] == {"ordered": [], "pre_validation": "recorded", "entries": [entry], "coverage": "complete"}
    assert (seat["gaps"], seat["reads"], seat["rejected"]) == ([], [], ["unreadable"])
    assert "pre_validation_attempts" not in seen["unavailable"]
    # A reader that does not know the schema refuses the record whole.
    with monkeypatch.context() as patch:
        patch.setattr(receipts, "SCHEMAS", (receipts.SCHEMA,))
        with pytest.raises(receipts.Unavailable):
            receipts.inspect(record)
    # A removed, repeated or contradicted rejection, a torn line and a missing log each leave no whole account.
    ended_twice = {name: value for name, value in whole[2].items() if name != "problem"} | {"event": "blocked"}
    for kept in (whole[:2] + whole[3:], whole[:3] + whole[2:], whole[:3] + [ended_twice] + whole[3:]):
        rewrite(record, kept)
        [seat] = evidence.view(record)["seats"]
        assert (seat["coverage"], seat["attempts"]["coverage"]) == ("damaged", "incomplete")
        assert "send_log_damaged" in seat["gaps"]
    rewrite(record, whole)
    assert seat_of(record)["send_log"] == "complete"
    (record / "sends-1.jsonl").write_text((record / "sends-1.jsonl").read_text()[:-9])
    assert seat_of(record)["send_log"] == "damaged"
    (record / "sends-1.jsonl").unlink()
    [seat] = evidence.view(record)["seats"]
    assert (seat["coverage"], seat["attempts"]["pre_validation"]) == ("missing", "unavailable")
    assert "send_log_missing" in seat["gaps"] and "reads" not in seat

    # One inspection made twice is two lines and one receipt. A third copy of it in the place of a refused write
    # keeps every count, and the close still does not cover the log.
    record = tmp_path / "substituted"
    recorder, log = ordered_run(record, form)
    question = {"message_id": ASKED, "resolution_seen": SEEN}
    post = {"message_id": ASKED, "conversation_id": "conv_1", "seq": 4, "text": "private words"}
    post["resolution"] = {"state": "open", "by": {"message_id": SEEN, "seq": 6}}
    looks = Replies(lambda sent: replied({"observation_id": "obs_" + "0a" * 16, **question, "post": post}))
    for _ in "12":
        assert not anyio.run(bridge.inspect, looks, log, question, ("the-binding",)).is_error
    assert log.blocked()
    log.close()
    recorder.settle(1, False)
    recorder.close()
    whole = lines(record)
    assert events(record) == ["opened", "inspected", "inspected", "blocked", "closed"]
    assert (seat_of(record)["send_log"], len(seat_of(record)["inspections"])) == ("complete", 1)
    rewrite(record, [*whole[:3], whole[2], whole[4]])
    assert (whole[4]["notes"], seat_of(record)["send_log"]) == (3, "damaged")

    # A bridge that died while it validated leaves an attempt with no end. It uses a correction on the way back,
    # and the turn is never whole evidence.
    record = tmp_path / "died"
    recorder, log = ordered_run(record, once)
    assert log.attempt() == 1
    log.close()
    log = bridge_of(recorder, once)
    assert json.loads(submitted(host, log, once, {}))["attempts_left"] == 0
    assert submitted(host, log, once, FOUND) == bridge.SPENT and host.calls == []
    log.close()
    recorder.settle(1, False)
    assert not recorder.saved  # a close over an unfinished attempt is not clean
    assert ends(record) == ["interrupted", "rejected", "blocked"]
    [seat] = evidence.view(record)["seats"]
    assert (seat["coverage"], seat["attempts"]["coverage"], seat["blocked_writes"]) == ("incomplete", "incomplete", 1)
    assert {"attempts_unfinished", "send_log_incomplete"} <= set(seat["gaps"])

    # A refusal whose own line could not be saved is an attempt with no end, and nothing reached the host.
    record = tmp_path / "lost-refusal"
    recorder, log = ordered_run(record, form)
    append = receipts._append

    def full_disk(fd: int, *saved: dict) -> None:
        if saved[0]["event"] == "rejected":
            raise OSError("no room")
        append(fd, *saved)

    with monkeypatch.context() as patch:
        patch.setattr(receipts, "_append", full_disk)
        assert submitted(host, log, form, CUT_OFF) == bridge.NOT_SAVED
    assert (seat_of(record)["send_log"], ends(record), host.calls) == ("failed", ["interrupted"], [])
    recorder.close()

    # A bridge that died once its intent was saved leaves an attempt that says only that, and an unknown send,
    # whether or not the host was reached. A second call sends nothing, and the host's later proof changes
    # neither the attempt nor the local unknown.
    record = tmp_path / "committed"
    recorder, log = ordered_run(record, form)
    assert submitted(host, log, form, FOUND) is None and len(host.calls) == 1
    log.close()
    rewrite(record, [line for line in lines(record) if line["event"] not in ("result", "saved")])
    log = bridge_of(recorder, form)
    assert submitted(host, log, form, FOUND) == bridge.SETTLED and len(host.calls) == 1
    log.close()
    recorder.settle(1, True)
    assert recorder.outcome(1, {"outcome": "interrupted"})
    recorder.close()
    [before] = evidence.view(record)["seats"]
    [intent] = before["intents"]
    kept, blocked = before["attempts"]["entries"]
    assert (kept["outcome"], kept["send"], blocked["outcome"]) == ("intent_saved", intent["send"], "blocked")
    assert (intent["local"], intent["form"]) == ("unknown", "validated")  # the form passed, and that is no commit
    assert intent["stage"] == "unestablished"  # and the record cannot say the host was ever called
    assert (before["posts"], len(before["uncertain"])) == ([], 1)
    assert (before["gaps"], before["attempts"]["coverage"]) == (["send_log_incomplete"], "incomplete")
    proof = reconciled(record, message_id=NEW, conversation_id=THREAD, seq=7)
    [after] = evidence.view(record, reconciled=[proof])["seats"]
    assert (after["attempts"], after["intents"][0]["local"]) == (before["attempts"], "unknown")
    assert after["intents"][0]["host"]["status"] == "committed" and after["uncertain"] == []
    assert [post["message_id"] for post in after["posts"]] == [NEW] and len(host.calls) == 1

    # A record from before attempts is written and read as it was, with its attempts still unavailable.
    record = tmp_path / "historical"
    recorder, log = started_run(record, seats=1)
    assert json.loads(submitted(host, log, form, CUT_OFF))["problem"] == "unreadable"
    log.close()
    recorder.settle(1, False)
    recorder.close()
    assert events(record) == ["opened", "rejected", "closed"]
    assert not {"notes", "attempts", "log", "schema"} & (lines(record)[-1].keys() | lines(record)[0].keys())
    saved = receipts.inspect(record)
    assert saved["seats"][0]["send_log"] == "complete" and "record_schema" not in saved["run"]
    assert not {"attempts", "reads"} & saved["seats"][0].keys()
    seen = evidence.view(record)
    assert seen["seats"][0]["attempts"] == {"ordered": [], "pre_validation": "unavailable"}
    assert "reads" not in seen["seats"][0] and "pre_validation_attempts" in seen["unavailable"]


# A supervisor's check of a visit note. It refuses two fields, one with a reason its form declares. It also
# gives reasons that are no verdict: words of its own, a fixed word its form never declared, one that is no
# word, and one beside an acceptance.
VERDICTS = """
import json, sys

STRAY = {"forged": "a private remark", "spare": "duplicate", "listed": ["stale"]}
asked = json.load(sys.stdin)
fields = json.loads(asked["text"]).get("fields") or {}
answer, note = {"payload": asked["payload"], "valid": True}, fields.get("note")
if fields.get("guests", 0) > 5:
    answer |= {"valid": False, "field": "fields.guests", "reason": "unsupported"}
elif note == "plain":
    answer |= {"valid": False, "field": "fields.note"}
elif note in STRAY:
    answer |= {"valid": False, "field": "fields.note", "reason": STRAY[note]}
elif note == "praised":
    answer |= {"reason": "stale"}
print(json.dumps(answer))
"""
ENDED = ("outcome", "problem", "field", "check_reason", "cause", "ending")


def test_a_diagnostic_record_keeps_where_and_why_each_attempt_ended_and_no_earlier_reader_takes_it(
    tmp_path, monkeypatch
):
    checked = {"check": (sys.executable, "-I", "-c", VERDICTS), "reasons": ["unsupported", "stale"]}
    form, once, drafted = note_form(corrections=9, **checked), note_form(corrections=1, **checked), "a private draft"
    strays = ("forged", "spare", "listed", "praised")

    def fields(**changes) -> dict:
        return {**FOUND, "fields": {**FOUND["fields"], **changes}}

    def turned(result) -> tuple[str, str]:
        """Where and why the bridge of the run under way tells the model its result was turned away."""
        said = json.loads(submitted(host, log, form, result))
        return said["field"], said["problem"]

    def entries(record: Path) -> list[tuple]:
        [seat] = evidence.view(record)["seats"]
        return [tuple(one[name] for name in ENDED) for one in seat["attempts"]["entries"]]

    # A bridge starts a form whose check gives reasons only on a record that keeps them, whatever launched it.
    for schema in (receipts.ATTEMPTS, receipts.DIAGNOSTICS):
        recorder, log = ordered_run(tmp_path / f"starts-{schema}", form, schema=schema)
        held = json.loads(json.dumps(limits_of(form)))
        if schema == receipts.DIAGNOSTICS:
            assert bridge._formed(held, Policy.read(held["policy"]), log, {"send_message": SENDER}) == form
        else:
            with pytest.raises(InvalidRequest, match="kinds or reasons"):
                bridge._formed(held, Policy.read(held["policy"]), log, {"send_message": SENDER})
        log.close()
        recorder.close()

    # One seat's turn: a result the record does not assign, two fields refused by the check, each reason that
    # is no verdict, a key the form lacks, a bridge that dies before any verdict, and a reply that is lost.
    record = tmp_path / "diagnosed"
    recorder, log = ordered_run(record, form, schema=receipts.DIAGNOSTICS)
    host = RecordedHost()
    work = {name: BOUND[name] for name in receipts.WORK}
    stray = results.bind(form.form, Policy("other", tools=["whoami"], conversation=form.conversation), "north", work)
    assert submitted(host, log, stray, FOUND) == bridge.MISBOUND
    assert turned(fields(guests=7)) == ("fields.guests", "failed_check")
    assert turned(fields(note="plain")) == ("fields.note", "failed_check")
    for note in strays:
        assert turned(fields(note=note)) == ("result", "check_unavailable"), note
    assert turned({**FOUND, drafted: 1}) == ("result", "unexpected_field")
    assert (log.attempt(), host.calls) == (5 + len(strays), [])
    log.close()
    log = bridge_of(recorder, form)
    assert submitted(host, log, form, FOUND) == bridge.LOST
    assert submitted(host, log, form, FOUND) == bridge.SETTLED and len(host.calls) == 1
    log.close()
    recorder.settle(1, True)
    assert recorder.outcome(1, {"outcome": "interrupted"})
    recorder.close()
    # The model was told each field by name. The record has its place among the form's sorted names instead.
    assert entries(record) == [
        ("blocked", None, None, None, "misbound", "policy_block"),
        ("rejected", "failed_check", "fields.1", "unsupported", None, "check_failed"),
        ("rejected", "failed_check", "fields.3", None, None, "check_failed"),
        *[("rejected", "check_unavailable", "result", None, None, "check_unavailable")] * len(strays),
        ("rejected", "unexpected_field", "result", None, None, "bridge_validation"),
        ("interrupted", None, None, None, None, "unknown"),
        ("intent_saved", None, None, None, None, "unknown"),
        ("blocked", None, None, None, "settled", "policy_block"),
    ]
    seen = evidence.view(record)
    [seat] = seen["seats"]
    [intent] = seat["intents"]
    assert (intent["local"], intent["stage"], seat["posts"]) == ("unknown", "no_reply", [])
    # The words every earlier reader holds are still there, so a turn with a rejection is never a clean one.
    unavailable = ["check_unavailable"] * len(strays)
    assert seat["rejected"] == ["failed_check", "failed_check", *unavailable, "unexpected_field"]
    assert (seat["blocked_writes"], set(seat["gaps"])) == (2, {"send_log_incomplete", "attempts_unfinished"})
    assert receipts.inspect(record)["run"]["record_schema"] == receipts.DIAGNOSTICS
    # Reading again changes nothing, and neither does the host's later proof: the write stays unknown here.
    proof = reconciled(record, message_id=NEW, conversation_id=THREAD, seq=7)
    [after] = evidence.view(record, reconciled=[proof])["seats"]
    assert evidence.view(record) == seen and after["attempts"] == seat["attempts"]
    assert after["intents"][0]["host"]["status"] == "committed" and len(host.calls) == 1
    # Only fixed words are kept: no name of a field, no key or value of a result, no word of the check, no
    # reason the form did not declare and no command.
    kept = saved_bytes(record) + json.dumps(seen).encode()
    for private in (drafted, "private remark", "forged", "quiet", "calm", "guests", sys.executable):
        assert private.encode() not in kept, private
    assert b'"field":"fields.1"' in kept and b'"check_reason":"unsupported"' in kept
    # A reader from before the schema refuses the record whole, so it never takes these turns for quiet ones.
    with monkeypatch.context() as patch:
        patch.setattr(receipts, "SCHEMAS", (receipts.SCHEMA, receipts.ATTEMPTS))
        with pytest.raises(receipts.Unavailable):
            evidence.view(record)
    # A hand on a detail of this closed log leaves no whole account, and no word of its own is read back: a
    # field by a name, the form's own or a well-shaped one it lacks, a reason outside the fixed list, however
    # well shaped, and a reason with no field. Another place and another fixed word are no longer sealed.
    whole = lines(record)
    place = next(number for number, line in enumerate(whole) if line["event"] == "rejected")
    forgeries = (
        whole[place] | {"field": "fields.guests"},
        whole[place] | {"field": "fields.undeclared"},
        whole[place] | {"field": "fields.21"},
        whole[place] | {"field": drafted},
        whole[place] | {"check_reason": "private_token"},
        whole[place] | {"check_reason": "a private remark"},
        {name: value for name, value in whole[place].items() if name != "field"},
        whole[place] | {"field": "fields.2"},
        whole[place] | {"check_reason": "duplicate"},
    )
    for forged in forgeries:
        rewrite(record, [*whole[:place], forged, *whole[place + 1 :]])
        [seat] = evidence.view(record)["seats"]
        assert (seat["coverage"], "send_log_damaged" in seat["gaps"]) == ("damaged", True), forged
        shown = json.dumps([seat, receipts.inspect(record)])
        for private in (drafted, "private_token", "private remark", "undeclared", "guests", "fields.21"):
            assert private not in shown, (private, forged)
    rewrite(record, whole)
    assert seat_of(record)["send_log"] == "incomplete"

    # A bridge saves only what its seat's sealed form has. A field the form lacks, a word outside the fixed
    # list, a fixed word the form never declared and a reason for anything but a failed check are left out,
    # and the line is saved without them.
    record = tmp_path / "held-to-form"
    recorder, log = ordered_run(record, form, schema=receipts.DIAGNOSTICS)
    offered = (
        ("failed_check", "fields.undeclared", "private_token", (None, None)),
        ("failed_check", "fields.5", "stale", (None, None)),
        ("failed_check", "fields.4", "duplicate", ("fields.4", None)),
        ("wrong_type", "fields.4", "stale", ("fields.4", None)),
        ("failed_check", "fields.4", "stale", ("fields.4", "stale")),
    )
    for problem, where, why, _ in offered:
        assert log.rejected(problem, log.attempt(), where, why)
    saved = [line for line in lines(record) if line["event"] == "rejected"]
    assert [(line.get("field"), line.get("check_reason")) for line in saved] == [kept for *_, kept in offered]
    # The same hand on this log, which no launcher has closed and no digest seals yet: the forged line is
    # damage and nothing of it is read back.
    whole = lines(record)
    for forged in ({"check_reason": "private_token"}, {"field": "fields.undeclared"}, {"field": "fields.guests"}):
        rewrite(record, [*whole[:-1], whole[-1] | forged])
        [seat] = evidence.view(record)["seats"]
        shown = json.dumps([seat, receipts.inspect(record)])
        assert seat["coverage"] == "damaged" and len(seat["attempts"]["entries"]) == len(offered), forged
        for private in ("private_token", "undeclared", "guests"):
            assert private not in shown, (private, forged)
    rewrite(record, whole)
    # Closed by the launcher, it seals what the bridge saved, and that holds nothing the form did not declare.
    log.close()
    recorder.settle(1, False)
    recorder.close()
    assert [one[2:4] for one in entries(record)] == [kept for *_, kept in offered]
    for private in (b"private_token", b"undeclared", b"duplicate", b"fields.5"):
        assert private not in saved_bytes(record), private

    # A correction and then a stored result: the rejection keeps its field and reason beside the commit.
    record = tmp_path / "corrected"
    recorder, log = ordered_run(record, form, schema=receipts.DIAGNOSTICS)
    host = RecordedHost(stored)
    assert turned(fields(guests=7)) == ("fields.guests", "failed_check")
    assert submitted(host, log, form, FOUND) is None and len(host.calls) == 1
    log.close()
    recorder.settle(1, False)
    assert recorder.outcome(1, {"outcome": "completed"}) and recorder.note("finished")
    recorder.close()
    assert entries(record) == [
        ("rejected", "failed_check", "fields.1", "unsupported", None, "check_failed"),
        ("intent_saved", None, None, None, None, "committed"),
    ]
    [seat] = evidence.view(record)["seats"]
    assert (seat["coverage"], seat["gaps"], seat["rejected"]) == ("complete", [], ["failed_check"])

    # A send the host refused and a result cut short use the one correction, and the next is blocked as spent.
    record = tmp_path / "spent"
    recorder, log = ordered_run(record, once, schema=receipts.DIAGNOSTICS)
    host = RecordedHost(lambda sent: {"error": "rate_limited"})
    assert submitted(host, log, once, FOUND) is None  # the host's own refusal, passed on as it gave it
    assert json.loads(submitted(host, log, once, CUT_OFF))["attempts_left"] == 0
    assert submitted(host, log, once, FOUND) == bridge.SPENT and len(host.calls) == 1
    log.close()
    recorder.close()
    assert entries(record) == [
        ("intent_saved", None, None, None, None, "host_refused"),
        ("rejected", "unreadable", "result", None, None, "bridge_validation"),
        ("blocked", None, None, None, "spent", "policy_block"),
    ]

    # Under a form that names its kinds, only a refusal saved before any send leaves its one correction. After
    # a send the host refused there is no second call, in a later submission or under the intent's own lock.
    narrow = note_form(corrections=1, kinds=["finding", "lead"], **checked)
    payload = receipts.prompt_digest("synthetic result")
    record = tmp_path / "narrow-refused"
    recorder, log = ordered_run(record, narrow, schema=receipts.DIAGNOSTICS)
    host = RecordedHost(lambda sent: {"error": "rate_limited"})
    assert submitted(host, log, narrow, FOUND) is None and log.standing() == (receipts.NO_MORE, False)
    assert submitted(host, log, narrow, FOUND) == bridge.SPENT and len(host.calls) == 1
    assert log.intent(POST, payload, log.attempt(), 1)[1] is None and len(host.calls) == 1
    recorder.close()
    assert entries(record)[:2] == [
        ("intent_saved", None, None, None, None, "host_refused"),
        ("blocked", None, None, None, "spent", "policy_block"),
    ]
    # A restarted bridge grants nothing after a submission that was cut short before any verdict.
    record = tmp_path / "narrow-restarted"
    recorder, log = ordered_run(record, narrow, schema=receipts.DIAGNOSTICS)
    host = RecordedHost(stored)
    assert log.attempt() == 1
    log.close()
    log = bridge_of(recorder, narrow)
    assert submitted(host, log, narrow, FOUND) == bridge.SPENT and host.calls == []
    log.close()
    recorder.close()
    assert entries(record) == [
        ("interrupted", None, None, None, None, "unknown"),
        ("blocked", None, None, None, "spent", "policy_block"),
    ]
    # A submitted result the bridge blocked, as one the record did not assign, is the last too: the same
    # result under the right binding reaches no host.
    record = tmp_path / "narrow-blocked"
    recorder, log = ordered_run(record, narrow, schema=receipts.DIAGNOSTICS)
    other = Policy("other", tools=["whoami"], conversation=narrow.conversation)
    assert submitted(host, log, results.bind(narrow.form, other, "north", work), FOUND) == bridge.MISBOUND
    assert submitted(host, log, narrow, FOUND) == bridge.SPENT and host.calls == []
    log.close()
    recorder.close()
    assert [one[4] for one in entries(record)] == ["misbound", "spent"]
    # The refusal that is proven to precede any send still leaves the correction, which is sent once. A kind
    # the form does not take is such a refusal, for a hand-made call too, and its advice names no other kind.
    # A blocked call that was no submitted result names no attempt and takes nothing.
    record = tmp_path / "narrow-corrected"
    recorder, log = ordered_run(record, narrow, schema=receipts.DIAGNOSTICS)
    assert log.blocked()
    told = json.loads(submitted(host, log, narrow, {"version": 3, "kind": "none", "reason": "another shop"}))
    assert (told["field"], told["problem"], told["kinds"]) == ("kind", "not_allowed", ["finding", "lead"])
    assert (told["expected"]["enum"], told["attempts_left"]) == (["finding", "lead"], 1)
    assert told["detail"] == "No send occurred. Correct the field and submit again." and host.calls == []
    assert submitted(host, log, narrow, FOUND) is None and len(host.calls) == 1
    log.close()
    recorder.close()
    assert entries(record)[0] == ("rejected", "not_allowed", "kind", None, None, "bridge_validation")

    # A record of the schema before says only what it held: a refused result saves no detail, its entries name
    # no ending, and a detail put into its log is damage.
    record, plain_form = tmp_path / "earlier", note_form()
    recorder, log = ordered_run(record, plain_form)
    assert json.loads(submitted(host, log, plain_form, CUT_OFF))["problem"] == "unreadable"
    plain = lines(record)
    [seat] = evidence.view(record)["seats"]
    assert not set(receipts.DETAIL) & plain[2].keys()
    assert seat["attempts"]["entries"][0].keys() == set(evidence.ATTEMPT)
    rewrite(record, [*plain[:2], plain[2] | {"field": "result"}])
    assert seat_of(record)["send_log"] == "damaged"
    log.close()
    recorder.close()


def test_an_ordered_result_leaves_only_as_the_record_assigns_it_and_only_through_its_live_attempt(
    tmp_path, monkeypatch
):
    form, host, elsewhere = note_form(), RecordedHost(stored), "conv_" + "b" * 16
    payload = receipts.prompt_digest("synthetic result")

    def rebound(workspace: str = "north", revision: str = "r", conversation: str = form.conversation, **work):
        reads = Policy(revision, tools=["whoami"], conversation=conversation)
        return results.bind(form.form, reads, workspace, {name: BOUND[name] for name in receipts.WORK} | work)

    def starts(given: AssignedForm | None) -> AssignedForm | None:
        """Seat 1's bridge as it checks a private file that holds `given`, before it offers any tool."""
        held, own = json.loads(json.dumps(limits_of(given))), bridge_of(recorder, given)
        try:
            return bridge._formed(held, Policy.read(held.get("policy")), own, {"send_message": SENDER})
        finally:
            own.close()

    # A schema this Baton does not read makes no record, and the schema needs a record to be written in.
    with pytest.raises(receipts.Unavailable):
        receipts.create(tmp_path / "unknown", agents=1, schema=max(receipts.SCHEMAS) + 1, **PLAN)
    assert not (tmp_path / "unknown").exists()
    unrecorded = {"workspace": "north", "provider": "codex", "model": "m", "agents": 1}
    with pytest.raises(InvalidRequest):
        launcher.launch("http://unused.invalid", "synthetic", record_schema=receipts.ATTEMPTS, **unrecorded)

    record = tmp_path / "run"
    recorder, log = ordered_run(record, form, seats=3)
    # A bridge serves only credentials the host calls this seat's own guest alias, code and workspace. Another
    # seat's binding, another code or workspace, a role and a refusal start none, and nothing is saved of any.
    me = {"alias": "swarm-0a1b2c3d-1", "code": "a41c", "workspace": "north"}
    me |= {"credential_role": "guest", "effective_role": "guest", "agent_kind": "ephemeral"}
    second = me | {"alias": "swarm-0a1b2c3d-2"}
    asked = Replies(lambda sent: replied(me))
    anyio.run(bridge.seated, asked, log, "the-binding")
    assert asked.calls == [{"token": "the-binding"}]
    others = [second, me | {"code": "b52d"}, me | {"workspace": "south"}, me | {"effective_role": "planner"}]
    for answer in (*map(replied, others), replied(me, is_error=True)):
        with pytest.raises(InvalidRequest):
            anyio.run(bridge.seated, Replies(lambda sent, answer=answer: answer), log, "the-binding")
    other = bridge_of(recorder, form, 2)  # and the second seat's bridge is its own alias's alone
    anyio.run(bridge.seated, Replies(lambda sent: replied(second)), other, "the-binding")
    with pytest.raises(InvalidRequest):
        anyio.run(bridge.seated, asked, other, "the-binding")
    other.close()
    assert events(record) == ["opened"] and b"the-binding" not in saved_bytes(record)
    # Another seat's assignment, another workspace and another policy are each refused before anything is read.
    for stray in (rebound(assignment_id="visit-2"), rebound("south"), rebound(revision="other")):
        assert submitted(host, log, stray, FOUND) == bridge.MISBOUND
    # A private file under the same names that sends elsewhere, loosens the form or holds neither starts no
    # bridge. Held by a bridge anyway, it validates and dispatches nothing.
    assert starts(form) == form
    for swapped in (rebound(conversation=elsewhere), note_form(corrections=9), None):
        with pytest.raises(InvalidRequest):
            starts(swapped)
    for swapped in (rebound(conversation=elsewhere), note_form(corrections=9)):
        private = bridge_of(recorder, swapped)
        assert submitted(host, private, swapped, FOUND) == bridge.MISBOUND
        private.close()
    assert (ends(record), host.calls) == (["blocked"] * 5, [])
    # A bridge that was not told the schema, and one whose file lost its policy and form, save and send nothing.
    told = recorder.seat_file(2, "synthetic-alias-id")["record"]
    older = receipts.SendLog({name: value for name, value in told.items() if name != "schema"}, limits_of(form))
    for number, stripped in ((2, older), (3, bridge_of(recorder, None, 3))):
        assert bridge_send(host, stripped).content[0].text == bridge.NOT_SAVED
        left = seat_of(record, number)
        assert (left["send_log"], left["sends"], host.calls) == ("failed", [], [])
    # The assigned result is taken once. A second call is a blocked attempt and reaches no host.
    assert submitted(host, log, form, FOUND) is None
    assert submitted(host, log, form, FOUND) == bridge.SETTLED and len(host.calls) == 1
    sent = host.calls[0]
    assert (sent["conversation_id"], sent["reply_to"]) == (form.conversation, SEEN)
    assert ends(record) == ["blocked"] * 5 + ["intent_saved", "blocked"]
    # One seat's log in another seat's place proves nothing for that seat.
    (record / "sends-2.jsonl").write_bytes((record / "sends-1.jsonl").read_bytes())
    assert seat_of(record, 2)["send_log"] == "damaged" and seat_of(record, 2)["attempts"] == []
    log.close()
    recorder.close()

    # A seat the record gives a form saves no intent without an attempt, whatever its bridge was handed.
    record = tmp_path / "bypass"
    recorder, log = ordered_run(record, form)
    assert bridge_send(host, log).content[0].text == bridge.NOT_SAVED
    assert (events(record), seat_of(record)["send_log"]) == (["opened"], "failed")
    assert submitted(host, log, form, FOUND) == bridge.NOT_SAVED and len(host.calls) == 1
    recorder.close()

    # An attempt line that is gone once the result has passed its check leaves no intent and calls no host.
    record = tmp_path / "vanished"
    recorder, log = ordered_run(record, form)
    with monkeypatch.context() as patch:
        patch.setattr(AssignedForm, "check", lambda self, value, text: rewrite(record, lines(record)[:1]))
        assert submitted(host, log, form, FOUND) == bridge.NOT_SAVED
    assert (events(record), seat_of(record)["send_log"], len(host.calls)) == (["opened"], "failed", 1)
    recorder.close()

    # Neither does a plan that names another workspace by then. The binding the check read is the one the
    # locked write must still find, workspace and all.
    record = tmp_path / "moved"
    recorder, log = ordered_run(record, form)

    def moved(self, value, text) -> None:
        plan, rest = (record / "run.jsonl").read_text().split("\n", 1)
        south = json.loads(plan) | {"workspace": "south"}
        (record / "run.jsonl").write_text(json.dumps(south, separators=(",", ":")) + "\n" + rest)

    with monkeypatch.context() as patch:
        patch.setattr(AssignedForm, "check", moved)
        assert submitted(host, log, form, FOUND) == bridge.NOT_SAVED
    assert (events(record), len(host.calls)) == (["opened", "attempt"], 1)
    fresh = bridge_of(recorder, form)  # the record still reads whole, as another binding than the one checked
    assert (log.bound(), fresh.bound()["workspace"]) == (None, "south")
    fresh.close()
    recorder.close()
    # Under the lock an intent is taken only for the attempt that is still unfinished and has a correction left:
    # not for one a line ended, one the log never held, or one past the form's allowance.
    for number, allowed, taken in ((1, 3, False), (3, 3, False), (2, 0, False), (2, 3, True)):
        record = tmp_path / f"due-{number}-{allowed}"
        recorder, log = ordered_run(record, form)
        assert log.attempt() == 1 and log.rejected("unreadable", 1) and log.attempt() == 2
        assert (log.intent(POST, payload, number, allowed)[1] is not None) == taken
        assert events(record) == ["opened", "attempt", "rejected", "attempt", *(["intent"] if taken else [])]
        recorder.close()

    # A submission is on record when it arrives, before it waits for the one ahead of it. Cancelled while it
    # waits it stays an attempt with no end, which the next one counts and which reached no check and no host.
    record = tmp_path / "queued"
    recorder, log = ordered_run(record, form)

    async def cancelled_in_line() -> list[str]:
        turn = anyio.Lock()
        await turn.acquire()  # a slow submission holds the turn
        async with anyio.create_task_group() as waiting:
            call = (form, {"result": json.dumps(FOUND)}, SENDER, "the-binding", ())
            waiting.start_soon(bridge.in_turn, turn, host, log, *call)
            await anyio.wait_all_tasks_blocked()
            seen = events(record)
            waiting.cancel_scope.cancel()
        turn.release()
        return seen

    assert anyio.run(cancelled_in_line) == ["opened", "attempt"]
    assert (ends(record), len(host.calls)) == (["interrupted"], 1)
    assert json.loads(submitted(host, log, form, CUT_OFF))["attempts_left"] == 2
    # Only earlier attempts count: one that arrived later and still waits takes nothing from the one before it.
    later = log.attempt()
    assert (later, log.standing(2), log.standing(later)) == (3, (1, False), (2, False))
    recorder.close()


def test_an_exact_assigned_read_is_bound_to_what_came_back_and_changed_content_is_a_gap(tmp_path):
    record, form = tmp_path / "run", note_form()  # a policy that pins no post, and an assignment whose target is SEEN
    recorder, log = ordered_run(record, form, seats=2)
    asked, secrets = {"message_id": SEEN, "token": "the-binding"}, ("the-binding",)

    def shows(text: str, **changes) -> Replies:
        post = {"message_id": SEEN, "conversation_id": "conv_1", "seq": 4, "text": text} | changes
        return Replies(lambda sent: replied(post))

    def digest(text: str) -> str:
        return hashlib.sha256(text.encode()).hexdigest()

    # The same read of the assigned target twice is one receipt. Another post than the one asked for, an error
    # beside a whole post under no error flag, and a refusal leave none.
    answers = (shows("private words"), shows("private words"), shows("other words", message_id=ASKED))
    for host in (*answers, shows("private words", error="unknown_message")):
        assert not anyio.run(bridge.assigned_read, host, log, asked, secrets).is_error
    refuses = Replies(lambda sent: replied({"error": "unknown_message"}, is_error=True))
    assert anyio.run(bridge.assigned_read, refuses, log, asked, secrets).is_error
    # Neither does a post the assignment does not name, however a policy pins it, or a read by place.
    unassigned = shows("unassigned words", message_id=ASKED)
    assert not anyio.run(bridge.assigned_read, unassigned, log, asked | {"message_id": ASKED}, secrets).is_error
    placed = {"conversation_id": "conv_1", "seq": 4, "token": "the-binding"}
    assert not anyio.run(bridge.assigned_read, shows("private words"), log, placed, secrets).is_error
    assert events(record) == ["opened", "read", "read"]
    log.close()
    # The second seat is shown other text under the same ID.
    other = bridge_of(recorder, form, 2)
    assert not anyio.run(bridge.assigned_read, shows("changed words"), other, asked, secrets).is_error
    other.close()
    for number in (1, 2):
        recorder.settle(number, False)
        assert recorder.outcome(number, {"outcome": "completed"})
    assert recorder.note("finished")
    recorder.close()

    one, two = evidence.view(record)["seats"]
    assert one["reads"] == [{"message_id": SEEN, "seq": 4, "content": digest("private words")}]
    assert two["reads"] == [{"message_id": SEEN, "seq": 4, "content": digest("changed words")}]
    for seat in (one, two):  # a read is no inspection, and the two texts for one post are marked for both seats
        assert (seat["gaps"], seat["inspections"], seat["coverage"]) == (["read_conflict"], [], "complete")
        assert seat["attempts"]["entries"] == []
    kept = saved_bytes(record) + json.dumps([one, two]).encode()
    for private in ("words", "the-binding", "conv_1"):
        assert private.encode() not in kept, private


def test_an_ordered_launch_keeps_a_bypass_an_exact_read_and_every_attempt_of_a_real_seat(workspace, tmp_path):
    north = workspace("north")
    thread, question = board_thread(north), "When is the bakery open?"
    asked = as_role(north, "planner", "send_message", conversation_id=thread, text=question)["message_id"]
    found = {"version": 2, "kind": "finding", "subject": asked}
    found["fields"] = {"day": "weekday", "opens": 7, "closes": 15}

    def submit(value: dict) -> tuple[str, dict]:
        return "submit_result", {"result": json.dumps(value)}

    calls = {
        "direct": ("send_message", {"conversation_id": thread, "text": "synthetic outside post", "reply_to": asked}),
        "read": ("get_message", {"message_id": asked}),
        "failed check": submit({**found, "fields": {**found["fields"], "closes": 6}}),
        "accepted": submit(found),
        "again": submit(found),
    }
    work = [
        {"id": "hours", "version": 4, "task": "Recheck the bakery hours", "targets": [asked]},
        {"id": "menu", "version": 1, "task": "Recheck the cafe menu", "targets": [asked]},
        {"id": "prices", "version": 1, "task": "Recheck the cafe prices", "targets": [asked]},
    ]
    bindings: dict[int, str] = {}

    def strip(seat_file: Path) -> None:
        """Before its client runs, seat 2's file loses its policy and form and seat 3's holds seat 1's binding."""
        seat = json.loads(seat_file.read_text())
        number = seat["record"]["seat"]
        bindings[number] = seat["binding"]
        if number == 2:
            seat_file.write_text(json.dumps({name: seat[name] for name in seat if name not in ("policy", "form")}))
        if number == 3:
            seat_file.write_text(json.dumps(seat | {"binding": bindings[1]}))

    free = {"plain": ("send_message", {"conversation_id": thread, "text": "synthetic outside post"})}
    probe, record = Probe(tmp_path / "notes", {"1": calls, "2": free, "3": calls}, strip), tmp_path / "record"

    report = launcher.launch(
        north.base,
        north.tokens["guest"],
        workspace="north",
        provider="probe",
        client=probe,
        model="m",
        assignments=assignments_file(tmp_path / "tasks.json", "north", *work),
        goal="synthetic goal",
        timeout=120,
        concurrency=1,  # in order, so the first seat's real binding exists when the third seat's file is written
        record=str(record),
        record_schema=receipts.ATTEMPTS,
        adapter=load_example("checked_results.py").CheckedResults(thread),
    )

    # The seat whose file no longer holds what the plan sealed gets no bridge, so its client has no turn. Neither
    # does the seat handed the first seat's real binding, whose record, policy and form are still its own.
    assert [seat["outcome"] for seat in report["seats"]] == ["completed", "failed", "failed"]
    assert report["record"]["saved"] is True
    alias = report["seats"][0]["alias"]
    answers = probe.note(alias)["answers"]
    assert "not offered" in answers["direct"]["is_error"] and answers["again"]["is_error"] == bridge.SETTLED
    # The board holds the one checked result of the first seat and nothing else from either.
    history = as_role(north, "planner", "read_history", conversation_id=thread)["messages"]
    posted = [post["message_id"] for post in history if post.get("alias")]
    assert posted == [answers["accepted"]["message_id"]]
    seat, *unserved = evidence.view(record)["seats"]
    for none in unserved:
        assert (none["intents"], none["attempts"]["entries"], none["posts"]) == ([], [], [])
        assert none["blocked_writes"] is None
    tried = [(one["attempt"], one["outcome"], one["problem"]) for one in seat["attempts"]["entries"]]
    assert tried == [(1, "rejected", "failed_check"), (2, "intent_saved", None), (3, "blocked", None)]
    [intent] = seat["intents"]
    assert (seat["attempts"]["entries"][1]["send"], intent["local"]) == (intent["send"], "confirmed")
    assert (seat["attempts"]["coverage"], seat["coverage"], seat["gaps"]) == ("complete", "complete", [])
    # The hidden send and the second submission are both kept as blocked writes, with nothing of either.
    assert (seat["blocked_writes"], seat["inspections"]) == (2, [])
    place = next(post["seq"] for post in history if post["message_id"] == asked)
    content = hashlib.sha256(question.encode()).hexdigest()
    assert seat["reads"] == [{"message_id": asked, "seq": place, "content": content}]
    kept = saved_bytes(record) + json.dumps(seat).encode()
    for private in (question, "synthetic outside post", "weekday", thread, *north.tokens.values()):
        assert private.encode() not in kept, private
