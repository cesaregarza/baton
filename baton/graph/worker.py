"""The background graph producer: poll heads, extract one batch, compact, publish; never a foreground call.

Each scheduling cycle polls the allowlisted conversations in a read snapshot, then round-robins the pending
ones, giving each at most one step: one graph batch (one reserved model call), one compact phase (one
reserved call unless the deterministic view already fits), or one publication attempt (never a call).
Every external call is reserved in the ledger first, so a crash consumes it; saved candidates are validated
and reused before any new call; exhaustion blocks a conversation durably until an operator resets it. A call
the provider refused without doing any work is refunded and retried on a backoff instead, never a block.
Model processes never see the authoritative database, the source directory or any Baton secret.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from baton.config import Config
from baton.config.graph_worker import CONVERSATION_ID
from baton.database.store import connection
from baton.errors import BatonError
from baton.graph import compact
from baton.graph import snapshot as snapshot_module
from baton.graph.context import require_search
from baton.graph.contract import SCHEMA, GraphError, current
from baton.graph.export import export_source
from baton.graph.failure import DURABLE, REFUSALS, Category, TransportError
from baton.graph.ledger import RETRY_DELAY, Budget, Ledger, WorkerBusy, meter_report, next_utc_day, refusal_delay
from baton.graph.operations import InputOverflow, apply, prepare, restore_copies
from baton.graph.publication import publish_graph
from baton.graph.source import canonical, digest, load_json, load_source
from baton.graph.storage import atomic_json, load_state, state_lock
from baton.graph.transport import Limits, Transport, for_config

log = logging.getLogger("baton.graph.worker")
EXTRACTION_CALLS = 2
COMPACT_CALLS = 2
# A published summary this many posts behind the graph is refreshed before any further batch is taken.
SUMMARY_BACKLOG = 100
# One empty file per conversation to reset, named by its id; the running worker applies and removes them.
RESET_REQUESTS = "reset-requests"


class Blocked(Exception):
    """A durable, terminal outcome for one conversation; only an operator reset clears it."""

    def __init__(self, category: str) -> None:
        super().__init__(category)
        self.category = category


class Deferred(Exception):
    """Try this conversation again no earlier than `until`."""

    def __init__(self, until: float, category: str | None) -> None:
        super().__init__(category or "deferred")
        self.until, self.category = until, category


class CallFailed(Exception):
    def __init__(self, category: str) -> None:
        super().__init__(category)
        self.category = category


class Cancelled(Exception):
    """The service is stopping: the reserved call is spent, and nothing it returned is applied or published."""


@dataclass(frozen=True)
class Paths:
    """Where one conversation's artifacts live inside the host-owned private state directory."""

    root: Path

    @property
    def source(self) -> Path:
        return self.root / "source.json"

    @property
    def state(self) -> Path:
        return self.root / "graph.json"

    def request(self, watermark: int, revision: int) -> Path:
        return self.root / "requests" / f"w{watermark}-r{revision}.json"

    def proposal(self, request_id: str, number: int) -> Path:
        return self.root / "proposals" / f"{request_id}.{number}.json"

    def proposals_for(self, request_id: str) -> list[Path]:
        """The answers saved for one request, in the order they were saved."""
        folder = self.root / "proposals"
        return _in_order(folder.glob(f"{request_id}.*.json")) if folder.exists() else []

    def next_proposal(self, request_id: str) -> Path:
        return self.proposal(request_id, _next_number(self.proposals_for(request_id)))

    def compact_view(self, graph_digest: str) -> Path:
        return self.root / "compact" / f"{graph_digest}.json"

    def compact_candidate(self, graph_digest: str, number: int) -> Path:
        return self.root / "compact" / f"{graph_digest}.candidate.{number}.json"

    def compact_candidates(self, graph_digest: str) -> list[Path]:
        """The views saved for one graph, in the order they were saved."""
        folder = self.root / "compact"
        return _in_order(folder.glob(f"{graph_digest}.candidate.*.json")) if folder.exists() else []

    def next_compact_candidate(self, graph_digest: str) -> Path:
        return self.compact_candidate(graph_digest, _next_number(self.compact_candidates(graph_digest)))


def _number(saved: Path) -> int:
    """The number a saved answer is filed under, the last part of its name before `.json`; 0 when it has none."""
    number = saved.name.split(".")[-2]
    return int(number) if number.isascii() and number.isdigit() else 0


def _in_order(saved: Iterable[Path]) -> list[Path]:
    return sorted(saved, key=lambda path: (_number(path), path.name))


def _next_number(saved: list[Path]) -> int:
    """A number no saved answer has taken.

    An operator reset starts the attempt count again while the rejected answers stay on disk, so an answer is
    filed after the ones already saved and not under its attempt. A saved answer is never replaced.
    """
    return max((_number(path) for path in saved), default=0) + 1


class Worker:
    """One host's graph worker; construct it from a config whose `[graph_worker]` is enabled."""

    def __init__(self, config: Config, *, transport: Transport | None = None, clock: Any = time.time) -> None:
        if not config.graph_worker.enabled:
            raise GraphError("the graph worker is disabled ([graph_worker] enabled)")
        require_search()
        self.config, self.settings, self.clock = config, config.graph_worker, clock
        self.transport = transport if transport is not None else for_config(self.settings)
        self.limits = Limits(
            timeout=self.settings.call_timeout_seconds,
            max_input_bytes=self.settings.max_input_bytes,
            max_response_bytes=self.settings.max_response_bytes,
            max_output_tokens=self.settings.max_output_tokens,
        )
        self.cycle_calls = 0
        # Set by `serve`: a stopping service cancels the in-flight call and takes no further step.
        self.stop: threading.Event | None = None

    @property
    def state_dir(self) -> Path:
        assert self.settings.state_dir is not None  # an enabled section always names one
        return self.settings.state_dir

    def paths(self, conversation_id: str) -> Paths:
        return Paths(self.state_dir / conversation_id)

    # Scheduling ---------------------------------------------------------------------------------------------

    def cycle(self, ledger: Ledger | None = None) -> dict[str, Any]:
        """One scheduling cycle under the ledger lock: poll, then at most one step per pending conversation.

        `serve` passes the ledger it owns for its whole lifetime; a direct call opens and releases one.
        """
        if ledger is None:
            with Ledger.open(self.state_dir) as owned:
                return self.cycle(owned)
        interrupted = ledger.consume_interrupted()
        self.apply_resets(ledger)
        self.poll(ledger)
        self.cycle_calls = 0
        now = self.clock()
        stepped = []
        # Records outlive the allowlist (their counters are durable), but only listed conversations are served.
        listed = sorted(set(ledger.records()) & set(self.settings.conversations))
        for conversation_id in ledger.rotate(listed):
            if self.stop is not None and self.stop.is_set():
                break
            record = ledger.record(conversation_id)
            if record["phase"] in ("blocked", "idle") or record["not_before"] > now:
                continue
            self.step(ledger, conversation_id)
            stepped.append(conversation_id)
        return {
            "interrupted": interrupted,
            "stepped": stepped,
            "model_calls": self.cycle_calls,
            "records": {cid: dict(record) for cid, record in ledger.records().items()},
        }

    def apply_resets(self, ledger: Ledger) -> None:
        """Apply each queued reset that names a known record, under this worker's lock; remove every request."""
        folder = self.state_dir / RESET_REQUESTS
        if not folder.is_dir():
            return
        for request in sorted(folder.iterdir()):
            if request.is_file() and request.name in ledger.records():
                log.info("graph worker applied a reset request for %s", request.name)
                ledger.reset(request.name)
            try:
                request.unlink()
            except OSError:  # a directory or a vanished entry: nothing to apply, and the cycle goes on
                log.warning("graph worker could not remove a reset request entry")

    def poll(self, ledger: Ledger) -> None:
        """Compare canonical heads with graph W in one read snapshot; an idle thread is pending once a batch is due."""
        with connection(self.config.db_path) as conn, conn.snapshot():
            for conversation_id in self.settings.conversations:
                row = conn.execute("SELECT last_seq FROM conversations WHERE id = ?", (conversation_id,)).fetchone()
                if row is None:
                    continue
                record = ledger.record(conversation_id, str(self.paths(conversation_id).state))
                head = row["last_seq"]
                if record["phase"] == "blocked":
                    continue
                if record["phase"] == "idle" and self._due(conn, conversation_id, head, record["accepted_W"]):
                    ledger.update(conversation_id, phase="pending", target_head=head)
                elif head != record["target_head"]:
                    ledger.update(conversation_id, target_head=head)

    def _due(self, conn: Any, conversation_id: str, head: int, accepted: int) -> bool:
        """A batch is due when a full one waits or the first post after `accepted` has waited max_wait_seconds."""
        waiting, max_wait = head - accepted, self.settings.max_wait_seconds
        if waiting <= 0:
            return False
        if waiting >= self.settings.batch_size or max_wait == 0:
            return True
        oldest = conn.execute(
            "SELECT MIN(at) FROM messages WHERE conversation_id = ? AND conversation_seq = ?",
            (conversation_id, accepted + 1),
        ).fetchone()[0]
        if oldest is None:  # no copy left to date it: due, so the export reports the gap as before
            return True
        return self.clock() - datetime.fromisoformat(oldest).timestamp() >= max_wait

    def _next_phase(self, conversation_id: str, target_head: int, accepted: int, published: int) -> str:
        """After a batch or a publication: another due batch first, unless the summary is far behind.

        One publication covers at most `indexer.max_manifest_items` posts, so the summary is also published before a
        further batch would leave more unpublished posts than that.
        """
        with connection(self.config.db_path) as conn:
            due = self._due(conn, conversation_id, target_head, accepted)
        unpublished = accepted - published
        room = self.config.indexer.max_manifest_items - self.settings.batch_size
        if unpublished > 0 and not (due and unpublished < SUMMARY_BACKLOG and unpublished <= room):
            return "compacting"
        return "pending" if due else "idle"

    def step(self, ledger: Ledger, conversation_id: str) -> None:
        phase = ledger.record(conversation_id)["phase"]
        try:
            if phase in ("pending", "extracting"):
                self._extract(ledger, conversation_id)
            elif phase == "compacting":
                self._compact(ledger, conversation_id)
            elif phase == "publishing":
                self._publish(ledger, conversation_id)
        except Blocked as blocked:
            log.warning("graph worker blocked %s: %s", conversation_id, blocked.category)
            ledger.block(conversation_id, blocked.category)
        except Deferred as deferred:
            ledger.defer(conversation_id, deferred.until, deferred.category)
        except Cancelled:
            log.info("graph worker stopped during a call for %s; its attempt is spent", conversation_id)

    # Shared helpers -----------------------------------------------------------------------------------------

    def _load(self, paths: Paths) -> tuple[dict[str, Any], dict[str, Any]]:
        try:
            source = load_source(paths.source)
            with state_lock(paths.state):
                return source, load_state(paths.state, source)
        except GraphError:
            raise Blocked("unsafe_source") from None

    def _call(self, ledger: Ledger, conversation_id: str, phase: str, request: dict, schema: dict, cap: int) -> dict:
        """Reserve, then make exactly one bounded call; every outcome settles the reservation."""
        now = self.clock()
        try:
            ledger.reserve(
                conversation_id,
                phase,
                digest(request),
                now=now,
                daily_cap=self.settings.daily_call_cap,
                cycle_calls=self.cycle_calls,
                cycle_cap=self.settings.calls_per_cycle,
                attempt_cap=cap,
            )
        except Budget as budget:
            if budget.category == "daily_cap":
                raise Deferred(next_utc_day(now), "daily_cap") from None
            if budget.category == "cycle_cap":
                raise Deferred(now, None) from None
            raise Blocked(f"{phase}_failed") from None
        self.cycle_calls += 1
        started = self.clock()
        try:
            produced = self.transport.produce(request, schema, self.limits, stop=self.stop)
        except TransportError as error:
            ledger.settle({"outcome": error.category, "elapsed": self.clock() - started})
            raise self._settled(ledger, conversation_id, error.category) from None
        except BaseException:
            ledger.settle({"outcome": "crash", "elapsed": self.clock() - started})
            raise
        if self.stop is not None and self.stop.is_set():  # returned during shutdown: spent, never applied
            ledger.settle({"outcome": "cancelled", "elapsed": self.clock() - started})
            raise Cancelled()
        ledger.settle(
            {
                "outcome": "returned",
                "elapsed": produced.get("elapsed", self.clock() - started),
                "input_bytes": produced.get("input_bytes"),
                "output_bytes": produced.get("output_bytes"),
                "usage": produced.get("usage", "unknown"),
                "turns": produced.get("turns"),
            }
        )
        return produced["candidate"]

    def _settled(self, ledger: Ledger, conversation_id: str, category: Category) -> Exception:
        """What a settled failure means for the conversation; a refusal waits on the refusal backoff."""
        if category == Category.CANCELLED:
            return Cancelled()
        if category in REFUSALS:
            refusals = ledger.record(conversation_id)["refusals"]
            log.info("graph worker call for %s was refused (%s); refusal %d", conversation_id, category, refusals)
            return Deferred(self.clock() + refusal_delay(refusals), category)
        if category in DURABLE:
            return Blocked(category)
        return CallFailed(category)

    def _retry_or_block(self, ledger: Ledger, conversation_id: str, cap: int, block: str, failure: str) -> Exception:
        if ledger.record(conversation_id)["attempts"] < cap:
            return Deferred(self.clock() + RETRY_DELAY, failure)
        return Blocked(block)

    def _correction(self, request: dict, rejected: tuple[str, Any] | None) -> dict:
        model_request = request
        if rejected is not None:
            model_request = {**request, "correction": {"validation_error": rejected[0], "rejected_output": rejected[1]}}
        if len(canonical(model_request).encode("utf-8")) > self.settings.max_input_bytes:
            raise Blocked("input_limit")
        return model_request

    # Extraction ---------------------------------------------------------------------------------------------

    def _extract(self, ledger: Ledger, conversation_id: str) -> None:
        paths = self.paths(conversation_id)
        paths.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            with connection(self.config.db_path) as conn:
                export_source(conn, self.config, conversation_id, paths.source)
        except GraphError:
            raise Blocked("unsafe_source") from None
        source, state = self._load(paths)
        record = ledger.record(conversation_id)
        if state["watermark"] > record["accepted_W"] or state["watermark"] >= len(source["messages"]):
            # The checkpoint already advanced (an apply the ledger never saw): compact and publish it first.
            self._after_apply(ledger, conversation_id, state)
            return
        ledger.update(conversation_id, phase="extracting")
        request, request_path = self._request(paths, source, state)
        request_id = request["binding"]["request_id"]
        ledger.begin(conversation_id, request_id)
        if request_id in state["receipts"]:  # applied before a crash: the receipt is the proof
            self._after_apply(ledger, conversation_id, state)
            return
        rejected = None
        for saved in paths.proposals_for(request_id):  # a saved candidate is reused before any new call
            try:
                apply(paths.source, paths.state, request_path, saved)
            except GraphError as error:
                rejected = (str(error), load_json(saved))
                continue
            self._after_apply(ledger, conversation_id, self._load(paths)[1])
            return
        if ledger.record(conversation_id)["attempts"] >= EXTRACTION_CALLS:
            raise Blocked("extraction_failed")
        model_request = self._correction(request, rejected)
        try:
            candidate = self._call(ledger, conversation_id, "extracting", model_request, SCHEMA, EXTRACTION_CALLS)
        except CallFailed as failed:
            raise self._retry_or_block(
                ledger, conversation_id, EXTRACTION_CALLS, "extraction_failed", failed.category
            ) from None
        repaired, inexact, binding = restore_copies(request, candidate)
        log.info(
            "graph proposal for %s: %d of %d inexact quotes repaired; binding %s",
            conversation_id,
            repaired,
            inexact,
            "restored" if binding else "copied exactly",
        )
        saved = paths.next_proposal(request_id)
        atomic_json(saved, candidate, replace=False)
        try:
            apply(paths.source, paths.state, request_path, saved)
        except GraphError:
            raise self._retry_or_block(
                ledger, conversation_id, EXTRACTION_CALLS, "extraction_failed", "rejected"
            ) from None
        self._after_apply(ledger, conversation_id, self._load(paths)[1])

    def _request(self, paths: Paths, source: dict, state: dict) -> tuple[dict, Path]:
        request_path = paths.request(state["watermark"], state["revision"])
        if request_path.exists():
            request = load_json(request_path)
            binding = request.get("binding", {}) if isinstance(request, dict) else {}
            if binding.get("base_revision") != state["revision"] or binding.get("base_state_digest") != digest(state):
                raise Blocked("unsafe_source")
            if current(request):
                return request, request_path
            # Written under another producer contract, so no answer to it could be applied. Its saved proposals
            # are filed under its own id: the batch is prepared again and starts with a full attempt count.
            request_path.unlink()
        try:
            request = prepare(
                paths.source,
                paths.state,
                request_path,
                batch_size=self.settings.batch_size,
                max_input_bytes=self.settings.max_input_bytes,
            )
        except InputOverflow:
            raise Blocked(Category.INPUT_LIMIT) from None
        except GraphError:
            raise Blocked(Category.UNSAFE_SOURCE) from None
        return request, request_path

    def _after_apply(self, ledger: Ledger, conversation_id: str, state: dict) -> None:
        record = ledger.record(conversation_id)
        accepted = state["watermark"]
        phase = self._next_phase(conversation_id, record["target_head"], accepted, record["published_W"])
        ledger.accept(
            conversation_id, accepted, self.clock(), phase=phase, request_id=None, attempts=0, error_category=None
        )

    # Compaction ---------------------------------------------------------------------------------------------

    def _bounds(self) -> dict[str, int]:
        return {
            "max_body_bytes": compact.body_limit(self.config.indexer.max_artifact_bytes),
            "max_citations": self.config.indexer.max_citations,
        }

    def _compact(self, ledger: Ledger, conversation_id: str) -> None:
        paths = self.paths(conversation_id)
        source, state = self._load(paths)
        snapshot = snapshot_module.project(state)
        graph_digest = snapshot["graph_digest"]
        view_path = paths.compact_view(graph_digest)
        if view_path.exists():
            self._to_publishing(ledger, conversation_id, graph_digest)
            return
        rendered = compact.render_view(snapshot, source)
        if compact.fits(rendered, snapshot, source, **self._bounds()):  # no model pass, so no model input bound
            atomic_json(view_path, rendered, replace=False)
            self._to_publishing(ledger, conversation_id, graph_digest)
            return
        request = compact.compact_request(snapshot, source, **self._bounds())
        if len(canonical(request).encode("utf-8")) > self.settings.max_input_bytes:
            raise Blocked("input_limit")
        ledger.begin(conversation_id, "compact:" + graph_digest)
        rejected = None
        for saved in paths.compact_candidates(graph_digest):
            candidate = load_json(saved)
            try:
                compact.validate_compact(candidate, snapshot, source, **self._bounds())
            except GraphError as error:
                rejected = (str(error), candidate)
                continue
            atomic_json(view_path, candidate, replace=False)
            self._to_publishing(ledger, conversation_id, graph_digest)
            return
        if ledger.record(conversation_id)["attempts"] >= COMPACT_CALLS:
            raise Blocked("compact_failed")
        model_request = self._correction(request, rejected)
        try:
            candidate = self._call(ledger, conversation_id, "compacting", model_request, compact.SCHEMA, COMPACT_CALLS)
        except CallFailed as failed:
            raise self._retry_or_block(
                ledger, conversation_id, COMPACT_CALLS, "compact_failed", failed.category
            ) from None
        atomic_json(paths.next_compact_candidate(graph_digest), candidate, replace=False)
        try:
            compact.validate_compact(candidate, snapshot, source, **self._bounds())
        except GraphError:
            raise self._retry_or_block(ledger, conversation_id, COMPACT_CALLS, "compact_failed", "rejected") from None
        atomic_json(view_path, candidate, replace=False)
        self._to_publishing(ledger, conversation_id, graph_digest)

    def _to_publishing(self, ledger: Ledger, conversation_id: str, graph_digest: str) -> None:
        ledger.update(conversation_id, phase="publishing", error_category=None)
        ledger.begin(conversation_id, "publish:" + graph_digest)

    # Publication --------------------------------------------------------------------------------------------

    def _publish(self, ledger: Ledger, conversation_id: str) -> None:
        paths = self.paths(conversation_id)
        source, state = self._load(paths)
        snapshot = snapshot_module.project(state)
        graph_digest = snapshot["graph_digest"]
        view_path = paths.compact_view(graph_digest)
        if not view_path.exists():  # the compact view belongs to another digest: compact this graph first
            ledger.update(conversation_id, phase="compacting", request_id=None, attempts=0)
            return
        record = ledger.begin(conversation_id, "publish:" + graph_digest)
        if record["attempts"] >= self.settings.publication_attempts:
            raise Blocked("publication_failed")
        ledger.update(conversation_id, attempts=record["attempts"] + 1)
        try:
            with connection(self.config.db_path) as conn:
                publish_graph(
                    conn,
                    self.config,
                    self.settings.producer,
                    paths.source,
                    paths.state,
                    generation=self.settings.generation,
                    view=load_json(view_path),
                    attach_graph=True,
                )
        except (GraphError, BatonError, OSError) as error:
            log.warning("graph publication failed for %s: %s", conversation_id, type(error).__name__)
            raise self._retry_or_block(
                ledger, conversation_id, self.settings.publication_attempts, "publication_failed", "publication_failed"
            ) from None
        accepted = state["watermark"]
        ledger.accept(
            conversation_id,
            accepted,
            self.clock(),
            published_W=accepted,
            phase=self._next_phase(conversation_id, ledger.record(conversation_id)["target_head"], accepted, accepted),
            request_id=None,
            attempts=0,
            error_category=None,
        )


def serve(config: Config, stop: threading.Event, *, worker: Worker | None = None) -> None:
    """Own the state directory for the whole service lifetime and run cycles until `stop`.

    The exclusive ledger lock is taken before verification and held through every idle wait, so a second
    service against the same directory ends at once without inference; an administrative reset meanwhile is
    queued for this worker's next cycle. A failed verification is logged and leaves the worker running: the
    transport verifies again before its next launch, and nothing launches unverified. A stop during a call
    cancels it and returns only after its process is cleaned up.
    """
    try:
        worker = worker if worker is not None else Worker(config)
        worker.stop = stop
        with Ledger.open(worker.state_dir) as ledger:
            try:
                verified = worker.transport.verify()
                log.info(
                    "graph worker verified %s, version %s", verified.get("mode"), verified.get("version", "unknown")
                )
            except TransportError as error:
                log.warning(
                    "graph worker provider is not verified (%s); it verifies again before a launch", error.category
                )
            while not stop.is_set():
                try:
                    worker.cycle(ledger)
                except Exception as error:  # the loop must survive one bad cycle; nothing it read reaches the log
                    log.warning("graph worker cycle failed: %s", type(error).__name__)
                stop.wait(config.graph_worker.poll_seconds)
    except WorkerBusy:
        log.error("graph worker is off for this run: another worker owns its state directory")
    except (GraphError, OSError) as error:
        log.error("graph worker is off for this run: %s", error)


def status(config: Config) -> dict[str, Any]:
    """The ledger as stored (records, budget, recent sanitized call outcomes) and its meter with tokens per post.

    Read-only, no lock needed.
    """
    settings = config.graph_worker
    if not settings.enabled or settings.state_dir is None:
        return {"enabled": False}
    path = settings.state_dir / "ledger.json"
    ledger = load_json(path) if path.exists() else {"conversations": {}, "calls": {}, "refused": {}, "in_flight": None}
    return {
        "enabled": True,
        "producer": settings.producer,
        "provider": settings.provider,
        **ledger,
        "meter": meter_report(ledger),
    }


def reset(config: Config, conversation_id: str) -> dict[str, Any]:
    """Explicit host administration: clear one blocked record, now or, while a service runs, at its next cycle.

    With the ledger lock free the reset is applied at once. A running service holds the lock, so the command
    leaves a request naming the conversation in the state directory, and that worker applies it under its own
    lock. Either way only a conversation with a ledger record can be reset.
    """
    settings = config.graph_worker
    if not settings.enabled or settings.state_dir is None:
        raise GraphError("the graph worker is disabled ([graph_worker] enabled)")
    if not CONVERSATION_ID.fullmatch(conversation_id):  # the id also names the request file
        raise GraphError("unknown worker conversation record")
    try:
        return _reset_now(settings.state_dir, conversation_id)
    except WorkerBusy:
        return _request_reset(config, settings.state_dir, conversation_id)


def _reset_now(state_dir: Path, conversation_id: str) -> dict[str, Any]:
    with Ledger.open(state_dir) as ledger:
        if conversation_id not in ledger.records():
            raise GraphError("unknown worker conversation record")
        (state_dir / RESET_REQUESTS / conversation_id).unlink(missing_ok=True)  # applied here, not again later
        return dict(ledger.reset(conversation_id))


def _request_reset(config: Config, state_dir: Path, conversation_id: str) -> dict[str, Any]:
    if conversation_id not in status(config)["conversations"]:  # the ledger file is replaced atomically
        raise GraphError("unknown worker conversation record")
    folder = state_dir / RESET_REQUESTS
    folder.mkdir(mode=0o700, exist_ok=True)
    os.close(os.open(folder / conversation_id, os.O_CREAT | os.O_WRONLY | os.O_CLOEXEC, 0o600))
    return {
        "conversation_id": conversation_id,
        "reset": "requested",
        "detail": "the running graph worker applies it at the start of its next cycle",
    }
