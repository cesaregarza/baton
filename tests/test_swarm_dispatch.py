"""One reviewed assignment, using the real pipeline, queue, launcher and recovery records."""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import test_swarm
import test_swarm_adapter
import test_swarm_rollout

from baton.swarm import dispatch, launcher, planning, queue, receipts
from baton.swarm.pipeline import Pipeline, PrivateOutput, Stage
from baton.swarm.policy import Policy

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


def test_dispatch_keeps_a_lost_post_receipt_held_even_when_the_process_completed(host, job, monkeypatch):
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
