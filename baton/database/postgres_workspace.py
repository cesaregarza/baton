"""Install, inspect, upgrade and open one PostgreSQL workspace. For an operator's own code only.

No configuration, CLI command, MCP tool or route reaches this module, and SQLite remains the backend of every
workspace a host serves. docs/postgres.md is the operator's guide.

Two database roles are involved. The owner creates the schema and changes it. The runtime role reads and writes rows,
and can neither change the schema nor reach another workspace. Every function here checks the whole schema and both
roles before it returns, and raises on any difference. Nothing is repaired, and nothing falls back to another store.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from baton.config import ROLE_NAME, ConfigError

from .driver import Row
from .postgres import _MESSAGE_TABLES, _SCHEMA_NAME, PostgresConnection, PostgresTarget, connect_postgres, lock_key
from .postgres_schema import INDEXES, POSTGRES_SCHEMA_VERSION, STATEMENTS, TABLES, VIEWS, WORKSPACE_TABLE
from .store import SchemaMismatch

__all__ = [
    "Inspection",
    "Installation",
    "WorkspaceOwner",
    "WorkspaceRuntime",
    "inspect_workspace",
    "install_workspace",
    "open_workspace",
    "upgrade_workspace",
]


def _check_name(workspace: str) -> None:
    if not ROLE_NAME.fullmatch(workspace):
        raise ConfigError(f"a workspace name must match {ROLE_NAME.pattern}")


@dataclass(frozen=True, kw_only=True)
class WorkspaceOwner:
    """What an operator gives to install, inspect or upgrade a workspace. `target.user` is the owner role."""

    workspace: str
    target: PostgresTarget
    runtime_role: str

    def __post_init__(self) -> None:
        _check_name(self.workspace)
        if not _SCHEMA_NAME.fullmatch(self.runtime_role):
            raise ConfigError("a runtime role is 1-63 lowercase letters, digits or underscores, no digit first")
        if self.runtime_role == self.target.user:
            raise ConfigError("a workspace's owner and its runtime role must be two PostgreSQL roles")


@dataclass(frozen=True, kw_only=True)
class WorkspaceRuntime:
    """What a host needs to open one workspace. `target.user` is the runtime role, and no owner secret is here."""

    workspace: str
    installation_id: str
    target: PostgresTarget

    def __post_init__(self) -> None:
        _check_name(self.workspace)


@dataclass(frozen=True, kw_only=True)
class Installation:
    """One installed workspace, as its own schema records it."""

    workspace: str
    installation_id: str
    schema_version: int
    runtime_role: str
    installed_at: str
    upgraded_from: int | None


@dataclass(frozen=True, kw_only=True)
class Inspection:
    """`absent`: no such schema. `proof`: a version 1 store, ready to upgrade. `current`: installed and whole."""

    state: Literal["absent", "proof", "current"]
    installation: Installation | None = None


def install_workspace(owner: WorkspaceOwner) -> Installation:
    """Create the workspace in a new schema. Repeating it checks the installed workspace and changes nothing."""
    with _as_owner(owner) as conn:
        if _owned_schema(conn) is None:
            conn.execute(f"CREATE SCHEMA {conn.schema}")
            _run(conn, STATEMENTS)
            _seed(conn)
            _record(conn, owner, upgraded_from=None)
        return _verified_for(conn, owner)


def upgrade_workspace(owner: WorkspaceOwner) -> Installation:
    """Bring an untouched version 1 store to the current version in one transaction, keeping every row.

    A current workspace is checked and left alone. A version 1 store records no workspace, so there the owner's
    word is what names it.
    """
    with _as_owner(owner) as conn:
        schema = _owned_schema(conn)
        if schema is not None and not schema["recorded"]:
            _require_proof(conn)
            _complete_proof(conn)
            if changed := _difference(catalogue(conn), _reference(conn, STATEMENTS)):
                raise SchemaMismatch(f"the upgrade did not reach version {POSTGRES_SCHEMA_VERSION}: {changed}")
            _seed(conn)
            _record(conn, owner, upgraded_from=1)
        return _verified_for(conn, owner)


def inspect_workspace(owner: WorkspaceOwner) -> Inspection:
    """Say what the schema holds, changing nothing. It may run while hosts have the workspace open."""
    with _as_owner(owner, lock="pg_advisory_lock_shared") as conn:
        schema = _owned_schema(conn)
        if schema is None:
            return Inspection(state="absent")
        if not schema["recorded"]:
            _require_proof(conn)
            return Inspection(state="proof")
        return Inspection(state="current", installation=_verified_for(conn, owner))


def open_workspace(runtime: WorkspaceRuntime) -> PostgresConnection:
    """Open the workspace as its runtime role, or raise. The caller closes the connection.

    Until then it holds a shared lock that keeps an owner from changing the schema under it.
    """
    conn = connect_postgres(runtime.target)
    try:
        _lock_schema(conn, "pg_advisory_lock_shared")
        with conn.snapshot():
            found = _verified(conn, runtime.workspace)
            if found.installation_id != runtime.installation_id:
                raise SchemaMismatch(f"PostgreSQL schema {conn.schema} is another installation of this workspace")
            if conn.execute("SELECT current_user").one()[0] != found.runtime_role:
                raise ConfigError(f"PostgreSQL schema {conn.schema} opens only as its runtime role")
    except BaseException:
        conn.close()
        raise
    return conn


@contextmanager
def _as_owner(owner: WorkspaceOwner, *, lock: str = "pg_advisory_lock") -> Generator[PostgresConnection]:
    """One transaction as the owner. The schema lock comes first: writers hold it before they ask for the store's."""
    with connect_postgres(owner.target) as conn:
        _lock_schema(conn, lock)
        with conn.transaction():
            yield conn


def _lock_schema(conn: PostgresConnection, function: str) -> None:
    """Take the schema's own lock until the connection closes, shared to use the schema and exclusive to change it."""
    try:
        conn.execute(f"SELECT {function}(:key)", {"key": lock_key("schema", conn.schema)}).one()
    except Exception as exc:
        if getattr(exc, "sqlstate", None) == "55P03":  # lock_not_available, after the connection's lock_timeout
            raise ConfigError(f"PostgreSQL schema {conn.schema} is in use or being changed, try again later") from exc
        raise


def _run(conn: PostgresConnection, statements: Iterable[str]) -> None:
    for statement in statements:
        conn.execute(statement)


# What the schema is.


def _schema(conn: PostgresConnection) -> Row | None:
    return conn.execute(
        "SELECT pg_get_userbyid(n.nspowner) AS owner, has_schema_privilege(n.oid, 'USAGE') AS usable,"
        " EXISTS (SELECT 1 FROM pg_class c WHERE c.relnamespace = n.oid AND c.relname = 'baton_workspace') AS recorded"
        " FROM pg_namespace n WHERE n.nspname = :schema",
        {"schema": conn.schema},
    ).fetchone()


def _owned_schema(conn: PostgresConnection) -> Row | None:
    """The target's schema, or None before it exists. Its owner is an ordinary role and the only one accepted."""
    caller = conn.execute("SELECT rolname, rolsuper FROM pg_roles WHERE rolname = current_user").one()
    if caller["rolsuper"]:
        raise ConfigError("a superuser cannot own a workspace: use an ordinary PostgreSQL role")
    schema = _schema(conn)
    if schema is not None and schema["owner"] != caller["rolname"]:
        raise ConfigError(f"PostgreSQL schema {conn.schema} is owned by another role")
    return schema


_IN_SCHEMA = "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = :schema"
# Everything that gives the schema its shape. Definitions come from the server, which leaves out the name of the
# schema when it is the search path, so equal schemas under different names read the same.
_CATALOGUE = (
    "SELECT 'relation', c.relname, c.relkind::text, c.relpersistence::text, c.relrowsecurity"
    f" FROM pg_class c {_IN_SCHEMA} AND c.relkind NOT IN ('i', 'I')",
    "SELECT 'column', c.relname, a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull,"
    " a.attidentity::text, a.attgenerated::text, o.collname, pg_get_expr(d.adbin, d.adrelid)"
    " FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid LEFT JOIN pg_collation o ON o.oid = a.attcollation"
    " LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum"
    f" {_IN_SCHEMA} AND c.relkind IN ('r', 'p', 'v', 'm', 'f') AND a.attnum > 0 AND NOT a.attisdropped",
    # PostgreSQL 18 also lists NOT NULL here. The columns above already say that on every version.
    "SELECT 'constraint', c.relname, k.conname, k.contype::text, k.convalidated, pg_get_constraintdef(k.oid, true)"
    f" FROM pg_class c JOIN pg_constraint k ON k.conrelid = c.oid {_IN_SCHEMA} AND k.contype <> 'n'",
    "SELECT 'index', c.relname, x.indisvalid, pg_get_indexdef(x.indexrelid, 0, true)"
    f" FROM pg_class c JOIN pg_index x ON x.indexrelid = c.oid {_IN_SCHEMA}",
    f"SELECT 'view', c.relname, pg_get_viewdef(c.oid, true) FROM pg_class c {_IN_SCHEMA} AND c.relkind = 'v'",
    # The server's own foreign key triggers count only once somebody has disabled one.
    "SELECT 'trigger', c.relname, t.tgname, t.tgenabled::text FROM pg_class c JOIN pg_trigger t ON t.tgrelid = c.oid"
    f" {_IN_SCHEMA} AND (NOT t.tgisinternal OR t.tgenabled <> 'O')",
    "SELECT 'rule', c.relname, r.rulename FROM pg_class c JOIN pg_rewrite r ON r.ev_class = c.oid"
    f" {_IN_SCHEMA} AND r.rulename <> '_RETURN'",
    "SELECT 'function', p.proname, pg_get_function_identity_arguments(p.oid)"
    " FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = :schema",
)


def catalogue(conn: PostgresConnection, schema: str | None = None) -> list[str]:
    """One JSON line for each part of the schema, sorted. The schema must be the connection's search path."""
    params = {"schema": schema or conn.schema}
    return sorted(json.dumps([*row]) for query in _CATALOGUE for row in conn.execute(query, params))


def _digest(lines: list[str]) -> str:
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


def _difference(found: list[str], expected: list[str]) -> str | None:
    """The first line that only one of them has. It names schema objects and never holds a row."""
    return min(set(found) ^ set(expected), default=None)


def _reference(conn: PostgresConnection, statements: Iterable[str]) -> list[str]:
    """The catalogue that `statements` make on this server, from a scratch schema that is rolled back at once."""
    scratch = f"baton_reference_{secrets.token_hex(8)}"
    conn.execute("SAVEPOINT reference")
    conn.execute(f"CREATE SCHEMA {scratch}")
    conn.execute(f"SET LOCAL search_path = {scratch}")
    _run(conn, statements)
    lines = catalogue(conn, scratch)
    conn.execute("ROLLBACK TO SAVEPOINT reference")
    return lines


# Version 1 to 2.

_PROOF_TABLES = ("message_requests", "posts", "deliveries", "mailboxes", "events")
_PROOF_INDEXES = ("events_by_audience",)
# The columns whose CHECKs refused any value get the keys they have beside their own tables.
_PROOF_KEYS = (
    """ALTER TABLE posts
        DROP CONSTRAINT posts_job_id_check,
        DROP CONSTRAINT posts_conversation_id_check,
        DROP CONSTRAINT posts_conversation_seq_check,
        DROP CONSTRAINT posts_alias_id_check,
        ADD FOREIGN KEY (job_id) REFERENCES jobs(id),
        ADD FOREIGN KEY (conversation_id) REFERENCES conversations(id),
        ADD FOREIGN KEY (alias_id) REFERENCES aliases(id),
        ADD CHECK ((conversation_id IS NULL) = (conversation_seq IS NULL)),
        ADD UNIQUE (conversation_id, conversation_seq)""",
    """ALTER TABLE events
        DROP CONSTRAINT events_job_id_check,
        ADD FOREIGN KEY (job_id) REFERENCES jobs(id),
        ADD UNIQUE (job_id, seq)""",
)


def _require_proof(conn: PostgresConnection) -> None:
    if changed := _difference(catalogue(conn), _reference(conn, _MESSAGE_TABLES)):
        raise SchemaMismatch(
            f"PostgreSQL schema {conn.schema} is neither an installed workspace nor an unchanged version 1 store:"
            f" {changed}"
        )


def _complete_proof(conn: PostgresConnection) -> None:
    """Change the five tables in place, so their rows and identity positions stay where they are."""
    _run(conn, (statement for name, statement in TABLES.items() if name not in _PROOF_TABLES))
    conn.execute(WORKSPACE_TABLE)
    for table in _PROOF_TABLES:
        columns = conn.execute(
            f"SELECT attname FROM pg_attribute WHERE attrelid = '{table}'::regclass"
            " AND atttypid = 'text'::regtype AND attnum > 0 AND NOT attisdropped ORDER BY attnum"
        ).fetchall()
        changes = ", ".join(f'ALTER COLUMN "{name}" TYPE TEXT COLLATE "C"' for (name,) in columns)
        conn.execute(f"ALTER TABLE {table} {changes}")
    _run(conn, _PROOF_KEYS)
    _run(conn, (statement for name, statement in INDEXES.items() if name not in _PROOF_INDEXES))
    _run(conn, VIEWS.values())


# What an installation records, and what every use of it checks.


def _seed(conn: PostgresConnection) -> None:
    """The rows a new SQLite database starts with, and their meanings, are in `store._ensure_schema`."""
    conn.execute(
        "INSERT INTO log_meta (key, value)"
        " VALUES ('log_epoch', :epoch), ('pruned_through', '0'), ('inspections_since', :since)",
        {"epoch": secrets.token_hex(16), "since": datetime.now(UTC).isoformat()},
    )


def _record(conn: PostgresConnection, owner: WorkspaceOwner, *, upgraded_from: int | None) -> None:
    """Give the runtime role its rights, and write the workspace's identity and shape."""
    role = f'"{owner.runtime_role}"'
    conn.execute(f"GRANT USAGE ON SCHEMA {conn.schema} TO {role}")
    conn.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {', '.join(TABLES)} TO {role}")
    conn.execute(f"GRANT SELECT ON {', '.join(VIEWS)}, baton_workspace TO {role}")
    conn.execute(
        "INSERT INTO baton_workspace (workspace, installation_id, schema_version, runtime_role, catalogue_digest,"
        " installed_at, upgraded_from)"
        " VALUES (:workspace, :installation_id, :version, :runtime_role, :digest, :installed_at, :upgraded_from)",
        {
            "workspace": owner.workspace,
            "installation_id": f"install_{secrets.token_hex(16)}",
            "version": POSTGRES_SCHEMA_VERSION,
            "runtime_role": owner.runtime_role,
            "digest": _digest(catalogue(conn)),
            "installed_at": datetime.now(UTC).isoformat(),
            "upgraded_from": upgraded_from,
        },
    )


def _verified_for(conn: PostgresConnection, owner: WorkspaceOwner) -> Installation:
    found = _verified(conn, owner.workspace)
    if found.runtime_role != owner.runtime_role:
        raise ConfigError(f"PostgreSQL schema {conn.schema} was installed for another runtime role")
    return found


def _verified(conn: PostgresConnection, workspace: str) -> Installation:
    """The installed workspace, once its version, shape, name and both roles' rights are what Baton left."""
    schema = _schema(conn)
    if schema is None:
        raise SchemaMismatch(f"there is no PostgreSQL schema {conn.schema}")
    if not schema["usable"]:
        raise ConfigError(f"this PostgreSQL role may not use schema {conn.schema}")
    if not schema["recorded"]:
        raise SchemaMismatch(
            f"PostgreSQL schema {conn.schema} is not an installed workspace; a version 1 store must be upgraded"
        )
    rows = conn.execute("SELECT * FROM baton_workspace").fetchall()
    if len(rows) != 1 or "schema_version" not in rows[0].keys():
        raise SchemaMismatch(f"PostgreSQL schema {conn.schema} has a damaged workspace record")
    [record] = rows
    if record["schema_version"] != POSTGRES_SCHEMA_VERSION:
        raise SchemaMismatch(
            f"PostgreSQL schema {conn.schema} is version {record['schema_version']}, and this baton needs"
            f" version {POSTGRES_SCHEMA_VERSION}"
        )
    if record["catalogue_digest"] != _digest(catalogue(conn)):
        raise SchemaMismatch(f"PostgreSQL schema {conn.schema} has changed since Baton installed or upgraded it")
    if record["workspace"] != workspace:
        raise SchemaMismatch(f"PostgreSQL schema {conn.schema} belongs to another workspace")
    _check_role(conn, record["runtime_role"])
    _check_rights(conn, record["runtime_role"])
    return Installation(
        workspace=record["workspace"],
        installation_id=record["installation_id"],
        schema_version=record["schema_version"],
        runtime_role=record["runtime_role"],
        installed_at=record["installed_at"],
        upgraded_from=record["upgraded_from"],
    )


# Each column names one way the runtime role, or who else reaches the schema, is not as installed.
_ROLE = """
    SELECT NOT r.rolcanlogin OR r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls
             OR EXISTS (SELECT 1 FROM pg_auth_members m WHERE m.member = r.oid)
             OR has_database_privilege(r.oid, current_database(), 'CREATE') AS broad,
           NOT has_schema_privilege(r.oid, n.oid, 'USAGE') OR has_schema_privilege(r.oid, n.oid, 'CREATE') AS misplaced,
           EXISTS (SELECT 1 FROM pg_class c WHERE c.relname = 'baton_workspace' AND c.relnamespace <> n.oid
                     AND has_schema_privilege(r.oid, c.relnamespace, 'USAGE')) AS elsewhere,
           EXISTS (SELECT 1 FROM aclexplode(n.nspacl) a WHERE a.grantee NOT IN (n.nspowner, r.oid)) AS shared,
           EXISTS (SELECT 1 FROM pg_class c WHERE c.relnamespace = n.oid AND c.relowner <> n.nspowner) AS foreign_owner
      FROM pg_roles r CROSS JOIN pg_namespace n
     WHERE r.rolname = :role AND n.nspname = :schema"""
_ACTIONS = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
_RIGHTS = (
    "SELECT c.relname, "
    + ", ".join(f"has_table_privilege(r.oid, c.oid, '{action}')" for action in _ACTIONS)
    + f" FROM pg_class c JOIN pg_roles r ON r.rolname = :role {_IN_SCHEMA} AND c.relkind IN ('r', 'v')"
)


def _check_role(conn: PostgresConnection, role: str) -> None:
    found = conn.execute(_ROLE, {"role": role, "schema": conn.schema}).fetchone()
    if found is None:
        raise ConfigError(f"there is no PostgreSQL role {role}")
    for flaw, reason in (
        ("broad", f"role {role} must be a plain login role: no attributes, memberships or CREATE on the database"),
        ("misplaced", f"role {role} must have USAGE and not CREATE on schema {conn.schema}"),
        ("elsewhere", f"role {role} also reaches another workspace: give each workspace its own"),
        ("shared", f"schema {conn.schema} is granted to a role other than its owner and {role}"),
        ("foreign_owner", f"schema {conn.schema} holds a relation its owner does not own"),
    ):
        if found[flaw]:
            raise ConfigError(f"PostgreSQL {reason}")


def _check_rights(conn: PostgresConnection, role: str) -> None:
    for name, *held in conn.execute(_RIGHTS, {"role": role, "schema": conn.schema}).fetchall():
        writes = name in TABLES  # The views and the workspace's own record are read-only.
        if held != [True, writes, writes, writes, False, False, False]:
            raise ConfigError(f"PostgreSQL role {role} does not have a runtime role's exact rights on {name}")
