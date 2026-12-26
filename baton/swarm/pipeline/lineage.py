"""The private ancestry of one pipeline run. Only the trusted supervisor opens this store.

The assignment is the unit of retry. A launch and seat identify an attempt. A post or private
object has exactly one producer, even when several receipts prove the same send.
"""

from __future__ import annotations

import json
import secrets
from collections import Counter
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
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
    "CREATE TABLE launches (run TEXT PRIMARY KEY, seal TEXT UNIQUE)",
    """CREATE TABLE attempts (
          run TEXT, seat INTEGER, identity TEXT, state TEXT, outcome TEXT, PRIMARY KEY (run, seat)
       )""",
    """CREATE TABLE outputs (
          ref TEXT PRIMARY KEY, samples TEXT, exclusion TEXT, run TEXT, seat INTEGER
       )""",
    "CREATE TABLE sends (run TEXT, seat INTEGER, send TEXT, ref TEXT, PRIMARY KEY (run, seat, send))",
)
_DATABASE = "pipeline.db"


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
            if protected is None:
                bucket = digest(["control/v1", self.workspace, self.run, config["seed"], sample])
                protected = int(bucket, 16) % 100 < config["share"]
            root = db.execute("SELECT protected FROM roots WHERE sample=?", (sample,)).fetchone()
            if root is None:
                db.execute("INSERT INTO roots VALUES (?, ?, NULL)", (sample, int(protected)))
            elif root["protected"] != protected:
                raise InvalidRequest("a sample cannot change cohorts")
            _link(db, source, [sample], None, None, None)
            return protected

    def collect(
        self, record: str | Path, *, reconciled: Iterable[dict[str, Any]] = (), private: Iterable[PrivateOutput] = ()
    ) -> None:
        """Import committed posts, including recovered sends, and supervised private outputs. Safe to repeat."""
        view = evidence.view(record, reconciled=reconciled)
        run = view["run"]
        if run["workspace"] != self.workspace or "pipeline" not in run or run["state"] == "damaged":
            raise InvalidRequest("expected an intact pipeline record for this workspace")
        with self.transaction() as (db, _):
            launch = db.execute("SELECT seal FROM launches WHERE run=?", (run["id"],)).fetchone()
            if launch is None or launch["seal"] != run["pipeline"]:
                raise InvalidRequest("the record does not belong to this pipeline")
            producers = {}
            for seat in view["seats"]:
                details = _collect_seat(db, seat)
                producers[seat["assignment_id"]] = (seat, details)
            for item in private:
                if item.run != run["id"] or item.assignment_id not in producers or not private_ref(item.ref):
                    raise InvalidRequest("private output does not match a producer in this record")
                seat, details = producers[item.assignment_id]
                if type(item.version) is not int or item.version != seat["assignment_version"]:
                    raise InvalidRequest("private output has the wrong assignment version")
                if seat["execution"]["outcome"] != "completed" or seat["coverage"] != "complete":
                    raise InvalidRequest("private output requires a confirmed successful turn")
                _output(db, seat, details, item.ref)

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
            attempts = [dict(row) | decisions[row["identity"]] for row in db.execute("SELECT * FROM attempts")]
            outputs = {}
            clean = set()
            for row in db.execute("SELECT * FROM outputs"):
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
    db: Connection, ref: str, samples: list[str], exclusion: str | None, run: str | None, seat: int | None
) -> None:
    values = (ref, json.dumps(samples), exclusion, run, seat)
    existing = db.execute("SELECT * FROM outputs WHERE ref=?", (ref,)).fetchone()
    if existing is None:
        db.execute("INSERT INTO outputs VALUES (?, ?, ?, ?, ?)", values)
    elif tuple(existing) != values:
        raise InvalidRequest("an output cannot change its producer or ancestry")


def _collect_seat(db: Connection, seat: dict[str, Any]) -> dict[str, Any]:
    key = (seat["run"], seat["seat"])
    decision = db.execute(
        "SELECT details FROM attempts JOIN decisions USING(identity) WHERE run=? AND seat=?", key
    ).one()
    details = json.loads(decision["details"])
    if (details["assignment_id"], details["version"]) != (seat["assignment_id"], seat["assignment_version"]):
        raise InvalidRequest("the record has a different assignment")
    execution = seat["execution"]
    db.execute(
        "UPDATE attempts SET state=?, outcome=? WHERE run=? AND seat=? AND outcome IS NULL",
        (execution["state"], execution["outcome"], *key),
    )
    for post in seat["posts"]:
        ref = post["message_id"]
        for send in post["sends"]:
            proof = (*key, send)
            found = db.execute("SELECT ref FROM sends WHERE run=? AND seat=? AND send=?", proof).fetchone()
            if found is None:
                db.execute("INSERT INTO sends VALUES (?, ?, ?, ?)", (*proof, ref))
            elif found["ref"] != ref:
                raise InvalidRequest("conflicting proofs for the same send")
        _output(db, seat, details, ref)
    return details


def _output(db: Connection, seat: dict[str, Any], details: dict[str, Any], ref: str) -> None:
    reason = details["exclusion"]
    reads = [read["message_id"] for read in seat.get("reads", ())]
    if not reason and (seat["gaps"] or sorted(reads) != sorted(seat["targets"])):
        reason = "unverified_reads"
    _link(db, ref, details["samples"], reason, seat["run"], seat["seat"])
