"""Open the PostgreSQL store that a host's own configuration names. docs/postgres-routing.md is the operator's guide.

`Config.store` gives a `PostgresStore` in place of a path, and `store.connect` and `store.connect_read_only` pass it
here. Every open reads the password's file again and checks the data directory, the login, the installation and the
whole schema. Any difference raises `StoreUnavailable`. Nothing is created, migrated, repaired or retried, and nothing
falls back to SQLite.

The data directory still holds the host's other files, such as its audit log and its revoked tokens. A SQLite database
beside them is refused, because two stores for one workspace would drift apart. `postgres.json` binds the directory to
one installation. Only an operator writes it, with `bind_workspace` and while no host runs. No open does, for reading
or for writing: a directory without it may be a missing mount or a moved root, where revoked tokens would work again.
It also stops a host that has lost its `[workspace.postgres]` from starting an empty SQLite database.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager
from importlib import import_module
from pathlib import Path
from typing import Any

from baton import datadir
from baton.config import ConfigError, PostgresStore

from .postgres import PostgresConnection, PostgresTarget
from .postgres_workspace import WorkspaceRuntime, open_workspace
from .store import HOST_DATABASE, ROUTE_FILE, first_open

__all__ = ["StoreUnavailable", "bind_workspace", "bound_directory", "failed", "open_store"]

_SQLITE_FILES = tuple(HOST_DATABASE + suffix for suffix in ("", "-wal", "-shm", "-journal"))
_MAX_PASSWORD = 1024  # characters
_PASSWORD_BYTES = 4 * _MAX_PASSWORD + 2  # The longest such line in UTF-8, with its line end.


class StoreUnavailable(ConfigError):
    """The configured PostgreSQL store was not opened. The text is Baton's own and for the operator, never the
    driver's, and holds no password."""

    code = "store_unavailable"


def open_store(store: PostgresStore, *, read_only: bool = False) -> PostgresConnection:
    """Open the workspace as its runtime role, or raise StoreUnavailable. The caller closes the connection."""
    return _reported(store, lambda: _open(store, read_only=read_only))


def bind_workspace(store: PostgresStore) -> None:
    """Bind the store's data directory to its installation, or raise StoreUnavailable and change nothing.

    For an operator's own code alone, while every Baton process of the workspace is stopped. The directory must exist
    and hold no other store. Only the operator can tell whether it also holds the audit log, revoked tokens and other
    files of a workspace that was served before. The installation is opened first as the host would open it, so a
    wrong server, login or identity is never bound. Repeating it checks all of that again and changes nothing.
    """
    _reported(store, lambda: _bind(store))


@contextmanager
def bound_directory(store: PostgresStore) -> Generator[int]:
    """Hold open the data directory that is bound to this installation, or raise StoreUnavailable.

    For the host's own credential files, which must stay in use while the server is down: no server is asked and no
    password is read. Reach the files through the descriptor, so that they are in the directory that was checked.
    """
    with ExitStack() as held:
        yield _reported(store, lambda: _require_bound(store, held))


def _reported[T](store: PostgresStore, work: Callable[[], T]) -> T:
    """Do the work, or raise in Baton's own words. The driver's can name the server, its roles and stored values."""
    try:
        return work()
    except ConfigError as error:
        why = str(error)
    except OSError as error:
        why = f"its data directory cannot be used: {error.strerror or type(error).__name__}"
    except Exception as error:
        if not failed(error):
            raise
        why = (
            "the PostgreSQL server could not be reached, refused the login or failed a check "
            f"({type(error).__name__}). Its own log says why"
        )
    # Raised out here, so that the error it replaces is not attached to it.
    raise StoreUnavailable(f"workspace {store.workspace} was not opened: {why}")


def failed(error: BaseException) -> bool:
    """Whether the store or its driver raised this, so that its text may name the server and is the operator's."""
    driver = sys.modules.get("psycopg")  # Not imported by a host on SQLite, which may not have it.
    return isinstance(error, StoreUnavailable) or (driver is not None and isinstance(error, driver.Error))


def _open(store: PostgresStore, *, read_only: bool) -> PostgresConnection:
    with ExitStack() as held:
        _require_bound(store, held)
    return _connect(store, read_only=read_only)


def _bind(store: PostgresStore) -> None:
    with ExitStack() as held:
        _marked(store, _entered(store, held))  # Refuses another store before any server is asked.
    _connect(store, read_only=True).close()
    with first_open(store.data_dir) as directory:  # Only now, so that no lock waits for a server.
        if not _marked(store, directory):  # Asked again under the lock: another store may have been chosen meanwhile.
            datadir.replace_file(directory, ROUTE_FILE, _record(store))


def _connect(store: PostgresStore, *, read_only: bool) -> PostgresConnection:
    password = _password(store.password_file)
    _refuse_ambient()
    target = PostgresTarget(
        host=store.host,
        port=store.port,
        database=store.database,
        user=store.user,
        schema=store.schema,
        password=password,
        sslmode="prefer" if store.local else "verify-full",
        sslrootcert=None if store.local else str(store.ca_file or "system"),
    )
    runtime = WorkspaceRuntime(workspace=store.workspace, installation_id=store.installation_id, target=target)
    return open_workspace(runtime, read_only=read_only)


def _record(store: PostgresStore) -> bytes:
    return json.dumps({"workspace": store.workspace, "installation_id": store.installation_id}).encode()


def _entered(store: PostgresStore, held: ExitStack) -> int:
    """The open data directory, which must exist. One made here would hide that the host's own is missing."""
    try:
        return held.enter_context(datadir.opened(store.data_dir, create=False))
    except FileNotFoundError:
        raise ConfigError(f"{store.data_dir} does not exist: check workspace.root and its mount") from None


def _require_bound(store: PostgresStore, held: ExitStack) -> int:
    """The open data directory, once an operator has bound it to this installation."""
    directory = _entered(store, held)
    if not _marked(store, directory):
        raise ConfigError(
            f"{store.data_dir} is not bound to a PostgreSQL workspace: it has no {ROUTE_FILE}. If the host was served "
            "from here before, a mount may be missing or workspace.root may have moved: put the right directory back. "
            "Only an operator binds one, with every Baton process stopped: see docs/postgres-routing.md"
        )
    return directory


def _marked(store: PostgresStore, directory: int) -> bool:
    """Whether the open data directory belongs to this installation. Another one, or a SQLite file, is refused."""
    present = [name for name in _SQLITE_FILES if _exists(directory, name)]
    if present:
        raise ConfigError(
            f"{store.data_dir} still holds {', '.join(present)}. With every Baton process stopped, move the SQLite "
            "files out of the data directory and keep them as the offline backup. Nothing was copied or changed"
        )
    found = datadir.read_file(directory, ROUTE_FILE, directory=store.data_dir)
    if found is None:
        return False
    if found[1] != _record(store):
        raise ConfigError(f"{store.data_dir / ROUTE_FILE} names another installation than workspace.postgres does")
    return True


def _exists(directory: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _password(path: Path) -> str:
    """The one line of the operator's private file, read through the checks that the data directory gets.

    No error repeats the path, or another error's text that has it: the setting may hold the password by mistake.
    """
    where = "workspace.postgres.password_file"
    try:
        path = datadir.canonical(path)
        with datadir.opened(path.parent, create=False) as directory:
            try:
                fd = datadir.open_file(directory, path.name, os.O_RDONLY, directory=path.parent)
            except FileNotFoundError:
                raise ConfigError(f"{where} does not exist") from None
            with os.fdopen(fd, "rb") as file:
                found = file.read(_PASSWORD_BYTES + 1)  # One byte more than fits is enough to refuse a longer file.
    except datadir.UnsafeDataDir:
        raise ConfigError(
            f"{where} cannot be used: it needs a private directory of its own, with only regular files in it. The user "
            "that runs Baton must own them all, with no group or other permissions, and the path may have no symlink "
            "or '..' and no parent that others can write. See docs/postgres-routing.md"
        ) from None
    except OSError as error:
        raise ConfigError(f"{where} cannot be used: {error.strerror or type(error).__name__}") from None
    try:
        password = found.decode().removesuffix("\n").removesuffix("\r")
    except UnicodeDecodeError:
        password = ""
    # An empty password would send libpq to look for another one.
    if not 1 <= len(password) <= _MAX_PASSWORD or not password.isprintable():
        raise ConfigError(f"{where} must hold one password on one line")
    return password


def _refuse_ambient() -> None:
    """Refuse libpq's own environment variables: PGHOSTADDR or PGSERVICE would send this host to another server."""
    try:
        driver: Any = import_module("psycopg")
    except ImportError:
        raise ConfigError("PostgreSQL needs Baton's optional driver: install baton[postgres]") from None
    known = {option.envvar.decode() for option in driver.pq.Conninfo.get_defaults() if option.envvar}
    if present := sorted(known.intersection(os.environ)):
        raise ConfigError(f"unset {', '.join(present)}: only workspace.postgres may say how to reach the database")
