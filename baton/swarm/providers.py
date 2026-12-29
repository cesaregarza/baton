"""Provider adapters. Each one says how a seat's model client is started and how its result is read.

An adapter knows its client's flags, environment and output. The launcher owns seats, credentials,
concurrency, deadlines, cancellation and receipts. To add a provider, write a class with these three methods
and add it to `PROVIDERS`.

An adapter may also have either of two optional methods, which only a launch that asks for
`receipts.EVIDENCE` calls, each with the output of a client that was started. Neither is part of `Provider`,
so a client without them runs exactly as before, and neither decides an outcome.

    def observed(self, stdout: bytes) -> list[dict]:
        # [{"action": "search", "requested": 2, "failed": 0, "returned": None, "source": "tool"}, ...]

    def timings(self, stdout: bytes) -> dict[str, float]:
        # {"relay": 1.5, "native_setup": 40.2, "session": 44.0}

`observed` gives bounded counts of what the client's tools did, by `receipts.ACTIONS`. `requested` is how
many calls the client's own output shows were made. `failed` and `returned` are given only where that output
proves a call failed or content came back, and are left out or None otherwise. `source` is `provider` for
the client's own account, the default, or `tool` for a count read from a tool's own completion event. A count
of searches is never a count of pages opened. `timings` gives seconds the client itself measured for
`receipts.SPANS`, on its own clock: the outer relay or wrapper before the client proper, the client's own
setup, and its start to a usable session. Only the adapter can tell those apart, so the launcher never
guesses them. Return only counts and seconds: no query, address, argument, path or text is kept, and
anything that is not a whole entry in those fixed words is dropped.
"""

from __future__ import annotations

import io
import json
import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from baton.clients import native
from baton.clients.failure import TransportError
from baton.config import ConfigError
from baton.config.profiles import EFFORTS, Profile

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
        """Check that the client can run `model` before any seat is bound. A rollout prepares each arm once.

        An ordinary launch calls this once. Each call has its own private `scratch` directory, removed when
        the launch ends. Keep prepared state in the return value, handed to each corresponding `turn`.
        A shared instance must support both preparations and concurrent turns without overwriting state.
        Give a stateful candidate a separate client under a distinct provider name. Raise `ConfigError` to refuse.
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


@dataclass(frozen=True)
class Codex:
    """The Codex CLI, one `codex exec` per seat, with the seat's bridge as its only tools.

    The client's switches alone leave tools in the request, such as the one that starts more agents. So each
    launch runs the client from a private one-model catalog with the fields that add tools cleared, alongside the
    shared client restrictions.
    """

    # Additional features disabled for a swarm seat.
    ALSO_DISABLED = ("unified_exec", "shell_snapshot")
    SERVER = "baton"
    COUNTERS = ("input_tokens", "cached_input_tokens", "output_tokens")
    DIGITS = 19  # the longest whole number read from the client's output, sign included

    reasoning: str | None = None

    def with_profile(self, profile: Profile) -> Codex:
        return Codex(profile.reasoning)

    def prepare(self, model: str, scratch: Path) -> str | tuple[str, str]:
        env = self._environment()
        catalog = scratch / "codex-catalog.json"
        try:
            command = ["codex"]
            executable = native.resolve_executable(command, env)
            efforts = native.prepare_catalog(command, executable, env, str(catalog), model)
        except TransportError:
            raise ConfigError(
                "the codex provider needs the `codex` command on PATH and an entry for the model in "
                "`codex debug models`"
            ) from None
        if self.reasoning is None:
            return str(catalog)
        effort = self.reasoning
        if effort == "max":
            effort = next((level for level in reversed(EFFORTS) if level in efforts), "max")
        if effort not in efforts:
            raise ConfigError("the selected model does not advertise the requested reasoning effort")
        return str(catalog), effort

    def turn(self, prepared: str | tuple[str, str], model: str, prompt: str, mcp_server: list[str]) -> Turn:
        server = f"mcp_servers.{self.SERVER}"
        catalog, effort = prepared if isinstance(prepared, tuple) else (prepared, None)
        overrides = (
            *native.CODEX_OVERRIDES,
            *((f"model_reasoning_effort={json.dumps(effort)}",) if effort else ()),
            *(f"features.{name}=false" for name in (*native.CODEX_FEATURES, *self.ALSO_DISABLED)),
            "project_doc_max_bytes=0",
            # JSON strings and arrays of strings are valid TOML, which is what `-c` parses.
            f"model_catalog_json={json.dumps(catalog)}",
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
        """Complete only on a zero exit with one `turn.completed`, no later or second `turn.started`, no failure.

        An `error` or `turn.failed` outranks the exit status. Only the top-level `type` of these four kinds is
        read, so commentary, tool listings, unknown kinds and usage decide nothing. A line that gives its
        top-level `type` twice and names one of the four either way fails, or leaves the turn incomplete.
        """
        started = completed = unclear = False
        for kinds, _ in self._events(stdout):
            if "error" in kinds or "turn.failed" in kinds:
                return "turn_failed"
            if len(kinds) > 1:
                unclear = unclear or "turn.started" in kinds or "turn.completed" in kinds
            elif kinds == ("turn.started",):
                unclear, started = unclear or started or completed, True
            elif kinds == ("turn.completed",):
                unclear, completed = unclear or completed, True
        if returncode != 0:
            return "client_exit_status"
        return None if completed and not unclear else "no_completed_turn"

    def usage(self, stdout: bytes) -> dict[str, int | None]:
        """Best effort: the `COUNTERS` of the run's one `turn.completed`, each None unless it was measured.

        Measured means a whole number of zero or more, written in at most `DIGITS` characters. This never
        raises, keeps nothing else of the event and decides no outcome.
        """
        blank: dict[str, int | None] = dict.fromkeys(self.COUNTERS)
        counters = None
        for kinds, event in self._events(stdout):
            if "turn.completed" in kinds:
                if counters is not None or len(kinds) > 1:
                    return blank
                reported = event.get("usage")
                given = reported if isinstance(reported, dict) else {}
                # A measured zero stays zero, and a boolean is no count.
                counters = {
                    name: value if type(value := given.get(name)) is int and value >= 0 else None
                    for name in self.COUNTERS
                }
        return counters or blank

    @classmethod
    def _events(cls, stdout: bytes) -> Iterator[tuple[tuple[Any, ...], dict[str, Any]]]:
        """Each JSON object line in turn, after every value its top level gives for `type`.

        One line is parsed at a time and nothing is kept between lines. Any other line is skipped, whatever
        is wrong with it. A whole number longer than `DIGITS` reads as None, since Python refuses to parse a
        very long one and that would cost the line its `type`.
        """
        for line in io.BytesIO(stdout):
            try:
                event = json.loads(
                    line.decode("utf-8", "replace"),
                    object_pairs_hook=_fields,
                    parse_int=lambda digits: int(digits) if len(digits) <= cls.DIGITS else None,
                )
            except (ValueError, RecursionError):
                continue
            if isinstance(event, dict):
                kinds = event.get("type")
                yield kinds if isinstance(kinds, tuple) else (kinds,), event

    @staticmethod
    def _environment() -> dict[str, str]:
        return {name: os.environ[name] for name in (*ENVIRONMENT, "CODEX_HOME") if name in os.environ}


def _fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """A JSON object as a dict. A `type` it names more than once becomes the tuple of every value given."""
    fields = dict(pairs)
    kinds = tuple(value for key, value in pairs if key == "type")
    if len(kinds) > 1:
        fields["type"] = kinds
    return fields


PROVIDERS: dict[str, Provider] = {"codex": Codex()}
