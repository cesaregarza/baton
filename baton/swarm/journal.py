"""Private run files, marker leases and durable, locked appends.

The receipt writer supplies the event rules. Locked callbacks inspect the same
descriptor that will take the next lines. Optional failures leave the writer open.
"""

from __future__ import annotations

import fcntl
import json
import os
import stat
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from baton import datadir
from baton.config import ConfigError

MAX_LOG = 64 * 1024 * 1024
LOCK_WAIT = 5.0  # seconds a writer waits for another writer's one line before it gives up
SPARE_WAIT = 1.0  # seconds an optional line waits for the log's lock before it is given up
# What every `OPTIONAL` line is written after. No other line starts with it, so what is left of an optional line
# that was cut short is told from a mandatory one by its first byte and is left out like any other optional
# line that is not whole. JSON reads past it.
SPARE_LEAD = b" "


class Unavailable(ConfigError):
    """The run's record cannot be made, or read, safely."""


def _lock(fd: int, mode: int, wait: float = LOCK_WAIT) -> bool:
    """Take the file's lock, or give up after `wait` seconds. A stuck writer never blocks another for good."""
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.01)


def _append(fd: int, *records: dict[str, Any], lead: bytes = b"") -> None:
    """Write whole lines at once and sync once, under the file's lock. A line torn by an earlier death is closed off.

    `lead` goes before each line. Only an `OPTIONAL` line has one, `SPARE_LEAD`.
    """
    line = b"".join(lead + json.dumps(record, separators=(",", ":")).encode() + b"\n" for record in records)
    size = os.fstat(fd).st_size
    if size and os.pread(fd, 1, size - 1) != b"\n":
        line = b"\n" + line
    if os.write(fd, line) != len(line):
        raise OSError("short write")
    os.fsync(fd)


def _marked(directory: int | None, seat: int, made: tuple[int, int] | None = None) -> bool:
    """Whether the seat's marker is still an empty private file of one name, and the one `made` if that is known."""
    try:
        if directory is None:
            return False
        found = os.stat(f"intact-{seat}", dir_fd=directory, follow_symlinks=False)
    except OSError:
        return False
    private = stat.S_ISREG(found.st_mode) and stat.S_IMODE(found.st_mode) == 0o600 and found.st_uid == os.geteuid()
    ours = private and found.st_nlink == 1 and found.st_size == 0
    return ours and made in (None, (found.st_dev, found.st_ino))


class Log:
    """One append-only file of a record. After any failed write it saves nothing more.

    Every write first checks that the open file is still the one its name gives in the record's directory,
    private and with one name, and that the directory is still the private one at the record's path.
    """

    def __init__(self, path: Path, name: str, run: str, making: int = 0) -> None:
        self.path, self.name, self.run = path, name, run
        self._lock = threading.RLock()
        self._fd: int | None = None
        self._directory: int | None = None
        try:
            with datadir.opened(path, create=False) as directory:
                self._fd = datadir.open_file(directory, name, os.O_RDWR | os.O_APPEND | making, directory=path)
                self._directory = os.dup(directory)
                os.fsync(directory)
        except (OSError, datadir.UnsafeDataDir):
            self.close()

    @property
    def saved(self) -> bool:
        return self._fd is not None

    def _valid(self, record: dict[str, Any]) -> bool:
        raise NotImplementedError

    optional: tuple[str, ...] = ()

    def note(self, event: str, **fields: Any) -> bool:
        """Save one event before the caller acts on it. False means it is not saved and the caller must not act."""
        return self._save(event, fields)

    def _save(self, event: str, fields: dict[str, Any] | list[dict[str, Any]], given: Any = None) -> bool:
        """Append one line. `given` reads the log under the same lock as the append and so decides with it.

        It returns more fields for the line, or None to leave the line unwritten with the log still good.
        An error from it, like any failed write, ends this writer. A list of `fields` is saved as that many
        lines of the one event, in one write with one sync, and all of them or none.
        """
        rows = fields if isinstance(fields, list) else [fields]
        with self._lock:
            try:
                fd = self._fd
                if fd is None or not _lock(fd, fcntl.LOCK_EX):
                    raise OSError("the log is closed, or another writer holds it")
                try:
                    self._checked()  # after the wait for the lock, so the file is judged as it is now
                    more = {} if given is None else given(fd)
                    if more is None:
                        return False
                    stamp = f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}"
                    records = [{"at": stamp, "run": self.run, "event": event, **row, **more} for row in rows]
                    if not all(map(self._valid, records)):
                        raise ValueError(event)
                    _append(fd, *records)
                    self._checked()  # and again after the write and sync, before the caller acts on the line
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except (OSError, ValueError):
                self.failed()
                self.close()
                return False
            return True

    def _checked(self) -> int:
        fd, directory = self._fd, self._directory
        if fd is None or directory is None:
            raise OSError("closed")
        held, folder = os.fstat(fd), os.fstat(directory)
        named = os.stat(self.name, dir_fd=directory, follow_symlinks=False)
        private = stat.S_ISREG(held.st_mode) and stat.S_IMODE(held.st_mode) == 0o600 and held.st_uid == os.geteuid()
        in_place = os.path.samestat(held, named) and held.st_nlink == 1 and datadir.same_file(self.path, folder)
        if not (private and in_place and stat.S_IMODE(folder.st_mode) == 0o700):
            raise OSError("the record is no longer the private file its writer opened")
        return fd

    def failed(self) -> None:
        """What a writer does, besides stopping, when a line cannot be saved."""

    def spare(self, event: str, rows: list[dict[str, Any]], given: Any = None) -> bool:
        """Append the lines of one `OPTIONAL` event, or leave the log and this writer exactly as they were.

        `given` decides under the log's lock, as in `_save`, and None from it leaves the lines unwritten. A
        lock that is not free in `SPARE_WAIT` seconds, a line that is not valid and a write that fails all
        give False and nothing else: the writer is not stopped, the seat's marker is not touched and no
        caller may act on the answer. So nothing optional can cost a seat a line it must save.
        """
        with self._lock:
            fd = self._fd
            if fd is None or event not in self.optional or not rows or not _lock(fd, fcntl.LOCK_EX, SPARE_WAIT):
                return False
            try:
                self._checked()
                more = {} if given is None else given(fd)
                if more is None:
                    return False
                stamp = f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}"
                records = [{"at": stamp, "run": self.run, "event": event, **row, **more} for row in rows]
                if not all(map(self._valid, records)):
                    return False
                _append(fd, *records, lead=SPARE_LEAD)  # so a write cut short here is never read as damage
            except (OSError, ValueError, TypeError):
                return False
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
            return True

    def close(self) -> None:
        with self._lock:
            for fd in (self._fd, self._directory):
                if fd is not None:
                    os.close(fd)
            self._fd = self._directory = None

    def lock_directory(self) -> os.stat_result:
        self._checked()
        if self._directory is None or not _lock(self._directory, fcntl.LOCK_EX, 0):
            raise OSError("directory is locked")
        return os.fstat(self._directory)

    def make_marker(self, seat: int) -> tuple[int, int]:
        if self._directory is None:
            raise OSError("closed")
        fd = datadir.open_file(
            self._directory, f"intact-{seat}", os.O_WRONLY | os.O_CREAT | os.O_EXCL, directory=self.path
        )
        try:
            made = os.fstat(fd)
            return made.st_dev, made.st_ino
        finally:
            os.close(fd)

    @contextmanager
    def marker_lease(
        self, seat: int, accepts: Callable[[tuple[int, int]], bool], markers: dict[int, tuple[int, int]]
    ) -> Generator[tuple[int, ...]]:
        try:
            with self._lock:
                if self._directory is None:
                    raise OSError
                fd = datadir.open_file(
                    self._directory, f"intact-{seat}", os.O_RDONLY | os.O_NONBLOCK, directory=self.path
                )
        except (OSError, datadir.UnsafeDataDir):
            self.close()
            raise Unavailable("cannot open the seat's private marker") from None
        try:
            with self._lock:
                info = os.fstat(fd)
                key = info.st_dev, info.st_ino
                expected = accepts(key)
                if not expected or not _marked(self._directory, seat, key) or not _lock(fd, fcntl.LOCK_EX, 0):
                    self.close()
                    raise Unavailable("a client still holds a seat or its marker changed")
                markers[seat] = key
            yield (fd,)
        finally:
            os.close(fd)  # no LOCK_UN on a descriptor shared with the client

    def remove_marker(self, seat: int) -> None:
        """Remove the seat's `intact` marker, which needs no room on the disk. Nothing else is ever touched.

        Only that name in the run's own directory is removed, and only while it is the empty private file the
        launcher made. The launcher then does not close the log as clean and the reader calls it `failed`.
        """
        try:
            if self._directory is not None:
                self._unmark(self._directory, seat)
            else:  # the log was never opened, or was closed. The directory may still be reached
                with datadir.opened(self.path, create=False) as directory:
                    self._unmark(directory, seat)
        except (OSError, datadir.UnsafeDataDir):
            pass  # a send left without an answer in the log is then what tells the launcher

    def _unmark(self, directory: int, seat: int) -> None:
        if _marked(directory, seat):
            os.unlink(f"intact-{seat}", dir_fd=directory)


def raw(fd: int) -> bytes:
    """Keep the extra byte so the reader can distinguish overflow from an exact fit."""
    return os.pread(fd, MAX_LOG + 1, 0)


@contextmanager
def reading(directory: int, name: str, path: Path, *, strict: bool = False) -> Generator[int]:
    """Keep the read lock through parsing, including a strict admission check."""
    fd = datadir.open_file(directory, name, os.O_RDONLY | os.O_NONBLOCK, directory=path)
    try:
        if os.fstat(fd).st_nlink != 1:
            raise Unavailable("the run's record holds a file with more than one name")
        # Offline inspection may read past a stuck writer. A decision to start work needs a locked read.
        if not _lock(fd, fcntl.LOCK_SH, LOCK_WAIT if strict else 1.0) and strict:
            raise Unavailable("another writer holds the seat's send log")
        yield fd
    finally:
        os.close(fd)
