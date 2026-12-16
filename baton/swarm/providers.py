"""Provider adapters: how one seat's model client is started and how its result is read.

An adapter knows its client's flags, environment and output. The launcher owns everything else: seats,
credentials, concurrency, deadlines, cancellation and receipts. To add a provider, write a class with these
three methods and add it to `PROVIDERS`.
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass
from typing import Protocol

from baton.config import ConfigError

# Runtime basics only. Baton's own variables, and so the launcher's token, never reach a model client.
ENVIRONMENT = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR")
MAX_DETAIL = 200


@dataclass(frozen=True)
class Turn:
    """One model run: the command, its whole environment and what it reads on stdin."""

    argv: list[str]
    env: dict[str, str]
    stdin: bytes


class Provider(Protocol):
    def ready(self) -> None:
        """Raise `ConfigError` when the client cannot run here. Called once, before any seat is bound."""
        ...

    def turn(self, model: str, prompt: str, mcp_server: list[str]) -> Turn:
        """The run that gives `model` the prompt, with `mcp_server` (a stdio MCP command) as its only tools."""
        ...

    def failure(self, returncode: int | None, stdout: bytes) -> str | None:
        """Why a finished run did not complete its turn, in a few words; None when it did."""
        ...


class Codex:
    """The Codex CLI, one `codex exec` per seat, with no session record, user config, shell or other tool."""

    DISABLED = (
        "hooks",
        "apps",
        "plugins",
        "memories",
        "multi_agent",
        "shell_tool",
        "unified_exec",
        "shell_snapshot",
    )
    SERVER = "baton"

    def ready(self) -> None:
        if shutil.which("codex") is None:
            raise ConfigError("the codex provider needs the `codex` command on PATH")

    def turn(self, model: str, prompt: str, mcp_server: list[str]) -> Turn:
        server = f"mcp_servers.{self.SERVER}"
        overrides = (
            'web_search="disabled"',
            'approval_policy="never"',
            "project_doc_max_bytes=0",
            # JSON strings and arrays of strings are valid TOML, which is what `-c` parses.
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
            *(part for feature in self.DISABLED for part in ("--disable", feature)),
            *(part for override in overrides for part in ("-c", override)),
            "-",
        ]
        env = {name: os.environ[name] for name in (*ENVIRONMENT, "CODEX_HOME") if name in os.environ}
        return Turn(argv, env, prompt.encode("utf-8"))

    def failure(self, returncode: int | None, stdout: bytes) -> str | None:
        completed, problem = False, None
        for line in stdout.decode("utf-8", "replace").split("\n"):
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            kind = event.get("type") if isinstance(event, dict) else None
            if kind == "turn.completed":
                completed = True
            elif kind in {"error", "turn.failed"} and problem is None:
                error = event.get("error")
                message = error.get("message") if isinstance(error, dict) else event.get("message")
                problem = f"{kind}: {message}"[:MAX_DETAIL] if message else kind
        if problem is not None:
            return problem
        if returncode != 0:
            return f"codex exited with status {returncode}"
        return None if completed else "codex reported no completed turn"


PROVIDERS: dict[str, Provider] = {"codex": Codex()}
