"""Preflight both workers against one frozen task and one shared budget."""

import json
from typing import Any

import pytest

from baton.swarm.comparison import prepare, preview


class Catalog:
    revision = "catalog-1"

    def preflight(self, task):
        return None

    def resolve(self, settings):
        if settings["revision"] != "r1" or settings["model"] not in ("small", "large"):
            raise ValueError("private catalog detail")
        if settings["effort"] == "default":
            settings["effort"] = "low" if settings["model"] == "small" else "high"
        return settings

    def ceiling(self, settings):
        return 2 if settings["model"] == "small" else 5


def spec() -> dict[str, Any]:
    return {
        "role": "checker",
        "task": "task-1",
        "output": "result-2",
        "rubric": "rubric-1",
        "mode": "paired",
        "seed": 42,
        "assignments": [{"id": f"row-{n}", "evidence": ["private input", n]} for n in range(10)],
        "a": {
            "provider": "fake",
            "model": "small",
            "prompt": "prompt-1",
            "harness": "plain",
            "revision": "r1",
            "tools": ["read"],
            "effort": "default",
            "context": "full",
            "retries": 0,
        },
        "b": {"model": "large", "retries": 1},
        "budget": {"starts": 30, "concurrency": 2, "spend_micros": 120},
    }


def test_resolve_inherited_defaults_independently_and_pin_the_private_input():
    request = spec()
    plan = prepare(request, Catalog())
    assert plan["requested"]["B"] == request["a"] | request["b"]
    assert plan["requested"]["A"]["effort"] == plan["requested"]["B"]["effort"] == "default"
    summary = preview(plan)
    assert summary["changes"] == {
        "model": {"A": "small", "B": "large"},
        "effort": {"A": "low", "B": "high"},
        "retries": {"A": 0, "B": 1},
    }
    assert summary["defaults"] == {"effort": {"A": "low", "B": "high"}}
    assert summary["attribution"] == "worker_configuration"
    assert summary["budget"] == request["budget"]
    assert summary["effective_concurrency"] == 1
    assert summary["max_spend_micros"] == 120
    assert "private input" not in json.dumps(summary) and "assignments" not in summary

    request["assignments"][0]["evidence"].append("later input")
    assert plan["assignments"][0]["evidence"] == ["private input", 0]
    assert prepare(request, Catalog())["id"] != plan["id"]
    plan["changes"]["model"]["A"] = "private text"
    with pytest.raises(ValueError):
        preview(plan)


@pytest.mark.parametrize(("mode", "seats", "starts", "spend"), [("paired", 10, 30, 120), ("split", 5, 15, 60)])
def test_allocation_and_exact_retry_budget_across_both_arms(mode, seats, starts, spend):
    request = spec() | {"mode": mode}
    request["budget"].update(starts=starts, spend_micros=spend)
    plan = prepare(request, Catalog())
    assert prepare(request, Catalog()) == plan
    assert prepare(request | {"seed": 43}, Catalog())["order"] != plan["order"]
    summary = preview(plan)
    assert summary["counts"] == {"A": seats, "B": seats}
    assert summary["max_starts"] == starts
    assert summary["max_spend_micros"] == spend
    ids = {item["id"] for item in request["assignments"]}
    a, b = ({seat["id"] for seat in plan["order"] if seat["arm"] == arm} for arm in ("A", "B"))
    assert a | b == ids
    assert a & b == (ids if mode == "paired" else set())
    for key in ("starts", "spend_micros"):
        budget = request["budget"]
        with pytest.raises(ValueError, match="budget"):
            prepare(request | {"budget": budget | {key: budget[key] - 1}}, Catalog())


def test_missing_ceiling_requires_unbounded_spend():
    class Unpriced(Catalog):
        def ceiling(self, settings):
            return None if settings["model"] == "large" else 2

    request = spec()
    with pytest.raises(ValueError, match="ceiling"):
        prepare(request, Unpriced())
    request["budget"]["spend_micros"] = None
    plan = prepare(request, Unpriced())
    assert plan["ceilings"] == {"A": 2, "B": None}
    assert preview(plan)["max_spend_micros"] is None


def test_unavailable_versions_substitutions_and_unsafe_fields_are_refused_without_echo():
    class Substitute(Catalog):
        def resolve(self, settings):
            settings["model"] = "small"
            return super().resolve(settings)

    request = spec()
    with pytest.raises(ValueError, match="explicit"):
        prepare(request, Substitute())
    for patch in (
        {"b": {"model": "missing"}},
        {"b": {"revision": "missing"}},
        {"b": {"prompt": "private prompt text"}},
        {"b": {"retries": True}},
        {"b": {"budget": request["budget"]}},
        {"permissions": ["write"]},
        {"seed": True},
        {"budget": request["budget"] | {"concurrency": 0}},
        {"assignments": request["assignments"] * 2},
        {"assignments": [{"id": "item", "evidence": float("nan")}]},
    ):
        with pytest.raises(ValueError) as error:
            prepare(request | patch, Catalog())
        assert "private" not in str(error.value)
