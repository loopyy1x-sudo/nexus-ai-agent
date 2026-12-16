"""The federation submission surface: admit a run, then read the durable row.

Two things are pinned here and nothing else: the route **enqueues** instead of
executing (the response is a job id, not a verdict), and the read route reports
artifact facts only from the queue's verification block.  The queue is a real
``InProcessJobQueue`` on a temporary database, so the row the first route writes
is the row the second route reads back.

Draining a job and proving the verified projection is
``tests/integration/test_federation_media_job_queue.py``'s job; here the row is
deliberately never executed, which is exactly the state a fresh submission is in.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException

from nexus_ai_agent.adapters.in_process_job_queue import InProcessJobQueue
from nexus_ai_agent.api import studio_federation_queue as surface
from nexus_ai_agent.application.ports.job_queue import JobStatus

_JOB_TYPE = "creative.federation.golden_media_execute"


class _Request:
    """The slice of ``starlette.Request`` the route actually reads.

    Header lookup is case-insensitive, exactly like ``starlette.datastructures.
    Headers``: a caller may spell ``Idempotency-Key`` or ``idempotency-key``.
    """

    def __init__(self, headers: dict[str, str] | None = None) -> None:
        self.headers = {key.lower(): value for key, value in (headers or {}).items()}


class _Registry:
    def __init__(self, queue: InProcessJobQueue) -> None:
        self.queue = queue


def _body(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "pipeline": "NAGAR-GOLDEN-MEDIA-PIPELINE-V1",
        "project_id": "project-return-protocol",
        "tenant_id": "tenant-nexus",
        "base_revision_id": "rev-0001",
        "target_loudness_lufs": -16.0,
        "frame_count": 6,
    }
    body.update(overrides)
    return body


@pytest.fixture()
def queue(tmp_path: Path) -> InProcessJobQueue:
    """A real durable queue with no handlers: rows are admitted, never executed."""
    return InProcessJobQueue(tmp_path / "queue.sqlite3", artifact_verifiers={})


@pytest.fixture()
def wired(queue: InProcessJobQueue, monkeypatch: pytest.MonkeyPatch) -> InProcessJobQueue:
    monkeypatch.setattr("nexus_ai_agent.api.app.get_creative_registry", lambda: _Registry(queue))
    return queue


def _submit(request: _Request, payload: dict[str, object]) -> dict[str, Any]:
    response = asyncio.run(surface.submit_golden_media_job(request, payload))
    assert response.status_code == 202
    return json.loads(response.body)


# --------------------------------------------------------------------------- #
# submission
# --------------------------------------------------------------------------- #
def test_submission_answers_202_with_a_job_id_and_no_verdict(wired: InProcessJobQueue) -> None:
    body = _submit(_Request({"x-nexus-tenant": "tenant-nexus"}), _body())
    assert set(body) == {"job_id", "status", "pipeline", "request_fingerprint", "state_url"}
    assert body["state_url"] == f"/api/studio/v2/federation/jobs/{body['job_id']}"
    assert body["status"] != JobStatus.COMPLETED.value


def test_submission_writes_a_durable_row_the_worker_can_drain(
    wired: InProcessJobQueue,
) -> None:
    """The admitted payload is complete: it needs no in-memory context to run."""
    body = _submit(_Request(), _body())
    facts = asyncio.run(wired.get_job_facts_async(body["job_id"]))
    assert facts is not None
    assert facts.job_type == _JOB_TYPE
    payload = facts.payload
    assert payload["pipeline"] == "NAGAR-GOLDEN-MEDIA-PIPELINE-V1"
    assert payload["project_id"] == "project-return-protocol"
    assert payload["tenant_id"] == "tenant-nexus"
    assert payload["base_revision_id"] == "rev-0001"
    assert payload["frame_count"] == 6
    assert payload["request_fingerprint"] == body["request_fingerprint"]
    # A worker in another process must be able to find the workspace from the
    # row alone: absolute, and scoped to this request's fingerprint.
    assert Path(str(payload["workspace_root"])).is_absolute()
    assert str(payload["workspace_root"]).endswith(str(body["request_fingerprint"]))


def test_an_identical_submission_addresses_the_same_workspace(
    wired: InProcessJobQueue,
) -> None:
    """The fingerprint is the request identity: a retry cannot fork the workspace."""
    first = _submit(_Request(), _body())
    second = _submit(_Request(), _body())
    assert first["request_fingerprint"] == second["request_fingerprint"]


def test_a_different_request_gets_a_different_fingerprint(wired: InProcessJobQueue) -> None:
    first = _submit(_Request(), _body())
    second = _submit(_Request(), _body(frame_count=12))
    assert first["request_fingerprint"] != second["request_fingerprint"]


def test_the_derived_idempotency_key_names_the_request() -> None:
    """Without a header the key *is* the fingerprint: identical input, one job."""
    derived = surface._idempotency_key(_Request(), "f" * 64)
    assert derived == f"federation-media:{'f' * 64}"


def test_a_supplied_idempotency_key_wins_over_the_derived_one() -> None:
    supplied = surface._idempotency_key(_Request({"Idempotency-Key": " window-a "}), "f" * 64)
    assert supplied == "window-a"


def test_an_empty_idempotency_key_is_refused() -> None:
    with pytest.raises(HTTPException) as exc:
        surface._idempotency_key(_Request({"Idempotency-Key": "  "}), "f" * 64)
    assert exc.value.status_code == 400
    assert exc.value.detail == "invalid_idempotency_key"


def test_an_overlong_idempotency_key_is_refused() -> None:
    with pytest.raises(HTTPException) as exc:
        surface._idempotency_key(_Request({"Idempotency-Key": "k" * 201}), "f" * 64)
    assert exc.value.status_code == 400
    assert exc.value.detail == "invalid_idempotency_key"


def test_an_invalid_body_is_refused_before_anything_is_enqueued(
    wired: InProcessJobQueue,
) -> None:
    with pytest.raises(HTTPException) as exc:
        asyncio.run(surface.submit_golden_media_job(_Request(), _body(pipeline="nope")))
    assert exc.value.status_code == 400
    assert exc.value.detail == "unsupported_pipeline"


def test_a_cross_tenant_submission_is_refused(wired: InProcessJobQueue) -> None:
    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            surface.submit_golden_media_job(_Request({"x-nexus-tenant": "tenant-other"}), _body())
        )
    assert exc.value.status_code == 403
    assert exc.value.detail == "tenant_mismatch"


# --------------------------------------------------------------------------- #
# reading it back
# --------------------------------------------------------------------------- #
def test_reading_a_job_without_a_verified_artifact_claims_nothing(
    wired: InProcessJobQueue,
) -> None:
    """Only the queue's verification block may produce artifact facts."""
    submitted = _submit(_Request(), _body())
    state = asyncio.run(surface.read_golden_media_job(submitted["job_id"]))
    assert state["artifact"] is None
    assert state["verdict"] is None
    assert state["sealed_artifact_digest"] is None
    assert state["job_id"] == submitted["job_id"]


def test_reading_an_unknown_job_is_404(wired: InProcessJobQueue) -> None:
    with pytest.raises(HTTPException) as exc:
        asyncio.run(surface.read_golden_media_job("0123456789abcdef"))
    assert exc.value.status_code == 404


def test_reading_another_lane_is_404(wired: InProcessJobQueue) -> None:
    """This surface exposes only the jobs it produces."""
    job_id = asyncio.run(
        wired.enqueue(
            job_type="creative_render",
            idempotency_key="other-lane",
            payload={"operations": []},
        )
    )
    with pytest.raises(HTTPException) as exc:
        asyncio.run(surface.read_golden_media_job(job_id))
    assert exc.value.status_code == 404


@pytest.mark.parametrize("job_id", ["", "has space", "x" * 129, "-leading"])
def test_a_malformed_job_id_is_400(wired: InProcessJobQueue, job_id: str) -> None:
    with pytest.raises(HTTPException) as exc:
        asyncio.run(surface.read_golden_media_job(job_id))
    assert exc.value.status_code == 400
    assert exc.value.detail == "invalid_job_id"


@pytest.mark.parametrize(
    "error",
    [
        "typed_failure:federation_media_invalid_payload",
        "verification_failed:missing_artifact",
        "promotion_failed:promotion_not_performed",
    ],
)
def test_a_typed_error_code_is_reported_as_is(error: str) -> None:
    assert surface._public_error(error) == error


@pytest.mark.parametrize(
    "error",
    [
        "FileNotFoundError: [Errno 2] No such file or directory: '/srv/secret/run-1/x.wav'",
        "no handler registered for job type creative.federation.golden_media_execute",
        "Traceback (most recent call last): ...",
        "",
        None,
    ],
)
def test_a_raw_error_is_never_forwarded_to_a_client(error: object) -> None:
    """A raw exception string can carry a path or an internal detail."""
    assert surface._public_error(error) in (None, "job_failed")


def test_reading_a_crashed_job_leaks_no_detail(wired: InProcessJobQueue) -> None:
    """The queue's own structural failure carries text; the route must not relay it."""
    job_id = asyncio.run(
        wired.enqueue(
            job_type=_JOB_TYPE,
            idempotency_key="crashed",
            payload={"workspace_root": "/tmp/x"},
        )
    )
    state = asyncio.run(surface.read_golden_media_job(job_id))
    assert state["error"] in (None, "job_failed")
    assert "/" not in str(state["error"])


def test_artifact_facts_are_digests_and_sizes_never_paths() -> None:
    """The projection cannot leak a filesystem path even if the block carries one."""
    facts = surface._artifact_facts(
        {
            "status": "verified",
            "sha256": "sha256:" + "a" * 64,
            "size_bytes": 489,
            "artifact_path": "/tmp/secret/run-1/assets/delivery.otio.json",
            "artifact_set": [{"output_asset_id": "caption", "size_bytes": 157}],
        }
    )
    assert facts == {
        "kind": "otio",
        "sha256": "sha256:" + "a" * 64,
        "size_bytes": 489,
        "artifact_set": [{"output_asset_id": "caption", "size_bytes": 157}],
        "verified": True,
    }


# --------------------------------------------------------------------------- #
# mounting
# --------------------------------------------------------------------------- #
def test_the_router_serves_both_operations() -> None:
    paths = {route.path for route in surface.router.routes}
    assert paths == {
        "/api/studio/v2/federation/jobs",
        "/api/studio/v2/federation/jobs/{job_id}",
    }


def test_the_studio_shell_mounts_the_router() -> None:
    from nexus_ai_agent.api.studio_web import install_studio_web

    app = FastAPI()
    before = len(app.routes)
    install_studio_web(app)
    assert len(app.routes) > before
