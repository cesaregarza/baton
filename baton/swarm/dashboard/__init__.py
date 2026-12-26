"""Read-only views of two independent records. No host, raw log parsing, launch or recovery."""

import json
from collections import Counter
from importlib.resources import files
from pathlib import Path
from typing import Any

from baton.swarm import receipts

type Report = dict[str, Any]

# Both the browser and the JSON endpoint get only these fields. In particular, keep aliases,
# binding codes, prompts, individual sends, evidence, answers and the grading key out of this view.
_SEAT = ("seat", "arm", "state", "outcome", "reason", "send_log")
_ARM = (
    "assigned",
    "attempts",
    "completed",
    "retries",
    "errors",
    "timeouts",
    "uncertain",
    "missing",
    "correct",
    "false_approval",
    "miss",
    "wrong",
    "no_evidence",
    "unknown",
    "cost_micros",
)


def _record(path: str | Path) -> Report:
    saved = receipts.summary(path)
    seats = [
        {key: seat[key] for key in _SEAT if key in seat} | {"unknown_sends": seat["sends"]["unknown"]}
        for seat in saved["seats"]
    ]
    outcomes = Counter(seat["outcome"] for seat in seats)
    return {
        "run": {key: saved["run"][key] for key in ("id", "workspace", "state", "agents", "damaged_records")},
        "states": saved["states"],
        "outcomes": {key: outcomes[key] for key in receipts.OUTCOMES},
        "arm_counts": saved.get("arm_counts"),
        "seats": seats,
    }


def _comparison(report: Report) -> Report:
    fields = (
        "run_id",
        "mode",
        "attribution",
        "reference_pinned",
        "scored",
        "complete_pairs",
        "halt_reason",
        "resumable_seats",
    )
    view = {key: report[key] for key in fields}
    view["arms"] = {name: {key: arm[key] for key in _ARM} for name, arm in report["arms"].items()}
    view["disagreements"] = sorted(row["id"] for row in report["disagreements"])
    view["incomplete"] = sorted(row["id"] for row in report["incomplete"])
    baseline = report.get("normalization_only")
    view["normalization_only"] = {key: baseline[key] for key in _ARM if key in baseline} if baseline else None
    return view


def snapshot(record: str | Path | None, comparison: Report | None) -> Report:
    """A launch measures turn outcomes. A separate comparison may also have quality scores."""
    return {
        "schema": "swarm-dashboard/v1",
        "demo": False,
        "record": _record(record) if record is not None else None,
        "comparison": _comparison(comparison) if comparison is not None else None,
    }


def demo() -> Report:
    """A frozen synthetic snapshot, reproducible with examples/swarm.py even without a provider."""
    return json.loads(files(__package__).joinpath("demo.json").read_bytes())
