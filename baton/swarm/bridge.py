"""The MCP server a swarm seat's client starts: a few of the host's tools, each called as the seat's alias.

    python -m baton.swarm.bridge SEAT_FILE

The seat file holds the host's URL, the guest login and the seat's binding token. This process reads it, so
none of the three is on a command line or in anything the model is given. The model sees the host's own tool
schemas without the proof arguments. A call to a tool that takes a binding carries the seat's own, whatever the
model sent, and goes through the host's ordinary checks, which decide what a bound guest may read or write. A
tool the host has switched off is not offered.

When the launcher records the run, the seat file also names the seat's send log. Each `send_message` is then
saved there before it goes to the host, and the host's answer after it. The journal saves the events.
`baton.send_proof` judges the answer. This module forwards calls and tells the model what the log found.

A `send_message` whose reply is lost or proves nothing may have been stored, on a recorded run or not. The model
is told so in fixed words and told to stop, since a second call without its own request ID would be a new request.

When a launch adapter gave the seat a policy, the seat file holds it too. The bridge then offers only the
tools the policy leaves, shows each narrowed tool with only what the policy lets through, and refuses a call
outside that shown schema before anything is read as a send, saved or forwarded. `baton/swarm/policy.py`
holds those rules.

A seat with a result form can post only through `submit_result`. The bridge checks the whole result, writes
the supervisor's identity into the post and forwards it as one recorded `send_message`.
`baton/swarm/results.py` holds the form. `submit` holds the order: check, save, send, and nothing after that.

`inspect_open_post` is offered only when the host offers it, and nothing here stands in for it. Its answer is
passed on only when it is the host's whole receipt for that inspection. On a recorded run the receipt is then
saved in the seat's log, which ties the host's observation to this run and seat. The same line says whether the
seat's own tools, policy and result form left it a linked answer to that question (`reply_path`). For a seat that
is offered the inspection, a call to a tool that writes which comes to nothing is saved too, as one line with
nothing of the call in it. That is a call refused here, by the seat's policy, for references with no one reading
or because the seat is not offered the tool. It is also a `create_conversation` or `edit_wiki` the host refused or
whose answer does not show it was made.

A launch may ask for a record that orders attempts (`receipts.ATTEMPTS`). The seat file then says so, and the
bridge saves each `submit_result` as an attempt when it arrives, saves every refused write for every seat,
and saves a receipt for each `get_message` by ID of a target the record assigns the seat. It starts only when
that record binds the seat to the policy and form its file holds. A seat on any other run is served as before.

A form may name the kinds of result its seat can submit (`results.ResultForm.kinds`). The tool, its shapes and
every refusal then name only those, and a result of any other kind is turned away like any other that does not
fit. Such a form starts a bridge only on a run whose record seals it. On a run that asks for
`receipts.DIAGNOSTICS`, each rejection is saved with the place of the field (`ResultForm.code`) and each
blocked submission with its cause. Nothing a model or a check wrote is saved for either.

On a run that asks for `receipts.EVIDENCE`, a seat whose policy names `report_outcome` is offered that tool. It
is the bridge's own and reaches no host. It saves the seat's one private conclusion, a word from
`receipts.CONCLUSIONS`, about a post the seat's own log shows it inspected or read (`conclude`). It posts
nothing, is no attempt and settles no send. Each start of a bridge on such a run also saves readings of
`baton.monotonic` at the steps of its start (`receipts.BRIDGE_MARKS`), and serves the same without them.
"""

from __future__ import annotations

import json
import sys
from typing import Any

import anyio
import httpx2
from mcp import Client, types
from mcp.client.streamable_http import streamable_http_client
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from baton import send_proof
from baton.config.profiles import REVISION_HEADER
from baton.errors import InvalidRequest
from baton.swarm import policy, receipts, results

# Identify yourself, find the topics, threads and open posts already there, read them, follow a post to the posts
# that review or correct it, post or start a thread in a topic, and use the wiki layers a guest may. A seat gets
# `get_message` only from a host that offers it, as with every tool here.
TOOLS = (
    "whoami",
    "list_topics",
    "get_topic",
    "list_conversations",
    "read_history",
    "list_open_posts",
    "list_references",
    "inspect_open_post",
    "read_for_you",
    "search",
    "get_message",
    "send_message",
    "create_conversation",
    "read_wiki",
    "list_wiki",
    "search_wiki",
    "edit_wiki",
)
# Proofs the bridge supplies or withholds itself. A seat holds no topic grant.
PROOFS = ("token", "grant_token")


def offered(tool: types.Tool) -> types.Tool:
    """The host's tool as the model sees it, with the proof arguments neither listed nor required."""
    schema = dict(tool.input_schema)
    schema["properties"] = {name: value for name, value in schema.get("properties", {}).items() if name not in PROOFS}
    if "required" in schema:
        schema["required"] = [name for name in schema["required"] if name not in PROOFS]
    return tool.model_copy(update={"input_schema": schema})


def restricted(hosted: dict[str, types.Tool], limits: policy.Policy | None) -> dict[str, types.Tool]:
    """The host's tools a seat is offered under its policy, as the model sees them. A policy only takes away."""
    shown = {name: offered(tool) for name, tool in hosted.items() if limits is None or limits.offers(name)}
    if limits is None:
        return shown
    narrowed = {name: limits.schema(name, tool.input_schema) for name, tool in shown.items()}
    return {name: tool.model_copy(update={"input_schema": narrowed[name]}) for name, tool in shown.items()}


def permitted(limits: policy.Policy | None, shown: types.Tool, given: dict[str, Any] | None) -> dict[str, Any] | None:
    """The model's arguments as the seat's policy lets them through, judged by the schema the model was shown.

    A call outside the policy raises `policy.Refused`.
    """
    return given if limits is None else limits.call(shown.name, given, shown.input_schema)


def forwarded(tool: types.Tool, given: dict[str, Any] | None, binding: str) -> dict[str, Any]:
    """What the host is sent for the model's call. The seat's binding goes only to a tool whose schema takes one."""
    arguments = {name: value for name, value in (given or {}).items() if name not in PROOFS}
    if "token" in tool.input_schema.get("properties", {}):
        arguments["token"] = binding
    return arguments


def scrubbed(result: types.CallToolResult, secrets: tuple[str, ...]) -> types.CallToolResult:
    """The host's answer with any echo of a credential blanked, such as a validation error quoting its input."""
    raw = result.model_dump_json(by_alias=True)
    if not any(secret in raw for secret in secrets):
        return result
    for secret in secrets:
        raw = raw.replace(secret, "[redacted]")
    return types.CallToolResult.model_validate_json(raw)


def _refusal(text: str) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], is_error=True)


# What a seat is told about a send that nothing here can settle. Every one is fixed words. Nothing the host,
# the transport or an exception said is put into them.
MAY_EXIST = (
    "The post may already be on the board. Stop here. Do not send this again, with this or any other "
    "request_id, until a supervisor has reconciled this send"
)
LOST = f"the host's reply to this send was lost. {MAY_EXIST}"
UNPROVEN = f"the host's reply to this send does not show whether it stored the post. {MAY_EXIST}"
UNSAVED = f"the host answered, but this run's record of it could not be saved. {MAY_EXIST}"
UNREADABLE = "no send occurred: references gives a key twice, so it has no one reading and nothing was sent"
NOT_SAVED = "no send occurred: this run's record could not be saved, so the message was not sent"
SETTLED = (
    "no send occurred now: this seat's one result is already on the board or may be. Stop here. Only a "
    "supervisor can reconcile it"
)
SPENT = "no send occurred: this seat has no corrections left. Stop here"
MISBOUND = "no send occurred: this run's record does not assign this seat that result. Stop here"
# What a seat is told about an inspection whose answer is not the host's receipt for it. Fixed words too.
INSPECTION_LOST = (
    "the host's reply to this inspection was lost. The host may have recorded it. Call again with the same "
    "arguments to open the post"
)
NOT_RECORDED = (
    "the host's reply is not its receipt for a recorded inspection, so the post was not opened here. This "
    "host may not record inspections. An ordinary read is not an inspection"
)
# The tools that write to the board or the wiki. A call to one that the bridge itself refuses is noted in a record.
WRITES = results.WRITERS | {results.TOOL}
# The bridge's own tool for a seat's one private conclusion, as the model sees it. The seat names a word and a
# post, and the opening only when it inspected that post in more than one. It names no run, seat or assignment.
OUTCOME_TOOL = types.Tool(
    name=policy.OUTCOME,
    description=(
        "Privately record your one conclusion about a post you inspected, or read by its exact ID as an assigned "
        "target, when you are finishing without posting about it. It posts nothing and no other agent sees it. "
        "Call it once. It is not a way to answer, and it does not replace a post you were able to make."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "outcome": {"type": "string", "enum": list(receipts.CONCLUSIONS)},
            "message_id": {"type": "string", "pattern": "^msg_[a-f0-9]{16}$"},
            "resolution_seen": {"type": "string", "pattern": "^msg_[a-f0-9]{16}$"},
        },
        "required": ["outcome", "message_id"],
        "additionalProperties": False,
    },
)
# What a seat is told of a conclusion that was not saved, by the log's own word for it (`receipts.CONCLUDED`).
# Fixed words, and nothing the model sent is repeated in them. One that was saved is answered as JSON.
CONCLUDED = {
    "conflict": "not recorded: this seat already left another conclusion, and that one stays as it is",
    "unbound": (
        "not recorded: give one of the listed outcomes and the message_id of a post this seat inspected, or read "
        "by its exact ID as an assigned target. Give resolution_seen when you inspected it in more than one opening"
    ),
    "unavailable": "not recorded: this run's record takes no conclusion now",
}


async def relay(host: Any, name: str, arguments: dict[str, Any], secrets: tuple[str, ...]) -> types.CallToolResult:
    """Forward one call that no record covers. The model reads a transport or protocol failure as a tool error.

    A `send_message` is judged as on a recorded run, though nothing is saved. A stored post and a host
    refusal are passed on as the host gave them, scrubbed. A reply that is lost or that proves nothing gets
    the same fixed warning as a recorded one, in place of whatever came back. The arguments go on as sent.
    """
    send = name == "send_message"
    try:
        sent = send_proof.as_sent(arguments) if send else arguments
    except send_proof.RepeatedKey:
        return _refusal(UNREADABLE)
    try:
        result = scrubbed(await host.call_tool(name, arguments), secrets)
    except Exception as error:
        return _refusal(LOST if send else f"the host call failed ({type(error).__name__})")
    if send and send_proof.verdict(send_proof.answer_of(result), bool(result.is_error), sent)["status"] == "unknown":
        return _refusal(UNPROVEN)
    return result


def reply_path(
    shown: dict[str, types.Tool],
    limits: policy.Policy | None,
    form: results.AssignedForm | None,
    log: Any,
    question: str,
    conversation: str,
    sender: types.Tool | None = None,
    busy: bool = False,
) -> str | None:
    """Whether this seat has a way to post a linked answer to `question` in `conversation`, or None if unknown.

    Only what the bridge itself holds is read: the host's own `send_message` as `sender`, the tools as the
    seat is shown them, its policy, its result form and its log. Nothing the model sent, no alias and no policy
    revision is. No host is asked.

    A seat with a result form answers only through it. That needs the question among the form's targets, the
    form's conversation, a check that can run, no result posted, a correction left and a form that takes a
    kind which names its subject. A log that cannot say
    what is left gives None. So does `busy`, which says a result of this seat is being submitted right now, and
    a host whose `send_message` does not take the reply the form makes under the seat's binding.

    Any other seat answers with `send_message`. With none hosted or shown it has no path. A host whose tool
    takes no text, conversation or binding proves nothing either way, and gives None. A reply to the question
    and a review that names it are each tried against what the host takes, the shown schema and the seat's
    policy, exactly as a real call is. Either one passing is a path. Where the policy holds every send to
    some other parent, a review of the question must also reply to that parent. Whether the host would take
    that parent cannot be told from here, so that route alone gives None. Nothing of a trial is kept or sent.
    """
    taken = set(sender.input_schema.get("properties", {})) if sender is not None else set()
    needed = {"conversation_id", "text", "token"}
    if form is not None:
        standing = None if busy or log is None else log.standing()
        if standing is None:
            return None
        left = not standing[1] and standing[0] <= form.form.corrections
        # Only a kind that names its subject replies to it, so a form that takes none of those links nothing.
        left = left and any("subject" in results.KINDS[kind] for kind in form.form.allowed)
        if not (left and question in form.targets and form.conversation == conversation and form.form.runnable()):
            return "unavailable"
        return "allowed" if needed | {"reply_to"} <= taken else None
    send = shown.get(policy.SEND)
    if send is None or sender is None:
        return "unavailable"
    if not needed <= taken:
        return None
    listed = taken & send.input_schema.get("properties", {}).keys()

    def passes(linked: dict[str, Any]) -> bool:
        trial = {"conversation_id": conversation, "text": "-", **linked}
        try:
            return trial.keys() <= listed and permitted(limits, send, trial) is not None
        except policy.Refused:
            return False

    review = {"references": [{"kind": "review", "message_id": question}]}
    parents = limits.parents if limits is not None else None
    if passes({"reply_to": question}) or (not parents and passes(review)):
        return "allowed"
    return None if parents and passes(review | {"reply_to": parents[0]}) else "unavailable"


async def inspect(
    host: Any, log: Any, arguments: dict[str, Any], secrets: tuple[str, ...], replies: Any = None
) -> types.CallToolResult:
    """Forward one `inspect_open_post`, and pass the answer on only when it is the host's receipt or its refusal.

    The host records the inspection before it answers, so a lost reply may have left one. A repeat finds the
    same observation and adds nothing, so the model is told it may call again. A refusal in the host's fixed
    shape is passed on as given. Any other answer, such as a post served without a receipt, is replaced by
    fixed words and is never shown as an inspection. On a recorded run, `log` saves the receipt. A receipt that
    cannot be saved is still passed on, and the record then holds no proof that this seat inspected.

    `replies` is the bridge's own `reply_path` for this seat. It is asked about the question and the
    conversation of the host's checked receipt, and its answer is saved in the receipt's line. Without it, or
    when it fails, the line says nothing of a reply path and that stays unknown.
    """
    try:
        result = scrubbed(await host.call_tool(policy.INSPECT, arguments), secrets)
    except Exception:
        return _refusal(INSPECTION_LOST)
    answer = send_proof.answer_of(result)
    receipt = receipts.inspection(answer, bool(result.is_error), arguments)
    if receipt is None:
        refused = isinstance(answer, dict) and isinstance(answer.get("error"), str) and "post" not in answer
        return result if refused else _refusal(NOT_RECORDED)
    if log is not None:
        try:
            path = replies and replies(receipt["message_id"], answer["post"]["conversation_id"])
        except Exception:  # an inspection the host served is saved whatever went wrong here
            path = None
        log.inspected(receipt, path if path in receipts.REPLY_PATHS else None)
    return result


def note_blocked(log: Any, name: str) -> None:
    """On a recorded run, save that a call to a tool that writes came to nothing. Nothing of the call is kept.

    `log` is None for a seat that is not offered `inspect_open_post`, whose log then reads as it always did.
    """
    if log is not None and name in WRITES:
        log.blocked()


async def unrecorded_write(
    host: Any, noting: Any, name: str, arguments: dict[str, Any], secrets: tuple[str, ...]
) -> types.CallToolResult:
    """Forward one call to a tool that writes and that no send log covers, such as `create_conversation`.

    The answer is passed on as `relay` gives it. Unless it is one whole answer that is no error, the host
    refused the write or nothing shows it was made, and `noting` saves that as a refused write is saved.
    """
    result = await relay(host, name, arguments, secrets)
    answer = send_proof.answer_of(result)
    if result.is_error or not isinstance(answer, dict) or "error" in answer:
        note_blocked(noting, name)
    return result


async def assigned_read(
    host: Any, log: Any, arguments: dict[str, Any], secrets: tuple[str, ...]
) -> types.CallToolResult:
    """Forward one `get_message` on a run that orders attempts, and save what came back for an assigned target.

    When the call named one post by its ID, the answer is that
    post and no error, and the run's record names the post among this seat's targets, the log keeps its ID,
    its place and a digest of its text, and nothing else. A post a policy pins outside the assignment, an
    answer that is anything else and a read by conversation and place leave no line. Ordinary launches pass
    the answer through even without a saved line. Pipeline seats receive only the target's ID, sequence and
    text after a saved line. This is a read and never an inspection.
    """
    result = await relay(host, "get_message", arguments, secrets)
    answer = send_proof.answer_of(result)
    receipt = receipts.exact_read(answer, bool(result.is_error), arguments)
    saved = receipt is not None and log.read_exact(receipt)
    if saved:
        log.mark("first_read")  # optional, and only where the run's record keeps such readings
    if not getattr(log, "pipeline", False):
        return result
    # A post on a shared board can carry unrelated incoming links, replies and resolution steps.
    # Rebuild both MCP representations from the same exact read, never the surrounding board.
    if not saved:
        return _refusal("the assigned post could not be verified")
    post = {key: answer[key] for key in ("message_id", "seq", "text")}
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(post))], structured_content=post
    )


async def recorded_send(
    host: Any,
    log: Any,
    arguments: dict[str, Any],
    secrets: tuple[str, ...],
    payload: str | None = None,
    noting: Any = None,
    attempt: int | None = None,
    allowed: int = 0,
) -> types.CallToolResult:
    """Forward one `send_message` on a recorded run: the intent is saved first and the host's answer after.

    A send whose intent cannot be saved is not sent, and the model is told that no send occurred. The log
    judges the host's whole reply. A refusal and a stored post are passed on as the host gave them. A reply
    that is lost, that proves nothing or that cannot be saved leaves the send unknown in the record, and the
    model is told the post may exist and to stop. The reply is scrubbed of the seat's credentials before it
    is read, so an echo of one is never classified, saved or passed on. `payload` is the digest of an accepted
    result's text, and is saved with the intent. `noting` is the log again for a seat that may inspect. A send
    refused here for its unreadable references is then saved as a refused write, with nothing of the send.
    `attempt` is the saved attempt of a submitted result, which the intent is bound to before the host is called,
    and `allowed` its form's corrections. The log checks both again under the lock it saves the intent with.
    """
    try:
        arguments, send = log.intent(arguments, payload, attempt, allowed)
    except send_proof.RepeatedKey:  # before any intent is saved or anything is sent
        note_blocked(noting, policy.SEND)
        return _refusal(UNREADABLE)
    if send is None:
        return _refusal(NOT_SAVED)
    try:
        result = scrubbed(await host.call_tool("send_message", arguments), secrets)
    except Exception:  # no answer: the host may or may not have stored the post
        log.result(send, None, arguments)
        return _refusal(LOST)
    status = log.result(send, result, arguments)
    if status is None:
        return _refusal(UNSAVED)
    return _refusal(UNPROVEN) if status == "unknown" else result


async def submit(
    host: Any,
    log: receipts.SendLog,
    form: results.AssignedForm,
    given: dict[str, Any] | None,
    sender: types.Tool,
    binding: str,
    secrets: tuple[str, ...],
    noting: Any = None,
    attempt: int | None = None,
) -> types.CallToolResult:
    """Check one submitted result and forward it, or say why nothing was sent.

    `noting` is the log again for a seat that may inspect. A result refused because one is already posted or
    no corrections are left is then saved as a refused write, so the turn never reads as one that said nothing.

    The seat's own log decides what is left to it, so a restarted bridge starts no new count. Once a result is
    posted or may have been, no other is taken. A result that is turned away is saved as one fixed word, never
    calls the host, and uses one attempt. So does a check that is unavailable or anything else that goes wrong
    before the send. A send the host refused stored nothing and uses one attempt too.

    On a run whose record orders attempts, the attempt is saved first, before the result is read at all, and
    every way out then saves the one line that ends it. `attempt` is one that `in_turn` already saved when the
    call arrived. A submission that dies in between is left as an attempt with no end, which uses one
    correction and is never read as silence. Before the result is read or the check is run, the run's own
    record must assign this seat that workspace, assignment, policy and form, by the names and by the digest of
    the private limits the bridge was given. An accepted result then leaves only for the form's conversation,
    as a reply to one of its targets or to none. The check and the host's answer stay apart: a saved intent
    says the result passed, and only its result says what the host stored.

    Under a form that names its kinds the log counts more strictly (`SendLog._standing`): a send the host
    refused and a submission cut short each end the submitting, so the host is called at most once.

    What the model is told of a rejection comes from the form: only the kinds it takes, and a correction only
    while one is left. The log is given the form's name for the field, the check's declared reason and the
    cause of a blocked submission, and keeps them only on a run that asked for `receipts.DIAGNOSTICS`.
    """
    bound = None
    if log.ordered:
        attempt = log.attempt() if attempt is None else attempt
        if attempt is None:
            return _refusal(NOT_SAVED)
        noting = log  # an ordered log keeps every refused write, whatever the seat is offered
        bound = _record_of(log, form)
    standing = log.standing(attempt)
    if standing is None:
        return _refusal(NOT_SAVED)
    spent, posted = standing
    if posted or spent > form.form.corrections:
        if noting is not None:
            noting.blocked(attempt, "settled" if posted else "spent")
        return _refusal(SETTLED if posted else SPENT)
    if log.ordered and not form.assigned(bound):
        return _refusal(MISBOUND if log.blocked(attempt, "misbound") else NOT_SAVED)
    try:
        value = form.accept(given)
        text = form.text(value)
        await anyio.to_thread.run_sync(form.check, value, text)
    except results.Rejected as rejected:
        turned = rejected
    except Exception:  # a check that broke in a way of its own is a check that is unavailable
        turned = results.Rejected("result", "check_unavailable")
    else:
        made = form.send(value, text)
        if log.ordered and not form.assigned(bound, made):
            return _refusal(MISBOUND if log.blocked(attempt, "misbound") else NOT_SAVED)
        arguments, payload = forwarded(sender, made, binding), receipts.prompt_digest(text)
        return await recorded_send(host, log, arguments, secrets, payload, None, attempt, form.form.corrections)
    if not log.rejected(turned.problem, attempt, form.form.code(turned.where), turned.reason):
        return _refusal(NOT_SAVED)
    return _refusal(turned.told(form.form.corrections - spent, form.form.allowed))


def _record_of(log: receipts.SendLog, form: results.AssignedForm) -> dict[str, Any] | None:
    """The record's binding of this seat, only while `form` is the one in the limits the log checks it by."""
    held, pinned = log.limits.get("form"), (log.limits.get("policy") or {}).get("conversation")
    same = send_proof.written(held) == send_proof.written(form.seat_file()) and pinned == form.conversation
    return log.bound() if same else None


async def in_turn(turn: anyio.Lock, host: Any, log: receipts.SendLog, *call: Any) -> types.CallToolResult:
    """One `submit_result` call: its arrival is saved before it waits for any submission ahead of it.

    `call` is the rest of what `submit` takes. On a run that orders attempts the attempt is saved here, so a
    call that is cancelled while it waits stays on record as an attempt with no end. One that cannot be saved
    never waits, validates or sends. Arrivals are saved one after another, in the order they then run.
    """
    attempt = log.attempt() if log.ordered else None
    if log.ordered and attempt is None:
        return _refusal(NOT_SAVED)
    async with turn:
        return await submit(host, log, *call, attempt=attempt)


async def seated(host: Any, log: receipts.SendLog | None, binding: str) -> None:
    """Refuse to serve a seat of a run that orders attempts unless the host says its credentials are that seat's.

    Any other seat is served as it always was, and the host is not asked.

    The host's own `whoami` for the login and binding the bridge was handed must be the guest alias, code and
    workspace the run's record saved for this seat (`SendLog.seated`). So a file that holds another seat's
    binding starts no bridge, and no post of that seat can be saved as this one's. Nothing of the answer is kept.
    """
    if log is None or not log.ordered:
        return
    try:
        answer = await host.call_tool("whoami", {"token": binding})
    except Exception:
        answer = None
    if answer is None or answer.is_error or not log.seated(send_proof.answer_of(answer)):
        raise InvalidRequest("the host does not confirm the seat file's credentials as this run's seat")
    log.mark("identity_confirmed")


def _formed(
    seat: dict[str, Any], limits: policy.Policy | None, log: Any, hosted: dict[str, types.Tool]
) -> results.AssignedForm | None:
    """The seat's result form, checked again, or None for a seat with none. One that cannot be kept to raises.

    On a run that orders attempts, the run's own record must bind the seat to the policy and form its private
    file holds, by their digest. A file that was changed, or that lost either, starts no bridge.

    A form that names its kinds or its check's reasons starts one only on a run whose record seals or keeps
    them (`ResultForm.record_schema`), so no seat is served a restriction that nothing holds it to.
    """
    form = results.AssignedForm.read(seat.get("form"), limits)
    if form is not None and (log is None or policy.SEND not in hosted):
        raise InvalidRequest("a result form needs a recorded run and a host that offers send_message")
    if form is not None and log.schema < form.form.record_schema():
        raise InvalidRequest("the seat file's result form names kinds or reasons this run's record does not keep")
    if log is not None and log.ordered and log.bound() is None:
        raise InvalidRequest("the seat file's policy and form are not the ones this run's record binds the seat to")
    return form


def _mark(log: receipts.SendLog | None, phase: str) -> None:
    """Read one step of this bridge's start into the seat's log, where the run's record keeps such readings."""
    if log is not None:
        log.mark(phase)


def _logged(seat: dict[str, Any]) -> receipts.SendLog | None:
    """The seat's send log on a recorded run, or None. The launcher chose, and nothing the model sends reaches it."""
    if "record" not in seat:
        return None
    log = receipts.SendLog(seat["record"], {name: seat[name] for name in ("policy", "form") if name in seat})
    log.mark("bridge_started")
    return log


async def _catalog(host: Any, log: receipts.SendLog | None) -> dict[str, types.Tool]:
    """The host's tools a seat may be offered, by name, asked for once each time a bridge starts."""
    _mark(log, "host_connected")
    listed = (await host.list_tools()).tools
    _mark(log, "catalog_listed")
    return {tool.name: tool for tool in listed if tool.name in TOOLS}


def _concluding(limits: policy.Policy | None, log: receipts.SendLog | None) -> list[types.Tool]:
    """`report_outcome` for a seat whose policy names it, and nothing for any other seat.

    A policy that names it starts a bridge only on a run whose record keeps a conclusion (`receipts.EVIDENCE`),
    so no seat is offered a tool that would save nothing.
    """
    if limits is None or not limits.offers(policy.OUTCOME):
        return []
    if log is None or not log.evident:
        raise InvalidRequest("the seat file's policy offers report_outcome, which this run's record does not keep")
    return [OUTCOME_TOOL]


def conclude(log: receipts.SendLog, given: Any) -> types.CallToolResult:
    """One `report_outcome` call: save the seat's private conclusion, or say in fixed words why none was saved.

    The log decides everything (`SendLog.conclude`): the word must be a listed one, the post one this seat's
    own log holds a receipt for, and a second, different conclusion is refused and overwrites nothing. A call
    with any other argument is refused like an unbound one. Nothing is forwarded to the host, so no board
    action, attempt or send comes of it, and nothing of a refused call is kept.

    A saved conclusion is answered with `recorded`, and `repeated` when the same one was already there.
    """
    names = OUTCOME_TOOL.input_schema["properties"].keys()
    asked = given if isinstance(given, dict) and given.keys() <= names else {}
    word = log.conclude(asked.get("outcome"), asked.get("message_id"), asked.get("resolution_seen"))
    if word not in receipts.CONCLUDED[:2]:
        return _refusal(CONCLUDED[word])
    saved = json.dumps({"recorded": True, "repeated": word == receipts.CONCLUDED[1]})
    return types.CallToolResult(content=[types.TextContent(type="text", text=saved)], is_error=False)


def _serving(log: receipts.SendLog | None, limits: policy.Policy | None, route: Any) -> Any:
    """The bridge's handler for a call, around `route`, the one every seat has always had.

    It reads when the bridge began to serve and when its first call arrived, where the run's record keeps such
    readings. A seat that is offered `report_outcome` has that one call answered here. Every other call, and
    every call of any other seat, goes to `route` as it came.
    """
    concluding = bool(_concluding(limits, log))
    _mark(log, "serving")

    async def call_tool(ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        _mark(log, "first_call")
        if concluding and log is not None and params.name == policy.OUTCOME:
            return conclude(log, params.arguments)
        return await route(ctx, params)

    return call_tool


async def serve(seat: dict[str, Any]) -> None:
    headers = {"Authorization": f"Bearer {seat['bearer']}"}
    if "profile_revision" in seat:
        headers[REVISION_HEADER] = seat["profile_revision"]
    http = httpx2.AsyncClient(headers=headers, timeout=60)
    log = _logged(seat)
    limits = policy.Policy.read(seat.get("policy"))  # the launcher's choice too. A malformed one starts no bridge
    async with Client(streamable_http_client(seat["url"], http_client=http)) as host:
        hosted = await _catalog(host, log)
        form = _formed(seat, limits, log, hosted)
        await seated(host, log, seat["binding"])  # the last private handoff, for a seat of an ordered run
        sender = hosted.get(policy.SEND)
        shown = restricted(hosted, limits)
        hosted = {name: hosted[name] for name in shown}
        tools = [*shown.values(), *([] if form is None else [form.tool()]), *_concluding(limits, log)]
        secrets = (seat["bearer"], seat["binding"])
        # Only a seat that may inspect has its refused writes saved. Any other seat's log reads as it always did.
        # A log that orders attempts keeps them for every seat, so a write that went round a form is on record.
        ordered = log is not None and log.ordered
        noting = log if policy.INSPECT in hosted or ordered else None
        one_result = anyio.Lock()  # a client may call twice at once, and the second must see what the first did

        def replies(question: str, conversation: str) -> str | None:
            # A result being submitted holds the lock until its intent is saved, so the log is not yet current.
            return reply_path(shown, limits, form, log, question, conversation, sender, one_result.locked())

        async def list_tools(ctx: Any, params: Any) -> types.ListToolsResult:
            return types.ListToolsResult(tools=tools)

        async def call_tool(ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
            if form is not None and params.name == results.TOOL:
                assert log is not None and sender is not None  # `_formed` saw both
                call = (form, params.arguments, sender, seat["binding"], secrets, noting)
                return await in_turn(one_result, host, log, *call)
            if params.name not in hosted:
                note_blocked(noting, params.name)
                refusal = types.TextContent(type="text", text=f"{params.name} is not offered to a swarm seat")
                return types.CallToolResult(content=[refusal], is_error=True)
            try:
                given = permitted(limits, shown[params.name], params.arguments)
            except policy.Refused as outside:
                note_blocked(noting, params.name)
                return _refusal(str(outside))
            arguments = forwarded(hosted[params.name], given, seat["binding"])
            if params.name == policy.INSPECT:
                return await inspect(host, log, arguments, secrets, replies)
            if ordered and params.name == "get_message":
                return await assigned_read(host, log, arguments, secrets)
            if log is not None and params.name == "send_message":
                return await recorded_send(host, log, arguments, secrets, noting=noting)
            if params.name in WRITES:
                return await unrecorded_write(host, noting, params.name, arguments, secrets)
            return await relay(host, params.name, arguments, secrets)

        server = Server("baton", on_list_tools=list_tools, on_call_tool=_serving(log, limits, call_tool))
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) != 1:
        print("usage: python -m baton.swarm.bridge SEAT_FILE", file=sys.stderr)
        return 2
    with open(arguments[0], encoding="utf-8") as file:
        seat = json.load(file)
    anyio.run(serve, seat)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
