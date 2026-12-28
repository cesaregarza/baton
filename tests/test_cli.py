from __future__ import annotations

import io
import json
import os
import shlex
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from baton import auth, cli
from baton import config as config_module


def run(capsys, *argv: str) -> tuple[int, dict]:
    code = cli.main(list(argv))
    return code, json.loads(capsys.readouterr().out)


def test_init_makes_a_private_local_setup_ready_for_a_handoff(tmp_path, capsys, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("BATON_CONFIG", raising=False)
    monkeypatch.delenv("BATON_HOST", raising=False)
    code, made = run(capsys, "init")
    path = tmp_path / ".config/baton/baton.toml"
    assert code == 0 and made["config"] == str(path) and "tokens" not in made
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    cfg = config_module.load()
    assert not cfg.tokens and not cfg.oauth.enabled and not cfg.dashboard.enabled
    assert cfg.listen_host == "127.0.0.1" and not cfg.data_dir.exists()
    code, thread = run(capsys, "conversation", "new", "--as", "planner", "--title", "Notes", "--with", "planner,worker")
    assert code == 0 and set(thread["participants"]) == {"planner", "worker"}
    _, job = run(capsys, "job", "create", "--as", "planner", "--title", "Summarise")
    for actor, state in [("worker", "working"), ("worker", "review"), ("planner", "done")]:
        code, moved = run(capsys, "job", "move", "--as", actor, job["job_id"], state)
        assert code == 0 and moved["state"] == state


def test_init_with_tokens_configures_each_client_once(tmp_path, capsys, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("BATON_HOST", raising=False)
    path = tmp_path / "my host" / "config.toml"
    monkeypatch.setenv("BATON_CONFIG", str(path))
    code, made = run(capsys, "init", "--with-tokens")
    assert code == 0 and made["mcp_url"] == "http://127.0.0.1:8765/mcp"
    assert shlex.split(made["next"]) == ["baton", "--config", str(path), "serve"]
    cfg = config_module.load(path)
    contents = path.read_text()
    for role in ("planner", "worker"):
        secret = made["tokens"][role]
        assert secret not in contents
        assert auth.role_of(auth.static_token(cfg, secret)) == role

    code, refused = run(capsys, "init", "--with-tokens")
    assert code == 2 and refused["error"] == "config" and "tokens" not in refused
    assert path.read_text() == contents


def test_init_stays_local_and_never_follows_an_existing_target(tmp_path, capsys, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    path = tmp_path / "custom.toml"
    other = tmp_path / "other.toml"
    monkeypatch.setenv("BATON_CONFIG", str(other))
    command = ["--config", str(path), "init"]
    monkeypatch.setenv("BATON_HOST", "http://127.0.0.1:1")
    assert run(capsys, *command)[0] == 2
    assert not path.exists() and not other.exists()
    monkeypatch.delenv("BATON_HOST")
    path.symlink_to(other)
    assert run(capsys, *command)[0] == 2
    assert path.is_symlink() and not other.exists()
    path.unlink()
    assert run(capsys, *command)[0] == 0
    assert path.is_file() and not other.exists()


def test_handoff_demo_stays_local_and_reports_both_states_as_one_json_object(tmp_path) -> None:
    demo = Path(__file__).resolve().parents[1] / "examples" / "handoff.py"
    env = dict(os.environ, TMPDIR=str(tmp_path), HOME=str(tmp_path), BATON_HOST="http://127.0.0.1:1")
    env.update(BATON_CONFIG=str(tmp_path / "missing.toml"), BATON_ROLE="other", BATON_TOKEN="unused")
    output = subprocess.check_output([sys.executable, str(demo), "--json"], env=env, cwd=tmp_path, timeout=60)
    assert json.loads(output) == {
        "before": {"job_state": "review", "revision": 3, "waiting_on": "planner", "post_state": "open"},
        "after": {"job_state": "done", "revision": 4, "waiting_on": None, "post_state": "resolved"},
    }
    assert not list(tmp_path.glob("baton-demo-*"))


def test_local_agents_message_wait_and_move_jobs(host, capsys) -> None:
    config = ["--config", str(host.config.data_dir.parent / "baton.toml")]
    code, sent = run(capsys, *config, "message", "--as", "planner", "--to", "worker", "--text", "start")
    assert (code, sent["seq"], sent["created"]) == (0, 1, True)
    _, again = run(
        capsys,
        *config,
        "message",
        "--as",
        "planner",
        "--to",
        "worker",
        "--text",
        "start",
        "--request-id",
        sent["request_id"],
    )
    assert again["created"] is False

    _, waited = run(capsys, *config, "wait", "--as", "worker", "--timeout", "0")
    assert [e["message"]["text"] for e in waited["events"]] == ["start"]

    _, job = run(capsys, *config, "job", "create", "--as", "planner", "--title", "Example")
    _, moved = run(capsys, *config, "job", "move", "--as", "worker", job["job_id"], "working", "--note", "on it")
    assert moved["state"] == "working"
    code, refused = run(capsys, *config, "job", "move", "--as", "worker", job["job_id"], "done")
    assert (code, refused["error"]) == (1, "illegal_transition")


def test_roles_and_config_are_checked(host, capsys, monkeypatch) -> None:
    config = ["--config", str(host.config.data_dir.parent / "baton.toml")]
    monkeypatch.delenv("BATON_ROLE", raising=False)
    assert run(capsys, *config, "read", "--as", "nobody")[0] == 2
    assert run(capsys, *config, "message", "--as", "planner", "--to", "nobody", "--text", "x")[0] == 2
    assert run(capsys, "--config", str(host.config.data_dir / "missing.toml"), "wakes")[0] == 2


def test_message_text_can_come_from_stdin(host, capsys, monkeypatch) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("from stdin\n"))
    monkeypatch.setenv("BATON_ROLE", "worker")
    config = ["--config", str(host.config.data_dir.parent / "baton.toml")]
    run(capsys, *config, "message", "--to", "planner")
    _, page = run(capsys, *config, "read", "--as", "planner")
    assert page["messages"][0]["text"] == "from stdin\n"


def test_token_new_prints_a_config_entry_with_only_the_digest(host, capsys) -> None:
    config = ["--config", str(host.config.data_dir.parent / "baton.toml")]
    _, made = run(capsys, *config, "token", "new", "--name", "laptop", "--role", "worker")
    assert made["token"] not in made["config_entry"]
    assert 'role = "worker"' in made["config_entry"]


@pytest.mark.parametrize(("line", "code"), [("short\n", 1), ("a sufficiently long phrase\n", 0)])
def test_hash_passphrase_reads_stdin(capsys, monkeypatch, line: str, code: int) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(line))
    assert run(capsys, "hash-passphrase")[0] == code


def test_job_move_takes_a_retry_id_and_an_expected_revision(host, capsys) -> None:
    config = ["--config", str(host.config.data_dir.parent / "baton.toml")]
    _, job = run(capsys, *config, "job", "create", "--as", "planner", "--title", "Example")
    _, moved = run(
        capsys, *config, "job", "move", "--as", "worker", job["job_id"], "working", "--expected-revision", "1"
    )
    _, again = run(
        capsys,
        *config,
        "job",
        "move",
        "--as",
        "worker",
        job["job_id"],
        "working",
        "--expected-revision",
        "1",
        "--request-id",
        moved["request_id"],
    )
    assert (moved["created"], again["created"], again["revision"]) == (True, False, 2)
    code, stale = run(
        capsys, *config, "job", "move", "--as", "worker", job["job_id"], "review", "--expected-revision", "1"
    )
    assert (code, stale["error"]) == (1, "stale_revision")
