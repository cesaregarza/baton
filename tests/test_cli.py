from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from baton import cli


def run(capsys, *argv: str) -> tuple[int, dict]:
    code = cli.main(list(argv))
    return code, json.loads(capsys.readouterr().out)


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


def test_new_workspace_handoff_then_invite_and_revoke(tmp_path, capsys, monkeypatch) -> None:
    from seat_helpers import get, log_in

    from baton import config as settings
    from baton import conversations
    from baton.auth import static_token
    from baton.database.store import connection
    from baton.errors import InvalidRequest

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("BATON_CONFIG", raising=False)
    monkeypatch.delenv("BATON_HOST", raising=False)
    code, made = run(capsys, "init", "--workspace", "notes")
    assert code == 0 and not made["guest_board_access"]
    path = Path(made["config"])
    original = path.read_bytes()
    assert path.stat().st_mode & 0o777 == 0o600
    assert run(capsys, "init")[0] == 2
    assert run(capsys, "--config", str(tmp_path / "other.toml"), "init", "--workspace", "notes")[0] == 2
    assert run(capsys, "doctor")[1]["workspace"] == "notes"
    assert len(run(capsys, "read", "--as", "worker")[1]["messages"]) == 1
    assert run(capsys, "message", "--as", "worker", "--to", "planner", "--text", "Friday")[0] == 0
    assert run(capsys, "read", "--as", "planner")[1]["messages"][0]["text"] == "Friday"

    cid = made["conversation_id"]
    invite = ["invite", "alex", "--as", "planner", "--seat-origin", "https://seat.example.test", "--conversation", cid]
    code, preview = run(capsys, *invite, "--preview")
    assert code == 0 and not preview["job_authority"] and "token" not in preview
    assert preview["workspace"] == "notes" and preview["board_readers"] == []
    assert run(capsys, "invite", "alex", "--as", "worker", "--conversation", cid)[0] == 2
    assert run(capsys, "invite", "alex", "--as", "planner", "--conversation", "unknown")[0] == 2
    assert path.read_bytes() == original

    # If membership changes after validation and the store refuses the join, no login should remain.
    def refused(*args, **kwargs):
        raise InvalidRequest("No more space")

    with monkeypatch.context() as patch:
        patch.setattr(conversations, "add", refused)
        code, failure = run(capsys, *invite)
        assert code == 1 and "token" not in failure and path.read_bytes() == original
    code, first = run(capsys, *invite)
    assert code == 0 and first["browser_url"] == "https://seat.example.test/seat/c/" + cid
    assert run(capsys, *invite)[0] == 2
    code, second = run(capsys, "invite", "sam", "--as", "planner", "--browser")
    assert code == 0 and first["token"] not in path.read_text() and second["token"] not in path.read_text()
    config = settings.load(path)
    assert config.roles["alex"].human and not config.roles["alex"].job_authority
    assert run(capsys, "doctor")[1]["browser_roles"] == ["alex", "sam"]
    with connection(config.db_path) as conn:
        assert len(conversations.history(conn, "alex", cid, 0, 20, config=config)["messages"]) == 1
    _, alex = log_in(config, first["token"])
    _, sam = log_in(config, second["token"])
    assert get(config, "/seat/c/" + cid, cookies=alex).status == 200
    assert get(config, "/seat/c/" + cid, cookies=sam).status == 403
    assert run(capsys, "token", "revoke", first["credential"])[0] == 0
    assert get(config, "/seat/", cookies=alex).status == 303
    assert get(config, "/seat/", cookies=sam).status == 200
    assert static_token(config, first["token"]) is None


def test_create_empty_workspace_after_init_keeps_logins_and_messages_separate(tmp_path, capsys, monkeypatch):
    import shlex

    from baton import auth, config

    monkeypatch.setenv("HOME", str(tmp_path / "home directory"))
    monkeypatch.delenv("BATON_CONFIG", raising=False)
    monkeypatch.delenv("BATON_HOST", raising=False)
    code, first = run(capsys, "init", "--with-tokens", "--swarm")
    assert code == 0
    original = Path(first["config"]).read_bytes()
    create = ("workspace", "create", "research")
    code, made = run(capsys, *create)
    assert code == 0 and made["created"] and not made["guest_board_access"]
    path = Path(made["config"])
    child = config.load(path)
    assert path == config.load().workspace.root / "workspaces" / "research" / "baton.toml"
    assert child.db_path.is_file() and child.db_path != Path(first["database"])
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert all(file.stat().st_mode & 0o777 == 0o600 for file in (path, child.db_path))
    assert child.public_url == "http://127.0.0.1:8768"
    assert not child.tokens and not child.wiki.enabled and set(child.roles) == {"planner", "worker"}
    assert auth.static_token(child, first["tokens"]["planner"]) is None
    assert run(capsys, *shlex.split(made["next"][0])[1:])[1]["workspace"] == "research"
    assert not run(capsys, "--config", str(path), "read", "--as", "worker")[1]["messages"]
    code, issued = run(capsys, *shlex.split(made["next"][1])[1:])
    assert code == 0 and auth.static_token(config.load(path), issued["token"])
    assert auth.static_token(config.load(), issued["token"]) is None
    assert run(capsys, *create)[1]["error"] == "workspace_exists"
    assert auth.static_token(config.load(path), issued["token"])
    assert Path(first["config"]).read_bytes() == original
    assert run(capsys, "doctor")[1]["workspace"] == "main"
    assert len(run(capsys, "read", "--as", "worker")[1]["messages"]) == 1
    assert run(capsys, "workspace", "create", "other", "--port", "8768")[0] == 2
    code, listing = run(capsys, "workspace", "list")
    assert code == 0 and [entry["config"] for entry in listing["workspaces"]] == [str(path)]
    assert "token" not in json.dumps(listing)


def test_automatic_ports_leave_room_for_signup_and_avoid_the_default_installation(tmp_path, capsys, monkeypatch):
    from baton import config

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("BATON_HOST", raising=False)
    monkeypatch.delenv("BATON_CONFIG", raising=False)
    assert run(capsys, "init")[0] == 0
    create = ("workspace", "create")
    siblings = [run(capsys, *create, name)[1] for name in ("north", "south")]
    separate = run(capsys, *create, "separate", "--root", str(tmp_path / "other"))[1]
    ports = [config.load(item["config"]).listen_port for item in (*siblings, separate)]
    assert ports == [8768, 8769, 8770]
    assert run(capsys, "signup", "open", "--as", "planner", "--seat-origin", "https://seat.example.test")[0] == 0
    source = config.load()
    assert source.seat.signup
    assert {source.listen_port, source.seat.listen_port, source.dashboard.listen_port}.isdisjoint(ports)


def test_workspace_list_reports_each_bad_file_and_creation_preserves_its_port(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("BATON_HOST", raising=False)
    monkeypatch.delenv("BATON_CONFIG", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    files = [Path(run(capsys, "workspace", "create", name)[1]["config"]) for name in ("a", "b", "c")]
    files[0].write_text(files[0].read_text() + "\n[for_you]\nnewer = true\n")
    files[1].write_text(files[1].read_text() + "\n[jobs.states.open]\nnext = 3\n")
    code, listing = run(capsys, "workspace", "list")
    assert code == 0 and [row["workspace"] for row in listing["workspaces"]] == ["c"]
    first, second = listing["warnings"]
    assert str(files[0]) in first and "for_you.newer" in first
    assert str(files[1]) in second and "jobs.states.open.next" in second
    assert run(capsys, "workspace", "create", "d")[1]["endpoint"] == "http://127.0.0.1:8770/mcp"
    # A later edit must invalidate the saved port even if the file size stays the same.
    files[0].write_text(files[0].read_text().replace("8765", "8771"))
    assert run(capsys, "workspace", "create", "e", "--port", "8771")[0] == 2


def test_workspace_script_can_start_a_new_root_without_an_existing_config(tmp_path, capsys, monkeypatch):
    from baton import config

    root = tmp_path / 'a "quoted" root 🌐'
    env = {k: v for k, v in os.environ.items() if not k.startswith("BATON_")}
    env["HOME"] = str(tmp_path)
    script = [sys.executable, "-m", "baton.cli.create_workspace", "south", "--root", str(root)]
    output = subprocess.check_output([*script, "--port", "9722", "--swarm"], env=env, cwd=tmp_path, timeout=30)
    result = json.loads(output)
    created = config.load(result["config"])
    assert created.workspace.root == root and created.db_path.is_file()
    assert created.listen_port == 9722 and created.wiki.enabled and created.roles["guest"].can_view_all_conversations
    assert result["guest_board_access"] and not created.tokens and not (tmp_path / ".config").exists()

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("BATON_HOST", raising=False)
    monkeypatch.delenv("BATON_CONFIG", raising=False)
    missing = str(tmp_path / "missing.toml")
    default = tmp_path / ".local" / "share" / "baton-projects"
    create = ["workspace", "create", "fresh"]
    assert run(capsys, "--config", missing, *create)[0] == 2
    monkeypatch.setenv("BATON_CONFIG", missing)
    assert run(capsys, *create)[0] == 2 and not default.exists()
    monkeypatch.delenv("BATON_CONFIG")
    assert run(capsys, "workspace", "list") == (0, {"workspaces": []}) and not default.exists()
    code, result = run(capsys, *create)
    assert code == 0 and config.load(result["config"]).workspace.root == default
    assert run(capsys, "workspace", "list")[1]["workspaces"][0]["config"] == result["config"]


def test_uninitialized_host_checks_dont_create_a_store(tmp_path, capsys, monkeypatch) -> None:
    monkeypatch.delenv("BATON_HOST", raising=False)
    path = tmp_path / "config.toml"
    data = tmp_path / "data"
    path.write_text(
        '[host]\npublic_url = "http://127.0.0.1:8765"\n'
        f'data_dir = "{data}"\n[roles.planner]\ncan_create_conversations = true\n'
        "[roles.worker]\n[conversations]\nenabled = true\n"
    )
    assert "--root" in run(capsys, "--config", str(path), "workspace", "create", "south")[1]["detail"]
    for command in (["doctor"], ["invite", "alex", "--as", "planner", "--preview"]):
        code, result = run(capsys, "--config", str(path), *command)
        assert code == 2 and str(data) in result["detail"] and not data.exists()


def test_init_only_issues_client_credentials_on_request_and_stays_local(tmp_path, capsys, monkeypatch):
    import shlex

    from baton import auth, config

    path = tmp_path / "my host" / "config.toml"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("BATON_CONFIG", str(path))
    remote = "https://host.example.test"
    monkeypatch.setenv("BATON_HOST", remote)
    args = ["init", "--port", "9734", "--with-tokens"]
    for prefix in ([], ["--host", remote]):
        code, failure = run(capsys, *prefix, *args)
        assert code == 2 and "unset BATON_HOST" in failure["detail"] and "tokens" not in failure
        assert not path.exists()
        monkeypatch.delenv("BATON_HOST", raising=False)
    code, made = run(capsys, *args)
    assert code == 0 and made["mcp_url"] == "http://127.0.0.1:9734/mcp"
    assert shlex.split(made["next"][-1]) == ["baton", "--config", str(path), "serve"]
    assert path.stat().st_mode & 0o777 == 0o600
    host = config.load(path)
    original = path.read_text()
    assert set(made["tokens"]) == {"planner", "worker"}
    assert {t.name for t in host.tokens} == {"planner-client", "worker-client"}
    for role, token in made["tokens"].items():
        assert token not in original and auth.role_of(auth.static_token(host, token)) == role
    assert run(capsys, "doctor")[1]["credentials_configured"] == 2
    code, refused = run(capsys, *args)
    assert code == 2 and "tokens" not in refused and path.read_text() == original


def test_swarm_setup_and_token_install(tmp_path, capsys, monkeypatch) -> None:
    from baton import config as settings
    from baton import topics
    from baton.auth import static_token
    from baton.database.store import connection

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("BATON_HOST", raising=False)
    config = ["--config", str(tmp_path / "first.toml")]
    code, made = run(capsys, *config, "init", "--swarm")
    assert code == 0 and made["guest_board_access"] and "tokens" not in made
    assert not settings.load(config[1]).tokens
    assert run(capsys, *config, "doctor")[1]["guest_board_access"]
    _, preview = run(capsys, *config, "invite", "alex", "--as", "planner", "--preview")
    assert preview["board_readers"] == ["guest"] and "wiki" in preview["access"]
    args = [*config, "token", "new", "--name", 'guest "client"', "--role", "guest", "--install"]
    code, login = run(capsys, *args)
    assert code == 0 and login["token"] not in Path(config[1]).read_text()
    assert run(capsys, *args)[0] == 2
    host = settings.load(config[1])
    assert static_token(host, login["token"])
    with connection(host.db_path) as conn:
        assert topics.members_for_thread(conn, host, "release") == ["planner", "worker"]
        assert topics.listing(conn, host, reader="guest")[0]["threads"] == 1


def test_self_service_signup_host_setup_and_group_controls(tmp_path, capsys, monkeypatch) -> None:
    from seat_helpers import PRE_COOKIE, SEAT_ORIGIN, SESSION_COOKIE, cookie_value, get, hidden, post

    from baton import config, signup
    from baton.database import connection

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("BATON_CONFIG", raising=False)
    monkeypatch.delenv("BATON_HOST", raising=False)
    _, workspace = run(capsys, "init", "--workspace", "trial")
    path = Path(workspace["config"])
    original = path.read_bytes()
    args = ["signup", "open", "--as", "planner", "--seat-origin", SEAT_ORIGIN, "--seats", "2"]
    for flag, value in (("--hours", "0"), ("--hours", "169"), ("--seats", "101"), ("--as", "worker")):
        assert run(capsys, *args, flag, value)[0] == 2
    code, preview = run(capsys, *args, "--preview")
    assert code == 0 and preview["restart_required"] and "code" not in preview
    assert preview["join_url"] == SEAT_ORIGIN + "/seat/join" and "127.0.0.1:8767" in preview["caddyfile"]
    with connection(Path(workspace["database"])) as conn:
        assert not conn.table_exists("seat_members") and path.read_bytes() == original
    code, opened = run(capsys, *args)
    assert code == 0 and opened["code"] not in path.read_text()
    assert opened["invitation"] == preview["invitation"]
    assert opened["join_url"] in opened["invitation"] and opened["code"] not in opened["invitation"]
    saved = path.read_bytes()
    assert run(capsys, *args)[0] == 2
    host = config.load(path)
    password = "First pilot password."
    page = get(host, "/seat/join")
    fields = {
        "code": opened["code"],
        "username": "Alex",
        "password": password,
        "confirm": password,
        "pre": hidden(page.body, "pre"),
    }
    joined = post(host, "/seat/join", fields, cookies={PRE_COOKIE: cookie_value(page, PRE_COOKIE)})
    assert joined.status == 303
    cookies = {SESSION_COOKIE: cookie_value(joined, SESSION_COOKIE)}
    _, status = run(capsys, "signup", "status")
    assert status["remaining"] == 1 and status["members"][0]["role"] == "member-alex"
    assert "code" not in status and password not in str(status) and path.read_bytes() == saved
    cid = status["members"][0]["conversation_id"]
    assert joined.headers["Location"] == "/seat/c/" + cid
    assert run(capsys, "doctor")[1]["active_members"] == 1
    denied, error = run(capsys, "read", "--as", "member-alex")
    assert denied == 2 and "only through the browser" in error["detail"]
    assert run(capsys, "message", "--as", "planner", "--conversation", cid, "--text", "Welcome aboard")[0] == 0
    assert b"Welcome aboard" in get(host, "/seat/inbox", cookies=cookies).body
    assert run(capsys, "token", "new", "--role", "member-alex", "--name", "test")[0] == 2
    assert run(capsys, "invite", "member-alex", "--as", "planner")[0] == 2
    assert run(capsys, "signup", "close")[1]["open"] is False
    assert get(host, "/seat/", cookies=cookies).status == 200
    _, again = run(capsys, *args)
    assert not again["restart_required"] and again["code"] != opened["code"]
    assert run(capsys, "signup", "revoke", "alex")[1]["revoked"] == "member-alex"
    assert get(host, "/seat/", cookies=cookies).status == 303
    with connection(host.db_path) as conn:
        signup.load_members(conn, host)
        assert not host.roles["member-alex"].job_authority
