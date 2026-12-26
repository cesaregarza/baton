"""A comparison can count every start while scoring only independently verified answers."""

import json
from types import SimpleNamespace

import pytest

from baton.swarm.comparison import prepare, report


def _plan(*ids, mode="paired"):
    catalog = SimpleNamespace(
        revision="v1",
        preflight=lambda task: None,
        resolve=lambda worker: worker,
        ceiling=lambda worker: 10,
        run=pytest.fail,
    )
    spec = {
        "role": "checker",
        "mode": mode,
        "seed": 13,
        "task": "t1",
        "output": "o1",
        "rubric": "r1",
        "budget": {"starts": 4 * len(ids), "concurrency": 1, "spend_micros": 40 * len(ids)},
        "assignments": [{"id": key, "evidence": "private-source"} for key in ids],
        "a": {
            "provider": "fake",
            "model": "m1",
            "prompt": "p1",
            "harness": "h1",
            "revision": "v1",
            "tools": [],
            "effort": "low",
            "context": "full",
            "retries": 1,
        },
        "b": {"model": "m2"},
    }
    return prepare(spec, catalog) | {"run_id": "a" * 32}


def _attempt(plan, key, arm, choice=None, *, status="completed", number=1):
    return {
        "id": key,
        "plan_id": plan["id"],
        "run_id": plan["run_id"],
        "arm": arm,
        "attempt": number,
        "status": status,
        "actual": plan["workers"][arm],
        "answer": {"private-choice": choice},
        "latency_ms": 7,
        "input_tokens": 6,
        "cached_input_tokens": 2,
        "output_tokens": 3,
        "cost_micros": 10 if arm == "A" else 8,
    }


def test_cheaper_worker_can_cost_more_per_verified_success():
    plan = _plan("allow", "deny")
    attempts = [
        _attempt(plan, "allow", "A", status="error"),
        _attempt(plan, "allow", "A", True, number=2),
        _attempt(plan, "deny", "A", False),
        _attempt(plan, "allow", "B", True),
        _attempt(plan, "deny", "B", True),
    ]
    before = json.dumps(attempts)

    def score(key, answer):
        approved = answer.pop("private-choice")
        assert not answer
        return "correct" if approved == (key == "allow") else "false_approval"

    view = report(plan, attempts, score)
    assert json.dumps(attempts) == before
    assert "private-" not in json.dumps(view)
    a, b = view["arms"]["A"], view["arms"]["B"]
    assert a["attempts"] == 3 and a["errors"] == a["retries"] == 1
    assert a["completed"] == a["correct"] == 2
    assert a["input_tokens"] == 18 and a["cached_input_tokens"] == 6 and a["output_tokens"] == 9
    assert a["latency_ms"] == 21 and a["mean_latency_ms"] == 7
    assert b["correct"] == b["false_approval"] == 1
    assert a["cost_micros"] == 30 and b["cost_micros"] == 16
    assert a["cost_per_correct_micros"] == 15 and b["cost_per_correct_micros"] == 16
    assert view["delta"]["cost_per_correct_micros"] == view["delta"]["false_approval"] == 1
    assert view["complete_pairs"] == 2
    assert view["disagreements"] == [
        {
            "id": "deny",
            "A": {"status": "completed", "verdict": "correct"},
            "B": {"status": "completed", "verdict": "false_approval"},
            "answers_differ": True,
            "verdicts_differ": True,
        }
    ]

    unscored = report(plan, attempts)
    assert not unscored["scored"] and unscored["arms"]["A"]["correct"] is None
    assert unscored["arms"]["B"]["cost_per_correct_micros"] is None
    assert unscored["disagreements"][0]["verdicts_differ"] is None


def test_missing_measurements_and_unfinished_pairs_do_not_earn_credit():
    plan = _plan("known", "abstain", "unstarted", "stalled")
    attempts = [
        _attempt(plan, "known", "A", status="error") | {"cost_micros": None},
        _attempt(plan, "known", "A", True, number=2),
        _attempt(plan, "known", "B", False),
        _attempt(plan, "abstain", "A"),
        _attempt(plan, "abstain", "B"),
        _attempt(plan, "stalled", "A", status="timeout"),
        _attempt(plan, "stalled", "B", status="uncertain") | {"actual": None, "latency_ms": None},
    ]

    def score(key, answer):
        if key == "known":
            return "correct" if answer["private-choice"] else "miss"
        assert key == "abstain"
        return "unknown"

    view = report(plan, attempts, score)
    a, b = view["arms"]["A"], view["arms"]["B"]
    assert a["cost_micros"] is view["delta"]["cost_micros"] is None
    assert view["missing_telemetry"]["A"]["cost_micros"] == 1
    assert a["correct"] == 1 and b["correct"] == 0 and b["miss"] == 1
    assert a["cost_per_correct_micros"] is b["cost_per_correct_micros"] is None
    assert a["unknown"] == b["unknown"] == 1
    assert a["timeouts"] == b["uncertain"] == 1
    assert a["missing"] == b["missing"] == 1
    assert b["latency_ms"] is b["mean_latency_ms"] is None
    assert set(view["incomplete_pairs"]) == {"unstarted", "stalled"}


def test_split_has_no_pairs_and_reports_unstarted_seats():
    plan = _plan("one", "two", mode="split")
    first, second = plan["order"]
    attempts = [_attempt(plan, first["id"], first["arm"])]
    view = report(plan, attempts, lambda key, answer: "no_evidence")
    assert view["arms"][first["arm"]]["no_evidence"] == 1
    assert view["incomplete"] == [{"id": second["id"], second["arm"]: {"status": "missing", "verdict": None}}]
    assert view["incomplete_pairs"] is view["complete_pairs"] is None
    assert view["disagreements"] == []


def test_refuse_private_grader_text_or_unverified_success():
    plan = _plan("one")
    attempt = _attempt(plan, "one", "A")
    with pytest.raises(ValueError, match="verdict") as error:
        report(plan, [attempt], lambda key, answer: "private-label")
    assert "private-label" not in str(error.value)
    with pytest.raises(ValueError, match="attempt"):
        report(plan, [attempt, attempt])
    with pytest.raises(ValueError, match="worker"):
        report(plan, [attempt | {"actual": plan["workers"]["B"]}])
    for change in ({"run_id": "f" * 32}, {"plan_id": "e" * 64}):
        with pytest.raises(ValueError, match="another comparison"):
            report(plan, [attempt | change])
    stopped = attempt | {"status": "uncertain", "halt_reason": "worker_drift"}
    assert report(plan, [stopped])["halt_reason"] == "worker_drift"
    assert report(plan, [stopped])["resumable_seats"] == 0
    assert report(plan, [stopped | {"halt_reason": None}])["resumable_seats"] == 1
