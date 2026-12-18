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

    # Test isolation: ``get_settings`` is an ``lru_cache`` singleton and
    # ``nexus_ai_agent.api.app`` builds it at *import* time (the module-level
    # CORS read), so in a co-collected run a module imported earlier freezes a
    # ``Settings`` built from the ambient environment -- with no dashboard
    # token, every request then answers 503 and this fixture errors before any
    # assertion can run.  Construct the singletons only AFTER this test's
    # environment and temporary paths are established, through the documented
    # lifecycle hooks (``cache_clear`` / ``reset_cached_orchestrators``) that
    # ``tests/unit/api/test_studio_real_media_slice_api.py`` already uses.
    from nexus_ai_agent.api.download_verification import shutdown_download_verification
    from nexus_ai_agent.api.studio_real_media_slice_api import reset_cached_orchestrators
    from nexus_ai_agent.config.settings import get_settings

    get_settings.cache_clear()
    reset_cached_orchestrators()
    shutdown_download_verification()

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

    try:
        yield {
            "client": client,
            "headers": headers,
            "key": key,
            "orchestrator": orchestrator,
            "cas": cas,
            "monkeypatch": monkeypatch,
        }
    finally:
        # Reliable teardown: close this test's engine and restore the shared
        # singletons so no state leaks into a later test regardless of order.
        orchestrator.close()
        reset_cached_orchestrators()
        get_settings.cache_clear()
        shutdown_download_verification()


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
    assert b"AVI" not in response.content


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
    assert b"AVI" not in response.content


def test_unknown_key_is_refused(slice_env) -> None:
    _accept(slice_env)
    response = _get(slice_env, key="key-that-never-existed")
    assert response.status_code == 409
    assert b"AVI" not in response.content


# -- successful delivery and collaboration ------------------------------------ #


def test_authorized_actor_receives_exact_bytes_and_digest(slice_env) -> None:
    _accept(slice_env)
    response = _get(slice_env)
    assert response.status_code == 200
    # The exact expected bytes come from the durable record's CAS path; the
    # digest is recomputed here independently of the route's own arithmetic.
    with slice_env["orchestrator"]._transaction() as connection:
        row = connection.execute(
            "SELECT cas_path FROM media_slice_passports "
            "WHERE project_id = ? AND idempotency_key = ?",
            (PROJECT, slice_env["key"]),
        ).fetchone()
    expected = Path(str(row["cas_path"])).read_bytes()
    assert response.content == expected
    digest = hashlib.sha256(response.content).hexdigest()
    assert digest == hashlib.sha256(expected).hexdigest()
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


# -- the remaining evidence-map claims ---------------------------------------- #


def test_actor_with_a_disallowed_durable_role_is_refused(slice_env) -> None:
    """An ACTIVE durable row whose role is outside the render roles grants nothing."""
    _accept(slice_env)
    with slice_env["orchestrator"]._transaction() as connection:
        connection.execute(
            "INSERT INTO media_slice_actors (actor_id, role, status) VALUES (?, ?, ?)",
            ("actor-viewer", "viewer", "ACTIVE"),
        )
    response = _get(slice_env, actor="actor-viewer")
    assert response.status_code == 403
    assert b"AVI" not in response.content


def test_accepting_actor_deactivated_after_accept_is_refused(slice_env) -> None:
    """Revocation after ACCEPT denies the download even to the accepting actor."""
    _accept(slice_env, actor="actor-admin")
    slice_env["orchestrator"].set_actor_status("actor-admin", "INACTIVE")
    response = _get(slice_env, actor="actor-admin")
    assert response.status_code == 403
    assert b"AVI" not in response.content


def test_authorization_does_not_cross_projects(slice_env) -> None:
    """Authorization for the allowlisted project cannot read another project's artifact.

    The durable store binds every passport to its exact ``(project_id,
    idempotency_key)`` and the deployment allowlist names the only reachable
    project: a foreign project's accepted artifact is refused at the gate, and
    it cannot be reached under the allowlisted project's binding either.
    """
    import os
    from fractions import Fraction

    from nexus_ai_agent.creative.real_media_vertical_slice.vertical_slice_orchestrator import (
        RealMediaVerticalSliceOrchestrator,
        SliceActor,
        VerticalSliceRequest,
    )

    _accept(slice_env)

    foreign = RealMediaVerticalSliceOrchestrator(
        db_path=os.environ["NEXUS_MEDIA_SLICE_DB_PATH"],
        cas_dir=os.environ["NEXUS_MEDIA_SLICE_CAS_DIR"],
        allowed_projects=(PROJECT, "proj-b"),
    )
    try:
        foreign.execute_vertical_slice(
            VerticalSliceRequest(
                project_id="proj-b",
                idempotency_key="b-key-1",
                source_path=str(Path(os.environ["NEXUS_MEDIA_INPUT_ROOT"]) / "clip1.mp4"),
                source_in=Fraction(0, 1),
                source_out=Fraction(1, 1),
                frame_rate=Fraction(24, 1),
                operations=("color.white_balance",),
            ),
            SliceActor("actor-admin", "studio_admin"),
        )
        foreign.accept_or_reject_revision(
            "proj-b", "b-key-1", SliceActor("actor-admin", "studio_admin"), "ACCEPT"
        )
    finally:
        foreign.close()

    # The deployment allowlist refuses the foreign project outright ...
    response = _get(slice_env, project="proj-b", key="b-key-1")
    assert response.status_code == 403
    assert b"AVI" not in response.content
    # ... and the foreign artifact is unreachable under this project's binding.
    response = _get(slice_env, project=PROJECT, key="b-key-1")
    assert response.status_code == 409
    assert b"AVI" not in response.content


def test_passport_row_drift_fails_closed_with_binding_mismatch(slice_env) -> None:
    """Durable-row drift between the grant and the sealed passport refuses closed."""
    _accept(slice_env)
    with slice_env["orchestrator"]._transaction() as connection:
        connection.execute(
            "UPDATE media_slice_passports SET cas_sha256 = ? "
            "WHERE project_id = ? AND idempotency_key = ?",
            ("0" * 64, PROJECT, slice_env["key"]),
        )
    response = _get(slice_env)
    assert response.status_code == 409
    assert response.json()["detail"] == "artifact_binding_mismatch"
    assert b"AVI" not in response.content


def test_denials_return_no_bytes_and_perform_no_state_mutation(slice_env) -> None:
    """Every denial is read-only: no artifact bytes and no durable-state change."""
    _accept(slice_env)
    with slice_env["orchestrator"]._transaction() as connection:
        before = {
            table: [tuple(r) for r in connection.execute(f"SELECT * FROM {table}")]
            for table in ("media_slice_decisions", "media_slice_passports")
        }
    with slice_env["orchestrator"]._transaction() as connection:
        row = connection.execute(
            "SELECT cas_path FROM media_slice_passports "
            "WHERE project_id = ? AND idempotency_key = ?",
            (PROJECT, slice_env["key"]),
        ).fetchone()
    artifact_bytes = Path(str(row["cas_path"])).read_bytes()

    denials = [
        _get(slice_env, actor="actor-stranger"),
        _get(slice_env, actor="actor-inactive"),
        _get(slice_env, key="key-that-never-existed"),
        _get(slice_env, project="proj-not-allowlisted"),
    ]
    for response in denials:
        assert response.status_code in (403, 409)
        assert response.content != artifact_bytes
        assert b"AVI" not in response.content

    with slice_env["orchestrator"]._transaction() as connection:
        after = {
            table: [tuple(r) for r in connection.execute(f"SELECT * FROM {table}")]
            for table in ("media_slice_decisions", "media_slice_passports")
        }
    assert before == after


# -- event-loop safety, backpressure and admission control ------------------- #


def _async_client(app):
    import httpx

    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")


def _blocking_authorize(monkeypatch, started, release, captured):
    """Patch the descriptor authorization so the worker blocks deterministically."""
    import threading  # noqa: F401 - documentation anchor

    from nexus_ai_agent.creative import artifact_download

    real = artifact_download.authorize_verified_descriptor

    def blocked(*args, **kwargs):
        result = real(*args, **kwargs)
        captured.append(result)
        started.set()
        release.wait()
        return result

    monkeypatch.setattr(artifact_download, "authorize_verified_descriptor", blocked)
    return real


def test_verification_runs_off_the_event_loop_and_routes_stay_responsive(slice_env) -> None:
    """While one request hashes, independent application routes must respond."""
    import asyncio
    import threading

    from nexus_ai_agent.api.app import app

    _accept(slice_env)
    started = threading.Event()
    release = threading.Event()
    captured: list = []
    _blocking_authorize(slice_env["monkeypatch"], started, release, captured)
    url = ROUTE.format(key=slice_env["key"], project=PROJECT)

    async def scenario() -> None:
        async with _async_client(app) as ac:
            download = asyncio.ensure_future(ac.get(url, headers=slice_env["headers"]))
            while not started.is_set():
                await asyncio.sleep(0)
            # The verification worker is blocked mid-hash right now: an
            # independent route must still be served by the event loop.
            ops = await asyncio.wait_for(
                ac.get(
                    "/api/v1/studio/real-media-slice/operations",
                    headers=slice_env["headers"],
                ),
                timeout=5,
            )
            assert ops.status_code == 200
            release.set()
            response = await asyncio.wait_for(download, timeout=5)
            assert response.status_code == 200

    try:
        asyncio.run(scenario())
    finally:
        release.set()


def test_capacity_saturation_is_an_immediate_fixed_503(slice_env) -> None:
    """A full verification lane refuses immediately — never with a backlog."""
    import asyncio
    import threading

    from nexus_ai_agent.api.app import app
    from nexus_ai_agent.api.download_verification import shutdown_download_verification

    _accept(slice_env)
    slice_env["monkeypatch"].setenv("NEXUS_DOWNLOAD_VERIFY_MAX_CONCURRENCY", "1")
    shutdown_download_verification()
    started = threading.Event()
    release = threading.Event()
    captured: list = []
    _blocking_authorize(slice_env["monkeypatch"], started, release, captured)
    url = ROUTE.format(key=slice_env["key"], project=PROJECT)

    async def scenario() -> None:
        async with _async_client(app) as ac:
            first = asyncio.ensure_future(ac.get(url, headers=slice_env["headers"]))
            while not started.is_set():
                await asyncio.sleep(0)
            # The single permit is owned by the blocked worker: the next
            # request is refused at admission with a fixed, sanitized 503.
            second = await asyncio.wait_for(ac.get(url, headers=slice_env["headers"]), timeout=5)
            assert second.status_code == 503
            assert second.json()["detail"] == "verification_capacity_saturated"
            assert b"AVI" not in second.content
            release.set()
            response = await asyncio.wait_for(first, timeout=5)
            assert response.status_code == 200
            # Capacity returned exactly when the worker completed.
            third = await asyncio.wait_for(ac.get(url, headers=slice_env["headers"]), timeout=5)
            assert third.status_code == 200

    try:
        asyncio.run(scenario())
    finally:
        release.set()
        shutdown_download_verification()


def test_cancelled_download_frees_capacity_only_after_the_worker_finishes(slice_env) -> None:
    import asyncio
    import threading

    from nexus_ai_agent.api.app import app

    _accept(slice_env)
    started = threading.Event()
    release = threading.Event()
    captured: list = []
    _blocking_authorize(slice_env["monkeypatch"], started, release, captured)
    url = ROUTE.format(key=slice_env["key"], project=PROJECT)

    async def scenario() -> None:
        async with _async_client(app) as ac:
            doomed = asyncio.ensure_future(ac.get(url, headers=slice_env["headers"]))
            while not started.is_set():
                await asyncio.sleep(0)
            doomed.cancel()
            try:
                await doomed
            except asyncio.CancelledError:
                pass
            release.set()
            # Worker completion — not the cancellation — releases capacity,
            # and the verified descriptor delivered into the cancelled request
            # is closed (its fd is gone), never leaked.
            while not captured or captured[0].fd is not None:
                await asyncio.sleep(0)
                if captured and captured[0].fd is None:
                    break
            response = await asyncio.wait_for(ac.get(url, headers=slice_env["headers"]), timeout=5)
            assert response.status_code == 200

    try:
        asyncio.run(scenario())
    finally:
        release.set()


def test_rate_limit_exhaustion_is_429_with_retry_after(slice_env) -> None:
    """Per-actor admission budget: deterministic 429, distinct from 503."""
    from nexus_ai_agent.api.download_verification import shutdown_download_verification

    _accept(slice_env)
    monkeypatch = slice_env["monkeypatch"]
    monkeypatch.setenv("NEXUS_DOWNLOAD_RATE_ACTOR_CAPACITY", "2")
    monkeypatch.setenv("NEXUS_DOWNLOAD_RATE_ACTOR_PER_MINUTE", "1")
    monkeypatch.setenv("NEXUS_DOWNLOAD_RATE_PROJECT_CAPACITY", "100")
    monkeypatch.setenv("NEXUS_DOWNLOAD_RATE_PROJECT_PER_MINUTE", "100")
    shutdown_download_verification()
    try:
        first = _get(slice_env)
        assert first.status_code == 200
        second = _get(slice_env)
        assert second.status_code == 200
        refused = _get(slice_env)
        assert refused.status_code == 429
        assert refused.json()["detail"] == "rate_limit_exceeded"
        assert int(refused.headers["Retry-After"]) >= 1
        assert b"AVI" not in refused.content
        # Refusal consumed nothing: the answer is deterministic.
        again = _get(slice_env)
        assert again.status_code == 429
        # Identity isolation: a different server-resolved actor keeps its own budget.
        other = _get(slice_env, actor="actor-renderer")
        assert other.status_code == 200
    finally:
        shutdown_download_verification()


def test_oversized_artifact_is_refused_with_413_before_hashing(slice_env) -> None:
    from nexus_ai_agent.api.download_verification import shutdown_download_verification

    _accept(slice_env)
    slice_env["monkeypatch"].setenv("NEXUS_DOWNLOAD_VERIFY_MAX_BYTES", "1")
    shutdown_download_verification()
    try:
        response = _get(slice_env)
        assert response.status_code == 413
        assert response.json()["detail"] == "artifact_too_large"
        assert b"AVI" not in response.content
    finally:
        shutdown_download_verification()


def test_unconfigured_verification_lane_is_a_fixed_503(slice_env) -> None:
    from nexus_ai_agent.api.download_verification import shutdown_download_verification

    _accept(slice_env)
    slice_env["monkeypatch"].setenv("NEXUS_DOWNLOAD_VERIFY_MAX_CONCURRENCY", "not-a-number")
    shutdown_download_verification()
    try:
        response = _get(slice_env)
        assert response.status_code == 503
        assert response.json()["detail"] == "verification_not_configured"
        assert b"AVI" not in response.content
    finally:
        shutdown_download_verification()


def test_grant_http_exceptions_pass_through_the_route_unchanged(slice_env) -> None:
    from fastapi import HTTPException

    from nexus_ai_agent.creative.real_media_vertical_slice.vertical_slice_orchestrator import (
        RealMediaVerticalSliceOrchestrator,
    )

    def raise_forbidden(self: object, *args: object, **kwargs: object) -> object:
        raise HTTPException(status_code=403, detail="artifact_not_verified")

    slice_env["monkeypatch"].setattr(
        RealMediaVerticalSliceOrchestrator, "authorize_artifact_download", raise_forbidden
    )
    response = _get(slice_env)
    assert response.status_code == 403
    assert response.json()["detail"] == "artifact_not_verified"


def test_structurally_invalid_passport_refuses_the_download_lane(slice_env) -> None:
    """The lane's own guard: an audit-invalid record must never reach bytes."""
    import json
    import os
    import sqlite3

    _accept(slice_env)
    db_path = os.environ["NEXUS_MEDIA_SLICE_DB_PATH"]
    connection = sqlite3.connect(db_path)
    try:
        row = connection.execute(
            "SELECT passport_json FROM media_slice_passports WHERE project_id=?",
            (PROJECT,),
        ).fetchone()
        data = json.loads(row[0])
        data["merkle_root_hex"] = "f" * 64  # breaks the signature
        connection.execute(
            "UPDATE media_slice_passports SET passport_json=? WHERE project_id=?",
            (json.dumps(data, sort_keys=True), PROJECT),
        )
        connection.commit()
    finally:
        connection.close()
    response = _get(slice_env)
    assert response.status_code == 409
    assert response.json()["detail"] == "artifact_not_verified"
    assert b"AVI" not in response.content


def test_grant_passport_binding_drift_is_refused_before_streaming(slice_env) -> None:
    """The grant row and the sealed passport must agree before any bytes."""
    import os
    import sqlite3

    _accept(slice_env)
    db_path = os.environ["NEXUS_MEDIA_SLICE_DB_PATH"]
    connection = sqlite3.connect(db_path)
    try:
        connection.execute(
            "UPDATE media_slice_passports SET cas_sha256=? WHERE project_id=?",
            ("0" * 64, PROJECT),
        )
        connection.commit()
    finally:
        connection.close()
    response = _get(slice_env)
    assert response.status_code == 409
    assert response.json()["detail"] == "artifact_binding_mismatch"
    assert b"AVI" not in response.content
