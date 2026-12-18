"""Bounded, cancellation-safe verification for expensive artifact downloads.

The download route verifies whole CAS objects (a complete SHA-256 pass over the
descriptor that will be streamed).  That work must not run on the event loop,
and it must not be able to exhaust the process.  This module provides the two
runtime controls the route needs and nothing else:

* :class:`BoundedVerificationExecutor` — a *bounded* execution lane for the
  synchronous verification worker.  Admission is a non-blocking permit
  acquisition: when every permit is owned the caller is refused **immediately**
  with :class:`VerificationCapacitySaturated` (the route answers a fixed,
  sanitized ``503``).  There is no pending-request queue, so there is no
  unbounded backlog: saturation is deterministic, not a slow collapse.

  Cancellation contract (the point of the design): the capacity permit is
  released by the **worker's own completion** (its ``finally``), never by the
  awaiting coroutine.  A cancelled HTTP request therefore cannot free capacity
  while its hashing thread is still reading.  The worker's result is handed to
  the awaiter through a single-shot :class:`_Handoff` rendezvous: if the
  request is gone before the worker finishes, the delivered result is closed
  exactly once (an :class:`~nexus_ai_agent.creative.artifact_download.
  AuthorizedDownload` owns its descriptor, so an abandoned result would leak a
  file descriptor).  Cancelling a Python future never terminates a running
  thread, and this module never claims otherwise: :meth:`BoundedVerificationExecutor.
  shutdown` stops admission, waits up to a grace period, and reports any
  unfinished workers honestly.

* :class:`DownloadRateLimiter` — a per-actor and per-project token-bucket
  budget for the expensive verification endpoint.  A refused request answers a
  fixed, sanitized ``429`` with ``Retry-After``; execution-capacity saturation
  stays a ``503``.  Buckets are keyed by the **server-resolved** actor id (the
  route's identity binding) — never by a client-supplied identifier or by
  forwarded-IP headers (no trusted-proxy boundary is configured here).

  The limiter is **process-scoped**: it is an in-memory budget per interpreter,
  not a deployment-wide quota.  A multi-instance deployment gets the stated
  budget per instance; cross-instance quotas would need a shared store and are
  deliberately out of scope for this modular monolith.

Configuration is environment-driven with validated bounds
(:func:`download_verification_config`); an invalid value fails closed with
:class:`VerificationMisconfigured`, which the route maps to a fixed ``503``.
"""

from __future__ import annotations

import asyncio
import math
import os
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

__all__ = [
    "DEFAULT_GRACE_SECONDS",
    "DEFAULT_MAX_VERIFY_BYTES",
    "DEFAULT_MAX_VERIFICATION_CONCURRENCY",
    "BoundedVerificationExecutor",
    "DownloadRateLimiter",
    "DownloadVerificationConfig",
    "DownloadVerificationRuntime",
    "RateLimitExceeded",
    "ShutdownReport",
    "VerificationCapacitySaturated",
    "VerificationMisconfigured",
    "download_verification_config",
    "get_download_verification",
    "shutdown_download_verification",
]

_T = TypeVar("_T")

#: Verified bounds for the execution lane.  The floor is 1 (a useless lane is
#: refused, not silently degraded); the ceiling keeps one deployment's tuning
#: from turning the lane itself into a fork-bomb-equivalent resource claim.
MAX_CONCURRENCY_FLOOR: int = 1
MAX_CONCURRENCY_CEILING: int = 32
DEFAULT_MAX_VERIFICATION_CONCURRENCY: int = 4
DEFAULT_GRACE_SECONDS: float = 10.0
GRACE_SECONDS_CEILING: float = 60.0
#: Mirrors :data:`nexus_ai_agent.creative.artifact_download.DEFAULT_MAX_VERIFY_BYTES`
#: (1 GiB): the per-object hashing ceiling, enforced before any hashing.
DEFAULT_MAX_VERIFY_BYTES: int = 1 << 30

_RATE_FLOOR: float = 1.0
_RATE_CEILING: float = 1_000_000.0
_MAX_BUCKET_KEYS: int = 4096
_REFILL_DENOMINATOR: float = 60.0


class DownloadVerificationError(Exception):
    """Base class for the verification runtime's typed refusals."""


class VerificationMisconfigured(DownloadVerificationError):
    """The verification runtime configuration is absent or invalid (fail closed)."""


class VerificationCapacitySaturated(DownloadVerificationError):
    """Every verification permit is owned; the request is refused immediately."""


class RateLimitExceeded(DownloadVerificationError):
    """The caller's request budget is exhausted for this window."""

    def __init__(self, retry_after_seconds: int) -> None:
        super().__init__(f"rate_limit_exceeded retry_after={retry_after_seconds}")
        self.retry_after_seconds = retry_after_seconds


class _Handoff(Generic[_T]):
    """Single-shot rendezvous between one worker and (at most) one awaiter.

    Exactly one of :meth:`take` or :meth:`abandon` wins.  A result delivered
    into an abandoned handoff is closed immediately; a result delivered before
    an abandon is closed by the abandon.  Closing is delegated to the result's
    own ``close()`` (idempotent on ``AuthorizedDownload``), so the ownership
    rule "the verified descriptor is closed exactly once, by someone" holds
    under every interleaving.
    """

    __slots__ = ("_lock", "_result", "_state")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._result: _T | None = None
        self._state = "open"

    def deliver(self, result: _T) -> bool:
        """Store the worker's result; close it now if the awaiter is gone."""
        with self._lock:
            if self._state == "abandoned":
                _close_quietly(result)
                return False
            self._result = result
            self._state = "delivered"
            return True

    def take(self) -> _T:
        """Claim the delivered result (after a successful await)."""
        with self._lock:
            if self._state != "delivered":
                raise VerificationMisconfigured("verification handoff has no delivered result")
            self._state = "taken"
            result = self._result
            self._result = None
            return result  # type: ignore[return-value]

    def abandon(self) -> None:
        """Give up the claim (await cancelled); close any stored result."""
        with self._lock:
            if self._state == "taken":
                return
            self._state = "abandoned"
            result = self._result
            self._result = None
        _close_quietly(result)


def _close_quietly(result: object) -> None:
    closer = getattr(result, "close", None)
    if callable(closer):
        try:
            closer()
        except Exception:  # noqa: BLE001 - closing must never mask the original outcome
            pass


@dataclass(frozen=True)
class ShutdownReport:
    """What shutdown actually observed — never a claim about thread termination."""

    admitted: int
    completed: int
    unfinished: int
    grace_seconds: float
    #: Always false unless the workers really finished inside the grace period.
    all_workers_finished: bool


class BoundedVerificationExecutor:
    """A fixed-width verification lane with immediate-refusal admission.

    ``max_concurrency`` is validated (``1..32``).  Submission acquires a
    semaphore permit without blocking; the pool has exactly as many workers as
    permits, so a submitted task always starts immediately — there is no queue
    to bound because there is no queue.  The permit is released in the worker's
    own ``finally``: worker completion governs capacity, not the awaiter.
    """

    def __init__(
        self,
        max_concurrency: int,
        *,
        grace_seconds: float = DEFAULT_GRACE_SECONDS,
        thread_name_prefix: str = "nexus-download-verify",
    ) -> None:
        if (
            not isinstance(max_concurrency, int)
            or isinstance(max_concurrency, bool)
            or not MAX_CONCURRENCY_FLOOR <= max_concurrency <= MAX_CONCURRENCY_CEILING
        ):
            raise VerificationMisconfigured(
                f"max_concurrency must be an int in "
                f"[{MAX_CONCURRENCY_FLOOR}, {MAX_CONCURRENCY_CEILING}]"
            )
        if (
            not isinstance(grace_seconds, (int, float))
            or not 0 <= float(grace_seconds) <= GRACE_SECONDS_CEILING
        ):
            raise VerificationMisconfigured(
                f"grace_seconds must be in [0, {GRACE_SECONDS_CEILING}]"
            )
        self._max_concurrency = max_concurrency
        self._grace_seconds = float(grace_seconds)
        self._permits = threading.BoundedSemaphore(max_concurrency)
        self._pool = ThreadPoolExecutor(
            max_workers=max_concurrency, thread_name_prefix=thread_name_prefix
        )
        self._lock = threading.Lock()
        self._admitted = 0
        self._finished = 0
        self._closed = False

    @property
    def max_concurrency(self) -> int:
        return self._max_concurrency

    @property
    def grace_seconds(self) -> float:
        return self._grace_seconds

    @property
    def is_closing(self) -> bool:
        with self._lock:
            return self._closed

    @property
    def in_flight(self) -> int:
        with self._lock:
            return self._admitted - self._finished

    def _run(self, handoff: _Handoff[_T], fn: Callable[..., _T], args: tuple[Any, ...]) -> _T:
        try:
            try:
                result = fn(*args)
            except BaseException:
                handoff.abandon()
                raise
            handoff.deliver(result)
            return result
        finally:
            # Worker completion — and only worker completion — frees capacity.
            self._permits.release()
            with self._lock:
                self._finished += 1

    def _closing(self) -> bool:
        with self._lock:
            return self._closed

    async def run(self, fn: Callable[..., _T], /, *args: Any) -> _T:
        """Run ``fn(*args)`` in the lane; raise :class:`VerificationCapacitySaturated`
        immediately when every permit is owned."""
        handoff: _Handoff[_T] = _Handoff()
        if self._closing():
            raise VerificationCapacitySaturated("verification lane is shut down")
        if not self._permits.acquire(blocking=False):
            raise VerificationCapacitySaturated("verification capacity saturated")
        if self._closing():
            self._permits.release()
            raise VerificationCapacitySaturated("verification lane is shut down")
        with self._lock:
            self._admitted += 1
        try:
            future: Future[_T] = self._pool.submit(self._run, handoff, fn, args)
        except RuntimeError:
            # pool.shutdown() raced us: no new work is admitted, ever.
            self._permits.release()
            with self._lock:
                self._finished += 1
            raise VerificationCapacitySaturated("verification lane is shut down") from None
        except BaseException:
            self._permits.release()
            with self._lock:
                self._finished += 1
            raise
        wrapped = asyncio.wrap_future(future)
        try:
            # shield(): cancelling the *request* must never cancel the
            # submitted worker future.  An unshielded ``wrap_future`` passes
            # the cancellation on, and a queued-but-unstarted worker would be
            # skipped entirely — ``_run``'s finally could never release its
            # permit, so one cancelled request would consume lane capacity
            # forever.  The worker always runs; only its completion frees the
            # permit.
            await asyncio.shield(wrapped)
        except asyncio.CancelledError:
            # The awaiter is gone; the worker is not.  Its permit stays owned
            # until it completes, and any result it later delivers is closed
            # by this abandon instead of being dropped on the floor.
            handoff.abandon()

            def _consume_late(settled: asyncio.Future[Any]) -> None:
                # Nobody awaits the worker's future now; retrieve a late
                # exception so it is never reported as unretrieved.
                if not settled.cancelled():
                    settled.exception()

            wrapped.add_done_callback(_consume_late)
            raise
        return handoff.take()

    def shutdown(self, grace_seconds: float | None = None) -> ShutdownReport:
        """Stop admission, wait up to the grace period, report honestly.

        Running threads are never claimed to be terminated: if the grace period
        elapses first, ``unfinished`` names the workers still running and
        ``all_workers_finished`` is false.  ``cancel_futures=True`` removes not-
        yet-started work — and with immediate-refusal admission there is none.
        """
        grace = self._grace_seconds if grace_seconds is None else float(grace_seconds)
        with self._lock:
            self._closed = True
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            with self._lock:
                if self._finished >= self._admitted:
                    break
            time.sleep(min(0.01, max(deadline - time.monotonic(), 0.0)))
        self._pool.shutdown(wait=False, cancel_futures=True)
        with self._lock:
            unfinished = max(self._admitted - self._finished, 0)
            return ShutdownReport(
                admitted=self._admitted,
                completed=self._finished,
                unfinished=unfinished,
                grace_seconds=grace,
                all_workers_finished=unfinished == 0,
            )


@dataclass
class _Bucket:
    tokens: float
    updated: float


class DownloadRateLimiter:
    """Per-actor and per-project token buckets (process-scoped, in memory).

    Both budgets must pass before a request is admitted; on refusal no tokens
    are consumed from the passing bucket, so the answer is deterministic for
    repeated identical requests.  ``Retry-After`` is computed from the deficit
    and the refill rate, rounded up to whole seconds (minimum 1).
    """

    def __init__(
        self,
        *,
        per_actor_capacity: float,
        per_actor_refill_per_minute: float,
        per_project_capacity: float,
        per_project_refill_per_minute: float,
        max_keys: int = _MAX_BUCKET_KEYS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        for name, value in (
            ("per_actor_capacity", per_actor_capacity),
            ("per_actor_refill_per_minute", per_actor_refill_per_minute),
            ("per_project_capacity", per_project_capacity),
            ("per_project_refill_per_minute", per_project_refill_per_minute),
        ):
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise VerificationMisconfigured(f"{name} must be numeric")
            if not _RATE_FLOOR <= float(value) <= _RATE_CEILING:
                raise VerificationMisconfigured(
                    f"{name} must be in [{_RATE_FLOOR}, {_RATE_CEILING}]"
                )
        if not isinstance(max_keys, int) or max_keys < 2:
            raise VerificationMisconfigured("max_keys must be an int >= 2")
        self._actor_capacity = float(per_actor_capacity)
        self._actor_refill = float(per_actor_refill_per_minute) / _REFILL_DENOMINATOR
        self._project_capacity = float(per_project_capacity)
        self._project_refill = float(per_project_refill_per_minute) / _REFILL_DENOMINATOR
        self._max_keys = max_keys
        self._clock = clock
        self._lock = threading.Lock()
        self._actors: dict[str, _Bucket] = {}
        self._projects: dict[str, _Bucket] = {}

    def check(self, actor_id: str, project_id: str) -> None:
        """Admit one request or raise :class:`RateLimitExceeded` (no state
        change on refusal)."""
        if not actor_id or not project_id:
            raise VerificationMisconfigured("rate-limit keys must be non-empty")
        now = self._clock()
        with self._lock:
            actor = self._bucket(self._actors, actor_id, self._actor_capacity, now)
            project = self._bucket(self._projects, project_id, self._project_capacity, now)
            self._refill(actor, self._actor_refill, self._actor_capacity, now)
            self._refill(project, self._project_refill, self._project_capacity, now)
            if actor.tokens < 1.0:
                raise RateLimitExceeded(self._retry_after(actor, self._actor_refill))
            if project.tokens < 1.0:
                raise RateLimitExceeded(self._retry_after(project, self._project_refill))
            actor.tokens -= 1.0
            project.tokens -= 1.0

    def _bucket(self, table: dict[str, _Bucket], key: str, capacity: float, now: float) -> _Bucket:
        bucket = table.get(key)
        if bucket is None:
            if len(table) >= self._max_keys:
                self._evict(table)
            bucket = _Bucket(tokens=capacity, updated=now)
            table[key] = bucket
        return bucket

    @staticmethod
    def _refill(bucket: _Bucket, rate: float, capacity: float, now: float) -> None:
        elapsed = max(now - bucket.updated, 0.0)
        bucket.tokens = min(capacity, bucket.tokens + elapsed * rate)
        bucket.updated = now

    @staticmethod
    def _retry_after(bucket: _Bucket, rate: float) -> int:
        if rate <= 0:  # pragma: no cover - rates are floored positive at init
            return 1
        return max(1, math.ceil((1.0 - bucket.tokens) / rate))

    @staticmethod
    def _evict(table: dict[str, _Bucket]) -> None:
        """Drop the least recently touched key to bound the working set."""
        stale = min(table, key=lambda k: table[k].updated)
        del table[stale]


@dataclass(frozen=True)
class DownloadVerificationConfig:
    """Environment-derived runtime configuration (validated, fail closed)."""

    max_concurrency: int
    grace_seconds: float
    per_actor_capacity: float
    per_actor_refill_per_minute: float
    per_project_capacity: float
    per_project_refill_per_minute: float
    max_verify_bytes: int


def _env_number(env: Any, name: str, default: float, *, integer: bool = False) -> float | int:
    raw = env.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw) if integer else float(raw)
    except (TypeError, ValueError) as exc:
        raise VerificationMisconfigured(f"{name} must be numeric") from exc
    return value


def download_verification_config(env: Any = os.environ) -> DownloadVerificationConfig:
    """Read and validate the download-verification configuration.

    ``NEXUS_DOWNLOAD_VERIFY_MAX_CONCURRENCY`` (default 4, bounds 1..32),
    ``NEXUS_DOWNLOAD_VERIFY_GRACE_SECONDS`` (default 10, bounds 0..60),
    ``NEXUS_DOWNLOAD_VERIFY_MAX_BYTES`` (default 1 GiB, must be positive),
    ``NEXUS_DOWNLOAD_RATE_ACTOR_CAPACITY`` / ``_PER_MINUTE`` (default 600/600)
    and ``NEXUS_DOWNLOAD_RATE_PROJECT_CAPACITY`` / ``_PER_MINUTE``
    (default 2400/2400).  The rate defaults leave ordinary use untouched while
    still bounding sustained abuse; deployments that want a tighter budget set
    the variables.  Invalid values raise :class:`VerificationMisconfigured`.
    """
    max_concurrency = int(
        _env_number(
            env,
            "NEXUS_DOWNLOAD_VERIFY_MAX_CONCURRENCY",
            DEFAULT_MAX_VERIFICATION_CONCURRENCY,
            integer=True,
        )
    )
    grace_seconds = float(
        _env_number(env, "NEXUS_DOWNLOAD_VERIFY_GRACE_SECONDS", DEFAULT_GRACE_SECONDS)
    )
    max_verify_bytes = int(
        _env_number(env, "NEXUS_DOWNLOAD_VERIFY_MAX_BYTES", DEFAULT_MAX_VERIFY_BYTES, integer=True)
    )
    if max_verify_bytes <= 0:
        raise VerificationMisconfigured("NEXUS_DOWNLOAD_VERIFY_MAX_BYTES must be positive")
    per_actor_capacity = float(_env_number(env, "NEXUS_DOWNLOAD_RATE_ACTOR_CAPACITY", 600))
    per_actor_rate = float(_env_number(env, "NEXUS_DOWNLOAD_RATE_ACTOR_PER_MINUTE", 600))
    per_project_capacity = float(_env_number(env, "NEXUS_DOWNLOAD_RATE_PROJECT_CAPACITY", 2400))
    per_project_rate = float(_env_number(env, "NEXUS_DOWNLOAD_RATE_PROJECT_PER_MINUTE", 2400))
    # Construction re-validates bounds and types in one place.
    BoundedVerificationExecutor(max_concurrency, grace_seconds=grace_seconds)
    DownloadRateLimiter(
        per_actor_capacity=per_actor_capacity,
        per_actor_refill_per_minute=per_actor_rate,
        per_project_capacity=per_project_capacity,
        per_project_refill_per_minute=per_project_rate,
    )
    return DownloadVerificationConfig(
        max_concurrency=max_concurrency,
        grace_seconds=grace_seconds,
        per_actor_capacity=per_actor_capacity,
        per_actor_refill_per_minute=per_actor_rate,
        per_project_capacity=per_project_capacity,
        per_project_refill_per_minute=per_project_rate,
        max_verify_bytes=max_verify_bytes,
    )


class DownloadVerificationRuntime:
    """The owned pair: one executor and one limiter over one validated config."""

    def __init__(self, config: DownloadVerificationConfig) -> None:
        self.config = config
        self.executor = BoundedVerificationExecutor(
            config.max_concurrency, grace_seconds=config.grace_seconds
        )
        self.rate_limiter = DownloadRateLimiter(
            per_actor_capacity=config.per_actor_capacity,
            per_actor_refill_per_minute=config.per_actor_refill_per_minute,
            per_project_capacity=config.per_project_capacity,
            per_project_refill_per_minute=config.per_project_refill_per_minute,
        )

    def shutdown(self, grace_seconds: float | None = None) -> ShutdownReport:
        return self.executor.shutdown(grace_seconds)


_runtime_lock = threading.Lock()
_runtime: DownloadVerificationRuntime | None = None


def get_download_verification() -> DownloadVerificationRuntime:
    """The process-wide runtime (lazy, thread-safe)."""
    global _runtime
    with _runtime_lock:
        if _runtime is None:
            _runtime = DownloadVerificationRuntime(download_verification_config())
        return _runtime


def shutdown_download_verification(grace_seconds: float | None = None) -> ShutdownReport | None:
    """Shut the process-wide runtime down (lifespan hook); idempotent."""
    global _runtime
    with _runtime_lock:
        runtime, _runtime = _runtime, None
    if runtime is None:
        return None
    return runtime.shutdown(grace_seconds)
