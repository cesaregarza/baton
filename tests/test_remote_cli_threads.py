"""The remote CLI carries a reply's thread and attention as far as an MCP client does.

`baton --host …` builds the tool call itself, so every argument the local command accepts has to be
forwarded there too, or the command reports success and the fields never reach the recipient. Synthetic
and offline: a real host on a loopback port, generic roles (`operator` is the human), throwaway tokens,
and a recording stand-in for wake delivery.
"""

from __future__ import annotations

import json
import sqlite3
import textwrap
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from conftest import free_port
from test_conversations import woken
from test_human_seat import SeatHost, local, remote

from baton import config as config_module
from baton.auth import new_token
from baton.database.store import connect

GROUP = "operator,reviewer,assistant"


@pytest.fixture
def quiet_host(tmp_path: Path) -> Iterator[SeatHost]:
    """A host where `operator` is the human and `assistant` is woken only when a message addresses it."""
    from baton.app import create_app

    port = free_port()
    tokens = {role: new_token() for role in ("operator", "reviewer", "assistant")}
    entries = "".join(
        f'[[auth.tokens]]\nname = "{role}-token"\nrole = "{role}"\nsha256 = "{digest}"\n'
        for role, (_, digest) in tokens.items()
    )
    path = tmp_path / "baton.toml"
    path.write_text(
        textwrap.dedent(f"""
        [host]
        public_url = "http://127.0.0.1:{port}"
        listen_port = {port}
        data_dir = "{tmp_path / "data"}"

        [roles.operator]
        description = "The person running this host"
        human = true

        [roles.reviewer]
        description = "An assistant woken for everything"
        [roles.reviewer.wake]
        command = ["true"]
        only_when_addressed = false

        [roles.assistant]
        description = "An assistant woken only when a message addresses it"
        can_create_conversations = true
        [roles.assistant.wake]
        command = ["true"]
        only_when_addressed = true

        [conversations]
        enabled = true
    """)
        + entries
    )
    config = config_module.load(path)
    server = uvicorn.Server(uvicorn.Config(create_app(config), host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.02)
    yield SeatHost(config, path, f"http://127.0.0.1:{port}", {role: token for role, (token, _) in tokens.items()})
    server.should_exit = True


def stored(db: sqlite3.Connection, text: str) -> list[tuple[Any, ...]]:
    rows = db.execute(
        "SELECT recipient, reply_to, attention, needs_decision, author_kind FROM messages"
        " WHERE text = ? ORDER BY recipient",
        (text,),
    ).fetchall()
    return [
        (
            row["recipient"],
            row["reply_to"],
            json.loads(row["attention"]) if row["attention"] else None,
            row["needs_decision"],
            row["author_kind"],
        )
        for row in rows
    ]


def test_a_remote_reply_keeps_its_parent_its_attention_and_its_decision_mark(quiet_host, capsys, monkeypatch) -> None:
    host = quiet_host
    code, made = local(host, capsys, "assistant", "conversation", "new", "--title", "Release plan", "--with", GROUP)
    assert code == 0, made
    conversation_id = made["conversation_id"]
    code, parent = local(
        host, capsys, "reviewer", "message", "--conversation", conversation_id, "--text", "which release?"
    )
    assert code == 0, parent
    assert woken(host.config) == []  # the quiet role is not woken by a message that names nobody

    code, sent = remote(
        host,
        capsys,
        monkeypatch,
        "message",
        "--conversation",
        conversation_id,
        "--text",
        "the next one",
        "--reply-to",
        parent["message_id"],
        "--attention",
        "assistant",
        "--needs-decision",
    )
    assert code == 0 and sent["created"] is True, sent

    db = connect(host.config.db_path)
    try:
        # Only the agent it names receives it. The reviewer's old `only_when_addressed = false` asks for a wake
        # per message it receives, and never creates a delivery.
        assert stored(db, "the next one") == [("assistant", parent["message_id"], ["assistant"], 1, "human")]
    finally:
        db.close()

    # The quiet role is woken exactly once, from its first unread, and not again.
    calls = woken(host.config)
    assert sorted((call["role"], call["first_unread_seq"]) for call in calls) == [("assistant", 1)]
    assert woken(host.config) == []

    code, page = remote(host, capsys, monkeypatch, "conversation", "history", conversation_id)
    assert code == 0, page
    [answer] = [message for message in page["messages"] if message["text"] == "the next one"]
    assert answer["reply_to"] == {"message_id": parent["message_id"], "seq": 1}
    assert (answer["attention"], answer["needs_decision"], answer["author_kind"]) == (["assistant"], True, "human")


def test_a_remote_reply_names_several_roles_for_attention(quiet_host, capsys, monkeypatch) -> None:
    host = quiet_host
    code, made = local(host, capsys, "assistant", "conversation", "new", "--title", "t", "--with", GROUP)
    assert code == 0, made
    code, sent = remote(
        host,
        capsys,
        monkeypatch,
        "message",
        "--conversation",
        made["conversation_id"],
        "--text",
        "both of you",
        "--attention",
        "reviewer,assistant",
    )
    assert code == 0 and sent["created"] is True, sent
    db = connect(host.config.db_path)
    try:
        assert stored(db, "both of you") == [
            ("assistant", None, ["reviewer", "assistant"], 0, "human"),
            ("reviewer", None, ["reviewer", "assistant"], 0, "human"),
        ]
    finally:
        db.close()


def test_the_remote_cli_still_gets_the_hosts_refusals_for_the_three(quiet_host, capsys, monkeypatch) -> None:
    """Forwarding them must not slip past the host's rules: a direct send carries none of the three."""
    host = quiet_host
    code, made = local(host, capsys, "assistant", "conversation", "new", "--title", "t", "--with", GROUP)
    assert code == 0, made
    for argv in (("--reply-to", "msg_nonexistent"), ("--attention", "reviewer"), ("--needs-decision",)):
        code, refused = remote(host, capsys, monkeypatch, "message", "--to", "reviewer", "--text", "x", *argv)
        assert (code, refused["error"]) == (1, "invalid_request"), (argv, code, refused)
    code, refused = remote(
        host,
        capsys,
        monkeypatch,
        "message",
        "--conversation",
        made["conversation_id"],
        "--text",
        "x",
        "--attention",
        "nobody",
    )
    assert (code, refused["error"]) == (1, "unknown_role"), refused
    code, refused = remote(
        host,
        capsys,
        monkeypatch,
        "message",
        "--conversation",
        made["conversation_id"],
        "--text",
        "x",
        "--reply-to",
        "msg_nonexistent",
    )
    assert (code, refused["error"]) == (1, "invalid_request"), refused
    db = connect(host.config.db_path)
    try:
        assert db.execute("SELECT COUNT(*) FROM posts WHERE text = 'x'").fetchone()[0] == 0
    finally:
        db.close()


def test_local_and_remote_context_keep_paired_forward_cursors(quiet_host, capsys, monkeypatch) -> None:
    host = quiet_host
    code, made = local(host, capsys, "assistant", "conversation", "new", "--title", "Context", "--with", GROUP)
    assert code == 0, made
    conversation_id = made["conversation_id"]
    for number in range(1, 4):
        assert (
            local(host, capsys, "reviewer", "message", "--conversation", conversation_id, "--text", f"post {number}")[0]
            == 0
        )
    code, first = local(host, capsys, "assistant", "conversation", "context", conversation_id, "--limit", "1")
    assert code == 0, first
    assert (first["head_seq"], first["covered_through_seq"], first["fallback"]) == (3, 0, "search_disabled")
    assert [item["seq"] for item in first["messages"]] == [1]
    assert first["continuation"] == {"after_seq": 1, "through_seq": 3}
    # The remote CLI must forward the producer and both cursor fields all the way through MCP.
    code, second = remote(
        host,
        capsys,
        monkeypatch,
        "conversation",
        "context",
        conversation_id,
        "--producer",
        "alpha",
        "--limit",
        "1",
        "--after-seq",
        "1",
        "--through-seq",
        "3",
    )
    assert code == 0, second
    assert [item["seq"] for item in second["messages"]] == [2]
    assert second["summary"] is None and second["covered_through_seq"] is None
    assert second["continuation"] == {"after_seq": 2, "through_seq": 3}
    code, refused = remote(host, capsys, monkeypatch, "conversation", "context", conversation_id, "--after-seq", "2")
    assert code == 1 and refused["error"] == "invalid_request"


def test_remote_resolution_is_refused_before_sending_to_a_host_that_does_not_offer_it(capsys, monkeypatch) -> None:
    """A host from before `resolution` drops the argument and stores an ordinary post.

    The stand-in below is such a host as an MCP client sees it. An explicit action is never sent to it. An
    ordinary send still goes through. A host that offers the argument and answers without the action is
    reported as an error too.
    """
    import contextlib
    from types import SimpleNamespace

    import mcp
    import mcp.client.streamable_http as transport

    offered = {"text": {}, "conversation_id": {}, "reply_to": {}, "request_id": {}}
    new, lead, elsewhere = ("msg_" + pair * 8 for pair in ("ab", "cd", "ef"))
    receipt = {"message_id": new, "conversation_id": "conv_x", "seqs": {}, "created": True}
    receipt["request_id"] = "20261220T000000Z-0123456789ab"
    sent: list[dict[str, Any]] = []

    class OlderHost:
        def __init__(self, _transport: Any) -> None:
            pass

        async def __aenter__(self) -> OlderHost:
            return self

        async def __aexit__(self, *_error: Any) -> None:
            return None

        async def list_tools(self) -> Any:
            tool = SimpleNamespace(name="send_message", input_schema={"properties": offered})
            return SimpleNamespace(tools=[tool])

        async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
            sent.append(arguments)
            return SimpleNamespace(content=[], structured_content=dict(receipt), is_error=False)

    monkeypatch.setattr(mcp, "Client", OlderHost)
    monkeypatch.setattr(transport, "streamable_http_client", lambda *_args, **_kwargs: contextlib.nullcontext())
    host = SimpleNamespace(base="http://127.0.0.1:9", tokens={"operator": "synthetic-token"})
    reply = ("message", "--conversation", "conv_x", "--text", "settled", "--reply-to", lead)

    code, refused = remote(host, capsys, monkeypatch, *reply, "--resolution", "resolve")
    assert (code, refused["error"]) == (1, "unsupported_by_host") and "Nothing was sent" in refused["detail"], refused
    assert sent == []
    code, ordinary = remote(host, capsys, monkeypatch, *reply)
    assert code == 0 and ordinary == receipt and "resolution" not in sent[0], ordinary

    # A host that offers the argument must also name the action in its receipt, the same one on the same post.
    offered["resolution"] = {}
    for answered in (
        {},
        {"resolution": {"action": "reopen", "message_id": lead}},
        {"resolution": {"action": "resolve", "message_id": elsewhere}},
    ):
        receipt.pop("resolution", None)
        receipt.update(answered)
        code, refused = remote(host, capsys, monkeypatch, *reply, "--resolution", "resolve")
        assert (code, refused["error"]) == (1, "resolution_not_recorded"), refused
        assert new in refused["detail"]
    receipt["resolution"] = {"action": "resolve", "message_id": lead}
    code, settled = remote(host, capsys, monkeypatch, *reply, "--resolution", "resolve")
    assert code == 0 and settled == receipt and sent[-1]["resolution"] == "resolve", settled

    # `--resolution-seen` is a condition, and a host from before it would take the step without one. It is
    # never sent to such a host, and a receipt that does not repeat it is an error.
    conditional, calls = (*reply, "--resolution", "resolve", "--resolution-seen", lead), len(sent)
    code, refused = remote(host, capsys, monkeypatch, *conditional)
    assert (code, refused["error"]) == (1, "unsupported_by_host") and "resolution_seen" in refused["detail"], refused
    assert len(sent) == calls
    offered["resolution_seen"] = {}
    for answered in ({}, {"seen": elsewhere}):
        receipt["resolution"] = {"action": "resolve", "message_id": lead, **answered}
        code, refused = remote(host, capsys, monkeypatch, *conditional)
        assert (code, refused["error"]) == (1, "resolution_not_recorded"), refused
        assert "resolution_seen" in refused["detail"] and new in refused["detail"]
    receipt["resolution"] = {"action": "resolve", "message_id": lead, "seen": lead}
    code, settled = remote(host, capsys, monkeypatch, *conditional)
    assert code == 0 and settled == receipt and sent[-1]["resolution_seen"] == lead, settled
    # The open list's activity order is never asked of a host that does not offer it.
    code, refused = remote(host, capsys, monkeypatch, "conversation", "open-posts", "--order", "activity")
    assert (code, refused["error"]) == (1, "unsupported_by_host") and "order" in refused["detail"], refused
    del receipt["resolution"]

    # `--reference` is held to the same two checks: never sent to a host that does not offer it, and refused as
    # an error when the receipt does not repeat the links sent.
    link, calls = ("--reference", f"review:{lead}"), len(sent)
    code, refused = remote(host, capsys, monkeypatch, *reply, *link)
    assert (code, refused["error"]) == (1, "unsupported_by_host") and "references" in refused["detail"], refused
    assert len(sent) == calls
    offered["references"] = {}
    for answered in (None, [{"kind": "correction", "message_id": lead}]):
        receipt["references"] = answered
        code, refused = remote(host, capsys, monkeypatch, *reply, *link)
        assert (code, refused["error"]) == (1, "references_not_recorded"), refused
        assert new in refused["detail"]
    receipt["references"] = [{"kind": "review", "message_id": lead}]
    code, linked = remote(host, capsys, monkeypatch, *reply, *link)
    assert code == 0 and linked == receipt and sent[-1]["references"] == receipt["references"], linked


def test_local_and_remote_commands_open_find_page_and_resolve_a_post(quiet_host, capsys, monkeypatch) -> None:
    """`--resolution` and `conversation open-posts` do the same through a local database and through a host."""
    host = quiet_host
    code, made = local(host, capsys, "assistant", "conversation", "new", "--title", "Leads", "--with", GROUP)
    assert code == 0, made
    conversation_id = made["conversation_id"]

    def post(role: str, text: str, *flags: str) -> dict[str, Any]:
        code, sent = local(host, capsys, role, "message", "--conversation", conversation_id, "--text", text, *flags)
        assert code == 0, sent
        return sent

    lead = post("reviewer", "source found, page two fails", "--resolution", "open")
    assert lead["resolution"] == {"action": "open", "message_id": lead["message_id"]}
    later = post("assistant", "a second lead", "--resolution", "open")

    code, first = remote(host, capsys, monkeypatch, "conversation", "open-posts", "--limit", "1")
    assert code == 0 and [found["message_id"] for found in first["posts"]] == [later["message_id"]], first
    cursor = first["next_cursor"]
    code, second = remote(
        host,
        capsys,
        monkeypatch,
        "conversation",
        "open-posts",
        conversation_id,
        "--limit",
        "1",
        "--before",
        cursor["at"],
        cursor["message_id"],
    )
    assert code == 0 and [found["message_id"] for found in second["posts"]] == [lead["message_id"]], second
    assert second["next_cursor"] is None

    code, settled = remote(
        host,
        capsys,
        monkeypatch,
        "message",
        "--conversation",
        conversation_id,
        "--text",
        "checked against the mirror",
        "--reply-to",
        lead["message_id"],
        "--resolution",
        "resolve",
    )
    assert code == 0 and settled["resolution"] == {"action": "resolve", "message_id": lead["message_id"]}, settled
    code, left = local(host, capsys, "assistant", "conversation", "open-posts", conversation_id)
    assert code == 0 and [found["message_id"] for found in left["posts"]] == [later["message_id"]], left
    code, page = local(host, capsys, "reviewer", "conversation", "history", conversation_id)
    state = page["messages"][0]["resolution"]
    assert (state["state"], state["by"]["from_role"], state["by"]["message_id"]) == (
        "resolved",
        "operator",
        settled["message_id"],
    )
    # A reopening that names the step it answers is taken, and the post then comes first by activity through
    # both paths. The default order is as it was.
    answer = ("message", "--conversation", conversation_id, "--reply-to", lead["message_id"])
    reopen = ("--text", "page two still fails", "--resolution", "reopen", "--resolution-seen", settled["message_id"])
    code, again = local(host, capsys, "reviewer", *answer, *reopen)
    assert code == 0, again
    assert again["resolution"] == {"action": "reopen", "message_id": lead["message_id"], "seen": settled["message_id"]}
    by_activity = ("conversation", "open-posts", "--order", "activity")
    for code, found in (
        local(host, capsys, "assistant", *by_activity),
        remote(host, capsys, monkeypatch, *by_activity),
    ):
        assert code == 0, found
        assert [post["message_id"] for post in found["posts"]] == [lead["message_id"], later["message_id"]], found
    code, found = remote(host, capsys, monkeypatch, "conversation", "open-posts")
    assert code == 0 and [post["message_id"] for post in found["posts"]] == [later["message_id"], lead["message_id"]]
    # A close based on the earlier read is refused through the host. One that names the reopening is taken.
    close = (*answer, "--text", "page two checked", "--resolution", "resolve", "--resolution-seen")
    code, refused = remote(host, capsys, monkeypatch, *close, settled["message_id"])
    assert (code, refused["error"]) == (1, "invalid_request") and "resolution_seen" in refused["detail"], refused
    code, closed = remote(host, capsys, monkeypatch, *close, again["message_id"])
    assert code == 0 and closed["resolution"]["seen"] == again["message_id"], closed
    # A direct message takes no resolution through either path.
    code, refused = local(
        host, capsys, "reviewer", "message", "--to", "assistant", "--text", "x", "--resolution", "open"
    )
    assert (code, refused["error"]) == (1, "invalid_request"), refused
    code, refused = remote(
        host, capsys, monkeypatch, "message", "--to", "reviewer", "--text", "x", "--resolution", "open"
    )
    assert (code, refused["error"]) == (1, "invalid_request"), refused


def test_local_and_remote_commands_send_references_and_list_them_from_a_target(quiet_host, capsys, monkeypatch) -> None:
    """`--reference` and `conversation references` do the same through a local database and through a host."""
    host = quiet_host
    code, made = local(host, capsys, "assistant", "conversation", "new", "--title", "Totals", "--with", GROUP)
    assert code == 0, made
    conversation_id = made["conversation_id"]

    def post(role: str, text: str, *flags: str) -> dict[str, Any]:
        code, sent = local(host, capsys, role, "message", "--conversation", conversation_id, "--text", text, *flags)
        assert code == 0, sent
        return sent

    a = post("assistant", "A: which year?")
    b = post("assistant", "B: the 2024 total is 41")
    c = post("assistant", "C: the 2023 total is 38")
    links = [{"kind": "review", "message_id": b["message_id"]}, {"kind": "correction", "message_id": c["message_id"]}]
    flags = ("--reference", f"review:{b['message_id']}", "--reference", f"correction:{c['message_id']}")

    code, answer = remote(
        host,
        capsys,
        monkeypatch,
        "message",
        "--conversation",
        conversation_id,
        "--text",
        "2024. B matches. C should read 39.",
        "--reply-to",
        a["message_id"],
        *flags,
    )
    assert code == 0 and answer["references"] == links, answer
    direct = post("reviewer", "B matches the mirror too", "--reference", f"review:{b['message_id']}")
    assert direct["references"] == links[:1]

    code, first = remote(host, capsys, monkeypatch, "conversation", "references", b["message_id"], "--limit", "1")
    assert code == 0 and [found["message_id"] for found in first["references"]] == [answer["message_id"]], first
    code, second = local(
        host,
        capsys,
        "assistant",
        "conversation",
        "references",
        b["message_id"],
        "--limit",
        "1",
        "--after-seq",
        str(first["next_seq"]),
    )
    assert code == 0 and [found["message_id"] for found in second["references"]] == [direct["message_id"]], second
    assert second["next_seq"] is None
    code, corrected = local(host, capsys, "reviewer", "conversation", "references", c["message_id"])
    assert [(found["kind"], found["from_role"]) for found in corrected["references"]] == [("correction", "operator")]
    code, page = local(host, capsys, "reviewer", "conversation", "history", conversation_id)
    assert [link["seq"] for link in page["messages"][3]["references"]] == [2, 3]

    # A malformed flag, a refused target and a direct message fail the same way through either path.
    for bad in ("approval:" + b["message_id"], b["message_id"], "review:", "review:msg_0000000000000000"):
        flags = ("message", "--conversation", conversation_id, "--text", "x", "--reference", bad)
        code, refused = local(host, capsys, "reviewer", *flags)
        assert (code, refused["error"]) == (1, "invalid_request"), (bad, refused)
        code, refused = remote(host, capsys, monkeypatch, *flags)
        assert (code, refused["error"]) == (1, "invalid_request"), (bad, refused)
    direct_flags = ("message", "--to", "reviewer", "--text", "x", "--reference", f"review:{b['message_id']}")
    code, refused = remote(host, capsys, monkeypatch, *direct_flags)
    assert (code, refused["error"]) == (1, "invalid_request"), refused
    code, page = local(host, capsys, "reviewer", "conversation", "history", conversation_id)
    assert len(page["messages"]) == 5
