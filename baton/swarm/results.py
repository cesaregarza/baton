"""The one result an assigned seat may post, checked whole by the seat's bridge before anything is sent.

A launch adapter gives a seat a `ResultForm`. Its only way to post is then `submit_result`.
The model fills in the form. The supervisor's own values say which assignment, conversation and result type
the post is about, and the bridge writes them into it. None of them can be set by the model.

One definition serves both sides. `AssignedForm.shape` makes the schema the model is shown, and `accept` holds
the submitted value to that same schema. Nothing is coerced, cut short, dropped or filled in.

`result` is a string that holds one JSON object. An MCP server parses a call's arguments before this code sees
them, and that parser hides a key given twice. A string is still as the model wrote it, so a repeated key
and a cut-off object are found here and refused.

A form can also name a check, which is a local program of the supervisor's. A check that cannot be run, or
that does not give its exact answer, accepts nothing.

A form may name the `kinds` of result its seat can submit, and `corrections` says how many refused results the
seat may correct. The prompt's line, the tool's description and shapes, what `accept` takes and what a refusal
advises are all made from those two values, so the seat is never told of a kind or a correction it lacks.
"""

from __future__ import annotations

import copy
import json
import os
from dataclasses import asdict, dataclass, field, fields
from typing import Any

from mcp import types

from baton.clients.failure import TransportError
from baton.clients.native import child_environment, run_process
from baton.errors import InvalidRequest
from baton.messages.content import MAX_MESSAGE_BYTES, wire_bytes
from baton.swarm import receipts
from baton.swarm.policy import NAME, REVISION, SEND, Policy

FORMAT = 1  # of a form's definition and of the posted document. A bridge refuses one it does not know
TOOL = "submit_result"
WRITERS = frozenset({SEND, "create_conversation", "edit_wiki"})  # what a seat with a form is never offered
# What each kind of result holds beside `version` and `kind`. The last two name no subject, so no post ever
# files a contested assignment under a target.
KINDS = {
    "finding": ("subject", "fields"),
    "lead": ("subject", "fields", "uncertainty"),
    "none": ("reason",),
    "contested": ("reason",),
}
# The revision of a form's `kinds` restriction. A seat file names the one its form was restricted under, and a
# bridge applies no other. An adapter checks `getattr(results, "RESTRICTIONS", 0)` before it passes `kinds`.
RESTRICTIONS = 1
# What the model is told each kind is for. Only the kinds its form takes are named to it.
MEANS = {
    "finding": "`finding` is a supported result.",
    "lead": "`lead` is a supported result with its uncertainty.",
    "none": "Use `none` with a reason when you have no result.",
    "contested": "Use `contested` with a reason when the assignment or its subject does not match the evidence.",
}
OPTIONAL = ("check_local_read_only", "kinds", "reasons")  # the parts of a form a seat file holds only when set
MAX_FIELDS = 20  # `receipts.FIELD` numbers a form's fields no higher
MAX_CHOICES = 50
MAX_TEXT = 4000  # characters of one text field, and the most a field may be allowed
MAX_REASON = 1000  # characters of `reason` and `uncertainty`
MAX_CHOICE = 200
MAX_DESCRIPTION = 300
MAX_WHOLE = 2**53 - 1  # either side of 0, the whole numbers every JSON reader holds exactly
MAX_CORRECTIONS = 10
CHECK_TIMEOUT = 30.0
MAX_VERDICT = 4096  # bytes of a check's answer
PYTHON = {"object": dict, "string": str, "integer": int, "boolean": bool}
# The tool's description is these words around `ResultForm.terms`, then the schema of the kinds the form takes.
DESCRIPTION = (
    "Submit your assignment's one result. `result` is a string holding one JSON object in one of the shapes below. "
    "{terms} The shapes, as a JSON schema:\n"
)


class Rejected(Exception):
    """A submitted result is not sent. It holds a name and a schema from the form, and nothing the model wrote.

    `reason` is a word the form declares, which its check gave for the field it refused. It is for the run's
    record alone and the model is not told it.
    """

    def __init__(self, where: str, problem: str, expected: Any = None, reason: str | None = None) -> None:
        super().__init__(problem)
        self.where, self.problem, self.expected, self.reason = where, problem, expected, reason

    def told(self, attempts_left: int, kinds: Any = tuple(KINDS)) -> str:
        """What the model is told: the field, a word from `receipts.PROBLEMS` and what the form takes there.

        `kinds` are the kinds the seat's form takes. No other is named, and a correction is advised only while
        one is left.
        """
        others = [kind for kind in ("none", "contested") if kind in kinds]
        advice = "Correct the field and submit again" + (f", or submit {' or '.join(others)}" if others else "")
        told = {
            "error": "result_rejected",
            "field": self.where,
            "problem": self.problem,
            **({} if self.expected is None else {"expected": self.expected}),
            "kinds": list(kinds),
            "attempts_left": attempts_left,
            "detail": f"No send occurred. {advice if attempts_left else 'Stop here'}.",
        }
        return json.dumps(told)


def _within(low: Any, value: Any, high: Any) -> bool:
    return all(type(one) is int for one in (low, value, high)) and low <= value <= high


def _printable(value: Any, most: int) -> bool:
    """Whether the supervisor's own words fit one line of a schema. Half of a surrogate pair is not printable."""
    return isinstance(value, str) and bool(value.strip()) and value.isprintable() and len(value) <= most


def _usable(schema: Any) -> bool:
    """Whether one field's definition is one of the four shapes a form may use."""
    if not isinstance(schema, dict):
        return False
    if "description" in schema and not _printable(schema["description"], MAX_DESCRIPTION):
        return False
    limits, kind = schema.keys() - {"type", "description"}, schema.get("type")
    if limits == {"enum"}:
        listed = schema["enum"]
        words = isinstance(listed, list) and all(_printable(one, MAX_CHOICE) for one in listed)
        return kind == "string" and words and 1 <= len(set(listed)) == len(listed) <= MAX_CHOICES
    if limits == {"maxLength"}:
        return kind == "string" and _within(1, schema["maxLength"], MAX_TEXT)
    if limits == {"minimum", "maximum"}:
        low, high = schema["minimum"], schema["maximum"]
        return kind == "integer" and _within(-MAX_WHOLE, low, high) and high <= MAX_WHOLE
    return kind == "boolean" and not limits


@dataclass(frozen=True)
class ResultForm:
    """One result type, in the supervisor's own name and version.

    `fields` maps each field a finding or lead must hold to a small JSON schema. The four shapes are
    `{"type": "string", "enum": [...]}`, `{"type": "string", "maxLength": n}`,
    `{"type": "integer", "minimum": a, "maximum": b}` and `{"type": "boolean"}`, each with an optional
    `description`. `corrections` is how many times the seat may correct a refused result in its one turn.
    `check` is the command line of the supervisor's own check, by the absolute path of its program.
    `check_local_read_only` declares that the check only reads local inputs and returns a verdict. The
    bridge trusts this declaration when describing the tool to clients.

    `kinds` names the only kinds of result the seat may submit, from `KINDS`. Left out, it may submit all four
    and the form is what it always was. `reasons` are the words the check may give for a field it refuses,
    each from `receipts.REASONS`. Both need a record that keeps them (`record_schema`).

    A form that names its `kinds` also leaves a correction only after a result its bridge refused and saved
    before any send. A send the host refused and a submission cut short each end the submitting
    (`receipts.SendLog._standing`). A form without `kinds` counts both as one attempt, as it always did.
    """

    name: str
    version: int
    fields: dict[str, dict[str, Any]]
    corrections: int = 3
    check: tuple[str, ...] | None = None
    format: int = field(default=FORMAT, kw_only=True)
    check_local_read_only: bool = field(default=False, kw_only=True)
    kinds: tuple[str, ...] | None = field(default=None, kw_only=True)
    reasons: tuple[str, ...] | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        self._narrowed()
        if type(self.format) is not int or self.format != FORMAT:
            raise InvalidRequest(f"this Baton reads result forms of format {FORMAT} only")
        if not isinstance(self.name, str) or not REVISION.fullmatch(self.name):
            raise InvalidRequest("a result form's name is 1 to 64 letters, digits and . _ -")
        if not receipts.FIELDS["result_version"](self.version):
            raise InvalidRequest("a result form's version is a positive whole number")
        if not _within(0, self.corrections, MAX_CORRECTIONS):
            raise InvalidRequest(f"a result form's corrections is a whole number from 0 to {MAX_CORRECTIONS}")
        given = self.fields
        if not isinstance(given, dict) or not 1 <= len(given) <= MAX_FIELDS:
            raise InvalidRequest(f"a result form has 1 to {MAX_FIELDS} fields")
        if not all(isinstance(name, str) and NAME.fullmatch(name) and _usable(one) for name, one in given.items()):
            raise InvalidRequest("a result form's field has a lowercase name and one of the documented schemas")
        object.__setattr__(self, "fields", copy.deepcopy(given))
        if type(self.check_local_read_only) is not bool:
            raise InvalidRequest("a result form's check_local_read_only must be a boolean")
        if self.check_local_read_only and self.check is None:
            raise InvalidRequest("check_local_read_only requires a check")
        if self.check is not None:
            command = () if isinstance(self.check, str | bytes) else tuple(self.check)
            if not command or not all(isinstance(part, str) and "\0" not in part for part in command):
                raise InvalidRequest("a result form's check is a command line, as a list of strings")
            if not os.path.isabs(command[0]):
                raise InvalidRequest("a result form's check names its program by an absolute path")
            object.__setattr__(self, "check", command)

    def _narrowed(self) -> None:
        """Hold `kinds` and `reasons` to their rules, and keep each as a tuple."""
        if self.kinds is not None:
            chosen = _words(self.kinds)
            if not chosen or not all(kind in KINDS for kind in chosen):
                raise InvalidRequest(f"a result form's kinds are one or more distinct kinds from {', '.join(KINDS)}")
            object.__setattr__(self, "kinds", tuple(kind for kind in KINDS if kind in chosen))  # in one order
        if self.reasons is not None:
            codes = _words(self.reasons)
            if not codes or not all(code in receipts.REASONS for code in codes):
                raise InvalidRequest(f"a result form's reasons are distinct words from {', '.join(receipts.REASONS)}")
            if self.check is None:
                raise InvalidRequest("a result form's reasons are its check's, so they need a check")
            object.__setattr__(self, "reasons", codes)

    def identity(self) -> dict[str, Any]:
        """What a receipt says of this form."""
        return {"result_type": self.name, "result_version": self.version}

    def runnable(self) -> bool:
        """Whether the form's check names a program this machine can start. One that goes away later accepts nothing."""
        return self.check is None or (os.path.isfile(self.check[0]) and os.access(self.check[0], os.X_OK))

    @property
    def allowed(self) -> tuple[str, ...]:
        """The kinds of result this form takes, in the order of `KINDS`."""
        return tuple(KINDS) if self.kinds is None else self.kinds

    def code(self, where: str) -> str:
        """`where` as a run's record saves it (`receipts.FIELD`).

        A field of the form is given by its place among the form's field names in sorted order, from 1, and
        never by its name. So `fields.2` is `sorted(form.fields)[1]`.
        """
        name = where.removeprefix("fields.")
        return f"fields.{sorted(self.fields).index(name) + 1}" if name != where and name in self.fields else where

    def record_schema(self) -> int:
        """The least schema of a run's record this form can be launched under.

        A form that names its `kinds` needs a record that seals the seat's private form (`receipts.ATTEMPTS`),
        and one with `reasons` needs a record that keeps them (`receipts.DIAGNOSTICS`).
        """
        restricted = receipts.SCHEMA if self.kinds is None else receipts.ATTEMPTS
        return restricted if self.reasons is None else receipts.DIAGNOSTICS

    def terms(self) -> str:
        """What a seat is told of its form, in its prompt and its tool alike: its kinds and its corrections."""
        only = "" if len(self.allowed) == len(KINDS) else " No other kind is taken."
        times = f"{self.corrections} time{'' if self.corrections == 1 else 's'}"
        if not self.corrections:
            after = "You have one submission. A refused result was not sent and cannot be corrected."
        elif self.kinds is None:
            after = f"A refused result was not sent, and you may correct and submit again at most {times}."
        else:  # a form that names its kinds leaves a correction only after a refusal before any send
            after = (
                f"A result refused before sending can be corrected and submitted again, at most {times}. "
                "Once a send was tried, stop, whatever the host answered."
            )
        return f"{' '.join(MEANS[kind] for kind in self.allowed)}{only} {after}"


def _words(given: Any) -> tuple[str, ...]:
    """A supervisor's list of distinct words as a tuple, or the empty tuple for anything else."""
    listed = tuple(given) if isinstance(given, list | tuple) else ()
    return listed if all(isinstance(one, str) for one in listed) and len(set(listed)) == len(listed) else ()


def _object(properties: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def _hold(where: str, value: Any, schema: dict[str, Any]) -> None:
    """Hold one value to its schema from the form, or raise `Rejected` for the first thing that is wrong."""
    if type(value) is not PYTHON[schema["type"]]:  # exact, so true is no 1 and "7" is no 7
        raise Rejected(where, "wrong_type", _expected(schema))
    if schema["type"] == "object":
        inside = "" if where == "result" else f"{where}."
        for name, one in schema["properties"].items():
            if name not in value:
                raise Rejected(inside + name, "missing", _expected(one))
        if len(value) != len(schema["properties"]):  # the extra name is the model's, so it is not repeated
            raise Rejected(where, "unexpected_field", _expected(schema))
        for name, one in schema["properties"].items():
            _hold(inside + name, value[name], one)
    elif "enum" in schema:
        if value not in schema["enum"]:
            raise Rejected(where, "not_allowed", _expected(schema))
    elif schema["type"] == "string":
        _hold_text(where, value, schema)
    elif schema["type"] == "integer" and not schema["minimum"] <= value <= schema["maximum"]:
        raise Rejected(where, "out_of_range", _expected(schema))


def _hold_text(where: str, value: str, schema: dict[str, Any]) -> None:
    if not value.strip():
        raise Rejected(where, "blank", _expected(schema))
    if len(value) > schema["maxLength"]:
        raise Rejected(where, "too_long", _expected(schema))
    try:
        value.encode()
    except UnicodeEncodeError:  # half of a surrogate pair, which no post can hold
        raise Rejected(where, "invalid_text", _expected(schema)) from None


def _expected(schema: dict[str, Any]) -> Any:
    """What the form takes in one place, in its own words: a field's schema, or the names an object must hold."""
    return {"fields": list(schema["properties"])} if schema["type"] == "object" else schema


@dataclass(frozen=True)
class AssignedForm:
    """A form bound to one seat's assignment and to the one conversation its policy names. Made by `bind`."""

    form: ResultForm
    workspace: str
    conversation: str
    assignment_id: str
    assignment_version: int
    targets: tuple[str, ...]
    revision: str  # of the policy it was bound under

    def assigned(self, bound: dict[str, Any] | None, send: dict[str, Any] | None = None) -> bool:
        """Whether this form, and `send` when it made one, is what the run's own record assigns this seat.

        `bound` is `receipts.SendLog.bound`: the seat's saved binding with the plan's workspace. It must give
        this form's workspace, assignment ID, version and targets, its policy's revision and its own name and
        version. The send must go to the form's conversation with its text alone, as a reply to one of the
        targets or to none. Anything else, and a record with no sound binding for the seat, is not assigned.
        """
        about = {name: getattr(self, name) for name in ("workspace", *receipts.WORK[:2])} | self.form.identity()
        about |= {"targets": list(self.targets), "policy_revision": self.revision}
        if bound is None or any(bound.get(name) != value for name, value in about.items()):
            return False
        if send is None:
            return True
        placed = send.get("conversation_id") == self.conversation and send.get("reply_to") in (None, *self.targets)
        return placed and send.keys() <= {"conversation_id", "text", "reply_to"}

    def seat_file(self) -> dict[str, Any]:
        """The binding as the seat's private file holds it. The conversation is in the policy beside it."""
        work = {name: getattr(self, name) for name in receipts.WORK}
        definition = {name: value for name, value in asdict(self.form).items() if name not in OPTIONAL or value}
        # A form that names its kinds also names the revision of that restriction, for the bridge to hold it to.
        restricted = {} if self.form.kinds is None else {"restriction": RESTRICTIONS}
        return {"form": definition, "workspace": self.workspace, **work, **restricted}

    @classmethod
    def read(cls, saved: Any, policy: Policy | None) -> AssignedForm | None:
        """The binding a seat file holds, checked again, or None for a seat with none. A malformed one raises."""
        if saved is None:
            return None
        whole = isinstance(saved, dict) and saved.keys() - {"restriction"} == {"form", "workspace", *receipts.WORK}
        if not whole or not isinstance(saved["form"], dict):
            raise InvalidRequest("the seat file's result form is not one this bridge can apply")
        expected = {one.name for one in fields(ResultForm)}
        if not expected - set(OPTIONAL) <= saved["form"].keys() <= expected:
            raise InvalidRequest("the seat file's result form is not one this bridge can apply")
        form = ResultForm(**saved["form"])
        # Kinds are applied only under the revision this bridge knows, and an unrestricted form names none.
        revision = saved.get("restriction")
        known = type(revision) is int and revision == RESTRICTIONS
        if ("restriction" in saved) != (form.kinds is not None) or ("restriction" in saved and not known):
            raise InvalidRequest("the seat file's result form is not restricted as this bridge can apply")
        work = {name: saved[name] for name in receipts.WORK}
        return bind(form, policy, saved["workspace"], work)

    def shape(self, kind: str) -> dict[str, Any]:
        """The whole schema of one kind of result."""
        words = {"type": "string", "maxLength": MAX_REASON}
        parts = {
            "version": {"type": "integer", "enum": [self.form.version]},
            "kind": {"type": "string", "enum": [kind]},
            "subject": {"type": "string", "enum": list(self.targets)},
            "fields": _object(self.form.fields),
            "uncertainty": words,
            "reason": words,
        }
        return _object({name: parts[name] for name in ("version", "kind", *KINDS[kind])})

    def tool(self) -> types.Tool:
        """`submit_result` as the model is shown it. The last line of the description is the whole schema.

        Only the kinds the form takes are described and shown, with the corrections the form leaves.
        """
        shapes = json.dumps({"oneOf": [self.shape(kind) for kind in self.form.allowed]})
        annotations = None
        if self.form.check is None or self.form.check_local_read_only:
            annotations = types.ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
        return types.Tool(
            name=TOOL,
            description=DESCRIPTION.format(terms=self.form.terms()) + shapes,
            input_schema=_object({"result": {"type": "string"}}),
            annotations=annotations,
        )

    def accept(self, given: dict[str, Any] | None) -> dict[str, Any]:
        """The value of one `submit_result` call when it is whole and in its form's shape, or `Rejected`."""
        if not isinstance(given, dict) or given.keys() != {"result"} or not isinstance(given["result"], str):
            raise Rejected("result", "wrong_type", {"type": "string"})
        try:
            value = json.loads(given["result"], object_pairs_hook=receipts.unique_keys)
        except receipts.RepeatedKey:
            raise Rejected("result", "repeated_key") from None
        except (ValueError, RecursionError):  # cut short, not JSON, or nested too deep to read
            raise Rejected("result", "unreadable") from None
        if not isinstance(value, dict):
            raise Rejected("result", "wrong_type", {"type": "object"})
        # The version first, so a client that holds an older form is told that and not of some field it lacks.
        # Then the kind, which must be one the form takes, whatever shapes this Baton knows.
        kinds = {"type": "string", "enum": list(self.form.allowed)}
        first = {"version": self.shape("none")["properties"]["version"], "kind": kinds}
        for name, schema in first.items():
            if name not in value:
                raise Rejected(name, "missing", schema)
            _hold(name, value[name], schema)
        _hold("result", value, self.shape(value["kind"]))
        return value

    def text(self, value: dict[str, Any]) -> str:
        """The exact text an accepted value is posted as: one JSON object, under the supervisor's own identity."""
        about = {
            "baton_result": FORMAT,
            "assignment_id": self.assignment_id,
            "assignment_version": self.assignment_version,
            **self.form.identity(),
        }
        text = json.dumps(about | {name: value[name] for name in ("kind", *KINDS[value["kind"]])}, ensure_ascii=False)
        if wire_bytes(text) > MAX_MESSAGE_BYTES:
            raise Rejected("result", "too_long")
        return text

    def send(self, value: dict[str, Any], text: str) -> dict[str, Any]:
        """The `send_message` arguments of an accepted value. Only a value that names its subject is a reply."""
        reply = {"reply_to": value["subject"]} if "subject" in value else {}
        return {"conversation_id": self.conversation, "text": text, **reply}

    def check(self, value: dict[str, Any], text: str) -> None:
        """Ask the supervisor's check about the exact text, and raise `Rejected` unless it accepts that text.

        The check reads one JSON object on stdin and prints one. Its answer must repeat `payload`, the digest
        of the text. `{"payload": ..., "valid": true}` accepts. `{"payload": ..., "valid": false, "field": ...}`
        refuses a field the value holds, and may add `"reason"`, one of the codes the form declares. Anything
        else, a field or reason the form does not name, a non-zero exit, a timeout and a program that does not
        start are all a check that is unavailable. It runs outside the seat's directory and is given no login.

        Only a field and a reason that are the form's own leave here. Nothing else of the answer is kept or told.
        """
        if self.form.check is None:
            return
        payload = receipts.prompt_digest(text)
        asked = {
            "protocol": FORMAT,
            "payload": payload,
            "workspace": self.workspace,
            "conversation_id": self.conversation,
            "targets": list(self.targets),
            "text": text,
        }
        try:
            ran = run_process(
                list(self.form.check),
                stdin=json.dumps(asked).encode(),
                env=child_environment([]),
                cwd="/",
                timeout=CHECK_TIMEOUT,
                max_stdout=MAX_VERDICT,
            )
            answer = json.loads(ran.stdout, object_pairs_hook=receipts.unique_keys)
        except (TransportError, ValueError, RecursionError):
            raise Rejected("result", "check_unavailable") from None
        if ran.returncode != 0 or ran.timed_out or ran.truncated or not isinstance(answer, dict):
            raise Rejected("result", "check_unavailable")
        verdict = (answer.get("payload"), answer.get("valid"))
        if answer.keys() == {"payload", "valid"} and verdict[0] == payload and verdict[1] is True:
            return
        named = self._named(value["kind"])
        where, why = answer.get("field"), answer.get("reason")
        known = isinstance(where, str) and where in named
        declared = "reason" not in answer or (isinstance(why, str) and why in (self.form.reasons or ()))
        whole = answer.keys() - {"reason"} == {"payload", "valid", "field"}
        if whole and verdict[0] == payload and verdict[1] is False and known and declared:
            raise Rejected(where, "failed_check", named[where], why)
        raise Rejected("result", "check_unavailable")

    def _named(self, kind: str) -> dict[str, Any]:
        """Each field a check may refuse in this kind of result, with its schema."""
        inside = {f"fields.{name}": one for name, one in self.form.fields.items()} if "fields" in KINDS[kind] else {}
        outer = self.shape(kind)["properties"]
        return {name: outer[name] for name in KINDS[kind] if name != "fields"} | inside


def bind(form: Any, policy: Policy | None, workspace: str, work: dict[str, Any]) -> AssignedForm:
    """Bind a form to one seat, or refuse a form, policy or assignment that do not go together.

    `work` is the assignment's `receipts.WORK` values. The launcher asks before it makes or starts anything,
    and the seat's bridge asks again before it offers a tool.
    """
    if not isinstance(form, ResultForm):
        raise InvalidRequest("a seat's form must be a ResultForm")
    if policy is None or policy.conversation is None or policy.tools is None:
        raise InvalidRequest("a result form needs a policy that sets `conversation` and `tools`")
    if policy.tools & WRITERS:
        raise InvalidRequest(f"a seat with a result form is not offered {', '.join(sorted(WRITERS))}")
    if not (policy.send_fields is None and policy.parents is None and policy.reviews is None):
        raise InvalidRequest("a result form makes the whole send, so its policy sets no `send_message` limits")
    if not all(receipts.FIELDS[name](work[name]) for name in receipts.WORK) or not isinstance(workspace, str):
        raise InvalidRequest("a result form needs an assignment as the assignments file gives one")
    if not work["targets"]:
        raise InvalidRequest("a result form needs an assignment with at least one target to be about")
    work = {name: work[name] for name in receipts.WORK} | {"targets": tuple(work["targets"])}
    return AssignedForm(form, workspace, policy.conversation, **work, revision=policy.revision)
