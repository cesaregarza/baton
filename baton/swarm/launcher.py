"""Run one swarm. Bind each seat to its own guest alias on the named workspace, give it the goal, account for it.

Every seat gets the same prompt, and how the work is divided is then the agents' business, on the board. A
launch with an assignments file instead gives each seat the shared goal and its own assignment after it.
Nothing here retries a turn, creates a workspace or acts with anything but the guest login it was handed.

A program that calls `launch` itself may pass a launch adapter from `baton.swarm.adapter`. The adapter gives
each assigned seat a brief and a policy before the seat's prompt is digested, and is told each step.

What a host or a client says when it fails is never copied into an error or a receipt. Each carries a short
fixed category, so a credential echoed in a failure message stays out of the output.
"""

from __future__ import annotations

import functools
import json
import os
import secrets
import sys
import tempfile
import threading
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from baton import datadir, monotonic, remote
from baton.clients.failure import Category, TransportError
from baton.clients.native import run_process
from baton.config import ROLE_NAME, ConfigError
from baton.config.models import MAX_SWARM_GOAL, usable_swarm_goal
from baton.config.profiles import Profile, from_snapshot
from baton.errors import BatonError, Forbidden, InvalidRequest
from baton.swarm import queue, receipts
from baton.swarm import rollout as allocation
from baton.swarm.adapter import LaunchAdapter, Recovery, Reporter, Seat, SeatPlan
from baton.swarm.adapter import seats as adapter_seats
from baton.swarm.assignments import Assignment, load, parse
from baton.swarm.pipeline.routing import Selection, Stage, restrict
from baton.swarm.providers import PROVIDERS, Provider
from baton.swarm.results import bind

MAX_AGENTS = allocation.MAX_SEATS
MAX_CONCURRENCY = 8
DEFAULT_CONCURRENCY = 4
DEFAULT_TIMEOUT = 900.0
MAX_TIMEOUT = 7200.0
MAX_OUTPUT = 16 * 1024 * 1024
MODEL = allocation.MODEL
PROMPT = """\
You are one of {agents} agents in the Baton workspace "{workspace}". Each of you has its own identity there \
and the same goal. The baton tools are your access to the workspace.

Goal:
{goal}
"""
Work = tuple[tuple[Assignment, Seat, dict[str, Any]], ...]
Prompts = dict[int, tuple[str, str, dict[str, Any]]]


@dataclass(frozen=True, repr=False)
class ProfiledTurn:
    """One launcher's read access around a launch. Never pass this credential to a model."""

    host: str
    bearer: str
    workspace: str
    profile: Profile

    def read(self, tool: str, arguments: dict[str, Any]) -> Any:
        """Observe or verify through ordinary guest reads without supplying a different identity."""
        from baton.app.tool_policy import BY_NAME

        policy = BY_NAME.get(tool)
        if (
            not policy
            or policy.effect != "read"
            or policy.guest != "yes"
            or arguments.keys() & {"token", "grant_token"}
        ):
            raise Forbidden("a management read must be an unbound guest read")
        return remote.call(
            self.host, self.bearer, tool, arguments, profile_revision=self.profile.snapshot()["revision"]
        )

    def launch(self, **options: Any) -> dict[str, Any]:
        return launch(self.host, self.bearer, workspace=self.workspace, profile=self.profile, **options)


def profiled(host: str, bearer: str, *, workspace: str, name: str) -> ProfiledTurn:
    """Confirm the host's assignment before the first observation and pin it through readback."""
    me = _ask(host, bearer, "whoami", {})
    require_guest_seat(me, workspace)
    return ProfiledTurn(host, bearer, workspace, _confirmed(me, name))


def _confirmed(me: dict[str, Any], requested: str | Profile) -> Profile:
    selected = from_snapshot(me.get("swarm_profile"))
    name = requested.name if isinstance(requested, Profile) else requested
    if selected is None or selected.name != name:
        raise Forbidden("the host did not authorize this swarm profile for this launcher")
    if isinstance(requested, Profile) and selected != requested:
        raise Forbidden("the selected swarm profile changed")
    return selected


def _profiled_goal(
    host: str, bearer: str, plan: dict[str, Any], goal: str | None, profile: str | Profile | None, record: str | None
) -> str | None:
    if profile is None:
        return goal
    if record is None:
        raise InvalidRequest("a profiled launch needs --record")
    resolved, me = _preflight(host, bearer, plan["workspace"], goal, profile)
    plan["profile"] = me["swarm_profile"]
    return resolved


def launch(
    host: str,
    bearer: str,
    *,
    workspace: str,
    provider: str,
    model: str,
    agents: int | None = None,
    assignments: str | Path | Assignment | None = None,
    goal: str | None = None,
    concurrency: int | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    stop: threading.Event | None = None,
    record: str | None = None,
    adapter: LaunchAdapter | None = None,
    client: Provider | None = None,
    record_schema: int = receipts.SCHEMA,
    rollout: dict[str, Any] | None = None,
    candidate_client: Provider | None = None,
    recovery: Recovery | None = None,
    stage: Stage | None = None,
    profile: str | Profile | None = None,
) -> dict[str, Any]:
    """Refuse a bad request before anything is bound, then run the seats and return one receipt for each.

    `agents` seats share one prompt. `assignments` names a file that gives each seat its own work instead,
    and its list sets the seat count. Python callers can also give one Assignment directly.
    With `record`, each step is also saved in that new private directory
    before the launcher acts on it.

    `adapter` and `client` are for a program that calls this function, and the command line sets neither.
    `adapter` gives each assigned seat a brief and a policy and is told each step. `client` is a provider
    object that runs under the name `provider` without being registered. `docs/swarm-adapters.md` says more.

    `record_schema` is the schema `record` is written in. `receipts.ATTEMPTS` also orders each seat's submitted
    results and saves its exact assigned reads. `receipts.DIAGNOSTICS` also saves the field and reason of each
    rejected result and the cause of each blocked one. `receipts.EVIDENCE` also keeps optional private lines:
    the one conclusion a seat left through `report_outcome`, what the client object's optional `observed`
    and `timings` gave, and readings of the steps of each seat's start. Ask for any of them only when
    everything that reads the record is a Baton whose `receipts.SCHEMAS` lists it. A schema this Baton does
    not read, and one without
    `record`, are refused before anything is made or asked. So is a result form that needs a later schema
    than the one asked for (`ResultForm.record_schema`).

    `profile` confirms the name assigned by the host to this guest credential. For reads before and after
    launch, use `profiled` to pin one revision for the whole turn. Profiled launches require a record.

    `rollout` opts a recorded launch into random assignment to two workers. The ordinary worker is A.
    B may change the model, provider or additional brief, with a separate `candidate_client` only under a
    distinct provider name. The queue, assignment, policy and result form do not depend on the draw.

    `recovery` opts an assigned EVIDENCE record into per-seat isolation and explicit continuation. Supply the
    original run ID in `Recovery.resume` to run only unclaimed seats. See docs/swarm-resume.md.

    `stage` resolves assigned inputs in a private pipeline before worker selection. It needs an explicit
    goal and EVIDENCE record, narrows the bridge and imports committed outputs. See docs/swarm-pipeline.md.
    """
    if record_schema not in receipts.SCHEMAS or (record is None and record_schema != receipts.SCHEMA):
        known = ", ".join(map(str, receipts.SCHEMAS))
        raise InvalidRequest(f"record_schema is one of {known}, and any but {receipts.SCHEMA} needs a record")
    model_client = _client(provider, client)
    agents, work = _workload(workspace, agents, assignments)
    concurrency = _require_bounds(workspace, model, agents, goal, concurrency, timeout)
    run = _run_id(recovery, work, record_schema, rollout, stage)
    plan: dict[str, Any] = {"run": run, "workspace": workspace, "provider": provider, "model": model}
    resolved_goal = _profiled_goal(host, bearer, plan, goal, profile, record)
    if stage is None:
        # Preserve ordinary launch ordering. Validate and freeze the draw before adapter callbacks.
        draw = _ordinary_draw(plan, work, agents, record, rollout)
        workers = _workers(plan, model_client, draw, candidate_client)
    seated = _assigned(work, adapter, plan, record, record_schema, stage)
    shared = queue.configured()
    scope = _scope(recovery, host, shared, concurrency, timeout, adapter, client)
    recorder = None
    report: dict[str, Any]
    try:
        # A pipeline commits after creating the record. Release its supervisor lock even if commit fails.
        with ExitStack() as reservation:
            if stage is not None:
                draw = reservation.enter_context(_selection(stage, plan, seated, host, goal, rollout, scope))
                candidate = candidate_client if draw or rollout is None else None
                workers = _workers(plan, model_client, draw, candidate)
            recorder = _record(record, record_schema, shared, agents, plan, seated, scope)
        reporter = Reporter(adapter, run, recovery)
        seats = _seats(
            host,
            bearer,
            recorder,
            reporter,
            shared,
            plan,
            workers,
            agents,
            seated,
            resolved_goal,
            concurrency,
            timeout,
            stop or threading.Event(),
        )
        if recovery is not None:
            report = _recovered(recorder, reporter, plan, seats)
        else:
            recorder.note("finished")
            completed = sum(seat["outcome"] == "completed" for seat in seats)
            report = {**plan, "requested": agents, "completed": completed, "seats": seats}
            report.update(recorder.report(), **reporter.report())
    except BaseException:
        if recorder is not None and (recovery is None or recovery.resume is None):
            recorder.note("aborted")
        raise
    else:
        if stage is not None:
            stage.pipeline.collect(recorder.path)
        if "rollout" in plan:
            report["arm_counts"] = allocation.counts(report["seats"])
        return report
    finally:
        if recorder is not None:
            recorder.close()


def _workload(
    workspace: str, agents: int | None, assignments: str | Path | Assignment | None
) -> tuple[int, tuple[Assignment, ...] | None]:
    """Check all assigned work before making a record or contacting the host."""
    if agents is not None and assignments is None:
        return agents, None
    if agents is None and assignments is not None:
        if isinstance(assignments, Assignment):
            if not ROLE_NAME.fullmatch(workspace):
                raise InvalidRequest("an assigned seat needs a workspace name")
            return 1, (parse(asdict(assignments) | {"targets": list(assignments.targets)}),)
        work = load(assignments, workspace)
        return len(work), work
    raise InvalidRequest("give either --agents or --assignments, and not both")


def _run_id(
    recovery: Recovery | None,
    work: tuple[Assignment, ...] | None,
    schema: int,
    rollout: dict[str, Any] | None,
    stage: Stage | None,
) -> str:
    if recovery is not None:
        if not work or schema != receipts.EVIDENCE or (rollout is not None and stage is None):
            raise InvalidRequest("recovery needs assigned EVIDENCE seats and a pipeline for any rollout")
        if not receipts.FIELDS["assignment_id"](recovery.account) or not callable(recovery.authorize):
            raise InvalidRequest("recovery needs an account reference and a current authority check")
        if recovery.before_start is not None and not callable(recovery.before_start):
            raise InvalidRequest("before_start must be a current authority check")
        if recovery.resume is not None:
            if not receipts.FIELDS["run"](recovery.resume):
                raise InvalidRequest("resume needs the original run ID")
            return recovery.resume
    return secrets.token_hex(4)


def _assigned(
    work: tuple[Assignment, ...] | None,
    adapter: LaunchAdapter | None,
    plan: dict[str, Any],
    record: str | None,
    schema: int,
    stage: Stage | None,
) -> Work | None:
    if work is None:
        if adapter is not None or stage is not None:
            raise InvalidRequest("a launch adapter or pipeline needs --assignments")
        return None
    own = (Seat(),) * len(work)
    if adapter is not None:
        own = adapter_seats(adapter, plan["run"], plan["workspace"], work, recorded=record is not None, schema=schema)
    if stage is not None:
        if not record or schema != receipts.EVIDENCE:
            raise InvalidRequest("a pipeline needs an EVIDENCE record")
        if datadir.canonical(record).is_relative_to(datadir.canonical(stage.pipeline.directory)):
            raise InvalidRequest("keep launch records outside the private pipeline directory")
    return _work(work, own, stage)


def _work(work: tuple[Assignment, ...], own: tuple[Seat, ...], stage: Stage | None) -> Work:
    """Apply pipeline restrictions and derive the same identities for preview and launch."""
    if stage is not None:
        own = tuple(restrict(task, seat) for task, seat in zip(work, own, strict=True))
    return tuple((task, seat, task.identity() | seat.identity()) for task, seat in zip(work, own, strict=True))


@dataclass(frozen=True, kw_only=True, repr=False)
class _PreparedSeat:
    """The one private seat whose route is sealed before execution. Carries no authority."""

    host: str
    account: str
    shared: queue.Queue
    workspace: str
    goal: str
    provider: str
    model: str
    stage: Stage
    assignment: Assignment
    seat: Seat

    def route(self) -> tuple[str, str]:
        """Compute the execution scope and prompt without a host, client, adapter callback or record."""
        _require_bounds(self.workspace, self.model, 1, self.goal, 1, DEFAULT_TIMEOUT)
        work = _work((self.assignment,), (self.seat,), self.stage)
        if work[0][1].policy != self.seat.policy:
            raise InvalidRequest("cannot confirm assignment dispatch")
        shared_goal = PROMPT.format(agents=1, workspace=self.workspace, goal=self.goal.strip())
        prompt = _prompts(receipts.Unrecorded(), shared_goal, 1, work, None, {})[1][1]
        scope = _scope_digest(
            self.host, self.account, self.shared, 1, DEFAULT_TIMEOUT, adapter=True, client=True, before_start=True
        )
        return scope, prompt

    def execute(
        self,
        recorder: receipts.Recorder,
        *,
        run: str,
        pipeline: str,
        bearer: str,
        adapter: LaunchAdapter,
        client: Provider,
        ready: Callable[[], bool],
        admit: Callable[[SeatPlan], bool],
        before_start: Callable[[SeatPlan], bool],
        stop: threading.Event,
    ) -> dict[str, Any]:
        """Use only the supervised original record, after the caller commits consumption of this key."""
        plan = dict(run=run, workspace=self.workspace, provider=self.provider, model=self.model, pipeline=pipeline)
        recovery = Recovery(self.account, admit, before_start=before_start)
        reporter = Reporter(adapter, run, recovery)
        work = _assigned((self.assignment,), adapter, plan, str(recorder.path), receipts.EVIDENCE, self.stage)
        if not ready() or not recorder.can_start():
            raise InvalidRequest("cannot confirm assignment dispatch")
        seats = _seats(
            self.host,
            bearer,
            recorder,
            reporter,
            self.shared,
            plan,
            _workers(plan, client, None, None),
            1,
            work,
            self.goal,
            1,
            DEFAULT_TIMEOUT,
            stop,
        )
        return _recovered(recorder, reporter, plan, seats)


def _ordinary_draw(
    plan: dict[str, Any],
    work: tuple[Assignment, ...] | None,
    agents: int,
    record: str | None,
    spec: dict[str, Any] | None,
) -> Selection:
    if spec is None:
        return None
    if record is None:
        raise InvalidRequest("--rollout needs --record")
    keys = [(one.id, one.version) for one in work] if work else None
    return allocation.resolve(spec, plan["workspace"], plan["provider"], plan["model"], keys, agents)


def _selection(
    stage: Stage,
    plan: dict[str, Any],
    work: Work | None,
    host: str,
    goal: str | None,
    spec: dict[str, Any] | None,
    scope: dict[str, Any],
) -> AbstractContextManager[Selection]:
    if not work or not goal:
        raise InvalidRequest("a pipeline needs assigned seats and an explicit stage goal")
    bindings = [
        receipts.limits_digest({"identity": identity, "brief": seat.prompt(), **_limits(work, n, plan["workspace"])})
        for n, (_, seat, identity) in enumerate(work, 1)
    ]
    tasks = tuple(task for task, _, _ in work)
    return stage.reserve(plan, tasks, bindings, remote.mcp_url(host), goal, spec, scope.get("resume", False))


def _scope(
    recovery: Recovery | None,
    host: str,
    shared: queue.Queue | None,
    concurrency: int,
    timeout: float,
    adapter: LaunchAdapter | None,
    client: Provider | None,
) -> dict[str, Any]:
    """Seal the host, account reference and execution settings. Credentials never enter the record."""
    if recovery is None:
        return {}
    scope = _scope_digest(
        host,
        recovery.account,
        shared,
        concurrency,
        timeout,
        adapter=adapter is not None,
        client=client is not None,
        before_start=recovery.before_start is not None,
    )
    return {"scope": scope, "resume": recovery.resume is not None}


def _scope_digest(
    host: str,
    account: str,
    shared: queue.Queue | None,
    concurrency: int,
    timeout: float,
    *,
    adapter: bool,
    client: bool,
    before_start: bool,
) -> str:
    capacity = shared.scope() if shared is not None else None
    settings: tuple[Any, ...] = (remote.mcp_url(host), account, capacity, concurrency, float(timeout), adapter, client)
    if before_start:
        settings += ("before_start",)  # Refuse continuation without the final check. Preserve older seals.
    return receipts.prompt_digest(json.dumps(settings))


def _record(
    record: str | None,
    schema: int,
    shared: queue.Queue | None,
    agents: int,
    plan: dict[str, Any],
    work: Work | None,
    scope: dict[str, Any],
) -> receipts.Recorder:
    if record is None:
        return receipts.Unrecorded()
    saved = []
    for number, (_, _, bound) in enumerate(work or (), 1):
        if schema in receipts.ORDERED:
            bound = bound | {"limits": receipts.limits_digest(_limits(work, number, plan["workspace"]))}
        saved.append(bound)
    apart_from = shared.path if shared else None
    return receipts.create(record, agents=agents, apart_from=apart_from, work=saved, schema=schema, **scope, **plan)


def _recovered(
    recorder: receipts.Recorder, reporter: Reporter, plan: dict[str, Any], attempted: list[dict[str, Any]]
) -> dict[str, Any]:
    """Give the durable account of all seats. An uncertain sibling leaves the aggregate unfinished."""
    if attempted and all(one["outcome"] is not None for one in recorder.previous.values()):
        recorder.note("finished")
    saved = receipts.inspect(recorder.path)
    seats = saved["seats"]
    return {
        **plan,
        "requested": len(seats),
        "completed": sum(one["outcome"] == "completed" for one in seats),
        "state": saved["run"]["state"],
        "states": saved["states"],
        "seats": seats,
        **recorder.report(),
        **reporter.report(),
    }


def _client(provider: str, client: Provider | None) -> Provider:
    """The provider a launch runs: a registered one by name, or the caller's own object under a new name."""
    if client is None:
        if provider not in PROVIDERS:
            raise InvalidRequest(f"unknown provider {provider!r}; this Baton has {', '.join(sorted(PROVIDERS))}")
        return PROVIDERS[provider]
    if provider in PROVIDERS or not (isinstance(provider, str) and ROLE_NAME.fullmatch(provider)):
        raise InvalidRequest(
            "a launch's own client needs a provider name that is not a registered one: a lowercase letter, "
            "then up to 31 lowercase letters, digits, _ or -"
        )
    if not all(callable(getattr(client, name, None)) for name in ("prepare", "turn", "failure")):
        raise InvalidRequest("a launch's own client needs `prepare`, `turn` and `failure` as a Provider has them")
    return client


@dataclass(frozen=True)
class _Worker:
    client: Provider
    model: str
    extra: str = ""


def _workers(
    plan: dict[str, Any], client: Provider, selection: Selection, candidate: Provider | None
) -> dict[str, _Worker]:
    """Resolve the two workers without granting either any new capability. Seal only references in the plan."""

    def configured(provider: Provider) -> Provider:
        if "profile" not in plan:
            return provider
        profile = from_snapshot(plan["profile"])
        assert profile is not None
        configure = getattr(provider, "with_profile", None)
        if configure is not None:
            return configure(profile)
        if profile.reasoning is not None:
            raise ConfigError("this provider cannot apply the profile's reasoning effort")
        return provider

    workers = {"A": _Worker(configured(client), plan["model"])}
    if selection is None:
        if candidate is not None:
            raise InvalidRequest("a candidate client needs a rollout")
        return workers
    draw, brief = selection
    name = draw["B"]["provider"]
    if name == plan["provider"]:
        if candidate is not None:
            raise InvalidRequest("a different client needs a distinct provider name")
        other = client
    else:
        if candidate is None and name not in PROVIDERS:
            raise InvalidRequest("unknown candidate provider")
        other = _client(name, candidate)
    extra = Seat(brief=brief).prompt()
    workers["B"] = _Worker(configured(other), draw["B"]["model"], extra)
    plan.update(provider="mixed", model="mixed", rollout=draw)
    return workers


def _prepare(workers: dict[str, _Worker], directory: Path) -> dict[str, Any]:
    prepared = {}
    for arm, worker in workers.items():
        # Provider catalogues can use the same fixed filename. Never let B overwrite A's.
        scratch = directory if len(workers) == 1 else Path(tempfile.mkdtemp(dir=directory))
        prepared[arm] = worker.client.prepare(worker.model, scratch)
    return prepared


def _seats(
    host: str,
    bearer: str,
    recorder: receipts.Recorder,
    reporter: Reporter,
    shared: queue.Queue | None,
    plan: dict[str, Any],
    workers: dict[str, _Worker],
    agents: int,
    work: Work | None,
    goal: str | None,
    concurrency: int,
    timeout: float,
    stop: threading.Event,
) -> list[dict[str, Any]]:
    """Run every seat of an accepted launch. A step the recorder cannot save is a step not taken.

    Neither is a step before a start that the launch adapter did not keep. What it is told after a start is
    told once, and a failure then changes nothing that happened.
    """
    workspace = plan["workspace"]
    if recorder.shared_refusal:
        reporter.halted.set()
        return []
    pending = [number for number in range(1, agents + 1) if number not in recorder.previous]
    if not pending:
        return []

    def planned() -> None:
        if work is not None and reporter.adapter is not None:
            for number in pending:
                reporter.tell("planned", number, **work[number - 1][2])

    if reporter.recovery is None:
        planned()
    with tempfile.TemporaryDirectory(prefix="baton-swarm-") as made:
        directory = Path(made)
        began = recorder.reading()
        prepared = _prepare(workers, directory)
        recorder.prepare(began, recorder.reading())
        if "profile" not in plan:
            goal, _ = _preflight(host, bearer, workspace, goal)
        shared_goal = PROMPT.format(agents=agents, workspace=workspace, goal=goal)
        given = _prompts(recorder, shared_goal, agents, work, plan.get("rollout"), workers)
        if reporter.recovery is not None:
            planned()  # no lifecycle callback on resume until the original prompts have been verified
        dispatch = _Dispatch(
            host,
            bearer,
            workspace,
            recorder,
            reporter,
            shared,
            work,
            plan,
            workers,
            prepared,
            given,
            directory,
            timeout,
            stop,
        )
        with ThreadPoolExecutor(concurrency) as pool:
            futures = [pool.submit(dispatch.seat, number) for number in pending]
            return [future.result() for future in futures]


@dataclass(repr=False)
class _Dispatch:
    """One supervisor's resources. A resumed supervisor sees the original aliases and all prompt bindings."""

    host: str
    bearer: str
    workspace: str
    recorder: receipts.Recorder
    reporter: Reporter
    shared: queue.Queue | None
    work: Work | None
    plan: dict[str, Any]
    workers: dict[str, _Worker]
    prepared: dict[str, Any]
    given: Prompts
    directory: Path
    timeout: float
    stop: threading.Event

    def __post_init__(self) -> None:
        self.lock = threading.Lock()

    def seat(self, number: int) -> dict[str, Any]:
        try:
            receipt = self.attempt(number)
            if not self.recorder.outcome(number, receipt):
                self.reporter.halted.set()
            _ended(self.recorder, self.reporter, number, receipt)
            return receipt
        except BaseException:
            self.reporter.halted.set()
            raise

    def attempt(self, number: int) -> dict[str, Any]:
        reporter, workspace, work = self.reporter, self.workspace, self.work
        run = reporter.run
        receipt: dict[str, Any] = {"seat": number, "run": run, "workspace": workspace, **self.given[number][2]}
        receipt |= {"alias": None, "code": None}
        own = None
        if work:
            selected = {}
            if "pipeline" in self.plan:
                selected = {name: receipt.get(name, self.plan[name]) for name in ("provider", "model")}
            own = SeatPlan(run, number, len(work), workspace, work[number - 1][0], **selected)
        try:
            with _capacity(self.shared, workspace, self.stop, self.recorder, reporter, number, own) as descriptors:
                if descriptors is None:
                    return {**receipt, "outcome": "not_started"}
                return self.admitted(number, receipt, descriptors, own)
        except (queue.Unavailable, receipts.Unavailable):
            if number not in reporter.refused:
                reporter.halted.set()
            return {**receipt, "outcome": "failed", "reason": "local_setup"}

    def ready(self, descriptors: tuple[int, ...], plan: SeatPlan | None) -> bool:
        """Provider setup may have taken time. Check both reservations again before creating a process."""
        recovery = self.reporter.recovery
        if recovery is not None and recovery.before_start is not None:
            if self.stop.is_set() or plan is None or not self.reporter.authorize(plan, starting=True):
                return False
        if not queue.held(self.shared, descriptors) or not self.recorder.can_start():
            self.reporter.halted.set()
        return not self.reporter.halted.is_set()

    @contextmanager
    def spawning(self, descriptors: tuple[int, ...]) -> Generator[bool]:
        recovery = self.reporter.recovery
        assert recovery and recovery._spawn
        with recovery._spawn() as allowed:
            yield allowed and queue.held(self.shared, descriptors) and self.recorder.can_start()

    def admitted(
        self, number: int, receipt: dict[str, Any], descriptors: tuple[int, ...], plan: SeatPlan | None
    ) -> dict[str, Any]:
        recorder, reporter = self.recorder, self.reporter
        recovery = reporter.recovery
        try:
            name = f"swarm-{reporter.run}-{number}"
            revision = self.plan.get("profile", {}).get("revision")
            bound = _bind(self.host, self.bearer, self.workspace, name, recorder.seat_refusals, revision)
            inspector = receipts.inspector_digest(bound["alias_id"])
            with self.lock:
                if inspector in recorder.inspectors:
                    raise Forbidden("this seat's alias is already another seat's")
                recorder.inspectors.add(inspector)
        except BatonError as error:
            if recovery is not None and error.code in receipts.SHARED_BIND_REFUSALS:
                reporter.halted.set()
            return {**receipt, "outcome": "refused", "reason": error.code}
        receipt |= {"alias": bound["alias"], "code": bound["code"]}
        told = {"alias": bound["alias"], "code": bound["code"]}
        kept = recorder.identity(number, **told, inspector=inspector if recorder.recoverable else None)
        if not kept or not reporter.tell("bound", number, **told):
            return {**receipt, "outcome": "failed", "reason": "local_setup"}
        if self.stop.is_set() or (recovery and reporter.halted.is_set()):
            return {**receipt, "outcome": "not_started"}
        seat_file: dict[str, Any] = {
            "url": remote.mcp_url(self.host),
            "bearer": self.bearer,
            "binding": bound["binding_token"],
        }
        if revision is not None:
            seat_file["profile_revision"] = revision
        seat_file |= recorder.seat_file(number, bound["alias_id"])
        seat_file |= _limits(self.work, number, self.workspace)
        credentials = _seat_files(self.directory / f"seat-{number}.json", seat_file)
        prompt, version, _ = self.given[number]
        # The adapter hears of a possible start before the marker is saved. No saved marker means no client.
        ready = credentials is not None and reporter.tell("starting", number, assignment=version)
        if self.stop.is_set() or (recovery and reporter.halted.is_set()):
            return {**receipt, "outcome": "not_started"}
        if credentials is None or not (ready and recorder.start(number, version)):
            return {**receipt, "outcome": "failed", "reason": "local_setup"}
        # The strict reading of the turn's end is taken once its outcome is decided, before any optional account
        # of it is asked for or saved. A turn with no started client has none, and its close reads its own.
        strict: list[tuple[str, int] | None] = []
        # The ninth argument hands the record the client's optional account of the turn, and decides nothing.
        arm = allocation.worker_arm(receipt.get("arm", "A"))
        worker = self.workers[arm]
        with recorder.lease(number) as lease:
            receipt |= _turn(
                worker.client,
                self.prepared[arm],
                worker.model,
                prompt,
                credentials,
                self.timeout,
                self.stop,
                descriptors + lease,
                functools.partial(_witness, recorder, worker.client, number),
                recorder.reading,
                functools.partial(recorder.ran, number),
                lambda: strict.append(monotonic.now()),
                reporter.halted if recovery else None,
                lambda: self.ready(descriptors, plan),
                functools.partial(self.spawning, descriptors) if recovery and recovery._spawn else None,
            )
        recorder.settle(number, receipt["outcome"] in ("timed_out", "interrupted"), *strict)
        if recorder.shared_refusal:
            reporter.halted.set()
        if any(secret in json.dumps(receipt) for secret in (self.bearer, bound["binding_token"])):
            receipt["reason"] = "withheld"  # an adapter's category quoted a credential
        return receipt


def _limits(work: Work | None, number: int, workspace: str) -> dict[str, Any]:
    """What the seat's private file tells its bridge of the seat's policy and result form. No model is shown it."""
    if not work:
        return {}
    assignment, own, _ = work[number - 1]
    limits = {} if own.policy is None else {"policy": own.policy.seat_file()}
    if own.form is not None:
        limits["form"] = bind(own.form, own.policy, workspace, assignment.identity()).seat_file()
    return limits


def _ended(recorder: receipts.Recorder, reporter: Reporter, number: int, receipt: dict[str, Any]) -> None:
    """Tell the launch adapter how a seat ended, with what its send log shows when the run is recorded."""
    if reporter.adapter is not None:
        ended = {name: receipt[name] for name in ("outcome", "reason", "seconds") if name in receipt}
        reporter.tell("outcome", number, **ended, **recorder.evidence(number, "result_type" in receipt))


@contextmanager
def _capacity(
    shared: queue.Queue | None,
    workspace: str,
    stop: threading.Event,
    recorder: receipts.Recorder,
    reporter: Reporter,
    number: int,
    plan: SeatPlan | None,
) -> Generator[tuple[int, ...] | None]:
    """Hold one seat's capacity and save its admission. Yields None for a seat that was stopped before it had any.

    The launch adapter is told the seat's queue entry, then its admission or its cancellation, each with the
    queue ticket's local ID when there is a queue. An entry or an admission it does not keep admits nothing.
    """
    held: dict[str, str] = {}
    recorder.mark(number, "dispatched")  # optional, and kept only on a run that asked for such readings

    def entered(ticket: str) -> None:
        held["ticket"] = ticket
        if not reporter.tell("queued", number, **held):
            raise queue.Unavailable("the launch adapter did not keep this seat's queue entry")

    halted = reporter.halted if reporter.recovery else None
    check = reporter.recovery._waiting if reporter.recovery else None
    reserve = functools.partial(queue.reserve, waiting_check=check) if check else queue.reserve
    with reserve(shared, workspace, stop, entered, halted=halted) as descriptors:
        ready = descriptors is not None and not stop.is_set()
        if ready and halted is not None and descriptors is not None:
            ready = plan is not None and recorder.saved and reporter.authorize(plan)
            if ready and not (queue.held(shared, descriptors) and recorder.can_start()):
                halted.set()
        if not ready or stop.is_set() or (halted and halted.is_set()):
            reporter.tell("cancelled", number, **held)
            yield None
            return
        recorder.admit(number)
        if not reporter.tell("admitted", number, **held):
            raise queue.Unavailable("the launch adapter did not keep this seat's admission")
        if halted and (stop.is_set() or halted.is_set()):
            yield None
            return
        yield descriptors


def _prompts(
    recorder: receipts.Recorder,
    shared_goal: str,
    agents: int,
    work: Work | None,
    draw: dict[str, Any] | None,
    workers: dict[str, _Worker],
) -> Prompts:
    """Each seat's prompt, the digest of that prompt and what its receipts say of its assignment.

    The digest of the shared prompt is saved for the run. An assigned seat's own prompt adds its assignment,
    without the advice on send_message when its result form names its kinds, and then the adapter's brief.
    The digest of each such whole prompt is saved with the run's, before any seat is dispatched, and a seat's
    start marker repeats its own.
    """
    if work is None and draw is None:
        return dict.fromkeys(range(1, agents + 1), (shared_goal, recorder.assign(shared_goal), {}))
    given = {}
    for number in range(1, agents + 1):
        prompt, bound = shared_goal, {}
        if work is not None:
            one, seat, bound = work[number - 1]
            prompt += one.prompt(seat.form is None or seat.form.kinds is None) + seat.prompt()
        if draw is not None:
            picked = allocation.selected(draw, number)
            prompt += workers[allocation.worker_arm(picked["arm"])].extra
            bound = bound | picked
        given[number] = (prompt, receipts.prompt_digest(prompt), bound)
    recorder.assign(shared_goal, [digest for _, digest, _ in given.values()])
    return given


def _require_bounds(
    workspace: str, model: str, agents: int, goal: str | None, concurrency: int | None, timeout: float
) -> int:
    """Refuse a request outside the launcher's own ceilings, and return how many seats run at once.

    `docs/swarm.md` says what each ceiling protects.
    """
    if type(agents) is not int or not 1 <= agents <= MAX_AGENTS:
        raise InvalidRequest(f"--agents must be a whole number from 1 to {MAX_AGENTS}")
    concurrency = min(agents, DEFAULT_CONCURRENCY) if concurrency is None else concurrency
    if type(concurrency) is not int or not 1 <= concurrency <= MAX_CONCURRENCY:
        raise InvalidRequest(f"--concurrency must be a whole number from 1 to {MAX_CONCURRENCY}")
    if not 0 < timeout <= MAX_TIMEOUT:
        raise InvalidRequest(f"--timeout must be more than 0 and at most {MAX_TIMEOUT:g} seconds")
    if not MODEL.fullmatch(model):
        raise InvalidRequest("--model must be a model name of letters, digits and . _ : / -")
    if not workspace or not (goal is None or usable_swarm_goal(goal)):
        raise InvalidRequest(f"name a workspace, and give --goal 1 to {MAX_SWARM_GOAL} characters that are not blank")
    return concurrency


def require_guest_seat(me: dict[str, Any], workspace: str) -> None:
    """Refuse unless `whoami` shows an ephemeral guest on the named workspace, so no role's login or mapped alias."""
    if (me.get("credential_role"), me.get("effective_role"), me.get("agent_kind")) != ("guest", "guest", "ephemeral"):
        raise Forbidden("a swarm seat is an ephemeral guest; this login or alias acts as a configured role")
    if me.get("workspace") != workspace:
        raise Forbidden(f"this host does not serve the workspace {workspace!r}")


def preview(
    host: str,
    bearer: str,
    *,
    workspace: str,
    provider: str,
    model: str,
    agents: int | None,
    assignments: str | None,
    goal: str | None,
    concurrency: int | None,
    timeout: float,
    record: str | None,
    rollout: dict[str, Any] | None,
    profile: str | None = None,
) -> dict[str, Any]:
    """Read the host and validate a CLI plan. No provider commands, claims or record creation."""
    client = _client(provider, None)
    agents, work = _workload(workspace, agents, assignments)
    concurrency = _require_bounds(workspace, model, agents, goal, concurrency, timeout)
    plan = dict(workspace=workspace, provider=provider, model=model)
    draw = _ordinary_draw(plan, work, agents, record, rollout)
    _workers(plan, client, draw, None)
    shared = queue.configured()
    if record is not None:
        receipts.check_destination(Path(record), shared.path if shared else None)
    _, me = _preflight(host, bearer, workspace, goal, profile)
    selected = me.get("swarm_profile")
    listed = _ask(host, bearer, "list_topics", {}, revision=selected["revision"] if selected else None).get("topics")
    if not isinstance(listed, list) or not all(isinstance(t, dict) for t in listed):
        raise InvalidRequest("Could not verify topics on this host")
    available = [t for t in listed if isinstance(t.get("members"), list) and len(t["members"]) >= 2]
    warnings = []
    if me.get("guest_board_access") is not True:
        warnings.append("Board-wide guest access is unconfirmed. Check roles.guest.can_view_all_conversations.")
    if not available:
        warnings.append("For new threads, use create_topic with two named members and a role with can_create_topics.")
    if record is None:
        warnings.append(
            "A profiled launch needs --record." if selected else "Add --record to reopen this run in the dashboard."
        )
    return {
        "dry_run": True,
        **({"profile": selected} if selected else {}),
        "workspace": workspace,
        "provider": provider,
        "agents": agents,
        "concurrency": concurrency,
        "timeout": timeout,
        "recording": record is not None,
        "rollout": draw is not None,
        "guest_board_access": me.get("guest_board_access") is True if "guest_board_access" in me else None,
        "topics": len(listed),
        "topics_with_members": len(available),
        "warnings": warnings,
        "cost": "A real launch may incur charges. Baton sets no dollar or token cap.",
        "unchecked": "Provider installation, login, model availability and posting quotas are checked separately.",
    }


def _preflight(
    host: str, bearer: str, workspace: str, goal: str | None, profile: str | Profile | None = None
) -> tuple[str, dict[str, Any]]:
    """Confirm the host's assignment and settle the goal in one guest identity check."""
    revision = profile.snapshot()["revision"] if isinstance(profile, Profile) else None
    me = _ask(host, bearer, "whoami", {} if goal is not None else {"swarm_goal_for": workspace}, revision=revision)
    require_guest_seat(me, workspace)
    if profile is not None:
        me["swarm_profile"] = _confirmed(me, profile).snapshot()
    elif "swarm_profile" in me:
        raise Forbidden("this launcher needs --profile")
    goal = goal if goal is not None else me.get("swarm_goal")
    if goal is None or not usable_swarm_goal(goal):
        raise InvalidRequest(
            f"the host gave no usable swarm_goal for the workspace {workspace!r}; set it under [workspace] "
            "on the host, or pass --goal"
        )
    return goal.strip(), me


def _ask(
    host: str,
    bearer: str,
    tool: str,
    arguments: dict[str, Any],
    allowed: frozenset[str] = receipts.SEAT_REFUSALS,
    *,
    revision: str | None = None,
) -> Any:
    """Call the host. A refusal keeps the host's code when it is one of a fixed list, and never the host's words."""
    try:
        pin: dict[str, Any] = {"profile_revision": revision} if revision else {}
        answer = remote.call(host, bearer, tool, arguments, **pin)
    except BatonError as error:
        code = error.code if error.code in allowed else "host_error"
        raise remote.RemoteRefusal(code, f"the host refused or failed {tool}") from None
    if not isinstance(answer, dict):
        raise remote.RemoteRefusal("host_error", f"the host gave no usable answer to {tool}")
    return answer


def _bind(
    host: str, bearer: str, workspace: str, name: str, allowed: frozenset[str], revision: str | None = None
) -> dict[str, Any]:
    """A new alias for one seat, with the host's own word on who its binding is. Nobody keeps its passphrase."""
    bound = _ask(
        host, bearer, "claim_alias", {"name": name, "passphrase": secrets.token_urlsafe(32)}, allowed, revision=revision
    )
    if not all(isinstance(bound.get(key), str) for key in ("alias_id", "alias", "code", "binding_token")):
        raise remote.RemoteRefusal("host_error", "the host gave no usable binding")
    me = _ask(host, bearer, "whoami", {"token": bound["binding_token"]}, allowed, revision=revision)
    require_guest_seat(me, workspace)
    if me.get("alias") != name or bound["alias"] != name:
        raise Forbidden("the host did not bind this seat's own alias")
    # The code goes into receipts, the record and a launch adapter's events. So it must be a code in shape, and
    # the one the host itself gives for this binding. Anything else, such as an echoed credential, binds nothing.
    if not receipts.FIELDS["code"](bound["code"]) or me.get("code") != bound["code"]:
        raise Forbidden("the host did not confirm a usable code for this seat's alias")
    return bound


def _seat_files(credentials: Path, seat_file: dict[str, Any]) -> Path | None:
    """Write the seat's private credentials file and make its empty working directory; None when either fails."""
    try:
        with os.fdopen(os.open(credentials, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
            json.dump(seat_file, file)
        credentials.with_suffix("").mkdir()
    except OSError:
        return None
    return credentials


def _witness(recorder: receipts.Recorder, client: Any, number: int, stdout: bytes) -> None:
    """Hand the record what the launch's client object can say of one turn beyond how it ended.

    Only a run that asked for `receipts.EVIDENCE` keeps any of it. `observed` and `timings` are optional
    methods of a provider object, each given the client's output. A client without them, one that raises
    and one that answers in any other shape leave nothing, and the turn's outcome is decided as it always
    was. Nothing here is printed, put in a receipt or told to a launch adapter.
    """
    if recorder.schema != receipts.EVIDENCE:
        return
    for name, keep in (("observed", recorder.observed), ("timings", recorder.timed)):
        try:  # looking the method up is inside too, since a property may raise as well as a call
            told = getattr(client, name, None)
            if callable(told):
                keep(number, told(stdout))
        except Exception:  # whatever an optional account raised, nothing of it is kept
            continue


def _turn(
    client: Provider,
    prepared: Any,
    model: str,
    prompt: str,
    credentials: Path,
    timeout: float,
    stop: threading.Event,
    descriptors: tuple[int, ...],
    saw: Callable[[bytes], None] | None = None,
    clock: Callable[[], Any] | None = None,
    ran: Callable[[Any, Any], None] | None = None,
    settled: Callable[[], None] | None = None,
    halted: threading.Event | None = None,
    ready: Callable[[], bool] | None = None,
    spawn: Callable[[], AbstractContextManager[bool]] | None = None,
) -> dict[str, Any]:
    """Run the seat's one turn in the empty directory made beside its credentials, and say how it ended.

    `run_process` checks `stop` once more right before it would start the client. `saw` is given the output of
    a client that was started, whatever became of it, and decides nothing here.

    `settled` is called once for a client that was started, as soon as how it ended is decided and before
    `ran` and `saw`. The caller reads there the clock its strict close keeps, so nothing optional, however
    slow, is before that reading. It is no optional step, and what it raises is not dropped.

    `clock` is read straight before and after the call that runs the process, and `ran` is given the two
    readings only for a process that was started. So nothing the provider does to build the turn, read its
    output or judge it is between them, and a client that never started has no readings. Neither decides
    anything, and whatever either raises is dropped.
    """
    try:
        turn = client.turn(prepared, model, prompt, [sys.executable, "-m", "baton.swarm.bridge", str(credentials)])
    except Exception as error:
        if halted is None:
            raise
        _provider_fault(halted, error)
        return {"outcome": "failed", "reason": "client_not_started"}
    if halted is not None and (halted.is_set() or ready is None or not ready()):
        return {"outcome": "not_started"}

    def spare(optional: Callable[..., Any] | None, *given: Any) -> Any:
        try:
            return None if optional is None else optional(*given)
        except Exception:  # an optional reading or account that failed leaves the turn exactly as it was
            return None

    began = spare(clock)
    try:
        run = functools.partial(run_process, spawn=spawn) if spawn else run_process
        result = run(
            turn.argv,
            stdin=turn.stdin,
            env=turn.env,
            cwd=str(credentials.with_suffix("")),
            timeout=timeout,
            max_stdout=MAX_OUTPUT,
            stop=stop,
            halted=halted,
            pass_fds=descriptors,
        )
    except TransportError as error:
        if halted is not None:
            _provider_fault(halted, error)
        return {"outcome": "failed", "reason": "client_not_started"}
    ended = spare(clock)
    if result.cancelled and result.returncode is None:  # stopped before the client was started
        return {"outcome": "not_started"}
    receipt = _outcome(client, result, halted)
    if settled is not None:  # the strict reading of the turn's end, before anything optional can take time
        settled()
    spare(ran, began, ended)
    spare(saw, result.stdout)
    return receipt


def _provider_fault(halted: threading.Event, error: Exception) -> None:
    """A provider can surface an authority, queue or storage failure. Stop admissions in that case."""
    refused = isinstance(error, TransportError) and error.category in (Category.AUTHENTICATION, Category.RATE_LIMITED)
    if refused or isinstance(error, (BatonError, ConfigError, OSError)):
        halted.set()


def _outcome(client: Provider, result: Any, halted: threading.Event | None) -> dict[str, Any]:
    """How a client that was started ended, from its process and the provider's own word on its output."""
    seconds = {"seconds": round(result.elapsed, 1)}
    if result.cancelled:
        return {"outcome": "interrupted", **seconds}
    if result.timed_out:
        return {"outcome": "timed_out", **seconds}
    if result.truncated:
        return {"outcome": "failed", "reason": "output_limit", **seconds}
    try:
        problem = client.failure(result.returncode, result.stdout)
    except Exception as error:
        if halted is None:
            raise
        _provider_fault(halted, error)
        problem = "classification_failed"
    if halted is not None and problem is not None:
        if (
            not isinstance(problem, str)
            or problem not in receipts.FAILURES
            or problem in ("client_not_started", "local_setup")
        ):
            problem = "other"
    if problem is not None:
        return {"outcome": "failed", "reason": problem, **seconds}
    return {"outcome": "completed", **seconds}
