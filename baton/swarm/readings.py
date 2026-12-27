"""Read the same run for several purposes within one operation. No reading grants permission to act."""

from __future__ import annotations

import os
from collections.abc import Iterable
from copy import deepcopy
from pathlib import Path
from typing import Any

from baton import datadir
from baton.swarm import receipts


def _stamp(info: os.stat_result) -> tuple[int, ...]:
    # Reading may update atime. Replacement, appends and permission changes all matter.
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_uid,
        info.st_gid,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _identity(path: Path) -> tuple:
    """Compare metadata only. Keep the same private directory and path checks as the parser."""
    if not path.is_absolute():
        return ("relative",)
    try:
        with datadir.opened(path, create=False) as directory:
            # Sibling records can change independently. Ignore timestamps on ancestors.
            chain = tuple(_stamp(parent.lstat())[:5] for parent in path.parents)
            entries = tuple(
                (name, _stamp(os.stat(name, dir_fd=directory, follow_symlinks=False)))
                for name in sorted(os.listdir(directory))
            )
            return "record", chain, _stamp(os.fstat(directory)), entries
    except datadir.UnsafeDataDir as error:
        return ("unsafe", str(error))
    except OSError as error:
        return ("unavailable", error.errno)


class Readings:
    """One caller's short-lived set of run records. Create afresh for each operation.

    The first inspection pins that record for the decision. Recheck with `steady` after any other work
    before relying on the results. Within one call `decide` starts a new decision, allowing a changed
    record to be read afresh. Never carry these readings across calls, approvals or protocol steps
    that require independent inspections.
    """

    def __init__(self) -> None:
        self._records: dict[Path, tuple[tuple, dict[str, Any] | str]] = {}
        self._selected: dict[Path, tuple] = {}

    def decide(self) -> None:
        """Begin another decision within this operation, keeping only unchanged readings on reuse."""
        self._selected.clear()

    def inspect(self, value: str | Path) -> dict[str, Any]:
        """A private copy of `receipts.inspect`, with the same Unavailable refusals. Changes raise OSError."""
        path = Path(value)
        before = _identity(path)
        if self._selected.setdefault(path, before) != before:
            raise OSError("a native record changed during one decision")
        kept = self._records.get(path)
        if kept is None or kept[0] != before:
            try:
                saved = receipts.inspect(path)
            except receipts.Unavailable as error:
                saved = str(error)
            if _identity(path) != before or (isinstance(saved, dict) and before[0] != "record"):
                raise OSError("a native record changed while it was read")
            self._records[path] = kept = (before, saved)
        if isinstance(kept[1], str):
            raise receipts.Unavailable(kept[1])
        return deepcopy(kept[1])

    def steady(self, paths: Iterable[str | Path]) -> bool:
        """Whether each named record selected in this decision still has the same identity."""
        return all(self._selected[path] == _identity(path) for path in map(Path, paths) if path in self._selected)
