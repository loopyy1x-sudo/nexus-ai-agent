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
import sqlite3
import subprocess
import time
from collections.abc import Iterator, Mapping
from contextlib import closing
from pathlib import Path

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
            assert failure.status_code == 500
            assert "test storage refusal" not in failure.text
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
    tmp_path: Path,
) -> None:
    """(W12-R1 c) Overlapping drain triggers are serialized, never concurrent.

    The lifespan startup drain holds the single-flight lock; a completion-hook
    drain that arrives during it must wait and then observe the same durable
    projection — exactly one graph node for the event, zero duplicates.
    """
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

    # Simulate the lifespan startup drain already owning the single-flight lock.
    drain_lock = app_module._provenance_drain_lock()
    await drain_lock.acquire()
    hook_drain = asyncio.create_task(app_module._drain_provenance(db_path, trigger="job_finished"))
    await asyncio.sleep(0)  # loop yield only: the task now runs until it
    # suspends. With the real single-flight guard it suspends ON this lock —
    # proven by a queued waiter, not by timing (a bypassing drain would have
    # advanced to its reconcile call and left zero waiters here).
    assert drain_lock.locked(), "the simulated startup drain must hold the guard"
    assert len(drain_lock._waiters) > 0, (  # noqa: SLF001 - asyncio internal, stable
        "completion drain must be queued on the single-flight guard"
    )
    assert not hook_drain.done(), "completion drain must wait for the active drain"
    drain_lock.release()
    stats = await asyncio.wait_for(hook_drain, timeout=30)
    assert stats["applied"] == 1, stats
    assert stats["pending_remaining"] == 0, stats
    with closing(sqlite3.connect(creative_graph_db_path(db_path))) as conn:
        command_count = conn.execute(
            "SELECT COUNT(*) FROM nexus_graph_node WHERE kind = 'COMMAND'"
        ).fetchone()[0]
    assert command_count == 1, command_count


async def test_shutdown_cancelling_an_active_drain_leaves_durable_state_honest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(W12-R1 h) Cancelling a drain mid-flight (shutdown) fakes nothing.

    The row stays honestly PENDING (reconcile never returned → no ack), the
    single-flight lock is released through cancellation unwinding, the
    orphaned worker thread is joined deterministically, and a fresh drain —
    as a fresh process would — completes the backlog from disk.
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
    # Deterministic join on thread-safe events — no sleep-based race control.
    entered_reached = await asyncio.to_thread(entered.wait, 10.0)
    assert entered_reached, "drain never reached the reconcile call"
    drain.cancel()  # lifespan shutdown cancels the active drain
    with pytest.raises(asyncio.CancelledError):
        await drain
    assert app_module._provenance_drain_lock().locked() is False, "lock leaked after cancel"
    # No fake ack: reconcile never returned, so the row is still PENDING.
    assert len(store.list_pending()) == 1, store.list_all()
    # Release and join the orphaned worker thread deterministically.
    release.set()
    joined = await asyncio.to_thread(finished.wait, 30.0)
    assert joined, "orphaned reconcile thread never finished"
    monkeypatch.setattr(provenance_module, "reconcile_queue_provenance", real_reconcile)
    # Fresh drain (fresh-process semantics) completes whatever remains from
    # disk; either the orphan or this drain applied it — never both twice.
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
