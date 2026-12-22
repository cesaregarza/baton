"""What a trusted launcher may take away from one seat, and how the seat's bridge applies it.

A `Policy` only narrows. It can leave out tools the bridge would offer, limit the arguments `send_message`
takes, pin the conversation a seat posts to and lists open posts in, and name the exact posts it may reply
to, read by ID or declare a review of. It grants nothing. The host still decides what the seat's alias may
read or write, and a tool the bridge does not offer stays out.

One narrowed schema serves both sides. `schema` makes what the model is shown for a tool, and `call` checks
a model's call against that same schema. So a call the shown schema does not describe is refused.

The policy comes from the launching program through `baton.swarm.adapter`. It travels to the bridge in the
seat's private file. Nothing in a goal, a brief, an assignments file or a model's call can set or change it.
Only its `revision` is saved in a receipt. That is an opaque name the supervisor chooses for its own rules.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, fields
from typing import Any

from baton.errors import InvalidRequest

REVISION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
CONVERSATION_ID = re.compile(r"conv_[a-f0-9]{1,64}")
MESSAGE_ID = re.compile(r"msg_[a-f0-9]{16}")
MAX_IDS = 20  # of the posts one limit may name
SEND = "send_message"
OPEN = "list_open_posts"
INSPECT = "inspect_open_post"
# The bridge's own tool for a seat's one private conclusion. No host has it, and it posts nothing.
OUTCOME = "report_outcome"
# The tools that read around one post named by `message_id`.
BY_ID = ("get_message", "list_references", INSPECT)
# What every send needs. A policy cannot take these two away.
ALWAYS = frozenset({"conversation_id", "text"})
# What a pinned read keeps beside its pinned argument. Any other way to name a target is taken out.
PAGING = frozenset({"limit", "after_seq", "cursor"})
# What a narrowed inspection keeps whichever of its arguments is pinned: the post and the opening it was chosen at.
INSPECTED = frozenset({"message_id", "resolution_seen"})


class Refused(Exception):
    """A model's call is outside the seat's policy. The words are fixed and repeat nothing the model sent."""


def _names(value: Iterable[str] | None, what: str) -> frozenset[str] | None:
    if value is None:
        return None
    if isinstance(value, str | bytes):
        raise InvalidRequest(f"a policy's {what} is a collection of names, or None for no limit")
    names = frozenset(value)
    if not all(isinstance(name, str) and NAME.fullmatch(name) for name in names):
        raise InvalidRequest(f"a policy's {what} must be lowercase tool or argument names")
    return names


def _ids(value: Iterable[str] | None, what: str) -> tuple[str, ...] | None:
    if value is None:
        return None
    ids = () if isinstance(value, str | bytes) else tuple(value)
    known = all(isinstance(one, str) and MESSAGE_ID.fullmatch(one) for one in ids)
    if not (known and 1 <= len(ids) <= MAX_IDS and len(set(ids)) == len(ids)):
        raise InvalidRequest(f"a policy's {what} must be 1 to {MAX_IDS} distinct Baton message IDs")
    return ids


@dataclass(frozen=True)
class Policy:
    """One seat's limits. Every field but `revision` is None for no limit of that kind.

    `tools` are the only bridge tools the seat is offered. `send_fields` are the only `send_message`
    arguments the seat may give besides `conversation_id` and `text`. `conversation` is the one conversation
    it may post to and list open posts in. `parents` are the only posts it may reply to, and with them every
    send must be a reply. `messages` are the only posts `get_message`, `list_references` and
    `inspect_open_post` may name. `reviews` are the only posts a send's `references` may name, each as a
    review and never a correction. `inspect_open_post` is offered only when `tools` names it, and then only in
    `conversation` when that is set. `report_outcome`, the bridge's own tool for one private conclusion, is
    offered only when `tools` names it and the run's record is one that keeps it (`receipts.EVIDENCE`).
    """

    revision: str
    tools: frozenset[str] | None = None
    send_fields: frozenset[str] | None = None
    conversation: str | None = None
    parents: tuple[str, ...] | None = None
    messages: tuple[str, ...] | None = None
    reviews: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.revision, str) or not REVISION.fullmatch(self.revision):
            raise InvalidRequest(
                "a policy's revision is 1 to 64 letters, digits and . _ - that starts with a letter or digit"
            )
        object.__setattr__(self, "tools", _names(self.tools, "tools"))
        object.__setattr__(self, "send_fields", _names(self.send_fields, "send_fields"))
        conversation = self.conversation
        if conversation is not None and not (isinstance(conversation, str) and CONVERSATION_ID.fullmatch(conversation)):
            raise InvalidRequest("a policy's conversation must be one Baton conversation ID")
        for name, argument in (("parents", "reply_to"), ("messages", None), ("reviews", "references")):
            ids = _ids(getattr(self, name), name)
            object.__setattr__(self, name, ids)
            if ids is not None and argument and self.send_fields is not None and argument not in self.send_fields:
                raise InvalidRequest(f"a policy with {name} must leave `{argument}` in its send_fields")

    def seat_file(self) -> dict[str, Any]:
        """The policy as the seat's private file holds it for the bridge."""
        held = {field.name: getattr(self, field.name) for field in fields(self)}
        return {
            name: sorted(value) if isinstance(value, frozenset) else list(value) if isinstance(value, tuple) else value
            for name, value in held.items()
        }

    @classmethod
    def read(cls, saved: Any) -> Policy | None:
        """The policy a seat file holds, checked again, or None for a seat with none. A malformed one raises."""
        if saved is None:
            return None
        if not isinstance(saved, dict) or saved.keys() != {field.name for field in fields(cls)}:
            raise InvalidRequest("the seat file's policy is not one this bridge can apply")
        return cls(**saved)

    def offers(self, tool: str) -> bool:
        """Whether the seat is offered `tool`. An inspection is recorded, so only a policy that names it offers it.

        A policy with no `tools` therefore leaves every other tool in and `inspect_open_post` out, and a policy
        written before that tool existed offers what it always did. `report_outcome` leaves a line in the run's
        record, so it is offered the same way: only to a seat whose policy names it.
        """
        if tool in (INSPECT, OUTCOME):
            return self.tools is not None and tool in self.tools
        return self.tools is None or tool in self.tools

    def _pins(self, tool: str) -> dict[str, tuple[str, ...]]:
        """The arguments of `tool` that this policy holds to exact values, each with the values it may take."""
        pins: dict[str, tuple[str, ...] | None] = {}
        if tool in (SEND, OPEN, INSPECT):
            pins["conversation_id"] = None if self.conversation is None else (self.conversation,)
        if tool == SEND:
            pins["reply_to"] = self.parents
        if tool in BY_ID:
            pins["message_id"] = self.messages
        return {name: allowed for name, allowed in pins.items() if allowed}

    def _narrows(self, tool: str) -> bool:
        return bool(self._pins(tool)) or (tool == SEND and (self.send_fields is not None or self.reviews is not None))

    def schema(self, tool: str, schema: dict[str, Any]) -> dict[str, Any]:
        """The schema of `tool` the model is shown, with only what this policy lets it call. Others are unchanged.

        A pinned argument lists the only values it takes. A pinned read keeps that argument and its paging
        and nothing else, so no other way to name a target is left. No other argument is accepted.
        """
        if not self._narrows(tool):
            return schema
        pins = self._pins(tool)
        properties = dict(schema.get("properties", {}))
        if tool != SEND:
            kept = pins.keys() | PAGING | (INSPECTED if tool == INSPECT else frozenset())
            properties = {name: value for name, value in properties.items() if name in kept}
        elif self.send_fields is not None:
            properties = {name: value for name, value in properties.items() if name in ALWAYS | self.send_fields}
        if tool == SEND and self.conversation is not None:
            properties.pop("to", None)  # a direct message goes to no conversation
        if self.reviews is not None and "references" in properties:
            link = {"kind": {"type": "string", "enum": ["review"]}, "message_id": _exactly(self.reviews)}
            item = {"type": "object", "properties": link, "required": list(link), "additionalProperties": False}
            some = {"minItems": 1, "maxItems": len(self.reviews), "uniqueItems": True}
            properties["references"] = {"type": "array", "items": item, **some}
        properties |= {name: _exactly(allowed) for name, allowed in pins.items() if name in properties}
        # The bridge supplies a pinned conversation, so the model need not. Every other pin must be given.
        supplied = {"conversation_id"} & pins.keys()
        required = [name for name in (*schema.get("required", ()), *pins) if name not in supplied]
        required = list(dict.fromkeys(name for name in required if name in properties))
        return {**schema, "properties": properties, "required": required, "additionalProperties": False}

    def call(self, tool: str, given: dict[str, Any] | None, shown: dict[str, Any]) -> dict[str, Any] | None:
        """The arguments of one call this policy lets through, or `Refused`. `shown` is the tool's schema.

        The call is judged by this policy's own narrowing of `shown`, made again here. So it is judged the
        same whether `shown` is what `schema` returned or a wider listing from before the policy applied, and
        whatever listing the calling client holds. An argument the narrowed schema does not list is refused,
        never dropped, so a call cannot change its meaning on the way. A pinned argument must be exactly one
        of its values. A missing conversation becomes the pinned one. Every other argument the narrowed
        schema requires must be given, pinned or not. A tool this policy does not offer is refused here too.
        """
        if not self.offers(tool):
            raise Refused(f"this seat's policy does not offer {tool}")
        if not self._narrows(tool):
            return given
        arguments = dict(given or {})
        narrowed = self.schema(tool, shown)
        listed = narrowed.get("properties", {})
        if not arguments.keys() <= listed.keys():
            raise Refused(f"this seat's policy does not allow one of the arguments given to {tool}")
        if not set(narrowed.get("required", ())) <= arguments.keys():
            raise Refused(f"this seat's policy needs every required argument of {tool}")
        for name, allowed in self._pins(tool).items():
            if name == "conversation_id":
                arguments.setdefault(name, allowed[0])
            value = arguments.get(name)
            if name not in listed or not isinstance(value, str) or value not in allowed:
                raise Refused(f"this seat's policy allows {tool} only for the exact {name} values it names")
        if self.reviews is not None and "references" in arguments and not self._reviewed(arguments["references"]):
            raise Refused("this seat's policy allows references only as reviews of the posts it names")
        return arguments

    def _reviewed(self, references: Any) -> bool:
        """Whether `references` is a list of distinct reviews, in the exact shape, of posts this policy names."""
        reviews = self.reviews or ()
        if not isinstance(references, list) or not 1 <= len(references) <= len(reviews):
            return False
        whole = all(isinstance(link, dict) and link.keys() == {"kind", "message_id"} for link in references)
        if not whole or any(link["kind"] != "review" or not isinstance(link["message_id"], str) for link in references):
            return False
        named = [link["message_id"] for link in references]
        return len(set(named)) == len(named) and all(one in reviews for one in named)


def _exactly(allowed: tuple[str, ...]) -> dict[str, Any]:
    return {"type": "string", "enum": list(allowed)}
