"""Read a private comparison without dispatching workers or exposing answers."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable
from copy import deepcopy
from typing import Any

from baton.swarm.comparison.plan import ARMS, preview

type Score = Callable[[str, Any], str]

_VERDICTS = ("correct", "eligible", "false_approval", "miss", "wrong", "unknown", "no_evidence")
_MEASURES = ("latency_ms", "input_tokens", "cached_input_tokens", "output_tokens", "cost_micros")


def _verdict(score: Score, assignment: str, answer: Any) -> str:
    try:
        value = score(assignment, deepcopy(answer))
    except Exception:
        raise ValueError("Comparison scoring failed") from None
    if type(value) is not str or value not in _VERDICTS:
        raise ValueError("Invalid comparison verdict")
    return value


def _final(plan: dict[str, Any], attempts: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    """Keep one outcome per planned seat, including seats with no start."""
    seats: dict[tuple[str, str], dict[str, Any]] = {(seat["id"], seat["arm"]): {} for seat in plan["order"]}
    for i, attempt in enumerate(attempts):
        if attempt.get("plan_id") != plan["id"] or not plan.get("run_id") or attempt.get("run_id") != plan["run_id"]:
            raise ValueError("Attempt belongs to another comparison")
        halt = attempt.get("halt_reason")
        if halt is not None and (
            i != len(attempts) - 1
            or halt not in ("worker_drift", "over_ceiling", "invalid_receipt")
            or attempt["status"] != "uncertain"
        ):
            raise ValueError("Invalid comparison stop")
        key = attempt["id"], attempt["arm"]
        previous = seats.get(key)
        if previous is None or (previous and previous["status"] != "error"):
            raise ValueError("Unexpected comparison attempt")
        worker = plan["workers"][attempt["arm"]]
        number = previous.get("attempt", 0) + 1
        if attempt["attempt"] != number or number > worker["retries"] + 1:
            raise ValueError("Invalid comparison attempt sequence")
        if attempt["status"] not in ("completed", "error", "timeout", "uncertain"):
            raise ValueError("Invalid comparison status")
        if attempt["status"] == "completed" and attempt.get("actual") != worker:
            raise ValueError("Unexpected comparison worker")
        seats[key] = attempt
    return seats


def _execution(attempts: list[dict[str, Any]]) -> dict[str, int]:
    """A later retry can prove execution for a seat while an earlier attempt is still unknown."""
    seats: dict[str, set[bool | None]] = {}
    for row in attempts:
        observed = True if row["status"] == "completed" else row.get("client_started")
        seats.setdefault(row["id"], set()).add(observed)
    return {
        "claimed": len(seats),
        "confirmed_started": sum(True in states for states in seats.values()),
        "may_have_started": sum(True not in states and None in states for states in seats.values()),
        "never_started": sum(states == {False} for states in seats.values()),
        "confirmed_attempt_starts": sum(
            row["status"] == "completed" or row.get("client_started") is True for row in attempts
        ),
    }


def _metrics(
    attempts: list[dict[str, Any]], outcomes: list[dict[str, Any]], scored: bool
) -> tuple[dict[str, Any], dict[str, int]]:
    statuses = Counter(item["status"] for item in attempts)
    verdicts = Counter(item["verdict"] for item in outcomes)
    execution = _execution(attempts)
    metrics: dict[str, Any] = {
        "assigned": len(outcomes),
        **execution,
        "missing": len(outcomes) - execution["claimed"],
        "attempts": len(attempts),
        "retries": len(attempts) - execution["claimed"],
        "completed": statuses["completed"],
        "errors": statuses["error"],
        "timeouts": statuses["timeout"],
        "uncertain": statuses["uncertain"],
    }
    missing = {}
    for field in _MEASURES:
        missing[field] = sum(item.get(field) is None for item in attempts)
        metrics[field] = sum(item[field] for item in attempts) if attempts and not missing[field] else None
    latency = metrics["latency_ms"]
    metrics["mean_latency_ms"] = latency / len(attempts) if latency is not None else None
    metrics.update({key: verdicts[key] if scored else None for key in _VERDICTS})
    if scored:
        metrics["correct"] += verdicts["eligible"]
    cost = metrics["cost_micros"]
    correct = metrics["correct"]
    metrics["cost_per_correct_micros"] = cost / correct if cost is not None and correct else None
    eligible = metrics["eligible"]
    metrics["cost_per_eligible_micros"] = cost / eligible if cost is not None and eligible else None
    return metrics, missing


def report(plan: dict[str, Any], attempts: list[dict[str, Any]], score: Score | None = None) -> dict[str, Any]:
    """Summarize the plan and attempts returned by launch or load. Deltas are B minus A.

    Every attempt contributes to errors, latency, token counts and spend, including retries.
    Only a completed seat contributes a blind verdict. Without a scorer all quality metrics are null.
    """
    result = preview(plan)
    final = _final(plan, attempts)
    rows: dict[str, dict[str, Any]] = {}
    # The plan's seeded order avoids always handing the scorer A's answer first.
    for (assignment, arm), attempt in final.items():
        status = attempt.get("status", "missing")
        verdict = None
        if status == "completed" and score is not None:
            verdict = _verdict(score, assignment, attempt["answer"])
        rows.setdefault(assignment, {})[arm] = {"status": status, "verdict": verdict}

    arms, missing = {}, {}
    for arm in ARMS:
        starts = [item for item in attempts if item["arm"] == arm]
        outcomes = [row[arm] for row in rows.values() if arm in row]
        arms[arm], missing[arm] = _metrics(starts, outcomes, score is not None)
    delta = {}
    for key, a in arms["A"].items():
        b = arms["B"][key]
        delta[key] = b - a if a is not None and b is not None else None

    incomplete, disagreements = [], []
    paired = plan["mode"] == "paired"
    for assignment, row in rows.items():
        if any(item["status"] != "completed" for item in row.values()):
            incomplete.append({"id": assignment, **row})
        elif paired:
            # JSON preserves distinctions such as true versus 1, while key order is immaterial.
            a, b = (json.dumps(final[assignment, arm]["answer"], sort_keys=True) for arm in ARMS)
            verdicts_differ = row["A"]["verdict"] != row["B"]["verdict"] if score is not None else None
            if a != b or verdicts_differ:
                disagreements.append(
                    {"id": assignment, **row, "answers_differ": a != b, "verdicts_differ": verdicts_differ}
                )

    halt = attempts[-1].get("halt_reason") if attempts else None
    remaining = sum(
        1
        for (_, arm), seat in final.items()
        if not seat or (seat["status"] == "error" and seat["attempt"] <= plan["workers"][arm]["retries"])
    )
    return result | {
        "run_id": plan.get("run_id"),
        "halt_reason": halt,
        "resumable_seats": remaining if halt is None else 0,
        "scored": score is not None,
        "arms": arms,
        "delta": delta,
        "missing_telemetry": missing,
        "incomplete": incomplete,
        "incomplete_pairs": [row["id"] for row in incomplete] if paired else None,
        "complete_pairs": len(rows) - len(incomplete) if paired else None,
        "disagreements": disagreements,
    }
