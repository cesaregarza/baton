"""A small supervisor that runs an assigned swarm launch through a launch adapter.

    export BATON_HOST=https://baton.example.test
    export BATON_TOKEN=...   # the workspace's guest login
    python integrations/swarm-adapter/supervisor.py example-workspace example-model tasks.json \
      conv_0123456789abcdef "$HOME/.local/state/baton-runs/example-replies"

A seat whose assignment names exact targets gets no broad read at all. It may read those posts by ID, list
their reviews, and post only in the one conversation named here, only as a reply to one of its own targets.
A seat without targets may browse threads and has no way to post. Each lifecycle event is printed on stderr
as one line of JSON, and the launch's receipts are printed on stdout at the end.

Two numbers are kept apart here. `INTERFACE` is the revision of Baton's adapter interface this file was
written for. `RULES` is this file's own name for its policy, which Baton saves and never interprets.

The bridge holds a seat to the tools, argument names and exact IDs in its policy. It does not read what the
seat writes. The text of a post is still yours to check. The receipts printed here hold no message ID, so
find each stored post with `baton swarm inspect RECORD_DIR`, and ask about an `unknown` send with
`baton swarm reconcile RECORD_DIR`.

`docs/swarm-adapters.md` explains each part. Copy this file and change `ReplyOnly` to suit your own rules.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any

from baton import remote
from baton.swarm import launcher
from baton.swarm.adapter import LaunchAdapter, Seat, SeatPlan
from baton.swarm.policy import Policy

# The revision of `baton.swarm.adapter` this file was written for. It is pinned, not copied from Baton, so a
# Baton whose interface has moved on refuses this adapter instead of running it under other rules.
INTERFACE = 1
# This file's own name for the rules below, saved as each seat's `policy_revision`. Change it with the rules.
RULES = "reply-only-2"
# Reads held to exact posts. Offered only together with the `messages` those posts are. `list_references`
# also tells a seat which other posts review or correct a target, by ID, kind, author and time. Drop it from
# this list if your seats should not learn that. No seat here is offered `list_open_posts`.
BY_TARGET = ("get_message", "list_references")
# Reads no policy can hold to exact posts. Only a seat with no exact targets is offered them.
BROAD = ("list_conversations", "read_history")


class ReplyOnly(LaunchAdapter):
    """Seats that read and reply to their own exact targets, or browse without posting when they have none."""

    interface = INTERFACE

    def __init__(self, conversation: str) -> None:
        self.conversation = conversation

    def seat(self, plan: SeatPlan) -> Seat:
        targets = plan.assignment.targets
        if not targets:
            browse = Policy(RULES, tools=("whoami", *BROAD))
            return Seat(brief="Read only. You have no way to post in this run.", policy=browse)
        # Every field here is enforced by the seat's bridge. What the seat writes in `text` is not.
        exact = Policy(
            RULES,
            tools=("whoami", *BY_TARGET, "send_message"),  # no broad read: the targets are all it may read
            send_fields=("reply_to",),  # beside `conversation_id` and `text`, the only argument of a send
            conversation=self.conversation,  # the only conversation a send goes to
            parents=targets,  # the only posts a send may reply to
            messages=targets,  # the only posts `get_message` and `list_references` may name
        )
        return Seat(brief="Read your targets by ID. Post your finding once, as a reply to one of them.", policy=exact)

    def observe(self, event: dict[str, Any]) -> None:
        print(json.dumps(event), file=sys.stderr, flush=True)


def main(argv: list[str]) -> int:
    if len(argv) != 5:
        print("usage: supervisor.py WORKSPACE MODEL ASSIGNMENTS_FILE CONVERSATION_ID RECORD_DIR", file=sys.stderr)
        return 2
    workspace, model, assignments, conversation, record = argv
    report = launcher.launch(
        os.environ[remote.HOST_ENV],
        remote.token(),
        workspace=workspace,
        provider="codex",
        model=model,
        assignments=assignments,
        record=record,
        adapter=ReplyOnly(conversation),
    )
    print(json.dumps(report, indent=2))
    return 0 if report["completed"] == report["requested"] and report["lifecycle"]["delivered"] else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
