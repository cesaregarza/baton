"""Append validated TOML sections without reformatting a host's configuration."""

from __future__ import annotations

import fcntl
import os
import stat
import tomllib
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from baton import config, datadir
from baton.config import Config, ConfigError


def parse(text: str, path: Path) -> Config:
    try:
        return config.parse(tomllib.loads(text), base=path.parent)
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"Cannot append settings to {path}. Check for an existing table. {error}") from None


def _read(path: Path, directory: int) -> bytes:
    fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022 or info.st_nlink != 1:
            raise ConfigError("Use a regular config file owned and writable only by you, without links")
        return file.read()


@contextmanager
def install_entry(explicit: str | None, original: Config, entry: str) -> Generator[Config]:
    """Serialize Baton editors across atomic replacements. Undo our edit if membership is refused."""
    path = config.config_path(explicit)
    try:
        with datadir.checked_parent(path.parent) as directory:
            fcntl.flock(directory, fcntl.LOCK_EX)
            before = _read(path, directory)
            if parse(before.decode(), path) != original:
                raise ConfigError("Configuration changed. Check the latest settings and retry.")
            after = before + b"\n" + entry.encode() + b"\n"
            updated = parse(after.decode(), path)
            datadir.replace_file(directory, path.name, after)
            try:
                yield updated
            except BaseException:
                if _read(path, directory) == after:
                    datadir.replace_file(directory, path.name, before)
                raise
    except OSError as error:
        raise ConfigError(f"Could not update {path}. {error.strerror}") from None
