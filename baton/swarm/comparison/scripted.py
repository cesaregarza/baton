"""Two fictional clients that answer whether two labels identify the same item. No external services."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

# The fixture intentionally makes the cheaper client overlook a second word.
_COST = {"first-word": 1, "whole-label": 3}
_PROMPTS: dict[str, Callable[[str], str]] = {"literal-v1": str, "ignore-case-v1": str.casefold}
_HARNESSES: dict[tuple[str, str], Callable[[str], str]] = {
    ("plain", "v1"): str,
    ("clean", "v1"): str.strip,
    ("clean", "v2"): lambda s: " ".join(s.split()),
}


class Scripted:
    revision = "scripted-v1"

    def __init__(self, reference: str | None = None):
        self.reference = reference

    def preflight(self, task: dict[str, Any]) -> str | None:
        check_task(task)
        return self.reference

    def resolve(self, settings: dict[str, Any]) -> dict[str, Any]:
        if (
            settings["provider"] != "scripted"
            or settings["model"] not in _COST
            or settings["prompt"] not in _PROMPTS
            or (settings["harness"], settings["revision"]) not in _HARNESSES
            or settings["tools"]
            or settings["effort"] not in ("default", "fixed")
            or settings["context"] not in ("default", "single")
        ):
            raise ValueError("unavailable scripted worker")
        return {**settings, "effort": "fixed", "context": "single"}

    def ceiling(self, settings: dict[str, Any]) -> int:
        return _COST[settings["model"]]

    def run(self, worker: dict[str, Any], assignment: dict[str, Any], workdir: Path) -> dict[str, Any]:
        transform = _HARNESSES[worker["harness"], worker["revision"]]
        prompt = _PROMPTS[worker["prompt"]]
        answer = "unknown"
        pair = assignment["evidence"]
        if pair is not None:
            left, right = (prompt(transform(label)) for label in pair)
            if worker["model"] == "first-word":
                left, right = left.split()[0], right.split()[0]
            answer = "yes" if left == right else "no"
        return {"actual": worker, "answer": answer, "status": "completed", "cost_micros": self.ceiling(worker)}


def check_task(spec: dict[str, Any]) -> None:
    """The example client accepts one fixed task. Unknown tasks must not silently run a different one."""
    if (spec.get("task"), spec.get("output"), spec.get("rubric")) != ("labels-v1", "yes-no-v1", "identity-v1"):
        raise ValueError("unsupported example task")
    rows = spec.get("assignments")
    if not isinstance(rows, list):
        raise ValueError("expected a list")
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("expected an assignment")
        pair = row.get("evidence")
        if pair is not None and not (
            isinstance(pair, list) and len(pair) == 2 and all(isinstance(word, str) and word.strip() for word in pair)
        ):
            raise ValueError("invalid label pair")


def fingerprint(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def scorer(plan: dict[str, Any], key: dict[str, Any]) -> Callable[[str, Any], str]:
    """Bind the operator's private labels to the input, independently of the two workers and their order."""
    check_task(plan)
    labels = key.get("labels")
    if (
        plan["adapter"] != Scripted.revision
        or plan["reference"] != fingerprint(key)
        or key.keys() != {"rubric", "evidence_sha256", "labels"}
        or key["rubric"] != plan["rubric"]
        or key["evidence_sha256"] != fingerprint(plan["assignments"])
        or not isinstance(labels, dict)
        or set(labels) != {row["id"] for row in plan["assignments"]}
        or any(label not in ("yes", "no", "unknown", None) for label in labels.values())
    ):
        raise ValueError("reference does not cover these inputs")
    labels = labels.copy()

    def grade(identifier: str, answer: Any) -> str:
        expected = labels[identifier]
        if expected is None:
            return "no_evidence"
        if expected == "unknown" or answer == "unknown":
            return "unknown"
        if answer == expected:
            return "eligible" if answer == "yes" else "correct"
        return "false_approval" if answer == "yes" else "miss"

    return grade


def baseline(plan: dict[str, Any], score: Callable[[str, Any], str]) -> dict[str, int]:
    """Measure what case and whitespace normalization alone buys, once per input and without a client."""
    counts: Counter[str] = Counter()
    for row in plan["assignments"]:
        pair = row["evidence"]
        answer = "unknown"
        if pair is not None:
            left, right = (label.casefold().split() for label in pair)
            answer = "yes" if left == right else "no"
        counts[score(row["id"], answer)] += 1
    counts["correct"] += counts["eligible"]
    return {key: counts[key] for key in ("correct", "eligible", "false_approval", "miss", "unknown", "no_evidence")}
