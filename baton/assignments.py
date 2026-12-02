"""Goal-scoped worker memberships, assignments and resumable checkpoints.

This module deliberately has no listing operation.  A membership proof is a
private bearer credential and every read or write resolves it to exactly one
member inside the transaction that performs the operation.  Only the digest of
the proof is retained.
"""

from __future__ import annotations

import json
import secrets
from typing import Any

from baton import auth, events
from baton.config import Config
from baton.database import Connection, Row
from baton.database.schema import WORKER_TABLES
from baton.errors import Forbidden, IdempotencyConflict, InvalidRequest, StaleRevision

MAX_ID = 128
MAX_TEXT = 16_384
MAX_ACTIONS = 32
SUPPORTED_ACTIONS = frozenset({"read_assignment", "checkpoint"})


def ensure_schema(conn: Connection) -> None:
    """Initialize optional assignment tables only on an enabled host or authorized issuance path."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'worker_goals'").fetchone() is None:
        with conn.transaction():
            for statement in WORKER_TABLES:
                conn.execute(statement)
        return
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(worker_operations)")}
    if "principal" in columns:
        return
    with conn.transaction():
        conn.execute("ALTER TABLE worker_operations RENAME TO worker_operations_v1")
        conn.execute(WORKER_TABLES[-1])
        conn.execute(
            "INSERT INTO worker_operations (principal, request_id, kind, request_digest, result, created_at) "
            "SELECT COALESCE(json_extract(result, '$.issuer'), json_extract(result, '$.member_id')), "
            "request_id, kind, request_digest, result, created_at FROM worker_operations_v1"
        )
        conn.execute("DROP TABLE worker_operations_v1")


def require_enabled(config: Config) -> None:
    if not config.assignments.enabled:
        raise Forbidden("worker assignments are disabled")


def _text(value: object, field: str, *, max_length: int = MAX_TEXT) -> str:
    if not isinstance(value, str) or not value or len(value) > max_length or value != value.strip():
        raise InvalidRequest(f"{field} must be non-empty text of at most {max_length} characters")
    return value


def _identifier(value: object, field: str) -> str:
    return _text(value, field, max_length=MAX_ID)


def _actions(value: object) -> list[str]:
    if (
        not isinstance(value, list)
        or not 1 <= len(value) <= MAX_ACTIONS
        or not all(isinstance(item, str) and item and item == item.strip() and len(item) <= 128 for item in value)
        or len(set(value)) != len(value)
    ):
        raise InvalidRequest("allowed_actions must contain 1-32 distinct action names")
    if set(value) - SUPPORTED_ACTIONS:
        raise InvalidRequest("allowed_actions contains an unsupported worker capability")
    return list(value)


def _proof(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > 256 or not value.isascii():
        raise Forbidden("membership proof is missing, invalid or expired")
    return value


def _outcome(row: Row) -> dict[str, Any]:
    return {
        "goal_id": row["goal_id"],
        "member_id": row["member_id"],
        "assignment_id": row["assignment_id"],
        "issuer": row["issuer"],
        "objective": row["objective"],
        "allowed_actions": json.loads(row["allowed_actions"]),
        "intended_deliverable": row["intended_deliverable"],
        "acceptance_check": row["acceptance_check"],
        "reviewer": row["reviewer"],
        "contact": row["contact"],
        "revision": row["revision"],
        "checkpoint": row["checkpoint"],
        "checkpoint_revision": row["checkpoint_revision"],
    }


def _assignment(conn: Connection, member_id: str) -> Row:
    row = conn.execute(
        "SELECT a.*, m.active FROM worker_assignments a JOIN worker_memberships m ON m.member_id = a.member_id "
        "WHERE a.member_id = ?",
        (member_id,),
    ).fetchone()
    if row is None or not row["active"]:
        raise Forbidden("membership is inactive or has no assignment")
    return row


def resolve_member(conn: Connection, config: Config, proof: object, *, expected_member_id: str | None = None) -> Row:
    """Resolve a proof without exposing whether any other membership exists."""
    require_enabled(config)
    raw = _proof(proof)
    query = "SELECT * FROM worker_memberships WHERE proof_digest = ? AND active = 1"
    params: tuple[Any, ...] = (auth.token_digest(raw),)
    if expected_member_id is not None:
        query += " AND member_id = ?"
        params += (expected_member_id,)
    row = conn.execute(query, params).fetchone()
    if row is None:
        raise Forbidden("membership proof is missing, invalid or expired")
    return row


def _request(conn: Connection, principal: str, request_id: str | None, digest: str, kind: str) -> Row | None:
    if request_id is None:
        return None
    row = conn.execute(
        "SELECT * FROM worker_operations WHERE principal = ? AND kind = ? AND request_id = ?",
        (principal, kind, request_id),
    ).fetchone()
    if row is None:
        return None
    if row["request_digest"] != digest or row["kind"] != kind:
        raise IdempotencyConflict(f"request_id {request_id} was already used with a different operation")
    return row


def _save_request(
    conn: Connection, principal: str, request_id: str | None, digest: str, kind: str, result: dict[str, Any]
) -> None:
    if request_id is not None:
        conn.execute(
            "INSERT INTO worker_operations (principal, request_id, kind, request_digest, result, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (principal, request_id, kind, digest, json.dumps(result, sort_keys=True), events.now()),
        )


def provision(
    conn: Connection,
    config: Config,
    issuer: str,
    *,
    goal_id: str,
    member_id: str,
    assignment_id: str,
    objective: str,
    allowed_actions: list[str],
    intended_deliverable: str,
    acceptance_check: str,
    reviewer: str,
    contact: str,
    revision: int = 1,
    request_id: str | None = None,
    membership_token_digest: str | None = None,
) -> dict[str, Any]:
    """Atomically create one goal membership and its first assignment."""
    require_enabled(config)
    if issuer not in config.assignments.issuer_roles:
        raise Forbidden("this role may not provision worker assignments")
    ensure_schema(conn)
    goal_id, member_id, assignment_id = (
        _identifier(goal_id, "goal_id"),
        _identifier(member_id, "member_id"),
        _identifier(assignment_id, "assignment_id"),
    )
    objective = _text(objective, "objective")
    intended_deliverable = _text(intended_deliverable, "intended_deliverable")
    acceptance_check = _text(acceptance_check, "acceptance_check")
    reviewer, contact = _identifier(reviewer, "reviewer"), _identifier(contact, "contact")
    if type(revision) is not int or revision < 1:
        raise InvalidRequest("revision must be a positive integer")
    action_values = _actions(allowed_actions)
    if membership_token_digest is not None and (
        not isinstance(membership_token_digest, str)
        or len(membership_token_digest) != 64
        or any(char not in "0123456789abcdef" for char in membership_token_digest)
    ):
        raise InvalidRequest("membership_token_digest must be a lowercase SHA-256 hex digest")
    proof = secrets.token_urlsafe(32) if membership_token_digest is None else None
    proof_digest = auth.token_digest(proof) if proof is not None else membership_token_digest
    digest_body = {
        "issuer": issuer,
        "goal_id": goal_id,
        "member_id": member_id,
        "assignment_id": assignment_id,
        "objective": objective,
        "allowed_actions": action_values,
        "intended_deliverable": intended_deliverable,
        "acceptance_check": acceptance_check,
        "reviewer": reviewer,
        "contact": contact,
        "revision": revision,
    }
    if membership_token_digest is not None:
        digest_body["membership_token_digest"] = proof_digest
    digest = events.request_digest("provision_assignment", digest_body)
    with conn.transaction():
        prior = _request(conn, issuer, request_id, digest, "provision")
        if prior is not None:
            result = json.loads(prior["result"])
            return {**result, "replayed": True, "membership_proof": None}
        existing = conn.execute(
            "SELECT * FROM worker_assignments WHERE assignment_id = ? OR member_id = ?", (assignment_id, member_id)
        ).fetchone()
        if existing is not None:
            # A stable request may safely replay even when the operation record was lost, but a different payload
            # must never overwrite an existing member or assignment.
            if (
                existing["assignment_id"] != assignment_id
                or existing["member_id"] != member_id
                or existing["goal_id"] != goal_id
            ):
                raise IdempotencyConflict("member or assignment id is already used by another goal")
            raise IdempotencyConflict("assignment already exists; retry the original request_id")
        if conn.execute("SELECT 1 FROM worker_goals WHERE goal_id = ?", (goal_id,)).fetchone() is None:
            conn.execute(
                "INSERT INTO worker_goals (goal_id, issuer, created_at) VALUES (?, ?, ?)",
                (goal_id, issuer, events.now()),
            )
        elif conn.execute("SELECT issuer FROM worker_goals WHERE goal_id = ?", (goal_id,)).one()[0] != issuer:
            raise Forbidden("only the goal issuer may provision its worker membership")
        conn.execute(
            "INSERT INTO worker_memberships (member_id, goal_id, issuer, proof_digest, active, created_at) "
            "VALUES (?, ?, ?, ?, 1, ?)",
            (member_id, goal_id, issuer, proof_digest, events.now()),
        )
        conn.execute(
            "INSERT INTO worker_assignments (assignment_id, goal_id, member_id, issuer, objective, allowed_actions, "
            "intended_deliverable, acceptance_check, reviewer, contact, revision, checkpoint, checkpoint_revision, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, ?, ?)",
            (
                assignment_id,
                goal_id,
                member_id,
                issuer,
                objective,
                json.dumps(action_values, separators=(",", ":")),
                intended_deliverable,
                acceptance_check,
                reviewer,
                contact,
                revision,
                events.now(),
                events.now(),
            ),
        )
        result = _outcome(_assignment(conn, member_id))
        _save_request(conn, issuer, request_id, digest, "provision", result)
    return {**result, "membership_proof": proof, "replayed": False}


def read(conn: Connection, config: Config, proof: object, *, expected_member_id: str) -> dict[str, Any]:
    member = resolve_member(conn, config, proof, expected_member_id=expected_member_id)
    with conn.snapshot():
        return _outcome(_assignment(conn, member["member_id"]))


def checkpoint(
    conn: Connection,
    config: Config,
    proof: object,
    *,
    checkpoint_value: str,
    expected_checkpoint_revision: int | None,
    expected_revision: int | None = None,
    request_id: str | None = None,
    expected_member_id: str,
) -> dict[str, Any]:
    member = resolve_member(conn, config, proof, expected_member_id=expected_member_id)
    checkpoint_value = _text(checkpoint_value, "checkpoint")
    if expected_checkpoint_revision is None:
        expected_checkpoint_revision = expected_revision
    if type(expected_checkpoint_revision) is not int or expected_checkpoint_revision < 0:
        raise InvalidRequest("expected_checkpoint_revision must be a non-negative integer")
    digest = events.request_digest(
        "checkpoint_assignment",
        {
            "member_id": member["member_id"],
            "checkpoint": checkpoint_value,
            "expected_checkpoint_revision": expected_checkpoint_revision,
        },
    )
    with conn.transaction():
        prior = _request(conn, member["member_id"], request_id, digest, "checkpoint")
        if prior is not None:
            return {**json.loads(prior["result"]), "replayed": True}
        row = _assignment(conn, member["member_id"])
        if "checkpoint" not in json.loads(row["allowed_actions"]):
            raise Forbidden("this assignment does not allow checkpoint")
        if row["checkpoint_revision"] != expected_checkpoint_revision:
            raise StaleRevision(
                f"checkpoint is at revision {row['checkpoint_revision']}, expected {expected_checkpoint_revision}"
            )
        next_revision = expected_checkpoint_revision + 1
        conn.execute(
            "UPDATE worker_assignments SET checkpoint = ?, checkpoint_revision = ?, updated_at = ? "
            "WHERE assignment_id = ? AND checkpoint_revision = ?",
            (checkpoint_value, next_revision, events.now(), row["assignment_id"], expected_checkpoint_revision),
        )
        result = _outcome(_assignment(conn, member["member_id"]))
        _save_request(conn, member["member_id"], request_id, digest, "checkpoint", result)
    return {**result, "replayed": False}
