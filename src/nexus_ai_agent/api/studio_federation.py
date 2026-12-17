"""Studio API projection for the NAGAR Engine Federation.

``api/studio_web.py`` may not import ``nexus_ai_agent.creative`` (see
``tests/architecture/test_studio_web_boundary.py``), so the federation lives
behind this one module the same way pack integrity lives behind
``api/studio_packs.py``. It is the HTTP diagnostic caller: the Studio UI can run
the federation self-check and synthetic ``NAGAR-GOLDEN-MEDIA-PIPELINE-V1`` slice.
Those routes exercise the same code as the CLI but do not establish authorized
user-media execution or durable artifact publication.

Every response is JSON-projectable and cache-hostile (the router is mounted
under ``/api/studio`` so the existing ``no-store`` middleware applies).

The federation itself is imported inside the handlers, never at module scope:
``studio_web`` is imported by every API test, and the Studio surface's dependency
set must not grow into the federation's (the CI Studio-auth job installs a pinned
minimal closure). Importing here would make an unrelated Studio test fail on a
missing federation dependency.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import tempfile
import threading
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from fastapi import APIRouter, Body, Depends, FastAPI, HTTPException, Request

from nexus_ai_agent.api.auth_first_route import AuthFirstRoute
from nexus_ai_agent.api.safe_errors import log_api_failure, safe_detail
from nexus_ai_agent.api.studio_session import require_studio_caller
from nexus_ai_agent.config.settings import (
    FEDERATION_DIAGNOSTIC_SHUTDOWN_GRACE_MAX,
    FEDERATION_DIAGNOSTIC_SHUTDOWN_GRACE_MIN,
    FEDERATION_DIAGNOSTIC_WORKERS_MAX,
    FEDERATION_DIAGNOSTIC_WORKERS_MIN,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from nexus_ai_agent.config.settings import Settings

#: The exact operation set the endpoint exposes; anything else is a 400.
SUPPORTED_PIPELINES: tuple[str, ...] = ("NAGAR-GOLDEN-MEDIA-PIPELINE-V1",)

router = APIRouter(
    prefix="/api/studio/v2/federation",
    tags=["studio-federation"],
    route_class=AuthFirstRoute,
)


_LOGGER = logging.getLogger(__name__)
_ResultT = TypeVar("_ResultT")


class FederationExecutorUnavailable(RuntimeError):
    """The diagnostic executor is closing or cannot accept this request."""


class FederationDiagnosticExecutor:
    """Fail-fast bounded executor for synchronous federation diagnostics.

    The admission permit belongs to the concurrent future, not the awaiting
    request. Cancelling an HTTP task therefore cannot free capacity while its
    worker still owns a workspace or is using the keyring. The worker count
    and admission capacity are identical, so this layer never adds a pending
    work queue in front of ``ThreadPoolExecutor``.
    """

    def __init__(self, *, max_workers: int, shutdown_grace_seconds: float) -> None:
        if (
            not FEDERATION_DIAGNOSTIC_WORKERS_MIN
            <= max_workers
            <= FEDERATION_DIAGNOSTIC_WORKERS_MAX
        ):
            raise ValueError(
                f"max_workers must be within "
                f"[{FEDERATION_DIAGNOSTIC_WORKERS_MIN}, {FEDERATION_DIAGNOSTIC_WORKERS_MAX}]"
            )
        if not (
            FEDERATION_DIAGNOSTIC_SHUTDOWN_GRACE_MIN
            <= shutdown_grace_seconds
            <= FEDERATION_DIAGNOSTIC_SHUTDOWN_GRACE_MAX
        ):
            raise ValueError(
                f"shutdown_grace_seconds must be within "
                f"[{FEDERATION_DIAGNOSTIC_SHUTDOWN_GRACE_MIN}, "
                f"{FEDERATION_DIAGNOSTIC_SHUTDOWN_GRACE_MAX}]"
            )
        self._shutdown_grace_seconds = shutdown_grace_seconds
        self._pool = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="nexus-federation-diagnostic"
        )
        self._permits = threading.BoundedSemaphore(max_workers)
        self._lock = threading.Lock()
        self._closing = False
        self._futures: set[Future[Any]] = set()

    @classmethod
    def from_settings(cls, settings: Settings) -> FederationDiagnosticExecutor:
        """Build the executor from the validated settings, never from bare literals."""
        return cls(
            max_workers=settings.federation_diagnostic_workers,
            shutdown_grace_seconds=settings.federation_diagnostic_shutdown_grace_seconds,
        )

    @property
    def in_flight(self) -> int:
        with self._lock:
            return len(self._futures)

    @property
    def is_closing(self) -> bool:
        with self._lock:
            return self._closing

    def _submit(
        self, function: Callable[..., _ResultT], *args: object, **kwargs: object
    ) -> Future[_ResultT]:
        with self._lock:
            if self._closing:
                raise FederationExecutorUnavailable("executor is closing")
            if not self._permits.acquire(blocking=False):
                raise FederationExecutorUnavailable("executor capacity is full")
            try:
                future = self._pool.submit(function, *args, **kwargs)
            except BaseException:
                self._permits.release()
                raise
            self._futures.add(future)
        future.add_done_callback(self._worker_finished)
        return future

    def _worker_finished(self, future: Future[Any]) -> None:
        with self._lock:
            if future in self._futures:
                self._futures.remove(future)
                self._permits.release()

    async def run(
        self, function: Callable[..., _ResultT], *args: object, **kwargs: object
    ) -> _ResultT:
        """Run a callable without queueing beyond the configured worker cap."""
        future = self._submit(function, *args, **kwargs)
        return await asyncio.wrap_future(future)

    async def shutdown(self) -> None:
        """Stop admission, then drain for a bounded grace period.

        Python cannot safely terminate a running thread. If the grace expires,
        the executor remains non-accepting and this method logs the still-live
        worker count rather than claiming that those threads were stopped.
        """
        with self._lock:
            self._closing = True
            active = tuple(self._futures)
        self._pool.shutdown(wait=False, cancel_futures=False)
        if active:
            wrapped = [asyncio.wrap_future(future) for future in active]
            _, pending = await asyncio.wait(wrapped, timeout=self._shutdown_grace_seconds)
            if pending:
                still_running = sum(not future.done() for future in active)
                if still_running:
                    _LOGGER.error(
                        "federation_diagnostic_shutdown_grace_expired "
                        "workers_still_running=%d; Python threads were not terminated",
                        still_running,
                    )
                    return
        # All admitted callables have finished, so joining worker threads is
        # bounded by thread teardown rather than user pipeline execution.
        self._pool.shutdown(wait=True, cancel_futures=False)


@dataclass(frozen=True)
class GoldenPipelineRequestBody:
    """Validated body of ``POST /api/studio/v2/federation/execute-golden-pipeline``."""

    pipeline: str
    project_id: str
    tenant_id: str
    base_revision_id: str
    target_loudness_lufs: float
    frame_count: int


def _identifier(value: object, name: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 128:
        raise HTTPException(status_code=400, detail=f"invalid_{name}")
    return value


def _parse_body(payload: Mapping[str, object]) -> GoldenPipelineRequestBody:
    pipeline = payload.get("pipeline", SUPPORTED_PIPELINES[0])
    if not isinstance(pipeline, str) or pipeline not in SUPPORTED_PIPELINES:
        raise HTTPException(status_code=400, detail="unsupported_pipeline")
    raw_project = payload.get("project_id", "project-return-protocol")
    raw_tenant = payload.get("tenant_id", "tenant-nexus")
    raw_revision = payload.get("base_revision_id", "rev-0001")
    project_id = _identifier(raw_project, "project_id")
    tenant_id = _identifier(raw_tenant, "tenant_id")
    base_revision_id = _identifier(raw_revision, "base_revision_id")
    loudness = payload.get("target_loudness_lufs", -16.0)
    if isinstance(loudness, bool) or not isinstance(loudness, (int, float)):
        raise HTTPException(status_code=400, detail="invalid_target_loudness_lufs")
    if not -40.0 <= float(loudness) <= -5.0:
        raise HTTPException(status_code=400, detail="target_loudness_out_of_range")
    frame_count = payload.get("frame_count", 6)
    if isinstance(frame_count, bool) or not isinstance(frame_count, int):
        raise HTTPException(status_code=400, detail="invalid_frame_count")
    # The golden slice authors its second caption cue from 1/8 s to the clip
    # duration, so it needs at least a quarter second of media (six frames at
    # 24 fps); anything shorter produces a zero-length cue and the pipeline
    # refuses it. Rejecting it here keeps the failure a 400, not a 409.
    if not 6 <= frame_count <= 600:
        raise HTTPException(status_code=400, detail="frame_count_out_of_range")
    return GoldenPipelineRequestBody(
        pipeline=pipeline,
        project_id=project_id,
        tenant_id=tenant_id,
        base_revision_id=base_revision_id,
        target_loudness_lufs=float(loudness),
        frame_count=frame_count,
    )


def _require_tenant_scope(request: Request, tenant_id: str) -> None:
    """Reject a header/body mismatch; the caller-supplied claim is not tenant authority."""
    claimed = request.headers.get("x-nexus-tenant")
    if claimed is not None and claimed != tenant_id:
        raise HTTPException(status_code=403, detail="tenant_mismatch")


def _get_diagnostic_executor(request: Request) -> FederationDiagnosticExecutor:
    """Get the lifespan-owned executor; never create an unowned per-request pool."""
    executor = getattr(request.app.state, "federation_diagnostic_executor", None)
    if not isinstance(executor, FederationDiagnosticExecutor):
        raise FederationExecutorUnavailable("diagnostic executor is not running")
    return executor


def _run_status_self_check() -> Any:
    """Run status in a worker-owned throwaway workspace with strict cleanup."""
    from nexus_ai_agent.creative.federation.self_check import run_federation_self_check

    workspace = Path(tempfile.mkdtemp(prefix="nef-studio-status-"))
    primary_error: BaseException | None = None
    try:
        return run_federation_self_check(workspace_root=workspace)
    except BaseException as error:
        primary_error = error
        raise
    finally:
        try:
            shutil.rmtree(workspace)
        except OSError as cleanup_error:
            log_api_failure("GOLDEN_PIPELINE_FAILED", cleanup_error)
            if primary_error is None:
                raise


def _run_golden_pipeline(body: GoldenPipelineRequestBody) -> Any:
    """Own every resource used by one synthetic pipeline call in its worker."""
    from nexus_ai_agent.connect.key_provider import KeyProvider
    from nexus_ai_agent.creative.federation.golden_pipelines import (
        mint_approval_token,
        run_golden_media_pipeline_v1,
    )
    from nexus_ai_agent.creative.federation.self_check import self_check_keyring

    workspace: Path | None = None
    primary_error: BaseException | None = None
    try:
        workspace = Path(tempfile.mkdtemp(prefix="nef-studio-golden-"))
        keyring: KeyProvider = self_check_keyring()
        return run_golden_media_pipeline_v1(
            workspace_root=workspace,
            keyring=keyring,
            project_id=body.project_id,
            tenant_id=body.tenant_id,
            base_revision_id=body.base_revision_id,
            target_loudness_lufs=body.target_loudness_lufs,
            frame_count=body.frame_count,
            approver=lambda dag: mint_approval_token(
                keyring,
                project_id=body.project_id,
                base_revision_id=body.base_revision_id,
                dag_digest=dag.dag_digest,
            ),
        )
    except BaseException as error:
        primary_error = error
        raise
    finally:
        if workspace is not None:
            try:
                shutil.rmtree(workspace)
            except OSError as cleanup_error:
                log_api_failure("GOLDEN_PIPELINE_FAILED", cleanup_error)
                if primary_error is None:
                    raise


def _self_check_failure_text(payload: Mapping[str, object]) -> str:
    """The original self-check failure, for the server log only (never the response)."""
    details = payload.get("details")
    if isinstance(details, Mapping) and details.get("error"):
        return str(details["error"])
    checks = payload.get("checks")
    if isinstance(checks, list):
        failed = [c for c in checks if isinstance(c, str) and c.startswith("error:")]
        if failed:
            return "; ".join(failed)
    return "unknown"


@router.get("/status", dependencies=[Depends(require_studio_caller)])
async def federation_status(request: Request) -> dict[str, object]:
    """Run the federation self-check on the bounded diagnostic executor."""
    try:
        report = await _get_diagnostic_executor(request).run(_run_status_self_check)
    except FederationExecutorUnavailable as error:
        raise HTTPException(status_code=503, detail="federation_executor_busy") from error
    except Exception as error:  # noqa: BLE001 — keep status failures observable and private
        log_api_failure("GOLDEN_PIPELINE_FAILED", error)
        raise HTTPException(
            status_code=500, detail=safe_detail("GOLDEN_PIPELINE_FAILED")
        ) from error
    payload = {"pipeline": SUPPORTED_PIPELINES[0], **report.to_jcs_dict()}
    if payload.get("ok") is False:
        # The self-check catches its own failures, so the except branch above
        # never runs for them. Record the original diagnostic here — it is the
        # only copy — before the response copy is sanitized below.
        _LOGGER.error("federation self-check failed: %s", _self_check_failure_text(payload))
        # The self-check's internal report may contain an exception string with
        # a host path. Preserve its schema while keeping that diagnostic private.
        details = payload.get("details")
        if isinstance(details, dict) and "error" in details:
            details["error"] = "self_check_failed"
        checks = payload.get("checks")
        if isinstance(checks, list):
            payload["checks"] = [
                "error:self_check_failed"
                if isinstance(check, str) and check.startswith("error:")
                else check
                for check in checks
            ]
    return payload


@router.post("/execute-golden-pipeline", dependencies=[Depends(require_studio_caller)])
async def execute_golden_pipeline(
    request: Request, payload: Mapping[str, object] = Body(default_factory=dict)
) -> dict[str, object]:
    """Execute the synthetic golden diagnostic on a throwaway workspace."""
    from nexus_ai_agent.creative.federation.contracts import jsonable_value
    from nexus_ai_agent.creative.federation.golden_pipelines import GoldenPipelineError
    from nexus_ai_agent.creative.federation.self_check import SELF_CHECK_KEY_ID

    body = _parse_body(payload)
    _require_tenant_scope(request, body.tenant_id)
    try:
        result = await _get_diagnostic_executor(request).run(_run_golden_pipeline, body)
    except FederationExecutorUnavailable as error:
        raise HTTPException(status_code=503, detail="federation_executor_busy") from error
    except GoldenPipelineError as error:
        log_api_failure("GOLDEN_PIPELINE_FAILED", error)
        raise HTTPException(
            status_code=409, detail=safe_detail("GOLDEN_PIPELINE_FAILED")
        ) from error
    except (ValueError, OSError) as error:
        # Workspace paths stay in server logs, never in the HTTP body.
        log_api_failure("INVALID_REQUEST", error)
        raise HTTPException(status_code=400, detail=safe_detail("INVALID_REQUEST")) from error
    except Exception as error:  # noqa: BLE001 — setup and unexpected failures are visible
        log_api_failure("GOLDEN_PIPELINE_FAILED", error)
        raise HTTPException(
            status_code=500, detail=safe_detail("GOLDEN_PIPELINE_FAILED")
        ) from error
    return {
        "pipeline": result.pipeline,
        "job_id": result.job_id,
        "dag_digest": result.dag_digest,
        "verdict": result.report.verdict.value,
        "passport_digest": result.bundle.passport.passport_digest,
        "artifact_digest": result.bundle.artifact_digest,
        "merkle_root": result.report.merkle_root,
        "node_digests": jsonable_value(result.node_digests),
        "telemetry": jsonable_value(result.telemetry),
        "signing_key_id": SELF_CHECK_KEY_ID,
    }


@router.post("/execute-engine", dependencies=[Depends(require_studio_caller)])
async def execute_engine(
    payload: Mapping[str, object] = Body(default_factory=dict),
) -> dict[str, object]:
    """Enqueue one flagship engine execution on the canonical job queue.

    This is the producer half of the eight-engine reachability path: the
    row it writes is drained by ``worker.default_job_handlers`` into
    ``federation_engine_execute_job``, which dispatches the registered
    ``federation.<engine>_execute`` operation through the one bus, the
    one queue and the one worker every other queued capability uses.

    The server owns the workspace: a caller naming a directory the engine
    writes into would be a path-traversal surface, so ``workspace_root``
    in the body is refused and the minted root is returned instead.  The
    payload is validated against the typed contract *at the edge* — a
    malformed submission is a 400, never a job that is born failed.
    """
    import uuid

    from nexus_ai_agent.api.app import get_creative_registry
    from nexus_ai_agent.creative.federation.engine_contracts import (
        EngineExecuteInput,
        UnknownEngineError,
    )
    from nexus_ai_agent.creative.federation.engine_operations import (
        ENGINE_EXECUTE_OPERATION,
    )
    from nexus_ai_agent.creative.federation.worker_adapter import (
        FEDERATION_ENGINE_EXECUTE_JOB_TYPE,
    )

    body = dict(payload)
    if body.get("workspace_root") is not None:
        raise HTTPException(status_code=400, detail="server_owned_workspace")
    body.setdefault("idempotency_key", uuid.uuid4().hex)
    try:
        typed = EngineExecuteInput.model_validate(body)
        typed.resolved_engine()
    except (UnknownEngineError, ValueError, TypeError) as error:
        log_api_failure("INVALID_ENGINE_PAYLOAD", error)
        raise HTTPException(status_code=400, detail="invalid_engine_payload") from error

    workspace = Path(tempfile.mkdtemp(prefix="nef-engine-exec-"))
    try:
        job_id = await get_creative_registry().queue.enqueue(
            job_type=FEDERATION_ENGINE_EXECUTE_JOB_TYPE,
            idempotency_key=typed.idempotency_key,
            payload={**typed.model_dump(mode="json"), "workspace_root": str(workspace)},
        )
    except (ValueError, TypeError) as error:
        log_api_failure("INVALID_ENGINE_PAYLOAD", error)
        shutil.rmtree(workspace, ignore_errors=True)
        raise HTTPException(status_code=400, detail="invalid_engine_payload") from error
    except Exception as error:  # noqa: BLE001 - queue internals must not leak
        log_api_failure("ENGINE_ENQUEUE_FAILED", error)
        shutil.rmtree(workspace, ignore_errors=True)
        raise HTTPException(status_code=500, detail=safe_detail("ENGINE_ENQUEUE_FAILED")) from error
    return {
        "job_id": job_id,
        "idempotency_key": typed.idempotency_key,
        "engine": typed.engine,
        "operation": ENGINE_EXECUTE_OPERATION[typed.engine],
        "workspace_root": str(workspace),
    }


def install_federation_routes(app: FastAPI) -> None:
    """Mount the federation routes on an application."""
    app.include_router(router)


__all__ = [
    "SUPPORTED_PIPELINES",
    "GoldenPipelineRequestBody",
    "execute_engine",
    "execute_golden_pipeline",
    "federation_status",
    "install_federation_routes",
    "router",
]
