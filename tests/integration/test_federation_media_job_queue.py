"""The golden media lane end to end through the real durable queue.

This is the proof the federation never had: a job admitted with a payload alone
is drained by the canonical worker, executes ``NAGAR-GOLDEN-MEDIA-PIPELINE-V1``,
and reaches ``COMPLETED`` **only** because the queue's own verifier re-measured
the delivered artifact set on disk.  Nothing here stubs the pipeline, the
verifier, the queue or the artifact: the bytes are real and the assertions read
them back from the filesystem after the job finished.

The last two tests are the negative half, which matters more than the happy
path: an unusable payload is classified as a terminal failure, and a job whose
artifact is destroyed between execution and verification can never be
``COMPLETED``.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from nexus_ai_agent.adapters.in_process_job_queue import (
    InProcessJobQueue,
    default_artifact_verifiers,
)
from nexus_ai_agent.application.ports.job_queue import JobStatus
from nexus_ai_agent.creative.federation.media_jobs import (
    FEDERATION_GOLDEN_MEDIA_JOB_TYPE,
    FEDERATION_MEDIA_INVALID_PAYLOAD,
)
from nexus_ai_agent.jobs.failure_semantics import parse_typed_failure_error
from nexus_ai_agent.worker import default_job_handlers

_FINGERPRINT = "b" * 64
_TERMINAL = {
    JobStatus.COMPLETED,
    JobStatus.FAILED_TERMINAL,
    JobStatus.FAILED_RETRYABLE,
}


def _payload(workspace_root: Path, **overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "workspace_root": str(workspace_root),
        "project_id": "project-return-protocol",
        "tenant_id": "tenant-nexus",
        "base_revision_id": "rev-0001",
        "target_loudness_lufs": -16.0,
        "frame_count": 6,
        "request_fingerprint": _FINGERPRINT,
    }
    payload.update(overrides)
    return payload


async def _queue(tmp_path: Path) -> InProcessJobQueue:
    queue = InProcessJobQueue(
        tmp_path / "queue.sqlite3",
        handlers=default_job_handlers(),
        artifact_verifiers=default_artifact_verifiers(),
    )
    await queue.acquire_ownership()
    return queue


async def _await_terminal(queue: InProcessJobQueue, job_id: str) -> JobStatus:
    status = await queue.get_status(job_id)
    for _ in range(400):
        status = await queue.get_status(job_id)
        if status in _TERMINAL:
            return status
        await asyncio.sleep(0.02)
    raise AssertionError(f"job {job_id} never reached a terminal status (last: {status})")


@pytest.mark.asyncio
async def test_a_queued_golden_media_run_completes_with_a_verified_artifact(
    tmp_path: Path,
) -> None:
    queue = await _queue(tmp_path)
    try:
        job_id = await queue.enqueue(
            job_type=FEDERATION_GOLDEN_MEDIA_JOB_TYPE,
            idempotency_key="federation-media:test-1",
            payload=_payload(tmp_path / "workspace" / _FINGERPRINT),
        )
        assert await _await_terminal(queue, job_id) == JobStatus.COMPLETED

        facts = await queue.get_job_facts_async(job_id)
        assert facts is not None
        assert facts.verification is not None
        assert facts.verification["status"] == "verified"
        assert facts.verification["verdict"] == "PASS"
        assert facts.result is not None
        assert facts.result["verdict"] == "PASS"

        # The verified bytes are still on disk after the job finished: the
        # artifact outlived the attempt that produced it.
        claimed = Path(str(facts.result["artifact_path"]))
        assert claimed.is_file()
        assert facts.verification["sha256"] == facts.result["sha256"]
        assert facts.verification["size_bytes"] == claimed.stat().st_size
        assert {entry["output_asset_id"] for entry in facts.verification["artifact_set"]} == {
            "master_audio",
            "caption",
        }
    finally:
        await queue.shutdown()


@pytest.mark.asyncio
async def test_the_same_request_is_admitted_once(tmp_path: Path) -> None:
    """A redelivered submission must not start a second render."""
    queue = await _queue(tmp_path)
    try:
        payload = _payload(tmp_path / "workspace" / _FINGERPRINT)
        first = await queue.enqueue(
            job_type=FEDERATION_GOLDEN_MEDIA_JOB_TYPE,
            idempotency_key="federation-media:same",
            payload=payload,
        )
        second = await queue.enqueue(
            job_type=FEDERATION_GOLDEN_MEDIA_JOB_TYPE,
            idempotency_key="federation-media:same",
            payload=payload,
        )
        assert second == first
    finally:
        await queue.shutdown()


@pytest.mark.asyncio
async def test_an_unusable_payload_is_a_terminal_failure_not_a_retry(tmp_path: Path) -> None:
    queue = await _queue(tmp_path)
    try:
        job_id = await queue.enqueue(
            job_type=FEDERATION_GOLDEN_MEDIA_JOB_TYPE,
            idempotency_key="federation-media:bad",
            payload=_payload(tmp_path / "workspace" / _FINGERPRINT, frame_count=2),
        )
        assert await _await_terminal(queue, job_id) == JobStatus.FAILED_TERMINAL
        facts = await queue.get_job_facts_async(job_id)
        assert facts is not None
        # The typed dialect survives into the row: the code is recoverable, so
        # the notifier can translate it and the audit chain can read it.
        assert parse_typed_failure_error(facts.error) == FEDERATION_MEDIA_INVALID_PAYLOAD
        assert facts.result is not None
        assert facts.result["error_code"] == FEDERATION_MEDIA_INVALID_PAYLOAD
        assert facts.attempt == 1, "a terminal payload refusal must not be retried"
    finally:
        await queue.shutdown()


@pytest.mark.asyncio
async def test_a_destroyed_artifact_can_never_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Execution success is not job success: verification owns the verdict.

    The handler is wrapped so the delivered manifest is deleted immediately
    after the pipeline returns — exactly the race a cleanup-in-``finally``
    would create.  The job must fail, and no verified artifact may be reported.
    """
    from nexus_ai_agent.creative.federation import media_jobs

    real_claims = media_jobs._artifact_claims

    def _claims_then_destroy(request, result):
        claims = real_claims(request, result)
        Path(str(claims["artifact_path"])).unlink()
        return claims

    monkeypatch.setattr(media_jobs, "_artifact_claims", _claims_then_destroy)

    queue = await _queue(tmp_path)
    try:
        job_id = await queue.enqueue(
            job_type=FEDERATION_GOLDEN_MEDIA_JOB_TYPE,
            idempotency_key="federation-media:destroyed",
            payload=_payload(tmp_path / "workspace" / _FINGERPRINT),
        )
        status = await _await_terminal(queue, job_id)
        assert status != JobStatus.COMPLETED
        facts = await queue.get_job_facts_async(job_id)
        assert facts is not None
        assert facts.error == "verification_failed:missing_artifact"
        assert facts.verification is None, "a refused attempt has no verified block"
    finally:
        await queue.shutdown()
