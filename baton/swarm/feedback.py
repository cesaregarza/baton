"""Replay a complete synthetic snapshot and preview one more planner turn. No host or scheduler.

The caller authenticates the original assignment bindings, role attribution, answers and current limits.
Only independently accepted findings reach the gap adapter. Nothing here stores or owns a claim.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from typing import Any

from baton import events
from baton.errors import InvalidRequest
from baton.messages import references
from baton.swarm import receipts, results
from baton.swarm.planning import Decision, Gap, Goal, Observation, Proposal, dry_run


@dataclass(frozen=True)
class Review:
    role: str
    accepted: bool
    receipt: str | None


@dataclass(frozen=True)
class Attempt:
    """The observer's original admission inputs and latest evidence for one scripted attempt."""

    goal: Goal
    seen: Observation
    record: str
    result: str | None = None
    receipt: str | None = None
    review: Review | None = None


@dataclass(frozen=True)
class Outcome:
    proposal: Proposal
    status: str
    post: str | None = None
    review: str | None = None
    finding: str | None = None  # exact text, only after acceptance


@dataclass(frozen=True)
class Snapshot:
    position: int
    goal: Goal
    seen: Observation
    outcomes: tuple[Outcome, ...]
    stopped: bool


def _request(item: Proposal, role: str, sent: dict[str, Any]) -> dict[str, Any]:
    """An offline request ID binds the scripted reply to this workspace, role and exact payload."""
    digest = events.request_digest("offline", {"proposal": item.dump(), "role": role, "sent": sent})
    return {**sent, "request_id": "20000101T000000Z-" + digest}


def result_request(goal: Goal, item: Proposal, form: results.ResultForm, result: str) -> dict[str, Any]:
    """Construct the native result send without running external checks or contacting a host."""
    if form.check is not None or form.allowed != ("finding",):
        raise InvalidRequest("offline feedback needs a finding-only form without an external check")
    bound = results.bind(form, goal.policy, goal.workspace, item.assignment.identity())
    value = bound.accept({"result": result})
    return _request(item, item.worker, bound.send(value, bound.text(value)))


def review_request(item: Proposal, post: str, text: str, accepted: bool) -> dict[str, Any]:
    """The review must name this exact result post and repeat the digest of the text it judged."""
    links = references.check([{"kind": "review", "message_id": post}])
    verdict = json.dumps({"accepted": accepted, "payload": receipts.prompt_digest(text)})
    sent = {"conversation_id": item.destination, "references": links, "text": verdict}
    return _request(item, item.reviewer, sent)


def _proof(reply: str | None, sent: dict[str, Any]) -> dict[str, str]:
    try:
        answer = json.loads(reply, object_pairs_hook=receipts.unique_keys) if reply else None
    except (ValueError, RecursionError):
        answer = None
    return receipts.verdict(answer, False, sent)


def _outcome(attempt: Attempt, form: results.ResultForm) -> Outcome:
    (decision,) = dry_run(attempt.goal, attempt.seen, [attempt.record])
    if decision.reason != "eligible":
        raise InvalidRequest("attempt does not match its original admission")
    item = decision.proposal
    if attempt.result is None:
        return Outcome(item, "interrupted")
    try:
        sent = result_request(attempt.goal, item, form, attempt.result)
    except results.Rejected:
        return Outcome(item, "submission_rejected")
    proof = _proof(attempt.receipt, sent)
    if "message_id" not in proof:
        return Outcome(item, proof["status"])
    post, review = proof["message_id"], attempt.review
    if review is None:
        return Outcome(item, "awaiting_review", post)
    if review.role != item.reviewer or type(review.accepted) is not bool:
        return Outcome(item, "invalid_review", post)
    expected = review_request(item, post, sent["text"], review.accepted)
    proof = _proof(review.receipt, expected)
    if proof["status"] == "refused":
        return Outcome(item, "review_refused", post)
    reviewed = proof.get("message_id")
    if not reviewed or reviewed == post:
        return Outcome(item, "unconfirmed_review", post)
    if not review.accepted:
        return Outcome(item, "review_rejected", post, reviewed)
    return Outcome(item, "accepted", post, reviewed, sent["text"])


def _unique(
    goal: Goal, base: Observation, attempts: Iterable[Attempt], form: results.ResultForm
) -> tuple[Outcome, ...]:
    """Coalesce duplicate observations. Never choose a winner for contradictory evidence."""
    by_key: dict[str, Outcome] = {}
    posts: set[str] = set()
    for attempt in attempts:
        if attempt.goal.workspace != goal.workspace:
            raise InvalidRequest("attempt belongs to another workspace")
        if attempt.seen.revision > base.revision or attempt.goal.revision > goal.revision:
            raise InvalidRequest("attempt is newer than the snapshot")
        if attempt.goal.revision == goal.revision and attempt.goal != goal:
            raise InvalidRequest("one goal revision has conflicting instructions")
        outcome = _outcome(attempt, form)
        key = outcome.proposal.assignment.id
        if by_key.get(key) == outcome:
            continue
        if key in by_key or outcome.post in posts or outcome.review in posts:
            raise InvalidRequest("conflicting assignment or post evidence")
        by_key[key] = outcome
        posts.update(post for post in (outcome.post, outcome.review) if post)
    return tuple(by_key[key] for key in sorted(by_key))


def observe(
    position: int,
    goal: Goal,
    base: Observation,
    attempts: Iterable[Attempt],
    form: results.ResultForm,
    discover: Callable[[Outcome], Iterable[Gap]],
    *,
    stopped: bool = False,
) -> Snapshot:
    """Project complete evidence onto the trusted base, including other occupied keys and remaining resources."""
    outcomes = _unique(goal, base, attempts, form)
    accepted = frozenset(row.proposal.assignment.id for row in outcomes if row.status == "accepted")
    gaps = list(base.gaps)
    for result in outcomes:
        key = result.proposal.assignment.id
        if not (base.accepted | accepted).issuperset(result.proposal.dependencies):
            raise InvalidRequest("attempt is missing an accepted prerequisite")
        if base.blocked(key) or key in base.accepted or key in base.completed:
            raise InvalidRequest("base and attempt history must describe disjoint work")
        if result.finding is not None:
            for gap in discover(result):
                if key not in gap.dependencies:
                    raise InvalidRequest("a discovered gap must depend on the accepted assignment")
                gaps.append(gap)

    def keys(*statuses: str) -> frozenset[str]:
        return frozenset(row.proposal.assignment.id for row in outcomes if row.status in statuses)

    seen = replace(
        base,
        gaps=tuple(gaps),
        accepted=base.accepted | accepted,
        completed=base.completed | accepted,
        pending=base.pending | keys("awaiting_review"),
        uncertain=base.uncertain | keys("interrupted", "unknown", "unconfirmed_review"),
        held=base.held | keys("refused", "submission_rejected", "review_refused", "review_rejected", "invalid_review"),
    )
    dry_run(goal, seen, ())  # Validate even a quiescent observation.
    lineage = {gap.key: (gap.targets, gap.dependencies) for gap in seen.gaps}
    for result in outcomes:
        work = result.proposal.assignment
        if lineage.get(work.id) != (work.targets, result.proposal.dependencies):
            raise InvalidRequest("attempt does not match the observed gap and its parent evidence")
    return Snapshot(position, goal, seen, outcomes, stopped)


def tick(
    now: Snapshot,
    planner: Callable[[Goal, Observation], Iterable[Proposal]],
    previous: Snapshot | None = None,
) -> tuple[str, tuple[Decision, ...]]:
    """One material event, with the last processed snapshot supplied by the observer on restart."""
    if now.stopped:
        return "stopped", ()
    if previous is not None:
        if previous.goal.workspace != now.goal.workspace:
            raise InvalidRequest("cursor belongs to another workspace")
        if now.position <= previous.position:
            return "duplicate_event", ()
        if replace(previous, position=now.position) == now:
            return "unchanged", ()
    seen = now.seen
    taken = seen.accepted | seen.completed | seen.uncertain | seen.pending | seen.held
    if all(gap.key in taken for gap in seen.gaps):
        return "idle", ()
    if not seen.free_slots:
        return "queue_full", ()
    if seen.remaining_micros < now.goal.ceiling_micros:
        return "budget_exhausted", ()
    records = (item.dump() for item in planner(now.goal, seen))
    return "planned", dry_run(now.goal, seen, records)


def recheck(now: Snapshot, decision: Decision) -> str:
    """Check a preview against a fresh snapshot immediately before a scripted read. Never reserves a seat."""
    if now.stopped:
        return "stopped"
    if decision.reason != "eligible":
        return decision.reason
    return dry_run(now.goal, now.seen, [decision.proposal.dump()])[0].reason
