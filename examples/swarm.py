"""Rebuild the public dashboard demo from synthetic launcher receipts and a scripted comparison."""

import json
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from baton.cli.comparison import read_report
from baton.swarm import comparison, dashboard, receipts, rollout
from baton.swarm.comparison import scripted

INPUTS = Path(__file__).resolve().parents[1] / "integrations" / "swarm-comparison"


def record_turns(record: Path) -> None:
    """Simulate a stopped launcher with one unconfirmed start and one untouched seat."""
    spec = {"experiment": "labels", "percent": 50, "seed": 42, "candidate": {"model": "whole-label"}}
    draw = rollout.draw(spec, "catalog", "scripted", "first-word", None, 12)
    run = "ba700001"
    writer = receipts.create(
        record, run=run, workspace="catalog", provider="mixed", model="mixed", agents=12, rollout=draw
    )
    with closing(writer):
        prompts = [receipts.prompt_digest(f"Check a label with {arm}") for arm in draw["arms"]]
        writer.assign("Check the catalog", prompts)
        for seat in range(1, 12):
            writer.admit(seat)
            if not writer.identity(seat, f"swarm-{run}-{seat}", "abcd") or not writer.start(seat, prompts[seat - 1]):
                raise RuntimeError("Could not record the synthetic start.")
            if seat == 11:
                break  # The last start marker has no matching outcome.
            result = {"outcome": "completed"}
            if seat == 4:
                result = {"outcome": "failed", "reason": "client_exit_status"}
            elif seat == 9:
                result = {"outcome": "timed_out"}
            writer.settle(seat, killed=seat == 9)
            if not writer.outcome(seat, result):
                raise RuntimeError("Could not record the synthetic outcome.")


def sample() -> dict:
    with TemporaryDirectory() as home:
        run, trial = Path(home).resolve() / "run", Path(home).resolve() / "comparison"
        record_turns(run)
        spec = json.loads((INPUTS / "paired.json").read_text())
        key = INPUTS / "reference.json"
        adapter = scripted.Scripted(scripted.fingerprint(json.loads(key.read_text())))
        comparison.launch(spec, adapter, trial)
        report = read_report(trial, key)
        report["run_id"] = None  # The launch UUID is random and the temporary record will be gone.
        return dashboard.snapshot(run, report) | {"demo": True}


if __name__ == "__main__":
    print(json.dumps(sample(), indent=2))
