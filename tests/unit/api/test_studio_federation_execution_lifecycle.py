"""Deterministic lifecycle tests for the bounded federation diagnostic workers."""

from __future__ import annotations

import asyncio
import logging
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from nexus_ai_agent.api import studio_federation as federation_api
from nexus_ai_agent.config.settings import Settings


def test_diagnostic_executor_settings_have_validated_bounds() -> None:
    settings = Settings(_env_file=None)
    assert settings.federation_diagnostic_workers == 2
    assert settings.federation_diagnostic_shutdown_grace_seconds == 5.0
    with pytest.raises(ValueError):
        Settings(_env_file=None, federation_diagnostic_workers=0)
    with pytest.raises(ValueError):
        Settings(_env_file=None, federation_diagnostic_workers=5)
    with pytest.raises(ValueError):
        Settings(_env_file=None, federation_diagnostic_shutdown_grace_seconds=60.1)
    # The executor re-checks the same bounds, so a test literal that the settings
    # model would have rejected cannot configure an out-of-contract pool.
    assert federation_api.FederationDiagnosticExecutor.from_settings(settings).in_flight == 0
    with pytest.raises(ValueError):
        federation_api.FederationDiagnosticExecutor(max_workers=0, shutdown_grace_seconds=1.0)
    with pytest.raises(ValueError):
        federation_api.FederationDiagnosticExecutor(max_workers=5, shutdown_grace_seconds=1.0)
    with pytest.raises(ValueError):
        federation_api.FederationDiagnosticExecutor(max_workers=1, shutdown_grace_seconds=60.1)


async def _wait_until(predicate: Any, *, timeout: float) -> bool:
    """Poll `predicate` off the event loop until it is true or `timeout` elapses."""
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


def _request(executor: federation_api.FederationDiagnosticExecutor) -> Any:
    return SimpleNamespace(
        headers={"x-nexus-tenant": "tenant-nexus"},
        app=SimpleNamespace(state=SimpleNamespace(federation_diagnostic_executor=executor)),
    )


def _body() -> dict[str, str]:
    return {
        "pipeline": "NAGAR-GOLDEN-MEDIA-PIPELINE-V1",
        "project_id": "proj-a",
        "tenant_id": "tenant-nexus",
    }


def _successful_result() -> Any:
    return SimpleNamespace(
        pipeline="NAGAR-GOLDEN-MEDIA-PIPELINE-V1",
        job_id="job-1",
        dag_digest="sha256:dag",
        report=SimpleNamespace(verdict=SimpleNamespace(value="PASS"), merkle_root="sha256:root"),
        bundle=SimpleNamespace(
            passport=SimpleNamespace(passport_digest="sha256:passport"),
            artifact_digest="sha256:artifact",
        ),
        node_digests={"node": "sha256:node"},
        telemetry={"stage": "done"},
    )


def test_cancelled_request_keeps_workspace_and_capacity_until_worker_finishes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def _exercise() -> None:
        executor = federation_api.FederationDiagnosticExecutor(
            max_workers=1, shutdown_grace_seconds=1.0
        )
        worker_started = threading.Event()
        release_worker = threading.Event()
        worker_finished = threading.Event()
        cleanup_finished = threading.Event()
        workspace_path: list[Path] = []
        real_mkdtemp = federation_api.tempfile.mkdtemp
        real_rmtree = federation_api.shutil.rmtree

        def _mkdtemp(*, prefix: str) -> str:
            created = Path(real_mkdtemp(prefix=prefix, dir=tmp_path))
            workspace_path.append(created)
            return str(created)

        def _blocking_pipeline(**_kwargs: object) -> Any:
            worker_started.set()
            assert release_worker.wait(timeout=5.0)
            worker_finished.set()
            return _successful_result()

        def _tracking_rmtree(path: str | Path, *args: object, **kwargs: object) -> None:
            real_rmtree(path, *args, **kwargs)
            if Path(path).name.startswith("nef-studio-golden-"):
                cleanup_finished.set()

        monkeypatch.setattr(federation_api.tempfile, "mkdtemp", _mkdtemp)
        monkeypatch.setattr(federation_api.shutil, "rmtree", _tracking_rmtree)
        monkeypatch.setattr(
            "nexus_ai_agent.creative.federation.golden_pipelines.run_golden_media_pipeline_v1",
            _blocking_pipeline,
        )
        try:
            request = asyncio.create_task(
                federation_api.execute_golden_pipeline(_request(executor), _body())
            )
            assert await asyncio.to_thread(worker_started.wait, 2.0)
            assert len(workspace_path) == 1 and workspace_path[0].is_dir()

            # Repeated cancellation must not return the admission permit or let
            # another endpoint (status) queue behind the blocked worker.
            request.cancel()
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
            assert workspace_path[0].is_dir()
            assert executor.in_flight == 1
            with pytest.raises(HTTPException) as saturated:
                await federation_api.federation_status(_request(executor))
            assert saturated.value.status_code == 503
            assert saturated.value.detail == "federation_executor_busy"
            assert worker_finished.is_set() is False

            release_worker.set()
            assert await asyncio.to_thread(cleanup_finished.wait, 2.0)
            assert worker_finished.is_set()
            assert not workspace_path[0].exists()
            # `cleanup_finished` fires inside rmtree, i.e. before the worker
            # returns and before `_worker_finished()` releases the permit: wait
            # for the completion this assertion is about instead of racing it.
            assert await _wait_until(lambda: executor.in_flight == 0, timeout=2.0)
            assert executor.in_flight == 0
            assert await executor.run(lambda: "capacity-released") == "capacity-released"
        finally:
            release_worker.set()
            await executor.shutdown()

    asyncio.run(_exercise())


def test_workspace_creation_failure_is_observable_and_private(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _exercise() -> None:
        executor = federation_api.FederationDiagnosticExecutor(
            max_workers=1, shutdown_grace_seconds=1.0
        )
        monkeypatch.setattr(
            federation_api.tempfile,
            "mkdtemp",
            lambda **_kwargs: (_ for _ in ()).throw(OSError("/private/path unavailable")),
        )
        try:
            with pytest.raises(HTTPException) as failure:
                await federation_api.execute_golden_pipeline(_request(executor), _body())
            assert failure.value.status_code == 400
            assert failure.value.detail == {"code": "INVALID_REQUEST"}
            assert "/private/path" not in str(failure.value.detail)
            assert executor.in_flight == 0
        finally:
            await executor.shutdown()

    asyncio.run(_exercise())


def test_setup_failure_cleans_workspace_and_returns_private_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def _exercise() -> None:
        executor = federation_api.FederationDiagnosticExecutor(
            max_workers=1, shutdown_grace_seconds=1.0
        )
        workspace_path: list[Path] = []
        real_mkdtemp = federation_api.tempfile.mkdtemp

        def _mkdtemp(*, prefix: str) -> str:
            created = Path(real_mkdtemp(prefix=prefix, dir=tmp_path))
            workspace_path.append(created)
            return str(created)

        def _keyring_failure() -> object:
            raise RuntimeError(f"secret setup failed under {tmp_path / 'private'}")

        monkeypatch.setattr(federation_api.tempfile, "mkdtemp", _mkdtemp)
        monkeypatch.setattr(
            "nexus_ai_agent.creative.federation.self_check.self_check_keyring",
            _keyring_failure,
        )
        try:
            with pytest.raises(HTTPException) as failure:
                await federation_api.execute_golden_pipeline(_request(executor), _body())
            assert failure.value.status_code == 500
            assert failure.value.detail == {"code": "GOLDEN_PIPELINE_FAILED"}
            assert str(tmp_path) not in str(failure.value.detail)
            assert len(workspace_path) == 1
            assert not workspace_path[0].exists()
            assert executor.in_flight == 0
        finally:
            await executor.shutdown()

    asyncio.run(_exercise())


def test_success_keeps_response_compatible_and_never_publishes_workspace_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def _exercise() -> None:
        executor = federation_api.FederationDiagnosticExecutor(
            max_workers=1, shutdown_grace_seconds=1.0
        )
        workspace_path: list[Path] = []
        real_mkdtemp = federation_api.tempfile.mkdtemp

        def _mkdtemp(*, prefix: str) -> str:
            created = Path(real_mkdtemp(prefix=prefix, dir=tmp_path))
            workspace_path.append(created)
            return str(created)

        monkeypatch.setattr(federation_api.tempfile, "mkdtemp", _mkdtemp)
        monkeypatch.setattr(
            "nexus_ai_agent.creative.federation.golden_pipelines.run_golden_media_pipeline_v1",
            lambda **_kwargs: _successful_result(),
        )
        try:
            response = await federation_api.execute_golden_pipeline(_request(executor), _body())
            assert set(response) == {
                "pipeline",
                "job_id",
                "dag_digest",
                "verdict",
                "passport_digest",
                "artifact_digest",
                "merkle_root",
                "node_digests",
                "telemetry",
                "signing_key_id",
            }
            assert response["verdict"] == "PASS"
            assert response["signing_key_id"] == "nagar-self-check"
            assert "artifact_url" not in response
            assert "workspace" not in response
            assert str(tmp_path) not in repr(response)
            assert len(workspace_path) == 1 and not workspace_path[0].exists()
        finally:
            await executor.shutdown()

    asyncio.run(_exercise())


def test_cleanup_failure_is_logged_and_cannot_return_success(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async def _exercise() -> None:
        executor = federation_api.FederationDiagnosticExecutor(
            max_workers=1, shutdown_grace_seconds=1.0
        )
        workspace_path: list[Path] = []
        real_mkdtemp = federation_api.tempfile.mkdtemp
        real_rmtree = federation_api.shutil.rmtree

        def _mkdtemp(*, prefix: str) -> str:
            created = Path(real_mkdtemp(prefix=prefix, dir=tmp_path))
            workspace_path.append(created)
            return str(created)

        def _fail_cleanup(*_args: object, **_kwargs: object) -> None:
            raise OSError("private workspace path cleanup failed")

        monkeypatch.setattr(federation_api.tempfile, "mkdtemp", _mkdtemp)
        monkeypatch.setattr(federation_api.shutil, "rmtree", _fail_cleanup)
        monkeypatch.setattr(
            "nexus_ai_agent.creative.federation.golden_pipelines.run_golden_media_pipeline_v1",
            lambda **_kwargs: _successful_result(),
        )
        try:
            with caplog.at_level(logging.ERROR):
                with pytest.raises(HTTPException) as failure:
                    await federation_api.execute_golden_pipeline(_request(executor), _body())
            assert failure.value.status_code == 400
            assert failure.value.detail == {"code": "INVALID_REQUEST"}
            assert any(
                "api failure GOLDEN_PIPELINE_FAILED" in record.message for record in caplog.records
            )
            assert len(workspace_path) == 1 and workspace_path[0].exists()
            assert executor.in_flight == 0
        finally:
            monkeypatch.setattr(federation_api.shutil, "rmtree", real_rmtree)
            for workspace in workspace_path:
                real_rmtree(workspace, ignore_errors=True)
            await executor.shutdown()

    asyncio.run(_exercise())


def test_executor_is_bounded_fail_fast_and_releases_after_exceptions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _exercise() -> None:
        executor = federation_api.FederationDiagnosticExecutor(
            max_workers=2, shutdown_grace_seconds=1.0
        )
        both_started = threading.Barrier(3)
        release_workers = threading.Event()

        def _blocked(value: int) -> int:
            both_started.wait(timeout=3.0)
            assert release_workers.wait(timeout=3.0)
            return value

        first = asyncio.create_task(executor.run(_blocked, 1))
        second = asyncio.create_task(executor.run(_blocked, 2))
        try:
            await asyncio.to_thread(both_started.wait, 3.0)
            with pytest.raises(federation_api.FederationExecutorUnavailable):
                await executor.run(lambda: 3)
            assert executor.in_flight == 2
            release_workers.set()
            assert sorted(await asyncio.gather(first, second)) == [1, 2]
            assert executor.in_flight == 0

            with pytest.raises(ValueError, match="worker failed"):
                await executor.run(lambda: (_ for _ in ()).throw(ValueError("worker failed")))
            assert await executor.run(lambda: "next") == "next"

            original_submit = executor._pool.submit
            monkeypatch.setattr(
                executor._pool,
                "submit",
                lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("submit failed")),
            )
            with pytest.raises(RuntimeError, match="submit failed"):
                await executor.run(lambda: None)
            assert executor.in_flight == 0
            monkeypatch.setattr(executor._pool, "submit", original_submit)
            assert await executor.run(lambda: "permit-restored") == "permit-restored"
        finally:
            release_workers.set()
            await executor.shutdown()

    asyncio.run(_exercise())


def test_shutdown_closes_admission_and_reports_running_worker(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def _exercise() -> None:
        executor = federation_api.FederationDiagnosticExecutor(
            max_workers=1, shutdown_grace_seconds=0.01
        )
        started = threading.Event()
        release = threading.Event()

        def _worker() -> str:
            started.set()
            assert release.wait(timeout=3.0)
            return "done"

        work = asyncio.create_task(executor.run(_worker))
        assert await asyncio.to_thread(started.wait, 2.0)
        try:
            with caplog.at_level(logging.ERROR):
                closing = asyncio.create_task(executor.shutdown())
                await asyncio.sleep(0)
                assert executor.is_closing
                with pytest.raises(federation_api.FederationExecutorUnavailable):
                    await executor.run(lambda: "rejected-during-shutdown")
                await closing
            assert executor.is_closing
            assert executor.in_flight == 1
            assert any(
                "workers_still_running=1" in record.message and "not terminated" in record.message
                for record in caplog.records
            )
            with pytest.raises(federation_api.FederationExecutorUnavailable):
                await executor.run(lambda: "rejected")
            release.set()
            assert await work == "done"
            assert executor.in_flight == 0
            await executor.shutdown()
        finally:
            release.set()
            if not work.done():
                await work
            await executor.shutdown()

    asyncio.run(_exercise())


def test_status_sanitizes_internal_failure_details_without_changing_schema(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def _exercise() -> None:
        executor = federation_api.FederationDiagnosticExecutor(
            max_workers=1, shutdown_grace_seconds=1.0
        )
        private_path = "/private/workspace/secret"
        report = SimpleNamespace(
            ok=False,
            to_jcs_dict=lambda: {
                "ok": False,
                "verdict": "BLOCKED",
                "checks": ["registry:engines=0", f"error:OSError:{private_path}"],
                "details": {"error": f"OSError: {private_path}"},
            },
        )
        monkeypatch.setattr(
            "nexus_ai_agent.creative.federation.self_check.run_federation_self_check",
            lambda **_kwargs: report,
        )
        try:
            with caplog.at_level(logging.ERROR, logger=federation_api.__name__):
                response = await federation_api.federation_status(_request(executor))
            assert set(response) == {"pipeline", "ok", "verdict", "checks", "details"}
            assert response["details"] == {"error": "self_check_failed"}
            assert response["checks"] == [
                "registry:engines=0",
                "error:self_check_failed",
            ]
            assert private_path not in repr(response)
            # The self-check catches its own failures, so this log record is the
            # only surviving copy of the cause: it must reach the server log.
            assert any(
                "federation self-check failed" in record.getMessage()
                and private_path in record.getMessage()
                for record in caplog.records
            )
        finally:
            await executor.shutdown()

    asyncio.run(_exercise())


def test_status_uses_same_bounded_executor_without_blocking_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _exercise() -> None:
        executor = federation_api.FederationDiagnosticExecutor(
            max_workers=1, shutdown_grace_seconds=1.0
        )
        started = threading.Event()
        release = threading.Event()
        report = SimpleNamespace(to_jcs_dict=lambda: {"ok": True, "verdict": "PASS"})

        def _blocked_self_check(**_kwargs: object) -> Any:
            started.set()
            assert release.wait(timeout=3.0)
            return report

        monkeypatch.setattr(
            "nexus_ai_agent.creative.federation.self_check.run_federation_self_check",
            _blocked_self_check,
        )
        try:
            status = asyncio.create_task(federation_api.federation_status(_request(executor)))
            assert await asyncio.to_thread(started.wait, 2.0)
            # A loop callback runs while the self-check is still blocked in a worker.
            marker = asyncio.Event()
            asyncio.get_running_loop().call_soon(marker.set)
            await asyncio.wait_for(marker.wait(), timeout=0.2)
            with pytest.raises(HTTPException) as saturated:
                await federation_api.execute_golden_pipeline(_request(executor), _body())
            assert saturated.value.status_code == 503
            release.set()
            response = await status
            assert response == {
                "pipeline": "NAGAR-GOLDEN-MEDIA-PIPELINE-V1",
                "ok": True,
                "verdict": "PASS",
            }
        finally:
            release.set()
            await executor.shutdown()

    asyncio.run(_exercise())
