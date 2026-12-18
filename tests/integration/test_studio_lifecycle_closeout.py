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
