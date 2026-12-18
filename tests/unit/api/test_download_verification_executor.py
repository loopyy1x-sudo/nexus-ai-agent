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
from typing import Any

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


def test_handoff_edges_are_symmetric_and_never_double_close() -> None:
    from nexus_ai_agent.api.download_verification import _Handoff

    class Closable:
        def __init__(self) -> None:
            self.closed = 0

        def close(self) -> None:
            self.closed += 1

    handoff: _Handoff[Closable] = _Handoff()
    with pytest.raises(VerificationMisconfigured):
        handoff.take()  # nothing delivered yet
    result = Closable()
    handoff.deliver(result)
    handoff.abandon()  # closes the stored result exactly once
    assert result.closed == 1
    handoff.abandon()  # second abandon: no-op
    assert result.closed == 1
    handoff2: _Handoff[Closable] = _Handoff()
    taken = Closable()
    handoff2.deliver(taken)
    assert handoff2.take() is taken
    handoff2.abandon()  # abandon-after-take never closes the taken result
    assert taken.closed == 0

    loud = Closable()
    loud.close = lambda: (_ for _ in ()).throw(RuntimeError("close exploded"))  # type: ignore[method-assign]
    handoff3: _Handoff[Closable] = _Handoff()
    handoff3.deliver(loud)
    handoff3.abandon()  # a raising closer must never mask the outcome


def test_pool_rejection_releases_the_permit_and_stays_fail_fast() -> None:
    executor = BoundedVerificationExecutor(1, grace_seconds=1)

    def boom(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("pool is gone")

    executor._pool.submit = boom  # type: ignore[method-assign]

    async def scenario() -> None:
        with pytest.raises(VerificationCapacitySaturated):
            await executor.run(lambda: "never")
        assert executor.in_flight == 0  # the permit came back

    try:
        asyncio.run(scenario())
    finally:
        executor.shutdown(1.0)


def test_limiter_rejects_malformed_configuration_and_empty_keys() -> None:
    base: dict[str, object] = {
        "per_actor_capacity": 600.0,
        "per_actor_refill_per_minute": 600.0,
        "per_project_capacity": 2400.0,
        "per_project_refill_per_minute": 2400.0,
    }
    for override in (
        {"per_actor_capacity": "600"},
        {"per_project_capacity": True},
        {"per_project_refill_per_minute": 0},
        {"per_actor_refill_per_minute": 1e9},
        {"max_keys": 1},
        {"max_keys": "2"},
    ):
        with pytest.raises(VerificationMisconfigured):
            DownloadRateLimiter(**{**base, **override})  # type: ignore[arg-type]
    limiter = DownloadRateLimiter(**base)  # type: ignore[arg-type]
    for actor, project in (("", "proj-a"), ("actor-a", "")):
        with pytest.raises(VerificationMisconfigured):
            limiter.check(actor, project)


def test_limiter_evicts_stale_buckets_beyond_the_key_cap() -> None:
    clock = [0.0]

    def tick() -> float:
        clock[0] += 1.0
        return clock[0]

    limiter = DownloadRateLimiter(
        per_actor_capacity=600.0,
        per_actor_refill_per_minute=600.0,
        per_project_capacity=2400.0,
        per_project_refill_per_minute=2400.0,
        max_keys=2,
        clock=tick,
    )
    for actor in ("a1", "a2", "a3", "a4"):
        limiter.check(actor, "proj-x")  # churns the actor map past its cap
        clock[0] += 3600.0  # old buckets become refillably stale
    assert len(limiter._actors) <= 2
    assert len(limiter._projects) <= 2


def test_executor_property_surface_tracks_lifecycle() -> None:
    executor = BoundedVerificationExecutor(1, grace_seconds=0.2)
    assert executor.max_concurrency == 1
    assert executor.grace_seconds == 0.2
    assert executor.is_closing is False
    assert executor.in_flight == 0

    async def scenario() -> None:
        release = threading.Event()
        started = threading.Event()

        def blocked() -> str:
            started.set()
            release.wait()
            return "done"

        future = asyncio.ensure_future(executor.run(blocked))
        while not started.is_set():
            await asyncio.sleep(0)
        assert executor.in_flight == 1
        release.set()
        assert await future == "done"

    asyncio.run(scenario())
    report = executor.shutdown(1.0)
    assert report.all_workers_finished is True
    assert executor.is_closing is True
    with pytest.raises(VerificationCapacitySaturated):
        asyncio.run(executor.run(lambda: "never"))


def test_shutdown_raced_into_admission_refuses_without_leaking_a_permit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executor = BoundedVerificationExecutor(1, grace_seconds=1)
    answers = iter([False, True])  # closed flips between the two admission checks
    monkeypatch.setattr(executor, "_closing", lambda: next(answers))

    async def scenario() -> None:
        with pytest.raises(VerificationCapacitySaturated):
            await executor.run(lambda: "never")
        assert executor.in_flight == 0

    try:
        asyncio.run(scenario())
    finally:
        executor.shutdown(1.0)


def test_unexpected_submit_failure_releases_the_permit_and_propagates() -> None:
    executor = BoundedVerificationExecutor(1, grace_seconds=1)

    def boom(*_args: object, **_kwargs: object) -> object:
        raise ValueError("unexpected")

    executor._pool.submit = boom  # type: ignore[method-assign]

    async def scenario() -> None:
        with pytest.raises(ValueError):
            await executor.run(lambda: "never")
        assert executor.in_flight == 0

    try:
        asyncio.run(scenario())
    finally:
        executor.shutdown(1.0)


def test_cancelling_the_request_never_cancels_the_submitted_worker() -> None:
    """A queued-but-unstarted worker must still run.

    Regression (Greptile P1): an unshielded ``asyncio.wrap_future`` passes the
    request's cancellation into the pending worker future, the worker is
    skipped, and its ``finally`` can never release the permit — one cancelled
    request would consume lane capacity forever.  The request cancellation may
    abandon the claim on the result, never the worker itself.
    """
    import concurrent.futures

    executor = BoundedVerificationExecutor(1, grace_seconds=1)
    captured: dict[str, object] = {}
    real_submit = executor._pool.submit

    class Closable:
        def __init__(self) -> None:
            self.closed = 0

        def close(self) -> None:
            self.closed += 1

    deliverable = Closable()

    def gated_submit(fn: object, *args: object) -> concurrent.futures.Future[Any]:
        future: concurrent.futures.Future[Any] = concurrent.futures.Future()
        captured["future"] = future

        def launch() -> None:
            if not future.set_running_or_notify_cancel():
                return
            try:
                future.set_result(fn(*args))  # type: ignore[operator]
            except BaseException as exc:  # noqa: BLE001 - emulate the pool
                future.set_exception(exc)

        captured["launch"] = launch
        return future

    executor._pool.submit = gated_submit  # type: ignore[method-assign]

    async def scenario() -> None:
        task = asyncio.ensure_future(executor.run(lambda: deliverable))
        while "launch" not in captured:
            await asyncio.sleep(0)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        worker_future = captured["future"]
        assert worker_future.cancelled() is False  # the request cannot cancel the worker
        assert executor.in_flight == 1  # capacity stays owned: no worker has completed
        captured["launch"]()  # the queued worker runs now — late, but it runs
        assert executor.in_flight == 0  # freed only by actual worker completion
        assert deliverable.closed == 1  # the abandoned handoff closed the late result
        executor._pool.submit = real_submit  # type: ignore[method-assign]
        assert await executor.run(lambda: "after") == "after"

    try:
        asyncio.run(scenario())
    finally:
        executor.shutdown(1.0)


def test_a_late_worker_exception_is_retrieved_not_leaked_after_cancellation() -> None:
    """A cancelled request must not leave an unretrieved worker exception.

    Regression coverage for the ``_consume_late`` done-callback: the worker
    runs late, raises, and nobody awaits its future any more — the exception
    must be retrieved explicitly so the loop never reports it as leaked.
    """
    import concurrent.futures
    import gc

    executor = BoundedVerificationExecutor(1, grace_seconds=1)
    captured: dict[str, object] = {}
    real_submit = executor._pool.submit

    def gated_submit(fn: object, *args: object) -> concurrent.futures.Future[Any]:
        future: concurrent.futures.Future[Any] = concurrent.futures.Future()
        captured["future"] = future

        def launch() -> None:
            if not future.set_running_or_notify_cancel():
                return
            try:
                future.set_result(fn(*args))  # type: ignore[operator]
            except BaseException as exc:  # noqa: BLE001 - emulate the pool
                future.set_exception(exc)

        captured["launch"] = launch
        return future

    executor._pool.submit = gated_submit  # type: ignore[method-assign]

    def boom() -> str:
        raise RuntimeError("late worker boom")

    messages: list[str] = []

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(
            lambda _loop, context: messages.append(str(context.get("message", "")))
        )
        task = asyncio.ensure_future(executor.run(boom))
        while "launch" not in captured:
            await asyncio.sleep(0)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        worker_future = captured["future"]
        assert worker_future.cancelled() is False
        captured["launch"]()  # the worker runs late and raises
        for _ in range(5):
            await asyncio.sleep(0)  # settle the done-callbacks
        assert executor.in_flight == 0
        executor._pool.submit = real_submit  # type: ignore[method-assign]
        assert await executor.run(lambda: "after") == "after"

    try:
        asyncio.run(scenario())
        gc.collect()
    finally:
        executor.shutdown(1.0)
    assert not [m for m in messages if "never retrieved" in m], messages
