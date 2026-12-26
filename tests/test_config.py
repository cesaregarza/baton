from __future__ import annotations

import pytest

from baton.config import DEFAULT_JOB_STATES, ConfigError, PostgresStore, parse

BASE = {"host": {"public_url": "https://baton.example.test/"}, "roles": {"planner": {}, "worker": {}}}


def test_workspace_owns_the_whole_host_state_directory(tmp_path):
    for name in ("research", "research-2"):
        cfg = parse({**BASE, "workspace": {"name": name, "root": "lab"}}, base=tmp_path)
        home = tmp_path / "lab" / "workspaces" / name
        assert cfg.db_path == home / "baton.db"
        assert {p.parent for p in (cfg.audit_path, cfg.oauth_state_path, cfg.revoked_tokens_path)} == {home}

    assert cfg.workspace.swarm_goal is None
    goal = "g" * 20000
    with_goal = parse({**BASE, "workspace": {"name": "one", "root": "lab", "swarm_goal": goal}}, base=tmp_path)
    assert with_goal.workspace.swarm_goal == goal

    legacy = {**BASE, "host": {**BASE["host"], "data_dir": "old"}}
    assert parse(legacy, base=tmp_path).db_path == tmp_path / "old" / "baton.db"
    with pytest.raises(ConfigError, match="data_dir"):
        parse({**legacy, "workspace": {"root": "lab", "name": "one"}}, base=tmp_path)
    (tmp_path / "old").mkdir()
    (tmp_path / "old" / "baton.db").touch()
    with pytest.raises(ConfigError, match="workspace.root"):
        parse({**BASE, "workspace": {"root": "old", "name": "one"}}, base=tmp_path)
    for invalid in ("", ".", "..", "../escape", "a/b", "/tmp/example", "A", 42, "a" * 33):
        with pytest.raises(ConfigError, match="workspace"):
            parse({**BASE, "workspace": {"root": "lab", "name": invalid}}, base=tmp_path)
    for section in (
        {},
        {"name": "one"},
        {"name": "one", "root": ""},
        {"name": "one", "root": "../bad"},
        {"name": "one", "root": "lab", "extra": True},
        {"name": "one", "root": "lab", "swarm_goals": "a misspelt key"},
        {"name": "one", "root": "lab", "swarm_goal": ""},
        {"name": "one", "root": "lab", "swarm_goal": " \n"},
        {"name": "one", "root": "lab", "swarm_goal": 42},
        {"name": "one", "root": "lab", "swarm_goal": "g" * 20001},
    ):
        with pytest.raises(ConfigError, match="workspace"):
            parse({**BASE, "workspace": section}, base=tmp_path)


def test_a_misplaced_postgresql_setting_never_leaves_the_host_on_sqlite(tmp_path):
    secret = "hunter-hunter-hunter"
    url = f"postgresql://example:{secret}@db.example.test/example"
    settings = {
        "installation_id": "install_" + "0" * 32,
        "host": "127.0.0.1",
        "database": "example",
        "user": "example_runtime",
        "schema": "baton_example",
        "password_file": "secrets/runtime",
    }
    workspace = {"root": "lab", "name": "one"}
    host = BASE["host"]
    placed = {**BASE, "workspace": {**workspace, "postgres": settings}}
    assert isinstance(parse(placed, base=tmp_path).store, PostgresStore)

    for misplaced in (
        {"postgres": settings},
        {"postgres": {}},
        {"postgres": False},
        {"Postgres": settings},
        {"postgresql": settings},
        {"postgress": settings},
        {"postgers": settings},
        {"post-gres": settings},
        {"pg": settings},
        {"workspace_postgres": settings},
        {"password_file": secret},
        {"pasword_file": secret},
        {"installation-id": settings["installation_id"]},
        {"database_url": url},
        {url: True},
        {"backend": "postgres"},
        {"database": "PostgreSQL"},
        {"db_engine": " postgresql+psycopg "},
        {"storage": {"type": "postgres"}},
        {"data_dir": url},
        {"listen_host": url},
        {"workspaces": {**workspace, "postgres": settings}},
        {"Workspace": {"postgres": settings}},
        {"database": {**settings, "password": secret}},
        {"storage": {"url": url}},
    ):
        for raw in (
            {**BASE, **misplaced},
            {**BASE, "host": {**host, **misplaced}},
            {**BASE, "workspace": workspace, **misplaced},
            {**placed, "host": {**host, **misplaced}},
        ):
            with pytest.raises(ConfigError, match=r"\[workspace\.postgres\]") as error:
                parse(raw, base=tmp_path)
            assert secret not in str(error.value), misplaced
    with pytest.raises(ConfigError, match="takes only swarm_goal and postgres") as error:
        parse({**BASE, "workspace": {**workspace, "postgress": {"password": secret}}}, base=tmp_path)
    assert secret not in str(error.value)

    # The word is a fair name elsewhere, and any other key that nothing reads is still ignored.
    unrelated = {
        **BASE,
        "host": {**host, "data_dir": "data", "port": 1, "label": "postgres"},
        "roles": {**BASE["roles"], "postgres": {"description": "Looks after postgres"}},
        "integrations": {"postgres": {"enabled": False, "password_file": "elsewhere"}},
        "progress": {"note": "postgres"},
        "storage": {"note": "postgres"},
        "store_label": "postgres",
    }
    assert parse(unrelated, base=tmp_path).store == tmp_path / "data" / "baton.db"

    # So is it for what a SQLite host already reads: its address, its directory and its workspace.
    for name in ("postgres", "postgresql"):
        served = parse({**BASE, "host": {**host, "listen_host": name, "data_dir": name}}, base=tmp_path)
        assert (served.listen_host, served.store) == (name, tmp_path / name / "baton.db")
        named = {**BASE, "host": {**host, "listen_host": name}, "workspace": {"root": name, "name": name}}
        assert parse(named, base=tmp_path).store == tmp_path / name / "workspaces" / name / "baton.db"


def test_a_minimal_config_gets_the_default_job_graph() -> None:
    config = parse(BASE)
    assert config.public_url == "https://baton.example.test"
    assert config.resource_url == "https://baton.example.test/mcp"
    assert set(config.jobs.states) == set(DEFAULT_JOB_STATES)
    assert config.jobs.initial == "open"
    assert config.jobs.states["done"].terminal
    assert not config.oauth.enabled and config.tokens == ()


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"host": {"public_url": "baton.example.test"}}, "public_url"),
        ({"roles": {}}, "at least one role"),
        ({"indexer": {"messaging_role": "planner"}}, "indexer.messaging_role is not supported yet"),
        ({"search": {"enabled": "false"}}, "search.enabled must be a boolean"),
        ({"roles": {"Bad Name": {}}}, "must match"),
        ({"roles": {"planner": {"wake": {"webhook": "https://a.test", "command": ["true"]}}}}, "both"),
        ({"roles": {"planner": {"wake": {"command": "true"}}}}, "list of strings"),
        ({"auth": {"tokens": [{"role": "nobody", "sha256": "0" * 64}]}}, "unknown role"),
        ({"auth": {"tokens": [{"role": "planner", "sha256": "short"}]}}, "SHA-256"),
        ({"auth": {"oauth": {"enabled": True, "roles": ["planner"]}}}, "passphrase_hash"),
        ({"auth": {"oauth": {"enabled": True, "passphrase_hash": "scrypt$a$b", "roles": ["nobody"]}}}, "roles"),
        ({"jobs": {"states": {"open": {"waiting_on": "nobody"}}}}, "unknown role"),
        ({"jobs": {"states": {"open": {"next": ["missing"]}}}}, "unknown states"),
        ({"jobs": {"initial": "missing", "states": {"open": {}}}}, "not a state"),
    ],
)
def test_inconsistent_configs_are_refused(change: dict, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        parse({**BASE, **change})


def test_the_oauth_passphrase_hash_can_come_from_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("EXAMPLE_HASH", "scrypt$00$00")
    config = parse(
        {**BASE, "auth": {"oauth": {"enabled": True, "passphrase_hash_env": "EXAMPLE_HASH", "roles": ["planner"]}}}
    )
    assert config.oauth.passphrase_hash == "scrypt$00$00"
