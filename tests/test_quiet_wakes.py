"""Quiet wakes: a role woken only by the messages that address it, and the attention that addresses them.

`only_when_addressed = true` is the numbered tests' quiet role; roles there that want a wake per message
say `false`. Left out, a persistent agent is woken only by attention that names it: see the section
"With the setting left out".

The numbered tests are the ticket's, in its order: 4, 5, 7 and 8. A board post reaches a persistent agent's
mailbox only when its `attention` names it, whatever the wake setting says; everything else stays on the
board, readable in history. A person still receives every post, and a quiet one is woken only by those that
address it. Synthetic and offline: generic roles, a temporary data directory, and a recording stand-in for
wake delivery.
"""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from test_conversations import APPROVAL, GROUP, count, history, job_states, refused, say, start, woken
from test_messages import rid
from test_wakes import Recorder

from baton import config as config_module
from baton import conversations, jobs, messages, wakes
from baton.config import Config, ConfigError
from baton.database.store import connect

QUIET = "assistant"


def quiet_config(
    tmp_path: Path,
    *,
    hooks: tuple[str, ...] = ("reviewer", "assistant"),
    quiet: str = QUIET,
    job_states_table: dict[str, Any] | None = None,
    **settings: Any,
) -> Config:
    """Lane A's generic roles. Every role in `hooks` asks for a wake per message; `quiet` only when addressed."""
    roles: dict[str, Any] = {
        "orchestrator": {"can_create_conversations": True, "can_manage_participants": True},
        "reviewer": {},
        "assistant": {},
        "outsider": {},
    }
    for role in hooks:
        roles[role] = {**roles[role], "wake": {"command": ["true"], "only_when_addressed": False}}
    roles[quiet] = {**roles[quiet], "wake": {"command": ["true"], "only_when_addressed": True}}
    raw: dict[str, Any] = {
        "host": {"public_url": "http://127.0.0.1:8765", "data_dir": str(tmp_path / "data")},
        "roles": roles,
        "conversations": {"enabled": True, **settings},
    }
    if job_states_table is not None:
        raw["jobs"] = job_states_table
    return config_module.parse(raw)


def woken_then_reminded(seq: int) -> list[tuple[str, str]]:
    """What `queued` shows once a message wake is delivered: the wake, and the two reminders it sets.

    Delivering a message wake now schedules a reminder for five minutes and one for twenty, in case
    the role never reads. Neither is due here, so both sit scheduled.
    """
    return [(f"messages:{seq}", "delivered"), (f"messages:{seq}:r1", "scheduled"), (f"messages:{seq}:r2", "scheduled")]


def queued(db: sqlite3.Connection, role: str) -> list[tuple[str, str]]:
    """The wakes owed to `role`: what each is about, and how it ended."""
    return sorted((row["key"], row["status"]) for row in wakes.recent(db) if row["role"] == role)


# 4 -------------------------------------------------------------------------------------------------------


def test_4_a_quiet_role_is_woken_by_the_message_that_names_it_and_by_no_other(tmp_path) -> None:
    config = quiet_config(tmp_path)
    db = connect(config.db_path)
    conversation_id = start(db, config)

    say(db, config, "orchestrator", conversation_id, "chatter the quiet role need not be told about")
    # An agent that asked to be woken for everything is still not given the chatter: a wake setting never
    # creates a delivery.
    assert woken(config) == []
    assert queued(db, QUIET) == queued(db, "reviewer") == []

    say(db, config, "orchestrator", conversation_id, "your call", attention=[QUIET])
    assert [(c["role"], c["reason"], c["first_unread_seq"]) for c in woken(config)] == [(QUIET, "message", 1)]
    assert queued(db, QUIET) == woken_then_reminded(1)
    page = messages.read(db, QUIET, after_seq=0)
    assert [(m["attention"], m["needs_decision"]) for m in page["messages"]] == [([QUIET], False)]
    assert [text for _, text in history(db, QUIET, conversation_id)] == [
        "chatter the quiet role need not be told about",
        "your call",
    ]


def test_4_needs_decision_wakes_a_quiet_person_and_stays_on_the_board_for_a_quiet_agent(tmp_path) -> None:
    config = mixed_config(tmp_path, {"operator": True, QUIET: True})
    db = connect(config.db_path)
    conversation_id = start(db, config, ["orchestrator", "reviewer", QUIET, "operator"])
    say(db, config, "orchestrator", conversation_id, "chatter")
    assert woken(config) == []
    assert queued(db, "operator") == queued(db, QUIET) == []

    say(db, config, "reviewer", conversation_id, "which way do we go?", needs_decision=True)
    assert [(c["role"], c["first_unread_seq"]) for c in woken(config)] == [("operator", 1)]
    page = messages.read(db, "operator", after_seq=0)
    assert [(m["text"], m["needs_decision"]) for m in page["messages"]] == [
        ("chatter", False),
        ("which way do we go?", True),
    ]
    # A decision that names nobody singles no agent out, so it never reaches one's mailbox.
    assert messages.read(db, QUIET, after_seq=0)["messages"] == []
    assert [text for _, text in history(db, QUIET, conversation_id)] == ["chatter", "which way do we go?"]


def test_4_a_host_notice_does_not_wake_a_quiet_role(tmp_path) -> None:
    config = mixed_config(tmp_path, {"reviewer": False, "operator": None, QUIET: True})
    db = connect(config.db_path)
    conversation_id = start(db, config, ["orchestrator", "reviewer", "operator"])
    conversations.add(db, config, conversation_id, QUIET, actor="orchestrator")
    assert [c["role"] for c in woken(config)] == ["operator"]  # a person is still told
    assert queued(db, QUIET) == queued(db, "reviewer") == []
    assert messages.read(db, QUIET, after_seq=0)["messages"] == []
    [notice] = conversations.history(db, QUIET, conversation_id)["messages"]
    assert notice["notice"]["event"] == "participant_added"


def test_4_a_quiet_escalation_role_is_still_told_a_conversation_is_over_its_limit(tmp_path) -> None:
    config = quiet_config(tmp_path, hooks=(QUIET,), max_messages_per_hour=1, escalation_role=QUIET)
    db = connect(config.db_path)
    conversation_id = start(db, config)
    say(db, config, "orchestrator", conversation_id, "only one")
    assert woken(config) == []

    refused("conversation_rate_limited", say, db, config, "reviewer", conversation_id, "two")
    [call] = woken(config)
    assert (call["role"], call["reason"], call["conversation_id"]) == (
        QUIET,
        "conversation.rate_limited",
        conversation_id,
    )
    assert set(call) == {"id", "type", "role", "host", "reason", "conversation_id"}  # content-free


# 5 -------------------------------------------------------------------------------------------------------


def test_5_marking_a_message_needs_decision_changes_no_job(tmp_path) -> None:
    config = quiet_config(tmp_path)
    db = connect(config.db_path)
    first = jobs.create(db, config.jobs, request_id=rid("job-a"), actor="orchestrator", title="a")
    jobs.create(db, config.jobs, request_id=rid("job-b"), actor="orchestrator", title="b")
    jobs.move(db, config.jobs, first["job_id"], "working", actor="reviewer")
    before = job_states(db)
    conversation_id = start(db, config)

    decision = say(
        db,
        config,
        "reviewer",
        conversation_id,
        APPROVAL,
        job_id=first["job_id"],
        needs_decision=True,
        attention=["orchestrator", QUIET],
    )
    say(
        db,
        config,
        "reviewer",
        conversation_id,
        "and this one answers it",
        reply_to=decision["message_id"],
        needs_decision=True,
    )
    for role in GROUP:
        messages.read(db, role)
    woken(config)
    assert job_states(db) == before


# 7 -------------------------------------------------------------------------------------------------------


def test_7_unread_quiet_messages_still_leave_exactly_one_wake_for_the_one_that_addresses_it(tmp_path) -> None:
    config = quiet_config(tmp_path)
    db = connect(config.db_path)
    conversation_id = start(db, config)
    for index in range(3):
        say(db, config, "orchestrator", conversation_id, f"chatter {index}")
    assert woken(config) == []
    assert queued(db, QUIET) == []

    say(db, config, "reviewer", conversation_id, "your call", attention=[QUIET])
    assert [(c["role"], c["first_unread_seq"]) for c in woken(config)] == [(QUIET, 1)]  # from its first unread
    for index in range(2):
        say(db, config, "orchestrator", conversation_id, f"more chatter {index}")
    assert woken(config) == []
    assert queued(db, QUIET) == woken_then_reminded(1)

    assert [m["text"] for m in messages.read(db, QUIET)["messages"]] == ["your call"]
    assert len(history(db, QUIET, conversation_id)) == 6  # every message was there to read all along
    say(db, config, "orchestrator", conversation_id, "chatter after the read")
    assert woken(config) == []
    # The read answered the batch, so its reminders are retired rather than left to fire later.
    assert queued(db, QUIET) == [
        ("messages:1", "delivered"),
        ("messages:1:r1", "superseded"),
        ("messages:1:r2", "superseded"),
    ]


def test_7_a_failed_wake_is_retried_under_one_id_and_never_duplicated(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(wakes, "LEASE_SECONDS", 0.0)
    config = quiet_config(tmp_path, hooks=(QUIET,))
    db = connect(config.db_path)
    conversation_id = start(db, config)
    say(db, config, "orchestrator", conversation_id, "chatter")
    say(db, config, "orchestrator", conversation_id, "your decision, please", attention=[QUIET], needs_decision=True)

    recorder = Recorder(False, False)  # two failures, then success
    dispatcher = wakes.Dispatcher(config, recorder)
    for _ in range(3):
        dispatcher.pass_once()
    assert [c["first_unread_seq"] for c in recorder.calls] == [1, 1, 1]
    assert len({c["id"] for c in recorder.calls}) == 1  # one wake, delivered three times over
    assert queued(db, QUIET) == woken_then_reminded(1)

    say(db, config, "orchestrator", conversation_id, "more chatter")
    dispatcher.pass_once()
    assert len(recorder.calls) == 3
    assert queued(db, QUIET) == woken_then_reminded(1)


def test_7_a_read_before_the_message_that_addresses_it_still_leaves_one_wake(tmp_path) -> None:
    config = quiet_config(tmp_path, hooks=(QUIET,))
    db = connect(config.db_path)
    conversation_id = start(db, config)
    say(db, config, "orchestrator", conversation_id, "an earlier call", attention=[QUIET])
    messages.read(db, QUIET)
    say(db, config, "orchestrator", conversation_id, "your call", attention=[QUIET])
    assert [(c["role"], c["first_unread_seq"]) for c in woken(config)] == [(QUIET, 2)]
    assert queued(db, QUIET) == woken_then_reminded(2)


# 8 -------------------------------------------------------------------------------------------------------


def test_8_attention_naming_a_role_outside_the_conversation_is_refused_and_adds_nobody(tmp_path) -> None:
    config = quiet_config(tmp_path)
    db = connect(config.db_path)
    conversation_id = start(db, config)
    say(db, config, "orchestrator", conversation_id, "chatter")
    woken(config)
    conversations.remove(db, config, conversation_id, "reviewer", actor="orchestrator")
    participants = conversations.list_for(db, "orchestrator")[0]["participants"]
    before = (count(db, "messages"), count(db, "events"), count(db, "message_requests"))

    for code, attention in (
        ("not_a_participant", ["outsider"]),
        ("not_a_participant", ["reviewer"]),
        ("not_a_participant", [QUIET, "reviewer"]),
        ("unknown_role", ["nobody"]),
        ("invalid_request", QUIET),
        ("invalid_request", [7]),
        ("invalid_request", []),
    ):
        refused(code, say, db, config, "orchestrator", conversation_id, "x", attention=attention)
    assert (count(db, "messages"), count(db, "events"), count(db, "message_requests")) == before
    assert conversations.list_for(db, "orchestrator")[0]["participants"] == participants
    assert woken(config) == []
    assert queued(db, QUIET) == []


def test_8_a_quiet_role_named_only_in_the_text_is_not_woken(tmp_path) -> None:
    config = quiet_config(tmp_path, hooks=(QUIET,))
    db = connect(config.db_path)
    conversation_id = start(db, config)
    say(db, config, "orchestrator", conversation_id, f"@{QUIET} please look at this, {QUIET}!")
    assert woken(config) == []
    assert queued(db, QUIET) == []

    say(db, config, "orchestrator", conversation_id, "now properly", attention=[QUIET])
    assert [c["role"] for c in woken(config)] == [QUIET]


def test_8_a_sender_may_name_itself_and_is_still_not_woken_by_its_own_message(tmp_path) -> None:
    config = quiet_config(tmp_path, hooks=(QUIET,))
    db = connect(config.db_path)
    conversation_id = start(db, config)
    sent = say(db, config, QUIET, conversation_id, "a note to the room and to me", attention=[QUIET, "reviewer"])
    assert sorted(sent["seqs"]) == ["reviewer"]  # the one other agent it names
    assert woken(config) == []
    assert queued(db, QUIET) == []


def test_8_attention_and_needs_decision_belong_to_a_conversation(tmp_path) -> None:
    config = quiet_config(tmp_path)
    db = connect(config.db_path)
    for extra in ({"attention": [QUIET]}, {"needs_decision": True}):
        detail = refused(
            "invalid_request", messages.send, db, sender="orchestrator", recipient=QUIET, text="x", **extra
        )
        assert "conversation" in detail, detail
    assert count(db, "messages") == 0


@pytest.mark.parametrize("extra", [{"attention": []}, {"reply_to": ""}])
def test_8_an_empty_conversation_only_field_on_a_direct_send_is_refused_too(tmp_path, extra: Any) -> None:
    """Supplying one of them at all is a mistake about the API, not an empty value to drop quietly."""
    config = quiet_config(tmp_path, hooks=(QUIET,))
    db = connect(config.db_path)
    [field] = extra
    detail = refused("invalid_request", messages.send, db, sender="orchestrator", recipient=QUIET, text="x", **extra)
    assert detail.startswith(field) and "conversation" in detail, detail
    assert (count(db, "messages"), count(db, "events"), count(db, "message_requests")) == (0, 0, 0)
    assert woken(config) == []
    assert queued(db, QUIET) == []


def test_8_a_flag_left_unset_is_not_a_supplied_field(tmp_path) -> None:
    """needs_decision is False when it is left out, so a direct send that passes nothing still goes."""
    config = quiet_config(tmp_path, hooks=(QUIET,))
    db = connect(config.db_path)
    sent = messages.send(
        db, sender="orchestrator", recipient=QUIET, text="plain", reply_to=None, attention=None, needs_decision=False
    )
    assert sent["created"] is True and count(db, "messages") == 1
    assert [
        (m["reply_to"], m["attention"], m["needs_decision"]) for m in messages.read(db, QUIET, after_seq=0)["messages"]
    ] == [(None, None, False)]


def test_8_attention_is_part_of_a_sends_retry_identity(tmp_path) -> None:
    config = quiet_config(tmp_path)
    db = connect(config.db_path)
    conversation_id = start(db, config)
    request_id = rid("attention-once")
    say(db, config, "orchestrator", conversation_id, "same", attention=[QUIET], request_id=request_id)
    refused(
        "idempotency_conflict",
        say,
        db,
        config,
        "orchestrator",
        conversation_id,
        "same",
        attention=["reviewer"],
        request_id=request_id,
    )
    refused(
        "idempotency_conflict",
        say,
        db,
        config,
        "orchestrator",
        conversation_id,
        "same",
        attention=[QUIET],
        needs_decision=True,
        request_id=request_id,
    )
    again = say(db, config, "orchestrator", conversation_id, "same", attention=[QUIET], request_id=request_id)
    assert again["created"] is False


# The quiet setting itself -----------------------------------------------------------------------------------


def test_the_setting_is_kept_as_written_and_left_out_is_not_the_same_as_false(tmp_path) -> None:
    config = quiet_config(tmp_path)
    assert config.roles["reviewer"].wake.only_when_addressed is False
    assert config.roles[QUIET].wake.only_when_addressed is True
    assert config.roles["outsider"].wake.only_when_addressed is None


@pytest.mark.parametrize("value", ["true", "false", 1, 0.0])
def test_only_when_addressed_is_a_checked_boolean(tmp_path, value: Any) -> None:
    raw = {
        "host": {"public_url": "http://127.0.0.1:8765", "data_dir": str(tmp_path / "data")},
        "roles": {"reviewer": {"wake": {"command": ["true"], "only_when_addressed": value}}},
    }
    with pytest.raises(ConfigError, match="only_when_addressed"):
        config_module.parse(raw)


# With the setting left out -----------------------------------------------------------------------------------
# A persistent agent's mailbox receives board discussion only when a message's attention names it; everything
# else stays in the conversation's history for it to find and answer. Nothing here installs a secretary.


def mixed_config(
    tmp_path: Path,
    modes: dict[str, bool | None],
    *,
    job_states_table: dict[str, Any] | None = None,
) -> Config:
    """The generic roles and a human `operator`. Each role in `modes` has a hook, with `only_when_addressed`
    as given or, for None, left out."""
    roles: dict[str, Any] = {
        "orchestrator": {"can_create_conversations": True, "can_manage_participants": True},
        "reviewer": {},
        "assistant": {},
        "outsider": {},
        "operator": {"human": True},
    }
    for role, mode in modes.items():
        wake = {"command": ["true"]} if mode is None else {"command": ["true"], "only_when_addressed": mode}
        roles[role] = {**roles[role], "wake": wake}
    raw: dict[str, Any] = {
        "host": {"public_url": "http://127.0.0.1:8765", "data_dir": str(tmp_path / "data")},
        "roles": roles,
        "conversations": {"enabled": True},
    }
    if job_states_table is not None:
        raw["jobs"] = job_states_table
    return config_module.parse(raw)


def agent_traffic(db: sqlite3.Connection, roles: tuple[str, ...]) -> list[tuple[Any, ...]]:
    """Everything a board post could leave for `roles`: deliveries, mailbox positions and message events."""
    places = ", ".join("?" * len(roles))
    return [
        *db.execute(f"SELECT 'delivery', recipient, seq FROM deliveries WHERE recipient IN ({places})", roles),
        *db.execute(f"SELECT 'mailbox', recipient, last_seq FROM mailboxes WHERE recipient IN ({places})", roles),
        *db.execute(
            f"SELECT 'event', audience, seq FROM events WHERE kind = 'message' AND audience IN ({places})", roles
        ),
    ]


def test_by_default_board_discussion_reaches_an_agent_only_when_attention_names_it(tmp_path) -> None:
    config = mixed_config(tmp_path, {"reviewer": None, QUIET: None, "operator": None})
    db = connect(config.db_path)
    conversation_id = start(db, config, ["orchestrator", "reviewer", QUIET, "operator"])
    agents = ("orchestrator", "reviewer", QUIET, "outsider")

    request_id = rid("plain-discussion")
    first = say(db, config, "orchestrator", conversation_id, "plain discussion", request_id=request_id)
    assert first["seqs"] == {"operator": 1}  # a human seat receives everything, as before
    assert [c["role"] for c in woken(config)] == ["operator"]
    for sender, text, extra in (
        ("reviewer", "a reply from an agent that names nobody", {"reply_to": first["message_id"]}),
        ("orchestrator", f"@{QUIET} and @reviewer, have a look", {}),
        ("orchestrator", f'> {QUIET} wrote: "reviewer should decide"', {}),
        ("orchestrator", f"{QUIET.title()}, {QUIET}2 and the-reviewer are names only in the text", {}),
        ("orchestrator", "which way do we go?", {"needs_decision": True}),
    ):
        sent = say(db, config, sender, conversation_id, text, **extra)
        assert set(sent["seqs"]) <= {"operator"}, text
        assert woken(config) == [], text
    conversations.add(db, config, conversation_id, "outsider", actor="orchestrator")  # a host notice
    assert woken(config) == []
    # The routine traffic left the agents nothing: no delivery, no mailbox position, no message event, no wake.
    assert agent_traffic(db, agents) == []
    assert queued(db, QUIET) == queued(db, "reviewer") == []

    # A retry of routine traffic replays: one post, and still nothing delivered to an agent.
    again = say(db, config, "orchestrator", conversation_id, "plain discussion", request_id=request_id)
    assert (again["created"], again["message_id"], again["seqs"]) == (False, first["message_id"], first["seqs"])
    posts = count(db, "posts")

    # Among agents only, routine traffic is still stored with no recipient at all, and a retry adds nothing.
    alone = start(db, config, ["orchestrator", "reviewer"])
    request_id = rid("agents-only")
    sent = say(db, config, "orchestrator", alone, "between agents", request_id=request_id)
    assert sent["seqs"] == {} and sent["created"] is True
    assert say(db, config, "orchestrator", alone, "between agents", request_id=request_id) == {**sent, "created": False}
    assert count(db, "posts") == posts + 1
    assert history(db, "reviewer", alone) == [("orchestrator", "between agents")]
    assert agent_traffic(db, agents) == [] and woken(config) == []

    # A participant missing from the config for a moment is quiet too, not sent everything.
    unconfigured = replace(config, roles={k: v for k, v in config.roles.items() if k != "reviewer"})
    say(db, unconfigured, "orchestrator", alone, "while reviewer is unconfigured")
    say(db, config, "orchestrator", alone, "after it is configured again")
    assert history(db, "reviewer", alone)[-2:] == [
        ("orchestrator", "while reviewer is unconfigured"),
        ("orchestrator", "after it is configured again"),
    ]
    assert agent_traffic(db, agents) == [] and woken(config) == []

    # The agent answers from history, a post its mailbox never held.
    answered = say(db, config, QUIET, conversation_id, "answering it", reply_to=first["message_id"])
    assert answered["seqs"] == {"operator": 8}
    woken(config)

    say(db, config, "orchestrator", conversation_id, "your call", attention=[QUIET])
    assert [(c["role"], c["reason"], c["first_unread_seq"]) for c in woken(config)] == [(QUIET, "message", 1)]
    assert queued(db, "reviewer") == []
    say(db, config, "orchestrator", conversation_id, "and yours", attention=["reviewer"], needs_decision=True)
    assert [(c["role"], c["first_unread_seq"]) for c in woken(config)] == [("reviewer", 1)]
    assert queued(db, QUIET) == woken_then_reminded(1)

    # Catch-up: the quiet messages are in the history, in order; the mailbox holds only what named it.
    said = [text for _, text in history(db, QUIET, conversation_id)]
    assert said[:6] == [
        "plain discussion",
        "a reply from an agent that names nobody",
        f"@{QUIET} and @reviewer, have a look",
        f'> {QUIET} wrote: "reviewer should decide"',
        f"{QUIET.title()}, {QUIET}2 and the-reviewer are names only in the text",
        "which way do we go?",
    ]
    assert [m["text"] for m in messages.read(db, QUIET)["messages"]] == ["your call"]
    assert [m["text"] for m in messages.read(db, "reviewer")["messages"]] == ["and yours"]
    operator = messages.read(db, "operator")["messages"]
    assert [m["text"] for m in operator if not m["notice"]] == [*said[:6], "answering it", "your call", "and yours"]
    assert [m["notice"]["event"] for m in operator if m["notice"]] == ["participant_added"]


def test_each_written_setting_keeps_its_meaning_beside_the_default(tmp_path) -> None:
    """Each setting chooses among the messages a role receives. false: every one. true: named in attention, or
    any decision request. Left out: named in attention. An agent receives only what names it, whatever its
    setting; a person receives everything, so a quiet person still tells a decision from chatter."""
    config = mixed_config(tmp_path, {"orchestrator": False, "reviewer": True, QUIET: None, "operator": True})
    db = connect(config.db_path)
    conversation_id = start(db, config, ["orchestrator", "reviewer", QUIET, "outsider", "operator"])
    for extra, expected in (
        ({}, []),
        ({"needs_decision": True}, ["operator"]),
        ({"attention": [QUIET]}, [QUIET]),
        ({"attention": ["reviewer"]}, ["reviewer"]),
        ({"attention": ["orchestrator"]}, ["orchestrator"]),
        ({"attention": ["outsider"]}, []),
        ({"attention": ["operator"]}, ["operator"]),
    ):
        say(db, config, "outsider", conversation_id, "x", **extra)
        assert sorted(c["role"] for c in woken(config)) == expected, extra
        for role in ("orchestrator", "reviewer", QUIET, "operator"):
            messages.read(db, role)
    assert count(db, "deliveries") == 3 + 7  # the three agents once each, and the person every time


def test_naming_an_agent_twice_asks_it_once_and_a_retried_send_or_wake_adds_nothing(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(wakes, "LEASE_SECONDS", 0.0)
    config = mixed_config(tmp_path, {"reviewer": None, QUIET: None})
    db = connect(config.db_path)
    conversation_id = start(db, config)
    request_id = rid("named-twice")

    sent = say(db, config, "orchestrator", conversation_id, "you two", attention=[QUIET, QUIET], request_id=request_id)
    again = say(db, config, "orchestrator", conversation_id, "you two", attention=[QUIET], request_id=request_id)
    assert (again["created"], again["message_id"]) == (False, sent["message_id"])
    assert sent["seqs"] == {QUIET: 1}
    assert [m["attention"] for m in conversations.history(db, "reviewer", conversation_id)["messages"]] == [[QUIET]]
    assert messages.read(db, "reviewer")["messages"] == []
    assert count(db, "posts") == count(db, "deliveries") == 1

    recorder = Recorder(False, False)  # two failures, then success
    dispatcher = wakes.Dispatcher(config, recorder)
    for _ in range(4):
        dispatcher.pass_once()
    assert [(c["role"], c["first_unread_seq"]) for c in recorder.calls] == [(QUIET, 1)] * 3
    assert len({c["id"] for c in recorder.calls}) == 1
    assert queued(db, QUIET) == woken_then_reminded(1)

    say(db, config, "orchestrator", conversation_id, "you again", attention=[QUIET])  # the same unread batch
    dispatcher.pass_once()
    assert len(recorder.calls) == 3
    # A repeat is collapsed, never a way past the other checks on the list.
    for code, attention in (("unknown_role", [QUIET, QUIET, "nobody"]), ("invalid_request", [QUIET, QUIET, 7])):
        refused(code, say, db, config, "orchestrator", conversation_id, "x", attention=attention)
    refused(
        "invalid_request",
        conversations.create,
        db,
        config,
        actor="orchestrator",
        title="t",
        participants=["orchestrator", QUIET, QUIET],
    )


def test_by_default_a_direct_message_and_a_job_change_still_wake_an_agent(tmp_path) -> None:
    states = {"initial": "open", "states": {"open": {"waiting_on": QUIET, "next": ["done"]}, "done": {}}}
    config = mixed_config(tmp_path, {QUIET: None}, job_states_table=states)
    db = connect(config.db_path)
    conversation_id = start(db, config)
    say(db, config, "orchestrator", conversation_id, "chatter")
    assert woken(config) == []

    messages.send(db, sender="orchestrator", recipient=QUIET, text="just for you")
    assert [(c["role"], c["reason"], c["first_unread_seq"]) for c in woken(config)] == [(QUIET, "message", 1)]
    job = jobs.create(db, config.jobs, request_id=rid("job-for-an-agent"), actor="orchestrator", title="t")
    assert [(c["role"], c["reason"], c["job_id"]) for c in woken(config)] == [(QUIET, "job.created", job["job_id"])]


# What a quiet role must keep ------------------------------------------------------------------------------
# These two pass before this change as well as after: being quiet narrows which conversation messages wake a
# role, and must leave everything else that is addressed to it alone.


def test_a_direct_message_addresses_its_recipient_so_it_always_wakes(tmp_path) -> None:
    config = quiet_config(tmp_path, hooks=(QUIET,))
    db = connect(config.db_path)
    messages.send(db, sender="orchestrator", recipient=QUIET, text="just for you")
    assert [(c["role"], c["first_unread_seq"]) for c in woken(config)] == [(QUIET, 1)]


def test_a_message_with_no_copy_left_addresses_nobody(tmp_path) -> None:
    """Once the copy is gone there is nothing left to look at, so its event must wake nobody."""
    config = quiet_config(tmp_path, hooks=(QUIET,))
    db = connect(config.db_path)
    conversation_id = start(db, config)
    say(db, config, "orchestrator", conversation_id, "your call", attention=[QUIET])
    assert messages.addressed_to(db, QUIET, 1) is True

    db.execute("DELETE FROM deliveries WHERE recipient = ? AND seq = 1", (QUIET,))
    assert messages.addressed_to(db, QUIET, 1) is False


def test_a_job_change_still_wakes_a_quiet_role(tmp_path) -> None:
    states = {"initial": "open", "states": {"open": {"waiting_on": QUIET, "next": ["done"]}, "done": {}}}
    config = quiet_config(tmp_path, hooks=(QUIET,), job_states_table=states)
    db = connect(config.db_path)
    job = jobs.create(db, config.jobs, request_id=rid("job-for-a-quiet-role"), actor="orchestrator", title="t")
    calls = woken(config)
    assert [(c["role"], c["reason"], c["job_id"]) for c in calls] == [(QUIET, "job.created", job["job_id"])]
