"""One trusted supervisor's private cursor over complete, immutable offline observations.

The adapter verifies and retains the evidence. SQLite serializes the local, side-effect-free previews.
Only the native launch record can say whether work started.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from baton import datadir
from baton.config import ROLE_NAME
from baton.database import Connection, Row
from baton.database.files import open_private
from baton.errors import InvalidRequest
from baton.swarm import planning, receipts
from baton.swarm.feedback import Snapshot

_DATABASE = "observer.db"
_SCHEMA = (
    "CREATE TABLE supervisor (workspace TEXT, device INTEGER, inode INTEGER, stopped_through INTEGER)",
    "CREATE TABLE observations (position INTEGER PRIMARY KEY, pin TEXT NOT NULL, digest TEXT NOT NULL)",
    "CREATE INDEX by_pin ON observations(pin)",
)


@dataclass(frozen=True, repr=False)
class Result[T]:
    status: str
    position: int | None
    snapshot: Snapshot | None = None
    report: T | None = None


def _digest(snapshot: Snapshot) -> str:
    """Include adapter dataclass fields. The same input may be observed at several positions."""
    fields = asdict(replace(snapshot, position=0))
    return receipts.prompt_digest(json.dumps(fields, sort_keys=True, default=sorted, allow_nan=False))


def _validate(snapshot: Snapshot, workspace: str, position: int) -> None:
    if type(snapshot.position) is not int or snapshot.position != position or snapshot.goal.workspace != workspace:
        raise InvalidRequest("observation belongs to another position or workspace")
    if type(snapshot.stopped) is not bool:
        raise InvalidRequest("observation needs an explicit stop state")
    planning.dry_run(snapshot.goal, snapshot.seen, ())
    occupied = snapshot.seen.occupied()
    keys = {row.proposal.assignment.id for row in snapshot.outcomes}
    if len(keys) != len(snapshot.outcomes) or not keys <= occupied:
        raise InvalidRequest("observation has conflicting or unaccounted outcomes")
    if any(row.proposal.workspace != workspace for row in snapshot.outcomes):
        raise InvalidRequest("outcome belongs to another workspace")


def _continues(previous: Snapshot, current: Snapshot) -> None:
    before, now = previous.goal, current.goal
    if now.revision < before.revision or current.seen.revision < previous.seen.revision:
        raise InvalidRequest("stale goal or evidence revision")
    # An adapter may pin each verified input in the policy revision, even on a repeated observation.
    policy = replace(before.policy, revision=now.policy.revision)
    if now.revision == before.revision and now != replace(before, policy=policy):
        raise InvalidRequest("conflicting instructions for one goal revision")
    if now.instruction != before.instruction and current.seen.revision == previous.seen.revision:
        raise InvalidRequest("a changed task needs a new assignment version")
    if not previous.seen.occupied() <= current.seen.occupied():
        raise InvalidRequest("observation lost previously occupied work")
    outcomes = {row.proposal.assignment.id: row for row in current.outcomes}
    for old in previous.outcomes:
        new = outcomes.get(old.proposal.assignment.id)
        if new is None or new.proposal != old.proposal:
            raise InvalidRequest("observation lost or changed a prior assignment")
        if (old.post and old.post != new.post) or (old.review and old != new):
            raise InvalidRequest("observation changed confirmed receipt evidence")
        if old.finding is not None and new.finding is not None and old.finding != new.finding:
            raise InvalidRequest("observation replaced an accepted finding")


def _restore(row: Row, workspace: str, replay: Callable[[int, str], Snapshot]) -> Snapshot:
    previous = replay(row["position"], row["pin"])
    _validate(previous, workspace, row["position"])
    if _digest(previous) != row["digest"]:
        raise InvalidRequest("saved observation no longer matches its evidence")
    return previous


def _duplicate(db: Connection, position: int, cursor: int | None, pin: str, digest: str) -> bool:
    prior = db.execute("SELECT digest FROM observations WHERE pin=? LIMIT 1", (pin,)).fetchone()
    if prior and prior["digest"] != digest:
        raise InvalidRequest("one input digest produced conflicting observations")
    if cursor is None or position > cursor:
        return False
    known = db.execute("SELECT pin FROM observations WHERE position=?", (position,)).fetchone()
    if not known or known["pin"] != pin:
        raise InvalidRequest("unknown or conflicting past observation")
    return True


@dataclass(frozen=True)
class Observer:
    """Create once. Reopen with the original private directory and workspace for every later wake."""

    directory: Path
    workspace: str

    @classmethod
    def create(cls, directory: Path, workspace: str) -> Observer:
        if not isinstance(workspace, str) or not ROLE_NAME.fullmatch(workspace):
            raise InvalidRequest("an observer needs a workspace name")
        path = datadir.canonical(directory)
        with datadir.created(path) as fd, open_private(path / _DATABASE) as db, db.transaction():
            info = datadir.stat_file(fd, _DATABASE, directory=path)
            db.create_optional_tables(_SCHEMA)
            db.execute("INSERT INTO supervisor VALUES (?, ?, ?, NULL)", (workspace, info.st_dev, info.st_ino))
        return cls(path, workspace)

    @contextmanager
    def _transaction(self) -> Generator[tuple[Connection, int | None]]:
        path = datadir.canonical(self.directory)
        with datadir.opened(path, create=False) as fd:
            info = datadir.stat_file(fd, _DATABASE, directory=path)
            with open_private(path / _DATABASE) as db, db.transaction():
                row = db.execute("SELECT * FROM supervisor").one()
                if (row["workspace"], row["device"], row["inode"]) != (self.workspace, info.st_dev, info.st_ino):
                    raise InvalidRequest("observer store does not match this workspace or file")
                yield db, row["stopped_through"]

    def advance[T](
        self,
        position: int,
        pin: str,
        preview: Callable[[int, Snapshot | None], tuple[Snapshot, T]],
        replay: Callable[[int, str], Snapshot],
        *,
        stopped: bool = False,
        grant: int | None = None,
    ) -> Result[T]:
        """Rebuild the pinned observations without a planner. Preview only a new material observation.

        A current STOP takes precedence over all evidence, including an old or duplicate wake. Only
        the supervisor can grant a restart, explicitly bound to a fresh position. Never derive this
        from the proposal, an old grant or the absence of STOP.
        """
        if type(position) is not int or not 0 <= position < 2**63 or type(stopped) is not bool:
            raise InvalidRequest("expected a nonnegative event position and an explicit stop state")
        with self._transaction() as (db, through):
            last = db.execute("SELECT * FROM observations ORDER BY position DESC LIMIT 1").fetchone()
            cursor = last["position"] if last else None

            def pause() -> Result[T]:
                barrier = max(position, cursor or 0, through or 0)
                db.execute("UPDATE supervisor SET stopped_through=?", (barrier,))
                return Result("stopped", cursor)

            fresh = type(grant) is int and grant == position
            if stopped or (through is not None and (not fresh or position <= through)):
                return pause()
            if not receipts.FIELDS["digest"](pin):
                raise InvalidRequest("observer needs a verified input digest")
            current = replay(position, pin)
            _validate(current, self.workspace, position)
            if current.stopped:
                return pause()
            digest = _digest(current)
            if _duplicate(db, position, cursor, pin, digest):
                return Result("duplicate_event", cursor)

            previous = _restore(last, self.workspace, replay) if last else None
            if previous is not None:
                _continues(previous, current)
            result: Result[T] = Result("unchanged", position, current)
            if previous is None or replace(previous, position=position) != current:
                observed, report = preview(position, previous)
                if observed.stopped:
                    return pause()
                if observed != current or _digest(observed) != digest:
                    raise InvalidRequest("preview does not match the verified observation")
                result = Result("advanced", position, observed, report)
            db.execute("INSERT INTO observations VALUES (?, ?, ?)", (position, pin, digest))
            db.execute("UPDATE supervisor SET stopped_through=NULL")
            return result
