"""Refusals every interface reports the same way: a stable `code` and a human-readable detail."""

from __future__ import annotations


class BatonError(Exception):
    code = "baton_error"
    # Fields a refusal reports beside its code and detail, such as where to resume.
    extra: dict = {}


class InvalidRequest(BatonError):
    code = "invalid_request"


class IdempotencyConflict(BatonError):
    code = "idempotency_conflict"


class UnknownJob(BatonError):
    code = "unknown_job"


class UnknownRole(BatonError):
    code = "unknown_role"


class UnknownToken(BatonError):
    """No configured bearer token has that name."""

    code = "unknown_token"


class IllegalTransition(BatonError):
    code = "illegal_transition"


class StaleRevision(BatonError):
    """The job's state changed since the revision the caller read."""

    code = "stale_revision"


class StaleReference(StaleRevision):
    """A reference or a wiki page was edited from a revision it is no longer at; `current_revision` says where it is.

    A job's stale refusal carries no such field, so this one adds it and `StaleRevision` itself stays as it was.
    """

    def __init__(self, detail: str, current_revision: int) -> None:
        super().__init__(detail)
        self.extra = {"current_revision": current_revision}


class RequestTooOld(BatonError):
    code = "request_too_old"


class Forbidden(BatonError):
    """The caller's role lacks the permission the config gives for this."""

    code = "forbidden"


class ConversationsDisabled(BatonError):
    code = "conversations_disabled"


class UnknownConversation(BatonError):
    code = "unknown_conversation"


class UnknownTopic(BatonError):
    code = "unknown_topic"


class UnknownReference(BatonError):
    """The topic has no such reference, or the reference has no such revision."""

    code = "unknown_reference"


class WorkspaceExists(BatonError):
    code = "workspace_exists"


class WorkspaceBusy(BatonError):
    code = "workspace_busy"


class WorkspaceUnavailable(BatonError):
    code = "workspace_unavailable"


class UnknownWikiPage(BatonError):
    """The wiki has no page at that path, or the page has no such revision."""

    code = "unknown_wiki_page"


class WikiUnavailable(BatonError):
    """A shared store failed the host's directory or schema checks."""

    code = "wiki_unavailable"


class NotAParticipant(BatonError):
    code = "not_a_participant"


class ConversationRateLimited(BatonError):
    code = "conversation_rate_limited"


class UnknownMessage(BatonError):
    """No message with that id that the caller may read. The same refusal either way, so it reveals nothing."""

    code = "unknown_message"


class UnsupportedKind(BatonError):
    code = "unsupported_kind"


class UnknownBatch(BatonError):
    code = "unknown_batch"


class BatchExpired(BatonError):
    code = "batch_expired"


class BatchClosed(BatonError):
    code = "batch_closed"


class BatchIncomplete(BatonError):
    code = "batch_incomplete"


class BatchSuperseded(BatonError):
    code = "batch_superseded"


class VersionConflict(BatonError):
    code = "version_conflict"


class CheckpointGap(BatonError):
    code = "checkpoint_gap"


class UpToDate(BatonError):
    code = "up_to_date"


class LimitExceeded(BatonError):
    """A bound was hit; `limit` names which, so the caller can tell one from another without parsing text."""

    code = "limit_exceeded"

    def __init__(self, detail: str, limit: str) -> None:
        super().__init__(detail)
        self.extra = {"limit": limit}


class ProvenanceLimitExceeded(BatonError):
    """A kind's inputs can't be recorded within the caps, so nothing advances for it and it stays dirty."""

    code = "provenance_limit_exceeded"

    def __init__(self, detail: str, *, limit: str, conversation_id: str, kind: str, segments: int, items: int) -> None:
        super().__init__(detail)
        self.extra = {
            "limit": limit,
            "conversation_id": conversation_id,
            "kind": kind,
            "segments": segments,
            "items": items,
        }


class NothingToIndex(BatonError):
    code = "nothing_to_index"


class VectorsIncomplete(BatonError):
    code = "vectors_incomplete"


class VectorConflict(BatonError):
    code = "vector_conflict"


class EmbeddingProfileConflict(BatonError):
    """Another producer's active generation already embeds this model with a different signature."""

    code = "embedding_profile_conflict"

    def __init__(self, detail: str, model: str, signature: dict, other: dict) -> None:
        super().__init__(detail)
        self.extra = {"model": model, "signature": signature, "other": other}


class UnknownGeneration(BatonError):
    code = "unknown_generation"


class GenerationDropped(BatonError):
    code = "generation_dropped"


class GenerationActive(BatonError):
    code = "generation_active"


class ActivationRefused(BatonError):
    """A generation can't be switched to yet: `pairs` names (some of) the (conversation, kind) pairs not current."""

    def __init__(self, detail: str, pairs: list[dict]) -> None:
        super().__init__(detail)
        self.extra = {"pairs": pairs[:20], "count": len(pairs)}


class GenerationIncomplete(ActivationRefused):
    code = "generation_incomplete"


class GenerationBehind(ActivationRefused):
    code = "generation_behind"


class ReconcileRequired(BatonError):
    """More pairs than one activation checks: the operator raises the bound in config and retries the same one."""

    code = "reconcile_required"

    def __init__(self, detail: str, pairs: int, bound: int) -> None:
        super().__init__(detail)
        self.extra = {"pairs": pairs, "bound": bound, "key": "indexer.max_activation_reconcile"}


class GraphError(ValueError):
    """Safe, source-free diagnostic for an invalid graph operation."""


class GraphUnavailable(BatonError):
    """No served summary with a graph attachment that the caller may read; the same refusal whatever the cause."""

    code = "graph_unavailable"


class SnapshotUnavailable(BatonError):
    """The named graph snapshot is no longer the served one, or never belonged to this conversation: start again."""

    code = "snapshot_unavailable"


class ItemTooLarge(BatonError):
    """One indivisible graph detail exceeds the response cap; it is never returned in part."""

    code = "item_too_large"


class CursorExpired(BatonError):
    """The change-log position is from another log, or older than the oldest change kept: start again from state."""

    code = "cursor_expired"

    def __init__(self, detail: str, reset_cursor: str) -> None:
        super().__init__(detail)
        self.extra = {"reset_cursor": reset_cursor, "resync": True}


class SwarmIncomplete(BatonError):
    """A swarm ran, and at least one requested seat did not complete its turn; the receipts say which and why."""

    code = "swarm_incomplete"

    def __init__(self, report: dict) -> None:
        super().__init__(f"{report['requested'] - report['completed']} of {report['requested']} seats did not complete")
        self.extra = report


class SwarmUnrecorded(BatonError):
    """Every seat completed, but the run's durable record could not be saved in full."""

    code = "swarm_unrecorded"

    def __init__(self, report: dict) -> None:
        super().__init__("the run's record under --record is incomplete, so these receipts are the whole account")
        self.extra = report


class SwarmUnreconciled(BatonError):
    """A host call failed during `swarm reconcile`, so some sends were not checked; the report says which."""

    code = "swarm_unreconciled"

    def __init__(self, report: dict) -> None:
        super().__init__(f"the host could not be asked about every send ({report['host']['failure']})")
        self.extra = report


class SwarmUncollected(BatonError):
    """A check failed during `swarm collect`, so this page credits no post; the report says which check."""

    code = "swarm_uncollected"

    def __init__(self, report: dict) -> None:
        super().__init__(f"no post was credited on this page ({report['coverage']['reason']})")
        self.extra = report
