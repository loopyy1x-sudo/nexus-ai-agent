"""Studio API audio submission: typed body, Level C digest, one handoff.

The HTTP route is a thin wrapper; what matters is proven here:

* the submission model accepts exactly one operation's parameters (``trim``
  keeps its historical shape; audio operations take no trim points);
* ``normalize`` is admitted only with ``confirmed: true`` **and** a
  ``confirmation_digest`` over this exact project, source digest, profile and
  resolved targets — a mismatch is a typed refusal before anything is enqueued;
* every admitted audio job travels the SAME canonical handoff as ``trim``
  (schema 2 payload, one queue), with the audio intent operation;
* the idempotency key is derived from the request, so a replay is one job.
"""

from __future__ import annotations

import asyncio
import hashlib
from typing import Any

import pytest
from pydantic import ValidationError

from nexus_ai_agent.nagar.creative.handoff import (
    AUDIO_BEATS_SURFACE_OPERATION,
    AUDIO_NORMALIZE_SURFACE_OPERATION,
    DEFAULT_DENOISE_STRENGTH,
)
from nexus_ai_agent.product.studio_submit import (
    StudioCanonicalFacts,
    StudioRenderSubmission,
    StudioRenderSubmissionService,
    StudioSubmissionRefused,
    confirmation_digest_for,
)

PRINCIPAL = "prn_" + "1" * 32
BINDING = "cbn_" + "a" * 64
PROJECT = "project-alpha"
DIGEST = hashlib.sha256(b"staged-bytes").hexdigest()


class _Queue:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def enqueue(self, *, job_type: str, idempotency_key: str, payload: dict[str, Any]) -> str:
        self.calls.append(
            {"job_type": job_type, "idempotency_key": idempotency_key, "payload": payload}
        )
        return f"job-{len(self.calls)}"

    async def get_job_facts_async(self, job_id: str) -> Any:
        return type("Facts", (), {"attempt": 1, "status": "pending"})()


def _service(queue: _Queue) -> StudioRenderSubmissionService:
    return StudioRenderSubmissionService(
        queue,  # type: ignore[arg-type]
        StudioCanonicalFacts(principal_id=PRINCIPAL, channel_binding_id=BINDING),
    )


def _submission(**overrides: Any) -> StudioRenderSubmission:
    base: dict[str, Any] = {
        "operation": "beats",
        "workspace_dir": "/tmp/creative_abcdef123456",
        "input_path": "/tmp/creative_abcdef123456/input-x.wav",
        "media_duration_us": 4_000_000,
        "input_sha256": DIGEST,
    }
    base.update(overrides)
    return StudioRenderSubmission.model_validate(base)


def _normalize(**overrides: Any) -> StudioRenderSubmission:
    targets = (-14.0, -1.0, 11.0)
    base: dict[str, Any] = {
        "operation": "normalize",
        "workspace_dir": "/tmp/creative_abcdef123456",
        "input_path": "/tmp/creative_abcdef123456/input-x.wav",
        "media_duration_us": 4_000_000,
        "input_sha256": DIGEST,
        "profile": "nagar_streaming_preset",
        "confirmed": True,
        "confirmation_digest": confirmation_digest_for(
            project_id=PROJECT,
            input_sha256=DIGEST,
            profile="nagar_streaming_preset",
            targets=targets,
        ),
    }
    base.update(overrides)
    return StudioRenderSubmission.model_validate(base)


# --------------------------------------------------------------------------- #
# body shape
# --------------------------------------------------------------------------- #


def test_trim_keeps_its_historical_shape() -> None:
    submission = StudioRenderSubmission.model_validate(
        {
            "operation": "trim",
            "in_point_us": 0,
            "out_point_us": 1_000_000,
            "workspace_dir": "/tmp/creative_abcdef123456",
            "input_path": "/tmp/creative_abcdef123456/input.mp4",
            "media_duration_us": 2_000_000,
        }
    )
    assert submission.in_point_us == 0
    with pytest.raises(ValidationError):
        StudioRenderSubmission.model_validate(
            {
                "operation": "trim",
                "workspace_dir": "/tmp/creative_abcdef123456",
                "input_path": "/tmp/creative_abcdef123456/input.mp4",
                "media_duration_us": 2_000_000,
            }
        )


def test_audio_operations_require_the_admitted_digest() -> None:
    with pytest.raises(ValidationError):
        StudioRenderSubmission.model_validate(
            {
                "operation": "beats",
                "workspace_dir": "/tmp/creative_abcdef123456",
                "input_path": "/tmp/creative_abcdef123456/input.wav",
                "media_duration_us": 4_000_000,
            }
        )


def test_audio_operations_take_no_trim_points() -> None:
    with pytest.raises(ValidationError):
        _submission(in_point_us=0, out_point_us=1_000_000)


def test_denoise_rejects_confirmation_and_targets() -> None:
    with pytest.raises(ValidationError):
        _submission(operation="denoise", confirmed=True)
    with pytest.raises(ValidationError):
        _submission(operation="denoise", target_lufs=-16.0)
    submission = _submission(operation="denoise", strength=0.9)
    assert submission.strength == 0.9


def test_normalize_requires_confirmation_and_digest() -> None:
    with pytest.raises(ValidationError):
        _normalize(confirmed=False)
    with pytest.raises(ValidationError):
        _normalize(confirmation_digest=None)


def test_locked_profile_takes_no_numeric_targets() -> None:
    with pytest.raises(ValidationError):
        _normalize(target_lufs=-16.0)


def test_custom_profile_requires_all_three_targets() -> None:
    with pytest.raises(ValidationError):
        _normalize(profile="custom")


# --------------------------------------------------------------------------- #
# confirmation digest
# --------------------------------------------------------------------------- #


def test_confirmation_digest_is_canonical_and_sensitive() -> None:
    targets = (-14.0, -1.0, 11.0)
    digest = confirmation_digest_for(
        project_id=PROJECT,
        input_sha256=DIGEST,
        profile="nagar_streaming_preset",
        targets=targets,
    )
    assert digest == confirmation_digest_for(
        project_id=PROJECT,
        input_sha256="sha256:" + DIGEST,
        profile="nagar_streaming_preset",
        targets=targets,
    )
    assert digest != confirmation_digest_for(
        project_id="project-beta",
        input_sha256=DIGEST,
        profile="nagar_streaming_preset",
        targets=targets,
    )
    assert digest != confirmation_digest_for(
        project_id=PROJECT,
        input_sha256="b" * 64,
        profile="nagar_streaming_preset",
        targets=targets,
    )
    assert digest != confirmation_digest_for(
        project_id=PROJECT,
        input_sha256=DIGEST,
        profile="nagar_streaming_preset",
        targets=(-16.0, -1.0, 11.0),
    )


# --------------------------------------------------------------------------- #
# service: one handoff, one queue
# --------------------------------------------------------------------------- #


def test_confirmed_normalize_is_admitted_with_schema_two() -> None:
    queue = _Queue()
    result = asyncio.run(_service(queue).submit(project_id=PROJECT, submission=_normalize()))
    assert result["operation"] == AUDIO_NORMALIZE_SURFACE_OPERATION
    assert result["canonical_operation"] == "audio.normalize_loudness"
    assert result["command"] == "audio"
    assert len(queue.calls) == 1
    payload = queue.calls[0]["payload"]
    assert payload["schema_version"] == 2
    assert payload["command"] == "audio"
    assert payload["operation"] == AUDIO_NORMALIZE_SURFACE_OPERATION
    assert payload["args"] == ["nagar_streaming_preset", "confirm"]
    assert payload["intent"]["operation"] == "audio.normalize_loudness"
    assert payload["intent"]["input"]["confirmed"] is True
    assert payload["principal_id"] == PRINCIPAL
    assert payload["project_id"] == PROJECT


def test_wrong_confirmation_digest_is_refused_before_enqueue() -> None:
    queue = _Queue()
    submission = _normalize(confirmation_digest="0" * 64)
    with pytest.raises(StudioSubmissionRefused) as refused:
        asyncio.run(_service(queue).submit(project_id=PROJECT, submission=submission))
    assert refused.value.reason == "invalid_request"
    assert queue.calls == []


def test_custom_profile_is_admitted_with_its_own_targets() -> None:
    targets = (-16.0, -1.5, 9.0)
    queue = _Queue()
    submission = _normalize(
        profile="custom",
        target_lufs=targets[0],
        true_peak_db=targets[1],
        target_lra_lu=targets[2],
        confirmation_digest=confirmation_digest_for(
            project_id=PROJECT, input_sha256=DIGEST, profile="custom", targets=targets
        ),
    )
    asyncio.run(_service(queue).submit(project_id=PROJECT, submission=submission))
    payload = queue.calls[0]["payload"]
    assert payload["args"] == ["custom", "-16.0", "-1.5", "9.0", "confirm"]
    assert payload["intent"]["input"]["target_lufs"] == -16.0


def test_beats_and_denoise_travel_the_same_handoff() -> None:
    queue = _Queue()
    service = _service(queue)
    asyncio.run(service.submit(project_id=PROJECT, submission=_submission(operation="beats")))
    asyncio.run(
        service.submit(
            project_id=PROJECT,
            submission=_submission(operation="denoise", strength=0.3, preserve_speech=False),
        )
    )
    beats, denoise = queue.calls
    assert beats["payload"]["intent"]["operation"] == "audio.detect_beats"
    assert beats["payload"]["args"] == []
    assert denoise["payload"]["intent"]["operation"] == "audio.remove_noise"
    assert denoise["payload"]["args"] == ["0.3", "nospeech"]
    assert denoise["payload"]["intent"]["input"]["strength"] == 0.3


def test_denoise_defaults_to_the_pack_strength() -> None:
    queue = _Queue()
    asyncio.run(
        _service(queue).submit(project_id=PROJECT, submission=_submission(operation="denoise"))
    )
    assert queue.calls[0]["payload"]["intent"]["input"]["strength"] == DEFAULT_DENOISE_STRENGTH


def test_replay_derives_the_same_idempotency_key() -> None:
    queue = _Queue()
    service = _service(queue)
    submission = _submission(operation="beats")
    asyncio.run(service.submit(project_id=PROJECT, submission=submission))
    asyncio.run(service.submit(project_id=PROJECT, submission=submission))
    assert queue.calls[0]["idempotency_key"] == queue.calls[1]["idempotency_key"]


def test_trim_still_uses_the_same_canonical_lane() -> None:
    queue = _Queue()
    submission = StudioRenderSubmission.model_validate(
        {
            "operation": "trim",
            "in_point_us": 0,
            "out_point_us": 1_000_000,
            "workspace_dir": "/tmp/creative_abcdef123456",
            "input_path": "/tmp/creative_abcdef123456/input.mp4",
            "media_duration_us": 2_000_000,
            "input_sha256": DIGEST,
        }
    )
    result = asyncio.run(_service(queue).submit(project_id=PROJECT, submission=submission))
    assert result["canonical_operation"] == "timeline.trim"
    assert queue.calls[0]["payload"]["intent"]["operation"] == "timeline.trim"


def test_identity_unavailable_refuses_everything() -> None:
    service = StudioRenderSubmissionService(_Queue(), None)  # type: ignore[arg-type]
    with pytest.raises(StudioSubmissionRefused) as refused:
        asyncio.run(
            service.submit(
                project_id=PROJECT, submission=_submission(operation=AUDIO_BEATS_SURFACE_OPERATION)
            )
        )
    assert refused.value.reason == "identity_unavailable"
