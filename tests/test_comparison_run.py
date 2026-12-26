"""A start consumes its place before dispatch, including across process death and retries."""

import json
import multiprocessing
import stat
import tempfile
from copy import deepcopy
from threading import Event
from uuid import UUID

import pytest
from test_comparison_plan import Catalog, spec

from baton import datadir
from baton.swarm.comparison import launch, load, report


def request():
    data = spec()
    data["assignments"] = data["assignments"][:2]
    data["a"]["retries"] = 1
    data["budget"] = {"starts": 8, "concurrency": 1, "spend_micros": 28}
    return data


class Script(Catalog):
    def __init__(self, *replies):
        self.replies = iter(replies)
        self.calls = []
        self.roots = set()

    def run(self, worker, assignment, workdir):
        self.calls.append((deepcopy(worker), deepcopy(assignment)))
        self.roots.add((workdir, stat.S_IMODE(workdir.stat().st_mode)))
        (workdir / "scratch").touch(exist_ok=False)
        actual = deepcopy(worker)
        worker["tools"].clear()
        assignment["evidence"].append("private answer")
        reply = next(self.replies, {})
        if isinstance(reply, Exception):
            raise reply
        return {"status": "completed", "actual": actual, "answer": assignment["evidence"]} | reply


def test_retries_share_the_exact_start_and_spend_caps_and_receive_fresh_inputs(tmp_path):
    class Exhaust(Script):
        def run(self, worker, assignment, workdir):
            result = super().run(worker, assignment, workdir)
            return result | {"status": "error", "cost_micros": self.ceiling(result["actual"])}

    data, adapter, record = request(), Exhaust(), tmp_path / "private"
    plan, rows = launch(data, adapter, record)
    assert len(adapter.calls) == len(rows) == plan["max_starts"] == 8
    assert sum(row["cost_micros"] for row in rows) == 28
    assert len(adapter.roots) == 8
    assert all(mode == 0o700 and not root.exists() for root, mode in adapter.roots)
    assert stat.S_IMODE(record.stat().st_mode) == 0o700
    assert all(stat.S_IMODE(file.stat().st_mode) == 0o600 for file in record.iterdir())
    expected = {item["id"]: item for item in data["assignments"]}
    for i, ((worker, assignment), row) in enumerate(zip(adapter.calls, rows, strict=True)):
        seat = plan["order"][i // 2]
        assert row["attempt"] == (i % 2) + 1 and row["status"] == "error"
        assert worker == row["actual"] == plan["workers"][seat["arm"]]
        assert assignment == expected[seat["id"]] | {key: data[key] for key in ("role", "task", "output")}
    assert load(record) == launch(data, adapter, record, resume=True) == (plan, rows)
    assert len(adapter.calls) == 8


def test_claim_before_dispatch_spends_capacity_without_claiming_execution(tmp_path, monkeypatch):
    data = request() | {"mode": "split"}
    data["assignments"] = spec()["assignments"][:3]
    adapter = Script()
    record = tmp_path / "claims"
    save = datadir.replace_file

    def stop_after_second_claim(directory, name, raw):
        result = save(directory, name, raw)
        if name == "count.json":
            counter = json.loads(raw)["value"]
            if counter["count"] == 2 and counter["pending"] is not None:
                raise InterruptedError
        return result

    with monkeypatch.context() as patch:
        patch.setattr(datadir, "replace_file", stop_after_second_claim)
        with pytest.raises(ValueError):
            launch(data, adapter, record)

    plan, rows = load(record)
    assert len(adapter.calls) == 1
    assert [row["client_started"] for row in rows] == [True, None]
    view = report(plan, rows)
    totals = {
        k: sum(arm[k] for arm in view["arms"].values())
        for k in ("assigned", "claimed", "confirmed_started", "may_have_started", "missing")
    }
    assert totals == {"assigned": 3, "claimed": 2, "confirmed_started": 1, "may_have_started": 1, "missing": 1}
    assert view["resumable_seats"] == 1
    resumed, final = launch(data, adapter, record, resume=True)
    assert resumed == plan and len(final) == 3 and final[:2] == rows
    assert [assignment["id"] for _, assignment in adapter.calls] == [plan["order"][i]["id"] for i in (0, 2)]


def _hold_second_worker(record, started):
    tempfile.tempdir = str(record.parent)

    class Hold(Script):
        def run(self, worker, assignment, workdir):
            if self.calls:
                started.set()
                Event().wait(60)
            return super().run(worker, assignment, workdir)

    launch(request(), Hold(), record)


def test_killed_writer_leaves_a_readable_claim_and_resume_skips_both_previous_starts(tmp_path):
    record, data, adapter = tmp_path / "record", request(), Script()
    context = multiprocessing.get_context("spawn")
    started = context.Event()
    writer = context.Process(target=_hold_second_worker, args=(record, started))
    writer.start()
    try:
        assert started.wait(15)
        plan, rows = load(record)
        assert [row["status"] for row in rows] == ["completed", "uncertain"]
        assert rows[1]["actual"] is None and rows[1]["latency_ms"] is None
        assert rows[1]["halt_reason"] is None
        with pytest.raises(ValueError):
            launch(data, adapter, record, resume=True)
    finally:
        writer.kill()
        writer.join(5)
    assert not writer.is_alive()
    with pytest.raises(ValueError, match="changed"):
        launch(data | {"seed": 99}, adapter, record, resume=True)
    adapter.revision = "catalog-2"
    with pytest.raises(ValueError, match="changed"):
        launch(data, adapter, record, resume=True)
    assert adapter.calls == [] and load(record) == (plan, rows)
    adapter.revision = Catalog.revision
    count = record / "count.json"
    before = count.read_bytes()
    resumed, complete = launch(data, adapter, record, resume=True)
    assert resumed == plan and complete[:2] == rows
    assert all(row["run_id"] == plan["run_id"] and row["plan_id"] == plan["id"] for row in complete)
    assert len(adapter.calls) == 2 and len(complete) == 4
    assert [(row["id"], row["arm"]) for row in complete] == [(seat["id"], seat["arm"]) for seat in plan["order"]]
    count.write_bytes(before)  # Restoring an older, intact counter must never replay newer receipts.
    with pytest.raises(ValueError):
        load(record)
    with pytest.raises(ValueError):
        launch(data, adapter, record, resume=True)
    assert len(adapter.calls) == 2


def test_saved_answer_survives_interruption_before_clearing_its_claim(tmp_path, monkeypatch):
    data, adapter, record = request(), Script(), tmp_path / "record"
    save = datadir.replace_file

    def interrupt_after_first_receipt(directory, name, content):
        result = save(directory, name, content)
        if name == "attempt-1.json":
            raise InterruptedError
        return result

    with monkeypatch.context() as patch:
        patch.setattr(datadir, "replace_file", interrupt_after_first_receipt)
        with pytest.raises(ValueError):
            launch(data, adapter, record)
    plan, rows = load(record)
    assert len(rows) == 1 and rows[0]["status"] == "completed"
    resumed, complete = launch(data, adapter, record, resume=True)
    assert resumed == plan and complete[:1] == rows and len(adapter.calls) == 4


def test_only_explicit_error_retries_and_invalid_telemetry_stays_unknown(tmp_path):
    adapter = Script(
        {"status": "timeout", "client_started": True},
        {"status": "uncertain", "client_started": False},
        RuntimeError("private client detail"),
        {"status": "error"},
        {"input_tokens": 2, "cached_input_tokens": 3, "output_tokens": -1, "cost_micros": True},
    )
    data, record = request(), tmp_path / "record"
    plan, rows = launch(data, adapter, record)
    assert [row["status"] for row in rows] == ["timeout", "uncertain", "uncertain", "error", "completed"]
    assert [row["attempt"] for row in rows] == [1, 1, 1, 1, 2]
    arms = report(plan, rows)["arms"].values()
    assert sum(a["confirmed_started"] for a in arms) == 2
    assert sum(a["never_started"] for a in arms) == sum(a["may_have_started"] for a in arms) == 1
    assert all(row["halt_reason"] is None for row in rows)
    assert rows[-1]["input_tokens"] == 2
    assert all(rows[-1][key] is None for key in ("cached_input_tokens", "output_tokens", "cost_micros"))
    assert not any(b"private client detail" in file.read_bytes() for file in record.iterdir())
    assert launch(data, adapter, record, resume=True) == (plan, rows)
    assert len(adapter.calls) == 5


@pytest.mark.parametrize("reason", ["worker_drift", "over_ceiling", "invalid_receipt"])
def test_invalid_worker_receipt_halts_even_after_resume(tmp_path, reason):
    class Broken(Script):
        def run(self, worker, assignment, workdir):
            reply = super().run(worker, assignment, workdir)
            if reason == "worker_drift":
                reply["actual"]["revision"] = "different"
            elif reason == "over_ceiling":
                reply.update(cost_micros=6, output_tokens="invalid")
            else:
                del reply["actual"]
            return reply

    data, adapter, record = request(), Broken(), tmp_path / "record"
    plan, rows = launch(data, adapter, record)
    assert len(rows) == 1 and rows[0]["status"] == "uncertain"
    assert rows[0]["halt_reason"] == reason
    if reason == "worker_drift":
        assert rows[0]["actual"]["revision"] == "different"
    if reason == "over_ceiling":
        assert rows[0]["cost_micros"] == 6
    assert load(record) == launch(data, adapter, record, resume=True) == (plan, rows)
    assert len(adapter.calls) == 1


def test_identical_plans_get_distinct_runs_and_refuse_transposed_receipts(tmp_path):
    data, adapter = request(), Script()
    first, other = tmp_path / "first", tmp_path / "other"
    plan, rows = launch(data, adapter, first)
    second, _ = launch(data, adapter, other)
    assert plan["id"] == second["id"] and plan["run_id"] != second["run_id"]
    for run in (plan, second):
        identifier = UUID(run["run_id"])
        assert identifier.version == 4 and identifier.hex == run["run_id"]
    for name in ("plan.json", "count.json", "attempt-1.json"):
        original = (first / name).read_bytes()
        (first / name).write_bytes((other / name).read_bytes())
        with pytest.raises(ValueError):
            load(first)
        with pytest.raises(ValueError):
            launch(data, adapter, first, resume=True)
        (first / name).write_bytes(original)
    assert launch(data, adapter, first, resume=True) == (plan, rows)
    assert len(adapter.calls) == 8


def test_damaged_record_cannot_be_reused_or_reported(tmp_path):
    data, adapter, record = request(), Script(), tmp_path / "record"
    launch(data, adapter, record)
    with pytest.raises(ValueError):
        launch(data, adapter, record)
    (record / "attempt-4.json").unlink()
    with pytest.raises(ValueError):
        load(record)
    with pytest.raises(ValueError):
        launch(data, adapter, record, resume=True)
    assert len(adapter.calls) == 4
