from __future__ import annotations

import pytest

from baton.config import DEFAULT_JOB_STATES, ConfigError, parse

BASE = {"host": {"public_url": "https://baton.example.test/"}, "roles": {"planner": {}, "worker": {}}}


def test_workspace_owns_the_whole_host_state_directory(tmp_path):
    for name in ("research", "research-2"):
        cfg = parse({**BASE, "workspace": {"name": name, "root": "lab"}}, base=tmp_path)
        home = tmp_path / "lab" / "workspaces" / name
        assert cfg.db_path == home / "baton.db"
        assert {p.parent for p in (cfg.audit_path, cfg.oauth_state_path, cfg.revoked_tokens_path)} == {home}

    assert cfg.workspace.swarm_goal is None
    assert not cfg.roles["planner"].can_create_workspaces
    for role, flags in (("guest", {}), ("screen", {"display_only": True}), ("planner", {"can_create_workspaces": 1})):
        roles = {role: {"can_create_workspaces": True, **flags}}
        with pytest.raises(ConfigError, match="can_create_workspaces"):
            parse({**BASE, "workspace": {"root": "lab", "name": "one"}, "roles": roles}, base=tmp_path)
    with pytest.raises(ConfigError, match="can_create_workspaces"):
        parse({**BASE, "roles": {"planner": {"can_create_workspaces": True}}}, base=tmp_path)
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


def test_workspace_profiles_are_strict_and_only_assignable_to_guest_launchers(tmp_path):
    path = tmp_path / "jobs.yaml"
    token = {"role": "guest", "sha256": "1" * 64, "swarm_profile": "lead"}
    host = {
        **BASE,
        "roles": {"guest": {}, "planner": {}},
        "workspace": {"name": "north", "root": "lab", "swarm_profiles": path.name},
        "auth": {"tokens": [token]},
    }
    invalid = [
        "kind: ephemeral",
        "profiles: []",
        "profiles: {lead: {tier: 1, kind: ephemeral}}",
        "profiles: {lead: {tier: 1}, other: {tier: 2, kind: persistent}}",
        "profiles: {lead: {tier: 1, tier: 2}}",
        "profiles: {lead: {tier: 1}, lead: {tier: 2}}",
        "profiles: {lead: {tier: true}}",
        "profiles: {lead: {tier: 1, reasoning: all}}",
        "profiles: {lead: {tier: 1, limits: {writes_per_hour: unlimited}}}",
        "profiles: {lead: &lead {tier: 1}, other: *lead}",
        "profiles: {lead: !!python/object:unknown {}}",
    ]
    for bad in ("0", "-1", "010", "2:00", "false", "true", "1.5", "'2'", "null", "off", "[]", "infinite", "2147483648"):
        invalid.append(f"profiles: {{lead: {{tier: 1, limits: {{reads_per_hour: {bad}}}}}}}")
    for document in invalid:
        path.write_text(document)
        with pytest.raises(ConfigError):
            parse(host, base=tmp_path)
    path.write_text("profiles: {lead: {tier: 1}}")
    assert parse(host, base=tmp_path).tokens[0].swarm_profile == "lead"
    for change in ({"role": "planner"}, {"swarm_profile": "missing"}, {"swarm_profile": None}):
        with pytest.raises(ConfigError, match="swarm_profile"):
            parse({**host, "auth": {"tokens": [token | change]}}, base=tmp_path)
