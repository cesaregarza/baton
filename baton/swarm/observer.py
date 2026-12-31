"""One trusted supervisor's private cursor over complete, immutable offline observations.

The adapter verifies and retains the evidence. SQLite serializes the local, side-effect-free previews.
Only the native launch record can say whether work started.
"""

from __future__ import annotations

import json
import threading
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
    "CREATE TABLE supervisor (workspace TEXT, device INTEGER, inode INTEGER, stopped_through INTEGER, stops INTEGER)",
    """CREATE TABLE observations (
           position INTEGER PRIMARY KEY, pin TEXT NOT NULL, digest TEXT NOT NULL, applied INTEGER
       )""",
    "CREATE INDEX by_pin ON observations(pin)",
    "CREATE TABLE findings (assignment TEXT PRIMARY KEY, digest TEXT NOT NULL)",
)


# Optional. Only the first accepted standing assignment creates it.
_STANDING = """CREATE TABLE standing (
    id TEXT, revision INTEGER, state TEXT, spec TEXT, binding TEXT, author TEXT, changed TEXT, reason TEXT,
    PRIMARY KEY(id, revision)
)"""


@dataclass(frozen=True, repr=False)
class Result[T]:
    status: str
    position: int | None
    snapshot: Snapshot | None = None
    report: T | None = None


@dataclass(frozen=True, repr=False)
class Cursor:
    """The last applied input, if any, and the independent persisted STOP cutoff."""

    position: int | None
    pin: str | None
    stopped_through: int | None


class HandoffStopped(Exception):
    """A failed callback coincided with STOP, and the observer committed the stop."""


def _digest(snapshot: Snapshot) -> str:
    """Include adapter dataclass fields. The same input may be observed at several positions."""
    fields = asdict(replace(snapshot, position=0))
    return receipts.prompt_digest(json.dumps(fields, sort_keys=True, default=sorted, allow_nan=False))


def _stopped(snapshot: Snapshot, workspace: str, position: int) -> bool:
    if type(snapshot.position) is not int or snapshot.position != position or snapshot.goal.workspace != workspace:
        raise InvalidRequest("observation belongs to another position or workspace")
    if type(snapshot.stopped) is not bool:
        raise InvalidRequest("observation needs an explicit stop state")
    return snapshot.stopped


def _validate(snapshot: Snapshot) -> None:
    planning.dry_run(snapshot.goal, snapshot.seen, ())
    occupied = snapshot.seen.occupied()
    keys = {row.proposal.assignment.id for row in snapshot.outcomes}
    if len(keys) != len(snapshot.outcomes) or not keys <= occupied:
        raise InvalidRequest("observation has conflicting or unaccounted outcomes")
    if any(row.proposal.workspace != snapshot.goal.workspace for row in snapshot.outcomes):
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


def _findings(db: Connection, current: Snapshot) -> list[tuple[str, str]]:
    """Retain only digests. A temporary hold can hide, but cannot replace, a verified finding."""
    additions = []
    for row in current.outcomes:
        if row.finding is None:
            continue
        key = receipts.prompt_digest(row.proposal.assignment.id)
        digest = receipts.prompt_digest(row.finding)
        saved = db.execute("SELECT digest FROM findings WHERE assignment=?", (key,)).fetchone()
        if saved is None:
            additions.append((key, digest))
        elif saved["digest"] != digest:
            raise InvalidRequest("observation replaced an accepted finding")
    return additions


def _duplicate(db: Connection, position: int, last: Row | None, pin: str, digest: str) -> bool:
    prior = db.execute("SELECT digest FROM observations WHERE pin=? LIMIT 1", (pin,)).fetchone()
    if prior and prior["digest"] != digest:
        raise InvalidRequest("one input digest produced conflicting observations")
    newest = db.execute("SELECT MAX(position) FROM observations").one()[0]
    if newest is not None and position <= newest:
        known = db.execute("SELECT pin FROM observations WHERE position=?", (position,)).fetchone()
        if not known or known["pin"] != pin:
            raise InvalidRequest("unknown or conflicting past observation")
        return True
    if prior and last and pin != last["pin"]:
        # A later delivery of an old allowance cannot undo an intervening withdrawal.
        db.execute("INSERT INTO observations VALUES (?, ?, ?, 0)", (position, pin, digest))
        return True
    return False


def _latest(db: Connection) -> Row | None:
    return db.execute("SELECT * FROM observations WHERE applied=1 ORDER BY position DESC LIMIT 1").fetchone()


def _pair(
    db: Connection,
    workspace: str,
    position: int,
    pin: str,
    replay: Callable[[int, str], Snapshot],
    origin: str | None,
) -> tuple[Snapshot, Snapshot | None] | None:
    rows = db.execute("SELECT * FROM observations WHERE applied=1 ORDER BY position DESC LIMIT 2").fetchall()
    if not rows or (position, pin) != (rows[0]["position"], rows[0]["pin"]):
        raise InvalidRequest("handoff needs the latest committed observation")

    def checked(row: Row) -> Snapshot | None:
        snapshot = replay(row["position"], row["pin"])
        if _stopped(snapshot, workspace, row["position"]):
            return None
        if _digest(snapshot) != row["digest"]:
            raise InvalidRequest("saved observation no longer matches its evidence")
        return snapshot

    current = checked(rows[0])
    if current is None:
        return None
    if origin is not None:
        # Permit duplicate deliveries, never skip an intervening hold or superseding observation.
        if origin == pin:
            return current, current
        prior = db.execute(
            "SELECT * FROM observations WHERE applied=1 AND pin<>? ORDER BY position DESC LIMIT 1", (pin,)
        ).fetchone()
        if prior is None or prior["pin"] != origin:
            raise InvalidRequest("reservation does not directly precede this observation")
    elif len(rows) == 2:
        prior = rows[1]
    else:
        return current, None
    previous = checked(prior)
    return None if previous is None else (current, previous)


def _pause(db: Connection, position: int) -> None:
    db.execute(
        """UPDATE supervisor SET stops=stops+1, stopped_through=max(
               ?, coalesce(stopped_through, 0), coalesce((SELECT MAX(position) FROM observations), 0)
           )""",
        (position,),
    )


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
            db.execute("INSERT INTO supervisor VALUES (?, ?, ?, NULL, 0)", (workspace, info.st_dev, info.st_ino))
        return cls(path, workspace)

    @contextmanager
    def _transaction(self, *, read_only: bool = False) -> Generator[tuple[Connection, Row]]:
        path = datadir.canonical(self.directory)
        with datadir.opened(path, create=False) as fd:
            info = datadir.stat_file(fd, _DATABASE, directory=path)
            with open_private(path / _DATABASE, read_only=read_only) as db:
                with db.snapshot() if read_only else db.transaction():
                    row = db.execute("SELECT * FROM supervisor").one()
                    if (row["workspace"], row["device"], row["inode"]) != (self.workspace, info.st_dev, info.st_ino):
                        raise InvalidRequest("observer store does not match this workspace or file")
                    yield db, row

    @contextmanager
    def cursor(self) -> Generator[Cursor]:
        """Read one snapshot through a local check. Never replay, preview, grant or change STOP."""
        with self._transaction(read_only=True) as (db, state):
            through = state["stopped_through"]
            if through is not None and (type(through) is not int or through < 0):
                raise InvalidRequest("invalid stop cutoff")
            latest = _latest(db)
            if latest is None:
                yield Cursor(None, None, through)
                return
            position, pin = latest["position"], latest["pin"]
            if type(position) is not int or position < 0 or not receipts.FIELDS["digest"](pin):
                raise InvalidRequest("invalid applied observation")
            yield Cursor(position, pin, through)

    @contextmanager
    def current(
        self,
        position: int,
        pin: str,
        replay: Callable[[int, str], Snapshot],
        *,
        stop: threading.Event | None = None,
        origin: str | None = None,
    ) -> Generator[tuple[Snapshot, Snapshot | None] | None]:
        """Hold the exact committed observation through a local handoff, yielding None on STOP.

        Rebuild even after a lost preview. A newer observation or STOP cannot commit during the handoff.
        With origin, the second snapshot must be that current or immediately preceding distinct input.
        """
        if type(position) is not int or not 0 <= position < 2**63:
            raise InvalidRequest("handoff needs a nonnegative event position")
        failure = None
        with self._transaction() as (db, state):
            blocked = state["stopped_through"] is not None or (stop is not None and stop.is_set())
            try:
                pair = None if blocked else _pair(db, self.workspace, position, pin, replay, origin)
                blocked = pair is None or (stop is not None and stop.is_set())
                yield None if blocked else pair
            except BaseException as exc:
                if not blocked and (stop is None or not stop.is_set()):
                    raise
                failure = exc
            if blocked or (stop is not None and stop.is_set()):
                _pause(db, position)
        # Commit a STOP seen during replay or authorization before propagating the failure.
        if failure is not None:
            if isinstance(failure, Exception):
                raise HandoffStopped from failure
            raise failure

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
        with self._transaction() as (db, state):
            through = state["stopped_through"]
            if not stopped and through is None:
                return self._observe(db, position, pin, preview, replay, resuming=False)
            # Consume even a failed restart position before invoking fallible adapter code.
            _pause(db, position)
            if stopped or type(grant) is not int or grant != position or position <= through:
                last = _latest(db)
                return Result("stopped", last["position"] if last else None)
            generation = state["stops"] + 1

        with self._transaction() as (db, state):
            # A concurrent STOP, even at an older position, invalidates this grant.
            if state["stops"] != generation:
                last = _latest(db)
                return Result("stopped", last["position"] if last else None)
            return self._observe(db, position, pin, preview, replay, resuming=True)

    def _observe[T](
        self,
        db: Connection,
        position: int,
        pin: str,
        preview: Callable[[int, Snapshot | None], tuple[Snapshot, T]],
        replay: Callable[[int, str], Snapshot],
        *,
        resuming: bool,
    ) -> Result[T]:
        last = _latest(db)
        cursor = last["position"] if last else None
        if not receipts.FIELDS["digest"](pin):
            raise InvalidRequest("observer needs a verified input digest")
        current = replay(position, pin)
        if _stopped(current, self.workspace, position):
            _pause(db, position)
            return Result("stopped", cursor)
        _validate(current)
        digest = _digest(current)
        if _duplicate(db, position, last, pin, digest):
            return Result("stopped" if resuming else "duplicate_event", cursor)

        previous = None
        if last:
            previous = replay(last["position"], last["pin"])
            if _stopped(previous, self.workspace, last["position"]):
                _pause(db, position)
                return Result("stopped", cursor)
            if _digest(previous) != last["digest"]:
                raise InvalidRequest("saved observation no longer matches its evidence")
            _continues(previous, current)
        findings = _findings(db, current)
        result: Result[T] = Result("unchanged", position, current)
        if previous is None or replace(previous, position=position) != current:
            observed, report = preview(position, previous)
            if _stopped(observed, self.workspace, position):
                _pause(db, position)
                return Result("stopped", cursor)
            if observed != current or _digest(observed) != digest:
                raise InvalidRequest("preview does not match the verified observation")
            result = Result("advanced", position, observed, report)
        for finding in findings:
            db.execute("INSERT INTO findings VALUES (?, ?)", finding)
        db.execute("INSERT INTO observations VALUES (?, ?, ?, 1)", (position, pin, digest))
        db.execute("UPDATE supervisor SET stopped_through=NULL")
        return result
