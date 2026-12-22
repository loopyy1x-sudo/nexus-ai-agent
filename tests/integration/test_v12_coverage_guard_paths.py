"""V12 coverage-closure guard paths (changed stmt/branch >=95% vs main).

Every case here pins a real refusal or warning path of the integrated tree
that the existing suites never execute: the acceptance endpoint's typed
guards (invalid revision id / malformed body shapes / invalid job id /
invalid idempotency key / principal-vs-env actor resolution / unreadable or
non-mapping job rows / cross-project acceptance), the store's acceptance
identity+decision guards, the input-asset registration error ladder
(identity, metadata, size, unavailable bytes, digest/size mismatch, media
signature, staging/publication/readback failures, and the three SQL conflict
guards), the provenance drain's cancel-join-timeout warning, and the outbox
reconciler's empty-vs-populated input-asset apply branches.

Nothing here weakens a product path: all refusals are the production typed
refusals observed through the production entry points (ASGI transport or the
store's own public methods), with fault injection only where a real race or
filesystem fault cannot be staged deterministically (blob layer seams are the
same public methods the production code calls).
"""

from __future__ import annotations

import asyncio
import hashlib
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from nexus_ai_agent.api import studio as studio_api
from nexus_ai_agent.creative.project_state.models import (
    ArtifactBindingConflict,
    ArtifactBindingError,
    ArtifactRevisionMismatch,
    CrossProjectAccess,
)
from nexus_ai_agent.creative.project_state.store import (
    AcceptanceConflict,
    SqlArtifactBindingStore,
    SqlProjectRevisionStore,
)
from nexus_ai_agent.storage import models as orm

PROJECT = "proj-cov"
DASHBOARD_TOKEN = "cov-dashboard-token"
REVISION = "sha256:" + "c" * 64
ACCEPT_URL = f"/api/studio/projects/{PROJECT}/revisions/{REVISION}/acceptance"


def _completed_row(*, revision: str = REVISION) -> dict[str, Any]:
    return {
        "input_data": {"project_id": PROJECT},
        "status": "completed",
        "result": {
            "artifact_verification": {"status": "verified"},
            "base_revision_id": revision,
            "asset_version_id": "av_cov_pin_1",
        },
    }


class _CountingRegistry:
    """Read authority whose SECOND get_job call is the endpoint's own read."""

    def __init__(self, row: Any) -> None:
        self._row = row
        self.calls = 0
        self.queue = object()

    async def get_job(self, job_id: str) -> Any:
        self.calls += 1
        if self.calls >= 2:
            return self._row
        base = self._row if isinstance(self._row, dict) else _completed_row()
        return dict(base)


def _make_client(monkeypatch: pytest.MonkeyPatch, registry: Any) -> httpx.AsyncClient:
    from nexus_ai_agent.api import studio_session
    from nexus_ai_agent.config import settings as settings_module

    monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", PROJECT)
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", DASHBOARD_TOKEN)
    settings_module.get_settings.cache_clear()
    # AuthFirstRoute authenticates before dependencies: both call sites.
    monkeypatch.setattr(studio_api, "authenticate_studio_caller", lambda *_a, **_k: None)
    monkeypatch.setattr(studio_session, "authenticate_studio_caller", lambda *_a, **_k: None)
    monkeypatch.setattr("nexus_ai_agent.api.app.get_creative_registry", lambda: registry)
    app = FastAPI()
    app.include_router(studio_api.router)

    @app.middleware("http")
    async def _cov_principal(request: httpx.Request, call_next: Any) -> Any:
        # Mirrors the production auth layer's durable principal stamp.
        supplied = request.headers.get("X-Cov-Principal")
        if supplied:
            request.state.studio_principal_id = supplied
        return await call_next(request)

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


async def test_accept_endpoint_typed_guard_matrix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each accept-endpoint guard refuses typed, before any store call."""
    registry = _CountingRegistry(_completed_row())
    accepted: list[dict[str, Any]] = []

    class _Record:
        def to_dict(self) -> dict[str, str]:
            return {"project_id": PROJECT}

    async def _fake_accept(self: Any, **kwargs: Any) -> _Record:
        accepted.append(kwargs)
        return _Record()

    from nexus_ai_agent.creative.project_state import store as store_module

    monkeypatch.setattr(store_module.SqlProjectRevisionStore, "accept_revision", _fake_accept)

    async with _make_client(monkeypatch, registry) as client:
        # 1) revision id longer than the typed bound -> 400, pre-lookup.
        resp = await client.post(
            f"/api/studio/projects/{PROJECT}/revisions/{'r' * 200}/acceptance",
            json={"job_id": "j1"},
        )
        assert resp.status_code == 400
        assert resp.json()["detail"] == "invalid revision id"

        # 2) body is not JSON at all -> typed 400, never a 500.
        resp = await client.post(
            ACCEPT_URL, content=b"this is not json", headers={"Content-Type": "text/plain"}
        )
        assert resp.status_code == 400
        assert resp.json()["detail"] == "invalid_request: body is not JSON"

        # 3) a JSON list is not an object -> typed 400.
        resp = await client.post(ACCEPT_URL, json=["not", "an", "object"])
        assert resp.status_code == 400
        assert resp.json()["detail"] == "invalid_request: body must be an object"

        # 4) unexpected fields are refused (closed body contract).
        resp = await client.post(ACCEPT_URL, json={"job_id": "j1", "smuggled": 1})
        assert resp.status_code == 400
        assert "unexpected fields" in resp.json()["detail"]

        # 5) a non-string job_id is refused before any lookup.
        resp = await client.post(ACCEPT_URL, json={"job_id": 123})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "invalid_request: job_id is required"

        # 6) traversal-shaped job id -> the typed 400 pre-lookup guard.
        resp = await client.post(ACCEPT_URL, json={"job_id": "a..b"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "invalid job id"

        # 6b) a non-string expected_prev_revision_id is refused.
        resp = await client.post(ACCEPT_URL, json={"job_id": "j1", "expected_prev_revision_id": 9})
        assert resp.status_code == 400
        assert (
            resp.json()["detail"] == "invalid_request: expected_prev_revision_id must be a string"
        )

        # 7) a non-string idempotency_key is refused.
        resp = await client.post(ACCEPT_URL, json={"job_id": "j1", "idempotency_key": 7})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "invalid_request: invalid idempotency_key"

        principal = {"X-Cov-Principal": "prn_cov_matrix"}

        # 8) the durable job row raises on the endpoint's own read -> typed 404.
        registry.calls = 0
        registry._row = _completed_row()

        async def _raise_second(self: Any, job_id: str) -> Any:
            registry.calls += 1
            if registry.calls >= 2:
                raise RuntimeError("simulated unreadable job row")
            return dict(_completed_row())

        registry.get_job = _raise_second.__get__(registry)  # type: ignore[method-assign]
        resp = await client.post(ACCEPT_URL, json={"job_id": "j1"}, headers=principal)
        assert resp.status_code == 404
        assert resp.json()["detail"] == "studio state not found"

        # 9) the endpoint's own read returns a non-mapping -> typed 404.
        registry.calls = 0

        async def _string_second(self: Any, job_id: str) -> Any:
            registry.calls += 1
            if registry.calls >= 2:
                return "not-a-mapping"
            return dict(_completed_row())

        registry.get_job = _string_second.__get__(registry)  # type: ignore[method-assign]
        resp = await client.post(ACCEPT_URL, json={"job_id": "j1"}, headers=principal)
        assert resp.status_code == 404
        assert resp.json()["detail"] == "studio state not found"

        # 10) no principal anywhere and no env facts -> typed 503 identity.
        real_facts = studio_api.resolve_studio_facts_from_env
        monkeypatch.setattr(studio_api, "resolve_studio_facts_from_env", lambda: None)
        fresh = _CountingRegistry(_completed_row())
        monkeypatch.setattr("nexus_ai_agent.api.app.get_creative_registry", lambda: fresh)
        resp = await client.post(ACCEPT_URL, json={"job_id": "j1"})
        assert resp.status_code == 503
        assert "identity_unavailable" in resp.json()["detail"]
        monkeypatch.setattr(studio_api, "resolve_studio_facts_from_env", real_facts)
        monkeypatch.setattr("nexus_ai_agent.api.app.get_creative_registry", lambda: registry)

        # 11) cross-project acceptance -> the endpoint maps it to a 404.
        async def _cross_project(self: Any, **kwargs: Any) -> Any:
            raise CrossProjectAccess("revision belongs to another project")

        monkeypatch.setattr(store_module.SqlProjectRevisionStore, "accept_revision", _cross_project)
        registry.get_job = _CountingRegistry(_completed_row()).get_job.__get__(registry)
        registry.calls = 0
        resp = await client.post(
            ACCEPT_URL,
            json={"job_id": "j1"},
            headers=principal,
        )
        assert resp.status_code == 404
        assert resp.json()["detail"] == "revision not found"


async def test_accept_actor_principal_branch_and_asset_version_pinning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The authenticated principal is the actor and the bound asset version
    is pinned onto the acceptance record (the accepted_assetversion contract).
    """
    registry = _CountingRegistry(_completed_row())
    accepted: list[dict[str, Any]] = []

    class _Record:
        def to_dict(self) -> dict[str, str]:
            return {"project_id": PROJECT}

    async def _fake_accept(self: Any, **kwargs: Any) -> _Record:
        accepted.append(kwargs)
        return _Record()

    from nexus_ai_agent.creative.project_state import store as store_module

    monkeypatch.setattr(store_module.SqlProjectRevisionStore, "accept_revision", _fake_accept)

    async with _make_client(monkeypatch, registry) as client:
        resp = await client.post(
            ACCEPT_URL,
            json={"job_id": "j1", "idempotency_key": "cov-k1"},
            headers={"X-Cov-Principal": "prn_cov_actor"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "accepted"
    assert len(accepted) == 1, accepted
    assert accepted[0]["actor_id"] == "prn_cov_actor"
    # The acceptance carries the job's bound asset version — the endpoint must
    # never drop it (this is the accepted_assetversion mutation's detector).
    assert accepted[0]["asset_version_id"] == "av_cov_pin_1"


async def test_accept_revision_store_identity_and_decision_guards() -> None:
    """Store-level acceptance guards refuse closed before any database work."""
    store = SqlProjectRevisionStore()
    with pytest.raises(AcceptanceConflict) as exc:
        await store.accept_revision(
            project_id="",
            revision_id=REVISION,
            job_id="j1",
            actor_id="prn_x",
        )
    assert exc.value.reason == "invalid_acceptance"
    with pytest.raises(AcceptanceConflict) as exc:
        await store.accept_revision(
            project_id=PROJECT,
            revision_id=REVISION,
            job_id="j1",
            actor_id="prn_x",
            decision="REJECT",
        )
    assert exc.value.reason == "invalid_acceptance"


async def test_provenance_drain_cancel_join_timeout_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelling an owning drain whose join then times out logs the typed
    warning (provenance_drain_cancel_join_timeout) before re-raising."""
    import nexus_ai_agent.provenance as provenance_module
    from nexus_ai_agent.api import app as app_module
    from nexus_ai_agent.provenance.outbox import (
        ProvenanceOutboxStore,
        insert_outbox_event_tx,
    )

    db_path = tmp_path / "jobs-cancel-join.sqlite3"
    store = ProvenanceOutboxStore(db_path)
    with store._connection(write=True) as conn:
        insert_outbox_event_tx(
            conn,
            event_type="JOB_COMPLETED",
            job_id="job-cancel-join",
            attempt_id="att-cj-1",
            attempt_epoch=1,
            payload={"job_type": "creative_render", "project_id": "proj-cj"},
            created_at="2026-12-21T00:00:00.000001+00:00",
        )

    entered = threading.Event()
    release = threading.Event()
    real_reconcile = provenance_module.reconcile_queue_provenance

    def blocking_reconcile(queue_db_path: object, *args: Any, **kwargs: Any) -> Any:
        entered.set()
        release.wait(30)
        return real_reconcile(queue_db_path, *args, **kwargs)

    monkeypatch.setattr(provenance_module, "reconcile_queue_provenance", blocking_reconcile)
    # Keep the join window short: the warning must fire without a long wait.
    monkeypatch.setattr(app_module, "_PROVENANCE_DRAIN_JOIN_TIMEOUT_S", 0.1)

    warnings_seen: list[str] = []
    real_warning = app_module.logger.warning

    def recording_warning(msg: str, *args: Any, **kwargs: Any) -> None:
        warnings_seen.append(str(msg))
        return real_warning(msg, *args, **kwargs)

    monkeypatch.setattr(app_module.logger, "warning", recording_warning)

    app_module._note_lifespan_start()
    owner = asyncio.create_task(app_module._drain_provenance(db_path, trigger="startup"))
    assert await asyncio.to_thread(entered.wait, 10.0), "worker never started"
    # The owner is parked inside the caller-timeout await of its own worker:
    # cancelling it must take the CancelledError join path.
    owner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await owner
    assert "provenance_drain_cancel_join_timeout" in warnings_seen, warnings_seen
    release.set()
    app_module._cancel_provenance_progress()


def _base_kwargs(tmp_path: Path, source: Path, **overrides: Any) -> dict[str, Any]:
    data = source.read_bytes()
    kwargs: dict[str, Any] = {
        "project_id": PROJECT,
        "revision_id": REVISION,
        "declared_media_kind": "video",
        "content_sha256": hashlib.sha256(data).hexdigest(),
        "size_bytes": len(data),
        "media_type": "video/mp4",
        "storage_uri": str(source),
    }
    kwargs.update(overrides)
    return kwargs


async def test_input_asset_registration_error_ladder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every pre-database refusal of register_input_asset_version fires typed."""
    from nexus_ai_agent.creative.assets.blob_store import (
        LocalContentAddressedBlobStore,
    )

    source = tmp_path / "cov_input.mp4"
    source.write_bytes(b"\x00\x00\x00\x18ftypisom-fake-cov-input-bytes-0000")
    blob = LocalContentAddressedBlobStore(tmp_path / "cov-blobs")
    store = SqlArtifactBindingStore(blob_store=blob)

    # identity guard
    with pytest.raises(ArtifactBindingError) as exc:
        await store.register_input_asset_version(**_base_kwargs(tmp_path, source, project_id=""))
    assert "identity is incomplete" in str(exc.value)
    # metadata guard
    with pytest.raises(ArtifactBindingError) as exc:
        await store.register_input_asset_version(**_base_kwargs(tmp_path, source, media_type=""))
    assert "metadata is incomplete" in str(exc.value)
    # size guard
    with pytest.raises(ArtifactBindingError) as exc:
        await store.register_input_asset_version(**_base_kwargs(tmp_path, source, size_bytes=0))
    assert "positive integer" in str(exc.value)

    # admitted bytes unavailable (missing file) -> OSError ladder
    with pytest.raises(ArtifactRevisionMismatch) as exc:
        await store.register_input_asset_version(
            **_base_kwargs(tmp_path, source, storage_uri=str(tmp_path / "gone.mp4"))
        )
    assert "unavailable" in str(exc.value)

    # declared digest does not match the measured bytes
    with pytest.raises(ArtifactRevisionMismatch) as exc:
        await store.register_input_asset_version(
            **_base_kwargs(tmp_path, source, content_sha256="0" * 64)
        )
    assert "digest or size does not match" in str(exc.value)

    # declared media type does not match the measured header
    with pytest.raises(ArtifactRevisionMismatch) as exc:
        await store.register_input_asset_version(
            **_base_kwargs(tmp_path, source, media_type="audio/wav")
        )
    assert "do not match the claimed media type" in str(exc.value)

    # staging changed the admitted bytes (fault seam on the public blob API)
    real_stage = blob.stage

    def lying_stage(stream: Any, *, max_bytes: int) -> tuple[str, str, int]:
        key, _digest, size = real_stage(stream, max_bytes=max_bytes)
        return key, "f" * 64, size

    monkeypatch.setattr(blob, "stage", lying_stage)
    monkeypatch.setattr(blob, "remove_staging", lambda key: None)
    with pytest.raises(ArtifactRevisionMismatch) as exc:
        await store.register_input_asset_version(**_base_kwargs(tmp_path, source))
    assert "staging changed" in str(exc.value)
    monkeypatch.undo()

    # canonical publication failed with an OS error
    def failing_store(staging_key: str, blob_key: str) -> tuple[str, int, Any]:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(blob, "store", failing_store)
    with pytest.raises(ArtifactRevisionMismatch) as exc:
        await store.register_input_asset_version(**_base_kwargs(tmp_path, source))
    assert "publication failed" in str(exc.value)

    # publication returned a divergent digest/size -> readback verification
    def lying_store(staging_key: str, blob_key: str) -> tuple[str, int, Any]:
        return "a" * 64, 1, None

    monkeypatch.setattr(blob, "store", lying_store)
    with pytest.raises(ArtifactRevisionMismatch) as exc:
        await store.register_input_asset_version(**_base_kwargs(tmp_path, source))
    assert "readback failed integrity" in str(exc.value)
    monkeypatch.undo()

    # readback hash mismatch -> the second readback integrity refusal
    def lying_open(blob_key: str) -> bytes:
        return b"tampered-readback"

    monkeypatch.setattr(blob, "open", lying_open)
    with pytest.raises(ArtifactRevisionMismatch) as exc:
        await store.register_input_asset_version(**_base_kwargs(tmp_path, source))
    assert "readback failed integrity" in str(exc.value)
    monkeypatch.undo()

    # restore sanity: the untouched happy ladder still reaches the revision
    # load (which refuses typed here because no revision exists in this tmp env)
    from nexus_ai_agent.creative.project_state.models import RevisionNotFound

    with pytest.raises(RevisionNotFound):
        await store.register_input_asset_version(**_base_kwargs(tmp_path, source))


async def test_input_asset_registration_sql_conflict_guards(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The three SQL conflict guards of input registration fire typed against
    a real schema with pre-existing conflicting rows."""
    import importlib.util as _ilu

    _spec = _ilu.spec_from_file_location(
        "_v12_studio_routes_gaps",
        Path(__file__).with_name("test_studio_routes_gaps.py"),
    )
    assert _spec is not None and _spec.loader is not None
    _rg = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_rg)
    SCAFFOLD_PROJECT = _rg.PROJECT
    _admission_scaffold = _rg._admission_scaffold

    _route, digest, source = await _admission_scaffold(monkeypatch, tmp_path)
    project = SCAFFOLD_PROJECT
    head = await SqlProjectRevisionStore().load_head(project)
    assert head is not None
    revision_id = head.revision_id

    def identities(project_id: str, file_digest: str) -> tuple[str, str, str]:
        full = file_digest if file_digest.startswith("sha256:") else f"sha256:{file_digest}"
        suffix = hashlib.sha256(f"{project_id}\0{full}".encode()).hexdigest()
        asset_id = f"source_asset_{suffix}"
        version_id = f"source_version_{suffix}"
        link_id = f"source_link_{hashlib.sha256((project_id + version_id).encode()).hexdigest()}"
        return asset_id, version_id, link_id

    store = SqlArtifactBindingStore()

    def register(path: Path) -> Any:
        data = path.read_bytes()
        return store.register_input_asset_version(
            project_id=project,
            revision_id=revision_id,
            declared_media_kind="video",
            content_sha256=hashlib.sha256(data).hexdigest(),
            size_bytes=len(data),
            media_type="video/mp4",
            storage_uri=str(path),
        )

    # Distinct bytes per case => distinct deterministic identities (no
    # cross-case row collisions inside one schema).
    file_a = tmp_path / "cov_case_a.mp4"
    file_a.write_bytes(b"\x00\x00\x00\x18ftypisom-case-a-bytes")
    file_b = tmp_path / "cov_case_b.mp4"
    file_b.write_bytes(b"\x00\x00\x00\x18ftypisom-case-b-bytes")
    file_c = tmp_path / "cov_case_c.mp4"
    file_c.write_bytes(b"\x00\x00\x00\x18ftypisom-case-c-bytes")

    # (a) asset row with a conflicting media kind
    a_asset, _a_version, _ = identities(
        project, "sha256:" + hashlib.sha256(file_a.read_bytes()).hexdigest()
    )
    async with store._session_factory() as session:
        session.add(orm.Asset(asset_id=a_asset, media_kind="audio"))
        await session.commit()
    with pytest.raises(ArtifactBindingConflict) as exc:
        await register(file_a)
    assert "conflicting media kind" in str(exc.value)

    # (b) version row whose measured facts diverge
    b_digest = hashlib.sha256(file_b.read_bytes()).hexdigest()
    b_asset, b_version, _b_link = identities(project, "sha256:" + b_digest)
    async with store._session_factory() as session:
        session.add(orm.Asset(asset_id=b_asset, media_kind="video"))
        session.add(
            orm.AssetVersion(
                version_id=b_version,
                asset_id=b_asset,
                content_sha256=b_digest,
                size_bytes=file_b.stat().st_size + 1,
                media_kind="video",
                media_type="video/mp4",
                blob_key="cov-divergent",
            )
        )
        await session.commit()
    with pytest.raises(ArtifactBindingConflict) as exc:
        await register(file_b)
    assert "identity diverged" in str(exc.value)

    # (c) link row owned by a different project
    c_digest = hashlib.sha256(file_c.read_bytes()).hexdigest()
    c_asset, c_version, c_link = identities(project, "sha256:" + c_digest)
    async with store._session_factory() as session:
        session.add(orm.Asset(asset_id=c_asset, media_kind="video"))
        session.add(
            orm.AssetVersion(
                version_id=c_version,
                asset_id=c_asset,
                content_sha256=c_digest,
                size_bytes=file_c.stat().st_size,
                media_kind="video",
                media_type="video/mp4",
                blob_key="cov-cross",
            )
        )
        session.add(
            orm.ProjectAssetLink(
                link_id=c_link,
                project_id="proj-foreign-cov",
                asset_id=c_asset,
                version_id=c_version,
            )
        )
        await session.commit()
    with pytest.raises(CrossProjectAccess) as exc:
        await register(file_c)
    assert "already linked to different project facts" in str(exc.value)


async def test_outbox_two_independent_jobs_and_replay_dedup(
    tmp_path: Path,
) -> None:
    """Two independent valid events: A carries input assets (materialized as
    graph nodes), B is the supported no-input completion (empty-input exit
    branch). Replay of an identical event identity is a no-op (dedup)."""
    from nexus_ai_agent.adapters.in_process_job_queue import InProcessJobQueue
    from nexus_ai_agent.application.ports.job_queue import JobStatus
    from nexus_ai_agent.jobs.verification import VerificationOutcome
    from nexus_ai_agent.provenance import CreativeGraph, reconcile_queue_provenance
    from nexus_ai_agent.provenance.outbox import (
        OUTBOX_EVENT_JOB_COMPLETED,
        ProvenanceOutboxStore,
        insert_outbox_event_tx,
        make_outbox_id,
    )
    from nexus_ai_agent.provenance.paths import creative_graph_db_path

    queue_db = tmp_path / "jobs-outbox-two-jobs.sqlite3"
    artifact = tmp_path / "out.mp4"
    artifact.write_bytes(b"ftyp-outbox-two-jobs-cov")
    digest = "sha256:" + hashlib.sha256(artifact.read_bytes()).hexdigest()

    async def handler(payload: dict[str, object]) -> dict[str, object]:
        base: dict[str, object] = {
            "artifact_path": str(artifact),
            "sha256": digest,
            "project_id": "proj-ob",
            "base_revision_id": "sha256:" + "e" * 64,
        }
        if payload.get("no_inputs"):
            # Supported no-input completion: no input lineage to materialize.
            return base
        base.update(
            {
                "accepted_revision_id": "sha256:" + "f" * 64,
                "input_asset_version_ids": ["ver_in_ob1"],
                "asset_version_id": "ver_out_ob1",
            }
        )
        return base

    def verifier(payload: dict[str, object], result: dict[str, object]) -> VerificationOutcome:
        return VerificationOutcome(
            ok=True,
            reason_code=None,
            summary={
                "status": "verified",
                "physical_identity": {
                    "artifact_path": str(artifact),
                    "sha256": digest,
                    "size_bytes": artifact.stat().st_size,
                },
            },
        )

    queue = InProcessJobQueue(
        queue_db,
        handlers={"creative_render": handler},
        artifact_verifiers={"creative_render": verifier},
    )
    job_a = await queue.enqueue(
        job_type="creative_render",
        idempotency_key="outbox-two-a",
        payload={
            "idempotency_key": "outbox-two-a",
            "project_id": "proj-ob",
            "revision_id": "sha256:" + "e" * 64,
            "input_asset_version_ids": ["ver_in_ob1"],
            "user_id": 1,
            "chat_id": 2,
        },
    )
    job_b = await queue.enqueue(
        job_type="creative_render",
        idempotency_key="outbox-two-b",
        payload={
            "idempotency_key": "outbox-two-b",
            "project_id": "proj-ob",
            "revision_id": "sha256:" + "e" * 64,
            "no_inputs": True,
            "user_id": 1,
            "chat_id": 2,
        },
    )
    for _ in range(300):
        if (
            await queue.get_status(job_a) == JobStatus.COMPLETED
            and await queue.get_status(job_b) == JobStatus.COMPLETED
        ):
            break
        await asyncio.sleep(0.02)
    assert await queue.get_status(job_a) == JobStatus.COMPLETED
    assert await queue.get_status(job_b) == JobStatus.COMPLETED
    await queue.shutdown()

    outbox = ProvenanceOutboxStore(queue_db)
    with outbox._connection(write=False) as conn:
        total_rows = conn.execute("SELECT COUNT(*) FROM provenance_outbox").fetchone()[0]
        assert total_rows >= 2, total_rows

    report = reconcile_queue_provenance(queue_db)
    assert report.failed == 0, report.errors
    assert report.applied >= 2, report
    with outbox._connection(write=False) as conn:
        not_applied = conn.execute(
            "SELECT COUNT(*) FROM provenance_outbox WHERE status != 'APPLIED'"
        ).fetchone()[0]
        assert not_applied == 0, not_applied

    # Observable state: A's input asset materialized; B's job node exists.
    graph = CreativeGraph(creative_graph_db_path(queue_db))
    nodes = graph.nodes_for_project("proj-ob")
    asset_nodes = [
        n
        for n in nodes
        if n.kind == "ARTIFACT" and (n.payload or {}).get("asset_version_id") == "ver_in_ob1"
    ]
    assert asset_nodes, "event A must materialize its input AssetVersion node"
    job_nodes = [
        n for n in nodes if n.kind == "COMMAND" and (n.payload or {}).get("job_id") == job_b
    ]
    assert job_nodes, "event B must materialize its job node"

    # Replay deduplication: re-inserting the identical event identity
    # (job_id, attempt_epoch, event_type -> deterministic outbox_id) is a
    # no-op, and a second reconcile applies nothing twice.
    with outbox._connection(write=True) as conn:
        insert_again = insert_outbox_event_tx(
            conn,
            event_type=OUTBOX_EVENT_JOB_COMPLETED,
            job_id=job_a,
            attempt_id="replay-of-a",
            attempt_epoch=1,
            payload={
                "job_type": "creative_render",
                "project_id": "proj-ob",
                "input_asset_version_ids": ["ver_in_ob1"],
            },
        )
    expected_id = make_outbox_id(job_a, 1, OUTBOX_EVENT_JOB_COMPLETED)
    assert insert_again == expected_id
    with outbox._connection(write=False) as conn:
        after_rows = conn.execute("SELECT COUNT(*) FROM provenance_outbox").fetchone()[0]
        assert after_rows == total_rows, (total_rows, after_rows)
    replay = reconcile_queue_provenance(queue_db)
    assert replay.applied == 0 and replay.failed == 0, replay
