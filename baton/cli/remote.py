"""Dispatch the commands supported by a remote Baton host."""

from __future__ import annotations

import argparse
import time
from typing import Any

from baton import remote
from baton.cli import messages
from baton.config import ConfigError
from baton.errors import InvalidRequest
from baton.messages import resolution


def dispatch(args: argparse.Namespace) -> Any:
    """Run a message, read, wait or conversation command through the host."""
    if getattr(args, "role", None):
        raise ConfigError("--as has no effect with --host: the token decides the role")
    if args.command == "doctor":
        return call(args, "whoami", {})
    if args.command == "workspace":
        return _workspace(args)
    if args.command == "job":
        return remote_job(args)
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
    return _conversation_or_refuse(command, args)


def _workspace(args: argparse.Namespace) -> Any:
    if args.config is not None:
        raise ConfigError("For a local workspace omit --host and unset BATON_HOST. For remote use omit --config.")
    if args.workspace_command != "create" or args.root is not None or args.port is not None or args.swarm:
        raise ConfigError("With --host use workspace create NAME. Listing, --root, --port and --swarm are local.")
    return call(args, "create_workspace", {"workspace": args.name})


def _conversation_or_refuse(command: str, args: argparse.Namespace) -> Any:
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
        f"`baton {command}` runs on the host only; with --host use doctor, workspace create, job list/show, "
        "message, read, wait, "
        "conversation new, conversation list, conversation topic, conversation history, "
        "conversation open-posts, conversation references, conversation context or secretary summaries"
    )


def remote_job(args: argparse.Namespace) -> Any:
    if args.job_command == "list":
        result = call(args, "list_jobs", {"state": args.state, "waiting_on": args.waiting_on})
        return result["jobs"] if isinstance(result, dict) else result
    if args.job_command == "show":
        return call(args, "get_job", {"job_id": args.job_id})
    tool = {"create": "create_job", "move": "move_job", "events": "read_job_events"}[args.job_command]
    raise ConfigError(f"Remote job commands support list and show. Use the {tool} MCP tool for this operation.")


# What the user is told when a send left and nothing settles it. Fixed words, with nothing the host or the
# transport said in them.
INSPECT = (
    "The message may already be stored, and it was not sent again. Before you send it again, look for it in the "
    "conversation's history, or ask the recipient of a direct message. If you gave a --request-id, repeating the "
    "same command with it stores no second message. Without one, a repeat can"
)
LOST = f"the host's reply to this send was lost. {INSPECT}"
UNPROVEN = f"the host's reply does not prove whether it stored this message as sent. {INSPECT}"
PLAIN_ERROR = f"the host answered with an error in words, not shown here since they can quote the message. {INSPECT}"
# Every refusal a role's send can get, with the reason shown for it. A host's own detail can quote the message or
# the token, so only a detail in SAFE_DETAILS is shown as the host gave it.
REFUSED = {
    "invalid_request": (
        "an argument does not fit this message or thread. Check each ID, --attention, --relayed-json, "
        "--request-id and the length of the text, and read a tracked post again for its latest step"
    ),
    "idempotency_conflict": "this --request-id was already used for a different message",
    "request_too_old": "this --request-id is too old. Look for the first message before you send a new one",
    "forbidden": "this token's role may not send it",
    "forbidden_field": "the author is always the token's role and cannot be named",
    "conversations_disabled": "conversations are switched off on this host",
    "unknown_conversation": "the host has no such conversation",
    "not_a_participant": "the sender or a role in --attention is not in this conversation",
    "conversation_rate_limited": "this conversation is at its hourly limit. Send it again later",
    "unknown_message": "the host has no such message that this role can read",
    "unknown_role": "the host has no role with a name given in --to or --attention",
    "unknown_job": "the host has no job with the ID given in --job",
    "insufficient_scope": "this token may not write",
    "limit_exceeded": "a posting limit was reached",
    "rate_limited": "this role has made too many calls. Send it again later",
}
SAFE_DETAILS = frozenset({resolution.STALE})


def send_message(args: argparse.Namespace, arguments: dict[str, Any]) -> Any:
    """Send once, and return the host's receipt only when it proves this exact message and its requested effects.

    A host from before `resolution` or `references` would drop the argument and store an ordinary post, and
    one from before `resolution_seen` would take the step whatever the post's latest step is. So an explicit
    action, condition or link goes only to a host that advertises it.

    The whole reply is judged by the rules a swarm seat's bridge uses, in `baton.send_proof`. A refusal
    keeps the host's code. Anything else that is no proof is an error that says the message may be stored.
    Every detail is fixed words, so no error repeats the message or the token back from the host.
    """
    from baton import send_proof

    needs = tuple(name for name in ("resolution", "references", "resolution_seen") if arguments.get(name) is not None)
    reply = remote.call_once(args.host, remote.token(), "send_message", arguments, needs=needs)
    if reply is None:
        raise remote.RemoteRefusal("send_unconfirmed", LOST)
    answer, is_error = send_proof.answer_of(reply), bool(reply.is_error)
    direct = arguments.get("conversation_id") is None
    found = send_proof.verdict(answer, is_error, arguments, direct=direct, refusals=frozenset(REFUSED))
    if found["status"] == "refused":
        code, detail = found["refusal"], answer.get("detail")
        reason = f"the host refused this message and stored nothing, because {REFUSED[code]}"
        raise remote.RemoteRefusal(code, detail if detail in SAFE_DETAILS else reason)
    if found["status"] != "unknown":
        return answer
    missed = send_proof.unrecorded(answer, is_error, arguments)
    if missed is not None:
        effect, stored = missed
        named = "resolution and resolution_seen" if effect == "resolution" and "resolution_seen" in needs else effect
        raise remote.RemoteRefusal(
            f"{effect}_not_recorded",
            f"the host stored {stored}, but its receipt does not prove the {named} sent. Read that post and "
            "the thread before you send anything again",
        )
    if send_proof.plain_error(reply):
        raise remote.RemoteRefusal("tool_error", PLAIN_ERROR)
    raise remote.RemoteRefusal("send_unconfirmed", UNPROVEN)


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
