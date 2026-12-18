"""Regression: the federation endpoint must not run the heavy pipeline on the loop.

``execute_golden_pipeline`` is declared ``async`` but drives a synchronous, heavy
pipeline. It must offload that call (``asyncio.to_thread``) — exactly like its
queued sibling ``federation_golden_pipeline_job`` — so a single request cannot
block every other request on the event loop.

The probe below records the thread it runs on; the assertion fails if the pipeline
is ever invoked synchronously on the event-loop thread again.
"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from nexus_ai_agent.api.studio_federation import (
    FederationDiagnosticExecutor,
    execute_golden_pipeline,
)


class _ThreadProbe(Exception):
    """Sentinel raised by the probe so the test can read the worker thread id."""


class _FakeRequest:
    def __init__(self, tenant: str | None, executor: FederationDiagnosticExecutor) -> None:
        self._headers = {"x-nexus-tenant": tenant} if tenant is not None else {}
        self.app = SimpleNamespace(state=SimpleNamespace(federation_diagnostic_executor=executor))

    @property
    def headers(self):  # type: ignore[override]
        return self._headers


def test_pipeline_runs_off_the_event_loop_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    loop_thread = threading.get_ident()
    seen: dict[str, int] = {}

    def _probe(*args, **kwargs):
        seen["thread"] = threading.get_ident()
        raise _ThreadProbe()

    monkeypatch.setattr(
        "nexus_ai_agent.creative.federation.golden_pipelines.run_golden_media_pipeline_v1",
        _probe,
    )

    async def _invoke() -> None:
        executor = FederationDiagnosticExecutor(max_workers=1, shutdown_grace_seconds=1.0)
        try:
            with pytest.raises(HTTPException) as error:
                await execute_golden_pipeline(
                    _FakeRequest("tenant-nexus", executor),  # type: ignore[arg-type]
                    {
                        "pipeline": "NAGAR-GOLDEN-MEDIA-PIPELINE-V1",
                        "project_id": "proj-a",
                        "tenant_id": "tenant-nexus",
                    },
                )
            assert error.value.status_code == 500
        finally:
            await executor.shutdown()

    asyncio.run(_invoke())

    assert "thread" in seen, "the pipeline was never invoked"
    assert seen["thread"] != loop_thread, (
        "the pipeline ran on the event-loop thread; it must be offloaded with "
        "asyncio.to_thread so the loop is not starved"
    )
