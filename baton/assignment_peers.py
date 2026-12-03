"""One bounded question and one answer between two paired assignment workers.

An issuer pairs two members of one goal by granting both ``peer_question`` and setting each assignment's
``contact`` to the other's ``member_id``. Nothing else routes: a worker never names a recipient, and nothing
here lists or reveals another member. Every write resolves the bearer, its peer, their shared goal, both
grants and both active memberships inside its own write transaction, and so does every retry.

Each assignment has one outgoing and one incoming slot. A question and its answer are written once and never
changed. A slot stays readable to its still-active participant after the other member is revoked.
"""

from __future__ import annotations

import json
from typing import Any, NamedTuple

from baton import assignments, events
from baton.config import Config
from baton.database import Connection, Row
from baton.database.schema import WORKER_PEER_TABLES
from baton.errors import Forbidden, IdempotencyConflict, InvalidRequest

ACTION = "peer_question"
MAX_PEER_TEXT = 2_000
_UNPAIRED = "This assignment has no active paired peer."


def ensure_schema(conn: Connection) -> None:
    """Initialize only the default-off peer tables, without changing the pilot or result tables."""
    assignments.ensure_schema(conn)
    if not conn.table_exists("worker_peer_questions"):
        with conn.transaction():
            _create_tables(conn)


def _create_tables(conn: Connection) -> None:
    """Create the peer tables in the caller's transaction. SQLite rolls the DDL back with it."""
    if not conn.table_exists("worker_peer_questions"):
        for statement in WORKER_PEER_TABLES:
            conn.execute(statement)


def require_enabled(config: Config) -> None:
    assignments.require_enabled(config)
    if not config.assignments.peer_questions:
        raise Forbidden("assignment peer questions are disabled")


def _granted(row: Row) -> bool:
    return ACTION in json.loads(row["allowed_actions"])


def _pair(conn: Connection, member_id: str) -> tuple[Row, Row]:
    """The bearer's active granted assignment and the one active member that names it back, or a refusal.

    The refusal is the same whether the peer is missing, revoked, ungranted, in another goal or not
    reciprocal, so a worker learns nothing about members other than the one its own contact names.
    """
    own = assignments._assignment(conn, member_id)
    if not _granted(own):
        raise Forbidden("this assignment does not allow peer questions")
    peer = conn.execute(
        "SELECT a.assignment_id, a.allowed_actions FROM worker_assignments a"
        " JOIN worker_memberships m ON m.member_id = a.member_id"
        " WHERE a.member_id = ? AND a.goal_id = ? AND a.contact = ? AND m.goal_id = a.goal_id AND m.active = 1",
        (own["contact"], own["goal_id"], own["member_id"]),
    ).fetchone()
    if peer is None or not _granted(peer):
        raise Forbidden(_UNPAIRED)
    return own, peer


def _slot(row: Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "question": row["question"],
        "asked_at": row["asked_at"],
        "answer": row["answer"],
        "answered_at": row["answered_at"],
    }


def slots(conn: Connection, assignment_id: str) -> dict[str, Any]:
    """The question this assignment asked and the one it was asked, each with its answer if any."""
    query = (
        "SELECT q.question, q.asked_at, a.answer, a.answered_at FROM worker_peer_questions q"
        " LEFT JOIN worker_peer_answers a ON a.assignment_id = q.assignment_id WHERE "
    )
    return {
        "outgoing": _slot(conn.execute(query + "q.assignment_id = ?", (assignment_id,)).fetchone()),
        "incoming": _slot(conn.execute(query + "q.peer_assignment_id = ?", (assignment_id,)).fetchone()),
    }


def _replay(prior: Row, request_id: str | None, digest: str, already: str) -> None:
    """Accept only the exact original request again. Anything else would overwrite a written slot."""
    if request_id is None or prior["request_id"] != request_id:
        raise IdempotencyConflict(already)
    if prior["request_digest"] != digest:
        raise IdempotencyConflict(f"request_id {request_id} was already used with different text")


def _request_id(value: object) -> str | None:
    return None if value is None else assignments._identifier(value, "request_id")


class _Write(NamedTuple):
    own: Row
    peer: Row
    text: str
    request_id: str | None
    digest: str


def _authorize(
    conn: Connection,
    config: Config,
    proof: object,
    expected_member_id: str,
    kind: str,
    field: str,
    value: object,
    request_id: object,
) -> _Write:
    """Resolve the bearer and its pair from current state, inside the caller's write transaction.

    The checks keep the earlier refusal order. The bearer comes first, then the text and request id, then the
    pair. The peer tables are created only for a paired write, and only when startup has not created them.
    """
    member = assignments.resolve_member(conn, config, proof, expected_member_id=expected_member_id)
    text = assignments._text(value, field, max_length=MAX_PEER_TEXT)
    request = _request_id(request_id)
    digest = events.request_digest(kind, {"member_id": member["member_id"], field: text})
    own, peer = _pair(conn, member["member_id"])
    _create_tables(conn)
    return _Write(own, peer, text, request, digest)


def read(conn: Connection, config: Config, proof: object, *, expected_member_id: str) -> dict[str, Any]:
    """The worker's own assignment, with its two peer slots while the feature and its grant are effective."""
    with conn.snapshot():
        result = assignments.read(conn, config, proof, expected_member_id=expected_member_id)
        # The projected grant carries the action only while the peer switch is on.
        if ACTION in result["allowed_actions"]:
            result["peer_questions"] = slots(conn, result["assignment_id"])
    return result


def ask(
    conn: Connection,
    config: Config,
    proof: object,
    *,
    question: object,
    request_id: object = None,
    expected_member_id: str,
) -> dict[str, Any]:
    """Ask the paired member this assignment's one question."""
    require_enabled(config)
    with conn.transaction():
        write = _authorize(
            conn, config, proof, expected_member_id, "ask_assignment_peer", "question", question, request_id
        )
        prior = conn.execute(
            "SELECT request_id, request_digest FROM worker_peer_questions WHERE assignment_id = ?",
            (write.own["assignment_id"],),
        ).fetchone()
        if prior is not None:
            _replay(prior, write.request_id, write.digest, "This assignment has already asked its peer question.")
        else:
            conn.execute(
                "INSERT INTO worker_peer_questions"
                " (assignment_id, peer_assignment_id, question, request_id, request_digest, asked_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    write.own["assignment_id"],
                    write.peer["assignment_id"],
                    write.text,
                    write.request_id,
                    write.digest,
                    events.now(),
                ),
            )
        return {"peer_questions": slots(conn, write.own["assignment_id"]), "replayed": prior is not None}


def answer(
    conn: Connection,
    config: Config,
    proof: object,
    *,
    answer: object,
    request_id: object = None,
    expected_member_id: str,
) -> dict[str, Any]:
    """Answer the one question the paired member asked this assignment."""
    require_enabled(config)
    with conn.transaction():
        write = _authorize(
            conn, config, proof, expected_member_id, "answer_assignment_peer", "answer", answer, request_id
        )
        incoming = conn.execute(
            "SELECT q.assignment_id, a.request_id, a.request_digest, a.assignment_id AS answered"
            " FROM worker_peer_questions q LEFT JOIN worker_peer_answers a ON a.assignment_id = q.assignment_id"
            " WHERE q.assignment_id = ? AND q.peer_assignment_id = ?",
            (write.peer["assignment_id"], write.own["assignment_id"]),
        ).fetchone()
        if incoming is None:
            raise InvalidRequest("Your peer has not asked a question yet.")
        replayed = incoming["answered"] is not None
        if replayed:
            _replay(incoming, write.request_id, write.digest, "This assignment has already answered its peer question.")
        else:
            conn.execute(
                "INSERT INTO worker_peer_answers (assignment_id, answer, request_id, request_digest, answered_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (incoming["assignment_id"], write.text, write.request_id, write.digest, events.now()),
            )
        return {"peer_questions": slots(conn, write.own["assignment_id"]), "replayed": replayed}
