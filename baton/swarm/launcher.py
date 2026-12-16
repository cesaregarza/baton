"""Run one swarm. Bind each seat to its own guest alias on the named workspace, give it the goal, account for it.

Every seat gets the same prompt. How the work is divided is the agents' business, on the board. Nothing here
retries a turn, creates a workspace or acts with anything but the guest login it was handed.

What a host or a client says when it fails is never copied into an error or a receipt. Each carries a short
fixed category, so a credential echoed in a failure message stays out of the output.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from baton import remote
from baton.config.models import MAX_SWARM_GOAL, usable_swarm_goal
from baton.errors import BatonError, Forbidden, InvalidRequest
from baton.graph.failure import TransportError
from baton.graph.native import run_process
from baton.swarm.providers import PROVIDERS, Provider

MAX_AGENTS = 100
MAX_CONCURRENCY = 8
DEFAULT_CONCURRENCY = 4
DEFAULT_TIMEOUT = 900.0
MAX_TIMEOUT = 7200.0
MAX_OUTPUT = 16 * 1024 * 1024
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,99}")
CATEGORY = re.compile(r"[a-z][a-z_]{0,39}")
PROMPT = """\
You are one of {agents} agents in the Baton workspace "{workspace}". Each of you has its own identity there \
and the same goal. The baton tools are your access to the workspace.

Goal:
{goal}
"""


def launch(
    host: str,
    bearer: str,
    *,
    workspace: str,
    provider: str,
    model: str,
    agents: int,
    goal: str | None = None,
    concurrency: int | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    stop: threading.Event | None = None,
) -> dict[str, Any]:
    """Refuse a bad request before anything is bound, then run the seats and return one receipt for each."""
    if provider not in PROVIDERS:
        raise InvalidRequest(f"unknown provider {provider!r}; this Baton has {', '.join(sorted(PROVIDERS))}")
    if type(agents) is not int or not 1 <= agents <= MAX_AGENTS:
        raise InvalidRequest(f"--agents must be a whole number from 1 to {MAX_AGENTS}")
    concurrency = min(agents, DEFAULT_CONCURRENCY) if concurrency is None else concurrency
    if type(concurrency) is not int or not 1 <= concurrency <= MAX_CONCURRENCY:
        raise InvalidRequest(f"--concurrency must be a whole number from 1 to {MAX_CONCURRENCY}")
    if not 0 < timeout <= MAX_TIMEOUT:
        raise InvalidRequest(f"--timeout must be more than 0 and at most {MAX_TIMEOUT:g} seconds")
    if not MODEL.fullmatch(model):
        raise InvalidRequest("--model must be a model name of letters, digits and . _ : / -")
    if not workspace or not (goal is None or usable_swarm_goal(goal)):
        raise InvalidRequest(f"name a workspace, and give --goal 1 to {MAX_SWARM_GOAL} characters that are not blank")
    client = PROVIDERS[provider]
    run = secrets.token_hex(4)
    stop = stop or threading.Event()
    seen: set[str] = set()
    lock = threading.Lock()

    def seat(number: int, directory: Path, prepared: Any, prompt: str) -> dict[str, Any]:
        receipt: dict[str, Any] = {"seat": number, "run": run, "workspace": workspace, "alias": None, "code": None}
        if stop.is_set():
            return {**receipt, "outcome": "not_started"}
        try:
            bound = _bind(host, bearer, workspace, f"swarm-{run}-{number}")
            with lock:
                if bound["alias_id"] in seen:
                    raise Forbidden("this seat's alias is already another seat's")
                seen.add(bound["alias_id"])
        except BatonError as error:
            return {**receipt, "outcome": "refused", "reason": error.code}
        receipt |= {"alias": bound["alias"], "code": bound["code"]}
        credentials = directory / f"seat-{number}.json"
        with os.fdopen(os.open(credentials, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
            json.dump({"url": remote.mcp_url(host), "bearer": bearer, "binding": bound["binding_token"]}, file)
        receipt |= _turn(client, prepared, model, prompt, credentials, timeout, stop)
        if any(secret in json.dumps(receipt) for secret in (bearer, bound["binding_token"])):
            receipt["reason"] = "withheld"  # an adapter's category quoted a credential
        return receipt

    with tempfile.TemporaryDirectory(prefix="baton-swarm-") as made:
        prepared = client.prepare(model, Path(made))
        prompt = PROMPT.format(agents=agents, workspace=workspace, goal=_preflight(host, bearer, workspace, goal))
        with ThreadPoolExecutor(concurrency) as pool:
            futures = [pool.submit(seat, number, Path(made), prepared, prompt) for number in range(1, agents + 1)]
            seats = [future.result() for future in futures]
    return {
        "run": run,
        "workspace": workspace,
        "provider": provider,
        "model": model,
        "requested": agents,
        "completed": sum(seat["outcome"] == "completed" for seat in seats),
        "seats": seats,
    }


def require_guest_seat(me: dict[str, Any], workspace: str) -> None:
    """Refuse unless `whoami` shows an ephemeral guest on the named workspace, so no role's login or mapped alias."""
    if (me.get("credential_role"), me.get("effective_role"), me.get("agent_kind")) != ("guest", "guest", "ephemeral"):
        raise Forbidden("a swarm seat is an ephemeral guest; this login or alias acts as a configured role")
    if me.get("workspace") != workspace:
        raise Forbidden(f"this host does not serve the workspace {workspace!r}")


def _preflight(host: str, bearer: str, workspace: str, goal: str | None) -> str:
    """Check the login and workspace once, before any seat is bound, and settle the run's goal.

    A launch with no goal of its own asks this same call for the workspace's standing goal.
    """
    me = _ask(host, bearer, "whoami", {} if goal is not None else {"swarm_goal_for": workspace})
    require_guest_seat(me, workspace)
    goal = goal if goal is not None else me.get("swarm_goal")
    if not usable_swarm_goal(goal):
        raise InvalidRequest(
            f"the host gave no usable swarm_goal for the workspace {workspace!r}; set it under [workspace] "
            "on the host, or pass --goal"
        )
    return goal.strip()


def _ask(host: str, bearer: str, tool: str, arguments: dict[str, Any]) -> Any:
    """Call the host. A refusal keeps the host's code when it is a plain category, and never the host's words."""
    try:
        answer = remote.call(host, bearer, tool, arguments)
    except BatonError as error:
        code = error.code if CATEGORY.fullmatch(error.code) else "host_error"
        raise remote.RemoteRefusal(code, f"the host refused or failed {tool}") from None
    if not isinstance(answer, dict):
        raise remote.RemoteRefusal("host_error", f"the host gave no usable answer to {tool}")
    return answer


def _bind(host: str, bearer: str, workspace: str, name: str) -> dict[str, Any]:
    """A new alias for one seat, with the host's own word on who its binding is. Nobody keeps its passphrase."""
    bound = _ask(host, bearer, "claim_alias", {"name": name, "passphrase": secrets.token_urlsafe(32)})
    if not all(isinstance(bound.get(key), str) for key in ("alias_id", "alias", "code", "binding_token")):
        raise remote.RemoteRefusal("host_error", "the host gave no usable binding")
    me = _ask(host, bearer, "whoami", {"token": bound["binding_token"]})
    require_guest_seat(me, workspace)
    if me.get("alias") != name or bound["alias"] != name:
        raise Forbidden("the host did not bind this seat's own alias")
    return bound


def _turn(
    client: Provider, prepared: Any, model: str, prompt: str, credentials: Path, timeout: float, stop: threading.Event
) -> dict[str, Any]:
    """Run the seat's one turn in an empty directory of its own, and say how it ended."""
    turn = client.turn(prepared, model, prompt, [sys.executable, "-m", "baton.swarm.bridge", str(credentials)])
    workdir = credentials.with_suffix("")
    workdir.mkdir()
    try:
        result = run_process(
            turn.argv,
            stdin=turn.stdin,
            env=turn.env,
            cwd=str(workdir),
            timeout=timeout,
            max_stdout=MAX_OUTPUT,
            stop=stop,
        )
    except TransportError:
        return {"outcome": "failed", "reason": "client_not_started"}
    seconds = {"seconds": round(result.elapsed, 1)}
    if result.cancelled:
        return {"outcome": "interrupted", **seconds}
    if result.timed_out:
        return {"outcome": "timed_out", **seconds}
    if result.truncated:
        return {"outcome": "failed", "reason": "output_limit", **seconds}
    problem = client.failure(result.returncode, result.stdout)
    if problem is not None:
        return {"outcome": "failed", "reason": problem, **seconds}
    return {"outcome": "completed", **seconds}
