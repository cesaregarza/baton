"""Host-local model secretary: decide, inspect, acknowledge, and read."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from baton.config import Config, ConfigError
from baton.config.secretary import READ_BYTES, READ_DEFAULT_BYTES, READ_DEFAULT_LIMIT, READ_MAX_LIMIT


def add_decide_arguments(parser: argparse.ArgumentParser) -> None:
    """decide's own options, shared by `baton secretary decide` and `python -m baton.secretary_decide`."""
    parser.add_argument(
        "--budget-seconds", type=float, required=True, help="maximum time for inbox triage and summary generation"
    )
    parser.add_argument("--since", type=int, help="the covered_through of the last delivered brief (with --floor)")
    parser.add_argument("--floor", type=int, help="the activation position: nothing at or before it wakes")
    parser.add_argument("--trigger", help="the wake decided for: message:SEQ, job:JOB_ID:SEQ or conversation")
    parser.add_argument("--hourly", action="store_true", help="digest everything since --since for the hourly turn")


def add_read_arguments(parser: argparse.ArgumentParser) -> None:
    """read's own options, shared by `baton secretary read` and `python -m baton.secretary_read`."""
    parser.add_argument(
        "--after", type=int, help="list what was delivered to the principal, and its context, after this event position"
    )
    parser.add_argument("--ids", help="comma-separated message ids to read instead")
    parser.add_argument(
        "--limit",
        type=int,
        default=READ_DEFAULT_LIMIT,
        help=f"at most this many events or messages (1-{READ_MAX_LIMIT})",
    )
    parser.add_argument(
        "--max-bytes",
        type=int,
        default=READ_DEFAULT_BYTES,
        help=f"at most this many bytes of them, at least one ({READ_BYTES[0]}-{READ_BYTES[1]})",
    )


def add_commands(commands: Any) -> None:
    group = commands.add_parser("secretary", help="experimental inbox triage and summary delivery")
    group.add_argument("--state", type=Path, help="private SQLite state file (not required for read or summaries)")
    group.add_argument("--policy", type=Path, help="versioned secretary model policy")
    actions = group.add_subparsers(dest="secretary_command", required=True)
    show = actions.add_parser("show", help="inspect saved assessments whose sources remain visible")
    show.add_argument("--source", dest="source_key")
    show.set_defaults(handler=lambda config, args: run(config, args, "show"))
    summaries = actions.add_parser("summaries", help="page archived deliverable summaries for this principal")
    summaries.add_argument("--after", type=int, default=0, help="resume after this archive cursor")
    summaries.add_argument("--limit", type=int, default=50, help="page size from 1 to 100")
    summaries.set_defaults(handler=lambda config, args: run(config, args, "summaries"))
    acknowledge = actions.add_parser("acknowledge", help="record successful delivery of a saved summary")
    acknowledge.add_argument("decision_id")
    acknowledge.set_defaults(handler=lambda config, args: run(config, args, "acknowledge"))

    decide = actions.add_parser("decide", help="decide wake, hold or keep for one wake, or digest for the hour")
    add_decide_arguments(decide)
    decide.set_defaults(handler=lambda config, args: run(config, args, "decide"))
    read = actions.add_parser("read", help="what the principal was delivered, text included: the thread's read")
    add_read_arguments(read)
    read.set_defaults(handler=lambda config, args: run(config, args, "read"))


def run(config: Config, args: argparse.Namespace, action: str) -> dict[str, Any]:
    from baton.experiments import secretary

    if args.policy is None:
        raise ConfigError("the following arguments are required: --policy")

    if action == "acknowledge":
        import asyncio

        service = secretary.Secretary(config, args.state, args.policy)
        return {"since": asyncio.run(service.acknowledge(args.decision_id))}
    if action == "read":
        from baton.experiments.secretary.inbox import read as secretary_read

        return secretary_read.read(config, args.policy, **secretary_read.options(args))
    if action == "summaries":
        from baton.config.secretary import load_policy
        from baton.experiments.secretary.attention.archive import SummaryArchive

        policy = load_policy(config, args.policy)
        return SummaryArchive(config).page_for_host(policy.principal, after=args.after, limit=args.limit)
    if action == "decide":
        from baton.experiments.secretary.attention import decide as secretary_decide

        return secretary_decide.decide(config, args.state, args.policy, **secretary_decide.options(args))
    return secretary.show(config, args.state, args.policy, source_key=args.source_key)
