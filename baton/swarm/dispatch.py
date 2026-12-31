"""Reserve and launch just the selected assignment. See docs/swarm-adapters.md.

The trusted selector reopens the same reviewed inputs. Neither a planner proposal nor an earlier
grant is authority. Only the native launch record owns the key, including after an interruption.
"""

from __future__ import annotations

import os
import stat
import threading
import time
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

from baton import datadir
from baton.config import ROLE_NAME
from baton.config.profiles import Profile, from_snapshot
from baton.database import Connection
from baton.errors import InvalidRequest
from baton.swarm import launcher, planning, queue, receipts
from baton.swarm.adapter import LaunchAdapter, Recovery, Seat, SeatPlan
from baton.swarm.pipeline import Stage
from baton.swarm.policy import SEND
from baton.swarm.providers import Provider
from baton.swarm.standing import Batch


@dataclass(frozen=True, kw_only=True, repr=False)
class Selection:
    """One currently eligible proposal. Bind the reviewed inputs through the policy revision and stage."""

    goal: planning.Goal
    seen: planning.Observation
    proposal: planning.Proposal
    stage: Stage
    expires: datetime
    aliases: frozenset[str] = frozenset()
    brief: str | None = None
    standing: Batch | None = None

    @property
    def key(self) -> str:
        return self.proposal.assignment.id

    def _seat(self) -> Seat:
        return Seat(brief=self.brief, policy=self.goal.policy, selection="assigned")


@dataclass(frozen=True, kw_only=True, repr=False)
class Request:
    """Private context for the independent authority. Never give it to a worker or write it to a log.

    `profile` is the host's confirmed swarm profile for this credential, the same in every phase, or `None`.
    """

    selection: Selection
    host: str
    account: str
    provider: str
    model: str
    store: Path
    queue: queue.Queue
    phase: Literal["reserve", "admit", "start"] = "reserve"
    run: str | None = None
    ticket: str | None = None
    profile: Profile | None = None


def _require(allowed: bool) -> None:
    if not allowed:
        raise InvalidRequest("cannot confirm assignment dispatch")


def _normalized(profile: Profile | None) -> bool:
    # Only a whole, validated profile is pinned. A name, snapshot or altered copy is not one.
    return profile is None or (type(profile) is Profile and from_snapshot(profile.snapshot()) == profile)


def record_path(store: Path, workspace: str, key: str) -> Path:
    """A version, new route, stage or pipeline run never gives this key a second record."""
    _require(store.is_absolute() and bool(ROLE_NAME.fullmatch(workspace)) and receipts.FIELDS["assignment_id"](key))
    return datadir.canonical(store) / f"{workspace}.{key}"


def _store(store: Path) -> os.stat_result:
    info = store.lstat()
    _require(store.resolve(strict=True) == store and stat.S_ISDIR(info.st_mode))
    _require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700)
    return info


def _occupied(path: Path) -> bool:
    try:
        path.lstat()  # Even an empty directory or a dangling link holds this key.
    except FileNotFoundError:
        return False
    return True


def _utc(value: datetime) -> datetime:
    # Comparisons in the same time zone ignore fold during a repeated hour.
    _require(value.utcoffset() is not None)
    return value.astimezone(UTC)


def _validated(choice: Selection) -> Selection:
    goal, seen, stage = choice.goal, choice.seen, choice.stage
    expires = _utc(choice.expires)
    (decision,) = planning.dry_run(goal, seen, [choice.proposal.dump()])
    _require(decision.reason == "eligible" and decision.proposal == choice.proposal)
    _require(isinstance(choice.aliases, frozenset) and all(map(receipts.FIELDS["assignment_id"], choice.aliases)))
    _require(not any(seen.blocked(key) or key in seen.accepted or key in seen.completed for key in choice.aliases))
    _require(goal.workspace == stage.pipeline.workspace and not stage.exclusive_keys)
    _require(stage._booking is None)
    if choice.standing is not None:
        batch = choice.standing
        _require(batch.native is not None and batch.native[0] == stage.pipeline)
        _require(batch.evidence.snapshot.goal == goal and batch.evidence.snapshot.seen == seen)
        _require(choice.aliases == batch.evidence.aliases.get(choice.key, frozenset()))
        _require(batch.proposals[:1] == (choice.proposal,))
    # The supervisor may reuse a mutable dictionary when rebuilding the private input mapping.
    frozen = replace(stage, private_inputs=MappingProxyType(dict(stage.private_inputs)))
    return replace(choice, stage=frozen, expires=expires)


class _Guard(LaunchAdapter):
    ticket: str | None = None
    digest: str | None = None
    busy: bool = False

    def __init__(
        self,
        request: Request,
        select: Callable[[], Selection | None],
        authorize: Callable[[Request], bool],
        stop: threading.Event,
        now: Callable[[], datetime],
    ) -> None:
        self.request, self.select, self.authorize = request, select, authorize
        self.stop, self.now = stop, now
        self.root = _store(request.store)
        choice = request.selection
        self.other = tuple(record_path(request.store, choice.goal.workspace, k) for k in choice.aliases - {choice.key})

    def seat(self, plan: SeatPlan) -> Seat:
        choice = self.request.selection
        _require(plan.seat == plan.agents == 1 and plan.workspace == choice.goal.workspace)
        _require(plan.assignment == choice.proposal.assignment)
        self.plan = replace(plan, provider=self.request.provider, model=self.request.model)
        return choice._seat()

    def observe(self, event: dict[str, Any]) -> None:
        _require(event["run"] == self.plan.run and event["seat"] == 1)
        if event["event"] == "queued":
            self.ticket = event["ticket"]
        if event["event"] == "starting":
            self.digest = event["assignment"]

    def _queue(self, request: Request) -> None:
        shared = queue.configured()
        _require(shared is not None and shared.scope() == request.queue.scope())

    def _ticket(self, request: Request) -> queue.Ticket:
        # Wait at most one FIFO polling interval, only for a busy directory.
        # No grant, reservation, host request or process is retried.
        deadline = time.monotonic() + 0.1
        while True:
            try:
                (ticket,) = (item for item in queue.tickets() if item["id"] == request.ticket)
                return ticket
            except queue.Changing:
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    _require(not self.stop.wait(min(0.01, remaining)))
                    _require(_utc(self.now()) < request.selection.expires)
                    self._queue(request)
                    if time.monotonic() < deadline:
                        continue
                self.busy = True
                raise

    def _current(self, request: Request) -> None:
        choice = request.selection
        self._queue(request)
        if request.run is not None:
            ticket = self._ticket(request)
            _require(
                ticket["state"] == "active"
                and ticket["workspace"] == choice.goal.workspace
                and ticket["label"] == request.queue.label
            )
            _require(not any(map(_occupied, self.other)))
            _require(choice.stage.pending(request.run, choice.proposal.assignment))
        _require(os.path.samestat(self.root, _store(request.store)))
        _require(_utc(self.now()) < choice.expires and not self.stop.is_set())

    def waiting(self) -> bool:
        choice = self.request.selection
        batch = choice.standing
        assert batch is not None
        try:
            with batch.controls.observer._transaction(read_only=True) as (db, state):
                batch._current(db, state)
                batch._fresh(batch.evidence)
                return _utc(self.now()) < choice.expires
        except Exception:
            return False

    @contextmanager
    def booking(self) -> Generator[Callable[[Connection], dict[str, Any]]]:
        """Take the observer before the pipeline. The latter supplies its own locked connection."""
        choice = self.request.selection
        batch = choice.standing
        assert batch is not None
        with batch.controls.observer._transaction() as (db, state):

            def confirm(lineage: Connection) -> dict[str, Any]:
                _require(batch.native == (choice.stage.pipeline, self.request.store))
                _require(self.authorize(self.request) is True)
                batch._check(batch._current(db, state), (choice.proposal,), lineage)
                self._current(self.request)
                return {
                    "id": batch.item.id,
                    "revision": batch.item.revision,
                    "ceiling_micros": choice.goal.ceiling_micros,
                }

            yield confirm

    @contextmanager
    def locked(self, request: Request) -> Generator[bool]:
        choice = request.selection
        batch = choice.standing
        assert batch is not None
        with batch.controls.observer._transaction() as (db, state), choice.stage.pipeline.transaction() as (lineage, _):
            _require(self.authorize(request) is True)
            batch._check(batch._current(db, state), (choice.proposal,), lineage, request.run)
            self._queue(request)
            _require(os.path.samestat(self.root, _store(request.store)) and not any(map(_occupied, self.other)))
            _require(not self.stop.is_set() and _utc(self.now()) < choice.expires)
            yield True

    def spawn(self) -> AbstractContextManager[bool]:
        return self.locked(replace(self.request, phase="start", run=self.plan.run, ticket=self.ticket))

    def check(self, phase: Literal["reserve", "admit", "start"], plan: SeatPlan | None = None) -> bool:
        request = self.request
        if phase != "reserve":
            _require(plan == self.plan and self.ticket is not None)
            request = replace(request, phase=phase, run=self.plan.run, ticket=self.ticket)
        self._current(request)
        if request.selection.standing is not None:
            # The batch reopens current evidence under both locks. Re-running the planner would
            # select a different occurrence once this one is reserved.
            if phase == "reserve" and request.profile is not None:
                # Pinned credentials require a host identity check before local booking.
                _require(self.authorize(request) is True)
            if phase == "admit":
                with self.locked(request):
                    return True
            return True  # booking and spawn have their own final locked checks
        _require(self.authorize(request) is True)
        current = self.select()
        _require(current is not None and _validated(current) == request.selection)
        self._current(request)
        return True


def _receipt(report: dict[str, Any], guard: _Guard, path: Path, held: dict[str, Any]) -> dict[str, Any]:
    """Confirm the same successful execution in both accounts. Neither proves acceptance."""
    saved = receipts.inspect(path)
    run = saved["run"]
    _require(report["record"] == {"saved": True, "path": str(path)} and run["record_schema"] == receipts.EVIDENCE)
    _require(report["run"] == run["id"] == guard.plan.run and report["pipeline"] == run["pipeline"])
    _require(
        report["workspace"] == run["workspace"] == guard.plan.workspace and report["requested"] == run["agents"] == 1
    )
    _require(
        report["provider"] == run["provider"] == guard.plan.provider
        and report["model"] == run["model"] == guard.plan.model
    )
    _require(report["state"] == run["state"] == "finished" and report["seats"] == saved["seats"])
    (seat,) = saved["seats"]
    _require(all(seat[k] == v for k, v in guard.plan.assignment.identity().items()))
    _require(seat["policy_revision"] == held["plan"])
    # The durable plan names exactly the profile the authority saw, and an ordinary record names none.
    pinned = guard.request.profile
    _require(run.get("profile") == report.get("profile") == (None if pinned is None else pinned.snapshot()))
    result = dict(held, run=run["id"], state=seat["state"], outcome=seat["outcome"])
    if guard.busy and seat["outcome"] == "not_started":
        result["reason"] = "queue_busy"
    if seat["outcome"] == "completed":
        _require(report["completed"] == 1 and seat["state"] == "returned" and seat["send_log"] == "complete")
        _require(guard.digest is not None and seat["assignment"] == guard.digest)
        _require(report["lifecycle"] == {"delivered": True, "refused": [], "halted": False})
        # A closed log can contain a saved "no reply". Keep the execution visible but hold the assignment.
        if seat["sends"] and (
            not guard.request.selection.goal.policy.offers(SEND)
            or any(send["status"] == "unknown" for send in seat["sends"])
        ):
            return result
        result["status"] = "returned"
    return result


def one(
    host: str,
    bearer: str,
    *,
    store: Path,
    account: str,
    provider: str,
    model: str,
    client: Provider,
    select: Callable[[], Selection | None],
    authorize: Callable[[Request], bool],
    stop: threading.Event,
    now: Callable[[], datetime],
    profile: Profile | None = None,
) -> dict[str, Any]:
    """Offer exactly one assignment. No fallback, retry, continuation, review or publication.

    `profile` is `turn.profile` from `launcher.profiled` for this same credential. The launcher confirms it
    with the host and pins its revision on every request of this launch. It is never chosen or replaced here.
    """
    failure: dict[str, Any] = {"status": "refused"}
    try:
        _require(isinstance(stop, threading.Event) and not stop.is_set() and callable(authorize))
        _require(all(type(s) is str and s.strip() for s in (host, bearer, account, provider, model)))
        _require(all(callable(getattr(client, name, None)) for name in ("prepare", "turn", "failure")))
        _require(_normalized(profile))
        shared = queue.configured()
        if shared is None:
            return failure
        _require(not (store.is_relative_to(shared.path) or shared.path.is_relative_to(store)))
        initial = select()
        if initial is None:
            return {"status": "idle"}
        choice = _validated(initial)
        request = Request(
            selection=choice,
            host=host,
            account=account,
            provider=provider,
            model=model,
            store=store,
            queue=shared,
            profile=profile,
        )
        path = record_path(store, choice.goal.workspace, choice.key)
        guard = _Guard(request, select, authorize, stop, now)
        held = dict(
            status="held",
            state="unknown",
            reviewed=False,
            key=choice.key,
            version=choice.seen.revision,
            plan=choice.goal.policy.revision,
            record=path.name,
        )
        if _occupied(path) or any(map(_occupied, guard.other)):
            return held

        standing = choice.standing is not None
        if standing and not guard.waiting():
            return held
        guard.check("reserve")
        if any(map(_occupied, guard.other)):
            return held
        failure = held  # From here a lost response may refer to a durable reservation.
        report = launcher.launch(
            host,
            bearer,
            workspace=choice.goal.workspace,
            provider=provider,
            model=model,
            client=client,
            goal=choice.goal.objective,
            assignments=choice.proposal.assignment,
            concurrency=1,
            stop=stop,
            record=str(path),
            record_schema=receipts.EVIDENCE,
            adapter=guard,
            stage=replace(
                choice.stage, exclusive_keys=choice.aliases | {choice.key}, _booking=guard.booking if standing else None
            ),
            recovery=Recovery(
                account,
                lambda plan: guard.check("admit", plan),
                before_start=lambda plan: guard.check("start", plan),
                _waiting=guard.waiting if standing else None,
                _spawn=guard.spawn if standing else None,
            ),
            profile=profile,
        )
        return _receipt(report, guard, path, held)
    except Exception:
        # Never echo exceptions from the selector, authority, filesystem, host or provider.
        return failure
