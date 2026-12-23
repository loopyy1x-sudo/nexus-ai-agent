"""Durable AssetVersion identity: the exact persisted record, not a digest alias.

NAGAR ONE Wave 3.  ``register_verified_asset_version`` must return the same
identity it durably persists, and every adversarial input must be refused with
its exact typed error while the lineage tables stay untouched:

* ``registration.asset_version_id`` equals the ``assetversion`` primary key,
  the ``projectartifactbinding.artifact_version_id`` column, and the
  ``list_for_revision`` readback — one identifier, four places, equal;
* the persisted row carries the *measured* facts (content digest, size, media
  type, blob key, filename), not whatever the caller claimed;
* eight refusals — incomplete identity, non-positive fencing token, dead
  execution fence, incomplete verification metadata, tampered digest, tampered
  size, media-signature mismatch, unknown revision — raise the exact exception
  class and create zero rows in asset / assetversion / projectassetlink /
  projectartifactbinding / artifactcontentowner.

The database is the real one (SQLite via ``NEXUS_DB_PATH``) and the artifact is
a real file on disk.  The content-addressed blob store is append-only and
reconciler-owned, so "no partial durable state" is asserted on the five
lineage tables — the durable contract under test.

Wave 11 (zero-defect lifecycle closure) appends two further contracts:

* an 11-case HTTP adversarial matrix — every case a typed refusal that leaves
  zero durable queue rows, each case followed by a control submission on the
  same rig proving the harness itself still admits a signed trim;
* a two-process restart harness — two genuinely independent Python
  subprocesses over ONE database and ONE storage root: idempotent replay,
  durable state readback, a byte-identical download, and a production
  ``PassportBuilder`` reconstruction that must reach ``VERIFIED`` after the
  restart, all recorded in the exact Wave 11 evidence manifest.

  Wave 12 (criterion 4 completion) adds the revision-bound passport envelope:
  a real signed admission whose input AssetVersion is registered from the
  MEASURED source bytes and declared in the payload, reconciled into the
  durable provenance graph, then sealed by the existing keyring and verified
  facet by facet against that graph — with typed refusals for every tamper.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, select

from nexus_ai_agent.config import settings as settings_module
from nexus_ai_agent.creative.assets.blob_store import LocalContentAddressedBlobStore
from nexus_ai_agent.creative.project_state.models import (
    ArtifactBindingError,
    ArtifactRevisionMismatch,
    RevisionNotFound,
    RevisionRecord,
)
from nexus_ai_agent.creative.project_state.store import (
    SqlArtifactBindingStore,
    SqlProjectRevisionStore,
)
from nexus_ai_agent.creative.studio.models import Project, Timeline
from nexus_ai_agent.storage import models as orm
from nexus_ai_agent.storage.db import get_session
from nexus_ai_agent.storage.migrations import ensure_startup_schema

PROJECT = "wave3-identity-project"
JOB_ID = "wave3-job"
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"nexus-wave3-asset-identity" * 3
LINEAGE_TABLES = (
    orm.Asset,
    orm.AssetVersion,
    orm.ProjectAssetLink,
    orm.ProjectArtifactBinding,
    orm.ArtifactContentOwner,
)


async def _lineage_counts() -> tuple[int, ...]:
    """Row counts of the five durable lineage tables."""
    async with get_session() as session:
        counts: list[int] = []
        for table in LINEAGE_TABLES:
            count = await session.execute(select(func.count()).select_from(table))
            counts.append(count.scalar_one())
        return tuple(counts)


async def _commit_revision() -> RevisionRecord:
    project = Project(
        project_id=PROJECT,
        name="Wave3 identity",
        timeline=Timeline(timeline_id="main", duration_us=1_000_000, tracks=[]),
        assets=[],
    )
    return await SqlProjectRevisionStore().commit(
        project,
        authorized_project_id=PROJECT,
        expected_parent_revision_id=None,
    )


async def _setup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[SqlArtifactBindingStore, RevisionRecord, Path, str, LocalContentAddressedBlobStore]:
    """Real SQLite schema, one immutable revision, one real artifact file."""
    monkeypatch.setenv("NEXUS_DB_PATH", str(tmp_path / "identity.sqlite"))
    monkeypatch.delenv("NEXUS_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    settings_module.get_settings.cache_clear()
    await asyncio.to_thread(ensure_startup_schema)
    revision = await _commit_revision()
    artifact = tmp_path / "artifact.png"
    artifact.write_bytes(PNG_BYTES)
    digest = "sha256:" + hashlib.sha256(PNG_BYTES).hexdigest()
    blob_store = LocalContentAddressedBlobStore(tmp_path / "blobs")
    store = SqlArtifactBindingStore(blob_store=blob_store)
    return store, revision, artifact, digest, blob_store


def _register_kwargs(revision_id: str, artifact: Path, digest: str) -> dict[str, object]:
    return {
        "project_id": PROJECT,
        "revision_id": revision_id,
        "job_id": JOB_ID,
        "attempt_id": f"{JOB_ID}:1",
        "fencing_token": 1,
        "content_sha256": digest,
        "size_bytes": artifact.stat().st_size,
        "media_type": "image/png",
        "storage_uri": str(artifact),
        "verifier_digest": "sha256:" + "a" * 64,
        "passport_id": "passport-wave3",
        "passport_digest": "sha256:" + "b" * 64,
        "fence_check": lambda: True,
    }


async def test_asset_version_identity_is_the_exact_persisted_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The returned identity IS the persisted record, in every read path."""
    store, revision, artifact, digest, blob_store = await _setup(monkeypatch, tmp_path)
    try:
        registration = await store.register_verified_asset_version(
            **_register_kwargs(revision.revision_id, artifact, digest)
        )

        # One identifier, four places: returned ID, binding receipt, persisted
        # row primary key, and the revision readback must all be that string.
        assert registration.asset_version_id == registration.binding.artifact_version_id

        async with get_session() as session:
            version = await session.get(orm.AssetVersion, registration.asset_version_id)
            assert version is not None
            assert version.version_id == registration.asset_version_id
            assert version.asset_id == registration.asset_id
            assert version.content_sha256 == digest.removeprefix("sha256:")
            assert version.size_bytes == len(PNG_BYTES)
            assert version.media_type == "image/png"
            assert version.media_kind == "image"
            assert version.original_filename == artifact.name
            assert version.blob_key == blob_store.blob_key_for(digest.removeprefix("sha256:"))
            binding_row = await session.get(orm.ProjectArtifactBinding, (digest, JOB_ID))
            assert binding_row is not None
            assert binding_row.artifact_version_id == version.version_id
            assert binding_row.artifact_kind == "image"
            assert binding_row.size_bytes == len(PNG_BYTES)
            assert binding_row.attempt == 1
            link = (
                await session.execute(
                    select(orm.ProjectAssetLink).where(
                        orm.ProjectAssetLink.version_id == registration.asset_version_id
                    )
                )
            ).scalar_one()
            assert link.asset_id == registration.asset_id
            owner = await session.get(orm.ArtifactContentOwner, digest)
            assert owner is not None
            assert owner.project_id == PROJECT

        listed = await store.list_for_revision(PROJECT, revision.revision_id)
        assert [row.artifact_version_id for row in listed] == [registration.asset_version_id]

        # Idempotent replay returns the identical identity and adds no rows.
        counts = await _lineage_counts()
        replay = await store.register_verified_asset_version(
            **_register_kwargs(revision.revision_id, artifact, digest)
        )
        assert replay.asset_version_id == registration.asset_version_id
        assert replay.binding.artifact_version_id == registration.asset_version_id
        assert await _lineage_counts() == counts
    finally:
        settings_module.get_settings.cache_clear()


@pytest.mark.parametrize(
    ("expected_error", "message", "overrides"),
    [
        (ArtifactBindingError, "identity is incomplete", {"job_id": ""}),
        (
            ArtifactBindingError,
            "fencing_token must be a positive integer",
            {"fencing_token": 0},
        ),
        (
            ArtifactBindingError,
            "stale or unverifiable execution fence",
            {"fence_check": lambda: False},
        ),
        (
            ArtifactBindingError,
            "verified asset metadata is incomplete",
            {"passport_digest": ""},
        ),
        (
            ArtifactRevisionMismatch,
            "published asset digest or size does not match",
            {"content_sha256": "sha256:" + "0" * 64},
        ),
        (
            ArtifactRevisionMismatch,
            "published asset digest or size does not match",
            {"size_bytes": len(PNG_BYTES) + 1},
        ),
        (
            ArtifactRevisionMismatch,
            "do not match the claimed media type",
            {"media_type": "video/mp4"},
        ),
        (RevisionNotFound, "not found", {"revision_id": "sha256:" + "f" * 64}),
    ],
    ids=[
        "incomplete-identity",
        "non-positive-fence",
        "dead-fence",
        "incomplete-metadata",
        "tampered-digest",
        "tampered-size",
        "media-signature-mismatch",
        "unknown-revision",
    ],
)
async def test_eight_adversarial_registrations_are_refused_without_partial_state(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    expected_error: type[Exception],
    message: str,
    overrides: dict[str, object],
) -> None:
    """Each refusal raises its exact class and creates zero lineage rows."""
    store, revision, artifact, digest, _blob_store = await _setup(monkeypatch, tmp_path)
    try:
        kwargs = _register_kwargs(revision.revision_id, artifact, digest)
        kwargs.update(overrides)
        before = await _lineage_counts()
        with pytest.raises(expected_error, match=message) as exc_info:
            await store.register_verified_asset_version(**kwargs)
        assert type(exc_info.value) is expected_error
        assert await _lineage_counts() == before
    finally:
        settings_module.get_settings.cache_clear()


def test_explicit_acceptance_is_a_durable_cas_transition_with_refusal_matrix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explicit Acceptance: one durable row, written only by a fully
    authorized decision; every refusal leaves zero durable state.

    The acceptance authority is the existing ``media_slice_decisions`` store
    (Law R31): ``BEGIN IMMEDIATE`` serializes the transition, the passport row
    is a precondition, the durable actor row (status and role) is re-read
    inside the transaction, and the ``(project_id, idempotency_key)`` primary
    key makes each recorded decision a CAS-style last-decision-wins transition.
    """
    from fastapi.testclient import TestClient

    from nexus_ai_agent.api.app import app
    from nexus_ai_agent.api.studio_real_media_slice_api import reset_cached_orchestrators
    from nexus_ai_agent.config.settings import get_settings
    from nexus_ai_agent.creative.real_media_vertical_slice.vertical_slice_orchestrator import (
        RealMediaVerticalSliceOrchestrator,
    )

    token = "wave6-acceptance-token"
    project = "proj-accept"
    base = "/api/v1/studio/real-media-slice"
    auth = {"Authorization": f"Bearer {token}"}
    db_path = tmp_path / "acceptance.db"
    cas_dir = tmp_path / "cas"
    roles_json = (
        '{"renderer-1": "studio_admin", "ghost-1": "studio_admin",'
        ' "mismatch-1": "studio_admin", "sleeper-1": "studio_admin"}'
    )

    def decision_rows() -> list[tuple[object, ...]]:
        with sqlite3.connect(db_path) as connection:
            return connection.execute(
                "SELECT project_id, idempotency_key, decision, actor_id, note"
                " FROM media_slice_decisions ORDER BY project_id, idempotency_key"
            ).fetchall()

    def post(client: TestClient, payload: dict[str, object], headers: dict[str, str] | None = None):
        return client.post(
            f"{base}/decision", json=payload, headers=auth if headers is None else headers
        )

    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", token)
    monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", project)
    monkeypatch.setenv("NEXUS_STUDIO_CALLER_ACTOR_ID", "renderer-1")
    monkeypatch.setenv("NEXUS_STUDIO_ACTOR_ROLES_JSON", roles_json)
    monkeypatch.setenv("NEXUS_MEDIA_SLICE_DB_PATH", str(db_path))
    monkeypatch.setenv("NEXUS_MEDIA_SLICE_CAS_DIR", str(cas_dir))
    monkeypatch.delenv("NEXUS_MEDIA_SLICE_SIGNING_KEY", raising=False)
    monkeypatch.delenv("NEXUS_ENV", raising=False)
    monkeypatch.delenv("NEXUS_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    get_settings.cache_clear()
    reset_cached_orchestrators()
    try:
        body: dict[str, object] = {
            "project_id": project,
            "idempotency_key": "accept-k1",
            "decision": "ACCEPT",
            "note": "wave6 acceptance",
        }
        client = TestClient(app)

        # 1) Misconfigured storage refuses after the credential, before the
        #    body: nothing is created, not even the slice database.
        monkeypatch.delenv("NEXUS_MEDIA_SLICE_DB_PATH", raising=False)
        monkeypatch.delenv("NEXUS_MEDIA_SLICE_CAS_DIR", raising=False)
        unconfigured = post(client, body)
        assert unconfigured.status_code == 503, unconfigured.text
        assert unconfigured.json()["detail"] == "real-media slice storage is not configured"
        assert not db_path.exists()
        monkeypatch.setenv("NEXUS_MEDIA_SLICE_DB_PATH", str(db_path))
        monkeypatch.setenv("NEXUS_MEDIA_SLICE_CAS_DIR", str(cas_dir))

        # Seed the two durable preconditions: the actor authority rows and one
        # sealed passport for the key that will be decided.
        seed = RealMediaVerticalSliceOrchestrator(db_path=db_path, cas_dir=cas_dir)
        seed.register_actor("renderer-1", "studio_admin")
        seed.register_actor("sleeper-1", "studio_admin", status="SUSPENDED")
        seed.register_actor("mismatch-1", "renderer")
        seed.close()
        with sqlite3.connect(db_path) as connection:
            connection.execute(
                "INSERT INTO media_slice_passports"
                " (project_id, idempotency_key, sequence, passport_json, passport_sha256,"
                "  prev_passport_sha256, cas_path, cas_sha256, created_at)"
                " VALUES (?, ?, 1, '{}', ?, ?, ?, ?, ?)",
                (
                    project,
                    "accept-k1",
                    "0" * 64,
                    "0" * 64,
                    str(cas_dir / "sealed.bin"),
                    "1" * 64,
                    "2026-12-18T00:00:00Z",
                ),
            )
        assert decision_rows() == []

        # 2) Missing credential: 401, no durable state.
        assert post(client, body, headers={}).status_code == 401
        assert decision_rows() == []

        # 3) An identity field in the body is a parse refusal, never authority.
        identity_claim = {**body, "actor_id": "renderer-1"}
        assert post(client, identity_claim).status_code == 422
        assert decision_rows() == []

        # 4) A project outside the allowlist: 403, no durable state.
        foreign = {**body, "project_id": "proj-foreign"}
        foreign_response = post(client, foreign)
        assert foreign_response.status_code == 403, foreign_response.text
        assert foreign_response.json()["detail"] == "project is not allowlisted"
        assert decision_rows() == []

        # 5) An actor with no durable row: 403, no durable state.
        monkeypatch.setenv("NEXUS_STUDIO_CALLER_ACTOR_ID", "ghost-1")
        ghost = post(client, body)
        assert ghost.status_code == 403, ghost.text
        assert ghost.json()["detail"] == "unknown actor: ghost-1"
        assert decision_rows() == []
        monkeypatch.setenv("NEXUS_STUDIO_CALLER_ACTOR_ID", "renderer-1")

        # 6) A durable actor row that is not ACTIVE: 403, no durable state.
        monkeypatch.setenv("NEXUS_STUDIO_CALLER_ACTOR_ID", "sleeper-1")
        suspended = post(client, body)
        assert suspended.status_code == 403, suspended.text
        assert "not ACTIVE" in str(suspended.json()["detail"])
        assert decision_rows() == []
        monkeypatch.setenv("NEXUS_STUDIO_CALLER_ACTOR_ID", "renderer-1")

        # 7) A server-side role assertion disagreeing with the durable row is
        #    refused INSIDE the write transaction (the HTTP surface passes
        #    role=None by design, so this engine-level check is proven here):
        #    typed error, zero durable state.
        from nexus_ai_agent.creative.real_media_vertical_slice.vertical_slice_orchestrator import (
            ActorRoleMismatchError,
            SliceActor,
        )

        engine = RealMediaVerticalSliceOrchestrator(db_path=db_path, cas_dir=cas_dir)
        with pytest.raises(ActorRoleMismatchError):
            engine.accept_or_reject_revision(
                project,
                "accept-k1",
                SliceActor(actor_id="mismatch-1", role="studio_admin"),
                "ACCEPT",
            )
        engine.close()
        assert decision_rows() == []

        # 8) An unknown decision value: typed 409, no durable state.
        invalid = post(client, {**body, "decision": "MAYBE"})
        assert invalid.status_code == 409, invalid.text
        assert "decision must be one of" in str(invalid.json()["detail"])
        assert decision_rows() == []

        # 9) A key with no sealed passport: typed 409, no durable state.
        no_passport = post(client, {**body, "idempotency_key": "no-passport"})
        assert no_passport.status_code == 409, no_passport.text
        assert no_passport.json()["detail"] == "cannot decide a slice with no passport"
        assert decision_rows() == []

        # The transition itself: a fully authorized ACCEPT lands as exactly
        # one durable row with the server-bound actor.
        accepted = post(client, body)
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["decision"] == "ACCEPT"
        rows = decision_rows()
        assert len(rows) == 1
        assert rows[0][:4] == (project, "accept-k1", "ACCEPT", "renderer-1")
        assert rows[0][4] == "wave6 acceptance"
        assert rows[0][4] and isinstance(accepted.json()["created_at"], str)

        # CAS semantics: the same primary key can only ever hold ONE decision;
        # a later authorized decision replaces it atomically, never duplicates.
        rejected = post(client, {**body, "decision": "REJECT", "note": "changed mind"})
        assert rejected.status_code == 200, rejected.text
        rows = decision_rows()
        assert len(rows) == 1
        assert rows[0][:5] == (project, "accept-k1", "REJECT", "renderer-1", "changed mind")

        # Refusals after the transition must not disturb the durable record.
        assert post(client, {**body, "decision": "MAYBE"}).status_code == 409
        assert decision_rows() == rows
    finally:
        reset_cached_orchestrators()
        get_settings.cache_clear()


# --------------------------------------------------------------------------- #
# Wave 11 — adversarial HTTP matrix (criterion 6): typed refusals, durable-empty
# --------------------------------------------------------------------------- #

MATRIX_PROJECT = "proj-matrix"
MATRIX_HMAC = "closeout-matrix-hmac-key-0123456789abcdef"
MATRIX_DASH = "closeout-matrix-dashboard-token"
RESTART_PROJECT = "proj-restart"
RESTART_HMAC = "closeout-restart-hmac-key-0123456789abcdef"
RESTART_DASH = "closeout-restart-dashboard-token"

#: The eleven adversarial cases of the Wave 11 HTTP matrix.  Each case is one
#: parametrized item: the exact typed refusal, zero durable queue rows, no
#: traceback leakage, and a control submission proving the same rig admits.
_MATRIX_CASES = (
    "state-without-bearer",
    "traversal-job-id",
    "malformed-project-id",
    "unconfigured-project",
    "unknown-job",
    "submission-without-signature-headers",
    "forged-signature",
    "stale-signature-timestamp",
    "signed-non-json-body",
    "signed-json-list-body",
    "audio-submission-without-input-sha256",
)


@pytest.mark.parametrize("case", _MATRIX_CASES)
async def test_adversarial_http_matrix_is_typed_and_durable_empty(
    case: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """One adversarial HTTP case: the typed refusal and a durable-empty queue.

    Wave 11, criterion 6 — every adversarial case asserts the HTTP status,
    the typed error the contract names, and that the durable queue holds ZERO
    rows afterwards.  A control submission on the identical rig (same env,
    same signed admission) then lands exactly one row, so an empty count
    proves the refusal, not a broken harness.  All responses are checked for
    traceback leakage before the control runs.
    """
    from nexus_ai_agent.api import app as app_module

    for key, value in {
        "NEXUS_DB_PATH": str(tmp_path / "app.sqlite"),
        "NEXUS_STUDIO_PROJECT_IDS": MATRIX_PROJECT,
        "NEXUS_STUDIO_REQUIRE_PRINCIPAL": "0",
        "NEXUS_API_HMAC_KEY": MATRIX_HMAC,
        "NEXUS_DASHBOARD_TOKEN": MATRIX_DASH,
        "NEXUS_STUDIO_PRINCIPAL_ID": "matrix-principal",
        "NEXUS_STUDIO_CHANNEL_BINDING_ID": "matrix-binding",
        "CREATIVE_TEMP_DIR": str(tmp_path),
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("NEXUS_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    settings_module.get_settings.cache_clear()
    try:
        await asyncio.to_thread(ensure_startup_schema)

        # A committed revision (admission pins the head) and real input bytes
        # on disk (the canonical handoff measures them itself).
        workspace = tmp_path / "creative_matrix"
        workspace.mkdir()
        (workspace / "source.mp4").write_bytes(
            b"\x00\x00\x00\x18ftypmp42" + b"matrix-source-bytes" * 8
        )
        await SqlProjectRevisionStore().commit(
            Project(
                project_id=MATRIX_PROJECT,
                name="Matrix",
                timeline=Timeline(timeline_id="main", duration_us=1_000_000, tracks=[]),
                assets=[],
            ),
            authorized_project_id=MATRIX_PROJECT,
            expected_parent_revision_id=None,
        )

        def signed(body: bytes, *, timestamp: int | None = None) -> dict[str, str]:
            stamp = str(int(time.time()) if timestamp is None else timestamp)
            sig = hmac.new(
                MATRIX_HMAC.encode(), f"{stamp}:".encode() + body, hashlib.sha256
            ).hexdigest()
            return {
                "Authorization": f"Bearer {MATRIX_DASH}",
                "Content-Type": "application/json",
                "X-NEXUS-Timestamp": stamp,
                "X-NEXUS-Signature": sig,
            }

        def queue_count() -> int:
            sidecar = str(tmp_path / "app.sqlite") + ".jobs.sqlite3"
            with sqlite3.connect(sidecar) as conn:
                row = conn.execute("SELECT COUNT(*) FROM nexus_job_queue").fetchone()
            return int(row[0])

        state_url = f"/api/studio/projects/{MATRIX_PROJECT}/jobs/{{job_id}}/state"
        submit_url = f"/api/studio/projects/{MATRIX_PROJECT}/renders"
        bearer = {"Authorization": f"Bearer {MATRIX_DASH}"}
        trim = json.dumps(
            {
                "operation": "trim",
                "in_point_us": 0,
                "out_point_us": 500_000,
                "media_duration_us": 1_000_000,
                "workspace_dir": str(workspace),
                "input_path": str(workspace / "source.mp4"),
                "idempotency_key": "matrix-control",
            }
        ).encode()

        responses: list[httpx.Response] = []
        transport = httpx.ASGITransport(app=app_module.app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            async with app_module.app.router.lifespan_context(app_module.app):

                async def get(url: str, headers: dict[str, str]) -> httpx.Response:
                    response = await client.get(url, headers=headers)
                    responses.append(response)
                    return response

                async def post(body: bytes, headers: dict[str, str]) -> httpx.Response:
                    response = await client.post(submit_url, content=body, headers=headers)
                    responses.append(response)
                    return response

                if case == "state-without-bearer":
                    # 1) A state read without the dashboard bearer is a 401.
                    response = await get(state_url.format(job_id="any-job"), headers={})
                    assert response.status_code == 401, response.text
                    assert response.json()["detail"] == "authentication required"
                elif case == "traversal-job-id":
                    # 2) A traversal-shaped job id is a typed 400 pre-lookup.
                    response = await get(state_url.format(job_id="a..b"), headers=bearer)
                    assert response.status_code == 400, response.text
                    assert response.json()["detail"] == "invalid job id"
                elif case == "malformed-project-id":
                    # 3) The project-scope validator refuses malformed ids.
                    response = await get(
                        "/api/studio/projects/bad!/jobs/probe/state", headers=bearer
                    )
                    assert response.status_code == 400, response.text
                    assert response.json()["detail"] == "invalid project id"
                elif case == "unconfigured-project":
                    # 4) An unconfigured project is a non-enumerating 404.
                    response = await get(
                        "/api/studio/projects/proj-ghost/jobs/probe/state", headers=bearer
                    )
                    assert response.status_code == 404, response.text
                    assert response.json()["detail"] == "studio project not found"
                elif case == "unknown-job":
                    # 5) An unknown job of an authorized project is a 404.
                    response = await get(state_url.format(job_id="no-such-job"), headers=bearer)
                    assert response.status_code == 404, response.text
                    assert response.json()["detail"] == "studio state not found"
                elif case == "submission-without-signature-headers":
                    # 6) A submission without signature headers is a typed 401.
                    response = await post(trim, headers=bearer)
                    assert response.status_code == 401, response.text
                    assert response.json()["detail"] == "missing signature headers"
                elif case == "forged-signature":
                    # 7) A forged signature never reaches the body parser.
                    forged = signed(trim)
                    forged["X-NEXUS-Signature"] = "00" * 32
                    response = await post(trim, headers=forged)
                    assert response.status_code == 401, response.text
                    assert response.json()["detail"] == "invalid signature"
                elif case == "stale-signature-timestamp":
                    # 8) A stale signing timestamp is refused, unverified.
                    response = await post(trim, headers=signed(trim, timestamp=1))
                    assert response.status_code == 401, response.text
                    assert response.json()["detail"] == "stale signature timestamp"
                elif case == "signed-non-json-body":
                    # 9) A signed body that is not JSON is a typed 400.
                    not_json = b"this is not json"
                    response = await post(not_json, headers=signed(not_json))
                    assert response.status_code == 400, response.text
                    assert response.json()["detail"] == "invalid_request: body is not JSON"
                elif case == "signed-json-list-body":
                    # 10) A signed JSON list is a typed 400 (object required).
                    as_list = b'["not", "an", "object"]'
                    response = await post(as_list, headers=signed(as_list))
                    assert response.status_code == 400, response.text
                    assert response.json()["detail"] == ("invalid_request: body must be an object")
                elif case == "audio-submission-without-input-sha256":
                    # 11) An audio submission without the admitted bytes digest
                    #     is refused by the typed submission contract.
                    audio = json.dumps(
                        {
                            "operation": "beats",
                            "workspace_dir": str(workspace),
                            "input_path": str(workspace / "source.mp4"),
                            "media_duration_us": 1_000_000,
                        }
                    ).encode()
                    response = await post(audio, headers=signed(audio))
                    assert response.status_code == 400, response.text
                    detail = str(response.json()["detail"])
                    assert detail.startswith("invalid_request:")
                    assert "audio operations require input_sha256" in detail
                else:  # pragma: no cover - the parametrize tuple is closed
                    raise AssertionError(f"unknown matrix case {case!r}")

                # The refusal itself must leave no durable queue row, and no
                # response may leak internals.
                assert queue_count() == 0, case
                for response in responses:
                    assert "Traceback" not in response.text
                    assert 'File "' not in response.text

                # Control: the same rig admits a signed trim — exactly one row.
                control = await post(trim, headers=signed(trim))
                assert control.status_code == 202, control.text
                assert isinstance(control.json().get("job_id"), str)
                assert queue_count() == 1
    finally:
        settings_module.get_settings.cache_clear()


# --------------------------------------------------------------------------- #
# Wave 11 — two-process restart with the exact evidence manifest (criterion 6)
# --------------------------------------------------------------------------- #

_RESTART_HARNESS = '''\
"""One phase of the Wave 11 two-process restart harness.

The parent runs this file as two genuinely independent Python subprocesses
(phase "a", then phase "b") against ONE database and ONE storage root.  No
mocks anywhere: production composition root, real Worker, canonical
CommandBus, real FFmpeg, independent verifier, production PassportBuilder.
Each phase writes its durable facts to the given facts file and exits non-zero
on the first contract violation.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

PROJECT = "proj-restart"
TERMINAL = {"completed", "failed_terminal", "failed_retryable"}


def _signed(body: bytes) -> dict[str, str]:
    stamp = str(int(time.time()))
    sig = hmac.new(
        os.environ["NEXUS_API_HMAC_KEY"].encode(),
        f"{stamp}:".encode() + body,
        hashlib.sha256,
    ).hexdigest()
    return {
        "Authorization": "Bearer " + os.environ["NEXUS_DASHBOARD_TOKEN"],
        "Content-Type": "application/json",
        "X-NEXUS-Timestamp": stamp,
        "X-NEXUS-Signature": sig,
    }


def _identity(path: str) -> str:
    stat = os.stat(path)
    return f"{Path(path).resolve()}|{stat.st_ino}"


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


async def main() -> None:
    phase, facts_path, body_path = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])
    from nexus_ai_agent.config.settings import get_settings

    get_settings.cache_clear()
    from nexus_ai_agent.storage.migrations import ensure_startup_schema

    await asyncio.to_thread(ensure_startup_schema)

    # Canonical identity from the SQL directory — the production composition
    # pattern (resolve_or_create + ensure_project), idempotent in both phases.
    from nexus_ai_agent.adapters.sql_application_directory import (
        SQLApplicationDirectory,
        channel_binding_id,
    )
    from nexus_ai_agent.application.principal import ChannelBinding

    directory = SQLApplicationDirectory()
    binding = ChannelBinding("cli", "restart-owner")
    principal = directory.resolve_or_create(binding)
    directory.ensure_project(PROJECT, principal)
    os.environ["NEXUS_STUDIO_PRINCIPAL_ID"] = str(principal)
    os.environ["NEXUS_STUDIO_CHANNEL_BINDING_ID"] = channel_binding_id(binding)
    get_settings.cache_clear()

    import httpx

    from nexus_ai_agent.api import app as app_module
    from nexus_ai_agent.creative.project_state.store import SqlProjectRevisionStore
    from nexus_ai_agent.creative.studio.models import (
        AssetRecord,
        Clip,
        MediaRef,
        Project,
        Timeline,
        TimeRangeUS,
        Track,
    )

    body = body_path.read_bytes()
    facts: dict[str, object] = {"pid": os.getpid(), "phase": phase, "project_id": PROJECT}

    if phase == "a":
        # Process A owns the durable genesis: one immutable revision.
        payload = json.loads(body)
        source_digest = str(payload["input_sha256"])
        media = MediaRef(
            asset_id="src",
            media_kind="video",
            content_sha256=source_digest,
            duration_us=1_000_000,
        )
        span = TimeRangeUS(start_us=0, end_us=1_000_000)
        revision = await SqlProjectRevisionStore().commit(
            Project(
                project_id=PROJECT,
                name="Restart lifecycle",
                timeline=Timeline(
                    timeline_id="main",
                    duration_us=1_000_000,
                    tracks=[
                        Track(
                            track_id="main",
                            name="Video",
                            kind="video",
                            clips=[
                                Clip(
                                    clip_id="clip",
                                    media_ref=media,
                                    source_range=span,
                                    timeline_range=span,
                                )
                            ],
                        )
                    ],
                ),
                assets=[
                    AssetRecord(
                        asset_id="src",
                        media_kind="video",
                        content_sha256=source_digest,
                        duration_us=1_000_000,
                    )
                ],
            ),
            authorized_project_id=PROJECT,
            expected_parent_revision_id=None,
        )
        facts["revision_id"] = revision.revision_id

    transport = httpx.ASGITransport(app=app_module.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        async with app_module.app.router.lifespan_context(app_module.app):
            queue = app_module.get_creative_registry().queue
            bearer = {"Authorization": "Bearer " + os.environ["NEXUS_DASHBOARD_TOKEN"]}
            submit_url = f"/api/studio/projects/{PROJECT}/renders"

            # Phase A admits; phase B re-submits the identical signed body —
            # a durable idempotent replay that must land on the SAME job.
            response = await client.post(submit_url, content=body, headers=_signed(body))
            assert response.status_code == 202, response.text
            job_id = str(response.json()["job_id"])
            if phase == "a":
                for _ in range(2400):
                    status = (await queue.get_status(job_id)).value
                    if status in TERMINAL:
                        break
                    await asyncio.sleep(0.025)
                assert status == "completed", status

            # Durable Studio readback of the same job, in both processes.
            state = await client.get(
                f"/api/studio/projects/{PROJECT}/jobs/{job_id}/state", headers=bearer
            )
            assert state.status_code == 200, state.text
            state_payload = state.json()
            assert state_payload["job_id"] == job_id
            assert state_payload["project_id"] == PROJECT
            # The read port projects the canonical status through the legacy
            # spelling map (queue_job_read: completed -> "done").
            assert state_payload["execution"]["status"] == "done"

            if phase == "a":
                # F69: EXPLICIT authorized acceptance — the one durable CAS
                # decision of the lifecycle, performed over HTTP only after
                # the job completed and verified.  Completion itself never
                # accepts anything (F39): the durable result carries the
                # pinned revision, not an acceptance claim.
                accept_url = (
                    f"/api/studio/projects/{PROJECT}/revisions/"
                    f"{revision.revision_id}/acceptance"
                )
                accept = await client.post(
                    accept_url,
                    json={"job_id": job_id, "expected_prev_revision_id": None},
                    headers=bearer,
                )
                assert accept.status_code == 200, accept.text
                acceptance = accept.json()["acceptance"]
                assert acceptance["project_id"] == PROJECT
                assert acceptance["revision_id"] == revision.revision_id
                assert acceptance["job_id"] == job_id
                assert acceptance["decision"] == "ACCEPT"
                assert acceptance["cas_seq"] == 1
                assert isinstance(acceptance["actor_id"], str) and acceptance["actor_id"]
                facts["acceptance"] = acceptance

            if phase == "b":
                # F69 readback: the fresh interpreter reads the SAME
                # acceptance row over HTTP — AcceptedRevision durability is
                # proven by an independent process, not by process A's memory.
                accept_read = await client.get(
                    f"/api/studio/projects/{PROJECT}/acceptance", headers=bearer
                )
                assert accept_read.status_code == 200, accept_read.text
                acceptance_b = accept_read.json()["acceptance"]
                assert acceptance_b is not None, accept_read.text
                assert acceptance_b["project_id"] == PROJECT
                assert acceptance_b["job_id"] == job_id
                assert acceptance_b["decision"] == "ACCEPT"
                assert acceptance_b["cas_seq"] == 1
                assert isinstance(acceptance_b["revision_id"], str)
                assert acceptance_b["revision_id"]
                assert isinstance(acceptance_b["actor_id"], str) and acceptance_b["actor_id"]
                facts["acceptance_readback"] = acceptance_b

            result = await queue.get_result(job_id)
            # F39: completion never writes an acceptance claim into the
            # durable result — the accepted_revision_id field exists only in
            # the queue's outbox projection, as the envelope's lineage pin.
            assert "accepted_revision_id" not in result, sorted(result)
            identity = await queue.get_request_identity(job_id)
            binding_row = result["artifact_binding"]
            passport = await queue.get_artifact_passport(job_id)
            artifact_path = Path(str(result["artifact_path"]))
            measured = _digest(artifact_path)
            recorded = str(result["sha256"])
            if recorded.startswith("sha256:"):
                recorded = recorded[len("sha256:") :]
            # Both digest calculations over the published bytes must agree.
            assert measured == recorded

            if phase == "b":
                # Authorized download after the restart: the bytes on disk,
                # the sealed header, and the content hash must be identical.
                download = await client.get(
                    f"/api/studio/projects/{PROJECT}/jobs/{job_id}/artifact",
                    headers=bearer,
                )
                assert download.status_code == 200, download.text
                downloaded = download.content
                header_digest = download.headers["x-artifact-sha256"]
                if header_digest.startswith("sha256:"):
                    header_digest = header_digest[len("sha256:") :]
                computed = hashlib.sha256(downloaded).hexdigest()
                assert header_digest == computed == recorded
                assert int(download.headers["content-length"]) == len(downloaded)
                assert download.headers["content-type"] == "video/mp4"
                # The streamed bytes are the published bytes, not a re-encode.
                assert downloaded == artifact_path.read_bytes()
                facts["downloaded_sha256"] = computed
                facts["download_header_sha256"] = header_digest
                facts["downloaded_size_bytes"] = len(downloaded)

            # Production PassportBuilder over the durable journal: the
            # restarted process must reconstruct a VERIFIED causal account.
            from nexus_ai_agent.provenance.journal import CausalJournal
            from nexus_ai_agent.provenance.passport import (
                PassportBuilder,
                PassportStatus,
            )
            from nexus_ai_agent.provenance.paths import causal_journal_db_path

            journal = CausalJournal(causal_journal_db_path(queue.db_path))
            built = PassportBuilder(journal, queue).build(job_id)
            assert built.status is PassportStatus.VERIFIED, built.status
            record_count = int(built.content["predicate"]["chain"]["record_count_for_job"])
            assert record_count >= 4

            with sqlite3.connect(queue.db_path) as conn:
                job_rows = conn.execute(
                    "SELECT COUNT(*) FROM nexus_job_queue"
                ).fetchone()[0]
                outbox = [
                    row[0]
                    for row in conn.execute(
                        "SELECT event_type FROM provenance_outbox ORDER BY rowid"
                    )
                ]
            main_db = os.environ["NEXUS_DB_PATH"]
            with sqlite3.connect(main_db) as conn:
                version_rows = conn.execute("SELECT version_id FROM assetversion").fetchall()
                head = conn.execute(
                    "SELECT revision_id FROM projectrevisionhead WHERE project_id=?",
                    (PROJECT,),
                ).fetchone()

            facts.update(
                {
                    "job_id": job_id,
                    "state": (await queue.get_status(job_id)).value,
                    "request_id": identity["request_id"],
                    "request_fingerprint": identity["request_fingerprint"],
                    "transaction_id": identity["transaction_id"],
                    "attempt_id": result["attempt_id"],
                    "attempt_epoch": int(result["attempt_epoch"]),
                    "asset_version_id": binding_row["artifact_version_id"],
                    "passport_id": passport["passport_id"],
                    "verification_proof_digest": binding_row["verification_proof_digest"],
                    "artifact_sha256": recorded,
                    "artifact_file_sha256": measured,
                    "artifact_size_bytes": artifact_path.stat().st_size,
                    "result_size_bytes": int(result["size_bytes"]),
                    "job_row_count": int(job_rows),
                    "asset_version_count": len(version_rows),
                    "asset_version_ids": sorted(row[0] for row in version_rows),
                    # The confirm phase's top-level result mutations are lost
                    # to the queue's shallow copy; the nested binding is the
                    # durable carrier (same rule as verification_proof_digest).
                    "input_asset_version_ids": sorted(
                        str(value)
                        for value in (
                            binding_row.get("input_asset_version_ids")
                            or result.get("input_asset_version_ids")
                            or []
                        )
                    ),
                    "head_revision_id": head[0] if head else None,
                    "outbox_events": outbox,
                    "passport_status": "VERIFIED",
                    "passport_record_count": record_count,
                    "database_identity": _identity(main_db),
                    "storage_identity": _identity(str(queue.db_path) + ".artifacts"),
                    "artifact_file_identity": _identity(str(artifact_path)),
                }
            )

    facts_path.write_text(json.dumps(facts, indent=2, sort_keys=True))


if __name__ == "__main__":
    asyncio.run(main())
'''


def test_two_process_restart_preserves_the_full_durable_lifecycle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Two independent OS processes over one durable lifecycle (Wave 11).

    Process A is the production composition root end to end — startup schema,
    canonical directory identity, one immutable revision, lifespan, signed
    admission, real Worker, canonical CommandBus, real FFmpeg, independent
    verifier — and writes its facts before exiting.  Process B is a separate
    Python interpreter on the SAME database and the SAME storage: it replays
    the identical signed body (one job, never two), reads the durable state
    back, downloads the artifact byte-identically, and reconstructs the
    production PassportBuilder account, which must be VERIFIED over the
    journal process A wrote.

    The parent asserts the exact Wave 11 evidence manifest — distinct pids,
    cross-process identity equality, both digest calculations agreeing, an
    unchanged revision/AssetVersion, exactly one job — and re-reads the
    durable files itself so the harness's assertions are not the only
    witness.  A silent swap of the database or storage to a temp/in-memory
    copy fails the identity checks.
    """
    repo_root = Path(__file__).resolve().parents[2]

    for key, value in {
        "NEXUS_DB_PATH": str(tmp_path / "app.sqlite"),
        "NEXUS_STUDIO_PROJECT_IDS": RESTART_PROJECT,
        "NEXUS_STUDIO_REQUIRE_PRINCIPAL": "0",
        "NEXUS_API_HMAC_KEY": RESTART_HMAC,
        "NEXUS_DASHBOARD_TOKEN": RESTART_DASH,
        "NEXUS_STUDIO_WORKSPACE": str(tmp_path / "studio-workspace"),
        "NEXUS_STUDIO_SIGNING_KEY": "wave11-restart-signing-key-" + "0" * 42,
        "CREATIVE_TEMP_DIR": str(tmp_path),
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("NEXUS_STUDIO_PRINCIPAL_ID", raising=False)
    monkeypatch.delenv("NEXUS_STUDIO_CHANNEL_BINDING_ID", raising=False)
    monkeypatch.delenv("NEXUS_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)

    # Real media, staged once by the parent; both processes run on these bytes.
    from nexus_ai_agent.creative.slideshow.ffmpeg import resolve_ffmpeg_bin

    workspace = tmp_path / "creative_fixture"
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
        timeout=60,
    )
    source_digest = hashlib.sha256(source.read_bytes()).hexdigest()
    body = json.dumps(
        {
            "operation": "trim",
            "in_point_us": 0,
            "out_point_us": 500_000,
            "media_duration_us": 1_000_000,
            "workspace_dir": str(workspace),
            "input_path": str(source),
            "input_sha256": source_digest,
            "idempotency_key": "restart-lifecycle-k1",
        }
    ).encode()
    body_path = tmp_path / "submit_body.json"
    body_path.write_bytes(body)
    harness_path = tmp_path / "restart_harness.py"
    harness_path.write_text(_RESTART_HARNESS)

    def run_phase(phase: str, facts_path: Path) -> subprocess.CompletedProcess[str]:
        process = subprocess.run(
            [
                sys.executable,
                str(harness_path),
                phase,
                str(facts_path),
                str(body_path),
            ],
            cwd=str(tmp_path),
            env=dict(os.environ),
            capture_output=True,
            text=True,
            timeout=240,
        )
        if process.returncode != 0:
            pytest.fail(
                f"restart phase {phase} exited {process.returncode}\n"
                f"--- stdout ---\n{process.stdout}\n--- stderr ---\n{process.stderr}"
            )
        return process

    proc_a = run_phase("a", tmp_path / "facts_a.json")
    proc_b = run_phase("b", tmp_path / "facts_b.json")
    facts_a = json.loads((tmp_path / "facts_a.json").read_text())
    facts_b = json.loads((tmp_path / "facts_b.json").read_text())

    def git(*args: str) -> str:
        completed = subprocess.run(
            ["git", *args],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=True,
        )
        return completed.stdout.strip()

    def resolve_main_sha() -> str:
        for args in (("rev-parse", "origin/main"), ("rev-parse", "main")):
            try:
                return git(*args)
            except subprocess.CalledProcessError:
                continue
        # A shallow pull_request checkout has no origin/main ref, but HEAD is
        # the synthetic merge commit: its first parent is the base tip.
        parents = git("log", "-1", "--format=%P", "HEAD").split()
        if len(parents) >= 2:
            return parents[0]
        return "unavailable"

    def is_sha(value: str) -> bool:
        return len(value) == 40 and all(char in "0123456789abcdef" for char in value)

    tested_sha = git("rev-parse", "HEAD")
    main_sha = resolve_main_sha()
    assert is_sha(tested_sha)
    assert main_sha == "unavailable" or is_sha(main_sha)

    # Two genuinely independent processes, both distinct from the parent.
    assert isinstance(facts_a["pid"], int) and isinstance(facts_b["pid"], int)
    assert facts_a["pid"] != facts_b["pid"]
    assert facts_a["pid"] != os.getpid()
    assert facts_b["pid"] != os.getpid()

    # One job, one revision, the OUTPUT AssetVersion and the admitted INPUT
    # AssetVersion — identical durable identity across the two processes
    # (process B's head read proves the revision did not move underneath the
    # restart).
    assert facts_a["job_id"] == facts_b["job_id"]
    assert facts_a["revision_id"] == facts_b["head_revision_id"]
    for key in (
        "request_id",
        "request_fingerprint",
        "transaction_id",
        "attempt_id",
        "attempt_epoch",
        "asset_version_id",
        "passport_id",
        "verification_proof_digest",
        "artifact_sha256",
        "artifact_size_bytes",
        "database_identity",
        "storage_identity",
        "artifact_file_identity",
    ):
        assert facts_a[key] == facts_b[key], key

    # The database and storage identities name real files, never a temp or
    # in-memory substitute — a silent swap cannot satisfy cross-process
    # path+inode equality.
    assert "app.sqlite" in str(facts_a["database_identity"])
    assert ":memory:" not in str(facts_a["database_identity"])
    assert str(facts_a["database_identity"]).endswith("|0") is False

    # Both digest calculations agree: process A measured the published bytes,
    # process B re-measured the download (header and content) after restart.
    assert facts_a["artifact_sha256"] == facts_a["artifact_file_sha256"]
    assert facts_b["downloaded_sha256"] == facts_b["download_header_sha256"]
    assert facts_a["artifact_sha256"] == facts_b["downloaded_sha256"]
    assert facts_b["downloaded_size_bytes"] == facts_a["artifact_size_bytes"]
    assert facts_a["result_size_bytes"] == facts_a["artifact_size_bytes"]

    # The restarted PassportBuilder reconstruction verifies over the journal
    # process A wrote, in both processes.
    assert facts_a["passport_status"] == "VERIFIED"
    assert facts_b["passport_status"] == "VERIFIED"
    assert facts_a["passport_record_count"] >= 4
    assert facts_b["passport_record_count"] >= 4

    # F69: the explicit acceptance (AcceptedRevision CAS) written by process
    # A over HTTP is read back byte-for-field by process B after its own
    # startup, and the parent re-reads the SAME row from SQLite itself.
    acceptance_a = facts_a.get("acceptance")
    acceptance_b = facts_b.get("acceptance_readback")
    assert isinstance(acceptance_a, dict), acceptance_a
    assert isinstance(acceptance_b, dict), acceptance_b
    for field in (
        "project_id",
        "revision_id",
        "job_id",
        "asset_version_id",
        "actor_id",
        "decision",
        "cas_seq",
        "accepted_at",
    ):
        assert acceptance_a[field] == acceptance_b[field], field
    assert acceptance_a["decision"] == "ACCEPT"
    assert acceptance_a["cas_seq"] == 1
    assert acceptance_a["revision_id"] == facts_a["revision_id"]
    assert acceptance_a["job_id"] == facts_a["job_id"]

    # No duplicate job or AssetVersion; the outbox chain is the same
    # canonical set in both processes.  Exactly two versions exist: the
    # OUTPUT artifact and the INPUT source admitted with the submission
    # (Wave 12 input lineage), identical in both processes.
    assert facts_a["job_row_count"] == 1
    assert facts_b["job_row_count"] == 1
    assert facts_a["asset_version_count"] == 2
    assert facts_b["asset_version_count"] == 2
    assert facts_a["asset_version_ids"] == facts_b["asset_version_ids"]
    input_ids = facts_a["input_asset_version_ids"]
    assert len(input_ids) == 1, input_ids
    assert input_ids == facts_b["input_asset_version_ids"]
    assert input_ids[0] in facts_a["asset_version_ids"]
    assert input_ids[0] != facts_a["asset_version_id"]
    assert facts_a["outbox_events"] == facts_b["outbox_events"]
    for event in ("ATTEMPT_RESERVED", "ATTEMPT_VERIFIED", "JOB_COMPLETED"):
        assert event in facts_a["outbox_events"]

    # The parent re-reads the durable files itself — an independent witness
    # for the exact-one-row claims.
    queue_db = str(tmp_path / "app.sqlite") + ".jobs.sqlite3"
    with sqlite3.connect(queue_db) as conn:
        job_ids = [row[0] for row in conn.execute("SELECT id FROM nexus_job_queue")]
    with sqlite3.connect(str(tmp_path / "app.sqlite")) as conn:
        version_ids = [row[0] for row in conn.execute("SELECT version_id FROM assetversion")]
        head = conn.execute(
            "SELECT revision_id FROM projectrevisionhead WHERE project_id=?",
            (facts_a["project_id"],),
        ).fetchone()
        acceptance_rows = conn.execute(
            "SELECT project_id, revision_id, job_id, actor_id, decision, cas_seq"
            " FROM project_accepted_revisions"
        ).fetchall()
    assert job_ids == [facts_a["job_id"]]
    assert sorted(version_ids) == sorted(
        [facts_a["asset_version_id"], *facts_a["input_asset_version_ids"]]
    )
    assert head is not None and head[0] == facts_a["revision_id"]
    # Exactly one durable acceptance row, matching both processes' HTTP reads.
    assert acceptance_rows == [
        (
            acceptance_a["project_id"],
            acceptance_a["revision_id"],
            acceptance_a["job_id"],
            acceptance_a["actor_id"],
            "ACCEPT",
            1,
        )
    ], acceptance_rows

    # The exact Wave 11 evidence manifest, field for field.
    manifest: dict[str, object] = {
        "process_a_pid": facts_a["pid"],
        "process_b_pid": facts_b["pid"],
        "main_sha": main_sha,
        "tested_sha": tested_sha,
        "project_id": facts_a["project_id"],
        "revision_id": facts_a["revision_id"],
        "job_id": facts_a["job_id"],
        "request_id": facts_a["request_id"],
        "request_fingerprint": facts_a["request_fingerprint"],
        "transaction_id": facts_a["transaction_id"],
        "attempt_id": facts_a["attempt_id"],
        "attempt_epoch": facts_a["attempt_epoch"],
        "asset_version_id": facts_a["asset_version_id"],
        "input_asset_version_id": facts_a["input_asset_version_ids"][0],
        "passport_id": facts_a["passport_id"],
        "verification_proof_digest": facts_a["verification_proof_digest"],
        "artifact_sha256": facts_a["artifact_sha256"],
        "downloaded_sha256": facts_b["downloaded_sha256"],
        "artifact_size_bytes": facts_a["artifact_size_bytes"],
        "storage_identity": facts_a["storage_identity"],
        "database_identity": facts_a["database_identity"],
        "acceptance_revision_id": acceptance_a["revision_id"],
        "acceptance_actor_id": acceptance_a["actor_id"],
        "process_a_exit_code": proc_a.returncode,
        "process_b_exit_code": proc_b.returncode,
    }
    assert set(manifest) == {
        "process_a_pid",
        "process_b_pid",
        "main_sha",
        "tested_sha",
        "project_id",
        "revision_id",
        "job_id",
        "request_id",
        "request_fingerprint",
        "transaction_id",
        "attempt_id",
        "attempt_epoch",
        "asset_version_id",
        "input_asset_version_id",
        "passport_id",
        "verification_proof_digest",
        "artifact_sha256",
        "downloaded_sha256",
        "artifact_size_bytes",
        "storage_identity",
        "database_identity",
        "acceptance_revision_id",
        "acceptance_actor_id",
        "process_a_exit_code",
        "process_b_exit_code",
    }
    for key, value in manifest.items():
        if key in {"process_a_exit_code", "process_b_exit_code"}:
            assert value == 0, key
        elif key in {"process_a_pid", "process_b_pid", "attempt_epoch"}:
            assert isinstance(value, int) and value >= 1, key
        elif key == "artifact_size_bytes":
            assert isinstance(value, int) and value > 0, key
        else:
            assert isinstance(value, str) and value, key

    manifest_path = tmp_path / "restart_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    assert json.loads(manifest_path.read_text()) == manifest
    print(json.dumps(manifest, indent=2, sort_keys=True))


# --------------------------------------------------------------------------- #
# Wave 12 — criterion 4: the revision-bound envelope over a real admission
# --------------------------------------------------------------------------- #
ENVELOPE_PROJECT = "proj-envelope"
ENVELOPE_HMAC = "closeout-envelope-hmac-key-0123456789abcdef"
ENVELOPE_DASH = "closeout-envelope-dashboard-token"
ENVELOPE_KEY_ID = "wave12-key"


async def test_revision_bound_passport_envelope_seals_and_verifies_from_durable_facts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Criterion 4 completion: the envelope is reconstructed from durable facts.

    A real signed admission (production composition root, real Worker, real
    FFmpeg, independent verifier) registers the admitted INPUT AssetVersion
    from the measured source bytes against the pinned revision's declared
    asset, declares its id in the durable payload, and the queue-side outbox
    materializes the matching graph asset node and ``ARTIFACT_DERIVED_FROM``
    edge.  From those durable records alone the production ``PassportBuilder``
    binding and the existing ``StaticKeyRing`` seal a
    ``RevisionBoundPassportEnvelope`` whose graph verification passes — and
    every tampered facet (unsigned, forged HMAC, wrong key, swapped artifact
    digest, invented input id, altered base revision) is a typed
    ``PassportRevisionLinkError`` against an unchanged graph.
    """
    import base64
    from dataclasses import replace

    from nexus_ai_agent.api import app as app_module
    from nexus_ai_agent.creative.studio.models import (
        AssetRecord,
        Clip,
        MediaRef,
        TimeRangeUS,
        Track,
    )
    from nexus_ai_agent.nagar.ibpc.approval_mac import StaticKeyRing
    from nexus_ai_agent.provenance.graph import CreativeGraph, edge_identity, node_identity
    from nexus_ai_agent.provenance.journal import CausalJournal
    from nexus_ai_agent.provenance.passport import PassportBuilder, PassportStatus
    from nexus_ai_agent.provenance.paths import causal_journal_db_path, creative_graph_db_path
    from nexus_ai_agent.provenance.reconcile import reconcile_queue_provenance
    from nexus_ai_agent.provenance.stage2b_closure import (
        PassportRevisionLinkError,
        RevisionBoundPassportEnvelope,
        RevisionPassportLinker,
    )

    # The existing keyring, configured the way production reads it.
    key_material = base64.b64encode(b"W" * 32).decode()
    for key, value in {
        "NEXUS_DB_PATH": str(tmp_path / "app.sqlite"),
        "NEXUS_STUDIO_PROJECT_IDS": ENVELOPE_PROJECT,
        "NEXUS_STUDIO_REQUIRE_PRINCIPAL": "0",
        "NEXUS_API_HMAC_KEY": ENVELOPE_HMAC,
        "NEXUS_DASHBOARD_TOKEN": ENVELOPE_DASH,
        "NEXUS_STUDIO_WORKSPACE": str(tmp_path / "studio-workspace"),
        "NEXUS_STUDIO_SIGNING_KEY": "wave12-envelope-signing-key-" + "0" * 38,
        "CREATIVE_TEMP_DIR": str(tmp_path),
        "NEXUS_IBPC_APPROVAL_KEY_RING": json.dumps({ENVELOPE_KEY_ID: key_material}),
        "NEXUS_IBPC_APPROVAL_ACTIVE_KEY_ID": ENVELOPE_KEY_ID,
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("NEXUS_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    settings_module.get_settings.cache_clear()
    try:
        await asyncio.to_thread(ensure_startup_schema)

        # Canonical principal identity from the SQL directory, as production.
        from nexus_ai_agent.adapters.sql_application_directory import (
            SQLApplicationDirectory,
            channel_binding_id,
        )
        from nexus_ai_agent.application.principal import ChannelBinding

        directory = SQLApplicationDirectory()
        binding = ChannelBinding("cli", "envelope-owner")
        principal = directory.resolve_or_create(binding)
        directory.ensure_project(ENVELOPE_PROJECT, principal)
        monkeypatch.setenv("NEXUS_STUDIO_PRINCIPAL_ID", str(principal))
        monkeypatch.setenv("NEXUS_STUDIO_CHANNEL_BINDING_ID", channel_binding_id(binding))
        settings_module.get_settings.cache_clear()

        # Real media bytes and a revision that DECLARES them (three-way
        # registration: measured file == admitted digest == revision asset).
        from nexus_ai_agent.creative.slideshow.ffmpeg import resolve_ffmpeg_bin

        workspace = tmp_path / "creative_envelope"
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
            timeout=60,
        )
        source_digest = hashlib.sha256(source.read_bytes()).hexdigest()
        span = TimeRangeUS(start_us=0, end_us=1_000_000)
        media = MediaRef(
            asset_id="src",
            media_kind="video",
            content_sha256=source_digest,
            duration_us=1_000_000,
        )
        await SqlProjectRevisionStore().commit(
            Project(
                project_id=ENVELOPE_PROJECT,
                name="Envelope lifecycle",
                timeline=Timeline(
                    timeline_id="main",
                    duration_us=1_000_000,
                    tracks=[
                        Track(
                            track_id="main",
                            name="Video",
                            kind="video",
                            clips=[
                                Clip(
                                    clip_id="clip",
                                    media_ref=media,
                                    source_range=span,
                                    timeline_range=span,
                                )
                            ],
                        )
                    ],
                ),
                assets=[
                    AssetRecord(
                        asset_id="src",
                        media_kind="video",
                        content_sha256=source_digest,
                        duration_us=1_000_000,
                    )
                ],
            ),
            authorized_project_id=ENVELOPE_PROJECT,
            expected_parent_revision_id=None,
        )

        # One signed admission through the production composition root; the
        # lifespan owns the real queue, handlers and artifact publication.
        def signed(payload: bytes) -> dict[str, str]:
            stamp = str(int(time.time()))
            sig = hmac.new(
                ENVELOPE_HMAC.encode(), f"{stamp}:".encode() + payload, hashlib.sha256
            ).hexdigest()
            return {
                "Authorization": f"Bearer {ENVELOPE_DASH}",
                "Content-Type": "application/json",
                "X-NEXUS-Timestamp": stamp,
                "X-NEXUS-Signature": sig,
            }

        body = json.dumps(
            {
                "operation": "trim",
                "in_point_us": 0,
                "out_point_us": 500_000,
                "media_duration_us": 1_000_000,
                "workspace_dir": str(workspace),
                "input_path": str(source),
                "idempotency_key": "envelope-k1",
            }
        ).encode()
        transport = httpx.ASGITransport(app=app_module.app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            async with app_module.app.router.lifespan_context(app_module.app):
                queue = app_module.get_creative_registry().queue
                response = await client.post(
                    f"/api/studio/projects/{ENVELOPE_PROJECT}/renders",
                    content=body,
                    headers=signed(body),
                )
                assert response.status_code == 202, response.text
                job_id = str(response.json()["job_id"])
                terminal = {"completed", "failed_terminal", "failed_retryable"}
                for _ in range(2400):
                    status = (await queue.get_status(job_id)).value
                    if status in terminal:
                        break
                    await asyncio.sleep(0.025)
                assert status == "completed", status

                facts = await queue.get_job_facts_async(job_id)
                result = await queue.get_result(job_id)
                binding_row = result["artifact_binding"]

                # A. The DURABLE payload declares exactly the registered input.
                with sqlite3.connect(queue.db_path) as conn:
                    stored_payload = json.loads(
                        str(
                            conn.execute(
                                "SELECT payload_json FROM nexus_job_queue WHERE id = ?",
                                (job_id,),
                            ).fetchone()[0]
                        )
                    )
                input_ids = [
                    str(value) for value in (stored_payload.get("input_asset_version_ids") or [])
                ]
                assert len(input_ids) == 1, input_ids
                input_id = input_ids[0]
                assert input_id.startswith("source_version_"), input_id

                # B. The input rows and blob are durable and measured.
                main_db = os.environ["NEXUS_DB_PATH"]
                with sqlite3.connect(main_db) as conn:
                    input_row = conn.execute(
                        "SELECT content_sha256, size_bytes, blob_key "
                        "FROM assetversion WHERE version_id = ?",
                        (input_id,),
                    ).fetchone()
                    link_count = conn.execute(
                        "SELECT COUNT(*) FROM projectassetlink WHERE version_id = ?",
                        (input_id,),
                    ).fetchone()[0]
                assert input_row is not None, input_id
                assert input_row[0] == source_digest
                assert int(input_row[1]) == source.stat().st_size
                assert int(link_count) == 1
                blob_path = (
                    Path(str(queue.db_path) + ".artifacts") / "asset-library" / str(input_row[2])
                )
                assert blob_path.is_file(), blob_path
                assert hashlib.sha256(blob_path.read_bytes()).hexdigest() == source_digest

                # C. Reconcile the queue outbox into the durable graph — the
                # production bridge and its sidecar-convention graph path: the
                # ARTIFACT node, the input asset node, and the derivation edge.
                # Since R1 the composition root drains its own outbox
                # automatically (completion hook + lifespan startup), so this
                # manual bridge call may legitimately find everything already
                # applied — what must never happen is unapplied or failed
                # evidence, and the graph facts below are drain-agnostic.
                report = reconcile_queue_provenance(queue.db_path)
                assert report.failed == 0, report
                # R1's automatic drain (completion hook) may be running
                # concurrently with this manual bridge call, so the counters
                # can split between applied/already_applied. The durable
                # invariant is drain-agnostic: zero PENDING evidence remains.
                with sqlite3.connect(queue.db_path) as conn:
                    pending_left = conn.execute(
                        "SELECT COUNT(*) FROM provenance_outbox WHERE status = 'PENDING'"
                    ).fetchone()[0]
                assert int(pending_left) == 0, report
                graph_path = creative_graph_db_path(queue.db_path)
                graph = CreativeGraph(graph_path)
                # Top-level confirm mutations are lost to the queue's shallow
                # copy; the nested binding is the durable carrier.
                artifact_node_id = str(binding_row["provenance_node_id"])
                asset_node_id = node_identity(
                    "ARTIFACT",
                    {"project_id": ENVELOPE_PROJECT, "asset_version_id": input_id},
                )
                assert graph.get_node(artifact_node_id) is not None
                assert graph.get_node(asset_node_id) is not None
                assert (
                    graph.get_edge(
                        edge_identity("ARTIFACT_DERIVED_FROM", asset_node_id, artifact_node_id)
                    )
                    is not None
                )
                ancestor_ids = {
                    str(row["node"]["node_id"])
                    for row in graph.ancestors(artifact_node_id, max_depth=8)
                }
                assert asset_node_id in ancestor_ids

                # D. The production PassportBuilder and its durable binding.
                journal = CausalJournal(causal_journal_db_path(queue.db_path))
                built = PassportBuilder(journal, queue).build(job_id)
                assert built.status is PassportStatus.VERIFIED, built.status
                # mypy: private static reader is the single binding authority.
                lineage = PassportBuilder._lineage_binding(facts)  # noqa: SLF001
                assert lineage["input_asset_version_ids"] == [input_id]
                assert lineage["provenance_node_id"] == artifact_node_id

                # E. The envelope, built ONLY from durable facts, sealed with
                # the existing keyring, and verified against the durable graph.
                envelope = RevisionBoundPassportEnvelope(
                    project_id=str(lineage["project_id"]),
                    base_revision_id=str(lineage["base_revision_id"]),
                    accepted_revision_id=str(lineage["accepted_revision_id"]),
                    input_asset_version_ids=tuple(sorted(set(lineage["input_asset_version_ids"]))),
                    job_id=str(lineage["job_id"]),
                    attempt_id=str(lineage["attempt_id"]),
                    attempt_epoch=int(lineage["attempt_epoch"]),
                    verification_proof_digest=str(lineage["verification_proof_digest"]),
                    provenance_node_id=str(lineage["provenance_node_id"]),
                    artifact_sha256=str(binding_row["artifact_id"]),
                    artifact_size_bytes=int(binding_row["size_bytes"]),
                    key_id="",
                )
                key_ring = StaticKeyRing.from_environment()
                linker = RevisionPassportLinker()
                sealed = linker.seal_revision_passport(envelope, key_ring)
                assert sealed.signed is True
                assert sealed.key_id == ENVELOPE_KEY_ID
                assert sealed.issued_at_ns > 0
                assert (
                    linker.verify_passport_revision_link(
                        sealed, key_ring=key_ring, durable_graph=CreativeGraph(graph_path)
                    )
                    is True
                )

                # F. Every tampered facet is a typed refusal; the graph is
                # never mutated by verification.
                with pytest.raises(PassportRevisionLinkError, match="unsigned"):
                    linker.verify_passport_revision_link(
                        envelope, key_ring=key_ring, durable_graph=CreativeGraph(graph_path)
                    )

                forged = sealed.hmac_signature[:-1] + (
                    "0" if sealed.hmac_signature[-1] != "0" else "1"
                )
                with pytest.raises(PassportRevisionLinkError, match="HMAC signature"):
                    linker.verify_passport_revision_link(
                        replace(sealed, hmac_signature=forged),
                        key_ring=key_ring,
                        durable_graph=CreativeGraph(graph_path),
                    )

                foreign_ring = StaticKeyRing({"other": b"z" * 32}, active_key_id="other")
                with pytest.raises(PassportRevisionLinkError, match="unknown passport key id"):
                    linker.verify_passport_revision_link(
                        sealed, key_ring=foreign_ring, durable_graph=CreativeGraph(graph_path)
                    )

                swapped = linker.seal_revision_passport(
                    replace(envelope, artifact_sha256="0" * 64), key_ring
                )
                with pytest.raises(PassportRevisionLinkError, match="artifact_sha256"):
                    linker.verify_passport_revision_link(
                        swapped, key_ring=key_ring, durable_graph=CreativeGraph(graph_path)
                    )

                invented = linker.seal_revision_passport(
                    replace(
                        envelope,
                        input_asset_version_ids=("source_version_" + "0" * 64,),
                    ),
                    key_ring,
                )
                with pytest.raises(PassportRevisionLinkError, match="is not an input of"):
                    linker.verify_passport_revision_link(
                        invented, key_ring=key_ring, durable_graph=CreativeGraph(graph_path)
                    )

                altered = linker.seal_revision_passport(
                    replace(envelope, base_revision_id="sha256:" + "e" * 64), key_ring
                )
                with pytest.raises(PassportRevisionLinkError, match="base_revision_id"):
                    linker.verify_passport_revision_link(
                        altered, key_ring=key_ring, durable_graph=CreativeGraph(graph_path)
                    )

                # F2. W12-R4 remaining negative bindings: wrong winning
                # attempt / epoch / job, foreign project scope, absent
                # provenance node, divergent verification proof, invalid
                # envelope shape, and unavailable durable facts — each a
                # typed refusal against the unchanged graph.
                with pytest.raises(PassportRevisionLinkError, match="attempt_id"):
                    linker.verify_passport_revision_link(
                        linker.seal_revision_passport(
                            replace(envelope, attempt_id="att-not-the-winner"), key_ring
                        ),
                        key_ring=key_ring,
                        durable_graph=CreativeGraph(graph_path),
                    )
                with pytest.raises(PassportRevisionLinkError, match="attempt_epoch"):
                    linker.verify_passport_revision_link(
                        linker.seal_revision_passport(
                            replace(envelope, attempt_epoch=int(envelope.attempt_epoch) + 1),
                            key_ring,
                        ),
                        key_ring=key_ring,
                        durable_graph=CreativeGraph(graph_path),
                    )
                with pytest.raises(PassportRevisionLinkError, match="job_id"):
                    linker.verify_passport_revision_link(
                        linker.seal_revision_passport(
                            replace(envelope, job_id="job-not-the-durable-one"), key_ring
                        ),
                        key_ring=key_ring,
                        durable_graph=CreativeGraph(graph_path),
                    )
                with pytest.raises(PassportRevisionLinkError, match="is not an input of"):
                    linker.verify_passport_revision_link(
                        linker.seal_revision_passport(
                            replace(envelope, project_id="proj-foreign-scope"), key_ring
                        ),
                        key_ring=key_ring,
                        durable_graph=CreativeGraph(graph_path),
                    )
                with pytest.raises(PassportRevisionLinkError, match="not in the durable graph"):
                    linker.verify_passport_revision_link(
                        linker.seal_revision_passport(
                            replace(envelope, provenance_node_id="node-absent-from-graph"),
                            key_ring,
                        ),
                        key_ring=key_ring,
                        durable_graph=CreativeGraph(graph_path),
                    )
                with pytest.raises(PassportRevisionLinkError, match="verification_proof_digest"):
                    linker.verify_passport_revision_link(
                        linker.seal_revision_passport(
                            replace(
                                envelope,
                                verification_proof_digest="sha256:" + "f" * 64,
                            ),
                            key_ring,
                        ),
                        key_ring=key_ring,
                        durable_graph=CreativeGraph(graph_path),
                    )
                with pytest.raises(PassportRevisionLinkError, match="job_id must be"):
                    replace(envelope, job_id="")
                with pytest.raises(PassportRevisionLinkError, match="sorted"):
                    replace(
                        envelope,
                        input_asset_version_ids=tuple(reversed(envelope.input_asset_version_ids))
                        if len(envelope.input_asset_version_ids) > 1
                        else ("b", "a"),
                    )
                # Temporarily unavailable durable facts (graph store absent):
                # typed refusal, never a silent pass.
                with pytest.raises(PassportRevisionLinkError, match="not in the durable graph"):
                    linker.verify_passport_revision_link(
                        sealed,
                        key_ring=key_ring,
                        durable_graph=CreativeGraph(tmp_path / "absent-facts.sqlite3"),
                    )

                # F3. W12-R4 read-path reissue guard: verification, passport
                # rebuild from durable facts and lineage reads are pure —
                # NOT ONE additional seal may be produced (a read that
                # re-issued the authoritative envelope would show here).
                real_seal_for_reads = linker.seal_revision_passport
                seal_calls = {"count": 0}

                def counting_seal(env, ring):  # noqa: ANN001 - instrumentation
                    seal_calls["count"] += 1
                    return real_seal_for_reads(env, ring)

                linker.seal_revision_passport = counting_seal  # type: ignore[method-assign]
                try:
                    for _ in range(2):
                        assert (
                            linker.verify_passport_revision_link(
                                sealed,
                                key_ring=key_ring,
                                durable_graph=CreativeGraph(graph_path),
                            )
                            is True
                        )
                    rebuilt = PassportBuilder(journal, queue).build(job_id)
                    assert rebuilt.status is PassportStatus.VERIFIED, rebuilt.status
                    lineage_reads = PassportBuilder._lineage_binding(facts)  # noqa: SLF001
                    assert lineage_reads["attempt_id"] == envelope.attempt_id
                    assert graph.get_node(artifact_node_id) is not None
                finally:
                    del linker.seal_revision_passport
                assert seal_calls["count"] == 0, f"read paths must never re-seal: {seal_calls}"
                # The original seal still verifies after every read.
                assert (
                    linker.verify_passport_revision_link(
                        sealed, key_ring=key_ring, durable_graph=CreativeGraph(graph_path)
                    )
                    is True
                )

                # G. The graph survived every refusal untouched.
                assert graph.get_node(artifact_node_id) is not None
                assert graph.get_node(asset_node_id) is not None
                assert (
                    graph.get_edge(
                        edge_identity("ARTIFACT_DERIVED_FROM", asset_node_id, artifact_node_id)
                    )
                    is not None
                )
    finally:
        settings_module.get_settings.cache_clear()


# ---------------------------------------------------------------------------
# W12-R1 drain matrix (deterministic): overlapping drains, crash windows,
# multi-batch cross-process recovery, poison starvation, and dependent-tail
# holding. Synchronization is threading.Event / process join only — never
# sleep-based race control. All rows use the existing outbox schema.
# ---------------------------------------------------------------------------

_DRAIN_PROJECT = "proj-drain-matrix"


@pytest.fixture(autouse=True)
def _stable_pass_preference():
    """Pin legacy clean-first selection; alternation is proven separately."""
    from nexus_ai_agent.provenance.outbox import set_provenance_pass_preference

    set_provenance_pass_preference("clean_first")
    yield
    set_provenance_pass_preference(None)


def _enqueue_drain_event(
    store: object,
    *,
    job_id: str,
    event_type: str,
    created_at: str,
    payload: dict[str, object] | None = None,
    attempt_epoch: int = 0,
) -> None:
    from nexus_ai_agent.provenance.outbox import insert_outbox_event_tx

    with store._connection(write=True) as conn:  # noqa: SLF001 - test seam, same as suite
        insert_outbox_event_tx(
            conn,
            event_type=event_type,
            job_id=job_id,
            attempt_id=f"att-{job_id}",
            attempt_epoch=attempt_epoch,
            payload=payload
            if payload is not None
            else {"job_type": "creative_render", "project_id": _DRAIN_PROJECT},
            created_at=created_at,
        )


def _command_node_count(graph_path: Path, job_id: str) -> int:
    with sqlite3.connect(graph_path) as conn:
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM nexus_graph_node"
                " WHERE kind = 'COMMAND' AND identity_json LIKE ?",
                (f"%{job_id}%",),
            ).fetchone()[0]
        )


def test_overlapping_drains_project_the_same_event_exactly_once(tmp_path: Path) -> None:
    """(W12-R1 b) Two drains observe the same pending event: one projection.

    Deterministic interleaving: drain A takes its snapshot and waits, drain B
    completes a full reconcile, then A replays its stale snapshot. The ack is
    won by exactly one drainer (attempts stays 1) and the graph holds exactly
    one logical node — no duplicate publications.
    """
    import threading

    from nexus_ai_agent.provenance.graph import CreativeGraph
    from nexus_ai_agent.provenance.outbox import OutboxReconciler, ProvenanceOutboxStore
    from nexus_ai_agent.provenance.paths import creative_graph_db_path

    db_path = tmp_path / "q-overlap.sqlite3"
    job_id = "job-overlap"
    store_a = ProvenanceOutboxStore(db_path)
    _enqueue_drain_event(
        store_a,
        job_id=job_id,
        event_type="JOB_COMPLETED",
        created_at="2026-12-19T17:00:00.000001+00:00",
    )
    store_b = ProvenanceOutboxStore(db_path)
    graph_path = creative_graph_db_path(db_path)
    graph_a = CreativeGraph(graph_path)
    graph_b = CreativeGraph(graph_path)

    a_listed = threading.Event()
    b_done = threading.Event()
    results: dict[str, object] = {}

    def drain_a() -> None:
        snapshot = store_a.list_pending()
        results["snapshot_ids"] = [ev.outbox_id for ev in snapshot]
        a_listed.set()
        assert b_done.wait(30), "drain B never finished"
        ev = snapshot[0]
        payload = json.loads(ev.payload_json)
        # Replay the stale snapshot exactly as a racing second drainer would.
        OutboxReconciler(store_a, graph_a)._apply_event(ev, payload)  # noqa: SLF001
        results["a_marked_applied"] = store_a.mark_applied(ev.outbox_id)

    def drain_b() -> None:
        assert a_listed.wait(30), "drain A never listed"
        results["b_report"] = OutboxReconciler(store_b, graph_b).reconcile_pending()
        b_done.set()

    threads = [threading.Thread(target=drain_a), threading.Thread(target=drain_b)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
        assert not thread.is_alive(), "drain thread hung"

    report = results["b_report"]
    assert report.applied == 1 and report.failed == 0, report
    assert results["snapshot_ids"] and len(results["snapshot_ids"]) == 1
    assert results["a_marked_applied"] is False, "second ack must lose the CAS"
    with sqlite3.connect(db_path) as conn:
        row = conn.execute("SELECT status, attempts FROM provenance_outbox").fetchone()
    assert row == ("APPLIED", 1), f"double ack or lost ack: {row}"
    assert _command_node_count(graph_path, job_id) == 1
    with sqlite3.connect(graph_path) as conn:
        execution_count = conn.execute(
            "SELECT COUNT(*) FROM nexus_graph_node WHERE kind = 'EXECUTION'"
        ).fetchone()[0]
    assert int(execution_count) == 1, execution_count


def _execution_tier(graph_path: Path) -> str:
    with sqlite3.connect(graph_path) as conn:
        row = conn.execute(
            "SELECT epistemic_status FROM nexus_graph_node WHERE kind = 'EXECUTION'"
            " ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
    assert row is not None, "no EXECUTION node was projected"
    return str(row[0])


def test_stale_snapshot_replay_never_downgrades_a_committed_evidence_tier(
    tmp_path: Path,
) -> None:
    """(W12-R1 e) A stale replay must not fail on a concurrent higher-tier commit.

    The reconciler derives the EXECUTION tier from a read that precedes its own
    write by one transaction, so a second drain can commit ``MEASURED_EVIDENCE``
    in that window.  That race failed a whole reconcile in CI with
    ``EpistemicProofError: node EXECUTION:sha256:... cannot downgrade epistemic
    status from MEASURED_EVIDENCE to HYPOTHESIS``.  A replay over the stale
    (pre-commit) view must instead keep the durable tier and report no failure.
    """
    from nexus_ai_agent.provenance.graph import CreativeGraph
    from nexus_ai_agent.provenance.outbox import OutboxReconciler, ProvenanceOutboxStore
    from nexus_ai_agent.provenance.paths import creative_graph_db_path

    db_path = tmp_path / "q-stale-tier.sqlite3"
    job_id = "job-stale-tier"
    store = ProvenanceOutboxStore(db_path)
    _enqueue_drain_event(
        store,
        job_id=job_id,
        event_type="JOB_STARTED",
        created_at="2026-12-19T18:00:00.000001+00:00",
    )
    _enqueue_drain_event(
        store,
        job_id=job_id,
        event_type="JOB_COMPLETED",
        created_at="2026-12-19T18:00:00.000002+00:00",
        payload={
            "job_type": "creative_render",
            "project_id": _DRAIN_PROJECT,
            "evidence_digest": "sha256:" + "a" * 64,
        },
    )
    graph_path = creative_graph_db_path(db_path)
    graph = CreativeGraph(graph_path)
    reconciler = OutboxReconciler(store, graph)

    # The draining snapshot names the weaker event before the tier commits.
    pending = store.list_pending()
    weaker = next(event for event in pending if event.event_type == "JOB_STARTED")

    first = reconciler.reconcile_pending()
    assert first.failed == 0, first
    assert _execution_tier(graph_path) == "MEASURED_EVIDENCE"

    real_get_node = graph.get_node

    def stale_get_node(node_id: str) -> object | None:
        node = real_get_node(node_id)
        if node is not None and str(getattr(node, "kind", "")) == "EXECUTION":
            return None  # a snapshot taken before the tier committed holds no row
        return node

    graph.get_node = stale_get_node  # type: ignore[method-assign]
    try:
        reconciler._apply_event(weaker, json.loads(weaker.payload_json))  # noqa: SLF001
    finally:
        graph.get_node = real_get_node  # type: ignore[method-assign]

    assert _execution_tier(graph_path) == "MEASURED_EVIDENCE", "durable tier was weakened"
    assert reconciler.reconcile_pending().failed == 0, "the drain is no longer idempotent"


def test_crash_between_graph_commit_and_outbox_ack_recovers_idempotently(
    tmp_path: Path,
) -> None:
    """(W12-R1 d) Graph committed, ack lost to a crash → fresh recovery.

    Process A applies the event to the graph and dies before mark_applied.
    Fresh instances over the same files (process-B semantics) re-drain: the
    row ends APPLIED and the logical node exists exactly once.
    """
    from nexus_ai_agent.provenance.graph import CreativeGraph
    from nexus_ai_agent.provenance.outbox import OutboxReconciler, ProvenanceOutboxStore
    from nexus_ai_agent.provenance.paths import creative_graph_db_path

    db_path = tmp_path / "q-crash-ack.sqlite3"
    job_id = "job-crash-ack"
    store = ProvenanceOutboxStore(db_path)
    _enqueue_drain_event(
        store,
        job_id=job_id,
        event_type="JOB_COMPLETED",
        created_at="2026-12-19T17:10:00.000001+00:00",
    )
    graph_path = creative_graph_db_path(db_path)

    # Process A: graph commit happens, then the process dies pre-ack.
    snapshot = store.list_pending()
    assert len(snapshot) == 1
    OutboxReconciler(store, CreativeGraph(graph_path))._apply_event(  # noqa: SLF001
        snapshot[0], json.loads(snapshot[0].payload_json)
    )
    with sqlite3.connect(db_path) as conn:
        status_before = conn.execute("SELECT status FROM provenance_outbox").fetchone()[0]
    assert status_before == "PENDING", "crash window must leave the ack unfinished"

    # Process B: fresh interpreter-equivalent instances over the same disk.
    store_b = ProvenanceOutboxStore(db_path)
    graph_b = CreativeGraph(graph_path)
    report = OutboxReconciler(store_b, graph_b).reconcile_pending()
    assert report.failed == 0, report
    assert report.applied + report.already_applied == 1, report
    assert store_b.list_pending() == []
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT status FROM provenance_outbox").fetchone()[0] == "APPLIED"
    assert _command_node_count(graph_path, job_id) == 1


def test_multi_batch_backlog_recovers_from_disk_in_a_fresh_process(tmp_path: Path) -> None:
    """(W12-R1 e) >100 backlog: process A drains one batch and exits;
    a real fresh process B finishes the rest from disk with no duplicates.
    """
    from nexus_ai_agent.provenance.graph import CreativeGraph
    from nexus_ai_agent.provenance.outbox import OutboxReconciler, ProvenanceOutboxStore
    from nexus_ai_agent.provenance.paths import creative_graph_db_path

    db_path = tmp_path / "q-multibatch.sqlite3"
    store = ProvenanceOutboxStore(db_path)
    total = 105
    for index in range(total):
        _enqueue_drain_event(
            store,
            job_id=f"job-mb-{index:03d}",
            event_type="JOB_COMPLETED",
            created_at=f"2026-12-19T18:00:00.{index:06d}+00:00",
        )
    graph_path = creative_graph_db_path(db_path)

    # Process A: one bounded batch, then "exit" (instances dropped).
    report_a = OutboxReconciler(store, CreativeGraph(graph_path)).reconcile_pending(limit=100)
    assert report_a.applied == 100 and report_a.failed == 0, report_a
    assert store.list_pending(limit=1000).__len__() == 5

    # Process B: a real fresh interpreter over the same durable files.
    child_script = (
        "from pathlib import Path\n"
        "from nexus_ai_agent.provenance.graph import CreativeGraph\n"
        "from nexus_ai_agent.provenance.outbox import OutboxReconciler, ProvenanceOutboxStore\n"
        "from nexus_ai_agent.provenance.paths import creative_graph_db_path\n"
        f"db = Path({str(db_path)!r})\n"
        "store = ProvenanceOutboxStore(db)\n"
        "graph = CreativeGraph(creative_graph_db_path(db))\n"
        "report = OutboxReconciler(store, graph).reconcile_pending(limit=100)\n"
        "print(report.scanned, report.applied, report.failed)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", child_script],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    scanned, applied, failed = (int(part) for part in proc.stdout.split())
    assert (scanned, applied, failed) == (5, 5, 0), proc.stdout

    with sqlite3.connect(db_path) as conn:
        applied_rows = conn.execute(
            "SELECT COUNT(*) FROM provenance_outbox WHERE status = 'APPLIED'"
        ).fetchone()[0]
        pending_rows = conn.execute(
            "SELECT COUNT(*) FROM provenance_outbox WHERE status = 'PENDING'"
        ).fetchone()[0]
    assert applied_rows == total and pending_rows == 0, (applied_rows, pending_rows)
    with sqlite3.connect(graph_path) as conn:
        command_nodes = conn.execute(
            "SELECT COUNT(*) FROM nexus_graph_node WHERE kind = 'COMMAND'"
        ).fetchone()[0]
        execution_nodes = conn.execute(
            "SELECT COUNT(*) FROM nexus_graph_node WHERE kind = 'EXECUTION'"
        ).fetchone()[0]
    assert int(command_nodes) == total, command_nodes
    assert int(execution_nodes) == total, execution_nodes


def test_poison_event_never_hogs_the_batch_and_repairs_without_duplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(W12-R1 f+g) A poison event coexists with independent later events.

    With batch limit 1 the poison head fails on its pass but never occupies
    the slot of a healthy later event on the next pass (clean-first
    selection); it stays honestly PENDING with attempts/last_error — never
    dropped or fake-acked — applies after repair, and a forced duplicate
    replay re-projects nothing new.
    """
    from nexus_ai_agent.provenance.graph import CreativeGraph
    from nexus_ai_agent.provenance.outbox import OutboxReconciler, ProvenanceOutboxStore
    from nexus_ai_agent.provenance.paths import creative_graph_db_path

    db_path = tmp_path / "q-poison.sqlite3"
    poison_job = "job-poison"
    fresh_jobs = ["job-fresh-1", "job-fresh-2"]
    store = ProvenanceOutboxStore(db_path)
    _enqueue_drain_event(
        store,
        job_id=poison_job,
        event_type="JOB_COMPLETED",
        created_at="2026-12-19T19:00:00.000001+00:00",
    )
    for offset, fresh_job in enumerate(fresh_jobs, start=1):
        _enqueue_drain_event(
            store,
            job_id=fresh_job,
            event_type="JOB_COMPLETED",
            created_at=f"2026-12-19T19:00:00.{offset:06d}+00:00",
        )
    graph_path = creative_graph_db_path(db_path)
    graph = CreativeGraph(graph_path)

    real_put = CreativeGraph.put_node
    defect = {"active": True}

    def selective_put(self: object, kind: str, identity: dict[str, object], **kwargs: object):
        if defect["active"] and identity.get("job_id") == poison_job:
            raise RuntimeError("simulated graph defect for the poison identity only")
        return real_put(self, kind, identity, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(CreativeGraph, "put_node", selective_put)
    reconciler = OutboxReconciler(store, graph)

    # Pass 1: poison is the clean, earliest row — it is tried first and fails.
    first = reconciler.reconcile_pending(limit=1)
    assert first.scanned == 1 and first.failed == 1 and first.applied == 0, first
    # (g) The independent later event is selected on the NEXT limit-1 pass
    # even though the poison head is still pending — no batch hogging.
    second = reconciler.reconcile_pending(limit=1)
    assert second.applied == 1 and second.failed == 0, second
    third = reconciler.reconcile_pending(limit=1)
    assert third.applied == 1 and third.failed == 0, third

    # The poison row is retried, still fails, and stays honestly PENDING.
    fourth = reconciler.reconcile_pending(limit=1)
    assert fourth.failed == 1 and fourth.applied == 0, fourth
    rows = {ev.job_id: ev for ev in store.list_all()}
    poison_row = rows[poison_job]
    assert poison_row.status == "PENDING", poison_row.status
    assert poison_row.attempts == 2, poison_row.attempts
    assert poison_row.last_error and "simulated graph defect" in poison_row.last_error
    assert all(rows[job].status == "APPLIED" for job in fresh_jobs)

    # (f) Repair → the poison applies; forced duplicate replay adds nothing.
    defect["active"] = False
    repaired = reconciler.reconcile_pending(limit=1)
    assert repaired.applied == 1 and repaired.failed == 0, repaired
    assert store.list_pending() == []
    assert _command_node_count(graph_path, poison_job) == 1
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE provenance_outbox SET status = 'PENDING', applied_at = NULL WHERE job_id = ?",
            (poison_job,),
        )
    replay = reconciler.reconcile_pending(limit=1)
    assert replay.failed == 0, replay
    assert replay.applied + replay.already_applied == 1, replay
    assert _command_node_count(graph_path, poison_job) == 1, "duplicate replay projected twice"
    with sqlite3.connect(graph_path) as conn:
        execution_count = conn.execute(
            "SELECT COUNT(*) FROM nexus_graph_node WHERE kind = 'EXECUTION'"
            " AND identity_json LIKE ?",
            (f"%{poison_job}%",),
        ).fetchone()[0]
    assert int(execution_count) == 1, execution_count


def test_failing_predecessor_holds_its_dependent_tail_until_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(W12-R1) A failing head holds its same-job tail — no dependent
    reordering — while the chain applies in order after repair.
    """
    from nexus_ai_agent.provenance.graph import CreativeGraph
    from nexus_ai_agent.provenance.outbox import OutboxReconciler, ProvenanceOutboxStore
    from nexus_ai_agent.provenance.paths import creative_graph_db_path

    db_path = tmp_path / "q-chain.sqlite3"
    chain_job = "job-chain"
    store = ProvenanceOutboxStore(db_path)
    _enqueue_drain_event(
        store,
        job_id=chain_job,
        event_type="ATTEMPT_RESERVED",
        created_at="2026-12-19T19:30:00.000001+00:00",
    )
    _enqueue_drain_event(
        store,
        job_id=chain_job,
        event_type="JOB_COMPLETED",
        created_at="2026-12-19T19:30:00.000002+00:00",
    )
    graph_path = creative_graph_db_path(db_path)
    graph = CreativeGraph(graph_path)

    real_put = CreativeGraph.put_node
    defect = {"active": True}

    def selective_put(self: object, kind: str, identity: dict[str, object], **kwargs: object):
        if defect["active"] and identity.get("job_id") == chain_job:
            raise RuntimeError("simulated chain-head defect")
        return real_put(self, kind, identity, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(CreativeGraph, "put_node", selective_put)
    reconciler = OutboxReconciler(store, graph)

    head_attempt = reconciler.reconcile_pending(limit=1)
    assert head_attempt.failed == 1 and head_attempt.applied == 0, head_attempt
    eligible = store.list_pending(limit=10)
    assert [ev.event_type for ev in eligible] == ["ATTEMPT_RESERVED"], (
        "the dependent tail must be held while its predecessor is failing",
    )

    defect["active"] = False
    repair_first = reconciler.reconcile_pending(limit=10)
    assert repair_first.applied == 1 and repair_first.failed == 0, repair_first
    repair_second = reconciler.reconcile_pending(limit=10)
    assert repair_second.applied == 1 and repair_second.failed == 0, repair_second
    assert store.list_pending() == []
    assert _command_node_count(graph_path, chain_job) == 1
    with sqlite3.connect(graph_path) as conn:
        execution_count = conn.execute(
            "SELECT COUNT(*) FROM nexus_graph_node WHERE kind = 'EXECUTION'"
            " AND identity_json LIKE ?",
            (f"%{chain_job}%",),
        ).fetchone()[0]
    assert int(execution_count) == 1, execution_count


# ---------------------------------------------------------------------------
# V7 §5 liveness counterexamples at the store/reconciler level.
# ---------------------------------------------------------------------------


def test_alternating_selection_starves_neither_failed_nor_clean_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(§5 counterexample 1) Endless clean arrivals vs a recoverable failure.

    With ``limit=1`` and alternating bucket priority, a persistently failing
    row is retried (attempts grow) WHILE healthy rows keep draining — under
    the historical always-clean-first order the failed row would sit
    untouched for as long as clean events kept arriving.
    """
    from nexus_ai_agent.provenance.graph import CreativeGraph
    from nexus_ai_agent.provenance.outbox import (
        OutboxReconciler,
        ProvenanceOutboxStore,
        set_provenance_pass_preference,
    )
    from nexus_ai_agent.provenance.paths import creative_graph_db_path

    db_path = tmp_path / "q-ce1.sqlite3"
    retry_job = "job-ce1-retry"
    store = ProvenanceOutboxStore(db_path)
    _enqueue_drain_event(
        store,
        job_id=retry_job,
        event_type="JOB_COMPLETED",
        created_at="2026-12-19T20:00:00.000001+00:00",
    )
    graph_path = creative_graph_db_path(db_path)
    graph = CreativeGraph(graph_path)
    real_put = CreativeGraph.put_node

    def failing_put(self, kind, identity, **kwargs):
        if identity.get("job_id") == retry_job:
            raise RuntimeError("persistent per-job defect")
        return real_put(self, kind, identity, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(CreativeGraph, "put_node", failing_put)
    reconciler = OutboxReconciler(store, graph)
    set_provenance_pass_preference("alternate")
    try:
        # Pre-fail the retry row so it sits in the failing bucket.
        first = reconciler.reconcile_pending(limit=1)
        assert first.failed == 1, first
        # Endless clean arrival: five healthy rows behind the failed one.
        for offset in range(5):
            _enqueue_drain_event(
                store,
                job_id=f"job-ce1-clean-{offset}",
                event_type="JOB_COMPLETED",
                created_at=f"2026-12-19T20:01:00.{offset:06d}+00:00",
            )
        for _ in range(4):
            reconciler.reconcile_pending(limit=1)
        rows = {ev.job_id: ev for ev in store.list_all()}
        retry_row = rows[retry_job]
        clean_applied = sum(
            1
            for jid, ev in rows.items()
            if jid.startswith("job-ce1-clean-") and ev.status == "APPLIED"
        )
        assert retry_row.attempts >= 2, f"failed row starved: attempts={retry_row.attempts}"
        assert clean_applied >= 1, "clean rows must also keep draining"
    finally:
        set_provenance_pass_preference(None)


def test_failed_rows_beyond_batch_limit_cannot_starve_later_recoverable_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(§5 counterexample 2) >batch-limit permanent failures vs recoverable ones.

    100 permanently failing rows (created earlier, already retried once)
    fill the batch; three later recoverable rows must still surface — the
    failing bucket orders least-tried first, so rows that would succeed on
    retry are selected ahead of rows that keep burning retries.
    """
    from nexus_ai_agent.provenance.graph import CreativeGraph
    from nexus_ai_agent.provenance.outbox import (
        OutboxReconciler,
        ProvenanceOutboxStore,
        set_provenance_pass_preference,
    )
    from nexus_ai_agent.provenance.paths import creative_graph_db_path

    db_path = tmp_path / "q-ce2.sqlite3"
    store = ProvenanceOutboxStore(db_path)
    permanent_ids: list[str] = []
    with store._connection(write=True) as conn:
        from nexus_ai_agent.provenance.outbox import insert_outbox_event_tx

        for index in range(100):
            job_id = f"job-perm-{index}"
            permanent_ids.append(job_id)
            insert_outbox_event_tx(
                conn,
                event_type="JOB_COMPLETED",
                job_id=job_id,
                attempt_id=f"att-{job_id}",
                attempt_epoch=1,
                payload={"job_type": "creative_render", "project_id": "proj-ce2"},
                created_at=f"2026-12-19T20:10:00.{index % 100:06d}+00:00",
            )
        for index in range(3):
            insert_outbox_event_tx(
                conn,
                event_type="JOB_COMPLETED",
                job_id=f"job-rec-{index}",
                attempt_id=f"att-job-rec-{index}",
                attempt_epoch=1,
                payload={"job_type": "creative_render", "project_id": "proj-ce2"},
                created_at=f"2026-12-19T20:11:00.{index:06d}+00:00",
            )
    # Pre-fail every row once (attempts=1, last_error set).
    for event in store.list_all():
        assert store.record_failure(event.outbox_id, error="boom"), event.outbox_id

    graph_path = creative_graph_db_path(db_path)
    graph = CreativeGraph(graph_path)
    real_put = CreativeGraph.put_node

    def failing_put(self, kind, identity, **kwargs):
        job_id = str(identity.get("job_id") or "")
        if job_id.startswith("job-perm-"):
            raise RuntimeError("permanent defect")
        return real_put(self, kind, identity, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(CreativeGraph, "put_node", failing_put)
    reconciler = OutboxReconciler(store, graph)
    set_provenance_pass_preference("failed_first", failed_order="attempts_first")
    try:
        # Warmup: one full failed-batch pass retries the 100 earliest
        # permanent rows (attempts -> 2); the later recoverable rows are
        # untouched beyond the batch limit.
        warmup = reconciler.reconcile_pending(limit=100)
        assert warmup.failed == 100, warmup
        # Main pass: least-tried ordering must surface the recoverable rows.
        main = reconciler.reconcile_pending(limit=100)
        rows = {ev.job_id: ev for ev in store.list_all()}
        recovered = [rows[f"job-rec-{i}"] for i in range(3)]
        assert all(ev.status == "APPLIED" for ev in recovered), [
            (ev.job_id, ev.status, ev.attempts, ev.last_error) for ev in recovered
        ]
        assert main.applied == 3, main
        perm_rows = [rows[jid] for jid in permanent_ids]
        assert all(ev.status == "PENDING" and ev.attempts >= 2 for ev in perm_rows)
    finally:
        set_provenance_pass_preference(None)


def test_in_batch_dependency_failure_holds_only_the_same_job_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(§5 counterexamples 3/4) Mid-batch head failure holds only its tail.

    One materialized batch contains a chain head, its same-job tail, and an
    independent healthy job. When the head fails non-dead mid-batch, the
    tail must NOT be applied behind it (it stays PENDING with zero attempts
    consumed) while the independent job proceeds — then the chain applies
    in order after repair.
    """
    from nexus_ai_agent.provenance.graph import CreativeGraph
    from nexus_ai_agent.provenance.outbox import (
        OutboxReconciler,
        ProvenanceOutboxStore,
    )
    from nexus_ai_agent.provenance.paths import creative_graph_db_path

    db_path = tmp_path / "q-ce3.sqlite3"
    chain_job = "job-ce3-chain"
    store = ProvenanceOutboxStore(db_path)
    _enqueue_drain_event(
        store,
        job_id=chain_job,
        event_type="ATTEMPT_RESERVED",
        created_at="2026-12-19T20:20:00.000001+00:00",
    )
    _enqueue_drain_event(
        store,
        job_id=chain_job,
        event_type="JOB_COMPLETED",
        created_at="2026-12-19T20:20:00.000002+00:00",
    )
    _enqueue_drain_event(
        store,
        job_id="job-ce3-independent",
        event_type="JOB_COMPLETED",
        created_at="2026-12-19T20:20:00.000003+00:00",
    )
    graph_path = creative_graph_db_path(db_path)
    graph = CreativeGraph(graph_path)
    real_put = CreativeGraph.put_node
    fail_first_chain_put = {"armed": True}

    def midbatch_put(self, kind, identity, **kwargs):
        if fail_first_chain_put["armed"] and identity.get("job_id") == chain_job:
            fail_first_chain_put["armed"] = False
            raise RuntimeError("dependency failed mid-batch")
        return real_put(self, kind, identity, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(CreativeGraph, "put_node", midbatch_put)
    reconciler = OutboxReconciler(store, graph)
    # Single batch: everything is selected together (all rows clean).
    single = reconciler.reconcile_pending(limit=10)
    all_events = store.list_all()
    rows = {ev.job_id: [e for e in all_events if e.job_id == ev.job_id] for ev in all_events}
    chain_rows = sorted(rows[chain_job], key=lambda e: e.created_at)
    head, tail = chain_rows[0], chain_rows[1]
    independent = rows["job-ce3-independent"][0]
    assert single.scanned == 3, single
    assert single.applied == 1 and single.failed == 1, single
    assert head.status == "PENDING" and head.attempts == 1, head
    assert tail.status == "PENDING" and tail.attempts == 0, (
        f"tail must be held untouched behind its failed head, got {tail}"
    )
    assert independent.status == "APPLIED", independent
    # Repair: pass 1 clears the (now healthy) head — the selection guard
    # still holds the tail behind the head's last_error until it resolves;
    # pass 2 then applies the tail, preserving chain order across passes.
    repair_head = reconciler.reconcile_pending(limit=10)
    assert repair_head.applied == 1, repair_head
    all_events = store.list_all()
    rows = {ev.job_id: [e for e in all_events if e.job_id == ev.job_id] for ev in all_events}
    head_after = sorted(rows[chain_job], key=lambda e: e.created_at)[0]
    assert head_after.status == "APPLIED", head_after
    repair_tail = reconciler.reconcile_pending(limit=10)
    assert repair_tail.applied == 1, repair_tail
    all_events = store.list_all()
    rows = {ev.job_id: [e for e in all_events if e.job_id == ev.job_id] for ev in all_events}
    assert all(e.status == "APPLIED" for e in rows[chain_job])


def test_dead_predecessor_does_not_block_its_successor(
    tmp_path: Path,
) -> None:
    """(§5 counterexample 8) Dead events follow the existing terminal policy.

    A dead-lettered head (tampered payload -> ValueError -> FAILED_DEAD) is
    terminal and can never recover, so its same-job successor must keep
    flowing to a terminal state in the SAME pass — dead is deliberately
    excluded from the in-batch hold, which exists only for non-dead
    failures that a later pass can repair.
    """
    from nexus_ai_agent.provenance.graph import CreativeGraph
    from nexus_ai_agent.provenance.outbox import (
        OutboxReconciler,
        ProvenanceOutboxStore,
    )
    from nexus_ai_agent.provenance.paths import creative_graph_db_path

    db_path = tmp_path / "q-ce8.sqlite3"
    dead_job = "job-ce8-dead"
    store = ProvenanceOutboxStore(db_path)
    _enqueue_drain_event(
        store,
        job_id=dead_job,
        event_type="JOB_COMPLETED",
        created_at="2026-12-19T20:30:00.000001+00:00",
    )
    _enqueue_drain_event(
        store,
        job_id=dead_job,
        event_type="JOB_ENQUEUED",
        created_at="2026-12-19T20:30:00.000002+00:00",
    )
    # Tamper the head payload so json/digest validation fails -> dead letter.
    events = sorted(store.list_all(), key=lambda e: e.created_at)
    head, tail = events[0], events[1]
    with store._connection(write=True) as conn:
        conn.execute(
            "UPDATE provenance_outbox SET payload_json = ? WHERE outbox_id = ?",
            ("{not-json", head.outbox_id),
        )
    graph_path = creative_graph_db_path(db_path)
    graph = CreativeGraph(graph_path)
    reconciler = OutboxReconciler(store, graph)
    report = reconciler.reconcile_pending(limit=10)
    rows = {ev.outbox_id: ev for ev in store.list_all()}
    assert rows[head.outbox_id].status == "FAILED_DEAD", rows[head.outbox_id].status
    assert rows[tail.outbox_id].status == "APPLIED", (
        f"dead head must not block its successor: {rows[tail.outbox_id]}"
    )
    assert report.failed == 1 and report.applied == 1, report


# ---------------------------------------------------------------------------
# V7 §3: input ARTIFACT node identity contract (canonical encoding proof).
# ---------------------------------------------------------------------------


def test_input_artifact_nodes_use_the_shared_canonical_identity_encoding(
    tmp_path: Path,
) -> None:
    """(§3) Input nodes: canonical meanings, byte-identical stage2b encoding.

    The input ARTIFACT node means "this project's asset version with this
    id" — ``logical_entity_id``/``revision_id`` name the asset version and
    ``content_digest`` is the node's canonical *identity* encoding
    ``sha256(f"{project_id}:{asset_version_id}")`` (with the ``sha256:``
    prefix), NOT a media hash: the media content hash lives on the registered
    AssetVersion (``content_sha256``) and the version id itself is
    content-derived (``source_version_{sha256(project\\0content_hex)}``,
    see the companion registration test). The same expression exists
    byte-identically in the stage-2b reconciler
    (``stage2b_closure.py:908``, present on merge-base ``0582c9d3``), so
    both producers of these nodes agree by construction; the test proves
    this parity by inspecting the stage2b source without modifying it.
    Repeated projection of the same inputs stays idempotent: one node and
    one derivation edge per input, even after a forced replay.
    """
    import hashlib as _hashlib
    import inspect as _inspect

    import nexus_ai_agent.provenance.stage2b_closure as _stage2b
    from nexus_ai_agent.provenance.graph import CreativeGraph, node_identity
    from nexus_ai_agent.provenance.outbox import (
        OutboxReconciler,
        ProvenanceOutboxStore,
    )
    from nexus_ai_agent.provenance.paths import creative_graph_db_path

    project = "proj-s3-proof"
    inputs = ["source_version_aaa111", "source_version_bbb222"]
    db_path = tmp_path / "q-s3-proof.sqlite3"
    store = ProvenanceOutboxStore(db_path)
    _enqueue_drain_event(
        store,
        job_id="job-s3-proof",
        event_type="JOB_COMPLETED",
        created_at="2026-12-19T21:00:00.000001+00:00",
        payload={
            "job_type": "creative_render",
            "project_id": project,
            "artifact_digest": "sha256:" + "c" * 64,
            "input_asset_version_ids": list(inputs),
        },
    )
    graph_path = creative_graph_db_path(db_path)
    graph = CreativeGraph(graph_path)
    reconciler = OutboxReconciler(store, graph)
    report = reconciler.reconcile_pending(limit=10)
    assert report.applied == 1, report

    # Stage2b parity: the identical f-string expression exists in the
    # inspect-only durable reconciler (read-only proof, file untouched).
    stage2b_src = _inspect.getsource(_stage2b)
    assert 'f"{event.project_id}:{asset_version_id}"' in stage2b_src, (
        "stage2b input-node formula drifted; parity must be re-established"
    )

    for input_id in inputs:
        node_id = node_identity("ARTIFACT", {"project_id": project, "asset_version_id": input_id})
        node = graph.get_node(node_id)
        assert node is not None, input_id
        expected_digest = "sha256:" + _hashlib.sha256(f"{project}:{input_id}".encode()).hexdigest()
        assert node.content_digest == expected_digest, (input_id, node.content_digest)
        assert node.payload.get("asset_version_id") == input_id
        # Node meaning: logical entity = the asset version, revision = the
        # version id itself, producer = the outbox reconciler.
        assert node.logical_entity_id == f"asset_version:{project}:{input_id}"
        assert node.revision_id == input_id
        assert node.source == "outbox_reconciler"

    # Derivation edges exist exactly once per input.
    with sqlite3.connect(graph_path) as conn:
        edge_count = conn.execute(
            "SELECT COUNT(*) FROM nexus_graph_edge WHERE relation = 'ARTIFACT_DERIVED_FROM'"
        ).fetchone()[0]
    assert edge_count == len(inputs), edge_count

    # Repeated projection (forced replay) creates nothing new.
    with store._connection(write=True) as conn:
        conn.execute("UPDATE provenance_outbox SET status = 'PENDING', applied_at = NULL")
    replay = reconciler.reconcile_pending(limit=10)
    assert replay.applied + replay.already_applied == 1, replay
    with sqlite3.connect(graph_path) as conn:
        for input_id in inputs:
            node_id = node_identity(
                "ARTIFACT", {"project_id": project, "asset_version_id": input_id}
            )
            count = conn.execute(
                "SELECT COUNT(*) FROM nexus_graph_node WHERE node_id = ?",
                (node_id,),
            ).fetchone()[0]
            assert count == 1, (input_id, count)
        edge_count = conn.execute(
            "SELECT COUNT(*) FROM nexus_graph_edge WHERE relation = 'ARTIFACT_DERIVED_FROM'"
        ).fetchone()[0]
    assert edge_count == len(inputs), edge_count


async def test_input_version_identity_is_content_derived_idempotent_and_distinct(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """(§3) The input AssetVersion id IS the content — two facts, one id.

    ``register_input_asset_version`` re-measures the admitted bytes (a
    caller digest is only a claim) and derives
    ``source_version_{sha256(project\\0digest)}`` where ``digest`` is the
    prefixed ``sha256:<hex>`` string: identical bytes
    register to the same id (idempotent), different bytes to a different
    id — so "same identity with conflicting content" cannot be produced by
    the admission path, and a node's ``content_digest`` (an identity
    encoding) can never be mistaken for the media hash that lives on this
    AssetVersion's ``content_sha256``.
    """
    store, revision, artifact, digest, _blob = await _setup(monkeypatch, tmp_path)
    base_kwargs: dict[str, object] = {
        "project_id": PROJECT,
        "revision_id": str(revision.revision_id),
        "declared_media_kind": "image",
        "content_sha256": digest,
        "size_bytes": artifact.stat().st_size,
        "media_type": "image/png",
        "storage_uri": str(artifact),
    }
    first = await store.register_input_asset_version(**base_kwargs)  # type: ignore[arg-type]
    second = await store.register_input_asset_version(**base_kwargs)  # type: ignore[arg-type]
    assert first.asset_version_id == second.asset_version_id, (
        "identical bytes must register to the same content-derived id"
    )
    # The store derives the id from the PREFIXED digest string exactly as
    # store.py does: sha256(f"{project_id}\0{digest}") with digest =
    # "sha256:" + hex (content_address_of_file's return form).
    expected_id = "source_version_" + hashlib.sha256(f"{PROJECT}\0{digest}".encode()).hexdigest()
    assert first.asset_version_id == expected_id, (
        first.asset_version_id,
        expected_id,
    )
    # Different bytes -> different id (same logical project/asset slot).
    other_bytes = PNG_BYTES + b"\x00"
    other = tmp_path / "other.png"
    other.write_bytes(other_bytes)
    other_digest = "sha256:" + hashlib.sha256(other_bytes).hexdigest()
    third = await store.register_input_asset_version(  # type: ignore[arg-type]
        **{
            **base_kwargs,
            "content_sha256": other_digest,
            "size_bytes": len(other_bytes),
            "storage_uri": str(other),
        }
    )
    assert third.asset_version_id != first.asset_version_id
    # The claimed digest is verified against measured bytes INSIDE
    # register_input_asset_version (mismatch raises
    # AssetRevisionMismatch): both registrations succeeding with the claimed
    # digests IS that proof. The asset/link ids share the content suffix.
    suffix = expected_id.removeprefix("source_version_")
    assert first.asset_id == f"source_asset_{suffix}"
    assert third.asset_id != first.asset_id
    assert first.link_id != third.link_id


def test_continuous_new_failures_do_not_bury_older_recoverable_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(§9 F03) Fresh low-attempt failures cannot starve an old recoverable row.

    An older row with many failed attempts sits in the failing bucket while
    a stream of newly-failed low-attempt rows (persistent defect) keeps
    arriving. With the within-bucket ordering alternating per pass, the old
    row is selected on an oldest-first pass and applies within a bounded
    number of passes — under a pure least-tried ordering it would never be
    selected while attempts=1 arrivals keep refilling the front of the
    queue.
    """
    from nexus_ai_agent.provenance.graph import CreativeGraph
    from nexus_ai_agent.provenance.outbox import (
        OutboxReconciler,
        ProvenanceOutboxStore,
        set_provenance_pass_preference,
    )
    from nexus_ai_agent.provenance.paths import creative_graph_db_path

    db_path = tmp_path / "q-f03.sqlite3"
    store = ProvenanceOutboxStore(db_path)
    old_job = "job-f03-old-recoverable"
    _enqueue_drain_event(
        store,
        job_id=old_job,
        event_type="JOB_COMPLETED",
        created_at="2026-12-19T23:00:00.000001+00:00",
    )
    new_jobs = [f"job-f03-new-{i}" for i in range(6)]
    for index, job_id in enumerate(new_jobs):
        _enqueue_drain_event(
            store,
            job_id=job_id,
            event_type="JOB_COMPLETED",
            created_at=f"2026-12-19T23:01:00.{index:06d}+00:00",
        )
    # Old row: burned 5 retries (attempts=5), now recoverable — its put
    # succeeds. New rows: attempts=1, permanently failing (defect).
    for _ in range(5):
        rows = {ev.job_id: ev for ev in store.list_all()}
        assert store.record_failure(rows[old_job].outbox_id, error="transient")

    graph_path = creative_graph_db_path(db_path)
    graph = CreativeGraph(graph_path)
    real_put = CreativeGraph.put_node

    def failing_put(self, kind, identity, **kwargs):
        if str(identity.get("job_id") or "").startswith("job-f03-new-"):
            raise RuntimeError("persistent defect for fresh failures")
        return real_put(self, kind, identity, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(CreativeGraph, "put_node", failing_put)
    reconciler = OutboxReconciler(store, graph)
    set_provenance_pass_preference("failed_first")  # class pinned; order alternates
    try:
        # Small batches so the ordering dimension decides selection.
        passes_used = 0
        for _ in range(6):
            passes_used += 1
            reconciler.reconcile_pending(limit=2)
            rows = {ev.job_id: ev for ev in store.list_all()}
            if rows[old_job].status == "APPLIED":
                break
        rows = {ev.job_id: ev for ev in store.list_all()}
        assert rows[old_job].status == "APPLIED", (
            f"old recoverable row starved for {passes_used} passes: "
            f"attempts={rows[old_job].attempts}"
        )
        assert passes_used <= 4, passes_used
        # The permanently-failing fresh rows keep honest state, never fake
        # acks. Batches are small (limit=2), so not every fresh row must
        # have been attempted within the bound — but the ones that were
        # carry visible failure state, and none may be applied.
        attempted_new = 0
        for job_id in new_jobs:
            row = rows[job_id]
            assert row.status == "PENDING", (job_id, row.status)
            if row.attempts > 0:
                attempted_new += 1
                assert row.last_error, (job_id, row.attempts)
        assert attempted_new >= 1, "fresh failures must be retried at least once"
        # Q mutation guard (dependency_progression): the within-bucket order
        # must ALTERNATE per pass — a mutant that pins one direction forever
        # (starving the old row under fresh attempts=1 arrivals) fails here.
        from nexus_ai_agent.provenance.outbox import _next_failed_order_attempts_first

        order_a = _next_failed_order_attempts_first()
        order_b = _next_failed_order_attempts_first()
        assert order_a != order_b, "within-bucket failed order must alternate per pass (F03)"
    finally:
        set_provenance_pass_preference(None)
