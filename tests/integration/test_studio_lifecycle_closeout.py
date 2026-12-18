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
"""

from __future__ import annotations

import asyncio
import hashlib
import sqlite3
from pathlib import Path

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
