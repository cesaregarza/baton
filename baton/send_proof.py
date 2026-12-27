"""Send proof shared by host validation, remote clients and recorded seats.

These rules read only the supplied request and reply. They never send, consult a board
or open a run record.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from baton import events

# The host's refusals of `send_message` that mean it stored nothing.
SEND_REFUSALS = frozenset(
    {
        "invalid_request",
        "idempotency_conflict",
        "request_too_old",
        "forbidden",
        "forbidden_field",
        "conversations_disabled",
        "unknown_conversation",
        "not_a_participant",
        "conversation_rate_limited",
        "unknown_message",
        "unknown_role",
        "insufficient_scope",
        "limit_exceeded",
        "rate_limited",
    }
)
# The limits a guest post can hit. The host names which beside `limit_exceeded`.
POST_LIMITS = ("posts_per_alias", "posts_per_credential")
# What a newer host's `resolution` argument may ask for.
RESOLUTIONS = ("open", "resolve", "reopen")
MESSAGE_ID = re.compile(r"msg_[a-f0-9]{16}")
REQUEST_ID = re.compile(r"[0-9]{8}T[0-9]{6}Z-[a-f0-9]{12}")  # the format of a request ID the host or a bridge makes
# Every key the host's receipt for a stored conversation post may hold.
RECEIPT = frozenset({"message_id", "conversation_id", "seqs", "request_id", "created", "resolution", "references"})
# Every key of the host's receipt for a stored direct message, all of them always there.
DIRECT_RECEIPT = frozenset({"message_id", "seq", "request_id", "created"})


def _matches(pattern: re.Pattern[str], *, optional: bool = False) -> Any:
    return lambda value: (optional and value is None) or (isinstance(value, str) and bool(pattern.fullmatch(value)))


def _whole(low: int, high: int) -> Any:
    return lambda value: type(value) is int and low <= value <= high


def request_hash(request_id: str) -> str:
    """What a record saves as `request` for a request ID. A made ID is trusted only beside this hash of itself."""
    return hashlib.sha256(request_id.encode()).hexdigest()


class RepeatedKey(ValueError):
    """A JSON object gives a key twice, so it has no one reading."""


def unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """A JSON object's pairs as a dict. A key given twice is refused, where the stock parser keeps the last."""
    made = dict(pairs)
    if len(made) != len(pairs):
        raise RepeatedKey("an object gives a key twice")
    return made


def written(value: Any) -> str | None:
    """One spelling of a JSON value, with each number and truth value kept as its own kind. None if it has none."""
    try:
        return json.dumps(value, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        return None


def as_sent(arguments: dict[str, Any]) -> dict[str, Any]:
    """The arguments as the host reads them: a `references` string that spells a JSON list is that list.

    The host's `send_message` takes the list in either spelling, and stores, digests and answers with the
    list. So the list is what a bridge saves a digest of, forwards and compares the answer with. Any other
    string stays the string it was sent as, for the host to refuse. Nothing is checked, dropped or repaired.

    A string that gives a key twice raises `RepeatedKey`. The stock parser would keep the last of the two and
    make a list the caller never plainly named, so the bridge sends nothing for it.
    """
    given = arguments.get("references")
    if not isinstance(given, str):
        return arguments
    try:
        spelled = json.loads(given, object_pairs_hook=unique_keys)
    except RepeatedKey:
        raise
    except (ValueError, RecursionError):
        return arguments
    return {**arguments, "references": spelled} if isinstance(spelled, list) else arguments


def answer_of(reply: Any) -> Any:
    """The host's one JSON answer in an MCP tool result. None unless the whole result says one thing.

    A host gives its answer as one text block of JSON, as structured content, or as both. Given both, they
    must hold the same answer, value for value and kind for kind. A second block, a block that is not text,
    text that is not JSON or that gives a key twice, and two parts that differ are all None. So no one part
    of a mixed result is ever read alone.

    Structured content may wrap the answer as `{"result": answer}` and nothing else. Beside text it must be
    the text's answer, bare or wrapped so. An object that holds `result` beside any other key is no envelope
    and no answer, since it could be read either way, and is None wherever it appears.
    """
    blocks, structured = reply.content, reply.structured_content
    if len(blocks) > 1 or not (structured is None or isinstance(structured, dict)):
        return None
    if not blocks:
        wrapped = structured is not None and structured.keys() == {"result"}
        answer = structured["result"] if wrapped else structured
    elif getattr(blocks[0], "type", None) != "text":
        return None
    else:
        try:
            answer = json.loads(blocks[0].text, object_pairs_hook=unique_keys)
        except (ValueError, RecursionError):  # not JSON, or nested too deep to read
            return None
        if structured is not None:
            same = written(answer)
            if same is None or written(structured) not in (same, written({"result": answer})):
                return None
    return None if isinstance(answer, dict) and "result" in answer else answer


def plain_error(reply: Any) -> bool:
    """Whether a reply is an error in plain words, as one flagged text block with nothing beside it.

    JSON, whole or cut short, is no plain words. The MCP SDK answers in words when it refuses arguments, and
    also when a tool fails partway. So they are no evidence of whether anything was stored. They can quote
    the arguments, so they are never given to a caller to print.
    """
    blocks = reply.content
    alone = reply.is_error and reply.structured_content is None and len(blocks) == 1
    if not alone or getattr(blocks[0], "type", None) != "text":
        return False
    text = blocks[0].text.strip()
    if not text or text[0] in '{["':
        return False
    try:
        json.loads(text)
    except ValueError:
        return True
    return False


def send_digest(alias_id: str, arguments: dict[str, Any]) -> str:
    """The digest the host keeps in `message_requests` for this guest post, from the same fields.

    `resolution_seen` is a condition, so it is kept whenever it was supplied, whatever its value. Only None is
    the same as leaving it out. The host stores a conditional step only under a real message ID, so an empty
    or malformed condition has a digest no stored post can have. A host from before the argument drops it and
    stores an unconditional step, and that step's digest is then never the one saved here.
    """
    attention = arguments.get("attention")
    if isinstance(attention, list) and all(isinstance(role, str) for role in attention):
        attention = list(dict.fromkeys(attention))
    optional = {name: arguments.get(name) for name in ("relayed", "reply_to", "references", "resolution")}
    optional["attention"] = attention
    seen = arguments.get("resolution_seen")
    body = {
        "sender": "guest",
        "conversation_id": arguments.get("conversation_id"),
        "text": arguments.get("text"),
        "alias_id": alias_id,
        "job_id": arguments.get("job_id"),
        **{name: value for name, value in optional.items() if value},
        **({"needs_decision": True} if arguments.get("needs_decision") else {}),
        **({} if seen is None else {"resolution_seen": seen}),
    }
    return events.request_digest("send", body)


def verdict(
    answer: Any,
    is_error: bool,
    sent: dict[str, Any],
    *,
    direct: bool = False,
    refusals: frozenset[str] = SEND_REFUSALS,
) -> dict[str, str]:
    """What the host's answer to one send proves. Only a whole, matching answer is evidence either way.

    A stored post is the host's receipt for this send and nothing else (`_receipt`). A refusal is one of the
    listed codes in the host's fixed shape (`_refusal`). Everything else is `unknown`: the post may or may
    not be on the board.

    A seat's bridge uses the defaults. The remote CLI also sends direct messages, whose receipt has a shape of
    its own (`_direct_receipt`), and names its own `refusals`, since a role can get one a guest cannot.
    `SEND_REFUSALS` is also what a saved record may hold, so it is not widened for the CLI.
    """
    if not isinstance(answer, dict):
        return {"status": "unknown"}
    if "error" in answer:
        refusal = _refusal(answer, refusals)
        return {"status": "refused", "refusal": refusal} if refusal else {"status": "unknown"}
    if is_error or not (_direct_receipt if direct else _receipt)(answer, sent):
        return {"status": "unknown"}
    return {"status": "confirmed" if answer["created"] else "replayed", "message_id": answer["message_id"]}


def unrecorded(answer: Any, is_error: bool, sent: dict[str, Any]) -> tuple[str, str] | None:
    """The requested effect an otherwise whole conversation receipt fails to prove, and the stored post's ID.

    The effect is `resolution`, which covers its target and its condition, or `references`. None when the
    receipt is no proof of the post itself, or when nothing was requested that it could have missed.
    """
    if not isinstance(answer, dict):
        return None

    def found(*left_out: str) -> str | None:
        bare, asked = ({k: v for k, v in part.items() if k not in left_out} for part in (answer, sent))
        return verdict(bare, is_error, asked).get("message_id")

    stored = found("resolution", "resolution_seen", "references")
    if stored is None:
        return None
    effect = "resolution" if found("references") is None else "references"
    return None if sent.get(effect) is None else (effect, stored)


def _request_key(answer: dict[str, Any], sent: dict[str, Any]) -> str | None:
    """The request ID a receipt must hold. With none sent it is the host's own, in the format the host makes."""
    key = sent.get("request_id") or answer.get("request_id")
    made = bool(sent.get("request_id")) or _matches(REQUEST_ID)(key)
    return key if made and isinstance(key, str) else None


def _direct_receipt(answer: dict[str, Any], sent: dict[str, Any]) -> bool:
    """Whether an answer is exactly the host's receipt for this direct message.

    It holds the message, its whole-number place in the mailbox, the request ID and `created`. It does not
    name the recipient, so it cannot prove one. The host refuses what only a conversation send carries. A
    receipt for a direct message that asked for any of it comes from a host that dropped it, and is no proof.
    """
    only_in_threads = ("reply_to", "attention", "resolution", "references", "resolution_seen")
    if sent.get("needs_decision") or any(sent.get(name) is not None for name in only_in_threads):
        return False
    if answer.keys() != DIRECT_RECEIPT or type(answer["created"]) is not bool:
        return False
    key = _request_key(answer, sent)
    placed = _matches(MESSAGE_ID)(answer["message_id"]) and _whole(1, 2**63 - 1)(answer["seq"])
    return placed and key is not None and answer["request_id"] == key


def _receipt(answer: dict[str, Any], sent: dict[str, Any]) -> bool:
    """Whether a success-shaped answer is exactly the host's receipt for this send.

    The receipt holds `message_id`, `created`, `request_id` and `conversation_id`, and may hold `seqs`, each
    mailbox recipient's whole-number seq. Any other key, such as a status or an error's detail, makes it no
    receipt. The conversation is the one sent. The request ID is the one sent, or with none sent it is one in
    the format the host makes. `references` is there only if a list was sent, and is that list. `resolution`
    is there only if one was sent, and names that action and its target: the new post for `open`, the post
    replied to for `resolve` and `reopen`.

    A `resolution_seen` that was sent, whatever its value, must come back as the resolution's `seen`, and a
    `seen` comes back only then. The host takes a condition only on a resolve or reopen and only when it is
    the message ID of the post's latest step. So a condition of any other kind or shape, or one beside `open`
    or no action, has no receipt. Neither has an answer without `seen`: a host from before the argument
    drops it and takes the step whatever the post's latest step is.
    """
    message_id, seqs = answer.get("message_id"), answer.get("seqs", {})
    if not answer.keys() <= RECEIPT or type(answer.get("created")) is not bool:
        return False
    if not _matches(MESSAGE_ID)(message_id):
        return False
    if not isinstance(seqs, dict) or not all(type(seq) is int and seq >= 0 for seq in seqs.values()):
        return False
    key = _request_key(answer, sent)
    if key is None or not isinstance(sent.get("conversation_id"), str):
        return False
    resolution, seen, step = sent.get("resolution"), sent.get("resolution_seen"), None
    if resolution or seen is not None:
        target = message_id if resolution == "open" else sent.get("reply_to")
        if not (isinstance(resolution, str) and resolution in RESOLUTIONS and isinstance(target, str)):
            return False
        step = {"action": resolution, "message_id": target}
        if seen is not None:
            if resolution == "open" or not _matches(MESSAGE_ID)(seen):
                return False
            step["seen"] = seen
    expected: dict[str, Any] = {"conversation_id": sent["conversation_id"], "request_id": key}
    expected |= {"references": sent.get("references") or None, "resolution": step}
    present = all((name in answer) == (value is not None) for name, value in expected.items())
    return present and all(answer.get(name) == value for name, value in expected.items())


def _refusal(answer: dict[str, Any], refusals: frozenset[str]) -> str | None:
    """The listed code of a refusal in the host's fixed shape. `limit_exceeded` names one of the post limits.

    The shape is `error` and at most a `detail` of text. A detail that is anything else, such as an object
    that could be a receipt, makes it no refusal.
    """
    error = answer["error"]
    if not isinstance(error, str) or error not in refusals or not isinstance(answer.get("detail", ""), str):
        return None
    beside = {name: value for name, value in answer.items() if name not in ("error", "detail")}
    if error == "limit_exceeded":
        return error if beside.keys() == {"limit"} and beside["limit"] in POST_LIMITS else None
    return None if beside else error
