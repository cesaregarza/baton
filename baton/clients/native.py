"""Shared process bounds, environment filtering and Codex catalog preparation.

Swarm seats and local graph producers set different tool permissions. Both use these process
controls and start with a single model whose catalog fields cannot add tools.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .failure import Category, TransportError

# The shared baseline for `-c features.NAME=false`. Each caller supplies its own additional restrictions.
CODEX_FEATURES = (
    "shell_tool",
    "apps",
    "plugins",
    "hooks",
    "multi_agent",
    "memories",
    "view_image",
    "image_generation",
    "browser_use",
    "computer_use",
    "request_permissions_tool",
    "sleep_tool",
)
CODEX_OVERRIDES = (
    'approval_policy="never"',
    'web_search="disabled"',
    # The instruction sources the client would add beside Baton's own, and the tools no catalog field governs.
    "include_permissions_instructions=false",
    "include_collaboration_mode_instructions=false",
    "include_environment_context=false",
    "skills.include_instructions=false",
    "features.goals=false",
    "features.incremental_tools=false",
    "tools.experimental_request_user_input={enabled=false}",
)
# The fields through which the client's catalog entry for a model adds tools whatever the switches say.
CODEX_CATALOG_CLEARED = {
    "tool_mode": "direct",
    "multi_agent_version": None,
    "experimental_supported_tools": [],
    "apply_patch_tool_type": None,
}
CODEX_CATALOG_OUTPUT = 16 * 1024 * 1024
ENV_ALLOWLIST = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TERM")
FORBIDDEN_ENV_PREFIXES = ("BATON_",)
MAX_STDERR_BYTES = 64 * 1024
VERIFY_TIMEOUT = 30
VERIFY_OUTPUT = 1_000_000
_CHUNK = 64 * 1024


def child_environment(credential_env: list[str]) -> dict[str, str]:
    """Only runtime basics and the configured provider-auth names; Baton's own variables never cross."""
    names = [*ENV_ALLOWLIST, *credential_env]
    if any(name.startswith(FORBIDDEN_ENV_PREFIXES) for name in names):
        raise TransportError(Category.ISOLATION, "a Baton variable was requested for a model process")
    return {name: os.environ[name] for name in names if name in os.environ}


@dataclass(frozen=True)
class ProcessResult:
    returncode: int | None
    stdout: bytes
    stderr: bytes
    elapsed: float
    timed_out: bool
    truncated: bool
    cancelled: bool = False


def _kill_group(process: subprocess.Popen) -> None:
    """Kill the child's whole process group, which is where its descendants live."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _start(
    argv: list[str],
    executable: str | None,
    cwd: str,
    env: dict[str, str],
    stop: threading.Event | None,
    halted: threading.Event | None,
    pass_fds: tuple[int, ...],
    spawn: Callable[[], AbstractContextManager[bool]] | None,
) -> subprocess.Popen[bytes] | None:
    """Hold a local authorization guard only through process creation."""
    process = None
    try:
        with spawn() if spawn else nullcontext(True) as allowed:
            if allowed is not True or (stop is not None and stop.is_set()) or (halted is not None and halted.is_set()):
                return None
            process = subprocess.Popen(
                argv,
                executable=executable,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=cwd,
                env=env,
                start_new_session=True,
                close_fds=True,
                pass_fds=pass_fds,
            )
    except BaseException as error:
        if process is not None:
            # A failed guard exit cannot orphan a child or be reported as proof of non-start.
            with process:
                _kill_group(process)
            if isinstance(error, TransportError):
                raise RuntimeError("authorization guard failed after spawn") from error
            raise
        if not isinstance(error, OSError):
            if spawn is not None and isinstance(error, Exception):
                return None
            raise
        raise TransportError(Category.TRANSPORT, f"native client could not start ({type(error).__name__})") from None
    return process


def run_process(
    argv: list[str],
    *,
    executable: str | None = None,
    stdin: bytes,
    env: dict[str, str],
    cwd: str,
    timeout: float,
    max_stdout: int,
    stop: threading.Event | None = None,
    halted: threading.Event | None = None,
    pass_fds: tuple[int, ...] = (),
    spawn: Callable[[], AbstractContextManager[bool]] | None = None,
) -> ProcessResult:
    """Run argv in its own session with bounded pipes; over-bound output, the deadline or `stop` kills the group.

    Returns only after the group is killed and the client reaped, so no model process outlives the call. A `stop`
    already set starts no process and returns a cancelled result with no return code. An
    `executable` runs that file in place of argv[0]'s lookup, with argv[0] passed unchanged.
    A swarm can pass read-only reservation descriptors so the child keeps its seat if the launcher dies.
    Its `halted` event prevents a new start but leaves an already running process alone.
    """
    started = time.monotonic()
    process = _start(argv, executable, cwd, env, stop, halted, pass_fds, spawn)
    if process is None:
        return ProcessResult(None, b"", b"", 0.0, False, False, cancelled=True)
    assert process.stdin is not None and process.stdout is not None and process.stderr is not None
    stdin_pipe = process.stdin
    chunks: dict[str, list[bytes]] = {"stdout": [], "stderr": []}
    flags = {"truncated": False}

    def pump(stream: Any, name: str, bound: int) -> None:
        total = 0
        while True:
            data = stream.read(_CHUNK)
            if not data:
                break
            total += len(data)
            if total > bound:
                flags["truncated"] = True
                _kill_group(process)
                continue  # drain to EOF without keeping anything past the bound
            chunks[name].append(data)
        stream.close()

    def feed() -> None:
        try:
            for offset in range(0, len(stdin), _CHUNK):
                stdin_pipe.write(stdin[offset : offset + _CHUNK])
            stdin_pipe.close()
        except (BrokenPipeError, OSError):
            pass

    workers = [
        threading.Thread(target=pump, args=(process.stdout, "stdout", max_stdout), daemon=True),
        threading.Thread(target=pump, args=(process.stderr, "stderr", MAX_STDERR_BYTES), daemon=True),
        threading.Thread(target=feed, daemon=True),
    ]
    for worker in workers:
        worker.start()
    try:
        timed_out, cancelled = _wait(process, started + timeout, stop)
    finally:
        _kill_group(process)  # descendants in the group end with the client, whether it finished or not
        process.wait()
    for worker in workers:
        worker.join(timeout=5)
    return ProcessResult(
        process.returncode,
        b"".join(chunks["stdout"]),
        b"".join(chunks["stderr"]),
        time.monotonic() - started,
        timed_out,
        flags["truncated"],
        cancelled,
    )


def _wait(process: subprocess.Popen, deadline: float, stop: threading.Event | None) -> tuple[bool, bool]:
    """Wait for exit, the deadline or a stop request; returns (timed_out, cancelled)."""
    while process.poll() is None:
        if stop is not None and stop.is_set():
            return False, True
        if time.monotonic() >= deadline:
            return True, False
        time.sleep(0.05)
    return False, False


def resolve_executable(command: list[str], env: dict[str, str]) -> str:
    """The file `command` names: argv[0] looked up on the child's own PATH as exec does, symlinks resolved.

    Verification and the launch after it run this resolved file directly, so a symlink re-pointed between them
    is never followed.
    """
    name = command[0]
    found = name if os.sep in name else shutil.which(name, path=env.get("PATH", os.defpath))
    if found is None:
        raise TransportError(Category.UNVERIFIED_CLIENT, "native client executable was not found")
    return os.path.realpath(found)


def introspect(argv: list[str], executable: str, env: dict[str, str], max_stdout: int = VERIFY_OUTPUT) -> str:
    """Version, help or catalog output: a client command that never runs a model."""
    try:
        with tempfile.TemporaryDirectory(prefix="baton-client-verify-") as cwd:
            result = run_process(
                argv,
                executable=executable,
                stdin=b"",
                env=env,
                cwd=cwd,
                timeout=VERIFY_TIMEOUT,
                max_stdout=max_stdout,
            )
    except TransportError:
        result = None
    if result is None or result.timed_out or result.returncode != 0:
        raise TransportError(Category.UNVERIFIED_CLIENT, f"native client introspection failed: {' '.join(argv[1:])}")
    return result.stdout.decode("utf-8", "replace")


def prepare_catalog(command: list[str], executable: str, env: dict[str, str], path: str, model: str) -> frozenset[str]:
    """Inspect the already resolved client once and write its restricted one-model catalog.

    Keep the caller's command prefix and environment intact. Return the advertised efforts for the
    caller's own checks, without choosing one or inferring a fallback.
    """
    listing = introspect([*command, "debug", "models"], executable, env, CODEX_CATALOG_OUTPUT)
    return write_catalog(path, model, listing)


def write_catalog(path: str, model: str, listing: str) -> frozenset[str]:
    """A one-model catalog: the client's own entry for `model`, with the fields that add tools cleared.

    Returns the reasoning efforts the entry advertises.
    """
    try:
        models = json.loads(listing)["models"]
        entry = next(m for m in models if isinstance(m, dict) and m.get("slug") == model)
    except (ValueError, KeyError, TypeError, StopIteration):
        raise TransportError(
            Category.UNVERIFIED_CLIENT, "the client's model catalog has no entry for the model"
        ) from None
    Path(path).write_text(json.dumps({"models": [{**entry, **CODEX_CATALOG_CLEARED}]}), encoding="utf-8")
    return advertised_efforts(entry)


def advertised_efforts(entry: dict[str, Any]) -> frozenset[str]:
    """The reasoning efforts a model's catalog entry names: each supported level's effort and the default.

    An entry that names none advertises none, so no reasoning setting passes the checks.
    """
    levels = entry.get("supported_reasoning_levels")
    named = [level.get("effort") for level in levels if isinstance(level, dict)] if isinstance(levels, list) else []
    named.append(entry.get("default_reasoning_level"))
    return frozenset(effort for effort in named if isinstance(effort, str) and effort)


# Retain the original helper import for callers already inspecting a prepared catalog.
_advertised_efforts = advertised_efforts
