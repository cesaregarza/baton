"""The complete PostgreSQL workspace schema: its parity with SQLite, its lifecycle and what it refuses.

The inventory of names runs everywhere. Everything else needs the disposable service of tests/README.md, whose user
must be a superuser: each test makes its own owner and runtime roles, and drops only those and what they own.
"""

from __future__ import annotations

import json
import os
import re
import time
import traceback
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from conftest import make_config
from test_postgres_messages import ENV, counts, send, stored
from test_worker_assignments import provision_arguments

import baton
from baton import assignment_peers, assignments, for_you, messages
from baton.config import Assignments, ConfigError
from baton.database import SCHEMA_VERSION, Connection, SchemaMismatch, connect, postgres, postgres_workspace, schema
from baton.database.postgres import PostgresConnection, PostgresTarget, connect_postgres, create_message_store, lock_key
from baton.database.postgres_schema import (
    INDEXES,
    NOT_PORTED,
    POSTGRES_SCHEMA_VERSION,
    SQLITE_SCHEMA_VERSION,
    TABLES,
    VIEWS,
)
from baton.database.postgres_workspace import (
    Inspection,
    Installation,
    WorkspaceOwner,
    WorkspaceRuntime,
    inspect_workspace,
    install_workspace,
    open_workspace,
    upgrade_workspace,
)


@dataclass
class Service:
    """One owner role, and a runtime role for each of two workspaces."""

    admin: PostgresTarget
    run: str

    def role(self, name: str) -> str:
        return f"baton_test_{name}_{self.run}"

    def workspace(self, name: str) -> WorkspaceOwner:
        login = self.role("owner")
        target = replace(self.admin, user=login, password=login, schema=self.role(f"store_{name}"))
        return WorkspaceOwner(workspace=name, target=target, runtime_role=self.role(name))

    def runtime(self, owner: WorkspaceOwner, installed: Installation) -> WorkspaceRuntime:
        target = replace(owner.target, user=owner.runtime_role, password=owner.runtime_role)
        return WorkspaceRuntime(workspace=owner.workspace, installation_id=installed.installation_id, target=target)


@pytest.fixture
def service() -> Iterator[Service]:
    if not os.environ.get(f"{ENV}HOST"):
        pytest.skip(f"set {ENV}HOST to a disposable PostgreSQL service")
    admin = PostgresTarget(
        host=os.environ[f"{ENV}HOST"],
        port=int(os.environ.get(f"{ENV}PORT", "5432")),
        database=os.environ[f"{ENV}DATABASE"],
        user=os.environ[f"{ENV}USER"],
        password=os.environ.get(f"{ENV}PASSWORD"),
        schema="baton_test_admin",
    )
    made = Service(admin, uuid.uuid4().hex[:12])
    roles = [made.role(name) for name in ("owner", "one", "two")]
    with connect_postgres(admin) as conn:
        for role in roles:
            conn.execute(f"CREATE ROLE {role} LOGIN PASSWORD '{role}'")
        conn.execute(f'GRANT CREATE ON DATABASE "{admin.database}" TO {roles[0]}')
    try:
        yield made
    finally:
        with connect_postgres(admin) as conn:
            for role in roles:
                conn.execute(f"DROP OWNED BY {role} CASCADE")
            for role in roles:
                conn.execute(f"DROP ROLE {role}")


def cut_off(service: Service, conn: Connection) -> None:
    """End the connection's server session, which the client learns from its next statement."""
    pid = conn.execute("SELECT pg_backend_pid()").one()[0]
    with connect_postgres(service.admin) as admin:
        admin.execute("SELECT pg_terminate_backend(:pid, 5000)", {"pid": pid}).one()


def wait_for_locks(admin: Connection, role: str, number: int) -> None:
    """Return once that many of the role's sessions are waiting for an advisory lock."""
    waiting = (
        "SELECT COUNT(*) FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid"
        " WHERE l.locktype = 'advisory' AND NOT l.granted AND a.usename = :role"
    )
    deadline = time.monotonic() + 20
    while admin.execute(waiting, {"role": role}).one()[0] < number:
        assert time.monotonic() < deadline, f"{number} sessions of {role} never waited for a lock"
        time.sleep(0.01)


def whole_sqlite(tmp_path: Path) -> Connection:
    """A fresh workspace database with every optional table `schema.py` declares, in whichever constant."""
    db = connect(tmp_path / "baton.db")
    for value in vars(schema).values():
        for statement in value if isinstance(value, tuple) else (value,):
            if isinstance(statement, str) and statement.startswith("CREATE"):
                db.execute(statement)
    return db


def test_every_sqlite_object_is_ported_or_named_as_left_out(tmp_path: Path) -> None:
    with whole_sqlite(tmp_path) as db:
        found = {row[0] for row in db.execute("SELECT name FROM sqlite_master") if not row[0].startswith("sqlite_")}
    assert NOT_PORTED.keys() <= found
    derived = tuple(f"{name}_" for name in NOT_PORTED if name.endswith("_fts"))
    expected = {name for name in found if name not in NOT_PORTED and not name.startswith(derived)}
    assert TABLES.keys() | INDEXES.keys() | VIEWS.keys() == expected
    assert SQLITE_SCHEMA_VERSION == SCHEMA_VERSION, "port the new SQLite step, then raise both PostgreSQL constants"

    # Tables declared outside `database/` are private state in files of their own. docs/postgres.md lists them, so a
    # new one is either workspace data to port or another entry there.
    package = Path(baton.__file__).parent
    declaring = {
        path.relative_to(package).as_posix()
        for path in package.rglob("*.py")
        if path.parent.name != "database" and re.search(r"CREATE (VIRTUAL )?TABLE", path.read_text())
    }
    assert declaring == {
        "experiments/secretary/attention/backlog.py",
        "experiments/secretary/attention/health.py",
        "experiments/secretary/attention/state.py",
        "experiments/graph/entries.py",
        "experiments/secretary/integration/instance.py",
        "swarm/observer.py",
        "swarm/pipeline/lineage.py",
    }


TYPES = {"TEXT": "text", "INTEGER": "bigint", "REAL": "double precision", "BLOB": "bytea"}


def bare(default: str | None) -> str | None:
    return None if default is None else re.sub(r"::\w+|'", "", default)


def bare_index(sql: str) -> str:
    return re.sub(r'IF NOT EXISTS|USING btree|::\w+|[\s()"]', "", sql)


def sqlite_table(db: Connection, table: str) -> dict[str, Any]:
    info = db.execute(f"PRAGMA table_info({table})").fetchall()
    key = tuple(row["name"] for row in sorted(info, key=lambda row: row["pk"]) if row["pk"])
    columns = {}
    for row in info:
        identity = row["type"] == "INTEGER" and key == (row["name"],)
        kind = "integer" if (table, row["name"]) == ("posts", "needs_decision") else TYPES[row["type"]]
        columns[row["name"]] = (
            kind,
            bool(row["notnull"] or row["pk"]),
            "a" if identity else "",
            "C" if kind == "text" else None,
            bare(row["dflt_value"]),
        )
    unique = {
        tuple(column["name"] for column in db.execute(f"PRAGMA index_info({index['name']})"))
        for index in db.execute(f"PRAGMA index_list({table})").fetchall()
        if index["origin"] == "u"
    }
    foreign = {
        (row["from"], row["table"], row["to"], row["on_delete"])
        for row in db.execute(f"PRAGMA foreign_key_list({table})")
    }
    [sql] = db.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).one()
    return {"columns": columns, "key": key, "unique": unique, "foreign": foreign, "checks": sql.count("CHECK")}


def names(definition: str) -> tuple[str, ...]:
    return tuple(name.strip('" ') for name in definition.partition("(")[2].partition(")")[0].split(","))


def postgres_table(lines: list[list[Any]], table: str) -> dict[str, Any]:
    columns = {}
    for kind, owner, *rest in lines:
        if (kind, owner) == ("column", table):
            name, type_name, required, identity, generated, collation, default = rest
            assert generated == ""
            columns[name] = (type_name, required, identity, collation, bare(default))
    constraints = [(line[3], line[5]) for line in lines if line[:2] == ["constraint", table]]
    [key] = [names(definition) for kind, definition in constraints if kind == "p"] or [()]
    foreign = set()
    for kind, definition in constraints:
        if kind == "f":
            match = re.fullmatch(r"FOREIGN KEY \((\w+)\) REFERENCES (\w+)\((\w+)\)(?: ON DELETE (\w+))?", definition)
            assert match, definition
            foreign.add((*match.groups()[:3], match[4] or "NO ACTION"))
    return {
        "columns": columns,
        "key": key,
        "unique": {names(definition) for kind, definition in constraints if kind == "u"},
        "foreign": foreign,
        "checks": sum(kind == "c" for kind, _ in constraints),
    }


def shape(owner: WorkspaceOwner) -> list[str]:
    with connect_postgres(owner.target) as conn:
        return postgres_workspace.catalogue(conn)


def test_every_column_key_and_index_matches_sqlite(service: Service, tmp_path: Path) -> None:
    one = service.workspace("one")
    install_workspace(one)
    lines = [json.loads(line) for line in shape(one)]
    with whole_sqlite(tmp_path) as db:
        for table in TABLES:
            assert postgres_table(lines, table) == sqlite_table(db, table), table
        indexes = {row[0]: bare_index(row[1]) for row in db.execute("SELECT name, sql FROM sqlite_master") if row[1]}
        definitions = {bare_index(line[3]) for line in lines if line[0] == "index"}
        for index in INDEXES:
            assert indexes[index] in definitions, index
        for view in VIEWS:
            columns = {row["name"] for row in db.execute(f"PRAGMA table_info({view})")}
            assert {line[2] for line in lines if line[:2] == ["column", view]} == columns


def test_two_workspaces_hold_the_same_names_apart_and_reach_only_their_own(service: Service) -> None:
    one, two = service.workspace("one"), service.workspace("two")
    assert inspect_workspace(one) == Inspection(state="absent")
    first, second = install_workspace(one), install_workspace(two)
    assert (first.schema_version, first.upgraded_from) == (POSTGRES_SCHEMA_VERSION, None)
    assert first.installation_id != second.installation_id
    # Repeating either operation finds the same installation.
    assert install_workspace(one) == upgrade_workspace(one) == first
    assert inspect_workspace(one) == Inspection(state="current", installation=first)

    request_id = messages.new_request_id()
    with open_workspace(service.runtime(one, first)) as a, open_workspace(service.runtime(two, second)) as b:
        sent, other = send(a, "same words", request_id), send(b, "same words", request_id)
        assert (sent["created"], sent["seq"], other["created"], other["seq"]) == (True, 1, True, 1)
        assert sent["message_id"] != other["message_id"]
        send(a, "only here")
        assert (counts(a), counts(b)) == (stored(2), stored(1))
        assert (messages.unread(a, "worker"), messages.unread(b, "worker")) == (2, 1)
        assert send(a, "same words", request_id) == {**sent, "created": False}
        read = a.execute("SELECT text, at FROM messages WHERE id = :id", {"id": sent["message_id"]}).one()
        assert read["text"] == "same words"
        epochs = [conn.execute("SELECT value FROM log_meta WHERE key = 'log_epoch'").one()[0] for conn in (a, b)]
        assert epochs[0] != epochs[1]

        # The database refuses these itself, whatever the code on this connection asks for.
        for refused in (
            f"SELECT 1 FROM {two.target.schema}.posts",
            f"INSERT INTO {two.target.schema}.cursors (name, pos) VALUES ('worker', 1)",
            "UPDATE baton_workspace SET workspace = 'two'",
            "CREATE TABLE extra (x BIGINT)",
            "ALTER TABLE posts ADD COLUMN extra BIGINT",
            "TRUNCATE cursors",
        ):
            with pytest.raises(Exception, match="permission denied|must be owner"):
                a.execute(refused)
        with pytest.raises(Exception, match="foreign key"):
            with a.transaction():
                messages.Post(sender="planner", text="board").deliver(a, [], conversation_id="none", conversation_seq=1)
        assert (counts(a), counts(b)) == (stored(2), stored(1))


def test_a_wrong_target_identity_or_role_is_refused(service: Service) -> None:
    one, two = service.workspace("one"), service.workspace("two")
    first, second = install_workspace(one), install_workspace(two)
    runtime = service.runtime(one, first)
    for wrong, why in (
        (replace(runtime, workspace="two"), "another workspace"),
        (replace(runtime, installation_id=second.installation_id), "another installation"),
        (replace(runtime, target=replace(runtime.target, schema=two.target.schema)), "may not use"),
        (replace(runtime, target=replace(runtime.target, schema="baton_test_missing")), "there is no"),
        (replace(runtime, target=one.target), "only as its runtime role"),
        (replace(runtime, target=replace(service.admin, schema=one.target.schema)), "only as its runtime role"),
    ):
        with pytest.raises(ConfigError, match=why):
            open_workspace(wrong)
    for wrong_owner, why in (
        (replace(one, workspace="two"), "another workspace"),
        (replace(one, runtime_role=two.runtime_role), "another runtime role"),
        (replace(one, target=replace(service.admin, schema=one.target.schema)), "superuser"),
        (replace(one, target=service.runtime(two, second).target), "owned by another role"),
    ):
        for operation in (install_workspace, inspect_workspace, upgrade_workspace):
            with pytest.raises(ConfigError, match=why):
                operation(wrong_owner)

    # A third workspace may not borrow a runtime role, and the refused installation leaves no schema behind.
    third = replace(service.workspace("three"), runtime_role=one.runtime_role)
    with pytest.raises(ConfigError, match="another workspace"):
        install_workspace(third)
    assert inspect_workspace(third) == Inspection(state="absent")
    with pytest.raises(SchemaMismatch, match="there is no"):
        upgrade_workspace(third)
    open_workspace(runtime).close()

    # A login that its settings switch to the right role could switch back, so the role it acts as is not enough.
    login = service.role("two")
    switched = replace(one.target, user=login, password=login)
    for role, operation, argument in (
        (one.runtime_role, open_workspace, replace(runtime, target=switched)),
        (one.target.user, inspect_workspace, replace(one, target=switched)),
        (one.target.user, install_workspace, replace(one, target=switched)),
        (one.target.user, upgrade_workspace, replace(one, target=switched)),
    ):
        with connect_postgres(service.admin) as admin:
            admin.execute(f"GRANT {role} TO {login}")
            admin.execute(f"ALTER ROLE {login} SET role = '{role}'")
            with connect_postgres(switched) as conn:
                assert tuple(conn.execute("SELECT session_user, current_user").one()) == (login, role)
            with pytest.raises(ConfigError, match="must act as itself"):
                operation(argument)
            admin.execute(f"ALTER ROLE {login} RESET role")
            admin.execute(f"REVOKE {role} FROM {login}")


def test_any_change_to_the_schema_version_or_rights_is_refused(service: Service) -> None:
    one = service.workspace("one")
    runtime = service.runtime(one, install_workspace(one))
    name, role, other = one.target.schema, one.runtime_role, service.role("two")
    newer = POSTGRES_SCHEMA_VERSION + 1
    changes = (
        (one.target, "DROP INDEX posts_by_parent", INDEXES["posts_by_parent"], "has changed"),
        (one.target, "ALTER TABLE jobs ADD COLUMN extra TEXT", "ALTER TABLE jobs DROP COLUMN extra", "has changed"),
        (
            one.target,
            "ALTER TABLE events DROP CONSTRAINT events_job_id_fkey",
            "ALTER TABLE events ADD FOREIGN KEY (job_id) REFERENCES jobs(id)",
            "has changed",
        ),
        (one.target, "CREATE TABLE stray (x BIGINT)", "DROP TABLE stray", "has changed"),
        (
            one.target,
            "ALTER SEQUENCE events_pos_seq CACHE 20",
            "ALTER SEQUENCE events_pos_seq CACHE 1",
            "has changed",
        ),
        # Each undo puts back another valid value, as a prune or a new epoch would. An INSERT also proves that the
        # refused operations had not put the row back themselves.
        (
            one.target,
            "DELETE FROM log_meta WHERE key = 'log_epoch'",
            f"INSERT INTO log_meta (key, value) VALUES ('log_epoch', '{'f' * 32}')",
            "no valid log_epoch",
        ),
        (
            one.target,
            "DELETE FROM log_meta WHERE key = 'pruned_through'",
            "INSERT INTO log_meta (key, value) VALUES ('pruned_through', '7')",
            "no valid pruned_through",
        ),
        (
            one.target,
            "DELETE FROM log_meta WHERE key = 'inspections_since'",
            "INSERT INTO log_meta (key, value) VALUES ('inspections_since', '2026-01-02T03:04:05+00:00')",
            "no valid inspections_since",
        ),
        (
            one.target,
            "UPDATE log_meta SET value = '-1' WHERE key = 'pruned_through'",
            "UPDATE log_meta SET value = '8' WHERE key = 'pruned_through'",
            "no valid pruned_through",
        ),
        (
            one.target,
            f"UPDATE baton_workspace SET schema_version = {newer}",
            f"UPDATE baton_workspace SET schema_version = {POSTGRES_SCHEMA_VERSION}",
            f"is version {newer}",
        ),
        (one.target, f"REVOKE INSERT ON posts FROM {role}", f"GRANT INSERT ON posts TO {role}", "rights on posts"),
        (one.target, f"GRANT TRUNCATE ON posts TO {role}", f"REVOKE TRUNCATE ON posts FROM {role}", "exact rights"),
        (one.target, f"GRANT MAINTAIN ON posts TO {role}", f"REVOKE MAINTAIN ON posts FROM {role}", "rights on posts"),
        (
            one.target,
            f"GRANT UPDATE (workspace) ON baton_workspace TO {role}",
            f"REVOKE UPDATE (workspace) ON baton_workspace FROM {role}",
            "rights on baton_workspace",
        ),
        (
            one.target,
            f"GRANT SELECT ON posts TO {role} WITH GRANT OPTION",
            f"REVOKE GRANT OPTION FOR SELECT ON posts FROM {role}",
            "rights on posts",
        ),
        (
            one.target,
            f"GRANT UPDATE ON SEQUENCE events_pos_seq TO {role}",
            f"REVOKE UPDATE ON SEQUENCE events_pos_seq FROM {role}",
            "rights on events_pos_seq",
        ),
        (
            one.target,
            f"GRANT USAGE ON SCHEMA {name} TO {role} WITH GRANT OPTION",
            f"REVOKE GRANT OPTION FOR USAGE ON SCHEMA {name} FROM {role}",
            "grant neither",
        ),
        (
            one.target,
            f"GRANT CREATE ON SCHEMA {name} TO {role}",
            f"REVOKE CREATE ON SCHEMA {name} FROM {role}",
            "USAGE and not CREATE",
        ),
        (
            one.target,
            f"GRANT USAGE ON SCHEMA {name} TO {other}",
            f"REVOKE USAGE ON SCHEMA {name} FROM {other}",
            "granted to a role other",
        ),
        (service.admin, f"GRANT {other} TO {role}", f"REVOKE {other} FROM {role}", "plain login role"),
        (service.admin, f"ALTER ROLE {role} CREATEDB", f"ALTER ROLE {role} NOCREATEDB", "plain login role"),
    )
    for target, change, undo, why in changes:
        with connect_postgres(target) as conn:
            conn.execute(change)
            for operation, argument in (
                (open_workspace, runtime),
                (inspect_workspace, one),
                (install_workspace, one),
                (upgrade_workspace, one),
            ):
                with pytest.raises(ConfigError, match=why):
                    operation(argument)
            conn.execute(undo)
        open_workspace(runtime).close()  # Only that change was refused, and nothing repaired it.


def rows(conn: Connection) -> dict[str, list[tuple[Any, ...]]]:
    tables = ("message_requests", "posts", "deliveries", "mailboxes", "events")
    return {table: sorted((tuple(row) for row in conn.execute(f"SELECT * FROM {table}")), key=repr) for table in tables}


def test_a_version_1_store_upgrades_whole_or_not_at_all(service: Service, monkeypatch: pytest.MonkeyPatch) -> None:
    one, two = service.workspace("one"), service.workspace("two")
    request_id = messages.new_request_id()
    with connect_postgres(one.target) as conn:
        create_message_store(conn)
        sent = send(conn, "kept", request_id)
        send(conn, "also kept", sender="reviewer")
        before = rows(conn)
    assert inspect_workspace(one) == Inspection(state="proof")
    with pytest.raises(SchemaMismatch, match="must be upgraded"):
        install_workspace(one)

    # Both interruptions come after the last schema change and before the workspace is recorded.
    seed = postgres_workspace._seed

    def fails(conn: PostgresConnection) -> None:
        seed(conn)
        raise RuntimeError("stopped here")

    def loses_its_connection(conn: PostgresConnection) -> None:
        seed(conn)
        cut_off(service, conn)
        conn.execute("SELECT 1")

    for broken, why in (
        (fails, "stopped here"),
        (loses_its_connection, "terminating connection|server closed the connection"),
    ):
        with monkeypatch.context() as patched:
            patched.setattr(postgres_workspace, "_seed", broken)
            with pytest.raises(Exception, match=why):
                upgrade_workspace(one)
            with pytest.raises(Exception, match=why):
                install_workspace(two)
        assert (inspect_workspace(one).state, inspect_workspace(two).state) == ("proof", "absent")
        with connect_postgres(one.target) as conn:
            assert rows(conn) == before

    # A store that somebody started to change by hand is not taken for version 1.
    for change, undo in (
        ("ALTER TABLE posts DROP CONSTRAINT posts_job_id_check", "ALTER TABLE posts ADD CHECK (job_id IS NULL)"),
        ("ALTER SEQUENCE events_pos_seq CACHE 20", "ALTER SEQUENCE events_pos_seq CACHE 1"),
    ):
        with connect_postgres(one.target) as conn:
            conn.execute(change)
            for operation in (inspect_workspace, install_workspace, upgrade_workspace):
                with pytest.raises(SchemaMismatch):
                    operation(one)
            assert rows(conn) == before
            conn.execute(undo)

    upgraded = upgrade_workspace(one)
    assert upgraded.upgraded_from == 1
    assert upgrade_workspace(one) == install_workspace(one) == upgraded
    install_workspace(two)
    assert shape(one) == shape(two)
    with open_workspace(service.runtime(one, upgraded)) as conn:
        assert rows(conn) == before
        assert send(conn, "kept", request_id) == {**sent, "created": False}
        assert send(conn, "after the upgrade")["seq"] == 3
        assert [row["seq"] for row in conn.execute("SELECT seq FROM events ORDER BY pos")] == [1, 2, 3]
        assert counts(conn) == stored(3)


def test_features_refused_on_a_version_1_store_leave_it_ready_to_upgrade(
    service: Service, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    one = service.workspace("one")
    host = make_config(tmp_path).config
    config = replace(host, assignments=Assignments(enabled=True, issuer_roles=("planner",)))
    request_id = messages.new_request_id()
    # The owner made this store, so the server itself would let it add the tables.
    with connect_postgres(one.target) as conn:
        create_message_store(conn)
        sent = send(conn, "kept", request_id)
        before, made = rows(conn), postgres_workspace.catalogue(conn)

        def refused(use: Callable[[], object]) -> None:
            with pytest.raises(SchemaMismatch, match="lacks this feature's tables"):
                use()
            assert not conn.in_transaction
            assert (postgres_workspace.catalogue(conn), rows(conn)) == (made, before)

        arguments = provision_arguments(membership_token_digest="0" * 64)
        refused(lambda: assignments.provision(conn, config, "planner", **arguments))
        refused(lambda: assignments.revoke(conn, config, "planner", member_id="member-measure"))
        refused(lambda: for_you.ensure_schema(conn))
        refused(lambda: for_you.ensure_schema(conn, telemetry_days=30))
        with monkeypatch.context() as patched:  # Past the first tables, the extensions refuse for themselves.
            patched.setattr(assignments, "ensure_schema", lambda conn: None)
            refused(lambda: assignments.ensure_result_schema(conn))
            refused(lambda: assignment_peers.ensure_schema(conn))
        assert send(conn, "kept", request_id) == {**sent, "created": False}
        assert send(conn, "still version 1")["seq"] == 2

    assert inspect_workspace(one) == Inspection(state="proof")
    upgraded = upgrade_workspace(one)
    assert upgraded.upgraded_from == 1
    with open_workspace(service.runtime(one, upgraded)) as conn:
        assert send(conn, "kept", request_id) == {**sent, "created": False}
        assert send(conn, "after the upgrade")["seq"] == 3
        assert counts(conn) == stored(3)
        # The same calls find their tables now.
        for_you.ensure_schema(conn, telemetry_days=30)
        assert assignments.provision(conn, config, "planner", **arguments)["replayed"] is False


def test_concurrent_installs_agree_and_opens_wait_for_a_schema_change(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    one = service.workspace("one")
    with ThreadPoolExecutor(3) as pool:
        installed, *others = pool.map(install_workspace, [one] * 3)
    assert others == [installed, installed]
    runtime = service.runtime(one, installed)

    def work(number: int) -> int:
        with open_workspace(runtime) as conn:
            return send(conn, f"from {number}")["seq"]

    with connect_postgres(service.admin) as admin, ThreadPoolExecutor(3) as pool:
        with connect_postgres(one.target) as holder:  # as an owner holds it while changing the schema
            holder.execute("SELECT pg_advisory_lock(:key)", {"key": lock_key("schema", one.target.schema)}).one()
            futures = [pool.submit(work, number) for number in range(3)]
            wait_for_locks(admin, one.runtime_role, 3)
        assert sorted(future.result(timeout=40) for future in futures) == [1, 2, 3]

    # The two never overlap: neither a change under an open workspace, nor an open in the middle of a change.
    monkeypatch.setattr(postgres, "_LOCK_TIMEOUT", "2s")
    with open_workspace(runtime):
        with pytest.raises(ConfigError, match="in use or being changed"):
            upgrade_workspace(one)
        assert inspect_workspace(one) == Inspection(state="current", installation=installed)
        open_workspace(runtime).close()

    two, seed = service.workspace("two"), postgres_workspace._seed

    def opened_too_early(conn: PostgresConnection) -> None:
        seed(conn)
        with pytest.raises(ConfigError, match="in use or being changed"):
            open_workspace(service.runtime(two, installed))

    monkeypatch.setattr(postgres_workspace, "_seed", opened_too_early)
    second = install_workspace(two)
    open_workspace(service.runtime(two, second)).close()


def test_two_schemas_changed_at_once_cannot_share_a_runtime_role(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    one = service.workspace("one")
    absent = replace(service.workspace("two"), runtime_role=one.runtime_role)
    proof = replace(service.workspace("three"), runtime_role=one.runtime_role)
    with connect_postgres(proof.target) as conn:
        create_message_store(conn)
        send(conn, "kept")
        before = rows(conn)
    granted, resume, record = Event(), Event(), postgres_workspace._record

    def holds_its_grants(conn: PostgresConnection, owner: WorkspaceOwner, *, upgraded_from: int | None) -> None:
        record(conn, owner, upgraded_from=upgraded_from)
        if owner == one:
            granted.set()
            assert resume.wait(40), "the test never let the first installation commit"

    monkeypatch.setattr(postgres_workspace, "_record", holds_its_grants)
    with connect_postgres(service.admin) as admin, ThreadPoolExecutor(3) as pool:
        first = pool.submit(install_workspace, one)
        try:
            assert granted.wait(20), "the first installation never reached its grants"
            others = [pool.submit(install_workspace, absent), pool.submit(upgrade_workspace, proof)]
            wait_for_locks(admin, one.target.user, 2)
        finally:
            resume.set()
        installed = first.result(timeout=40)
        for other in others:
            with pytest.raises(ConfigError, match="reaches another workspace"):
                other.result(timeout=40)
    assert (inspect_workspace(absent).state, inspect_workspace(proof).state) == ("absent", "proof")
    with connect_postgres(proof.target) as conn:
        assert rows(conn) == before
    open_workspace(service.runtime(one, installed)).close()


def test_a_lost_connection_never_reaches_the_installation_that_replaced_its_own(service: Service) -> None:
    one = service.workspace("one")
    runtime = service.runtime(one, install_workspace(one))
    with open_workspace(runtime) as conn:
        cut_off(service, conn)
        with pytest.raises(Exception, match="terminating connection|server closed the connection"):
            conn.execute("SELECT 1")
        with connect_postgres(one.target) as owner:  # The lock that kept the owner out went with the session.
            owner.execute(f"DROP SCHEMA {one.target.schema} CASCADE")
        replaced = install_workspace(one)
        insert = "INSERT INTO cursors (name, pos) VALUES ('worker', 1)"
        for use in (
            lambda: conn.execute(insert),
            lambda: conn.executemany("INSERT INTO cursors (name, pos) VALUES (%(name)s, 1)", [{"name": "worker"}]),
            lambda: send(conn, "to the old one"),
            lambda: conn.max_parameters,
            conn.commit,
        ):
            conn.rollback()  # After this SQLAlchemy would connect again.
            with pytest.raises(RuntimeError, match="was lost"):
                use()
    with pytest.raises(SchemaMismatch, match="another installation"):
        open_workspace(runtime)
    with open_workspace(service.runtime(one, replaced)) as conn:
        assert counts(conn) == stored(0)
        assert conn.execute("SELECT COUNT(*) FROM cursors").one()[0] == 0


def test_an_unreachable_service_is_an_error_without_its_password(service: Service) -> None:
    one = service.workspace("one")
    target = replace(one.target, port=1, password="hunter-hunter-hunter")  # Port 1 has no listener.
    owner = replace(one, target=target)
    runtime = WorkspaceRuntime(workspace="one", installation_id="install_none", target=target)
    for operation, argument in (
        (install_workspace, owner),
        (inspect_workspace, owner),
        (upgrade_workspace, owner),
        (open_workspace, runtime),
    ):
        with pytest.raises(Exception, match="connection") as refused:
            operation(argument)
        assert type(refused.value).__module__.startswith("psycopg")
        assert "hunter-hunter" not in "".join(traceback.format_exception(refused.value)) + repr(argument)


def test_an_owner_configuration_needs_two_roles_and_plain_names() -> None:
    target = PostgresTarget(host="db.example.test", database="example", user="owner", schema="example")
    for workspace, runtime_role in (("one", "owner"), ("one", 'a"; DROP'), ("one", ""), ("One", "runtime"), ("", "r")):
        with pytest.raises(ConfigError):
            WorkspaceOwner(workspace=workspace, target=target, runtime_role=runtime_role)
