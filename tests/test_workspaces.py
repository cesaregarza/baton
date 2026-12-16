"""Separate host state and shared wiki layers through the actual MCP tools."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
import wiki_support as wiki
from conftest import Host
from test_aliases import dispatch
from test_guest_posting import board, call, claim
from test_wakes import Recorder
from test_wiki_access import PAGE, every_call
from topic_grant_tools_support import refused, succeeded
from wiki_support import Caller, bound

from baton import aliases, auth, config, messages, search, wakes
from baton.config import Wake
from baton.database import connection


def workspace_host(tmp_path, name):
    made = {role: auth.new_token() for role in ("planner", "worker", "guest", "person")}
    cfg = config.parse(
        {
            "host": {"public_url": f"https://{name}.example.test"},
            "workspace": {"root": "lab", "name": name},
            "roles": {
                "planner": {"can_create_conversations": True},
                "worker": {"job_authority": False},
                "person": {"human": True},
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
        page = await call(client, north, "read_messages", role="planner")
        assert [m["text"] for m in page["messages"]][-1] == "worker, please"  # readable, and it woke no one else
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
