"""Client authentication: static bearer tokens, and an optional OAuth 2.1 server for remote MCP clients.

Every credential resolves to one configured role, carried in the access
token's `claims["role"]`; tools act as that role and nothing else.

* **Bearer tokens** are listed in the config by SHA-256 digest
  (`baton token new` prints a token and its digest). Simple and enough for
  local agents and scripts, and the only credential a human role can hold.
  `baton token revoke` ends one at once, without a restart.
* **OAuth** follows the MCP authorization spec: protected-resource and
  authorization-server metadata, dynamic client registration, PKCE, refresh
  token rotation and revocation. Consent is a page on the host where the
  operator enters a passphrase (stored as an scrypt hash) and picks the role
  the client may act as. Redirect URIs must be on the configured allowlist, or
  loopback addresses (RFC 8252) if allowed. Every authorization response sent
  back to a client names the issuer (RFC 9207), so a client can tell which
  server answered; some clients then use one stable, exact callback URI.

OAuth tokens are opaque and stored only as SHA-256 digests in one 0600 JSON
file in the checked data directory (`baton.datadir`). Access tokens last an
hour; refresh tokens last 30 days and rotate on every use. A token that ends
stays in the file, marked, and moves to an append-only record 30 days later.
"""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import time
from collections import OrderedDict, deque
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qsl, urlparse

import anyio
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import RequestBodyLimitMiddleware
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from baton import datadir
from baton.config import Config, ConfigError, PostgresStore
from baton.errors import UnknownToken

log = logging.getLogger("baton.auth")

SCOPE_READ = "baton.read"
SCOPE_WRITE = "baton.write"
SCOPE_WORKER = "baton.worker"
ALL_SCOPES = [SCOPE_READ, SCOPE_WRITE]

# The public, unauthenticated endpoints keep state, so all of it is bounded.
MAX_CLIENTS = 50
MAX_PENDING_LOGINS = 20
UNUSED_CLIENT_TTL = 24 * 3600
MAX_REGISTRATION_BODY = 8 * 1024
MAX_AUTHORIZE_QUERY = 4 * 1024
ENDPOINT_LIMITS = {"/register": (10, 30), "/authorize": (30, 100)}  # per hour: (per source, overall)
RATE_WINDOW = 3600
MAX_LOGIN_FAILURES_PER_HOUR = 5

ACCESS_TTL = 3600
REFRESH_TTL = 30 * 86400
CODE_TTL = 300
LOGIN_TTL = 600


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_token() -> tuple[str, str]:
    """A fresh bearer token and the digest that goes in the config."""
    token = "baton_" + secrets.token_urlsafe(32)
    return token, token_digest(token)


WORKER_TOKEN_PREFIX = "baton.worker.v1."
WORKER_ROLE_PREFIX = "worker:"


def new_worker_token() -> tuple[str, str]:
    """A fresh bearer reserved for one goal membership; only its digest is sent to Baton."""
    token = WORKER_TOKEN_PREFIX + secrets.token_urlsafe(32)
    return token, token_digest(token)


def hash_passphrase(passphrase: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(passphrase.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"scrypt${salt.hex()}${digest.hex()}"


def check_passphrase(passphrase: str, stored: str) -> bool:
    _, salt, _ = stored.split("$")
    return hmac.compare_digest(hash_passphrase(passphrase, bytes.fromhex(salt)), stored)


def static_token(config: Config, token: str) -> AccessToken | None:
    # The worker namespace is never a configured role credential. This also makes a later config reload that
    # accidentally adds the digest fail closed instead of silently changing a worker into a core role.
    if token.startswith(WORKER_TOKEN_PREFIX):
        return None
    digest = token_digest(token)
    for entry in config.tokens:
        if hmac.compare_digest(entry.sha256, digest):
            if entry.sha256 in revoked_digests(config):
                return None
            return AccessToken(
                token=token,
                client_id=f"token:{entry.name}",
                scopes=ALL_SCOPES,
                resource=config.resource_url,
                subject=entry.role,
                claims={"role": entry.role},
            )
    return None


def worker_token(config: Config, token: str) -> AccessToken | None:
    """Resolve a feature-scoped worker bearer without making it a configured core or guest token."""
    if not config.assignments.enabled or not token.startswith(WORKER_TOKEN_PREFIX):
        return None
    digest = token_digest(token)
    if any(hmac.compare_digest(entry.sha256, digest) for entry in config.tokens):
        return None
    member_id = _worker_member(config, digest)
    if member_id is None:
        return None
    return AccessToken(
        token=token,
        client_id=f"worker:{member_id}",
        scopes=[SCOPE_WORKER],
        resource=config.resource_url,
        subject=f"{WORKER_ROLE_PREFIX}{member_id}",
        claims={
            "role": f"{WORKER_ROLE_PREFIX}{member_id}",
            "worker_member_id": member_id,
            "worker_token_digest": digest,
        },
    )


async def _verify_worker(config: Config, token: str) -> AccessToken | None:
    """`worker_token` for the event loop, which a slow PostgreSQL server must not hold up for every other caller.

    Only a worker's token on PostgreSQL costs a thread. The rest is answered here: SQLite is a local file, and any other
    token is denied by its prefix alone.
    """
    if isinstance(config.store, PostgresStore) and token.startswith(WORKER_TOKEN_PREFIX):
        return await anyio.to_thread.run_sync(worker_token, config, token)
    return worker_token(config, token)


def _worker_member(config: Config, digest: str) -> str | None:
    """The member whose live proof has this digest, or None for an explicit denial.

    The SDK checks a credential before the MCP guard runs, so an error here reaches the server's own log. On PostgreSQL
    its text could name the server, its roles or stored values: only its type is logged, and a fixed text is raised. It
    is never None, which would tell the client that a credential nobody could check was refused.
    """
    # Import lazily: auth is part of the database/config bootstrap path.
    from baton.database.store import connection

    try:
        with connection(config.store, read_only=True) as conn:
            row = conn.execute(
                "SELECT member_id FROM worker_memberships WHERE proof_digest = ? AND active = 1",
                (digest,),
            ).fetchone()
    except Exception as error:
        if not isinstance(config.store, PostgresStore):
            raise
        log.error("a worker credential was not checked: the workspace's database failed (%s)", type(error).__name__)
        raise RuntimeError(
            "a worker credential was not checked: the workspace's database is unavailable or failed"
        ) from None
    return None if row is None else row["member_id"]


# The revocation list as last read, by path: (inode, mtime, size) and its digests.
_revoked_cache: dict[Path, tuple[tuple[int, int, int], frozenset[str]]] = {}


@contextmanager
def _credential_directory(directory: Path, store: Path | PostgresStore | None) -> Generator[int]:
    """The checked data directory, for the list of revoked tokens and the OAuth state. `store` is `Config.store`.

    On PostgreSQL it must be the one that the operator bound, or StoreUnavailable is raised. In a missing or another
    directory every revoked token would work again, and a new revocation would end nothing. No server is asked.
    """
    if isinstance(store, PostgresStore):
        # Import lazily, as `_worker_member` does.
        from baton.database.route import bound_directory

        with bound_directory(store) as dir_fd:
            yield dir_fd
    else:
        with datadir.opened(directory) as dir_fd:
            yield dir_fd


def revoked_digests(config: Config) -> frozenset[str]:
    """Digests of bearer tokens ended by `baton token revoke`, so a revocation needs no restart.

    Checked on every call: a cheap stat notices any change, and only then is the
    file read through the checked data directory. With no revocations there is
    nothing to read. On PostgreSQL the directory itself is checked each time, so
    the file is read each time too.
    """
    path = config.revoked_tokens_path
    if isinstance(config.store, PostgresStore):
        with _credential_directory(config.data_dir, config.store) as dir_fd:
            found = datadir.read_file(dir_fd, path.name, directory=config.data_dir)
        return frozenset(json.loads(found[1])["revoked"]) if found else frozenset()
    try:
        info = os.stat(path)
    except FileNotFoundError:
        return frozenset()
    signature = (info.st_ino, info.st_mtime_ns, info.st_size)
    cached = _revoked_cache.get(path)
    if cached is not None and cached[0] == signature:
        return cached[1]
    with datadir.opened(config.data_dir) as dir_fd:
        found = datadir.read_file(dir_fd, path.name, directory=config.data_dir)
    if found is None:
        return frozenset()
    digests = frozenset(json.loads(found[1])["revoked"])
    _revoked_cache[path] = ((found[0].st_ino, found[0].st_mtime_ns, found[0].st_size), digests)
    return digests


def revoke_token(config: Config, name: str) -> dict:
    """End the bearer token configured as `name` from its next call on. Remove its config entry when convenient."""
    matches = [entry for entry in config.tokens if entry.name == name]
    if not matches:
        raise UnknownToken(f"no auth.tokens entry is named {name!r}; nothing was revoked")
    if len(matches) > 1:  # the loader refuses this; a config built another way must not half-revoke
        raise ConfigError(f"auth.tokens has more than one entry named {name!r}; nothing was revoked")
    entry = matches[0]
    directory = config.data_dir
    with _credential_directory(directory, config.store) as dir_fd:
        lock = datadir.open_file(
            dir_fd, config.revoked_tokens_path.stem + ".lock", os.O_RDWR | os.O_CREAT, directory=directory
        )
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            found = datadir.read_file(dir_fd, config.revoked_tokens_path.name, directory=directory)
            state = json.loads(found[1]) if found else {"revoked": {}}
            state["revoked"][entry.sha256] = {
                "name": name,
                "role": entry.role,
                "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            datadir.replace_file(dir_fd, config.revoked_tokens_path.name, json.dumps(state).encode())
        finally:
            os.close(lock)
    log.info("revoked bearer token %s (role %s)", name, entry.role)
    return {"revoked": name, "role": entry.role}


def credential_authority(token: AccessToken) -> dict:
    """What a credential is, so a later check can tell whether that same credential still holds that authority.

    A bearer token is its config entry's name, digest and role; an OAuth
    credential is its client, its grant (stable across refreshes), role,
    scopes and resource. Integrations store this when a client subscribes.
    """
    role = role_of(token)
    if token.client_id.startswith("worker:"):
        return {"kind": "worker", "member_id": token.client_id.removeprefix("worker:"), "role": role}
    if token.client_id.startswith("token:"):
        return {
            "kind": "token",
            "name": token.client_id.removeprefix("token:"),
            "sha256": token_digest(token.token),
            "role": role,
        }
    return {
        "kind": "oauth",
        "client_id": token.client_id,
        "grant": (token.claims or {}).get("grant"),
        "role": role,
        "scopes": sorted(token.scopes),
        "resource": token.resource,
    }


def authority_live(config: Config, authority: dict) -> bool:
    """Whether the credential described by `credential_authority` still exists with the same role.

    A bearer token must still be configured under the same name, digest and
    role. An OAuth grant must still have a token in force (`_in_force`), its role
    must still be one OAuth may grant, and it must be for this resource with read scope.
    `baton oauth revoke-all` and a normal refresh behave as expected: the first
    ends the grant, the second keeps it.
    """
    if authority.get("kind") == "token":
        return authority["sha256"] not in revoked_digests(config) and any(
            (entry.name, entry.sha256, entry.role) == (authority["name"], authority["sha256"], authority["role"])
            for entry in config.tokens
        )
    if (
        authority.get("kind") != "oauth"
        or not config.oauth.enabled
        or authority.get("grant") is None
        or authority["role"] not in config.oauth.roles
        or authority["resource"] != config.resource_url
    ):
        return False
    # Parsed again only when the file changed: ended tokens stay in it, so it only grows.
    store = _live_stores.setdefault(config.store, TokenStore(config.oauth_state_path, config.store))
    store.sync()
    now = time.time()
    return any(
        (grant["client_id"], grant.get("grant"), grant["role"])
        == (authority["client_id"], authority["grant"], authority["role"])
        and _in_force(grant, now)
        and SCOPE_READ in grant["scopes"]
        and grant.get("resource") == authority["resource"]
        for grant in [*store.access.values(), *store.refresh.values()]
    )


def role_of(token: AccessToken | None) -> str | None:
    return (token.claims or {}).get("role") if token else None


class StaticTokenVerifier:
    """The verifier when OAuth is off: only configured bearer tokens are accepted."""

    def __init__(self, config: Config) -> None:
        self._config = config

    async def verify_token(self, token: str) -> AccessToken | None:
        return static_token(self._config, token) or await _verify_worker(self._config, token)


def carries_iss(uri: str) -> bool:
    """Whether a callback already has an `iss` parameter (RFC 9207 reserves it for the issuer the host adds)."""
    try:
        query = urlparse(uri).query
    except ValueError:
        return True
    return any(key.lower() == "iss" for key, _ in parse_qsl(query, keep_blank_values=True))


def valid_redirect_uri(uri: str, config: Config) -> bool:
    """Exactly a configured URI, or (if allowed) a plain-HTTP loopback address on any port (RFC 8252 §7.3)."""
    if uri in config.oauth.redirect_uris:
        return True
    parsed = urlparse(uri)
    return (
        config.oauth.allow_loopback_redirects
        and parsed.scheme == "http"
        and parsed.hostname in ("127.0.0.1", "::1", "localhost")
        and parsed.username is None
        and parsed.password is None
        and not parsed.fragment
    )


def _in_force(token: dict, now: float) -> bool:
    """A token holds until it ends or expires. Either refuses it alone, so an ended one stays refused if the clock
    steps back."""
    return "ended" not in token and token["expires_at"] >= now


def _end_token(token: dict, how: str, now: float) -> None:
    """Keep a revoked or spent token, marked, with its expiry moved back to now, so code that reads only the expiry
    (an older baton after a rollback) refuses it too. Whole seconds, as issued: the SDK's token types refuse a
    fractional expiry."""
    token.update(ended=how, issued_expires_at=token["expires_at"], expires_at=int(now))


NO_FILE = (0, 0, 0)  # the signature of a state file that does not exist


@dataclass
class TokenStore:
    """Clients and token digests in one 0600 JSON file, which is the source of truth.

    Reads re-load the file when it has changed, so `baton oauth revoke-all`
    takes effect at once. Writes run inside `mutation()`, under an exclusive
    lock and after a fresh load, so a write never resurrects a revoked grant.
    A write that fails loads the file again and raises, so memory never keeps a
    change the file lacks.

    Nothing is deleted but a registration left unused for UNUSED_CLIENT_TTL. A
    revoked or spent token stays, ended (`_end_token`), and an entry
    REFRESH_TTL past its end moves to the append-only ended record. A
    registration that lapses is refused and not counted from that moment
    (`lapsed`), and the next write deletes it, with its client secret.

    On PostgreSQL every read and write first checks that the operator bound the
    directory (`_credential_directory`), so nothing loaded before outlives it.
    """

    path: Path
    workspace_store: Path | PostgresStore | None = None  # `Config.store`; without it the binding is not checked
    clients: dict[str, dict] = field(default_factory=dict)
    access: dict[str, dict] = field(default_factory=dict)
    refresh: dict[str, dict] = field(default_factory=dict)
    unused: dict[str, float] = field(default_factory=dict)  # registrations not yet authorized, by arrival
    _signature: tuple[int, int, int] | None = None  # of the file as loaded; None when memory may differ from it

    @classmethod
    def load(cls, path: Path, workspace_store: Path | PostgresStore | None = None) -> TokenStore:
        store = cls(path, workspace_store)
        store.sync()
        return store

    def sync(self) -> None:
        with _credential_directory(self.path.parent, self.workspace_store) as dir_fd:
            self._read(dir_fd)

    def _read(self, dir_fd: int) -> None:
        try:
            fd = datadir.open_file(dir_fd, self.path.name, os.O_RDONLY, directory=self.path.parent)
        except FileNotFoundError:
            signature, raw = NO_FILE, b"{}"
        else:
            with os.fdopen(fd, "rb") as state:
                info = os.fstat(state.fileno())
                signature = (info.st_ino, info.st_mtime_ns, info.st_size)
                raw = state.read() if signature != self._signature else b""
        if signature == self._signature:
            return
        data = json.loads(raw)
        self.clients, self.access = data.get("clients", {}), data.get("access", {})
        self.refresh, self.unused = data.get("refresh", {}), data.get("unused", {})
        self._signature = signature

    @contextmanager
    def mutation(self) -> Generator[TokenStore]:
        directory = self.path.parent
        # Read, lock and write through the one descriptor, so that all three are in the directory that was checked.
        with _credential_directory(directory, self.workspace_store) as dir_fd:
            lock = datadir.open_file(dir_fd, self.path.stem + ".lock", os.O_RDWR | os.O_CREAT, directory=directory)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX)
                self._signature = None
                self._read(dir_fd)
                self._drop_unused()
                try:
                    yield self
                    self._settle(dir_fd, time.time())
                    self._save(dir_fd)
                except BaseException:
                    self._signature = None  # if loading the file fails too, the next read loads it again
                    self._read(dir_fd)
                    raise
            finally:
                os.close(lock)

    def lapsed(self, client_id: str, now: float) -> bool:
        arrived = self.unused.get(client_id)
        return arrived is not None and arrived < now - UNUSED_CLIENT_TTL

    def live_clients(self, now: float) -> int:
        """The registrations the cap counts."""
        return sum(not self.lapsed(client_id, now) for client_id in self.clients)

    def _drop_unused(self) -> None:
        """Delete every registration left unused past UNUSED_CLIENT_TTL, with its client secret: the one record that
        is not kept. It is refused from the moment it lapses, so deleting it only waits for the next write."""
        now = time.time()
        for client_id in [client_id for client_id in self.unused if self.lapsed(client_id, now)]:
            self.clients.pop(client_id, None)
            del self.unused[client_id]

    def _settle(self, dir_fd: int, now: float) -> None:
        """Move each entry REFRESH_TTL past its end to the ended record.

        Runs after the change and before the rewrite, so a refused change writes neither file. The moved entries
        are synced to the record before the rewrite drops them: a crash in between repeats a line, never loses one.
        """
        moved = []
        for name, table in (("access", self.access), ("refresh", self.refresh)):
            for key in [key for key, token in table.items() if token["expires_at"] < now - REFRESH_TTL]:
                moved.append({"table": name, "key": key, "entry": table.pop(key)})
        if moved:
            fd = datadir.open_file(
                dir_fd,
                self.path.stem + "-ended.jsonl",
                os.O_WRONLY | os.O_APPEND | os.O_CREAT,
                directory=self.path.parent,
            )
            with os.fdopen(fd, "ab") as record:
                record.write("".join(json.dumps({"moved_at": now, **line}) + "\n" for line in moved).encode())
                record.flush()
                os.fsync(record.fileno())
            os.fsync(dir_fd)

    def _save(self, dir_fd: int) -> None:
        body = json.dumps(
            {"clients": self.clients, "access": self.access, "refresh": self.refresh, "unused": self.unused}
        ).encode()
        info = datadir.replace_file(dir_fd, self.path.name, body)
        self._signature = (info.st_ino, info.st_mtime_ns, info.st_size)


_live_stores: dict[Path | PostgresStore, TokenStore] = {}  # by `Config.store`


def revoke_all(state_path: Path, workspace_store: Path | PostgresStore | None = None) -> int:
    """End every OAuth grant still in force; registrations stay, so a client can authorize again.

    Give a host's `Config.store` too: on PostgreSQL a directory that is not its own is then refused, where `0` would
    leave the real grants in force.
    """
    store = TokenStore.load(state_path, workspace_store)
    with store.mutation():
        now = time.time()
        live = [token for token in [*store.access.values(), *store.refresh.values()] if _in_force(token, now)]
        for token in live:
            _end_token(token, "revoked", now)
    return len(live)


@dataclass
class PendingLogin:
    client_id: str
    params: AuthorizationParams
    scopes: list[str]
    expires_at: float


class PassphraseProvider(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    def __init__(self, config: Config) -> None:
        self.config = config
        self.issuer = config.public_url  # exactly the metadata's `issuer`; RFC 9207 clients compare it as a string
        self.store = TokenStore.load(config.oauth_state_path, config.store)
        self.codes: dict[str, tuple[AuthorizationCode, str]] = {}  # code -> (code, role)
        self.pending: dict[str, PendingLogin] = {}
        self.login_failures: list[float] = []

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        self.store.sync()
        data = self.store.clients.get(client_id)
        if not data or self.store.lapsed(client_id, time.time()):
            return None
        # A client stored before callbacks with their own iss were refused is unusable: the host adds iss.
        if any(carries_iss(str(uri)) for uri in data.get("redirect_uris") or []):
            log.warning("stored client %s ignored: a redirect URI carries the reserved iss parameter", client_id)
            return None
        return OAuthClientInformationFull.model_validate(data)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        for uri in client_info.redirect_uris or []:
            if carries_iss(str(uri)):
                log.warning(
                    "registration refused: redirect URI carries the reserved iss parameter: %s", loggable_uri(str(uri))
                )
                raise RegistrationError("invalid_redirect_uri", "a redirect URI may not carry an iss parameter")
            if not valid_redirect_uri(str(uri), self.config):
                log.warning("registration refused: redirect URI not allowed: %s", loggable_uri(str(uri)))
                raise RegistrationError("invalid_redirect_uri", "redirect URI is not on the host's allowlist")
        with self.store.mutation() as store:
            full = store.live_clients(time.time()) >= MAX_CLIENTS
            if not full:
                store.clients[client_info.client_id] = client_info.model_dump(mode="json")
                store.unused[client_info.client_id] = time.time()
        if full:  # raised outside the lock, as in exchange_refresh_token
            raise RegistrationError("invalid_client_metadata", "too many registered clients")
        log.info("registered client %s", client_info.client_id)

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if params.resource and params.resource.rstrip("/") != self.config.resource_url:
            raise AuthorizeError("invalid_target", "unknown resource")
        self.sweep()
        if len(self.pending) >= MAX_PENDING_LOGINS:
            raise AuthorizeError("temporarily_unavailable", "too many logins in progress")
        scopes = [scope for scope in (params.scopes or ALL_SCOPES) if scope in ALL_SCOPES]
        login_id = secrets.token_urlsafe(32)
        self.pending[login_id] = PendingLogin(client.client_id, params, scopes, time.time() + LOGIN_TTL)
        return self.consent_url(login_id)

    def consent_url(self, login_id: str) -> str:
        return f"{self.config.public_url}/login?id={login_id}"

    def is_consent_redirect(self, location: str) -> bool:
        """Whether `location` is exactly the shape of this host's redirect to its consent page: one `id`, nothing else.

        Compared whole, not by prefix. A redirect back to a client always adds
        at least `error` or `code`, so a client callback that merely looks like
        the consent page (same origin and path) is never mistaken for it.
        """
        try:
            pairs = parse_qsl(urlparse(location).query, keep_blank_values=True)
        except ValueError:
            return False
        return len(pairs) == 1 and pairs[0][0] == "id" and location == self.consent_url(pairs[0][1])

    def complete_login(self, login_id: str, passphrase: str, role: str) -> str | None:
        """The client's redirect URL on success; None for a wrong, expired or locked-out attempt."""
        now = time.time()
        self.sweep()
        self.login_failures = [at for at in self.login_failures if at > now - 3600]
        if len(self.login_failures) >= MAX_LOGIN_FAILURES_PER_HOUR:
            log.warning("login locked out for the rest of the hour")
            return None
        login = self.pending.get(login_id)
        if login is None or role not in self.config.oauth.roles or carries_iss(str(login.params.redirect_uri)):
            return None
        if not check_passphrase(passphrase, self.config.oauth.passphrase_hash):
            self.login_failures.append(now)
            log.warning("wrong passphrase (%d this hour)", len(self.login_failures))
            return None
        del self.pending[login_id]
        code = secrets.token_urlsafe(32)
        self.codes[code] = (
            AuthorizationCode(
                code=code,
                scopes=login.scopes,
                expires_at=now + CODE_TTL,
                client_id=login.client_id,
                code_challenge=login.params.code_challenge,
                redirect_uri=login.params.redirect_uri,
                redirect_uri_provided_explicitly=login.params.redirect_uri_provided_explicitly,
                resource=self.config.resource_url,
                subject=role,
            ),
            role,
        )
        log.info("login approved for client %s as role %s", login.client_id, role)
        return construct_redirect_uri(
            str(login.params.redirect_uri), code=code, state=login.params.state, iss=self.issuer
        )

    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str):
        entry = self.codes.get(authorization_code)
        return entry[0] if entry and entry[0].client_id == client.client_id else None

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        _, role = self.codes.pop(authorization_code.code)
        with self.store.mutation() as store:
            store.unused.pop(client.client_id, None)
            return self._issue(client.client_id, authorization_code.scopes, role, secrets.token_hex(16))

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str):
        self.store.sync()
        data = self.store.refresh.get(token_digest(refresh_token))
        if data is None or data["client_id"] != client.client_id or not _in_force(data, time.time()):
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=data["client_id"],
            scopes=data["scopes"],
            expires_at=data["expires_at"],
            resource=data["resource"],
            subject=data["role"],
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        if scopes and not set(scopes) <= set(refresh_token.scopes):
            raise TokenError("invalid_scope")
        with self.store.mutation() as store:
            # Rotation: the presented token is spent. One revoked or spent since it was loaded is refused.
            presented, now = store.refresh.get(token_digest(refresh_token.token)), time.time()
            live = presented is not None and _in_force(presented, now)
            if live:
                _end_token(presented, "spent", now)
                tokens = self._issue(
                    client.client_id,
                    scopes or refresh_token.scopes,
                    presented["role"],
                    presented.get("grant") or secrets.token_hex(16),
                )
        if not live:
            # Raised once the lock is released. The SDK's errors are frozen dataclasses, and contextlib sets the
            # traceback of an exception leaving a `with`, so raised inside it this became a server error.
            raise TokenError("invalid_grant", "refresh token is no longer valid")
        return tokens

    async def load_access_token(self, token: str) -> AccessToken | None:
        # A worker bearer is an MCP-only credential. Never let an accidental
        # OAuth-state digest collision turn it into a general OAuth token.
        if token.startswith(WORKER_TOKEN_PREFIX):
            return await _verify_worker(self.config, token)
        static = static_token(self.config, token)
        if static is not None:
            return static
        self.store.sync()
        data = self.store.access.get(token_digest(token))
        if data is None or not _in_force(data, time.time()) or data["role"] not in self.config.oauth.roles:
            return None
        # The SDK refuses a token whose resource is not this server's (validate_token_resource).
        return AccessToken(
            token=token,
            client_id=data["client_id"],
            scopes=data["scopes"],
            expires_at=data["expires_at"],
            resource=data["resource"],
            subject=data["role"],
            claims={"role": data["role"], "grant": data.get("grant")},
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        """Revoking either token ends every grant the client holds."""
        with self.store.mutation() as store:
            now = time.time()
            for held in [*store.access.values(), *store.refresh.values()]:
                if held["client_id"] == token.client_id and _in_force(held, now):
                    _end_token(held, "revoked", now)

    def sweep(self) -> None:
        now = time.time()
        self.pending = {key: login for key, login in self.pending.items() if login.expires_at > now}
        self.codes = {key: entry for key, entry in self.codes.items() if entry[0].expires_at > now}

    def _issue(self, client_id: str, scopes: list[str], role: str, grant_id: str | None) -> OAuthToken:
        """Mint a token pair; the caller holds `store.mutation()`. `grant_id` stays the same across refreshes."""
        now = int(time.time())
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        grant = {
            "client_id": client_id,
            "scopes": scopes,
            "resource": self.config.resource_url,
            "role": role,
            "grant": grant_id,
        }
        self.store.access[token_digest(access)] = {**grant, "expires_at": now + ACCESS_TTL}
        self.store.refresh[token_digest(refresh)] = {**grant, "expires_at": now + REFRESH_TTL}
        return OAuthToken(
            access_token=access,
            token_type="Bearer",
            expires_in=ACCESS_TTL,
            refresh_token=refresh,
            scope=" ".join(scopes),
        )


class EndpointGuard:
    """ASGI middleware that bounds `/register` and `/authorize` before either keeps any state.

    Over-long requests, hourly limits per source and overall, and the caps on
    clients and pending logins are checked first, so a refused request leaves
    nothing behind.
    """

    def __init__(self, app: ASGIApp, provider: PassphraseProvider) -> None:
        self._app = app
        self._register_app = RequestBodyLimitMiddleware(app, MAX_REGISTRATION_BODY)
        self._provider = provider
        self._totals: dict[str, deque[float]] = {}
        self._sources: OrderedDict[tuple[str, str], deque[float]] = OrderedDict()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        if scope["type"] != "http" or path not in ENDPOINT_LIMITS:
            return await self._app(scope, receive, send)
        refusal = self._refusal(scope, path)
        if refusal is not None:
            log.warning("%s refused: %s", path, refusal[1])
            return await JSONResponse({"error": refusal[1]}, status_code=refusal[0])(scope, receive, send)
        await (self._register_app if path == "/register" else self._app)(scope, receive, send)

    def _refusal(self, scope: Scope, path: str) -> tuple[int, str] | None:
        if path == "/authorize" and len(scope.get("query_string", b"")) > MAX_AUTHORIZE_QUERY:
            return 414, "request_too_long"
        self._provider.sweep()
        if path == "/register":
            self._provider.store.sync()
            if self._provider.store.live_clients(time.time()) >= MAX_CLIENTS:
                return 429, "too_many_clients"
        if path == "/authorize" and len(self._provider.pending) >= MAX_PENDING_LOGINS:
            return 429, "too_many_pending_logins"
        if not self._admit(path, _source(scope)):
            return 429, "rate_limited"
        return None

    def _admit(self, path: str, source: str) -> bool:
        """Count a call against its source's and the overall hourly limit, or refuse it.

        A source is tracked only while it has a call inside the window, so
        tracking never exceeds the sum of the overall limits.
        """
        now = time.monotonic()
        while self._sources and next(iter(self._sources.values()))[-1] < now - RATE_WINDOW:
            self._sources.popitem(last=False)
        per_source, overall = ENDPOINT_LIMITS[path]
        total = _within_window(self._totals.setdefault(path, deque()), now)
        key = (path, source)
        calls = _within_window(self._sources.get(key, deque()), now)
        if len(total) >= overall or len(calls) >= per_source:
            return False
        total.append(now)
        calls.append(now)
        self._sources[key] = calls
        self._sources.move_to_end(key)
        return True


class IssuerIdentification:
    """ASGI middleware for RFC 9207: advertise issuer identification, and add `iss` to `/authorize` error redirects.

    The SDK serves the authorization-server metadata and sends `/authorize`
    errors back to the client itself, without `iss`. This adds the metadata
    flag, and `iss` to every `/authorize` redirect that goes back to a client.
    Only the host's own redirect to its consent page, recognized exactly
    (`is_consent_redirect`), is left alone; the consent page adds `iss` to its
    success redirect itself (`complete_login`).
    """

    METADATA_PATH = "/.well-known/oauth-authorization-server"

    def __init__(self, app: ASGIApp, provider: PassphraseProvider) -> None:
        self._app = app
        self._issuer = provider.issuer
        self._provider = provider

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        if scope["type"] != "http" or path not in (self.METADATA_PATH, "/authorize"):
            return await self._app(scope, receive, send)
        if path == "/authorize":
            return await self._app(scope, receive, self._with_iss(send))
        await self._app(scope, receive, self._with_flag(send))

    def _with_iss(self, send: Send) -> Send:
        refused = False

        async def wrapped(message: Message) -> None:
            nonlocal refused
            if refused:
                return  # the original response's body, replaced below
            if message["type"] == "http.response.start" and message["status"] in (302, 303, 307):
                headers = []
                for name, value in message.get("headers", []):
                    location = value.decode("latin-1")
                    if name.lower() == b"location" and not self._provider.is_consent_redirect(location):
                        if carries_iss(location):
                            # Never send a client two issuers; the guards upstream should make this unreachable.
                            refused = True
                            log.warning("refused an /authorize redirect whose callback already carries iss")
                            body = json.dumps({"error": "invalid_request"}).encode()
                            await send(
                                {
                                    "type": "http.response.start",
                                    "status": 400,
                                    "headers": [
                                        (b"content-type", b"application/json"),
                                        (b"content-length", str(len(body)).encode()),
                                    ],
                                }
                            )
                            await send({"type": "http.response.body", "body": body})
                            return
                        value = construct_redirect_uri(location, iss=self._issuer).encode("latin-1")
                    headers.append((name, value))
                message = {**message, "headers": headers}
            await send(message)

        return wrapped

    def _with_flag(self, send: Send) -> Send:
        start: Message | None = None
        body = b""

        async def wrapped(message: Message) -> None:
            nonlocal start, body
            if message["type"] == "http.response.start":
                start = message
                return
            body += message.get("body", b"")
            if message.get("more_body"):
                return
            assert start is not None
            if start["status"] == 200:
                metadata = json.loads(body)
                metadata["authorization_response_iss_parameter_supported"] = True
                body = json.dumps(metadata).encode()
            headers = [
                (n, str(len(body)).encode() if n.lower() == b"content-length" else v)
                for n, v in start.get("headers", [])
            ]
            await send({**start, "headers": headers})
            await send({"type": "http.response.body", "body": body})

        return wrapped


MAX_LOGGED_URI = 200
_PATH_REDACTED = " [path redacted]"
_TRUNCATED = "...(truncated)"


def loggable_uri(uri: str) -> str:
    """A refused redirect URI as it may be logged: its scheme and host only, at most MAX_LOGGED_URI characters.

    No character of the path is logged, nor userinfo, port, path parameters,
    query or fragment: any of them may carry a secret, including a plain
    alphanumeric one. A fixed marker says a path was there. Control characters
    are removed, so a hostile URI can't forge log lines, and the bound covers
    the whole value, truncation marker included.
    """
    try:
        parsed = urlparse(uri)
        scheme, host = parsed.scheme, parsed.hostname or ""
    except ValueError:
        return "<unparseable>"
    hidden = parsed.path not in ("", "/") or parsed.params or parsed.query or parsed.fragment
    shown = "".join(ch for ch in f"{scheme}://{host}" if ch.isprintable()) + (_PATH_REDACTED if hidden else "")
    return shown if len(shown) <= MAX_LOGGED_URI else shown[: MAX_LOGGED_URI - len(_TRUNCATED)] + _TRUNCATED


def _within_window(calls: deque[float], now: float) -> deque[float]:
    while calls and calls[0] < now - RATE_WINDOW:
        calls.popleft()
    return calls


def _source(scope: Scope) -> str:
    """The caller's address. Behind a local reverse proxy or tunnel, the peer is loopback: use X-Forwarded-For."""
    peer = (scope.get("client") or ("unknown", 0))[0]
    if peer in ("127.0.0.1", "::1"):
        for name, value in scope.get("headers", []):
            if name == b"x-forwarded-for":
                return value.decode(errors="replace").split(",")[0].strip()
    return peer


REGISTRATION = ClientRegistrationOptions(enabled=True, valid_scopes=ALL_SCOPES, default_scopes=ALL_SCOPES)
REVOCATION = RevocationOptions(enabled=True)


def auth_settings(config: Config) -> AuthSettings:
    oauth = config.oauth.enabled
    return AuthSettings(
        issuer_url=config.public_url,
        resource_server_url=config.resource_url,
        validate_token_resource=True,
        client_registration_options=REGISTRATION if oauth else None,
        revocation_options=REVOCATION if oauth else None,
    )


LOGIN_PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width">
<title>Approve baton access</title>
<body style="font:16px system-ui;max-width:28rem;margin:3rem auto;padding:0 1rem">
<h1 style="font-size:1.3rem">Approve baton access</h1>
<p><b>{client}</b> asks to use this baton host (<code>{scopes}</code>).<br>
It will return to <code>{host}</code>.</p>
<p style="color:#b00">{error}</p>
<form method=post><input type=hidden name=id value="{login_id}">
<label>Act as role <select name=role>{roles}</select></label><br><br>
<input type=password name=passphrase autocomplete=current-password autofocus required
 style="width:100%;font-size:1rem;padding:.5rem" placeholder="Host passphrase">
<button style="margin-top:1rem;font-size:1rem;padding:.5rem 1rem">Approve</button></form>"""

SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self' https: http:",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


def register_login_routes(server: MCPServer, provider: PassphraseProvider) -> None:
    async def login_form(request: Request) -> Response:
        return _login_page(provider, request.query_params.get("id", ""))

    async def login_submit(request: Request) -> Response:
        form = await request.form()
        login_id = str(form.get("id", ""))
        redirect = provider.complete_login(login_id, str(form.get("passphrase", "")), str(form.get("role", "")))
        if redirect is None:
            return _login_page(provider, login_id, "Not approved. Check the passphrase, or wait after several tries.")
        return RedirectResponse(redirect, status_code=302, headers=SECURITY_HEADERS)

    server.custom_route("/login", methods=["GET"])(login_form)
    server.custom_route("/login", methods=["POST"])(login_submit)


def _login_page(provider: PassphraseProvider, login_id: str, error: str = "") -> Response:
    login = provider.pending.get(login_id)
    if login is None or login.expires_at < time.time():
        return HTMLResponse("This approval link has expired. Start the connection again.", 400, SECURITY_HEADERS)
    client = provider.store.clients.get(login.client_id, {})
    roles = "".join(f"<option>{html.escape(role)}</option>" for role in provider.config.oauth.roles)
    return HTMLResponse(
        LOGIN_PAGE.format(
            client=html.escape(client.get("client_name") or login.client_id),
            scopes=html.escape(" ".join(login.scopes)),
            host=html.escape(urlparse(str(login.params.redirect_uri)).netloc),
            error=html.escape(error),
            login_id=html.escape(login_id),
            roles=roles,
        ),
        headers=SECURITY_HEADERS,
    )
