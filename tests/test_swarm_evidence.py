"""The `seat-evidence/v1` view of a saved run: every planned seat, with execution apart from what it posted.

The mixed run goes through `launcher.launch` on a real local host and is read back through `receipts.inspect`.
Reports and pages come from `recovery.reconcile` and `collector.collect`. Everything here is synthetic.

The last three scenarios are for a record of schema `receipts.EVIDENCE` and the `offer-observations/v1` view:
a seat's private conclusion, a trusted adapter's counts, the steps of a seat's start and what became of each
target a seat was offered. The launch among them prints fixture results of `baton.swarm.startup`, and writes them
to the file `BATON_STARTUP_FIXTURE` names when it is set. They time a fixture and say nothing of a real client.

Where each case of a seat's start is exercised. In the launch: one seat and two at once, one real exact read
of an assigned target, a second caller that starts the seat's bridge again, an identity the host does not
confirm, a client stopped while it hangs and a seat cancelled before its client starts. In the conclusion
scenario, with no client: a bridge that starts and is lost before it serves, and a restarted bridge. None of
them shows that any setup step is redundant or that any start got faster.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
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

from baton import monotonic, remote
from baton.cli.main import main
from baton.database import connection
from baton.errors import InvalidRequest
from baton.swarm import (
    adapter,
    assignments,
    attention,
    bridge,
    collector,
    evidence,
    journal,
    launcher,
    policy,
    receipts,
    recovery,
    results,
    startup,
)
from baton.swarm.adapter import LaunchAdapter, Seat
from baton.swarm.policy import Policy
from baton.swarm.providers import Turn
from baton.swarm.readings import Readings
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


def test_one_decision_never_mixes_two_readings_of_a_run(tmp_path, monkeypatch):
    # One unfinished launch per workload. A reading is evidence only in the decision that selected it.
    charts, parcels = tmp_path / "charts", tmp_path / "parcels"
    original = receipts.inspect
    calls = []

    def counted(path):
        calls.append(path)
        return original(path)

    monkeypatch.setattr(receipts, "inspect", counted)
    reads = Readings()
    for _ in range(2):
        with pytest.raises(receipts.Unavailable):
            reads.inspect(charts)
    assert calls == [charts]

    for path, workspace, prompt in ((charts, "sky", "Map a constellation"), (parcels, "rail", "Trace a shipment")):
        recorder = receipts.create(path, agents=1, **(PLAN | {"workspace": workspace}))
        version = recorder.assign(prompt)
        recorder.admit(1)
        assert recorder.identity(1, "swarm-0a1b2c3d-1", "a41c") and recorder.start(1, version)
        recorder.close()
    with pytest.raises(OSError):
        reads.inspect(charts)  # newly readable, so even a missing record cannot be silently replaced
    reads.decide()
    for path in (charts, parcels):
        changed_copy = reads.inspect(path)
        changed_copy["seats"][0].clear()
        assert reads.inspect(str(path)) == original(path)
    assert calls == [charts, charts, parcels]
    assert Readings().inspect(charts) == original(charts) and calls[-2:] == [parcels, charts]

    # Even an identical replacement must invalidate the reading, including an empty intact marker.
    for name in ("intact-1", "sends-1.jsonl", "run.jsonl"):
        replacement = tmp_path / name
        shutil.copy2(charts / name, replacement)
        replacement.replace(charts / name)
        assert not reads.steady([charts, parcels])
        with pytest.raises(OSError):
            reads.inspect(charts)
        reads.decide()
        assert reads.inspect(charts) == original(charts)
        assert reads.inspect(parcels) == original(parcels)
        assert reads.steady([charts, parcels])
    assert calls.count(parcels) == 1 and calls.count(charts) == 6

    charts.rename(tmp_path / "old")
    shutil.copytree(tmp_path / "old", charts)
    with pytest.raises(OSError):
        reads.inspect(charts)
    reads.decide()
    assert reads.inspect(charts) == original(charts)
    charts.chmod(0o750)
    with pytest.raises(OSError):
        reads.inspect(charts)
    reads.decide()
    with pytest.raises(receipts.Unavailable):
        reads.inspect(charts)
    charts.chmod(0o700)
    assert not reads.steady([charts])

    def append_during_read(path):
        saved = original(path)
        with (path / "run.jsonl").open("ab") as stream:
            stream.write(b"{torn")
        return saved

    reads.decide()
    monkeypatch.setattr(receipts, "inspect", append_during_read)
    with pytest.raises(OSError, match="while it was read"):
        reads.inspect(charts)
    monkeypatch.setattr(receipts, "inspect", counted)
    reads.decide()
    damaged = reads.inspect(charts)
    assert damaged == original(charts) and damaged["run"]["state"] == "damaged"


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


def test_host_proof_settles_only_the_send_it_was_asked_about_and_every_gap_is_named(tmp_path, monkeypatch):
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

    reads = Readings()
    saved = reads.inspect(record)

    def compare(**proofs):
        fresh = evidence.view(record, **proofs)
        with monkeypatch.context() as patch:
            patch.setattr(receipts, "inspect", lambda path: pytest.fail("the record was inspected twice"))
            seen = evidence.view(record, readings=reads, **proofs)
        assert json.dumps(seen) == json.dumps(fresh) and seen["released"] == 0
        assert reads.inspect(record) == saved
        return seen

    def read(*reports) -> tuple[dict, list]:
        seen = compare(reconciled=reports)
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
        seen = compare(reconciled=proofs, collected=given)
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
    with pytest.raises(receipts.Unavailable) as fresh:
        evidence.view(tmp_path / "missing")
    with pytest.raises(receipts.Unavailable) as shared:
        evidence.view(tmp_path / "missing", readings=reads)
    assert str(shared.value) == str(fresh.value)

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
    append = journal._append

    def full_disk(fd: int, *saved: dict) -> None:
        if saved[0]["event"] == "rejected":
            raise OSError("no room")
        append(fd, *saved)

    with monkeypatch.context() as patch:
        patch.setattr(journal, "_append", full_disk)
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


# What follows is for a record of schema `receipts.EVIDENCE`: a seat's private conclusion, a trusted adapter's
# counts, the steps of a seat's start, and the `offer-observations/v1` view, which reads a record of any schema.
LATER = "msg_" + "9a" * 8  # a reopening of ASKED
FIRST, SECOND, THIRD, STRAY, REOPENED = ("msg_" + pair * 8 for pair in ("a1", "b2", "c3", "d4", "e5"))
# What `found_by` shows of one observation, and two observations that recur below: a target of a settled turn
# that nothing but the host could vouch for, and one the host's own account proves went unchosen.
SHOWN = ("inspected", "assigned_read", "attempted", "confirmed", "uncertain", "selected", "unchosen", "reason")
UNVOUCHED = (None, False, False, False, False, None, False, "host_unread")
UNCHOSEN = (False, False, False, False, False, False, True, "settled_unchosen")
PRIVATE = ("conclusion", "observed", "startup")  # the keys only a seat of an `EVIDENCE` record has


class Gives(LaunchAdapter):
    """A supervisor that gives each assignment the seat it planned for it."""

    def __init__(self, seats: dict[str, Seat]) -> None:
        self.seats = seats

    def seat(self, plan) -> Seat:
        return self.seats[plan.assignment.id]


class Witness(Probe):
    """`Probe` with the optional account of a turn: counts and durations, some of which are not whole."""

    def observed(self, stdout: bytes) -> list:
        return [
            {"action": "search", "requested": 3, "failed": 1},
            {"source": "tool", "action": "open", "requested": 2, "returned": 2},
            {"action": "find", "requested": 1, "returned": 5},  # more came back than were asked for
            {"action": "open", "requested": 1, "query": "a private query"},  # a key of its own
            "a private remark",
        ]

    def timings(self, stdout: bytes) -> dict:
        return {"relay": 0.25, "native_setup": 1.5, "session": "a private remark"}


class Restarts(Probe):
    """`Probe` with no such account. Seat 1's client starts its bridge twice, seat 2's fails and seat 4's hangs."""

    def turn(self, prepared: str, model: str, prompt: str, mcp_server: list[str]) -> Turn:
        made = super().turn(prepared, model, prompt, mcp_server)
        seat = json.loads(Path(mcp_server[-1]).read_text())["record"]["seat"]
        script = PROBE.replace("anyio.run(work)\n", "anyio.run(work)\nanyio.run(work)\n") if seat == 1 else PROBE
        script += {2: "\nsys.exit(3)\n", 4: "\nimport time\n\ntime.sleep(600)\n"}.get(seat, "")
        return Turn([script if part == PROBE else part for part in made.argv], made.env, made.stdin)


def strict_events(record: Path, seat: int = 1) -> list[str]:
    """A seat's log by event, without the optional readings, counts and durations."""
    return [line["event"] for line in lines(record, seat) if line["event"] not in ("mark", "observed", "span")]


def added(record: Path, seat: int, /, **fields) -> None:
    """Put one line into a seat's send log by hand, as nothing of Baton's would."""
    opened = lines(record, seat)[0]
    line = {"at": opened["at"], "run": opened["run"], **fields}
    with (record / f"sends-{seat}.jsonl").open("a") as file:
        file.write(json.dumps(line, separators=(",", ":")) + "\n")


def sealed(record: Path, seat: int = 1) -> str:
    """The digest of the binding the run's own record holds for a seat, which the plan seals at its place."""
    run = [json.loads(line) for line in (record / receipts.RUN_LOG).read_text().splitlines()]
    [bound] = [line for line in run if line["event"] == "bound" and line["seat"] == seat]
    [plan] = [line for line in run if line["event"] == "plan"]
    digest = receipts.binding_digest(bound)
    assert plan["bindings"][seat - 1] == digest
    return digest


def looked(log: receipts.SendLog, post: str, opening: str | None = None, number: int = 1) -> bool:
    """One inspection of `post` at `opening` through the seat's bridge, which the host answers with its receipt."""
    opening = opening or post
    shown = {"message_id": post, "conversation_id": "conv_1", "seq": 4, "text": "private words"}
    shown["resolution"] = {"state": "open"} | ({} if opening == post else {"by": {"message_id": opening, "seq": 6}})
    asked = {"message_id": post, "resolution_seen": opening}
    receipt = {"observation_id": "obs_" + f"{number:02x}" * 16, **asked, "post": shown}
    host = Replies(lambda sent: replied(receipt))
    return not anyio.run(bridge.inspect, host, log, asked, ("the-binding",)).is_error


def reads(log: receipts.SendLog, post: str) -> bool:
    """One `get_message` of `post` by its ID through the seat's bridge, which the host answers with the post."""
    shown = {"message_id": post, "conversation_id": "conv_1", "seq": 4, "text": "private words"}
    host, asked = Replies(lambda sent: replied(shown)), {"message_id": post, "token": "the-binding"}
    return not anyio.run(bridge.assigned_read, host, log, asked, ("the-binding",)).is_error


def without(seat: dict) -> dict:
    """A seat of a view without the keys its optional lines gave it."""
    return {name: value for name, value in seat.items() if name not in PRIVATE}


def test_a_private_conclusion_is_kept_once_for_a_post_the_seat_read_and_changes_nothing_else(tmp_path, monkeypatch):
    form, clocked = note_form(), monotonic.now() is not None
    word = {"source": "worker", "state": "recorded"}
    none = {"source": "worker", "code": None, "message_id": None, "opening": None}

    record = tmp_path / "run"
    recorder, log = ordered_run(record, form, seats=2, schema=receipts.EVIDENCE)
    # Before the seat has read anything a conclusion is bound to nothing, and only that one was refused is kept.
    assert log.conclude("unchanged", SEEN) == "unbound"
    assert reads(log, SEEN) and log.conclude("unchanged", SEEN) == "recorded"
    assert strict_events(record) == ["opened", "concluded", "read", "concluded"]
    saved = lines(record)[-1]
    # The line names the binding the run's record seals for this seat, which is not the second seat's.
    told = {"event": "concluded", "seat": 1, "conclusion": "unchanged", "message_id": SEEN}
    assert {name: saved[name] for name in saved if name not in ("at", "run")} == told | {"assignment": sealed(record)}
    assert sealed(record) != sealed(record, 2)
    # The same conclusion again writes nothing, whichever way it arrives.
    again = bridge.conclude(log, {"outcome": "unchanged", "message_id": SEEN})
    assert (again.is_error, json.loads(again.content[0].text)) == (False, {"recorded": True, "repeated": True})
    assert log.conclude("unchanged", SEEN) == "repeated" and len(strict_events(record)) == 4
    # Another conclusion, a word of the model's own, a post the seat never read, an argument of its own and an
    # opening it never inspected are each refused in fixed words, and the one kept stays as it is.
    refusals = (
        ({"outcome": "unable", "message_id": SEEN}, "conflict"),
        ({"outcome": "a private remark", "message_id": SEEN}, "unbound"),
        ({"outcome": "unchanged", "message_id": ASKED}, "unbound"),
        ({"outcome": "unchanged", "message_id": SEEN, "note": "a private remark"}, "unbound"),
        ({"outcome": "unchanged", "message_id": SEEN, "resolution_seen": SEEN}, "unbound"),
    )
    for given, why in refusals:
        refused = bridge.conclude(log, given)
        assert (refused.is_error, refused.content[0].text) == (True, bridge.CONCLUDED[why]), given
    # However many are refused, the log notes only so many, each a bare line with nothing of the call.
    for _ in range(receipts.MAX_REFUSED):
        assert log.conclude("unable", SEEN) == "conflict"
    bare = [line for line in lines(record) if line["event"] == "concluded" and "conclusion" not in line]
    assert len(bare) == receipts.MAX_REFUSED and all(line.keys() == {"at", "run", "event", "seat"} for line in bare)

    # The second seat read nothing, so its bridge keeps no conclusion about the first seat's post. The first
    # seat's line in its log is nobody's, whichever binding it names. One forged under its own number and its
    # own binding is bound to nothing it read.
    other = bridge_of(recorder, form, 2)
    assert other.conclude("unchanged", SEEN) == "unbound"
    other.close()
    forged = {"event": "concluded", "conclusion": "unchanged", "message_id": SEEN}
    added(record, 2, seat=1, assignment=sealed(record), **forged)
    added(record, 2, seat=1, assignment=sealed(record, 2), **forged)
    assert evidence.view(record)["seats"][1]["conclusion"] == none | {"state": "absent", "refused": 1}
    added(record, 2, seat=2, assignment=sealed(record, 2), **forged | {"conclusion": "unable"})

    # A result the seat posts afterwards is stored, counted and shown exactly as it would have been.
    host = RecordedHost(stored)
    assert submitted(host, log, form, FOUND) is None and len(host.calls) == 1
    log.close()
    for number in (1, 2):
        recorder.settle(number, False)
        assert recorder.outcome(number, {"outcome": "completed"})
    assert recorder.note("finished") and recorder.saved
    recorder.close()
    whole = lines(record)
    strict = [line for line in whole[:-1] if line["event"] not in receipts.OPTIONAL]
    # The close counts and seals the strict lines alone.
    counts = {"sends": 1, "notes": 1, "attempts": 1, "log": receipts.log_digest(strict)}
    assert {name: whole[-1][name] for name in counts} == counts
    assert [line["event"] for line in strict] == ["opened", "read", "attempt", "intent", "result", "saved"]
    seen = evidence.view(record)
    one, two = seen["seats"]
    assert (seen["run"]["state"], receipts.inspect(record)["run"]["record_schema"]) == ("finished", receipts.EVIDENCE)
    assert one["conclusion"] == word | {"code": "unchanged", "message_id": SEEN, "opening": None, "refused": 8}
    assert two["conclusion"] == none | {"state": "unbound", "refused": 1}
    assert (one["coverage"], one["gaps"], one["rejected"], one["blocked_writes"]) == ("complete", [], [], None)
    assert [post["message_id"] for post in one["posts"]] == [NEW] and one["intents"][0]["local"] == "confirmed"
    assert [entry["outcome"] for entry in one["attempts"]["entries"]] == ["intent_saved"]
    assert (one["inspections"], len(one["reads"]), one["observed"], two["coverage"]) == ([], 1, [], "complete")
    if clocked:  # the launcher's own readings, each once. No client's process ran and no bridge started here,
        # so there is no reading of either and no duration of a run. The launch below covers both.
        steps = ("planned", "dispatched", "admitted", "bound", "invoking", "returned", "first_read", "serving")
        assert [one["startup"]["counts"][step] for step in steps] == [1, 0, 1, 1, 0, 0, 0, 0]
        timed = one["startup"]["seconds"]
        assert one["startup"]["clock"] == "one" and timed["invocation"] is None
        assert (timed["queue_wait"], timed["first_usable_tool"]) == (None, None)  # not measured, and never a zero

    # Without its optional lines the log is the same whole account, and what they held is unknown.
    absent = none | {"state": "absent"}
    rewrite(record, [line for line in whole if line["event"] not in receipts.OPTIONAL])
    stripped_view = evidence.view(record, readings=Readings())
    assert stripped_view == evidence.view(record)
    [stripped, _] = stripped_view["seats"]
    assert without(stripped) == without(one) and stripped["conclusion"] == absent | {"refused": 0}
    assert (stripped["startup"]["clock"], any(stripped["startup"]["counts"].values())) == ("none", False)
    # One that is not whole is left out and damages nothing. Nothing of it is read back.
    place = next(number for number, line in enumerate(whole) if "conclusion" in line)
    for torn in ({"conclusion": "a private remark"}, {"message_id": "msg_1"}, {"opening": "a private remark"}):
        rewrite(record, [*whole[:place], whole[place] | torn, *whole[place + 1 :]])
        [seat, _] = evidence.view(record)["seats"]
        assert (seat["coverage"], seat["gaps"], seat["conclusion"]) == ("complete", [], absent | {"refused": 8}), torn
        assert without(seat) == without(one), torn
        assert "private remark" not in json.dumps([seat, receipts.inspect(record)]), torn
    # A conclusion from before the read it names is bound to nothing, and a second one leaves neither trusted.
    early = [line for number, line in enumerate(whole) if number != place]
    rewrite(record, [early[0], whole[place], *early[1:]])
    assert evidence.view(record)["seats"][0]["conclusion"] == none | {"state": "unbound", "refused": 8}
    # One that names no binding, or the binding of another seat, is bound to nothing, whatever the seat read.
    unnamed = {name: value for name, value in whole[place].items() if name != "assignment"}
    for unsealed in (unnamed, whole[place] | {"assignment": sealed(record, 2)}):
        rewrite(record, [*whole[:place], unsealed, *whole[place + 1 :]])
        [seat, _] = evidence.view(record)["seats"]
        assert seat["conclusion"] == none | {"state": "unbound", "refused": 8}, unsealed
        assert (seat["coverage"], without(seat)) == ("complete", without(one)), unsealed
    rewrite(record, [*whole[: place + 1], whole[place] | {"conclusion": "unable"}, *whole[place + 1 :]])
    [seat, _] = evidence.view(record)["seats"]
    assert seat["conclusion"] == none | {"state": "conflicting", "refused": 8}
    assert (seat["coverage"], without(seat)) == ("complete", without(one))
    rewrite(record, whole)
    assert evidence.view(record) == seen
    # Only fixed words and IDs are kept: no text, no word of the model's, no credential and no conversation.
    kept = saved_bytes(record) + json.dumps(seen).encode()
    for private in ("private", "the-binding", "conv_1", "quiet"):
        assert private.encode() not in kept, private
    # A reader from before the schema refuses the record whole.
    with monkeypatch.context() as patch:
        patch.setattr(receipts, "SCHEMAS", (receipts.SCHEMA, receipts.ATTEMPTS, receipts.DIAGNOSTICS))
        with pytest.raises(receipts.Unavailable):
            evidence.view(record)

    # A post the seat inspected in two openings takes a conclusion only for an opening the seat names.
    record = tmp_path / "openings"
    recorder, log = ordered_run(record, form, schema=receipts.EVIDENCE)
    assert looked(log, ASKED, SEEN, 1) and looked(log, ASKED, LATER, 2)
    tried = [log.conclude("out_of_scope", ASKED, opening) for opening in (None, NEW, LATER, SEEN)]
    assert tried == ["unbound", "unbound", "recorded", "conflict"]
    log.close()
    recorder.close()
    [seat] = evidence.view(record)["seats"]
    assert seat["conclusion"] == word | {"code": "out_of_scope", "message_id": ASKED, "opening": LATER, "refused": 3}

    # One inspected in a single opening is bound to it. A bridge that starts again finds the conclusion there,
    # and a bridge that is lost before it serves leaves a start with no later step, which is unknown and no zero.
    record = tmp_path / "opening"
    recorder, log = ordered_run(record, form, schema=receipts.EVIDENCE)
    assert looked(log, ASKED, SEEN) and log.conclude("already_covered", ASKED) == "recorded"
    log.close()
    restarted = bridge._logged(recorder.seat_file(1, "synthetic-alias-id") | limits_of(form))
    assert restarted.conclude("already_covered", ASKED) == "repeated"
    assert restarted.conclude("unable", ASKED) == "conflict"
    [before] = evidence.view(record)["seats"]
    kept_word = word | {"code": "already_covered", "message_id": ASKED, "opening": SEEN, "refused": 1}
    assert (before["conclusion"], before["coverage"]) == (kept_word, "incomplete")
    if clocked:
        counts = before["startup"]["counts"]
        assert (counts["bridge_started"], counts["serving"], counts["returned"]) == (1, 0, 0)
        assert before["startup"]["seconds"]["first_usable_tool"] is None
    # What an optional write left unfinished is no damage, at the log's end or once the next line closes it off.
    with (record / "sends-1.jsonl").open("ab") as file:
        file.write(receipts.SPARE_LEAD + b'{"at":"2026')
    assert evidence.view(record)["seats"] == [before]
    # Once the launcher has closed the log it takes no conclusion, and the one it holds reads as it did.
    recorder.settle(1, True)
    assert recorder.outcome(1, {"outcome": "interrupted"})
    assert restarted.conclude("already_covered", ASKED) == "unavailable"
    restarted.close()
    recorder.close()
    [after] = evidence.view(record)["seats"]
    assert (after["conclusion"], after["coverage"]) == (kept_word, "complete")
    assert after["execution"]["outcome"] == "interrupted"

    # A record of the schema before keeps none of it: nothing is saved, and such a line put there is damage.
    record = tmp_path / "earlier"
    recorder, earlier = ordered_run(record, form, schema=receipts.DIAGNOSTICS)
    assert reads(earlier, SEEN)
    assert (earlier.conclude("unchanged", SEEN), earlier.mark("first_read")) == ("unavailable", False)
    refused = bridge.conclude(earlier, {"outcome": "unchanged", "message_id": SEEN})
    assert (refused.is_error, refused.content[0].text) == (True, bridge.CONCLUDED["unavailable"])
    assert events(record) == ["opened", "read"] and "evidence" not in seat_of(record)
    assert not set(PRIVATE) & evidence.view(record)["seats"][0].keys()
    added(record, 1, event="concluded", seat=1, conclusion="unchanged", message_id=SEEN)
    assert seat_of(record)["send_log"] == "damaged"

    # The tool is offered only to a seat whose policy names it, and only on a record that keeps a conclusion.
    names = Policy("r", tools=["whoami", policy.OUTCOME], conversation=THREAD)
    plain = Policy("r", tools=["whoami"], conversation=THREAD)
    assert bridge._concluding(names, log) == [bridge.OUTCOME_TOOL]
    assert bridge._concluding(plain, log) == [] and bridge._concluding(None, None) == []
    assert not Policy("open").offers(policy.OUTCOME)
    for unkept in (earlier, None):
        with pytest.raises(InvalidRequest, match=policy.OUTCOME):
            bridge._concluding(names, unkept)
    earlier.close()
    recorder.close()
    task = {"id": "one", "version": 1, "task": "Synthetic task"}
    work = assignments.load(assignments_file(tmp_path / "tasks.json", "north", task), "north")
    supervisor = Gives({"one": Seat(policy=names)})
    for recorded, schema in ((True, receipts.DIAGNOSTICS), (False, receipts.EVIDENCE)):
        with pytest.raises(InvalidRequest, match=policy.OUTCOME):
            adapter.seats(supervisor, "0a1b2c3d", "north", work, recorded=recorded, schema=schema)
    [seat] = adapter.seats(supervisor, "0a1b2c3d", "north", work, recorded=True, schema=receipts.EVIDENCE)
    assert seat.policy == names


def offering(path: Path, *seats: dict, run: str = "0a1b2c3d", schema: int = receipts.ATTEMPTS):
    """A record whose seats were each offered their `targets`, and the bridge of each seat that started."""
    work = [
        {"assignment_id": f"pick-{number}", "assignment_version": 1}
        | {name: value for name, value in seat.items() if name != "started"}
        for number, seat in enumerate(seats, 1)
    ]
    recorder = receipts.create(path, agents=len(seats), work=work, schema=schema, **(PLAN | {"run": run}))
    own = [receipts.prompt_digest(f"the prompt of seat {number}") for number in range(1, len(seats) + 1)]
    recorder.assign("the prompt", own)
    logs: dict[int, receipts.SendLog] = {}
    for number, seat in enumerate(seats, 1):
        if not seat.get("started", True):  # the launcher's own word that no client ran
            assert recorder.outcome(number, {"outcome": "not_started"})
            continue
        recorder.admit(number)
        assert recorder.identity(number, f"swarm-{run}-{number}", "a41c") and recorder.start(number, own[number - 1])
        logs[number] = receipts.SendLog(recorder.seat_file(number, f"synthetic-alias-{number}")["record"])
    return recorder, logs


def completed(recorder: receipts.Recorder, logs: dict[int, receipts.SendLog], *numbers: int) -> None:
    """Each of these seats' clients returned, and the launcher closed its log and saved that it completed."""
    for number in numbers:
        logs[number].close()
        recorder.settle(number, False)
        assert recorder.outcome(number, {"outcome": "completed"}) and recorder.saved


def host_account(
    record: Path, lost: dict[int, list[tuple[str, str]]], linked: dict[int, dict] | None = None, **proofs
) -> dict:
    """A host's own sealed account of the run at `record`, as `attention.host_evidence` gives it for the record
    as it reads now with these `proofs`.

    Each seat named in `lost` has an entry for its assignment and revision and the seat's state in that view.
    Its inspections are every one the record holds, under the same observation, post and opening, and then each
    of `lost`, a post and an opening the host kept whose reply never reached the seat's bridge. `linked` is the
    posts of its alias that link to each of its targets, and `stored` every post the view proves for the seat.
    """
    seen = evidence.view(record, **proofs)
    seats = []
    for seat in seen["seats"]:
        if seat["seat"] not in lost:
            continue
        kept = [{name: one[name] for name in ("observation", "message_id", "opening")} for one in seat["inspections"]]
        for place, (post, opening) in enumerate(lost[seat["seat"]], 1):
            # One observation of its own for each seat and place, and none that a bridge's receipt here has.
            unseen = "obs_" + f"{0xA0 + seat['seat']:02x}{place:02x}" * 8
            kept.append({"observation": unseen, "message_id": post, "opening": opening})
        entry = {"seat": seat["seat"], "assignment": seat["assignment_id"], "revision": seat["assignment_version"]}
        entry |= {"identity": evidence.seat_identity(seat), "state": evidence.seat_state(seat), "inspections": kept}
        entry |= {"linked": (linked or {}).get(seat["seat"], {})}
        seats.append(entry | {"stored": [post["message_id"] for post in seat["posts"]]})
    found = {"evidence": attention.HOST_EVIDENCE, "workspace": seen["run"]["workspace"], "run": seen["run"]["id"]}
    found |= {"observations_through": sum(len(seat["inspections"]) for seat in seats), "seats": seats}
    return found | {"seal": evidence.host_seal(found)}


def resealed(account: dict, seat: int | None = None, /, **changed) -> dict:
    """A host's account with these keys changed, in one seat's entry when one is named, and sealed whole again."""
    found = account | changed
    if seat is not None:
        found = account | {"seats": [one | changed if one["seat"] == seat else one for one in account["seats"]]}
    return found | {"seal": evidence.host_seal(found)}


def found_by(offered: dict, seat: int) -> dict[str, tuple]:
    """What one seat's observations found, by target, in the order of `SHOWN`."""
    [reservation] = [one for one in offered["reservations"] if one["seat"] == seat]
    return {seen["target"]: tuple(seen[name] for name in SHOWN) for seen in reservation["observations"]}


def observations(offered: dict) -> list[dict]:
    return [seen for one in offered["reservations"] for seen in one["observations"]]


def test_each_offered_target_has_one_observation_and_goes_unchosen_only_on_complete_proof(tmp_path):
    choice = {"selection": "choice"}
    pair = choice | {"targets": [FIRST, SECOND]}
    inspected = (True, False, False, False, False, True, False, "inspected")

    # One seat with three options inspects the first, reads the second by its exact ID and leaves the third.
    one = tmp_path / "one"
    recorder, logs = offering(one, choice | {"targets": [FIRST, SECOND, THIRD]})
    assert looked(logs[1], FIRST) and reads(logs[1], SECOND)
    early = host_account(one, {1: []})  # the host's account of the seat from before its turn settled
    completed(recorder, logs, 1)
    assert recorder.note("finished")
    recorder.close()
    assert events(one) == ["opened", "inspected", "read", "closed"]
    alone = evidence.offers(one)
    assert (alone["view"], alone["host"], alone["exclusive"], alone["released"]) == (evidence.OFFERS, "none", False, 0)
    [reservation] = alone["reservations"]
    about = {"workspace": "north", "run": "0a1b2c3d", "seat": 1, "assignment": "pick-1", "revision": 1}
    rest = {"mode": "choice", "reason": None, "unoffered": []}
    assert {name: reservation[name] for name in (*about, *rest)} == about | rest
    chosen = dict(zip(SHOWN, inspected, strict=True)) | {"inspected_by": ["receipt"], "offered": True}
    chosen |= {"target": FIRST, "position": 1, "mode": "choice", "opening": FIRST, "openings": [FIRST]}
    assert reservation["observations"][0] == about | chosen
    assert [seen["position"] for seen in reservation["observations"]] == [1, 2, 3]
    # A read is no inspection and no selection. Nothing here says the third was passed over: its place in the
    # list proves nothing, and only the host knows whether the seat inspected it.
    read = (None, True, False, False, False, None, False, "read_not_selected")
    assert found_by(alone, 1) == {FIRST: inspected, SECOND: read, THIRD: UNVOUCHED}
    # The caller's rule that the seat could select one settles the third, and never the one that was read.
    ruled = (None, False, False, False, False, False, True, "exclusive_unchosen")
    assert found_by(evidence.offers(one, exclusive=True), 1) == {FIRST: inspected, SECOND: read, THIRD: ruled}
    # So does the host's whole account of the seat's alias, which is then named beside the receipt.
    # It is the account of the seat as the record reads now, sealed, with the seat's own observation in it.
    account = host_account(one, {1: []})
    [entry] = account["seats"]
    assert entry.keys() == set(evidence.HOSTED)
    assert entry["state"] == evidence.seat_state(evidence.view(one)["seats"][0])
    assert [look["observation"] for look in entry["inspections"]] == ["obs_" + "01" * 16]
    proven = evidence.offers(one, host=account)
    assert found_by(proven, 1) == {FIRST: inspected, SECOND: (False, *read[1:]), THIRD: UNCHOSEN}
    assert proven["host"] == "joined"
    assert proven["reservations"][0]["observations"][0]["inspected_by"] == ["receipt", "host"]
    # An account of another run or workspace is not used, however it is sealed. Neither is one that changed
    # under its seal, one with no seal, or one in which an entry is not of the one shape.
    unused = [resealed(account, run="ffffffff"), resealed(account, workspace="south"), resealed(account, 1, extra=1)]
    unused += [account | {"seats": []}, account | {"seal": None}, resealed(account, evidence="host-evidence/v0")]
    unused += [{name: value for name, value in account.items() if name != "seal"}]
    for elsewhere in unused:
        outside = evidence.offers(one, host=elsewhere)
        assert (outside["host"], outside["reservations"]) == ("mismatched", alone["reservations"]), elsewhere
    # The account from before the turn settled is of another state of the seat. What it shows is kept, and it
    # proves no negative: nothing is uninspected by its word and nothing is unchosen.
    stale = evidence.offers(one, host=early)
    assert early["seal"] == evidence.host_seal(early) and early["seats"][0]["state"] != entry["state"]
    assert (stale["host"], found_by(stale, 1)) == ("partial", {FIRST: inspected, SECOND: read, THIRD: UNVOUCHED})
    assert stale["reservations"][0]["observations"][0]["inspected_by"] == ["receipt", "host"]
    # So is one of the seat as it reads now that lacks the inspection the record holds.
    short = evidence.offers(one, host=resealed(account, 1, inspections=[]))
    assert (short["host"], found_by(short, 1)) == ("partial", found_by(alone, 1))
    # An entry for another revision of the assignment is no entry of this seat's.
    revised = evidence.offers(one, host=resealed(account, 1, revision=2))
    assert (revised["host"], revised["reservations"]) == ("partial", alone["reservations"])
    # One that gives the seat's own observation another opening contradicts the record. It is not used, and
    # the seat's turn is then no settled account: every observation is uncertain and none is unchosen.
    moved = [look | {"opening": REOPENED} for look in entry["inspections"]]
    disputed = evidence.offers(one, host=resealed(account, 1, inspections=moved))
    conflict = evidence.HOLDS[1]
    assert (disputed["host"], disputed["reservations"][0]["reason"]) == ("partial", conflict)
    assert found_by(disputed, 1) == {
        FIRST: (True, None, None, None, True, True, False, conflict),
        SECOND: (None, True, None, None, True, None, False, conflict),
        THIRD: (None, None, None, None, True, None, False, conflict),
    }
    assert disputed["reservations"][0]["observations"][0]["inspected_by"] == ["receipt"]

    # A second run offers the same posts again: two seats that chose nothing, one whose inspection never
    # reached its bridge, one that inspected two posts and one of them in two openings, one still running,
    # one that never started and one whose supervisor declared no selection.
    many = tmp_path / "many"
    idle = {"selection": "assigned", "targets": [FIRST], "started": False}
    seats = (pair, pair, choice | {"targets": [FIRST, SECOND, THIRD]}, pair, idle, {"targets": [SECOND]})
    recorder, logs = offering(many, *seats, run="1b2c3d4e")
    assert looked(logs[3], FIRST, number=1) and looked(logs[3], FIRST, REOPENED, 2)
    assert looked(logs[3], SECOND, number=3)
    completed(recorder, logs, 1, 2, 3, 6)
    logs[4].close()
    recorder.close()
    before = evidence.offers(many)
    assert [held["reason"] for held in before["reservations"]] == [None, None, None, "in_flight", "never_started", None]
    # A turn that ended without a selection leaves every target unknown, and never passed over.
    assert found_by(before, 1) == found_by(before, 2) == {FIRST: UNVOUCHED, SECOND: UNVOUCHED}
    assert found_by(before, 3) == {FIRST: inspected, SECOND: inspected, THIRD: UNVOUCHED}
    twice = before["reservations"][2]["observations"][0]
    assert (twice["opening"], twice["openings"]) == (None, [FIRST, REOPENED])  # two openings, and neither is the one
    waiting = (None, None, None, None, True, None, False, "in_flight")
    assert found_by(before, 4) == {FIRST: waiting, SECOND: waiting}
    assert found_by(before, 5) == {FIRST: (False, False, False, False, False, None, False, "never_started")}
    assert found_by(before, 6) == {SECOND: (None, False, False, False, False, None, False, "mode_unknown")}
    # Two selected targets contradict a rule of one, so the rule then settles nothing: the seat's whole account
    # is uncertain, what it selected stays selected and nothing of it is unchosen.
    clash = (None, False, False, False, True, None, False, "selection_conflict")
    doubted = (True, False, False, False, True, True, False, "inspected")
    ruled_out = evidence.offers(many, exclusive=True)
    assert found_by(ruled_out, 3) == {FIRST: doubted, SECOND: doubted, THIRD: clash}
    assert found_by(ruled_out, 1) == found_by(before, 1)

    # The host's account of the run as it reads now: every inspection the record holds, and three it does not.
    account = host_account(many, {1: [], 2: [(FIRST, FIRST)], 3: [(STRAY, STRAY)], 4: [(FIRST, FIRST)], 6: []})
    held = {look["observation"] for look in account["seats"][2]["inspections"]}
    assert len(held) == 4 and held > {look["observation"] for look in evidence.view(many)["seats"][2]["inspections"]}
    after = evidence.offers(many, host=account)
    assert after["host"] == "joined"
    assert found_by(after, 1) == {FIRST: UNCHOSEN, SECOND: UNCHOSEN}
    # The inspection whose reply was lost is kept from the host, with the opening the host kept for it.
    lost = after["reservations"][1]["observations"][0]
    assert (lost["inspected_by"], lost["opening"]) == (["host"], FIRST)
    assert found_by(after, 2) == {FIRST: inspected, SECOND: UNCHOSEN}
    assert found_by(after, 3) == {FIRST: inspected, SECOND: inspected, THIRD: UNCHOSEN}
    assert after["reservations"][2]["unoffered"] == [{"target": STRAY, "opening": STRAY}]
    # A seat that is still running keeps what is proven of it, and nothing of it is settled or unchosen.
    assert found_by(after, 4) == {FIRST: (True, None, None, None, True, True, False, "in_flight"), SECOND: waiting}
    assert found_by(after, 5) == found_by(before, 5)
    assert found_by(after, 6) == {SECOND: (False, False, False, False, False, None, False, "mode_unknown")}
    assert evidence.offers(many, host=account) == after
    # Under the rule of one, the host's whole account unchooses nothing of the seat that contradicts the rule,
    # and still settles a seat that does not.
    both = evidence.offers(many, host=account, exclusive=True)
    assert found_by(both, 3)[THIRD] == (False, False, False, False, True, None, False, "selection_conflict")
    assert found_by(both, 1) == found_by(after, 1)
    assert not any(seen["unchosen"] for seen in both["reservations"][2]["observations"])
    # An entry that gives one seat an observation the record proves is another seat's is not used. That seat is
    # then no settled account, and the seat whose observation it is reads as it did.
    theirs = [look for look in account["seats"][2]["inspections"] if look["observation"] == "obs_" + "01" * 16]
    taken = evidence.offers(many, host=resealed(account, 2, inspections=theirs))
    unsettled = (None, None, None, None, True, None, False, evidence.HOLDS[1])
    assert (taken["host"], found_by(taken, 2)) == ("partial", {FIRST: unsettled, SECOND: unsettled})
    assert found_by(taken, 3) == found_by(after, 3) and found_by(taken, 1) == found_by(after, 1)

    # A post whose reply was lost leaves the whole turn uncertain. The host's later proof settles the send, and
    # only the host's account of what it linked to says which target it was for.
    late = tmp_path / "late"
    recorder, logs = offering(late, pair, run="2c3d4e5f")
    assert bridge_send(RecordedHost(), logs[1]).is_error
    completed(recorder, logs, 1)
    recorder.close()
    unsettled = (None, None, None, None, True, None, False, "unresolved_effect")
    assert found_by(evidence.offers(late), 1) == {FIRST: unsettled, SECOND: unsettled}
    proof = reconciled(late, message_id=NEW, conversation_id=THREAD, seq=7)
    assert first(proof)["host"]["status"] == "committed"
    unplaced = (None, False, None, None, False, None, False, "attempt_unattributed")
    assert found_by(evidence.offers(late, reconciled=[proof]), 1) == {FIRST: unplaced, SECOND: unplaced}
    # The host's account from before the recovery is of the seat while its send was unknown. It shows the post
    # that links to the first target, and the record then proves no post for it to hold.
    old = host_account(late, {1: []}, {1: {FIRST: [NEW]}})
    kept = (None, None, True, True, True, True, False, "unresolved_effect")
    waited = evidence.offers(late, host=old)
    assert (waited["host"], found_by(waited, 1)) == ("joined", {FIRST: kept, SECOND: unsettled})
    # Beside the recovery that old account is of another state of the seat. What it shows is kept, and it
    # proves no negative: nothing is uninspected by its word and the second target is not unchosen.
    shown = (None, False, True, True, False, True, False, "confirmed")
    outdated = evidence.offers(late, reconciled=[proof], host=old)
    assert (outdated["host"], found_by(outdated, 1)) == ("partial", {FIRST: shown, SECOND: unplaced})
    # The host's account taken again of the reconciled view holds the recovered post, and only that one settles
    # the turn: the first target is confirmed and the second went unchosen.
    fresh = host_account(late, {1: []}, {1: {FIRST: [NEW]}}, reconciled=[proof])
    assert (old["seats"][0]["stored"], fresh["seats"][0]["stored"]) == ([], [NEW])
    assert old["seats"][0]["state"] != fresh["seats"][0]["state"]
    recovered = evidence.offers(late, reconciled=[proof], host=fresh)
    confirmed = (False, False, True, True, False, True, False, "confirmed")
    assert (recovered["host"], found_by(recovered, 1)) == ("joined", {FIRST: confirmed, SECOND: UNCHOSEN})
    # It is the account of that view alone, and beside the record without the recovery it proves no more.
    apart = evidence.offers(late, host=fresh)
    assert (apart["host"], found_by(apart, 1)) == ("partial", {FIRST: kept, SECOND: unsettled})

    # A record that orders no attempts cannot show that nothing was tried, so nothing of it is unchosen.
    plain = tmp_path / "plain"
    recorder, logs = offering(plain, choice | {"targets": [FIRST]}, run="3d4e5f6a", schema=receipts.SCHEMA)
    completed(recorder, logs, 1)
    recorder.close()
    untold = (False, None, None, False, False, None, False, "attempts_unrecorded")
    assert found_by(evidence.offers(plain, host=host_account(plain, {1: []})), 1) == {FIRST: untold}
    # A seat with no sealed assignment was offered nothing that a record can show.
    recorder, log = started_run(tmp_path / "unassigned", seats=1)
    log.close()
    recorder.close()
    [unbound] = evidence.offers(tmp_path / "unassigned")["reservations"]
    assert (unbound["reason"], unbound["observations"], unbound["mode"]) == ("binding_unproven", [], None)

    # Each offer is counted once however often its view is given, and the same post offered in two runs is two
    # offers. Two views that differ for one offer, as before and after the host's account, count it nowhere.
    counted = evidence.tally(proven, after)
    zero = dict.fromkeys(evidence.COUNTED, 0)
    assert counted == {
        "view": evidence.OFFERS,
        "offers": 14,
        "differing": 0,
        "targets": {
            FIRST: zero | {"offers": 6, "inspected": 4, "uncertain": 1, "unchosen": 1},
            SECOND: zero | {"offers": 6, "inspected": 1, "assigned_read": 1, "uncertain": 1, "unchosen": 2},
            THIRD: zero | {"offers": 2, "unchosen": 2},
        },
    }
    assert evidence.tally(proven, after, after, proven) == counted
    apart = evidence.tally(before, after)
    differing = sum(was != now for was, now in zip(observations(before), observations(after), strict=True))
    assert (apart["differing"], apart["offers"]) == (differing, 11 - differing) and differing > 0


def test_an_evidence_launch_keeps_conclusions_counts_and_startup_steps_and_changes_nothing_else(
    workspace, tmp_path, capsys
):
    clocked = monotonic.now() is not None
    north = workspace("north", max_claims_per_credential_per_hour=40)
    thread = board_thread(north)

    def planner(text: str, **fields) -> str:
        return as_role(north, "planner", "send_message", conversation_id=thread, text=text, **fields)["message_id"]

    questions = ("Which ferry runs on Sunday?", "Which bus meets it?")
    asked, other = (planner(text, resolution="open") for text in questions)
    choosing = ["whoami", "list_open_posts", "inspect_open_post", "send_message"]
    picks = Policy("pick-1", tools=choosing, conversation=thread)
    concludes = Policy("pick-2", tools=[*choosing, policy.OUTCOME], conversation=thread)

    def looks(question: str) -> tuple[str, dict]:
        return "inspect_open_post", {"message_id": question, "resolution_seen": question}

    def says(word: str, question: str) -> tuple[str, dict]:
        return policy.OUTCOME, {"outcome": word, "message_id": question}

    def launch(name: str, probe: Probe, seats: dict[str, tuple[Seat, list[str]]], **more) -> tuple[dict, Path]:
        work = [
            {"id": one, "version": 1, "task": f"Synthetic task {one}", "targets": targets}
            for one, (_, targets) in seats.items()
        ]
        record = tmp_path / f"record-{name}"
        made = launcher.launch(
            north.base,
            north.tokens["guest"],
            workspace="north",
            provider="probe",
            client=probe,
            model="m",
            assignments=assignments_file(tmp_path / f"{name}.json", "north", *work),
            goal="synthetic goal",
            record=str(record),
            adapter=Gives({one: seat for one, (seat, _) in seats.items()}),
            **more,
        )
        return made, record

    def read(function, *arguments, **options):
        with connection(north.config.db_path, read_only=True) as db:
            return function(db, north.config, *arguments, **options)

    def inspections() -> int:
        with connection(north.config.db_path, read_only=True) as db:
            return db.execute("SELECT COUNT(*) FROM post_inspections").fetchone()[0]

    def attended(*records: Path, **options) -> dict:
        """The host owner's inspection report over these records, without its cursor, which seals each record."""
        told = read(attention.report, thread, records=[str(one) for one in records], **options)
        return {name: value for name, value in told.items() if name != "page"}

    # Two seats at once and a third. The first inspects and ends with a private conclusion, the second
    # concludes and then replies, and the third's policy does not name the tool. The third reads its one
    # assigned target by its exact ID, which is an ordinary read and no inspection.
    choosing_seat = Seat(policy=concludes, selection="choice")
    reading = Policy("read-1", tools=[*choosing, "get_message"], conversation=thread)
    seats = {
        "quiet": (choosing_seat, [asked, other]),
        "replies": (choosing_seat, [asked, other]),
        "plain": (Seat(policy=reading, selection="assigned"), [asked]),
    }
    reply = {"conversation_id": thread, "text": "synthetic finding", "reply_to": other}
    calls = {
        "1": {
            "look": looks(asked),
            "said": says("already_covered", asked),
            "again": says("already_covered", asked),
            "another": says("unable", asked),
            "unread": says("unchanged", other),
        },
        "2": {"look": looks(other), "said": says("out_of_scope", other), "reply": ("send_message", reply)},
        "3": {"said": says("unchanged", asked), "read": ("get_message", {"message_id": asked})},
    }
    witness = Witness(tmp_path / "notes-one", calls)
    report, record = launch("one", witness, seats, record_schema=receipts.EVIDENCE, concurrency=2)
    assert [seat["outcome"] for seat in report["seats"]] == ["completed"] * 3 and report["record"]["saved"]
    quiet, replies, plain = (witness.note(seat["alias"]) for seat in report["seats"])
    # Only a seat whose policy names it is shown the tool, which names a word and a post and nothing else.
    assert quiet["tools"][policy.OUTCOME] == bridge.OUTCOME_TOOL.input_schema and policy.OUTCOME not in plain["tools"]
    saved = {"recorded": True, "repeated": False}
    assert (quiet["answers"]["said"], quiet["answers"]["again"]) == (saved, saved | {"repeated": True})
    assert quiet["answers"]["another"] == {"is_error": bridge.CONCLUDED["conflict"]}
    assert quiet["answers"]["unread"] == {"is_error": bridge.CONCLUDED["unbound"]}
    assert replies["answers"]["said"] == saved and replies["answers"]["reply"]["created"] is True
    assert "not offered" in plain["answers"]["said"]["is_error"]
    assert plain["answers"]["read"]["text"] == questions[0]
    posted = replies["answers"]["reply"]["message_id"]

    board, files, kept_rows = board_rows(north), saved_bytes(record), inspections()
    rounds, strict = attended(record), attended(record, submission={})
    assert kept_rows == 2  # the exact read left no inspection
    # The host owner's report counts these turns as it would without a conclusion: the first seat completed
    # in silence and is a possible pass, and the second is a linked responder.
    by_question = {found["message_id"]: found for found in strict["rounds"]}
    assert list(by_question) == [asked, other]
    weighed = ("inspectors", "linked_responders", "possible_passes", "eligible_choice_turns")
    assert [by_question[asked][name] for name in weighed] == [1, 0, 1, 1]
    assert [by_question[other][name] for name in weighed] == [1, 1, 0, 1]
    quietly = by_question[asked]["completed_without_follow_up"]
    assert (quietly["total"], quietly["silent"]) == (1, 1)
    assert by_question[other]["completed_without_follow_up"]["total"] == 0
    # The stricter count is asked for with no evidence of the caller's, so nothing is eligible and each turn
    # is left out for that reason alone. A conclusion is no such evidence and makes no turn a clean silence.
    nothing = {"eligible": 0, "clean_silent": 0, "rate": None}
    unread = "evidence_missing" if clocked else "settlement_unread"  # a silence ends at the launcher's reading
    for question, why in ((asked, unread), (other, "evidence_missing")):
        counted = nothing | {"responded": 0, "explicit": 0, "excluded": {why: 1}, "by_model": {"m": nothing}}
        assert by_question[question]["eligibility"] == counted, question
    assert strict["eligibility"] == {"version": attention.ELIGIBILITY, "evidence": 0}
    assert {name: value for name, value in strict.items() if name != "eligibility"}.keys() == rounds.keys()
    # A disposable copy of the record without one optional line gives the same two reports, count for count,
    # and the same seats apart from the three keys those lines gave.
    bare = tmp_path / "record-bare"
    shutil.copytree(record, bare)
    for path in bare.glob("sends-*.jsonl"):
        whole = path.read_text().splitlines()
        needed = [line for line in whole if json.loads(line)["event"] not in receipts.OPTIONAL]
        path.write_text("".join(line + "\n" for line in needed))
        assert len(needed) < len(whole)  # every seat's log held some
    assert (attended(bare), attended(bare, submission={})) == (rounds, strict)
    seen = evidence.view(record)
    assert [without(seat) for seat in evidence.view(bare)["seats"]] == [without(seat) for seat in seen["seats"]]
    one, two, three = seen["seats"]
    assert (len(three["reads"]), three["inspections"]) == (1, [])
    word = {"source": "worker", "state": "recorded"}
    assert one["conclusion"] == word | {"code": "already_covered", "message_id": asked, "opening": asked, "refused": 2}
    assert two["conclusion"] == word | {"code": "out_of_scope", "message_id": other, "opening": other, "refused": 0}
    none = {"source": "worker", "state": "absent", "code": None, "message_id": None, "opening": None, "refused": 0}
    assert three["conclusion"] == none
    # A conclusion is no post, no attempt, no refused write and no gap, and it hides no post that followed it.
    for seat in seen["seats"]:
        assert (seat["coverage"], seat["gaps"]) == ("complete", [])
        assert (seat["blocked_writes"], seat["rejected"]) == (None, None)
        assert seat["attempts"]["entries"] == [] and seat["execution"]["outcome"] == "completed"
    assert (one["posts"], one["intents"], len(one["inspections"])) == ([], [], 1)
    assert [post["message_id"] for post in two["posts"]] == [posted] and two["uncertain"] == []
    # The adapter's counts are kept under their source, each number only where it was given whole.
    counts = [
        {"source": "provider", "action": "search", "requested": 3, "failed": 1, "returned": None},
        {"source": "tool", "action": "open", "requested": 2, "failed": None, "returned": 2},
    ]
    spans = {"relay": 0.25, "native_setup": 1.5, "session": None}
    assert all(seat["observed"] == counts and seat["startup"]["client"] == spans for seat in seen["seats"])
    if clocked:  # each step of each seat's start was read once on one clock, and only the third seat read
        for seat, read_once in zip(seen["seats"], (0, 0, 1), strict=True):
            assert seat["startup"]["counts"] == dict.fromkeys(receipts.MARKS, 1) | {"first_read": read_once}
            measured = {name for name, value in seat["startup"]["seconds"].items() if value is not None}
            unmeasured = set() if read_once else {"first_read"}
            assert (seat["startup"]["clock"], measured) == ("one", set(evidence.STARTUP) - unmeasured)
        # The one real read came back after the bridge began to serve and before the client returned.
        timed = three["startup"]["seconds"]
        assert timed["first_usable_tool"] <= timed["first_read"] <= timed["invocation"]

    # The host's own account of the run, and what it adds to the record's: only the host knows that a seat
    # inspected nothing else, and which post of a seat links to which of its targets.
    account = read(attention.host_evidence, record)
    assert (account["evidence"], account["workspace"], account["run"]) == ("host-evidence/v1", "north", report["run"])
    hosted = [
        (seat["seat"], [look["message_id"] for look in seat["inspections"]], seat["linked"])
        for seat in account["seats"]
    ]
    assert hosted == [(1, [asked], {}), (2, [other], {other: [posted]}), (3, [], {})]
    # It is sealed, and each entry is of its seat's assignment and of the seat as the record reads now, with
    # the post the record proves for the second seat.
    assert account["seal"] == evidence.host_seal(account) and account["observations_through"] > 0
    for entry, seat in zip(account["seats"], seen["seats"], strict=True):
        assert entry.keys() == set(evidence.HOSTED)
        assert (entry["assignment"], entry["revision"]) == (seat["assignment_id"], seat["assignment_version"])
        assert entry["state"] == evidence.seat_state(seat)
        assert entry["identity"] == evidence.seat_identity(seat)
    assert [entry["stored"] for entry in account["seats"]] == [[], [posted], []]
    inspected = (True, False, False, False, False, True, False, "inspected")
    unplaced = (None, False, None, None, False, None, False, "attempt_unattributed")
    alone = evidence.offers(record)
    assert found_by(alone, 1) == {asked: inspected, other: UNVOUCHED}
    assert found_by(alone, 2) == {asked: unplaced, other: (True, False, None, None, False, True, False, "inspected")}
    offered = evidence.offers(record, host=account)
    assert (alone["host"], offered["host"]) == ("none", "joined")
    assert found_by(offered, 1) == {asked: inspected, other: UNCHOSEN}
    assert found_by(offered, 2) == {asked: UNCHOSEN, other: (True, False, True, True, False, True, False, "confirmed")}
    assert found_by(offered, 3) == {asked: (False, True, False, False, False, None, False, "read_not_selected")}
    zero = dict.fromkeys(evidence.COUNTED, 0)
    assert evidence.tally(offered, offered)["targets"] == {
        asked: zero | {"offers": 3, "inspected": 1, "assigned_read": 1, "unchosen": 1},
        other: zero | {"offers": 2, "inspected": 1, "attempted": 1, "confirmed": 1, "unchosen": 1},
    }
    # None of these reads wrote anything: the board, the host's inspections, the record and the strict
    # attention report are what they were.
    assert (board_rows(north), saved_bytes(record), inspections()) == (board, files, kept_rows)
    assert (attended(record), attended(record, submission={})) == (rounds, strict) and evidence.view(record) == seen

    # A second launch under a client with no such account, one seat at a time. The first seat's client starts
    # its bridge twice, the second fails after its calls, the third is handed the first seat's binding, the
    # fourth is stopped while it hangs and the fifth is still waiting for its turn when the stop comes.
    bindings: dict[int, str] = {}

    def swap(seat_file: Path) -> None:
        seat = json.loads(seat_file.read_text())
        bindings[seat["record"]["seat"]] = seat["binding"]
        if seat["record"]["seat"] == 3:
            seat_file.write_text(json.dumps(seat | {"binding": bindings[1]}))

    calls = {
        "1": {"look": looks(asked), "said": says("insufficient_proof", asked)},
        "2": {"look": looks(other), "said": says("unable", other)},
        "3": {"look": looks(asked)},
        "4": {"look": looks(other)},
    }
    restarts = Restarts(tmp_path / "notes-two", calls, swap)
    stop = threading.Event()

    def interrupt() -> None:
        """Stop the launch once the last seat's client has made its calls and hangs. The third leaves no note."""
        deadline = time.monotonic() + 120
        while len(list(restarts.notes.glob("*.json"))) < 3 and time.monotonic() < deadline:
            if stop.wait(0.02):
                return
        stop.set()

    watcher = threading.Thread(target=interrupt)
    watcher.start()
    try:
        names = ("again", "crash", "swapped", "hangs", "queued")
        five = {name: (choosing_seat, [asked, other]) for name in names}
        again, record_two = launch("two", restarts, five, record_schema=receipts.EVIDENCE, concurrency=1, stop=stop)
    finally:
        stop.set()
        watcher.join()
    ended = ["completed", "failed", "failed", "interrupted", "not_started"]
    assert [seat["outcome"] for seat in again["seats"]] == ended
    assert again["record"]["saved"] is True
    # The bridge that started again found the conclusion already there and the host's one observation.
    retold = restarts.note(again["seats"][0]["alias"])["answers"]
    assert retold["said"] == saved | {"repeated": True} and "observation_id" in retold["look"]
    restarted = evidence.view(record_two)
    *ran, queued = restarted["seats"]
    assert [seat["conclusion"]["state"] for seat in ran] == ["recorded", "recorded", "absent", "absent"]
    assert [seat["conclusion"]["code"] for seat in ran] == ["insufficient_proof", "unable", None, None]
    assert [seat["conclusion"]["refused"] for seat in ran] == [0, 0, 0, 0]
    assert [len(seat["inspections"]) for seat in ran] == [1, 1, 0, 1]
    # A client with no account of its own leaves none, and its turns end as they always did.
    assert all(seat["observed"] == [] and not any(seat["startup"]["client"].values()) for seat in ran)
    assert (ran[0]["coverage"], ran[0]["gaps"]) == ("complete", [])
    # The seat that was cancelled before its client started has no log, so it has none of the three keys.
    assert (queued["execution"]["outcome"], queued["coverage"]) == ("not_started", "no_log")
    assert not set(PRIVATE) & queued.keys()
    # A conclusion settles nothing about a turn that failed or was stopped.
    held = [one["reason"] for one in evidence.offers(record_two)["reservations"]]
    assert held == [None, "interrupted", "interrupted", "interrupted", "never_started"]
    # The host kept one inspection for each seat that made one, however often its bridge started, and no post.
    assert inspections() == kept_rows + 3 and board_rows(north)["posts"] == board["posts"]
    if clocked:
        twice, _, swapped, stopped = (seat["startup"] for seat in ran)
        serving = receipts.BRIDGE_MARKS[:-1]
        assert [twice["counts"][step] for step in serving] == [2] * 6  # the second caller lists the tools again
        assert twice["counts"]["invoking"] == 1  # and the launcher started the one client once
        assert [swapped["counts"][step] for step in serving] == [1, 1, 1, 0, 0, 0]  # it was never confirmed
        assert swapped["seconds"]["catalog_discovery"] is not None
        assert (swapped["seconds"]["identity_check"], swapped["seconds"]["first_usable_tool"]) == (None, None)
        # The seat stopped while its client hung was serving, and its turn is timed to the launcher's stop.
        assert (stopped["counts"]["serving"], stopped["counts"]["returned"]) == (1, 1)
        assert stopped["seconds"]["first_call"] <= stopped["seconds"]["invocation"]

    # Both runs in one summary, under the caller's own label. An unknown is counted as one and is never a zero.
    summary = startup.summary([record, record_two, tmp_path / "missing"], "fixture results")
    assert (summary["summary"], summary["label"], summary["billing"]) == (startup.SUMMARY, "fixture results", None)
    assert summary["records"] == {"read": 2, "unreadable": 1}
    outcomes = {"completed": 4, "failed": 2, "interrupted": 1, "not_started": 1}
    assert summary["seats"] == {"measured": 7, "unmeasured": 1, "outcomes": outcomes}  # the cancelled seat is the one
    assert summary["client"]["relay"] == {"measured": 3, "unknown": 4, "median": 0.25, "p90": 0.25, "max": 0.25}
    assert summary["client"]["session"] == {"measured": 0, "unknown": 7, "median": None, "p90": None, "max": None}
    if clocked:
        assert summary["clocks"] == {"one": 7}
        assert summary["counts"]["bridge_started"] == {"seats": 7, "readings": 8, "repeated": 1}
        assert summary["counts"]["identity_confirmed"] == {"seats": 6, "readings": 7, "repeated": 1}
        assert summary["counts"]["first_read"] == {"seats": 1, "readings": 1, "repeated": 0}
        usable, exact = summary["seconds"]["first_usable_tool"], summary["seconds"]["first_read"]
        assert (usable["measured"], usable["unknown"]) == (6, 1) and usable["median"] <= usable["p90"] <= usable["max"]
        # One seat made one real exact read, so it is one measurement and six unknowns, and never six zeros.
        assert (exact["measured"], exact["unknown"]) == (1, 6)
        assert exact["median"] == exact["p90"] == exact["max"] == seen["seats"][2]["startup"]["seconds"]["first_read"]
        assert summary["seconds"]["invocation"]["measured"] == 7
        assert summary["worker_seconds"] > 0 and summary["elapsed_seconds"] > 0
    # The command prints the same summary. It names no seat, alias, path or post.
    capsys.readouterr()
    assert startup.main(["fixture results", str(record), str(record_two)]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed == startup.summary([record, record_two], "fixture results") and startup.main([]) == 2
    for private in ("swarm-", "msg_", "alias", str(tmp_path)):
        assert private not in json.dumps(printed), private
    if os.environ.get("BATON_STARTUP_FIXTURE"):  # for the operator's own copy of these fixture results
        Path(os.environ["BATON_STARTUP_FIXTURE"]).write_text(json.dumps(printed, indent=2) + "\n")

    # The same two seats on a record that keeps none of this: the same tools but the one, the same outcomes,
    # the same strict lines, and not one optional line.
    calls = {"1": {"look": looks(asked)}, "2": {"look": looks(other), "reply": ("send_message", reply)}}
    unmeasured = Witness(tmp_path / "notes-off", calls)
    two_seats = {name: (Seat(policy=picks, selection="choice"), [asked, other]) for name in ("quiet", "replies")}
    earlier, record_off = launch("off", unmeasured, two_seats, record_schema=receipts.DIAGNOSTICS, concurrency=2)
    assert [seat["outcome"] for seat in earlier["seats"]] == ["completed"] * 2 and earlier["record"]["saved"]
    silent, answered = (unmeasured.note(seat["alias"]) for seat in earlier["seats"])
    assert set(silent["tools"]) == set(quiet["tools"]) - {policy.OUTCOME}
    assert answered["answers"]["reply"]["created"] is True
    plainly = [line["event"] for line in lines(record_off, 2)]
    assert plainly == [line["event"] for line in lines(record, 2) if line["event"] not in receipts.OPTIONAL]
    assert plainly == ["opened", "inspected", "intent", "result", "saved", "closed"]
    assert not any(set(PRIVATE) & seat.keys() for seat in evidence.view(record_off)["seats"])
    unread = startup.summary([record_off], "fixture results")
    assert unread["seats"] == {"measured": 0, "unmeasured": 2, "outcomes": {"completed": 2}}
    assert unread["worker_seconds"] is None  # two clients ran and neither was measured, so it is unknown, not 0
    # A policy that names the tool is refused on such a record before anything is made or asked.
    refused = {"quiet": (choosing_seat, [asked, other])}
    with pytest.raises(InvalidRequest, match=policy.OUTCOME):
        launch("refused", Probe(tmp_path / "notes-refused", {}), refused, record_schema=receipts.DIAGNOSTICS)
    assert not (tmp_path / "record-refused").exists()

    # Neither record nor any view of one holds a post's text, a word of the client's own, a thread or a login.
    kept = saved_bytes(record, record_two) + json.dumps([seen, restarted, account, offered, summary]).encode()
    for private in (*questions, "synthetic finding", "private", thread, *north.tokens.values()):
        assert private.encode() not in kept, private
