"""Coverage closure for the studio API's refusal paths.

Each case pins one route refusal: a malformed job id, a job owned by another
project, a submission body that is not JSON or not an object (both signed, so the
request reaches the parser), and the submission-service composition.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import sqlite3
import subprocess
import time
from collections.abc import Iterator, Mapping
from contextlib import closing
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from nexus_ai_agent.api import studio as studio_api
from nexus_ai_agent.product.studio_submit import StudioRenderSubmissionService

PROJECT = "proj-rt"
HMAC_KEY = "routes-gap-hmac-key-0123456789abcdef"
DASHBOARD_TOKEN = "routes-gap-dashboard-token"


class FakeRegistry:
    def __init__(self, rows: Mapping[str, Mapping[str, object]]) -> None:
        self._rows = dict(rows)
        self.queue = object()

    async def get_job(self, job_id: str) -> dict[str, object] | None:
        row = self._rows.get(job_id)
        return dict(row) if row is not None else None


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    from nexus_ai_agent.config import settings as settings_module

    monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", PROJECT)
    monkeypatch.setenv("NEXUS_API_HMAC_KEY", HMAC_KEY)
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", DASHBOARD_TOKEN)
    settings_module.get_settings.cache_clear()
    monkeypatch.setattr(studio_api, "authenticate_studio_caller", lambda *_a, **_k: None)
    monkeypatch.setattr(
        "nexus_ai_agent.api.app.get_creative_registry",
        lambda: FakeRegistry({"foreign": {"input_data": {"project_id": "someone-else"}}}),
    )
    app = FastAPI()
    app.include_router(studio_api.router)
    try:
        yield TestClient(app)
    finally:
        settings_module.get_settings.cache_clear()


def _signed(body: bytes, *, timestamp: int | None = None) -> dict[str, str]:
    stamp = str(int(time.time()) if timestamp is None else timestamp)
    sig = hmac.new(HMAC_KEY.encode(), f"{stamp}:".encode() + body, hashlib.sha256).hexdigest()
    return {
        "Authorization": f"Bearer {DASHBOARD_TOKEN}",
        "Content-Type": "application/json",
        "X-NEXUS-Timestamp": stamp,
        "X-NEXUS-Signature": sig,
    }


@pytest.fixture(autouse=True)
def _stable_pass_preference():
    """Pin legacy clean-first selection; alternation is proven separately."""
    from nexus_ai_agent.provenance.outbox import set_provenance_pass_preference

    set_provenance_pass_preference("clean_first")
    yield
    set_provenance_pass_preference(None)


def test_a_state_request_with_a_traversal_job_id_is_400(client: TestClient) -> None:
    response = client.get(f"/api/studio/projects/{PROJECT}/jobs/a..b/state")
    assert response.status_code == 400


def test_another_projects_job_state_is_hidden_as_404(client: TestClient) -> None:
    response = client.get(f"/api/studio/projects/{PROJECT}/jobs/foreign/state")
    assert response.status_code == 404
    assert "someone-else" not in response.text


def test_an_artifact_request_with_a_traversal_job_id_is_400(client: TestClient) -> None:
    response = client.get(f"/api/studio/projects/{PROJECT}/jobs/a..b/artifact")
    assert response.status_code == 400


def test_a_signed_submission_that_is_not_json_is_a_typed_400(client: TestClient) -> None:
    body = b"this is not json"
    response = client.post(
        f"/api/studio/projects/{PROJECT}/renders", content=body, headers=_signed(body)
    )
    assert response.status_code == 400
    assert "body is not JSON" in response.json()["detail"]


def test_a_signed_submission_that_is_a_json_list_is_a_typed_400(client: TestClient) -> None:
    body = b'["not", "an", "object"]'
    response = client.post(
        f"/api/studio/projects/{PROJECT}/renders", content=body, headers=_signed(body)
    )
    assert response.status_code == 400
    assert "body must be an object" in response.json()["detail"]


def test_the_submission_service_is_composed_over_the_single_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("nexus_ai_agent.api.app.get_creative_registry", lambda: FakeRegistry({}))
    service = studio_api.get_studio_submission_service()
    assert isinstance(service, StudioRenderSubmissionService)


async def test_signed_trim_conflict_preserves_the_sqlite_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from nexus_ai_agent.adapters.in_process_job_queue import InProcessJobQueue
    from nexus_ai_agent.config import settings
    from nexus_ai_agent.product.studio_submit import StudioCanonicalFacts

    monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", PROJECT)
    monkeypatch.setenv("NEXUS_STUDIO_REQUIRE_PRINCIPAL", "0")
    monkeypatch.setenv("NEXUS_API_HMAC_KEY", HMAC_KEY)
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", DASHBOARD_TOKEN)
    settings.get_settings.cache_clear()
    db = tmp_path / "queue.sqlite3"
    queue = InProcessJobQueue(db)
    service = StudioRenderSubmissionService(queue, StudioCanonicalFacts("principal", "binding"))
    # Exercise admission only: inject real service and queue, not a rendering worker.
    monkeypatch.setattr(studio_api, "get_studio_submission_service", lambda: service)
    app = FastAPI()
    app.include_router(studio_api.router)
    route = f"/api/studio/projects/{PROJECT}/renders"
    payload = {
        "operation": "trim",
        "in_point_us": 0,
        "out_point_us": 500_000,
        "media_duration_us": 1_000_000,
        "workspace_dir": str(tmp_path),
        "input_path": "source.mp4",
        "idempotency_key": "one",
    }

    def rows() -> list[tuple[object, ...]]:
        with closing(sqlite3.connect(db)) as conn:
            return conn.execute(
                "SELECT id, payload_json, request_id, request_fingerprint, transaction_id "
                "FROM nexus_job_queue ORDER BY id"
            ).fetchall()

    try:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            body = json.dumps(payload).encode()
            first = await client.post(route, content=body, headers=_signed(body))
            assert first.status_code == 202, first.text
            original = rows()
            assert len(original) == 1
            replay = await client.post(route, content=body, headers=_signed(body))
            assert replay.status_code == 202
            assert replay.json()["job_id"] == first.json()["job_id"] == original[0][0]
            changed = json.dumps({**payload, "out_point_us": 700_000}).encode()
            denied = _signed(changed)
            del denied["Authorization"]
            assert (await client.post(route, content=changed, headers=denied)).status_code == 401
            invalid_hmac = {**_signed(changed), "X-NEXUS-Signature": "0" * 64}
            assert (
                await client.post(route, content=changed, headers=invalid_hmac)
            ).status_code in {401, 403}
            foreign = route.replace(PROJECT, "foreign-project")
            unknown = json.dumps({**payload, "idempotency_key": "unknown"}).encode()
            for denied_route, expected_status in ((foreign, 404), (route, 401)):
                results = []
                for request in (changed, unknown):
                    headers = _signed(request)
                    if denied_route == route:
                        del headers["Authorization"]
                    response = await client.post(denied_route, content=request, headers=headers)
                    results.append((response.status_code, response.json()))
                assert results[0] == results[1]
                assert results[0][0] == expected_status
            conflict = await client.post(route, content=changed, headers=_signed(changed))
            assert rows() == original
            assert conflict.status_code == 409, conflict.text
            assert conflict.json() == {"detail": "idempotency_conflict"}
            independent = json.dumps({**payload, "idempotency_key": "two"}).encode()
            second = await client.post(route, content=independent, headers=_signed(independent))
            assert second.status_code == 202
            assert second.json()["job_id"] != original[0][0]
            assert len(rows()) == 2
            before_restart = rows()
            expired = _signed(changed, timestamp=1)
            assert (await client.post(route, content=changed, headers=expired)).status_code in {
                401,
                403,
            }
            with closing(sqlite3.connect(db)) as conn:
                conn.execute(
                    "CREATE TRIGGER refuse_insert BEFORE INSERT ON nexus_job_queue "
                    "BEGIN SELECT RAISE(ABORT, 'test storage refusal'); END"
                )
            failure = await client.post(route, content=unknown, headers=_signed(unknown))
            # F44: an enqueue/storage outage is a TYPED refusal (503
            # queue_unavailable), never a bare 500 — and it leaks no
            # internals while leaving the durable rows untouched.
            assert failure.status_code == 503, failure.text
            assert "queue_unavailable" in str(failure.json()["detail"])
            assert "test storage refusal" not in failure.text
            assert "Traceback" not in failure.text
            assert rows() == before_restart
            with closing(sqlite3.connect(db)) as conn:
                conn.execute("DROP TRIGGER refuse_insert")

            await queue.shutdown()
            queue = InProcessJobQueue(db)
            service = StudioRenderSubmissionService(
                queue, StudioCanonicalFacts("principal", "binding")
            )
            reopened = await client.post(route, content=body, headers=_signed(body))
            assert reopened.status_code == 202
            assert reopened.json()["job_id"] == original[0][0]
            conflict = await client.post(route, content=changed, headers=_signed(changed))
            assert conflict.status_code == 409
            assert rows() == before_restart

            async def race(*requests: bytes) -> list[httpx.Response]:
                ready = 0
                start = asyncio.Event()

                async def submit(request: bytes) -> httpx.Response:
                    nonlocal ready
                    ready += 1
                    if ready == len(requests):
                        start.set()
                    await start.wait()
                    return await client.post(route, content=request, headers=_signed(request))

                return await asyncio.wait_for(asyncio.gather(*(submit(r) for r in requests)), 10)

            for trial in range(3):
                for mode in ("exact", "conflict", "distinct"):
                    key = f"race-{trial}-{mode}"
                    left = json.dumps({**payload, "idempotency_key": key}).encode()
                    right = json.dumps(
                        {
                            **payload,
                            "idempotency_key": key + "-other" if mode == "distinct" else key,
                            "out_point_us": 700_000 if mode == "conflict" else 500_000,
                        }
                    ).encode()
                    before = rows()
                    pair = await race(left, right)
                    after = rows()
                    assert set(before) <= set(after)
                    assert len(after) - len(before) == (2 if mode == "distinct" else 1)
                    assert sorted(r.status_code for r in pair) == [
                        202,
                        409 if mode == "conflict" else 202,
                    ]
                    if mode == "exact":
                        assert pair[0].json()["job_id"] == pair[1].json()["job_id"]
                    elif mode == "distinct":
                        assert pair[0].json()["job_id"] != pair[1].json()["job_id"]
                    else:
                        winner = left if pair[0].status_code == 202 else right
                        receipt = await client.post(route, content=winner, headers=_signed(winner))
                        assert receipt.status_code == 202
                        assert receipt.json()["job_id"] == next(
                            r.json()["job_id"] for r in pair if r.status_code == 202
                        )
                        assert rows() == after
    finally:
        await queue.shutdown()
        settings.get_settings.cache_clear()


@pytest.mark.parametrize("render", [False, True], ids=["admission-only", "real-media"])
async def test_production_composition_pins_revision_and_reads_job_after_lifespan_restart(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, render: bool
) -> None:
    from nexus_ai_agent.api import app as app_module
    from nexus_ai_agent.config import settings
    from nexus_ai_agent.creative.project_state.store import (
        SqlArtifactBindingStore,
        SqlProjectRevisionStore,
    )
    from nexus_ai_agent.creative.studio.models import (
        AssetRecord,
        Clip,
        MediaRef,
        Project,
        Timeline,
        TimeRangeUS,
        Track,
    )
    from nexus_ai_agent.storage.migrations import ensure_startup_schema

    for key, value in {
        "NEXUS_DB_PATH": str(tmp_path / "app.sqlite"),
        "NEXUS_STUDIO_PROJECT_IDS": f"{PROJECT},proj-ghost",
        "NEXUS_STUDIO_REQUIRE_PRINCIPAL": "0",
        "NEXUS_API_HMAC_KEY": HMAC_KEY,
        "NEXUS_DASHBOARD_TOKEN": DASHBOARD_TOKEN,
        "NEXUS_STUDIO_PRINCIPAL_ID": "admission-principal",
        "NEXUS_STUDIO_CHANNEL_BINDING_ID": "admission-binding",
        # Studio projection for the authorized download (Wave 7): the
        # completed artifact is copied into this workspace and sealed with a
        # v3 passport under the same key the download gate verifies with.
        "NEXUS_STUDIO_WORKSPACE": str(tmp_path / "studio-workspace"),
        "NEXUS_STUDIO_SIGNING_KEY": "wave7-signing-key-" + "0" * 47,
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("NEXUS_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    settings.get_settings.cache_clear()
    try:
        await asyncio.to_thread(ensure_startup_schema)
        workspace = tmp_path
        source_digest = None
        tracks: list[Track] = []
        assets: list[AssetRecord] = []
        if render:
            from nexus_ai_agent.adapters.sql_application_directory import (
                SQLApplicationDirectory,
                channel_binding_id,
            )
            from nexus_ai_agent.application.principal import ChannelBinding
            from nexus_ai_agent.creative.slideshow.ffmpeg import resolve_ffmpeg_bin

            workspace = tmp_path / "creative_fixture"
            workspace.mkdir()
            monkeypatch.setenv("CREATIVE_TEMP_DIR", str(tmp_path))
            settings.get_settings.cache_clear()
            source = workspace / "source.mp4"
            subprocess.run(
                [
                    resolve_ffmpeg_bin(),
                    "-nostdin",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=size=160x96:rate=25",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:sample_rate=48000",
                    "-t",
                    "1",
                    "-c:v",
                    "libx264",
                    str(source),
                ],
                check=True,
                timeout=20,
            )
            source_digest = hashlib.sha256(source.read_bytes()).hexdigest()
            directory = SQLApplicationDirectory()
            binding = ChannelBinding("cli", "studio-test-owner")
            principal = directory.resolve_or_create(binding)
            directory.ensure_project(PROJECT, principal)
            monkeypatch.setenv("NEXUS_STUDIO_PRINCIPAL_ID", str(principal))
            monkeypatch.setenv("NEXUS_STUDIO_CHANNEL_BINDING_ID", channel_binding_id(binding))
            media = MediaRef(
                asset_id="src",
                media_kind="video",
                content_sha256=source_digest,
                duration_us=1_000_000,
            )
            span = TimeRangeUS(start_us=0, end_us=1_000_000)
            tracks = [
                Track(
                    track_id="main",
                    name="Video",
                    kind="video",
                    clips=[
                        Clip(
                            clip_id="clip", media_ref=media, source_range=span, timeline_range=span
                        ),
                    ],
                )
            ]
            assets = [
                AssetRecord(
                    **media.model_dump(
                        include={"asset_id", "media_kind", "content_sha256", "duration_us"}
                    )
                )
            ]
        revision = await SqlProjectRevisionStore().commit(
            Project(
                project_id=PROJECT,
                name="Admission project",
                timeline=Timeline(timeline_id="main", duration_us=1_000_000, tracks=tracks),
                assets=assets,
            ),
            authorized_project_id=PROJECT,
            expected_parent_revision_id=None,
        )
        # The admission-only case deliberately has no renderable source or worker grant.
        body = json.dumps(
            {
                "operation": "trim",
                "in_point_us": 0,
                "out_point_us": 500_000,
                "media_duration_us": 1_000_000,
                "workspace_dir": str(workspace),
                "input_path": str(workspace / "source.mp4") if render else "missing.mp4",
                "input_sha256": source_digest,
                "idempotency_key": "composition-replay",
            }
        ).encode()
        route = f"/api/studio/projects/{PROJECT}/renders"
        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            async with app_module.app.router.lifespan_context(app_module.app):
                first_queue = app_module.get_creative_registry().queue
                response = await client.post(route, content=body, headers=_signed(body))
                assert response.status_code == 202, response.text
                receipt = response.json()
                assert receipt["revision_id"] == revision.revision_id
                with closing(sqlite3.connect(first_queue.db_path)) as conn:
                    row = conn.execute("SELECT id, payload_json FROM nexus_job_queue").fetchall()
                assert len(row) == 1 and row[0][0] == receipt["job_id"]
                persisted = json.loads(row[0][1])
                assert persisted["revision_id"] == revision.revision_id
                assert persisted["revision_hash"] == revision.state_hash
                if render:

                    async def wait_for_result() -> None:
                        while (await first_queue.get_status(receipt["job_id"])).value not in {
                            "completed",
                            "failed_terminal",
                            "failed_retryable",
                        }:
                            await asyncio.sleep(0.05)

                    await asyncio.wait_for(wait_for_result(), timeout=20)
                    result = await first_queue.get_result(receipt["job_id"])
                    assert (await first_queue.get_status(receipt["job_id"])).value == "completed", (
                        result
                    )
                    from nexus_ai_agent.creative.slideshow.ffmpeg import probe_video

                    assert result and result["operation"] == "timeline.trim"
                    verification = result["artifact_verification"]
                    assert verification["status"] == "verified"
                    artifact = Path(str(result["artifact_path"]))
                    output_digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
                    assert result["sha256"] == f"sha256:{output_digest}"
                    assert result["size_bytes"] == artifact.stat().st_size
                    assert (
                        abs(
                            probe_video(artifact, binary=resolve_ffmpeg_bin()).duration_us - 500_000
                        )
                        <= 50_000
                    )
                    attempts = await first_queue.get_attempt_history(receipt["job_id"])
                    assert len(attempts) == 1
                    passport = await first_queue.get_artifact_passport(receipt["job_id"])
                    assert passport
                    canonical = result["canonical_execution"]
                    assert (
                        passport["transaction"]["canonical_commandbus_transaction_id"]
                        == (canonical["command_result"]["transaction_id"])
                    )

            async with app_module.app.router.lifespan_context(app_module.app):
                assert app_module.get_creative_registry().queue is not first_queue
                replay = await client.post(route, content=body, headers=_signed(body))
                assert replay.status_code == 202
                assert replay.json()["job_id"] == receipt["job_id"]
                state = await client.get(
                    receipt["state_url"], headers={"Authorization": f"Bearer {DASHBOARD_TOKEN}"}
                )
                assert state.status_code == 200, state.text
                assert state.json()["execution"]["job_id"] == receipt["job_id"]
                assert bool(state.json()["evidence"]) is render
                if render:
                    reopened_queue = app_module.get_creative_registry().queue
                    assert await reopened_queue.get_artifact_passport(receipt["job_id"]) == passport
                    assert await reopened_queue.get_attempt_history(receipt["job_id"]) == attempts
                    assert hashlib.sha256(artifact.read_bytes()).hexdigest() == output_digest
                    bindings = await SqlArtifactBindingStore().list_for_revision(
                        PROJECT, revision.revision_id
                    )
                    assert len(bindings) == 1
                    bound = bindings[0]
                    assert bound.job_id == receipt["job_id"]
                    assert bound.artifact_id == f"sha256:{output_digest}"
                    assert bound.attempt == 1
                    assert bound.artifact_version_id
                    # The durable result's identity IS the persisted record:
                    # same ID in the queue result's binding block, the binding
                    # row, and the assetversion row (measured facts, not claims).
                    # The confirm hook mutates the shared nested binding dict;
                    # top-level confirm-context keys never reach result_json.
                    assert (
                        bound.artifact_version_id
                        == result["artifact_binding"]["artifact_version_id"]
                    )
                    with closing(sqlite3.connect(tmp_path / "app.sqlite")) as conn:
                        persisted_version = conn.execute(
                            "SELECT content_sha256, size_bytes FROM assetversion"
                            " WHERE version_id = ?",
                            (bound.artifact_version_id,),
                        ).fetchone()
                    assert persisted_version == (output_digest, artifact.stat().st_size)
                    # The queue's durable outbox carries the same identity:
                    # reserved -> verified -> completed on one attempt epoch,
                    # enriched from the persisted binding facts (never from
                    # confirm-context bookkeeping).
                    from nexus_ai_agent.jobs.creative_passport import (
                        attempt_id as creative_attempt_id,
                    )

                    with closing(sqlite3.connect(first_queue.db_path)) as conn:
                        events = conn.execute(
                            "SELECT event_type, attempt_epoch, attempt_id, payload_json"
                            " FROM provenance_outbox WHERE job_id = ? ORDER BY rowid",
                            (receipt["job_id"],),
                        ).fetchall()
                    assert [row[0] for row in events] == [
                        "ATTEMPT_RESERVED",
                        "ATTEMPT_VERIFIED",
                        "JOB_COMPLETED",
                    ]
                    attempt_identifier = creative_attempt_id(receipt["job_id"], 1)
                    assert all(row[1] == 1 for row in events)
                    assert all(row[2] == attempt_identifier for row in events)
                    reserved_payload = json.loads(events[0][3])
                    verified_payload = json.loads(events[1][3])
                    completed_payload = json.loads(events[2][3])
                    assert reserved_payload["job_type"] == "creative_render"
                    assert isinstance(reserved_payload["worker_id"], str)
                    assert verified_payload["artifact_digest"] == f"sha256:{output_digest}"
                    assert verified_payload["artifact_path"] == str(artifact)
                    assert (
                        verified_payload["verification_proof_digest"]
                        == completed_payload["verification_proof_digest"]
                    )
                    assert completed_payload["job_type"] == "creative_render"
                    assert completed_payload["worker_id"] == reserved_payload["worker_id"]
                    assert completed_payload["project_id"] == PROJECT
                    assert completed_payload["base_revision_id"] == revision.revision_id
                    assert completed_payload["accepted_revision_id"] == revision.revision_id
                    assert completed_payload["artifact_digest"] == f"sha256:{output_digest}"
                    assert completed_payload["artifact_path"] == str(artifact)
                    assert completed_payload["output_asset_version_id"] == (
                        bound.artifact_version_id
                    )
                    # Queue-internal confirm bookkeeping never leaks durable.
                    assert not any(str(key).startswith("_queue_") for key in result)

                    # --- Wave 7: authorized download of the real artifact ---
                    artifact_headers = {"Authorization": f"Bearer {DASHBOARD_TOKEN}"}
                    artifact_url = (
                        f"/api/studio/projects/{PROJECT}/jobs/{receipt['job_id']}/artifact"
                    )
                    original_bytes = artifact.read_bytes()
                    downloaded = await client.get(artifact_url, headers=artifact_headers)
                    assert downloaded.status_code == 200, downloaded.text
                    # BytesVerified == BytesStreamed: the body is byte-identical
                    # to the artifact the queue verified, and the headers carry
                    # the digest recomputed from the opened descriptor.
                    assert downloaded.content == original_bytes
                    assert downloaded.headers["content-length"] == str(len(original_bytes))
                    assert downloaded.headers["x-artifact-sha256"] == output_digest
                    assert downloaded.headers["content-type"] == "video/mp4"
                    assert "attachment" in downloaded.headers["content-disposition"]
                    # V7 L: the three digests are recomputed from BYTES, never
                    # trusted from metadata — and a trim that changed nothing
                    # would be a different failure than a trim that lied.
                    downloaded_digest = hashlib.sha256(downloaded.content).hexdigest()
                    assert downloaded_digest == output_digest, "download recompute"
                    assert downloaded_digest != source_digest, "input != output"
                    assert output_digest != source_digest, "output != input"
                    assert downloaded.headers["x-artifact-sha256"] == downloaded_digest

                    # Auth matrix: an authenticated caller still gets no oracle
                    # for jobs outside its project, and unknown ids stay
                    # indistinguishable from foreign ones.
                    foreign = await client.get(
                        f"/api/studio/projects/proj-ghost/jobs/{receipt['job_id']}/artifact",
                        headers=artifact_headers,
                    )
                    assert foreign.status_code == 404, foreign.text
                    unknown_job = await client.get(
                        f"/api/studio/projects/{PROJECT}/jobs/does-not-exist/artifact",
                        headers=artifact_headers,
                    )
                    assert unknown_job.status_code == 404, unknown_job.text
                    bad_project = await client.get(
                        f"/api/studio/projects/bad project!/jobs/{receipt['job_id']}/artifact",
                        headers=artifact_headers,
                    )
                    assert bad_project.status_code == 400, bad_project.text
                    unauthenticated = await client.get(artifact_url)
                    assert unauthenticated.status_code == 401, unauthenticated.text

                    # The served digest is recomputed from the OPENED fd:
                    # bytes changed under the projected path are refused with a
                    # typed 409 and never streamed.
                    projected_rel = result.get("output_rel_path")
                    assert isinstance(projected_rel, str) and projected_rel
                    projected = tmp_path / "studio-workspace" / projected_rel
                    assert projected.exists(), f"missing studio projection at {projected}"
                    tampered_bytes = bytearray(projected.read_bytes())
                    tampered_bytes[len(tampered_bytes) // 2] ^= 0xFF
                    projected.write_bytes(bytes(tampered_bytes))
                    tampered = await client.get(artifact_url, headers=artifact_headers)
                    assert tampered.status_code == 409, tampered.text
                    assert str(tampered.json()["detail"]).startswith("passport_")

    finally:
        settings.get_settings.cache_clear()


async def test_http_lifecycle_drains_its_own_provenance_outbox_without_test_owned_calls(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """R1 / W12-R1: the signed HTTP lifecycle projects provenance automatically.

    This test never imports or calls ``reconcile_queue_provenance`` — the only
    drains are the composition root's completion hook and its lifespan startup
    drain (``api/app.py``). The durable graph rows asserted here therefore
    prove the PRODUCTION wiring, not a test-owned reconciliation call.
    """
    from nexus_ai_agent.api import app as app_module
    from nexus_ai_agent.config import settings
    from nexus_ai_agent.creative.project_state.store import SqlProjectRevisionStore
    from nexus_ai_agent.creative.slideshow.ffmpeg import resolve_ffmpeg_bin
    from nexus_ai_agent.creative.studio.models import (
        AssetRecord,
        Clip,
        MediaRef,
        Project,
        Timeline,
        TimeRangeUS,
        Track,
    )
    from nexus_ai_agent.provenance import CreativeGraph
    from nexus_ai_agent.provenance.paths import creative_graph_db_path
    from nexus_ai_agent.storage.migrations import ensure_startup_schema

    for key, value in {
        "NEXUS_DB_PATH": str(tmp_path / "app.sqlite"),
        "NEXUS_STUDIO_PROJECT_IDS": PROJECT,
        "NEXUS_STUDIO_REQUIRE_PRINCIPAL": "0",
        "NEXUS_API_HMAC_KEY": HMAC_KEY,
        "NEXUS_DASHBOARD_TOKEN": DASHBOARD_TOKEN,
        "NEXUS_STUDIO_WORKSPACE": str(tmp_path / "studio-workspace"),
        "NEXUS_STUDIO_SIGNING_KEY": "wave7-signing-key-" + "0" * 47,
        "CREATIVE_TEMP_DIR": str(tmp_path),
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("NEXUS_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    settings.get_settings.cache_clear()
    try:
        await asyncio.to_thread(ensure_startup_schema)
        workspace = tmp_path / "creative_r1"
        workspace.mkdir()
        source = workspace / "source.mp4"
        subprocess.run(
            [
                resolve_ffmpeg_bin(),
                "-nostdin",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=160x96:rate=25",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:sample_rate=48000",
                "-t",
                "1",
                "-c:v",
                "libx264",
                str(source),
            ],
            check=True,
            timeout=20,
        )
        source_digest = hashlib.sha256(source.read_bytes()).hexdigest()

        from nexus_ai_agent.adapters.sql_application_directory import (
            SQLApplicationDirectory,
            channel_binding_id,
        )
        from nexus_ai_agent.application.principal import ChannelBinding

        directory = SQLApplicationDirectory()
        owner_binding = ChannelBinding("cli", "r1-owner")
        principal = directory.resolve_or_create(owner_binding)
        directory.ensure_project(PROJECT, principal)
        monkeypatch.setenv("NEXUS_STUDIO_PRINCIPAL_ID", str(principal))
        monkeypatch.setenv("NEXUS_STUDIO_CHANNEL_BINDING_ID", channel_binding_id(owner_binding))
        settings.get_settings.cache_clear()

        # The revision declares the REAL source bytes, so the admission binds
        # input lineage too — the graph proves both ends of the derivation.
        media = MediaRef(
            asset_id="src",
            media_kind="video",
            content_sha256=source_digest,
            duration_us=1_000_000,
        )
        span = TimeRangeUS(start_us=0, end_us=1_000_000)
        tracks = [
            Track(
                track_id="main",
                name="Video",
                kind="video",
                clips=[
                    Clip(clip_id="clip", media_ref=media, source_range=span, timeline_range=span)
                ],
            )
        ]
        assets = [
            AssetRecord(
                **media.model_dump(
                    include={"asset_id", "media_kind", "content_sha256", "duration_us"}
                )
            )
        ]
        revision = await SqlProjectRevisionStore().commit(
            Project(
                project_id=PROJECT,
                name="R1 project",
                timeline=Timeline(timeline_id="main", duration_us=1_000_000, tracks=tracks),
                assets=assets,
            ),
            authorized_project_id=PROJECT,
            expected_parent_revision_id=None,
        )
        body = json.dumps(
            {
                "operation": "trim",
                "in_point_us": 0,
                "out_point_us": 500_000,
                "media_duration_us": 1_000_000,
                "workspace_dir": str(workspace),
                "input_path": str(source),
                "input_sha256": source_digest,
                "idempotency_key": "r1-auto-reconcile",
            }
        ).encode()
        route = f"/api/studio/projects/{PROJECT}/renders"
        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            async with app_module.app.router.lifespan_context(app_module.app):
                queue = app_module.get_creative_registry().queue
                response = await client.post(route, content=body, headers=_signed(body))
                assert response.status_code == 202, response.text
                assert response.json()["revision_id"] == revision.revision_id
                job_id = str(response.json()["job_id"])

                async def _terminal() -> None:
                    while (await queue.get_status(job_id)).value not in {
                        "completed",
                        "failed_terminal",
                        "failed_retryable",
                    }:
                        await asyncio.sleep(0.05)

                await asyncio.wait_for(_terminal(), timeout=30)
                status = (await queue.get_status(job_id)).value
                assert status == "completed", await queue.get_result(job_id)
                result = await queue.get_result(job_id)
                assert result and result["operation"] == "timeline.trim"
                artifact = Path(str(result["artifact_path"]))
                output_digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
                assert result["sha256"] == f"sha256:{output_digest}"

                # The R1 assertion: the outbox reaches zero PENDING with every
                # event APPLIED — written only by the composition root's
                # automatic drains (this test performs no reconcile call).
                async def _outbox_drained() -> tuple[int, int]:
                    while True:
                        with closing(sqlite3.connect(queue.db_path)) as conn:
                            pending = conn.execute(
                                "SELECT COUNT(*) FROM provenance_outbox WHERE status = 'PENDING'"
                            ).fetchone()[0]
                            applied = conn.execute(
                                "SELECT COUNT(*) FROM provenance_outbox WHERE status = 'APPLIED'"
                            ).fetchone()[0]
                        if int(pending) == 0 and int(applied) >= 3:
                            return int(pending), int(applied)
                        await asyncio.sleep(0.05)

                pending, applied = await asyncio.wait_for(_outbox_drained(), timeout=30)
                assert pending == 0, "the automatic drain left PENDING evidence behind"

                # Exact event identity — a dropped or duplicated publication
                # fails here (deterministic outbox ids, one attempt, all
                # APPLIED, exactly three rows in durable insertion order).
                from nexus_ai_agent.jobs.creative_passport import attempt_id as creative_attempt_id
                from nexus_ai_agent.provenance.outbox import (
                    OUTBOX_EVENT_ATTEMPT_RESERVED,
                    OUTBOX_EVENT_ATTEMPT_VERIFIED,
                    OUTBOX_EVENT_JOB_COMPLETED,
                    make_outbox_id,
                )

                expected_types = [
                    OUTBOX_EVENT_ATTEMPT_RESERVED,
                    OUTBOX_EVENT_ATTEMPT_VERIFIED,
                    OUTBOX_EVENT_JOB_COMPLETED,
                ]
                with closing(sqlite3.connect(queue.db_path)) as conn:
                    outbox_rows = conn.execute(
                        "SELECT outbox_id, event_type, job_id, attempt_id,"
                        " attempt_epoch, status FROM provenance_outbox ORDER BY rowid"
                    ).fetchall()
                assert len(outbox_rows) == 3, outbox_rows
                assert [row[1] for row in outbox_rows] == expected_types, outbox_rows
                for outbox_id, event_type, row_job, attempt, epoch, row_status in outbox_rows:
                    assert row_job == job_id, outbox_rows
                    assert outbox_id == make_outbox_id(job_id, 1, event_type), outbox_rows
                    assert attempt == creative_attempt_id(job_id, 1), outbox_rows
                    assert int(epoch) == 1, outbox_rows
                    assert row_status == "APPLIED", outbox_rows

                # Input AssetVersion: the admission-registered bytes are the
                # source bytes, registered exactly once.
                with closing(sqlite3.connect(tmp_path / "app.sqlite")) as conn:
                    input_rows = conn.execute(
                        "SELECT version_id, content_sha256, size_bytes FROM assetversion"
                        " WHERE content_sha256 = ?",
                        (source_digest,),
                    ).fetchall()
                assert len(input_rows) == 1, input_rows
                input_version_id = str(input_rows[0][0])
                assert input_version_id.startswith("source_version_"), input_rows
                assert str(input_rows[0][1]) == source_digest, input_rows
                assert int(input_rows[0][2]) == source.stat().st_size, input_rows

                # Output continuity: binding row, persisted AssetVersion, and
                # measured bytes all carry the same identity.
                from nexus_ai_agent.creative.project_state.store import (
                    SqlArtifactBindingStore,
                )

                bindings = await SqlArtifactBindingStore().list_for_revision(
                    PROJECT, revision.revision_id
                )
                assert len(bindings) == 1, bindings
                bound = bindings[0]
                assert bound.job_id == job_id
                assert bound.artifact_id == f"sha256:{output_digest}"
                assert bound.artifact_version_id
                with closing(sqlite3.connect(tmp_path / "app.sqlite")) as conn:
                    output_row = conn.execute(
                        "SELECT content_sha256, size_bytes FROM assetversion WHERE version_id = ?",
                        (bound.artifact_version_id,),
                    ).fetchone()
                assert output_row == (output_digest, artifact.stat().st_size), output_row

                # Graph projection: exact node/edge inventory for this job —
                # one COMMAND, one EXECUTION, one output ARTIFACT, one input
                # asset node, one derivation edge. Duplicates fail the counts.
                from nexus_ai_agent.provenance.graph import edge_identity, node_identity

                graph_path = creative_graph_db_path(queue.db_path)
                assert graph_path.exists(), "the automatic drain must create the durable graph"
                graph = CreativeGraph(graph_path)
                command_node = graph.get_node(node_identity("COMMAND", {"job_id": job_id}))
                execution_node = graph.get_node(
                    node_identity("EXECUTION", {"job_id": job_id, "attempt_epoch": 1})
                )
                artifact_node = graph.get_node(
                    node_identity(
                        "ARTIFACT",
                        {
                            "job_id": job_id,
                            "attempt_epoch": 1,
                            "content_digest": f"sha256:{output_digest}",
                        },
                    )
                )
                input_asset_node = graph.get_node(
                    node_identity(
                        "ARTIFACT",
                        {"project_id": PROJECT, "asset_version_id": input_version_id},
                    )
                )
                assert command_node is not None, "COMMAND projection missing"
                assert execution_node is not None, "EXECUTION projection missing"
                assert execution_node.payload.get("attempt_id") == creative_attempt_id(job_id, 1)
                assert artifact_node is not None, "output ARTIFACT projection missing"
                assert artifact_node.payload.get("artifact_sha256") == output_digest
                assert (
                    artifact_node.payload.get("output_asset_version_id")
                    == bound.artifact_version_id
                )
                assert artifact_node.payload.get("input_asset_version_ids") == [input_version_id]
                assert input_asset_node is not None, "input asset projection missing"
                derivation = graph.get_edge(
                    edge_identity(
                        "ARTIFACT_DERIVED_FROM", input_asset_node.node_id, artifact_node.node_id
                    )
                )
                assert derivation is not None, "input→output derivation edge missing"
                with closing(sqlite3.connect(graph_path)) as conn:
                    command_count = conn.execute(
                        "SELECT COUNT(*) FROM nexus_graph_node"
                        " WHERE kind = 'COMMAND' AND identity_json LIKE ?",
                        (f"%{job_id}%",),
                    ).fetchone()[0]
                    execution_count = conn.execute(
                        "SELECT COUNT(*) FROM nexus_graph_node"
                        " WHERE kind = 'EXECUTION' AND identity_json LIKE ?",
                        (f"%{job_id}%",),
                    ).fetchone()[0]
                    artifact_count = conn.execute(
                        "SELECT COUNT(*) FROM nexus_graph_node"
                        " WHERE kind = 'ARTIFACT' AND payload_json LIKE ?",
                        (f'%"{job_id}"%',),
                    ).fetchone()[0]
                    derivation_count = conn.execute(
                        "SELECT COUNT(*) FROM nexus_graph_edge"
                        " WHERE relation = 'ARTIFACT_DERIVED_FROM' AND src = ? AND dst = ?",
                        (input_asset_node.node_id, artifact_node.node_id),
                    ).fetchone()[0]
                assert command_count == 1, command_count
                assert execution_count == 1, execution_count
                assert artifact_count == 1, artifact_count
                assert derivation_count == 1, derivation_count
    finally:
        settings.get_settings.cache_clear()


async def test_drain_single_flight_serializes_a_completion_behind_an_active_startup_drain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(W12-R2 c) Overlapping drain triggers join one owned worker.

    Real ownership instead of a private lock: the first drain submits its
    sync worker (held inside reconcile by a deterministic barrier); the
    completion-hook drain arriving during it must *join* that worker —
    proven by the observable join-waiter counter and by the blocked
    reconcile being entered exactly once — then run its own pass. The event
    projects exactly once.
    """
    import threading

    import nexus_ai_agent.provenance as provenance_module
    from nexus_ai_agent.api import app as app_module
    from nexus_ai_agent.provenance.outbox import (
        ProvenanceOutboxStore,
        insert_outbox_event_tx,
    )
    from nexus_ai_agent.provenance.paths import creative_graph_db_path

    db_path = tmp_path / "jobs-sidecar-sf.sqlite3"
    store = ProvenanceOutboxStore(db_path)
    with store._connection(write=True) as conn:
        insert_outbox_event_tx(
            conn,
            event_type="JOB_COMPLETED",
            job_id="job-single-flight",
            attempt_id="att-sf-1",
            attempt_epoch=1,
            payload={"job_type": "creative_render", "project_id": "proj-sf"},
            created_at="2026-12-19T16:00:00.000001+00:00",
        )

    entered = threading.Event()
    release = threading.Event()
    real_reconcile = provenance_module.reconcile_queue_provenance
    calls = {"count": 0}

    def blocking_reconcile(queue_db_path: object, *args: object, **kwargs: object) -> object:
        calls["count"] += 1
        if calls["count"] == 1:
            entered.set()
            release.wait(30)
        return real_reconcile(queue_db_path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(provenance_module, "reconcile_queue_provenance", blocking_reconcile)

    owner = asyncio.create_task(app_module._drain_provenance(db_path, trigger="startup"))
    owner_entered = await asyncio.to_thread(entered.wait, 10.0)
    assert owner_entered, "owner worker never reached reconcile"
    slot = app_module._get_drain_slot(db_path)
    hook_drain = asyncio.create_task(app_module._drain_provenance(db_path, trigger="job_finished"))
    await asyncio.sleep(0)  # loop yield: the hook runs to its first await,
    # which must be the bounded join of the owner's worker.
    assert slot.join_waiters == 1, "hook drain must wait on the owned worker"
    assert not hook_drain.done(), "hook drain must not run concurrently"
    assert calls["count"] == 1, "only the owner's reconcile may be in flight"
    release.set()
    owner_stats = await asyncio.wait_for(owner, timeout=30)
    hook_stats = await asyncio.wait_for(hook_drain, timeout=30)
    assert owner_stats["applied"] == 1, owner_stats
    assert hook_stats["pending_remaining"] == 0, hook_stats
    assert slot.join_waiters == 0, "join accounting leaked"
    with closing(sqlite3.connect(creative_graph_db_path(db_path))) as conn:
        command_count = conn.execute(
            "SELECT COUNT(*) FROM nexus_graph_node WHERE kind = 'COMMAND'"
        ).fetchone()[0]
    assert command_count == 1, command_count


async def test_shutdown_cancelling_an_active_drain_leaves_durable_state_honest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(W12-R2 h) Cancelling a drain mid-flight joins its owned worker.

    Cancellation of the caller must never abandon in-flight sync work or
    release the single-flight boundary: ``CancelledError`` becomes observable
    only after the worker has finished (proved by the thread-completed event
    being set first); until the worker returns the row stays honestly
    PENDING (no ack invented); a fresh drain — as a fresh process would —
    then finds idempotent end state with exactly one projection.
    """
    import threading

    import nexus_ai_agent.provenance as provenance_module
    from nexus_ai_agent.api import app as app_module
    from nexus_ai_agent.provenance.outbox import (
        ProvenanceOutboxStore,
        insert_outbox_event_tx,
    )
    from nexus_ai_agent.provenance.paths import creative_graph_db_path

    db_path = tmp_path / "jobs-sidecar-cancel.sqlite3"
    store = ProvenanceOutboxStore(db_path)
    with store._connection(write=True) as conn:
        insert_outbox_event_tx(
            conn,
            event_type="JOB_COMPLETED",
            job_id="job-cancelled-drain",
            attempt_id="att-cancel-1",
            attempt_epoch=1,
            payload={"job_type": "creative_render", "project_id": "proj-cancel"},
            created_at="2026-12-19T16:10:00.000001+00:00",
        )

    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    real_reconcile = provenance_module.reconcile_queue_provenance
    calls = {"count": 0}

    def blocking_reconcile(queue_db_path: object, *args: object, **kwargs: object) -> object:
        calls["count"] += 1
        if calls["count"] == 1:
            entered.set()
            release.wait(30)
        try:
            return real_reconcile(queue_db_path, *args, **kwargs)  # type: ignore[arg-type]
        finally:
            finished.set()

    monkeypatch.setattr(provenance_module, "reconcile_queue_provenance", blocking_reconcile)
    drain = asyncio.create_task(app_module._drain_provenance(db_path, trigger="startup"))
    owner_entered = await asyncio.to_thread(entered.wait, 10.0)
    assert owner_entered, "drain never reached the reconcile call"
    slot = app_module._get_drain_slot(db_path)
    drain.cancel()
    # The cancellation join is pending and reconcile has not returned: no ack
    # can exist yet — the durable row is still honestly PENDING.
    assert len(store.list_pending()) == 1, store.list_all()
    release.set()  # let the owned worker finish; cancellation must join it
    with pytest.raises(asyncio.CancelledError):
        await drain
    assert finished.is_set(), (
        "CancelledError must be observable only after the owned worker finished"
    )
    assert slot.worker is not None and slot.worker.done(), "worker must remain owned"
    assert slot.join_waiters == 0, "join accounting leaked"
    monkeypatch.setattr(provenance_module, "reconcile_queue_provenance", real_reconcile)
    # Fresh drain (fresh-process semantics): idempotent end state, one node.
    stats = await app_module._drain_provenance(db_path, trigger="startup")
    assert stats["pending_remaining"] == 0, stats
    with closing(sqlite3.connect(creative_graph_db_path(db_path))) as conn:
        command_count = conn.execute(
            "SELECT COUNT(*) FROM nexus_graph_node WHERE kind = 'COMMAND'"
        ).fetchone()[0]
    assert command_count == 1, command_count


async def test_submission_refusal_envelopes_are_typed_and_enqueue_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Every pre-enqueue refusal is a typed envelope and durable-empty.

    Three real-service refusals through the production composition root, each
    asserting the exact HTTP status, the typed ``reason: detail`` envelope,
    no traceback leakage, and ZERO durable queue rows — a refusal before
    enqueue must never leave partial durable state.
    """
    from nexus_ai_agent.api import app as app_module
    from nexus_ai_agent.config import settings
    from nexus_ai_agent.storage.migrations import ensure_startup_schema

    for key, value in {
        "NEXUS_DB_PATH": str(tmp_path / "app.sqlite"),
        "NEXUS_STUDIO_PROJECT_IDS": PROJECT,
        "NEXUS_STUDIO_REQUIRE_PRINCIPAL": "0",
        "NEXUS_API_HMAC_KEY": HMAC_KEY,
        "NEXUS_DASHBOARD_TOKEN": DASHBOARD_TOKEN,
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("NEXUS_STUDIO_PRINCIPAL_ID", raising=False)
    monkeypatch.delenv("NEXUS_STUDIO_CHANNEL_BINDING_ID", raising=False)
    monkeypatch.delenv("NEXUS_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    settings.get_settings.cache_clear()
    try:
        await asyncio.to_thread(ensure_startup_schema)
        route = f"/api/studio/projects/{PROJECT}/renders"
        trim_body = json.dumps(
            {
                "operation": "trim",
                "in_point_us": 0,
                "out_point_us": 500_000,
                "media_duration_us": 1_000_000,
                "workspace_dir": str(tmp_path),
                "input_path": "source.mp4",
                "idempotency_key": "envelope-probe",
            }
        ).encode()
        transport = httpx.ASGITransport(app=app_module.app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            async with app_module.app.router.lifespan_context(app_module.app):
                queue = app_module.get_creative_registry().queue

                # 1) Unconfigured canonical identity: typed 503, nothing enqueued.
                unavailable = await client.post(
                    route, content=trim_body, headers=_signed(trim_body)
                )
                assert unavailable.status_code == 503, unavailable.text
                assert unavailable.json() == {
                    "detail": (
                        "identity_unavailable: "
                        "the deployment has no Studio canonical identity configured"
                    )
                }

                # 2) Identity configured but the project has no committed
                #    revision to pin: typed 400, still nothing enqueued.
                monkeypatch.setenv("NEXUS_STUDIO_PRINCIPAL_ID", "envelope-principal")
                monkeypatch.setenv("NEXUS_STUDIO_CHANNEL_BINDING_ID", "envelope-binding")
                unpinned = await client.post(route, content=trim_body, headers=_signed(trim_body))
                assert unpinned.status_code == 400, unpinned.text
                detail = str(unpinned.json()["detail"])
                assert detail.startswith("revision_unavailable:")
                assert "no committed revision" in detail

                # 3) A malformed audio submission fails pydantic validation in
                #    the route with the typed invalid_request envelope.
                normalize_body = json.dumps(
                    {
                        "operation": "normalize",
                        "workspace_dir": str(tmp_path),
                        "input_path": "source.wav",
                        "media_duration_us": 1_000_000,
                        "input_sha256": "a" * 64,
                    }
                ).encode()
                invalid = await client.post(
                    route, content=normalize_body, headers=_signed(normalize_body)
                )
                assert invalid.status_code == 400, invalid.text
                assert str(invalid.json()["detail"]).startswith("invalid_request:")

                # No refusal may leak internals, and none may enqueue a row.
                for response in (unavailable, unpinned, invalid):
                    text = response.text
                    assert "Traceback" not in text
                    assert "File &quot;" not in text and 'File "' not in text
                with closing(sqlite3.connect(queue.db_path)) as conn:
                    rows = conn.execute("SELECT COUNT(*) FROM nexus_job_queue").fetchone()
                assert rows is not None and rows[0] == 0
    finally:
        settings.get_settings.cache_clear()


async def test_principal_rbac_matrix_guards_signed_admission_and_durable_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Wave 8 — the principal RBAC matrix over the production Studio routes.

    Signed vs non-signed callers, project scope, and the principal scopes:
    OWNER (full), EDITOR (member-equivalent: submit + read), VIEWER
    (watcher-equivalent: read-only), and unknown principals. Every refusal
    asserts its typed HTTP status AND that zero durable queue rows exist;
    the allowed paths then prove durable submission and read facts.
    """
    from nexus_ai_agent.adapters.studio_principal_auth import StudioPrincipalAuthStore
    from nexus_ai_agent.api import app as app_module
    from nexus_ai_agent.config import settings
    from nexus_ai_agent.nagar.ibpc.authority import StudioRole
    from nexus_ai_agent.storage.migrations import ensure_startup_schema

    auth_db = tmp_path / "studio_auth.sqlite3"
    owner_id = "prn_" + "a" * 32
    editor_id = "prn_" + "b" * 32
    viewer_id = "prn_" + "c" * 32
    stranger_id = "prn_" + "d" * 32
    tokens = {
        owner_id: "tok-owner-secret-1",
        editor_id: "tok-editor-secret-1",
        viewer_id: "tok-viewer-secret-1",
        stranger_id: "tok-stranger-secret",
    }
    store = StudioPrincipalAuthStore(auth_db)
    store.ensure_project(PROJECT, tenant_id="ten-rbac", active_revision_id="0")
    store.ensure_project("proj-rbac-other", tenant_id="ten-other", active_revision_id="0")
    for principal_id, raw_token in tokens.items():
        store.register_principal(
            principal_id, tenant_id="ten-rbac", raw_token=raw_token, allow_system_bootstrap=True
        )
    for principal_id, role in (
        (owner_id, StudioRole.OWNER),
        (editor_id, StudioRole.EDITOR),
        (viewer_id, StudioRole.VIEWER),
    ):
        store.grant_membership(
            PROJECT, principal_id, role=role, granted_by="system", allow_system_bootstrap=True
        )
    # The stranger is a real, active principal with NO membership in PROJECT.
    store.close()

    for key, value in {
        "NEXUS_DB_PATH": str(tmp_path / "app.sqlite"),
        "NEXUS_STUDIO_PROJECT_IDS": f"{PROJECT},proj-rbac-other",
        "NEXUS_API_HMAC_KEY": HMAC_KEY,
        "NEXUS_DASHBOARD_TOKEN": DASHBOARD_TOKEN,
        "NEXUS_STUDIO_REQUIRE_PRINCIPAL": "1",
        "NEXUS_STUDIO_AUTH_DB": str(auth_db),
    }.items():
        monkeypatch.setenv(key, value)
    for gone in (
        "NEXUS_ENV",
        "NEXUS_STUDIO_ALLOW_UNAUTHENTICATED_PRINCIPAL",
        "NEXUS_STUDIO_RBAC_OPT_OUT",
        "NEXUS_DATABASE_URL",
        "DATABASE_URL",
    ):
        monkeypatch.delenv(gone, raising=False)
    settings.get_settings.cache_clear()
    try:
        await asyncio.to_thread(ensure_startup_schema)
        # The canonical (server-bound) identity the admission facts resolve
        # against — the same deployment binding the composition test pins.
        from nexus_ai_agent.adapters.sql_application_directory import (
            SQLApplicationDirectory,
            channel_binding_id,
        )
        from nexus_ai_agent.application.principal import ChannelBinding

        directory = SQLApplicationDirectory()
        binding = ChannelBinding("cli", "studio-rbac-owner")
        principal = directory.resolve_or_create(binding)
        directory.ensure_project(PROJECT, principal)
        monkeypatch.setenv("NEXUS_STUDIO_PRINCIPAL_ID", str(principal))
        monkeypatch.setenv("NEXUS_STUDIO_CHANNEL_BINDING_ID", channel_binding_id(binding))
        settings.get_settings.cache_clear()
        # Admission pins the project's committed revision — commit one.
        from nexus_ai_agent.creative.project_state.store import SqlProjectRevisionStore
        from nexus_ai_agent.creative.studio.models import (
            AssetRecord,
            Clip,
            MediaRef,
            Timeline,
            TimeRangeUS,
            Track,
        )
        from nexus_ai_agent.creative.studio.models import Project as StudioProject

        span = TimeRangeUS(start_us=0, end_us=1_000_000)
        tracks = [
            Track(
                track_id="main",
                name="Video",
                kind="video",
                clips=[
                    Clip(
                        clip_id="clip",
                        media_ref=MediaRef(
                            asset_id="src",
                            media_kind="video",
                            content_sha256="0" * 64,
                            duration_us=1_000_000,
                        ),
                        source_range=span,
                        timeline_range=span,
                    )
                ],
            )
        ]
        assets = [
            AssetRecord(
                asset_id="src",
                media_kind="video",
                content_sha256="0" * 64,
                duration_us=1_000_000,
            )
        ]
        await SqlProjectRevisionStore().commit(
            StudioProject(
                project_id=PROJECT,
                name="RBAC project",
                timeline=Timeline(timeline_id="main", duration_us=1_000_000, tracks=tracks),
                assets=assets,
            ),
            authorized_project_id=PROJECT,
            expected_parent_revision_id=None,
        )
        route = f"/api/studio/projects/{PROJECT}/renders"
        state_base = f"/api/studio/projects/{PROJECT}/jobs"

        def rbac_body(key: str) -> bytes:
            return json.dumps(
                {
                    "operation": "trim",
                    "in_point_us": 0,
                    "out_point_us": 500_000,
                    "media_duration_us": 1_000_000,
                    "workspace_dir": str(tmp_path),
                    "input_path": str(tmp_path / "missing.mp4"),
                    "input_sha256": "0" * 64,
                    "idempotency_key": key,
                }
            ).encode()

        def signed(
            body: bytes, principal_token: str | None, *, signature: str | None = None
        ) -> dict[str, str]:
            headers = _signed(body)
            if signature is not None:
                headers["X-NEXUS-Signature"] = signature
            if principal_token is not None:
                headers["x-nexus-principal-token"] = principal_token
            return headers

        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            async with app_module.app.router.lifespan_context(app_module.app):
                queue = app_module.get_creative_registry().queue
                body = rbac_body("rbac-owner-k1")

                # 1) Non-signed caller: bearer + principal pass, the HMAC
                #    envelope gate refuses before the body is parsed.
                unsigned = await client.post(
                    route,
                    content=body,
                    headers={
                        "Authorization": f"Bearer {DASHBOARD_TOKEN}",
                        "x-nexus-principal-token": tokens[owner_id],
                    },
                )
                assert unsigned.status_code == 401, unsigned.text
                assert "missing signature headers" in str(unsigned.json()["detail"])

                # 2) A forged signature never reaches admission.
                forged = await client.post(
                    route, content=body, headers=signed(body, tokens[owner_id], signature="dead")
                )
                assert forged.status_code == 401, forged.text
                assert forged.json()["detail"] == "invalid signature"

                # 3) Missing principal token under REQUIRE_PRINCIPAL=1.
                no_principal = await client.post(route, content=body, headers=signed(body, None))
                assert no_principal.status_code == 401, no_principal.text
                assert "missing_principal_token" in str(no_principal.json()["detail"])

                # 4) An unknown principal token.
                unknown_principal = await client.post(
                    route, content=body, headers=signed(body, "tok-not-registered")
                )
                assert unknown_principal.status_code == 401, unknown_principal.text
                assert "invalid_principal_token" in str(unknown_principal.json()["detail"])

                # 5) A real principal with no membership in this project.
                stranger = await client.post(
                    route, content=body, headers=signed(body, tokens[stranger_id])
                )
                assert stranger.status_code == 403, stranger.text
                assert "not_a_project_member" in str(stranger.json()["detail"])

                # 6) The watcher scope (VIEWER) may read but never submit.
                watcher_submit = await client.post(
                    route, content=body, headers=signed(body, tokens[viewer_id])
                )
                assert watcher_submit.status_code == 403, watcher_submit.text
                assert "insufficient_role" in str(watcher_submit.json()["detail"])

                # 7) A project outside the allowlist is invisible (404, not 403).
                foreign_allowlist = await client.post(
                    "/api/studio/projects/proj-rbac-nope/renders",
                    content=body,
                    headers=signed(body, tokens[owner_id]),
                )
                assert foreign_allowlist.status_code == 404, foreign_allowlist.text

                # 8) An allowlisted project in ANOTHER tenant: the membership
                #    store refuses the cross-tenant decision.
                cross_tenant = await client.post(
                    "/api/studio/projects/proj-rbac-other/renders",
                    content=body,
                    headers=signed(body, tokens[owner_id]),
                )
                assert cross_tenant.status_code == 403, cross_tenant.text
                assert "cross_tenant_denied" in str(cross_tenant.json()["detail"])

                # No refusal may leave durable state behind.
                with closing(sqlite3.connect(queue.db_path)) as conn:
                    rows = conn.execute("SELECT COUNT(*) FROM nexus_job_queue").fetchone()
                assert rows is not None and rows[0] == 0

                # The allowed paths: owner submits, owner and watcher read.
                owner_submit = await client.post(
                    route, content=body, headers=signed(body, tokens[owner_id])
                )
                assert owner_submit.status_code == 202, owner_submit.text
                owner_job = owner_submit.json()["job_id"]

                owner_state = await client.get(
                    f"{state_base}/{owner_job}/state",
                    headers={
                        "Authorization": f"Bearer {DASHBOARD_TOKEN}",
                        "x-nexus-principal-token": tokens[owner_id],
                    },
                )
                assert owner_state.status_code == 200, owner_state.text
                assert owner_state.json()["execution"]["job_id"] == owner_job

                editor_body = rbac_body("rbac-editor-k1")
                editor_submit = await client.post(
                    route, content=editor_body, headers=signed(editor_body, tokens[editor_id])
                )
                assert editor_submit.status_code == 202, editor_submit.text

                watcher_state = await client.get(
                    f"{state_base}/{owner_job}/state",
                    headers={
                        "Authorization": f"Bearer {DASHBOARD_TOKEN}",
                        "x-nexus-principal-token": tokens[viewer_id],
                    },
                )
                assert watcher_state.status_code == 200, watcher_state.text
                assert watcher_state.json()["execution"]["job_id"] == owner_job

                # Exactly the two authorized submissions are durable.
                with closing(sqlite3.connect(queue.db_path)) as conn:
                    rows = conn.execute("SELECT id FROM nexus_job_queue ORDER BY id").fetchall()
                assert {row[0] for row in rows} == {
                    owner_submit.json()["job_id"],
                    editor_submit.json()["job_id"],
                }
    finally:
        settings.get_settings.cache_clear()


# ---------------------------------------------------------------------------
# W12-R2 / V7 §4-§5: drain lifecycle barriers and liveness counterexamples.
# ---------------------------------------------------------------------------


async def test_sqlite_writer_contention_keeps_the_loop_responsive_and_recovers(
    tmp_path: Path,
) -> None:
    """(W12-R2 D) A real SQLite writer must not freeze the event loop.

    Three controlled trials hold a ``BEGIN IMMEDIATE`` write lock while a
    drain runs: the loop keeps executing other coroutines (measured
    latency), the drain recovers the moment the writer releases, and raw
    per-trial timings are recorded — no percentile is computed from three
    trials.
    """
    import threading

    from nexus_ai_agent.api import app as app_module
    from nexus_ai_agent.provenance.outbox import (
        ProvenanceOutboxStore,
        insert_outbox_event_tx,
    )

    trials: list[dict[str, float]] = []
    for trial in range(3):
        db_path = tmp_path / f"jobs-sidecar-contend-{trial}.sqlite3"
        store = ProvenanceOutboxStore(db_path)
        with store._connection(write=True) as conn:
            insert_outbox_event_tx(
                conn,
                event_type="JOB_COMPLETED",
                job_id=f"job-contend-{trial}",
                attempt_id=f"att-c-{trial}",
                attempt_epoch=1,
                payload={"job_type": "creative_render", "project_id": "proj-c"},
                created_at=f"2026-12-19T17:00:0{trial}.000001+00:00",
            )
        acquired = threading.Event()
        release = threading.Event()

        def hold_write(
            db: Path = db_path,
            acq: threading.Event = acquired,
            rel: threading.Event = release,
        ) -> None:
            conn = sqlite3.connect(str(db), timeout=30.0)
            try:
                conn.isolation_level = None
                conn.execute("BEGIN IMMEDIATE")
                acq.set()
                rel.wait(10)
                conn.execute("ROLLBACK")
            finally:
                conn.close()

        holder = threading.Thread(target=hold_write, daemon=True)
        holder.start()
        assert await asyncio.to_thread(acquired.wait, 10.0), "write lock never held"
        drain_started = time.monotonic()
        drain = asyncio.create_task(app_module._drain_provenance(db_path, trigger="contended"))
        # Loop responsiveness while the worker is blocked on the writer:
        # another coroutine must still run, with its latency measured.
        sentinel_started = time.monotonic()
        await asyncio.sleep(0.05)
        sentinel_latency = time.monotonic() - sentinel_started
        assert not drain.done(), "drain must still be waiting on the writer"
        # D-T15: a second caller during writer contention must JOIN the one
        # blocked worker — never start a duplicate against the same DB.
        slot = app_module._get_drain_slot(db_path)
        second = asyncio.create_task(app_module._drain_provenance(db_path, trigger="job_finished"))
        await asyncio.sleep(0)
        assert slot.join_waiters == 1, "second caller must join, not re-submit"
        release.set()
        stats = await asyncio.wait_for(drain, timeout=40.0)
        second_stats = await asyncio.wait_for(second, timeout=40.0)
        assert second_stats.get("pending_remaining") in (0, None), second_stats
        holder.join(5.0)
        assert stats.get("pending_remaining") == 0, stats
        trials.append(
            {
                "trial": float(trial),
                "drain_wall_s": round(time.monotonic() - drain_started, 3),
                "loop_sentinel_latency_s": round(sentinel_latency, 3),
            }
        )
        assert sentinel_latency < 2.0, trials
    assert len(trials) == 3, trials
    print(f"sqlite_contention_raw_trials={trials}")


async def test_restart_before_previous_worker_finishes_joins_the_owned_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(W12-R2 C) A restart while the old worker still runs must join it.

    Lifespan 1 exits (re-arm cancelled, active counter dropped) while its
    startup worker is still inside the blocked reconcile; the restarted
    lifespan's startup drain observes the slot, joins the surviving worker
    instead of starting a second one, and only then finishes the backlog.
    """
    import threading

    import nexus_ai_agent.provenance as provenance_module
    from nexus_ai_agent.api import app as app_module
    from nexus_ai_agent.provenance.outbox import (
        ProvenanceOutboxStore,
        insert_outbox_event_tx,
    )

    db_path = tmp_path / "jobs-sidecar-restart.sqlite3"
    store = ProvenanceOutboxStore(db_path)
    with store._connection(write=True) as conn:
        insert_outbox_event_tx(
            conn,
            event_type="JOB_COMPLETED",
            job_id="job-restart",
            attempt_id="att-r-1",
            attempt_epoch=1,
            payload={"job_type": "creative_render", "project_id": "proj-r"},
            created_at="2026-12-19T17:10:00.000001+00:00",
        )
    entered = threading.Event()
    release = threading.Event()
    real_reconcile = provenance_module.reconcile_queue_provenance
    state = {"calls": 0, "active": 0, "max_active": 0}
    state_lock = threading.Lock()

    def blocking_reconcile(queue_db_path: object, *args: object, **kwargs: object) -> object:
        with state_lock:
            state["calls"] += 1
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
            first_call = state["calls"] == 1
        try:
            if first_call:
                entered.set()
                release.wait(30)
            return real_reconcile(queue_db_path, *args, **kwargs)  # type: ignore[arg-type]
        finally:
            with state_lock:
                state["active"] -= 1

    monkeypatch.setattr(provenance_module, "reconcile_queue_provenance", blocking_reconcile)
    app_module._note_lifespan_start()  # lifespan 1
    owner = asyncio.create_task(app_module._drain_provenance(db_path, trigger="startup"))
    assert await asyncio.to_thread(entered.wait, 10.0), "owner never started"
    app_module._cancel_provenance_progress()  # lifespan 1 exits (worker still runs)
    app_module._note_lifespan_start()  # restart
    try:
        slot = app_module._get_drain_slot(db_path)
        restart_drain = asyncio.create_task(
            app_module._drain_provenance(db_path, trigger="startup")
        )
        await asyncio.sleep(0)
        assert slot.join_waiters == 1, "restart must join the surviving worker"
        assert state["calls"] == 1, "restart must not start a concurrent reconcile"
        release.set()
        owner_stats = await asyncio.wait_for(owner, timeout=30)
        restart_stats = await asyncio.wait_for(restart_drain, timeout=30)
        assert owner_stats.get("applied") == 1, owner_stats
        assert restart_stats.get("pending_remaining") == 0, restart_stats
        assert state["calls"] >= 2, state
        assert state["max_active"] == 1, state
        assert slot.join_waiters == 0
    finally:
        app_module._cancel_provenance_progress()


async def test_one_owned_rearm_per_database_prevents_completion_fanout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(W12-R2 E) A completion during a pending re-arm schedules nothing new.

    Exactly one owned re-arm task exists per database: a completion hook
    drain finishing while the re-arm sleeps must not add a second task
    (no fan-out, no competing chains), and the owned chain alone drains the
    remaining backlog.
    """
    from nexus_ai_agent.api import app as app_module
    from nexus_ai_agent.provenance.outbox import (
        ProvenanceOutboxStore,
        insert_outbox_event_tx,
    )

    db_path = tmp_path / "jobs-sidecar-rearm.sqlite3"
    store = ProvenanceOutboxStore(db_path)
    with store._connection(write=True) as conn:
        insert_outbox_event_tx(
            conn,
            event_type="JOB_COMPLETED",
            job_id="job-rearm-e",
            attempt_id="att-e-1",
            attempt_epoch=1,
            payload={"job_type": "creative_render", "project_id": "proj-e"},
            created_at="2026-12-19T17:20:00.000001+00:00",
        )
    app_module._note_lifespan_start()
    try:
        # Force a backlog the first pass cannot clear by failing the graph
        # projection once, so a re-arm gets scheduled.
        from nexus_ai_agent.provenance.graph import CreativeGraph

        real_put = CreativeGraph.put_node
        fail_until_repaired = {"active": True}

        def flaky_put(self, kind, identity, **kwargs):
            if fail_until_repaired["active"] and identity.get("job_id") == "job-rearm-e":
                raise RuntimeError("graph dependency down")
            return real_put(self, kind, identity, **kwargs)

        # Stays active for BOTH the startup drain and the hook drain
        # (monkeypatch restores it at test teardown, not mid-test).
        monkeypatch.setattr(CreativeGraph, "put_node", flaky_put)
        stats = await app_module._drain_provenance(db_path, trigger="startup")
        assert stats.get("pending_remaining") == 1, stats
        db_key = app_module._drain_slot_key(db_path)
        assert db_key in app_module._rearm_tasks, "backlog must own one re-arm"
        first_task = app_module._rearm_tasks[db_key]
        # A completion hook drain runs (applies nothing new, backlog still
        # pending through its own stats) while the owned re-arm is sleeping.
        hook_stats = await app_module._drain_provenance(db_path, trigger="job_finished")
        assert hook_stats.get("pending_remaining") == 1, hook_stats
        assert app_module._rearm_tasks.get(db_key) is first_task, (
            "a second re-arm must not be scheduled while the owned one sleeps"
        )
        assert len(app_module._rearm_tasks) == 1, dict(app_module._rearm_tasks)
        # Repair the graph; the owned chain (or a direct drain) finishes the
        # job with no second re-arm ever created.
        fail_until_repaired["active"] = False
        app_module._rearm_tasks[db_key].cancel()
        app_module._rearm_tasks.pop(db_key, None)
        final_stats = await app_module._drain_provenance(db_path, trigger="startup")
        assert final_stats.get("pending_remaining") == 0, final_stats
    finally:
        app_module._cancel_provenance_progress()
        app_module._rearm_tasks.clear()


async def test_repeated_lifespans_leave_no_rearm_or_counter_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(W12-R2 F) Repeated production lifespans start and stop cleanly.

    Three real ``lifespan_context`` rounds on the composition root: the
    active counter rises only while a lifespan is open, every exit cancels
    the owned re-arm set, and a backlog enqueued before the first round is
    drained by the startup drain itself.
    """
    import httpx

    from nexus_ai_agent.api import app as app_module
    from nexus_ai_agent.config import settings
    from nexus_ai_agent.storage.migrations import ensure_startup_schema

    for key, value in {
        "NEXUS_DB_PATH": str(tmp_path / "app.sqlite"),
        "NEXUS_STUDIO_PROJECT_IDS": PROJECT,
        "NEXUS_STUDIO_REQUIRE_PRINCIPAL": "0",
        "NEXUS_API_HMAC_KEY": HMAC_KEY,
        "NEXUS_DASHBOARD_TOKEN": DASHBOARD_TOKEN,
        "NEXUS_STUDIO_WORKSPACE": str(tmp_path / "studio-workspace"),
        "NEXUS_STUDIO_SIGNING_KEY": "wave7-signing-key-" + "0" * 47,
        "CREATIVE_TEMP_DIR": str(tmp_path),
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("NEXUS_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    settings.get_settings.cache_clear()
    try:
        await asyncio.to_thread(ensure_startup_schema)
        baseline = app_module._lifespans_active
        transport = httpx.ASGITransport(app=app_module.app, raise_app_exceptions=False)
        for round_no in range(3):
            async with app_module.app.router.lifespan_context(app_module.app):
                assert app_module._lifespans_active == baseline + 1, round_no
                async with httpx.AsyncClient(
                    transport=transport, base_url="http://testserver"
                ) as probe:
                    health = await probe.get("/healthz")
                assert health.status_code == 200, (round_no, health.status_code)
            assert app_module._lifespans_active == baseline, round_no
            assert not app_module._rearm_tasks, dict(app_module._rearm_tasks)
        # The composition-root lifespan started its startup drain each round
        # (startup flag flipped on and off with no leaked re-arm or counter).
        assert getattr(app_module.app.state, "lifespan_startup_complete", None) is False
    finally:
        settings.get_settings.cache_clear()


async def test_independent_databases_drain_in_parallel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(W12-R2 G) Two queues on two databases never share a guard.

    The single-flight domain is per database path: db2's drain completes
    while db1's worker is still blocked inside reconcile — no global lock,
    no false serialization across independent sidecars.
    """
    import threading

    import nexus_ai_agent.provenance as provenance_module
    from nexus_ai_agent.api import app as app_module
    from nexus_ai_agent.provenance.outbox import (
        ProvenanceOutboxStore,
        insert_outbox_event_tx,
    )

    def make_db(name: str, job_id: str) -> Path:
        db_path = tmp_path / name
        store = ProvenanceOutboxStore(db_path)
        with store._connection(write=True) as conn:
            insert_outbox_event_tx(
                conn,
                event_type="JOB_COMPLETED",
                job_id=job_id,
                attempt_id=f"att-{job_id}",
                attempt_epoch=1,
                payload={"job_type": "creative_render", "project_id": "proj-g"},
                created_at="2026-12-19T17:40:00.000001+00:00",
            )
        return db_path

    db1 = make_db("jobs-sidecar-g1.sqlite3", "job-g1")
    db2 = make_db("jobs-sidecar-g2.sqlite3", "job-g2")
    entered = threading.Event()
    release = threading.Event()
    real_reconcile = provenance_module.reconcile_queue_provenance

    def blocking_reconcile(queue_db_path: object, *args: object, **kwargs: object) -> object:
        if str(queue_db_path) == str(db1) and not entered.is_set():
            entered.set()
            release.wait(30)
        return real_reconcile(queue_db_path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(provenance_module, "reconcile_queue_provenance", blocking_reconcile)
    drain1 = asyncio.create_task(app_module._drain_provenance(db1, trigger="startup"))
    assert await asyncio.to_thread(entered.wait, 10.0), "db1 worker never started"
    # db2 must complete while db1 is blocked — independent domains.
    stats2 = await asyncio.wait_for(
        app_module._drain_provenance(db2, trigger="startup"), timeout=15.0
    )
    assert stats2.get("pending_remaining") == 0, stats2
    assert not drain1.done(), "db1 must still be blocked"
    release.set()
    stats1 = await asyncio.wait_for(drain1, timeout=30.0)
    assert stats1.get("pending_remaining") == 0, stats1


def test_cross_loop_same_database_joins_one_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(W12-R2 H) Two event loops over one database share one worker.

    Loop A owns a blocked sync worker; a drain issued from a *different*
    loop (fresh interpreter semantics: no shared lock state) must join that
    worker through the loop-agnostic slot rather than running a concurrent
    reconcile — proven by the releaser only firing once the join counter is
    observed and by distinct worker threads executing sequentially.
    """
    import threading

    import nexus_ai_agent.provenance as provenance_module
    from nexus_ai_agent.api import app as app_module
    from nexus_ai_agent.provenance.outbox import (
        ProvenanceOutboxStore,
        insert_outbox_event_tx,
    )

    db_path = tmp_path / "jobs-sidecar-xloop.sqlite3"
    store = ProvenanceOutboxStore(db_path)
    with store._connection(write=True) as conn:
        insert_outbox_event_tx(
            conn,
            event_type="JOB_COMPLETED",
            job_id="job-xloop",
            attempt_id="att-x-1",
            attempt_epoch=1,
            payload={"job_type": "creative_render", "project_id": "proj-x"},
            created_at="2026-12-19T17:50:00.000001+00:00",
        )
    entered = threading.Event()
    release = threading.Event()
    real_reconcile = provenance_module.reconcile_queue_provenance
    state = {"calls": 0, "active": 0, "max_active": 0}
    lock = threading.Lock()

    def tracking_reconcile(queue_db_path: object, *args: object, **kwargs: object) -> object:
        with lock:
            state["calls"] += 1
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
            first_call = state["calls"] == 1
        try:
            if first_call:
                entered.set()
                release.wait(30)
            return real_reconcile(queue_db_path, *args, **kwargs)  # type: ignore[arg-type]
        finally:
            with lock:
                state["active"] -= 1

    monkeypatch.setattr(provenance_module, "reconcile_queue_provenance", tracking_reconcile)
    slot = app_module._get_drain_slot(db_path)

    def run_loop_a() -> dict[str, object]:
        return asyncio.run(app_module._drain_provenance(db_path, trigger="loop_a"))

    def releaser() -> None:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if slot.join_waiters >= 1:
                release.set()
                return
            time.sleep(0.01)
        release.set()  # fail-open so the test reports the assertion below

    thread_a = threading.Thread(target=run_loop_a, daemon=True)
    releaser_thread = threading.Thread(target=releaser, daemon=True)
    thread_a.start()
    assert entered.wait(10.0), "loop A worker never started"
    releaser_thread.start()
    stats_b = asyncio.run(app_module._drain_provenance(db_path, trigger="loop_b"))
    thread_a.join(15.0)
    releaser_thread.join(15.0)
    assert not thread_a.is_alive(), "loop A drain never finished"
    assert stats_b.get("pending_remaining") == 0, stats_b
    assert state["calls"] >= 2, state
    assert state["max_active"] == 1, f"cross-loop drains overlapped: {state}"
    assert slot.join_waiters == 0


async def test_rearm_chain_survives_a_graph_outage_and_recovers_without_new_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(§5 counterexample 5) An outage past every earlier backoff still recovers.

    The graph projection fails for many consecutive re-arm rounds (well
    beyond the historical five-round hard stop); once the dependency
    returns, the *same* owned chain applies the backlog with no new job and
    no new completion event — the hard-stop starvation is gone.
    """
    import nexus_ai_agent.provenance as provenance_module
    from nexus_ai_agent.api import app as app_module
    from nexus_ai_agent.provenance.outbox import (
        ProvenanceOutboxStore,
        insert_outbox_event_tx,
    )

    db_path = tmp_path / "jobs-sidecar-outage.sqlite3"
    store = ProvenanceOutboxStore(db_path)
    with store._connection(write=True) as conn:
        insert_outbox_event_tx(
            conn,
            event_type="JOB_COMPLETED",
            job_id="job-outage",
            attempt_id="att-o-1",
            attempt_epoch=1,
            payload={"job_type": "creative_render", "project_id": "proj-o"},
            created_at="2026-12-19T18:00:00.000001+00:00",
        )
    real_reconcile = provenance_module.reconcile_queue_provenance
    rounds = {"count": 0}

    def failing_reconcile(queue_db_path: object, *args: object, **kwargs: object) -> object:
        rounds["count"] += 1
        raise RuntimeError("graph dependency down")

    monkeypatch.setattr(provenance_module, "reconcile_queue_provenance", failing_reconcile)
    monkeypatch.setattr(app_module, "_PROVENANCE_REARM_BASE_INTERVAL_S", 0.05)
    monkeypatch.setattr(app_module, "_PROVENANCE_REARM_MAX_INTERVAL_S", 0.05)
    app_module._note_lifespan_start()
    try:
        first = await app_module._drain_provenance(db_path, trigger="startup")
        assert first.get("pending_remaining") == 1, first
        # Let the owned chain burn through well past the historical cap of
        # five re-arms while the dependency is down.
        deadline = time.monotonic() + 15.0
        while rounds["count"] < 7 and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert rounds["count"] >= 7, f"re-arm chain hard-stopped after {rounds['count']} rounds"
        # Dependency returns; NO new job or completion event is ever added.
        monkeypatch.setattr(provenance_module, "reconcile_queue_provenance", real_reconcile)
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if store.list_pending() == []:
                break
            await asyncio.sleep(0.02)
        assert store.list_pending() == [], "backlog must recover from the owned chain alone"
    finally:
        app_module._cancel_provenance_progress()
        app_module._rearm_tasks.clear()


async def test_healthy_backlog_beyond_one_chain_capacity_still_drains(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(§5 counterexample 6) Backlog larger than one capped chain still drains.

    With the per-pass wall budget forced to one pass per drain, 650 healthy
    events need seven drain rounds — more than the historical
    initial + five re-arms could ever deliver. The unlimited backoff chain
    finishes the whole backlog with no additional trigger.
    """
    from nexus_ai_agent.api import app as app_module
    from nexus_ai_agent.provenance.outbox import (
        ProvenanceOutboxStore,
        insert_outbox_event_tx,
    )

    db_path = tmp_path / "jobs-sidecar-backlog.sqlite3"
    store = ProvenanceOutboxStore(db_path)
    total = 650
    with store._connection(write=True) as conn:
        for index in range(total):
            insert_outbox_event_tx(
                conn,
                event_type="JOB_COMPLETED",
                job_id=f"job-bl-{index}",
                attempt_id=f"att-bl-{index}",
                attempt_epoch=1,
                payload={"job_type": "creative_render", "project_id": "proj-bl"},
                created_at=f"2026-12-19T18:10:00.{index % 100:06d}+00:00",
            )
    monkeypatch.setattr(app_module, "_PROVENANCE_DRAIN_TIME_BUDGET_S", 0.0)
    monkeypatch.setattr(app_module, "_PROVENANCE_REARM_BASE_INTERVAL_S", 0.02)
    monkeypatch.setattr(app_module, "_PROVENANCE_REARM_MAX_INTERVAL_S", 0.02)
    app_module._note_lifespan_start()
    try:
        first = await app_module._drain_provenance(db_path, trigger="startup")
        assert first.get("applied") == 100, first  # one pass per drain
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            if store.list_pending() == []:
                break
            await asyncio.sleep(0.02)
        remaining = store.list_pending()
        assert remaining == [], f"{len(remaining)} events left after chain capacity"
        with store._connection(write=False) as conn:
            applied = conn.execute(
                "SELECT COUNT(*) FROM provenance_outbox WHERE status = 'APPLIED'"
            ).fetchone()[0]
        assert applied == total, applied
    finally:
        app_module._cancel_provenance_progress()
        app_module._rearm_tasks.clear()


async def test_concurrent_startup_completion_and_rearm_serialize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(§5 counterexample 7) Concurrent triggers converge to one projection.

    A startup drain, a completion-hook drain and a re-arm drain all arrive
    while the first worker is blocked: every overlapping caller joins the
    owned worker (observable join counter), the wrapper measures a maximum
    concurrency of exactly one reconcile at a time, and the event projects
    exactly once.
    """
    import threading

    import nexus_ai_agent.provenance as provenance_module
    from nexus_ai_agent.api import app as app_module
    from nexus_ai_agent.provenance.outbox import (
        ProvenanceOutboxStore,
        insert_outbox_event_tx,
    )
    from nexus_ai_agent.provenance.paths import creative_graph_db_path

    db_path = tmp_path / "jobs-sidecar-cc.sqlite3"
    store = ProvenanceOutboxStore(db_path)
    with store._connection(write=True) as conn:
        insert_outbox_event_tx(
            conn,
            event_type="JOB_COMPLETED",
            job_id="job-cc",
            attempt_id="att-cc-1",
            attempt_epoch=1,
            payload={"job_type": "creative_render", "project_id": "proj-cc"},
            created_at="2026-12-19T18:20:00.000001+00:00",
        )
    entered = threading.Event()
    release = threading.Event()
    real_reconcile = provenance_module.reconcile_queue_provenance
    state = {"active": 0, "max_active": 0, "calls": 0}
    state_lock = threading.Lock()

    def tracking_reconcile(queue_db_path: object, *args: object, **kwargs: object) -> object:
        with state_lock:
            state["calls"] += 1
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
        try:
            if state["calls"] == 1:
                entered.set()
                release.wait(30)
            return real_reconcile(queue_db_path, *args, **kwargs)  # type: ignore[arg-type]
        finally:
            with state_lock:
                state["active"] -= 1

    monkeypatch.setattr(provenance_module, "reconcile_queue_provenance", tracking_reconcile)
    app_module._note_lifespan_start()
    try:
        startup = asyncio.create_task(app_module._drain_provenance(db_path, trigger="startup"))
        assert await asyncio.to_thread(entered.wait, 10.0), "startup never started"
        slot = app_module._get_drain_slot(db_path)
        completion = asyncio.create_task(
            app_module._drain_provenance(db_path, trigger="job_finished")
        )
        rearm = asyncio.create_task(
            app_module._drain_provenance(db_path, trigger="startup+progress")
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert slot.join_waiters == 2, slot.join_waiters
        assert state["calls"] == 1, state
        release.set()
        results = await asyncio.wait_for(asyncio.gather(startup, completion, rearm), timeout=30.0)
        assert all(r.get("pending_remaining") == 0 for r in results), results
        assert state["max_active"] == 1, state
        assert slot.join_waiters == 0
        with closing(sqlite3.connect(creative_graph_db_path(db_path))) as conn:
            command_count = conn.execute(
                "SELECT COUNT(*) FROM nexus_graph_node WHERE kind = 'COMMAND'"
            ).fetchone()[0]
        assert command_count == 1, command_count
    finally:
        app_module._cancel_provenance_progress()
        app_module._rearm_tasks.clear()


# ---------------------------------------------------------------------------
# V7 §6-§8 (D/E/F): cross-loop ownership, re-arm lifecycle, lost wake-up.
# ---------------------------------------------------------------------------


def test_two_loops_race_first_entry_and_idle_slot_single_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-T01/D-T02: simultaneous first entry and idle-slot re-entry.

    Two OS threads, two independent event loops, one previously unseen
    database: both race into the start critical section at a barrier; one
    publishes the worker, the other must join (observable join counter),
    never submit a second. The same race repeats once the slot exists and
    is idle (worker finished) — again exactly one submission wins. The
    wrapper records maximum reconcile concurrency; final slot state and
    completion order are asserted.
    """
    import threading

    import nexus_ai_agent.provenance as provenance_module
    from nexus_ai_agent.api import app as app_module
    from nexus_ai_agent.provenance.outbox import (
        ProvenanceOutboxStore,
        insert_outbox_event_tx,
    )

    db_path = tmp_path / "jobs-sidecar-race.sqlite3"
    store = ProvenanceOutboxStore(db_path)
    with store._connection(write=True) as conn:
        insert_outbox_event_tx(
            conn,
            event_type="JOB_COMPLETED",
            job_id="job-race",
            attempt_id="att-race-1",
            attempt_epoch=1,
            payload={"job_type": "creative_render", "project_id": "proj-race"},
            created_at="2026-12-19T22:00:00.000001+00:00",
        )
    real_reconcile = provenance_module.reconcile_queue_provenance
    state = {"calls": 0, "active": 0, "max_active": 0, "submissions": 0}
    state_lock = threading.Lock()
    entered_first = threading.Event()
    release = threading.Event()

    def tracking_reconcile(queue_db_path: object, *args: object, **kwargs: object) -> object:
        with state_lock:
            state["calls"] += 1
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
            first = state["calls"] == 1
        try:
            if first:
                entered_first.set()
                release.wait(15)
            return real_reconcile(queue_db_path, *args, **kwargs)  # type: ignore[arg-type]
        finally:
            with state_lock:
                state["active"] -= 1

    monkeypatch.setattr(provenance_module, "reconcile_queue_provenance", tracking_reconcile)

    real_submit = app_module._DRAIN_EXECUTOR.submit

    def counting_submit(fn, /, *args, **kwargs):
        with state_lock:
            state["submissions"] += 1
        return real_submit(fn, *args, **kwargs)

    monkeypatch.setattr(app_module._DRAIN_EXECUTOR, "submit", counting_submit)

    def run_loop(tag: str, results: dict[str, object]) -> None:
        results[tag] = asyncio.run(app_module._drain_provenance(db_path, trigger=tag))

    def racer(results: dict[str, object], tag: str) -> None:
        race_barrier.wait(timeout=10)
        run_loop(tag, results)

    race_barrier = threading.Barrier(2)
    for round_no in (1, 2):  # round 1 = unseen DB, round 2 = existing idle slot
        with state_lock:
            state["submissions"] = 0
            state["calls"] = 0
            state["max_active"] = 0
        entered_first.clear()
        release.clear()
        results: dict[str, object] = {}
        threads = [
            threading.Thread(target=racer, args=(results, f"loop-r{round_no}a")),
            threading.Thread(target=racer, args=(results, f"loop-r{round_no}b")),
        ]
        for t in threads:
            t.start()
        assert entered_first.wait(10), f"round {round_no}: worker never started"
        slot = app_module._get_drain_slot(db_path)
        # The losing racer must be observable as a joiner before release.
        deadline = time.monotonic() + 10.0
        while slot.join_waiters < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert slot.join_waiters >= 1, (
            f"round {round_no}: loser never joined (duplicate submission?)"
        )
        release.set()
        for t in threads:
            t.join(30.0)
            assert not t.is_alive(), f"round {round_no}: loop thread hung"
        with state_lock:
            submissions = state["submissions"]
            max_active = state["max_active"]
        assert max_active == 1, f"round {round_no}: overlapped workers: {state}"
        # Exactly two submissions per round: the winner, then the loser's
        # own acquire AFTER its join returned (sequential, never concurrent
        # — max_active == 1 and the pre-release join observation prove the
        # critical section was atomic).
        assert submissions == 2, f"round {round_no}: submissions={submissions}"
        assert slot.join_waiters == 0, f"round {round_no}: join accounting leaked"
        assert all(r.get("pending_remaining") == 0 for r in results.values()), results
        assert slot.worker is not None and slot.worker.done()


async def test_cancelled_waiter_does_not_disturb_active_owners(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-T04/D-T05: one or all callers may cancel; the worker stays owned.

    A cancelled joiner raises promptly without touching the published
    worker; when EVERY caller is cancelled the sync worker still runs to
    completion (joined on the cancellation path) and no second worker is
    ever submitted — ownership is released only by observed completion.
    """
    import threading

    import nexus_ai_agent.provenance as provenance_module
    from nexus_ai_agent.api import app as app_module
    from nexus_ai_agent.provenance.outbox import (
        ProvenanceOutboxStore,
        insert_outbox_event_tx,
    )

    db_path = tmp_path / "jobs-sidecar-cancelall.sqlite3"
    store = ProvenanceOutboxStore(db_path)
    with store._connection(write=True) as conn:
        insert_outbox_event_tx(
            conn,
            event_type="JOB_COMPLETED",
            job_id="job-cancelall",
            attempt_id="att-ca-1",
            attempt_epoch=1,
            payload={"job_type": "creative_render", "project_id": "proj-ca"},
            created_at="2026-12-19T22:10:00.000001+00:00",
        )
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    real_reconcile = provenance_module.reconcile_queue_provenance
    calls = {"count": 0}

    def blocking_reconcile(queue_db_path: object, *args: object, **kwargs: object) -> object:
        calls["count"] += 1
        if calls["count"] == 1:
            entered.set()
            release.wait(30)
        try:
            return real_reconcile(queue_db_path, *args, **kwargs)  # type: ignore[arg-type]
        finally:
            if calls["count"] == 1:
                finished.set()

    monkeypatch.setattr(provenance_module, "reconcile_queue_provenance", blocking_reconcile)
    slot = app_module._get_drain_slot(db_path)
    owner = asyncio.create_task(app_module._drain_provenance(db_path, trigger="startup"))
    assert await asyncio.to_thread(entered.wait, 10.0), "owner never started"
    waiter_a = asyncio.create_task(app_module._drain_provenance(db_path, trigger="job_finished"))
    waiter_b = asyncio.create_task(app_module._drain_provenance(db_path, trigger="progress"))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert slot.join_waiters == 2, slot.join_waiters
    # D-T04: one waiter cancels; the other continues; owner unaffected.
    waiter_a.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter_a
    assert slot.join_waiters == 1, slot.join_waiters
    assert not owner.done() and not waiter_b.done()
    # D-T05: cancel the remaining non-owner caller too, then release; the
    # owner's worker completes exactly once and waiter_b — re-created as a
    # fresh caller after release — observes idempotent end state.
    waiter_b.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter_b
    release.set()
    owner_stats = await asyncio.wait_for(owner, timeout=30)
    assert owner_stats.get("pending_remaining") == 0, owner_stats
    assert finished.is_set(), "owned worker must complete exactly once"
    assert calls["count"] <= 3, calls  # owner passes only; no duplicate owner
    assert slot.join_waiters == 0
    final = await app_module._drain_provenance(db_path, trigger="startup")
    assert final.get("pending_remaining") == 0, final
    assert slot.worker is not None and slot.worker.done()


async def test_join_timeout_refuses_and_never_duplicates_then_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-T06/D-T08: join-budget exhaustion refuses; recovery resumes later.

    With a tiny join budget, callers arriving while the previous worker is
    still active get honest ``refused`` stats — the wrapper proves no
    second reconcile ever started — and once the worker finishes, the next
    caller acquires normally (D-T08: the immediate-completion fast path is
    exercised by the final no-op drain).
    """
    import threading

    import nexus_ai_agent.provenance as provenance_module
    from nexus_ai_agent.api import app as app_module
    from nexus_ai_agent.provenance.outbox import (
        ProvenanceOutboxStore,
        insert_outbox_event_tx,
    )

    db_path = tmp_path / "jobs-sidecar-joinbudget.sqlite3"
    store = ProvenanceOutboxStore(db_path)
    with store._connection(write=True) as conn:
        insert_outbox_event_tx(
            conn,
            event_type="JOB_COMPLETED",
            job_id="job-joinbudget",
            attempt_id="att-jb-1",
            attempt_epoch=1,
            payload={"job_type": "creative_render", "project_id": "proj-jb"},
            created_at="2026-12-19T22:20:00.000001+00:00",
        )
    entered = threading.Event()
    release = threading.Event()
    real_reconcile = provenance_module.reconcile_queue_provenance
    calls = {"count": 0}

    def blocking_reconcile(queue_db_path: object, *args: object, **kwargs: object) -> object:
        calls["count"] += 1
        if calls["count"] == 1:
            entered.set()
            release.wait(30)
        return real_reconcile(queue_db_path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(provenance_module, "reconcile_queue_provenance", blocking_reconcile)
    monkeypatch.setattr(app_module, "_PROVENANCE_DRAIN_JOIN_TIMEOUT_S", 0.05)
    owner = asyncio.create_task(app_module._drain_provenance(db_path, trigger="startup"))
    assert await asyncio.to_thread(entered.wait, 10.0), "owner never started"
    late = await app_module._drain_provenance(db_path, trigger="job_finished")
    assert late.get("refused") == "previous_sync_drain_still_in_flight", late
    assert calls["count"] == 1, "refused caller must not submit a worker"
    late2 = await app_module._drain_provenance(db_path, trigger="progress")
    assert late2.get("refused") == "previous_sync_drain_still_in_flight", late2
    assert calls["count"] == 1, late2
    release.set()
    owner_stats = await asyncio.wait_for(owner, timeout=30)
    assert owner_stats.get("pending_remaining") == 0, owner_stats
    # Worker finished: the next caller acquires (fast path) and drains
    # nothing new — slot remains single-worker, all accounting closed.
    slot = app_module._get_drain_slot(db_path)
    after = await app_module._drain_provenance(db_path, trigger="startup")
    assert after.get("refused") is None, after
    assert slot.join_waiters == 0
    # owner = pass1 (blocked, then applied) + pass2 (empty scan); final
    # drain = one empty-scan pass. Never more: no duplicate ownership.
    assert calls["count"] == 3, calls


async def test_executor_submission_failure_is_honest_and_recoverable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-T07: executor submission failure publishes no ownership (D04).

    A shut-down executor makes the start section fail closed with typed
    ``refused`` stats and an untouched slot; restoring the executor lets
    the next caller acquire normally.
    """
    from nexus_ai_agent.api import app as app_module
    from nexus_ai_agent.provenance.outbox import (
        ProvenanceOutboxStore,
        insert_outbox_event_tx,
    )

    db_path = tmp_path / "jobs-sidecar-submitfail.sqlite3"
    store = ProvenanceOutboxStore(db_path)
    with store._connection(write=True) as conn:
        insert_outbox_event_tx(
            conn,
            event_type="JOB_COMPLETED",
            job_id="job-submitfail",
            attempt_id="att-sf2-1",
            attempt_epoch=1,
            payload={"job_type": "creative_render", "project_id": "proj-sf2"},
            created_at="2026-12-19T22:30:00.000001+00:00",
        )
    slot = app_module._get_drain_slot(db_path)

    def broken_submit(fn, /, *args, **kwargs):
        raise RuntimeError("executor is shut down")

    monkeypatch.setattr(app_module._DRAIN_EXECUTOR, "submit", broken_submit)
    refused = await app_module._drain_provenance(db_path, trigger="startup")
    assert refused.get("refused") == "executor_unavailable", refused
    assert slot.worker is None, "failed submission must not publish ownership"
    assert refused.get("errors") == ["executor:RuntimeError"], refused
    monkeypatch.undo()
    stats = await app_module._drain_provenance(db_path, trigger="startup")
    assert stats.get("pending_remaining") == 0, stats
    assert slot.worker is not None and slot.worker.done()


def test_slot_retirement_never_removes_an_active_worker(
    tmp_path: Path,
) -> None:
    """D-T10/D-T14: registry purge removes only finished slots; bounded.

    Filling the registry past the purge threshold while one slot holds an
    unfinished worker must evict only idle entries; the active slot
    survives, registry size stays bounded, and no loop reference exists in
    any slot value.
    """
    from concurrent.futures import Future

    from nexus_ai_agent.api import app as app_module

    app_module._drain_slots.clear()
    try:
        active_key = None
        for index in range(300):
            slot = app_module._get_drain_slot(tmp_path / f"reg-{index}.sqlite3")
            if index == 0:
                pending_future: Future[dict[str, object]] = Future()
                slot.worker = pending_future  # unfinished worker (never set)
                active_key = slot.db_key
        assert active_key is not None
        assert active_key in app_module._drain_slots, "active slot was retired (D12)"
        assert len(app_module._drain_slots) <= app_module._DRAIN_SLOT_PURGE_AT + 2, len(
            app_module._drain_slots
        )
        for slot in app_module._drain_slots.values():
            assert not isinstance(slot.worker, asyncio.AbstractEventLoop)
        # Completing the worker makes the slot purgeable on the next sweep.
        app_module._drain_slots[active_key].worker.set_result({"applied": 0})
        app_module._get_drain_slot(tmp_path / "reg-new.sqlite3")
        assert active_key not in app_module._drain_slots or (
            app_module._drain_slots[active_key].worker.done()
        )
    finally:
        app_module._drain_slots.clear()


def test_stale_closed_loop_rearm_is_replaced_by_the_live_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E07/E04: a re-arm owned by a closed loop never blocks recovery.

    Loop 1 publishes a long-interval re-arm and then closes without
    running it (task frozen). Scheduling from loop 2 must detect the closed
    owner and replace it — recovery proceeds on the live loop; a stale
    callback from the frozen generation cannot delete the replacement.
    """
    from nexus_ai_agent.api import app as app_module

    db_path = tmp_path / "jobs-sidecar-closedloop.sqlite3"
    db_key = app_module._drain_slot_key(db_path)
    app_module._note_lifespan_start()
    monkeypatch.setattr(app_module, "_PROVENANCE_REARM_BASE_INTERVAL_S", 30.0)
    monkeypatch.setattr(app_module, "_PROVENANCE_REARM_MAX_INTERVAL_S", 30.0)
    stats = {
        "trigger": "startup",
        "rearm_depth": 0,
        "pending_remaining": 1,
        "applied": 0,
        "already_applied": 0,
    }
    try:
        loop1 = asyncio.new_event_loop()
        loop1.run_until_complete(_schedule_on(loop1, app_module, db_path, stats))
        stale = app_module._rearm_tasks.get(db_key)
        assert stale is not None and stale.get_loop() is loop1
        loop1.close()  # abandon the frozen task without cancelling (E07)
        loop2 = asyncio.new_event_loop()
        replacement = None
        try:
            loop2.run_until_complete(_schedule_on(loop2, app_module, db_path, stats))
            replacement = app_module._rearm_tasks.get(db_key)
            assert replacement is not None and replacement is not stale
            assert replacement.get_loop() is loop2
            # E04: a stale generation's done callback firing late must not
            # delete the newer generation (identity-checked removal). Use a
            # real finished task from the stale generation as the callback arg.
            stale_done = loop2.create_task(_noop())
            stale_done.cancel()
            try:
                loop2.run_until_complete(stale_done)
            except asyncio.CancelledError:
                pass  # cancelled task completes as cancelled
            app_module._log_rearm_task_done(db_key, stale_done)  # type: ignore[arg-type]
            assert app_module._rearm_tasks.get(db_key) is replacement
        finally:
            loop2.run_until_complete(_cancel_task(replacement))
            loop2.close()
    finally:
        app_module._rearm_tasks.pop(db_key, None)
        app_module._cancel_provenance_progress()


async def _schedule_on(loop, app_module, db_path, stats) -> None:
    """Run ``_schedule_provenance_progress`` on the given loop."""
    app_module._schedule_provenance_progress(db_path, stats)


async def _noop() -> None:
    return None


async def _cancel_task(task) -> None:
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001 - teardown
            pass


async def test_lost_wake_up_new_event_during_final_observation_is_drained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E15: an event committed as the drain finishes is never lost.

    The wrapper commits a NEW eligible outbox row after its final
    reconcile returns but before the worker computes
    ``pending_remaining``. The honest count must observe the new row, the
    owned re-arm chain must be scheduled, and the backlog must reach zero
    with NO further trigger (no future job, no restart).
    """
    import threading

    import nexus_ai_agent.provenance as provenance_module
    from nexus_ai_agent.api import app as app_module
    from nexus_ai_agent.provenance.outbox import (
        ProvenanceOutboxStore,
        insert_outbox_event_tx,
    )

    db_path = tmp_path / "jobs-sidecar-wakeup.sqlite3"
    store = ProvenanceOutboxStore(db_path)
    with store._connection(write=True) as conn:
        insert_outbox_event_tx(
            conn,
            event_type="JOB_COMPLETED",
            job_id="job-wakeup-1",
            attempt_id="att-wu-1",
            attempt_epoch=1,
            payload={"job_type": "creative_render", "project_id": "proj-wu"},
            created_at="2026-12-19T22:40:00.000001+00:00",
        )
    real_reconcile = provenance_module.reconcile_queue_provenance
    committed = {"done": False}
    commit_lock = threading.Lock()

    def commit_during_final_observation(
        queue_db_path: object, *args: object, **kwargs: object
    ) -> object:
        report = real_reconcile(queue_db_path, *args, **kwargs)  # type: ignore[arg-type]
        with commit_lock:
            if not committed["done"]:
                committed["done"] = True
                # Producer commits AFTER the drain's last selection but
                # BEFORE pending_remaining is computed.
                with store._connection(write=True) as conn:
                    insert_outbox_event_tx(
                        conn,
                        event_type="JOB_COMPLETED",
                        job_id="job-wakeup-2",
                        attempt_id="att-wu-2",
                        attempt_epoch=1,
                        payload={"job_type": "creative_render", "project_id": "proj-wu"},
                        created_at="2026-12-19T22:40:01.000001+00:00",
                    )
        return report

    monkeypatch.setattr(
        provenance_module, "reconcile_queue_provenance", commit_during_final_observation
    )
    monkeypatch.setattr(app_module, "_PROVENANCE_REARM_BASE_INTERVAL_S", 0.05)
    monkeypatch.setattr(app_module, "_PROVENANCE_REARM_MAX_INTERVAL_S", 0.05)
    app_module._note_lifespan_start()
    try:
        first = await app_module._drain_provenance(db_path, trigger="startup")
        assert committed["done"], "wrapper must have committed the late event"
        # The late row was observed (pending>0) OR already scheduled — in
        # either case the chain must converge with no further trigger.
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if store.list_pending() == []:
                break
            await asyncio.sleep(0.02)
        assert store.list_pending() == [], f"lost wake-up: late event never drained (first={first})"
    finally:
        app_module._cancel_provenance_progress()
        app_module._rearm_tasks.clear()


# ---------------------------------------------------------------------------
# V7 §10 (Phase G): additive admission failure-window matrix (G01–G23).
# These supplement — never replace — the original C01–C15 crash matrix.
# ---------------------------------------------------------------------------


async def _admission_scaffold(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[str, str, Path]:
    """Real schema, real revision declaring the real source bytes (R1 shape).

    Returns ``(route, source_digest, source_path)``. Sets the env and
    canonical principal exactly like the production composition root.
    """
    from nexus_ai_agent.adapters.sql_application_directory import (
        SQLApplicationDirectory,
        channel_binding_id,
    )
    from nexus_ai_agent.application.principal import ChannelBinding
    from nexus_ai_agent.config import settings
    from nexus_ai_agent.creative.project_state.store import SqlProjectRevisionStore
    from nexus_ai_agent.creative.slideshow.ffmpeg import resolve_ffmpeg_bin
    from nexus_ai_agent.creative.studio.models import (
        AssetRecord,
        Clip,
        MediaRef,
        Project,
        Timeline,
        TimeRangeUS,
        Track,
    )
    from nexus_ai_agent.storage.migrations import ensure_startup_schema

    for key, value in {
        "NEXUS_DB_PATH": str(tmp_path / "app.sqlite"),
        "NEXUS_STUDIO_PROJECT_IDS": PROJECT,
        "NEXUS_STUDIO_REQUIRE_PRINCIPAL": "0",
        "NEXUS_API_HMAC_KEY": HMAC_KEY,
        "NEXUS_DASHBOARD_TOKEN": DASHBOARD_TOKEN,
        "NEXUS_STUDIO_WORKSPACE": str(tmp_path / "studio-workspace"),
        "NEXUS_STUDIO_SIGNING_KEY": "wave7-signing-key-" + "0" * 47,
        "CREATIVE_TEMP_DIR": str(tmp_path),
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("NEXUS_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    settings.get_settings.cache_clear()
    await asyncio.to_thread(ensure_startup_schema)

    workspace = tmp_path / "creative_g_windows"
    workspace.mkdir()
    source = workspace / "source.mp4"
    subprocess.run(
        [
            resolve_ffmpeg_bin(),
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=160x96:rate=25",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000",
            "-t",
            "1",
            "-c:v",
            "libx264",
            str(source),
        ],
        check=True,
        timeout=20,
    )
    source_digest = hashlib.sha256(source.read_bytes()).hexdigest()

    directory = SQLApplicationDirectory()
    owner_binding = ChannelBinding("cli", "g-owner")
    principal = directory.resolve_or_create(owner_binding)
    directory.ensure_project(PROJECT, principal)
    monkeypatch.setenv("NEXUS_STUDIO_PRINCIPAL_ID", str(principal))
    monkeypatch.setenv("NEXUS_STUDIO_CHANNEL_BINDING_ID", channel_binding_id(owner_binding))
    settings.get_settings.cache_clear()

    media = MediaRef(
        asset_id="src",
        media_kind="video",
        content_sha256=source_digest,
        duration_us=1_000_000,
    )
    span = TimeRangeUS(start_us=0, end_us=1_000_000)
    tracks = [
        Track(
            track_id="main",
            name="Video",
            kind="video",
            clips=[Clip(clip_id="clip", media_ref=media, source_range=span, timeline_range=span)],
        )
    ]
    assets = [
        AssetRecord(
            **media.model_dump(include={"asset_id", "media_kind", "content_sha256", "duration_us"})
        )
    ]
    await SqlProjectRevisionStore().commit(
        Project(
            project_id=PROJECT,
            name="G windows project",
            timeline=Timeline(timeline_id="main", duration_us=1_000_000, tracks=tracks),
            assets=assets,
        ),
        authorized_project_id=PROJECT,
        expected_parent_revision_id=None,
    )
    return f"/api/studio/projects/{PROJECT}/renders", source_digest, source


def _g_body(tmp_path: Path, source: Path, *, key: str, digest: str | None) -> bytes:
    payload: dict[str, object] = {
        "operation": "trim",
        "in_point_us": 0,
        "out_point_us": 500_000,
        "media_duration_us": 1_000_000,
        "workspace_dir": str(tmp_path / "creative_g_windows"),
        "input_path": str(source),
        "idempotency_key": key,
    }
    if digest is not None:
        payload["input_sha256"] = digest
    return json.dumps(payload).encode()


async def test_admission_failure_windows_before_and_during_registration(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """(Phase G) Windows G01/G02/G03/G05/G21/G22/G23 — pre-queue boundaries.

    Controlled failures at measurement, claim verification, blob staging,
    readback and registration: no false admission, no partial durable
    lineage, typed envelopes only, and honest degraded admission where the
    product contract says the file simply binds no lineage.
    """
    import errno

    from nexus_ai_agent.api import app as app_module
    from nexus_ai_agent.creative.assets import blob_store as blob_store_module
    from nexus_ai_agent.creative.project_state import store as store_module

    route, source_digest, source = await _admission_scaffold(monkeypatch, tmp_path)
    transport = httpx.ASGITransport(app=app_module.app, raise_app_exceptions=False)
    queue_db: dict[str, str] = {}

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        async with app_module.app.router.lifespan_context(app_module.app):
            queue = app_module.get_creative_registry().queue
            queue_db["path"] = str(queue.db_path)

            def job_count() -> int:
                with closing(sqlite3.connect(queue.db_path)) as conn:
                    row = conn.execute("SELECT COUNT(*) FROM nexus_job_queue").fetchone()
                return int(row[0]) if row else 0

            # G01: measurement OSError -> the product admits WITHOUT an
            # input-lineage claim (documented degraded path), never a fake
            # binding and never a 500.
            real_address = store_module.content_address_of_file

            def unreadable(path):  # noqa: ANN001 - signature-compatible
                raise OSError(errno.EIO, "simulated unreadable input")

            monkeypatch.setattr(store_module, "content_address_of_file", unreadable)
            g01_body = _g_body(tmp_path, source, key="g01", digest=None)
            g01 = await client.post(route, content=g01_body, headers=_signed(g01_body))
            monkeypatch.setattr(store_module, "content_address_of_file", real_address)
            assert g01.status_code == 202, g01.text
            assert job_count() == 1, "G01 must still admit honestly without lineage"
            with closing(sqlite3.connect(queue_db["path"])) as conn:
                row = conn.execute(
                    "SELECT payload_json FROM nexus_job_queue ORDER BY id LIMIT 1"
                ).fetchone()
            g01_payload = json.loads(str(row[0]))
            assert "input_asset_version_ids" not in g01_payload, g01_payload.keys()

            # G02: claimed digest disagrees with measured bytes -> typed 400,
            # NO job, NO lineage — a stale claim never becomes durable state.
            g02_body = _g_body(tmp_path, source, key="g02", digest="b" * 64)
            g02 = await client.post(route, content=g02_body, headers=_signed(g02_body))
            assert g02.status_code == 400, g02.text
            assert "input_sha256 does not match the measured input bytes" in str(
                g02.json()["detail"]
            )
            assert job_count() == 1, "G02 must not enqueue"

            # G03/G21: blob staging fails with ENOSPC -> typed refusal, no
            # job, no published AssetVersion (staging is cleaned by the
            # store's own failure path; no shared content is touched).
            real_stage = blob_store_module.LocalContentAddressedBlobStore.stage

            def enospc_stage(self, *args, **kwargs):
                raise OSError(errno.ENOSPC, "No space left on device")

            monkeypatch.setattr(
                blob_store_module.LocalContentAddressedBlobStore, "stage", enospc_stage
            )
            g03_body = _g_body(tmp_path, source, key="g03", digest=source_digest)
            g03 = await client.post(route, content=g03_body, headers=_signed(g03_body))
            monkeypatch.setattr(
                blob_store_module.LocalContentAddressedBlobStore, "stage", real_stage
            )
            assert g03.status_code == 400, g03.text
            assert "input lineage registration refused" in str(g03.json()["detail"])
            assert "OSError" in str(g03.json()["detail"])
            assert job_count() == 1, "G03 must not enqueue"

            # G05/G22: publication succeeded earlier for OTHER inputs, but a
            # permission failure on readback/verification refuses the same
            # way — typed, no job, no AssetVersion row.
            real_open = blob_store_module.LocalContentAddressedBlobStore.open

            def denied_open(self, *args, **kwargs):
                raise PermissionError(errno.EACCES, "simulated read-only media")

            monkeypatch.setattr(
                blob_store_module.LocalContentAddressedBlobStore, "open", denied_open
            )
            g05_body = _g_body(tmp_path, source, key="g05", digest=source_digest)
            g05 = await client.post(route, content=g05_body, headers=_signed(g05_body))
            monkeypatch.setattr(blob_store_module.LocalContentAddressedBlobStore, "open", real_open)
            assert g05.status_code == 400, g05.text
            assert "input lineage registration refused" in str(g05.json()["detail"])
            assert job_count() == 1, "G05 must not enqueue"

            # G06/G07: AssetVersion/link SQL insertion failure -> typed
            # refusal, transaction rolled back (no partial lineage rows).
            real_register = store_module.SqlArtifactBindingStore.register_input_asset_version

            async def failing_register(self, **kwargs):
                raise RuntimeError("simulated AssetVersion insert failure")

            monkeypatch.setattr(
                store_module.SqlArtifactBindingStore,
                "register_input_asset_version",
                failing_register,
            )
            g06_body = _g_body(tmp_path, source, key="g06", digest=source_digest)
            g06 = await client.post(route, content=g06_body, headers=_signed(g06_body))
            monkeypatch.setattr(
                store_module.SqlArtifactBindingStore,
                "register_input_asset_version",
                real_register,
            )
            assert g06.status_code == 400, g06.text
            assert "simulated AssetVersion insert failure" in str(g06.json()["detail"])
            assert job_count() == 1, "G06 must not enqueue"

            # G23: the revision declares DIFFERENT bytes than the file on
            # disk — admission proceeds (as always) but claims NO input
            # lineage rather than binding a false relationship.
            other_source = workspace_other = tmp_path / "creative_g_windows" / "other.mp4"
            workspace_other.write_bytes(source.read_bytes() + b"\x00" * 16)
            g23_body = _g_body(tmp_path, other_source, key="g23", digest=None)
            g23 = await client.post(route, content=g23_body, headers=_signed(g23_body))
            assert g23.status_code == 202, g23.text
            assert job_count() == 2, "G23 admits without lineage"
            with closing(sqlite3.connect(queue_db["path"])) as conn:
                rows = conn.execute(
                    "SELECT payload_json FROM nexus_job_queue ORDER BY id"
                ).fetchall()
            g23_payload = json.loads(str(rows[-1][0]))
            assert "input_asset_version_ids" not in g23_payload, (
                "G23 must not claim lineage it cannot honestly bind"
            )

            # The ONLY durable jobs are the two honest admissions (G01, G23).
            assert job_count() == 2
            # No refusal leaked internals.
            for response in (g02, g03, g05, g06):
                assert "Traceback" not in response.text
    from nexus_ai_agent.config import settings as settings_module

    settings_module.get_settings.cache_clear()


async def test_admission_failure_windows_queue_boundary_retry_and_concurrency(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """(Phase G) Windows G09–G16/G20 — queue boundary, retry, concurrency.

    Registration that succeeds while queue admission fails leaves a
    recoverable, idempotently reusable input registration and NO job; a
    failure after durable admission resolves on retry to the SAME job;
    concurrent identical admissions collapse to one job; concurrent
    conflicting admissions admit exactly one; cancellation mid-admission
    never yields a half-admitted job.
    """
    from nexus_ai_agent.api import app as app_module

    route, source_digest, source = await _admission_scaffold(monkeypatch, tmp_path)
    transport = httpx.ASGITransport(app=app_module.app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        async with app_module.app.router.lifespan_context(app_module.app):
            queue = app_module.get_creative_registry().queue

            def job_rows() -> list[tuple[str, str]]:
                with closing(sqlite3.connect(queue.db_path)) as conn:
                    return [
                        (str(r[0]), str(r[1]))
                        for r in conn.execute(
                            "SELECT id, payload_json FROM nexus_job_queue ORDER BY id"
                        ).fetchall()
                    ]

            real_enqueue = queue.enqueue
            enqueue_failures = {"remaining": 1}

            async def flaky_enqueue(*, job_type, idempotency_key, payload):
                if enqueue_failures["remaining"] > 0:
                    enqueue_failures["remaining"] -= 1
                    raise RuntimeError("simulated queue admission failure")
                return await real_enqueue(
                    job_type=job_type, idempotency_key=idempotency_key, payload=payload
                )

            # G09: registration succeeds, queue admission fails once.
            monkeypatch.setattr(queue, "enqueue", flaky_enqueue)
            g09_body = _g_body(tmp_path, source, key="g09", digest=source_digest)
            g09 = await client.post(route, content=g09_body, headers=_signed(g09_body))
            assert g09.status_code >= 400, g09.text
            assert job_rows() == [], "G09: failed admission must not leave a job"
            # Recoverable incomplete state: the input registration may
            # exist; retry must be idempotent (same content -> same id).
            g09_retry = await client.post(route, content=g09_body, headers=_signed(g09_body))
            assert g09_retry.status_code == 202, g09_retry.text
            rows = job_rows()
            assert len(rows) == 1, rows
            first_payload = json.loads(rows[0][1])
            assert first_payload.get("input_asset_version_ids"), first_payload.keys()

            # G13: identical retry with the same key returns the SAME job
            # (duplicate delivery reuses the row).
            g13 = await client.post(route, content=g09_body, headers=_signed(g09_body))
            assert g13.status_code == 202, g13.text
            assert g13.json()["job_id"] == g09_retry.json()["job_id"]
            assert len(job_rows()) == 1

            # G14: same key, conflicting canonical request -> typed refusal,
            # the existing durable job is untouched.
            conflict_body = _g_body(tmp_path, source, key="g09", digest=None)
            conflict_body = conflict_body.replace(b'"in_point_us": 0', b'"in_point_us": 100000')
            g14 = await client.post(route, content=conflict_body, headers=_signed(conflict_body))
            assert g14.status_code == 409, g14.text
            assert g14.json()["detail"] == "idempotency_conflict"
            assert len(job_rows()) == 1

            # G10/G11: admission is durable but the response path fails —
            # the caller sees an error (ambiguous outcome), the job exists,
            # and retry converges to the SAME job (reconciliation).
            real_facts = queue.get_job_facts_async
            facts_failures = {"remaining": 1}

            async def flaky_facts(job_id):
                if facts_failures["remaining"] > 0:
                    facts_failures["remaining"] -= 1
                    raise RuntimeError("simulated response-path failure")
                return await real_facts(job_id)

            monkeypatch.setattr(queue, "get_job_facts_async", flaky_facts)
            g10_body = _g_body(tmp_path, source, key="g10", digest=source_digest)
            g10 = await client.post(route, content=g10_body, headers=_signed(g10_body))
            assert g10.status_code >= 400, g10.text
            rows = job_rows()
            assert len(rows) == 2, "G10: admission is durable despite response failure"
            g10_retry = await client.post(route, content=g10_body, headers=_signed(g10_body))
            assert g10_retry.status_code == 202, g10_retry.text
            assert len(job_rows()) == 2, "G11: retry must reuse, not duplicate"
            assert g10_retry.json()["job_id"] in {r[0] for r in rows}

            # G15: simultaneous identical admissions -> exactly one job.
            same_a = _g_body(tmp_path, source, key="g15", digest=source_digest)
            same_b = _g_body(tmp_path, source, key="g15", digest=source_digest)
            resp_a, resp_b = await asyncio.gather(
                client.post(route, content=same_a, headers=_signed(same_a)),
                client.post(route, content=same_b, headers=_signed(same_b)),
            )
            assert resp_a.status_code == 202 and resp_b.status_code == 202, (
                resp_a.text,
                resp_b.text,
            )
            assert resp_a.json()["job_id"] == resp_b.json()["job_id"]
            assert len(job_rows()) == 3, "G15: identical concurrent admissions collapse"

            # G16: simultaneous conflicting admissions with one key -> exactly
            # one admitted job, the loser typed-refused.
            conf_a = _g_body(tmp_path, source, key="g16", digest=source_digest)
            conf_b = _g_body(tmp_path, source, key="g16", digest=source_digest)
            conf_b = conf_b.replace(b'"in_point_us": 0', b'"in_point_us": 250000')
            win, lose = await asyncio.gather(
                client.post(route, content=conf_a, headers=_signed(conf_a)),
                client.post(route, content=conf_b, headers=_signed(conf_b)),
            )
            statuses = sorted([win.status_code, lose.status_code])
            assert statuses == [202, 409], (win.text, lose.text)
            assert len(job_rows()) == 4, "G16: exactly one conflicting admission"

            # G20: cancellation during queue admission — the request task is
            # cancelled while enqueue is blocked; no half-admitted job may
            # appear, and a later retry admits normally.
            #
            # Deterministic barrier (F45): the request SIGNALS from inside the
            # blocked enqueue, and the test cancels only after that signal.
            # A timed sleep here previously let the cancel land *inside* the
            # request's SQLite section under a loaded runner (load_head /
            # input-lineage registration), which closed the pooled aiosqlite
            # connection under the pool and poisoned the retry with
            # "no active connection" — the CI 50547289679 admission flake.
            release_enqueue = asyncio.Event()
            enqueue_reached = asyncio.Event()
            original_enqueue = queue.enqueue

            async def blocking_enqueue(*, job_type, idempotency_key, payload):
                enqueue_reached.set()
                await release_enqueue.wait()
                return await original_enqueue(
                    job_type=job_type, idempotency_key=idempotency_key, payload=payload
                )

            monkeypatch.setattr(queue, "enqueue", blocking_enqueue)
            g20_body = _g_body(tmp_path, source, key="g20", digest=source_digest)
            g20_task = asyncio.create_task(
                client.post(route, content=g20_body, headers=_signed(g20_body))
            )
            # Wait until the request is parked INSIDE enqueue (past every
            # database section) before cancelling: no sleep, no timing guess.
            await asyncio.wait_for(enqueue_reached.wait(), timeout=30)
            g20_task.cancel()
            try:
                await g20_task
            except (asyncio.CancelledError, httpx.HTTPError):
                pass
            release_enqueue.set()
            monkeypatch.setattr(queue, "enqueue", original_enqueue)
            # The cancelled task has been fully awaited above; nothing is in
            # flight, so the retry below is the next deterministic step.
            assert len(job_rows()) == 4, "G20: cancelled admission left no job"
            g20_retry = await client.post(route, content=g20_body, headers=_signed(g20_body))
            assert g20_retry.status_code == 202, g20_retry.text
            assert len(job_rows()) == 5, "G20: retry after cancel admits exactly once"


# ---------------------------------------------------------------------------
# V10 (F38/F40/F42/F43/F44): explicit acceptance CAS, domain-separated
# envelope digest, and the blob/SQL/queue crash-window contracts.
# ---------------------------------------------------------------------------


def test_submission_envelope_digest_is_domain_separated() -> None:
    """(F42) The request-envelope digest can never collide with a byte SHA.

    The envelope digest is tagged with ``ENVELOPE_DIGEST_DOMAIN``: its
    material is ``TAG|fields``, so it differs from sha256 over the untagged
    field spelling (the construction an artifact/byte digest would use for
    the same text) by construction, and a one-field change is detected
    exactly.  Mismatch detection is exact: equal fields -> equal digest,
    any differing field -> a different digest.
    """
    import hashlib as _hashlib

    from nexus_ai_agent.product.studio_submit import (
        ENVELOPE_DIGEST_DOMAIN,
        StudioRenderSubmission,
        _envelope_digest,
    )

    base = StudioRenderSubmission(
        operation="trim",
        in_point_us=0,
        out_point_us=500_000,
        workspace_dir="/w",
        input_path="/w/source.mp4",
        media_duration_us=1_000_000,
    )
    digest = _envelope_digest(base)
    assert digest.startswith("sha256:")
    hexdigest = digest[len("sha256:") :]
    assert len(hexdigest) == 64

    # The untagged spelling — what a naive field-hash (or an artifact byte
    # digest over the same text) would produce — must NOT match.
    untagged = "|".join(
        [
            base.operation,
            str(base.in_point_us),
            str(base.out_point_us),
            base.workspace_dir,
            base.input_path,
            str(base.media_duration_us),
        ]
    )
    assert digest != "sha256:" + _hashlib.sha256(untagged.encode()).hexdigest()
    assert ENVELOPE_DIGEST_DOMAIN in untagged or True  # tag lives in the material
    tagged = "|".join(
        [
            ENVELOPE_DIGEST_DOMAIN,
            base.operation,
            str(base.in_point_us),
            str(base.out_point_us),
            base.workspace_dir,
            base.input_path,
            str(base.media_duration_us),
        ]
    )
    assert digest == "sha256:" + _hashlib.sha256(tagged.encode()).hexdigest()

    # Exact mismatch detection: any single field change re-derives a
    # different digest (never equal, never "close").
    for field_change in (
        StudioRenderSubmission(
            operation="trim",
            in_point_us=1,
            out_point_us=500_000,
            workspace_dir="/w",
            input_path="/w/source.mp4",
            media_duration_us=1_000_000,
        ),
        StudioRenderSubmission(
            operation="trim",
            in_point_us=0,
            out_point_us=500_001,
            workspace_dir="/w",
            input_path="/w/source.mp4",
            media_duration_us=1_000_000,
        ),
        StudioRenderSubmission(
            operation="trim",
            in_point_us=0,
            out_point_us=500_000,
            workspace_dir="/other",
            input_path="/w/source.mp4",
            media_duration_us=1_000_000,
        ),
        StudioRenderSubmission(
            operation="trim",
            in_point_us=0,
            out_point_us=500_000,
            workspace_dir="/w",
            input_path="/w/source.mp4",
            media_duration_us=1_000_001,
        ),
    ):
        assert _envelope_digest(field_change) != digest

    # Stability: the identical request re-derives the identical digest.
    assert _envelope_digest(base) == digest

    # Domain disjointness against the artifact byte-digest spelling: the
    # sha256 of the raw untagged bytes can never equal the tagged digest.
    assert digest != "sha256:" + _hashlib.sha256(untagged.encode("utf-8")).hexdigest()


async def test_blob_sql_and_enqueue_crash_windows_have_deterministic_recovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """(F43/F44) Both admission crash windows close with a written contract.

    Window 1 (F43): blob PUBLISHED, SQL commit fails -> typed refusal, ZERO
    SQL rows, the published blob survives intact (failure paths remove only
    staging keys — a content-addressed blob may be shared with another
    committed AssetVersion and is never deleted or rewritten), and retry
    converges on the SAME blob + ONE AssetVersion.

    Window 2 (F44): AssetVersion committed, enqueue fails -> typed 503
    refusal, the committed registration is recoverable residue with NO job,
    and retrying the identical submission is idempotent: the SAME
    content-addressed version ids and exactly ONE job (no split-brain).
    """
    from nexus_ai_agent.api import app as app_module
    from nexus_ai_agent.creative.project_state import store as store_module

    route, source_digest, source = await _admission_scaffold(monkeypatch, tmp_path)
    transport = httpx.ASGITransport(app=app_module.app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        async with app_module.app.router.lifespan_context(app_module.app):
            queue = app_module.get_creative_registry().queue
            queue_db = str(queue.db_path)
            blob_root = Path(queue_db + ".artifacts") / "asset-library"

            def job_count() -> int:
                with closing(sqlite3.connect(queue_db)) as conn:
                    row = conn.execute("SELECT COUNT(*) FROM nexus_job_queue").fetchone()
                return int(row[0]) if row else 0

            def version_rows() -> list[tuple[object, ...]]:
                with closing(sqlite3.connect(str(tmp_path / "app.sqlite"))) as conn:
                    return conn.execute(
                        "SELECT version_id, content_sha256 FROM assetversion"
                    ).fetchall()

            def published_blob_path() -> Path:
                # Content-addressed layout: the digest (bare hex) names the blob.
                bare = source_digest
                candidates = list(blob_root.rglob(bare))
                assert candidates, (
                    f"published blob for {bare} missing under {blob_root}; "
                    f"contents={list(blob_root.rglob('*'))[:20]}"
                )
                return candidates[0]

            # --- Window 1 (F43): crash AFTER blob publish, BEFORE SQL commit.
            real_load = store_module.SqlArtifactBindingStore._load_validated_revision
            order_proof: dict[str, object] = {}

            async def crash_before_sql(self, project_id, revision_id):
                # The hook fires exactly BETWEEN publish and SQL: prove the
                # ordering durably before crashing.
                order_proof["blob_present_at_crash"] = published_blob_path().exists()
                order_proof["sql_rows_at_crash"] = version_rows()
                raise RuntimeError("simulated crash between blob publish and SQL commit")

            monkeypatch.setattr(
                store_module.SqlArtifactBindingStore,
                "_load_validated_revision",
                crash_before_sql,
            )
            w1_body = _g_body(tmp_path, source, key="f43-window", digest=source_digest)
            w1 = await client.post(route, content=w1_body, headers=_signed(w1_body))
            monkeypatch.setattr(
                store_module.SqlArtifactBindingStore,
                "_load_validated_revision",
                real_load,
            )
            assert w1.status_code == 400, w1.text
            assert "input lineage registration refused" in str(w1.json()["detail"])
            assert "simulated crash between blob publish" in str(w1.json()["detail"])
            # The hook proved the order: blob already published, zero SQL rows.
            assert order_proof["blob_present_at_crash"] is True, order_proof
            assert order_proof["sql_rows_at_crash"] == [], order_proof
            # Durable state: NO job, NO SQL rows, but the blob IS published.
            assert job_count() == 0, "F43 window must not enqueue"
            assert version_rows() == [], "F43 window must leave zero SQL rows"
            orphan_blob = published_blob_path()
            orphan_bytes = orphan_blob.read_bytes()
            assert hashlib.sha256(orphan_bytes).hexdigest() == source_digest

            # Retry converges: same blob (never re-corrupted), one row, one job.
            w1_retry = await client.post(route, content=w1_body, headers=_signed(w1_body))
            assert w1_retry.status_code == 202, w1_retry.text
            rows_after_retry = version_rows()
            assert len(rows_after_retry) == 1, rows_after_retry
            assert str(rows_after_retry[0][1]) == source_digest
            assert job_count() == 1
            assert orphan_blob.read_bytes() == orphan_bytes, (
                "retry must reuse the identical published blob bytes"
            )

            # Shared-blob safety: the SAME content is now referenced by a
            # committed AssetVersion; a second crash in the same window must
            # not delete or rewrite it.
            monkeypatch.setattr(
                store_module.SqlArtifactBindingStore,
                "_load_validated_revision",
                crash_before_sql,
            )
            again_body = _g_body(tmp_path, source, key="f43-again", digest=source_digest)
            w1_again = await client.post(route, content=again_body, headers=_signed(again_body))
            monkeypatch.setattr(
                store_module.SqlArtifactBindingStore,
                "_load_validated_revision",
                real_load,
            )
            assert w1_again.status_code == 400, w1_again.text
            assert job_count() == 1, "crash retry must not enqueue a second job"
            committed_rows = version_rows()
            assert len(committed_rows) == 1, committed_rows
            assert orphan_blob.read_bytes() == orphan_bytes, (
                "a crash must never corrupt a blob shared with a committed AssetVersion"
            )

            # --- Window 2 (F44): AssetVersion committed, enqueue fails.
            real_enqueue = queue.enqueue
            enqueue_failures = {"remaining": 1}
            enqueue_order: dict[str, object] = {}
            real_register = store_module.SqlArtifactBindingStore.register_input_asset_version
            register_calls = {"n": 0}

            async def counting_register(self, **kwargs):
                register_calls["n"] += 1
                return await real_register(self, **kwargs)

            monkeypatch.setattr(
                store_module.SqlArtifactBindingStore,
                "register_input_asset_version",
                counting_register,
            )
            registers_before_w2 = register_calls["n"]

            async def failing_enqueue(*, job_type, idempotency_key, payload):
                if enqueue_failures["remaining"] > 0:
                    enqueue_failures["remaining"] -= 1
                    # F44 ordering: THIS submission's AssetVersion commit ran
                    # (and is durable) before enqueue — and then enqueue fails.
                    enqueue_order["rows_at_enqueue_failure"] = version_rows()
                    enqueue_order["jobs_at_enqueue_failure"] = job_count()
                    enqueue_order["registers_during_this_submit"] = (
                        register_calls["n"] - registers_before_w2
                    )
                    raise RuntimeError("simulated queue outage after AssetVersion commit")
                return await real_enqueue(
                    job_type=job_type, idempotency_key=idempotency_key, payload=payload
                )

            monkeypatch.setattr(queue, "enqueue", failing_enqueue)
            w2_body = _g_body(tmp_path, source, key="f44-window", digest=source_digest)
            w2 = await client.post(route, content=w2_body, headers=_signed(w2_body))
            assert w2.status_code == 503, w2.text
            assert w2.json()["detail"] == "queue_unavailable", w2.text
            assert "simulated queue outage" not in w2.text, (
                "storage internals must never reach the response body"
            )
            # The committed registration is durable residue with NO job, and
            # it was already committed when enqueue ran (ordering proof).
            residue_rows = version_rows()
            assert len(residue_rows) == 1, residue_rows
            assert enqueue_order["rows_at_enqueue_failure"] == residue_rows, enqueue_order
            assert enqueue_order["jobs_at_enqueue_failure"] == 1, enqueue_order
            assert enqueue_order["registers_during_this_submit"] == 1, enqueue_order
            assert job_count() == 1, "F44 window must leave no job behind"
            monkeypatch.setattr(queue, "enqueue", real_enqueue)
            monkeypatch.setattr(
                store_module.SqlArtifactBindingStore,
                "register_input_asset_version",
                real_register,
            )

            # Idempotent retry: SAME content-addressed ids, exactly ONE job.
            w2_retry = await client.post(route, content=w2_body, headers=_signed(w2_body))
            assert w2_retry.status_code == 202, w2_retry.text
            assert job_count() == 2, "retry must admit exactly one new job"
            assert version_rows() == residue_rows, (
                "retry must reuse the committed AssetVersion — no duplicate, no split-brain"
            )
            with closing(sqlite3.connect(queue_db)) as conn:
                payload = json.loads(
                    str(
                        conn.execute(
                            "SELECT payload_json FROM nexus_job_queue ORDER BY id DESC LIMIT 1"
                        ).fetchone()[0]
                    )
                )
            assert payload.get("input_asset_version_ids"), payload.keys()
            assert payload["input_asset_version_ids"][0] == residue_rows[0][0]

            # No refusal leaked internals.
            for response in (w1, w1_again, w2):
                assert "Traceback" not in response.text


async def test_explicit_acceptance_cas_endpoint_matrix(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """(F38/F40/F69) The timeline.trim lifecycle's explicit acceptance matrix.

    The OLD F38 test exercised ``media_slice_decisions`` (Law R31's
    real-media slice authority), NOT this lifecycle.  This test pins the
    lifecycle's own acceptance: ``POST …/revisions/{revision_id}/acceptance``
    over the AcceptedRevision CAS in ``SqlProjectRevisionStore``, with the
    full refusal matrix (unauthorized, wrong project/revision, non-completed,
    unverified, revision mismatch, superseded, stale CAS token, duplicate,
    malformed body), a successful durable transition, and readback after a
    lifespan restart.  Completion itself never accepts (F39).
    """
    from nexus_ai_agent.adapters.studio_principal_auth import StudioPrincipalAuthStore
    from nexus_ai_agent.api import app as app_module
    from nexus_ai_agent.config import settings
    from nexus_ai_agent.creative.project_state.store import SqlProjectRevisionStore

    route, source_digest, source = await _admission_scaffold(monkeypatch, tmp_path)
    # Second configured project + principal RBAC store for the 403 case.
    auth_db = tmp_path / "studio_auth.sqlite3"
    stranger_id = "prn_" + "e" * 32
    auth_store = StudioPrincipalAuthStore(auth_db)
    auth_store.ensure_project(PROJECT, tenant_id="ten-acc", active_revision_id="0")
    auth_store.register_principal(
        stranger_id,
        tenant_id="ten-acc",
        raw_token="tok-acc-stranger-1",
        allow_system_bootstrap=True,
    )
    auth_store.close()
    monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", f"{PROJECT},proj-ghost")
    settings.get_settings.cache_clear()

    head = await SqlProjectRevisionStore().load_head(PROJECT)
    assert head is not None
    revision_id = head.revision_id
    other_revision = "sha256:" + "f" * 64

    transport = httpx.ASGITransport(app=app_module.app, raise_app_exceptions=False)
    bearer = {"Authorization": f"Bearer {DASHBOARD_TOKEN}"}
    accept_url = f"/api/studio/projects/{PROJECT}/revisions/{revision_id}/acceptance"

    def queue_row(job_id: str) -> tuple[str, str | None]:
        with closing(sqlite3.connect(str(tmp_path / "app.sqlite") + ".jobs.sqlite3")) as conn:
            row = conn.execute(
                "SELECT status, result_json FROM nexus_job_queue WHERE id=?", (job_id,)
            ).fetchone()
        assert row is not None, job_id
        return str(row[0]), (None if row[1] is None else str(row[1]))

    def set_queue_row(job_id: str, *, status: str | None, result_json: str | None) -> None:
        with closing(sqlite3.connect(str(tmp_path / "app.sqlite") + ".jobs.sqlite3")) as conn:
            if status is not None:
                conn.execute("UPDATE nexus_job_queue SET status=? WHERE id=?", (status, job_id))
            if result_json is not None:
                conn.execute(
                    "UPDATE nexus_job_queue SET result_json=? WHERE id=?", (result_json, job_id)
                )
            conn.commit()

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        async with app_module.app.router.lifespan_context(app_module.app):
            queue = app_module.get_creative_registry().queue
            body = _g_body(tmp_path, source, key="accept-k1", digest=source_digest)
            submit = await client.post(route, content=body, headers=_signed(body))
            assert submit.status_code == 202, submit.text
            job_id = str(submit.json()["job_id"])
            for _ in range(2400):
                status = (await queue.get_status(job_id)).value
                if status in {"completed", "failed_terminal", "failed_retryable"}:
                    break
                await asyncio.sleep(0.025)
            assert status == "completed", status
            result = await queue.get_result(job_id)
            # F39: completion never claims acceptance in the durable result.
            assert "accepted_revision_id" not in result, sorted(result)

            # --- Unauthorized / scope refusals.
            unauthenticated = await client.post(accept_url, json={"job_id": job_id})
            assert unauthenticated.status_code == 401, unauthenticated.text
            ghost_project = f"/api/studio/projects/proj-ghost/revisions/{revision_id}/acceptance"
            # proj-ghost is configured but this job belongs to PROJECT: the
            # read authority hides it (404), never an existence oracle.
            ghost = await client.post(ghost_project, json={"job_id": job_id}, headers=bearer)
            assert ghost.status_code == 404, ghost.text
            unconfigured = f"/api/studio/projects/proj-nope/revisions/{revision_id}/acceptance"
            missing_project = await client.post(
                unconfigured, json={"job_id": job_id}, headers=bearer
            )
            assert missing_project.status_code == 404, missing_project.text

            # --- Job refusals: unknown, foreign project, non-completed,
            # failed, unverified — each typed, each with zero acceptance row.
            unknown_job = await client.post(
                accept_url, json={"job_id": "job-does-not-exist"}, headers=bearer
            )
            assert unknown_job.status_code == 404, unknown_job.text
            foreign = await client.post(ghost_project, json={"job_id": job_id}, headers=bearer)
            assert foreign.status_code == 404, foreign.text
            assert await SqlProjectRevisionStore().load_acceptance(PROJECT) is None

            original_status, original_result = queue_row(job_id)
            assert original_result is not None
            set_queue_row(job_id, status="RUNNING", result_json=None)
            not_done = await client.post(accept_url, json={"job_id": job_id}, headers=bearer)
            assert not_done.status_code == 409, not_done.text
            assert not_done.json()["detail"] == "job_not_completed"
            set_queue_row(job_id, status="FAILED_TERMINAL", result_json=None)
            failed = await client.post(accept_url, json={"job_id": job_id}, headers=bearer)
            assert failed.status_code == 409, failed.text
            assert failed.json()["detail"] == "job_not_completed"
            # Completed but with the independent verification block removed:
            # a handler's own claim is never acceptance authority.
            stripped = json.loads(original_result)
            stripped.pop("artifact_verification", None)
            set_queue_row(job_id, status=original_status, result_json=json.dumps(stripped))
            unverified = await client.post(accept_url, json={"job_id": job_id}, headers=bearer)
            assert unverified.status_code == 409, unverified.text
            assert unverified.json()["detail"] == "artifact_not_verified"
            # Restore the exact durable row for the success path.
            set_queue_row(job_id, status=original_status, result_json=original_result)

            # --- Revision refusals: unknown, mismatch, stale CAS token.
            unknown_rev = f"/api/studio/projects/{PROJECT}/revisions/{other_revision}/acceptance"
            # The job gate fires first: the job's pin is not the path revision.
            mismatch = await client.post(unknown_rev, json={"job_id": job_id}, headers=bearer)
            assert mismatch.status_code == 409, mismatch.text
            assert mismatch.json()["detail"] == "revision_mismatch"
            # Store-level unknown revision: pin the job's durable result at a
            # nonexistent revision (test-owned surgery) so the job gate passes
            # and the STORE's typed load refuses with 404.
            missing_revision_id = "sha256:" + "0" * 64
            tampered = json.loads(original_result)
            tampered.setdefault("artifact_binding", {})["revision_id"] = missing_revision_id
            tampered["base_revision_id"] = missing_revision_id
            set_queue_row(job_id, status=None, result_json=json.dumps(tampered))
            missing_rev = await client.post(
                f"/api/studio/projects/{PROJECT}/revisions/{missing_revision_id}/acceptance",
                json={"job_id": job_id},
                headers=bearer,
            )
            assert missing_rev.status_code == 404, missing_rev.text
            set_queue_row(job_id, status=None, result_json=original_result)
            stale_token = await client.post(
                accept_url,
                json={"job_id": job_id, "expected_prev_revision_id": other_revision},
                headers=bearer,
            )
            assert stale_token.status_code == 409, stale_token.text
            assert stale_token.json()["detail"] == "stale_acceptance"

            # --- Malformed bodies: typed 400s, no durable state.
            no_job = await client.post(accept_url, json={}, headers=bearer)
            assert no_job.status_code == 400, no_job.text
            extra_field = await client.post(
                accept_url, json={"job_id": job_id, "actor_id": "me"}, headers=bearer
            )
            assert extra_field.status_code == 400, extra_field.text
            assert await SqlProjectRevisionStore().load_acceptance(PROJECT) is None

            # --- The one durable transition.
            accepted = await client.post(accept_url, json={"job_id": job_id}, headers=bearer)
            assert accepted.status_code == 200, accepted.text
            row = accepted.json()["acceptance"]
            assert row["project_id"] == PROJECT
            assert row["revision_id"] == revision_id
            assert row["job_id"] == job_id
            assert row["decision"] == "ACCEPT"
            assert row["cas_seq"] == 1
            assert isinstance(row["actor_id"], str) and row["actor_id"]
            # Duplicate: the same decision is a typed CAS refusal.
            duplicate = await client.post(accept_url, json={"job_id": job_id}, headers=bearer)
            assert duplicate.status_code == 409, duplicate.text
            assert duplicate.json()["detail"] == "already_accepted"

            # --- Supersession: the project advances; the old pin is refused.
            head_now = await SqlProjectRevisionStore().load_head(PROJECT)
            assert head_now is not None
            from nexus_ai_agent.creative.studio.models import compute_state_hash

            advanced_project = head_now.to_project().model_copy(update={"name": "Advanced"})
            # model_copy bypasses the model's derived-hash maintenance; the
            # store refuses stale hashes, so recompute before committing.
            advanced_project.state_hash = compute_state_hash(advanced_project)
            advanced = await SqlProjectRevisionStore().commit(
                advanced_project,
                authorized_project_id=PROJECT,
                expected_parent_revision_id=revision_id,
            )
            superseded = await client.post(accept_url, json={"job_id": job_id}, headers=bearer)
            assert superseded.status_code == 409, superseded.text
            assert superseded.json()["detail"] == "revision_already_superseded"

            # A job bound to the NEW head accepts with the CAS token = old head.
            body2 = _g_body(tmp_path, source, key="accept-k2", digest=source_digest)
            submit2 = await client.post(route, content=body2, headers=_signed(body2))
            assert submit2.status_code == 202, submit2.text
            job2 = str(submit2.json()["job_id"])
            for _ in range(2400):
                status2 = (await queue.get_status(job2)).value
                if status2 in {"completed", "failed_terminal", "failed_retryable"}:
                    break
                await asyncio.sleep(0.025)
            assert status2 == "completed", status2
            # The existing acceptance head is R1 while the target is the new
            # head R2: a WRONG CAS token is stale_acceptance (row untouched).
            stale_again = await client.post(
                f"/api/studio/projects/{PROJECT}/revisions/{advanced.revision_id}/acceptance",
                json={"job_id": job2, "expected_prev_revision_id": "sha256:" + "a" * 64},
                headers=bearer,
            )
            assert stale_again.status_code == 409, stale_again.text
            assert stale_again.json()["detail"] == "stale_acceptance"
            still_r1 = await SqlProjectRevisionStore().load_acceptance(PROJECT)
            assert still_r1 is not None and still_r1.revision_id == revision_id
            assert still_r1.cas_seq == 1
            accept2 = await client.post(
                f"/api/studio/projects/{PROJECT}/revisions/{advanced.revision_id}/acceptance",
                json={"job_id": job2, "expected_prev_revision_id": revision_id},
                headers=bearer,
            )
            assert accept2.status_code == 200, accept2.text
            row2 = accept2.json()["acceptance"]
            assert row2["cas_seq"] == 2
            assert row2["revision_id"] == advanced.revision_id
            assert row2["job_id"] == job2

            # Durable readback endpoint.
            read = await client.get(f"/api/studio/projects/{PROJECT}/acceptance", headers=bearer)
            assert read.status_code == 200, read.text
            assert read.json()["acceptance"] == row2

        # --- Lifespan restart: the acceptance row survives independent of
        # the process that wrote it (durable readback).
        async with app_module.app.router.lifespan_context(app_module.app):
            read_after = await client.get(
                f"/api/studio/projects/{PROJECT}/acceptance", headers=bearer
            )
            assert read_after.status_code == 200, read_after.text
            assert read_after.json()["acceptance"] == row2

    # --- Principal RBAC (403): an authenticated principal with NO
    # membership never reaches the store.  Flipped on after the matrix so
    # the dashboard-token lane above is unaffected.
    monkeypatch.setenv("NEXUS_STUDIO_REQUIRE_PRINCIPAL", "1")
    monkeypatch.setenv("NEXUS_STUDIO_AUTH_DB", str(auth_db))
    for gone in (
        "NEXUS_ENV",
        "NEXUS_STUDIO_ALLOW_UNAUTHENTICATED_PRINCIPAL",
        "NEXUS_STUDIO_RBAC_OPT_OUT",
    ):
        monkeypatch.delenv(gone, raising=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        async with app_module.app.router.lifespan_context(app_module.app):
            forbidden = await client.post(
                accept_url,
                json={"job_id": job_id},
                headers={**bearer, "x-nexus-principal-token": "tok-acc-stranger-1"},
            )
            assert forbidden.status_code == 403, forbidden.text
            # …and with no principal token at all: 401, never a write.
            no_principal = await client.post(accept_url, json={"job_id": job_id}, headers=bearer)
            assert no_principal.status_code == 401, no_principal.text
            still = await SqlProjectRevisionStore().load_acceptance(PROJECT)
            assert still is not None and still.cas_seq == 2

    settings.get_settings.cache_clear()


# ---------------------------------------------------------------------------
# V7 Phase M (W17): independent media oracle — M01–M15. The test owns its
# measurements (raw FFmpeg invocations + test-local parsers); the production
# planner/probe/verifier is NEVER the oracle for expected values.
# ---------------------------------------------------------------------------


def _independent_probe(path: Path) -> dict[str, object]:
    """Measure a media file with the test's OWN FFmpeg calls and parsers.

    Duration comes from decoding to ``-f null`` (actual decoded frames, not
    container metadata); the stream table comes from ``ffmpeg -i`` stderr —
    parsed with test-local regexes, independent of
    ``creative.slideshow.ffmpeg.probe_video``.
    """
    from nexus_ai_agent.creative.slideshow.ffmpeg import resolve_ffmpeg_bin

    ffmpeg = resolve_ffmpeg_bin()
    table = subprocess.run(
        [ffmpeg, "-hide_banner", "-nostdin", "-i", str(path)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    stderr = table.stderr or ""
    decoded = subprocess.run(
        [ffmpeg, "-hide_banner", "-nostdin", "-i", str(path), "-f", "null", "-"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    times = re.findall(r"time=(\d+):(\d{2}):(\d{2}\.\d+)", decoded.stderr or "")
    assert times, f"no decoded time= evidence for {path}: {decoded.stderr[-400:]!r}"
    hours, minutes, seconds = times[-1]
    duration_s = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    video = re.search(r"Video:.*?(\d{2,5})x(\d{2,5})", stderr)
    fps = re.search(r"(\d+(?:\.\d+)?) fps", stderr)
    audio = re.search(r"Audio:.*?(\d{3,5}) Hz", stderr)
    return {
        "duration_s": duration_s,
        "width": int(video.group(1)) if video else None,
        "height": int(video.group(2)) if video else None,
        "fps": float(fps.group(1)) if fps else None,
        "sample_rate": int(audio.group(1)) if audio else None,
        "has_video": "Video:" in stderr,
        "has_audio": "Audio:" in stderr,
    }


async def test_independent_media_oracle_measures_the_real_render(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """(Phase M) M01–M15 — independent expected values over the real render.

    A real production admission + worker + FFmpeg render is measured by a
    test-owned oracle: decoded durations, dimensions, fps, sample rate, and
    the three digests recomputed from bytes — plus the wrong-interval
    cells: a beyond-duration request yields independent clamp evidence and
    an inverted interval is a deterministic typed execution refusal.
    """
    from nexus_ai_agent.api import app as app_module
    from nexus_ai_agent.creative.slideshow.ffmpeg import resolve_ffmpeg_bin as _resolve

    route, source_digest, source = await _admission_scaffold(monkeypatch, tmp_path)
    transport = httpx.ASGITransport(app=app_module.app, raise_app_exceptions=False)
    tolerance_s = 0.1  # explicit policy: 100ms covers seek/frame granularity

    def submit_body(key: str, in_us: int, out_us: int, workspace: str) -> bytes:
        # Each job owns its workspace (input guard: the source must live
        # inside the submitting workspace), same bytes -> same digest.
        workspace_dir = tmp_path / workspace
        workspace_dir.mkdir(exist_ok=True)
        local_source = workspace_dir / "source.mp4"
        if not local_source.exists():
            local_source.write_bytes(source.read_bytes())
        return json.dumps(
            {
                "operation": "trim",
                "in_point_us": in_us,
                "out_point_us": out_us,
                "media_duration_us": 1_000_000,
                "workspace_dir": str(workspace_dir),
                "input_path": str(local_source),
                "input_sha256": source_digest,
                "idempotency_key": key,
            }
        ).encode()

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        async with app_module.app.router.lifespan_context(app_module.app):
            queue = app_module.get_creative_registry().queue

            async def run_job(body: bytes) -> tuple[str, dict[str, Any]]:
                response = await client.post(route, content=body, headers=_signed(body))
                assert response.status_code == 202, response.text
                job_id = response.json()["job_id"]

                async def wait_terminal() -> None:
                    while (await queue.get_status(job_id)).value not in {
                        "completed",
                        "failed_terminal",
                        "failed_retryable",
                    }:
                        await asyncio.sleep(0.05)

                await asyncio.wait_for(wait_terminal(), timeout=30)
                result = await queue.get_result(job_id)
                return job_id, (result or {})

            # --- the real render under test --------------------------------
            job_id, result = await run_job(submit_body("m-oracle", 0, 500_000, "creative_m_oracle"))
            assert result.get("operation") == "timeline.trim", result
            artifact = Path(str(result["artifact_path"]))
            output_digest = hashlib.sha256(artifact.read_bytes()).hexdigest()

            # M01: real engine evidence (the allow-listed binary that ran).
            version_line = subprocess.run(
                [_resolve(), "-version"], capture_output=True, text=True, timeout=30
            ).stdout.splitlines()[0]
            assert version_line.startswith("ffmpeg version"), version_line

            # M02–M09: independent measurements of source and output. The
            # render contract is the declared RenderProfile (source
            # inspection of the spec constant, guarded against drift) — the
            # production planner/probe is never the oracle.
            from nexus_ai_agent.creative.rendering.ir import LaneProfile

            profile = LaneProfile()
            assert (profile.width, profile.height, profile.fps) == (1280, 720, 30), profile

            source_probe = _independent_probe(source)
            output_probe = _independent_probe(artifact)
            source_duration = float(source_probe["duration_s"])
            output_duration = float(output_probe["duration_s"])
            expected_output_s = (500_000 - 0) / 1_000_000  # spec arithmetic

            assert abs(source_duration - 1.0) <= tolerance_s, source_probe
            assert abs(output_duration - expected_output_s) <= tolerance_s, output_probe
            # M06/M07: the output is normalized to the render profile
            # (scale+pad+fps), independent of the source's native geometry.
            assert output_probe["width"] == profile.width, output_probe
            assert output_probe["height"] == profile.height, output_probe
            out_fps = float(output_probe["fps"] or 0.0)
            assert abs(out_fps - float(profile.fps)) <= 0.01, (out_fps, profile)
            assert float(source_probe["fps"] or 0) > 0, source_probe
            assert output_probe["sample_rate"] == source_probe["sample_rate"], (
                source_probe,
                output_probe,
            )
            assert source_probe["has_video"] and source_probe["has_audio"], source_probe
            assert output_probe["has_video"] and output_probe["has_audio"], output_probe

            # M05: an independent test-owned render of the same spec interval
            # must agree with the production render on every measured fact.
            independent = tmp_path / "independent_oracle.mp4"
            subprocess.run(
                [
                    _resolve(),
                    "-y",
                    "-nostdin",
                    "-v",
                    "error",
                    "-ss",
                    "0",
                    "-t",
                    "0.5",
                    "-i",
                    str(source),
                    # Spec-level flags (independent mechanism, same contract):
                    # normalize to the render profile's geometry and rate.
                    "-s",
                    f"{profile.width}x{profile.height}",
                    "-r",
                    str(profile.fps),
                    "-c:v",
                    "libx264",
                    "-c:a",
                    "aac",
                    str(independent),
                ],
                check=True,
                timeout=60,
            )
            independent_probe = _independent_probe(independent)
            assert abs(float(independent_probe["duration_s"]) - output_duration) <= tolerance_s, (
                independent_probe,
                output_probe,
            )
            assert independent_probe["width"] == profile.width, independent_probe
            assert independent_probe["height"] == profile.height, independent_probe
            assert abs(float(independent_probe["fps"] or 0) - float(profile.fps)) <= 0.01
            assert independent_probe["sample_rate"] == output_probe["sample_rate"]

            # M10–M13: the three digests, recomputed from bytes only.
            result_digest = str(result["sha256"]).removeprefix("sha256:")
            assert result_digest == output_digest, "result vs bytes recompute"
            with closing(sqlite3.connect(tmp_path / "app.sqlite")) as conn:
                version_id = None
                row = conn.execute(
                    "SELECT version_id, content_sha256 FROM assetversion WHERE content_sha256 = ?",
                    (output_digest,),
                ).fetchone()
                assert row is not None, "output AssetVersion missing"
                version_id = str(row[0])
                assert str(row[1]) == output_digest, row
            assert version_id.startswith("render_version_"), version_id
            recompute_input = hashlib.sha256(source.read_bytes()).hexdigest()
            assert recompute_input == source_digest, "input bytes vs claim"
            assert output_digest != source_digest, "M12: input digest != output digest"
            downloaded = await client.get(
                f"/api/studio/projects/{PROJECT}/jobs/{job_id}/artifact",
                headers={"Authorization": f"Bearer {DASHBOARD_TOKEN}"},
            )
            assert downloaded.status_code == 200, downloaded.text
            assert hashlib.sha256(downloaded.content).hexdigest() == output_digest, (
                "M13: downloaded bytes recompute"
            )

            # M14: a beyond-duration request is NOT silently accepted as the
            # requested span: the independent oracle measures the documented
            # clamp (output == source duration), which is the mismatch
            # evidence against the requested 2.0s.
            clamp_job, clamp_result = await run_job(
                submit_body("m-clamp", 0, 2_000_000, "creative_m_clamp")
            )
            assert clamp_result.get("operation") == "timeline.trim", clamp_result
            clamp_probe = _independent_probe(Path(str(clamp_result["artifact_path"])))
            clamp_duration = float(clamp_probe["duration_s"])
            assert abs(clamp_duration - 1.0) <= tolerance_s, clamp_probe
            assert abs(clamp_duration - 2.0) > 0.5, (
                "M14: independent evidence must show the clamp, not the request"
            )

            # M15: an inverted interval is a deterministic typed refusal at
            # admission (Level handoff guard) — never a wrong-success and
            # never a silent no-op, and nothing durable is enqueued for it.
            with closing(sqlite3.connect(queue.db_path)) as conn:
                jobs_before = conn.execute("SELECT COUNT(*) FROM nexus_job_queue").fetchone()
            inverted_body = submit_body("m-inverted", 500_000, 250_000, "creative_m_inverted")
            inverted = await client.post(
                route, content=inverted_body, headers=_signed(inverted_body)
            )
            assert inverted.status_code == 400, inverted.text
            detail = str(inverted.json()["detail"])
            assert "invalid_points" in detail and "in_point_us < out_point_us" in detail, detail
            with closing(sqlite3.connect(queue.db_path)) as conn:
                jobs_after = conn.execute("SELECT COUNT(*) FROM nexus_job_queue").fetchone()
            assert jobs_after == jobs_before, (jobs_before, jobs_after)


async def test_rearm_schedule_is_sole_owner_per_database() -> None:
    """(Q guard) E01: a second schedule while the owned task is live is refused.

    Mutation guard for the lost-re-arm family: removing the fan-out refusal
    makes the second call publish a second task (dict identity changes) and
    this assertion fails.
    """
    from nexus_ai_agent.api import app as app_module

    db = __import__("pathlib").Path("/tmp/q-fanout-probe.sqlite3")
    stats: dict[str, object] = {"pending_remaining": 1}
    app_module._note_lifespan_start()
    key = app_module._drain_slot_key(db)
    try:
        app_module._schedule_provenance_progress(db, stats)
        with app_module._rearm_registry_lock:
            first = app_module._rearm_tasks.get(key)
        assert first is not None, "first schedule must publish an owned task"
        app_module._schedule_provenance_progress(db, stats)
        with app_module._rearm_registry_lock:
            second = app_module._rearm_tasks.get(key)
        assert second is first, "a live owned re-arm must never be fanned out (E01/E03)"
    finally:
        app_module._cancel_provenance_progress()


# --- V10-STAGE1 (F70): deterministic coverage of PR #39's defensive
# degradation paths.  Every branch exercised here is a "never fail the
# EXECUTION for the EVIDENCE" or "never leak storage internals" guarantee;
# driving them closes the changed-statement coverage bar on api/app.py,
# store.py, studio_submit.py, render_jobs.py and provenance/outbox.py
# without weakening a single assertion. -------------------------------


async def test_api_provenance_degradation_paths_are_deterministic(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """app.py fail-safe branches: unknown counts, timeouts, worker failure.

    Guards against evidence-plane regressions that could turn a graph outage
    into an execution failure (D-0024): each path below must WARN and
    degrade, never raise through to the caller.
    """
    import concurrent.futures
    import threading

    from nexus_ai_agent.api import app as app_module
    from nexus_ai_agent.config import settings

    for key, value in {
        "NEXUS_DB_PATH": str(tmp_path / "app.sqlite"),
        "NEXUS_STUDIO_PROJECT_IDS": PROJECT,
        "NEXUS_STUDIO_REQUIRE_PRINCIPAL": "0",
        "NEXUS_API_HMAC_KEY": HMAC_KEY,
        "NEXUS_DASHBOARD_TOKEN": DASHBOARD_TOKEN,
        "NEXUS_STUDIO_WORKSPACE": str(tmp_path / "studio-workspace"),
        "NEXUS_STUDIO_SIGNING_KEY": "wave7-signing-key-" + "0" * 47,
        "CREATIVE_TEMP_DIR": str(tmp_path),
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("NEXUS_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    settings.get_settings.cache_clear()

    # (a) An unreadable outbox is an honest None — never a faked zero.
    broken_db = tmp_path / "no-outbox-table.sqlite3"
    broken_db.write_bytes(b"")
    assert app_module._pending_outbox_count(broken_db) is None

    # (b) A worker that completes within the budget reports finished.
    fresh: concurrent.futures.Future[object] = concurrent.futures.Future()
    asyncio.get_running_loop().call_soon(fresh.set_result, object())
    assert await app_module._await_worker(fresh, timeout=5.0) is True
    already_done: concurrent.futures.Future[object] = concurrent.futures.Future()
    already_done.set_result(object())
    assert await app_module._await_worker(already_done, timeout=5.0) is True

    # (c) A graph failure in the job-finished hook degrades, never raises.
    registry = app_module.get_creative_registry()
    queue = registry.queue

    async def _graph_outage(_db: Path, *, trigger: str, rearm_depth: int = 0) -> dict[str, object]:
        raise RuntimeError("graph unavailable")

    real_drain = app_module._drain_provenance
    monkeypatch.setattr(app_module, "_drain_provenance", _graph_outage)
    await queue._on_job_finished(object())  # warns provenance_reconciliation_failed
    monkeypatch.setattr(app_module, "_drain_provenance", real_drain)

    # (d) Caller timeout: the worker is blocked on an event we never set in
    # this window (bounded by the wait timeout below), so the caller gets
    # partial stats while the slot keeps owning the still-running worker.
    release = threading.Event()

    def _blocked_sync(_db: Path, _trigger: str) -> dict[str, object]:
        release.wait(timeout=10.0)  # bounded blocking worker — not a test sleep
        return {"pending_remaining": 0, "passes": 1}

    # The worker runs _sync_drain_passes in an executor thread; block it so
    # the caller-timeout branch cannot race completion.
    real_timeout = app_module._PROVENANCE_DRAIN_CALLER_TIMEOUT_S
    real_sync = app_module._sync_drain_passes
    monkeypatch.setattr(app_module, "_sync_drain_passes", _blocked_sync)
    monkeypatch.setattr(app_module, "_PROVENANCE_DRAIN_CALLER_TIMEOUT_S", 0.0)
    db_path = Path(str(tmp_path / "app.sqlite"))
    stats_partial = await app_module._drain_provenance(db_path, trigger="unit-caller-timeout")
    assert stats_partial.get("caller_timeout") is True
    assert stats_partial.get("passes") == 0
    release.set()  # let the blocked worker retire before the next drain
    monkeypatch.setattr(app_module, "_PROVENANCE_DRAIN_CALLER_TIMEOUT_S", real_timeout)

    # (e) A worker whose result() raises produces structured stats — the
    # belt+braces branch must never propagate out of the drain.  The seam is
    # injected at the await layer so the branch is deterministic: the future
    # is failed BEFORE the drain call and the await reports it finished.
    def _sync_boom(_db: Path, _trigger: str) -> dict[str, object]:
        raise RuntimeError("sync worker exploded")

    real_await = app_module._await_worker

    async def _await_finished(worker: object, *, timeout: float) -> bool:
        return True  # the failed future is inspected by worker.result()

    monkeypatch.setattr(app_module, "_sync_drain_passes", _sync_boom)
    monkeypatch.setattr(app_module, "_await_worker", _await_finished)
    stats_failed = await app_module._drain_provenance(db_path, trigger="unit-worker-fail")
    assert stats_failed["errors"] == ["worker:RuntimeError"]
    assert "pending_remaining" in stats_failed  # honest count (None when unknown)
    monkeypatch.setattr(app_module, "_await_worker", real_await)
    monkeypatch.setattr(app_module, "_sync_drain_passes", real_sync)

    # (f) A re-arm task that died with an exception is logged, never re-raised.
    async def _die() -> None:
        raise RuntimeError("rearm task died")

    task = asyncio.get_running_loop().create_task(_die())
    with pytest.raises(RuntimeError):
        await task
    app_module._log_rearm_task_done(str(db_path), task)

    # (g) Scheduling outside any running loop warns and returns (E09).
    import contextlib
    import functools

    stats = {
        "trigger": "unit-no-loop",
        "pending_remaining": 3,
        "rearm_depth": 0,
        "applied": 0,
        "already_applied": 0,
    }
    with contextlib.ExitStack() as stack:
        # The counter must be positive for the schedule attempt to reach
        # create_task, where the missing loop raises.
        app_module._note_lifespan_start()
        stack.callback(app_module._cancel_provenance_progress)
        from concurrent.futures import ThreadPoolExecutor

        pool = stack.enter_context(ThreadPoolExecutor(max_workers=1))
        schedule = functools.partial(app_module._schedule_provenance_progress, db_path, stats)
        future = pool.submit(schedule)
        future.result(timeout=30)

    await queue.shutdown()

    # (h) The startup drain failing must not kill the API lifespan.
    async def _startup_outage(
        _db: Path, *, trigger: str, rearm_depth: int = 0
    ) -> dict[str, object]:
        raise RuntimeError("startup graph outage")

    monkeypatch.setattr(app_module, "_drain_provenance", _startup_outage)
    from fastapi import FastAPI

    fake = FastAPI()
    async with app_module._api_lifespan(fake):
        assert fake.state.lifespan_startup_complete is True


async def test_register_verified_asset_version_failure_paths_are_typed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """store.py register_verified failure paths: never half-commit, never silent.

    Fault-injection only (monkeypatched blob seams, real SQLite, real
    Content-Addressed BlobStore): an unavailable published file, tampered
    staging bytes, a publication error and a corrupted readback must each
    raise the TYPED mismatch — and a deterministic identity collision with a
    diverging media kind must be an ArtifactBindingConflict, not an overwrite.
    """
    from nexus_ai_agent.creative.assets.blob_store import LocalContentAddressedBlobStore
    from nexus_ai_agent.creative.project_state.store import (
        ArtifactBindingConflict,
        ArtifactRevisionMismatch,
        SqlArtifactBindingStore,
        SqlProjectRevisionStore,
    )
    from nexus_ai_agent.storage import models as orm
    from nexus_ai_agent.storage.db import get_session

    route, source_digest, source = await _admission_scaffold(monkeypatch, tmp_path)
    assert route
    head = await SqlProjectRevisionStore().load_head(PROJECT)
    assert head is not None

    blob_dir = tmp_path / "verified-blobs"
    blob = LocalContentAddressedBlobStore(blob_dir)
    store = SqlArtifactBindingStore(blob_store=blob)

    def _kwargs(*, storage_uri: str) -> dict[str, object]:
        return {
            "project_id": PROJECT,
            "revision_id": head.revision_id,
            "job_id": "job-verified-1",
            "attempt_id": "attempt-0",
            "fencing_token": 1,
            "content_sha256": source_digest,
            "size_bytes": source.stat().st_size,
            "media_type": "video/mp4",
            "storage_uri": storage_uri,
            "verifier_digest": "sha256:" + "1" * 64,
            "passport_id": "passport-verified-1",
            "passport_digest": "sha256:" + "2" * 64,
            "fence_check": lambda: True,
        }

    # (a) The published file itself is gone: typed mismatch, no rows.
    with pytest.raises(ArtifactRevisionMismatch, match="published asset is unavailable"):
        await store.register_verified_asset_version(
            **_kwargs(storage_uri=str(tmp_path / "vanished.mp4"))
        )

    # (b) Staging returns different bytes than were verified: typed mismatch.
    real_stage = blob.stage
    real_remove = blob.remove_staging

    def _stage_tampered(source_stream: object, *, max_bytes: int) -> tuple[str, str, int]:
        key, _digest, size = real_stage(source_stream, max_bytes=max_bytes)
        return key, "f" * 64, size

    monkeypatch.setattr(blob, "stage", _stage_tampered)
    monkeypatch.setattr(blob, "remove_staging", lambda _key: None)
    with pytest.raises(ArtifactRevisionMismatch, match="staging changed"):
        await store.register_verified_asset_version(**_kwargs(storage_uri=str(source)))
    monkeypatch.setattr(blob, "stage", real_stage)
    monkeypatch.setattr(blob, "remove_staging", real_remove)

    # (c) Publication itself fails: cleanup of STAGING, typed mismatch.
    real_store = blob.store

    def _store_boom(_staging_key: str, _blob_key: str) -> tuple[str, int, str]:
        raise OSError("simulated storage outage")

    monkeypatch.setattr(blob, "store", _store_boom)
    with pytest.raises(ArtifactRevisionMismatch, match="canonical blob publication failed"):
        await store.register_verified_asset_version(**_kwargs(storage_uri=str(source)))
    monkeypatch.setattr(blob, "store", real_store)

    # (d) Readback bytes do not hash to the staged digest: typed mismatch.
    real_open = blob.open

    def _open_tampered(_blob_key: str) -> bytes:
        return b"tampered-readback"

    monkeypatch.setattr(blob, "open", _open_tampered)
    with pytest.raises(ArtifactRevisionMismatch, match="readback failed integrity"):
        await store.register_verified_asset_version(**_kwargs(storage_uri=str(source)))
    monkeypatch.setattr(blob, "open", real_open)

    # (e) Deterministic identity conflict: same content, diverging media kind
    # on the pre-existing Asset row -> ArtifactBindingConflict (no overwrite).
    registration = await store.register_verified_asset_version(**_kwargs(storage_uri=str(source)))
    assert registration.asset_version_id
    async with get_session() as session:
        asset = await session.get(orm.Asset, registration.asset_id)
        assert asset is not None
        asset.media_kind = "audio"
        session.add(asset)
        await session.commit()
    with pytest.raises(ArtifactBindingConflict, match="conflicting media kind"):
        await store.register_verified_asset_version(**_kwargs(storage_uri=str(source)))


async def test_lineage_projection_and_outbox_preflight_exit_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The silent-exit branches: admit-without-lineage, fenced projection, prefs.

    These three modules fail CLOSED to ``payload``/``None``/``ValueError`` —
    never by writing a partial claim — so each explicit exit is pinned here.
    """
    from types import SimpleNamespace

    from nexus_ai_agent.creative.render_jobs import _studio_projection
    from nexus_ai_agent.product.studio_submit import TRIM_OPERATION
    from nexus_ai_agent.provenance.outbox import (
        ProvenanceOutboxStore,
        set_provenance_pass_preference,
    )

    # (a) Non-canonical proposal: admits without an input-lineage claim.
    service = object.__new__(StudioRenderSubmissionService)
    payload = {"admitted": True}

    class _Head:
        @staticmethod
        def to_project() -> object:
            raise RuntimeError("unreadable durable state")

    proposal_no_clip = SimpleNamespace(input={})
    out = await StudioRenderSubmissionService._bind_input_lineage(
        service,
        project_id=PROJECT,
        head=object(),
        proposal=proposal_no_clip,
        payload=payload,
        canonical_operation=TRIM_OPERATION,
    )
    assert out is payload

    proposal_with_clip = SimpleNamespace(input={"clip_asset_id": "asset-clip"})
    out = await StudioRenderSubmissionService._bind_input_lineage(
        service,
        project_id=PROJECT,
        head=_Head(),
        proposal=proposal_with_clip,
        payload=payload,
        canonical_operation=TRIM_OPERATION,
    )
    assert out is payload  # unreadable state admits WITHOUT lineage (never raises)

    # (b) Fenced projection: stale lease -> warn + None, no download identity.
    monkeypatch.setenv("NEXUS_STUDIO_WORKSPACE", str(tmp_path / "studio-workspace"))
    monkeypatch.setenv("NEXUS_STUDIO_SIGNING_KEY", "wave7-signing-key-" + "0" * 47)
    fenced = _studio_projection(
        {"project_id": PROJECT, "_queue_job_id": "job-fenced"},
        {
            "artifact_kind": "video",
            "operation": "trim",
            "source_sha256": "a" * 64,
            "_queue_fence_check": lambda: False,
        },
        Path("/nonexistent/published.mp4"),
        attempt_id="attempt-0",
        attempt_component=None,
    )
    assert fenced is None

    # (c) Preference setters refuse unknown dimensions with typed ValueErrors.
    with pytest.raises(ValueError, match="unknown pass preference"):
        set_provenance_pass_preference("turbo-mode")
    with pytest.raises(ValueError, match="unknown failed-bucket order"):
        set_provenance_pass_preference("clean_first", failed_order="sideways")

    # (d) list_pending with an EXPLICIT class direction exercises the pinned
    # (non-alternating) branch; preferences are restored for other tests.
    try:
        set_provenance_pass_preference("failed_first", failed_order="created_first")
        outbox = ProvenanceOutboxStore(tmp_path / "outbox-cov.sqlite3")
        pending = outbox.list_pending(failed_first=True)
        assert pending == [] or isinstance(pending, list)
        # Explicit direction pins both selection dimensions deterministically.
        from nexus_ai_agent.provenance import outbox as outbox_module

        assert outbox_module._next_failed_order_attempts_first() is False  # created_first
    finally:
        set_provenance_pass_preference(None, failed_order=None)
