"""An opt-in rollout on the ordinary launcher. Only host and process I/O are synthetic."""

import json
import multiprocessing
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import anyio
import pytest
import test_swarm
import test_swarm_adapter
import test_swarm_evidence
from test_swarm import assigned_to, assignments_file, identities, saved_bytes, stat_modes

from baton import remote
from baton.cli.main import main
from baton.clients.native import ProcessResult
from baton.config import ConfigError
from baton.errors import InvalidRequest
from baton.swarm import launcher, queue, receipts, rollout
from baton.swarm.adapter import Recovery, Seat
from baton.swarm.assignments import Assignment
from baton.swarm.pipeline import Pipeline, PrivateOutput, Stage
from baton.swarm.policy import Policy
from baton.swarm.providers import PROVIDERS, Turn

workspace = test_swarm.workspace
isolate_queue = test_swarm.isolate_queue
shared_queue = test_swarm.shared_queue
HOST, LOGIN = "https://offline.invalid", "synthetic-guest-login"
GOAL, BRIEF = "Check the synthetic menus", "Use the latest prices"
COMMAND = ["--host", HOST, "swarm", "launch", "--workspace", "north", "--provider", "first", "--model", "old"]
SPEC = {"experiment": "demo", "percent": 50, "seed": 42, "candidate": {"model": "new"}}


@pytest.fixture
def host(monkeypatch):
    calls = []

    def call(base, bearer, tool, arguments):
        assert (base, bearer) == (HOST, LOGIN)
        calls.append(tool)
        if tool == "claim_alias":
            name = arguments["name"]
            return {"alias": name, "alias_id": name, "code": "a41c", "binding_token": "synthetic-binding-" + name}
        assert tool == "whoami"
        me = {"credential_role": "guest", "effective_role": "guest", "agent_kind": "ephemeral", "workspace": "north"}
        if "token" in arguments:
            me.update(alias=arguments["token"].removeprefix("synthetic-binding-"), code="a41c")
        return me

    def run(argv, **kwargs):
        calls.append("start")
        return ProcessResult(0, b"ok", b"", 0.1, False, False)

    monkeypatch.setenv(remote.TOKEN_ENV, LOGIN)
    monkeypatch.setattr(remote, "call", call)
    monkeypatch.setattr(launcher, "run_process", run)
    return calls


class Client:
    """Each preparation writes a one-model catalog at the same relative path, as Codex does."""

    def __init__(self, failure=None):
        self.prepared = []
        self.turns = []
        self.problem = failure

    def prepare(self, model, scratch):
        self.prepared.append((model, scratch))
        catalog = scratch / "catalog"
        catalog.write_text(model)
        return catalog

    def turn(self, prepared, model, prompt, mcp_server):
        assert prepared.read_text() == model
        seat = json.loads(Path(mcp_server[-1]).read_text())["record"]["seat"]
        self.turns.append((seat, model, prompt))
        return Turn(["synthetic-client"], {}, prompt.encode())

    def failure(self, returncode, stdout):
        return self.problem


@pytest.mark.parametrize(
    "assigned,candidate", [(False, {"model": "new"}), (False, {"brief": BRIEF}), (True, {"brief": BRIEF})]
)
def test_launch_runs_one_worker_per_seat_and_inspect_recovers_the_private_draw(
    host, tmp_path, monkeypatch, capsys, assigned, candidate
):
    client = Client()
    monkeypatch.setitem(PROVIDERS, "first", client)
    count, record, spec = 16, tmp_path / "record", tmp_path / "private-rollout.json"
    spec.write_text(json.dumps(SPEC | {"candidate": candidate}))
    work = [{"id": f"part-{n}", "version": 1, "task": f"Private task {n}"} for n in range(1, count + 1)]
    seats = ["--agents", str(count)]
    if assigned:
        seats = ["--assignments", str(assignments_file(tmp_path / "tasks", "north", *work))]
    assert main([*COMMAND, *seats, "--goal", GOAL, "--rollout", str(spec), "--record", str(record)]) == 0
    launched = capsys.readouterr().out
    report = json.loads(launched)
    assert host.count("claim_alias") == host.count("start") == report["requested"] == report["completed"] == count
    assert len(client.prepared) == len({path for _, path in client.prepared}) == 2
    assert not any(path.exists() for _, path in client.prepared)

    test_swarm.offline(monkeypatch)
    assert main(["swarm", "inspect", str(record)]) == 0
    inspected = capsys.readouterr().out
    saved = json.loads(inspected)
    plan = report["rollout"]
    assert saved["run"]["state"] == "finished" and saved["run"]["rollout"] == plan
    assert report["model"] == saved["run"]["model"] == "mixed"
    assert (plan["experiment"], plan["percent"], plan["seed"]) == ("demo", 50, 42)
    assert plan["A"] == {"provider": "first", "model": "old"}
    alternate = {"model": "new"} if "model" in candidate else {"brief_digest": receipts.prompt_digest(BRIEF)}
    assert plan["B"] == plan["A"] | alternate
    arms = plan["arms"]
    assert set(arms) == {"A", "B"} and len(arms) == count
    counts = {arm: {"planned": arms.count(arm), "completed": arms.count(arm)} for arm in ("A", "B")}
    assert report["arm_counts"] == saved["arm_counts"] == counts
    summary = receipts.summary(record)
    assert summary["arm_counts"] == counts and [seat["arm"] for seat in summary["seats"]] == arms
    shared = launcher.PROMPT.format(agents=count, workspace="north", goal=GOAL)
    if assigned:
        assert assigned_to(report["seats"]) == assigned_to(saved["seats"]) == identities(work)
    turns = []
    for number, arm in enumerate(arms, 1):
        model = plan[arm]["model"]
        prompt = shared + (Assignment(**work[number - 1], targets=()).prompt() if assigned else "")
        if arm == "B" and "brief" in candidate:
            prompt += Seat(brief=BRIEF).prompt()
        turns.append((number, model, prompt))
        for result in (report, saved):
            seat = result["seats"][number - 1]
            assert (seat["seat"], seat["arm"], seat["provider"], seat["model"]) == (number, arm, "first", model)
        assert saved["seats"][number - 1]["assignment"] == receipts.prompt_digest(prompt)
    assert sorted(client.turns) == turns
    assert stat_modes(record) == {0o700, 0o600}
    kept = saved_bytes(record) + (launched + inspected).encode()
    for private in (HOST, LOGIN, "synthetic-binding-", GOAL, BRIEF, "Private task", spec.name):
        assert private.encode() not in kept

    # A single changed arm must never be reported as the actual worker that ran.
    log = record / "run.jsonl"
    first, rest = log.read_text().split("\n", 1)
    line = json.loads(first)
    line["rollout"]["arms"][0] = "B" if arms[0] == "A" else "A"
    log.write_text(json.dumps(line) + "\n" + rest)
    with pytest.raises(receipts.Unavailable):
        receipts.inspect(record)


def test_candidate_resolution_cannot_substitute_a_different_brief(host, tmp_path, monkeypatch):
    original = launcher._client
    settings = {"provider": "second", "brief": BRIEF}

    def changing(name, client):
        if name == "second":
            settings["brief"] = "different instructions"
        return original(name, client)

    monkeypatch.setattr(launcher, "_client", changing)
    second = Client()
    record = tmp_path / "run"
    launcher.launch(
        HOST,
        LOGIN,
        workspace="north",
        model="old",
        provider="first",
        client=Client(),
        candidate_client=second,
        goal=GOAL,
        record=str(record),
        agents=1,
        rollout=SPEC | {"percent": 100, "candidate": settings},
    )
    [(_, _, prompt)] = second.turns
    assert settings["brief"] not in prompt and BRIEF in prompt
    assert receipts.inspect(record)["run"]["rollout"]["B"]["brief_digest"] == receipts.prompt_digest(BRIEF)


def test_an_ordinary_launch_retains_one_client_and_its_original_receipts(host, tmp_path):
    record, client = tmp_path / "record", Client()
    args = dict(
        workspace="north", provider="first", model="old", agents=1, goal=GOAL, record=str(record), client=client
    )
    for extra in ({}, {"rollout": SPEC}):  # no rollout, or a candidate with the same provider name
        with pytest.raises(InvalidRequest):
            launcher.launch(HOST, LOGIN, **args, **extra, candidate_client=Client())
        assert not host and not client.prepared and not record.exists()
    report = launcher.launch(HOST, LOGIN, **args)
    saved = receipts.inspect(record)
    assert len(client.prepared) == host.count("start") == 1
    assert "rollout" not in report and "rollout" not in saved["run"]
    for result in (report, saved):
        [seat] = result["seats"]
        assert seat["outcome"] == "completed" and not seat.keys() & {"arm", "model", "provider"}
        assert "arm_counts" not in result


@pytest.mark.parametrize("percent", [0, 100])
def test_a_provider_only_rollout_never_retries_a_failed_candidate_on_the_baseline(host, tmp_path, percent):
    first, second = Client(), Client("turn_failed")
    record = tmp_path / "record"
    report = launcher.launch(
        HOST,
        LOGIN,
        workspace="north",
        provider="first",
        client=first,
        candidate_client=second,
        model="old",
        agents=1,
        goal=GOAL,
        record=str(record),
        rollout={"experiment": "demo", "percent": percent, "candidate": {"provider": "second"}},
    )
    saved = receipts.inspect(record)
    assert type(report["rollout"]["seed"]) is int and saved["run"]["rollout"] == report["rollout"]
    assert len(first.prepared) == len(second.prepared) == 1 and host.count("start") == 1
    assert (len(first.turns), len(second.turns)) == ((0, 1) if percent else (1, 0))
    expected = ("B", "second", "failed") if percent else ("A", "first", "completed")
    for result in (report, saved):
        [seat] = result["seats"]
        assert (seat["arm"], seat["provider"], seat["outcome"]) == expected
        assert seat["model"] == "old"
        assert result["arm_counts"][expected[0]] == {"planned": 1, "completed": 0 if percent else 1}


def test_bad_rollouts_are_refused_before_preparation_and_a_missing_model_before_binding(
    host, tmp_path, monkeypatch, capsys
):
    client = Client()
    monkeypatch.setitem(PROVIDERS, "first", client)
    spec, record = tmp_path / "private-rollout.json", tmp_path / "record"
    command = [*COMMAND, "--agents", "2", "--goal", GOAL, "--rollout", str(spec)]
    recorded = [*command, "--record", str(record)]
    with pytest.raises(SystemExit) as duplicate:
        main([*recorded, "--rollout", "private-other"])
    assert duplicate.value.code == 2 and "private" not in capsys.readouterr().err
    good = json.dumps(SPEC)
    for args, document in (
        (command, good),  # no record
        (recorded, "null"),
        (recorded, '{"percent":30,' + good[1:]),
        (recorded, json.dumps(SPEC | {"percent": True})),
        (recorded, json.dumps(SPEC | {"candidate": {"provider": "absent"}})),
        (recorded, json.dumps(SPEC | {"candidate": {"brief": "private brief", "tools": []}})),
    ):
        spec.write_text(document)
        assert main(args) == 1, document
        printed = capsys.readouterr().out
        assert json.loads(printed)["error"] == "invalid_request" and "private" not in printed
        assert not record.exists() and not client.prepared and not host

    def unavailable(model, scratch):
        raise ConfigError("no catalog")

    second = Client()
    monkeypatch.setattr(second, "prepare", unavailable)
    monkeypatch.setitem(PROVIDERS, "second", second)
    spec.write_text(json.dumps(SPEC | {"candidate": {"provider": "second"}}))
    assert main(recorded) == 2
    assert json.loads(capsys.readouterr().out)["error"] == "config"
    assert not host and not client.turns and not second.turns
    saved = receipts.inspect(record)
    assert saved["run"]["state"] == "aborted"
    assert [seat["arm"] for seat in saved["seats"]] == saved["run"]["rollout"]["arms"]
    assert all(seat["state"] == "untouched" for seat in saved["seats"])


@pytest.mark.parametrize("stop_after_first", [False, True])
def test_only_eligible_assignments_count_even_when_the_queue_stops_after_one_turn(
    host, tmp_path, shared_queue, stop_after_first
):
    names = ["bread", "coffee", "fruit"]
    work = [{"id": name, "version": 1, "task": f"Check {name}"} for name in names]
    policies = {name: Policy(f"rules-{name}", tools=["whoami", "report_outcome"]) for name in names}
    supervisor = test_swarm_adapter.Supervisor(policies)
    stop, record = threading.Event(), tmp_path / "record"

    class Worker(Client):
        def turn(self, prepared, model, prompt, mcp_server):
            credentials = json.loads(Path(mcp_server[-1]).read_text())
            name = names[supervisor.local.seat - 1]
            assert Policy.read(credentials["policy"]) == policies[name]
            return super().turn(prepared, model, prompt, mcp_server)

        def failure(self, returncode, stdout):
            if stop_after_first:
                stop.set()
            return None

    client = Worker()
    rollout = SPEC | {"percent": 100, "eligible": ["bread", "fruit"], "candidate": {"model": "new", "brief": BRIEF}}
    options = dict(
        workspace="north",
        provider="first",
        client=client,
        model="old",
        goal=GOAL,
        assignments=assignments_file(tmp_path / "tasks.json", "north", *work),
        adapter=supervisor,
        concurrency=1,
        stop=stop,
        record=str(record),
        record_schema=receipts.EVIDENCE,
    )
    with pytest.raises(InvalidRequest):
        launcher.launch(HOST, LOGIN, **options, rollout=rollout | {"eligible": ["unknown"]})
    assert not supervisor.plans and not record.exists()
    report = launcher.launch(HOST, LOGIN, **options, rollout=rollout)
    saved = receipts.inspect(record)
    assert saved["run"]["state"] == "finished" and saved["run"]["record_schema"] == receipts.EVIDENCE
    assert saved["run"]["rollout"] == report["rollout"]
    assert saved["run"]["rollout"]["eligible"] == ["bread", "fruit"]
    ran = 1 if stop_after_first else 3
    assert host.count("start") == host.count("claim_alias") == report["completed"] == ran
    assert queue.tickets() == []
    for step in ("queued", "admitted", "starting"):
        assert [event["seat"] for event in supervisor.events if event["event"] == step] == list(range(1, ran + 1))
    expected = {"A": {"planned": 0, "completed": 0}, "B": {"planned": 2, "completed": 1 if stop_after_first else 2}}
    for result in (report, saved):
        assert result["arm_counts"] == expected
        seats = result["seats"]
        assert assigned_to(seats) == identities(work)
        assert [seat["policy_revision"] for seat in seats] == [policies[name].revision for name in names]
        assert [seat["arm"] for seat in seats] == ["B", "outside", "B"]
        assert [seat["model"] for seat in seats] == ["new", "old", "new"]
        assert [seat["outcome"] for seat in seats] == ["completed"] * ran + ["not_started"] * (3 - ran)
    assert [number for number, _, _ in client.turns] == list(range(1, ran + 1))
    for number, model, prompt in client.turns:
        assert model == ("old" if number == 2 else "new")
        assert (BRIEF in prompt) == (number != 2)
        assert test_swarm_adapter.BRIEF + names[number - 1] in prompt
        assert saved["seats"][number - 1]["assignment"] == receipts.prompt_digest(prompt)


def test_protected_menu_never_draws_and_the_shared_board_cannot_supply_another_sample(workspace, tmp_path):
    demo = workspace("demo")
    thread = test_swarm.board_thread(demo)

    def post(text, **extra):
        return test_swarm.as_role(demo, "planner", "send_message", conversation_id=thread, text=text, **extra)[
            "message_id"
        ]

    # Even an allowed exact read would ordinarily include the unrelated reply parent and incoming review.
    other = post("Another sample's answer")
    source = post("Fictional Valley Table menu Y", reply_to=other)
    post("See the other answer", references=[{"kind": "review", "message_id": source}])
    pipeline = Pipeline.create(tmp_path / "history", "demo", "menus", seed=7)
    pipeline.intake("Y", source, protected=True)
    pipeline.intake("Z", other)
    spec = {"experiment": "pipeline", "seed": 7, "percent": 50, "candidate": {"model": "alternate"}}
    assert rollout.draw(spec, "demo", "probe", "normal", [("validate-Y", 1)], 1)["arms"] == ["B"]

    def process(stage, parent):
        name = stage + "-Y"
        calls = {
            "before": ("send_message", {"text": "I have not read the target yet"}),
            "read": ("get_message", {"message_id": parent}),
            "stray": ("get_message", {"message_id": other}),
            "list": ("list_open_posts", {"conversation_id": thread}),
            "links": ("list_references", {"message_id": parent}),
            "by_place": ("get_message", {"conversation_id": thread, "seq": 1}),
            "history": ("read_history", {"conversation_id": thread}),
            "post": ("send_message", {"text": f"Fictional {stage} result"}),
        }
        probe = test_swarm_adapter.Probe(tmp_path / (name + "-notes"), {"1": calls})
        task = {"id": name, "version": 1, "task": "Check this menu", "targets": [parent]}
        supervisor = test_swarm_adapter.Supervisor({name: Policy("readers", conversation=thread)})
        result = launcher.launch(
            demo.base,
            demo.tokens["guest"],
            workspace="demo",
            provider="probe",
            model=stage + "-baseline",
            goal=GOAL,
            client=probe,
            record=str(tmp_path / name),
            record_schema=receipts.EVIDENCE,
            assignments=assignments_file(tmp_path / "work", "demo", task),
            adapter=supervisor,
            rollout=spec,
            stage=Stage(pipeline, stage, "rev-2"),
        )
        assert result["completed"] == 1 and "rollout" not in result and "arm_counts" not in result
        assert "rollout" not in receipts.inspect(tmp_path / name)["run"]
        note = probe.note(result["seats"][0]["alias"])
        assert "protected" not in note["prompt"] and "pipeline" not in note["prompt"]
        assert set(note["tools"]) == {"whoami", "get_message", "send_message"}
        assert note["tools"]["get_message"]["properties"]["message_id"]["enum"] == [parent]
        answers = note["answers"]
        assert set(answers["read"]) == {"message_id", "seq", "text"} and answers["read"]["message_id"] == parent
        early = pipeline.report()["outputs"][answers["before"]["message_id"]]
        assert not early["clean_control"] and early["exclusion"] == "unverified_reads"
        assert all("is_error" in answers[key] for key in calls.keys() - {"before", "read", "post"})
        assert other not in json.dumps(note)
        return answers["post"]["message_id"]

    extracted = process("extract", source)
    validated = process("validate", extracted)
    report = pipeline.report()
    assert report["outputs"][validated]["samples"] == ["Y"]
    assert report["outputs"][validated]["clean_control"] and report["clean_control_roots"] == 1
    assert [one["parents"] for one in report["attempts"]] == [[source], [extracted]]
    assert all(one["model"] == one["stage"] + "-baseline" for one in report["attempts"])


def private_launch(path, stage, inputs, *, spec=None, client=None, **extra):
    tasks = [{"id": name, "version": 1, "task": "Read one synthetic job listing"} for name in inputs]
    options = dict(
        workspace="north",
        provider="first",
        model=stage.name + "-model",
        goal="Check the synthetic jobs",
        client=client or Client(),
        record=str(path),
        record_schema=receipts.EVIDENCE,
        assignments=assignments_file(path.with_suffix(".json"), "north", *tasks),
        rollout=spec,
        stage=Stage(stage.pipeline, stage.name, stage.baseline, inputs),
    )
    return launcher.launch(HOST, LOGIN, **(options | extra))


@pytest.mark.parametrize("percent,arm", [(0, "A"), (100, "B")])
def test_four_stages_keep_both_measured_arms_separate_from_protected_and_excluded_roots(host, tmp_path, percent, arm):
    root = tmp_path / "pipeline"
    jobs = Pipeline.create(root, "north", "jobs", control_percent=100)
    assert jobs.intake("one", "private:job-1") and not jobs.intake("two", "private:job-2", protected=False)
    with pytest.raises(InvalidRequest):
        jobs.intake("one", "private:job-1", protected=False)
    spec = SPEC | {"percent": percent}

    # Two private extracts. The unprotected one does ordinary work, then branches to two readers.
    def wave(name, inputs, spec=None):
        stage = Stage(jobs, name, name + "-v1")
        result = private_launch(tmp_path / name, stage, inputs, spec=spec)
        private = [PrivateOutput(result["run"], key, 1, "private:" + key) for key in inputs]
        for _ in range(2):
            jobs.collect(tmp_path / name, private=private)
        return result

    assert "rollout" not in wave("extract", {"a": ("private:job-1",), "b": ("private:job-2",)})
    jobs = Pipeline(root, "north", "jobs")  # a new supervisor after a restart
    readers = {"c": ("private:a",), "left": ("private:b",), "right": ("private:b",)}
    assert "rollout" not in wave("read", readers, spec | {"eligible": ["c"]})
    assert jobs.report()["cohorts"] == {"protected": 1, "eligible": 1}

    joined = {"d": ("private:c",), "both": ("private:left", "private:right")}
    measured = wave("check", joined, spec)
    assert measured["rollout"]["arms"] == ["outside", arm]
    assert measured["rollout"]["eligible"] == ["both"]
    assert measured["seats"][1]["model"] == ("new" if arm == "B" else "check-model")
    retry = private_launch(tmp_path / "retry", Stage(jobs, "check", "check-v1"), {"both": joined["both"]}, spec=spec)
    assert retry["rollout"]["arms"] == [arm]
    with pytest.raises(InvalidRequest):
        private_launch(
            tmp_path / "drift", Stage(jobs, "check", "check-v1"), joined, spec=spec | {"percent": 100 - percent}
        )
    with pytest.raises(InvalidRequest):
        private_launch(tmp_path / "revision", Stage(jobs, "check", "check-v2"), joined, spec=spec)

    final = wave("finish", {"control": ("private:d",), "measured": ("private:both",)}, SPEC)
    assert "rollout" not in final and [s["outcome"] for s in final["seats"]] == ["completed"] * 2
    report = jobs.report()
    assert report["cohorts"] == {"protected": 1, arm: 1} and report["clean_control_roots"] == 1
    assert len(report["attempts"]) == 10 and report["descendants"] == 9
    assert report["outputs"]["private:control"]["samples"] == ["one"]
    assert report["outputs"]["private:measured"]["samples"] == ["two"]
    chosen = report["roots"]["two"]["enrollment"]
    assert (chosen["stage"], chosen["experiment"], chosen["arm"]) == ("check", "demo", arm)
    assert chosen["parents"] == ["private:left", "private:right"]
    assert report["attempts"][-1]["route"] == "already_enrolled"
    assert report["attempts"][-1]["model"] == "finish-model"
    assert stat_modes(root) == {0o700, 0o600}
    for text in (LOGIN, "synthetic jobs", "synthetic job listing", HOST):
        assert text.encode() not in saved_bytes(root)


def test_competing_supervisors_only_enroll_one_branch_and_refused_plans_do_not_spend_a_draw(host, tmp_path):
    root = tmp_path / "history"
    pipeline = Pipeline.create(root, "north", "jobs")
    pipeline.intake("listing", "private:listing")
    inputs = {"failed": ("private:listing",)}
    with pytest.raises(InvalidRequest, match="outside"):
        private_launch(tmp_path / "input", Stage(pipeline, "read", "r1"), inputs, spec=SPEC, record=str(root / "run"))
    assert not (root / "run").exists()
    (tmp_path / "occupied").mkdir()
    with pytest.raises(receipts.Unavailable):
        private_launch(tmp_path / "occupied", Stage(pipeline, "read", "r1"), inputs, spec=SPEC)
    assert pipeline.report()["attempts"] == [] and not host
    ready = threading.Barrier(2)

    def branch(name):
        stage = Stage(Pipeline(root, "north", "jobs"), name, "r1")
        ready.wait(timeout=10)
        return private_launch(tmp_path / name, stage, {name: ("private:listing",)}, spec=SPEC | {"experiment": name})

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(branch, ("match", "qualify")))
    [winner] = [result["rollout"] for result in results if "rollout" in result]
    report = pipeline.report()
    assert report["roots"]["listing"]["enrollment"]["experiment"] == winner["experiment"]
    assert sorted(one["route"] for one in report["attempts"]) == ["already_enrolled", "enrolled"]
    assert host.count("start") == 2
    for workspace, run in (("south", "jobs"), ("north", "other")):
        with pytest.raises(InvalidRequest):
            Pipeline(root, workspace, run).report()


def test_a_mixed_branch_or_unknown_input_cannot_acquire_a_clean_descendant(host, tmp_path):
    pipeline = Pipeline.create(tmp_path / "history", "north", "jobs")
    pipeline.intake("one", "private:listing", protected=True)
    pipeline.intake("two", "private:agency")
    inputs = {"mixed": ("private:listing", "private:agency"), "missing": ("private:listing", "private:unknown")}
    client = Client()
    result = private_launch(tmp_path / "merge", Stage(pipeline, "merge", "r1"), inputs, spec=SPEC, client=client)
    assert "rollout" not in result and len(client.prepared) == 1
    assert all(model == "merge-model" and "private:" not in prompt for _, model, prompt in client.turns)
    pipeline.collect(
        tmp_path / "merge", private=[PrivateOutput(result["run"], key, 1, "private:" + key) for key in inputs]
    )
    refs = {"end": ("private:mixed",), "review": ("private:missing",)}
    final = private_launch(tmp_path / "end", Stage(pipeline, "end", "r1"), refs, spec=SPEC)
    assert "rollout" not in final and pipeline.report()["clean_control_roots"] == 0
    assert [one["exclusion"] for one in pipeline.report()["attempts"]] == ["mixed_inputs", "unverified_inputs"] * 2
    for item in (
        PrivateOutput(final["run"], "mixed", 1, "private:forged"),
        PrivateOutput(result["run"], "mixed", 2, "private:forged"),
        PrivateOutput(result["run"], "mixed", 1, "private:agency"),
    ):
        with pytest.raises(InvalidRequest):
            pipeline.collect(tmp_path / "merge", private=[item])
    assert pipeline.report()["descendants"] == 2


@pytest.mark.parametrize("status", ["confirmed", "unknown", "refused"])
def test_reconciliation_before_the_end_of_a_turn_checks_the_final_receipt(host, tmp_path, status):
    jobs = Pipeline.create(tmp_path / "history", "north", "jobs")
    jobs.intake("one", "private:original", protected=True)
    record = tmp_path / "post"
    thread = test_swarm_evidence.THREAD

    class Delayed(Client):
        def turn(self, prepared, model, prompt, mcp_server):
            seat = json.loads(Path(mcp_server[-1]).read_text())
            log = receipts.SendLog(seat["record"], {"policy": seat["policy"]})
            sent, send = log.intent(test_swarm.POST | {"conversation_id": thread})
            server = test_swarm.RecordedHost(
                test_swarm.stored if status != "refused" else lambda args: {"error": "forbidden"}
            )
            reply = anyio.run(server.call_tool, "send_message", sent)
            proof = test_swarm_evidence.reconciled(record, message_id=test_swarm.NEW, seq=1, conversation_id=thread)
            assert jobs.collect(record, reconciled=[proof]) == []
            assert jobs.report()["outputs"][test_swarm.NEW]["exclusion"] == "pending"
            assert log.result(send, None if status == "unknown" else reply, sent) == status
            log.close()
            return super().turn(prepared, model, prompt, mcp_server)

    supervisor = test_swarm_adapter.Supervisor({"answer": Policy("v1", conversation=thread)})
    private_launch(
        record, Stage(jobs, "post", "v1"), {"answer": ("private:original",)}, client=Delayed(), adapter=supervisor
    )
    assert jobs.collect(record) == ([1] if status == "refused" else [])
    post = jobs.report()["outputs"][test_swarm.NEW]
    assert post["clean_control"] == (status != "refused")
    assert post["exclusion"] == ("proof_conflict" if status == "refused" else None)


@pytest.mark.parametrize("conflict", ["together", "different_id", "different_place", "different_seat"])
def test_lost_post_acknowledgement_needs_matching_proof_and_cannot_fork_lineage(host, tmp_path, conflict):
    class Lost(Client):
        def turn(self, prepared, model, prompt, mcp_server):
            seat = json.loads(Path(mcp_server[-1]).read_text())
            log = receipts.SendLog(seat["record"], {"policy": seat["policy"]})
            assert test_swarm.bridge_send(
                test_swarm.RecordedHost(), log, test_swarm.POST | {"conversation_id": test_swarm_evidence.THREAD}
            ).is_error
            log.close()
            return super().turn(prepared, model, prompt, mcp_server)

    jobs = Pipeline.create(tmp_path / "history", "north", "jobs")
    jobs.intake("one", "private:original", protected=True)
    record = tmp_path / "post"
    inputs = {"answer": ("private:original",)}
    if conflict == "different_seat":
        inputs["other"] = ("private:original",)
    supervisor = test_swarm_adapter.Supervisor(
        {key: Policy("v1", conversation=test_swarm_evidence.THREAD) for key in inputs}
    )
    private_launch(record, Stage(jobs, "post", "v1"), inputs, client=Lost(), adapter=supervisor)
    assert jobs.report()["descendants"] == 0
    found = dict(message_id=test_swarm.NEW, seq=1, conversation_id=test_swarm_evidence.THREAD)
    proof = test_swarm_evidence.reconciled(record, **found)
    if conflict == "different_seat":
        first, second = proof["seats"]
        proof, later = proof | {"seats": [first]}, proof | {"seats": [second]}
    else:
        change = {"seq": 2} if conflict == "different_place" else {"message_id": test_swarm.SEEN}
        later = test_swarm_evidence.reconciled(record, **(found | change))
    assert jobs.collect(record, reconciled=[proof, proof]) == []
    jobs.collect(record, reconciled=[proof])
    assert jobs.report()["descendants"] == 1
    assert jobs.report()["outputs"][test_swarm.NEW]["samples"] == ["one"]

    # A second stage reads that post and commits a descendant. Another supervisor collects mid-turn.
    child = tmp_path / "child"

    class ReadAndPost(Client):
        def turn(self, prepared, model, prompt, mcp_server):
            seat = json.loads(Path(mcp_server[-1]).read_text())
            log = receipts.SendLog(seat["record"], {"policy": seat["policy"]})
            assert log.read_exact({"message_id": test_swarm.NEW, "seq": 1, "content": "0" * 64})
            reply = test_swarm.RecordedHost(lambda args: test_swarm.stored(args) | {"message_id": test_swarm.ASKED})
            assert not test_swarm.bridge_send(reply, log).is_error
            log.close()
            Pipeline(jobs.directory, "north", "jobs").collect(child)
            assert jobs.report()["outputs"][test_swarm.ASKED]["exclusion"] == "pending"
            return super().turn(prepared, model, prompt, mcp_server)

    task = {"id": "check", "version": 1, "task": "Check", "targets": [test_swarm.NEW]}
    args = dict(
        workspace="north",
        provider="first",
        model="old",
        goal=GOAL,
        assignments=assignments_file(tmp_path / "tasks", "north", task),
        record=str(child),
        record_schema=receipts.EVIDENCE,
        client=ReadAndPost(),
        adapter=test_swarm_adapter.Supervisor({"check": Policy("v1", conversation="conv_1")}),
        stage=Stage(jobs, "validate", "r1"),
        rollout=SPEC,
    )
    launcher.launch(HOST, LOGIN, **args)
    assert jobs.report()["outputs"][test_swarm.ASKED]["clean_control"]
    disputed = [1, 2] if conflict == "different_seat" else [1]
    assert jobs.collect(record, reconciled=[proof, later] if conflict == "together" else [later]) == disputed
    assert jobs.collect(record, reconciled=[proof]) == disputed
    report = jobs.report()
    assert report["clean_control_roots"] == 0 and report["descendants"] == 2
    assert all(report["outputs"][ref]["exclusion"] == "proof_conflict" for ref in (test_swarm.NEW, test_swarm.ASKED))
    with pytest.raises(InvalidRequest):
        launcher.launch(HOST, LOGIN, **(args | {"record": str(tmp_path / "retry")}))
    assert test_swarm.SEEN not in report["outputs"] and host.count("start") == len(inputs) + 1


def test_recovery_reuses_the_original_mixed_draw_after_supervisor_death(workspace, tmp_path):
    north, record = workspace("north"), tmp_path / "record"
    pipeline = Pipeline.create(tmp_path / "pipeline", "north", "recovery")
    inputs = {}
    for n in (1, 2, 3):
        pipeline.intake(f"job-{n}", f"private:job-{n}", protected=n == 1)
        inputs[f"part-{n}"] = (f"private:job-{n}",)
    tasks = [{"id": name, "version": 1, "task": "Check this job"} for name in inputs]
    options = dict(
        workspace="north",
        provider="script",
        model="old",
        concurrency=1,
        goal="Check the listings",
        assignments=assignments_file(tmp_path / "tasks", "north", *tasks),
        record=str(record),
        record_schema=receipts.EVIDENCE,
        stage=Stage(pipeline, "check", "v1", inputs),
        rollout={"experiment": "titles", "percent": 100, "candidate": {"model": "new", "brief": BRIEF}},
    )
    guests = (north.base, north.tokens["guest"])
    context = multiprocessing.get_context("spawn")
    claimed = context.Event()
    writer = context.Process(target=test_swarm_adapter._hold_second_seat, args=(*guests, options, claimed))
    writer.start()
    try:
        assert claimed.wait(60)
        before = receipts.inspect(record)
        assert before["run"]["rollout"]["arms"] == ["outside", "B", "B"]
    finally:
        writer.kill()
        writer.join(10)

    checked = []

    def authorize(plan):
        checked.append((plan.seat, plan.provider, plan.model))
        return True

    supervisor = test_swarm_adapter.Supervisor({"part-3": Policy("rules", tools=["whoami"])})
    client = test_swarm.Scripted(tmp_path / "resumed", "ok")
    options.update(adapter=supervisor, client=client, recovery=Recovery("pool", authorize, before["run"]["id"]))
    with pytest.raises(InvalidRequest):
        launcher.launch(*guests, **(options | {"rollout": SPEC}))

    class Interrupted(Pipeline):
        @contextmanager
        def transaction(self, *, read_only=False):
            with super().transaction(read_only=read_only) as store:
                yield store
                raise OSError("simulated commit failure")

    # The reservation fails with the native record already locked. A second resume must still acquire it.
    interrupted = Interrupted(pipeline.directory, "north", "recovery")
    with pytest.raises(OSError, match="simulated commit failure"):
        launcher.launch(*guests, **(options | {"stage": Stage(interrupted, "check", "v1", inputs)}))
    assert not checked
    report = launcher.launch(*guests, **options)
    assert report["rollout"] == before["run"]["rollout"] and report["completed"] == 2
    assert report["seats"][:2] == before["seats"][:2] and report["seats"][2]["model"] == "new"
    assert BRIEF in (client.directory / "prompt-0").read_text()
    assert launcher.launch(*guests, **options)["seats"] == report["seats"]
    assert checked == [(3, "script", "new")]
    assert len(pipeline.report()["attempts"]) == 3 and pipeline.report()["cohorts"] == {"protected": 1, "B": 2}
