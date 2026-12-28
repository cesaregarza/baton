"""The shipped swarm skill's own examples, run as written against a fake launcher and synthetic records."""

from __future__ import annotations

import itertools
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import anyio
import pytest
from conftest import free_port
from mcp import types

from baton.cli.main import _parser
from baton.swarm import assignments, bridge, receipts

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "integrations" / "skills" / "baton-swarm"
DOCS = ROOT / "docs" / "swarm.md"

# `baton` on the example's PATH. Every command is read by the real parser. A launch is noted and then dies as
# a killed launcher does, with no report. Every other command is the real CLI.
FAKE_BATON = """#!{python}
import json, sys
sys.path.insert(0, {root!r})
from baton.cli.main import _parser, main
args = _parser().parse_args(sys.argv[1:])
if (args.command, getattr(args, "swarm_command", None)) != ("swarm", "launch"):
    sys.exit(main(sys.argv[1:]))
with open({launches!r}, "a") as launches:
    launches.write(json.dumps(vars(args)) + "\\n")
print("synthetic diagnostic", file=sys.stderr)
sys.exit(143)
"""


def blocks(text: str, language: str) -> list[str]:
    return re.findall(rf"^```{language}\n(.*?)^```$", text, re.S | re.M)


def example(language: str, marker: str) -> str:
    """The skill's one fenced block of this language that holds `marker`."""
    [found] = [block for block in blocks((SKILL / "SKILL.md").read_text(), language) if marker in block]
    return found


def printed(text: str) -> list[dict]:
    """Each JSON report in a script's output, in order."""
    decoder, found, rest = json.JSONDecoder(), [], text.strip()
    while rest:
        report, end = decoder.raw_decode(rest)
        found.append(report)
        rest = rest[end:].strip()
    return found


class Board:
    """What a seat's bridge forwards a send to. It stores the post and answers, or the answer is lost."""

    def __init__(self, lost: bool) -> None:
        self.lost = lost

    async def call_tool(self, name: str, arguments: dict) -> types.CallToolResult:
        if self.lost:
            raise ConnectionError("synthetic lost reply")
        answer = {"message_id": "msg_" + "ab" * 8, "created": True}
        answer |= {name: arguments[name] for name in ("request_id", "conversation_id")}
        return types.CallToolResult(content=[], structured_content={"result": answer}, is_error=False)


def crashed(record: Path, launched: dict, work: list[dict] | None) -> None:
    """The record of a launcher killed with both clients running. Seat 1 has a stored post and a lost reply under
    a request ID the model chose. Seat 2 has a lost reply under the bridge's own ID."""
    plan = {name: launched[name] for name in ("workspace", "provider", "model")}
    recorder = receipts.create(record, run="5f0c2a9e", agents=2, work=work, **plan)
    own = [receipts.prompt_digest(f"synthetic prompt {seat}") for seat in (1, 2)]
    shared = recorder.assign("synthetic shared prompt", own if work else None)
    post = {"conversation_id": "conv_1", "text": "synthetic finding"}
    chosen = post | {"request_id": "20261220T000000Z-chosen-by-the-model"}
    sends = {1: [(False, post), (True, chosen)], 2: [(True, post)]}
    for seat in (1, 2):
        recorder.admit(seat)
        assert recorder.identity(seat, f"swarm-5f0c2a9e-{seat}", "a41c")
        assert recorder.start(seat, own[seat - 1] if work else shared)
        log = receipts.SendLog(recorder.seat_file(seat, "synthetic-alias-id")["record"])
        for lost, arguments in sends[seat]:
            assert anyio.run(bridge.recorded_send, Board(lost), log, arguments, ()).is_error == lost
    recorder.close()


@pytest.mark.parametrize("assigned", [False, True], ids=["shared-goal", "assigned"])
def test_the_skills_example_leaves_a_private_trail_and_reads_a_crashed_run_without_resending(tmp_path, assigned):
    home, project = tmp_path / "home", tmp_path / "project"
    runs, launches = home / ".local" / "state" / "baton-runs", tmp_path / "launches.jsonl"
    project.mkdir()
    (home / "bin").mkdir(parents=True)
    runs.mkdir(parents=True)
    runs.chmod(0o700)
    fake = home / "bin" / "baton"
    fake.write_text(FAKE_BATON.format(python=sys.executable, root=str(ROOT), launches=str(launches)))
    fake.chmod(0o700)
    (project / "hours.json").write_text(example("json", "assignments"))
    kept = {name: value for name, value in os.environ.items() if not name.startswith("BATON")}
    kept |= {"HOME": str(home), "PATH": f"{home / 'bin'}{os.pathsep}{kept['PATH']}"}

    def shell(script: str, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", "-c", script], cwd=project, env=kept | env, capture_output=True, text=True, timeout=120
        )

    launch = example("sh", "swarm launch")
    if assigned:
        assert "# set -- --assignments" in launch
        launch = launch.replace("# set -- --assignments", "set -- --assignments")
    ran = shell(launch)
    record, out = runs / "2026-12-20-hours", runs / "2026-12-20-hours.out"
    [launched] = map(json.loads, launches.read_text().splitlines())
    # The launcher is named a new absolute path under the private parent, and the example made nothing there.
    assert launched["record"] == str(record) and not record.exists()
    assert (launched["workspace"], launched["concurrency"]) == ("restaurants", 2) and launched["goal"]
    work = None
    if assigned:
        [listed] = launched["assignments"]
        work = [one.identity() for one in assignments.load(listed, launched["workspace"])]
        assert launched["agents"] is None and [one["assignment_id"] for one in work] == ["check-7", "check-8"]
    else:
        assert (launched["agents"], launched["assignments"]) == (2, None)
    # The exit status, the report and the diagnostics are kept apart, in private files outside the record.
    assert ran.returncode == 143 and str(record) in ran.stdout and str(out) in ran.stdout
    assert {name: (out / name).read_text() for name in os.listdir(out)} == {
        "exit": "143\n",
        "stdout.json": "",
        "stderr.txt": "synthetic diagnostic\n",
    }
    assert {stat.S_IMODE(path.stat().st_mode) for path in (out, *out.iterdir())} == {0o700, 0o600}
    # The same name is never launched twice.
    assert shell(launch).returncode == 2 and len(launches.read_text().splitlines()) == 1

    crashed(record, launched, work)
    saved = {path.name: path.read_bytes() for path in record.iterdir()}
    # The offline reads work with no token and a host that cannot be reached.
    read = shell(example("sh", "swarm inspect"), BATON_HOST="https://unreachable.invalid")
    assert read.returncode == 0, read.stdout + read.stderr
    inspected, status = printed(read.stdout)
    assert inspected["run"]["state"] == "unfinished" and inspected["states"]["may_have_started"] == 2
    first, second = inspected["seats"]
    assert [send["status"] for send in first["sends"]] == ["confirmed", "unknown"]
    assert first["sends"][1]["request_id"] is None and [send["status"] for send in second["sends"]] == ["unknown"]
    # A record with no assignments reads as it did before assignments existed.
    named = ["check-7", "check-8"] if assigned else [None, None]
    assert [seat.get("assignment_id") for seat in inspected["seats"]] == named
    assert status["queue"] == {"limit": None, "active": 0, "waiting": 0, "groups": []}
    assert [(seat["state"], seat["outcome"], seat["send_log"]) for seat in status["record"]["seats"]] == [
        ("may_have_started", None, "incomplete")
    ] * 2
    assert status["record"]["seats"][0]["sends"] == {"confirmed": 1, "replayed": 0, "refused": 0, "unknown": 1}

    # The separate host step, with a role's token and a host that is away. The model's own request ID is never
    # asked about, the failed lookup ends the page at its own offset, and nothing is released.
    host = {"BATON_HOST": f"http://127.0.0.1:{free_port()}", "BATON_TOKEN": "synthetic-role-token"}
    asked = shell(example("sh", "swarm reconcile"), **host)
    [page] = printed(asked.stdout)  # copied whole, the example asks for one page and invents no offset
    assert (asked.returncode, page["error"]) == (1, "swarm_unreconciled")
    assert page["host"] == {"asked": 1, "failure": "host_unreachable"}
    assert [send["host"]["reason"] for seat in page["seats"] for send in seat["sends"]] == [
        "explicit_request_id",
        "host_unreachable",
    ]
    assert page["page"] == {"offset": 0, "unknown_sends": 2, "next_offset": 1, "remaining": 1}
    assert page["released"] == 0
    assert {path.name: path.read_bytes() for path in record.iterdir()} == saved
    for secret in ("synthetic finding", "chosen-by-the-model", "synthetic-role-token", host["BATON_HOST"]):
        assert secret not in read.stdout + asked.stdout, secret


def test_the_documented_commands_parse_and_an_installed_copy_is_compared_with_the_shipped_skill(tmp_path):
    seen = set()
    docs = DOCS.read_text()
    for script in blocks(docs, "sh") + blocks(docs, "bash"):
        for line in script.replace("\\\n", " ").splitlines():
            words = shlex.split(line, comments=True)
            if words[:1] == ["baton"]:
                command = itertools.takewhile(lambda word: not re.match(r"\d?>|\|\|", word), words[1:])
                parsed = _parser().parse_args(list(command))  # a bad option exits here
                # Each example is named by its command and the one under it, so none passes unseen.
                seen.add((parsed.command, getattr(parsed, f"{parsed.command}_command", None)))
    assert seen == {
        ("init", None),
        ("doctor", None),
        ("token", "new"),
        ("serve", None),
        ("swarm", "rehearse"),
        ("swarm", "dashboard"),
        ("swarm", "launch"),
        ("swarm", "status"),
        ("swarm", "inspect"),
        ("swarm", "reconcile"),
        ("index", "open-post-attention"),
    }

    [compare] = [block for block in blocks(DOCS.read_text(), "sh") if block.startswith("diff ")]
    compare = compare.replace("/path/to/baton", str(ROOT))
    installed = tmp_path / ".claude" / "skills" / "baton-swarm"
    shutil.copytree(SKILL, installed)

    def compared() -> subprocess.CompletedProcess:
        return subprocess.run(["bash", "-c", compare], cwd=tmp_path, capture_output=True, text=True, timeout=60)

    same = compared()
    assert same.returncode == 0 and same.stdout == "matches the checkout\n"
    with open(installed / "SKILL.md", "a") as copy:
        copy.write("an older line\n")
    stale = compared()
    assert stale.returncode == 1 and "an older line" in stale.stdout and "matches" not in stale.stdout
