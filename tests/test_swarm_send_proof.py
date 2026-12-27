"""What a seat's bridge forwards, saves and tells the model about one send, and what a supervisor recovers later.

The hosts are the real local ones `test_swarm` starts, or small stand-ins that answer with a chosen MCP result.
Everything is synthetic.
"""

from __future__ import annotations

import json
import os
import re
import time

import anyio
import pytest
import test_swarm as swarm
from mcp import types

from baton import remote, send_proof
from baton.cli.main import main
from baton.database import connection
from baton.errors import InvalidRequest
from baton.messages.content import new_request_id
from baton.swarm import attention, bridge, journal, policy, receipts, recovery, results

workspace = swarm.workspace  # the fixture that starts a real host for one named workspace

WARNING = "may already be on the board"
SECRETS = ("the-binding",)
KEYED = swarm.POST | {"request_id": "20261220T000000Z-0123456789ab"}  # a send under the model's own request ID


class Through:
    """The real host behind a seat's bridge, reached over MCP. With `lose` it answers and the reply never arrives."""

    def __init__(self, host, binding: str, lose: bool = False) -> None:
        self.host, self.binding, self.lose = host, binding, lose
        self.sent: list[dict] = []
        self.results: list[types.CallToolResult] = []

    async def call_tool(self, name: str, arguments: dict) -> types.CallToolResult:
        self.sent.append(arguments)
        async with remote.session(self.host.base, self.host.tokens["guest"], name) as send:
            result = await send({**arguments, "token": self.binding})
        self.results.append(result)
        if self.lose:
            raise ConnectionError("the reply was lost")
        return result


class Replies:
    """A host that answers each send with the MCP result `make` builds from the arguments it was sent."""

    def __init__(self, make) -> None:
        self.make, self.calls = make, []

    async def call_tool(self, name: str, arguments: dict) -> types.CallToolResult:
        self.calls.append(arguments)
        return self.make(arguments)


def replied(answer, **shape) -> types.CallToolResult:
    """The MCP result a host makes for an answer: one text block of JSON and the same object beside it."""
    text = types.TextContent(type="text", text=json.dumps(answer))
    return types.CallToolResult(**({"content": [text], "structured_content": answer, "is_error": False} | shape))


def through(host: Through, log: receipts.SendLog, arguments: dict) -> types.CallToolResult:
    return anyio.run(bridge.recorded_send, host, log, arguments, (host.binding,))


def seated(north, record) -> tuple[receipts.Recorder, receipts.SendLog, dict]:
    """A recorded run of one seat that holds a real alias on `north`, with that seat's send log."""
    recorder = receipts.create(record, agents=1, **swarm.PLAN)
    version = recorder.assign("the prompt")
    bound = swarm.as_role(north, "guest", "claim_alias", name="swarm-0a1b2c3d-1", passphrase="synthetic words")
    recorder.admit(1)
    assert recorder.identity(1, bound["alias"], bound["code"]) and recorder.start(1, version)
    return recorder, receipts.SendLog(recorder.seat_file(1, bound["alias_id"])["record"]), bound


def completed(record, bound: dict, acts, alias_id: str | None = None, work: dict | None = None) -> str:
    """A saved run of one seat bound as `bound`, whose client did `acts` with its send log and then completed.

    `alias_id` is what the seat's bridge was told its alias is, when that is not the alias the host bound.
    """
    recorder = receipts.create(record, agents=1, work=[work] if work else None, **swarm.PLAN)
    version = recorder.assign("the prompt", [receipts.prompt_digest("the prompt")] if work else None)
    recorder.admit(1)
    assert recorder.identity(1, bound["alias"], bound["code"]) and recorder.start(1, version)
    log = receipts.SendLog(recorder.seat_file(1, alias_id or bound["alias_id"])["record"])
    acts(log)
    log.close()
    recorder.settle(1, False)
    assert recorder.outcome(1, {"outcome": "completed"}) and recorder.note("finished")
    recorder.close()
    return str(record)


# The stock parser would keep the last of the two targets and send a list the model never plainly named.
TWICE = '[{"kind":"review","message_id":"' + swarm.ASKED + '","message_id":"' + swarm.SEEN + '"}]'


def interrupted(recorder: receipts.Recorder) -> None:
    """The launcher stopped the seat's client, closed its log and saved how it ended."""
    recorder.settle(1, True)
    assert recorder.outcome(1, {"outcome": "interrupted"})
    recorder.close()


def thread_on(north, title: str) -> str:
    made = swarm.as_role(north, "planner", "create_conversation", title=title, participants=["planner", "worker"])
    return made["conversation_id"]


def placed(north) -> dict[str, dict]:
    """Every stored post by ID: its conversation, its place there, its parent and its text."""
    with connection(north.config.db_path) as db:
        rows = db.execute("SELECT id, conversation_id, conversation_seq, reply_to, text FROM posts").fetchall()
        return {row["id"]: {key: row[key] for key in row.keys()} for row in rows}


def kept(north) -> dict[str, list]:
    """The rows a send can add: the post, its request, its links and its resolution step."""
    rows = swarm.board_rows(north)
    return {table: rows[table] for table in ("posts", "message_requests", "post_references", "post_resolutions")}


def reconciled(north, record, monkeypatch, capsys) -> dict:
    """`baton swarm reconcile` as the planner, a persistent role that can read the thread."""
    monkeypatch.setenv(remote.TOKEN_ENV, north.tokens["planner"])
    assert main(["--host", north.base, "swarm", "reconcile", str(record)]) == 0
    return json.loads(capsys.readouterr().out)


def test_either_spelling_of_a_references_list_is_one_send_from_the_wire_to_recovery(
    workspace, tmp_path, monkeypatch, capsys
):
    north = workspace("north")
    record = tmp_path / "run"

    def said(text: str, **where) -> str:
        return swarm.as_role(north, "planner", "send_message", text=text, **where)["message_id"]

    thread, elsewhere = thread_on(north, "Reviewed"), thread_on(north, "Elsewhere")
    claim, second = (said(f"synthetic claim {number}", conversation_id=thread) for number in (1, 2))
    opened = [said(f"synthetic open question {number}", conversation_id=thread, resolution="open") for number in (1, 2)]
    foreign, direct = said("synthetic foreign post", conversation_id=elsewhere), said("synthetic note", to="worker")
    links = [{"kind": "review", "message_id": claim}, {"kind": "correction", "message_id": second}]
    spellings = {"an array": links, "a JSON list": json.dumps(links)}
    recorder, log, bound = seated(north, record)
    host, lossy = Through(north, bound["binding_token"]), Through(north, bound["binding_token"], lose=True)

    for position, (name, given) in enumerate(spellings.items()):
        # Sent normally, either spelling is the list on the wire and in the host's answer, in the order given.
        review = {"conversation_id": thread, "text": f"synthetic review as {name}", "references": given}
        answer = receipts.answer_of(through(host, log, review))
        assert (answer.get("created"), answer.get("references"), host.sent[-1]["references"]) == (True, links, links)
        # A post that also answers and resolves another post is stored, and its reply never reaches the bridge.
        settling = review | {"text": f"synthetic settlement as {name}"}
        settling |= {"reply_to": opened[position], "resolution": "resolve"}
        warned = through(lossy, log, settling)
        assert warned.is_error and WARNING in warned.content[0].text, name
        assert lossy.sent[-1]["references"] == links, name
        assert send_proof.send_digest(bound["alias_id"], lossy.sent[-1]) == receipts.send_digest(
            bound["alias_id"], settling | {"references": links}
        ), name
    stored = [receipts.answer_of(result) for result in lossy.results]
    for answer, parent in zip(stored, opened, strict=True):
        assert (answer["created"], answer["references"]) == (True, links)
        assert answer["resolution"] == {"action": "resolve", "message_id": parent}

    # One request ID under both spellings is one post. Another target under that ID is a conflict.
    key = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-chosen-by-the-model"
    retried = {"conversation_id": thread, "text": "synthetic retried review", "request_id": key}
    first, again = (
        receipts.answer_of(through(host, log, retried | {"references": given})) for given in spellings.values()
    )
    assert (first["created"], again["created"], again["message_id"]) == (True, False, first["message_id"])
    assert first["references"] == again["references"] == links
    conflict = receipts.answer_of(through(host, log, retried | {"references": json.dumps(links[:1])}))
    assert conflict["error"] == "idempotency_conflict"

    # Targets the host refuses store nothing, in either spelling. A list goes on as the list, and a string that
    # spells no list goes on as the string it was, for the host to refuse. Nothing is dropped on the way.
    refused_lists = {
        "a target named twice": [links[0], {"kind": "correction", "message_id": claim}],
        "a hidden target": [{"kind": "review", "message_id": direct}],
        "a target in another conversation": [{"kind": "review", "message_id": foreign}],
        "a target with no kind": [{"message_id": claim}],
    }
    unstored = [
        (name, given, listed) for name, listed in refused_lists.items() for given in (listed, json.dumps(listed))
    ]
    unstored += [(name, given, given) for name, given in (("null", "null"), ("an object", json.dumps(links[0])))]
    unstored += [("words", "review", "review")]
    before = kept(north)
    for name, given, wire in unstored:
        post = {"conversation_id": thread, "text": "synthetic refused review", "references": given}
        refusal = receipts.answer_of(through(host, log, post))
        assert refusal["error"] == "invalid_request" and host.sent[-1]["references"] == wire, (name, given)
    assert kept(north) == before

    # A record from before this change saved the digest of the string as it was sent. The host stored the
    # post under the list's digest, so the old line matches nothing and is not repaired.
    old = {"conversation_id": thread, "text": "synthetic old review", "references": json.dumps(links)}
    old["request_id"] = new_request_id()
    raw_digest = receipts.send_digest(bound["alias_id"], old)
    assert raw_digest != receipts.send_digest(bound["alias_id"], receipts.as_sent(old))
    intent = {"seat": 1, "send": "f" * 16, "request": receipts.request_hash(old["request_id"])}
    assert log._save("intent", intent | {"request_id": old["request_id"], "digest": raw_digest}, log._open)
    assert swarm.as_role(north, "guest", "send_message", **old, token=bound["binding_token"])["references"] == links
    interrupted(recorder)

    posts = placed(north)
    assert [posts[answer["message_id"]]["reply_to"] for answer in stored] == opened
    assert [post["text"] for post in posts.values()].count("synthetic retried review") == 1
    board, files = swarm.board_rows(north), swarm.saved_bytes(record)
    sends = receipts.inspect(record)["seats"][0]["sends"]
    assert [(send["status"], send["stage"]) for send in sends] == [
        ("confirmed", "answered"),
        ("unknown", "no_reply"),
        ("confirmed", "answered"),
        ("unknown", "no_reply"),
        ("confirmed", "answered"),
        ("replayed", "answered"),
        *[("refused", "answered")] * (1 + len(unstored)),
        ("unknown", "unestablished"),
    ]
    assert sends[6]["refusal"] == "idempotency_conflict"
    assert {send["refusal"] for send in sends[7:-1]} == {"invalid_request"}
    assert sends[4]["digest"] == sends[5]["digest"] != sends[6]["digest"]
    for unsaved in (json.dumps(links), claim, second, "synthetic", key):  # no input is kept, in either spelling
        assert unsaved.encode() not in files, unsaved

    # A supervisor finds each lost post by the request ID the bridge made: the exact post, thread and place.
    report = reconciled(north, record, monkeypatch, capsys)
    assert (report["observed"], report["released"]) == ({"committed": 2, "unknown": 1}, 0)
    *found, unrepaired = report["seats"][0]["sends"]
    for send, answer, wire in zip(found, stored, lossy.sent, strict=True):
        message_id = answer["message_id"]
        assert send["request_id"] == wire["request_id"] and re.fullmatch(
            r"\d{8}T\d{6}Z-[a-f0-9]{12}", wire["request_id"]
        )
        assert send["host"] == {
            "status": "committed",
            "message_id": message_id,
            "conversation_id": thread,
            "seq": posts[message_id]["conversation_seq"],
        }
    assert (unrepaired["digest"], unrepaired["host"]) == (raw_digest, {"status": "unknown", "reason": "not_proven"})
    assert swarm.board_rows(north) == board and swarm.saved_bytes(record) == files


def test_a_lost_reply_stops_the_guest_and_is_reconciled_with_one_host_write_and_no_retry(
    workspace, tmp_path, monkeypatch, capsys
):
    north = workspace("north")
    record = tmp_path / "run"
    thread = thread_on(north, "Findings")
    recorder, log, bound = seated(north, record)
    host, lossy = Through(north, bound["binding_token"]), Through(north, bound["binding_token"], lose=True)
    post = {"conversation_id": thread, "text": "synthetic finding"}
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())

    # The host stored the post and the reply was lost. The model is told the post may exist and to stop.
    warned = through(lossy, log, post)
    told = warned.content[0].text
    assert warned.is_error and told == bridge.LOST and WARNING in told and "Stop" in told  # fixed words only
    assert len(lossy.sent) == 1  # the bridge sent it once and did not try again
    # The model may still post the same words twice on purpose under two keys, and replay one of them safely.
    keys = [f"{stamp}-first-key", f"{stamp}-second-key"]
    twice = [receipts.answer_of(through(host, log, post | {"request_id": key})) for key in (*keys, keys[0])]
    assert [answer["created"] for answer in twice] == [True, True, False]
    assert twice[0]["message_id"] == twice[2]["message_id"] != twice[1]["message_id"]
    # A lost reply under the model's own key is as uncertain, and only a hash of that key is kept.
    assert WARNING in through(lossy, log, post | {"request_id": f"{stamp}-lost-key"}).content[0].text
    # The host's own refusal is passed on as the host gave it, with no warning.
    refused = through(host, log, post | {"conversation_id": "conv_not_on_this_board"})
    assert "error" in receipts.answer_of(refused) and WARNING not in refused.model_dump_json()
    interrupted(recorder)

    posts = placed(north)
    lost_id = receipts.answer_of(lossy.results[0])["message_id"]
    assert sum(found["text"] == "synthetic finding" for found in posts.values()) == 4
    board, files = swarm.board_rows(north), swarm.saved_bytes(record)
    # Read offline, the record says how far each send came, under a key of its own.
    sends = receipts.inspect(record)["seats"][0]["sends"]
    assert [(send["status"], send["stage"]) for send in sends] == [
        ("unknown", "no_reply"),
        ("confirmed", "answered"),
        ("confirmed", "answered"),
        ("replayed", "answered"),
        ("unknown", "no_reply"),
        ("refused", "answered"),
    ]
    assert len({send["send"] for send in sends}) == 6 and all(send["request_id"] is None for send in sends[1:5])
    assert sends[1]["request"] == sends[3]["request"] != sends[2]["request"]
    assert not any(secret.encode() in files for secret in (*keys, f"{stamp}-lost-key", "synthetic finding"))

    report = reconciled(north, record, monkeypatch, capsys)
    assert (report["observed"], report["released"]) == ({"committed": 1, "unknown": 1}, 0)
    assert report["host"] == {"asked": 1, "failure": None}
    found, hashed = report["seats"][0]["sends"]
    assert (found["send"], found["stage"], found["local_status"]) == (sends[0]["send"], "no_reply", "unknown")
    assert found["host"] == {
        "status": "committed",
        "message_id": lost_id,
        "conversation_id": thread,
        "seq": posts[lost_id]["conversation_seq"],
    }
    assert (hashed["send"], hashed["host"]) == (
        sends[4]["send"],
        {"status": "unknown", "reason": "explicit_request_id"},
    )
    # Nothing was sent again or released: the board, the record and its offline reading are as they were.
    assert swarm.board_rows(north) == board and swarm.saved_bytes(record) == files
    assert receipts.inspect(record)["seats"][0]["sends"] == sends


def test_an_answer_whose_save_failed_after_its_line_was_written_stays_unknown_and_is_reconciled(
    workspace, tmp_path, monkeypatch, capsys
):
    north = workspace("north")
    record = tmp_path / "run"
    thread = thread_on(north, "Findings")
    recorder, log, bound = seated(north, record)
    host = Through(north, bound["binding_token"])
    post = {"conversation_id": thread, "text": "synthetic finding"}
    sync, unlink, synced = os.fsync, os.unlink, []

    def fails_on_the_answer(fd: int) -> None:
        """The intent's line is synced. The answer's line is written whole and its sync fails."""
        if fd == log._fd:
            synced.append(fd)
            if len(synced) == 2:
                raise OSError("input/output error")
        sync(fd)

    def keeps_the_marker(name, *args, **where) -> None:
        """As on a filesystem that has gone read-only: the seat's marker cannot be removed either."""
        if str(name).startswith("intact-"):
            raise OSError("read-only file system")
        unlink(name, *args, **where)

    monkeypatch.setattr(os, "fsync", fails_on_the_answer)
    monkeypatch.setattr(os, "unlink", keeps_the_marker)
    told = through(host, log, post)
    # The host stored the post and answered. The model is told the answer was not saved, and to stop.
    stored = receipts.answer_of(host.results[0])
    assert stored["created"] is True and told.is_error and told.content[0].text == bridge.UNSAVED
    # The whole line is in the file with the marker still beside it, and no `saved` line follows it.
    kept_bytes = swarm.saved_bytes(record)
    assert len(synced) == 2 and b'"status":"confirmed"' in kept_bytes and b'"event":"saved"' not in kept_bytes
    assert (record / "intact-1").exists()
    unsent = through(host, log, post)
    assert "no send occurred" in unsent.content[0].text and len(host.sent) == 1  # and nothing is sent after it
    recorder.settle(1, False)
    assert not recorder.saved  # the launcher does not close a log with an unsaved answer as a clean one
    recorder.close()

    # The line whose save failed is not evidence. The send reads as unknown, not as confirmed.
    board, files = swarm.board_rows(north), swarm.saved_bytes(record)
    [seat] = receipts.inspect(record)["seats"]
    [send] = seat["sends"]
    assert (seat["send_log"], send["status"], send["stage"]) == ("incomplete", "unknown", "result_unsaved")
    assert "message_id" not in send and receipts.summary(record)["seats"][0]["sends"]["unknown"] == 1
    # So a supervisor is still asked about it and finds the one post. Nothing is sent again.
    report = reconciled(north, record, monkeypatch, capsys)
    assert (report["observed"], report["host"]["asked"], report["released"]) == ({"committed": 1, "unknown": 0}, 1, 0)
    [found] = report["seats"][0]["sends"]
    posts = placed(north)
    assert (found["send"], found["stage"], found["local_status"]) == (send["send"], "result_unsaved", "unknown")
    assert found["host"] == {
        "status": "committed",
        "message_id": stored["message_id"],
        "conversation_id": thread,
        "seq": posts[stored["message_id"]]["conversation_seq"],
    }
    assert sum(post["text"] == "synthetic finding" for post in posts.values()) == 1
    assert swarm.board_rows(north) == board and swarm.saved_bytes(record) == files


def test_a_settling_answer_counts_only_with_its_saved_line_and_an_older_log_reads_as_it_did(tmp_path, monkeypatch):
    def read(record) -> tuple:
        [seat] = receipts.inspect(record)["seats"]
        return seat["send_log"], [(send["status"], send["stage"]) for send in seat["sends"]]

    def sent(log: receipts.SendLog) -> types.CallToolResult:
        return swarm.bridge_send(swarm.RecordedHost(swarm.stored), log)

    def unsent(log: receipts.SendLog) -> bool:
        host = swarm.RecordedHost(swarm.stored)
        return "no send occurred" in swarm.bridge_send(host, log).content[0].text and not host.calls

    # The answer is written and synced, and then its `saved` line cannot be synced. The answer is kept, so
    # the model gets the host's own result, and the line that reached the file is true to it.
    sync, synced = os.fsync, []
    recorder, log = swarm.started_run(tmp_path / "late", seats=1)

    def fails_on_the_third(fd: int) -> None:
        if fd == log._fd:
            synced.append(fd)
            if len(synced) == 3:
                raise OSError("input/output error")
        sync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fails_on_the_third)
        assert not sent(log).is_error and len(synced) == 3
    assert read(tmp_path / "late") == ("failed", [("confirmed", "answered")]) and unsent(log)
    recorder.close()

    # The `saved` line cannot be written at all. The model still gets the result, and the record does not
    # count an answer with no `saved` line, so the send is one a supervisor is asked about.
    recorder, log = swarm.started_run(tmp_path / "unmarked", seats=1)
    append = journal._append

    def no_saved_line(fd: int, *records: dict) -> None:
        if records[0]["event"] == "saved":
            raise OSError("no space left on device")
        append(fd, *records)

    with monkeypatch.context() as patch:
        patch.setattr(journal, "_append", no_saved_line)
        assert not sent(log).is_error
    assert read(tmp_path / "unmarked") == ("failed", [("unknown", "result_unsaved")]) and unsent(log)
    recorder.settle(1, False)
    assert not recorder.saved
    recorder.close()

    # Two sound sends, and then their log with lines taken out. An answer with no `saved` line is not counted.
    recorder, log = swarm.started_run(tmp_path / "sound", seats=1)
    assert not sent(log).is_error and not sent(log).is_error
    path = tmp_path / "sound" / "sends-1.jsonl"
    opened, *lines = path.read_bytes().splitlines(keepends=True)
    assert [json.loads(line)["event"] for line in lines] == ["intent", "result", "saved"] * 2
    assert json.loads(opened)["saves"] is True and read(tmp_path / "sound")[1] == [("confirmed", "answered")] * 2
    path.write_bytes(opened + b"".join(lines[:5]))
    assert read(tmp_path / "sound") == ("incomplete", [("confirmed", "answered"), ("unknown", "result_unsaved")])
    path.write_bytes(opened + b"".join([*lines, lines[5]]))  # a second `saved` line for one answer is out of place
    assert read(tmp_path / "sound")[0] == "damaged"
    # A log from before `saved` lines says nothing of them on its opening line, and its answers count as before.
    legacy = opened.replace(b',"saves":true', b"")
    assert legacy != opened and b"saves" not in legacy
    path.write_bytes(legacy + b"".join(line for line in lines if b'"event":"saved"' not in line))
    assert read(tmp_path / "sound") == ("incomplete", [("confirmed", "answered")] * 2)
    recorder.close()


def test_a_bridge_sends_nothing_into_a_log_whose_opening_line_does_not_hold_saves(tmp_path):
    def read(record) -> tuple:
        [seat] = receipts.inspect(record)["seats"]
        return seat["send_log"], [(send["status"], send["stage"]) for send in seat["sends"]]

    # An older launcher opened the log, with one settled send in it, before this bridge started. Or the opening
    # line holds something other than the JSON value true, which no launcher writes.
    openings = {
        "no saves": b"",
        "saves false": b',"saves":false',
        "saves 1": b',"saves":1',
        "saves in words": b',"saves":"true"',
        "saves null": b',"saves":null',
    }
    for name, mark in openings.items():
        record = tmp_path / name.replace(" ", "-")
        recorder, first = swarm.started_run(record, seats=1)
        assert not swarm.bridge_send(swarm.RecordedHost(swarm.stored), first).is_error
        first.close()
        path = record / "sends-1.jsonl"
        opened, *lines = path.read_bytes().splitlines(keepends=True)
        assert b',"saves":true' in opened
        older = opened.replace(b',"saves":true', mark) + b"".join(lines[:2])  # the intent and its result, as before
        path.write_bytes(older)
        before = read(record)
        # Nothing reaches the host, the model is told so, and no line is added to the log.
        host = swarm.RecordedHost(swarm.stored)
        told = swarm.bridge_send(host, receipts.SendLog(recorder.seat_file(1, "synthetic-alias-id")["record"]))
        assert told.is_error and "no send occurred" in told.content[0].text and not host.calls, name
        assert WARNING not in told.content[0].text and path.read_bytes() == older, name
        # The record is still read as what it is. Only the older format's own line counts its result as settled.
        sound = ("failed", [("confirmed", "answered")]) if not mark else ("damaged", [])
        assert read(record) == sound and (before[1] == sound[1]), name
        recorder.close()


def test_only_a_whole_reply_settles_a_send_and_any_other_tells_the_guest_to_stop(tmp_path):
    record = tmp_path / "run"
    recorder, log = swarm.started_run(record, seats=1)
    refusal = {"error": "forbidden", "detail": "free words"}
    limited = {"error": "limit_exceeded", "limit": "posts_per_alias"}
    link = {"kind": "review", "message_id": swarm.SEEN}
    words = types.TextContent(type="text", text="Error executing tool send_message: private words")

    def stored(sent: dict, **changes) -> dict:
        return swarm.stored(sent) | changes

    def twice(sent: dict) -> types.TextContent:
        """A stored post's answer whose text gives `message_id` twice. The stock parser would keep the last."""
        spelled = '{"message_id":"' + swarm.ASKED + '",' + json.dumps(stored(sent))[1:]
        return types.TextContent(type="text", text=spelled)

    # Each shape a host answers in is read as before, and the model is given the host's own result.
    settled = {
        "text and the same object beside it": (lambda sent: replied(stored(sent)), "confirmed"),
        "text alone": (lambda sent: replied(stored(sent), structured_content=None), "confirmed"),
        "an object alone": (lambda sent: replied(stored(sent), content=[]), "confirmed"),
        "a wrapped object alone": (lambda sent: replied({"result": stored(sent)}, content=[]), "confirmed"),
        "a replay": (lambda sent: replied(stored(sent, created=False)), "replayed"),
        "a refusal as a tool error": (lambda sent: replied(refusal, structured_content=None, is_error=True), "refused"),
        "a refusal as an answer": (lambda sent: replied(refusal), "refused"),
        # The host's whole receipt, an old one with the four keys alone, and its refusals with every field they hold.
        "a receipt with mailbox seqs": (lambda sent: replied(stored(sent, seqs={"worker": 3})), "confirmed"),
        "a receipt that reached no mailbox": (lambda sent: replied(stored(sent, seqs={})), "confirmed"),
        "a refusal with no detail": (lambda sent: replied({"error": "forbidden"}, is_error=True), "refused"),
        "a post limit": (lambda sent: replied(refusal | limited, structured_content=None, is_error=True), "refused"),
    }
    for name, (make, _) in settled.items():
        host = Replies(make)
        passed = swarm.bridge_send(host, log)
        assert passed == make(host.calls[0]) and WARNING not in passed.model_dump_json(), name
        assert anyio.run(bridge.relay, Replies(make), "send_message", KEYED, SECRETS) == make(KEYED), name

    # A reply whose parts disagree, or that is no one answer, settles nothing. No part of it is read alone.
    unproven = {
        "text beside another post": lambda sent: replied(
            stored(sent), structured_content=stored(sent, message_id=swarm.ASKED)
        ),
        "a refusal in text beside a stored post": lambda sent: replied(refusal, structured_content=stored(sent)),
        "a stored post in text beside a refusal": lambda sent: replied(stored(sent), structured_content=refusal),
        "an error's refusal beside a stored post": lambda sent: replied(
            refusal, structured_content=stored(sent), is_error=True
        ),
        "a true beside a 1": lambda sent: replied(stored(sent), structured_content=stored(sent, created=1)),
        "a key given twice": lambda sent: replied(None, content=[twice(sent)], structured_content=None),
        "a second block": lambda sent: replied(stored(sent), content=[*replied(stored(sent)).content, words]),
        "a refusal and a post in one answer": lambda sent: replied(stored(sent) | refusal),
        "an error in words": lambda sent: replied(None, content=[words], structured_content=None, is_error=True),
        "an unfamiliar error": lambda sent: replied(
            {"error": "storage_timeout", "detail": "private words"}, is_error=True
        ),
        "nothing": lambda sent: replied(None, content=[], structured_content=None),
        # An object that holds `result` beside anything else is no envelope. It could be read either way.
        "a stored post wrapped beside a refusal": lambda sent: replied({"result": stored(sent)} | refusal, content=[]),
        "a refusal wrapped beside a stored post": lambda sent: replied(stored(sent, result=refusal), content=[]),
        "a wrapped post beside another answer and its text": lambda sent: replied(
            stored(sent), structured_content=stored(sent, created=False, result=stored(sent))
        ),
        "a wrapped post beside a refusal and its text": lambda sent: replied(
            stored(sent), structured_content={"result": stored(sent)} | refusal
        ),
        "text that holds a result of its own": lambda sent: replied(stored(sent, result=refusal)),
        # One whole answer that is neither the host's refusal nor its receipt for this send.
        "a refusal whose detail is a receipt": lambda sent: replied({"error": "forbidden", "detail": stored(sent)}),
        "an error's refusal whose detail is a receipt": lambda sent: replied(
            {"error": "forbidden", "detail": stored(sent)}, structured_content=None, is_error=True
        ),
        "a refusal whose detail is a list": lambda sent: replied({"error": "forbidden", "detail": ["free words"]}),
        "a refusal that names a limit it has not": lambda sent: replied(refusal | limited | {"error": "forbidden"}),
        "a receipt that says it was refused": lambda sent: replied(stored(sent, status="refused")),
        "a receipt with a detail": lambda sent: replied(stored(sent, detail="free words")),
        "references nobody sent": lambda sent: replied(stored(sent, references=[link])),
        "a resolution nobody sent": lambda sent: replied(stored(sent, resolution={"action": "open", **link})),
        "seqs that are no seqs": lambda sent: replied(stored(sent, seqs=True)),
        "a seq that is no whole number": lambda sent: replied(stored(sent, seqs={"worker": True})),
        "a created that is no truth value": lambda sent: replied(stored(sent, created="true")),
    }
    for name, make in unproven.items():
        host = Replies(make)
        warned = swarm.bridge_send(host, log)
        assert warned.is_error and warned.content[0].text == bridge.UNPROVEN and len(host.calls) == 1, name
        # With no record to cover the send, the same reply gets the same fixed words.
        assert anyio.run(bridge.relay, Replies(make), "send_message", KEYED, SECRETS) == warned, name
    for private in ("private words", "the-binding", "storage_timeout", "free words", swarm.ASKED, swarm.NEW):
        assert private not in bridge.UNPROVEN + bridge.LOST + bridge.UNSAVED
    assert WARNING in bridge.UNPROVEN and "Stop" in bridge.UNPROVEN

    # A lost reply and an answer that cannot be saved may both be posts. A send that was never made is neither.
    lost = swarm.RecordedHost()
    assert WARNING in swarm.bridge_send(lost, log).content[0].text and len(lost.calls) == 1
    closing = swarm.RecordedHost(swarm.stored, first=log.close)
    unsaved = swarm.bridge_send(closing, log).content[0].text
    assert "could not be saved" in unsaved and WARNING in unsaved
    unsent = swarm.bridge_send(closing, log).content[0].text
    assert "no send occurred" in unsent and WARNING not in unsent and len(closing.calls) == 1

    [seat] = receipts.inspect(record)["seats"]
    assert [(send["status"], send["stage"]) for send in seat["sends"]] == [
        *[(status, "answered") for _, status in settled.values()],
        *[("unknown", "unusable_reply")] * len(unproven),
        ("unknown", "no_reply"),
        ("unknown", "result_unsaved"),
    ]
    assert seat["send_log"] == "failed" and len({send["send"] for send in seat["sends"]}) == len(seat["sends"])
    recorder.close()

    # A record from before stages reads as it did: an unknown answer with no stage, and a send with no answer.
    recorder, old = swarm.started_run(tmp_path / "old", seats=1)
    first, second = old.intent(swarm.POST)[1], old.intent(swarm.POST)[1]
    assert old._save("result", {"seat": 1, "send": first, "status": "unknown"}, old._open)
    [seat] = receipts.inspect(tmp_path / "old")["seats"]
    assert [(send["status"], send["stage"]) for send in seat["sends"]] == [("unknown", "unestablished")] * 2
    assert (seat["send_log"], receipts.summary(tmp_path / "old")["seats"][0]["sends"]["unknown"]) == ("incomplete", 2)
    # A stage beside a settled status is a line no bridge writes, and it is not saved.
    settled_with_stage = {"seat": 1, "send": second, "status": "refused", "refusal": "forbidden", "stage": "no_reply"}
    assert not old._save("result", settled_with_stage, old._open)
    recorder.close()


def test_an_unrecorded_send_with_no_reply_is_told_the_same_and_any_other_call_fails_as_before():
    def relayed(host, arguments: dict = swarm.POST, name: str = "send_message") -> types.CallToolResult:
        return anyio.run(bridge.relay, host, name, arguments, SECRETS)

    lost = relayed(swarm.RecordedHost())
    assert lost.is_error and lost.content[0].text == bridge.LOST and WARNING in bridge.LOST and "Stop" in bridge.LOST
    read = relayed(swarm.RecordedHost(), {"conversation_id": "conv_1"}, "read_history")
    assert read.is_error and read.content[0].text == "the host call failed (ConnectionError)"
    # A refusal that arrives is the host's own, with any echo of a credential blanked.
    echo = Replies(lambda sent: replied({"error": "forbidden", "detail": "no access for the-binding"}, is_error=True))
    assert receipts.answer_of(relayed(echo)) == {"error": "forbidden", "detail": "no access for [redacted]"}
    # The model left the request ID to the host. The host's answer names one, and is passed on as it came.
    made = swarm.stored(KEYED)
    keyless = Replies(lambda sent: replied(made))
    assert relayed(keyless) == replied(made) and keyless.calls == [swarm.POST]
    unkeyed = {name: value for name, value in made.items() if name != "request_id"}
    assert relayed(Replies(lambda sent: replied(unkeyed))).content[0].text == bridge.UNPROVEN
    # A key that is not in the format the host makes is not the host's own, so it proves nothing.
    for key in ("", "free words", 7, "20261220T000000Z-chosen-by-a-model"):
        odd_key = Replies(lambda sent, key=key: replied(made | {"request_id": key}))
        assert relayed(odd_key).content[0].text == bridge.UNPROVEN, key
    # Either spelling of the references goes on as the model sent it, and is confirmed by the list in the answer.
    links = [{"kind": "review", "message_id": swarm.SEEN}]
    for given in (links, json.dumps(links)):
        cited = Replies(lambda sent: replied(made | {"references": links}))
        assert not relayed(cited, swarm.POST | {"references": given}).is_error
        assert cited.calls[0]["references"] == given
        assert relayed(Replies(lambda sent: replied(made)), swarm.POST | {"references": given}).is_error
    # A reply to another tool is not judged. It is passed on whatever its shape.
    odd = replied({"result": made, "error": "forbidden"}, content=[])
    assert relayed(Replies(lambda sent: odd), {"conversation_id": "conv_1"}, "read_history") == odd


def test_references_that_give_a_key_twice_are_never_sent(tmp_path):
    record = tmp_path / "run"
    recorder, log = swarm.started_run(record, seats=1)
    before = swarm.saved_bytes(record)
    # The stock parser would keep the last of the two targets and send a list the model never plainly named.
    twice = '[{"kind":"review","message_id":"' + swarm.ASKED + '","message_id":"' + swarm.SEEN + '"}]'
    for given in (twice, '{"kind":"review","kind":"correction"}'):
        host = swarm.RecordedHost(swarm.stored)
        unsent = swarm.bridge_send(host, log, swarm.POST | {"references": given})
        assert unsent.is_error and unsent.content[0].text == bridge.UNREADABLE and not host.calls, given
        assert anyio.run(bridge.relay, host, "send_message", swarm.POST | {"references": given}, SECRETS) == unsent
        assert not host.calls and swarm.saved_bytes(record) == before, given
    assert "no send occurred" in bridge.UNREADABLE and WARNING not in bridge.UNREADABLE
    # The log is still good, and a list with one reading is sent and saved as before.
    once = json.dumps([{"kind": "review", "message_id": swarm.SEEN}])
    assert not swarm.bridge_send(swarm.RecordedHost(swarm.echoed), log, swarm.POST | {"references": once}).is_error
    recorder.close()


def test_only_a_whole_receipt_for_the_open_question_is_an_inspection_and_the_close_counts_every_note(tmp_path):
    record = tmp_path / "run"
    recorder, log = swarm.started_run(record, seats=1)
    asked = {"message_id": swarm.ASKED, "resolution_seen": swarm.SEEN, "conversation_id": "conv_1"}
    step = {"state": "open", "by": {"message_id": swarm.SEEN, "seq": 6}}
    post = {"message_id": swarm.ASKED, "conversation_id": "conv_1", "seq": 4, "text": "private words"}
    post |= {"resolution": step}
    whole = {"observation_id": "obs_" + "0a" * 16, **asked, "post": post}
    del whole["conversation_id"]

    def inspected(answer: dict) -> types.CallToolResult:
        return anyio.run(bridge.inspect, Replies(lambda sent: replied(answer)), log, asked, SECRETS)

    # A reply that is not the question itself, as it stands open at the opening asked for, is no inspection.
    malformed = {
        "another post": post | {"message_id": swarm.NEW},
        "another conversation": post | {"conversation_id": "conv_2"},
        "no conversation": post | {"conversation_id": None},
        "no text": {name: value for name, value in post.items() if name != "text"},
        "no place on the board": post | {"seq": True},
        "no state": {name: value for name, value in post.items() if name != "resolution"},
        "a resolved post": post | {"resolution": step | {"state": "resolved"}},
        "another round": post | {"resolution": step | {"by": {"message_id": swarm.NEW}}},
        "the first round": post | {"resolution": {"state": "open"}},
        "a step that names no post": post | {"resolution": step | {"by": None}},
    }
    answers = {name: whole | {"post": shown} for name, shown in malformed.items()}
    answers |= {"another opening": whole | {"resolution_seen": swarm.NEW}, "one more key": whole | {"status": "ok"}}
    before = swarm.saved_bytes(record)
    for name, answer in answers.items():
        told = inspected(answer)
        assert told.is_error and told.content[0].text == bridge.NOT_RECORDED, name
    assert swarm.saved_bytes(record) == before and "private words" not in bridge.NOT_RECORDED

    # The whole receipt is passed on as the host gave it. A retry is saved again and is still one inspection.
    assert inspected(whole) == replied(whole) and not inspected(whole).is_error
    # A send refused here for its references is saved as a refused write only for a seat that may inspect.
    unreadable = swarm.POST | {"references": TWICE}
    host = swarm.RecordedHost(swarm.stored)
    noted = swarm.saved_bytes(record)
    assert swarm.bridge_send(host, log, unreadable).content[0].text == bridge.UNREADABLE
    assert swarm.saved_bytes(record) == noted
    told = anyio.run(bridge.recorded_send, host, log, unreadable, SECRETS, None, log)
    assert told.content[0].text == bridge.UNREADABLE and not host.calls

    # A seat with a result form has one result turned away and posts another. A third is refused as settled.
    # That refusal is saved as a refused write only for a seat that may inspect.
    limits = policy.Policy("r1", tools={"read_history"}, conversation="conv_1")
    work = {"assignment_id": "a-1", "assignment_version": 1, "targets": [swarm.ASKED]}
    form = results.bind(results.ResultForm("review", 1, {"sound": {"type": "boolean"}}), limits, "north", work)
    sender = types.Tool(name="send_message", input_schema={"type": "object", "properties": {}})
    none = {"result": json.dumps({"version": 1, "kind": "none", "reason": "synthetic reason"})}

    def submitted(given: dict, noting=None, to: receipts.SendLog = log) -> str:
        told = anyio.run(bridge.submit, host, to, form, given, sender, "the-binding", SECRETS, noting)
        return told.content[0].text if told.is_error else ""

    assert "result_rejected" in submitted({"result": "{"}) and not submitted(none) and len(host.calls) == 1
    noted = swarm.saved_bytes(record)
    assert submitted(none) == bridge.SETTLED and swarm.saved_bytes(record) == noted
    assert submitted(none, log) == bridge.SETTLED and len(host.calls) == 1
    log.close()
    recorder.settle(1, False)
    assert recorder.outcome(1, {"outcome": "completed"})
    recorder.close()

    [seat] = receipts.inspect(record)["seats"]
    kept_as = {"observation": whole["observation_id"], "message_id": swarm.ASKED, "opening": swarm.SEEN}
    kept_as["inspector"] = receipts.inspector_digest("synthetic-alias-id")
    assert (seat["send_log"], seat["inspections"], seat["blocked_writes"]) == ("complete", [kept_as], 2)
    files = swarm.saved_bytes(record)
    assert not any(private in files for private in (b"private words", b"synthetic-alias-id", b"conv_1"))
    # The closing line counts every note, rejections too. A log that lost one, or gained one after the close,
    # is not whole. Neither is one whose opening line is an older launcher's, which never held an inspection.
    path = record / "sends-1.jsonl"
    lines = path.read_bytes().splitlines(keepends=True)
    events = ["opened", "inspected", "inspected", "blocked", "rejected", "intent", "result", "saved", "blocked"]
    assert [json.loads(line)["event"] for line in lines] == [*events, "closed"]
    assert json.loads(lines[-1])["notes"] == 5
    changed = {
        "a lost refused write": lines[:3] + lines[4:],
        "a lost receipt": lines[:1] + lines[2:],
        "a lost rejection": lines[:4] + lines[5:],
        "a receipt after the close": [*lines, lines[1]],
        "a torn closing line": [*lines[:-1], lines[-1][:-9]],
        "an older opening line": [lines[0].replace(b',"saves":true', b""), *lines[1:]],
    }
    for name, kept_lines in changed.items():
        path.write_bytes(b"".join(kept_lines))
        assert receipts.inspect(record)["seats"][0]["send_log"] == "damaged", name

    # A seat with no corrections left is refused too, and that is saved the same way. A log with rejections
    # and nothing else closes with no count, as it did before inspections.
    for name, noting, counted in (("spent", True, {"notes": 2}), ("older", False, {})):
        recorder, spent = swarm.started_run(tmp_path / name, seats=1)
        strict = results.bind(results.ResultForm("review", 1, form.form.fields, 0), limits, "north", work)
        told = [
            anyio.run(bridge.submit, host, spent, strict, {"result": "{"}, sender, "the-binding", SECRETS, noted)
            for noted in (None, spent if noting else None)
        ]
        assert "result_rejected" in told[0].content[0].text and told[1].content[0].text == bridge.SPENT
        spent.close()
        recorder.settle(1, False)
        closing = json.loads((tmp_path / name / "sends-1.jsonl").read_bytes().splitlines()[-1])
        assert {key: value for key, value in closing.items() if key == "notes"} == counted, name
        assert recorder.saved and len(host.calls) == 1
        recorder.close()


def test_a_quiet_turn_needs_whole_evidence_of_the_seats_own_alias_and_a_cursor_is_taken_only_as_given(
    workspace, tmp_path
):
    north = workspace("north")
    thread = thread_on(north, "Questions")
    opened = {"conversation_id": thread, "resolution": "open"}
    first, second = (
        swarm.as_role(north, "planner", "send_message", text=f"synthetic question {number}", **opened)["message_id"]
        for number in (1, 2)
    )
    bound = swarm.as_role(north, "guest", "claim_alias", name="swarm-0a1b2c3d-1", passphrase="synthetic words")
    host = Through(north, bound["binding_token"])
    asked = {"message_id": first, "resolution_seen": first}

    def judged(*names: str) -> dict:
        """The first question's one round, from the board and the records of those names. Only a read."""
        records = [str(tmp_path / name) for name in names]
        with connection(north.config.db_path) as db:
            report = attention.report(db, north.config, thread, message_id=first, records=records)
        [row] = report["rounds"]
        assert row["inspectors"] == 1  # one alias, however many seats, records and retries claim its inspection
        return row

    def unknown(*names: str) -> tuple:
        row = judged(*names)
        assert (row["completed_without_follow_up"]["total"], row["possible_passes"]) == (0, 0), names
        return row["other_or_unknown"]["reasons"], row["run_coverage"]["verified"], sorted(row["by_model"])

    def inspects_twice(log: receipts.SendLog) -> None:
        for _ in range(2):
            assert not anyio.run(bridge.inspect, host, log, asked, (host.binding,)).is_error

    # The seat inspected through its own bridge, twice, and completed. One receipt ties it to the host's row.
    completed(tmp_path / "silent", bound, inspects_twice)
    receipt = receipts.inspection(receipts.answer_of(host.results[0]), False, asked)
    assert receipt is not None and receipts.answer_of(host.results[1])["observation_id"] == receipt["observation"]
    row = judged("silent")
    assert row["completed_without_follow_up"] == {"total": 1, "silent": 1, "abstained": 0, "contested": 0}
    assert (sorted(row["by_model"]), row["model_unverified"]["inspectors"]) == (["m"], 0)

    def then(act):
        return lambda log: (log.inspected(receipt), act(log))

    def writes(to, name: str):
        return then(lambda log: anyio.run(bridge.unrecorded_write, to, log, name, {"title": "synthetic"}, SECRETS))

    elsewhere = dict(receipt, opening=second)
    denied = Replies(lambda sent: replied({"error": "forbidden"}, is_error=True))
    made = Replies(lambda sent: replied({"conversation_id": "conv_1", "created": True}))
    unreadable = swarm.POST | {"references": TWICE}
    turns = {
        # The same run, seat, alias name and code, whose bridge was bound to some other alias.
        "another-alias": (lambda log: log.inspected(receipt), "another-alias-id"),
        # One observation with two readings, in either order.
        "contradicted": (then(lambda log: log.inspected(elsewhere)), None),
        "contradicted-first": (lambda log: (log.inspected(elsewhere), log.inspected(receipt)), None),
        # A write that came to nothing: refused here, refused by the host, or with no answer.
        "unreadable-send": (
            then(lambda log: anyio.run(bridge.recorded_send, denied, log, unreadable, SECRETS, None, log)),
            None,
        ),
        "denied-thread": (writes(denied, "create_conversation"), None),
        "lost-edit": (writes(swarm.RecordedHost(), "edit_wiki"), None),
        "made-thread": (writes(made, "create_conversation"), None),
    }
    for name, (acts, alias_id) in turns.items():
        completed(tmp_path / name, bound, acts, alias_id)
    for name in ("another-alias", "contradicted", "contradicted-first"):
        assert unknown(name) == ({"conflicting_record": 1}, 0, []), name  # and no model is credited from it
        assert judged(name)["model_unverified"]["inspectors"] == 1, name
    for name in ("unreadable-send", "denied-thread", "lost-edit"):
        assert unknown(name) == ({"write_refused": 1}, 1, ["m"]), name
    assert judged("made-thread")["completed_without_follow_up"]["silent"] == 1
    assert len(denied.calls) == 1  # the unreadable send never reached a host
    # A second record of the same run that names some other observation. Neither is the launcher's one record.
    completed(tmp_path / "copy", bound, lambda log: log.inspected(dict(receipt, observation="obs_" + "0c" * 16)))
    assert unknown("made-thread", "copy") == ({"duplicate_run": 1}, 0, [])
    assert judged("made-thread", "no-such-record")["completed_without_follow_up"]["silent"] == 1

    # A checked `none` is an abstention only as the one post the seat's bridge formed, about its one question.
    work = {"assignment_id": "a-1", "assignment_version": 1, "targets": [first], "policy_revision": "r1"}
    work |= {"result_type": "review", "result_version": 1, "selection": "choice"}
    about = {name: work[name] for name in ("assignment_id", "assignment_version", "result_type", "result_version")}
    also = dict(receipt, observation="obs_" + "0b" * 16, message_id=second, opening=second)

    def submits(number: int, digest=receipts.prompt_digest, more=lambda log: None):
        text = json.dumps({"baton_result": 1, **about, "kind": "none", "reason": f"synthetic reason {number}"})
        post = {"conversation_id": thread, "text": text}

        def send(log: receipts.SendLog) -> None:
            more(log)
            assert not anyio.run(bridge.recorded_send, host, log, post, (host.binding,), digest(text)).is_error

        return then(send)

    completed(tmp_path / "abstained", bound, submits(1), work=work)
    completed(tmp_path / "other-text", bound, submits(2, lambda text: receipts.prompt_digest("other")), work=work)
    completed(tmp_path / "two-questions", bound, submits(3, more=lambda log: log.inspected(also)), work=work)
    completed(tmp_path / "two-targets", bound, submits(4), work=work | {"targets": [first, second]})
    completed(tmp_path / "corrected", bound, submits(5, more=lambda log: log.rejected("missing")), work=work)
    assert unknown("two-targets")[0] == {"result_ambiguous": 1}
    # A result that was turned away counts against silence even when a corrected one was then posted.
    assert unknown("corrected")[0] == {"result_rejected": 1}
    row = judged("abstained")
    assert (row["completed_without_follow_up"]["abstained"], row["possible_passes"]) == (1, 0)
    assert row["by_selection"]["choice"]["completed_without_follow_up"] == 1
    assert unknown("other-text")[0] == {"result_unproven": 1}  # a proof that fails is never read as silence
    assert unknown("two-questions")[0] == {"result_ambiguous": 1}

    # A later page is the same snapshot from the place the first ended. Any other cursor starts again.
    def page(cursor=None) -> dict:
        records = [str(tmp_path / "silent")]
        with connection(north.config.db_path) as db:
            return attention.report(db, north.config, thread, limit=1, records=records, cursor=cursor)

    start = page()
    cursor = start["page"]["next_cursor"]
    rest = page(cursor)
    assert {start["rounds"][0]["message_id"], rest["rounds"][0]["message_id"]} == {first, second}
    assert (rest["snapshot"], rest["page"]["next_cursor"]) == (start["snapshot"], None)
    head, last, place, seal = cursor.split(".")
    refused = {
        "another place": f"{head}.{last}.{rest['rounds'][0]['message_id']}.{seal}",
        "a step where a post belongs": f"{head}.{last}.1.{seal}",
        "an earlier head": f"{int(head) - 1}.{last}.{place}.{seal}",
        "an earlier last inspection": f"{head}.{int(last) - 1}.{place}.{seal}",
        "a head no database holds": f"{'9' * 19}.{last}.{place}.{seal}",
        "a head too long to read": f"{'9' * 5000}.{last}.{place}.{seal}",
        "a leading zero": f"0{cursor}",
        "digits of another script": "".join(chr(0x660 + int(digit)) for digit in head) + cursor[len(head) :],
        "another seal": cursor[:-1] + ("0" if cursor[-1] != "0" else "1"),
        "a line after it": cursor + "\n",
        "the old shape": f"{head}.{last}.{seal}.{place}",
        "nothing": "",
        "a number": 7,
    }
    for name, given in refused.items():
        with pytest.raises(InvalidRequest, match="Start again without --cursor"):
            page(given)
        assert page(cursor) == rest, name

    # A lost note, a torn close and another reading added after the close each leave a log that ties nothing
    # to anyone, and no model is credited from it.
    path = tmp_path / "silent" / "sends-1.jsonl"
    sound = path.read_bytes()
    lines = sound.splitlines(keepends=True)
    late = json.dumps(json.loads(lines[1]) | {"opening": second}, separators=(",", ":")).encode() + b"\n"
    damage = {
        "a lost receipt": (lines[0] + b"".join(lines[2:]), "damaged_record"),
        "a torn closing line": (sound[:-9], "damaged_record"),
        "another reading after the close": (sound + late, "conflicting_record"),
    }
    for name, (changed, reason) in damage.items():
        path.write_bytes(changed)
        assert unknown("silent") == ({reason: 1}, 0, []), name
    # A linked reply by the same alias still wins, whatever any record says.
    reply = {"conversation_id": thread, "text": "synthetic answer", "reply_to": first}
    assert swarm.as_role(north, "guest", "send_message", **reply, token=bound["binding_token"])["created"]
    for name in ("silent", "another-alias", "abstained"):
        row = judged(name)
        assert (row["linked_responders"], row["other_or_unknown"]["total"]) == (1, 0), name
        assert row["completed_without_follow_up"]["total"] == 0, name


def test_an_inspection_saves_whether_the_seat_had_a_linked_answer_only_from_what_its_bridge_holds(tmp_path):
    question, other = swarm.ASKED, swarm.SEEN
    names = ("conversation_id", "text", "reply_to", "references", "to", "token")
    schema = {"type": "object", "properties": {name: {} for name in names}, "required": ["text"]}
    sender = types.Tool(name="send_message", input_schema=schema)

    def without(*left_out: str) -> types.Tool:
        """The host's `send_message` from a host that does not take those arguments."""
        kept = {name: {} for name in names if name not in left_out}
        return types.Tool(name="send_message", input_schema=schema | {"properties": kept})

    def path(limits=None, form=None, log=None, conversation="conv_1", hosted=(sender,), busy=False) -> str | None:
        tools = {tool.name: tool for tool in hosted}
        shown = bridge.restricted(tools, limits)
        host_send = tools.get("send_message")
        return bridge.reply_path(shown, limits, form, log, question, conversation, host_send, busy)

    def limited(**limits) -> policy.Policy:
        return policy.Policy("r1", **limits)

    # A seat without a form answers by a reply to the question or a review of it, as its policy and tools let it.
    held = {
        "no policy": (None, "allowed"),
        "every send": (limited(tools={"send_message", "inspect_open_post"}), "allowed"),
        "no send_message": (limited(tools={"list_open_posts", "inspect_open_post"}), "unavailable"),
        "this parent": (limited(parents=[question]), "allowed"),
        "this parent among others": (limited(parents=[other, question], reviews=[other]), "allowed"),
        "another parent and no references": (limited(parents=[other], send_fields={"reply_to"}), "unavailable"),
        # A review of the question that must also reply to some other post. Only the host knows if it may.
        "another parent and any references": (limited(parents=[other]), None),
        "another parent and a review of it": (limited(parents=[other], reviews=[question]), None),
        "another parent and another review": (limited(parents=[other], reviews=[other]), "unavailable"),
        "any parent and a review of it": (
            limited(send_fields={"reply_to", "references"}, reviews=[question]),
            "allowed",
        ),
        "no reply and no references": (limited(send_fields=set()), "unavailable"),
        "a review of it and no reply": (limited(send_fields={"references"}, reviews=[question]), "allowed"),
        "a review of another and no reply": (limited(send_fields={"references"}, reviews=[other]), "unavailable"),
        "another conversation": (limited(conversation="conv_2"), "unavailable"),
        "its conversation": (limited(conversation="conv_1"), "allowed"),
    }
    for name, (limits, expected) in held.items():
        assert path(limits) == expected, name
    # The host's own tool is held to as well. One that takes no binding or no text proves no path either way.
    assert path(hosted=()) == "unavailable"
    assert path(hosted=(without("token"),)) is None and path(hosted=(without("text", "reply_to"),)) is None
    assert path(hosted=(without("reply_to"),)) == "allowed"  # by a review
    assert path(hosted=(without("reply_to", "references"),)) == "unavailable"

    # A seat with a form answers only through it: this target, this conversation and a submission still left.
    recorder, log = swarm.started_run(tmp_path / "formed", seats=1)
    pinned = limited(tools={"inspect_open_post"}, conversation="conv_1")
    work = {"assignment_id": "a-1", "assignment_version": 1, "targets": [question]}
    kind = results.ResultForm("review", 1, {"sound": {"type": "boolean"}}, 0)
    form = results.bind(kind, pinned, "north", work)
    elsewhere = results.bind(kind, pinned, "north", work | {"targets": [other]})
    assert (path(pinned, form, log), path(pinned, form, log, "conv_2")) == ("allowed", "unavailable")
    assert (path(pinned, elsewhere, log), path(pinned, form)) == ("unavailable", None)
    # A form that takes only the kinds which name no subject leaves no linked answer, whatever else is left.
    apart = results.ResultForm("review", 1, {"sound": {"type": "boolean"}}, 0, kinds=["none", "contested"])
    assert path(pinned, results.bind(apart, pinned, "north", work), log) == "unavailable"
    # A result being submitted has not reached the log yet, and an older host takes no reply or no binding.
    assert path(pinned, form, log, busy=True) is None
    for name in ("reply_to", "token"):
        assert path(pinned, form, log, hosted=(without(name),)) is None, name
        assert path(pinned, elsewhere, log, hosted=(without(name),)) == "unavailable", name
    host = swarm.RecordedHost(swarm.stored)
    none = {"result": json.dumps({"version": 1, "kind": "none", "reason": "synthetic reason"})}
    assert not anyio.run(bridge.submit, host, log, form, none, sender, "the-binding", SECRETS).is_error
    assert path(pinned, form, log) == "unavailable"  # its one result is posted
    log.close()
    recorder.settle(1, False)
    assert path(pinned, form, receipts.SendLog(recorder.seat_file(1, "synthetic-alias-id")["record"])) is None
    recorder.close()
    recorder, log = swarm.started_run(tmp_path / "spent", seats=1)
    assert anyio.run(bridge.submit, host, log, form, {"result": "{"}, sender, "the-binding", SECRETS).is_error
    assert path(pinned, form, log) == "unavailable" and len(host.calls) == 1  # no correction is left
    recorder.close()

    # The bridge's word goes into the receipt's own line, for the question and conversation the host answered with.
    recorder, log = swarm.started_run(tmp_path / "seat", seats=1)
    asked_about = []

    def inspected(message_id: str, replies=None) -> types.CallToolResult:
        post = {"message_id": message_id, "conversation_id": "conv_1", "seq": 4, "text": "private words"}
        asked = {"message_id": message_id, "resolution_seen": message_id}
        post |= {"resolution": {"state": "open"}}
        answer = {"observation_id": "obs_" + message_id[4:] * 2, **asked, "post": post}
        return anyio.run(bridge.inspect, Replies(lambda sent: replied(answer)), log, asked, SECRETS, replies)

    def says(word):
        return lambda *about: asked_about.append(about) or word

    for message_id, each in (
        (question, [says("allowed"), says("allowed")]),  # a retry that agrees is one receipt
        (other, [says("allowed"), says("unavailable")]),  # one that disagrees leaves the path unknown
        (swarm.NEW, [None, says("allowed")]),  # so does a line with no word, as a call or a log from before has
        ("msg_" + "12" * 8, [says("words of a model"), lambda *about: 1 / 0]),  # and any word but the two
    ):
        for replies in each:
            assert not inspected(message_id, replies).is_error
    [seat] = receipts.inspect(tmp_path / "seat")["seats"]
    kept_paths = {one["message_id"]: one.get("reply_path", "unknown") for one in seat["inspections"]}
    assert kept_paths == dict.fromkeys((other, swarm.NEW, "msg_" + "12" * 8), "unknown") | {question: "allowed"}
    assert set(asked_about) == {(one, "conv_1") for one in (question, other, swarm.NEW, "msg_" + "12" * 8)}
    assert b"words of a model" not in swarm.saved_bytes(tmp_path / "seat")
    recorder.close()


def test_a_reconcile_answer_in_an_equivocal_envelope_is_no_proof():
    asked = {"workspace": "north", "seat_alias": "swarm-0a1b2c3d-1", "seat_code": "a41c"}
    asked |= {"request_id": "20261220T000000Z-0123456789ab", "digest": "0" * 64}
    good = {"status": "committed", **asked, "message_id": swarm.NEW, "conversation_id": "conv_" + "12" * 8, "seq": 7}
    refusal = {"error": "forbidden", "detail": "free words"}
    committed = {name: good[name] for name in ("status", "message_id", "conversation_id", "seq")}
    assert recovery.proven(recovery.whole(replied(good)), asked) == committed
    equivocal = {
        "a wrapped answer beside a refusal": replied({"result": good} | refusal, content=[]),
        "a wrapped refusal beside an answer": replied(good | {"result": refusal}, content=[]),
        "a wrapped answer beside another and its text": replied(
            good, structured_content=good | {"seq": 8, "result": good}
        ),
        "a wrapped answer alone": replied({"result": good}, content=[]),
        "a wrapped answer beside its text": replied(good, structured_content={"result": good}),
        "text that holds a result of its own": replied(good | {"result": refusal}),
        "text that holds a refusal and a result": replied(refusal | {"result": good}),
    }
    for name, reply in equivocal.items():
        shown = recovery.proven(recovery.whole(reply), asked)
        assert shown == {"status": "unknown", "reason": "malformed_answer"}, name
