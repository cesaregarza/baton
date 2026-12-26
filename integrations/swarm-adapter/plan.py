"""A scripted planner and one offline dry run. No credentials or host needed."""

from baton.swarm.assignments import Assignment
from baton.swarm.planning import Gap, Goal, Observation, Proposal, dry_run
from baton.swarm.policy import Policy

FIRST, SECOND = "msg_0123456789abcdef", "msg_fedcba9876543210"
GOAL = Goal(
    workspace="atlas",
    revision=2,
    objective="Check the map legend against its sources.",
    planner="scout",
    worker="reader",
    instruction="Identify a symbol with no source citation in the assigned evidence.",
    reviewer="editor",
    policy=Policy(
        "read-v3",
        tools=frozenset({"get_message", "send_message"}),
        send_fields=frozenset(),
        conversation="conv_abc",
        messages=(FIRST, SECOND),
    ),
    risks=frozenset({"read"}),
    ceiling_micros=4,
)
SEEN = Observation(
    workspace="atlas",
    goal_revision=2,
    revision=9,
    gaps=(Gap("north", (FIRST,), (), "read"), Gap("east", (SECOND,), (), "read")),
    pending=frozenset(),
    held=frozenset({"east"}),
    uncertain=frozenset(),
    completed=frozenset(),
    accepted=frozenset(),
    reviewers=frozenset({"editor"}),
    free_slots=2,
    remaining_micros=8,
)


def propose(goal, seen):
    for gap in seen.gaps:
        yield Proposal(
            workspace=goal.workspace,
            goal_revision=goal.revision,
            assignment=Assignment(gap.key, seen.revision, goal.instruction, gap.targets),
            priority=len(gap.targets),
            rationale="Inspect gaps with more evidence first.",
            expected_outcome="One cited finding for independent review.",
            worker=goal.worker,
            tools=tuple(sorted(goal.policy.tools)),
            destination=goal.policy.conversation,
            policy_revision=goal.policy.revision,
            reviewer=goal.reviewer,
            dependencies=gap.dependencies,
        )


if __name__ == "__main__":
    records = [item.dump() for item in propose(GOAL, SEEN)]
    for decision in dry_run(GOAL, SEEN, records):
        work = decision.proposal.assignment
        print(work.id, work.version, decision.reason)
