"""Run the public offline example through the same CLI as a consumer."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from baton.cli import main
from baton.swarm import comparison
from baton.swarm.comparison import scripted

EXAMPLE = Path(__file__).resolve().parents[1] / "integrations" / "swarm-comparison"
SPEC = EXAMPLE / "paired.json"
REFERENCE = EXAMPLE / "reference.json"


def _command(capsys, *args, code=0):
    assert main(["swarm", "compare", *map(str, args)]) == code
    out = capsys.readouterr().out
    assert "Blue Ridge" not in out
    return json.loads(out)


def test_blank_reference_is_invalid_before_dispatch(tmp_path, capsys):
    record = tmp_path / "sample"
    _command(capsys, "launch", "--spec", SPEC, "--reference", "", "--record", record, code=1)
    assert not record.exists()


def test_grader_keeps_the_pinned_labels():
    key = json.loads(REFERENCE.read_text())
    plan = comparison.prepare(json.loads(SPEC.read_text()), scripted.Scripted(scripted.fingerprint(key)))
    grade = scripted.scorer(plan, key)
    assert grade("a1", "yes") == "false_approval"
    key["labels"]["a1"] = "yes"
    assert grade("a1", "yes") == "false_approval"


def test_offline_comparison_is_local_and_grades_only_the_pinned_evidence(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("BATON_HOST", "https://unreachable.invalid")
    monkeypatch.setenv("BATON_TOKEN_COMMAND", "not-a-command")
    record = tmp_path / "sample"
    spec = ["--spec", SPEC, "--reference", REFERENCE]
    saved = ["--record", record]
    preview = _command(capsys, "preview", *spec)
    assert not record.exists()
    assert preview["counts"] == {"A": 10, "B": 10}
    assert preview["max_starts"] == 20
    assert preview["attribution"] == "model"
    assert preview["budget"]["spend_micros"] == 40
    assert preview["reference_pinned"] and preview["normalization_only"]["correct"] == 9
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
    dashboard = ["swarm", "dashboard", "--json", "--comparison", str(record)]
    assert main(dashboard) == 0
    view = json.loads(capsys.readouterr().out)
    assert view["record"] is None and view["comparison"]["arms"]["A"]["correct"] is None
    assert main([*dashboard, "--reference", str(REFERENCE)]) == 0
    output = capsys.readouterr().out
    assert "Blue Ridge" not in output and "evidence_sha256" not in output
    summary = json.loads(output)["comparison"]
    assert summary["arms"]["A"]["correct"] == 6 and summary["arms"]["B"]["correct"] == 9
    assert summary["normalization_only"]["correct"] == 9
    key = json.loads(REFERENCE.read_text())
    bad = tmp_path / "stale"
    key["labels"]["a1"] = "yes"
    bad.write_text(json.dumps(key))
    _command(capsys, "report", *saved, "--reference", bad, code=1)
    assert main([*dashboard, "--reference", str(bad)]) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "invalid_request"
    _command(capsys, "resume", "--spec", SPEC, *saved, "--reference", bad, code=1)
    key["evidence_sha256"] = "0" * 64
    bad.write_text(json.dumps(key))
    _command(capsys, "launch", "--spec", SPEC, "--record", tmp_path / "other", "--reference", bad, code=1)
    assert not (tmp_path / "other").exists()
    assert before == {f: f.read_bytes() for f in record.iterdir()}


def test_built_in_swarm_demo_matches_native_receipts_and_fresh_scripted_scores(tmp_path, capsys):
    example = EXAMPLE.parents[1] / "examples" / "swarm.py"
    generated = subprocess.check_output([sys.executable, str(example)], cwd=tmp_path, timeout=30)
    assert main(["swarm", "dashboard", "--demo", "--json"]) == 0
    demo = json.loads(capsys.readouterr().out)
    assert demo == json.loads(generated) and demo["demo"] is True
    assert demo["record"]["outcomes"]["completed"] == 8
    for flag in ("--demo", "--json"):
        with pytest.raises(SystemExit) as repeated:
            main(["swarm", "dashboard", "--demo", "--json", flag])
        assert repeated.value.code == 2 and not capsys.readouterr().out
    for options in (
        [],
        ["--demo", str(tmp_path)],
        ["--demo", "--reference", str(REFERENCE)],
        ["--demo", "--port", "1"],
    ):
        assert main(["swarm", "dashboard", "--json", *options]) == 2
        assert json.loads(capsys.readouterr().out)["error"] == "config"


@pytest.mark.parametrize(
    ("override", "observed"),
    [
        ({"prompt": "literal-v1"}, {"a2": ("yes", "no")}),
        ({"revision": "v1"}, {"a3": ("yes", "no")}),
        ({"harness": "plain"}, {"a10": ("yes", "no")}),
        ({"model": "first-word", "prompt": "literal-v1"}, {"a1": ("no", "yes"), "a2": ("yes", "no")}),
    ],
)
def test_selected_components_change_the_answer(tmp_path, capsys, override, observed):
    doc = json.loads(SPEC.read_text())
    doc["a"]["model"] = "whole-label"
    if "harness" in override:
        doc["a"]["revision"] = "v1"
        doc["assignments"][-1]["evidence"] = [" Tower 2 ", "Tower 2"]
    doc["b"] = override
    doc["budget"]["spend_micros"] = 60
    spec = tmp_path / "spec"
    spec.write_text(json.dumps(doc))
    path = tmp_path / "result"
    args = ["--spec", spec]
    preview = _command(capsys, "preview", *args)
    assert set(preview["changes"]) == set(override)
    report = _command(capsys, "launch", *args, "--record", path)
    assert report["changes"] == preview["changes"]
    plan, attempts = comparison.load(path)
    assert all(row["actual"] == plan["workers"][row["arm"]] for row in attempts)
    answers = {(row["id"], row["arm"]): row["answer"] for row in attempts}
    for case, expected in observed.items():
        assert (answers[case, "A"], answers[case, "B"]) == expected


def test_direct_api_validates_the_task_and_input_before_launch(tmp_path):
    spec = json.loads(SPEC.read_text())
    adapter = scripted.Scripted()
    for changed in (
        {"task": "other-v1"},
        {"output": "other"},
        {"rubric": "x"},
        {"assignments": [{"id": "one", "evidence": ["incomplete"]}]},
    ):
        with pytest.raises(ValueError):
            comparison.prepare(spec | changed, adapter)
        with pytest.raises(ValueError):
            comparison.launch(spec | changed, adapter, tmp_path / "never")
        assert not (tmp_path / "never").exists()


def test_balanced_split_and_no_dispatch_on_bad_input(tmp_path, capsys):
    from baton.swarm.dashboard.view import page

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
    result = _command(capsys, "launch", *args, "--reference", REFERENCE)
    assert result["counts"] == {"A": 5, "B": 5} and result["complete_pairs"] is None
    _, attempts = comparison.load(path)
    assert len(attempts) == len({row["id"] for row in attempts}) == 10
    assert main(["swarm", "dashboard", "--comparison", str(path), "--reference", str(REFERENCE), "--json"]) == 0
    html = page(json.loads(capsys.readouterr().out))
    assert html.count("5/5") == 2 and "all 10 inputs" in html
