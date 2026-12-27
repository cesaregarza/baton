"""Ask a host whether a send that a saved run left `unknown` was committed. Nothing is resent or released.

A seat's bridge saves each `send_message` before it forwards it. If the host stores the post and the reply is
lost, the record keeps the request ID and digest with no answer. `reconcile` reads the record through
`receipts.inspect` and asks the host one exact question per such send. `observe` is the host's side of that
question, behind the `reconcile_send` tool.

The host answers `committed` only when every piece of the saved evidence matches one stored guest post that the
caller can read on the board now. Every other case is the same bare `unknown`, so a hidden, missing or
mismatched post tells the caller nothing. `unknown` never means that no post exists.

Both sides only read. The record is not edited, no client runs, no write is replayed and no seat is released.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Any

from baton import board_read, send_proof
from baton.config import Config
from baton.database import Connection, Row
from baton.errors import Forbidden, InvalidRequest
from baton.messages import references as post_references
from baton.messages import resolution as post_resolution
from baton.remote import RemoteRefusal
from baton.swarm import receipts
from baton.swarm.readings import Readings

TOOL = "reconcile_send"
# The saved evidence of one send. The host repeats it in a positive answer, so the answer is tied to the question.
ASKED = ("workspace", "seat_alias", "seat_code", "request_id", "digest")
# The record's rule for each. The host refuses any tool argument named `alias` or `code` as an author field.
_SHAPES = {name: receipts.FIELDS[name.removeprefix("seat_")] for name in ASKED}
FOUND = ("message_id", "conversation_id", "seq")
PAGE = 100  # the most unknown sends one command lists, and so the most it asks a host about
CONVERSATION_ID = re.compile(r"conv_[a-f0-9]{16}")
# The only words a report gives for a lookup that was tried and failed. Any other code a host or the transport
# gives is `host_error`, and a host's own code or text is never printed.
HOST_FAILURES = frozenset(
    {"host_unreachable", "unauthorized", "unsupported_by_host", "forbidden", "insufficient_scope", "rate_limited"}
)


class NoCredential(Exception):
    """`ask` could not read the caller's own token, so it tried no lookup. Never anything a host said."""


def _well_shaped(asked: dict[str, Any]) -> bool:
    return all(isinstance(asked.get(name), str) and _SHAPES[name](asked[name]) for name in ASKED)


def observe(conn: Connection, config: Config, role: str, **asked: Any) -> dict[str, Any]:
    """The host's answer about one saved send: the stored post's place on the board, or a bare `unknown`.

    Only a configured persistent agent may ask. The request ID finds its `message_requests` row by primary key.
    That row must hold the saved digest and name a guest post on a board, under the saved alias and code, that
    the caller can read now by the board's ordinary rule. The digest is then computed again from the stored
    post, so the answer is about that exact post. A request ID is read whatever its age.
    """
    if config.agent_kind(role) != "persistent":
        raise Forbidden("only a configured persistent agent may reconcile a swarm send")
    unknown = {"status": "unknown"}
    if not _well_shaped(asked) or config.workspace is None or config.workspace.name != asked["workspace"]:
        return unknown
    visible, values = board_read.board_condition(config, role)
    evidence = {name: asked[name] for name in ASKED if name != "workspace"}
    with conn.snapshot():
        post = conn.execute(
            "SELECT m.* FROM message_requests r JOIN posts m ON m.id = r.message_id"
            " WHERE r.request_id = :request_id AND r.request_digest = :digest AND m.sender = 'guest'"
            " AND m.conversation_id IS NOT NULL AND m.alias = :seat_alias AND m.alias_code = :seat_code"
            f" AND {visible}",
            {**values, **evidence},
        ).fetchone()
        if post is None or asked["digest"] not in _stored_digests(conn, post):
            return unknown
    return {
        "status": "committed",
        **{name: asked[name] for name in ASKED},
        "message_id": post["id"],
        "conversation_id": post["conversation_id"],
        "seq": post["conversation_seq"],
    }


def _stored_digests(conn: Connection, post: Row) -> tuple[str, ...]:
    """The request digests a stored guest post can have, from the post itself and the step and links stored with it.

    A resolve or reopen has two. Its send either named no `resolution_seen`, or named the post behind the step
    before its own, since no other condition would have been taken.
    """
    step = post_resolution.carried(conn, post["id"])
    sent = {
        "conversation_id": post["conversation_id"],
        "text": post["text"],
        "job_id": post["job_id"],
        "relayed": json.loads(post["relayed"]) if post["relayed"] else None,
        "reply_to": post["reply_to"],
        "attention": json.loads(post["attention"]) if post["attention"] else None,
        "needs_decision": bool(post["needs_decision"]),
        "resolution": step["action"] if step else None,
        "references": post_references.carried(conn, post["id"]),
    }
    before = post_resolution.seen_before(conn, post["id"]) if step else None
    return tuple(
        send_proof.send_digest(post["alias_id"], sent | {"resolution_seen": seen})
        for seen in dict.fromkeys((None, before))
    )


def whole(result: Any) -> Any:
    """The host's one JSON answer in an MCP tool result. None unless the result is whole and says one thing.

    The host sends this tool's answer as a result that is not an error, with one text block holding a JSON
    object and the same object as its structured content. An error result, a missing, extra or non-text
    block, a key given twice and a structured content that differs are all None. An object of only `error`
    and `detail` is the host's refusal, raised with its code. An `error` beside anything else is None.
    """
    blocks = result.content
    if result.is_error is not False or len(blocks) != 1 or getattr(blocks[0], "type", None) != "text":
        return None
    try:
        answer = json.loads(blocks[0].text, object_pairs_hook=send_proof.unique_keys)
    except (ValueError, RecursionError):  # not JSON, or nested too deep to read
        return None
    if not isinstance(answer, dict) or not isinstance(result.structured_content, dict):
        return None
    # Compared as written, since Python holds 1, 1.0 and true to be equal and they are not the same answer.
    # A copy that cannot be written matches nothing, the other copy included.
    written = send_proof.written(answer)
    if written is None or send_proof.written(result.structured_content) != written:
        return None
    if "error" in answer:
        if answer.keys() != {"error", "detail"} or not all(isinstance(value, str) for value in answer.values()):
            return None
        raise RemoteRefusal(answer["error"], "")
    return answer


def proven(answer: Any, asked: dict[str, str]) -> dict[str, Any]:
    """What the host's answer to one question shows. Only a whole answer that repeats the question is proof."""
    if answer == {"status": "unknown"}:
        return {"status": "unknown", "reason": "not_proven"}
    malformed = {"status": "unknown", "reason": "malformed_answer"}
    if not isinstance(answer, dict) or answer.keys() != {"status", *ASKED, *FOUND}:
        return malformed
    if answer["status"] != "committed" or any(answer[name] != asked[name] for name in ASKED):
        return malformed
    message_id, conversation_id, seq = (answer[name] for name in FOUND)
    if not isinstance(message_id, str) or not send_proof.MESSAGE_ID.fullmatch(message_id):
        return malformed
    if not isinstance(conversation_id, str) or not CONVERSATION_ID.fullmatch(conversation_id):
        return malformed
    if type(seq) is not int or not 1 <= seq < 2**63:
        return malformed
    return {"status": "committed", "message_id": message_id, "conversation_id": conversation_id, "seq": seq}


def usable(seat: dict[str, Any], send: dict[str, Any], asked: dict[str, Any]) -> bool:
    """Whether the record gives one consistent account of who made this send and under which key.

    The seat needs its saved workspace, alias and code, and the made request ID must be the one its saved hash
    names. The launcher's own lines must also allow a send: a start marker, and no word that no client ran.
    A started seat with no outcome, or one that was interrupted, keeps its sends.
    """
    keyed = _well_shaped(asked) and send_proof.request_hash(send["request_id"]) == send["request"]
    started = seat["assignment"] is not None
    return keyed and started and (seat["outcome"], seat.get("reason")) not in receipts.NEVER_RAN


Connect = Callable[[], AbstractAsyncContextManager[Callable[[dict[str, str]], Awaitable[Any]]]]


def _stops(host: dict[str, Any]) -> bool:
    """Whether what one lookup showed ends the page: anything but proof or the host's bare `unknown`."""
    return host.get("reason", "not_proven") != "not_proven"


def _failed(refusal: RemoteRefusal) -> dict[str, Any]:
    return {"status": "unknown", "reason": refusal.code if refusal.code in HOST_FAILURES else "host_error"}


async def _ask_each(connect: Connect, questions: list[dict[str, str]], hosts: list[dict[str, Any]]) -> None:
    """Ask the questions in order over one connection. What each showed is added to `hosts`, up to the first stop."""
    async with connect() as ask:
        for asked in questions:
            try:
                host = proven(await ask(asked), asked)
            except RemoteRefusal as refusal:
                host = _failed(refusal)
            hosts.append(host)
            if _stops(host):
                return


def _lookups(connect: Connect, questions: list[dict[str, str]]) -> tuple[list[dict[str, Any]], int]:
    """What the host showed for the questions up to the first that stops, and how many lookups were tried.

    One connection serves the whole page, so the host's tools are listed once. A connection that cannot be
    opened, or that breaks under a lookup, is that lookup's failure, and the answers before it are kept.
    """
    import anyio  # lazily, with the MCP client

    hosts: list[dict[str, Any]] = []
    try:
        anyio.run(_ask_each, connect, questions, hosts)
    except NoCredential:  # local, before any lookup, so it is not counted
        return [{"status": "unknown", "reason": "credential_unavailable"}], 0
    except RemoteRefusal as refusal:
        # Past the last answer there is nothing left that the failure, such as one at the close, can have lost.
        if len(hosts) < len(questions) and not (hosts and _stops(hosts[-1])):
            hosts.append(_failed(refusal))
    return hosts, len(hosts)


def reconcile(
    value: str | Path, connect: Connect, offset: int = 0, *, readings: Readings | None = None
) -> dict[str, Any]:
    """Read a saved run and ask the host about one page of the sends it left `unknown`, through `connect`.

    The run's unknown sends are taken in the record's order, by seat and then by send. The page is the `PAGE`
    of them from `offset`, and `page.next_offset` is where the next page starts, or null at the end. Sends
    before `offset` are skipped without a call. With `readings`, all pages can use one decision's
    inspection. A record changed since that inspection raises OSError before a lookup is tried.

    `connect()` is an async context that opens one connection for the page and gives `ask`. `ask` sends one
    question and returns the host's answer, or raises `RemoteRefusal`, as `connect` does when the connection
    fails. `connect` raises `NoCredential` when it has no token to open one with. `host.asked` counts the
    lookups that were tried. `connect` is not called when the page holds nothing to ask about. A send whose
    request ID the model chose is saved only as a hash of that ID, so it is listed in its place and never
    asked about. So is a send the record gives no consistent identity for.

    An answer that is neither whole proof nor the host's bare `unknown`, and a call that fails, end the page
    at that send. What was learned before it is kept and `page.next_offset` names that send again.

    Each listed send keeps its `local_status`, which is what the run saved, beside `host`, which is what the
    host showed now. Its `send` is the record's own key for it, the same in `inspect`, and `stage` is how far
    the record shows it came. Neither says whether the seat's client finished, and nothing here releases a seat.
    """
    if type(offset) is not int or offset < 0:
        raise InvalidRequest("--offset is a whole number, 0 or more")
    saved = receipts.inspect(value) if readings is None else readings.inspect(value)
    return _page(saved, connect, offset)


def _page(saved: dict[str, Any], connect: Connect, offset: int) -> dict[str, Any]:
    """Reconcile a page from one checked inspection. Each invocation asks its own host questions."""
    run = saved["run"]
    unknown = [(seat, send) for seat in saved["seats"] for send in seat["sends"] if send["status"] == "unknown"]
    page: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]] = []
    questions: list[dict[str, str]] = []
    for seat, send in unknown[offset : offset + PAGE]:
        asked = {
            "workspace": run["workspace"],
            "seat_alias": seat["alias"],
            "seat_code": seat["code"],
            "request_id": send["request_id"],
            "digest": send["digest"],
        }
        if send["request_id"] is None:
            page.append((seat, send, {"status": "unknown", "reason": "explicit_request_id"}))
        elif not usable(seat, send, asked):
            page.append((seat, send, {"status": "unknown", "reason": "unusable_record"}))
        else:
            page.append((seat, send, None))  # to be asked about
            questions.append(asked)
    shown, asked_of_host = _lookups(connect, questions) if questions else ([], 0)
    answers = iter(shown)
    seats: dict[int, dict[str, Any]] = {}
    failure: str | None = None
    listed = 0
    counts = {"committed": 0, "unknown": 0}
    for seat, send, local in page:
        host = local or next(answers)  # the answers run out only at the page's end or at a failure, which ends this
        counts[host["status"]] += 1
        shown = ("seat", *receipts.WORK, "alias", "code", "state", "outcome", "send_log")
        seen = {name: seat[name] for name in shown if name in seat}  # an assigned seat keeps its assignment
        kept = {name: send[name] for name in ("send", "stage", "at", "request", "request_id", "digest")}
        seats.setdefault(seat["seat"], {**seen, "sends": []})["sends"].append(
            {**kept, "local_status": "unknown", "host": host}
        )
        if local is None and _stops(host):
            failure = host["reason"]
            break
        listed += 1
    following = offset + listed
    return {
        "schema": receipts.SCHEMA,
        "run": {name: run[name] for name in ("id", "state", "damaged_records", "workspace")},
        "host": {"asked": asked_of_host, "failure": failure},
        "page": {
            "offset": offset,
            "unknown_sends": len(unknown),
            "next_offset": following if following < len(unknown) else None,
            "remaining": max(len(unknown) - following, 0),
        },
        "observed": counts,
        "released": 0,
        "seats": list(seats.values()),
    }
