"""Guard the current eight-engine audit against stale reachability claims.

These checks deliberately bind matrix rows to executable production objects:
operation IDs, typed specs, fleet manifests, the authenticated router endpoint,
and the worker/verifier registries. The integration test remains the evidence
for real local queue execution; this module prevents documentation from
silently drifting away from those contracts.
"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi import FastAPI
from fastapi.routing import APIRoute

from nexus_ai_agent.adapters.in_process_job_queue import default_artifact_verifiers
from nexus_ai_agent.api.auth_first_route import AuthFirstRoute
from nexus_ai_agent.api.studio_federation import execute_engine
from nexus_ai_agent.api.studio_federation import router as federation_router
from nexus_ai_agent.api.studio_session import require_studio_caller
from nexus_ai_agent.api.studio_web import install_studio_web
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
        if line.startswith("| Engine | Manifest identity |"):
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


def test_board_zone_is_declared_and_exactly_matches_the_nagar_claim() -> None:
    board = json.loads((REPO_ROOT / ".agents/board.json").read_text(encoding="utf-8"))
    expected_paths = {
        "docs/audits/EIGHT_ENGINE_BASELINE.md",
        "docs/audits/EIGHT_ENGINE_TRUTH_MATRIX.md",
        "tests/architecture/test_nagar_truth_revalidation.py",
    }
    zones = [zone for zone in board["zones"] if zone["id"] == "nagar-truth-revalidation"]
    claims = [
        claim
        for claim in board["claims"]
        if claim["task"] == "task-nagar-truth-revalidation-20261216"
    ]
    assert len(zones) == 1
    assert len(claims) == 1
    assert set(zones[0]["paths"]) == expected_paths
    assert set(claims[0]["exclusive_paths"]) == expected_paths


def test_eight_engine_audit_marks_old_snapshots_historical() -> None:
    baseline = (REPO_ROOT / "docs/audits/EIGHT_ENGINE_BASELINE.md").read_text(encoding="utf-8")
    matrix = (REPO_ROOT / "docs/audits/EIGHT_ENGINE_TRUTH_MATRIX.md").read_text(encoding="utf-8")

    assert "**HISTORICAL SNAPSHOT:**" in baseline
    assert "**Status:** historical snapshot (superseded by §11)" in matrix
    assert "EIGHT_ENGINE_TRUTH_MATRIX.md` §11" in baseline
    assert "not a production-durable queue proof" in matrix
    assert "`STATIC-ONLY L1`" in matrix
    assert "no L4" in matrix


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

    # Verify the production Studio installer mounts this router using the
    # public OpenAPI surface, not FastAPI's version-sensitive route wrappers.
    app = FastAPI()
    install_studio_web(app)
    assert "post" in app.openapi()["paths"][EXECUTE_ENGINE_PATH]


def test_matrix_rows_match_each_runtime_engine_contract() -> None:
    rows = _engine_rows(_current_matrix())
    expected = {engine.upper() for engine in FLAGSHIP_ENGINE_IDS}
    assert set(rows) == expected

    artifact_remeasured = {"atlas", "chronos", "omega"}
    for engine in FLAGSHIP_ENGINE_IDS:
        row = rows[engine.upper()]
        assert len(row) == 15, f"{engine}: unexpected matrix shape {row}"
        assert row[1] == f"`{FLEET_MANIFEST_ID[engine]}`"
        assert row[2] == f"`{ENGINE_OPERATION[engine]}`"
        assert row[3] == f"`{ENGINE_EXECUTE_OPERATION[engine]}`"
        assert "EngineExecuteInput" in row[4]
        assert "extra=forbid" in row[4]
        assert "build_production_registry" in row[5]
        assert "POST /api/studio/v2/federation/execute-engine" in row[6]
        assert "AuthFirstRoute" in row[6]
        assert "require_studio_caller" in row[6]
        assert FEDERATION_ENGINE_EXECUTE_JOB_TYPE in row[7]
        assert "federation_engine_execute_job" in row[8]
        assert "CommandBus" in row[8]
        assert "federation_engine_execute_verifier" in row[9]
        assert "test_all_eight_engines_complete_through_the_queue_with_verified_claims" in row[10]
        assert "`REAL-COMPUTE`" in row[10]
        assert "COMPLETED" in row[10]
        assert "claim `SUCCEEDED`" in row[10]
        assert "queue verifier `PASS`" in row[10]
        assert FLEET_MANIFEST_ID[engine] in row[10]
        if engine in artifact_remeasured:
            assert "REAL-DISK" in row[11] and "remeasured" in row[11]
        else:
            assert "no retained engine output artifact claim" in row[11]
        assert "no browser UI/Bot/engine-specific CLI proof" in row[12]
        assert "UNVERIFIED" in row[13]
        assert "`STATIC-ONLY L1`" in row[14]
        assert "no L4" in row[14]
