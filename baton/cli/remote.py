"""Dispatch the commands supported by a remote Baton host."""

from __future__ import annotations

import argparse
import time
from typing import Any

from baton import remote
from baton.cli import messages
from baton.config import ConfigError
from baton.errors import InvalidRequest


def dispatch(args: argparse.Namespace) -> Any:
    """Run a message, read, wait or conversation command through the host."""
    if getattr(args, "role", None):
        raise ConfigError("--as has no effect with --host: the token decides the role")
    command = " ".join(
        filter(
            None,
            [args.command, getattr(args, "conversation_command", None), getattr(args, "secretary_command", None)],
        )
    )
    if command == "secretary summaries":
        if getattr(args, "policy", None) is not None:
            raise ConfigError("--policy is host-local and cannot be used with --host")
        return call(args, "read_secretary_summaries", {"after": args.after, "limit": args.limit})
    if command == "message":
        if (args.to is None) == (args.conversation_id is None):
            raise InvalidRequest("name a recipient with --to or a conversation with --conversation")
        arguments = {**messages.message_arguments(args), "to": args.to, "conversation_id": args.conversation_id}
        return send_message(args, arguments)
    if command == "read":
        return call(args, "read_messages", {"after_seq": args.after_seq, "limit": args.limit})
    if command == "wait":
        return wait(args)
    if command == "conversation new":
        return call(
            args,
            "create_conversation",
            {
                "title": args.title,
                "participants": args.participants.split(","),
                "topic": args.topic,
                "request_id": args.request_id,
            },
        )
    if command == "conversation list":
        return conversation_list_result(call(args, "list_conversations", {"topic": args.topic}))
    if command == "conversation topic":
        return call(
            args, "set_topic", {"conversation_id": args.conversation_id, "topic": None if args.clear else args.topic}
        )
    if command in {
        "conversation history",
        "conversation context",
        "conversation open-posts",
        "conversation references",
    }:
        return read_conversation(args)
    raise ConfigError(
        f"`baton {command}` runs on the host only; with --host use message, read, wait, "
        "conversation new, conversation list, conversation topic, conversation history, "
        "conversation open-posts, conversation references, conversation context or secretary summaries"
    )


def send_message(args: argparse.Namespace, arguments: dict[str, Any]) -> Any:
    """Send, and for `--resolution`, `--resolution-seen` or `--reference` make sure the host took it with the post.

    A host from before `resolution` or `references` would drop the argument and store an ordinary post, and
    one from before `resolution_seen` would take the step whatever the post's latest step is. So an explicit
    action, condition or link goes only to a host that advertises it, and a receipt that does not repeat it is
    an error.
    """
    action, named, seen = (arguments.get(name) for name in ("resolution", "references", "resolution_seen"))
    needs = tuple(name for name in ("resolution", "references", "resolution_seen") if arguments.get(name) is not None)
    if not needs:
        return call(args, "send_message", arguments)
    sent = remote.call(args.host, remote.token(), "send_message", arguments, needs=needs)
    receipt = sent if isinstance(sent, dict) else {}
    stored = receipt.get("message_id") or "the post"
    recorded = receipt.get("resolution")
    if action is not None and (not isinstance(recorded, dict) or recorded.get("action") != action):
        raise remote.RemoteRefusal(
            "resolution_not_recorded",
            f"the host's receipt does not record resolution={action}. It may have stored {stored} "
            "as an ordinary post. Read the thread before retrying",
        )
    if seen is not None and (not isinstance(recorded, dict) or recorded.get("seen") != seen):
        raise remote.RemoteRefusal(
            "resolution_not_recorded",
            f"the host's receipt does not record the resolution_seen sent. It may have stored {stored} "
            "without the condition. Read the thread before retrying",
        )
    if named is not None and receipt.get("references") != named:
        raise remote.RemoteRefusal(
            "references_not_recorded",
            f"the host's receipt does not record the references sent. It may have stored {stored} "
            "without them. Read the thread before retrying",
        )
    return sent


def read_conversation(args: argparse.Namespace) -> Any:
    if args.conversation_command == "references":
        return call(
            args,
            "list_references",
            {"message_id": args.message_id, "limit": args.limit, "after_seq": args.after_seq},
        )
    if args.conversation_command == "open-posts":
        cursor = {"cursor": {"at": args.before[0], "message_id": args.before[1]}} if args.before else {}
        listing = {"conversation_id": args.conversation_id, "limit": args.limit, **cursor}
        if args.order == "opened":  # left out, so a host from before `order` keeps answering the default list
            return call(args, "list_open_posts", listing)
        # Such a host would drop the argument and answer in the default order, so it is not asked.
        listing["order"] = args.order
        return remote.call(args.host, remote.token(), "list_open_posts", listing, needs=("order",))
    arguments = {"conversation_id": args.conversation_id, "after_seq": args.after_seq, "limit": args.limit}
    if args.conversation_command == "context":
        arguments |= {"producer": args.producer, "through_seq": args.through_seq}
    elif args.through_seq is not None:  # an older host without the argument keeps answering plain history
        arguments["through_seq"] = args.through_seq
    return call(args, f"read_{args.conversation_command}", arguments)


def wait(args: argparse.Namespace) -> Any:
    """Wait in rounds the host allows, until something arrives or `--timeout` passes."""
    from baton.app import MAX_WAIT_SECONDS

    deadline = None if args.timeout is None else time.monotonic() + max(0.0, args.timeout)
    while True:
        left = MAX_WAIT_SECONDS if deadline is None else max(0.0, min(MAX_WAIT_SECONDS, deadline - time.monotonic()))
        taken = call(args, "wait", {"timeout_seconds": left})
        if taken["events"] or (deadline is not None and time.monotonic() >= deadline):
            return taken


def call(args: argparse.Namespace, tool: str, arguments: dict[str, Any]) -> Any:
    return remote.call(args.host, remote.token(), tool, arguments)


def conversation_list_result(result: Any) -> Any:
    """Keep the CLI's bare-list output across hosts with either list response shape."""
    if isinstance(result, dict) and isinstance(result.get("conversations"), list):
        return result["conversations"]
    return result
