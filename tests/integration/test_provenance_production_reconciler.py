"""Production reconciliation root for the queue-owned provenance outbox."""

from __future__ import annotations

import asyncio
import hashlib
import sqlite3
from pathlib import Path

import pytest

from nexus_ai_agent.adapters.in_process_job_queue import InProcessJobQueue
from nexus_ai_agent.application.ports.job_queue import JobStatus
from nexus_ai_agent.jobs.verification import VerificationOutcome
from nexus_ai_agent.provenance import CreativeGraph, reconcile_queue_provenance
from nexus_ai_agent.provenance.paths import creative_graph_db_path


@pytest.mark.asyncio
async def test_production_reconciler_drains_queue_outbox_into_one_graph(tmp_path: Path) -> None:
    queue_db = tmp_path / "jobs.sqlite3"
    artifact = tmp_path / "output.mp4"
    artifact.write_bytes(b"ftyp-production-reconciler")
    digest = "sha256:" + hashlib.sha256(artifact.read_bytes()).hexdigest()

    async def handler(payload: dict[str, object]) -> dict[str, object]:
        return {
            "artifact_path": str(artifact),
            "sha256": digest,
            "project_id": "proj-production",
            "base_revision_id": "sha256:" + "a" * 64,
            "accepted_revision_id": "sha256:" + "b" * 64,
            "input_asset_version_ids": ["ver_in_" + "c" * 16],
            "asset_version_id": "ver_out_" + "d" * 16,
        }

    def verifier(payload: dict[str, object], result: dict[str, object]) -> VerificationOutcome:
        return VerificationOutcome(
            ok=True,
            reason_code=None,
            summary={
                "status": "verified",
                "physical_identity": {
                    "artifact_path": str(artifact),
                    "sha256": digest,
                    "size_bytes": artifact.stat().st_size,
                },
            },
        )

    queue = InProcessJobQueue(
        queue_db,
        handlers={"creative_render": handler},
        artifact_verifiers={"creative_render": verifier},
    )
    job_id = await queue.enqueue(
        job_type="creative_render",
        idempotency_key="production-reconciler",
        payload={
            "idempotency_key": "production-reconciler",
            "project_id": "proj-production",
            "revision_id": "sha256:" + "a" * 64,
            "input_asset_version_ids": ["ver_in_" + "c" * 16],
            "user_id": 1,
            "chat_id": 2,
        },
    )
    for _ in range(200):
        if await queue.get_status(job_id) == JobStatus.COMPLETED:
            break
        await asyncio.sleep(0.02)
    assert await queue.get_status(job_id) == JobStatus.COMPLETED
    await queue.shutdown()

    graph_path = creative_graph_db_path(queue_db)
    first = reconcile_queue_provenance(queue_db)
    assert first.failed == 0
    assert first.applied >= 2
    assert graph_path.exists()

    graph = CreativeGraph(graph_path)
    before = len(graph.nodes_for_project("proj-production"))
    assert before >= 3
    assert any(node.kind == "ARTIFACT" for node in graph.nodes_for_project("proj-production"))

    # A crash between the graph write and the outbox mark leaves a row pending;
    # replay must be idempotent, not duplicate nodes.
    with sqlite3.connect(queue_db) as connection:
        connection.execute(
            "UPDATE provenance_outbox SET status = 'PENDING', applied_at = NULL"
        )
        connection.commit()
    second = reconcile_queue_provenance(queue_db)
    assert second.failed == 0
    assert second.applied >= 1
    after = len(graph.nodes_for_project("proj-production"))
    assert after == before, "replay must not duplicate durable graph nodes"

    third = reconcile_queue_provenance(queue_db)
    assert third.scanned == 0 and third.applied == 0


def test_production_reconciler_refuses_missing_or_memory_queue(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="durable queue sidecar"):
        reconcile_queue_provenance(":memory:")
    with pytest.raises(FileNotFoundError):
        reconcile_queue_provenance(tmp_path / "missing.sqlite3")
    with pytest.raises(ValueError, match="limit"):
        reconcile_queue_provenance(tmp_path / "missing.sqlite3", limit=0)
