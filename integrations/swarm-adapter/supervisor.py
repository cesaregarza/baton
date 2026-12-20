"""A small supervisor that runs an assigned swarm launch through a launch adapter.

    export BATON_HOST=https://baton.example.test
    export BATON_TOKEN=...   # the workspace's guest login
    python integrations/swarm-adapter/supervisor.py restaurants gpt-6-luna tasks.json conv_0123456789abcdef \
      "$HOME/.local/state/baton-runs/2026-12-20-replies"

Every seat may read threads. A seat whose assignment has targets may also read those exact posts by ID and
post, but only in the one conversation named here and only as a reply to one of its own targets. A seat
without targets gets no `send_message` and no read by ID at all. Each lifecycle event is printed on stderr
as one line of JSON, and the launch's receipts are printed on stdout at the end.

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

# A name for this version of the rules below. Change it whenever the rules change.
REVISION = "reply-only-1"
READING = ("whoami", "list_conversations", "read_history")
BY_TARGET = ("get_message", "list_references")  # offered only with the exact posts they may name


class ReplyOnly(LaunchAdapter):
    """Seats that read freely and post only replies to their own targets in one conversation."""

    def __init__(self, conversation: str) -> None:
        self.conversation = conversation

    def seat(self, plan: SeatPlan) -> Seat:
        targets = plan.assignment.targets
        if not targets:
            return Seat(brief="Read only. You have no way to post in this run.", policy=Policy(REVISION, tools=READING))
        policy = Policy(
            REVISION,
            tools=(*READING, *BY_TARGET, "send_message"),
            send_fields=("reply_to",),
            conversation=self.conversation,
            parents=targets,
            messages=targets,
        )
        return Seat(brief="Post your finding once, as a reply to one of your targets.", policy=policy)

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
