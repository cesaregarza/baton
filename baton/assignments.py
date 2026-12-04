"""Goal-scoped worker memberships, assignments and resumable checkpoints.

Workers have no listing operation. A membership bearer is resolved by its
private digest to exactly one member inside the transaction that performs the
operation. Only the digest is retained or passed below the authentication
boundary. A reviewer can list only the pending results assigned to its own role.
"""

from __future__ import annotations

import hmac
import json
import uuid
from typing import Any

from baton import events
from baton.config import Config
from baton.database import Connection, Row
from baton.database.schema import WORKER_RESULT_TABLES, WORKER_TABLES
from baton.errors import Forbidden, IdempotencyConflict, InvalidRequest, MailboxFull, StaleRevision
from baton.messages import limits as message_limits
from baton.messages import mailbox
from baton.wiki import pages as wiki_pages

MAX_ID = 128
MAX_TEXT = 16_384
MAX_ACTIONS = 32
SUPPORTED_ACTIONS = frozenset({"checkpoint", "submit_result", "peer_question"})


def ensure_schema(conn: Connection) -> None:
    """Initialize optional assignment tables only on an enabled host or authorized issuance path."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'worker_goals'").fetchone() is None:
        with conn.transaction():
            for statement in WORKER_TABLES:
                conn.execute(statement)


def ensure_result_schema(conn: Connection) -> None:
    """Initialize only the default-off result tables, without changing the original pilot tables."""
    ensure_schema(conn)
    if not conn.table_exists("worker_result_submissions"):
        with conn.transaction():
            for statement in WORKER_RESULT_TABLES:
                conn.execute(statement)


def require_enabled(config: Config) -> None:
    if not config.assignments.enabled:
        raise Forbidden("worker assignments are disabled")


def require_result_review(config: Config) -> None:
    require_enabled(config)
    if not config.assignments.result_review:
        raise Forbidden("assignment result review is disabled")


def _text(value: object, field: str, *, max_length: int = MAX_TEXT) -> str:
    if not isinstance(value, str) or not value or len(value) > max_length or value != value.strip():
        raise InvalidRequest(f"{field} must be non-empty text of at most {max_length} characters")
    return value


def _identifier(value: object, field: str) -> str:
    return _text(value, field, max_length=MAX_ID)


def _actions(value: object) -> list[str]:
    if (
        not isinstance(value, list)
        or not 0 <= len(value) <= MAX_ACTIONS
        or not all(isinstance(item, str) and item and item == item.strip() and len(item) <= 128 for item in value)
        or len(set(value)) != len(value)
    ):
        raise InvalidRequest("allowed_actions must contain 0-32 distinct action names")
    if set(value) - SUPPORTED_ACTIONS:
        raise InvalidRequest("allowed_actions contains an unsupported worker capability")
    return list(value)


def _proof_digest(value: object) -> str:
    if not isinstance(value, str) or len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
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


def _project_worker_actions(result: dict[str, Any], config: Config) -> dict[str, Any]:
    """Project stored or replayed grants onto the actions usable under this run's switches."""
    result = dict(result)
    hidden = {
        action
        for action, switch in (
            ("submit_result", config.assignments.result_review),
            ("peer_question", config.assignments.peer_questions),
        )
        if not switch
    }
    result["allowed_actions"] = [action for action in result["allowed_actions"] if action not in hidden]
    return result


def _worker_outcome(row: Row, config: Config) -> dict[str, Any]:
    return _project_worker_actions(_outcome(row), config)


def _expected_revision(value: object, field: str) -> int:
    if type(value) is not int or value < 0:
        raise InvalidRequest(f"{field} must be a non-negative integer")
    return value


def _artifact(value: object) -> dict[str, Any]:
    """Validate an immutable reference without opening it or consulting any private source."""
    if not isinstance(value, dict) or value.get("kind") not in {"git", "wiki"}:
        raise InvalidRequest("artifact must be a git commit or Baton wiki revision reference")
    if value["kind"] == "git":
        if set(value) != {"kind", "repository", "commit"}:
            raise InvalidRequest("a git artifact requires only kind, repository and commit")
        repository = _text(value["repository"], "artifact.repository", max_length=1024)
        commit = value["commit"]
        if (
            not isinstance(commit, str)
            or len(commit) not in {40, 64}
            or any(char not in "0123456789abcdef" for char in commit)
        ):
            raise InvalidRequest("artifact.commit must be a full 40- or 64-character lowercase Git object id")
        return {"kind": "git", "repository": repository, "commit": commit}
    if set(value) != {"kind", "path", "revision"}:
        raise InvalidRequest("a wiki artifact requires only kind, path and revision")
    revision = value["revision"]
    if type(revision) is not int or revision < 1:
        raise InvalidRequest("artifact.revision must be a positive integer")
    return {"kind": "wiki", "path": wiki_pages.check_path(value["path"], "artifact.path"), "revision": revision}


def _routable_reviewer(config: Config, reviewer: str) -> None:
    """Require a named core role that can actually authenticate to this host."""
    entry = config.roles.get(reviewer)
    credentialed = any(token.role == reviewer for token in config.tokens) or reviewer in config.oauth.roles
    if reviewer == "guest" or entry is None or entry.display_only or not credentialed:
        raise InvalidRequest("submit_result requires a reviewer that is a credentialed core role")


def _check_grant_policy(config: Config, actions: list[str], *, member_id: str, reviewer: str, contact: str) -> None:
    """Refuse a grant that this host's switches or the assignment's own routing fields cannot support."""
    if "submit_result" in actions:
        if not config.assignments.result_review:
            raise InvalidRequest("submit_result requires assignments.result_review to be enabled")
        _routable_reviewer(config, reviewer)
    if "peer_question" in actions:
        if not config.assignments.peer_questions:
            raise InvalidRequest("peer_question requires assignments.peer_questions to be enabled")
        if contact == member_id:
            raise InvalidRequest("peer_question requires contact to name the paired member, not this member")


def _submission(conn: Connection, submission_id: str) -> Row | None:
    return conn.execute(
        "SELECT s.submission_id, s.assignment_id, s.assignment_revision, s.submission_revision,"
        " s.artifact, s.evidence, s.submitted_at, a.goal_id, a.member_id, a.issuer, a.objective,"
        " a.intended_deliverable, a.acceptance_check, a.reviewer, m.active AS member_active,"
        " v.verdict, v.correction, v.reviewed_at"
        " FROM worker_result_submissions s JOIN worker_assignments a ON a.assignment_id = s.assignment_id"
        " JOIN worker_memberships m ON m.member_id = a.member_id"
        " LEFT JOIN worker_result_verdicts v ON v.submission_id = s.submission_id WHERE s.submission_id = ?",
        (submission_id,),
    ).fetchone()


def _current_submission(conn: Connection, assignment_id: str) -> Row | None:
    row = conn.execute(
        "SELECT submission_id FROM worker_result_submissions WHERE assignment_id = ?"
        " ORDER BY submission_revision DESC LIMIT 1",
        (assignment_id,),
    ).fetchone()
    return _submission(conn, row["submission_id"]) if row is not None else None


def _result(row: Row) -> dict[str, Any]:
    return {
        "submission_id": row["submission_id"],
        "assignment_revision": row["assignment_revision"],
        "submission_revision": row["submission_revision"],
        "artifact": json.loads(row["artifact"]),
        "evidence": row["evidence"],
        "submitted_at": row["submitted_at"],
    }


def _verdict(row: Row) -> dict[str, Any]:
    return {
        "status": row["verdict"] or "pending",
        "reviewer": row["reviewer"],
        "correction": row["correction"],
        "reviewed_at": row["reviewed_at"],
    }


def _review_view(row: Row) -> dict[str, Any]:
    return {
        "goal_id": row["goal_id"],
        "member_id": row["member_id"],
        "assignment_id": row["assignment_id"],
        "issuer": row["issuer"],
        "objective": row["objective"],
        "intended_deliverable": row["intended_deliverable"],
        "acceptance_check": row["acceptance_check"],
        "reviewer": row["reviewer"],
        "member_active": bool(row["member_active"]),
        "submission": _result(row),
        "verdict": _verdict(row),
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


def resolve_member(
    conn: Connection, config: Config, proof_digest: object, *, expected_member_id: str | None = None
) -> Row:
    """Resolve a membership digest without exposing whether any other membership exists."""
    require_enabled(config)
    digest = _proof_digest(proof_digest)
    query = "SELECT * FROM worker_memberships WHERE proof_digest = ? AND active = 1"
    params: tuple[Any, ...] = (digest,)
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
    membership_token_digest: str,
    request_id: str | None = None,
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
    action_values = _actions(allowed_actions)
    _check_grant_policy(config, action_values, member_id=member_id, reviewer=reviewer, contact=contact)
    if (
        not isinstance(membership_token_digest, str)
        or len(membership_token_digest) != 64
        or any(char not in "0123456789abcdef" for char in membership_token_digest)
    ):
        raise InvalidRequest("membership_token_digest must be a lowercase SHA-256 hex digest")
    if any(hmac.compare_digest(entry.sha256, membership_token_digest) for entry in config.tokens):
        raise InvalidRequest("membership token digest conflicts with a configured bearer credential")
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
        "contract_revision": 1,
    }
    digest_body["membership_token_digest"] = membership_token_digest
    digest = events.request_digest("provision_assignment", digest_body)
    with conn.transaction():
        prior = _request(conn, issuer, request_id, digest, "provision")
        if prior is not None:
            result = json.loads(prior["result"])
            return {**result, "replayed": True}
        existing = conn.execute(
            "SELECT * FROM worker_assignments WHERE assignment_id = ? OR member_id = ?", (assignment_id, member_id)
        ).fetchone()
        if existing is not None:
            # A reused member or assignment id must never overwrite existing state.
            if (
                existing["assignment_id"] != assignment_id
                or existing["member_id"] != member_id
                or existing["goal_id"] != goal_id
            ):
                raise IdempotencyConflict("member or assignment id is already used by another goal")
            raise IdempotencyConflict("assignment already exists; retry the original request_id")
        if (
            conn.execute(
                "SELECT member_id FROM worker_memberships WHERE proof_digest = ?", (membership_token_digest,)
            ).fetchone()
            is not None
        ):
            raise InvalidRequest("membership token digest is already assigned")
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
            (member_id, goal_id, issuer, membership_token_digest, events.now()),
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
                1,
                events.now(),
                events.now(),
            ),
        )
        result = _outcome(_assignment(conn, member_id))
        _save_request(conn, issuer, request_id, digest, "provision", result)
    return {**result, "replayed": False}


def revoke(
    conn: Connection, config: Config, issuer: str, *, member_id: str, request_id: str | None = None
) -> dict[str, Any]:
    """End one worker membership for good: its bearer is refused from its next request on."""
    require_enabled(config)
    # Unlike provisioning, any issuer may revoke any member, so whoever is on hand can stop a leaked bearer.
    if issuer not in config.assignments.issuer_roles:
        raise Forbidden("this role may not revoke worker memberships")
    ensure_schema(conn)
    member_id = _identifier(member_id, "member_id")
    digest = events.request_digest("revoke_assignment", {"issuer": issuer, "member_id": member_id})
    with conn.transaction():
        prior = _request(conn, issuer, request_id, digest, "revoke")
        if prior is not None:
            return {**json.loads(prior["result"]), "replayed": True}
        member = conn.execute(
            "SELECT member_id, goal_id FROM worker_memberships WHERE member_id = ?", (member_id,)
        ).fetchone()
        if member is None:
            raise InvalidRequest(f"no worker membership is named {member_id!r}; nothing was revoked")
        conn.execute("UPDATE worker_memberships SET active = 0 WHERE member_id = ?", (member["member_id"],))
        result = {"goal_id": member["goal_id"], "member_id": member["member_id"], "active": False}
        _save_request(conn, issuer, request_id, digest, "revoke", result)
    return {**result, "replayed": False}


def read(conn: Connection, config: Config, proof: object, *, expected_member_id: str) -> dict[str, Any]:
    member = resolve_member(conn, config, proof, expected_member_id=expected_member_id)
    with conn.snapshot():
        row = _assignment(conn, member["member_id"])
        result = _worker_outcome(row, config)
        if config.assignments.result_review:
            current = _current_submission(conn, row["assignment_id"])
            result |= {
                "submission": _result(current) if current is not None else None,
                "verdict": _verdict(current) if current is not None else None,
            }
        return result


def checkpoint(
    conn: Connection,
    config: Config,
    proof: object,
    *,
    checkpoint_value: str,
    expected_checkpoint_revision: int,
    request_id: str | None = None,
    expected_member_id: str,
) -> dict[str, Any]:
    member = resolve_member(conn, config, proof, expected_member_id=expected_member_id)
    checkpoint_value = _text(checkpoint_value, "checkpoint")
    _expected_revision(expected_checkpoint_revision, "expected_checkpoint_revision")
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
            return {**_project_worker_actions(json.loads(prior["result"]), config), "replayed": True}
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
        # The receipt keeps the stored grant, so a replay projects it under the switches of its own run.
        result = _outcome(_assignment(conn, member["member_id"]))
        _save_request(conn, member["member_id"], request_id, digest, "checkpoint", result)
    return {**_project_worker_actions(result, config), "replayed": False}


def submit_result(
    conn: Connection,
    config: Config,
    proof: object,
    *,
    artifact: object,
    evidence: str,
    expected_submission_revision: int,
    request_id: str | None = None,
    expected_member_id: str,
) -> dict[str, Any]:
    """Append one immutable result version and atomically notify its configured reviewer."""
    require_result_review(config)
    member = resolve_member(conn, config, proof, expected_member_id=expected_member_id)
    artifact_value = _artifact(artifact)
    evidence = _text(evidence, "evidence")
    expected_submission_revision = _expected_revision(expected_submission_revision, "expected_submission_revision")
    digest = events.request_digest(
        "submit_assignment_result",
        {
            "member_id": member["member_id"],
            "artifact": artifact_value,
            "evidence": evidence,
            "expected_submission_revision": expected_submission_revision,
        },
    )
    ensure_result_schema(conn)
    with conn.transaction():
        prior = _request(conn, member["member_id"], request_id, digest, "submit_result")
        if prior is not None:
            return {**json.loads(prior["result"]), "replayed": True}
        assignment = _assignment(conn, member["member_id"])
        if "submit_result" not in json.loads(assignment["allowed_actions"]):
            raise Forbidden("this assignment does not allow result submission")
        _routable_reviewer(config, assignment["reviewer"])
        current = _current_submission(conn, assignment["assignment_id"])
        current_revision = current["submission_revision"] if current is not None else 0
        if current_revision != expected_submission_revision:
            raise StaleRevision(
                f"assignment result is at revision {current_revision}, expected {expected_submission_revision}"
            )
        reviewer = assignment["reviewer"]
        if mailbox.unread(conn, reviewer) >= message_limits.MAX_UNREAD:
            raise MailboxFull(f"{reviewer} has {message_limits.MAX_UNREAD} unread messages; retry after it reads")
        submission_id = f"submission_{uuid.uuid4().hex[:16]}"
        next_revision = current_revision + 1
        submitted_at = events.now()
        conn.execute(
            "INSERT INTO worker_result_submissions"
            " (submission_id, assignment_id, assignment_revision, submission_revision, artifact, evidence,"
            " submitted_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                submission_id,
                assignment["assignment_id"],
                assignment["revision"],
                next_revision,
                json.dumps(artifact_value, sort_keys=True, separators=(",", ":")),
                evidence,
                submitted_at,
            ),
        )
        mailbox.store_copy(
            conn,
            message_id=mailbox.new_message_id(),
            sender=None,
            recipient=reviewer,
            text="An assignment result is ready for review.",
            notice={
                "event": "assignment.result_submitted",
                "assignment_id": assignment["assignment_id"],
                "submission_id": submission_id,
                "submission_revision": next_revision,
            },
        )
        stored = _submission(conn, submission_id)
        assert stored is not None
        result = _review_view(stored)
        _save_request(conn, member["member_id"], request_id, digest, "submit_result", result)
    return {**result, "replayed": False}


def read_result(conn: Connection, config: Config, reviewer: str, *, submission_id: str) -> dict[str, Any]:
    """Read one assigned submission by its opaque id without opening its artifact reference."""
    require_result_review(config)
    submission_id = _identifier(submission_id, "submission_id")
    with conn.snapshot():
        row = _submission(conn, submission_id)
        if row is None or row["reviewer"] != reviewer:
            raise Forbidden("this result is not assigned to the authenticated reviewer")
        return _review_view(row)


MAX_PENDING_LISTED = 50


def pending_results(
    conn: Connection, config: Config, reviewer: str, *, after: object = None, limit: object = 20
) -> dict[str, Any]:
    """List this reviewer's assignments whose latest submission has no verdict, in assignment_id order.

    `next_after` is the last assignment_id returned while more remain, and null once the list is through.
    """
    require_result_review(config)
    if after is not None:
        after = _identifier(after, "after")
    if type(limit) is not int or not 1 <= limit <= MAX_PENDING_LISTED:
        raise InvalidRequest(f"limit must be an integer from 1 to {MAX_PENDING_LISTED}")
    with conn.snapshot():
        # One past the limit, to tell a last full page from one with more after it.
        rows = conn.execute(
            "SELECT a.assignment_id, a.goal_id, s.submission_id, s.submission_revision, m.active AS member_active"
            " FROM worker_assignments a JOIN worker_memberships m ON m.member_id = a.member_id"
            " JOIN worker_result_submissions s ON s.assignment_id = a.assignment_id AND s.submission_revision ="
            " (SELECT MAX(submission_revision) FROM worker_result_submissions WHERE assignment_id = a.assignment_id)"
            " LEFT JOIN worker_result_verdicts v ON v.submission_id = s.submission_id"
            " WHERE a.reviewer = ? AND a.assignment_id > ? AND v.submission_id IS NULL"
            " ORDER BY a.assignment_id LIMIT ?",
            (reviewer, after or "", limit + 1),
        ).fetchall()
    shown = rows[:limit]
    return {
        "pending": [
            {
                "assignment_id": row["assignment_id"],
                "goal_id": row["goal_id"],
                "submission_id": row["submission_id"],
                "submission_revision": row["submission_revision"],
                "member_active": bool(row["member_active"]),
            }
            for row in shown
        ],
        "next_after": shown[-1]["assignment_id"] if len(rows) > limit else None,
    }


def review_result(
    conn: Connection,
    config: Config,
    reviewer: str,
    *,
    submission_id: str,
    verdict: str,
    correction: str | None,
    expected_submission_revision: int,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Record one immutable verdict for the specifically named current submission."""
    require_result_review(config)
    submission_id = _identifier(submission_id, "submission_id")
    if verdict not in {"accepted", "changes_requested"}:
        raise InvalidRequest("verdict must be accepted or changes_requested")
    if verdict == "changes_requested":
        correction = _text(correction, "correction")
    elif correction is not None:
        raise InvalidRequest("correction is accepted only when verdict is changes_requested")
    expected_submission_revision = _expected_revision(expected_submission_revision, "expected_submission_revision")
    digest = events.request_digest(
        "review_assignment_result",
        {
            "reviewer": reviewer,
            "submission_id": submission_id,
            "verdict": verdict,
            "correction": correction,
            "expected_submission_revision": expected_submission_revision,
        },
    )
    ensure_result_schema(conn)
    with conn.transaction():
        prior = _request(conn, reviewer, request_id, digest, "review_result")
        if prior is not None:
            return {**json.loads(prior["result"]), "replayed": True}
        row = _submission(conn, submission_id)
        if row is None or row["reviewer"] != reviewer:
            raise Forbidden("this result is not assigned to the authenticated reviewer")
        current = _current_submission(conn, row["assignment_id"])
        assert current is not None
        if row["submission_revision"] != expected_submission_revision:
            raise StaleRevision(
                f"submission is at revision {row['submission_revision']}, expected {expected_submission_revision}"
            )
        if current["submission_id"] != submission_id:
            raise StaleRevision(
                f"Submission revision {row['submission_revision']} is no longer current. "
                f"The current revision is {current['submission_revision']}."
            )
        if row["verdict"] is not None:
            raise IdempotencyConflict("submission already has a verdict; retry the original request_id")
        conn.execute(
            "INSERT INTO worker_result_verdicts"
            " (submission_id, reviewer, verdict, correction, reviewed_at) VALUES (?, ?, ?, ?, ?)",
            (submission_id, reviewer, verdict, correction, events.now()),
        )
        stored = _submission(conn, submission_id)
        assert stored is not None
        result = _review_view(stored)
        _save_request(conn, reviewer, request_id, digest, "review_result", result)
    return {**result, "replayed": False}
