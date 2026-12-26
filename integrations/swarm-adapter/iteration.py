"""Offline menu example. Only a reviewed result can identify a branch and its next questions."""

import json
from dataclasses import replace

from baton.errors import InvalidRequest
from baton.swarm import feedback
from baton.swarm.assignments import Assignment
from baton.swarm.planning import Gap, Goal, Observation, Proposal
from baton.swarm.policy import Policy
from baton.swarm.results import ResultForm

ROOT = "msg_0123456789abcdef"
GOAL = Goal(
    workspace="sample",
    revision=1,
    objective="Menus first",
    planner="scout",
    worker="reader",
    instruction="Report the requested field from the first target and any linked branch source.",
    reviewer="editor",
    policy=Policy("read-v1", tools=frozenset({"get_message"}), conversation="conv_abc"),
    risks=frozenset({"read"}),
    ceiling_micros=4,
)
BASE = Observation(
    workspace=GOAL.workspace,
    goal_revision=GOAL.revision,
    revision=1,
    gaps=(Gap("menu", (ROOT,), (), "read"),),
    pending=frozenset(),
    held=frozenset(),
    uncertain=frozenset({"earlier-reservation"}),
    completed=frozenset(),
    accepted=frozenset(),
    reviewers=frozenset({"editor"}),
    free_slots=1,
    remaining_micros=12,
)
FORM = ResultForm(
    "sample-field",
    1,
    {"answer": {"type": "string", "maxLength": 100}, "branch": {"type": "string", "maxLength": 20}},
    kinds=("finding",),
)


def discover(outcome):
    if outcome.proposal.assignment.id == "menu":
        source = json.loads(outcome.finding)["fields"]["branch"]
        if source not in ("none", outcome.proposal.assignment.targets[0]):
            for field in ("menu", "ingredients"):
                yield Gap(f"{field}.{source}", (source, outcome.post), ("menu",), "read")


def propose(goal, seen):
    preferred = "ingredients" if goal.objective == "Ingredients first" else "menu"
    for gap in seen.gaps:
        if gap.key in seen.completed:
            continue
        yield Proposal(
            workspace=goal.workspace,
            goal_revision=goal.revision,
            assignment=Assignment(gap.key, seen.revision, goal.instruction, gap.targets),
            priority=2 if gap.key.partition(".")[0] == preferred else 1,
            rationale=goal.objective,
            expected_outcome="One independently verified field.",
            worker=goal.worker,
            tools=tuple(sorted(goal.policy.tools)),
            destination=goal.policy.conversation,
            policy_revision=goal.policy.revision,
            reviewer=goal.reviewer,
            dependencies=gap.dependencies,
        )


def reply(sent):
    """A scripted host answer. No send takes place."""
    answer = {key: sent[key] for key in ("request_id", "conversation_id", "references") if key in sent}
    return json.dumps(answer | {"created": True, "message_id": "msg_" + sent["request_id"][-16:]})


def read(now, decision, pages):
    if (reason := feedback.recheck(now, decision)) != "eligible":
        raise InvalidRequest(reason)
    item = decision.proposal
    subject = item.assignment.targets[0]
    page = pages[subject]
    field = item.assignment.id.partition(".")[0]
    fields = {"answer": page[field], "branch": page.get("branch", "none")}
    result = json.dumps({"version": 1, "kind": "finding", "subject": subject, "fields": fields})
    sent = feedback.result_request(now.goal, item, FORM, result)
    return feedback.Attempt(now.goal, now.seen, item.dump(), result, reply(sent))


def review(attempt, originals):
    """Independently compare the submitted field and source to a trusted copy."""
    item = Proposal.read(attempt.record)
    work = item.assignment
    original = originals[work.targets[0]]
    expected = {"answer": original[work.id.split(".")[0]], "branch": original.get("branch", "none")}
    sent = feedback.result_request(attempt.goal, item, FORM, attempt.result)
    result = json.loads(sent["text"])
    accepted = result["subject"] == work.targets[0] and result["fields"] == expected
    post = json.loads(attempt.receipt)["message_id"]
    verdict = feedback.review_request(item, post, sent["text"], accepted)
    return replace(attempt, review=feedback.Review("editor", accepted, reply(verdict)))


def run(pages, *, owner_update=None):
    goal, base, previous, history = GOAL, BASE, None, ()
    while True:
        now = feedback.observe(base.revision, goal, base, history, FORM, discover)
        phase, choices = feedback.tick(now, propose, previous)
        print("verified", len(now.seen.accepted), phase)
        for choice in choices:
            print(choice.proposal.assignment.id, choice.reason)
        selected = next((choice for choice in choices if choice.reason == "eligible"), None)
        if selected is None:
            return now
        attempt = review(read(now, selected, pages), pages)
        history = (*history, attempt)
        if len(history) == 1 and owner_update is not None:
            goal = owner_update
        previous = now
        base = replace(
            base,
            goal_revision=goal.revision,
            revision=base.revision + 1,
            remaining_micros=base.remaining_micros - now.goal.ceiling_micros,
        )


if __name__ == "__main__":
    branch = "msg_fedcba9876543210"
    sample = {ROOT: {"menu": "Stew", "branch": branch}, branch: {"menu": "Soup", "ingredients": "Leek"}}
    run(sample, owner_update=replace(GOAL, objective="Ingredients first", revision=2))
