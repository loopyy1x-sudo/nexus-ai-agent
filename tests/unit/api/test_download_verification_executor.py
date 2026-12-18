"""Bounded download-verification lane: admission, cancellation, shutdown, budgets.

The methodology mirrors ``test_studio_federation_execution_lifecycle.py`` for
the established ``FederationDiagnosticExecutor``: deterministic synchronization
(``threading.Event`` / ``threading.Barrier``), never ``sleep``-based timing, and
honest shutdown reporting (a cancelled future is never claimed to have stopped a
running thread).
"""

from __future__ import annotations

import asyncio
import threading

import pytest

from nexus_ai_agent.api.download_verification import (
    DEFAULT_GRACE_SECONDS,
    DEFAULT_MAX_VERIFICATION_CONCURRENCY,
    BoundedVerificationExecutor,
    DownloadRateLimiter,
    DownloadVerificationRuntime,
    RateLimitExceeded,
    VerificationCapacitySaturated,
    VerificationMisconfigured,
    download_verification_config,
)


class _Closable:
    """A stand-in for AuthorizedDownload's close-once descriptor ownership."""

    def __init__(self) -> None:
        self.closed = 0

    def close(self) -> None:
        self.closed += 1


def test_config_bounds_are_validated_fail_closed() -> None:
    assert download_verification_config({}).max_concurrency == DEFAULT_MAX_VERIFICATION_CONCURRENCY
    assert download_verification_config({}).grace_seconds == DEFAULT_GRACE_SECONDS
    for env in (
        {"NEXUS_DOWNLOAD_VERIFY_MAX_CONCURRENCY": "0"},
        {"NEXUS_DOWNLOAD_VERIFY_MAX_CONCURRENCY": "33"},
        {"NEXUS_DOWNLOAD_VERIFY_MAX_CONCURRENCY": "many"},
        {"NEXUS_DOWNLOAD_VERIFY_GRACE_SECONDS": "-1"},
        {"NEXUS_DOWNLOAD_VERIFY_GRACE_SECONDS": "61"},
        {"NEXUS_DOWNLOAD_VERIFY_MAX_BYTES": "0"},
        {"NEXUS_DOWNLOAD_VERIFY_MAX_BYTES": "huge"},
        {"NEXUS_DOWNLOAD_RATE_ACTOR_CAPACITY": "0"},
        {"NEXUS_DOWNLOAD_RATE_PROJECT_PER_MINUTE": "nan-ish"},
    ):
        with pytest.raises(VerificationMisconfigured):
            download_verification_config(env)
    with pytest.raises(VerificationMisconfigured):
        BoundedVerificationExecutor(0)
    with pytest.raises(VerificationMisconfigured):
        BoundedVerificationExecutor(4, grace_seconds=61.0)
    with pytest.raises(VerificationMisconfigured):
        DownloadRateLimiter(
            per_actor_capacity=10,
            per_actor_refill_per_minute=10,
            per_project_capacity=10,
            per_project_refill_per_minute=0,
        )


def test_admission_is_fail_fast_with_no_pending_backlog() -> None:
    """Full capacity refuses immediately; nothing queues behind the workers."""
    executor = BoundedVerificationExecutor(2, grace_seconds=1)
    both_started = threading.Event()
    release = threading.Event()
    count_lock = threading.Lock()
    started_count = 0

    def blocked() -> str:
        nonlocal started_count
        with count_lock:
            started_count += 1
            if started_count == 2:
                both_started.set()
        release.wait()
        return "done"

    async def scenario() -> None:
        first = asyncio.ensure_future(executor.run(blocked))
        second = asyncio.ensure_future(executor.run(blocked))
        while not both_started.is_set():
            await asyncio.sleep(0)
        # The third request must be refused while both permits are owned —
        # immediately, with no queue: the refusal happens before any worker
        # frees capacity.
        with pytest.raises(VerificationCapacitySaturated):
            await executor.run(lambda: "never")
        release.set()
        assert await first == "done"
        assert await second == "done"
        # A permit is free again: admission works.
        assert await executor.run(lambda: "after") == "after"

    try:
        asyncio.run(scenario())
    finally:
        release.set()
        executor.shutdown(1.0)


def test_cancelled_request_keeps_the_permit_until_the_worker_finishes() -> None:
    executor = BoundedVerificationExecutor(1, grace_seconds=1)
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def work() -> str:
        started.set()
        release.wait()
        finished.set()
        return "late"

    async def scenario() -> None:
        task = asyncio.ensure_future(executor.run(work))
        while not started.is_set():
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # The worker still owns the permit: the lane is still full.
        with pytest.raises(VerificationCapacitySaturated):
            await executor.run(lambda: "nope")
        release.set()
        while not finished.is_set():
            await asyncio.sleep(0)
        # Worker completion — not the cancellation — freed the capacity.
        assert await executor.run(lambda: "now") == "now"

    try:
        asyncio.run(scenario())
    finally:
        release.set()
        executor.shutdown(1.0)


def test_abandoned_result_is_closed_exactly_once() -> None:
    """A descriptor delivered after its request vanished is closed, not leaked."""
    executor = BoundedVerificationExecutor(1, grace_seconds=1)
    started = threading.Event()
    release = threading.Event()
    payload = _Closable()

    def work() -> _Closable:
        started.set()
        release.wait()
        return payload

    async def scenario() -> None:
        task = asyncio.ensure_future(executor.run(work))
        while not started.is_set():
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        while payload.closed == 0:
            await asyncio.sleep(0)

    try:
        asyncio.run(scenario())
    finally:
        release.set()
        executor.shutdown(1.0)
    assert payload.closed == 1  # closed by the handoff, exactly once


def test_a_taken_result_is_owned_by_the_caller() -> None:
    executor = BoundedVerificationExecutor(1, grace_seconds=1)
    payload = _Closable()

    async def scenario() -> None:
        assert await executor.run(lambda: payload) is payload

    asyncio.run(scenario())
    assert payload.closed == 0  # the handoff never touched the caller's result
    executor.shutdown(1.0)


def test_worker_exceptions_release_the_permit_and_propagate() -> None:
    executor = BoundedVerificationExecutor(1, grace_seconds=1)

    async def scenario() -> None:
        def boom() -> None:
            raise RuntimeError("worker failed")

        with pytest.raises(RuntimeError, match="worker failed"):
            await executor.run(boom)
        assert await executor.run(lambda: "recovered") == "recovered"

    asyncio.run(scenario())
    executor.shutdown(1.0)


def test_shutdown_stops_admission_and_reports_unfinished_workers_honestly() -> None:
    executor = BoundedVerificationExecutor(1, grace_seconds=0.05)
    started = threading.Event()
    release = threading.Event()

    def work() -> str:
        started.set()
        release.wait()
        return "done"

    async def scenario() -> None:
        task = asyncio.ensure_future(executor.run(work))
        while not started.is_set():
            await asyncio.sleep(0)
        report = await asyncio.to_thread(executor.shutdown)
        # The worker is still running: the report must say so, and must not
        # claim the thread was terminated.
        assert report.unfinished == 1
        assert report.all_workers_finished is False
        assert executor.is_closing is True
        with pytest.raises(VerificationCapacitySaturated):
            await executor.run(lambda: "nope")
        release.set()
        await task

    try:
        asyncio.run(scenario())
    finally:
        release.set()


def test_event_loop_stays_responsive_while_verification_runs() -> None:
    executor = BoundedVerificationExecutor(1, grace_seconds=1)
    started = threading.Event()
    release = threading.Event()
    ticks = 0

    def work() -> str:
        started.set()
        release.wait()
        return "slow"

    async def scenario() -> None:
        nonlocal ticks
        task = asyncio.ensure_future(executor.run(work))
        while not started.is_set():
            await asyncio.sleep(0)
        marker = asyncio.Event()

        async def ticker() -> None:
            nonlocal ticks
            while not marker.is_set():
                ticks += 1
                await asyncio.sleep(0)

        ticker_task = asyncio.ensure_future(ticker())
        await asyncio.sleep(0.05)
        marker.set()
        await ticker_task
        assert ticks > 0, "the loop must keep scheduling while a worker is blocked"
        release.set()
        assert await task == "slow"

    try:
        asyncio.run(scenario())
    finally:
        release.set()
        executor.shutdown(1.0)


def test_rate_limiter_budget_retry_after_and_isolation() -> None:
    now = [1000.0]
    limiter = DownloadRateLimiter(
        per_actor_capacity=2,
        per_actor_refill_per_minute=60,  # 1 token/second
        per_project_capacity=3,
        per_project_refill_per_minute=60,
        clock=lambda: now[0],
    )
    limiter.check("actor-a", "proj")  # consume 1 (actor 1/2, project 1/3)
    limiter.check("actor-a", "proj")  # actor 0/2, project 1/3
    with pytest.raises(RateLimitExceeded) as excinfo:
        limiter.check("actor-a", "proj")
    assert excinfo.value.retry_after_seconds == 1  # 1 token missing at 1/s
    # Refusal consumed nothing: after one second exactly one token is back.
    now[0] += 1.0
    limiter.check("actor-a", "proj")
    with pytest.raises(RateLimitExceeded):
        limiter.check("actor-a", "proj")
    # Identity isolation: another actor is unaffected.
    limiter.check("actor-b", "proj")
    # Project-level bound: the shared project budget is now exhausted while
    # the actor budgets still have room.
    now[0] += 10.0
    limiter.check("actor-a", "proj")
    limiter.check("actor-b", "proj")
    limiter.check("actor-c", "proj")
    with pytest.raises(RateLimitExceeded):
        limiter.check("actor-d", "proj")


def test_rate_limiter_working_set_is_bounded() -> None:
    now = [0.0]
    limiter = DownloadRateLimiter(
        per_actor_capacity=2,
        per_actor_refill_per_minute=60,
        per_project_capacity=2,
        per_project_refill_per_minute=60,
        max_keys=4,
        clock=lambda: now[0],
    )
    for index in range(20):
        now[0] += 1.0
        limiter.check(f"actor-{index}", f"proj-{index}")
    # The internals must not have grown without bound (approximate LRU).
    assert len(limiter._actors) <= 4
    assert len(limiter._projects) <= 4


def test_runtime_pairs_executor_and_limiter_over_one_config() -> None:
    config = download_verification_config(
        {"NEXUS_DOWNLOAD_VERIFY_MAX_CONCURRENCY": "1", "NEXUS_DOWNLOAD_RATE_ACTOR_CAPACITY": "1"}
    )
    runtime = DownloadVerificationRuntime(config)
    assert runtime.executor.max_concurrency == 1
    runtime.rate_limiter.check("actor", "proj")
    with pytest.raises(RateLimitExceeded):
        runtime.rate_limiter.check("actor", "proj")
    report = runtime.shutdown(0.5)
    assert report.all_workers_finished
