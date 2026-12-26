"""A host whose operator put its workspace on PostgreSQL, from its own TOML file to every consumer of the store.

No case replaces the function that opens the store: each host loads the file an operator would write. The cases about
settings and local files need neither the service nor the driver. Everything here is fictional.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import traceback
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import test_postgres_workspace
from conftest import Host
from secretary_support import explicit_policy
from test_aliases import dispatch, rpc
from test_postgres_workspace import Service, cut_off
from test_secretary_archive import _result as summary
from test_wakes import Recorder
from test_worker_assignments import call, provision_member, worker_call

from baton import auth, cli, dashboard, datadir, for_you_signals, messages, wakes
from baton import config as config_module
from baton.agents.secretary.attention.archive import SummaryArchive
from baton.agents.secretary.inbox import read as inbox
from baton.agents.secretary.inbox.window import InboxWindow
from baton.app import create_app
from baton.config import ConfigError, GraphWorker, PostgresStore
from baton.config.secretary import load_policy
from baton.database import route, store
from baton.database.postgres import connect_postgres
from baton.database.postgres_workspace import WorkspaceRuntime, install_workspace, open_workspace
from baton.database.route import StoreUnavailable, bind_workspace
from baton.database.store import ROUTE_FILE
from baton.graph.ledger import Ledger
from baton.graph.worker import Worker
from baton.integrations import load_enabled, openai_mcp_events

service = test_postgres_workspace.service

SECRET = "hunter-hunter-hunter"
LONGEST = "\N{KEY}" * 1024  # The most characters a password may have, each of the most bytes that UTF-8 needs.
EXAMPLE = {
    "installation_id": "install_" + "0" * 32,
    "host": "127.0.0.1",
    "database": "example",
    "user": "example_runtime",
    "schema": "baton_example",
    "password_file": "secrets/runtime",
}
HOST = """
[host]
public_url = "http://127.0.0.1:8765"

[roles.planner]
can_create_conversations = true
[roles.worker]
wake = { command = ["true"] }
[roles.person]
human = true
[roles.viewer]
display_only = true
can_view_all_conversations = true
[roles.guest]
can_view_all_conversations = true

[conversations]
enabled = true
[search]
enabled = true
[wiki]
enabled = true
[for_you]
enabled = true
telemetry_days = 30
[indexer]
producers = ["alpha"]
[assignments]
enabled = true
issuer_roles = ["planner"]
[dashboard]
enabled = true
viewer_role = "viewer"
[integrations.decision_push]
enabled = true
role = "worker"
url = "https://push.example.test/decisions"
"""
SEAT = """
[seat]
enabled = true
role = "person"
origin = "https://seat.example.test"
"""


def table(name: str, values: dict[str, Any]) -> str:
    return "\n".join([f"[{name}]", *(f"{key} = {json.dumps(value)}" for key, value in values.items()), ""])


def operator_file(base: Path, postgres: dict[str, Any] | None = None, *, name: str = "one", extra: str = "") -> Host:
    """Write the operator's TOML file and load it as `serve` and the CLI do."""
    tokens = {role: auth.new_token() for role in ("planner", "worker", "person", "guest")}
    text = HOST + extra + table("workspace", {"root": "lab", "name": name})
    if postgres is not None:
        text += table("workspace.postgres", postgres)
    for role, (_, digest) in tokens.items():
        text += table("[auth.tokens]", {"name": role, "role": role, "sha256": digest})
    path = base / "baton.toml"
    path.write_text(text)
    return Host(config_module.load(path), {role: token for role, (token, _) in tokens.items()})


def secret(base: Path, text: str, name: str = "runtime") -> str:
    """Keep a password as docs/postgres-routing.md asks, and give the setting that names it."""
    directory = base / "secrets"
    directory.mkdir(mode=0o700, exist_ok=True)
    path = directory / name
    path.write_text(text)
    path.chmod(0o600)
    return f"secrets/{name}"


def settings(runtime: WorkspaceRuntime, password_file: str) -> dict[str, Any]:
    target = runtime.target
    names = ("host", "port", "database", "user", "schema")
    given = {key: getattr(target, key) for key in names}
    return {"installation_id": runtime.installation_id, "password_file": password_file, **given}


@pytest.fixture
def runtime(service: Service) -> WorkspaceRuntime:
    owner = service.workspace("one")
    return service.runtime(owner, install_workspace(owner))


def routed_store(host: Host) -> PostgresStore:
    assert isinstance(host.config.store, PostgresStore)
    return host.config.store


@pytest.fixture
def host(runtime: WorkspaceRuntime, tmp_path: Path) -> Host:
    """A host that its operator has routed and bound, before anything has opened its store."""
    assert runtime.target.password is not None
    made = operator_file(tmp_path, settings(runtime, secret(tmp_path, runtime.target.password + "\n")))
    datadir.check(made.config.data_dir)  # It makes a missing one, private all the way up.
    bind_workspace(routed_store(made))
    return made


def mark(host: Host, installation_id: str | None = None) -> Path:
    """Leave the file of an earlier binding, for a case whose server cannot be asked for one now."""
    bound = routed_store(host)
    datadir.check(host.config.data_dir)
    marker = host.config.data_dir / ROUTE_FILE
    marker.touch(mode=0o600)
    marker.write_text(
        json.dumps({"workspace": bound.workspace, "installation_id": installation_id or bound.installation_id})
    )
    return marker


def local_files(host: Host) -> set[str]:
    return {path.name for path in host.config.data_dir.glob("*")}


def command(base: Path, capsys: pytest.CaptureFixture[str], *arguments: str) -> tuple[int, Any]:
    capsys.readouterr()
    code = cli.main(["--config", str(base / "baton.toml"), *arguments])
    return code, json.loads(capsys.readouterr().out)


def refused(host: Host, why: str, *, unbound: bool = False) -> str:
    """Every way to open the store gives the same refusal, and none leaves a file. Returns all that was shown.

    Binding is refused for the same reason, unless the reason is that the directory is `unbound`."""
    before, shown = local_files(host), repr(host.config)
    uses: list[Callable[[], Any]] = [
        lambda: store.connect(host.config.store),
        lambda: store.connect_read_only(host.config.store),
        lambda: create_app(host.config, {}),
    ]
    if not unbound:
        uses.append(lambda: bind_workspace(routed_store(host)))
    for use in uses:
        with pytest.raises(StoreUnavailable, match=why) as error:
            use()
        assert error.value.__cause__ is None and error.value.__context__ is None, "it carries what it replaced"
        shown += "".join(traceback.format_exception(error.value))
    assert local_files(host) == before
    return shown


# Settings and local files, with no service ----------------------------------------------------------------------


def test_the_setting_names_one_installation_and_can_carry_no_secret_url_or_second_server(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plain = operator_file(tmp_path)
    assert plain.config.store == plain.config.db_path == tmp_path / "lab" / "workspaces" / "one" / "baton.db"

    routed = operator_file(tmp_path, EXAMPLE).config.store
    assert isinstance(routed, PostgresStore)
    assert (routed.workspace, routed.port, routed.password_file) == ("one", 5432, tmp_path / "secrets" / "runtime")
    with pytest.raises(TypeError):
        os.fspath(routed)  # type: ignore[call-overload]
    with pytest.raises(ConfigError, match="has no SQLite database"):
        operator_file(tmp_path, EXAMPLE).config.db_path  # noqa: B018

    for key, value in (
        ("password", SECRET),
        ("url", f"postgresql://example:{SECRET}@db.example.test/example"),
        ("host", f"postgresql://example:{SECRET}@db.example.test/example"),
        ("host", "db.example.test,other.example.test"),
        ("host", f"db.example.test password={SECRET}"),
        ("database", f"example password={SECRET}"),
        ("user", "example runtime"),
        ("schema", "example; DROP SCHEMA other"),
        ("installation_id", "latest"),
        ("port", "5432"),
        ("port", 0),
        ("password_file", ""),
        ("password_file", "../runtime"),
        ("ca_file", "ca.pem"),  # the server is on this machine
    ):
        with pytest.raises(ConfigError, match=r"workspace\.postgres") as error:
            operator_file(tmp_path, {**EXAMPLE, key: value})
        assert SECRET not in str(error.value), key
    for key in EXAMPLE:
        with pytest.raises(ConfigError, match=f"needs {key}"):
            operator_file(tmp_path, {name: value for name, value in EXAMPLE.items() if name != key})

    # Neither file's setting takes a credential in place of a path, and no diagnostic repeats what was written there.
    remote = {**EXAMPLE, "host": "db.example.test"}
    for key in ("password_file", "ca_file"):
        for value in (
            f"postgresql://example:{SECRET}@db.example.test/example",
            f"postgres:/example:{SECRET}@db.example.test/example",
            f"example:{SECRET}@db.example.test/example",
            f"password={SECRET}",
            f"host=db.example.test password = '{SECRET}'",
            f"secrets/password={SECRET}",
            f"{SECRET}\n",
            f"~{SECRET}/runtime",
        ):
            with pytest.raises(ConfigError, match=rf"workspace\.postgres\.{key} must be a path") as error:
                operator_file(tmp_path, {**remote, key: value})
            code, answer = command(tmp_path, capsys, "wakes")
            assert (code, answer["error"]) == (2, "config")
            shown = "".join(traceback.format_exception(error.value)) + json.dumps(answer)
            assert SECRET not in shown, (key, value)
    # A bare word could be a file's name, so it loads. It is still not shown.
    assert SECRET not in repr(operator_file(tmp_path, {**remote, "password_file": SECRET, "ca_file": SECRET}).config)


def test_the_browser_seat_is_refused_however_the_config_is_made(tmp_path: Path) -> None:
    seated = operator_file(tmp_path, extra=SEAT).config
    assert seated.seat.enabled and seated.workspace is not None
    with pytest.raises(ConfigError, match="browser seat cannot run on a PostgreSQL workspace"):
        operator_file(tmp_path, EXAMPLE, extra=SEAT)
    routed = operator_file(tmp_path, EXAMPLE).config
    with pytest.raises(ConfigError, match="browser seat cannot run"):
        replace(seated, workspace=routed.workspace)


def test_an_unsafe_password_file_is_refused_and_never_replaced_by_another_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PGPASSWORD", SECRET)
    host = operator_file(tmp_path, EXAMPLE)
    mark(host)
    path = tmp_path / "secrets" / "runtime"

    def linked() -> None:
        path.rename(tmp_path / "elsewhere")
        path.symlink_to(tmp_path / "elsewhere")

    states: tuple[tuple[Callable[[], Any], str], ...] = (
        (lambda: None, "password_file cannot be used"),  # its directory does not exist
        (lambda: secret(tmp_path, SECRET, "another"), "password_file does not exist"),
        (lambda: secret(tmp_path, ""), "one password on one line"),
        (lambda: secret(tmp_path, "\n"), "one password on one line"),
        (lambda: secret(tmp_path, f"{SECRET}\n{SECRET}\n"), "one password on one line"),
        (lambda: secret(tmp_path, LONGEST + "x"), "one password on one line"),
        # A sparse file that no host could hold in memory: only its first bytes are ever read.
        (lambda: os.truncate(path, 1 << 40), "one password on one line"),
        (lambda: (secret(tmp_path, SECRET), path.chmod(0o640)), "group or other permissions"),
        (lambda: (path.chmod(0o600), path.parent.chmod(0o750)), "group or other permissions"),
        (lambda: (path.parent.chmod(0o700), linked()), "may have no symlink"),
    )
    for prepare, why in states:
        prepare()
        shown = refused(host, why)
        assert SECRET not in shown and str(path) not in shown
    assert local_files(host) == {ROUTE_FILE}
    path.unlink()

    # The password itself, written where its file's path belongs, is not shown whichever check refuses it.
    for value, why in (
        (SECRET, "password_file cannot be used: it needs a private directory"),
        (f"{SECRET}/{SECRET}", "password_file cannot be used: No such file"),
        (f"secrets/{SECRET}", "password_file does not exist"),
    ):
        shown = refused(operator_file(tmp_path, {**EXAMPLE, "password_file": value}), why)
        code, answer = command(tmp_path, capsys, "wakes")
        assert (code, answer["error"]) == (2, "store_unavailable")
        assert SECRET not in shown + json.dumps(answer), value

    # These are usable, so the next check is the one that refuses.
    monkeypatch.setitem(sys.modules, "psycopg", None)
    for text in (SECRET, LONGEST + "\r\n"):
        secret(tmp_path, text)
        assert text.strip() not in refused(host, r"install baton\[postgres\]")


def test_two_stores_are_never_active_for_one_workspace(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    sqlite = operator_file(tmp_path)
    sent = {"sender": "planner", "recipient": "worker", "text": "kept on SQLite"}
    with store.connect(sqlite.config.store) as conn:
        receipt = messages.send(conn, **sent)
    database = sqlite.config.db_path

    # Turning PostgreSQL on neither copies nor touches the database that is still there. SQLite decides which of its
    # other files stay beside it after a close, so only the database itself is sure to be named.
    routed = operator_file(tmp_path, EXAMPLE)
    refused(routed, r"still holds baton\.db[,.] ")
    with store.connect_read_only(sqlite.config.store) as conn:
        assert messages.unread(conn, "worker") == 1

    # The offline backup is every file that SQLite left, moved together and under the same names.
    names = [database.name + suffix for suffix in ("", "-wal", "-shm", "-journal")]
    backup = tmp_path / "backup"
    backup.mkdir(mode=0o700)
    for name in names:
        if (database.parent / name).exists():
            (database.parent / name).rename(backup / name)
    assert (backup / database.name).exists() and local_files(routed) == set()

    # Any one of them left behind is refused, even an empty one, and several are all named.
    for left in (*([name] for name in names), names[1:3], names[1:], names):
        for name in left:
            (database.parent / name).touch(mode=0o600)
        refused(routed, rf"still holds {re.escape(', '.join(left))}\. ")
        assert local_files(routed) == set(left)
        for name in left:
            (database.parent / name).unlink()

    # Neither the setting nor an empty place for the database chooses PostgreSQL. Only the operator's binding does.
    refused(routed, "is not bound", unbound=True)
    code, answer = command(tmp_path, capsys, "wakes")
    assert (code, answer["error"]) == (2, "store_unavailable")
    assert local_files(routed) == set()

    # A host that has lost its [workspace.postgres] does not start an empty database over the store it had.
    marker = mark(routed, "install_" + "1" * 32)
    refused(routed, "names another installation")
    operator_file(tmp_path)
    for opener in (store.connect, store.connect_read_only):
        with pytest.raises(ConfigError, match="this workspace is on PostgreSQL"):
            opener(sqlite.config.store)
    code, answer = command(tmp_path, capsys, "wakes")
    assert (code, answer["error"]) == (2, "config")
    assert local_files(sqlite) == {ROUTE_FILE}

    # Any other path still opens, as an offline restore needs. Returning is the operator's explicit step.
    store.connect(database.with_name("restored.db")).close()
    marker.rename(tmp_path / "moved-aside.json")
    assert not local_files(sqlite) & set(names)
    for path in list(backup.iterdir()):
        path.rename(database.parent / path.name)
    code, answer = command(tmp_path, capsys, "read", "--as", "worker")
    assert (code, [message["text"] for message in answer["messages"]]) == (0, ["kept on SQLite"])
    assert answer["messages"][0]["message_id"] == receipt["message_id"]
    with store.connect(sqlite.config.store) as conn:  # The first receipt still answers a retry, so nothing was lost.
        again = messages.send(conn, **sent, request_id=receipt["request_id"])
    assert again == {**receipt, "created": False}


# A real host on the service ---------------------------------------------------------------------------------------


def test_every_consumer_of_a_routed_host_shares_its_postgresql_store(
    host: Host, runtime: WorkspaceRuntime, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, told = host.config, []
    push = load_enabled(config)["decision_push"].with_transport(  # type: ignore[attr-defined]
        lambda url, headers, body: told.append(body) or 200
    )
    push.prepare()
    held: dict[str, Any] = {}

    async def serve(client: Any) -> None:
        made = await call(
            client, host, "create_conversation", {"title": "Ferry", "participants": ["planner", "worker"]}
        )
        held["thread"] = made["conversation_id"]
        post = {"conversation_id": held["thread"], "text": "Which ferry?", "attention": ["worker"]}
        held["post"] = await call(client, host, "send_message", {**post, "needs_decision": True})
        claimed = {"name": "heron", "passphrase": "a heron's phrase"}
        held["guest"] = await call(client, host, "claim_alias", claimed, role="guest")
        feed = await call(client, host, "read_for_you", {"token": held["guest"]["binding_token"]}, role="guest")
        assert feed["new"] == 1
        page = {"path": "ops/ferry", "expected_revision": 0}
        for layer in ("workspace", "general"):
            assert (await call(client, host, "edit_wiki", {**page, "body": layer, "layer": layer}))["created"]
        proof = await provision_member(client, host, "member-measure")
        assert "error" not in await worker_call(client, host, proof, "read_my_assignment")
        assert [hit["message_id"] for hit in (await call(client, host, "search", {"query": "ferry"}))["hits"]] == [
            held["post"]["message_id"]
        ]

    async def restarted(client: Any) -> None:
        history = await call(client, host, "read_history", {"conversation_id": held["thread"]}, role="worker")
        assert [message["message_id"] for message in history["messages"]] == [held["post"]["message_id"]]
        composed = await call(client, host, "read_wiki", {"path": "ops/ferry", "layer": "composed"})
        assert [(section["layer"], section["body"]) for section in composed["sections"]] == [
            ("general", "general"),
            ("workspace", "workspace"),
        ]

    dispatch(host, serve)
    dispatch(host, restarted)
    thread, message_id = held["thread"], held["post"]["message_id"]

    # The loops beside the server.
    woken = Recorder()
    assert wakes.Dispatcher(config, woken).pass_once() == 1
    assert [wake["reason"] for wake in woken.calls] == ["message"]
    assert push.poll_once() == len(told) == 1
    assert openai_mcp_events.status(config) == {"subscriptions": [], "receipts": []}
    page = dashboard.respond(config, "GET", "/", "127.0.0.1:8766")
    assert page.status == 200 and b"Ferry" in page.body
    graph = GraphWorker(enabled=True, producer="alpha", state_dir=tmp_path / "graphs", conversations=(thread,))
    worker = Worker(replace(config, graph_worker=replace(graph, max_wait_seconds=0)), transport=object())
    with Ledger.open(worker.state_dir) as ledger:
        worker.poll(ledger)
        assert (ledger.record(thread)["phase"], ledger.record(thread)["target_head"]) == ("pending", 1)

    # The secretary's reads and its archive.
    policy_path = tmp_path / "policy.json"
    policy_path.write_text(json.dumps(explicit_policy("worker")))
    delivered = inbox.read(config, policy_path, after=0)["deliveries"]
    assert [entry["message"]["id"] for entry in delivered if entry["message"]] == [message_id]
    window = InboxWindow.read(config, load_policy(config, policy_path), 0)
    assert window.events and (window.epoch, window.through) == InboxWindow.head(config)
    assert SummaryArchive(config).save("desk", summary("worker", "one")) is not None
    assert len(SummaryArchive(config).page_for_host("worker")["items"]) == 1

    # Telemetry that finds the store busy is written later, to the same store.
    signals = for_you_signals.Recorder(config)
    guest = {"effective_role": "guest", "alias_id": held["guest"]["alias_id"]}
    with open_workspace(runtime) as holder, store.connect(config.store) as conn:
        with holder.transaction():
            signals.follow_up(conn, guest, "get_message", [message_id])
            [writer] = [thread for thread in threading.enumerate() if thread.name == "for-you-signals"]
        writer.join(30)
        assert not writer.is_alive()

    # The CLI, each command a client of its own.
    source = tmp_path / "source.json"
    export = ("index", "graph-export", "--conversation", thread, "--file")
    for arguments, check in (
        (("message", "--as", "planner", "--to", "worker", "--text", "By hand"), lambda out: out["created"]),
        (("read", "--as", "worker"), lambda out: [m["text"] for m in out["messages"]] == ["Which ferry?", "By hand"]),
        (("wakes",), lambda out: len(out) == 3),  # the delivered one and its two reminders
        (("index", "changes"), lambda out: out["entries"]),
        (("index", "for-you-signals"), lambda out: out["impressions"][0]["open_via"] == "get_message"),
        ((*export, str(source)), lambda out: out["through_seq"] == 1),
    ):
        code, answer = command(tmp_path, capsys, *arguments)
        assert code == 0 and check(answer), (arguments, answer)
    password_file = tmp_path / "secrets" / "runtime"
    assert command(tmp_path, capsys, *export, str(password_file))[0] == 1
    assert password_file.read_text() == f"{runtime.target.password}\n"

    # A client that shares nothing with the host but the server finds all of it, and no local file holds any.
    with open_workspace(runtime) as conn:
        counted = {
            name: conn.execute(f"SELECT COUNT(*) FROM {name}").one()[0]
            for name in ("posts", "wiki_pages", "wakes", "secretary_summaries", "worker_memberships", "aliases")
        }
    assert counted == {
        "posts": 2,
        "wiki_pages": 1,
        "wakes": 3,
        "secretary_summaries": 1,
        "worker_memberships": 1,
        "aliases": 1,
    }
    assert not {name for name in local_files(host) if name.startswith("baton.db")}
    assert (tmp_path / "lab" / "wiki" / "general.db").exists()
    marker = config.data_dir / ROUTE_FILE
    assert json.loads(marker.read_text()) == {"workspace": "one", "installation_id": runtime.installation_id}
    assert marker.stat().st_mode & 0o777 == 0o600
    assert str(runtime.target.password) not in config.audit_path.read_text()


def test_a_read_only_open_can_only_read(host: Host) -> None:
    insert = "INSERT INTO cursors (name, pos) VALUES ('worker', 1)"
    with store.connect_read_only(host.config.store) as conn:
        for block in (conn.transaction, conn.snapshot):
            with pytest.raises(conn.driver_error, match="read-only"), block():
                conn.execute(insert)
        with pytest.raises(conn.driver_error, match="read-only"):
            conn.execute(insert)
        assert conn.execute("SELECT COUNT(*) FROM cursors").one()[0] == 0
    with store.connect(host.config.store) as conn, conn.transaction():
        conn.execute(insert)
    assert local_files(host) == {ROUTE_FILE}  # what the operator's binding left, and nothing of an open's own


def test_a_wrong_server_login_or_identity_never_opens_and_never_falls_back(
    service: Service,
    runtime: WorkspaceRuntime,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    one, two = service.workspace("one"), service.workspace("two")
    other = install_workspace(two)
    assert runtime.target.password is not None and one.target.password is not None
    right = settings(runtime, secret(tmp_path, runtime.target.password))
    owner = {"user": one.target.user, "password_file": secret(tmp_path, one.target.password, "owner")}
    wrong_password = {"password_file": secret(tmp_path, SECRET, "wrong")}
    for change, name, why in (
        ({}, "two", "another workspace"),
        ({"installation_id": other.installation_id}, "one", "another installation"),
        ({"schema": two.target.schema}, "one", "may not use"),
        ({"schema": "baton_test_missing"}, "one", "there is no"),
        (owner, "one", "only as its runtime role"),
        (wrong_password, "one", r"\(OperationalError\)"),
        ({**wrong_password, "port": 1}, "one", r"\(OperationalError\)"),  # Port 1 has no listener.
    ):
        host = operator_file(tmp_path, {**right, **change}, name=name)
        datadir.check(host.config.data_dir)
        with pytest.raises(StoreUnavailable, match=why):
            bind_workspace(routed_store(host))
        assert local_files(host) == set(), "a store that never opened was bound"
        marker = mark(host)
        code, answer = command(tmp_path, capsys, "wakes")
        assert (code, answer["error"]) == (2, "store_unavailable")
        shown = refused(host, why) + json.dumps(answer)
        for private in (SECRET, "authentication failed", "connection to server"):  # The last two are the driver's.
            assert private not in shown
        assert local_files(host) == {ROUTE_FILE}
        marker.unlink()

    # libpq's own variables could send the right settings elsewhere.
    host = operator_file(tmp_path, right)
    bind_workspace(routed_store(host))
    for variable, value in (("PGHOSTADDR", "192.0.2.1"), ("PGSERVICE", "elsewhere"), ("PGPASSWORD", SECRET)):
        with monkeypatch.context() as patched:
            patched.setenv(variable, value)
            assert SECRET not in refused(host, f"unset {variable}")

    # A server on another machine is reached over verified TLS or not at all.
    asked: list[tuple[str | None, str | None]] = []

    def noted(wanted: WorkspaceRuntime, **_: Any) -> Any:
        asked.append((wanted.target.sslmode, wanted.target.sslrootcert))
        raise ConfigError("not contacted here")

    remote = {**right, "host": "db.example.test"}
    with monkeypatch.context() as patched:
        patched.setattr(route, "open_workspace", noted)
        for given in (remote, {**remote, "ca_file": "ca.pem"}):
            with pytest.raises(StoreUnavailable, match="not contacted here"):
                store.connect(operator_file(tmp_path, given).config.store)
    assert asked == [("verify-full", "system"), ("verify-full", str(tmp_path / "ca.pem"))]

    # Nothing above changed the workspace, so the right settings still open it.
    store.connect(operator_file(tmp_path, right).config.store).close()


def test_an_outage_is_an_error_that_tells_a_client_nothing_and_a_retry_settles(
    service: Service,
    host: Host,
    runtime: WorkspaceRuntime,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    role, deliver = runtime.target.user, messages.Post.deliver

    def login(allowed: str) -> None:
        with connect_postgres(service.admin) as admin:
            admin.execute(f"ALTER ROLE {role} {allowed}")

    def loses_its_session(post: messages.Post, conn: Any, *args: Any, **kwargs: Any) -> dict[str, int]:
        seqs = deliver(post, conn, *args, **kwargs)
        cut_off(service, conn)
        return seqs

    async def scenario(client: Any) -> None:
        post = {"to": "worker", "text": "Please check this", "request_id": messages.new_request_id()}

        async def fails() -> None:
            params = {"name": "send_message", "arguments": post}
            response = await rpc(client, host, "tools/call", params, role="planner")
            assert response["result"]["isError"] is True, response
            for private in (role, runtime.target.schema, "terminating connection", "psycopg"):
                assert private not in json.dumps(response)

        login("NOLOGIN")
        await fails()
        with pytest.raises(StoreUnavailable) as down:
            wakes.Dispatcher(host.config, Recorder()).pass_once()
        assert role not in str(down.value)
        login("LOGIN")
        with monkeypatch.context() as patched:  # lost after the post is written and before its commit
            patched.setattr(messages.Post, "deliver", loses_its_session)
            await fails()

        first = await call(client, host, "send_message", post)
        assert first["created"] is True and first["seq"] == 1
        assert await call(client, host, "send_message", post) == {**first, "created": False}

    dispatch(host, scenario)
    with open_workspace(runtime) as conn:
        assert conn.execute("SELECT COUNT(*) FROM posts").one()[0] == 1

    # An error under a CLI command, after the store opened. The driver's own text names the row.
    def clashes(conn: Any) -> None:
        with conn.transaction():
            for _ in range(2):
                conn.execute("INSERT INTO cursors (name, pos) VALUES (?, 1)", (SECRET,))

    with monkeypatch.context() as patched:
        patched.setattr(wakes, "recent", clashes)
        code, answer = command(tmp_path, capsys, "wakes")
        assert (code, answer["error"]) == (1, "store_failed")
        assert "(UniqueViolation)" in answer["detail"] and SECRET not in json.dumps(answer)
        patched.setattr(wakes, "recent", lambda conn: 1 // 0)  # Any other error is still a defect to be seen.
        with pytest.raises(ZeroDivisionError):
            command(tmp_path, capsys, "wakes")
    assert not {name for name in local_files(host) if name.startswith("baton.db")}
