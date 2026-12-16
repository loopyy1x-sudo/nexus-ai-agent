"""Guard the current eight-engine audit against stale reachability claims.

These checks deliberately bind matrix rows to executable production objects:
operation IDs, typed specs, fleet manifests, the authenticated router endpoint,
and the worker/verifier registries. The integration test remains the evidence
for real local queue execution; this module prevents documentation from
silently drifting away from those contracts.
"""

from __future__ import annotations

from pathlib import Path

from fastapi.routing import APIRoute

from nexus_ai_agent.adapters.in_process_job_queue import default_artifact_verifiers
from nexus_ai_agent.api.auth_first_route import AuthFirstRoute
from nexus_ai_agent.api.studio_federation import execute_engine
from nexus_ai_agent.api.studio_federation import router as federation_router
from nexus_ai_agent.api.studio_session import require_studio_caller
from nexus_ai_agent.creative.federation.adapters import build_engine_fleet
from nexus_ai_agent.creative.federation.engine_contracts import (
    ENGINE_OPERATION,
    FLAGSHIP_ENGINE_IDS,
    FLEET_MANIFEST_ID,
    EngineExecuteInput,
)
from nexus_ai_agent.creative.federation.engine_operations import ENGINE_EXECUTE_OPERATION
from nexus_ai_agent.creative.federation.worker_adapter import (
    FEDERATION_ENGINE_EXECUTE_JOB_TYPE,
    federation_engine_execute_job,
    federation_engine_execute_verifier,
)
from nexus_ai_agent.creative.production_runtime import build_production_registry
from nexus_ai_agent.creative.render_jobs import FEDERATION_ENGINE_EXECUTION_OPERATIONS
from nexus_ai_agent.worker import default_job_handlers

REPO_ROOT = Path(__file__).parents[2]
EXECUTE_ENGINE_PATH = "/api/studio/v2/federation/execute-engine"


def _current_matrix() -> str:
    matrix = (REPO_ROOT / "docs/audits/EIGHT_ENGINE_TRUTH_MATRIX.md").read_text(encoding="utf-8")
    assert "## 11. Current-main revalidation" in matrix
    return matrix.split("## 11. Current-main revalidation", maxsplit=1)[1]


def _engine_rows(section: str) -> dict[str, list[str]]:
    """Parse the evidence table by row identity; duplicate/missing rows fail."""
    rows: dict[str, list[str]] = {}
    in_table = False
    expected = {engine.upper() for engine in FLAGSHIP_ENGINE_IDS}
    for line in section.splitlines():
        if line.startswith("| Engine | Registered operation |"):
            in_table = True
            continue
        if not in_table:
            continue
        if not line.startswith("|"):
            break
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if not cells or cells[0].startswith("---"):
            continue
        if cells[0] in expected:
            assert cells[0] not in rows, f"duplicate evidence row for {cells[0]}"
            rows[cells[0]] = cells
    return rows


def test_eight_engine_audit_marks_old_snapshots_historical() -> None:
    baseline = (REPO_ROOT / "docs/audits/EIGHT_ENGINE_BASELINE.md").read_text(encoding="utf-8")
    matrix = (REPO_ROOT / "docs/audits/EIGHT_ENGINE_TRUTH_MATRIX.md").read_text(encoding="utf-8")

    assert "**HISTORICAL SNAPSHOT:**" in baseline
    assert "**Status:** historical snapshot (superseded by §11)" in matrix
    assert "EIGHT_ENGINE_TRUTH_MATRIX.md` §11" in baseline
    assert "not a production-durable queue proof" in matrix
    assert "no production-like measurement or L4 certification" in matrix


def test_engine_operation_manifests_and_production_specs_are_bijective() -> None:
    expected_engines = set(FLAGSHIP_ENGINE_IDS)
    assert len(FLAGSHIP_ENGINE_IDS) == 8
    assert set(ENGINE_EXECUTE_OPERATION) == expected_engines
    assert set(ENGINE_OPERATION) == expected_engines
    assert set(FLEET_MANIFEST_ID) == expected_engines
    assert len(set(ENGINE_EXECUTE_OPERATION.values())) == 8
    assert ENGINE_EXECUTE_OPERATION == {
        engine: f"federation.{engine}_execute" for engine in FLAGSHIP_ENGINE_IDS
    }
    assert FEDERATION_ENGINE_EXECUTION_OPERATIONS == frozenset(ENGINE_EXECUTE_OPERATION.values())

    manifests = {adapter.manifest.engine_id: adapter.manifest for adapter in build_engine_fleet()}
    assert set(FLEET_MANIFEST_ID.values()) <= set(manifests)
    registry = build_production_registry()
    runtime_ids = set(registry.list_operations())
    for engine in FLAGSHIP_ENGINE_IDS:
        operation_id = ENGINE_EXECUTE_OPERATION[engine]
        assert operation_id in runtime_ids
        spec = registry.get_spec(operation_id)
        assert spec.operation_id == operation_id
        assert spec.input_model is EngineExecuteInput
        assert spec.requires_opt_in is True

        manifest = manifests[FLEET_MANIFEST_ID[engine]]
        assert manifest.engine_id == FLEET_MANIFEST_ID[engine]
        assert manifest.supported_operations[0] == ENGINE_OPERATION[engine]


def test_canonical_job_type_has_one_worker_and_independent_verifier() -> None:
    handlers = default_job_handlers()
    verifiers = default_artifact_verifiers()
    assert handlers[FEDERATION_ENGINE_EXECUTE_JOB_TYPE] is federation_engine_execute_job
    assert verifiers[FEDERATION_ENGINE_EXECUTE_JOB_TYPE] is federation_engine_execute_verifier


def test_studio_execute_route_is_registered_and_authenticated_before_body_read() -> None:
    routes = [
        route
        for route in federation_router.routes
        if isinstance(route, APIRoute)
        and route.path == EXECUTE_ENGINE_PATH
        and "POST" in (route.methods or set())
    ]
    assert len(routes) == 1
    route = routes[0]
    assert route.endpoint is execute_engine
    assert isinstance(route, AuthFirstRoute)
    assert any(dependency.dependency is require_studio_caller for dependency in route.dependencies)


def test_matrix_rows_match_each_runtime_engine_contract() -> None:
    rows = _engine_rows(_current_matrix())
    expected = {engine.upper() for engine in FLAGSHIP_ENGINE_IDS}
    assert set(rows) == expected

    for engine in FLAGSHIP_ENGINE_IDS:
        row = rows[engine.upper()]
        assert len(row) == 5, f"{engine}: unexpected matrix shape {row}"
        assert row[1] == f"`{ENGINE_EXECUTE_OPERATION[engine]}`"
        assert row[2] == (
            "Yes; authenticated Studio API enqueues the canonical queue job; verifier registered"
        )
        assert "test_all_eight_engines_complete_through_the_queue_with_verified_claims" in row[3]
        assert "COMPLETED" in row[3]
        assert "engine claim `SUCCEEDED`" in row[3]
        assert "queue verifier `PASS`" in row[3]
        assert "no production-like measurement or L4 certification" in row[4]
