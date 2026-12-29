"""Create a first workspace, check an installation and invite a human reviewer."""

from __future__ import annotations

import argparse
import json
import os
import shlex
from typing import Any

from baton import __version__, conversations, datadir, topics, workspaces
from baton import config as settings
from baton.cli import identity
from baton.cli.common import with_role
from baton.cli.settings import install_entry, parse
from baton.config import ROLE_NAME, Config, ConfigError
from baton.database import Connection
from baton.database.store import SCHEMA_VERSION, connection


def add_commands(parser: argparse.ArgumentParser, commands: Any) -> None:
    parser.add_argument("--version", action="version", version=f"baton {__version__} (SQLite schema {SCHEMA_VERSION})")
    init = commands.add_parser("init", help="create a private workspace and a first handoff", allow_abbrev=False)
    init.add_argument("--workspace", default="main", help="new workspace name (default: main)")
    init.add_argument("--port", type=int, default=8765, help="loopback listener port (default: 8765)")
    init.add_argument("--swarm", action="store_true", help="enable board-wide guest reads and seed a sample topic")
    init.add_argument(
        "--with-tokens", action="store_true", help="create planner and worker MCP credentials and print them once"
    )
    init.set_defaults(handler=initialize)
    commands.add_parser("doctor", help="check local settings and storage, or check your identity with --host")
    invite = with_role(
        commands.add_parser("invite", help="give a new human reviewer a login and a conversation", allow_abbrev=False)
    )
    invite.add_argument("person", help="new role name, such as alex")
    invite.add_argument("--conversation", help="existing thread ID (default: a new Welcome thread)")
    invite.add_argument("--preview", action="store_true", help="show access before issuing a credential")
    browser = invite.add_mutually_exclusive_group()
    browser.add_argument("--seat-origin", help="enable the first browser login at this dedicated HTTPS origin")
    browser.add_argument("--browser", action="store_true", help="allow login on the existing browser seat")
    invite.set_defaults(handler=invite_person)


def initialize(args: argparse.Namespace) -> dict[str, Any]:
    path = settings.config_path(args.config)
    text = workspaces.template(args.workspace, f"~/.local/share/baton-{args.workspace}", args.port, swarm=args.swarm)
    config = parse(text, path)
    assert config.workspace is not None
    root = config.workspace.root
    if os.path.lexists(path):
        raise ConfigError(f"Config already exists at {path}. Use baton doctor to check it.")
    if os.path.lexists(root):
        raise ConfigError(f"Workspace directory already exists at {root}. Choose another --workspace.")
    tokens = {}
    if args.with_tokens:
        for role in ("planner", "worker"):
            issued = identity.issue(config, f"{role}-client", role)
            tokens[role] = issued["token"]
            text += f"\n{issued['config_entry']}\n"
        config = parse(text, path)
    try:
        with datadir.checked_parent(path.parent, create=True) as parent:
            with datadir.checked_parent(root.parent, create=True) as base:
                os.mkdir(root.name, 0o700, dir_fd=base)
            with os.fdopen(os.open(path.name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=parent), "w") as file:
                file.write(text)
        with connection(config.db_path) as conn:
            thread = _handoff(conn, config, args.swarm)
    except OSError as error:
        raise ConfigError(f"Could not initialize {path}. {error.strerror}. Check {root} before retrying.") from None
    explicit = args.config or os.environ.get(settings.CONFIG_ENV)
    cli = f"baton --config {shlex.quote(str(path))}" if explicit else "baton"
    result: dict[str, Any] = {
        "workspace": args.workspace,
        "config": str(path),
        "database": str(config.db_path),
        "conversation_id": thread,
        "guest_board_access": args.swarm,
        "next": [
            f"{cli} doctor",
            f"{cli} read --as worker",
            f"{cli} message --as worker --to planner --text Friday",
            f"{cli} read --as planner",
        ],
    }
    if tokens:
        result.update(
            tokens=tokens,
            mcp_url=config.resource_url,
            note="Save these tokens privately now. They are shown once. Give each client only its own token.",
        )
        result["next"].append(f"{cli} serve")
    return result


def _handoff(conn: Connection, config: Config, swarm: bool) -> str:
    people = ["planner", "worker"]
    if swarm:
        topics.create(conn, config, actor="planner", path="release", members=people)
    thread = conversations.create(
        conn, config, actor="planner", title="Release review", participants=people, topic="release" if swarm else None
    )
    cid = thread["conversation_id"]
    conversations.send(
        conn,
        config,
        sender="planner",
        conversation_id=cid,
        attention=["worker"],
        text="The draft says Thursday. The approved release calendar says Friday. Which day should the draft use?",
    )
    return cid


def require_store(config: Config) -> None:
    try:
        with datadir.opened(config.data_dir, create=False):
            if not config.db_path.exists():
                raise ConfigError(f"Start the host once to create {config.db_path}")
    except FileNotFoundError:
        raise ConfigError(f"Start the host once to create {config.db_path}") from None


def doctor(config: Config, args: argparse.Namespace) -> dict[str, Any]:
    """Check the selected store without creating it, migrating it or consuming mail."""
    report = {
        "config": str(settings.config_path(args.config)),
        "workspace": config.workspace.name if config.workspace else None,
        "database": str(config.db_path),
        "schema": SCHEMA_VERSION,
        "endpoint": config.resource_url,
        "conversations": config.conversations.enabled,
        "credentials_configured": len(config.tokens),
        "browser_origin": config.seat.origin,
        "self_service": config.seat.signup,
        "browser_roles": sorted(
            name
            for name, role in config.roles.items()
            if config.seat.enabled and (role.browser or name == config.seat.role)
        ),
        "job_editors": sorted(
            name
            for name, role in config.roles.items()
            if role.job_authority and name != "guest" and not role.display_only
        ),
    }
    advice = []
    if not config.tokens and not config.oauth.enabled and not config.seat.signup:
        advice.append("Local CLI only. Use baton token new --install for each client before starting the host.")
    if config.dashboard.enabled:
        advice.append("The conversation dashboard has no login. Keep it on loopback or behind an authenticating proxy.")
    require_store(config)
    with connection(config.db_path, read_only=True) as conn:
        if config.seat.signup:
            from baton import signup

            state = signup.status(conn, config)
            report["signup_open"] = state["open"]
            report["active_members"] = sum(not row["revoked"] for row in state["members"])
        guest = config.roles.get("guest")
        if guest and guest.can_view_all_conversations:
            report["guest_board_access"] = True
            advice.append("Guest credentials can read all retained board conversations.")
            if not conn.execute("SELECT 1 FROM topics LIMIT 1").fetchone():
                advice.append(
                    "No topics yet. Use create_topic with at least two named members before starting guest threads."
                )
    return {**report, "advice": advice}


def _reviewer(config: Config, args: argparse.Namespace) -> str:
    name = args.person
    if not ROLE_NAME.fullmatch(name) or name == "guest" or name in config.roles:
        raise ConfigError(f"Choose an unused human role matching {ROLE_NAME.pattern}, excluding guest")
    if config.agent_kind(args.role) != "persistent":
        raise ConfigError("Invite as a named agent with permission to create a thread or add a participant")
    if args.browser and not config.seat.enabled:
        raise ConfigError("No browser seat is enabled. Set up HTTPS and give --seat-origin for the first login.")
    if args.seat_origin is not None and config.seat.enabled:
        raise ConfigError("A browser origin already exists. Use --browser to authorize this person.")
    entry = f"[roles.{name}]\nhuman = true\njob_authority = false\n"
    if args.browser or args.seat_origin is not None:
        entry += "browser = true\n"
    if args.seat_origin is not None:
        entry += f"\n[seat]\nenabled = true\norigin = {json.dumps(args.seat_origin)}\n"
    return entry


def _check_invite(conn: Connection, config: Config, args: argparse.Namespace) -> None:
    conversations.require_enabled(config)
    old = conn.execute(
        "SELECT 1 FROM memberships WHERE role = ? UNION ALL SELECT 1 FROM mailboxes WHERE recipient = ? LIMIT 1",
        (args.person, args.person),
    ).fetchone()
    if old:
        raise ConfigError("This name has previous workspace history. Choose a fresh reviewer name.")
    actor = config.roles[args.role]
    if args.conversation is None:
        if not actor.can_create_conversations:
            raise ConfigError(f"{args.role} needs can_create_conversations")
    else:
        if not actor.can_manage_participants:
            raise ConfigError(f"{args.role} needs can_manage_participants")
        row = conn.execute("SELECT COUNT(*) FROM participants WHERE conversation_id = ?", (args.conversation,)).one()
        if not row[0] or row[0] >= config.conversations.max_participants:
            raise ConfigError("Choose an existing conversation with space for a new participant")


def invite_person(config: Config, args: argparse.Namespace) -> dict[str, Any]:
    entry = _reviewer(config, args)
    path = settings.config_path(args.config)
    candidate = parse(path.read_text() + "\n" + entry, path)
    browser = candidate.roles[args.person].browser
    credential = f"{args.person}-reviewer"
    if any(token.name == credential for token in config.tokens):
        raise ConfigError(f"Credential name {credential} is already used. Choose another reviewer name.")
    summary = {
        "role": args.person,
        "workspace": config.workspace.name if config.workspace else None,
        "board_readers": sorted(name for name, role in config.roles.items() if role.can_view_all_conversations),
        "human": True,
        "job_authority": False,
        "credential": credential,
        "conversation_id": args.conversation,
        "history": "From join onward" if args.conversation else "New Welcome thread",
        "access": "Can read workspace jobs and message roles. Cannot create or move jobs."
        + (" Can read and edit shared wiki content." if config.wiki.enabled else ""),
        "wiki_enabled": config.wiki.enabled,
        "restart_required": True,
        "browser_origin": candidate.seat.origin if browser else None,
        "host": config.public_url,
    }
    with connection(config.db_path, read_only=args.preview) as conn:
        _check_invite(conn, candidate, args)
        if args.preview:
            return {**summary, "preview": True}
        issued = identity.issue(candidate, credential, args.person)
        with install_entry(args.config, config, entry + "\n" + issued["config_entry"]) as updated:
            if args.conversation:
                thread = conversations.add(conn, updated, args.conversation, args.person, actor=args.role)
            else:
                thread = conversations.create(
                    conn,
                    updated,
                    actor=args.role,
                    title=f"Welcome {args.person}",
                    participants=[args.role, args.person],
                )
    cid = thread["conversation_id"]
    return {
        **summary,
        "conversation_id": cid,
        "token": issued["token"],
        "browser_url": f"{candidate.seat.origin}/seat/c/{cid}" if browser else None,
        "next": "Start or restart baton serve. Share this person's token privately and post a question "
        "in the thread. Use HTTPS for remote access. Revoke with baton token revoke " + credential,
    }
