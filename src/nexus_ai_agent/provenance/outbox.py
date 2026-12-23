"""Queue-to-Provenance Transactional Outbox and Idempotent Reconciler (Wave 2).

Two separate SQLite databases (the execution queue DB and the durable
``CreativeGraph`` DB) cannot share an atomic native cross-database transaction.
To eliminate split-brain without pretending otherwise, queue milestone
transitions atomically insert events into ``provenance_outbox`` inside the
**same** ``BEGIN IMMEDIATE`` SQLite transaction as ``nexus_job_queue`` and
``nexus_attempt_leases``.

:class:`OutboxReconciler` then drains ``PENDING`` outbox records into the
durable :class:`~nexus_ai_agent.provenance.graph.CreativeGraph` idempotently.
A crash after queue commit and before reconciliation leaves the record safely
``PENDING`` for deterministic replay on recovery.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nexus_ai_agent.provenance.graph import (
    TERMINAL_STATUSES,
    CreativeGraph,
    EpistemicProof,
    EpistemicStatus,
    edge_identity,
    node_identity,
)
from nexus_ai_agent.provenance.models import canonical_json, digest_of

if TYPE_CHECKING:  # pragma: no cover - typing only, pruned from the import graph
    from nexus_ai_agent.provenance.stage2b_closure import (
        DurableProvenanceOutboxStore,
        ReconciliationSummary,
    )

OUTBOX_EVENT_ATTEMPT_RESERVED = "ATTEMPT_RESERVED"
OUTBOX_EVENT_ATTEMPT_SUPERSEDED = "ATTEMPT_SUPERSEDED"
OUTBOX_EVENT_ATTEMPT_VERIFIED = "ATTEMPT_VERIFIED"
OUTBOX_EVENT_JOB_COMPLETED = "JOB_COMPLETED"
OUTBOX_EVENT_JOB_FAILED = "JOB_FAILED"

PROVENANCE_OUTBOX_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS provenance_outbox (
    outbox_id TEXT PRIMARY KEY,
    event_type TEXT NOT NULL,
    job_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    attempt_epoch INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    payload_digest TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING'
        CHECK(status IN ('PENDING', 'APPLIED', 'FAILED_DEAD')),
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at TEXT NOT NULL,
    applied_at TEXT
)
"""

PROVENANCE_OUTBOX_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_provenance_outbox_status_created
ON provenance_outbox(status, created_at, outbox_id)
"""

PROVENANCE_OUTBOX_JOB_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_provenance_outbox_job_status
ON provenance_outbox(job_id, status)
"""


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def make_outbox_id(job_id: str, attempt_epoch: int, event_type: str) -> str:
    """Deterministic content-keyed outbox ID for idempotent insertion."""
    material = f"{job_id}\0{attempt_epoch}\0{event_type}".encode()
    return f"outbox_{hashlib.sha256(material).hexdigest()[:32]}"


def ensure_outbox_schema(connection: sqlite3.Connection) -> None:
    """Create the ``provenance_outbox`` table and indexes if absent."""
    connection.execute(PROVENANCE_OUTBOX_TABLE_SQL)
    connection.execute(PROVENANCE_OUTBOX_INDEX_SQL)
    connection.execute(PROVENANCE_OUTBOX_JOB_INDEX_SQL)


def insert_outbox_event_tx(
    connection: sqlite3.Connection,
    *,
    event_type: str,
    job_id: str,
    attempt_id: str,
    attempt_epoch: int,
    payload: dict[str, Any],
    created_at: str | None = None,
) -> str:
    """Insert an outbox event inside the caller's open SQLite transaction."""
    if not event_type or not job_id or not attempt_id:
        raise ValueError("outbox event requires event_type, job_id, and attempt_id")
    if isinstance(attempt_epoch, bool) or attempt_epoch < 0:
        raise ValueError("attempt_epoch must be a non-negative integer")
    outbox_id = make_outbox_id(job_id, attempt_epoch, event_type)
    payload_json = canonical_json(payload)
    payload_digest = digest_of(payload)
    ts = created_at or _utc_iso()
    connection.execute(
        """
        INSERT INTO provenance_outbox (
            outbox_id, event_type, job_id, attempt_id, attempt_epoch,
            payload_json, payload_digest, status, attempts, last_error,
            created_at, applied_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING', 0, NULL, ?, NULL)
        ON CONFLICT(outbox_id) DO NOTHING
        """,
        (
            outbox_id,
            event_type,
            job_id,
            attempt_id,
            attempt_epoch,
            payload_json,
            payload_digest,
            ts,
        ),
    )
    return outbox_id


@dataclass(frozen=True)
class OutboxEvent:
    """Immutable view of one ``provenance_outbox`` row."""

    outbox_id: str
    event_type: str
    job_id: str
    attempt_id: str
    attempt_epoch: int
    payload_json: str
    payload_digest: str
    status: str
    attempts: int
    last_error: str | None
    created_at: str
    applied_at: str | None


@dataclass(frozen=True)
class OutboxReconcileReport:
    """Summary returned by :meth:`OutboxReconciler.reconcile_pending`."""

    scanned: int
    applied: int
    already_applied: int
    failed: int
    errors: tuple[str, ...] = ()


#: Fairness toggle for drain selection (module-level because
#: ``reconcile_queue_provenance`` builds a fresh store per pass while the
#: alternation must persist ACROSS passes). Protected by a lock: several
#: threads may reconcile the same sidecar concurrently. ``alternate`` (the
#: default) hands every other pass to the failed batch first, so endless
#: clean arrivals cannot starve recoverable failures (counterexample 1) and
#: a failing batch cannot starve healthy rows (the original clean-first
#: guarantee). Tests and operators may pin a mode explicitly for
#: deterministic ordering.
_PASS_PREFERENCE_LOCK = threading.Lock()
_PASS_PREFERENCE_MODE = "alternate"  # "alternate" | "clean_first" | "failed_first"
_PASS_PREFERENCE_ALTERNATOR = False
#: Ordering WITHIN the failing bucket, independent of class direction:
#: ``attempts_first`` surfaces low-attempt (possibly recoverable) rows,
#: ``created_first`` surfaces the oldest rows. The default alternates both
#: dimensions per pass so NEITHER ordering can starve the other class of
#: row under a supported workload (F03: continuous arrivals of new
#: low-attempt failures must not bury older recoverable rows, and CE2's
#: >batch-limit permanent failures must not bury later recoverable ones).
_FAILED_ORDER_MODE = "alternate"  # "alternate" | "attempts_first" | "created_first"
_FAILED_ORDER_ALTERNATOR = False


def set_provenance_pass_preference(mode: str | None, *, failed_order: str | None = None) -> None:
    """Pin or restore the two independent selection dimensions.

    ``mode``: ``clean_first`` / ``failed_first`` / ``None`` (alternate).
    ``failed_order``: ``attempts_first`` / ``created_first`` / ``None``
    (alternate) — ordering within the failing bucket.
    """
    global _PASS_PREFERENCE_MODE, _FAILED_ORDER_MODE
    if mode is None:
        mode = "alternate"
    if mode not in {"alternate", "clean_first", "failed_first"}:
        raise ValueError(f"unknown pass preference: {mode!r}")
    if failed_order is None:
        failed_order = "alternate"
    if failed_order not in {"alternate", "attempts_first", "created_first"}:
        raise ValueError(f"unknown failed-bucket order: {failed_order!r}")
    with _PASS_PREFERENCE_LOCK:
        _PASS_PREFERENCE_MODE = mode
        _FAILED_ORDER_MODE = failed_order


def _next_pass_failed_first() -> bool:
    """Consume one class-direction preference (under the module lock)."""
    global _PASS_PREFERENCE_ALTERNATOR
    with _PASS_PREFERENCE_LOCK:
        if _PASS_PREFERENCE_MODE == "failed_first":
            return True
        if _PASS_PREFERENCE_MODE == "clean_first":
            return False
        _PASS_PREFERENCE_ALTERNATOR = not _PASS_PREFERENCE_ALTERNATOR
        return _PASS_PREFERENCE_ALTERNATOR


def _next_failed_order_attempts_first() -> bool:
    """Consume one within-failed-bucket ordering preference (F03)."""
    global _FAILED_ORDER_ALTERNATOR
    with _PASS_PREFERENCE_LOCK:
        if _FAILED_ORDER_MODE == "attempts_first":
            return True
        if _FAILED_ORDER_MODE == "created_first":
            return False
        _FAILED_ORDER_ALTERNATOR = not _FAILED_ORDER_ALTERNATOR
        return _FAILED_ORDER_ALTERNATOR


class ProvenanceOutboxStore:
    """SQLite store for ``provenance_outbox`` (co-located with the job queue DB)."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        memory_connection: sqlite3.Connection | None = None,
    ) -> None:
        if db_path is None and memory_connection is None:
            raise ValueError("ProvenanceOutboxStore requires db_path or memory_connection")
        self._db_path = Path(db_path) if db_path is not None else None
        self._memory_connection = memory_connection
        self.ensure_schema()

    @contextmanager
    def _connection(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        if self._memory_connection is not None:
            try:
                yield self._memory_connection
            except Exception:
                self._memory_connection.rollback()
                raise
            else:
                self._memory_connection.commit()
            return
        assert self._db_path is not None
        conn = sqlite3.connect(str(self._db_path), timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
        except Exception:
            if write:
                conn.execute("ROLLBACK")
            raise
        else:
            if write:
                conn.execute("COMMIT")
        finally:
            conn.close()

    def ensure_schema(self) -> None:
        with self._connection(write=True) as conn:
            ensure_outbox_schema(conn)

    def enqueue(
        self,
        *,
        event_type: str,
        job_id: str,
        attempt_id: str,
        attempt_epoch: int,
        payload: dict[str, Any],
        created_at: str | None = None,
    ) -> str:
        with self._connection(write=True) as conn:
            return insert_outbox_event_tx(
                conn,
                event_type=event_type,
                job_id=job_id,
                attempt_id=attempt_id,
                attempt_epoch=attempt_epoch,
                payload=payload,
                created_at=created_at,
            )

    @staticmethod
    def _from_row(row: sqlite3.Row) -> OutboxEvent:
        return OutboxEvent(
            outbox_id=str(row["outbox_id"]),
            event_type=str(row["event_type"]),
            job_id=str(row["job_id"]),
            attempt_id=str(row["attempt_id"]),
            attempt_epoch=int(row["attempt_epoch"]),
            payload_json=str(row["payload_json"]),
            payload_digest=str(row["payload_digest"]),
            status=str(row["status"]),
            attempts=int(row["attempts"]),
            last_error=str(row["last_error"]) if row["last_error"] is not None else None,
            created_at=str(row["created_at"]),
            applied_at=str(row["applied_at"]) if row["applied_at"] is not None else None,
        )

    def list_pending(
        self, *, limit: int = 100, failed_first: bool | None = None
    ) -> list[OutboxEvent]:
        """Return drain-eligible pending events using only existing columns.

        Two rules make recovery starvation-free without any schema change:

        * **Alternating bucket priority** — rows are ordered by a two-bucket
          priority (currently-failing ``last_error IS NOT NULL`` vs healthy)
          with the *direction* chosen per call: ``failed_first=True`` retries
          the failing batch, ``False`` drains healthy rows first, and ``None``
          (the default) alternates via the module toggle. Either class is
          therefore selected within one pass of the other class receiving a
          full batch: endless clean arrivals cannot starve recoverable
          failures (counterexample 1) and a failing batch can never occupy
          the whole batch and starve independent, currently-healthy later
          events (counterexamples 2/4). Ordering WITHIN the failing bucket
          alternates per pass between least-tried (``attempts`` ASC — so
          recoverable rows surface ahead of rows that keep burning retries,
          counterexample 2) and oldest-first (``created_at`` — so older
          recoverable rows are never buried by a continuous stream of fresh
          low-attempt failures, F03). Within the healthy bucket the durable
          ``created_at, outbox_id`` order is always preserved, so a healthy
          chain still drains head-first in one pass.

        * **Failing-predecessor guard** — within one ``job_id``, a row whose
          earlier event is still PENDING *and currently failing*
          (``last_error IS NOT NULL``) is held back, so a dependent tail is
          never selected past a known-failing predecessor (no dependent
          reordering across passes). ``FAILED_DEAD`` predecessors are
          terminal and hold nothing back; previously-applied-then-replayed
          predecessors have ``last_error = NULL`` and hold nothing back.

        A poison chain stays honestly ``PENDING`` with ``attempts`` /
        ``last_error`` visible until it applies or an operator dead-letters it
        through the existing ``FAILED_DEAD`` + ``requeue_dead_letters`` path;
        there is deliberately no invented skip/backoff column.
        """
        if limit < 1:
            raise ValueError("limit must be >= 1")
        if failed_first is None:
            failed_first_param = _next_pass_failed_first()
            attempts_first_param = _next_failed_order_attempts_first()
        else:
            failed_first_param = bool(failed_first)
            # Explicit class direction keeps the within-bucket dimension on
            # its own default alternation unless the caller pins it via the
            # module setter (tests pin both for determinism).
            attempts_first_param = _next_failed_order_attempts_first()
        with self._connection(write=False) as conn:
            rows = conn.execute(
                """
                SELECT * FROM provenance_outbox AS head
                WHERE head.status = 'PENDING'
                  AND NOT EXISTS (
                    SELECT 1 FROM provenance_outbox AS earlier
                    WHERE earlier.job_id = head.job_id
                      AND earlier.status = 'PENDING'
                      AND earlier.last_error IS NOT NULL
                      AND (earlier.created_at < head.created_at
                           OR (earlier.created_at = head.created_at
                               AND earlier.outbox_id < head.outbox_id))
                  )
                ORDER BY CASE WHEN head.last_error IS NULL THEN
                            CASE WHEN ? THEN 1 ELSE 0 END
                            ELSE CASE WHEN ? THEN 0 ELSE 1 END END,
                         CASE WHEN head.last_error IS NULL THEN 0
                              ELSE CASE WHEN ? THEN head.attempts ELSE 0 END
                         END ASC,
                         head.created_at ASC, head.outbox_id ASC
                LIMIT ?
                """,
                (
                    int(failed_first_param),
                    int(failed_first_param),
                    int(attempts_first_param),
                    limit,
                ),
            ).fetchall()
        return [self._from_row(row) for row in rows]

    def list_all(self) -> list[OutboxEvent]:
        with self._connection(write=False) as conn:
            rows = conn.execute(
                "SELECT * FROM provenance_outbox ORDER BY created_at ASC, outbox_id ASC"
            ).fetchall()
        return [self._from_row(row) for row in rows]

    def mark_applied(self, outbox_id: str, *, applied_at: str | None = None) -> bool:
        ts = applied_at or _utc_iso()
        with self._connection(write=True) as conn:
            cur = conn.execute(
                """
                UPDATE provenance_outbox
                SET status = 'APPLIED', attempts = attempts + 1,
                    applied_at = ?, last_error = NULL
                WHERE outbox_id = ? AND status = 'PENDING'
                """,
                (ts, outbox_id),
            )
            return cur.rowcount == 1

    def record_failure(self, outbox_id: str, *, error: str, dead_letter: bool = False) -> bool:
        next_status = "FAILED_DEAD" if dead_letter else "PENDING"
        with self._connection(write=True) as conn:
            cur = conn.execute(
                """
                UPDATE provenance_outbox
                SET status = ?, attempts = attempts + 1, last_error = ?
                WHERE outbox_id = ? AND status = 'PENDING'
                """,
                (next_status, error[:1000], outbox_id),
            )
            return cur.rowcount == 1

    def requeue_dead_letters(self, *, limit: int = 100) -> int:
        """Return up to ``limit`` dead-lettered rows to PENDING for a retry.

        Dead letters are terminal by default; an operator who has repaired the
        payload or the graph may explicitly reopen them.  The original attempt
        counter and last error are retained until the next failure/applied
        transition, so the audit trail is not erased.
        """
        if limit < 1:
            raise ValueError("limit must be >= 1")
        with self._connection(write=True) as conn:
            cur = conn.execute(
                """
                UPDATE provenance_outbox
                SET status = 'PENDING', applied_at = NULL
                WHERE outbox_id IN (
                    SELECT outbox_id FROM provenance_outbox
                    WHERE status = 'FAILED_DEAD'
                    ORDER BY created_at ASC, outbox_id ASC
                    LIMIT ?
                )
                """,
                (limit,),
            )
            return cur.rowcount


class OutboxReconciler:
    """Idempotent reconciler draining ``provenance_outbox`` into ``CreativeGraph``."""

    def __init__(self, outbox_store: ProvenanceOutboxStore, graph: CreativeGraph) -> None:
        self._outbox = outbox_store
        self._graph = graph

    def reconcile_pending(self, *, limit: int = 100) -> OutboxReconcileReport:
        pending = self._outbox.list_pending(limit=limit)
        applied = 0
        already_applied = 0
        failed = 0
        errors: list[str] = []
        # In-batch dependency hold (counterexamples 3/8): a job whose event
        # failed *non-dead* earlier in this same materialized batch must not
        # have its later events applied behind it — they stay honestly
        # PENDING with no attempt consumed. DEAD failures are terminal by
        # existing policy and deliberately do NOT hold successors: the
        # predecessor can never recover, so its dependents must keep flowing
        # to a terminal state rather than queue forever behind a dead head.
        held_jobs: set[str] = set()

        for event in pending:
            if event.job_id in held_jobs:
                continue
            try:
                payload = json.loads(event.payload_json)
                if not isinstance(payload, dict):
                    raise ValueError("outbox payload_json is not a JSON object")
                if digest_of(payload) != event.payload_digest:
                    raise ValueError("outbox payload_digest mismatch (tampered payload)")
                self._apply_event(event, payload)
                if self._outbox.mark_applied(event.outbox_id):
                    applied += 1
                else:
                    already_applied += 1
            except Exception as exc:  # noqa: BLE001 - fail closed per record
                failed += 1
                msg = f"{event.outbox_id}: {type(exc).__name__}: {exc}"
                errors.append(msg)
                dead = isinstance(exc, (ValueError, json.JSONDecodeError))
                self._outbox.record_failure(event.outbox_id, error=str(exc), dead_letter=dead)
                if not dead:
                    held_jobs.add(event.job_id)

        return OutboxReconcileReport(
            scanned=len(pending),
            applied=applied,
            already_applied=already_applied,
            failed=failed,
            errors=tuple(errors),
        )

    def _apply_event(self, event: OutboxEvent, payload: dict[str, Any]) -> None:
        job_identity = {"job_id": event.job_id}
        job_payload: dict[str, Any] = {
            "job_id": event.job_id,
            "job_type": str(payload.get("job_type") or "creative_render"),
        }
        if payload.get("project_id") is not None:
            job_payload["project_id"] = str(payload["project_id"])
        base_rev = payload.get("base_revision_id") or payload.get("revision_id")
        if base_rev is not None:
            job_payload["base_revision_id"] = str(base_rev)

        job_node_id = node_identity("COMMAND", job_identity)
        existing_job = self._graph.get_node(job_node_id)
        if existing_job is not None and existing_job.status in TERMINAL_STATUSES:
            job_res_id = existing_job.node_id
        else:
            job_res = self._graph.put_node(
                kind="COMMAND",
                identity=job_identity,
                payload=job_payload,
                logical_entity_id=f"job:{event.job_id}",
                revision_id=f"job:{event.job_id}",
                source="outbox_reconciler",
                upgrade_only=True,
            )
            assert job_res.node is not None
            job_res_id = job_res.node.node_id

        attempt_identity = {
            "job_id": event.job_id,
            "attempt_epoch": event.attempt_epoch,
        }
        attempt_payload: dict[str, Any] = {
            "job_id": event.job_id,
            "attempt_id": event.attempt_id,
            "attempt_epoch": event.attempt_epoch,
            "event_type": event.event_type,
        }
        for key in ("worker_id", "project_id", "revision_id", "error"):
            if payload.get(key) is not None:
                attempt_payload[key] = payload[key]

        attempt_status_tier = EpistemicStatus.HYPOTHESIS
        evidence_digest: str | None = None
        raw_ev = payload.get("evidence_digest")
        if isinstance(raw_ev, str) and raw_ev.startswith("sha256:"):
            attempt_status_tier = EpistemicStatus.MEASURED_EVIDENCE
            evidence_digest = raw_ev

        attempt_node_id = node_identity("EXECUTION", attempt_identity)
        existing_attempt = self._graph.get_node(attempt_node_id)
        if existing_attempt is not None and existing_attempt.status in TERMINAL_STATUSES:
            attempt_res_id = existing_attempt.node_id
        else:
            if (
                existing_attempt is not None
                and existing_attempt.epistemic_status is not EpistemicStatus.HYPOTHESIS
                and attempt_status_tier is EpistemicStatus.HYPOTHESIS
            ):
                attempt_status_tier = existing_attempt.epistemic_status
                evidence_digest = evidence_digest or existing_attempt.evidence_digest
            attempt_res = self._graph.put_node(
                kind="EXECUTION",
                identity=attempt_identity,
                payload=attempt_payload,
                logical_entity_id=f"attempt:{event.attempt_id}",
                revision_id=f"epoch:{event.attempt_epoch}",
                epistemic_status=attempt_status_tier,
                evidence_digest=evidence_digest,
                source="outbox_reconciler",
                upgrade_only=True,
            )
            assert attempt_res.node is not None
            attempt_res_id = attempt_res.node.node_id
        self._graph.put_edge(
            relation="COMMAND_EXECUTED_AS",
            src=job_res_id,
            dst=attempt_res_id,
            payload={"attempt_epoch": event.attempt_epoch},
            source="outbox_reconciler",
            upgrade_only=True,
        )

        if event.event_type == OUTBOX_EVENT_ATTEMPT_SUPERSEDED:
            cur = self._graph.get_node(attempt_res_id)
            if cur is not None and cur.status not in TERMINAL_STATUSES:
                self._graph.set_status(
                    attempt_res_id,
                    "superseded",
                    superseded_by=str(payload.get("superseded_by") or "") or None,
                )
            return

        if event.event_type == OUTBOX_EVENT_JOB_FAILED:
            cur = self._graph.get_node(attempt_res_id)
            if cur is not None and cur.status not in TERMINAL_STATUSES:
                self._graph.set_status(attempt_res_id, "invalidated")
            return

        if event.event_type in (OUTBOX_EVENT_ATTEMPT_VERIFIED, OUTBOX_EVENT_JOB_COMPLETED):
            artifact_digest = payload.get("artifact_digest") or payload.get("content_digest")
            if isinstance(artifact_digest, str) and artifact_digest.startswith("sha256:"):
                art_payload: dict[str, Any] = {
                    "job_id": event.job_id,
                    "attempt_id": event.attempt_id,
                    "attempt_epoch": event.attempt_epoch,
                    "content_digest": artifact_digest,
                }
                lineage_keys = (
                    "project_id",
                    "base_revision_id",
                    "accepted_revision_id",
                    "input_asset_version_ids",
                    "output_asset_version_id",
                    "verification_proof_digest",
                    "artifact_path",
                )
                for key in lineage_keys:
                    if payload.get(key) is not None:
                        art_payload[key] = payload[key]
                # The envelope verifier compares the node's artifact digest to
                # the envelope's bare-hex ``artifact_sha256``; record it in the
                # payload (the raw event only carries the prefixed digest).
                art_payload.setdefault("artifact_sha256", artifact_digest.removeprefix("sha256:"))
                ev_digest = (
                    str(payload["verification_proof_digest"])
                    if isinstance(payload.get("verification_proof_digest"), str)
                    and str(payload["verification_proof_digest"]).startswith("sha256:")
                    else artifact_digest
                )
                art_identity = {
                    "job_id": event.job_id,
                    "attempt_epoch": event.attempt_epoch,
                    "content_digest": artifact_digest,
                }
                art_node_id = node_identity("ARTIFACT", art_identity)
                existing_art = self._graph.get_node(art_node_id)
                if existing_art is not None:
                    # ATTEMPT_VERIFIED and JOB_COMPLETED address this same artifact
                    # node, and only the completed event carries the full lineage.
                    # Whichever lands last must not erase the other's facts, or the
                    # node's passport loses its base/accepted revision binding.
                    for key in lineage_keys:
                        if (
                            art_payload.get(key) is None
                            and existing_art.payload.get(key) is not None
                        ):
                            art_payload[key] = existing_art.payload[key]
                raw_proof = payload.get("verification_proof")
                parsed_proof = (
                    EpistemicProof.from_dict(raw_proof) if isinstance(raw_proof, dict) else None
                )
                if existing_art is not None and (
                    existing_art.status in TERMINAL_STATUSES
                    or existing_art.epistemic_status is EpistemicStatus.VERIFIED_COMMIT
                ):
                    art_res_id = existing_art.node_id
                else:
                    art_res = self._graph.put_node(
                        kind="ARTIFACT",
                        identity=art_identity,
                        payload=art_payload,
                        logical_entity_id=f"artifact:{event.job_id}:{artifact_digest}",
                        revision_id=str(
                            payload.get("accepted_revision_id")
                            or payload.get("base_revision_id")
                            or f"epoch:{event.attempt_epoch}"
                        ),
                        content_digest=artifact_digest,
                        epistemic_status=EpistemicStatus.MEASURED_EVIDENCE,
                        evidence_digest=ev_digest,
                        source="outbox_reconciler",
                        upgrade_only=True,
                    )
                    assert art_res.node is not None
                    art_res_id = art_res.node.node_id
                self._graph.put_edge(
                    relation="EXECUTION_PRODUCED_ARTIFACT",
                    src=attempt_res_id,
                    dst=art_res_id,
                    payload={"attempt_epoch": event.attempt_epoch},
                    epistemic_status=EpistemicStatus.MEASURED_EVIDENCE,
                    evidence_digest=ev_digest,
                    source="outbox_reconciler",
                    upgrade_only=True,
                )
                if parsed_proof is not None and (
                    existing_art is None
                    or existing_art.epistemic_status is not EpistemicStatus.VERIFIED_COMMIT
                ):
                    self._graph.commit_verified_revision(
                        node_id=art_res_id,
                        verification_proof=parsed_proof,
                        evidence_digest=ev_digest,
                    )
                # Materialize every declared input asset as its graph node and
                # the derivation edge, the way the stage-2b reconciler does:
                # the envelope verifier requires each input id to resolve to an
                # ARTIFACT ancestor of this node (identity-matched, not payload
                # scanned).  Events without input ids leave the graph untouched.
                project_for_assets = str(payload.get("project_id") or "")
                raw_inputs = payload.get("input_asset_version_ids")
                input_ids = (
                    sorted({str(value) for value in raw_inputs if str(value)})
                    if isinstance(raw_inputs, (list, tuple))
                    else []
                )
                if project_for_assets and input_ids:
                    for input_id in input_ids:
                        asset_identity = {
                            "project_id": project_for_assets,
                            "asset_version_id": input_id,
                        }
                        asset_node_id = node_identity("ARTIFACT", asset_identity)
                        if self._graph.get_node(asset_node_id) is None:
                            self._graph.put_node(
                                kind="ARTIFACT",
                                identity=asset_identity,
                                payload={"asset_version_id": input_id},
                                logical_entity_id=(
                                    f"asset_version:{project_for_assets}:{input_id}"
                                ),
                                revision_id=input_id,
                                content_digest="sha256:"
                                + hashlib.sha256(
                                    f"{project_for_assets}:{input_id}".encode()
                                ).hexdigest(),
                                source="outbox_reconciler",
                                upgrade_only=True,
                            )
                        expected_edge = edge_identity(
                            "ARTIFACT_DERIVED_FROM", asset_node_id, art_res_id
                        )
                        if self._graph.get_edge(expected_edge) is None:
                            self._graph.put_edge(
                                relation="ARTIFACT_DERIVED_FROM",
                                src=asset_node_id,
                                dst=art_res_id,
                                payload={"project_id": project_for_assets},
                                source="outbox_reconciler",
                                upgrade_only=True,
                            )


# --------------------------------------------------------------------------- #
# Stage 2-B closure bridges (task-282-slice-3)
#
# ``stage2b_closure`` is the *durable* outbox/reconciler pair (its own WAL store,
# its own closed event vocabulary, replay into the one durable graph). This
# module is the Wave-2 outbox written inside the queue's transaction. They are
# two different mechanisms on purpose, so the bridge is explicit and lazy:
# importing it must not drag the spine DTO or the approval key ring into a
# process that only appends queue-side outbox rows.
# --------------------------------------------------------------------------- #
def open_stage2b_outbox(db_path: str | Path) -> DurableProvenanceOutboxStore:
    """Open the durable Stage 2-B outbox store on ``db_path``."""
    from nexus_ai_agent.provenance.stage2b_closure import DurableProvenanceOutboxStore

    return DurableProvenanceOutboxStore(db_path)


def reconcile_stage2b_outbox(
    store: DurableProvenanceOutboxStore,
    graph: CreativeGraph,
    *,
    batch_size: int = 250,
) -> ReconciliationSummary:
    """Replay pending Stage 2-B events into ``graph`` (idempotent, fail-closed)."""
    from nexus_ai_agent.provenance.stage2b_closure import ProvenanceOutboxReconciler

    return ProvenanceOutboxReconciler(store).reconcile_pending(graph, batch_size=batch_size)


def verify_spine_unification(graph: CreativeGraph, *, project_id: str) -> bool:
    """True when the spine projection and ``graph`` are a lossless round trip."""
    from nexus_ai_agent.provenance.stage2b_closure import SpineCreativeGraphUnifier

    return SpineCreativeGraphUnifier().verify_lossless_roundtrip(graph, project_id=project_id)


__all__ = [
    "OUTBOX_EVENT_ATTEMPT_RESERVED",
    "OUTBOX_EVENT_ATTEMPT_SUPERSEDED",
    "OUTBOX_EVENT_ATTEMPT_VERIFIED",
    "OUTBOX_EVENT_JOB_COMPLETED",
    "OUTBOX_EVENT_JOB_FAILED",
    "PROVENANCE_OUTBOX_INDEX_SQL",
    "PROVENANCE_OUTBOX_TABLE_SQL",
    "OutboxEvent",
    "OutboxHealth",
    "OutboxReconcileReport",
    "OutboxReconciler",
    "ProvenanceOutboxStore",
    "ensure_outbox_schema",
    "insert_outbox_event_tx",
    "make_outbox_id",
    "open_stage2b_outbox",
    "read_outbox_health",
    "reconcile_stage2b_outbox",
    "verify_spine_unification",
]


# --------------------------------------------------------------------------- #
# Read-only outbox health (lane A4)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class OutboxHealth:
    """Read-only health snapshot of the provenance outboxes.

    Deliberately distinguishes *repaired* from *healthy-from-start*:
    ``recovered_count`` counts rows a crash interrupted and a later replay
    completed, while ``replayed_count`` counts rows replayed in that same
    repair run.  A system that crashed and was repaired therefore reports
    ``pending_count == 0`` with ``recovered_count > 0`` and reads as
    :attr:`state` ``"repaired"`` — never as ``"healthy"``.
    """

    pending_count: int
    failed_count: int
    recovered_count: int
    replayed_count: int
    reconciled_count: int
    oldest_pending_age_s: float | None
    last_success_at: str | None

    @property
    def state(self) -> str:
        """``degraded`` > ``repaired`` > ``healthy`` > ``empty``.

        ``repaired`` deliberately outranks ``healthy`` so a repaired system
        can never masquerade as one that was never broken.
        """
        if self.pending_count > 0 or self.failed_count > 0:
            return "degraded"
        if self.recovered_count > 0:
            return "repaired"
        if self.reconciled_count > 0 or self.last_success_at is not None:
            return "healthy"
        return "empty"


def read_outbox_health(
    queue_store: ProvenanceOutboxStore | None = None,
    *,
    stage2b_store: DurableProvenanceOutboxStore | None = None,
    now: datetime | None = None,
) -> OutboxHealth:
    """Snapshot outbox health without writing anything.

    Covers the queue-side ``provenance_outbox`` (``PENDING``/``APPLIED``/
    ``FAILED_DEAD`` rows) and, when a Stage-2b store is supplied, the
    Stage-2b outbox plus its ``reconciliation_audit`` (the only home of
    ``recovered_count``/``replayed_count``).  Counts from both stores are
    summed; ages and timestamps are taken as the most recent/oldest across
    whichever stores are provided.  Read-only: only ``SELECT`` runs.
    """
    if queue_store is None and stage2b_store is None:
        raise ValueError("read_outbox_health requires at least one store")
    moment = now or datetime.now(timezone.utc)
    pending_count = 0
    failed_count = 0
    reconciled_count = 0
    recovered_count = 0
    replayed_count = 0
    oldest_age_s: float | None = None
    last_success_dt: datetime | None = None
    last_success_at: str | None = None

    def _note_oldest(age_s: float) -> None:
        nonlocal oldest_age_s
        oldest_age_s = age_s if oldest_age_s is None else min(oldest_age_s, age_s)

    def _note_success(iso_ts: str | None) -> None:
        nonlocal last_success_dt, last_success_at
        if not iso_ts:
            return
        parsed = datetime.fromisoformat(iso_ts)
        if last_success_dt is None or parsed > last_success_dt:
            last_success_dt = parsed
            last_success_at = iso_ts

    if queue_store is not None:
        with queue_store._connection(write=False) as conn:
            row = conn.execute(
                """
                SELECT
                    SUM(CASE WHEN status = 'PENDING' THEN 1 ELSE 0 END) AS pending,
                    SUM(CASE WHEN status = 'FAILED_DEAD' THEN 1 ELSE 0 END) AS failed,
                    SUM(CASE WHEN status = 'APPLIED' THEN 1 ELSE 0 END) AS applied,
                    MIN(CASE WHEN status = 'PENDING' THEN created_at END)
                        AS oldest_pending,
                    MAX(applied_at) AS last_success
                FROM provenance_outbox
                """
            ).fetchone()
        pending_count += int(row["pending"] or 0)
        failed_count += int(row["failed"] or 0)
        reconciled_count += int(row["applied"] or 0)
        if row["oldest_pending"]:
            oldest = datetime.fromisoformat(str(row["oldest_pending"]))
            _note_oldest((moment - oldest).total_seconds())
        _note_success(str(row["last_success"]) if row["last_success"] else None)

    if stage2b_store is not None:
        with stage2b_store.transaction() as connection:
            audit = connection.execute(
                """
                SELECT COALESCE(SUM(recovered_count), 0) AS recovered,
                       COALESCE(SUM(replayed_count), 0) AS replayed,
                       MAX(finished_at_ns) AS last_finished
                FROM provenance_outbox_reconciliation
                """
            ).fetchone()
            pending_row = connection.execute(
                """
                SELECT COUNT(*) AS pending, MIN(created_at_ns) AS oldest_ns
                FROM provenance_outbox WHERE reconciled_at_ns IS NULL
                """
            ).fetchone()
            stage2b_reconciled = connection.execute(
                "SELECT COUNT(*) AS n FROM provenance_outbox WHERE reconciled_at_ns IS NOT NULL"
            ).fetchone()
        recovered_count += int(audit["recovered"] or 0)
        replayed_count += int(audit["replayed"] or 0)
        reconciled_count += int(stage2b_reconciled["n"] or 0)
        if audit["last_finished"] is not None:
            success_iso = datetime.fromtimestamp(
                int(audit["last_finished"]) / 1_000_000_000, tz=timezone.utc
            ).isoformat()
            _note_success(success_iso)
        pending_count += int(pending_row["pending"] or 0)
        if pending_row["oldest_ns"] is not None:
            now_ns = int(moment.timestamp() * 1_000_000_000)
            _note_oldest((now_ns - int(pending_row["oldest_ns"])) / 1_000_000_000)

    return OutboxHealth(
        pending_count=pending_count,
        failed_count=failed_count,
        recovered_count=recovered_count,
        replayed_count=replayed_count,
        reconciled_count=reconciled_count,
        oldest_pending_age_s=oldest_age_s,
        last_success_at=last_success_at,
    )
