from __future__ import annotations

import asyncio
import hmac as hmac_mod
import os
import secrets
import sqlite3
import tempfile
import threading
import time
from collections.abc import AsyncIterator
from concurrent.futures import Future as ConcurrentFuture
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from starlette.datastructures import UploadFile as StarletteUploadFile

from nexus_ai_agent.api.dashboard import router as dashboard_router
from nexus_ai_agent.api.safe_errors import log_api_failure, safe_detail
from nexus_ai_agent.api.studio import router as studio_router
from nexus_ai_agent.api.studio_ibpc import router as studio_ibpc_router
from nexus_ai_agent.api.studio_production_dr_api import install_production_dr_routes
from nexus_ai_agent.api.studio_real_media_slice_api import (
    router as studio_real_media_slice_router,
)
from nexus_ai_agent.api.studio_surface import install_studio_surface
from nexus_ai_agent.api.studio_web import install_studio_web
from nexus_ai_agent.config.settings import get_settings
from nexus_ai_agent.core.ssrf_guard import SafeAsyncTransport, SSRFBlockError, validate_url
from nexus_ai_agent.creative import image_post
from nexus_ai_agent.creative.ffmpeg_executor import execute_ffmpeg_commands
from nexus_ai_agent.creative.playground_marketplace.federation_bridge import (
    router as marketplace_nef_bridge_router,
)
from nexus_ai_agent.creative.playground_marketplace.studio_api_and_l4_verifier import (
    router as playground_marketplace_router,
)
from nexus_ai_agent.creative.video_director import analyze_video_with_gemini
from nexus_ai_agent.observability.logging import get_logger
from nexus_ai_agent.product.queue_job_read import QueueJobReadAdapter
from nexus_ai_agent.worker import default_job_handlers, job_queue_db_path

CREATIVE_IMAGE_POST_AVAILABLE = hasattr(image_post, "generate_image_post")
_creative_registry: QueueJobReadAdapter | None = None


async def _video_edit_job_handler(payload: dict[str, object]) -> dict[str, object]:
    """Canonical queue handler for the legacy video_edit lane.

    Runs what the old in-process background task ran (Gemini plan ->
    FFmpeg execution), but under the durable queue's fencing: the row is
    the job record, the attempt fencing token is monotonic, and the
    result — not a status write — is what completes the job.
    """
    import os as _os

    data = dict(payload)
    settings = get_settings()
    _cleanup = data.get("cleanup_path")
    cleanup_path = _cleanup if isinstance(_cleanup, str) else None
    local_input_path = cleanup_path
    _source = data.get("source")
    source = _source if isinstance(_source, str) else None
    try:
        if source and source.startswith(("http://", "https://")):
            local_input_path = await _download_video_to_temp(source)
        if local_input_path is None or not _os.path.exists(local_input_path):
            raise RuntimeError("No local video source available for processing")
        plan = await analyze_video_with_gemini(
            local_input_path,
            settings.creative_gemini_api_key or "",
        )
        from uuid import uuid4 as _uuid4

        output_path = str(Path(settings.creative_temp_dir) / f"video-edit-{_uuid4().hex}.mp4")
        result = await execute_ffmpeg_commands(plan, local_input_path, output_path)
        if not result.success:
            raise RuntimeError(result.error_message or "FFmpeg execution failed")
        return result.model_dump()
    finally:
        if local_input_path:
            Path(local_input_path).unlink(missing_ok=True)


def get_creative_registry() -> QueueJobReadAdapter:
    """The single job authority for the HTTP API.

    Returns a thin read adapter over the *same* durable ``InProcessJobQueue``
    sidecar (``{NEXUS_DB_PATH}.jobs.sqlite3``) that the bot and CLI drain —
    no second job database exists in this process.  The canonical creative
    handlers are registered so enqueued jobs are picked up on this process's
    event loop, and the legacy ``video_edit`` lane is registered here too
    (it previously ran as an ownerless background task).
    """
    global _creative_registry
    from nexus_ai_agent.adapters.in_process_job_queue import InProcessJobQueue
    from nexus_ai_agent.creative.render_jobs import build_creative_render_publication

    settings = get_settings()
    db_path = job_queue_db_path(settings.db_path)
    if (
        _creative_registry is None
        or _creative_registry.queue.db_path != db_path
        or _creative_registry.queue.shutdown_complete
    ):
        # A shut-down queue is terminal: it released ownership, but its
        # publication fence is closed for good, so a second lifespan must get a
        # fresh graph rather than an instance that admits jobs it can never
        # publish.  Ownership — not runtime state — is what a repeat cycle
        # recovers; the old instance is dropped, never reopened.
        # Evidence degrades, execution never dies for the ledger (D-0024) —
        # the same causal-observer wiring the bot and the CLI drain use.  The
        # API composition root must journal its durable transitions too:
        # without it, HTTP-admitted jobs have zero ledger records and the
        # production PassportBuilder can only reach INCOMPLETE
        # (missing_transition_record) instead of reconstructing the verified
        # causal account from durable records.
        from nexus_ai_agent.provenance import QueueLedgerObserver
        from nexus_ai_agent.provenance.paths import (
            causal_journal_db_path,
            try_open_causal_journal,
        )

        journal = try_open_causal_journal(causal_journal_db_path(db_path))
        causal_observer = QueueLedgerObserver(journal) if journal is not None else None

        async def _on_job_finished(_completion: object) -> None:
            # R1 / W12-R1: the evidence plane after the durable commit — drain
            # the queue-owned provenance outbox into the durable graph after
            # every terminal job, the same automatic contract as the bot
            # (bot/app.py `_run_completion_evidence`). Single-flight with the
            # lifespan startup drain; bounded passes; structured counters; a
            # capped progress re-arm when backlog remains. A graph failure
            # degrades evidence, never execution: the queue stays authoritative.
            try:
                stats = await _drain_provenance(db_path, trigger="job_finished")
                _schedule_provenance_progress(db_path, stats)
            except Exception:  # noqa: BLE001 - evidence must degrade, not execution
                logger.warning("provenance_reconciliation_failed", exc_info=True)

        queue = InProcessJobQueue(
            db_path,
            causal_observer=causal_observer,
            on_job_finished=_on_job_finished,
        )
        handlers = default_job_handlers()
        handlers["video_edit"] = _video_edit_job_handler
        for job_type, handler in handlers.items():
            queue.register_handler(job_type, handler)
        queue.register_artifact_publication(
            "creative_render",
            build_creative_render_publication(Path(f"{db_path}.artifacts")),
        )
        _creative_registry = QueueJobReadAdapter(queue)
    return _creative_registry


logger = get_logger(__name__)

# --- W12-R1/R2 provenance drain: owned single-flight, fair, shutdown-safe ----
#: Synchronization domain (honest statement): single-flight is enforced
#: **per process, per database path** — one owned worker thread per sidecar
#: file, with the slot registry holding no event-loop references (a closed
#: loop can never be retained through a slot). Across *processes* the
#: boundary is the store's ``BEGIN IMMEDIATE`` + 30s SQLite busy timeout
#: plus the identity-keyed idempotent graph projection: a second process may
#: run concurrently but a duplicate apply reuses the terminal node instead of
#: creating a second one. This is NOT a global single-flight claim.
_DRAIN_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="nexus-provenance-drain")
#: One pass = one ``reconcile_queue_provenance`` call (batch limit 100).
_PROVENANCE_DRAIN_MAX_PASSES = 20
#: Wall budget checked BETWEEN passes with ``time.monotonic()`` — a
#: scheduling budget for the drain loop, never a hard upper bound on one
#: blocking pass (a single pass is bounded by the store's 30s SQLite busy
#: timeout). Worst case ≈ MAX_PASSES × (pass + busy); do not quote this as a
#: guaranteed 5-second completion.
_PROVENANCE_DRAIN_TIME_BUDGET_S = 5.0
#: Caller-side wait for its own worker before returning honest partial stats
#: (the worker keeps running under slot ownership either way).
_PROVENANCE_DRAIN_CALLER_TIMEOUT_S = _PROVENANCE_DRAIN_TIME_BUDGET_S + 10.0
#: Bounded join applied when a caller is cancelled or a previous worker must
#: be accounted for. Exceeding it never starts a second worker: the slot
#: keeps refusing until the owned worker actually finishes.
_PROVENANCE_DRAIN_JOIN_TIMEOUT_S = 10.0
#: Owned-rearm backoff (never a hard stop): base doubles per stalled round
#: up to the cap; any progress resets to base. One owned task per database;
#: no fan-out; refused outright while no lifespan is active (shutdown).
_PROVENANCE_REARM_BASE_INTERVAL_S = 2.0
_PROVENANCE_REARM_MAX_INTERVAL_S = 60.0
#: Guards ``_rearm_tasks`` and ``_lifespans_active`` (E02/E05): schedulers
#: may run on different loops/threads. Tasks are always CREATED on the
#: caller's running loop (asyncio loop-ownership rules, E06) while the
#: registry mutations happen under this lock; it is never nested inside
#: ``_drain_registry_lock`` (single-level ordering, D18).
_rearm_registry_lock = threading.Lock()
_rearm_tasks: dict[str, asyncio.Task[None]] = {}
_lifespans_active = 0


class _ProvenanceDrainSlot:
    """Per-database single-flight state.

    Deliberately holds only the ``concurrent.futures`` worker handle (which
    references no event loop) and a counter — so a slot can never keep a
    closed loop alive through a value-to-key back-reference.
    """

    __slots__ = ("db_key", "worker", "join_waiters")

    def __init__(self, db_key: str) -> None:
        self.db_key = db_key
        self.worker: ConcurrentFuture[dict[str, object]] | None = None
        self.join_waiters = 0


_drain_slots: dict[str, _ProvenanceDrainSlot] = {}
#: Guards the slot REGISTRY and every ``slot.worker`` / ``join_waiters``
#: transition. Different event loops run in different OS threads, so the
#: start critical section (check -> submit -> publish) must be atomic across
#: threads, not merely free of ``await``. The lock is held only for these
#: bounded registry operations — never across a join, an await, a database
#: or filesystem call (linearization points are documented at each use).
#: Lock ordering: this registry lock may be taken before the executor's
#: internal lock (inside ``submit``); the reverse order never occurs here.
_drain_registry_lock = threading.Lock()
_DRAIN_SLOT_PURGE_AT = 256


def _drain_slot_key(db_path: Path) -> str:
    # ``resolve()`` folds symlinks/relative segments so every supported
    # alias of one database file maps to one slot (D19).
    return str(Path(db_path).resolve())


def _get_drain_slot(db_path: Path) -> _ProvenanceDrainSlot:
    """Return (creating as needed) the slot for this database path.

    Registry lookup and creation are atomic (D01). The registry is
    opportunistically purged once oversized under the same lock (D12/D14):
    finished slots carry only tiny state, no entry can retain an event loop
    (D13), and an active (unfinished) worker's slot is never retired.
    """
    with _drain_registry_lock:
        if len(_drain_slots) > _DRAIN_SLOT_PURGE_AT:
            for stale_key in [
                key
                for key, slot in _drain_slots.items()
                if slot.worker is None or slot.worker.done()
            ]:
                del _drain_slots[stale_key]
        key = _drain_slot_key(db_path)
        slot = _drain_slots.get(key)
        if slot is None:
            slot = _ProvenanceDrainSlot(key)
            _drain_slots[key] = slot
        return slot


def _sanitize_drain_errors(errors: tuple[str, ...]) -> list[str]:
    """Keep ``outbox_id`` + exception class only — never payload-bearing text."""
    sanitized: list[str] = []
    for err in errors[:5]:
        head = err.split(":", 2)
        sanitized.append(":".join(head[:2]) if len(head) >= 2 else err[:80])
    return sanitized


def _pending_outbox_count(db_path: Path) -> int | None:
    """Read-only PENDING count for drain honesty; ``None`` if unreadable."""
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM provenance_outbox WHERE status = 'PENDING'"
        ).fetchone()
        return int(row[0]) if row else 0
    except sqlite3.Error:  # noqa: BLE001 - honesty: unknown, never faked as 0
        return None
    finally:
        conn.close()


def _sync_drain_passes(db_path: Path, trigger: str) -> dict[str, object]:
    """Multi-pass drain executed entirely inside one owned worker thread.

    Runs to its own monotonic budget so an event-loop caller is never blocked
    by the pass loop itself; ``OutboxReconcileReport.failed`` is inspected
    directly, not only raised exceptions. Empty or non-progressing batches
    stop the loop (no hot spin); everything else is left honestly ``PENDING``
    for the owned rearm chain. Never raises: a worker failure is reported as
    structured stats so the single-flight handle always completes cleanly.
    """
    from nexus_ai_agent.provenance import reconcile_queue_provenance

    started = time.monotonic()
    passes = 0
    scanned = 0
    applied = 0
    already_applied = 0
    failed = 0
    errors: list[str] = []
    try:
        for pass_no in range(1, _PROVENANCE_DRAIN_MAX_PASSES + 1):
            report = reconcile_queue_provenance(db_path)
            passes = pass_no
            scanned += report.scanned
            applied += report.applied
            already_applied += report.already_applied
            failed += report.failed
            if report.failed:
                errors = _sanitize_drain_errors(report.errors)
                logger.warning(
                    "provenance_drain_failed_events",
                    trigger=trigger,
                    pass_number=pass_no,
                    failed=report.failed,
                    errors=errors,
                )
            progressed = report.applied + report.already_applied
            if report.scanned == 0 or progressed == 0:
                # Empty backlog, or nothing selectable progressed (poison
                # heads) — stop instead of re-running the same batch.
                break
            if time.monotonic() - started > _PROVENANCE_DRAIN_TIME_BUDGET_S:
                break
        stats: dict[str, object] = {
            "passes": passes,
            "scanned": scanned,
            "applied": applied,
            "already_applied": already_applied,
            "failed": failed,
            "errors": errors,
            "pending_remaining": _pending_outbox_count(db_path),
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }
    except Exception as exc:  # noqa: BLE001 - worker must always complete
        stats = {
            "passes": passes,
            "scanned": scanned,
            "applied": applied,
            "already_applied": already_applied,
            "failed": failed,
            "errors": [f"worker:{type(exc).__name__}"],
            # Honest count even on the failure path: without it an outage
            # could never schedule the recovery re-arm (counterexample 5).
            "pending_remaining": _pending_outbox_count(db_path),
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }
        logger.warning("provenance_drain_worker_failed", trigger=trigger, exc_info=exc)
    return stats


async def _await_worker(worker: ConcurrentFuture[Any], *, timeout: float) -> bool:
    """Await an owned worker without blocking the event loop.

    Returns ``True`` when the worker finished within ``timeout``. Cancelling
    the awaiting task never cancels the underlying worker: the bridge future
    is shielded and a completion callback always retrieves any late
    exception, so nothing becomes unobserved.
    """
    if worker.done():
        return True
    bridged = asyncio.wrap_future(worker)

    def _consume(done: asyncio.Future[object]) -> None:
        if not done.cancelled():
            done.exception()

    bridged.add_done_callback(_consume)
    try:
        await asyncio.wait_for(asyncio.shield(bridged), timeout=timeout)
    except asyncio.TimeoutError:
        return False
    return True


async def _drain_provenance(
    db_path: Path,
    *,
    trigger: str,
    rearm_depth: int = 0,
) -> dict[str, object]:
    """Single-flight, bounded, multi-pass drain of the queue-owned outbox.

    Ownership invariant: for every (process, database path),
    ``active_drain_workers <= 1`` — across threads AND event loops. Linearization
    points, all under ``_drain_registry_lock``:

    * **acquire** — the ``slot.worker = worker`` assignment after a
      successful ``submit`` (the check/submit/publish sequence is one
      critical section, so simultaneous first entries from distinct loops
      cannot both publish);
    * **publish** — same assignment; a worker that already finished is still
      a valid published handle (``done()`` is polled, never awaited via
      callbacks, so completion-before-publication is harmless — D05);
    * **join** — callers await the published handle *outside* the lock
      (never while holding it — D17); waiter counters change only under
      the lock (D06);
    * **release** — ownership ends when a later start section observes
      ``previous.done()`` and replaces the handle; cancellation and join
      timeouts never clear a still-running handle (D07/D08), so no stale
      completion callback can remove or overwrite a newer worker
      (D09/D10/D11 — there are no slot-mutating callbacks at all);
    * **retire** — registry purge removes only ``done`` slots, under the
      same lock (D12), keeping registry growth bounded (D14).

    An executor ``RuntimeError`` (shut-down) fails the start section
    without publishing anything — no reservation to roll back (D04).
    Callers that are cancelled join their worker (bounded) before
    propagating; a spent join budget refuses rather than double-running.
    Domain: per process, per database path — never a cross-process claim
    (D20; cross-process safety is the store's ``BEGIN IMMEDIATE`` +
    idempotent projection).
    """
    slot = _get_drain_slot(db_path)
    while True:
        submit_error: str | None = None
        with _drain_registry_lock:
            previous = slot.worker
            if previous is None or previous.done():
                try:
                    # Bounded queue insertion only — no DB/FS I/O under the
                    # lock (D16/D17); lock order: registry -> executor.
                    worker = _DRAIN_EXECUTOR.submit(_sync_drain_passes, Path(db_path), trigger)
                except RuntimeError as exc:  # executor unavailable (D04)
                    submit_error = f"{type(exc).__name__}"
                else:
                    slot.worker = worker  # linearization: acquire+publish
                    break
            else:
                slot.join_waiters += 1  # thread-safe accounting (D06)
        if submit_error is not None:
            refused_stats: dict[str, object] = {
                "trigger": trigger,
                "rearm_depth": rearm_depth,
                "refused": "executor_unavailable",
                "passes": 0,
                "scanned": 0,
                "applied": 0,
                "already_applied": 0,
                "failed": 0,
                "errors": [f"executor:{submit_error}"],
                "pending_remaining": _pending_outbox_count(db_path),
                "elapsed_ms": 0,
            }
            logger.warning(
                "provenance_drain_executor_unavailable",
                trigger=trigger,
                db=slot.db_key,
                error=submit_error,
            )
            _schedule_provenance_progress(db_path, refused_stats)
            return refused_stats
        # Join path — OUTSIDE the registry lock (D17).
        assert previous is not None  # narrowed: else-branch read a live handle
        try:
            finished = await _await_worker(previous, timeout=_PROVENANCE_DRAIN_JOIN_TIMEOUT_S)
        finally:
            with _drain_registry_lock:
                slot.join_waiters -= 1
        if not finished:
            stats: dict[str, object] = {
                "trigger": trigger,
                "rearm_depth": rearm_depth,
                "refused": "previous_sync_drain_still_in_flight",
                "passes": 0,
                "scanned": 0,
                "applied": 0,
                "already_applied": 0,
                "failed": 0,
                "errors": [],
                "pending_remaining": _pending_outbox_count(db_path),
                "elapsed_ms": 0,
            }
            logger.warning(
                "provenance_drain_refused_in_flight",
                trigger=trigger,
                db=slot.db_key,
                join_timeout_s=_PROVENANCE_DRAIN_JOIN_TIMEOUT_S,
            )
            _schedule_provenance_progress(db_path, stats)
            return stats
    # We own ``worker`` now: account for it under cancellation and timeout.
    try:
        finished = await _await_worker(worker, timeout=_PROVENANCE_DRAIN_CALLER_TIMEOUT_S)
    except asyncio.CancelledError:
        # Shutdown/cancellation does not abandon the sync work: join it
        # (bounded) so its effects are observed before the caller disappears.
        # Even if this join is itself interrupted, the slot keeps the worker
        # as the single-flight boundary — no second worker can start.
        joined = await _await_worker(worker, timeout=_PROVENANCE_DRAIN_JOIN_TIMEOUT_S)
        if not joined:
            logger.warning(
                "provenance_drain_cancel_join_timeout",
                trigger=trigger,
                db=slot.db_key,
            )
        raise
    if not finished:
        logger.warning(
            "provenance_drain_caller_timeout",
            trigger=trigger,
            db=slot.db_key,
            note="worker continues under slot ownership; stats partial",
        )
        partial: dict[str, object] = {
            "trigger": trigger,
            "rearm_depth": rearm_depth,
            "caller_timeout": True,
            "passes": 0,
            "scanned": 0,
            "applied": 0,
            "already_applied": 0,
            "failed": 0,
            "errors": [],
            "pending_remaining": _pending_outbox_count(db_path),
            "elapsed_ms": 0,
        }
        _schedule_provenance_progress(db_path, partial)
        return partial
    try:
        stats = dict(worker.result())
    except Exception as exc:  # noqa: BLE001 - _sync never raises; belt+braces
        stats = {
            "trigger": trigger,
            "rearm_depth": rearm_depth,
            "errors": [f"worker:{type(exc).__name__}"],
            "pending_remaining": _pending_outbox_count(db_path),
            "elapsed_ms": 0,
        }
        logger.warning("provenance_drain_worker_failed", trigger=trigger, exc_info=exc)
    stats["trigger"] = trigger
    stats["rearm_depth"] = rearm_depth
    logger.info("provenance_drain", **stats)
    # Every drain that returns with backlog owns (or joins) the re-arm chain:
    # callers need not remember to schedule, and scheduling is idempotent
    # (one owned task per database, refused while no lifespan is active).
    _schedule_provenance_progress(db_path, stats)
    return stats


def _log_rearm_task_done(db_key: str, task: asyncio.Task[None]) -> None:
    # Identity-checked removal (E04): a stale generation's callback can
    # never delete a newer generation's task.
    with _rearm_registry_lock:
        if _rearm_tasks.get(db_key) is task:
            del _rearm_tasks[db_key]
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.warning("provenance_drain_rearm_failed", db=db_key, exc_info=exc)


def _note_lifespan_start() -> None:
    """Mark a lifespan active so drain re-arm scheduling is allowed.

    Counted (not a boolean): one lifespan shutting down can never disable
    recovery still required by another active lifespan (E05).
    """
    global _lifespans_active
    with _rearm_registry_lock:
        _lifespans_active += 1


def _schedule_provenance_progress(db_path: Path, stats: dict[str, object]) -> None:
    """Own exactly one follow-up drain per database while backlog remains.

    Liveness without hot-spin or fan-out: the interval backs off from 2s and
    doubles per *stalled* round up to 60s, resets to base on any progress,
    and never hard-stops — a graph outage that outlasts every earlier round
    still recovers on its own once the dependency returns, even when no new
    job ever arrives. Refused outright while no lifespan is active, so a
    shutdown can never race a fresh schedule.
    """
    pending = stats.get("pending_remaining")
    if not isinstance(pending, int) or pending <= 0:
        return
    db_key = _drain_slot_key(db_path)
    raw_depth = stats.get("rearm_depth", 0)
    depth = raw_depth if isinstance(raw_depth, int) else 0
    progressed = 0
    for field in ("applied", "already_applied"):
        value = stats.get(field, 0)
        if isinstance(value, int):
            progressed += value
    next_depth = 0 if progressed > 0 else depth + 1
    interval = min(
        _PROVENANCE_REARM_BASE_INTERVAL_S * (2 ** min(next_depth, 6)),
        _PROVENANCE_REARM_MAX_INTERVAL_S,
    )

    async def _progress() -> None:
        await asyncio.sleep(interval)
        # Release the owned slot BEFORE scheduling the next round: a task
        # must never refuse to re-arm itself (the chain would die after one
        # round). Any concurrent scheduler that wins the empty slot first is
        # respected — still exactly one owned re-arm per database.
        current = asyncio.current_task()
        with _rearm_registry_lock:
            if _rearm_tasks.get(db_key) is current:
                del _rearm_tasks[db_key]
        progress_stats = await _drain_provenance(
            db_path,
            trigger=f"{stats.get('trigger', 'unknown')}+progress",
            rearm_depth=next_depth,
        )
        _schedule_provenance_progress(db_path, progress_stats)

    with _rearm_registry_lock:
        if _lifespans_active <= 0:
            return  # no active lifespan: never schedule during shutdown (E08)
        existing = _rearm_tasks.get(db_key)
        if existing is not None:
            if not existing.done() and not existing.get_loop().is_closed():
                return  # one owned rearm per database — no fan-out (E01/E03)
            # Stale generation: task finished or its loop closed (E07) —
            # safe to replace; a stale DONE callback can never remove the
            # replacement because every removal checks identity (E04).
            del _rearm_tasks[db_key]
        try:
            # Created on the CALLER's running loop (E06), under the registry
            # lock so two schedulers cannot both publish (E02/E03).
            task = asyncio.get_running_loop().create_task(_progress())
        except RuntimeError as exc:  # no running loop / closed loop (E09)
            logger.warning(
                "provenance_drain_rearm_schedule_failed",
                db=db_key,
                error=f"{type(exc).__name__}",
            )
            return
        _rearm_tasks[db_key] = task

    def _on_rearm_done(done: asyncio.Task[None], *, key: str = db_key) -> None:
        _log_rearm_task_done(key, done)

    task.add_done_callback(_on_rearm_done)


def _cancel_provenance_progress() -> None:
    """Shutdown path: stop scheduling, then cancel and clear owned re-arms.

    The counter drop and registry clear happen under the registry lock, so a
    drain finishing concurrently either sees ``lifespans_active == 0`` and
    refuses to schedule, or its task is already in the collected set —
    shutdown cannot resurrect a stale chain (E08) and cannot lose a
    concurrently-published one. ``cancel()`` runs outside the lock (E06:
    never hold a threading lock across loop operations).
    """
    global _lifespans_active
    with _rearm_registry_lock:
        _lifespans_active = max(0, _lifespans_active - 1)
        tasks = list(_rearm_tasks.values())
        _rearm_tasks.clear()
    for task in tasks:
        task.cancel()


@asynccontextmanager
async def _api_lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Own the durable job queue for the lifetime of this API process.

    Same contract as the bot's ``post_init``/``post_shutdown`` (task-283). The
    queue is the very instance ``get_creative_registry`` hands to the routes,
    so the HTTP surface and recovery share one sidecar and one owner — no
    second queue or registry is built here.

    Startup: exclusive ownership first, and a conflict is fatal. A process that
    cannot prove it is the sole owner must not requeue rows that a live process
    may be executing. Only then ``resume_pending`` runs, so work left unfinished
    by a crashed run is picked up again.

    Shutdown: ``InProcessJobQueue.shutdown`` stops local workers, reopens this
    queue's own attempts and releases the lock last. It is idempotent, and a
    failure there is logged rather than masking the exit path.
    """
    _app.state.lifespan_startup_complete = False
    _note_lifespan_start()
    from nexus_ai_agent.adapters.in_process_job_queue import QueueOwnershipError
    from nexus_ai_agent.api.studio_federation import FederationDiagnosticExecutor

    settings = get_settings()
    diagnostic_executor = FederationDiagnosticExecutor.from_settings(settings)
    _app.state.federation_diagnostic_executor = diagnostic_executor
    queue = None
    queue_owned = False
    try:
        queue = get_creative_registry().queue
        try:
            await queue.acquire_ownership()
            queue_owned = True
        except QueueOwnershipError as exc:
            logger.exception("api_queue_ownership_acquisition_failed")
            raise RuntimeError(
                "queue ownership could not be acquired; refusing to start the API"
            ) from exc

        asset_service = getattr(_app.state, "asset_library_service", None)
        asset_root = getattr(_app.state, "asset_library_root", None)
        asset_db = getattr(_app.state, "asset_library_db_path", None)
        if asset_root is None:
            asset_root = getattr(settings, "asset_library_root", None)
        if asset_db is None:
            asset_db = getattr(settings, "asset_library_db_path", None)
        if asset_service is not None or asset_root is not None or asset_db is not None:
            from nexus_ai_agent.creative.assets.service import reconcile_configured_asset_library

            _app.state.asset_library_startup_report = await reconcile_configured_asset_library(
                service=asset_service, root=asset_root, db_path=asset_db
            )
        try:
            await queue.resume_pending()
        except Exception as exc:  # noqa: BLE001 — mandatory queue recovery
            logger.exception("api_queue_recovery_failed")
            raise RuntimeError("mandatory queue recovery failed") from exc
        # R1 startup drain: replay outbox events committed while this process
        # was down into the durable graph — bounded multi-pass with a wall
        # clock budget (FastAPI startup stays healthy), then an owned
        # backoff re-arm (2s doubling to 60s, no hard stop) when backlog
        # remains. Same contract as the bot's startup
        # reconciliation: an unavailable graph is degraded evidence, never a
        # failed API.
        try:
            startup_stats = await _drain_provenance(queue.db_path, trigger="startup")
            _schedule_provenance_progress(queue.db_path, startup_stats)
        except Exception:  # noqa: BLE001 - evidence plane must not kill the API
            logger.warning("provenance_reconciliation_startup_failed", exc_info=True)
        _app.state.lifespan_startup_complete = True
        yield
    finally:
        _cancel_provenance_progress()
        _app.state.lifespan_startup_complete = False
        try:
            await diagnostic_executor.shutdown()
        except Exception:  # noqa: BLE001 — shutdown must not mask the exit path
            logger.exception("api_federation_diagnostic_shutdown_failed")
        try:
            from nexus_ai_agent.api.download_verification import (
                shutdown_download_verification,
            )

            report = await asyncio.to_thread(shutdown_download_verification)
            if report is not None and not report.all_workers_finished:
                logger.error(
                    "api_download_verification_shutdown_grace_expired "
                    "workers_still_running=%d; Python threads were not terminated",
                    report.unfinished,
                )
        except Exception:  # noqa: BLE001 — shutdown must not mask the exit path
            logger.exception("api_download_verification_shutdown_failed")
        if queue_owned and queue is not None:
            try:
                await queue.shutdown()
            except Exception:  # noqa: BLE001 — shutdown must not mask the exit path
                logger.exception("api_queue_shutdown_failed")
        if getattr(_app.state, "federation_diagnostic_executor", None) is diagnostic_executor:
            del _app.state.federation_diagnostic_executor


app = FastAPI(title="NEXUS AI Dashboard", lifespan=_api_lifespan)


def parse_cors_origins(raw: str) -> list[str]:
    """Parse the comma-separated ``NEXUS_API_CORS_ORIGINS`` allowlist."""
    return [origin.strip() for origin in (raw or "").split(",") if origin.strip()]


# CORS is an explicit allowlist (NEXUS_API_CORS_ORIGINS, comma-separated).
# Default is empty → no cross-origin browser access at all; the served
# dashboard is same-origin and needs none. The previous default
# (allow_origins=["*"] + allow_credentials=True) reflected *any* origin —
# effectively disabling the browser same-origin policy for this API.
_cors_origins = parse_cors_origins(get_settings().api_cors_origins)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=bool(_cors_origins),
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-NEXUS-Signature", "X-NEXUS-Timestamp"],
)

#: Signature freshness window for HMAC-authenticated mutating endpoints.
_HMAC_MAX_AGE_SECONDS = 300.0
_HMAC_TIMESTAMP_HEADER = "X-NEXUS-Timestamp"
_HMAC_SIGNATURE_HEADER = "X-NEXUS-Signature"

#: Resource cap for legacy upload bodies (task-165, ADR 0006). Enforced
#: while streaming the multipart body to temp storage; an oversized upload
#: is rejected with 413 before any job row exists and the partial file is
#: unlinked. Legacy route only — the canonical surface caps media by
#: duration (bot/creative_surface.py, 30 s) at validation time.
_MAX_UPLOAD_BYTES = 500 * 1024 * 1024  # 500 MiB


async def require_hmac_signature(request: Request) -> None:
    """HMAC-SHA256 request signing for state-changing dashboard endpoints.

    **Fail-closed**: without a configured ``NEXUS_API_HMAC_KEY`` the
    endpoint is disabled outright and answers ``503 Security configuration
    incomplete``. With a key, the request must carry ``X-NEXUS-Timestamp``
    (unix seconds) and
    ``X-NEXUS-Signature: hex(HMAC-SHA256(key, "{timestamp}:{raw_body}"))``;
    the timestamp must be within ±300 s and the comparison is constant-time.
    """
    key = get_settings().api_hmac_key
    if not key:
        raise HTTPException(status_code=503, detail="Security configuration incomplete")

    timestamp = request.headers.get(_HMAC_TIMESTAMP_HEADER)
    signature = request.headers.get(_HMAC_SIGNATURE_HEADER)
    if not timestamp or not signature:
        raise HTTPException(status_code=401, detail="missing signature headers")
    try:
        age = abs(time.time() - float(timestamp))
    except ValueError:
        raise HTTPException(status_code=401, detail="invalid signature timestamp") from None
    if age > _HMAC_MAX_AGE_SECONDS:
        raise HTTPException(status_code=401, detail="stale signature timestamp")

    body = await request.body()
    message = f"{timestamp}:".encode() + body
    expected = hmac_mod.new(key.encode(), message, "sha256").hexdigest()
    if not hmac_mod.compare_digest(signature.strip().lower(), expected):
        raise HTTPException(status_code=401, detail="invalid signature")


app.include_router(dashboard_router)
app.include_router(studio_router)
app.include_router(studio_ibpc_router)
app.include_router(studio_real_media_slice_router)
# Wave 6: the PUBG-style appearance marketplace is a live authenticated Studio
# surface. It is mounted behind the same bearer/session gate as the rest of
# the Studio API (require_studio_caller: 503 unconfigured / 401 unauthenticated
# before any validation); the NEF bridge exposes the federated readiness check
# for the marketplace's two dependency lanes.
app.include_router(playground_marketplace_router)
app.include_router(marketplace_nef_bridge_router)
# Wave 4 (PR #328): the Studio PWA shell + session routes are installed as
# an additive surface over the existing verified read API. The shell is an
# allow-list of literal paths; no route can reach the filesystem.
install_studio_web(app)
install_studio_surface(app)
# Wave 7: the production-DR surface (fenced lease / AEAD CAS restore drills,
# the 20-op portrait/scene catalog runtime, the scientific kernel portfolio
# and the PWA offline/206 conformance scenarios). The router itself imports
# only the Studio gate at module scope; every heavy package is imported
# inside its route function (AST-guarded by the architecture test suite).
install_production_dr_routes(app)


@app.get("/", response_class=HTMLResponse)
async def root() -> str:
    return """
    <!DOCTYPE html>
    <html lang="fa" dir="rtl">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>NEXUS AI Dashboard</title>
        <script src="https://cdn.tailwindcss.com"></script>
        <style>
            @import url('https://fonts.googleapis.com/css2?family=Vazirmatn:wght@100;400;700&display=swap');
            body {
                font-family: 'Vazirmatn', sans-serif;
                background-color: #0f172a;
                color: #f8fafc;
            }
        </style>
    </head>
    <body class="p-8">
        <div class="max-w-4xl mx-auto">
            <header class="mb-12 text-center">
                <h1 class="text-4xl font-bold text-blue-400 mb-2">NEXUS AI Dashboard</h1>
                <p class="text-slate-400">پنل مدیریت هوشمند نسخه v3.2.0</p>
            </header>
            
            <div class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-6 mb-12">
                <div class="bg-slate-800 p-6 rounded-xl border border-slate-700">
                    <p class="text-slate-400 text-sm mb-1">کل کاربران</p>
                    <h2 id="total_users" class="text-3xl font-bold">-</h2>
                </div>
                <div class="bg-slate-800 p-6 rounded-xl border border-slate-700">
                    <p class="text-slate-400 text-sm mb-1">کل چت‌ها</p>
                    <h2 id="total_chats" class="text-3xl font-bold">-</h2>
                </div>
                <div class="bg-slate-800 p-6 rounded-xl border border-slate-700">
                    <p class="text-slate-400 text-sm mb-1">فایل‌های ابری</p>
                    <h2 id="total_files" class="text-3xl font-bold">-</h2>
                </div>
                <div class="bg-slate-800 p-6 rounded-xl border border-slate-700">
                    <p class="text-slate-400 text-sm mb-1">Agentهای فعال</p>
                    <h2 id="active_agents" class="text-3xl font-bold">-</h2>
                </div>
            </div>

            <div class="bg-slate-800 rounded-xl border border-slate-700 overflow-hidden">
                <div class="p-6 border-b border-slate-700">
                    <h3 class="text-xl font-bold">آخرین کاربران پیوسته</h3>
                </div>
                <div id="recent_users" class="p-6">
                    <p class="text-slate-400">در حال بارگذاری...</p>
                </div>
            </div>
        </div>

        <script>
            // The dashboard API is bearer-token gated (NEXUS_DASHBOARD_TOKEN);
            // the token is asked for once per tab and kept in sessionStorage.
            const TOKEN_KEY = 'nexus_dashboard_token';
            function dashboardToken(force) {
                let token = sessionStorage.getItem(TOKEN_KEY);
                if (!token || force) {
                    const ask = 'توکن داشبورد (NEXUS_DASHBOARD_TOKEN) را وارد کنید:';
                    token = window.prompt(ask) || '';
                    sessionStorage.setItem(TOKEN_KEY, token);
                }
                return token;
            }
            async function apiFetch(path) {
                const authed = (force) => fetch(path, {
                    headers: { 'Authorization': 'Bearer ' + dashboardToken(force) }
                });
                let res = await authed(false);
                if (res.status === 401) { res = await authed(true); }
                if (res.status === 503) {
                    const note = 'داشبورد غیرفعال است: NEXUS_DASHBOARD_TOKEN تنظیم نشده.';
                    document.getElementById('recent_users').innerHTML =
                        '<p class="text-amber-400">' + note + '</p>';
                }
                if (!res.ok) { throw new Error('dashboard API ' + res.status); }
                return res.json();
            }
            async function loadStats() {
                try {
                    const data = await apiFetch('/api/dashboard/stats');
                    document.getElementById('total_users').innerText = data.total_users;
                    document.getElementById('total_chats').innerText = data.total_chats;
                    document.getElementById('total_files').innerText = data.total_files;
                    const activeAgents = data.active_specialized_agents;
                    document.getElementById('active_agents').innerText = activeAgents;
                } catch (e) { console.error(e); }
            }

            async function loadRecentUsers() {
                try {
                    const data = await apiFetch('/api/dashboard/recent_users');
                    const container = document.getElementById('recent_users');
                    if (data.length === 0) {
                        container.innerHTML = '<p class="text-slate-400">هیچ کاربری یافت نشد.</p>';
                        return;
                    }
                    let html = '<ul class="divide-y divide-slate-700">';
                    // PII-free payload (P0-5): surrogate id + join time only.
                    // `joined_at` is published with an explicit UTC offset by
                    // `api/dashboard.py`; `new Date()` reads an ISO string
                    // *without* an offset as local time, which shifted every
                    // join time by the viewer's UTC offset. Normalise here so
                    // an older/foreign payload stays correct too.
                    const utcStamp = v =>
                        /(?:Z|[+-]\\d{2}:?\\d{2})$/.test(v) ? v : v + 'Z';
                    data.forEach(u => {
                        const joined = u.joined_at
                            ? new Date(utcStamp(u.joined_at)).toLocaleString('fa-IR') : '—';
                        html += `
                            <li class="py-3 flex justify-between items-center">
                                <div>
                                    <span class="font-bold text-blue-300">کاربر #${u.id}</span>
                                    <span class="text-slate-500 text-sm ml-2">
                                        عضویت: ${joined}
                                    </span>
                                </div>
                                <span class="bg-slate-700 px-2 py-1 rounded text-xs text-slate-300">
                                    User #${u.id}
                                </span>
                            </li>
                        `;
                    });
                    html += '</ul>';
                    container.innerHTML = html;
                } catch (e) { console.error(e); }
            }

            loadStats();
            loadRecentUsers();
            setInterval(loadStats, 30000);
        </script>
    </body>
    </html>
    """


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    """Liveness probe for webhook/scale-to-zero platforms (v3.8.0).

    Deliberately touches no database and no engine: a 200 here means only
    "the process is up and accepting requests", which is exactly what the
    platform health gate should ask before routing traffic.
    """
    return {"status": "ok"}


def _log_sanitized_readiness_exception(event: str, exc: BaseException) -> None:
    """Log useful readiness diagnostics without retaining a DSN password."""
    from nexus_ai_agent.maintenance.redact import redact_text

    logger.error(
        event,
        exception_type=type(exc).__name__,
        detail=redact_text(str(exc))[:200],
    )


async def _database_readiness(timeout: float = 2.5) -> tuple[bool, str]:
    """Probe DB connectivity WITHOUT schema creation (a probe never mutates).

    Uses a short-lived disposable connection, not the app's engine/pool
    lifecycle (opening the engine would schema-create on first touch).
    """
    from sqlalchemy import text

    from nexus_ai_agent.maintenance.redact import redact_text
    from nexus_ai_agent.storage.db import (
        BackendPolicyError,
        enforce_postgres_policy,
        postgres_required,
        to_asyncpg_url,
    )

    try:
        db_url = enforce_postgres_policy()
    except BackendPolicyError as exc:
        _log_sanitized_readiness_exception("readiness_database_policy_failed", exc)
        # PostgreSQL is required but unconfigured: report the *intended*
        # backend so a broken production deployment is never presented as a
        # healthy SQLite one.
        return False, f"postgresql (required): {exc}"[:200]
    except ValueError as exc:
        _log_sanitized_readiness_exception("readiness_database_configuration_failed", exc)
        # F-008: a malformed URL (unsupported scheme, missing host, empty value
        # the policy did not catch) raised a bare ``ValueError`` out of the
        # endpoint, which FastAPI turned into an HTTP 500 — a crash page for a
        # readiness probe. It is a *not ready* condition, not a server fault, so
        # it must be a structured 503. The message is sanitised because a URL
        # parser error can quote the credential-bearing URL back.
        return False, f"postgresql (invalid configuration): {redact_text(str(exc))}"[:200]

    async def _probe() -> tuple[bool, str]:
        if db_url is not None:
            from sqlalchemy.ext.asyncio import create_async_engine

            from nexus_ai_agent.storage.db import resolve_asyncpg_connect_args

            # F-001/F-008: the same resolver the application engine uses — a
            # Neon URL (``?sslmode=require``) must not fail here with
            # "unexpected keyword argument 'sslmode'", and a parameter asyncpg
            # cannot honour must surface as a structured 503, not a 500.
            async_url, connect_args = resolve_asyncpg_connect_args(to_asyncpg_url(db_url))
            engine = create_async_engine(async_url, connect_args=connect_args)
            try:
                async with engine.connect() as conn:
                    await conn.execute(text("SELECT 1"))
            finally:
                await engine.dispose()
            return True, "postgresql"
        if postgres_required():
            # Unreachable after enforce_postgres_policy, kept as a belt-and-
            # braces guard so a future refactor cannot report SQLite here.
            return False, "postgresql (required) but NEXUS_DATABASE_URL is empty"
        db_path = Path(get_settings().db_path).expanduser()
        if not db_path.is_file():
            return False, f"sqlite database file missing: {db_path}"

        def _sqlite_probe() -> None:
            # Two-stage, both cheap and bounded:
            # 1) the main file MUST carry the SQLite header. With an intact
            #    WAL, SQLite can answer queries even when the main file is
            #    garbage (page 1 replays from the wal) — so "SELECT works"
            #    alone can mask a catastrophically corrupt main file, exactly
            #    the disaster readiness must surface.
            # 2) then prove structural usability (schema page is readable;
            #    a plain SELECT 1 never touches on-disk bytes).
            header = db_path.open("rb").read(16)
            if header != b"SQLite format 3\x00":
                raise RuntimeError(
                    "sqlite database file header is not a SQLite image "
                    "(corruption?) — run the restore drill; the WAL, if any, "
                    "may still be intact for manual salvage"
                )
            with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as conn:
                conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchall()

        await asyncio.to_thread(_sqlite_probe)
        return True, "sqlite"

    try:
        return await asyncio.wait_for(_probe(), timeout=timeout)
    except Exception as exc:
        _log_sanitized_readiness_exception("readiness_database_probe_failed", exc)
        # F-001 #10: connection failures must produce *sanitised* diagnostics.
        # The ValueError branch above redacts because a URL parser error can
        # quote the credential-bearing URL back; a driver error can do the same
        # (asyncpg reports an invalid DSN verbatim). Redact here too so no
        # failure path can echo a password into /readyz.
        return False, f"{type(exc).__name__}: {redact_text(str(exc))}"[:200]


@app.get("/readyz", response_class=PlainTextResponse)
async def readyz() -> PlainTextResponse:
    """Return only a fixed readiness reason; never echo diagnostic details."""
    try:
        db_ok, _db_detail = await _database_readiness()
    except Exception as exc:
        _log_sanitized_readiness_exception("readiness_database_probe_failed", exc)
        db_ok = False

    application = getattr(app.state, "webhook_application", None) or getattr(
        app.state, "runtime_application", None
    )
    bot_data = getattr(application, "bot_data", {})
    startup = bot_data.get("startup_status", {}) if isinstance(bot_data, dict) else {}
    startup_state = startup.get("state") if isinstance(startup, dict) else None
    startup_ok = bool(getattr(app.state, "lifespan_startup_complete", False))
    if application is not None:
        startup_ok = startup_ok and startup_state == "ready"
    startup_detail = startup.get("detail") if isinstance(startup, dict) else None
    if not startup_ok and startup_detail:
        _log_sanitized_readiness_exception(
            "readiness_application_startup_failed", RuntimeError(str(startup_detail))
        )

    if db_ok and startup_ok:
        return PlainTextResponse("ok", status_code=200)
    if not db_ok and not startup_ok:
        reason = "NOT_READY"
    elif not db_ok:
        reason = "DATABASE_UNAVAILABLE"
    else:
        reason = "STARTUP_NOT_COMPLETE"
    return PlainTextResponse(reason, status_code=503)


async def _save_upload_to_temp(upload: StarletteUploadFile) -> str:
    settings = get_settings()
    temp_dir = Path(settings.creative_temp_dir)
    temp_dir.mkdir(parents=True, exist_ok=True)
    suffix = Path(upload.filename or "upload.bin").suffix or ".bin"
    fd, temp_path = tempfile.mkstemp(prefix="creative-upload-", suffix=suffix, dir=temp_dir)
    os.close(fd)
    written = 0
    try:
        with Path(temp_path).open("wb") as handle:
            while True:
                chunk = await upload.read(1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > _MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"upload exceeds the {_MAX_UPLOAD_BYTES}-byte limit",
                    )
                handle.write(chunk)
    except Exception:
        # A rejected (or failed) upload never leaves a partial file behind.
        Path(temp_path).unlink(missing_ok=True)
        raise
    await upload.close()
    return temp_path


async def _download_video_to_temp(video_url: str) -> str:
    """Download a user-supplied video URL to a temp file (SSRF-hardened).

    Defence in depth (the URL is attacker-controlled input on a
    deprecated-but-live route):

    1. ``validate_url`` fail-fast *before* any temp file is created —
       https-only and every resolved address must be public (blocks
       loopback, RFC1918, cloud metadata, IPv6 loopback, IPv4-mapped
       forms and ``user@host`` tricks).
    2. The fetch itself runs through :class:`SafeAsyncTransport`, whose
       httpcore backend re-resolves and re-checks the address at every
       TCP connection — including every redirect hop — and pins the
       connection to the validated IP (closes the DNS-rebinding TOCTOU
       that a preflight-only check would leave open).
    3. Downloads are capped at 512 MiB using both Content-Length preflight
       and a running byte count, so missing or false lengths remain bounded.
    """
    # Sync DNS resolution: keep it off the event loop.
    await asyncio.to_thread(validate_url, video_url)

    settings = get_settings()
    temp_dir = Path(settings.creative_temp_dir)
    temp_dir.mkdir(parents=True, exist_ok=True)
    suffix = Path(urlparse(video_url).path).suffix or ".mp4"
    fd, temp_path = tempfile.mkstemp(prefix="creative-url-", suffix=suffix, dir=temp_dir)
    os.close(fd)

    async def _stream_download() -> None:
        max_download_bytes = 512 * 1024 * 1024
        async with httpx.AsyncClient(
            timeout=60.0, transport=SafeAsyncTransport(), follow_redirects=True
        ) as client:
            async with client.stream("GET", video_url) as response:
                response.raise_for_status()
                content_length = response.headers.get("content-length")
                if content_length is not None:
                    try:
                        declared_length = int(content_length)
                    except ValueError as exc:
                        raise HTTPException(
                            status_code=502, detail="Invalid video Content-Length"
                        ) from exc
                    if declared_length < 0:
                        raise HTTPException(status_code=502, detail="Invalid video Content-Length")
                    if declared_length > max_download_bytes:
                        raise HTTPException(
                            status_code=413, detail="Video download exceeds the 512 MiB limit"
                        )
                downloaded_bytes = 0
                with Path(temp_path).open("wb") as handle:
                    async for chunk in response.aiter_bytes():
                        downloaded_bytes += len(chunk)
                        if downloaded_bytes > max_download_bytes:
                            raise HTTPException(
                                status_code=413, detail="Video download exceeds the 512 MiB limit"
                            )
                        handle.write(chunk)

    try:
        await asyncio.wait_for(_stream_download(), timeout=300.0)
    except BaseException:
        # Failures, timeouts, and task cancellation must not leave partial files.
        Path(temp_path).unlink(missing_ok=True)
        raise
    return temp_path


# Legacy lane (ADR 0006): the canonical media path is the Telegram creative
# surface → durable job queue → packs registry → render lane. These two
# routes are frozen (tests/architecture/test_legacy_creative_boundary.py) and
# fail-closed; removal is sequenced after PR#58's hardening lands.
@app.post("/creative/video-edit", deprecated=True)
async def create_video_edit_job(
    request: Request,
) -> dict[str, str]:
    # Fail-closed HMAC gate runs BEFORE any form parsing so the raw body is
    # read exactly once here (starlette caches it in request._body, and the
    # multipart parser below reuses that cache).
    await require_hmac_signature(request)

    form = await request.form()
    upload = form.get("file")
    # request.form() yields starlette UploadFile instances (fastapi's class
    # only subclasses it), so the isinstance target is the starlette one.
    file = upload if isinstance(upload, StarletteUploadFile) else None
    raw_video_url = form.get("video_url")
    video_url = str(raw_video_url) if isinstance(raw_video_url, str) and raw_video_url else None

    if file is None and not video_url:
        raise HTTPException(status_code=400, detail="Provide either file or video_url")
    if file is not None and video_url:
        raise HTTPException(status_code=400, detail="Provide only one video source")

    source: str
    cleanup_path: str | None = None
    input_data: dict[str, str | None]

    if file is not None:
        cleanup_path = await _save_upload_to_temp(file)
        source = cleanup_path
        input_data = {
            "source_type": "upload",
            "path": cleanup_path,
            "filename": file.filename,
            "content_type": file.content_type,
        }
    else:
        normalized_url = (video_url or "").strip()
        if not normalized_url:
            raise HTTPException(status_code=400, detail="video_url must not be empty")
        # SSRF fail-fast at request time: reject unsafe targets with a 400
        # *before* a job row is created. The background download re-validates
        # at connect time via SafeAsyncTransport (defence in depth).
        try:
            await asyncio.to_thread(validate_url, normalized_url)
        except SSRFBlockError as exc:
            log_api_failure("VIDEO_URL_REJECTED", exc)
            raise HTTPException(status_code=400, detail=safe_detail("VIDEO_URL_REJECTED")) from exc
        source = normalized_url
        input_data = {
            "source_type": "url",
            "video_url": normalized_url,
            "filename": None,
            "content_type": None,
        }

    input_data = {**input_data, "source": source, "cleanup_path": cleanup_path}
    job_id = await get_creative_registry().create_job("video_edit", input_data)
    return {"job_id": job_id, "status": "pending"}


@app.get("/creative/jobs/{job_id}", deprecated=True)
async def get_job_status(job_id: str, request: Request) -> dict[str, object]:
    # Legacy read gate (task-165, ADR 0006): job rows carry local paths and
    # source URLs — the same fail-closed HMAC gate as the POST. A GET signs
    # "{timestamp}:" + empty body, so any caller that can create jobs (it
    # must hold the key) can also read them; unsigned callers cannot.
    await require_hmac_signature(request)
    job = await get_creative_registry().get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


@app.post("/webhook/telegram")
async def telegram_webhook(request: Request) -> JSONResponse:
    """Receive Telegram webhook deliveries (webhook run-mode, v3.8.0).

    The shared secret (``NEXUS_WEBHOOK_SECRET``) is compared constant-time
    against the header Telegram echoes from ``set_webhook(secret_token=...)``.
    Verified payloads are converted into a PTB ``Update`` (via the
    ``WebhookApplicationAdapter`` in ``bot/app.py`` — the sanctioned telegram
    import boundary) and pushed to the application's update queue; actual
    processing happens on the application's own loop.
    """
    from nexus_ai_agent.bot.app import WebhookApplicationAdapter
    from nexus_ai_agent.bot.webhook import TELEGRAM_SECRET_TOKEN_HEADER

    secret = getattr(request.app.state, "webhook_secret", None)
    if secret is None:
        secret = get_settings().webhook_secret or ""
    provided = request.headers.get(TELEGRAM_SECRET_TOKEN_HEADER)
    if not secret or provided is None or not secrets.compare_digest(provided, secret):
        return JSONResponse({"ok": False, "error": "invalid secret"}, status_code=403)

    application = getattr(request.app.state, "webhook_application", None)
    if application is None:
        # run_webhook() always publishes the application before serving;
        # reaching this means a cold-start race or a misconfiguration.
        # 503 makes Telegram retry the delivery instead of dropping it.
        return JSONResponse(
            {"ok": False, "error": "webhook application not ready"}, status_code=503
        )

    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid JSON"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "invalid payload"}, status_code=400)

    adapter = WebhookApplicationAdapter(application)
    try:
        update = adapter.parse_update(payload)
    except Exception:
        return JSONResponse({"ok": False, "error": "unparsable update"}, status_code=400)
    if update is None:
        # Telegram always includes update_id; anything else is malformed.
        return JSONResponse({"ok": False, "error": "missing update_id"}, status_code=400)

    adapter.enqueue(update)
    return JSONResponse({"ok": True}, status_code=200)
