"""Fictional private Jobs adapter. The test supplies a scripted reader and frozen source copies."""

import json
from dataclasses import replace

from baton.swarm import feedback, planning, progress
from baton.swarm.assignments import Assignment
from baton.swarm.policy import Policy

GOAL = planning.Goal(
    workspace="north",
    revision=1,
    objective="Find and check closing dates for linked archive vacancies.",
    planner="scout",
    worker="reader",
    instruction="Report the closing date and one linked vacancy from the supplied notice.",
    reviewer="recruiter",
    policy=Policy("notices-v1", tools=(), conversation="conv_f1"),
    risks=frozenset({"read"}),
    ceiling_micros=4,
)


def propose(goal, seen):
    for gap in seen.gaps:
        yield planning.Proposal(
            workspace=goal.workspace,
            goal_revision=goal.revision,
            assignment=Assignment(gap.key, seen.revision, goal.instruction, ()),
            priority=1,
            rationale="Check a linked vacancy whose date is missing.",
            expected_outcome="One closing date checked against the original notice.",
            worker=goal.worker,
            tools=(),
            destination=goal.policy.conversation,
            policy_revision=goal.policy.revision,
            reviewer=goal.reviewer,
            dependencies=gap.dependencies,
        )


def review(proposal, reply, originals):
    """An independent reviewer checks both the submitted date and the link against its own source."""
    source = originals[proposal.assignment.id]
    expected = {"closes": source["deadline"], "next": source.get("related")}
    if json.loads(reply) != expected:
        return feedback.Outcome(proposal, "review_rejected")
    return feedback.Outcome(proposal, "accepted", finding=reply)


def observation(position, pin, originals, history, *, planner_micros, worker_micros):
    """Rebuild each saved cut from original proposals and reviewed replies, without asking a planner."""
    goal = replace(GOAL, policy=replace(GOAL.policy, revision=pin))
    outcomes = tuple(review(planning.Proposal.read(record), reply, originals) for record, reply in history)
    accepted = frozenset(row.proposal.assignment.id for row in outcomes if row.finding)
    held = frozenset(row.proposal.assignment.id for row in outcomes if not row.finding)
    gaps = ()
    if not outcomes:
        gaps = (planning.Gap("archivist", (), (), "read"),)
    elif finding := outcomes[-1].finding:
        key = json.loads(finding)["next"]
        if key in originals and key not in accepted | held:
            parent = outcomes[-1].proposal.assignment.id
            gaps = (planning.Gap(key, (), (parent,), "read"),)
    seen = planning.Observation(
        workspace=goal.workspace,
        goal_revision=goal.revision,
        revision=len(history) + 1,
        gaps=gaps,
        pending=frozenset(),
        held=held,
        uncertain=frozenset(),
        completed=accepted,
        accepted=accepted,
        reviewers=frozenset({goal.reviewer}),
        free_slots=1,
        remaining_micros=8 - planner_micros - worker_micros,
    )
    return progress.Measured(
        position,
        goal,
        seen,
        outcomes,
        False,
        verified_units=len(accepted),
        total_units=len(originals),
        human_handoffs=len(held),
        planner_micros=planner_micros,
        worker_micros=worker_micros,
    )
