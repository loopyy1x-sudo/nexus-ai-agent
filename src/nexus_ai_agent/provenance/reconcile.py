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

from pathlib import Path

from nexus_ai_agent.provenance.graph import CreativeGraph
from nexus_ai_agent.provenance.outbox import (
    OutboxReconciler,
    OutboxReconcileReport,
    ProvenanceOutboxStore,
)
from nexus_ai_agent.provenance.paths import creative_graph_db_path

__all__ = ["reconcile_queue_provenance"]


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
