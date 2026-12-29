"""Separate host state and shared wiki layers through the actual MCP tools."""

from __future__ import annotations

import fcntl
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
import wiki_support as wiki
from conftest import Host
from server_support import running_host
from test_aliases import dispatch, rpc
from test_cli import run
from test_guest_posting import board, call, claim
from test_wakes import Recorder
from test_wiki_access import PAGE, every_call
from topic_grant_tools_support import refused, succeeded
from wiki_support import Caller, bound

from baton import aliases, auth, config, datadir, messages, search, wakes, workspaces
from baton.config import Wake
from baton.database import connection
from baton.errors import WorkspaceExists
from baton.wiki import pages as wiki_pages

PRICING = "restaurants/pricing"
UPKEEP = "restaurants/upkeep"
LINK_RULES = {
    "general": "a general page links only to general pages",
    "workspace": "a workspace page links only to general pages and its own workspace's pages",
    "operator": "an operator page links only to general and operator pages",
}


def workspace_host(tmp_path, name, *, creators=()):
    made = {role: auth.new_token() for role in ("planner", "worker", "guest", "person")}
    cfg = config.parse(
        {
            "host": {"public_url": f"https://{name}.example.test"},
            "workspace": {"root": "lab", "name": name},
            "roles": {
                "planner": {"can_create_conversations": True, "can_create_workspaces": "planner" in creators},
                "worker": {"job_authority": False},
                "person": {"human": True, "can_create_workspaces": "person" in creators},
                "guest": {"can_view_all_conversations": True},
            },
            "auth": {"tokens": [{"role": role, "sha256": entry[1]} for role, entry in made.items()]},
            "conversations": {"enabled": True},
            "search": {"enabled": True},
            "wiki": {"enabled": True},
            "for_you": {"enabled": True},
        },
        base=tmp_path,
    )
    assert cfg.data_dir == tmp_path / "lab" / "workspaces" / name
    return Host(cfg, {role: entry[0] for role, entry in made.items()})


def test_create_workspace_uses_effective_role_and_keeps_the_original_connection(tmp_path, caplog):
    host = workspace_host(tmp_path, "north")
    parent = host.config.data_dir.parent

    async def tools(client):
        result = await rpc(client, host, "tools/list", {}, role="planner")
        return {tool["name"]: tool for tool in result["result"]["tools"]}

    async def disabled(client):
        assert "create_workspace" not in await tools(client)

    dispatch(host, disabled)
    host = workspace_host(tmp_path, "north", creators=("planner",))
    with connection(host.config.db_path) as db:
        aliases.arm_enrol(db, host.config, "planner")

    async def create(client):
        tool = (await tools(client))["create_workspace"]
        assert not tool["annotations"]["readOnlyHint"]
        assert set(tool["inputSchema"]["properties"]) == {"workspace", "token"}
        for role in ("worker", "person", "guest"):
            refused(await call(client, host, "create_workspace", {"workspace": "south"}, role=role), "forbidden")
        guest = await bound(client, host)
        refused(await guest.call(client, "create_workspace", workspace="south"), "forbidden")
        planner = Caller(host)
        me = await planner.call(client, "whoami")
        assert me["can_create_workspaces"] and me["agent_kind"] == "persistent"
        refused(await planner.call(client, "create_workspace", workspace="../bad"), "invalid_request")
        for option in ({"root": str(tmp_path)}, {"port": 9777}, {"swarm": False}):
            rejection = refused(
                await planner.call(client, "create_workspace", workspace="south", **option), "invalid_request"
            )
            assert str(tmp_path) not in str(rejection)
        assert not (parent / "south").exists() and not (parent.parent / "bad").exists()
        result = succeeded(await planner.call(client, "create_workspace", workspace="south"))
        assert result["created"] and result["workspace"] == "south" and str(tmp_path) not in json.dumps(result)
        assert (await planner.call(client, "whoami"))["workspace"] == "north"
        refused(await planner.call(client, "create_workspace", workspace="south"), "workspace_exists")
        enrolled = await planner.call(client, "claim_alias", name="planner", passphrase=wiki.PASSPHRASE)
        mapped = Caller(host, "guest", enrolled["binding_token"])
        succeeded(await mapped.call(client, "create_workspace", workspace="east"))
        with connection(host.config.db_path) as db:
            aliases.unmap_alias(db, "planner")
        refused(await mapped.call(client, "create_workspace", workspace="west"), "forbidden")
        # An operator needs a local diagnostic for unsafe storage. A remote caller never gets the path.
        profile = parent / "east" / "baton.toml"
        profile.chmod(0o644)
        failure = refused(await planner.call(client, "create_workspace", workspace="west"), "workspace_unavailable")
        assert str(tmp_path) not in json.dumps(failure)
        assert str(profile) in caplog.text and "permissions" in caplog.text
        assert not (parent / "west").exists()
        profile.chmod(0o600)

    dispatch(host, create)
    for name in ("east", "south"):
        child = config.load(parent / name / "baton.toml")
        assert child.db_path.is_file() and not child.tokens and not child.roles["planner"].can_create_workspaces
        assert not child.wiki.enabled and not child.search.enabled and not child.oauth.enabled
    lines = [json.loads(line) for line in host.config.audit_path.read_text().splitlines()]
    assert [
        (line["credential_role"], line["role"], line["workspace"])
        for line in lines
        if line["tool"] == "create_workspace" and line["outcome"] == "ok"
    ] == [("planner", "planner", "south"), ("guest", "planner", "east")]


def test_person_can_create_remotely_but_cannot_direct_host_files_or_list_other_hosts(
    tmp_path, host_listener, capsys, monkeypatch
):
    host = workspace_host(tmp_path, "north", creators=("person",))
    port = host_listener.getsockname()[1]
    host.config = replace(host.config, public_url=f"http://127.0.0.1:{port}", listen_port=port)
    monkeypatch.setenv("BATON_HOST", host.config.public_url)
    monkeypatch.setenv("BATON_TOKEN", host.tokens["person"])
    monkeypatch.delenv("BATON_TOKEN_COMMAND", raising=False)
    monkeypatch.setenv("BATON_CONFIG", str(tmp_path / "missing.toml"))
    create = ("workspace", "create", "pilot")
    with running_host(host.config, host_listener):
        for flags in (("--root", str(tmp_path / "other")), ("--port", "9010"), ("--swarm",)):
            assert run(capsys, *create, *flags)[0] == 2
        assert run(capsys, "--config", str(tmp_path / "local.toml"), *create)[0] == 2
        assert run(capsys, "workspace", "list")[0] == 2
        code, result = run(capsys, *create)
        assert code == 0 and result["workspace"] == "pilot" and "config" not in result and "token" not in result
        assert run(capsys, *create)[1]["error"] == "workspace_exists"
    assert not (tmp_path / "other").exists()
    assert (host.config.data_dir.parent / "pilot" / "baton.db").is_file()


def test_creation_refuses_unsafe_paths_and_failed_setup_leaves_the_name_free(tmp_path, monkeypatch):
    root = tmp_path / "projects"
    parent = root / "workspaces"
    for name, port in (("../escape", None), ("/tmp", None), ("upperCase", None), ("test", True), ("test", 65536)):
        with pytest.raises(config.ConfigError):
            workspaces.create_workspace(name, root=root, port=port)
        assert not root.exists()
    parent.mkdir(parents=True)
    (parent / "empty").mkdir()
    (parent / "link").symlink_to(tmp_path / "missing")
    for name in ("empty", "link"):
        with pytest.raises(WorkspaceExists):
            workspaces.create_workspace(name, root=root)
    assert (parent / "link").is_symlink() and not (tmp_path / "missing").exists()
    assert not list((parent / "empty").iterdir())

    def fail(path):
        raise OSError(f"Cannot write to {path}")

    with monkeypatch.context() as patch:
        patch.setattr(workspaces, "connection", fail)
        with pytest.raises(config.ConfigError):
            workspaces.create_workspace("retry", root=root)
        assert {p.name for p in parent.iterdir()} == {"link", "empty"}
    assert config.load(workspaces.create_workspace("retry", root=root)).db_path.is_file()


def test_remote_creation_returns_busy_while_another_creator_holds_the_lock(tmp_path):
    host = workspace_host(tmp_path, "north", creators=("planner",))
    parent = host.config.data_dir.parent

    async def blocked(client):
        planner = Caller(host)
        refused(await planner.call(client, "create_workspace", workspace="south"), "workspace_busy")
        assert (await Caller(host, "worker").call(client, "whoami"))["workspace"] == "north"

    with ThreadPoolExecutor() as pool, datadir.checked_parent(parent, create=True) as fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        pool.submit(dispatch, host, blocked).result(timeout=4)
        assert not (parent / "south").exists()
    workspaces.create_for_role(host.config, "planner", "south")
    assert (parent / "south" / "baton.db").exists()


def test_next_creator_reclaims_only_abandoned_baton_staging_directories(tmp_path):
    script = """
import os, sys
from baton import workspaces
from baton.database import connection

def interrupted(path):
    with connection(path):
        os._exit(47)

workspaces.connection = interrupted
workspaces.create_workspace("north", root=sys.argv[1], port=9090)
"""
    assert subprocess.run([sys.executable, "-c", script, str(tmp_path)], timeout=30).returncode == 47
    parent = tmp_path / "workspaces"
    (abandoned,) = parent.iterdir()
    assert (abandoned / "north" / "baton.db").is_file() and not (parent / "north").exists()
    unrelated = parent / ".create-baton-keep"
    unrelated.mkdir(mode=0o700)
    saved = unrelated / "baton.db"
    saved.write_bytes(b"unrelated")
    (parent / ".create-baton-link").symlink_to(unrelated)
    path = workspaces.create_workspace("north", root=tmp_path, port=9090)
    assert config.load(path).db_path.is_file() and not abandoned.exists()
    assert saved.read_bytes() == b"unrelated" and (parent / ".create-baton-link").is_symlink()


def test_concurrent_creators_claim_a_name_once_and_choose_distinct_ports(tmp_path):
    def create(name):
        try:
            return config.load(workspaces.create_workspace(name, root=tmp_path)).listen_port
        except WorkspaceExists:
            return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        ports = list(pool.map(create, ["north", "south", "north", "east"]))
    assert ports.count(None) == 1 and len(set(ports)) == 4
    assert {p.name for p in (tmp_path / "workspaces").iterdir()} == {"north", "south", "east"}


def test_shared_edits_and_restores_distinguish_the_same_role_on_two_hosts(tmp_path):
    north, south = (workspace_host(tmp_path, name) for name in ("north", "south"))
    edit_id, restore_id = wiki.request_id(), wiki.request_id()

    async def write(client):
        planner = Caller(north)
        succeeded(await planner.edit(client, PAGE, "One", 0, layer="general", request_id=edit_id))
        succeeded(await planner.restore(client, PAGE, 1, 1, layer="general", request_id=restore_id))

    async def other_host(client):
        planner = Caller(south)
        refused(
            await planner.edit(client, PAGE, "One", 0, layer="general", request_id=edit_id),
            "idempotency_conflict",
        )
        refused(
            await planner.restore(client, PAGE, 1, 1, layer="general", request_id=restore_id),
            "idempotency_conflict",
        )
        edit = succeeded(await planner.edit(client, PAGE, "Two", 2, layer="general"))
        assert edit["author"] == {"role": "planner", "workspace": "south"}

    async def retry(client):
        planner = Caller(north)
        replay = await planner.restore(client, PAGE, 1, 1, layer="general", request_id=restore_id)
        assert not replay["created"] and replay["revision"] == 2
        history = await planner.call(client, "wiki_history", path=PAGE, layer="general")
        assert [r["author"]["workspace"] for r in history["revisions"]] == ["north", "north", "south"]

    dispatch(north, write)
    dispatch(south, other_host)
    dispatch(north, retry)


def test_unusable_shared_store_is_audited_without_exposing_a_path_or_using_local_data(tmp_path):
    host = workspace_host(tmp_path, "north")
    directory = tmp_path / "lab" / "wiki"

    async def scenario(client):
        directory.mkdir()
        directory.chmod(0o770)
        planner = Caller(host)
        denied = refused(await planner.edit(client, PAGE, "One", 0, layer="general"), "wiki_unavailable")
        assert str(tmp_path) not in str(denied)
        audit = json.loads(host.config.audit_path.read_text().splitlines()[-1])
        assert audit["layer"] == "general" and audit["outcome"] == "wiki_unavailable"
        refused(await planner.call(client, "read_wiki", path=PAGE), "unknown_wiki_page")

    dispatch(host, scenario)


def test_workspace_identity_messages_and_bindings_survive_restart_without_crossing_hosts(tmp_path):
    first, second = (workspace_host(tmp_path, name) for name in ("north", "south"))
    stored = {}

    async def post(client):
        cid = await board(client, first)
        guest = await claim(client, first)
        stored.update(token=guest["binding_token"], cid=cid)
        with connection(first.config.db_path) as db, db.transaction():
            for n in range(500):
                messages.Post(sender="planner", text=str(n)).deliver(db, ["worker"])
        request = {
            "token": stored["token"],
            "conversation_id": cid,
            "text": "northern canary",
            "attention": ["planner", "worker"],  # what puts it in the agents' mailboxes
            "request_id": messages.new_request_id(),
        }
        result = await call(client, first, "send_message", request)
        assert result["created"]
        stored["request"] = request
        stored["message"] = result["message_id"]
        other = await claim(client, first, "reader")
        feed = await call(client, first, "read_for_you", {"token": other["binding_token"]})
        assert feed["new"] == 1 and "northern canary" in feed["threads"][0]["posts"][0]
        me = await call(client, first, "whoami", {"token": stored["token"]})
        assert (me["workspace"], me["agent_kind"]) == ("north", "ephemeral")
        job = await call(client, first, "create_job", {"title": "North only"}, role="planner")
        stored["job"] = {"job_id": job["job_id"]}

    async def isolated(client):
        guest = await claim(client, second)
        assert guest["effective_role"] == "guest"
        assert (await call(client, second, "whoami", {"token": stored["token"]}))["error"] == "forbidden"
        feed = await call(client, second, "read_for_you", {"token": guest["binding_token"]})
        assert feed == {"new": 0}
        assert not (await call(client, second, "search", {"query": "canary"}))["hits"]
        assert not (await call(client, second, "list_conversations"))["conversations"]
        refused(await call(client, second, "get_job", stored["job"], role="planner"), "unknown_job")
        assert not (await call(client, second, "read_messages", role="worker"))["messages"]
        assert "error" in await call(client, second, "read_history", {"conversation_id": stored["cid"]})

    async def resume(client):
        history = await call(
            client, first, "read_history", {"conversation_id": stored["cid"], "token": stored["token"]}
        )
        assert [m["message_id"] for m in history["messages"]] == [stored["message"]]
        retry = await call(client, first, "send_message", stored["request"])
        assert not retry["created"] and retry["message_id"] == stored["message"]
        for remaining in (401, 301, 201, 101, 1, 0):
            page = await call(client, first, "read_messages", {"limit": 100}, role="worker")
            assert page["unread"] == remaining
        assert [m["message_id"] for m in page["messages"]] == [stored["message"]]
        assert (await call(client, first, "read_messages", role="planner"))["messages"][0]["text"] == "northern canary"
        assert (await call(client, first, "get_job", stored["job"], role="planner"))["title"] == "North only"

    dispatch(first, post)
    dispatch(second, isolated)
    dispatch(first, resume)
    dispatch(second, isolated)
    assert not first.config.db_path.samefile(second.config.db_path)


def test_a_guest_naming_an_agent_wakes_that_agent_once_on_its_own_host_and_nobody_on_another(tmp_path):
    north, south = (workspace_host(tmp_path, name) for name in ("north", "south"))
    for host in (north, south):
        roles = {
            name: replace(role, wake=Wake(command=("true",)), display_name="Wren" if name == "worker" else "")
            for name, role in host.config.roles.items()
        }
        host.config = replace(host.config, roles=roles)
    stored = {}

    def woken(host):
        recorder = Recorder()
        wakes.Dispatcher(host.config, recorder).pass_once()
        return [(c["role"], c["reason"]) for c in recorder.calls]

    async def post(client):
        cid = await board(client, north)
        guest = await claim(client, north, "wren")  # an alias that reads like the worker's display name
        stored.update(cid=cid)
        base = {"token": guest["binding_token"], "conversation_id": cid}
        for text in ("plain", "@worker and @Wren, look", '> worker wrote: "planner decides"'):
            assert (await call(client, north, "send_message", {**base, "text": text}))["created"]
        assert woken(north) == []
        # Only an enrolled participant's role name selects anyone; nothing a guest can pick stands in for it.
        for names in (["Wren"], ["wren"], ["guest"], ["person"]):
            refusal = await call(client, north, "send_message", {**base, "text": "x", "attention": names})
            assert refusal["error"] in ("unknown_role", "invalid_request", "not_a_participant"), names
        refused(await call(client, north, "send_message", {**base, "text": "x", "needs_decision": True}), "forbidden")
        assert woken(north) == []

        request_id = messages.new_request_id()
        request = {**base, "text": "worker, please", "attention": ["worker", "worker"], "request_id": request_id}
        assert (await call(client, north, "send_message", request))["created"]
        assert not (await call(client, north, "send_message", request))["created"]
        assert woken(north) == [("worker", "message")]
        assert woken(north) == []
        # Readable by the planner it did not name, which it neither reached nor woke.
        assert not (await call(client, north, "read_messages", role="planner"))["messages"]
        page = await call(client, north, "read_history", {"conversation_id": cid}, role="planner")
        assert [m["text"] for m in page["messages"]][-1] == "worker, please"
        assert page["messages"][-1]["attention"] == ["worker"]

    async def elsewhere(client):
        assert woken(south) == []
        assert not (await call(client, south, "read_messages", role="worker"))["messages"]
        assert "error" in await call(client, south, "read_history", {"conversation_id": stored["cid"]})
        with connection(south.config.db_path) as db:
            assert db.execute("SELECT COUNT(*) FROM wakes").fetchone()[0] == 0

    dispatch(north, post)
    dispatch(south, elsewhere)


@pytest.mark.parametrize("scan", [False, True])
def test_shared_wikis_and_local_pages_with_the_same_path_keep_independent_revisions(tmp_path, monkeypatch, scan):
    if scan:
        monkeypatch.setattr(search, "keyword_mode", lambda *_: "like")
    north, south = (workspace_host(tmp_path, name) for name in ("north", "south"))
    request = wiki.request_id()

    async def write(client):
        planner, guest = Caller(north), await bound(client, north)
        assert (await planner.call(client, "whoami"))["wiki_layers"] == ["workspace", "general", "operator"]
        assert (await guest.call(client, "whoami"))["wiki_layers"] == ["workspace", "general"]
        succeeded(await planner.edit(client, PAGE, "North only", 0, request_id=request))
        edit = succeeded(await guest.edit(client, PAGE, "Shared notes", 0, layer="general", request_id=request))
        assert edit["author"] == {**guest.author, "workspace": "north"}
        assert not (await guest.edit(client, PAGE, "Shared notes", 0, layer="general", request_id=request))["created"]
        succeeded(await planner.edit(client, PAGE, "Operator canary", 0, layer="operator", request_id=request))
        succeeded(await planner.edit(client, "decisions", "Second canary", 0, layer="operator"))
        log = north.config.audit_path.read_text()
        assert "canary" not in log
        assert json.loads(log.splitlines()[-1])["layer"] == "operator"

    async def compare(client):
        planner, guest = Caller(south), await bound(client, south)
        person = Caller(south, "person")
        refused(await person.call(client, "read_wiki", path=PAGE, layer="operator"), "forbidden")
        succeeded(await person.call(client, "read_wiki", path=PAGE, layer="general"))
        refused(await wiki.anonymous(south).call(client, "list_wiki", layer="general"), "forbidden")
        refused(await guest.call(client, "read_wiki", path=PAGE), "unknown_wiki_page")
        succeeded(await guest.edit(client, PAGE, "South only", 0))
        assert (await guest.call(client, "read_wiki", path=PAGE, layer="general"))["body"] == "Shared notes"
        assert (await planner.call(client, "read_wiki", path=PAGE, layer="operator"))["body"] == "Operator canary"
        for layer in ("workspace", "general"):
            pages = await guest.call(client, "list_wiki", layer=layer)
            assert [p["path"] for p in pages["pages"]] == [PAGE]
            assert not (await guest.call(client, "search_wiki", query="canary", layer=layer))["hits"]
        private = await planner.call(client, "search_wiki", query="canary", layer="operator")
        assert {hit["path"] for hit in private["hits"]} == {PAGE, "decisions"}
        assert private["keyword_index"] == ("like" if scan else "fts5")
        assert (await guest.call(client, "search_wiki", query="shared", layer="general"))["hits"]
        succeeded(await guest.edit(client, PAGE, "New notes", 1, layer="general"))
        refused(await planner.edit(client, PAGE, "Stale", 1, layer="general"), "stale_revision")
        succeeded(await guest.restore(client, PAGE, 1, 2, layer="general"))
        # The same refusal for a real page, a missing page and a known request id.
        for path in (PAGE, "missing"):
            for tool, args in every_call(path):
                if tool in wiki.WRITES:
                    args["request_id"] = request
                denial = refused(await guest.call(client, tool, layer="operator", **args), "forbidden")
                assert set(denial) == {"error", "detail"}
        refused(await guest.call(client, "read_wiki", path=PAGE, since_revision=1, layer="operator"), "forbidden")
        refused(await guest.call(client, "list_wiki", after="a", layer="operator"), "forbidden")

    async def revisit(client):
        planner = Caller(north)
        assert (await planner.call(client, "read_wiki", path=PAGE))["body"] == "North only"
        for layer, current in (("workspace", 1), ("general", 3), ("operator", 1)):
            history = await planner.call(client, "wiki_history", path=PAGE, layer=layer)
            assert history["current_revision"] == current
        delta = await planner.call(client, "read_wiki", path=PAGE, layer="general", since_revision=1)
        assert delta["delta"] == "unchanged" and delta["restored_from"] == 1

    dispatch(north, write)
    dispatch(south, compare)
    dispatch(north, revisit)


def test_operator_access_follows_the_current_mapping_even_when_the_alias_keeps_its_name(tmp_path):
    host = workspace_host(tmp_path, "north")
    with connection(host.config.db_path) as db:
        aliases.arm_enrol(db, host.config, "worker")

    async def scenario(client):
        enrolled = await Caller(host, "worker").call(client, "claim_alias", name="worker", passphrase=wiki.PASSPHRASE)
        mapped = Caller(host, "guest", enrolled["binding_token"])
        me = await mapped.call(client, "whoami")
        assert (me["workspace"], me["agent_kind"]) == ("north", "persistent")
        succeeded(await mapped.edit(client, PAGE, "Decision", 0, layer="operator"))
        refused(await mapped.call(client, "create_job", title="Out of scope"), "forbidden")
        with connection(host.config.db_path) as db:
            aliases.unmap_alias(db, "worker")
        refused(await mapped.call(client, "read_wiki", path=PAGE, layer="operator"), "forbidden")
        same_name = await bound(client, host, alias="worker")
        assert (await same_name.call(client, "whoami"))["agent_kind"] == "ephemeral"
        refused(await same_name.call(client, "read_wiki", path=PAGE, layer="operator"), "forbidden")
        succeeded(await same_name.edit(client, PAGE, "Now a guest", 0, layer="general"))

    dispatch(host, scenario)


async def composed(client, caller, path=PRICING):
    """A composed read as (layer, revision, exact text) for each section, after checking its shape."""
    page = succeeded(await caller.call(client, "read_wiki", path=path, layer="composed"))
    assert set(page) == {"path", "workspace", "sections"} and page["path"] == path, page
    assert page["workspace"] == caller.host.config.workspace.name
    for section in page["sections"]:
        assert set(section) == wiki.READ_KEYS - {"path"} | {"layer"}, section
        assert section["revision"] == section["current_revision"]
    return [(section["layer"], section["revision"], section["body"]) for section in page["sections"]]


@pytest.mark.parametrize("scan", [False, True])
def test_a_page_composes_exactly_the_sections_its_reader_may_read_now(tmp_path, monkeypatch, scan):
    if scan:
        monkeypatch.setattr(search, "keyword_mode", lambda *_: "like")
    north, south = (workspace_host(tmp_path, name) for name in ("north", "south"))
    shared = ("general", 1, "Estimate prices from posted menus.")
    local = ("workspace", 1, "North observed prices.")
    edited = ("workspace", 2, "North prices rose.")
    private = ("operator", 1, "Maintain the collection canary.")
    other = ("workspace", 1, "South observed prices.")
    held = {}
    with connection(north.config.db_path) as db:
        aliases.arm_enrol(db, north.config, "worker")

    async def write(client):
        planner = Caller(north)
        # The local page exists before any shared section and stays the workspace's own.
        succeeded(await planner.edit(client, PRICING, local[2], 0))
        assert await composed(client, planner) == [local]
        succeeded(await planner.edit(client, PRICING, shared[2], 0, layer="general"))
        succeeded(await planner.edit(client, PRICING, private[2], 0, layer="operator"))
        links = f"Upkeep canary. See [[{PRICING}]] and [[general:{PRICING}]]."
        succeeded(await planner.edit(client, UPKEEP, links, 0, layer="operator"))
        enrolled = await Caller(north, "worker").call(client, "claim_alias", name="worker", passphrase=wiki.PASSPHRASE)
        held["mapped"] = Caller(north, "guest", enrolled["binding_token"])
        held["north"] = await bound(client, north)
        cursor = await held["mapped"].call(client, "list_wiki", limit=1, layer="operator")
        assert cursor["next_after"] == PRICING
        held["cursor"] = cursor["next_after"]

    async def write_south(client):
        held["south"] = await bound(client, south)
        succeeded(await held["south"].edit(client, PRICING, other[2], 0))

    async def read_north(client):
        guest = held["north"]
        assert await composed(client, guest) == [shared, held["local"]]
        page = await Caller(north).call(client, "read_wiki", path=PRICING, layer="composed")
        assert [section["author"].get("workspace") for section in page["sections"]] == ["north", None, "north"]
        assert await composed(client, Caller(north, "person")) == [shared, held["local"]]
        for agent in (Caller(north), held["mapped"]):
            assert await composed(client, agent) == [shared, held["local"], private]
        # A page only the operator layer holds is, to a guest, a page that does not exist.
        for path in (UPKEEP, "restaurants/none"):
            denial = await guest.call(client, "read_wiki", path=path, layer="composed")
            assert refused(denial, "unknown_wiki_page", wiki.no_page(path)).keys() == {"error", "detail"}
        for layer in ("workspace", "general"):
            assert not (await guest.call(client, "search_wiki", query="canary", layer=layer))["hits"]
            listed = await guest.call(client, "list_wiki", layer=layer)
            assert [page["path"] for page in listed["pages"]] == [PRICING] and listed["next_after"] is None
        found = await guest.call(client, "search_wiki", query="prices")
        assert [hit["path"] for hit in found["hits"]] == [PRICING] and "North" in found["hits"][0]["snippet"]
        assert found["keyword_index"] == ("like" if scan else "fts5")
        refused(await guest.call(client, "search_wiki", query="canary", layer="operator"), "forbidden")
        hits = (await Caller(north).call(client, "search_wiki", query="canary", layer="operator"))["hits"]
        assert {hit["path"] for hit in hits} == {PRICING, UPKEEP}
        for extra in ({"revision": 1}, {"since_revision": 1}):
            pinned = await guest.call(client, "read_wiki", path=PRICING, layer="composed", **extra)
            refused(pinned, "invalid_request", "a composed read is of current text only: read one layer for a revision")
        for tool, args in every_call(PRICING)[1:]:
            refused(await guest.call(client, tool, layer="composed", **args), "invalid_request")
        wiki.refused_by_schema(await Caller(north).call(client, "list_wiki", layer="composed"), "layer")

    async def read_south(client):
        assert await composed(client, held["south"]) == [shared, other]
        assert await composed(client, Caller(south)) == [shared, other, private]

    async def edit_local(client):
        guest, request = held["north"], wiki.request_id()
        written = succeeded(await guest.edit(client, PRICING, edited[2], 1, request_id=request))
        assert (written["revision"], written["author"]) == (2, guest.author)
        retry = await guest.edit(client, PRICING, edited[2], 1, request_id=request)
        assert not retry["created"] and retry["revision"] == 2
        refused(await Caller(north).edit(client, PRICING, "Stale", 1), "stale_revision", wiki.stale(PRICING, 2, 1))
        held["local"] = edited

    async def revoke(client):
        mapped, guest = held["mapped"], held["north"]
        assert (await mapped.call(client, "read_wiki", path=PRICING, layer="operator"))["body"] == private[2]
        with connection(north.config.db_path) as db:
            aliases.unmap_alias(db, "worker")
        # The old link target, the old cursor, an old revision and the history all close with the mapping.
        closed = [
            ("read_wiki", {"path": PRICING}),
            ("read_wiki", {"path": PRICING, "revision": 1}),
            ("read_wiki", {"path": UPKEEP, "since_revision": 1}),
            ("list_wiki", {"after": held["cursor"]}),
            ("wiki_history", {"path": UPKEEP}),
            ("search_wiki", {"query": "canary"}),
        ]
        for caller in (mapped, guest):
            for tool, args in closed:
                denial = refused(await caller.call(client, tool, layer="operator", **args), "forbidden")
                assert set(denial) == {"error", "detail"}
        assert "canary" not in json.dumps(await mapped.call(client, "read_wiki", path=PRICING, layer="composed"))
        returning = await bound(client, north, alias="worker")
        assert (await returning.call(client, "whoami"))["agent_kind"] == "ephemeral"
        assert await composed(client, returning) == [shared, edited]
        refused(await returning.call(client, "read_wiki", path=UPKEEP, layer="composed"), "unknown_wiki_page")

    held["local"] = local
    dispatch(north, write)
    dispatch(south, write_south)
    for _ in range(2):  # the second pass is a restart of both hosts
        dispatch(north, read_north)
        dispatch(south, read_south)
    dispatch(north, edit_local)
    dispatch(north, read_north)
    dispatch(south, read_south)
    dispatch(north, revoke)


def test_a_link_is_refused_unless_every_reader_of_its_section_may_read_the_target(tmp_path):
    north = workspace_host(tmp_path, "north")
    (tmp_path / "alone").mkdir(mode=0o700)
    alone = wiki.wiki_host(tmp_path / "alone")
    allowed = {
        "general": f"[[{PRICING}]] and [[general:{PAGE}]]",
        "workspace": f"[[{PAGE}]] [[general:{PAGE}]] [[workspace:{PAGE}]] [[workspace@north:{PAGE}]]",
        "operator": f"[[{PAGE}]] [[general:{PAGE}]] [[operator:decisions]]",
    }
    forbidden = {
        # The planner is a persistent agent who can read every target here. The audience decides, not the author.
        "general": [f"operator:{PAGE}", "operator:missing", f"workspace:{PAGE}", f"workspace@north:{PAGE}"],
        "workspace": [f"operator:{PAGE}", "operator:missing", f"workspace@south:{PAGE}"],
        "operator": [f"workspace:{PAGE}", f"workspace@north:{PAGE}", f"workspace@south:{PAGE}"],
    }
    old = f"See [[operator:{PAGE}]]"

    async def scenario(client):
        planner, guest = Caller(north), await bound(client, north)
        for layer in ("workspace", "operator"):
            succeeded(await planner.edit(client, PAGE, "A real target", 0, layer=layer))
        for layer, body in allowed.items():
            succeeded(await planner.edit(client, "links", body, 0, layer=layer))
            for target in forbidden[layer]:
                line = f"`[[operator:{PAGE}]]` is an example, then [[{target}]]"
                detail = f"wiki link at line 2, column {line.rindex('[[' + target) + 1}: {LINK_RULES[layer]}"
                for author in (planner, guest) if layer != "operator" else (planner,):
                    for path, expected in (("links", 1), ("fresh", 0)):
                        denial = await author.edit(client, path, f"Intro\n{line}\n", expected, layer=layer)
                        assert refused(denial, "invalid_request", detail).keys() == {"error", "detail"}
            page = await planner.call(client, "read_wiki", path="links", layer=layer)
            assert (page["current_revision"], page["body"]) == (1, body)
            listed = await planner.call(client, "list_wiki", layer=layer)
            assert "fresh" not in [entry["path"] for entry in listed["pages"]]
        literal = f"Write `[[operator:{PAGE}]]`.\n```\n[[workspace:{PAGE}]]\n```\n[[not a link]] [[Operator:x]]"
        literal += f"\n~~~\n```\n[[operator:{PAGE}]]\n~~~\n`` ` [[operator:{PAGE}]] ``"
        succeeded(await guest.edit(client, "examples", literal, 0, layer="general"))
        # Code that looks like it is still open hides no real link after it.
        real = f"[[operator:{PAGE}]]"
        unmasked = {
            f"~~~\n```\n~~~\n{real}": (4, 1),
            f"````\n```\n````\n{real}": (4, 1),
            f"```inline``` {real}": (1, 14),
            f"`` ` `` {real} `x`": (1, 9),
            f"a stray ` then {real}": (1, 16),
            f"`{real}` then {real}": (1, len(real) + 9),
        }
        for body, (line, column) in unmasked.items():
            detail = f"wiki link at line {line}, column {column}: {LINK_RULES['general']}"
            refused(await guest.edit(client, "examples", body, 1, layer="general"), "invalid_request", detail)

        # A revision older than the rule stays readable, cannot be restored, and its link opens nothing new.
        with connection(north.config.workspace.root / "wiki" / "general.db") as db:
            wiki_pages.edit(db, actor="planner", path="old-links", body=old, expected_revision=0)
        succeeded(await guest.edit(client, "old-links", "Clean", 1, layer="general"))
        denial = await planner.restore(client, "old-links", 1, 2, layer="general")
        refused(denial, "invalid_request", f"wiki link at line 1, column 5: {LINK_RULES['general']}")
        refused(await planner.restore(client, "old-links", 1, 1, layer="general"), "stale_revision")
        kept = await guest.call(client, "read_wiki", path="old-links", layer="general")
        assert (kept["current_revision"], kept["body"]) == (2, "Clean")
        assert (await guest.call(client, "read_wiki", path="old-links", revision=1, layer="general"))["body"] == old
        for path in (PAGE, "missing"):
            followed = await guest.call(client, "read_wiki", path=path, layer="operator")
            assert refused(followed, "forbidden").keys() == {"error", "detail"}
        assert succeeded(await guest.restore(client, "old-links", 2, 2, layer="general"))["restored_from"] == 2

    async def overflow(client):
        """Sections that together pass 32 KiB answer without text, and only for a reader who would get them all."""
        planner, guest, big = Caller(north), await bound(client, north), "bulk/notes"
        bodies = {layer: f"{layer} " + "é" * 5500 for layer in ("general", "workspace", "operator")}
        for layer, body in bodies.items():
            succeeded(await planner.edit(client, big, body, 0, layer=layer))
        page = succeeded(await planner.call(client, "read_wiki", path=big, layer="composed"))
        assert set(page) == {"path", "workspace", "sections", "full_read_required"} and page["full_read_required"]
        assert [(s["layer"], s["revision"], s["size"]) for s in page["sections"]] == [
            (layer, 1, len(body.encode())) for layer, body in bodies.items()
        ]
        for section in page["sections"]:
            assert set(section) == wiki.READ_KEYS - {"path", "body"} | {"layer"}
            one = await planner.call(client, "read_wiki", path=big, layer=section["layer"], revision=1)
            assert one["body"] == bodies[section["layer"]]
        # The guest's two sections fit, so the hidden third changes nothing in the answer.
        assert await composed(client, guest, big) == [(layer, 1, bodies[layer]) for layer in ("general", "workspace")]

    async def standalone(client):
        planner = Caller(alone)
        succeeded(await planner.edit(client, PAGE, f"[[{PAGE}]] [[workspace:{PAGE}]]", 0))
        for target in (f"general:{PAGE}", f"operator:{PAGE}", f"workspace@north:{PAGE}"):
            rule = "a page on a host without a named workspace links only within its own wiki"
            denial = await planner.edit(client, PAGE, f"[[{target}]]", 1)
            refused(denial, "invalid_request", f"wiki link at line 1, column 1: {rule}")
        page = succeeded(await planner.call(client, "read_wiki", path=PAGE, layer="composed"))
        assert set(page) == {"path", "sections"} and [s["revision"] for s in page["sections"]] == [1]

    dispatch(north, scenario)
    dispatch(north, overflow)
    dispatch(alone, standalone)
