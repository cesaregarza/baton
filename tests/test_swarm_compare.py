"""Run the public offline example through the same CLI as a consumer."""

import json
from pathlib import Path

import pytest

from baton.cli import main
from baton.swarm import comparison

EXAMPLE = Path(__file__).resolve().parents[1] / "integrations" / "swarm-comparison"
SPEC = EXAMPLE / "paired.json"
REFERENCE = EXAMPLE / "reference.json"


def _command(capsys, *args, code=0):
    assert main(["swarm", "compare", *map(str, args)]) == code
    out = capsys.readouterr().out
    assert "Blue Ridge" not in out
    return json.loads(out)


def test_offline_comparison_is_local_and_grades_only_the_pinned_evidence(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("BATON_HOST", "https://unreachable.invalid")
    monkeypatch.setenv("BATON_TOKEN_COMMAND", "not-a-command")
    record = tmp_path / "sample"
    spec = ["--spec", SPEC]
    saved = ["--record", record]
    preview = _command(capsys, "preview", *spec)
    assert not record.exists()
    assert preview["counts"] == {"A": 10, "B": 10}
    assert preview["max_starts"] == 20
    assert preview["attribution"] == "model"
    assert preview["budget"]["spend_micros"] == 40
    unscored = _command(capsys, "launch", *spec, *saved)
    assert unscored["id"] == preview["id"]
    assert not unscored["scored"] and unscored["arms"]["B"]["correct"] is None
    assert _command(capsys, "resume", *spec, *saved) == unscored
    before = {f: f.read_bytes() for f in record.iterdir()}
    scored = _command(capsys, "report", *saved, "--reference", REFERENCE)
    assert scored["complete_pairs"] == 10 and scored["incomplete_pairs"] == []
    assert scored["arms"]["A"]["false_approval"] == 3
    assert scored["arms"]["B"]["false_approval"] == 0
    assert scored["arms"]["B"]["no_evidence"] == 1
    assert scored["delta"]["correct"] == 3
    assert scored["normalization_only"]["correct"] == 9
    assert scored["normalization_only"]["false_approval"] == 0
    assert scored["arms"]["A"]["eligible"] == scored["arms"]["B"]["eligible"] == 5
    assert scored["arms"]["A"]["cost_per_eligible_micros"] == 2
    assert scored["arms"]["B"]["cost_per_eligible_micros"] == 6
    assert scored["arms"]["A"]["cost_per_correct_micros"] == pytest.approx(10 / 6)
    assert scored["arms"]["B"]["cost_per_correct_micros"] == pytest.approx(30 / 9)
    assert scored["arms"]["B"]["cached_input_tokens"] is None
    assert {r["id"] for r in scored["disagreements"]} == {"a1", "a4", "a6"}
    key = json.loads(REFERENCE.read_text())
    key["evidence_sha256"] = "0" * 64
    bad = tmp_path / "stale"
    bad.write_text(json.dumps(key))
    _command(capsys, "report", *saved, "--reference", bad, code=1)
    assert before == {f: f.read_bytes() for f in record.iterdir()}


@pytest.mark.parametrize(
    ("override", "differences", "case"),
    [
        ({"prompt": "literal-v1"}, {"prompt"}, "a2"),
        ({"revision": "v1"}, {"revision"}, "a3"),
        ({"harness": "plain", "revision": "v1"}, {"harness", "revision"}, "a3"),
        ({"model": "first-word", "prompt": "literal-v1"}, {"model", "prompt"}, "a1"),
    ],
)
def test_selected_components_change_the_answer(tmp_path, capsys, override, differences, case):
    doc = json.loads(SPEC.read_text())
    doc["a"]["model"] = "whole-label"
    doc["b"] = override
    doc["budget"]["spend_micros"] = 60
    spec = tmp_path / "spec"
    spec.write_text(json.dumps(doc))
    path = tmp_path / "result"
    args = ["--spec", spec]
    preview = _command(capsys, "preview", *args)
    assert set(preview["changes"]) == differences
    report = _command(capsys, "launch", *args, "--record", path)
    assert report["changes"] == preview["changes"]
    plan, attempts = comparison.load(path)
    assert all(row["actual"] == plan["workers"][row["arm"]] for row in attempts)
    assert {row["answer"] for row in attempts if row["id"] == case} == {"yes", "no"}


def test_balanced_split_and_no_dispatch_on_bad_input(tmp_path, capsys):
    doc = json.loads(SPEC.read_text())
    doc["mode"] = "split"
    spec = tmp_path / "split"
    path = tmp_path / "out"
    args = ["--spec", spec, "--record", path]
    with pytest.raises(SystemExit):
        main(["swarm", "compare", "launch", "--spec", "hidden-value", "--spec", "also-hidden", "--record", str(path)])
    assert "hidden-value" not in capsys.readouterr().err
    for bad in ({"model": "unavailable"}, {"revision": "v0"}, {"tools": ["network"]}):
        spec.write_text(json.dumps(doc | {"b": bad}))
        _command(capsys, "launch", *args, code=1)
        assert not path.exists()
    spec.write_text('{"mode":"paired",' + json.dumps(doc)[1:])
    _command(capsys, "launch", *args, code=1)
    assert not path.exists()
    spec.write_text(json.dumps(doc))
    result = _command(capsys, "launch", *args)
    assert result["counts"] == {"A": 5, "B": 5} and result["complete_pairs"] is None
    _, attempts = comparison.load(path)
    assert len(attempts) == len({row["id"] for row in attempts}) == 10
