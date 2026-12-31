"""Private, read-only reconciliation for a single-assignment dispatch store. Never a grant."""

from __future__ import annotations

import fcntl
import json
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from baton import datadir
from baton.database import Connection, Row
from baton.errors import InvalidRequest
from baton.swarm import observer as cursor
from baton.swarm import planning, queue, receipts, reservation, settlement, standing
from baton.swarm.feedback import Snapshot
from baton.swarm.pipeline import Pipeline
from baton.swarm.pipeline.lineage import machine_id

type _Summary = dict[str, Any]
type _Replay = Callable[[int, str], Snapshot]
type _Producers = dict[str, tuple[str, str]]  # Run to assignment identity and exact receipt digest.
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
        if not receipts.FIELDS["digest"](pin) or row["applied"] not in (0, 1):
            raise InvalidRequest("invalid observation record")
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


def _assignment(identity: str) -> tuple[str, int]:
    key, raw = identity.split("/")
    version = int(raw)
    if not machine_id(key) or not receipts.FIELDS["assignment_version"](version) or raw != str(version):
        raise InvalidRequest("invalid assignment identity")
    return key, version


def _binding(details: _Summary) -> str:
    if "handoff" not in details:
        return "absent"
    return "digest" if receipts.FIELDS["digest"](details["handoff"]) else "invalid"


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


def _parents(db: Connection, row: Row, details: _Summary, records: _Producers) -> list[str] | None:
    edges = db.execute(
        """SELECT lineage.ref, lineage.run, lineage.seat, lineage.exclusion
           FROM inputs LEFT JOIN lineage USING(ref) WHERE identity=?""",
        (row["identity"],),
    ).fetchall()
    if any(edge["ref"] is None or edge["exclusion"] is not None for edge in edges):
        return None
    if sorted(details["parents"]) != sorted(edge["ref"] for edge in edges):
        return None
    producers = {edge["run"] for edge in edges if edge["run"] is not None}
    if not producers <= records.keys() or any(edge["seat"] != (1 if edge["run"] else None) for edge in edges):
        return None
    if "reservation" in details:
        terms = details["reservation"]
        source = terms["parent"]
        expected = f"{source['assignment_id']}/{source['version']}", terms["receipt"]
        if details["parents"] != [source["ref"]] or producers != {source["run"]}:
            return None
        if records[source["run"]] != expected:
            return None
    return sorted(producers)


def _planned(pipeline: Pipeline, row: Row, details: _Summary, path: Path) -> bool:
    run, bound, record = reservation._plan(path)
    terms = details["reservation"]
    return (
        row["state"] == "planned"
        and row["outcome"] is None
        and _binding(details) != "invalid"
        and row["seal"] == settlement.launch_seal(pipeline, row, details, run)
        and terms["pin"] == bound["policy_revision"]
        and details["record_digest"] == record
        and terms["store"] == list(settlement.store_identity(path.parent))
    )


def _standing(pipeline: Pipeline, row: Row, details: _Summary, record: _Summary, result: _Summary) -> None:
    if "standing" not in details:
        return
    if "reservation" in details or row["seal"] != settlement.launch_seal(pipeline, row, details, record["run"]):
        raise InvalidRequest("standing origin does not match the launch")
    (seat,) = record["seats"]
    if seat["state"] == "returned" and record["run"]["state"] != "finished":
        raise InvalidRequest("standing return needs a finished record")
    if (
        record["run"]["state"] == "finished"
        and seat["outcome"] is not None
        and seat["state"] in ("untouched", "admitted")
    ):
        settlement._nonstart(seat)
        result["nonstart"] = True


def _inspect(
    db: Connection,
    pipeline: Pipeline,
    row: Row,
    details: _Summary,
    path: Path,
    result: _Summary,
    records: _Producers,
) -> str:
    try:
        record = receipts.inspect(path)
    except Exception:
        return "unreadable"
    try:
        if not settlement.matches(row, details, record, pipeline.workspace):
            return "mismatch"
        (seat,) = record["seats"]
        result.update(state=seat["state"], outcome=seat["outcome"], coverage=seat["send_log"])
        parents = _parents(db, row, details, records)
        if parents is None:
            return "mismatch"
        result["parent_runs"] = parents
        _standing(pipeline, row, details, record, result)
        if "reservation" in details:
            if row["disputed"]:
                return "disputed"
            if "consumed" not in details:
                planned = seat["state"] == "untouched" and _planned(pipeline, row, details, path)
                return "matched" if planned else "mismatch"
            if not settlement.confirmed(db, pipeline, path.parent, row["identity"], details):
                return "uncertain" if "execution" not in details else "mismatch"
            if "execution" in details:
                records[row["run"]] = row["identity"], details["execution"]
            return "matched"
        if "record_digest" in details or "handoff" in details:
            return "unlinked"
        status = _status(row, record)
        if status == "matched" and record["run"]["state"] == "finished" and seat["outcome"] == "completed":
            records[row["run"]] = row["identity"], reservation._fingerprint(record)
        return status
    except Exception:
        return "mismatch"


def _claim(identity: str, details: _Summary, pins: list[str], latest: Snapshot | None) -> _Summary:
    terms = details["reservation"]
    key, version = _assignment(identity)
    pin = terms["pin"]
    origin = "older" if pin in pins else "unknown"
    if pins and pin == pins[-1]:
        origin = "current"
    elif len(pins) > 1 and pin == pins[-2]:
        origin = "preceding"
    observed = None
    if latest is not None:
        seen = latest.seen
        settled = "accepted" if key in seen.accepted else "completed" if key in seen.completed else "absent"
        observed = seen.blocked(key) or settled
    ceiling = terms["ceiling_micros"]
    if type(ceiling) is not int or ceiling < 0:
        raise InvalidRequest("invalid reservation ceiling")
    return {
        "key_digest": receipts.prompt_digest(key),
        "version": version,
        "origin": origin,
        "observed": observed,
        "binding": _binding(details),
        "ceiling_micros": ceiling,
    }


def _disposition(outcome: str, names: set[str], seen: planning.Observation | None) -> str:
    """Only an explicit, unblocked disposition can release a matched return."""
    if seen is not None:
        if names & seen.uncertain:
            return "uncertain"
        if names & seen.held:
            return "held"
        if not names & seen.pending:
            if names & seen.accepted:
                return "accepted" if outcome == "completed" else "held"
            if names & seen.completed:
                return "closed"
    return "awaiting_review" if outcome == "completed" else "held"


def _phase(item: _Summary, path: Path, status: str, names: set[str], seen: planning.Observation | None) -> str:
    if status == "matched":
        if item.get("nonstart"):
            return "not_started"
        if item["state"] == "returned" and item["outcome"] in ("completed", "failed"):
            return _disposition(item["outcome"], names, seen)
        if item["outcome"] is not None:
            return "held"
    if status in ("divergent", "uncertain") and item.get("outcome") is None:
        # The live supervisor owns the directory lock. A missing ticket or dead writer proves nothing.
        with datadir.opened(path, create=False) as fd:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return "running" if item.get("state") == "may_have_started" else "pending"
    return "uncertain"


@dataclass
class _Usage:
    current: str | None
    outstanding: dict[str, tuple[str | None, int]]
    protected: set[str]
    accepted: set[str]
    own: str | None = None

    def include(self, key: str, details: _Summary, item: _Summary, status: str) -> None:
        names = {key, *details.get("aliases", ())}
        if "standing" in details and status in ("unlinked", "mismatch", "ambiguous", "missing", "unreadable"):
            raise InvalidRequest("cannot confirm standing commitment")
        if _open(item):
            origin = details["standing"]
            amount = origin["id"], origin["ceiling_micros"]
            for alias in names & self.outstanding.keys():
                if self.outstanding.pop(alias) != amount:
                    raise InvalidRequest("conflicting standing commitment")
            if self.current is not None and item["run"] == self.current:
                if item["phase"] not in ("pending", "running") or not item["planned"]:
                    raise InvalidRequest("cannot verify current standing reservation")
                self.protected.difference_update(names)
                self.own = key
                return
            self.outstanding[key] = amount
        if "standing" in item and item["phase"] != "accepted":
            self.accepted.difference_update(names)
        self.protected.update(names)


def _inventory(
    db: Connection,
    pipeline: Pipeline,
    store: Path,
    pins: list[str],
    latest: Snapshot | None,
    usage: _Usage | None = None,
    scoped: Mapping[str, planning.Observation] | None = None,
) -> _Summary:
    if scoped is not None and any(seen.workspace != pipeline.workspace for seen in scoped.values()):
        raise InvalidRequest("standing observation belongs to another workspace")
    settlement.store_identity(store)
    prefix = pipeline.workspace + "."
    paths = {p.name.removeprefix(prefix): p for p in store.iterdir() if p.name.startswith(prefix)}
    decisions = {
        row["identity"]: json.loads(row["details"], object_pairs_hook=receipts.unique_keys)
        for row in db.execute("SELECT * FROM decisions ORDER BY rowid")
    }
    claims = [
        _claim(identity, details, pins, latest)
        for identity, details in decisions.items()
        if "reservation" in details and not settlement.confirmed(db, pipeline, store, identity, details)
    ]
    unresolved = {claim["key_digest"] for claim in claims}
    attempts = db.execute(
        """SELECT a.*, l.seal, d.signature,
                  (SELECT count(*) FROM lineage
                   WHERE run=a.run AND seat=a.seat AND exclusion IS NOT NULL) AS excluded_outputs
           FROM attempts a
           LEFT JOIN launches l USING(run) LEFT JOIN decisions d USING(identity) ORDER BY a.rowid"""
    ).fetchall()
    keys = Counter(_assignment(row["identity"])[0] for row in attempts)
    records: _Producers = {}
    rows: list[_Summary] = []
    # A private output must have a matched, earlier producer in this same inventory.
    for row in attempts:
        key, version = _assignment(row["identity"])
        details = decisions.get(row["identity"])
        item: _Summary = dict(
            key_digest=receipts.prompt_digest(key),
            version=version,
            excluded_outputs=row["excluded_outputs"],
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
        if details and "standing" in details:
            origin = details["standing"]
            seen = scoped.get(origin["id"]) if scoped is not None else latest.seen if latest else None
            names = {key, *details.get("aliases", ())}
            item.update(standing=origin, phase=_phase(item, store / (prefix + key), status, names, seen))
        if usage and details:
            usage.include(key, details, item, status)
            if "reservation" in details and item["key_digest"] in unresolved:
                usage.outstanding[key] = None, details["reservation"]["ceiling_micros"]
        rows.append(item | {"receipt": status})
    launches = {row["run"] for row in db.execute("SELECT run FROM launches")}
    unattached = len(decisions.keys() - {row["identity"] for row in attempts})
    unused = len(launches - {row["run"] for row in attempts})
    orphans = sorted(receipts.prompt_digest(k) for k in paths.keys() - keys.keys())
    if usage and (unattached or unused or orphans or usage.current and not usage.own):
        raise InvalidRequest("reconcile stranded work before standing admission")
    return {
        "attempts": rows,
        "unattached_decisions": unattached,
        "unattached_launches": unused,
        "orphan_records": orphans,
        "incomplete": bool(unattached or unused or orphans) or any(r["receipt"] != "matched" for r in rows),
        "reservations": claims,
        "committed_micros": sum(claim["ceiling_micros"] for claim in claims)
        + sum(item["standing"]["ceiling_micros"] for item in rows if _open(item)),
    }


def _open(item: _Summary) -> bool:
    return "standing" in item and item["phase"] not in ("accepted", "closed", "not_started")


def _overview(
    db: Connection, lineage: Connection, native: _Summary, scoped: Mapping[str, planning.Observation] | None
) -> None:
    heads = standing._heads(db)
    if not heads:
        return
    protected = {
        row[0]
        for row in lineage.execute(
            """SELECT substr(identity,1,instr(identity,'/')-1) FROM decisions UNION
           SELECT alias.value FROM decisions d, json_each(d.details,'$.aliases') alias"""
        )
    }
    counts = Counter(item["standing"]["id"] for item in native["attempts"] if _open(item))
    assignments = {}
    for item in heads:
        seen = scoped.get(item.id) if scoped else None
        deferred = None
        if seen is not None:
            gaps = {gap.key for gap in seen.gaps} - protected - seen.occupied()
            deferred = sorted(receipts.prompt_digest(k) for k in gaps)
        assignments[item.id] = dict(
            state=item.state, revision=item.revision, outstanding=counts[item.id], deferred=deferred
        )
    native["standing"] = assignments


def report(
    *,
    observer: cursor.Observer,
    pipeline: Pipeline,
    store: Path,
    replay: _Replay,
    scoped: Mapping[str, planning.Observation] | None = None,
) -> _Summary:
    """Read existing private records only. The caller supplies a pure, authenticated historical replay."""
    try:
        if observer.workspace != pipeline.workspace:
            raise InvalidRequest("workspace mismatch")
        with observer._transaction(read_only=True) as (db, state):
            timeline, pins, latest = _history(db, observer.workspace, replay)
            with pipeline.transaction(read_only=True) as (lineage, _):
                native = _inventory(lineage, pipeline, store, pins, latest, scoped=scoped)
                _overview(db, lineage, native, scoped)
            stopped = state["stopped_through"]
            if stopped is not None and type(stopped) is not int:
                raise InvalidRequest("invalid stop cutoff")
    except Exception:
        raise InvalidRequest("progress needs intact private observer, pipeline and record stores") from None
    return dict(native, observations=timeline, stopped_through=stopped, queue=_pressure())
