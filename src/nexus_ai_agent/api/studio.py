"""Studio API surface: one read route and one submission route.

Authorization is performed before the job reader is called. Project scope is a
deployment policy (``NEXUS_STUDIO_PROJECT_IDS``), not a request claim, and the
existing dashboard bearer-token gate authenticates the caller.

Wave 6 adds the missing half: ``POST …/renders`` admits a render into the
*existing* durable queue. It is gated twice — bearer/HttpOnly session (who the
caller is) and the HMAC-signed envelope over the raw body (that this exact body
was signed within the freshness window) — and it owns no execution: the
``creative_render`` worker runs the canonical chain.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import ValidationError
from starlette.background import BackgroundTask

from nexus_ai_agent.api.auth_first_route import AuthFirstRoute
from nexus_ai_agent.api.studio_session import authenticate_studio_caller
from nexus_ai_agent.creative.artifact_download import (
    AuthorizedDownload,
    DownloadRefused,
    artifact_media_for,
    artifact_rel_path_for_job,
    authorize_artifact_download,
    iter_authorized_chunks,
)
from nexus_ai_agent.creative.storyboard_jobs import StoryboardJobConfigError, studio_settings
from nexus_ai_agent.product.studio_read import ProjectReadDenied, StudioReadService
from nexus_ai_agent.product.studio_submit import (
    StudioRenderSubmission,
    StudioRenderSubmissionService,
    StudioSubmissionRefused,
    resolve_studio_facts_from_env,
)

_PROJECT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")

router = APIRouter(prefix="/api/studio", tags=["studio"], route_class=AuthFirstRoute)


def _configured_projects() -> frozenset[str]:
    return frozenset(
        value.strip()
        for value in os.getenv("NEXUS_STUDIO_PROJECT_IDS", "").split(",")
        if value.strip()
    )


def _enforce_optional_principal_rbac(project_id: str, request: Request) -> None:
    """Enforce durable principal membership RBAC by default when configured or active."""
    principal_token = request.headers.get("x-nexus-principal-token")
    is_production = os.getenv("NEXUS_ENV", "").strip().lower() == "production"
    require_flag = os.getenv("NEXUS_STUDIO_REQUIRE_PRINCIPAL", "").strip()
    opt_out = (
        os.getenv("NEXUS_STUDIO_ALLOW_UNAUTHENTICATED_PRINCIPAL", "").strip() == "1"
        or os.getenv("NEXUS_STUDIO_RBAC_OPT_OUT", "").strip() == "1"
    )
    auth_db_env = os.getenv("NEXUS_STUDIO_AUTH_DB", "").strip()
    ws_env = os.getenv("NEXUS_STUDIO_WORKSPACE_ROOT", "").strip()
    default_auth_db = (
        Path(ws_env) / "queue" / "studio_auth.sqlite3"
        if ws_env
        else Path("workspace") / "queue" / "studio_auth.sqlite3"
    )
    auth_configured = bool(auth_db_env) or default_auth_db.is_file()
    if is_production:
        if require_flag == "0" or opt_out:
            raise HTTPException(
                status_code=403,
                detail="principal RBAC opt-out is forbidden in production",
            )
        if not principal_token or not auth_configured:
            raise HTTPException(
                status_code=401,
                detail="principal authentication and RBAC store required in production",
            )
    else:
        if require_flag == "0" or (opt_out and require_flag != "1" and not principal_token):
            return
        if not principal_token and require_flag != "1" and not auth_configured:
            return
    from nexus_ai_agent.adapters.studio_principal_auth import (
        PrincipalAuthenticationError,
        ProjectMembershipAuthorizer,
    )
    from nexus_ai_agent.api.studio_ibpc import get_studio_auth_store
    from nexus_ai_agent.nagar.ibpc.authority import StudioAction, StudioAuthorizationError

    auth_store = get_studio_auth_store()
    try:
        try:
            principal_id = auth_store.authenticate_token(principal_token)
        except PrincipalAuthenticationError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        method = str(request.scope.get("method", "GET")).upper()
        action = StudioAction.SUBMIT_INTENT if method == "POST" else StudioAction.READ_JOB
        binding_ref = auth_store.default_binding_for(principal_id) or ""
        try:
            ProjectMembershipAuthorizer(auth_store).authorize_action(
                principal_id=principal_id,
                project_id=project_id,
                action=action,
                binding_ref=binding_ref,
            )
        except StudioAuthorizationError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        # The authenticated principal is a durable identity fact for write
        # routes that must record WHO decided (explicit acceptance CAS).
        request.state.studio_principal_id = principal_id
    finally:
        auth_store.close()


def require_studio_project(
    project_id: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> None:
    """Authenticate the existing dashboard principal and enforce project scope."""
    # Reuse the existing caller authentication (bearer header, or the HttpOnly browser
    # session that is derived from the same token); do not create a second token system.
    authenticate_studio_caller(request, authorization)
    if not _PROJECT_ID.fullmatch(project_id):
        raise HTTPException(status_code=400, detail="invalid project id")
    if project_id not in _configured_projects():
        # No project existence oracle: both unconfigured and unauthorized projects
        # are indistinguishable to the caller.
        raise HTTPException(status_code=404, detail="studio project not found")
    _enforce_optional_principal_rbac(project_id, request)


@router.get(
    "/projects/{project_id}/jobs/{job_id}/state",
    dependencies=[Depends(require_studio_project)],
)
async def get_studio_job_state(project_id: str, job_id: str) -> dict[str, Any]:
    """Return only durable read facts for one authorized project job."""
    if not job_id or len(job_id) > 128 or "/" in job_id or ".." in job_id:
        raise HTTPException(status_code=400, detail="invalid job id")
    from nexus_ai_agent.api.app import get_creative_registry

    try:
        view = await StudioReadService(get_creative_registry()).read_job(
            project_id=project_id, job_id=job_id
        )
    except ProjectReadDenied:
        # Hide cross-project job existence and never return its row.
        raise HTTPException(status_code=404, detail="studio state not found") from None
    payload = view.to_dict()
    # A beats job's result is a *document*: the measured tempo summary is the
    # user-facing answer, so the state route carries it next to the evidence.
    # The row is re-read through the same registry the service used, and the
    # same project predicate is applied — no second authority path.
    try:
        row = await get_creative_registry().get_job(job_id)
    except Exception:  # noqa: BLE001 - additive enrichment must not break the read
        row = None
    if isinstance(row, Mapping):
        input_data = row.get("input_data")
        result_map = row.get("result")
        if (
            isinstance(input_data, Mapping)
            and input_data.get("project_id") == project_id
            and isinstance(result_map, Mapping)
            and result_map.get("operation") == "audio.detect_beats"
        ):
            measurement = result_map.get("audio_measurement")
            payload["beats"] = {
                "tempo_bpm": (measurement or {}).get("tempo_bpm"),
                "total_beats": (measurement or {}).get("total_beats"),
                "tempo_source": (measurement or {}).get("tempo_source"),
                "artifact_sha256": result_map.get("sha256"),
            }
    return payload


def get_studio_submission_service() -> StudioRenderSubmissionService:
    """Compose the submission service over the single job authority.

    The queue is the one the read route observes (``get_creative_registry``), so
    a submitted job is immediately readable through ``…/state``. Canonical facts
    come from deployment configuration; an unconfigured deployment gets a service
    that refuses every submission with a typed ``identity_unavailable``.
    """
    from nexus_ai_agent.api.app import get_creative_registry
    from nexus_ai_agent.creative.project_state.store import SqlProjectRevisionStore

    registry = get_creative_registry()
    return StudioRenderSubmissionService(
        registry.queue,
        resolve_studio_facts_from_env(),
        revision_store=SqlProjectRevisionStore(),
    )


def _require_completed_and_verified(row: Mapping[str, object] | None) -> None:
    """Fail-closed download gate: a COMPLETED row with a recorded PASS verdict.

    Project ownership alone is not enough: a job that is still running, was
    reopened or failed must never serve bytes, and neither may a row whose
    durable result lacks the queue's independent ``artifact_verification``
    PASS block — a handler's own "rendered" claim is never download authority.
    """
    if row is None:
        return  # the unknown/foreign-project spelling is decided below (404)
    status = str(row.get("canonical_status") or row.get("status") or "")
    if status.lower() not in {"completed", "done"}:
        raise DownloadRefused(409, "job_not_completed")
    result = row.get("result")
    block = result.get("artifact_verification") if isinstance(result, Mapping) else None
    if not isinstance(block, Mapping):
        raise DownloadRefused(409, "artifact_not_verified")
    media_verdict = block.get("media_verdict")
    # The single verification gate: the queue's independent block must record
    # ``PASS`` — a ``media_verdict`` when it carries one, otherwise the block's
    # own ``verified`` status. Anything else (VIOLATED, UNOBSERVED, missing)
    # is refused: an unverified artifact is never downloadable.
    if (media_verdict is not None and media_verdict != "PASS") or (
        media_verdict is None and block.get("status") != "verified"
    ):
        raise DownloadRefused(409, "artifact_not_verified")


@router.get(
    "/projects/{project_id}/jobs/{job_id}/artifact",
    dependencies=[Depends(require_studio_project)],
)
async def download_studio_artifact(project_id: str, job_id: str) -> StreamingResponse:
    """Stream the verified artifact of one authorized project job.

    Passport first, bytes second: the artifact is authorized (passport seal,
    PASS verdict, digest of the bytes on disk) before a single byte is sent. A
    job of another project, or an unknown job, is a ``404``. The row must
    moreover be ``COMPLETED`` with the queue's independent verification block
    recording ``PASS`` — anything else is a ``409`` (``job_not_completed`` /
    ``artifact_not_verified`` / ``artifact_not_ready``). Status codes come
    from the authorization gate: ``403`` traversal/symlink/outside workspace,
    ``404`` no artifact, ``409`` passport missing or stale, ``422`` malformed path.
    """
    if not job_id or len(job_id) > 128 or "/" in job_id or ".." in job_id:
        raise HTTPException(status_code=400, detail="invalid job id")
    from nexus_ai_agent.api.app import get_creative_registry

    authorized: AuthorizedDownload | None = None
    try:
        row = await get_creative_registry().get_job(job_id)
        rel = artifact_rel_path_for_job(row, project_id)
        _require_completed_and_verified(row)
        workspace, signing_key = studio_settings(os.environ)
        authorized = authorize_artifact_download(workspace, rel, signing_key)
        # The stream reads from the descriptor that was verified — the same
        # inode and bytes (BytesVerified == BytesStreamed), never a second
        # path-based open. Ownership of the descriptor moves into the stream
        # AT CALL TIME (it is a plain iterator, not a generator).
        stream = iter_authorized_chunks(authorized)
    except DownloadRefused as exc:
        if authorized is not None:
            authorized.close()  # never leak the verified descriptor on refusal
        raise HTTPException(status_code=exc.status_code, detail=exc.reason) from None
    except StoryboardJobConfigError:
        if authorized is not None:  # pragma: no cover - refused before opening
            authorized.close()
        raise HTTPException(status_code=503, detail="studio not configured") from None
    except BaseException:
        if authorized is not None:
            authorized.close()  # belt and braces: nothing may outlive the request
        raise
    result_map = row.get("result") if isinstance(row, Mapping) else None
    media_type, filename = artifact_media_for(
        result_map if isinstance(result_map, Mapping) else {}, rel
    )
    return StreamingResponse(
        stream,
        media_type=media_type,
        background=BackgroundTask(stream.close),
        headers={
            "Content-Length": str(authorized.size_bytes),
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Artifact-SHA256": authorized.sha256,
        },
    )


@router.post("/projects/{project_id}/renders", dependencies=[Depends(require_studio_project)])
async def submit_studio_render(project_id: str, request: Request) -> JSONResponse:
    """Admit one signed render into the canonical durable queue.

    Gates, in order (each one refuses closed):

    1. bearer/HttpOnly-session authentication + project scope (dependency);
    2. HMAC signed envelope over the raw body (``X-NEXUS-Timestamp`` /
       ``X-NEXUS-Signature``), disabled outright without a configured key;
    3. typed body (``extra="forbid"``) — a hand-crafted field never reaches the
       canonical handoff;
    4. the canonical handoff itself (``build_creative_payload``), which validates
       the trim window and refuses anything it cannot admit.
    """
    from nexus_ai_agent.api.app import require_hmac_signature

    # The signature covers the raw bytes, so the gate reads the body first and the
    # JSON parse below reuses that same buffer (starlette caches it).
    await require_hmac_signature(request)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - malformed JSON is a typed 400, never a 500
        raise HTTPException(status_code=400, detail="invalid_request: body is not JSON") from None
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="invalid_request: body must be an object")
    try:
        submission = StudioRenderSubmission.model_validate(body)
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=f"invalid_request: {exc}") from None

    service = get_studio_submission_service()
    try:
        result = await service.submit(project_id=project_id, submission=submission)
    except StudioSubmissionRefused as exc:
        if exc.reason == "idempotency_conflict":
            raise HTTPException(status_code=409, detail="idempotency_conflict") from None
        status = 503 if exc.reason in {"identity_unavailable", "queue_unavailable"} else 400
        raise HTTPException(status_code=status, detail=str(exc)) from None
    return JSONResponse(result, status_code=202)


def _validated_job_id(job_id: str) -> str:
    if not job_id or len(job_id) > 128 or "/" in job_id or ".." in job_id:
        raise HTTPException(status_code=400, detail="invalid job id")
    return job_id


def _acceptance_actor(request: Request) -> str:
    """The durable identity that performs an explicit acceptance decision.

    The authenticated principal (RBAC lane) is authoritative; a deployment
    without principal RBAC falls back to the composition-root canonical
    principal.  A request body can never assert the actor.
    """
    actor = str(getattr(request.state, "studio_principal_id", "") or "")
    if actor:
        return actor
    facts = resolve_studio_facts_from_env()
    if facts is not None and facts.principal_id:
        return facts.principal_id
    raise HTTPException(
        status_code=503,
        detail="identity_unavailable: no principal identity to record the acceptance",
    )


@router.get(
    "/projects/{project_id}/acceptance",
    dependencies=[Depends(require_studio_project)],
)
async def get_studio_acceptance(project_id: str) -> dict[str, Any]:
    """Durable readback of the project's current AcceptedRevision head (CAS)."""
    from nexus_ai_agent.creative.project_state.store import SqlProjectRevisionStore

    record = await SqlProjectRevisionStore().load_acceptance(project_id)
    return {"acceptance": record.to_dict() if record is not None else None}


@router.post(
    "/projects/{project_id}/revisions/{revision_id}/acceptance",
    dependencies=[Depends(require_studio_project)],
)
async def accept_studio_revision(
    project_id: str, revision_id: str, request: Request
) -> JSONResponse:
    """Explicit authorized acceptance — the AcceptedRevision CAS (F38/F40).

    Separate from completion: a finished job only *binds* its pinned revision
    (lineage); this route is the one durable ACCEPT/REJECT decision an
    authorized caller can make, implemented as the compare-and-swap in
    ``SqlProjectRevisionStore.accept_revision`` over the SAME database as the
    revisions (one authority, no parallel store).

    Gates, in order (each refuses closed):

    1. bearer/HttpOnly-session authentication + project scope + principal
       RBAC (dependency) — an unauthorized caller never reaches the store
       (401/403/404);
    2. typed body (``job_id`` required, extra fields refused);
    3. the job must exist in THIS project (404, no cross-project oracle),
       be COMPLETED with the queue's independent verification PASS (409
       ``job_not_completed`` / ``artifact_not_verified``);
    4. the job's pinned ``base_revision_id`` must be the revision in the path
       (409 ``revision_mismatch``);
    5. the store's CAS: unknown/foreign revision → 404, superseded revision →
       409 ``revision_already_superseded``, stale CAS token → 409
       ``stale_acceptance``, duplicate → 409 ``already_accepted``.
    """
    from nexus_ai_agent.api.app import get_creative_registry
    from nexus_ai_agent.creative.project_state.models import (
        CrossProjectAccess,
        RevisionNotFound,
    )
    from nexus_ai_agent.creative.project_state.store import (
        AcceptanceConflict,
        SqlProjectRevisionStore,
    )

    if not revision_id or len(revision_id) > 160 or "/" in revision_id or ".." in revision_id:
        raise HTTPException(status_code=400, detail="invalid revision id")
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - malformed JSON is a typed 400, never a 500
        raise HTTPException(status_code=400, detail="invalid_request: body is not JSON") from None
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="invalid_request: body must be an object")
    allowed = {"job_id", "expected_prev_revision_id", "idempotency_key"}
    unexpected = sorted(set(body) - allowed)
    if unexpected:
        raise HTTPException(
            status_code=400, detail=f"invalid_request: unexpected fields {unexpected}"
        )
    job_id = body.get("job_id")
    if not isinstance(job_id, str) or not job_id:
        raise HTTPException(status_code=400, detail="invalid_request: job_id is required")
    _validated_job_id(job_id)
    expected_prev = body.get("expected_prev_revision_id")
    if expected_prev is not None and not isinstance(expected_prev, str):
        raise HTTPException(
            status_code=400, detail="invalid_request: expected_prev_revision_id must be a string"
        )
    idem_key = body.get("idempotency_key")
    if idem_key is not None and (not isinstance(idem_key, str) or len(idem_key) > 256):
        raise HTTPException(status_code=400, detail="invalid_request: invalid idempotency_key")
    actor_id = _acceptance_actor(request)

    registry = get_creative_registry()
    # Project scoping through the one read authority: a foreign/unknown job
    # is indistinguishable (404), never an existence oracle.
    try:
        await StudioReadService(registry).read_job(project_id=project_id, job_id=job_id)
    except ProjectReadDenied:
        raise HTTPException(status_code=404, detail="studio state not found") from None
    try:
        row = await registry.get_job(job_id)
    except Exception:  # noqa: BLE001 - an unreadable row is a typed 404
        raise HTTPException(status_code=404, detail="studio state not found") from None
    if not isinstance(row, Mapping):
        raise HTTPException(status_code=404, detail="studio state not found")
    try:
        _require_completed_and_verified(row)
    except DownloadRefused as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.reason) from None
    result_map = row.get("result")
    result_map = result_map if isinstance(result_map, Mapping) else {}
    binding_map = result_map.get("artifact_binding")
    binding_map = binding_map if isinstance(binding_map, Mapping) else {}
    # The confirm phase's top-level result mutations are lost to the queue's
    # shallow copy; the nested binding dict is the durable carrier (same rule
    # as verification_proof_digest) — accept either spelling of the pin.
    bound_revision = str(result_map.get("base_revision_id") or binding_map.get("revision_id") or "")
    if bound_revision != revision_id:
        raise HTTPException(
            status_code=409,
            detail="revision_mismatch",
        )
    asset_version_id = result_map.get("asset_version_id") or binding_map.get("artifact_version_id")
    store = SqlProjectRevisionStore()
    try:
        record = await store.accept_revision(
            project_id=project_id,
            revision_id=revision_id,
            job_id=job_id,
            actor_id=actor_id,
            asset_version_id=str(asset_version_id) if asset_version_id else None,
            expected_prev_revision_id=expected_prev,
            idempotency_key=idem_key,
        )
    except AcceptanceConflict as exc:
        raise HTTPException(status_code=409, detail=exc.reason) from None
    except RevisionNotFound:
        raise HTTPException(status_code=404, detail="revision not found") from None
    except CrossProjectAccess:
        raise HTTPException(status_code=404, detail="revision not found") from None
    return JSONResponse({"status": "accepted", "acceptance": record.to_dict()})


__all__ = [
    "accept_studio_revision",
    "get_studio_acceptance",
    "get_studio_job_state",
    "get_studio_submission_service",
    "require_studio_project",
    "router",
    "submit_studio_render",
]
