"""Dry admission of private planner proposals for one standing workspace goal.

Only the records come from the planner. The caller supplies the current goal, role policy and complete
observation independently. An eligible proposal is advice at this snapshot. Nothing here claims work,
reserves capacity, gives a seat permissions or advances the record of a run.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass, fields

from baton.config import ROLE_NAME
from baton.config.models import usable_swarm_goal
from baton.errors import InvalidRequest
from baton.swarm import assignments, receipts
from baton.swarm.policy import CONVERSATION_ID, NAME, REVISION, Policy

SCHEMA = "swarm-proposal/v1"


@dataclass(frozen=True)
class Goal:
    """The workspace's swarm goal and its approved route. Change revision when steering it."""

    workspace: str
    revision: int
    objective: str
    planner: str
    worker: str
    instruction: str  # one trusted task for this role, applied to whichever gap the planner selects
    reviewer: str
    policy: Policy
    risks: frozenset[str]
    ceiling_micros: int  # trusted worst-case cost of one more assignment, including review


@dataclass(frozen=True)
class Gap:
    """The adapter supplies a stable key and the exact evidence and prerequisites for this gap."""

    key: str
    targets: tuple[str, ...]
    dependencies: tuple[str, ...]
    risk: str


@dataclass(frozen=True)
class Observation:
    """One trusted snapshot. Prior work uses assignment IDs across *all* versions and goal revisions."""

    workspace: str
    goal_revision: int
    revision: int
    gaps: tuple[Gap, ...]
    pending: frozenset[str]
    held: frozenset[str]
    uncertain: frozenset[str]
    completed: frozenset[str]
    accepted: frozenset[str]
    reviewers: frozenset[str]
    free_slots: int
    remaining_micros: int

    def occupied(self) -> frozenset[str]:
        return self.accepted | self.completed | self.uncertain | self.pending | self.held

    def blocked(self, key: str) -> str | None:
        """An unresolved assignment takes precedence even if an older result was accepted."""
        if key in self.uncertain:
            return "uncertain"
        if key in self.held:
            return "held"
        if key in self.pending:
            return "pending"
        return None


def _names(value: object, pattern: re.Pattern[str]) -> tuple[str, ...]:
    if not isinstance(value, list) or len(set(value)) != len(value) or not all(map(pattern.fullmatch, value)):
        raise ValueError
    return tuple(value)


@dataclass(frozen=True)
class Proposal:
    """The assignment's ID is the gap key, its version the observed evidence revision, its task the objective."""

    workspace: str
    goal_revision: int
    assignment: assignments.Assignment
    priority: int
    rationale: str
    expected_outcome: str
    worker: str
    tools: tuple[str, ...]
    destination: str
    policy_revision: str
    reviewer: str
    dependencies: tuple[str, ...]

    def dump(self) -> str:
        """Private JSON for storage by the caller. Unlike a launch receipt it includes the task."""
        return json.dumps({"schema": SCHEMA, **asdict(self)}, sort_keys=True, allow_nan=False)

    @classmethod
    def read(cls, record: str) -> Proposal:
        """Read an untrusted record. Refuse ambiguous or malformed proposals before considering any work."""
        try:
            data = json.loads(record, object_pairs_hook=receipts.unique_keys)
            if not isinstance(data, dict) or data.pop("schema", None) != SCHEMA:
                raise ValueError
            if data.keys() != {field.name for field in fields(cls)}:
                raise ValueError
            for key in ("workspace", "worker", "reviewer"):
                if not ROLE_NAME.fullmatch(data[key]):
                    raise ValueError
            if not REVISION.fullmatch(data["policy_revision"]) or not CONVERSATION_ID.fullmatch(data["destination"]):
                raise ValueError
            if type(data["priority"]) is not int or type(data["goal_revision"]) is not int or data["goal_revision"] < 1:
                raise ValueError
            for key in ("rationale", "expected_outcome"):
                if not isinstance(data[key], str) or not data[key].strip().encode():
                    raise ValueError
            data["tools"] = _names(data["tools"], NAME)
            data["dependencies"] = _names(data["dependencies"], receipts.ASSIGNMENT_ID)
            data["assignment"] = assignments.parse(data["assignment"])
            return cls(**data)
        except (TypeError, ValueError, RecursionError):
            raise InvalidRequest("invalid planner proposal") from None


@dataclass(frozen=True)
class Decision:
    proposal: Proposal
    reason: str


def age_priority(*, waited: int, target: int, priority: int = 0) -> int:
    """Add one million points per target interval waited, rounding down without a cap."""
    if type(waited) is not int or waited < 0:
        raise InvalidRequest("waited must be a nonnegative integer")
    if type(target) is not int or target < 1:
        raise InvalidRequest("target must be a positive integer")
    if type(priority) is not int:
        raise InvalidRequest("priority must be an integer")
    return priority + waited * 1_000_000 // target


def _reason(goal: Goal, seen: Observation, gaps: dict[str, Gap], item: Proposal) -> str | None:
    work, policy = item.assignment, goal.policy
    if item.workspace != goal.workspace:
        return "unauthorized"
    if item.goal_revision != goal.revision or item.policy_revision != policy.revision or work.version != seen.revision:
        return "stale"
    if blocked := seen.blocked(work.id):
        return blocked
    if work.id in seen.completed:
        return "completed"
    if work.id in seen.accepted:
        return "accepted"
    gap = gaps.get(work.id)
    if gap is None or gap.risk not in goal.risks or work.targets != gap.targets or work.task != goal.instruction:
        return "unauthorized"
    if policy.messages is not None and not set(work.targets).issubset(policy.messages):
        return "unauthorized"
    if item.worker != goal.worker or item.destination != policy.conversation or set(item.tools) != policy.tools:
        return "unauthorized"
    if item.reviewer != goal.reviewer or item.reviewer in ("guest", goal.planner, goal.worker):
        return "unreviewable"
    if item.reviewer not in seen.reviewers:
        return "unreviewable"
    if item.dependencies != gap.dependencies or any(
        d not in seen.accepted or seen.blocked(d) for d in gap.dependencies
    ):
        return "dependency"
    return None


def dry_run(goal: Goal, seen: Observation, records: Iterable[str]) -> tuple[Decision, ...]:
    """Refuse a malformed batch in full. Otherwise consider highest priority first, then key, then input order."""
    if (seen.workspace, seen.goal_revision) != (goal.workspace, goal.revision) or not usable_swarm_goal(goal.objective):
        raise InvalidRequest("observation must match the current workspace goal")
    if any(type(n) is not int or n < 1 for n in (goal.revision, seen.goal_revision, seen.revision)):
        raise InvalidRequest("goal and evidence revisions must be positive integers")
    counts = (goal.ceiling_micros, seen.free_slots, seen.remaining_micros)
    if any(type(value) is not int or value < 0 for value in counts):
        raise InvalidRequest("dry admission needs explicit nonnegative resource limits")
    gaps = {gap.key: gap for gap in seen.gaps}
    if len(gaps) != len(seen.gaps):
        raise InvalidRequest("ambiguous gap in observation")
    ranked = sorted(map(Proposal.read, records), key=lambda item: (-item.priority, item.assignment.id))
    chosen: set[str] = set()
    decisions = []
    for item in ranked:
        reason = _reason(goal, seen, gaps, item)
        if reason is None:
            if item.assignment.id in chosen:
                reason = "duplicate"
            elif len(chosen) >= seen.free_slots:
                reason = "queue_full"
            elif (len(chosen) + 1) * goal.ceiling_micros > seen.remaining_micros:
                reason = "budget_exhausted"
            else:
                chosen.add(item.assignment.id)
                reason = "eligible"
        decisions.append(Decision(item, reason))
    return tuple(decisions)
