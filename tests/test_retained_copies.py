# ruff: noqa: F811 - the quiet_host fixture is imported from test_remote_cli_threads
"""Retained mailbox copies: what a reader who left a conversation is still told about its board.

A copy keeps its words, its place in the mailbox and an ordinary reply's parent. It carries a tracked post's
state, a step, the reply behind a step or an explicit link only while its reader can read the board. The
low-level inbox is read with and without a config and compared with the CLI and with MCP.

Synthetic and offline: a real host on a loopback port, generic roles and throwaway tokens.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from test_conversations import mailbox, say
from test_human_seat import local, remote
from test_remote_cli_threads import quiet_host  # noqa: F401 - fixture

from baton import conversations, messages
from baton.agents import Agent
from baton.conversations import Conversation
from baton.database.store import connect

LEAD = "Found the public filing index at https://example.test/filings. The 2024 page times out."
BARE = {"resolution": None, "references": None, "referenced_by": None}


def evidence(page: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """What each message says beyond its own words: its parent and every field the board adds."""
    return {
        message["message_id"]: {"parent": message["reply_to"], **{name: message.get(name) for name in BARE}}
        for message in page
    }


def test_a_departed_readers_copies_carry_no_board_evidence_with_or_without_a_config(
    quiet_host, capsys, monkeypatch
) -> None:
    host = quiet_host
    config = host.config
    roles = config.roles
    manager = replace(config, roles={**roles, "assistant": replace(roles["assistant"], can_manage_participants=True)})
    wide = replace(config, roles={**roles, "reviewer": replace(roles["reviewer"], can_view_all_conversations=True)})
    db = connect(config.db_path)
    try:
        conversation_id = conversations.create(
            db, config, actor="assistant", title="Leads", participants=["operator", "reviewer", "assistant"]
        )["conversation_id"]
        look = {"attention": ["reviewer"]}

        def post(sender: str, text: str, **fields: Any) -> str:
            return say(db, config, sender, conversation_id, text, **look, **fields)["message_id"]

        parent = post("assistant", "an ordinary parent")
        lead = post("assistant", LEAD, reply_to=parent, resolution="open")
        settled = post("operator", "settled", reply_to=lead, resolution="resolve")
        again = post("operator", "not settled", reply_to=lead, resolution="reopen")
        plain = post("operator", "an ordinary reply", reply_to=lead)
        cited = post("operator", "the parent checks out", references=[{"kind": "review", "message_id": parent}])
        sent = [parent, lead, settled, again, plain, cited]

        def seen(page: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
            found = evidence(page)
            return {one: found[one] for one in sent}

        # A current member's copies say what the board says, whether or not the caller passes a config.
        history = conversations.history(db, "reviewer", conversation_id, config=config)["messages"]
        board = seen(history)
        seq = {message["message_id"]: message["seq"] for message in history}
        assert board[lead]["resolution"]["state"] == "open" and board[lead]["resolution"]["by"]["message_id"] == again
        assert board[lead]["parent"]["seq"] == seq[parent]
        assert (board[settled]["resolution"], board[again]["resolution"]) == (
            {"action": "resolve"},
            {"action": "reopen"},
        )
        assert board[settled]["parent"]["seq"] == board[plain]["parent"]["seq"] == seq[lead]
        assert board[cited]["references"] == [{"kind": "review", "message_id": parent, "seq": seq[parent]}]
        assert board[parent]["referenced_by"] == [{"kind": "review", "message_id": cited, "seq": seq[cited]}]
        for name, given in (("with config", config), ("without config", None)):
            copies = messages.as_page_for(db, "reviewer", mailbox(db, "reviewer"), config=given)
            assert seen(copies) == board, name
            # History pinned to an earlier position keeps the state that position had.
            thread = Conversation(db, conversation_id)
            pinned = thread.history("reviewer", config=given, through_seq=seq[settled])["messages"]
            state = seen_one(pinned, lead)["resolution"]
            assert (state["state"], state["by"]["message_id"]) == ("resolved", settled), name
            assert again not in str(pinned), name
            opened = thread.history("reviewer", config=given, through_seq=seq[lead])["messages"]
            assert seen_one(opened, lead)["resolution"] == {"state": "open"}, name

        conversations.remove(db, manager, conversation_id, "reviewer", actor="assistant")

        def departed(name: str, page: list[dict[str, Any]], kept_parent_seq: int | None) -> None:
            """Every copy is there with its words. No copy carries board evidence, and a post that carried a
            step names no parent. The ordinary reply keeps the parent this kind of read has always given it."""
            assert [message["message_id"] for message in page if message["message_id"] in sent] == sent, name
            found = seen(page)
            for one in (parent, lead, settled, again, cited):
                assert found[one] == {"parent": None, **BARE}, (name, one)
            assert found[plain] == {"parent": {"message_id": lead, "seq": kept_parent_seq}, **BARE}, name
            by_id = {message["message_id"]: message for message in page}
            assert by_id[lead]["text"] == LEAD, name
            assert lead not in str([by_id[settled], by_id[again]]), name
            assert parent not in str([by_id[lead], by_id[cited]]), name

        # The low-level read without a config. One pass hands every copy over once and moves the read position.
        without = messages.Inbox(connection=db, role="reviewer")
        taken = [event["message"] for event in without.take()["events"] if event.get("message")]
        departed("take without config", taken, seq[lead])
        drained = messages.read(db, "reviewer")
        assert (drained["messages"], drained["unread"]) == ([], 0)
        departed("read without config", messages.read(db, "reviewer", after_seq=0)["messages"], seq[lead])
        # A page still ends at its limit and continues from its last position.
        first = messages.read(db, "reviewer", after_seq=0, limit=2)
        assert [message["message_id"] for message in first["messages"]] == sent[:2]
        assert first["next_seq"] == first["messages"][-1]["seq"]
        rest = messages.read(db, "reviewer", after_seq=first["next_seq"])["messages"]
        assert [message["message_id"] for message in rest if message["message_id"] in sent] == sent[2:]

        # The configured reads give the same answer: the domain inbox, the CLI and MCP.
        departed("configured", Agent(db, config, "reviewer").inbox.read(after_seq=0)["messages"], None)
        code, shown = local(host, capsys, "reviewer", "read", "--after-seq", "0")
        assert code == 0, shown
        departed("cli", shown["messages"], None)
        code, shown = remote(host, capsys, monkeypatch, "read", "--after-seq", "0", token=host.tokens["reviewer"])
        assert code == 0, shown
        departed("mcp", shown["messages"], None)

        # A configured reader that may read every conversation keeps the whole state after it leaves.
        assert seen(Agent(db, wide, "reviewer").inbox.read(after_seq=0)["messages"]) == board
    finally:
        db.close()


def seen_one(page: list[dict[str, Any]], message_id: str) -> dict[str, Any]:
    return evidence(page)[message_id]
