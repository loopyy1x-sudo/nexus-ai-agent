"""Guard the current eight-engine audit against stale reachability claims."""

from __future__ import annotations

from pathlib import Path

from nexus_ai_agent.adapters.in_process_job_queue import default_artifact_verifiers
from nexus_ai_agent.creative.federation.engine_operations import ENGINE_EXECUTE_OPERATION
from nexus_ai_agent.creative.federation.worker_adapter import FEDERATION_ENGINE_EXECUTE_JOB_TYPE
from nexus_ai_agent.creative.production_runtime import build_production_registry
from nexus_ai_agent.worker import default_job_handlers

REPO_ROOT = Path(__file__).parents[2]


def test_eight_engine_audit_marks_old_snapshots_historical() -> None:
    baseline = (REPO_ROOT / "docs/audits/EIGHT_ENGINE_BASELINE.md").read_text(encoding="utf-8")
    matrix = (REPO_ROOT / "docs/audits/EIGHT_ENGINE_TRUTH_MATRIX.md").read_text(encoding="utf-8")

    assert "**HISTORICAL SNAPSHOT:**" in baseline
    assert "**Status:** historical snapshot (superseded by §11)" in matrix
    assert "EIGHT_ENGINE_TRUTH_MATRIX.md` §11" in baseline
    assert "## 11. Current-main revalidation" in matrix
    assert "not a production-durable queue proof" in matrix
    assert "no production-like measurement or L4 certification" in matrix


def test_audit_lists_exact_registry_and_worker_operations() -> None:
    runtime_ids = set(build_production_registry().list_operations())
    assert set(ENGINE_EXECUTE_OPERATION.values()) <= runtime_ids

    handlers = default_job_handlers()
    verifiers = default_artifact_verifiers()
    assert FEDERATION_ENGINE_EXECUTE_JOB_TYPE in handlers
    assert FEDERATION_ENGINE_EXECUTE_JOB_TYPE in verifiers

    matrix = (REPO_ROOT / "docs/audits/EIGHT_ENGINE_TRUTH_MATRIX.md").read_text(encoding="utf-8")
    current = matrix.split("## 11. Current-main revalidation", maxsplit=1)[1]
    for engine, operation_id in ENGINE_EXECUTE_OPERATION.items():
        assert f"| {engine.upper()} | `{operation_id}` |" in current
        assert (
            "API reachable; no browser UI/Bot/engine-specific CLI proof; no production-like"
            in current
        )
