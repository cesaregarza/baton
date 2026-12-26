"""One data directory gets one store, however its first acquisitions overlap, and PostgreSQL only by an operator's act.

No case needs a PostgreSQL service: a stand-in replaces the server session, and everything on disk is real.
"""

from __future__ import annotations

import errno
import fcntl
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest

from baton import datadir
from baton.config import ConfigError, PostgresStore
from baton.database import route, store

PASSWORD = "fictional-password"
WAIT = 10  # Seconds before a broken case fails. No passing case waits for it.


class Session:
    """Stands in for a checked connection to one installation."""

    def __init__(self, installation_id: str) -> None:
        self.installation_id = installation_id
        self.closed = False

    def close(self) -> None:
        self.closed = True


class Place:
    """One fresh data directory, and the stores that a host could be configured to open there."""

    def __init__(self, root: Path) -> None:
        self.data = root / "data"
        self.data.mkdir(mode=0o700)
        self.sessions: list[Session] = []
        private = root / "private"
        private.mkdir(mode=0o700)
        self._password = private / "password"
        self._password.write_text(PASSWORD + "\n")
        self._password.chmod(0o600)

    def store(self, kind: str) -> Path | PostgresStore:
        """`sqlite`, or the ID of a PostgreSQL installation."""
        if kind == "sqlite":
            return self.data / store.HOST_DATABASE
        return PostgresStore(
            workspace="example",
            data_dir=self.data,
            installation_id=kind,
            host="127.0.0.1",
            port=5432,
            database="example",
            user="example_runtime",
            schema="baton_example",
            password_file=self._password,
        )

    def acquire(self, kind: str) -> None:
        """Choose the directory's store: a host's first open for SQLite, and the operator's binding for PostgreSQL."""
        chosen = self.store(kind)
        if isinstance(chosen, PostgresStore):
            route.bind_workspace(chosen)
        else:
            store.connect(chosen).close()

    def files(self) -> set[str]:
        return {path.name for path in self.data.iterdir()}


@pytest.fixture
def place(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Place:
    made = Place(tmp_path)

    def open_workspace(runtime, *, read_only: bool = False) -> Session:
        made.sessions.append(Session(runtime.installation_id))
        return made.sessions[-1]

    monkeypatch.setattr(route, "open_workspace", open_workspace)
    monkeypatch.setattr(route, "_refuse_ambient", lambda: None)  # It asks the optional driver.
    return made


@pytest.mark.parametrize(("first", "second"), [("sqlite", "one"), ("one", "sqlite"), ("one", "two"), ("one", "one")])
def test_overlapping_first_acquisitions_choose_one_store(
    place: Place, monkeypatch: pytest.MonkeyPatch, first: str, second: str
) -> None:
    """The first stops after its last look at the directory and before its write, until the second waits or ends."""
    paused, settled = Event(), Event()
    real_lock, real_open, real_replace = fcntl.flock, store.open_private, datadir.replace_file

    def pause() -> None:
        if not paused.is_set():
            paused.set()
            assert settled.wait(WAIT), "the second acquisition neither waited nor ended"

    def lock(fd: int, mode: int) -> None:
        if mode == fcntl.LOCK_EX:
            try:
                return real_lock(fd, mode | fcntl.LOCK_NB)
            except BlockingIOError:
                settled.set()
        return real_lock(fd, mode)

    def open_private(*args, **options):
        pause()
        return real_open(*args, **options)

    def replace_file(*args):
        pause()
        return real_replace(*args)

    monkeypatch.setattr(fcntl, "flock", lock)
    monkeypatch.setattr(store, "open_private", open_private)
    monkeypatch.setattr(datadir, "replace_file", replace_file)
    with ThreadPoolExecutor(2) as pool:
        winner = pool.submit(place.acquire, first)
        assert paused.wait(WAIT)
        other = pool.submit(place.acquire, second)
        other.add_done_callback(lambda _: settled.set())
        winner.result(WAIT)
        refused = other.exception(WAIT)

    if second == first:
        assert refused is None
    else:
        assert isinstance(refused, ConfigError), "both stores were chosen for one workspace"
        assert PASSWORD not in str(refused)
        with pytest.raises(ConfigError):
            store.connect(place.store(second))
    assert all(session.closed for session in place.sessions), "a binding kept its session"
    assert (place.data / store.HOST_DATABASE).exists() == (first == "sqlite")
    marker = place.data / store.ROUTE_FILE
    assert marker.exists() == (first != "sqlite")
    if first != "sqlite":
        assert json.loads(marker.read_bytes()) == {"workspace": "example", "installation_id": first}
    store.connect(place.store(first)).close()


def no_lock(fd: int, mode: int) -> None:
    raise AssertionError("this needs no lock")


@pytest.mark.parametrize("kind", ["sqlite", "one"])
def test_only_a_first_acquisition_locks_and_a_failed_one_lets_go(
    place: Place, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    def full(*args, **options):
        raise OSError(errno.ENOSPC, "No space left on device")

    def lock_is_free() -> None:
        with datadir.opened(place.data) as directory:
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)  # Raises if another descriptor holds it.

    with monkeypatch.context() as patch:
        patch.setattr(fcntl, "flock", no_lock)
        with pytest.raises(ConfigError, match="no database"):
            store.connect_read_only(place.store("sqlite"))
    assert place.files() == set(), "a read-only open left a file"

    with monkeypatch.context() as patch:
        patch.setattr(store, "open_private", full)
        patch.setattr(datadir, "replace_file", full)
        with pytest.raises((ConfigError, OSError), match="No space left") as failure:
            place.acquire(kind)
    assert PASSWORD not in str(failure.value)
    assert all(session.closed for session in place.sessions)
    assert place.files() == set()
    lock_is_free()

    # A server may take long to answer, and nothing is locked meanwhile.
    stand_in = route.open_workspace

    def asked(runtime, *, read_only: bool = False):
        lock_is_free()
        return stand_in(runtime, read_only=read_only)

    monkeypatch.setattr(route, "open_workspace", asked)
    place.acquire(kind)
    monkeypatch.setattr(fcntl, "flock", no_lock)
    monkeypatch.setattr(route, "open_workspace", stand_in)
    store.connect(place.store(kind)).close()
    store.connect_read_only(place.store(kind)).close()


def test_no_open_attaches_a_directory_that_its_operator_has_not_bound(
    place: Place, monkeypatch: pytest.MonkeyPatch
) -> None:
    routed = place.store("one")
    assert isinstance(routed, PostgresStore)

    def refused(wanted: PostgresStore, why: str) -> None:
        """Neither kind of open asks a server, takes a lock or leaves anything on disk."""
        existed, asked = wanted.data_dir.exists(), len(place.sessions)
        with monkeypatch.context() as patch:
            patch.setattr(fcntl, "flock", no_lock)
            for opener in (store.connect, store.connect_read_only):
                with pytest.raises(route.StoreUnavailable, match=why):
                    opener(wanted)
        assert len(place.sessions) == asked
        assert wanted.data_dir.exists() == existed

    # An empty directory, and one with a host's files whose binding is gone.
    refused(routed, "is not bound")
    history = place.data / "audit.jsonl"
    history.touch(mode=0o600)
    history.write_text("{}\n")
    refused(routed, "is not bound")
    assert place.files() == {"audit.jsonl"}

    route.bind_workspace(routed)
    assert place.files() == {"audit.jsonl", store.ROUTE_FILE}
    assert history.read_text() == "{}\n"
    for opener in (store.connect, store.connect_read_only):
        opener(routed).close()

    # A relative root that now leads elsewhere, and a mount that is not there. An operator cannot bind the latter.
    moved = replace(routed, data_dir=place.data.with_name("second"))
    refused(moved, "does not exist")
    with pytest.raises(route.StoreUnavailable, match="does not exist"):
        route.bind_workspace(moved)
    assert not moved.data_dir.exists()
    moved.data_dir.mkdir(mode=0o700)
    refused(moved, "is not bound")
    assert not list(moved.data_dir.iterdir())

    marker = place.data / store.ROUTE_FILE
    marker.unlink()
    refused(routed, "is not bound")
    assert place.files() == {"audit.jsonl"}


@pytest.mark.parametrize("name", [store.HOST_DATABASE, f"{store.HOST_DATABASE}-wal", store.ROUTE_FILE])
def test_an_operator_cannot_bind_over_another_store_or_an_unverified_installation(
    place: Place, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    routed = place.store("one")
    assert isinstance(routed, PostgresStore)
    competing = place.data / name
    competing.touch(mode=0o600)
    competing.write_bytes(b'{"workspace": "example", "installation_id": "two"}')
    before = competing.read_bytes()
    with pytest.raises(route.StoreUnavailable, match="still holds|names another installation"):
        route.bind_workspace(routed)
    assert not place.sessions, "the server was asked although another store is here"
    assert (place.files(), competing.read_bytes()) == ({name}, before)
    competing.unlink()

    def mistaken(runtime, *, read_only: bool = False) -> Session:
        raise ConfigError("this is another installation")

    with monkeypatch.context() as patch:
        patch.setattr(route, "open_workspace", mistaken)
        with pytest.raises(route.StoreUnavailable, match="another installation"):
            route.bind_workspace(routed)
    assert place.files() == set()
