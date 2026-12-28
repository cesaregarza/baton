"""Root parser and local/remote command dispatch."""

from __future__ import annotations

import argparse
import logging
import os

from baton import config as config_module
from baton import datadir, remote
from baton.cli.common import db, print_json
from baton.config import ConfigError
from baton.errors import BatonError


def main(argv: list[str] | None = None) -> int:
    from baton.cli import identity, swarm
    from baton.cli import remote as remote_cli

    parser = _parser()
    args = parser.parse_args(argv)
    if args.command == "secretary" and args.state is None and args.secretary_command not in {"read", "summaries"}:
        parser.error("the following arguments are required: --state")
    if args.command == "hash-passphrase":
        return identity.hash_passphrase()
    try:
        if args.command == "swarm" and args.swarm_command in swarm.LOCAL:
            print_json(swarm.LOCAL[args.swarm_command](args))
            return 0
        _require_supported_mode(args)
        if args.host:
            hosted = swarm.HOSTED[args.swarm_command] if args.command == "swarm" else remote_cli.dispatch
            result = hosted(args)
            print_json(result)
            return 0
        os.umask(0o077)
        if args.command == "init":
            from baton.cli.initialize import initialize

            print_json(initialize(args.config, with_tokens=args.with_tokens))
            return 0
        config = config_module.load(args.config)
        datadir.check(config.data_dir)
        if hasattr(args, "role"):
            args.role = _local_role(config, args.role)
        if args.command == "serve":
            from baton.app import serve  # the MCP SDK is slow to import for one-shot commands

            logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
            logging.getLogger("httpx").setLevel(logging.WARNING)
            serve(config)
            return 0
        result = args.handler(config, args)
    except ConfigError as error:
        print_json({"error": getattr(error, "code", "config"), "detail": str(error)})
        return 2
    except BatonError as error:
        print_json({"error": error.code, "detail": str(error), **error.extra})
        return 1
    print_json(result)
    return 0


def _local_role(config: config_module.Config, explicit: str | None) -> str:
    name = explicit or os.environ.get("BATON_ROLE")
    if not name:
        raise ConfigError("name a role with --as or $BATON_ROLE")
    role = config.require_role(name)
    if role.display_only:
        raise ConfigError(f"{name} is display_only: it only displays, so nothing acts as it")
    if role.human:
        raise ConfigError(
            f"{name} is a human role: it acts only with its own token, through "
            f"`baton --host URL` with ${remote.TOKEN_ENV}, never with --as"
        )
    return name


def _require_supported_mode(args: argparse.Namespace) -> None:
    """Refuse the commands that work only on the host, or only through one, when asked the other way."""
    if args.command == "init" and args.host:
        raise ConfigError("init creates a local config. Omit --host and unset BATON_HOST first.")
    if args.command == "secretary" and args.host and args.secretary_command != "summaries":
        raise ConfigError("secretary commands are host-local; --host is not supported")
    if args.command == "swarm" and not args.host:
        login = "a guest" if args.swarm_command == "launch" else "a persistent role's"
        raise ConfigError(
            f"swarm {args.swarm_command} acts through a host: name it with --host or ${remote.HOST_ENV}, "
            f"with {login} token in ${remote.TOKEN_ENV}"
        )


def _parser() -> argparse.ArgumentParser:
    from baton import wakes
    from baton.cli import conversations, identity, index, jobs, messages, secretary, swarm

    parser = argparse.ArgumentParser(
        prog="baton", description="Coordinate agent swarms, compare workers and track conversations and jobs."
    )
    parser.add_argument(
        "--config", help=f"config file (default: ${config_module.CONFIG_ENV} or {config_module.DEFAULT_CONFIG})"
    )
    parser.add_argument(
        "--host",
        default=os.environ.get(remote.HOST_ENV),
        help=f"act through this host's URL with the token in ${remote.TOKEN_ENV} or the command in "
        f"${remote.TOKEN_COMMAND_ENV}, instead of a local database (default: ${remote.HOST_ENV})",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser(
        "init",
        help="create a local planner and worker config",
        description="Write a new local config for messages, conversations and jobs. Never replaces a file.",
    )
    init.add_argument(
        "--with-tokens", action="store_true", help="also create and print a private MCP token for each role once"
    )
    commands.add_parser("serve", help="run the MCP server and the wake dispatcher")
    messages.add_commands(commands)
    jobs.add_commands(commands)
    conversations.add_commands(commands)
    identity.add_commands(commands)
    index.add_commands(commands)
    secretary.add_commands(commands)
    swarm.add_commands(commands)
    commands.add_parser("wakes", help="show recent wakes and how they ended").set_defaults(
        handler=lambda config, args: db(config, wakes.recent)
    )
    return parser
