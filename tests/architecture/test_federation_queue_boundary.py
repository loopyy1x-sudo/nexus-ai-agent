"""The federation submission surface must stay a submission, not an executor.

``POST /api/studio/v2/federation/jobs`` exists because the legacy
``execute-golden-pipeline`` route runs the whole pipeline inside the request and
then deletes the workspace.  The value of the new surface is entirely in what it
does *not* do, so this guard pins the three properties that would silently
disappear in a refactor:

1. ``api/studio_federation_queue.py`` imports **no** federation runtime — not at
   module scope, not inside a handler.  An HTTP module that can reach
   ``nexus_ai_agent.creative`` can execute the pipeline inline again.
2. The submission route's only outbound effect is ``queue.enqueue``.
3. The job type it enqueues has both a registered handler and a registered
   artifact verifier, so it can never regress to unverified completion.

These are AST/registry assertions on the shipped tree: no network, no execution.
"""

from __future__ import annotations

import ast
from pathlib import Path

from nexus_ai_agent.adapters.in_process_job_queue import default_artifact_verifiers
from nexus_ai_agent.creative.federation.media_jobs import (
    FEDERATION_GOLDEN_MEDIA_JOB_TYPE,
)
from nexus_ai_agent.worker import default_job_handlers

ROOT = Path(__file__).resolve().parents[2]
SURFACE = ROOT / "src" / "nexus_ai_agent" / "api" / "studio_federation_queue.py"

#: Layers an admission surface must never be able to reach.
FORBIDDEN_PREFIXES = (
    "nexus_ai_agent.creative",
    "nexus_ai_agent.storage",
    "nexus_ai_agent.agents",
    "nexus_ai_agent.llm",
    "nexus_ai_agent.bot",
)


def _tree() -> ast.Module:
    return ast.parse(SURFACE.read_text(encoding="utf-8"), filename=str(SURFACE))


def _imported_modules(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def test_the_submission_module_cannot_reach_an_execution_layer() -> None:
    """A handler-body import counts: ``ast.walk`` sees every scope."""
    imported = _imported_modules(_tree())
    leaked = {
        module
        for module in imported
        if any(module == prefix or module.startswith(prefix + ".") for prefix in FORBIDDEN_PREFIXES)
    }
    assert not leaked, f"{SURFACE.name} imports {sorted(leaked)}"


def test_the_submission_module_never_names_the_pipeline() -> None:
    """Not an import, not a string: the pipeline is not this module's business."""
    text = SURFACE.read_text(encoding="utf-8")
    for forbidden in (
        "run_golden_media_pipeline_v1",
        "run_cinematic_production_pipeline_v2",
        "golden_pipelines",
        "mkdtemp",
    ):
        assert forbidden not in text, f"{SURFACE.name} mentions {forbidden}"


def test_the_submission_route_enqueues() -> None:
    """The one outbound effect: ``queue.enqueue(...)``."""
    calls = [
        node
        for node in ast.walk(_tree())
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "enqueue"
    ]
    assert calls, "the submission route no longer enqueues anything"
    keywords = {keyword.arg for call in calls for keyword in call.keywords}
    assert {"job_type", "idempotency_key", "payload"} <= keywords


def test_the_queued_job_type_has_a_handler_and_a_verifier() -> None:
    """Enqueueing a type nobody drains — or nobody verifies — is the old bug."""
    assert FEDERATION_GOLDEN_MEDIA_JOB_TYPE in default_job_handlers()
    assert FEDERATION_GOLDEN_MEDIA_JOB_TYPE in default_artifact_verifiers()


def test_the_surface_and_the_lane_agree_on_the_job_type() -> None:
    """Two spellings of the same job type would silently disable verification."""
    tree = _tree()
    literal = next(
        node.value.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
        and target.id == "_JOB_TYPE"
        and isinstance(node.value, ast.Constant)
    )
    assert literal == FEDERATION_GOLDEN_MEDIA_JOB_TYPE
