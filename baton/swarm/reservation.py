"""Book or prepare one verified private child. Neither operation admits or starts a worker."""

from __future__ import annotations

import json
import secrets
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from baton import remote
from baton.config import ROLE_NAME
from baton.database import Connection, Row
from baton.errors import InvalidRequest
from baton.swarm import capacity, dispatch, launcher, queue, receipts, settlement
from baton.swarm.adapter import MAX_BRIEF, Seat
from baton.swarm.dispatch import _occupied, _require, _store, _utc, record_path
from baton.swarm.feedback import Outcome, Snapshot
from baton.swarm.observer import HandoffStopped, Observer
from baton.swarm.pipeline import PrivateOutput
from baton.swarm.pipeline.lineage import digest
from baton.swarm.pipeline.routing import restrict
from baton.swarm.settlement import Claim as Claim


@dataclass(frozen=True, kw_only=True, repr=False)
class Offer:
    selection: dispatch.Selection
    parent: PrivateOutput
    receipt: str  # authenticated digest of receipts.inspect on the producer


@dataclass(frozen=True, kw_only=True, repr=False)
class Request:
    """The authority checks the original store, entire offer, approved route and pending limits."""

    offer: Offer
    position: int
    store: Path
    store_identity: tuple[int, int]
    provider: str
    model: str
    max_pending: int
    max_pending_micros: int


def _identity(path: Path) -> tuple[int, int]:
    info = _store(path)
    return info.st_dev, info.st_ino


def _plan(
    path: Path, *, phase: str = "reserve", prompt: str | None = None
) -> tuple[dict[str, Any], dict[str, Any], str]:
    names, records, saved = receipts._snapshot(path)
    run = saved["run"]
    _require(run["state"] == "unfinished")
    expected = ["plan", "bound"]
    files = {receipts.RUN_LOG}
    if phase != "reserve":
        expected.append("assigned")
        _require(records[2]["assignments"] == [prompt])
    if phase == "start":
        expected.extend(["admitted", "identity", "starting"])
        files.update({"intact-1", "sends-1.jsonl"})
        (seat,) = saved["seats"]
        _require(seat["send_log"] == "incomplete" and not (seat["sends"] or seat["attempts"] or seat["reads"]))
    _require(names == files and [r["event"] for r in records] == expected)
    return run, records[1], settlement.origin(path, records)


def record_digest(path: Path) -> str:
    """Compare this intact private plan's directory, journal and contents to the saved decision."""
    return _plan(path)[2]


def origin_digest(path: Path) -> str:
    """Read just the original reservation proof. No assertion about the outcome of subsequent execution."""
    _, lines, saved = receipts._snapshot(path)
    _require(saved["run"]["state"] != "damaged")
    return settlement.origin(path, lines)


_fingerprint = receipts.fingerprint


def parent_ref(outcome: Outcome) -> str:
    """An immutable private answer from this exact accepted assignment."""
    _require(outcome.status == "accepted" and bool(outcome.finding))
    return "private:" + digest([outcome.proposal.dump(), outcome.finding])


def _verified(offer: Offer, snapshot: Snapshot, pin: str) -> Offer:
    choice = dispatch._validated(offer.selection)
    parent, item = offer.parent, choice.proposal
    _require((choice.goal, choice.seen) == (snapshot.goal, snapshot.seen))
    _require(choice.goal.policy.revision == pin and not item.tools and not item.assignment.targets)
    _require(choice.brief is None or 0 < len(choice.brief.strip()) <= MAX_BRIEF)
    _require(item.dependencies == (parent.assignment_id,) and type(parent.version) is int)
    (source,) = (row for row in snapshot.outcomes if row.proposal.assignment.id == parent.assignment_id)
    _require(source.proposal.assignment.version == parent.version and parent_ref(source) == parent.ref)
    _require(source.proposal.reviewer != source.proposal.worker)
    _require(choice.stage.private_inputs == {choice.key: (parent.ref,)})
    return replace(offer, selection=choice)


def _producer(db: Connection, store: Path, offer: Offer, snapshot: Snapshot) -> None:
    """Intake with a matching reference, a disputed attempt or a copied receipt cannot supply this parent."""
    parent = offer.parent
    workspace = offer.selection.goal.workspace
    record = receipts.inspect(record_path(store, workspace, parent.assignment_id))
    _require(_fingerprint(record) == offer.receipt)
    run = record["run"]
    (seat,) = record["seats"]
    (source,) = (row.proposal for row in snapshot.outcomes if row.proposal.assignment.id == parent.assignment_id)
    _require(run["workspace"] == workspace and run["id"] == parent.run and run["state"] == "finished")
    _require(all(seat.get(key) == value for key, value in source.assignment.identity().items()))
    _require(seat["policy_revision"] == source.policy_revision)
    _require(seat["state"] == "returned" and seat["outcome"] == "completed" and seat["send_log"] == "complete")
    match = db.execute(
        """SELECT identity, details FROM lineage JOIN attempts USING(run,seat)
           JOIN launches USING(run) JOIN decisions USING(identity)
           WHERE ref=? AND run=? AND seat=1 AND identity=? AND seal=? AND exclusion IS NULL
             AND state='returned' AND outcome='completed' AND disputed=0""",
        (parent.ref, parent.run, f"{parent.assignment_id}/{parent.version}", run["pipeline"]),
    ).one()
    details = json.loads(match["details"], object_pairs_hook=receipts.unique_keys)
    if "reservation" in details:
        _require(settlement.confirmed(db, offer.selection.stage.pipeline, store, match["identity"], details))


def _capacity(db: Connection, request: Request, cost: int | None = None) -> str | None:
    """Approved totals for outstanding reservations in this pipeline, independent of the snapshot's limits."""
    count = committed = 0
    pipeline = request.offer.selection.stage.pipeline
    rows = db.execute("SELECT * FROM decisions WHERE json_extract(details, '$.reservation') IS NOT NULL")
    for row in rows:
        details = json.loads(row["details"], object_pairs_hook=receipts.unique_keys)
        if not settlement.confirmed(db, pipeline, request.store, row["identity"], details):
            ceiling = details["reservation"]["ceiling_micros"]
            _require(type(ceiling) is int and ceiling >= 0)
            count += 1
            committed += ceiling
    slots, budget = request.max_pending, request.max_pending_micros
    # A preparation checks the totals with its own reservation already included.
    seats = capacity.project(
        unit="slots", used=0, outstanding=count, requested=int(cost is not None), limit=slots, inclusive=True
    )
    if not seats.fits:
        return "queue_full"
    spend = capacity.project(
        unit="micros", used=0, outstanding=committed, requested=cost or 0, limit=budget, inclusive=True
    )
    if not spend.fits:
        return "budget_exhausted"
    return None


@dataclass(frozen=True, repr=False)
class _Booking:
    request: Request
    snapshot: Snapshot
    path: Path
    now: Callable[[], datetime]
    stop: threading.Event

    @property
    def offer(self) -> Offer:
        return self.request.offer

    def ready(self) -> bool:
        _require(_identity(self.request.store) == self.request.store_identity)
        _require(_utc(self.now()) < self.offer.selection.expires)
        return not self.stop.is_set()

    def terms(self) -> dict[str, Any]:
        """Replay the frozen proposal from the pin. Keep the brief, task text and raw findings out of storage."""
        choice = self.offer.selection
        stage = choice.stage
        route = [stage.name, stage.baseline, stage.pipeline.run, self.request.provider, self.request.model]
        return {
            "pin": choice.goal.policy.revision,
            "ceiling_micros": choice.goal.ceiling_micros,
            "parent": asdict(self.offer.parent),
            "receipt": self.offer.receipt,
            "proposal": receipts.prompt_digest(choice.proposal.dump()),
            "brief": digest(choice.brief),
            "expires": choice.expires.isoformat(),
            "route": digest(route),
            "store": list(self.request.store_identity),
        }

    def binding(self) -> dict[str, Any]:
        choice = self.offer.selection
        seat = Seat(policy=choice.goal.policy, selection="assigned")
        limits = receipts.limits_digest({"policy": choice.goal.policy.seat_file()})
        return choice.proposal.assignment.identity() | seat.identity() | {"limits": limits}

    def verify(
        self, db: Connection, *, receipt: str | None = None, phase: str = "reserve", prompt: str | None = None
    ) -> dict[str, Any]:
        """Require the exact plan at this phase and the single original undisputed pipeline attempt."""
        choice = self.offer.selection
        terms = self.terms()
        run, bound, record = _plan(self.path, phase=phase, prompt=prompt)
        _require(bound == {"event": "bound", "run": run["id"], "seat": 1, "at": bound["at"], **self.binding()})
        _require(run["workspace"] == choice.goal.workspace)
        _require(run["provider"] == self.request.provider and run["model"] == self.request.model)
        row, details = settlement.decision(db, f"{choice.key}/{choice.seen.revision}")
        _require(row["state"] == "planned" and row["outcome"] is None and row["disputed"] == 0)
        _require(row["run"] == run["id"] and row["seal"] == run["pipeline"])
        _require(("consumed" in details) == (phase != "reserve"))
        _require(not details.keys() & {"output", "output_proof", "execution", "not_started"})
        _require(details["assignment_id"] == choice.key and details["version"] == choice.seen.revision)
        _require(details["record_digest"] == record and (receipt is None or record == receipt))
        _require(details["reservation"] == terms and details["parents"] == [self.offer.parent.ref])
        edge = db.execute("SELECT ref FROM inputs WHERE identity=?", (row["identity"],)).one()
        _require(edge["ref"] == self.offer.parent.ref)
        _require((details["stage"], details["baseline"]) == (choice.stage.name, choice.stage.baseline))
        _require((details["provider"], details["model"]) == (self.request.provider, self.request.model))
        _require(details["aliases"] == sorted(choice.aliases | {choice.key}))
        return dict(
            run=run["id"],
            pipeline=run["pipeline"],
            record=self.path.name,
            plan=terms["pin"],
            key=choice.key,
            version=choice.seen.revision,
            state="planned",
            starts=0,
        )

    def save(self, db: Connection, config: Row) -> None:
        choice = self.offer.selection
        stage = replace(choice.stage, exclusive_keys=choice.aliases | {choice.key})
        work = (choice.proposal.assignment,)
        plan: dict[str, Any] = dict(
            run=secrets.token_hex(4),
            workspace=choice.goal.workspace,
            provider=self.request.provider,
            model=self.request.model,
        )
        _require(config["host"] is not None)
        stage._pin(db, config["host"], plan | {"host": config["host"]}, choice.goal.objective)
        terms = self.terms()
        stage._book(db, plan, work, [digest(terms)], None, config["seed"], False, reservation=terms)
        # No recovery scope or assigned prompt. A generic launch cannot resume this untouched record.
        _require(self.ready())
        receipts.create(self.path, agents=1, schema=receipts.EVIDENCE, work=[self.binding()], **plan).close()
        db.execute(
            "UPDATE decisions SET details=json_set(details, '$.record_digest', ?) WHERE identity=?",
            (record_digest(self.path), f"{choice.key}/{choice.seen.revision}"),
        )

    def check_inputs(self, db: Connection) -> None:
        choice = self.offer.selection
        for name in choice.aliases - {choice.key}:
            _require(not _occupied(record_path(self.path.parent, choice.goal.workspace, name)))
        _producer(db, self.path.parent, self.offer, self.snapshot)

    def book(self, db: Connection, config: Row) -> dict[str, Any]:
        choice = self.offer.selection
        self.check_inputs(db)
        if not self.ready():
            return {"status": "stopped", "starts": 0}
        if _occupied(self.path):
            replayed = self.verify(db) | {"status": "replayed"}
            return replayed if self.ready() else {"status": "stopped", "starts": 0}
        # A different callback cannot turn the same input into a second reservation.
        used = db.execute(
            "SELECT 1 FROM decisions WHERE json_extract(details, '$.reservation.pin')=? LIMIT 1",
            (choice.goal.policy.revision,),
        ).fetchone()
        _require(used is None)
        stage = replace(choice.stage, exclusive_keys=choice.aliases | {choice.key})
        stage._unused(db, (choice.proposal.assignment,))
        reason = _capacity(db, self.request, choice.goal.ceiling_micros)
        if not self.ready():
            return {"status": "stopped", "starts": 0}
        if reason:
            return {"status": reason, "starts": 0}
        self.save(db, config)
        result = self.verify(db) | {"status": "reserved"}
        _require(self.ready())
        return result


def _options(provider: str, model: str, slots: int, budget: int) -> None:
    _require(bool(ROLE_NAME.fullmatch(provider)) and receipts.FIELDS["model"](model))
    _require(all(type(n) is int and n >= 0 for n in (slots, budget)))


def _storage(observer: Observer, request: Request) -> queue.Queue | None:
    shared = queue.configured()
    others = [observer.directory, request.offer.selection.stage.pipeline.directory]
    if shared:
        others.append(shared.path)
    for other in others:
        _require(not (request.store.is_relative_to(other) or other.is_relative_to(request.store)))
    return shared


def one(
    *,
    observer: Observer,
    position: int,
    pin: str,
    replay: Callable[[int, str], Snapshot],
    select: Callable[[Snapshot, Snapshot | None], Offer | None],
    store: Path,
    provider: str,
    model: str,
    max_pending: int,
    max_pending_micros: int,
    authorize: Callable[[Request], bool],
    stop: threading.Event,
    now: Callable[[], datetime],
) -> dict[str, Any]:
    """Book the current deterministic winner, or recover a lost acknowledgement. Never start a worker."""
    failure = {"status": "refused", "starts": 0}
    try:
        _require(isinstance(stop, threading.Event))
        with observer.current(position, pin, replay, stop=stop) as pair:
            if pair is None or stop.is_set():
                return {"status": "stopped", "starts": 0}
            _options(provider, model, max_pending, max_pending_micros)
            root = _identity(store)
            current, previous = pair
            initial = select(current, previous)
            if initial is None:
                return {"status": "stopped" if stop.is_set() else "idle", "starts": 0}
            offer = _verified(initial, current, pin)
            choice = offer.selection
            path = record_path(store, choice.goal.workspace, choice.key)
            pipeline = choice.stage.pipeline
            request = Request(
                offer=offer,
                position=position,
                store=store,
                store_identity=root,
                provider=provider,
                model=model,
                max_pending=max_pending,
                max_pending_micros=max_pending_micros,
            )
            booking = _Booking(request, current, path, now, stop)
            _storage(observer, request)
            with pipeline.transaction() as (db, config):
                if not booking.ready():
                    return {"status": "stopped", "starts": 0}
                _require(authorize(request) is True)
                checked = select(current, previous)
                _require(checked is not None and _verified(checked, current, pin) == offer)
                if not booking.ready():
                    return {"status": "stopped", "starts": 0}
                failure = {"status": "held", "starts": 0, "key": choice.key}
                return booking.book(db, config)
    except HandoffStopped:
        # Never obscure a possible partial write, even when the observer did persist the stop.
        return failure if failure["status"] == "held" else {"status": "stopped", "starts": 0}
    except Exception:
        # Storage failures cannot confirm a durable stop. Keep private exception details out of the response.
        return failure


@dataclass(frozen=True, kw_only=True, repr=False)
class Preparation:
    """Private context for a fresh preparation grant. The original offer contains the exact assignment."""

    claim: Claim
    request: Request
    current: Snapshot
    host: str
    account: str
    queue: queue.Queue


@dataclass(frozen=True, repr=False)
class Prepared:
    status: str
    assignment: Preparation | None = None
    binding: str | None = None
    starts: int = 0


type _Select = Callable[[Snapshot, Claim | None], Offer | None]


def _winner(original: Snapshot, current: Snapshot, claim: Claim, offer: Offer, select: _Select) -> None:
    """Re-rank only after proving this exact native claim. Never turn the adjusted copy into an observation."""
    if current is original:
        return
    choice = offer.selection
    policy = replace(original.goal.policy, revision=current.goal.policy.revision)
    _require(current.goal == replace(original.goal, policy=policy) and current.outcomes == original.outcomes)
    seen = current.seen
    _require(seen.pending == original.seen.pending | {claim.key})
    adjusted = replace(seen, pending=seen.pending - {claim.key})
    expected_seen = replace(
        original.seen, revision=seen.revision, free_slots=seen.free_slots, remaining_micros=seen.remaining_micros
    )
    _require(adjusted == expected_seen)
    # Only the observation version and policy pin can differ in the winning proposal.
    task = replace(choice.proposal.assignment, version=seen.revision)
    proposal = replace(choice.proposal, assignment=task, policy_revision=policy.revision)
    expected = replace(choice, goal=current.goal, seen=adjusted, proposal=proposal)
    fresh = select(current, claim)
    if fresh is None:
        raise InvalidRequest("no current winner")
    checked = _verified(fresh, replace(current, seen=adjusted), policy.revision)
    _require(checked == replace(offer, selection=expected))


def _proof(
    db: Connection,
    config: Row,
    booking: _Booking,
    candidate: Preparation,
    *,
    phase: str = "reserve",
    prompt: str | None = None,
) -> None:
    """Verify both sides of the original reservation, including the launcher's routing and seal."""
    claim, request = candidate.claim, candidate.request
    booking.check_inputs(db)
    native = booking.verify(db, receipt=claim.receipt, phase=phase, prompt=prompt)
    _require(all(native[name] == getattr(claim, name) for name in ("key", "version", "run", "pipeline", "plan")))
    _require(config["host"] == digest(remote.mcp_url(candidate.host)))
    choice = request.offer.selection
    stage = replace(choice.stage, exclusive_keys=choice.aliases | {choice.key})
    baseline = db.execute("SELECT * FROM stages WHERE name=?", (stage.name,)).one()
    route = (stage.name, stage.baseline, request.provider, request.model, digest(choice.goal.objective))
    _require(tuple(baseline) == route)
    plan = dict(run=claim.run, workspace=choice.goal.workspace, provider=request.provider, model=request.model)
    terms = booking.terms()
    stage._book(db, plan, (choice.proposal.assignment,), [digest(terms)], None, config["seed"], True, reservation=terms)
    _require(plan["pipeline"] == claim.pipeline)


def _route(candidate: Preparation) -> tuple[str, str]:
    """Compute the native single-seat prompt and execution scope with no host, client, ticket or journal."""
    request = candidate.request
    choice = request.offer.selection
    goal, task = choice.goal, choice.proposal.assignment
    _require(request.provider not in launcher.PROVIDERS and receipts.FIELDS["assignment_id"](candidate.account))
    _require(choice.brief is None or len(choice.brief) <= MAX_BRIEF)
    endpoint = urlsplit(candidate.host)
    _require(endpoint.scheme in ("http", "https") and bool(endpoint.hostname))
    _require(not endpoint.query and not endpoint.fragment and endpoint.username is None)
    timeout = launcher.DEFAULT_TIMEOUT
    launcher._require_bounds(goal.workspace, request.model, 1, goal.objective, 1, timeout)
    seat = restrict(task, Seat(brief=choice.brief, policy=goal.policy, selection="assigned"))
    _require(seat.policy == goal.policy)
    work = ((task, seat, task.identity() | seat.identity()),)
    shared = launcher.PROMPT.format(agents=1, workspace=goal.workspace, goal=goal.objective.strip())
    prompt = launcher._prompts(receipts.Unrecorded(), shared, 1, work, None, {})[1][1]
    scope = launcher._scope_digest(
        candidate.host, candidate.account, candidate.queue, 1, timeout, adapter=True, client=True, before_start=True
    )
    return scope, prompt


def _binding(candidate: Preparation) -> str:
    return candidate.claim.binding(candidate.request.store_identity, *_route(candidate))


def _bind(db: Connection, claim: Claim, binding: str, confirm: Callable[[], None]) -> str:
    identity = f"{claim.key}/{claim.version}"
    saved = db.execute("SELECT details FROM decisions WHERE identity=?", (identity,)).one()
    details = json.loads(saved["details"], object_pairs_hook=receipts.unique_keys)
    _require("handoff" not in details or details["handoff"] == binding)
    # Selection, receipt verification or a queue read may have outlived the original grant.
    confirm()
    if "handoff" in details:
        return "replayed"
    updated = db.execute(
        "UPDATE decisions SET details=json_insert(details, '$.handoff', ?) WHERE identity=?",
        (binding, identity),
    )
    _require(updated.rowcount == 1)
    return "ready"


def _prepare(
    db: Connection,
    config: Row,
    booking: _Booking,
    candidate: Preparation,
    select: _Select,
    authorize: Callable[[Preparation], bool],
) -> Prepared:
    def confirm() -> None:
        _require(booking.ready() and authorize(candidate) is True and booking.ready())

    original, request, claim = booking.snapshot, candidate.request, candidate.claim
    _require(booking.ready())
    _proof(db, config, booking, candidate)
    binding = _binding(candidate)
    _winner(original, candidate.current, claim, request.offer, select)
    confirm()
    checked = select(original, None)
    _require(checked is not None and _verified(checked, original, claim.plan) == request.offer)
    _winner(original, candidate.current, claim, request.offer, select)
    _proof(db, config, booking, candidate)
    reason = _capacity(db, request)
    live = queue._observed()
    if live is None or live[0].scope() != candidate.queue.scope():
        raise InvalidRequest("the shared queue changed")
    _require(booking.ready())
    if reason or len(live[1]) >= candidate.queue.limit:
        return Prepared(reason or "queue_full")
    status = _bind(db, claim, binding, confirm)
    _require(booking.ready())
    return Prepared(status, candidate, binding)


def _candidate(
    pair: tuple[Snapshot, Snapshot | None],
    claim: Claim,
    observer: Observer,
    pin: str,
    select: _Select,
    store: Path,
    host: str,
    account: str,
    provider: str,
    model: str,
    max_pending: int,
    max_pending_micros: int,
    stop: threading.Event,
    now: Callable[[], datetime],
) -> tuple[_Booking, Preparation]:
    current, original = pair
    _require(type(claim) is Claim and type(claim.version) is int and receipts.FIELDS["digest"](claim.plan))
    _require(receipts.FIELDS["digest"](claim.receipt))
    if original is None or current.goal.policy.revision != pin:
        raise InvalidRequest("missing original or current evidence")
    _options(provider, model, max_pending, max_pending_micros)
    root = _identity(store)
    selected = select(original, None)
    if selected is None:
        raise InvalidRequest("no original winner")
    offer = _verified(selected, original, claim.plan)
    request = Request(
        offer=offer,
        position=original.position,
        store=store,
        store_identity=root,
        provider=provider,
        model=model,
        max_pending=max_pending,
        max_pending_micros=max_pending_micros,
    )
    shared = _storage(observer, request)
    if shared is None:
        raise InvalidRequest("a shared queue is required")
    candidate = Preparation(claim=claim, request=request, current=current, host=host, account=account, queue=shared)
    path = record_path(store, original.goal.workspace, offer.selection.key)
    return _Booking(request, original, path, now, stop), candidate


def prepare(
    *,
    claim: Claim,
    observer: Observer,
    position: int,
    pin: str,
    replay: Callable[[int, str], Snapshot],
    select: _Select,
    store: Path,
    host: str,
    account: str,
    provider: str,
    model: str,
    max_pending: int,
    max_pending_micros: int,
    authorize: Callable[[Preparation], bool],
    stop: threading.Event,
    now: Callable[[], datetime],
) -> Prepared:
    """Bind a verified reservation to one route. Recheck even on replay. Never admit or start a worker."""
    try:
        _require(isinstance(stop, threading.Event))
        origin = claim.plan if type(claim) is Claim else None
        with observer.current(position, pin, replay, stop=stop, origin=origin) as pair:
            if pair is None or stop.is_set():
                return Prepared("stopped")
            booking, candidate = _candidate(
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
            with booking.offer.selection.stage.pipeline.transaction() as (db, config):
                result = _prepare(db, config, booking, candidate, select, authorize)
        return Prepared("held") if stop.is_set() else result
    except HandoffStopped:
        return Prepared("stopped")
    except Exception:
        return Prepared("held")
