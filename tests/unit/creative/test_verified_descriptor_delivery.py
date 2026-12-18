"""Delivery-gate tests for artifact families whose passport is not a sidecar file.

The real-media vertical slice seals its passport into SQLite and keeps only the
digest in the row, so ``authorize_artifact_download``'s sidecar lookup cannot
apply.  ``authorize_verified_descriptor`` keeps every delivery mechanic identical
and takes the expected digest as an argument.  These tests pin the mechanics that
make it safe: the digest is recomputed from the descriptor that is streamed, and
missing, corrupt, symlinked or out-of-workspace artifacts all refuse closed.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from nexus_ai_agent.creative.artifact_download import (
    DownloadRefused,
    authorize_verified_descriptor,
    iter_authorized_chunks,
)


def _sealed(tmp_path: Path, payload: bytes = b"verified-media-bytes") -> tuple[Path, str]:
    artifact = tmp_path / "cas-blob.avi"
    artifact.write_bytes(payload)
    return artifact, hashlib.sha256(payload).hexdigest()


def test_matching_digest_authorizes_and_streams_the_verified_bytes(tmp_path: Path) -> None:
    artifact, digest = _sealed(tmp_path)
    authorized = authorize_verified_descriptor(
        artifact, workspace_root=tmp_path, expected_sha256=digest
    )
    try:
        assert authorized.sha256 == digest
        assert authorized.size_bytes == artifact.stat().st_size
        streamed = b"".join(iter_authorized_chunks(authorized))
        # Bytes verified == bytes streamed: the descriptor was rewound, not reopened.
        assert hashlib.sha256(streamed).hexdigest() == digest
    finally:
        authorized.close()


def test_digest_mismatch_is_refused_even_when_the_file_exists(tmp_path: Path) -> None:
    artifact, _digest = _sealed(tmp_path)
    with pytest.raises(DownloadRefused) as excinfo:
        authorize_verified_descriptor(artifact, workspace_root=tmp_path, expected_sha256="0" * 64)
    assert excinfo.value.status_code == 409
    assert excinfo.value.reason == "artifact_digest_mismatch"


def test_corruption_after_sealing_is_refused(tmp_path: Path) -> None:
    artifact, digest = _sealed(tmp_path)
    artifact.write_bytes(b"tampered")
    with pytest.raises(DownloadRefused) as excinfo:
        authorize_verified_descriptor(artifact, workspace_root=tmp_path, expected_sha256=digest)
    assert excinfo.value.status_code == 409


def test_missing_artifact_is_404(tmp_path: Path) -> None:
    with pytest.raises(DownloadRefused) as excinfo:
        authorize_verified_descriptor(
            tmp_path / "absent.avi", workspace_root=tmp_path, expected_sha256="a" * 64
        )
    assert excinfo.value.status_code == 404
    assert excinfo.value.reason == "artifact_not_found"


def test_symlinked_artifact_is_refused(tmp_path: Path) -> None:
    artifact, digest = _sealed(tmp_path)
    link = tmp_path / "link.avi"
    os.symlink(artifact, link)
    with pytest.raises(DownloadRefused) as excinfo:
        authorize_verified_descriptor(link, workspace_root=tmp_path, expected_sha256=digest)
    assert excinfo.value.status_code == 403


def test_artifact_outside_the_workspace_is_refused(tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    artifact, digest = _sealed(outside)
    root = tmp_path / "cas"
    root.mkdir()
    with pytest.raises(DownloadRefused) as excinfo:
        authorize_verified_descriptor(artifact, workspace_root=root, expected_sha256=digest)
    assert excinfo.value.status_code == 403
    assert excinfo.value.reason == "path_outside_workspace"


def test_directory_is_not_an_artifact(tmp_path: Path) -> None:
    (tmp_path / "adir.avi").mkdir()
    with pytest.raises(DownloadRefused) as excinfo:
        authorize_verified_descriptor(
            tmp_path / "adir.avi", workspace_root=tmp_path, expected_sha256="a" * 64
        )
    assert excinfo.value.status_code == 404


def test_malformed_expected_digest_is_refused(tmp_path: Path) -> None:
    artifact, _digest = _sealed(tmp_path)
    with pytest.raises(DownloadRefused) as excinfo:
        authorize_verified_descriptor(artifact, workspace_root=tmp_path, expected_sha256="short")
    assert excinfo.value.status_code == 409
    assert excinfo.value.reason == "passport_digest_malformed"


def test_artifact_route_requires_authentication() -> None:
    """The delivery route refuses an unauthenticated caller before any lookup."""
    from fastapi.testclient import TestClient

    from nexus_ai_agent.api.app import app

    client = TestClient(app)
    response = client.get("/api/v1/studio/real-media-slice/artifacts/some-key?project_id=proj-a")
    assert response.status_code in (401, 503)


def _counting_read(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Spy on the module's descriptor reads (the hashing loop's only I/O)."""
    reads: list[int] = []
    real_read = os.read

    def counting(fd: int, n: int) -> bytes:
        reads.append(fd)
        return real_read(fd, n)

    monkeypatch.setattr("nexus_ai_agent.creative.artifact_download.os.read", counting)
    return reads


def test_sealed_size_binding_is_enforced_before_any_hashing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifact, digest = _sealed(tmp_path)
    reads = _counting_read(monkeypatch)
    with pytest.raises(DownloadRefused) as excinfo:
        authorize_verified_descriptor(
            artifact,
            workspace_root=tmp_path,
            expected_sha256=digest,
            expected_size_bytes=artifact.stat().st_size + 1,
        )
    assert excinfo.value.status_code == 409
    assert excinfo.value.reason == "artifact_changed"
    assert reads == [], "the size refusal must cost O(1) descriptor reads"


def test_the_size_ceiling_refuses_before_any_hashing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifact, digest = _sealed(tmp_path)  # 19 bytes
    reads = _counting_read(monkeypatch)
    with pytest.raises(DownloadRefused) as excinfo:
        authorize_verified_descriptor(
            artifact,
            workspace_root=tmp_path,
            expected_sha256=digest,
            expected_size_bytes=artifact.stat().st_size,
            max_verify_bytes=4,
        )
    assert excinfo.value.status_code == 413
    assert excinfo.value.reason == "artifact_too_large"
    assert reads == [], "an oversized object must never be hashed"


def test_exact_seal_size_and_ceiling_both_pass(tmp_path: Path) -> None:
    artifact, digest = _sealed(tmp_path)
    authorized = authorize_verified_descriptor(
        artifact,
        workspace_root=tmp_path,
        expected_sha256=digest,
        expected_size_bytes=artifact.stat().st_size,
        max_verify_bytes=artifact.stat().st_size,
    )
    try:
        assert authorized.sha256 == digest
    finally:
        authorized.close()


def test_malformed_size_parameters_fail_closed(tmp_path: Path) -> None:
    artifact, digest = _sealed(tmp_path)
    for kwargs in (
        {"expected_size_bytes": -1},
        {"expected_size_bytes": "19"},
        {"max_verify_bytes": 0},
        {"max_verify_bytes": "4"},
    ):
        with pytest.raises(DownloadRefused) as excinfo:
            authorize_verified_descriptor(
                artifact, workspace_root=tmp_path, expected_sha256=digest, **kwargs
            )
        assert excinfo.value.status_code == 409
        assert excinfo.value.reason == "passport_digest_malformed"
