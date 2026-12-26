"""Operator commands for the offline comparison record. No dynamic imports from input."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from baton.errors import InvalidRequest
from baton.swarm import assignments, comparison, receipts
from baton.swarm.comparison import scripted


def _object(path: str, option: str) -> dict[str, Any]:
    raw = assignments.read_file(path, option)
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=receipts.unique_keys)
    if not isinstance(value, dict):
        raise ValueError("expected one object")
    return value


def read_report(record: str | Path, reference: str | Path | None) -> dict[str, Any]:
    """Use the same read-only path and pinned scoring key for the CLI and dashboard."""
    try:
        key = _object(str(reference), "--reference") if reference is not None else None
        plan, attempts = comparison.load(Path(record))
        score = scripted.scorer(plan, key) if key is not None else None
        view = comparison.report(plan, attempts, score=score)
        if score is not None:
            view["normalization_only"] = scripted.baseline(plan, score)
        return view
    except (ValueError, OSError, OverflowError, RecursionError):
        raise InvalidRequest("comparison refused. Check the private record and its pinned reference.") from None


def execute(args: argparse.Namespace) -> dict[str, Any]:
    if args.operation == "report":
        return read_report(args.record, args.reference)
    try:
        key = _object(args.reference, "--reference") if args.reference is not None else None
        spec = _object(args.spec, "--spec")
        adapter = scripted.Scripted(scripted.fingerprint(key) if key is not None else None)
        plan = comparison.prepare(spec, adapter)
        # Measure the fixed inputs before dispatch. Neither a worker nor the runner receives the key.
        control = {} if key is None else {"normalization_only": scripted.baseline(plan, scripted.scorer(plan, key))}
        if args.operation == "preview":
            return comparison.preview(plan) | control
        plan, attempts = comparison.launch(spec, adapter, Path(args.record), resume=args.operation == "resume")
        return comparison.report(plan, attempts) | control
    except (ValueError, OSError, OverflowError, RecursionError):
        raise InvalidRequest(
            "comparison refused. Check the input, supported revisions, shared limits and private record. "
            "Use report to inspect an interrupted launch before resuming."
        ) from None
