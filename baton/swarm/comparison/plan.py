"""Pin a private comparison and its complete allocation before starting any worker."""

from __future__ import annotations

import hashlib
import json
import random
import re
from copy import deepcopy
from typing import Any

from baton.swarm.comparison.adapter import Adapter
from baton.swarm.policy import REVISION

SCHEMA = 1
ARMS = ("A", "B")
SHARED = ("role", "mode", "seed", "task", "output", "rubric", "budget", "assignments")
LABELS = ("provider", "model", "prompt", "harness", "revision", "effort", "context")
SETTINGS = (*LABELS, "tools", "retries")
DEFAULTS = ("effort", "context")


def _label(value: Any) -> bool:
    return isinstance(value, str) and REVISION.fullmatch(value) is not None


def _count(value: Any) -> bool:
    return type(value) is int and value >= 0


def check_worker(settings: dict[str, Any], *, requested: bool = False) -> None:
    """Only opaque catalogue IDs belong here. Explicit selections must survive resolution."""
    if not isinstance(settings, dict) or settings.keys() != set(SETTINGS):
        raise ValueError("invalid worker settings")
    for name in LABELS:
        if not _label(settings[name]) or (settings[name] == "default" and not (requested and name in DEFAULTS)):
            raise ValueError("invalid worker reference")
    tools = settings["tools"]
    if not isinstance(tools, list) or not all(map(_label, tools)) or len(set(tools)) != len(tools):
        raise ValueError("invalid worker tools")
    if not _count(settings["retries"]):
        raise ValueError("invalid retry limit")


def _order(plan: dict[str, Any]) -> list[dict[str, Any]]:
    items = plan["assignments"]
    if not isinstance(items, list) or not items:
        raise ValueError("comparison needs assignments")
    ids: set[str] = set()
    for item in items:
        if not isinstance(item, dict) or item.keys() != {"id", "evidence"} or not _label(item["id"]):
            raise ValueError("invalid comparison assignment")
        if item["id"] in ids:
            raise ValueError("duplicate comparison assignment")
        ids.add(item["id"])

    # A split shuffles the inputs, then alternates arms with a random first arm for odd counts.
    rng = random.Random(plan["seed"])
    names = sorted(ids)
    if plan["mode"] == "split":
        rng.shuffle(names)
        first = rng.randrange(2)
        return [{"id": name, "arm": ARMS[(i + first) % 2]} for i, name in enumerate(names)]
    order = [{"id": name, "arm": arm} for name in names for arm in ARMS]
    rng.shuffle(order)
    return order


def _estimate(plan: dict[str, Any], order: list[dict[str, Any]]) -> dict[str, Any]:
    budget = plan["budget"]
    if not isinstance(budget, dict) or budget.keys() != {"starts", "concurrency", "spend_micros"}:
        raise ValueError("invalid comparison budget")
    if not all(_count(budget[k]) and budget[k] > 0 for k in ("starts", "concurrency")):
        raise ValueError("invalid comparison limits")
    limit = budget["spend_micros"]
    if limit is not None and not _count(limit):
        raise ValueError("invalid comparison spend limit")

    counts = {arm: sum(seat["arm"] == arm for seat in order) for arm in ARMS}
    starts = spend = 0
    known = True
    for arm in ARMS:
        attempts = counts[arm] * (1 + plan["workers"][arm]["retries"])
        starts += attempts
        ceiling = plan["ceilings"][arm]
        if ceiling is None and limit is None:
            if attempts:
                known = False
            continue
        if not _count(ceiling):
            raise ValueError("missing or invalid worker spend ceiling")
        spend += attempts * ceiling
    if starts > budget["starts"] or (limit is not None and spend > limit):
        raise ValueError("comparison exceeds shared budget including retries")
    return {"counts": counts, "max_starts": starts, "max_spend_micros": spend if known else None}


def _digest(plan: dict[str, Any]) -> str:
    try:
        content = json.dumps(plan, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise ValueError("invalid comparison data") from None
    return hashlib.sha256(content.encode()).hexdigest()


def _complete(plan: dict[str, Any]) -> dict[str, Any]:
    """Derive the same schedule, limits and diff for a fresh plan or a saved record."""
    if not all(_label(plan[key]) for key in ("role", "task", "output", "rubric", "adapter")):
        raise ValueError("invalid comparison reference")
    if plan["reference"] is not None and not re.fullmatch("[0-9a-f]{64}", plan["reference"]):
        raise ValueError("invalid scoring reference")
    if plan["mode"] not in ("paired", "split") or type(plan["seed"]) is not int:
        raise ValueError("invalid comparison mode or seed")
    for name in ("requested", "workers", "ceilings"):
        if not isinstance(plan[name], dict) or plan[name].keys() != set(ARMS):
            raise ValueError("invalid comparison arms")
    workers = plan["workers"]
    for arm in ARMS:
        requested = plan["requested"][arm]
        check_worker(requested, requested=True)
        check_worker(workers[arm])
        if any(requested[k] != workers[arm][k] and requested[k] != "default" for k in SETTINGS):
            raise ValueError("worker resolution changed an explicit setting")
    a, b = workers["A"], workers["B"]
    changes = {k: {"A": a[k], "B": b[k]} for k in SETTINGS if a[k] != b[k]}
    order = _order(plan)
    plan.update(schema=SCHEMA, order=order, changes=changes, max_starts=_estimate(plan, order)["max_starts"])
    plan["id"] = _digest(plan)
    return plan


def prepare(spec: dict[str, Any], adapter: Adapter) -> dict[str, Any]:
    """Freeze the input, inherit B from the requested A, then resolve each arm independently."""
    if not isinstance(spec, dict) or spec.keys() != {*SHARED, "a", "b"} or not isinstance(spec["b"], dict):
        raise ValueError("invalid comparison fields")
    try:
        frozen = json.loads(json.dumps(spec, ensure_ascii=False, allow_nan=False).encode())
        if spec != frozen:  # JSON must preserve even nested keys and sequence types in the evidence.
            raise ValueError
    except (TypeError, ValueError, RecursionError):
        raise ValueError("comparison requires valid JSON") from None
    check_worker(frozen["a"], requested=True)
    requested = {"A": frozen["a"], "B": frozen["a"] | frozen["b"]}
    check_worker(requested["B"], requested=True)
    plan = {key: frozen[key] for key in SHARED}
    try:
        revision = adapter.revision
        reference = adapter.preflight(deepcopy(plan))
        workers = {arm: deepcopy(adapter.resolve(deepcopy(requested[arm]))) for arm in ARMS}
        ceilings = {arm: adapter.ceiling(deepcopy(workers[arm])) for arm in ARMS}
    except Exception:
        raise ValueError("comparison worker unavailable") from None
    plan.update(adapter=revision, reference=reference, requested=requested, workers=workers, ceilings=ceilings)
    return _complete(plan)


def check_plan(plan: dict[str, Any]) -> None:
    """Verify the entire persisted plan without contacting a resolver or dispatching work."""
    try:
        if "run_id" in plan and not re.fullmatch("[0-9a-f]{32}", plan["run_id"]):
            raise ValueError
        inputs = {k: plan[k] for k in (*SHARED, "adapter", "reference", "requested", "workers", "ceilings")}
        expected = _complete(inputs)
        if expected["id"] == plan["id"] == _digest({k: v for k, v in plan.items() if k not in ("id", "run_id")}):
            return
    except (KeyError, TypeError, ValueError):
        pass
    raise ValueError("invalid saved comparison plan")


def preview(plan: dict[str, Any]) -> dict[str, Any]:
    """Only checked references and aggregate allocation details may reach the viewer."""
    check_plan(plan)
    summary = {k: deepcopy(plan[k]) for k in ("id", "role", "mode", "changes", "budget")}
    summary["reference_pinned"] = plan["reference"] is not None
    summary.update(_estimate(plan, plan["order"]))
    summary["effective_concurrency"] = 1  # The offline runner dispatches one attempt at a time.
    changes = summary["changes"]
    summary["attribution"] = "worker_configuration" if len(changes) > 1 else next(iter(changes), "identical")
    defaults: dict[str, Any] = {}
    for name in DEFAULTS:
        for arm in ARMS:
            if plan["requested"][arm][name] == "default":
                defaults.setdefault(name, {})[arm] = plan["workers"][arm][name]
    summary["defaults"] = defaults
    return summary
