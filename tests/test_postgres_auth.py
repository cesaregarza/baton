"""Credentials are checked before the MCP guard, so a failing store must not speak for itself there.

No case needs a PostgreSQL service or its driver: a stand-in replaces the server session. Everything here is fictional.
"""

from __future__ import annotations

import argparse
import json
import threading
import traceback
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from anyio import from_thread
from mcp.server.auth.provider import AccessToken, AuthorizationCode
from mcp.server.mcpserver import MCPServer
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from baton import auth, datadir
from baton.cli import identity
from baton.config import Config, ConfigError, OAuth, PostgresStore, StaticToken, parse
from baton.database import store
from baton.database.route import StoreUnavailable

PRIVATE = ("db.example.test", "example_runtime", "hunter-hunter-hunter")
DRIVER_TEXT = 'connection to "{}" failed for user "{}" with password "{}"'.format(*PRIVATE)


class DriverError(Exception):
    """Stands in for an error of the driver's own class."""


# Where one check of a credential can fail, and with what. A connection that was already lost raises RuntimeError.
FAILURES = (
    ("open", StoreUnavailable),
    ("execute", DriverError),
    ("execute", RuntimeError),
    ("fetchone", DriverError),
    ("close", DriverError),
)


class Server:
    """Stands in for the workspace's server and its one session, holding one live membership."""

    def __init__(self, digest: str) -> None:
        self.failure: tuple[str, type[Exception]] | None = None
        self.opened = 0
        self._live = digest
        self._asked = ""

    def _reach(self, step: str) -> None:
        if self.failure is not None and self.failure[0] == step:
            raise self.failure[1](DRIVER_TEXT) from OSError(DRIVER_TEXT)

    def open(self, _store: Any) -> Server:
        self.opened += 1
        self._reach("open")
        return self

    def execute(self, _statement: str, params: tuple[str]) -> Server:
        self._reach("execute")
        self._asked = params[0]
        return self

    def fetchone(self) -> dict[str, str] | None:
        self._reach("fetchone")
        return {"member_id": "member-measure"} if self._asked == self._live else None

    def close(self) -> None:
        self._reach("close")


def configured(base: Path, *, postgres: bool = True) -> Config:
    workspace: dict[str, Any] = {"root": "lab", "name": "one"}
    if postgres:
        workspace["postgres"] = {
            "installation_id": "install_" + "0" * 32,
            "host": PRIVATE[0],
            "database": "example",
            "user": PRIVATE[1],
            "schema": "baton_example",
            "password_file": "secrets/runtime",
        }
    return parse(
        {
            "host": {"public_url": "https://baton.example.test"},
            "workspace": workspace,
            "roles": {"planner": {}},
            "assignments": {"enabled": True, "issuer_roles": ["planner"]},
            "auth": {"oauth": {"enabled": True, "passphrase_hash": "scrypt$00$00", "roles": ["planner"]}},
        },
        base=base,
    )


def bind(config: Config, installation_id: str | None = None) -> None:
    """Leave the file that the operator's `bind_workspace` writes, which needs a server."""
    routed = config.store
    assert isinstance(routed, PostgresStore)
    named = {"workspace": routed.workspace, "installation_id": installation_id or routed.installation_id}
    with datadir.opened(config.data_dir) as directory:
        datadir.replace_file(directory, store.ROUTE_FILE, json.dumps(named).encode())


def verifier(config: Config) -> Callable[[str], Awaitable[AccessToken | None]]:
    if config.oauth.enabled:
        return auth.PassphraseProvider(config).load_access_token
    return auth.StaticTokenVerifier(config).verify_token


def ask(config: Config, token: str) -> httpx.Response:
    """Send one request through the SDK's own credential check. No tool is behind it."""
    provider = auth.PassphraseProvider(config) if config.oauth.enabled else None
    server = MCPServer(
        name="example",
        auth=auth.auth_settings(config),
        auth_server_provider=provider,
        token_verifier=auth.StaticTokenVerifier(config) if provider is None else None,
    )
    # As a real server would, answer the failure instead of raising it into the test.
    transport = httpx.ASGITransport(server.streamable_http_app(stateless_http=True), raise_app_exceptions=False)

    async def run() -> httpx.Response:
        async with httpx.AsyncClient(transport=transport) as client:
            return await client.post(config.resource_url, json={}, headers={"Authorization": f"Bearer {token}"})

    return anyio.run(run)


@pytest.mark.parametrize("oauth", [False, True])
def test_a_store_that_fails_is_an_error_without_its_text_and_never_a_denial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, oauth: bool
) -> None:
    config = configured(tmp_path)
    bind(config)
    if not oauth:
        config = replace(config, oauth=OAuth())
    verify = verifier(config)
    live, digest = auth.new_worker_token()
    other, _ = auth.new_worker_token()
    server = Server(digest)
    monkeypatch.setattr(store, "connect_read_only", server.open)

    def settled() -> None:
        principal = anyio.run(verify, live)
        assert principal is not None and principal.subject == "worker:member-measure"
        assert principal.scopes == [auth.SCOPE_WORKER]
        assert anyio.run(verify, other) is None
        assert ask(config, other).status_code == 401

    settled()
    for step, kind in FAILURES:
        server.failure = (step, kind)
        caplog.clear()
        with pytest.raises(RuntimeError, match="was not checked") as raised:
            anyio.run(verify, live)
        answer = ask(config, live)
        assert answer.status_code == 500, (step, kind)  # 401 would tell the client to give up a good credential
        assert kind.__name__ in caplog.text
        shown = "".join(traceback.format_exception(raised.value)) + caplog.text + answer.text + str(answer.headers)
        for private in (*PRIVATE, live, digest):
            assert private not in shown, (step, kind)

        # A credential that is no worker's is denied without asking the store.
        opened = server.opened
        assert ask(config, "baton_unknown").status_code == 401
        assert server.opened == opened

    # Nothing about the failure is kept: the next check opens the store again.
    server.failure = None
    settled()


@pytest.mark.parametrize("oauth", [False, True])
def test_a_stalled_store_holds_up_only_the_credential_that_needs_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, oauth: bool
) -> None:
    bearer, bearer_digest = auth.new_token()
    config = replace(configured(tmp_path), tokens=(StaticToken("planner", "planner", bearer_digest),))
    bind(config)
    if not oauth:
        config = replace(config, oauth=OAuth())
    verify = verifier(config)
    live, digest = auth.new_worker_token()
    server = Server(digest)
    release = threading.Event()

    async def run() -> None:
        stalled = anyio.Event()
        checked: list[AccessToken | None] = []

        def stall(target: Any) -> Server:
            from_thread.run_sync(stalled.set)  # raises at once if this is the event loop's own thread
            if not release.wait(10):
                raise TimeoutError
            return server.open(target)

        async def check() -> None:
            checked.append(await verify(live))

        monkeypatch.setattr(store, "connect_read_only", stall)
        async with anyio.create_task_group() as group:
            group.start_soon(check)
            try:
                with anyio.fail_after(5):
                    await stalled.wait()
                    principal = await verify(bearer)
                    assert principal is not None and principal.subject == "planner"
                    assert await verify("baton_unknown") is None
                assert checked == []
            finally:
                release.set()
        assert [found and found.subject for found in checked] == ["worker:member-measure"]

    anyio.run(run)


def test_a_bearer_token_is_checked_and_revoked_only_in_the_directory_its_operator_bound(tmp_path: Path) -> None:
    """There is no server or password file here, so nothing below can have needed one."""
    token, digest = auth.new_token()
    tokens = (StaticToken("planner", "planner", digest),)
    config = replace(configured(tmp_path), oauth=OAuth(), tokens=tokens)
    authority = {"kind": "token", "name": "planner", "sha256": digest, "role": "planner"}
    home = config.data_dir
    uses: tuple[Callable[[], Any], ...] = (
        lambda: auth.static_token(config, token),
        lambda: auth.authority_live(config, authority),
        lambda: auth.revoke_token(config, "planner"),
    )

    def files() -> set[str] | None:
        return {path.name for path in home.iterdir()} if home.exists() else None

    def refused(why: str) -> None:
        before = files()
        for use in uses:
            with pytest.raises(StoreUnavailable, match=why):
                use()
        answer = ask(config, token)
        assert answer.status_code == 500  # Neither accepted nor, with a 401, given up by its client.
        assert str(home) not in answer.text
        assert files() == before

    refused("does not exist")
    sqlite = replace(configured(tmp_path, postgres=False), tokens=tokens)
    assert auth.static_token(sqlite, token) is not None  # A new SQLite host has no directory yet.
    assert files() is None

    datadir.check(home)
    refused("is not bound")
    bind(config)
    principal = auth.static_token(config, token)
    assert principal is not None and principal.subject == "planner"
    assert auth.authority_live(config, authority)
    auth.revoke_token(config, "planner")

    def ended() -> None:
        assert auth.static_token(config, token) is None
        assert not auth.authority_live(config, authority)
        assert ask(config, token).status_code == 401

    ended()

    # The mount goes away under a running host, and other directories take its place.
    away = home.with_name("away")
    home.rename(away)
    refused("does not exist")
    home.mkdir(mode=0o700)
    refused("is not bound")
    bind(config, "install_" + "1" * 32)
    refused("names another installation")
    bind(config)
    (home / store.HOST_DATABASE).touch(mode=0o600)
    refused("still holds")
    for path in home.iterdir():
        path.unlink()
    home.rmdir()
    away.rename(home)
    ended()


def test_oauth_grants_are_read_issued_and_ended_only_in_the_directory_the_operator_bound(tmp_path: Path) -> None:
    """There is no server or password file here either. The provider keeps its grants in memory all the while."""
    config = configured(tmp_path)
    home = config.data_dir

    def revoke_all() -> dict[str, Any]:
        return identity.revoke_all(config, argparse.Namespace())

    def unusable(why: str, *uses: Callable[[], Any]) -> None:
        before = {path.name for path in home.iterdir()} if home.exists() else None
        for use in (lambda: auth.PassphraseProvider(config), revoke_all, *uses):
            with pytest.raises(StoreUnavailable, match=why):
                use()
        assert ({path.name for path in home.iterdir()} if home.exists() else None) == before

    unusable("does not exist")
    datadir.check(home)
    unusable("is not bound")
    bind(config)

    provider = auth.PassphraseProvider(config)
    client, newcomer = (
        OAuthClientInformationFull.model_validate({"client_id": name, "redirect_uris": ["http://127.0.0.1:5000/cb"]})
        for name in ("example", "newcomer")
    )
    code = AuthorizationCode.model_construct(code="fictional", scopes=auth.ALL_SCOPES, client_id="example")

    async def issue() -> OAuthToken:
        provider.codes[code.code] = (code, "planner")  # as a login that the operator approved leaves it
        return await provider.exchange_authorization_code(client, code)

    anyio.run(provider.register_client, client)
    issued = anyio.run(issue)
    held = anyio.run(provider.load_access_token, issued.access_token)
    refresh = anyio.run(provider.load_refresh_token, client, issued.refresh_token)
    assert held is not None and held.subject == "planner" and refresh is not None
    authority = auth.credential_authority(held)
    assert auth.authority_live(config, authority)
    stored = config.oauth_state_path.read_bytes()

    def refused(why: str) -> None:
        unusable(
            why,
            lambda: anyio.run(provider.get_client, "example"),
            lambda: anyio.run(provider.register_client, newcomer),
            lambda: anyio.run(issue),
            lambda: anyio.run(provider.load_access_token, issued.access_token),
            lambda: anyio.run(provider.load_refresh_token, client, issued.refresh_token),
            lambda: anyio.run(provider.exchange_refresh_token, client, refresh, []),
            lambda: anyio.run(provider.revoke_token, refresh),
            lambda: auth.authority_live(config, authority),
        )

    # Only the marker goes. Then the whole directory does, and others take its place.
    (home / store.ROUTE_FILE).unlink()
    refused("is not bound")
    bind(config)
    away = home.with_name("away")
    home.rename(away)
    refused("does not exist")
    home.mkdir(mode=0o700)
    refused("is not bound")
    bind(config, "install_" + "1" * 32)
    refused("names another installation")
    (home / store.ROUTE_FILE).unlink()
    home.rmdir()
    away.rename(home)

    # Nothing was changed, and the same process uses and ends the grant in the right directory.
    assert config.oauth_state_path.read_bytes() == stored
    assert auth.authority_live(config, authority)
    assert revoke_all() == {"revoked": 2}
    assert anyio.run(provider.load_access_token, issued.access_token) is None
    assert not auth.authority_live(config, authority)
    assert ask(config, issued.access_token).status_code == 401
    assert revoke_all() == {"revoked": 0}


def test_a_sqlite_host_keeps_the_error_that_says_what_to_do(tmp_path: Path) -> None:
    token, _ = auth.new_worker_token()
    with pytest.raises(ConfigError, match="start the host once to create it"):
        auth.worker_token(configured(tmp_path, postgres=False), token)
