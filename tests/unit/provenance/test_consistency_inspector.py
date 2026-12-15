"""A3.3 — the consistency inspector sees health, damage and tampering.

``verify_project_consistency`` is the anti-regression mirror of lane A1: even
if someone reintroduces the old "reconcile with ``edge_ids=()``" path, the
inspector must name the exact row, the exact missing edge and the exact
produced-set mismatch.  These tests build real sqlite store+graph pairs (no
mocks) and prove three things: a healthy report is clean and stable, a
manually deleted edge is pinpointed, and tampered ``produced_edge_ids`` is
caught.  The final test proves the inspector itself never writes.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from nexus_ai_agent.provenance.graph import CreativeGraph, edge_identity
from nexus_ai_agent.provenance.reconcile import verify_project_consistency
from nexus_ai_agent.provenance.stage2b_closure import (
    DurableProvenanceOutboxStore,
    ProvenanceOutboxReconciler,
)

PROJECT_ID = "p1"
JOB_ID = "j1"
ARTIFACT_ID = "art1"
DIGEST = "d" * 64
ASSETS = ("av1", "av2")
_START_NS = 1_700_000_000_000_000_000


class Clock:
    def __init__(self) -> None:
        self._now = _START_NS

    def __call__(self) -> int:
        self._now += 1
        return self._now


@pytest.fixture()
def healthy(tmp_path: Path) -> tuple[DurableProvenanceOutboxStore, CreativeGraph, str]:
    """One fully reconciled ARTIFACT_PUBLISHED event with two assets."""
    store = DurableProvenanceOutboxStore(tmp_path / "outbox.db", clock_ns=Clock())
    graph = CreativeGraph(tmp_path / "graph.db")
    event = store.append(
        project_id=PROJECT_ID,
        job_id=JOB_ID,
        attempt_id="a1",
        attempt_epoch=1,
        event_type="ARTIFACT_PUBLISHED",
        payload={
            "artifact_id": ARTIFACT_ID,
            "artifact_sha256": DIGEST,
            "input_asset_version_ids": list(ASSETS),
        },
        caused_by_queue_txn="txn-1",
    )
    summary = ProvenanceOutboxReconciler(store, clock_ns=Clock()).reconcile_pending(graph)
    assert summary.replayed == (event.idempotency_key,)
    assert store.pending_count() == 0
    return store, graph, event.idempotency_key


def _edge_ids_for(graph: CreativeGraph) -> tuple[str, ...]:
    artifact = graph.find(
        "ARTIFACT", {"project_id": PROJECT_ID, "job_id": JOB_ID, "artifact_id": ARTIFACT_ID}
    )
    assert artifact is not None
    derived = graph.edges(artifact.node_id, direction="in", relation="ARTIFACT_DERIVED_FROM")
    return tuple(sorted(edge.edge_id for edge in derived))


def test_healthy_graph_reports_clean_with_a_stable_digest(
    healthy: tuple[DurableProvenanceOutboxStore, CreativeGraph, str],
) -> None:
    store, graph, _key = healthy
    first = verify_project_consistency(store, graph, PROJECT_ID)
    assert first.ok, f"healthy state must report clean, got {first.to_dict()}"
    assert first.findings == ()
    assert first.counts == {}
    assert first.rows_checked == 1
    assert first.reconciled_rows == 1
    assert len(first.digest) == 64
    # Same state -> byte-identical digest (the report is a function of state).
    second = verify_project_consistency(store, graph, PROJECT_ID)
    assert second.digest == first.digest
    assert second.to_dict() == first.to_dict()


def test_a_manually_deleted_edge_is_pinpointed_exactly(
    healthy: tuple[DurableProvenanceOutboxStore, CreativeGraph, str],
) -> None:
    store, graph, key = healthy
    edge_ids = _edge_ids_for(graph)
    assert len(edge_ids) == 2
    victim = edge_ids[0]
    # Manual damage: hard-delete one derivation edge straight from the graph db.
    with sqlite3.connect(graph.db_path) as connection:
        deleted = connection.execute(
            "DELETE FROM nexus_graph_edge WHERE edge_id = ?", (victim,)
        ).rowcount
    assert deleted == 1

    report = verify_project_consistency(store, graph, PROJECT_ID)
    assert not report.ok
    # Exact expected damage signature: the edge is gone from the graph, so the
    # declared edge is missing AND the stored evidence names a retired edge.
    # (The stored/expected *id sets* still agree — that is a different damage
    # class, covered by the tamper test below.)
    codes = sorted(finding.code for finding in report.findings)
    assert codes == ["missing_derivation_edge", "stored_edge_not_in_graph"], report.to_dict()
    missing = [f for f in report.findings if f.code == "missing_derivation_edge"]
    assert [f.detail for f in missing] == [victim]
    retired = [f for f in report.findings if f.code == "stored_edge_not_in_graph"]
    assert [f.detail for f in retired] == [victim]
    assert {f.row_key for f in report.findings} == {key}
    assert report.counts == {
        "missing_derivation_edge": 1,
        "stored_edge_not_in_graph": 1,
    }


def test_tampered_produced_edge_ids_is_caught(
    healthy: tuple[DurableProvenanceOutboxStore, CreativeGraph, str],
) -> None:
    store, graph, key = healthy
    # The exact pre-fix failure mode: evidence wiped to an empty set while the
    # graph still holds the real edges.
    with store.transaction() as connection:
        connection.execute(
            "UPDATE provenance_outbox SET produced_edge_ids = '[]' WHERE idempotency_key = ?",
            (key,),
        )
    report = verify_project_consistency(store, graph, PROJECT_ID)
    assert not report.ok
    mismatch = [f for f in report.findings if f.code == "produced_edge_mismatch"]
    assert len(mismatch) == 1, report.to_dict()
    assert mismatch[0].row_key == key
    assert "stored=[]" in mismatch[0].detail
    # The graph is untouched: this is an evidence mismatch, not topology loss.
    assert len(_edge_ids_for(graph)) == 2


def test_inspector_never_writes(
    healthy: tuple[DurableProvenanceOutboxStore, CreativeGraph, str],
) -> None:
    store, graph, key = healthy
    graph_digest_before = graph.graph_digest()
    with store.transaction() as connection:
        row_before = connection.execute(
            "SELECT reconciled_at_ns, produced_node_id, produced_edge_ids"
            " FROM provenance_outbox WHERE idempotency_key = ?",
            (key,),
        ).fetchone()
    assert row_before is not None

    verify_project_consistency(store, graph, PROJECT_ID)
    verify_project_consistency(store, graph, PROJECT_ID)

    assert graph.graph_digest() == graph_digest_before, "inspector mutated the graph"
    with store.transaction() as connection:
        row_after = connection.execute(
            "SELECT reconciled_at_ns, produced_node_id, produced_edge_ids"
            " FROM provenance_outbox WHERE idempotency_key = ?",
            (key,),
        ).fetchone()
    assert tuple(row_after) == tuple(row_before), "inspector mutated the outbox row"


def test_rows_for_other_projects_are_ignored(
    healthy: tuple[DurableProvenanceOutboxStore, CreativeGraph, str],
) -> None:
    store, graph, _key = healthy
    report = verify_project_consistency(store, graph, "some-other-project")
    assert report.ok
    assert report.rows_checked == 0
    assert report.reconciled_rows == 0
    assert report.findings == ()


def test_expected_edge_naming_matches_the_graph_authority(
    healthy: tuple[DurableProvenanceOutboxStore, CreativeGraph, str],
) -> None:
    """The inspector's expected-edge formula is the graph's own identity."""
    store, graph, _key = healthy
    artifact = graph.find(
        "ARTIFACT", {"project_id": PROJECT_ID, "job_id": JOB_ID, "artifact_id": ARTIFACT_ID}
    )
    assert artifact is not None
    for asset_version_id in ASSETS:
        asset = graph.find(
            "ARTIFACT",
            {"project_id": PROJECT_ID, "asset_version_id": asset_version_id},
        )
        assert asset is not None
        expected = edge_identity("ARTIFACT_DERIVED_FROM", asset.node_id, artifact.node_id)
        assert graph.get_edge(expected) is not None
    report = verify_project_consistency(store, graph, PROJECT_ID)
    assert report.ok


def test_pending_rows_are_counted_but_not_audited(
    healthy: tuple[DurableProvenanceOutboxStore, CreativeGraph, str],
) -> None:
    """A row that was never marked is counted, never judged (line 150 skip)."""
    store, graph, key = healthy
    pending = store.append(
        project_id=PROJECT_ID,
        job_id=JOB_ID,
        attempt_id="a2",
        attempt_epoch=2,
        event_type="ARTIFACT_PUBLISHED",
        payload={
            "artifact_id": "art2",
            "artifact_sha256": "e" * 64,
            "input_asset_version_ids": ["av9"],
        },
        caused_by_queue_txn="txn-2",
    )
    assert pending.reconciled_at_ns is None, "the row must still be pending"
    report = verify_project_consistency(store, graph, PROJECT_ID)
    assert report.ok, report.to_dict()
    assert report.rows_checked == 2
    assert report.reconciled_rows == 1
    assert {finding.row_key for finding in report.findings} == set()


def test_damage_matrix_names_every_inconsistency_class(
    healthy: tuple[DurableProvenanceOutboxStore, CreativeGraph, str],
) -> None:
    """One report pinpoints empty evidence, a vanished node, a wrong node kind,
    a declared-but-absent asset and a pending row — each with its own code."""
    store, graph, key_artifact = healthy

    # A second reconciled event (execution node) and a third artifact event.
    job_event = store.append(
        project_id=PROJECT_ID,
        job_id=JOB_ID,
        attempt_id="a1",
        attempt_epoch=1,
        event_type="JOB_QUEUED",
        payload={"job_id": JOB_ID},
        caused_by_queue_txn="txn-2",
    )
    artifact_two = store.append(
        project_id=PROJECT_ID,
        job_id=JOB_ID,
        attempt_id="a1",
        attempt_epoch=1,
        event_type="ARTIFACT_PUBLISHED",
        payload={
            "artifact_id": "art2",
            "artifact_sha256": "e" * 64,
            "input_asset_version_ids": ["av5"],
        },
        caused_by_queue_txn="txn-3",
    )
    artifact_three = store.append(
        project_id=PROJECT_ID,
        job_id=JOB_ID,
        attempt_id="a1",
        attempt_epoch=1,
        event_type="ARTIFACT_PUBLISHED",
        payload={
            "artifact_id": "art3",
            "artifact_sha256": "f" * 64,
            "input_asset_version_ids": ["av6"],
        },
        caused_by_queue_txn="txn-4",
    )
    reconciler = ProvenanceOutboxReconciler(store, clock_ns=Clock())
    summary = reconciler.reconcile_pending(graph)
    assert summary.replayed_count == 3

    # A row that stays pending while the audit runs.
    pending = store.append(
        project_id=PROJECT_ID,
        job_id=JOB_ID,
        attempt_id="a9",
        attempt_epoch=9,
        event_type="ARTIFACT_PUBLISHED",
        payload={"artifact_id": "art9", "artifact_sha256": "9" * 64},
        caused_by_queue_txn="txn-9",
    )

    execution_node = graph.find(
        "EXECUTION",
        {
            "project_id": PROJECT_ID,
            "job_id": JOB_ID,
            "attempt_id": "a1",
            "attempt_epoch": 1,
        },
    )
    assert execution_node is not None

    with store.transaction() as connection:
        # (1) evidence wiped to empty -> missing_node_evidence + continue
        connection.execute(
            "UPDATE provenance_outbox SET produced_node_id = '' WHERE idempotency_key = ?",
            (key_artifact,),
        )
        # (2) evidence naming a node that never existed -> missing_node + continue
        connection.execute(
            "UPDATE provenance_outbox SET produced_node_id = 'ghost-node'"
            " WHERE idempotency_key = ?",
            (job_event.idempotency_key,),
        )
        # (3) artifact event pointing at an execution node -> wrong_node_kind
        connection.execute(
            "UPDATE provenance_outbox SET produced_node_id = ? WHERE idempotency_key = ?",
            (execution_node.node_id, artifact_two.idempotency_key),
        )
        # (4) declared asset that has no node -> missing_asset_node + continue
        row = connection.execute(
            "SELECT payload_json FROM provenance_outbox WHERE idempotency_key = ?",
            (artifact_three.idempotency_key,),
        ).fetchone()
        payload = json.loads(row["payload_json"])
        payload["input_asset_version_ids"] = ["av6", "ghost-asset"]
        connection.execute(
            "UPDATE provenance_outbox SET payload_json = ? WHERE idempotency_key = ?",
            (
                json.dumps(payload, sort_keys=True, separators=(",", ":")),
                artifact_three.idempotency_key,
            ),
        )

    report = verify_project_consistency(store, graph, PROJECT_ID)
    assert not report.ok
    counts = report.counts
    assert counts.get("missing_node_evidence") == 1, report.to_dict()
    assert counts.get("missing_node") == 1, report.to_dict()
    assert counts.get("wrong_node_kind") == 1, report.to_dict()
    assert counts.get("missing_asset_node") == 1, report.to_dict()
    # The pending row is counted, never judged.
    assert report.rows_checked == 5
    assert report.reconciled_rows == 4
    assert pending.idempotency_key not in {f.row_key for f in report.findings}
    # Every finding names a reconciled row.
    assert {f.row_key for f in report.findings} <= {
        key_artifact,
        job_event.idempotency_key,
        artifact_two.idempotency_key,
        artifact_three.idempotency_key,
    }
