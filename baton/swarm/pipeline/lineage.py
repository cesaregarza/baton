"""The private ancestry of one pipeline run. Only the trusted supervisor opens this store.

The assignment is the unit of retry. A launch and seat identify an attempt. A post or private
object has exactly one producer, even when several receipts prove the same send.
"""

from __future__ import annotations

import json
import secrets
from collections import Counter
from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from baton import datadir
from baton.config import ROLE_NAME
from baton.database import Connection, Row
from baton.database.files import open_private
from baton.errors import InvalidRequest
from baton.swarm import evidence, receipts

_SCHEMA = (
    """CREATE TABLE pipeline (
          workspace TEXT, run TEXT, seed INTEGER, share INTEGER, device INTEGER, inode INTEGER, host TEXT
       )""",
    "CREATE TABLE stages (name TEXT PRIMARY KEY, baseline TEXT, provider TEXT, model TEXT, goal TEXT)",
    "CREATE TABLE roots (sample TEXT PRIMARY KEY, protected INTEGER, enrollment TEXT UNIQUE)",
    "CREATE TABLE decisions (identity TEXT PRIMARY KEY, signature TEXT, details TEXT)",
    "CREATE TABLE inputs (ref TEXT, identity TEXT, PRIMARY KEY (ref, identity))",
    "CREATE TABLE launches (run TEXT PRIMARY KEY, seal TEXT UNIQUE)",
    """CREATE TABLE attempts (
          run TEXT, seat INTEGER, identity TEXT, state TEXT, outcome TEXT,
          disputed INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (run, seat)
       )""",
    """CREATE TABLE outputs (
          ref TEXT PRIMARY KEY, samples TEXT, exclusion TEXT, run TEXT, seat INTEGER
       )""",
    "CREATE INDEX by_assignment ON attempts(identity)",
    "CREATE INDEX by_producer ON outputs(run, seat)",
    """CREATE TABLE sends (
          run TEXT, seat INTEGER, send TEXT, ref TEXT, place TEXT, PRIMARY KEY (run, seat, send, ref)
       )""",
    "CREATE INDEX by_post ON sends(ref)",
    """CREATE VIEW lineage AS
       SELECT ref, samples, run, seat,
              CASE WHEN disputed=1 THEN 'proof_conflict' ELSE exclusion END AS exclusion
       FROM outputs LEFT JOIN attempts USING (run, seat)""",
)
_DATABASE = "pipeline.db"
_CHECKING_PRIVATE = ContextVar("checking_private", default=False)


def digest(value: Any) -> str:
    return receipts.prompt_digest(json.dumps(value, sort_keys=True, separators=(",", ":")))


def machine_id(value: str) -> bool:
    return receipts.FIELDS["assignment_id"](value)


def private_ref(value: str) -> bool:
    return isinstance(value, str) and value.startswith("private:") and machine_id(value[8:])


@dataclass(frozen=True)
class PrivateOutput:
    """A supervisor's attestation of an immutable, retained object from a specific successful turn."""

    run: str
    assignment_id: str
    version: int
    ref: str


@dataclass(frozen=True)
class Pipeline:
    """Reopen an existing run with its original directory, workspace and run ID. Use create once."""

    directory: Path
    workspace: str
    run: str

    @classmethod
    def create(
        cls, directory: Path, workspace: str, run: str, *, control_percent: int = 0, seed: int | None = None
    ) -> Pipeline:
        if not isinstance(workspace, str) or not ROLE_NAME.fullmatch(workspace) or not machine_id(run):
            raise InvalidRequest("a pipeline needs a workspace name and run ID")
        if type(control_percent) is not int or not 0 <= control_percent <= 100:
            raise InvalidRequest("control_percent must be a whole percentage")
        if seed is None:
            seed = secrets.randbits(63)
        if type(seed) is not int or not 0 <= seed < 2**63:
            raise InvalidRequest("a pipeline needs a 63-bit seed")
        path = datadir.canonical(directory)
        with datadir.created(path) as fd, open_private(path / _DATABASE) as db, db.transaction():
            info = datadir.stat_file(fd, _DATABASE, directory=path)
            db.create_optional_tables(_SCHEMA)
            db.execute(
                "INSERT INTO pipeline VALUES (?, ?, ?, ?, ?, ?, NULL)",
                (workspace, run, seed, control_percent, info.st_dev, info.st_ino),
            )
        return cls(path, workspace, run)

    @contextmanager
    def transaction(self, *, read_only: bool = False) -> Generator[tuple[Connection, Row]]:
        """Require the original store. A missing or copied file cannot start a new set of draws."""
        if _CHECKING_PRIVATE.get():
            raise InvalidRequest("a private output guard cannot re-enter the pipeline")
        path = datadir.canonical(self.directory)
        with datadir.opened(path, create=False) as fd:
            info = datadir.stat_file(fd, _DATABASE, directory=path)
            with open_private(path / _DATABASE, read_only=read_only) as db:
                with db.snapshot() if read_only else db.transaction():
                    row = db.execute("SELECT * FROM pipeline").one()
                    if (row["workspace"], row["run"], row["device"], row["inode"]) != (
                        self.workspace,
                        self.run,
                        info.st_dev,
                        info.st_ino,
                    ):
                        raise InvalidRequest("the pipeline store does not match this run")
                    yield db, row

    def intake(self, sample: str, source: str, *, protected: bool | None = None) -> bool:
        """Register one original source from trusted intake. Return its immutable control flag."""
        if not machine_id(sample) or not (receipts.FIELDS["message_id"](source) or private_ref(source)):
            raise InvalidRequest("intake needs a sample ID and an original message or private reference")
        if protected is not None and type(protected) is not bool:
            raise InvalidRequest("protected must be a boolean")
        with self.transaction() as (db, config):
            root = db.execute("SELECT protected FROM roots WHERE sample=?", (sample,)).fetchone()
            if protected is None:
                bucket = digest(["control/v1", self.workspace, self.run, config["seed"], sample])
                protected = bool(root["protected"]) if root else int(bucket, 16) % 100 < config["share"]
            if root is None:
                db.execute("INSERT INTO roots VALUES (?, ?, NULL)", (sample, int(protected)))
            elif root["protected"] != protected:
                raise InvalidRequest("a sample cannot change cohorts")
            _link(db, source, [sample], None, None, None)
            return protected

    def collect(
        self,
        record: str | Path,
        *,
        reconciled: Iterable[dict[str, Any]] = (),
        private: Iterable[PrivateOutput] = (),
        guard: Callable[[PrivateOutput], bool] | None = None,
    ) -> list[int]:
        """Import proven links idempotently. Return seats quarantined for inconsistent proof.

        An optional local guard must approve each new private link under the write lock.
        """
        view = evidence.view(record, reconciled=reconciled)
        run = view["run"]
        if run["workspace"] != self.workspace or "pipeline" not in run or run["state"] == "damaged":
            raise InvalidRequest("expected an intact pipeline record for this workspace")
        if guard is not None:
            # Never resume an input generator between the last approval and commit.
            private = tuple(private)
        with self.transaction() as (db, _):
            launch = db.execute("SELECT seal FROM launches WHERE run=?", (run["id"],)).fetchone()
            if launch is None or launch["seal"] != run["pipeline"]:
                raise InvalidRequest("the record does not belong to this pipeline")
            producers = {}
            for seat in view["seats"]:
                details = _collect_seat(db, seat, self, Path(record))
                producers[seat["assignment_id"]] = (seat, details)
            for item in private:
                if item.run != run["id"] or item.assignment_id not in producers or not private_ref(item.ref):
                    raise InvalidRequest("private output does not match a producer in this record")
                seat, details = producers[item.assignment_id]
                if type(item.version) is not int or item.version != seat["assignment_version"]:
                    raise InvalidRequest("private output has the wrong assignment version")
                if seat["execution"]["outcome"] != "completed" or seat["coverage"] != "complete":
                    raise InvalidRequest("private output requires a confirmed successful turn")
                check = partial(guard, item) if guard is not None else None
                _output(db, seat, details, item.ref, guard=check)
            disputed = db.execute("SELECT seat FROM attempts WHERE run=? AND disputed=1 ORDER BY seat", (run["id"],))
            return [row["seat"] for row in disputed]

    def report(self) -> dict[str, Any]:
        """Read one snapshot. The output's producer and its parents provide a path to every intake."""
        with self.transaction(read_only=True) as (db, _):
            decisions = {row["identity"]: json.loads(row["details"]) for row in db.execute("SELECT * FROM decisions")}
            roots = {}
            for row in db.execute("SELECT * FROM roots ORDER BY sample"):
                decision = decisions.get(row["enrollment"])
                status = "protected" if row["protected"] else "eligible"
                roots[row["sample"]] = {
                    "status": decision["arm"] if decision else status,
                    "enrollment": decision,
                }
            attempts = [
                dict(row) | decisions[row["identity"]] for row in db.execute("SELECT * FROM attempts ORDER BY rowid")
            ]
            outputs = {}
            clean = set()
            for row in db.execute("SELECT * FROM lineage"):
                samples = json.loads(row["samples"])
                control = not row["exclusion"] and len(samples) == 1 and roots[samples[0]]["status"] == "protected"
                if control and row["run"]:
                    clean.add(samples[0])
                outputs[row["ref"]] = dict(row) | {"samples": samples, "clean_control": bool(control and row["run"])}
            return {
                "workspace": self.workspace,
                "pipeline": self.run,
                "roots": roots,
                "cohorts": dict(Counter(root["status"] for root in roots.values())),
                "clean_control_roots": len(clean),
                "attempts": attempts,
                "outputs": outputs,
                "descendants": sum(row["run"] is not None for row in outputs.values()),
            }


def _link(
    db: Connection,
    ref: str,
    samples: list[str],
    exclusion: str | None,
    run: str | None,
    seat: int | None,
    *,
    guard: Callable[[], bool] | None = None,
) -> None:
    values = (ref, json.dumps(samples), exclusion, run, seat)
    existing = db.execute("SELECT * FROM outputs WHERE ref=?", (ref,)).fetchone()
    if existing is None:
        if guard is not None:
            token = _CHECKING_PRIVATE.set(True)
            try:
                if guard() is not True:
                    raise InvalidRequest("private output guard denied the link")
            finally:
                _CHECKING_PRIVATE.reset(token)
        db.execute("INSERT INTO outputs VALUES (?, ?, ?, ?, ?)", values)
    elif (existing["samples"], existing["run"], existing["seat"]) != (values[1], run, seat):
        raise InvalidRequest("an output cannot change its producer or ancestry")
    elif existing["exclusion"] == "pending" and exclusion != "pending":
        # A concurrent reader saw the committed post before this turn had a final outcome.
        db.execute("UPDATE outputs SET exclusion=? WHERE ref=?", (exclusion, ref))


def _collect_seat(db: Connection, seat: dict[str, Any], pipeline: Pipeline, record: Path) -> dict[str, Any]:
    key = (seat["run"], seat["seat"])
    decision = db.execute(
        "SELECT identity, details FROM attempts JOIN decisions USING(identity) WHERE run=? AND seat=?", key
    ).one()
    details = json.loads(decision["details"], object_pairs_hook=receipts.unique_keys)
    if "reservation" in details:
        # The execution verifier itself uses Pipeline. Load it only for an opted-in decision.
        from baton.swarm import settlement

        if "execution" not in details:
            raise InvalidRequest("cannot collect a planned reservation")
        if record.name != f"{pipeline.workspace}.{details['assignment_id']}" or not settlement.confirmed(
            db, pipeline, record.parent, decision["identity"], details
        ):
            raise InvalidRequest("the settled reservation does not match the record")
    if (details["assignment_id"], details["version"]) != (seat["assignment_id"], seat["assignment_version"]):
        raise InvalidRequest("the record has a different assignment")
    execution = seat["execution"]
    db.execute(
        "UPDATE attempts SET state=?, outcome=? WHERE run=? AND seat=? AND outcome IS NULL",
        (execution["state"], execution["outcome"], *key),
    )
    if "proof_conflict" in seat["gaps"]:
        _quarantine(db, key)
    for post in (*seat["posts"], *seat["conflicts"]):
        _remember(db, key, post)
    if not db.execute("SELECT disputed FROM attempts WHERE run=? AND seat=?", key).one()["disputed"]:
        # A previous collection may have settled an intent while the local reply was still pending.
        refused = {intent["send"] for intent in seat["intents"] if intent["local"] == "refused"}
        proven: dict[str, set[str]] = {}
        for row in db.execute("SELECT ref, send FROM sends WHERE run=? AND seat=?", key):
            if row["send"] in refused:
                _quarantine(db, key)
                return details
            proven.setdefault(row["ref"], set()).add(row["send"])
        for ref, sends in proven.items():
            early = bool(sends.intersection(seat.get("early_sends", ())))
            _output(db, seat, details, ref, early=early)
    return details


def _quarantine(db: Connection, key: tuple[str, int]) -> None:
    """Previously linked descendants and in-flight children must also lose clean attribution."""
    db.execute(
        """WITH RECURSIVE affected(run, seat) AS (
               SELECT ?, ?
               UNION
               SELECT a.run, a.seat FROM affected AS parent
               JOIN outputs AS o ON (o.run, o.seat)=(parent.run, parent.seat)
               JOIN inputs AS i ON i.ref=o.ref JOIN attempts AS a ON a.identity=i.identity
           )
           UPDATE attempts SET disputed=1 WHERE (run, seat) IN (SELECT run, seat FROM affected)""",
        key,
    )


def _remember(db: Connection, key: tuple[str, int], post: dict[str, Any]) -> None:
    """A post has one producer and place. Local receipts only prove its ID."""
    ref = post["message_id"]
    place = digest([post["conversation_id"], post["seq"]]) if post["seq"] is not None else None
    for other in db.execute("SELECT DISTINCT run, seat, place FROM sends WHERE ref=?", (ref,)):
        owner = (other["run"], other["seat"])
        if owner != key:
            _quarantine(db, owner)
            _quarantine(db, key)
        elif place and other["place"] and other["place"] != place:
            _quarantine(db, key)
    for send in post["sends"]:
        claim = (*key, send, ref)
        if db.execute("SELECT 1 FROM sends WHERE run=? AND seat=? AND send=? AND ref<>?", claim).fetchone():
            _quarantine(db, key)
        db.execute(
            """INSERT INTO sends VALUES (?, ?, ?, ?, ?)
               ON CONFLICT DO UPDATE SET place=coalesce(sends.place, excluded.place)""",
            (*claim, place),
        )


def _output(
    db: Connection,
    seat: dict[str, Any],
    details: dict[str, Any],
    ref: str,
    *,
    early: bool = False,
    guard: Callable[[], bool] | None = None,
) -> None:
    reason = details["exclusion"]
    reads = [read["message_id"] for read in seat.get("reads", ())]
    if seat["execution"]["outcome"] is None:
        reason = "pending"
    elif not reason and (early or seat["gaps"] or sorted(reads) != sorted(seat["targets"])):
        reason = "unverified_reads"
    _link(db, ref, details["samples"], reason, seat["run"], seat["seat"], guard=guard)
