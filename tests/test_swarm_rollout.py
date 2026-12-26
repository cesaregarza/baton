"""An opt-in rollout on the ordinary launcher. Only host and process I/O are synthetic."""

import json
import threading
from pathlib import Path

import pytest
import test_swarm
import test_swarm_adapter
from test_swarm import assigned_to, assignments_file, identities, saved_bytes, stat_modes

from baton import remote
from baton.cli.main import main
from baton.config import ConfigError
from baton.errors import InvalidRequest
from baton.graph.native import ProcessResult
from baton.swarm import launcher, queue, receipts
from baton.swarm.adapter import Seat
from baton.swarm.assignments import Assignment
from baton.swarm.policy import Policy
from baton.swarm.providers import PROVIDERS, Turn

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
    report = launcher.launch(
        HOST,
        LOGIN,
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
        rollout=rollout,
    )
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
