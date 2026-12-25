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

from baton import datadir
from baton.swarm.comparison.adapter import Adapter
from baton.swarm.comparison.plan import check_plan, check_worker, prepare

type Results = tuple[dict[str, Any], list[dict[str, Any]]]

_TELEMETRY = ("input_tokens", "cached_input_tokens", "output_tokens", "cost_micros")
_REPLY = {"status", "actual", "answer", *_TELEMETRY}
_INVALID = "Invalid comparison record"


def _encode(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _save(directory: int, name: str, plan_id: str, value: Any) -> None:
    """Bind each file to its comparison and place, detecting accidental edits and transposed receipts."""
    digest = hashlib.sha256(_encode([plan_id, name, value])).hexdigest()
    datadir.replace_file(directory, name, _encode({"digest": digest, "value": value}))


def _read(directory: int, record: Path, name: str, plan_id: str) -> Any:
    entry = datadir.read_file(directory, name, directory=record)
    if entry is None or entry[0].st_nlink != 1:
        raise ValueError(_INVALID)
    data = json.loads(entry[1])
    digest = hashlib.sha256(_encode([plan_id, name, data["value"]])).hexdigest()
    if digest != data["digest"]:
        raise ValueError(_INVALID)
    return data["value"]


def _outcome(result: dict[str, Any], worker: dict[str, Any], ceiling: int | None) -> tuple[dict[str, Any], bool]:
    """An invalid receipt, component substitution or broken price guarantee stops further dispatch."""
    if not isinstance(result, dict) or result.keys() - _REPLY or "answer" not in result:
        raise ValueError
    if result["status"] not in ("completed", "error", "timeout", "uncertain"):
        raise ValueError
    check_worker(result["actual"])
    result = result.copy()
    for key in _TELEMETRY:
        count = result.get(key)
        if type(count) is not int or count < 0:
            result[key] = None
    if result["input_tokens"] is not None and (result["cached_input_tokens"] or 0) > result["input_tokens"]:
        result["cached_input_tokens"] = None
    cost = result["cost_micros"]
    halt = result["actual"] != worker or (ceiling is not None and cost is not None and cost > ceiling)
    if halt:
        result["status"] = "uncertain"
    if result["status"] != "completed":
        result["answer"] = None
    return result, halt


def _dispatch(
    adapter: Adapter, plan: dict[str, Any], assignment: dict[str, Any], claim: dict[str, Any]
) -> tuple[dict[str, Any], bool]:
    worker = plan["workers"][claim["arm"]]
    payload = deepcopy(assignment) | {key: plan[key] for key in ("role", "task", "output")}
    with TemporaryDirectory() as workdir:
        start = time.monotonic_ns()
        try:
            reply = adapter.run(deepcopy(worker), payload, Path(workdir))
        except Exception:
            # A client exception cannot prove that a request failed before reaching the worker.
            return claim | {"latency_ms": (time.monotonic_ns() - start) // 1_000_000}, False
        latency = (time.monotonic_ns() - start) // 1_000_000
        try:
            result, halt = _outcome(reply, worker, plan["ceilings"][claim["arm"]])
            frozen = json.loads(_encode(result))
            if frozen != result:
                raise ValueError
        except (AttributeError, KeyError, RecursionError, TypeError, ValueError):
            return claim | {"latency_ms": latency}, True
        return claim | frozen | {"latency_ms": latency}, halt


class _Run:
    """Rebuild the same cursor and remaining budget from saved attempts as from a fresh dispatch."""

    def __init__(self, plan: dict[str, Any]):
        self.plan = plan
        self.attempts: list[dict[str, Any]] = []
        self.index = 0
        self.number = 1
        self.reserved = 0
        self.halted = False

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
            "attempt": self.number,
            "status": "uncertain",
            "actual": None,
            "answer": None,
            "latency_ms": None,
            **dict.fromkeys(_TELEMETRY),
        }

    def accept(self, row: dict[str, Any], halt: bool) -> None:
        claim = self.next_claim()
        if claim is None or row.keys() != claim.keys() or type(halt) is not bool:
            raise ValueError(_INVALID)
        latency = row["latency_ms"]
        if latency is not None and (type(latency) is not int or latency < 0):
            raise ValueError(_INVALID)
        arm = claim["arm"]
        if row["actual"] is not None:
            reply = {key: row[key] for key in _REPLY}
            result, stop = _outcome(reply, self.plan["workers"][arm], self.plan["ceilings"][arm])
            if latency is None or halt != stop:
                raise ValueError(_INVALID)
            claim.update(result)
        elif latency is None and halt:
            raise ValueError(_INVALID)
        if type(row["attempt"]) is not int or row != claim | {"latency_ms": latency}:
            raise ValueError(_INVALID)
        self.attempts.append(row)
        self.halted = halt
        # Charge the full quoted ceiling for every claim, including crashes and missing cost measurements.
        self.reserved += self.plan["ceilings"][arm] or 0
        if row["status"] == "error" and self.number <= self.plan["workers"][arm]["retries"]:
            self.number += 1
        else:
            self.index += 1
            self.number = 1

    def execute(self, directory: int, adapter: Adapter) -> None:
        assignments = {item["id"]: item for item in self.plan["assignments"]}
        comparison = self.plan["id"]
        while claim := self.next_claim():
            count = len(self.attempts) + 1
            name = f"attempt-{count}.json"
            # The count commits the claim. A crash before then cannot have started a worker.
            _save(directory, name, comparison, [claim, False])
            _save(directory, "count.json", comparison, count)
            row, halt = _dispatch(adapter, self.plan, assignments[claim["id"]], claim)
            _save(directory, name, comparison, [row, halt])
            self.accept(row, halt)


def _restore(directory: int, record: Path) -> _Run:
    try:
        plan = _read(directory, record, "plan.json", "")
        check_plan(plan)
        run = _Run(plan)
        committed = _read(directory, record, "count.json", plan["id"])
        # Include even an extra claim saved just before a crash. An older count must never replay a receipt.
        count = sum(name.startswith("attempt-") and name.endswith(".json") for name in os.listdir(directory))
        if type(committed) is not int or not 0 <= committed <= count <= plan["max_starts"]:
            raise ValueError
        for number in range(1, count + 1):
            row, halt = _read(directory, record, f"attempt-{number}.json", plan["id"])
            run.accept(row, halt)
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
                run = _Run(plan)
                _save(directory, "plan.json", "", plan)
                _save(directory, "count.json", plan["id"], 0)
            run.execute(directory, adapter)
            return run.plan, run.attempts
    except (OSError, datadir.UnsafeDataDir):
        raise ValueError("Comparison record unavailable or in use") from None
