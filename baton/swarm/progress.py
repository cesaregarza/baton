"""Private, read-only reconciliation for a single-assignment dispatch store. Never a grant."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from baton.database import Connection, Row
from baton.errors import InvalidRequest
from baton.swarm import observer as cursor
from baton.swarm import queue, receipts, reservation
from baton.swarm.feedback import Snapshot
from baton.swarm.pipeline import Pipeline
from baton.swarm.pipeline.lineage import digest, machine_id

type _Summary = dict[str, Any]
type _Replay = Callable[[int, str], Snapshot]
_METRICS = ("verified_units", "total_units", "human_handoffs", "planner_micros", "worker_micros")


@dataclass(frozen=True, kw_only=True)
class Measured(Snapshot):
    """Optional owner-attested coverage at this observation and cumulative handoffs and billed costs."""

    verified_units: int | None = None
    total_units: int | None = None
    human_handoffs: int | None = None
    planner_micros: int | None = None
    worker_micros: int | None = None

    def __post_init__(self) -> None:
        for name in _METRICS:
            value = getattr(self, name)
            if value is not None and (type(value) is not int or value < 0):
                raise InvalidRequest("a measured count must be a nonnegative integer or unknown")
        if self.verified_units is not None and self.total_units is not None and self.verified_units > self.total_units:
            raise InvalidRequest("verified units exceed the observed population")


def _counts(snapshot: Snapshot) -> _Summary:
    seen = snapshot.seen
    occupied = seen.occupied()
    states = Counter(seen.blocked(k) or ("accepted" if k in seen.accepted else "completed") for k in occupied)
    return {
        "goal_revision": snapshot.goal.revision,
        "revision": seen.revision,
        "occupied": len(occupied),
        "states": dict(sorted(states.items())),
        "awaiting_review": sum(row.status == "awaiting_review" for row in snapshot.outcomes),
        "unoccupied_gaps": len({gap.key for gap in seen.gaps} - occupied),
        "free_slots": seen.free_slots,
        "remaining_micros": seen.remaining_micros,
        "owner_attested": {k: getattr(snapshot, k) if isinstance(snapshot, Measured) else None for k in _METRICS},
    }


def _history(db: Connection, workspace: str, replay: _Replay) -> tuple[list[_Summary], list[str], Snapshot | None]:
    timeline: list[_Summary] = []
    pins: list[str] = []
    latest = None
    for row in db.execute("SELECT * FROM observations ORDER BY position"):
        pin, position = row["pin"], row["position"]
        entry: _Summary = {"position": position, "status": "superseded"}
        timeline.append(entry)
        if not row["applied"]:
            continue
        if not pins or pins[-1] != pin:
            pins.append(pin)
        latest = None
        try:
            snapshot = replay(position, pin)
            if cursor._stopped(snapshot, workspace, position) or cursor._digest(snapshot) != row["digest"]:
                entry["status"] = "mismatch"
                continue
            entry.update(status="replayed", counts=_counts(snapshot))
            latest = snapshot
        except Exception:
            # Archive failures may contain private source data. Never carry a previous reading forward.
            entry["status"] = "unavailable"
    return timeline, pins, latest


def _pressure() -> _Summary:
    try:
        sample = queue.snapshot()
    except Exception:
        return {"status": "unavailable"}
    if sample["limit"] is None:
        return {"status": "unconfigured"}
    ages = [g["oldest_wait_seconds"] for g in sample["groups"] if g["oldest_wait_seconds"] is not None]
    return dict(
        status="observed",
        limit=sample["limit"],
        active=sample["active"],
        waiting=sample["waiting"],
        oldest_wait_seconds=max(ages, default=None),
    )


def _key(identity: str) -> str:
    key, version = identity.split("/")
    if not machine_id(key) or not receipts.FIELDS["assignment_version"](int(version)):
        raise InvalidRequest("invalid assignment identity")
    return key


def _matches(row: Row, details: _Summary, record: _Summary, workspace: str) -> bool:
    run = record["run"]
    (seat,) = record["seats"]
    assignment = details["assignment_id"], details["version"]
    return (
        run["workspace"] == workspace
        and run["id"] == row["run"]
        and run["pipeline"] == row["seal"]
        and run["state"] != "damaged"
        and row["seat"] == seat["seat"] == 1
        and assignment == (seat["assignment_id"], seat["assignment_version"])
        and row["identity"] == f"{assignment[0]}/{assignment[1]}"
        and all(details[k] == run[k] for k in ("provider", "model"))
    )


def _status(row: Row, record: _Summary) -> str:
    (seat,) = record["seats"]
    if row["disputed"]:
        return "disputed"
    if seat["state"] == "may_have_started" or any(send["status"] == "unknown" for send in seat["sends"]):
        return "uncertain"
    if seat["state"] == "returned" and seat["send_log"] != "complete":
        return "uncertain"
    if row["state"] != seat["state"] or row["outcome"] != seat["outcome"]:
        return "divergent"
    return "matched"


def _parent(db: Connection, details: _Summary, records: dict[str, str]) -> bool:
    terms = details["reservation"]
    source = terms["parent"]
    producer = db.execute(
        """SELECT identity FROM lineage JOIN attempts USING(run,seat) JOIN launches USING(run)
           WHERE ref=? AND run=? AND seat=1 AND exclusion IS NULL
             AND state='returned' AND outcome='completed' AND disputed=0""",
        (source["ref"], source["run"]),
    ).fetchone()
    return (
        producer is not None
        and producer["identity"] == f"{source['assignment_id']}/{source['version']}"
        and details["parents"] == [source["ref"]]
        and records.get(source["run"]) == terms["receipt"]
    )


def _planned(pipeline: Pipeline, row: Row, details: _Summary, path: Path) -> bool:
    run, bound, record = reservation._plan(path)
    terms = details["reservation"]
    plan = {k: run[k] for k in ("workspace", "provider", "model")} | {"run": run["id"]}
    sealed = [pipeline.run, plan, details["stage"], details["baseline"], [row["signature"]], None]
    return (
        row["state"] == "planned"
        and row["outcome"] is None
        and row["seal"] == digest([*sealed, details["aliases"], terms])
        and terms["pin"] == bound["policy_revision"]
        and details["record_digest"] == record
        and terms["store"] == list(reservation._identity(path.parent))
    )


def _inspect(
    db: Connection,
    pipeline: Pipeline,
    row: Row,
    details: _Summary,
    path: Path,
    result: _Summary,
    records: dict[str, str],
) -> str:
    try:
        record = receipts.inspect(path)
    except Exception:
        return "unreadable"
    try:
        if not _matches(row, details, record, pipeline.workspace):
            return "mismatch"
        (seat,) = record["seats"]
        result.update(state=seat["state"], outcome=seat["outcome"], coverage=seat["send_log"])
        inputs = db.execute("SELECT ref FROM inputs WHERE identity=?", (row["identity"],))
        if sorted(details["parents"]) != sorted(link["ref"] for link in inputs):
            return "mismatch"
        if "reservation" in details:
            if row["disputed"]:
                return "disputed"
            if not _planned(pipeline, row, details, path) or not _parent(db, details, records):
                return "mismatch"
            return "matched"
        status = _status(row, record)
        if status == "matched" and record["run"]["state"] == "finished":
            records[row["run"]] = reservation._fingerprint(record)
        return status
    except Exception:
        return "mismatch"


def _claim(details: _Summary, pins: list[str], latest: Snapshot | None) -> _Summary:
    terms = details["reservation"]
    key, pin = details["assignment_id"], terms["pin"]
    origin = "older" if pin in pins else "unknown"
    if pins and pin == pins[-1]:
        origin = "current"
    elif len(pins) > 1 and pin == pins[-2]:
        origin = "preceding"
    observed = None
    if latest is not None:
        observed = latest.seen.blocked(key) or ("settled" if key in latest.seen.occupied() else "absent")
    ceiling = terms["ceiling_micros"]
    if type(ceiling) is not int or ceiling < 0:
        raise InvalidRequest("invalid reservation ceiling")
    return {
        "key_digest": receipts.prompt_digest(key),
        "origin": origin,
        "observed": observed,
        "binding_recorded": "handoff" in details,
        "ceiling_micros": ceiling,
    }


def _inventory(db: Connection, pipeline: Pipeline, store: Path, pins: list[str], latest: Snapshot | None) -> _Summary:
    reservation._identity(store)
    prefix = pipeline.workspace + "."
    paths = {p.name.removeprefix(prefix): p for p in store.iterdir() if p.name.startswith(prefix)}
    decisions = {
        row["identity"]: json.loads(row["details"], object_pairs_hook=receipts.unique_keys)
        for row in db.execute("SELECT * FROM decisions ORDER BY rowid")
    }
    claims = [_claim(d, pins, latest) for d in decisions.values() if "reservation" in d]
    attempts = db.execute(
        """SELECT a.*, l.seal, d.signature FROM attempts a
           LEFT JOIN launches l USING(run) LEFT JOIN decisions d USING(identity) ORDER BY a.rowid"""
    ).fetchall()
    keys = Counter(_key(row["identity"]) for row in attempts)
    records: dict[str, str] = {}
    rows = []
    # A private output must have a matched, earlier producer in this same inventory.
    for row in attempts:
        key = _key(row["identity"])
        details = decisions.get(row["identity"])
        item: _Summary = dict(
            key_digest=receipts.prompt_digest(key),
            run=row["run"] if receipts.FIELDS["run"](row["run"]) else None,
            seat=row["seat"] if type(row["seat"]) is int else None,
            disputed=bool(row["disputed"]),
            planned=row["state"] == "planned",
        )
        if not details or not row["seal"]:
            status = "unlinked"
        elif keys[key] > 1 or any(alias in paths for alias in details.get("aliases", ()) if alias != key):
            status = "ambiguous"
        elif key not in paths:
            status = "missing"
        else:
            status = _inspect(db, pipeline, row, details, paths[key], item, records)
        rows.append(item | {"receipt": status})
    launches = {row["run"] for row in db.execute("SELECT run FROM launches")}
    return {
        "attempts": rows,
        "unattached_decisions": len(decisions.keys() - {row["identity"] for row in attempts}),
        "unattached_launches": len(launches - {row["run"] for row in attempts}),
        "orphan_records": sorted(receipts.prompt_digest(k) for k in paths.keys() - keys.keys()),
        "reservations": claims,
        "committed_micros": sum(claim["ceiling_micros"] for claim in claims),
    }


def report(*, observer: cursor.Observer, pipeline: Pipeline, store: Path, replay: _Replay) -> _Summary:
    """Read existing private records only. The caller supplies a pure, authenticated historical replay."""
    try:
        if observer.workspace != pipeline.workspace:
            raise InvalidRequest("workspace mismatch")
        with observer._transaction(read_only=True) as (db, state):
            timeline, pins, latest = _history(db, observer.workspace, replay)
            with pipeline.transaction(read_only=True) as (lineage, _):
                native = _inventory(lineage, pipeline, store, pins, latest)
            stopped = state["stopped_through"]
    except Exception:
        raise InvalidRequest("progress needs intact private observer, pipeline and record stores") from None
    return dict(native, observations=timeline, stopped_through=stopped, queue=_pressure())
