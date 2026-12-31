"""Optional local FIFO for swarm seats across processes.

The directory lock protects short queue operations. Each seat holds an independent
read-only lock on its ticket, through the rename from waiting to active. The model
process inherits that descriptor. Closing the last copy frees the seat even after
a crash. A reader can ignore abandoned tickets without any recovery writes.

A ticket's name holds a random local ID. `reserve` gives it to its caller when the seat starts to wait, and
`tickets` lists each live reservation by it. The ID says nothing of a host, an alias or the work. A ticket
turns active when its seat is admitted, which is before any alias is claimed or client started.
"""

from __future__ import annotations

import fcntl
import os
import re
import secrets
import stat
import threading
import time
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

from baton import datadir
from baton.config import ROLE_NAME, ConfigError

DIRECTORY_ENV = "BATON_SWARM_QUEUE_DIR"
LABEL_ENV = "BATON_SWARM_QUEUE_LABEL"
TICKET = re.compile(
    r"(?P<state>waiting|active)\.(?P<since>[0-9]{20})\.(?P<id>[a-f0-9]{16})\."
    rf"(?P<workspace>{ROLE_NAME.pattern})\.(?P<label>{ROLE_NAME.pattern}|)\.seat"
)


class Unavailable(ConfigError):
    """An explicitly configured local queue cannot be used safely."""


class Changing(Unavailable):
    """Another process has the directory lock. No ticket was inspected."""


@dataclass(frozen=True)
class Queue:
    path: Path
    identity: os.stat_result
    limit: int
    label: str

    def scope(self) -> tuple[str, int, int, int, str]:
        """Stable across ticket changes, unlike the directory's full stat result."""
        return str(self.path), self.identity.st_dev, self.identity.st_ino, self.limit, self.label


class Group(TypedDict):
    workspace: str
    label: str
    active: int
    waiting: int
    oldest_wait_seconds: int | None


class Ticket(TypedDict):
    id: str
    state: str
    workspace: str
    label: str
    wait_seconds: int | None


class Snapshot(TypedDict):
    limit: int | None
    active: int
    waiting: int
    groups: list[Group]


@contextmanager
def _directory(path: Path) -> Generator[int]:
    try:
        with datadir.opened(path, create=False) as directory:
            if stat.S_IMODE(os.fstat(directory).st_mode) != 0o700:
                raise Unavailable("the swarm queue directory must have mode 0700")
            yield directory
    except (OSError, datadir.UnsafeDataDir):
        raise Unavailable("the swarm queue needs an existing private directory with a readable limit file") from None


def _limit(directory: int, path: Path) -> int:
    fd = datadir.open_file(directory, "limit", os.O_RDONLY | os.O_NONBLOCK, directory=path)
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(fd)
        raw = file.read(21)
    if info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600 or not re.fullmatch(rb"[1-9][0-9]{0,18}\n?", raw):
        raise Unavailable("the swarm queue needs a private mode 0600 limit file with one positive integer")
    return int(raw)


def _tickets(directory: int) -> list[re.Match[str]]:
    tickets = []
    for name in sorted(os.listdir(directory)):
        if name == "limit":
            continue
        ticket = TICKET.fullmatch(name)
        if ticket is None:
            raise Unavailable("the swarm queue needs a dedicated directory with only its limit and seat files")
        tickets.append(ticket)
    return tickets


def configured() -> Queue | None:
    """Check the launcher's own queue before any host or client operation."""
    value = os.environ.get(DIRECTORY_ENV)
    if value is None:
        return None
    path = Path(value)
    if not path.is_absolute():
        raise Unavailable(f"{DIRECTORY_ENV} must name an absolute directory")
    label = os.environ.get(LABEL_ENV, "")
    with _directory(path) as directory:
        limit = _limit(directory, path)
        _tickets(directory)  # refuse unrelated files before any cleanup
        return Queue(path, os.fstat(directory), limit, label if ROLE_NAME.fullmatch(label) else "")


def _lock(fd: int, mode: int) -> bool:
    try:
        fcntl.flock(fd, mode | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _unchanged(queue: Queue, directory: int) -> None:
    if not datadir.same_file(queue.path, queue.identity) or _limit(directory, queue.path) != queue.limit:
        raise Unavailable("the swarm queue changed during this launch")


def held(queue: Queue | None, descriptors: tuple[int, ...]) -> bool:
    """After a slow admission check, is our own active ticket still in the same queue under the same limit?"""
    if queue is None:
        return not descriptors
    if len(descriptors) != 1:
        return False
    try:
        with _directory(queue.path) as directory:
            _unchanged(queue, directory)
            ticket = os.fstat(descriptors[0])
            if ticket.st_nlink != 1 or ticket.st_size or stat.S_IMODE(ticket.st_mode) != 0o600:
                return False
            return any(
                entry["state"] == "active" and datadir.same_file(queue.path / entry[0], ticket)
                for entry in _tickets(directory)
            )
    except Unavailable:
        return False


def _live(queue: Queue, directory: int, *, reap: bool) -> list[re.Match[str]]:
    """Under the directory lock, count only tickets still held by a launcher or its child."""
    _unchanged(queue, directory)
    live = []
    for ticket in _tickets(directory):
        name = ticket[0]
        fd = datadir.open_file(directory, name, os.O_RDONLY | os.O_NONBLOCK, directory=queue.path)
        with os.fdopen(fd, "rb"):
            info = os.fstat(fd)
            if info.st_size or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600:
                raise Unavailable("the swarm queue contains a damaged seat file")
            if not _lock(fd, fcntl.LOCK_SH):
                live.append(ticket)
            elif reap:
                os.unlink(name, dir_fd=directory)
    return live


def _register(queue: Queue, directory: int, workspace: str, lease: ExitStack) -> tuple[str, int]:
    group = workspace if ROLE_NAME.fullmatch(workspace) else "unknown"
    name = f"waiting.{time.monotonic_ns():020d}.{secrets.token_hex(8)}.{group}.{queue.label}.seat"
    fd = datadir.open_file(directory, name, os.O_RDONLY | os.O_CREAT | os.O_EXCL, directory=queue.path)
    lease.callback(os.close, fd)  # never LOCK_UN a descriptor shared with a surviving child
    if not _lock(fd, fcntl.LOCK_EX):
        raise Unavailable("the swarm queue could not lock a new ticket")
    return name, fd


def _wait(
    queue: Queue,
    workspace: str,
    stop: threading.Event,
    lease: ExitStack,
    entered: Callable[[str], None] | None,
    halted: threading.Event | None,
    waiting_check: Callable[[], bool] | None = None,
) -> int | None:
    """Wait in line for capacity. `entered` is told the new ticket's ID, outside the lock, before it can turn active."""
    registered = None
    with _directory(queue.path) as directory:
        while not stop.is_set() and not (halted and halted.is_set()):
            # The check may take a supervisor lock. Never call it under the directory flock.
            if waiting_check is not None and waiting_check() is not True:
                return None
            new = False
            if _lock(directory, fcntl.LOCK_EX):
                try:
                    live = _live(queue, directory, reap=True)
                    waiting = [ticket[0] for ticket in live if ticket["state"] == "waiting"]
                    active_count = len(live) - len(waiting)
                    if registered is None:
                        registered = _register(queue, directory, workspace, lease)
                        waiting.append(registered[0])
                        new = entered is not None
                    name, fd = registered
                    if name not in waiting:
                        raise Unavailable("a swarm queue ticket disappeared")
                    if not new and waiting[0] == name and active_count < queue.limit:
                        active = name.replace("waiting.", "active.", 1)
                        os.rename(name, active, src_dir_fd=directory, dst_dir_fd=directory)
                        return fd
                finally:
                    fcntl.flock(directory, fcntl.LOCK_UN)
            if new and entered is not None and registered is not None:
                entered(registered[0].split(".")[2])  # the ticket's ID. An error here gives the ticket up
                continue
            stop.wait(0.1)
    return None


@contextmanager
def reserve(
    queue: Queue | None,
    workspace: str,
    stop: threading.Event,
    entered: Callable[[str], None] | None = None,
    *,
    halted: threading.Event | None = None,
    waiting_check: Callable[[], bool] | None = None,
) -> Generator[tuple[int, ...] | None]:
    """Yield the descriptors to pass to one client, or None if cancelled while waiting.

    With a queue, `entered` is called once with the ticket's local ID when the seat starts to wait. If it
    raises, the ticket is given up and the error is the caller's. A supervisor can halt admission of
    waiting seats without cancelling the turns it has already started.
    """
    if queue is None:
        yield ()
        return
    with ExitStack() as lease:
        fd = _wait(queue, workspace, stop, lease, entered, halted, waiting_check)
        yield None if fd is None else (fd,)


def _observed() -> tuple[Queue, list[re.Match[str]]] | None:
    """The configured queue and its live tickets, read without writing. None when no queue is configured."""
    queue = configured()
    if queue is None:
        return None
    with _directory(queue.path) as directory:
        if not _lock(directory, fcntl.LOCK_SH):
            raise Changing("the swarm queue is changing, try again")
        return queue, _live(queue, directory, reap=False)


def tickets() -> list[Ticket]:
    """Each live reservation by its local ID: the active ones, then the waiting in line order. Read-only.

    An active ticket is capacity a launcher holds. Its seat may have no alias and no client yet.
    """
    observed = _observed()
    now = time.monotonic_ns()
    return [
        Ticket(
            id=ticket["id"],
            state=ticket["state"],
            workspace=ticket["workspace"],
            label=ticket["label"],
            wait_seconds=(now - int(ticket["since"])) // 1_000_000_000 if ticket["state"] == "waiting" else None,
        )
        for ticket in (observed[1] if observed else ())
    ]


def snapshot() -> Snapshot:
    """A read-only local observation, including clients whose launcher has exited."""
    observed = _observed()
    if observed is None:
        return Snapshot(limit=None, active=0, waiting=0, groups=[])
    queue, live = observed
    groups: dict[tuple[str, str], Group] = {}
    now = time.monotonic_ns()
    active = 0
    for ticket in live:
        key = (ticket["workspace"], ticket["label"])
        group = groups.setdefault(
            key, Group(workspace=key[0], label=key[1], active=0, waiting=0, oldest_wait_seconds=None)
        )
        if ticket["state"] == "active":
            group["active"] += 1
            active += 1
        else:
            age = (now - int(ticket["since"])) // 1_000_000_000
            group["waiting"] += 1
            group["oldest_wait_seconds"] = max(group["oldest_wait_seconds"] or 0, age)
    return Snapshot(
        limit=queue.limit, active=active, waiting=len(live) - active, groups=[groups[k] for k in sorted(groups)]
    )
