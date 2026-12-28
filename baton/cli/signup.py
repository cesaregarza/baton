"""Host controls for a time-limited group signup code and browser-only reviewers."""

from __future__ import annotations

import argparse
import json
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any

from baton import config as settings
from baton import signup
from baton.cli.common import with_role
from baton.cli.settings import install_entry, parse
from baton.config import Config, ConfigError
from baton.database import connection


def add_commands(commands: Any) -> None:
    sub = commands.add_parser("signup", help="manage self-service browser access on the host").add_subparsers(
        dest="signup_command", required=True
    )
    opening = with_role(sub.add_parser("open", help="issue a time-limited join code", allow_abbrev=False))
    opening.add_argument("--seat-origin", help="dedicated HTTPS origin for the first browser setup")
    opening.add_argument("--conversation", help="add members here from join onward, or start one thread per member")
    opening.add_argument("--seats", type=int, default=1, help="how many people may join (1–100, default 1)")
    opening.add_argument("--hours", type=int, default=24, help="hours before expiry (1–168, default 24)")
    opening.add_argument("--preview", action="store_true", help="check access and HTTPS settings without changes")
    opening.set_defaults(handler=open_signup)
    sub.add_parser("status", help="see remaining places and member roles").set_defaults(handler=manage)
    sub.add_parser("close", help="end new signups without affecting members").set_defaults(handler=manage)
    for name, help_text in (
        ("reset", "disable old credentials and print a one-hour recovery code"),
        ("revoke", "permanently disable one account and all its sessions"),
    ):
        command = sub.add_parser(name, help=help_text)
        command.add_argument("username", help="username as shown by signup status")
        command.set_defaults(handler=manage)


def _setup(config: Config, args: argparse.Namespace) -> tuple[str, Config]:
    if not 1 <= args.seats <= 100 or not 1 <= args.hours <= 168:
        raise ConfigError("Choose 1–100 places and 1–168 hours")
    entry = ""
    if not config.seat.enabled:
        if not args.seat_origin:
            raise ConfigError("Give --seat-origin https://seat.example.com for the first setup")
        entry = f"[seat]\nenabled = true\norigin = {json.dumps(args.seat_origin)}\n"
    elif args.seat_origin is not None and config.seat.origin != args.seat_origin:
        raise ConfigError("Use the existing browser origin. Run baton doctor to check it.")
    if not config.seat.signup:
        entry += "\n[signup]\nenabled = true\n"
    if not entry:
        return entry, config
    path = settings.config_path(args.config)
    return entry, parse(path.read_text() + "\n" + entry, path)


def _when(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, UTC).isoformat(timespec="seconds")


def open_signup(config: Config, args: argparse.Namespace) -> dict[str, Any]:
    entry, candidate = _setup(config, args)
    seat = candidate.seat
    address = "[::1]" if seat.listen_host == "::1" else "127.0.0.1"
    workspace = config.workspace.name if config.workspace else None
    destination = "our group conversation" if args.conversation else f"a Welcome thread with {args.role}"
    report = {
        "workspace": workspace,
        "join_url": f"{seat.origin}/seat/join",
        "sign_in_url": f"{seat.origin}/seat/sign-in",
        "invitation": (
            f"Open {seat.origin}/seat/join to join {workspace or 'our workspace'} in Baton. "
            "Use the code I send separately to choose a username and password. "
            f"You'll open {destination}. Next time, sign in at {seat.origin}/seat/sign-in"
        ),
        "caddyfile": f"{seat.host} {{\n    reverse_proxy {address}:{seat.listen_port}\n}}",
        "https_command": f"caddy reverse-proxy --from {seat.origin} --to http://{address}:{seat.listen_port}",
        "restart_required": bool(entry),
        "places": args.seats,
        "hours": args.hours,
        "actor": args.role,
        "conversation_id": args.conversation,
        "history": "From each join notice onward" if args.conversation else "New Welcome thread for each member",
        "board_readers": sorted(name for name, role in config.roles.items() if role.can_view_all_conversations),
        "access": "Browser messages only. No API credential or job access. Anyone with the code can join.",
    }
    with connection(config.db_path, read_only=args.preview) as conn:
        signup.validate_target(conn, candidate, args.role, args.conversation, args.seats)
        if args.preview:
            if signup.status(conn, candidate)["open"]:
                raise ConfigError("A code is still open. Check baton signup status.")
            return {**report, "preview": True}
        with install_entry(args.config, config, entry) if entry else nullcontext(config) as updated:
            code, until = signup.issue(conn, updated, args.role, args.conversation, args.seats, args.hours)
    return {
        **report,
        "code": code,
        "expires_at": _when(until),
        "next": ("Set up HTTPS and start or restart baton serve. " if entry else "")
        + "Share the invitation. Send the code separately and privately. It is only shown once. "
        "Use baton signup close to stop joins.",
    }


def manage(config: Config, args: argparse.Namespace) -> dict[str, Any]:
    if not config.seat.signup:
        raise ConfigError("Self-service is off. Use baton signup open --as ROLE --preview to check setup.")
    status = args.signup_command == "status"
    with connection(config.db_path, read_only=status) as conn:
        if status:
            result = signup.status(conn, config)
            if result.get("expires_at"):
                result["expires_at"] = _when(result["expires_at"])
            return {"join_url": f"{config.seat.origin}/seat/join", **result}
        return signup.manage(conn, config, args.signup_command, getattr(args, "username", None))
