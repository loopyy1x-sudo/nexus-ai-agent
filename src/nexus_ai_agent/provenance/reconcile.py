"""Production root for draining the queue-owned provenance outbox.

The queue writes each lifecycle event into ``provenance_outbox`` in the same
transaction as the authoritative queue row.  This module is the single
composition helper that replays those committed events into the one durable
:class:`~nexus_ai_agent.provenance.graph.CreativeGraph`.

It deliberately does not define a second outbox, a second graph, or a second
queue.  Replay is idempotent: an event is marked applied only after its graph
write commits, and a retry after a crash re-reads the same pending rows.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nexus_ai_agent.provenance.graph import CreativeGraph, edge_identity
from nexus_ai_agent.provenance.outbox import (
    OutboxReconciler,
    OutboxReconcileReport,
    ProvenanceOutboxStore,
)
from nexus_ai_agent.provenance.paths import creative_graph_db_path

if TYPE_CHECKING:  # pragma: no cover - typing only
    from nexus_ai_agent.provenance.stage2b_closure import DurableProvenanceOutboxStore

__all__ = [
    "ConsistencyFinding",
    "ConsistencyReport",
    "reconcile_queue_provenance",
    "verify_project_consistency",
]


def reconcile_queue_provenance(
    queue_db_path: str | Path,
    graph_db_path: str | Path | None = None,
    *,
    limit: int = 100,
    retry_dead: bool = False,
) -> OutboxReconcileReport:
    """Drain committed queue outbox events into the durable CreativeGraph.

    ``queue_db_path`` must be the real queue sidecar (not ``:memory:``), because
    the outbox is co-located with the authoritative row.  ``graph_db_path``
    defaults to the sidecar convention next to the queue.  An unreadable or
    corrupt graph fails closed: the outbox rows remain pending and a later
    retry can replay them.
    """
    if limit < 1:
        raise ValueError("limit must be positive")
    if str(queue_db_path) == ":memory:":
        raise ValueError("provenance reconciliation requires a durable queue sidecar")
    queue_path = Path(queue_db_path)
    if not queue_path.exists():
        raise FileNotFoundError(f"queue sidecar does not exist: {queue_path}")
    graph_path = (
        Path(graph_db_path) if graph_db_path is not None else creative_graph_db_path(queue_path)
    )
    store = ProvenanceOutboxStore(queue_path)
    if retry_dead:
        store.requeue_dead_letters(limit=limit)
    graph = CreativeGraph(graph_path)
    return OutboxReconciler(store, graph).reconcile_pending(limit=limit)


# --------------------------------------------------------------------------- #
# Read-only consistency inspector (lane A3)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class ConsistencyFinding:
    """One typed, serialisable inconsistency between a row and the graph."""

    row_key: str
    code: str
    detail: str

    def to_dict(self) -> dict[str, str]:
        return {"row_key": self.row_key, "code": self.code, "detail": self.detail}


@dataclass(frozen=True)
class ConsistencyReport:
    """What :func:`verify_project_consistency` saw — counts, findings, digest."""

    project_id: str
    rows_checked: int
    reconciled_rows: int
    findings: tuple[ConsistencyFinding, ...]
    counts: dict[str, int]
    digest: str

    @property
    def ok(self) -> bool:
        return not self.findings

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "rows_checked": self.rows_checked,
            "reconciled_rows": self.reconciled_rows,
            "ok": self.ok,
            "counts": dict(sorted(self.counts.items())),
            "findings": [finding.to_dict() for finding in self.findings],
            "digest": self.digest,
        }


def verify_project_consistency(
    store: DurableProvenanceOutboxStore,
    graph: CreativeGraph,
    project_id: str,
) -> ConsistencyReport:
    """Audit every reconciled outbox row of ``project_id`` against the graph.

    Read-only by construction: it only *reads* the store (``all_events``) and
    the graph (``get_node``/``find``/``get_edge``) and never writes, never
    repairs, never marks anything.  For each reconciled row it proves:

    * the recorded ``produced_node_id`` exists (and is an ``ARTIFACT`` node
      for artifact events — the check A3.1 names literally);
    * every asset node declared by the row's ``input_asset_version_ids``
      exists;
    * every ``ARTIFACT_DERIVED_FROM`` edge those assets imply exists;
    * the row's stored ``produced_edge_ids`` set equals the real edge set
      (both "evidence wiped" and "evidence naming a retired edge" are caught).

    The returned :class:`ConsistencyReport` is typed and serialisable
    (``to_dict()``) with per-code counts and a SHA-256 digest of the exact
    finding set, so two audits of the same state are byte-comparable.
    """
    # Single authority for reading the payload key: the closure owns it.
    from nexus_ai_agent.provenance.stage2b_closure import (  # noqa: SLF001
        _asset_version_ids,
    )

    findings: list[ConsistencyFinding] = []
    rows_checked = 0
    reconciled_rows = 0
    for row in store.all_events():
        if row.project_id != project_id:
            continue
        rows_checked += 1
        if row.reconciled_at_ns is None:
            continue
        reconciled_rows += 1
        key = row.idempotency_key
        if not row.produced_node_id:
            findings.append(
                ConsistencyFinding(
                    key,
                    "missing_node_evidence",
                    "reconciled row records no produced_node_id",
                )
            )
            continue
        node = graph.get_node(row.produced_node_id)
        if node is None:
            findings.append(
                ConsistencyFinding(
                    key,
                    "missing_node",
                    f"produced_node_id={row.produced_node_id} is not in the graph",
                )
            )
            continue
        if row.event_type in ("ARTIFACT_PUBLISHED", "ARTIFACT_INVALIDATED") and (
            node.kind != "ARTIFACT"
        ):
            findings.append(
                ConsistencyFinding(
                    key,
                    "wrong_node_kind",
                    f"event {row.event_type} recorded node kind {node.kind!r}",
                )
            )
        expected_edges: set[str] = set()
        for asset_version_id in _asset_version_ids(dict(row.payload)):
            asset = graph.find(
                "ARTIFACT",
                {"project_id": project_id, "asset_version_id": asset_version_id},
            )
            if asset is None:
                findings.append(
                    ConsistencyFinding(
                        key,
                        "missing_asset_node",
                        f"declared asset {asset_version_id!r} has no node",
                    )
                )
                continue
            expected_edge = edge_identity("ARTIFACT_DERIVED_FROM", asset.node_id, node.node_id)
            expected_edges.add(expected_edge)
            if graph.get_edge(expected_edge) is None:
                findings.append(
                    ConsistencyFinding(
                        key,
                        "missing_derivation_edge",
                        expected_edge,
                    )
                )
        stored_edges = set(row.produced_edge_ids)
        for edge_id in sorted(stored_edges):
            if graph.get_edge(edge_id) is None:
                findings.append(
                    ConsistencyFinding(
                        key,
                        "stored_edge_not_in_graph",
                        edge_id,
                    )
                )
        if stored_edges != expected_edges:
            findings.append(
                ConsistencyFinding(
                    key,
                    "produced_edge_mismatch",
                    f"stored={sorted(stored_edges)} expected={sorted(expected_edges)}",
                )
            )
    counts: dict[str, int] = {}
    for finding in findings:
        counts[finding.code] = counts.get(finding.code, 0) + 1
    digest_payload = {
        "project_id": project_id,
        "rows_checked": rows_checked,
        "reconciled_rows": reconciled_rows,
        "findings": [finding.to_dict() for finding in findings],
    }
    digest = hashlib.sha256(
        json.dumps(digest_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return ConsistencyReport(
        project_id=project_id,
        rows_checked=rows_checked,
        reconciled_rows=reconciled_rows,
        findings=tuple(findings),
        counts=counts,
        digest=digest,
    )
