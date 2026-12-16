"""The parameterised NEF golden-media pipeline as one canonical queue job.

``worker_adapter.py`` owns ``creative.federation.golden_pipeline``: the federation
*self-check* — a fixed probe whose artifact is its own signed report.  Nothing in
``src/`` enqueues it, and the Studio HTTP surface ran the same heavy pipeline
inline on a ``tempfile.mkdtemp`` workspace the route deleted in ``finally``, so a
successful request produced a sealed passport and then threw the bytes away.

This module is the missing producer edge.  One job type,
``creative.federation.golden_media_execute``, executes
``NAGAR-GOLDEN-MEDIA-PIPELINE-V1`` with the caller's parameters inside a
queue-owned durable workspace, and one verifier re-measures the delivered
artifact set from disk before the queue may mark the job ``COMPLETED``.

Three properties are deliberate:

* **the workspace outlives the request.**  The handler writes under the
  ``workspace_root`` the producer minted from the request fingerprint and never
  removes a successful run, so the verified bytes are still on disk when the
  status route reads the job back.  Only a *failed* attempt's own run directory
  is removed — nothing that a sealed verdict ever covered.
* **the claim is re-measured, not trusted.**  ``jobs.verification.verify_artifact``
  re-reads every delivered file: containment inside the run's workspace, size,
  a recomputed ``sha256:`` digest, and the artifact dialect (the delivery
  manifest must still parse as an OTIO document, the caption track must still
  satisfy the SubRip timing grammar).
* **no new authority.**  The keyring is ``self_check_keyring()`` — a
  deterministic, non-secret ring — so the sealed passport is integrity evidence,
  never a production trust anchor, and this lane adds no tenant, signing,
  publisher or queue authority.

Failure semantics are the repository's own: an unusable payload answers the
typed ``{"success": False, "error_code": ...}`` dialect (a FAILED job), and a
pipeline refusal raises so the queue classifies and persists it.  There is no
path in which a missing or altered artifact reaches ``COMPLETED``.
"""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from nexus_ai_agent.jobs.verification import (
    REASON_NO_CLAIM,
    ArtifactClaim,
    ArtifactClaimError,
    VerificationOutcome,
    verify_artifact,
)

if TYPE_CHECKING:
    from nexus_ai_agent.connect.key_provider import KeyProvider
    from nexus_ai_agent.creative.federation.golden_pipelines import GoldenPipelineResult

#: Job type of the parameterised golden media run.
FEDERATION_GOLDEN_MEDIA_JOB_TYPE = "creative.federation.golden_media_execute"

#: Typed failure codes (job-failure dialect, never locale keys).
FEDERATION_MEDIA_INVALID_PAYLOAD = "federation_media_invalid_payload"
FEDERATION_MEDIA_ARTIFACT_SET_UNUSABLE = "federation_media_artifact_set_unusable"

#: Verification reason codes (persisted as ``verification_failed:<code>``).
REASON_FEDERATION_SEAL = "federation_seal_not_pass"
REASON_FEDERATION_SEALED_DIGEST = "federation_sealed_digest_mismatch"
REASON_FEDERATION_ARTIFACT_SET = "federation_artifact_set_incomplete"

#: The node whose output is the sealed delivery artifact of the V1 pipeline.
DELIVERY_NODE = "delivery"
#: Nodes whose outputs travel with it and must survive as well.
SIBLING_NODES: tuple[tuple[str, str], ...] = (
    ("master_audio", "binary"),
    ("caption", "srt"),
)

#: Bounds shared with the HTTP validator (``api/studio_federation.py``); the
#: handler re-checks them because a payload can be written by any producer.
_MIN_FRAME_COUNT = 6
_MAX_FRAME_COUNT = 600
_MIN_LOUDNESS_LUFS = -40.0
_MAX_LOUDNESS_LUFS = -5.0
_MAX_IDENTIFIER_LENGTH = 128


class InvalidGoldenMediaPayload(ValueError):
    """The stored payload cannot address a golden media run."""


@dataclass(frozen=True)
class GoldenMediaExecutionRequest:
    """One validated golden media request, read from the durable payload."""

    workspace_root: Path
    project_id: str
    tenant_id: str
    base_revision_id: str
    target_loudness_lufs: float
    frame_count: int
    request_fingerprint: str

    @classmethod
    def parse(cls, payload: Mapping[str, object]) -> GoldenMediaExecutionRequest:
        raw_root = payload.get("workspace_root")
        if not isinstance(raw_root, str) or not raw_root.strip():
            raise InvalidGoldenMediaPayload("workspace_root must be a non-empty string")
        workspace_root = Path(raw_root)
        if not workspace_root.is_absolute():
            raise InvalidGoldenMediaPayload("workspace_root must be an absolute path")

        fingerprint = payload.get("request_fingerprint")
        if not isinstance(fingerprint, str) or not fingerprint.strip():
            raise InvalidGoldenMediaPayload("request_fingerprint must be a non-empty string")
        # The producer mints ``<artifact root>/federation/<fingerprint>``; a root
        # named anything else is not this request's workspace, whatever the row says.
        if workspace_root.name != fingerprint.strip():
            raise InvalidGoldenMediaPayload(
                "workspace_root must be scoped to the request fingerprint"
            )

        loudness = payload.get("target_loudness_lufs")
        if isinstance(loudness, bool) or not isinstance(loudness, (int, float)):
            raise InvalidGoldenMediaPayload("target_loudness_lufs must be a number")
        if not _MIN_LOUDNESS_LUFS <= float(loudness) <= _MAX_LOUDNESS_LUFS:
            raise InvalidGoldenMediaPayload("target_loudness_lufs is out of range")

        frame_count = payload.get("frame_count")
        if isinstance(frame_count, bool) or not isinstance(frame_count, int):
            raise InvalidGoldenMediaPayload("frame_count must be an integer")
        if not _MIN_FRAME_COUNT <= frame_count <= _MAX_FRAME_COUNT:
            raise InvalidGoldenMediaPayload("frame_count is out of range")

        return cls(
            workspace_root=workspace_root,
            project_id=_identifier(payload, "project_id"),
            tenant_id=_identifier(payload, "tenant_id"),
            base_revision_id=_identifier(payload, "base_revision_id"),
            target_loudness_lufs=float(loudness),
            frame_count=frame_count,
            request_fingerprint=fingerprint.strip(),
        )


def _identifier(payload: Mapping[str, object], name: str) -> str:
    value = payload.get(name)
    if (
        not isinstance(value, str)
        or not value
        or len(value) > _MAX_IDENTIFIER_LENGTH
        or not value.strip()
    ):
        raise InvalidGoldenMediaPayload(f"{name} must be a non-empty identifier")
    return value


async def federation_golden_media_execute_job(
    payload: dict[str, object],
) -> dict[str, object]:
    """Run ``NAGAR-GOLDEN-MEDIA-PIPELINE-V1`` and claim its delivered artifact set.

    The pipeline is synchronous and CPU/IO-bound, so it runs on a worker thread —
    the queue's event loop is never blocked by a render.  Each execution gets its
    own ``run-<uuid>`` directory under the producer-minted workspace root: the
    federation ledger refuses a duplicate ``job_id``, so a retry must not reuse a
    previous run's directory, and an older run's verified bytes must never be
    overwritten by a newer attempt.
    """
    try:
        request = GoldenMediaExecutionRequest.parse(payload)
    except InvalidGoldenMediaPayload as error:
        return {
            "success": False,
            "error_code": FEDERATION_MEDIA_INVALID_PAYLOAD,
            "reason": str(error),
        }

    from nexus_ai_agent.creative.federation.self_check import self_check_keyring

    keyring = self_check_keyring()
    run_root = request.workspace_root / f"run-{uuid4().hex}"
    try:
        result = await asyncio.to_thread(_execute, request, run_root, keyring)
    except Exception:
        # The pipeline refused: no sealed artifact exists for this attempt, so
        # its own run directory is the only thing worth removing.  A
        # cancellation is deliberately NOT handled here — the worker thread is
        # still writing, and deleting a directory under a live writer is worse
        # than a stray run directory that no result points at.
        shutil.rmtree(run_root, ignore_errors=True)
        raise
    try:
        return _artifact_claims(request, result)
    except GoldenMediaArtifactSetError as error:
        # A sealed verdict whose durable bytes do not agree with it is a job
        # failure with a stable code, not an unclassified crash.  The run
        # directory is kept: it is the only evidence of the disagreement.
        return {
            "success": False,
            "error_code": FEDERATION_MEDIA_ARTIFACT_SET_UNUSABLE,
            "reason": str(error),
            "run_root": str(run_root),
        }


def _execute(
    request: GoldenMediaExecutionRequest, run_root: Path, keyring: KeyProvider
) -> GoldenPipelineResult:
    """The blocking pipeline call (runs on a worker thread)."""
    from nexus_ai_agent.creative.federation.golden_pipelines import (
        mint_approval_token,
        run_golden_media_pipeline_v1,
    )

    execution_id = f"{request.request_fingerprint[:16]}-{run_root.name}"
    return run_golden_media_pipeline_v1(
        workspace_root=run_root,
        keyring=keyring,
        project_id=request.project_id,
        tenant_id=request.tenant_id,
        base_revision_id=request.base_revision_id,
        target_loudness_lufs=request.target_loudness_lufs,
        frame_count=request.frame_count,
        job_id=execution_id,
        approver=lambda dag: mint_approval_token(
            keyring,
            project_id=request.project_id,
            base_revision_id=request.base_revision_id,
            dag_digest=dag.dag_digest,
        ),
    )


def _artifact_claims(
    request: GoldenMediaExecutionRequest, result: GoldenPipelineResult
) -> dict[str, object]:
    """The handler's claim: the durable artifact set plus the sealed verdict.

    ``bundle.artifact_path`` names the *staging* candidate, which is exactly the
    file a cleanup would remove, so the claim points at the durable
    ``workspace.assets`` copy instead.  The measured digest of that copy is
    compared with the digest the pipeline sealed: if the two ever disagree the
    job fails here rather than publishing a passport for bytes it cannot find.
    """
    from nexus_ai_agent.creative.federation.adapters import OP_PACK_DELIVERY
    from nexus_ai_agent.creative.federation.contracts import (
        jsonable_value,
        read_regular_file,
        sha256_hex,
    )
    from nexus_ai_agent.creative.federation.self_check import SELF_CHECK_KEY_ID

    assets = dict(result.asset_paths)
    missing = [node for node in (DELIVERY_NODE, *(node for node, _ in SIBLING_NODES))]
    missing = [node for node in missing if not assets.get(node)]
    if missing:
        raise GoldenMediaArtifactSetError(
            f"the pipeline published no durable asset for {', '.join(sorted(missing))}"
        )

    delivered = Path(assets[DELIVERY_NODE])
    delivered_bytes = read_regular_file(delivered)
    measured_digest = sha256_hex(delivered_bytes)
    sealed_digest = str(result.bundle.artifact_digest)
    if measured_digest != sealed_digest:
        raise GoldenMediaArtifactSetError(
            "the durable delivery asset does not match the digest the pipeline sealed"
        )

    artifact_set: list[dict[str, object]] = []
    for node, kind in SIBLING_NODES:
        path = Path(assets[node])
        data = read_regular_file(path)
        artifact_set.append(
            {
                "artifact_path": str(path),
                "artifact_kind": kind,
                "sha256": f"sha256:{sha256_hex(data)}",
                "size_bytes": len(data),
                "output_asset_id": node,
            }
        )

    return {
        "pipeline": result.pipeline,
        "verdict": result.report.verdict.value,
        "dag_digest": result.dag_digest,
        "passport_digest": result.bundle.passport.passport_digest,
        "merkle_root": result.report.merkle_root,
        "federation_execution_id": result.job_id,
        "sealed_artifact_digest": sealed_digest,
        "artifact_path": str(delivered),
        "artifact_kind": "otio",
        "sha256": f"sha256:{measured_digest}",
        "size_bytes": len(delivered_bytes),
        "operation": OP_PACK_DELIVERY,
        "output_asset_id": DELIVERY_NODE,
        "artifact_set": artifact_set,
        "project_id": request.project_id,
        "tenant_id": request.tenant_id,
        "base_revision_id": request.base_revision_id,
        "request_fingerprint": request.request_fingerprint,
        "signing_key_id": SELF_CHECK_KEY_ID,
        "node_digests": jsonable_value(result.node_digests),
        "telemetry": jsonable_value(result.telemetry),
    }


class GoldenMediaArtifactSetError(RuntimeError):
    """The pipeline returned a sealed verdict but no usable durable artifact set."""


def federation_golden_media_execute_verifier(
    payload: dict[str, object], result: dict[str, object]
) -> VerificationOutcome:
    """Re-measure the delivered artifact set the handler claims (reads, never trusts).

    The primary claim is the sealed delivery manifest; the mastered audio and the
    caption track travel with it and are re-measured too, so a job cannot be
    ``COMPLETED`` on a passport whose referenced files were lost.  Every path is
    contained in the run's own workspace root (``outside_expected_root``
    otherwise), every digest is recomputed from the bytes on disk, and the
    artifact dialects are re-decoded.
    """
    if result.get("success") is False and "error_code" in result:
        return _typed_failure_refusal(result)

    verdict = result.get("verdict")
    if verdict != "PASS":
        return VerificationOutcome(
            ok=False,
            reason_code=REASON_FEDERATION_SEAL,
            summary={"status": "failed", "verdict": verdict},
        )
    sealed_digest = result.get("sealed_artifact_digest")
    if not isinstance(sealed_digest, str) or not sealed_digest:
        return VerificationOutcome(
            ok=False,
            reason_code=REASON_NO_CLAIM,
            summary={"status": "failed", "sealed_artifact_digest": sealed_digest},
        )

    raw_root = payload.get("workspace_root")
    expected_root = Path(raw_root) if isinstance(raw_root, str) and raw_root else None
    if expected_root is None:
        return VerificationOutcome(
            ok=False,
            reason_code=REASON_NO_CLAIM,
            summary={"status": "failed", "workspace_root": raw_root},
        )

    try:
        primary = ArtifactClaim.from_handler_result(dict(result), default_kind="otio")
    except ArtifactClaimError as error:
        return VerificationOutcome(
            ok=False,
            reason_code=REASON_NO_CLAIM,
            summary={"status": "failed", "detail": str(error)},
        )

    primary_outcome = verify_artifact(primary, expected_root=expected_root)
    if not primary_outcome.ok:
        return primary_outcome

    # The queue's own proof that the bytes on disk are the bytes the pipeline
    # sealed: the handler's claim is not evidence, this comparison is.
    measured = primary_outcome.summary.get("sha256")
    if measured != f"sha256:{sealed_digest}":
        return VerificationOutcome(
            ok=False,
            reason_code=REASON_FEDERATION_SEALED_DIGEST,
            summary={
                "status": "failed",
                "reason_code": REASON_FEDERATION_SEALED_DIGEST,
                "sealed_artifact_digest": sealed_digest,
                "measured_sha256": measured,
            },
        )

    claimed_set = result.get("artifact_set")
    if not isinstance(claimed_set, (list, tuple)) or not claimed_set:
        return VerificationOutcome(
            ok=False,
            reason_code=REASON_FEDERATION_ARTIFACT_SET,
            summary={"status": "failed", "artifact_set": claimed_set},
        )

    siblings: list[dict[str, object]] = []
    for entry in claimed_set:
        if not isinstance(entry, Mapping):
            return VerificationOutcome(
                ok=False,
                reason_code=REASON_FEDERATION_ARTIFACT_SET,
                summary={"status": "failed", "entry": str(entry)[:200]},
            )
        try:
            claim = ArtifactClaim.from_handler_result(dict(entry), default_kind="binary")
        except ArtifactClaimError as error:
            return VerificationOutcome(
                ok=False,
                reason_code=REASON_FEDERATION_ARTIFACT_SET,
                summary={"status": "failed", "detail": str(error)},
            )
        outcome = verify_artifact(claim, expected_root=expected_root)
        if not outcome.ok:
            return outcome
        siblings.append(
            {
                "output_asset_id": claim.output_asset_id,
                "artifact_kind": claim.kind,
                "sha256": claim.sha256,
                "size_bytes": claim.size_bytes,
            }
        )

    return VerificationOutcome(
        ok=True,
        reason_code=None,
        summary={
            **primary_outcome.summary,
            "status": "verified",
            "job_type": FEDERATION_GOLDEN_MEDIA_JOB_TYPE,
            "verdict": verdict,
            "dag_digest": result.get("dag_digest"),
            "passport_digest": result.get("passport_digest"),
            "sealed_artifact_digest": sealed_digest,
            "artifact_set": siblings,
        },
    )


def _typed_failure_refusal(result: Mapping[str, object]) -> VerificationOutcome:
    """A typed failure that reached a verifier is refused (never ``COMPLETED``)."""
    return VerificationOutcome(
        ok=False,
        reason_code="typed_user_failure",
        summary={
            "status": "failed",
            "reason_code": "typed_user_failure",
            "error_code": result.get("error_code"),
        },
    )


__all__ = [
    "DELIVERY_NODE",
    "FEDERATION_MEDIA_ARTIFACT_SET_UNUSABLE",
    "FEDERATION_GOLDEN_MEDIA_JOB_TYPE",
    "FEDERATION_MEDIA_INVALID_PAYLOAD",
    "GoldenMediaArtifactSetError",
    "GoldenMediaExecutionRequest",
    "InvalidGoldenMediaPayload",
    "REASON_FEDERATION_ARTIFACT_SET",
    "REASON_FEDERATION_SEAL",
    "REASON_FEDERATION_SEALED_DIGEST",
    "SIBLING_NODES",
    "federation_golden_media_execute_job",
    "federation_golden_media_execute_verifier",
]
