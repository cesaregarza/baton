"""Opt-in, single-use execution of a prepared private assignment. No retry, review or publication."""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from baton.database import Connection, Row
from baton.swarm import launcher, queue, receipts, reservation, settlement
from baton.swarm.adapter import LaunchAdapter, Recovery, Reporter, Seat, SeatPlan
from baton.swarm.dispatch import _require
from baton.swarm.feedback import Snapshot
from baton.swarm.observer import HandoffStopped, Observer
from baton.swarm.pipeline import Pipeline
from baton.swarm.pipeline.lineage import digest
from baton.swarm.providers import Provider, Turn
from baton.swarm.reservation import Claim, Preparation
from baton.swarm.settlement import Cancellation as Cancellation

type _Phase = Literal["reserve", "admit", "start"]


@dataclass(frozen=True, kw_only=True, repr=False)
class Execution:
    """Private, independent authority request. A prepared binding alone never grants execution."""

    assignment: Preparation
    binding: str
    phase: _Phase
    ticket: str | None


def _held(starts: int | None = 0, status: str = "held") -> dict[str, Any]:
    return dict(status=status, starts=starts, reviewed=False)


def receipt(*, pipeline: Pipeline, store: Path, claim: Claim, binding: str) -> dict[str, Any]:
    """Read an already settled execution without a grant, host, queue or client."""
    try:
        with pipeline.transaction(read_only=True) as (db, _):
            return settlement.verify(db, pipeline, store, claim, binding)
    except Exception:
        return _held()


def recover(*, pipeline: Pipeline, store: Path, claim: Claim, binding: str) -> dict[str, Any]:
    """Finish an interrupted commit from a complete receipt. Never reopen the seat or start work."""
    try:
        with pipeline.transaction() as (db, _):
            return settlement.verify(db, pipeline, store, claim, binding, reconcile=True)
    except Exception:
        return _held()


def settle_not_started(
    *,
    pipeline: Pipeline,
    store: Path,
    claim: Claim,
    binding: str,
    authorize: Callable[[Cancellation], bool],
) -> dict[str, Any]:
    """Release pending capacity for a separately authorized, provably unstarted or abandoned attempt."""
    try:
        return settlement.cancel(pipeline, store, claim, binding, authorize)
    except Exception:
        return _held()


def _capacity(db: Connection, request: Execution) -> str | None:
    candidate = request.assignment
    live = queue._observed()
    if live is None:
        return "held"
    _require(live[0].scope() == candidate.queue.scope())
    if request.phase == "reserve":
        if len(live[1]) >= candidate.queue.limit:
            return "queue_full"
    else:
        (ticket,) = (row for row in live[1] if row["id"] == request.ticket)
        _require(ticket["state"] == "active" and ticket["label"] == candidate.queue.label)
        _require(ticket["workspace"] == candidate.current.goal.workspace)
    return reservation._capacity(db, candidate.request)


@dataclass(repr=False)
class _Guard(LaunchAdapter):
    booking: reservation._Booking
    candidate: Preparation
    binding: str
    observer: Observer
    replay: Callable[[int, str], Snapshot]
    select: reservation._Select
    authorize: Callable[[Execution], bool]
    ticket: str | None = None
    starts: int | None = 0

    @property
    def pipeline(self) -> Pipeline:
        return self.booking.offer.selection.stage.pipeline

    def seat(self, plan: SeatPlan) -> Seat:
        choice = self.booking.offer.selection
        _require(plan == SeatPlan(self.candidate.claim.run, 1, 1, choice.goal.workspace, choice.proposal.assignment))
        return Seat(brief=choice.brief, policy=choice.goal.policy, selection="assigned")

    def observe(self, event: dict[str, Any]) -> None:
        _require(event["run"] == self.candidate.claim.run and event["seat"] == 1)
        if event["event"] == "queued":
            self.ticket = event["ticket"]

    def check(self, db: Connection, config: Row, phase: _Phase) -> str | None:
        booking, candidate = self.booking, self.candidate
        claim, request = candidate.claim, candidate.request
        grant = Execution(assignment=candidate, binding=self.binding, phase=phase, ticket=self.ticket)
        _require(booking.ready())
        scope, prompt = reservation._route(candidate)
        _require(claim.binding(request.store_identity, scope, prompt) == self.binding)
        _, details = settlement.decision(db, claim.identity)
        _require(details["handoff"] == self.binding)
        if phase != "reserve":
            _require(details["scope"] == scope and details["prompt"] == prompt)
            _require(details["consumed"] == self.binding)
        reservation._proof(db, config, booking, candidate, phase=phase, prompt=prompt)
        reservation._winner(booking.snapshot, candidate.current, claim, booking.offer, self.select)
        reason = _capacity(db, grant)
        if reason:
            return reason
        _require(booking.ready() and self.authorize(grant) is True and booking.ready())
        selected = self.select(booking.snapshot, None)
        checked = None if selected is None else reservation._verified(selected, booking.snapshot, claim.plan)
        _require(checked == booking.offer)
        reservation._winner(booking.snapshot, candidate.current, claim, booking.offer, self.select)
        reservation._proof(db, config, booking, candidate, phase=phase, prompt=prompt)
        reason = _capacity(db, grant)
        if reason:
            return reason
        _require(booking.ready() and self.authorize(grant) is True and booking.ready())
        if phase == "reserve":
            # Commit the single use before touching the provider, host or queue. Even an empty tail is held.
            updated = db.execute(
                """UPDATE decisions SET details=json_insert(
                       details, '$.consumed', ?, '$.scope', ?, '$.prompt', ?, '$.clearance', 0
                   )
                   WHERE identity=? AND json_type(details, '$.consumed') IS NULL
                     AND json_type(details, '$.scope') IS NULL AND json_type(details, '$.clearance') IS NULL
                     AND json_type(details, '$.prompt') IS NULL""",
                (self.binding, scope, prompt, claim.identity),
            )
            _require(updated.rowcount == 1)
        elif phase == "start":
            # The launcher writes its starting marker before the final check. Preserve the distinction
            # between a denied marker and a possible process start, even if its supervisor dies here.
            updated = db.execute(
                """UPDATE decisions SET details=json_set(details, '$.clearance', 1)
                   WHERE identity=? AND json_extract(details, '$.clearance')=0""",
                (claim.identity,),
            )
            _require(updated.rowcount == 1)
        return None

    def active(self, plan: SeatPlan, phase: _Phase) -> bool:
        request, claim = self.candidate.request, self.candidate.claim
        current = self.candidate.current
        work = request.offer.selection.proposal.assignment
        expected = SeatPlan(claim.run, 1, 1, current.goal.workspace, work, request.provider, request.model)
        _require(plan == expected and self.ticket is not None)
        with self.observer.current(
            current.position, current.goal.policy.revision, self.replay, stop=self.booking.stop, origin=claim.plan
        ) as pair:
            _require(pair == (current, self.booking.snapshot))
            with self.pipeline.transaction() as (db, config):
                _require(self.check(db, config, phase) is None)
        if phase == "start":
            self.starts = None  # A crash after this grant may leave only the native start marker.
        return self.booking.ready()


@dataclass(repr=False)
class _Capture:
    """Bind successful stdout to this one attempt before the launcher saves a completed outcome."""

    guard: _Guard
    client: Provider

    def __getattr__(self, name: str) -> Any:
        # Retain the launcher's optional, bounded observations and timings from the original client.
        return getattr(self.client, name)

    def prepare(self, model: str, scratch: Path) -> Any:
        return self.client.prepare(model, scratch)

    def turn(self, prepared: Any, model: str, prompt: str, mcp_server: list[str]) -> Turn:
        return self.client.turn(prepared, model, prompt, mcp_server)

    def failure(self, returncode: int | None, stdout: bytes) -> str | None:
        self.guard.starts = 1
        failure = self.client.failure(returncode, stdout)
        if failure is not None:
            return failure
        claim = self.guard.candidate.claim
        output = hashlib.sha256(stdout).hexdigest()
        with self.guard.pipeline.transaction() as (db, _):
            row, details = settlement.decision(db, claim.identity)
            _require(row["run"] == claim.run and details["consumed"] == self.guard.binding)
            proof = digest([self.guard.binding, output])
            changed = db.execute(
                """UPDATE decisions SET details=json_insert(details, '$.output', ?, '$.output_proof', ?)
                   WHERE identity=? AND json_type(details, '$.output') IS NULL
                     AND json_type(details, '$.output_proof') IS NULL""",
                (output, proof, claim.identity),
            )
            _require(changed.rowcount == 1)
        return None


def _run(guard: _Guard, bearer: str, client: Provider, recorder: receipts.Recorder) -> dict[str, Any]:
    candidate = guard.candidate
    request, claim = candidate.request, candidate.claim
    choice = request.offer.selection
    plan = dict(
        run=claim.run,
        workspace=choice.goal.workspace,
        provider=request.provider,
        model=request.model,
        pipeline=claim.pipeline,
    )
    recovery = Recovery(
        candidate.account,
        lambda seat: guard.active(seat, "admit"),
        before_start=lambda seat: guard.active(seat, "start"),
    )
    reporter = Reporter(guard, claim.run, recovery)
    work = launcher._assigned(
        (choice.proposal.assignment,), guard, plan, str(recorder.path), receipts.EVIDENCE, choice.stage
    )
    _require(guard.booking.ready() and recorder.can_start())
    seats = launcher._seats(
        candidate.host,
        bearer,
        recorder,
        reporter,
        candidate.queue,
        plan,
        launcher._workers(plan, _Capture(guard, client), None, None),
        1,
        work,
        choice.goal.objective,
        1,
        launcher.DEFAULT_TIMEOUT,
        guard.booking.stop,
    )
    report = launcher._recovered(recorder, reporter, plan, seats)
    (seat,) = report["seats"]
    if seat["state"] == "may_have_started":
        guard.starts = None
    elif seat["state"] == "returned":
        guard.starts = 1
    elif seat["outcome"] is not None:
        guard.starts = 0
    _require(report["record"]["saved"] and report["completed"] == 1 and report["state"] == "finished")
    result = recover(pipeline=guard.pipeline, store=request.store, claim=claim, binding=guard.binding)
    _require(result["status"] == "replayed")
    return result | {"status": "returned", "starts": 1}


def one(
    *,
    claim: Claim,
    binding: str,
    observer: Observer,
    position: int,
    pin: str,
    replay: Callable[[int, str], Snapshot],
    select: reservation._Select,
    store: Path,
    host: str,
    bearer: str,
    account: str,
    provider: str,
    model: str,
    client: Provider,
    max_pending: int,
    max_pending_micros: int,
    authorize: Callable[[Execution], bool],
    stop: threading.Event,
    now: Callable[[], datetime],
) -> dict[str, Any]:
    """Execute only the original prepared seat, or reconcile it. Treat every ambiguity as a hold."""
    guard = None
    try:
        _require(isinstance(stop, threading.Event) and type(claim) is Claim and receipts.FIELDS["digest"](binding))
        _require(type(bearer) is str and bool(bearer.strip()) and client is not None)
        launcher._client(provider, client)
        with settlement.supervise(store, observer.workspace, claim, binding) as recorder:
            with observer.current(position, pin, replay, stop=stop, origin=claim.plan) as pair:
                if pair is None:
                    return _held(status="stopped")
                booking, candidate = reservation._candidate(
                    pair,
                    claim,
                    observer,
                    pin,
                    select,
                    store,
                    host,
                    account,
                    provider,
                    model,
                    max_pending,
                    max_pending_micros,
                    stop,
                    now,
                )
                guard = _Guard(booking, candidate, binding, observer, replay, select, authorize)
                _require(booking.path == recorder.path and reservation._binding(candidate) == binding)
                with guard.pipeline.transaction() as (db, config):
                    _, details = settlement.decision(db, claim.identity)
                    if "consumed" in details:
                        return settlement.verify(db, guard.pipeline, store, claim, binding, reconcile=True)
                    reason = guard.check(db, config, "reserve")
                    if reason:
                        return _held(status=reason)
            _require(reservation.record_digest(booking.path) == claim.receipt)
            return _run(guard, bearer, client, recorder)
    except HandoffStopped:
        return _held(status="stopped")
    except Exception:
        return _held(guard.starts if guard else 0)
