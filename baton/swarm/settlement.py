"""Join one consumed decision to its native record. A successful execution grants no review or publication."""

from __future__ import annotations

import json
from collections.abc import Callable, Generator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

from baton.database import Connection, Row
from baton.errors import InvalidRequest
from baton.swarm import receipts
from baton.swarm.dispatch import _occupied, _require, _store, record_path
from baton.swarm.pipeline import Pipeline
from baton.swarm.pipeline.lineage import digest


@dataclass(frozen=True, kw_only=True, repr=False)
class Claim:
    """The original reservation and intact child receipt authenticated in the current inventory."""

    key: str
    version: int
    run: str
    pipeline: str
    plan: str
    receipt: str

    @property
    def identity(self) -> str:
        return f"{self.key}/{self.version}"

    def binding(self, store: tuple[int, int], scope: str, prompt: str) -> str:
        return digest(["handoff/v1", asdict(self), store, scope, prompt])


@dataclass(frozen=True, repr=False)
class ClaimEvidence:
    """One private observation. A consumed claim may still lack a confirmed return."""

    status: Literal["planned", "bound", "consumed", "returned", "not_started"]
    receipt: str
    binding: str | None
    output: str | None = None


@dataclass(frozen=True, kw_only=True, repr=False)
class Cancellation:
    """Exact native non-start proof for an independent local decision to release pending capacity."""

    pipeline: Pipeline
    store: Path
    claim: Claim
    binding: str
    receipt: str
    state: str
    outcome: str | None


@contextmanager
def supervise(store: Path, workspace: str, claim: Claim, binding: str) -> Generator[receipts.Recorder]:
    """Take the original journal's nonblocking supervisor lock before either consumption or disposition."""
    path = record_path(store, workspace, claim.key)
    with closing(receipts.Recorder(path, claim.run, existing=True)) as recorder:
        recorder.schema = receipts.EVIDENCE
        recorder.supervise(binding, recoverable=False)
        _require(origin(path, receipts._snapshot(path)[1]) == claim.receipt)
        yield recorder


def store_identity(path: Path) -> tuple[int, int]:
    info = _store(path)
    return info.st_dev, info.st_ino


def require_plan(
    names: set[str], records: list[dict], saved: dict[str, Any], *, phase: str = "reserve", prompt: str | None = None
) -> None:
    """Require the exact journal prefix for this check. Later phases cannot reopen an earlier one."""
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


def origin(path: Path, lines: list[dict]) -> str:
    """The initial plan and binding retain both filesystem identities across later journal appends."""
    directory, log = _store(path), (path / receipts.RUN_LOG).lstat()
    plan, bound = lines[:2]
    _require(plan["event"] == "plan" and "pipeline" in plan and bound["event"] == "bound")
    _require("scope" not in plan and "rollout" not in plan)
    _require(plan["agents"] == 1 and plan["schema"] == receipts.EVIDENCE)
    return digest([(directory.st_dev, directory.st_ino), log.st_dev, log.st_ino, [plan, bound]])


def decision(db: Connection, identity: str) -> tuple[Row, dict[str, Any]]:
    row = db.execute(
        """SELECT a.*, l.seal, d.signature, d.details FROM attempts a
           JOIN launches l USING(run) JOIN decisions d USING(identity) WHERE identity=?""",
        (identity,),
    ).one()
    _require(row["seat"] == 1 and row["disputed"] == 0)
    _require(db.execute("SELECT count(*) FROM attempts WHERE run=?", (row["run"],)).one()[0] == 1)
    details = json.loads(row["details"], object_pairs_hook=receipts.unique_keys)
    if "reservation" in details:
        _exclusive(db, identity, details)
    return row, details


def _exclusive(db: Connection, identity: str, details: dict[str, Any]) -> None:
    """A second decision under this key, any alias or another version invalidates the proof."""
    keys = details["aliases"]
    _require(details["assignment_id"] in keys and keys == sorted(set(keys)))
    conflict = db.execute(
        """SELECT 1 FROM decisions AS d LEFT JOIN json_each(d.details, '$.aliases') AS alias
           WHERE d.identity<>? AND (
             alias.value IN (SELECT value FROM json_each(?))
             OR substr(d.identity,1,instr(d.identity,'/')-1) IN (SELECT value FROM json_each(?))
           ) LIMIT 1""",
        (identity, json.dumps(keys), json.dumps(keys)),
    ).fetchone()
    _require(conflict is None)
    _require(details["exclusion"] is None and details["experiment"] is None and details["arm"] is None)
    (sample,) = details["samples"]
    lineage = db.execute(
        """SELECT samples, exclusion FROM inputs LEFT JOIN lineage USING(ref) WHERE identity=?""", (identity,)
    ).one()
    _require(lineage["exclusion"] is None and json.loads(lineage["samples"]) == [sample])
    root = db.execute("SELECT protected FROM roots WHERE sample=?", (sample,)).one()
    routes = {"protected"} if root["protected"] else {"eligible", "already_enrolled"}
    _require(details["route"] in routes)


def _parent(db: Connection, identity: str, path: Path, workspace: str, terms: dict[str, Any]) -> None:
    source = terms["parent"]
    edge = db.execute(
        """SELECT ref, run, seat, exclusion FROM inputs LEFT JOIN lineage USING(ref) WHERE identity=?""", (identity,)
    ).one()
    _require(tuple(edge) == (source["ref"], source["run"], 1, None))
    parent = record_path(path.parent, workspace, source["assignment_id"])
    _, lines, saved = receipts._snapshot(parent)
    _require(receipts.fingerprint(saved) == terms["receipt"])
    row, details = decision(db, f"{source['assignment_id']}/{source['version']}")
    _require(row["run"] == source["run"] == saved["run"]["id"] and row["seal"] == saved["run"]["pipeline"])
    _require(row["state"] == "returned" and row["outcome"] == "completed")
    if "reservation" in details:
        _require(details["execution"] == terms["receipt"] and details["record_digest"] == origin(parent, lines))


def matches(row: Row, details: dict[str, Any], record: dict[str, Any], workspace: str) -> bool:
    run = record["run"]
    (seat,) = record["seats"]
    assignment = details["assignment_id"], details["version"]
    return (
        run["workspace"] == workspace
        and run["id"] == row["run"]
        and run["pipeline"] == row["seal"]
        and run["state"] != "damaged"
        and row["seat"] == seat["seat"] == 1
        and receipts.FIELDS["assignment_version"](assignment[1])
        and assignment == (seat["assignment_id"], seat["assignment_version"])
        and row["identity"] == f"{assignment[0]}/{assignment[1]}"
        and all(details[k] == run[k] for k in ("provider", "model"))
    )


def launch_seal(pipeline: Pipeline, row: Row, details: dict[str, Any], run: dict[str, Any]) -> str:
    plan = {k: run[k] for k in ("workspace", "provider", "model")} | {"run": run["id"]}
    if "profile" in run:
        plan["profile"] = run["profile"]
    sealed = [pipeline.run, plan, details["stage"], details["baseline"], [row["signature"]], None]
    return digest(
        [*sealed, details["aliases"], details["standing"] if "standing" in details else details["reservation"]]
    )


def _seal(pipeline: Pipeline, row: Row, details: dict[str, Any], run: dict[str, Any]) -> None:
    _require(run["workspace"] == pipeline.workspace and run["id"] == row["run"])
    _require(all(run[k] == details[k] for k in ("provider", "model")))
    _require(row["seal"] == run["pipeline"] == launch_seal(pipeline, row, details, run))


def _nonstart(seat: dict[str, Any]) -> None:
    """Allow only native phases that rule out a process, independently of the clearance check."""
    _require(seat["state"] in ("untouched", "admitted") and "seconds" not in seat)
    if seat["outcome"] == "failed":
        expected = "local_setup" if seat["assignment"] is None else "client_not_started"
        _require(seat["reason"] == expected)
    else:
        _require(seat["outcome"] in (None, "not_started", "refused"))
    evidence = seat.get("evidence", {})
    _require(not any(evidence.get(k) for k in ("observed", "spans", "conclusions", "refused_conclusions")))
    _require(all(mark["phase"] in receipts.LAUNCH_MARKS[:-2] for mark in evidence.get("marks", ())))


def _original(path: Path, claim: Claim, details: dict[str, Any], lines: list[dict], record: dict[str, Any]) -> None:
    _require(record["run"]["state"] in ("unfinished", "aborted", "finished"))
    _require(origin(path, lines) == details["record_digest"] == claim.receipt)
    (seat,) = record["seats"]
    identity = (seat["assignment_id"], seat["assignment_version"], seat["policy_revision"])
    _require(identity == (claim.key, claim.version, claim.plan))


def _location(path: Path, details: dict[str, Any]) -> tuple[int, int]:
    store = store_identity(path.parent)
    _require(details["reservation"]["store"] == list(store))
    return store


def _consumed(claim: Claim, binding: str, store: tuple[int, int], details: dict[str, Any], lines: list[dict]) -> None:
    if len(lines) > 2 and lines[2]["event"] == "assigned":
        (prompt,) = lines[2]["assignments"]
        _require(details.get("prompt", prompt) == prompt)
    else:
        # Preparation, login or supervisor loss may have left only the original plan and binding.
        _require([line["event"] for line in lines[2:]] in ([], ["aborted"]))
        prompt = details["prompt"]
        _require(receipts.FIELDS["digest"](prompt))
    _require(receipts.FIELDS["digest"](details["scope"]))
    _require(claim.binding(store, details["scope"], prompt) == binding)
    _require(details["consumed"] == details["handoff"] == binding)


def _record(path: Path, claim: Claim, binding: str, details: dict[str, Any]) -> dict[str, Any]:
    names, lines, record = receipts._snapshot(path)
    _original(path, claim, details, lines, record)
    (seat,) = record["seats"]
    effects = ("sends", "targets", "attempts", "reads", "blocked_writes", "inspections")
    _require(not any(seat.get(k) for k in effects))
    if seat["assignment"] is None:
        _require(names == {receipts.RUN_LOG} and seat["send_log"] is None)
    else:
        _require(names == {receipts.RUN_LOG, "intact-1", "sends-1.jsonl"} and seat["send_log"] == "complete")
    if seat["outcome"] == "completed":
        _require(record["run"]["state"] == "finished" and seat["assignment"] is not None)
    else:
        _nonstart(seat)
    _consumed(claim, binding, _location(path, details), details, lines)
    return record


def _source(db: Connection, pipeline: Pipeline, store: Path, claim: Claim) -> tuple[Row, dict[str, Any], Path]:
    _require(type(claim) is Claim and type(claim.version) is int)
    row, details = decision(db, claim.identity)
    terms = details["reservation"]
    _require((row["run"], row["seal"], terms["pin"]) == (claim.run, claim.pipeline, claim.plan))
    _require((details["assignment_id"], details["version"]) == (claim.key, claim.version))
    _require(details["parents"] == [terms["parent"]["ref"]] and details["exclusion"] is None)
    path = record_path(store, pipeline.workspace, claim.key)
    for alias in details["aliases"]:
        _require(alias == claim.key or not _occupied(record_path(store, pipeline.workspace, alias)))
    _parent(db, claim.identity, path, pipeline.workspace, terms)
    return row, details, path


def _proof(
    db: Connection, pipeline: Pipeline, store: Path, claim: Claim, binding: str
) -> tuple[Row, dict[str, Any], dict[str, Any]]:
    row, details, path = _source(db, pipeline, store, claim)
    return row, details, _complete(pipeline, claim, binding, row, details, path)


def _complete(
    pipeline: Pipeline, claim: Claim, binding: str, row: Row, details: dict[str, Any], path: Path
) -> dict[str, Any]:
    record = _record(path, claim, binding, details)
    _seal(pipeline, row, details, record["run"])
    (seat,) = record["seats"]
    return dict(
        starts=0,
        reviewed=False,
        key=claim.key,
        version=claim.version,
        run=claim.run,
        pipeline=claim.pipeline,
        plan=claim.plan,
        record=path.name,
        state=seat["state"],
        outcome=seat["outcome"],
        binding=binding,
        receipt=receipts.fingerprint(record),
    )


def _unstarted(db: Connection, details: dict[str, Any], result: dict[str, Any]) -> None:
    _require(result["state"] in ("untouched", "admitted"))
    _require(type(details["clearance"]) is int and details["clearance"] == 0)
    _require(not details.keys() & {"execution", "output", "output_proof"})
    effects = db.execute(
        "SELECT 1 FROM sends WHERE run=? UNION ALL SELECT 1 FROM outputs WHERE run=? LIMIT 1",
        (result["run"], result["run"]),
    ).fetchone()
    _require(effects is None)


def _cancel(
    db: Connection,
    pipeline: Pipeline,
    store: Path,
    claim: Claim,
    binding: str,
    authorize: Callable[[Cancellation], bool],
) -> dict[str, Any]:
    """Close an unstarted attempt under the pipeline write lock, without reopening its identity."""
    row, details, result = _proof(db, pipeline, store, claim, binding)
    _unstarted(db, details, result)
    if "not_started" not in details:
        _require(row["state"] == "planned" and row["outcome"] is None)
        request = Cancellation(
            pipeline=pipeline,
            store=store,
            claim=claim,
            binding=binding,
            receipt=result["receipt"],
            state=result["state"],
            outcome=result["outcome"],
        )
        _require(authorize(request) is True)
        _require(_proof(db, pipeline, store, claim, binding) == (row, details, result))
        db.execute(
            "UPDATE attempts SET state=?, outcome=? WHERE identity=?",
            (result["state"], result["outcome"], claim.identity),
        )
        db.execute(
            "UPDATE decisions SET details=json_insert(details, '$.not_started', ?) WHERE identity=?",
            (result["receipt"], claim.identity),
        )
    return verify(db, pipeline, store, claim, binding)


def cancel(
    pipeline: Pipeline, store: Path, claim: Claim, binding: str, authorize: Callable[[Cancellation], bool]
) -> dict[str, Any]:
    """Hold the original directory through the pipeline commit. No journal mutation or retry."""
    with supervise(store, pipeline.workspace, claim, binding) as recorder:
        with pipeline.transaction() as (db, _):
            result = _cancel(db, pipeline, store, claim, binding, authorize)
            recorder._checked()
            return result


def verify(
    db: Connection, pipeline: Pipeline, store: Path, claim: Claim, binding: str, *, reconcile: bool = False
) -> dict[str, Any]:
    """Read a verified final decision. Only reconcile may finish an interrupted success transaction."""
    return _verified(db, *_proof(db, pipeline, store, claim, binding), reconcile=reconcile)


def _output(details: dict[str, Any], binding: str) -> None:
    _require(receipts.FIELDS["digest"](details["output"]))
    _require(details["output_proof"] == digest([binding, details["output"]]))


def _verified(
    db: Connection, row: Row, details: dict[str, Any], result: dict[str, Any], *, reconcile: bool
) -> dict[str, Any]:
    fingerprint = result["receipt"]
    if "not_started" in details:
        _unstarted(db, details, result)
        _require(row["state"] == result["state"] and row["outcome"] == result["outcome"])
        _require(details["not_started"] == fingerprint)
        return result | {"status": "not_started"}
    _require(result["state"] == "returned" and result["outcome"] == "completed")
    _require(type(details["clearance"]) is int and details["clearance"] == 1)
    _output(details, result["binding"])
    if reconcile and "execution" not in details:
        _require(row["state"] == "planned" and row["outcome"] is None)
        db.execute("UPDATE attempts SET state='returned', outcome='completed' WHERE identity=?", (row["identity"],))
        db.execute(
            "UPDATE decisions SET details=json_insert(details, '$.execution', ?) WHERE identity=?",
            (fingerprint, row["identity"]),
        )
    else:
        _require(row["state"] == "returned" and row["outcome"] == "completed" and details["execution"] == fingerprint)
    return result | {"status": "replayed", "output": details["output"]}


def _pending(row: Row, details: dict[str, Any], path: Path, pipeline: Pipeline, claim: Claim) -> ClaimEvidence:
    """Keep an in-flight observation separate from the complete proof required for settlement."""
    _require(row["state"] == "planned" and row["outcome"] is None)
    names, lines, record = receipts._snapshot(path)
    _require(matches(row, details, record, pipeline.workspace))
    _require(row["seal"] == launch_seal(pipeline, row, details, record["run"]))
    _original(path, claim, details, lines, record)
    store = _location(path, details)
    receipt = receipts.fingerprint(record)
    binding = details.get("handoff")
    if "handoff" in details:
        _require(receipts.FIELDS["digest"](binding))
    if "consumed" not in details:
        require_plan(names, lines, record)
        _require(not details.keys() & {"output", "output_proof", "clearance", "scope", "prompt"})
        return ClaimEvidence("bound" if binding else "planned", receipt, binding)
    if binding is None:
        raise InvalidRequest("missing handoff")
    _consumed(claim, binding, store, details, lines)
    if "output" in details or "output_proof" in details:
        _output(details, binding)
    return ClaimEvidence("consumed", receipt, binding, details.get("output"))


def inspect_claim(*, pipeline: Pipeline, store: Path, claim: Claim) -> ClaimEvidence:
    """Read the original claim against both stores. Never reconcile a lost reply or release capacity."""
    try:
        with pipeline.transaction(read_only=True) as (db, _):
            row, details, path = _source(db, pipeline, store, claim)
            if not details.keys() & {"execution", "not_started"}:
                return _pending(row, details, path, pipeline, claim)
            # A terminal label requires the same proof as receipt(), never a diagnostic match.
            complete = _complete(pipeline, claim, details["handoff"], row, details, path)
            result = _verified(db, row, details, complete, reconcile=False)
            return ClaimEvidence(
                "returned" if result["status"] == "replayed" else "not_started",
                result["receipt"],
                result["binding"],
                result.get("output"),
            )
    except Exception:
        raise InvalidRequest("cannot confirm the original reservation") from None


def confirmed(db: Connection, pipeline: Pipeline, store: Path, identity: str, details: dict[str, Any]) -> bool:
    """Unmatched commitments stay outstanding, including an unreadable sibling's."""
    if not details.keys() & {"execution", "not_started"}:
        return False
    try:
        row, _ = decision(db, identity)
        claim = Claim(
            key=details["assignment_id"],
            version=details["version"],
            run=row["run"],
            pipeline=row["seal"],
            plan=details["reservation"]["pin"],
            receipt=details["record_digest"],
        )
        _require(claim.identity == identity)
        verify(db, pipeline, store, claim, details["handoff"])
        return True
    except Exception:
        return False
