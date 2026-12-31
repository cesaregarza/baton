"""Trusted, local controls over recurring work. No cursor, timer or worker of their own."""

from __future__ import annotations

import json
from collections.abc import Callable, Generator, Iterable, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType

from baton.database import Connection, Row
from baton.errors import InvalidRequest
from baton.swarm import capacity, feedback, planning, receipts
from baton.swarm.observer import _STANDING, Observer
from baton.swarm.pipeline import Pipeline
from baton.swarm.pipeline.lineage import machine_id


def _require(ok: bool) -> None:
    if not ok:
        raise InvalidRequest("cannot confirm standing assignment")


@dataclass(frozen=True)
class Spec:
    goal: str
    route: str
    scope: str
    trigger: str
    priority: int
    max_open: int

    def __post_init__(self) -> None:
        _require(all(map(machine_id, (self.goal, self.route, self.scope, self.trigger))))
        _require(type(self.priority) is int and type(self.max_open) is int and self.max_open > 0)


@dataclass(frozen=True, repr=False)
class Revision:
    id: str
    revision: int
    state: str
    spec: Spec
    binding: str
    author: str
    changed: str
    reason: str


def _read(row: Row) -> Revision:
    values = dict(row)
    values["spec"] = Spec(**json.loads(row["spec"], object_pairs_hook=receipts.unique_keys))
    return Revision(**values)


def _heads(db: Connection) -> tuple[Revision, ...]:
    if not db.table_exists("standing"):
        return ()
    rows = db.execute("""SELECT * FROM standing JOIN
        (SELECT id,max(revision) revision FROM standing GROUP BY id) USING(id,revision)""")
    return tuple(sorted(map(_read, rows), key=lambda item: (-item.spec.priority, item.id)))


def _latest(db: Connection, key: str) -> Revision | None:
    row = db.execute("SELECT * FROM standing WHERE id=? ORDER BY revision DESC LIMIT 1", (key,)).fetchone()
    return _read(row) if row else None


@dataclass(frozen=True, kw_only=True, repr=False)
class Evidence:
    """Local snapshot with gross availability before the commitments below and in the native pipeline."""

    snapshot: feedback.Snapshot
    expires: datetime
    # Other unresolved work by occurrence key -> (standing ID or None, worst-case micros).
    outstanding: Mapping[str, tuple[str | None, int]]
    aliases: Mapping[str, frozenset[str]] = field(default_factory=dict)
    # Same per-origin observations as progress.report, including retired assignments.
    scoped: Mapping[str, planning.Observation] | None = None

    def __post_init__(self) -> None:
        for key, names in self.aliases.items():
            _require(machine_id(key) and isinstance(names, frozenset) and all(map(machine_id, names)))
        object.__setattr__(self, "aliases", MappingProxyType(dict(self.aliases)))
        if self.scoped is not None:
            object.__setattr__(self, "scoped", MappingProxyType(dict(self.scoped)))


type _Source = Callable[[Revision], Evidence]
type _Planner = Callable[[planning.Goal, planning.Observation], Iterable[planning.Proposal]]
type _Native = tuple[Pipeline, Path]


@dataclass(frozen=True, repr=False)
class Controls:
    """Callbacks authenticate the current caller and resolve immutable meanings in this workspace."""

    observer: Observer
    authorize: Callable[[str, str, str, Spec], str | None]
    resolve: Callable[[str, Spec], tuple[planning.Goal, str] | None]
    now: Callable[[], datetime] = lambda: datetime.now(UTC)

    def _author(self, operation: str, key: str, spec: Spec) -> str:
        author = self.authorize(self.observer.workspace, operation, key, spec)
        if not isinstance(author, str) or not author.strip():
            raise InvalidRequest("standing operation not authorized")
        return author

    def _binding(self, spec: Spec) -> tuple[planning.Goal, str]:
        resolved = self.resolve(self.observer.workspace, spec)
        if resolved is None:
            raise InvalidRequest("missing standing binding")
        goal, meaning = resolved
        _require(goal.workspace == self.observer.workspace and isinstance(meaning, str) and bool(meaning.strip()))
        return goal, receipts.prompt_digest(json.dumps([asdict(goal), meaning], sort_keys=True, default=sorted))

    def current(self) -> tuple[Revision, ...]:
        """Only the caller's visible assignments, including paused and retired ones."""
        with self.observer._transaction(read_only=True) as (db, _):
            visible = []
            for item in _heads(db):
                author = self.authorize(self.observer.workspace, "list", item.id, item.spec)
                if isinstance(author, str) and author.strip():
                    visible.append(item)
            return tuple(visible)

    def history(self, key: str) -> tuple[Revision, ...]:
        with self.observer._transaction(read_only=True) as (db, _):
            if not db.table_exists("standing"):
                return ()
            rows = tuple(map(_read, db.execute("SELECT * FROM standing WHERE id=? ORDER BY revision", (key,))))
            for item in rows:
                self._author("inspect", key, item.spec)
            return rows

    def change(
        self, key: str, operation: str, *, reason: str, expected: int | None = None, spec: Spec | None = None
    ) -> Revision:
        """Create once, or compare and append exactly one authorized successor."""
        _require(machine_id(key) and isinstance(reason, str) and bool(reason.strip()))
        _require(operation in ("create", "revise", "pause", "resume", "retire"))
        _require((operation in ("create", "revise")) == (spec is not None))
        _require(spec is None or type(spec) is Spec)
        with self.observer._transaction() as (db, state):
            if not db.table_exists("standing"):
                db.create_optional_tables((_STANDING,))
            prior = _latest(db, key)
            if prior is None:
                _require(operation == "create" and expected is None)
                number, status = 1, "active"
            else:
                _require(type(expected) is int and expected == prior.revision and prior.state in ("active", "paused"))
                transitions = {"revise": prior.state, "retire": "retired"}
                transitions.update({"pause": "paused"} if prior.state == "active" else {"resume": "active"})
                _require(operation in transitions)
                number, status = prior.revision + 1, transitions[operation]
                spec = spec or prior.spec
            assert spec is not None
            author = self._author(operation, key, spec)
            if prior and prior.spec != spec:
                _require(self._author(operation, key, prior.spec) == author)
            if prior and operation in ("pause", "retire"):
                binding = prior.binding
            else:
                _require(state["stopped_through"] is None)
                _, binding = self._binding(spec)
                if prior and replace(prior.spec, priority=spec.priority, max_open=spec.max_open) == spec:
                    _require(binding == prior.binding)
            now = self.now()
            _require(now.utcoffset() is not None)
            stamp = now.astimezone(UTC).isoformat()
            db.execute(
                "INSERT INTO standing VALUES (?,?,?,?,?,?,?,?)",
                (key, number, status, json.dumps(asdict(spec)), binding, author, stamp, reason),
            )
            return Revision(key, number, status, spec, binding, author, stamp, reason)

    def _live(self, db: Connection, state: Row, item: Revision, stops: int) -> planning.Goal:
        _require(type(stops) is int and stops >= 0 and state["stopped_through"] is None and state["stops"] == stops)
        _require(item.state == "active" and _latest(db, item.id) == item)
        self._author("execute", item.id, item.spec)
        goal, binding = self._binding(item.spec)
        _require(binding == item.binding)
        return goal

    def previews(self, source: _Source, planner: _Planner, *, native: _Native | None = None) -> Generator[Batch]:
        """Read in priority order. Stop at the first eligible batch and refresh after each commit."""
        for item in self.current():
            if item.state != "active":
                continue
            with self.observer._transaction(read_only=True) as (db, state):
                stops = state["stops"]
                goal = self._live(db, state, item, stops)
            evidence = source(item)
            batch = Batch(self, item, stops, source, native, evidence, ())
            with native[0].transaction(read_only=True) if native else nullcontext((None, None)) as (lineage, _):
                snapshot = batch._available(goal, evidence, lineage)
            # Never hold either store while consulting the planner.
            if goal.reviewer in snapshot.seen.reviewers:
                _, decisions = feedback.tick(snapshot, planner)
                batch = replace(batch, proposals=tuple(d.proposal for d in decisions if d.reason == "eligible"))
            yield batch


def _remaining(unit: str, limit: int, amounts: Iterable[int], requested: int) -> int:
    total = 0
    for amount in amounts:
        _require(type(amount) is int and amount >= 0)
        total += amount
    projection = capacity.project(
        unit=unit, used=0, outstanding=total, requested=requested, limit=limit, inclusive=True
    )
    return limit - total if projection.fits else -1


@dataclass(frozen=True, repr=False)
class Batch:
    controls: Controls
    item: Revision
    stops: int
    source: _Source
    native: _Native | None
    evidence: Evidence
    proposals: tuple[planning.Proposal, ...]

    def _current(self, db: Connection, state: Row) -> planning.Goal:
        return self.controls._live(db, state, self.item, self.stops)

    def _fresh(self, evidence: Evidence) -> None:
        now = self.controls.now()
        _require(now.utcoffset() is not None and evidence.expires.utcoffset() is not None)
        _require(now.astimezone(UTC) < evidence.expires.astimezone(UTC) and evidence.snapshot.stopped is False)

    def _available(
        self, goal: planning.Goal, evidence: Evidence, db: Connection | None, run: str | None = None, count: int = 1
    ) -> feedback.Snapshot:
        self._fresh(evidence)
        snapshot = evidence.snapshot
        _require(snapshot.goal == goal)
        seen = snapshot.seen
        planning.dry_run(goal, seen, ())
        _require(isinstance(evidence.outstanding, Mapping))
        commitments = dict(evidence.outstanding)
        _require(all(machine_id(k) and (owner is None or machine_id(owner)) for k, (owner, _) in commitments.items()))
        protected = set(commitments)
        if self.native:
            from baton.swarm import progress

            pipeline, store = self.native
            _require(pipeline.workspace == goal.workspace)
            assert db is not None
            usage = progress._Usage(run, commitments, protected, set(seen.accepted))
            _require(evidence.scoped is None or evidence.scoped.get(self.item.id) == seen)
            progress._inventory(db, pipeline, store, [], snapshot, usage, scoped=evidence.scoped)
            seen = replace(seen, accepted=frozenset(usage.accepted))
            if usage.own:
                _require(usage.own == self.proposals[0].assignment.id)
                # Only discount a matching sealed, live attempt. dry_run charges it once below.
                seen = replace(seen, pending=seen.pending - {usage.own})
        own_count = sum(owner == self.item.id for owner, _ in commitments.values())
        slots = _remaining("slots", seen.free_slots, [len(commitments)], count)
        own = _remaining("open", self.item.spec.max_open, [own_count], count)
        budget = _remaining(
            "micros", seen.remaining_micros, (cost for _, cost in commitments.values()), count * goal.ceiling_micros
        )
        free = 0 if budget < 0 else max(0, min(own, slots))
        # Preserve accepted prerequisites. Block every other known name before ranking gaps.
        blocked = (protected - seen.accepted - seen.completed) | commitments.keys()
        for key, aliases in evidence.aliases.items():
            if aliases & (seen.occupied() | protected):
                blocked.add(key)
        adjusted = replace(seen, pending=seen.pending | blocked, free_slots=free, remaining_micros=max(0, budget))
        return replace(snapshot, seen=adjusted)

    def _check(
        self,
        goal: planning.Goal,
        proposals: tuple[planning.Proposal, ...],
        db: Connection | None = None,
        run: str | None = None,
    ) -> None:
        _require(bool(proposals) and all(p in self.proposals for p in proposals))
        used: set[str] = set()
        for proposal in proposals:
            key = proposal.assignment.id
            names = self.evidence.aliases.get(key, frozenset()) | {key}
            _require(used.isdisjoint(names))
            used.update(names)
        fresh = self.source(self.item)
        _require(fresh.aliases == self.evidence.aliases)
        _require((fresh.scoped is None) == (self.evidence.scoped is None))
        snapshot = self._available(goal, fresh, db, run, len(proposals))
        decisions = planning.dry_run(goal, snapshot.seen, (p.dump() for p in proposals))
        _require(all(d.reason == "eligible" for d in decisions))
        self._fresh(self.evidence)
        self._fresh(fresh)

    @contextmanager
    def commit(self, proposals: Iterable[planning.Proposal]) -> Generator[None]:
        """Under the consumer writer lock, recheck this exact batch through the local atomic commit."""
        _require(self.native is None)
        items = tuple(proposals)
        with self.controls.observer._transaction() as (db, state):
            self._check(self._current(db, state), items)
            yield
