"""OperationSpec registration for the eight flagship engine executions.

Wave 3 of the eight-engine reachability work: each flagship engine gets
one registered operation — ``federation.<engine>_execute`` — so the
canonical ``CommandBus`` can dispatch a real engine execution exactly the
way it dispatches every other capability.  This is the module that turns
the fleet from *test-reachable* into *registry-reachable*.

Design rules, each of which some test or gate enforces:

* **Contracts leaf below, adapters only inside the handler.**  Module
  scope imports the studio capability types and :mod:`engine_contracts`
  (both light); ``build_engine_fleet`` is imported inside the handler so
  importing this module never drags the DAG compiler, the media lanes or
  the crypto stack into a minimal process (the same rule
  ``federation.worker_adapter`` follows).
* **The opt-in is declared on the capability, not carried by a
  command.**  Like the six ``*_verify_media`` operations, no pack speaks
  for an engine execution, so ``requires_opt_in=True`` and the bus holds
  it to the composition-root policy set
  (``render_jobs.FEDERATION_ENGINE_EXECUTION_OPERATIONS``).
* **Identity is the payload's idempotency key.**  ``execution_id`` and
  the command id derive from it, so a redelivered submission reproduces
  the same execution instead of minting a second one.
* **The handler returns the engine's claim verbatim** (project and
  history unchanged): a BLOCKED or FAILED engine result is a completed
  execution with a truthful claim, not a handler error.  Handler-level
  problems raise, and the bus converts them into a typed
  ``CommandExecutionError``.
"""

from __future__ import annotations

from typing import Any

from nexus_ai_agent.creative.federation.engine_contracts import (
    FLAGSHIP_ENGINE_IDS,
    EngineExecuteInput,
    plan_execution,
    result_summary,
)
from nexus_ai_agent.creative.studio.capabilities import (
    OperationContext,
    OperationOutcome,
    OperationSpec,
    PermissionLevel,
)
from nexus_ai_agent.creative.studio.models import Project

#: The domain every flagship execution lives under.  One category domain
#: (not one domain per engine) keeps ``list_operations("federation")`` the
#: single answer to "what can the queue execute through an engine?".
FEDERATION_DOMAIN = "federation"

#: Declared operation ids — scanned by ``nagar.sources`` as OPERATION_*
#: constants so declaration parity stays bidirectionally pinned against
#: the runtime registry.  Two-segment ids on purpose: the declaration
#: token grammar is ``domain.name``, and widening it for one family would
#: weaken every other scan that relies on it.
OPERATION_AETHEL_EXECUTE = "federation.aethel_execute"
OPERATION_TITAN_EXECUTE = "federation.titan_execute"
OPERATION_ATLAS_EXECUTE = "federation.atlas_execute"
OPERATION_MORPHEUS_EXECUTE = "federation.morpheus_execute"
OPERATION_CHRONOS_EXECUTE = "federation.chronos_execute"
OPERATION_OMEGA_EXECUTE = "federation.omega_execute"
OPERATION_VERITAS_EXECUTE = "federation.veritas_execute"
OPERATION_PROMETHEUS_EXECUTE = "federation.prometheus_execute"

#: ``engine_id ->`` its declared operation id (the registry key).
ENGINE_EXECUTE_OPERATION: dict[str, str] = {
    "aethel": OPERATION_AETHEL_EXECUTE,
    "titan": OPERATION_TITAN_EXECUTE,
    "atlas": OPERATION_ATLAS_EXECUTE,
    "morpheus": OPERATION_MORPHEUS_EXECUTE,
    "chronos": OPERATION_CHRONOS_EXECUTE,
    "omega": OPERATION_OMEGA_EXECUTE,
    "veritas": OPERATION_VERITAS_EXECUTE,
    "prometheus": OPERATION_PROMETHEUS_EXECUTE,
}


def _execute_handler(engine: str) -> Any:
    """Build the pure handler for ``federation.<engine>_execute``.

    The handler is a named function (the ladder refuses lambdas), binds
    exactly one engine (a command cannot retarget it), and touches the
    fleet only when it runs.
    """

    def handler(project: Project, context: OperationContext) -> OperationOutcome:
        typed = EngineExecuteInput.model_validate(context.input_data)
        selected = typed.resolved_engine()
        if selected != engine:
            raise ValueError(
                f"input names engine {selected!r} but this operation executes "
                f"{engine!r}; dispatch the matching federation operation instead"
            )
        # The bus validates against EngineExecuteInput too; re-validating
        # here keeps direct handler calls (tests, future surfaces) honest.
        workspace_root = typed.workspace_root
        if workspace_root is None:
            raise ValueError(
                "engine execution requires a workspace_root: the producer owns "
                "the directory lifecycle and must name it in the payload"
            )
        # Job-scoped roots, created before the adapter runs: the adapter's
        # containment guard reads assets from and writes staging into these
        # two directories and nothing else.
        from pathlib import Path

        Path(workspace_root, "assets").mkdir(parents=True, exist_ok=True)
        Path(workspace_root, "staging").mkdir(parents=True, exist_ok=True)

        plan = plan_execution(
            typed,
            project_id=str(project.project_id),
            workspace_root=workspace_root,
        )

        # Heavy import stays inside the handler: this module must be
        # importable by a minimal drain process (worker handler map) and
        # by the declaration scan without pulling the federation stack.
        from nexus_ai_agent.creative.federation.adapters import build_engine_fleet

        adapter = next(
            (
                member
                for member in build_engine_fleet()
                if member.manifest.supported_operations
                and member.manifest.supported_operations[0] == plan.operation_id
            ),
            None,
        )
        if adapter is None:
            # No fleet member executes this operation — an honest refusal,
            # never a synthetic result.  (Hyperion, for example, has a
            # Studio verification port but no adapter, so it has no
            # federation operation either.)
            raise ValueError(f"no fleet adapter executes {plan.operation_id!r}")

        result = adapter.execute(plan.request)
        return OperationOutcome(
            project=project,
            history=context.history,
            output=result_summary(result),
        )

    handler.__name__ = f"_execute_with_{engine}_engine"
    handler.__doc__ = (
        f"Execute the {engine.upper()} flagship engine through its fleet adapter.\n\n"
        "The claim returned is the engine's own result: a BLOCKED or FAILED\n"
        "status is a completed execution reported truthfully, while a\n"
        "handler-level problem raises and becomes a typed dispatch error."
    )
    return handler


def register_engine_execute_operations(registry: Any) -> Any:
    """Register the eight flagship executions into *registry*.

    Called by ``creative.production_runtime.build_production_registry``
    right after the six verification capabilities, so every production
    bus (and the declaration scan, which reads the same registry) sees
    one world.  Not by the pack engine itself: the substrate may not
    import L4 ``creative.federation`` (R31), so the composition root
    binds it exactly like the perception gate.
    """
    registry.register_domain(
        FEDERATION_DOMAIN,
        "NAGAR Engine Federation flagship executions",
    )
    for engine in FLAGSHIP_ENGINE_IDS:
        registry.register_operation(
            FEDERATION_DOMAIN,
            engine,
            OperationSpec(
                operation_id=ENGINE_EXECUTE_OPERATION[engine],
                description=(
                    f"Execute the {engine.upper()} flagship engine through its "
                    "federation adapter; refuses honestly when the fleet has "
                    "no adapter for it."
                ),
                permission_level=PermissionLevel.IMMEDIATE,
                input_model=EngineExecuteInput,
                handler=_execute_handler(engine),
                reference_fields=(),
                deterministic=True,
                # No pack speaks for an engine execution, so the pack gate
                # cannot hold it: the opt-in is declared on the capability
                # and enforced by the bus — same posture as the six
                # read-only verification operations.
                requires_opt_in=True,
            ),
        )
    return registry


__all__ = [
    "ENGINE_EXECUTE_OPERATION",
    "FEDERATION_DOMAIN",
    "OPERATION_AETHEL_EXECUTE",
    "OPERATION_ATLAS_EXECUTE",
    "OPERATION_CHRONOS_EXECUTE",
    "OPERATION_MORPHEUS_EXECUTE",
    "OPERATION_OMEGA_EXECUTE",
    "OPERATION_PROMETHEUS_EXECUTE",
    "OPERATION_TITAN_EXECUTE",
    "OPERATION_VERITAS_EXECUTE",
    "register_engine_execute_operations",
]
