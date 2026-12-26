"""Private, sequential comparison runs. Each start, even a retry, first consumes one durable claim."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import time
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from uuid import UUID, uuid4

from baton import datadir
from baton.swarm.comparison.adapter import Adapter
from baton.swarm.comparison.plan import check_plan, check_worker, prepare

type Results = tuple[dict[str, Any], list[dict[str, Any]]]

_TELEMETRY = ("input_tokens", "cached_input_tokens", "output_tokens", "cost_micros")
_REPLY = {"status", "actual", "answer", "client_started", *_TELEMETRY}
_INVALID = "Invalid comparison record"


def _encode(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _envelope(name: str, plan: dict[str, Any], value: Any) -> dict[str, Any]:
    """Bind each file to its plan, individual launch and place in that launch."""
    data = {"plan_id": plan["id"], "run_id": plan["run_id"], "value": value}
    return data | {"digest": hashlib.sha256(_encode([name, data])).hexdigest()}


def _save(directory: int, name: str, plan: dict[str, Any], value: Any) -> None:
    datadir.replace_file(directory, name, _encode(_envelope(name, plan, value)))


def _read(directory: int, record: Path, name: str, plan: dict[str, Any] | None = None) -> Any:
    entry = datadir.read_file(directory, name, directory=record)
    # An open snapshot of count.json can have zero links after the writer's atomic rename.
    if entry is None or entry[0].st_nlink > 1:
        raise ValueError(_INVALID)
    data = json.loads(entry[1])
    value = data["value"]
    if data != _envelope(name, value if plan is None else plan, value):
        raise ValueError(_INVALID)
    return value


def _start_evidence(result: dict[str, Any]) -> bool | None:
    """A reservation, a delay or the name of the selected worker cannot prove execution."""
    value = result.get("client_started")
    if value is not None and type(value) is not bool:
        raise ValueError
    if result["status"] == "completed":
        if value is False:
            raise ValueError
        return True
    return value


def _outcome(result: dict[str, Any], worker: dict[str, Any], ceiling: int | None) -> dict[str, Any]:
    """An invalid receipt, component substitution or broken price guarantee stops further dispatch."""
    if not isinstance(result, dict) or result.keys() - _REPLY or "answer" not in result:
        raise ValueError
    if result["status"] not in ("completed", "error", "timeout", "uncertain"):
        raise ValueError
    check_worker(result["actual"])
    result = result.copy()
    result["client_started"] = _start_evidence(result)
    for key in _TELEMETRY:
        count = result.get(key)
        if type(count) is not int or count < 0:
            result[key] = None
    if result["input_tokens"] is not None and (result["cached_input_tokens"] or 0) > result["input_tokens"]:
        result["cached_input_tokens"] = None
    cost = result["cost_micros"]
    result["halt_reason"] = None
    if result["actual"] != worker:
        result["halt_reason"] = "worker_drift"
    elif ceiling is not None and cost is not None and cost > ceiling:
        result["halt_reason"] = "over_ceiling"
    if result["halt_reason"]:
        result["status"] = "uncertain"
    if result["status"] != "completed":
        result["answer"] = None
    return result


def _dispatch(
    adapter: Adapter, plan: dict[str, Any], assignment: dict[str, Any], claim: dict[str, Any]
) -> dict[str, Any]:
    worker = plan["workers"][claim["arm"]]
    payload = deepcopy(assignment) | {key: plan[key] for key in ("role", "task", "output")}
    with TemporaryDirectory() as workdir:
        start = time.monotonic_ns()
        try:
            reply = adapter.run(deepcopy(worker), payload, Path(workdir))
        except Exception:
            # A client exception cannot prove that a request failed before reaching the worker.
            return claim | {"latency_ms": (time.monotonic_ns() - start) // 1_000_000}
        latency = (time.monotonic_ns() - start) // 1_000_000
        try:
            result = _outcome(reply, worker, plan["ceilings"][claim["arm"]])
            frozen = json.loads(_encode(result))
            if frozen != result:
                raise ValueError
        except (AttributeError, KeyError, RecursionError, TypeError, ValueError):
            return claim | {"latency_ms": latency, "halt_reason": "invalid_receipt"}
        return claim | frozen | {"latency_ms": latency}


class _Run:
    """Rebuild the same cursor and remaining budget from saved attempts as from a fresh dispatch."""

    def __init__(self, plan: dict[str, Any]):
        self.plan = plan
        self.attempts: list[dict[str, Any]] = []
        self.index = 0
        self.number = 1
        self.reserved = 0
        self.halted = False
        self.pending = False

    def next_claim(self) -> dict[str, Any] | None:
        if self.halted or self.index == len(self.plan["order"]):
            return None
        seat = self.plan["order"][self.index]
        budget = self.plan["budget"]
        ceiling = self.plan["ceilings"][seat["arm"]]
        limit = budget["spend_micros"]
        if len(self.attempts) >= budget["starts"] or (limit is not None and self.reserved + ceiling > limit):
            raise ValueError("Comparison budget exhausted")
        return {
            **seat,
            "plan_id": self.plan["id"],
            "run_id": self.plan["run_id"],
            "attempt": self.number,
            "status": "uncertain",
            "halt_reason": None,
            "client_started": None,
            "actual": None,
            "answer": None,
            "latency_ms": None,
            **dict.fromkeys(_TELEMETRY),
        }

    def accept(self, row: dict[str, Any]) -> None:
        claim = self.next_claim()
        if claim is None or row.keys() != claim.keys():
            raise ValueError(_INVALID)
        latency = row["latency_ms"]
        if latency is not None and (type(latency) is not int or latency < 0):
            raise ValueError(_INVALID)
        arm = claim["arm"]
        if row["actual"] is not None:
            reply = {key: row[key] for key in _REPLY}
            if latency is None:
                raise ValueError(_INVALID)
            claim.update(_outcome(reply, self.plan["workers"][arm], self.plan["ceilings"][arm]))
        elif latency is not None and row["halt_reason"] == "invalid_receipt":
            claim["halt_reason"] = "invalid_receipt"
        if type(row["attempt"]) is not int or row != claim | {"latency_ms": latency}:
            raise ValueError(_INVALID)
        self.attempts.append(row)
        self.halted = row["halt_reason"] is not None
        # Charge the full quoted ceiling for every claim, including crashes and missing cost measurements.
        self.reserved += self.plan["ceilings"][arm] or 0
        if row["status"] == "error" and self.number <= self.plan["workers"][arm]["retries"]:
            self.number += 1
        else:
            self.index += 1
            self.number = 1

    def _commit(self, directory: int) -> None:
        count = len(self.attempts)
        _save(directory, f"attempt-{count}.json", self.plan, self.attempts[-1])
        _save(directory, "count.json", self.plan, {"count": count, "pending": None})

    def execute(self, directory: int, adapter: Adapter) -> None:
        assignments = {item["id"]: item for item in self.plan["assignments"]}
        if self.pending:
            self._commit(directory)
        while claim := self.next_claim():
            # Advancing the counter and claiming a start are one durable operation.
            _save(directory, "count.json", self.plan, {"count": len(self.attempts) + 1, "pending": claim})
            self.accept(_dispatch(adapter, self.plan, assignments[claim["id"]], claim))
            self._commit(directory)


def _restore(directory: int, record: Path) -> _Run:
    try:
        plan = _read(directory, record, "plan.json")
        check_plan(plan)
        if UUID(plan["run_id"]).version != 4:
            raise ValueError
        run = _Run(plan)
        # Count receipts first. A concurrent writer advances count.json before adding a receipt, never after it.
        files = sum(name.startswith("attempt-") and name.endswith(".json") for name in os.listdir(directory))
        head = _read(directory, record, "count.json", plan)
        count, pending = head["count"], head["pending"]
        if type(count) is not int or not files <= count <= plan["max_starts"] or (count == 0 and pending is not None):
            raise ValueError
        for number in range(1, count + 1):
            if number == count and pending is not None:
                if pending != run.next_claim():
                    raise ValueError
                run.pending = True
                if files < count:
                    run.accept(pending)
                    break
            run.accept(_read(directory, record, f"attempt-{number}.json", plan))
        return run
    except (AttributeError, IndexError, KeyError, RecursionError, TypeError, ValueError):
        raise ValueError(_INVALID) from None


def load(record: Path) -> Results:
    """Read a snapshot without dispatch or recovery writes. Open claims have an uncertain outcome."""
    try:
        with datadir.opened(record, create=False) as directory:
            run = _restore(directory, record)
            return run.plan, run.attempts
    except (OSError, datadir.UnsafeDataDir):
        raise ValueError("Cannot read private comparison record") from None


def launch(spec: dict[str, Any], adapter: Adapter, record: Path, *, resume: bool = False) -> Results:
    """Start one private record, or continue a matching one under the same exclusive writer lock."""
    # Keep even the order of evidence fields identical before and after a round trip through the record.
    plan = json.loads(_encode(prepare(spec, adapter)))
    try:
        context = datadir.opened(record, create=False) if resume else datadir.created(record)
        with context as directory:
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if resume:
                run = _restore(directory, record)
                if run.plan["id"] != plan["id"]:
                    raise ValueError("Comparison plan changed since launch")
            else:
                plan["run_id"] = uuid4().hex
                run = _Run(plan)
                _save(directory, "plan.json", plan, plan)
                _save(directory, "count.json", plan, {"count": 0, "pending": None})
            run.execute(directory, adapter)
            return run.plan, run.attempts
    except (OSError, datadir.UnsafeDataDir):
        raise ValueError("Comparison record unavailable or in use") from None
