"""Reserve the inputs and the draw together before preparing any worker."""

from __future__ import annotations

import json
from collections.abc import Callable, Generator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from typing import Any

from baton.database import Connection
from baton.errors import InvalidRequest
from baton.swarm import rollout
from baton.swarm.adapter import Seat
from baton.swarm.assignments import Assignment
from baton.swarm.policy import OUTCOME, SEND, Policy

from .lineage import Pipeline, digest, machine_id, private_ref

type Selection = tuple[dict[str, Any], str | None] | None


def restrict(assignment: Assignment, seat: Seat) -> Seat:
    """Intersect the supervisor's policy with exactly the assigned posts. Never broaden a grant."""
    policy = seat.policy or Policy("assigned-v1")
    tools = {name for name in ("whoami", OUTCOME) if policy.offers(name)}
    targets = assignment.targets
    readable = tuple(ref for ref in targets if policy.messages is None or ref in policy.messages)
    if readable and policy.offers("get_message"):
        tools.add("get_message")
    for pins in (policy.parents, policy.reviews):
        if pins and not set(pins).issubset(targets):
            raise InvalidRequest("a pipeline seat cannot link to unassigned posts")
    # A free send must have a pinned destination. Remove alternate addressing and unpinned links.
    fields = policy.send_fields
    if policy.offers(SEND) and policy.conversation:
        tools.add(SEND)
        fields = frozenset(
            name for name, pins in (("reply_to", policy.parents), ("references", policy.reviews)) if pins
        )
    narrowed = replace(policy, tools=frozenset(tools), messages=readable or None, send_fields=fields)
    return replace(seat, policy=narrowed)


def _parents(db: Connection, refs: list[str], *, require_verified: bool = False) -> tuple[list[str], str | None]:
    samples = set()
    verified = bool(refs)
    for ref in refs:
        source = db.execute("SELECT samples, exclusion FROM lineage WHERE ref=?", (ref,)).fetchone()
        if source is not None:
            samples.update(json.loads(source["samples"]))
        if source is None or source["exclusion"]:
            verified = False
    if require_verified and not verified:
        raise InvalidRequest("exclusive dispatch needs verified inputs")
    reason = "mixed_inputs" if len(samples) > 1 else None if verified else "unverified_inputs"
    return sorted(samples), reason


def _reserve_root(db: Connection, sample: str, identity: str, offered: bool) -> str:
    root = db.execute("SELECT protected, enrollment FROM roots WHERE sample=?", (sample,)).one()
    if root["protected"]:
        return "protected"
    if root["enrollment"]:
        return "already_enrolled"
    if not offered:
        return "eligible"
    db.execute("UPDATE roots SET enrollment=? WHERE sample=?", (identity, sample))
    return "enrolled"


def _overlap(db: Connection, keys: frozenset[str], *, planned_only: bool) -> bool:
    """Aliases from the original reservation still protect a renamed key after another alias changes."""
    return (
        db.execute(
            """SELECT 1 FROM decisions AS d, json_each(d.details, '$.aliases') AS alias
               WHERE alias.value IN (SELECT value FROM json_each(?))
               AND (?=0 OR json_extract(d.details, '$.reservation') IS NOT NULL
                    OR json_type(d.details, '$.standing') IS NOT NULL) LIMIT 1""",
            (json.dumps(sorted(keys)), int(planned_only)),
        ).fetchone()
        is not None
    )


@dataclass(frozen=True)
class Stage:
    """The supervisor names the pinned baseline and supplies private parents by assignment ID.

    All board parents come from Assignment.targets. Nothing in a worker's task or reply is parsed.
    """

    pipeline: Pipeline
    name: str
    baseline: str
    private_inputs: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    # Single-assignment dispatch supplies all equivalent keys. Ordinary stages still allow explicit retries.
    exclusive_keys: frozenset[str] = frozenset()

    _booking: Callable[[], AbstractContextManager[Callable[[Connection], dict[str, Any]]]] | None = None

    def _unused(self, db: Connection, work: tuple[Assignment, ...]) -> None:
        """Serialize the cross-version check with the decision and the exclusive launch record create."""
        if len(work) != 1 or work[0].id not in self.exclusive_keys or not all(map(machine_id, self.exclusive_keys)):
            raise InvalidRequest("exclusive dispatch needs one assignment and its equivalent IDs")
        if _overlap(db, self.exclusive_keys, planned_only=False):
            raise InvalidRequest("an equivalent assignment already has a reservation")
        for key in self.exclusive_keys:
            # Machine IDs contain neither '/' nor glob metacharacters. Use the decisions primary-key index.
            if db.execute("SELECT 1 FROM decisions WHERE identity GLOB ? LIMIT 1", (key + "/*",)).fetchone():
                raise InvalidRequest("this assignment already has a reserved attempt")

    def pending(self, run: str, task: Assignment) -> bool:
        """A delayed conflict can quarantine a reservation while its seat is waiting for capacity."""
        with self.pipeline.transaction(read_only=True) as (db, _):
            attempt = db.execute(
                """SELECT 1 FROM attempts
                   WHERE run=? AND seat=1 AND identity=? AND disputed=0 AND outcome IS NULL""",
                (run, f"{task.id}/{task.version}"),
            ).fetchone()
            return attempt is not None

    def _pin(self, db: Connection, host: str | None, plan: dict[str, Any], goal: str) -> None:
        if not machine_id(self.name) or not machine_id(self.baseline):
            raise InvalidRequest("a pipeline needs stage and baseline revision IDs")
        if host is None:
            db.execute("UPDATE pipeline SET host=?", (plan["host"],))
        elif host != plan["host"]:
            raise InvalidRequest("a pipeline cannot cross hosts")
        pin = (self.name, self.baseline, plan["provider"], plan["model"], digest(goal))
        existing = db.execute("SELECT * FROM stages WHERE name=?", (self.name,)).fetchone()
        if existing is None:
            db.execute("INSERT INTO stages VALUES (?, ?, ?, ?, ?)", pin)
        elif tuple(existing) != pin:
            raise InvalidRequest("the pinned stage baseline changed")

    def _decide(
        self, db: Connection, task: Assignment, binding: str, offer: dict[str, Any] | None
    ) -> tuple[str, str, dict[str, Any]]:
        private = self.private_inputs.get(task.id, ())
        if not isinstance(private, tuple) or not all(map(private_ref, private)) or len(set(private)) != len(private):
            raise InvalidRequest("private inputs must be a tuple of distinct private references")
        parents = [*task.targets, *private]
        identity = f"{task.id}/{task.version}"
        signature = digest([self.name, parents, task.task, binding, offer])
        retry = db.execute("SELECT * FROM decisions WHERE identity=?", (identity,)).fetchone()
        if retry:
            if signature != retry["signature"]:
                raise InvalidRequest("a pipeline retry changed its work, stage or experiment")
            details = json.loads(retry["details"])
            if not details["exclusion"] and _parents(db, parents)[1]:
                raise InvalidRequest("a pipeline retry lost proof of its original inputs")
            return identity, signature, details

        samples, exclusion = _parents(db, parents, require_verified=bool(self.exclusive_keys))
        route = exclusion or _reserve_root(db, samples[0], identity, offer is not None)
        return (
            identity,
            signature,
            {
                "assignment_id": task.id,
                "version": task.version,
                "parents": parents,
                "samples": samples,
                "stage": self.name,
                "baseline": self.baseline,
                "route": route,
                "exclusion": exclusion,
                "experiment": offer["experiment"] if offer and route == "enrolled" else None,
            },
        )

    @contextmanager
    def reserve(
        self,
        plan: dict[str, Any],
        work: tuple[Assignment, ...],
        bindings: list[str],
        host: str,
        goal: str,
        spec: dict[str, Any] | None,
        resume: bool,
    ) -> Generator[Selection]:
        """Keep the write lock through creation of the native record. Commit before any host or client call."""
        if self.pipeline.workspace != plan["workspace"] or not self.private_inputs.keys() <= {one.id for one in work}:
            raise InvalidRequest("pipeline inputs must match the assigned workspace and seats")
        if self._booking and (not self.exclusive_keys or resume or spec is not None):
            raise InvalidRequest("a standing assignment requires exclusive dispatch")
        with self._booking() if self._booking else nullcontext() as check, self.pipeline.transaction() as (db, config):
            standing = check(db) if check else None
            if self.exclusive_keys:
                self._unused(db, work)
            elif _overlap(db, frozenset(one.id for one in work), planned_only=True):
                raise InvalidRequest("a planned reservation cannot be launched or resumed")
            self._pin(db, config["host"], plan | {"host": digest(host)}, goal)
            draw = self._book(db, plan, work, bindings, spec, config["seed"], resume, standing=standing)
            yield draw

    def _book(
        self,
        db: Connection,
        plan: dict[str, Any],
        work: tuple[Assignment, ...],
        bindings: list[str],
        spec: dict[str, Any] | None,
        seed: int,
        resume: bool,
        reservation: dict[str, Any] | None = None,
        standing: dict[str, Any] | None = None,
    ) -> Selection:
        names = {one.id for one in work}
        settings, brief = None, None
        if spec is not None:
            if not isinstance(spec, dict):
                raise InvalidRequest("expected a rollout object")
            settings, brief = rollout.settings({"seed": seed} | spec, plan["provider"], plan["model"])
            offered = set(settings.pop("eligible", names))
            if not offered <= names:
                raise InvalidRequest("the eligible list must name only assignments in this launch")
        else:
            offered = set()

        choices = [
            self._decide(db, task, binding, settings if task.id in offered else None)
            for task, binding in zip(work, bindings, strict=True)
        ]
        eligible = sorted(details["assignment_id"] for _, _, details in choices if details["route"] == "enrolled")
        keys = [(task.id, task.version) for task in work]
        draw = None
        if eligible and settings:
            draw = rollout.allocate(settings | {"eligible": eligible}, plan["workspace"], keys, len(work))
        sealed = [self.pipeline.run, plan, self.name, self.baseline, [sig for _, sig, _ in choices], draw]
        if self.exclusive_keys:
            sealed.append(sorted(self.exclusive_keys))  # An ordinary stage cannot resume this reservation.
            choices[0][2]["aliases"] = sorted(self.exclusive_keys)
        if reservation is not None:
            choices[0][2]["reservation"] = reservation
            sealed.append(reservation)
        if standing is not None:
            choices[0][2]["standing"] = standing
            sealed.append(standing)
        plan["pipeline"] = digest(sealed)
        _save(db, plan, choices, draw, resume)
        return (draw, brief) if draw else None


def _save(
    db: Connection,
    plan: dict[str, Any],
    choices: list[tuple[str, str, dict[str, Any]]],
    draw: dict[str, Any] | None,
    resume: bool,
) -> None:
    run = plan["run"]
    previous = db.execute("SELECT seal FROM launches WHERE run=?", (run,)).fetchone()
    if resume:
        if previous is None or previous["seal"] != plan["pipeline"]:
            raise InvalidRequest("resume requires the original pipeline decisions")
        return
    if previous:
        raise InvalidRequest("this launch ID is already reserved in this pipeline")
    db.execute("INSERT INTO launches VALUES (?, ?)", (run, plan["pipeline"]))
    for number, (identity, signature, details) in enumerate(choices, 1):
        selected = rollout.selected(draw, number) if draw else plan
        arm = selected.get("arm") if details["route"] == "enrolled" else None
        if "arm" not in details:
            details.update(arm=arm, provider=selected["provider"], model=selected["model"])
            db.execute("INSERT INTO decisions VALUES (?, ?, ?)", (identity, signature, json.dumps(details)))
            db.executemany("INSERT INTO inputs VALUES (?, ?)", [(ref, identity) for ref in details["parents"]])
        elif details["arm"] != arm:
            raise InvalidRequest("a retry cannot change the original draw")
        db.execute("INSERT INTO attempts(run,seat,identity,state) VALUES (?, ?, ?, 'planned')", (run, number, identity))
