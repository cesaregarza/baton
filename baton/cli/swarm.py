"""Launch a swarm through a host, or inspect the local seat queue or a saved run."""

from __future__ import annotations

import argparse
import signal
import threading
from typing import Any

from baton import remote
from baton.errors import SwarmIncomplete, SwarmUnrecorded


def add_commands(commands: Any) -> None:
    swarm = commands.add_parser("swarm", help="ephemeral agents on one workspace").add_subparsers(
        dest="swarm_command", required=True
    )
    swarm.add_parser("status", help="show local swarm capacity and waiting seats by workspace")
    inspect_parser = swarm.add_parser("inspect", help="read a run saved by launch --record, locally and read-only")
    inspect_parser.add_argument("record", help="the directory given to --record")
    launch_parser = swarm.add_parser(
        "launch", help="give each of several guest agents the same goal on the host's workspace; needs --host"
    )
    launch_parser.add_argument("--workspace", required=True, help="the workspace the host must be serving")
    launch_parser.add_argument("--provider", required=True, help="the model client to run, such as codex")
    launch_parser.add_argument("--model", required=True)
    launch_parser.add_argument("--agents", type=int, required=True, help="how many seats to run, 1 to 100")
    launch_parser.add_argument(
        "--goal", help="the goal every seat is given, for this run only (default: the workspace's swarm_goal)"
    )
    launch_parser.add_argument("--concurrency", type=int, help="seats running at once, 1 to 8 (default: up to 4)")
    launch_parser.add_argument("--timeout", type=float, help="seconds one seat may run (default: 900)")
    launch_parser.add_argument(
        "--record", help="a new private directory, by absolute path, where this run's durable receipts are saved"
    )


def status(args: argparse.Namespace) -> Any:
    from baton.swarm.queue import snapshot

    return snapshot()


def inspect(args: argparse.Namespace) -> Any:
    from baton.swarm.receipts import inspect

    return inspect(args.record)


# Commands that read this machine only. They run before any host, token, config or database is looked at.
LOCAL = {"status": status, "inspect": inspect}


def launch(args: argparse.Namespace) -> dict[str, Any]:
    """Run the swarm through `--host` as the guest login in the token; stop its seats on an interrupt."""
    from baton.swarm import launcher  # the MCP client is slow to import for other commands

    stop = threading.Event()
    previous = {number: signal.signal(number, lambda *_: stop.set()) for number in (signal.SIGINT, signal.SIGTERM)}
    try:
        report = launcher.launch(
            args.host,
            remote.token(),
            workspace=args.workspace,
            provider=args.provider,
            model=args.model,
            agents=args.agents,
            goal=args.goal,
            concurrency=args.concurrency,
            timeout=launcher.DEFAULT_TIMEOUT if args.timeout is None else args.timeout,
            stop=stop,
            record=args.record,
        )
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
    if report["completed"] != report["requested"]:
        raise SwarmIncomplete(report)
    if not report.get("record", {"saved": True})["saved"]:
        raise SwarmUnrecorded(report)
    return report
