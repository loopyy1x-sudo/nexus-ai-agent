"""The federation golden media run as a *submission*: enqueue now, read later.

The legacy ``POST …/execute-golden-pipeline`` route answers 200 with the sealed
verdict because it runs the pipeline inside the request on a throwaway
workspace.  That is a useful probe and it stays (``api/studio_federation.py``),
but it is not a job: the request owns the execution, the response is the only
copy of the result, and the artifact is deleted before the response is written.

This module is the canonical producer the federation was missing.  It does
nothing expensive itself:

    POST /api/studio/v2/federation/jobs
      authenticate (``require_studio_caller``) → validate the same body the
      legacy route validates → mint a request fingerprint → ``queue.enqueue``
      → 202 ``{job_id, status, state_url}``

    GET /api/studio/v2/federation/jobs/{job_id}
      the durable row: status, attempt, and — only once the queue's own
      verification block says PASS — the artifact facts

The execution belongs to ``creative.federation.golden_media_execute``
(``creative/federation/media_jobs.py``), drained by the same
``InProcessJobQueue`` every other lane uses.  Two consequences are the point of
the split: the HTTP response never waits for a render, and the verified artifact
outlives the request that asked for it.

No filesystem path is ever returned: the response carries digests and sizes, and
the artifact lives inside the queue-owned workspace the producer minted.  This
route adds no second tenant, signing, queue or publisher authority.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from pathlib import Path

from fastapi import APIRouter, Body, Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from nexus_ai_agent.api.auth_first_route import AuthFirstRoute
from nexus_ai_agent.api.studio_federation import (
    SUPPORTED_PIPELINES,
    # The body contract has exactly one owner: the legacy route's validator.
    # Re-declaring the bounds here would be a second authority that could drift.
    _parse_body,
    _require_tenant_scope,
)
from nexus_ai_agent.api.studio_session import require_studio_caller

router = APIRouter(
    prefix="/api/studio/v2/federation",
    tags=["studio-federation"],
    route_class=AuthFirstRoute,
)

#: Job type this surface submits (the handler/verifier live in ``creative``).
_JOB_TYPE = "creative.federation.golden_media_execute"

#: Header that lets a caller name its own retry window; without it the key is
#: derived from the request, so an identical submission is idempotent.
_IDEMPOTENCY_HEADER = "idempotency-key"
_MAX_IDEMPOTENCY_KEY_LENGTH = 200
_JOB_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")

#: ``error`` spellings that are stable codes.  Anything else is a raw exception
#: string, which can carry a filesystem path or an internal detail, so the route
#: replaces it with a constant instead of forwarding it to a client.
_PUBLIC_ERROR_PREFIXES = ("typed_failure:", "verification_failed:", "promotion_failed:")


def _fingerprint(body: object) -> str:
    """A stable digest of one normalised request (sorted keys, no whitespace)."""
    material = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _workspace_root(queue_db_path: Path, fingerprint: str) -> Path:
    """The durable, request-scoped directory the run writes into.

    Derived from the queue's own artifact home (``{db_path}.artifacts``, the
    convention ``api/app.py`` already uses for ``creative_render``) and the
    request fingerprint, so a redelivered request addresses the same directory
    while two different requests can never share one.
    """
    return Path(f"{queue_db_path}.artifacts") / "federation" / fingerprint


def _submission_payload(
    body: Mapping[str, object], *, workspace_root: Path, fingerprint: str
) -> dict[str, object]:
    return {
        "pipeline": body["pipeline"],
        "workspace_root": str(workspace_root),
        "project_id": body["project_id"],
        "tenant_id": body["tenant_id"],
        "base_revision_id": body["base_revision_id"],
        "target_loudness_lufs": body["target_loudness_lufs"],
        "frame_count": body["frame_count"],
        "request_fingerprint": fingerprint,
    }


def _public_error(error: object) -> str | None:
    """The persisted error, but only when it is a stable code (never a trace)."""
    if not isinstance(error, str) or not error:
        return None
    return error if error.startswith(_PUBLIC_ERROR_PREFIXES) else "job_failed"


def _idempotency_key(request: Request, fingerprint: str) -> str:
    supplied = request.headers.get(_IDEMPOTENCY_HEADER)
    if supplied is None:
        return f"federation-media:{fingerprint}"
    candidate = supplied.strip()
    if not candidate or len(candidate) > _MAX_IDEMPOTENCY_KEY_LENGTH:
        raise HTTPException(status_code=400, detail="invalid_idempotency_key")
    return candidate


@router.post("/jobs", dependencies=[Depends(require_studio_caller)])
async def submit_golden_media_job(
    request: Request, payload: Mapping[str, object] = Body(default_factory=dict)
) -> JSONResponse:
    """Admit one ``NAGAR-GOLDEN-MEDIA-PIPELINE-V1`` run into the durable queue."""
    from nexus_ai_agent.api.app import get_creative_registry

    body = _parse_body(payload)
    _require_tenant_scope(request, body.tenant_id)
    normalised = {
        "pipeline": body.pipeline,
        "project_id": body.project_id,
        "tenant_id": body.tenant_id,
        "base_revision_id": body.base_revision_id,
        "target_loudness_lufs": body.target_loudness_lufs,
        "frame_count": body.frame_count,
    }
    fingerprint = _fingerprint(normalised)
    queue = get_creative_registry().queue
    job_id = await queue.enqueue(
        job_type=_JOB_TYPE,
        idempotency_key=_idempotency_key(request, fingerprint),
        payload=_submission_payload(
            normalised,
            workspace_root=_workspace_root(queue.db_path, fingerprint),
            fingerprint=fingerprint,
        ),
    )
    facts = await queue.get_job_facts_async(job_id)
    status = str(getattr(facts, "status", "pending") or "pending")
    return JSONResponse(
        {
            "job_id": job_id,
            "status": status,
            "pipeline": body.pipeline,
            "request_fingerprint": fingerprint,
            "state_url": f"/api/studio/v2/federation/jobs/{job_id}",
        },
        status_code=202,
    )


@router.get("/jobs/{job_id}", dependencies=[Depends(require_studio_caller)])
async def read_golden_media_job(job_id: str) -> dict[str, object]:
    """Read one admitted run back from the durable queue row.

    The artifact facts come from the queue's own ``artifact_verification`` block,
    never from the handler's claim: a job whose verified block is absent or not
    ``verified`` reports ``artifact: null`` even when the handler said more.  A
    filesystem path is never part of the answer.
    """
    from nexus_ai_agent.api.app import get_creative_registry

    if not _JOB_ID.fullmatch(job_id):
        raise HTTPException(status_code=400, detail="invalid_job_id")
    queue = get_creative_registry().queue
    facts = await queue.get_job_facts_async(job_id)
    if facts is None or getattr(facts, "job_type", None) != _JOB_TYPE:
        # An unknown id and another lane's id are the same answer: this surface
        # exposes only the jobs it produces.
        raise HTTPException(status_code=404, detail="federation job not found")
    result = facts.result if isinstance(facts.result, Mapping) else {}
    verification = facts.verification
    artifact = (
        _artifact_facts(verification)
        if isinstance(verification, Mapping) and verification.get("status") == "verified"
        else None
    )
    return {
        "job_id": facts.job_id,
        "status": facts.status,
        "status_known": facts.status_known,
        "attempt": facts.attempt,
        "pipeline": result.get("pipeline", SUPPORTED_PIPELINES[0]),
        "verdict": result.get("verdict"),
        "dag_digest": result.get("dag_digest"),
        "passport_digest": result.get("passport_digest"),
        "sealed_artifact_digest": result.get("sealed_artifact_digest"),
        "artifact": artifact,
        "error": _public_error(facts.error),
        "created_at": facts.created_at,
        "state_url": f"/api/studio/v2/federation/jobs/{facts.job_id}",
    }


def _artifact_facts(verification: Mapping[str, object]) -> dict[str, object]:
    """The queue-verified artifact identity (digests and sizes, never paths)."""
    return {
        "kind": verification.get("artifact_kind", "otio"),
        "sha256": verification.get("sha256"),
        "size_bytes": verification.get("size_bytes"),
        "artifact_set": verification.get("artifact_set"),
        "verified": True,
    }


def install_federation_job_routes(app: FastAPI) -> None:
    """Mount the federation submission routes on an application."""
    app.include_router(router)


__all__ = [
    "install_federation_job_routes",
    "read_golden_media_job",
    "router",
    "submit_golden_media_job",
]
