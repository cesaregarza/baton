"""One set of host replies, read by every client that has to tell a proved send from an uncertain one.

The remote CLI, a swarm seat's bridge and `swarm reconcile` each read a host's reply to a write, or to a question
about one. The reply shapes here go through all three. The hosts are stand-ins and everything is synthetic.
"""

from __future__ import annotations

import ast
import contextlib
import json
from pathlib import Path
from typing import Any

import anyio
import mcp
import mcp.client.streamable_http as transport
import pytest
import test_swarm as swarm
from mcp.types import CallToolResult, TextContent

import baton
from baton import remote
from baton.cli import remote as remote_cli
from baton.cli.main import main
from baton.config.profiles import REVISION_HEADER
from baton.messages import resolution
from baton.swarm import bridge, receipts, recovery

KEY = "20261220T000000Z-0123456789ab"
THREAD, TEXT = "conv_1", "synthetic finding"
PARENT, LINKED, OTHER = swarm.ASKED, swarm.SEEN, "msg_" + "12" * 8
LINKS = [{"kind": "review", "message_id": LINKED}]
REFUSAL = {"error": "forbidden", "detail": "free words"}
# One send that asks for every effect a receipt can prove, as a tool call and as the CLI's flags.
SENT = {"conversation_id": THREAD, "text": TEXT, "request_id": KEY, "reply_to": PARENT}
SENT |= {"resolution": "resolve", "resolution_seen": PARENT, "references": LINKS}
ORDINARY = ("--conversation", THREAD, "--text", TEXT)
EFFECTS = ("--reply-to", PARENT, "--resolution", "resolve", "--resolution-seen", PARENT)
EFFECTS += ("--reference", f"review:{LINKED}")
FULL = (*ORDINARY, "--request-id", KEY, *EFFECTS)
DIRECT = ("--to", "worker", "--text", TEXT)


def replied(answer: Any, **shape: Any) -> CallToolResult:
    """The MCP result a host makes for an answer, with one text block of JSON and the same object beside it."""
    text = TextContent(type="text", text=json.dumps(answer))
    return CallToolResult(**({"content": [text], "structured_content": answer, "is_error": False} | shape))


def proved(sent: dict[str, Any]) -> dict[str, Any]:
    """The host's receipt for a stored conversation post, with every requested effect."""
    answer = swarm.echoed(sent)
    if sent.get("resolution_seen"):
        answer["resolution"]["seen"] = sent["resolution_seen"]
    return answer


def equivocal(answer: dict[str, Any]) -> dict[str, CallToolResult]:
    """A good answer in replies that do not say one thing, so that no part of any of them is proof."""
    first = next(iter(answer))
    twice = "{" + json.dumps(first) + ': "another", ' + json.dumps(answer)[1:]
    block = replied(answer).content[0]
    return {
        "an error flag on a success": replied(answer, is_error=True),
        "an error beside the success fields": replied(answer | REFUSAL),
        "a refusal in text beside a success": replied(REFUSAL, structured_content=answer),
        "a key given twice": replied(answer, content=[TextContent(type="text", text=twice)]),
        "an extra block": replied(answer, content=[block, block]),
        "a conflicting copy": replied(answer, structured_content=answer | {"message_id": OTHER}),
        "no answer": replied(None, content=[], structured_content=None),
    }


class Host:
    """An MCP host that answers each call with what `make` builds from it. With `lose` the reply never arrives."""

    def __init__(self, make: Any, *, lose: bool = False, breaks: bool = False, offers: Any = tuple(SENT)) -> None:
        self.make, self.lose, self.breaks, self.offers = make, lose, breaks, offers
        self.calls: list[dict[str, Any]] = []

    async def __aenter__(self) -> Host:
        return self

    async def __aexit__(self, *_error: Any) -> None:
        if self.breaks:
            raise ConnectionError("private transport words")

    async def list_tools(self) -> Any:
        schema = {"type": "object", "properties": {name: {} for name in self.offers}}
        return mcp.types.ListToolsResult(tools=[mcp.types.Tool(name="send_message", input_schema=schema)])

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> CallToolResult:
        self.calls.append(arguments)
        if self.lose:
            raise ConnectionError("private transport words")
        return self.make(arguments)


@pytest.fixture
def message(monkeypatch, capsys):
    """Run `baton --host ... message` against a stand-in host and give the exit code and what was printed."""
    monkeypatch.setenv(remote.TOKEN_ENV, "synthetic-token")
    monkeypatch.setattr(transport, "streamable_http_client", lambda *_args, **_kwargs: contextlib.nullcontext())

    def run(host: Host, *flags: str) -> tuple[int, dict[str, Any]]:
        monkeypatch.setattr(mcp, "Client", lambda _transport: host)
        code = main(["--host", "http://127.0.0.1:9", "message", *flags])
        return code, json.loads(capsys.readouterr().out)

    return run


def test_the_cli_and_the_bridge_take_the_same_replies_as_proof_and_no_others(message, tmp_path):
    recorder, log = swarm.started_run(tmp_path / "run", seats=1)
    whole = proved(SENT)
    assert whole["resolution"] == {"action": "resolve", "message_id": PARENT, "seen": PARENT}

    good = {
        "a full proof": replied(whole),
        "text alone, as an older host answers": replied(whole, structured_content=None),
        "a wrapped object alone": replied({"result": whole}, content=[]),
        "mailbox places": replied(whole | {"seqs": {"worker": 3}}),
        "a replay": replied(whole | {"created": False}),
    }
    for name, reply in good.items():
        host = Host(lambda _sent, reply=reply: reply)
        code, printed = message(host, *FULL)
        assert code == 0 and printed["message_id"] == swarm.NEW and len(host.calls) == 1, (name, printed)
        assert {field: host.calls[0][field] for field in SENT} == SENT, name
        assert anyio.run(bridge.relay, host, "send_message", SENT, ("the-binding",)) == reply, name
        assert swarm.bridge_send(host, log, SENT) == reply, name

    def without(field: str) -> dict[str, Any]:
        return {name: value for name, value in whole.items() if name != field}

    step = whole["resolution"]
    lost_step, lost_links, unsure = "resolution_not_recorded", "references_not_recorded", "send_unconfirmed"
    bad = {
        "the right action on the wrong parent": (whole | {"resolution": step | {"message_id": OTHER}}, lost_step),
        "another action": (whole | {"resolution": step | {"action": "reopen"}}, lost_step),
        "no resolution": (without("resolution"), lost_step),
        "no condition": (whole | {"resolution": {"action": "resolve", "message_id": PARENT}}, lost_step),
        "another condition": (whole | {"resolution": step | {"seen": OTHER}}, lost_step),
        "no references": (without("references"), lost_links),
        "a reference to another post": (whole | {"references": [LINKS[0] | {"message_id": OTHER}]}, lost_links),
        "neither effect": ({k: v for k, v in without("resolution").items() if k != "references"}, lost_step),
        "a created that is a number": (whole | {"created": 1}, unsure),
        "a place that is a truth value": (whole | {"seqs": {"worker": True}}, unsure),
        "a place that is a float": (whole | {"seqs": {"worker": 3.0}}, unsure),
        "no request ID": (without("request_id"), unsure),
        "no message ID": (without("message_id"), unsure),
        "another conversation": (whole | {"conversation_id": "conv_2"}, unsure),
        "another request": (whole | {"request_id": "20261220T000000Z-ba9876543210"}, unsure),
        "a malformed message ID": (whole | {"message_id": "free words"}, unsure),
    }
    replies = {name: (replied(answer), code) for name, (answer, code) in bad.items()}
    replies |= {name: (reply, unsure) for name, reply in equivocal(whole).items()}
    for name, (reply, expected) in replies.items():
        host = Host(lambda _sent, reply=reply: reply)
        code, printed = message(host, *FULL)
        assert (code, printed["error"], len(host.calls)) == (1, expected, 1), (name, printed)
        assert printed["detail"] == remote_cli.UNPROVEN or swarm.NEW in printed["detail"], name
        assert TEXT not in printed["detail"] and "free words" not in printed["detail"], name
        told = anyio.run(bridge.relay, host, "send_message", SENT, ("the-binding",))
        assert told.is_error and told.content[0].text == bridge.UNPROVEN, name
        assert swarm.bridge_send(host, log, SENT) == told and len(host.calls) == 3, name
    recorder.close()


def test_recovery_takes_no_equivocal_reply_or_inexact_number_as_proof():
    asked = {"workspace": "north", "seat_alias": "swarm-0a1b2c3d-1", "seat_code": "a41c"}
    asked |= {"request_id": KEY, "digest": "0" * 64}
    good = {"status": "committed", **asked, "message_id": swarm.NEW, "conversation_id": "conv_" + "12" * 8, "seq": 7}
    assert recovery.proven(recovery.whole(replied(good)), asked)["status"] == "committed"
    replies = equivocal(good) | {f"seq {seq!r}": replied(good | {"seq": seq}) for seq in (True, 7.0)}
    for name, reply in replies.items():
        shown = recovery.proven(recovery.whole(reply), asked)
        assert shown == {"status": "unknown", "reason": "malformed_answer"}, name


def test_the_cli_keeps_older_receipts_direct_messages_and_refusals_and_never_sends_twice(message, monkeypatch):
    # The four keys an older host gives a conversation post, under a request ID the host made.
    older = {"message_id": swarm.NEW, "conversation_id": THREAD, "request_id": KEY, "created": True}
    host = Host(lambda _sent: replied(older), offers=())
    assert message(host, *ORDINARY) == (0, older) and len(host.calls) == 1
    # A host that does not offer a requested effect is asked nothing.
    for flags in (EFFECTS, EFFECTS[:4], EFFECTS[-2:]):
        code, refused = message(host, *ORDINARY, *flags)
        assert (code, refused["error"]) == (1, "unsupported_by_host") and len(host.calls) == 1, refused

    # A direct message has a receipt of its own.
    direct = {"message_id": swarm.NEW, "seq": 3, "request_id": KEY, "created": True}
    assert message(Host(lambda _sent: replied(direct)), *DIRECT) == (0, direct)
    odd = [direct | change for change in ({"seq": True}, {"seq": 3.0}, {"created": 1}, {"conversation_id": THREAD})]
    odd.append({name: value for name, value in direct.items() if name != "seq"})
    for answer in odd:
        host = Host(lambda _sent, answer=answer: replied(answer))
        assert message(host, *DIRECT)[1]["error"] == "send_unconfirmed" and len(host.calls) == 1, answer
    # A direct message carries no attention. A host that stored one anyway dropped the request.
    assert message(Host(lambda _sent: replied(direct)), *DIRECT, "--attention", "worker")[0] == 1

    # Every refusal a guest can get, and a role's own, keeps its code, whether or not it is flagged as an error.
    assert remote_cli.REFUSED.keys() == receipts.SEND_REFUSALS | {"unknown_job"}
    for error in ("forbidden", "unknown_job"):
        for is_error in (False, True):
            refusal = {"error": error, "detail": "free words"}
            host = Host(lambda _sent, refusal=refusal, is_error=is_error: replied(refusal, is_error=is_error))
            code, refused = message(host, *ORDINARY)
            assert (code, refused["error"], len(host.calls)) == (1, error, 1)
            assert "stored nothing" in refused["detail"] and "free words" not in refused["detail"]
    # The host's fixed words about a stale condition are shown as it gave them.
    stale = {"error": "invalid_request", "detail": resolution.STALE}
    assert message(Host(lambda _sent: replied(stale)), *FULL) == (1, stale)
    strange = Host(lambda _sent: replied({"error": "storage_timeout", "detail": "private words"}, is_error=True))
    assert message(strange, *ORDINARY) == (1, {"error": "send_unconfirmed", "detail": remote_cli.UNPROVEN})

    # A reply lost after the send left may be a stored message. One that arrived counts though the close fails.
    lost = Host(None, lose=True)
    assert message(lost, *FULL) == (1, {"error": "send_unconfirmed", "detail": remote_cli.LOST})
    assert len(lost.calls) == 1 and "may already be stored" in remote_cli.LOST
    closing = Host(lambda sent: replied(proved(sent)), breaks=True)
    assert message(closing, *FULL) == (0, proved(SENT)) and len(closing.calls) == 1

    # A profile revision pinned on a one-shot call goes on its one request, which a lost reply never repeats.
    pins: list[str | None] = []

    def opened(_url: str, **given: Any) -> Any:
        pins.append(given["http_client"].headers.get(REVISION_HEADER))
        return contextlib.nullcontext()

    lost, revision = Host(None, lose=True), "0" * 64
    monkeypatch.setattr(transport, "streamable_http_client", opened)
    monkeypatch.setattr(mcp, "Client", lambda _transport: lost)
    reply = remote.call_once("http://127.0.0.1:9", "synthetic-token", "send_message", SENT, profile_revision=revision)
    assert (reply, lost.calls, pins) == (None, [SENT], [revision])


def test_no_error_repeats_the_message_or_the_token_back_from_the_host(message):
    payload = 'synthetic "quoted" draft that is long enough to be cut short'
    flags = ("--conversation", THREAD, "--text", payload)
    quoted = json.dumps(payload)
    in_words = {
        "the arguments quoted": f"Error executing tool send_message: 1 validation error, input_value={quoted}",
        "a quote cut short": f"Error executing tool send_message: input_value={quoted[:30]}...",
        "the token": "Error executing tool send_message: Bearer synthetic-token",
        "a draft inside the words": f'Error executing tool send_message: {{"text": {quoted[:30]}',
    }
    in_json = {"a draft cut short": f'{{"text": {quoted[:30]}', "the text alone": quoted}
    cases = {name: (text, "tool_error", remote_cli.PLAIN_ERROR) for name, text in in_words.items()}
    cases |= {name: (text, "send_unconfirmed", remote_cli.UNPROVEN) for name, text in in_json.items()}
    for name, (text, error, detail) in cases.items():
        block = TextContent(type="text", text=text)
        host = Host(lambda _sent, block=block: replied(None, content=[block], structured_content=None, is_error=True))
        assert message(host, *flags) == (1, {"error": error, "detail": detail}), name
        assert len(host.calls) == 1 and "may already be stored" in detail, name

    # A refusal's detail is replaced, also when it starts with words that would be shown on their own.
    for echo in (payload, quoted, payload[:20], "Bearer synthetic-token", f"{resolution.STALE} {payload}"):
        host = Host(lambda _sent, echo=echo: replied({"error": "invalid_request", "detail": echo}, is_error=True))
        code, refused = message(host, *flags)
        assert (code, refused["error"], len(host.calls)) == (1, "invalid_request", 1), echo
        assert refused["detail"].endswith(remote_cli.REFUSED["invalid_request"]), echo


def senders(source: str) -> set[str]:
    """The functions that send a message through a host.

    Each names `send_message` and either passes that name to a call or makes an MCP `call_tool` call itself.
    """
    found = set()
    for function in ast.walk(ast.parse(source)):
        if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        nodes = list(ast.walk(function))
        named = [node for node in nodes if isinstance(node, ast.Constant) and node.value == "send_message"]
        calls = [node for node in nodes if isinstance(node, ast.Call)]
        given = [value for call in calls for value in (*call.args, *(keyword.value for keyword in call.keywords))]
        forwards = any(isinstance(call.func, ast.Attribute) and call.func.attr == "call_tool" for call in calls)
        if any(node in given for node in named) or (named and forwards):
            found.add(function.name)
    return found


def test_every_function_that_sends_is_declared_and_a_reader_need_not_be():
    """A new send client fails here until its replies are judged by `send_proof.verdict` or by rules tested here.

    The host's own side, `app/`, is left out.
    """
    declared = {  # each is judged by send_proof.verdict, and tested above
        "cli/remote.py": {"send_message"},
        "cli/rehearsal.py": {"_worker"},
        "swarm/bridge.py": {"relay", "recorded_send"},
    }
    root = Path(baton.__file__).parent
    sources = {path.relative_to(root).as_posix(): path.read_text(encoding="utf-8") for path in root.rglob("*.py")}
    found = {name: senders(source) for name, source in sources.items() if not name.startswith("app/")}
    assert {name: functions for name, functions in found.items() if functions} == declared

    # A fictional client that trusts a reply unchecked is found, and one that only reads is not.
    client = """
def announce(host, token, text):
    reply = remote.call_once(host, token, "send_message", {"to": "worker", "text": text})
    return reply.structured_content["message_id"]

async def forward(host, name, arguments):
    reply = await host.call_tool(name, arguments)
    return reply.structured_content if name == "send_message" else None

async def titles(host):
    reply = await host.call_tool("list_conversations", {})
    return [found["title"] for found in reply.structured_content["conversations"]]
"""
    assert senders(client) == {"announce", "forward"}
