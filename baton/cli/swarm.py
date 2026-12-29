"""Launch a swarm through a host, inspect the local seat queue or a saved run, or ask a host about a saved run."""

from __future__ import annotations

import argparse
import json
import signal
import threading
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from typing import Any

from baton import remote
from baton.config import ConfigError
from baton.errors import InvalidRequest, SwarmIncomplete, SwarmUncollected, SwarmUnreconciled, SwarmUnrecorded


class Once(argparse.Action):
    """An option given at most once, under any of its names. Every swarm option is this or `append`.

    A repeat is refused even when the values agree. No error repeats a value, whether the option was given
    twice or its value cannot be converted.
    """

    def __init__(self, *args: Any, type: Callable[[str], Any] | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.convert = type  # argparse would convert, and quote a bad value, before it calls the action

    def __call__(
        self, parser: argparse.ArgumentParser, namespace: argparse.Namespace, values: Any, option_string: Any = None
    ) -> None:
        given = getattr(namespace, "given", [])  # kept with the parsed values, so each parse starts afresh
        if self.dest in given:
            raise argparse.ArgumentError(self, "give it once")
        namespace.given = [*given, self.dest]
        if self.nargs == 0:
            values = self.const
        elif self.convert is not None:
            try:
                values = self.convert(values)
            except argparse.ArgumentTypeError as error:
                raise argparse.ArgumentError(self, str(error)) from None
            except ValueError:
                kind = getattr(self.convert, "__name__", "another type")
                raise argparse.ArgumentError(self, f"expected {kind}") from None
        setattr(namespace, self.dest, values)


def add_commands(commands: Any) -> None:
    swarm = commands.add_parser("swarm", help="launch agents, compare workers and inspect progress").add_subparsers(
        dest="swarm_command", required=True
    )
    rehearsal = swarm.add_parser("rehearse", help="run two scripted workers on a disposable local host")
    rehearsal.add_argument("--record", required=True, action=Once, help="absolute path for a new private run directory")
    compare_commands = swarm.add_parser("compare", help="compare workers offline, without a host").add_subparsers(
        dest="operation", required=True
    )
    for operation in ("preview", "launch", "resume", "report"):
        command = compare_commands.add_parser(operation, allow_abbrev=False)
        if operation != "report":
            command.add_argument("--spec", action=Once, required=True, help="comparison JSON, scripted clients only")
        if operation != "preview":
            command.add_argument("--record", action=Once, required=True, help="private comparison directory")
        command.add_argument("--reference", action=Once, help="optional answer key to pin before the first start")
    status_parser = swarm.add_parser(
        "status", help="show local swarm capacity and waiting seats by workspace, and optionally a saved run's seats"
    )
    status_parser.add_argument(
        "record", nargs="?", help="the directory given to --record, for a compact account of each seat beside the queue"
    )
    inspect_parser = swarm.add_parser("inspect", help="read a run saved by launch --record, locally and read-only")
    inspect_parser.add_argument("record", help="the directory given to --record")
    viewer = swarm.add_parser(
        "dashboard",
        allow_abbrev=False,
        help="view local swarm progress, failures and A/B comparisons",
        description="Read saved records on loopback, without contacting a host or starting workers.",
    )
    viewer.add_argument("record", nargs="?", help="private directory from swarm launch --record")
    viewer.add_argument("--comparison", action=Once, help="private directory from swarm compare launch --record")
    viewer.add_argument("--reference", action=Once, help="pinned reference JSON for a scripted comparison")
    viewer.add_argument("--demo", action=Once, nargs=0, const=True, help="show the built-in synthetic example only")
    viewer.add_argument("--json", action=Once, nargs=0, const=True, help="print one snapshot without starting a server")
    viewer.add_argument("--port", action=Once, type=_offset, help="loopback port (default: an available port)")
    reconcile_parser = swarm.add_parser(
        "reconcile", help="ask the host whether the sends a saved run left unknown were stored; read-only, needs --host"
    )
    reconcile_parser.add_argument("record", help="the directory given to --record")
    reconcile_parser.add_argument(
        "--offset",
        action=Once,
        type=_offset,
        default=0,
        help="skip this many of the run's unknown sends: the next_offset of the page before (default: 0)",
    )
    collect_parser = swarm.add_parser(
        "collect",
        help="credit the visible posts of one fixed stretch of a thread to a saved run's seats; read-only, "
        "needs --host",
    )
    collect_parser.add_argument("record", help="the directory given to --record")
    collect_parser.add_argument(
        "--workspace", action=Once, required=True, help="the workspace of the run and of the host"
    )
    collect_parser.add_argument("--conversation", action=Once, required=True, help="the thread's conv_ ID")
    collect_parser.add_argument(
        "--anchor-seq", action=Once, type=_offset, required=True, help="the seq of a post from before"
    )
    collect_parser.add_argument(
        "--anchor-id", action=Once, required=True, help="that post's msg_ ID, checked against the host"
    )
    collect_parser.add_argument(
        "--through-seq", action=Once, type=_offset, required=True, help="the fixed last seq to read"
    )
    collect_parser.add_argument(
        "--after-seq", action=Once, type=_offset, help="the next_after_seq of the page before (default: the anchor)"
    )
    collect_parser.add_argument(
        "--limit", action=Once, type=_offset, help="posts to read on this page, 1 to 100 (default: 100)"
    )
    launch_parser = swarm.add_parser(
        "launch",
        help="give each of several guest agents the same goal on the host's workspace, and optionally its own "
        "assignment under it; needs --host",
    )
    launch_parser.add_argument("--workspace", action=Once, required=True, help="the workspace the host must be serving")
    launch_parser.add_argument("--provider", action=Once, required=True, help="the model client to run, such as codex")
    launch_parser.add_argument("--model", action=Once, required=True)
    launch_parser.add_argument(
        "--profile", action=Once, help="confirm the guest launcher's workspace profile (needs --record)"
    )
    launch_parser.add_argument(
        "--dry-run",
        action=Once,
        nargs=0,
        const=True,
        help="check the plan and host without claiming aliases, starting workers or recording",
    )
    launch_parser.add_argument(
        "--rollout",
        action=Once,
        metavar="FILE",
        help="randomly assign a candidate to a percentage of seats, from a local JSON file (needs --record)",
    )
    seats = launch_parser.add_mutually_exclusive_group(required=True)
    seats.add_argument("--agents", action=Once, type=int, help="how many seats to run, 1 to 100")
    seats.add_argument(
        "--assignments",
        action="append",  # `launch` refuses a second one itself, as a JSON error
        metavar="FILE",
        help="a local JSON file that names the workspace and gives each seat its own assignment under the goal",
    )
    launch_parser.add_argument(
        "--goal",
        action=Once,
        help="the goal every seat is given, for this run only (default: the workspace's swarm_goal)",
    )
    launch_parser.add_argument(
        "--concurrency", action=Once, type=int, help="seats running at once, 1 to 8 (default: up to 4)"
    )
    launch_parser.add_argument("--timeout", action=Once, type=float, help="seconds one seat may run (default: 900)")
    launch_parser.add_argument(
        "--record",
        action=Once,
        help="a new private directory, by absolute path, where this run's durable receipts are saved",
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


def compare(args: argparse.Namespace) -> dict[str, Any]:
    from baton.cli.comparison import execute

    return execute(args)


def dashboard(args: argparse.Namespace) -> dict[str, Any]:
    from baton.cli.comparison import read_report
    from baton.swarm.dashboard import demo, snapshot

    selected = args.record is not None or args.comparison is not None
    if args.demo and selected:
        raise ConfigError("--demo cannot be combined with private records")
    if not (args.demo or selected):
        raise ConfigError("supply a launch record, --comparison or --demo")
    if args.reference is not None and args.comparison is None:
        raise ConfigError("--reference requires --comparison")
    if args.port is not None and (args.json or not 1 <= args.port <= 65535):
        raise ConfigError("use --port 1 to 65535 only when serving the dashboard")

    def read() -> dict[str, Any]:
        if args.demo:
            return demo()
        trial = read_report(args.comparison, args.reference) if args.comparison is not None else None
        return snapshot(args.record, trial)

    if args.json:
        return read()
    from baton.swarm.dashboard.server import serve

    serve(read, args.port or 0)
    return {"status": "stopped"}


def rehearse(args: argparse.Namespace) -> dict[str, Any]:
    from baton.cli.rehearsal import run

    return run(args.record)


# These never use the configured host or its token.
LOCAL = {"status": status, "inspect": inspect, "compare": compare, "dashboard": dashboard, "rehearse": rehearse}


def _rollout(path: str | None) -> dict[str, Any] | None:
    if path is None:
        return None
    from baton.swarm.assignments import read_file
    from baton.swarm.receipts import unique_keys

    try:
        value = json.loads(read_file(path, "--rollout").decode("utf-8"), object_pairs_hook=unique_keys)
    except (ValueError, RecursionError):
        value = None
    if not isinstance(value, dict):
        raise InvalidRequest("--rollout must hold one JSON object in UTF-8 with no key given twice")
    return value


def launch(args: argparse.Namespace) -> dict[str, Any]:
    """Run the swarm through `--host` as the guest login in the token; stop its seats on an interrupt."""
    from baton.swarm import launcher  # the MCP client is slow to import for other commands

    if args.assignments is not None and len(args.assignments) != 1:
        raise InvalidRequest("give --assignments once")
    [assignments] = args.assignments or [None]
    rollout = _rollout(args.rollout)
    if args.dry_run:
        return launcher.preview(
            args.host,
            remote.token(),
            workspace=args.workspace,
            provider=args.provider,
            model=args.model,
            profile=args.profile,
            agents=args.agents,
            assignments=assignments,
            goal=args.goal,
            concurrency=args.concurrency,
            timeout=launcher.DEFAULT_TIMEOUT if args.timeout is None else args.timeout,
            record=args.record,
            rollout=rollout,
        )
    stop = threading.Event()
    previous = {number: signal.signal(number, lambda *_: stop.set()) for number in (signal.SIGINT, signal.SIGTERM)}
    try:
        report = launcher.launch(
            args.host,
            remote.token(),
            workspace=args.workspace,
            provider=args.provider,
            model=args.model,
            profile=args.profile,
            agents=args.agents,
            assignments=assignments,
            goal=args.goal,
            concurrency=args.concurrency,
            timeout=launcher.DEFAULT_TIMEOUT if args.timeout is None else args.timeout,
            stop=stop,
            record=args.record,
            rollout=rollout,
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


def collect(args: argparse.Namespace) -> dict[str, Any]:
    """Credit one page of a thread's visible posts to a saved run's seats, as the persistent role in the token.

    Each host call is one of the ordinary read tools. A host from before `read_history` took a fixed end, or
    before `get_message` took a seq, is refused before anything is sent. The token is read at the first call.
    """
    from baton.swarm import collector

    needs = {"read_history": ("through_seq",), "get_message": ("conversation_id", "seq")}
    bearer: list[str] = []

    def call(tool: str, arguments: dict[str, Any]) -> Any:
        if not bearer:
            bearer.append(remote.token())
        return remote.call(args.host, bearer[0], tool, arguments, needs=needs.get(tool, ()))

    report = collector.collect(
        args.record,
        call,
        workspace=args.workspace,
        conversation_id=args.conversation,
        anchor_seq=args.anchor_seq,
        anchor_id=args.anchor_id,
        through_seq=args.through_seq,
        after_seq=args.after_seq,
        limit=collector.PAGE if args.limit is None else args.limit,
    )
    if report["coverage"]["status"] == "failed":
        raise SwarmUncollected(report)
    return report


# Commands that act through `--host`.
HOSTED = {"launch": launch, "reconcile": reconcile, "collect": collect}
