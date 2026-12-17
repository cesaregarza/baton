"""Provider adapters. Each one says how a seat's model client is started and how its result is read.

An adapter knows its client's flags, environment and output. The launcher owns seats, credentials,
concurrency, deadlines, cancellation and receipts. To add a provider, write a class with these three methods
and add it to `PROVIDERS`.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from baton.config import ConfigError
from baton.graph import native
from baton.graph.failure import TransportError

# Runtime basics only. Baton's own variables, and so the launcher's token, never reach a model client.
ENVIRONMENT = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR")


@dataclass(frozen=True)
class Turn:
    """One model run, as its command, its whole environment and what it reads on stdin."""

    argv: list[str]
    env: dict[str, str]
    stdin: bytes


class Provider(Protocol):
    def prepare(self, model: str, scratch: Path) -> Any:
        """Check that the client can run `model` here, once per launch and before any seat is bound.

        `scratch` is the launch's private directory, removed when the launch ends. Whatever this returns is
        handed to every `turn` of the launch. Raise `ConfigError` to refuse the launch.
        """
        ...

    def turn(self, prepared: Any, model: str, prompt: str, mcp_server: list[str]) -> Turn:
        """The run that gives `model` the prompt, with `mcp_server` (a stdio MCP command) as its only tools."""
        ...

    def failure(self, returncode: int | None, stdout: bytes) -> str | None:
        """A short fixed category for a run that did not complete its turn, and None for one that did.

        The category goes into the seat's receipt, so it never quotes the client's output.
        """
        ...


class Codex:
    """The Codex CLI, one `codex exec` per seat, with the seat's bridge as its only tools.

    The client's switches alone leave tools in the request, such as the one that starts more agents. So each
    launch runs the client from a private one-model catalog with the fields that add tools cleared, beside the
    feature and instruction settings Baton's graph worker uses.
    """

    # Features the graph worker's list does not name.
    ALSO_DISABLED = ("unified_exec", "shell_snapshot")
    SERVER = "baton"

    def prepare(self, model: str, scratch: Path) -> str:
        env = self._environment()
        catalog = scratch / "codex-catalog.json"
        try:
            executable = native.resolve_executable(["codex"], env)
            listing = native._introspect(["codex", "debug", "models"], executable, env, native.CODEX_CATALOG_OUTPUT)
            native._write_catalog(str(catalog), model, listing)
        except TransportError:
            raise ConfigError(
                "the codex provider needs the `codex` command on PATH and an entry for the model in "
                "`codex debug models`"
            ) from None
        return str(catalog)

    def turn(self, prepared: str, model: str, prompt: str, mcp_server: list[str]) -> Turn:
        server = f"mcp_servers.{self.SERVER}"
        overrides = (
            *native.CODEX_OVERRIDES,
            *(f"features.{name}=false" for name in (*native.CODEX_FEATURES, *self.ALSO_DISABLED)),
            "project_doc_max_bytes=0",
            # JSON strings and arrays of strings are valid TOML, which is what `-c` parses.
            f"model_catalog_json={json.dumps(prepared)}",
            f"{server}.command={json.dumps(mcp_server[0])}",
            f"{server}.args={json.dumps(mcp_server[1:])}",
            f"{server}.required=true",
        )
        argv = [
            "codex",
            "exec",
            "--ephemeral",
            "--ignore-user-config",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            "--json",
            "--model",
            model,
            *(part for override in overrides for part in ("-c", override)),
            "-",
        ]
        return Turn(argv, self._environment(), prompt.encode("utf-8"))

    def failure(self, returncode: int | None, stdout: bytes) -> str | None:
        kinds = set()
        for line in stdout.decode("utf-8", "replace").split("\n"):
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict) and isinstance(event.get("type"), str):
                kinds.add(event["type"])
        if kinds & {"error", "turn.failed"}:
            return "turn_failed"
        if returncode != 0:
            return "client_exit_status"
        return None if "turn.completed" in kinds else "no_completed_turn"

    @staticmethod
    def _environment() -> dict[str, str]:
        return {name: os.environ[name] for name in (*ENVIRONMENT, "CODEX_HOME") if name in os.environ}


PROVIDERS: dict[str, Provider] = {"codex": Codex()}
