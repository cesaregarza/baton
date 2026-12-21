"""The `seat-evidence/v1` view of a saved run: every planned seat, with execution apart from what it posted.

The mixed run goes through `launcher.launch` on a real local host and is read back through `receipts.inspect`.
Reports and pages come from `recovery.reconcile` and `collector.collect`. Everything here is synthetic.
"""

from __future__ import annotations

import json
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
from test_swarm_adapter import FOUND, PROBE, Probe, load_example, note_form, submitted
from test_swarm_send_proof import TWICE, Replies, replied

from baton import remote
from baton.cli.main import main
from baton.swarm import bridge, collector, evidence, launcher, receipts, recovery
from baton.swarm.providers import Turn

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
