"""A start consumes its place before dispatch, including across process death and retries."""

import multiprocessing
import stat
import tempfile
from copy import deepcopy
from threading import Event

import pytest
from test_comparison_plan import Catalog, spec

from baton.swarm.comparison import launch, load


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
    assert len(adapter.calls) == 2 and len(complete) == 4
    assert [(row["id"], row["arm"]) for row in complete] == [(seat["id"], seat["arm"]) for seat in plan["order"]]
    count.write_bytes(before)  # Restoring an older, intact counter must never replay newer receipts.
    assert launch(data, adapter, record, resume=True) == (plan, complete)
    assert len(adapter.calls) == 2


def test_only_explicit_error_retries_and_invalid_telemetry_stays_unknown(tmp_path):
    adapter = Script(
        {"status": "timeout"},
        {"status": "uncertain"},
        RuntimeError("private client detail"),
        {"status": "error"},
        {"input_tokens": 2, "cached_input_tokens": 3, "output_tokens": -1, "cost_micros": True},
    )
    data, record = request(), tmp_path / "record"
    plan, rows = launch(data, adapter, record)
    assert [row["status"] for row in rows] == ["timeout", "uncertain", "uncertain", "error", "completed"]
    assert [row["attempt"] for row in rows] == [1, 1, 1, 1, 2]
    assert rows[-1]["input_tokens"] == 2
    assert all(rows[-1][key] is None for key in ("cached_input_tokens", "output_tokens", "cost_micros"))
    assert not any(b"private client detail" in file.read_bytes() for file in record.iterdir())
    assert launch(data, adapter, record, resume=True) == (plan, rows)
    assert len(adapter.calls) == 5


@pytest.mark.parametrize("problem", ["drift", "overspend", "malformed"])
def test_invalid_worker_receipt_halts_even_after_resume(tmp_path, problem):
    class Broken(Script):
        def run(self, worker, assignment, workdir):
            reply = super().run(worker, assignment, workdir)
            if problem == "drift":
                reply["actual"]["revision"] = "different"
            elif problem == "overspend":
                reply.update(cost_micros=6, output_tokens="invalid")
            else:
                del reply["actual"]
            return reply

    data, adapter, record = request(), Broken(), tmp_path / "record"
    plan, rows = launch(data, adapter, record)
    assert len(rows) == 1 and rows[0]["status"] == "uncertain"
    if problem == "drift":
        assert rows[0]["actual"]["revision"] == "different"
    if problem == "overspend":
        assert rows[0]["cost_micros"] == 6
    assert launch(data, adapter, record, resume=True) == (plan, rows)
    assert len(adapter.calls) == 1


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
