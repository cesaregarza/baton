"""Opt-in, browser-only member accounts. The host opens one bounded signup period at a time."""

from __future__ import annotations

import hmac
import re
import secrets
import time
from dataclasses import replace
from typing import Any

from baton.config import Config, ConfigError, Role
from baton.conversations.conversation import Conversation
from baton.database import Connection, Row
from baton.database.schema import SIGNUP_TABLES
from baton.errors import BatonError

PREFIX = "member-"
USERNAME = re.compile(r"[a-z][a-z0-9-]{1,23}")


class Unavailable(Exception):
    """A refusal safe to display on the public form."""


class WrongCredential(Unavailable):
    """Only a failed password or token check spends a login attempt."""


class Busy(Unavailable):
    """The password verifier is temporarily at capacity."""


def member(role: str) -> Role:
    return Role(name=role, human=True, job_authority=False, description="Browser reviewer")


def load_members(conn: Connection, config: Config) -> None:
    """Materialize the workspace's human recipients at startup, including names retired from login."""
    if config.seat.signup and conn.table_exists("seat_members"):
        config.roles.update({row[0]: member(row[0]) for row in conn.execute("SELECT role FROM seat_members")})


def ensure_schema(conn: Connection) -> None:
    if not conn.table_exists("seat_members"):
        with conn.transaction():
            conn.create_optional_tables(SIGNUP_TABLES)


def _window(conn: Connection, config: Config, now: float) -> Row | None:
    if not config.seat.signup:
        return None
    return conn.execute(
        "SELECT * FROM seat_signup WHERE origin = ? AND expires_at > ? AND remaining > 0",
        (config.seat.origin, now),
    ).fetchone()


def _digest(code: str) -> str:
    from baton.auth import token_digest

    return token_digest(code.strip())


def accepting(conn: Connection, config: Config) -> bool:
    """Only offer a join form while a code is open. Registration checks again in the write."""
    return conn.table_exists("seat_signup") and _window(conn, config, time.time()) is not None


def validate_target(conn: Connection, config: Config, actor: str, cid: str | None, seats: int) -> None:
    if not config.seat.signup or not config.seat.enabled:
        raise ConfigError("Enable self-service browser access first")
    if config.agent_kind(actor) != "persistent":
        raise ConfigError("Open signup as a named agent")
    role = config.roles[actor]
    if cid is None:
        if not role.can_create_conversations:
            raise ConfigError(f"{actor} needs can_create_conversations to welcome new members")
        return
    if not role.can_manage_participants:
        raise ConfigError(f"{actor} needs can_manage_participants to add reviewers")
    count = conn.execute("SELECT COUNT(*) FROM participants WHERE conversation_id = ?", (cid,)).one()[0]
    if not count or count + seats > config.conversations.max_participants:
        raise ConfigError("Choose an existing conversation with space for all new reviewers")


def issue(conn: Connection, config: Config, actor: str, cid: str | None, seats: int, hours: int) -> tuple[str, float]:
    ensure_schema(conn)
    with conn.transaction():
        now = time.time()
        if _window(conn, config, now):
            raise ConfigError("A code is still open. Use baton signup close before issuing another.")
        validate_target(conn, config, actor, cid, seats)
        code = secrets.token_urlsafe(18)
        until = now + hours * 3600
        conn.execute(
            "INSERT INTO seat_signup(singleton,origin,actor,conversation,digest,expires_at,remaining)"
            " VALUES(1,?,?,?,?,?,?) ON CONFLICT(singleton) DO UPDATE SET origin=excluded.origin,"
            " actor=excluded.actor, conversation=excluded.conversation, digest=excluded.digest,"
            " expires_at=excluded.expires_at, remaining=excluded.remaining",
            (config.seat.origin, actor, cid, _digest(code), until, seats),
        )
    return code, until


def status(conn: Connection, config: Config) -> dict[str, Any]:
    if not conn.table_exists("seat_members"):
        return {"open": False, "members": []}
    window = _window(conn, config, time.time())
    members = [
        {
            "username": row["role"][len(PREFIX) :],
            "role": row["role"],
            "conversation_id": row["conversation"],
            "revoked": row["revoked_at"] is not None,
        }
        for row in conn.execute("SELECT role, conversation, revoked_at FROM seat_members ORDER BY role")
    ]
    return {
        "open": bool(window),
        "remaining": window["remaining"] if window else 0,
        "expires_at": window["expires_at"] if window else None,
        "conversation_id": window["conversation"] if window else None,
        "members": members,
    }


def manage(conn: Connection, config: Config, operation: str, username: str | None) -> dict[str, Any]:
    ensure_schema(conn)
    with conn.transaction():
        if operation == "close":
            conn.execute("UPDATE seat_signup SET remaining = 0")
            return {"open": False, "note": "Existing accounts can still sign in."}
        role = PREFIX + (username or "")
        row = conn.execute("SELECT role FROM seat_members WHERE role = ? AND revoked_at IS NULL", (role,)).fetchone()
        if row is None:
            raise ConfigError("No active browser account with that username. Check baton signup status.")
        now = time.time()
        if operation == "revoke":
            conn.execute(
                "UPDATE seat_members SET revoked_at=?, verifier='', reset_digest=NULL, reset_until=NULL WHERE role=?",
                (now, role),
            )
            return {"revoked": role}
        if operation != "reset":
            raise ConfigError("Unknown signup operation")
        code = secrets.token_urlsafe(18)
        conn.execute(
            "UPDATE seat_members SET generation=?, verifier='', reset_digest=?, reset_until=? WHERE role=?",
            (secrets.token_hex(16), _digest(code), now + 3600, role),
        )
        return {
            "username": username,
            "reset_url": f"{config.seat.origin}/seat/reset",
            "code": code,
            "note": "Old password and sessions disabled. Share this single-use code privately. Valid for one hour.",
        }


def _join_thread(conn: Connection, config: Config, window: Row, role: str) -> str:
    actor = window["actor"]
    cid = window["conversation"]
    try:
        validate_target(conn, config, actor, cid, 1)
        if cid is not None:
            Conversation(conn, cid).add(config, role, actor=actor, joining=True)
            return cid
        thread = Conversation.create(
            conn, config, actor=actor, title=f"Welcome {role[len(PREFIX) :]}", participants=[actor, role], joining=True
        )
        return thread["conversation_id"]
    except (ConfigError, BatonError):
        raise Unavailable("Your host needs to check the welcome conversation. No place was used.") from None


def check_join(conn: Connection, config: Config, code: str) -> Row:
    window = _window(conn, config, time.time())
    if window is None or not hmac.compare_digest(window["digest"], _digest(code)):
        raise Unavailable("This code is invalid, full or expired. Ask your host for a fresh code.")
    return window


def _name_taken(conn: Connection, role: str) -> bool:
    from baton.aliases import reservation_key

    # Check committed names in the same write as registration. The in-memory role
    # directory may still be catching up with a concurrent join.
    key = reservation_key(role)
    names = conn.execute("SELECT role FROM seat_members UNION ALL SELECT name FROM aliases")
    if any(reservation_key(row[0]) == key for row in names):
        return True
    return (
        conn.execute(
            "SELECT 1 FROM memberships WHERE role=? UNION ALL SELECT 1 FROM mailboxes WHERE recipient=?"
            " UNION ALL SELECT 1 FROM posts WHERE sender=? LIMIT 1",
            (role, role, role),
        ).fetchone()
        is not None
    )


def register(conn: Connection, config: Config, role: str, code: str, verifier: str) -> dict[str, str]:
    """Consume a place, establish membership and create a browser login in one write transaction."""
    if not role.startswith(PREFIX) or not USERNAME.fullmatch(role[len(PREFIX) :]):
        raise Unavailable("Choose a valid username.")
    with conn.transaction():
        now = time.time()
        window = check_join(conn, config, code)
        if role in config.roles or _name_taken(conn, role):
            raise Unavailable("That username is unavailable. Choose another or sign in.")
        entry = member(role)
        updated = replace(config, roles={**config.roles, role: entry})
        cid = _join_thread(conn, updated, window, role)
        generation = secrets.token_hex(16)
        conn.execute(
            "INSERT INTO seat_members(role,verifier,generation,conversation,joined_at) VALUES(?,?,?,?,?)",
            (role, verifier, generation, cid, now),
        )
        conn.execute("UPDATE seat_signup SET remaining = remaining - 1")
    # Publish only committed identities. The running seat and MCP host share this directory.
    config.roles[role] = entry
    return {"role": role, "generation": generation, "conversation": cid}


_RECOVERABLE = " WHERE role=? AND revoked_at IS NULL AND reset_digest=? AND reset_until>?"
_BAD_RECOVERY = "This recovery code cannot be used. Ask your host for a new one."


def check_recovery(conn: Connection, role: str, code: str) -> None:
    if not conn.execute("SELECT 1 FROM seat_members" + _RECOVERABLE, (role, _digest(code), time.time())).fetchone():
        raise Unavailable(_BAD_RECOVERY)


def recover(conn: Connection, role: str, code: str, verifier: str) -> dict[str, str]:
    with conn.transaction():
        generation = secrets.token_hex(16)
        changed = conn.execute(
            "UPDATE seat_members SET verifier=?, generation=?, reset_digest=NULL, reset_until=NULL" + _RECOVERABLE,
            (verifier, generation, role, _digest(code), time.time()),
        ).rowcount
        if not changed:
            raise Unavailable(_BAD_RECOVERY)
    return {"role": role, "generation": generation}


def authenticate(conn: Connection, role: str, password: str) -> dict[str, str]:
    from baton import auth

    row = conn.execute(
        "SELECT verifier, generation FROM seat_members WHERE role = ? AND revoked_at IS NULL", (role,)
    ).fetchone()
    if row is None or not row["verifier"]:
        auth.hash_passphrase(password)
    elif auth.check_passphrase(password, row["verifier"]):
        return {"role": role, "generation": row["generation"]}
    raise WrongCredential("Check your username and password or ask your host for a recovery code.")


def active(conn: Connection, config: Config, role: str, authority: dict[str, Any]) -> bool:
    return bool(
        config.seat.enabled
        and config.seat.signup
        and role.startswith(PREFIX)
        and authority.get("origin") == config.seat.origin
        and conn.execute(
            "SELECT 1 FROM seat_members WHERE role=? AND generation=? AND revoked_at IS NULL AND verifier<>''",
            (role, authority.get("generation")),
        ).fetchone()
    )
