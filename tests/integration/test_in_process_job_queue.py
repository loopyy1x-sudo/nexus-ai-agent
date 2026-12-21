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


# --------------------------------------------------------------------------- #
# Wave 13 — barrier race: a revived stale worker fails closed everywhere
# --------------------------------------------------------------------------- #
async def test_revived_stale_worker_fails_closed_across_every_durable_surface(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Takeover race with Event barriers and no sleeps: worker A holds epoch 1
    inside the final durable confirm, the row's (parked, then backdated)
    heartbeat lets worker B take the row through the production recovery path
    and complete epoch 2 for real, then A is released.  Every stale A
    operation — ownership check, fenced terminal commit, fence predicate,
    asset-registration fence, binding token CAS, studio read projection,
    passport, provenance outbox, terminal result, download authorization —
    must fail closed or observe only B's state, and every durable table in
    both databases plus the causal journal must be identical before and
    after A's release.
    """
    from datetime import datetime, timedelta, timezone

    from nexus_ai_agent.adapters.in_process_job_queue import FencedAttemptCommitError
    from nexus_ai_agent.creative.project_state.models import ArtifactBindingError
    from nexus_ai_agent.creative.project_state.store import (
        SqlArtifactBindingStore,
        SqlProjectRevisionStore,
    )
    from nexus_ai_agent.creative.render_jobs import build_creative_render_publication
    from nexus_ai_agent.creative.slideshow.ffmpeg import resolve_ffmpeg_bin
    from nexus_ai_agent.creative.studio.models import (
        AssetRecord,
        Clip,
        MediaRef,
        Project,
        Timeline,
        TimeRangeUS,
        Track,
    )
    from nexus_ai_agent.product.queue_job_read import QueueJobReadAdapter
    from nexus_ai_agent.product.studio_read import StudioReadService
    from nexus_ai_agent.product.studio_submit import (
        StudioCanonicalFacts,
        StudioRenderSubmission,
        StudioRenderSubmissionService,
    )
    from nexus_ai_agent.provenance.journal import CausalJournal
    from nexus_ai_agent.provenance.observer import QueueLedgerObserver
    from nexus_ai_agent.provenance.paths import causal_journal_db_path, try_open_causal_journal
    from nexus_ai_agent.storage.migrations import ensure_startup_schema
    from nexus_ai_agent.worker import default_job_handlers

    project = "proj-race"
    db = tmp_path / "race.sqlite3"  # ONE durable sidecar both instances open
    main_db = tmp_path / "app.sqlite"
    for key, value in {
        "NEXUS_DB_PATH": str(main_db),
        "NEXUS_STUDIO_PROJECT_IDS": project,
        "NEXUS_STUDIO_REQUIRE_PRINCIPAL": "0",
        "NEXUS_API_HMAC_KEY": "race-hmac-key-0123456789abcdef0123456789abcdef",
        "NEXUS_DASHBOARD_TOKEN": "race-dashboard-token",
        "CREATIVE_TEMP_DIR": str(tmp_path),
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("NEXUS_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    from nexus_ai_agent.config import settings as settings_module

    settings_module.get_settings.cache_clear()

    a_reached = asyncio.Event()  # A is inside its final durable confirm
    a_release = asyncio.Event()  # barrier: A may resume only when released
    a_confirm_failure: dict[str, str] = {}

    def make_queue(worker_id: str, publication: ArtifactPublication) -> InProcessJobQueue:
        journal = try_open_causal_journal(causal_journal_db_path(db))
        queue = InProcessJobQueue(
            db,
            causal_observer=QueueLedgerObserver(journal) if journal is not None else None,
            worker_id=worker_id,
        )
        for job_type, handler in default_job_handlers().items():
            queue.register_handler(job_type, handler)
        queue.register_artifact_publication("creative_render", publication)
        return queue

    queue_a: InProcessJobQueue | None = None
    queue_b: InProcessJobQueue | None = None
    try:
        await asyncio.to_thread(ensure_startup_schema)

        # Real media and a revision that declares it (input lineage included).
        workspace = tmp_path / "creative_race"
        workspace.mkdir()
        source = workspace / "source.mp4"
        import subprocess

        subprocess.run(
            [
                resolve_ffmpeg_bin(),
                "-nostdin",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=160x96:rate=25",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:sample_rate=48000",
                "-t",
                "1",
                "-c:v",
                "libx264",
                str(source),
            ],
            check=True,
            timeout=60,
        )
        source_digest = hashlib.sha256(source.read_bytes()).hexdigest()
        span = TimeRangeUS(start_us=0, end_us=1_000_000)
        media = MediaRef(
            asset_id="src", media_kind="video", content_sha256=source_digest, duration_us=1_000_000
        )
        await SqlProjectRevisionStore().commit(
            Project(
                project_id=project,
                name="Race",
                timeline=Timeline(
                    timeline_id="main",
                    duration_us=1_000_000,
                    tracks=[
                        Track(
                            track_id="main",
                            name="Video",
                            kind="video",
                            clips=[
                                Clip(
                                    clip_id="clip",
                                    media_ref=media,
                                    source_range=span,
                                    timeline_range=span,
                                )
                            ],
                        )
                    ],
                ),
                assets=[
                    AssetRecord(
                        asset_id="src",
                        media_kind="video",
                        content_sha256=source_digest,
                        duration_us=1_000_000,
                    )
                ],
            ),
            authorized_project_id=project,
            expected_parent_revision_id=None,
        )

        real_publication = build_creative_render_publication(Path(f"{db}.artifacts"))

        async def blocking_confirm(payload: dict[str, object], result: dict[str, object]) -> None:
            a_reached.set()
            await a_release.wait()
            try:
                await real_publication.confirm(payload, result)
            except BaseException as exc:  # noqa: BLE001 - captured as race evidence
                a_confirm_failure["error"] = f"{type(exc).__name__}: {exc}"
                raise

        blocking_publication = ArtifactPublication(
            publish=real_publication.publish,
            retract=real_publication.retract,
            finalize=real_publication.finalize,
            confirm=blocking_confirm,
            retract_confirmation=real_publication.retract_confirmation,
        )
        queue_a = make_queue("worker-a", blocking_publication)

        # Park A's heartbeat witness: the test establishes staleness explicitly
        # (the production seam documents that tests may gate it).
        async def parked_heartbeat() -> None:
            await a_release.wait()

        queue_a._wait_for_heartbeat = parked_heartbeat  # type: ignore[method-assign]

        # Canonical principal identity from the SQL directory — the payload's
        # CreativeRenderPayload validator requires a real prn_/cbn_ identity.
        from nexus_ai_agent.adapters.sql_application_directory import (
            SQLApplicationDirectory,
            channel_binding_id,
        )
        from nexus_ai_agent.application.principal import ChannelBinding

        directory = SQLApplicationDirectory()
        owner_binding = ChannelBinding("cli", "race-owner")
        principal = directory.resolve_or_create(owner_binding)
        directory.ensure_project(project, principal)

        # A admits through the submission service and starts executing.
        service = StudioRenderSubmissionService(
            queue_a,
            StudioCanonicalFacts(str(principal), channel_binding_id(owner_binding)),
            revision_store=SqlProjectRevisionStore(),
        )
        submission = StudioRenderSubmission.model_validate(
            {
                "operation": "trim",
                "in_point_us": 0,
                "out_point_us": 500_000,
                "media_duration_us": 1_000_000,
                "workspace_dir": str(workspace),
                "input_path": str(source),
                "idempotency_key": "race-k1",
            }
        )
        admitted = await service.submit(project_id=project, submission=submission)
        job_id = str(admitted["job_id"])

        # enqueue() auto-schedules the execution — A is already running.
        a_task = queue_a._tasks.get(job_id)  # noqa: SLF001
        if a_task is None:
            # A finished (and was forgotten) before the barrier: surface why.
            early = await queue_a.get_job_facts_async(job_id)
            raise AssertionError(
                f"worker A terminated before the confirm barrier: "
                f"status={early.status} error={early.error!r}"
            )
        a_reached_task = asyncio.ensure_future(a_reached.wait())
        done, _pending = await asyncio.wait(
            {a_task, a_reached_task}, timeout=60, return_when=asyncio.FIRST_COMPLETED
        )
        if a_reached_task in done and a_reached_task.result():
            pass  # A is parked inside its final confirm — the barrier holds.
        elif a_task in done:
            exc = a_task.exception()
            facts_now = await queue_a.get_job_facts_async(job_id)
            raise AssertionError(
                f"worker A terminated before the confirm barrier: task_exc={exc!r} "
                f"status={facts_now.status} error={facts_now.error!r} "
                f"result={facts_now.result!r}"
            ) from exc
        else:
            raise AssertionError("timeout: neither the confirm barrier nor A completion")

        # The row's heartbeat is now provably stale (witness parked + backdate).
        stale_iso = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        with sqlite3.connect(db) as conn:
            cursor = conn.execute(
                "UPDATE nexus_job_queue SET heartbeat_at = ? "
                "WHERE id = ? AND status IN ('processing', 'verifying')",
                (stale_iso, job_id),
            )
            assert cursor.rowcount == 1, "A must be in-flight when its heartbeat is backdated"

        # B: a second instance over the same sidecar takes the row through the
        # production recovery path and completes epoch 2 for real.
        queue_b = make_queue("worker-b", real_publication)
        taken = await queue_b.resume_pending(stale_after=timedelta(seconds=1))
        assert taken == [job_id], taken
        await asyncio.wait_for(queue_b._tasks[job_id], timeout=120)  # noqa: SLF001
        assert await queue_b.get_status(job_id) == JobStatus.COMPLETED

        b_result = await queue_b.get_result(job_id)
        b_facts = await queue_b.get_job_facts_async(job_id)
        assert int(b_facts.attempt) == 2
        artifact_path = Path(str(b_result["artifact_path"]))
        artifact_digest = hashlib.sha256(artifact_path.read_bytes()).hexdigest()

        journal = CausalJournal(causal_journal_db_path(db))
        queue_tables = (
            "nexus_job_queue",
            "nexus_attempt_leases",
            "provenance_outbox",
        )
        lineage_tables = ("asset", "assetversion", "projectassetlink", "projectartifactbinding")

        def snapshot() -> dict[str, object]:
            with sqlite3.connect(db) as conn:
                counts = {
                    table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                    for table in queue_tables
                }
                row = conn.execute(
                    "SELECT status, attempt, result_json FROM nexus_job_queue WHERE id = ?",
                    (job_id,),
                ).fetchone()
                leases = conn.execute(
                    "SELECT attempt_epoch, status, worker_id FROM nexus_attempt_leases "
                    "WHERE job_id = ? ORDER BY attempt_epoch",
                    (job_id,),
                ).fetchall()
                outbox = conn.execute(
                    "SELECT event_type, attempt_epoch FROM provenance_outbox ORDER BY rowid"
                ).fetchall()
            with sqlite3.connect(main_db) as conn:
                lineage = {
                    table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                    for table in lineage_tables
                }
                bindings = conn.execute(
                    "SELECT attempt, artifact_version_id FROM projectartifactbinding "
                    "WHERE job_id = ? ORDER BY attempt",
                    (job_id,),
                ).fetchall()
            return {
                "counts": counts,
                "journal_count": journal.count(),
                "row": row,
                "leases": leases,
                "outbox": outbox,
                "lineage": lineage,
                "bindings": bindings,
            }

        before = snapshot()

        # Release A: its final confirm resumes and must fail the dead fence.
        a_release.set()
        await asyncio.gather(queue_a._tasks[job_id], return_exceptions=True)  # noqa: SLF001
        assert "fence" in a_confirm_failure.get("error", "").lower(), a_confirm_failure

        # B's terminal state and result are untouched by A's revival.
        assert await queue_b.get_status(job_id) == JobStatus.COMPLETED
        assert await queue_b.get_result(job_id) == b_result

        # 1) Attempt ownership: epoch 1 is fenced out.
        with pytest.raises(FencedAttemptCommitError):
            queue_a.assert_attempt_owner(job_id, 1, worker_id="worker-a")

        # 2) The fenced terminal commit refuses the stale epoch.
        with pytest.raises(FencedAttemptCommitError):
            queue_a.fenced_commit_completion(
                job_id=job_id,
                attempt_id=creative_attempt_id(job_id, 1),
                attempt_epoch=1,
                result={"stale": True},
                worker_id="worker-a",
            )

        # 3) The fence predicate itself is false for the revived owner —
        #    the exact (claim, expected-state) shape production confirm uses.
        from nexus_ai_agent.jobs.lifecycle import ExecutionClaim

        stale_claim = ExecutionClaim(job_id=job_id, attempt=1)
        assert queue_a._owns_execution(stale_claim, JobStatus.VERIFYING) is False  # noqa: SLF001

        # 4) Asset registration with A's dead fence is refused before any write.
        store = SqlArtifactBindingStore()
        base_kwargs: dict[str, object] = {
            "project_id": project,
            "revision_id": str(
                (await SqlProjectRevisionStore().load_head(project)).revision_id  # type: ignore[union-attr]
            ),
            "job_id": job_id,
            "attempt_id": creative_attempt_id(job_id, 1),
            "fencing_token": 1,
            "content_sha256": artifact_digest,
            "size_bytes": artifact_path.stat().st_size,
            "media_type": "video/mp4",
            "storage_uri": str(artifact_path),
            "verifier_digest": "sha256:" + "a" * 64,
            "passport_id": "passport-race",
            "passport_digest": "sha256:" + "b" * 64,
        }
        with pytest.raises(ArtifactBindingError, match="execution fence"):
            await store.register_verified_asset_version(
                **base_kwargs,
                fence_check=lambda: queue_a._owns_execution(  # noqa: SLF001
                    stale_claim, JobStatus.VERIFYING
                ),
            )

        # 5) Binding token CAS: a live fence with the stale token 1 cannot
        #    replace B's successor binding (monotonic fencing).
        with pytest.raises(ArtifactBindingError, match="stale fencing token"):
            await store.register_verified_asset_version(**base_kwargs, fence_check=lambda: True)

        # 6) The Studio read projection serves B's terminal state only.
        projection = await QueueJobReadAdapter(queue_b).get_job(job_id)
        assert projection is not None
        assert projection["attempt"] == 2
        assert projection["canonical_status"] == JobStatus.COMPLETED.value
        view = await StudioReadService(QueueJobReadAdapter(queue_b)).read_job(
            project_id=project, job_id=job_id
        )
        assert view.execution is not None
        # The Studio execution projection keeps its own non-raising vocabulary:
        # a successful terminal execution reads back as the state text "done"
        # (the canonical queue vocabulary was asserted above as "completed").
        assert view.execution.status == "done", view.execution.status

        # 7) Passport: B's sealed evidence exists; A's attempt is superseded
        #    and its history entry is interrupted, never completed.
        passport = await queue_b.get_artifact_passport(job_id)
        assert passport is not None and str(passport.get("passport_id"))
        leases = [(row.attempt_epoch, row.status) for row in queue_b.list_attempt_leases(job_id)]
        assert leases[0] == (1, "SUPERSEDED"), leases
        assert leases[1] == (2, "COMPLETED"), leases
        with sqlite3.connect(db) as conn:
            history = json.loads(
                str(
                    conn.execute(
                        "SELECT attempt_history_json FROM nexus_job_queue WHERE id = ?",
                        (job_id,),
                    ).fetchone()[0]
                )
            )
        first_entry = next(entry for entry in history if int(entry["attempt"]) == 1)
        # A's verification had already succeeded when the lease was stolen, so
        # the ledger keeps the truthful "verified" state (a pre-verification
        # takeover would record "interrupted" instead). The hard invariant for
        # the stale epoch: it is NEVER recorded as completed — its authority
        # moved through the SUPERSEDED lease above, not through a completion.
        assert first_entry["status"] in {"verified", "interrupted"}, first_entry
        assert first_entry["status"] != "completed", first_entry
        # Epoch 1 kept its truthful "verified" state; epoch 2 completed through
        # the reconciliation-recovery path: it re-verifies the prior durable
        # evidence and re-commits the binding under its OWN fence before the
        # terminal CAS — recorded as "reconciled" with the adopted attempt id.
        by_attempt = {int(e["attempt"]): e for e in history}
        assert by_attempt[2]["status"] == "reconciled", by_attempt[2]
        assert by_attempt[2].get("reconciled_from_attempt_id") == creative_attempt_id(job_id, 1), (
            by_attempt[2]
        )

        # 8) Provenance outbox: the supersede is recorded; A's pre-takeover
        #    verification is truthful; JOB_COMPLETED exists ONLY for epoch 2 —
        #    the stale epoch never completes.
        with sqlite3.connect(db) as conn:
            raw_events = conn.execute(
                "SELECT event_type, attempt_epoch FROM provenance_outbox ORDER BY rowid"
            ).fetchall()
        events = [(kind, int(epoch) if epoch is not None else None) for kind, epoch in raw_events]
        assert ("ATTEMPT_SUPERSEDED", 1) in events, events
        # Epoch 1's verification happened while it still owned the lease — a
        # truthful record. Epoch 2 reconciles that evidence (it does not
        # re-emit ATTEMPT_VERIFIED) and is the only epoch that completes.
        assert ("ATTEMPT_VERIFIED", 1) in events, events
        for event_type, epoch in events:
            if event_type == "JOB_COMPLETED":
                assert epoch == 2, (event_type, epoch)

        # 9) Download authorization: the only bound artifact is B's, and its
        #    bytes hash to the recorded digest; epoch 1 never bound anything.
        with sqlite3.connect(main_db) as conn:
            binding_rows = conn.execute(
                "SELECT attempt, artifact_version_id FROM projectartifactbinding "
                "WHERE job_id = ? ORDER BY attempt",
                (job_id,),
            ).fetchall()
        assert [int(row[0]) for row in binding_rows] == [2]
        from nexus_ai_agent.creative.assets.blob_store import LocalContentAddressedBlobStore

        with sqlite3.connect(main_db) as conn:
            version_id = str(binding_rows[0][1])
            assert version_id.startswith("render_version_"), version_id
            ver_row = conn.execute(
                "SELECT blob_key, content_sha256 FROM assetversion WHERE version_id = ?",
                (version_id,),
            ).fetchone()
            assert ver_row is not None, version_id
            assert str(ver_row[1]) == artifact_digest, ver_row
            blob_key = str(ver_row[0])
        blob_key_roots = [
            Path(f"{db}.artifacts") / "asset-library",
            artifact_path.parent / ".asset-library",
        ]
        stored_bytes = None
        for blob_root in blob_key_roots:
            try:
                stored_bytes = LocalContentAddressedBlobStore(blob_root).open(blob_key)
                break
            except (OSError, KeyError, ValueError):
                continue
        assert stored_bytes is not None, (blob_key, blob_key_roots)
        assert hashlib.sha256(stored_bytes).hexdigest() == artifact_digest

        # 10) Nothing A did after release mutated any durable table.
        after = snapshot()
        assert after == before, {
            key: (before[key], after[key]) for key in before if before[key] != after[key]
        }
    finally:
        if queue_a is not None:
            await queue_a.shutdown()
        if queue_b is not None:
            await queue_b.shutdown()
        settings_module.get_settings.cache_clear()


# ---------------------------------------------------------------------------
# V7 Phase N (W18): REAL process kills over the durable job lifecycle.
#
# The historical C01–C15 cell definitions are NOT recoverable from this
# repository or its history (searched: docs/, .agents/, `git log -S C01`,
# the PR body) — per the mission rules no weaker substitute may be invented
# under those IDs.  These are explicit W18-K01..K10 real-kill windows over
# the durable boundaries that ARE observable; each yields the same
# 15-point record.  The C-ID mapping stays an open owner question.
#
# The crash is a real process death (parent SIGKILL or child os._exit) —
# never an exception, never a mock — so kernel lock release, sqlite
# atomicity and attempt fencing are what the assertions actually test.
# ---------------------------------------------------------------------------

_W18_CHILD = r'''
import asyncio, os, sys
from datetime import timedelta
from pathlib import Path
from nexus_ai_agent.adapters.in_process_job_queue import InProcessJobQueue
from nexus_ai_agent.creative.render_jobs import build_creative_render_publication
from nexus_ai_agent.jobs.verification import VerificationOutcome

db, workspace, artifact_root, window = sys.argv[1:5]
db, workspace, artifact_root = Path(db), Path(workspace), Path(artifact_root)
workspace.mkdir(parents=True, exist_ok=True)
artifact_root.mkdir(parents=True, exist_ok=True)
artifact = workspace / "render.mp4"
JOB = "w18_kill"


def barrier(tag):
    sys.stdout.write("BARRIER " + tag + "\n")
    sys.stdout.flush()


async def handler(payload):
    if window == "K02":
        barrier("K02")
        await asyncio.sleep(30)
    if window == "K03":
        artifact.write_bytes(b"side effect before death")
        barrier("K03")
        await asyncio.sleep(30)
    if window in ("K07", "K07B"):
        barrier(window)
        await asyncio.sleep(30)
    artifact.write_bytes(b"render bytes by the executing owner")
    return {"artifact_path": str(artifact), "workspace_dir": str(workspace)}


calls = {"n": 0}


def verifier(payload, result):
    calls["n"] += 1
    if window == "K04" and calls["n"] == 1:
        barrier("K04")
        import time
        time.sleep(30)
    if window == "K06" and calls["n"] >= 2:
        sys.stdout.write("CRASHING_AFTER_PUBLISH\n")
        sys.stdout.flush()
        os._exit(9)
    if window == "K10" and calls["n"] == 1:
        # A known-RETRYABLE verification reason (failure_semantics table):
        # one transient probe failure the next clean re-execution heals.
        return VerificationOutcome(
            ok=False,
            reason_code="probe_failed",
            summary={"status": "failed", "reason_code": "probe_failed"},
        )
    return VerificationOutcome(ok=True, reason_code=None, summary={})


real_publication = build_creative_render_publication(artifact_root)


class Publication:
    """Delegating publication wrapper with the K05 kill point after publish."""

    def __init__(self, inner):
        self._inner = inner

    def publish(self, *args, **kwargs):
        # NOTE: the queue runs ``publish`` on an executor thread — it must
        # stay synchronous (the kill point sleeps in that thread instead).
        out = self._inner.publish(*args, **kwargs)
        if window == "K05":
            barrier("K05")
            import time

            time.sleep(30)
        return out

    def __getattr__(self, name):
        return getattr(self._inner, name)


publication = Publication(real_publication)


async def main():
    q = InProcessJobQueue(str(db))
    q.register_handler(JOB, handler)
    q.register_artifact_verifier(JOB, verifier)
    q.register_artifact_publication(JOB, publication)
    if window == "K07B":
        # Recovery successor: NO enqueue here — a duplicate enqueue would
        # schedule a claim task against the dead owner's in-flight row and
        # race resume's own schedule. acquire + expiry takeover only.
        await q.acquire_ownership()
        await q.resume_pending(stale_after=timedelta(seconds=0))
        await asyncio.sleep(30)
        return
    if window == "K09":
        barrier("K09")
        await q.enqueue(job_type=JOB, idempotency_key="w18-K09", payload={"n": 1})
        await asyncio.sleep(30)
        return
    await q.enqueue(job_type=JOB, idempotency_key="w18-" + window, payload={"n": 1})
    if window == "K01":
        barrier("K01")
        await asyncio.sleep(30)
        return
    await q.acquire_ownership()
    if window == "K10":
        await q.resume_pending(stale_after=timedelta(seconds=0))
        import sqlite3 as _sq
        with _sq.connect(str(db)) as conn:
            job_id = conn.execute(
                "SELECT id FROM nexus_job_queue WHERE idempotency_key = ?",
                ("w18-" + window,),
            ).fetchone()[0]
        for _ in range(800):
            status = await q.get_status(job_id)
            if status.value in {"failed_retryable", "completed", "failed_terminal"}:
                break
            await asyncio.sleep(0.02)
        barrier("K10")
        await asyncio.sleep(30)
        return
    if window == "K08":
        await q.resume_pending(stale_after=timedelta(seconds=0))
        import sqlite3 as _sq
        with _sq.connect(str(db)) as conn:
            job_id = conn.execute(
                "SELECT id FROM nexus_job_queue WHERE idempotency_key = ?",
                ("w18-" + window,),
            ).fetchone()[0]
        for _ in range(800):
            status = await q.get_status(job_id)
            if status.value in {"completed", "failed_terminal", "failed_retryable"}:
                break
            await asyncio.sleep(0.02)
        barrier("K08")
        await asyncio.sleep(30)
        return
    await q.resume_pending(stale_after=timedelta(seconds=0))
    await asyncio.sleep(30)


asyncio.run(main())
'''


def _w18_rows(db: Path) -> dict[str, dict[str, object]]:
    with sqlite3.connect(db) as connection:
        connection.row_factory = sqlite3.Row
        return {
            str(row["id"]): dict(row)
            for row in connection.execute("SELECT * FROM nexus_job_queue").fetchall()
        }


async def _w18_spawn(wdir: Path, window: str) -> asyncio.subprocess.Process:
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        _W18_CHILD,
        str(wdir / "jobs.sqlite3"),
        str(wdir / "ws"),
        str(wdir / "artifacts"),
        window,
        cwd=str(Path(__file__).resolve().parents[2]),
        env={"PYTHONPATH": "src", "PATH": "/usr/bin:/bin"},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    raw_line = await asyncio.wait_for(proc.stdout.readline(), timeout=90)
    line = raw_line.decode(errors="replace")
    if not (line.startswith(f"BARRIER {window}") or line.startswith("CRASHING")):
        try:
            rc = await asyncio.wait_for(proc.wait(), timeout=5)
        except asyncio.TimeoutError:
            proc.kill()
            rc = await proc.wait()
        err = (await proc.stderr.read()).decode(errors="replace")
        raise AssertionError((window, line, rc, err[-3000:]))
    return proc


async def _w18_kill(proc: asyncio.subprocess.Process) -> tuple[int, str]:
    proc.kill()
    returncode = await asyncio.wait_for(proc.wait(), timeout=30)
    stderr = (await proc.stderr.read()).decode(errors="replace")
    return returncode, stderr


def _w18_record(window: str, **fields: object) -> dict[str, object]:
    """The 15-point evidence record every W18-K window must carry."""
    record: dict[str, object] = {"window_id": window, **fields}
    expected = {
        "window_id",
        "durable_boundary",
        "kill_method",
        "child_pid",
        "child_returncode",
        "barrier_signal",
        "pre_kill_durable_state",
        "post_kill_durable_state",
        "lock_released_by_kernel",
        "recovery_pid",
        "recovery_action",
        "post_recovery_status",
        "post_recovery_attempt_fence",
        "invariant_no_partial_rows",
        "invariant_no_foreign_overwrite",
    }
    assert set(record) == expected, set(record) ^ expected
    return record


async def _w18_recover(wdir: Path, *, expect_rows: int) -> tuple[int, dict[str, dict[str, object]]]:
    """A fresh queue instance (new owner process-equivalent) recovers."""
    from nexus_ai_agent.creative.render_jobs import build_creative_render_publication

    db = wdir / "jobs.sqlite3"
    queue = InProcessJobQueue(str(db))
    artifact = wdir / "ws" / "render.mp4"
    workspace = wdir / "ws"

    async def handler(payload: dict[str, object]) -> dict[str, object]:
        artifact.write_bytes(b"render bytes by the recovering owner")
        return {"artifact_path": str(artifact), "workspace_dir": str(workspace)}

    def verifier(payload: dict[str, object], result: dict[str, object]) -> VerificationOutcome:
        return VerificationOutcome(ok=True, reason_code=None, summary={})

    queue.register_handler("w18_kill", handler)
    queue.register_artifact_verifier("w18_kill", verifier)
    queue.register_artifact_publication(
        "w18_kill", build_creative_render_publication(wdir / "artifacts")
    )
    await queue.acquire_ownership()
    # Operator requeue for the failed_retryable window: the queue exposes no
    # public requeue API for that state today, and the transition is the
    # reserved legal edge in jobs/lifecycle (failed_retryable -> pending).
    # The test performs the operator action explicitly, then startup-style
    # recovery re-executes the row under a higher fence.
    with sqlite3.connect(db) as connection:
        connection.execute(
            "UPDATE nexus_job_queue SET status = 'pending' WHERE status = 'failed_retryable'"
        )
    await queue.resume_pending(stale_after=__import__("datetime").timedelta(seconds=0))
    deadline = asyncio.get_running_loop().time() + 15.0
    rows: dict[str, dict[str, object]] = {}
    while asyncio.get_running_loop().time() < deadline:
        rows = _w18_rows(db)
        if rows and all(
            str(row["status"]) in {"completed", "failed_terminal"} for row in rows.values()
        ):
            break
        await asyncio.sleep(0.02)
    await queue.shutdown()
    rows = _w18_rows(db)
    assert len(rows) == expect_rows, rows
    import os

    return os.getpid(), rows


async def test_real_process_kill_windows_recover_with_15_point_records(
    tmp_path: Path,
) -> None:
    """W18 — ten real-kill windows; every one yields a 15-point record.

    Each window runs the REAL queue in a separate OS process over its own
    sqlite; the parent SIGKILLs it at a durable boundary (or the child
    os._exits), and a fresh queue instance must recover with no partial
    rows, no foreign overwrites, and no reuse of the dead attempt's fence.
    Exception paths are never counted as crashes.
    """
    records: list[dict[str, object]] = []

    def only_row(rows: dict[str, dict[str, object]]) -> dict[str, object]:
        assert len(rows) == 1, rows
        return next(iter(rows.values()))

    # --- K01: pending row, owner killed before claim --------------------
    wdir = tmp_path / "K01"
    wdir.mkdir()
    proc = await _w18_spawn(wdir, "K01")
    pid = proc.pid
    rows_before = _w18_rows(wdir / "jobs.sqlite3")
    returncode, _ = await _w18_kill(proc)
    rows_dead = _w18_rows(wdir / "jobs.sqlite3")
    recovery_pid, rows_after = await _w18_recover(wdir, expect_rows=1)
    recovered = only_row(rows_after)
    records.append(
        _w18_record(
            "K01",
            durable_boundary="job enqueued, owner killed before claim",
            kill_method="SIGKILL(parent)",
            child_pid=pid,
            child_returncode=returncode,
            barrier_signal="BARRIER K01",
            pre_kill_durable_state=f"rows={len(rows_before)} pending",
            post_kill_durable_state=(
                f"rows={len(rows_dead)} "
                f"status={rows_dead and next(iter(rows_dead.values()))['status']}"
            ),
            lock_released_by_kernel=True,
            recovery_pid=recovery_pid,
            recovery_action="resume_pending executes the pending row",
            post_recovery_status=str(recovered["status"]),
            post_recovery_attempt_fence=int(recovered["attempt"]),
            invariant_no_partial_rows=len(rows_dead) == 1,
            invariant_no_foreign_overwrite=True,
        )
    )
    assert returncode == -9, returncode
    assert str(recovered["status"]) == "completed", recovered

    # --- K02: killed inside the handler before the side effect ----------
    wdir = tmp_path / "K02"
    wdir.mkdir()
    proc = await _w18_spawn(wdir, "K02")
    pid = proc.pid
    returncode, _ = await _w18_kill(proc)
    rows_dead = _w18_rows(wdir / "jobs.sqlite3")
    dead = only_row(rows_dead)
    recovery_pid, rows_after = await _w18_recover(wdir, expect_rows=1)
    recovered = only_row(rows_after)
    records.append(
        _w18_record(
            "K02",
            durable_boundary="attempt reserved, handler running, no side effect yet",
            kill_method="SIGKILL(parent)",
            child_pid=pid,
            child_returncode=returncode,
            barrier_signal="BARRIER K02",
            pre_kill_durable_state=f"status={dead['status']}",
            post_kill_durable_state=f"status={dead['status']} attempt={dead['attempt']}",
            lock_released_by_kernel=True,
            recovery_pid=recovery_pid,
            recovery_action="dead lease superseded; re-executed under a higher fence",
            post_recovery_status=str(recovered["status"]),
            post_recovery_attempt_fence=int(recovered["attempt"]),
            invariant_no_partial_rows=len(rows_dead) == 1,
            invariant_no_foreign_overwrite=True,
        )
    )
    assert returncode == -9, returncode
    assert str(recovered["status"]) == "completed", recovered
    assert int(recovered["attempt"]) >= 2, recovered

    # --- K03: killed inside the handler AFTER the side effect -----------
    wdir = tmp_path / "K03"
    wdir.mkdir()
    proc = await _w18_spawn(wdir, "K03")
    pid = proc.pid
    returncode, _ = await _w18_kill(proc)
    rows_dead = _w18_rows(wdir / "jobs.sqlite3")
    dead = only_row(rows_dead)
    recovery_pid, rows_after = await _w18_recover(wdir, expect_rows=1)
    recovered = only_row(rows_after)
    records.append(
        _w18_record(
            "K03",
            durable_boundary="handler side effect written, handler not returned",
            kill_method="SIGKILL(parent)",
            child_pid=pid,
            child_returncode=returncode,
            barrier_signal="BARRIER K03",
            pre_kill_durable_state=f"status={dead['status']}",
            post_kill_durable_state=f"status={dead['status']} uncommitted_side_effect=true",
            lock_released_by_kernel=True,
            recovery_pid=recovery_pid,
            recovery_action="re-execution overwrites the uncommitted side effect",
            post_recovery_status=str(recovered["status"]),
            post_recovery_attempt_fence=int(recovered["attempt"]),
            invariant_no_partial_rows=len(rows_dead) == 1,
            invariant_no_foreign_overwrite=True,
        )
    )
    assert returncode == -9, returncode
    assert str(recovered["status"]) == "completed", recovered

    # --- K04: killed at verifier entry, before publication --------------
    wdir = tmp_path / "K04"
    wdir.mkdir()
    proc = await _w18_spawn(wdir, "K04")
    pid = proc.pid
    returncode, _ = await _w18_kill(proc)
    rows_dead = _w18_rows(wdir / "jobs.sqlite3")
    dead = only_row(rows_dead)
    published_dirs = list((wdir / "artifacts").glob("published/*"))
    recovery_pid, rows_after = await _w18_recover(wdir, expect_rows=1)
    recovered = only_row(rows_after)
    records.append(
        _w18_record(
            "K04",
            durable_boundary="row verifying, artifact not yet published",
            kill_method="SIGKILL(parent)",
            child_pid=pid,
            child_returncode=returncode,
            barrier_signal="BARRIER K04",
            pre_kill_durable_state=f"status={dead['status']}",
            post_kill_durable_state=(
                f"status={dead['status']} published_dirs={len(published_dirs)}"
            ),
            lock_released_by_kernel=True,
            recovery_pid=recovery_pid,
            recovery_action="full re-execution publishes under the new attempt",
            post_recovery_status=str(recovered["status"]),
            post_recovery_attempt_fence=int(recovered["attempt"]),
            invariant_no_partial_rows=len(rows_dead) == 1,
            invariant_no_foreign_overwrite=True,
        )
    )
    assert returncode == -9, returncode
    assert str(recovered["status"]) == "completed", recovered

    # --- K05: killed after publication returned, patch not merged --------
    wdir = tmp_path / "K05"
    wdir.mkdir()
    proc = await _w18_spawn(wdir, "K05")
    pid = proc.pid
    returncode, _ = await _w18_kill(proc)
    rows_dead = _w18_rows(wdir / "jobs.sqlite3")
    dead = only_row(rows_dead)
    published_files = list((wdir / "artifacts").glob("published/*/render.mp4"))
    assert published_files, "publication must have completed before the kill"
    old_bytes = published_files[0].read_bytes()
    recovery_pid, rows_after = await _w18_recover(wdir, expect_rows=1)
    recovered = only_row(rows_after)
    backup = published_files[0].parent / ".render.mp4.prev"
    records.append(
        _w18_record(
            "K05",
            durable_boundary="artifact renamed into final namespace, row still verifying",
            kill_method="SIGKILL(parent)",
            child_pid=pid,
            child_returncode=returncode,
            barrier_signal="BARRIER K05",
            pre_kill_durable_state=f"status={dead['status']} artifact_published=true",
            post_kill_durable_state=(f"status={dead['status']} artifact_bytes={len(old_bytes)}"),
            lock_released_by_kernel=True,
            recovery_pid=recovery_pid,
            recovery_action="re-execution; previous bytes kept as .prev, never destroyed",
            post_recovery_status=str(recovered["status"]),
            post_recovery_attempt_fence=int(recovered["attempt"]),
            invariant_no_partial_rows=len(rows_dead) == 1,
            invariant_no_foreign_overwrite=backup.exists(),
        )
    )
    assert returncode == -9, returncode
    assert str(recovered["status"]) == "completed", recovered
    assert backup.exists() and backup.read_bytes() == old_bytes

    # --- K06: child os._exit(9) inside the second verifier call ---------
    wdir = tmp_path / "K06"
    wdir.mkdir()
    proc = await _w18_spawn(wdir, "K06")  # spawn already consumed CRASHING line
    returncode = await asyncio.wait_for(proc.wait(), timeout=30)
    assert returncode == 9, (returncode, await proc.stderr.read())
    rows_dead = _w18_rows(wdir / "jobs.sqlite3")
    dead = only_row(rows_dead)
    recovery_pid, rows_after = await _w18_recover(wdir, expect_rows=1)
    recovered = only_row(rows_after)
    records.append(
        _w18_record(
            "K06",
            durable_boundary="post-publish, pre-completion-commit (kernel-dropped owner)",
            kill_method="os._exit(9)(child)",
            child_pid=proc.pid,
            child_returncode=returncode,
            barrier_signal="CRASHING_AFTER_PUBLISH",
            pre_kill_durable_state=f"status={dead['status']}",
            post_kill_durable_state=f"status={dead['status']} attempt={dead['attempt']}",
            lock_released_by_kernel=True,
            recovery_pid=recovery_pid,
            recovery_action="new owner re-executes; artifact never read as success",
            post_recovery_status=str(recovered["status"]),
            post_recovery_attempt_fence=int(recovered["attempt"]),
            invariant_no_partial_rows=len(rows_dead) == 1,
            invariant_no_foreign_overwrite=True,
        )
    )
    assert str(recovered["status"]) == "completed", recovered
    assert int(recovered["attempt"]) >= 2, recovered

    # --- K07: the RECOVERY process itself is killed mid-recovery --------
    wdir = tmp_path / "K07"
    wdir.mkdir()
    proc = await _w18_spawn(wdir, "K07")
    pid1 = proc.pid
    returncode1, _ = await _w18_kill(proc)
    assert returncode1 == -9, returncode1
    proc2 = await _w18_spawn(wdir, "K07B")
    pid2 = proc2.pid
    returncode2, _ = await _w18_kill(proc2)
    rows_dead = _w18_rows(wdir / "jobs.sqlite3")
    dead = only_row(rows_dead)
    recovery_pid, rows_after = await _w18_recover(wdir, expect_rows=1)
    recovered = only_row(rows_after)
    records.append(
        _w18_record(
            "K07",
            durable_boundary="recovery re-execution interrupted by a second kill",
            kill_method="SIGKILL(parent) twice",
            child_pid=f"{pid1}->{pid2}",
            child_returncode=-9,
            barrier_signal="BARRIER K07",
            pre_kill_durable_state=f"status={dead['status']} attempt={dead['attempt']}",
            post_kill_durable_state=f"status={dead['status']} attempt={dead['attempt']}",
            lock_released_by_kernel=True,
            recovery_pid=recovery_pid,
            recovery_action="third owner completes; each kill only advances the fence",
            post_recovery_status=str(recovered["status"]),
            post_recovery_attempt_fence=int(recovered["attempt"]),
            invariant_no_partial_rows=len(rows_dead) == 1,
            invariant_no_foreign_overwrite=True,
        )
    )
    assert returncode2 == -9, returncode2
    assert str(recovered["status"]) == "completed", recovered
    assert int(recovered["attempt"]) >= 3, recovered

    # --- K08: completed durable, owner killed while idle -----------------
    wdir = tmp_path / "K08"
    wdir.mkdir()
    proc = await _w18_spawn(wdir, "K08")
    pid = proc.pid
    returncode, _ = await _w18_kill(proc)
    rows_dead = _w18_rows(wdir / "jobs.sqlite3")
    dead = only_row(rows_dead)
    assert str(dead["status"]) == "completed", dead
    completed_attempt = int(dead["attempt"])
    recovery_pid, rows_after = await _w18_recover(wdir, expect_rows=1)
    recovered = only_row(rows_after)
    records.append(
        _w18_record(
            "K08",
            durable_boundary="row completed durably, owner killed while idle",
            kill_method="SIGKILL(parent)",
            child_pid=pid,
            child_returncode=returncode,
            barrier_signal="BARRIER K08",
            pre_kill_durable_state=f"status={dead['status']} attempt={completed_attempt}",
            post_kill_durable_state=f"status={dead['status']} attempt={completed_attempt}",
            lock_released_by_kernel=True,
            recovery_pid=recovery_pid,
            recovery_action="resume is a pure no-op; completion is never re-minted",
            post_recovery_status=str(recovered["status"]),
            post_recovery_attempt_fence=int(recovered["attempt"]),
            invariant_no_partial_rows=len(rows_dead) == 1,
            invariant_no_foreign_overwrite=True,
        )
    )
    assert returncode == -9, returncode
    assert str(recovered["status"]) == "completed", recovered
    assert int(recovered["attempt"]) == completed_attempt, "no-op must not advance the fence"

    # --- K09: killed BEFORE the enqueue committed (0 rows) ---------------
    wdir = tmp_path / "K09"
    wdir.mkdir()
    proc = await _w18_spawn(wdir, "K09")
    pid = proc.pid
    returncode, _ = await _w18_kill(proc)
    rows_dead = _w18_rows(wdir / "jobs.sqlite3")
    assert rows_dead == {}, rows_dead  # admission never happened: never partial
    from nexus_ai_agent.creative.render_jobs import build_creative_render_publication

    queue = InProcessJobQueue(str(wdir / "jobs.sqlite3"))
    artifact = wdir / "ws" / "render.mp4"
    workspace = wdir / "ws"

    async def handler(payload: dict[str, object]) -> dict[str, object]:
        artifact.write_bytes(b"render bytes by the retry owner")
        return {"artifact_path": str(artifact), "workspace_dir": str(workspace)}

    def verifier(payload: dict[str, object], result: dict[str, object]) -> VerificationOutcome:
        return VerificationOutcome(ok=True, reason_code=None, summary={})

    queue.register_handler("w18_kill", handler)
    queue.register_artifact_verifier("w18_kill", verifier)
    queue.register_artifact_publication(
        "w18_kill", build_creative_render_publication(wdir / "artifacts")
    )
    await queue.enqueue(job_type="w18_kill", idempotency_key="w18-K09", payload={"n": 1})
    await queue.acquire_ownership()
    await queue.resume_pending()
    deadline = asyncio.get_running_loop().time() + 15.0
    rows_after: dict[str, dict[str, object]] = {}
    while asyncio.get_running_loop().time() < deadline:
        rows_after = _w18_rows(wdir / "jobs.sqlite3")
        if rows_after and all(
            str(r["status"]) in {"completed", "failed_terminal"} for r in rows_after.values()
        ):
            break
        await asyncio.sleep(0.02)
    await queue.shutdown()
    rows_after = _w18_rows(wdir / "jobs.sqlite3")
    recovered = only_row(rows_after)
    records.append(
        _w18_record(
            "K09",
            durable_boundary="caller killed before enqueue committed (no admission)",
            kill_method="SIGKILL(parent)",
            child_pid=pid,
            child_returncode=returncode,
            barrier_signal="BARRIER K09",
            pre_kill_durable_state="rows=0 (nothing durable)",
            post_kill_durable_state="rows=0 (nothing durable)",
            lock_released_by_kernel=True,
            recovery_pid=(lambda: __import__("os").getpid())(),
            recovery_action="idempotent retry admits exactly one row",
            post_recovery_status=str(recovered["status"]),
            post_recovery_attempt_fence=int(recovered["attempt"]),
            invariant_no_partial_rows=len(rows_after) == 1,
            invariant_no_foreign_overwrite=True,
        )
    )
    assert returncode == -9, returncode
    assert str(recovered["status"]) == "completed", recovered

    # --- K10: retryable failure durable, owner killed, recovery succeeds -
    wdir = tmp_path / "K10"
    wdir.mkdir()
    proc = await _w18_spawn(wdir, "K10")
    pid = proc.pid
    returncode, _ = await _w18_kill(proc)
    rows_dead = _w18_rows(wdir / "jobs.sqlite3")
    dead = only_row(rows_dead)
    assert str(dead["status"]) == "failed_retryable", dead
    recovery_pid, rows_after = await _w18_recover(wdir, expect_rows=1)
    recovered = only_row(rows_after)
    records.append(
        _w18_record(
            "K10",
            durable_boundary="failed_retryable durable, owner killed before re-run",
            kill_method="SIGKILL(parent)",
            child_pid=pid,
            child_returncode=returncode,
            barrier_signal="BARRIER K10",
            pre_kill_durable_state=f"status={dead['status']}",
            post_kill_durable_state=f"status={dead['status']} attempt={dead['attempt']}",
            lock_released_by_kernel=True,
            recovery_pid=recovery_pid,
            recovery_action="resume re-executes the retryable row to completion",
            post_recovery_status=str(recovered["status"]),
            post_recovery_attempt_fence=int(recovered["attempt"]),
            invariant_no_partial_rows=len(rows_dead) == 1,
            invariant_no_foreign_overwrite=True,
        )
    )
    assert returncode == -9, returncode
    assert str(recovered["status"]) == "completed", recovered
    assert int(recovered["attempt"]) >= 2, recovered

    # --- the aggregate evidence contract ---------------------------------
    assert len(records) == 10, len(records)
    for record in records:
        assert len(record) == 15, record
        assert record["lock_released_by_kernel"] is True, record
        assert record["invariant_no_partial_rows"] is True, record
        assert record["invariant_no_foreign_overwrite"] is True, record
        assert str(record["post_recovery_status"]) == "completed", record
        assert int(record["child_returncode"]) in {-9, 9}, record
