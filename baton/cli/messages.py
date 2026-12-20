"""Message send, inbox read and wait commands."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from baton.agents import Agent
from baton.cli.common import db, with_role
from baton.config import Config
from baton.errors import InvalidRequest
from baton.messages import references as post_references
from baton.messages import resolution


def add_commands(commands: Any) -> None:
    message = with_role(commands.add_parser("message", help="send a message to a role or a conversation"))
    target = message.add_mutually_exclusive_group()
    target.add_argument("--to")
    target.add_argument(
        "--conversation", dest="conversation_id", help="a conversation's board; agents receive it only via --attention"
    )
    message.add_argument("--text", help="the message; omit to read it from stdin")
    message.add_argument("--job", dest="job_id", help="the job it is about")
    message.add_argument(
        "--relayed-json",
        help="words passed on from someone else: a JSON list of {source, at, text}, kept apart from --text",
    )
    message.add_argument("--reply-to", help="in a conversation: the message_id this one answers")
    message.add_argument(
        "--attention",
        help="in a conversation: comma-separated participants to ask to look; how a post reaches an agent's inbox",
    )
    message.add_argument(
        "--needs-decision",
        action="store_true",
        help="in a conversation: ask for a decision. Attention only, never an approval",
    )
    message.add_argument(
        "--resolution",
        choices=resolution.ACTIONS,
        help="in a conversation: open tracks this post as open; resolve or reopen, with --reply-to, moves that post",
    )
    message.add_argument(
        "--resolution-seen",
        metavar="MESSAGE_ID",
        help="with --resolution resolve or reopen: send only if this is still the latest step of that post. "
        "It is the message_id under the post's resolution.by, or the post's own while nothing has moved it",
    )
    message.add_argument(
        "--reference",
        action="append",
        metavar="KIND:MESSAGE_ID",
        help="in a conversation: a post this one reviews or corrects, as review:msg_... or correction:msg_.... "
        "Repeat it for several posts. Independent of --reply-to and --resolution",
    )
    message.add_argument("--request-id", help="reuse a printed request_id to retry safely")
    message.set_defaults(handler=send)

    read = with_role(commands.add_parser("read", help="read messages sent to your role"))
    read.add_argument("--after-seq", type=int, help="default: only messages not yet delivered")
    read.add_argument("--limit", type=int, default=50)
    read.set_defaults(
        handler=lambda config, args: db(
            config, lambda conn: Agent(conn, config, args.role).inbox.read(args.after_seq, args.limit)
        )
    )

    wait = with_role(commands.add_parser("wait", help="block until messages or job changes reach your role"))
    wait.add_argument("--timeout", type=float, help="seconds; default: wait indefinitely")
    wait.set_defaults(
        handler=lambda config, args: db(
            config, lambda conn: Agent(conn, config, args.role).inbox.wait(timeout_seconds=args.timeout)
        )
    )


def attention(args: argparse.Namespace) -> list[str] | None:
    """`--attention a,b` as the list the host expects, or None when it was left out."""
    return args.attention.split(",") if args.attention is not None else None


def references(args: argparse.Namespace) -> list[dict[str, str]] | None:
    """Each `--reference kind:message_id` as the entry the host expects, or None when none was given."""
    if not args.reference:
        return None
    entries = []
    for value in args.reference:
        kind, found, message_id = value.partition(":")
        if not found or kind not in post_references.KINDS or not message_id:
            raise InvalidRequest(
                f"--reference must be KIND:MESSAGE_ID with KIND one of {', '.join(post_references.KINDS)}"
            )
        entries.append({"kind": kind, "message_id": message_id})
    return entries


def message_arguments(args: argparse.Namespace) -> dict[str, Any]:
    """Normalize message input once for local and remote sends."""
    try:
        relayed = json.loads(args.relayed_json) if args.relayed_json is not None else None
    except json.JSONDecodeError:
        raise InvalidRequest("--relayed-json must be JSON: a list of {source, at, text} entries") from None
    named = references(args)
    return {
        "text": args.text if args.text is not None else sys.stdin.read(),
        "job_id": args.job_id,
        "relayed": relayed,
        "request_id": args.request_id,
        "reply_to": args.reply_to,
        "attention": attention(args),
        "needs_decision": args.needs_decision,
        # Sent only when given, so a remote host from before this argument still takes every ordinary message.
        **({"resolution": args.resolution} if args.resolution is not None else {}),
        **({"references": named} if named is not None else {}),
        **({"resolution_seen": args.resolution_seen} if args.resolution_seen is not None else {}),
    }


def send(config: Config, args: argparse.Namespace) -> dict[str, Any]:
    if args.to is None and args.conversation_id is None:
        raise InvalidRequest("name a recipient with --to or a conversation with --conversation")
    if args.to is not None:
        config.require_role(args.to)
    message_args = message_arguments(args)
    return db(
        config,
        lambda conn: Agent(conn, config, args.role).send(
            to=args.to, conversation_id=args.conversation_id, **message_args
        ),
    )
