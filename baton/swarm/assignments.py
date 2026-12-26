"""The separate pieces of work one launch gives its seats, read from a small local JSON file.

    {"workspace": "restaurants",
     "assignments": [{"id": "check-7", "version": 1, "task": "Recheck the hours", "targets": ["msg_0123456789abcdef"]}]}

The list is ordered, and seat N gets entry N. Each entry has a short machine `id` that is unique in the file,
a positive whole `version`, a short `task` and optionally `targets`, a few distinct Baton message IDs. Nothing
here makes an ID or a version unique across launches. That is the supervisor's business.

The file is read once, before the launcher makes a record, asks the host anything or starts a client. A
refusal names a position in the list at most. It never repeats the path or anything the file holds.

An assignment is words in one seat's prompt and three values in its receipts. It gives the seat no access, and
it is no credit for the work. The task is never saved or printed.
"""

from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from baton import datadir
from baton.config import ROLE_NAME
from baton.errors import InvalidRequest
from baton.swarm import receipts

# Bytes of the whole file. The most assignments with the longest plain ASCII tasks and target lists fit. Text
# of several bytes a character, or JSON escapes, can make a file within every other limit larger than this,
# and that file is refused.
MAX_FILE = 1024 * 1024
MAX_TASK = 2000  # characters of one seat's task
# What one seat's prompt adds after the shared goal. It is kept short, and docs/swarm.md says what it means.
ASSIGNED = "\nYour assignment {id}, version {version}:\n{task}\n"
TARGETS = "Targets, possibly unavailable: {targets}\nget_message, where offered, reads one by ID.{refer}\n"
# Left out only for a seat whose result form names its kinds. Every other prompt is what it always was.
REFER = " List one in send_message references only to review or correct it."
# What each field of an entry must be, in words that are safe to print.
SHAPES = {
    "id": "a machine ID of 1 to 64 letters, digits and . _ - that starts with a letter or digit",
    "version": f"a whole number from 1 to {receipts.MAX_VERSION}",
    "task": f"1 to {MAX_TASK} characters of valid Unicode that are not blank",
    "targets": f"a list of at most {receipts.MAX_TARGETS} distinct Baton message IDs",
}


@dataclass(frozen=True)
class Assignment:
    id: str
    version: int
    task: str
    targets: tuple[str, ...]

    def identity(self) -> dict[str, Any]:
        """What a receipt says of this assignment, under the names every report uses. The task is left out."""
        return {"assignment_id": self.id, "assignment_version": self.version, "targets": list(self.targets)}

    def prompt(self, sends: bool = True) -> str:
        """What follows the shared goal in the prompt of the one seat that has this assignment.

        `sends` is false only for a seat whose result form names its kinds. Its prompt then gives no advice
        on send_message, which it is never offered. Every other seat's prompt is what it always was.
        """
        text = ASSIGNED.format(id=self.id, version=self.version, task=self.task.strip())
        targets = TARGETS.format(targets=" ".join(self.targets), refer=REFER if sends else "")
        return text + (targets if self.targets else "")


def load(value: str | Path, workspace: str) -> tuple[Assignment, ...]:
    """The assignments in the file at `value`, for a launch on `workspace`. One for each seat, in order."""
    if not ROLE_NAME.fullmatch(workspace):  # the config's own rule for a name, so the record can hold it
        raise InvalidRequest("with --assignments, --workspace must be a workspace name as a host's config spells one")
    try:
        document = json.loads(read_file(value, "--assignments").decode("utf-8"), object_pairs_hook=receipts.unique_keys)
    except (ValueError, RecursionError):  # not UTF-8, not JSON, a key given twice, or nested too deep to read
        raise InvalidRequest("--assignments must hold one JSON object in UTF-8 with no key given twice") from None
    if not isinstance(document, dict) or document.keys() != {"workspace", "assignments"}:
        raise InvalidRequest("the assignments file is one object with exactly `workspace` and `assignments`")
    if not isinstance(document["workspace"], str) or document["workspace"] != workspace:
        raise InvalidRequest("the assignments file must name the same workspace as --workspace")
    listed = document["assignments"]
    if not isinstance(listed, list) or not 1 <= len(listed) <= receipts.MAX_SEATS:
        raise InvalidRequest(f"`assignments` must be a list of 1 to {receipts.MAX_SEATS} assignments")
    made: list[Assignment] = []
    for position, entry in enumerate(listed, 1):
        where = f"assignment {position} in the file"
        assignment = parse(entry, where)
        if any(assignment.id == earlier.id for earlier in made):
            raise InvalidRequest(f"{where} repeats the `id` of an earlier assignment")
        made.append(assignment)
    return tuple(made)


def parse(entry: Any, where: str = "assignment") -> Assignment:
    """Read one assignment from an assignments file or a private planner proposal."""
    problem = _problem(entry)
    if problem is not None:
        raise InvalidRequest(f"{where} {problem}")
    return Assignment(entry["id"], entry["version"], entry["task"], tuple(entry.get("targets", ())))


def read_file(value: str | Path, option: str) -> bytes:
    """The bytes of one ordinary local file of a bounded size. A relative path is taken from the working directory.

    The file is opened without waiting and without following a link at its last name. So a pipe, a device or
    a directory is refused where it would otherwise hang or never end.
    """
    refused = InvalidRequest(
        f"{option} must name a readable regular file of at most {MAX_FILE} bytes, "
        "by a path with no '..' and no symlink as its last name"
    )
    try:
        path = datadir.canonical(value)
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_NOCTTY | os.O_CLOEXEC)
    except (OSError, ValueError, datadir.UnsafeDataDir):
        raise refused from None
    raw = b""
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise refused
        while len(raw) <= MAX_FILE:
            chunk = os.read(fd, MAX_FILE + 1 - len(raw))
            if not chunk:
                return raw
            raw += chunk
    except OSError:
        pass
    finally:
        os.close(fd)
    raise refused


def _encodes(text: str) -> bool:
    """Whether the text can be written as UTF-8. A JSON escape can spell half of a surrogate pair, which cannot."""
    try:
        text.encode()
    except UnicodeEncodeError:
        return False
    return True


def _problem(entry: Any) -> str | None:
    """Why one entry of the list is refused, in fixed words, or None for a usable one."""
    if not isinstance(entry, dict) or not {"id", "version", "task"} <= entry.keys() <= SHAPES.keys():
        return "must be an object with `id`, `version`, `task` and optionally `targets`"
    task = entry["task"]
    usable = {
        "id": receipts.FIELDS["assignment_id"](entry["id"]),
        "version": receipts.FIELDS["assignment_version"](entry["version"]),
        "task": isinstance(task, str) and bool(task.strip()) and len(task) <= MAX_TASK and _encodes(task),
        "targets": receipts.FIELDS["targets"](entry.get("targets", [])),
    }
    for name, good in usable.items():
        if not good:
            return f"needs `{name}` to be {SHAPES[name]}"
    return None
