"""A4 — ``OutboxHealth`` distinguishes repaired from healthy-from-start.

Mission acceptance:

* in a crash+repair scenario ``recovered_count`` rises (the rows whose
  materialisation a crash interrupted and a later replay completed), not
  ``replayed_count``;
* with ``pending_count == 0`` and ``recovered_count > 0`` the health reads
  as *repaired* — never as *healthy from the start*;
* the snapshot is read-only: two reads of an untouched system are identical
  and leave every row untouched.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from nexus_ai_agent.provenance.graph import CreativeGraph
from nexus_ai_agent.provenance.outbox import (
    ProvenanceOutboxStore,
    read_outbox_health,
)
from nexus_ai_agent.provenance.stage2b_closure import (
    DurableProvenanceOutboxStore,
    ProvenanceOutboxReconciler,
)

PROJECT_ID = "p1"
JOB_ID = "j1"
NOW = datetime(2026, 12, 15, 0, 0, 30, tzinfo=timezone.utc)


class Clock:
    def __init__(self) -> None:
        self._now = 1_700_000_000_000_000_000

    def __call__(self) -> int:
        self._now += 1
        return self._now


def _stage2b_pair(tmp_path: Path) -> tuple[DurableProvenanceOutboxStore, CreativeGraph]:
    store = DurableProvenanceOutboxStore(tmp_path / "outbox.db", clock_ns=Clock())
    graph = CreativeGraph(tmp_path / "graph.db")
    return store, graph


def _append_one_asset_event(store: DurableProvenanceOutboxStore):
    return store.append(
        project_id=PROJECT_ID,
        job_id=JOB_ID,
        attempt_id="a1",
        attempt_epoch=1,
        event_type="ARTIFACT_PUBLISHED",
        payload={
            "artifact_id": "art1",
            "artifact_sha256": "d" * 64,
            "input_asset_version_ids": ["av1"],
        },
        caused_by_queue_txn="txn-1",
    )


def test_crash_then_repair_reports_recovered_not_replayed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M1-style crash: node lands, assets never do; the repair run recovers."""
    store, graph = _stage2b_pair(tmp_path)
    event = _append_one_asset_event(store)
    from nexus_ai_agent.provenance import graph as graph_module

    def _boom(self, *args, **kwargs):
        raise RuntimeError("simulated crash after the main node commit")

    original_put_node = graph_module.CreativeGraph.put_node
    state = {"armed": True}

    def _crashing_put_node(self, *args, **kwargs):
        result = original_put_node(self, *args, **kwargs)
        if state["armed"]:
            state["armed"] = False
            raise RuntimeError("simulated crash after the main node commit")
        return result

    monkeypatch.setattr(graph_module.CreativeGraph, "put_node", _crashing_put_node)
    with pytest.raises(RuntimeError):
        ProvenanceOutboxReconciler(store, clock_ns=Clock()).reconcile_pending(graph)
    assert store.pending_count() == 1

    monkeypatch.setattr(graph_module.CreativeGraph, "put_node", original_put_node)
    summary = ProvenanceOutboxReconciler(store, clock_ns=Clock()).reconcile_pending(graph)
    assert summary.recovered == (event.idempotency_key,)
    assert summary.replayed == ()

    health = read_outbox_health(stage2b_store=store, now=NOW)
    assert health.pending_count == 0
    assert health.recovered_count == 1, health
    assert health.replayed_count == 0, health
    assert health.state == "repaired", health
    assert health.state != "healthy", "a repaired system must not read as healthy-from-start"


def test_pristine_reconciliation_reads_healthy_from_start(tmp_path: Path) -> None:
    """Control: the same end-state without a crash is 'healthy', not 'repaired'."""
    store, graph = _stage2b_pair(tmp_path)
    _append_one_asset_event(store)
    summary = ProvenanceOutboxReconciler(store, clock_ns=Clock()).reconcile_pending(graph)
    assert summary.replayed_count == 1
    assert summary.recovered_count == 0

    health = read_outbox_health(stage2b_store=store, now=NOW)
    assert health.pending_count == 0
    assert health.recovered_count == 0
    assert health.state == "healthy"
    # The two end-states are indistinguishable by pending_count alone —
    # exactly why recovered_count/state exist.
    assert health.state != "repaired"


def test_queue_side_counts_ages_and_last_success(tmp_path: Path) -> None:
    store = ProvenanceOutboxStore(tmp_path / "queue.db")
    store.enqueue(
        event_type="ATTEMPT_RESERVED",
        job_id="j-old",
        attempt_id="a1",
        attempt_epoch=1,
        payload={},
        created_at="2026-12-15T00:00:00+00:00",
    )
    store.enqueue(
        event_type="ATTEMPT_RESERVED",
        job_id="j-new",
        attempt_id="a1",
        attempt_epoch=1,
        payload={},
        created_at="2026-12-15T00:00:20+00:00",
    )
    dead = store.enqueue(
        event_type="JOB_FAILED",
        job_id="j-dead",
        attempt_id="a1",
        attempt_epoch=1,
        payload={},
        created_at="2026-12-15T00:00:10+00:00",
    )
    assert store.record_failure(dead, error="boom", dead_letter=True)
    applied = store.enqueue(
        event_type="JOB_COMPLETED",
        job_id="j-done",
        attempt_id="a1",
        attempt_epoch=1,
        payload={},
        created_at="2026-12-15T00:00:05+00:00",
    )
    assert store.mark_applied(applied, applied_at="2026-12-15T00:00:25+00:00")

    health = read_outbox_health(store, now=NOW)
    assert health.pending_count == 2
    assert health.failed_count == 1
    assert health.reconciled_count == 1
    assert health.recovered_count == 0
    assert health.oldest_pending_age_s == 30.0  # oldest pending since 00:00:00
    assert health.last_success_at == "2026-12-15T00:00:25+00:00"
    assert health.state == "degraded"  # dead letters dominate any count


def test_health_snapshot_is_read_only(tmp_path: Path) -> None:
    store, graph = _stage2b_pair(tmp_path)
    _append_one_asset_event(store)
    ProvenanceOutboxReconciler(store, clock_ns=Clock()).reconcile_pending(graph)
    queue = ProvenanceOutboxStore(tmp_path / "queue.db")
    queue.enqueue(
        event_type="ATTEMPT_RESERVED",
        job_id="j1",
        attempt_id="a1",
        attempt_epoch=1,
        payload={},
        created_at="2026-12-15T00:00:00+00:00",
    )

    first = read_outbox_health(queue, stage2b_store=store, now=NOW)
    second = read_outbox_health(queue, stage2b_store=store, now=NOW)
    assert first == second
    assert first.pending_count == 1  # the queue-side row is still pending
    assert first.reconciled_count == 1  # the stage2b event reconciled
    # Rows untouched: one queue row still PENDING, one stage2b row RECONCILED.
    assert len(queue.list_pending()) == 1
    assert store.pending_count() == 0


def test_empty_store_reads_as_empty(tmp_path: Path) -> None:
    store = ProvenanceOutboxStore(tmp_path / "queue.db")
    health = read_outbox_health(store, now=NOW)
    assert health.state == "empty"
    assert health.pending_count == 0
    assert health.oldest_pending_age_s is None
    assert health.last_success_at is None


def test_at_least_one_store_is_required(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        read_outbox_health(now=NOW)


def test_stage2b_pending_rows_feed_oldest_pending_age(tmp_path: Path) -> None:
    """A never-reconciled Stage-2b row is pending: counted, aged, degraded."""
    store, _graph = _stage2b_pair(tmp_path)
    _append_one_asset_event(store)  # stays PENDING — no reconcile run
    health = read_outbox_health(stage2b_store=store, now=NOW)
    assert health.pending_count == 1
    assert health.reconciled_count == 0
    assert health.oldest_pending_age_s is not None
    assert health.oldest_pending_age_s > 0
    assert health.state == "degraded"
