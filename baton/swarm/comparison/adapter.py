"""The consuming application supplies the implementation. A comparison file cannot load code."""

from pathlib import Path
from typing import Any, Protocol


class Adapter(Protocol):
    """A trusted catalog of immutable components and an isolated runner for one attempt at a time."""

    @property
    def revision(self) -> str:
        """Pin the catalog and runner, including the meaning of every reference they accept."""
        ...

    def resolve(self, settings: dict[str, Any]) -> dict[str, Any]:
        """Resolve defaults and reject unavailable versions and unsupported combinations before any start."""
        ...

    def preflight(self, task: dict[str, Any]) -> str | None:
        """Validate the fixed task and evidence. Return an optional digest of a preselected scoring key."""
        ...

    def ceiling(self, settings: dict[str, Any]) -> int | None:
        """Maximum charge enforceable by this adapter per attempt in millionths of a currency unit."""
        ...

    def run(self, worker: dict[str, Any], assignment: dict[str, Any], workdir: Path) -> dict[str, Any]:
        """Give a fresh client only this task and its own tools. Never pass operator state or credentials.

        Honor the quoted ceiling. Return actual components, outcome, answer and observed accounting.
        Only a definite failure safe to try again may return error. A lost response is uncertain.
        """
        ...
