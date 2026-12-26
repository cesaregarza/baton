"""The versioned native swarm draw, independent of providers, records and launch timing."""

import hashlib
import json

import pytest

from baton.errors import InvalidRequest
from baton.swarm import rollout

SPEC = {"experiment": "checks.v1", "percent": 35, "seed": 7, "candidate": {"model": "new"}}


def test_v1_draw_follows_work_across_reordering_subsets_and_worker_changes():
    keys = [(str(n), 2) for n in range(1, 33)]
    plan = rollout.draw(SPEC, "north", "demo", "old", keys, 32)
    assert rollout.matches(plan, "north", keys, 32)

    # A v1 record must replay across releases. Spell the bucket inputs independently of the writer.
    def bucket(identity):
        encoded = f'["baton.swarm.rollout",1,"north","checks.v1",7,{identity}]'.encode()
        return int.from_bytes(hashlib.sha256(encoded).digest()) % 100

    assigned = [bucket(f'"assignment","{name}",2') for name, _ in keys]
    assert plan["arms"] == ["B" if n < 35 else "A" for n in assigned]
    changed = SPEC | {"candidate": {"provider": "other"}}
    subset = rollout.draw(changed, "north", "demo", "old", keys[::-2], 16)
    assert subset["arms"] == plan["arms"][::-2]
    assert subset["B"] == {"model": "old", "provider": "other"}
    more = rollout.draw(SPEC | {"percent": 80}, "north", "demo", "old", keys, 32)
    assert more["arms"] == ["B" if n < 80 else "A" for n in assigned]
    seats = rollout.draw(SPEC, "north", "demo", "old", None, 32)
    assert seats["arms"] == ["B" if bucket(f'"seat",{name}') < 35 else "A" for name, _ in keys]
    assert rollout.draw(SPEC, "north", "demo", "old", None, 4)["arms"] == seats["arms"][:4]


def test_replay_the_generated_seed_with_only_the_brief_digest_saved(monkeypatch):
    seeds = iter([2**63 - 1])
    monkeypatch.setattr(rollout.secrets, "randbits", lambda bits: next(seeds))
    spec = {"experiment": "brief", "percent": 100, "candidate": {"brief": "  private words\n"}}
    plan = rollout.draw(spec, "north", "demo", "old", None, 3)
    assert plan["seed"] == 2**63 - 1
    assert plan == rollout.draw(spec | {"seed": plan["seed"]}, "north", "demo", "old", None, 3)
    assert plan["B"] == plan["A"] | {"brief_digest": hashlib.sha256(b"private words").hexdigest()}
    assert "private words" not in json.dumps(plan)
    assert rollout.matches(json.loads(json.dumps(plan)), "north", None, 3)
    chosen = rollout.selected(plan, 1)
    assert chosen == {"arm": "B", "provider": "demo", "model": "old"}
    seats = [chosen | {"outcome": outcome} for outcome in ("completed", "not_started", None)]
    assert rollout.counts(seats) == {"A": {"planned": 0, "completed": 0}, "B": {"planned": 3, "completed": 1}}
    off = rollout.draw(spec | {"seed": 0, "percent": 0}, "north", "demo", "old", None, 100)
    assert off["arms"] == ["A"] * 100 and rollout.valid(off)


@pytest.mark.parametrize("percent", [0, 100])
def test_identical_arms_cannot_move_to_another_workspace_or_set_of_tasks(percent):
    keys = [("one", 1), ("two", 2)]
    plan = rollout.draw(SPEC | {"percent": percent}, "north", "demo", "old", keys, 2)
    assert rollout.matches(plan, "north", keys, 2)
    assert not rollout.matches(plan, "south", keys, 2)
    assert not rollout.matches(plan, "north", keys[::-1], 2)
    assert not rollout.matches(plan, "north", [("one", 2), ("two", 2)], 2)
    assert not rollout.matches(plan, "north", None, 2)


def test_a_ten_percent_draw_only_includes_explicitly_eligible_assignments():
    keys = [(f"check-{n}", 1) for n in range(100)]
    allowed = [key for key, _ in keys[::2]]
    spec = SPEC | {"percent": 10, "eligible": allowed}
    plan = rollout.draw(spec, "north", "demo", "old", keys, 100)
    assert rollout.matches(plan, "north", keys, 100)
    reference = rollout.draw(SPEC | {"percent": 10}, "north", "demo", "old", keys[::2], 50)
    assert plan["arms"][::2] == reference["arms"]
    assert plan["arms"][1::2] == ["outside"] * 50
    assert not rollout.valid(plan | {"eligible": [key for key, _ in keys[1::2]]})
    with pytest.raises(InvalidRequest):
        rollout.draw(spec, "north", "demo", "old", None, 100)
    for names in (None, [], [[]], [allowed[0]] * 2, ["absent"], "private"):
        with pytest.raises(InvalidRequest):
            rollout.draw(spec | {"eligible": names}, "north", "demo", "old", keys, 100)


def test_invalid_rollout_refuses_without_echoing_the_spec_or_brief():
    bad = [
        None,
        {"experiment": "private"},
        SPEC | {"path": "private"},
        SPEC | {"experiment": "/private"},
        *(SPEC | {"percent": p} for p in (True, 0.5, -1, 101, float("nan"), {})),
        *(SPEC | {"seed": seed} for seed in (False, None, -1, 2**63)),
    ]
    for candidate in (
        [],
        {},
        {"model": "old"},
        {"provider": "BAD-private"},
        {"model": "/private"},
        {"brief_digest": "a" * 64},
        {"prompt": "private"},
        {"brief": ["private"]},
        {"brief": "  "},
        {"brief": "private\ud800"},
        {"brief": "x" * 20_001},
    ):
        bad.append(SPEC | {"candidate": candidate})
    for spec in bad:
        with pytest.raises(InvalidRequest) as error:
            rollout.draw(spec, "north", "demo", "old", None, 2)
        assert "private" not in str(error.value)


def test_record_requires_valid_fields_a_seal_and_the_actual_allocation():
    keys = [("one", 1), ("two", 2)]
    plan = rollout.draw(SPEC, "north", "demo", "old", keys, 2)
    assert not rollout.valid(plan | {"digest": "0" * 64})

    def sealed(**changes):
        body = {k: v for k, v in plan.items() if k != "digest"} | changes
        content = json.dumps(body, separators=(",", ":"), sort_keys=True).encode()
        return body | {"digest": hashlib.sha256(content).hexdigest()}

    for invalid in (
        None,
        {},
        sealed(version=True),
        sealed(scope="malformed"),
        sealed(percent=False),
        sealed(seed=1.0),
        sealed(experiment="bad id"),
        sealed(A={"provider": [], "model": "old"}),
        sealed(B=plan["A"]),
        sealed(B=plan["B"] | {"brief": "private"}),
        sealed(B=plan["B"] | {"brief_digest": "private"}),
        sealed(arms=[{}]),
        sealed(arms=["A"] * 101),
        sealed(percent=0, arms=["B"]),
        sealed(extra="private"),
    ):
        assert not rollout.valid(invalid)
    flipped = sealed(arms=["A" if arm == "B" else "B" for arm in plan["arms"]])
    assert rollout.valid(flipped)
    assert not rollout.matches(flipped, "north", keys, 2)
    assert not rollout.matches(plan, "north", keys, 1)
    assert not rollout.matches(plan, "north", [("one", 1), ("one", 2)], 2)
    assert not rollout.matches(plan, "north", [("one", True), ("two", 2)], 2)
