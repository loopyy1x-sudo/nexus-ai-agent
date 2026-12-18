"""Integration contract for the in-process durable job queue."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from nexus_ai_agent.adapters.in_process_job_queue import (
    ArtifactPublication,
    InProcessJobQueue,
    JobCompletion,
)
from nexus_ai_agent.application.ports.job_queue import JobStatus
from nexus_ai_agent.jobs.creative_passport import attempt_id as creative_attempt_id
from nexus_ai_agent.jobs.verification import VerificationOutcome
from nexus_ai_agent.worker import (
    extract_pdf_text,
    generate_story_job,
    process_pdf_job,
)

FIXTURES = Path(__file__).parents[1] / "fixtures"


async def _wait_for_status(
    queue: InProcessJobQueue,
    job_id: str,
    expected: JobStatus,
    *,
    timeout: float = 2.0,
) -> None:
    async def _poll() -> None:
        while await queue.get_status(job_id) != expected:
            await asyncio.sleep(0.01)

    await asyncio.wait_for(_poll(), timeout=timeout)


def test_queue_schema_isolated_to_owned_table(tmp_path: Path) -> None:
    queue_db = tmp_path / "jobs.sqlite3"
    InProcessJobQueue(queue_db)

    with sqlite3.connect(queue_db) as connection:
        tables = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()

    assert {row[0] for row in tables} == {
        "nexus_job_queue",
        "nexus_attempt_leases",
        "provenance_outbox",
    }


@pytest.mark.asyncio
async def test_in_memory_job_queue_execution() -> None:
    queue = InProcessJobQueue(":memory:")

    async def handler(payload: dict[str, object]) -> dict[str, object]:
        return {"value": payload["value"]}

    queue.register_handler("memory", handler)
    job_id = await queue.enqueue(
        job_type="memory",
        idempotency_key="memory-1",
        payload={"value": 7},
    )

    await _wait_for_status(queue, job_id, JobStatus.COMPLETED)
    assert await queue.get_result(job_id) == {"value": 7}


@pytest.mark.asyncio
async def test_in_process_job_queue_execution(tmp_path: Path) -> None:
    queue = InProcessJobQueue(tmp_path / "jobs.sqlite3")

    async def handler(payload: dict[str, object]) -> dict[str, object]:
        return {"echo": payload["value"]}

    queue.register_handler("echo", handler)
    job_id = await queue.enqueue(
        job_type="echo",
        idempotency_key="echo-1",
        payload={"value": "completed in process"},
    )

    await _wait_for_status(queue, job_id, JobStatus.COMPLETED)
    assert await queue.get_result(job_id) == {"echo": "completed in process"}


@pytest.mark.asyncio
async def test_job_queue_persistence_across_adapter_restart(tmp_path: Path) -> None:
    db_path = tmp_path / "jobs.sqlite3"
    first_queue = InProcessJobQueue(db_path)

    async def handler(payload: dict[str, object]) -> dict[str, object]:
        return {"value": payload["value"]}

    first_queue.register_handler("persist", handler)
    job_id = await first_queue.enqueue(
        job_type="persist",
        idempotency_key="persist-1",
        payload={"value": 42},
    )
    await _wait_for_status(first_queue, job_id, JobStatus.COMPLETED)

    # A new adapter instance represents a process restart. The completed row
    # and result must remain available without an external broker.
    second_queue = InProcessJobQueue(db_path)
    assert await second_queue.get_status(job_id) is JobStatus.COMPLETED
    assert await second_queue.get_result(job_id) == {"value": 42}


@pytest.mark.asyncio
async def test_job_queue_resumes_unfinished_rows(tmp_path: Path) -> None:
    """Startup recovery reclaims an in-flight row that carries *valid*
    queue-owned liveness evidence.

    Under the heartbeat contract a row is only reclaimable at startup when its
    heartbeat is a proven, canonical UTC fact (the exclusive-sidecar contract:
    after a restart the new process is the sole owner).  The seeded row models
    a worker that was alive — a minted attempt and a real heartbeat written by
    its reservation — before the process restarted; its age is irrelevant.
    """
    db_path = tmp_path / "jobs.sqlite3"
    InProcessJobQueue(db_path)
    job_id = "unfinished-job"

    with sqlite3.connect(db_path) as connection:
        connection.execute(
            """
            INSERT INTO nexus_job_queue
                (id, job_type, idempotency_key, payload_json, status, created_at,
                 attempt, started_at, heartbeat_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                "resume",
                "resume-1",
                '{"value": 99}',
                "processing",
                "2026-01-01",
                1,
                "2026-01-01T00:00:00+00:00",
                "2026-01-01T00:00:00+00:00",
            ),
        )

    queue = InProcessJobQueue(db_path)

    async def handler(payload: dict[str, object]) -> dict[str, object]:
        return {"value": payload["value"]}

    queue.register_handler("resume", handler)
    assert await queue.resume_pending() == [job_id]
    await _wait_for_status(queue, job_id, JobStatus.COMPLETED)
    assert await queue.get_result(job_id) == {"value": 99}


@pytest.mark.asyncio
async def test_job_queue_refuses_legacy_row_without_heartbeat(tmp_path: Path) -> None:
    """Startup recovery is fail-closed: a legacy in-flight row with no
    queue-owned heartbeat is UNKNOWN liveness, never proof of death.

    The row carries a minted attempt (attempt=1) and an old ``started_at``;
    without a valid heartbeat the startup sweep must refuse to take it over,
    regardless of age.  This is the heartbeat contract's upgrade guarantee:
    legacy rows are not automatically recovered on ``started_at`` age alone,
    and the row is preserved untouched for authorized operator recovery.
    """
    db_path = tmp_path / "jobs.sqlite3"
    InProcessJobQueue(db_path)
    job_id = "legacy-no-heartbeat"

    with sqlite3.connect(db_path) as connection:
        connection.execute(
            """
            INSERT INTO nexus_job_queue
                (id, job_type, idempotency_key, payload_json, status, created_at,
                 attempt, started_at, heartbeat_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                "resume",
                "resume-legacy",
                '{"value": 99}',
                "processing",
                "2000-01-01",
                1,
                "2000-01-01T00:00:00+00:00",
                None,
            ),
        )

    queue = InProcessJobQueue(db_path)

    async def handler(payload: dict[str, object]) -> dict[str, object]:
        return {"value": payload["value"]}

    queue.register_handler("resume", handler)
    # UNKNOWN heartbeat refuses automatic startup recovery.
    assert await queue.resume_pending() == []

    # The row is preserved untouched for authorized operator recovery.
    row = (
        sqlite3.connect(db_path)
        .execute(
            "SELECT status, attempt, heartbeat_at FROM nexus_job_queue WHERE id = ?",
            (job_id,),
        )
        .fetchone()
    )
    assert row is not None
    assert row[0] == "processing"
    assert row[1] == 1
    assert row[2] is None


@pytest.mark.asyncio
async def test_resume_pending_jobs_requeues_only_pending_rows(tmp_path: Path) -> None:
    """D1: the operator entry point claims ``pending`` rows, never ``processing``."""
    db_path = tmp_path / "jobs.sqlite3"
    InProcessJobQueue(db_path)
    pending_id = "pending-job"
    processing_id = "busy-job"
    with sqlite3.connect(db_path) as connection:
        for job_id, status, started_at in (
            (pending_id, "pending", None),
            (processing_id, "processing", "2026-01-01T00:00:00+00:00"),
        ):
            connection.execute(
                """
                INSERT INTO nexus_job_queue
                    (id, job_type, idempotency_key, payload_json, status, created_at, started_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    "echo",
                    f"seed-{job_id}",
                    '{"value": 1}',
                    status,
                    "2026-01-01",
                    started_at,
                ),
            )

    queue = InProcessJobQueue(db_path)

    async def handler(payload: dict[str, object]) -> dict[str, object]:
        return {"value": payload["value"]}

    queue.register_handler("echo", handler)
    resumed = await queue.resume_pending_jobs()

    assert resumed == [pending_id]
    await _wait_for_status(queue, pending_id, JobStatus.COMPLETED)
    # The processing row belongs to a (hypothetical) live owner process and
    # must not be claimed, re-run, or duplicated here.
    row = (
        sqlite3.connect(db_path)
        .execute("SELECT status FROM nexus_job_queue WHERE id = ?", (processing_id,))
        .fetchone()
    )
    assert row is not None
    assert row[0] == "processing"


def _job_completion_log(log: list[JobCompletion]) -> Any:
    async def hook(completion: JobCompletion) -> None:
        log.append(completion)

    return hook


@pytest.mark.asyncio
async def test_completion_hook_fires_on_terminal_states(tmp_path: Path) -> None:
    """D4: the queue notifies the injected hook on completed AND failed."""
    log: list[JobCompletion] = []
    queue = InProcessJobQueue(tmp_path / "jobs.sqlite3", on_job_finished=_job_completion_log(log))

    async def ok(payload: dict[str, object]) -> dict[str, object]:
        return {"echo": payload["value"]}

    async def boom(payload: dict[str, object]) -> dict[str, object]:
        raise RuntimeError(f"bad payload: {payload['value']}")

    queue.register_handler("ok", ok)
    queue.register_handler("boom", boom)
    ok_id = await queue.enqueue(
        job_type="ok", idempotency_key="ok-1", payload={"value": 1, "chat_id": 42}
    )
    failed_id = await queue.enqueue(
        job_type="boom", idempotency_key="boom-1", payload={"value": "x", "chat_id": 42}
    )

    await _wait_for_status(queue, ok_id, JobStatus.COMPLETED)
    # an unexpected RuntimeError escaping the handler is classified RETRYABLE
    # (worker-crash class, task-181) — the precise durable status.
    await _wait_for_status(queue, failed_id, JobStatus.FAILED_RETRYABLE)
    # `enqueue` schedules one task per job, so the two jobs run concurrently and
    # the *order* of the notifications is a scheduling accident (it flips under
    # full-suite load). The contract is per job: each terminal state notifies
    # exactly once, with its own payload/result/error.
    assert len(log) == 2, f"expected one notification per terminal job, got {log}"
    by_job = {completion.job_id: completion for completion in log}
    assert set(by_job) == {ok_id, failed_id}, f"hook fired for the wrong jobs: {log}"
    completed, failed = by_job[ok_id], by_job[failed_id]
    assert completed.status is JobStatus.COMPLETED
    assert failed.status is JobStatus.FAILED_RETRYABLE
    assert completed.result == {"echo": 1}
    assert completed.payload == {"value": 1, "chat_id": 42}
    assert completed.error is None
    assert failed.result is None
    assert failed.error == "bad payload: x"


@pytest.mark.asyncio
async def test_completion_hook_is_fail_safe(tmp_path: Path) -> None:
    """D4: a broken notifier never corrupts the durable job state."""

    async def broken_hook(completion: JobCompletion) -> None:
        raise RuntimeError(f"telegram down (job {completion.job_id})")

    queue = InProcessJobQueue(tmp_path / "jobs.sqlite3", on_job_finished=broken_hook)

    async def handler(payload: dict[str, object]) -> dict[str, object]:
        return {"value": payload["value"]}

    queue.register_handler("ok", handler)
    job_id = await queue.enqueue(job_type="ok", idempotency_key="ok-1", payload={"value": 99})

    await _wait_for_status(queue, job_id, JobStatus.COMPLETED)
    assert await queue.get_result(job_id) == {"value": 99}


@pytest.mark.asyncio
async def test_job_queue_idempotency_returns_original_job(tmp_path: Path) -> None:
    queue = InProcessJobQueue(tmp_path / "jobs.sqlite3")
    calls = 0

    async def handler(payload: dict[str, object]) -> dict[str, object]:
        nonlocal calls
        calls += 1
        return {"value": payload["value"]}

    queue.register_handler("idempotent", handler)
    first = await queue.enqueue(
        job_type="idempotent",
        idempotency_key="same-key",
        payload={"value": 1},
    )
    second = await queue.enqueue(
        job_type="idempotent",
        idempotency_key="same-key",
        payload={"value": 2},
    )

    assert second == first
    await _wait_for_status(queue, first, JobStatus.COMPLETED)
    assert calls == 1
    assert await queue.get_result(first) == {"value": 1}


@pytest.mark.asyncio
async def test_job_queue_failure_is_persisted(tmp_path: Path) -> None:
    queue = InProcessJobQueue(tmp_path / "jobs.sqlite3")

    async def failing_handler(payload: dict[str, object]) -> dict[str, object]:
        raise RuntimeError(f"bad payload: {payload['value']}")

    queue.register_handler("failure", failing_handler)
    job_id = await queue.enqueue(
        job_type="failure",
        idempotency_key="failure-1",
        payload={"value": "boom"},
    )

    await _wait_for_status(queue, job_id, JobStatus.FAILED_RETRYABLE)
    assert await queue.get_result(job_id) is None

    with sqlite3.connect(tmp_path / "jobs.sqlite3") as connection:
        row = connection.execute(
            "SELECT error FROM nexus_job_queue WHERE id = ?", (job_id,)
        ).fetchone()
    assert row is not None
    assert row[0] == "bad payload: boom"


@pytest.mark.asyncio
async def test_pdf_job_extracts_text_with_pypdf(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    pytest.importorskip("pypdf")
    captured: dict[str, Any] = {}

    class FakeRag:
        def __init__(self) -> None:
            pass

        async def add_document(self, user_id: int, text: str, metadata: dict[str, object]) -> None:
            captured.update(user_id=user_id, text=text, metadata=metadata)

    fake_rag_module = types.ModuleType("nexus_ai_agent.features.rag")
    fake_rag_module.AdvancedRAGEngine = FakeRag  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "nexus_ai_agent.features.rag", fake_rag_module)
    source = tmp_path / "document.pdf"
    source.write_bytes((FIXTURES / "minimal.pdf").read_bytes())
    queue = InProcessJobQueue(tmp_path / "jobs.sqlite3")

    queue.register_handler("pdf_extract", process_pdf_job)
    job_id = await queue.enqueue(
        job_type="pdf_extract",
        idempotency_key="pdf-1",
        payload={
            "user_id": 7,
            "chat_id": 555,
            "file_path": str(source),
            "file_id": "file-7",
        },
    )

    await _wait_for_status(queue, job_id, JobStatus.COMPLETED)
    # task-180 (GAP-B): the result dialect grew the artifact claim, and the
    # job only completes because the queue independently re-measured the
    # persisted extracted-text artifact (default registry).
    result = await queue.get_result(job_id)
    assert result is not None
    assert result["message"] == "Successfully processed file-7"
    extracted = tmp_path / "document.extracted.txt"
    assert result["artifact_path"] == str(extracted)
    assert extracted.read_text(encoding="utf-8") == "Hello NEXUS job queue"
    verification = result["artifact_verification"]
    assert isinstance(verification, dict)
    assert verification["status"] == "verified"
    physical_identity = verification["physical_identity"]
    assert isinstance(physical_identity, dict)
    assert physical_identity["sha256"] == result["content_sha256"]
    assert captured == {
        "user_id": 7,
        "text": "Hello NEXUS job queue",
        "metadata": {"file_id": "file-7"},
    }


@pytest.mark.asyncio
async def test_extract_pdf_text_reads_text_layer(tmp_path: Path) -> None:
    pytest.importorskip("pypdf")
    source = tmp_path / "doc.pdf"
    source.write_bytes((FIXTURES / "minimal.pdf").read_bytes())

    assert await extract_pdf_text(str(source)) == "Hello NEXUS job queue"


@pytest.mark.asyncio
async def test_extract_pdf_text_without_pypdf_fails_clearly(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    source = tmp_path / "binary.pdf"
    source.write_bytes(b"%PDF-1.4 definitely not utf-8 text \x00\x01\x02")

    monkeypatch.setitem(sys.modules, "pypdf", None)
    with pytest.raises(RuntimeError, match=r"pip install pypdf"):
        await extract_pdf_text(str(source))


@pytest.mark.asyncio
async def test_pdf_job_without_pypdf_persists_clear_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    source = tmp_path / "binary.pdf"
    source.write_bytes(b"%PDF-1.4 not readable as utf-8 \x00\x01\x02")
    queue = InProcessJobQueue(tmp_path / "jobs.sqlite3")
    queue.register_handler("pdf_extract", process_pdf_job)

    monkeypatch.setitem(sys.modules, "pypdf", None)
    job_id = await queue.enqueue(
        job_type="pdf_extract",
        idempotency_key="pdf-missing-dep",
        payload={"user_id": 1, "file_path": str(source), "file_id": "file-x"},
    )

    # missing dependency is classified RETRYABLE (installing pypdf makes the
    # identical job succeed — task-181 classification table).
    await _wait_for_status(queue, job_id, JobStatus.FAILED_RETRYABLE)
    row = (
        sqlite3.connect(tmp_path / "jobs.sqlite3")
        .execute("SELECT error FROM nexus_job_queue WHERE id = ?", (job_id,))
        .fetchone()
    )
    assert row is not None
    assert "pip install pypdf" in str(row[0])


@pytest.mark.asyncio
async def test_story_job_executes_through_in_process_queue(tmp_path: Path) -> None:
    output = tmp_path / "story.png"

    queue = InProcessJobQueue(tmp_path / "jobs.sqlite3")
    queue.register_handler("story", generate_story_job)
    job_id = await queue.enqueue(
        job_type="story",
        idempotency_key="story-1",
        payload={"user_id": 9, "text": "Hello", "output_path": str(output)},
    )

    await _wait_for_status(queue, job_id, JobStatus.COMPLETED)
    # task-180 (GAP-C): completion now requires the queue's independent
    # re-measurement of the rendered PNG (default registry verifier).
    result = await queue.get_result(job_id)
    assert result is not None
    assert result["output_path"] == str(output)
    assert output.is_file()
    assert output.stat().st_size > 0
    verification = result["artifact_verification"]
    assert isinstance(verification, dict)
    assert verification["status"] == "verified"
    probe = verification["probe"]
    assert isinstance(probe, dict)
    assert probe["format"] == "PNG"


def _insert_queue_row(
    db_path: Path,
    *,
    job_id: str,
    status: str,
    started_at: str | None,
    created_at: str = "2026-01-01T00:00:00+00:00",
) -> None:
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            "INSERT INTO nexus_job_queue"
            " (id, job_type, idempotency_key, payload_json, status, created_at, started_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (job_id, "invariant", f"key-{job_id}", "{}", status, created_at, started_at),
        )
        connection.commit()


def test_inflight_rows_cannot_be_inserted_without_started_at(tmp_path: Path) -> None:
    db_path = tmp_path / "jobs.sqlite3"
    InProcessJobQueue(db_path)

    for status in ("processing", "verifying"):
        with pytest.raises(sqlite3.IntegrityError, match="non-empty started_at"):
            _insert_queue_row(db_path, job_id=f"bad-{status}", status=status, started_at=None)
        with pytest.raises(sqlite3.IntegrityError, match="non-empty started_at"):
            _insert_queue_row(db_path, job_id=f"blank-{status}", status=status, started_at="   ")
        with pytest.raises(sqlite3.IntegrityError, match="non-empty started_at"):
            _insert_queue_row(
                db_path,
                job_id=f"noncanonical-{status}",
                status=status,
                started_at="not-a-timestamp",
            )

    _insert_queue_row(
        db_path,
        job_id="good-processing",
        status="processing",
        started_at="2026-01-01T00:00:01+00:00",
    )
    with sqlite3.connect(db_path) as connection:
        assert (
            connection.execute(
                "SELECT started_at FROM nexus_job_queue WHERE id = 'good-processing'"
            ).fetchone()[0]
            == "2026-01-01T00:00:01+00:00"
        )


def test_inflight_transition_and_started_at_nulling_are_rejected(tmp_path: Path) -> None:
    db_path = tmp_path / "jobs.sqlite3"
    InProcessJobQueue(db_path)
    _insert_queue_row(db_path, job_id="pending-row", status="pending", started_at=None)

    with (
        sqlite3.connect(db_path) as connection,
        pytest.raises(sqlite3.IntegrityError, match="non-empty started_at"),
    ):
        connection.execute(
            "UPDATE nexus_job_queue SET status = 'processing' WHERE id = 'pending-row'"
        )
        connection.commit()

    _insert_queue_row(
        db_path, job_id="valid-row", status="processing", started_at="2026-01-01T00:00:01+00:00"
    )
    with (
        sqlite3.connect(db_path) as connection,
        pytest.raises(sqlite3.IntegrityError, match="non-empty started_at"),
    ):
        connection.execute("UPDATE nexus_job_queue SET started_at = NULL WHERE id = 'valid-row'")
        connection.commit()


def test_inflight_started_at_trigger_is_idempotent_on_upgrade(tmp_path: Path) -> None:
    db_path = tmp_path / "jobs.sqlite3"
    InProcessJobQueue(db_path)
    InProcessJobQueue(db_path)

    with sqlite3.connect(db_path) as connection:
        triggers = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'trigger'"
            " AND name LIKE 'nexus_job_queue_inflight_started_at_%'"
        ).fetchall()
    assert {row[0] for row in triggers} == {
        "nexus_job_queue_inflight_started_at_insert",
        "nexus_job_queue_inflight_started_at_update",
    }


@pytest.mark.asyncio
async def test_legacy_inflight_row_without_started_at_remains_fail_closed(
    tmp_path: Path,
) -> None:
    """A pre-existing corrupt in-flight row is preserved, never silently repaired.

    The trigger blocks *new* corrupt writes; an upgraded sidecar can still
    contain a row written by an older schema.  Startup recovery must refuse it
    (no heartbeat, no proof of liveness) and leave the row untouched for an
    authorized operator.
    """
    db_path = tmp_path / "jobs.sqlite3"
    InProcessJobQueue(db_path)
    job_id = "legacy-null-started-at"
    with sqlite3.connect(db_path) as connection:
        connection.execute("DROP TRIGGER nexus_job_queue_inflight_started_at_insert")
        connection.execute("DROP TRIGGER nexus_job_queue_inflight_started_at_update")
        connection.execute(
            "INSERT INTO nexus_job_queue"
            " (id, job_type, idempotency_key, payload_json, status, created_at,"
            "  attempt, started_at, heartbeat_at)"
            " VALUES (?, ?, ?, ?, 'processing', '2000-01-01', 1, NULL, NULL)",
            (job_id, "resume", "legacy-null", "{}"),
        )

    queue = InProcessJobQueue(db_path)
    assert await queue.resume_pending() == []
    row = (
        sqlite3.connect(db_path)
        .execute(
            "SELECT status, started_at, heartbeat_at FROM nexus_job_queue WHERE id = ?",
            (job_id,),
        )
        .fetchone()
    )
    assert row == ("processing", None, None)


@pytest.mark.asyncio
async def test_confirm_context_is_queue_minted_and_never_leaks(tmp_path: Path) -> None:
    """Confirm sees queue-minted fencing identity; the context copy never
    reaches the durable result, while mutations of shared nested objects
    made during confirm DO persist (the durable binding carrier contract)."""
    db_path = tmp_path / "confirm_identity.sqlite3"
    queue = InProcessJobQueue(db_path)
    artifact = tmp_path / "confirm-probe.bin"
    artifact.write_bytes(b"confirm-identity-bytes")
    digest = "sha256:" + hashlib.sha256(b"confirm-identity-bytes").hexdigest()
    captured: dict[str, object] = {}

    async def handler(payload: dict[str, object]) -> dict[str, object]:
        return {
            "artifact_path": str(artifact),
            "sha256": digest,
            "size_bytes": artifact.stat().st_size,
            "artifact_binding": {
                "artifact_id": digest,
                "project_id": "confirm-probe-project",
            },
        }

    def verifier(payload: dict[str, object], result: dict[str, object]) -> VerificationOutcome:
        return VerificationOutcome(ok=True, reason_code=None, summary={"status": "verified"})

    def publish(payload: dict[str, object], result: dict[str, object]) -> dict[str, object]:
        # A publication returns a PATCH merged over the clean result; returning
        # the queue-minted context would leak _queue_* bookkeeping (including
        # the fence callable) into the durable result_json.
        return {}

    def retract(payload: dict[str, object], result: dict[str, object]) -> None:
        return None

    async def confirm(payload: dict[str, object], result: dict[str, object]) -> None:
        captured["job_id"] = result.get("_queue_job_id")
        captured["attempt"] = result.get("_queue_attempt")
        captured["attempt_id"] = result.get("_queue_attempt_id")
        fence = result.get("_queue_fence_check")
        captured["fence_ok"] = bool(callable(fence) and fence())
        binding = result.get("artifact_binding")
        assert isinstance(binding, dict)
        binding["confirmed_version"] = "ver-confirm-probe"
        # Copy-local bookkeeping: must never reach the durable result.
        result["_queue_forbidden"] = "leaked"
        result["top_level_confirm_marker"] = "leaked"

    queue.register_handler("confirm_probe", handler)
    queue.register_artifact_verifier("confirm_probe", verifier)
    queue.register_artifact_publication(
        "confirm_probe",
        ArtifactPublication(publish=publish, retract=retract, confirm=confirm),
    )
    job_id = await queue.enqueue(
        job_type="confirm_probe",
        idempotency_key="confirm-probe-1",
        payload={"probe": True},
    )
    await _wait_for_status(queue, job_id, JobStatus.COMPLETED, timeout=10.0)

    assert captured == {
        "job_id": job_id,
        "attempt": 1,
        "attempt_id": creative_attempt_id(job_id, 1),
        "fence_ok": True,
    }
    result = await queue.get_result(job_id)
    assert result is not None
    # Confirm ran BEFORE the terminal commit (its nested mutation is durable)
    # and its context copy left no trace in the persisted result.
    binding = result.get("artifact_binding")
    assert isinstance(binding, dict)
    assert binding["confirmed_version"] == "ver-confirm-probe"
    assert "top_level_confirm_marker" not in result
    assert "_queue_forbidden" not in result
    assert not any(str(key).startswith("_queue_") for key in result)
    with sqlite3.connect(db_path) as connection:
        stored_row = connection.execute(
            "SELECT result_json FROM nexus_job_queue WHERE id = ?", (job_id,)
        ).fetchone()
    assert stored_row is not None
    stored = json.loads(str(stored_row[0]))
    assert stored["artifact_binding"]["confirmed_version"] == "ver-confirm-probe"
    assert "top_level_confirm_marker" not in stored
    assert not any(str(key).startswith("_queue_") for key in stored)
    await queue.shutdown()


class _RefusingSyncConnection:
    """A connection whose PRAGMA read never reports the upgraded level."""

    def execute(self, sql: str) -> _RefusingSyncConnection:
        return self

    def fetchone(self) -> tuple[str]:
        return ("2",)


@pytest.mark.asyncio
async def test_durable_sqlite_sync_witness_guards_every_write_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every queue write connection must pass the synchronous=EXTRA witness."""
    db_path = tmp_path / "sync_witness.sqlite3"
    queue = InProcessJobQueue(db_path)

    upgrades: list[int] = []
    original = queue._enable_durable_sqlite_sync

    def _spy(connection: Any) -> None:
        original(connection)
        row = connection.execute("PRAGMA synchronous").fetchone()
        upgrades.append(int(row[0]))

    monkeypatch.setattr(queue, "_enable_durable_sqlite_sync", _spy)

    # Direct witness: a plain connection is upgraded and verified.
    plain = sqlite3.connect(tmp_path / "plain.sqlite3")
    queue._enable_durable_sqlite_sync(plain)
    assert int(plain.execute("PRAGMA synchronous").fetchone()[0]) == 3
    plain.close()

    # Fail-closed: a connection that cannot demonstrate the upgrade is refused.
    with pytest.raises(RuntimeError, match="synchronous=EXTRA"):
        queue._enable_durable_sqlite_sync(_RefusingSyncConnection())

    # Write path: enqueue and completion connections all pass the witness.
    async def handler(payload: dict[str, object]) -> dict[str, object]:
        return {"ok": True}

    queue.register_handler("sync_witness", handler)
    job_id = await queue.enqueue(
        job_type="sync_witness",
        idempotency_key="sync-witness-1",
        payload={"probe": True},
    )
    await _wait_for_status(queue, job_id, JobStatus.COMPLETED, timeout=10.0)
    assert upgrades and all(value == 3 for value in upgrades)
    assert len(upgrades) >= 3  # direct witness + enqueue + completion writes
    await queue.shutdown()


@pytest.mark.parametrize(
    ("dialect", "expected_code", "expected_status"),
    [
        (
            {"success": False, "error_code": "invalid_request", "error_detail": "bad input"},
            "invalid_request",
            JobStatus.FAILED_TERMINAL,
        ),
        (
            {"success": False, "error_code": "ffmpeg_unavailable"},
            "ffmpeg_unavailable",
            JobStatus.FAILED_RETRYABLE,
        ),
        (
            {"success": False, "error_code": "no_such_code_anywhere"},
            "no_such_code_anywhere",
            JobStatus.FAILED_TERMINAL,
        ),
        ({"success": False}, "unspecified", JobStatus.FAILED_TERMINAL),
    ],
    ids=["known-terminal", "known-retryable", "unknown-terminal", "bare-unspecified"],
)
@pytest.mark.asyncio
async def test_typed_failure_dialect_persists_code_and_durable_state(
    tmp_path: Path,
    dialect: dict[str, object],
    expected_code: str,
    expected_status: JobStatus,
) -> None:
    """A handler's success=False dialect survives durably and typed.

    The queue never completes a result that declares failure: the status is
    classified from the code (unknown codes are terminal, fail-closed), the
    persisted ``error`` column carries the ``typed_failure:<code>`` envelope,
    the result payload itself is preserved for the notifier/audit chain, and
    the outbox records JOB_FAILED — never JOB_COMPLETED — with no partial
    success state.
    """
    db_path = tmp_path / "typed_failure.sqlite3"
    queue = InProcessJobQueue(db_path)

    async def handler(payload: dict[str, object]) -> dict[str, object]:
        return dict(dialect)

    queue.register_handler("typed_failure_probe", handler)
    job_id = await queue.enqueue(
        job_type="typed_failure_probe",
        idempotency_key=f"typed-failure-{expected_code}",
        payload={"probe": True},
    )
    await _wait_for_status(queue, job_id, expected_status, timeout=10.0)

    # Typed envelope in the durable error column.
    with sqlite3.connect(db_path) as connection:
        row = connection.execute(
            "SELECT status, error, result_json FROM nexus_job_queue WHERE id = ?",
            (job_id,),
        ).fetchone()
        events = connection.execute(
            "SELECT event_type, payload_json FROM provenance_outbox"
            " WHERE job_id = ? ORDER BY rowid",
            (job_id,),
        ).fetchall()
    assert row is not None
    status_value, error_value, result_json_value = row
    assert status_value == expected_status.value
    assert error_value == f"typed_failure:{expected_code}"
    # The result payload is preserved verbatim for the notifier and audit chain.
    assert json.loads(str(result_json_value)) == dialect
    assert await queue.get_result(job_id) == dialect

    # Outbox: reserved then FAILED — never a completed success.
    assert [event[0] for event in events] == ["ATTEMPT_RESERVED", "JOB_FAILED"]
    failed_payload = json.loads(str(events[1][1]))
    assert failed_payload == {
        "error": f"typed_failure:{expected_code}",
        "status": expected_status.value,
    }
    await queue.shutdown()
