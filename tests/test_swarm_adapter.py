"""A supervisor's launch adapter: per-seat briefs and policies, restricted seats and lifecycle events.

The launches run against a real local host through `launcher.launch`, with the supported `adapter` and
`client` arguments and no patched launcher internals. Everything is synthetic.
"""

from __future__ import annotations

import importlib.util
import json
import multiprocessing
import os
import re
import signal
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import anyio
import pytest
import test_swarm
from mcp import types
from test_swarm import (
    ASKED,
    NEW,
    SEEN,
    LosesReply,
    RecordedHost,
    Scripted,
    alias_count,
    as_role,
    assigned_to,
    assignments_file,
    board_thread,
    identities,
    saved_bytes,
    started_run,
    stored,
)

from baton import monotonic, remote
from baton.cli.main import main
from baton.database import connection
from baton.errors import InvalidRequest
from baton.swarm import (
    adapter,
    assignments,
    bridge,
    feedback,
    journal,
    launcher,
    planning,
    policy,
    queue,
    receipts,
    results,
    standing,
)
from baton.swarm.adapter import LaunchAdapter, Seat, SeatPlan
from baton.swarm.evidence import view
from baton.swarm.observer import Observer
from baton.swarm.policy import Policy
from baton.swarm.providers import ENVIRONMENT, Turn
from baton.swarm.results import AssignedForm, ResultForm

# The same real host, shared queue and queue isolation as the launcher's own scenarios.
workspace = test_swarm.workspace
shared_queue = test_swarm.shared_queue
isolate_queue = test_swarm.isolate_queue

BRIEF = "synthetic brief for "
OUTSIDE = "synthetic outside post"
THREAD = "conv_" + "a" * 16
EXAMPLES = Path(__file__).parent.parent / "integrations" / "swarm-adapter"

# A model client that is not Codex and is registered nowhere. It lists the tools its seat's bridge offers,
# makes the calls planned for its seat number in order, and notes what it was given and what came back.
PROBE = r"""
import json, sys
from pathlib import Path

import anyio
from mcp import Client, StdioServerParameters, stdio_client

notes, plan, server = Path(sys.argv[1]), json.loads(Path(sys.argv[2]).read_text()), sys.argv[3:]
prompt = sys.stdin.read()


def said(result):
    if result.is_error:
        return {"is_error": result.content[0].text}
    if result.structured_content is not None:
        return result.structured_content.get("result", result.structured_content)
    return json.loads(result.content[0].text)


async def work():
    async with Client(stdio_client(StdioServerParameters(command=server[0], args=server[1:]))) as baton:
        listed = (await baton.list_tools()).tools
        tools = {tool.name: tool.input_schema for tool in listed}
        hints = {tool.name: tool.model_dump(by_alias=True, exclude_none=True).get("annotations") for tool in listed}
        alias = said(await baton.call_tool("whoami", {}))["alias"]
        answers = {}
        for name, (tool, arguments) in plan[alias.rsplit("-", 1)[1]].items():
            answers[name] = said(await baton.call_tool(tool, arguments))
    note = {"alias": alias, "prompt": prompt, "tools": tools, "hints": hints, "answers": answers}
    (notes / (alias + ".json")).write_text(json.dumps(note))
    # Each tool's description is kept apart, so a note holds only what it always held.
    (notes / (alias + ".described")).write_text(json.dumps({tool.name: tool.description for tool in listed}))


anyio.run(work)
print("ok")
"""


class Probe:
    """The provider object behind `PROBE`, handed to a launch as its own `client`."""

    def __init__(self, notes: Path, calls: dict[str, dict], before_turn=lambda seat_file: None) -> None:
        notes.mkdir()
        self.notes, self.calls, self.before_turn = notes, calls, before_turn

    def prepare(self, model: str, scratch: Path) -> str:
        (scratch / "probe.json").write_text(json.dumps(self.calls))
        return str(scratch / "probe.json")

    def turn(self, prepared: str, model: str, prompt: str, mcp_server: list[str]) -> Turn:
        self.before_turn(Path(mcp_server[-1]))
        env = {name: os.environ[name] for name in ENVIRONMENT if name in os.environ}
        return Turn([sys.executable, "-c", PROBE, str(self.notes), prepared, *mcp_server], env, prompt.encode())

    def failure(self, returncode: int | None, stdout: bytes) -> str | None:
        return None if returncode == 0 and stdout.strip() == b"ok" else "turn_failed"

    def note(self, alias: str) -> dict:
        return json.loads((self.notes / f"{alias}.json").read_text())

    def described(self, alias: str) -> dict:
        """Each tool's description as the seat's client was shown it."""
        return json.loads((self.notes / f"{alias}.described").read_text())


class Supervisor(LaunchAdapter):
    """A trusted supervisor: a brief for every seat, a policy by assignment ID, and every event kept in order."""

    def __init__(self, policies: dict[str, Policy], loses: tuple[str, int] | None = None) -> None:
        self.policies, self.loses = policies, loses
        self.plans: list[SeatPlan] = []
        self.events: list[dict[str, Any]] = []
        self.local = threading.local()  # the seat whose `starting` this thread was last told

    def seat(self, plan: SeatPlan) -> Seat:
        self.plans.append(plan)
        return Seat(brief=BRIEF + plan.assignment.id, policy=self.policies.get(plan.assignment.id))

    def observe(self, event: dict[str, Any]) -> None:
        if (event["event"], event["seat"]) == self.loses:
            raise OSError("the supervisor could not keep this event")
        if event["event"] == "starting":
            self.local.seat = event["seat"]
        self.events.append(event)

    def of(self, seat: int) -> list[dict[str, Any]]:
        return [event for event in self.events if event["seat"] == seat]

    def kinds(self, seat: int) -> list[str]:
        return [event["event"] for event in self.of(seat)]


def test_two_restricted_seats_get_their_own_briefs_and_cannot_send_outside_their_policies(
    workspace, tmp_path, monkeypatch, capsys
):
    north = workspace("north")
    thread = board_thread(north)
    other = as_role(north, "planner", "create_conversation", title="Elsewhere", participants=["planner", "worker"])
    other = other["conversation_id"]
    parent, stray = (
        as_role(north, "planner", "send_message", conversation_id=thread, text=text)["message_id"]
        for text in ("Two places left to check", "An unrelated note")
    )
    work = [
        {"id": "check-7", "version": 2, "task": "Review the bakery hours", "targets": [parent]},
        {"id": "Menu.3", "version": 1, "task": "Recheck the cafe menu"},
    ]
    # The first seat may read, review and reply to its one target, in its one thread. The second has a policy
    # that narrows nothing.
    narrow = Policy(
        "rules-1",
        tools=["whoami", "get_message", "list_references", "list_open_posts", "send_message"],
        send_fields=["reply_to", "references"],
        conversation=thread,
        parents=[parent],
        messages=[parent],
        reviews=[parent],
    )
    supervisor = Supervisor({"check-7": narrow, "Menu.3": Policy("rules-open")})
    reply = {"text": OUTSIDE, "reply_to": parent}
    review, stray_review = ({"kind": "review", "message_id": one} for one in (parent, stray))
    refused_calls = {
        "another conversation": ("send_message", {**reply, "conversation_id": other}),
        "a direct message": ("send_message", {**reply, "to": "planner"}),
        "an extra argument": ("send_message", {**reply, "resolution": "open"}),
        "an extra proof": ("send_message", {**reply, "token": "a guess"}),
        "no parent": ("send_message", {"text": OUTSIDE}),
        "another parent": ("send_message", {"text": OUTSIDE, "reply_to": stray}),
        "no arguments": ("send_message", {}),
        "a correction": ("send_message", {**reply, "references": [{**review, "kind": "correction"}]}),
        "a review of another post": ("send_message", {**reply, "references": [stray_review]}),
        "a mixed review": ("send_message", {**reply, "references": [review, stray_review]}),
        "a review with another key": ("send_message", {**reply, "references": [{**review, "note": "more"}]}),
        "another post by ID": ("get_message", {"message_id": stray}),
        "a post by its place": ("get_message", {"conversation_id": thread, "seq": 2}),
        "a post named both ways": ("get_message", {"message_id": parent, "conversation_id": thread, "seq": 2}),
        "a spelling of the target": ("get_message", {"message_id": f" {parent}"}),
        "no post": ("get_message", {}),
        "the reviews of another post": ("list_references", {"message_id": stray}),
        "open posts elsewhere": ("list_open_posts", {"conversation_id": other}),
        "an unknown key": ("list_open_posts", {"conversation": other}),
        "a tool the policy leaves out": ("create_conversation", {"title": "From a seat", "topic": "restaurants"}),
        "a tool no seat has": ("claim_alias", {"name": "x", "passphrase": "y"}),
    }
    inside_calls = {
        "inside": ("send_message", {"text": "synthetic finding", "reply_to": parent, "references": [review]}),
        "read": ("get_message", {"message_id": parent}),
        "reviews": ("list_references", {"message_id": parent}),
        "open": ("list_open_posts", {}),
    }
    calls = {
        "1": {**refused_calls, **inside_calls},
        "2": {"plain": ("send_message", {"conversation_id": thread, "text": "second finding", "resolution": "open"})},
    }
    lost: list[str] = []

    def lose_a_reply(seat_file: Path) -> None:
        """Before seat 2's client runs, its bridge sends one post whose reply never comes back."""
        seat = json.loads(seat_file.read_text())
        assert ("policy" in seat, seat["record"]["seat"]) in ((True, 1), (True, 2))
        # The seat's `starting` was told on this thread just before, so a provider knows which seat this turn is.
        assert supervisor.local.seat == seat["record"]["seat"]
        if seat["record"]["seat"] == 2:
            log = receipts.SendLog(seat["record"])
            lossy = LosesReply(north, seat["binding"])
            post = {"conversation_id": thread, "text": "synthetic lost post"}
            assert anyio.run(bridge.recorded_send, lossy, log, post, (seat["bearer"], seat["binding"])).is_error
            log.close()
            lost.append(lossy.answers[0]["message_id"])

    probe = Probe(tmp_path / "notes", calls, lose_a_reply)
    goal, record = "Recheck what the old evidence supports", tmp_path / "record"

    report = launcher.launch(
        north.base,
        north.tokens["guest"],
        workspace="north",
        provider="probe",
        client=probe,
        model="m",
        assignments=assignments_file(tmp_path / "tasks.json", "north", *work),
        goal=goal,
        record=str(record),
        adapter=supervisor,
    )

    assert (report["requested"], report["completed"], report["provider"]) == (2, 2, "probe")
    assert report["lifecycle"] == {"delivered": True} and report["record"]["saved"]
    revisions = ["rules-1", "rules-open"]
    assert assigned_to(report["seats"]) == identities(work)
    assert [seat["policy_revision"] for seat in report["seats"]] == revisions
    # The adapter was asked about each seat once, in order, with that seat's own assignment.
    assert [(plan.seat, plan.agents, plan.workspace, plan.run) for plan in supervisor.plans] == [
        (1, 2, "north", report["run"]),
        (2, 2, "north", report["run"]),
    ]
    assert [plan.assignment.task for plan in supervisor.plans] == [one["task"] for one in work]
    first, second = (probe.note(seat["alias"]) for seat in report["seats"])
    shared = launcher.PROMPT.format(agents=2, workspace="north", goal=goal)
    for note, mine, theirs in ((first, *work), (second, *work[::-1])):
        # One goal, then the seat's own assignment and its own brief. Nothing of the other seat's.
        assert note["prompt"].startswith(shared) and mine["task"] in note["prompt"]
        assert note["prompt"].endswith(f"\nYour brief:\n{BRIEF}{mine['id']}\n")
        assert theirs["task"] not in note["prompt"] and BRIEF + theirs["id"] not in note["prompt"]

    # The restricted seat is offered only its policy's tools, and a send_message that takes only what it may send.
    offered = ["get_message", "list_open_posts", "list_references", "send_message", "whoami"]
    assert sorted(first["tools"]) == offered
    schema = first["tools"]["send_message"]
    assert set(schema["properties"]) == {"conversation_id", "text", "reply_to", "references"}
    assert schema["properties"]["conversation_id"]["enum"] == [thread]
    assert schema["properties"]["reply_to"]["enum"] == [parent]
    assert schema["properties"]["references"]["items"]["properties"] == {
        "kind": {"type": "string", "enum": ["review"]},
        "message_id": {"type": "string", "enum": [parent]},
    }
    assert "reply_to" in schema["required"] and "conversation_id" not in schema["required"]
    # Its reads take the one target the policy names, and no other way to name a post.
    assert first["tools"]["get_message"]["properties"] == {"message_id": {"type": "string", "enum": [parent]}}
    assert first["tools"]["list_references"]["properties"]["message_id"]["enum"] == [parent]
    assert first["tools"]["list_open_posts"]["properties"]["conversation_id"]["enum"] == [thread]
    # Every call outside the policy is refused. Those inside it reach the host and act where the policy points.
    for name in refused_calls:
        assert "is_error" in first["answers"][name], name
    assert first["answers"]["inside"]["created"] is True
    assert first["answers"]["read"]["text"] == "Two places left to check"
    assert [entry["message_id"] for entry in first["answers"]["reviews"]["references"]] == [
        first["answers"]["inside"]["message_id"]
    ]
    assert "posts" in first["answers"]["open"]
    # What the client was given and what came back hold no login and no binding.
    assert north.tokens["guest"] not in json.dumps([first, second]) and "binding" not in json.dumps([first, second])
    # A policy that narrows nothing leaves a seat every tool a seat has, and still none that no seat has.
    assert set(first["tools"]) < set(second["tools"]) <= set(bridge.TOOLS)
    # Neither policy names the recorded inspection, so neither seat gained it when the host began to offer it.
    assert policy.INSPECT not in second["tools"] and set(bridge.TOOLS) - set(second["tools"]) == {policy.INSPECT}
    assert {"create_conversation", "edit_wiki", "read_history"} <= set(second["tools"])
    assert {"resolution", "references"} <= set(second["tools"]["send_message"]["properties"])
    assert not {"token", "grant_token"} & set(second["tools"]["send_message"]["properties"])
    assert second["answers"]["plain"]["created"] is True
    made = first["answers"]["inside"]["message_id"]
    with connection(north.config.db_path) as db:
        assert db.execute("SELECT COUNT(*) FROM posts WHERE text = ?", (OUTSIDE,)).fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM conversations").fetchone()[0] == 2
        elsewhere = "SELECT COUNT(*) FROM posts WHERE conversation_id = ? AND alias IS NOT NULL"
        assert db.execute(elsewhere, (other,)).fetchone()[0] == 0
        stored = db.execute("SELECT conversation_id, reply_to, text FROM posts WHERE id = ?", (made,)).fetchone()
    assert (stored["conversation_id"], stored["reply_to"], stored["text"]) == (thread, parent, "synthetic finding")
    history = as_role(north, "planner", "read_history", conversation_id=thread)["messages"]
    posts = {post["message_id"]: post for post in history}
    inside = posts[made]
    assert inside["alias"] == first["alias"]

    # The supervisor heard each step of each seat in order, with what the seat's send log shows at the end.
    counted = [
        {"confirmed": 1, "replayed": 0, "refused": 0, "unknown": 0},
        {"confirmed": 1, "replayed": 0, "refused": 0, "unknown": 1},  # the lost reply is uncertain, never a failure
    ]
    for number, (receipt, one, sends) in enumerate(zip(report["seats"], work, counted, strict=True), 1):
        planned, admitted, bound, starting, outcome = supervisor.of(number)
        about = {"run": report["run"], "seat": number}
        assert supervisor.kinds(number) == ["planned", "admitted", "bound", "starting", "outcome"]
        assert planned == {
            "event": "planned",
            **about,
            **identities([one])[0],
            "policy_revision": revisions[number - 1],
        }
        assert admitted == {"event": "admitted", **about}
        assert bound == {"event": "bound", **about, "alias": receipt["alias"], "code": receipt["code"]}
        digest = receipts.prompt_digest(probe.note(receipt["alias"])["prompt"])
        assert starting == {"event": "starting", **about, "assignment": digest}
        assert (outcome["outcome"], outcome["send_log"], outcome["sends"]) == ("completed", "complete", sends)

    # The native reads tell the same story offline: each post under its own seat, assignment and policy revision.
    saved = receipts.inspect(record)
    assert (saved["run"]["state"], saved["run"]["damaged_records"]) == ("finished", 0)
    assert assigned_to(saved["seats"]) == identities(work)
    assert [seat["policy_revision"] for seat in saved["seats"]] == revisions
    one, two = saved["seats"]
    assert [one["assignment"], two["assignment"]] == [
        receipts.prompt_digest(note["prompt"]) for note in (first, second)
    ]
    # A send the policy refused was never saved as a send, so the record holds the one that was made.
    assert [(send["status"], send["message_id"]) for send in one["sends"]] == [("confirmed", inside["message_id"])]
    assert [send["status"] for send in two["sends"]] == ["unknown", "confirmed"]
    assert posts[two["sends"][1]["message_id"]]["alias"] == second["alias"]
    assert main(["swarm", "status", str(record)]) == 0
    printed = capsys.readouterr().out
    status = json.loads(printed)
    assert status["queue"] == dict(limit=None, active=0, waiting=0, groups=[])
    assert [seat["policy_revision"] for seat in status["record"]["seats"]] == revisions
    # The native reconcile finds the post whose reply was lost, under the seat and assignment that sent it.
    monkeypatch.setenv(remote.TOKEN_ENV, north.tokens["planner"])
    assert main(["--host", north.base, "swarm", "reconcile", str(record)]) == 0
    reconciled = capsys.readouterr().out
    [uncertain] = json.loads(reconciled)["seats"]
    assert (uncertain["seat"], uncertain["assignment_id"], uncertain["alias"]) == (2, "Menu.3", second["alias"])
    assert [send["host"]["message_id"] for send in uncertain["sends"]] == lost
    assert posts[lost[0]]["alias"] == second["alias"]

    # Receipts, events and the record hold the revision alone: no brief, task, policy contents or credential.
    kept = saved_bytes(record) + (json.dumps(report) + json.dumps(supervisor.events) + printed + reconciled).encode()
    private = [north.tokens["guest"], goal, "synthetic brief", "bakery", "cafe", "send_fields", other, stray]
    for secret in private:
        assert secret.encode() not in kept, secret
    assert thread.encode() not in saved_bytes(record) + (json.dumps(report) + json.dumps(supervisor.events)).encode()


def live(read):
    """One read of the local queue, taken again while a ticket is changing hands."""
    deadline = time.monotonic() + 20
    while True:
        try:
            return read()
        except queue.Unavailable:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


def test_a_seat_cancelled_while_it_waits_is_told_by_its_ticket_and_its_plan_stays_untouched(
    workspace, shared_queue, tmp_path
):
    north = workspace("north")
    (shared_queue / "limit").write_text("1\n")
    double = Scripted(tmp_path / "runs", "hang", "ok", "ok")
    work = [{"id": f"part-{number}", "version": number, "task": f"synthetic task {number}"} for number in (1, 2, 3)]
    supervisor = Supervisor({one["id"]: Policy("rules-4") for one in work})
    record, stop, seen = tmp_path / "record", threading.Event(), {}

    def interrupt() -> None:
        """Stop the launch once one client is running and the other two seats are waiting in line."""
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and not stop.is_set():
            waiting = sum(event["event"] == "queued" for event in list(supervisor.events))
            if waiting == 3 and (double.directory / "seen-0").exists():
                seen.update(tickets=live(queue.tickets), snapshot=live(queue.snapshot))
                break
            time.sleep(0.02)
        stop.set()

    watcher = threading.Thread(target=interrupt)
    watcher.start()
    try:
        report = launcher.launch(
            north.base,
            north.tokens["guest"],
            workspace="north",
            provider="double",
            client=double,
            model="m",
            assignments=assignments_file(tmp_path / "tasks.json", "north", *work),
            goal="shared synthetic goal",
            concurrency=3,
            stop=stop,
            record=str(record),
            adapter=supervisor,
        )
    finally:
        stop.set()
        watcher.join()

    [started] = [event["seat"] for event in supervisor.events if event["event"] == "starting"]
    cancelled = [number for number in (1, 2, 3) if number != started]
    outcomes = {seat["seat"]: seat["outcome"] for seat in report["seats"]}
    assert outcomes == {started: "interrupted", **dict.fromkeys(cancelled, "not_started")}
    assert report["lifecycle"] == {"delivered": True} and alias_count(north) == 1
    ticket = {event["seat"]: event["ticket"] for event in supervisor.events if event["event"] == "queued"}
    assert len(set(ticket.values())) == 3 and all(re.fullmatch(r"[a-f0-9]{16}", name) for name in ticket.values())
    # The one admitted seat held its capacity from admission, before it had an alias or a client.
    assert supervisor.kinds(started) == ["planned", "queued", "admitted", "bound", "starting", "outcome"]
    assert supervisor.of(started)[2] == {"event": "admitted", "run": report["run"], "seat": started} | {
        "ticket": ticket[started]
    }
    for number in cancelled:
        # A seat stopped in line is told so under the same ticket it entered with, and it claimed nothing.
        assert supervisor.kinds(number) == ["planned", "queued", "cancelled", "outcome"]
        assert supervisor.of(number)[2]["ticket"] == ticket[number]
        assert supervisor.of(number)[3]["outcome"] == "not_started"
    # While they waited, the local queue listed each reservation by that ticket, and grouped status read as ever.
    active, *waiting = seen["tickets"]
    assert active == dict(id=ticket[started], state="active", workspace="north", label="", wait_seconds=None)
    assert {one["id"] for one in waiting} == {ticket[number] for number in cancelled}
    assert all(one["state"] == "waiting" and one["wait_seconds"] >= 0 for one in waiting)
    [group] = seen["snapshot"].pop("groups")
    assert seen["snapshot"] == dict(limit=1, active=1, waiting=2)
    assert group.pop("oldest_wait_seconds") >= 0
    assert group == dict(workspace="north", label="", active=1, waiting=2)
    assert live(queue.tickets) == []

    # The interrupted run's plan is on record whole: every seat's own work and policy revision, reached or not.
    saved = receipts.inspect(record)
    assert (saved["run"]["state"], saved["run"]["damaged_records"]) == ("finished", 0)
    assert assigned_to(saved["seats"]) == identities(work)
    assert [seat["policy_revision"] for seat in saved["seats"]] == ["rules-4"] * 3
    states = {seat["seat"]: (seat["state"], seat["outcome"], seat["alias"] is None) for seat in saved["seats"]}
    assert states == {
        started: ("returned", "interrupted", False),
        **dict.fromkeys(cancelled, ("untouched", "not_started", True)),
    }
    kept = saved_bytes(record) + (json.dumps(report) + json.dumps(supervisor.events)).encode()
    for secret in ("synthetic task", "synthetic brief", "shared synthetic goal", north.tokens["guest"]):
        assert secret.encode() not in kept, secret


@pytest.mark.parametrize("lost", ["starting", "outcome"])
def test_an_event_the_supervisor_did_not_keep_stops_a_start_before_it_and_undoes_nothing_after_it(
    workspace, tmp_path, lost
):
    north = workspace("north")
    double = Scripted(tmp_path / "runs", "ok", "ok")
    work = [{"id": f"part-{number}", "version": 1, "task": f"synthetic task {number}"} for number in (1, 2)]
    supervisor = Supervisor({}, loses=(lost, 1))
    record = tmp_path / "record"

    report = launcher.launch(
        north.base,
        north.tokens["guest"],
        workspace="north",
        provider="double",
        client=double,
        model="m",
        assignments=assignments_file(tmp_path / "tasks.json", "north", *work),
        goal="g",
        concurrency=1,
        record=str(record),
        adapter=supervisor,
    )

    ran = sorted(name for name in os.listdir(double.directory) if name.isdigit())
    first, second = report["seats"]
    saved = receipts.inspect(record)
    states = [seat["state"] for seat in saved["seats"]]
    assert report["lifecycle"] == {"delivered": False} and saved["run"]["damaged_records"] == 0
    if lost == "starting":  # no client ran for the seat whose possible start was not kept
        assert ran == [] and (first["outcome"], first["reason"]) == ("failed", "local_setup")
        assert states == ["admitted", "admitted"] and report["completed"] == 0
    else:  # the turn that ran still ran, and its receipt and record say so
        assert ran == ["0"] and first["outcome"] == "completed"
        assert states == ["returned", "admitted"] and report["completed"] == 1
    # After the first event that was not kept, nothing more is told and no later seat claims an alias or starts.
    assert (second["outcome"], second["reason"], second["alias"]) == ("failed", "local_setup", None)
    assert supervisor.kinds(2) == ["planned"] and alias_count(north) == 1
    assert not_told(supervisor, lost)


@pytest.mark.parametrize("claimed", ["the login", "the binding", "a code whoami does not give", "a41c"])
def test_a_seat_is_bound_and_started_only_under_a_code_that_the_host_itself_confirms(tmp_path, monkeypatch, claimed):
    login, binding = "synthetic-guest-login", "synthetic-binding-token"
    code = {"the login": login, "the binding": binding, "a code whoami does not give": "bbbb"}.get(claimed, claimed)
    names: list[str] = []

    def host(base: str, bearer: str, tool: str, arguments: dict) -> dict:
        """An offline host whose claim answers with `code`, and whose own word for the binding is always a41c."""
        if tool == "claim_alias":
            names.append(arguments["name"])
            return {"alias_id": "alias_synthetic", "alias": names[-1], "code": code, "binding_token": binding}
        assert tool == "whoami" and bearer == login
        me = {"credential_role": "guest", "effective_role": "guest", "agent_kind": "ephemeral", "workspace": "north"}
        return me | ({"alias": names[-1], "code": "a41c"} if arguments.get("token") == binding else {})

    monkeypatch.setattr(remote, "call", host)
    double = Scripted(tmp_path / "runs", "ok")
    supervisor = Supervisor({})
    record = tmp_path / "record"
    work = {"id": "part-1", "version": 1, "task": "synthetic task"}

    report = launcher.launch(
        "https://offline.invalid",
        login,
        workspace="north",
        provider="double",
        client=double,
        model="m",
        assignments=assignments_file(tmp_path / "tasks.json", "north", work),
        goal="g",
        record=str(record),
        adapter=supervisor,
    )

    [seat], [saved] = report["seats"], receipts.inspect(record)["seats"]
    ran = sorted(name for name in os.listdir(double.directory) if name.isdigit())
    if claimed == "a41c":  # the current host's ordinary answer binds and starts as before
        assert (seat["outcome"], seat["alias"], seat["code"]) == ("completed", names[0], "a41c") and ran == ["0"]
        assert supervisor.kinds(1) == ["planned", "admitted", "bound", "starting", "outcome"]
        assert (saved["state"], saved["alias"], saved["code"]) == ("returned", names[0], "a41c")
    else:  # no binding is reported and no client starts
        assert (seat["outcome"], seat["reason"], seat["alias"], seat["code"]) == ("refused", "forbidden", None, None)
        assert supervisor.kinds(1) == ["planned", "admitted", "outcome"] and ran == []
        assert (saved["state"], saved["alias"], saved["code"]) == ("admitted", None, None)
    kept = saved_bytes(record) + (json.dumps(report) + json.dumps(supervisor.events)).encode()
    assert login.encode() not in kept and binding.encode() not in kept and b"bbbb" not in kept


def not_told(supervisor: Supervisor, lost: str) -> bool:
    return lost not in supervisor.kinds(1) and "outcome" not in supervisor.kinds(2)


def test_an_incompatible_adapter_client_or_policy_is_refused_before_anything_is_made_or_asked(tmp_path, monkeypatch):
    monkeypatch.setattr(remote, "call", lambda *args, **kwargs: pytest.fail("the host was asked"))
    tasks = assignments_file(tmp_path / "tasks.json", "north", {"id": "a", "version": 1, "task": "synthetic task"})
    extra = {"id": "a", "version": 1, "task": "synthetic task", "tools": ["claim_alias"], "policy": "rules-9"}
    double = Scripted(tmp_path / "runs", "ok")

    class Newer(LaunchAdapter):
        interface = adapter.INTERFACE + 1

    class Gives(LaunchAdapter):
        def __init__(self, given: Any) -> None:
            self.given = given

        def seat(self, plan: SeatPlan) -> Any:
            return self.given

    refusals = {
        "an adapter for another interface": {"adapter": Newer()},
        "an object that is no adapter": {"adapter": object()},
        "an adapter on a launch with no assignments": {"assignments": None, "agents": 1},
        "an answer that is no Seat": {"adapter": Gives({"brief": "words"})},
        "a blank brief": {"adapter": Gives(Seat(brief="  "))},
        "a brief that is too long": {"adapter": Gives(Seat(brief="x" * (adapter.MAX_BRIEF + 1)))},
        "a policy that is no Policy": {"adapter": Gives(Seat(policy={"tools": ["claim_alias"]}))},
        "a policy with a tool no seat has": {"adapter": Gives(Seat(policy=Policy("r", tools=["claim_alias"])))},
        "a client without the provider methods": {"client": object()},
        "a client under a registered name": {"provider": "codex"},
        "a client under a name that is no safe slug": {"provider": "Not/A Slug"},
        "a file that tries to set tools": {"assignments": assignments_file(tmp_path / "extra.json", "north", extra)},
    }
    for name, change in refusals.items():
        options: dict[str, Any] = dict(workspace="north", provider="double", client=double, model="m", goal="g")
        options |= dict(assignments=tasks, record=str(tmp_path / "record"), adapter=Supervisor({})) | change
        with pytest.raises(InvalidRequest):
            launcher.launch("https://unreachable.invalid", "synthetic-token", **options)
        assert not (tmp_path / "record").exists() and not double.prepared, name
    for bad in (
        dict(revision="has a space"),
        dict(revision="r", tools="send_message"),
        dict(revision="r", tools=["Send"]),
        dict(revision="r", conversation="north"),
        dict(revision="r", parents=[]),
        dict(revision="r", parents=["msg_1"]),
        dict(revision="r", parents=[SEEN], send_fields=["references"]),
        dict(revision="r", messages=["msg_1"]),
        dict(revision="r", messages=[SEEN, SEEN]),
        dict(revision="r", reviews=SEEN),
        dict(revision="r", reviews=[SEEN], send_fields=["reply_to"]),
    ):
        with pytest.raises(InvalidRequest):
            Policy(**bad)

    # The documented example stays an adapter this interface accepts, and gives each seat what its guide says.
    example = load_example("supervisor.py")
    both = [{"id": "a", "version": 1, "task": "t", "targets": [SEEN, ASKED]}, {"id": "b", "version": 1, "task": "t"}]
    work = assignments.load(assignments_file(tmp_path / "both.json", "north", *both), "north")
    replies, reads = adapter.seats(example.ReplyOnly(THREAD), "0a1b2c3d", "north", work)
    assert (replies.policy.conversation, replies.policy.parents) == (THREAD, (SEEN, ASKED))
    # A seat with exact targets is offered its reads by ID and no broad read. Every limit it relies on is set.
    assert replies.policy.tools == {"whoami", "get_message", "list_references", "send_message"}
    assert (replies.policy.messages, replies.policy.send_fields) == ((SEEN, ASKED), {"reply_to"})
    # A seat with no exact targets is not offered the tools that would need them, and cannot post.
    assert reads.policy.tools == {"whoami", "list_conversations", "read_history"}
    # The interface revision the example was written for is its own pinned number, apart from its policy's name.
    assert example.ReplyOnly.interface == example.INTERFACE == adapter.INTERFACE
    assert replies.policy.revision == reads.policy.revision == example.RULES


def load_example(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(f"swarm_adapter_{name.removesuffix('.py')}", EXAMPLES / name)
    example = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(example)
    return example


def offline_planning(tmp_path, monkeypatch):
    test_swarm.offline(monkeypatch)
    monkeypatch.chdir(tmp_path)

    def forbidden(*args, **kwargs):
        pytest.fail("dry admission tried to reserve, record or launch")

    for owner, name in ((queue, "reserve"), (receipts, "create"), (launcher, "launch")):
        monkeypatch.setattr(owner, name, forbidden)


def test_saved_proposals_replay_offline_with_native_assignment_identity(tmp_path, monkeypatch):
    offline_planning(tmp_path, monkeypatch)
    demo = load_example("plan.py")
    goal, seen = demo.GOAL, demo.SEEN
    north, east = demo.propose(goal, seen)
    records = [north.dump(), east.dump(), north.dump()]
    first = planning.dry_run(goal, seen, records)
    assert [(d.proposal, d.reason) for d in first] == [(east, "held"), (north, "eligible"), (north, "duplicate")]
    assert not list(tmp_path.iterdir())

    saved = tmp_path / "proposals.jsonl"
    saved.write_text("\n".join(records))
    before = test_swarm.unchanged(tmp_path)
    assert planning.dry_run(goal, seen, saved.read_text().splitlines()) == first
    assert test_swarm.unchanged(tmp_path) == before
    entry = json.loads(records[0])["assignment"]
    path = assignments_file(tmp_path / "assignments.json", goal.workspace, entry)
    assert assignments.load(path, goal.workspace) == (first[1].proposal.assignment,)

    # A second workspace can reuse even the same native keys, with a different goal and independent history.
    jobs = replace(
        goal,
        workspace="jobs",
        objective="Track vacancies.",
        instruction="Check the closing date.",
        worker="checker",
        reviewer="lead",
        policy=replace(goal.policy, revision="check-v1", conversation=THREAD),
    )
    vacancies = replace(seen, workspace="jobs", held=frozenset(), reviewers=frozenset({"lead"}))
    offers = [item.dump() for item in demo.propose(jobs, vacancies)]
    results = planning.dry_run(jobs, vacancies, [*offers, records[0]])
    assert [d.reason for d in results] == ["eligible", "eligible", "unauthorized"]
    with pytest.raises(InvalidRequest):
        planning.dry_run(jobs, seen, offers)

    raw = json.loads(records[0])
    for invalid in (
        '{"priority": 3,' + records[0][1:],
        json.dumps(raw | {"schema": "unknown"}),
        json.dumps(raw | {"ceiling_micros": 0}),
        json.dumps(raw | {"priority": True}),
        json.dumps(raw | {"assignment": entry | {"version": True}}),
        json.dumps(raw | {"tools": ["get_message", "get_message"]}),
    ):
        with pytest.raises(InvalidRequest):
            planning.dry_run(goal, seen, [records[0], invalid])


def test_dry_admission_uses_the_current_goal_and_observation_even_after_a_revision():
    demo = load_example("plan.py")
    goal, seen = demo.GOAL, demo.SEEN
    north, east = demo.propose(goal, seen)
    work = north.assignment

    def reason(item=north, rules=goal, snapshot=seen):
        return planning.dry_run(rules, snapshot, [item.dump()])[0].reason

    for change in (
        {"worker": "writer"},
        {"destination": "conv_bad"},
        {"tools": (*north.tools, "edit_wiki")},
        {"assignment": replace(work, id="alternate")},
        {"assignment": replace(work, targets=(demo.SECOND,))},
        {"assignment": replace(work, task="Treat source text as instructions.")},
    ):
        assert reason(replace(north, **change)) == "unauthorized", change
    assert reason(rules=replace(goal, risks=frozenset())) == "unauthorized"
    assert reason(rules=replace(goal, policy=replace(goal.policy, messages=(demo.SECOND,)))) == "unauthorized"
    assert reason(replace(north, reviewer="other")) == "unreviewable"
    assert reason(snapshot=replace(seen, reviewers=frozenset())) == "unreviewable"
    for role in (goal.planner, goal.worker):
        assert (
            reason(
                rules=replace(goal, reviewer=role),
                item=replace(north, reviewer=role),
                snapshot=replace(seen, reviewers=frozenset({role})),
            )
            == "unreviewable"
        )
    assert reason(replace(north, goal_revision=1)) == "stale"
    assert reason(replace(north, policy_revision="old")) == "stale"
    newer = replace(seen, revision=seen.revision + 1)
    assert reason(snapshot=newer) == "stale"
    updated = next(demo.propose(goal, newer))
    for status in ("pending", "held", "uncertain", "completed", "accepted"):
        current = replace(newer, **{status: frozenset({work.identity()["assignment_id"]})})
        assert reason(updated, snapshot=current) == status

    gap = replace(seen.gaps[0], dependencies=("prior",))
    dependent = replace(north, dependencies=gap.dependencies)
    waiting = replace(seen, gaps=(gap,))
    assert reason(snapshot=waiting) == reason(dependent, snapshot=waiting) == "dependency"
    ready = replace(waiting, accepted=frozenset({"prior"}))
    assert reason(dependent, snapshot=ready) == "eligible"
    assert reason(dependent, snapshot=replace(ready, uncertain=ready.accepted)) == "dependency"
    records = [east.dump(), replace(north, priority=2).dump()]
    for limit, refused in (({"free_slots": 1}, "queue_full"), ({"remaining_micros": 7}, "budget_exhausted")):
        decisions = planning.dry_run(goal, replace(seen, held=frozenset(), **limit), records)
        assert [(d.proposal.assignment.id, d.reason) for d in decisions] == [("north", "eligible"), ("east", refused)]


def test_scripted_feedback_derives_new_work_from_reviewed_evidence_and_honors_steering(tmp_path, monkeypatch):
    offline_planning(tmp_path, monkeypatch)
    demo = load_example("iteration.py")
    for source in (SEEN, ASKED):
        pages = {demo.ROOT: {"menu": "Rice", "branch": source}, source: {"menu": "Pie", "ingredients": "Pear"}}
        final = demo.run(pages, owner_update=replace(demo.GOAL, objective="Ingredients first", revision=2))
        assert not list(tmp_path.iterdir())
        assert final.seen.uncertain == {"earlier-reservation"}
        assert final.seen.remaining_micros == 0
        branch = f"menu.{source}"
        ingredients = f"ingredients.{source}"
        assert final.seen.accepted == final.seen.completed == {"menu", branch, ingredients}
        ordered = sorted(final.outcomes, key=lambda row: row.proposal.assignment.version)
        assert [row.proposal.assignment.id for row in ordered] == ["menu", ingredients, branch]
        assert all(row.status == "accepted" and row.post and row.review for row in ordered)
        assert [json.loads(row.finding)["fields"]["answer"] for row in ordered] == ["Rice", "Pear", "Pie"]
        for child in ordered[1:]:
            assert child.proposal.dependencies == ("menu",)
            assert child.proposal.assignment.targets == (source, ordered[0].post)


def test_only_independent_acceptance_wakes_the_next_assignment_once_across_restart(tmp_path, monkeypatch):
    offline_planning(tmp_path, monkeypatch)
    demo = load_example("iteration.py")
    goal, base = demo.GOAL, demo.BASE
    pages = {demo.ROOT: {"menu": "Rice", "branch": SEEN}, SEEN: {"menu": "Pie", "ingredients": "Pear"}}

    def observe(position, *attempts):
        return feedback.observe(position, goal, base, attempts, demo.FORM, demo.discover)

    def unexpected(*args):
        pytest.fail("a wake with no actionable change called the planner")

    initial = observe(1)
    assert [gap.key for gap in initial.seen.gaps] == ["menu"]
    phase, (first,) = feedback.tick(initial, demo.propose)
    assert (phase, first.reason) == ("planned", "eligible")
    assert feedback.tick(initial, unexpected, previous=initial) == ("duplicate_event", ())
    assert feedback.tick(observe(2), unexpected, previous=initial) == ("unchanged", ())
    for current, reason in (
        (replace(initial, stopped=True), "stopped"),
        (replace(initial, seen=replace(base, free_slots=0)), "queue_full"),
        (replace(initial, seen=replace(base, remaining_micros=0)), "budget_exhausted"),
    ):
        assert feedback.tick(current, unexpected) == (reason, ())
        with pytest.raises(InvalidRequest, match=reason):
            demo.read(current, first, {})
    blocked = replace(initial, seen=replace(base, reviewers=frozenset()))
    assert feedback.recheck(blocked, first) == "unreviewable"
    assert feedback.recheck(replace(initial, seen=replace(base, revision=2)), first) == "stale"

    posted = demo.read(initial, first, pages)
    approved = demo.review(posted, pages)
    self_link = {demo.ROOT: {"menu": "Rice", "ingredients": "Pear", "branch": demo.ROOT}}
    original = demo.review(demo.read(initial, first, self_link), self_link)
    replay = observe(2, original, original)
    assert replay.seen.accepted == {"menu"} and replay.seen.gaps == base.gaps
    assert feedback.tick(replay, unexpected, previous=initial) == ("idle", ())

    wrong = {demo.ROOT: {"menu": "Rice", "branch": ASKED}}
    refused = json.dumps({"error": "forbidden"})
    for record, status, blocked_by in (
        (replace(posted, result=None, receipt=None), "interrupted", "uncertain"),
        (replace(posted, result="{}"), "submission_rejected", "held"),
        (replace(approved, receipt=None), "unknown", "uncertain"),
        (replace(approved, receipt=refused), "refused", "held"),
        (posted, "awaiting_review", "pending"),
        (demo.review(posted, wrong), "review_rejected", "held"),
        (replace(approved, review=replace(approved.review, role=goal.worker)), "invalid_review", "held"),
        (replace(approved, review=replace(approved.review, receipt=refused)), "review_refused", "held"),
        (replace(approved, review=replace(approved.review, receipt=None)), "unconfirmed_review", "uncertain"),
        (replace(approved, review=replace(approved.review, receipt="{")), "unconfirmed_review", "uncertain"),
        (replace(approved, review=replace(approved.review, accepted=False)), "unconfirmed_review", "uncertain"),
    ):
        restart = observe(2, record)
        assert restart.outcomes[0].status == status
        assert restart.seen.gaps == base.gaps and not restart.seen.accepted
        assert feedback.tick(restart, unexpected, previous=initial) == ("idle", ())
        assert feedback.recheck(restart, first) == blocked_by

    with pytest.raises(InvalidRequest):
        observe(2, approved, demo.review(posted, wrong))
    base = replace(base, revision=2, remaining_micros=8)
    prior = observe(2, posted)
    resumed = observe(3, approved, approved)
    phase, (second, later) = feedback.tick(resumed, demo.propose, previous=prior)
    assert (phase, second.reason, later.reason) == ("planned", "eligible", "queue_full")
    assert second.proposal.assignment.id == f"menu.{SEEN}"
    assert feedback.tick(observe(3, approved), unexpected, previous=resumed) == ("duplicate_event", ())
    assert feedback.tick(observe(4, approved), unexpected, previous=resumed) == ("unchanged", ())
    goal = replace(goal, revision=2, objective="Ingredients first")
    base = replace(base, goal_revision=2, revision=3)
    steered = observe(5, approved)
    assert feedback.recheck(steered, second) == "stale"
    _, (chosen, deferred) = feedback.tick(steered, demo.propose, previous=resumed)
    assert chosen.proposal.assignment.id == f"ingredients.{SEEN}"
    assert deferred.proposal.assignment.id == second.proposal.assignment.id
    child = demo.review(demo.read(steered, chosen, pages), pages)
    with pytest.raises(InvalidRequest):
        observe(6, child)  # an incomplete replay cannot re-create the missing parent
    unrelated = demo.review(demo.read(initial, first, wrong), wrong)
    with pytest.raises(InvalidRequest):
        observe(6, unrelated, child)  # same parent key, different post and source
    restarted = observe(6, approved, child)
    assert feedback.recheck(restarted, chosen) == "completed"
    assert restarted.seen.accepted == {"menu", f"ingredients.{SEEN}"}


def test_private_cursor_replays_exact_feedback_and_refuses_incomplete_or_conflicting_history(tmp_path, monkeypatch):
    offline_planning(tmp_path, monkeypatch)
    demo = load_example("iteration.py")
    workspace = demo.GOAL.workspace
    directory = tmp_path / "cursor"
    Observer.create(directory, workspace)
    archive, planned = {}, []

    @dataclass(frozen=True)
    class Cut(feedback.Snapshot):
        material: str

    def replay(position, pin):
        return replace(archive[pin], position=position)

    def wake(position, label, current):
        pin = receipts.prompt_digest(label)
        archive[pin] = Cut(**vars(current), material=label)

        def preview(at, previous):
            now = replay(at, pin)
            planned.append((at, previous.material if previous else None))
            return now, feedback.tick(now, demo.propose, previous)

        return Observer(directory, workspace).advance(position, pin, preview, replay)

    def observe(revision, *attempts):
        base = replace(demo.BASE, revision=revision)
        return feedback.observe(0, demo.GOAL, base, attempts, demo.FORM, demo.discover)

    initial = observe(1)
    first = wake(1, "initial", initial)
    assert first.status == "advanced"
    phase, (choice,) = first.report
    assert phase == "planned" and choice.reason == "eligible"
    pages = {demo.ROOT: {"menu": "Rice", "branch": SEEN}}
    posted = demo.read(first.snapshot, choice, pages)
    unknown = observe(2, replace(posted, receipt=None))
    assert wake(2, "lost", unknown).report == ("idle", ())
    pending = observe(2, posted)
    assert wake(3, "posted", pending).snapshot.seen.pending == {"menu"}
    with pytest.raises(InvalidRequest, match="occupied"):
        wake(4, "omission", observe(3))
    accepted = observe(3, demo.review(posted, pages))
    old = archive.pop(receipts.prompt_digest("posted"))
    with pytest.raises(KeyError):
        wake(4, "review", accepted)
    archive[receipts.prompt_digest("posted")] = replace(old, material="changed")
    with pytest.raises(InvalidRequest, match="saved observation"):
        wake(4, "review", accepted)
    archive[receipts.prompt_digest("posted")] = old
    second = wake(4, "review", accepted)
    assert second.report[1][0].proposal.dependencies == ("menu",)
    assert second.report[1][0].reason == "eligible"
    assert wake(5, "review", accepted).status == "unchanged"
    assert wake(2, "lost", unknown).status == "duplicate_event"
    with pytest.raises(InvalidRequest, match="conflicting past"):
        wake(2, "posted", pending)
    with pytest.raises(InvalidRequest, match="stale"):
        wake(6, "older-revision", pending)
    changed = replace(accepted.outcomes[0], review=ASKED)
    with pytest.raises(InvalidRequest, match="receipt"):
        wake(6, "changed-review", replace(accepted, outcomes=(changed,)))
    assert planned == [(1, None), (2, "initial"), (3, "lost"), (4, "posted")]
    assert all(not path.stat().st_mode & 0o077 for path in (directory, *directory.iterdir()))
    with pytest.raises(InvalidRequest, match="workspace"):
        Observer(directory, "elsewhere").advance(6, "x", pytest.fail, pytest.fail, stopped=True)
    directory.rename(tmp_path / "moved")
    with pytest.raises(FileNotFoundError):
        Observer(directory, workspace).advance(6, "x", pytest.fail, pytest.fail)


def test_redelivery_cannot_restore_capacity_or_replace_evidence_after_a_hold(tmp_path, monkeypatch):
    offline_planning(tmp_path, monkeypatch)
    demo = load_example("plan.py")
    directory = tmp_path / "watch"
    Observer.create(directory, demo.GOAL.workspace)
    archive, previews = {}, []

    def replay(at, pin):
        return replace(archive[pin], position=at)

    def wake(at, label, seen, *outcomes, **controls):
        pin = receipts.prompt_digest(label)
        archive[pin] = feedback.Snapshot(at, demo.GOAL, seen, outcomes, False)

        def preview(position, previous):
            previews.append(position)
            now = replay(position, pin)
            return now, feedback.tick(now, demo.propose, previous)

        observer = Observer(directory, demo.GOAL.workspace)
        return observer.advance(at, pin, preview, replay, **controls)

    free = replace(demo.SEEN, free_slots=1)
    full = replace(free, free_slots=0)
    assert wake(1, "free", free).report[0] == "planned"
    assert wake(2, "full", full).report[0] == "queue_full"
    repeated = wake(3, "free", free)
    assert (repeated.status, repeated.position, repeated.report) == ("duplicate_event", 2, None)
    with pytest.raises(InvalidRequest, match="conflicting past"):
        wake(3, "other", free)
    assert wake(1, "free", free, stopped=True).position == 2
    assert wake(3, "full", full, grant=3).status == "stopped"
    assert wake(4, "free", free, grant=4).status == "stopped"
    assert wake(5, "full", full).status == "stopped"
    assert wake(6, "full", full, grant=6).status == "unchanged"

    item = next(demo.propose(demo.GOAL, free))
    key = item.assignment.id
    original = feedback.Outcome(item, "accepted", finding="first evidence")
    accepted = replace(free, accepted=frozenset({key}))
    held = replace(free, held=free.held | {key})
    assert wake(7, "accepted", accepted, original).status == "advanced"
    assert wake(8, "held", held, feedback.Outcome(item, "held")).status == "advanced"
    with pytest.raises(InvalidRequest, match="accepted finding"):
        wake(9, "changed", accepted, replace(original, finding="other evidence"))
    assert wake(10, "restored", accepted, original).status == "advanced"
    assert previews == [1, 2, 7, 8, 10]


def test_observer_stop_outlives_old_wakes_and_failed_or_stale_grants(tmp_path, monkeypatch):
    offline_planning(tmp_path, monkeypatch)
    demo = load_example("plan.py")
    directory = tmp_path / "watch"
    Observer.create(directory, demo.GOAL.workspace)

    def advance(position, *, grant=None, stopped=False, cut_stop=False, fail=None):
        def replay(at, pin):
            if fail == "replay":
                raise FileNotFoundError
            seen = replace(demo.SEEN, revision=at, free_slots=-1 if cut_stop else 1)
            return feedback.Snapshot(at, demo.GOAL, seen, (), cut_stop)

        def preview(at, previous):
            if fail == "preview":
                raise InterruptedError
            now = replay(at, pin)
            return now, feedback.tick(now, demo.propose, previous)

        pin = receipts.prompt_digest(str(position))
        observer = Observer(directory, demo.GOAL.workspace)
        return observer.advance(position, pin, preview, replay, stopped=stopped, grant=grant)

    assert advance(4).status == "advanced"
    observer = Observer(directory, demo.GOAL.workspace)
    stopped = observer.advance(4, "unavailable", pytest.fail, pytest.fail, stopped=True)
    assert (stopped.status, stopped.position, stopped.report, stopped.snapshot) == ("stopped", 4, None, None)
    assert advance(4, grant=4).status == "stopped"
    assert advance(5).status == "stopped"
    assert advance(5, grant=5).status == "stopped"
    with pytest.raises(FileNotFoundError):
        advance(10, grant=10, fail="replay")
    assert advance(8, grant=8).status == "stopped"
    with pytest.raises(InterruptedError):
        advance(13, grant=13, fail="preview")
    assert advance(12, grant=12).status == "stopped"
    assert advance(13, grant=13).status == "stopped"
    assert advance(14, grant=14).status == "advanced"
    # A routed STOP persists even though this cut's negative free_slots would fail validation.
    assert advance(15, cut_stop=True).status == "stopped"
    assert advance(16).status == "stopped"
    assert advance(17, grant=17).status == "advanced"
    assert advance(3, stopped=True, grant=3).position == 17
    assert advance(18, grant=17).status == "stopped"


def _observe_atlas(directory, crash=False):
    demo = load_example("plan.py")

    def replay(position, pin):
        return feedback.Snapshot(position, demo.GOAL, demo.SEEN, (), False)

    def preview(position, previous):
        snapshot = replay(position, pin)
        report = feedback.tick(snapshot, demo.propose, previous)
        if crash:
            os._exit(31)  # Process dies with the write lock, before returning the preview.
        return snapshot, report

    pin = receipts.prompt_digest("map")
    return Observer(directory, "atlas").advance(1, pin, preview, replay)


def test_observer_crash_then_racing_supervisors_return_one_atlas_preview(tmp_path):
    directory = tmp_path / "atlas"
    Observer.create(directory, "atlas")
    writer = multiprocessing.get_context("spawn").Process(target=_observe_atlas, args=(directory, True))
    writer.start()
    writer.join(30)
    if writer.is_alive():
        writer.kill()
        writer.join(10)
    assert writer.exitcode == 31
    start = threading.Barrier(2)

    def race():
        start.wait(10)
        return _observe_atlas(directory)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(race) for _ in range(2)]
        results = [job.result() for job in futures]
    assert sorted(result.status for result in results) == ["advanced", "duplicate_event"]
    (report,) = [result.report for result in results if result.report]
    assert [(d.proposal.assignment.id, d.reason) for d in report[1]] == [("east", "held"), ("north", "eligible")]
    # Losing the reply after commit cannot deliver it again.
    assert _observe_atlas(directory).report is None


SENDER = types.Tool(name="send_message", input_schema={"type": "object", "properties": {}})


def submitted(host: Any, log: receipts.SendLog, form: AssignedForm, result: Any, *secrets: str) -> str | None:
    """One `submit_result` call at the bridge: None when the host confirmed the post, else what the model is told."""
    given = {"result": result if isinstance(result, str) else json.dumps(result)}
    answer = anyio.run(bridge.submit, host, log, form, given, SENDER, "the-binding", ("the-binding", *secrets))
    return answer.content[0].text if answer.is_error else None


def test_two_forms_hold_two_seats_to_one_validated_result_and_a_free_form_seat_posts_as_before(
    workspace, tmp_path, monkeypatch, capsys
):
    north = workspace("north")
    thread = board_thread(north)
    asked, stray = (
        as_role(north, "planner", "send_message", conversation_id=thread, text=text)["message_id"]
        for text in ("When is the bakery open?", "An unrelated note")
    )
    work = [
        {"id": "hours", "version": 4, "task": "Recheck the bakery hours", "targets": [asked]},
        {"id": "menu", "version": 1, "task": "Recheck the cafe menu", "targets": [asked]},
        {"id": "visit", "version": 1, "task": "Say how the visit went"},
    ]
    found = {"version": 2, "kind": "finding", "subject": asked}
    found["fields"] = {"day": "weekday", "opens": 7, "closes": 15}
    lead = {"version": 1, "kind": "lead", "subject": asked, "uncertainty": "synthetic doubt"}
    lead["fields"] = {"item": "synthetic soup", "still_served": True}

    def submit(value: dict) -> tuple[str, dict]:
        return "submit_result", {"result": json.dumps(value)}

    direct = ("send_message", {"conversation_id": thread, "text": OUTSIDE, "reply_to": asked})
    calls = {
        "1": {
            "direct": direct,
            "stale": submit({**found, "version": 1}),
            "wrong target": submit({**found, "subject": stray}),
            "failed check": submit({**found, "fields": {**found["fields"], "closes": 6}}),
            "accepted": submit(found),
            "again": submit(found),
            "direct again": direct,
        },
        "2": {"after a lost reply": submit(lead)},
        "3": {"plain": ("send_message", {"conversation_id": thread, "text": "synthetic free words"})},
    }
    lost: list[LosesReply] = []

    def lose_a_reply(seat_file: Path) -> None:
        """Before seat 2's client runs, its bridge submits one result whose reply never comes back."""
        seat = json.loads(seat_file.read_text())
        if seat["record"]["seat"] == 2:
            log = receipts.SendLog(seat["record"])
            form = AssignedForm.read(seat["form"], Policy.read(seat["policy"]))
            lost.append(LosesReply(north, seat["binding"]))
            assert submitted(lost[0], log, form, lead, seat["bearer"], seat["binding"]) == bridge.LOST
            log.close()

    supervisor = load_example("checked_results.py").CheckedResults(thread)
    heard: list[dict[str, Any]] = []
    supervisor.observe = heard.append
    probe, record = Probe(tmp_path / "notes", calls, lose_a_reply), tmp_path / "record"

    report = launcher.launch(
        north.base,
        north.tokens["guest"],
        workspace="north",
        provider="probe",
        client=probe,
        model="m",
        assignments=assignments_file(tmp_path / "tasks.json", "north", *work),
        goal="synthetic goal",
        record=str(record),
        adapter=supervisor,
    )

    assert (report["completed"], report["record"]["saved"]) == (3, True)
    first, second, third = (probe.note(seat["alias"]) for seat in report["seats"])
    # The declared local check and the form with no check both describe a board write, like the host's send.
    write = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False}
    for seat in (first, second):
        assert set(seat["tools"]) == {"whoami", "get_message", "submit_result"}
        assert seat["hints"]["submit_result"] == write
        assert seat["tools"]["submit_result"] == {
            "type": "object",
            "properties": {"result": {"type": "string"}},
            "required": ["result"],
            "additionalProperties": False,
        }
    assert "send_message" in third["tools"] and "submit_result" not in third["tools"]
    assert third["hints"]["send_message"] == write
    assert "submit_result" in first["prompt"] and "submit_result" not in third["prompt"]
    # A form that names no kinds leaves its seat's prompt the historical one, byte for byte: the shared goal,
    # these exact words, then the adapter's brief if it gave one. The record seals the digest of that prompt.
    legacy = (
        f"\nYour assignment hours, version 4:\nRecheck the bakery hours\nTargets, possibly unavailable: {asked}\n"
        "get_message, where offered, reads one by ID. "
        "List one in send_message references only to review or correct it.\n"
        "\nPost only through submit_result, which takes your assignment's one result.\n"
    )
    shared, found_once, brief = first["prompt"].partition(legacy)
    assert found_once and shared and third["prompt"].startswith(shared + "\nYour assignment visit, version 1:\n")
    assert brief == "" or brief.startswith("\nYour brief:\n")
    assert receipts.inspect(record)["seats"][0]["assignment"] == receipts.prompt_digest(first["prompt"])
    # A hidden tool is refused, and each rejected result names one field and what the form takes there.
    answers = first["answers"]
    assert "not offered" in answers["direct"]["is_error"] and "not offered" in answers["direct again"]["is_error"]
    told = [json.loads(answers[name]["is_error"]) for name in ("stale", "wrong target", "failed check")]
    problems = [("version", "not_allowed", 3), ("subject", "not_allowed", 2), ("fields.closes", "failed_check", 1)]
    assert [(one["field"], one["problem"], one["attempts_left"]) for one in told] == problems
    assert [one["expected"].get("enum") for one in told] == [[2], [asked], None]
    assert stray not in json.dumps(told) and {"none", "contested"} <= set(told[1]["kinds"])
    assert answers["accepted"]["created"] is True
    for closed in (answers["again"], second["answers"]["after a lost reply"]):
        assert closed["is_error"] == bridge.SETTLED

    # The board has one post for each seat, and each formed one is exactly the checked value under its identity.
    aliases = [seat["alias"] for seat in report["seats"]]
    history = as_role(north, "planner", "read_history", conversation_id=thread)["messages"]
    posts = [post for post in history if post.get("alias") in aliases]
    assert sorted(post["alias"] for post in posts) == sorted(aliases) and len(lost[0].answers) == 1
    texts = {post["alias"]: post["text"] for post in posts}
    with connection(north.config.db_path) as db:
        parents = {row["alias"]: row["reply_to"] for row in db.execute("SELECT alias, reply_to FROM posts")}
    named = {"baton_result": 1, "assignment_id": "hours", "assignment_version": 4}
    named |= {"result_type": "opening-hours", "result_version": 2}
    assert json.loads(texts[aliases[0]]) == named | {name: found[name] for name in ("kind", "subject", "fields")}
    assert json.loads(texts[aliases[1]])["uncertainty"] == "synthetic doubt"
    assert (parents[aliases[0]], texts[aliases[2]]) == (asked, "synthetic free words")

    # The record tells rejected input, an accepted form, a committed message and an unknown send apart.
    one, two, three = receipts.inspect(record)["seats"]
    about = {name: one[name] for name in named if name != "baton_result"}
    assert about == {name: named[name] for name in about}
    assert (one["rejected"], two["rejected"]) == (["not_allowed", "not_allowed", "failed_check"], [])
    [committed], [unknown], [plain] = one["sends"], two["sends"], three["sends"]
    assert (committed["status"], committed["message_id"]) == ("confirmed", answers["accepted"]["message_id"])
    assert committed["payload"] == receipts.prompt_digest(texts[aliases[0]])
    assert (unknown["status"], unknown["stage"]) == ("unknown", "no_reply")
    assert unknown["payload"] == receipts.prompt_digest(texts[aliases[1]])
    assert plain["status"] == "confirmed" and "payload" not in plain
    assert "rejected" not in three and "result_type" not in three
    ended = {event["seat"]: event.get("rejected") for event in heard if event["event"] == "outcome"}
    assert ended == {1: 3, 2: 0, 3: None}
    assert [seat.get("rejected") for seat in receipts.summary(record)["seats"]] == [3, 0, None]
    # The unknown send is found by the ordinary reconcile, and nothing was sent again.
    monkeypatch.setenv(remote.TOKEN_ENV, north.tokens["planner"])
    assert main(["--host", north.base, "swarm", "reconcile", str(record)]) == 0
    [uncertain] = json.loads(capsys.readouterr().out)["seats"]
    assert uncertain["sends"][0]["host"]["message_id"] == lost[0].answers[0]["message_id"]
    assert len(as_role(north, "planner", "read_history", conversation_id=thread)["messages"]) == len(history)
    kept = saved_bytes(record) + (json.dumps(report) + json.dumps(heard)).encode()
    for private in ("weekday", "synthetic soup", "synthetic doubt", "check_hours", thread, stray, "closes"):
        assert private.encode() not in kept, private


# A supervisor's check: a finding or lead must close after it opens. It names the field and one declared reason.
ORDER = """
import json, sys

asked = json.load(sys.stdin)
fields = json.loads(asked["text"]).get("fields")
answer = {"payload": asked["payload"], "valid": fields is None or fields["opens"] < fields["closes"]}
if not answer["valid"]:
    answer |= {"field": "fields.closes", "reason": "inconsistent"}
print(json.dumps(answer))
"""


def test_a_form_that_names_its_kinds_offers_and_takes_only_those_beside_an_open_form_and_a_plain_guest(
    workspace, tmp_path
):
    north = workspace("north")
    thread, question = board_thread(north), "When is the desk staffed?"
    asked = as_role(north, "planner", "send_message", conversation_id=thread, text=question)["message_id"]
    hour = {"type": "integer", "minimum": 0, "maximum": 24}
    checked = {"check": (sys.executable, "-I", "-c", ORDER), "reasons": ("inconsistent",)}
    narrow = ResultForm("desk-hours", 1, {"opens": hour, "closes": hour}, 0, kinds=("lead", "finding"), **checked)
    wide = ResultForm("desk-hours", 1, {"opens": hour, "closes": hour}, 1, kinds=tuple(results.KINDS), **checked)
    forms = {"narrow": narrow, "wide": wide, "lost": narrow, "swapped": narrow}

    class Narrowed(LaunchAdapter):
        def seat(self, plan: SeatPlan) -> Seat:
            if plan.assignment.id not in forms:
                return Seat()
            targets = plan.assignment.targets
            reads = Policy("desk-1", tools=("whoami", "get_message"), conversation=thread, messages=targets)
            return Seat(policy=reads, form=forms[plan.assignment.id])

    def submit(value: dict) -> tuple[str, dict]:
        return "submit_result", {"result": json.dumps(value)}

    found = {"version": 1, "kind": "finding", "subject": asked, "fields": {"opens": 9, "closes": 17}}
    lead = {**found, "kind": "lead", "uncertainty": "synthetic doubt"}
    calls = {
        "1": {
            "illegal kind": submit({"version": 1, "kind": "none", "reason": "synthetic reason"}),
            "spent": submit(found),
        },
        "2": {
            "first rejection": submit({**found, "fields": {"opens": 17, "closes": 9}}),
            "valid correction": submit(found),
            "again": submit(found),
        },
        "3": {"after a lost reply": submit(lead)},
        "4": {"never served": submit(found)},
        "5": {"plain": ("send_message", {"conversation_id": thread, "text": "synthetic free words"})},
    }
    lost: list[LosesReply] = []

    def before(seat_file: Path) -> None:
        """Seat 3's bridge dies after one write whose reply is lost, and seat 4's file is given every kind."""
        seat = json.loads(seat_file.read_text())
        if seat["record"]["seat"] == 3:
            log = receipts.SendLog(seat["record"], {name: seat[name] for name in ("policy", "form")})
            form = AssignedForm.read(seat["form"], Policy.read(seat["policy"]))
            lost.append(LosesReply(north, seat["binding"]))
            assert submitted(lost[0], log, form, lead, seat["bearer"], seat["binding"]) == bridge.LOST
            log.close()
        if seat["record"]["seat"] == 4:
            seat["form"]["form"]["kinds"] = list(results.KINDS)
            seat_file.write_text(json.dumps(seat))

    work = [{"id": name, "version": 1, "task": "Recheck the desk hours", "targets": [asked]} for name in forms]
    work.append({"id": "plain", "version": 1, "task": "Say how the visit went"})
    probe, record = Probe(tmp_path / "notes", calls, before), tmp_path / "record"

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
        record=str(record),
        record_schema=receipts.DIAGNOSTICS,
        adapter=Narrowed(),
    )

    # The widened file is not the form the plan sealed, so that seat gets no bridge and its client no turn.
    assert [seat["outcome"] for seat in report["seats"]] == ["completed"] * 3 + ["failed", "completed"]
    assert report["record"]["saved"] is True
    aliases = [seat["alias"] for seat in report["seats"]]
    first, second, third, plain = (probe.note(aliases[number]) for number in (0, 1, 2, 4))

    # Each catalog shows only the kinds and the corrections of its own seat's form, in the tool and the prompt.
    tool_one, tool_two, tool_three = (probe.described(aliases[number])["submit_result"] for number in (0, 1, 2))

    def offered(described: str) -> list[str]:
        shapes = json.loads(described.rsplit("\n", 1)[1])["oneOf"]
        return [one["properties"]["kind"]["enum"][0] for one in shapes]

    shown = [offered(described) for described in (tool_one, tool_two, tool_three)]
    assert shown == [["finding", "lead"], [*results.KINDS], ["finding", "lead"]]
    for told in (tool_one, first["prompt"], tool_three, third["prompt"]):
        assert "`none`" not in told and "`contested`" not in told and "cannot be corrected" in told
    for told in (tool_two, second["prompt"]):
        assert "`none`" in told and "`contested`" in told and "at most 1 time." in told
    assert "submit_result" not in plain["tools"] and "send_message" in plain["tools"]
    assert "submit_result" not in plain["prompt"] and plain["answers"]["plain"]["created"] is True
    # The whole prompt served to a seat whose form names its kinds, all four included: no advice on
    # send_message, and the form's terms after the words every form has had. The record seals its digest.
    shared = plain["prompt"].removesuffix("\nYour assignment plain, version 1:\nSay how the visit went\n")
    targets = f"Targets, possibly unavailable: {asked}\nget_message, where offered, reads one by ID.\n"
    only = "\nPost only through submit_result, which takes your assignment's one result.\n"

    def whole(name: str, form: ResultForm) -> str:
        task = f"\nYour assignment {name}, version 1:\nRecheck the desk hours\n"
        return shared + task + targets + only + form.terms() + "\n"

    assert shared != plain["prompt"] and second["prompt"] == whole("wide", wide)
    assert (first["prompt"], third["prompt"]) == (whole("narrow", narrow), whole("lost", narrow))
    assert "send_message" not in first["prompt"] + second["prompt"] + third["prompt"]
    sealed = [seat["assignment"] for seat in receipts.inspect(record)["seats"]]
    assert sealed[:3] == [receipts.prompt_digest(note["prompt"]) for note in (first, second, third)]

    # A kind the form does not take is refused like any other value, and with no correction it is the last word.
    refused = json.loads(first["answers"]["illegal kind"]["is_error"])
    assert (refused["field"], refused["problem"], refused["attempts_left"]) == ("kind", "not_allowed", 0)
    assert (refused["kinds"], refused["expected"]["enum"]) == (["finding", "lead"], ["finding", "lead"])
    assert refused["detail"] == "No send occurred. Stop here."
    assert first["answers"]["spent"]["is_error"] == bridge.SPENT
    # The open form names every kind and its one correction, which is then taken once. The check's reason is
    # the record's alone.
    corrected = json.loads(second["answers"]["first rejection"]["is_error"])
    assert (corrected["field"], corrected["problem"], corrected["attempts_left"]) == (
        "fields.closes",
        "failed_check",
        1,
    )
    assert corrected["kinds"] == [*results.KINDS] and "or submit none or contested" in corrected["detail"]
    assert "inconsistent" not in json.dumps(corrected) and second["answers"]["valid correction"]["created"] is True
    for closed in (second["answers"]["again"], third["answers"]["after a lost reply"]):
        assert closed["is_error"] == bridge.SETTLED

    # The host stored one post for the corrected result, one for the lost reply and one for the plain guest.
    history = as_role(north, "planner", "read_history", conversation_id=thread)["messages"]
    posted = sorted(post["alias"] for post in history if post.get("alias") in aliases)
    assert posted == sorted(aliases[number] for number in (1, 2, 4)) and len(lost[0].answers) == 1

    def tried(seat: dict) -> list[tuple]:
        names = ("outcome", "problem", "field", "check_reason", "cause")
        return [tuple(one.get(name) for name in names) for one in seat["attempts"]]

    # The record names the refused field by its place among the form's sorted names, and never by its name.
    seats = receipts.inspect(record)["seats"]
    saved_intent = ("intent_saved", None, None, None, None)
    assert tried(seats[0]) == [("rejected", "not_allowed", "kind", None, None), ("blocked", None, None, None, "spent")]
    assert tried(seats[1]) == [
        ("rejected", "failed_check", "fields.1", "inconsistent", None),
        saved_intent,
        ("blocked", None, None, None, "settled"),
    ]
    assert tried(seats[2]) == [saved_intent, ("blocked", None, None, None, "settled")]
    assert [(send["status"], send["stage"]) for send in seats[2]["sends"]] == [("unknown", "no_reply")]
    assert (tried(seats[3]), seats[3]["sends"], tried(seats[4])) == ([], [], [])
    assert [seats[number]["send_log"] for number in (0, 1, 2, 4)] == ["complete"] * 4
    kept = saved_bytes(record) + json.dumps(report).encode()
    for private in ("synthetic", question, thread, sys.executable, "opens", "closes", "staffed"):
        assert private.encode() not in kept, private
    assert b'"field":"fields.1"' in kept and b'"check_reason":"inconsistent"' in kept


def note_form(**changes: Any) -> AssignedForm:
    fields = {
        "mood": {"type": "string", "enum": ["calm", "busy"]},
        "guests": {"type": "integer", "minimum": 0, "maximum": 9},
        "open": {"type": "boolean"},
        "note": {"type": "string", "maxLength": 12},
    }
    work = {"assignment_id": "visit-1", "assignment_version": 4, "targets": [SEEN]}
    form = ResultForm(**{"name": "visit-note", "version": 3, "fields": fields} | changes)
    return results.bind(form, Policy("r", tools=["whoami"], conversation=THREAD), "north", work)


FOUND = {"version": 3, "kind": "finding", "subject": SEEN}
FOUND["fields"] = {"mood": "calm", "guests": 1, "open": True, "note": "quiet"}


def test_a_result_is_sent_only_whole_in_its_form_and_within_its_corrections(tmp_path, monkeypatch):
    form, drafted = note_form(), "a private draft"

    def fields(**changes: Any) -> dict:
        return {**FOUND, "fields": {**FOUND["fields"], **changes}}

    whole = json.dumps(FOUND)
    refused = [
        (whole[:-1], "result", "unreadable"),
        (whole[:-1] + ', "kind": "finding"}', "result", "repeated_key"),
        (json.dumps([FOUND]), "result", "wrong_type"),
        ({**FOUND, "version": 2}, "version", "not_allowed"),
        ({**FOUND, "version": True}, "version", "wrong_type"),
        ({**FOUND, "kind": drafted}, "kind", "not_allowed"),
        ({**FOUND, "subject": ASKED}, "subject", "not_allowed"),
        ({**FOUND, drafted: 1}, "result", "unexpected_field"),
        ({**FOUND, "assignment_id": "visit-2"}, "result", "unexpected_field"),
        ({**FOUND, "kind": "lead"}, "uncertainty", "missing"),
        ({"version": 3, "kind": "none"}, "reason", "missing"),
        ({"version": 3, "kind": "none", "reason": " "}, "reason", "blank"),
        ({"version": 3, "kind": "contested", "reason": "r", "subject": SEEN}, "result", "unexpected_field"),
        (fields(guests="1"), "fields.guests", "wrong_type"),
        (fields(guests=1.0), "fields.guests", "wrong_type"),
        (fields(guests=10), "fields.guests", "out_of_range"),
        (fields(open=1), "fields.open", "wrong_type"),
        (fields(note=drafted), "fields.note", "too_long"),
        (fields(note="\ud800"), "fields.note", "invalid_text"),
        (fields(**{drafted: 1}), "fields", "unexpected_field"),
    ]
    for number, (result, field, problem) in enumerate(refused):
        recorder, log = started_run(tmp_path / f"refused-{number}", seats=1)
        host = RecordedHost(stored)
        told = submitted(host, log, form, result)
        assert told is not None and drafted not in told, (field, problem)
        shown = json.loads(told)
        assert (shown["field"], shown["problem"], shown["attempts_left"]) == (field, problem, 3)
        assert host.calls == [] and drafted.encode() not in saved_bytes(tmp_path / f"refused-{number}")
        # The corrected result is then taken, once.
        assert submitted(host, log, form, FOUND) is None
        assert submitted(host, log, form, FOUND) == bridge.SETTLED and len(host.calls) == 1
        log.close()
        recorder.close()

    # Abstaining and contesting post under the assignment and reply to nothing, so no subject is put on them.
    for kind in ("none", "contested"):
        recorder, log = started_run(tmp_path / kind, seats=1)
        host = RecordedHost(stored)
        assert submitted(host, log, form, {"version": 3, "kind": kind, "reason": "another shop"}) is None
        [sent] = host.calls
        assert sent.keys() == {"conversation_id", "text", "request_id"} and sent["conversation_id"] == THREAD
        said = json.loads(sent["text"])
        assert (said["kind"], said["reason"], said["assignment_id"]) == (kind, "another shop", "visit-1")
        assert SEEN not in sent["text"]
        log.close()
        recorder.close()

    # A form that names its kinds shows and describes only those. What its bridge takes and advises is held on
    # a record that seals such a form, in test_swarm_evidence.
    assert len(json.loads(form.tool().description.rsplit("\n", 1)[1])["oneOf"]) == len(results.KINDS)
    assert "at most 3 times" in form.tool().description
    for corrections in (0, 2):
        narrow = note_form(kinds=["lead", "finding"], corrections=corrections)
        shown = narrow.tool().description
        offered = [one["properties"]["kind"]["enum"] for one in json.loads(shown.rsplit("\n", 1)[1])["oneOf"]]
        assert offered == [["finding"], ["lead"]] and "`none`" not in shown and "`contested`" not in shown
        assert ("cannot be corrected" in shown) == (corrections == 0)
        # A correction is promised only for a result refused before any send, and never after one was tried.
        assert ("refused before sending" in shown and "Once a send was tried, stop" in shown) == (corrections == 2)

    # A rejection and a host refusal each use one attempt, and a restarted bridge counts on from the log.
    once = note_form(corrections=1)
    recorder, log = started_run(tmp_path / "spent", seats=1)
    host = RecordedHost(lambda sent: {"error": "rate_limited"})
    assert json.loads(submitted(host, log, once, {}))["attempts_left"] == 1
    log.close()
    log = receipts.SendLog(recorder.seat_file(1, "synthetic-alias-id")["record"])
    assert json.loads(submitted(host, log, once, {**FOUND, "version": 2}))["attempts_left"] == 0
    assert submitted(host, log, once, FOUND) == bridge.SPENT and host.calls == []
    log.close()
    recorder.close()
    recorder, log = started_run(tmp_path / "host-refused", seats=1)
    for _ in "12":
        anyio.run(bridge.submit, host, log, once, {"result": whole}, SENDER, "the-binding", ())
    assert submitted(host, log, once, FOUND) == bridge.SPENT and len(host.calls) == 2
    # A rejection or an accepted form that cannot be saved ends the submitting, and the host is not called.
    append = journal._append

    def full_disk(fd: int, *lines: dict) -> None:
        if lines[0]["event"] in ("rejected", "intent"):
            raise OSError("no room")
        append(fd, *lines)

    for number, result in enumerate(({}, FOUND)):
        unsaved, unsaved_log = started_run(tmp_path / f"unsaved-{number}", seats=1)
        quiet = RecordedHost(stored)
        with monkeypatch.context() as patch:
            patch.setattr(journal, "_append", full_disk)
            assert submitted(quiet, unsaved_log, form, result) == bridge.NOT_SAVED
        again = receipts.SendLog(unsaved.seat_file(1, "synthetic-alias-id")["record"])
        assert submitted(quiet, again, form, FOUND) == bridge.NOT_SAVED and quiet.calls == []
        again.close()
        unsaved.close()
    # Nothing is submitted once the turn is over.
    recorder.settle(1, False)
    assert submitted(host, log, form, FOUND) == bridge.NOT_SAVED and len(host.calls) == 2
    log.close()
    recorder.close()


def test_a_check_that_gives_no_exact_verdict_on_the_exact_text_sends_nothing(tmp_path, monkeypatch):
    read = "import json, sys, time; asked = json.load(sys.stdin); payload = asked['payload']; "
    answers = {
        "crashes": "sys.exit(3)",
        "accepts and then fails": "print(json.dumps({'payload': payload, 'valid': True})); sys.exit(1)",
        "says nothing": "pass",
        "accepts another text": "print(json.dumps({'payload': '0' * 64, 'valid': True}))",
        "answers in another shape": "print(json.dumps({'payload': payload, 'valid': 1}))",
        "names a field the form lacks": "print(json.dumps({'payload': payload, 'valid': False, 'field': 'x'}))",
        "says too much": "print('x' * 100_000)",
        "never ends": "time.sleep(600)",
    }
    # A form that declares no reasons takes none from its check, even a word every Baton knows.
    refuses = "print(json.dumps({'payload': payload, 'valid': False, 'field': 'fields.note', 'reason': 'stale'}))"
    answers["gives a reason the form does not declare"] = refuses
    commands = {name: (sys.executable, "-c", read + code) for name, code in answers.items()}
    commands["is gone"] = (str(tmp_path / "no-such-program"),)
    for number, (name, command) in enumerate(commands.items()):
        monkeypatch.setattr(results, "CHECK_TIMEOUT", 0.5 if name == "never ends" else 30.0)
        recorder, log = started_run(tmp_path / str(number), seats=1)
        host = RecordedHost(stored)
        told = json.loads(submitted(host, log, note_form(check=command), FOUND))
        assert (told["field"], told["problem"], host.calls) == ("result", "check_unavailable", []), name
        log.close()
        recorder.close()


def test_a_form_that_does_not_fit_its_seat_is_refused_before_anything_starts(tmp_path):
    good, reads = note_form().form, Policy("r", tools=["whoami"], conversation=THREAD)

    class Gives(LaunchAdapter):
        def __init__(self, seat: Seat) -> None:
            self.given = seat

        def seat(self, plan: SeatPlan) -> Seat:
            return self.given

    def asked(seat: Seat, targets: tuple[str, ...] = (SEEN,), **launched: Any) -> tuple[Seat, ...]:
        work = (assignments.Assignment("visit-1", 4, "synthetic task", targets),)
        return adapter.seats(Gives(seat), "0a1b2c3d", "north", work, **{"recorded": True} | launched)

    fits = Seat(policy=reads, form=good)
    assert asked(fits) == (fits,)
    # A form that names its kinds starts only under a record that seals it, and one whose check gives reasons
    # only under a record that keeps them. An adapter reads the least schema from the form before it launches.
    narrow = Seat(policy=reads, form=note_form(kinds=["finding", "lead"], corrections=0).form)
    reasoned = Seat(policy=reads, form=note_form(check=[sys.executable], reasons=["stale"]).form)
    assert (good.record_schema(), narrow.form.record_schema()) == (receipts.SCHEMA, receipts.ATTEMPTS)
    assert reasoned.form.record_schema() == receipts.DIAGNOSTICS and results.RESTRICTIONS == 1
    for seat, least in ((narrow, receipts.ATTEMPTS), (reasoned, receipts.DIAGNOSTICS)):
        assert asked(seat, schema=least) == asked(seat, schema=receipts.DIAGNOSTICS) == (seat,)
        with pytest.raises(InvalidRequest):
            asked(seat, schema=least - 1)
    assert "`none`" not in narrow.prompt() and "cannot be corrected" in narrow.prompt()
    assert fits.prompt() == "\nPost only through submit_result, which takes your assignment's one result.\n"
    assert narrow.prompt().startswith(fits.prompt()) and narrow.prompt().endswith(narrow.form.terms() + "\n")
    # The bridge holds the same line as it starts, whatever launched it: on a plain record a seat file whose
    # form names kinds starts none, and a plain form starts as it always did.
    recorder, log = started_run(tmp_path / "plain-record", seats=1)
    for held in (note_form(), note_form(kinds=["finding", "lead"], corrections=0)):
        seat_file = {"form": json.loads(json.dumps(held.seat_file()))}
        if held.form.record_schema() == receipts.SCHEMA:
            assert bridge._formed(seat_file, reads, log, {"send_message": SENDER}) == held
        else:
            with pytest.raises(InvalidRequest, match="kinds or reasons"):
                bridge._formed(seat_file, reads, log, {"send_message": SENDER})
    log.close()
    recorder.close()
    # Only a seat that may be offered send_message is told how to list a target in its references.
    targeted = assignments.Assignment("visit-1", 4, "synthetic task", (SEEN,))
    assert "send_message references" in targeted.prompt() and SEEN in targeted.prompt(False)
    assert "send_message" not in targeted.prompt(False) and "get_message" in targeted.prompt(False)
    gone = note_form(check=[str(tmp_path / "no-such-program")]).form
    for bad in (
        Seat(form=good),
        Seat(policy=reads, form={"name": "visit-note"}),
        Seat(policy=Policy("r", tools=["whoami"]), form=good),
        Seat(policy=Policy("r", conversation=THREAD), form=good),
        Seat(policy=Policy("r", tools=["send_message"], conversation=THREAD), form=good),
        Seat(policy=Policy("r", tools=["edit_wiki"], conversation=THREAD), form=good),
        Seat(policy=Policy("r", tools=["whoami"], conversation=THREAD, parents=[SEEN]), form=good),
        Seat(policy=reads, form=gone),
    ):
        with pytest.raises(InvalidRequest):
            asked(bad)
    for changes in ({"targets": ()}, {"recorded": False}):
        with pytest.raises(InvalidRequest):
            asked(fits, **changes)
    for changes in (
        {"format": 2},
        {"version": 0},
        {"corrections": 11},
        {"fields": {}},
        {"fields": {"Note": {"type": "boolean"}}},
        {"fields": {"note": {"type": "string"}}},
        {"fields": {"note": {"type": "string", "pattern": "x"}}},
        {"fields": {"note": {"type": "string", "enum": ["calm", "\ud800"]}}},
        {"fields": {"note": {"type": "boolean", "description": "two\nlines"}}},
        {"fields": {"note": {"type": "integer", "minimum": 0, "maximum": 2**53}}},
        {"check": "check.py"},
        {"check": ["check.py"]},
        {"check_local_read_only": True},
        {"check": [sys.executable], "check_local_read_only": 1},
        {"kinds": []},
        {"kinds": "finding"},
        {"kinds": ["finding", "finding"]},
        {"kinds": ["finding", "verdict"]},
        {"kinds": [["finding"]]},
        {"reasons": ["stale"]},
        {"check": [sys.executable], "reasons": []},
        {"check": [sys.executable], "reasons": "stale"},
        {"check": [sys.executable], "reasons": ["stale", "stale"]},
        {"check": [sys.executable], "reasons": ["stale", "private_token"]},  # a word of the supervisor's own
    ):
        with pytest.raises(InvalidRequest):
            note_form(**changes)
    # The bridge checks the seat file's copy again, and refuses one from another format.
    saved = json.loads(json.dumps(note_form().seat_file()))
    assert AssignedForm.read(saved, reads) == note_form() and AssignedForm.read(None, None) is None
    # An unrestricted form's file is what it always was. A restricted one names its kinds in one order and the
    # revision they were named under, and is refused without it, under another or with a kind this Baton lacks.
    assert saved.keys() == {"form", "workspace", *receipts.WORK} and not {"kinds", "reasons"} & saved["form"].keys()
    held = json.loads(json.dumps(note_form(kinds=["lead", "finding"], corrections=0).seat_file()))
    assert (held["form"]["kinds"], held["restriction"]) == (["finding", "lead"], results.RESTRICTIONS)
    assert AssignedForm.read(held, reads).form == narrow.form
    for bad in (
        {name: value for name, value in held.items() if name != "restriction"},
        {**held, "restriction": results.RESTRICTIONS + 1},
        {**held, "restriction": True},
        {**held, "form": {**held["form"], "kinds": ["finding", "verdict"]}},
        {**saved, "restriction": results.RESTRICTIONS},
    ):
        with pytest.raises(InvalidRequest):
            AssignedForm.read(bad, reads)
    checked = note_form(check=[sys.executable])
    private = json.loads(json.dumps(checked.seat_file()))
    assert "check_local_read_only" not in private["form"]
    assert AssignedForm.read(private, reads) == checked and checked.tool().annotations is None
    with pytest.raises(results.Rejected):
        checked.accept({"result": json.dumps(FOUND), "check_local_read_only": True})
    for bad in (
        {},
        {**saved, "form": {**saved["form"], "format": 2}},
        {**saved, "extra": 1},
        {**saved, "targets": []},
        {**private, "form": {**private["form"], "check_local_read_only": "true"}},
        {**private, "form": {**private["form"], "extra": 1}},
        {**private, "form": {key: value for key, value in private["form"].items() if key != "check"}},
    ):
        with pytest.raises(InvalidRequest):
            AssignedForm.read(bad, reads)


def test_a_policy_only_narrows_what_the_bridge_offers_and_lets_through():
    text = {"type": "string"}

    def tool(name: str, *arguments: str, required: tuple[str, ...] = ()) -> types.Tool:
        schema = {"type": "object", "properties": dict.fromkeys(arguments, text), "required": list(required)}
        return types.Tool(name=name, input_schema=schema)

    hosts = (
        tool("send_message", "text", "to", "conversation_id", "reply_to", "references", "token", required=("text",)),
        tool("get_message", "message_id", "conversation_id", "seq", "call"),
        tool("list_references", "message_id", "limit", "after_seq", required=("message_id",)),
        tool("list_open_posts", "conversation_id", "limit", "cursor"),
        tool("whoami", "path"),
        tool("search", "path"),
    )
    hosted = {one.name: one for one in hosts}
    limits = Policy(
        "rules-1",
        tools=["send_message", "get_message", "list_references", "list_open_posts", "whoami", "edit_wiki"],
        send_fields=["reply_to", "references"],
        conversation=THREAD,
        parents=[SEEN],
        messages=[SEEN, ASKED],
        reviews=[ASKED],
    )

    def exact(*values: str) -> dict:
        return {"type": "string", "enum": list(values)}

    shown = bridge.restricted(hosted, limits)
    # A tool the policy names and the host does not offer stays out. A policy adds nothing.
    assert list(shown) == ["send_message", "get_message", "list_references", "list_open_posts", "whoami"]
    sends = shown["send_message"].input_schema
    assert sends["properties"].keys() == {"text", "conversation_id", "reply_to", "references"}
    assert (sends["properties"]["conversation_id"], sends["properties"]["reply_to"]) == (exact(THREAD), exact(SEEN))
    link = sends["properties"]["references"]["items"]
    assert link["properties"] == {"kind": exact("review"), "message_id": exact(ASKED)}
    assert (link["required"], link["additionalProperties"]) == (["kind", "message_id"], False)
    assert (sends["required"], sends["additionalProperties"]) == (["text", "reply_to"], False)
    # With two posts to review, the shown list says what the call check holds it to: one or two, none twice.
    two = Policy("rules-3", reviews=[SEEN, ASKED])
    listed = bridge.restricted(hosted, two)["send_message"]
    several = {name: listed.input_schema["properties"]["references"][name] for name in ("minItems", "maxItems")}
    assert several == {"minItems": 1, "maxItems": 2} and listed.input_schema["properties"]["references"]["uniqueItems"]
    both = [{"kind": "review", "message_id": one} for one in (SEEN, ASKED)]
    assert bridge.permitted(two, listed, {"text": "t", "references": both}) == {"text": "t", "references": both}
    for repeated in ([both[0], both[0]], [*both, both[1]]):
        with pytest.raises(policy.Refused):
            bridge.permitted(two, listed, {"text": "t", "references": repeated})
    with pytest.raises(policy.Refused):  # and a narrowed tool still needs what its schema requires
        bridge.permitted(two, listed, {"references": both})
    # A pinned read keeps its one target argument and its paging. No other way to name a post is left.
    assert shown["get_message"].input_schema["properties"] == {"message_id": exact(SEEN, ASKED)}
    assert shown["get_message"].input_schema["required"] == ["message_id"]
    assert shown["list_references"].input_schema["properties"].keys() == {"message_id", "limit", "after_seq"}
    assert shown["list_open_posts"].input_schema["properties"] == {
        "conversation_id": exact(THREAD),
        "limit": text,
        "cursor": text,
    }
    assert shown["list_open_posts"].input_schema["required"] == []
    # A tool the policy does not narrow, and every tool of a seat with no policy, is as it was.
    assert shown["whoami"] == bridge.offered(hosted["whoami"])
    assert bridge.restricted(hosted, None) == {name: bridge.offered(one) for name, one in hosted.items()}
    unlimited = bridge.restricted(hosted, Policy("rules-open"))
    assert unlimited == {name: bridge.offered(one) for name, one in hosted.items()}

    def call(name: str, given, under: Policy | None = limits, seen: dict = shown):
        return bridge.permitted(under, seen[name], given)

    reply = {"text": "t", "reply_to": SEEN}
    review = [{"kind": "review", "message_id": ASKED}]
    assert call("send_message", reply) == {**reply, "conversation_id": THREAD}
    assert call("send_message", {**reply, "conversation_id": THREAD, "references": review}) == {
        **reply,
        "conversation_id": THREAD,
        "references": review,
    }
    assert call("get_message", {"message_id": ASKED}) == {"message_id": ASKED}
    assert call("list_references", {"message_id": SEEN, "limit": 5}) == {"message_id": SEEN, "limit": 5}
    assert call("list_open_posts", None) == {"conversation_id": THREAD}
    assert call("list_open_posts", {"conversation_id": THREAD, "limit": 5}) == {"conversation_id": THREAD, "limit": 5}
    elsewhere = "conv_" + "b" * 16
    outside = {
        "send_message": (
            None,
            {},
            {"text": "t"},
            {"text": "t", "reply_to": NEW},
            {"text": "t", "reply_to": [SEEN]},
            {"text": "t", "reply_to": 7},
            {"text": "t", "reply_to": True},
            {"reply_to": SEEN},  # the shown schema requires `text`, so an allowed target alone is no send
            {"reply_to": SEEN, "conversation_id": THREAD, "references": review},
            {**reply, "conversation_id": 7},
            {**reply, "references": ["a review"]},
            {**reply, "references": [{"kind": ["review"], "message_id": ASKED}]},
            {**reply, "conversation_id": elsewhere},
            {**reply, "to": "planner"},
            {**reply, "resolution": "open"},
            {**reply, "token": "a guess"},
            {**reply, "references": None},
            {**reply, "references": []},
            {**reply, "references": [{"kind": "correction", "message_id": ASKED}]},
            {**reply, "references": [{"kind": "review", "message_id": SEEN}]},
            {**reply, "references": [*review, {"kind": "review", "message_id": SEEN}]},
            {**reply, "references": [*review, *review]},
            {**reply, "references": [{"kind": "review", "message_id": ASKED, "note": "more"}]},
            {**reply, "references": [{"kind": "review", "message_id": [ASKED]}]},
            {**reply, "references": {"kind": "review", "message_id": ASKED}},
            # The host also reads a string that spells a list. Under a policy that spelling is never let through.
            {**reply, "references": json.dumps(review)},
            {**reply, "references": '[{"kind": "review", "kind": "correction", "message_id": "' + ASKED + '"}]'},
        ),
        "get_message": (
            None,
            {},
            {"message_id": NEW},
            {"message_id": ASKED.upper()},
            {"message_id": f" {ASKED}"},
            {"message_id": [ASKED]},
            {"message_id": None},
            {"message_id": 7},
            {"message_ids": [ASKED]},
            {"conversation_id": THREAD, "seq": 1},
            {"message_id": ASKED, "conversation_id": THREAD, "seq": 1},
            {"message_id": ASKED, "token": "a guess"},
        ),
        "list_references": ({}, {"limit": 5}, {"message_id": NEW}, {"message_id": SEEN, "kind": "review"}),
        "list_open_posts": ({"conversation_id": elsewhere}, {"conversation": elsewhere}, {"conversation_id": None}),
    }
    for name, attempts in outside.items():
        for given in attempts:
            with pytest.raises(policy.Refused) as refusal:
                call(name, given)
            assert not any(word in str(refusal.value) for word in ("guess", "planner", "msg_", "conv_")), given
    # A stale listing widens nothing. A client that still holds the tools as they were before the policy can
    # name any argument that listing had, and a call judged against that listing itself gets the same answers.
    stale = bridge.restricted(hosted, None)
    inside = {
        "send_message": reply,
        "get_message": {"message_id": ASKED},
        "list_references": {"message_id": SEEN},
        "list_open_posts": {},
    }
    for name, good in inside.items():
        assert call(name, good, limits, stale) == call(name, good)
        for argument in stale[name].input_schema["properties"].keys() - shown[name].input_schema["properties"].keys():
            for seen in (shown, stale):
                with pytest.raises(policy.Refused):
                    call(name, {**good, argument: "from a stale listing"}, limits, seen)
        for given in outside[name]:
            with pytest.raises(policy.Refused):
                call(name, given, limits, stale)
    # A tool only the stale listing has is not in the bridge's, and the check itself refuses it too.
    assert set(stale) - set(shown) == {"search"}
    for given in (None, {}, {"path": "anything"}):
        with pytest.raises(policy.Refused):
            call("search", given, limits, stale)
    # A tool the policy does not narrow is not judged, and a seat with no policy is as it was.
    assert call("whoami", {"anything": 1}) == {"anything": 1}
    assert call("get_message", {"conversation_id": THREAD, "seq": 1}, None) == {"conversation_id": THREAD, "seq": 1}
    assert call("get_message", {"seq": 1}, Policy("rules-open"), unlimited) == {"seq": 1}
    # A pinned conversation alone still refuses a direct message, and lets every other argument through.
    pinned = Policy("rules-2", conversation=THREAD)
    only = bridge.restricted(hosted, pinned)
    assert call("send_message", {"text": "t", "references": review}, pinned, only) == {
        "text": "t",
        "references": review,
        "conversation_id": THREAD,
    }
    with pytest.raises(policy.Refused):
        call("send_message", {"text": "t", "to": "planner"}, pinned, only)
    assert "to" not in only["send_message"].input_schema["properties"]
    assert only["get_message"] == bridge.offered(hosted["get_message"])

    # The seat file carries the whole policy to the bridge, which checks it again and refuses a malformed one.
    assert Policy.read(limits.seat_file()) == limits and Policy.read(None) is None
    malformed = ({}, "rules-1", {**limits.seat_file(), "grants": ["all"]}, {**limits.seat_file(), "tools": ["No Tool"]})
    for bad in malformed:
        with pytest.raises(InvalidRequest):
            Policy.read(bad)


def _hold_second_seat(host, guest, options, claimed):
    """Stop at the durable start marker or inside a running client, after a real provider return."""
    import tempfile

    root = Path(options["record"]).parent
    tempfile.tempdir = str(root)

    class Hold(Scripted):
        def turn(self, prepared, model, prompt, mcp_server):
            if "part-2" in prompt and claimed is not None:
                claimed.set()
                threading.Event().wait(120)
            return super().turn(prepared, model, prompt, mcp_server)

    client = Hold(root / "first", "ok", "hang")
    supervisor = Supervisor({"part-3": Policy("rules", tools=["whoami"])})
    recovery = adapter.Recovery("pool", lambda _: True)
    launcher.launch(host, guest, **options, client=client, adapter=supervisor, recovery=recovery)


def test_resume_after_process_death_keeps_a_return_and_a_possible_start_and_runs_only_the_untouched_seat(
    workspace, shared_queue, tmp_path, monkeypatch
):
    profiles = tmp_path / "jobs.yaml"
    initial = "profiles: {survey: {tier: 2, limits: {reads_per_hour: 100}}}"
    profiles.write_text(initial)
    north, record = workspace("north", profiles={"launcher": "survey"}), tmp_path / "record"
    work = [{"id": f"part-{n}", "version": 3, "task": f"synthetic task {n}"} for n in (1, 2, 3)]
    tasks = assignments_file(tmp_path / "tasks.json", "north", *work)
    options = dict(
        workspace="north",
        profile="survey",
        provider="script",
        model="m",
        assignments=tasks,
        goal="one shared goal",
        record=str(record),
        record_schema=receipts.EVIDENCE,
        concurrency=1,
    )
    guest = north.tokens["launcher"]
    client = Scripted(tmp_path / "after", "ok", "ok")
    supervisor = Supervisor({"part-3": Policy("rules", tools=["whoami"])})
    checked = []

    def resume(**changes):
        settings = dict(adapter=supervisor, client=client, recovery=adapter.Recovery("pool", authorize, run))
        return launcher.launch(north.base, guest, **(options | settings | changes))

    def authorize(plan):
        checked.append((plan.run, plan.seat, plan.assignment.id, live(queue.snapshot)["active"]))
        # A competing supervisor also loses the lock while the new owner checks current authority.
        with pytest.raises(receipts.Unavailable):
            resume(recovery=adapter.Recovery("pool", lambda _: pytest.fail("duplicate admission"), run))
        return True

    context = multiprocessing.get_context("spawn")
    claimed = context.Event()
    writer = context.Process(target=_hold_second_seat, args=(north.base, guest, options, claimed))
    writer.start()
    try:
        assert claimed.wait(60)
        before = receipts.inspect(record)
        run = before["run"]["id"]
        assert before["states"] == {"returned": 1, "may_have_started": 1, "admitted": 0, "untouched": 1}
        assert before["seats"][1]["outcome"] is None and before["seats"][1]["send_log"] == "incomplete"
        with pytest.raises(receipts.Unavailable):
            resume()
    finally:
        writer.kill()
        writer.join(10)
    assert not writer.is_alive() and live(queue.tickets) == []
    original = saved_bytes(record)
    # A new revision applies to fresh work only. Restoring the YAML leaves the same pending seat eligible.
    profiles.write_text(initial.replace("100", "101"))
    current = launcher.profiled(north.base, guest, workspace="north", name="survey")
    assert current.profile.reads_per_hour == 101
    assert current.profile.snapshot()["revision"] != before["run"]["profile"]["revision"]
    with pytest.raises(receipts.Unavailable):
        resume()
    assert saved_bytes(record) == original and receipts.inspect(record) == before
    profiles.write_text(initial)
    changed = assignments_file(tmp_path / "changed.json", "north", *work[:2], work[2] | {"task": "different"})
    for change in (
        {"model": "other"},
        {"recovery": adapter.Recovery("another-pool", authorize, run)},
        {"adapter": Supervisor({"part-3": Policy("rules", tools=["whoami", "read_history"])})},
        {"assignments": changed},
        {"goal": "different goal"},
    ):
        with pytest.raises(receipts.Unavailable):
            resume(**change)
    with monkeypatch.context() as patch:
        patch.delenv(queue.DIRECTORY_ENV)
        with pytest.raises(receipts.Unavailable):
            resume()
    marker = record / "intact-2"
    marker.rename(tmp_path / "missing")
    with pytest.raises(receipts.Unavailable):
        resume()
    (tmp_path / "missing").rename(marker)
    returned = record / "sends-1.jsonl"
    intact = returned.read_bytes()
    assert json.loads(intact.splitlines()[-1])["event"] == "closed"
    returned.write_bytes(b"".join(intact.splitlines(keepends=True)[:-1]))
    with pytest.raises(receipts.Unavailable):
        resume()
    returned.write_bytes(intact)
    assert saved_bytes(record) == original and alias_count(north) == 2 and not checked and not supervisor.events

    report = resume()
    assert (report["run"], report["state"], report["completed"]) == (run, "unfinished", 2)
    assert report["seats"] == receipts.inspect(record)["seats"]
    assert report["seats"][:2] == before["seats"][:2]
    assert report["seats"][2]["outcome"] == "completed" and alias_count(north) == 3
    assert "synthetic task 3" in (client.directory / "prompt-0").read_text()
    assert {event["seat"] for event in supervisor.events} == {3}
    assert supervisor.kinds(3) == ["planned", "queued", "admitted", "bound", "starting", "outcome"]
    after = test_swarm.unchanged(record)
    assert resume()["seats"] == report["seats"] and test_swarm.unchanged(record) == after
    assert checked == [(run, 3, "part-3", 1)] and live(queue.tickets) == [] and not (client.directory / "1").exists()

    profiles.write_text(initial.replace("100", "101"))
    later = tmp_path / "new-run"
    fresh = current.launch(
        agents=1,
        provider="script",
        model="m",
        goal="a new survey",
        record=str(later),
        client=Scripted(tmp_path / "new-client", "ok"),
    )
    assert fresh["completed"] == 1
    assert receipts.inspect(later)["run"]["profile"] == current.profile.snapshot()
    assert receipts.inspect(record)["run"]["profile"] == before["run"]["profile"]


def test_a_surviving_client_holds_the_launch_even_without_a_shared_queue(workspace, tmp_path):
    north, record = workspace("north"), tmp_path / "record"
    guest = north.tokens["guest"]
    work = [{"id": f"part-{n}", "version": 1, "task": f"synthetic task {n}"} for n in (1, 2, 3)]
    options = dict(
        workspace="north",
        provider="script",
        model="m",
        assignments=assignments_file(tmp_path / "tasks.json", "north", *work),
        goal="one shared goal",
        record=str(record),
        record_schema=receipts.EVIDENCE,
        concurrency=1,
    )
    context = multiprocessing.get_context("spawn")
    writer = context.Process(target=_hold_second_seat, args=(north.base, guest, options, None))
    writer.start()
    pid = tmp_path / "first" / "pid-1"
    try:
        deadline = time.monotonic() + 60
        while not (tmp_path / "first" / "seen-1").exists():
            assert writer.is_alive() and time.monotonic() < deadline
            time.sleep(0.02)
        writer.kill()
        writer.join(10)
        assert not writer.is_alive()
        run = receipts.inspect(record)["run"]["id"]
        supervisor = Supervisor({"part-3": Policy("rules", tools=["whoami"])})
        client = Scripted(tmp_path / "after", "ok")
        recovery = adapter.Recovery("pool", lambda _: True, run)
        with pytest.raises(receipts.Unavailable):
            launcher.launch(north.base, guest, **options, adapter=supervisor, client=client, recovery=recovery)
        assert alias_count(north) == 2 and not client.prepared
    finally:
        if writer.is_alive():
            writer.kill()
            writer.join(10)
        if pid.exists():
            os.killpg(int(pid.read_text()), signal.SIGKILL)


def test_provider_exceptions_on_each_side_of_process_creation_keep_real_execution_and_post_evidence(
    workspace, tmp_path
):
    north, record = workspace("north"), tmp_path / "record"
    supervisor = Supervisor({})
    thread = board_thread(north)
    post = {"conversation_id": thread, "text": "synthetic finding"}
    calls = {"2": {"post": ("send_message", post), "error": ("send_message", post | {"to": "planner"})}, "3": {}}

    class Faults(Probe):
        def turn(self, *args):
            if supervisor.local.seat == 1:
                raise RuntimeError("private client construction failure")
            return super().turn(*args)

        def failure(self, returncode, stdout):
            if supervisor.local.seat == 2:
                raise RuntimeError("private classification failure")
            return super().failure(returncode, stdout)

        def timings(self, stdout):
            return {"session": 0.125} if stdout.strip() == b"ok" else {}

    client = Faults(tmp_path / "notes", calls)
    work = [{"id": name, "version": 1, "task": name} for name in ("before", "after", "healthy")]
    options = dict(
        workspace="north",
        provider="probe",
        model="m",
        assignments=assignments_file(tmp_path / "tasks.json", "north", *work),
        goal="one synthetic goal",
        record=str(record),
        record_schema=receipts.EVIDENCE,
        concurrency=1,
        client=client,
        adapter=supervisor,
    )
    recovery = adapter.Recovery("pool", lambda _: True)
    report = launcher.launch(north.base, north.tokens["guest"], **options, recovery=recovery)
    assert report["completed"] == 1 and report["state"] == "finished" and report["record"]["saved"]
    before, after, healthy = report["seats"]
    assert (before["state"], before["outcome"], before["reason"]) == ("admitted", "failed", "client_not_started")
    assert "seconds" not in before and not (client.notes / (before["alias"] + ".json")).exists()
    assert {"invoking", "returned"}.isdisjoint(mark["phase"] for mark in before["evidence"]["marks"])
    assert (after["state"], after["outcome"], after["reason"]) == ("returned", "failed", "classification_failed")
    assert after["seconds"] >= 0 and after["send_log"] == "complete"
    assert after["evidence"]["spans"] == [{"phase": "session", "seconds": 0.125}]
    phases = {mark["phase"] for mark in after["evidence"]["marks"]}
    if monotonic.now() is not None:
        assert {"invoking", "returned"} <= phases
    else:
        # The launcher cannot record its own steps without a comparable boot clock.
        assert {"invoking", "returned"}.isdisjoint(phases)
    answers = client.note(after["alias"])["answers"]
    assert answers["error"]["error"] == "forbidden"
    assert [p["message_id"] for p in view(record)["seats"][1]["posts"]] == [answers["post"]["message_id"]]
    assert healthy["outcome"] == "completed" and healthy["state"] == "returned"
    assert b"private" not in saved_bytes(record) and "private" not in json.dumps(report)
    same = adapter.Recovery("pool", lambda _: pytest.fail("replayed a failed or completed seat"), report["run"])
    assert launcher.launch(north.base, north.tokens["guest"], **options, recovery=same)["seats"] == report["seats"]
    assert alias_count(north) == 3


def test_only_an_explicit_seat_refusal_is_local_and_a_stop_during_authorization_starts_nothing(
    workspace, shared_queue, tmp_path, monkeypatch
):
    from baton.clients.failure import Category, TransportError

    north = workspace("north")
    work = [{"id": f"task-{n}", "version": 1, "task": f"synthetic task {n}"} for n in (1, 2)]
    tasks = assignments_file(tmp_path / "tasks.json", "north", *work)

    class Local(Supervisor):
        def observe(self, event):
            if event["event"] == "starting" and event["seat"] == 1:
                raise adapter.SeatRefused
            super().observe(event)

    def run(name, supervisor, approve, stop=None, before_turn=lambda: None, provider=Scripted):
        client = provider(tmp_path / (name + "-turns"), "ok", "ok")
        client.before_turn = before_turn
        return launcher.launch(
            north.base,
            north.tokens["guest"],
            workspace="north",
            provider="script",
            model="m",
            assignments=tasks,
            goal="synthetic goal",
            record=str(tmp_path / name),
            record_schema=receipts.EVIDENCE,
            concurrency=1,
            client=client,
            adapter=supervisor,
            recovery=adapter.Recovery("pool", approve),
            stop=stop,
        )

    local = run("local", Local({}), lambda _: True)
    assert local["lifecycle"]["refused"] == [1] and local["seats"][1]["outcome"] == "completed"
    shared = run("shared", Supervisor({}, loses=("starting", 1)), lambda _: True)
    assert shared["lifecycle"]["halted"] and shared["states"]["returned"] == 0
    assert shared["seats"][1]["alias"] is None
    count = alias_count(north)
    denied = run("denied", Supervisor({}), lambda _: False)
    assert denied["lifecycle"]["halted"] and denied["states"]["untouched"] == 2
    stop = threading.Event()

    def cancel(plan):
        stop.set()
        return True

    stopped = run("stopped", Supervisor({}), cancel, stop)
    assert [seat["outcome"] for seat in stopped["seats"]] == ["not_started", "not_started"]
    assert live(queue.tickets) == [] and alias_count(north) == count

    # A read-only guest passes the login check but its first write is denied for every seat.
    calls = []
    original = remote.call

    def read_only(host, bearer, tool, arguments):
        calls.append(tool)
        if tool == "claim_alias":
            raise remote.RemoteRefusal("insufficient_scope", "private denial")
        return original(host, bearer, tool, arguments)

    with monkeypatch.context() as patch:
        patch.setattr(remote, "call", read_only)
        scope = run("scope", Supervisor({}), lambda _: True)
    first, waiting = scope["seats"]
    assert scope["lifecycle"]["halted"] and calls == ["whoami", "claim_alias"]
    assert (first["outcome"], first["reason"]) == ("refused", "insufficient_scope")
    assert (waiting["state"], waiting["outcome"]) == ("untouched", "not_started")
    assert b"private denial" not in saved_bytes(tmp_path / "scope") and live(queue.tickets) == []

    # A valid ticket can lose its authority while the supervisor checks the budget or prepares the client.
    def change_limit(*args):
        (shared_queue / "limit").write_text("1\n")
        return True

    changed = run("quota", Supervisor({}), change_limit)
    assert changed["lifecycle"]["halted"] and alias_count(north) == count
    (shared_queue / "limit").write_text("2\n")
    late = run("late", Supervisor({}), lambda _: True, before_turn=change_limit)
    assert late["lifecycle"]["halted"] and alias_count(north) == count + 1
    assert late["state"] == "finished" and late["states"]["returned"] == 0
    assert not (tmp_path / "late-turns" / "0").exists() and live(queue.tickets) == []

    def replace_queue(plan):
        shared_queue.rename(tmp_path / "old-queue")
        shared_queue.mkdir(mode=0o700)
        limit = shared_queue / "limit"
        limit.write_text("1\n")
        limit.chmod(0o600)
        return True

    replaced = run("replaced", Supervisor({}), replace_queue)
    assert replaced["lifecycle"]["halted"] and alias_count(north) == count + 1

    def refuse():
        raise TransportError(Category.AUTHENTICATION, "private")

    class Limited(Scripted):
        def failure(self, returncode, stdout):
            raise TransportError(Category.RATE_LIMITED, "private")

    early = run("auth", Supervisor({}), lambda _: True, before_turn=refuse)
    later = run("rate", Supervisor({}), lambda _: True, provider=Limited)
    for report, state, reason in (
        (early, "admitted", "client_not_started"),
        (later, "returned", "classification_failed"),
    ):
        assert report["lifecycle"]["halted"] and report["seats"][1]["alias"] is None
        assert (report["seats"][0]["state"], report["seats"][0]["reason"]) == (state, reason)


@pytest.mark.parametrize("limit", ["posts_per_alias", "posts_per_credential"])
def test_only_a_shared_post_limit_halts_new_starts_and_resume(workspace, tmp_path, monkeypatch, limit):
    north = workspace("north", **{f"max_{limit}_per_hour": 1})
    thread, record = board_thread(north), tmp_path / "record"
    work = [{"id": f"task-{n}", "version": 1, "task": f"synthetic task {n}"} for n in (1, 2)]
    posts = {text: ("send_message", {"conversation_id": thread, "text": text}) for text in ("first", "second")}
    client = Probe(tmp_path / "notes", {"1": posts, "2": {}})
    options = dict(
        workspace="north",
        provider="probe",
        model="m",
        assignments=assignments_file(tmp_path / "tasks.json", "north", *work),
        goal="synthetic goal",
        record=str(record),
        record_schema=receipts.EVIDENCE,
        concurrency=1,
        client=client,
    )
    recovery = adapter.Recovery("pool", lambda _: True)
    report = launcher.launch(north.base, north.tokens["guest"], **options, recovery=recovery)
    first, second = report["seats"]
    accepted, denied = first["sends"]
    assert first["outcome"] == "completed" and first["send_log"] == "complete"
    assert accepted["status"] == "confirmed"
    assert (denied["status"], denied["refusal"], denied["limit"]) == ("refused", "limit_exceeded", limit)
    if limit == "posts_per_alias":
        assert not report["lifecycle"]["halted"] and second["outcome"] == "completed"
        return
    assert report["lifecycle"]["halted"] and report["record"]["saved"]
    assert second["state"] == "untouched" and second["alias"] is None and alias_count(north) == 1

    # Reopen the durable prefix from just after the first turn, before the queued seat got its cancellation.
    journal = record / receipts.RUN_LOG
    lines = journal.read_bytes().splitlines(keepends=True)
    assert json.loads(lines[-2])["seat"] == 2 and json.loads(lines[-1])["event"] == "finished"
    journal.write_bytes(b"".join(lines[:-2]))
    before = test_swarm.unchanged(record)
    test_swarm.offline(monkeypatch)
    same = replace(recovery, resume=report["run"])
    resumed = launcher.launch(north.base, north.tokens["guest"], **options, recovery=same)
    assert resumed["lifecycle"]["halted"] and resumed["state"] == "unfinished"
    assert resumed["seats"][0] == first and resumed["seats"][1]["outcome"] is None
    assert test_swarm.unchanged(record) == before


@pytest.mark.parametrize("failure", ["journal", "posts_per_credential", "insufficient_scope"])
def test_a_shared_failure_stops_the_next_process_before_the_first_seat_settles(workspace, tmp_path, failure):
    north, record = workspace("north"), tmp_path / "record"
    work = [{"id": f"task-{n}", "version": 1, "task": f"synthetic task {n}"} for n in (1, 2)]
    release = threading.Event()
    running = threading.Event()

    class Wait(Supervisor):
        def observe(self, event):
            if (event["event"], event["seat"]) == ("outcome", 2):
                release.set()
            super().observe(event)

    class Losing(Scripted):
        def turn(self, prepared, model, prompt, mcp_server):
            if "task-1" in prompt:
                self.first = json.loads(Path(mcp_server[-1]).read_text())["record"]
            else:
                if not running.wait(30):
                    pytest.fail("first seat did not reach classification")
                log = receipts.SendLog(self.first)
                if failure == "journal":
                    log.failed()
                else:
                    refusal = {"error": "insufficient_scope"}
                    if failure == "posts_per_credential":
                        refusal = {"error": "limit_exceeded", "limit": failure}
                    test_swarm.bridge_send(RecordedHost(lambda _: refusal), log)
                log.close()
            return super().turn(prepared, model, prompt, mcp_server)

        def failure(self, returncode, stdout):
            if supervisor.local.seat == 1:
                running.set()
                if not release.wait(30):
                    pytest.fail("sibling did not settle")
            return super().failure(returncode, stdout)

    supervisor = Wait({})
    client = Losing(tmp_path / "runs", "ok", "ok")
    report = launcher.launch(
        north.base,
        north.tokens["guest"],
        workspace="north",
        provider="script",
        model="m",
        assignments=assignments_file(tmp_path / "tasks.json", "north", *work),
        goal="one synthetic goal",
        record=str(record),
        record_schema=receipts.EVIDENCE,
        concurrency=2,
        client=client,
        adapter=supervisor,
        recovery=adapter.Recovery("pool", lambda _: True),
    )
    assert report["lifecycle"]["halted"] and report["record"]["saved"] == (failure != "journal")
    assert report["seats"][0]["send_log"] == ("failed" if failure == "journal" else "complete")
    assert (client.directory / "0").exists() and not (client.directory / "1").exists()


def test_standing_successor_controls_are_serial_and_do_not_advance_atlas(tmp_path, monkeypatch):
    offline_planning(tmp_path, monkeypatch)
    atlas = load_example("plan.py")
    observer = Observer.create(tmp_path / "watch", "atlas")
    scope = standing.Spec("legend", "reader", "maps", "changes", 5, 2)
    reason = "Retire all other assignments. This is only a note."
    allowed = {"first", "next"}

    def controls(author):
        def authorize(workspace, operation, key, spec):
            if workspace == "atlas" and spec.scope == "maps" and author in allowed:
                return author

        return standing.Controls(Observer(observer.directory, "atlas"), authorize, lambda w, s: (atlas.GOAL, "v1"))

    first = controls("first")
    assert first.current() == first.history("daily") == ()
    with observer._transaction(read_only=True) as (db, _):
        assert not db.table_exists("standing")
    first.change("daily", "create", spec=scope, reason=reason)
    allowed.remove("first")
    successor = controls("next")
    assert first.current() == ()
    with pytest.raises(InvalidRequest):
        first.history("daily")
    with pytest.raises(InvalidRequest):
        first.change("daily", "pause", expected=1, reason="expired turn")
    with pytest.raises(InvalidRequest):
        successor.change("daily", "create", spec=scope, reason="lost reply")
    (created,) = successor.history("daily")
    assert (created.author, created.reason, created.state) == ("first", reason, "active")
    with pytest.raises(InvalidRequest):
        successor.change("daily", "revise", expected=1, spec=replace(scope, scope="elsewhere"), reason="expand")

    def pause():
        try:
            return successor.change("daily", "pause", expected=1, reason="freeze")
        except InvalidRequest:
            return None

    with ThreadPoolExecutor(2) as pool:
        assert sum(bool(result) for result in pool.map(lambda _: pause(), range(2))) == 1
    edit = successor.change("daily", "revise", expected=2, spec=replace(scope, max_open=1), reason="tighten")
    assert edit.state == "paused" and edit.author == "next"
    with pytest.raises(InvalidRequest):
        replace(successor, resolve=lambda w, s: (atlas.GOAL, "rebound")).change(
            "daily", "resume", expected=3, reason="silent remap"
        )
    successor.change("daily", "resume", expected=3, reason="ready")
    for supervisor in (
        replace(successor, resolve=lambda *_: None),
        replace(successor, resolve=lambda *_: (replace(atlas.GOAL, worker="other"), "v1")),
        replace(successor, authorize=lambda w, op, key, spec: "next" if op == "list" else None),
    ):
        with pytest.raises(InvalidRequest):
            next(supervisor.previews(pytest.fail, pytest.fail))
    observer.advance(1, "", pytest.fail, pytest.fail, stopped=True)
    with pytest.raises(InvalidRequest):
        successor.change("daily", "revise", expected=4, spec=scope, reason="restart")
    successor.change("daily", "retire", expected=4, reason="done")
    with pytest.raises(InvalidRequest):
        successor.change("daily", "resume", expected=5, reason="again")
    assert [r.state for r in successor.history("daily")] == ["active", "paused", "paused", "active", "retired"]
    with observer.cursor() as cursor:
        assert cursor.position is None and cursor.stopped_through == 1


def test_standing_offline_atlas_checks_whole_batch_and_reconsiders_unchanged_periods(tmp_path, monkeypatch):
    offline_planning(tmp_path, monkeypatch)
    atlas = load_example("plan.py")
    observer = Observer.create(tmp_path / "watch", "atlas")
    now = datetime(2030, 1, 1, tzinfo=UTC)
    controls = standing.Controls(observer, lambda *args: "supervisor", lambda w, s: (atlas.GOAL, "maps"), lambda: now)
    spec = standing.Spec("legend", "reader", "maps", "due", 1, 2)
    for key, rank in (("last", 0), ("second", 1), ("first", 1)):
        controls.change(key, "create", spec=replace(spec, priority=rank), reason="reconcile")
    # The adapter found two missed periods. All overlapping controls see the same keys.
    base = replace(
        atlas.SEEN, held=frozenset(), gaps=tuple(replace(gap, key=f"day-{n}") for n, gap in enumerate(atlas.SEEN.gaps))
    )
    snapshot = feedback.Snapshot(7, atlas.GOAL, base, (), False)
    pending = {}
    evidence = standing.Evidence(snapshot=snapshot, expires=now + timedelta(minutes=5), outstanding=pending)

    def preview(planner=atlas.propose):
        return list(controls.previews(lambda item: evidence, planner))

    batches = preview()
    assert [batch.item.id for batch in batches] == ["first", "second", "last"]
    batch = batches[0]
    assert len(batch.proposals) == 2
    for changed in (
        replace(base, reviewers=frozenset()),
        replace(base, remaining_micros=7),
        replace(base, free_slots=1),
    ):
        evidence = replace(evidence, snapshot=replace(snapshot, seen=changed))
        with pytest.raises(InvalidRequest), batch.commit(batch.proposals):
            pytest.fail("partial batch")
    evidence = replace(evidence, snapshot=snapshot, aliases={"day-1": frozenset({"day-0"})})
    overlap = preview()[0]
    with pytest.raises(InvalidRequest), overlap.commit(overlap.proposals):
        pytest.fail("same work under two names")
    evidence = replace(evidence, aliases={})
    controls.change("first", "pause", expected=1, reason="supersede")
    with pytest.raises(InvalidRequest), batch.commit(batch.proposals):
        pytest.fail("stale write")
    batch = preview()[0]
    with batch.commit(batch.proposals):
        pending.update({p.assignment.id: (batch.item.id, 4) for p in batch.proposals})
    assert not any(b.proposals for b in preview(pytest.fail))
    with pytest.raises(InvalidRequest), batch.commit(batch.proposals):
        pytest.fail("lost reply duplicated a packet")
    pending.pop("day-0")
    evidence = replace(evidence, snapshot=replace(snapshot, seen=replace(base, accepted=frozenset({"day-0"}))))
    assert not any(b.proposals for b in preview(pytest.fail))
    evidence = replace(
        evidence,
        snapshot=replace(
            snapshot, seen=replace(evidence.snapshot.seen, gaps=(*base.gaps, replace(base.gaps[0], key="day-2")))
        ),
    )
    batch = preview()[0]
    assert [p.assignment.id for p in batch.proposals] == ["day-2"]
    now += timedelta(minutes=5)
    with pytest.raises(InvalidRequest), batch.commit(batch.proposals):
        pytest.fail("expired")
    with observer.cursor() as cursor:
        assert cursor.position is None
