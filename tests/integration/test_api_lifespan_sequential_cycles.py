"""task-283 — the API composition root across two sequential lifespans.

``InProcessJobQueue`` is a terminal instance: once ``shutdown`` has run its
publication fence is closed for good (``_publishing_closed``; see
``test_queue_ownership_publication_barrier.py``).  Ownership, by contrast, is
re-acquirable, so the same object can take the lock a second time.

The composition root must not confuse the two.  A second lifespan in one
process — a reload, an embedded app, two ``TestClient`` contexts — has to get a
*fresh* queue graph, because the cached one can never publish again.  Handing
the terminal instance back admits a job that can never reach ``COMPLETED``: the
publication step refuses with ``shutdown_in_progress`` and the caller is left
holding a job id that cannot settle.

The probe job is deterministic and needs no media binary: a handler that
returns a path, an always-ok verifier, and a publication that writes the bytes.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path

import pytest

import nexus_ai_agent.api.app as app_module
from nexus_ai_agent.adapters.in_process_job_queue import (
    ArtifactPublication,
    InProcessJobQueue,
)
from nexus_ai_agent.application.ports.job_queue import JobStatus
from nexus_ai_agent.jobs.verification import VerificationOutcome

JOB_TYPE = "lifespan_cycle_probe"
TERMINAL = {
    JobStatus.COMPLETED,
    JobStatus.FAILED_RETRYABLE,
    JobStatus.FAILED_TERMINAL,
}


def _ok_verifier(payload: dict[str, object], result: dict[str, object]) -> VerificationOutcome:
    return VerificationOutcome(ok=True, reason_code=None, summary={})


class _Publication:
    """The smallest real publication: writes the verified bytes."""

    def __init__(self, target: Path) -> None:
        self.target = target

    def publish(self, payload: dict[str, object], result: dict[str, object]) -> dict[str, object]:
        self.target.parent.mkdir(parents=True, exist_ok=True)
        self.target.write_bytes(b"published bytes")
        return {"artifact_path": str(self.target)}

    def retract(self, payload: dict[str, object], result: dict[str, object]) -> None:
        self.target.unlink(missing_ok=True)

    def as_publication(self) -> ArtifactPublication:
        return ArtifactPublication(publish=self.publish, retract=self.retract)


def _install_probe(queue: InProcessJobQueue, target: Path) -> None:
    async def handler(payload: dict[str, object]) -> dict[str, object]:
        return {"artifact_path": str(target)}

    queue.register_handler(JOB_TYPE, handler)
    queue.register_artifact_verifier(JOB_TYPE, _ok_verifier)
    queue.register_artifact_publication(JOB_TYPE, _Publication(target).as_publication())


async def _wait_terminal(queue: InProcessJobQueue, job_id: str, timeout: float = 15.0) -> JobStatus:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        status = await queue.get_status(job_id)
        if status in TERMINAL:
            return status
        await asyncio.sleep(0.01)
    raise AssertionError(f"job {job_id} never reached a terminal status")


async def _run_lifespan_cycle(
    app: object, target: Path, key: str
) -> tuple[InProcessJobQueue, JobStatus]:
    """One complete app lifespan: startup, one job, shutdown."""
    async with app_module._api_lifespan(app):  # type: ignore[arg-type]
        queue = app_module.get_creative_registry().queue
        _install_probe(queue, target)
        job_id = await queue.enqueue(job_type=JOB_TYPE, idempotency_key=key, payload={"n": 1})
        assert queue.owns_process_lock is True
        status = await _wait_terminal(queue, job_id)
    assert queue.owns_process_lock is False, "a completed lifespan must release ownership"
    return queue, status


@pytest.fixture()
def app_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    from nexus_ai_agent.config import settings as settings_module

    monkeypatch.setenv("NEXUS_DB_PATH", str(tmp_path / "app.sqlite3"))
    settings_module.get_settings.cache_clear()
    monkeypatch.setattr(app_module, "_creative_registry", None)
    yield tmp_path
    settings_module.get_settings.cache_clear()


def test_a_second_lifespan_executes_and_publishes(app_db: Path) -> None:
    """Two sequential lifespans: the second one must be able to finish a job."""
    first = app_db / "artifacts" / "cycle-1.mp4"
    second = app_db / "artifacts" / "cycle-2.mp4"

    async def scenario() -> None:
        first_queue, first_status = await _run_lifespan_cycle(app_module.app, first, "cycle-1")
        assert first_status is JobStatus.COMPLETED
        assert first.exists(), "the first lifespan published nothing"

        second_queue, second_status = await _run_lifespan_cycle(app_module.app, second, "cycle-2")
        assert second_status is JobStatus.COMPLETED, (
            f"the second lifespan admitted a job it could not finish: {second_status.value}"
        )
        assert second.exists(), "the second lifespan published nothing"
        assert second_queue is not first_queue, (
            "the composition root handed a shut-down queue to a second lifespan"
        )

    asyncio.run(scenario())
