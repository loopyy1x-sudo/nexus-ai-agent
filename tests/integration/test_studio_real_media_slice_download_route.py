"""Route-level authorization and integrity matrix for the slice download gate.

These tests exercise the real FastAPI route with the real orchestrator, the real
SQLite stores, the real sealed passport and the real CAS on disk.  Nothing in the
authorization path is mocked: the point of the suite is that actor authorization
is *demonstrated*, not assumed.  The only test-only shortcut is registering
actors directly (production actor provisioning is a separate, deferred gap).
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

ROUTE = "/api/v1/studio/real-media-slice/artifacts/{key}?project_id={project}"
TOKEN = "route-matrix-token"
PROJECT = "proj-a"

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="ffmpeg is required for a real render"
)


@pytest.fixture()
def slice_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A real, accepted slice plus the actor roster, in an isolated environment."""
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    cas = tmp_path / "cas"
    cas.mkdir()
    clip = inputs / "clip1.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=160x120:rate=24:duration=2",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=2",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(clip),
        ],
        check=True,
    )

    for name, value in {
        "NEXUS_DATA_DIR": str(tmp_path),
        "NEXUS_DASHBOARD_TOKEN": TOKEN,
        "NEXUS_STUDIO_PROJECT_IDS": PROJECT,
        "NEXUS_MEDIA_SLICE_DB_PATH": str(tmp_path / "slice.db"),
        "NEXUS_MEDIA_SLICE_CAS_DIR": str(cas),
        "NEXUS_MEDIA_INPUT_ROOT": str(inputs),
        "NEXUS_STUDIO_CALLER_ACTOR_ID": "actor-admin",
    }.items():
        monkeypatch.setenv(name, value)

    from fastapi.testclient import TestClient

    from nexus_ai_agent.api.app import app
    from nexus_ai_agent.creative.real_media_vertical_slice.vertical_slice_orchestrator import (
        RealMediaVerticalSliceOrchestrator,
    )

    orchestrator = RealMediaVerticalSliceOrchestrator(db_path=tmp_path / "slice.db", cas_dir=cas)
    orchestrator.register_actor("actor-admin", "studio_admin")
    orchestrator.register_actor("actor-renderer", "renderer")
    orchestrator.register_actor("actor-inactive", "renderer", status="INACTIVE")

    client = TestClient(app)
    headers = {"Authorization": f"Bearer {TOKEN}"}
    key = "matrix-key-1"
    response = client.post(
        "/api/v1/studio/real-media-slice/execute",
        headers=headers,
        json={
            "project_id": PROJECT,
            "idempotency_key": key,
            "source_path": "clip1.mp4",
            "source_in": "0/1",
            "source_out": "1/1",
            "frame_rate": "24/1",
            "operations": ["color.white_balance"],
        },
    )
    assert response.status_code == 200, response.text

    return {
        "client": client,
        "headers": headers,
        "key": key,
        "orchestrator": orchestrator,
        "cas": cas,
        "monkeypatch": monkeypatch,
    }


def _get(
    env,
    *,
    actor: str = "actor-admin",
    project: str = PROJECT,
    key: str | None = None,
    headers: dict | None = None,
):
    env["monkeypatch"].setenv("NEXUS_STUDIO_CALLER_ACTOR_ID", actor)
    url = ROUTE.format(key=key or env["key"], project=project)
    return env["client"].get(url, headers=env["headers"] if headers is None else headers)


def _accept(env, actor: str = "actor-admin", decision: str = "ACCEPT") -> None:
    env["monkeypatch"].setenv("NEXUS_STUDIO_CALLER_ACTOR_ID", actor)
    response = env["client"].post(
        "/api/v1/studio/real-media-slice/decision",
        headers=env["headers"],
        json={"project_id": PROJECT, "idempotency_key": env["key"], "decision": decision},
    )
    assert response.status_code == 200, response.text


# -- authentication and project authorization -------------------------------- #


def test_unauthenticated_caller_is_refused(slice_env) -> None:
    response = _get(slice_env, headers={})
    assert response.status_code == 401


def test_unknown_project_is_refused(slice_env) -> None:
    _accept(slice_env)
    response = _get(slice_env, project="proj-not-allowlisted")
    assert response.status_code == 403


# -- actor authorization (the external reviewer's finding) -------------------- #


def test_actor_with_no_durable_row_is_refused(slice_env) -> None:
    """A credential-valid caller that is not a media-slice actor gets no bytes."""
    _accept(slice_env)
    response = _get(slice_env, actor="actor-stranger")
    assert response.status_code == 403
    assert b"AVI" not in response.content


def test_inactive_actor_is_refused_even_though_acceptance_exists(slice_env) -> None:
    """Revocation after acceptance is enforced at download time."""
    _accept(slice_env)
    response = _get(slice_env, actor="actor-inactive")
    assert response.status_code == 403
    assert b"AVI" not in response.content


def test_allowlisted_project_does_not_authorize_a_stranger(slice_env) -> None:
    """The deployment-wide project allowlist is not actor authorization."""
    _accept(slice_env)
    assert _get(slice_env, actor="actor-stranger", project=PROJECT).status_code == 403


# -- artifact state authorization --------------------------------------------- #


def test_no_decision_is_refused(slice_env) -> None:
    response = _get(slice_env)
    assert response.status_code == 409
    assert response.json()["detail"] == "revision is not ACCEPTED"


def test_reject_decision_is_refused(slice_env) -> None:
    _accept(slice_env, decision="REJECT")
    response = _get(slice_env)
    assert response.status_code == 409


def test_unknown_key_is_refused(slice_env) -> None:
    _accept(slice_env)
    response = _get(slice_env, key="key-that-never-existed")
    assert response.status_code == 409


# -- successful delivery and collaboration ------------------------------------ #


def test_authorized_actor_receives_exact_bytes_and_digest(slice_env) -> None:
    _accept(slice_env)
    response = _get(slice_env)
    assert response.status_code == 200
    digest = hashlib.sha256(response.content).hexdigest()
    assert digest == response.headers["x-artifact-sha256"]
    assert int(response.headers["content-length"]) == len(response.content)
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-disposition"].startswith("attachment;")
    assert len(response.content) > 0


def test_a_different_authorized_actor_may_download(slice_env) -> None:
    """Collaboration is preserved: the downloader need not be the acceptor."""
    _accept(slice_env, actor="actor-admin")
    response = _get(slice_env, actor="actor-renderer")
    assert response.status_code == 200
    assert hashlib.sha256(response.content).hexdigest() == response.headers["x-artifact-sha256"]


def test_repeated_download_is_read_only(slice_env) -> None:
    _accept(slice_env)
    first = _get(slice_env)
    second = _get(slice_env)
    assert first.status_code == second.status_code == 200
    assert first.content == second.content
    decisions = slice_env["orchestrator"]._transaction()
    with decisions as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM media_slice_decisions WHERE project_id = ?",
            (PROJECT,),
        ).fetchone()[0]
    assert count == 1


# -- storage integrity ------------------------------------------------------- #


def test_missing_cas_object_is_refused(slice_env) -> None:
    _accept(slice_env)
    for blob in slice_env["cas"].iterdir():
        if blob.is_file():
            blob.unlink()
    response = _get(slice_env)
    assert response.status_code in (404, 409)
    assert b"AVI" not in response.content


def test_corrupt_cas_object_is_refused(slice_env) -> None:
    _accept(slice_env)
    blobs = [b for b in slice_env["cas"].iterdir() if b.is_file()]
    assert blobs, "expected at least one CAS blob"
    target = max(blobs, key=lambda b: b.stat().st_size)
    payload = bytearray(target.read_bytes())
    payload[len(payload) // 2] ^= 0xFF
    target.write_bytes(bytes(payload))
    response = _get(slice_env)
    assert response.status_code in (404, 409)
    assert b"AVI" not in response.content
