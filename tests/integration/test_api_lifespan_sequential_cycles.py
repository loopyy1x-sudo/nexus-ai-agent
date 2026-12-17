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


async def _retired_graph_settles_nothing(queue: InProcessJobQueue, index: int) -> None:
    """A shut-down graph must not settle a job, whatever it accepts.

    The key and the job type are unique per cycle: a shared key would be
    deduplicated against the earlier cycle's row, and the probe job type carries
    no handler or publication, so the probe cannot touch the artifacts the live
    cycles published. Publication is only reachable on the way to ``COMPLETED``,
    so "not ``COMPLETED``" is the structural form of "published nothing" — the
    artifact directory is asserted exactly afterwards.
    """
    try:
        job_id = await queue.enqueue(
            job_type=f"{JOB_TYPE}_retired",
            idempotency_key=f"after-shutdown-{index}",
            payload={"n": index},
        )
    except Exception:
        return  # refusing the enqueue outright is the strongest answer
    status = await _wait_terminal(queue, job_id)
    assert status is not JobStatus.COMPLETED, (
        f"the graph retired after cycle {index} settled a job after shutdown"
    )


@pytest.mark.parametrize("cycles", [2, 3, 4])
def test_sequential_lifespans_execute_and_publish(app_db: Path, cycles: int) -> None:
    """Every lifespan cycle must get a fresh graph and settle its own job.

    Three cycles is the smallest count that can distinguish "the second cycle
    works" from "the graph alternates", and four proves the terminal-fence
    behaviour does not drift with repetition.
    """

    async def scenario() -> None:
        retired: list[InProcessJobQueue] = []
        for index in range(cycles):
            target = app_db / "artifacts" / f"cycle-{index}.mp4"
            queue, status = await _run_lifespan_cycle(app_module.app, target, f"cycle-{index}")
            assert status is JobStatus.COMPLETED, (
                f"cycle {index} admitted a job it could not finish: {status.value}"
            )
            assert target.exists(), f"cycle {index} published nothing"
            assert all(queue is not previous for previous in retired), (
                "the composition root handed a shut-down queue to a later lifespan"
            )
            assert queue.shutdown_complete is True
            assert queue.owns_process_lock is False
            await _retired_graph_settles_nothing(queue, index)
            retired.append(queue)

        published = sorted(path.name for path in (app_db / "artifacts").iterdir())
        assert published == [f"cycle-{index}.mp4" for index in range(cycles)], (
            f"a retired graph published an extra artifact: {published}"
        )

    asyncio.run(scenario())
