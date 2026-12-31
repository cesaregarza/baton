"""One reviewed assignment, using the real pipeline, queue, launcher and recovery records."""

import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
import test_swarm
import test_swarm_adapter
import test_swarm_rollout

from baton import remote
from baton.clients import native
from baton.config.profiles import Profile
from baton.database import StoreBusy
from baton.database.files import open_private
from baton.errors import InvalidRequest
from baton.swarm import (
    dispatch,
    execution,
    feedback,
    launcher,
    planning,
    progress,
    queue,
    receipts,
    reservation,
    standing,
)
from baton.swarm.observer import Cursor, Observer
from baton.swarm.pipeline import Pipeline, PrivateOutput, Stage
from baton.swarm.policy import Policy
from baton.swarm.providers import Turn
from baton.swarm.queue import reserve

workspace = test_swarm.workspace
shared_queue = test_swarm.shared_queue
isolate_queue = test_swarm.isolate_queue
host = test_swarm_rollout.host
NOW = datetime(2030, 1, 1, tzinfo=UTC)
DEMO = test_swarm_adapter.load_example("plan.py")


def vacancy(pipeline, key="north", *, aliases=frozenset(), revision=1):
    goal = replace(
        DEMO.GOAL,
        workspace=pipeline.workspace,
        worker="reader",
        reviewer="recruiter",
        objective="Track fictional vacancies.",
        instruction="Check the closing date.",
        policy=Policy("packet-v2", tools=(), conversation="conv_f1"),
    )
    seen = replace(
        DEMO.SEEN,
        workspace=goal.workspace,
        revision=revision,
        reviewers=frozenset({"recruiter"}),
        gaps=(planning.Gap(key, (), (), "read"), planning.Gap("spare", (), (), "read")),
        held=frozenset(),
    )
    records = [item.dump() for item in DEMO.propose(goal, seen)]
    first, other = planning.dry_run(goal, seen, records)
    assert first.reason == other.reason == "eligible" and first.proposal.assignment.id == key
    return dispatch.Selection(
        goal=goal,
        seen=seen,
        proposal=first.proposal,
        aliases=aliases,
        stage=Stage(pipeline, "extract", "reader-v1", {key: ("private:vacancy",)}),
        expires=NOW + timedelta(minutes=5),
        brief="Synthetic archivist opening, closes Friday.",
    )


@pytest.fixture
def job(tmp_path, shared_queue):
    store = tmp_path / "records"
    store.mkdir(mode=0o700)
    pipeline = Pipeline.create(tmp_path / "jobs", "north", "jobs")
    pipeline.intake("listing", "private:vacancy", protected=True)
    return dict(
        store=store,
        account="test-pool",
        provider="script",
        model="old",
        client=test_swarm_rollout.Client(),
        stop=threading.Event(),
        now=lambda: NOW,
        select=lambda: vacancy(pipeline),
        authorize=lambda request: True,
    )


def offer(options, **changes):
    return dispatch.one(test_swarm_rollout.HOST, test_swarm_rollout.LOGIN, **(options | changes))


def test_dispatch_of_a_private_vacancy_and_an_assigned_map_post_uses_the_same_key_in_two_workspaces(
    job, tmp_path, workspace
):
    atlas, jobs = workspace("atlas"), workspace("north")
    thread = test_swarm.board_thread(atlas)
    source = test_swarm.as_role(
        atlas, "planner", "send_message", conversation_id=thread, text="Fictional map legend, triangle means summit."
    )["message_id"]
    maps = Pipeline.create(tmp_path / "maps", "atlas", "symbols")
    maps.intake("legend", source)
    goal = replace(DEMO.GOAL, policy=Policy("atlas-v3", tools=("whoami", "get_message"), conversation=thread))
    seen = replace(DEMO.SEEN, gaps=(planning.Gap("north", (source,), (), "read"),))
    map_work = dispatch.Selection(
        goal=goal,
        seen=seen,
        proposal=next(DEMO.propose(goal, seen)),
        stage=Stage(maps, "read", "atlas-v1"),
        expires=NOW + timedelta(hours=1),
    )
    probe = test_swarm_adapter.Probe(tmp_path / "notes", {"1": {"legend": ("get_message", {"message_id": source})}})
    reader = test_swarm.Scripted(tmp_path / "reader", "ok")
    listing = job["select"]()
    for local, choice, client in [(atlas, map_work, probe), (jobs, listing, reader)]:
        checks = []

        def grant(request, log=checks):
            log.append((request, queue.tickets()))
            return True

        def select(current=choice):
            return current

        run = dispatch.one(
            local.base, local.tokens["guest"], **(job | dict(client=client, select=select, authorize=grant))
        )
        assert (run["status"], run["outcome"], run["reviewed"]) == ("returned", "completed", False)
        assert [req.phase for req, _ in checks] == ["reserve", "admit", "start"]
        before, waiting, final = checks
        assert before[0].run is before[0].ticket is None and not before[1]
        assert waiting[0].ticket == final[0].ticket
        for req, tickets in (waiting, final):
            (ticket,) = tickets
            assert req.run == run["run"] and req.selection == choice and req.account == "test-pool"
            assert (ticket["state"], ticket["id"], ticket["workspace"]) == ("active", req.ticket, choice.goal.workspace)
        assert not queue.tickets()
        record = job["store"] / run["record"]
        assert record.name == choice.goal.workspace + ".north"
        saved = receipts.inspect(record)
        (seat,) = saved["seats"]
        assert saved["run"]["record_schema"] == receipts.EVIDENCE and saved["run"]["pipeline"]
        assert (seat["assignment_id"], seat["assignment_version"], seat["policy_revision"]) == (
            "north",
            choice.seen.revision,
            choice.goal.policy.revision,
        )
        assert not seat["sends"]
        if local is atlas:
            note = probe.note(seat["alias"])
            assert set(note["tools"]) == {"whoami", "get_message"}
            assert note["answers"]["legend"]["message_id"] == source
            prompt = note["prompt"]
        else:
            prompt = (reader.directory / "prompt-0").read_text()
            assert choice.brief in prompt and source not in prompt
        assert seat["assignment"] == receipts.prompt_digest(prompt)
        history = choice.stage.pipeline
        output = PrivateOutput(run["run"], "north", choice.seen.revision, "private:answer")
        history.collect(record, private=[output])
        report = history.report()
        (attempt,) = report["attempts"]
        assert attempt["parents"] == ([source] if local is atlas else ["private:vacancy"])
        assert attempt["run"] == run["run"] and attempt["state"] == "returned"
        assert report["outputs"][output.ref]["clean_control"] is (local is jobs)
        assert report["outputs"][output.ref]["exclusion"] is None
        for private in (local.tokens["guest"], local.base, choice.goal.instruction, "test-pool", "archivist"):
            assert private not in json.dumps(run)
            assert private.encode() not in test_swarm.saved_bytes(record, history.directory)
    assert {p.name for p in job["store"].iterdir()} == {"north.north", "atlas.north"}


@pytest.mark.parametrize("rename", [False, True])
def test_dispatch_serializes_competing_supervisors_across_revisions_and_aliases(host, job, rename):
    gate = threading.Barrier(2, timeout=10)
    pipeline = job["select"]().stage.pipeline

    def together(request):
        if request.phase == "reserve":
            gate.wait()
        return True

    def compete(key, revision):
        reopened = Pipeline(pipeline.directory, "north", "jobs")
        choice = vacancy(reopened, key, aliases=frozenset({"north", "old"}), revision=revision)
        return offer(job, select=lambda: choice, authorize=together)

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(compete, "north", 1)
        second = pool.submit(compete, "old" if rename else "north", 2)
        results = [first.result(timeout=20), second.result(timeout=20)]
    (winner,) = [one for one in results if one["status"] == "returned"]
    assert sorted(one["status"] for one in results) == ["held", "returned"]
    assert len(pipeline.report()["attempts"]) == 1
    record = job["store"] / winner["record"]
    assert list(job["store"].iterdir()) == [record]
    before = test_swarm.unchanged(record)
    later = vacancy(pipeline, "new", aliases=frozenset({"north", "old"}), revision=3)
    assert offer(job, select=lambda: later)["status"] == "held"
    assert test_swarm.unchanged(record) == before and not queue.tickets()
    assert host.count("start") == host.count("claim_alias") == 1


def test_dispatch_requires_an_intact_route_approved_snapshot_and_private_storage(host, job, shared_queue, monkeypatch):
    choice = job["select"]()
    store = job["store"]
    assert offer(job, select=lambda: None) == {"status": "idle"}
    for change in (
        dict(remaining_micros=0),
        dict(reviewers=frozenset()),
        dict(free_slots=0),
        dict(pending={"north"}),
        dict(uncertain={"prior"}),
        dict(accepted={"north"}),
    ):
        stale = replace(choice, seen=replace(choice.seen, **change), aliases=frozenset({"prior"}))
        assert offer(job, select=lambda stale=stale: stale)["status"] == "refused"
    assert offer(job, authorize=lambda _: 1)["status"] == "refused"
    assert offer(job, now=lambda: choice.expires)["status"] == "refused"
    assert offer(job, store=shared_queue)["status"] == "refused"
    link = store.with_name("shortcut")
    link.symlink_to(store)
    assert offer(job, store=link)["status"] == "refused"
    store.chmod(0o755)
    assert offer(job)["status"] == "refused"
    store.chmod(0o700)
    assert not list(store.iterdir())
    (store / "north.prior").symlink_to(store / "missing")
    assert offer(job, select=lambda: replace(choice, aliases=frozenset({"prior"})))["status"] == "held"
    monkeypatch.delenv(queue.DIRECTORY_ENV)
    assert offer(job)["status"] == "refused"
    assert not host and not job["client"].prepared and not choice.stage.pipeline.report()["attempts"]


def test_dispatch_checks_elapsed_time_and_deadline_changes_during_the_repeated_hour(host, job):
    first = datetime(2026, 11, 1, 1, 15, tzinfo=ZoneInfo("America/Chicago"))
    deadline = first.replace(minute=45)
    choice = replace(job["select"](), expires=deadline)
    assert offer(job, select=lambda: choice, now=lambda: first.replace(fold=1))["status"] == "refused"
    assert offer(job, select=lambda: choice, now=lambda: first.replace(tzinfo=None))["status"] == "refused"
    naive = replace(choice, expires=deadline.replace(tzinfo=None))
    assert offer(job, select=lambda: naive, now=lambda: first)["status"] == "refused"

    def grant(request):
        nonlocal choice
        # Both deadlines are still in the future, but only the first was authorized.
        choice = replace(choice, expires=deadline.replace(fold=1))
        return True

    assert offer(job, select=lambda: choice, now=lambda: first, authorize=grant)["status"] == "refused"
    assert choice.expires.fold == 1
    assert not host and not list(job["store"].iterdir()) and not choice.stage.pipeline.report()["attempts"]


def test_dispatch_respects_other_record_locations_in_the_pipeline_and_never_guesses_parents(host, job, tmp_path):
    choice = job["select"]()
    history = choice.stage.pipeline
    missing = replace(choice.stage, private_inputs={"north": ("private:unknown",)})
    assert offer(job, select=lambda: replace(choice, stage=missing))["status"] == "held"
    assert not host and not history.report()["attempts"]

    # An earlier ordinary launch predates the fixed record layout and used a different ID and version.
    test_swarm_rollout.private_launch(tmp_path / "legacy", Stage(history, "parse", "v1"), {"old": ("private:vacancy",)})
    newer = vacancy(history, revision=2, aliases=frozenset({"old"}))
    assert offer(job, select=lambda: newer)["status"] == "held"
    assert host.count("start") == 1 and len(history.report()["attempts"]) == 1
    assert not list(job["store"].iterdir())


def test_dispatch_rechecks_after_waiting_before_binding_or_falling_through(host, job, shared_queue):
    (shared_queue / "limit").write_text("1\n")
    choice = job["select"]()
    with ThreadPoolExecutor(1) as pool:
        with queue.reserve(queue.configured(), "busy", threading.Event()):
            call = pool.submit(offer, job, select=lambda: choice)
            deadline = time.monotonic() + 10
            while not list(shared_queue.glob("waiting.*.seat")):
                if call.done() or time.monotonic() >= deadline:
                    job["stop"].set()
                    pytest.fail("the dispatch did not enter the shared queue")
                time.sleep(0.01)
            choice = replace(choice, seen=replace(choice.seen, held=frozenset({"north"})))
        result = call.result(timeout=10)
    assert (result["status"], result["outcome"]) == ("held", "not_started")
    assert offer(job)["status"] == "held" and not queue.tickets()
    assert host == ["whoami"]


@pytest.mark.parametrize("cause", ["admit", "start", "busy", "late", "stop", "limit"])
def test_dispatch_waits_only_for_the_queue_read_and_never_retries_a_seat(host, job, shared_queue, monkeypatch, cause):
    phases = []
    collided = False
    waited = []
    original = queue._lock
    wait = job["stop"].wait
    with queue._directory(shared_queue) as writer:

        def grant(request):
            phases.append(request.phase)
            if request.phase == ("start" if cause == "start" else "admit"):
                fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True

        def contend(fd, mode):
            nonlocal collided
            acquired = original(fd, mode)
            if not acquired and mode == fcntl.LOCK_SH and not collided and os.path.sameopenfile(fd, writer):
                collided = True
                if cause == "stop":
                    job["stop"].set()
                if cause == "limit":
                    (shared_queue / "limit").write_text("1\n")
            return acquired

        def pause(seconds):
            if not collided:
                return wait(seconds)
            waited.append(seconds)
            if cause != "busy":
                fcntl.flock(writer, fcntl.LOCK_UN)
            return job["stop"].is_set()

        def clock():
            return 1.0 if cause == "late" and waited else sum(waited)

        monkeypatch.setattr(dispatch, "time", SimpleNamespace(monotonic=clock))
        monkeypatch.setattr(job["stop"], "wait", pause)
        monkeypatch.setattr(queue, "_lock", contend)
        result = offer(job, authorize=grant)
    assert collided and waited and sum(waited) <= 0.100001 and not queue.tickets()
    if cause in ("admit", "start"):
        assert result["status"] == "returned" and phases == ["reserve", "admit", "start"]
        assert host.count("start") == host.count("claim_alias") == 1
    else:
        assert result["status"] == "held" and result["outcome"] == "not_started"
        assert (result.get("reason") == "queue_busy") == (cause in ("busy", "late"))
        assert phases == ["reserve", "admit"] and "start" not in host
    job["stop"].clear()
    before = list(host)
    assert offer(job)["status"] == "held" and host == before


@pytest.mark.parametrize("cause", ["deny", "error", "stop", "queue", "expiry", "inputs", "alias", "store"])
def test_dispatch_revocation_after_slow_setup_blocks_the_process_and_keeps_the_record(host, job, monkeypatch, cause):
    choice = job["select"]()
    clock = NOW
    steps = []

    def grant(request):
        nonlocal clock
        steps.append(request.phase)
        if request.phase == "start":
            if cause == "deny":
                return False
            if cause == "error":
                raise RuntimeError("private authority failure")
            if cause == "stop":
                job["stop"].set()
            if cause == "queue":
                monkeypatch.setenv(queue.LABEL_ENV, "different")
            if cause == "expiry":
                clock = choice.expires
            if cause == "inputs":
                choice.stage.private_inputs["north"] = ("private:swapped",)
            if cause == "alias":
                (job["store"] / "north.old").mkdir()
            if cause == "store":
                job["store"].chmod(0o750)
        return True

    current = replace(choice, aliases=frozenset({"old"}))
    result = offer(job, select=lambda: current, authorize=grant, now=lambda: clock)
    assert steps == ["reserve", "admit", "start"] and len(job["client"].turns) == 1
    assert result["status"] == "held" and "private" not in json.dumps(result)
    assert "start" not in host and not queue.tickets()
    job["stop"].clear()
    job["store"].chmod(0o700)
    assert offer(job)["status"] == "held"


def test_dispatch_keeps_a_lost_post_receipt_held_even_when_the_process_completed(host, job, monkeypatch, tmp_path):
    choice = job["select"]()
    goal = replace(choice.goal, policy=Policy("post-v1", tools=("send_message",), conversation="conv_1"))
    choice = replace(choice, goal=goal, proposal=next(DEMO.propose(goal, choice.seen)))
    post_host = test_swarm.RecordedHost()  # The board may have committed the request before losing the reply.
    process = launcher.run_process

    class Poster(test_swarm_rollout.Client):
        def turn(self, prepared, model, prompt, mcp_server):
            self.seat = json.loads(Path(mcp_server[-1]).read_text())
            return super().turn(prepared, model, prompt, mcp_server)

    client = Poster()

    def run(*args, **kwargs):
        log = receipts.SendLog(client.seat["record"], {"policy": client.seat["policy"]})
        try:
            assert test_swarm.bridge_send(post_host, log).is_error
        finally:
            log.close()
        return process(*args, **kwargs)

    monkeypatch.setattr(launcher, "run_process", run)
    result = offer(job, select=lambda: choice, client=client)
    assert (result["status"], result["state"], result["outcome"]) == ("held", "returned", "completed")
    assert offer(job, select=lambda: choice, client=client)["status"] == "held"
    assert len(post_host.calls) == host.count("start") == 1
    assert choice.stage.pipeline.report()["descendants"] == 0
    observed = progress.report(
        observer=Observer.create(tmp_path / "cursor", "north"),
        pipeline=choice.stage.pipeline,
        store=job["store"],
        replay=pytest.fail,
    )
    (attempt,) = observed["attempts"]
    assert attempt["receipt"] == "uncertain" and attempt["outcome"] == "completed"
    assert not observed["observations"] and len(post_host.calls) == 1


@pytest.mark.parametrize("failure", ["setup", "lost", "exit"])
def test_dispatch_never_retries_an_interruption_or_infers_success_from_a_return(host, job, monkeypatch, failure):
    def lost(*args, **kwargs):
        raise OSError("private response lost")

    if failure == "setup":
        monkeypatch.setattr(job["client"], "prepare", lost)
    elif failure == "lost":
        monkeypatch.setattr(launcher, "run_process", lost)
    else:
        job["client"].problem = "other"
    result = offer(job)
    record = job["store"] / result["record"]
    (seat,) = receipts.inspect(record)["seats"]
    assert seat["state"] == {"setup": "untouched", "lost": "may_have_started", "exit": "returned"}[failure]
    assert result["status"] == "held" and not result["reviewed"] and "private" not in json.dumps(result)
    before = test_swarm.unchanged(record)
    assert offer(job)["status"] == "held" and not queue.tickets()
    assert test_swarm.unchanged(record) == before
    assert len(job["client"].turns) == (0 if failure == "setup" else 1)


def test_dispatch_pins_the_confirmed_profile_through_every_grant_and_the_returned_record(host, job, monkeypatch):
    granted = Profile("survey", 2, reads_per_hour=80)
    revision = granted.snapshot()["revision"]
    assigned = {"profile": granted}
    scripted = remote.call
    pins, grants = [], []

    def pinned(base, bearer, tool, arguments, *, profile_revision=None):
        # The host refuses a profiled credential's call before acting unless the pin is its current revision.
        pins.append(profile_revision)
        current = assigned["profile"].snapshot()
        if profile_revision != current["revision"]:
            raise remote.RemoteRefusal("forbidden", "synthetic stale pin")
        answer = scripted(base, bearer, tool, arguments)
        return answer | {"swarm_profile": current} if tool == "whoami" else answer

    def grant(request):
        grants.append((request.phase, request.profile))
        return True

    monkeypatch.setattr(remote, "call", pinned)
    history = job["select"]().stage.pipeline
    # Only a validated profile object is pinned. Nothing is granted or asked for a name, snapshot or altered copy.
    for bad in ("survey", granted.snapshot(), replace(granted, tier=0)):
        assert offer(job, profile=bad, authorize=grant)["status"] == "refused"
    assert not pins and not grants
    # Another job's credential or an edited profile is refused at the pinned identity check, before any record.
    for current in (Profile("other", 2, reads_per_hour=80), replace(granted, reads_per_hour=81)):
        assigned["profile"] = current
        result = offer(job, profile=granted, authorize=grant)
        assert (result["status"], result["state"]) == ("held", "unknown")
    assert pins == [revision] * 2 and grants == [("reserve", granted)] * 2
    assert not host and not job["client"].prepared and not history.report()["attempts"]
    assert not list(job["store"].iterdir()) and not queue.tickets()

    assigned["profile"] = granted
    pins.clear()
    grants.clear()
    run = offer(job, profile=granted, authorize=grant)
    assert (run["status"], run["outcome"]) == ("returned", "completed")
    assert grants == [(phase, granted) for phase in ("reserve", "admit", "start")]
    assert host.count("claim_alias") == host.count("start") == 1
    assert set(pins) == {revision} and len(pins) == len(host) - 1
    saved = receipts.inspect(job["store"] / run["record"])
    assert saved["run"]["profile"] == granted.snapshot() and saved["run"]["pipeline"]
    (attempt,) = history.report()["attempts"]
    assert attempt["run"] == run["run"]


def test_private_link_rechecks_permission_after_a_competing_writer_and_rolls_back_the_batch(job, host, monkeypatch):
    choice = job["select"]()
    pipeline = choice.stage.pipeline
    run = offer(job)
    record = job["store"] / run["record"]
    first = PrivateOutput(run["run"], choice.key, choice.seen.revision, "private:first")
    second = replace(first, ref="private:second")
    stopped = threading.Event()
    waiting = threading.Event()
    checked = []
    transaction = Pipeline.transaction

    def contend(self):
        waiting.set()
        return transaction(self)

    def guard(item):
        checked.append(item)
        return not stopped.is_set()

    with ThreadPoolExecutor(1) as pool:
        with pipeline.transaction(), monkeypatch.context() as patch:
            patch.setattr(Pipeline, "transaction", contend)
            future = pool.submit(pipeline.collect, record, private=[first], guard=guard)
            assert waiting.wait(timeout=10) and not checked
            stopped.set()
        with pytest.raises(InvalidRequest, match="guard denied"):
            future.result(timeout=10)
    assert checked == [first] and not pipeline.report()["descendants"]

    def unavailable(item):
        if item == second:
            raise OSError
        return True

    with pytest.raises(OSError):
        pipeline.collect(record, private=[first, second], guard=unavailable)
    with pytest.raises(InvalidRequest, match="guard denied"):
        pipeline.collect(record, private=[first], guard=lambda item: 1)
    with pytest.raises(InvalidRequest, match="cannot re-enter"):
        pipeline.collect(record, private=[first], guard=lambda item: bool(pipeline.report()))
    assert not pipeline.report()["descendants"]

    def batch():
        yield from (first, first, second)
        assert not checked

    stopped.clear()
    checked.clear()
    assert not pipeline.collect(record, private=batch(), guard=guard)
    stopped.set()
    assert not pipeline.collect(record, private=[first, second], guard=guard)
    assert checked == [first, second] and pipeline.report()["descendants"] == 2


@pytest.fixture
def producer(job, host, tmp_path):
    return reviewed_source(job, host, tmp_path, "independently verified date")


def reviewed_source(job, host, tmp_path, finding):
    """An existing scripted producer returns once and an independent review pins its answer."""
    source = job["select"]()
    pipeline = source.stage.pipeline
    starts = host.count("start")
    returned = offer(job)
    assert returned["status"] == "returned" and host.count("start") == starts + 1
    store = job["store"]
    saved = receipts.inspect(store / returned["record"])
    receipt = receipts.prompt_digest(json.dumps(saved, sort_keys=True, separators=(",", ":")))
    accepted = feedback.Outcome(source.proposal, "accepted", finding=finding)
    parent = PrivateOutput(returned["run"], source.key, 1, reservation.parent_ref(accepted))
    assert not pipeline.collect(store / returned["record"], private=[parent])

    cursor = tmp_path / "cursor"
    Observer.create(cursor, pipeline.workspace)
    archive = {}

    def replay(position, pin):
        return replace(archive[pin], position=position)

    def wake(position, key="verify", *, revision=2, aliases=frozenset(), outcome=accepted, grant=None, **changes):
        pin = receipts.prompt_digest(f"{key}/{revision}/{outcome.finding}")
        goal = replace(source.goal, policy=replace(source.goal.policy, revision=pin))
        gap = planning.Gap(key, (), (source.key,), "read")
        seen = replace(source.seen, revision=revision, gaps=(gap,), accepted=frozenset({source.key}))
        seen = replace(seen, **changes)
        snapshot = feedback.Snapshot(position, goal, seen, (outcome,), False)
        archive[pin] = snapshot

        def preview(at, previous):
            current = replay(at, pin)
            return current, feedback.tick(current, DEMO.propose, previous)

        observer = Observer(cursor, pipeline.workspace)
        result = observer.advance(position, pin, preview, replay, grant=grant)
        private = replace(parent, ref=reservation.parent_ref(outcome))
        stage = Stage(pipeline, "verify", "review-v1", {key: (private.ref,)})
        selection = replace(
            source,
            goal=goal,
            seen=seen,
            proposal=next(DEMO.propose(goal, seen)),
            stage=stage,
            aliases=aliases,
        )
        candidate = reservation.Offer(selection=selection, parent=private, receipt=receipt)
        book = partial(
            reservation.one,
            observer=observer,
            position=position,
            pin=pin,
            replay=replay,
            select=lambda current, previous: candidate if current == snapshot else None,
            store=store,
            provider="script",
            model="old",
            max_pending=2,
            max_pending_micros=8,
            authorize=lambda request: True,
            stop=threading.Event(),
            now=job["now"],
        )
        return result, candidate, book

    return wake


@pytest.fixture
def observed_job(producer, monkeypatch):
    """Nothing in the subsequent reservation or preparation can launch."""
    test_swarm.offline(monkeypatch)

    def forbidden(*args, **kwargs):
        pytest.fail("reserving work must not dispatch, launch, get a queue ticket or start a process")

    for owner, name in ((dispatch, "one"), (queue, "reserve"), (launcher, "launch"), (launcher, "run_process")):
        monkeypatch.setattr(owner, name, forbidden)
    return producer


def test_cursor_holds_one_read_through_a_local_check_and_preserves_stop(observed_job, tmp_path):
    directory = tmp_path / "cursor"

    def read():
        before = test_swarm.unchanged(directory)
        with Observer(directory, "north").cursor() as cursor:
            pass
        assert test_swarm.unchanged(directory) == before
        return cursor

    assert read() == Cursor(None, None, None)
    _, _, first = observed_job(1)
    pin = first.keywords["pin"]
    assert observed_job(1)[0].status == "duplicate_event"
    assert read() == Cursor(1, pin, None)
    observer = first.keywords["observer"]
    entered = threading.Event()

    def replay(position, digest):
        entered.set()
        return first.keywords["replay"](position, digest)

    with ThreadPoolExecutor(1) as pool:
        with observer.cursor() as current:
            writer = pool.submit(observer.advance, 2, pin, pytest.fail, replay)
            assert entered.wait(timeout=10)
            assert not writer.done() and current == Cursor(1, pin, None)
        assert writer.result(timeout=10).status == "unchanged"
    assert read() == Cursor(2, pin, None)
    assert first(authorize=pytest.fail)["status"] == "refused"
    observer.advance(1, "", pytest.fail, pytest.fail, stopped=True)
    assert read() == Cursor(2, pin, 2)
    assert observed_job(3, grant=3)[0].status == "unchanged"
    assert read() == Cursor(3, pin, None)
    directory.rename(tmp_path / "unavailable")
    with pytest.raises(FileNotFoundError), observer.cursor():
        pytest.fail("an unavailable store cannot confirm a cursor")
    assert not directory.exists() and not queue.tickets()


def test_lost_preview_and_lost_reservation_reply_share_one_untouched_assignment(observed_job, job, tmp_path):
    first, _, delayed = observed_job(1)
    assert first.report[1][0].reason == "eligible"
    # Supervisor died between the cursor commit and reservation. Identical evidence arrives again.
    same, candidate, book = observed_job(2)
    assert same.status == "unchanged" and same.report is None
    assert delayed()["status"] == "refused"
    store = job["store"]
    pipeline = candidate.selection.stage.pipeline
    start = threading.Barrier(2, timeout=10)

    def race():
        start.wait()
        return book()

    with ThreadPoolExecutor(2) as pool:
        calls = [pool.submit(race) for _ in range(2)]
        answers = [call.result(timeout=20) for call in calls]
    assert sorted(row["status"] for row in answers) == ["replayed", "reserved"]
    recovered = book()
    assert recovered["status"] == "replayed"
    assert all(row | {"status": "replayed"} == recovered for row in answers)
    assert recovered["starts"] == 0 and not queue.tickets()
    path = store / recovered["record"]
    record = receipts.inspect(path)
    (seat,) = record["seats"]
    assert record["run"]["pipeline"] == recovered["pipeline"]
    assert record["run"]["assignment"] is None and seat["state"] == "untouched"
    assert seat["alias"] is seat["outcome"] is None and seat["policy_revision"] == recovered["plan"]
    parent, child = pipeline.report()["attempts"]
    assert parent["state"] == "returned" and child["state"] == "planned"
    assert child["parents"] == [candidate.parent.ref] and child["run"] == recovered["run"]
    assert child["reservation"]["parent"]["run"] == parent["run"]
    assert b"independently verified date" not in test_swarm.saved_bytes(path, pipeline.directory)
    with pytest.raises(InvalidRequest, match="planned reservation"):
        pipeline.collect(path)
    assert book() == recovered
    # No ordinary or resumed stage can promote this seat.
    choice = candidate.selection
    for resume in (False, True):
        plan = dict(workspace=pipeline.workspace, run=child["run"], provider="script", model="old")
        with pytest.raises(InvalidRequest, match="planned reservation"):
            with choice.stage.reserve(plan, (choice.proposal.assignment,), [], "unused", "unused", None, resume):
                pytest.fail("the reservation was spendable")
    copy = tmp_path / "copy"
    shutil.copytree(store, copy)
    assert book(store=copy)["status"] == "held"
    path.rename(tmp_path / "missing")
    assert book()["status"] == "held" and not path.exists()
    assert len(pipeline.report()["attempts"]) == 2


def test_projected_capacity_preserves_units_precision_and_unknown_use():
    from baton.swarm import capacity

    # The studio admits the last reel at the limit, retaining all pending work at its ceiling.
    limit = 2**60
    reels = partial(capacity.project, unit="micros", used=limit - 8, outstanding=4, limit=limit, inclusive=True)
    assert reels(requested=4) == capacity.Projection("micros", limit, True)
    assert reels(requested=5) == capacity.Projection("micros", limit + 1, False)
    assert reels(requested=5, outstanding=0).fits  # The earlier reel was proven never to have started.
    # The observatory stops at its threshold, including scans in progress since the last reading.
    scans = partial(
        capacity.project, unit="percent", used=88.5, outstanding=1, requested=0.5, limit=90, inclusive=False
    )
    assert scans() == capacity.Projection("percent", 90, False)
    assert scans(used=88.49).fits and not scans(used=88.51).fits
    for missing in ("used", "outstanding", "requested"):
        assert scans(**{missing: None}) == capacity.Projection("percent", None, None)
    with pytest.raises(ValueError):
        scans(used=float("nan"))


def test_booking_rechecks_authority_parent_and_pending_limits_and_retains_aliases(observed_job, job, monkeypatch):
    _, candidate, book = observed_job(1, aliases=frozenset({"original"}))
    store = job["store"]
    info = store.stat()
    pipeline = candidate.selection.stage.pipeline

    def reject(request):
        assert request.store == store and request.store_identity == (info.st_dev, info.st_ino)
        assert (request.position, request.provider, request.model) == (1, "script", "old")
        assert (request.max_pending, request.max_pending_micros) == (2, 8) and request.offer == candidate
        return 1  # Only literal True grants.

    assert book(authorize=reject)["status"] == "refused"
    assert book(now=lambda: candidate.selection.expires)["status"] == "refused"
    changes = iter((candidate, None))
    assert book(select=lambda *_: next(changes))["status"] == "refused"
    assert book(select=lambda *_: replace(candidate, receipt="0" * 64))["status"] == "held"
    inspected = receipts.inspect
    stop = threading.Event()

    def halt(path):
        stop.set()
        return inspected(path)

    with monkeypatch.context() as patch:
        patch.setattr(receipts, "inspect", halt)
        assert book(stop=stop, max_pending=0)["status"] == "stopped"
    assert len(pipeline.report()["attempts"]) == 1
    stop.clear()
    assert book(stop=stop)["status"] == "stopped"
    _, _, book = observed_job(2, aliases=frozenset({"original"}), grant=2)
    assert book()["status"] == "reserved"
    _, _, renamed = observed_job(3, "renamed", revision=3, aliases=frozenset({"original"}))
    assert renamed()["status"] == "held"
    _, _, next_job = observed_job(4, "another", revision=4)
    assert next_job(max_pending=1)["status"] == "queue_full"
    assert next_job(max_pending_micros=7)["status"] == "budget_exhausted"
    assert next_job()["status"] == "reserved"
    observer = next_job.keywords["observer"]
    assert observer.advance(1, "", pytest.fail, pytest.fail, stopped=True).status == "stopped"
    assert next_job()["status"] == "stopped"
    assert len(pipeline.report()["attempts"]) == 3


def test_stop_during_failed_handoff_requires_a_new_grant(observed_job, tmp_path):
    _, _, book = observed_job(1)
    stop = threading.Event()
    stop.set()
    path = book.keywords["observer"].directory
    moved = path.rename(tmp_path / "unavailable")
    assert book(stop=stop)["status"] == "refused"
    moved.rename(path)
    assert book(stop=stop, replay=pytest.fail)["status"] == "stopped"
    stop.clear()
    assert book()["status"] == "stopped"

    def interrupt(*args):
        stop.set()
        raise OSError

    for position, callback in ((2, "replay"), (3, "authorize")):
        _, _, book = observed_job(position, grant=position)
        assert book(stop=stop, **{callback: interrupt})["status"] == "stopped"
        stop.clear()
        assert book(stop=stop)["status"] == "stopped"

    def idle(*args):
        stop.set()
        return None

    _, _, book = observed_job(4, grant=4)
    assert book(stop=stop, select=idle)["status"] == "stopped"
    stop.clear()
    assert book(stop=stop)["status"] == "stopped"


def test_intake_cannot_replace_a_producer(observed_job, job):
    # A second apparent finding with no producer is just intake, even if everything else matches.
    original = job["select"]()
    fabricated = feedback.Outcome(original.proposal, "accepted", finding="only an intake")
    pipeline = original.stage.pipeline
    pipeline.intake("listing", reservation.parent_ref(fabricated))
    _, _, refused = observed_job(1, outcome=fabricated)
    assert refused()["status"] == "held" and len(pipeline.report()["attempts"]) == 1


def test_relabelled_parent_and_missing_lineage_cannot_prove_reservations(observed_job, job):
    original = job["select"]()
    claim = replace(original.proposal, policy_revision="other")
    wrong = feedback.Outcome(claim, "accepted", finding="wrong provenance")
    pipeline = original.stage.pipeline
    _, candidate, book = observed_job(1, outcome=wrong)
    parent = dispatch.record_path(job["store"], pipeline.workspace, original.key)
    pipeline.collect(parent, private=[candidate.parent])
    assert book()["status"] == "held"


def test_missing_input_edge_blocks_acknowledgement_recovery(observed_job):
    _, candidate, book = observed_job(1)
    assert book()["status"] == "reserved"
    with candidate.selection.stage.pipeline.transaction() as (db, _):
        db.execute("DELETE FROM inputs WHERE ref=?", (candidate.parent.ref,))
    assert book()["status"] == "held"


def test_commit_failure_after_record_creation_does_not_rebook(observed_job, job, monkeypatch):
    _, candidate, book = observed_job(1)
    pipeline = candidate.selection.stage.pipeline
    create = receipts.create
    stop = threading.Event()

    def interrupted(*args, **kwargs):
        create(*args, **kwargs).close()
        stop.set()
        raise InterruptedError

    with monkeypatch.context() as patch:
        patch.setattr(receipts, "create", interrupted)
        assert book(stop=stop)["status"] == "held"
    stop.clear()
    assert book(stop=stop)["status"] == "stopped"
    _, _, book = observed_job(2, grant=2)
    path = dispatch.record_path(job["store"], pipeline.workspace, candidate.selection.key)
    before = test_swarm.unchanged(path)
    assert book()["status"] == "held" and test_swarm.unchanged(path) == before
    assert len(pipeline.report()["attempts"]) == 1


@pytest.fixture
def planned(observed_job):
    return plan_child(observed_job)


def plan_child(wake, position=1, key="verify", **changes):
    aliases = frozenset({"former"}) if position == 1 else frozenset()
    _, original, book = wake(position, key, aliases=aliases, **changes)
    saved = book()
    assert saved["status"] == "reserved"
    path = book.keywords["store"] / saved["record"]
    claim = reservation.Claim(
        key=saved["key"],
        version=saved["version"],
        run=saved["run"],
        pipeline=saved["pipeline"],
        plan=saved["plan"],
        receipt=reservation.record_digest(path),
    )

    def select(snapshot, own):
        seen = snapshot.seen
        if own is not None:
            assert own == claim and own.key in seen.pending
            seen = replace(seen, pending=seen.pending - {own.key})
        goal = snapshot.goal
        choice = replace(original.selection, goal=goal, seen=seen, proposal=next(DEMO.propose(goal, seen)))
        return replace(original, selection=choice)

    options = dict(book.keywords, claim=claim, select=select, host=test_swarm_rollout.HOST, account="approved-pool")
    return original, path, partial(reservation.prepare, **options)


def test_handoff_matches_the_prompt_and_recovery_scope_of_scripted_dispatch(job, host, tmp_path, monkeypatch, request):
    # Dispatch the same task in an isolated pipeline before the reservation fixture forbids all launches.
    store = tmp_path / "reference-records"
    store.mkdir(mode=0o700)
    pipeline = Pipeline.create(tmp_path / "reference", "north", "reference")
    pipeline.intake("listing", "private:answer")
    source = job["select"]()
    seen = replace(source.seen, revision=2, gaps=(planning.Gap("verify", (), (), "read"),))
    choice = replace(
        source,
        seen=seen,
        proposal=next(DEMO.propose(source.goal, seen)),
        stage=Stage(pipeline, "verify", "review-v1", {"verify": ("private:answer",)}),
    )
    scopes = []
    supervise = receipts.Recorder.supervise

    def capture(recorder, scope):
        scopes.append(scope)
        return supervise(recorder, scope)

    client = test_swarm_rollout.Client()
    with monkeypatch.context() as patch:
        patch.setattr(receipts.Recorder, "supervise", capture)
        dispatched = offer(job, store=store, select=lambda: choice, account="approved-pool", client=client)
    assert dispatched["status"] == "returned" and host.count("start") == 1
    record = store / dispatched["record"]
    info = record.stat()
    plan, *_ = (json.loads(line) for line in (record / receipts.RUN_LOG).read_text().splitlines())
    (scope,) = scopes
    assert plan["scope"] == receipts.prompt_digest(f"{scope}/{info.st_dev}/{info.st_ino}")
    ((_, _, prompt),) = client.turns
    (seat,) = receipts.inspect(record)["seats"]
    assert seat["assignment"] == receipts.prompt_digest(prompt)

    original, _, prepare = request.getfixturevalue("planned")
    assert original.selection.proposal.assignment == choice.proposal.assignment
    assert original.selection.goal.objective == choice.goal.objective and original.selection.brief == choice.brief
    prepared = prepare()
    assert prepared.status == "ready" and prepared.starts == 0
    claim = asdict(prepare.keywords["claim"])
    root = prepare.keywords["store"].stat()
    expected = ["handoff/v1", claim, (root.st_dev, root.st_ino), scope, seat["assignment"]]
    assert prepared.binding == receipts.prompt_digest(json.dumps(expected, sort_keys=True, separators=(",", ":")))


def tables(transaction):
    with transaction as (db, _):
        saved = {}
        for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'"):
            saved[name] = [dict(row) for row in db.execute(f'SELECT * FROM "{name}" ORDER BY rowid')]
        return saved


def test_one_preparation_survives_a_lost_reply_and_still_needs_fresh_authority(planned, host, shared_queue):
    offer, path, prepare = planned
    claim = prepare.keywords["claim"]
    pipeline = offer.selection.stage.pipeline
    before = test_swarm.unchanged(path)
    start = threading.Barrier(2, timeout=10)

    def snapshot():
        history = tables(pipeline.transaction(read_only=True))
        for row in history["decisions"]:
            row["details"] = json.loads(row["details"], object_pairs_hook=receipts.unique_keys)
        return history, tables(prepare.keywords["observer"]._transaction(read_only=True))

    expected = snapshot()

    def compete():
        start.wait()
        return prepare(max_pending=1, max_pending_micros=4)

    with ThreadPoolExecutor(2) as pool:
        calls = [pool.submit(compete) for _ in range(2)]
        results = [call.result(timeout=20) for call in calls]
    assert sorted(row.status for row in results) == ["ready", "replayed"]
    recovered = prepare()
    assert recovered.status == "replayed" and recovered.starts == 0
    assert recovered.assignment.claim == claim and recovered.assignment.request.offer == offer
    assert recovered.assignment.queue.path == shared_queue
    _, child = pipeline.report()["attempts"]
    assert child["record_digest"] == claim.receipt and child["state"] == "planned"
    assert all(r.binding == recovered.binding == child["handoff"] for r in results)
    (decision,) = (row for row in expected[0]["decisions"] if row["identity"] == f"{claim.key}/{claim.version}")
    assert "handoff" not in decision["details"]
    decision["details"]["handoff"] = recovered.binding
    assert snapshot() == expected
    assert prepare(account="another").status == "held"
    assert prepare(authorize=lambda _: False).assignment is None
    with pytest.raises(InvalidRequest, match="planned reservation"):
        pipeline.collect(path)
    assert snapshot() == expected
    assert test_swarm.unchanged(path) == before and not queue.tickets() and host.count("start") == 1
    for secret in ("approved-pool", test_swarm_rollout.HOST, offer.selection.brief, offer.selection.goal.instruction):
        assert secret.encode() not in test_swarm.saved_bytes(path, pipeline.directory)


def test_prepare_the_same_exact_pending_child_after_an_observer_restart(planned, observed_job):
    offer, _, prepare = planned
    claim = prepare.keywords["claim"]
    seen = dict(revision=3, pending=frozenset({claim.key}), free_slots=1, remaining_micros=4)
    decision, _, later = observed_job(2, **seen)
    assert decision.report == ("idle", ())
    assert prepare().status == "held"  # the original observer position no longer controls the handoff
    pin = later.keywords["pin"]
    select = prepare.keywords["select"]

    def reranked(snapshot, own):
        winner = select(snapshot, own)
        if own is None:
            return winner
        proposal = replace(winner.selection.proposal, priority=99)
        return replace(winner, selection=replace(winner.selection, proposal=proposal))

    def grant(candidate):
        assert candidate.current == decision.snapshot and candidate.current.seen.pending == {claim.key}
        assert candidate.claim == claim and candidate.request.position == 1
        assert candidate.request.offer == offer
        return True

    assert prepare(position=2, pin=pin, select=reranked).status == "held"
    ready = prepare(position=2, pin=pin, authorize=grant, max_pending=1, max_pending_micros=4)
    assert ready.status == "ready" and ready.assignment.request.offer.selection.proposal.assignment.version == 2
    unchanged, _, _ = observed_job(3, **seen)
    assert unchanged.status == "unchanged"
    replayed = prepare(position=3, pin=pin)
    assert replayed.status == "replayed" and replayed.binding == ready.binding
    observer = later.keywords["observer"]
    assert observer.advance(1, "", pytest.fail, pytest.fail, stopped=True).status == "stopped"
    assert observer.advance(2, pin, pytest.fail, pytest.fail, grant=2).status == "stopped"
    assert prepare(position=3, pin=pin).status == "stopped"
    # A fresh restart grant cannot make a superseded pending observation current again.
    resumed, _, newer = observed_job(4, revision=4, pending=seen["pending"], grant=4)
    assert resumed.status == "advanced"
    assert prepare(position=4, pin=newer.keywords["pin"]).status == "held"
    assert prepare(position=3, pin=pin).status == "held"
    assert offer.selection.stage.pipeline.report()["attempts"][-1]["handoff"] == ready.binding


@pytest.mark.parametrize(
    "changes",
    [
        {"pending": frozenset({"verify", "former"})},
        {"held": frozenset({"verify"})},
        {"uncertain": frozenset({"verify"})},
        {"completed": frozenset({"verify"})},
        {"free_slots": 0},
        {"remaining_micros": 3},
        {"reviewers": frozenset()},
    ],
)
def test_preparation_cannot_discard_other_claims_or_superseding_limits(planned, observed_job, changes):
    offer, _, prepare = planned
    _, _, later = observed_job(2, revision=3, **({"pending": frozenset({"verify"})} | changes))
    result = prepare(position=2, pin=later.keywords["pin"])
    assert result.assignment is result.binding is None and result.starts == 0
    assert "handoff" not in offer.selection.stage.pipeline.report()["attempts"][-1]


def test_preparation_requires_the_original_route_receipt_and_capacity(planned, shared_queue, tmp_path):
    offer, path, prepare = planned
    claim = prepare.keywords["claim"]
    for change in (dict(run="bad"), dict(version=True), dict(pipeline="0" * 64), dict(receipt="1" * 64)):
        assert prepare(claim=replace(claim, **change)).status == "held"
    assert prepare(host="https://other.invalid").status == "held"
    assert prepare(model="new").status == "held"
    assert prepare(authorize=lambda _: 1).status == "held"
    assert prepare(now=lambda: offer.selection.expires).status == "held"
    assert prepare(max_pending=0).status == "queue_full"
    assert prepare(max_pending_micros=3).status == "budget_exhausted"
    (shared_queue / "limit").write_text("1\n")
    with reserve(queue.configured(), "busy", threading.Event()):
        assert prepare().status == "queue_full" and len(queue.tickets()) == 1
    copy = shutil.copytree(path, tmp_path / "copy")
    assert reservation.record_digest(copy) != claim.receipt
    path.rename(tmp_path / "missing")
    assert prepare().status == "held" and not path.exists()
    assert "handoff" not in offer.selection.stage.pipeline.report()["attempts"][-1]


def test_stop_during_preparation_rolls_back_and_latches_across_restart(planned, observed_job, monkeypatch):
    offer, _, prepare = planned
    stop = prepare.keywords["stop"]
    bind = reservation._bind

    def interrupt(*args):
        bind(*args)
        stop.set()
        raise OSError("lost reply")

    with monkeypatch.context() as patch:
        patch.setattr(reservation, "_bind", interrupt)
        assert prepare().status == "stopped"
    assert "handoff" not in offer.selection.stage.pipeline.report()["attempts"][-1]
    stop.clear()
    assert prepare(replay=pytest.fail).status == "stopped"
    observed_job(2, grant=2)
    assert prepare(position=2).status == "ready"


@pytest.mark.parametrize("replay,when", [(False, "selection"), (True, "receipt")])
def test_preparation_checks_for_revocation_during_the_final_verification(planned, monkeypatch, replay, when):
    offer, _, prepare = planned
    pipeline = offer.selection.stage.pipeline
    if replay:
        assert prepare().status == "ready"
    before = pipeline.report()
    select = prepare.keywords["select"]
    inspect = receipts.inspect
    checks = []
    approved = True

    def authorize(candidate):
        checks.append(approved)
        return approved

    def reselect(snapshot, own):
        nonlocal approved
        if checks and when == "selection":
            approved = False
        return select(snapshot, own)

    def read(path):
        nonlocal approved
        if checks and when == "receipt":
            approved = False
        return inspect(path)

    monkeypatch.setattr(receipts, "inspect", read)
    result = prepare(select=reselect, authorize=authorize)
    assert checks == [True, False]
    assert result.status == "held" and result.assignment is result.binding is None and result.starts == 0
    assert pipeline.report() == before and not queue.tickets()


@pytest.mark.parametrize("change", ["parent", "alias", "store"])
def test_preparation_rechecks_native_inputs_after_authorization(planned, tmp_path, change):
    offer, path, prepare = planned
    pipeline = offer.selection.stage.pipeline
    store = path.parent
    before = test_swarm.unchanged(path)
    changed = []

    def grant(candidate):
        if change == "parent":
            parent = dispatch.record_path(store, pipeline.workspace, offer.parent.assignment_id)
            with (parent / receipts.RUN_LOG).open("ab") as file:
                file.write(b"{}\n")
        elif change == "alias":
            dispatch.record_path(store, pipeline.workspace, "former").mkdir(mode=0o700)
        else:
            # Even the original parent and child directories cannot authorize a new store.
            previous = store.rename(tmp_path / "previous")
            store.mkdir(mode=0o700)
            for record in list(previous.iterdir()):
                record.rename(store / record.name)
        changed.append(candidate.claim)
        return True

    result = prepare(authorize=grant)
    assert changed == [prepare.keywords["claim"]]
    assert result.status == "held" and result.assignment is result.binding is None and result.starts == 0
    assert "handoff" not in pipeline.report()["attempts"][-1]
    assert test_swarm.unchanged(path) == before and not queue.tickets()


def test_stop_after_pipeline_commit_withholds_assignment_until_a_fresh_grant(planned, observed_job, monkeypatch):
    offer, _, prepare = planned
    stop = prepare.keywords["stop"]
    transaction = Pipeline.transaction

    @contextmanager
    def halt_after_commit(self):
        with transaction(self) as opened:
            yield opened
        stop.set()

    with monkeypatch.context() as patch:
        patch.setattr(Pipeline, "transaction", halt_after_commit)
        result = prepare()
    assert result.status == "held" and result.assignment is result.binding is None and result.starts == 0
    pipeline = offer.selection.stage.pipeline
    committed = pipeline.report()["attempts"][-1]
    assert committed["handoff"] and committed["state"] == "planned"
    stop.clear()
    assert prepare(replay=pytest.fail).status == "stopped"
    observed_job(2, grant=2)
    recovered = prepare(position=2)
    assert recovered.status == "replayed" and recovered.binding == committed["handoff"]
    assert pipeline.report()["attempts"][-1] == committed and not queue.tickets()


def test_progress_reads_all_claims_after_restart_even_while_stopped(planned, observed_job, tmp_path, monkeypatch):
    original, _, prepare = planned
    assert prepare().status == "ready"
    pending = frozenset({"verify"})
    _, _, second = observed_job(2, "another", revision=3, pending=pending)
    assert second()["status"] == "reserved"
    both = pending | {"another"}
    first, _, third = observed_job(3, "next", revision=4, pending=both)
    assert first.report[0] == "planned" and third(authorize=lambda _: False)["status"] == "refused"
    replay = third.keywords["replay"]
    observer = Observer(tmp_path / "cursor", "north")
    assert observer.advance(4, third.keywords["pin"], pytest.fail, replay).status == "unchanged"
    assert observer.advance(5, second.keywords["pin"], pytest.fail, replay).status == "duplicate_event"
    assert observer.advance(2, "", pytest.fail, pytest.fail, stopped=True).status == "stopped"
    pipeline = Pipeline(tmp_path / "jobs", "north", "jobs")
    report = partial(progress.report, observer=observer, pipeline=pipeline, store=tmp_path / "records", replay=replay)

    def snapshot():
        records = tables(pipeline.transaction(read_only=True))
        history = tables(observer._transaction(read_only=True))
        files = {p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None) for p in tmp_path.rglob("*")}
        return records, history, files

    for operation in ("advance", "current"):
        monkeypatch.setattr(Observer, operation, pytest.fail)
    for owner, name in ((Pipeline, "collect"), (reservation, "one"), (reservation, "prepare"), (feedback, "tick")):
        monkeypatch.setattr(owner, name, pytest.fail)
    with reserve(queue.configured(), "unrelated", threading.Event()):
        before = snapshot()
        saved = report()
        assert saved == report() and snapshot() == before
        assert saved["stopped_through"] == 5 and saved["committed_micros"] == 8
        assert saved["queue"] == dict(status="observed", limit=2, active=1, waiting=0, oldest_wait_seconds=None)
        assert [r["receipt"] for r in saved["attempts"]] == ["matched"] * 3
        assert not saved["incomplete"]
        assert saved["attempts"][2]["parent_runs"] == [saved["attempts"][0]["run"]]
        assert [r["state"] for r in saved["attempts"]] == ["returned", "untouched", "untouched"]
        assert not saved["orphan_records"] and not saved["unattached_decisions"] and not saved["unattached_launches"]
        older, recent = saved["reservations"]
        assert (older["origin"], recent["origin"]) == ("older", "preceding")
        assert older["observed"] == recent["observed"] == "pending"
        assert (older["binding"], recent["binding"]) == ("digest", "absent")
        assert saved["observations"][-1] == {"position": 5, "status": "superseded"}
        counts = saved["observations"][-2]["counts"]
        assert counts["states"] == {"accepted": 1, "pending": 2} and counts["occupied"] == 3
        assert counts["unoccupied_gaps"] == 1 and set(counts["owner_attested"].values()) == {None}
        private = (original.selection.brief, original.parent.ref, str(tmp_path), "unrelated", "independently verified")
        assert not any(value in json.dumps(saved) for value in private)

    def missing(position, pin):
        if position == 4:
            raise OSError("private input")
        return replay(position, pin)

    monkeypatch.delenv(queue.DIRECTORY_ENV)
    partial_history = report(replay=missing)
    assert partial_history["queue"] == {"status": "unconfigured"}
    assert partial_history["observations"][-2] == {"position": 4, "status": "unavailable"}
    assert all(row["observed"] is None for row in partial_history["reservations"])
    monkeypatch.setenv(queue.DIRECTORY_ENV, str(tmp_path / "missing"))
    assert report()["queue"] == {"status": "unavailable"}
    assert not (tmp_path / "missing").exists()


def test_progress_joins_exact_versions_and_keeps_unattached_commitments(planned, observed_job):
    original, path, prepare = planned
    assert prepare().status == "ready"
    pipeline = original.selection.stage.pipeline
    _, _, second = observed_job(2, "another", revision=3, pending=frozenset({"verify"}))
    assert second()["status"] == "reserved"
    report = partial(
        progress.report,
        observer=prepare.keywords["observer"],
        pipeline=pipeline,
        store=path.parent,
        replay=second.keywords["replay"],
    )
    # Simulate conflicting versions in damaged stores. Only the first has a handoff.
    with pipeline.transaction() as (db, _):
        db.execute(
            """UPDATE decisions SET identity='verify/3', details=json_set(details, '$.assignment_id', 'verify')
               WHERE identity='another/3'"""
        )
        db.execute("UPDATE attempts SET identity='verify/3' WHERE identity='another/3'")
        db.execute(
            """INSERT INTO decisions SELECT 'verify/4', signature, json_set(details, '$.version', 4)
               FROM decisions WHERE identity='verify/3'"""
        )
    saved = report()
    assert saved["incomplete"] and saved["unattached_decisions"] == 1
    assert [a["receipt"] for a in saved["attempts"]] == ["matched", "ambiguous", "ambiguous"]
    claims = {(c["key_digest"], c["version"]): c["binding"] for c in saved["reservations"]}
    key = receipts.prompt_digest("verify")
    assert claims == {(key, 2): "digest", (key, 3): "absent", (key, 4): "absent"}
    assert [claims.get((a["key_digest"], a["version"])) for a in saved["attempts"]] == [None, "digest", "absent"]
    assert saved["committed_micros"] == 12
    with pipeline.transaction() as (db, _):
        db.execute("UPDATE decisions SET identity='verify/04' WHERE identity='verify/4'")
    with pytest.raises(InvalidRequest, match="intact private"):
        report()


@pytest.mark.parametrize("bad", [None, "private malformed handoff"])
def test_progress_reports_invalid_binding_without_dropping_the_claim(planned, bad):
    original, path, prepare = planned
    pipeline = original.selection.stage.pipeline
    with pipeline.transaction() as (db, _):
        db.execute("UPDATE decisions SET details=json_set(details, '$.handoff', ?) WHERE identity='verify/2'", (bad,))
    saved = progress.report(
        observer=prepare.keywords["observer"],
        pipeline=pipeline,
        store=path.parent,
        replay=prepare.keywords["replay"],
    )
    (claim,) = saved["reservations"]
    assert claim["binding"] == "invalid" and saved["incomplete"] and saved["committed_micros"] == 4
    assert saved["attempts"][-1]["receipt"] == "mismatch" and "private malformed" not in json.dumps(saved)


def test_claim_read_matches_only_the_original_plan_and_binding(planned, tmp_path):
    original, path, prepare = planned
    pipeline, claim = original.selection.stage.pipeline, prepare.keywords["claim"]
    read = partial(reservation.inspect_claim, pipeline=pipeline, store=path.parent, claim=claim)
    before = test_swarm.unchanged(path)
    receipt = receipts.fingerprint(receipts.inspect(path))
    assert read() == reservation.ClaimEvidence("planned", receipt, None)
    prepared = prepare()
    assert prepared.status == "ready" and prepared.binding
    history = tables(pipeline.transaction(read_only=True))
    assert read() == reservation.ClaimEvidence("bound", receipt, prepared.binding)
    for changed in (dict(version=3), dict(plan="0" * 64), dict(receipt="0" * 64), dict(run=original.parent.run)):
        with pytest.raises(InvalidRequest):
            read(claim=replace(claim, **changed))
    assert before == test_swarm.unchanged(path) and not queue.tickets()
    assert history == tables(pipeline.transaction(read_only=True))
    moved = path.rename(tmp_path / "original")
    shutil.copytree(moved, path)
    with pytest.raises(InvalidRequest):
        read()


def test_progress_retains_incomplete_disputed_and_orphan_claims(planned, tmp_path):
    original, path, prepare = planned
    pipeline = original.selection.stage.pipeline
    report = partial(
        progress.report,
        observer=prepare.keywords["observer"],
        pipeline=pipeline,
        store=path.parent,
        replay=prepare.keywords["replay"],
    )
    read = partial(reservation.inspect_claim, pipeline=pipeline, store=path.parent, claim=prepare.keywords["claim"])
    parent = path.parent / "north.north"
    alias = path.parent / "north.former"
    path.rename(alias)
    assert report()["attempts"][-1]["receipt"] == "ambiguous"
    alias.rename(tmp_path / "orphan")
    assert report()["attempts"][-1]["receipt"] == "missing"
    path.mkdir(mode=0o700)
    assert report()["attempts"][-1]["receipt"] == "unreadable"
    path.rmdir()
    shutil.copytree(parent, path)
    assert report()["attempts"][-1]["receipt"] == "mismatch"
    shutil.rmtree(path)
    (tmp_path / "orphan").rename(path)
    with pipeline.transaction() as (db, _):
        db.execute("UPDATE attempts SET disputed=1 WHERE run=?", (original.parent.run,))
    assert [r["receipt"] for r in report()["attempts"]] == ["disputed", "mismatch"]
    with pytest.raises(InvalidRequest):
        read()
    with pipeline.transaction() as (db, _):
        db.execute("DELETE FROM attempts WHERE state='planned'")
        db.execute("DELETE FROM decisions WHERE identity='north/1'")
    held = report()
    assert held["incomplete"]
    assert held["unattached_decisions"] == held["unattached_launches"] == 1
    assert held["orphan_records"] == [receipts.prompt_digest("verify")]
    with pytest.raises(InvalidRequest):
        read()
    assert held["attempts"][0]["receipt"] == "unlinked"
    assert held["committed_micros"] == 4 and len(held["reservations"]) == 1
    with pytest.raises(InvalidRequest, match="intact private"):
        report(store=tmp_path / "missing")
    assert not (tmp_path / "missing").exists()


def test_jobs_progress_rebuilds_two_reviewed_vacancies_from_native_returns(job, host, tmp_path, monkeypatch):
    jobs = test_swarm_adapter.load_example("jobs.py")
    pipeline = job["select"]().stage.pipeline
    originals = {"archivist": {"deadline": "Friday", "related": "curator"}, "curator": {"deadline": "Tuesday"}}
    archive = tmp_path / "archive"
    archive.mkdir(mode=0o700)
    cursor = tmp_path / "cursor"
    Observer.create(cursor, "north")
    invoices = dict(planner_micros=0, worker_micros=0)

    def plan(goal, seen):
        invoices["planner_micros"] += 1
        return jobs.propose(goal, seen)

    def replay(position, pin):
        raw = (archive / pin).read_text()
        assert receipts.prompt_digest(raw) == pin
        return jobs.observation(position, pin, **json.loads(raw))

    def capture(position, history):
        # Fictional cumulative invoices for the scripted planner and reader. The ceiling is four per job.
        packet = dict(originals=originals, history=history, **invoices)
        raw = json.dumps(packet, sort_keys=True)
        pin = receipts.prompt_digest(raw)
        (archive / pin).write_text(raw)

        def preview(at, previous):
            current = replay(at, pin)
            return current, feedback.tick(current, plan, previous)

        return Observer(cursor, "north").advance(position, pin, preview, replay)

    class Reader(test_swarm_rollout.Client):
        def failure(self, returncode, stdout):
            invoices["worker_micros"] += 2
            self.reply = stdout.decode()
            return super().failure(returncode, stdout)

    process = launcher.run_process
    reader = Reader()

    def scripted(*args, **kwargs):
        prompt = reader.turns[-1][-1]
        notice = next(source for source in originals.values() if json.dumps(source) in prompt)
        result = json.dumps({"closes": notice["deadline"], "next": notice.get("related")})
        return replace(process(*args, **kwargs), stdout=result.encode())

    monkeypatch.setattr(launcher, "run_process", scripted)
    history = []
    parent = "private:vacancy"
    step = capture(1, history)
    while step.report[0] == "planned":
        (decision,) = step.report[1]
        assert decision.reason == "eligible" and len(history) < 2
        item = decision.proposal
        key = item.assignment.id
        source = replace(
            job["select"](),
            goal=step.snapshot.goal,
            seen=step.snapshot.seen,
            proposal=item,
            stage=Stage(pipeline, "extract", "reader-v1", {key: (parent,)}),
            brief=json.dumps(originals[key]),
        )
        select = partial(lambda choice: choice, source)
        if history:
            assert offer(job, select=select, client=reader, authorize=lambda _: False)["status"] == "refused"
            assert host.count("start") == 1 and len(pipeline.report()["attempts"]) == 1
        sent = offer(job, select=select, client=reader)
        assert sent["status"] == "returned"
        checked = jobs.review(item, reader.reply, originals)
        parent = reservation.parent_ref(checked)
        link = PrivateOutput(sent["run"], key, item.assignment.version, parent)
        assert not pipeline.collect(job["store"] / sent["record"], private=[link])
        history.append((item.dump(), reader.reply))
        step = capture(len(history) + 1, history)

    assert step.report == ("idle", ()) and host.count("start") == 2
    one, two = pipeline.report()["attempts"]
    assert [one["assignment_id"], two["assignment_id"]] == ["archivist", "curator"]
    assert pipeline.report()["outputs"][two["parents"][0]]["run"] == one["run"]
    first_record, _ = history[0]
    rejected = jobs.observation(
        2,
        "untrusted",
        originals,
        [(first_record, json.dumps({"closes": "Monday", "next": "curator"}))],
        planner_micros=1,
        worker_micros=0,
    )
    assert not rejected.seen.gaps and rejected.seen.held == {"archivist"}
    with pytest.raises(InvalidRequest):
        replace(step.snapshot, verified_units=3)
    with pytest.raises(InvalidRequest):
        replace(step.snapshot, worker_micros=False)
    test_swarm.offline(monkeypatch)
    monkeypatch.setattr(jobs, "propose", pytest.fail)
    report = partial(
        progress.report,
        observer=Observer(cursor, "north"),
        pipeline=Pipeline(tmp_path / "jobs", "north", "jobs"),
        store=job["store"],
        replay=replay,
    )
    result = report()
    assert [row["receipt"] for row in result["attempts"]] == ["matched", "matched"]
    assert result["attempts"][1]["parent_runs"] == [one["run"]]
    assert not result["reservations"] and result["committed_micros"] == 0
    cuts = [row["counts"] for row in result["observations"]]
    assert [row["occupied"] for row in cuts] == [0, 1, 2]
    assert [row["unoccupied_gaps"] for row in cuts] == [1, 1, 0]
    assert [row["owner_attested"]["verified_units"] for row in cuts] == [0, 1, 2]
    assert cuts[-1]["owner_attested"] == dict(
        verified_units=2, total_units=2, human_handoffs=0, planner_micros=2, worker_micros=4
    )
    changed = report(replay=lambda at, pin: replace(replay(at, pin), human_handoffs=1))
    assert all(row["status"] == "mismatch" and "counts" not in row for row in changed["observations"])
    assert result["attempts"][1]["excluded_outputs"] == 0
    with pipeline.transaction() as (db, _):
        db.execute("UPDATE outputs SET exclusion='unverified_reads' WHERE run=?", (two["run"],))
    held = report()["attempts"][1]
    assert held["receipt"] == "matched" and held["excluded_outputs"] == 1
    with pipeline.transaction() as (db, _):
        db.execute("DELETE FROM outputs WHERE run=?", (one["run"],))
    assert report()["attempts"][1]["receipt"] == "mismatch"


def worker(prepare):
    prepared = prepare()
    assert prepared.status == "ready"
    return partial(
        execution.one,
        **prepare.keywords,
        bearer=test_swarm_rollout.LOGIN,
        binding=prepared.binding,
        client=test_swarm_rollout.Client(),
    )


def test_one_prepared_vacancy_consumes_its_original_attempt_and_replays_only_the_receipt(producer, host, tmp_path):
    original, path, prepare = plan_child(producer)
    pipeline, claim = original.selection.stage.pipeline, prepare.keywords["claim"]
    before = path.stat(), (path / receipts.RUN_LOG).stat()
    execute = worker(prepare)
    _, _, pending = producer(2, revision=3, pending=frozenset({claim.key}), free_slots=1, remaining_micros=4)
    phases = []

    def grant(request):
        phases.append((request, queue.tickets()))
        return True

    execute.keywords.update(
        position=2, pin=pending.keywords["pin"], max_pending=1, max_pending_micros=4, authorize=grant
    )
    result = execute()
    assert result["status"] == "returned" and result["starts"] == 1 and result["reviewed"] is False
    identity = result["key"], result["version"], result["run"], result["pipeline"]
    assert identity == ("verify", 2, claim.run, claim.pipeline)
    assert [r.phase for r, _ in phases] == ["reserve", "reserve", "admit", "admit", "start", "start"]
    for request, tickets in phases:
        assert request.assignment.claim == claim and request.binding == result["binding"]
        assert request.assignment.current.seen.pending == {claim.key} and request.assignment.request.offer == original
        if request.phase == "reserve":
            assert request.ticket is None and not tickets
        else:
            (ticket,) = tickets
            assert (request.ticket, "active") == (ticket["id"], ticket["state"])
    assert not queue.tickets()
    assert before[0].st_ino == path.stat().st_ino and before[1].st_ino == (path / receipts.RUN_LOG).stat().st_ino
    assert reservation.origin_digest(path) == claim.receipt
    saved = receipts.inspect(path)
    (seat,) = saved["seats"]
    ((_, model, prompt),) = execute.keywords["client"].turns
    assert model == "old" and original.selection.brief in prompt
    assert seat["assignment"] == receipts.prompt_digest(prompt)
    assert seat["assignment_version"] == 2 and seat["policy_revision"] == claim.plan
    parent, child = pipeline.report()["attempts"]
    assert child["execution"] == result["receipt"] == receipts.fingerprint(saved)
    assert child["output"] == result["output"] == hashlib.sha256(b"ok").hexdigest()
    assert child["consumed"] == child["handoff"] == result["binding"] and child["record_digest"] == claim.receipt
    assert child["reservation"]["parent"]["run"] == parent["run"] and child["state"] == "returned"
    assert pipeline.report()["descendants"] == 1  # The worker cannot accept its own answer.
    for secret in (test_swarm_rollout.LOGIN, original.selection.brief, "approved-pool", original.parent.ref):
        assert secret not in json.dumps(result)
    report = progress.report(
        observer=Observer(tmp_path / "cursor", "north"),
        pipeline=pipeline,
        store=path.parent,
        replay=pending.keywords["replay"],
    )
    assert not report["incomplete"] and not report["reservations"] and report["committed_micros"] == 0
    assert report["attempts"][-1]["parent_runs"] == [parent["run"]]
    received = result | {"status": "replayed", "starts": 0}
    reopened = Pipeline(pipeline.directory, pipeline.workspace, pipeline.run)
    proof = dict(pipeline=reopened, store=path.parent, claim=claim, binding=result["binding"])
    assert execution.receipt(**proof) == execution.recover(**proof) == received
    assert execute(authorize=pytest.fail) == received and prepare().status == "held"
    assert host.count("start") == host.count("claim_alias") == 2
    assert not reopened.collect(path, private=[PrivateOutput(claim.run, claim.key, claim.version, "private:checked")])
    _, _, book = producer(3, "next", revision=4, pending=frozenset({claim.key}))
    assert book(max_pending=1, max_pending_micros=4)["status"] == "reserved"


def test_execution_requires_preparation_and_current_authority_before_any_external_action(producer, host):
    original, path, prepare = plan_child(producer)
    client = test_swarm_rollout.Client()
    run = partial(execution.one, **prepare.keywords, bearer=test_swarm_rollout.LOGIN, client=client)
    before = list(host), test_swarm.unchanged(path)
    assert run(binding="0" * 64)["status"] == "held"
    assert "handoff" not in original.selection.stage.pipeline.report()["attempts"][-1]
    bound = prepare().binding
    run.keywords["binding"] = bound
    for changes in (
        dict(binding="1" * 64),
        dict(claim=replace(prepare.keywords["claim"], version=True)),
        dict(host="https://other.invalid"),
        dict(model="other"),
        dict(account="other"),
        dict(authorize=lambda _: 1),
        dict(now=lambda: original.selection.expires),
        dict(select=lambda *_: replace(original, selection=replace(original.selection, brief="changed"))),
    ):
        assert run(**changes)["status"] == "held"
    assert run(max_pending=0)["status"] == "queue_full"
    assert run(max_pending_micros=3)["status"] == "budget_exhausted"
    stop = threading.Event()
    stop.set()
    assert run(stop=stop)["status"] == "stopped"
    assert run()["status"] == "stopped"
    assert before == (host, test_swarm.unchanged(path)) and not client.prepared and not queue.tickets()
    assert "consumed" not in original.selection.stage.pipeline.report()["attempts"][-1]


@pytest.mark.parametrize("where", ["admit", "start"])
def test_late_revocation_holds_a_consumed_reservation_without_reopening_the_seat(producer, host, where):
    original, path, prepare = plan_child(producer)
    run = worker(prepare)
    result = run(authorize=lambda request: request.phase != where)
    assert result["status"] == "held" and result["starts"] == 0
    assert host.count("claim_alias") == (1 if where == "admit" else 2)
    assert host.count("start") == 1 and not queue.tickets()
    before = list(host), test_swarm.unchanged(path)
    assert run()["status"] == "held" and before == (host, test_swarm.unchanged(path))
    pipeline = original.selection.stage.pipeline
    with pytest.raises(InvalidRequest, match="planned reservation"):
        pipeline.collect(path)
    assert pipeline.report()["attempts"][-1]["consumed"] == run.keywords["binding"]
    closed = execution.settle_not_started(
        pipeline=pipeline,
        store=path.parent,
        claim=prepare.keywords["claim"],
        binding=run.keywords["binding"],
        authorize=lambda _: True,
    )
    assert closed["status"] == "not_started" and closed["starts"] == 0
    assert run()["status"] == "not_started" and before == (host, test_swarm.unchanged(path))


def test_lost_terminal_reply_recovers_only_the_original_complete_execution(producer, host, monkeypatch):
    original, path, prepare = plan_child(producer)
    run = worker(prepare)
    pipeline = original.selection.stage.pipeline
    proof = dict(pipeline=pipeline, store=path.parent, claim=prepare.keywords["claim"], binding=run.keywords["binding"])

    def interrupt(**kwargs):
        raise OSError("lost reply")

    with monkeypatch.context() as patch:
        patch.setattr(execution, "recover", interrupt)
        lost = run()
    assert lost["status"] == "held" and lost["starts"] == 1
    assert receipts.inspect(path)["run"]["state"] == "finished" and execution.receipt(**proof)["status"] == "held"
    read = partial(reservation.inspect_claim, pipeline=pipeline, store=path.parent, claim=proof["claim"])
    history = tables(pipeline.transaction(read_only=True))
    pending = read()
    assert pending.status == "consumed" and pending.binding == proof["binding"]
    assert pending.receipt == receipts.fingerprint(receipts.inspect(path))
    assert tables(pipeline.transaction(read_only=True)) == history and execution.receipt(**proof)["status"] == "held"
    assert execution.recover(**(proof | {"binding": "0" * 64}))["status"] == "held"
    first = execution.recover(**proof)
    assert first["status"] == "replayed" and first["starts"] == 0 and execution.receipt(**proof) == first
    assert read() == replace(pending, status="returned") and pending.output == first["output"]
    assert run() == first and host.count("start") == 2
    (path / "intact-1").unlink()
    assert execution.recover(**proof)["status"] == run()["status"] == "held"
    _, _, book = producer(2, "next", revision=3, pending=frozenset({"verify"}))
    assert book(max_pending=1)["status"] == "queue_full" and host.count("start") == 2


def test_missing_process_reply_does_not_repeat_the_worker_or_poison_healthy_work(producer, host, monkeypatch):
    original, path, prepare = plan_child(producer)
    pipeline = original.selection.stage.pipeline
    run = worker(prepare)
    started = launcher.run_process

    def lost(*args, **kwargs):
        started(*args, **kwargs)
        raise OSError("private reply")

    with monkeypatch.context() as patch:
        patch.setattr(launcher, "run_process", lost)
        result = run()
    assert result == {"status": "held", "starts": None, "reviewed": False}
    assert receipts.inspect(path)["seats"][0]["state"] == "may_have_started"
    assert run()["starts"] == 0 and host.count("start") == 2 and not queue.tickets()
    refused = execution.settle_not_started(
        pipeline=pipeline,
        store=path.parent,
        claim=prepare.keywords["claim"],
        binding=run.keywords["binding"],
        authorize=pytest.fail,
    )
    assert refused["status"] == "held"
    _, _, other = plan_child(producer, 2, "other", revision=3, uncertain=frozenset({"verify"}))
    assert worker(other)()["status"] == "returned" and host.count("start") == 3
    report = progress.report(
        observer=other.keywords["observer"], pipeline=pipeline, store=path.parent, replay=other.keywords["replay"]
    )
    assert report["incomplete"] and report["committed_micros"] == 4
    assert [item["receipt"] for item in report["attempts"]] == ["matched", "uncertain", "matched"]
    assert report["reservations"][0]["observed"] == "uncertain"


def test_competing_executor_cannot_reuse_a_claim_with_an_active_ticket(producer, host, monkeypatch):
    original, path, prepare = plan_child(producer)
    run = worker(prepare)
    entered, finish = threading.Event(), threading.Event()
    process = launcher.run_process

    def wait_for_reply(*args, **kwargs):
        entered.set()
        assert finish.wait(10)
        return process(*args, **kwargs)

    monkeypatch.setattr(launcher, "run_process", wait_for_reply)
    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(run)
        try:
            assert entered.wait(10)
            assert len(queue.tickets()) == 1 and host.count("claim_alias") == 2
            assert run(authorize=pytest.fail) == {"status": "held", "starts": 0, "reviewed": False}
            assert len(original.selection.stage.pipeline.report()["attempts"]) == 2
            assert receipts.inspect(path)["seats"][0]["state"] == "may_have_started"
        finally:
            finish.set()
        assert running.result(timeout=10)["status"] == "returned"
    assert run()["status"] == "replayed" and not queue.tickets() and host.count("start") == 2


def test_settlement_cannot_collect_a_copy_or_accept_a_changed_output_or_another_alias(producer, tmp_path):
    original, path, prepare = plan_child(producer)
    run = worker(prepare)
    result = run()
    assert result["status"] == "returned"
    pipeline = original.selection.stage.pipeline
    read = partial(reservation.inspect_claim, pipeline=pipeline, store=path.parent, claim=prepare.keywords["claim"])
    copy = shutil.copytree(path, tmp_path / "copy")
    with pytest.raises(InvalidRequest, match="settled reservation"):
        pipeline.collect(copy)
    with pipeline.transaction() as (db, _):
        db.execute(
            "UPDATE decisions SET details=json_set(details, '$.output', ?) WHERE identity='verify/2'",
            ("0" * 64,),
        )
    with pytest.raises(InvalidRequest):
        read()
    assert run()["status"] == "held"
    with pytest.raises(InvalidRequest, match="settled reservation"):
        pipeline.collect(path)
    with pipeline.transaction() as (db, _):
        db.execute(
            "UPDATE decisions SET details=json_set(details, '$.output', ?) WHERE identity='verify/2'",
            (result["output"],),
        )
        db.execute(
            """INSERT INTO decisions SELECT 'former/3', signature, json_set(details, '$.assignment_id', 'former')
               FROM decisions WHERE identity='verify/2'"""
        )
    with pytest.raises(InvalidRequest):
        read()
    assert run()["status"] == "held"
    with pytest.raises(InvalidRequest, match="settled reservation"):
        pipeline.collect(path)


@pytest.mark.parametrize("window", ["unchanged_wake", "stop_at_admission"])
def test_proven_nonstart_frees_capacity_only_under_its_own_grant(producer, host, monkeypatch, window):
    original, path, prepare = plan_child(producer)
    run = worker(prepare)
    observer, replay = run.keywords["observer"], run.keywords["replay"]
    pipeline = original.selection.stage.pipeline
    claim, binding = run.keywords["claim"], run.keywords["binding"]
    proof = dict(pipeline=pipeline, store=path.parent, claim=claim, binding=binding)
    report = partial(progress.report, pipeline=pipeline, observer=observer, store=path.parent, replay=replay)
    observed = []
    admit = receipts.Recorder.admit

    def stop_after_admission(recorder, number):
        admit(recorder, number)
        observed.append(queue.tickets()[0]["state"])
        run.keywords["stop"].set()

    @contextmanager
    def advance_while_waiting(shared, workspace, stop, entered, *, halted):
        def waiting(ticket):
            entered(ticket)
            observed.append(queue.tickets()[0]["state"])
            wake = observer.advance(2, run.keywords["pin"], pytest.fail, replay)
            observed.append(wake.status)

        with reserve(shared, workspace, stop, waiting, halted=halted) as capacity:
            yield capacity

    with monkeypatch.context() as patch:
        if window == "unchanged_wake":
            patch.setattr(queue, "reserve", advance_while_waiting)
        else:
            patch.setattr(receipts.Recorder, "admit", stop_after_admission)
        assert run()["status"] == "held"
    assert observed == (["waiting", "unchanged"] if window == "unchanged_wake" else ["active"])
    saved = receipts.inspect(path)
    assert saved["run"]["state"] == "finished" and saved["seats"][0]["outcome"] == "not_started"
    assert host.count("start") == host.count("claim_alias") == 1 and not queue.tickets()
    assert execution.recover(**proof)["status"] == "held" and report()["committed_micros"] == 4
    read = partial(reservation.inspect_claim, pipeline=pipeline, store=path.parent, claim=claim)
    assert read().status == "consumed"
    assert execution.settle_not_started(**proof, authorize=lambda _: 1)["status"] == "held"
    assert report()["committed_micros"] == 4
    grants = []

    def authorize(request):
        grants.append(request)
        return request.receipt == receipts.fingerprint(saved) and request.claim == claim and request.binding == binding

    final = execution.settle_not_started(**proof, authorize=authorize)
    assert len(grants) == 1 and final["status"] == "not_started" and final["starts"] == 0
    assert final["state"] == ("untouched" if window == "unchanged_wake" else "admitted")
    assert read() == reservation.ClaimEvidence("not_started", final["receipt"], binding)
    assert "output" not in final and not final["reviewed"]
    assert execution.receipt(**proof) == execution.recover(**proof) == final
    assert execution.settle_not_started(**proof, authorize=pytest.fail) == final
    child = pipeline.report()["attempts"][-1]
    assert child["not_started"] == final["receipt"] and child["consumed"] == binding
    assert "execution" not in child and child["outcome"] == "not_started"
    released = report()
    assert not released["incomplete"] and released["committed_micros"] == 0 and not released["reservations"]
    assert run(position=2 if window == "unchanged_wake" else 1, stop=threading.Event())["starts"] == 0
    assert host.count("start") == 1
    _, _, book = producer(3, "different", revision=3, held=frozenset({claim.key}))
    assert book(max_pending=1, max_pending_micros=4)["status"] == "reserved"


def test_map_survey_uses_the_same_prepared_execution_and_recovery(job, host, tmp_path, monkeypatch):
    maps = Pipeline.create(tmp_path / "maps", "atlas", "surveys")
    maps.intake("legend", "private:legend")
    goal = replace(
        DEMO.GOAL,
        objective="Check fictional trail maps.",
        instruction="Identify the trail symbol.",
        reviewer="cartographer",
        policy=Policy("map-v1", tools=(), conversation="conv_f1"),
    )
    seen = replace(
        DEMO.SEEN,
        revision=1,
        gaps=(planning.Gap("symbol", (), (), "read"),),
        reviewers=frozenset({"cartographer"}),
        held=frozenset(),
    )
    source = dispatch.Selection(
        goal=goal,
        seen=seen,
        proposal=next(DEMO.propose(goal, seen)),
        stage=Stage(maps, "read", "legend-v1", {"symbol": ("private:legend",)}),
        expires=NOW + timedelta(minutes=5),
        brief="A triangle marks a summit.",
    )
    call = launcher.remote.call

    def atlas(base, bearer, tool, arguments):
        response = call(base, bearer, tool, arguments)
        return response | {"workspace": "atlas"} if tool == "whoami" else response

    monkeypatch.setattr(launcher.remote, "call", atlas)
    wake = reviewed_source(job | {"select": lambda: source}, host, tmp_path, "verified summit symbol")
    _, path, prepare = plan_child(wake, key="trail")
    run = worker(prepare)
    result = run()
    assert result["status"] == "returned" and result["key"] == "trail" and path.name == "atlas.trail"
    assert "triangle" in run.keywords["client"].turns[0][2]
    recovered = execution.recover(
        pipeline=maps, store=path.parent, claim=prepare.keywords["claim"], binding=run.keywords["binding"]
    )
    assert recovered == result | {"status": "replayed", "starts": 0}
    assert host.count("start") == 2 and not queue.tickets()


@pytest.mark.parametrize("failure", ["rate_limited", "host_unreachable", "local_setup", "busy_queue"])
def test_refusal_before_start_releases_only_pending_capacity_with_a_grant(producer, host, monkeypatch, failure):
    original, path, prepare = plan_child(producer)
    run = worker(prepare)
    pipeline, claim = original.selection.stage.pipeline, run.keywords["claim"]
    proof = dict(pipeline=pipeline, store=path.parent, claim=claim, binding=run.keywords["binding"])
    report = partial(
        progress.report,
        pipeline=pipeline,
        store=path.parent,
        observer=run.keywords["observer"],
        replay=run.keywords["replay"],
    )
    call, observed = launcher.remote.call, queue._observed

    def refuse(base, bearer, tool, arguments):
        if tool == "claim_alias":
            host.append(tool)
            raise launcher.remote.RemoteRefusal(failure, "private refusal")
        return call(base, bearer, tool, arguments)

    def busy():
        active = observed()
        if active[1]:
            raise queue.Unavailable("busy")
        return active

    with monkeypatch.context() as patch:
        if failure == "local_setup":
            patch.setattr(launcher, "_seat_files", lambda *_: None)
        elif failure == "busy_queue":
            patch.setattr(queue, "_observed", busy)
        else:
            patch.setattr(launcher.remote, "call", refuse)
        assert run()["status"] == "held"
    before = list(host), test_swarm.unchanged(path)
    assert host.count("claim_alias") == (1 if failure == "busy_queue" else 2) and host.count("start") == 1
    saved = receipts.inspect(path)
    (seat,) = saved["seats"]
    assert saved["run"]["state"] == "finished" and seat["assignment"] is None
    if failure == "busy_queue":
        assert seat["outcome"] == "not_started"
    else:
        assert seat["reason"] == failure and seat["outcome"] == ("failed" if failure == "local_setup" else "refused")
    assert execution.settle_not_started(**proof, authorize=lambda _: False)["status"] == "held"
    read = partial(reservation.inspect_claim, pipeline=pipeline, store=path.parent, claim=claim)
    assert read().status == "consumed"
    assert execution.settle_not_started(**proof, authorize=lambda _: 1)["status"] == "held"
    assert report()["committed_micros"] == 4
    released = execution.settle_not_started(**proof, authorize=lambda request: request.outcome == seat["outcome"])
    assert released["status"] == "not_started" and released["outcome"] == seat["outcome"]
    assert released == execution.receipt(**proof) == execution.recover(**proof) == run()
    assert report()["committed_micros"] == 0 and not report()["incomplete"]
    assert before == (host, test_swarm.unchanged(path)) and not queue.tickets()


@pytest.mark.parametrize("window", ["whoami", "prepare", "post_commit_stop", "post_commit_loss"])
def test_abandoned_setup_can_settle_only_after_the_supervisor_lock_is_free(producer, host, monkeypatch, window):
    original, path, prepare = plan_child(producer)
    run = worker(prepare)
    pipeline = original.selection.stage.pipeline
    claim = run.keywords["claim"]
    proof = dict(pipeline=pipeline, store=path.parent, claim=claim, binding=run.keywords["binding"])
    entered, leave = threading.Event(), threading.Event()
    before = test_swarm.unchanged(path)
    transaction = Pipeline.transaction

    def interrupted(*args, **kwargs):
        entered.set()
        assert leave.wait(10)
        if window == "post_commit_stop":
            run.keywords["stop"].set()
            return
        raise OSError("lost setup")

    @contextmanager
    def pause_after_commit(self, **kwargs):
        with transaction(self, **kwargs) as pair:
            yield pair
        if not entered.is_set() and not kwargs.get("read_only"):
            interrupted()

    with monkeypatch.context() as patch, ThreadPoolExecutor(1) as pool:
        if window == "prepare":
            patch.setattr(run.keywords["client"], "prepare", interrupted)
        elif window == "whoami":
            patch.setattr(launcher.remote, "call", interrupted)
        else:
            patch.setattr(Pipeline, "transaction", pause_after_commit)
        pending = pool.submit(run)
        try:
            assert entered.wait(10)
            assert pipeline.report()["attempts"][-1]["consumed"] == proof["binding"]
            assert execution.settle_not_started(**proof, authorize=pytest.fail)["status"] == "held"
        finally:
            leave.set()
        assert pending.result(timeout=10)["starts"] == 0
    calls = list(host)
    assert receipts.inspect(path)["run"]["state"] == "unfinished" and before == test_swarm.unchanged(path)
    assert execution.recover(**proof)["status"] == "held"
    assert execution.settle_not_started(**proof, authorize=lambda _: False)["status"] == "held"
    closed = execution.settle_not_started(**proof, authorize=lambda _: True)
    assert closed["status"] == "not_started" and closed["outcome"] is None and closed["state"] == "untouched"
    assert closed == execution.receipt(**proof) == execution.recover(**proof)
    assert pipeline.report()["attempts"][-1]["outcome"] is None
    report = progress.report(
        pipeline=pipeline, store=path.parent, observer=run.keywords["observer"], replay=run.keywords["replay"]
    )
    assert report["committed_micros"] == 0 and not report["incomplete"]
    assert run()["starts"] == 0 and before == test_swarm.unchanged(path) and calls == host


@pytest.mark.parametrize("fault", ["granted", "missing", "damaged"])
def test_process_clearance_or_incomplete_marker_evidence_prevents_release(producer, monkeypatch, fault):
    from baton.clients.failure import Category, TransportError

    original, path, prepare = plan_child(producer)
    run = worker(prepare)
    pipeline = original.selection.stage.pipeline
    claim = run.keywords["claim"]
    proof = dict(pipeline=pipeline, store=path.parent, claim=claim, binding=run.keywords["binding"])

    def failed(*args, **kwargs):
        raise TransportError(Category.AUTHENTICATION, "private")

    if fault == "granted":
        monkeypatch.setattr(launcher, "run_process", failed)
        assert run()["status"] == "held" and receipts.inspect(path)["seats"][0]["reason"] == "client_not_started"
        assert pipeline.report()["attempts"][-1]["clearance"] == 1
    elif fault == "missing":
        assert run(authorize=lambda request: request.phase != "start")["status"] == "held"
        (path / "sends-1.jsonl").unlink()
    else:
        outcome = receipts.Recorder.outcome

        def damaged(recorder, number, receipt):
            kept = outcome(recorder, number, receipt)
            with (path / "sends-1.jsonl").open("ab") as stream:
                stream.write(b"{}\n")
            return kept

        monkeypatch.setattr(receipts.Recorder, "outcome", damaged)
        result = run(authorize=lambda request: request.phase != "start")
        (seat,) = receipts.inspect(path)["seats"]
        assert (seat["state"], seat["outcome"]) == ("may_have_started", "not_started")
        assert result["status"] == "held" and result["starts"] is None
    assert execution.settle_not_started(**proof, authorize=pytest.fail)["status"] == "held"
    assert "not_started" not in pipeline.report()["attempts"][-1]
    assert execution.receipt(**proof)["status"] == run()["status"] == "held"


@pytest.fixture
def recurring(tmp_path, job, host, monkeypatch):
    monkeypatch.setattr(launcher, "run_process", native.run_process)
    monkeypatch.setattr(job["client"], "turn", lambda *args: Turn(["/bin/true"], {}, b""))
    choice = job["select"]()
    observer = Observer.create(tmp_path / "watch", "north")
    controls = standing.Controls(observer, lambda *args: "successor", lambda w, s: (choice.goal, "v1"), job["now"])
    spec = standing.Spec("vacancies", "reader", "listings", "changes", 1, 1)
    controls.change("jobs", "create", spec=spec, reason="watch")
    pipeline = choice.stage.pipeline
    state = SimpleNamespace(controls=controls, pipeline=pipeline, spec=spec, choice=choice, outstanding={}, scoped=None)

    def pick(selected=None):
        def source(item):
            current = selected or state.choice
            return standing.Evidence(
                snapshot=feedback.Snapshot(1, current.goal, current.seen, (), False),
                expires=current.expires,
                outstanding=state.outstanding,
                aliases={current.key: current.aliases},
                scoped=state.scoped,
            )

        current = selected or state.choice
        batch = next(controls.previews(source, DEMO.propose, native=(pipeline, job["store"])))
        return replace(current, standing=batch) if batch.proposals else None

    state.pick = pick
    state.report = partial(
        progress.report, observer=observer, pipeline=pipeline, store=job["store"], replay=pytest.fail
    )
    return state


def test_standing_vacancy_keeps_the_original_decision_after_retirement(recurring, job):
    choice = recurring.pick()
    result = offer(job, select=lambda: choice)
    assert result["status"] == "returned", result
    recurring.controls.change("jobs", "retire", expected=1, reason="done")
    (attempt,) = recurring.report()["attempts"]
    assert attempt["phase"] == "awaiting_review" and attempt["standing"]["revision"] == 1
    assert offer(job, select=lambda: choice)["status"] == "held"
    seen = choice.seen
    report = recurring.report(scoped={"jobs": seen})
    assert report["standing"]["jobs"] == {
        "state": "retired",
        "revision": 2,
        "outstanding": 1,
        "deferred": [receipts.prompt_digest("spare")],
    }
    assert report["committed_micros"] == 4
    for phase in ("held", "uncertain", "accepted"):
        latest = replace(seen, **{phase: frozenset({choice.key})})
        report = recurring.report(scoped={"jobs": latest})
        assert report["attempts"][0]["phase"] == phase
        assert report["standing"]["jobs"]["outstanding"] == int(phase != "accepted")
    # A returned seat can outlive the supervisor that would have finished the run.
    log = job["store"] / result["record"] / receipts.RUN_LOG
    original = log.read_bytes()
    log.write_bytes(b"".join(original.splitlines(keepends=True)[:-1]))
    assert receipts.inspect(log.parent)["run"]["state"] == "unfinished"
    report = recurring.report(scoped={"jobs": latest})
    assert report["attempts"][0]["phase"] == "uncertain" and report["committed_micros"] == 4
    log.write_bytes(original)
    # A changed private attribution can no longer release capacity, even with a trusted review.
    with recurring.pipeline.transaction() as (db, _):
        db.execute("UPDATE decisions SET details=json_set(details,'$.standing.revision',2)")
    report = recurring.report(scoped={"jobs": latest})
    assert report["attempts"][0]["phase"] == "uncertain" and report["incomplete"]


@pytest.mark.parametrize("disposition", ["failed", "rejected", "accepted"])
def test_standing_terminal_review_releases_one_slot_across_scopes(recurring, job, monkeypatch, disposition):
    first = recurring.pick(vacancy(recurring.pipeline, "a", aliases=frozenset({"old"})))
    if disposition == "failed":
        monkeypatch.setattr(job["client"], "turn", lambda *_: Turn(["/bin/false"], {}, b""))
        job["client"].problem = "other"
    result = offer(job, select=lambda: first)
    assert result["state"] == "returned"
    assert result["outcome"] == ("failed" if disposition == "failed" else "completed")
    following = vacancy(recurring.pipeline, "b")
    following = replace(following, seen=replace(following.seen, free_slots=1, remaining_micros=4))
    assert recurring.pick(following) is None
    report = recurring.report()
    assert report["attempts"][0]["phase"] == ("held" if disposition == "failed" else "awaiting_review")
    assert report["committed_micros"] == 4

    # The adapter has reconciled a failure or received an independent review.
    accepted = frozenset({"a"}) if disposition == "accepted" else frozenset()
    settled = replace(following.seen, completed=frozenset({"a"}), accepted=accepted)
    if disposition == "failed":
        assert recurring.pick(replace(following, seen=replace(settled, accepted=settled.completed))) is None
    same = recurring.pick(replace(following, seen=settled))
    assert same is not None and same.standing.proposals == (following.proposal,)
    recurring.controls.change("jobs", "retire", expected=1, reason="handoff")
    recurring.controls.change("new", "create", spec=replace(recurring.spec, scope="elsewhere"), reason="watch")
    assert "a" not in following.seen.occupied()
    recurring.scoped = {"jobs": settled, "new": following.seen}
    report = recurring.report(scoped=recurring.scoped)
    assert report["attempts"][0]["phase"] == ("accepted" if accepted else "closed")
    assert report["standing"]["jobs"]["outstanding"] == report["committed_micros"] == 0
    selected = recurring.pick(following)
    assert selected is not None and selected.standing.item.id == "new"
    for key in ("a", "old"):
        assert offer(job, select=lambda k=key: vacancy(recurring.pipeline, k, revision=2))["status"] == "held"
        # A stale acceptance in the new scope cannot overrule the origin's decision.
        gap = replace(following.seen.gaps[0], dependencies=(key,))
        dependent = replace(following.seen, gaps=(gap,), accepted=frozenset({key}))
        recurring.scoped["new"] = dependent
        assert bool(recurring.pick(replace(following, seen=dependent))) == bool(accepted)
    recurring.scoped["new"] = following.seen

    # A newly observed hold under a sealed alias must also win at booking.
    for field in ("pending", "held", "uncertain"):
        recurring.scoped["jobs"] = replace(settled, **{field: frozenset({"old"})})
        assert recurring.report(scoped=recurring.scoped)["committed_micros"] == 4
        assert offer(job, select=lambda: selected)["status"] == "held"
    assert len(recurring.pipeline.report()["attempts"]) == 1
    recurring.scoped["jobs"] = settled
    job["client"].problem = None
    monkeypatch.setattr(job["client"], "turn", lambda *_: Turn(["/bin/true"], {}, b""))
    assert offer(job, select=lambda: selected)["status"] == "returned"
    assert recurring.report(scoped=recurring.scoped)["committed_micros"] == 4


def test_standing_scoped_review_cannot_fall_back_to_a_different_origin(recurring, job):
    first = recurring.pick()
    assert offer(job, select=lambda: first)["status"] == "returned"
    recurring.controls.change("jobs", "retire", expected=1, reason="handoff")
    recurring.controls.change("new", "create", spec=recurring.spec, reason="watch")
    next_job = vacancy(recurring.pipeline, "other")
    seen = replace(next_job.seen, free_slots=1, accepted=frozenset({first.key}))
    next_job = replace(next_job, seen=seen)
    recurring.scoped = {"new": seen}
    assert recurring.pick(next_job) is None
    assert recurring.report(scoped=recurring.scoped)["committed_micros"] == 4
    recurring.scoped["jobs"] = replace(seen, workspace="elsewhere")
    with pytest.raises(InvalidRequest):
        recurring.pick(next_job)
    recurring.scoped = {"jobs": seen, "new": first.seen}
    with pytest.raises(InvalidRequest):
        recurring.pick(next_job)
    recurring.scoped["new"] = seen
    selected = recurring.pick(next_job)
    assert selected is not None
    recurring.scoped = None
    assert offer(job, select=lambda: selected)["status"] == "held"
    assert len(recurring.pipeline.report()["attempts"]) == 1


@pytest.mark.parametrize("limit", ["assignment", "workspace", "budget"])
def test_standing_competing_writers_cannot_spend_the_last_slot_twice(recurring, job, host, limit):
    choices = []
    for key in ("a", "b"):
        choice = vacancy(recurring.pipeline, key)
        if limit != "assignment":
            recurring.controls.change(
                key, "create", spec=replace(recurring.spec, priority=len(choices) + 2), reason="overlap"
            )
            limits = {"free_slots": 1} if limit == "workspace" else {"remaining_micros": 4}
            choice = replace(choice, seen=replace(choice.seen, **limits))
        choices.append(recurring.pick(choice))
    together = threading.Barrier(2)

    def worker(choice):
        together.wait(timeout=5)
        return offer(job, select=lambda: choice)

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(worker, choices))
    assert sorted(result["status"] for result in results) == ["held", "returned"]
    assert host.count("claim_alias") == 1
    (attempt,) = recurring.pipeline.report()["attempts"]
    if limit != "assignment":
        assert attempt["standing"]["id"] == attempt["assignment_id"]
        return
    assert attempt["standing"]["id"] == "jobs"
    recurring.controls.change("jobs", "revise", spec=replace(recurring.spec, priority=2), expected=1, reason="urgent")
    assert recurring.pick() is None
    recurring.controls.change("jobs", "revise", spec=replace(recurring.spec, max_open=2), expected=2, reason="more")
    recurring.choice = replace(recurring.choice, seen=replace(recurring.choice.seen, remaining_micros=7))
    assert recurring.pick() is None
    recurring.choice = job["select"]()
    assert recurring.pick() is not None


def test_standing_waiter_withdraws_without_admission_and_cannot_retry_an_alias(recurring, job, shared_queue, host):
    (shared_queue / "limit").write_text("1\n")
    choice = recurring.pick(vacancy(recurring.pipeline, aliases=frozenset({"old"})))
    with ThreadPoolExecutor(1) as pool, queue.reserve(queue.configured(), "busy", threading.Event()):
        call = pool.submit(offer, job, select=lambda: choice)
        deadline = time.monotonic() + 5
        while not list(shared_queue.glob("waiting.*.seat")):
            if call.done() or time.monotonic() >= deadline:
                job["stop"].set()
                pytest.fail("no waiting ticket")
            time.sleep(0.01)
        assert recurring.report()["attempts"][0]["phase"] == "pending"
        recurring.controls.change("jobs", "pause", expected=1, reason="stop waiting")
        assert call.result(timeout=5)["outcome"] == "not_started"
        assert len(queue.tickets()) == 1
    assert host == ["whoami"]
    assert recurring.report()["attempts"][0]["phase"] == "not_started"
    recurring.controls.change("jobs", "resume", expected=2, reason="ready")
    renamed = vacancy(recurring.pipeline, "old", revision=2)
    assert offer(job, select=lambda: renamed)["status"] == "held"
    for resume in (False, True):
        with (
            pytest.raises(InvalidRequest, match="cannot be launched or resumed"),
            renamed.stage.reserve(
                {"workspace": "north"}, (renamed.proposal.assignment,), ["x"], "local", "goal", None, resume
            ),
        ):
            pytest.fail("ordinary retry reused the alias")
    assert len(recurring.pipeline.report()["attempts"]) == 1


@pytest.mark.parametrize("loss", ["reviewer", "budget", "pause", "stop"])
def test_standing_rechecks_after_provider_setup_at_the_spawn_boundary(recurring, job, monkeypatch, loss):
    choice = recurring.pick()
    observer = recurring.controls.observer
    starts = []

    def before_spawn(*args, **kwargs):
        if loss == "pause":
            recurring.controls.change("jobs", "pause", expected=1, reason="withdraw")
        elif loss == "stop":
            observer.advance(1, "", pytest.fail, pytest.fail, stopped=True)
            snapshot = feedback.Snapshot(2, choice.goal, choice.seen, (), False)
            result = observer.advance(2, "e" * 64, lambda *_: (snapshot, None), lambda *_: snapshot, grant=2)
            assert result.status == "advanced"
        else:
            changed = {"reviewers": frozenset()} if loss == "reviewer" else {"remaining_micros": 3}
            recurring.choice = replace(choice, seen=replace(choice.seen, **changed))
        return native.run_process(*args, **kwargs)

    monkeypatch.setattr(launcher, "run_process", before_spawn)
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: starts.append(args))
    result = offer(job, select=lambda: choice)
    assert result["status"] == "held" and not starts and not queue.tickets()
    assert recurring.report()["attempts"][0]["phase"] == "not_started"


def test_standing_spawn_wins_then_pause_and_retirement_leave_the_child_alone(recurring, job, monkeypatch, tmp_path):
    choice = recurring.pick()
    entered, release, pausing = threading.Event(), threading.Event(), threading.Event()
    finished = tmp_path / "finish"
    real = subprocess.Popen

    def popen(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return real(*args, **kwargs)

    def pause():
        pausing.set()
        return recurring.controls.change("jobs", "pause", expected=1, reason="child can finish")

    script = "import os,sys,time\nwhile not os.path.exists(sys.argv[1]): time.sleep(0.01)"
    monkeypatch.setattr(
        job["client"], "turn", lambda *args: Turn([sys.executable, "-c", script, str(finished)], {}, b"")
    )
    monkeypatch.setattr(subprocess, "Popen", popen)
    with ThreadPoolExecutor(2) as pool:
        call = pool.submit(offer, job, select=lambda: choice)
        try:
            assert entered.wait(5)
            with open_private(recurring.controls.observer.directory / "observer.db") as writer:
                with pytest.raises(StoreBusy), writer.transaction(wait=False):
                    pytest.fail("process creation did not exclude a concurrent control write")
            paused = pool.submit(pause)
            assert pausing.wait(5)
            assert not paused.done()
            release.set()
            assert paused.result(timeout=5).state == "paused"
            assert recurring.report()["attempts"][0]["phase"] == "running"
            recurring.controls.change("jobs", "retire", expected=2, reason="done")
            assert not call.done()
        finally:
            release.set()
            finished.touch()
        assert call.result(timeout=5)["status"] == "returned"
    assert recurring.report()["attempts"][0]["phase"] == "awaiting_review"


def test_standing_stranded_start_retains_capacity_without_a_queue_ticket(recurring, job, monkeypatch):
    choice = recurring.pick()

    def lost(*args, **kwargs):
        raise RuntimeError("lost worker reply")

    monkeypatch.setattr(launcher, "run_process", lost)
    assert offer(job, select=lambda: choice)["status"] == "held"
    assert queue.tickets() == []
    report = recurring.report()
    assert report["attempts"][0]["phase"] == "uncertain"
    assert report["committed_micros"] == choice.goal.ceiling_micros
    other = vacancy(recurring.pipeline, "other")
    assert recurring.pick(other) is None
    seen = replace(other.seen, completed=frozenset({choice.key}))
    assert recurring.pick(replace(other, seen=seen)) is None
    assert recurring.report(scoped={"jobs": seen})["attempts"][0]["phase"] == "uncertain"


def test_standing_skips_occupied_alias_and_waits_for_review_without_another_wake(recurring, job):
    choice = recurring.pick(vacancy(recurring.pipeline, aliases=frozenset({"old"})))
    assert offer(job, select=lambda: choice)["status"] == "returned"
    new = vacancy(recurring.pipeline, "old", revision=2)
    seen = replace(new.seen, gaps=(new.seen.gaps[0], replace(new.seen.gaps[1], dependencies=("north",))))
    batch = choice.standing
    snapshot = feedback.Snapshot(2, choice.goal, seen, (), False)

    def pick():
        def source(item):
            return replace(batch.evidence, snapshot=snapshot, aliases={})

        return next(recurring.controls.previews(source, DEMO.propose, native=batch.native)).proposals

    assert not pick()
    snapshot = replace(snapshot, seen=replace(seen, completed=frozenset({"north"})))
    assert not pick()  # Closure alone cannot satisfy the spare gap's dependency.
    snapshot = replace(snapshot, seen=replace(seen, accepted=frozenset({"north"})))
    (proposal,) = pick()
    assert proposal.assignment.id == "spare"
    snapshot = replace(snapshot, seen=replace(snapshot.seen, uncertain=frozenset({"north"})))
    assert not pick()


def test_standing_cannot_silently_enter_prepared_reservations(observed_job, job, tmp_path):
    _, candidate, book = observed_job(1)
    selection = candidate.selection
    controls = standing.Controls(
        book.keywords["observer"], lambda *args: "owner", lambda w, s: (selection.goal, "v1"), job["now"]
    )
    controls.change("watch", "create", spec=standing.Spec("job", "reader", "all", "due", 1, 1), reason="watch")
    snapshot = book.keywords["replay"](1, book.keywords["pin"])
    evidence = standing.Evidence(snapshot=snapshot, expires=selection.expires, outstanding={})
    batch = next(controls.previews(lambda _: evidence, DEMO.propose, native=(selection.stage.pipeline, job["store"])))
    assert batch.proposals
    unsupported = replace(candidate, selection=replace(selection, standing=batch))
    assert book(select=lambda *_: unsupported)["status"] == "refused"
    assert not (tmp_path / "records" / "north.verify").exists()
    assert book()["status"] == "reserved"
    seen = replace(snapshot.seen, gaps=(replace(snapshot.seen.gaps[0], key="other"),), free_slots=1)
    evidence = replace(evidence, snapshot=replace(snapshot, seen=seen))
    # The prepared claim is separate and still occupies the last shared slot.
    assert not next(controls.previews(lambda _: evidence, pytest.fail, native=batch.native)).proposals


def test_standing_counts_its_own_observed_commitment_once_and_rechecks_the_execution_grant(recurring, job):
    recurring.choice = vacancy(recurring.pipeline, aliases=frozenset({"old"}))
    choice = recurring.pick()
    phases = []

    def authorize(request):
        phases.append(request.phase)
        if request.phase == "admit":
            recurring.outstanding["old"] = ("jobs", choice.goal.ceiling_micros)
            recurring.choice = replace(choice, seen=replace(choice.seen, pending=frozenset({choice.key})))
        return True

    assert offer(job, select=lambda: choice, authorize=authorize)["status"] == "returned"
    assert phases == ["reserve", "admit", "start"]
    recurring.controls.change("jobs", "revise", expected=1, reason="open", spec=replace(recurring.spec, max_open=2))
    second = recurring.pick(vacancy(recurring.pipeline, "other"))
    assert second
    assert offer(job, select=lambda: second, authorize=lambda r: r.phase != "admit")["outcome"] == "not_started"
    assert not queue.tickets()


def test_standing_guard_failure_after_spawn_reaps_the_worker_and_keeps_the_record_uncertain(
    recurring, job, monkeypatch
):
    original = launcher.run_process
    processes = []
    popen = subprocess.Popen

    def capture(*args, **kwargs):
        child = popen(*args, **kwargs)
        processes.append(child)
        return child

    def fail_on_exit(*args, spawn, **kwargs):
        @contextmanager
        def broken():
            with spawn() as allowed:
                yield allowed
                raise OSError("lost guard exit")

        return original(*args, spawn=broken, **kwargs)

    monkeypatch.setattr(
        job["client"], "turn", lambda *args: Turn([sys.executable, "-c", "import time; time.sleep(60)"], {}, b"")
    )
    monkeypatch.setattr(launcher, "run_process", fail_on_exit)
    monkeypatch.setattr(subprocess, "Popen", capture)
    assert offer(job, select=recurring.pick)["status"] == "held"
    (child,) = processes
    assert child.poll() is not None and child.stdout.closed and child.stderr.closed
    assert recurring.report()["attempts"][0]["phase"] == "uncertain" and not queue.tickets()
