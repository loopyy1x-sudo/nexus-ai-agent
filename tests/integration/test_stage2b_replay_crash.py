"""M1..M10 — deterministic crash matrix for Stage 2-B outbox replay (lanes A1/A2).

Invariant under test::

    Reconciled(e)  <=>  NodeComplete(e) and AssetsComplete(e) and EdgesComplete(e)

Every scenario injects one crash at a *fixed* transaction boundary — no sleeps,
no timing, no flakiness — by monkeypatching the graph/store write methods at
their seam (``put_node`` / ``put_edge`` / ``mark_reconciled``).  The first run
dies mid-replay; the second run must repair the topology, drain the pending
window and record the *real* produced edge ids; the third run must be a pure
no-op that touches nothing.

Crash boundaries (identical semantics on pre-fix and fixed code):

    M1  after put_node(ARTIFACT main node), before any asset node
    M2  after the first asset node, before the second (N=3 assets)
    M3  after the last asset node, before any derivation edge
    M4  after the first ARTIFACT_DERIVED_FROM edge, before the second
    M5  after every write, at mark_reconciled entry (before the UPDATE)
    M6  inside mark_reconciled — UPDATE executed, commit rolled back
    M7  rerun after each M1..M6  -> complete topology, pending == 0,
        produced_edge_ids == the real edge set (evidence is topology too)
    M8  third run after each M1..M6 -> fully idempotent, produced_edge_ids
        byte-identical, graph digest unchanged
    M9  zero-asset event: expected edges = 0, still complete + reconciled,
        classified ``recovered`` (a drained crash window is not ``skipped``)
    M10 duplicate assets in one payload: deduped, no duplicate edge

Every M is RED against the pre-A1 ``_replay`` (early return that reconciles a
half-written graph with ``edge_ids=()``); see the mission RED proof.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from nexus_ai_agent.provenance.graph import CreativeGraph, edge_identity
from nexus_ai_agent.provenance.stage2b_closure import (
    DurableProvenanceOutboxStore,
    ProvenanceOutboxReconciler,
    artifact_node_identity,
)

PROJECT_ID = "p1"
JOB_ID = "j1"
ARTIFACT_ID = "art1"
DIGEST = "c" * 64
ASSETS_N3: tuple[str, ...] = ("av1", "av2", "av3")
_START_NS = 1_700_000_000_000_000_000


class Clock:
    """Deterministic monotonic nanosecond clock (no wall time anywhere)."""

    def __init__(self) -> None:
        self._now = _START_NS

    def __call__(self) -> int:
        self._now += 1
        return self._now


class Crash(Exception):
    """Simulated process death at a transaction boundary."""


class CrashInjector:
    """Armed for exactly one reconcile run; raises at one named boundary."""

    def __init__(self, spec: str, *, expected_assets: int) -> None:
        self.spec = spec
        self.expected_assets = expected_assets
        self.fired_at: str | None = None
        self._main_puts = 0
        self._asset_puts = 0
        self._edge_puts = 0

    def _fire(self, label: str) -> None:
        self.fired_at = label
        raise Crash(f"simulated crash [{self.spec}] at {label}")

    # -- graph seams ----------------------------------------------------- #
    def after_put_node(self, identity: dict[str, Any]) -> None:
        if "asset_version_id" in identity:
            self._asset_puts += 1
            if self.spec == "m2" and self._asset_puts == 1:
                self._fire("after_asset_1")
            if self.spec == "m3" and self._asset_puts == self.expected_assets:
                self._fire("after_asset_last")
            return
        if "artifact_id" in identity:
            self._main_puts += 1
            if self.spec == "m1" and self._main_puts == 1:
                self._fire("after_main_node")

    def after_put_edge(self, relation: str) -> None:
        if relation != "ARTIFACT_DERIVED_FROM":
            return
        self._edge_puts += 1
        if self.spec == "m4" and self._edge_puts == 1:
            self._fire("after_edge_1")

    # -- store seams ------------------------------------------------------ #
    def before_mark(self) -> None:
        if self.spec in ("m5", "m9", "m10"):
            self._fire("before_mark")

    def after_mark(self) -> None:
        if self.spec == "m6":
            self._fire("inside_mark_after_update")


class Scenario:
    """One store + graph pair with crash-injectable write seams."""

    def __init__(
        self,
        store: DurableProvenanceOutboxStore,
        graph: CreativeGraph,
        injector_slot: list[CrashInjector | None],
    ) -> None:
        self.store = store
        self.graph = graph
        self._injector_slot = injector_slot
        self.last_injector: CrashInjector | None = None

    def append_event(self, *, assets: tuple[str, ...] | None = ASSETS_N3) -> str:
        payload: dict[str, Any] = {
            "artifact_id": ARTIFACT_ID,
            "artifact_sha256": DIGEST,
        }
        if assets is not None:
            payload["input_asset_version_ids"] = list(assets)
        event = self.store.append(
            project_id=PROJECT_ID,
            job_id=JOB_ID,
            attempt_id="a1",
            attempt_epoch=1,
            event_type="ARTIFACT_PUBLISHED",
            payload=payload,
            caused_by_queue_txn="txn-1",
        )
        return event.idempotency_key

    def run(self, *, crash: str | None = None, expected_assets: int = 3) -> Any:
        """One reconcile pass; ``crash`` arms the injector for this pass only."""
        injector = CrashInjector(crash, expected_assets=expected_assets) if crash else None
        self._injector_slot[0] = injector
        self.last_injector = injector
        reconciler = ProvenanceOutboxReconciler(self.store, clock_ns=Clock())
        try:
            return reconciler.reconcile_pending(self.graph)
        finally:
            self._injector_slot[0] = None

    # -- assertions ------------------------------------------------------- #
    def expected_edge_ids(self, *, assets: tuple[str, ...] | None = ASSETS_N3) -> tuple[str, ...]:
        if not assets:
            return ()
        artifact = self.graph.find(
            "ARTIFACT", artifact_node_identity(PROJECT_ID, JOB_ID, ARTIFACT_ID)
        )
        assert artifact is not None, "main artifact node missing — cannot name expected edges"
        unique = tuple(sorted({a for a in assets if a}))
        edge_ids: list[str] = []
        for asset_version_id in unique:
            asset = self.graph.find(
                "ARTIFACT",
                {"project_id": PROJECT_ID, "asset_version_id": asset_version_id},
            )
            assert asset is not None, f"asset node {asset_version_id} missing"
            edge_ids.append(edge_identity("ARTIFACT_DERIVED_FROM", asset.node_id, artifact.node_id))
        return tuple(sorted(edge_ids))

    def assert_topology_complete(self, *, assets: tuple[str, ...] | None = ASSETS_N3) -> None:
        artifact = self.graph.find(
            "ARTIFACT", artifact_node_identity(PROJECT_ID, JOB_ID, ARTIFACT_ID)
        )
        assert artifact is not None, "main artifact node is missing"
        unique = tuple(sorted({a for a in (assets or ()) if a}))
        for asset_version_id in unique:
            asset = self.graph.find(
                "ARTIFACT",
                {"project_id": PROJECT_ID, "asset_version_id": asset_version_id},
            )
            assert asset is not None, f"asset node {asset_version_id} is missing"
            edge = self.graph.get_edge(
                edge_identity("ARTIFACT_DERIVED_FROM", asset.node_id, artifact.node_id)
            )
            assert edge is not None, f"derivation edge for {asset_version_id} is missing"
        derived = self.graph.edges(
            artifact.node_id, direction="in", relation="ARTIFACT_DERIVED_FROM"
        )
        assert len(derived) == len(unique), (
            f"expected exactly {len(unique)} derivation edge(s), found {len(derived)}"
        )

    def the_event(self) -> Any:
        events = self.store.all_events()
        assert len(events) == 1, "matrix scenarios use exactly one outbox row"
        return events[0]

    def assert_pending_zero(self) -> None:
        assert self.store.pending_count() == 0, (
            f"pending window did not drain: {self.store.pending_count()} row(s) left"
        )

    def assert_produced_complete(self, *, assets: tuple[str, ...] | None = ASSETS_N3) -> None:
        event = self.the_event()
        assert event.reconciled_at_ns is not None, "row is not reconciled"
        expected = self.expected_edge_ids(assets=assets)
        assert tuple(sorted(event.produced_edge_ids)) == expected, (
            "produced_edge_ids must record the real edge set: "
            f"stored={sorted(event.produced_edge_ids)} expected={list(expected)}"
        )


@pytest.fixture()
def scenario(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Scenario:
    store = DurableProvenanceOutboxStore(tmp_path / "outbox.db", clock_ns=Clock())
    graph = CreativeGraph(tmp_path / "graph.db")
    injector_slot: list[CrashInjector | None] = [None]

    original_put_node = CreativeGraph.put_node
    original_put_edge = CreativeGraph.put_edge
    original_mark = DurableProvenanceOutboxStore.mark_reconciled

    def put_node(self: CreativeGraph, *args: Any, **kwargs: Any) -> Any:
        result = original_put_node(self, *args, **kwargs)
        injector = injector_slot[0]
        if injector is not None:
            identity = kwargs.get("identity")
            if identity is None and len(args) >= 2 and isinstance(args[1], dict):
                identity = args[1]
            injector.after_put_node(dict(identity or {}))
        return result

    def put_edge(self: CreativeGraph, *args: Any, **kwargs: Any) -> Any:
        result = original_put_edge(self, *args, **kwargs)
        injector = injector_slot[0]
        if injector is not None:
            relation = kwargs.get("relation") if "relation" in kwargs else (args[0] if args else "")
            injector.after_put_edge(str(relation))
        return result

    def mark_reconciled(self: DurableProvenanceOutboxStore, *args: Any, **kwargs: Any) -> Any:
        injector = injector_slot[0]
        if injector is not None:
            injector.before_mark()  # M5/M9/M10: die before the UPDATE
        result = original_mark(self, *args, **kwargs)
        if injector is not None:
            injector.after_mark()  # M6: UPDATE done, commit never happens
        return result

    monkeypatch.setattr(CreativeGraph, "put_node", put_node)
    monkeypatch.setattr(CreativeGraph, "put_edge", put_edge)
    monkeypatch.setattr(DurableProvenanceOutboxStore, "mark_reconciled", mark_reconciled)
    return Scenario(store, graph, injector_slot)


# --------------------------------------------------------------------------- #
# M1..M6 — crash, then a full recovery pass must repair everything
# --------------------------------------------------------------------------- #
def _crash_then_recover(
    scenario: Scenario,
    *,
    spec: str,
    fired_at: str,
    assets: tuple[str, ...] | None = ASSETS_N3,
) -> None:
    key = scenario.append_event(assets=assets)
    with pytest.raises(Crash):
        scenario.run(crash=spec, expected_assets=len(assets or ()))
    assert scenario.last_injector is not None and scenario.last_injector.fired_at == fired_at, (
        f"crash for {spec} must fire at {fired_at!r}, "
        f"got {getattr(scenario.last_injector, 'fired_at', None)!r}"
    )
    # The row must still be pending after the crash: nothing was reconciled.
    assert scenario.store.pending_count() == 1, "crash must leave the row pending"

    summary = scenario.run()  # recovery pass (M7 core)
    scenario.assert_topology_complete(assets=assets)
    scenario.assert_pending_zero()
    scenario.assert_produced_complete(assets=assets)
    # A drained crash window is a *recovery*, never a silent skip (A1.4).
    assert summary.recovered == (key,), (
        f"expected {key!r} in recovered, got recovered={summary.recovered} "
        f"replayed={summary.replayed} skipped={summary.skipped}"
    )
    assert key not in summary.skipped, "a repaired row must not be counted skipped"
    assert key not in summary.replayed, "a pre-existing node was not replayed from scratch"


def test_m1_crash_after_artifact_node_before_any_asset(scenario: Scenario) -> None:
    """M1: die right after the main ARTIFACT node lands; assets never start."""
    key = scenario.append_event()
    with pytest.raises(Crash):
        scenario.run(crash="m1", expected_assets=3)
    assert scenario.store.pending_count() == 1
    # Partial state on disk: main node only, no asset, no edge.
    assert (
        scenario.graph.find("ARTIFACT", artifact_node_identity(PROJECT_ID, JOB_ID, ARTIFACT_ID))
        is not None
    )
    nodes = scenario.graph.nodes_for_project(PROJECT_ID)
    assert nodes, "the main node must exist after the M1 crash"
    assert all("asset_version_id" not in node.payload for node in nodes), (
        "no asset node may exist at the M1 crash point"
    )
    summary = scenario.run()
    scenario.assert_topology_complete()
    scenario.assert_pending_zero()
    scenario.assert_produced_complete()
    assert summary.recovered == (key,)
    assert key not in summary.skipped


def test_m2_crash_after_first_asset_before_second(scenario: Scenario) -> None:
    """M2: die after asset 1 of 3; recovery must add assets 2..3 and all edges."""
    _crash_then_recover(scenario, spec="m2", fired_at="after_asset_1", assets=ASSETS_N3)


def test_m3_crash_after_all_assets_before_first_edge(scenario: Scenario) -> None:
    key = scenario.append_event()
    with pytest.raises(Crash):
        scenario.run(crash="m3", expected_assets=3)
    assert scenario.last_injector is not None
    assert scenario.last_injector.fired_at == "after_asset_last"
    assert scenario.store.pending_count() == 1
    # Boundary honesty: at the M3 crash point every asset node exists; the
    # remaining work is edges only. (The pre-fix interleaved writer cannot even
    # reach this boundary — its M3 red comes from the recovery assertions below.)
    artifact = scenario.graph.find(
        "ARTIFACT", artifact_node_identity(PROJECT_ID, JOB_ID, ARTIFACT_ID)
    )
    assert artifact is not None
    for asset_version_id in ASSETS_N3:
        assert (
            scenario.graph.find(
                "ARTIFACT",
                {"project_id": PROJECT_ID, "asset_version_id": asset_version_id},
            )
            is not None
        ), f"asset node {asset_version_id} must exist at the M3 crash point"

    summary = scenario.run()
    scenario.assert_topology_complete()
    scenario.assert_pending_zero()
    scenario.assert_produced_complete()
    assert summary.recovered == (key,)
    assert key not in summary.skipped


def test_m4_crash_after_first_edge_before_second(scenario: Scenario) -> None:
    _crash_then_recover(scenario, spec="m4", fired_at="after_edge_1", assets=ASSETS_N3)


def test_m5_crash_after_all_edges_before_mark_reconciled(scenario: Scenario) -> None:
    """M5: the graph is complete but the row never got its evidence record."""
    _crash_then_recover(scenario, spec="m5", fired_at="before_mark", assets=ASSETS_N3)


def test_m6_crash_inside_mark_reconciled_rollback(scenario: Scenario) -> None:
    """M6: UPDATE ran, commit rolled back — the torn write must not stick."""
    _crash_then_recover(scenario, spec="m6", fired_at="inside_mark_after_update", assets=ASSETS_N3)


# --------------------------------------------------------------------------- #
# M7 — rerun after every crash point: complete topology, pending drained,
#      produced evidence equal to the real edge set
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("spec", ["m1", "m2", "m3", "m4", "m5", "m6"])
def test_m7_rerun_repairs_every_crash_point(scenario: Scenario, spec: str) -> None:
    key = scenario.append_event()
    with pytest.raises(Crash):
        scenario.run(crash=spec, expected_assets=3)
    assert scenario.store.pending_count() == 1
    summary = scenario.run()
    scenario.assert_topology_complete()
    scenario.assert_pending_zero()
    scenario.assert_produced_complete()
    assert summary.recovered == (key,)
    assert summary.skipped == ()


# --------------------------------------------------------------------------- #
# M8 — third run: full idempotency, produced_edge_ids never shrinks
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("spec", ["m1", "m2", "m3", "m4", "m5", "m6"])
def test_m8_third_run_is_a_pure_noop(scenario: Scenario, spec: str) -> None:
    scenario.append_event()
    with pytest.raises(Crash):
        scenario.run(crash=spec, expected_assets=3)
    scenario.run()  # recovery (M7)
    scenario.assert_produced_complete()  # evidence already complete here
    event_after_recovery = scenario.the_event()
    produced_after_recovery = tuple(event_after_recovery.produced_edge_ids)
    digest_after_recovery = scenario.graph.graph_digest()

    third = scenario.run()
    assert third.replayed == () and third.skipped == () and third.recovered == (), (
        f"third run must be a no-op, got {third.to_dict()}"
    )
    event_after_third = scenario.the_event()
    assert tuple(event_after_third.produced_edge_ids) == produced_after_recovery, (
        "produced_edge_ids must never shrink or change on an idempotent rerun: "
        f"before={list(produced_after_recovery)} after={list(event_after_third.produced_edge_ids)}"
    )
    assert scenario.graph.graph_digest() == digest_after_recovery, (
        "graph digest changed on a no-op rerun"
    )
    scenario.assert_pending_zero()
    assert event_after_third.reconciled_at_ns == event_after_recovery.reconciled_at_ns, (
        "an idempotent third run must not re-stamp the reconciled row"
    )


# --------------------------------------------------------------------------- #
# M9 — zero assets: expected edges = 0, still complete, recovered not skipped
# --------------------------------------------------------------------------- #
def test_m9_zero_asset_event_is_complete_and_recovered(scenario: Scenario) -> None:
    key = scenario.append_event(assets=())
    with pytest.raises(Crash):
        scenario.run(crash="m5", expected_assets=0)
    assert scenario.store.pending_count() == 1
    summary = scenario.run()
    scenario.assert_topology_complete(assets=())
    scenario.assert_pending_zero()
    scenario.assert_produced_complete(assets=())
    # The drained crash window must be visible as *recovered*, never laundered
    # into "skipped" (which would mean "clean from the start").
    assert summary.skipped == (), f"a repaired row must not be skipped: skipped={summary.skipped}"
    assert summary.recovered == (key,), f"expected {key!r} in recovered, got {summary.recovered}"


# --------------------------------------------------------------------------- #
# M10 — duplicate assets in one payload: deduped, exactly one edge per asset
# --------------------------------------------------------------------------- #
def test_m10_duplicate_assets_dedupe_without_duplicate_edges(scenario: Scenario) -> None:
    assets = ("av1", "av1", "av2")
    key = scenario.append_event(assets=assets)
    with pytest.raises(Crash):
        scenario.run(crash="m5", expected_assets=2)
    assert scenario.store.pending_count() == 1
    summary = scenario.run()
    scenario.assert_topology_complete(assets=assets)
    scenario.assert_pending_zero()
    scenario.assert_produced_complete(assets=assets)
    assert summary.recovered == (key,)
    # Exactly one edge per *unique* asset — the duplicate payload entry must
    # never materialise a second derivation edge.
    artifact = scenario.graph.find(
        "ARTIFACT", artifact_node_identity(PROJECT_ID, JOB_ID, ARTIFACT_ID)
    )
    assert artifact is not None
    derived = scenario.graph.edges(
        artifact.node_id, direction="in", relation="ARTIFACT_DERIVED_FROM"
    )
    assert len(derived) == 2, f"expected 2 deduped edges, found {len(derived)}"
