"""Run with python -m baton.cli.create_workspace NAME or baton workspace create NAME."""

from __future__ import annotations

import argparse
import shlex
from pathlib import Path
from typing import Any

from baton import config, workspaces
from baton.config import ConfigError


def add_commands(commands: Any) -> None:
    group = commands.add_parser("workspace", help="create and locate named workspaces").add_subparsers(
        dest="workspace_command", required=True
    )
    create = group.add_parser("create", help="prepare an empty workspace locally or through --host", allow_abbrev=False)
    create.add_argument("name", help="unique workspace name, such as research")
    create.add_argument("--port", type=int, help="loopback port (local only, default: automatic)")
    create.add_argument("--swarm", action="store_true", help="enable guest board access and shared wiki (local only)")
    listing = group.add_parser("list", help="find configs created under this root", allow_abbrev=False)
    for parser in (create, listing):
        parser.add_argument("--root", help="use this local root even without an existing host config")
        parser.set_defaults(handler=local)


def _details(path: Path, host: config.Config) -> dict[str, str]:
    assert host.workspace is not None
    return {
        "workspace": host.workspace.name,
        "config": str(path),
        "database": str(host.db_path),
        "endpoint": host.resource_url,
    }


def local(args: argparse.Namespace) -> dict[str, Any]:
    if args.config is not None and args.root is not None:
        raise ConfigError("Choose either --config or --root.")
    host = config.load(args.config) if args.config is not None else None
    if args.workspace_command == "list":
        warnings: list[str] = []
        profiles = workspaces.list_workspaces(config=host, root=args.root, warnings=warnings)
        return {
            "workspaces": [_details(path, profile) for path, profile in profiles.items()],
            **({"warnings": warnings} if warnings else {}),
        }
    path = workspaces.create_workspace(args.name, config=host, root=args.root, port=args.port, swarm=args.swarm)
    cli = f"baton --config {shlex.quote(str(path))}"
    return {
        **_details(path, config.load(path)),
        "created": True,
        "guest_board_access": args.swarm,
        "next": [
            f"{cli} doctor",
            f"{cli} token new --name planner-client --role planner --install",
            f"{cli} serve",
        ],
    }


if __name__ == "__main__":
    import sys

    from baton.cli import main

    sys.exit(main(["workspace", "create", *sys.argv[1:]]))
