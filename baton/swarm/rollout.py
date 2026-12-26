"""Choose a worker for each seat before launch, and verify the same draw from a private record.

Version 1 gives each assignment (or each unassigned seat number) its own stable bucket. Increasing
the percentage adds buckets to B. Reordering work or changing a candidate leaves the buckets alone.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from typing import Any

from baton.config import ROLE_NAME
from baton.errors import InvalidRequest

MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,99}")
ASSIGNMENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
MAX_VERSION = 10**9
MAX_BRIEF = 20_000
MAX_SEATS = 100
VERSION = 1
_DIGEST = re.compile(r"[0-9a-f]{64}")


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _name(pattern: re.Pattern[str], value: Any) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _worker(value: Any, *, candidate: bool = False) -> bool:
    if not isinstance(value, dict):
        return False
    fields = {"provider", "model"}
    if candidate and "brief_digest" in value:
        if not _name(_DIGEST, value["brief_digest"]):
            return False
        fields.add("brief_digest")
    return value.keys() == fields and _name(ROLE_NAME, value["provider"]) and _name(MODEL, value["model"])


def _settings(plan: dict[str, Any]) -> bool:
    percent, seed = plan["percent"], plan["seed"]
    return (
        _name(ASSIGNMENT_ID, plan["experiment"])
        and type(percent) is int
        and 0 <= percent <= 100
        and type(seed) is int
        and 0 <= seed < 2**63
        and _worker(plan["A"])
        and _worker(plan["B"], candidate=True)
        and plan["A"] != plan["B"]
    )


def _ids(keys: list[tuple[str, int]], agents: int) -> set[str]:
    if not isinstance(keys, list) or len(keys) != agents:
        raise InvalidRequest("a rollout needs one assignment per assigned seat")
    seen: set[str] = set()
    for key in keys:
        if not isinstance(key, tuple) or len(key) != 2:
            raise InvalidRequest("a rollout assignment needs an ID and version")
        name, version = key
        numbered = type(version) is int and 1 <= version <= MAX_VERSION
        if not _name(ASSIGNMENT_ID, name) or name in seen or not numbered:
            raise InvalidRequest("a rollout assignment needs a distinct ID and valid version")
        seen.add(name)
    return seen


def _eligible(names: Any) -> bool:
    return (
        isinstance(names, list)
        and 1 <= len(names) <= MAX_SEATS
        and all(_name(ASSIGNMENT_ID, name) for name in names)
        and len(set(names)) == len(names)
    )


def _allocate(plan: dict[str, Any], workspace: str, keys: list[tuple[str, int]] | None, agents: int) -> list[str]:
    if not _name(ROLE_NAME, workspace) or type(agents) is not int or not 1 <= agents <= MAX_SEATS:
        raise InvalidRequest("a rollout needs a workspace name and a valid seat count")
    prefix = ["baton.swarm.rollout", VERSION, workspace, plan["experiment"], plan["seed"]]

    def arm(*identity: str | int) -> str:
        bucket = int(_digest([*prefix, *identity]), 16) % 100
        return "B" if bucket < plan["percent"] else "A"

    if keys is None:
        if "eligible" in plan:
            raise InvalidRequest("an eligible list requires --assignments")
        return [arm("seat", number) for number in range(1, agents + 1)]
    names = _ids(keys, agents)
    eligible = set(plan.get("eligible", names))
    if not eligible <= names:
        raise InvalidRequest("the eligible list must name only assignments in this launch")
    return [arm("assignment", name, version) if name in eligible else "outside" for name, version in keys]


def _brief_digest(brief: Any) -> str:
    if isinstance(brief, str) and len(brief) <= MAX_BRIEF and brief.strip():
        try:
            return hashlib.sha256(brief.strip().encode()).hexdigest()
        except UnicodeEncodeError:
            pass
    raise InvalidRequest(f"a rollout brief needs 1 to {MAX_BRIEF} valid Unicode characters that are not blank")


def draw(
    spec: dict[str, Any], workspace: str, provider: str, model: str, keys: list[tuple[str, int]] | None, agents: int
) -> dict[str, Any]:
    """Preview the draw. Only a digest of the additional instructions goes in the plan."""
    return resolve(spec, workspace, provider, model, keys, agents)[0]


def resolve(
    spec: dict[str, Any], workspace: str, provider: str, model: str, keys: list[tuple[str, int]] | None, agents: int
) -> tuple[dict[str, Any], str | None]:
    """Keep the exact brief that was validated and hashed, independent of later edits to the caller's spec."""
    plan, brief = settings(spec, provider, model)
    return allocate(plan, workspace, keys, agents), brief


def settings(spec: dict[str, Any], provider: str, model: str) -> tuple[dict[str, Any], str | None]:
    """Validate the proposed workers and share without enrolling even one assignment."""
    required = {"experiment", "percent", "candidate"}
    if not isinstance(spec, dict) or not required <= spec.keys() <= required | {"seed", "eligible"}:
        raise InvalidRequest("a rollout needs experiment, percent, candidate and optionally seed and eligible")
    candidate = spec["candidate"]
    if not isinstance(candidate, dict) or not candidate.keys() <= {"provider", "model", "brief"}:
        raise InvalidRequest("a rollout candidate may only change provider, model or brief")
    baseline = {"provider": provider, "model": model}
    alternate = baseline | candidate
    brief = None
    if "brief" in alternate:
        brief = alternate.pop("brief")
        alternate["brief_digest"] = _brief_digest(brief)
    plan: dict[str, Any] = {
        "version": VERSION,
        "experiment": spec["experiment"],
        "percent": spec["percent"],
        "seed": spec["seed"] if "seed" in spec else secrets.randbits(63),
        "A": baseline,
        "B": alternate,
    }
    if not _settings(plan):
        raise InvalidRequest("a rollout needs a machine ID, integer percent (0-100), 63-bit seed and distinct workers")
    if "eligible" in spec:
        names = spec["eligible"]
        if not _eligible(names):
            raise InvalidRequest("eligible must be a nonempty list of distinct assignment IDs")
        plan["eligible"] = sorted(names)
    return plan, brief


def allocate(
    settings: dict[str, Any], workspace: str, keys: list[tuple[str, int]] | None, agents: int
) -> dict[str, Any]:
    """Seal the validated settings once the supervisor has resolved the eligible set."""
    plan = dict(settings)
    plan["arms"] = _allocate(plan, workspace, keys, agents)
    # Matching arm letters alone cannot prove identity, especially when B receives 0% or 100%.
    plan["scope"] = _digest([workspace, keys, agents])
    plan["digest"] = _digest(plan)
    return plan


def valid(value: Any) -> bool:
    """Check every stored field and the digest without the run's assignment lines."""
    fields = {"version", "experiment", "percent", "seed", "A", "B", "arms", "scope", "digest"}
    if not isinstance(value, dict) or not fields <= value.keys() <= fields | {"eligible"}:
        return False
    if type(value["version"]) is not int or value["version"] != VERSION:
        return False
    if not _settings(value) or not _name(_DIGEST, value["scope"]):
        return False
    arms = value["arms"]
    if not isinstance(arms, list) or not 1 <= len(arms) <= MAX_SEATS:
        return False
    possible = {0: ("A",), 100: ("B",)}.get(value["percent"], ("A", "B"))
    if "eligible" in value:
        names = value["eligible"]
        if not _eligible(names) or len(names) != len(arms) - arms.count("outside"):
            return False
        possible = (*possible, "outside")
    if not all(arm in possible for arm in arms):
        return False
    return value["digest"] == _digest({key: field for key, field in value.items() if key != "digest"})


def matches(plan: dict[str, Any], workspace: str, keys: list[tuple[str, int]] | None, agents: int) -> bool:
    """Replay the allocation against the workspace and ordered identities a run actually proves."""
    try:
        return (
            valid(plan)
            and plan["arms"] == _allocate(plan, workspace, keys, agents)
            and plan["scope"] == _digest([workspace, keys, agents])
        )
    except InvalidRequest:
        return False


def worker_arm(arm: str) -> str:
    """An assignment outside the experiment runs normally without contributing to A's measured outcomes."""
    return "A" if arm == "outside" else arm


def selected(plan: dict[str, Any], seat: int) -> dict[str, str]:
    """The effective settings to show for a one-based seat in a validated draw."""
    arm = plan["arms"][seat - 1]
    worker = plan[worker_arm(arm)]
    return {"arm": arm, "provider": worker["provider"], "model": worker["model"]}


def counts(seats: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    """Keep seats whose worker never started in the planned totals."""
    totals = {arm: {"planned": 0, "completed": 0} for arm in ("A", "B")}
    for seat in seats:
        if seat["arm"] == "outside":
            continue
        group = totals[seat["arm"]]
        group["planned"] += 1
        if seat.get("outcome") == "completed":
            group["completed"] += 1
    return totals
