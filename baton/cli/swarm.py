"""Launch a swarm through a host, inspect the local seat queue or a saved run, or ask a host about a saved run."""

from __future__ import annotations

import argparse
import signal
import threading
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

from baton import remote
from baton.config import ConfigError
from baton.errors import InvalidRequest, SwarmIncomplete, SwarmUnreconciled, SwarmUnrecorded


def add_commands(commands: Any) -> None:
    swarm = commands.add_parser("swarm", help="ephemeral agents on one workspace").add_subparsers(
        dest="swarm_command", required=True
    )
    status_parser = swarm.add_parser(
        "status", help="show local swarm capacity and waiting seats by workspace, and optionally a saved run's seats"
    )
    status_parser.add_argument(
        "record", nargs="?", help="the directory given to --record, for a compact account of each seat beside the queue"
    )
    inspect_parser = swarm.add_parser("inspect", help="read a run saved by launch --record, locally and read-only")
    inspect_parser.add_argument("record", help="the directory given to --record")
    reconcile_parser = swarm.add_parser(
        "reconcile", help="ask the host whether the sends a saved run left unknown were stored; read-only, needs --host"
    )
    reconcile_parser.add_argument("record", help="the directory given to --record")
    reconcile_parser.add_argument(
        "--offset",
        type=_offset,
        default=0,
        help="skip this many of the run's unknown sends: the next_offset of the page before (default: 0)",
    )
    launch_parser = swarm.add_parser(
        "launch",
        help="give each of several guest agents the same goal on the host's workspace, and optionally its own "
        "assignment under it; needs --host",
    )
    launch_parser.add_argument("--workspace", required=True, help="the workspace the host must be serving")
    launch_parser.add_argument("--provider", required=True, help="the model client to run, such as codex")
    launch_parser.add_argument("--model", required=True)
    seats = launch_parser.add_mutually_exclusive_group(required=True)
    seats.add_argument("--agents", type=int, help="how many seats to run, 1 to 100")
    seats.add_argument(
        "--assignments",
        action="append",  # so a second one is seen and refused, where argparse would keep the last
        metavar="FILE",
        help="a local JSON file that names the workspace and gives each seat its own assignment under the goal",
    )
    launch_parser.add_argument(
        "--goal", help="the goal every seat is given, for this run only (default: the workspace's swarm_goal)"
    )
    launch_parser.add_argument("--concurrency", type=int, help="seats running at once, 1 to 8 (default: up to 4)")
    launch_parser.add_argument("--timeout", type=float, help="seconds one seat may run (default: 900)")
    launch_parser.add_argument(
        "--record", help="a new private directory, by absolute path, where this run's durable receipts are saved"
    )


def _offset(value: str) -> int:
    """A page offset from the command line: plain digits only, so it is refused before anything is read."""
    if not (value.isascii() and value.isdigit()):
        raise argparse.ArgumentTypeError("a whole number, 0 or more")
    return int(value)


def status(args: argparse.Namespace) -> Any:
    """The local queue as before, or with a record the queue and that saved run's seats, each under its own key."""
    from baton.swarm.queue import snapshot

    if args.record is None:
        return snapshot()
    from baton.swarm.receipts import summary

    return {"queue": snapshot(), "record": summary(args.record)}


def inspect(args: argparse.Namespace) -> Any:
    from baton.swarm.receipts import inspect

    return inspect(args.record)


# Commands that read this machine only. They run before any host, token, config or database is looked at.
LOCAL = {"status": status, "inspect": inspect}


def launch(args: argparse.Namespace) -> dict[str, Any]:
    """Run the swarm through `--host` as the guest login in the token; stop its seats on an interrupt."""
    from baton.swarm import launcher  # the MCP client is slow to import for other commands

    if args.assignments is not None and len(args.assignments) != 1:
        raise InvalidRequest("give --assignments once")
    [assignments] = args.assignments or [None]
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
            assignments=assignments,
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


def reconcile(args: argparse.Namespace) -> dict[str, Any]:
    """Ask `--host` about a saved run's unknown sends, as the persistent role in the token. Nothing is sent again.

    The token is read once, and only when there is a send to ask about, so a page with none contacts nothing.
    A token that cannot be read ends the page as a failed call does, and its error text is not printed.

    One MCP session serves the page. It lists the host's tools once and refuses a host without the tool and
    every argument before anything is asked. Each lookup is its own authorized call with its own strictly
    read answer, and any failure ends the page.
    """
    from baton.swarm import recovery

    @asynccontextmanager
    async def connect() -> AsyncGenerator[Any]:
        try:
            bearer = remote.token()
        # A blank command, one the shell rules cannot split and output that is not text are unreadable too.
        except (ConfigError, ValueError, IndexError):
            raise recovery.NoCredential from None
        async with remote.session(args.host, bearer, recovery.TOOL, needs=recovery.ASKED) as send:

            async def ask(asked: dict[str, str]) -> Any:
                return recovery.whole(await send(asked))

            yield ask

    report = recovery.reconcile(args.record, connect, args.offset)
    if report["host"]["failure"] is not None:
        raise SwarmUnreconciled(report)
    return report


# Commands that act through `--host`.
HOSTED = {"launch": launch, "reconcile": reconcile}
